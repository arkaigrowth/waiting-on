# waiting-on CLI Contract

This document records user-visible command behavior that scripts and agents may
depend on.

## Manual lead commands

Manual leads are stored as `lead` channel lines in the selected domain's
SQLite database. All commands enforce the current profile's domain allow-list.
The contact channel is lead metadata and is one of `email`, `text`, `phone`, or
`form`. The ledger channel remains `lead`.

| Command | Contract |
| --- | --- |
| `waiting-on lead add` | Add one lead. Requires `--name`, `--channel`, and `--ball us\|them`. Accepts `--org`, `--contact`, `--thread-ref`, `--status`, `--due YYYY-MM-DD`, `--notes`, and `--domain`. `--domain` defaults to the active profile's sole allowed domain; if the profile allows more than one, `--domain` is required and an unresolved default fails with an error listing the allowed domains. |
| `waiting-on lead list` | List active leads by default. Active means status `open` or `waiting`. Sort our ball first, then earliest due date, then name. Accepts `--status open\|waiting\|done\|all`, `--domain`, and `--limit`. Optional filters (additive, applied before `--limit`): `--ball us\|them`, `--org SUBSTR` (case-insensitive substring), `--match TEXT` (case-insensitive substring across name, org, notes, thread-ref, id). Optional `--table` renders a compact aligned-column view for humans (counts header, then BALL/NAME/ORG/DUE/AGE/NOTE, ANSI color only on a TTY); the default verbose format and the `--json` shape are UNCHANGED and remain the machine contract - `--json` ignores `--table`. |
| `waiting-on lead done LEAD_ID` | Set status to `done`, preserving all other lead fields. Optional `--note` replaces the current note. |
| `waiting-on lead bump LEAD_ID` | Requires `--ball us\|them` and `--note`. Sets status to `open` for our ball or `waiting` for their ball. `--note` REPLACES the lead's visible `notes` field; it does not append. The prior note is not lost - each bump/done event records the note at that time in the activity log (`lead show`), so history survives there even though the payload only ever shows the latest note. |
| `waiting-on lead edit LEAD_ID` | Edit a lead's details in place, recording one event per edit. Accepts any of `--due YYYY-MM-DD` (validated; `''` clears it), `--org`, `--contact`, `--notes`, and `--domain`. At least one field is required, and an edit that would change nothing is refused as a no-op. Fields not supplied are left untouched. Use this instead of done+re-add when a due date slips, so event history survives. |
| `waiting-on lead show LEAD_ID` | Show the lead fields and local activity events. |
| `waiting-on lead seed FILE` | Import a JSON list, or an object containing a `leads` list. Explicit fixture ids make repeated seed runs idempotent: re-seeding identical content preserves the original `created_at` and appends no duplicate activity events; changed content records one new event. Two rows sharing an explicit id in one batch are rejected loudly rather than silently merged. `--domain` follows the same default rule as `lead add`. |

Concurrency: `lead bump`, `lead done`, and `lead edit` are transactional. Each
takes an immediate write lock and compares-and-swaps against the row's internal
version, so two concurrent writers cannot silently interleave - the loser is
refused (nonzero exit, message telling it to re-read and retry) rather than
reopening a completed lead or dropping a note. This is a robustness guarantee,
not a change to the output shape.

Global `--json` and `--profile` flags retain their existing behavior. Lead ids
are namespaced with `lead:`. Generated ids use a readable name slug and a short
random suffix. Fixture authors may provide an explicit `id` or `line_id` that
starts with `lead:`.

## Machine-readable lead-list contract v1

A downstream exporter depends on this exact argument order:

```bash
bin/waiting-on --json --profile bare lead list \
  --status open \
  --domain personal \
  --limit 10000
```

`--json` and `--profile` are global flags and must appear before `lead list`.
Putting `--json` after `lead list` is a parsing error. The profile and domain
values may be replaced explicitly for another authorized domain, but the flag
placement and remaining command shape do not change.

On success, stdout is one JSON array. Each row has these required fields:

| Field | JSON type and value contract |
| --- | --- |
| `line_id` | Non-empty string beginning with `lead:`. |
| `name` | Non-empty string. |
| `org` | String, which may be empty. |
| `channel` | One of `email`, `text`, `phone`, or `form`. |
| `contact` | String, which may be empty. |
| `thread_ref` | String, which may be empty. |
| `status` | `open` or `waiting` for the required `--status open` query. |
| `ball` | `us` or `them`. |
| `due` | ISO date string in `YYYY-MM-DD` form, or JSON `null`. |
| `notes` | String, which may be empty. |
| `created_at` | String. |
| `domain` | The requested authorized domain. |
| `entity` | The literal string `lead`. |

Additional input fields may be added in a compatible release, but consumers
must not project them into downstream output without a separate privacy review.
The exporter validates every required field and uses a positive output
allowlist. It never copies individual lead fields into the control-board packet.

An authorized queue containing no active leads succeeds with exit code 0 and
stdout `[]`. An unknown or unauthorized profile/domain, a query error, invalid
JSON, a non-array response, or a row-contract violation is a failure. Exporters
must return nonzero and retain any previously written packet for every failure;
they must never convert a failure into a fresh empty snapshot.

Partial-listing exit code (additive, `--json` only): if the query skipped one or
more malformed lead rows (per-row isolation), `--json lead list` still prints the
valid rows as a JSON array on stdout, emits a value-free warning on stderr, and
exits **3**. Exit 3 is a failure for machine consumers: an exporter must treat any
nonzero exit as failure and retain its previous packet, so a partially-readable
queue can never be ingested as if it were complete. The well-formed-row shape on
stdout is unchanged; only the exit code distinguishes a partial listing from a
clean one. Human (default verbose and `--table`) output is unaffected and exits 0.
The MCP `waiting_on_lead_list` tool signals the same condition structurally,
returning `{"error": "partial_listing", "skipped": N, "leads": [...]}`.

The limit is a truncation sentinel, not an undercount allowance. If the command
returns a row count greater than or equal to `--limit`, the response might be
truncated and the exporter must fail. A successful export therefore requires a
row count strictly less than the requested limit.
