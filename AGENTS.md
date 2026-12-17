# Star Cineplex Notifier - AI Agents Guide

## 0. Guidelines for AI Agents

### 0.1. Git & Version Control Protocol (CRITICAL RULES)

1. **NO Autonomous Commits — Explicit User Request Only**:
   - AI agents must **NEVER** create git commits on their own initiative.
   - Do NOT commit after making a change unless the user explicitly tells you to do so (e.g., *"commit your changes"*, *"use a commit for each logical change"*).
   - If unprompted, leave changes in the working tree or staged and report back to the user for review.
2. **Atomic Commits — One Commit per Logical Change**:
   - When the user instructs you to commit, strictly follow: **one commit for one logical change**.
   - Never combine unrelated features, bug fixes, or test additions into a single monolithic commit.
   - Keep commit messages short, concise, and structured with Conventional Commits syntax:
     - `feat: ...`
     - `fix: ...`
     - `test: ...`
     - `docs: ...`
3. **STRICT PROHIBITION: NEVER Push to Remote / Origin**:
   - Under **NO circumstances** should an AI agent ever execute `git push` or push commits/branches to GitHub or any remote repository.
   - Remote pushes, branch management, pull requests, and merges are strictly the user's prerogative.

### 0.2. Keeping `AGENTS.md` & Docs Up to Date (REMINDER)

- **Update `AGENTS.md` whenever applicable on new changes**: If your work adds, removes, renames, or significantly alters files, CLI flags, configuration keys, environment variables, API endpoints, state schema, Docker behavior, or test/development workflows, update the relevant sections of `AGENTS.md` in the same task (or ask/report if out of scope).
- Keep `docs/VARIABLES.md` synchronized with any config or environment variable changes by following `docs/Agent Instructions/update_variables.md`.
- Check `docs/Agent Instructions/` before running documentation or release-changelog tasks, as it contains task-specific playbooks.

### 0.3. Security & Secret Handling

- `config.json` is tracked in git and may contain a live Discord webhook URL (`discord_webhook_url`). Never copy real webhook tokens into documentation, tests, logs, or responses, and do not overwrite `config.json` unless explicitly asked.
- `format_startup_summary()` masks Discord webhook tokens via `_mask_webhook_url()`; preserve masking in any new logging or diagnostics.

---

## 1. Project Overview

**Star Cineplex Ticket Notifier** is a lightweight Python CLI and polling daemon that monitors movie ticket availability on **Star Cineplex** (`https://starcineplex.com`) via its public catalog and inventory backend (`https://api.kichole.com`) and posts Discord Webhook embeds with direct seat-map links when matching shows go on sale.

- **No browser automation**: Uses `requests` (`requirements.txt`: `requests>=2.31.0`) directly against JSON REST APIs—no Selenium or Playwright.
- **Timezone**: All show date/time and sales-cutoff comparisons use Asia/Dhaka (`UTC+6`, `DHAKA_TZ`).
- **Execution modes**: One-shot check (for cron / Task Scheduler) or continuous polling via `--watch --interval <seconds>` (locally or in Docker).

---

## 2. File System Explanation

### Core Application & Tests

| Path | Purpose |
| --- | --- |
| `starcineplex_notifier.py` | Core CLI & polling daemon: API client (`StarCineplexClient`), slug parser, show filtering & availability evaluation, Discord embed builder & webhook sender, JSON state persistence (`NotificationState`), config loader, startup validation, polling loop, and `argparse` CLI entrypoint (including `--join-queue` delegation). |
| `starcineplex_queue_join.py` | Queue-join assist module launched via `starcineplex_notifier.py --join-queue`: probes queue status, scores/prioritizes matching shows, opens the #1 seat map in the default browser, plays a ~5s in-memory WAV alarm, and sends a native OS desktop notification. |
| `tests/test_availability.py` | Offline `pytest` unit test suite using an in-memory `FakeClient(StarCineplexClient)` stub and monkeypatched `send_discord_alert` to test slug parsing, availability rules, filters, Discord payloads, state deduplication, restock alerts, config loading, and startup validation. |
| `tests/test_queue_join.py` | Offline `pytest` unit tests for `starcineplex_queue_join.py` priority scoring, filter preference ordering, 5s alarm WAV generation, and `--join-queue` dispatch. |
| `requirements.txt` | Runtime Python dependencies (`requests>=2.31.0`). |

### Configuration & Runtime State

| Path | Purpose |
| --- | --- |
| `config.json` | Default JSON configuration file (`DEFAULT_CONFIG_PATH`). Holds `discord_webhook_url`, `movies`, and optional filter/alert settings. Missing or malformed files are logged and skipped gracefully. |
| `notified_state.json` | Local runtime state JSON (`DEFAULT_STATE_PATH`, gitignored and `.dockerignore`d). Persists per-slug `movie_id`, `title`, `notified_at_utc`, `dates`, `show_ids` (currently active notified shows), and `seen_show_ids` (all shows ever alerted). |

