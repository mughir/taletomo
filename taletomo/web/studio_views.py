"""Dedicated view module for Autonomous Agent Studio & Auto-Run controls."""

import json
import re
import time
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import close_old_connections
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from taletomo.consistency.models import FindingSeverity, FindingStatus
from taletomo.generation.agent_helpers import (
    detect_repeated_phrases,
    is_generic_chapter_title,
    strip_stale_word_requirements,
)
from taletomo.generation.models import DraftArtifact
from taletomo.generation.studio_agents import AutonomousNovelRunner
from taletomo.planning.models import AgentLog, ArcSummary, Chapter, Project
from taletomo.providers.models import ProviderConfig


ROLE_PROVIDER_SLOTS = (
    ("planning", "Manager / Researcher / Architect"),
    ("drafting", "Writer (Prose Drafting)"),
    ("critique", "Reader Critic"),
    ("copilot", "Editor Revision"),
    ("extraction", "World Steward / Archivist"),
)


def _normalize_story_ledger(raw_ledger) -> dict:
    raw = dict(raw_ledger or {})
    return {
        "date": raw.get("date", ""),
        "current_arc": raw.get("current_arc", ""),
        "resources": raw.get("resources") or raw.get("cash") or "",
        "stakes": raw.get("stakes") or raw.get("debt_ratio") or "",
        "position": raw.get("position") or raw.get("net_worth") or "",
        "holdings": raw.get("holdings") or [],
        "summary_note": raw.get("summary_note", ""),
    }


def _safe_studio_redirect(request, project_id):
    """Prevents open redirects from user-supplied `next` POST parameters."""
    next_url = (request.POST.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("taletomo:project_studio", project_id=project_id)


def _filtered_agent_logs_qs(project, chapter_param="", role_param="", query_param=""):
    qs = AgentLog.objects.filter(project=project)
    ch_val = (chapter_param or "").strip()
    role_val = (role_param or "").strip().lower()
    q_val = (query_param or "").strip()
    if ch_val and ch_val != "all":
        try:
            qs = qs.filter(chapter_number=int(ch_val))
        except ValueError:
            pass
    if role_val and role_val != "all":
        qs = qs.filter(role=role_val)
    if q_val:
        qs = qs.filter(Q(message__icontains=q_val) | Q(detail__icontains=q_val))
    return qs


def _build_status_payload(project, chapter_param="", role_param="", query_param="", limit=150, offset=0):
    approved_count = project.chapters.filter(status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]).count()
    open_findings = project.continuity_findings.filter(status=FindingStatus.OPEN).count()
    qs = _filtered_agent_logs_qs(project, chapter_param, role_param, query_param)
    total_matching = qs.count()
    safe_limit = max(1, min(500, int(limit or 150)))
    safe_offset = max(0, int(offset or 0))
    rows = list(qs.order_by("-created_at", "-id")[safe_offset : safe_offset + safe_limit])
    rows.reverse()
    log_entries = [e.to_dict() for e in rows]
    has_more = (safe_offset + len(rows)) < total_matching
    chapters = list(
        AgentLog.objects.filter(project=project, chapter_number__isnull=False)
        .values_list("chapter_number", flat=True)
        .distinct()
        .order_by("chapter_number")
    )
    telemetry = _studio_telemetry(project)
    return {
        "status": project.auto_run_status,
        "current_chapter": project.auto_run_current_chapter,
        "target_chapter": project.auto_run_target_chapter,
        "approved_count": approved_count,
        "open_findings": open_findings,
        "quality_threshold": project.auto_run_quality_threshold,
        "max_revisions": project.auto_run_max_revisions,
        "pause_every": project.auto_run_pause_every,
        "stop_requested": project.auto_run_stop_requested,
        "steering_note": project.auto_run_steering_note,
        "last_feedback": project.auto_run_last_feedback or {},
        "story_ledger": project.story_ledger or {},
        "telemetry": telemetry,
        "chapters": chapters,
        "log": log_entries,
        "total_matching": total_matching,
        "has_more": has_more,
        "next_offset": safe_offset + len(rows),
        "error": project.auto_run_error,
    }


