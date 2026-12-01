# TaleTomo — AI Web-Novel Maker

**Grow a premise into an epic world.** TaleTomo is a server-rendered Django application for planning, drafting, and continuity governance across long-form serialized fiction.

> **Status (December 1, 2026, WIB):** Full modular-monolith architecture with 10 Django apps, 1-Hop Canon Graph Retrieval (`CanonGraph`), Interactive Prose Co-Pilot, Dialogue Voice Guard, Foreshadowing Matrix, Modular Scene Re-Roll, and Distraction-Free Reader Mode with Auto-Pilot. The comprehensive test suite passes **205 tests (1 skipped)**. See [System Architecture & Conformance Reference](docs/ARCHITECTURE.md).

---

## Architecture Overview

```mermaid
flowchart TD
    subgraph UI["Authoring & Reading Interface"]
        WebUI["Web Studio (Server-rendered + Vue islands)"]
        CoPilotDrawer["Interactive Prose Co-Pilot & Zen Editor"]
        ReaderMode["Distraction-Free Reader Mode"]
        CharDashboard["Dramatis Personae & Foreshadowing Matrix"]
    end

    subgraph Core["Core Application Engines"]
        Context["ContextAssembler (Hybrid RRF + 1-Hop CanonGraph)"]
        Pipeline["GenerationPipeline (Multi-Scene Drafting & Scene Re-Roll)"]
        CoPilotSvc["ProseCoPilotService (Editorial Rewrites & Word Diffs)"]
        AutoPilot["AutoPilotService (Hands-Off Reader Progression)"]
        Continuity["ContinuityChecker & DialogueVoiceAuditor"]
        Extractor["CanonExtractionService (Two-Phase Review & Atomic Commits)"]
        Branching["PlanningService (What-If Timeline Branching)"]
        Export["ExportService (EPUB, DOCX, WebNovel, JSON)"]
    end

    subgraph Async["Background Workers & Persistence"]
        Redis[("Redis Broker")]
        Worker["Celery Worker (with Lease Heartbeats)"]
        Beat["Celery Beat (60s Stale-Job Reaper)"]
        DB[("PostgreSQL 16 (pgvector) / SQLite Fallback")]
    end

    UI --> Core
    Core --> Async
```

---

## Core Capabilities

- **Interactive Worldbuilding Wizard:** Multi-step guided interview that scaffolds the complete story architecture: Genre/Premise ➔ World Setting & Magic System ➔ Factions & Power Dynamics ➔ AI Cast Proposal ➔ Spine & Volumes.
- **Character Design, Voice Profiling & Relationship Matrix:**
  - Rich profiles with visual `appearance`, distinctive `dialogue_style` (voice profile), active `wounds_status`, vitality (`is_alive`), `goals`, `internal_need`, `traits`, and subjective `beliefs`.
  - Pairwise `CharacterRelationship` model tracking social tension (`friendly`, `hostile`, `tense`, `neutral`, `complex`).
  - Real-time Scene & POV Presence Tracker analyzing character appearances across all chapters and scene breakdowns.
- **Hybrid Dense + Sparse Vector Retrieval (RRF) & 1-Hop Canon Graph (`CanonGraph`):**
  - Combines sparse keyword scoring with vector cosine embeddings via Reciprocal Rank Fusion (RRF), then propagates 1-hop relevance across `CharacterRelationship`, `Item` (`current_holder`, `current_location`, `plot_thread`), `Faction` (`members`, `alliances`), and alias-matched `CanonFact` edges.
  - Enriches active `PlotThread` entries with the latest pre-chapter `PlotThreadBreadcrumb` milestone and preserves chronological recency tiebreaking and strict deterministic anti-leakage invariants (preventing future facts, breadcrumbs, or item destruction from leaking into early scenes).
