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


@pytest.mark.django_db
def test_agent_usage_aggregates_into_true_caps_and_telemetry():
    from decimal import Decimal
    from taletomo.generation.models import GenerationJob
    from taletomo.generation.studio_agents import AutonomousNovelRunner, ReaderCriticAgent
    from taletomo.planning.models import AgentUsage, Chapter, Project
    from taletomo.providers.adapters import ProviderResponse

    class _UsageAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "TestProvider", "get_model_for_task": lambda *a: "test-m"})()

        def generate_text(self, **kwargs):
            return ProviderResponse(
                content='{"score": 8, "hook_strength": 8, "pacing": 8, "emotional_payoff": 8, "strengths": ["ok"], "weaknesses": [], "revision_instructions": "", "next_chapter_note": ""}',
                prompt_tokens=120,
                completion_tokens=80,
                total_tokens=200,
                cost_usd=Decimal("0.0150"),
                model="test-m",
            )

    user = get_user_model().objects.create_user(username="usage_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Usage Ledger Test", premise="Test", target_chapters=2
    )
    ch1 = Chapter.objects.get(project=project, chapter_number=1)

    GenerationJob.objects.create(
        project=project,
        user=user,
        job_type="chapter_draft",
        idempotency_key="usage-writer-1",
        confirmed_tokens=500,
        confirmed_cost=Decimal("0.0200"),
    )
    ReaderCriticAgent.review(chapter=ch1, prose="Some prose.", adapter=_UsageAdapter())

    assert AgentUsage.objects.filter(project=project, role="reader").count() == 1
    summary = AutonomousNovelRunner.get_project_usage_summary(project)
    assert summary["writer_tokens"] == 500
    assert summary["agent_tokens"] == 200
    assert summary["total_tokens"] == 700
    assert abs(summary["total_cost_usd"] - 0.035) < 1e-6
    roles = {r["role"]: r["tokens"] for r in summary["by_role"]}
    assert roles["writer"] == 500
    assert roles["reader"] == 200

    # Combined tokens (700) >= cap (650), even though writer alone (500) < 650
    project.auto_run_token_limit = 650
    project.auto_run_status = Project.AutoRunStatus.RUNNING
    project.save(update_fields=["auto_run_token_limit", "auto_run_status"])
    AutonomousNovelRunner.run_batch(str(project.id), user.id)
    project.refresh_from_db()
    assert project.auto_run_status == Project.AutoRunStatus.PAUSED
    assert "incl. agents" in project.auto_run_error


def test_openai_adapter_retry_after_and_503_backoff(monkeypatch):
    import httpx
    from taletomo.providers.adapters import OpenAICompatibleAdapter
    from taletomo.providers.models import ProviderConfig, ProviderType

    sleeps = []
    monkeypatch.setattr("taletomo.providers.adapters.time.sleep", lambda s: sleeps.append(s))

    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="rate limited")
        if attempts["n"] == 2:
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Success!"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    cfg = ProviderConfig(
        name="MockHTTP",
        provider_type=ProviderType.OPENAI_COMPATIBLE,
        endpoint_url="https://api.openai.com/v1",
        default_drafting_model="gpt-4o-mini",
    )
    adapter = OpenAICompatibleAdapter(
        cfg,
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=1.0,
        max_retries=3,
    )
    resp = adapter.generate_text(prompt="hi")
    assert resp.content == "Success!"
    assert attempts["n"] == 3
    assert sleeps[0] == 3.0
    assert 2.0 <= sleeps[1] <= 2.5


@pytest.mark.django_db
def test_fallback_provider_adapter_and_role_provider_ownership():
    from taletomo.providers.adapters import FallbackProviderAdapter, ProviderGateway, ProviderResponse
    from taletomo.providers.models import ProviderConfig, ProviderType

    owner = get_user_model().objects.create_user(username="fb_owner", password="pw")
    other = get_user_model().objects.create_user(username="fb_other", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=owner, title="Failover Test", premise="Test", target_chapters=2
    )
    p1 = ProviderConfig.objects.create(
        user=owner, name="Primary", provider_type=ProviderType.FAKE, is_default=True, is_active=True
    )
    p2 = ProviderConfig.objects.create(
        user=owner, name="Backup", provider_type=ProviderType.FAKE, is_default=False, is_active=True
    )
    foreign = ProviderConfig.objects.create(
        user=other, name="Foreign", provider_type=ProviderType.FAKE, is_default=True, is_active=True
    )

    class _BoomAdapter:
        def __init__(self, cfg):
            self.config = cfg

        def generate_text(self, **kwargs):
            raise RuntimeError("primary down")

    class _OkAdapter:
        def __init__(self, cfg):
            self.config = cfg

        def generate_text(self, **kwargs):
            return ProviderResponse(content="from backup", model="backup-m")

    fb = FallbackProviderAdapter([_BoomAdapter(p1), _OkAdapter(p2)], task="planning")
    out = fb.generate_text(prompt="test")
    assert out.content == "from backup"
    assert fb.last_used_config.id == p2.id

    # Owner UI settings POST ignores foreign provider UUID
    client = Client()
    client.force_login(owner)
    client.post(
        reverse("taletomo:project_autorun_settings", args=[project.id]),
        {
            "target_chapter": 5,
            "quality_threshold": 8,
            "max_revisions": 2,
            "pause_every": 0,
            "provider_planning": str(p2.id),
            "provider_drafting": str(foreign.id),
            "steering_note": "Keep crisp.",
        },
    )
    project.refresh_from_db()
    assert project.auto_run_role_providers == {"planning": str(p2.id)}
    resolved = ProviderGateway.get_adapter_with_fallback(user=owner, project=project, task="planning")
    assert isinstance(resolved, FallbackProviderAdapter)
    assert resolved.adapters[0].config.id == p2.id