def _recent_versioned_chapters(project, limit=6):
    """Returns recently updated chapters with >= 2 drafts for quick diff/rollback in Studio."""
    chs = list(
        Chapter.objects.filter(project=project)
        .annotate(draft_count=Count("drafts"))
        .filter(draft_count__gte=2)
        .order_by("-updated_at")[:limit]
    )
    items = []
    for ch in chs:
        latest_two = list(
            DraftArtifact.objects.filter(chapter=ch).order_by("-version_number")[:2]
        )
        if len(latest_two) < 2:
            continue
        active = next((d for d in latest_two if d.id == ch.active_draft_id), latest_two[0])
        other = next((d for d in latest_two if d.id != active.id), latest_two[1])
        items.append(
            {
                "chapter_id": str(ch.id),
                "chapter_number": ch.chapter_number,
                "title": ch.title or f"Chapter {ch.chapter_number}",
                "active_version": active.version_number,
                "active_words": active.word_count,
                "active_id": str(active.id),
                "previous_version": other.version_number,
                "previous_words": other.word_count,
                "previous_id": str(other.id),
            }
        )
    return items


def _studio_telemetry(project):
    """Computes compact Reader score series (last 20 chapters) and true multi-agent usage telemetry."""
    score_map = {}
    reader_logs = (
        AgentLog.objects.filter(project=project, role="reader", chapter_number__isnull=False)
        .order_by("created_at")
        .values_list("chapter_number", "message")
    )
    for ch_num, msg in reader_logs:
        m = re.search(r"Score\s+(\d+)/10", msg or "")
        if m:
            score_map[ch_num] = int(m.group(1))
    scores = [{"ch": ch, "score": score_map[ch]} for ch in sorted(score_map)[-20:]]

    usage = AutonomousNovelRunner.get_project_usage_summary(project)
    return {
        "scores": scores,
        **usage,
    }