- **Composite Multi-Scene Drafting & Modular Scene Re-Roll:**
  - Slices chapter contracts into granular scene prompts with per-scene token allocations and rolling context propagation.
  - Supports surgical single-scene re-rolls (`execute_scene_reroll`) with bidirectional sandwich context (~250 words before/after).
- **Interactive Prose Co-Pilot & Zen Editor:**
  - In-editor editorial directives (`show_not_tell`, `sensory_immersion`, `punch_up_dialogue`, `intensify_tension`, `expand`, `fix_continuity`, `voice_align`, `infill_bridge`), plus Zen Focus Mode and a live word counter.
  - Word-level HTML diff calculation (`<ins>` and `<del>`).
  - Injects character voice guidelines into rewrite prompts to preserve spoken voice consistency.
- **Dialogue Voice Guard & Foreshadowing Matrix:**
  - `DialogueExtractor` and `DialogueVoiceAuditor` audit spoken dialogue for formality clashes, anachronisms, third-person violations, and terse cadence mismatches.
  - `PlotThread` dormancy telemetry, `PlotThreadBreadcrumb` milestones, `Item.plot_thread` Chekhov's Gun tracking, and a visual horizontal matrix (`project_threads_matrix`).
- **Distraction-Free Reader Mode & Auto-Pilot:**
  - Dedicated reading view with typography and theme controls, plus `AutoPilotService` for on-demand chapter generation and automatic canon progression.
- **Story Timeline Branching ("What-If" Timelines):**
  - Diverge stories into parallel realities starting from any chapter.
  - Fully isolates branched projects while cloning bibles, spines, volumes, arcs, canon entities, relationships, items, and historical drafts.
- **Dynamic Rolling Horizon Replanning:**
  - Automatically adapts future uncommitted chapter contracts to reflect active character injuries, open plot threads, and newly confirmed canon facts.
- **Item & Inventory Continuity:**
  - Tracks unique artifacts, weapons, and relics (`Item`) with temporal destruction chapters, current holders, and locations.
- **Multi-Format Publishing Suite:**
  - Single-click export to **EPUB** (validated eBook package with styled CSS), **DOCX** (Word manuscript), **Web Novel HTML** (interactive reader with theme toggles), **Markdown**, and cryptographically verified **JSON Backup/Restore** with zero secret leakage.
- **Multi-Model Task Routing & Security:**
  - Custom task routing profiles (drafting, planning, extraction, copilot, continuity) across providers.
  - SSRF protection rejecting loopback, cloud metadata, private subnets, CGNAT, and unsafe URI schemes.
  - Fernet encryption for API keys at rest.

---

## Quickstart (Local Development)

Requirements: Python 3.12+ and dependencies in `pyproject.toml`.

```bash
# Set up virtual environment
uv venv .venv --python 3.12
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"  # Windows
# On macOS/Linux, use .venv/bin/python instead.

# Run migrations and setup admin
.venv/Scripts/python.exe manage.py migrate
.venv/Scripts/python.exe manage.py createsuperuser

# Start development server
.venv/Scripts/python.exe manage.py runserver
```

For background asynchronous drafting, start Redis and a Celery worker:
```bash
# In separate terminal:
.venv/Scripts/python.exe -m celery -A config worker -l INFO --pool=solo
```

---

## Verification & Checks

```bash
# Run complete test suite (205 passed, 1 skipped)
.venv/Scripts/python.exe -m pytest -q

# System integrity and migration check
.venv/Scripts/python.exe manage.py check
.venv/Scripts/python.exe manage.py makemigrations --check --dry-run
```

- **`pytest`:** **205 passed, 1 skipped**.
- **`manage.py check`:** **0 issues identified**.
- **`makemigrations --check --dry-run`:** **No pending changes**.

---

## Documentation Links

- [Step-by-Step Usage Guideline](docs/USAGE_GUIDE.md)
- [System Architecture, Subsystems & Diagrams](docs/ARCHITECTURE.md)
- [Product Requirements Document (PRD)](docs/PRD.md)
