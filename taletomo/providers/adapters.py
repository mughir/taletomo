import json
import logging
import random
import re
import time
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
import httpx
from pydantic import BaseModel, Field
from taletomo.core.crypto import redact_secrets
from taletomo.providers.models import ProviderConfig, ProviderType
from taletomo.providers.security import validate_provider_endpoint

logger = logging.getLogger(__name__)


def safe_decimal(val, default="0.0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    try:
        return Decimal(str(val))
    except Exception:
        return Decimal(default)


class ProviderResponse(BaseModel):
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: Decimal = Field(default_factory=lambda: Decimal("0.0000"))
    model: str = ""
    raw_metadata: Dict[str, Any] = Field(default_factory=dict)


class BaseProviderAdapter:
    def __init__(self, config: ProviderConfig):
        self.config = config

    def validate_credentials(self) -> Dict[str, Any]:
        raise NotImplementedError

    def generate_text(
        self,
        prompt: str,
        system_prompt: str = "",
        model: Optional[str] = None,
        max_tokens: int = 4000,
        temperature: float = 0.7,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> ProviderResponse:
        raise NotImplementedError

    def get_embedding(self, text: str, model: Optional[str] = None) -> List[float]:
        raise NotImplementedError


class FakeProviderAdapter(BaseProviderAdapter):
    """Deterministic fake provider for automated testing and local offline development."""

    def __init__(self, config: ProviderConfig, custom_script: Optional[Dict[str, str]] = None):
        super().__init__(config)
        self.custom_script = custom_script or {}
        self.simulate_failure: Optional[str] = None
        self.simulate_contradiction: bool = False

    def get_embedding(self, text: str, model: Optional[str] = None) -> List[float]:
        import hashlib, math
        vec = [0.0] * 32
        for word in text.lower().split():
            h = int(hashlib.md5(word.encode()).hexdigest(), 16)
            vec[h % 32] += 1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [float(x / norm) for x in vec]

    def validate_credentials(self) -> Dict[str, Any]:
        return {
            "valid": True,
            "provider": "fake",
            "models": [
                "mock-planning-v1",
                "mock-drafting-v1",
                "mock-critique-v1",
                "mock-extraction-v1",
                "mock-copilot-v1",
                "mock-embedding-v1",
            ],
            "context_limits": {
                "mock-planning-v1": 250000,
                "mock-drafting-v1": 250000,
                "mock-critique-v1": 128000,
                "mock-extraction-v1": 128000,
                "mock-copilot-v1": 128000,
                "mock-embedding-v1": 8192,
            },
        }

    def generate_text(
        self,
        prompt: str,
        system_prompt: str = "",
        model: Optional[str] = None,
        max_tokens: int = 4000,
        temperature: float = 0.7,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> ProviderResponse:
        selected_model = model or self.config.default_drafting_model

        if self.simulate_failure == "timeout":
            raise TimeoutError("Simulated provider connection timeout")
        elif self.simulate_failure == "rate_limit":
            raise RuntimeError("429 Too Many Requests: Rate limit exceeded")
        elif self.simulate_failure == "auth":
            raise PermissionError("401 Unauthorized: Invalid API Key")

        # Check custom script overrides
        for key, scripted_content in self.custom_script.items():
            if key in prompt:
                return ProviderResponse(
                    content=scripted_content,
                    prompt_tokens=len(prompt) // 4,
                    completion_tokens=len(scripted_content) // 4,
                    total_tokens=(len(prompt) + len(scripted_content)) // 4,
                    cost_usd=Decimal("0.0005"),
                    model=selected_model,
                )

        prompt_lower = prompt.lower()

        # Explicit task markers take absolute precedence over legacy keyword
        # routing: pipeline prompts embed them so incidental words (e.g.
        # "continuity requirements" in a drafting prompt) cannot hijack the
        # response to the wrong scripted branch.
        if "task: extract_canon" in prompt_lower:
            content = json.dumps(
                {
                    "events": [
                        {"summary": "Alaric escaped the city guard raid through the aqueduct.", "event_type": "plot_progress"}
                    ],
                    "claims": [
                        {"subject": "Alaric", "predicate": "current_location", "value": "Old Aqueduct", "scope": "world_truth"},
                        {"subject": "Captain Vance", "predicate": "investigating", "value": "Alaric's Laboratory", "scope": "world_truth"}
                    ],
                    "threads_updated": [
                        {"thread_title": "City Guard Investigation", "operation": "advance", "note": "Vance discovered the lab"}
                    ],
                    "character_updates": [
                        {
                            "name": "Alaric",
                            "field": "wounds_status",
                            "value": "Left wrist shattered and freshly bandaged",
                            "note": "Prose: his shattered left wrist throbbing in the damp cold",
                        },
                        {"name": "Stranger Unknown", "field": "is_alive", "value": "dead"},
                    ],
                }
            )
        elif "task: critique_continuity" in prompt_lower:
            findings = []
            if self.simulate_contradiction:
                findings.append(
                    {
                        "category": "injury",
                        "severity": "blocker",
                        "claim": "Protagonist climbed with both hands fully intact.",
                        "conflicting_evidence": ["Fact #42: Alaric's left hand remains shattered and bandaged."],
                        "source_references": ["Chapter 1, Scene 2"],
                        "suggested_action": "Revise prose to depict one-handed climbing or assistance.",
                    }
                )
        elif "task: replan_chapter_plan" in prompt_lower:
            ch_match = re.search(r"chapter:\s*(\d+)", prompt, re.IGNORECASE)
            ch_num = int(ch_match.group(1)) if ch_match else 1
            wounds_match = re.search(
                r"active character wounds & impairments:\s*([^\n]+)", prompt, re.IGNORECASE
            )
            wounds_str = wounds_match.group(1).strip() if wounds_match else ""
            threads_match = re.search(r"open plot threads:\s*([^\n]+)", prompt, re.IGNORECASE)
            threads_str = threads_match.group(1).strip() if threads_match else ""

            continuity_reqs = []
            if wounds_str and wounds_str != "None":
                continuity_reqs.append(f"Account for active injuries: {wounds_str}")
            else:
                continuity_reqs.append("Account for all active character wounds and current locations.")

            objectives = [f"Reconcile recent canon revelations into Chapter {ch_num}."]
            if threads_str and threads_str != "None":
                objectives.append(f"Address open plot threads: {threads_str}")
            else:
                objectives.append("Advance narrative tension while respecting character status.")

            content = json.dumps(
                {
                    "title": f"The Frontier Trial of Chapter {ch_num}",
                    "objectives": objectives,
                    "required_beats": [
                        f"Opening scene deals with immediate fallout from earlier events.",
                        f"Protagonist makes a tactical choice under pressure.",
                        f"Cliffhanger hook transitioning forward.",
                    ],
                    "prohibited_outcomes": [
                        "Do not miraculously heal unhealed character injuries without magic.",
                        "Do not resolve the overarching series spine conflict prematurely.",
                    ],
                    "continuity_requirements": continuity_reqs,
                    "thread_operations": {
                        "advance": [t.strip() for t in threads_str.split(",") if t.strip()]
                        or ["Primary Conflict"],
                        "open": [],
                        "close": [],
                    },
                    "scenes": [
                        {
                            "scene_order": 1,
                            "objective": f"Assess damage and regroup in Chapter {ch_num}.",
                            "conflict": "Physical limitation or tactical friction",
                            "estimated_words": 1100,
                        },
                        {
                            "scene_order": 2,
                            "objective": f"Formulate next move and press forward in Chapter {ch_num}.",
                            "conflict": "Impending threat or deadline",
                            "estimated_words": 1100,
                        },
                    ],
                }
            )

        elif "task: wizard_propose_bible" in prompt_lower:
            content = json.dumps(
                {
                    "world_setting": "A clockwork realm of vertical spires and floating skiffs.",
                    "central_conflict": "A forbidden ether engine threatens to unravel the capital.",
                    "reader_promise": "Clockwork mysteries, high-altitude aerial tension, and hard magic.",
                    "hook": "An airship mechanist uncovers an impossible chronometer ticking in reverse.",
                    "magic_tech_rules": [
                        "Clockwork requires calibrated ether springs to hold kinetic charge.",
                        "Ether resonance induces vertigo in unshielded organic minds.",
                        "Chronometric reversal exacts equal heat entropy upon the surrounding room.",
                    ],
                    "tone_rules": [
                        "Keep atmosphere tactile with brass, soot, and whistling valves.",
                        "Dialogue should remain sharp, technical, and grounded.",
                    ],
                }
            )

        elif "task: wizard_propose_factions" in prompt_lower:
            content = json.dumps(
                [
                    {
                        "name": "The Gearsmiths Guild",
                        "goals": "Protect guild monopolies on high-pressure steam turbines.",
                        "resources": "Master fabricators, patented workshops, and iron automata.",
                        "alliances": ["Merchant Consortium"],
                    },
                    {
                        "name": "The Cloud Marches",
                        "goals": "Break the trade embargo and harvest wild ether storms.",
                        "resources": "Fast airskiffs, storm harpoons, and fearless corsairs.",
                        "alliances": [],
                    },
                ]
            )

        elif "task: wizard_propose_characters" in prompt_lower:
            content = json.dumps(
                [
                    {
                        "name": "Vaelin Drake",
                        "role": "Protagonist",
                        "archetype": "Underdog Mechanist",
                        "psych_flaw": "Refuses to ask for help even when overwhelmed.",
                        "goals": "Repair the grandfather machine and clear his sister's name.",
                        "aliases": ["The Wrench"],
                    },
                    {
                        "name": "Baroness Irene",
                        "role": "Antagonist",
                        "archetype": "Ruthless Industrialist",
                        "psych_flaw": "Views living souls as expendable cog components.",
                        "goals": "Complete the sovereign ether spire before winter.",
                        "aliases": ["The Iron Needle"],
                    },
                ]
            )

        elif "task: wizard_propose_spine" in prompt_lower:
            content = json.dumps(
                {
                    "series_promise": "A 50-chapter saga of skyborne revolution and mechanical gods.",
                    "ending_direction": "The grand engine ascends into the stratosphere, freeing the colonies.",
                    "major_milestones": [
                        {"chapter": 12, "event": "The flagship sabotaged; exile to the lower clouds."},
                        {"chapter": 25, "event": "Discovery of the ancient pre-fall blueprint."},
                        {"chapter": 38, "event": "Siege of the Grand Foundry and betrayal."},
                        {"chapter": 50, "event": "Final flight into the eye of the ether vortex."},
                    ],
                }
            )

        elif "task: draft_scene" in prompt_lower:

            scene_match = re.search(r"task:\s*draft_scene\s*\(scene\s*(\d+)", prompt_lower)
            scene_num = int(scene_match.group(1)) if scene_match else 1
            if scene_num == 1:
                content = (
                    "The rain pounded against the leaded glass of Alaric's study, streaking the dark panorama of the Grand Dominion. "
                    "Beneath the flickering gaslamp, the vial of azure tincture glowed with an unsettling luminescence.\n\n"
                    "Footsteps echoed on the cobblestones outside—rhythmic, heavy, and far too hurried for a midnight patrol. "
                    "Alaric reached for his leather satchel with his good right hand, his shattered left wrist throbbing in the damp cold. "
                    "'They shouldn't have arrived before dawn,' he muttered, blowing out the flame."
                )
            else:
                content = (
                    "When the front latch splintered, Alaric was already slipping through the iron grate into the damp darkness of the aqueduct. "
                    "The cold subterranean water rushed past his boots as Captain Vance's shouting echoed from the street above."
                )
        elif "task: copilot" in prompt_lower:
            if "sensory_immersion" in prompt_lower:
                content = (
                    "The acrid reek of ozone and damp soot stung Alaric's nostrils. "
                    "Icy rain bit into his cracked knuckles like glass needles as the distant clocktower tolled midnight."
                )
            elif "punch_up_dialogue" in prompt_lower:
                content = (
                    "'Keep your hollow promises,' Alaric rasped, blade staying leveled at Lord Malakor's chest. "
                    "'In this city, blood is the only currency that doesn't depreciate.'"
                )
            elif "intensify_tension" in prompt_lower:
                content = (
                    "Three heartbeats left. The rune hummed violently, fractures glowing searing crimson. "
                    "He hurled himself across the stone parapet a split-second before the ward detonated."
                )
            elif "show_not_tell" in prompt_lower:
                content = (
                    "Alaric's jaw tightened until tendons corded along his throat. "
                    "His white-knuckled grip on the ledger shook, though his gaze never left the magistrate's smirking face."
                )
            else:
                content = (
                    "The bitter cold seeped through Alaric's threadbare cloak as he watched the gaslights flicker along the canal. "
                    "Every breath formed mist, vanishing into the damp stone arches of the Old Aqueduct."
                )
        elif "task: draft_chapter" in prompt_lower:
            content = (
                "The rain pounded against the leaded glass of Alaric's study, streaking the dark panorama of the Grand Dominion. "
                "Beneath the flickering gaslamp, the vial of azure tincture glowed with an unsettling luminescence.\n\n"
                "Footsteps echoed on the cobblestones outside—rhythmic, heavy, and far too hurried for a midnight patrol. "
                "Alaric reached for his leather satchel with his good right hand, his shattered left wrist throbbing in the damp cold. "
                "'They shouldn't have arrived before dawn,' he muttered, blowing out the flame.\n\n"
                "When the front latch splintered, he was already slipping through the iron grate into the damp darkness of the aqueduct."
            )
        elif "critique" in prompt_lower or "continuity" in prompt_lower:
            findings = []
            if self.simulate_contradiction:
                findings.append(
                    {
                        "category": "injury",
                        "severity": "blocker",
                        "claim": "Protagonist climbed with both hands fully intact.",
                        "conflicting_evidence": ["Fact #42: Alaric's left hand remains shattered and bandaged."],
                        "source_references": ["Chapter 1, Scene 2"],
                        "suggested_action": "Revise prose to depict one-handed climbing or assistance.",
                    }
                )
            content = json.dumps(findings)
        elif "bible" in prompt_lower or "premise" in prompt_lower:
            content = json.dumps(
                {
                    "pitch": "A fallen royal alchemist must rebuild his shattered reputation while navigating political court treachery.",
                    "reader_promise": "Rich magic system, deep faction politics, and satisfying strategic payoffs.",
                    "world_setting": "The Grand Dominion of Altera during the Brass Reformation.",
                    "magic_rules": [
                        "Alchemy requires equal material sacrifice.",
                        "Direct manipulation of soul-essence is strictly lethal.",
                    ],
                }
            )
        elif "scene plan" in prompt_lower or "scenes" in prompt_lower:
            content = json.dumps(
                [
                    {
                        "scene_order": 1,
                        "objective": "Inspect the poisoned vial in the secret laboratory.",
                        "conflict": "The city guard conducts a surprise raid.",
                        "characters": ["Alaric", "Captain Vance"],
                        "estimated_words": 1200,
                    },
                    {
                        "scene_order": 2,
                        "objective": "Escape through the old aqueduct without being recognized.",
                        "conflict": "Alaric's injured left hand makes climbing treacherous.",
                        "characters": ["Alaric"],
                        "estimated_words": 1400,
                    },
                ]
            )
        elif "extract" in prompt_lower:
            content = json.dumps(
                {
                    "events": [
                        {"summary": "Alaric escaped the city guard raid through the aqueduct.", "event_type": "plot_progress"}
                    ],
                    "claims": [
                        {"subject": "Alaric", "predicate": "current_location", "value": "Old Aqueduct", "scope": "world_truth"},
                        {"subject": "Captain Vance", "predicate": "investigating", "value": "Alaric's Laboratory", "scope": "world_truth"}
                    ],
                    "threads_updated": [
                        {"thread_title": "City Guard Investigation", "operation": "advance", "note": "Vance discovered the lab"}
                    ],
                    "character_updates": [
                        {
                            "name": "Alaric",
                            "field": "wounds_status",
                            "value": "Left wrist shattered and freshly bandaged",
                            "note": "Prose: his shattered left wrist throbbing in the damp cold",
                        },
                        {"name": "Stranger Unknown", "field": "is_alive", "value": "dead"},
                    ],
                }
            )
        else:
            content = (
                "The rain pounded against the leaded glass of Alaric's study, streaking the dark panorama of the Grand Dominion. "
                "Beneath the flickering gaslamp, the vial of azure tincture glowed with an unsettling luminescence.\n\n"
                "Footsteps echoed on the cobblestones outside—rhythmic, heavy, and far too hurried for a midnight patrol. "
                "Alaric reached for his leather satchel with his good right hand, his shattered left wrist throbbing in the damp cold. "
                "'They shouldn't have arrived before dawn,' he muttered, blowing out the flame.\n\n"
                "When the front latch splintered, he was already slipping through the iron grate into the damp darkness of the aqueduct."
            )

        words = len(content.split())
        approx_tokens = int(words * 1.3)
        return ProviderResponse(
            content=content,
            prompt_tokens=len(prompt) // 4,
            completion_tokens=approx_tokens,
            total_tokens=(len(prompt) // 4) + approx_tokens,
            cost_usd=Decimal("0.0012"),
            model=selected_model,
        )


class OpenAICompatibleAdapter(BaseProviderAdapter):
    """Production adapter for OpenAI or any compatible endpoint (vLLM, Ollama, DeepSeek, OpenRouter, etc.)."""

    RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})

    def __init__(
        self,
        config: ProviderConfig,
        allowlist: Optional[List[str]] = None,
        transport: Optional[httpx.BaseTransport] = None,
        retry_backoff_seconds: float = 1.5,
        max_retries: int = 3,
    ):
        super().__init__(config)
        self.allowlist = allowlist or []
        self._transport = transport
        self.retry_backoff_seconds = retry_backoff_seconds
        self.max_retries = max(0, int(max_retries))
        # Validate endpoint safety before making any calls
        validate_provider_endpoint(self.config.endpoint_url, self.allowlist)

    def _compute_retry_delay(self, attempt_index: int, response: Optional[httpx.Response] = None) -> float:
        """Honors numeric Retry-After when present; otherwise uses jittered exponential backoff."""
        if response is not None:
            ra = (response.headers.get("Retry-After") or "").strip()
            if ra:
                try:
                    return max(0.0, min(60.0, float(ra)))
                except ValueError:
                    pass
        base = max(0.0, float(self.retry_backoff_seconds)) * (2 ** attempt_index)
        jitter = random.uniform(0.0, base * 0.25) if base > 0 else 0.0
        return min(30.0, base + jitter)

    def _get_headers(self) -> Dict[str, str]:
        key = self.config.get_api_key()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def get_embedding(self, text: str, model: Optional[str] = None) -> List[float]:
        validate_provider_endpoint(self.config.endpoint_url, self.allowlist)
        url = f"{self.config.endpoint_url.rstrip('/')}/embeddings"
        model_name = model or self.config.get_model_for_task("embedding")
        payload = {"input": text, "model": model_name}
        try:
            with httpx.Client(timeout=30.0, transport=self._transport, follow_redirects=False) as client:
                resp = client.post(url, headers=self._get_headers(), json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("data", [{}])[0].get("embedding", [])
        except Exception as e:
            logger.warning(f"Failed to fetch embedding from provider: {e}")
        return []

    def validate_credentials(self) -> Dict[str, Any]:
        validate_provider_endpoint(self.config.endpoint_url, self.allowlist)
        url = f"{self.config.endpoint_url.rstrip('/')}/models"
        try:
            with httpx.Client(timeout=10.0, follow_redirects=False) as client:
                resp = client.get(url, headers=self._get_headers())
                if resp.status_code == 200:
                    data = resp.json()
                    model_ids = [m["id"] for m in data.get("data", [])] if "data" in data else []
                    return {"valid": True, "models": model_ids[:20]}
                return {"valid": False, "status_code": resp.status_code, "error": redact_secrets(resp.text)}
        except Exception as e:
            return {"valid": False, "error": redact_secrets(str(e))}

    def generate_text(
        self,
        prompt: str,
        system_prompt: str = "",
        model: Optional[str] = None,
        max_tokens: int = 4000,
        temperature: float = 0.7,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> ProviderResponse:
        validate_provider_endpoint(self.config.endpoint_url, self.allowlist)
        url = f"{self.config.endpoint_url.rstrip('/')}/chat/completions"
        selected_model = model or self.config.default_drafting_model

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        profile = (
            self.config.model_profiles.get(selected_model, {})
            if isinstance(self.config.model_profiles, dict)
            else {}
        )
        payload: Dict[str, Any] = {
            "model": selected_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        extra_payload = profile.get("extra_payload") if isinstance(profile, dict) else None
        if isinstance(extra_payload, dict):
            payload.update(extra_payload)
        if response_format:
            payload["response_format"] = response_format

        try:
            response = None
            # Retry pre-submission failures (connection errors, 429) and transient gateway
            # errors (502/503/504) with Retry-After + jittered exponential backoff.
            # Read/write timeouts after submission still raise TimeoutError (billing-unknown).
            total_attempts = 1 + self.max_retries
            for attempt_index in range(total_attempts):
                try:
                    with httpx.Client(timeout=120.0, transport=self._transport, follow_redirects=False) as client:
                        response = client.post(url, headers=self._get_headers(), json=payload)
                except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                    if attempt_index < self.max_retries:
                        delay = self._compute_retry_delay(attempt_index)
                        logger.warning(
                            "Provider endpoint unreachable (attempt %d/%d), retrying in %.2fs: %s",
                            attempt_index + 1,
                            total_attempts,
                            delay,
                            redact_secrets(str(e)),
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    raise RuntimeError(
                        f"Provider endpoint could not be reached (connection failed after {total_attempts} attempt(s))."
                    ) from e
                if response.status_code in self.RETRYABLE_STATUS_CODES and attempt_index < self.max_retries:
                    delay = self._compute_retry_delay(attempt_index, response)
                    logger.warning(
                        "Provider returned HTTP %d (attempt %d/%d); retrying in %.2fs",
                        response.status_code,
                        attempt_index + 1,
                        total_attempts,
                        delay,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                break

            if response.status_code == 429:
                raise RuntimeError(
                    f"Provider rate limited (429) after {total_attempts} attempt(s): {redact_secrets(response.text)}"
                )
            if response.status_code != 200:
                safe_err = redact_secrets(response.text)
                raise RuntimeError(f"Provider error ({response.status_code}): {safe_err}")

            data = response.json()
            choices = data.get("choices", [])
            if not choices:
                raise RuntimeError("Provider returned empty choices array.")
            choice = choices[0]
            message = choice.get("message", {})
            content = message.get("content") or ""
            finish_reason = choice.get("finish_reason")
            if not content.strip():
                if finish_reason == "length" and message.get("reasoning_content"):
                    raise RuntimeError(
                        "Provider exhausted max_tokens on reasoning_content and returned empty content. "
                        "Increase max_tokens or disable thinking via model_profiles.extra_payload."
                    )
            usage = data.get("usage", {})
            p_tokens = int(usage.get("prompt_tokens") or 0)
            c_tokens = int(usage.get("completion_tokens") or 0)
            t_tokens = int(usage.get("total_tokens") or (p_tokens + c_tokens))

            # Calculate estimated cost if pricing profile is available
            price_in = safe_decimal(profile.get("pricing_input_per_m"), "0.0")
            price_out = safe_decimal(profile.get("pricing_output_per_m"), "0.0")
            raw_cost = (Decimal(p_tokens) * price_in / Decimal(1000000)) + (
                Decimal(c_tokens) * price_out / Decimal(1000000)
            )
            cost = raw_cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

            return ProviderResponse(
                content=content,
                prompt_tokens=p_tokens,
                completion_tokens=c_tokens,
                total_tokens=t_tokens,
                cost_usd=cost,
                model=selected_model,
                raw_metadata={"id": data.get("id"), "finish_reason": finish_reason},
            )
        except httpx.TimeoutException as e:
            logger.error("Provider request timed out")
            raise TimeoutError("Provider request timed out after submission") from e
        except Exception as e:
            safe_msg = redact_secrets(str(e))
            logger.error(f"Provider call failed: {safe_msg}")
            raise


class FallbackProviderAdapter(BaseProviderAdapter):
    """Wraps an ordered chain of adapters and transparently fails over on errors."""

    def __init__(self, adapters: List[BaseProviderAdapter], task: Optional[str] = None):
        if not adapters:
            raise ValueError("FallbackProviderAdapter requires at least one adapter.")
        super().__init__(adapters[0].config)
        self.adapters = list(adapters)
        self.task = task
        self.last_used_config: ProviderConfig = adapters[0].config

    def validate_credentials(self) -> Dict[str, Any]:
        return self.adapters[0].validate_credentials()

    def get_embedding(self, text: str, model: Optional[str] = None) -> List[float]:
        for idx, adapter in enumerate(self.adapters):
            try:
                use_model = model if idx == 0 else None
                if use_model is None and hasattr(adapter.config, "get_model_for_task"):
                    use_model = adapter.config.get_model_for_task("embedding")
                vec = adapter.get_embedding(text, model=use_model)
                if vec:
                    self.last_used_config = adapter.config
                    return vec
            except Exception as exc:
                logger.warning("Embedding failover from %s: %s", adapter.config.name, redact_secrets(str(exc)))
        return []

    def generate_text(
        self,
        prompt: str,
        system_prompt: str = "",
        model: Optional[str] = None,
        max_tokens: int = 4000,
        temperature: float = 0.7,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> ProviderResponse:
        last_exc: Optional[Exception] = None
        for idx, adapter in enumerate(self.adapters):
            use_model = model if idx == 0 else (
                adapter.config.get_model_for_task(self.task)
                if self.task and hasattr(adapter.config, "get_model_for_task")
                else None
            )
            try:
                resp = adapter.generate_text(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    model=use_model,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    response_format=response_format,
                )
                self.last_used_config = adapter.config
                return resp
            except PermissionError:
                raise
            except Exception as exc:
                last_exc = exc
                if idx + 1 < len(self.adapters):
                    logger.warning(
                        "Provider '%s' failed (%s); failing over to '%s'",
                        adapter.config.name,
                        redact_secrets(str(exc))[:180],
                        self.adapters[idx + 1].config.name,
                    )
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("All configured providers failed.")


class ProviderGateway:
    @staticmethod
    def get_adapter(
        config: Optional[ProviderConfig] = None,
        user=None,
        project=None,
    ) -> BaseProviderAdapter:
        target_user = user or (project.owner if project else None)
        if config is not None and target_user and config.user_id != target_user.pk:
            raise PermissionError("Provider configuration does not belong to the requesting user.")

        if config is None:
            if target_user:
                user_config = (
                    ProviderConfig.objects.filter(user=target_user, is_default=True, is_active=True).first()
                    or ProviderConfig.objects.filter(user=target_user, is_active=True).first()
                )
                if user_config:
                    return ProviderGateway.get_adapter(user_config, user=target_user)

            # Safe Fallback: isolated in-memory mock adapter, never another user's provider
            fake_config = ProviderConfig(
                name="Fallback Mock",
                provider_type=ProviderType.FAKE,
                default_drafting_model="mock-drafting-v1",
            )
            return FakeProviderAdapter(fake_config)

        if config.provider_type == ProviderType.FAKE:
            return FakeProviderAdapter(config)
        elif config.provider_type in (ProviderType.OPENAI_COMPATIBLE, ProviderType.NATIVE):
            return OpenAICompatibleAdapter(config)
        raise ValueError(f"Unsupported provider type: {config.provider_type}")

    @staticmethod
    def get_adapter_with_fallback(
        user=None,
        project=None,
        task: Optional[str] = None,
        primary_config: Optional[ProviderConfig] = None,
    ) -> BaseProviderAdapter:
        """Builds an adapter using per-task role override + ordered fallback chain of active user providers."""
        target_user = user or (project.owner if project else None)
        if not target_user:
            return ProviderGateway.get_adapter(config=primary_config, user=None, project=project)

        active_configs = list(
            ProviderConfig.objects.filter(user=target_user, is_active=True).order_by("-is_default", "name")
        )
        if not active_configs:
            return ProviderGateway.get_adapter(config=primary_config, user=target_user, project=project)

        ordered: List[ProviderConfig] = []
        chosen_id = None
        if primary_config is not None:
            if primary_config.user_id != target_user.pk:
                raise PermissionError("Provider configuration does not belong to the requesting user.")
            ordered.append(primary_config)
            chosen_id = str(primary_config.id)
        elif project is not None and task:
            overrides = getattr(project, "auto_run_role_providers", None) or {}
            override_id = str(overrides.get(task) or "").strip()
            if override_id:
                match = next((c for c in active_configs if str(c.id) == override_id), None)
                if match:
                    ordered.append(match)
                    chosen_id = override_id

        for cfg in active_configs:
            if str(cfg.id) != chosen_id:
                ordered.append(cfg)

        adapters: List[BaseProviderAdapter] = []
        for cfg in ordered:
            try:
                adapters.append(ProviderGateway.get_adapter(cfg, user=target_user))
            except Exception as exc:
                logger.warning("Skipping unusable provider '%s': %s", cfg.name, redact_secrets(str(exc)))
        if not adapters:
            return ProviderGateway.get_adapter(user=target_user, project=project)
        if len(adapters) == 1:
            return adapters[0]
        return FallbackProviderAdapter(adapters, task=task)