@login_required
def project_studio(request, project_id):
    """Dedicated workspace for the autonomous multi-agent studio."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.recover_if_stale(project)
    approved_count = project.chapters.filter(status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]).count()
    open_findings = project.continuity_findings.filter(status=FindingStatus.OPEN).count()
    recent_logs = [e.to_dict() for e in AgentLog.objects.filter(project=project).order_by("-created_at")[:100]]
    recent_logs.reverse()
    story_ledger = _normalize_story_ledger(project.story_ledger)
    telemetry = _studio_telemetry(project)
    providers = list(ProviderConfig.objects.filter(user=request.user, is_active=True).order_by("-is_default", "name"))
    role_map = project.auto_run_role_providers or {}
    role_provider_rows = [
        {"task": task, "label": label, "selected": str(role_map.get(task) or "")}
        for task, label in ROLE_PROVIDER_SLOTS
    ]
    rubric = dict(project.quality_rubric or {})
    rubric_weights = dict(rubric.get("weights") or {})
    last_revision = (project.auto_run_last_feedback or {}).get("last_revision") or None
    existing_personas = list(project.reader_personas or [])[:3]
    persona_slots = []
    for idx in range(3):
        p = existing_personas[idx] if idx < len(existing_personas) and isinstance(existing_personas[idx], dict) else {}
        persona_slots.append({
            "idx": idx + 1,
            "enabled": bool(p.get("enabled", False)) if p else False,
            "name": p.get("name", ""),
            "age": p.get("age", ""),
            "gender": p.get("gender", ""),
            "background": p.get("background", ""),
            "personality": p.get("personality", ""),
        })
    context = {
        "project": project,
        "approved_count": approved_count,
        "open_findings": open_findings,
        "recent_logs": recent_logs,
        "story_ledger": story_ledger,
        "telemetry": telemetry,
        "providers": providers,
        "role_provider_rows": role_provider_rows,
        "persona_slots": persona_slots,
        "rubric": {
            "hook": rubric_weights.get("hook", ""),
            "pacing": rubric_weights.get("pacing", ""),
            "payoff": rubric_weights.get("payoff", ""),
            "voice": rubric_weights.get("voice", ""),
            "golden_excerpt": rubric.get("golden_excerpt", ""),
            "avoid_note": rubric.get("avoid_note", ""),
        },
        "arc_summary_count": project.arc_summaries.count(),
        "last_revision": last_revision,
        "recent_versioned_chapters": _recent_versioned_chapters(project),
    }
    return render(request, "taletomo/project_studio.html", context)


@login_required
def project_health(request, project_id):
    """Fast zero-LLM bulk chapter health audit covering titles, length, blockers, scores & repetition."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    issue_filter = (request.GET.get("filter") or "all").strip().lower()
    threshold = int(project.auto_run_quality_threshold or 7)
    target_default = int(project.target_words_per_chapter or 800)

    chapters = list(project.chapters.select_related("plan").order_by("chapter_number"))
    draft_ids = [c.active_draft_id for c in chapters if c.active_draft_id]
    draft_map = {
        d.id: d for d in DraftArtifact.objects.filter(id__in=draft_ids).only("id", "prose_content", "word_count", "version_number")
    }

    findings_agg = {}
    for ch_id, sev in project.continuity_findings.filter(status=FindingStatus.OPEN).values_list("chapter_id", "severity"):
        bucket = findings_agg.setdefault(ch_id, {"blockers": 0, "warnings": 0})
        if sev == FindingSeverity.BLOCKER:
            bucket["blockers"] += 1
        elif sev == FindingSeverity.WARNING:
            bucket["warnings"] += 1

    score_map = {}
    for ch_num, msg in (
        AgentLog.objects.filter(project=project, role="reader", chapter_number__isnull=False)
        .order_by("created_at")
        .values_list("chapter_number", "message")
    ):
        m = re.search(r"Score\s+(\d+)/10", msg or "")
        if m:
            score_map[ch_num] = int(m.group(1))

    rows = []
    recent_texts = []
    counts = {"total": 0, "healthy": 0, "issues": 0, "blockers": 0, "generic_titles": 0, "outliers": 0, "low_scores": 0}
    for ch in chapters:
        draft = draft_map.get(ch.active_draft_id)
        if not draft and ch.current_word_count == 0 and ch.status == Chapter.Status.UNPLANNED:
            continue
        counts["total"] += 1
        prose = draft.prose_content if draft else ""
        words = draft.word_count if draft else ch.current_word_count
        plan = getattr(ch, "plan", None)
        target_w = (plan.target_words if plan else target_default) or target_default
        tol = (plan.tolerance_percent if plan else 15) or 15
        min_w = int(target_w * (100 - tol) / 100)
        max_w = int(target_w * (100 + tol) / 100)
        is_outlier = bool(words and (words < min_w or words > max_w))
        generic_title = is_generic_chapter_title(ch.title)
        f_counts = findings_agg.get(ch.id, {"blockers": 0, "warnings": 0})
        score = score_map.get(ch.chapter_number)
        low_score = score is not None and score < threshold
        repeats = detect_repeated_phrases(prose, recent_texts[-3:], max_results=3) if prose else []
        if prose:
            recent_texts.append(prose)

        tags = []
        if f_counts["blockers"] > 0:
            tags.append(("blocker", f"{f_counts['blockers']} blocker(s)"))
            counts["blockers"] += 1
        if generic_title:
            tags.append(("title", "Generic title"))
            counts["generic_titles"] += 1
        if is_outlier:
            tags.append(("outlier", f"{words}w vs {target_w}w"))
            counts["outliers"] += 1
        if low_score:
            tags.append(("score", f"Score {score}/10"))
            counts["low_scores"] += 1
        if repeats:
            tags.append(("repeat", f"{len(repeats)} repeat(s)"))

        if tags:
            counts["issues"] += 1
        else:
            counts["healthy"] += 1

        row = {
            "chapter": ch,
            "words": words,
            "target_words": target_w,
            "version": draft.version_number if draft else None,
            "score": score,
            "blockers": f_counts["blockers"],
            "warnings": f_counts["warnings"],
            "repeats": repeats,
            "tags": tags,
            "is_outlier": is_outlier,
            "generic_title": generic_title,
            "low_score": low_score,
        }
        if issue_filter == "issues" and not tags:
            continue
        if issue_filter == "blockers" and f_counts["blockers"] == 0:
            continue
        if issue_filter == "outliers" and not is_outlier:
            continue
        if issue_filter == "titles" and not generic_title:
            continue
        if issue_filter == "score" and not low_score:
            continue
        rows.append(row)

    return render(
        request,
        "taletomo/project_health.html",
        {
            "project": project,
            "rows": rows,
            "counts": counts,
            "issue_filter": issue_filter,
            "threshold": threshold,
        },
    )


