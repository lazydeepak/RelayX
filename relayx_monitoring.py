"""Relay Monitoring stage-3 watchers (pure logic, no I/O).

Classifies per-slot health signals from a status snapshot dict (the same
fields the dashboard pair summary exposes) and tracks persistence across
ticks. The runner owns all side effects (events, pause, notify); this
module only decides which signals are present and which have persisted
long enough for the slot's configured action.

Conservative by design: a generating Planner
(``waiting_for_planner_completion``) never signals as stalled, however
long it runs. Defaults preserve behaviour: log-only events, no pause.
"""

DEFAULT_MONITORING_CONFIG = {
    "enabled": True,
    "action": "log_only",  # log_only | notify | pause_notify
    "persistent_ticks": 3,
}

ACTIONS = ("log_only", "notify", "pause_notify")


def normalize_monitoring_config(value):
    config = dict(DEFAULT_MONITORING_CONFIG)
    if not isinstance(value, dict):
        return config
    if isinstance(value.get("enabled"), bool):
        config["enabled"] = value["enabled"]
    if value.get("action") in ACTIONS:
        config["action"] = value["action"]
    raw = value.get("persistent_ticks")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        config["persistent_ticks"] = max(1, min(20, int(raw)))
    return config


def evaluate_signals(snapshot, now=None):
    """Return [{key, level, label}] for one status snapshot."""
    if not isinstance(snapshot, dict):
        return []
    signals = []
    phase = str(snapshot.get("phase") or "")
    running = snapshot.get("status") == "running"

    def push(key, level, label):
        signals.append({"key": key, "level": level, "label": label})

    if snapshot.get("unresolved"):
        push("unresolved", "ATTENTION", "unresolved delivery")
    if snapshot.get("error"):
        push("error", "ATTENTION", f"error: {str(snapshot['error'])[:80]}")
    if snapshot.get("recovery_open"):
        push("recovery_open", "ATTENTION", "recovery open")
    if "timeout" in phase.lower():
        push("timeout_phase", "ATTENTION", "timeout phase")
    detector = snapshot.get("loop_detector") or {}
    streak = detector.get("streak") if isinstance(detector, dict) else None
    if isinstance(streak, (int, float)) and streak >= 2:
        push("loop_streak", "WATCH", f"loop streak {int(streak)}")
    cooldown = snapshot.get("planner_cooldown") or {}
    if isinstance(cooldown, dict) and cooldown.get("active"):
        reason = cooldown.get("reason")
        push("planner_cooldown", "WATCH",
             f"planner cooldown: {reason}" if reason else "planner cooldown")
    elapsed = snapshot.get("phase_elapsed_seconds") or 0
    if running and elapsed > 1800 and phase != "waiting_for_planner_completion":
        push("phase_long", "WATCH", f"phase long {int(elapsed // 60)}m ({phase})")
    if running and phase == "waiting_for_worker":
        worker = snapshot.get("worker_observation") or {}
        if isinstance(worker, dict) and worker.get("state") == "idle" and elapsed > 300:
            push("worker_idle_awaited", "WATCH", "worker idle while awaiting report")
    if running and snapshot.get("pending") and elapsed > 600:
        push("pending_long", "WATCH", "pending delivery long")
    op = snapshot.get("current_browser_op") or None
    if isinstance(op, dict) and op.get("started_at") and now:
        age = float(now) - float(op["started_at"])
        if age > 120:
            push("browser_op_long", "WATCH", f"browser op {op.get('name')} running {int(age)}s")
    degraded = snapshot.get("worker_observation") or {}
    if isinstance(degraded, dict) and degraded.get("observation_error"):
        push("worker_read_degraded", "WATCH", "worker read degraded")
    return signals


class WatcherState:
    """Per-slot persistence tracker: signals must persist for N ticks
    before the configured action fires (once per episode)."""

    def __init__(self):
        self.active = {}  # key -> {level,label,first_seen,count,acted}

    def observe(self, signals, config, now):
        """Feed one tick; return (events, actions).

        events: first-sight log events [{key,level,label}].
        actions: persistent ATTENTION signals ready for the configured
        action [{key,level,label}] (each fires once per episode).
        """
        config = normalize_monitoring_config(config)
        events = []
        actions = []
        seen = set()
        ticks_needed = config["persistent_ticks"]
        for signal in signals or []:
            key = signal.get("key")
            if not key:
                continue
            seen.add(key)
            entry = self.active.get(key)
            if entry is None:
                entry = {"level": signal.get("level", "WATCH"),
                         "label": signal.get("label", key),
                         "first_seen": now, "count": 0, "acted": False}
                self.active[key] = entry
                events.append({"key": key, "level": entry["level"],
                               "label": entry["label"]})
            entry["count"] += 1
            entry["level"] = signal.get("level", entry["level"])
            entry["label"] = signal.get("label", entry["label"])
            if (not entry["acted"] and entry["count"] >= ticks_needed
                    and entry["level"] == "ATTENTION"
                    and config["action"] in ("notify", "pause_notify")):
                entry["acted"] = True
                actions.append({"key": key, "level": entry["level"],
                                "label": entry["label"]})
        for key in list(self.active):
            if key not in seen:
                del self.active[key]
        return events, actions

    def snapshot(self, config=None):
        return {
            "config": normalize_monitoring_config(config),
            "active": [
                {"key": key, "level": e["level"], "label": e["label"],
                 "count": e["count"], "first_seen": e["first_seen"],
                 "acted": bool(e["acted"])}
                for key, e in sorted(self.active.items())
            ],
        }

    def to_dict(self):
        return {"active": {k: dict(v) for k, v in self.active.items()}}

    @classmethod
    def from_dict(cls, data):
        watcher = cls()
        if not isinstance(data, dict):
            return watcher
        active = data.get("active")
        if isinstance(active, dict):
            for key, entry in active.items():
                if isinstance(entry, dict):
                    watcher.active[str(key)] = {
                        "level": entry.get("level") or "WATCH",
                        "label": entry.get("label") or str(key),
                        "first_seen": entry.get("first_seen"),
                        "count": int(entry.get("count") or 0),
                        "acted": bool(entry.get("acted")),
                    }
        return watcher
