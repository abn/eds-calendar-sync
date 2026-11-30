# EDS Calendar Sync — Agent Reference

## 1. Overview

`eds-calendar-sync` is a standalone Python utility that synchronizes calendar events between a
"Work" calendar and a "Personal" calendar via the Evolution Data Server (EDS) local cache.

Primary goals:

1. **Bidirectional availability blocking** — keep both calendars aware of busy times from the
   other, without leaking sensitive details.
2. **Privacy/sanitization** — strip corporate data (descriptions, attendees, locations, alarms)
   before writing to the personal calendar; strip personal details before writing to the work
   calendar (appearing only as "Busy").
3. **Platform stability** — bypass Microsoft Exchange Web Services (EWS) limitations (UID
   rewriting, Organizer restrictions) and Google CalDAV strictness by operating on the EDS local
   cache rather than the remote servers directly.


## 2. Architecture

### 2.1 Component Model

| Role | Calendar | Access |
|------|----------|--------|
| Work | Exchange/Outlook (EDS cache) | Read + Write |
| Personal | Google/GNOME Online Accounts (EDS cache) | Read + Write |
| State | SQLite3 (`~/.local/share/eds-calendar-sync-state.db`) | Read + Write |
| Config | INI file (`~/.config/eds-calendar-sync.conf`) | Read |

### 2.2 Data Flow

```
[Exchange server] ←→ [EDS Work cache]
                            ↕ (bidirectional by default)
                     [Python Engine]
                            ↕
[Google CalDAV]   ←→ [EDS Personal cache]
```

The engine operates entirely on the local EDS caches. EDS handles syncing those caches with the
remote servers independently.

### 2.3 Key Classes

| Class | Responsibility |
|-------|---------------|
| `SyncConfig` | Dataclass holding all runtime configuration |
| `SyncStats` | Counters: added, modified, deleted, errors |
| `StateDatabase` | SQLite wrapper — CRUD for sync state records |
| `EDSCalendarClient` | EDS connection wrapper — connect, get, create, modify, remove events |
| `EventSanitizer` | Sanitization logic — strip properties, set managed marker, apply mode |
| `CalendarSynchronizer` | Main sync engine — dispatches to one-way or bidirectional flows |


## 3. Sync Modes

### 3.1 Bidirectional (default)

Both calendars are synced with each other. Each event has an `origin` that determines which
calendar is authoritative for updates:

- **Work → Personal** (`origin = 'source'`): work events are copied to personal with `normal`
  sanitization (title preserved). Work is authoritative; manual edits to the personal copy are
  overwritten on next sync.
- **Personal → Work** (`origin = 'target'`): personal events are copied to work with `busy`
  sanitization (title replaced with "Busy"). Personal is authoritative; manual edits to the work
  copy are overwritten on next sync.

Deletion semantics:
- If the **authoritative** calendar's event is deleted, the copy is also deleted.
- If only the **copy** is deleted, nothing happens (it will be recreated on next sync if the
  original still exists — or the pair record is cleaned from state).

### 3.2 One-Way: Work → Personal (`--to-personal`)

Work events are synced into the personal calendar using `normal` sanitization. Personal events are
ignored. The personal calendar is treated as a pure write target.

### 3.3 One-Way: Personal → Work (`--to-work`)

Personal events are synced into the work calendar using `busy` sanitization. Work events are
ignored. The work calendar is treated as a pure write target.

### 3.4 Start-Date Limit (`--from-date` / `start_date`)

All modes accept an optional start-date cutoff. Events whose occurrences are **entirely before**
the cutoff are not mirrored, in either direction. A recurring series is kept when any
non-excluded occurrence falls on/after the cutoff. The filter is non-destructive: an already
tracked pair whose source now falls before the cutoff is left in place rather than deleted.
Implemented by `has_occurrence_on_or_after()` in `sync/utils.py` and applied before event
creation in all three engines (`two_way.py`, `to_personal.py`, `to_work.py`).


## 4. Sanitization

