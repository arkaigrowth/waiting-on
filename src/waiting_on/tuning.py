"""View-time tuning for the open-loops ledger.

Spine-aligned principle: the ledger stores *facts*; tunable verdicts (how stale
is "forgotten") are computed when you look, from thresholds read fresh each time.
This is what lets a slider retune the view instantly, with no transcript re-scan.

`classify_agent_flags` is the single source of truth for agent-line state; the
adapter calls it at collect time (to bake a default), and `reclassify_agent`
calls it at view time with hot-read thresholds.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_IDLE_HOURS = 2.0
DEFAULT_MAX_AGE_DAYS = 14.0


@dataclass(frozen=True)
class TuningConfig:
    """Hot-read tuning thresholds. Zero-config defaults match the adapter's bake."""

    idle_hours: float = DEFAULT_IDLE_HOURS
    max_age_days: float = DEFAULT_MAX_AGE_DAYS

    @classmethod
    def load(cls, path: Path | None = None) -> "TuningConfig":
        resolved = path or _default_tuning_path()
        if not resolved.exists():
            return cls()
        try:
            with resolved.open("rb") as handle:
                payload = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError):
            return cls()
        section = payload.get("tuning") if isinstance(payload.get("tuning"), dict) else payload
        return cls(
            idle_hours=_float(section.get("idle_hours"), DEFAULT_IDLE_HOURS),
            max_age_days=_float(section.get("max_age_days"), DEFAULT_MAX_AGE_DAYS),
        )

    def with_overrides(self, *, idle_hours: float | None = None, max_age_days: float | None = None) -> "TuningConfig":
        return TuningConfig(
            idle_hours=self.idle_hours if idle_hours is None else float(idle_hours),
            max_age_days=self.max_age_days if max_age_days is None else float(max_age_days),
        )

    def save(self, path: Path | None = None) -> Path:
        resolved = path or _default_tuning_path()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(
            "[tuning]\n"
            f"idle_hours = {self.idle_hours}\n"
            f"max_age_days = {self.max_age_days}\n",
            encoding="utf-8",
        )
        return resolved


def classify_agent_flags(
    tail_kind: str, *, stale: bool, is_live: bool, too_old: bool = False
) -> tuple[str, str, str, float, tuple[str, ...]]:
    """Map an agent session's tail facts to (state, ball, priority, confidence, reasons).

    Single source of truth shared by the adapter (collect-time bake) and the
    view-time reclassifier. Mirrors the original adapter heuristic exactly."""
    if tail_kind == "resolved":
        return ("resolved", "none", "P3", 0.65, ("session_closed_with_summary",))

    if tail_kind in ("assistant_awaiting", "plan_pending"):
        reason = "plan_approval_pending" if tail_kind == "plan_pending" else "assistant_awaiting_input"
        if is_live:
            return ("no_action", "none", "P3", 0.55, (reason, "live_session"))
        if not stale:
            return ("no_action", "none", "P3", 0.55, (reason, "within_idle_window"))
        if too_old:
            return ("no_action", "none", "P3", 0.5, (reason, "stale_beyond_window"))
        return ("waiting_on_me", "me", "P2", 0.6, (reason, "idle_beyond_threshold"))

    if tail_kind == "user_last":
        return ("no_action", "none", "P3", 0.55, ("user_spoke_last",))

    if tail_kind == "agent_pending":
        reason = "agent_pending_abandoned" if stale else "agent_working"
        return ("no_action", "none", "P3", 0.55, (reason,))

    return ("no_action", "none", "P3", 0.55, ("assistant_statement_no_ask",))


def reclassify_agent(
    *,
    tail_kind: str,
    last_event_at: datetime | None,
    is_live: bool,
    now: datetime,
    tuning: TuningConfig,
) -> tuple[str, str, str, float, tuple[str, ...]]:
    """Recompute an agent line's state from stored facts + hot thresholds."""
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    stale = False
    too_old = False
    if last_event_at is not None:
        if last_event_at.tzinfo is None:
            last_event_at = last_event_at.replace(tzinfo=timezone.utc)
        idle_seconds = (now - last_event_at).total_seconds()
        stale = idle_seconds >= tuning.idle_hours * 3600.0
        if tuning.max_age_days > 0:
            too_old = idle_seconds > tuning.max_age_days * 86400.0
    return classify_agent_flags(tail_kind, stale=stale, is_live=is_live, too_old=too_old)


def _default_tuning_path() -> Path:
    override = os.environ.get("WAITING_ON_TUNING")
    if override:
        return Path(override).expanduser()
    config = os.environ.get("WAITING_ON_CONFIG")
    if config:
        return Path(config).expanduser().parent / "tuning.toml"
    return Path("~/.config/waiting-on/tuning.toml").expanduser()


def _float(value: object, fallback: float) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed >= 0 else fallback
