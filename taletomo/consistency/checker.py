import json
import logging
import re
import uuid
from typing import Any, Dict, List, Optional
from taletomo.canon.models import CanonFact, Character, Item, Location, WorldRule
from taletomo.consistency.models import (
    ContinuityFinding,
    FindingCategory,
    FindingSeverity,
    FindingStatus,
)
from taletomo.planning.models import Chapter, ChapterPlan
from taletomo.providers.adapters import BaseProviderAdapter

logger = logging.getLogger(__name__)

# --- Generalized injury/impairment detection -------------------------------
# Wound records are free text ("Left hand shattered and bandaged"); detection
# extracts (side, limb) pairs from the record and flags prose where an action
# verb operates the impaired limb. A wound only counts as physical impairment
# when an impairment word co-occurs, so "afraid of crowds" never blocks prose.

SEVERE_IMPAIRMENT_WORDS = (
    "broken",
    "shattered",
    "fractured",
    "missing",
    "amputated",
    "paralyzed",
    "dislocated",
    "torn",
)

MILD_IMPAIRMENT_WORDS = (
    "cracked",
    "sprained",
    "strained",
    "burned",
    "bandaged",
    "numb",
    "bruised",
    "sore",
    "wounded",
    "injured",
)

IMPAIRMENT_WORDS = SEVERE_IMPAIRMENT_WORDS + MILD_IMPAIRMENT_WORDS

_LIMB_WORDS = (
    "hands?|arms?|fists?|wrists?|fingers?|thumbs?|legs?|feet|knees?|"
    "elbows?|shoulders?|ankles?|hips?|ribs?|eyes?"
)
_LIMB_PATTERN = re.compile(rf"\b(left|right)?\s?({_LIMB_WORDS})\b")
_HAND_LIMBS = {"hand", "arm", "fist", "wrist", "finger", "thumb", "shoulder", "elbow"}
_BOTH_HANDS_PATTERN = re.compile(
    r"\b(?:with|using|on)\s+both\s+(?:hands|arms|fists)\b|\bboth\s+(?:hands|arms|fists)\b"
)
_ACTION_VERBS = (
    "held|holding|grips?|gripped|gripping|grabs?|grabbed|grabbing|caught|catching|"
    "clutched|clutching|struck|striking|punches?|punched|punching|slams?|slammed|slamming|"
    "swings?|swung|swinging|lifts?|lifted|lifting|carries|carried|carrying|waves?|waved|waving|"
    "points?|pointed|pointing|writes|wrote|writing|fires|fired|firing|aims?|aimed|aiming|"
    "steers?|steered|steering|braces|braced|bracing|pushes|pushed|pushing|pulls|pulled|pulling|"
    "throws?|threw|thrown|throwing|blocks|blocked|blocking|parries|parried|parrying|"
    "climbs?|climbed|climbing|kicks?|kicked|kicking|runs|running|sprints?|sprinting|"
    "jumps?|jumped|jumping|leaps?|leaped|leaping|stomps?|stomped|stomping|kneels|knelt"
)


def _extract_impaired_limbs(wounds: str) -> list:
    """Extracts (side, limb) pairs from a wound record; empty when not physically impaired."""
    if not wounds:
        return []
    lower = wounds.lower()
    if not any(word in lower for word in IMPAIRMENT_WORDS):
        return []
    pairs = []
    for match in _LIMB_PATTERN.finditer(lower):
        side = match.group(1) or ""
        limb = match.group(2)
        if limb == "feet":
            limb = "foot"
        elif limb.endswith("s"):
            limb = limb[:-1]
        pairs.append((side, limb))
    return pairs


def _match_injury_actions(prose_lower: str, injuries: list) -> list:
    """Returns prose fragments where an action verb operates an impaired limb."""
    matched = []
    if any(limb in _HAND_LIMBS for _side, limb in injuries):
        both = _BOTH_HANDS_PATTERN.search(prose_lower)
        if both:
            matched.append(both.group(0))
    for side, limb in injuries:
        limb_rx = rf"\b{side}\s+{limb}s?\b" if side else rf"\b{limb}s?\b"
        for pattern in (
            rf"\b(?:{_ACTION_VERBS})[^.!?]{{0,60}}{limb_rx}",
            rf"{limb_rx}[^.!?]{{0,60}}\b(?:{_ACTION_VERBS})\b",
        ):
            for m in re.finditer(pattern, prose_lower):
                matched.append(prose_lower[m.start() : m.end()].strip())
    seen = set()
    deduped = []
    for m in matched:
        if m not in seen:
            seen.add(m)
            deduped.append(m)
    return deduped


