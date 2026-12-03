"""Longitudinal relationship timelines, behavioral pattern detection, and proactive check-ins."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

_RELATIONSHIP_ALIASES: Dict[str, Tuple[str, ...]] = {
    "wife": ("wife", "patni", "biwi"),
    "husband": ("husband", "pati"),
    "partner": ("partner", "fiance", "fiancee", "boyfriend", "girlfriend"),
    "brother": ("brother", "bhai"),
    "sister": ("sister", "behen", "bahan"),
    "mother": ("mother", "mom", "mum", "mummy", "maa", "mata"),
    "father": ("father", "dad", "papa", "baba", "pita"),
    "parents": ("parents", "maa-baap"),
    "son": ("son", "beta"),
    "daughter": ("daughter", "beti"),
    "friend": ("friend", "dost", "yaar"),
    "manager": ("manager", "boss", "supervisor"),
}

_WORD_TO_PERSON: Dict[str, str] = {
    alias: canonical for canonical, aliases in _RELATIONSHIP_ALIASES.items() for alias in aliases
}

_PERSON_PATTERN = re.compile(
    r"\b(?:(my|mere|meri|mera|with|to|from|about|aur|se)\s+)?("
    + "|".join(sorted(_WORD_TO_PERSON.keys(), key=len, reverse=True))
    + r")\b",
    re.I,
)

_CONFLICT_RE = re.compile(
    r"\b(argu(?:ed|ment|ing)|fight|fought|fighting|quarrel|clash|yell(?:ed|ing)|shout(?:ed|ing)|"
    r"scold(?:ed)?|jhagd(?:a|e|i)|behas|ladai|lada|lad\s+gaye|kaha\s*suni)\b",
    re.I,
)
_UPSET_RE = re.compile(
    r"\b(upset|sad|hurt|cry(?:ing)?|cried|angry|mad|frustrat(?:ed|ing)|disappoint(?:ed)?|"
    r"cold|distant|silent|udaas|dukhi|naraz|gussa|ruth(?:a|i|e)?|toot)\b",
    re.I,
)
_STRESSED_RE = re.compile(
    r"\b(stress(?:ed|ful)?|tense|tension|worried|anxious|overwhelm(?:ed|ing)|"
    r"pareshan|chinta|ghabrahat|dabav)\b",
    re.I,
)
_HAPPY_RE = re.compile(
    r"\b(happy|glad|proud|joy(?:ful)?|calm(?:er)?|peaceful|loving|laugh(?:ed|ing)?|smil(?:ed|ing)|"
    r"better|reconcil(?:ed)?|supportive|khush|shant|behtar|pyaar|muskur|achha|accha)\b",
    re.I,
)

_SENSITIVE_EVENT_RE = re.compile(
    r"(depress|suicid|self.?harm|abuse|medic|mental|violenc|assault|beat|mar.?peet|dahej|आत्महत्या|मारपीट|हिंसा)",
    re.I,
)

_DISTRESS_WORDS = {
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


@dataclass(frozen=True)
class RelationshipEventCandidate:
    person_key: str
    person_label: str
    sentiment: str
    event_summary: str


def _classify_clause_sentiment(clause: str) -> str:
    if _CONFLICT_RE.search(clause):
        return "conflict"
    if _UPSET_RE.search(clause):
        return "upset"
    if _STRESSED_RE.search(clause):
        return "stressed"
    if _HAPPY_RE.search(clause):
        return "happy"
    return "neutral"


def extract_relationship_events(user_text: str) -> List[RelationshipEventCandidate]:
    """Extract chronological per-person events from a user turn without overwriting past ones."""
    text = (user_text or "").strip()
    if not text or _SENSITIVE_EVENT_RE.search(text):
        return []

    clauses = [c.strip() for c in re.split(r"[.!?\n;।]+", text) if c.strip()]
    results: List[RelationshipEventCandidate] = []
    seen: set[Tuple[str, str]] = set()

    for clause in clauses:
        for match in _PERSON_PATTERN.finditer(clause):
            raw_word = match.group(2).lower()
            canonical = _WORD_TO_PERSON.get(raw_word)
            if not canonical:
                continue

            prefix = (match.group(1) or "").strip()
            # Guard generic 'friend' / 'partner' without possessive/relational cue
            if canonical in ("friend", "partner", "parents", "son", "daughter") and not prefix:
                continue

            label = f"{prefix} {match.group(2)}".strip() if prefix.lower() in ("my", "mere", "meri", "mera") else f"my {canonical}"
            sentiment = _classify_clause_sentiment(clause)
            summary = clause[:220]
            dedup_key = (canonical, summary.lower())
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            results.append(
                RelationshipEventCandidate(
                    person_key=canonical,
                    person_label=label,
                    sentiment=sentiment,
                    event_summary=summary,
                )
            )
    return results


def _parse_local_datetime(raw_ts: Any, tz_offset_minutes: int) -> Optional[datetime]:
    """Convert datetime or ISO timestamp into target local timezone."""
    dt: Optional[datetime] = None
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    elif isinstance(raw_ts, str) and raw_ts.strip():
        try:
            dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
        except Exception:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    target_tz = timezone(timedelta(minutes=tz_offset_minutes))
    return dt.astimezone(target_tz)


def _longest_consecutive_week_streak(sorted_dates: List[Any]) -> Tuple[int, List[str]]:
    """Return (longest_streak, [iso_dates]) for dates spaced exactly 7 days apart."""
    if not sorted_dates:
        return 0, []
    unique_dates = sorted(set(sorted_dates))
    best_streak = 1
    best_chain = [unique_dates[0]]
    curr_chain = [unique_dates[0]]

    for d in unique_dates[1:]:
        if (d - curr_chain[-1]).days == 7:
            curr_chain.append(d)
        else:
            if len(curr_chain) >= best_streak:
                best_streak = len(curr_chain)
                best_chain = list(curr_chain)
            curr_chain = [d]

    if len(curr_chain) >= best_streak:
        best_streak = len(curr_chain)
        best_chain = list(curr_chain)

    return best_streak, [d.isoformat() for d in best_chain]


def _detect_person_patterns(
    events: List[Dict[str, Any]],
    tz_offset_minutes: int,
) -> List[Dict[str, Any]]:
    """Detect weekday streaks, repeated friction, and positive shifts on relationship timelines."""
    detected: List[Dict[str, Any]] = []
    by_person: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for ev in events:
        pk = (ev.get("person_key") or "").strip().lower()
        if pk and not _SENSITIVE_EVENT_RE.search(ev.get("event_summary") or ""):
            by_person[pk].append(ev)

    for person_key, p_events in by_person.items():
        by_weekday: Dict[str, List[Any]] = defaultdict(list)
        neg_dates: List[str] = []
        ordered = sorted(
            p_events,
            key=lambda e: _parse_local_datetime(e.get("occurred_at"), tz_offset_minutes) or datetime.min.replace(tzinfo=timezone.utc),
        )
        sentiments = [(e.get("sentiment") or "neutral").lower() for e in ordered]

        for ev in ordered:
            sent = (ev.get("sentiment") or "neutral").lower()
            dt = _parse_local_datetime(ev.get("occurred_at"), tz_offset_minutes)
            if dt is None:
                continue
            if sent in ("conflict", "upset", "stressed"):
                by_weekday[dt.strftime("%A")].append(dt.date())
                neg_dates.append(dt.date().isoformat())

        for weekday_name, w_dates in by_weekday.items():
            streak, chain_iso = _longest_consecutive_week_streak(w_dates)
            if streak >= 2:
                detected.append({
                    "pattern_key": f"person_weekday_streak:{person_key}:{weekday_name.lower()}",
                    "pattern_type": "relationship_day_streak",
                    "person_key": person_key,
                    "summary": (
                        f"Arguments or tension involving your {person_key} occurred on "
                        f"{streak} {weekday_name}s in a row."
                    ),
                    "occurrence_count": streak,
                    "evidence_dates": chain_iso,
                    "confidence": round(min(0.95, 0.65 + 0.08 * streak), 2),
                })
            elif len(set(w_dates)) >= 3:
                unique_iso = [d.isoformat() for d in sorted(set(w_dates))]
                detected.append({
                    "pattern_key": f"person_weekday_repeat:{person_key}:{weekday_name.lower()}",
                    "pattern_type": "relationship_day_repeat",
                    "person_key": person_key,
                    "summary": (
                        f"Tension involving your {person_key} has repeated on {weekday_name}s "
                        f"({len(unique_iso)} times)."
                    ),
                    "occurrence_count": len(unique_iso),
                    "evidence_dates": unique_iso[-6:],
                    "confidence": 0.74,
                })

        if len(neg_dates) >= 3:
            detected.append({
                "pattern_key": f"relationship_recurring_strain:{person_key}",
                "pattern_type": "recurring_conflict",
                "person_key": person_key,
                "summary": f"Recurring stress around your {person_key} across {len(neg_dates)} recent moments.",
                "occurrence_count": len(neg_dates),
                "evidence_dates": sorted(set(neg_dates))[-6:],
                "confidence": 0.76,
            })

        if len(sentiments) >= 2 and sentiments[-1] == "happy" and any(s in ("conflict", "upset", "stressed") for s in sentiments[:-1]):
            detected.append({
                "pattern_key": f"relationship_shift:{person_key}:positive",
                "pattern_type": "emotion_trend",
                "person_key": person_key,
                "summary": f"Things with your {person_key} recently shifted toward happier moments after earlier tension.",
                "occurrence_count": len(sentiments),
                "evidence_dates": [],
                "confidence": 0.70,
            })

    return detected


def _time_bucket(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 22:
        return "evening"
    return "late_night"


def _detect_time_mood_patterns(
    turn_states: List[Dict[str, Any]],
    tz_offset_minutes: int,
) -> List[Dict[str, Any]]:
    """Detect recurring distress patterns tied to specific times of day."""
    distress_by_bucket: Dict[str, List[str]] = defaultdict(list)
    for row in turn_states:
        dt = _parse_local_datetime(row.get("created_at"), tz_offset_minutes)
        if dt is None:
            continue
        analysis = row.get("analysis_json") or {}
        understanding = analysis.get("understanding") or {}
        emos = {str(e).lower() for e in (understanding.get("emotional_signals") or [])}
        if emos & _DISTRESS_WORDS:
            distress_by_bucket[_time_bucket(dt.hour)].append(dt.date().isoformat())

    patterns: List[Dict[str, Any]] = []
    for bucket, dates in distress_by_bucket.items():
        if len(dates) >= 3:
            label = bucket.replace("_", " ")
            patterns.append({
                "pattern_key": f"mood_time_cycle:{bucket}",
                "pattern_type": "mood_time_cycle",
                "person_key": "",
                "summary": f"Stress or distress tends to come up most often during {label} hours ({len(dates)} recent times).",
                "occurrence_count": len(dates),
                "evidence_dates": sorted(set(dates))[-6:],
                "confidence": round(min(0.9, 0.6 + 0.05 * len(dates)), 2),
            })
    return patterns


def detect_longitudinal_patterns(
    relationship_events: List[Dict[str, Any]],
    turn_states: List[Dict[str, Any]],
    tz_offset_minutes: int = 330,
) -> List[Dict[str, Any]]:
    """Analyze durable timelines and turn timestamps for factual behavioral patterns."""
    patterns = _detect_person_patterns(relationship_events, tz_offset_minutes)
    patterns.extend(_detect_time_mood_patterns(turn_states, tz_offset_minutes))
    patterns.sort(key=lambda p: (p.get("confidence", 0.0), p.get("occurrence_count", 0)), reverse=True)
    return patterns


def compose_proactive_checkin(
    *,
    facts: Optional[List[Dict[str, Any]]] = None,
    episodes: Optional[List[Dict[str, Any]]] = None,
    relationship_events: Optional[List[Dict[str, Any]]] = None,
    patterns: Optional[List[Dict[str, Any]]] = None,
    hour_local: int = 19,
) -> Tuple[str, str, str]:
    """Compose a warm, privacy-safe proactive check-in. Returns (checkin_type, message, reason)."""
    name = ""
    lang = "english"
    for f in facts or []:
        fk = f.get("fact_key")
        fv = str(f.get("fact_value") or "").strip()
        if fk == "preferred_name" and fv:
            name = f" {fv}"
        elif fk == "communication_preference" and fv:
            lang = fv.lower()

    recent_text = " ".join(
        str(e.get("summary") or "") for e in (episodes or [])[:2]
    )
    if lang not in ("hinglish", "hindi") and re.search(r"\b(hai|hain|kaise|kaisa|aaj|mera|meri)\b", recent_text, re.I):
        lang = "hinglish"
    elif re.search(r"[\u0900-\u097F]", recent_text):
        lang = "hindi"

    # Follow up on recent non-sensitive relationship/pattern context first
    safe_events = [
        ev for ev in (relationship_events or [])
        if not _SENSITIVE_EVENT_RE.search(str(ev.get("event_summary") or ""))
    ]
    safe_patterns = [
        pt for pt in (patterns or [])
        if not _SENSITIVE_EVENT_RE.search(str(pt.get("summary") or ""))
    ]

    if safe_events:
        latest = safe_events[0]
        person = latest.get("person_label") or latest.get("person_key") or "family"
        sent = (latest.get("sentiment") or "").lower()
        if sent in ("conflict", "upset", "stressed"):
            if lang == "hinglish":
                return (
                    "relationship_followup",
                    f"Namaste{name}! Shaam ko bas aapka haal-chaal poochne ke liye message kiya — aaj aapka din kaisa raha, aur {person} ke saath ab sab kaisa chal raha hai?",
                    f"followup:{latest.get('person_key', 'relationship')}",
                )
            if lang == "hindi":
                return (
                    "relationship_followup",
                    f"नमस्ते{name}! बस आपका हाल-चाल पूछने के लिए संदेश भेजा — आज आपका दिन कैसा रहा, और अब घर में सब कैसा चल रहा है?",
                    f"followup:{latest.get('person_key', 'relationship')}",
                )
            return (
                "relationship_followup",
                f"Hey{name}, just checking in on you this evening — how was your day, and how are things feeling with {person} now?",
                f"followup:{latest.get('person_key', 'relationship')}",
            )

    if safe_patterns and safe_patterns[0].get("person_key"):
        pk = safe_patterns[0]["person_key"]
        if lang == "hinglish":
            return (
                "pattern_checkin",
                f"Good evening{name}! Aaj ka din kaisa raha? Dhyan rakhiye aur jab baat karne ka mann ho zaroor batana.",
                f"pattern:{pk}",
            )
        return (
            "pattern_checkin",
            f"Good evening{name}! How has your day been going today?",
            f"pattern:{pk}",
        )

    is_evening = 17 <= hour_local <= 22
    if lang == "hinglish":
        msg = (
            f"Good evening{name}! Aaj aapka din kaisa raha?"
            if is_evening
            else f"Namaste{name}! Bas haal-chaal pooch raha tha — aaj aap kaisa mehsoos kar rahe hain?"
        )
    elif lang == "hindi":
        msg = (
            f"शुभ संध्या{name}! आज आपका दिन कैसा रहा?"
            if is_evening
            else f"नमस्ते{name}! आज आप कैसा महसूस कर रहे हैं?"
        )
    else:
        msg = (
            f"Good evening{name}! How was your day today?"
            if is_evening
            else f"Hi{name}! Just checking in on you — how is your day going so far?"
        )
    return ("evening_reflection" if is_evening else "general_checkin", msg, "scheduled_reflection")
