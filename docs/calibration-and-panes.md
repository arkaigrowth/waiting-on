# Hand-calibrating the loops, and running cmux panes

Two things: how to drive the TUI to find the rules you actually want (the spine's
"calibrate by hand before automating"), and how to run adaptable per-domain cmux panes.

## Part 1 - Hand-calibrating (do this before we build the NL rule loop)

Open the live-tuning TUI:

```bash
WAITING_ON_PROFILE=bare bin/waiting-on-tui me      # loops on you, personal/work/clients
WAITING_ON_PROFILE=acme bin/waiting-on-tui       # acme, walled
```

Keys (the header always shows current state, like CC's reasoning selector):

| key | effect |
|---|---|
| `]` / `[` | idle-hours up / down - how long blocked before a loop counts |
| `}` / `{` | max-age-days up / down - how old before it's abandoned, not forgotten |
| `⏎` | open the selected loop (`show`) |
| `^R` | re-scan agent threads (`refresh-agents`) |
| `^E` | draft an email reply (email lines only; never sends) |
| type | fuzzy-filter the list (fzf) |

The list reflows **instantly** as you turn the dials - nothing re-scans, because
staleness is computed at view time. Thresholds persist to
`~/.config/waiting-on/tuning.toml`, so the pane/watch/CLI all follow.

**What to notice while driving (this becomes the rule backlog):**
- Loops you keep wishing would disappear → candidate `hide` rules (by sender,
  title pattern, domain, or age). E.g. "hide clients calendar-notification@ emails,"
  "hide agent loops in LLM-SCRATCHPAD."
- A domain that's noisier than useful at a given threshold → note the idle/age you
  settled on for it (per-channel thresholds are a Phase-C add).
- Anything you always want at the top → candidate `pin`.

Jot these down (or just tell me in NL later). Each becomes a
`waiting_on_filter_rule` (see `contracts/voice_hint_grammar.schema.json`), and the
NL loop in Phase C turns "hide clients calendar noise older than 3 days" into exactly
that rule - you'll never hand-write JSON.

## Part 2 - cmux panes (low-friction, adaptable, non-brittle)

Design principle: **small composable commands + your own aliases**, not a rigid
config. Nothing is pinned into `cmux.json` (its pane schema is unverifiable); every
pane is a `cmux new-workspace`/`new-split` you can spawn, move, or close freely.

Building blocks (committed):

```bash
bin/waiting-on-tui [me|them]        # interactive live-tuning TUI (one pane)
bin/waiting-on-watch <secs> [pane-args]   # non-interactive render loop (a glance pane)
bin/waiting-on-cmux-pane [me|them]  # spawn a standing 🎛 TUI workspace
bin/waiting-on-cmux-board [domains] # spawn a per-domain multi-pane board (see below)
```

Per-domain glance panes use the render loop with a domain filter:

```bash
WAITING_ON_PROFILE=bare bin/waiting-on-watch 180 --domain clients --width 60
WAITING_ON_PROFILE=bare bin/waiting-on-watch 180 --domain work  --width 60
```

### The board layout (tested)

`bin/waiting-on-cmux-board` spawns a `📊 waiting-on board` workspace with one
glance column per domain (default personal/work/clients). Design decisions from
building it:

- **Glance columns to watch; the `🎛` tuning pane to tune - keep them separate.**
  fzf wants full width + keyboard focus, so don't box the TUI into a board column.
  They stay in sync anyway: retuning in the `🎛` pane writes `tuning.toml`, which
  every glance column re-reads on its next refresh. Coupled through state, not layout.
- **acme is walled** - it's not in the bare board. For a acme glance, spawn its
  own workspace: `WAITING_ON_PROFILE=acme bin/waiting-on-cmux-board acme`.
- **Sizing:** N columns × `--width` (tune `TW_BOARD_WIDTH` / `TW_BOARD_INTERVAL`).
  3×60 wants a ~180-col window. The header of the script carries the raw cmux
  primitives (`new-workspace` / `new-split right` / `respawn-pane`) so you can riff
  on custom layouts; tear a board down with the `close-workspace` line it prints.

Gotcha the script already handles: `respawn-pane` runs in a stripped environment
without your login PATH, so it would otherwise find system Python 3.9. The board
resolves your real interpreter once and injects `WAITING_ON_PYTHON` into every pane.

### Suggested fish aliases (save these once, spawn arrangements in a keystroke)

Add to `~/.config/fish/config.fish` (or `abbr` for expandable abbreviations):

```fish
# one interactive tuning pane
alias tw-tui        'env WAITING_ON_PROFILE=bare  ~/waiting-on/bin/waiting-on-tui me'
alias tw-acme-tui 'env WAITING_ON_PROFILE=acme ~/waiting-on/bin/waiting-on-tui'
# glance panes per domain
alias tw-personal 'env WAITING_ON_PROFILE=bare ~/waiting-on/bin/waiting-on-watch 180 --domain personal --width 60'
alias tw-work    'env WAITING_ON_PROFILE=bare ~/waiting-on/bin/waiting-on-watch 180 --domain work --width 60'
alias tw-clients    'env WAITING_ON_PROFILE=bare ~/waiting-on/bin/waiting-on-watch 180 --domain clients --width 60'
# spawn the standing cmux panes
alias tw-pane   '~/waiting-on/bin/waiting-on-cmux-pane'
alias tw-board  '~/waiting-on/bin/waiting-on-cmux-board'
```

Then a domain board is `tw-board`; a single tuning pane is `tw-pane`; a acme pane
is walled by its profile. To adjust an arrangement, just close/spawn panes - no
config surgery. (The exact `cmux new-workspace`/`new-split` invocations that
`waiting-on-cmux-board` runs are documented at the top of that script so you can
copy/riff on them for custom layouts.)
