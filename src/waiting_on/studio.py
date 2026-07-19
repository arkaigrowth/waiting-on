"""waiting-on Studio - a textual TUI over the open-loops ledger.

A read/tune-only daily-driver: domain tabs, channel chips, a loops table, a
plain-language detail card, and a four-segment statusline. It calls the
``Ledger`` and ``TuningConfig`` library directly (no subprocess) and never opens
a domain outside the active profile's allow-list. It cannot send, approve, or
reset anything - the only writes it makes are to ``tuning.toml`` via the dials.

See docs/studio-spec.md for the blessed layout and keybindings.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static, Tab, Tabs

from .config import WaitingOnConfig
from .ledger import Ledger
from .tuning import TuningConfig

# Semantic colors ported from the pi statusline grammar / the CLI card:
#   on-you  -> ember orange (xterm 209)   on-them -> calm blue (xterm 110)
COLOR_ON_YOU = "#ff875f"
COLOR_ON_THEM = "#87afd7"
COLOR_OK = "#5faf5f"
COLOR_WARN = "#d7af5f"
COLOR_BAD = "#d75f5f"
COLOR_DIM = "#7a7a7a"

ALL_TAB = "tab-all"
CHANNELS = ("email", "agent", "voice")
CHANNEL_LABELS = {"email": "email", "agent": "agent", "voice": "voice"}
SORT_MODES = ("priority", "age", "domain", "channel")

# Plain-language state labels - never the raw enum, never jargon.
STATE_LABELS = {
    "waiting_on_me": ("● waiting on YOU", COLOR_ON_YOU),
    "waiting_on_them": ("○ waiting on them", COLOR_ON_THEM),
    "resolved": ("✓ resolved", COLOR_OK),
    "ignored": ("- ignored", COLOR_DIM),
    "no_action": ("· nothing owed", COLOR_DIM),
}
BALL_LABELS = {"me": "on YOU", "them": "on them", None: "all"}


def _fmt_age(last_event_at: str | None, now: datetime) -> str:
    """Compact human age like ``5m`` / ``3h`` / ``2d`` from an ISO timestamp."""
    when = _parse(last_event_at)
    if when is None:
        return "-"
    seconds = max(0.0, (now - when).total_seconds())
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _age_seconds(last_event_at: str | None, now: datetime) -> float:
    when = _parse(last_event_at)
    if when is None:
        return 0.0
    return max(0.0, (now - when).total_seconds())


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text[:19])
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(round(value, 2))


class Chip(Static):
    """A clickable channel toggle. Active chips let their channel through."""

    def __init__(self, channel: str) -> None:
        super().__init__(id=f"chip-{channel}")
        self.channel = channel
        self.active = True
        self._paint()

    def _paint(self) -> None:
        mark = "◉" if self.active else "○"
        self.update(f"{mark} {CHANNEL_LABELS[self.channel]}")
        self.set_class(self.active, "active")

    def toggle(self) -> None:
        self.active = not self.active
        self._paint()

    def on_click(self) -> None:  # pragma: no cover - exercised via Pilot click
        app = self.app
        if isinstance(app, StudioApp):
            app.toggle_channel(self.channel)


class StudioApp(App):
    """waiting-on Studio: read/tune-only cross-domain open-loops browser."""

    CSS = """
    Screen { layers: base; }
    /* Tabs must be pinned: with height:auto it greedily claims the whole
       vertical and pushes the table/detail/statusline off-screen. */
    #tabs-row { height: 2; }
    #chips { height: auto; padding: 0 1; }
    #chips Chip {
        width: auto;
        padding: 0 1;
        margin: 0 1 0 0;
        color: $text-muted;
        border: round $panel;
    }
    #chips Chip.active { color: $text; border: round $accent; }
    #ball-label { height: 1; padding: 0 1; color: $text-muted; }
    /* The table is the primary surface: it always wins the space fight.
       min-height guards it against a tall detail card on small screens. */
    #loops { height: 1fr; min-height: 8; }
    #detail {
        height: auto;
        max-height: 10;
        padding: 0 1;
        border-top: solid $panel;
    }
    #statusline { height: auto; padding: 0 1; border-top: solid $panel; }
    """

    # Footer/help discoverability: show ONE readable label per key GROUP; the
    # sibling keys in each group are bound with show=False so the footer reads
    # "1-9 switch domain · e/g/v channel · ..." instead of 24 cryptic chips.
    BINDINGS = [
        Binding("1", "select_tab(1)", "switch domain (1-9)"),
        Binding("2", "select_tab(2)", "tab", show=False),
        Binding("3", "select_tab(3)", "tab", show=False),
        Binding("4", "select_tab(4)", "tab", show=False),
        Binding("5", "select_tab(5)", "tab", show=False),
        Binding("6", "select_tab(6)", "tab", show=False),
        Binding("7", "select_tab(7)", "tab", show=False),
        Binding("8", "select_tab(8)", "tab", show=False),
        Binding("9", "select_tab(9)", "tab", show=False),
        Binding("e", "toggle_channel('email')", "e/g/v toggle channel"),
        Binding("g", "toggle_channel('agent')", "agent channel", show=False),
        Binding("v", "toggle_channel('voice')", "voice channel", show=False),
        Binding("m", "ball('me')", "m/t/a whose ball"),
        Binding("t", "ball('them')", "waiting on them", show=False),
        Binding("a", "ball('all')", "both balls", show=False),
        Binding("left_square_bracket", "dial('idle', -1)", "[ ] idle dial"),
        Binding("right_square_bracket", "dial('idle', 1)", "idle stricter", show=False),
        Binding("left_curly_bracket", "dial('age', -1)", "{ } age dial"),
        Binding("right_curly_bracket", "dial('age', 1)", "age wider", show=False),
        Binding("o", "open_source", "open at source"),
        Binding("equals_sign", "cycle_detail_size", "resize card", show=False),
        Binding("r", "refresh", "refresh"),
        Binding("s", "cycle_sort", "sort"),
        Binding("question_mark", "toggle_help", "help"),
        Binding("escape", "close_overlays", "close help", show=False),
        Binding("q", "quit", "quit"),
    ]

    def _help_panel_open(self) -> bool:
        return bool(self.query("HelpPanel"))

    def action_toggle_help(self) -> None:
        """? opens the help panel; ? again (or Escape) closes it."""
        if self._help_panel_open():
            self.action_hide_help_panel()
        else:
            self.action_show_help_panel()

    def action_close_overlays(self) -> None:
        if self._help_panel_open():
            self.action_hide_help_panel()

    def __init__(
        self,
        *,
        config: WaitingOnConfig | None = None,
        profile: str | None = None,
        tuning: TuningConfig | None = None,
        now: datetime | None = None,
    ) -> None:
        super().__init__()
        self.config = config or WaitingOnConfig.load()
        # Profile resolution is identical to the CLI: explicit arg -> env ->
        # default_profile, resolved inside the Ledger. Never hardcoded.
        self.ledger = Ledger(self.config, profile=profile)
        self.tuning = tuning or TuningConfig.load()
        self._fixed_now = now
        self.active_domain: str | None = None  # None == the "All" tab
        self.active_channels: set[str] = set(CHANNELS)
        self.ball: str | None = None
        self.sort_mode = "priority"
        self.last_refresh: datetime | None = None
        self.refreshing = False
        self._rows: dict[str, dict[str, Any]] = {}
        self._current_line_id: str | None = None
        self._detail_size_idx = 1  # matches the CSS default max-height band

    # ------------------------------------------------------------------ layout
    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        tabs = [Tab("All", id=ALL_TAB)]
        for domain in self.ledger.allowed_domains:
            tabs.append(Tab(domain, id=f"tab-{domain}"))
        with Vertical():
            yield Tabs(*tabs, id="tabs-row")
            with Horizontal(id="chips"):
                for channel in CHANNELS:
                    yield Chip(channel)
            yield Static(id="ball-label")
            table: DataTable = DataTable(id="loops", cursor_type="row", zebra_stripes=True)
            yield table
            yield Static(id="detail")
            yield Static(id="statusline")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "waiting-on Studio"
        self.sub_title = " / ".join(self.ledger.allowed_domains) or "default"
        table = self.query_one("#loops", DataTable)
        table.add_column("", key="ball", width=2)
        table.add_column("domain/channel", key="where", width=18)
        table.add_column("title", key="title")
        table.add_column("with", key="counterpart", width=22)
        table.add_column("age", key="age", width=5)
        # Focus the TABLE, not the tabs: arrow keys should walk loops and Enter
        # should open the selected one immediately. (Tabs are still reachable
        # by 1-9 keys, click, or Tab-cycling focus.)
        table.focus()
        self._refresh_view()

    # --------------------------------------------------------------- now/clock
    def _now(self) -> datetime:
        return self._fixed_now or datetime.now(timezone.utc)

    # ------------------------------------------------------------- data + view
    def _all_loops(self) -> list[dict[str, Any]]:
        """Every open loop across allowed domains, reclassified at view time.

        Passing ``tuning`` makes agent lines honor the live dials with no
        transcript re-scan (staleness is a view-time decision)."""
        # waiting=True: open loops only (both balls) - the resolved/no-action
        # long tail (hundreds of rows) stays out of the daily view.
        return self.ledger.loops(tuning=self.tuning, now=self._now(), limit=1000, waiting=True)

    def _visible_rows(self, loops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = [
            row
            for row in loops
            if (self.active_domain is None or row.get("domain") == self.active_domain)
            and row.get("channel") in self.active_channels
            and (self.ball is None or row.get("ball") == self.ball)
        ]
        return self._sort_rows(rows)

    def _sort_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = self._now()
        if self.sort_mode == "age":  # oldest activity first
            rows.sort(key=lambda r: _age_seconds(r.get("last_event_at"), now), reverse=True)
        elif self.sort_mode == "domain":
            rows.sort(key=lambda r: (r.get("domain") or "", r.get("channel") or ""))
        elif self.sort_mode == "channel":
            rows.sort(key=lambda r: (r.get("channel") or "", r.get("domain") or ""))
        # "priority" keeps the ledger's priority-band-then-newest order as-is.
        return rows

    def _refresh_view(self) -> None:
        loops = self._all_loops()
        rows = self._visible_rows(loops)
        now = self._now()

        table = self.query_one("#loops", DataTable)
        table.clear()
        self._rows.clear()
        for row in rows:
            line_id = row.get("line_id") or ""
            self._rows[line_id] = row
            ball = row.get("ball")
            if ball == "me":
                glyph = Text("●", style=COLOR_ON_YOU)
            elif ball == "them":
                glyph = Text("○", style=COLOR_ON_THEM)
            else:
                glyph = Text("·", style=COLOR_DIM)
            where = f"{row.get('domain', '?')}/{row.get('channel', '?')}"
            title = row.get("title") or line_id or "(untitled)"
            # Counterpart is signal only for email (who you owe); elsewhere it
            # just echoes the channel, so blank it.
            counterpart = row.get("counterpart") if row.get("channel") == "email" else ""
            age = _fmt_age(row.get("last_event_at"), now)
            table.add_row(glyph, where, title, counterpart or "", age, key=line_id)

        self._update_ball_label(len(rows))
        self._update_statusline(loops)
        if rows:
            first = rows[0].get("line_id") or ""
            self._show_detail(first)
        else:
            self.query_one("#detail", Static).update(
                Text("No open loops match this view.", style=COLOR_DIM)
            )

    def _update_ball_label(self, count: int) -> None:
        chan = "+".join(c for c in CHANNELS if c in self.active_channels) or "none"
        scope = self.active_domain or "all domains"
        showing = BALL_LABELS[self.ball]
        sort = self.sort_mode
        self.query_one("#ball-label", Static).update(
            Text.from_markup(
                f"[b]{count}[/b] loops · ball: [b]{showing}[/b] · {scope} · {chan}"
                f" · sort: {sort}"
            )
        )

    # ---------------------------------------------------------- detail card
    def _show_detail(self, line_id: str) -> None:
        detail = self.query_one("#detail", Static)
        if not line_id:
            detail.update("")
            return
        try:
            _, store = self.ledger.find_line(line_id, domain=self.active_domain)
            shown = store.show_thread(line_id)
        except Exception:
            # Fall back to the row we already hold rather than crash the card.
            row = self._rows.get(line_id)
            shown = {"line": row or {}, "events": []}
        detail.update(self._render_card(shown))

    def _render_card(self, shown: dict[str, Any], *, full: bool = False) -> Text:
        line = shown.get("line") or shown.get("thread") or {}
        card = Text()
        card.append((line.get("title") or "(untitled)") + "\n", style="bold")

        label, color = STATE_LABELS.get(
            line.get("state", ""), (line.get("state", "?"), COLOR_DIM)
        )
        card.append(label, style=color)
        card.append(f"   {line.get('domain', '?')}/{line.get('channel', '?')}\n", style=COLOR_DIM)

        if line.get("counterpart") and line.get("channel") == "email":
            card.append("with ", style=COLOR_DIM)
            card.append(f"{line['counterpart']}\n")

        if line.get("last_event_at"):
            card.append("last activity ", style=COLOR_DIM)
            direction = line.get("last_event_direction") or ""
            card.append(f"{line['last_event_at']}")
            if direction:
                card.append(f" ({direction})", style=COLOR_DIM)
            card.append("\n")

        reasons = line.get("reason_codes") or []
        if reasons:
            card.append("why: ", style=COLOR_DIM)
            card.append(", ".join(str(r).replace("_", " ") for r in reasons) + "\n")

        evidence = line.get("evidence")
        if evidence:
            card.append("\n")
            card.append(f"“{evidence}”\n", style="italic")

        events = shown.get("events") or []
        if events:
            card.append("\nrecent activity\n", style=COLOR_DIM)
            shown_events = events if full else events[-5:]
            width = 160 if full else 80
            for event in shown_events:
                ts = (event.get("ts") or "")[:16].replace("T", " ")
                actor = (event.get("actor") or "")[:10]
                summary = (event.get("summary") or "")[:width]
                card.append(f"  {ts}  ", style=COLOR_DIM)
                card.append(f"{actor:<10} {summary}\n")

        card.append(f"\nid {line.get('line_id', '')}", style=COLOR_DIM)
        if full:
            card.append("\n\nEsc / q / Enter to close", style=COLOR_DIM)
        return card

    # ------------------------------------------------------------- statusline
    def _update_statusline(self, loops: list[dict[str, Any]]) -> None:
        now = self._now()
        sep = Text("  ·  ", style=COLOR_DIM)

        # Segment 1: counts by domain (orange on-you / blue on-them).
        counts = Text()
        for i, domain in enumerate(self.ledger.allowed_domains):
            on_me = sum(1 for r in loops if r.get("domain") == domain and r.get("ball") == "me")
            on_them = sum(1 for r in loops if r.get("domain") == domain and r.get("ball") == "them")
            if i:
                counts.append(" · ", style=COLOR_DIM)
            counts.append(f"{domain} ")
            counts.append(f"●{on_me}", style=COLOR_ON_YOU)
            if on_them:
                counts.append(f" ○{on_them}", style=COLOR_ON_THEM)

        # Segment 2: live dials.
        age_label = "off" if self.tuning.max_age_days == 0 else f"≤{_num(self.tuning.max_age_days)}d"
        dials = Text()
        dials.append("idle ", style=COLOR_DIM)
        dials.append(f"≥{_num(self.tuning.idle_hours)}h", style="bold")
        dials.append(" · age ", style=COLOR_DIM)
        dials.append(age_label, style="bold")

        # Segment 3: last refresh freshness.
        refreshed = Text()
        if self.refreshing:
            refreshed.append("refreshing…", style=COLOR_WARN)
        elif self.last_refresh is None:
            refreshed.append("not refreshed yet", style=COLOR_DIM)
        else:
            mins = (now - self.last_refresh).total_seconds() / 60.0
            color = COLOR_OK if mins < 5 else COLOR_WARN if mins < 15 else COLOR_BAD
            refreshed.append(f"refreshed {int(mins)}m ago", style=color)

        # Segment 4: staleness meter (oldest on-you age / max-age).
        meter = self._staleness_meter(loops, now)

        # Segment 5: active view-time filter rules (rules.jsonl, hot-read).
        from .rules_engine import RuleSet

        rule_count = len(RuleSet.load().rules)
        rules_seg = Text()
        rules_seg.append(
            f"rules {rule_count}",
            style=COLOR_DIM if rule_count == 0 else "bold",
        )

        status = Text()
        for i, seg in enumerate((counts, dials, refreshed, meter, rules_seg)):
            if i:
                status.append_text(sep)
            status.append_text(seg)
        self.query_one("#statusline", Static).update(status)

    def _staleness_meter(self, loops: list[dict[str, Any]], now: datetime) -> Text:
        max_seconds = self.tuning.max_age_days * 86400.0
        on_you_ages = [
            _age_seconds(r.get("last_event_at"), now)
            for r in loops
            if r.get("ball") == "me"
        ]
        meter = Text("stale ", style=COLOR_DIM)
        if not on_you_ages or max_seconds <= 0:
            meter.append("░░░░░░░░", style=COLOR_DIM)
            return meter
        pct = min(1.0, max(on_you_ages) / max_seconds)
        color = COLOR_OK if pct < 0.4 else COLOR_WARN if pct < 0.75 else COLOR_BAD
        cells = 8
        filled = round(pct * cells)
        meter.append("█" * filled, style=color)
        meter.append("░" * (cells - filled), style=COLOR_DIM)
        meter.append(f" {int(pct * 100)}%", style=color)
        return meter

    # --------------------------------------------------------------- actions
    def action_select_tab(self, index: int) -> None:
        # index 1 == All, 2 == first domain, ...
        domains = self.ledger.allowed_domains
        if index == 1:
            target = ALL_TAB
        elif 2 <= index <= len(domains) + 1:
            target = f"tab-{domains[index - 2]}"
        else:
            return
        self.query_one(Tabs).active = target

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        tab_id = event.tab.id or ALL_TAB
        self.active_domain = None if tab_id == ALL_TAB else tab_id.removeprefix("tab-")
        self._refresh_view()

    def toggle_channel(self, channel: str) -> None:
        if channel in self.active_channels:
            self.active_channels.discard(channel)
        else:
            self.active_channels.add(channel)
        chip = self.query_one(f"#chip-{channel}", Chip)
        chip.active = channel in self.active_channels
        chip._paint()
        self._refresh_view()

    def action_toggle_channel(self, channel: str) -> None:
        self.toggle_channel(channel)

    def action_ball(self, which: str) -> None:
        self.ball = None if which == "all" else which
        self._refresh_view()

    def action_dial(self, dial: str, direction: int) -> None:
        """Adjust a dial and persist it - the same tuning.toml the CLI shares."""
        idle = self.tuning.idle_hours
        age = self.tuning.max_age_days
        if dial == "idle":
            idle = max(0.0, round(idle + direction, 2))
        else:
            age = max(0.0, round(age + direction, 2))
        self.tuning = TuningConfig(idle_hours=idle, max_age_days=age)
        self.tuning.save()
        self._refresh_view()  # reflow the table instantly via view-time reclassify

    def action_cycle_sort(self) -> None:
        idx = SORT_MODES.index(self.sort_mode)
        self.sort_mode = SORT_MODES[(idx + 1) % len(SORT_MODES)]
        self._refresh_view()

    def action_refresh(self) -> None:
        if self.refreshing:
            return
        self.refreshing = True
        self._update_statusline(self._all_loops())
        self._run_refresh()

    @work(thread=True, exclusive=True)
    def _run_refresh(self) -> None:
        # Read/tune-only refresh: agent + voice observers, never email send.
        try:
            self.ledger.refresh_agents()
        except Exception:
            pass
        try:
            self.ledger.refresh_voice()
        except Exception:
            pass
        self.call_from_thread(self._after_refresh)

    def _after_refresh(self) -> None:
        self.refreshing = False
        self.last_refresh = datetime.now(timezone.utc)
        self._refresh_view()

    # -------------------------------------------------------- open at source
    def action_open_source(self) -> None:
        """Jump to where the selected loop actually lives.

        email  -> open the Gmail thread in the browser (right account).
        agent  -> copy a ready-to-paste resume command (cd repo + claude --resume)
                  so any terminal/cmux pane picks the session up where it left off.
        voice  -> the approve/skip gate is human-only in voice-triage.
        """
        import subprocess

        row = self._rows.get(self._current_line_id or "")
        if not row:
            return
        channel = row.get("channel")
        if channel == "email":
            account = row.get("account") or ""
            thread_id = row.get("gmail_thread_id") or ""
            if thread_id:
                url = f"https://mail.google.com/mail/?authuser={account}#all/{thread_id}"
                subprocess.run(["open", url], check=False)
                self.notify(f"Opened Gmail thread ({account})", timeout=4)
            else:
                self.notify("No Gmail thread id on this line", severity="warning", timeout=4)
        elif channel == "agent":
            session_id = (row.get("line_id") or "").rsplit(":", 1)[-1]
            repo = row.get("repo") or "~"
            source = row.get("source") or "claude"
            if source == "codex":
                cmd = f"cd {repo} && codex resume {session_id}"
            elif source.startswith("claude-"):
                # Alternate Claude config profile (``~/.claude-<label>``): resume
                # under its own CLAUDE_CONFIG_DIR so the session is found.
                cmd = f"cd {repo} && env CLAUDE_CONFIG_DIR=~/.{source} claude --resume {session_id}"
            else:
                cmd = f"cd {repo} && claude --resume {session_id}"
            subprocess.run(["pbcopy"], input=cmd.encode(), check=False)
            self.notify("Resume command copied - paste into any terminal/cmux pane", timeout=6)
        elif channel == "voice":
            self.notify("Voice approvals are human-only - run voice-triage", timeout=5)

    def action_cycle_detail_size(self) -> None:
        """= cycles the preview card height: short -> half -> tall."""
        sizes = [6, 12, 20]
        current = getattr(self, "_detail_size_idx", 0)
        self._detail_size_idx = (current + 1) % len(sizes)
        self.query_one("#detail", Static).styles.max_height = sizes[self._detail_size_idx]
        self.notify(f"preview card: {['short', 'half', 'tall'][self._detail_size_idx]}", timeout=2)

    # ------------------------------------------------------------ selection
    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        # Moving the cursor previews the loop in the small card below.
        if event.row_key is not None and event.row_key.value:
            self._current_line_id = event.row_key.value
            self._show_detail(event.row_key.value)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        # Enter (or click) opens the loop FULL-SCREEN - the small card below is
        # just the preview.
        if event.row_key is not None and event.row_key.value:
            self._open_detail_screen(event.row_key.value)

    def _open_detail_screen(self, line_id: str) -> None:
        try:
            _, store = self.ledger.find_line(line_id, domain=self.active_domain)
            shown = store.show_thread(line_id)
        except Exception:
            shown = {"line": self._rows.get(line_id) or {}, "events": []}
        self.push_screen(DetailScreen(self._render_card(shown, full=True)))


class DetailScreen(Screen):
    """Full-screen, scrollable view of one loop. Enter on a row opens it;
    Esc / q / Enter closes it back to the table."""

    BINDINGS = [
        Binding("escape", "app.pop_screen", "back"),
        Binding("q", "app.pop_screen", "back", show=False),
        Binding("enter", "app.pop_screen", "back", show=False),
    ]

    DEFAULT_CSS = """
    DetailScreen { align: center middle; }
    DetailScreen > VerticalScroll {
        width: 90%;
        height: 90%;
        padding: 1 3;
        border: round $accent;
        background: $surface;
    }
    """

    def __init__(self, card: Text) -> None:
        super().__init__()
        self._card = card

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(self._card)
        yield Footer()


def main() -> int:  # pragma: no cover - interactive entry point
    StudioApp().run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
