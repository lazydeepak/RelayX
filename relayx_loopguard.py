"""Loop detection over relayed planner/worker messages (pure logic, no I/O).

The relay loop can degenerate into short, content-free ping-pong (bare
Relay watermark plus a single sentence, repeated). This detector watches
only relayed messages (planner prompts and worker reports), normalizes
away the Relay envelope, and warns/pauses when bare-short messages repeat
consecutively with near-duplicate or no-progress corroboration.

Stop/hold wording in a short message is an intentional halt, not loop
evidence, so it is exempt; in longer messages stop/hold words are ordinary
prompt content and the detector does not apply at all.

The detector is deliberately conservative: one short legitimate message
("Done", "Blocked: need X") never triggers anything on its own. Decisions
are advisory objects; the runner owns all state changes (events, pause).
"""

import hashlib
import re
import time
from dataclasses import dataclass, field

_WATERMARK_RE = re.compile(r"^\[Relay\s+[^\]]+\]\s*")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")
_STOP_HOLD_RE = re.compile(r"\b(stop|hold)\b", re.IGNORECASE)
_STRUCTURED_RE = re.compile(r"(?m)^\s*(```|#{1,6}\s|[-*+]\s|\d+[.)]\s|\|.*\|)")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

MAX_BARE_CHARS = 200
MAX_BARE_WORDS = 25
NEAR_DUPLICATE_JACCARD = 0.8

# User-adjustable detection configuration (Engine behavior settings feed
# these through the runner on every observation). Defaults preserve the
# original fixed behaviour exactly.
DEFAULT_LOOP_CONFIG = {
    "max_bare_chars": MAX_BARE_CHARS,
    "max_bare_words": MAX_BARE_WORDS,
    "near_duplicate_jaccard": NEAR_DUPLICATE_JACCARD,
    "warn_streak": 2,
    "pause_streak": 2,
    "use_near_duplicate": True,
    "use_no_progress": True,
    "require_both": True,
    "exempt_stop_hold": True,
    "exempt_phrases": [],
    "enabled": False,
    "notify_ends": False,
    "watch_planner_messages": True,
    "watch_worker_messages": True,
    "action": "pause_notify",
}


def normalize_loop_config(value):
    config = dict(DEFAULT_LOOP_CONFIG)
    if not isinstance(value, dict):
        return config
    for key in ("max_bare_chars", "max_bare_words", "warn_streak", "pause_streak"):
        raw = value.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            config[key] = int(raw)
    raw = value.get("near_duplicate_jaccard")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        config["near_duplicate_jaccard"] = float(raw)
    for key in ("use_near_duplicate", "use_no_progress", "require_both", "exempt_stop_hold",
                "enabled", "notify_ends", "watch_planner_messages", "watch_worker_messages"):
        if isinstance(value.get(key), bool):
            config[key] = value[key]
    if value.get("action") in ("warn_only", "notify_only", "pause_silent", "pause_notify"):
        config["action"] = value["action"]
    phrases = value.get("exempt_phrases")
    if isinstance(phrases, (list, tuple)):
        config["exempt_phrases"] = [str(p).strip().lower() for p in phrases if str(p).strip()]
    elif isinstance(phrases, str):
        config["exempt_phrases"] = [p.strip().lower() for p in phrases.split(",") if p.strip()]
    return config


def normalize_relay_body(text):
    """Strip Relay watermark envelope(s) and collapse whitespace."""
    body = str(text or "").strip()
    previous = None
    while previous != body:
        previous = body
        body = _WATERMARK_RE.sub("", body, count=1).strip()
    return " ".join(body.split())


def _tokens(body):
    return set(_TOKEN_RE.findall(body.lower()))


def _sentence_count(body):
    if not body:
        return 0
    return len([part for part in _SENTENCE_RE.split(body) if part.strip()])


def is_bare_short(body, max_chars=MAX_BARE_CHARS, max_words=MAX_BARE_WORDS):
    """Watermark-only or a single short sentence with no structure."""
    if not body:
        return True
    if len(body) > max_chars or len(body.split()) > max_words:
        return False
    if _STRUCTURED_RE.search(body):
        return False
    return _sentence_count(body) <= 1


@dataclass(frozen=True)
class LoopDecision:
    action: str  # "none" | "warn" | "pause"
    reason: str = ""
    streak: int = 0
    bare_short: bool = False
    near_duplicate: bool = False
    no_progress: bool = False
    exempt_stop_hold: bool = False