All events written by the tool are sanitized before being written to the destination calendar.

### 4.1 Properties Always Stripped

| Property | Reason |
|----------|--------|
| `ATTACH` | File attachments with potentially sensitive data |
| `URL` | Meeting links (Teams, Zoom, etc.) |
| `ORGANIZER` | Prevents "User is not organizer" errors (EWS error 10500) |
| `ATTENDEE` | Prevents phantom email notifications to colleagues |
| `RECURRENCE-ID` | Makes each exception VEVENT a standalone event (Exchange rejects otherwise) |
| `STATUS` | Prevents Exchange treating the create as a meeting response |
| `X-*` properties | Vendor extensions (`X-MS-OLK-*`, `X-MICROSOFT-CDO-*`, `X-GOOGLE-CONFERENCE`, …) referencing source-tenant objects |
| Google Meet links | Removed from a *retained* `DESCRIPTION`/`LOCATION` (Google's conference block dropped, stray `meet.google.com`/`tel.meet` URLs replaced by an "omitted" marker). Google otherwise rotates the reused code, rewrites `DESCRIPTION` and clears `LOCATION`. Teams/Zoom links are kept. See `_strip_google_meet_references()` |
| `COMMENT` | M365 strips it anyway; leaving it lets Exchange use it as the body fallback (`ErrorInvalidRequest`) |
| `VALARM` sub-components | Duplicate notifications — stripped unless `keep_reminders` is set |
| `METHOD` (VCALENDAR level) | Prevents the create being treated as a meeting invite/cancel |

`DESCRIPTION` and `LOCATION` are **not** always stripped — they are removed only in `busy` mode
or when `private_work_sync` is enabled (see §4.2). All existing `CATEGORIES` are replaced (see
§4.4).

### 4.2 Sanitization Modes

| Mode | Used when | SUMMARY handling | DESCRIPTION/LOCATION |
|------|-----------|-----------------|----------------------|
| `normal` | Work → Personal | Preserved as-is | Preserved |
| `normal` + `private_work_sync` | Work → Personal | Replaced with `"Work Commitment"` | Stripped |
| `busy` | Personal → Work | Replaced with `"Busy"` | Stripped |

### 4.3 Properties Preserved

Everything not listed in §4.1 is kept: `SUMMARY` (in `normal` mode), `DTSTART`, `DTEND`, `RRULE`,
`EXDATE`, `RDATE`, `TRANSP`, and any other non-sensitive property. `STATUS` is **not** preserved
(it is always stripped), and `CLASS` is **not** preserved (it is overwritten — see §4.4).

### 4.4 Added / Rewritten Properties

| Property | Value | Purpose |
|----------|-------|---------|
| `UID` | Fresh UUIDv4 | Disconnect from source tracking; avoids MS365 UID rewriting issues |
| `CATEGORIES` | `CALENDAR-SYNC-MANAGED` | Identifies the event as managed by this tool |
| `CATEGORIES` | `CALENDAR-SYNC-SRC-<hex16>` | SHA-256 prefix of the source UID — orphan recovery after a crash-before-commit |
| `CLASS` | `PRIVATE` | Hides title/details from other users with read access to the target calendar |

`CALENDAR-SYNC-MANAGED` is stored in the standard `CATEGORIES` property (not an X-property)
because Microsoft 365 strips X-properties and `COMMENT` during sync, which would break managed
event detection after a round-trip through Exchange. `CALENDAR-SYNC-SRC-<hex16>` is added only
when a `source_uid` is supplied (i.e. for synced events, not for ad-hoc sanitize calls).

### 4.5 Server UID Rewriting

After creating an event, the script always uses the UID returned by `create_object_sync()` rather
than the one it generated. Microsoft 365 (EWS) rewrites UIDs assigned by external clients; using
the server-assigned UID ensures the state database stays accurate.


## 5. State Management

### 5.1 Database Location

Default: `~/.local/share/eds-calendar-sync-state.db`
Override: `--state-db PATH`

### 5.2 Schema

```sql
CREATE TABLE IF NOT EXISTS sync_state (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    work_calendar_id     TEXT    NOT NULL,  -- EDS source UID of the work calendar
    personal_calendar_id TEXT    NOT NULL,  -- EDS source UID of the personal calendar
    source_uid           TEXT    NOT NULL,  -- work event UID (or UID::RID::date for exceptions)
    target_uid           TEXT    NOT NULL,  -- personal event UID
    source_hash          TEXT    NOT NULL,  -- hash of the work event iCal
    target_hash          TEXT    NOT NULL,  -- hash of the personal event iCal (sanitized version)
    origin               TEXT    NOT NULL,  -- 'source' = work authoritative, 'target' = personal authoritative
    created_at           INTEGER NOT NULL,  -- Unix timestamp of first sync
    last_sync_at         INTEGER NOT NULL,  -- Unix timestamp of last sync
    sanitizer_hash       TEXT,              -- hash of active sanitizer parameters (NULL → force re-sync)
    UNIQUE(work_calendar_id, personal_calendar_id, source_uid)
);
```

Records are partitioned by `(work_calendar_id, personal_calendar_id)` so a single DB can safely
serve multiple calendar pairs without interference. `clear` and `refresh` only affect the pair
currently specified via flags / config.

### 5.3 Change Detection and Volatile Property Normalization

Hashes are computed with `SHA256` over the normalized iCal string. Before hashing, the following
volatile server-added properties are removed to prevent false-positive change detection:

- `DTSTAMP`
- `LAST-MODIFIED`
- `CREATED`
- `SEQUENCE`
- all `X-*` properties (server-owned: `X-EVOLUTION-CALDAV-ETAG` changes on every server write,
  `X-GOOGLE-CONFERENCE` is attached by Google). Changing this list invalidates every stored hash
  and forces a one-time re-push of all tracked pairs.

Both the source and target hashes are stored independently. On update, the target event is fetched
back from EDS after writing (to capture any server-added properties) and its hash is stored.

### 5.4 Sanitizer Hash

`sanitizer_hash` captures the active sanitizer parameters so that changes to *how* events are
sanitized trigger a force-update even when the source event content has not changed.

It is computed by `compute_sanitizer_hash(config)` in `sync/utils.py` as a `SHA256` of:

```json
{
  "version": <SANITIZER_VERSION from sanitizer.py>,
  "private_work_sync": <bool>,
  "keep_reminders": <bool>
}
```

**`SANITIZER_VERSION`** (integer constant in `sanitizer.py`) must be incremented whenever
sanitization code changes affect the content of already-synced personal events (e.g. a new
property is stripped or preserved, EXDATE normalization changes, etc.).

**Behaviour:**

- Computed once per sync run and compared against the stored value for every `origin='source'`
  pair in Phase 1 (bidirectional) and the update condition in one-way mode.
- A mismatch → the event is treated as changed and modified in-place (same path as a content
  change, not a delete+recreate).
- After a successful update, `sanitizer_hash` is written to the DB so subsequent runs skip it.
- `NULL` in existing rows (after an upgrade that adds the column) is treated as a mismatch →
  all events are force-updated exactly once on the first run after the upgrade.
- Only stored for `origin='source'` (work→personal) events; personal→work events (`busy` mode)
  always produce identical output for the same personal event content.

### 5.5 Fallback: Metadata Scan

When `refresh` or `clear` is requested and the state database is empty (e.g. was deleted or
migrated), the tool falls back to scanning calendars for events carrying the
`CALENDAR-SYNC-MANAGED` category and treats those as managed events.


## 6. Operational Modes

### 6.1 Normal Sync (default)

Connects to both calendars, loads state, processes creates/updates/deletes, commits.

### 6.2 Dry Run (`--dry-run`)

Logs all operations that *would* be performed without making any changes. Automatically skips the
confirmation prompt.

### 6.3 Refresh (`refresh` subcommand)

Before syncing, removes only the managed events we created (identified via state DB, falling back
to CATEGORIES scan if state is empty), clears the state DB, then proceeds with a normal sync as if
starting fresh. Non-managed events are untouched.

Respects direction:
- `both` (default): removes managed events from both calendars
- `--to-personal`: removes managed events from personal calendar only
- `--to-work`: removes managed events from work calendar only

### 6.4 Clear (`clear` subcommand)

Removes all managed events we created (identified via CATEGORIES scan) and clears the state DB.
Does **not** resync afterward.

Scope flags (distinct from the `--to-personal`/`--to-work` direction flags used by `sync`/`refresh`):
- `--personal`: remove managed events from the personal calendar only (created by work→personal sync)
- `--work`: remove managed events from the work calendar only (created by personal→work sync)
- *(no flag)*: remove from both calendars (default)

### 6.5 Status (`status` subcommand)

Read-only. Renders two sections without touching EDS event data:

1. **Configuration panel** — config file path and state DB path with existence indicators;
   configured calendar UIDs resolved to display names via EDS (best-effort; falls back to
   truncated UID if EDS is unavailable or the source is not found).
2. **Per-pair state panels** — one panel per `(work_calendar_id, personal_calendar_id)` pair
   found in the DB. Each panel shows a table with direction (`Work → Personal` /
   `Personal → Work`), tracked event count, and last-sync timestamp. The currently configured
   pair (from the config file) is labelled `(configured)`.

Uses `query_status_all_pairs()` in `db.py` — a raw `sqlite3` query that does not instantiate
`StateDatabase` and does not require knowing the calendar pair in advance.

### 6.6 Interactive Sync Wizard (`sync` with no arguments)

When `sync` is invoked with no calendar or direction flags, a three-step wizard runs:

1. **Work calendar** — numbered EDS calendar picker (config file value shown as hint)
2. **Personal calendar** — same picker
3. **Sync direction** — `1 ↔ Bidirectional` (default) / `2 → Work→Personal` / `3 ← Personal→Work`

Wizard selections imply `--yes`, so the normal "Proceed?" prompt is suppressed.
The wizard is bypassed whenever any of `--work-calendar`, `--personal-calendar`,
`--to-personal`, or `--to-work` is present.

### 6.7 Migrate (`migrate` subcommand)

Updates calendar source UIDs in the state DB after a GOA reconnection. Operates
directly on the raw SQLite schema (no `StateDatabase` context needed) and replaces
the old UID in **both** `work_calendar_id` and `personal_calendar_id` columns.

Three modes:

| Invocation | Behaviour |
|-----------|-----------|
| `migrate` (no args) | **Audit mode**: queries all distinct UIDs from the DB, resolves each against EDS, displays an audit table with ✓ Active / ✗ Missing status, then for each missing UID shows the EDS picker and prompts for a replacement (0 to skip) |
| `migrate OLD` | Shows EDS picker, user selects replacement |
| `migrate OLD NEW` | Replaces immediately without prompting |

All modes accept `--dry-run`.

### 6.8 Verify (`verify` subcommand)

Read-only audit that cross-references live calendar state against the state DB. Does not
modify any events. Implemented in `src/eds_calendar_sync/verify.py` (`run_verify()`).

**Algorithm:**

1. Connect to both calendars and fetch all events. Also auto-detect the work
   account email (for declined-exception detection).
2. Build `work_events` map — same logic as `run_two_way()`:
   - Master VEVENTs (no `RECURRENCE-ID`) keyed by plain UID.
   - **Every** valid exception VEVENT (not managed/cancelled/free/declined) added with compound
     key `uid::RID::rid_str` (same as sync) — including non-rescheduled exceptions.
3. Apply the same four eligibility guards as sync (`is_managed_event`, `is_event_cancelled`,
   `is_free_time`, `has_valid_occurrences`) plus `_has_occurrence_in_window()` to produce
   `eligible_work`.
4. Build `personal_events` map (masters only, no window filter — detects deletions regardless
   of when the event starts).
5. Load state DB records; build two lookup dicts keyed by work UID and by personal UID.
6. For each `eligible_work` entry, classify as **OK**, **MISSING**, **ORPHANED_DB**, or **STALE**.
   For each managed personal event in the window, classify as **ORPHANED_PERSONAL** or
   **ORPHANED_SOURCE**.
7. Display Rich tables per non-empty issue category; exit code 1 if any issues found.

**Issue categories:**

| Category | Meaning |
|----------|---------|
| `MISSING` | Eligible work event has no DB record → was never synced |
| `ORPHANED_DB` | DB record exists but `target_uid` not in personal calendar → external deletion |
| `STALE` | `compute_hash(current_work_ical)` ≠ stored `source_hash` → work changed (hashed verbatim, **no** EXDATE stripping) |
| `ORPHANED_PERSONAL` | Managed personal event with no DB record → crash residual |
| `ORPHANED_SOURCE` | Managed personal event whose source work UID no longer exists |

**`_has_occurrence_in_window(comp, window_start, window_end)`** — private helper that mirrors
the `RecurIterator` pattern from `has_valid_occurrences()` in `utils.py`. Non-recurring events:
check if DTSTART is in window. Recurring events: iterate with the same TZID-safety, UNTIL-cap,
and two-path EXDATE fallback, stopping as soon as an in-window occurrence is found or the
iterator passes `window_end`. Returns `True` on any API error (safe fallback).

### 6.9 Confirmation Prompt

By default, the tool displays sync configuration and prompts `Proceed? [y/N]` before making
changes. This is skipped automatically when:
- `--yes` / `-y` is passed
- `--dry-run` is active
- The interactive sync wizard was used (wizard selections serve as confirmation)


### 6.10 Skills (`skills` subcommand)

Installs a bundled agent skill (`SKILL.md`) that documents the automation contract —
non-interactive flags, the JSON envelope, and exit codes — so an agent can drive the
tool without being handed this file.

| Subcommand | Behaviour |
|-----------|-----------|
| `skills list` | List bundled skills (JSON-friendly) |
| `skills print [NAME]` | Write the `SKILL.md` to stdout — no filesystem writes |
| `skills install [NAME]` | Write `SKILL.md` under `<root>/<NAME>/`; idempotent; `--force` overwrites a differing file; `--dry-run` |
| `skills uninstall [NAME]` | Remove it; refuses if the file differs from the bundled copy unless `--force` |

Root resolution: `--dir` > `EDS_CALENDAR_SYNC_SKILLS_DIR` > `~/.agents/skills` (default). The
skill ships as package data (`skill_data/`) and is copied verbatim; no code is executed.


## 7. CLI Reference

```
eds-calendar-sync [--config PATH] [--state-db PATH] [--verbose] COMMAND [OPTIONS]
```

### Global options

Global options must precede the subcommand (e.g. `eds-calendar-sync --output json status`).
This matches the existing `--verbose` placement.

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `--config` / `-c PATH` | path | `$EDS_CALENDAR_SYNC_CONFIG`, else `$XDG_CONFIG_HOME/...`, else `~/.config/...` | INI config file |
| `--state-db PATH` | path | `$EDS_CALENDAR_SYNC_STATE_DB`, else `$XDG_DATA_HOME/...`, else `~/.local/share/...` | SQLite state DB |
| `--verbose` / `-v` | flag | off | Enable debug logging |
| `--output {rich,json}` | str | `rich` | `json` emits one JSON envelope on stdout |
| `--quiet` | flag | off | Suppress non-error diagnostics (never data/errors) |
| `--no-color` | flag | off | Disable ANSI colour (also honours `NO_COLOR`) |
| `--non-interactive` | flag | off | Never prompt; fail with USAGE if a prompt would be needed. Does **not** imply `--yes` |
| `--result-file PATH` | path | — | Atomically write the JSON envelope to this path |
| `--max-changes N` | int | — | Refuse the write that would exceed N mutations (aggregate across pairs); exit `5` |
| `--timeout SECONDS` | float | — | Best-effort wall-clock limit on the engine run |
| `--log-file PATH` | path | — | Append diagnostics to this file as well as stderr |
| `--log-format {text,json}` | str | `text` | `json` emits one JSON object per log line (includes `run_id`) |
| `--progress` | flag | off | Emit a liveness heartbeat to stderr every 15 s during sync |
| `--version` | flag | — | Print the version and exit |

Paths resolve as CLI > env (`EDS_CALENDAR_SYNC_CONFIG` / `EDS_CALENDAR_SYNC_STATE_DB`) >
config `state_db_path` > XDG/legacy default.

### Subcommands

| Command | Description |
|---------|-------------|
| `sync` | Synchronise calendars (interactive wizard when called with no args) |
| `refresh` | Remove synced events then re-sync |
| `clear` | Remove managed events without re-syncing |
| `verify` | Post-sync audit: check expected events appear in both calendars |
| `migrate [OLD [NEW]]` | Update calendar IDs in state DB (audit/interactive/direct modes) |
| `doctor` | Read-only environment/config preflight checks (exit `3` on failure) |
| `config` | Show the effective configuration (paths + per-pair options) |
| `skills [list\|print\|install\|uninstall]` | Install the bundled agent skill |
| `status` | Show config, resolved calendar names, and per-pair DB summary |
| `calendars` | List all configured EDS calendars |
| `inspect UID` | Inspect / debug events in a calendar |

### Options for `sync` / `refresh`

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--work-calendar UID` | `-w` | str | — | EDS source UID for work calendar |
| `--personal-calendar UID` | `-p` | str | — | EDS source UID for personal calendar |
| `--to-personal` | | flag | off | One-way: work → personal only |
| `--to-work` | | flag | off | One-way: personal → work only |
| `--dry-run` | `-n` | flag | off | Preview changes without writing |
| `--yes` | `-y` | flag | off | Skip confirmation prompt |
| `--keep-reminders` | | flag | off | Preserve VALARM reminders (stripped by default) |
| `--from-date YYYY-MM-DD` | | str | — | Only sync events with an occurrence on/after this date |
| `--pair NAME` | | str | — | Run only the named `[pair:NAME]` section from the config |

`--to-personal` and `--to-work` are mutually exclusive. Calling `sync` with none of
`--work-calendar`, `--personal-calendar`, `--to-personal`, `--to-work` launches the
interactive wizard (see §6.6). When the config declares multiple `[pair:*]` sections and
no `--pair` is given, every pair is run in sequence after a single confirmation.

### Options for `clear`

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--work-calendar UID` | `-w` | str | — | EDS source UID for work calendar |
| `--personal-calendar UID` | `-p` | str | — | EDS source UID for personal calendar |
| `--personal` | | flag | off | Clear personal calendar only (work→personal events) |
| `--work` | | flag | off | Clear work calendar only (personal→work events) |
| `--dry-run` | `-n` | flag | off | Preview changes without writing |
| `--yes` | `-y` | flag | off | Skip confirmation prompt |
| `--pair NAME` | | str | — | Run only the named `[pair:NAME]` section from the config |

`--personal` and `--work` are mutually exclusive; omitting both clears both calendars.

### Options for `migrate`

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `OLD` (positional) | str | — | Calendar UID to replace (omit for audit mode) |
| `NEW` (positional) | str | — | Replacement UID (omit for interactive picker) |
| `--dry-run` | flag | off | Preview without writing |

### Options for `verify`

| Option | Short | Type | Default | Description |
|--------|-------|------|---------|-------------|
| `--work-calendar UID` | `-w` | str | — | EDS source UID for work calendar |
| `--personal-calendar UID` | `-p` | str | — | EDS source UID for personal calendar |
| `--weeks N` | | int | 4 | Number of weeks in the audit window |
| `--from-date YYYY-MM-DD` | | str | today | Start of the audit window |
| `--pair NAME` | | str | — | Verify only the named `[pair:NAME]` section |
| `--all-pairs` | | flag | off | Verify every configured pair (default: first only) |

### Options for `inspect`

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `CALENDAR_UID` (positional) | str | required | EDS source UID to inspect |
| `--title TEXT` | str | — | Filter events by SUMMARY substring |
| `--uid TEXT` | str | — | Filter events by UID substring |
| `--no-raw` | flag | off | Omit raw iCal output |
| `--exceptions-only` | flag | off | Show only RECURRENCE-ID exception events |
| `--masters-only` | flag | off | Show only master (non-exception) events |

### 7.1 Config File Format

Two formats are supported. Single-pair puts both IDs in `[calendar-sync]`; multi-pair keeps global
defaults in `[calendar-sync]` and adds one `[pair:<name>]` section per pair.

```ini
[calendar-sync]                        ; global defaults
# work_calendar_id     = <EDS_SOURCE_UID>   ; single-pair: IDs go here
# personal_calendar_id = <EDS_SOURCE_UID>
# sync_direction       = both | to-personal | to-work
# keep_reminders       = false
# private_work_sync    = false
# work_account_email   = you@example.com
# start_date           = YYYY-MM-DD
# state_db_path        = ~/.local/share/eds-calendar-sync-state.db

[pair:work]                            ; multi-pair: one section per pair
work_calendar_id     = <EDS_SOURCE_UID>
personal_calendar_id = <EDS_SOURCE_UID>
# sync_direction       = to-personal  ; any per-pair key overrides the global default
# work_account_email   = you@example.com
# keep_reminders       = false
# private_work_sync    = false
# start_date           = YYYY-MM-DD
```

`[pair:<name>]` sections require `work_calendar_id` and `personal_calendar_id`. Resolution order
is CLI > pair-level > global > built-in default. When any `[pair:*]` section exists, the
single-pair IDs in `[calendar-sync]` are not used as a pair; run a subset with `--pair NAME`. The
config file is silently skipped if it does not exist.


## 8. Output Format

Human output (default `--output rich`) uses `rich` panels and tables on **stdout**; logs and
diagnostics go to **stderr**, so a machine-readable stream is never interleaved with log lines.
The sync result panel:

```
╭──────── Results ────────╮
│  Added      N           │
│  Modified   N           │
│  Deleted    N           │
│  Errors     N  ✓        │
╰─────────────────────────╯
```

**Machine output (`--output json`)** emits exactly one JSON envelope on stdout:

```json
{"schema_version":1,"run_id":"<hex>","command":"sync","ok":true,"exit_code":0,
 "error":null,"data":{...}}
```

`data` is `null` on a hard error and command-specific otherwise. For `sync`/`refresh`/`clear`,
`data` is `{"dry_run":bool,"pairs":[{"pair","direction","locked","added","modified","deleted",
"errors"}]}`. `--result-file PATH` writes the same envelope atomically. `run_id` is echoed in every
`--log-format json` log line, so logs and the envelope can be correlated.

### Exit codes

| Code | Meaning |
|------|---------|
| `0` | Success (including an idempotent no-op run) |
| `1` | Generic error |
| `2` | Usage/config error (bad flags, invalid config, a prompt required under `--non-interactive`) |
| `3` | Environment error (EDS unreachable, calendar UID not found, state DB not writable) |
| `4` | Partial failure (at least one pair errored) |
| `5` | Change budget exceeded (`--max-changes` refused a write) |
| `75` | Pair lock held by another run (retryable; `EX_TEMPFAIL`) |
| `130` | Interrupted (Ctrl-C) |

With several pairs the exit code is the worst outcome, by precedence
`ENVIRONMENT > LOCKED > BUDGET > ERROR > PARTIAL > OK`.


## 9. Development Tooling

### Package Manager: Poetry

This project uses **[Poetry](https://python-poetry.org/)** for dependency management and virtual
environment setup. Always prefix Python/pytest commands with `poetry run`:

```bash
# Run tests
poetry run pytest

# Run a specific test file or class
poetry run pytest tests/test_utils.py -v -k "TestIsDeclinedByUser"

# Run the CLI
poetry run eds-calendar-sync sync --dry-run

# Install / sync dependencies
poetry install
```

Do **not** invoke `python -m pytest` or a bare `pytest` — these will use the system Python and
will fail with "No module named pytest" because the project's virtualenv is managed by Poetry.

### Running Tests

The test suite lives in `tests/`. All tests use real `ICalGLib` components so that libical-glib
quirks are exercised in-process. Tests are fast (<2 s for the full suite).

```bash
poetry run pytest          # full suite
poetry run pytest -v       # verbose output
poetry run pytest -k NAME  # filter by test name
```


## 10. Runtime Dependencies

| Library | GI Version | Purpose |
|---------|-----------|---------|
| `EDataServer` | 1.2 | Source registry, calendar source enumeration |
| `ECal` | 2.0 | Calendar client operations (connect, CRUD) |
| `ICalGLib` | 3.0 | iCalendar parsing and component manipulation |
| `GLib` | — | GLib error handling |

Python stdlib: `sqlite3`, `hashlib`, `uuid`, `configparser`, `logging`, `pathlib`.

Third-party: `typer` (CLI framework), `rich` (terminal output, logging handler).


## 11. Knowledge Base

### CALENDAR_KNOWLEDGE.md

[`CALENDAR_KNOWLEDGE.md`](CALENDAR_KNOWLEDGE.md) is the authoritative reference for everything
learned about iCalendar standards, EDS, Exchange/M365, Google Calendar, libical-glib, and
cross-provider sync pitfalls. It covers:

- iCalendar (RFC 5545) property semantics and edge cases
- Microsoft Exchange / M365 behaviour, restrictions, and error codes
- Google Calendar CalDAV behaviour
- EDS API internals and error domains
- libical-glib silent failure modes and workarounds
- Cross-provider sync pitfalls (UID rewriting, loop prevention, orphan recovery)
- Property round-trip survival tables (what each provider preserves)
- Change detection and hashing strategy
- Idempotency and crash-safety patterns

**Agent instruction**: whenever you discover a new quirk, restriction, error, or behavioural
detail about any of the above while debugging or extending this codebase, **add it to
`CALENDAR_KNOWLEDGE.md`** in the appropriate section before closing the session. Keep entries
specific and concrete — include the error message, the root cause, and the fix or workaround.


## 12. Known Limitations and Design Decisions

- **EDS only**: The tool operates entirely through the local EDS cache. It does not communicate
  with Exchange or Google directly; those sync jobs are handled by GNOME Online Accounts / EDS
  backends.
- **EWS UID rewriting**: Microsoft 365 rewrites UIDs when events are created via EWS. The script
  always captures the server-assigned UID from `create_object_sync()` to stay in sync with what
  Exchange actually stores.
- **CATEGORIES instead of X-properties**: Microsoft 365 strips X-properties and COMMENT during
  EWS sync. The `CALENDAR-SYNC-MANAGED` marker is stored in the standard `CATEGORIES` property
  which survives the round-trip.
- **No bidirectional conflict resolution**: In bidirectional mode, the `origin` field is fixed at
  creation time. If both calendars' hashes change simultaneously, the authoritative calendar wins
  unconditionally; no three-way merge is attempted.
- **EDS sexp query**: Empty string `""` is an invalid sexp on Fedora 43+ EDS and causes 30-second
  timeouts. The correct "match all" sexp is `"#t"` (boolean true).
- **Sanitizer version**: When modifying `EventSanitizer.sanitize()` in a way that changes the
  content of already-synced personal events (stripping or adding a new property, changing EXDATE
  normalization, etc.), increment `SANITIZER_VERSION` in `sanitizer.py`. This causes a one-time
  force-update of all existing personal events on the next run so they reflect the new output.
  Do **not** bump the version for changes that only affect newly created events or that are
  already gated by config flags captured in `compute_sanitizer_hash()`.
