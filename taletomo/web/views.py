import difflib
import json
import logging
import re
import uuid
from decimal import Decimal

logger = logging.getLogger(__name__)
from django.contrib import messages
from django.contrib.auth import get_user_model, login as auth_login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.views import LoginView
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.db.models import Max
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_http_methods, require_POST
from taletomo.canon.models import (
    CanonFact,
    Character,
    CharacterRelationship,
    CharacterRole,
    Faction,
    Item,
    Location,
    PlotThread,
    PlotThreadBreadcrumb,
    ProposedCanonItem,
    StoryEvent,
    TimelineEvent,
    TruthScope,
    WorldRule,
)
from taletomo.canon.extraction import CanonExtractionError, CanonExtractionService
from taletomo.canon.services import CanonService, StaleHeadError
from taletomo.consistency.checker import ContinuityChecker
from taletomo.consistency.models import ContinuityFinding, FindingSeverity, FindingStatus
from taletomo.exporting.services import ExportService
from taletomo.generation.models import DraftArtifact, DraftStatus, GenerationJob, JobStatus
from taletomo.generation.tasks import generate_chapter_task
from taletomo.planning.models import (
    Arc,
    Chapter,
    ChapterPlan,
    Project,
    ProjectLengthPreset,
    ScenePlan,
    SeriesBible,
    SeriesSpine,
    Volume,
)
from taletomo.planning.autopilot import AutoPilotService
from taletomo.planning.services import PlanningService
from taletomo.providers.adapters import ProviderGateway
from taletomo.providers.models import BudgetReservation, ProviderConfig, ProviderType
from taletomo.providers.security import SSRFSecurityError, validate_endpoint_url
from taletomo.taxonomy.models import StyleField, StyleTerm

User = get_user_model()


def _style_term_lists(user):
    """Dictionary terms grouped per style axis, for the creation form pickers.

    Multi-value axes (genre, subgenre, tone) render as chip pickers fed by
    ``style_terms_json``; single-value axes use datalist suggestions.
    """
    terms = StyleTerm.visible_to(user)
    by_field = {}
    for term in terms:
        by_field.setdefault(term.field, []).append(term)
    terms_json = {
        field: [{"name": t.name, "definition": t.definition} for t in by_field.get(field, [])]
        for field, _label in StyleField.choices
    }
    return {
        "genre_terms": by_field.get(StyleField.GENRE, []),
        "subgenre_terms": by_field.get(StyleField.SUBGENRE, []),
        "tone_terms": by_field.get(StyleField.TONE, []),
        "pov_terms": by_field.get(StyleField.POV, []),
        "tense_terms": by_field.get(StyleField.TENSE, []),
        "pacing_terms": by_field.get(StyleField.PACING, []),
        "protagonist_terms": by_field.get(StyleField.PROTAGONIST, []),
        "protagonist_trait_terms": by_field.get(StyleField.PROTAGONIST_TRAIT, []),
        "tags_terms": by_field.get(StyleField.TAGS, []),
        "style_terms_json": terms_json,
    }


class TaleTomoLoginView(LoginView):
    template_name = "registration/login.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["setup_available"] = not User.objects.exists()
        return context


@require_http_methods(["GET", "POST"])
def first_user_setup(request):
    """Create and sign in the first account; permanently close setup afterward."""
    if User.objects.exists():
        messages.info(request, "An account already exists. Please sign in.")
        return redirect("login")

    form = UserCreationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            # Serialize simultaneous first-run submissions on the PostgreSQL
            # Compose deployment so only one account can claim initial setup.
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [704050041])
            if User.objects.exists():
                messages.info(request, "An account was just created. Please sign in.")
                return redirect("login")
            user = form.save()

        auth_login(request, user)
        messages.success(request, "Your account is ready. Welcome to TaleTomo!")
        return redirect("taletomo:home")

    return render(request, "registration/first_user_setup.html", {"form": form})


@login_required
def home(request):
    recent_projects = Project.objects.filter(owner=request.user, status="active").order_by("-updated_at")[:6]
    recent_jobs = GenerationJob.objects.filter(user=request.user).order_by("-created_at")[:5]
    total_projects = Project.objects.filter(owner=request.user).count()

    context = {
        "projects": recent_projects,
        "recent_jobs": recent_jobs,
        "total_projects": total_projects,
    }
    return render(request, "taletomo/home.html", context)


@login_required
def project_list(request):
    show_archived = request.GET.get("archived") == "1"
    qs = Project.objects.filter(owner=request.user).exclude(status="deleted")
    if show_archived:
        qs = qs.filter(status="archived")
    else:
        qs = qs.exclude(status="archived")
    projects = qs.order_by("-updated_at")
    archived_count = Project.objects.filter(owner=request.user, status="archived").count()
    return render(
        request,
        "taletomo/project_list.html",
        {"projects": projects, "show_archived": show_archived, "archived_count": archived_count},
    )


@login_required
@require_POST
def project_manage(request, project_id):
    """Archive, unarchive, duplicate, or soft-delete a novel project."""
    from django.utils.text import slugify
    from taletomo.planning.models import ProjectStatus

    project = get_object_or_404(Project, id=project_id, owner=request.user)
    action = (request.POST.get("action") or "").strip().lower()

    if action == "archive":
        project.status = ProjectStatus.ARCHIVED
        project.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Archived '{project.title}'.")
        return redirect("taletomo:project_list")
    elif action == "unarchive":
        project.status = ProjectStatus.ACTIVE
        project.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Restored '{project.title}' to active library.")
        return redirect("taletomo:project_overview", project_id=project.id)
    elif action == "delete":
        project.status = ProjectStatus.DELETED
        project.auto_run_stop_requested = True
        project.auto_run_status = Project.AutoRunStatus.STOPPED
        project.save(update_fields=["status", "auto_run_stop_requested", "auto_run_status", "updated_at"])
        messages.warning(request, f"Deleted '{project.title}'.")
        return redirect("taletomo:project_list")
    elif action == "duplicate":
        from taletomo.exporting.services import ExportService

        backup = ExportService.export_json_backup(project)
        clone = ExportService.restore_from_json(request.user, backup)
        clone.title = f"{project.title} (Copy)"[:200]
        clone.slug = slugify(clone.title)[:220]
        clone.save(update_fields=["title", "slug"])
        messages.success(request, f"Duplicated as '{clone.title}'.")
        return redirect("taletomo:project_overview", project_id=clone.id)

    messages.error(request, "Unknown project action.")
    return redirect("taletomo:project_overview", project_id=project.id)


@login_required
@require_POST
def chapter_read_bookmark(request, project_id, chapter_id):
    """Persists last-read chapter and scroll progress for one-click Continue Reading."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)
    try:
        pct = max(0, min(100, int(request.POST.get("scroll_pct") or 0)))
    except (TypeError, ValueError):
        pct = 0
    project.last_read_chapter_number = chapter.chapter_number
    project.last_read_scroll_pct = pct
    project.save(update_fields=["last_read_chapter_number", "last_read_scroll_pct", "updated_at"])
    return JsonResponse({"ok": True, "chapter": chapter.chapter_number, "scroll_pct": pct})


@login_required
@require_POST
def chapter_notes_save(request, project_id, chapter_id):
    """Saves pinned per-chapter author notes injected into Architect & Editor."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)
    chapter.author_notes = (request.POST.get("author_notes") or "").strip()
    chapter.save(update_fields=["author_notes", "updated_at"])
    messages.success(request, f"Saved pinned author notes for Chapter {chapter.chapter_number}.")
    return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)


@login_required
def project_new(request):
    if request.method == "POST":
        title = request.POST.get("title", "").strip() or "Untitled Novel"
        premise = request.POST.get("premise", "").strip() or "A mysterious journey begins."
        try:
            target_chapters = int(request.POST.get("target_chapters", 100))
        except (TypeError, ValueError):
            target_chapters = None
        if target_chapters is None or not 1 <= target_chapters <= 4000:
            messages.error(request, "Target chapter count must be between 1 and 4,000.")
            return render(
                request,
                "taletomo/project_new.html",
                {"presets": ProjectLengthPreset.choices, **_style_term_lists(request.user)},
            )

        length_preset = request.POST.get("length_preset", ProjectLengthPreset.STANDARD)
        genre = request.POST.get("genre", "Fantasy").strip() or "Fantasy"
        subgenre = request.POST.get("subgenre", "").strip()
        tone = request.POST.get("tone", "Epic, Mysterious").strip() or "Epic, Mysterious"
        pov = request.POST.get("pov", "Third Person Limited").strip() or "Third Person Limited"
        tense = request.POST.get("tense", "Past Tense").strip() or "Past Tense"
        pacing = request.POST.get("pacing", "Balanced").strip() or "Balanced"
        protagonist_type = request.POST.get("protagonist_type", "").strip()
        novel_tags = request.POST.get("novel_tags", "").strip()

        words_map = {
            ProjectLengthPreset.SHORT: 1200,
            ProjectLengthPreset.STANDARD: 2200,
            ProjectLengthPreset.LONG: 3200,
            ProjectLengthPreset.CUSTOM: 2500,
        }
        if length_preset == ProjectLengthPreset.CUSTOM:
            try:
                target_words = int(request.POST.get("custom_target_words", ""))
            except (TypeError, ValueError):
                target_words = None
            if target_words is None or not 500 <= target_words <= 10000:
                messages.error(request, "Custom chapter length must be between 500 and 10,000 words.")
                return render(
                    request,
                    "taletomo/project_new.html",
                    {"presets": ProjectLengthPreset.choices, **_style_term_lists(request.user)},
                )
        else:
            target_words = words_map.get(length_preset, 2200)

        project = PlanningService.create_project_with_scaffold(
            owner=request.user,
            title=title,
            premise=premise,
            target_chapters=target_chapters,
            genre=genre,
            subgenre=subgenre,
            tone=tone,
            pov=pov,
            tense=tense,
            pacing=pacing,
            protagonist_type=protagonist_type,
            novel_tags=novel_tags,
            length_preset=length_preset,
            target_words_per_chapter=target_words,
        )

        action = request.POST.get("action", "")
        if action == "read":
            ch1 = project.chapters.filter(chapter_number=1).first()
            if ch1:
                from taletomo.planning.autopilot import AutoPilotService
                AutoPilotService.start_chapter_generation(project, ch1, request.user)
                messages.success(
                    request,
                    f"Welcome to '{project.title}'! Tomo is drafting Chapter 1 so you can start reading immediately.",
                )
                return redirect("taletomo:chapter_read", project_id=project.id, chapter_id=ch1.id)

        messages.success(request, f"Project '{project.title}' initialized successfully!")
        return redirect("taletomo:project_overview", project_id=project.id)

    return render(
        request,
        "taletomo/project_new.html",
        {"presets": ProjectLengthPreset.choices, **_style_term_lists(request.user)},
    )