@pytest.mark.django_db
def test_arc_summary_locking_and_story_memory_view():
    from taletomo.generation.studio_agents import ArchitectPlannerAgent, AutonomousNovelRunner
    from taletomo.planning.models import ArcSummary, Chapter
    from taletomo.providers.adapters import ProviderResponse

    user = get_user_model().objects.create_user(username="mem_owner", password="pw")
    other = get_user_model().objects.create_user(username="mem_other", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Memory Test", premise="Test", target_chapters=5
    )
    ch1 = Chapter.objects.get(project=project, chapter_number=1)
    ch1.current_summary = "Protagonist enters the harbor."
    ch1.save(update_fields=["current_summary"])

    arc = ArcSummary.objects.create(
        project=project,
        start_chapter=1,
        end_chapter=25,
        summary="Author-pinned canonical summary.",
        is_locked=True,
    )

    class _ArchivistAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "A", "get_model_for_task": lambda *a: "m"})()
            self.prompts = []

        def generate_text(self, prompt="", **kwargs):
            self.prompts.append(prompt)
            return ProviderResponse(
                content='{"title": "Harbor Mist", "objectives": ["o"], "required_beats": ["b"], "prohibited_outcomes": [], "scenes": [{"scene_order": 1, "objective": "o", "conflict": "c", "estimated_words": 400}]}',
                model="m",
            )

    ad = _ArchivistAdapter()
    # Locked summary must NOT be overwritten by auto-rollup
    res = AutonomousNovelRunner.regenerate_arc_summary(project, 1, 25, adapter=ad, force=False)
    assert res == "Author-pinned canonical summary."
    assert len(ad.prompts) == 0

    # Architect prompt receives pinned ArcSummary
    ch2 = Chapter.objects.get(project=project, chapter_number=2)
    ArchitectPlannerAgent.plan_chapter(ch2, adapter=ad)
    assert "Author-pinned canonical summary." in ad.prompts[0]

    # Story Memory UI CRUD & tenant isolation
    c = Client()
    c.force_login(user)
    page = c.get(reverse("taletomo:project_memory", args=[project.id]))
    assert page.status_code == 200
    assert "Author-pinned canonical summary." in page.content.decode()

    c.post(
        reverse("taletomo:project_memory", args=[project.id]),
        {
            "action": "save_ledger",
            "date": "Autumn Day 3",
            "current_arc": "Harbor Inquiry",
            "resources": "40 silver coins",
            "stakes": "Curfew at midnight",
            "position": "Apprentice clerk",
            "holdings": "Brass key\nHarbor map",
            "summary_note": "Low profile",
        },
    )
    project.refresh_from_db()
    assert project.story_ledger["date"] == "Autumn Day 3"
    assert project.story_ledger["holdings"] == ["Brass key", "Harbor map"]

    # Regenerating a pinned summary via UI is blocked
    c.post(
        reverse("taletomo:project_memory", args=[project.id]),
        {"action": "regenerate_summary", "summary_id": str(arc.id)},
    )
    arc.refresh_from_db()
    assert arc.summary == "Author-pinned canonical summary."

    # Another user gets 404
    c_other = Client()
    c_other.force_login(other)
    assert c_other.get(reverse("taletomo:project_memory", args=[project.id])).status_code == 404


@pytest.mark.django_db
def test_agent_log_search_pagination_export_and_sse():
    import json
    from taletomo.planning.models import AgentLog

    owner = get_user_model().objects.create_user(username="log_owner", password="pw")
    other = get_user_model().objects.create_user(username="log_other", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=owner, title="Log Archive Test", premise="Test", target_chapters=5
    )

    from datetime import timedelta
    from django.utils import timezone
    base_time = timezone.now()
    for i in range(1, 7):
        entry = AgentLog.objects.create(
            project=project,
            chapter_number=1 if i <= 3 else 2,
            role="writer" if i % 2 else "editor",
            message=f"Entry {i} {'beacon-word' if i in (2, 5) else 'normal'}",
            detail=f"Detail {i}",
        )
        AgentLog.objects.filter(id=entry.id).update(created_at=base_time + timedelta(seconds=i))

    c = Client()
    c.force_login(owner)

    # Pagination
    r1 = c.get(reverse("taletomo:project_autorun_status", args=[project.id]), {"limit": 2, "offset": 0})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["total_matching"] == 6
    assert d1["has_more"] is True
    assert d1["next_offset"] == 2
    assert len(d1["log"]) == 2
    assert "Entry 6" in d1["log"][-1]["message"]

    r2 = c.get(reverse("taletomo:project_autorun_status", args=[project.id]), {"limit": 4, "offset": 2})
    d2 = r2.json()
    assert d2["has_more"] is False
    assert len(d2["log"]) == 4

    # Keyword search
    rq = c.get(reverse("taletomo:project_autorun_status", args=[project.id]), {"q": "beacon-word"})
    dq = rq.json()
    assert dq["total_matching"] == 2
    assert all("beacon-word" in e["message"] for e in dq["log"])

    # Export Markdown & JSON
    rmd = c.get(reverse("taletomo:project_autorun_logs_export", args=[project.id]), {"format": "md", "q": "beacon-word"})
    assert rmd.status_code == 200
    assert "attachment;" in rmd["Content-Disposition"]
    assert "beacon-word" in rmd.content.decode()
    assert "Entry 1" not in rmd.content.decode()

    rjs = c.get(reverse("taletomo:project_autorun_logs_export", args=[project.id]), {"format": "json"})
    assert rjs.status_code == 200
    jdata = json.loads(rjs.content.decode())
    assert jdata["count"] == 6

    # Bounded SSE stream emits update event immediately when not running
    rsse = c.get(reverse("taletomo:project_autorun_stream", args=[project.id]), {"q": "beacon-word"})
    assert rsse.status_code == 200
    assert rsse["Content-Type"].startswith("text/event-stream")
    body = b"".join(rsse.streaming_content).decode()
    assert "event: update" in body
    assert "beacon-word" in body

    # Cross-tenant isolation
    c_other = Client()
    c_other.force_login(other)
    assert c_other.get(reverse("taletomo:project_autorun_logs_export", args=[project.id])).status_code == 404
    assert c_other.get(reverse("taletomo:project_autorun_stream", args=[project.id])).status_code == 404


