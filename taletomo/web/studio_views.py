"""Dedicated view module for Autonomous Agent Studio & Auto-Run controls."""

import re
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from taletomo.consistency.models import FindingStatus
from taletomo.generation.models import GenerationJob
from taletomo.generation.studio_agents import AutonomousNovelRunner
from taletomo.planning.models import AgentLog, Chapter, Project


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


def _studio_telemetry(project):
    """Computes compact Reader score series (last 20 chapters) and token telemetry."""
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

    total_tokens = (
        GenerationJob.objects.filter(project=project).aggregate(t=Sum("confirmed_tokens"))["t"] or 0
    )
    approved_count = project.chapters.filter(status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]).count()
    avg_tokens = int(total_tokens / approved_count) if approved_count else 0
    return {
        "scores": scores,
        "total_tokens": int(total_tokens),
        "avg_tokens": avg_tokens,
    }


@login_required
def project_studio(request, project_id):
    """Dedicated workspace for the autonomous Architect -> Writer -> Editor -> Reader agent studio."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.recover_if_stale(project)
    approved_count = project.chapters.filter(status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]).count()
    open_findings = project.continuity_findings.filter(status=FindingStatus.OPEN).count()
    recent_logs = [e.to_dict() for e in AgentLog.objects.filter(project=project).order_by("-created_at")[:100]]
    recent_logs.reverse()
    raw_ledger = dict(project.story_ledger or {})
    story_ledger = {
        "date": raw_ledger.get("date", ""),
        "current_arc": raw_ledger.get("current_arc", ""),
        "resources": raw_ledger.get("resources") or raw_ledger.get("cash") or "",
        "stakes": raw_ledger.get("stakes") or raw_ledger.get("debt_ratio") or "",
        "position": raw_ledger.get("position") or raw_ledger.get("net_worth") or "",
        "holdings": raw_ledger.get("holdings") or [],
        "summary_note": raw_ledger.get("summary_note", ""),
    }
    telemetry = _studio_telemetry(project)
    context = {
        "project": project,
        "approved_count": approved_count,
        "open_findings": open_findings,
        "recent_logs": recent_logs,
        "story_ledger": story_ledger,
        "telemetry": telemetry,
    }
    return render(request, "taletomo/project_studio.html", context)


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
        max_revs = max(0, min(10, int(request.POST.get("max_revisions") or project.auto_run_max_revisions or 2)))
    except (TypeError, ValueError):
        max_revs = project.auto_run_max_revisions or 2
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

    started = AutonomousNovelRunner.start_background(project, request.user)
    if started:
        messages.success(
            request,
            f"Auto-Run started (Writer → Editor → Reader loop) up to Chapter {target}. Click Pause or Stop anytime.",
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
        project.auto_run_max_revisions = max(0, min(10, int(request.POST.get("max_revisions") or project.auto_run_max_revisions)))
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
    project.auto_run_steering_note = request.POST.get("steering_note", "").strip()
    project.save(
        update_fields=[
            "auto_run_target_chapter",
            "auto_run_quality_threshold",
            "auto_run_max_revisions",
            "auto_run_pause_every",
            "auto_run_token_limit",
            "auto_run_cost_limit_usd",
            "auto_run_steering_note",
            "updated_at",
        ]
    )
    messages.success(request, "Auto-Run settings and Author Direction saved.")
    return redirect("taletomo:project_studio", project_id=project.id)


@login_required
@require_POST
def project_autorun_steer(request, project_id):
    """Quick 'btw / steer' chat endpoint injected live into the running Writer/Editor/Reader loop."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    msg = (request.POST.get("message") or "").strip()
    if not msg:
        return JsonResponse({"ok": False, "error": "Empty message"}, status=400)

    current = (project.auto_run_steering_note or "").strip()
    updated = f"{current}\n- [Author btw]: {msg}" if current else msg
    if len(updated) > 2500:
        updated = updated[-2500:]
    project.auto_run_steering_note = updated
    project.save(update_fields=["auto_run_steering_note", "updated_at"])

    AutonomousNovelRunner.log_event(
        project,
        "author",
        msg,
        chapter_number=project.auto_run_current_chapter or None,
        detail="Added to active steering direction for next Writer / Editor / Reader pass.",
    )
    recent = [e.to_dict() for e in AgentLog.objects.filter(project=project).order_by("-created_at")[:100]]
    recent.reverse()
    return JsonResponse({"ok": True, "steering_note": project.auto_run_steering_note, "log": recent})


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
            messages.success(
                request,
                f"Revised Chapter {chapter_number} → v{result['version_number']} "
                f"({result['word_count']} words, Reader {result.get('score', '-')}/10). "
                "Previous draft is preserved in Versions.",
            )
        else:
            messages.info(request, f"Chapter {chapter_number} had no material changes; kept v{result['version_number']}.")
    except Exception as exc:
        messages.error(request, f"Revision failed for Chapter {chapter_number}: {exc}")

    return redirect("taletomo:project_studio", project_id=project.id)


@login_required
def project_autorun_status(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.recover_if_stale(project)
    approved_count = project.chapters.filter(status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]).count()
    open_findings = project.continuity_findings.filter(status=FindingStatus.OPEN).count()

    qs = AgentLog.objects.filter(project=project)
    chapter_param = (request.GET.get("chapter") or "").strip()
    role_param = (request.GET.get("role") or "").strip().lower()
    if chapter_param and chapter_param != "all":
        try:
            qs = qs.filter(chapter_number=int(chapter_param))
        except ValueError:
            pass
    if role_param and role_param != "all":
        qs = qs.filter(role=role_param)

    log_entries = [e.to_dict() for e in qs.order_by("-created_at")[:150]]
    log_entries.reverse()
    chapters = list(
        AgentLog.objects.filter(project=project, chapter_number__isnull=False)
        .values_list("chapter_number", flat=True)
        .distinct()
        .order_by("chapter_number")
    )

    telemetry = _studio_telemetry(project)
    return JsonResponse(
        {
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
            "error": project.auto_run_error,
        }
    )