@login_required
def project_settings(request, project_id):
    """Full editable Novel Settings form (title, premise, word targets, POV, tense, tags, boundaries)."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    if request.method == "POST":
        title = (request.POST.get("title") or "").strip()[:200]
        premise = (request.POST.get("premise") or "").strip()
        if not title or not premise:
            messages.error(request, "Title and premise are required.")
            return redirect("taletomo:project_settings", project_id=project.id)

        project.title = title
        project.premise = premise
        try:
            project.target_chapters = max(1, min(4000, int(request.POST.get("target_chapters") or project.target_chapters)))
        except (TypeError, ValueError):
            pass
        try:
            project.target_words_per_chapter = max(
                300, min(10000, int(request.POST.get("target_words_per_chapter") or project.target_words_per_chapter))
            )
        except (TypeError, ValueError):
            pass
        try:
            project.tolerance_percent = max(5, min(50, int(request.POST.get("tolerance_percent") or project.tolerance_percent)))
        except (TypeError, ValueError):
            pass

        for field, max_len in (
            ("genre", 100),
            ("subgenre", 100),
            ("audience", 100),
            ("tone", 100),
            ("language", 50),
            ("prose_language", 50),
            ("pov", 50),
            ("tense", 30),
            ("pacing", 50),
            ("protagonist_type", 200),
            ("novel_tags", 300),
        ):
            if field in request.POST:
                setattr(project, field, (request.POST.get(field) or "").strip()[:max_len])
        if "content_boundaries" in request.POST:
            project.content_boundaries = (request.POST.get("content_boundaries") or "").strip()
        project.save()

        updated_plans = 0
        if request.POST.get("apply_to_uncommitted") == "1":
            from taletomo.planning.models import ChapterPlan
            for pl in ChapterPlan.objects.filter(chapter__project=project).exclude(
                chapter__status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]
            ):
                pl.target_words = project.target_words_per_chapter
                pl.tolerance_percent = project.tolerance_percent
                pl.continuity_requirements = strip_stale_word_requirements(pl.continuity_requirements)
                pl.save(update_fields=["target_words", "tolerance_percent", "continuity_requirements", "updated_at"])
                updated_plans += 1
        note = f" Updated {updated_plans} uncommitted chapter plan(s)." if updated_plans else ""
        messages.success(request, f"Novel settings saved ({project.target_words_per_chapter} words/ch, ±{project.tolerance_percent}%).{note}")
        return redirect("taletomo:project_overview", project_id=project.id)

    return render(request, "taletomo/project_settings.html", {"project": project})


@login_required
def project_memory(request, project_id):
    """Editable, lockable Arc Summaries & Story Ledger memory browser."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "save_ledger":
            raw_holdings = (request.POST.get("holdings") or "").strip()
            holdings = [
                h.strip()
                for h in re.split(r"[\n,]+", raw_holdings)
                if h.strip()
            ][:16]
            existing = dict(project.story_ledger or {})
            updated = {
                "date": (request.POST.get("date") or "").strip(),
                "current_arc": (request.POST.get("current_arc") or "").strip(),
                "resources": (request.POST.get("resources") or "").strip(),
                "stakes": (request.POST.get("stakes") or "").strip(),
                "position": (request.POST.get("position") or "").strip(),
                "holdings": holdings,
                "summary_note": (request.POST.get("summary_note") or "").strip(),
            }
            if "arc_summaries" in existing:
                updated["arc_summaries"] = existing["arc_summaries"]
            project.story_ledger = updated
            project.save(update_fields=["story_ledger", "updated_at"])
            AutonomousNovelRunner.log_event(
                project,
                "author",
                "Updated Story Ledger manually in Story Memory.",
            )
            messages.success(request, "Story Ledger saved.")
            return redirect("taletomo:project_memory", project_id=project.id)

        if action == "save_summary":
            summary_id = (request.POST.get("summary_id") or "").strip()
            text = (request.POST.get("summary") or "").strip()
            is_locked = request.POST.get("is_locked") == "1"
            try:
                start_ch = max(1, min(4000, int(request.POST.get("start_chapter") or 1)))
                end_ch = max(start_ch, min(4000, int(request.POST.get("end_chapter") or start_ch)))
            except (TypeError, ValueError):
                messages.error(request, "Enter valid chapter start/end numbers.")
                return redirect("taletomo:project_memory", project_id=project.id)
            if not text:
                messages.error(request, "Arc summary text cannot be empty.")
                return redirect("taletomo:project_memory", project_id=project.id)

            if summary_id:
                arc = get_object_or_404(ArcSummary, id=summary_id, project=project)
                arc.start_chapter = start_ch
                arc.end_chapter = end_ch
                arc.summary = text[:1200]
                arc.is_locked = is_locked
                arc.save(update_fields=["start_chapter", "end_chapter", "summary", "is_locked", "updated_at"])
                messages.success(request, f"Saved Arc Summary {arc.range_label}.")
            else:
                arc, _ = ArcSummary.objects.update_or_create(
                    project=project,
                    start_chapter=start_ch,
                    end_chapter=end_ch,
                    defaults={"summary": text[:1200], "is_locked": is_locked},
                )
                messages.success(request, f"Added Arc Summary {arc.range_label}.")
            AutonomousNovelRunner._sync_ledger_arc_summaries(project)
            return redirect("taletomo:project_memory", project_id=project.id)

        if action == "toggle_lock":
            arc = get_object_or_404(ArcSummary, id=request.POST.get("summary_id"), project=project)
            arc.is_locked = not arc.is_locked
            arc.save(update_fields=["is_locked", "updated_at"])
            AutonomousNovelRunner._sync_ledger_arc_summaries(project)
            messages.info(request, f"{arc.range_label} {'pinned (protected from auto-overwrite)' if arc.is_locked else 'unpinned'}.")
            return redirect("taletomo:project_memory", project_id=project.id)

        if action == "delete_summary":
            arc = get_object_or_404(ArcSummary, id=request.POST.get("summary_id"), project=project)
            label = arc.range_label
            arc.delete()
            AutonomousNovelRunner._sync_ledger_arc_summaries(project)
            messages.warning(request, f"Deleted Arc Summary {label}.")
            return redirect("taletomo:project_memory", project_id=project.id)

        if action == "regenerate_summary":
            arc = get_object_or_404(ArcSummary, id=request.POST.get("summary_id"), project=project)
            if arc.is_locked:
                messages.error(request, f"{arc.range_label} is pinned. Unpin it before regenerating.")
                return redirect("taletomo:project_memory", project_id=project.id)
            try:
                res = AutonomousNovelRunner.regenerate_arc_summary(
                    project=project,
                    start_ch=arc.start_chapter,
                    end_ch=arc.end_chapter,
                    force=True,
                )
                if res:
                    messages.success(request, f"Regenerated Arc Summary {arc.range_label}.")
                else:
                    messages.warning(request, f"No chapter summaries found in {arc.range_label}.")
            except Exception as exc:
                messages.error(request, f"Regeneration failed: {exc}")
            return redirect("taletomo:project_memory", project_id=project.id)

    # One-time seamless visibility for any legacy story_ledger['arc_summaries'] entries
    if not project.arc_summaries.exists():
        legacy = (project.story_ledger or {}).get("arc_summaries") or []
        for item in legacy:
            if not isinstance(item, dict) or not item.get("summary"):
                continue
            m = re.match(r"Ch\s*(\d+)\s*[-–]\s*(\d+)", str(item.get("range") or ""))
            if m:
                ArcSummary.objects.get_or_create(
                    project=project,
                    start_chapter=int(m.group(1)),
                    end_chapter=int(m.group(2)),
                    defaults={"summary": str(item["summary"])[:1200]},
                )

    arc_summaries = list(project.arc_summaries.order_by("start_chapter", "end_chapter"))
    story_ledger = _normalize_story_ledger(project.story_ledger)
    holdings_text = "\n".join(str(h) for h in story_ledger["holdings"])
    usage = AutonomousNovelRunner.get_project_usage_summary(project)
    return render(
        request,
        "taletomo/project_memory.html",
        {
            "project": project,
            "arc_summaries": arc_summaries,
            "story_ledger": story_ledger,
            "holdings_text": holdings_text,
            "usage": usage,
        },
    )


