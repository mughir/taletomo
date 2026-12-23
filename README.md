# TaleTomo — AI Web-Novel Maker

**Grow a premise into an epic world.** TaleTomo is a server-rendered Django writing studio for planning, drafting, orchestrating, and governing long-form serialized fiction — across any genre, from short stories to 4,000-chapter epics.

> **Status (December 23, 2026):** Full modular-monolith architecture with 10 Django apps, a **Manager-Orchestrated Autonomous Agent Studio** (`ManagerAgent` → `ResearcherAgent` → `ArchitectPlannerAgent` → Writer → Editor → `ReaderCriticAgent` → `WorldStewardAgent`), **Manager Final QA sign-off**, fixed **left-sidebar desktop studio UI** with active-novel switcher, **1-Hop Canon Graph Retrieval (`CanonGraph`)**, **Interactive Prose Co-Pilot**, **Optional Immersive Reader Mode** with server-backed bookmarks, and standalone **`manage.py autorun` CLI**. Test suite: **227 passed, 1 skipped** (`pytest`). See [System Architecture & Conformance Reference](docs/ARCHITECTURE.md).

---

## Screenshots

### Writing Desk & Left-Sidebar Studio Shell
![TaleTomo Writing Desk](docs/screenshots/writing-desk.png)

### Autonomous Agent Studio (Manager, Researcher, Architect, Writer, Editor, Reader)
![TaleTomo Agent Studio](docs/screenshots/agent-studio.png)

### Chapter Editor Workbench (Beat Checklist, Pinned Notes, Co-Pilot, Sticky Inspector)
![TaleTomo Chapter Editor](docs/screenshots/chapter-editor.png)

### Reader Mode (Optional Immersive Toggle, TOC Search & Bookmark Sync)
![TaleTomo Reader Mode](docs/screenshots/reader-mode.png)

---

## Architecture Overview

```mermaid
flowchart TD
    subgraph UI["Studio Shell (Fixed Left Sidebar + Responsive Mobile Drawer)"]
        Desk["Writing Desk & Novel Switcher"]
        StudioUI["Agent Studio (Thought Stream, Filters, Live Steer, Sparkline)"]
        EditorUI["Chapter Editor (Beat Checklist, Pinned Notes, Co-Pilot, Zen)"]
        ReaderUI["Reader Mode (Studio / Immersive Toggle, TOC Search, Bookmarks)"]
    end

    subgraph Agents["Manager-Orchestrated Multi-Agent Studio"]
        Manager["ManagerAgent (Workflow Dispatch & Final QA Sign-Off)"]
        Researcher["ResearcherAgent (Grounding Briefs & Terminology)"]
        Architect["ArchitectPlannerAgent (Contracts, Arcs & Dormant Thread Nudges)"]
        Writer["GenerationPipeline (Multi-Scene Drafting & Scene Re-Roll)"]
        Editor["EditorRevisionAgent + Continuity / Voice / Repetition Guards"]
        Reader["ReaderCriticAgent (Score 1–10, Pacing, Hook & Next-Ch Lesson)"]
        Steward["WorldStewardAgent (Story Ledger, Entity Promotion, Relationships)"]
    end

    subgraph Infra["Persistence, Safety & Execution"]
        Context["ContextAssembler (Hybrid RRF + 1-Hop CanonGraph)"]
        CLI["manage.py autorun (Decoupled Overnight Runner)"]
        Worker["Celery Worker + Beat (Redis Broker, Leases & Reaper)"]
        DB[("PostgreSQL 16 (pgvector) / SQLite Fallback")]
    end

    UI --> Agents
    Agents --> Context
    Agents --> Infra
```

---

## Core Capabilities

- **Manager-Orchestrated Autonomous Agent Studio (`/projects/<id>/studio/`):**
  - **`ManagerAgent` (Showrunner):** runs first on every chapter, chooses the specialist order (`researcher`, `architect`, `writer`, `editor`, `reader`, `steward`), enforces safe pipeline invariants, and runs **Final QA** sign-off (can push back even when Reader hits the target score — e.g. `8/10 → 9/10` — capped safely at 2 vetoes).
  - **`ResearcherAgent`:** produces concise, genre-appropriate grounding briefs (`key_facts`, `terminology`, `avoid_anachronisms`) injected into chapter contracts before planning/writing.
  - **`ArchitectPlannerAgent`:** replaces placeholder beats with concrete objectives, scenes, and titles; nudges dormant `PlotThread`s and unused Chekhov's Guns back into the arc; receives long-horizon 25-chapter Arc Summaries.
  - **Writer (`GenerationPipeline`):** composite multi-scene drafting with rolling context, `ContextAssembler` (Hybrid RRF + 1-Hop `CanonGraph`), and strict anti-leakage.
  - **Editor (`EditorRevisionAgent` + Deterministic Guards):** continuity audit, **anti-repetition 4-gram scanner**, **POV/tense/dialogue-ratio drift auditor**, and **word-count trim/expand directives**.
  - **`ReaderCriticAgent`:** scores `overall`, `hook_strength`, `pacing`, and `emotional_payoff` (`1–10`) and carries lessons forward into the next chapter.
  - **`WorldStewardAgent`:** maintains the genre-agnostic **Story Ledger** (`date`, `current_arc`, `resources`, `stakes`, `position`, `holdings`), auto-promotes recurring entities with **alias-aware fuzzy deduplication**, evolves pairwise `CharacterRelationship` tension, and updates `wounds_status`.
