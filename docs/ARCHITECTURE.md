# TaleTomo — System Architecture & Conformance Reference

> **Scope:** `D:\projects\novel-maker`, branch `main`, verified as of December 1, 2026 (WIB). Incorporates the 10 Django modular apps (`core`, `taxonomy`, `providers`, `planning`, `canon`, `context`, `generation`, `consistency`, `exporting`, `web`), 1-Hop Canon Graph Retrieval (`CanonGraph`), Interactive Prose Co-Pilot, Dialogue Voice Guard, Foreshadowing Matrix, Modular Scene Re-Roll, and Distraction-Free Reader Mode with Auto-Pilot. This document serves as the authoritative technical reference for TaleTomo's components, data flows, and invariants. The [PRD](PRD.md) specifies target design goals. The [README](../README.md) provides quickstart instructions.

---

## 1. High-Level System Architecture

TaleTomo is a Django 5.1 modular monolith engineered for long-form fiction planning, drafting, and continuity governance. The frontend combines server-rendered Django templates with reactive Vue islands for real-time draft generation polling, interactive drawer editing, and in-editor Prose Co-Pilot assistance.

The backend leverages Celery workers with a Redis broker, managed row leases with active heartbeats to prevent double-generation, and an asynchronous stale-job reaper daemon.

```mermaid
flowchart TD
    subgraph Client["Client Interface"]
        UI["Web Browser (Django Templates + Vue Islands)"]
        CoPilotUI["Interactive Prose Co-Pilot & Zen Editor"]
        ReaderUI["Distraction-Free Reader Mode"]
        WizardUI["Interactive Worldbuilding Wizard"]
        CharUI["Dramatis Personae & Foreshadowing Matrix"]
    end

    subgraph WebServer["Django Application Server (Port 8088)"]
        Views["Web Controllers & API Endpoints"]
        Auth["Django Session & Ownership Auth"]
        Router["Multi-Model Task Router (ProviderGateway)"]
        Assembler["ContextAssembler (Hybrid RRF + 1-Hop CanonGraph & Budget Gating)"]
        CopilotSvc["ProseCoPilotService (Editorial Actions & Word Diffs)"]
        AutoPilot["AutoPilotService (Hands-Off Reader Progression)"]
        ExportSvc["ExportService (EPUB, DOCX, WebNovel, JSON)"]
    end

    subgraph AsyncWorker["Background Execution (Celery & Redis)"]
        Broker[("Redis Broker & Result Backend")]
        Worker["Celery Worker Node"]
        Beat["Celery Beat Scheduler (60s Reaper)"]
        Pipeline["GenerationPipeline (Multi-Scene Drafting & Scene Re-Roll)"]
        Heartbeat["LeaseHeartbeat Daemon Thread"]
        Continuity["ContinuityChecker & DialogueVoiceAuditor"]
        Extractor["CanonExtractionService (Structured Entity Proposals)"]
    end

    subgraph Storage["Persistent Storage"]
        DB[("PostgreSQL 16 (pgvector) / SQLite Fallback")]
        Exports["storage/exports Directory"]
    end

    UI --> Views
    CoPilotUI --> CopilotSvc
    ReaderUI --> AutoPilot
    WizardUI --> Views
    CharUI --> Views
    AutoPilot --> Views
    Views --> Auth
    Views --> DB
    Views -->|on_commit dispatch| Broker
    Broker --> Worker
    Beat -->|reap_stale_jobs| Broker
    Worker --> Pipeline
    Pipeline --> Heartbeat
    Heartbeat -->|renew lease| DB
    Pipeline --> Assembler
    Assembler --> DB
    Pipeline --> Router
    Router --> ExtLLM["External LLM Provider (SSRF-Guarded)"]
    Pipeline --> Continuity
    Continuity --> DB
    Pipeline --> Extractor
    Extractor --> DB
    Views --> ExportSvc
    ExportSvc --> Exports
```

---

## 2. Drafting, Context & Two-Phase Canon Lifecycle

TaleTomo enforces a strict two-phase separation of concerns: generating prose draft artifacts does not silently mutate story canon. Canon mutations require explicit human-in-the-loop review and atomic commits.

