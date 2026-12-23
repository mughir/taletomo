"""Pure deterministic helpers and Pydantic schemas for the multi-agent studio."""

import difflib
import json
import logging
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, ValidationError

from taletomo.providers.adapters import BaseProviderAdapter

logger = logging.getLogger(__name__)


_COMMON_ENTITY_SUFFIXES = re.compile(
    r"\b(corp|corporation|inc|incorporated|ltd|limited|llc|co|company|group|holdings|house|clan|sect|order|guild|city|district|province|empire|kingdom)\b",
    re.IGNORECASE,
)

_STOPWORDS = frozenset({
    "the", "and", "that", "with", "from", "into", "over", "under", "about", "after",
    "before", "their", "there", "which", "would", "could", "should", "have", "been",
    "were", "they", "them", "this", "what", "when", "where", "your", "some", "than",
    "then", "just", "only", "very", "like", "more", "most", "also", "back", "down",
})


def _extract_json_object(raw: str) -> Dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return {}
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}


_STALE_WORD_REQ_RE = re.compile(r"\b(?:around|target)\s+\d{3,5}\s+words\b", re.IGNORECASE)


def strip_stale_word_requirements(reqs: List[Any]) -> List[str]:
    """Removes outdated 'around/target NNN words' free-text lines so contracts stay consistent."""
    return [r for r in (reqs or []) if not _STALE_WORD_REQ_RE.search(str(r))]


def compute_word_count_directive(actual_words: int, target_words: int, tolerance_pct: int = 15) -> str:
    """Returns a concrete trim/expand instruction when draft length drifts outside tolerance."""
    if not target_words or target_words <= 0:
        return ""
    min_w = int(target_words * (100 - tolerance_pct) / 100)
    max_w = int(target_words * (100 + tolerance_pct) / 100)
    if actual_words > max_w:
        diff = actual_words - target_words
        return f"Draft is {actual_words} words (target ~{target_words}). Trim roughly {diff} words by tightening filler while keeping every key beat."
    if actual_words < min_w:
        diff = target_words - actual_words
        return f"Draft is {actual_words} words (target ~{target_words}). Expand roughly {diff} words with grounded sensory detail and sharper subtext."
    return ""


def is_generic_chapter_title(title: str) -> bool:
    cleaned = (title or "").strip()
    if not cleaned:
        return True
    return bool(re.match(r"^(?:chapter|ch\.?)\s*\d+$", cleaned, re.IGNORECASE))


def audit_voice_and_pov_drift(prose: str, pov: str = "", tense: str = "") -> List[str]:
    """Deterministic POV, tense, and dialogue-balance checker (zero LLM cost)."""
    warnings: List[str] = []
    if not prose or len(prose.split()) < 80:
        return warnings

    # Strip quoted dialogue so we only inspect narration for POV/tense slips
    narration = re.sub(r'["“][^"”]*["”]', " ", prose)
    narration = re.sub(r"(?<!\w)'[^'\n]{2,}'(?!\w)", " ", narration)
    narr_words = re.findall(r"[a-zA-Z']+", narration.lower())
    if not narr_words:
        return warnings

    pov_l = (pov or "").lower()
    if "third" in pov_l:
        first_person = sum(1 for w in narr_words if w in ("i", "me", "my", "mine", "myself"))
        if first_person >= 4:
            warnings.append(f"Possible POV slip: {first_person} first-person pronoun(s) in third-person narration.")
    elif "first" in pov_l:
        first_person = sum(1 for w in narr_words if w in ("i", "me", "my", "mine", "myself"))
        if first_person == 0 and len(narr_words) >= 120:
            warnings.append("Possible POV slip: zero first-person pronouns in first-person narration.")

    tense_l = (tense or "").lower()
    if "past" in tense_l:
        present_markers = sum(1 for w in narr_words if w in ("walks", "runs", "says", "stares", "looks", "holds", "turns"))
        past_markers = sum(1 for w in narr_words if w in ("walked", "ran", "said", "stared", "looked", "held", "turned"))
        if present_markers >= 5 and present_markers > past_markers:
            warnings.append("Possible tense drift: present-tense verbs outnumber past-tense verbs in narration.")

    quoted_chars = sum(len(m.group(0)) for m in re.finditer(r'["“][^"”]*["”]', prose))
    dialogue_ratio = quoted_chars / max(1, len(prose))
    if dialogue_ratio > 0.78:
        warnings.append(f"High dialogue ratio ({int(dialogue_ratio * 100)}%); add grounding beats/setting.")
    elif dialogue_ratio < 0.05 and len(prose.split()) >= 500:
        warnings.append(f"Very low dialogue ratio ({int(dialogue_ratio * 100)}%); consider live character exchanges.")
    return warnings


