import pytest
from django.urls import reverse
from taletomo.canon.models import Item, PlotThread, PlotThreadBreadcrumb
from taletomo.canon.services import CanonService
from taletomo.consistency.checker import ContinuityChecker
from taletomo.consistency.models import FindingCategory, FindingSeverity
from taletomo.planning.models import Chapter, ChapterPlan, Project
from taletomo.planning.services import PlanningService


@pytest.mark.django_db
def test_plot_thread_dormancy_calculation(db, django_user_model):
    user = django_user_model.objects.create_user(username="testdormancy", password="password")
    project = Project.objects.create(owner=user, title="Dormancy Novel")
    thread = PlotThread.objects.create(
        project=project,
        title="Identity of the Shadow Monarch",
        setup_chapter=1,
        last_mentioned_chapter=2,
        dormancy_threshold=5,
    )

    # At chapter 5: gap is 5 - 2 = 3 < 5 -> not dormant
    assert thread.is_dormant(current_chapter_number=5) is False
    assert thread.chapters_since_mention(5) == 3

    # At chapter 7: gap is 7 - 2 = 5 >= 5 -> dormant!
    assert thread.is_dormant(current_chapter_number=7) is True
    assert thread.chapters_since_mention(7) == 5


@pytest.mark.django_db
def test_continuity_checker_detects_dormant_thread(db, django_user_model):
    user = django_user_model.objects.create_user(username="testcontdorm", password="password")
    project = Project.objects.create(owner=user, title="Checker Dormancy")
    chapter = Chapter.objects.create(project=project, chapter_number=15, title="The Deep Mountains")
    thread = PlotThread.objects.create(
        project=project,
        title="The Stolen Dragon Egg",
        setup_chapter=1,
        last_mentioned_chapter=3,
        dormancy_threshold=8,
    )

    findings = ContinuityChecker.run_deterministic_checks(chapter, "The wind wailed across the empty pass.")
    dormant_findings = [f for f in findings if f.category == FindingCategory.PLOT and "Dormant narrative thread" in f.claim]
    assert len(dormant_findings) == 1
    assert "The Stolen Dragon Egg" in dormant_findings[0].claim
    assert dormant_findings[0].severity == FindingSeverity.WARNING


@pytest.mark.django_db
def test_replan_frontier_injects_dormant_thread_reminders(db, django_user_model):
    user = django_user_model.objects.create_user(username="testreplandorm", password="password")
    project = PlanningService.create_project_with_scaffold(
        owner=user,
        title="Replan Horizon Story",
        premise="A hero seeks redemption.",
        target_chapters=30,
        target_words_per_chapter=2000,
    )
    # Thread setup in Ch 1, last mentioned Ch 1, threshold 5
    thread = PlotThread.objects.create(
        project=project,
        title="The Cursed Amulet",
        setup_chapter=1,
        last_mentioned_chapter=1,
        dormancy_threshold=5,
    )

    # Replan starting from chapter 8 (dormant relative to ch 8!)
    result = PlanningService.replan_frontier(project, from_chapter=8, horizon_size=3)
    assert len(result["replanned_chapters"]) == 3

    ch8 = Chapter.objects.get(project=project, chapter_number=8)
    plan8 = ChapterPlan.objects.get(chapter=ch8)
    assert any("The Cursed Amulet" in beat for beat in plan8.required_beats)


@pytest.mark.django_db
def test_chekhov_gun_item_link_and_breadcrumbs(db, django_user_model, client):
    user = django_user_model.objects.create_user(username="testchekhov", password="password")
    client.force_login(user)
    project = Project.objects.create(owner=user, title="Chekhov Project")
    chapter = Chapter.objects.create(project=project, chapter_number=1, title="Chapter 1")

    thread = PlotThread.objects.create(
        project=project,
        title="The Secret of the Obsidian Dagger",
        setup_chapter=1,
        last_mentioned_chapter=1,
    )
    dagger = Item.objects.create(
        project=project,
        name="Obsidian Dagger",
        description="Carved with ancient runes.",
    )

    # 1. Test Linking Item (Chekhov's Gun)
    url = reverse("taletomo:project_threads_matrix", kwargs={"project_id": project.id})
    resp = client.post(url, {
        "action": "link_item",
        "thread_id": str(thread.id),
        "item_id": str(dagger.id),
    })
    assert resp.status_code == 302
    dagger.refresh_from_db()
    assert dagger.plot_thread == thread

    # 2. Test Adding Breadcrumb
    resp_bc = client.post(url, {
        "action": "add_breadcrumb",
        "thread_id": str(thread.id),
        "chapter_number": 4,
        "breadcrumb_type": "clue",
        "description": "Alaric discovers the dagger glows in moonlight.",
    })
    assert resp_bc.status_code == 302
    thread.refresh_from_db()
    assert thread.last_mentioned_chapter == 4
    assert thread.breadcrumbs.count() == 1
    bc = thread.breadcrumbs.first()
    assert bc.chapter_number == 4
    assert "glows in moonlight" in bc.description

    # 3. Test View Rendering
    resp_view = client.get(url)
    assert resp_view.status_code == 200
    assert b"Foreshadowing &amp; Chekhov's Gun Matrix" in resp_view.content
    assert b"The Secret of the Obsidian Dagger" in resp_view.content
    assert b"Obsidian Dagger" in resp_view.content


