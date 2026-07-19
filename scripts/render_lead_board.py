#!/usr/bin/env python3
"""Render a static, self-contained HTML lead board from `lead list --json` rows.

Deterministic core: the HTML is a pure function of the input rows (age and
overdue math happen client-side at view time). No server, no daemon, no
external assets. The output file is a regenerable TWIN of the lead store -
never hand-edit it; rerun this script instead.

Usage:
  python3 scripts/render_lead_board.py --domain personal --out reports/lead-board.html
  bin/waiting-on --json lead list --status all --domain personal --limit 10000 \
      | python3 scripts/render_lead_board.py --input - --out reports/lead-board.html

The board contains real lead data. Keep the output out of git (reports/ is
gitignored) and off any remote.
"""
from __future__ import annotations

import argparse
import html
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# Make the package importable when run straight from a checkout (the bin/
# launchers export PYTHONPATH; a direct `python3 scripts/...` invocation does not).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class ExportError(RuntimeError):
    """Raised when a safe packet cannot be produced."""


def resolve_domain(*, profile: str, domain: str | None) -> str:
    """Resolve the export domain: an explicit --domain always wins; otherwise
    default to the profile's sole allowed domain. A profile allowing more
    than one domain has no safe default, so the caller must say which one."""
    if domain:
        return domain
    from waiting_on.config import WaitingOnConfig

    allowed = WaitingOnConfig.load().resolve_allowed_domains(profile)
    if len(allowed) == 1:
        return allowed[0]
    raise ExportError(
        "--domain is required: profile "
        f"{profile!r} allows more than one domain ({', '.join(allowed) or 'none'})"
    )


ROOT = Path(__file__).resolve().parents[1]
WAITING_ON_BIN = ROOT / "bin" / "waiting-on"
DEFAULT_OUT = ROOT / "reports" / "lead-board.html"
DEFAULT_PROFILE = "bare"
DEFAULT_LIMIT = 10000

# Only what the page actually renders/searches. `contact` and `channel` are
# deliberately absent: never embed fields the UI does not use.
ROW_FIELDS = (
    "line_id", "name", "org", "thread_ref",
    "status", "ball", "due", "notes", "created_at", "domain",
)


def resolve_render_domains(*, profile: str, requested: list[str] | None) -> list[str]:
    """Resolve which domains to render.

    ``--domain all`` (alone or among others) expands to every domain the profile
    is allowed to open, via the same resolver the ledger's tenant walls use, so
    the board can never reach outside the profile. No ``--domain`` defaults to the
    profile's sole allowed domain (error if the profile allows more than one).
    Explicit domains are passed through unchanged (and re-checked per-query by the
    CLI's tenant wall)."""
    if requested and "all" in requested:
        from waiting_on.config import WaitingOnConfig

        allowed = list(WaitingOnConfig.load().resolve_allowed_domains(profile))
        if not allowed:
            raise ExportError(f"profile {profile!r} allows no domains")
        return allowed
    if requested:
        return requested
    return [resolve_domain(profile=profile, domain=None)]