### Containerization & Deployment

| Path | Purpose |
| --- | --- |
| `Dockerfile` | Builds on `python:3.13-slim`; sets `STATE_FILE=/app/data/notified_state.json`; installs `requirements.txt`; creates non-root `appuser` owning `/app` and `/app/data`; strips CRLF from `docker-entrypoint.sh`; defaults to `CMD ["--watch", "--interval", "300"]`. |
| `docker-entrypoint.sh` | POSIX `/bin/sh` entrypoint that ensures `$STATE_FILE`'s parent directory exists, `chown`s it to `appuser` when started as root, and drops privileges via `setpriv` before `exec python /app/starcineplex_notifier.py "$@"`. |
| `compose.yaml` | Docker Compose service `starcineplex-notifier` building `.`, mounting `./config.json:/app/config.json:ro`, persisting state in named volume `notifier_data:/app/data`, and documenting environment variable overrides. |
| `.dockerignore` | Excludes `.git`, `.gitignore`, `.pytest_cache`, `__pycache__`, `*.pyc`, `tests/`, `config.json`, `notified_state.json`, `data/`, and `README.md` from the Docker build context. |

### Documentation & Agent Instructions

| Path | Purpose |
| --- | --- |
| `README.md` | User-facing setup, CLI, and Docker usage guide. |
| `docs/VARIABLES.md` | Authoritative reference of all `config.json` keys and environment variables (required, optional, and common overrides). |
| `docs/Agent Instructions/update_variables.md` | Agent instruction playbook for auditing and updating `docs/VARIABLES.md` against the codebase. |
| `docs/Agent Instructions/generate_release_changelog.md` | Agent instruction playbook for generating `CHANGELOG.md` from a provided commit JSON file. |
| `LICENSE` | Repository license. |

### Repository & Local Environment Files

| Path | Purpose |
| --- | --- |
| `AGENTS.md` | This guide for AI coding agents. |
| `.gitignore` | Ignores Python caches, test caches, virtualenvs, `.idea/`, and `notified_state.json`. |
| `.gitattributes` | Enforces `* text=auto` for LF line-ending normalization. |
| `pyvenv/`, `.idea/`, `.pytest_cache/`, `__pycache__/` | Local untracked/ignored environment, IDE, and cache directories (not source files). |

---

## 3. Architecture & Key Workflows

### 3.1. Star Cineplex API Client (`StarCineplexClient`)

Base URL: `https://api.kichole.com` (`API_BASE_URL`), with `Origin` and `Referer` set to `https://starcineplex.com` (`SITE_BASE_URL`). Session retries (`Retry(total=3, backoff_factor=0.8)`) handle `429, 500, 502, 503, 504` with a `20.0s` default request timeout.

Endpoints used:
- `GET /catalog/api/movies/{slug}` (`get_movie`) — Movie metadata (`id`, `title`, `posterUrl`, `formats`, `isNowShowing`, `isUpcoming`, `manuallyArchivedAtUtc`, `approvalStatus`).
- `GET /catalog/api/movies[?listing=on-sale|coming-soon]` (`get_catalog_movies`) — Catalog lists used during startup validation to suggest valid slugs/formats.
- `GET /inventory/api/shows/listing-movie-ids` (`get_on_sale_movie_ids`) — Returns `onSaleMovieIds`.
- `GET /inventory/api/shows?movieId={movie_id}` (`get_shows`) — Returns showtime records for a movie UUID.
- `GET /catalog/api/venues` (`get_venues_map`) — Maps venue UUIDs to localized branch names.
- `GET /catalog/api/halls` (`get_halls_map`) — Maps hall UUIDs to `{name, tier, venue_name, capacity}`.

`get_on_sale_movie_ids`, `get_venues_map`, and `get_halls_map` cache results for the current poll cycle and are reset at the start of every `run_check_cycle()` via `client.clear_cycle_caches()`.

### 3.2. Availability & Filter Evaluation

1. `parse_movie_slug()` extracts and validates lowercase slugs (`^[a-z0-9]+(?:-[a-z0-9]+)*$`) from full URLs (`https://starcineplex.com/movies/<slug>`) or raw slugs.
2. `evaluate_movie_availability()` checks movie eligibility:
   - Not 404, not archived (`manuallyArchivedAtUtc is None`), `approvalStatus == "Approved"`.
   - Not purely upcoming (`not (isUpcoming and not isNowShowing)`), and either `isNowShowing` or `movie_id in onSaleMovieIds`.
