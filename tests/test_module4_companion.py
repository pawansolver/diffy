"""Tests for 30-minute idle session auto-save, relationship timelines, longitudinal patterns, and proactive check-ins."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.companion import (
    compose_proactive_checkin,
    detect_longitudinal_patterns,
    extract_relationship_events,
)
from agent.orchestrator import AgentOrchestrator
from main import SkillsProviderServer, build_http_app
from memory.pg_memory import PostgresMemoryManager


@pytest.mark.asyncio
async def test_relationship_timeline_preserves_full_story_and_privacy():
    # 1. Separate mentions accumulate chronologically instead of overwriting single row
    ev1 = extract_relationship_events("My wife was upset today about the schedule.")
    ev2 = extract_relationship_events("My wife was happy today after our evening walk.")
    assert len(ev1) == 1 and ev1[0].person_key == "wife" and ev1[0].sentiment == "upset"
    assert len(ev2) == 1 and ev2[0].person_key == "wife" and ev2[0].sentiment == "happy"

    # 2. Sensitive disclosures are filtered from relationship timeline
    assert extract_relationship_events("My husband beat me and caused severe abuse.") == []

    fake_mem = PostgresMemoryManager(database_url="postgresql://mock:mock@localhost/mock")
    with patch.object(fake_mem, "append_message", AsyncMock()), patch.object(
        fake_mem, "record_turn_state", AsyncMock()
    ), patch.object(fake_mem, "store_fact", AsyncMock(return_value=True)), patch.object(
        fake_mem, "update_user_strategy", AsyncMock()
    ), patch.object(
        fake_mem, "append_relationship_event", AsyncMock(return_value=True)
    ) as mock_append_rel:
        orch = AgentOrchestrator(memory_mgr=fake_mem)
        await orch._persist_turn(
            session_id="app_s1",
            user_id="user_tl_1",
            channel="app",
            user_text="My wife was upset today.",
            reply_text="I hear you.",
            analysis_dict={"understanding": {"emotional_signals": ["sad"]}, "safety": {"potential_risk": False}},
            routed_dict={"selected_skills": []},
            safety_status="safe",
        )
        await orch._persist_turn(
            session_id="app_s2",
            user_id="user_tl_1",
            channel="app",
            user_text="My wife was happy today.",
            reply_text="Wonderful to hear!",
            analysis_dict={"understanding": {"emotional_signals": ["calm"]}, "safety": {"potential_risk": False}},
            routed_dict={"selected_skills": []},
            safety_status="safe",
        )
        assert mock_append_rel.await_count == 2
        sentiments = [c.kwargs["sentiment"] for c in mock_append_rel.await_args_list]
        assert sentiments == ["upset", "happy"]

        # 3. System prompt injects chronological story for that person
        sys_prompt = orch._build_system_prompt(
            channel="app",
            analysis_dict={"understanding": {"domains": ["marriage"], "emotional_signals": [], "problem_patterns": []}},
            routed_dict={"safety_guidance": [], "clarification_required": False},
            loaded_skills=[],
            memory_ctx={
                "facts": [],
                "episodes": [],
                "strategies": [],
                "relationship_timelines": {
                    "wife": [
                        {"occurred_at": "2026-11-26", "sentiment": "upset", "event_summary": "My wife was upset today"},
                        {"occurred_at": "2026-12-03", "sentiment": "happy", "event_summary": "My wife was happy today"},
                    ]
                },
                "patterns": [
                    {"summary": "Things with your wife recently shifted toward happier moments after earlier tension.", "confidence": 0.7}
                ],
            },
        )
        assert "RELATIONSHIP TIMELINE" in sys_prompt
        assert "upset" in sys_prompt and "happy" in sys_prompt
        assert "OBSERVED LONGITUDINAL PATTERNS" in sys_prompt


@pytest.mark.asyncio
async def test_longitudinal_pattern_detection_three_sundays_streak():
    # Three consecutive Sundays (2026-11-15, 2026-11-22, 2026-11-29 in UTC/IST)
    events = [
        {"person_key": "brother", "sentiment": "conflict", "event_summary": "Argued with my brother", "occurred_at": datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)},
        {"person_key": "brother", "sentiment": "conflict", "event_summary": "Had an argument with my brother again", "occurred_at": datetime(2026, 11, 22, 11, 0, tzinfo=timezone.utc)},
        {"person_key": "brother", "sentiment": "conflict", "event_summary": "Fought with my brother on Sunday", "occurred_at": datetime(2026, 11, 29, 10, 30, tzinfo=timezone.utc)},
    ]
    # Evening distress turns in IST (+05:30 -> 14:00 UTC == 19:30 IST)
    turns = [
        {"created_at": datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc), "analysis_json": {"understanding": {"emotional_signals": ["stressed"]}}},
        {"created_at": datetime(2026, 11, 28, 14, 15, tzinfo=timezone.utc), "analysis_json": {"understanding": {"emotional_signals": ["anxious"]}}},
        {"created_at": datetime(2026, 11, 29, 14, 30, tzinfo=timezone.utc), "analysis_json": {"understanding": {"emotional_signals": ["overwhelmed"]}}},
    ]

    patterns = detect_longitudinal_patterns(events, turns, tz_offset_minutes=330)
    keys = {p["pattern_key"]: p for p in patterns}
    assert "person_weekday_streak:brother:sunday" in keys
    sunday_pat = keys["person_weekday_streak:brother:sunday"]
    assert sunday_pat["occurrence_count"] == 3
    assert "3 Sundays in a row" in sunday_pat["summary"]
    assert "mood_time_cycle:evening" in keys

    # Orchestrator refresh_user_patterns stores all detected patterns
    fake_mem = PostgresMemoryManager(database_url="postgresql://mock:mock@localhost/mock")
    with patch.object(fake_mem, "get_relationship_events", AsyncMock(return_value=events)), patch.object(
        fake_mem, "get_recent_turn_states", AsyncMock(return_value=turns)
    ), patch.object(fake_mem, "upsert_user_pattern", AsyncMock()) as mock_upsert:
        orch = AgentOrchestrator(memory_mgr=fake_mem)
        stored = await orch.refresh_user_patterns("user_pat_1")
        assert len(stored) >= 2
        assert mock_upsert.await_count >= 2


@pytest.mark.asyncio
async def test_30_minute_idle_session_reaper_saves_app_conversations(monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "reap_secret")
    fake_mem = PostgresMemoryManager(database_url="postgresql://mock:mock@localhost/mock")
    stale_sessions = [
        {"session_id": "chat_app_101", "user_id": "app_user_1", "channel": "app"},
        {"session_id": "chat_app_202", "user_id": "app_user_2", "channel": "app"},
    ]

    server = SkillsProviderServer("skills.settings.json")
    isolated_orch = AgentOrchestrator(memory_mgr=fake_mem, skill_loader=server.load_skill_markdown)

    with patch("main.get_memory_manager", return_value=fake_mem), patch(
        "main.get_agent_orchestrator", return_value=isolated_orch
    ), patch.object(
        fake_mem, "find_idle_open_sessions", AsyncMock(return_value=stale_sessions)
    ) as mock_find, patch.object(
        fake_mem,
        "get_session_transcript",
        AsyncMock(return_value=[{"role": "user", "content": "I felt stressed at work"}, {"role": "assistant", "content": "I am here to listen."}]),
    ), patch.object(fake_mem, "upsert_session_episode", AsyncMock()) as mock_ep, patch.object(
        fake_mem, "mark_session_closed", AsyncMock()
    ) as mock_close, patch.object(
        fake_mem, "get_relationship_events", AsyncMock(return_value=[])
    ), patch.object(
        fake_mem, "get_recent_turn_states", AsyncMock(return_value=[])
    ):
        app = build_http_app(server)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            res = await client.post("/v1/sessions/reap-idle", headers={"Authorization": "Bearer reap_secret"}, json={})
            assert res.status_code == 200
            data = res.json()
            assert data["idle_seconds"] == 1800
            assert data["closed_count"] == 2
            assert data["session_ids"] == ["chat_app_101", "chat_app_202"]
            mock_find.assert_awaited_once_with(idle_seconds=1800, limit=50)
            assert mock_ep.await_count == 2
            assert mock_close.await_count == 2


@pytest.mark.asyncio
async def test_proactive_checkins_compose_evaluate_pending_and_deliver(monkeypatch):
    monkeypatch.setenv("MCP_API_KEY", "checkin_secret")

    # 1. Context-aware composer respects Hinglish & preferred name
    ctype, msg, reason = compose_proactive_checkin(
        facts=[
            {"fact_key": "preferred_name", "fact_value": "Rohan"},
            {"fact_key": "communication_preference", "fact_value": "hinglish"},
        ],
        relationship_events=[
            {"person_key": "brother", "person_label": "my brother", "sentiment": "conflict", "event_summary": "Argued with brother"}
        ],
        hour_local=19,
    )
    assert ctype == "relationship_followup"
    assert "Rohan" in msg and "din kaisa raha" in msg.lower()
    assert reason == "followup:brother"

    # Default evening English reflection
    ctype2, msg2, _ = compose_proactive_checkin(hour_local=20)
    assert ctype2 == "evening_reflection"
    assert "Good evening" in msg2 and "How was your day" in msg2

    # 2. HTTP evaluate -> pending -> deliver flow with paired speaker device token
    fake_mem = PostgresMemoryManager(database_url="postgresql://mock:mock@localhost/mock")
    pending_row = {
        "id": 77,
        "user_id": "user_ci_1",
        "target_channel": "all",
        "checkin_type": "evening_reflection",
        "message": "Good evening! How was your day today?",
        "reason": "scheduled_reflection",
        "status": "pending",
    }

    server = SkillsProviderServer("skills.settings.json")
    isolated_orch = AgentOrchestrator(memory_mgr=fake_mem, skill_loader=server.load_skill_markdown)

    with patch("main.get_memory_manager", return_value=fake_mem), patch(
        "main.get_agent_orchestrator", return_value=isolated_orch
    ), patch.object(
        fake_mem, "list_proactive_candidate_users", AsyncMock(return_value=[{"user_id": "user_ci_1"}])
    ), patch.object(fake_mem, "retrieve_relevant_facts", AsyncMock(return_value=[])), patch.object(
        fake_mem, "retrieve_relevant_episodes", AsyncMock(return_value=[])
    ), patch.object(
        fake_mem, "get_relationship_events", AsyncMock(return_value=[])
    ), patch.object(
        fake_mem, "get_user_patterns", AsyncMock(return_value=[])
    ), patch.object(
        fake_mem, "create_proactive_checkin", AsyncMock(return_value=pending_row)
    ) as mock_create, patch.object(
        fake_mem, "get_pending_checkins", AsyncMock(return_value=[pending_row])
    ), patch.object(
        fake_mem, "mark_checkin_delivered", AsyncMock(return_value={**pending_row, "status": "delivered"})
    ) as mock_deliver, patch.object(
        fake_mem, "resolve_device_user", AsyncMock(return_value={"device_id": "esp32_1", "user_id": "user_ci_1"})
    ), patch.object(
        fake_mem, "get_user_patterns", AsyncMock(return_value=[{"pattern_key": "mood_time_cycle:evening", "summary": "Evening stress", "confidence": 0.8}])
    ):
        app = build_http_app(server)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            ev = await client.post("/v1/checkins/evaluate", headers={"Authorization": "Bearer checkin_secret"}, json={"force": True})
            assert ev.status_code == 200
            assert ev.json()["queued"] == 1
            mock_create.assert_awaited_once()

            # Paired ESP32 device token polls /v1/checkins/pending securely
            pend = await client.get("/v1/checkins/pending?channel=speaker", headers={"X-Device-Token": "fluai_dev_tok1"})
            assert pend.status_code == 200
            assert pend.json()["user_id"] == "user_ci_1"
            assert pend.json()["pending"][0]["id"] == 77

            # Device acknowledges delivery
            deliv = await client.post(
                "/v1/checkins/deliver",
                headers={"X-Device-Token": "fluai_dev_tok1"},
                json={"checkin_id": 77, "session_id": "xiaozhi_esp32_1", "channel": "speaker"},
            )
            assert deliv.status_code == 200
            assert deliv.json()["checkin"]["status"] == "delivered"
            mock_deliver.assert_awaited_once()

            # Verify /v1/timelines & /v1/patterns endpoints work cleanly with device token
            tl = await client.get("/v1/timelines", headers={"X-Device-Token": "fluai_dev_tok1"})
            assert tl.status_code == 200 and tl.json()["user_id"] == "user_ci_1"
            pt = await client.get("/v1/patterns", headers={"X-Device-Token": "fluai_dev_tok1"})
            assert pt.status_code == 200 and pt.json()["patterns"][0]["pattern_key"] == "mood_time_cycle:evening"