@pytest.mark.django_db
def test_json_backup_restore_foreshadowing_matrix_parity(db, django_user_model):
    """JSON backup and restore must preserve dormancy_threshold, last_mentioned_chapter, breadcrumbs, and Item.plot_thread."""
    from taletomo.exporting.services import ExportService

    user = django_user_model.objects.create_user(username="backup_matrix_user", password="password")
    project = Project.objects.create(owner=user, title="Matrix Backup Novel")
    thread = PlotThread.objects.create(
        project=project,
        title="The Shattered Crown",
        setup_chapter=1,
        last_mentioned_chapter=6,
        dormancy_threshold=4,
    )
    Item.objects.create(
        project=project,
        name="Crown Shard",
        description="A jagged piece of gold.",
        plot_thread=thread,
    )
    PlotThreadBreadcrumb.objects.create(
        project=project,
        plot_thread=thread,
        chapter_number=6,
        breadcrumb_type=PlotThreadBreadcrumb.BreadcrumbType.TWIST,
        description="The shard hums near the throne.",
    )

    backup = ExportService.export_json_backup(project)
    restored = ExportService.restore_from_json(owner=user, backup_data=backup)

    restored_thread = restored.plot_threads.get(title="The Shattered Crown")
    assert restored_thread.last_mentioned_chapter == 6
    assert restored_thread.dormancy_threshold == 4
    assert restored_thread.breadcrumbs.count() == 1
    bc = restored_thread.breadcrumbs.first()
    assert bc.breadcrumb_type == PlotThreadBreadcrumb.BreadcrumbType.TWIST
    assert "hums near the throne" in bc.description

    restored_item = restored.items.get(name="Crown Shard")
    assert restored_item.plot_thread == restored_thread


@pytest.mark.django_db
def test_auto_thread_mention_and_breadcrumb_detection(db, django_user_model):
    """CanonExtractionService auto-detects linked Chekhov's gun mentions and CanonService records breadcrumbs + last_mentioned_chapter."""
    import json
    from unittest.mock import MagicMock
    from taletomo.canon.extraction import CanonExtractionService
    from taletomo.canon.models import ProposedCanonItem
    from taletomo.canon.services import CanonService
    from taletomo.generation.models import DraftArtifact, DraftStatus
    from taletomo.planning.models import ChapterPlan

    user = django_user_model.objects.create_user(username="autothread_user", password="password")
    project = Project.objects.create(owner=user, title="Auto Thread Novel")
    ch5 = Chapter.objects.create(project=project, chapter_number=5, title="The Vault", status=Chapter.Status.APPROVED)
    ChapterPlan.objects.create(chapter=ch5, status=ChapterPlan.Status.APPROVED)
    thread = PlotThread.objects.create(
        project=project,
        title="The Hidden Heir",
        setup_chapter=1,
        last_mentioned_chapter=1,
        dormancy_threshold=3,
    )
    Item.objects.create(
        project=project,
        name="Signet Ring",
        description="Royal heirloom.",
        plot_thread=thread,
    )

    draft = DraftArtifact.objects.create(
        chapter=ch5,
        version_number=1,
        prose_content="Elara slid the Signet Ring onto her finger and stepped into the torchlit vault.",
        word_count=15,
        status=DraftStatus.ACCEPTED,
    )
    ch5.active_draft_id = draft.id
    ch5.save(update_fields=["active_draft_id"])

    adapter = MagicMock()
    resp = MagicMock()
    resp.content = json.dumps({"events": [], "claims": [], "threads_updated": [], "character_updates": []})
    resp.model = "mock-extract"
    adapter.generate_text.return_value = resp

    proposals = CanonExtractionService.extract_from_draft(ch5, draft, adapter)
    thread_proposals = [p for p in proposals if p.kind == ProposedCanonItem.Kind.THREAD_UPDATE]
    assert len(thread_proposals) == 1
    assert thread_proposals[0].payload["thread_title"] == "The Hidden Heir"
    assert thread_proposals[0].payload["breadcrumb_type"] == "clue"

    CanonService.commit_chapter_canon(
        project=project,
        chapter=ch5,
        expected_head=project.active_branch_head,
        events=[],
        facts=[],
        actor=user,
        thread_updates=[thread_proposals[0].payload],
    )

    thread.refresh_from_db()
    assert thread.last_mentioned_chapter == 5
    assert thread.breadcrumbs.count() == 1
    assert thread.breadcrumbs.first().breadcrumb_type == PlotThreadBreadcrumb.BreadcrumbType.CLUE