3. `_is_bookable_show()` evaluates each raw showtime against `ShowFilters`:
   - `status.lower()` in `BOOKABLE_SHOW_STATUSES` (`{"selling", "published", "scheduled"}`).
   - `effectiveSalesChannel` / `salesChannel` (lowercased) in `ONLINE_SALES_CHANNELS` (`{"", "both", "online"}`).
   - `availableSeats > 0` and `availableSeats >= max(1, filters.min_seats)`.
   - `date >= today_bd` (Asia/Dhaka) and matches `filters.dates` if provided.
   - Case-insensitive substring match for `filters.venues` (`venue_name`), `filters.halls` (`hall_name`), and `filters.tiers` (`hall_tier`).
   - Case-insensitive exact match for `filters.formats` (`format`).
   - `is_bookable_now`: `show_dt - cutoff_minutes > now_bd`; enforced as a hard requirement only when `strict_future=True` (`--strict-future`).

### 3.3. Configuration Precedence & Startup Validation

Precedence order for all configurable settings:
1. **CLI arguments** (`--webhook`, positional `MOVIE`, `--date`, `--hall`, `--tier`, `--venue`, `--format`, `--min-seats`, `--restock`, `--mention`, `--state`, etc.)
2. **Environment variables** (`DISCORD_WEBHOOK_URL`, `MOVIES`, `TARGET_DATES`, `TARGET_HALLS`, `TARGET_TIERS`, `TARGET_VENUES`, `TARGET_FORMATS`, `MIN_SEATS`, `ALERT_ON_RESTOCK`, `DISCORD_MENTION`, `STATE_FILE`)
3. **`config.json`** (`discord_webhook_url`, `movies`, `dates`, `halls`, `tiers`, `venues`, `formats`, `min_seats`, `restock`, `mention`)
4. **Built-in defaults** (`min_seats=1`, `restock=False`, `interval=300`, `STATE_FILE=notified_state.json`)

In `main()`:
- Prints `format_startup_summary()` before validation.
- Clamps `--interval` values `1..4` to `5s` when `--watch` is enabled (`--interval < 1` fails validation).
- Calls `validate_startup_settings()`, which validates **all** settings and filters together against live API metadata (never stopping at the first error), including combined venue/hall/tier feasibility and `min_seats <= max(capacity)` for matching halls. Returns exit code `2` on validation errors.

### 3.4. Notification, Rate Limiting & State Lifecycle

- `run_check_cycle()` evaluates each watched movie and collects matching `ShowInfo` items:
  - With `alert_on_restock=True`, `state.prune_unavailable_shows()` (or `clear_if_unavailable()` when unavailable) removes disappeared/sold-out IDs from `show_ids` while retaining `seen_show_ids`.
  - Alerts trigger for shows not in `show_ids` (or all matching shows if `--force` or no prior `show_ids`).
  - Alert tag prefix (`_format_alert_tag`): `[NEW dd-mm,...]` when any triggered show ID is unseen in `seen_show_ids`, `[RESTOCK dd-mm,...]` when all triggered show IDs were previously seen and returned, or `[FORCED dd-mm,...]` when `--force` re-alerts on already-active shows.
- `build_discord_payload()` builds a Discord embed (`color=0x7F3E98`) with up to 5 `(branch, date)` groups and 4 shows per group, direct seat-map links (`https://starcineplex.com/shows/{show_id}/seats`), and line-by-line trimming under 1000 chars so markdown links do not break.
- `send_discord_alert()` validates the `https://discord.com/api/webhooks/` prefix and retries up to 3 attempts on HTTP `429` using `retry_after`.
- `NotificationState.save()` catches `OSError` and logs an error without crashing or spamming alerts within the running process.
- `--dry-run` skips both Discord webhook delivery and `state.mark_notified()` writes.

---

## 4. Development & Verification Notes

- **Running tests**:
  ```powershell
  python -m pytest
  ```
  *(Note: In this workspace, `pytest` is installed in the system Python environment, while `pyvenv/` only contains runtime dependencies from `requirements.txt`.)*
- **Test hygiene**: Keep `tests/test_availability.py` 100% offline and deterministic via `FakeClient` and `monkeypatch`; never make real HTTP requests to `api.kichole.com` or `discord.com` in unit tests.
- **Line endings & Docker**: `docker-entrypoint.sh` is executed in Alpine/Debian `/bin/sh` inside Docker; avoid introducing bashisms (`[[`, arrays, etc.).
- **Documentation drift watch**: When editing CLI flags or validation rules in `starcineplex_notifier.py`, also check whether `README.md`, `docs/VARIABLES.md`, and this `AGENTS.md` need corresponding updates.
