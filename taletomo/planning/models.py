from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from decimal import Decimal
from django.db import models
from taletomo.core.models import UUIDModel


class ProjectLengthPreset(models.TextChoices):
    SHORT = "short", "Short (800–1,500 words)"
    STANDARD = "standard", "Standard (1,500–2,500 words)"
    LONG = "long", "Long (2,500–4,000 words)"
    CUSTOM = "custom", "Custom (500–10,000 words)"


class ProjectStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    ARCHIVED = "archived", "Archived"
    DELETED = "deleted", "Deleted"


class Project(UUIDModel):
    """Authoritative project representation supporting 1–4,000 chapters."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="projects",
    )
    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, blank=True)
    premise = models.TextField(help_text="Original hook or premise")

    target_chapters = models.PositiveIntegerField(
        default=100,
        validators=[MinValueValidator(1), MaxValueValidator(4000)],
        help_text="Target chapters from 1 through 4,000",
    )
    length_preset = models.CharField(
        max_length=20,
        choices=ProjectLengthPreset.choices,
        default=ProjectLengthPreset.STANDARD,
    )
    target_words_per_chapter = models.PositiveIntegerField(default=2200)
    tolerance_percent = models.PositiveSmallIntegerField(default=15)

    # Narrative direction
    genre = models.CharField(max_length=100, default="Fantasy")
    subgenre = models.CharField(max_length=100, blank=True, default="")
    audience = models.CharField(max_length=100, default="Young Adult / General")
    tone = models.CharField(max_length=100, default="Epic, Mysterious")
    language = models.CharField(max_length=50, default="English")
    prose_language = models.CharField(max_length=50, default="English")
    pov = models.CharField(max_length=50, default="Third Person Limited")
    tense = models.CharField(max_length=30, default="Past Tense")
    pacing = models.CharField(max_length=50, default="Balanced")
    protagonist_type = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text="Protagonist archetypes and traits (e.g. 'Trickster, Female Protagonist') from the style dictionary",
    )
    novel_tags = models.CharField(
        max_length=300,
        blank=True,
        default="",
        help_text="NovelUpdates-style trope tags (e.g. 'Gender Bender, Reincarnation') from the style dictionary",
    )
    content_boundaries = models.TextField(blank=True, default="")

    active_branch_head = models.CharField(max_length=50, default="rev_1")
    parent_project = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="branches"
    )
    branch_point_chapter = models.PositiveIntegerField(null=True, blank=True)
    branch_name = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(
        max_length=20, choices=ProjectStatus.choices, default=ProjectStatus.ACTIVE
    )

    # Autonomous Writer -> Editor -> Reader continuous-improvement runner state
    class AutoRunStatus(models.TextChoices):
        IDLE = "idle", "Idle"
        RUNNING = "running", "Running"
        PAUSED = "paused", "Paused"
        STOPPED = "stopped", "Stopped"
        COMPLETED = "completed", "Completed"
        ERROR = "error", "Error"

    auto_run_status = models.CharField(
        max_length=20, choices=AutoRunStatus.choices, default=AutoRunStatus.IDLE
    )
    auto_run_target_chapter = models.PositiveIntegerField(
        default=800,
        validators=[MinValueValidator(1), MaxValueValidator(4000)],
    )
    auto_run_current_chapter = models.PositiveIntegerField(default=0)
    auto_run_quality_threshold = models.PositiveSmallIntegerField(
        default=7,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
    )
    auto_run_max_revisions = models.PositiveSmallIntegerField(
        default=2,
        validators=[MinValueValidator(0), MaxValueValidator(10)],
    )
    auto_run_pause_every = models.PositiveSmallIntegerField(
        default=0,
        help_text="0 = run continuously until target or manual stop; otherwise pause after N chapters.",
    )
    auto_run_token_limit = models.PositiveIntegerField(
        default=0,
        help_text="0 = unlimited; otherwise pause Auto-Run once project confirmed tokens reach this cap.",
    )
    auto_run_cost_limit_usd = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0,
        help_text="0 = unlimited; otherwise pause Auto-Run once estimated cost reaches this cap.",
    )
    last_read_chapter_number = models.PositiveIntegerField(default=0)
    last_read_scroll_pct = models.PositiveSmallIntegerField(default=0)
    auto_run_stop_requested = models.BooleanField(default=False)
    auto_run_steering_note = models.TextField(
        blank=True,
        default="",
        help_text="Author direction injected into Writer, Editor, and Reader agents.",
    )
    auto_run_last_feedback = models.JSONField(default=dict, blank=True)
    auto_run_log = models.JSONField(default=list, blank=True)
    auto_run_heartbeat = models.DateTimeField(null=True, blank=True)
    story_ledger = models.JSONField(default=dict, blank=True)
    auto_run_role_providers = models.JSONField(
        default=dict,
        blank=True,
        help_text="Optional per-task ProviderConfig UUID overrides for multi-agent runs.",
    )
    quality_rubric = models.JSONField(
        default=dict,
        blank=True,
        help_text="Optional rubric weights and pinned golden excerpt for Reader & Final QA.",
    )
    reader_personas = models.JSONField(
        default=list,
        blank=True,
        help_text="Up to 3 custom reader agent personas (age, gender, background, personality) for panel scoring.",
    )
    export_presets = models.JSONField(
        default=list,
        blank=True,
        help_text="Saved export filter presets (format, chapter range, approved-only, strip notes).",
    )
    auto_run_error = models.TextField(blank=True, default="")


    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"{self.title} ({self.target_chapters} chs)"


class AgentLog(UUIDModel):
    """Persistent, indexed per-chapter thought log for the Autonomous Agent Studio."""

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="agent_logs"
    )
    chapter_number = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    role = models.CharField(max_length=24, db_index=True)
    message = models.TextField()
    detail = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["project", "chapter_number", "created_at"]),
            models.Index(fields=["project", "role", "created_at"]),
        ]

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "ts": self.created_at.strftime("%H:%M:%S"),
            "role": self.role,
            "chapter": self.chapter_number,
            "message": self.message,
            "detail": self.detail,
        }


class AgentUsage(UUIDModel):
    """Per-call token and cost ledger for direct multi-agent LLM calls."""

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="agent_usages"
    )
    chapter_number = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    role = models.CharField(max_length=24, db_index=True)
    provider_name = models.CharField(max_length=100, blank=True, default="")
    model_name = models.CharField(max_length=120, blank=True, default="")
    prompt_tokens = models.PositiveIntegerField(default=0)
    completion_tokens = models.PositiveIntegerField(default=0)
    total_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(
        max_digits=10, decimal_places=6, default=Decimal("0.000000")
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["project", "role", "created_at"]),
            models.Index(fields=["project", "chapter_number"]),
        ]

    def __str__(self):
        return f"{self.role} ch{self.chapter_number or '-'} ({self.total_tokens} tok, ${self.cost_usd})"


class ArcSummary(UUIDModel):
    """Editable, lockable long-horizon rolling summary covering a range of chapters."""

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="arc_summaries"
    )
    start_chapter = models.PositiveIntegerField()
    end_chapter = models.PositiveIntegerField()
    summary = models.TextField(blank=True, default="")
    is_locked = models.BooleanField(
        default=False,
        help_text="Pinned summaries are never overwritten by automatic rollups.",
    )

    class Meta:
        ordering = ["start_chapter", "end_chapter"]
        unique_together = ("project", "start_chapter", "end_chapter")

    @property
    def range_label(self) -> str:
        return f"Ch {self.start_chapter}-{self.end_chapter}"

    def __str__(self):
        lock = " [Locked]" if self.is_locked else ""
        return f"{self.project.title} {self.range_label}{lock}"


class SeriesBible(UUIDModel):
    """Top-level worldbuilding, genre, and voice constraints (Tomo's Memory)."""

    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        APPROVED = "approved", "Approved"

    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name="bible")
    pitch = models.TextField(blank=True, default="")
    hook = models.TextField(blank=True, default="")
    central_conflict = models.TextField(blank=True, default="")
    reader_promise = models.TextField(blank=True, default="")
    world_setting = models.TextField(blank=True, default="")
    era = models.CharField(max_length=100, blank=True, default="")
    magic_tech_rules = models.JSONField(default=list, blank=True)
    factions_overview = models.TextField(blank=True, default="")
    tone_rules = models.JSONField(default=list, blank=True)
    prose_style_guide = models.TextField(blank=True, default="")
    author_constraints = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.APPROVED)

    def __str__(self):
        return f"Bible for {self.project.title}"