- **Live Controls & Full Author Agency:**
  - Persistent indexed **`AgentLog`** thought history filterable by **chapter** and **agent role** (`Mgr`, `Rsrch`, `Arch`, `Writer`, `Editor`, `Reader`, `Author`, `Sys`).
  - Mid-run **live steering chat** (`Ctrl+Enter`) and **pinned per-chapter author notes**.
  - **Auto-Run guardrails:** `Start / Pause / Stop`, `Max revisions (0 = ∞)`, `Pause every N`, **Token cap**, **Cost cap (\$)**, pre-flight credential/budget validation, stale-thread recovery, and **automatic JSON backup snapshots** every 25 chapters.
  - **Retroactive chapter revision (`Unlock & Revise Chapter`):** revises earlier chapters into new `DraftArtifact` versions while preserving full version history for diffing.
  - **Quality Sparkline & Live Token Telemetry** in the Studio header & Ledger tab.
- **Compact Desktop Studio UI:**
  - Fixed 224px left sidebar fitting all workspace & project links cleanly at `1280×800` with an **Active novel switcher** dropdown (`●` live run indicator) and mobile slide-out drawer.
  - Compact **Chapter Editor** with sticky scrollable Story Inspector, collapsed Prose Co-Pilot bar, live **Beat Checklist**, **Pinned Chapter Note**, and `Ctrl+S` / `Escape` shortcuts.
  - **Reader Mode** with **optional Immersive toggle** (default Studio Mode matching the app palette, persisted in `localStorage`), live **TOC search & `#` jump**, markdown inline formatting, and **server-backed reading bookmarks** with auto-scroll restore and `Continue Ch X` buttons.
- **Worldbuilding, Branching & Multi-Format Export:**
  - 5-step **Worldbuilding Wizard**, **Dramatis Personae & Voice Profiles**, **Foreshadowing Matrix**, **What-If Timeline Branching**, **Rolling Horizon Replanning**.
  - Export to **EPUB 3**, **DOCX**, **Web-Novel HTML**, **Markdown**, and **SHA-256 checksummed zero-secret JSON Backup/Restore**.
  - Project management: **Archive / Unarchive**, **Duplicate**, and soft **Delete**.
- **Multi-Model Routing & Security:**
  - Full provider management (`/settings/providers/`): Add, **Edit**, **Rotate Key**, **Set Default**, **Enable/Disable**, **Delete**, and **Test connection**, with explicit agent role routing labels and reasoning-model `extra_payload` support (e.g. Z.ai `glm-5.3-flash` with `{"thinking": {"type": "disabled"}}`).
  - Hardened against SSRF (`follow_redirects=False` + internal/metadata IP blocking), open redirects (`url_has_allowed_host_and_scheme`), XSS (`html.escape` on diffs/markdown/logs), Fernet encryption at rest, and secret redaction (including `sk-...`, Bearer tokens, and dotted provider keys).

---

## Quickstart (Local Development)

Requirements: Python 3.12+ and dependencies in `pyproject.toml`.

```powershell
# Set up virtual environment
uv venv .venv --python 3.12
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"

# Run migrations and create an admin/author user
.venv/Scripts/python.exe manage.py migrate
.venv/Scripts/python.exe manage.py createsuperuser

# Start local dev server (SQLite + in-process tasks)
$env:CELERY_ALWAYS_EAGER="True"
.venv/Scripts/python.exe manage.py runserver 127.0.0.1:8088 --noreload
```

*(Use `--noreload` during long browser-triggered Auto-Runs so code changes don't restart the in-memory thread. For rock-solid overnight 800-chapter runs decoupled from the web server, use the standalone CLI:)*

```powershell
.venv/Scripts/python.exe manage.py autorun <project_id> --target 800 --gate 8 --max-revisions 0 --pause-every 0
```

For full async Redis/Celery execution:
```powershell
docker compose up --build
# or locally with Redis running:
.venv/Scripts/python.exe -m celery -A config worker -l INFO --pool=solo
```

---

## Verification & Checks

```powershell
.venv/Scripts/python.exe manage.py check
.venv/Scripts/python.exe manage.py makemigrations --check --dry-run
.venv/Scripts/python.exe -m pytest -q
```

---

## Documentation

- [Step-by-Step Usage Guideline](docs/USAGE_GUIDE.md)
- [System Architecture & Conformance Reference](docs/ARCHITECTURE.md)
- [Product Requirements Document (PRD)](docs/PRD.md)
