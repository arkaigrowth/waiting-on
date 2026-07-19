# waiting-on Studio - v1 spec (textual app)

> The rich TUI: one smart citizen of the cmux world.
> Python `textual`. Same repo, same ledger underneath. The fzf TUI stays as the
> lightweight fallback.

## Product shape

One terminal window, four regions:

```
┌──────────────────────────────────────────────────────────┐
│ [All] [personal] [work] [clients]          tabs = domains │
│ (email) (agent) (voice)                 chips = channels │
├──────────────────────────────────────────────────────────┤
│ LOOPS TABLE (DataTable)                                  │
│  ●/○ · domain/channel · title · counterpart · age       │
├──────────────────────────────────────────────────────────┤
│ DETAIL CARD (selected row: state, why, evidence, events) │
├──────────────────────────────────────────────────────────┤
│ statusline (4 segments, see below)                       │
└──────────────────────────────────────────────────────────┘
```

- **Tabs per domain** (`All | personal | work | clients` - from the profile's
  allowed domains, never hardcoded). Keys `1..9` + click.
- **Channel chips** inside the active tab: `(email) (agent) (voice)` toggles.
  "Just work email" = work tab + email chip. Two gestures, zero syntax.
- **Ball filter**: `m` = on-you only, `t` = on-them, `a` = all. Header labels it.
- **Detail card**: plain-language (reuse the `show --brief` card content - state
  in words, why, evidence quote, recent events). Never raw JSON.
- **`?`**: full-screen keybinding help (textual's built-in bindings surface).
  Footer always advertises the top keys (pi-harness discoverability pattern).

## Statusline (chosen segments - start with all, prune later)

Port the *grammar* of his pi `hybrid-statusline.ts` (segments joined by dim `|`,
semantic colors, truncate-to-width):

1. **Counts by domain**: `personal ●9 ○0 · work ●1 · clients ●1 ○2` (orange/blue).
2. **Dials**: `idle ≥2h · age ≤14d` (bold values; live).
3. **Last refresh**: `refreshed 3m ago` - ages green→yellow→red (>15m stale).
4. **Staleness meter**: an ember-gradient bar of the oldest on-you loop's age
   relative to max-age (his pi context-bar pattern: green <40% · yellow <75% ·
   red above).
Plus the key-hints line (`? help · m/t/a ball · 1-9 tabs · [ ]{ } dials · r refresh`).

## Behaviors

- Data: call the existing library directly (`Ledger`, `TuningConfig`) - no
  subprocess for reads. Refresh (`r`) runs refresh-agents + refresh-voice in a
  worker thread (email refresh stays manual/CLI for now).
- Dials `[ ] { }` adjust + persist tuning.toml (hot-shared with all panes).
- Sort: priority band then newest; `s` cycles sort (age | domain | channel).
- Tenant walls: profile resolution identical to CLI (`WAITING_ON_PROFILE`).
  The app NEVER opens a domain outside the allow-list.
- Read/tune-only: no send, no approve, no reset. Draft = show the draft text.

## v1.5 (mine, in parallel): rule engine

`~/.config/waiting-on/rules.jsonl` - append-only, last-write-wins by rule id,
schema = `waiting_on_filter_rule` from contracts/voice_hint_grammar.schema.json
(hide/show/pin + match on domain/channel/sender_regex/title_regex/older_than_days/
state/ball). Applied at view time in `Ledger.loops` after reclassification.
Studio v1 consumes it read-only (a `rules: N active` statusline chip); rule
*authoring* lands with the NL box in v2.

## v2 (later)

- NL chat box (bottom input): small model, constrained grammar → validated
  slice/tune/rule calls only. Never acts.
- Sparklines (loop counts over time), triage scoring (age × ball × domain
  weight), jump-to-source for agent loops (cmux deep-link).

## Non-goals for v1

No email sending, no voice approve/skip, no web frontend, no NL yet.