```mermaid
sequenceDiagram
    autonumber
    actor Author
    participant Web as Django Web Server
    participant Celery as Celery Worker
    participant Assembler as ContextAssembler
    participant Provider as ProviderGateway
    participant Checker as ContinuityChecker
    participant Extractor as CanonExtractor
    participant DB as Database

    Author->>Web: Request Chapter / Scene Generation
    Web->>DB: Create GenerationJob & Acquire Row Lease (90s)
    Web->>Celery: Dispatch generate_chapter_task
    Celery->>Assembler: Assemble Typed Context (Contract + Bible + Style + Canon)
    Note over Assembler: Hybrid Dense + Sparse RRF Ranking & 1-Hop CanonGraph Expansion<br/>Token Budget Allocation & Anti-Leakage Filtering
    Assembler->>DB: Persist ContextManifest (SHA-256 Checksum)
    Celery->>Provider: Stream Scene Prompts with Word Targets
    Provider-->>Celery: Generated Prose Content
    Celery->>DB: Save DraftArtifact (Versioned Lineage)
    Celery->>Checker: Run Continuity Audit (Wounds, Vitality, Rules)
    Checker->>DB: Persist ContinuityFinding Records
    Celery->>Extractor: Extract Proposed Story Updates
    Extractor->>DB: Queue ProposedCanonItem Records (Inert)
    Celery-->>Author: Push Notification: Draft Ready for Review

    Author->>Web: Review Draft Prose & Proposed Canon Items
    Author->>Web: Approve / Reject Individual Proposals
    Author->>Web: Commit Chapter Canon (Phase 2)
    Note over Web,DB: Atomic Transaction:<br/>Confirm Facts, Advance Threads, Update Cast Wounds,<br/>Advance Branch Head, Lock Chapter
    Web-->>Author: Chapter Locked & Canon State Committed
```

---

## 3. Core Subsystems & Technical Architecture

