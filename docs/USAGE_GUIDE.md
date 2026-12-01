# TaleTomo — Step-by-Step Usage Guideline

Welcome to **TaleTomo**, an AI-powered web-novel authoring and continuity governance platform. This step-by-step guide walks you through every phase of creating, planning, drafting, refining, and publishing a web novel.

---

## Table of Contents
1. [Initial Setup & Starting the Services](#1-initial-setup--starting-the-services)
2. [Step 1: AI Provider Configuration & Style Settings](#2-step-1-ai-provider-configuration--style-settings)
3. [Step 2: Project Creation & Worldbuilding Wizard](#3-step-2-project-creation--worldbuilding-wizard)
4. [Step 3: Populating the Story Bible & Dramatis Personae](#4-step-3-populating-the-story-bible--dramatis-personae)
5. [Step 4: Chapter Planning & Scene Breakdowns](#5-step-4-chapter-planning--scene-breakdowns)
6. [Step 5: Drafting Execution & Composite Pipeline](#6-step-5-drafting-execution--composite-pipeline)
7. [Step 6: In-Editor Refinement & Prose Co-Pilot](#7-step-6-in-editor-refinement--prose-co-pilot)
8. [Step 7: Continuity Audits & Two-Phase Canon Extraction](#8-step-7-continuity-audits--two-phase-canon-extraction)
9. [Step 8: Dynamic Replanning & "What-If" Timeline Branching](#9-step-8-dynamic-replanning--what-if-timeline-branching)
10. [Step 9: Reader Mode & Autopilot](#10-step-9-reader-mode--autopilot)
11. [Step 10: Multi-Format Publishing & Backup Restore](#11-step-10-multi-format-publishing--backup-restore)

---

## 1. Initial Setup & Starting the Services

### 1.1 Environment Setup
If running locally for the first time:
```powershell
# Create and activate virtual environment
uv venv .venv --python 3.12
.venv\Scripts\activate

# Install dependencies (including development and testing packages)
uv pip install -e ".[dev]"

# Run database migrations
python manage.py migrate
```

### 1.2 First-Run Admin or User Setup
- **Via Browser:** Launch the server and navigate to `http://127.0.0.1:8000/setup/` to create the initial administrative account.
- **Via CLI:**
  ```powershell
  python manage.py createsuperuser
  ```

### 1.3 Launching the Application
For full asynchronous drafting and background continuity checks, TaleTomo runs alongside Redis and a Celery worker:

1. **Terminal 1: Start Redis** (via local binary or Docker):
   ```powershell
   docker run -p 6379:6379 redis:7-alpine
   ```
2. **Terminal 2: Start Celery Worker** (note: on Windows, use `--pool=solo`):
   ```powershell
   python -m celery -A config worker -l INFO --pool=solo
   ```
3. **Terminal 3: Start Django Web Server**:
   ```powershell
   python manage.py runserver
   ```
4. Open your browser and navigate to `http://127.0.0.1:8000/`.

---

## 2. Step 1: AI Provider Configuration & Style Settings

Before drafting, connect your preferred LLM providers and set up stylistic preferences.

### 2.1 Configure LLM Providers (`/settings/providers/`)
1. In the navigation bar, click **Settings > Providers**.
2. Add your provider credentials:
   - **Supported Providers:** OpenAI, Anthropic, Google Gemini, Groq, or Local/Ollama (compatible OpenAI endpoint).
   - *Security Note:* API keys are encrypted at rest using Fernet encryption and protected by SSRF filters.
3. Test connectivity by clicking **Test Provider Connection**.
4. Configure **Multi-Model Task Routing**:
   - Assign specialized models to different tasks:
     - **Drafting:** High-creativity long-context models (e.g., Claude 3.5 Sonnet, GPT-4o).
     - **Planning & Replanning:** High-reasoning models (e.g., o1, Gemini 1.5 Pro).
     - **Continuity & Canon Extraction:** Precision-focused models.
     - **Prose Co-Pilot:** Fast, low-latency models for real-time editorial directives.

### 2.2 Define Style & Tone Dictionary (`/settings/dictionary/`)
1. Click **Settings > Style Dictionary**.
2. Customize stylistic constraints:
   - **Banned Words / Clichés:** Restrict repetitive AI mannerisms (e.g., *"testament to"*, *"shivers down the spine"*, *"palpable tension"*).
   - **Preferred Vocabulary & Idioms:** Domain-specific prose flavor (grimdark, xianxia, cozy fantasy, cyberpunk).
   - **Pacing & Tone Guidelines:** Specify sentence variance, paragraph density, and narrative distance.

---

## 3. Step 2: Project Creation & Worldbuilding Wizard

### Method A: Interactive Worldbuilding Wizard (`/projects/wizard/`)
Recommended for new novels. The 5-step generative wizard guides you through world foundation:
1. **Step 1: Premise & Genre:** Choose genre, tone, target audience, and primary hook.
2. **Step 2: World Setting & Magic System:** Define metaphysical rules, technological era, magic costs, and limitations.
3. **Step 3: Factions & Power Balance:** Outline ruling powers, underground syndicates, and political tension.
4. **Step 4: AI Cast Proposal:** Review generated character concepts (Protagonist, Rival, Mentor, Antagonist) with voice profiles and motives.
5. **Step 5: Story Spine & Volumes:** Scaffold major milestones, initial volume breakdown, and early chapter contracts.
6. Click **Generate Story Bible** to scaffold the project atomically into the database.

### Method B: Quick Project Setup (`/projects/new/`)
If you already have a premise, create a project directly by entering the Title, Logline, Target Word Count, and Primary Language.

---

## 4. Step 3: Populating the Story Bible & Dramatis Personae

Navigate to **Project Overview** (`/projects/<project_id>/`) to manage your story universe.

### 4.1 Dramatis Personae & Character Voice (`/projects/<project_id>/characters/`)
1. Click **Characters > Add Character**.
2. Fill out detailed character attributes:
   - **Visual Appearance:** Clothing, physical marks, hair, height, and distinguishing features.
   - **Dialogue Style (Voice Profile):** Speech cadence, dialect, vocabulary level, sentence brevity, and idiosyncratic catchphrases.
   - **Vitality & Health:** Check `is_alive` and describe current physical injuries in `wounds_status`.
   - **Psychology:** Internal need, external goal, and core beliefs.
3. Save the character. *Note: The voice profile is automatically injected into drafting prompts whenever this character speaks.*

### 4.2 Interpersonal Relationship Matrix
1. In the Character view, navigate to **Relationships**.
2. Link two characters together:
   - Set relationship tone (`friendly`, `hostile`, `tense`, `neutral`, `complex`).
   - Add historical context and secret grievances.
   - When both characters appear in a scene, their dynamic tension is injected into the context window.

### 4.3 Lore, Factions & Item Tracking
- **Locations (`/projects/<id>/locations/`):** Geography, sensory atmosphere, and hazard levels.
- **Factions (`/projects/<id>/factions/`):** Alignment, leader, and core philosophy.
- **Rules & Magic (`/projects/<id>/rules/`):** Hard rules of the world that the continuity checker enforces.
- **Open Plot Threads & Mystery Matrix (`/projects/<id>/threads/`):** Track Chekhov's guns, unanswered questions, and promises to the reader.

---

## 5. Step 4: Chapter Planning & Scene Breakdowns

Long-form novels stay cohesive because TaleTomo plans chapters using structured **Contracts**.

1. Navigate to **Outline** (`/projects/<id>/outline/`) or **Timeline** (`/projects/<id>/timeline/`).
2. Select a Chapter and click **Plan Chapter** (`/projects/<id>/chapters/<id>/plan/`).
3. Define the **Chapter Contract**:
   - **POV Character:** Selected from your character roster.
   - **Goal & Central Conflict:** The driving narrative objective of this chapter.
   - **Required Beats:** Specific milestones that must occur (e.g., *"Kael discovers the broken seal in the crypt"*).
   - **Prohibited Outcomes:** Guardrails preventing premature reveals or contradictory actions.
   - **Target Word Count:** Recommended 2,000 to 4,000 words.
4. Define **Granular Scene Breakdowns (`ScenePlan`)**:
   - Split the chapter into 2–4 sequential scenes.
   - Assign active characters, location, and word count quota for each scene.

---

## 6. Step 5: Drafting Execution & Composite Pipeline

1. On the chapter page, click **Generate Draft** (`/projects/<id>/chapters/<id>/generate/`).
2. TaleTomo's `SceneDraftingPipeline` handles execution:
   - **Hybrid Retrieval & 1-Hop Canon Graph:** Retrieves relevant lore, character voice cards, active wounds, recent events, and 1-hop connected rivals, held relics, faction ties, and foreshadowing clues using Reciprocal Rank Fusion (RRF) + `CanonGraph` while strictly enforcing anti-leakage invariants.
   - **Composite Multi-Scene Drafting:** Drafts each scene sequentially, passing the narrative tail forward so scene transitions flow naturally.
3. **Monitor Asynchronous Jobs (`/jobs/`):**
   - Track progress bars, token consumption, and lease status in real time.
   - If needed, cancel or retry long-running jobs.
4. **Granular Scene Reroll:**
   - If a single scene didn't land right, reroll that specific scene without regenerating the rest of the chapter via `/scenes/<scene_order>/reroll/`.

---

## 7. Step 6: In-Editor Refinement & Prose Co-Pilot

Once generation completes, open the chapter editor at `/projects/<id>/chapters/<id>/edit/`.

### 7.1 Manual Editing
Refine dialogue, adjust pacing, and polish prose in the rich text area.

### 7.2 Interactive Prose Co-Pilot
1. Highlight any sentence or paragraph in the editor.
2. In the Co-Pilot panel, select an **Editorial Directive**:
   - **Show, Don't Tell:** Transforms exposition into concrete action and sensory detail.
   - **Sensory Immersion:** Enhances sights, sounds, scents, and physical sensations.
   - **Punch Up Dialogue:** Sharpens repartee and enforces the speaking character's registered voice profile.
   - **Intensify Tension:** Raises emotional or physical stakes and tightens cadence.
   - **Expand Scene:** Unpacks compressed beats with richer micro-actions.
   - **Fix Continuity:** Aligns drafted actions with established canon rules.
3. Review the **Word-Level Visual Diff**:
   - Additions appear highlighted in `<ins>` green, deletions in `<del>` red.
4. Click **Apply Revision** to merge the changes directly into your manuscript.

---

## 8. Step 7: Continuity Audits & Two-Phase Canon Extraction

TaleTomo prevents hallucinated changes from corrupting your world using a **two-phase human-in-the-loop lifecycle**.

### 8.1 Review Continuity Findings (`/projects/<id>/chapters/<id>/continuity/`)
1. Click **Continuity Audit**.
2. Inspect flagged findings:
   - **Physical Wound Violations:** Flags characters using disabled limbs or exerting themselves despite active wounds.
   - **Mortality Guardrails:** Alerts if a deceased character acts or speaks without narrative justification.
   - **Rule/Lore Inconsistencies:** Identifies magic usage violating defined constraints.
3. For each finding, either click **Fix with Co-Pilot** to rewrite the passage or **Dismiss** if the discrepancy is intentional.

### 8.2 Extract and Commit Canon (`/projects/<id>/chapters/<id>/canon/`)
1. Click **Extract Proposed Canon**.
2. The AI scans the draft and generates inert proposals:
   - Newly revealed character facts or personality shifts.
   - Changes in character relationships (e.g., allies turning rivals).
   - Newly acquired items, lost weapons, or injuries sustained.
   - Progress on open plot threads.
3. **Human Review:**
   - Review each proposed canon item.
   - **Approve** valid discoveries or **Reject** unwanted hallucinations.
4. Click **Commit Canon & Lock Chapter** (`/commit-canon/`):
   - Atomically writes approved items to the permanent Story Bible.
   - Advances plot threads and updates character wounds.
   - Locks the chapter draft version.

---

## 9. Step 8: Dynamic Replanning & "What-If" Timeline Branching

### 9.1 Dynamic Rolling Horizon Replanning (`/projects/<id>/replan/`)
As you commit chapters, your story evolves. Use Rolling Horizon Replanning to keep upcoming chapters aligned:
1. Navigate to **Replan Horizon**.
2. TaleTomo inspects new injuries, resolved threads, and committed lore.
3. The next 3–5 uncommitted chapter contracts are dynamically adjusted, updating required beats and goals without disrupting your overarching spine.

### 9.2 "What-If" Story Timeline Branching (`/projects/<id>/branch/`)
Want to explore an alternate plot twist without losing your canon timeline?
1. Go to **Branch Timeline**.
2. Select a branch point chapter (e.g., Chapter 12: *"What if the protagonist accepted the antagonist's offer?"*).
3. TaleTomo deep-clones the entire story state up to that chapter (Bible, characters, items, relationships, and drafts) into an isolated parallel project.
4. Future chapters are cleared and replanned for the alternate reality.

---

## 10. Step 9: Reader Mode & Autopilot

Test the reading experience from the audience's perspective.

1. Navigate to **Reader Mode** (`/projects/<id>/read/` or `/chapters/<id>/read/`).
2. Enjoy a distraction-free, responsive reading interface with light and dark themes.
3. **Autopilot Continuation:**
   - At the end of a chapter, click **Generate Next Chapter** (`/read/generate/`).
   - TaleTomo will queue the next chapter based on the existing outline, allowing continuous reading and drafting.

---

## 11. Step 10: Multi-Format Publishing & Backup Restore

When your manuscript or volume is ready for release, head to **Export** (`/projects/<id>/export/`).

### 11.1 Publishing Formats
- **EPUB:** Production-ready eBook complete with table of contents (`toc.ncx`), metadata, CSS styling, and cover support.
- **DOCX:** Formatted Word document adhering to standard manuscript submission guidelines.
- **Web Novel HTML:** Standalone interactive single-page reader with customizable fonts, margins, and night mode.
- **Markdown:** Clean plain-text archive for version control or external processing.

### 11.2 Cryptographic Backup & Restore
- **Export JSON Backup (`/export/json/`):** Generates a full snapshot of your project with SHA-256 integrity verification. Sensitive API keys are stripped.
- **Restore Project (`/projects/restore/`):** Upload any previously exported TaleTomo JSON backup to recreate the entire project, bible, relationships, and drafts with 100% fidelity.

---

## Summary Workflow Checklist

| Phase | Action | Location |
| :--- | :--- | :--- |
| **0. Setup** | Connect LLM provider & test connection | `/settings/providers/` |
| **1. Worldbuild** | Run 5-step Worldbuilding Wizard | `/projects/wizard/` |
| **2. Cast & Lore** | Define character voice profiles & wounds | `/projects/<id>/characters/` |
| **3. Plan** | Set chapter contracts & scene breakdown | `/projects/<id>/chapters/<id>/plan/` |
| **4. Draft** | Run multi-scene drafting pipeline | `/projects/<id>/chapters/<id>/generate/` |
| **5. Polish** | Surgical rewrites with Prose Co-Pilot | `/projects/<id>/chapters/<id>/edit/` |
| **6. Guardrails** | Resolve continuity findings | `/projects/<id>/chapters/<id>/continuity/` |
| **7. Canon Commit**| Approve proposed canon & lock chapter | `/projects/<id>/chapters/<id>/canon/` |
| **8. Replan** | Adapt future chapters to new canon | `/projects/<id>/replan/` |
| **9. Publish** | Export to EPUB, DOCX, or Web Novel | `/projects/<id>/export/` |
