# TaleTomo — System Architecture & Conformance Reference

> **Scope:** `D:\projects\novel-maker`, branch `main`, updated December 23, 2026 (WIB). Documents the 10 Django modular apps (`core`, `taxonomy`, `providers`, `planning`, `canon`, `context`, `generation`, `consistency`, `exporting`, `web`), **Manager-Orchestrated Autonomous Agent Studio** (`ManagerAgent`, `ResearcherAgent`, `ArchitectPlannerAgent`, Writer, Editor, `ReaderCriticAgent`, `WorldStewardAgent`), **Manager Final QA sign-off**, decoupled **`manage.py autorun` CLI**, **1-Hop Canon Graph Retrieval (`CanonGraph`)**, **Interactive Prose Co-Pilot**, **Left-Sidebar Studio UI**, **Optional Immersive Reader Mode** with bookmark sync, and security hardening. The [PRD](PRD.md) specifies target design goals; the [README](../README.md) provides quickstart instructions; the [Usage Guide](USAGE_GUIDE.md) covers workflows.

---

## 1. High-Level System Architecture

TaleTomo is a Django 5.1 modular monolith engineered for long-form serialized fiction (1–4,000 chapters, genre-agnostic). Server-rendered templates provide durable URL-addressable navigation inside a fixed 224px left-sidebar shell (plus responsive mobile drawer), enhanced by lightweight Vue/vanilla JS islands for live agent thought polling, steering chat, Co-Pilot diffs, and reader bookmarks.

Asynchronous jobs execute via Celery + Redis with leased row locks and a stale-job reaper; for single-machine local workflows, `CELERY_ALWAYS_EAGER=True` runs tasks in-process, and `manage.py autorun` decouples multi-hundred-chapter autonomous runs from the HTTP server.

```mermaid
flowchart TD
    subgraph Client["Client Studio Shell (224px Fixed Sidebar + Mobile Drawer)"]
        Desk["Writing Desk & Active Novel Switcher"]
        StudioUI["Agent Studio (Thought Stream, Role/Ch Filters, Steer Chat, Sparkline)"]
        EditorUI["Chapter Editor (Beat Checklist, Pinned Notes, Co-Pilot, Sticky Inspector)"]
        ReaderUI["Reader Mode (Studio / Immersive Toggle, TOC Search, Bookmark Sync)"]
        ProvidersUI["AI Providers (CRUD, Rotate Key, Test, Role Routing)"]
    end

    subgraph WebServer["Django Application Server (Port 8088)"]
        StudioViews["studio_views.py (Agent Studio & Auto-Run Endpoints)"]
        Views["views.py (Project, Canon, Editor, Reader, Export, Jobs)"]
        Templates["Templates + prose_filters.py (Safe Inline Markdown)"]
        Router["ProviderGateway (Multi-Model Task Routing & extra_payload)"]
        Assembler["ContextAssembler (Hybrid RRF + 1-Hop CanonGraph & Budget Gating)"]
        CopilotSvc["ProseCoPilotService (Editorial Actions & Word Diffs)"]
        AutoPilot["AutoPilotService (Contract Prep, Advance & Expired Job Reaper)"]
        ExportSvc["ExportService (EPUB, DOCX, WebNovel, Markdown, SHA-256 JSON)"]
    end

    subgraph Agents["Autonomous Multi-Agent Studio (studio_agents.py + agent_helpers.py)"]
        Manager["ManagerAgent (Workflow Dispatch & Final QA Sign-Off)"]
        Researcher["ResearcherAgent (Grounding Briefs & Terminology)"]
        Architect["ArchitectPlannerAgent (Contracts, Titles, Arcs & Thread Nudges)"]
        Writer["GenerationPipeline (Multi-Scene Drafting & Scene Re-Roll)"]
        Editor["EditorRevisionAgent + Continuity / Voice / 4-Gram Guards"]
        Reader["ReaderCriticAgent (1–10 Multi-Axis Scores & Next-Ch Lesson)"]
        Steward["WorldStewardAgent (Story Ledger, Fuzzy Dedup, Relationships)"]
    end

    subgraph Async["Execution, CLI & Storage"]
        CLI["manage.py autorun (Standalone Overnight Runner)"]
        Broker[("Redis Broker & Celery Worker / Beat Reaper")]
        DB[("PostgreSQL 16 (pgvector) / SQLite Fallback")]
        Files["storage/exports & storage/backups (Latest 5 Snapshots)"]
    end

    Client --> StudioViews
    Client --> Views
    StudioViews --> Manager
    CLI --> Manager
    Manager --> Researcher
    Manager --> Architect
    Manager --> Writer
    Manager --> Editor
    Manager --> Reader
    Manager --> Steward
    Manager -->|Final QA veto up to 2x| Editor
    Writer --> Assembler
    Writer --> Router
    Views --> CopilotSvc
    Views --> AutoPilot
    Views --> ExportSvc
    Views --> Templates
    Views --> Broker
    Broker --> Writer
    Assembler --> DB
    StudioViews --> DB
    ExportSvc --> Files
```