@pytest.mark.django_db
def test_revision_ripple_scan_and_draft_rollback():
    from taletomo.canon.models import Character, CharacterRole
    from taletomo.generation.models import DraftArtifact, DraftStatus
    from taletomo.generation.studio_agents import AutonomousNovelRunner
    from taletomo.planning.models import AgentLog, Chapter

    owner = get_user_model().objects.create_user(username="rip_owner", password="pw")
    other = get_user_model().objects.create_user(username="rip_other", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=owner, title="Ripple Test", premise="Test", target_chapters=4
    )
    Character.objects.create(project=project, name="Captain Vane", role=CharacterRole.ALLY)
    Character.objects.create(project=project, name="Scholar Mira", role=CharacterRole.NEUTRAL)

    ch1 = Chapter.objects.get(project=project, chapter_number=1)
    ch2 = Chapter.objects.get(project=project, chapter_number=2)
    ch3 = Chapter.objects.get(project=project, chapter_number=3)

    d1_v1 = DraftArtifact.objects.create(
        chapter=ch1, version_number=1, prose_content="Captain Vane spoke with Scholar Mira.", word_count=6, status=DraftStatus.ACCEPTED
    )
    d1_v2 = DraftArtifact.objects.create(
        chapter=ch1, version_number=2, prose_content="Scholar Mira waited alone in the rain.", word_count=7, status=DraftStatus.UNDER_REVIEW
    )
    ch1.active_draft_id = d1_v2.id
    ch1.current_word_count = d1_v2.word_count
    ch1.save(update_fields=["active_draft_id", "current_word_count"])

    d2 = DraftArtifact.objects.create(
        chapter=ch2, version_number=1, prose_content="Later, Captain Vane returned to the docks.", word_count=7, status=DraftStatus.ACCEPTED
    )
    ch2.active_draft_id = d2.id
    ch2.save(update_fields=["active_draft_id"])

    d3 = DraftArtifact.objects.create(
        chapter=ch3, version_number=1, prose_content="Scholar Mira read a quiet letter.", word_count=6, status=DraftStatus.ACCEPTED
    )
    ch3.active_draft_id = d3.id
    ch3.save(update_fields=["active_draft_id"])

    # Only Captain Vane changed mention count (1 -> 0); Scholar Mira stayed 1 -> 1
    ripple = AutonomousNovelRunner.scan_revision_ripple(
        project, 1, old_prose=d1_v1.prose_content, new_prose=d1_v2.prose_content
    )
    assert len(ripple) == 1
    assert ripple[0]["chapter_number"] == 2
    assert "Captain Vane" in ripple[0]["matched_entities"]

    # Studio page exposes recent_versioned_chapters with Diff & Rollback
    c = Client()
    c.force_login(owner)
    studio_page = c.get(reverse("taletomo:project_studio", args=[project.id]))
    assert studio_page.status_code == 200
    html = studio_page.content.decode()
    assert "Recent Versioned Chapters" in html
    assert str(d1_v1.id) in html

    # Roll back ch1 to v1 non-destructively
    resp = c.post(
        reverse("taletomo:project_autorun_restore_draft", args=[project.id]),
        {"chapter_number": 1, "draft_id": str(d1_v1.id)},
    )
    assert resp.status_code == 302
    ch1.refresh_from_db()
    assert ch1.active_draft_id == d1_v1.id
    assert DraftArtifact.objects.filter(chapter=ch1).count() == 2
    assert AgentLog.objects.filter(project=project, role="author", message__icontains="Rolled back Chapter 1 to v1").exists()

    # Cross-tenant rollback blocked
    c_other = Client()
    c_other.force_login(other)
    assert c_other.post(
        reverse("taletomo:project_autorun_restore_draft", args=[project.id]),
        {"chapter_number": 1, "draft_id": str(d1_v2.id)},
    ).status_code == 404


@pytest.mark.django_db
def test_quality_rubric_injected_into_reader_and_manager_qa():
    from taletomo.generation.studio_agents import ManagerAgent, ReaderCriticAgent
    from taletomo.planning.models import Chapter
    from taletomo.providers.adapters import ProviderResponse

    user = get_user_model().objects.create_user(username="rubric_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Rubric Test", premise="Test", target_chapters=2
    )
    ch1 = Chapter.objects.get(project=project, chapter_number=1)

    c = Client()
    c.force_login(user)
    c.post(
        reverse("taletomo:project_autorun_settings", args=[project.id]),
        {
            "target_chapter": 5,
            "quality_threshold": 8,
            "max_revisions": 2,
            "pause_every": 0,
            "steering_note": "Keep tension high.",
            "rubric_hook": 40,
            "rubric_pacing": 30,
            "rubric_payoff": 20,
            "rubric_voice": 10,
            "rubric_golden_excerpt": "Rain hammered the slate while the ledger stayed shut.",
            "rubric_avoid_note": "Penalize exposition dumps.",
        },
    )
    project.refresh_from_db()
    assert project.quality_rubric["weights"]["hook"] == 40

    seen = []

    class _CapAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "C", "get_model_for_task": lambda *a: "m"})()

        def generate_text(self, prompt="", **kwargs):
            seen.append(prompt)
            if "MANAGER_FINAL_QA" in prompt:
                return ProviderResponse(content='{"approve": true, "target_score": 8, "rationale": "Sharp.", "upgrade_directive": ""}', model="m")
            return ProviderResponse(content='{"score": 8, "hook_strength": 8, "pacing": 8, "emotional_payoff": 8, "strengths": [], "weaknesses": [], "revision_instructions": "", "next_chapter_note": ""}', model="m")

    ad = _CapAdapter()
    crit = ReaderCriticAgent.review(ch1, "Prose.", adapter=ad)
    ManagerAgent.final_qa(project, ch1, "Prose.", crit, threshold=8, blockers_count=0, warnings_count=0, adapter=ad)
    assert len(seen) == 2
    for p in seen:
        assert "hook=40%" in p
        assert "Rain hammered the slate" in p
        assert "Penalize exposition dumps." in p


