# VARIABLES.md

This file documents all the variables (including environment) that is used as config in the application.

# Config Variables:

## Required Config Variables:
- `movies`: List of one or more Star Cineplex movie URLs or slugs to watch (e.g., `["https://starcineplex.com/movies/avengers-doomsday"]`). Required unless provided via CLI `MOVIE` arguments or `MOVIES` environment variable.
- `discord_webhook_url`: Discord webhook URL (`https://discord.com/api/webhooks/...`) where ticket availability alerts are sent. Required unless `--dry-run` is set, or provided via `--webhook` CLI flag or `DISCORD_WEBHOOK_URL` environment variable.

## Optional Config Variables
- `dates`: List of target show dates in `YYYY-MM-DD` format to filter alerts.
- `halls`: List of hall name substrings (case-insensitive, e.g., `["Hall 6"]`) to filter alerts.
- `tiers`: List of hall tier substrings (case-insensitive, e.g., `["Atmos", "VIP", "Premium"]`) to filter alerts.
- `venues`: List of branch/venue name substrings (case-insensitive, e.g., `["Bashundhara"]`) to filter alerts.
- `formats`: List of show formats (case-insensitive exact match, e.g., `["3D", "2D"]`) to filter alerts.
- `min_seats`: Integer (`>= 1`) specifying the minimum available seats required per matching show (default: `1`).
- `restock`: Boolean specifying whether to re-alert if a previously notified show drops below `min_seats` and later frees up seats (default: `false`).
- `mention`: Non-empty string prepended to Discord alert messages for push notifications (e.g., `"@everyone"` or `"<@USER_ID>"`).

# Environment Variables:

## Required Environment Variables
- `MOVIES` (common, overrides `movies`): Comma-separated list of Star Cineplex movie URLs or slugs to watch. Required unless provided via CLI `MOVIE` arguments or `config.json` `movies`.
- `DISCORD_WEBHOOK_URL` (common, overrides `discord_webhook_url`): Discord webhook URL (`https://discord.com/api/webhooks/...`) where ticket availability alerts are sent. Required unless `--dry-run` is set, or provided via `--webhook` CLI flag or `config.json` `discord_webhook_url`.

## Optional Environment Variables
- `TARGET_DATES` (common, overrides `dates`): Comma-separated target show dates in `YYYY-MM-DD` format.
- `TARGET_HALLS` (common, overrides `halls`): Comma-separated hall name substrings (case-insensitive, e.g., `Hall 6`).
- `TARGET_TIERS` (common, overrides `tiers`): Comma-separated hall tier substrings (case-insensitive, e.g., `Atmos,VIP`).
- `TARGET_VENUES` (common, overrides `venues`): Comma-separated branch/venue name substrings (case-insensitive, e.g., `Bashundhara`).
- `TARGET_FORMATS` (common, overrides `formats`): Comma-separated show formats (case-insensitive exact match, e.g., `3D,2D`).
- `MIN_SEATS` (common, overrides `min_seats`): Minimum available seats required per matching show (integer `>= 1`, default: `1`).
- `ALERT_ON_RESTOCK` (common, overrides `restock`): Boolean string (`1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off`) to re-alert if a previously notified show drops below `min_seats` and later frees up seats (default: `false`).
- `DISCORD_MENTION` (common, overrides `mention`): Optional text prepended to Discord alert messages for push notifications (e.g., `@everyone` or `<@USER_ID>`).
- `STATE_FILE`: Path to the JSON file tracking already-notified show IDs and dates (defaults to `notified_state.json` locally, or `/app/data/notified_state.json` in Docker/`compose.yaml`; overridden by `--state`).