---

## 2. Drafting, Context & Two-Phase Canon Lifecycle

TaleTomo enforces strict separation between prose drafts and story canon. Manual workflows require human approval and atomic commits; autonomous Studio mode runs the same atomic `AutoPilotService.auto_advance_chapter` commit path after continuity checks, Reader review, and `ManagerAgent.final_qa()`.

```mermaid
sequenceDiagram
    autonumber
    actor Author
    participant Studio as Studio / Web Controller
    participant Mgr as ManagerAgent
    participant Agents as Researcher / Architect / Writer / Editor / Reader
    participant Assembler as ContextAssembler
    participant DB as Database (AgentLog, DraftArtifact, Canon)

    Author->>Studio: Start Auto-Run (or CLI manage.py autorun)
    Studio->>Mgr: Pre-flight check & decide_workflow()
    Mgr-->>Studio: Ordered specialist pipeline (sanitized)
    Studio->>Agents: ResearcherAgent -> grounding brief injected into contract
    Studio->>Agents: ArchitectPlannerAgent -> concrete beats, scenes & title
    Agents->>Assembler: Assemble Hybrid RRF + 1-Hop CanonGraph Context
    Note over Assembler: Anti-leakage cutoff, voice cards,<br/>Story Ledger, 25-ch Arc Summaries & budget caps
    Assembler-->>Agents: Typed context package + ContextManifest
    Agents->>DB: Persist versioned DraftArtifact & ContinuityFinding records
    Agents->>Agents: 4-gram repetition scan + POV/tense/dialogue audit + word-count directive
    Agents->>Agents: ReaderCriticAgent scores (overall, hook, pacing, payoff)
    Studio->>Mgr: final_qa() executive sign-off
    alt Reader below gate, blockers open, or Manager veto (max 2)
        Mgr-->>Agents: EditorRevisionAgent targeted rewrite
    else Approved or revision cap reached (continues without pausing)
        Studio->>DB: Commit canon atomically, promote entities & update Story Ledger
        Studio->>DB: Every 25 chapters: Arc Summary rollup + JSON backup (keep 5)
    end
```

---

## 3. Core Subsystems & Technical Architecture

### 3.1 Autonomous Multi-Agent Studio (`taletomo/generation/studio_agents.py` & `agent_helpers.py`)
Pure deterministic helpers and Pydantic schemas live in [`taletomo/generation/agent_helpers.py`](../taletomo/generation/agent_helpers.py); orchestration agents and `AutonomousNovelRunner` live in [`taletomo/generation/studio_agents.py`](../taletomo/generation/studio_agents.py):

* **`ManagerAgent` (Showrunner & Final QA):**
  * `sanitize_steps(...)` filters roles against `ALLOWED_AGENT_ROLES`, deduplicates, guarantees `researcher` runs before `architect`/`writer`, and enforces `architect` before `writer`.
  * `decide_workflow(...)` dynamically selects the specialist plan per chapter based on contract state, draft presence, author steering, and pinned chapter notes.
  * `final_qa(...)` evaluates the draft, Reader scores, weaknesses, warnings, repetition flags, and POV/voice drift. Even if Reader meets the threshold (e.g., `8/10`), Manager may reject with an `upgrade_directive` (capped at `manager_vetoes < 2` per chapter) to push quality higher (e.g., `9/10`). Open continuity blockers always prevent sign-off.
