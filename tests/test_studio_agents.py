import json
from datetime import timedelta
import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from taletomo.consistency.models import ContinuityFinding, FindingCategory, FindingSeverity, FindingStatus
from taletomo.generation.models import DraftArtifact, DraftStatus, GenerationJob, JobStatus
from taletomo.generation.studio_agents import (
    ArchitectPlannerAgent,
    AutonomousNovelRunner,
    _ArchitectPlanSchema,
    _generate_validated_json,
    _is_duplicate_entity,
)
from taletomo.planning.autopilot import AutoPilotService
from taletomo.planning.models import AgentLog, Chapter, ChapterPlan, Project, ScenePlan
from taletomo.planning.services import PlanningService
from taletomo.providers.adapters import ProviderResponse


class _SequenceAdapter:
    """Minimal fake adapter returning scripted responses in sequence."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0

    def generate_text(self, prompt, system_prompt="", model=None, max_tokens=1500, temperature=0.2, response_format=None):
        content = self.outputs[min(self.calls, len(self.outputs) - 1)]
        self.calls += 1
        return ProviderResponse(content=content, model="test-model", total_tokens=10)


@pytest.mark.django_db
def test_fuzzy_entity_deduplication_is_genre_agnostic():
    assert _is_duplicate_entity("Lin Corp", ["Lin Corporation"]) is True
    assert _is_duplicate_entity("Azure Sect", ["Azure Order"]) is True
    assert _is_duplicate_entity("Second Uncle", ["Lin Zhenguo", "Second Uncle"]) is True
    assert _is_duplicate_entity("Ironhold Kingdom", ["Ironhold"]) is True
    assert _is_duplicate_entity("Elena Vance", ["Marcus Thorne"]) is False
    assert _is_duplicate_entity("", ["Anything"]) is True


def test_generate_validated_json_retries_once_on_bad_output():
    adapter = _SequenceAdapter([
        "not valid json at all",
        json.dumps({"title": "The Breaking Point", "objectives": ["Escape"], "scenes": []}),
    ])
    parsed, raw = _generate_validated_json(
        adapter=adapter,
        prompt="Plan chapter",
        system_prompt="Return JSON",
        schema_cls=_ArchitectPlanSchema,
        retries=1,
    )
    assert adapter.calls == 2
    assert parsed.title == "The Breaking Point"
    assert raw["objectives"] == ["Escape"]


@pytest.mark.django_db
def test_cleanup_superseded_findings_marks_old_draft_findings():
    user = get_user_model().objects.create_user(username="studio_test_1", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Test Novel", premise="A test premise", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()
    d1 = DraftArtifact.objects.create(chapter=ch, version_number=1, prose_content="old", word_count=1)
    d2 = DraftArtifact.objects.create(chapter=ch, version_number=2, prose_content="new", word_count=1)
    ContinuityFinding.objects.create(
        project=project, chapter=ch, draft_id=d1.id, category=FindingCategory.LENGTH,
        severity=FindingSeverity.WARNING, claim="Old draft issue", status=FindingStatus.OPEN,
    )
    ContinuityFinding.objects.create(
        project=project, chapter=ch, draft_id=d2.id, category=FindingCategory.LENGTH,
        severity=FindingSeverity.WARNING, claim="New draft issue", status=FindingStatus.OPEN,
    )

    cleaned = AutonomousNovelRunner.cleanup_superseded_findings(ch, d2.id)
    assert cleaned == 1
    assert ContinuityFinding.objects.filter(project=project, status=FindingStatus.OPEN).count() == 1
    assert ContinuityFinding.objects.filter(project=project, status=FindingStatus.SUPERSEDED).count() == 1


@pytest.mark.django_db
def test_recover_if_stale_pauses_dead_running_project():
    user = get_user_model().objects.create_user(username="studio_test_2", password="pw")
    project = Project.objects.create(
        owner=user, title="Stale Test", premise="Test", target_chapters=10,
        auto_run_status=Project.AutoRunStatus.RUNNING, auto_run_current_chapter=3,
    )
    recovered = AutonomousNovelRunner.recover_if_stale(project)
    project.refresh_from_db()
    assert recovered is True
    assert project.auto_run_status == Project.AutoRunStatus.PAUSED
    assert AgentLog.objects.filter(project=project, role="system").exists()


@pytest.mark.django_db
def test_agent_log_filtering_via_status_api():
    user = get_user_model().objects.create_user(username="studio_test_3", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Log Filter Test", premise="Test", target_chapters=5
    )
    AutonomousNovelRunner.log_event(project, "writer", "Drafting ch 1", chapter_number=1)
    AutonomousNovelRunner.log_event(project, "reader", "Score 8/10", chapter_number=1)
    AutonomousNovelRunner.log_event(project, "reader", "Score 9/10", chapter_number=2)

    client = Client()
    client.force_login(user)
    url = reverse("taletomo:project_autorun_status", args=[project.id])
    resp = client.get(f"{url}?chapter=1&role=reader")
    assert resp.status_code == 200
    data = resp.json()
    assert data["chapters"] == [1, 2]
    assert len(data["log"]) == 1
    assert data["log"][0]["message"] == "Score 8/10"


@pytest.mark.django_db
def test_reap_expired_jobs_clears_zombie_generating_job():
    user = get_user_model().objects.create_user(username="studio_test_4", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Zombie Job Test", premise="Test", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()
    zombie = GenerationJob.objects.create(
        project=project,
        user=user,
        job_type="chapter_draft",
        idempotency_key="zombie-key-1",
        target_chapter_id=ch.id,
        status=JobStatus.GENERATING,
        lease_expires_at=timezone.now() - timedelta(minutes=5),
    )
    reaped = AutoPilotService.reap_expired_jobs(user=user)
    zombie.refresh_from_db()
    assert reaped == 1
    assert zombie.status == JobStatus.FAILED


@pytest.mark.django_db
def test_architect_detects_placeholder_scene_plan():
    user = get_user_model().objects.create_user(username="studio_test_5", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Architect Test", premise="Test", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()
    plan, _ = ChapterPlan.objects.get_or_create(chapter=ch, defaults={"target_words": 800})
    plan.objectives = ["Establish stakes"]
    plan.required_beats = ["Opening"]
    plan.save()
    ScenePlan.objects.create(
        chapter_plan=plan,
        scene_order=1,
        objective="Opening beat and narrative establishment for Chapter 1",
        conflict="Tension",
    )
    assert ArchitectPlannerAgent.needs_planning(ch) is True


@pytest.mark.django_db
def test_revise_existing_chapter_preserves_previous_version():
    user = get_user_model().objects.create_user(username="studio_test_6", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Retro Revise Test", premise="Test", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()
    ch.status = Chapter.Status.LOCKED
    d1 = DraftArtifact.objects.create(
        chapter=ch, version_number=1, prose_content="Original chapter text.", word_count=3, status=DraftStatus.ACCEPTED
    )
    ch.active_draft_id = d1.id
    ch.save()

    revised_text = " ".join(["Revised prose sentence with sharper tension and pacing."] * 10)
    adapter = _SequenceAdapter([
        json.dumps({"score": 6, "hook_strength": 6, "pacing": 6, "emotional_payoff": 6, "weaknesses": ["Flat"], "revision_instructions": "Sharpen it", "next_chapter_note": "Keep pace tight"}),
        revised_text,
        json.dumps({"score": 8, "hook_strength": 8, "pacing": 8, "emotional_payoff": 8, "weaknesses": [], "revision_instructions": "", "next_chapter_note": "Strong hook"}),
    ])

    result = AutonomousNovelRunner.revise_existing_chapter(
        project=project, chapter_number=1, instruction="Sharpen pacing", user=user, adapter=adapter
    )
    assert result["changed"] is True
    assert result["version_number"] == 2
    assert result["score"] == 8
    assert DraftArtifact.objects.filter(chapter=ch).count() == 2
    assert DraftArtifact.objects.filter(id=d1.id).exists()


def test_detect_repeated_phrases_flags_cross_chapter_and_internal_repetition():
    from taletomo.generation.studio_agents import detect_repeated_phrases

    recent = ["She offered a quiet sharp smile across the room."]
    current = (
        "Once more she offered a quiet sharp smile. "
        "Her fingers tapped mahogany table nervously. "
        "Her fingers tapped mahogany table nervously. "
        "Her fingers tapped mahogany table nervously."
    )
    flagged = detect_repeated_phrases(current, recent)
    assert any("quiet sharp smile" in p for p in flagged)
    assert any("fingers tapped mahogany table" in p for p in flagged)


@pytest.mark.django_db
def test_maybe_update_arc_summary_rolls_up_at_interval():
    user = get_user_model().objects.create_user(username="studio_test_7", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Arc Summary Test", premise="Test", target_chapters=25
    )
    adapter = _SequenceAdapter(["A dramatic opening arc culminating in a hard-won alliance."])
    assert AutonomousNovelRunner.maybe_update_arc_summary(project, chapter_number=10, adapter=adapter, interval=25) is None
    summary = AutonomousNovelRunner.maybe_update_arc_summary(project, chapter_number=25, adapter=adapter, interval=25)
    project.refresh_from_db()
    assert summary and "alliance" in summary
    assert project.story_ledger["arc_summaries"][0]["range"] == "Ch 1-25"


@pytest.mark.django_db
def test_studio_telemetry_api_returns_scores_and_tokens():
    user = get_user_model().objects.create_user(username="studio_test_8", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Telemetry Test", premise="Test", target_chapters=5
    )
    AutonomousNovelRunner.log_event(project, "reader", "Score 7/10 (hook 7, pacing 7, payoff 7).", chapter_number=1)
    AutonomousNovelRunner.log_event(project, "reader", "Score 9/10 (hook 9, pacing 9, payoff 8).", chapter_number=2)
    GenerationJob.objects.create(
        project=project, user=user, job_type="chapter_draft", idempotency_key="tel-1",
        status=JobStatus.READY, confirmed_tokens=4200,
    )
    client = Client()
    client.force_login(user)
    resp = client.get(reverse("taletomo:project_autorun_status", args=[project.id]))
    assert resp.status_code == 200
    tel = resp.json()["telemetry"]
    assert tel["scores"] == [{"ch": 1, "score": 7}, {"ch": 2, "score": 9}]
    assert tel["total_tokens"] == 4200


def test_word_count_directive_and_generic_title_detection():
    from taletomo.generation.studio_agents import compute_word_count_directive, is_generic_chapter_title

    assert "Trim roughly 400" in compute_word_count_directive(1200, 800, 15)
    assert "Expand roughly 300" in compute_word_count_directive(500, 800, 15)
    assert compute_word_count_directive(820, 800, 15) == ""

    assert is_generic_chapter_title("") is True
    assert is_generic_chapter_title("Chapter 5") is True
    assert is_generic_chapter_title("ch. 12") is True
    assert is_generic_chapter_title("Shorting My Own Funeral") is False


@pytest.mark.django_db
def test_ensure_chapter_title_replaces_generic_title():
    user = get_user_model().objects.create_user(username="studio_test_9", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Auto Title Test", premise="Test", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()
    ch.title = "Chapter 1"
    ch.save()
    adapter = _SequenceAdapter(["Chapter 1: Ashen Promises"])
    new_title = AutonomousNovelRunner.ensure_chapter_title(ch, "Some prose here.", adapter=adapter)
    assert new_title == "Ashen Promises"


@pytest.mark.django_db
def test_preflight_check_blocks_missing_api_key():
    from taletomo.providers.models import ProviderConfig, ProviderType

    user = get_user_model().objects.create_user(username="studio_test_10", password="pw")
    ProviderConfig.objects.create(
        user=user,
        name="Empty OpenAI",
        provider_type=ProviderType.OPENAI_COMPATIBLE,
        endpoint_url="https://api.openai.com/v1",
        is_default=True,
        is_active=True,
    )
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Preflight Test", premise="Test", target_chapters=5
    )
    ok, reason = AutonomousNovelRunner.preflight_check(project, user)
    assert ok is False
    assert "missing an API key" in reason


@pytest.mark.django_db
def test_maybe_save_backup_snapshot_writes_and_prunes(tmp_path):
    user = get_user_model().objects.create_user(username="studio_test_11", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Backup Test", premise="Test", target_chapters=25
    )
    assert AutonomousNovelRunner.maybe_save_backup_snapshot(project, chapter_number=3, interval=25) is None
    path = AutonomousNovelRunner.maybe_save_backup_snapshot(project, chapter_number=25, interval=25, keep=2)
    assert path is not None
    import pathlib
    p = pathlib.Path(path)
    assert p.exists() and p.stat().st_size > 100
    p.unlink(missing_ok=True)


def test_audit_voice_and_pov_drift_catches_slips():
    from taletomo.generation.studio_agents import audit_voice_and_pov_drift

    third_person_bad = " ".join(["I walked down the hall and I stared at my hands and I kept running myself."] * 10)
    warnings = audit_voice_and_pov_drift(third_person_bad, pov="Third Person Limited", tense="Past Tense")
    assert any("POV slip" in w for w in warnings)

    past_bad = " ".join(["She walks slowly and says nothing and stares across the room and runs away."] * 12)
    warnings2 = audit_voice_and_pov_drift(past_bad, pov="Third Person Limited", tense="Past Tense")
    assert any("tense drift" in w for w in warnings2)


@pytest.mark.django_db
def test_provider_manage_bookmark_notes_and_project_manage():
    from taletomo.providers.models import ProviderConfig, ProviderType

    user = get_user_model().objects.create_user(username="studio_test_12", password="pw")
    client = Client()
    client.force_login(user)

    # #1: Provider edit, set default, toggle active, delete
    p1 = ProviderConfig.objects.create(user=user, name="P1", provider_type=ProviderType.FAKE, is_default=True)
    p2 = ProviderConfig.objects.create(user=user, name="P2", provider_type=ProviderType.FAKE, is_default=False)
    r = client.post(reverse("taletomo:settings_provider_manage"), {"config_id": str(p2.id), "action": "set_default"})
    assert r.status_code == 302
    p2.refresh_from_db()
    assert p2.is_default is True
    client.post(reverse("taletomo:settings_provider_manage"), {"config_id": str(p1.id), "action": "toggle_active"})
    p1.refresh_from_db()
    assert p1.is_active is False
    client.post(reverse("taletomo:settings_provider_manage"), {"config_id": str(p1.id), "action": "delete"})
    assert not ProviderConfig.objects.filter(id=p1.id).exists()

    # #3: Bookmark save + #10: Pinned chapter notes + #8: Beat checklist on /edit/
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Full Feature Test", premise="Test", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()
    r_bm = client.post(reverse("taletomo:chapter_read_bookmark", args=[project.id, ch.id]), {"scroll_pct": 64})
    assert r_bm.status_code == 200
    project.refresh_from_db()
    assert project.last_read_chapter_number == 1 and project.last_read_scroll_pct == 64

    client.post(reverse("taletomo:chapter_notes_save", args=[project.id, ch.id]), {"author_notes": "Keep twist subtle."})
    ch.refresh_from_db()
    assert ch.author_notes == "Keep twist subtle."

    plan, _ = ChapterPlan.objects.get_or_create(chapter=ch, defaults={"target_words": 800})
    plan.objectives = ["Find the secret ledger"]
    plan.save()
    DraftArtifact.objects.create(chapter=ch, version_number=1, prose_content="She searched until she found the secret ledger.", word_count=8)
    r_edit = client.get(reverse("taletomo:chapter_edit", args=[project.id, ch.id]))
    assert r_edit.status_code == 200
    assert "BEAT CHECKLIST" in r_edit.content.decode("utf-8")

    # #4: Archive, unarchive, duplicate, soft-delete
    client.post(reverse("taletomo:project_manage", args=[project.id]), {"action": "archive"})
    project.refresh_from_db()
    assert project.status == "archived"
    client.post(reverse("taletomo:project_manage", args=[project.id]), {"action": "unarchive"})
    project.refresh_from_db()
    assert project.status == "active"
    client.post(reverse("taletomo:project_manage", args=[project.id]), {"action": "duplicate"})
    assert Project.objects.filter(owner=user, title__contains="(Copy)").exists()
    client.post(reverse("taletomo:project_manage", args=[project.id]), {"action": "delete"})
    project.refresh_from_db()
    assert project.status == "deleted"


@pytest.mark.django_db
def test_world_steward_evolves_relationships_and_wounds():
    from taletomo.canon.models import Character, CharacterRelationship, CharacterRole
    from taletomo.generation.studio_agents import WorldStewardAgent

    user = get_user_model().objects.create_user(username="studio_test_13", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Rel Test", premise="Test", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()
    Character.objects.create(project=project, name="Alice", role=CharacterRole.PROTAGONIST)
    Character.objects.create(project=project, name="Bob", role=CharacterRole.ANTAGONIST)

    payload = {
        "ledger": {"date": "Day 2", "current_arc": "Betrayal"},
        "new_characters": [],
        "new_factions": [],
        "new_locations": [],
        "relationship_updates": [
            {"source": "Alice", "target": "Bob", "relationship_type": "Rival", "dynamic_status": "hostile", "description": "Fell out"}
        ],
        "character_status_updates": [{"name": "Alice", "wounds_status": "Sprained right ankle"}],
    }
    res = WorldStewardAgent.update_from_chapter(project, ch, "Prose.", adapter=_SequenceAdapter([json.dumps(payload)]))
    assert res["updated_relationships"] == 1
    assert res["updated_statuses"] == 1
    rel = CharacterRelationship.objects.get(project=project)
    assert rel.dynamic_status == "hostile"
    assert Character.objects.get(project=project, name="Alice").wounds_status == "Sprained right ankle"


def test_manager_sanitize_steps_enforces_ordering_and_invariants():
    from taletomo.generation.studio_agents import ManagerAgent

    steps = ManagerAgent.sanitize_steps(
        ["editor", "invalid_agent", "writer", "architect", "researcher", "writer"],
        needs_writer=True,
        needs_architect=True,
    )
    assert "invalid_agent" not in steps
    assert steps.count("writer") == 1
    assert steps[0] == "researcher"
    assert steps.index("architect") < steps.index("writer")

    # Even if LLM drops writer/architect on an undrafted chapter, Manager guarantees them
    enforced = ManagerAgent.sanitize_steps(["reader"], needs_writer=True, needs_architect=True)
    assert "architect" in enforced and "writer" in enforced
    assert enforced.index("architect") < enforced.index("writer")


@pytest.mark.django_db
def test_manager_and_researcher_agents_produce_validated_output():
    from taletomo.generation.studio_agents import ManagerAgent, ResearcherAgent

    user = get_user_model().objects.create_user(username="studio_test_14", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Manager Test", premise="Test", target_chapters=5
    )
    ch = project.chapters.order_by("chapter_number").first()

    mgr_adapter = _SequenceAdapter([
        json.dumps({
            "rationale": "Opening chapter needs setting realism before drafting.",
            "steps": ["researcher", "architect", "writer", "editor", "reader", "steward"],
            "research_focus": "Harbor navigation and guild charters",
        })
    ])
    decision = ManagerAgent.decide_workflow(project, ch, needs_architect=True, has_draft=False, adapter=mgr_adapter)
    assert decision["steps"] == ["researcher", "architect", "writer", "editor", "reader", "steward"]
    assert "realism" in decision["rationale"]

    res_adapter = _SequenceAdapter([
        json.dumps({
            "focus": "Harbor charters",
            "key_facts": ["Ships require seal clearance before dusk."],
            "terminology": ["bill of lading", "harbor master"],
            "avoid_anachronisms": ["radio dispatch"],
        })
    ])
    brief = ResearcherAgent.research(project, ch, focus="Harbor charters", adapter=res_adapter)
    assert brief["key_facts"] == ["Ships require seal clearance before dusk."]

    plan, _ = ChapterPlan.objects.get_or_create(chapter=ch, defaults={"target_words": 800})
    ResearcherAgent.inject_into_plan(ch, brief)
    plan.refresh_from_db()
    assert any(str(r).startswith("Research Brief:") for r in plan.continuity_requirements)


@pytest.mark.django_db
def test_manager_final_qa_can_push_8_to_9_and_approve():
    from taletomo.generation.studio_agents import ManagerAgent

    user = get_user_model().objects.create_user(username="studio_test_15", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="QA Test", premise="Test", target_chapters=2
    )
    ch = project.chapters.order_by("chapter_number").first()

    # Even when Reader gives 8/10 (meets threshold=8), Manager can veto aiming for 9/10
    adapter = _SequenceAdapter([
        json.dumps({
            "approve": False,
            "target_score": 9,
            "rationale": "Strong chapter, but the ending hook can hit harder.",
            "upgrade_directive": "Cut the last summary line and end on dialogue.",
        }),
        json.dumps({
            "approve": True,
            "target_score": 9,
            "rationale": "Ending now lands cleanly.",
            "upgrade_directive": "",
        }),
    ])
    critique = {"score": 8, "hook_strength": 7, "pacing": 8, "emotional_payoff": 8, "weaknesses": ["Soft ending"]}
    d1 = ManagerAgent.final_qa(project, ch, "Prose.", critique, threshold=8, blockers_count=0, warnings_count=0, adapter=adapter)
    assert d1["approve"] is False
    assert d1["target_score"] == 9
    assert "dialogue" in d1["upgrade_directive"]

    d2 = ManagerAgent.final_qa(project, ch, "Sharper prose.", critique, threshold=8, blockers_count=0, warnings_count=0, adapter=adapter)
    assert d2["approve"] is True


@pytest.mark.django_db
def test_security_open_redirect_blocked_and_dotted_key_redacted():
    from taletomo.core.crypto import redact_secrets

    sample = "Error with key 0123456789abcdef0123456789abcdef.AbCdEfGhIjKlMnOp"
    redacted = redact_secrets(sample)
    assert "0123456789abcdef0123456789abcdef" not in redacted
    assert "[REDACTED_API_KEY]" in redacted

    user = get_user_model().objects.create_user(username="studio_test_16", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Redirect Sec Test", premise="Test", target_chapters=2
    )
    client = Client()
    client.force_login(user)
    resp = client.post(
        reverse("taletomo:project_autorun_stop", args=[project.id]),
        {"next": "https://evil.example/phish"},
    )
    assert resp.status_code == 302
    assert "evil.example" not in resp["Location"]
    assert f"/projects/{project.id}/studio/" in resp["Location"]
