"""Autonomous multi-agent novel studio: Writer -> Editor -> Reader continuous-improvement loop."""

import json
import logging
import re
import threading
import uuid
from typing import Any, Dict, List, Optional

from django.contrib.auth import get_user_model
from django.db import close_old_connections, models
from django.utils import timezone

from taletomo.canon.models import (
    CanonFact,
    Character,
    CharacterRelationship,
    CharacterRole,
    Faction,
    Item,
    Location,
    PlotThread,
    TruthScope,
    WorldRule,
    find_project_character,
)
from taletomo.generation.research_tools import (
    format_sources_block,
    format_sources_for_log,
    run_reference_search,
)
from taletomo.consistency.checker import ContinuityChecker
from taletomo.consistency.models import ContinuityFinding, FindingSeverity, FindingStatus
from taletomo.context.budget import BudgetCalculator
from taletomo.generation.agent_helpers import (
    ALLOWED_AGENT_ROLES,
    ALLOWED_MANAGER_INTENTS,
    _ArchitectPlanSchema,
    _LedgerSchema,
    _ManagerCommandSchema,
    _ManagerPlanSchema,
    _ManagerQASchema,
    _ResearchBriefSchema,
    _ScenePlanSchema,
    _WorldStewardSchema,
    _extract_json_object,
    _generate_validated_json,
    _is_duplicate_entity,
    _normalize_entity_name,
    audit_voice_and_pov_drift,
    compute_readability_metrics,
    compute_word_count_directive,
    detect_repeated_phrases,
    format_quality_rubric_block,
    is_generic_chapter_title,
    record_agent_usage,
    strip_stale_word_requirements,
)
from taletomo.generation.models import DraftArtifact, DraftStatus, GenerationJob, JobStatus
from taletomo.generation.pipeline import GenerationPipeline
from taletomo.planning.autopilot import AutoPilotService
from taletomo.planning.models import AgentLog, AgentUsage, ArcSummary, Chapter, ChapterPlan, Project, ScenePlan
from taletomo.planning.services import PlanningService
from taletomo.providers.adapters import BaseProviderAdapter, ProviderGateway

logger = logging.getLogger(__name__)
User = get_user_model()

# Process-local registry so we never spawn two concurrent runner threads for the same project
_RUNNER_LOCK = threading.Lock()
_ACTIVE_RUNNERS: Dict[str, threading.Thread] = {}


class ManagerAgent:
    """Showrunner / orchestrator that decides which specialist agents to run and in what order."""

    @classmethod
    def sanitize_steps(
        cls,
        raw_steps: List[str],
        needs_writer: bool = True,
        needs_architect: bool = False,
    ) -> List[str]:
        """Filters to allowed roles, removes duplicates, and enforces safe pipeline invariants."""
        cleaned: List[str] = []
        for s in raw_steps or []:
            role = str(s).strip().lower()
            if role in ALLOWED_AGENT_ROLES and role not in cleaned:
                cleaned.append(role)

        if not cleaned:
            cleaned = ["researcher", "architect", "writer", "editor", "reader", "steward"]

        if needs_architect and "architect" not in cleaned:
            idx = cleaned.index("writer") if "writer" in cleaned else 0
            cleaned.insert(idx, "architect")

        if needs_writer and "writer" not in cleaned:
            insert_at = 0
            for pre in ("researcher", "architect"):
                if pre in cleaned:
                    insert_at = max(insert_at, cleaned.index(pre) + 1)
            cleaned.insert(insert_at, "writer")

        # Keep researcher before architect/writer when present
        if "researcher" in cleaned:
            cleaned.remove("researcher")
            cleaned.insert(0, "researcher")

        # Keep architect before writer when both present
        if "architect" in cleaned and "writer" in cleaned:
            if cleaned.index("architect") > cleaned.index("writer"):
                cleaned.remove("architect")
                cleaned.insert(cleaned.index("writer"), "architect")

        return cleaned

    @classmethod
    def decide_workflow(
        cls,
        project: Project,
        chapter: Chapter,
        needs_architect: bool,
        has_draft: bool,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> Dict[str, Any]:
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="planning")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("planning")

        bible = getattr(project, "bible", None)
        setting = (bible.world_setting[:280] if bible else "") or project.genre
        steering = (project.auto_run_steering_note or "").strip()[:300]
        chapter_note = (chapter.author_notes or "").strip()[:240]

        prompt = (
            "TASK: MANAGER_ORCHESTRATE_CHAPTER\n"
            f"Novel: {project.title} | Genre: {project.genre} | Tone: {project.tone}\n"
            f"Setting: {setting}\n"
            f"Chapter {chapter.chapter_number} of {project.target_chapters} | Title: {chapter.title or 'Untitled'}\n"
            f"Has existing draft: {has_draft} | Plan needs architect: {needs_architect}\n"
            f"Story Ledger: {json.dumps(project.story_ledger or {}, ensure_ascii=False)[:400]}\n"
            f"Author Direction: {steering or 'None'}\n"
            f"Pinned Chapter Note: {chapter_note or 'None'}\n\n"
            "Available specialists:\n"
            "- researcher: domain, historical, cultural, technical, or lore realism brief before planning/writing\n"
            "- architect: design or refresh chapter objectives, beats, and scene breakdown\n"
            "- writer: draft the chapter prose\n"
            "- editor: continuity, POV/tense, repetition audit & revision loop\n"
            "- reader: score engagement, pacing, hook & generate next-chapter lesson\n"
            "- steward: update Story Ledger, relationships, wounds & promote new entities\n\n"
            "IMPORTANT: If `Has existing draft: True`, do NOT include `writer` — resume straight at `editor` → `reader` → `steward` so existing drafts and revisions are never discarded.\n"
            "Decide the best ordered list of agents to dispatch for THIS chapter and give a 1-sentence rationale.\n"
            "Return ONLY valid JSON:\n"
            '{"rationale": "<why this order>", "steps": ["researcher", "architect", "writer", "editor", "reader", "steward"], "research_focus": "<topic for researcher if included>"}'
        )

        try:
            validated, _ = _generate_validated_json(
                adapter=adapter,
                prompt=prompt,
                system_prompt=(
                    "You are the Managing Showrunner of an autonomous novel studio. "
                    "Choose the leanest effective ordered sequence of specialists for this chapter. "
                    "Respond with valid JSON only."
                ),
                schema_cls=_ManagerPlanSchema,
                model=model_name,
                max_tokens=450,
                temperature=0.2,
                retries=1,
                usage_ctx={"project": project, "role": "manager", "chapter_number": chapter.chapter_number},
            )
            steps = cls.sanitize_steps(
                validated.steps,
                needs_writer=not has_draft,
                needs_architect=needs_architect,
            )
            return {
                "steps": steps,
                "rationale": validated.rationale.strip() or "Dispatched standard specialist sequence.",
                "research_focus": validated.research_focus.strip(),
            }
        except Exception as exc:
            logger.warning("Manager orchestration fallback for ch %s: %s", chapter.chapter_number, exc)
            default_steps = ["writer", "editor", "reader", "steward"]
            if needs_architect:
                default_steps.insert(0, "architect")
            if steering or chapter_note or chapter.chapter_number == 1:
                default_steps.insert(0, "researcher")
            return {
                "steps": cls.sanitize_steps(default_steps, needs_writer=not has_draft, needs_architect=needs_architect),
                "rationale": f"Fallback workflow used ({exc}).",
                "research_focus": f"{project.genre} realism for {setting[:100]}",
            }

    @classmethod
    def final_qa(
        cls,
        project: Project,
        chapter: Chapter,
        prose: str,
        reader_critique: Dict[str, Any],
        threshold: int,
        blockers_count: int,
        warnings_count: int,
        repeated_phrases: Optional[List[str]] = None,
        voice_warnings: Optional[List[str]] = None,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> Dict[str, Any]:
        """Executive Final QA: decides whether a chapter is genuinely ready or can be pushed higher (e.g. 8 -> 9)."""
        if blockers_count > 0:
            return {
                "approve": False,
                "target_score": max(threshold, 9),
                "rationale": f"{blockers_count} continuity blocker(s) remain open.",
                "upgrade_directive": "Resolve every open continuity blocker before sign-off.",
            }
        reader_score = int(reader_critique.get("score") or threshold)
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="planning")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("planning")

        rubric_block = format_quality_rubric_block(project)
        prompt = (
            "TASK: MANAGER_FINAL_QA\n"
            f"Novel: {project.title} | Genre: {project.genre} | Tone: {project.tone}\n"
            f"Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}\n"
            f"Configured quality threshold: {threshold}/10\n"
            f"Reader score: {reader_score}/10 (hook {reader_critique.get('hook_strength', '-')}, "
            f"pacing {reader_critique.get('pacing', '-')}, payoff {reader_critique.get('emotional_payoff', '-')}, "
            f"readability {reader_critique.get('readability', '-')})\n"
            f"Reader weaknesses: {'; '.join(reader_critique.get('weaknesses') or []) or 'None'}\n"
            f"Editor warnings: {warnings_count} | Repeated phrases: {', '.join(repeated_phrases or []) or 'None'} | "
            f"Voice/POV flags: {'; '.join(voice_warnings or []) or 'None'}\n"
            f"Author Direction: {(project.auto_run_steering_note or '').strip()[:260] or 'None'}\n"
            f"{rubric_block}\n"
            "EXCERPT (opening + ending):\n"
            f"{(prose or '')[:900]}\n...\n{(prose or '')[-900:]}\n\n"
            "As Managing Showrunner, decide final sign-off. Even if Reader met the threshold (e.g. 8/10), "
            "you MAY reject once with a razor-sharp upgrade_directive if a concrete polish can realistically lift it higher (e.g. 9/10). "
            "If the chapter is genuinely strong and ready, approve it.\n"
            "Return ONLY valid JSON:\n"
            '{"approve": true|false, "target_score": <int 1-10>, "rationale": "<1 sentence>", "upgrade_directive": "<specific polish if approve=false>"}'
        )

        try:
            validated, _ = _generate_validated_json(
                adapter=adapter,
                prompt=prompt,
                system_prompt=(
                    "You are a demanding but fair Managing Showrunner performing Final QA sign-off. "
                    "Be decisive: only push back when a specific edit will noticeably raise quality. "
                    "Respond with valid JSON only."
                ),
                schema_cls=_ManagerQASchema,
                model=model_name,
                max_tokens=360,
                temperature=0.2,
                retries=1,
                usage_ctx={"project": project, "role": "manager", "chapter_number": chapter.chapter_number},
            )
            return {
                "approve": bool(validated.approve),
                "target_score": max(1, min(10, int(validated.target_score or threshold))),
                "rationale": validated.rationale.strip() or ("Approved." if validated.approve else "Can be elevated further."),
                "upgrade_directive": validated.upgrade_directive.strip(),
            }
        except Exception as exc:
            logger.warning("Manager final QA fallback for ch %s: %s", chapter.chapter_number, exc)
            approved = reader_score >= threshold and blockers_count == 0
            return {
                "approve": approved,
                "target_score": threshold,
                "rationale": f"Fallback sign-off based on Reader {reader_score}/{threshold}.",
                "upgrade_directive": "" if approved else str(reader_critique.get("revision_instructions") or ""),
            }

    @classmethod
    def handle_stuck_chapter(
        cls,
        project: Project,
        chapter: Chapter,
        attempt: int,
        blockers_count: int,
        score: int,
        threshold: int,
        open_findings: List[ContinuityFinding],
        repeated_phrases: Optional[List[str]] = None,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> Dict[str, Any]:
        """Watchdog escalation: called whenever the Editor/Reader loop stalls on a chapter."""
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="planning")
        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("planning")

        findings_lines = "\n".join(f"- [{f.severity}] {f.claim[:160]}" for f in open_findings[:6]) or "- None."
        prompt = (
            "TASK: MANAGER_UNSTICK_CHAPTER\n"
            f"Novel: {project.title} | Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}\n"
            f"Stall info: revision pass {attempt}, blockers={blockers_count}, score={score}/{threshold}\n"
            f"Repeated phrases: {', '.join(repeated_phrases or []) or 'None'}\n"
            f"Open findings:\n{findings_lines}\n\n"
            "The Editor/Reader loop is STUCK making no progress. As Managing Editor, break the stalemate.\n"
            "Return ONLY valid JSON:\n"
            '{"approve": false, "target_score": <int 1-10>, "rationale": "<why it is stuck>", '
            '"upgrade_directive": "<radical concrete fix to break the loop — e.g. rewrite ending completely, drop conflicting beat, trim to target>"}'
        )
        try:
            validated, _ = _generate_validated_json(
                adapter=adapter,
                prompt=prompt,
                system_prompt="You are a decisive Managing Editor unblocking a stalled revision loop. Respond with valid JSON only.",
                schema_cls=_ManagerQASchema,
                model=model_name,
                max_tokens=360,
                temperature=0.3,
                retries=1,
                usage_ctx={"project": project, "role": "manager", "chapter_number": chapter.chapter_number},
            )
            return {
                "rationale": validated.rationale.strip() or f"Stalled after {attempt} revision passes.",
                "directive": validated.upgrade_directive.strip()
                or "Fix the exact open continuity blockers directly, ensure the chapter ends on a complete sentence, and land inside target word count.",
            }
        except Exception as exc:
            logger.warning("Manager unstick fallback for ch %s: %s", chapter.chapter_number, exc)
            return {
                "rationale": f"Stalled after {attempt} revision passes (blockers={blockers_count}, score={score}/{threshold}).",
                "directive": "Prioritize resolving every open blocker verbatim and finishing the final scene cleanly on a complete sentence.",
            }

    @classmethod
    def handle_author_command(
        cls,
        project: Project,
        message: str,
        user,
        adapter: Optional[BaseProviderAdapter] = None,
        run_async: bool = True,
    ) -> Dict[str, Any]:
        """Interprets plain-English author requests in Studio chat and safely dispatches allowlisted actions."""
        msg = (message or "").strip()
        if not msg:
            return {"intent": "steer", "action_taken": "none", "reply": ""}

        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=user, project=project, task="planning")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("planning")

        latest_drafted = (
            Chapter.objects.filter(project=project, active_draft_id__isnull=False)
            .aggregate(mx=models.Max("chapter_number"))["mx"]
            or 0
        )
        is_runner_alive = AutonomousNovelRunner._is_thread_alive(project.id)
        active_task_desc = (
            (project.auto_run_last_feedback or {}).get("active_task")
            or ("active background runner" if is_runner_alive else "none")
        )

        # Include recent Author <-> Manager chat turns so Manager remembers context like a real partner
        recent_chat_rows = list(
            AgentLog.objects.filter(project=project, role__in=["author", "manager"])
            .order_by("-created_at", "-id")[:8]
        )
        recent_chat_rows.reverse()
        chat_history = "\n".join(
            f"{'Author' if r.role == 'author' else 'Manager'}: {r.message[:260]}"
            for r in recent_chat_rows
            if r.message and r.message.strip() != msg
        )
        last_fb = project.auto_run_last_feedback or {}
        fb_line = (
            f"Latest chapter status: Ch {last_fb.get('chapter_number', '-')}, "
            f"score {last_fb.get('score', '-')}/10, {last_fb.get('word_count', '-')} words, "
            f"stage {last_fb.get('stage', 'idle')}."
            if last_fb.get("chapter_number")
            else "No chapter drafted yet."
        )
        ledger = project.story_ledger or {}
        arc_line = ledger.get("current_arc") or ""

        prompt = (
            "TASK: MANAGER_AUTHOR_COMMAND\n"
            f"Novel: {project.title} | Genre: {project.genre} | Tone: {project.tone}\n"
            f"Current Settings: target_words_per_chapter={project.target_words_per_chapter}, "
            f"tolerance_percent={project.tolerance_percent}, "
            f"quality_gate={project.auto_run_quality_threshold}, "
            f"max_revisions={project.auto_run_max_revisions} (0=unlimited), "
            f"target_chapter={project.auto_run_target_chapter}, "
            f"pause_every={project.auto_run_pause_every}, "
            f"status={project.auto_run_status}, runner_active={is_runner_alive}, active_task={active_task_desc}, highest_drafted_chapter={latest_drafted}\n"
            f"{fb_line}\n"
            f"{('Current arc: ' + arc_line) if arc_line else ''}\n"
            f"{(chr(10) + 'Recent conversation:' + chr(10) + chat_history + chr(10)) if chat_history else ''}\n"
            f"Author just said: {msg}\n\n"
            "Classify into ONE allowlisted intent:\n"
            '- "chat": the author is asking a question, brainstorming, checking your opinion, or making conversation (do NOT mutate steering notes; just talk naturally like a smart co-showrunner!).\n'
            '- "update_settings": author asks to change words/ch, tolerance, quality gate, max revisions, target chapter, or pause interval (set apply_to_all_plans=true if they want existing chapter plans updated too).\n'
            '- "batch_revise": author asks to expand/tighten/revise/redo/fix blockers on a chapter or range of existing chapters (set chapter_from, chapter_to, optional target_words_per_chapter, clear instruction, and set steering_text if they asked for a lasting style change like readability/tone for future chapters too). NEVER promise a chapter will be redone/queued in "chat" intent — always use "batch_revise" so the backend actually unlocks and queues it!\n'
            '- "retitle_chapters": author asks to replace generic/untitled chapter titles across chapter_from..chapter_to.\n'
            '- "update_chapter": author asks to rename a single chapter or change its POV/word target.\n'
            '- "control": author asks to "pause", "stop", or "resume" auto-run.\n'
            '- "steer": author gives a creative direction or rule that should guide upcoming Writer/Editor/Reader passes.\n\n'
            "Write `reply` like a real, warm, sharp human Managing Editor talking directly to the author — natural, candid, conversational (2–4 short sentences max, no robotic status templates). Ask a quick clarifying/next-step question if helpful.\n"
            "Return ONLY valid JSON matching:\n"
            '{"intent": "chat|steer|update_settings|batch_revise|retitle_chapters|update_chapter|control", '
            '"reply": "<warm, natural human response>", '
            '"target_words_per_chapter": null, "tolerance_percent": null, '
            '"auto_run_quality_threshold": null, "auto_run_max_revisions": null, '
            '"auto_run_target_chapter": null, "auto_run_pause_every": null, "apply_to_all_plans": false, '
            '"chapter_from": null, "chapter_to": null, "instruction": "", '
            '"chapter_number": null, "new_title": "", "pov_character_name": "", '
            '"control_action": "", "steering_text": ""}'
        )

        cmd: Optional[_ManagerCommandSchema] = None
        try:
            cmd, _ = _generate_validated_json(
                adapter=adapter,
                prompt=prompt,
                system_prompt=(
                    "You are the novel studio's Managing Editor — a trusted, perceptive human creative partner. "
                    "Speak warmly, directly, and concisely (never like a stiff log message). "
                    "Only trigger actions the author explicitly asked for. Respond with valid JSON only."
                ),
                schema_cls=_ManagerCommandSchema,
                model=model_name,
                max_tokens=600,
                temperature=0.55,
                retries=1,
                usage_ctx={"project": project, "role": "manager", "chapter_number": project.auto_run_current_chapter or None},
            )
        except Exception as exc:
            logger.warning("Manager command parse failed, falling back to steer: %s", exc)
            cmd = _ManagerCommandSchema(intent="steer", reply="Added to active steering direction.", steering_text=msg)

        intent = (cmd.intent or "steer").strip().lower()
        if intent not in ALLOWED_MANAGER_INTENTS:
            intent = "steer"

        reply = (cmd.reply or "").strip()

        if intent == "control":
            act = (cmd.control_action or "").strip().lower()
            if act == "pause":
                AutonomousNovelRunner.request_pause(project)
                reply = reply or "Paused Auto-Run cleanly after the current step."
                action_taken = "paused"
            elif act == "stop":
                AutonomousNovelRunner.request_stop(project)
                reply = reply or "Stopped Auto-Run and returned to manual mode."
                action_taken = "stopped"
            elif act == "resume":
                ok, reason = AutonomousNovelRunner.preflight_check(project, user)
                if not ok:
                    reply = f"Cannot resume Auto-Run: {reason}"
                    action_taken = "resume_blocked"
                else:
                    started, mode = AutonomousNovelRunner.dispatch_autorun(project, user)
                    if started:
                        action_taken = "resumed"
                        reply = reply or f"Resumed Auto-Run ({mode})."
                    else:
                        action_taken = "already_running"
                        reply = f"Already running ({active_task_desc}). Let me know if you want me to pause or switch tasks."
            else:
                intent = "steer"
                action_taken = "steer"

        if intent == "update_settings":
            changed = []
            if cmd.target_words_per_chapter is not None:
                project.target_words_per_chapter = max(300, min(10000, int(cmd.target_words_per_chapter)))
                changed.append(f"words/ch={project.target_words_per_chapter}")
            if cmd.tolerance_percent is not None:
                project.tolerance_percent = max(5, min(50, int(cmd.tolerance_percent)))
                changed.append(f"tolerance=±{project.tolerance_percent}%")
            if cmd.auto_run_quality_threshold is not None:
                project.auto_run_quality_threshold = max(1, min(10, int(cmd.auto_run_quality_threshold)))
                changed.append(f"gate={project.auto_run_quality_threshold}/10")
            if cmd.auto_run_max_revisions is not None:
                project.auto_run_max_revisions = max(0, min(10, int(cmd.auto_run_max_revisions)))
                changed.append(f"max_rev={'∞' if project.auto_run_max_revisions == 0 else project.auto_run_max_revisions}")
            if cmd.auto_run_target_chapter is not None:
                project.auto_run_target_chapter = max(1, min(4000, int(cmd.auto_run_target_chapter)))
                changed.append(f"target_ch={project.auto_run_target_chapter}")
            if cmd.auto_run_pause_every is not None:
                project.auto_run_pause_every = max(0, min(100, int(cmd.auto_run_pause_every)))
                changed.append(f"pause_every={project.auto_run_pause_every}")

            if changed:
                project.save()
            updated_plans = 0
            if cmd.apply_to_all_plans and (cmd.target_words_per_chapter is not None or cmd.tolerance_percent is not None):
                for pl in ChapterPlan.objects.filter(chapter__project=project):
                    pl.target_words = project.target_words_per_chapter
                    pl.tolerance_percent = project.tolerance_percent
                    pl.continuity_requirements = strip_stale_word_requirements(pl.continuity_requirements)
                    pl.save(update_fields=["target_words", "tolerance_percent", "continuity_requirements", "updated_at"])
                    updated_plans += 1
                changed.append(f"updated {updated_plans} chapter plan(s)")
            action_taken = "settings_updated"
            reply = reply or (f"Updated: {', '.join(changed)}." if changed else "No settings changed.")

        elif intent == "update_chapter":
            ch_num = int(cmd.chapter_number or 0)
            ch = Chapter.objects.filter(project=project, chapter_number=ch_num).first()
            if not ch:
                action_taken = "chapter_not_found"
                reply = f"Chapter {ch_num} does not exist yet."
            else:
                updates = []
                if cmd.new_title.strip():
                    ch.title = cmd.new_title.strip()[:200]
                    updates.append("title")
                if cmd.pov_character_name.strip():
                    ch.pov_character_name = cmd.pov_character_name.strip()[:100]
                    updates.append("pov_character_name")
                if updates:
                    ch.save(update_fields=[*updates, "updated_at"])
                if cmd.target_words_per_chapter is not None:
                    plan, _ = ChapterPlan.objects.get_or_create(chapter=ch, defaults={"target_words": project.target_words_per_chapter})
                    plan.target_words = max(300, min(10000, int(cmd.target_words_per_chapter)))
                    plan.save(update_fields=["target_words", "updated_at"])
                    updates.append(f"target_words={plan.target_words}")
                action_taken = "chapter_updated"
                reply = reply or f"Updated Chapter {ch_num}: {', '.join(updates) or 'no changes'}."

        elif intent == "retitle_chapters":
            ch_from = max(1, int(cmd.chapter_from or 1))
            ch_to = max(ch_from, min(4000, int(cmd.chapter_to or latest_drafted or ch_from)))
            if run_async:
                AutonomousNovelRunner.start_retitle_batch(project, ch_from, ch_to, user)
                action_taken = "retitle_queued"
                reply = reply or f"Queued auto-titling for generic titles in Chapters {ch_from}–{ch_to}."
            else:
                titled = AutonomousNovelRunner.run_retitle_batch(project, ch_from, ch_to, adapter=adapter)
                action_taken = "retitle_done"
                reply = reply or f"Retitled {titled} chapter(s) across Ch {ch_from}–{ch_to}."

        elif intent == "batch_revise":
            ch_from = max(1, int(cmd.chapter_from or 1))
            ch_to = max(ch_from, min(4000, int(cmd.chapter_to or latest_drafted or ch_from)))
            new_tw = (
                max(300, min(10000, int(cmd.target_words_per_chapter)))
                if cmd.target_words_per_chapter is not None
                else None
            )
            if new_tw is not None:
                project.target_words_per_chapter = new_tw
                project.save(update_fields=["target_words_per_chapter", "updated_at"])
            if cmd.steering_text.strip():
                current = (project.auto_run_steering_note or "").strip()
                st = cmd.steering_text.strip()
                if st not in current:
                    updated = f"{current}\n- [Style Direction]: {st}" if current else st
                    project.auto_run_steering_note = updated[-2500:]
                    project.save(update_fields=["auto_run_steering_note", "updated_at"])
            instr = (cmd.instruction or msg).strip()
            if run_async:
                started = AutonomousNovelRunner.start_batch_revise(
                    project, ch_from, ch_to, instr, user, target_words=new_tw
                )
                if started:
                    action_taken = "batch_revise_queued"
                    reply = (
                        reply or f"Started revising Chapters {ch_from}–{ch_to} in the background"
                        + (f" (target ~{new_tw} words)." if new_tw else ".")
                    )
                else:
                    # Unlock requested locked/approved chapters so the active runner picks them up next
                    unlocked_cnt = Chapter.objects.filter(
                        project=project,
                        chapter_number__gte=ch_from,
                        chapter_number__lte=ch_to,
                        status__in=[Chapter.Status.LOCKED, Chapter.Status.APPROVED],
                    ).update(status=Chapter.Status.REVIEW)
                    if new_tw is not None:
                        for pl in ChapterPlan.objects.filter(
                            chapter__project=project,
                            chapter__chapter_number__gte=ch_from,
                            chapter__chapter_number__lte=ch_to,
                        ):
                            pl.target_words = new_tw
                            pl.tolerance_percent = project.tolerance_percent
                            pl.continuity_requirements = strip_stale_word_requirements(pl.continuity_requirements)
                            pl.save(update_fields=["target_words", "tolerance_percent", "continuity_requirements", "updated_at"])
                    if unlocked_cnt > 0:
                        action_taken = "queued_for_active_runner"
                        reply = (
                            f"Can't interrupt the current step ({active_task_desc}), so I unlocked "
                            f"{unlocked_cnt} chapter(s) (Ch {ch_from}–{ch_to}) and put them at the front of the queue — "
                            "the runner will pick them up right after the current chapter finishes."
                        )
                    else:
                        action_taken = "already_running"
                        reply = f"That's already running right now ({active_task_desc}). No need to start it again — I'll keep posting progress here as each chapter finishes."
            else:
                done = AutonomousNovelRunner.run_batch_revise(
                    project, ch_from, ch_to, instr, user, target_words=new_tw, adapter=adapter
                )
                action_taken = "batch_revise_done"
                reply = reply or f"Revised {done} chapter(s) across Ch {ch_from}–{ch_to}."

        elif intent == "chat":
            action_taken = "chat"
            reply = reply or "Good point — tell me the direction you're leaning and I'll line up the team."

        elif intent == "steer":
            steer_msg = (cmd.steering_text or msg).strip()
            current = (project.auto_run_steering_note or "").strip()
            updated = f"{current}\n- [Author btw]: {steer_msg}" if current else steer_msg
            if len(updated) > 2500:
                updated = updated[-2500:]
            project.auto_run_steering_note = updated
            project.save(update_fields=["auto_run_steering_note", "updated_at"])
            action_taken = "steer"
            reply = reply or "Got it — I've folded that into our direction for the next pass."

        log_detail = "" if action_taken in ("chat", "steer") else f"Executed: {action_taken.replace('_', ' ')}"
        AutonomousNovelRunner.log_event(
            project,
            "manager",
            reply,
            chapter_number=None,
            detail=log_detail,
        )
        return {"intent": intent, "action_taken": action_taken, "reply": reply}


