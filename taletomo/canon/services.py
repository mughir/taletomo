import re
from typing import Any, Dict, List, Optional
from django.db import transaction
from taletomo.canon.models import (
    CanonFact,
    Character,
    Location,
    PlotThread,
    PlotThreadBreadcrumb,
    StoryEvent,
    StorySnapshot,
    TruthScope,
    WorldRule,
    find_project_character,
    parse_alive_value,
)
from taletomo.consistency.models import FindingSeverity, FindingStatus
from taletomo.core.models import AuditLog
from taletomo.generation.models import DraftArtifact, DraftStatus
from taletomo.planning.models import Chapter, ChapterPlan, Project


class StaleHeadError(Exception):
    """Raised when committing against a branch head that has already moved."""
    pass


class CanonService:
    @staticmethod
    def get_materialized_state(project: Project) -> Dict[str, Any]:
        """Materializes current canonical state for context assembly or snapshots."""
        characters = [
            {
                "id": str(c.id),
                "name": c.name,
                "aliases": c.aliases,
                "role": c.role,
                "is_alive": c.is_alive,
                "wounds": c.wounds_status,
                "beliefs": c.beliefs,
            }
            for c in project.characters.all()
        ]
        locations = [
            {"id": str(loc.id), "name": loc.name, "description": loc.description, "rules": loc.travel_rules}
            for loc in project.locations.all()
        ]
        rules = [
            {"id": str(r.id), "title": r.title, "rule": r.rule_statement, "category": r.category}
            for r in project.rules.all()
        ]
        open_threads = [
            {"id": str(t.id), "title": t.title, "category": t.category, "status": t.status}
            for t in project.plot_threads.filter(status__in=[PlotThread.Status.OPEN, PlotThread.Status.PROGRESSING])
        ]
        confirmed_facts = [
            {"subject": f.subject, "predicate": f.predicate, "value": f.value, "scope": f.truth_scope}
            for f in project.canon_facts.filter(canonical_status=CanonFact.Status.CONFIRMED)[:100]
        ]

        return {
            "characters": characters,
            "locations": locations,
            "rules": rules,
            "active_threads": open_threads,
            "facts": confirmed_facts,
            "branch_head": project.active_branch_head,
        }

    @staticmethod
    @transaction.atomic
    def commit_chapter_canon(
        project: Project,
        chapter: Chapter,
        expected_head: str,
        events: Optional[List[Dict[str, Any]]] = None,
        facts: Optional[List[Dict[str, Any]]] = None,
        actor=None,
        override_blockers: bool = False,
        override_rationale: str = "",
        thread_updates: Optional[List[Dict[str, Any]]] = None,
        character_updates: Optional[List[Dict[str, Any]]] = None,
    ) -> StorySnapshot:
        """Atomically validates preconditions, appends story events, confirms canon facts, applies thread and character updates, advances branch head, and saves snapshot."""
        # 1. Branch head check to prevent stale commit / race conditions
        current_project = Project.objects.select_for_update().get(id=project.id)
        if actor is None or actor.pk != current_project.owner_id:
            raise PermissionError("Only the project owner may commit canon.")
        if current_project.active_branch_head != expected_head:
            raise StaleHeadError(
                f"Branch head mismatch: expected '{expected_head}', but current head is '{current_project.active_branch_head}'."
            )

        # 2. Domain preconditions check
        if chapter.project_id != project.id:
            raise ValueError(f"Chapter {chapter.id} does not belong to project {project.id}")

        if chapter.status != Chapter.Status.APPROVED:
            raise ValueError(
                f"Chapter {chapter.chapter_number} cannot be committed: status is '{chapter.status}', must be APPROVED."
            )

        if not chapter.active_draft_id:
            raise ValueError(f"Chapter {chapter.chapter_number} has no active draft to commit.")

        active_draft = DraftArtifact.objects.filter(id=chapter.active_draft_id).first()
        if not active_draft or active_draft.status != DraftStatus.ACCEPTED:
            draft_status = active_draft.status if active_draft else "None"
            raise ValueError(
                f"Chapter {chapter.chapter_number} active draft is '{draft_status}', but must be ACCEPTED before canon commit."
            )

        plan = getattr(chapter, "plan", None)
        if not plan or plan.status not in [ChapterPlan.Status.APPROVED, ChapterPlan.Status.LOCKED]:
            plan_status = plan.status if plan else "None"
            raise ValueError(
                f"Chapter {chapter.chapter_number} plan contract is '{plan_status}', must be APPROVED or LOCKED before commit."
            )

        open_blockers = chapter.continuity_findings.filter(
            severity=FindingSeverity.BLOCKER,
            status=FindingStatus.OPEN,
        )
        if open_blockers.exists():
            if not override_blockers:
                blocker_claims = "; ".join(b.claim for b in open_blockers[:3])
                raise ValueError(
                    f"Cannot commit canon with {open_blockers.count()} open blocker(s): {blocker_claims}. "
                    "Resolve findings or provide authorized override."
                )
            if not override_rationale.strip():
                raise ValueError("A non-empty rationale is required to override open blockers.")

        # 2. Append Story Events
        for ev in (events or []):
            StoryEvent.objects.create(
                project=current_project,
                chapter=chapter,
                event_type=ev.get("event_type", "plot_progress"),
                summary=ev.get("summary", ""),
                payload=ev.get("payload", {}),
            )

        # 3. Create or Confirm Canon Facts
        for f in (facts or []):
            CanonFact.objects.create(
                project=current_project,
                subject=f.get("subject", ""),
                predicate=f.get("predicate", ""),
                value=f.get("value", ""),
                truth_scope=f.get("scope", TruthScope.WORLD_TRUTH),
                provenance=f"Chapter {chapter.chapter_number}",
                revision_valid_from=current_project.active_branch_head,
                canonical_status=CanonFact.Status.CONFIRMED,
            )

        # 3.5 Apply approved plot-thread updates extracted from prose
        updated_thread_ids = set()
        breadcrumb_op_map = {
            "open": PlotThreadBreadcrumb.BreadcrumbType.CLUE,
            "reopen": PlotThreadBreadcrumb.BreadcrumbType.CLUE,
            "reinforce": PlotThreadBreadcrumb.BreadcrumbType.CLUE,
            "advance": PlotThreadBreadcrumb.BreadcrumbType.PROGRESSION,
            "close": PlotThreadBreadcrumb.BreadcrumbType.PAYOFF,
            "resolve": PlotThreadBreadcrumb.BreadcrumbType.PAYOFF,
        }
        for tu in thread_updates or []:
            title = str(tu.get("thread_title", "")).strip()
            if not title:
                continue
            thread, _created = PlotThread.objects.get_or_create(
                project=current_project,
                title=title[:200],
                defaults={
                    "category": PlotThread.Category.PROMISE,
                    "setup_chapter": chapter.chapter_number,
                },
            )
            operation = str(tu.get("operation", "advance")).lower()
            status_map = {
                "open": PlotThread.Status.OPEN,
                "reopen": PlotThread.Status.OPEN,
                "advance": PlotThread.Status.PROGRESSING,
                "reinforce": PlotThread.Status.PROGRESSING,
                "close": PlotThread.Status.RESOLVED,
                "resolve": PlotThread.Status.RESOLVED,
                "abandon": PlotThread.Status.ABANDONED,
            }
            thread.status = status_map.get(operation, thread.status)
            note = str(tu.get("note", "")).strip()
            if note:
                entry = f"Ch {chapter.chapter_number}: {note}"
                thread.notes = f"{thread.notes}\n{entry}" if thread.notes else entry
                bc_type = tu.get("breadcrumb_type")
                if bc_type not in PlotThreadBreadcrumb.BreadcrumbType.values:
                    bc_type = breadcrumb_op_map.get(operation, PlotThreadBreadcrumb.BreadcrumbType.PROGRESSION)
                if not PlotThreadBreadcrumb.objects.filter(
                    project=current_project,
                    plot_thread=thread,
                    chapter_number=chapter.chapter_number,
                    description=note,
                ).exists():
                    PlotThreadBreadcrumb.objects.create(
                        project=current_project,
                        plot_thread=thread,
                        chapter_number=chapter.chapter_number,
                        breadcrumb_type=bc_type,
                        description=note,
                    )
            if operation in ("close", "resolve") and thread.payoff_chapter is None:
                thread.payoff_chapter = chapter.chapter_number
            thread.last_mentioned_chapter = max(thread.last_mentioned_chapter, chapter.chapter_number)
            thread.save()
            updated_thread_ids.add(thread.id)

        # 3.5b Deterministic mention scan on active draft prose to keep dormancy telemetry accurate
        if chapter.active_draft_id:
            active_draft = DraftArtifact.objects.filter(id=chapter.active_draft_id).first()
            prose_text = active_draft.prose_content if active_draft else ""
            if prose_text:
                open_threads = PlotThread.objects.filter(
                    project=current_project,
                    status__in=[PlotThread.Status.OPEN, PlotThread.Status.PROGRESSING],
                ).exclude(id__in=updated_thread_ids)
                for th in open_threads:
                    if th.last_mentioned_chapter >= chapter.chapter_number:
                        continue
                    mentioned = len(th.title) >= 3 and re.search(rf"\b{re.escape(th.title)}\b", prose_text, re.IGNORECASE)
                    if not mentioned:
                        for item in th.linked_items.all():
                            if len(item.name) >= 3 and re.search(rf"\b{re.escape(item.name)}\b", prose_text, re.IGNORECASE):
                                mentioned = True
                                break
                    if mentioned:
                        th.last_mentioned_chapter = chapter.chapter_number
                        th.save(update_fields=["last_mentioned_chapter"])

        # 3.6 Apply approved character-state updates extracted from prose
        for cu in character_updates or []:
            character = find_project_character(current_project, str(cu.get("name", "")))
            if character is None:
                continue
            field = str(cu.get("field", "")).strip()
            value = cu.get("value")
            if field == "is_alive":
                parsed = parse_alive_value(value)
                if parsed is None:
                    continue
                character.is_alive = parsed
            elif field == "wounds_status":
                cleaned = str(value or "").strip().lower()
                character.wounds_status = (
                    ""
                    if cleaned in ("none", "healed", "cured", "healthy", "normal", "uninjured", "no wounds", "nil", "n/a", "")
                    else str(value)[:2000]
                )
            elif field == "goals" and value is not None:
                character.goals = str(value)[:2000]
            elif field == "appearance" and value is not None:
                character.appearance = str(value)[:2000]
            else:
                continue
            character.save(update_fields=[field, "updated_at"])

        # 4. Advance branch head revision (e.g. rev_1 -> rev_2)
        try:
            curr_rev_num = int(current_project.active_branch_head.split("_")[-1])
            next_head = f"rev_{curr_rev_num + 1}"
        except Exception:
            next_head = f"{current_project.active_branch_head}_next"

        old_head = current_project.active_branch_head
        current_project.active_branch_head = next_head
        current_project.save(update_fields=["active_branch_head", "updated_at"])
        project.active_branch_head = next_head

        # 5. Lock Chapter and Plan
        chapter.status = Chapter.Status.LOCKED
        chapter.save(update_fields=["status", "updated_at"])
        if plan:
            plan.status = ChapterPlan.Status.LOCKED
            plan.save(update_fields=["status", "updated_at"])

        # 6. Capture Materialized Snapshot
        mat_state = CanonService.get_materialized_state(current_project)
        snapshot = StorySnapshot.objects.create(
            project=current_project,
            revision=next_head,
            materialized_state=mat_state,
        )

        # 7. Audit Log
        AuditLog.objects.create(
            project_id=current_project.id,
            actor=actor,
            action="CANON_COMMIT",
            target_type="Chapter",
            target_id=str(chapter.id),
            old_version=old_head,
            new_version=next_head,
            reason=(
                f"Committed Chapter {chapter.chapter_number} canon and state. "
                f"Blocker override rationale: {override_rationale.strip()}"
                if override_blockers
                else f"Committed Chapter {chapter.chapter_number} canon and state"
            ),
        )

        return snapshot