@pytest.mark.django_db
def test_celery_autorun_dispatch_and_task_guard(monkeypatch):
    from taletomo.generation import tasks as gen_tasks
    from taletomo.generation.studio_agents import AutonomousNovelRunner
    from taletomo.planning.models import Project

    user = get_user_model().objects.create_user(username="cel_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Celery Dispatch Test", premise="Test", target_chapters=2
    )
    queued = []
    monkeypatch.setattr(gen_tasks.run_autorun_batch_task, "delay", lambda pid, uid: queued.append((pid, uid)))

    started, mode = AutonomousNovelRunner.dispatch_autorun(project, user, prefer_celery=True)
    assert started is True
    assert mode == "celery"
    assert queued == [(str(project.id), user.pk)]
    project.refresh_from_db()
    assert project.auto_run_status == Project.AutoRunStatus.RUNNING

    # Task skips execution if project is paused/stopped
    ran = []
    monkeypatch.setattr(AutonomousNovelRunner, "run_batch", classmethod(lambda cls, project_id, user_id: ran.append(project_id)))
    project.auto_run_status = Project.AutoRunStatus.PAUSED
    project.save(update_fields=["auto_run_status"])
    gen_tasks.run_autorun_batch_task.run(str(project.id), user.pk)
    assert ran == []

    # Task invokes run_batch when RUNNING
    project.auto_run_status = Project.AutoRunStatus.RUNNING
    project.auto_run_stop_requested = False
    project.save(update_fields=["auto_run_status", "auto_run_stop_requested"])
    gen_tasks.run_autorun_batch_task.run(str(project.id), user.pk)
    assert ran == [str(project.id)]


@pytest.mark.django_db
def test_health_dashboard_and_export_presets():
    from taletomo.exporting.services import ExportService
    from taletomo.generation.models import DraftArtifact, DraftStatus
    from taletomo.planning.models import AgentLog, Chapter

    owner = get_user_model().objects.create_user(username="hlth_owner", password="pw")
    other = get_user_model().objects.create_user(username="hlth_other", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=owner, title="Health & Export Test", premise="Test", target_chapters=3
    )
    project.auto_run_quality_threshold = 8
    project.target_words_per_chapter = 100
    project.save(update_fields=["auto_run_quality_threshold", "target_words_per_chapter"])

    ch1 = Chapter.objects.get(project=project, chapter_number=1)
    ch1.title = "Chapter 1"  # generic title flag
    ch1.status = Chapter.Status.APPROVED
    d1 = DraftArtifact.objects.create(
        chapter=ch1,
        version_number=1,
        prose_content="Clean opening scene.\n\n[Author Note: thanks for reading]\n\nAuthor's Note: Follow next week!",
        word_count=15,  # outlier vs 100
        status=DraftStatus.ACCEPTED,
    )
    ch1.active_draft_id = d1.id
    ch1.current_word_count = 15
    ch1.save()

    ch2 = Chapter.objects.get(project=project, chapter_number=2)
    ch2.title = "The Broken Pier"
    ch2.status = Chapter.Status.REVIEW  # not approved
    d2 = DraftArtifact.objects.create(
        chapter=ch2, version_number=1, prose_content="Unapproved draft content.", word_count=100, status=DraftStatus.UNDER_REVIEW
    )
    ch2.active_draft_id = d2.id
    ch2.current_word_count = 100
    ch2.save()

    AgentLog.objects.create(project=project, role="reader", chapter_number=1, message="Score 6/10 (pacing 6).")

    # Health dashboard flags ch1 (generic title, outlier, low score)
    c = Client()
    c.force_login(owner)
    hr = c.get(reverse("taletomo:project_health", args=[project.id]), {"filter": "issues"})
    assert hr.status_code == 200
    html = hr.content.decode()
    assert "Generic title" in html
    assert "Score 6/10" in html

    # Export range + approved-only + strip_notes
    md = ExportService.export_markdown(project, chapter_from=1, chapter_to=2, only_approved=True, strip_notes=True)
    assert "Clean opening scene." in md
    assert "Author Note" not in md
    assert "Follow next week!" not in md
    assert "Unapproved draft content." not in md

    # Save & delete preset via UI
    c.post(
        reverse("taletomo:project_export_presets", args=[project.id]),
        {
            "action": "save",
            "name": "Arc 1 Clean EPUB",
            "format": "epub",
            "chapter_from": 1,
            "chapter_to": 1,
            "only_approved": "1",
            "strip_notes": "1",
        },
    )
    project.refresh_from_db()
    assert len(project.export_presets) == 1
    assert project.export_presets[0]["name"] == "Arc 1 Clean EPUB"
    exp_page = c.get(reverse("taletomo:project_export", args=[project.id]))
    assert exp_page.status_code == 200
    assert "Arc 1 Clean EPUB" in exp_page.content.decode()

    preset_id = project.export_presets[0]["id"]
    c.post(
        reverse("taletomo:project_export_presets", args=[project.id]),
        {"action": "delete", "preset_id": preset_id},
    )
    project.refresh_from_db()
    assert project.export_presets == []

    # Cross-tenant isolation
    c_other = Client()
    c_other.force_login(other)
    assert c_other.get(reverse("taletomo:project_health", args=[project.id])).status_code == 404
    assert c_other.post(reverse("taletomo:project_export_presets", args=[project.id]), {"action": "save", "name": "x"}).status_code == 404