* **`ResearcherAgent`:** Generates concise, genre-appropriate grounding briefs (`key_facts`, `terminology`, `avoid_anachronisms`) injected into chapter contracts prior to planning/writing.
* **`ArchitectPlannerAgent`:** Replaces generic titles (`is_generic_chapter_title`) and placeholder objectives with concrete beats and `ScenePlan` records, nudges dormant `PlotThread`s and unreferenced Chekhov's Gun `Item`s back into active arcs, and consumes 25-chapter Arc Summaries.
* **Writer (`GenerationPipeline`):** Executes multi-scene drafting using rolling tail context and `ContextAssembler`, saving versioned `DraftArtifact` rows.
* **`EditorRevisionAgent` + Deterministic Guards (`agent_helpers.py`):**
  * `ContinuityChecker.check_and_persist(...)` for injuries, vitality, world rules, and voice violations.
  * `detect_repeated_phrases(...)` cross-chapter 4-gram repetition scanner (zero LLM cost).
  * `audit_voice_and_pov_drift(...)` narration-only POV/tense/dialogue-ratio checker (zero LLM cost).
  * `compute_word_count_directive(...)` concrete trim/expand instructions when draft length drifts beyond tolerance (`±15%`).
* **`ReaderCriticAgent`:** Scores `overall`, `hook_strength`, `pacing`, and `emotional_payoff` (`1–10`) and forwards `next_chapter_note` lessons into the next chapter.
* **`WorldStewardAgent`:** Maintains the genre-agnostic **Story Ledger** (`date`, `current_arc`, `resources`, `stakes`, `position`, `holdings`, `summary_note`), promotes recurring characters/factions/locations with **alias-aware fuzzy deduplication** (`_normalize_entity_name`, `_is_duplicate_entity`), updates pairwise `CharacterRelationship` tension, and adjusts `wounds_status`.
* **`AutonomousNovelRunner`:**
  * `preflight_check(...)` validates credentials, budgets, and project state before starting.
  * `recover_if_stale(...)` detects runner heartbeats left orphaned by server restarts and pauses safely without losing progress.
  * `cleanup_superseded_findings(...)` resolves stale findings tied to superseded drafts.
  * Supports `max_revisions = 0` (`∞` unlimited retry mode); finite caps log remaining blockers and continue rather than halting unattended runs.
  * `maybe_update_arc_summary(...)` rolls up every 25 chapters into compact long-horizon memory.
  * `maybe_save_backup_snapshot(...)` writes SHA-256 verified JSON backups to `storage/backups/<project_id>/`, retaining the latest 5 files.
  * `revise_existing_chapter(...)` performs retroactive revision into a new `DraftArtifact` version, preserving history for diff comparison.
* **Standalone Overnight CLI ([`taletomo/generation/management/commands/autorun.py`](../taletomo/generation/management/commands/autorun.py)):** Decouples long runs from the web server (`manage.py autorun <project_id> --target --gate --max-revisions --pause-every`), honoring `Ctrl+C` pause signals and pre-flight checks.

### 3.2 Persistent Agent Telemetry & Planning Models (`taletomo/planning/models.py`)
Migrations `0005` through `0009` on `planning` extend `Project`, `Chapter`, and introduce `AgentLog`:
* **`Project` fields:** `auto_run_status`, `auto_run_target_chapter`, `auto_run_current_chapter`, `auto_run_quality_threshold`, `auto_run_max_revisions` (`0–10`, where `0 = ∞`), `auto_run_pause_every`, `auto_run_token_limit`, `auto_run_cost_limit_usd`, `auto_run_stop_requested`, `auto_run_steering_note`, `auto_run_last_feedback`, `auto_run_log`, `auto_run_heartbeat`, `auto_run_error`, `story_ledger`, `last_read_chapter_number`, `last_read_scroll_pct`.
* **`Chapter` field:** `author_notes` (pinned per-chapter steering notes).
* **`AgentLog` model:** Indexed log entries (`project`, `role`, `chapter_number`, `message`, `detail`, `created_at`) powering chapter + role filtering in Agent Studio without scanning monolithic chat blobs.