@login_required
def project_wizard(request):
    """Interactive multi-step AI-assisted worldbuilding wizard."""
    from taletomo.planning.wizard import WorldbuildingWizardService

    if request.method == "POST":
        raw_payload = request.POST.get("wizard_payload")
        if raw_payload:
            try:
                wizard_data = json.loads(raw_payload)
            except Exception:
                wizard_data = {}
        else:
            wizard_data = {
                "project": {
                    "title": request.POST.get("title", "").strip() or "Untitled Epic",
                    "premise": request.POST.get("premise", "").strip() or "A grand journey.",
                    "target_chapters": int(request.POST.get("target_chapters", 50)),
                    "genre": request.POST.get("genre", "Fantasy"),
                    "tone": request.POST.get("tone", "Epic, Mysterious"),
                    "protagonist_type": request.POST.get("protagonist_type", ""),
                    "novel_tags": request.POST.get("novel_tags", ""),
                },
                "bible": {
                    "world_setting": request.POST.get("world_setting", ""),
                    "central_conflict": request.POST.get("central_conflict", ""),
                    "magic_tech_rules": [
                        r.strip()
                        for r in request.POST.get("magic_tech_rules", "").splitlines()
                        if r.strip()
                    ],
                },
                "factions": [],
                "characters": [],
            }

        adapter = None
        try:
            adapter = ProviderGateway.get_adapter(user=request.user)
        except Exception:
            pass

        project = WorldbuildingWizardService.finalize_wizard(
            user=request.user, wizard_data=wizard_data, adapter=adapter
        )
        messages.success(
            request,
            f"Welcome to your new world: '{project.title}' is initialized and ready to write!",
        )
        return redirect("taletomo:project_overview", project_id=project.id)

    return render(
        request,
        "taletomo/project_wizard.html",
        {"presets": ProjectLengthPreset.choices, **_style_term_lists(request.user)},
    )


@login_required
@require_POST
def project_wizard_api(request):
    """AJAX JSON endpoint for AI proposals in the worldbuilding wizard."""
    from taletomo.planning.wizard import WorldbuildingWizardService

    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload"}, status=400)

    action = data.get("action", "")
    premise = data.get("premise", "")
    genre = data.get("genre", "Fantasy")
    tone = data.get("tone", "Epic")

    adapter = None
    try:
        adapter = ProviderGateway.get_adapter(user=request.user)
    except Exception:
        pass

    if action == "propose_bible":
        result = WorldbuildingWizardService.propose_world_bible(
            premise, genre=genre, tone=tone, adapter=adapter
        )
        return JsonResponse({"status": "ok", "data": result})

    elif action == "propose_factions":
        world_setting = data.get("world_setting", "")
        result = WorldbuildingWizardService.propose_factions(
            premise, genre=genre, world_setting=world_setting, adapter=adapter
        )
        return JsonResponse({"status": "ok", "data": result})

    elif action == "propose_characters":
        factions = data.get("factions", [])
        protagonist_type = data.get("protagonist_type", "Underdog")
        result = WorldbuildingWizardService.propose_characters(
            premise,
            genre=genre,
            factions=factions,
            protagonist_type=protagonist_type,
            adapter=adapter,
        )
        return JsonResponse({"status": "ok", "data": result})

    elif action == "propose_spine":
        target_chapters = int(data.get("target_chapters", 50))
        result = WorldbuildingWizardService.propose_spine_and_arcs(
            premise, target_chapters=target_chapters, adapter=adapter
        )
        return JsonResponse({"status": "ok", "data": result})

    return JsonResponse({"status": "error", "message": f"Unknown action: {action}"}, status=400)



@login_required
def style_dictionary(request):
    """Browse, add, and remove style-dictionary terms (definitions + examples)."""
    if request.method == "POST":
        action = request.POST.get("action", "add")
        if action == "delete":
            try:
                term = StyleTerm.objects.get(id=uuid.UUID(str(request.POST.get("term_id", ""))), created_by=request.user)
                name = term.name
                term.delete()
                messages.success(request, f"Removed '{name}' from the style dictionary.")
            except (StyleTerm.DoesNotExist, ValueError):
                messages.error(request, "Only terms you added yourself can be removed.")
            return redirect("taletomo:style_dictionary")

        field = request.POST.get("field", StyleField.GENRE)
        if field not in StyleField.values:
            field = StyleField.GENRE
        name = request.POST.get("name", "").strip()
        definition = request.POST.get("definition", "").strip()
        example = request.POST.get("example", "").strip()
        if not name or not definition:
            messages.error(request, "A dictionary term needs at least a name and a definition.")
            return redirect("taletomo:style_dictionary")
        if StyleTerm.objects.filter(field=field, slug=slugify(name)[:120]).exists():
            messages.error(request, f"'{name}' already exists in {StyleField(field).label}. Pick it from the suggestions instead.")
            return redirect("taletomo:style_dictionary")
        StyleTerm.objects.create(
            field=field,
            name=name[:100],
            definition=definition,
            example=example,
            created_by=request.user,
        )
        messages.success(
            request,
            f"'{name}' added. Its definition and example will now guide chapter generation.",
        )
        return redirect("taletomo:style_dictionary")

    visible = StyleTerm.visible_to(request.user)
    by_field = {}
    for term in visible:
        by_field.setdefault(term.field, []).append(term)
    groups = [(field_value, label, by_field.get(field_value, [])) for field_value, label in StyleField.choices]

    return render(
        request,
        "taletomo/settings_style_dictionary.html",
        {"groups": groups, "fields": StyleField.choices},
    )