@login_required
@require_POST
def project_autorun_start(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    try:
        target = max(1, min(4000, int(request.POST.get("target_chapter") or project.auto_run_target_chapter or 800)))
    except (TypeError, ValueError):
        target = project.auto_run_target_chapter or 800
    try:
        threshold = max(1, min(10, int(request.POST.get("quality_threshold") or project.auto_run_quality_threshold or 7)))
    except (TypeError, ValueError):
        threshold = project.auto_run_quality_threshold or 7
    try:
        raw_mr = request.POST.get("max_revisions")
        max_revs = max(0, min(10, int(raw_mr) if raw_mr not in (None, "") else int(project.auto_run_max_revisions)))
    except (TypeError, ValueError):
        max_revs = int(project.auto_run_max_revisions)
    try:
        pause_every = max(0, min(100, int(request.POST.get("pause_every") if request.POST.get("pause_every") not in (None, "") else project.auto_run_pause_every)))
    except (TypeError, ValueError):
        pause_every = project.auto_run_pause_every or 0

    project.auto_run_target_chapter = target
    project.auto_run_quality_threshold = threshold
    project.auto_run_max_revisions = max_revs
    project.auto_run_pause_every = pause_every
    if "steering_note" in request.POST:
        project.auto_run_steering_note = request.POST.get("steering_note", "").strip()
    project.save(
        update_fields=[
            "auto_run_target_chapter",
            "auto_run_quality_threshold",
            "auto_run_max_revisions",
            "auto_run_pause_every",
            "auto_run_steering_note",
            "updated_at",
        ]
    )

    ok, reason = AutonomousNovelRunner.preflight_check(project, request.user)
    if not ok:
        messages.error(request, f"Cannot start Auto-Run: {reason}")
        return _safe_studio_redirect(request, project.id)

    started, mode = AutonomousNovelRunner.dispatch_autorun(project, request.user)
    if started:
        backend_label = "Celery worker queue" if mode == "celery" else "background runner"
        messages.success(
            request,
            f"Auto-Run started via {backend_label} up to Chapter {target}. Click Pause or Stop anytime.",
        )
    else:
        messages.info(request, "Auto-Run is already active for this novel.")
    return _safe_studio_redirect(request, project.id)


@login_required
@require_POST
def project_autorun_pause(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.request_pause(project)
    messages.info(request, "Auto-Run paused. The current step will stop cleanly so you can edit or steer.")
    return _safe_studio_redirect(request, project.id)


@login_required
@require_POST
def project_autorun_stop(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.request_stop(project)
    messages.warning(request, "Auto-Run stopped. You are in full manual mode.")
    return _safe_studio_redirect(request, project.id)


@login_required
@require_POST
def project_autorun_settings(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    try:
        project.auto_run_target_chapter = max(1, min(4000, int(request.POST.get("target_chapter") or project.auto_run_target_chapter)))
    except (TypeError, ValueError):
        pass
    try:
        project.auto_run_quality_threshold = max(1, min(10, int(request.POST.get("quality_threshold") or project.auto_run_quality_threshold)))
    except (TypeError, ValueError):
        pass
    try:
        raw_mr = request.POST.get("max_revisions")
        if raw_mr not in (None, ""):
            project.auto_run_max_revisions = max(0, min(10, int(raw_mr)))
    except (TypeError, ValueError):
        pass
    try:
        project.auto_run_pause_every = max(0, min(100, int(request.POST.get("pause_every") if request.POST.get("pause_every") not in (None, "") else project.auto_run_pause_every)))
    except (TypeError, ValueError):
        pass
    try:
        project.auto_run_token_limit = max(0, int(request.POST.get("token_limit") if request.POST.get("token_limit") not in (None, "") else project.auto_run_token_limit))
    except (TypeError, ValueError):
        pass
    try:
        cost_raw = request.POST.get("cost_limit_usd")
        if cost_raw not in (None, ""):
            project.auto_run_cost_limit_usd = max(Decimal("0.00"), Decimal(str(cost_raw)))
    except Exception:
        pass
    # Save optional per-task provider overrides (only accepting active configs owned by request.user)
    owned_ids = set(
        str(pid)
        for pid in ProviderConfig.objects.filter(user=request.user, is_active=True).values_list("id", flat=True)
    )
    role_providers = {}
    for task, _label in ROLE_PROVIDER_SLOTS:
        val = (request.POST.get(f"provider_{task}") or "").strip()
        if val and val in owned_ids:
            role_providers[task] = val
    has_provider_fields = any(f"provider_{task}" in request.POST for task, _ in ROLE_PROVIDER_SLOTS)
    if has_provider_fields:
        project.auto_run_role_providers = role_providers

    # Save optional author-calibrated quality rubric for Reader & Manager Final QA
    has_rubric_fields = any(
        k in request.POST
        for k in ("rubric_hook", "rubric_pacing", "rubric_payoff", "rubric_voice", "rubric_golden_excerpt", "rubric_avoid_note")
    )
    if has_rubric_fields:
        weights = {}
        for key in ("hook", "pacing", "payoff", "voice"):
            raw_w = (request.POST.get(f"rubric_{key}") or "").strip()
            if raw_w != "":
                try:
                    weights[key] = max(0, min(100, int(raw_w)))
                except ValueError:
                    pass
        project.quality_rubric = {
            "weights": weights,
            "golden_excerpt": (request.POST.get("rubric_golden_excerpt") or "").strip()[:1200],
            "avoid_note": (request.POST.get("rubric_avoid_note") or "").strip()[:400],
        }

    # Save optional target words per chapter / tolerance right from Studio Direction
    if "target_words_per_chapter" in request.POST:
        try:
            tw = max(300, min(10000, int(request.POST.get("target_words_per_chapter") or project.target_words_per_chapter)))
            project.target_words_per_chapter = tw
        except (TypeError, ValueError):
            pass
    if "tolerance_percent" in request.POST:
        try:
            tol = max(5, min(50, int(request.POST.get("tolerance_percent") or project.tolerance_percent)))
            project.tolerance_percent = tol
        except (TypeError, ValueError):
            pass
    if request.POST.get("apply_words_to_uncommitted") == "1":
        from taletomo.planning.models import ChapterPlan
        for pl in ChapterPlan.objects.filter(chapter__project=project).exclude(
            chapter__status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]
        ):
            pl.target_words = project.target_words_per_chapter
            pl.tolerance_percent = project.tolerance_percent
            pl.continuity_requirements = strip_stale_word_requirements(pl.continuity_requirements)
            pl.save(update_fields=["target_words", "tolerance_percent", "continuity_requirements", "updated_at"])

    # Save optional 1–3 Reader Panel personas
    has_persona_fields = any(f"persona_{i}_name" in request.POST for i in (1, 2, 3))
    if has_persona_fields:
        personas = []
        for i in (1, 2, 3):
            name = (request.POST.get(f"persona_{i}_name") or "").strip()[:80]
            bg = (request.POST.get(f"persona_{i}_background") or "").strip()[:100]
            traits = (request.POST.get(f"persona_{i}_personality") or "").strip()[:300]
            if not (name or bg or traits):
                continue
            age_raw = (request.POST.get(f"persona_{i}_age") or "").strip()
            age_val = ""
            if age_raw:
                try:
                    age_val = max(8, min(110, int(age_raw)))
                except ValueError:
                    age_val = ""
            personas.append({
                "id": f"r{i}",
                "enabled": request.POST.get(f"persona_{i}_enabled") == "1",
                "name": name or f"Reader {i}",
                "age": age_val,
                "gender": (request.POST.get(f"persona_{i}_gender") or "").strip()[:40],
                "background": bg,
                "personality": traits,
            })
        project.reader_personas = personas[:3]

    project.auto_run_steering_note = request.POST.get("steering_note", "").strip()
    update_fields = [
        "target_words_per_chapter",
        "tolerance_percent",
        "auto_run_target_chapter",
        "auto_run_quality_threshold",
        "auto_run_max_revisions",
        "auto_run_pause_every",
        "auto_run_token_limit",
        "auto_run_cost_limit_usd",
        "auto_run_steering_note",
        "updated_at",
    ]
    if has_provider_fields:
        update_fields.append("auto_run_role_providers")
    if has_rubric_fields:
        update_fields.append("quality_rubric")
    if has_persona_fields:
        update_fields.append("reader_personas")
    project.save(update_fields=update_fields)
    messages.success(request, "Auto-Run settings and Author Direction saved.")
    return redirect("taletomo:project_studio", project_id=project.id)


@login_required
@require_POST
def project_autorun_steer(request, project_id):
    """Natural-language Manager command & live steering chat endpoint."""
    from taletomo.generation.studio_agents import ManagerAgent

    project = get_object_or_404(Project, id=project_id, owner=request.user)
    msg = (request.POST.get("message") or "").strip()
    if not msg:
        return JsonResponse({"ok": False, "error": "Empty message"}, status=400)

    AutonomousNovelRunner.log_event(
        project,
        "author",
        msg,
        chapter_number=None,
    )
    outcome = ManagerAgent.handle_author_command(project, msg, request.user)
    project.refresh_from_db()
    recent = [e.to_dict() for e in AgentLog.objects.filter(project=project).order_by("-created_at", "-id")[:100]]
    recent.reverse()
    return JsonResponse(
        {
            "ok": True,
            "intent": outcome.get("intent"),
            "action_taken": outcome.get("action_taken"),
            "reply": outcome.get("reply"),
            "steering_note": project.auto_run_steering_note,
            "status": project.auto_run_status,
            "log": recent,
        }
    )


@login_required
@require_POST
def project_autorun_revise_chapter(request, project_id):
    """Retroactively revises an earlier chapter into a new DraftArtifact version."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    try:
        chapter_number = int(request.POST.get("chapter_number") or 0)
    except (TypeError, ValueError):
        messages.error(request, "Please enter a valid chapter number.")
        return redirect("taletomo:project_studio", project_id=project.id)

    instruction = (request.POST.get("instruction") or "").strip()
    try:
        result = AutonomousNovelRunner.revise_existing_chapter(
            project=project,
            chapter_number=chapter_number,
            instruction=instruction,
            user=request.user,
        )
        if result["changed"]:
            fb = dict(project.auto_run_last_feedback or {})
            fb["last_revision"] = result
            project.auto_run_last_feedback = fb
            project.save(update_fields=["auto_run_last_feedback", "updated_at"])
            ripple_note = (
                f" Impact Ripple flagged {len(result.get('ripple') or [])} downstream chapter(s)."
                if result.get("ripple")
                else ""
            )
            messages.success(
                request,
                f"Revised Chapter {chapter_number}: v{result.get('previous_version', '?')} → v{result['version_number']} "
                f"({result.get('previous_word_count', '?')} → {result['word_count']} words, "
                f"Reader {result.get('previous_score', '-')}/10 → {result.get('score', '-')}/10).{ripple_note}",
            )
        else:
            messages.info(request, f"Chapter {chapter_number} had no material changes; kept v{result['version_number']}.")
    except Exception as exc:
        messages.error(request, f"Revision failed for Chapter {chapter_number}: {exc}")

    return redirect("taletomo:project_studio", project_id=project.id)


@login_required
@require_POST
def project_autorun_restore_draft(request, project_id):
    """Non-destructively switches a chapter's active draft back to a preserved version."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    draft_id = (request.POST.get("draft_id") or "").strip()
    chapter_number_raw = (request.POST.get("chapter_number") or "").strip()
    try:
        chapter_number = int(chapter_number_raw)
    except (TypeError, ValueError):
        messages.error(request, "Invalid chapter number.")
        return redirect("taletomo:project_studio", project_id=project.id)

    chapter = get_object_or_404(Chapter, project=project, chapter_number=chapter_number)
    target_draft = get_object_or_404(DraftArtifact, id=draft_id, chapter=chapter)
    chapter.active_draft_id = target_draft.id
    chapter.current_word_count = target_draft.word_count
    chapter.save(update_fields=["active_draft_id", "current_word_count", "updated_at"])
    AutonomousNovelRunner.cleanup_superseded_findings(chapter, target_draft.id)
    AutonomousNovelRunner.log_event(
        project,
        "author",
        f"Rolled back Chapter {chapter.chapter_number} to v{target_draft.version_number} ({target_draft.word_count} words).",
        chapter_number=chapter.chapter_number,
        detail="All versions remain preserved in Versions & Diff Compare.",
    )
    messages.success(
        request,
        f"Restored Chapter {chapter.chapter_number} to v{target_draft.version_number} ({target_draft.word_count} words).",
    )
    return redirect("taletomo:project_studio", project_id=project.id)


@login_required
def project_autorun_logs_export(request, project_id):
    """Exports filtered AgentLog thought history as downloadable Markdown or JSON."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    fmt = (request.GET.get("format") or "md").strip().lower()
    chapter_param = request.GET.get("chapter") or ""
    role_param = request.GET.get("role") or ""
    query_param = request.GET.get("q") or ""
    rows = list(
        _filtered_agent_logs_qs(project, chapter_param, role_param, query_param)
        .order_by("-created_at", "-id")[:2000]
    )
    rows.reverse()
    safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", project.slug or "novel").strip("-") or "novel"

    if fmt == "json":
        payload = json.dumps(
            {
                "project": project.title,
                "filters": {"chapter": chapter_param or "all", "role": role_param or "all", "q": query_param},
                "count": len(rows),
                "entries": [e.to_dict() for e in rows],
            },
            indent=2,
            ensure_ascii=False,
        )
        resp = HttpResponse(payload, content_type="application/json; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="agent-log-{safe_slug}.json"'
        return resp

    lines = [f"# Agent Thought Log — {project.title}", ""]
    for e in rows:
        ch_part = f" · Ch {e.chapter_number}" if e.chapter_number else ""
        lines.append(f"## [{e.created_at.strftime('%Y-%m-%d %H:%M:%S')}] {e.role.upper()}{ch_part}")
        lines.append(e.message)
        if e.detail:
            lines.append("")
            lines.append(f"> {e.detail}")
        lines.append("")
    resp = HttpResponse("\n".join(lines), content_type="text/markdown; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="agent-log-{safe_slug}.md"'
    return resp


@login_required
def project_autorun_stream(request, project_id):
    """Bounded SSE stream delivering live Studio updates without polling jitter."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter_param = request.GET.get("chapter") or ""
    role_param = request.GET.get("role") or ""
    query_param = request.GET.get("q") or ""
    try:
        limit = int(request.GET.get("limit") or 150)
    except ValueError:
        limit = 150

    def event_gen():
        for tick in range(8):
            close_old_connections()
            proj = Project.objects.filter(id=project.id, owner=request.user).first()
            if not proj:
                break
            AutonomousNovelRunner.recover_if_stale(proj)
            payload = _build_status_payload(
                proj,
                chapter_param=chapter_param,
                role_param=role_param,
                query_param=query_param,
                limit=limit,
                offset=0,
            )
            yield f"event: update\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if payload["status"] != Project.AutoRunStatus.RUNNING:
                break
            if tick < 7:
                time.sleep(2.5)

    resp = StreamingHttpResponse(event_gen(), content_type="text/event-stream")
    resp["Cache-Control"] = "no-cache"
    resp["X-Accel-Buffering"] = "no"
    return resp


@login_required
def project_autorun_status(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.recover_if_stale(project)
    try:
        limit = int(request.GET.get("limit") or 150)
    except ValueError:
        limit = 150
    try:
        offset = int(request.GET.get("offset") or 0)
    except ValueError:
        offset = 0
    payload = _build_status_payload(
        project,
        chapter_param=request.GET.get("chapter") or "",
        role_param=request.GET.get("role") or "",
        query_param=request.GET.get("q") or "",
        limit=limit,
        offset=offset,
    )
    return JsonResponse(payload)