### 3.1 Character Design, Voice Profiling & Relationship Matrix
The cast subsystem ([`taletomo/canon/models.py`](file:///D:/projects/novel-maker/taletomo/canon/models.py)) models characters with narrative, psychological, and physical depth:
* **Visual & Presence Design:** `appearance` defines distinctive clothing, hair, scars, and physical presence.
* **Distinct Dialogue & Speech Voice:** `dialogue_style` defines cadence, dialect, vocabulary level, and spoken idioms. Automatically injected into [`ContextAssembler`](file:///D:/projects/novel-maker/taletomo/context/retrieval.py) and [`ProseCoPilotService`](file:///D:/projects/novel-maker/taletomo/generation/copilot.py) under `CHARACTER VOICE GUIDELINES`.
* **Dialogue Voice Guard & Stylometry ([`taletomo/consistency/voice.py`](file:///D:/projects/novel-maker/taletomo/consistency/voice.py)):** [`DialogueExtractor`](file:///D:/projects/novel-maker/taletomo/consistency/voice.py#L85) attributes quoted dialogue turns to scene characters, and [`DialogueVoiceAuditor`](file:///D:/projects/novel-maker/taletomo/consistency/voice.py#L186) audits formality clashes, modern anachronisms in fantasy/historical genres, third-person self-reference violations, and terse/laconic cadence limits, emitting `FindingCategory.VOICE` findings during continuity checks.
* **Vitality & Physical Wounds:** Tracks alive vs. deceased status (`is_alive`) and physical impairments (`wounds_status`). The continuity engine flags drafted actions violating active impairments.
* **Interpersonal Relationship Matrix (`CharacterRelationship`):** Pairwise interpersonal connections with dynamic social tension states (`friendly`, `hostile`, `tense`, `neutral`, `complex`). Connected characters receive 1-hop graph boosts in `ContextAssembler` even when only one endpoint appears in the chapter contract, and relationships touching any included character are injected (prioritizing pairs where both endpoints are present and higher-tension dynamics).
* **Cast Presence & POV Tracking:** Aggregates real-time presence across chapter contracts, scene breakdowns (`ScenePlan.characters`), and perspective assignments (`Chapter.pov_character_name`).

```mermaid
flowchart LR
    subgraph CharacterModel["Character Record"]
        Identity["Identity (Name, Aliases, Role)"]
        Psych["Psychology (Goals, Internal Need, Beliefs)"]
        Physical["Physical (Appearance, Wounds, Vitality)"]
        Voice["Voice Profile (Dialogue Style)"]
    end

    subgraph Dynamics["Interpersonal Matrix"]
        Rel["CharacterRelationship<br/>(Source ➔ Type ➔ Target)"]
        Status["Dynamic Status<br/>(Friendly / Hostile / Tense / Complex)"]
    end

    subgraph Runtime["Runtime Ingestion"]
        CA["ContextAssembler<br/>(Prompt State Injection)"]
        CoPilot["Prose Co-Pilot<br/>(Voice Guideline Guard)"]
        CC["ContinuityChecker<br/>(Injury & Mortality Audit)"]
        CE["CanonExtractor<br/>(Post-Draft State Evolution)"]
    end

    CharacterModel --> Rel
    Dynamics --> CA
    CharacterModel --> CA
    Voice --> CoPilot
    Physical --> CC
    CE -->|propose updates| CharacterModel
```

### 3.2 Hybrid Retrieval, 1-Hop Canon Graph & Reciprocal Rank Fusion
[`ContextAssembler`](file:///D:/projects/novel-maker/taletomo/context/retrieval.py#L170) and [`CanonGraph`](file:///D:/projects/novel-maker/taletomo/context/graph.py) solve the context window packing problem for long novels without requiring an external graph database:
* **Sparse Lexical Scoring:** Matches chapter contract objectives, beats, and character names against candidate canon entities.
* **Dense Semantic Scoring:** Vector embeddings with cosine similarity computed via [`compute_cosine_similarity`](file:///D:/projects/novel-maker/taletomo/canon/models.py#L15).
* **Reciprocal Rank Fusion (RRF):** Combines sparse and dense ranks using $RRF(c) = \frac{1}{60 + r_{\text{sparse}}} + \frac{1}{60 + r_{\text{dense}}}$.
* **1-Hop Canon Graph Expansion (`CanonGraph`):** Built in memory per assembly in bounded $O(1)$ queries from typed canon models:
  - `CharacterRelationship` edges weighted by `dynamic_status` (`hostile` `1.0`, `tense` `0.9`, `complex` `0.85`, `friendly` `0.7`, `neutral` `0.5`).
  - `Item` edges to `current_holder` (`0.9`), `current_location` (`0.7`), and `plot_thread` (`0.9`, Chekhov's Gun links).
  - `Faction` edges to `members` (`0.75`) and `alliances` (`0.6`).
  - `CanonFact.subject` edges (`0.8`) matched against entity names and character aliases.
  - `expand_scores(...)` propagates decayed 1-hop boosts (`hop_decay=0.6`, strictly capped below direct seed scores ≥ 2) so connected rivals, held relics, faction ties, and alias facts survive tight budgets while isolated zero-score entities remain `0`.
  - Also provides `shortest_path(...)` (BFS) and `connected_components()` for narrative topology inspection.
* **Pre-Chapter Breadcrumb & Thread Enrichment:** Active `PlotThread` entries include their latest pre-chapter `PlotThreadBreadcrumb` (`chapter_number < current`), and `Item` entries surface `Linked Thread` provenance.
* **Recency Tiebreaking:** Confirmed facts with equal relevance are broken by chronological chapter provenance.
* **Deterministic Anti-Leakage:** Facts with `provenance` in chapter $N \ge \text{current}$ are excluded unless tagged `TruthScope.PLAN_ONLY` or `TruthScope.AUTHOR_NOTE`; `PlotThreadBreadcrumb` milestones require `chapter_number < current`; and `Item` destruction (`destroyed_at_chapter > current`) is hidden as `Intact`.
* **Category Budgeting:** Managed by [`ContextBudgetTracker`](file:///D:/projects/novel-maker/taletomo/context/retrieval.py#L69), strictly enforcing mandatory constraints without truncation.

### 3.3 Multi-Scene Drafting Pipeline & Modular Scene Re-Roll (`GenerationPipeline`)
Chapters are drafted either as monolithic units or scene-wise via [`GenerationPipeline`](file:///D:/projects/novel-maker/taletomo/generation/pipeline.py#L30):
* Individual scenes receive allocated token budgets derived from `ScenePlan.estimated_words`.
* Sequential context propagation carries the tail of Scene $K-1$ into Scene $K$, joined by `* * *` scene delimiters.
* Composite drafts are assembled, and the full multi-scene text undergoes unified continuity and canon extraction audits.
* **Surgical Scene Re-Roll ([`execute_scene_reroll`](file:///D:/projects/novel-maker/taletomo/generation/pipeline.py#L376)):** Re-drafts a single scene (`scene_order`) in isolation using bidirectional sandwich context (the last ~250 words of Scene $K-1$ and the first ~250 words of Scene $K+1$), splices the replacement into a new versioned `DraftArtifact`, and re-runs continuity and canon extraction.

### 3.4 Interactive Prose Co-Pilot & Zen Editor (`ProseCoPilotService`)
In-editor writing assistant ([`taletomo/generation/copilot.py`](file:///D:/projects/novel-maker/taletomo/generation/copilot.py)) providing surgical inline adjustments inside [`chapter_edit.html`](file:///D:/projects/novel-maker/taletomo/templates/taletomo/chapter_edit.html) (which also features Zen Focus Mode and a real-time live word counter):
* **Editorial Actions:** `show_not_tell`, `sensory_immersion`, `punch_up_dialogue`, `intensify_tension`, `expand`, `fix_continuity`, `voice_align` (targeted character dialogue re-voicing via `target_character_name`), and `infill_bridge` (seamless narrative bridge connecting adjacent scenes).
* **Visual Diff Engine:** Generates instant HTML word-level additions (`<ins>`) and deletions (`<del>`).
* **Voice Grounding:** Inspects the selected passage, target character, and active POV character, injecting character voice guidelines to preserve speech mannerisms.

### 3.5 Story Timeline Branching ("What-If" Parallel Realities)
[`PlanningService.branch_project`](file:///D:/projects/novel-maker/taletomo/planning/services.py#L697) creates divergent narrative branches:
* Deep clones the SeriesBible, Spine, Volumes, Arcs, and historical Chapter drafts up to the branch point chapter.
* Clones all canon entities (characters, locations, rules, factions, items) and historical character relationships into the branched project.
* Unplanned future chapters are reset to `UNPLANNED`, and a rolling horizon replan adapts future contracts to the branched storyline.

```mermaid
flowchart TD
    subgraph Canonical["Canonical Main Timeline"]
        M1["Ch. 1 (Committed)"] --> M2["Ch. 2 (Committed)"]
        M2 --> M3["Ch. 3 (Branch Point)"]
        M3 --> M4["Ch. 4 (Main Path)"]
        M4 --> M5["Ch. 5 (Main Path)"]
    end

    subgraph WhatIf["Branched Timeline ('What-If: Betrayal')"]
        B1["Ch. 1 (Cloned Draft)"] --> B2["Ch. 2 (Cloned Draft)"]
        B2 --> B3["Ch. 3 (Branch Point)"]
        B3 -.->|Divergent Arc| Alt4["Ch. 4 (Reset & Replanned)"]
        Alt4 --> Alt5["Ch. 5 (Reset & Replanned)"]
    end

    M3 ==>|PlanningService.branch_project| B3
    style WhatIf fill:#f8fafc,stroke:#6366f1,stroke-width:2px
```

### 3.6 Dynamic Rolling Horizon Replanning (`replan_frontier`)
Adapts future uncommitted contracts to recently committed story canon ([`PlanningService.replan_frontier`](file:///D:/projects/novel-maker/taletomo/planning/services.py#L204)):
* Inspects active character wounds, open plot threads, and recent canon facts.
* Dynamically rewires required beats and prohibited outcomes across the active planning horizon (default 5 chapters).

### 3.7 Interactive Worldbuilding Wizard (`WorldbuildingWizard`)
Multi-step generative setup interview ([`taletomo/planning/wizard.py`](file:///D:/projects/novel-maker/taletomo/planning/wizard.py)):
* Steps: Premise & Genre ➔ World Setting & Magic/Tech ➔ Factions & Power Balance ➔ AI Cast Proposal ➔ Spine & Volume Milestones.
* Atomically commits scaffolded projects with complete initial canon entities.

### 3.8 Rich Multi-Format Publishing & Backup Suite (`ExportService`)
[`ExportService`](file:///D:/projects/novel-maker/taletomo/exporting/services.py) supports export and restore:
* **EPUB:** Complete eBook archive with `mimetype`, `META-INF/container.xml`, `content.opf`, `toc.ncx`, and styled typography.
* **DOCX:** Formatted Word document with chapter headings and standard manuscript indentations.
* **Web Novel HTML:** Self-contained reader with dark/light mode toggle and chapter navigation.
* **Markdown:** Full plain text manuscript.
* **JSON Backup & Restore:** Cryptographically signed snapshot with SHA-256 manifest verification and zero-secret leakage.

### 3.9 Foreshadowing Matrix, Breadcrumbs & Dormancy Telemetry
The narrative thread subsystem ([`taletomo/canon/models.py`](file:///D:/projects/novel-maker/taletomo/canon/models.py#L270-L346)) tracks long-range payoffs and forgotten promises:
* **Thread Dormancy (`PlotThread`):** Tracks `setup_chapter`, `payoff_chapter`, `last_mentioned_chapter`, and configurable `dormancy_threshold` (default 10 chapters). [`ContinuityChecker`](file:///D:/projects/novel-maker/taletomo/consistency/checker.py#L379-L410) flags unmentioned active threads exceeding their threshold (`FindingCategory.PLOT`).
* **Foreshadowing Breadcrumbs (`PlotThreadBreadcrumb`):** Logs chapter-indexed milestones (`clue`, `progression`, `twist`, `payoff`) along each thread.
* **Chekhov's Guns (`Item.plot_thread`):** Links physical artifacts and relics directly to `PlotThread` records so planted items are tracked to payoff.
* **Visual Thread Matrix:** [`project_threads_matrix`](file:///D:/projects/novel-maker/taletomo/web/views.py#L750) renders a horizontal timeline matrix of threads, dormancy telemetry, breadcrumbs, and linked items.

### 3.10 Distraction-Free Reader Mode & Autonomous Auto-Pilot (`AutoPilotService`)
[`AutoPilotService`](file:///D:/projects/novel-maker/taletomo/planning/autopilot.py#L15) powers a hands-off reading experience in [`chapter_read.html`](file:///D:/projects/novel-maker/taletomo/templates/taletomo/chapter_read.html):
* **Reader Mode UI (`project_read`, `chapter_read`):** Distraction-free reading view with typography, font size, and theme controls.
* **On-Demand Contract & Drafting (`ensure_chapter_contract`, `start_chapter_generation`):** Automatically prepares an approved `ChapterPlan` (expanding the rolling horizon and scaffolding default scenes if needed) and dispatches `generate_chapter_task`.
* **Auto-Advance Progression (`auto_advance_chapter`):** When advancing to the next chapter (`chapter_read_next`), automatically marks the active draft `ACCEPTED` and commits extracted canon via `CanonService.commit_chapter_canon` before loading the next chapter.

---

## 4. Verification Evidence & Quality Gates

Automated test execution conducted on December 1, 2026 using Python 3.12:

```bash
.venv/Scripts/python.exe -m pytest -q
# Output: 205 passed, 1 skipped
```

* **Test Suite Modules:**
  - `test_character_design_and_tracking.py`: Cast profiles, voice injection, relationship matrix, web view CRUD, and scene tracking.
  - `test_dialogue_voice_and_stylometry.py`: Dialogue extraction, formality clashes, anachronisms, third-person violations, and terse cadence checks.
  - `test_foreshadowing_and_chekhov_guns.py`: `PlotThread` dormancy detection, `PlotThreadBreadcrumb` milestones, `Item.plot_thread` linking, and thread matrix UI.
  - `test_reader_mode_autopilot.py`: `AutoPilotService` contract preparation, background generation, and auto-commit progression.
  - `test_scene_studio_and_infill.py` & `test_e2e_improvements_integration.py`: Modular scene re-roll with sandwich context, `voice_align`/`infill_bridge` co-pilot actions, and end-to-end integration.
  - `test_refactoring_deduplication.py`: Unified character resolution, cosine similarity edge cases, and `ContextBudgetTracker` invariants.
  - `test_graph_retrieval.py`: `CanonGraph` topology (`shortest_path`, `connected_components`), 1-hop relationship/item/faction/alias boosts, `PlotThreadBreadcrumb` enrichment, and anti-leakage invariants.
  - `test_hybrid_retrieval.py` & `test_retrieval_ranking.py`: Sparse + dense RRF, anti-leakage invariant, and adapter query embeddings.
  - `test_prose_copilot.py` & `test_copilot_api.py`: Editorial actions, word diff calculation, and character voice constraints.
  - `test_story_branching.py`: Timeline isolation, state cloning, and relationship preservation.
  - `test_export_restore.py` & `test_rich_export.py`: EPUB, DOCX, WebNovel, and JSON backup/restore parity.
  - `test_continuity.py`: Injury detection, vitality tracking, and knowledge asymmetry.
  - `test_canon_extraction.py`: Proposal generation, human review, and atomic two-phase commit.
  - `test_security_boundaries.py` & `test_ssrf.py`: Tenant isolation and SSRF defense.
  - `test_ui_refresh.py`: Zen Focus Mode, live word counter, outline filters, and UI refinements.
* **System Checks:** `manage.py check` reports **0 issues**; `makemigrations --check --dry-run` reports **no pending migrations**.