@login_required
def project_overview(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapters_count = project.chapters.count()
    approved_count = project.chapters.filter(status__in=[Chapter.Status.APPROVED, Chapter.Status.LOCKED]).count()
    open_findings = project.continuity_findings.filter(status=FindingStatus.OPEN).count()

    context = {
        "project": project,
        "chapters_count": chapters_count,
        "approved_count": approved_count,
        "open_findings": open_findings,
        "bible": getattr(project, "bible", None),
        "spine": getattr(project, "spine", None),
    }
    return render(request, "taletomo/project_overview.html", context)


@login_required
def project_bible(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    bible = getattr(project, "bible", None)

    if request.method == "POST":
        if not bible:
            bible = SeriesBible.objects.create(project=project)
        bible.pitch = request.POST.get("pitch", "")
        bible.hook = request.POST.get("hook", "")
        bible.central_conflict = request.POST.get("central_conflict", "")
        bible.reader_promise = request.POST.get("reader_promise", "")
        bible.world_setting = request.POST.get("world_setting", "")
        bible.prose_style_guide = request.POST.get("prose_style_guide", "")
        bible.save()
        messages.success(request, "Tomo's Memory (Series Bible) updated.")
        return redirect("taletomo:project_bible", project_id=project.id)

    return render(request, "taletomo/project_bible.html", {"project": project, "bible": bible})


@login_required
def project_characters(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        role = request.POST.get("role", CharacterRole.NEUTRAL)
        if role not in CharacterRole.values:
            role = CharacterRole.NEUTRAL
        aliases_raw = request.POST.get("aliases", "")
        aliases = [a.strip() for a in aliases_raw.split(",") if a.strip()]
        traits_raw = request.POST.get("traits", "")
        traits = [t.strip() for t in traits_raw.split(",") if t.strip()]
        wounds = request.POST.get("wounds_status", "").strip()
        goals = request.POST.get("goals", "").strip()
        internal_need = request.POST.get("internal_need", "").strip()
        appearance = request.POST.get("appearance", "").strip()
        dialogue_style = request.POST.get("dialogue_style", "").strip()
        is_alive = request.POST.get("is_alive", "1") in ("1", "true", "True", True)

        if name:
            Character.objects.create(
                project=project,
                name=name,
                role=role,
                aliases=aliases,
                traits=traits,
                wounds_status=wounds,
                goals=goals,
                internal_need=internal_need,
                appearance=appearance,
                dialogue_style=dialogue_style,
                is_alive=is_alive,
            )
            messages.success(request, f"Character '{name}' created.")
        return redirect("taletomo:project_characters", project_id=project.id)

    all_characters = list(project.characters.all().order_by("name"))
    total_characters_count = len(all_characters)

    # Search & Role Filtering
    role_filter = request.GET.get("role", "").strip()
    query = request.GET.get("q", "").strip().lower()

    filtered_characters = all_characters
    if role_filter:
        if role_filter == "deceased":
            filtered_characters = [c for c in filtered_characters if not c.is_alive]
        else:
            filtered_characters = [c for c in filtered_characters if c.role == role_filter]
    if query:
        filtered_characters = [
            c
            for c in filtered_characters
            if query in c.name.lower() or any(query in a.lower() for a in (c.aliases or []))
        ]

    # Calculate appearance metrics and scene tracking
    scenes = (
        ScenePlan.objects.filter(chapter_plan__chapter__project=project)
        .select_related("chapter_plan__chapter")
    )
    chapters = project.chapters.all()

    pov_counts = {}
    for ch in chapters:
        if ch.pov_character_name:
            low = ch.pov_character_name.lower().strip()
            pov_counts[low] = pov_counts.get(low, 0) + 1

    scene_counts = {}
    chapter_appearances = {}
    for s in scenes:
        ch_num = s.chapter_plan.chapter.chapter_number
        for c_name in (s.characters or []):
            low = str(c_name).lower().strip()
            scene_counts[low] = scene_counts.get(low, 0) + 1
            if low not in chapter_appearances:
                chapter_appearances[low] = set()
            chapter_appearances[low].add(ch_num)

    for c in all_characters:
        variants = [v.lower() for v in c.get_name_variants()]
        c.pov_count = sum(pov_counts.get(v, 0) for v in variants)
        c.scene_count = sum(scene_counts.get(v, 0) for v in variants)
        matched_chapters = sorted(set().union(*(chapter_appearances.get(v, set()) for v in variants)))
        c.chapter_appearances = matched_chapters

    relationships = (
        project.character_relationships.select_related("source_character", "target_character")
        .all()
    )

    return render(
        request,
        "taletomo/project_characters.html",
        {
            "project": project,
            "characters": filtered_characters,
            "all_characters": all_characters,
            "relationships": relationships,
            "total_characters_count": total_characters_count,
            "role_filter": role_filter,
            "query": query,
            "character_roles": CharacterRole.choices,
            "relationship_statuses": CharacterRelationship.DynamicStatus.choices,
        },
    )


@login_required
def project_character_edit(request, project_id, character_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    character = get_object_or_404(Character, id=character_id, project=project)

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        role = request.POST.get("role", CharacterRole.NEUTRAL)
        if role not in CharacterRole.values:
            role = CharacterRole.NEUTRAL
        aliases_raw = request.POST.get("aliases", "")
        aliases = [a.strip() for a in aliases_raw.split(",") if a.strip()]
        traits_raw = request.POST.get("traits", "")
        traits = [t.strip() for t in traits_raw.split(",") if t.strip()]

        if name:
            character.name = name
            character.role = role
            character.aliases = aliases
            character.traits = traits
            character.wounds_status = request.POST.get("wounds_status", "").strip()
            character.goals = request.POST.get("goals", "").strip()
            character.internal_need = request.POST.get("internal_need", "").strip()
            character.appearance = request.POST.get("appearance", "").strip()
            character.dialogue_style = request.POST.get("dialogue_style", "").strip()
            character.is_alive = request.POST.get("is_alive", "1") in ("1", "true", "True", True)
            character.save()
            messages.success(request, f"Character '{character.name}' updated.")
        return redirect("taletomo:project_characters", project_id=project.id)

    return render(
        request,
        "taletomo/project_character_edit.html",
        {
            "project": project,
            "character": character,
            "character_roles": CharacterRole.choices,
        },
    )


@login_required
@require_POST
def project_character_delete(request, project_id, character_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    character = get_object_or_404(Character, id=character_id, project=project)
    name = character.name
    character.delete()
    messages.success(request, f"Character '{name}' deleted.")
    return redirect("taletomo:project_characters", project_id=project.id)


@login_required
@require_POST
def project_character_relationship_add(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    source_id = request.POST.get("source_character_id")
    target_id = request.POST.get("target_character_id")
    rel_type = request.POST.get("relationship_type", "").strip()
    desc = request.POST.get("description", "").strip()
    dyn_status = request.POST.get("dynamic_status", "neutral")

    if not source_id or not target_id or source_id == target_id:
        messages.error(request, "Please select two distinct characters.")
        return redirect("taletomo:project_characters", project_id=project.id)

    if not rel_type:
        messages.error(request, "Please specify a relationship type (e.g. Rival, Mentor, Sibling).")
        return redirect("taletomo:project_characters", project_id=project.id)

    src = get_object_or_404(Character, id=source_id, project=project)
    tgt = get_object_or_404(Character, id=target_id, project=project)

    CharacterRelationship.objects.update_or_create(
        source_character=src,
        target_character=tgt,
        defaults={
            "project": project,
            "relationship_type": rel_type,
            "description": desc,
            "dynamic_status": dyn_status,
        },
    )
    messages.success(request, f"Relationship between {src.name} and {tgt.name} saved.")
    return redirect("taletomo:project_characters", project_id=project.id)


@login_required
@require_POST
def project_character_relationship_delete(request, project_id, relationship_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    rel = get_object_or_404(CharacterRelationship, id=relationship_id, project=project)
    rel.delete()
    messages.success(request, "Relationship removed.")
    return redirect("taletomo:project_characters", project_id=project.id)


@login_required
def project_locations(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        desc = request.POST.get("description", "").strip()
        rules = request.POST.get("travel_rules", "").strip()
        if name:
            Location.objects.create(project=project, name=name, description=desc, travel_rules=rules)
            messages.success(request, f"Location '{name}' added.")
        return redirect("taletomo:project_locations", project_id=project.id)

    locations = project.locations.all()
    return render(request, "taletomo/project_locations.html", {"project": project, "locations": locations})


@login_required
def project_factions(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        goals = request.POST.get("goals", "").strip()
        resources = request.POST.get("resources", "").strip()
        if name:
            Faction.objects.create(
                project=project,
                name=name,
                goals=goals,
                resources=resources,
            )
            messages.success(request, f"Faction '{name}' added.")
        return redirect("taletomo:project_factions", project_id=project.id)

    factions = project.factions.all()
    return render(request, "taletomo/project_factions.html", {"project": project, "factions": factions})


@login_required
def project_rules(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        category = request.POST.get("category", WorldRule.Category.MAGIC)
        if category not in WorldRule.Category.values:
            category = WorldRule.Category.MAGIC
        statement = request.POST.get("rule_statement", "").strip()
        forbidden = request.POST.get("forbidden_violations", "").strip()
        if title and statement:
            WorldRule.objects.create(
                project=project,
                title=title,
                category=category,
                rule_statement=statement,
                forbidden_violations=forbidden,
            )
            messages.success(request, f"World Rule '{title}' registered.")
        return redirect("taletomo:project_rules", project_id=project.id)

    rules = project.rules.all()
    return render(request, "taletomo/project_rules.html", {"project": project, "rules": rules})


@login_required
def project_threads(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        cat = request.POST.get("category", PlotThread.Category.PROMISE)
        if cat not in PlotThread.Category.values:
            cat = PlotThread.Category.PROMISE
        try:
            ch_setup = int(request.POST.get("setup_chapter", 1))
        except (TypeError, ValueError):
            ch_setup = 1
        if title:
            PlotThread.objects.create(project=project, title=title, category=cat, setup_chapter=ch_setup)
            messages.success(request, f"Plot Thread '{title}' created.")
        return redirect("taletomo:project_threads", project_id=project.id)

    threads = project.plot_threads.all()
    latest_chapter = Chapter.objects.filter(project=project).order_by("-chapter_number").first()
    current_chapter_num = latest_chapter.chapter_number if latest_chapter else 1

    threads_data = []
    for t in threads:
        threads_data.append({
            "thread": t,
            "is_dormant": t.is_dormant(current_chapter_num),
            "gap": t.chapters_since_mention(current_chapter_num),
            "linked_items": list(t.linked_items.all()),
        })

    return render(
        request,
        "taletomo/project_threads.html",
        {"project": project, "threads_data": threads_data, "current_chapter_num": current_chapter_num},
    )


@login_required
def project_threads_matrix(request, project_id):
    """Visual horizontal matrix of plot threads, dormancy telemetry, breadcrumb clues, and linked Chekhov guns."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)

    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "add_breadcrumb":
            thread_id = request.POST.get("thread_id")
            thread = get_object_or_404(PlotThread, id=thread_id, project=project)
            try:
                ch_num = int(request.POST.get("chapter_number", 1))
            except (TypeError, ValueError):
                ch_num = 1
            b_type = request.POST.get("breadcrumb_type", PlotThreadBreadcrumb.BreadcrumbType.CLUE)
            desc = request.POST.get("description", "").strip()
            if desc:
                PlotThreadBreadcrumb.objects.create(
                    project=project,
                    plot_thread=thread,
                    chapter_number=ch_num,
                    breadcrumb_type=b_type,
                    description=desc,
                )
                if ch_num > thread.last_mentioned_chapter:
                    thread.last_mentioned_chapter = ch_num
                    thread.save(update_fields=["last_mentioned_chapter"])
                messages.success(request, f"Breadcrumb clue added to thread '{thread.title}'.")
        elif action == "link_item":
            thread_id = request.POST.get("thread_id")
            item_id = request.POST.get("item_id")
            thread = get_object_or_404(PlotThread, id=thread_id, project=project)
            item = get_object_or_404(Item, id=item_id, project=project)
            item.plot_thread = thread
            item.save(update_fields=["plot_thread"])
            messages.success(request, f"Linked artifact '{item.name}' (Chekhov's Gun) to thread '{thread.title}'.")
        elif action == "unlink_item":
            item_id = request.POST.get("item_id")
            item = get_object_or_404(Item, id=item_id, project=project)
            item.plot_thread = None
            item.save(update_fields=["plot_thread"])
            messages.success(request, f"Unlinked artifact '{item.name}'.")
        return redirect("taletomo:project_threads_matrix", project_id=project.id)

    latest_chapter = Chapter.objects.filter(project=project).order_by("-chapter_number").first()
    current_chapter_num = latest_chapter.chapter_number if latest_chapter else 1

    threads = list(project.plot_threads.all().prefetch_related("breadcrumbs", "linked_items"))
    matrix_threads = []
    dormant_count = 0
    resolved_count = 0

    for t in threads:
        is_dormant = t.is_dormant(current_chapter_num)
        if is_dormant:
            dormant_count += 1
        if t.status in [PlotThread.Status.RESOLVED, PlotThread.Status.ABANDONED]:
            resolved_count += 1

        matrix_threads.append({
            "thread": t,
            "is_dormant": is_dormant,
            "gap": t.chapters_since_mention(current_chapter_num),
            "breadcrumbs": list(t.breadcrumbs.all().order_by("chapter_number")),
            "linked_items": list(t.linked_items.all()),
        })

    unlinked_items = list(project.items.filter(plot_thread__isnull=True))

    return render(
        request,
        "taletomo/project_threads_matrix.html",
        {
            "project": project,
            "matrix_threads": matrix_threads,
            "current_chapter_num": current_chapter_num,
            "dormant_count": dormant_count,
            "resolved_count": resolved_count,
            "total_count": len(threads),
            "unlinked_items": unlinked_items,
        },
    )


@login_required
def project_timeline(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        story_time = request.POST.get("story_time", "").strip()
        try:
            order_idx = int(request.POST.get("real_order", project.timeline_events.count() + 1))
        except (TypeError, ValueError):
            order_idx = project.timeline_events.count() + 1
        desc = request.POST.get("description", "").strip()
        if title:
            TimelineEvent.objects.create(
                project=project,
                title=title,
                story_time_valid_from=story_time,
                real_order=order_idx,
                description=desc,
            )
            messages.success(request, f"Timeline event '{title}' added.")
        return redirect("taletomo:project_timeline", project_id=project.id)

    events = project.timeline_events.all().order_by("real_order")
    return render(request, "taletomo/project_timeline.html", {"project": project, "events": events})


@login_required
def project_outline(request, project_id):
    """Hierarchical outline supporting 1 to 4,000 chapters with bounded window pagination."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)

    jump_chapter = request.GET.get("jump")
    page_size = 25
    chapters_query = (
        project.chapters.select_related("plan")
        .prefetch_related("plan__scenes")
        .order_by("chapter_number")
    )

    paginator = Paginator(chapters_query, page_size)
    page_number = request.GET.get("page", 1)

    if jump_chapter and jump_chapter.isdigit():
        target_num = int(jump_chapter)
        page_number = max(1, min((target_num - 1) // page_size + 1, paginator.num_pages or 1))

    page_obj = paginator.get_page(page_number)
    volumes = project.volumes.all().prefetch_related("arcs")

    context = {
        "project": project,
        "volumes": volumes,
        "page_obj": page_obj,
        "paginator": paginator,
        "total_chapters": paginator.count,
    }
    return render(request, "taletomo/project_outline.html", context)


@login_required
def chapter_plan(request, project_id, chapter_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)
    plan, _ = ChapterPlan.objects.get_or_create(chapter=chapter)

    if request.method == "POST":
        if chapter.status == Chapter.Status.LOCKED:
            messages.error(request, "Chapter is locked. Contracts for committed canon cannot be modified.")
            return redirect("taletomo:chapter_plan", project_id=project.id, chapter_id=chapter.id)

        objectives_raw = request.POST.get("objectives", "")
        beats_raw = request.POST.get("required_beats", "")
        prohibited_raw = request.POST.get("prohibited_outcomes", "")
        continuity_raw = request.POST.get("continuity_requirements", "")
        try:
            target_words = int(request.POST.get("target_words", project.target_words_per_chapter))
        except (TypeError, ValueError):
            target_words = project.target_words_per_chapter

        plan.objectives = [line.strip() for line in objectives_raw.split("\n") if line.strip()]
        plan.required_beats = [line.strip() for line in beats_raw.split("\n") if line.strip()]
        plan.prohibited_outcomes = [line.strip() for line in prohibited_raw.split("\n") if line.strip()]
        plan.continuity_requirements = [line.strip() for line in continuity_raw.split("\n") if line.strip()]
        plan.target_words = target_words

        validation_errors = PlanningService.validate_chapter_contract(plan)
        if validation_errors:
            for err in validation_errors:
                messages.error(request, err)
        else:
            plan.status = ChapterPlan.Status.APPROVED
            plan.save()

            if chapter.status in (Chapter.Status.UNPLANNED, Chapter.Status.PLANNED):
                chapter.status = Chapter.Status.PLANNED
                chapter.save(update_fields=["status"])

            messages.success(request, f"Chapter {chapter.chapter_number} contract updated and approved.")
            return redirect("taletomo:chapter_plan", project_id=project.id, chapter_id=chapter.id)

    scenes = plan.scenes.all()
    context = {
        "project": project,
        "chapter": chapter,
        "plan": plan,
        "scenes": scenes,
        "objectives_text": "\n".join(plan.objectives),
        "beats_text": "\n".join(plan.required_beats),
        "prohibited_text": "\n".join(plan.prohibited_outcomes),
        "continuity_text": "\n".join(plan.continuity_requirements),
    }
    return render(request, "taletomo/chapter_plan.html", context)


@login_required
@require_POST
def project_replan_horizon(request, project_id):
    """Dynamically re-plans upcoming uncommitted chapter contracts based on newly established canon."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    from_ch = request.POST.get("from_chapter")
    from_chapter = int(from_ch) if from_ch and from_ch.isdigit() else None
    horizon = int(request.POST.get("horizon_size", 5))

    result = PlanningService.replan_frontier(
        project, from_chapter=from_chapter, horizon_size=horizon
    )
    replanned = result.get("replanned_chapters", [])
    if replanned:
        messages.success(
            request,
            f"Successfully re-planned {len(replanned)} upcoming chapter contracts (Ch {min(replanned)}–{max(replanned)}) based on current canon!",
        )
    else:
        messages.info(request, "No upcoming uncommitted chapters required re-planning.")

    return redirect("taletomo:project_outline", project_id=project.id)


@login_required
@require_POST
def project_branch(request, project_id):
    """Creates an alternate 'What-If' timeline diverging from a specified chapter."""
    source_project = get_object_or_404(Project, id=project_id, owner=request.user)
    from_ch = request.POST.get("from_chapter", "1")
    branch_name = (
        request.POST.get("branch_name", "Alternate Timeline").strip() or "Alternate Timeline"
    )

    try:
        from_chapter = int(from_ch)
    except (TypeError, ValueError):
        from_chapter = 1

    branched_project = PlanningService.branch_project(
        source_project=source_project,
        from_chapter=from_chapter,
        branch_name=branch_name,
    )
    messages.success(
        request,
        f"Forked new timeline '{branched_project.title}' diverging from Chapter {from_chapter}!",
    )
    return redirect("taletomo:project_overview", project_id=branched_project.id)


@login_required
def project_read(request, project_id):
    """Direct reader entry point: jumps directly to the latest drafted chapter or Chapter 1."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    target_chapter = (
        project.chapters.exclude(active_draft_id=None)
        .order_by("-chapter_number")
        .first()
    )
    if not target_chapter:
        target_chapter = project.chapters.filter(chapter_number=1).first()
    if not target_chapter:
        target_chapter = project.chapters.order_by("chapter_number").first()

    if not target_chapter:
        messages.error(request, "No chapters found in this project.")
        return redirect("taletomo:project_overview", project_id=project.id)

    return redirect("taletomo:chapter_read", project_id=project.id, chapter_id=target_chapter.id)


@login_required
def chapter_read(request, project_id, chapter_id):
    """Distraction-free, immersive novel reader mode for casual reading and binging."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    prev_chapter = (
        Chapter.objects.filter(project=project, chapter_number__lt=chapter.chapter_number)
        .order_by("-chapter_number")
        .first()
    )
    next_chapter = (
        Chapter.objects.filter(project=project, chapter_number__gt=chapter.chapter_number)
        .order_by("chapter_number")
        .first()
    )

    # Active draft resolution
    active_draft = None
    if chapter.active_draft_id:
        active_draft = chapter.drafts.filter(id=chapter.active_draft_id).first()
    if not active_draft:
        active_draft = chapter.drafts.first()

    # Active generation job for live progress / status
    active_job = AutoPilotService.get_active_job(chapter)

    # Next chapter draft availability
    next_has_draft = bool(
        next_chapter and (next_chapter.active_draft_id or next_chapter.drafts.exists())
    )

    # Reading stats
    word_count = active_draft.word_count if active_draft else 0
    reading_minutes = max(1, (word_count + 199) // 200) if word_count else 0

    # Table of contents list with draft availability flags
    all_chapters = list(
        project.chapters.all()
        .select_related("plan")
        .order_by("chapter_number")
    )
    chapters_with_draft_ids = set(
        DraftArtifact.objects.filter(chapter__project=project)
        .values_list("chapter_id", flat=True)
    )
    for ch in all_chapters:
        ch.has_draft = ch.id in chapters_with_draft_ids

    context = {
        "project": project,
        "chapter": chapter,
        "active_draft": active_draft,
        "active_job": active_job,
        "prev_chapter": prev_chapter,
        "next_chapter": next_chapter,
        "next_has_draft": next_has_draft,
        "word_count": word_count,
        "reading_minutes": reading_minutes,
        "all_chapters": all_chapters,
        "total_chapters": len(all_chapters),
    }
    return render(request, "taletomo/chapter_read.html", context)


@login_required
@require_POST
def chapter_read_next(request, project_id, chapter_id):
    """Auto-pilot progression: auto-commits current chapter and smoothly advances to next chapter."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    # 1. Auto-commit current chapter if not already locked
    AutoPilotService.auto_advance_chapter(project, chapter, request.user)

    # 2. Advance to next chapter
    next_chapter = (
        Chapter.objects.filter(project=project, chapter_number__gt=chapter.chapter_number)
        .order_by("chapter_number")
        .first()
    )

    if not next_chapter:
        messages.info(request, "You have reached the end of the planned novel horizon!")
        return redirect("taletomo:chapter_read", project_id=project.id, chapter_id=chapter.id)

    # If next chapter does not have a draft, trigger generation automatically
    if not next_chapter.active_draft_id and not next_chapter.drafts.exists():
        AutoPilotService.start_chapter_generation(project, next_chapter, request.user)
        messages.info(
            request,
            f"Tomo is crafting Chapter {next_chapter.chapter_number} in the background...",
        )

    return redirect("taletomo:chapter_read", project_id=project.id, chapter_id=next_chapter.id)


@login_required
@require_POST
def chapter_read_generate(request, project_id, chapter_id):
    """Triggers generation for the current chapter while remaining in Reader Mode."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    AutoPilotService.start_chapter_generation(project, chapter, request.user)
    messages.info(
        request,
        f"Tomo is drafting Chapter {chapter.chapter_number}. It will appear here once ready!",
    )
    return redirect("taletomo:chapter_read", project_id=project.id, chapter_id=chapter.id)


@login_required
def chapter_edit(request, project_id, chapter_id):
    """3-column authoring environment with Tomo assistant drawer and draft diffs."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    prev_chapter = (
        Chapter.objects.filter(project=project, chapter_number__lt=chapter.chapter_number)
        .order_by("-chapter_number")
        .first()
    )
    next_chapter = (
        Chapter.objects.filter(project=project, chapter_number__gt=chapter.chapter_number)
        .order_by("chapter_number")
        .first()
    )

    drafts = chapter.drafts.all().order_by("-version_number")
    active_draft = None
    if chapter.active_draft_id:
        active_draft = drafts.filter(id=chapter.active_draft_id).first()
    if not active_draft and drafts.exists():
        active_draft = drafts.first()

    prev_draft = None
    diff_html = ""
    if active_draft and active_draft.parent_draft:
        prev_draft = active_draft.parent_draft
    elif drafts.count() >= 2:
        prev_draft = drafts[1]

    if active_draft and prev_draft:
        diff_lines = difflib.unified_diff(
            prev_draft.prose_content.splitlines(),
            active_draft.prose_content.splitlines(),
            fromfile=f"Draft v{prev_draft.version_number}",
            tofile=f"Draft v{active_draft.version_number}",
            lineterm="",
        )
        diff_html = "\n".join(diff_lines)

    findings = chapter.continuity_findings.all().order_by("-severity")
    blockers_count = findings.filter(severity=FindingSeverity.BLOCKER, status=FindingStatus.OPEN).count()
    pending_canon_count = chapter.proposed_canon_items.filter(
        status=ProposedCanonItem.Status.PROPOSED
    ).count()

    if request.method == "POST":
        if chapter.status == Chapter.Status.LOCKED:
            messages.error(request, "Chapter is locked. Canonical chapters cannot be modified.")
            return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)

        new_prose = request.POST.get("prose_content", "")
        next_version = (chapter.drafts.aggregate(max_v=Max("version_number"))["max_v"] or 0) + 1
        new_v = DraftArtifact.objects.create(
            chapter=chapter,
            version_number=next_version,
            prose_content=new_prose,
            word_count=len(new_prose.split()),
            model_name="Manual Author Edit",
            parent_draft=active_draft,
            status=DraftStatus.UNDER_REVIEW,
        )
        chapter.active_draft_id = new_v.id
        chapter.current_word_count = new_v.word_count
        chapter.status = Chapter.Status.REVIEW
        chapter.save(update_fields=["active_draft_id", "current_word_count", "status"])

        # Manual edits bypass the generation pipeline, so run the free
        # deterministic checks on every saved version.
        ContinuityChecker.check_and_persist(
            chapter=chapter, prose=new_prose, draft_id=str(new_v.id)
        )

        messages.success(request, f"New version {new_v.version_number} saved.")
        return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)

    # #8: Lightweight keyword-overlap beat checklist against active draft prose
    beat_checklist = []
    plan_obj = getattr(chapter, "plan", None)
    if plan_obj:
        prose_l = (active_draft.prose_content or "").lower() if active_draft else ""
        prose_tokens = set(re.findall(r"[a-z]{4,}", prose_l))

        def _beat_status(text, is_prohibited=False):
            toks = [w for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in {"that", "with", "from", "into", "this", "have", "must", "chapter", "scene"}]
            if not toks or not prose_tokens:
                return None
            overlap = sum(1 for t in toks if t in prose_tokens) / len(toks)
            if is_prohibited:
                return overlap < 0.55
            return overlap >= 0.35

        for item in (plan_obj.objectives or []):
            beat_checklist.append({"kind": "objective", "text": item, "ok": _beat_status(item)})
        for item in (plan_obj.required_beats or []):
            beat_checklist.append({"kind": "beat", "text": item, "ok": _beat_status(item)})
        for item in (plan_obj.prohibited_outcomes or []):
            beat_checklist.append({"kind": "avoid", "text": item, "ok": _beat_status(item, is_prohibited=True)})

    context = {
        "project": project,
        "chapter": chapter,
        "prev_chapter": prev_chapter,
        "next_chapter": next_chapter,
        "drafts": drafts,
        "active_draft": active_draft,
        "prev_draft": prev_draft,
        "beat_checklist": beat_checklist,
        "diff_html": diff_html,
        "findings": findings,
        "blockers_count": blockers_count,
        "pending_canon_count": pending_canon_count,
        "characters": project.characters.all()[:8],
        "rules": project.rules.all()[:6],
        "items": project.items.all()[:6],
    }
    return render(request, "taletomo/chapter_edit.html", context)


@login_required
@require_POST
def chapter_copilot_api(request, project_id, chapter_id):
    """Provides inline contextual prose assistance with instant diffs and surrounding context."""
    from taletomo.generation.copilot import ProseCoPilotService

    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except Exception:
        body = request.POST

    action = str(body.get("action", "show_not_tell")).strip().lower()
    selected_text = str(body.get("selected_text") or body.get("selection") or "").strip()
    context_before = str(body.get("context_before", ""))
    context_after = str(body.get("context_after", ""))
    custom_instruction = str(body.get("custom_instruction") or body.get("instruction") or "").strip()
    target_character_name = str(body.get("target_character_name") or body.get("character_name") or "").strip() or None

    if not selected_text:
        return JsonResponse({"success": False, "error": "No prose text selected."}, status=400)

    try:
        result = ProseCoPilotService.polish_selection(
            user=request.user,
            project=project,
            chapter=chapter,
            selected_text=selected_text,
            action=action,
            context_before=context_before,
            context_after=context_after,
            custom_instruction=custom_instruction,
            target_character_name=target_character_name,
        )
        return JsonResponse(result)
    except Exception as e:
        logger.error(f"Co-pilot generation failed: {e}", exc_info=True)
        return JsonResponse({"success": False, "error": f"Co-pilot request failed: {str(e)}"}, status=500)


@login_required
@require_POST
def chapter_scene_reroll(request, project_id, chapter_id, scene_order):
    """Enqueues a durable background job to surgically re-draft a single scene."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    if chapter.status == Chapter.Status.LOCKED:
        messages.error(request, "Chapter is locked. Canonical chapters cannot be modified.")
        return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)

    chapter_plan = getattr(chapter, "plan", None)
    if not chapter_plan or not chapter_plan.scenes.filter(scene_order=scene_order).exists():
        messages.error(request, f"Scene {scene_order} does not exist in Chapter {chapter.chapter_number}.")
        return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)

    directive = request.POST.get("directive", "").strip()
    next_version = (chapter.drafts.aggregate(max_v=Max("version_number"))["max_v"] or 0) + 1
    idempotency_key = f"reroll-{chapter.id}-s{scene_order}-v{next_version}"
    active_statuses = [
        JobStatus.QUEUED,
        JobStatus.PREPARING_CONTEXT,
        JobStatus.SUBMITTED,
        JobStatus.GENERATING,
        JobStatus.CHECKING,
        JobStatus.EXTRACTING,
    ]

    active_job = GenerationJob.objects.filter(
        target_chapter_id=chapter.id,
        status__in=active_statuses,
    ).first()
    if active_job:
        messages.info(request, f"A generation job is already running for Chapter {chapter.chapter_number}.")
        return redirect("taletomo:job_detail", job_id=active_job.id)

    params = {"scene_order": scene_order, "custom_instruction": directive}
    try:
        job = GenerationJob.objects.create(
            project=project,
            user=request.user,
            job_type="scene_reroll",
            idempotency_key=idempotency_key,
            target_chapter_id=chapter.id,
            parameters=params,
            stage=f"Queued for Scene {scene_order} re-roll",
        )
    except IntegrityError:
        active_job = GenerationJob.objects.filter(
            idempotency_key=idempotency_key, status__in=active_statuses
        ).first()
        if active_job:
            messages.info(request, f"Scene re-roll job is already running for Chapter {chapter.chapter_number}.")
            return redirect("taletomo:job_detail", job_id=active_job.id)
        job = GenerationJob.objects.create(
            project=project,
            user=request.user,
            job_type="scene_reroll",
            idempotency_key=f"{idempotency_key}-{uuid.uuid4().hex[:8]}",
            target_chapter_id=chapter.id,
            parameters=params,
            stage=f"Queued for Scene {scene_order} re-roll",
        )

    transaction.on_commit(lambda: generate_chapter_task.delay(str(job.id)))
    messages.info(request, f"Scene {scene_order} re-roll job started for Chapter {chapter.chapter_number}.")
    return redirect("taletomo:job_detail", job_id=job.id)


@login_required
@require_POST
def chapter_generate(request, project_id, chapter_id):
    """Enqueues a durable background job for chapter generation with deterministic idempotency."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    if chapter.status == Chapter.Status.LOCKED:
        messages.error(request, "Chapter is locked. Cannot generate new drafts for committed canon.")
        return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)

    next_version = (chapter.drafts.aggregate(max_v=Max("version_number"))["max_v"] or 0) + 1
    idempotency_key = f"draft-{chapter.id}-v{next_version}"
    active_statuses = [
        JobStatus.QUEUED,
        JobStatus.PREPARING_CONTEXT,
        JobStatus.SUBMITTED,
        JobStatus.GENERATING,
        JobStatus.CHECKING,
        JobStatus.EXTRACTING,
    ]

    # Reuse existing active job if already queued or generating
    active_job = GenerationJob.objects.filter(
        idempotency_key=idempotency_key,
        status__in=active_statuses,
    ).first()
    if active_job:
        messages.info(request, f"Generation job is already running for Chapter {chapter.chapter_number}.")
        return redirect("taletomo:job_detail", job_id=active_job.id)

    try:
        job = GenerationJob.objects.create(
            project=project,
            user=request.user,
            job_type="chapter_draft",
            idempotency_key=idempotency_key,
            target_chapter_id=chapter.id,
            stage="Queued for generation",
        )
    except IntegrityError:
        # Two concurrent submissions raced past the active-job check; the
        # unique idempotency key means one job already exists.
        active_job = GenerationJob.objects.filter(
            idempotency_key=idempotency_key, status__in=active_statuses
        ).first()
        if active_job:
            messages.info(request, f"Generation job is already running for Chapter {chapter.chapter_number}.")
            return redirect("taletomo:job_detail", job_id=active_job.id)
        # A terminal job already claimed this key (drafts were removed since);
        # disambiguate so the request still starts exactly one new job.
        job = GenerationJob.objects.create(
            project=project,
            user=request.user,
            job_type="chapter_draft",
            idempotency_key=f"{idempotency_key}-{uuid.uuid4().hex[:8]}",
            target_chapter_id=chapter.id,
            stage="Queued for generation",
        )

    # Launch Celery task on commit
    transaction.on_commit(lambda: generate_chapter_task.delay(str(job.id)))

    messages.info(request, f"Generation job started for Chapter {chapter.chapter_number}.")
    return redirect("taletomo:job_detail", job_id=job.id)


@login_required
@require_POST
def chapter_approve_draft(request, project_id, chapter_id):
    """Phase 1: Approves the draft prose artifact (distinct from canon commit)."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    if chapter.status == Chapter.Status.LOCKED:
        messages.error(request, "Chapter is locked. Committed canon cannot be re-approved.")
        return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)

    if not chapter.active_draft_id:
        messages.error(request, "No active draft to approve.")
        return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)

    draft = get_object_or_404(DraftArtifact, id=chapter.active_draft_id, chapter=chapter)
    draft.status = DraftStatus.ACCEPTED
    draft.save(update_fields=["status"])

    chapter.status = Chapter.Status.APPROVED
    chapter.current_word_count = draft.word_count
    chapter.save(update_fields=["status", "current_word_count"])

    messages.success(
        request,
        f"Chapter {chapter.chapter_number} draft prose approved! Now review and commit canonical story changes.",
    )
    return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)


@login_required
@require_POST
def chapter_commit_canon(request, project_id, chapter_id):
    """Phase 2: Promotes extracted claims into confirmed canonical reality in an atomic commit."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    expected_head = request.POST.get("expected_head", project.active_branch_head)
    summary_text = request.POST.get("summary", "").strip() or f"Events of Chapter {chapter.chapter_number}"
    override_blockers = request.POST.get("override_blockers") == "true"
    override_rationale = request.POST.get("override_rationale", "").strip()

    events = [
        {
            "event_type": "chapter_conclusion",
            "summary": summary_text,
            "payload": {"chapter_number": chapter.chapter_number},
        }
    ]
    facts = []
    thread_updates = []
    character_updates = []
    approved_items = list(
        chapter.proposed_canon_items.filter(status=ProposedCanonItem.Status.APPROVED)
    )
    for item in approved_items:
        payload = item.payload or {}
        if item.kind == ProposedCanonItem.Kind.FACT:
            facts.append(
                {
                    "subject": payload.get("subject", ""),
                    "predicate": payload.get("predicate", ""),
                    "value": payload.get("value", ""),
                    "scope": payload.get("scope", TruthScope.WORLD_TRUTH),
                }
            )
        elif item.kind == ProposedCanonItem.Kind.EVENT:
            events.append(
                {
                    "event_type": payload.get("event_type", "plot_progress"),
                    "summary": payload.get("summary", ""),
                }
            )
        elif item.kind == ProposedCanonItem.Kind.THREAD_UPDATE:
            thread_updates.append(payload)
        elif item.kind == ProposedCanonItem.Kind.CHARACTER_UPDATE:
            character_updates.append(payload)

    try:
        with transaction.atomic():
            snapshot = CanonService.commit_chapter_canon(
                project=project,
                chapter=chapter,
                expected_head=expected_head,
                events=events,
                facts=facts,
                actor=request.user,
                override_blockers=override_blockers,
                override_rationale=override_rationale,
                thread_updates=thread_updates,
                character_updates=character_updates,
            )
            chapter.current_summary = summary_text
            chapter.save(update_fields=["current_summary"])
            if approved_items:
                ProposedCanonItem.objects.filter(id__in=[item.id for item in approved_items]).update(
                    status=ProposedCanonItem.Status.CONSUMED
                )

        messages.success(
            request,
            f"Atomic canon commit successful! Advanced to {project.active_branch_head}. "
            f"Chapter {chapter.chapter_number} is locked "
            f"({len(facts)} facts, {len(events)} events, {len(thread_updates)} thread updates, "
            f"{len(character_updates)} character updates).",
        )
    except StaleHeadError as e:
        messages.error(request, f"Commit rejected due to stale branch head: {e}")
    except ValueError as e:
        messages.error(request, f"Commit rejected by domain policy: {e}")

    return redirect("taletomo:chapter_edit", project_id=project.id, chapter_id=chapter.id)


@login_required
def chapter_canon_review(request, project_id, chapter_id):
    """Human-in-the-loop review of canon proposals extracted from the active draft."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    items = chapter.proposed_canon_items.select_related("draft").order_by("kind", "-confidence", "created_at")
    pending_items = items.filter(status=ProposedCanonItem.Status.PROPOSED)
    reviewed_items = items.exclude(status=ProposedCanonItem.Status.PROPOSED)

    context = {
        "project": project,
        "chapter": chapter,
        "pending_items": pending_items,
        "reviewed_items": reviewed_items,
        "is_locked": chapter.status == Chapter.Status.LOCKED,
    }
    return render(request, "taletomo/chapter_canon_review.html", context)


@login_required
@require_POST
def proposed_canon_update(request, item_id):
    item = get_object_or_404(ProposedCanonItem, id=item_id, project__owner=request.user)
    action = request.POST.get("action", "")
    review_note = request.POST.get("review_note", "").strip()

    redirect_target = redirect(
        "taletomo:chapter_canon_review",
        project_id=item.project.id,
        chapter_id=item.chapter.id,
    )

    if item.chapter.status == Chapter.Status.LOCKED:
        messages.error(request, "Chapter is locked; proposals can no longer be reviewed.")
        return redirect_target
    if item.status != ProposedCanonItem.Status.PROPOSED:
        messages.error(request, "This proposal has already been reviewed.")
        return redirect_target
    if action not in ("approve", "reject"):
        messages.error(request, "Unknown review action.")
        return redirect_target

    item.status = (
        ProposedCanonItem.Status.APPROVED
        if action == "approve"
        else ProposedCanonItem.Status.REJECTED
    )
    if review_note:
        item.review_note = review_note
    item.save(update_fields=["status", "review_note", "updated_at"])
    messages.success(request, f"Proposal {item.get_status_display().lower()}.")
    return redirect_target


@login_required
@require_POST
def chapter_extract_canon(request, project_id, chapter_id):
    """Runs canon extraction on the active draft (e.g. after manual edits)."""
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)

    redirect_target = redirect(
        "taletomo:chapter_canon_review", project_id=project.id, chapter_id=chapter.id
    )
    if chapter.status == Chapter.Status.LOCKED:
        messages.error(request, "Chapter is locked; committed canon is immutable.")
        return redirect_target
    if not chapter.active_draft_id:
        messages.error(request, "No active draft to extract canon from.")
        return redirect_target

    draft = get_object_or_404(DraftArtifact, id=chapter.active_draft_id, chapter=chapter)
    try:
        adapter = ProviderGateway.get_adapter(user=request.user, project=project)
        proposals = CanonExtractionService.extract_from_draft(
            chapter=chapter, draft=draft, adapter=adapter
        )
        messages.success(request, f"Extracted {len(proposals)} canon proposals for review.")
    except CanonExtractionError as e:
        messages.error(request, f"Canon extraction failed: {e}")
    except Exception:
        messages.error(
            request,
            "Canon extraction failed: the provider could not be reached. Check your provider settings.",
        )
    return redirect_target


@login_required
def chapter_continuity(request, project_id, chapter_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    chapter = get_object_or_404(Chapter, id=chapter_id, project=project)
    findings = chapter.continuity_findings.all().order_by("-severity", "created_at")

    context = {
        "project": project,
        "chapter": chapter,
        "findings": findings,
    }
    return render(request, "taletomo/chapter_continuity.html", context)


@login_required
@require_POST
def finding_update(request, finding_id):
    finding = get_object_or_404(ContinuityFinding, id=finding_id, project__owner=request.user)
    new_status = request.POST.get("status")
    rationale = request.POST.get("rationale", "").strip()

    if new_status in FindingStatus.values:
        if finding.severity == FindingSeverity.BLOCKER and new_status in (FindingStatus.INTENTIONAL, FindingStatus.DISMISSED):
            if not rationale:
                messages.error(request, "A non-empty rationale is required to dismiss or mark a blocking finding as intentional.")
                return redirect("taletomo:chapter_continuity", project_id=finding.project.id, chapter_id=finding.chapter.id)
        finding.status = new_status
        if rationale:
            finding.override_rationale = rationale
        finding.save(update_fields=["status", "override_rationale", "updated_at"])
        messages.success(request, f"Continuity finding updated to {finding.get_status_display()}.")

    return redirect("taletomo:chapter_continuity", project_id=finding.project.id, chapter_id=finding.chapter.id)


@login_required
def project_versions(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    drafts = DraftArtifact.objects.filter(chapter__project=project).order_by("-created_at")[:50]
    return render(request, "taletomo/project_versions.html", {"project": project, "drafts": drafts})


@login_required
def compare_drafts(request, project_id, left_id, right_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    left_draft = get_object_or_404(DraftArtifact, id=left_id, chapter__project=project)
    right_draft = get_object_or_404(DraftArtifact, id=right_id, chapter__project=project)

    if left_draft.chapter_id != right_draft.chapter_id:
        raise Http404("Drafts must belong to the same chapter.")

    diff = difflib.unified_diff(
        left_draft.prose_content.splitlines(),
        right_draft.prose_content.splitlines(),
        fromfile=f"v{left_draft.version_number} ({left_draft.created_at.strftime('%Y-%m-%d %H:%M')})",
        tofile=f"v{right_draft.version_number} ({right_draft.created_at.strftime('%Y-%m-%d %H:%M')})",
        lineterm="",
    )

    return render(
        request,
        "taletomo/compare_drafts.html",
        {
            "project": project,
            "left_draft": left_draft,
            "right_draft": right_draft,
            "diff_text": "\n".join(diff),
        },
    )


@login_required
def project_export(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    return render(request, "taletomo/project_export.html", {"project": project})


@login_required
def project_export_markdown(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    md_content = ExportService.export_markdown(project)
    response = HttpResponse(md_content, content_type="text/markdown; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{project.slug or "novel"}.md"'
    return response


@login_required
def project_export_epub(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    epub_bytes = ExportService.export_epub(project)
    response = HttpResponse(epub_bytes, content_type="application/epub+zip")
    response["Content-Disposition"] = f'attachment; filename="{project.slug or "novel"}.epub"'
    return response


@login_required
def project_export_docx(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    docx_bytes = ExportService.export_docx(project)
    response = HttpResponse(
        docx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = f'attachment; filename="{project.slug or "novel"}.docx"'
    return response


@login_required
def project_export_webnovel(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    html_content = ExportService.export_webnovel_html(project)
    response = HttpResponse(html_content, content_type="text/html; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{project.slug or "novel"}_webnovel.html"'
    return response


@login_required
def project_export_json(request, project_id):
    project = get_object_or_404(Project, id=project_id, owner=request.user)
    json_data = ExportService.export_json_backup(project)
    response = HttpResponse(
        json.dumps(json_data, indent=2), content_type="application/json; charset=utf-8"
    )
    response["Content-Disposition"] = f'attachment; filename="{project.slug or "novel"}_backup.json"'
    return response


@login_required
@require_POST
def project_restore(request):
    upload_file = request.FILES.get("backup_file")
    if not upload_file:
        messages.error(request, "No JSON backup file provided.")
        return redirect("taletomo:project_list")

    if upload_file.size > 25 * 1024 * 1024:
        messages.error(request, "Backup file exceeds maximum allowed size of 25MB.")
        return redirect("taletomo:project_list")

    try:
        content = json.loads(upload_file.read().decode("utf-8"))
        restored_project = ExportService.restore_from_json(owner=request.user, backup_data=content)
        messages.success(request, f"Successfully restored '{restored_project.title}' from backup!")
        return redirect("taletomo:project_overview", project_id=restored_project.id)
    except Exception as e:
        messages.error(request, f"Restore failed: {e}")
        return redirect("taletomo:project_list")


@login_required
def job_list(request):
    AutoPilotService.reap_expired_jobs(user=request.user)
    jobs = GenerationJob.objects.filter(user=request.user).order_by("-created_at")
    return render(request, "taletomo/job_list.html", {"jobs": jobs})


@login_required
def job_detail(request, job_id):
    job = get_object_or_404(GenerationJob, id=job_id, user=request.user)
    return render(request, "taletomo/job_detail.html", {"job": job})


@login_required
def job_status_api(request, job_id):
    """JSON API polled by Vue component for live job progress."""
    job = get_object_or_404(GenerationJob, id=job_id, user=request.user)
    return JsonResponse(
        {
            "id": str(job.id),
            "status": job.status,
            "stage": job.stage,
            "progress_pct": job.progress_pct,
            "result_url": job.result_url,
            "error_message": job.error_message,
            "confirmed_tokens": job.confirmed_tokens,
            "confirmed_cost": str(job.confirmed_cost),
        }
    )


@login_required
@require_POST
def job_cancel(request, job_id):
    job = get_object_or_404(GenerationJob, id=job_id, user=request.user)
    if job.status not in (JobStatus.READY, JobStatus.FAILED, JobStatus.CANCELLED):
        job.status = JobStatus.CANCELLED
        job.stage = "Cancelled by user"
        job.lease_worker_id = None
        job.lease_expires_at = None
        job.save(update_fields=["status", "stage", "lease_worker_id", "lease_expires_at", "updated_at"])
        for res in BudgetReservation.objects.filter(job_id=job.id, status=BudgetReservation.Status.RESERVED):
            res.release()
        messages.info(request, f"Job {job.id} has been cancelled.")
    return redirect("taletomo:job_detail", job_id=job.id)


@login_required
@require_POST
def job_retry(request, job_id):
    job = get_object_or_404(GenerationJob, id=job_id, user=request.user)
    if job.error_details.get("unknown_outcome"):
        messages.error(
            request,
            "Cannot automatically retry: provider billing status is unknown. Reconcile with the provider before starting another billable attempt.",
        )
        return redirect("taletomo:job_detail", job_id=job.id)
    if job.status in (JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.STALE):
        job.status = JobStatus.QUEUED
        job.stage = "Queued for retry"
        job.progress_pct = 0
        job.error_message = ""
        job.lease_worker_id = None
        job.lease_expires_at = None
        job.save(
            update_fields=[
                "status",
                "stage",
                "progress_pct",
                "error_message",
                "lease_worker_id",
                "lease_expires_at",
                "updated_at",
            ]
        )
        transaction.on_commit(lambda: generate_chapter_task.delay(str(job.id)))
        messages.info(request, f"Job {job.id} has been restarted.")
    return redirect("taletomo:job_detail", job_id=job.id)


@login_required
def settings_providers(request):
    configs = ProviderConfig.objects.filter(user=request.user)

    if request.method == "POST":
        name = request.POST.get("name", "Custom Provider").strip()
        p_type = request.POST.get("provider_type", ProviderType.FAKE)
        endpoint = request.POST.get("endpoint_url", "").strip()
        api_key = request.POST.get("api_key", "").strip()
        model_name = request.POST.get("model_name", "gpt-4o").strip()

        drafting_model = request.POST.get("drafting_model", "").strip() or model_name
        planning_model = request.POST.get("planning_model", "").strip() or model_name
        extraction_model = request.POST.get("extraction_model", "").strip() or "gpt-4o-mini"
        critique_model = request.POST.get("critique_model", "").strip() or "gpt-4o-mini"
        copilot_model = request.POST.get("copilot_model", "").strip() or model_name

        daily_limit_str = request.POST.get("daily_cost_limit_usd", "20.00").strip()
        monthly_limit_str = request.POST.get("monthly_cost_limit_usd", "50.00").strip()
        try:
            daily_limit = Decimal(daily_limit_str)
        except Exception:
            daily_limit = Decimal("20.00")
        try:
            monthly_limit = Decimal(monthly_limit_str)
        except Exception:
            monthly_limit = Decimal("50.00")

        endpoint_val = endpoint or "https://api.openai.com/v1"
        try:
            validate_endpoint_url(endpoint_val)
        except SSRFSecurityError as err:
            messages.error(request, f"Invalid provider endpoint URL: {err}")
            return redirect("taletomo:settings_providers")

        is_first = not ProviderConfig.objects.filter(user=request.user).exists()
        task_routing = {
            "drafting": drafting_model,
            "planning": planning_model,
            "extraction": extraction_model,
            "critique": critique_model,
            "copilot": copilot_model,
        }
        cfg = ProviderConfig.objects.create(
            user=request.user,
            name=name,
            provider_type=p_type,
            endpoint_url=endpoint_val,
            default_drafting_model=drafting_model,
            default_planning_model=planning_model,
            default_critique_model=critique_model,
            default_extraction_model=extraction_model,
            default_copilot_model=copilot_model,
            task_routing=task_routing,
            daily_cost_limit_usd=daily_limit,
            monthly_cost_limit_usd=monthly_limit,
            is_default=is_first,
            is_active=True,
        )
        if api_key:
            cfg.set_api_key(api_key)
            cfg.save()
        messages.success(request, f"Provider '{name}' saved and encrypted with task routing configured.")
        return redirect("taletomo:settings_providers")

    return render(request, "taletomo/settings_providers.html", {"configs": configs, "types": ProviderType.choices})


@login_required
@require_POST
def settings_provider_manage(request):
    """Edit models/caps/key, set default, toggle active, or delete an existing provider."""
    cfg_id = request.POST.get("config_id")
    action = (request.POST.get("action") or "").strip().lower()
    try:
        cfg_uuid = uuid.UUID(str(cfg_id))
    except (ValueError, TypeError):
        messages.error(request, "Invalid provider ID.")
        return redirect("taletomo:settings_providers")

    cfg = get_object_or_404(ProviderConfig, id=cfg_uuid, user=request.user)

    if action == "set_default":
        ProviderConfig.objects.filter(user=request.user).update(is_default=False)
        cfg.is_default = True
        cfg.is_active = True
        cfg.save(update_fields=["is_default", "is_active", "updated_at"])
        messages.success(request, f"'{cfg.name}' is now your default provider.")
    elif action == "toggle_active":
        cfg.is_active = not cfg.is_active
        cfg.save(update_fields=["is_active", "updated_at"])
        messages.info(request, f"'{cfg.name}' marked {'active' if cfg.is_active else 'inactive'}.")
    elif action == "delete":
        name = cfg.name
        cfg.delete()
        messages.warning(request, f"Deleted provider '{name}'.")
    elif action == "edit":
        endpoint = (request.POST.get("endpoint_url") or cfg.endpoint_url).strip()
        try:
            validate_endpoint_url(endpoint)
        except SSRFSecurityError as err:
            messages.error(request, f"Invalid endpoint URL: {err}")
            return redirect("taletomo:settings_providers")
        cfg.name = (request.POST.get("name") or cfg.name).strip()
        cfg.endpoint_url = endpoint
        cfg.default_drafting_model = (request.POST.get("drafting_model") or cfg.default_drafting_model).strip()
        cfg.default_planning_model = (request.POST.get("planning_model") or cfg.default_planning_model).strip()
        cfg.default_extraction_model = (request.POST.get("extraction_model") or cfg.default_extraction_model).strip()
        cfg.default_critique_model = (request.POST.get("critique_model") or cfg.default_critique_model).strip()
        cfg.default_copilot_model = (request.POST.get("copilot_model") or cfg.default_copilot_model).strip()
        cfg.task_routing = {
            **(cfg.task_routing or {}),
            "drafting": cfg.default_drafting_model,
            "planning": cfg.default_planning_model,
            "extraction": cfg.default_extraction_model,
            "critique": cfg.default_critique_model,
            "copilot": cfg.default_copilot_model,
        }
        try:
            cfg.daily_cost_limit_usd = Decimal((request.POST.get("daily_cost_limit_usd") or cfg.daily_cost_limit_usd))
            cfg.monthly_cost_limit_usd = Decimal((request.POST.get("monthly_cost_limit_usd") or cfg.monthly_cost_limit_usd))
        except Exception:
            pass
        new_key = (request.POST.get("api_key") or "").strip()
        if new_key:
            cfg.set_api_key(new_key)
        cfg.save()
        messages.success(request, f"Updated provider '{cfg.name}'.")
    else:
        messages.error(request, "Unknown provider action.")

    return redirect("taletomo:settings_providers")


@login_required
@require_POST
def test_provider(request):
    cfg_id = request.POST.get("config_id")
    try:
        cfg_uuid = uuid.UUID(str(cfg_id))
    except (ValueError, TypeError):
        return JsonResponse({"success": False, "error": "Invalid config_id"}, status=400)
    cfg = get_object_or_404(ProviderConfig, id=cfg_uuid, user=request.user)
    try:
        adapter = ProviderGateway.get_adapter(cfg, user=request.user)
        res = adapter.validate_credentials()
        return JsonResponse({"success": True, "result": res})
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=400)


# --- Autonomous Writer -> Editor -> Reader Studio Controls ---


def _studio_telemetry(project):
    """Computes compact Reader score series (last 20 chapters) and token telemetry."""
    import re as _re
    from django.db.models import Sum
    from taletomo.planning.models import AgentLog

    score_map = {}
    reader_logs = (
        AgentLog.objects.filter(project=project, role="reader", chapter_number__isnull=False)
        .order_by("created_at")
        .values_list("chapter_number", "message")
    )
    for ch_num, msg in reader_logs:
        m = _re.search(r"Score\s+(\d+)/10", msg or "")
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
    from taletomo.generation.studio_agents import AutonomousNovelRunner
    from taletomo.planning.models import AgentLog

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
    from taletomo.generation.studio_agents import AutonomousNovelRunner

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
        return redirect(request.POST.get("next") or "taletomo:project_studio", project_id=project.id)

    started = AutonomousNovelRunner.start_background(project, request.user)
    if started:
        messages.success(
            request,
            f"Auto-Run started (Writer → Editor → Reader loop) up to Chapter {target}. Click Pause or Stop anytime.",
        )
    else:
        messages.info(request, "Auto-Run is already active for this novel.")
    return redirect(request.POST.get("next") or "taletomo:project_studio", project_id=project.id)


@login_required
@require_POST
def project_autorun_pause(request, project_id):
    from taletomo.generation.studio_agents import AutonomousNovelRunner

    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.request_pause(project)
    messages.info(request, "Auto-Run paused. The current step will stop cleanly so you can edit or steer.")
    return redirect(request.POST.get("next") or "taletomo:project_studio", project_id=project.id)


@login_required
@require_POST
def project_autorun_stop(request, project_id):
    from taletomo.generation.studio_agents import AutonomousNovelRunner

    project = get_object_or_404(Project, id=project_id, owner=request.user)
    AutonomousNovelRunner.request_stop(project)
    messages.warning(request, "Auto-Run stopped. You are in full manual mode.")
    return redirect(request.POST.get("next") or "taletomo:project_studio", project_id=project.id)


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
    from taletomo.generation.studio_agents import AutonomousNovelRunner

    project = get_object_or_404(Project, id=project_id, owner=request.user)
    msg = (request.POST.get("message") or "").strip()
    if not msg:
        return JsonResponse({"ok": False, "error": "Empty message"}, status=400)

    current = (project.auto_run_steering_note or "").strip()
    # Keep active direction concise while prioritizing the latest author note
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
    from taletomo.planning.models import AgentLog

    recent = [e.to_dict() for e in AgentLog.objects.filter(project=project).order_by("-created_at")[:100]]
    recent.reverse()
    return JsonResponse({"ok": True, "steering_note": project.auto_run_steering_note, "log": recent})


@login_required
@require_POST
def project_autorun_revise_chapter(request, project_id):
    """Retroactively revises an earlier chapter into a new DraftArtifact version."""
    from taletomo.generation.studio_agents import AutonomousNovelRunner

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
    from taletomo.generation.studio_agents import AutonomousNovelRunner
    from taletomo.planning.models import AgentLog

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