class ResearcherAgent:
    """Prepares a canon-grounded, web-cited brief before Architect/Writer execute."""

    @classmethod
    def gather_local_canon(cls, project: Project, chapter: Chapter) -> str:
        """Pulls existing project canon/lore (anti-leakage safe) so Researcher never hallucinates over canon."""
        parts: List[str] = []

        rules = list(WorldRule.objects.filter(project=project).values_list("title", "rule_statement", "forbidden_violations")[:8])
        if rules:
            parts.append(
                "World Rules:\n"
                + "\n".join(
                    f"- {t}: {(stmt or '')[:120]}" + (f" [Forbidden: {fv[:80]}]" if fv else "")
                    for t, stmt, fv in rules
                )
            )

        chars = list(project.characters.values_list("name", "role", "wounds_status", "goals")[:10])
        if chars:
            parts.append(
                "Characters:\n"
                + "\n".join(
                    f"- {n} ({r})" + (f" [wound: {w[:60]}]" if w else "") + (f": {g[:70]}" if g else "")
                    for n, r, w, g in chars
                )
            )

        locs = list(project.locations.values_list("name", "region", "description")[:8])
        if locs:
            parts.append(
                "Locations:\n"
                + "\n".join(f"- {n}" + (f" ({reg})" if reg else "") + f": {(desc or '')[:70]}" for n, reg, desc in locs)
            )

        factions = list(project.factions.values_list("name", "goals")[:6])
        if factions:
            parts.append("Factions:\n" + "\n".join(f"- {n}: {(g or '')[:70]}" for n, g in factions))

        items = list(Item.objects.filter(project=project).values_list("name", "description")[:6])
        if items:
            parts.append("Items:\n" + "\n".join(f"- {n}: {(d or '')[:70]}" for n, d in items))

        fact_lines: List[str] = []
        for f in CanonFact.objects.filter(
            project=project, canonical_status=CanonFact.Status.CONFIRMED
        ).order_by("-created_at")[:20]:
            m = re.search(r"ch(?:apter)?\s*(\d+)", f.provenance or "", re.IGNORECASE)
            if (
                m
                and int(m.group(1)) >= chapter.chapter_number
                and f.truth_scope not in (TruthScope.PLAN_ONLY, TruthScope.AUTHOR_NOTE)
            ):
                continue
            fact_lines.append(f"- {f.subject} {f.predicate}: {(f.value or '')[:90]}")
            if len(fact_lines) >= 10:
                break
        if fact_lines:
            parts.append("Confirmed Canon Facts:\n" + "\n".join(fact_lines))

        arc_rows = list(ArcSummary.objects.filter(project=project).order_by("-is_locked", "-end_chapter")[:3])
        if arc_rows:
            parts.append(
                "Recent/Pinned Arc Summaries:\n"
                + "\n".join(f"- {a.range_label}: {a.summary[:220]}" for a in arc_rows if a.summary)
            )

        return "\n\n".join(parts)[:2400]

    @classmethod
    def build_search_queries(
        cls,
        project: Project,
        chapter: Chapter,
        focus: str,
        steering_note: str,
        adapter: BaseProviderAdapter,
        model_name: Optional[str] = None,
    ) -> List[str]:
        """Generates 1-2 crisp external reference search queries; falls back deterministically."""
        bible = getattr(project, "bible", None)
        setting = (bible.world_setting[:240] if bible else "") or project.genre
        topic = (focus or "").strip() or setting
        try:
            resp = adapter.generate_text(
                prompt=(
                    f"Generate 2 short factual web/Wikipedia search queries (3-6 words each, one per line, no quotes or bullets) "
                    f"to ground this chapter in accurate real-world/domain facts.\n"
                    f"Genre: {project.genre} | Setting: {setting}\n"
                    f"Focus: {topic}\n"
                    f"Author Direction: {(steering_note or '')[:180]}"
                ),
                system_prompt="Output ONLY 1-2 concise search queries, one per line.",
                model=model_name,
                max_tokens=80,
                temperature=0.1,
            )
            record_agent_usage(project, "researcher", resp, chapter_number=chapter.chapter_number, adapter=adapter)
            lines = [
                re.sub(r"^(?:[\-\*•]\s+|\d+[\.\)]\s+)", "", ln).strip().strip('"\'')
                for ln in (resp.content or "").splitlines()
            ]
            queries = [ln[:80] for ln in lines if len(ln) >= 3][:2]
            if queries:
                return queries
        except Exception as exc:
            logger.debug("Research query generation fallback: %s", exc)
        fallback = re.sub(r"[^a-zA-Z0-9\s\-]", " ", topic).strip()
        words = fallback.split()[:6]
        return [" ".join(words)] if words else []

    @classmethod
    def research(
        cls,
        project: Project,
        chapter: Chapter,
        focus: str = "",
        steering_note: str = "",
        adapter: Optional[BaseProviderAdapter] = None,
        web_search: Optional[bool] = None,
        search_fn=None,
    ) -> Dict[str, Any]:
        from django.conf import settings

        explicit_adapter = adapter is not None
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="planning")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("planning")

        bible = getattr(project, "bible", None)
        setting = bible.world_setting[:450] if bible else ""
        rules = "\n".join(f"- {r}" for r in (bible.magic_tech_rules or [])[:5]) if bible else ""
        topic = (focus or "").strip() or f"{project.genre} grounding, procedures, setting details, and period/world authenticity"

        # 1. Local canon & lore retrieval (always runs, zero external cost)
        local_canon = cls.gather_local_canon(project, chapter)

        # 2. Optional external reference search (enabled by default in live runs, off for explicit mock adapters)
        do_search = (
            web_search
            if web_search is not None
            else (not explicit_adapter and bool(getattr(settings, "RESEARCHER_WEB_SEARCH", True)))
        )
        queries: List[str] = []
        sources: List[Dict[str, str]] = []
        if do_search:
            queries = cls.build_search_queries(project, chapter, topic, steering_note, adapter, model_name=model_name)
            if queries:
                fn = search_fn or run_reference_search
                try:
                    sources = list(fn(queries) or [])[:5]
                except Exception as exc:
                    logger.warning("Researcher external search failed: %s", exc)
                    sources = []

        sources_block = format_sources_block(sources)
        canon_block = f"\nPROJECT CANON & LORE (authoritative):\n{local_canon}\n" if local_canon else ""

        prompt = (
            "TASK: RESEARCH_CHAPTER_BRIEF\n"
            f"Novel: {project.title} | Genre: {project.genre} | Tone: {project.tone}\n"
            f"Setting: {setting}\n"
            f"World Rules:\n{rules or '- None specified.'}\n"
            f"Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}\n"
            f"Research Focus: {topic}\n"
            f"Author Direction: {(steering_note or '').strip()[:300] or 'None'}\n"
            f"Pinned Chapter Note: {(chapter.author_notes or '').strip()[:240] or 'None'}\n"
            f"{canon_block}"
            f"{(chr(10) + sources_block + chr(10)) if sources_block else ''}\n"
            "Produce a tight grounding brief grounded in the PROJECT CANON and VERIFIED EXTERNAL SOURCES above. "
            "Do NOT invent facts contradicting canon. Cite external sources as [1], [2] when used.\n"
            "Return ONLY valid JSON:\n"
            '{"focus": "", "key_facts": ["<3-5 crisp grounded facts/constraints>"], '
            '"terminology": ["<3-6 authentic terms>"], "avoid_anachronisms": ["<1-3 mistakes to avoid>"], '
            '"citations": ["<e.g. [1] Source Title>"]}'
        )

        validated, _ = _generate_validated_json(
            adapter=adapter,
            prompt=prompt,
            system_prompt=(
                "You are a factual literary researcher & world-consistency advisor for any genre. "
                "Ground every constraint in provided canon and external sources; never fabricate citations. "
                "Respond with valid JSON only."
            ),
            schema_cls=_ResearchBriefSchema,
            model=model_name,
            max_tokens=750,
            temperature=0.2,
            retries=1,
            usage_ctx={"project": project, "role": "researcher", "chapter_number": chapter.chapter_number},
        )
        out = validated.model_dump()
        out["search_queries"] = queries
        out["sources"] = sources
        return out

    @staticmethod
    def inject_into_plan(chapter: Chapter, brief: Dict[str, Any]):
        plan = getattr(chapter, "plan", None)
        if not plan or not brief:
            return
        facts = "; ".join(str(f)[:90] for f in (brief.get("key_facts") or [])[:4])
        terms = ", ".join(str(t)[:40] for t in (brief.get("terminology") or [])[:5])
        avoid = "; ".join(str(a)[:70] for a in (brief.get("avoid_anachronisms") or [])[:2])
        parts = [p for p in [facts, f"Terms: {terms}" if terms else "", f"Avoid: {avoid}" if avoid else ""] if p]
        if not parts:
            return
        marker = f"Research Brief: {' | '.join(parts)[:500]}"
        reqs = [r for r in (plan.continuity_requirements or []) if not str(r).startswith("Research Brief:")]
        reqs.append(marker)
        plan.continuity_requirements = reqs
        plan.save(update_fields=["continuity_requirements", "updated_at"])