### 3.3 Dedicated Studio Views & Safe Redirects (`taletomo/web/studio_views.py`)
Extracted from `views.py` (and re-exported for backward compatibility):
* `project_studio` normalizes legacy Story Ledger keys in Python (avoiding Django eager `|default:` lookups on missing keys), computes `_studio_telemetry` (last-20 Reader score sparkline series + total/average `confirmed_tokens`), and renders recent `AgentLog` entries.
* Auto-Run endpoints: `autorun/start/`, `pause/`, `stop/`, `settings/`, `steer/`, `revise-chapter/`, `status/`.
* `_safe_studio_redirect(...)` validates user-supplied `next` POST parameters using `django.utils.http.url_has_allowed_host_and_scheme()` to block open redirects.

### 3.4 Provider Gateway & Reasoning Model Support (`taletomo/providers/adapters.py`)
* **`ProviderConfig.model_profiles` passthrough:** `OpenAICompatibleAdapter` forwards per-model `extra_payload` (e.g., `{"thinking": {"type": "disabled"}}` for reasoning models like `glm-5.3-flash`) and raises explicit errors when responses return empty `content` with `finish_reason == "length"` and `reasoning_content`.
* **SSRF & Redirect Defense:** All 3 `httpx.Client` sites enforce `follow_redirects=False` alongside internal/metadata IP validation.
* **Provider CRUD UI (`/settings/providers/`, `/settings/providers/manage/`):** Add, edit, rotate key, set default, enable/disable, delete, and live test connection with explicit role routing labels.

### 3.5 Hybrid Retrieval & 1-Hop Canon Graph (`taletomo/context/retrieval.py` & `graph.py`)
* Combines sparse lexical scoring and dense embedding cosine similarity via Reciprocal Rank Fusion: $RRF(c) = \frac{1}{60 + r_{\text{sparse}}} + \frac{1}{60 + r_{\text{dense}}}$.
* **`CanonGraph`** propagates decayed 1-hop boosts across `CharacterRelationship`, `Item` (`current_holder`, `current_location`, `plot_thread`), `Faction` (`members`, `alliances`), and `CanonFact.subject` (alias-aware).
* Strict anti-leakage excludes facts with `provenance >= current_chapter` (unless `PLAN_ONLY` / `AUTHOR_NOTE`), restricts `PlotThreadBreadcrumb` entries to `chapter_number < current`, and masks future item destruction.
* Enforces category budgets via `ContextBudgetTracker`.

### 3.6 Multi-Scene Pipeline, Re-Roll & Prose Co-Pilot
* **`GenerationPipeline`** drafts chapters scene-by-scene with rolling context propagation and supports surgical `execute_scene_reroll` with bidirectional sandwich context (~250 words before/after).
* **`ProseCoPilotService`** supports `show_not_tell`, `sensory_immersion`, `punch_up_dialogue`, `intensify_tension`, `expand`, `fix_continuity`, `voice_align`, and `infill_bridge`, rendering word-level `<ins>` / `<del>` diffs with HTML escaping.

### 3.7 Character Design, Voice Guard & Foreshadowing Matrix
* **`Character`** stores `appearance`, `dialogue_style`, `is_alive`, `wounds_status`, and psychological fields.
* **`DialogueVoiceAuditor`** (`taletomo/consistency/voice.py`) flags formality clashes, genre anachronisms, third-person self-reference errors, and terse cadence violations (`FindingCategory.VOICE`).
* **`PlotThread`**, **`PlotThreadBreadcrumb`**, and **`Item.plot_thread`** power dormancy detection (`FindingCategory.PLOT`) and the horizontal matrix view (`/threads/matrix/`).

### 3.8 Reader Mode, Safe Markdown & Auto-Pilot (`taletomo/planning/autopilot.py`, `prose_filters.py`)
* **`AutoPilotService.reap_expired_jobs()`** clears orphaned `generating` jobs whose `lease_expires_at` has passed (or unleased jobs older than 10 minutes), wired into `get_active_job()` and `job_list()`.
* **`taletomo/web/templatetags/prose_filters.py`** (`render_inline_md`) escapes HTML first (`django.utils.html.escape`), then renders safe `<strong>` and `<em>` tags.
* **Reader UI (`chapter_read.html`):** Optional `Immersive` / Studio toggle persisted in `localStorage`, TOC search + `#` jump, server-backed bookmark sync (`chapter_read_bookmark`) with auto-scroll restore, duplicate raw heading suppression, and `Escape` shortcut.