def test_research_tools_wikipedia_ddg_and_safety():
    import httpx
    from taletomo.generation.research_tools import format_sources_for_log, run_reference_search

    def handler(request):
        if "wikipedia.org" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "query": {
                        "search": [
                            {
                                "title": "Maritime law",
                                "snippet": "<span class='searchmatch'>Maritime</span> law governs shipping contracts.",
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "Heading": "Admiralty court",
                "AbstractText": "Courts exercising jurisdiction over maritime disputes.",
                "AbstractURL": "https://example.org/admiralty",
                "RelatedTopics": [{"Text": "Unsafe link", "FirstURL": "http://insecure.example/x"}],
            },
        )

    sources = run_reference_search(["maritime law"], max_total=5, transport=httpx.MockTransport(handler))
    assert len(sources) == 2
    assert sources[0]["provider"] == "wikipedia"
    assert sources[0]["url"] == "https://en.wikipedia.org/wiki/Maritime_law"
    assert "<span" not in sources[0]["snippet"]
    assert sources[1]["provider"] == "duckduckgo"
    assert sources[1]["url"] == "https://example.org/admiralty"
    log_txt = format_sources_for_log(sources)
    assert "https://en.wikipedia.org/wiki/Maritime_law" in log_txt


@pytest.mark.django_db
def test_researcher_uses_local_canon_anti_leakage_and_web_sources():
    from taletomo.canon.models import CanonFact, Character, CharacterRole, TruthScope, WorldRule
    from taletomo.generation.studio_agents import ResearcherAgent
    from taletomo.planning.models import ArcSummary, Chapter
    from taletomo.providers.adapters import ProviderResponse

    user = get_user_model().objects.create_user(username="rsrch_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Grounded Research Test", premise="Test", target_chapters=5
    )
    ch2 = Chapter.objects.get(project=project, chapter_number=2)

    WorldRule.objects.create(
        project=project,
        category=WorldRule.Category.PHYSICAL,
        title="Iron Dampening",
        rule_statement="Cold iron nullifies charms within three paces.",
    )
    Character.objects.create(
        project=project, name="Sera", role=CharacterRole.PROTAGONIST, wounds_status="Sprained left wrist"
    )
    CanonFact.objects.create(
        project=project,
        subject="Sera",
        predicate="knows",
        value="the harbor password",
        provenance="Chapter 1",
        truth_scope=TruthScope.WORLD_TRUTH,
    )
    CanonFact.objects.create(
        project=project,
        subject="Sera",
        predicate="betrays",
        value="the guild in chapter 4",
        provenance="Chapter 4",
        truth_scope=TruthScope.WORLD_TRUTH,
    )
    ArcSummary.objects.create(
        project=project, start_chapter=1, end_chapter=1, summary="Opening arrival at the docks.", is_locked=True
    )

    prompts = []

    class _MockAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "M", "get_model_for_task": lambda *a: "m"})()

        def generate_text(self, prompt="", **kwargs):
            prompts.append(prompt)
            if "Generate 2 short factual web/Wikipedia search queries" in prompt:
                return ProviderResponse(content="harbor customs inspection\n19th century docks", model="m")
            return ProviderResponse(
                content='{"focus": "docks", "key_facts": ["Cold iron blocks charms [1]"], "terminology": ["manifest"], "avoid_anachronisms": ["plastic crates"], "citations": ["[1] Harbor Customs"]}',
                model="m",
            )

    def fake_search(queries):
        assert queries == ["harbor customs inspection", "19th century docks"]
        return [
            {
                "title": "Harbor Customs",
                "url": "https://en.wikipedia.org/wiki/Customs",
                "snippet": "Customs inspect cargo manifests before unloading.",
                "provider": "wikipedia",
            }
        ]

    brief = ResearcherAgent.research(
        project=project,
        chapter=ch2,
        focus="harbor customs inspection",
        adapter=_MockAdapter(),
        web_search=True,
        search_fn=fake_search,
    )
    assert len(prompts) == 2
    final_prompt = prompts[1]
    assert "Iron Dampening" in final_prompt
    assert "Sprained left wrist" in final_prompt
    assert "the harbor password" in final_prompt
    assert "betrays" not in final_prompt  # future chapter fact excluded!
    assert "Opening arrival at the docks." in final_prompt
    assert "https://en.wikipedia.org/wiki/Customs" in final_prompt
    assert len(brief["sources"]) == 1
    assert brief["search_queries"] == ["harbor customs inspection", "19th century docks"]


@pytest.mark.django_db
def test_novel_settings_edit_and_bulk_apply_words():
    from taletomo.planning.models import Chapter, ChapterPlan

    owner = get_user_model().objects.create_user(username="set_owner", password="pw")
    other = get_user_model().objects.create_user(username="set_other", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=owner, title="Old Title", premise="Old premise.", target_chapters=4
    )
    ch1 = Chapter.objects.get(project=project, chapter_number=1)
    ch1.status = Chapter.Status.LOCKED
    ch1.save(update_fields=["status"])
    p1, _ = ChapterPlan.objects.get_or_create(chapter=ch1, defaults={"target_words": 800})
    p1.target_words = 800
    p1.save()

    ch2 = Chapter.objects.get(project=project, chapter_number=2)
    ch2.status = Chapter.Status.PLANNED
    ch2.save(update_fields=["status"])
    p2, _ = ChapterPlan.objects.get_or_create(chapter=ch2, defaults={"target_words": 800})
    p2.target_words = 800
    p2.save()

    c = Client()
    c.force_login(owner)
    assert c.get(reverse("taletomo:project_settings", args=[project.id])).status_code == 200
    resp = c.post(
        reverse("taletomo:project_settings", args=[project.id]),
        {
            "title": "New Title",
            "premise": "New premise.",
            "target_chapters": 120,
            "target_words_per_chapter": 1500,
            "tolerance_percent": 20,
            "genre": "Sci-Fi",
            "tone": "Tense",
            "pov": "First Person",
            "tense": "Present Tense",
            "apply_to_uncommitted": "1",
        },
    )
    assert resp.status_code == 302
    project.refresh_from_db()
    p1.refresh_from_db()
    p2.refresh_from_db()
    assert project.title == "New Title"
    assert project.target_words_per_chapter == 1500
    assert project.tolerance_percent == 20
    assert p1.target_words == 800  # locked chapter untouched
    assert p2.target_words == 1500  # uncommitted updated
    assert p2.tolerance_percent == 20

    # Cross-tenant blocked
    c_other = Client()
    c_other.force_login(other)
    assert c_other.get(reverse("taletomo:project_settings", args=[project.id])).status_code == 404