class SeriesSpine(UUIDModel):
    """Sparse long-range series roadmap and irreversible milestones."""

    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        APPROVED = "approved", "Approved"

    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name="spine")
    series_promise = models.TextField(blank=True, default="")
    ending_direction = models.TextField(blank=True, default="")
    major_milestones = models.JSONField(default=list, blank=True)
    sparse_volumes_overview = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.APPROVED)

    def __str__(self):
        return f"Spine for {self.project.title}"


class Volume(UUIDModel):
    """Major publishing/narrative segment."""

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="volumes")
    volume_number = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    premise = models.TextField(blank=True, default="")
    target_chapters = models.PositiveIntegerField(default=50)
    established_outcomes = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["volume_number"]
        unique_together = ("project", "volume_number")

    def __str__(self):
        return f"Vol {self.volume_number}: {self.title}"


class Arc(UUIDModel):
    """Operational conflict unit containing chapters."""

    volume = models.ForeignKey(Volume, on_delete=models.CASCADE, related_name="arcs")
    arc_number = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    conflict_goal = models.TextField(blank=True, default="")
    start_chapter = models.PositiveIntegerField()
    end_chapter = models.PositiveIntegerField()
    target_state_transition = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["arc_number"]
        unique_together = ("volume", "arc_number")

    def __str__(self):
        return f"Arc {self.arc_number}: {self.title} (Ch {self.start_chapter}–{self.end_chapter})"