def _character_name_variants(char: Character) -> list[str]:
    """Resolves character name variants: full name, first-token (if >= 3 chars), and aliases."""
    return char.get_name_variants()


def _clean_draft_id(draft_id: Optional[Any]) -> Optional[uuid.UUID]:
    if not draft_id:
        return None
    try:
        return uuid.UUID(str(draft_id))
    except (ValueError, TypeError, AttributeError):
        return None


class ContinuityChecker:
    @staticmethod
    def run_deterministic_checks(chapter: Chapter, prose: str, draft_id: Optional[str] = None) -> List[ContinuityFinding]:
        """Runs fast, machine-checkable, deterministic consistency rules against prose."""
        findings = []
        project = chapter.project
        prose_lower = prose.lower()
        clean_id = _clean_draft_id(draft_id)

        # 1. Dead character check
        dead_characters = Character.objects.filter(project=project, is_alive=False)
        for char in dead_characters:
            variants = _character_name_variants(char)
            if not variants:
                continue
            matched = any(
                re.search(rf"\b{re.escape(v.lower())}\b", prose_lower)
                for v in variants
            )
            if matched:
                findings.append(
                    ContinuityFinding(
                        project=project,
                        chapter=chapter,
                        draft_id=clean_id,
                        category=FindingCategory.IDENTITY,
                        severity=FindingSeverity.WARNING,
                        confidence=0.6,
                        claim=f"Deceased character '{char.name}' is mentioned; verify whether this is a flashback, memory, or active presence.",
                        conflicting_evidence=[f"Character Record: {char.name} (is_alive=False)"],
                        source_references=[f"Chapter {chapter.chapter_number}"],
                        suggested_action=f"Verify if this is a flashback, mention, or resurrection; otherwise remove '{char.name}' from active action.",
                    )
                )

        # 2. Known injury / impairment check (generalized from wound records)
        injured_characters = Character.objects.filter(project=project).exclude(wounds_status="")
        for char in injured_characters:
            variants = _character_name_variants(char)
            if not variants:
                continue
            if not any(re.search(rf"\b{re.escape(v.lower())}\b", prose_lower) for v in variants):
                continue
            injuries = _extract_impaired_limbs(char.wounds_status)
            if not injuries:
                continue
            wounds_lower = char.wounds_status.lower()
            is_severe = any(w in wounds_lower for w in SEVERE_IMPAIRMENT_WORDS)
            sev = FindingSeverity.BLOCKER if is_severe else FindingSeverity.WARNING
            for action in _match_injury_actions(prose_lower, injuries)[:3]:
                findings.append(
                    ContinuityFinding(
                        project=project,
                        chapter=chapter,
                        draft_id=clean_id,
                        category=FindingCategory.INJURY,
                        severity=sev,
                        confidence=0.95 if is_severe else 0.7,
                        claim=(
                            f"{char.name} performed action '{action}', violating documented "
                            f"physical status: {char.wounds_status}."
                        ),
                        conflicting_evidence=[f"Wound Record: {char.name} - {char.wounds_status}"],
                        source_references=[f"Chapter {chapter.chapter_number}"],
                        suggested_action=f"Revise prose to respect {char.name}'s injury: {char.wounds_status}.",
                    )
                )

        # 3. Prohibited outcomes check from Chapter Contract
        plan = getattr(chapter, "plan", None)
        if plan and plan.prohibited_outcomes and isinstance(plan.prohibited_outcomes, list):
            for prohibited in plan.prohibited_outcomes:
                if not isinstance(prohibited, str):
                    continue
                clean_prob = prohibited.lower().replace("do not ", "").replace("never ", "").strip()
                if clean_prob and len(clean_prob) > 10 and clean_prob in prose_lower:
                    findings.append(
                        ContinuityFinding(
                            project=project,
                            chapter=chapter,
                            draft_id=clean_id,
                            category=FindingCategory.PLOT,
                            severity=FindingSeverity.BLOCKER,
                            confidence=0.8,
                            claim=f"Prose may trigger prohibited outcome: '{prohibited}'",
                            conflicting_evidence=[f"Chapter Contract: Prohibited outcome '{prohibited}'"],
                            source_references=[f"Chapter {chapter.chapter_number} Contract"],
                            suggested_action=f"Review draft to ensure '{prohibited}' was not violated.",
                        )
                    )

        # 4. World Rules forbidden violations
        rules = WorldRule.objects.filter(project=project).exclude(forbidden_violations="")
        for rule in rules:
            if not isinstance(rule.forbidden_violations, str):
                continue
            clean_violation = rule.forbidden_violations.lower().strip()
            if clean_violation and clean_violation in prose_lower:
                findings.append(
                    ContinuityFinding(
                        project=project,
                        chapter=chapter,
                        draft_id=clean_id,
                        category=FindingCategory.RULE,
                        severity=FindingSeverity.BLOCKER,
                        confidence=0.85,
                        claim=f"Possible violation of world rule: '{rule.title}'",
                        conflicting_evidence=[
                            f"WorldRule #{rule.title}: {rule.rule_statement} (Forbidden: {rule.forbidden_violations})"
                        ],
                        source_references=[f"Chapter {chapter.chapter_number}"],
                        suggested_action=f"Revise passage to comply with world rule constraint.",
                    )
                )

        # 5. Spatial causality & impossible travel check
        locations = list(Location.objects.filter(project=project))
        if len(locations) >= 2:
            locations_by_name = {loc.name.lower(): loc for loc in locations}
            all_characters = list(Character.objects.filter(project=project))
            for char in all_characters:
                variants = _character_name_variants(char)
                if not any(
                    re.search(rf"\b{re.escape(v.lower())}\b", prose_lower) for v in variants
                ):
                    continue

                last_loc_fact = (
                    CanonFact.objects.filter(
                        project=project,
                        subject__iexact=char.name,
                        predicate="current_location",
                        canonical_status=CanonFact.Status.CONFIRMED,
                    )
                    .order_by("-updated_at")
                    .first()
                )
                if not last_loc_fact:
                    continue

                prior_loc = locations_by_name.get(last_loc_fact.value.lower())
                if not prior_loc:
                    continue

                for loc_name_low, curr_loc in locations_by_name.items():
                    if curr_loc.id == prior_loc.id:
                        continue
                    if re.search(rf"\b{re.escape(loc_name_low)}\b", prose_lower):
                        dist = prior_loc.distance_to(curr_loc)
                        if dist > 100.0:
                            has_transit = any(
                                word in prose_lower
                                for word in [
                                    "journeyed",
                                    "traveled",
                                    "travelled",
                                    "voyage",
                                    "marched",
                                    "rode for",
                                    "days later",
                                    "weeks later",
                                    "teleport",
                                    "portal",
                                    "airship",
                                    "carriage",
                                    "transit",
                                    "flight",
                                    "after traveling",
                                    "after days",
                                    "after weeks",
                                    "after months",
                                    "camped",
                                ]
                            )
                            if not has_transit:
                                findings.append(
                                    ContinuityFinding(
                                        project=project,
                                        chapter=chapter,
                                        draft_id=clean_id,
                                        category=FindingCategory.LOCATION,
                                        severity=FindingSeverity.WARNING,
                                        confidence=0.85,
                                        claim=(
                                            f"Spatial causality: {char.name} moved {dist:.1f} leagues from "
                                            f"{prior_loc.name} to {curr_loc.name} without narrative transit time or transport magic."
                                        ),
                                        conflicting_evidence=[
                                            f"Location coords: {prior_loc.name} ({prior_loc.coord_x}, {prior_loc.coord_y}) vs "
                                            f"{curr_loc.name} ({curr_loc.coord_x}, {curr_loc.coord_y}) = {dist:.1f} leagues distance",
                                            f"Prior Canon: {char.name} current_location was {prior_loc.name}",
                                        ],
                                        source_references=[f"Chapter {chapter.chapter_number}"],
                                        suggested_action=f"Add transit scene/beat or explain rapid travel between {prior_loc.name} and {curr_loc.name}.",
                                    )
                                )

        # 6. Item lifecycle and destroyed artifact resurrection check
        items = list(Item.objects.filter(project=project))
        USE_VERBS = re.compile(
            r"\b(?:drew|drawn|wielded|wielding|swung|swinging|slashed|stabbed|thrust|raised|brandished|held|holding|gripped|activated|fired|unleashed)\b"
        )
        for item in items:
            item_name_low = item.name.lower()
            if item_name_low in prose_lower:
                if item.is_destroyed:
                    if item.destroyed_at_chapter and chapter.chapter_number <= item.destroyed_at_chapter:
                        continue
                    for m in re.finditer(rf"\b{re.escape(item_name_low)}\b", prose_lower):
                        start = max(0, m.start() - 60)
                        end = min(len(prose_lower), m.end() + 60)
                        snippet = prose_lower[start:end]
                        if USE_VERBS.search(snippet):
                            findings.append(
                                ContinuityFinding(
                                    project=project,
                                    chapter=chapter,
                                    draft_id=clean_id,
                                    category=FindingCategory.TIMELINE,
                                    severity=FindingSeverity.BLOCKER,
                                    confidence=0.95,
                                    claim=(
                                        f"Destroyed artifact contradiction: '{item.name}' was destroyed in "
                                        f"Chapter {item.destroyed_at_chapter or 'earlier'}, but prose depicts it being wielded or used."
                                    ),
                                    conflicting_evidence=[
                                        f"Item Record: '{item.name}' status is destroyed (Chapter {item.destroyed_at_chapter or 'prior'})"
                                    ],
                                    source_references=[
                                        f"Chapter {chapter.chapter_number}: '{snippet.strip()}'"
                                    ],
                                    )
                            )
                            break

        # 7. Character Voice & Dialogue Stylometry Check
        from taletomo.consistency.voice import DialogueExtractor, DialogueVoiceAuditor

        chars_with_style = list(Character.objects.filter(project=project).exclude(dialogue_style=""))
        if chars_with_style:
            dialogue_turns = DialogueExtractor.extract_dialogue(prose, chars_with_style)
            for turn in dialogue_turns:
                if turn.character:
                    voice_issues = DialogueVoiceAuditor.audit_turn(turn, project_genre=project.genre or "Fantasy")
                    for issue in voice_issues:
                        findings.append(
                            ContinuityFinding(
                                project=project,
                                chapter=chapter,
                                draft_id=clean_id,
                                category=FindingCategory.VOICE,
                                severity=FindingSeverity.WARNING,
                                confidence=0.85,
                                claim=issue["claim"],
                                conflicting_evidence=[issue["evidence"]],
                                source_references=[f"Chapter {chapter.chapter_number}: \"{turn.quote[:80]}\""],
                                suggested_action=issue["suggestion"],
                            )
                        )

        # 8. Dormant Plot Threads & Forgotten Promises Check
        from taletomo.canon.models import PlotThread

        active_threads = PlotThread.objects.filter(
            project=project,
            status__in=[PlotThread.Status.OPEN, PlotThread.Status.PROGRESSING],
        )
        for thread in active_threads:
            if thread.setup_chapter < chapter.chapter_number and thread.is_dormant(chapter.chapter_number):
                gap = thread.chapters_since_mention(chapter.chapter_number)
                findings.append(
                    ContinuityFinding(
                        project=project,
                        chapter=chapter,
                        draft_id=clean_id,
                        category=FindingCategory.PLOT,
                        severity=FindingSeverity.WARNING,
                        confidence=0.9,
                        claim=(
                            f"Dormant narrative thread: '{thread.title}' ({thread.get_category_display()}) "
                            f"has not been mentioned for {gap} chapters (dormancy limit: {thread.dormancy_threshold})."
                        ),
                        conflicting_evidence=[
                            f"PlotThread '{thread.title}' setup in Ch {thread.setup_chapter}, last mentioned in Ch {thread.last_mentioned_chapter}"
                        ],
                        source_references=[f"Chapter {chapter.chapter_number}"],
                        suggested_action=(
                            f"Advance, foreshadow, or mention '{thread.title}' in upcoming scenes, "
                            f"or mark the thread resolved/abandoned if no longer active."
                        ),
                    )
                )

        return findings


    @staticmethod
    def run_model_critique(
        adapter: BaseProviderAdapter,
        chapter: Chapter,
        prose: str,
        contract_text: str,
        draft_id: Optional[str] = None,
    ) -> List[ContinuityFinding]:
        """Runs LLM critique against the drafted chapter to identify subtle literary or continuity drift."""
        clean_id = _clean_draft_id(draft_id)
        system_prompt = (
            "You are a strict story editor and continuity auditor. Analyze the following chapter draft "
            "against the provided contract and canonical constraints. Output ONLY a valid JSON list of findings. "
            "Each finding must have: category, severity ('blocker', 'warning', 'advisory'), claim, conflicting_evidence, source_references, suggested_action. "
            "If no issues, return []."
        )
        user_prompt = f"TASK: CRITIQUE_CONTINUITY\n\nContract:\n{contract_text}\n\nChapter Draft:\n{prose}\n\nAnalyze continuity and output JSON:"

        critique_model = None
        if hasattr(adapter, "config") and adapter.config and hasattr(adapter.config, "get_model_for_task"):
            critique_model = adapter.config.get_model_for_task("critique")

        try:
            resp = adapter.generate_text(
                prompt=user_prompt,
                system_prompt=system_prompt,
                model=critique_model,
                max_tokens=2000,
                temperature=0.2,
            )
            raw = resp.content.strip()
            # Handle potential markdown code fences
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-z]*\n", "", raw)
                raw = re.sub(r"\n```$", "", raw)

            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                raise ValueError("Critique response must be a JSON list of findings.")

            findings = []
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                cat = item.get("category")
                if cat not in FindingCategory.values:
                    cat = FindingCategory.PLOT
                sev = item.get("severity")
                if sev not in FindingSeverity.values:
                    sev = FindingSeverity.WARNING

                conf_val = item.get("confidence", 0.8)
                try:
                    conf = float(conf_val)
                except (TypeError, ValueError):
                    conf = 0.8

                conf_ev = item.get("conflicting_evidence", [])
                if not isinstance(conf_ev, list):
                    conf_ev = [str(conf_ev)] if conf_ev else []
                src_ref = item.get("source_references", [])
                if not isinstance(src_ref, list):
                    src_ref = [str(src_ref)] if src_ref else []

                findings.append(
                    ContinuityFinding(
                        project=chapter.project,
                        chapter=chapter,
                        draft_id=clean_id,
                        category=cat,
                        severity=sev,
                        confidence=conf,
                        claim=str(item.get("claim") or "Potential continuity inconsistency"),
                        conflicting_evidence=conf_ev,
                        source_references=src_ref,
                        suggested_action=str(item.get("suggested_action") or ""),
                    )
                )
            return findings
        except Exception as e:
            logger.warning(f"Model critique parsing failed: {e}")
            # Do not fail-open silently: record an advisory finding alerting author to review
            return [
                ContinuityFinding(
                    project=chapter.project,
                    chapter=chapter,
                    draft_id=clean_id,
                    category=FindingCategory.AUTOMATION,
                    severity=FindingSeverity.ADVISORY,
                    confidence=0.5,
                    claim=f"AI continuity critique could not be fully parsed ({type(e).__name__}).",
                    conflicting_evidence=["Automated critique returned non-standard format."],
                    source_references=[f"Chapter {chapter.chapter_number}"],
                    suggested_action="Perform manual continuity check for this draft.",
                )
            ]

    @staticmethod
    def check_and_persist(
        chapter: Chapter,
        prose: str,
        draft_id: Optional[str] = None,
        adapter: Optional[BaseProviderAdapter] = None,
    ) -> List[ContinuityFinding]:
        """Runs both deterministic checks and model critique, saving all findings."""
        findings = ContinuityChecker.run_deterministic_checks(chapter, prose, draft_id)
        if adapter:
            plan = getattr(chapter, "plan", None)
            contract_data = {
                "objectives": plan.objectives if plan else [],
                "required_beats": plan.required_beats if plan else [],
                "prohibited_outcomes": plan.prohibited_outcomes if plan else [],
                "continuity_requirements": plan.continuity_requirements if plan else [],
                "target_words": plan.target_words if plan else 2200,
            }
            contract_text = json.dumps(contract_data, indent=2)
            ai_findings = ContinuityChecker.run_model_critique(adapter, chapter, prose, contract_text, draft_id)
            findings.extend(ai_findings)

        if findings:
            # Deduplicate against open findings for this chapter and within the findings batch:
            # repeated generations or manual re-saves must not pile up identical claims.
            existing_claims = set(
                ContinuityFinding.objects.filter(
                    chapter=chapter, status=FindingStatus.OPEN
                ).values_list("claim", flat=True)
            )
            seen_claims = set(existing_claims)
            deduped = []
            for f in findings:
                if f.claim not in seen_claims:
                    seen_claims.add(f.claim)
                    deduped.append(f)
            findings = deduped
        if findings:
            ContinuityFinding.objects.bulk_create(findings)

        return findings