@pytest.mark.django_db
def test_canon_edit_delete_and_chapter_plan_scenes():
    from taletomo.canon.models import Faction, Location, PlotThread, TimelineEvent, WorldRule
    from taletomo.planning.models import Chapter, ScenePlan

    user = get_user_model().objects.create_user(username="crud_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="CRUD Test", premise="Test", target_chapters=3
    )
    c = Client()
    c.force_login(user)

    # Location edit & delete
    loc = Location.objects.create(project=project, name="Old Port", description="Old")
    c.post(reverse("taletomo:project_locations", args=[project.id]), {"action": "edit", "item_id": str(loc.id), "name": "New Port", "description": "Updated", "region": "North"})
    loc.refresh_from_db()
    assert loc.name == "New Port"
    c.post(reverse("taletomo:project_locations", args=[project.id]), {"action": "delete", "item_id": str(loc.id)})
    assert not Location.objects.filter(id=loc.id).exists()

    # Faction, Rule, Thread, Timeline edit
    fac = Faction.objects.create(project=project, name="Red Guild")
    c.post(reverse("taletomo:project_factions", args=[project.id]), {"action": "edit", "item_id": str(fac.id), "name": "Crimson Guild", "goals": "Win"})
    fac.refresh_from_db()
    assert fac.name == "Crimson Guild"

    rule = WorldRule.objects.create(project=project, title="Law 1", rule_statement="Old law")
    c.post(reverse("taletomo:project_rules", args=[project.id]), {"action": "edit", "item_id": str(rule.id), "title": "Law 1 Revised", "category": "tech", "rule_statement": "New law"})
    rule.refresh_from_db()
    assert rule.title == "Law 1 Revised"

    th = PlotThread.objects.create(project=project, title="Old Mystery", setup_chapter=1)
    c.post(reverse("taletomo:project_threads", args=[project.id]), {"action": "edit", "item_id": str(th.id), "title": "Solved Mystery", "status": "resolved", "setup_chapter": 1, "last_mentioned_chapter": 3, "payoff_chapter": 3, "dormancy_threshold": 8})
    th.refresh_from_db()
    assert th.title == "Solved Mystery"
    assert th.status == "resolved"

    ev = TimelineEvent.objects.create(project=project, title="Day 1", story_time_valid_from="Spring 1", real_order=1)
    page_tl = c.get(reverse("taletomo:project_timeline", args=[project.id]))
    assert "Spring 1" in page_tl.content.decode()
    c.post(reverse("taletomo:project_timeline", args=[project.id]), {"action": "edit", "item_id": str(ev.id), "title": "Day 1 Rev", "story_time": "Spring 2", "real_order": 2})
    ev.refresh_from_db()
    assert ev.story_time_valid_from == "Spring 2"

    # Chapter plan title, POV, tolerance & scene CRUD
    ch1 = Chapter.objects.get(project=project, chapter_number=1)
    c.post(
        reverse("taletomo:chapter_plan", args=[project.id, ch1.id]),
        {
            "action": "save_contract",
            "chapter_title": "Into the Fog",
            "pov_character_name": "Elena",
            "objectives": "Enter the harbor",
            "required_beats": "Spot the beacon",
            "target_words": 1800,
            "tolerance_percent": 20,
        },
    )
    ch1.refresh_from_db()
    assert ch1.title == "Into the Fog"
    assert ch1.pov_character_name == "Elena"
    assert ch1.plan.target_words == 1800
    assert ch1.plan.tolerance_percent == 20

    c.post(reverse("taletomo:chapter_plan", args=[project.id, ch1.id]), {"action": "add_scene", "objective": "Dock arrival", "conflict": "Guard checkpoint", "estimated_words": 600})
    scene = ScenePlan.objects.get(chapter_plan=ch1.plan, objective="Dock arrival")
    c.post(reverse("taletomo:chapter_plan", args=[project.id, ch1.id]), {"action": "edit_scene", "scene_id": str(scene.id), "objective": "Dock infiltration", "conflict": "Searchlight", "estimated_words": 700})
    scene.refresh_from_db()
    assert scene.objective == "Dock infiltration"
    c.post(reverse("taletomo:chapter_plan", args=[project.id, ch1.id]), {"action": "delete_scene", "scene_id": str(scene.id)})
    assert not ScenePlan.objects.filter(id=scene.id).exists()


@pytest.mark.django_db
def test_readability_metrics_and_multi_persona_reader_panel():
    from taletomo.generation.agent_helpers import compute_readability_metrics
    from taletomo.generation.studio_agents import ReaderCriticAgent
    from taletomo.planning.models import Chapter
    from taletomo.providers.adapters import ProviderResponse

    easy_prose = (
        "She opened the door. The hallway was quiet.\n\n"
        "\"You're late,\" he said.\n\n"
        "\"Traffic was brutal.\" She tossed the keys onto the counter and exhaled."
    )
    dense_prose = " ".join(["convoluted"] * 160) + "."
    easy_m = compute_readability_metrics(easy_prose)
    dense_m = compute_readability_metrics(dense_prose)
    assert easy_m["ease_score"] > dense_m["ease_score"]
    assert dense_m["long_paragraph_count"] >= 1

    user = get_user_model().objects.create_user(username="panel_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Panel Test", premise="Test", target_chapters=2
    )
    ch1 = Chapter.objects.get(project=project, chapter_number=1)

    c = Client()
    c.force_login(user)
    c.post(
        reverse("taletomo:project_autorun_settings", args=[project.id]),
        {
            "target_chapter": 5,
            "quality_threshold": 8,
            "max_revisions": 2,
            "pause_every": 0,
            "steering_note": "Keep snappy.",
            "persona_1_enabled": "1",
            "persona_1_name": "Leo",
            "persona_1_age": "17",
            "persona_1_gender": "Male",
            "persona_1_background": "High school student",
            "persona_1_personality": "Loves fast banter and hooks.",
            "persona_2_enabled": "1",
            "persona_2_name": "Nadia",
            "persona_2_age": "29",
            "persona_2_gender": "Female",
            "persona_2_background": "Commuter",
            "persona_2_personality": "Drops walls of text.",
            "persona_3_enabled": "1",
            "persona_3_name": "Ken",
            "persona_3_age": "45",
            "persona_3_gender": "Male",
            "persona_3_background": "Editor",
            "persona_3_personality": "Strict on clarity.",
        },
    )
    project.refresh_from_db()
    assert len(project.reader_personas) == 3

    seen = []
    responses = [
        '{"score": 9, "hook_strength": 9, "pacing": 9, "emotional_payoff": 8, "readability": 9, "reaction": "Hooked fast!", "strengths": ["Fast banter"], "weaknesses": [], "revision_instructions": "", "next_chapter_note": "Keep tempo up."}',
        '{"score": 7, "hook_strength": 7, "pacing": 7, "emotional_payoff": 7, "readability": 8, "reaction": "Smooth on mobile.", "strengths": ["Easy to read"], "weaknesses": ["Trim middle"], "revision_instructions": "Tighten middle.", "next_chapter_note": ""}',
        '{"score": 8, "hook_strength": 8, "pacing": 8, "emotional_payoff": 8, "readability": 7, "reaction": "Solid clarity.", "strengths": ["Clear beats"], "weaknesses": ["Trim middle"], "revision_instructions": "Polish transitions.", "next_chapter_note": ""}',
    ]

    class _PanelAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "P", "get_model_for_task": lambda *a: "m"})()

        def generate_text(self, prompt="", **kwargs):
            seen.append(prompt)
            return ProviderResponse(content=responses[len(seen) - 1], model="m")

    result = ReaderCriticAgent.review(ch1, easy_prose, adapter=_PanelAdapter())
    assert len(seen) == 3
    assert "Male, 17 years old, High school student" in seen[0]
    assert "Readability Telemetry" in seen[0]
    assert result["score"] == 8  # mean(9, 7, 8)
    assert result["readability"] == 8  # mean(9, 8, 7)
    assert len(result["persona_reviews"]) == 3
    assert result["weaknesses"] == ["Trim middle"]  # deduplicated


