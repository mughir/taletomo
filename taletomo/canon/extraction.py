"""Structured canon extraction from approved-candidate drafts.

The extractor asks the provider for a strict JSON payload of events, claims
(subject–predicate–value facts), and plot-thread updates found in the prose,
then persists them as ProposedCanonItem rows. Nothing touches canonical state
here: proposals are inert until the author approves them and commits canon.
"""

import json
import logging
import re
from typing import Any, Dict, List
from django.db import transaction
from taletomo.canon.models import (
    CanonFact,
    Item,
    PlotThread,
    ProposedCanonItem,
    TruthScope,
    find_project_character,
    parse_alive_value,
)
from taletomo.generation.models import DraftArtifact
from taletomo.planning.models import Chapter
from taletomo.providers.adapters import BaseProviderAdapter

logger = logging.getLogger(__name__)

EXTRACTION_SYSTEM_PROMPT = (
    "You are a precise story-bible archivist. Extract structured canon from chapter prose. "
    "Output ONLY a valid JSON object with keys 'events', 'claims', 'threads_updated', and 'character_updates'. "
    "'events' is a list of {summary, event_type}. "
    "'claims' is a list of {subject, predicate, value, scope, confidence} where scope is one of: "
    "world_truth, narrator_assertion, character_belief, rumor, prophecy. "
    "'threads_updated' is a list of {thread_title, operation, note} where operation is one of: "
    "open, advance, reinforce, close, abandon. "
    "'character_updates' is a list of {name, field, value, note} where field is one of: "
    "wounds_status, is_alive, goals, appearance. Only include a character update when the prose explicitly "
    "establishes it (a new wound, a death, a resurrection, a stated goal change, or an altered appearance); use value "
    "'alive' or 'dead' for is_alive. "
    "Only include what the prose actually establishes. If nothing is found for a key, use an empty list."
)

MAX_PROPOSALS_PER_EXTRACTION = 40

_THREAD_OPERATIONS = {
    "open": "open",
    "reopen": "open",
    "advance": "advance",
    "reinforce": "reinforce",
    "progress": "advance",
    "close": "close",
    "resolve": "close",
    "resolved": "close",
    "closed": "close",
    "abandon": "abandon",
}


