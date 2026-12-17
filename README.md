# Star Cineplex Ticket Availability Notifier

A lightweight Python notifier (no Selenium or headless browser required) that checks Star Cineplex (`starcineplex.com`) via its public catalog and inventory APIs (`api.kichole.com`) and sends a Discord Webhook alert when a watched movie becomes available for ticket purchase.

## How Availability Detection Works

Star Cineplex separates movie metadata and showtime inventory across two public endpoints:

1. **Catalog detail** (`GET https://api.kichole.com/catalog/api/movies/{slug}`):
   - Checks `isNowShowing`, `isUpcoming`, `approvalStatus == "Approved"`, and `manuallyArchivedAtUtc is None`.
2. **Inventory listing & shows** (`GET https://api.kichole.com/inventory/api/shows/listing-movie-ids` & `GET https://api.kichole.com/inventory/api/shows?movieId={id}`):
   - Verifies the movie is in `onSaleMovieIds` and has at least one active show (`status` in `Selling`, `Published`, `Scheduled`) for today or later (Asia/Dhaka `UTC+6`) with online-enabled sales (`Both` or `Online`) and `availableSeats > 0`.
   - Ignores `Cancelled` historical shows (such as those on unreleased `Coming Soon` titles) and ended runs.

## Local Setup

```bash
pip install -r requirements.txt
```

Optionally create `config.json` with your Discord webhook URL and the movies to watch:

```json
{
  "discord_webhook_url": "https://discord.com/api/webhooks/...",
  "movies": [
    "https://starcineplex.com/movies/avengers-doomsday"
  ]
}
```

If `config.json` is missing or contains invalid JSON, the script logs a warning/info message and falls back gracefully to CLI arguments and environment variables.

## CLI Arguments

Precedence order: **CLI arguments > Environment variables > `config.json`**.

| Argument | Env Var | Default | Description |
| --- | --- | --- | --- |
| `MOVIE ...` (positional) | `MOVIES` (comma-separated) | `config.json` `movies` | One or more Star Cineplex movie URLs or slugs to check. |
| `--config PATH` | — | `config.json` | Path to JSON config file. Missing or malformed files are skipped gracefully. |
| `--state PATH` | `STATE_FILE` | `notified_state.json` | Path to JSON file tracking already-notified slugs to avoid duplicate pings. |
| `--webhook URL` | `DISCORD_WEBHOOK_URL` | `config.json` `discord_webhook_url` | Discord Webhook URL. Not required when `--dry-run` is used. |
| `--watch` | — | `False` | Poll continuously in a loop instead of exiting after one check. |
| `--interval SECONDS` | — | `300` | Seconds to sleep between polls when `--watch` is active (minimum `10`). |
| `--strict-future` | — | `False` | Require at least one show whose online sales cutoff has not passed yet. |
| `--force` | — | `False` | Send Discord notifications even if the movie is already in the state file. |
| `--dry-run` | — | `False` | Evaluate and log availability without sending Discord alerts or writing state. |
| `--join-queue` | — | `False` | Launch `starcineplex_queue_join.py`: prioritize matching shows, open the #1 seat map in your default browser, play a ~5s alarm, and send an OS desktop notification. |
| `--verbose` | — | `False` | Enable `DEBUG` level logging. |
| `-h`, `--help` | — | — | Show full CLI help message and exit. |

### Local Usage Examples

Dry-run check on specific movies (works even without `config.json`):

```bash
python starcineplex_notifier.py --dry-run https://starcineplex.com/movies/dune-part-three https://starcineplex.com/movies/avengers-doomsday
```

Run once using `config.json` (ideal for Windows Task Scheduler or cron):

```bash
python starcineplex_notifier.py
```

Continuously poll every 5 minutes (`300` seconds):

```bash
python starcineplex_notifier.py --watch --interval 300
```

Send an alert even if `notified_state.json` already recorded the movie:

```bash
python starcineplex_notifier.py --force https://starcineplex.com/movies/dune-part-three
```

Run locally with **Queue-Join Assist** (`--join-queue`) to prioritize matching shows, open the #1 seat map in your default browser, play a 5-second alarm, and send an OS notification:

```bash
python starcineplex_notifier.py avengers-doomsday \
  --date 2026-12-20 --hall "Hall 6" --min-seats 2 --join-queue --watch --interval 10
```

## Docker Usage

Build the image locally:

```bash
docker build -t starcineplex-notifier .
```

### Using `docker run`

One-off dry-run test in a temporary container (no `config.json` required):

```bash
docker run --rm starcineplex-notifier --dry-run dune-part-three avengers-doomsday
```

Run continuously using environment variables and a persistent state volume:

```bash
docker run -d \
  --name starcineplex-notifier \
  --restart unless-stopped \
  -e DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..." \
  -e MOVIES="https://starcineplex.com/movies/avengers-doomsday" \
  -v starcineplex_data:/app/data \
  starcineplex-notifier --watch --interval 300
```

Or mount your local `config.json` into the container:

```bash
docker run -d \
  --name starcineplex-notifier \
  --restart unless-stopped \
  -v "$(pwd)/config.json:/app/config.json:ro" \
  -v starcineplex_data:/app/data \
  starcineplex-notifier
```

*(In PowerShell on Windows, replace `$(pwd)` with `${PWD}`.)*

### Using `docker compose`

`compose.yaml` mounts `./config.json` read-only and persists state in a named volume (`notifier_data:/app/data`).

Start in the background (builds image automatically if needed):

```bash
docker compose up -d --build
```

Check logs:

```bash
docker compose logs -f
```

Run a one-off dry-run check via Compose:

```bash
docker compose run --rm starcineplex-notifier --dry-run dune-part-three avengers-doomsday
```

Stop and remove the container:

```bash
docker compose down
```

## Running Tests

```bash
pytest
```