@pytest.mark.django_db
def test_manager_handle_author_command_routes_actions():
    from taletomo.generation.models import DraftArtifact, DraftStatus
    from taletomo.generation.studio_agents import ManagerAgent
    from taletomo.planning.models import AgentLog, Chapter, ChapterPlan, Project
    from taletomo.providers.adapters import ProviderResponse

    user = get_user_model().objects.create_user(username="mgr_cmd_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="Cmd Test", premise="Test", target_chapters=4
    )
    ch1 = Chapter.objects.get(project=project, chapter_number=1)
    d1 = DraftArtifact.objects.create(
        chapter=ch1, version_number=1, prose_content="Opening scene text here." * 10, word_count=40, status=DraftStatus.ACCEPTED
    )
    ch1.active_draft_id = d1.id
    ch1.save(update_fields=["active_draft_id"])
    p1, _ = ChapterPlan.objects.get_or_create(chapter=ch1, defaults={"target_words": 800})
    p1.target_words = 800
    p1.save()

    class _CmdAdapter:
        def __init__(self, payload):
            self.payload = payload
            self.config = type("Cfg", (), {"name": "C", "get_model_for_task": lambda *a: "m"})()

        def generate_text(self, **kwargs):
            return ProviderResponse(content=self.payload, model="m")

    # 1. update_settings with apply_to_all_plans=True
    r1 = ManagerAgent.handle_author_command(
        project,
        "Change words per chapter to 1500 and update all chapter plans",
        user,
        adapter=_CmdAdapter('{"intent": "update_settings", "reply": "Set 1500 words/ch and updated plans.", "target_words_per_chapter": 1500, "apply_to_all_plans": true}'),
        run_async=False,
    )
    assert r1["action_taken"] == "settings_updated"
    project.refresh_from_db()
    p1.refresh_from_db()
    assert project.target_words_per_chapter == 1500
    assert p1.target_words == 1500

    # 2. update_chapter
    r2 = ManagerAgent.handle_author_command(
        project,
        "Rename chapter 1 to Red Ledger",
        user,
        adapter=_CmdAdapter('{"intent": "update_chapter", "reply": "Renamed Ch 1.", "chapter_number": 1, "new_title": "Red Ledger"}'),
        run_async=False,
    )
    assert r2["action_taken"] == "chapter_updated"
    ch1.refresh_from_db()
    assert ch1.title == "Red Ledger"

    # 3. control pause
    project.auto_run_status = Project.AutoRunStatus.RUNNING
    project.save(update_fields=["auto_run_status"])
    r3 = ManagerAgent.handle_author_command(
        project,
        "Pause auto-run",
        user,
        adapter=_CmdAdapter('{"intent": "control", "reply": "Pausing.", "control_action": "pause"}'),
        run_async=False,
    )
    assert r3["action_taken"] == "paused"
    project.refresh_from_db()
    assert project.auto_run_stop_requested is True

    # 4. steer fallback
    r4 = ManagerAgent.handle_author_command(
        project,
        "Raise tension in boardroom scenes",
        user,
        adapter=_CmdAdapter('{"intent": "steer", "reply": "Added steering note.", "steering_text": "Raise tension in boardroom scenes"}'),
        run_async=False,
    )
    assert r4["action_taken"] == "steer"
    project.refresh_from_db()
    assert "Raise tension in boardroom scenes" in project.auto_run_steering_note

    # 5. conversational chat intent remembers history and does NOT mutate steering_note
    prev_steering = project.auto_run_steering_note
    seen_prompts = []

    class _ChatAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "C", "get_model_for_task": lambda *a: "m"})()

        def generate_text(self, prompt="", **kwargs):
            seen_prompts.append(prompt)
            return ProviderResponse(
                content='{"intent": "chat", "reply": "The pacing feels brisk so far — want me to slow down the next scene?"}',
                model="m",
            )

    r5 = ManagerAgent.handle_author_command(
        project,
        "Hey, how is the pacing feeling right now?",
        user,
        adapter=_ChatAdapter(),
        run_async=False,
    )
    assert r5["action_taken"] == "chat"
    assert "Recent conversation:" in seen_prompts[0]
    project.refresh_from_db()
    assert project.auto_run_steering_note == prev_steering
    latest_mgr = AgentLog.objects.filter(project=project, role="manager").order_by("-created_at", "-id").first()
    assert latest_mgr.detail == ""
    assert latest_mgr.chapter_number is None
    assert AgentLog.objects.filter(project=project, role="manager").count() >= 5

    # 6. Truthfulness guard: already_running overrides optimistic LLM reply
    from unittest.mock import patch
    with patch.object(AutonomousNovelRunner, "start_batch_revise", return_value=False), \
         patch.object(AutonomousNovelRunner, "_is_thread_alive", return_value=True):
        project.auto_run_last_feedback = {"active_task": "batch revise Ch 1–16 (~1500w)"}
        project.save(update_fields=["auto_run_last_feedback"])
        r6 = ManagerAgent.handle_author_command(
            project,
            "just start it",
            user,
            adapter=_CmdAdapter('{"intent": "batch_revise", "reply": "On it — kicking off now!", "chapter_from": 1, "chapter_to": 16, "steering_text": "Lighter punchier Chinese light novel style"}'),
            run_async=True,
        )
    assert r6["action_taken"] == "already_running"
    assert "kicking off" not in r6["reply"].lower()
    assert "already running" in r6["reply"].lower()
    assert "batch revise Ch 1–16" in r6["reply"]
    project.refresh_from_db()
    assert "Lighter punchier Chinese light novel style" in project.auto_run_steering_note


