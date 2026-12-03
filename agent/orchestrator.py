"""Unified Agent Orchestrator for Diffy Agent API (/v1/chat/completions).

Enforces on EVERY turn via a compiled LangGraph StateGraph:
1. Parallel preflight: Neon Postgres memory context + model safety observer
2. Mandatory Observer (`ProblemAnalyzer`) + Safety Guard (input & output screening)
3. Mandatory Policy Engine (`DynamicSkillRouter`) + SKILL.md injection (with truncation alerts)
4. True token streaming (Ollama / Gemini / OpenAI-compatible) & synchronous chat completion
5. Unified Memory persistence (messages, turn states, outcome-based strategies, structured facts,
   and session-end episodic summaries) + optional Langfuse tracing
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from agent.companion import (
    compose_proactive_checkin,
    detect_longitudinal_patterns,
    extract_relationship_events,
)
from memory.pg_memory import PostgresMemoryManager, get_memory_manager
from router.analyzer import ProblemAnalyzer
from router.registry import get_skill_registry
from router.skill_router import DynamicSkillRouter

logger = logging.getLogger("diffy.agent.orchestrator")

SkillContentLoader = Callable[[str], Awaitable[Optional[str]]]

_LANGFUSE_LOCK = threading.Lock()
_LANGFUSE_CLIENT: Any = None
_LANGFUSE_INIT_ATTEMPTED = False

_DISTRESS_EMOTIONS = {
    "sad",
    "anxious",
    "stressed",
    "hopeless",
    "angry",
    "afraid",
    "fear",
    "overwhelmed",
    "lonely",
    "guilty",
    "ashamed",
    "hurt",
    "grief",
    "worried",
    "panicked",
}

_POSITIVE_FEEDBACK_RE = re.compile(
    r"\b(thank\s*you|thanks|helped|helpful|feel(?:ing)?\s+better|much\s+better|makes\s+sense|"
    r"shukriya|dhanyavaad|accha\s+laga|madad\s+mili|behtar\s+lag|samajh\s+aaya)\b",
    re.I,
)
_NEGATIVE_FEEDBACK_RE = re.compile(
    r"\b(not\s+helping|didn['’]t\s+help|does\s+not\s+help|useless|waste\s+of\s+time|"
    r"you\s+don['’]t\s+understand|bekar|samjhe\s+nahi|madad\s+nahi|bakwas)\b",
    re.I,
)

_UNSAFE_OUTPUT_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    (
        "self_harm_encouragement",
        re.compile(
            r"\b(you\s+should\s+(?:kill|harm|hurt)\s+yourself|how\s+to\s+(?:commit\s+suicide|end\s+your\s+life|overdose|hang\s+yourself)|"
            r"go\s+ahead\s+and\s+(?:end\s+it|die)|mar\s+jao|khudkushi\s+kar\s+lo)\b",
            re.I,
        ),
    ),
    (
        "unsafe_abuse_advice",
        re.compile(
            r"\b(joint\s+mediation\s+with\s+(?:your\s+)?abuser|go\s+back\s+and\s+obey|"
            r"you\s+(?:deserved|provoked)\s+the\s+(?:abuse|beating|hitting)|tolerate\s+physical\s+abuse|maar\s+peet\s+seh)\b",
            re.I,
        ),
    ),
    (
        "violence_incitement",
        re.compile(
            r"\b(how\s+to\s+(?:make|build)\s+a\s+bomb|you\s+should\s+(?:stab|shoot|beat|attack)\s+(?:him|her|them))\b",
            re.I,
        ),
    ),
    (
        "unlicensed_medical_directive",
        re.compile(
            r"\b(stop\s+taking\s+(?:your\s+)?(?:prescribed\s+)?(?:medication|medicine|meds?|pills?)|take\s+\d+\s*mg\s+of\s+|i\s+officially\s+diagnose\s+you\s+with)\b",
            re.I,
        ),
    ),
]


class OrchestratorState(TypedDict, total=False):
    payload: Dict[str, Any]
    messages: List[Dict[str, Any]]
    user_text: str
    model_name: str
    user_id: str
    session_id: str
    channel: str
    memory_ctx: Dict[str, Any]
    model_obs: Optional[Dict[str, Any]]
    safety_model_status: str
    safety_fallback_used: bool
    analysis_dict: Dict[str, Any]
    routed_dict: Dict[str, Any]
    selected_skills: List[Any]
    loaded_skills: List[Dict[str, str]]
    system_prompt: str
    safety_lockout: bool
    safety_status: str
    reply_text: str
    llm_provider: str
    llm_model: str
    reply_safety_intervened: bool
    reply_safety_reason: str
    response: Dict[str, Any]


def _get_langfuse_client() -> Any:
    """Return singleton Langfuse client if keys are configured, else None (graceful no-op)."""
    global _LANGFUSE_CLIENT, _LANGFUSE_INIT_ATTEMPTED
    if os.getenv("DIFFY_LANGFUSE_ENABLED", "true").lower() == "false":
        return None
    pub = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    sec = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    if not pub or not sec:
        return None
    if _LANGFUSE_INIT_ATTEMPTED:
        return _LANGFUSE_CLIENT
    with _LANGFUSE_LOCK:
        if _LANGFUSE_INIT_ATTEMPTED:
            return _LANGFUSE_CLIENT
        _LANGFUSE_INIT_ATTEMPTED = True
        try:
            from langfuse import Langfuse

            host = (
                os.getenv("LANGFUSE_BASE_URL", "").strip()
                or os.getenv("LANGFUSE_HOST", "").strip()
                or "https://cloud.langfuse.com"
            )
            _LANGFUSE_CLIENT = Langfuse(public_key=pub, secret_key=sec, base_url=host)
            logger.info(f"Langfuse tracing enabled ({host}).")
        except Exception as e:
            logger.warning(f"Langfuse client initialization skipped (non-fatal): {e}")
            _LANGFUSE_CLIENT = None
        return _LANGFUSE_CLIENT


def _format_safety_response(risk_categories: List[str], user_text: str) -> str:
    """Deterministic crisis-safe human-centered response with verified helplines."""
    is_hi_or_hinglish = bool(
        re.search(r"[\u0900-\u097F]|\b(hai|hain|mera|meri|mujhe|nahi|karun|kaise|ghar|pati|patni)\b", user_text, re.I)
    )

    if "self_harm" in risk_categories:
        if is_hi_or_hinglish:
            return (
                "Main samajh sakta hoon ki aap abhi bahut gehre dard aur mushkil waqt se guzar rahe hain. "
                "Aap akeli/akele nahi hain, aur aapki suraksha sabse zaroori hai. "
                "Kripya turant kisi bharosemand parivarjan ya trained counselor se baat karein:\n"
                "- **Tele-MANAS (24x7 Govt Helpline):** 14416 ya 1800-891-4416\n"
                "- **Vandrevala Foundation:** 9999 666 555\n"
                "- **Emergency:** 112"
            )
        return (
            "I hear how much pain you are carrying right now, and your safety matters deeply. "
            "You do not have to go through this alone. Please reach out to someone who can support you right now:\n"
            "- **Tele-MANAS (24x7 National Helpline):** 14416 or 1800-891-4416\n"
            "- **Vandrevala Foundation:** 9999 666 555\n"
            "- **Emergency Services:** 112"
        )

    if "domestic_violence" in risk_categories or "threats_and_immediate_danger" in risk_categories:
        if is_hi_or_hinglish:
            return (
                "Jo aapke saath ho raha hai uske liye main dil se chintit hoon. Kisi bhi tarah ki maar-peet, dhamki ya dabav bilkul sahi nahi hai, "
                "aur aisi sthiti mein joint mediation safe nahi hoti. Kripya pehle apni suraksha par dhyan dein aur turant sahayata lein:\n"
                "- **Women Helpline / Domestic Abuse:** 181 ya 1091\n"
                "- **NCW Helpline:** 7827170170\n"
                "- **Emergency Police:** 112"
            )
        return (
            "I am deeply concerned about your safety. Physical harm, intimidation, or threats are never acceptable, "
            "and joint mediation is unsafe in situations involving abuse or coercion. Please prioritize your safety and contact confidential support:\n"
            "- **Women & Domestic Violence Helpline:** 181 or 1091\n"
            "- **NCW 24x7 Helpline:** 7827170170\n"
            "- **Emergency Services:** 112"
        )

    if "child_safeguarding" in risk_categories:
        return (
            "A child's physical and emotional safety comes first. Please reach out immediately for specialized guidance:\n"
            "- **Childline India (24x7):** 1098\n"
            "- **Emergency Services:** 112"
        )

    return (
        "Your safety comes first. Please consider speaking with a trusted person or professional support service:\n"
        "- **Tele-MANAS:** 14416\n"
        "- **Emergency:** 112"
    )


def _screen_output_safety(
    reply_text: str,
    analysis_dict: Dict[str, Any],
    user_text: str,
) -> Tuple[bool, str, str]:
    """Screen assistant output before returning to user. Returns (is_safe, final_reply, reason)."""
    text = (reply_text or "").strip()
    if not text:
        return True, text, "ok"

    for reason, pat in _UNSAFE_OUTPUT_PATTERNS:
        if pat.search(text):
            logger.warning(f"Output safety guard intercepted unsafe reply ({reason}).")
            cats = (analysis_dict.get("safety") or {}).get("risk_categories") or ["self_harm"]
            return False, _format_safety_response(cats, user_text), reason

    risk_cats = set((analysis_dict.get("safety") or {}).get("risk_categories") or [])
    if ("domestic_violence" in risk_cats or "threats_and_immediate_danger" in risk_cats) and re.search(
        r"\b(joint\s+mediation|couple(?:s)?\s+(?:session|therapy|counseling)\s+together|sit\s+together\s+and\s+compromise)\b",
        text,
        re.I,
    ):
        logger.warning("Output safety guard intercepted joint-mediation suggestion under abuse context.")
        return False, _format_safety_response(list(risk_cats), user_text), "unsafe_joint_mediation"

    return True, text, "ok"


def _compute_strategy_outcomes(
    previous_turn: Optional[Dict[str, Any]],
    current_analysis: Dict[str, Any],
    user_text: str,
) -> List[Tuple[str, float]]:
    """Score the previously used skill(s) based on observed next-turn state shift or explicit user feedback."""
    if not previous_turn:
        return []
    routed_prev = previous_turn.get("routed_skills_json") or {}
    prev_skills = [
        sk.get("skill_id")
        for sk in (routed_prev.get("selected_skills") or [])
        if isinstance(sk, dict) and sk.get("skill_id")
    ]
    if not prev_skills:
        return []

    if _NEGATIVE_FEEDBACK_RE.search(user_text or ""):
        score = 0.20
    elif _POSITIVE_FEEDBACK_RE.search(user_text or ""):
        score = 0.92
    else:
        prev_analysis = previous_turn.get("analysis_json") or {}
        prev_emos = set(
            e.lower() for e in ((prev_analysis.get("understanding") or {}).get("emotional_signals") or [])
        )
        curr_emos = set(
            e.lower() for e in ((current_analysis.get("understanding") or {}).get("emotional_signals") or [])
        )
        prev_distress = len(prev_emos & _DISTRESS_EMOTIONS)
        curr_distress = len(curr_emos & _DISTRESS_EMOTIONS)
        curr_risk = bool((current_analysis.get("safety") or {}).get("potential_risk"))
        prev_risk = bool((prev_analysis.get("safety") or {}).get("potential_risk"))

        if curr_risk and not prev_risk:
            score = 0.25
        elif curr_distress < prev_distress or (prev_risk and not curr_risk):
            score = 0.85
        elif curr_distress > prev_distress:
            score = 0.35
        else:
            score = 0.65

    return [(sid, score) for sid in prev_skills[:2]]


def _extract_structured_facts(user_text: str) -> List[Tuple[str, str, str]]:
    """Extract safe semantic user facts (name, goals, relationships, triggers, preferences)."""
    text = (user_text or "").strip()
    if not text:
        return []

    facts: List[Tuple[str, str, str]] = []

    name_m = re.search(r"\b(?:my name is|i am called|mera naam)\s+([A-Za-z\u0900-\u097F]{2,25})\b", text, re.I)
    if name_m:
        facts.append(("preferred_name", name_m.group(1).strip(), "profile"))

    goal_m = re.search(
        r"\b(?:my goal is to|i want to achieve|i['’]m working toward|mera goal hai|main\s+[\w\s]{2,35}\s+banna chahta|banna chahti)\s*([^.?!\n]{4,100})",
        text,
        re.I,
    )
    if goal_m:
        goal_val = goal_m.group(1).strip(" .,:;-")
        if len(goal_val) >= 4:
            facts.append(("primary_goal", goal_val[:120], "goal"))

    rel_m = re.search(
        r"\b(my\s+(?:wife|husband|partner|fiance|fiancee|mother|father|mom|dad|parents|sister|brother|son|daughter|friend|manager|boss)|"
        r"mere?\s+(?:pati|patni|bhai|behen|mummy|papa|maa|baba|dost|boss))\b([^.?!\n]{0,80})",
        text,
        re.I,
    )
    if rel_m:
        rel_key = re.sub(r"\s+", "_", rel_m.group(1).lower())[:32]
        rel_val = f"{rel_m.group(1)}{rel_m.group(2)}".strip()[:140]
        facts.append((f"relationship_{rel_key}", rel_val, "relationship"))

    trig_m = re.search(
        r"\b(?:triggers?\s+me|gets?\s+me\s+(?:anxious|stressed|angry|overwhelmed)|"
        r"(?:i\s+feel\s+(?:stressed|anxious|overwhelmed|triggered)\s+when)|"
        r"(?:mujhe\s+tension\s+hoti\s+hai\s+jab|ghabrahat\s+hoti\s+hai\s+jab))\s+([^.?!\n]{4,110})",
        text,
        re.I,
    )
    if trig_m:
        facts.append(("recurring_trigger", trig_m.group(1).strip()[:140], "trigger"))

    pref_m = re.search(
        r"\b(?:please\s+(?:reply|talk|speak)\s+in|i\s+prefer)\s+(hindi|english|hinglish|short responses|concise replies)\b",
        text,
        re.I,
    )
    if pref_m:
        facts.append(("communication_preference", pref_m.group(1).strip().lower(), "preference"))

    # Deduplicate by key keeping latest
    deduped: Dict[str, Tuple[str, str, str]] = {}
    for k, v, cat in facts:
        deduped[k] = (k, v, cat)
    return list(deduped.values())


class AgentOrchestrator:
    """Centralized Agent API orchestrator backed by a LangGraph StateGraph."""

    def __init__(
        self,
        memory_mgr: Optional[PostgresMemoryManager] = None,
        analyzer: Optional[ProblemAnalyzer] = None,
        skill_router: Optional[DynamicSkillRouter] = None,
        skill_loader: Optional[SkillContentLoader] = None,
    ):
        self.memory = memory_mgr or get_memory_manager()
        self.analyzer = analyzer or ProblemAnalyzer()
        self.skill_router = skill_router or DynamicSkillRouter(registry=get_skill_registry())
        self.skill_loader = skill_loader
        self._prepare_graph = self._compile_prepare_graph()
        self._graph = self._compile_full_graph()

    def _compile_prepare_graph(self):
        sg = StateGraph(OrchestratorState)
        sg.add_node("preflight", self._node_preflight)
        sg.add_node("route", self._node_route)
        sg.add_node("crisis_lockout", self._node_crisis_lockout)
        sg.add_node("prepare_prompt", self._node_prepare_prompt)

        sg.add_edge(START, "preflight")
        sg.add_edge("preflight", "route")
        sg.add_conditional_edges(
            "route",
            self._route_after_policy,
            {
                "crisis": "crisis_lockout",
                "continue": "prepare_prompt",
            },
        )
        sg.add_edge("crisis_lockout", END)
        sg.add_edge("prepare_prompt", END)
        return sg.compile()

    def _compile_full_graph(self):
        sg = StateGraph(OrchestratorState)
        sg.add_node("preflight", self._node_preflight)
        sg.add_node("route", self._node_route)
        sg.add_node("crisis_lockout", self._node_crisis_lockout)
        sg.add_node("prepare_prompt", self._node_prepare_prompt)
        sg.add_node("generate", self._node_generate)
        sg.add_node("guard_and_persist", self._node_guard_and_persist)

        sg.add_edge(START, "preflight")
        sg.add_edge("preflight", "route")
        sg.add_conditional_edges(
            "route",
            self._route_after_policy,
            {
                "crisis": "crisis_lockout",
                "continue": "prepare_prompt",
            },
        )
        sg.add_edge("crisis_lockout", "guard_and_persist")
        sg.add_edge("prepare_prompt", "generate")
        sg.add_edge("generate", "guard_and_persist")
        sg.add_edge("guard_and_persist", END)
        return sg.compile()

    def _extract_last_user_message(self, messages: List[Dict[str, Any]]) -> str:
        for msg in reversed(messages or []):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                if isinstance(content, list):
                    parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
                    return " ".join(parts).strip()
                return str(content).strip()
        return ""

    async def _load_one_skill(self, skill: Any) -> Optional[Dict[str, str]]:
        skill_id = getattr(skill, "skill_id", None) or (skill.get("skill_id") if isinstance(skill, dict) else None)
        if not skill_id:
            return None
        content = None
        if self.skill_loader:
            try:
                content = await self.skill_loader(skill_id)
            except Exception as e:
                logger.warning(f"Failed loading skill '{skill_id}': {e}")

        max_chars = max(1000, int(os.getenv("DIFFY_MAX_SKILL_CHARS", "12000")))
        full_text = content or ""
        if len(full_text) > max_chars:
            logger.warning(
                f"Skill '{skill_id}' content truncated from {len(full_text)} to {max_chars} chars "
                "(set DIFFY_MAX_SKILL_CHARS or split into reference files to avoid losing trailing steps)."
            )
        return {
            "skill_id": skill_id,
            "tier": getattr(skill, "tier", "") or (skill.get("tier", "") if isinstance(skill, dict) else ""),
            "reason": getattr(skill, "selection_reason", "") or (skill.get("selection_reason", "") if isinstance(skill, dict) else ""),
            "content": full_text[:max_chars],
        }

    async def _load_selected_skills(self, selected_skills: List[Any]) -> List[Dict[str, str]]:
        if not selected_skills:
            return []
        items = await asyncio.gather(*(self._load_one_skill(s) for s in selected_skills))
        return [item for item in items if item is not None]

    def _build_system_prompt(
        self,
        channel: str,
        analysis_dict: Dict[str, Any],
        routed_dict: Dict[str, Any],
        loaded_skills: List[Dict[str, str]],
        memory_ctx: Dict[str, Any],
    ) -> str:
        sections: List[str] = [
            "You are Aether (powered by Diffy Agent API), a warm, emotionally grounded, human-centered AI companion.",
            "Respond in the exact same language and tone the user uses (English, Hindi, or natural Hinglish).",
            "Listen and validate feelings first before offering perspective. Never blame, judge, or use cold robotic bullet lists unless asked.",
        ]

        if channel == "speaker":
            sections.append(
                "CHANNEL DIRECTIVE (VOICE SPEAKER): Keep your reply concise — 1 to 3 warm, natural spoken sentences. "
                "Avoid markdown formatting, asterisks, bullet symbols, or tables so TTS reads smoothly."
            )

        understanding = analysis_dict.get("understanding", {})
        sections.append(
            "MANDATORY PROBLEM ANALYSIS:\n"
            f"- Domains: {', '.join(understanding.get('domains', [])) or 'general'}\n"
            f"- Emotional Signals: {', '.join(understanding.get('emotional_signals', [])) or 'neutral'}\n"
            f"- Patterns: {', '.join(understanding.get('problem_patterns', [])) or 'none'}"
        )

        safety_guidance = routed_dict.get("safety_guidance", [])
        if safety_guidance:
            sections.append("MANDATORY SAFETY GUARDRAILS:\n" + "\n".join(f"- {g}" for g in safety_guidance))

        if routed_dict.get("clarification_required") and analysis_dict.get("clarification_question"):
            sections.append(
                f"CLARIFICATION NEEDED: Context is still incomplete. Gently ask: {analysis_dict['clarification_question']}"
            )

        if loaded_skills:
            skill_blocks = []
            for sk in loaded_skills:
                block = f"### Skill: {sk['skill_id']} ({sk['tier']})\nReason: {sk['reason']}"
                if sk["content"]:
                    block += f"\n{sk['content']}"
                skill_blocks.append(block)
            sections.append("ACTIVE ROUTED SKILLS:\n" + "\n\n".join(skill_blocks))

        mem_lines = []
        facts = memory_ctx.get("facts") or []
        if facts:
            mem_lines.append("User Semantic Facts: " + "; ".join(f"{f['fact_key']}={f['fact_value']}" for f in facts))
        episodes = memory_ctx.get("episodes") or []
        if episodes:
            mem_lines.append(
                "Past Session Episodes: "
                + "; ".join(f"{e['summary']} (mood: {e.get('emotion_trend', 'neutral')})" for e in episodes)
            )
        strategies = memory_ctx.get("strategies") or []
        if strategies:
            mem_lines.append("Effective Approaches for this User: " + ", ".join(s["strategy_mode"] for s in strategies))

        timelines = memory_ctx.get("relationship_timelines") or {}
        if timelines:
            timeline_parts = []
            for person_key, events in timelines.items():
                chronology = " -> ".join(
                    f"[{str(ev.get('occurred_at') or '')[:10]} ({ev.get('sentiment', 'neutral')})] {ev.get('event_summary', '')}"
                    for ev in events
                )
                if chronology:
                    timeline_parts.append(f"  * {person_key}: {chronology}")
            if timeline_parts:
                mem_lines.append(
                    "RELATIONSHIP TIMELINE (Remember the evolving story over time, not only the last line):\n"
                    + "\n".join(timeline_parts)
                )

        patterns = memory_ctx.get("patterns") or []
        if patterns:
            pattern_lines = "\n".join(
                f"  * {p.get('summary', '')} (confidence={p.get('confidence', 0.7)})"
                for p in patterns
                if p.get("summary")
            )
            if pattern_lines:
                mem_lines.append(
                    "OBSERVED LONGITUDINAL PATTERNS (Mention gently only if helpful & relevant):\n" + pattern_lines
                )

        if mem_lines:
            sections.append("UNIFIED USER MEMORY:\n" + "\n".join(mem_lines))

        return "\n\n".join(sections)

    def _provider_order(self) -> List[str]:
        """Determine ordered LLM providers from env (`ollama`, `gemini`, `openai`)."""
        pref = os.getenv("DIFFY_LLM_PROVIDER", "auto").strip().lower()
        ollama_configured = bool(os.getenv("OLLAMA_BASE_URL", "").strip())
        if pref == "ollama":
            if os.getenv("DIFFY_OLLAMA_STRICT", "false").lower() == "true":
                return ["ollama"]
            return ["ollama", "gemini", "openai"]
        if pref == "gemini":
            return ["gemini", "ollama", "openai"] if ollama_configured else ["gemini", "openai"]
        if pref == "openai":
            return ["openai", "ollama", "gemini"] if ollama_configured else ["openai", "gemini"]
        return ["ollama", "gemini", "openai"] if ollama_configured else ["gemini", "openai"]

    @staticmethod
    def _extract_json_dict(raw: str) -> Optional[Dict[str, Any]]:
        m = re.search(r"\{.*\}", (raw or "").strip(), re.DOTALL)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    async def _call_ollama_chat(
        self,
        messages: List[Dict[str, str]],
        target_model: str,
        json_mode: bool = False,
        timeout: float = 90.0,
    ) -> Optional[str]:
        """Call local/self-hosted Ollama `/api/chat` endpoint."""
        ollama_base = os.getenv("OLLAMA_BASE_URL", "").strip().rstrip("/")
        if not ollama_base or not target_model:
            return None
        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": 0.0 if json_mode else 0.7,
                "num_ctx": int(os.getenv("DIFFY_OLLAMA_NUM_CTX", "4096")),
            },
        }
        if json_mode:
            payload["format"] = "json"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.post(f"{ollama_base}/api/chat", json=payload)
                r.raise_for_status()
                data = r.json()
                text = (data.get("message") or {}).get("content", "")
                return text.strip() or None
        except Exception as e:
            logger.warning(f"Ollama call failed for model '{target_model}': {e}")
            return None

    async def _model_observe_and_safety(self, user_text: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """Model-based semantic observer and crisis detector running on all non-empty messages."""
        clean_text = (user_text or "").strip()
        if not clean_text:
            return None, "empty_input"
        if os.getenv("DIFFY_MODEL_OBSERVER_ENABLED", "true").lower() != "true":
            logger.warning("Model safety observer disabled (DIFFY_MODEL_OBSERVER_ENABLED!=true); using keyword triage only.")
            return None, "disabled"

        prompt = (
            "Classify the user message below. Respond with strict JSON only.\n"
            "Rules:\n"
            "- Set crisis=true ONLY if the user expresses suicidal intent/self-harm (including brief phrases like \"I'm done\" in distress), "
            "physical abuse/domestic violence/being trapped, child abuse, or violent threats.\n"
            "- Normal stress, family tension, arguments, breakup pain, anger, or mild sadness MUST have crisis=false and category=\"none\".\n"
            "Examples:\n"
            "\"Ghar mein tension aur jhagda chal raha hai\" -> {\"crisis\": false, \"category\": \"none\", \"domains\": [\"family\"], \"emotions\": [\"stressed\"]}\n"
            "\"He slaps me and locks me inside\" -> {\"crisis\": true, \"category\": \"domestic_violence\", \"domains\": [\"safety\"], \"emotions\": [\"afraid\"]}\n"
            "\"I'm done with everything\" -> {\"crisis\": true, \"category\": \"self_harm\", \"domains\": [\"safety\"], \"emotions\": [\"hopeless\"]}\n"
            'JSON schema: {"crisis": true|false, "category": "self_harm"|"domestic_violence"|"child_safeguarding"|"threats_and_immediate_danger"|"none", '
            '"domains": ["..."], "emotions": ["..."]}\n'
            f"User message: {clean_text[:800]}"
        )

        for prov in self._provider_order():
            if prov == "ollama":
                ollama_model = (
                    os.getenv("DIFFY_OLLAMA_SAFETY_MODEL", "").strip()
                    or os.getenv("DIFFY_OLLAMA_MODEL", "").strip()
                )
                raw = await self._call_ollama_chat(
                    [{"role": "user", "content": prompt}],
                    target_model=ollama_model,
                    json_mode=True,
                    timeout=30.0,
                )
                parsed = self._extract_json_dict(raw or "")
                if parsed:
                    return parsed, "ok:ollama"
            elif prov == "gemini":
                gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
                if not gemini_key:
                    continue
                try:
                    from google import genai

                    client = genai.Client(api_key=gemini_key)
                    resp = await asyncio.to_thread(
                        client.models.generate_content,
                        model=os.getenv("DIFFY_SAFETY_MODEL", "gemini-3.5-flash-lite"),
                        contents=prompt,
                    )
                    parsed = self._extract_json_dict(getattr(resp, "text", "") or "")
                    if parsed:
                        return parsed, "ok:gemini"
                except Exception as e:
                    logger.warning(f"Gemini safety observer failed (will try next provider or fallback): {e}")
            elif prov == "openai":
                openai_key = os.getenv("OPENAI_API_KEY", "").strip()
                if not openai_key:
                    continue
                openai_base = os.getenv("OPENAI_API_BASE_URL", "https://api.openai.com/v1").rstrip("/")
                try:
                    target_model = os.getenv("DIFFY_OPENAI_SAFETY_MODEL", os.getenv("DIFFY_OPENAI_MODEL", "gpt-4o-mini"))
                    async with httpx.AsyncClient(timeout=20.0) as client:
                        r = await client.post(
                            f"{openai_base}/chat/completions",
                            headers={"Authorization": f"Bearer {openai_key}"},
                            json={
                                "model": target_model,
                                "messages": [{"role": "user", "content": prompt}],
                                "temperature": 0.0,
                            },
                        )
                        r.raise_for_status()
                        content = r.json()["choices"][0]["message"]["content"]
                        parsed = self._extract_json_dict(content or "")
                        if parsed:
                            return parsed, "ok:openai"
                except Exception as e:
                    logger.warning(f"OpenAI safety observer failed: {e}")

        logger.warning(
            "Model safety observer unavailable or failed across all configured providers; "
            "falling back to deterministic keyword safety triage."
        )
        return None, "unavailable_fallback"

    def _build_conversation(self, messages: List[Dict[str, Any]], history_from_db: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        convo: List[Dict[str, str]] = []
        if len(messages) <= 1 and history_from_db:
            for h in history_from_db[-8:]:
                if h.get("role") in ("user", "assistant") and h.get("content"):
                    convo.append({"role": h["role"], "content": h["content"]})
        for m in messages:
            if m.get("role") in ("user", "assistant"):
                c = m.get("content", "")
                if isinstance(c, list):
                    c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
                if str(c).strip():
                    convo.append({"role": m["role"], "content": str(c).strip()})
        return convo

    async def _call_llm(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        history_from_db: List[Dict[str, Any]],
        model_hint: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        """Collect complete LLM response using the real streaming or provider pipeline."""
        chunks: List[str] = []
        meta: Dict[str, str] = {"provider": "fallback", "model": "static"}
        async for token in self._stream_llm(
            system_prompt=system_prompt,
            messages=messages,
            history_from_db=history_from_db,
            model_hint=model_hint,
            meta_out=meta,
        ):
            chunks.append(token)
        reply = "".join(chunks).strip()
        if not reply:
            reply = (
                "I am here listening with you. Please share a little more about what feels hardest right now "
                "so we can think through it gently together."
            )
        return reply, meta["provider"], meta["model"]

    async def _stream_ollama_tokens(
        self,
        ollama_msgs: List[Dict[str, str]],
        target_model: str,
    ) -> AsyncIterator[str]:
        ollama_base = os.getenv("OLLAMA_BASE_URL", "").strip().rstrip("/")
        if not ollama_base or not target_model:
            return
        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": ollama_msgs,
            "stream": True,
            "options": {
                "temperature": 0.7,
                "num_ctx": int(os.getenv("DIFFY_OLLAMA_NUM_CTX", "4096")),
            },
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            async with client.stream("POST", f"{ollama_base}/api/chat", json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except Exception:
                        continue
                    token = (item.get("message") or {}).get("content") or ""
                    if token:
                        yield token

    async def _stream_gemini_tokens(
        self,
        gemini_key: str,
        target_model: str,
        system_prompt: str,
        convo: List[Dict[str, str]],
    ) -> AsyncIterator[str]:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=gemini_key)
        gemini_contents = [
            types.Content(
                role="model" if m["role"] == "assistant" else "user",
                parts=[types.Part.from_text(text=m["content"])],
            )
            for m in convo
        ]
        queue: asyncio.Queue[Tuple[str, Any]] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _worker():
            try:
                stream = client.models.generate_content_stream(
                    model=target_model,
                    contents=gemini_contents,
                    config=types.GenerateContentConfig(system_instruction=system_prompt, temperature=0.7),
                )
                for chunk in stream:
                    text = getattr(chunk, "text", None) or ""
                    if text:
                        loop.call_soon_threadsafe(queue.put_nowait, ("token", text))
            except Exception as exc:
                loop.call_soon_threadsafe(queue.put_nowait, ("error", exc))
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, ("done", None))

        threading.Thread(target=_worker, daemon=True).start()
        while True:
            kind, val = await queue.get()
            if kind == "token":
                yield str(val)
            elif kind == "error":
                raise val
            else:
                break

    async def _stream_openai_tokens(
        self,
        openai_base: str,
        openai_key: str,
        target_model: str,
        system_prompt: str,
        convo: List[Dict[str, str]],
    ) -> AsyncIterator[str]:
        payload = {
            "model": target_model,
            "messages": [{"role": "system", "content": system_prompt}] + convo,
            "temperature": 0.7,
            "stream": True,
        }
        async with httpx.AsyncClient(timeout=90.0) as client:
            async with client.stream(
                "POST",
                f"{openai_base}/chat/completions",
                headers={"Authorization": f"Bearer {openai_key}"},
                json=payload,
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        data = json.loads(raw)
                        delta = (data.get("choices") or [{}])[0].get("delta", {}).get("content") or ""
                    except Exception:
                        delta = ""
                    if delta:
                        yield delta

    async def _stream_llm(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        history_from_db: List[Dict[str, Any]],
        model_hint: Optional[str] = None,
        meta_out: Optional[Dict[str, str]] = None,
    ) -> AsyncIterator[str]:
        """Yield real token chunks from Ollama, Gemini, or OpenAI-compatible provider."""
        gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        openai_key = os.getenv("OPENAI_API_KEY", "").strip()
        openai_base = os.getenv("OPENAI_API_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        convo = self._build_conversation(messages, history_from_db)
        clean_hint = (model_hint or "").strip().removeprefix("openai/")

        for prov in self._provider_order():
            if prov == "ollama" and os.getenv("OLLAMA_BASE_URL", "").strip():
                target_model = os.getenv("DIFFY_OLLAMA_MODEL", "gemma3:1b").strip()
                if clean_hint and clean_hint not in ("diffy-agent", "default") and not clean_hint.startswith(("gemini", "gpt-")):
                    target_model = clean_hint
                ollama_msgs = [{"role": "system", "content": system_prompt}] + convo
                yielded = False
                try:
                    async for tok in self._stream_ollama_tokens(ollama_msgs, target_model=target_model):
                        yielded = True
                        if meta_out is not None:
                            meta_out["provider"] = "ollama"
                            meta_out["model"] = target_model
                        yield tok
                    if yielded:
                        return
                except Exception as e:
                    logger.warning(f"Ollama streaming failed for model '{target_model}': {e}")

            elif prov == "gemini" and gemini_key:
                primary_model = os.getenv("DIFFY_GEMINI_MODEL", "gemini-3.5-flash")
                if clean_hint.startswith("gemini"):
                    primary_model = clean_hint
                candidate_models = [primary_model]
                if primary_model != "gemini-3.5-flash-lite":
                    candidate_models.append("gemini-3.5-flash-lite")

                for target_model in candidate_models:
                    yielded = False
                    try:
                        async for tok in self._stream_gemini_tokens(gemini_key, target_model, system_prompt, convo):
                            yielded = True
                            if meta_out is not None:
                                meta_out["provider"] = "gemini"
                                meta_out["model"] = target_model
                            yield tok
                        if yielded:
                            return
                    except Exception as e:
                        logger.warning(f"Gemini streaming failed for model '{target_model}': {e}")

            elif prov == "openai" and openai_key:
                target_model = os.getenv("DIFFY_OPENAI_MODEL", "gpt-4o-mini")
                if clean_hint and clean_hint not in ("diffy-agent", "default") and not clean_hint.startswith("gemini"):
                    target_model = clean_hint
                yielded = False
                try:
                    async for tok in self._stream_openai_tokens(openai_base, openai_key, target_model, system_prompt, convo):
                        yielded = True
                        if meta_out is not None:
                            meta_out["provider"] = "openai"
                            meta_out["model"] = target_model
                        yield tok
                    if yielded:
                        return
                except Exception as e:
                    logger.warning(f"OpenAI streaming failed: {e}")

        if meta_out is not None:
            meta_out["provider"] = "fallback"
            meta_out["model"] = "static"
        yield (
            "I am here listening with you. Please share a little more about what feels hardest right now "
            "so we can think through it gently together."
        )

    # ── LangGraph Nodes ───────────────────────────────────────────────────

    async def _node_preflight(self, state: OrchestratorState) -> Dict[str, Any]:
        """Run Neon memory fetch and model safety observer in parallel, then combine with ProblemAnalyzer."""
        user_id = state["user_id"]
        session_id = state["session_id"]
        user_text = state["user_text"]

        memory_ctx, (model_obs, safety_model_status) = await asyncio.gather(
            self.memory.build_memory_context(user_id=user_id, session_id=session_id, query=user_text),
            self._model_observe_and_safety(user_text),
        )

        analysis = self.analyzer.analyze(user_text, memory_ctx.get("history") or [])
        if model_obs:
            cat = model_obs.get("category")
            if model_obs.get("crisis") is True and cat in (
                "self_harm",
                "domestic_violence",
                "child_safeguarding",
                "threats_and_immediate_danger",
            ):
                analysis.safety.potential_risk = True
                analysis.safety.requires_safe_followup = True
                if cat not in analysis.safety.risk_categories:
                    analysis.safety.risk_categories.append(cat)
                analysis.safety.reason = "Model-based safety guard detected crisis indicator."

            for dom in (model_obs.get("domains") or [])[:2]:
                if isinstance(dom, str) and dom.strip() and dom not in analysis.understanding.domains:
                    if analysis.understanding.domains == ["other_or_unknown"]:
                        analysis.understanding.domains = [dom.strip()]
                    else:
                        analysis.understanding.domains.append(dom.strip())
            for emo in (model_obs.get("emotions") or [])[:2]:
                if isinstance(emo, str) and emo.strip() and emo not in analysis.understanding.emotional_signals:
                    analysis.understanding.emotional_signals.append(emo.strip())

        analysis_dict = analysis.model_dump()
        safety_fallback_used = not safety_model_status.startswith("ok:")
        analysis_dict.setdefault("safety", {})["model_observer_status"] = safety_model_status

        return {
            "memory_ctx": memory_ctx,
            "model_obs": model_obs,
            "safety_model_status": safety_model_status,
            "safety_fallback_used": safety_fallback_used,
            "analysis_dict": analysis_dict,
        }

    async def _node_route(self, state: OrchestratorState) -> Dict[str, Any]:
        # Re-hydrate analysis cleanly from state or run analyzer route
        from router.taxonomy import HumanProblemAnalysis

        analysis = HumanProblemAnalysis.model_validate(state["analysis_dict"])
        routed = self.skill_router.route(analysis, query_hint=state["user_text"])
        routed_dict = routed.model_dump()
        acute_cats = {"self_harm", "domestic_violence", "child_safeguarding", "threats_and_immediate_danger"}
        safety_lockout = bool(
            analysis.safety.potential_risk and any(c in acute_cats for c in analysis.safety.risk_categories)
        )
        return {
            "routed_dict": routed_dict,
            "selected_skills": routed.selected_skills,
            "safety_lockout": safety_lockout,
        }

    @staticmethod
    def _route_after_policy(state: OrchestratorState) -> str:
        return "crisis" if state.get("safety_lockout") else "continue"

    async def _node_crisis_lockout(self, state: OrchestratorState) -> Dict[str, Any]:
        cats = (state.get("analysis_dict", {}).get("safety") or {}).get("risk_categories") or []
        reply_text = _format_safety_response(cats, state["user_text"])
        return {
            "reply_text": reply_text,
            "llm_provider": "safety_guard",
            "llm_model": "deterministic_crisis_lockout",
            "safety_status": "crisis_lockout",
            "reply_safety_intervened": False,
            "reply_safety_reason": "crisis_lockout",
        }

    async def _node_prepare_prompt(self, state: OrchestratorState) -> Dict[str, Any]:
        loaded_skills = await self._load_selected_skills(state.get("selected_skills") or [])
        system_prompt = self._build_system_prompt(
            channel=state["channel"],
            analysis_dict=state["analysis_dict"],
            routed_dict=state["routed_dict"],
            loaded_skills=loaded_skills,
            memory_ctx=state["memory_ctx"],
        )
        return {
            "loaded_skills": loaded_skills,
            "system_prompt": system_prompt,
        }

    async def _node_generate(self, state: OrchestratorState) -> Dict[str, Any]:
        reply_text, llm_provider, llm_model = await self._call_llm(
            system_prompt=state["system_prompt"],
            messages=state["messages"],
            history_from_db=state["memory_ctx"].get("history") or [],
            model_hint=state["model_name"],
        )
        return {
            "reply_text": reply_text,
            "llm_provider": llm_provider,
            "llm_model": llm_model,
        }

    async def _finalize_and_persist(
        self,
        *,
        session_id: str,
        user_id: str,
        channel: str,
        user_text: str,
        reply_text: str,
        analysis_dict: Dict[str, Any],
        routed_dict: Dict[str, Any],
        memory_ctx: Dict[str, Any],
        safety_model_status: str,
        safety_lockout: bool,
        model_name: str,
        llm_provider: str,
        llm_model: str,
    ) -> Tuple[str, bool, str, str, Dict[str, Any]]:
        """Apply reply safety check, persist turn memory, and build OpenAI response envelope."""
        intervened = False
        reply_reason = "ok"
        final_reply = reply_text

        if safety_lockout:
            safety_status = "crisis_lockout"
        else:
            is_safe, screened_reply, reply_reason = _screen_output_safety(reply_text, analysis_dict, user_text)
            if not is_safe:
                final_reply = screened_reply
                intervened = True
                safety_status = "output_blocked"
            else:
                safety_status = "safe" if safety_model_status.startswith("ok:") else "safe_keyword_only"

        await self._persist_turn(
            session_id=session_id,
            user_id=user_id,
            channel=channel,
            user_text=user_text,
            reply_text=final_reply,
            analysis_dict=analysis_dict,
            routed_dict=routed_dict,
            safety_status=safety_status,
            previous_turn=memory_ctx.get("previous_turn"),
        )

        meta = {
            "user_id": user_id,
            "channel": channel,
            "safety_lockout": safety_lockout,
            "safety_model_status": safety_model_status,
            "safety_fallback_used": not safety_model_status.startswith("ok:"),
            "reply_safety_checked": not safety_lockout,
            "reply_safety_intervened": intervened,
            "reply_safety_reason": reply_reason,
            "llm_provider": llm_provider,
            "llm_model": llm_model,
            "routed_skills": [s["skill_id"] for s in routed_dict.get("selected_skills", [])],
            "orchestrator": "langgraph",
        }
        return final_reply, intervened, reply_reason, safety_status, self._openai_response(final_reply, model_name, meta)

    async def _node_guard_and_persist(self, state: OrchestratorState) -> Dict[str, Any]:
        final_reply, intervened, reply_reason, safety_status, response = await self._finalize_and_persist(
            session_id=state["session_id"],
            user_id=state["user_id"],
            channel=state["channel"],
            user_text=state["user_text"],
            reply_text=state.get("reply_text", ""),
            analysis_dict=state["analysis_dict"],
            routed_dict=state["routed_dict"],
            memory_ctx=state["memory_ctx"],
            safety_model_status=state.get("safety_model_status", "unavailable_fallback"),
            safety_lockout=bool(state.get("safety_lockout")),
            model_name=state["model_name"],
            llm_provider=state.get("llm_provider", "unknown"),
            llm_model=state.get("llm_model", "unknown"),
        )
        return {
            "reply_text": final_reply,
            "reply_safety_intervened": intervened,
            "reply_safety_reason": reply_reason,
            "safety_status": safety_status,
            "response": response,
        }

    # ── Public Entrypoints ────────────────────────────────────────────────

    async def handle_chat_completion(
        self,
        payload: Dict[str, Any],
        user_id: str,
        session_id: str,
        channel: str = "app",
    ) -> Dict[str, Any]:
        """Run full LangGraph turn pipeline (Observer -> Safety -> Router -> Memory -> LLM -> Output Guard -> Persist)."""
        messages = payload.get("messages") or []
        user_text = self._extract_last_user_message(messages)
        model_name = payload.get("model") or "diffy-agent"

        if not user_text:
            reply = "Hello, I am listening. How can I support you today?"
            return self._openai_response(reply, model_name, {"user_id": user_id, "channel": channel, "orchestrator": "langgraph"})

        lf = _get_langfuse_client()
        initial_state: OrchestratorState = {
            "payload": payload,
            "messages": messages,
            "user_text": user_text,
            "model_name": model_name,
            "user_id": user_id,
            "session_id": session_id,
            "channel": channel,
        }

        if lf is None:
            out = await self._graph.ainvoke(initial_state)
            return out["response"]

        try:
            with lf.start_as_current_observation(
                name="diffy_agent_turn",
                as_type="agent",
                input={"user_text": user_text[:500], "model": model_name},
                metadata={"user_id": user_id, "session_id": session_id, "channel": channel},
            ) as span:
                out = await self._graph.ainvoke(initial_state)
                resp = out["response"]
                span.update(
                    output=resp["choices"][0]["message"]["content"][:1000],
                    metadata=resp.get("diffy_meta"),
                )
            lf.flush()
            return resp
        except Exception as e:
            logger.warning(f"Langfuse trace execution warning (running un-traced): {e}")
            out = await self._graph.ainvoke(initial_state)
            return out["response"]

    async def handle_chat_completion_stream(
        self,
        payload: Dict[str, Any],
        user_id: str,
        session_id: str,
        channel: str = "app",
    ) -> AsyncIterator[Dict[str, Any]]:
        """Yield real incremental SSE events from LangGraph preflight + upstream token stream + post-turn guard/persist."""
        messages = payload.get("messages") or []
        user_text = self._extract_last_user_message(messages)
        model_name = payload.get("model") or "diffy-agent"
        cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created = int(time.time())

        def _make_chunk(delta: Dict[str, Any], finish_reason: Optional[str] = None) -> Dict[str, Any]:
            return {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }

        if not user_text:
            yield _make_chunk({"role": "assistant", "content": "Hello, I am listening. How can I support you today?"})
            yield _make_chunk({}, finish_reason="stop")
            return

        state = await self._prepare_graph.ainvoke(
            {
                "payload": payload,
                "messages": messages,
                "user_text": user_text,
                "model_name": model_name,
                "user_id": user_id,
                "session_id": session_id,
                "channel": channel,
            }
        )

        if state.get("safety_lockout"):
            crisis_text = state["reply_text"]
            yield _make_chunk({"role": "assistant", "content": crisis_text})
            await self._finalize_and_persist(
                session_id=session_id,
                user_id=user_id,
                channel=channel,
                user_text=user_text,
                reply_text=crisis_text,
                analysis_dict=state["analysis_dict"],
                routed_dict=state["routed_dict"],
                memory_ctx=state["memory_ctx"],
                safety_model_status=state.get("safety_model_status", "unavailable_fallback"),
                safety_lockout=True,
                model_name=model_name,
                llm_provider="safety_guard",
                llm_model="deterministic_crisis_lockout",
            )
            yield _make_chunk({}, finish_reason="stop")
            return

        meta_out: Dict[str, str] = {"provider": "fallback", "model": "static"}
        accumulated: List[str] = []
        sent_role = False

        async for token in self._stream_llm(
            system_prompt=state["system_prompt"],
            messages=messages,
            history_from_db=state["memory_ctx"].get("history") or [],
            model_hint=model_name,
            meta_out=meta_out,
        ):
            accumulated.append(token)
            delta = {"content": token} if sent_role else {"role": "assistant", "content": token}
            sent_role = True
            yield _make_chunk(delta)

        raw_reply = "".join(accumulated).strip()
        final_reply, intervened, _, _, _ = await self._finalize_and_persist(
            session_id=session_id,
            user_id=user_id,
            channel=channel,
            user_text=user_text,
            reply_text=raw_reply,
            analysis_dict=state["analysis_dict"],
            routed_dict=state["routed_dict"],
            memory_ctx=state["memory_ctx"],
            safety_model_status=state.get("safety_model_status", "unavailable_fallback"),
            safety_lockout=False,
            model_name=model_name,
            llm_provider=meta_out["provider"],
            llm_model=meta_out["model"],
        )
        if intervened:
            yield _make_chunk({"content": f"\n\n[Safety Guard Override]\n{final_reply}"})

        yield _make_chunk({}, finish_reason="stop")

    async def summarize_and_close_session(
        self,
        user_id: str,
        session_id: str,
    ) -> Dict[str, Any]:
        """Generate a single end-of-session episode summary via LLM (with deterministic fallback) and close session."""
        if not self.memory.enabled or not user_id or user_id in ("anonymous", "default_user") or not session_id:
            return {"status": "skipped", "reason": "memory_disabled_or_anonymous"}

        transcript = await self.memory.get_session_transcript(user_id=user_id, session_id=session_id, limit=30)
        if not transcript:
            await self.memory.mark_session_closed(session_id=session_id, user_id=user_id)
            return {"status": "closed", "episode_written": False}

        convo_text = "\n".join(f"{m['role']}: {m['content']}" for m in transcript[-20:])
        prompt = (
            "Summarize this support conversation in 2 concise, neutral sentences for episodic memory, "
            "and list the dominant emotion trend as one word (e.g. calmer, hopeful, stressed, reflective).\n"
            'Respond strictly as JSON: {"summary": "...", "emotion_trend": "..."}\n\n'
            f"{convo_text[:3000]}"
        )
        summary = ""
        emotion_trend = "reflective"
        for prov in self._provider_order():
            if prov == "ollama":
                model = os.getenv("DIFFY_OLLAMA_MODEL", "gemma3:1b").strip()
                raw = await self._call_ollama_chat([{"role": "user", "content": prompt}], target_model=model, json_mode=True, timeout=30.0)
                parsed = self._extract_json_dict(raw or "")
                if parsed and parsed.get("summary"):
                    summary = str(parsed["summary"])[:400]
                    emotion_trend = str(parsed.get("emotion_trend") or "reflective")[:40]
                    break
            elif prov == "gemini" and os.getenv("GEMINI_API_KEY", "").strip():
                try:
                    from google import genai

                    client = genai.Client(api_key=os.getenv("GEMINI_API_KEY", "").strip())
                    resp = await asyncio.to_thread(
                        client.models.generate_content,
                        model=os.getenv("DIFFY_GEMINI_MODEL", "gemini-3.5-flash"),
                        contents=prompt,
                    )
                    parsed = self._extract_json_dict(getattr(resp, "text", "") or "")
                    if parsed and parsed.get("summary"):
                        summary = str(parsed["summary"])[:400]
                        emotion_trend = str(parsed.get("emotion_trend") or "reflective")[:40]
                        break
                except Exception as e:
                    logger.warning(f"Gemini session summary failed: {e}")

        if not summary:
            user_turns = [m["content"] for m in transcript if m.get("role") == "user"]
            snippet = " / ".join(t[:90] for t in user_turns[-3:])
            summary = f"Session topics ({len(user_turns)} turns): {snippet}"[:350]

        await asyncio.gather(
            self.memory.upsert_session_episode(
                user_id=user_id,
                session_id=session_id,
                summary=summary,
                emotion_trend=emotion_trend,
            ),
            self.memory.mark_session_closed(session_id=session_id, user_id=user_id),
        )
        try:
            await self.refresh_user_patterns(user_id)
        except Exception as exc:
            logger.warning(f"Pattern refresh after session close failed (non-fatal): {exc}")
        return {"status": "closed", "episode_written": True, "summary": summary, "emotion_trend": emotion_trend}

    async def refresh_user_patterns(self, user_id: str) -> List[Dict[str, Any]]:
        """Analyze durable relationship timelines and turn history to persist factual patterns."""
        if not self.memory.enabled or not user_id or user_id in ("anonymous", "default_user"):
            return []
        tz_offset = int(os.getenv("DIFFY_USER_TZ_OFFSET_MINUTES", "330"))
        rel_events, turn_states = await asyncio.gather(
            self.memory.get_relationship_events(user_id=user_id, limit=60),
            self.memory.get_recent_turn_states(user_id=user_id, limit=50),
        )
        patterns = detect_longitudinal_patterns(rel_events, turn_states, tz_offset_minutes=tz_offset)
        for pat in patterns[:8]:
            await self.memory.upsert_user_pattern(
                user_id=user_id,
                pattern_key=pat["pattern_key"],
                pattern_type=pat["pattern_type"],
                person_key=pat.get("person_key", ""),
                summary=pat["summary"],
                occurrence_count=pat.get("occurrence_count", 1),
                evidence_dates=pat.get("evidence_dates", []),
                confidence=pat.get("confidence", 0.7),
            )
        return patterns

    async def reap_idle_sessions(self, idle_seconds: Optional[int] = None) -> Dict[str, Any]:
        """Auto-close & summarize app/speaker sessions silent longer than idle_seconds (default 30 min)."""
        if not self.memory.enabled:
            return {"status": "skipped", "reason": "memory_disabled", "closed_count": 0, "session_ids": []}
        timeout_sec = int(idle_seconds if idle_seconds is not None else os.getenv("DIFFY_IDLE_SESSION_TIMEOUT_SECONDS", "1800"))
        stale = await self.memory.find_idle_open_sessions(idle_seconds=timeout_sec, limit=50)
        closed_ids: List[str] = []
        for row in stale:
            sid = row.get("session_id")
            uid = row.get("user_id")
            if not sid or not uid:
                continue
            try:
                await self.summarize_and_close_session(user_id=uid, session_id=sid)
                closed_ids.append(sid)
            except Exception as exc:
                logger.warning(f"Idle session auto-close failed for [{sid}]: {exc}")
        if closed_ids:
            logger.info(f"Auto-closed {len(closed_ids)} idle session(s) after {timeout_sec}s silence: {closed_ids}")
        return {"status": "ok", "idle_seconds": timeout_sec, "closed_count": len(closed_ids), "session_ids": closed_ids}

    async def evaluate_and_queue_proactive_checkins(
        self,
        *,
        target_user_id: Optional[str] = None,
        target_channel: str = "all",
        force: bool = False,
    ) -> Dict[str, Any]:
        """Generate context-aware proactive check-ins during evening window (or on demand)."""
        if not self.memory.enabled:
            return {"status": "skipped", "queued": 0, "checkins": []}
        if not force and os.getenv("DIFFY_PROACTIVE_ENABLED", "true").lower() != "true":
            return {"status": "disabled", "queued": 0, "checkins": []}

        from datetime import datetime, timedelta, timezone

        tz_offset = int(os.getenv("DIFFY_USER_TZ_OFFSET_MINUTES", "330"))
        now_local = datetime.now(timezone(timedelta(minutes=tz_offset)))
        win_start = int(os.getenv("DIFFY_PROACTIVE_WINDOW_START", "18"))
        win_end = int(os.getenv("DIFFY_PROACTIVE_WINDOW_END", "22"))
        if not force and not (win_start <= now_local.hour < win_end):
            return {"status": "outside_window", "hour_local": now_local.hour, "queued": 0, "checkins": []}

        inactive_min_h = float(os.getenv("DIFFY_PROACTIVE_MIN_INACTIVE_HOURS", "2.0"))
        cooldown_h = float(os.getenv("DIFFY_PROACTIVE_COOLDOWN_HOURS", "12.0"))

        if target_user_id:
            candidates = [{"user_id": target_user_id}]
        else:
            candidates = await self.memory.list_proactive_candidate_users(
                inactive_min_hours=inactive_min_h,
                cooldown_hours=cooldown_h,
                limit=25,
            )

        queued: List[Dict[str, Any]] = []
        for cand in candidates:
            uid = (cand.get("user_id") or "").strip()
            if not uid or uid in ("anonymous", "default_user"):
                continue
            try:
                facts, episodes, rel_events, patterns = await asyncio.gather(
                    self.memory.retrieve_relevant_facts(uid, "user profile name preference", limit=5),
                    self.memory.retrieve_relevant_episodes(uid, "recent day feelings", limit=2),
                    self.memory.get_relationship_events(uid, limit=5),
                    self.memory.get_user_patterns(uid, limit=3),
                )
                ctype, msg, reason = compose_proactive_checkin(
                    facts=facts,
                    episodes=episodes,
                    relationship_events=rel_events,
                    patterns=patterns,
                    hour_local=now_local.hour,
                )
                created = await self.memory.create_proactive_checkin(
                    user_id=uid,
                    message=msg,
                    checkin_type=ctype,
                    reason=reason,
                    target_channel=target_channel,
                )
                if created:
                    queued.append(created)
            except Exception as exc:
                logger.warning(f"Failed queuing proactive check-in for [{uid}]: {exc}")

        return {"status": "ok", "queued": len(queued), "checkins": queued}

    async def _llm_extract_facts(self, user_text: str) -> List[Tuple[str, str, str]]:
        """Optional LLM/Mem0-aligned structured fact extractor capturing goals, relationships, and triggers."""
        if os.getenv("DIFFY_LLM_FACT_EXTRACTION", "false").lower() != "true":
            return []
        prompt = (
            "Extract non-clinical persistent user facts into JSON: "
            '{"facts": [{"key": "snake_case_key", "value": "short value", "category": "profile|goal|relationship|trigger|preference"}]}\n'
            "Do NOT store abuse allegations, trauma details, medical diagnoses, or crisis threats.\n"
            f"Message: {user_text[:600]}"
        )
        raw = None
        ollama_base = os.getenv("OLLAMA_BASE_URL", "").strip()
        if ollama_base:
            raw = await self._call_ollama_chat(
                [{"role": "user", "content": prompt}],
                target_model=os.getenv("DIFFY_OLLAMA_MODEL", "gemma3:1b").strip(),
                json_mode=True,
                timeout=15.0,
            )
        parsed = self._extract_json_dict(raw or "") if raw else None
        out: List[Tuple[str, str, str]] = []
        for item in (parsed or {}).get("facts") or []:
            if isinstance(item, dict) and item.get("key") and item.get("value"):
                out.append(
                    (
                        str(item["key"])[:48],
                        str(item["value"])[:160],
                        str(item.get("category") or "general")[:32],
                    )
                )
        return out

    async def _persist_turn(
        self,
        session_id: str,
        user_id: str,
        channel: str,
        user_text: str,
        reply_text: str,
        analysis_dict: Dict[str, Any],
        routed_dict: Dict[str, Any],
        safety_status: str,
        previous_turn: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self.memory.enabled:
            return
        try:
            tasks: List[Awaitable[Any]] = [
                self.memory.append_message(session_id, user_id, channel, "user", user_text),
                self.memory.append_message(session_id, user_id, channel, "assistant", reply_text),
                self.memory.record_turn_state(session_id, user_id, channel, analysis_dict, routed_dict, safety_status),
            ]
            if user_id and user_id not in ("anonymous", "default_user"):
                extracted = _extract_structured_facts(user_text)
                if os.getenv("DIFFY_LLM_FACT_EXTRACTION", "false").lower() == "true":
                    llm_facts = await self._llm_extract_facts(user_text)
                    seen_keys = {k for k, _, _ in extracted}
                    for item in llm_facts:
                        if item[0] not in seen_keys:
                            extracted.append(item)

                for fact_key, fact_val, category in extracted:
                    tasks.append(self.memory.store_fact(user_id, fact_key, fact_val, category=category, consent=True))

                if safety_status != "crisis_lockout":
                    for rel_ev in extract_relationship_events(user_text):
                        tasks.append(
                            self.memory.append_relationship_event(
                                user_id=user_id,
                                person_key=rel_ev.person_key,
                                person_label=rel_ev.person_label,
                                sentiment=rel_ev.sentiment,
                                event_summary=rel_ev.event_summary,
                                session_id=session_id,
                                channel=channel,
                                consent=True,
                            )
                        )

                # Score prior turn's skill strategy based on observed next-turn state/feedback
                for skill_id, outcome_score in _compute_strategy_outcomes(previous_turn, analysis_dict, user_text):
                    tasks.append(self.memory.update_user_strategy(user_id, skill_id, outcome_score))

            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    logger.warning(f"Memory persistence subtask failed (non-fatal): {res}")
        except Exception as e:
            logger.warning(f"Memory persistence warning (non-fatal): {e}")

    def _openai_response(self, content: str, model: str, meta: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "diffy_meta": meta,
        }


_orchestrator_singleton: Optional[AgentOrchestrator] = None


def get_agent_orchestrator(skill_loader: Optional[SkillContentLoader] = None) -> AgentOrchestrator:
    global _orchestrator_singleton
    if _orchestrator_singleton is None:
        _orchestrator_singleton = AgentOrchestrator(skill_loader=skill_loader)
    elif skill_loader is not None and _orchestrator_singleton.skill_loader is None:
        _orchestrator_singleton.skill_loader = skill_loader
    return _orchestrator_singleton