class Chapter(UUIDModel):
    """A single chapter in the manuscript."""

    class Status(models.TextChoices):
        UNPLANNED = "unplanned", "Unplanned"
        PLANNED = "planned", "Planned"
        DRAFTING = "drafting", "Drafting"
        REVIEW = "review", "Under Review"
        APPROVED = "approved", "Approved"
        LOCKED = "locked", "Locked"

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="chapters")
    volume = models.ForeignKey(Volume, null=True, blank=True, on_delete=models.SET_NULL, related_name="chapters")
    arc = models.ForeignKey(Arc, null=True, blank=True, on_delete=models.SET_NULL, related_name="chapters")
    chapter_number = models.PositiveIntegerField(validators=[MinValueValidator(1), MaxValueValidator(4000)])
    title = models.CharField(max_length=200, default="")
    pov_character_name = models.CharField(max_length=100, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.UNPLANNED)

    # Current accepted prose summary and word count
    current_word_count = models.PositiveIntegerField(default=0)
    current_summary = models.TextField(blank=True, default="")
    author_notes = models.TextField(
        blank=True,
        default="",
        help_text="Pinned per-chapter notes injected into Editor & Architect when revising this chapter.",
    )
    active_draft_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ["chapter_number"]
        unique_together = ("project", "chapter_number")
        indexes = [
            models.Index(fields=["project", "chapter_number"]),
            models.Index(fields=["project", "status"]),
        ]

    def __str__(self):
        return f"Chapter {self.chapter_number}: {self.title or 'Untitled'}"


def default_thread_operations():
    return {"advance": [], "reinforce": [], "open": [], "close": []}


class ChapterPlan(UUIDModel):
    """Specific chapter contract defining requirements, beats, and boundaries."""

    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        APPROVED = "approved", "Approved"
        LOCKED = "locked", "Locked"
        SUPERSEDED = "superseded", "Superseded"

    chapter = models.OneToOneField(Chapter, on_delete=models.CASCADE, related_name="plan")
    objectives = models.JSONField(default=list, blank=True)
    required_beats = models.JSONField(default=list, blank=True)
    prohibited_outcomes = models.JSONField(default=list, blank=True)
    continuity_requirements = models.JSONField(default=list, blank=True)
    thread_operations = models.JSONField(
        default=default_thread_operations,
        blank=True,
    )
    end_state = models.JSONField(default=list, blank=True)
    target_words = models.PositiveIntegerField(default=2200)
    tolerance_percent = models.PositiveSmallIntegerField(default=15)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PROPOSED)

    def __str__(self):
        return f"Plan for Ch {self.chapter.chapter_number}"


class ScenePlan(UUIDModel):
    """Breakdown of an individual scene inside a chapter."""

    chapter_plan = models.ForeignKey(ChapterPlan, on_delete=models.CASCADE, related_name="scenes")
    scene_order = models.PositiveSmallIntegerField(default=1)
    objective = models.CharField(max_length=300)
    conflict = models.CharField(max_length=300, blank=True, default="")
    characters = models.JSONField(default=list, blank=True)
    setting = models.CharField(max_length=200, blank=True, default="")
    estimated_words = models.PositiveIntegerField(default=1000)

    class Meta:
        ordering = ["scene_order"]

    def __str__(self):
        return f"Scene {self.scene_order}: {self.objective[:40]}"