@pytest.mark.django_db
def test_qa_approval_gate_blocks_commit_and_stuck_escalates_to_manager():
    from taletomo.generation.models import DraftArtifact, DraftStatus
    from taletomo.generation.studio_agents import AutonomousNovelRunner
    from taletomo.planning.models import AgentLog, Chapter, Project
    from taletomo.providers.adapters import ProviderResponse

    user = get_user_model().objects.create_user(username="qa_gate_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user, title="QA Gate Test", premise="Test", target_chapters=2
    )
    project.auto_run_status = Project.AutoRunStatus.RUNNING
    project.auto_run_stop_requested = False
    project.auto_run_quality_threshold = 8
    project.auto_run_max_revisions = 4
    project.save()

    ch1 = Chapter.objects.get(project=project, chapter_number=1)
    ch1.title = "Opening Scene"
    ch1.status = Chapter.Status.REVIEW
    d1 = DraftArtifact.objects.create(
        chapter=ch1,
        version_number=1,
        prose_content=" ".join(["Quiet tension filled the room."] * 25),
        word_count=125,
        status=DraftStatus.UNDER_REVIEW,
    )
    ch1.active_draft_id = d1.id
    ch1.current_word_count = 125
    ch1.save()

    calls = {"unstick": 0, "rev": 0}

    class _StuckAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "S", "provider_type": "fake", "get_model_for_task": lambda *a: "m"})()

        def generate_text(self, prompt="", **kwargs):
            if "MANAGER_ORCHESTRATE_CHAPTER" in prompt:
                return ProviderResponse(
                    content='{"rationale": "Edit & review.", "steps": ["editor", "reader"]}',
                    model="m",
                )
            if "READER_CRITIC_REVIEW" in prompt:
                return ProviderResponse(
                    content='{"score": 5, "hook_strength": 5, "pacing": 5, "emotional_payoff": 5, "readability": 6, "strengths": [], "weaknesses": ["Flat ending"], "revision_instructions": "Fix ending.", "next_chapter_note": ""}',
                    model="m",
                )
            if "MANAGER_UNSTICK_CHAPTER" in prompt:
                calls["unstick"] += 1
                return ProviderResponse(
                    content='{"approve": false, "target_score": 8, "rationale": "Score stuck at 5/10.", "upgrade_directive": "Rewrite the ending with a sharp reversal."}',
                    model="m",
                )
            if "EDITOR_REVISE_CHAPTER" in prompt:
                calls["rev"] += 1
                return ProviderResponse(
                    content=" ".join([f"Revised tension v{calls['rev']} filled the room."] * 25),
                    model="m",
                )
            return ProviderResponse(content='{"findings": []}', model="m")

    res = AutonomousNovelRunner.run_chapter_cycle(project, ch1, user, adapter=_StuckAdapter())
    ch1.refresh_from_db()

    # 1. Manager watchdog WAS escalated to!
    assert calls["unstick"] >= 1
    assert AgentLog.objects.filter(project=project, role="system", message__icontains="Escalating stuck Ch 1 to Manager").exists()
    assert AgentLog.objects.filter(project=project, role="manager", message__icontains="Intervention on stuck Ch 1").exists()

    # 2. Chapter MUST NOT be committed/locked without Manager Final QA approval!
    assert res["qa_approved"] is False
    assert res["held"] is True
    assert ch1.status == Chapter.Status.REVIEW
    assert AgentLog.objects.filter(project=project, role="manager", message__icontains="cannot commit/lock without Manager Final QA approval").exists()


@pytest.mark.django_db
def test_short_novel_target_and_architect_pacing_premise():
    from taletomo.generation.models import DraftArtifact, DraftStatus
    from taletomo.generation.studio_agents import ArchitectPlannerAgent
    from taletomo.planning.models import Chapter
    from taletomo.providers.adapters import ProviderResponse

    user = get_user_model().objects.create_user(username="pace_u", password="pw")
    project = PlanningService.create_project_with_scaffold(
        owner=user,
        title="Twenty-Chapter Story",
        premise="Two rivals reconcile and build a partnership by the final chapter.",
        target_chapters=20,
    )
    assert project.target_chapters == 20
    assert project.auto_run_target_chapter == 20

    # Simulate an uncommitted prior chapter with blank current_summary
    ch18 = Chapter.objects.create(project=project, chapter_number=18, title="The Truce", status=Chapter.Status.REVIEW)
    d18 = DraftArtifact.objects.create(
        chapter=ch18, version_number=1, prose_content="They finally admitted they needed each other to win the finals.", word_count=12, status=DraftStatus.UNDER_REVIEW
    )
    ch18.active_draft_id = d18.id
    ch18.save(update_fields=["active_draft_id"])
    ch19 = Chapter.objects.create(project=project, chapter_number=19, title="Chapter 19", status=Chapter.Status.UNPLANNED)

    seen_prompts = []

    class _PaceAdapter:
        def __init__(self):
            self.config = type("Cfg", (), {"name": "P", "get_model_for_task": lambda *a: "m"})()

        def generate_text(self, prompt="", **kwargs):
            seen_prompts.append(prompt)
            return ProviderResponse(
                content='{"title": "Final Turn", "objectives": ["Pay off partnership"], "required_beats": ["Decisive resolution"], "prohibited_outcomes": [], "scenes": [{"scene_order": 1, "objective": "Climax", "conflict": "Stakes", "estimated_words": 800}]}',
                model="m",
            )

    ArchitectPlannerAgent.plan_chapter(ch19, adapter=_PaceAdapter())
    assert len(seen_prompts) == 1
    p = seen_prompts[0]
    assert "Chapter Number: 19 of 20 (95%" in p
    assert "Act 4 — Finale & Resolution" in p
    assert "Two rivals reconcile and build a partnership" in p
    assert "They finally admitted they needed each other" in p