@dataclass
class LoopDetector:
    """Stateful streak/similarity tracker over relayed messages."""

    streak: int = 0
    observations: int = 0
    last_cycle_count: object = None
    last_action: str = "none"
    last_reason: str = ""
    _tokens_by_direction: dict = field(default_factory=dict)
    _paused_at_streak: int = 0
    _streak_start_cycle: object = None
    _recent: list = field(default_factory=list)
    pending_worker_notification: object = None
    last_notification: dict = field(default_factory=dict)
    config: dict = field(default_factory=lambda: dict(DEFAULT_LOOP_CONFIG))

    def configure(self, value):
        self.config = normalize_loop_config(value)

    def _record_recent(self, *, direction, body, bare, near_duplicate,
                       no_progress, action, exempt, timestamp):
        digest = hashlib.sha256(body.encode("utf8")).hexdigest()[:12]
        self._recent.append({
            "at": timestamp if timestamp is not None else time.time(),
            "direction": direction,
            "digest": digest,
            "chars": len(body),
            "words": len(body.split()),
            "bare_short": bare,
            "near_duplicate": near_duplicate,
            "no_progress": no_progress,
            "action": action,
            "exempt_stop_hold": exempt,
        })
        del self._recent[:-20]

    def reset(self):
        """Clear streak/evidence (operator action; relay itself untouched)."""
        self.streak = 0
        self.observations = 0
        self.last_cycle_count = None
        self.last_action = "none"
        self.last_reason = ""
        self._tokens_by_direction = {}
        self._paused_at_streak = 0
        self._streak_start_cycle = None
        self._recent = []
        self.pending_worker_notification = None
        self.last_notification = {}

    def reset_streak(self):
        """Clear only streak/similarity state (enable transition), keeping
        observations and recent evidence for the record."""
        self.streak = 0
        self._tokens_by_direction = {}
        self._paused_at_streak = 0
        self._streak_start_cycle = None

    def queue_worker_notification(self, text):
        """Queue one worker-end notification; False if one is already pending."""
        if self.pending_worker_notification:
            return False
        self.pending_worker_notification = str(text or "")
        return True

    def clear_pending_worker_notification(self):
        self.pending_worker_notification = None

    def observe(self, *, direction, message_id, text, cycle_count=None, timestamp=None):
        body = normalize_relay_body(text)
        if body.upper().startswith("LOOPGUARD"):
            # Acknowledgement of a loop-detector notification from either
            # end: operator-driven, never loop evidence.
            self.streak = 0
            self._streak_start_cycle = None
            self.last_cycle_count = cycle_count
            self.last_action = "none"
            self.last_reason = "loopguard acknowledgement"
            self.observations += 1
            self._record_recent(direction=direction, body=body, bare=False,
                                near_duplicate=False, no_progress=False,
                                action="none", exempt=True, timestamp=timestamp)
            return LoopDecision("none", "loopguard acknowledgement", 0, exempt_stop_hold=True)
        config = self.config or DEFAULT_LOOP_CONFIG
        words = body.split()
        lowered = body.lower()
        exempt = any(phrase in lowered for phrase in config.get("exempt_phrases") or [])
        if not exempt and config.get("exempt_stop_hold", True):
            exempt = bool(_STOP_HOLD_RE.search(body)) and len(words) <= config.get("max_bare_words", MAX_BARE_WORDS)
        if exempt:
            # Intentional halt wording in a short message is handled by
            # the normal stop/hold flow, not loop detection.
            self.streak = 0
            self._streak_start_cycle = None
            self._tokens_by_direction[direction] = set()
            self.last_cycle_count = cycle_count
            self.last_action = "none"
            self.last_reason = "stop/hold exempt"
            self.observations += 1
            self._record_recent(direction=direction, body=body, bare=False,
                                near_duplicate=False, no_progress=False,
                                action="none", exempt=True, timestamp=timestamp)
            return LoopDecision("none", "stop/hold exempt", 0, exempt_stop_hold=True)

        bare = is_bare_short(body, config.get("max_bare_chars", MAX_BARE_CHARS),
                             config.get("max_bare_words", MAX_BARE_WORDS))
        if bare:
            if self.streak == 0:
                self._streak_start_cycle = cycle_count
            self.streak += 1
        else:
            self.streak = 0
            self._streak_start_cycle = None

        tokens = _tokens(body)
        previous_tokens = self._tokens_by_direction.get(direction) or set()
        near_duplicate = bool(
            bare and tokens and previous_tokens
            and len(tokens & previous_tokens) / len(tokens | previous_tokens)
            >= float(config.get("near_duplicate_jaccard", NEAR_DUPLICATE_JACCARD))
        )
        no_progress = bool(
            cycle_count is not None
            and self._streak_start_cycle is not None
            and cycle_count == self._streak_start_cycle
        )

        if bare:
            self._tokens_by_direction[direction] = tokens
        else:
            self._tokens_by_direction.pop(direction, None)

        enabled_signals = []
        if config.get("use_near_duplicate", True):
            enabled_signals.append(near_duplicate)
        if config.get("use_no_progress", True):
            enabled_signals.append(no_progress)
        if not enabled_signals:
            corroborated = bare
        elif config.get("require_both", True):
            corroborated = all(enabled_signals)
        else:
            corroborated = any(enabled_signals)
        pause_streak = int(config.get("pause_streak", 2) or 2)
        warn_streak = int(config.get("warn_streak", 2) or 2)
        extended = bool(
            (no_progress if config.get("use_no_progress", True) else corroborated))
        if self.streak >= pause_streak and corroborated:
            action = "pause"
            reason = "repeated bare-short messages with no progress"
        elif self.streak >= pause_streak + 1 and extended:
            action = "pause"
            reason = "repeated bare-short messages with no progress"
        elif self.streak >= warn_streak:
            action = "warn"
            reason = "consecutive bare-short relayed messages"
        else:
            action = "none"
            reason = ""

        if action == "pause" and self.streak <= self._paused_at_streak:
            # Already paused for this streak; do not re-fire every message.
            action = "warn"
            reason = "loop already paused for this streak"
        if action == "pause":
            self._paused_at_streak = self.streak

        self.last_cycle_count = cycle_count
        self.last_action = action
        self.last_reason = reason
        self.observations += 1
        self._record_recent(direction=direction, body=body, bare=bare,
                            near_duplicate=near_duplicate, no_progress=no_progress,
                            action=action, exempt=False, timestamp=timestamp)
        return LoopDecision(action, reason, self.streak, bare,
                            near_duplicate, no_progress)

    def to_dict(self):
        return {
            "streak": self.streak,
            "observations": self.observations,
            "last_cycle_count": self.last_cycle_count,
            "last_action": self.last_action,
            "last_reason": self.last_reason,
            "paused_at_streak": self._paused_at_streak,
            "streak_start_cycle": self._streak_start_cycle,
            "pending_worker_notification": self.pending_worker_notification,
            "last_notification": dict(self.last_notification or {}),
            "recent": [dict(row) for row in self._recent[-20:] if isinstance(row, dict)],
            "thresholds": {"max_bare_chars": (self.config or {}).get("max_bare_chars", MAX_BARE_CHARS),
                           "max_bare_words": (self.config or {}).get("max_bare_words", MAX_BARE_WORDS),
                           "near_duplicate_jaccard": (self.config or {}).get("near_duplicate_jaccard", NEAR_DUPLICATE_JACCARD),
                           "warn_streak": (self.config or {}).get("warn_streak", 2),
                           "pause_streak": (self.config or {}).get("pause_streak", 2),
                           "use_near_duplicate": (self.config or {}).get("use_near_duplicate", True),
                           "use_no_progress": (self.config or {}).get("use_no_progress", True),
                           "require_both": (self.config or {}).get("require_both", True),
                           "exempt_stop_hold": (self.config or {}).get("exempt_stop_hold", True),
                           "exempt_phrases": list((self.config or {}).get("exempt_phrases") or [])},
            "config": dict(self.config or DEFAULT_LOOP_CONFIG),
            "token_digests": {
                direction: hashlib.sha256(
                    " ".join(sorted(tokens)).encode("utf8")).hexdigest()[:16]
                for direction, tokens in self._tokens_by_direction.items()
            },
        }

    @classmethod
    def from_dict(cls, data):
        detector = cls()
        if not isinstance(data, dict):
            return detector
        try:
            detector.streak = int(data.get("streak") or 0)
            detector.observations = int(data.get("observations") or 0)
            detector.last_cycle_count = data.get("last_cycle_count")
            detector.last_action = str(data.get("last_action") or "none")
            detector.last_reason = str(data.get("last_reason") or "")
            detector._paused_at_streak = int(data.get("paused_at_streak") or 0)
            detector._streak_start_cycle = data.get("streak_start_cycle")
            pending = data.get("pending_worker_notification")
            detector.pending_worker_notification = pending if isinstance(pending, str) and pending else None
            last_notif = data.get("last_notification")
            detector.last_notification = dict(last_notif) if isinstance(last_notif, dict) else {}
            detector._recent = [dict(row) for row in (data.get("recent") or [])
                                if isinstance(row, dict)][-20:]
        except (TypeError, ValueError):
            return cls()
        # Token sets themselves are not persisted (content hygiene); the
        # first observation after a restart simply has no near-duplicate
        # comparison for its direction.
        return detector
