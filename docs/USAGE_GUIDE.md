# TaleTomo — Step-by-Step Usage Guideline

Welcome to **TaleTomo**, an AI-powered long-form novel writing studio and continuity governance platform for any genre. This guide walks through setting up the studio, connecting AI providers, running the **Manager-Orchestrated Autonomous Agent Studio**, editing drafts, inspecting continuity, reading, and publishing.

---

## Table of Contents
1. [Initial Setup & Starting the Services](#1-initial-setup--starting-the-services)
2. [AI Provider Configuration & Style Settings](#2-ai-provider-configuration--style-settings)
3. [Creating & Managing Novels](#3-creating--managing-novels)
4. [Navigating the Left-Sidebar Studio Shell](#4-navigating-the-left-sidebar-studio-shell)
5. [Story Bible, Dramatis Personae & Worldbuilding](#5-story-bible-dramatis-personae--worldbuilding)
6. [Autonomous Agent Studio & Overnight CLI](#6-autonomous-agent-studio--overnight-cli)
7. [Manual Chapter Planning & Scene Drafting](#7-manual-chapter-planning--scene-drafting)
8. [Chapter Editor Workbench & Prose Co-Pilot](#8-chapter-editor-workbench--prose-co-pilot)
9. [Continuity Audits & Two-Phase Canon Commit](#9-continuity-audits--two-phase-canon-commit)
10. [Dynamic Replanning & "What-If" Timeline Branching](#10-dynamic-replanning--what-if-timeline-branching)
11. [Reader Mode & Bookmark Sync](#11-reader-mode--bookmark-sync)
12. [Multi-Format Publishing & Backup Restore](#12-multi-format-publishing--backup-restore)

---

## 1. Initial Setup & Starting the Services

### 1.1 Environment Setup
Requirements: Python 3.12+ and dependencies declared in `pyproject.toml`.

```powershell
# Create and activate virtual environment
uv venv .venv --python 3.12
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"

# Run database migrations
.venv/Scripts/python.exe manage.py migrate
```

### 1.2 First-Run Account Setup
- **Via Browser:** Start the server and open `http://127.0.0.1:8088/setup/` to create the initial author/admin account.
- **Via CLI:**
  ```powershell
  .venv/Scripts/python.exe manage.py createsuperuser
  ```

### 1.3 Launching the Application

#### Option A — Local Development (SQLite + In-Process Execution)
```powershell
$env:CELERY_ALWAYS_EAGER="True"
.venv/Scripts/python.exe manage.py runserver 127.0.0.1:8088 --noreload
```
Open `http://127.0.0.1:8088/`. Using `--noreload` prevents file saves from restarting an active in-memory Auto-Run thread.

#### Option B — Decoupled Overnight Auto-Run CLI
For long autonomous sessions (for example, multi-hundred-chapter runs) decoupled from the web server:
```powershell
.venv/Scripts/python.exe manage.py autorun <project_id> --target 800 --gate 8 --max-revisions 0 --pause-every 0
```
Press `Ctrl+C` to pause cleanly at a safe boundary.

#### Option C — Full Async Stack (PostgreSQL / Redis / Celery / Docker)
```powershell
docker compose up --build
```
Or run Redis + Celery locally (use `--pool=solo` on Windows):
```powershell
docker run -p 6379:6379 redis:7-alpine
.venv/Scripts/python.exe -m celery -A config worker -l INFO --pool=solo
.venv/Scripts/python.exe manage.py runserver 127.0.0.1:8088
```

---

## 2. AI Provider Configuration & Style Settings

### 2.1 Manage AI Providers (`/settings/providers/`)
Open **AI providers** in the left sidebar to configure OpenAI-compatible, Anthropic, Google Gemini, Groq, or local endpoints (such as Ollama).

- **Full Lifecycle Controls:** Add, **Edit**, **Rotate Key**, **Set Default**, **Enable/Disable**, **Delete**, and **Test connection**.
- **Security:** API keys are encrypted at rest with Fernet (`SecretBox`), masked in the UI, redacted in logs (including `sk-...`, Bearer tokens, and dotted provider keys), and protected by SSRF filtering with outbound redirects disabled (`follow_redirects=False`).
- **Task / Agent Role Routing:** Assign specialized models per task slot:
  - **Planning** (`ManagerAgent`, `ResearcherAgent`, `ArchitectPlannerAgent`, Replanning)
  - **Drafting** (Writer / `GenerationPipeline`)
  - **Editing / Continuity / Canon Extraction** (Editor, `ContinuityChecker`, `ReaderCriticAgent`, `WorldStewardAgent`)
  - **Prose Co-Pilot** (low-latency interactive edits)
  - **Embeddings** (optional dense retrieval vectors)
- **Reasoning-Model `extra_payload`:** For OpenAI-compatible providers whose models spend token budgets on internal reasoning chains (for example, models that support `{"thinking": {"type": "disabled"}}`), configure `model_profiles["<model-name>"]["extra_payload"]` so completion calls return prose instead of exhausting `max_tokens` on reasoning tokens.

### 2.2 Style & Tone Dictionary (`/settings/dictionary/`)
Define reusable stylistic preferences across projects:
- **Banned words / clichés** to steer prose away from repetitive phrasing.
- **Preferred vocabulary & idioms** matched to your genre and tone.
- **Pacing and narrative voice guidelines** applied during drafting and revision.

---

## 3. Creating & Managing Novels

### 3.1 Start a New Novel
- **Quick Foundation Form (`/projects/new/`):** Enter Title, Premise, Genre, Tone, POV, Tense, Target Chapters (1–4,000), Words per Chapter, and Language.
- **5-Step Worldbuilding Wizard (`/projects/wizard/`):** Generates a scaffolded project interactively:
  1. Premise & Genre
  2. World Setting & Rules/Systems
  3. Factions & Power Balance
  4. AI Cast Proposal
  5. Story Spine & Volume Milestones

### 3.2 Novel Lifecycle Actions
On **Overview** (`/projects/<id>/`), manage existing novels with:
- **Archive / Unarchive** (moves finished or paused drafts out of active lists without deleting data)
- **Duplicate** (creates a verified full clone via checksummed JSON snapshot, then assigns a new title and slug)
- **Delete** (soft removal with confirmation)

---

## 4. Navigating the Left-Sidebar Studio Shell

Authenticated pages use a fixed **224px left sidebar** (collapsing into a slide-out drawer on narrow screens):
- **Active novel switcher:** Dropdown at the top of the sidebar to jump directly between novels without returning to the Writing Desk. Live running projects display a status indicator.
- **Workspace links:** Writing desk, My novels, Draft activity, AI providers, Style dictionary.
- **Novel links:** Overview, **Agent Studio**, Read Novel, Outline, Bible, Characters, Plot Threads, Locations, Factions, World Rules, Timeline, Versions, Export & Backup.

---

## 5. Story Bible, Dramatis Personae & Worldbuilding

- **Bible (`/projects/<id>/bible/`):** High-level setting, premise, style notes, and tone rules.
- **Characters (`/projects/<id>/characters/`):** Maintain appearance, psychology, **dialogue style / voice profile**, vitality (`is_alive`), and active `wounds_status`.
- **Interpersonal Relationship Matrix:** Link character pairs with dynamic states (`friendly`, `hostile`, `tense`, `neutral`, `complex`) and context notes. `ContextAssembler` injects relevant relationship tension and expands 1-hop graph neighbors automatically.
- **Locations, Factions & World Rules:** Structured lore enforced by `ContinuityChecker`.
- **Plot Threads & Foreshadowing Matrix (`/projects/<id>/threads/`, `/threads/matrix/`):** Track setup chapter, payoff chapter, dormancy thresholds, breadcrumbs (`clue`, `progression`, `twist`, `payoff`), and linked Chekhov's Gun `Item` records.

---

## 6. Autonomous Agent Studio & Overnight CLI

Open **Agent Studio** (`/projects/<id>/studio/`) to run and supervise TaleTomo's multi-agent pipeline for any novel and genre.

### 6.1 How the Agent Team Operates
Each chapter cycle is coordinated by **ManagerAgent (Showrunner)**:
1. **`ManagerAgent` (`Mgr`):** Plans which specialists run and in what order, respecting safe invariants (research before architecture, architecture before writing).
2. **`ResearcherAgent` (`Rsrch`):** Generates a concise grounding brief (`key_facts`, `terminology`, `avoid_anachronisms`) injected into the chapter contract.
3. **`ArchitectPlannerAgent` (`Arch`):** Replaces placeholder outlines with concrete objectives, scenes, and titles; pulls dormant plot threads and unused items back into play; reads 25-chapter rolling Arc Summaries for long-horizon coherence.
4. **Writer (`Writer`):** Runs `GenerationPipeline` with Hybrid RRF + 1-Hop `CanonGraph` retrieval and strict anti-leakage.
5. **Editor (`Editor`):** Runs `ContinuityChecker`, **cross-chapter 4-gram anti-repetition detection**, **POV/tense/dialogue-ratio drift auditing**, and **word-count trim/expand directives**, then revises prose via `EditorRevisionAgent`.
6. **`ReaderCriticAgent` (`Reader`):** Scores `overall`, `hook_strength`, `pacing`, and `emotional_payoff` (`1–10`) and leaves a lesson carried forward into the next chapter.
7. **`ManagerAgent` Final QA:** Performs executive sign-off. Even when Reader meets the configured gate (for example, `8/10`), Manager can push back up to **2 vetoes** with a targeted upgrade directive (for example, pushing toward `9/10`).
8. **`WorldStewardAgent` (`Sys`):** Updates the genre-agnostic **Story Ledger** (`date`, `current_arc`, `resources`, `stakes`, `position`, `holdings`), promotes recurring entities with **alias-aware fuzzy deduplication**, updates pairwise relationship tension and character wounds, and triggers automatic 25-chapter Arc Summaries and JSON backup snapshots (retaining the latest 5).

### 6.2 Controls, Filters & Telemetry
- **Start / Pause / Stop:** Adjust `Target chapter`, `Quality gate (1–10)`, **`Max revisions (0 = ∞)`** (unlimited retries until the gate passes; finite caps continue instead of pausing when reached), `Pause every N`, **Token cap**, and **Cost cap ($)**.
- **Pre-Flight Check & Recovery:** Validates provider credentials and budget before starting; stale threads interrupted by server restarts pause safely with a clear notice so you can resume.
- **Thought Stream (`AgentLog`):** Persistent, indexed per-chapter thought log filterable by **chapter** and **role** (`All`, `Mgr`, `Rsrch`, `Arch`, `Writer`, `Editor`, `Reader`, `Author`, `Sys`).
- **Live Steering Chat (`Ctrl+Enter`):** Send mid-run direction from the bottom input box to guide upcoming revisions and chapters.
- **Inspector Tabs (`Ledger`, `Direction`, `Revise Ch`, `Links`):**
  - **Ledger:** Displays the live Story Ledger, **Quality sparkline** (last 20 chapters), and **total/average token telemetry**.
  - **Direction:** Configure global steering instructions, caps, and thresholds.
  - **Revise Ch:** Run **Unlock & Revise Chapter** retroactively on an earlier chapter, creating a new versioned `DraftArtifact` while keeping previous versions intact for diffing.
  - **Links:** Quick jumps to Outline, Characters, Threads, Versions, Reader, and Export.

---

## 7. Manual Chapter Planning & Scene Drafting

1. Open **Outline** (`/projects/<id>/outline/`) or **Timeline** (`/projects/<id>/timeline/`).
2. Select a chapter and click **Plan** (`/projects/<id>/chapters/<id>/plan/`).
3. Define the **Chapter Contract** (POV, goal, conflict, required beats, prohibited outcomes, target word count) and optional sequential **`ScenePlan`** items.
4. Click **Generate Draft** (`/projects/<id>/chapters/<id>/generate/`) or track execution on **Draft activity** (`/jobs/`).
5. To replace a single weak scene without regenerating the entire chapter, trigger **Scene Re-Roll** (`/projects/<id>/chapters/<id>/scenes/<scene_order>/reroll/`).

---

## 8. Chapter Editor Workbench & Prose Co-Pilot

Open any chapter at `/projects/<id>/chapters/<id>/edit/`:
- **Three-Column Workbench:**
  - **Left Rail:** Chapter navigation, **Draft History** (versioned drafts with `Diff` links), **Pinned Chapter Note** (saved via `/notes/` and fed to agents), and interactive **Beat Checklist**.
  - **Center Manuscript:** Live word counter, **Zen Focus**, **`Ctrl+S`** quick save, and a collapsible **Prose Co-Pilot** bar.
  - **Right Sticky Inspector:** Scrollable `Checks`, `Context`, and `Notes` tabs pinned cleanly beside the editor.
- **Prose Co-Pilot Directives:** Highlight text and choose `show_not_tell`, `sensory_immersion`, `punch_up_dialogue`, `intensify_tension`, `expand`, `fix_continuity`, `voice_align`, or `infill_bridge`. Review the HTML word-level `<ins>` / `<del>` diff before applying.
- **Shortcuts:** `Ctrl+S` saves the draft; `Escape` exits Zen Focus or closes overlays.

---

## 9. Continuity Audits & Two-Phase Canon Commit

TaleTomo separates draft prose from canonical world state:
1. **Continuity Audit (`/projects/<id>/chapters/<id>/continuity/`):** Review flagged wounds, vitality violations, world-rule contradictions, dialogue voice clashes, and dormant plot threads. Dismiss intentional choices or revise via Co-Pilot/Editor.
2. **Canon Review (`/projects/<id>/chapters/<id>/canon/`):** Run **Extract Proposed Canon** to generate inert entity/fact/thread proposals. Approve valid changes, reject hallucinations, then click **Commit Canon & Lock Chapter** (`/commit-canon/`) to apply updates atomically.

---

## 10. Dynamic Replanning & "What-If" Timeline Branching

- **Rolling Horizon Replanning (`/projects/<id>/replan/`):** Updates uncommitted upcoming chapter contracts to reflect newly committed injuries, facts, and plot-thread shifts.
- **Timeline Branching (`/projects/<id>/branch/`):** Clones the Story Bible, cast, relationships, world rules, and drafts up to a chosen branch chapter into a separate parallel project, clearing and replanning future chapters without mutating the original timeline.

---

## 11. Reader Mode & Bookmark Sync

Open **Read Novel** (`/projects/<id>/read/` or `/projects/<id>/chapters/<id>/read/`):
- **Studio vs. Immersive Mode:** Defaults to Studio Mode (keeping the left sidebar visible in the matching palette). Toggle **Immersive** to hide the sidebar for full-bleed reading (preference persisted in `localStorage`).
- **Typography & Controls:** Font/theme selector (`Aa`), **Fullscreen**, chapter navigation arrows, **Edit**, and `Escape` to exit overlays/modes.
- **TOC Search & `#` Jump:** Open **Contents** to filter chapters by title or jump straight to a chapter number.
- **Server-Backed Bookmarks & Auto-Scroll Restore:** Reading progress (`last_read_chapter_number`, `last_read_scroll_pct`) syncs via `/bookmark/`, restoring scroll position and powering **Continue Ch X** buttons on the Writing Desk.
- **Safe Inline Markdown:** `*italic*` and `**bold**` markers render cleanly via escaped template filters while suppressing duplicate raw heading lines.

---

## 12. Multi-Format Publishing & Backup Restore

Open **Export & Backup** (`/projects/<id>/export/`):
- **EPUB 3** (`/export/epub/`): Ready-to-read eBook package with navigation and styled chapters.
- **DOCX** (`/export/docx/`): Formatted manuscript document.
- **Web Novel HTML** (`/export/webnovel/`): Self-contained interactive reader with light/dark theme toggle.
- **Markdown** (`/export/markdown/`): Plain-text archive.
- **JSON Backup & Restore** (`/export/json/`, `/projects/restore/`): Zero-secret snapshot verified by SHA-256 manifest checksum. Autonomous runs also store rotating snapshots under `storage/backups/<project_id>/` (latest 5 kept, excluded from Git).

---

## Quick Route Reference

| Purpose | URL Pattern |
| :--- | :--- |
| Writing Desk | `/` |
| AI Providers | `/settings/providers/` |
| Style Dictionary | `/settings/dictionary/` |
| Worldbuilding Wizard | `/projects/wizard/` |
| Autonomous Agent Studio | `/projects/<id>/studio/` |
| Outline / Planning | `/projects/<id>/outline/` |
| Chapter Editor Workbench | `/projects/<id>/chapters/<id>/edit/` |
| Continuity Audit | `/projects/<id>/chapters/<id>/continuity/` |
| Canon Review & Commit | `/projects/<id>/chapters/<id>/canon/` |
| Reader Mode | `/projects/<id>/read/` |
| Draft Activity / Jobs | `/jobs/` |
| Export & Backup | `/projects/<id>/export/` |