def query_rows(*, profile: str, domain: str, limit: int) -> tuple[list[dict], int]:
    """Fetch rows through the frozen machine contract (the same
    machine-readable lead-list shape any downstream exporter consumes).

    Returns ``(rows, skipped_count)``. Exit 3 is the contract's partial-listing
    signal: the valid rows are still on stdout as a JSON array, and one value-free
    warning per skipped row is on stderr. We surface those rows AND the skip count
    (never rendering fewer rows silently). Any OTHER nonzero exit stays fatal."""
    cmd = [
        str(WAITING_ON_BIN), "--json", "--profile", profile,
        "lead", "list", "--status", "all", "--domain", domain,
        "--limit", str(limit),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode not in (0, 3):
        # stderr is deliberately not echoed (it could carry lead values on a
        # crash); the command itself is value-free and reproduces the error.
        raise RuntimeError(
            f"waiting-on lead list exited {proc.returncode} for domain "
            f"'{domain}'; rerun manually to see the error: {' '.join(cmd)}"
        )
    rows = json.loads(proc.stdout)
    if not isinstance(rows, list):
        raise RuntimeError("lead list --json did not return a list")
    skipped = 0
    if proc.returncode == 3:
        # Count the value-free skip warnings without echoing their text.
        skipped = sum(
            1 for line in proc.stderr.splitlines() if "skipping malformed lead" in line
        )
    return rows, skipped


def sanitize_rows(rows: list[dict]) -> list[dict]:
    """Project to the known field set so unexpected future fields never leak
    into the page, and coerce everything to strings."""
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        out.append(
            {
                field: "" if row.get(field) is None else str(row[field])
                for field in ROW_FIELDS
            }
        )
    return out


def build_board_html(
    rows: list[dict], *, generated_at: str, regen_cmd: str, skipped: int = 0
) -> str:
    payload = json.dumps(sanitize_rows(rows), ensure_ascii=False, sort_keys=True)
    # A literal "</script>" inside the JSON island would end the script block.
    payload = payload.replace("</", "<\\/")
    banner = ""
    if skipped:
        # skipped is an int (a count), never lead-derived text, so it is safe to
        # interpolate. The board must never silently render fewer rows than the
        # store holds, so a partial read is called out loudly with an icon+label.
        noun = "row" if skipped == 1 else "rows"
        banner = (
            f'<div class="partial" role="alert">'
            f'<span class="pi" aria-hidden="true">⚠</span> '
            f'<strong>Partial data:</strong> {skipped} malformed {noun} skipped and '
            f'omitted from this board. It does not reflect the full queue.'
            f'</div>'
        )
    # Lead data goes in LAST so note text containing a placeholder token can
    # never be rewritten by a later replace.
    return (
        HTML_TEMPLATE
        .replace("__GENERATED_AT__", html.escape(generated_at))
        .replace("__REGEN_CMD__", html.escape(regen_cmd))
        .replace("__PARTIAL_BANNER__", banner)
        .replace("__LEAD_DATA__", payload)
    )


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>waiting-on lead board</title>
<style>
  :root {
    color-scheme: light;
    --surface-1: #fcfcfb;
    --page: #f9f9f7;
    --text-primary: #0b0b0b;
    --text-secondary: #52514e;
    --text-muted: #898781;
    --hairline: #e1e0d9;
    --border: rgba(11, 11, 11, 0.10);
    --status-critical: #d03b3b;
    --status-warning: #fab219;
    --status-good: #0ca30c;
    /* Semantic accents (dataviz reference palette). "us" = your move = action
       (blue); "them" = waiting, deliberately a neutral warm gray, NOT amber,
       so it never reads as a warning. Every use is paired with a glyph+label. */
    --accent-action: #2a78d6;
    --waiting-ink: #52514e;
    --critical-wash: rgba(208, 59, 59, 0.10);
    --chip-on: #0b0b0b;
    --chip-on-ink: #fcfcfb;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      color-scheme: dark;
      --surface-1: #1a1a19;
      --page: #0d0d0d;
      --text-primary: #ffffff;
      --text-secondary: #c3c2b7;
      --text-muted: #898781;
      --hairline: #2c2c2a;
      --border: rgba(255, 255, 255, 0.10);
      --status-critical: #d03b3b;
      --status-warning: #fab219;
      --status-good: #0ca30c;
      --accent-action: #3987e5;
      --waiting-ink: #c3c2b7;
      --critical-wash: rgba(208, 59, 59, 0.16);
      --chip-on: #ffffff;
      --chip-on-ink: #0d0d0d;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px;
    background: var(--page); color: var(--text-primary);
    font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  h1 { font-size: 18px; margin: 0 0 4px; }
  .sub { color: var(--text-muted); font-size: 12px; margin: 0 0 16px; }
  .tiles { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
  .tile {
    background: var(--surface-1); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 16px; min-width: 96px;
  }
  .tile .v { font-size: 22px; font-weight: 600; }
  .tile .k { font-size: 11px; color: var(--text-secondary); text-transform: uppercase; letter-spacing: 0.04em; }
  .tile.overdue .v { color: var(--status-critical); }
  .tile.us .v { color: var(--accent-action); }
  .tile.them .v { color: var(--waiting-ink); }
  .filters { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
  .filters input[type="search"] {
    flex: 1 1 220px; max-width: 340px; padding: 6px 10px;
    border: 1px solid var(--hairline); border-radius: 6px;
    background: var(--surface-1); color: var(--text-primary); font: inherit;
  }
  .chipgroup { display: flex; gap: 4px; align-items: center; }
  .chipgroup .glabel { font-size: 11px; color: var(--text-muted); margin-right: 2px; }
  button.chip {
    border: 1px solid var(--hairline); border-radius: 999px;
    background: var(--surface-1); color: var(--text-secondary);
    padding: 4px 12px; font: inherit; font-size: 12px; cursor: pointer;
  }
  button.chip[aria-pressed="true"] {
    background: var(--chip-on); color: var(--chip-on-ink); border-color: var(--chip-on);
  }
  /* Semantic filter chips carry the same meaning as rows and tiles: us = action
     blue, them = neutral warm gray, done = muted green - color + glyph + label,
     never color alone. The hue survives selection via a colored 2px border, an
     inset ring, and the colored text; the label stays its own hue on the surface
     (>=3:1 in both schemes for all three) so contrast holds without per-hue ink
     math. These rules out-specify the generic pressed rule above. */
  button.chip.sem { color: var(--sem); border-color: var(--sem); }
  button.chip.sem-us { --sem: var(--accent-action); }
  button.chip.sem-them { --sem: var(--waiting-ink); }
  button.chip.sem-done { --sem: var(--status-good); }
  button.chip.sem[aria-pressed="true"] {
    background: var(--surface-1); color: var(--sem);
    border: 2px solid var(--sem); box-shadow: inset 0 0 0 1px var(--sem);
    font-weight: 700;
  }
  table { width: 100%; border-collapse: collapse; background: var(--surface-1);
    border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--hairline);
    vertical-align: top; }
  th { font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em;
    color: var(--text-secondary); cursor: pointer; user-select: none; white-space: nowrap; }
  th .arrow { color: var(--text-muted); }
  tr:last-child td { border-bottom: none; }
  td.due, td.age { font-variant-numeric: tabular-nums; white-space: nowrap; }
  td.name { font-weight: 600; }
  td.context { color: var(--text-secondary); }
  td.context .fallback { color: var(--text-muted); font-style: italic; }
  td.notes { color: var(--text-secondary); max-width: 520px; }
  .ball { white-space: nowrap; font-weight: 600; }
  /* Ball carries color + glyph + label, never color alone: us = action (blue),
     them = waiting (neutral warm gray). */
  .ball.us { color: var(--accent-action); }
  .ball.them { color: var(--waiting-ink); }
  .badge { display: inline-block; border-radius: 4px; padding: 0 6px; font-size: 11px;
    font-weight: 600; white-space: nowrap; }
  /* Overdue red reads as text (>=3:1 both modes). "Soon" amber is sub-3:1 as text
     on light, so amber is the border only and the text stays ink. */
  .badge.overdue { color: var(--status-critical); border: 1px solid var(--status-critical); }
  .badge.soon { color: var(--text-primary); border: 1px solid var(--status-warning); }
  .badge.done { color: var(--status-good); border: 1px solid var(--status-good); }
  .partial {
    display: flex; align-items: baseline; gap: 8px;
    background: var(--critical-wash); border: 1px solid var(--status-critical);
    border-radius: 8px; padding: 10px 14px; margin: 0 0 16px;
    color: var(--text-primary); font-size: 13px;
  }
  .partial .pi { color: var(--status-critical); font-weight: 700; }
  .empty { padding: 24px; color: var(--text-muted); text-align: center; }
  footer { margin-top: 16px; color: var(--text-muted); font-size: 11px; }
  footer code { font-family: ui-monospace, Menlo, monospace; }
</style>
</head>
<body>
<h1>waiting-on lead board</h1>
<p class="sub">Snapshot generated __GENERATED_AT__ · view-time age/overdue math · source of truth is the lead store, not this file</p>

__PARTIAL_BANNER__

<div class="tiles" id="tiles"></div>

<div class="filters">
  <input id="q" type="search" placeholder="Search name, org, notes, thread ref…" autocomplete="off">
  <span class="chipgroup" id="ball-chips"><span class="glabel">BALL</span></span>
  <span class="chipgroup" id="status-chips"><span class="glabel">STATUS</span></span>
  <span class="chipgroup" id="domain-chips" hidden><span class="glabel">DOMAIN</span></span>
</div>

<table>
  <thead><tr id="head"></tr></thead>
  <tbody id="rows"></tbody>
</table>
<div class="empty" id="empty" hidden>No leads match the current filters.</div>

<footer>Regenerable TWIN - do not hand-edit. Regenerate: <code>__REGEN_CMD__</code></footer>

<script type="application/json" id="lead-data">__LEAD_DATA__</script>
<script>
"use strict";
const DATA = JSON.parse(document.getElementById("lead-data").textContent);
DATA.forEach((row, i) => { row._i = i; });
const TODAY = new Date(); TODAY.setHours(0, 0, 0, 0);

const state = { q: "", ball: "all", status: "active", domain: "all", sort: "default", dir: 1 };

const COLS = [
  { key: "ball",   label: "Ball" },
  { key: "name",   label: "Name" },
  { key: "context",label: "Context" },
  { key: "due",    label: "Due" },
  { key: "age",    label: "Age" },
  { key: "status", label: "Status" },
  { key: "notes",  label: "Note" },
];

// Context is org when present, else the domain, so a lead never renders a blank
// context cell.
function contextValue(row) { return row.org || row.domain || ""; }

function ageDays(row) {
  const t = Date.parse(row.created_at);
  return isNaN(t) ? null : Math.floor((TODAY - new Date(t).setHours(0,0,0,0)) / 86400000);
}
function dueState(row) {
  if (!row.due || row.status === "done") return "";
  const d = new Date(row.due + "T00:00:00");
  if (isNaN(d)) return "";
  if (d < TODAY) return "overdue";
  // Today or tomorrow -> "soon" (amber). Anything further out is neutral.
  if ((d - TODAY) / 86400000 <= 1) return "soon";
  return "";
}
function matches(row) {
  if (state.ball !== "all" && row.ball !== state.ball) return false;
  if (state.status === "active" ? row.status === "done" :
      (state.status !== "all" && row.status !== state.status)) return false;
  if (state.domain !== "all" && row.domain !== state.domain) return false;
  if (state.q) {
    const hay = (row.name + " " + row.org + " " + row.notes + " " +
                 row.thread_ref + " " + row.line_id).toLowerCase();
    if (!hay.includes(state.q)) return false;
  }
  return true;
}
function defaultOrder(a, b) {
  // The rows arrive pre-sorted by the ledger (us-first, due, name); preserve
  // that order instead of re-deriving it, so the board can never drift from
  // the CLI's sort.
  return a._i - b._i;
}
function sorted(rows) {
  if (state.sort === "default") return rows.slice().sort(defaultOrder);
  return rows.slice().sort((a, b) => {
    let x, y;
    if (state.sort === "age") { x = ageDays(a) ?? -1; y = ageDays(b) ?? -1; }
    else if (state.sort === "context") { x = contextValue(a).toLowerCase(); y = contextValue(b).toLowerCase(); }
    else { x = (a[state.sort] || "").toLowerCase(); y = (b[state.sort] || "").toLowerCase(); }
    if (x === y) return defaultOrder(a, b);
    return (x < y ? -1 : 1) * state.dir;
  });
}

// Filter chips that mirror a row/tile semantic get the matching hue class, so
// the toolbar reads as the same system as the table below it.
function chipSemClass(group, value) {
  if (group === "ball" && value === "us") return " sem sem-us";
  if (group === "ball" && value === "them") return " sem sem-them";
  if (group === "status" && value === "done") return " sem sem-done";
  return "";
}

function chip(group, value, label) {
  const b = document.createElement("button");
  b.className = "chip" + chipSemClass(group, value);
  b.textContent = label; b.dataset.value = value;
  b.setAttribute("aria-pressed", String(state[group] === value));
  b.addEventListener("click", () => {
    state[group] = value;
    document.querySelectorAll(`#${group}-chips .chip`).forEach(
      (el) => el.setAttribute("aria-pressed", String(el.dataset.value === value)));
    render();
  });
  return b;
}

function buildControls() {
  const ballBox = document.getElementById("ball-chips");
  [["all", "All"], ["us", "\\u25CF Us"], ["them", "\\u25CB Them"]]
    .forEach(([v, l]) => ballBox.appendChild(chip("ball", v, l)));
  const statusBox = document.getElementById("status-chips");
  [["active", "Active"], ["open", "Open"], ["waiting", "Waiting"], ["done", "\\u2713 Done"], ["all", "All"]]
    .forEach(([v, l]) => statusBox.appendChild(chip("status", v, l)));
  const domains = [...new Set(DATA.map((r) => r.domain).filter(Boolean))].sort();
  if (domains.length > 1) {
    const box = document.getElementById("domain-chips");
    box.hidden = false;
    [["all", "All"], ...domains.map((d) => [d, d])]
      .forEach(([v, l]) => box.appendChild(chip("domain", v, l)));
  }
  document.getElementById("q").addEventListener("input", (e) => {
    state.q = e.target.value.trim().toLowerCase(); render();
  });
  const head = document.getElementById("head");
  COLS.forEach((col) => {
    const th = document.createElement("th");
    th.textContent = col.label;
    const arrow = document.createElement("span");
    arrow.className = "arrow"; arrow.id = "arrow-" + col.key;
    th.appendChild(arrow);
    const sortKey = col.key === "name" ? "name" : col.key;
    th.addEventListener("click", () => {
      if (state.sort === sortKey) {
        if (state.dir === 1) state.dir = -1;
        else { state.sort = "default"; state.dir = 1; }
      } else { state.sort = sortKey; state.dir = 1; }
      render();
    });
    head.appendChild(th);
  });
}

function render() {
  const rows = sorted(DATA.filter(matches));
  const active = DATA.filter((r) => r.status !== "done");
  const tiles = [
    ["Active", active.length, ""],
    ["\\u25CF Us", active.filter((r) => r.ball === "us").length, "us"],
    ["\\u25CB Them", active.filter((r) => r.ball === "them").length, "them"],
    ["Overdue", active.filter((r) => dueState(r) === "overdue").length, "overdue"],
    ["Showing", rows.length, ""],
  ];
  const tileBox = document.getElementById("tiles");
  tileBox.textContent = "";
  tiles.forEach(([k, v, cls]) => {
    const d = document.createElement("div");
    d.className = "tile" + (cls ? " " + cls : "");
    const vv = document.createElement("div"); vv.className = "v"; vv.textContent = v;
    const kk = document.createElement("div"); kk.className = "k"; kk.textContent = k;
    d.append(vv, kk); tileBox.appendChild(d);
  });

  COLS.forEach((c) => {
    const el = document.getElementById("arrow-" + c.key);
    if (el) el.textContent = state.sort === c.key ? (state.dir === 1 ? " \\u2191" : " \\u2193") : "";
  });

  const body = document.getElementById("rows");
  body.textContent = "";
  rows.forEach((row) => {
    const tr = document.createElement("tr");

    const ball = document.createElement("td");
    const bs = document.createElement("span");
    bs.className = "ball " + (row.ball === "us" ? "us" : "them");
    bs.textContent = row.ball === "us" ? "\\u25CF US" : "\\u25CB THEM";
    ball.appendChild(bs);

    const name = document.createElement("td");
    name.className = "name";
    name.textContent = row.name;
    name.title = row.line_id + (row.thread_ref ? "\\n" + row.thread_ref : "");

    const context = document.createElement("td");
    context.className = "context";
    if (row.org) {
      context.textContent = row.org;
    } else if (row.domain) {
      // Fall back to the domain, marked as a fallback so it never reads as an org.
      const f = document.createElement("span");
      f.className = "fallback"; f.textContent = row.domain;
      context.appendChild(f);
    } else {
      context.textContent = "\\u2014";
    }

    const due = document.createElement("td");
    due.className = "due";
    const ds = dueState(row);
    if (ds) {
      const b = document.createElement("span");
      b.className = "badge " + ds;
      b.textContent = (ds === "overdue" ? "\\u26A0 " : "\\u25B8 ") + row.due;
      due.appendChild(b);
    } else { due.textContent = row.due; }

    const age = document.createElement("td");
    age.className = "age";
    const a = ageDays(row);
    age.textContent = a === null ? "?" : a + "d";

    const status = document.createElement("td");
    if (row.status === "done") {
      const b = document.createElement("span");
      b.className = "badge done"; b.textContent = "\\u2713 done";
      status.appendChild(b);
    } else { status.textContent = row.status; }

    const notes = document.createElement("td");
    notes.className = "notes";
    notes.textContent = row.notes;

    tr.append(ball, name, context, due, age, status, notes);
    body.appendChild(tr);
  });
  document.getElementById("empty").hidden = rows.length > 0;
}

buildControls();
render();
</script>
</body>
</html>
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--domain", action="append", default=None,
        help="Domain to include (repeatable, or 'all' for every profile-allowed "
        "domain). Queries the live store via bin/waiting-on. Defaults to the "
        "profile's sole allowed domain; required when the profile allows more "
        "than one.",
    )
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument(
        "--input", default=None,
        help="Read rows from a JSON file ('-' for stdin) instead of querying the store.",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.input and args.domain:
        print("render-lead-board: use --input or --domain, not both", file=sys.stderr)
        return 2
    skipped = 0
    if args.input:
        raw = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        rows = json.loads(raw)
        if not isinstance(rows, list):
            print("render-lead-board: --input must be a JSON list of lead rows", file=sys.stderr)
            return 2
        source = f"--input {args.input}"
    else:
        try:
            domains = resolve_render_domains(profile=args.profile, requested=args.domain)
        except ExportError as exc:
            print(f"render-lead-board: error: {exc}", file=sys.stderr)
            return 1
        rows = []
        for domain in domains:
            domain_rows, domain_skipped = query_rows(
                profile=args.profile, domain=domain, limit=args.limit
            )
            rows.extend(domain_rows)
            skipped += domain_skipped
        source = " ".join(f"--domain {d}" for d in domains)
    generated_at = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    regen_cmd = f"cd {ROOT} && python3 scripts/render_lead_board.py {source} --out {args.out}"
    html = build_board_html(rows, generated_at=generated_at, regen_cmd=regen_cmd, skipped=skipped)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html, encoding="utf-8")
    print(f"wrote {args.out} ({len(rows)} leads)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
