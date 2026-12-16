# Star Cineplex Notifier

A lightweight Python notifier that checks Star Cineplex (`starcineplex.com`) via its public catalog and inventory APIs (`api.kichole.com`) and sends a Discord Webhook alert when a watched movie becomes available for ticket purchase.

## How Availability Detection Works

Star Cineplex separates movie metadata and showtime inventory across two public endpoints:

1. **Catalog detail** (`GET https://api.kichole.com/catalog/api/movies/{slug}`):
   - Checks `isNowShowing`, `isUpcoming`, `approvalStatus == "Approved"`, and `manuallyArchivedAtUtc is None`.
2. **Inventory listing & shows** (`GET https://api.kichole.com/inventory/api/shows/listing-movie-ids` & `GET https://api.kichole.com/inventory/api/shows?movieId={id}`):
   - Verifies the movie is in `onSaleMovieIds` and has at least one active show (`status` in `Selling`, `Published`, `Scheduled`) for today or later (Asia/Dhaka `UTC+6`) with online-enabled sales (`Both` or `Online`) and `availableSeats > 0`.
   - Ignores `Cancelled` historical shows (such as those on unreleased `Coming Soon` titles) and ended runs.

## Setup

```bash
pip install -r requirements.txt
```

Edit `config.json` with your Discord webhook URL and the Star Cineplex movie URLs or slugs you want to watch.

## Usage

Dry-run check on specific movies (no Discord message sent):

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

## Running Tests

```bash
pytest
```
