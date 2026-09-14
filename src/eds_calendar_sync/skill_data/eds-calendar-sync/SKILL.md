---
name: eds-calendar-sync
description: Drive the eds-calendar-sync CLI to inspect, run, and audit calendar synchronisation between a work and personal calendar through the Evolution Data Server (EDS) cache. Use when a user asks to set up, sync, verify, troubleshoot, or automate calendar availability between calendars on a GNOME/Fedora machine.
---

# EDS Calendar Sync — agent guide

`eds-calendar-sync` mirrors busy time between a "work" calendar and a "personal"
calendar via the local EDS cache. Work→personal copies keep details; personal→work
copies are reduced to "Busy". This skill is the operational contract; the full CLI
reference lives in the project's `AGENTS.md`/`README.md`.

## Golden rules

- **Never prompt.** Pass global `--output json` and `--non-interactive`. A mutating
  command also needs `--yes`; `--non-interactive` alone exits `2` if confirmation
  would be required (it does not imply consent).
- **Global options go BEFORE the subcommand:** `eds-calendar-sync --output json status`.
- **stdout is exactly one JSON envelope; logs go to stderr.** Do not parse the
  human output.
- **Read the exit code**, do not guess from text.

## Exit codes

| Code | Meaning | Agent action |
|------|---------|--------------|
| `0` | Success (including an idempotent no-op) | continue |
| `1` | Generic error | surface `error` |
| `2` | Usage/config error | fix flags or config, do not retry blindly |
| `3` | Environment error (EDS down, UID missing, DB unwritable) | run `doctor`, alert |
| `4` | Partial failure (some pair errored) | inspect `data.pairs[].status` |
| `5` | Change budget exceeded (`--max-changes`) | raise the limit or review the plan |
| `75` | Pair lock held by another run | retry later |
| `130` | Interrupted | — |

## Envelope

```json
{"schema_version":1,"run_id":"<hex>","command":"sync","ok":true,"exit_code":0,
 "error":null,"data":{...}}
```

`error` is `null` on success and `{"code","message"}` otherwise. `run_id` is also
echoed in every `--log-format json` log line.

## Discover

```bash
eds-calendar-sync --output json doctor       # env/config preflight; exit 3 on failure
eds-calendar-sync --output json calendars     # EDS calendars with UIDs + read/write mode
eds-calendar-sync --output json config        # effective paths and per-pair options
eds-calendar-sync --output json status        # tracked event counts + last sync
```

## Plan, then apply

```bash
# 1. Always preview first; data.pairs[] lists added/modified/deleted
eds-calendar-sync --output json sync --dry-run

# 2. Apply unattended, bounded
eds-calendar-sync --max-changes 100 --timeout 300 \
  --output json --non-interactive --yes sync
```

Useful selectors: `--from-date YYYY-MM-DD` (ignore older history),
`--to-personal` / `--to-work` (one-way), `--pair NAME` (one configured pair).

## Audit

```bash
eds-calendar-sync --output json verify --all-pairs   # missing/stale/orphan issues
eds-calendar-sync --output json migrate              # unresolved calendar UIDs
```

`verify` exit `0` = consistent, non-zero = issues in `data.pairs[].issues[]`.

## Safety

- **Preview before every mutating run.**
- Bound size with `--max-changes`; bound time with `--timeout`.
- Never run `clear` or `refresh` without explicit user intent — they remove managed
  events (and `refresh` resyncs). `--dry-run` shows what they would remove.
- Only events carrying `CATEGORIES:CALENDAR-SYNC-MANAGED` are ever touched; other
  events in either calendar are left alone.
- The tool never talks to Exchange/Google directly; it operates on the local EDS
  cache, which EDS syncs with the remote independently.

## Configuration

`~/.config/eds-calendar-sync.conf` (env `EDS_CALENDAR_SYNC_CONFIG`, or XDG):

```ini
[calendar-sync]
work_calendar_id     = <EDS_SOURCE_UID>
personal_calendar_id = <EDS_SOURCE_UID>
# start_date         = 2026-01-01   ; ignore events before this date
```

Multiple pairs use `[pair:<name>]` sections; select one with `--pair NAME`.