### 3.9 Desktop Studio Shell, Branching & Multi-Format Publishing
* **Left-Sidebar Shell (`base.html`, `context_processors.py`, `styles.css`):** Fixed 224px sidebar sized cleanly for `1280×800` viewports without inner scrolling, active novel switcher dropdown, responsive mobile drawer, `width: auto` main container and `min-width: 0` grid tracks preventing horizontal overflow, sticky scrollable Chapter Editor inspector, collapsed Co-Pilot bar, Beat Checklist, and Pinned Chapter Notes.
* **Timeline Branching (`PlanningService.branch_project`):** Deep-clones Bible, canon, relationships, and history up to a branch point into a parallel project.
* **Rolling Horizon Replanning (`PlanningService.replan_frontier`):** Rewires uncommitted upcoming chapter contracts against newly committed canon.
* **Export & Backup (`ExportService`):** EPUB 3, DOCX, Web Novel HTML, Markdown, and SHA-256 checksummed zero-secret JSON backups (`project_manage(action="duplicate")` restores first to preserve checksum parity, then renames).

### 3.10 Security Hardening Summary
* **Tenant isolation & ownership checks** on every project/chapter/job/studio route (`owner=request.user`).
* **Open-redirect protection:** `_safe_studio_redirect()` checks `url_has_allowed_host_and_scheme()`.
* **SSRF & redirect protection:** Private/metadata IP blocks plus `follow_redirects=False` on all 3 `httpx.Client` calls in `adapters.py`.
* **Encryption & secret redaction (`taletomo/core/crypto.py`):** Fernet (`SecretBox`) encryption at rest, UI masking (`mask_secret`), and `redact_secrets()` matching `sk-...`, Bearer tokens, and dotted provider keys (`[0-9a-f]{24,}\.[A-Za-z0-9_\-]{12,}`).
* **XSS hardening:** HTML escaping in `render_inline_md`, wizard output, Co-Pilot diffs, and Django auto-escaped templates.
* **Backup hygiene:** `storage/backups/` excluded via `.gitignore`; zero secrets stored in JSON snapshots.

---

## 4. Verification Evidence & Quality Gates

Automated checks and tests executed on December 23, 2026 using Python 3.12:

```powershell
.venv/Scripts/python.exe manage.py check
# System check identified no issues (0 silenced).

.venv/Scripts/python.exe manage.py makemigrations --check --dry-run
# No changes detected

.venv/Scripts/python.exe -m pytest -q
# 227 passed, 1 skipped in 60.19s
```

* **Key Test Modules:**
  * `test_studio_agents.py`: `ManagerAgent` orchestration & `Final QA` veto flow, `ResearcherAgent`, `ArchitectPlannerAgent`, `EditorRevisionAgent`, `ReaderCriticAgent`, `WorldStewardAgent`, fuzzy dedup, anti-repetition 4-gram guard, POV/tense drift audit, unlimited revision mode, stale recovery, backups, and retroactive chapter revision.
  * `test_security_boundaries.py`, `test_ssrf.py`, `test_crypto.py`: Tenant isolation, open-redirect prevention, SSRF defense, Fernet encryption, and dotted-key redaction.
  * `test_ui_refresh.py`: Studio shell navigation, `styles.css?v=studio-` cache-busting, signed-out isolation, and workbench controls.
  * `test_character_design_and_tracking.py` & `test_dialogue_voice_and_stylometry.py`: Cast profiles, voice injection, relationships, and stylometry auditing.
  * `test_foreshadowing_and_chekhov_guns.py`, `test_graph_retrieval.py`, `test_hybrid_retrieval.py`, `test_anti_leakage.py`: `CanonGraph`, RRF, breadcrumbs, dormancy telemetry, and temporal anti-leakage.
  * `test_reader_mode_autopilot.py`, `test_scene_studio_and_infill.py`, `test_prose_copilot.py`, `test_story_branching.py`, `test_export_restore.py`, `test_rich_export.py`.