def strip_json_fences(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n", "", cleaned)
        cleaned = re.sub(r"\n```$", "", cleaned)
    return cleaned.strip()


def _as_str(val: Any, fallback: str = "") -> str:
    if val is None:
        return fallback
    if isinstance(val, str):
        return val.strip()
    return str(val).strip()


class CanonExtractionError(Exception):
    """Raised when the provider response cannot be parsed into proposals."""


class CanonExtractionService:
    @staticmethod
    def build_extraction_prompt(chapter: Chapter, prose: str) -> str:
        plan = getattr(chapter, "plan", None)
        contract: Dict[str, Any] = {}
        if plan:
            contract = {
                "objectives": plan.objectives,
                "required_beats": plan.required_beats,
                "end_state": plan.end_state,
            }
        open_threads = list(
            PlotThread.objects.filter(
                project=chapter.project_id,
                status__in=[PlotThread.Status.OPEN, PlotThread.Status.PROGRESSING],
            ).values_list("title", flat=True)[:20]
        )
        sections = [
            "TASK: EXTRACT_CANON",
            f"Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}",
            f"Chapter contract: {json.dumps(contract)}" if contract else "",
            f"Known open plot threads: {json.dumps(open_threads)}" if open_threads else "",
            "Chapter prose:",
            prose,
            "Extract structured canon as JSON:",
        ]
        return "\n".join(section for section in sections if section)

    @staticmethod
    def parse_extraction_response(content: str) -> Dict[str, List[Dict[str, Any]]]:
        raw = strip_json_fences(content)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if not match:
                raise CanonExtractionError(f"Extraction response is not valid JSON: {e}") from e
            try:
                parsed = json.loads(match.group(0))
            except json.JSONDecodeError as e2:
                raise CanonExtractionError(f"Extraction response is not valid JSON: {e2}") from e2
        if not isinstance(parsed, dict):
            raise CanonExtractionError("Extraction response must be a JSON object.")

        def _dict_list(val: Any) -> List[Dict[str, Any]]:
            if not isinstance(val, list):
                return []
            return [item for item in val if isinstance(item, dict)]

        return {
            "events": _dict_list(parsed.get("events")),
            "claims": _dict_list(parsed.get("claims")),
            "threads_updated": _dict_list(parsed.get("threads_updated")),
            "character_updates": _dict_list(parsed.get("character_updates")),
        }

    @staticmethod
    def extract_from_draft(
        chapter: Chapter,
        draft: DraftArtifact,
        adapter: BaseProviderAdapter,
    ) -> List[ProposedCanonItem]:
        """Extracts proposals from a draft, replacing stale pending ones for the same draft.

        Reviewed (approved/rejected/consumed) proposals are never touched, and an
        unparseable provider response raises CanonExtractionError without
        modifying existing proposals.
        """
        prompt = CanonExtractionService.build_extraction_prompt(chapter, draft.prose_content)
        extraction_model = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            extraction_model = adapter.config.get_model_for_task("extraction")

        resp = adapter.generate_text(
            prompt=prompt,
            system_prompt=EXTRACTION_SYSTEM_PROMPT,
            model=extraction_model,
            max_tokens=3500,
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        parsed = CanonExtractionService.parse_extraction_response(resp.content)

        raw_model = getattr(resp, "model", None)
        raw_model_name = getattr(resp, "model_name", None)
        model_name_val = raw_model if isinstance(raw_model, str) else (raw_model_name if isinstance(raw_model_name, str) else "")

        proposals: List[ProposedCanonItem] = []

        def _confidence(val: Any) -> float:
            try:
                conf = float(val)
            except (TypeError, ValueError):
                return 0.8
            return min(1.0, max(0.0, conf))

        # Don't re-propose what canon already confirms.
        confirmed = {
            (subject.lower(), predicate.lower(), value.lower())
            for subject, predicate, value in CanonFact.objects.filter(
                project=chapter.project_id, canonical_status=CanonFact.Status.CONFIRMED
            ).values_list("subject", "predicate", "value")
        }
        seen_claims = set()

        for claim in parsed["claims"]:
            subject = _as_str(claim.get("subject"))
            predicate = _as_str(claim.get("predicate"))
            value = _as_str(claim.get("value"))
            if not subject or not predicate or not value:
                continue
            key = (subject.lower(), predicate.lower(), value.lower())
            if key in confirmed or key in seen_claims:
                continue
            seen_claims.add(key)
            scope = claim.get("scope")
            if scope not in TruthScope.values or scope in (
                TruthScope.PLAN_ONLY,
                TruthScope.AUTHOR_NOTE,
                TruthScope.NONCANONICAL_DRAFT,
            ):
                scope = TruthScope.WORLD_TRUTH
            payload = {
                "subject": subject[:150],
                "predicate": predicate[:100],
                "value": value,
                "scope": scope,
            }
            proposals.append(
                ProposedCanonItem(
                    project=chapter.project,
                    chapter=chapter,
                    draft=draft,
                    kind=ProposedCanonItem.Kind.FACT,
                    payload=payload,
                    summary=f"{subject} — {predicate}: {value}"[:300],
                    confidence=_confidence(claim.get("confidence")),
                    extracted_by_model=model_name_val,
                )
            )

        for event in parsed["events"]:
            summary = _as_str(event.get("summary"))
            if not summary:
                continue
            payload = {
                "summary": summary,
                "event_type": _as_str(event.get("event_type"), "plot_progress")[:100] or "plot_progress",
            }
            proposals.append(
                ProposedCanonItem(
                    project=chapter.project,
                    chapter=chapter,
                    draft=draft,
                    kind=ProposedCanonItem.Kind.EVENT,
                    payload=payload,
                    summary=summary[:300],
                    confidence=_confidence(event.get("confidence")),
                    extracted_by_model=model_name_val,
                )
            )

        seen_threads = set()
        for thread in parsed["threads_updated"]:
            title = _as_str(thread.get("thread_title")) or _as_str(thread.get("title"))
            if not title:
                continue
            seen_threads.add(title.lower())
            operation = _THREAD_OPERATIONS.get(_as_str(thread.get("operation")).lower(), "advance")
            payload = {
                "thread_title": title[:200],
                "operation": operation,
                "note": _as_str(thread.get("note")),
            }
            proposals.append(
                ProposedCanonItem(
                    project=chapter.project,
                    chapter=chapter,
                    draft=draft,
                    kind=ProposedCanonItem.Kind.THREAD_UPDATE,
                    payload=payload,
                    summary=f"{title}: {operation}"[:300],
                    confidence=_confidence(thread.get("confidence")),
                    extracted_by_model=model_name_val,
                )
            )

        # Deterministic detection of active PlotThread titles and linked Chekhov's Gun items
        prose_text = draft.prose_content or ""
        if prose_text:
            active_threads = list(
                PlotThread.objects.filter(
                    project=chapter.project_id,
                    status__in=[PlotThread.Status.OPEN, PlotThread.Status.PROGRESSING],
                )
            )
            for th in active_threads:
                if th.title.lower() in seen_threads:
                    continue
                if len(th.title) >= 3 and re.search(rf"\b{re.escape(th.title)}\b", prose_text, re.IGNORECASE):
                    seen_threads.add(th.title.lower())
                    proposals.append(
                        ProposedCanonItem(
                            project=chapter.project,
                            chapter=chapter,
                            draft=draft,
                            kind=ProposedCanonItem.Kind.THREAD_UPDATE,
                            payload={
                                "thread_title": th.title[:200],
                                "operation": "advance",
                                "breadcrumb_type": "progression",
                                "note": f"Referenced active thread '{th.title}' in Chapter {chapter.chapter_number}.",
                            },
                            summary=f"{th.title}: advance (auto-detected mention)"[:300],
                            confidence=0.85,
                            extracted_by_model=model_name_val or "deterministic",
                        )
                    )

            linked_items = list(
                Item.objects.filter(
                    project=chapter.project_id,
                    plot_thread__isnull=False,
                    plot_thread__status__in=[PlotThread.Status.OPEN, PlotThread.Status.PROGRESSING],
                ).select_related("plot_thread")
            )
            for item in linked_items:
                th = item.plot_thread
                if th.title.lower() in seen_threads:
                    continue
                if len(item.name) >= 3 and re.search(rf"\b{re.escape(item.name)}\b", prose_text, re.IGNORECASE):
                    seen_threads.add(th.title.lower())
                    proposals.append(
                        ProposedCanonItem(
                            project=chapter.project,
                            chapter=chapter,
                            draft=draft,
                            kind=ProposedCanonItem.Kind.THREAD_UPDATE,
                            payload={
                                "thread_title": th.title[:200],
                                "operation": "advance",
                                "breadcrumb_type": "clue",
                                "note": f"Linked Chekhov's gun '{item.name}' appeared in Chapter {chapter.chapter_number}.",
                            },
                            summary=f"{th.title}: clue via '{item.name}'"[:300],
                            confidence=0.9,
                            extracted_by_model=model_name_val or "deterministic",
                        )
                    )

        # Character-state updates anchor prose to the cast records the
        # continuity checker depends on (wounds, life status, goals). Only
        # known cast members are proposed, so extraction cannot invent
        # near-duplicate characters.
        for update in parsed["character_updates"]:
            name = _as_str(update.get("name"))
            field = _as_str(update.get("field")).lower()
            value = _as_str(update.get("value"))
            if not name or not value or field not in ProposedCanonItem.APPLICABLE_CHARACTER_FIELDS:
                continue
            character = find_project_character(chapter.project, name)
            if character is None:
                continue
            if field == "is_alive":
                alive = parse_alive_value(value)
                if alive is None:
                    continue
                value = "alive" if alive else "dead"
            payload = {"name": character.name, "field": field, "value": value}
            note = _as_str(update.get("note"))
            if note:
                payload["note"] = note
            proposals.append(
                ProposedCanonItem(
                    project=chapter.project,
                    chapter=chapter,
                    draft=draft,
                    kind=ProposedCanonItem.Kind.CHARACTER_UPDATE,
                    payload=payload,
                    summary=f"{character.name}: {field.replace('_', ' ')} → {value}"[:300],
                    confidence=_confidence(update.get("confidence", 0.85)),
                    extracted_by_model=model_name_val,
                )
            )

        proposals = proposals[:MAX_PROPOSALS_PER_EXTRACTION]

        with transaction.atomic():
            # Re-extraction for the chapter replaces pending proposals;
            # author-reviewed items are preserved as the review trail.
            ProposedCanonItem.objects.filter(
                chapter=chapter, status=ProposedCanonItem.Status.PROPOSED
            ).delete()
            return ProposedCanonItem.objects.bulk_create(proposals)
