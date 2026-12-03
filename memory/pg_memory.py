"""Neon PostgreSQL + pgvector Memory & Device Pairing Manager for Diffy Agent API.

Owns all 5 memory tiers in schema `diffy_agent`:
1. Session memory (`sessions`, `messages` tagged with channel: app | speaker | eval)
2. Episodic memory (`episodes` with summary, emotion_trend, pgvector embedding)
3. Semantic memory (`facts` with valid_from / valid_to, pgvector embedding, trauma filter)
4. Procedural memory (`user_strategies` mapping user + mode -> outcome_score)
5. Observer trace (`turn_states` capturing analyzer output, routed skills, safety status)

Also manages per-device identity pairing (`paired_devices`) linking ESP32 devices to canonical user_id.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
import psycopg
from psycopg.rows import dict_row

logger = logging.getLogger("diffy.memory.pg")

EMBEDDING_DIM = 384
DEFAULT_FASTEMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

_FASTEMBED_LOCK = threading.Lock()
_FASTEMBED_MODEL: Any = None
_FASTEMBED_UNAVAILABLE = False
_LAST_EMBEDDING_BACKEND = "uninitialized"

_SENSITIVE_DISCLOSURE_PATTERN = re.compile(
    r"(depress|suicid|self.?harm|abuse|medic|mental|violenc|assault|beat|mar.?peet|dahej|आत्महत्या|मारपीट|हिंसा)",
    re.IGNORECASE,
)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _compute_hash_embedding(text: str, dim: int = EMBEDDING_DIM) -> List[float]:
    """Deterministic normalized bag-of-ngrams embedding used only as offline/low-RAM fallback."""
    vec = [0.0] * dim
    tokens = re.findall(r"[\w\u0900-\u097F]+", (text or "").lower())
    if not tokens:
        return vec
    for tok in tokens:
        grams = [tok] + [tok[i : i + 3] for i in range(max(0, len(tok) - 2))]
        for g in grams:
            h = int(hashlib.blake2b(g.encode("utf-8"), digest_size=8).hexdigest(), 16)
            idx = h % dim
            sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
            vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [round(v / norm, 6) for v in vec]
    return vec


def _fit_vector_dim(raw_vec: List[float], dim: int = EMBEDDING_DIM) -> List[float]:
    """Normalize and resize/pad an embedding vector cleanly to the target pgvector dimension."""
    vals = [float(v) for v in raw_vec]
    if len(vals) > dim:
        vals = vals[:dim]
    elif len(vals) < dim:
        vals = vals + [0.0] * (dim - len(vals))
    norm = math.sqrt(sum(v * v for v in vals))
    if norm > 0:
        vals = [round(v / norm, 6) for v in vals]
    return vals


def _get_fastembed_model() -> Any:
    """Lazy-load a local 384-dim ONNX FastEmbed model once per process."""
    global _FASTEMBED_MODEL, _FASTEMBED_UNAVAILABLE
    if _FASTEMBED_UNAVAILABLE:
        return None
    if _FASTEMBED_MODEL is not None:
        return _FASTEMBED_MODEL
    with _FASTEMBED_LOCK:
        if _FASTEMBED_MODEL is not None:
            return _FASTEMBED_MODEL
        if _FASTEMBED_UNAVAILABLE:
            return None
        try:
            from fastembed import TextEmbedding

            model_name = os.getenv("DIFFY_FASTEMBED_MODEL", DEFAULT_FASTEMBED_MODEL).strip() or DEFAULT_FASTEMBED_MODEL
            local_only = os.getenv("DIFFY_FASTEMBED_LOCAL_ONLY", "false").lower() == "true"
            _FASTEMBED_MODEL = TextEmbedding(model_name=model_name, local_files_only=local_only)
            logger.info(f"Initialized local 384-dim FastEmbed model: {model_name}")
            return _FASTEMBED_MODEL
        except Exception as e:
            _FASTEMBED_UNAVAILABLE = True
            logger.warning(f"FastEmbed model unavailable, will try remote/fallback embedders: {e}")
            return None


def _try_gemini_embedding_sync(text: str, dim: int = EMBEDDING_DIM) -> Optional[List[float]]:
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        return None
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=gemini_key)
        model_name = os.getenv("DIFFY_GEMINI_EMBED_MODEL", "gemini-embedding-001").strip()
        resp = client.models.embed_content(
            model=model_name,
            contents=(text or " ").strip()[:2000],
            config=types.EmbedContentConfig(output_dimensionality=dim),
        )
        embeddings = getattr(resp, "embeddings", None) or []
        if embeddings and getattr(embeddings[0], "values", None):
            return _fit_vector_dim(list(embeddings[0].values), dim=dim)
    except Exception as e:
        logger.warning(f"Gemini embedding failed, falling back: {e}")
    return None


def _try_ollama_embedding_sync(text: str, dim: int = EMBEDDING_DIM) -> Optional[List[float]]:
    ollama_base = os.getenv("OLLAMA_BASE_URL", "").strip().rstrip("/")
    embed_model = os.getenv("DIFFY_OLLAMA_EMBED_MODEL", "").strip()
    if not ollama_base or not embed_model:
        return None
    try:
        r = httpx.post(
            f"{ollama_base}/api/embed",
            json={"model": embed_model, "input": (text or " ").strip()[:2000]},
            timeout=10.0,
        )
        r.raise_for_status()
        data = r.json() or {}
        embs = data.get("embeddings") or []
        if embs and isinstance(embs[0], list):
            return _fit_vector_dim(embs[0], dim=dim)
    except Exception as e:
        logger.warning(f"Ollama embedding failed for '{embed_model}': {e}")
    return None


def _compute_text_embedding(text: str, dim: int = EMBEDDING_DIM) -> List[float]:
    """Compute a 384-dim semantic embedding using FastEmbed, Ollama/Gemini, or hash fallback."""
    global _LAST_EMBEDDING_BACKEND
    clean_text = (text or "").strip()
    if not clean_text:
        return [0.0] * dim

    backend = os.getenv("DIFFY_EMBEDDING_BACKEND", "auto").strip().lower()
    if backend == "hash":
        _LAST_EMBEDDING_BACKEND = "hash"
        return _compute_hash_embedding(clean_text, dim=dim)

    if backend in ("fastembed", "auto") and os.getenv("DIFFY_FASTEMBED_ENABLED", "true").lower() == "true":
        fe_model = _get_fastembed_model()
        if fe_model is not None:
            try:
                vec = list(next(iter(fe_model.embed([clean_text[:2000]]))))
                _LAST_EMBEDDING_BACKEND = "fastembed"
                return _fit_vector_dim(vec, dim=dim)
            except Exception as e:
                logger.warning(f"FastEmbed inference failed, trying fallback embedder: {e}")

    if backend in ("ollama", "auto"):
        vec = _try_ollama_embedding_sync(clean_text, dim=dim)
        if vec is not None:
            _LAST_EMBEDDING_BACKEND = "ollama"
            return vec

    if backend in ("gemini", "auto"):
        vec = _try_gemini_embedding_sync(clean_text, dim=dim)
        if vec is not None:
            _LAST_EMBEDDING_BACKEND = "gemini"
            return vec

    if _LAST_EMBEDDING_BACKEND != "hash":
        logger.warning("No neural embedding backend succeeded; using deterministic hash embedding fallback.")
    _LAST_EMBEDDING_BACKEND = "hash"
    return _compute_hash_embedding(clean_text, dim=dim)


async def compute_embedding_async(text: str, dim: int = EMBEDDING_DIM) -> List[float]:
    """Non-blocking async wrapper for 384-dim embedding generation."""
    return await asyncio.to_thread(_compute_text_embedding, text, dim)


def get_embedding_backend_status() -> Dict[str, Any]:
    return {
        "configured_backend": os.getenv("DIFFY_EMBEDDING_BACKEND", "auto").strip().lower(),
        "fastembed_model": os.getenv("DIFFY_FASTEMBED_MODEL", DEFAULT_FASTEMBED_MODEL),
        "last_used_backend": _LAST_EMBEDDING_BACKEND,
        "embedding_dim": EMBEDDING_DIM,
    }


def _vector_literal(vec: List[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


class PostgresMemoryManager:
    """Thread-safe Neon PostgreSQL + pgvector memory store for Diffy Agent API."""

    def __init__(self, database_url: Optional[str] = None):
        raw_url = os.getenv("DATABASE_URL", "") if database_url is None else database_url
        self.database_url = raw_url.strip()
        self._schema_initialized = False
        self._init_lock = asyncio.Lock()
        self._conn_lock = threading.Lock()
        self._shared_conn: Optional[psycopg.Connection] = None

    @property
    def enabled(self) -> bool:
        return bool(self.database_url and self.database_url.startswith(("postgresql://", "postgres://")))

    @contextmanager
    def _connect(self):
        if not self.enabled:
            raise RuntimeError("DATABASE_URL is not configured for PostgresMemoryManager")
        with self._conn_lock:
            if self._shared_conn is None or self._shared_conn.closed:
                # prepare_threshold=None avoids PgBouncer prepared-statement conflicts on Neon -pooler
                self._shared_conn = psycopg.connect(
                    self.database_url,
                    row_factory=dict_row,
                    prepare_threshold=None,
                    connect_timeout=10,
                )
            try:
                yield self._shared_conn
            except psycopg.Error:
                try:
                    self._shared_conn.rollback()
                except Exception:
                    try:
                        self._shared_conn.close()
                    except Exception:
                        pass
                    self._shared_conn = None
                raise

    def ensure_schema_sync(self) -> bool:
        """Create pgvector extension and all diffy_agent tables idempotently."""
        if not self.enabled:
            return False
        if self._schema_initialized:
            return True

        ddl_statements = [
            "CREATE EXTENSION IF NOT EXISTS vector;",
            "CREATE SCHEMA IF NOT EXISTS diffy_agent;",
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.sessions (
                session_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT 'app',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.messages (
                id BIGSERIAL PRIMARY KEY,
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT 'app',
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_diffy_messages_user_session ON diffy_agent.messages (user_id, session_id, id DESC);",
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.episodes (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                session_id TEXT,
                summary TEXT NOT NULL,
                emotion_trend TEXT DEFAULT 'neutral',
                embedding vector(384),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_diffy_episodes_user ON diffy_agent.episodes (user_id, created_at DESC);",
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.facts (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                fact_key TEXT NOT NULL,
                fact_value TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                valid_from TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                valid_to TIMESTAMPTZ,
                embedding vector(384),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (user_id, fact_key)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.user_strategies (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                strategy_mode TEXT NOT NULL,
                outcome_score DOUBLE PRECISION NOT NULL DEFAULT 0.5,
                sample_count INTEGER NOT NULL DEFAULT 1,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (user_id, strategy_mode)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.turn_states (
                id BIGSERIAL PRIMARY KEY,
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                channel TEXT NOT NULL,
                analysis_json JSONB NOT NULL,
                routed_skills_json JSONB NOT NULL,
                safety_status TEXT NOT NULL DEFAULT 'safe',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.paired_devices (
                device_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                device_token_hash TEXT UNIQUE NOT NULL,
                device_name TEXT NOT NULL DEFAULT 'ESP32 Speaker',
                active BOOLEAN NOT NULL DEFAULT TRUE,
                paired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.relationship_events (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                person_key TEXT NOT NULL,
                person_label TEXT NOT NULL,
                sentiment TEXT NOT NULL DEFAULT 'neutral',
                event_summary TEXT NOT NULL,
                session_id TEXT,
                channel TEXT NOT NULL DEFAULT 'app',
                embedding vector(384),
                occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_diffy_rel_events_user_person ON diffy_agent.relationship_events (user_id, person_key, occurred_at DESC);",
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.user_patterns (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                pattern_key TEXT NOT NULL,
                pattern_type TEXT NOT NULL,
                person_key TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL,
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                evidence_dates JSONB NOT NULL DEFAULT '[]'::jsonb,
                confidence DOUBLE PRECISION NOT NULL DEFAULT 0.6,
                last_detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (user_id, pattern_key)
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_diffy_patterns_user ON diffy_agent.user_patterns (user_id, confidence DESC, last_detected_at DESC);",
            """
            CREATE TABLE IF NOT EXISTS diffy_agent.proactive_checkins (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                target_channel TEXT NOT NULL DEFAULT 'all',
                checkin_type TEXT NOT NULL DEFAULT 'evening_reflection',
                message TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                scheduled_for TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                delivered_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """,
            "CREATE INDEX IF NOT EXISTS idx_diffy_checkins_user_status ON diffy_agent.proactive_checkins (user_id, status, scheduled_for DESC);",
        ]

        with self._connect() as conn:
            with conn.cursor() as cur:
                for stmt in ddl_statements:
                    cur.execute(stmt)
            conn.commit()

        self._schema_initialized = True
        logger.info("Neon PostgreSQL schema `diffy_agent` initialized successfully.")
        return True

    async def ensure_schema(self) -> bool:
        if not self.enabled:
            return False
        if self._schema_initialized:
            return True
        async with self._init_lock:
            if not self._schema_initialized:
                return await asyncio.to_thread(self.ensure_schema_sync)
        return True

    # ── Device Pairing (Canonical User Identity) ──────────────────────────

    async def pair_device(
        self,
        device_id: str,
        user_id: str,
        device_name: str = "ESP32 Speaker",
    ) -> Dict[str, Any]:
        """Issue or rotate a unique device token linked to a canonical user_id."""
        if not device_id or not user_id or user_id == "default_user":
            raise ValueError("Valid device_id and non-anonymous user_id are required for pairing.")
        await self.ensure_schema()

        raw_token = f"fluai_dev_{secrets.token_urlsafe(32)}"
        token_hash = _hash_token(raw_token)

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.paired_devices
                            (device_id, user_id, device_token_hash, device_name, active, paired_at, last_seen_at)
                        VALUES (%s, %s, %s, %s, TRUE, NOW(), NOW())
                        ON CONFLICT (device_id) DO UPDATE SET
                            user_id = EXCLUDED.user_id,
                            device_token_hash = EXCLUDED.device_token_hash,
                            device_name = EXCLUDED.device_name,
                            active = TRUE,
                            paired_at = NOW(),
                            last_seen_at = NOW();
                        """,
                        (device_id.strip(), user_id.strip(), token_hash, device_name.strip()),
                    )
                conn.commit()

        await asyncio.to_thread(_op)
        return {
            "device_id": device_id.strip(),
            "user_id": user_id.strip(),
            "device_name": device_name.strip(),
            "device_token": raw_token,
        }

    async def resolve_device_user(self, device_token: str) -> Optional[Dict[str, Any]]:
        """Resolve canonical user_id from a per-device bearer token."""
        if not self.enabled or not device_token:
            return None
        await self.ensure_schema()
        token_hash = _hash_token(device_token.strip())

        def _op() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE diffy_agent.paired_devices
                        SET last_seen_at = NOW()
                        WHERE device_token_hash = %s AND active = TRUE
                        RETURNING device_id, user_id, device_name, paired_at;
                        """,
                        (token_hash,),
                    )
                    row = cur.fetchone()
                conn.commit()
                return dict(row) if row else None

        return await asyncio.to_thread(_op)

    # ── Session & Message Memory ──────────────────────────────────────────

    async def append_message(
        self,
        session_id: str,
        user_id: str,
        channel: str,
        role: str,
        content: str,
    ) -> None:
        if not self.enabled or not content.strip():
            return
        await self.ensure_schema()

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.sessions (session_id, user_id, channel, updated_at, metadata)
                        VALUES (%s, %s, %s, NOW(), jsonb_build_object('closed', FALSE))
                        ON CONFLICT (session_id) DO UPDATE SET
                            updated_at = NOW(),
                            metadata = COALESCE(diffy_agent.sessions.metadata, '{}'::jsonb) || jsonb_build_object('closed', FALSE);
                        """,
                        (session_id, user_id, channel),
                    )
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.messages (session_id, user_id, channel, role, content)
                        VALUES (%s, %s, %s, %s, %s);
                        """,
                        (session_id, user_id, channel, role, content),
                    )
                conn.commit()

        await asyncio.to_thread(_op)

    async def get_recent_messages(
        self,
        user_id: str,
        session_id: Optional[str] = None,
        limit: int = 12,
    ) -> List[Dict[str, Any]]:
        """Fetch recent turns across channels (or scoped session) for canonical user_id."""
        if not self.enabled or not user_id or user_id == "default_user":
            return []
        await self.ensure_schema()

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if session_id:
                        cur.execute(
                            """
                            SELECT role, content, channel, created_at
                            FROM diffy_agent.messages
                            WHERE user_id = %s AND session_id = %s
                            ORDER BY id DESC LIMIT %s;
                            """,
                            (user_id, session_id, limit),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT role, content, channel, created_at
                            FROM diffy_agent.messages
                            WHERE user_id = %s
                            ORDER BY id DESC LIMIT %s;
                            """,
                            (user_id, limit),
                        )
                    rows = cur.fetchall()
            rows.reverse()
            return [dict(r) for r in rows]

        return await asyncio.to_thread(_op)

    # ── Semantic Memory (Facts with Trauma Filter) ────────────────────────

    async def store_fact(
        self,
        user_id: str,
        fact_key: str,
        fact_value: str,
        category: str = "general",
        consent: bool = True,
    ) -> bool:
        if not self.enabled or not user_id or user_id == "default_user" or not consent:
            return False
        if _SENSITIVE_DISCLOSURE_PATTERN.search(f"{fact_key} {fact_value}"):
            logger.warning("Skipped storing sensitive disclosure in semantic facts for user privacy.")
            return False
        await self.ensure_schema()
        vec = _vector_literal(await compute_embedding_async(f"{fact_key}: {fact_value}"))

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.facts (user_id, fact_key, fact_value, category, valid_from, valid_to, embedding)
                        VALUES (%s, %s, %s, %s, NOW(), NULL, %s::vector)
                        ON CONFLICT (user_id, fact_key) DO UPDATE SET
                            fact_value = EXCLUDED.fact_value,
                            category = EXCLUDED.category,
                            valid_from = NOW(),
                            valid_to = NULL,
                            embedding = EXCLUDED.embedding;
                        """,
                        (user_id, fact_key.strip(), fact_value.strip(), category, vec),
                    )
                conn.commit()

        await asyncio.to_thread(_op)
        return True

    async def retrieve_relevant_facts(self, user_id: str, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id == "default_user":
            return []
        await self.ensure_schema()
        vec = _vector_literal(await compute_embedding_async(query))

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT fact_key, fact_value, category,
                               1 - (embedding <=> %s::vector) AS similarity
                        FROM diffy_agent.facts
                        WHERE user_id = %s AND (valid_to IS NULL OR valid_to > NOW())
                        ORDER BY embedding <=> %s::vector ASC
                        LIMIT %s;
                        """,
                        (vec, user_id, vec, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    # ── Episodic Memory (Once-Per-Session Cross-Session Summaries) ────────

    async def upsert_session_episode(
        self,
        user_id: str,
        session_id: Optional[str],
        summary: str,
        emotion_trend: str = "neutral",
    ) -> None:
        """Write or replace the single episode summary row owned by `(user_id, session_id)`."""
        if not self.enabled or not user_id or user_id == "default_user" or not summary.strip():
            return
        if _SENSITIVE_DISCLOSURE_PATTERN.search(summary):
            summary = "Sensitive personal safety check-in occurred."
        await self.ensure_schema()
        vec = _vector_literal(await compute_embedding_async(summary))
        clean_summary = summary.strip()

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if session_id:
                        cur.execute(
                            """
                            SELECT id FROM diffy_agent.episodes
                            WHERE user_id = %s AND session_id = %s
                            ORDER BY id DESC;
                            """,
                            (user_id, session_id),
                        )
                        existing = [r["id"] for r in cur.fetchall()]
                        if existing:
                            keep_id = existing[0]
                            cur.execute(
                                """
                                UPDATE diffy_agent.episodes
                                SET summary = %s, emotion_trend = %s, embedding = %s::vector, created_at = NOW()
                                WHERE id = %s;
                                """,
                                (clean_summary, emotion_trend, vec, keep_id),
                            )
                            if len(existing) > 1:
                                cur.execute(
                                    "DELETE FROM diffy_agent.episodes WHERE id = ANY(%s);",
                                    (existing[1:],),
                                )
                            conn.commit()
                            return

                    cur.execute(
                        """
                        INSERT INTO diffy_agent.episodes (user_id, session_id, summary, emotion_trend, embedding)
                        VALUES (%s, %s, %s, %s, %s::vector);
                        """,
                        (user_id, session_id, clean_summary, emotion_trend, vec),
                    )
                conn.commit()

        await asyncio.to_thread(_op)

    async def store_episode(
        self,
        user_id: str,
        session_id: Optional[str],
        summary: str,
        emotion_trend: str = "neutral",
    ) -> None:
        await self.upsert_session_episode(
            user_id=user_id,
            session_id=session_id,
            summary=summary,
            emotion_trend=emotion_trend,
        )

    async def get_session_transcript(
        self,
        user_id: str,
        session_id: str,
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        if not self.enabled or not user_id or not session_id or user_id == "default_user":
            return []
        await self.ensure_schema()

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT role, content, channel, created_at
                        FROM diffy_agent.messages
                        WHERE user_id = %s AND session_id = %s
                        ORDER BY id ASC
                        LIMIT %s;
                        """,
                        (user_id, session_id, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    async def mark_session_closed(self, session_id: str, user_id: str) -> None:
        if not self.enabled or not session_id or not user_id:
            return
        await self.ensure_schema()

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE diffy_agent.sessions
                        SET updated_at = NOW(),
                            metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('closed', TRUE, 'closed_at', NOW()::text)
                        WHERE session_id = %s AND user_id = %s;
                        """,
                        (session_id, user_id),
                    )
                conn.commit()

        await asyncio.to_thread(_op)

    async def find_idle_open_sessions(self, idle_seconds: int = 1800, limit: int = 50) -> List[Dict[str, Any]]:
        """Find unclosed sessions across app/speaker channels silent longer than idle_seconds."""
        if not self.enabled:
            return []
        await self.ensure_schema()
        cutoff = max(1, int(idle_seconds))

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT s.session_id, s.user_id, s.channel, s.updated_at
                        FROM diffy_agent.sessions s
                        WHERE s.user_id NOT IN ('anonymous', 'default_user')
                          AND COALESCE((s.metadata->>'closed')::boolean, FALSE) = FALSE
                          AND s.updated_at < NOW() - (%s * INTERVAL '1 second')
                          AND EXISTS (
                              SELECT 1 FROM diffy_agent.messages m
                              WHERE m.session_id = s.session_id AND m.user_id = s.user_id
                          )
                        ORDER BY s.updated_at ASC
                        LIMIT %s;
                        """,
                        (cutoff, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    # ── Longitudinal Relationship Timeline (People Over Time) ─────────────

    async def append_relationship_event(
        self,
        user_id: str,
        person_key: str,
        person_label: str,
        sentiment: str,
        event_summary: str,
        session_id: Optional[str] = None,
        channel: str = "app",
        consent: bool = True,
    ) -> bool:
        """Append a chronological relationship event without overwriting prior history."""
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user") or not consent:
            return False
        clean_summary = (event_summary or "").strip()
        if not clean_summary:
            return False
        if _SENSITIVE_DISCLOSURE_PATTERN.search(f"{person_key} {clean_summary}"):
            logger.warning("Skipped storing sensitive disclosure in relationship timeline for user privacy.")
            return False

        await self.ensure_schema()
        vec = _vector_literal(await compute_embedding_async(f"{person_label} ({sentiment}): {clean_summary}"))

        def _op() -> bool:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if session_id:
                        cur.execute(
                            """
                            SELECT event_summary FROM diffy_agent.relationship_events
                            WHERE user_id = %s AND person_key = %s AND session_id = %s
                            ORDER BY id DESC LIMIT 1;
                            """,
                            (user_id, person_key, session_id),
                        )
                        prev = cur.fetchone()
                        if prev and prev.get("event_summary") == clean_summary[:240]:
                            return False

                    cur.execute(
                        """
                        INSERT INTO diffy_agent.relationship_events
                            (user_id, person_key, person_label, sentiment, event_summary, session_id, channel, embedding)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector);
                        """,
                        (
                            user_id,
                            person_key[:40],
                            person_label[:60],
                            sentiment[:32],
                            clean_summary[:240],
                            session_id,
                            channel[:32],
                            vec,
                        ),
                    )
                conn.commit()
                return True

        return await asyncio.to_thread(_op)

    async def get_relationship_events(
        self,
        user_id: str,
        person_key: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Retrieve stored relationship timeline events ordered newest-first."""
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user"):
            return []
        await self.ensure_schema()

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if person_key:
                        cur.execute(
                            """
                            SELECT id, person_key, person_label, sentiment, event_summary, session_id, channel, occurred_at
                            FROM diffy_agent.relationship_events
                            WHERE user_id = %s AND person_key = %s
                            ORDER BY occurred_at DESC, id DESC
                            LIMIT %s;
                            """,
                            (user_id, person_key, limit),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT id, person_key, person_label, sentiment, event_summary, session_id, channel, occurred_at
                            FROM diffy_agent.relationship_events
                            WHERE user_id = %s
                            ORDER BY occurred_at DESC, id DESC
                            LIMIT %s;
                            """,
                            (user_id, limit),
                        )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    async def retrieve_relationship_timelines(
        self,
        user_id: str,
        query: str,
        max_persons: int = 3,
        events_per_person: int = 5,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch chronological relationship timelines grouped per person."""
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user"):
            return {}
        await self.ensure_schema()
        vec = _vector_literal(await compute_embedding_async(query or "relationship"))

        def _op() -> Dict[str, List[Dict[str, Any]]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT DISTINCT ON (person_key) person_key
                        FROM diffy_agent.relationship_events
                        WHERE user_id = %s
                        ORDER BY person_key, embedding <=> %s::vector ASC;
                        """,
                        (user_id, vec),
                    )
                    candidate_keys = [r["person_key"] for r in cur.fetchall()][:max_persons]
                    timelines: Dict[str, List[Dict[str, Any]]] = {}
                    for pk in candidate_keys:
                        cur.execute(
                            """
                            SELECT person_key, person_label, sentiment, event_summary, occurred_at
                            FROM diffy_agent.relationship_events
                            WHERE user_id = %s AND person_key = %s
                            ORDER BY occurred_at DESC, id DESC
                            LIMIT %s;
                            """,
                            (user_id, pk, events_per_person),
                        )
                        rows = [dict(r) for r in cur.fetchall()]
                        rows.reverse()
                        if rows:
                            timelines[pk] = rows
                    return timelines

        return await asyncio.to_thread(_op)

    # ── Longitudinal Pattern Storage ──────────────────────────────────────

    async def get_recent_turn_states(self, user_id: str, limit: int = 40) -> List[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user"):
            return []
        await self.ensure_schema()

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT session_id, channel, analysis_json, routed_skills_json, safety_status, created_at
                        FROM diffy_agent.turn_states
                        WHERE user_id = %s
                        ORDER BY created_at DESC, id DESC
                        LIMIT %s;
                        """,
                        (user_id, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    async def upsert_user_pattern(
        self,
        user_id: str,
        pattern_key: str,
        pattern_type: str,
        person_key: str,
        summary: str,
        occurrence_count: int,
        evidence_dates: List[str],
        confidence: float,
    ) -> None:
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user") or not summary.strip():
            return
        if _SENSITIVE_DISCLOSURE_PATTERN.search(summary):
            return
        await self.ensure_schema()

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.user_patterns
                            (user_id, pattern_key, pattern_type, person_key, summary, occurrence_count, evidence_dates, confidence, last_detected_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, NOW())
                        ON CONFLICT (user_id, pattern_key) DO UPDATE SET
                            pattern_type = EXCLUDED.pattern_type,
                            person_key = EXCLUDED.person_key,
                            summary = EXCLUDED.summary,
                            occurrence_count = EXCLUDED.occurrence_count,
                            evidence_dates = EXCLUDED.evidence_dates,
                            confidence = EXCLUDED.confidence,
                            last_detected_at = NOW();
                        """,
                        (
                            user_id,
                            pattern_key[:80],
                            pattern_type[:48],
                            person_key[:40],
                            summary.strip()[:300],
                            int(occurrence_count),
                            json.dumps(evidence_dates),
                            float(confidence),
                        ),
                    )
                conn.commit()

        await asyncio.to_thread(_op)

    async def get_user_patterns(self, user_id: str, limit: int = 5) -> List[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user"):
            return []
        await self.ensure_schema()

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT pattern_key, pattern_type, person_key, summary, occurrence_count, evidence_dates, confidence, last_detected_at
                        FROM diffy_agent.user_patterns
                        WHERE user_id = %s
                        ORDER BY confidence DESC, last_detected_at DESC
                        LIMIT %s;
                        """,
                        (user_id, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    # ── Proactive Check-Ins ───────────────────────────────────────────────

    async def list_proactive_candidate_users(
        self,
        inactive_min_hours: float = 2.0,
        inactive_max_days: int = 7,
        cooldown_hours: float = 12.0,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        """Find non-anonymous active users eligible for a gentle proactive check-in."""
        if not self.enabled:
            return []
        await self.ensure_schema()
        min_sec = max(60, int(inactive_min_hours * 3600))
        max_sec = max(min_sec + 60, int(inactive_max_days * 86400))
        cooldown_sec = max(300, int(cooldown_hours * 3600))

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT user_id, MAX(updated_at) AS last_active_at
                        FROM diffy_agent.sessions
                        WHERE user_id NOT IN ('anonymous', 'default_user')
                        GROUP BY user_id
                        HAVING MAX(updated_at) < NOW() - (%s * INTERVAL '1 second')
                           AND MAX(updated_at) > NOW() - (%s * INTERVAL '1 second')
                           AND NOT EXISTS (
                               SELECT 1 FROM diffy_agent.proactive_checkins pc
                               WHERE pc.user_id = diffy_agent.sessions.user_id
                                 AND pc.created_at > NOW() - (%s * INTERVAL '1 second')
                           )
                        ORDER BY MAX(updated_at) DESC
                        LIMIT %s;
                        """,
                        (min_sec, max_sec, cooldown_sec, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    async def create_proactive_checkin(
        self,
        user_id: str,
        message: str,
        checkin_type: str = "evening_reflection",
        reason: str = "",
        target_channel: str = "all",
    ) -> Optional[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user") or not message.strip():
            return None
        await self.ensure_schema()

        def _op() -> Dict[str, Any]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.proactive_checkins
                            (user_id, target_channel, checkin_type, message, reason, status)
                        VALUES (%s, %s, %s, %s, %s, 'pending')
                        RETURNING id, user_id, target_channel, checkin_type, message, reason, status, scheduled_for, created_at;
                        """,
                        (user_id, target_channel[:24], checkin_type[:48], message.strip()[:500], reason[:200]),
                    )
                    row = cur.fetchone()
                conn.commit()
                return dict(row) if row else {}

        return await asyncio.to_thread(_op)

    async def get_pending_checkins(self, user_id: str, channel: Optional[str] = None, limit: int = 3) -> List[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user"):
            return []
        await self.ensure_schema()

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if channel:
                        cur.execute(
                            """
                            SELECT id, user_id, target_channel, checkin_type, message, reason, status, scheduled_for, created_at
                            FROM diffy_agent.proactive_checkins
                            WHERE user_id = %s AND status = 'pending'
                              AND target_channel IN ('all', %s)
                              AND scheduled_for <= NOW()
                            ORDER BY scheduled_for ASC, id ASC
                            LIMIT %s;
                            """,
                            (user_id, channel, limit),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT id, user_id, target_channel, checkin_type, message, reason, status, scheduled_for, created_at
                            FROM diffy_agent.proactive_checkins
                            WHERE user_id = %s AND status = 'pending'
                              AND scheduled_for <= NOW()
                            ORDER BY scheduled_for ASC, id ASC
                            LIMIT %s;
                            """,
                            (user_id, limit),
                        )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    async def mark_checkin_delivered(
        self,
        checkin_id: int,
        user_id: str,
        session_id: Optional[str] = None,
        channel: str = "app",
    ) -> Optional[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id in ("anonymous", "default_user"):
            return None
        await self.ensure_schema()

        def _op() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE diffy_agent.proactive_checkins
                        SET status = 'delivered', delivered_at = NOW()
                        WHERE id = %s AND user_id = %s
                        RETURNING id, user_id, target_channel, checkin_type, message, reason, status, delivered_at;
                        """,
                        (int(checkin_id), user_id),
                    )
                    row = cur.fetchone()
                conn.commit()
                return dict(row) if row else None

        delivered = await asyncio.to_thread(_op)
        if delivered and delivered.get("message"):
            target_sid = (session_id or "").strip() or f"{user_id}:{channel}"
            await self.append_message(target_sid, user_id, channel, "assistant", delivered["message"])
        return delivered

    async def retrieve_relevant_episodes(self, user_id: str, query: str, limit: int = 3) -> List[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id == "default_user":
            return []
        await self.ensure_schema()
        vec = _vector_literal(await compute_embedding_async(query))

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT summary, emotion_trend, created_at
                        FROM diffy_agent.episodes
                        WHERE user_id = %s
                        ORDER BY embedding <=> %s::vector ASC
                        LIMIT %s;
                        """,
                        (user_id, vec, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    # ── Procedural Memory & Observer Trace ────────────────────────────────

    async def get_latest_turn_state(
        self,
        user_id: str,
        session_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id == "default_user":
            return None
        try:
            await self.ensure_schema()

            def _op() -> Optional[Dict[str, Any]]:
                with self._connect() as conn:
                    with conn.cursor() as cur:
                        if session_id:
                            cur.execute(
                                """
                                SELECT analysis_json, routed_skills_json, safety_status, created_at
                                FROM diffy_agent.turn_states
                                WHERE user_id = %s AND session_id = %s
                                ORDER BY id DESC LIMIT 1;
                                """,
                                (user_id, session_id),
                            )
                        else:
                            cur.execute(
                                """
                                SELECT analysis_json, routed_skills_json, safety_status, created_at
                                FROM diffy_agent.turn_states
                                WHERE user_id = %s
                                ORDER BY id DESC LIMIT 1;
                                """,
                                (user_id,),
                            )
                        row = cur.fetchone()
                        return dict(row) if row else None

            return await asyncio.to_thread(_op)
        except Exception as e:
            logger.warning(f"Could not fetch latest turn state (non-fatal): {e}")
            return None

    async def update_user_strategy(self, user_id: str, strategy_mode: str, outcome_score: float) -> None:
        if not self.enabled or not user_id or user_id == "default_user":
            return
        await self.ensure_schema()

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.user_strategies (user_id, strategy_mode, outcome_score, sample_count, updated_at)
                        VALUES (%s, %s, %s, 1, NOW())
                        ON CONFLICT (user_id, strategy_mode) DO UPDATE SET
                            outcome_score = (diffy_agent.user_strategies.outcome_score * diffy_agent.user_strategies.sample_count + EXCLUDED.outcome_score)
                                            / (diffy_agent.user_strategies.sample_count + 1),
                            sample_count = diffy_agent.user_strategies.sample_count + 1,
                            updated_at = NOW();
                        """,
                        (user_id, strategy_mode, max(0.0, min(1.0, float(outcome_score)))),
                    )
                conn.commit()

        await asyncio.to_thread(_op)

    async def get_preferred_strategies(self, user_id: str, limit: int = 3) -> List[Dict[str, Any]]:
        if not self.enabled or not user_id or user_id == "default_user":
            return []
        await self.ensure_schema()

        def _op() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT strategy_mode, outcome_score, sample_count
                        FROM diffy_agent.user_strategies
                        WHERE user_id = %s
                        ORDER BY outcome_score DESC, sample_count DESC
                        LIMIT %s;
                        """,
                        (user_id, limit),
                    )
                    return [dict(r) for r in cur.fetchall()]

        return await asyncio.to_thread(_op)

    async def record_turn_state(
        self,
        session_id: str,
        user_id: str,
        channel: str,
        analysis: Dict[str, Any],
        routed: Dict[str, Any],
        safety_status: str,
    ) -> None:
        if not self.enabled:
            return
        await self.ensure_schema()

        def _op():
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO diffy_agent.turn_states
                            (session_id, user_id, channel, analysis_json, routed_skills_json, safety_status)
                        VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s);
                        """,
                        (
                            session_id,
                            user_id or "anonymous",
                            channel,
                            json.dumps(analysis, ensure_ascii=False),
                            json.dumps(routed, ensure_ascii=False),
                            safety_status,
                        ),
                    )
                conn.commit()

        await asyncio.to_thread(_op)

    async def build_memory_context(self, user_id: str, session_id: Optional[str], query: str) -> Dict[str, Any]:
        """Gather unified context across Session, Semantic, Episodic, Procedural, Timelines, and Patterns."""
        empty = {
            "history": [],
            "facts": [],
            "episodes": [],
            "strategies": [],
            "previous_turn": None,
            "relationship_timelines": {},
            "patterns": [],
        }
        if not self.enabled or not user_id or user_id == "default_user":
            return empty

        try:
            history, facts, episodes, strategies, previous_turn, relationship_timelines, patterns = await asyncio.gather(
                self.get_recent_messages(user_id=user_id, session_id=session_id, limit=10),
                self.retrieve_relevant_facts(user_id=user_id, query=query, limit=4),
                self.retrieve_relevant_episodes(user_id=user_id, query=query, limit=2),
                self.get_preferred_strategies(user_id=user_id, limit=2),
                self.get_latest_turn_state(user_id=user_id, session_id=session_id),
                self.retrieve_relationship_timelines(user_id=user_id, query=query, max_persons=3, events_per_person=5),
                self.get_user_patterns(user_id=user_id, limit=4),
            )
            return {
                "history": history,
                "facts": facts,
                "episodes": episodes,
                "strategies": strategies,
                "previous_turn": previous_turn,
                "relationship_timelines": relationship_timelines,
                "patterns": patterns,
            }
        except Exception as e:
            logger.warning(f"Unified memory retrieval failed (degrading gracefully): {e}")
            return {**empty, "memory_degraded": True}


_memory_manager_singleton: Optional[PostgresMemoryManager] = None


def get_memory_manager() -> PostgresMemoryManager:
    global _memory_manager_singleton
    if _memory_manager_singleton is None:
        _memory_manager_singleton = PostgresMemoryManager()
    return _memory_manager_singleton
