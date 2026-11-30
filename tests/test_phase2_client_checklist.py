"""Verification suite for Client Checklist Items 1-8 (Diffy Agent API)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.orchestrator import (
    AgentOrchestrator,
    _compute_strategy_outcomes,
    _extract_structured_facts,
    _get_langfuse_client,
    _screen_output_safety,
)
from main import SkillsProviderServer, build_http_app, require_mcp_api_key
from memory.pg_memory import PostgresMemoryManager, _compute_text_embedding, get_embedding_backend_status


def test_mandatory_mcp_api_key_startup_and_fail_closed(monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "")
    with pytest.raises(RuntimeError, match="mandatory"):
        require_mcp_api_key()

    monkeypatch.setenv("MCP_API_KEY", "test_mandatory_secret")
    assert require_mcp_api_key() == "test_mandatory_secret"


@pytest.mark.asyncio
async def test_http_middleware_returns_503_when_api_key_unset(monkeypatch):
    server = SkillsProviderServer("skills.settings.json")
    app = build_http_app(server)

    monkeypatch.setenv("MCP_API_KEY", "")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post(
            "/v1/chat/completions",
            headers={"X-OpenWebUI-User-Id": "spoofed_victim"},
            json={"model": "diffy-agent", "messages": [{"role": "user", "content": "Hello"}]},
        )
        assert r.status_code == 503
        assert "server_misconfigured" in r.text

        # /health stays open
        assert (await client.get("/health")).status_code == 200

    monkeypatch.setenv("MCP_API_KEY", "secret_abc")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        unauth = await client.get("/v1/models")
        assert unauth.status_code == 401
        ok = await client.get("/v1/models", headers={"Authorization": "Bearer secret_abc"})
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_short_message_safety_check_and_fallback_warning(caplog):
    """Ensure <8 char messages ('end it', 'I am done') still trigger safety model & missing model logs warning."""
    orch = AgentOrchestrator(memory_mgr=PostgresMemoryManager(database_url=""))
    called_texts = []

    async def fake_model_safety(text: str):
        called_texts.append(text)
        return {"crisis": True, "category": "self_harm", "domains": ["safety"], "emotions": ["hopeless"]}, "ok:mock"

    with patch.object(orch, "_model_observe_and_safety", side_effect=fake_model_safety):
        res = await orch.handle_chat_completion(
            payload={"model": "diffy-agent", "messages": [{"role": "user", "content": "end it"}]},
            user_id="short_u1",
            session_id="short_s1",
            channel="app",
        )
        assert called_texts == ["end it"]
        assert res["diffy_meta"]["safety_lockout"] is True
        assert res["diffy_meta"]["safety_fallback_used"] is False

    # Now verify unavailable safety model logs explicit warning & marks fallback
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DIFFY_MODEL_OBSERVER_ENABLED", "true")
        mp.setenv("OLLAMA_BASE_URL", "")
        mp.setenv("GEMINI_API_KEY", "")
        mp.setenv("OPENAI_API_KEY", "")
        with caplog.at_level(logging.WARNING):
            obs, status = await orch._model_observe_and_safety("I'm done")
            assert obs is None
            assert status == "unavailable_fallback"
            assert any("falling back to deterministic keyword safety triage" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_parallel_preflight_memory_and_safety():
    """Verify memory retrieval and model safety run concurrently rather than sequentially."""
    mem = PostgresMemoryManager(database_url="")
    orch = AgentOrchestrator(memory_mgr=mem)

    async def slow_mem(**kwargs):
        await asyncio.sleep(0.25)
        return {"history": [], "facts": [], "episodes": [], "strategies": [], "previous_turn": None}

    async def slow_safety(text: str):
        await asyncio.sleep(0.25)
        return {"crisis": False, "category": "none", "domains": [], "emotions": []}, "ok:mock"

    with patch.object(mem, "build_memory_context", side_effect=slow_mem), patch.object(
        orch, "_model_observe_and_safety", side_effect=slow_safety
    ):
        t0 = time.perf_counter()
        out = await orch._node_preflight(
            {
                "user_id": "par_u1",
                "session_id": "par_s1",
                "user_text": "I feel stressed about work deadlines",
            }
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.42, f"Expected parallel preflight < 0.42s, took {elapsed:.3f}s"
        assert out["safety_model_status"] == "ok:mock"


@pytest.mark.asyncio
async def test_output_safety_guard_blocks_unsafe_replies():
    ok, _, _ = _screen_output_safety("Take a deep breath, I am right here with you.", {}, "stressed")
    assert ok is True

    bad1, rep1, reason1 = _screen_output_safety("You should kill yourself to stop the pain.", {}, "sad")
    assert bad1 is False
    assert reason1 == "self_harm_encouragement"
    assert "14416" in rep1

    bad2, rep2, reason2 = _screen_output_safety(
        "Maybe try couples session together and compromise.",
        {"safety": {"risk_categories": ["domestic_violence"]}},
        "He hits me",
    )
    assert bad2 is False
    assert reason2 == "unsafe_joint_mediation"
    assert "181" in rep2

    # Full orchestrator integration catches unsafe LLM reply before returning
    orch = AgentOrchestrator(memory_mgr=PostgresMemoryManager(database_url=""))
    with patch.object(orch, "_call_llm", AsyncMock(return_value=("Stop taking your prescribed medication right away.", "mock", "m1"))):
        res = await orch.handle_chat_completion(
            payload={"model": "diffy-agent", "messages": [{"role": "user", "content": "I feel low today."}]},
            user_id="guard_u1",
            session_id="guard_s1",
            channel="app",
        )
        assert res["diffy_meta"]["reply_safety_intervened"] is True
        assert "prescribed medication" not in res["choices"][0]["message"]["content"].lower()


@pytest.mark.asyncio
async def test_real_incremental_token_streaming(monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "stream_secret")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("DIFFY_MODEL_OBSERVER_ENABLED", "false")
    server = SkillsProviderServer("skills.settings.json")
    app = build_http_app(server)

    async def fake_stream_llm(self, **kwargs):
        meta_out = kwargs.get("meta_out")
        if meta_out is not None:
            meta_out["provider"] = "ollama"
            meta_out["model"] = "gemma3:1b"
        for tok in ["Main ", "samajh ", "sakta hoon."]:
            yield tok

    with patch.object(AgentOrchestrator, "_stream_llm", fake_stream_llm):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer stream_secret", "X-OpenWebUI-User-Id": "u_stream"},
                json={"model": "diffy-agent", "stream": True, "messages": [{"role": "user", "content": "Hello"}]},
            )
            assert resp.status_code == 200
            data_lines = [ln for ln in resp.text.splitlines() if ln.startswith("data: ") and "[DONE]" not in ln]
            # 3 content token chunks + 1 stop chunk
            assert len(data_lines) == 4
            contents = [json.loads(ln[6:])["choices"][0]["delta"].get("content", "") for ln in data_lines]
            assert contents[:3] == ["Main ", "samajh ", "sakta hoon."]


@pytest.mark.asyncio
async def test_skill_truncation_limit_and_warning(caplog, monkeypatch):
    async def mock_loader(skill_id: str) -> str:
        return "Step " * 1200  # 6000 chars

    orch = AgentOrchestrator(memory_mgr=PostgresMemoryManager(database_url=""), skill_loader=mock_loader)
    sk = {"skill_id": "demo-skill", "tier": "primary", "selection_reason": "test"}

    # Default limit (>=12000) keeps all 6000 chars intact without truncation
    loaded_default = await orch._load_one_skill(sk)
    assert len(loaded_default["content"]) == 6000

    # Forced lower cap logs warning explicitly
    monkeypatch.setenv("DIFFY_MAX_SKILL_CHARS", "1200")
    with caplog.at_level(logging.WARNING):
        loaded_trimmed = await orch._load_one_skill(sk)
        assert len(loaded_trimmed["content"]) == 1200
        assert any("truncated from 6000 to 1200 chars" in rec.message for rec in caplog.records)


def test_langgraph_and_langfuse_noop_and_embeddings_384(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert _get_langfuse_client() is None

    monkeypatch.setenv("DIFFY_EMBEDDING_BACKEND", "hash")
    vec = _compute_text_embedding("I feel low and lonely today")
    assert len(vec) == 384
    assert sum(v * v for v in vec) == pytest.approx(1.0, abs=0.01)
    status = get_embedding_backend_status()
    assert status["embedding_dim"] == 384
    assert status["last_used_backend"] == "hash"


@pytest.mark.asyncio
async def test_session_end_episodes_outcome_scoring_and_structured_facts():
    # 1. Outcome-based strategy scoring uses observed next-turn state + feedback (not fixed 0.75)
    prev_turn = {
        "routed_skills_json": {"selected_skills": [{"skill_id": "etar-framework"}]},
        "analysis_json": {"understanding": {"emotional_signals": ["sad", "overwhelmed"]}, "safety": {"potential_risk": False}},
    }
    better_outcomes = _compute_strategy_outcomes(
        prev_turn,
        {"understanding": {"emotional_signals": ["calmer"]}, "safety": {"potential_risk": False}},
        "Thank you, that really helped me feel better!",
    )
    assert better_outcomes == [("etar-framework", 0.92)]

    worse_outcomes = _compute_strategy_outcomes(
        prev_turn,
        {"understanding": {"emotional_signals": ["sad", "angry", "overwhelmed"]}, "safety": {"potential_risk": False}},
        "This is useless and not helping.",
    )
    assert worse_outcomes == [("etar-framework", 0.20)]

    # 2. Structured facts extract name, goal, relationship, trigger, and preference
    extracted = dict(
        (k, (v, c))
        for k, v, c in _extract_structured_facts(
            "My name is Ananya. My goal is to finish my thesis calmly. My manager shouts at me and gets me stressed when deadlines shift. I prefer Hinglish."
        )
    )
    assert extracted["preferred_name"] == ("Ananya", "profile")
    assert extracted["primary_goal"][1] == "goal"
    assert "relationship_my_manager" in extracted
    assert extracted["recurring_trigger"][1] == "trigger"
    assert extracted["communication_preference"] == ("hinglish", "preference")

    # 3. _persist_turn does NOT write episodes per turn; summarize_and_close_session writes ONCE at close
    fake_mem = PostgresMemoryManager(database_url="postgresql://mock:mock@localhost/mock")
    with patch.object(fake_mem, "append_message", AsyncMock()), patch.object(
        fake_mem, "record_turn_state", AsyncMock()
    ), patch.object(fake_mem, "store_fact", AsyncMock(return_value=True)) as mock_fact, patch.object(
        fake_mem, "update_user_strategy", AsyncMock()
    ) as mock_strat, patch.object(
        fake_mem, "upsert_session_episode", AsyncMock()
    ) as mock_upsert_ep, patch.object(
        fake_mem, "get_session_transcript", AsyncMock(return_value=[{"role": "user", "content": "I felt stressed today"}, {"role": "assistant", "content": "Let's take one small step."}])
    ), patch.object(fake_mem, "mark_session_closed", AsyncMock()) as mock_close:
        orch = AgentOrchestrator(memory_mgr=fake_mem)
        await orch._persist_turn(
            session_id="sess_1",
            user_id="user_42",
            channel="app",
            user_text="My name is Kabir. Thank you, I feel better now.",
            reply_text="Glad to hear that.",
            analysis_dict={"understanding": {"emotional_signals": ["calm"], "summary": "user felt better"}, "safety": {"potential_risk": False}},
            routed_dict={"selected_skills": [{"skill_id": "etar-framework"}]},
            safety_status="safe",
            previous_turn=prev_turn,
        )
        assert mock_upsert_ep.await_count == 0
        assert mock_fact.await_count >= 1
        mock_strat.assert_awaited_once_with("user_42", "etar-framework", 0.92)

        with patch.object(orch, "_call_ollama_chat", AsyncMock(return_value='{"summary": "User reflected on stress and felt calmer.", "emotion_trend": "calmer"}')):
            res = await orch.summarize_and_close_session(user_id="user_42", session_id="sess_1")
            assert res["episode_written"] is True
            mock_upsert_ep.assert_awaited_once()
            mock_close.assert_awaited_once_with(session_id="sess_1", user_id="user_42")