class ArchitectPlannerAgent:
    """Designs concrete, escalating chapter contracts & scenes before the Writer drafts."""

    PLACEHOLDER_MARKERS = (
        "opening beat and narrative establishment",
        "development, escalation, and hook",
    )

    @classmethod
    def needs_planning(cls, chapter: Chapter) -> bool:
        plan = getattr(chapter, "plan", None)
        if not plan:
            return True
        if not plan.objectives or not plan.required_beats:
            return True
        scenes = list(plan.scenes.all())
        if not scenes:
            return True
        return any(
            marker in (sc.objective or "").lower()
            for sc in scenes
            for marker in cls.PLACEHOLDER_MARKERS
        )

    @classmethod
    def plan_chapter(
        cls,
        chapter: Chapter,
        steering_note: str = "",
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> ChapterPlan:
        project = chapter.project
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="planning")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("planning")

        prev_chapters = list(
            Chapter.objects.filter(
                project=project, chapter_number__lt=chapter.chapter_number
            )
            .select_related("plan")
            .order_by("-chapter_number")[:5]
        )
        prev_chapters.reverse()
        prev_draft_ids = [c.active_draft_id for c in prev_chapters if c.active_draft_id and not (c.current_summary or "").strip()]
        prev_draft_map = {
            d.id: d.prose_content
            for d in DraftArtifact.objects.filter(id__in=prev_draft_ids).only("id", "prose_content")
        } if prev_draft_ids else {}
        recent_lines = []
        for c in prev_chapters:
            recap = (c.current_summary or "").strip()
            if not recap:
                prose = prev_draft_map.get(c.active_draft_id) or ""
                if prose.strip():
                    recap = prose.strip()[-240:]
                elif getattr(c, "plan", None) and c.plan.objectives:
                    recap = "; ".join(str(o) for o in c.plan.objectives[:2])
            recent_lines.append(f"- Ch {c.chapter_number} ({c.title or 'Untitled'}): {recap[:260]}")
        recent_ctx = "\n".join(recent_lines) or "- This is the opening chapter."

        total_ch = max(1, int(project.target_chapters or 1))
        pct = min(100, round(chapter.chapter_number / total_ch * 100))
        if pct <= 25:
            pacing_phase = f"Act 1 — Setup & Inciting Spark ({pct}% of {total_ch}-chapter story). Establish characters, premise, and momentum fast."
        elif pct <= 65:
            pacing_phase = f"Act 2 — Escalation & Turning Points ({pct}% of {total_ch}-chapter story). Deliver concrete relationship/plot milestones — DO NOT stall or repeat earlier props/scenes."
        elif pct <= 88:
            pacing_phase = f"Act 3 — Climax & Major Payoffs ({pct}% of {total_ch}-chapter story). Fulfill the core premise promises now with irreversible shifts, confessions, or decisive confrontations."
        else:
            pacing_phase = f"Act 4 — Finale & Resolution ({pct}% of {total_ch}-chapter story). Wrap up major arcs cleanly and deliver the ending promised in the premise — NO new filler arcs."

        characters = list(project.characters.values_list("name", "role", "goals")[:8])
        cast_ctx = "\n".join(f"- {n} ({r}): {(g or '')[:120]}" for n, r, g in characters) or "- None listed."

        bible = getattr(project, "bible", None)
        setting = bible.world_setting[:400] if bible else ""
        ledger = project.story_ledger or {}
        ledger_clean = {k: v for k, v in ledger.items() if k != "arc_summaries"}
        ledger_block = (
            f"\nStory Ledger (current canon state):\n{json.dumps(ledger_clean, ensure_ascii=False)}\n"
            if ledger_clean
            else ""
        )
        arc_rows = list(ArcSummary.objects.filter(project=project).order_by("-is_locked", "-end_chapter")[:8])
        if arc_rows:
            arc_rows.sort(key=lambda a: a.start_chapter)
            arc_lines = [
                f"- {a.range_label}{' [pinned]' if a.is_locked else ''}: {a.summary[:400]}"
                for a in arc_rows
                if a.summary
            ]
        else:
            arc_lines = [
                f"- {a.get('range', 'Arc')}: {str(a.get('summary', ''))[:400]}"
                for a in (ledger.get("arc_summaries") or [])[-6:]
                if isinstance(a, dict) and a.get("summary")
            ]
        arc_summary_block = (
            "\nLong-Horizon Arc Summaries:\n" + "\n".join(arc_lines) + "\n"
            if arc_lines
            else ""
        )
        # #6: Surface dormant plot threads & unused Chekhov's Guns so subplots aren't forgotten
        dormant_notes: List[str] = []
        for t in PlotThread.objects.filter(
            project=project, status__in=[PlotThread.Status.OPEN, PlotThread.Status.PROGRESSING]
        )[:15]:
            gap = chapter.chapter_number - (t.last_mentioned_chapter or t.setup_chapter or 0)
            if gap >= max(3, t.dormancy_threshold or 5):
                linked = list(Item.objects.filter(plot_thread=t, is_destroyed=False).values_list("name", flat=True)[:3])
                item_str = f" (linked item: {', '.join(linked)})" if linked else ""
                dormant_notes.append(f"- {t.title} [unmentioned {gap} chs]{item_str}")
        dormant_block = (
            "\nDormant Plot Threads / Chekhov's Guns (consider weaving back in):\n"
            + "\n".join(dormant_notes[:5])
            + "\n"
            if dormant_notes
            else ""
        )
        # #10: Pinned per-chapter author note
        chapter_note_block = (
            f"\nPinned Author Note for Chapter {chapter.chapter_number}:\n{chapter.author_notes.strip()}\n"
            if (chapter.author_notes or "").strip()
            else ""
        )
        target_words = project.target_words_per_chapter or 800
        steering_block = f"\nAuthor Steering Direction:\n{steering_note.strip()}\n" if steering_note.strip() else ""

        prompt = (
            "TASK: ARCHITECT_PLAN_CHAPTER\n"
            f"Novel: {project.title} | Genre: {project.genre} | Tone: {project.tone}\n"
            f"Core Premise & Promise (MUST deliver within total chapter count):\n{(project.premise or '').strip()[:600]}\n"
            f"Setting: {setting}\n"
            f"Chapter Number: {chapter.chapter_number} of {total_ch} ({pct}% through the entire novel)\n"
            f"Story Pacing Mandate: {pacing_phase}\n"
            f"Target Words: ~{target_words}\n"
            f"{ledger_block}"
            f"{arc_summary_block}"
            f"{dormant_block}"
            f"{chapter_note_block}"
            f"{steering_block}\n"
            f"Cast:\n{cast_ctx}\n\n"
            f"Recent Chapters:\n{recent_ctx}\n\n"
            "Design a crisp, concrete plan for this chapter that escalates the plot and advances the story's core arc.\n"
            "Return ONLY valid JSON with these exact keys:\n"
            "{\n"
            '  "title": "<evocative chapter title>",\n'
            '  "objectives": ["<2-3 concrete story goals>"],\n'
            '  "required_beats": ["<3-4 specific scene beats>"],\n'
            '  "prohibited_outcomes": ["<1-2 things NOT to do yet>"],\n'
            '  "scenes": [\n'
            '    {"scene_order": 1, "objective": "<specific goal>", "conflict": "<specific tension>", "estimated_words": <int>},\n'
            '    {"scene_order": 2, "objective": "<specific goal>", "conflict": "<specific tension>", "estimated_words": <int>}\n'
            "  ]\n"
            "}"
        )

        validated_plan, data = _generate_validated_json(
            adapter=adapter,
            prompt=prompt,
            system_prompt=(
                "You are the Lead Story Architect for a long-form serialized novel. "
                "Create escalating, non-repetitive chapter plans that honor continuity and advance time naturally. "
                "Respond with valid JSON only."
            ),
            schema_cls=_ArchitectPlanSchema,
            model=model_name,
            max_tokens=1500,
            temperature=0.4,
            retries=1,
            usage_ctx={"project": project, "role": "architect", "chapter_number": chapter.chapter_number},
        )

        plan, _ = ChapterPlan.objects.get_or_create(
            chapter=chapter,
            defaults={"target_words": target_words},
        )
        if data.get("title"):
            chapter.title = str(data["title"])[:200]
            chapter.save(update_fields=["title", "updated_at"])

        if isinstance(data.get("objectives"), list) and data["objectives"]:
            plan.objectives = [str(o) for o in data["objectives"][:5]]
        if isinstance(data.get("required_beats"), list) and data["required_beats"]:
            plan.required_beats = [str(b) for b in data["required_beats"][:6]]
        if isinstance(data.get("prohibited_outcomes"), list) and data["prohibited_outcomes"]:
            plan.prohibited_outcomes = [str(p) for p in data["prohibited_outcomes"][:4]]
        plan.target_words = target_words
        plan.status = ChapterPlan.Status.APPROVED
        plan.save()

        scenes_data = data.get("scenes")
        if isinstance(scenes_data, list) and scenes_data:
            plan.scenes.all().delete()
            half = max(350, target_words // max(1, len(scenes_data)))
            for idx, sc in enumerate(scenes_data[:3], start=1):
                if not isinstance(sc, dict):
                    continue
                ScenePlan.objects.create(
                    chapter_plan=plan,
                    scene_order=idx,
                    objective=str(sc.get("objective") or f"Advance Chapter {chapter.chapter_number}"),
                    conflict=str(sc.get("conflict") or "Escalating conflict"),
                    estimated_words=int(sc.get("estimated_words") or half),
                )

        return plan


class ReaderCriticAgent:
    """Evaluates a chapter draft via a configurable 1–3 persona Reader Panel plus readability metrics."""

    @staticmethod
    def _review_single(
        chapter: Chapter,
        prose: str,
        steering_note: str,
        adapter: BaseProviderAdapter,
        model_name: Optional[str],
        readability_stats: Dict[str, Any],
        persona: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        project = chapter.project
        steering_block = f"\nAuthor Steering Direction:\n{steering_note.strip()}\n" if steering_note.strip() else ""
        rubric_block = format_quality_rubric_block(project)

        persona_block = ""
        persona_label = "Default Reader"
        sys_role = "You are a sharp, fair serial-fiction reader critic."
        if persona:
            p_name = str(persona.get("name") or "Reader").strip()
            p_age = str(persona.get("age") or "").strip()
            p_gender = str(persona.get("gender") or "").strip()
            p_bg = str(persona.get("background") or "").strip()
            p_traits = str(persona.get("personality") or "").strip()
            demo = ", ".join(x for x in [p_gender, f"{p_age} years old" if p_age else "", p_bg] if x)
            persona_label = f"{p_name} ({demo})" if demo else p_name
            persona_block = (
                f"\nYOUR READER PERSONA: {persona_label}\n"
                f"Personality & Tastes: {p_traits or 'Expects engaging flow, clear prose, and rewarding stakes.'}\n"
                "Judge the chapter strictly through this persona's eyes (what keeps YOU reading vs what makes YOU drop it).\n"
            )
            sys_role = f"You are {persona_label}. React honestly in character when scoring this chapter."

        read_block = (
            f"\nReadability Telemetry (measured): avg sentence {readability_stats['avg_sentence_words']} words, "
            f"avg paragraph {readability_stats['avg_paragraph_words']} words, "
            f"walls-of-text (>120w) {readability_stats['long_paragraph_count']}, "
            f"baseline ease-of-read {readability_stats['ease_score']}/10.\n"
        )

        prompt = (
            "TASK: READER_CRITIC_REVIEW\n"
            f"Novel: {project.title} | Genre: {project.genre} | Tone: {project.tone}\n"
            f"Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}\n"
            f"{persona_block}"
            f"{read_block}"
            f"{steering_block}"
            f"{rubric_block}\n"
            "Read the chapter draft below and score BOTH story enjoyment and readability / easy-to-read clarity.\n"
            "Return ONLY valid JSON with these exact keys:\n"
            "{\n"
            '  "score": <integer 1-10 overall satisfaction>,\n'
            '  "hook_strength": <integer 1-10>,\n'
            '  "pacing": <integer 1-10>,\n'
            '  "emotional_payoff": <integer 1-10>,\n'
            '  "readability": <integer 1-10 easy to read, clear flow, no walls of text>,\n'
            '  "reaction": "<1 short sentence reaction in persona voice>",\n'
            '  "strengths": [<1-3 short bullets>],\n'
            '  "weaknesses": [<1-3 concrete issues to fix>],\n'
            '  "revision_instructions": "<concise directive for the Editor to improve THIS chapter>",\n'
            '  "next_chapter_note": "<1 sentence lesson to carry into the NEXT chapter>"\n'
            "}\n\n"
            "CHAPTER DRAFT:\n"
            f"{prose}"
        )

        resp = adapter.generate_text(
            prompt=prompt,
            system_prompt=(
                f"{sys_role} Score strictly (7 = solid publishable chapter, 8+ = compelling, <=6 = needs revision). "
                "Always factor readability / clarity into your overall score. Respond with valid JSON only."
            ),
            model=model_name,
            max_tokens=1500,
            temperature=0.25 if persona else 0.2,
            response_format={"type": "json_object"},
        )
        record_agent_usage(project, "reader", resp, chapter_number=chapter.chapter_number, adapter=adapter)
        data = _extract_json_object(resp.content)

        def _score(key: str, default: int = 7) -> int:
            try:
                return max(1, min(10, int(data.get(key, default))))
            except (TypeError, ValueError):
                return default

        return {
            "persona": persona_label,
            "score": _score("score", 7),
            "hook_strength": _score("hook_strength", 7),
            "pacing": _score("pacing", 7),
            "emotional_payoff": _score("emotional_payoff", 7),
            "readability": _score("readability", readability_stats["ease_score"]),
            "reaction": str(data.get("reaction") or "").strip(),
            "strengths": [str(s) for s in (data.get("strengths") or [])][:4],
            "weaknesses": [str(w) for w in (data.get("weaknesses") or [])][:4],
            "revision_instructions": str(data.get("revision_instructions") or "").strip(),
            "next_chapter_note": str(data.get("next_chapter_note") or "").strip(),
        }

    @classmethod
    def review(
        cls,
        chapter: Chapter,
        prose: str,
        steering_note: str = "",
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> Dict[str, Any]:
        project = chapter.project
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="critique")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("critique")

        readability_stats = compute_readability_metrics(prose)
        raw_personas = getattr(project, "reader_personas", None) or []
        active_personas = [
            p for p in raw_personas
            if isinstance(p, dict) and p.get("enabled", True) and (p.get("name") or p.get("personality") or p.get("background"))
        ][:3]

        if not active_personas:
            single = cls._review_single(chapter, prose, steering_note, adapter, model_name, readability_stats, persona=None)
            single["readability_metrics"] = readability_stats
            single["persona_reviews"] = []
            return single

        reviews: List[Dict[str, Any]] = [
            cls._review_single(chapter, prose, steering_note, adapter, model_name, readability_stats, persona=p)
            for p in active_personas
        ]

        def _avg(field: str) -> int:
            return max(1, min(10, round(sum(r[field] for r in reviews) / len(reviews))))

        def _dedupe(items: List[str], limit: int = 5) -> List[str]:
            out: List[str] = []
            seen = set()
            for it in items:
                s = str(it).strip()
                if s and s.lower() not in seen:
                    seen.add(s.lower())
                    out.append(s)
                if len(out) >= limit:
                    break
            return out

        strengths = _dedupe([s for r in reviews for s in r.get("strengths") or []], limit=5)
        weaknesses = _dedupe([w for r in reviews for w in r.get("weaknesses") or []], limit=5)
        rev_notes = _dedupe([f"[{r['persona']}] {r['revision_instructions']}" for r in reviews if r.get("revision_instructions")], limit=3)
        next_notes = _dedupe([r["next_chapter_note"] for r in reviews if r.get("next_chapter_note")], limit=2)

        return {
            "score": _avg("score"),
            "hook_strength": _avg("hook_strength"),
            "pacing": _avg("pacing"),
            "emotional_payoff": _avg("emotional_payoff"),
            "readability": _avg("readability"),
            "readability_metrics": readability_stats,
            "strengths": strengths,
            "weaknesses": weaknesses,
            "revision_instructions": " | ".join(rev_notes),
            "next_chapter_note": " ".join(next_notes),
            "persona_reviews": reviews,
        }


class EditorRevisionAgent:
    """Revises a chapter draft to resolve Editor continuity issues and Reader critique."""

    @staticmethod
    def revise(
        chapter: Chapter,
        prose: str,
        findings: List[ContinuityFinding],
        reader_critique: Dict[str, Any],
        steering_note: str = "",
        adapter: Optional[BaseProviderAdapter] = None,
        repeated_phrases: Optional[List[str]] = None,
    ) -> str:
        project = chapter.project
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="copilot")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("copilot")

        plan = getattr(chapter, "plan", None)
        target_words = plan.target_words if plan else project.target_words_per_chapter
        actual_words = len((prose or "").split())
        sized_words = int(max(target_words, actual_words) * 1.35)
        max_tokens = max(4000, BudgetCalculator.estimate_output_tokens(target_words=sized_words))

        findings_text = "\n".join(
            f"- [{f.severity.upper()} / {f.category}] {f.claim} — Fix: {f.suggested_action}"
            for f in findings[:10]
        ) or "- No continuity blockers flagged."

        weaknesses_text = "\n".join(
            f"- {w}" for w in (reader_critique.get("weaknesses") or [])
        ) or "- Tighten prose and sharpen tension."

        repetition_block = ""
        if repeated_phrases:
            rep_lines = "\n".join(f'- "{p}"' for p in repeated_phrases[:6])
            repetition_block = (
                "\nRepeated Phrases to Vary / Eliminate:\n"
                f"{rep_lines}\n"
            )

        tolerance = getattr(plan, "tolerance_percent", None) or getattr(project, "tolerance_percent", 15)
        length_directive = compute_word_count_directive(len((prose or "").split()), target_words, tolerance)
        length_block = f"\nLength Adjustment:\n- {length_directive}\n" if length_directive else ""

        steering_block = (
            f"\nAuthor Steering Direction (highest priority):\n{steering_note.strip()}\n"
            if steering_note.strip()
            else ""
        )
        chapter_note_block = (
            f"\nPinned Author Note for Chapter {chapter.chapter_number}:\n{chapter.author_notes.strip()}\n"
            if (chapter.author_notes or "").strip()
            else ""
        )

        prompt = (
            f"TASK: EDITOR_REVISE_CHAPTER\n"
            f"Novel: {project.title} | Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}\n"
            f"Target length: ~{target_words} words (keep pacing tight and engaging).\n"
            f"{steering_block}"
            f"{chapter_note_block}\n"
            "Editor Continuity & Quality Findings:\n"
            f"{findings_text}\n\n"
            "Reader Critic Weaknesses:\n"
            f"{weaknesses_text}\n"
            f"{repetition_block}"
            f"{length_block}\n"
            f"Revision Directive:\n{reader_critique.get('revision_instructions') or 'Improve clarity, pacing, voice, and hook.'}\n\n"
            "Revise the chapter below. Preserve core plot events and strong lines while fixing every listed issue. "
            "Output ONLY the revised narrative prose (no commentary, no preamble).\n\n"
            "CURRENT DRAFT:\n"
            f"{prose}"
        )

        resp = adapter.generate_text(
            prompt=prompt,
            system_prompt=(
                "You are a senior fiction editor polishing a serialized novel chapter. "
                "Return only the complete revised chapter prose."
            ),
            model=model_name,
            max_tokens=max_tokens,
            temperature=0.6,
        )
        record_agent_usage(project, "editor", resp, chapter_number=chapter.chapter_number, adapter=adapter)
        revised = (resp.content or "").strip()
        if (resp.raw_metadata or {}).get("finish_reason") == "length":
            logger.warning(
                "Editor revision hit max_tokens=%d on Ch %s (got %d words); preserving previous draft to avoid truncation.",
                max_tokens,
                chapter.chapter_number,
                len(revised.split()),
            )
            return prose
        return revised if len(revised.split()) >= 50 else prose


class WorldStewardAgent:
    """Maintains the genre-agnostic Story Ledger and auto-promotes recurring entities into CanonGraph."""

    @classmethod
    def update_from_chapter(
        cls,
        project: Project,
        chapter: Chapter,
        prose: str,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> Dict[str, Any]:
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="extraction")

        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("extraction")

        # Collect names AND Character.aliases for alias-aware fuzzy deduplication
        existing_chars: List[str] = []
        for ch_name, ch_aliases in project.characters.values_list("name", "aliases"):
            existing_chars.append(ch_name)
            if isinstance(ch_aliases, list):
                existing_chars.extend(str(a) for a in ch_aliases if a)
        existing_factions: List[str] = list(project.factions.values_list("name", flat=True))
        existing_locs: List[str] = list(project.locations.values_list("name", flat=True))
        current_ledger = project.story_ledger or {}

        prompt = (
            "TASK: WORLD_STEWARD_UPDATE\n"
            f"Novel: {project.title} | Genre: {project.genre} | Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}\n"
            f"Current Story Ledger: {json.dumps(current_ledger, ensure_ascii=False)}\n"
            f"Known Characters: {sorted(existing_chars)[:25]}\n"
            f"Known Factions/Groups: {sorted(existing_factions)[:20]}\n"
            f"Known Locations: {sorted(existing_locs)[:20]}\n\n"
            "From the chapter below, update the genre-appropriate Story Ledger and list ONLY brand-new important recurring "
            "characters, factions/groups, or locations worth tracking in the story graph.\n"
            "Return ONLY valid JSON:\n"
            "{\n"
            '  "ledger": {\n'
            '    "date": "<in-story date, season, day, or era>",\n'
            '    "current_arc": "<short arc title>",\n'
            '    "resources": "<key resources/standing relevant to this genre (e.g. cash, mana, clues, allies)>",\n'
            '    "stakes": "<active pressure, debt, threat, or countdown>",\n'
            '    "position": "<protagonist status/rank/power/net worth>",\n'
            '    "holdings": ["<up to 8 key assets, items, holdings, or controlled groups>"],\n'
            '    "summary_note": "<1 concise status line>"\n'
            "  },\n"
            '  "new_characters": [{"name": "", "role": "ally|antagonist|neutral", "goals": "", "traits": []}],\n'
            '  "new_factions": [{"name": "", "goals": "", "resources": ""}],\n'
            '  "new_locations": [{"name": "", "region": "", "description": ""}],\n'
            '  "relationship_updates": [{"source": "", "target": "", "relationship_type": "", "dynamic_status": "friendly|hostile|tense|neutral|complex", "description": ""}],\n'
            '  "character_status_updates": [{"name": "", "wounds_status": ""}]\n'
            "}\n\n"
            "CHAPTER PROSE:\n"
            f"{prose[:5000]}"
        )

        validated, data = _generate_validated_json(
            adapter=adapter,
            prompt=prompt,
            system_prompt=(
                "You are the Story World Steward tracking timeline, state, and new recurring entities. "
                "Do not duplicate existing names or aliases. Respond with valid JSON only."
            ),
            schema_cls=_WorldStewardSchema,
            model=model_name,
            max_tokens=1600,
            temperature=0.1,
            retries=1,
            usage_ctx={"project": project, "role": "steward", "chapter_number": chapter.chapter_number},
        )

        ledger_in = data.get("ledger")
        if isinstance(ledger_in, dict) and ledger_in:
            merged = {
                "date": str(ledger_in.get("date") or current_ledger.get("date") or "").strip(),
                "current_arc": str(ledger_in.get("current_arc") or current_ledger.get("current_arc") or "").strip(),
                "resources": str(
                    ledger_in.get("resources")
                    or ledger_in.get("cash")
                    or current_ledger.get("resources")
                    or current_ledger.get("cash")
                    or ""
                ).strip(),
                "stakes": str(
                    ledger_in.get("stakes")
                    or ledger_in.get("debt_ratio")
                    or current_ledger.get("stakes")
                    or current_ledger.get("debt_ratio")
                    or ""
                ).strip(),
                "position": str(
                    ledger_in.get("position")
                    or ledger_in.get("net_worth")
                    or current_ledger.get("position")
                    or current_ledger.get("net_worth")
                    or ""
                ).strip(),
                "holdings": [str(h)[:80] for h in (ledger_in.get("holdings") or current_ledger.get("holdings") or [])][:10],
                "summary_note": str(ledger_in.get("summary_note") or "").strip()[:240],
                "last_chapter": chapter.chapter_number,
            }
            project.story_ledger = merged
            project.save(update_fields=["story_ledger", "updated_at"])

        role_map = {
            "protagonist": CharacterRole.PROTAGONIST,
            "antagonist": CharacterRole.ANTAGONIST,
            "ally": CharacterRole.ALLY,
            "neutral": CharacterRole.NEUTRAL,
        }
        added_chars, added_factions, added_locs = [], [], []

        for c in (data.get("new_characters") or [])[:4]:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()[:120]
            if not name or _is_duplicate_entity(name, existing_chars):
                continue
            Character.objects.create(
                project=project,
                name=name,
                role=role_map.get(str(c.get("role") or "neutral").lower(), CharacterRole.NEUTRAL),
                goals=str(c.get("goals") or "")[:400],
                traits=[str(t)[:40] for t in (c.get("traits") or [])][:4],
            )
            existing_chars.append(name)
            added_chars.append(name)

        for f in (data.get("new_factions") or [])[:3]:
            if not isinstance(f, dict):
                continue
            name = str(f.get("name") or "").strip()[:120]
            if not name or _is_duplicate_entity(name, existing_factions):
                continue
            Faction.objects.create(
                project=project,
                name=name,
                goals=str(f.get("goals") or "")[:400],
                resources=str(f.get("resources") or "")[:300],
            )
            existing_factions.append(name)
            added_factions.append(name)

        for loc in (data.get("new_locations") or [])[:2]:
            if not isinstance(loc, dict):
                continue
            name = str(loc.get("name") or "").strip()[:120]
            if not name or _is_duplicate_entity(name, existing_locs):
                continue
            Location.objects.create(
                project=project,
                name=name,
                region=str(loc.get("region") or "")[:120],
                description=str(loc.get("description") or "")[:400],
            )
            existing_locs.append(name)
            added_locs.append(name)

        # #5: Auto-evolve pairwise CharacterRelationship dynamics & character wounds/status
        valid_statuses = {c[0] for c in CharacterRelationship.DynamicStatus.choices}
        updated_rels = 0
        for rel in (data.get("relationship_updates") or [])[:5]:
            if not isinstance(rel, dict):
                continue
            src = find_project_character(project, str(rel.get("source") or "").strip())
            tgt = find_project_character(project, str(rel.get("target") or "").strip())
            if not src or not tgt or src.id == tgt.id:
                continue
            dyn = str(rel.get("dynamic_status") or "neutral").lower().strip()
            if dyn not in valid_statuses:
                dyn = CharacterRelationship.DynamicStatus.NEUTRAL
            CharacterRelationship.objects.update_or_create(
                project=project,
                source_character=src,
                target_character=tgt,
                defaults={
                    "relationship_type": str(rel.get("relationship_type") or "Acquaintance")[:60],
                    "dynamic_status": dyn,
                    "description": str(rel.get("description") or "")[:300],
                },
            )
            updated_rels += 1

        updated_statuses = 0
        for su in (data.get("character_status_updates") or [])[:5]:
            if not isinstance(su, dict):
                continue
            ch_obj = find_project_character(project, str(su.get("name") or "").strip())
            if not ch_obj:
                continue
            wounds = str(su.get("wounds_status") or "").strip()[:240]
            if wounds:
                ch_obj.wounds_status = wounds
                ch_obj.save(update_fields=["wounds_status", "updated_at"])
                updated_statuses += 1

        return {
            "ledger": project.story_ledger,
            "added_characters": added_chars,
            "added_factions": added_factions,
            "added_locations": added_locs,
            "updated_relationships": updated_rels,
            "updated_statuses": updated_statuses,
        }


class AutonomousNovelRunner:
    """Orchestrates continuous Architect -> Writer -> Editor -> Reader loops up to auto_run_target_chapter."""

    MAX_LOG_ENTRIES = 120

    @classmethod
    def touch_heartbeat(cls, project: Project):
        now = timezone.now()
        Project.objects.filter(id=project.id).update(auto_run_heartbeat=now)
        project.auto_run_heartbeat = now

    @classmethod
    def cleanup_superseded_findings(cls, chapter: Chapter, active_draft_id):
        """Marks OPEN continuity findings belonging to older drafts of this chapter as SUPERSEDED."""
        if not active_draft_id:
            return 0
        return ContinuityFinding.objects.filter(
            project_id=chapter.project_id,
            chapter=chapter,
            status=FindingStatus.OPEN,
        ).exclude(draft_id=active_draft_id).update(status=FindingStatus.SUPERSEDED)

    @classmethod
    def recover_if_stale(cls, project: Project) -> bool:
        """If DB says RUNNING but no live thread exists in this process, pause cleanly instead of hanging."""
        if project.auto_run_status != Project.AutoRunStatus.RUNNING:
            return False
        if cls._is_thread_alive(project.id):
            return False
        project.auto_run_status = Project.AutoRunStatus.PAUSED
        project.auto_run_stop_requested = True
        project.save(update_fields=["auto_run_status", "auto_run_stop_requested", "updated_at"])
        cls.log_event(
            project,
            "system",
            "Server restarted while Auto-Run was active — paused safely. Click Resume Auto-Run to continue.",
            chapter_number=project.auto_run_current_chapter or None,
        )
        return True

    @classmethod
    def log_event(
        cls,
        project: Project,
        role: str,
        message: str,
        chapter_number: Optional[int] = None,
        detail: str = "",
    ):
        """Persists a timestamped thought/activity entry to the indexed AgentLog table."""
        try:
            AgentLog.objects.create(
                project_id=project.id,
                chapter_number=chapter_number,
                role=str(role)[:24],
                message=str(message)[:1000],
                detail=str(detail)[:2000],
            )
            cls.touch_heartbeat(project)
        except Exception:
            logger.debug("Failed to persist AgentLog entry", exc_info=True)

    @staticmethod
    def _should_stop(project_id) -> bool:
        proj = Project.objects.filter(id=project_id).values(
            "auto_run_stop_requested", "auto_run_status"
        ).first()
        if not proj:
            return True
        return bool(proj["auto_run_stop_requested"]) or proj["auto_run_status"] != Project.AutoRunStatus.RUNNING

    @staticmethod
    def _is_thread_alive(project_id) -> bool:
        key = str(project_id)
        with _RUNNER_LOCK:
            t = _ACTIVE_RUNNERS.get(key)
            return bool(t and t.is_alive())

    @classmethod
    def start_background(cls, project: Project, user) -> bool:
        """Marks project RUNNING and launches a single background worker thread if not already running."""
        key = str(project.id)
        with _RUNNER_LOCK:
            existing = _ACTIVE_RUNNERS.get(key)
            if existing and existing.is_alive():
                return False

            project.auto_run_status = Project.AutoRunStatus.RUNNING
            project.auto_run_stop_requested = False
            project.auto_run_error = ""
            project.auto_run_heartbeat = timezone.now()
            project.save(
                update_fields=[
                    "auto_run_status",
                    "auto_run_stop_requested",
                    "auto_run_error",
                    "auto_run_heartbeat",
                    "updated_at",
                ]
            )

            cls.log_event(
                project,
                "system",
                f"Auto-Run started (target: Ch {project.auto_run_target_chapter}, quality gate: {project.auto_run_quality_threshold}/10).",
            )
            thread = threading.Thread(
                target=cls._run_batch_thread,
                args=(str(project.id), user.pk),
                name=f"taletomo-autorun-{key[:8]}",
                daemon=True,
            )
            _ACTIVE_RUNNERS[key] = thread
            thread.start()
            return True

    @classmethod
    def dispatch_autorun(cls, project: Project, user, prefer_celery: Optional[bool] = None) -> tuple[bool, str]:
        """Dispatches Auto-Run via Celery queue when broker is configured, otherwise local daemon thread."""
        from django.conf import settings

        use_celery = prefer_celery
        if use_celery is None:
            broker = bool(getattr(settings, "CELERY_BROKER_URL", ""))
            eager = bool(getattr(settings, "CELERY_ALWAYS_EAGER", False))
            flag = bool(getattr(settings, "AUTO_RUN_USE_CELERY", False))
            use_celery = flag and broker and not eager

        if use_celery:
            try:
                from taletomo.generation.tasks import run_autorun_batch_task

                project.auto_run_status = Project.AutoRunStatus.RUNNING
                project.auto_run_stop_requested = False
                project.auto_run_error = ""
                project.auto_run_heartbeat = timezone.now()
                project.save(
                    update_fields=[
                        "auto_run_status",
                        "auto_run_stop_requested",
                        "auto_run_error",
                        "auto_run_heartbeat",
                        "updated_at",
                    ]
                )
                run_autorun_batch_task.delay(str(project.id), user.pk)
                cls.log_event(
                    project,
                    "system",
                    f"Auto-Run queued on Celery worker (target: Ch {project.auto_run_target_chapter}, gate: {project.auto_run_quality_threshold}/10).",
                )
                return True, "celery"
            except Exception as exc:
                logger.warning("Celery Auto-Run dispatch failed, falling back to thread: %s", exc)

        started = cls.start_background(project, user)
        return started, "thread"

    @classmethod
    def request_pause(cls, project: Project):
        project.auto_run_stop_requested = True
        project.auto_run_status = Project.AutoRunStatus.PAUSED
        project.save(update_fields=["auto_run_stop_requested", "auto_run_status", "updated_at"])
        cls.log_event(project, "system", "Pause requested by author — halting after current step.")

    @classmethod
    def request_stop(cls, project: Project):
        project.auto_run_stop_requested = True
        project.auto_run_status = Project.AutoRunStatus.STOPPED
        project.save(update_fields=["auto_run_stop_requested", "auto_run_status", "updated_at"])
        cls.log_event(project, "system", "Stop requested by author — switching to Manual Mode.")

    @classmethod
    def _run_batch_thread(cls, project_id: str, user_id: int):
        close_old_connections()
        try:
            cls.run_batch(project_id=project_id, user_id=user_id)
        finally:
            close_old_connections()
            with _RUNNER_LOCK:
                _ACTIVE_RUNNERS.pop(project_id, None)

    @classmethod
    def _inject_steering_into_plan(cls, chapter: Chapter, steering_note: str):
        plan = getattr(chapter, "plan", None)
        if not plan or not steering_note.strip():
            return
        marker = f"Author Direction: {steering_note.strip()[:400]}"
        reqs = list(plan.continuity_requirements or [])
        if marker not in reqs:
            reqs = [r for r in reqs if not str(r).startswith("Author Direction:")]
            reqs.append(marker)
            plan.continuity_requirements = reqs
            plan.save(update_fields=["continuity_requirements", "updated_at"])

    @classmethod
    def _carry_lesson_forward(cls, project: Project, chapter_number: int, lesson: str):
        if not lesson.strip():
            return
        next_ch = Chapter.objects.filter(project=project, chapter_number=chapter_number + 1).first()
        if not next_ch:
            return
        plan = getattr(next_ch, "plan", None)
        if not plan:
            return
        marker = f"Reader Feedback (Ch {chapter_number}): {lesson.strip()[:300]}"
        reqs = list(plan.continuity_requirements or [])
        if marker not in reqs:
            reqs.append(marker)
            plan.continuity_requirements = reqs
            plan.save(update_fields=["continuity_requirements", "updated_at"])

    @classmethod
    def preflight_check(cls, project: Project, user) -> tuple[bool, str]:
        """Validates provider credentials, budget limits, and target before starting Auto-Run."""
        if (project.auto_run_target_chapter or 0) < 1:
            return False, "Target chapter must be at least 1."
        try:
            adapter = ProviderGateway.get_adapter(user=user, project=project)
        except Exception as exc:
            return False, f"Provider setup error: {exc}"
        cfg = getattr(adapter, "config", None)
        if cfg and getattr(cfg, "provider_type", "fake") != "fake":
            if not cfg.get_api_key():
                return False, f"Provider '{cfg.name}' is missing an API key. Add it in AI providers."
            allowed, reason = cfg.check_budget_limits(user=user)
            if not allowed:
                return False, f"Budget cap reached: {reason}"
        return True, ""

    @classmethod
    def ensure_chapter_title(
        cls,
        chapter: Chapter,
        prose: str,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> str:
        """Replaces blank or generic 'Chapter N' titles with a concise evocative title."""
        if not is_generic_chapter_title(chapter.title):
            return chapter.title
        project = chapter.project
        if adapter is None:
            adapter = ProviderGateway.get_adapter(user=project.owner, project=project)
        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("extraction")
        resp = adapter.generate_text(
            prompt=(
                f"Generate ONE short evocative chapter title (2-6 words, no quotes, no 'Chapter {chapter.chapter_number}:' prefix) "
                f"for this chapter of '{project.title}':\n\n{(prose or '')[:1600]}"
            ),
            system_prompt="Output only the chapter title text.",
            model=model_name,
            max_tokens=40,
            temperature=0.5,
        )
        record_agent_usage(project, "architect", resp, chapter_number=chapter.chapter_number, adapter=adapter)
        candidate = (resp.content or "").strip().strip('"\'').splitlines()[0].strip()[:180]
        candidate = re.sub(r"^(?:chapter|ch\.?)\s*\d+\s*[:\-–—]?\s*", "", candidate, flags=re.IGNORECASE).strip()
        if candidate and not is_generic_chapter_title(candidate):
            chapter.title = candidate
            chapter.save(update_fields=["title", "updated_at"])
        return chapter.title

    @classmethod
    def maybe_save_backup_snapshot(
        cls,
        project: Project,
        chapter_number: int,
        interval: int = 25,
        keep: int = 5,
    ) -> Optional[str]:
        """Saves a checksummed JSON backup snapshot every N chapters, keeping the latest `keep` files."""
        if chapter_number <= 0 or chapter_number % interval != 0:
            return None
        from pathlib import Path
        from django.conf import settings
        from taletomo.exporting.services import ExportService

        backup_dir = Path(settings.BASE_DIR) / "storage" / "backups" / str(project.id)
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = timezone.now().strftime("%Y%m%d_%H%M%S")
        out_path = backup_dir / f"backup_ch{chapter_number:04d}_{ts}.json"
        payload = ExportService.export_json_backup(project)
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

        snapshots = sorted(backup_dir.glob("backup_ch*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in snapshots[keep:]:
            try:
                old.unlink()
            except OSError:
                pass

        cls.log_event(
            project,
            "system",
            f"Saved automatic JSON backup snapshot at Chapter {chapter_number}.",
            chapter_number=chapter_number,
            detail=out_path.name,
        )
        return str(out_path)

    @classmethod
    def get_project_usage_summary(cls, project: Project) -> Dict[str, Any]:
        """Aggregates Writer GenerationJob usage + direct AgentUsage rows into true total spend."""
        from decimal import Decimal
        from django.db.models import Count, Sum

        writer_agg = GenerationJob.objects.filter(project=project).aggregate(
            tokens=Sum("confirmed_tokens"),
            cost=Sum("confirmed_cost"),
            calls=Count("id"),
        )
        writer_tokens = int(writer_agg["tokens"] or 0)
        writer_cost = Decimal(str(writer_agg["cost"] or "0"))
        writer_calls = int(writer_agg["calls"] or 0)

        agent_rows = list(
            AgentUsage.objects.filter(project=project)
            .values("role")
            .annotate(tokens=Sum("total_tokens"), cost=Sum("cost_usd"), calls=Count("id"))
            .order_by("-tokens")
        )
        agent_tokens = sum(int(r["tokens"] or 0) for r in agent_rows)
        agent_cost = sum((Decimal(str(r["cost"] or "0")) for r in agent_rows), Decimal("0"))

        by_role: List[Dict[str, Any]] = []
        if writer_tokens or writer_cost or writer_calls:
            by_role.append({
                "role": "writer",
                "tokens": writer_tokens,
                "cost_usd": float(writer_cost),
                "calls": writer_calls,
            })
        for r in agent_rows:
            by_role.append({
                "role": r["role"],
                "tokens": int(r["tokens"] or 0),
                "cost_usd": float(Decimal(str(r["cost"] or "0"))),
                "calls": int(r["calls"] or 0),
            })
        by_role.sort(key=lambda x: (-x["tokens"], x["role"]))

        approved_count = project.chapters.filter(status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]).count()
        total_tokens = writer_tokens + agent_tokens
        total_cost = writer_cost + agent_cost
        return {
            "total_tokens": total_tokens,
            "writer_tokens": writer_tokens,
            "agent_tokens": agent_tokens,
            "total_cost_usd": float(total_cost),
            "avg_tokens": int(total_tokens / approved_count) if approved_count else 0,
            "by_role": by_role,
        }

    @classmethod
    def _sync_ledger_arc_summaries(cls, project: Project) -> None:
        rows = list(ArcSummary.objects.filter(project=project).order_by("-end_chapter")[:12])
        rows.sort(key=lambda a: a.start_chapter)
        ledger = dict(project.story_ledger or {})
        ledger["arc_summaries"] = [
            {"range": a.range_label, "summary": a.summary[:600], "locked": a.is_locked}
            for a in rows
        ]
        project.story_ledger = ledger
        project.save(update_fields=["story_ledger", "updated_at"])

    @classmethod
    def regenerate_arc_summary(
        cls,
        project: Project,
        start_ch: int,
        end_ch: int,
        adapter: Optional[BaseProviderAdapter] = None,
        force: bool = False,
    ) -> Optional[str]:
        """Generates or refreshes an ArcSummary row (honors is_locked unless force=True)."""
        existing = ArcSummary.objects.filter(
            project=project, start_chapter=start_ch, end_chapter=end_ch
        ).first()
        if existing and existing.is_locked and not force:
            return existing.summary

        chapters = list(
            Chapter.objects.filter(
                project=project,
                chapter_number__gte=start_ch,
                chapter_number__lte=end_ch,
            )
            .order_by("chapter_number")
            .values("chapter_number", "title", "current_summary")
        )
        if not chapters:
            return None
        digest = "\n".join(
            f"- Ch {c['chapter_number']} ({c['title'] or 'Untitled'}): {(c['current_summary'] or '')[:180]}"
            for c in chapters
        )
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="extraction")
        model_name = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            model_name = adapter.config.get_model_for_task("extraction")
        resp = adapter.generate_text(
            prompt=(
                f"Summarize Chapters {start_ch}–{end_ch} of '{project.title}' in 3–5 concise sentences "
                "capturing key wins, losses, irreversible twists, and unresolved promises:\n\n"
                f"{digest}"
            ),
            system_prompt="You are a concise story archivist. Output only the summary paragraph.",
            model=model_name,
            max_tokens=400,
            temperature=0.2,
        )
        record_agent_usage(project, "archivist", resp, chapter_number=end_ch, adapter=adapter)
        summary = (resp.content or "").strip()
        if not summary:
            return None
        ArcSummary.objects.update_or_create(
            project=project,
            start_chapter=start_ch,
            end_chapter=end_ch,
            defaults={"summary": summary[:1200]},
        )
        cls._sync_ledger_arc_summaries(project)
        cls.log_event(
            project,
            "system",
            f"Saved long-horizon Arc Summary for Ch {start_ch}–{end_ch}.",
            chapter_number=end_ch,
            detail=summary[:300],
        )
        return summary

    @classmethod
    def maybe_update_arc_summary(
        cls,
        project: Project,
        chapter_number: int,
        adapter: Optional[BaseProviderAdapter] = None,
        interval: int = 25,
    ) -> Optional[str]:
        """Rolls up every N chapters into an editable, lockable ArcSummary for long-horizon coherence."""
        if chapter_number <= 0 or chapter_number % interval != 0:
            return None
        start_ch = max(1, chapter_number - interval + 1)
        return cls.regenerate_arc_summary(
            project=project,
            start_ch=start_ch,
            end_ch=chapter_number,
            adapter=adapter,
            force=False,
        )

    @classmethod
    def _recent_chapter_texts(cls, project: Project, chapter_number: int, limit: int = 5) -> List[str]:
        prev_ids = list(
            Chapter.objects.filter(
                project=project,
                chapter_number__lt=chapter_number,
                active_draft_id__isnull=False,
            )
            .order_by("-chapter_number")[:limit]
            .values_list("active_draft_id", flat=True)
        )
        if not prev_ids:
            return []
        return list(
            DraftArtifact.objects.filter(id__in=prev_ids).values_list("prose_content", flat=True)
        )

    @classmethod
    def run_chapter_cycle(
        cls,
        project: Project,
        chapter: Chapter,
        user,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> Dict[str, Any]:
        """Executes a Manager-orchestrated specialist workflow on a single chapter."""
        project.refresh_from_db()
        planning_adapter = adapter or ProviderGateway.get_adapter_with_fallback(user=user, project=project, task="planning")
        drafting_adapter = adapter or ProviderGateway.get_adapter_with_fallback(user=user, project=project, task="drafting")
        critique_adapter = adapter or ProviderGateway.get_adapter_with_fallback(user=user, project=project, task="critique")
        copilot_adapter = adapter or ProviderGateway.get_adapter_with_fallback(user=user, project=project, task="copilot")
        extraction_adapter = adapter or ProviderGateway.get_adapter_with_fallback(user=user, project=project, task="extraction")

        AutoPilotService.ensure_chapter_contract(chapter)
        needs_arch = ArchitectPlannerAgent.needs_planning(chapter)
        existing_draft = None
        if chapter.active_draft_id:
            existing_draft = DraftArtifact.objects.filter(id=chapter.active_draft_id, chapter=chapter).first()
        has_draft = bool(existing_draft and existing_draft.prose_content.strip())

        # 0. MANAGER AGENT: decide which specialists to dispatch and in what order
        project.auto_run_current_chapter = chapter.chapter_number
        project.auto_run_last_feedback = {
            **(project.auto_run_last_feedback or {}),
            "chapter_number": chapter.chapter_number,
            "stage": "managing",
            "updated_at": timezone.now().isoformat(),
        }
        project.save(update_fields=["auto_run_current_chapter", "auto_run_last_feedback", "updated_at"])

        plan_decision = ManagerAgent.decide_workflow(
            project=project,
            chapter=chapter,
            needs_architect=needs_arch,
            has_draft=has_draft,
            adapter=planning_adapter,
        )
        steps = plan_decision["steps"]
        cls.log_event(
            project,
            "manager",
            f"Dispatched: {' → '.join(steps)}",
            chapter_number=chapter.chapter_number,
            detail=plan_decision["rationale"],
        )

        # 1. RESEARCHER AGENT (optional, when dispatched by Manager)
        if "researcher" in steps and not cls._should_stop(project.id):
            cls.log_event(
                project,
                "researcher",
                f"Researching grounding brief for Chapter {chapter.chapter_number}...",
                chapter_number=chapter.chapter_number,
                detail=plan_decision.get("research_focus", ""),
            )
            try:
                from django.conf import settings as _dj_settings
                _prov_type = getattr(getattr(planning_adapter, "config", None), "provider_type", "fake")
                _enable_web = bool(getattr(_dj_settings, "RESEARCHER_WEB_SEARCH", True)) and _prov_type != "fake"
                brief = ResearcherAgent.research(
                    project=project,
                    chapter=chapter,
                    focus=plan_decision.get("research_focus", ""),
                    steering_note=project.auto_run_steering_note,
                    adapter=planning_adapter,
                    web_search=_enable_web,
                )
                ResearcherAgent.inject_into_plan(chapter, brief)
                facts_preview = " | ".join(str(f)[:90] for f in (brief.get("key_facts") or [])[:3])
                terms_preview = ", ".join(str(t) for t in (brief.get("terminology") or [])[:5])
                queries = brief.get("search_queries") or []
                sources = brief.get("sources") or []
                q_log = f"Searched: {', '.join(repr(q) for q in queries)}" if queries else ""
                src_log = format_sources_for_log(sources)
                detail_parts = [p for p in [facts_preview, f"Terms: {terms_preview}" if terms_preview else "", q_log, src_log] if p]
                cls.log_event(
                    project,
                    "researcher",
                    f"Brief ready ({len(brief.get('key_facts') or [])} facts, {len(brief.get('terminology') or [])} terms, {len(sources)} source(s)).",
                    chapter_number=chapter.chapter_number,
                    detail="\n".join(detail_parts).strip(),
                )
            except Exception as exc:
                logger.warning("Researcher step failed for ch %s: %s", chapter.chapter_number, exc)
                cls.log_event(
                    project,
                    "researcher",
                    f"Research brief skipped ({exc}).",
                    chapter_number=chapter.chapter_number,
                )

        # 2. ARCHITECT AGENT (when dispatched by Manager or plan is missing/placeholder)
        if ("architect" in steps or needs_arch) and not cls._should_stop(project.id):
            cls.log_event(
                project,
                "architect",
                f"Designing chapter contract & scene beats for Chapter {chapter.chapter_number}...",
                chapter_number=chapter.chapter_number,
            )
            try:
                planned = ArchitectPlannerAgent.plan_chapter(
                    chapter=chapter,
                    steering_note=project.auto_run_steering_note,
                    adapter=planning_adapter,
                )
                chapter.refresh_from_db()
                cls.log_event(
                    project,
                    "architect",
                    f"Planned Chapter {chapter.chapter_number}: “{chapter.title or 'Untitled'}” ({planned.scenes.count()} scenes).",
                    chapter_number=chapter.chapter_number,
                    detail=" | ".join((planned.objectives or [])[:3]),
                )
            except Exception as exc:
                logger.warning("Architect planning failed for ch %s: %s", chapter.chapter_number, exc)
                cls.log_event(
                    project,
                    "architect",
                    f"Planning fallback used for Chapter {chapter.chapter_number}: {exc}",
                    chapter_number=chapter.chapter_number,
                )
        cls._inject_steering_into_plan(chapter, project.auto_run_steering_note)

        # 3. WRITER AGENT: draft ONLY when no active draft exists (never discard progress on resume!)
        draft = existing_draft
        if has_draft:
            cls.log_event(
                project,
                "writer",
                f"Resuming Chapter {chapter.chapter_number} from existing draft v{draft.version_number} ({draft.word_count} words) — skipping fresh redraft.",
                chapter_number=chapter.chapter_number,
            )
        else:
            project.auto_run_last_feedback = {
                **(project.auto_run_last_feedback or {}),
                "chapter_number": chapter.chapter_number,
                "stage": "writing",
                "updated_at": timezone.now().isoformat(),
            }
            project.save(update_fields=["auto_run_last_feedback", "updated_at"])
            cls.log_event(
                project,
                "writer",
                f"Drafting Chapter {chapter.chapter_number}: {chapter.title or 'Untitled'}...",
                chapter_number=chapter.chapter_number,
                detail=f"Steering: {project.auto_run_steering_note[:240]}" if project.auto_run_steering_note else "",
            )

            job = GenerationJob.objects.create(
                project=project,
                user=user,
                job_type="chapter_draft",
                idempotency_key=f"autorun-{chapter.id}-{uuid.uuid4().hex[:8]}",
                target_chapter_id=chapter.id,
                stage=f"Auto-Run drafting Chapter {chapter.chapter_number}",
            )
            draft = GenerationPipeline.execute_chapter_generation(
                job=job,
                worker_id=f"autorun-{str(project.id)[:8]}",
                custom_adapter=drafting_adapter,
            )
            if not draft or not draft.prose_content.strip():
                raise RuntimeError(f"Writer agent produced an empty draft for Chapter {chapter.chapter_number}.")
            cls.log_event(
                project,
                "writer",
                f"Finished draft v{draft.version_number} ({draft.word_count} words) using {draft.model_name or 'default model'}.",
                chapter_number=chapter.chapter_number,
            )
            if is_generic_chapter_title(chapter.title):
                try:
                    new_title = cls.ensure_chapter_title(chapter, draft.prose_content, adapter=extraction_adapter)
                    if not is_generic_chapter_title(new_title):
                        cls.log_event(
                            project,
                            "architect",
                            f"Titled Chapter {chapter.chapter_number}: “{new_title}”.",
                            chapter_number=chapter.chapter_number,
                        )
                except Exception as exc:
                    logger.warning("Auto-titling failed for ch %s: %s", chapter.chapter_number, exc)

        # 4. EDITOR & READER LOOP (with self-improvement revisions)
        revisions_done = 0
        max_revs = int(project.auto_run_max_revisions or 0)
        unlimited_revs = max_revs == 0
        threshold = int(project.auto_run_quality_threshold or 7)
        critique: Dict[str, Any] = {}
        blockers_count = 0
        warnings_count = 0
        run_editor = "editor" in steps
        run_reader = "reader" in steps
        manager_vetoes = 0
        qa_approved = False
        prev_blockers: Optional[int] = None
        prev_score: Optional[int] = None
        stalled_passes = 0
        escalations = 0
        max_escalations = 3
        clean_redrafts = 0
        max_clean_redrafts = 1

        attempt = 0
        prev_fb = project.auto_run_last_feedback or {}
        if has_draft and unlimited_revs and prev_fb.get("chapter_number") == chapter.chapter_number:
            try:
                saved_rev = int(prev_fb.get("revision") or 0)
                if saved_rev > 0:
                    attempt = saved_rev
                    revisions_done = saved_rev
            except (TypeError, ValueError):
                pass
        while (run_editor or run_reader):
            if cls._should_stop(project.id):
                break

            open_findings = list(
                ContinuityFinding.objects.filter(
                    project=project,
                    chapter=chapter,
                    draft_id=draft.id,
                    status=FindingStatus.OPEN,
                )
            )
            blockers_count = sum(1 for f in open_findings if f.severity == FindingSeverity.BLOCKER)
            warnings_count = sum(1 for f in open_findings if f.severity == FindingSeverity.WARNING)
            recent_texts = cls._recent_chapter_texts(project, chapter.chapter_number, limit=5)
            repeated_phrases = detect_repeated_phrases(draft.prose_content, recent_texts)
            voice_warnings = audit_voice_and_pov_drift(draft.prose_content, pov=project.pov, tense=project.tense)
            rep_note = f" | Repeated phrases: {', '.join(repeated_phrases[:4])}" if repeated_phrases else ""
            voice_note = f" | Voice/POV: {'; '.join(voice_warnings)}" if voice_warnings else ""
            if run_editor:
                cls.log_event(
                    project,
                    "editor",
                    f"Continuity audit (pass {attempt + 1}): {blockers_count} blocker(s), {warnings_count} warning(s){f', {len(repeated_phrases)} repeated phrase(s)' if repeated_phrases else ''}{f', {len(voice_warnings)} voice flag(s)' if voice_warnings else ''}.",
                    chapter_number=chapter.chapter_number,
                    detail=(" | ".join(f.claim[:120] for f in open_findings[:3]) + rep_note + voice_note).strip(" |"),
                )

            if run_reader:
                project.auto_run_last_feedback = {
                    "chapter_number": chapter.chapter_number,
                    "stage": "reading",
                    "revision": attempt,
                    "word_count": draft.word_count,
                    "blockers": blockers_count,
                    "warnings": warnings_count,
                    "updated_at": timezone.now().isoformat(),
                }
                project.save(update_fields=["auto_run_last_feedback", "updated_at"])

                critique = ReaderCriticAgent.review(
                    chapter=chapter,
                    prose=draft.prose_content,
                    steering_note=project.auto_run_steering_note,
                    adapter=critique_adapter,
                )
                weak_summary = "; ".join(critique.get("weaknesses") or [])
                persona_lines = [
                    f"• {pr['persona']}: {pr['score']}/10 (read {pr.get('readability', '-')}/10) — {pr.get('reaction') or '; '.join(pr.get('weaknesses') or [])[:100]}"
                    for pr in (critique.get("persona_reviews") or [])
                ]
                detail_parts = []
                if persona_lines:
                    detail_parts.append("Panel:\n" + "\n".join(persona_lines))
                detail_parts.append(f"Weaknesses: {weak_summary}" if weak_summary else "Looks strong!")
                if critique.get("next_chapter_note"):
                    detail_parts.append(f"Next-ch lesson: {critique.get('next_chapter_note')}")
                cls.log_event(
                    project,
                    "reader",
                    f"Score {critique['score']}/10 (hook {critique.get('hook_strength', '-')}, pacing {critique.get('pacing', '-')}, payoff {critique.get('emotional_payoff', '-')}, read {critique.get('readability', '-')}).",
                    chapter_number=chapter.chapter_number,
                    detail="\n".join(detail_parts),
                )

            if not run_editor:
                break
            cur_score = int(critique.get("score", threshold))
            score_below_gate = cur_score < threshold
            needs_revision = score_below_gate or (blockers_count > 0)
            limit_reached = (not unlimited_revs) and (attempt >= max_revs)

            # Stuck-chapter watchdog: pester Manager if loop makes no progress for 2 consecutive passes
            if attempt > 0 and needs_revision:
                no_blocker_progress = (prev_blockers is not None and blockers_count > 0 and blockers_count >= prev_blockers)
                no_score_progress = (prev_score is not None and score_below_gate and cur_score <= prev_score)
                if no_blocker_progress or no_score_progress:
                    stalled_passes += 1
                else:
                    stalled_passes = 0
            else:
                stalled_passes = 0
            prev_blockers = blockers_count
            prev_score = cur_score

            if stalled_passes >= 2 and not limit_reached and not cls._should_stop(project.id):
                if escalations >= max_escalations:
                    if clean_redrafts < max_clean_redrafts:
                        clean_redrafts += 1
                        escalations = 0
                        stalled_passes = 0
                        prev_blockers = None
                        prev_score = None
                        cls.log_event(
                            project,
                            "manager",
                            f"Line-editing stalled on Ch {chapter.chapter_number} — ordering a fresh clean redraft (attempt {clean_redrafts}/{max_clean_redrafts}) instead of pushing it back to you.",
                            chapter_number=chapter.chapter_number,
                            detail="Previous drafts stay preserved in Versions.",
                        )
                        try:
                            redraft_job = GenerationJob.objects.create(
                                project=project,
                                user=user,
                                job_type="chapter_draft",
                                idempotency_key=f"mgr-redraft-{chapter.id}-{uuid.uuid4().hex[:8]}",
                                target_chapter_id=chapter.id,
                                stage=f"Manager clean redraft of Chapter {chapter.chapter_number}",
                            )
                            new_d = GenerationPipeline.execute_chapter_generation(
                                job=redraft_job,
                                worker_id=f"mgr-redraft-{str(project.id)[:8]}",
                                custom_adapter=drafting_adapter,
                            )
                            if new_d and new_d.prose_content.strip():
                                draft = new_d
                                chapter.active_draft_id = draft.id
                                chapter.current_word_count = draft.word_count
                                chapter.save(update_fields=["active_draft_id", "current_word_count", "updated_at"])
                                cls.cleanup_superseded_findings(chapter, draft.id)
                                cls.log_event(
                                    project,
                                    "writer",
                                    f"Delivered fresh clean redraft v{draft.version_number} ({draft.word_count} words) on Manager's order.",
                                    chapter_number=chapter.chapter_number,
                                )
                                attempt += 1
                                continue
                        except Exception as exc:
                            logger.warning("Manager clean redraft failed for ch %s: %s", chapter.chapter_number, exc)
                    cls.log_event(
                        project,
                        "manager",
                        f"Ch {chapter.chapter_number} remained stuck even after Manager escalations & clean redraft — holding in REVIEW to protect token budget.",
                        chapter_number=chapter.chapter_number,
                    )
                    break
                escalations += 1
                stalled_passes = 0
                cls.log_event(
                    project,
                    "system",
                    f"Escalating stuck Ch {chapter.chapter_number} to Manager (pass {attempt}, escalation {escalations}/{max_escalations}).",
                    chapter_number=chapter.chapter_number,
                    detail=f"Blockers: {blockers_count}, Score: {cur_score}/{threshold}",
                )
                rescue = ManagerAgent.handle_stuck_chapter(
                    project=project,
                    chapter=chapter,
                    attempt=attempt,
                    blockers_count=blockers_count,
                    score=cur_score,
                    threshold=threshold,
                    open_findings=open_findings,
                    repeated_phrases=repeated_phrases,
                    adapter=planning_adapter,
                )
                cls.log_event(
                    project,
                    "manager",
                    f"Intervention on stuck Ch {chapter.chapter_number}: {rescue['rationale']}",
                    chapter_number=chapter.chapter_number,
                    detail=rescue["directive"],
                )
                critique = {
                    **critique,
                    "revision_instructions": f"[MANAGER ESCALATION] {rescue['directive']}",
                }

            # Executive Final QA: required gate before committing/locking any chapter!
            qa_decision = None
            if not needs_revision and not cls._should_stop(project.id):
                if manager_vetoes >= 2:
                    qa_approved = (blockers_count == 0)
                    cls.log_event(
                        project,
                        "manager",
                        f"Final QA APPROVED Chapter {chapter.chapter_number} after {manager_vetoes} polish pass(es) (Reader {critique.get('score', '-')}/10).",
                        chapter_number=chapter.chapter_number,
                    )
                    break
                qa_decision = ManagerAgent.final_qa(
                    project=project,
                    chapter=chapter,
                    prose=draft.prose_content,
                    reader_critique=critique,
                    threshold=threshold,
                    blockers_count=blockers_count,
                    warnings_count=warnings_count,
                    repeated_phrases=repeated_phrases,
                    voice_warnings=voice_warnings,
                    adapter=planning_adapter,
                )
                if qa_decision["approve"] and blockers_count == 0:
                    qa_approved = True
                    if is_generic_chapter_title(chapter.title):
                        try:
                            new_title = cls.ensure_chapter_title(chapter, draft.prose_content, adapter=extraction_adapter)
                            if not is_generic_chapter_title(new_title):
                                cls.log_event(
                                    project,
                                    "architect",
                                    f"Titled Chapter {chapter.chapter_number}: “{new_title}” before Final QA sign-off.",
                                    chapter_number=chapter.chapter_number,
                                )
                        except Exception as exc:
                            logger.warning("Pre-QA auto-titling failed for ch %s: %s", chapter.chapter_number, exc)
                    cls.log_event(
                        project,
                        "manager",
                        f"Final QA APPROVED Chapter {chapter.chapter_number} (Reader {critique.get('score', '-')}/10).",
                        chapter_number=chapter.chapter_number,
                        detail=qa_decision["rationale"],
                    )
                else:
                    manager_vetoes += 1
                    needs_revision = True
                    critique = {
                        **critique,
                        "revision_instructions": qa_decision["upgrade_directive"] or critique.get("revision_instructions", ""),
                    }
                    cls.log_event(
                        project,
                        "manager",
                        f"Final QA PUSH BACK (aiming {qa_decision['target_score']}/10, veto {manager_vetoes}/2).",
                        chapter_number=chapter.chapter_number,
                        detail=f"{qa_decision['rationale']} — Directive: {qa_decision['upgrade_directive']}",
                    )

            if not needs_revision or limit_reached or cls._should_stop(project.id):
                break

            rev_label = f"{attempt + 1}/∞" if unlimited_revs else f"{attempt + 1}/{max_revs}"
            cls.log_event(
                project,
                "editor",
                f"Revising Chapter {chapter.chapter_number} (rev {rev_label}) to pass gate {threshold}/10 & 0 blockers.",
                chapter_number=chapter.chapter_number,
                detail=critique.get("revision_instructions", ""),
            )

            project.auto_run_last_feedback = {
                "chapter_number": chapter.chapter_number,
                "stage": "revising",
                "revision": attempt + 1,
                "score": critique["score"],
                "blockers": blockers_count,
                "warnings": warnings_count,
                "weaknesses": critique.get("weaknesses", []),
                "updated_at": timezone.now().isoformat(),
            }
            project.save(update_fields=["auto_run_last_feedback", "updated_at"])

            revised_prose = EditorRevisionAgent.revise(
                chapter=chapter,
                prose=draft.prose_content,
                findings=open_findings,
                reader_critique=critique,
                steering_note=project.auto_run_steering_note,
                adapter=copilot_adapter,
                repeated_phrases=repeated_phrases,
            )
            if revised_prose.strip() and revised_prose.strip() != draft.prose_content.strip():
                max_v = DraftArtifact.objects.filter(chapter=chapter).aggregate(
                    max_v=models.Max("version_number")
                )["max_v"] or 0
                draft = DraftArtifact.objects.create(
                    chapter=chapter,
                    version_number=max_v + 1,
                    prose_content=revised_prose,
                    word_count=len(revised_prose.split()),
                    model_name=draft.model_name,
                    prompt_version=f"autorun-rev-{attempt + 1}",
                    parent_draft=draft,
                    status=DraftStatus.UNDER_REVIEW,
                )
                chapter.active_draft_id = draft.id
                chapter.current_word_count = draft.word_count
                chapter.save(update_fields=["active_draft_id", "current_word_count", "updated_at"])
                cls.cleanup_superseded_findings(chapter, draft.id)
                ContinuityChecker.check_and_persist(
                    chapter=chapter,
                    prose=revised_prose,
                    draft_id=str(draft.id),
                    adapter=extraction_adapter,
                )
                revisions_done += 1
            attempt += 1

        # Save final summary feedback for this chapter
        feedback = {
            "chapter_number": chapter.chapter_number,
            "chapter_title": chapter.title or f"Chapter {chapter.chapter_number}",
            "stage": "completed",
            "word_count": draft.word_count,
            "revisions": revisions_done,
            "score": critique.get("score"),
            "hook_strength": critique.get("hook_strength"),
            "pacing": critique.get("pacing"),
            "emotional_payoff": critique.get("emotional_payoff"),
            "blockers": blockers_count,
            "warnings": warnings_count,
            "strengths": critique.get("strengths", []),
            "weaknesses": critique.get("weaknesses", []),
            "next_chapter_note": critique.get("next_chapter_note", ""),
            "updated_at": timezone.now().isoformat(),
        }
        project.auto_run_last_feedback = feedback
        project.save(update_fields=["auto_run_last_feedback", "updated_at"])

        # Hard Manager Final QA gate: NEVER commit/lock a chapter without Manager QA approval!
        held_for_qa = False
        if not cls._should_stop(project.id):
            chapter.active_draft_id = draft.id
            if not qa_approved or blockers_count > 0:
                held_for_qa = True
                chapter.status = Chapter.Status.REVIEW
                chapter.save(update_fields=["active_draft_id", "status", "updated_at"])
                cls.cleanup_superseded_findings(chapter, draft.id)
                cls.log_event(
                    project,
                    "manager",
                    f"Held Ch {chapter.chapter_number} in REVIEW — cannot commit/lock without Manager Final QA approval ({blockers_count} blocker(s), Reader {critique.get('score', '-')}/10).",
                    chapter_number=chapter.chapter_number,
                    detail="Draft is preserved safely. Revise or review it manually before committing.",
                )
            else:
                chapter.save(update_fields=["active_draft_id", "updated_at"])
                cls.cleanup_superseded_findings(chapter, draft.id)
                AutoPilotService.auto_advance_chapter(project, chapter, user)
                cls._carry_lesson_forward(project, chapter.chapter_number, critique.get("next_chapter_note", ""))
                try:
                    cls.maybe_update_arc_summary(project=project, chapter_number=chapter.chapter_number, adapter=extraction_adapter)
                except Exception as exc:
                    logger.warning("Arc summary rollup failed at ch %s: %s", chapter.chapter_number, exc)
                try:
                    cls.maybe_save_backup_snapshot(project=project, chapter_number=chapter.chapter_number)
                except Exception as exc:
                    logger.warning("Backup snapshot failed at ch %s: %s", chapter.chapter_number, exc)
                try:
                    steward_res = WorldStewardAgent.update_from_chapter(
                        project=project, chapter=chapter, prose=draft.prose_content, adapter=extraction_adapter
                    )
                    added = (
                        len(steward_res["added_characters"])
                        + len(steward_res["added_factions"])
                        + len(steward_res["added_locations"])
                    )
                    ledger_note = (steward_res.get("ledger") or {}).get("date") or ""
                    extra_bits = []
                    if steward_res["added_characters"]:
                        extra_bits.append("Chars: " + ", ".join(steward_res["added_characters"]))
                    if steward_res["added_factions"]:
                        extra_bits.append("Factions: " + ", ".join(steward_res["added_factions"]))
                    if steward_res["added_locations"]:
                        extra_bits.append("Locations: " + ", ".join(steward_res["added_locations"]))
                    cls.log_event(
                        project,
                        "system",
                        f"Committed Ch {chapter.chapter_number} · Ledger {ledger_note or 'updated'} · {added} new canon entities promoted.",
                        chapter_number=chapter.chapter_number,
                        detail=" | ".join(extra_bits),
                    )
                except Exception as exc:
                    logger.warning("WorldSteward update failed on ch %s: %s", chapter.chapter_number, exc)
                    cls.log_event(
                        project,
                        "system",
                        f"Committed Chapter {chapter.chapter_number} ({draft.word_count} words, Reader {critique.get('score', '-')}/10, {revisions_done} rev).",
                        chapter_number=chapter.chapter_number,
                    )

        return {**feedback, "qa_approved": qa_approved, "held": held_for_qa}

    @classmethod
    def scan_revision_ripple(
        cls,
        project: Project,
        chapter_number: int,
        old_prose: str,
        new_prose: str,
        max_results: int = 12,
    ) -> List[Dict[str, Any]]:
        """Deterministic downstream impact scan flagging later chapters that reference altered entities."""
        terms: List[str] = []
        seen_norm = set()

        def _add_term(raw: str):
            val = (raw or "").strip()
            if len(val) < 3:
                return
            key = val.lower()
            if key not in seen_norm:
                seen_norm.add(key)
                terms.append(val)

        for name, aliases in project.characters.values_list("name", "aliases"):
            _add_term(name)
            if isinstance(aliases, list):
                for a in aliases:
                    _add_term(str(a))
        for name in project.factions.values_list("name", flat=True):
            _add_term(name)
        for name in project.locations.values_list("name", flat=True):
            _add_term(name)
        for name in Item.objects.filter(project=project).values_list("name", flat=True):
            _add_term(name)
        for title in PlotThread.objects.filter(project=project).values_list("title", flat=True):
            _add_term(title)

        changed_terms: List[str] = []
        for term in terms[:120]:
            pat = re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)
            old_cnt = len(pat.findall(old_prose or ""))
            new_cnt = len(pat.findall(new_prose or ""))
            if old_cnt != new_cnt and (old_cnt > 0 or new_cnt > 0):
                changed_terms.append(term)

        if not changed_terms:
            return []

        downstream = list(
            Chapter.objects.filter(project=project, chapter_number__gt=chapter_number)
            .order_by("chapter_number")[:200]
        )
        if not downstream:
            return []

        draft_ids = [c.active_draft_id for c in downstream if c.active_draft_id]
        draft_map = {
            d.id: d.prose_content
            for d in DraftArtifact.objects.filter(id__in=draft_ids).only("id", "prose_content")
        }

        compiled = [(t, re.compile(rf"\b{re.escape(t)}\b", re.IGNORECASE)) for t in changed_terms]
        results: List[Dict[str, Any]] = []
        for ch in downstream:
            text = draft_map.get(ch.active_draft_id) or ch.current_summary or ""
            if not text.strip():
                continue
            matched: List[str] = []
            first_match = None
            for term, pat in compiled:
                m = pat.search(text)
                if m:
                    matched.append(term)
                    if first_match is None:
                        first_match = m
            if matched:
                snippet = ""
                if first_match:
                    start = max(0, first_match.start() - 45)
                    end = min(len(text), first_match.end() + 75)
                    snippet = re.sub(r"\s+", " ", text[start:end]).strip()
                results.append(
                    {
                        "chapter_id": str(ch.id),
                        "chapter_number": ch.chapter_number,
                        "title": ch.title or f"Chapter {ch.chapter_number}",
                        "matched_entities": matched[:5],
                        "snippet": snippet,
                    }
                )

        results.sort(key=lambda r: (-len(r["matched_entities"]), r["chapter_number"]))
        return results[:max_results]

    @classmethod
    def revise_existing_chapter(
        cls,
        project: Project,
        chapter_number: int,
        instruction: str,
        user,
        adapter: Optional[BaseProviderAdapter] = None,
        log_author_request: bool = True,
    ) -> Dict[str, Any]:
        """Retroactively revises an earlier chapter into a new DraftArtifact version without losing history."""
        chapter = Chapter.objects.filter(project=project, chapter_number=chapter_number).first()
        if not chapter:
            raise ValueError(f"Chapter {chapter_number} does not exist.")

        draft = None
        if chapter.active_draft_id:
            draft = DraftArtifact.objects.filter(id=chapter.active_draft_id, chapter=chapter).first()
        if not draft:
            draft = DraftArtifact.objects.filter(chapter=chapter).order_by("-version_number").first()
        if not draft or not draft.prose_content.strip():
            raise ValueError(f"Chapter {chapter_number} has no draft to revise yet.")

        if adapter is None:
            adapter = ProviderGateway.get_adapter(user=user, project=project)

        clean_instruction = (instruction or "").strip()
        if log_author_request:
            cls.log_event(
                project,
                "author",
                f"Requested retroactive revision on Chapter {chapter_number}: {clean_instruction or 'Polish and improve quality.'}",
                chapter_number=chapter_number,
            )

        # Gather existing open continuity findings on the current draft
        open_findings = list(
            ContinuityFinding.objects.filter(
                project=project,
                chapter=chapter,
                draft_id=draft.id,
                status=FindingStatus.OPEN,
            )
        )

        # Pre-revision Reader critique tailored to the author's instruction
        combined_steering = (
            f"{project.auto_run_steering_note}\n- [Retroactive Revision Request for Ch {chapter_number}]: {clean_instruction}"
            if clean_instruction
            else project.auto_run_steering_note
        ).strip()
        pre_critique = ReaderCriticAgent.review(
            chapter=chapter,
            prose=draft.prose_content,
            steering_note=combined_steering,
            adapter=adapter,
        )
        if clean_instruction:
            pre_critique["revision_instructions"] = clean_instruction

        cls.log_event(
            project,
            "editor",
            f"Revising Chapter {chapter_number} from v{draft.version_number} ({draft.word_count} words)...",
            chapter_number=chapter_number,
            detail=clean_instruction or pre_critique.get("revision_instructions", ""),
        )

        revised_prose = EditorRevisionAgent.revise(
            chapter=chapter,
            prose=draft.prose_content,
            findings=open_findings,
            reader_critique=pre_critique,
            steering_note=combined_steering,
            adapter=adapter,
        )

        if not revised_prose.strip() or revised_prose.strip() == draft.prose_content.strip():
            cls.log_event(
                project,
                "editor",
                f"No material change produced for Chapter {chapter_number}. Kept v{draft.version_number}.",
                chapter_number=chapter_number,
            )
            return {
                "chapter_number": chapter_number,
                "version_number": draft.version_number,
                "word_count": draft.word_count,
                "score": pre_critique.get("score"),
                "previous_draft_id": str(draft.id),
                "new_draft_id": str(draft.id),
                "changed": False,
            }

        max_v = DraftArtifact.objects.filter(chapter=chapter).aggregate(
            max_v=models.Max("version_number")
        )["max_v"] or 0
        new_draft = DraftArtifact.objects.create(
            chapter=chapter,
            version_number=max_v + 1,
            prose_content=revised_prose,
            word_count=len(revised_prose.split()),
            model_name=draft.model_name,
            prompt_version="retro-rev",
            parent_draft=draft,
            status=DraftStatus.UNDER_REVIEW,
        )
        chapter.active_draft_id = new_draft.id
        chapter.current_word_count = new_draft.word_count
        if chapter.status == Chapter.Status.LOCKED:
            chapter.status = Chapter.Status.REVIEW
        chapter.save(update_fields=["active_draft_id", "current_word_count", "status", "updated_at"])
        cls.cleanup_superseded_findings(chapter, new_draft.id)

        # Re-audit continuity and re-score with Reader Critic
        ContinuityChecker.check_and_persist(
            chapter=chapter,
            prose=revised_prose,
            draft_id=str(new_draft.id),
            adapter=adapter,
        )
        post_findings = list(
            ContinuityFinding.objects.filter(
                project=project,
                chapter=chapter,
                draft_id=new_draft.id,
                status=FindingStatus.OPEN,
            )
        )
        blockers_count = sum(1 for f in post_findings if f.severity == FindingSeverity.BLOCKER)
        warnings_count = sum(1 for f in post_findings if f.severity == FindingSeverity.WARNING)

        post_critique = ReaderCriticAgent.review(
            chapter=chapter,
            prose=revised_prose,
            steering_note=combined_steering,
            adapter=adapter,
        )

        ripple = cls.scan_revision_ripple(
            project=project,
            chapter_number=chapter_number,
            old_prose=draft.prose_content,
            new_prose=revised_prose,
        )
        if ripple:
            affected_labels = ", ".join(f"Ch {r['chapter_number']}" for r in ripple[:6])
            cls.log_event(
                project,
                "system",
                f"Impact Ripple Scan flagged {len(ripple)} downstream chapter(s): {affected_labels}.",
                chapter_number=chapter_number,
                detail="Check those chapters for entity/continuity drift caused by this revision.",
            )

        cls.log_event(
            project,
            "editor",
            f"Saved Chapter {chapter_number} v{new_draft.version_number} ({new_draft.word_count} words) · {blockers_count} blocker(s), {warnings_count} warning(s).",
            chapter_number=chapter_number,
            detail="Previous version preserved in Versions/Compare.",
        )
        if is_generic_chapter_title(chapter.title):
            try:
                new_title = cls.ensure_chapter_title(chapter, revised_prose, adapter=adapter)
                if not is_generic_chapter_title(new_title):
                    cls.log_event(
                        project,
                        "architect",
                        f"Titled Chapter {chapter_number}: “{new_title}”.",
                        chapter_number=chapter_number,
                    )
            except Exception as exc:
                logger.warning("Auto-titling failed during revision of ch %s: %s", chapter_number, exc)

        cls.log_event(
            project,
            "reader",
            f"Re-scored Chapter {chapter_number} v{new_draft.version_number}: {post_critique.get('score', '-')}/10 (was {pre_critique.get('score', '-')}/10).",
            chapter_number=chapter_number,
            detail=post_critique.get("next_chapter_note", ""),
        )

        return {
            "chapter_id": str(chapter.id),
            "chapter_number": chapter_number,
            "previous_version": draft.version_number,
            "version_number": new_draft.version_number,
            "previous_word_count": draft.word_count,
            "word_count": new_draft.word_count,
            "previous_score": pre_critique.get("score"),
            "score": post_critique.get("score"),
            "blockers": blockers_count,
            "warnings": warnings_count,
            "previous_draft_id": str(draft.id),
            "new_draft_id": str(new_draft.id),
            "ripple": ripple,
            "changed": True,
        }

    @classmethod
    def run_retitle_batch(
        cls,
        project: Project,
        ch_from: int,
        ch_to: int,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> int:
        if adapter is None:
            adapter = ProviderGateway.get_adapter_with_fallback(user=project.owner, project=project, task="extraction")
        chs = list(
            Chapter.objects.filter(
                project=project,
                chapter_number__gte=ch_from,
                chapter_number__lte=ch_to,
                active_draft_id__isnull=False,
            ).order_by("chapter_number")
        )
        titled = 0
        for ch in chs:
            if not is_generic_chapter_title(ch.title):
                continue
            d = DraftArtifact.objects.filter(id=ch.active_draft_id, chapter=ch).first()
            if not d or not d.prose_content.strip():
                continue
            try:
                new_t = cls.ensure_chapter_title(ch, d.prose_content, adapter=adapter)
                if not is_generic_chapter_title(new_t):
                    titled += 1
                    cls.log_event(project, "architect", f"Titled Chapter {ch.chapter_number}: “{new_t}”.", chapter_number=ch.chapter_number)
            except Exception as exc:
                logger.warning("Batch retitle failed on ch %s: %s", ch.chapter_number, exc)
        cls.log_event(project, "manager", f"Finished auto-titling: {titled} chapter(s) updated in Ch {ch_from}–{ch_to}.")
        return titled

    @classmethod
    def start_retitle_batch(cls, project: Project, ch_from: int, ch_to: int, user) -> None:
        def _worker():
            close_old_connections()
            try:
                proj = Project.objects.get(id=project.id)
                cls.run_retitle_batch(proj, ch_from, ch_to)
            finally:
                close_old_connections()

        threading.Thread(target=_worker, name=f"taletomo-retitle-{str(project.id)[:8]}", daemon=True).start()

    @classmethod
    def run_batch_revise(
        cls,
        project: Project,
        ch_from: int,
        ch_to: int,
        instruction: str,
        user,
        target_words: Optional[int] = None,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> int:
        chs = list(
            Chapter.objects.filter(
                project=project,
                chapter_number__gte=ch_from,
                chapter_number__lte=ch_to,
                active_draft_id__isnull=False,
            ).order_by("chapter_number")
        )
        if not chs:
            cls.log_event(project, "manager", f"No drafted chapters found in Ch {ch_from}–{ch_to}.")
            return 0

        if target_words is not None:
            for ch in chs:
                plan, _ = ChapterPlan.objects.get_or_create(chapter=ch, defaults={"target_words": target_words})
                plan.target_words = target_words
                plan.tolerance_percent = project.tolerance_percent
                plan.continuity_requirements = strip_stale_word_requirements(plan.continuity_requirements)
                plan.save(update_fields=["target_words", "tolerance_percent", "continuity_requirements", "updated_at"])

        revised_count = 0
        for ch in chs:
            project.refresh_from_db()
            if project.auto_run_stop_requested:
                cls.log_event(project, "manager", f"Batch revision paused at Chapter {ch.chapter_number} ({revised_count} completed).")
                break
            try:
                res = cls.revise_existing_chapter(
                    project=project,
                    chapter_number=ch.chapter_number,
                    instruction=instruction,
                    user=user,
                    adapter=adapter,
                    log_author_request=False,
                )
                if res.get("changed"):
                    revised_count += 1
            except Exception as exc:
                logger.warning("Batch revise failed on ch %s: %s", ch.chapter_number, exc)
                cls.log_event(project, "system", f"Skipped Ch {ch.chapter_number} during batch revise: {exc}", chapter_number=ch.chapter_number)
        project.auto_run_status = Project.AutoRunStatus.PAUSED
        project.auto_run_stop_requested = False
        project.save(update_fields=["auto_run_status", "auto_run_stop_requested", "updated_at"])
        cls.log_event(project, "manager", f"Batch revision finished: {revised_count}/{len(chs)} chapter(s) updated in Ch {ch_from}–{ch_to}. Previous versions preserved.")
        return revised_count

    @classmethod
    def start_batch_revise(
        cls,
        project: Project,
        ch_from: int,
        ch_to: int,
        instruction: str,
        user,
        target_words: Optional[int] = None,
    ) -> bool:
        key = str(project.id)
        with _RUNNER_LOCK:
            existing = _ACTIVE_RUNNERS.get(key)
            if existing and existing.is_alive():
                return False
            fb = dict(project.auto_run_last_feedback or {})
            fb["active_task"] = f"batch revise Ch {ch_from}–{ch_to}" + (f" (~{target_words}w)" if target_words else "")
            project.auto_run_last_feedback = fb
            project.auto_run_status = Project.AutoRunStatus.RUNNING
            project.auto_run_stop_requested = False
            project.auto_run_error = ""
            project.auto_run_heartbeat = timezone.now()
            project.save(update_fields=["auto_run_status", "auto_run_stop_requested", "auto_run_error", "auto_run_heartbeat", "auto_run_last_feedback", "updated_at"])

            def _worker():
                close_old_connections()
                try:
                    proj = Project.objects.get(id=project.id)
                    u = User.objects.get(pk=user.pk)
                    cls.run_batch_revise(proj, ch_from, ch_to, instruction, u, target_words=target_words)
                except Exception as exc:
                    logger.exception("Batch revise thread crashed for %s", key)
                    try:
                        proj = Project.objects.get(id=project.id)
                        proj.auto_run_status = Project.AutoRunStatus.ERROR
                        proj.auto_run_error = str(exc)
                        proj.save(update_fields=["auto_run_status", "auto_run_error", "updated_at"])
                    except Exception:
                        pass
                finally:
                    try:
                        p_clear = Project.objects.filter(id=project.id).first()
                        if p_clear and (p_clear.auto_run_last_feedback or {}).get("active_task"):
                            fb_c = dict(p_clear.auto_run_last_feedback or {})
                            fb_c.pop("active_task", None)
                            p_clear.auto_run_last_feedback = fb_c
                            p_clear.save(update_fields=["auto_run_last_feedback", "updated_at"])
                    except Exception:
                        pass
                    with _RUNNER_LOCK:
                        _ACTIVE_RUNNERS.pop(key, None)
                    close_old_connections()

            t = threading.Thread(target=_worker, name=f"taletomo-batchrev-{key[:8]}", daemon=True)
            _ACTIVE_RUNNERS[key] = t
            t.start()
            return True

    @classmethod
    def run_batch(cls, project_id: str, user_id: int):
        """Continuously writes, critiques, revises, and commits chapters up to auto_run_target_chapter."""
        user = User.objects.get(pk=user_id)
        project = Project.objects.get(id=project_id)
        target = min(int(project.auto_run_target_chapter or project.target_chapters), 4000)
        pause_every = int(project.auto_run_pause_every or 0)
        completed_this_run = 0
        consecutive_errors = 0
        held_chapter_ids = set()

        # Expand project target_chapters if user asked to auto-run past current target
        if target > project.target_chapters:
            project.target_chapters = target
            project.save(update_fields=["target_chapters", "updated_at"])

        while True:
            project.refresh_from_db()
            if cls._should_stop(project.id):
                logger.info("Auto-run halted by stop/pause request for project %s", project.id)
                return

            # #7: Enforce optional per-project token & cost stop limits (Writer + ALL agents!)
            token_cap = int(project.auto_run_token_limit or 0)
            cost_cap = project.auto_run_cost_limit_usd or 0
            if token_cap > 0 or cost_cap > 0:
                usage = cls.get_project_usage_summary(project)
                used_tokens = usage["total_tokens"]
                used_cost = usage["total_cost_usd"]
                if token_cap > 0 and used_tokens >= token_cap:
                    project.auto_run_status = Project.AutoRunStatus.PAUSED
                    project.auto_run_stop_requested = True
                    project.auto_run_error = f"Reached token limit ({used_tokens:,} / {token_cap:,} tokens, incl. agents)."
                    project.save(update_fields=["auto_run_status", "auto_run_stop_requested", "auto_run_error", "updated_at"])
                    cls.log_event(project, "system", project.auto_run_error)
                    return
                if cost_cap > 0 and used_cost >= float(cost_cap):
                    project.auto_run_status = Project.AutoRunStatus.PAUSED
                    project.auto_run_stop_requested = True
                    project.auto_run_error = f"Reached cost limit (${used_cost:.4f} / ${float(cost_cap):.2f}, incl. agents)."
                    project.save(update_fields=["auto_run_status", "auto_run_stop_requested", "auto_run_error", "updated_at"])
                    cls.log_event(project, "system", project.auto_run_error)
                    return

            # Find next chapter that is not yet locked/approved (and not held in this run)
            next_ch = (
                Chapter.objects.filter(
                    project=project,
                    chapter_number__lte=target,
                )
                .exclude(status__in=[Chapter.Status.LOCKED, Chapter.Status.APPROVED])
                .exclude(id__in=held_chapter_ids)
                .order_by("chapter_number")
                .first()
            )
            if not next_ch:
                # Ensure horizon exists up to target before declaring complete
                highest = (
                    Chapter.objects.filter(project=project)
                    .aggregate(mx=models.Max("chapter_number"))["mx"]
                    or 0
                )
                if highest < target:
                    PlanningService.ensure_rolling_horizon(
                        project, horizon_size=min(target, highest + 5)
                    )
                    continue

                project.auto_run_status = Project.AutoRunStatus.COMPLETED
                project.auto_run_stop_requested = False
                project.save(
                    update_fields=["auto_run_status", "auto_run_stop_requested", "updated_at"]
                )
                logger.info("Auto-run completed up to chapter %d for project %s", target, project.id)
                return

            try:
                res = cls.run_chapter_cycle(project=project, chapter=next_ch, user=user)
                if isinstance(res, dict) and res.get("held"):
                    held_chapter_ids.add(next_ch.id)
                consecutive_errors = 0
                completed_this_run += 1
            except Exception as exc:
                consecutive_errors += 1
                logger.exception(
                    "Auto-run failed on project %s chapter %d (streak=%d)",
                    project.id,
                    next_ch.chapter_number,
                    consecutive_errors,
                )
                project.refresh_from_db()
                project.auto_run_error = f"Chapter {next_ch.chapter_number}: {exc}"
                cls.log_event(
                    project,
                    "system",
                    f"Error on Chapter {next_ch.chapter_number} (streak {consecutive_errors}/2): {exc}",
                    chapter_number=next_ch.chapter_number,
                )
                if consecutive_errors >= 2:
                    project.auto_run_status = Project.AutoRunStatus.ERROR
                    project.auto_run_stop_requested = True
                    project.save(
                        update_fields=[
                            "auto_run_error",
                            "auto_run_status",
                            "auto_run_stop_requested",
                            "updated_at",
                        ]
                    )
                    return
                project.save(update_fields=["auto_run_error", "updated_at"])

            # Respect "pause every N chapters" review checkpoint
            if pause_every > 0 and completed_this_run >= pause_every:
                project.refresh_from_db()
                project.auto_run_status = Project.AutoRunStatus.PAUSED
                project.auto_run_stop_requested = True
                project.save(
                    update_fields=["auto_run_status", "auto_run_stop_requested", "updated_at"]
                )
                return