def detect_repeated_phrases(
    prose: str,
    recent_texts: List[str],
    min_ngram: int = 4,
    max_results: int = 6,
) -> List[str]:
    """Fast deterministic cross-chapter phrase repetition detector (zero LLM cost)."""
    def _ngrams(text: str) -> Dict[str, int]:
        words = re.findall(r"[a-z]{2,}", (text or "").lower())
        counts: Dict[str, int] = {}
        for i in range(len(words) - min_ngram + 1):
            gram = words[i : i + min_ngram]
            content_words = sum(1 for w in gram if w not in _STOPWORDS)
            if content_words < 2:
                continue
            key = " ".join(gram)
            counts[key] = counts.get(key, 0) + 1
        return counts

    current_counts = _ngrams(prose)
    if not current_counts:
        return []

    recent_grams = set()
    for txt in recent_texts:
        recent_grams.update(_ngrams(txt).keys())

    flagged: List[tuple[int, str]] = []
    for gram, cnt in current_counts.items():
        if gram in recent_grams or cnt >= 3:
            score = cnt + (2 if gram in recent_grams else 0)
            flagged.append((score, gram))

    flagged.sort(key=lambda item: (-item[0], item[1]))
    return [g for _, g in flagged[:max_results]]


def _normalize_entity_name(name: str) -> str:
    """Normalizes entity names for alias/suffix-aware deduplication across all genres."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (name or "").lower())
    cleaned = _COMMON_ENTITY_SUFFIXES.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_duplicate_entity(candidate: str, existing_names: List[str], threshold: float = 0.84) -> bool:
    """Returns True if candidate matches an existing name/alias by exact, normalized, or fuzzy match."""
    cand_raw = (candidate or "").strip().lower()
    if not cand_raw:
        return True
    cand_norm = _normalize_entity_name(candidate)
    for ex in existing_names:
        ex_raw = (ex or "").strip().lower()
        if not ex_raw:
            continue
        if cand_raw == ex_raw:
            return True
        ex_norm = _normalize_entity_name(ex)
        if cand_norm and ex_norm and cand_norm == ex_norm:
            return True
        if cand_norm and ex_norm and len(cand_norm) >= 4 and len(ex_norm) >= 4:
            if difflib.SequenceMatcher(None, cand_norm, ex_norm).ratio() >= threshold:
                return True
    return False


class _ScenePlanSchema(BaseModel):
    scene_order: int = 1
    objective: str = ""
    conflict: str = ""
    estimated_words: int = 400


class _ArchitectPlanSchema(BaseModel):
    title: str = ""
    objectives: List[str] = Field(default_factory=list)
    required_beats: List[str] = Field(default_factory=list)
    prohibited_outcomes: List[str] = Field(default_factory=list)
    scenes: List[_ScenePlanSchema] = Field(default_factory=list)


class _LedgerSchema(BaseModel):
    date: str = ""
    current_arc: str = ""
    resources: str = ""
    stakes: str = ""
    position: str = ""
    holdings: List[str] = Field(default_factory=list)
    summary_note: str = ""


class _WorldStewardSchema(BaseModel):
    ledger: _LedgerSchema = Field(default_factory=_LedgerSchema)
    new_characters: List[Dict[str, Any]] = Field(default_factory=list)
    new_factions: List[Dict[str, Any]] = Field(default_factory=list)
    new_locations: List[Dict[str, Any]] = Field(default_factory=list)


ALLOWED_AGENT_ROLES = ("researcher", "architect", "writer", "editor", "reader", "steward")


class _ManagerPlanSchema(BaseModel):
    rationale: str = ""
    steps: List[str] = Field(default_factory=list)
    research_focus: str = ""


class _ResearchBriefSchema(BaseModel):
    focus: str = ""
    search_queries: List[str] = Field(default_factory=list)
    key_facts: List[str] = Field(default_factory=list)
    terminology: List[str] = Field(default_factory=list)
    avoid_anachronisms: List[str] = Field(default_factory=list)
    citations: List[str] = Field(default_factory=list)


class _ManagerQASchema(BaseModel):
    approve: bool = True
    target_score: int = 8
    rationale: str = ""
    upgrade_directive: str = ""


ALLOWED_MANAGER_INTENTS = (
    "chat",
    "steer",
    "update_settings",
    "batch_revise",
    "retitle_chapters",
    "update_chapter",
    "control",
)


class _ManagerCommandSchema(BaseModel):
    intent: str = "steer"
    reply: str = ""
    # update_settings fields (None = leave unchanged)
    target_words_per_chapter: Optional[int] = None
    tolerance_percent: Optional[int] = None
    auto_run_quality_threshold: Optional[int] = None
    auto_run_max_revisions: Optional[int] = None
    auto_run_target_chapter: Optional[int] = None
    auto_run_pause_every: Optional[int] = None
    apply_to_all_plans: bool = False
    # batch_revise / retitle_chapters fields
    chapter_from: Optional[int] = None
    chapter_to: Optional[int] = None
    instruction: str = ""
    # update_chapter fields
    chapter_number: Optional[int] = None
    new_title: str = ""
    pov_character_name: str = ""
    # control field: "pause" | "stop" | "resume"
    control_action: str = ""
    # steer text override
    steering_text: str = ""


def compute_readability_metrics(prose: str) -> Dict[str, Any]:
    """Deterministic readability & pacing metrics (zero LLM cost) for Reader Critic scoring."""
    text = (prose or "").strip()
    if not text:
        return {
            "word_count": 0,
            "avg_sentence_words": 0.0,
            "avg_paragraph_words": 0.0,
            "long_paragraph_count": 0,
            "long_sentence_ratio": 0.0,
            "ease_score": 5,
        }

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip() and p.strip() != "* * *"]
    words = re.findall(r"[A-Za-z0-9']+", text)
    word_count = len(words)
    sentences = [s.strip() for s in re.split(r"[.!?]+(?:\s+|$)", text) if len(s.strip().split()) >= 2]
    sent_lengths = [len(re.findall(r"[A-Za-z0-9']+", s)) for s in sentences] or [word_count]
    para_lengths = [len(re.findall(r"[A-Za-z0-9']+", p)) for p in paragraphs] or [word_count]

    avg_sent = round(sum(sent_lengths) / max(1, len(sent_lengths)), 1)
    avg_para = round(sum(para_lengths) / max(1, len(para_lengths)), 1)
    long_paras = sum(1 for n in para_lengths if n > 120)
    long_sents = sum(1 for n in sent_lengths if n > 30)
    long_sent_ratio = round(long_sents / max(1, len(sent_lengths)), 2)

    # Start at 10 and gently penalize walls of text and overly dense sentences
    score = 10.0
    if avg_sent > 22:
        score -= min(2.5, (avg_sent - 22) * 0.15)
    elif avg_sent < 6:
        score -= 0.8
    if avg_para > 95:
        score -= min(2.0, (avg_para - 95) * 0.025)
    score -= min(2.0, long_paras * 0.6)
    score -= min(1.5, long_sent_ratio * 3.0)
    ease_score = max(1, min(10, round(score)))

    return {
        "word_count": word_count,
        "avg_sentence_words": avg_sent,
        "avg_paragraph_words": avg_para,
        "long_paragraph_count": long_paras,
        "long_sentence_ratio": long_sent_ratio,
        "ease_score": ease_score,
    }


def format_quality_rubric_block(project) -> str:
    """Formats optional author-calibrated quality rubric weights & golden excerpt for Reader/QA."""
    rubric = getattr(project, "quality_rubric", None) or {}
    if not isinstance(rubric, dict) or not rubric:
        return ""
    lines: List[str] = []
    weights = rubric.get("weights")
    if isinstance(weights, dict) and weights:
        w_parts = []
        for k in ("hook", "pacing", "payoff", "voice"):
            val = weights.get(k)
            if val not in (None, ""):
                w_parts.append(f"{k}={val}%")
        if w_parts:
            lines.append("Rubric Weights: " + ", ".join(w_parts))
    golden = str(rubric.get("golden_excerpt") or "").strip()
    if golden:
        lines.append(f"Author-Pinned 9/10 Voice Reference Excerpt:\n\"{golden[:900]}\"")
    avoid = str(rubric.get("avoid_note") or "").strip()
    if avoid:
        lines.append(f"Strict Penalty Focus: {avoid[:300]}")
    if not lines:
        return ""
    return "\nQuality Calibration Rubric:\n" + "\n".join(lines) + "\n"


def record_agent_usage(
    project,
    role: str,
    resp,
    chapter_number: Optional[int] = None,
    adapter: Optional[BaseProviderAdapter] = None,
) -> None:
    """Persists token and cost telemetry for any direct agent LLM call without raising."""
    if project is None or not getattr(project, "id", None) or resp is None:
        return
    try:
        from taletomo.planning.models import AgentUsage

        cfg = getattr(adapter, "last_used_config", None) or getattr(adapter, "config", None)
        provider_name = str(getattr(cfg, "name", "") or "")[:100]
        model_name = str(getattr(resp, "model", "") or "")[:120]
        p_tok = max(0, int(getattr(resp, "prompt_tokens", 0) or 0))
        c_tok = max(0, int(getattr(resp, "completion_tokens", 0) or 0))
        t_tok = max(0, int(getattr(resp, "total_tokens", 0) or (p_tok + c_tok)))
        raw_cost = getattr(resp, "cost_usd", None)
        cost = raw_cost if isinstance(raw_cost, Decimal) else Decimal(str(raw_cost or "0"))
        AgentUsage.objects.create(
            project=project,
            chapter_number=chapter_number,
            role=(role or "system")[:24],
            provider_name=provider_name,
            model_name=model_name,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            cost_usd=cost.quantize(Decimal("0.000001")),
        )
    except Exception as exc:
        logger.warning("Failed to record AgentUsage for role=%s: %s", role, exc)


def _generate_validated_json(
    adapter: BaseProviderAdapter,
    prompt: str,
    system_prompt: str,
    schema_cls,
    model: Optional[str] = None,
    max_tokens: int = 1600,
    temperature: float = 0.2,
    retries: int = 1,
    usage_ctx: Optional[Dict[str, Any]] = None,
):
    """Calls provider expecting JSON matching schema_cls; retries once with error feedback if invalid."""
    last_err = ""
    for attempt in range(retries + 1):
        current_prompt = (
            prompt
            if attempt == 0
            else f"{prompt}\n\nPREVIOUS OUTPUT FAILED VALIDATION ({last_err}). Return ONLY valid JSON matching the schema."
        )
        resp = adapter.generate_text(
            prompt=current_prompt,
            system_prompt=system_prompt,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format={"type": "json_object"},
        )
        if usage_ctx:
            record_agent_usage(
                project=usage_ctx.get("project"),
                role=usage_ctx.get("role", "system"),
                resp=resp,
                chapter_number=usage_ctx.get("chapter_number"),
                adapter=adapter,
            )
        raw = _extract_json_object(resp.content)
        if not raw:
            last_err = "empty or unparseable JSON object"
            continue
        try:
            return schema_cls.model_validate(raw), raw
        except ValidationError as exc:
            last_err = str(exc.errors()[:2])
    raise ValueError(f"Agent failed schema validation after {retries + 1} attempts: {last_err}")
