"""Queue-join assist module for Star Cineplex Ticket Notifier.

Launched via ``starcineplex_notifier.py --join-queue`` (or directly as a CLI
module). Uses ``starcineplex_notifier``'s API client, availability evaluator,
state store, and Discord alerter while keeping browser opening, 5-second alarm
playback, OS notifications, and priority ranking isolated here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import io
import logging
import math
from pathlib import Path
import struct
import subprocess
import sys
import threading
import wave
import webbrowser
from typing import Any

import starcineplex_notifier as notifier

try:
    import winsound
except ImportError:  # Non-Windows platforms
    winsound = None  # type: ignore[assignment]

logger = logging.getLogger("starcineplex_queue_join")

ALARM_DURATION_SECONDS = 5.0


@dataclass(frozen=True)
class QueueStatus:
    """Normalized waiting-room / queue probe result for a show."""

    show_id: str
    is_active: bool
    protected: bool
    opens_at: str | None
    waiting_poll_seconds: int


@dataclass(frozen=True)
class RankedShow:
    """A matching showtime paired with its priority score and breakdown."""

    rank: int
    show: notifier.ShowInfo
    queue: QueueStatus
    score: int
    reasons: tuple[str, ...]


def fetch_queue_status(
    client: notifier.StarCineplexClient,
    show_id: str,
) -> QueueStatus:
    """Probe the public queue status endpoint for a show with safe fallback."""
    if not show_id:
        return QueueStatus(
            show_id="",
            is_active=False,
            protected=False,
            opens_at=None,
            waiting_poll_seconds=5,
        )
    try:
        data = client._get_json(f"/inventory/api/queue/{show_id}/active") or {}
    except notifier.StarCineplexError as exc:
        logger.debug("Queue probe failed for '%s' (%s); assuming open.", show_id, exc)
        return QueueStatus(
            show_id=show_id,
            is_active=False,
            protected=False,
            opens_at=None,
            waiting_poll_seconds=5,
        )

    return QueueStatus(
        show_id=show_id,
        is_active=bool(data.get("isActive")),
        protected=bool(data.get("protected")),
        opens_at=str(data["opensAt"]) if data.get("opensAt") else None,
        waiting_poll_seconds=int(data.get("waitingPollSeconds") or 5),
    )


def _preference_rank(
    value: str,
    preferences: tuple[str, ...],
    *,
    exact: bool = False,
) -> int | None:
    """Return 0-based index of the first matching user preference, or None."""
    if not preferences:
        return None
    lowered = value.lower()
    for idx, pref in enumerate(preferences):
        p = pref.lower()
        if (lowered == p) if exact else (p in lowered):
            return idx
    return None


def _preference_bonus(
    value: str,
    preferences: tuple[str, ...],
    *,
    exact: bool = False,
    base_bonus: int = 10000,
    step: int = 2000,
) -> int:
    idx = _preference_rank(value, preferences, exact=exact)
    if idx is None:
        return 0
    return max(step, base_bonus - idx * step)


def _tier_score(show: notifier.ShowInfo) -> tuple[int, str]:
    tier_l = show.hall_tier.lower()
    name_l = show.hall_name.lower()
    if "atmos" in tier_l or "atmos" in name_l:
        bonus = 180 + (30 if "hall 6" in name_l else 0)
        return bonus, f"Atmos+{bonus}"
    if "vip" in tier_l or "royal" in tier_l:
        return 130, "VIP/Royal+130"
    if "premium" in tier_l:
        return 80, "Premium+80"
    return 40, "Standard+40"


def _time_window_score(time_str: str) -> tuple[int, str]:
    try:
        parts = time_str.strip().split(":")
        minutes = int(parts[0]) * 60 + int(parts[1])
    except (ValueError, IndexError):
        return 20, "time+20"

    if 13 * 60 + 30 <= minutes <= 20 * 60 + 30:
        return 60, "prime-time+60"
    if 11 * 60 <= minutes <= 22 * 60:
        return 35, "mid-time+35"
    return 15, "off-peak+15"


def _queue_score(queue: QueueStatus, now_bd: datetime) -> tuple[int, str]:
    if not queue.is_active:
        return 200, "queue-open+200"
    if not queue.opens_at:
        return 120, "queue-active+120"
    try:
        opens_dt = datetime.fromisoformat(queue.opens_at.replace("Z", "+00:00"))
        delta_s = (opens_dt - now_bd.astimezone(opens_dt.tzinfo)).total_seconds()
        if delta_s <= 600:
            return 150, "queue-opening-soon+150"
    except ValueError:
        pass
    return 40, "queue-holding+40"


def _filter_preference_score(
    show: notifier.ShowInfo,
    filters: notifier.ShowFilters,
) -> tuple[int, list[str]]:
    """Compute strict hierarchical score for explicit user filter order.

    Every step size (>= 1500) is larger than the entire dynamic tie-breaker
    budget (~730 max), so an earlier user preference ALWAYS wins when shows
    are bookable and have seats.
    """
    score = 0
    reasons: list[str] = []

    date_pts = _preference_bonus(
        show.date, filters.dates, exact=True, base_bonus=20000, step=3000
    )
    if date_pts:
        score += date_pts
        reasons.append(f"date-pref+{date_pts}")

    for label, val, prefs, exact, base, step in (
        ("venue-pref", show.venue_name, filters.venues, False, 16000, 2500),
        ("hall-pref", show.hall_name, filters.halls, False, 12000, 2000),
        ("tier-pref", show.hall_tier, filters.tiers, False, 8000, 1500),
        ("fmt-pref", show.format, filters.formats, True, 4000, 1500),
    ):
        pts = _preference_bonus(val, prefs, exact=exact, base_bonus=base, step=step)
        if pts:
            score += pts
            reasons.append(f"{label}+{pts}")

    return score, reasons


def score_show(
    show: notifier.ShowInfo,
    queue: QueueStatus,
    filters: notifier.ShowFilters,
    now_bd: datetime,
) -> tuple[int, tuple[str, ...]]:
    """Compute a transparent priority score and reason breakdown for one show."""
    score = 0
    reasons: list[str] = []

    # 1. Immediately bookable (before online cutoff) always dominates
    if show.is_bookable_now:
        score += 100000
        reasons.append("bookable-now+100000")
    else:
        reasons.append("past-cutoff+0")

    # 2. Explicit user filter order preferences (strictly beats dynamic tie-breakers)
    pref_pts, pref_reasons = _filter_preference_score(show, filters)
    score += pref_pts
    reasons.extend(pref_reasons)

    if not filters.dates:
        try:
            d_obj = datetime.strptime(show.date, "%Y-%m-%d").date()
            days_out = max(0, (d_obj - now_bd.date()).days)
            soon_pts = max(0, 80 - days_out * 20)
            if soon_pts:
                score += soon_pts
                reasons.append(f"soon-date+{soon_pts}")
        except ValueError:
            pass

    # 3. Dynamic tie-breakers (queue readiness, hall tier, seat abundance, showtime, format)
    q_pts, q_reason = _queue_score(queue, now_bd)
    score += q_pts
    reasons.append(q_reason)

    t_pts, t_reason = _tier_score(show)
    score += t_pts
    reasons.append(t_reason)

    ratio = (show.available_seats / show.total_seats) if show.total_seats > 0 else 0.5
    seat_pts = min(100, int(round(ratio * 100))) + min(60, show.available_seats // 4)
    score += seat_pts
    reasons.append(f"seats({show.available_seats}/{show.total_seats or '?'})+{seat_pts}")

    tw_pts, tw_reason = _time_window_score(show.time)
    score += tw_pts
    reasons.append(tw_reason)

    if not filters.formats:
        fmt_pts = 20 if show.format.upper() == "3D" else 15
        score += fmt_pts
        reasons.append(f"{show.format}+{fmt_pts}")

    return score, tuple(reasons)


def prioritize_shows(
    client: notifier.StarCineplexClient,
    shows: list[notifier.ShowInfo],
    filters: notifier.ShowFilters | None = None,
    *,
    probe_queue: bool = True,
    max_queue_probes: int = 12,
    now: datetime | None = None,
) -> list[RankedShow]:
    """Rank matching shows from highest to lowest booking priority."""
    if not shows:
        return []

    active_filters = filters or notifier.ShowFilters()
    now_bd = (now or datetime.now(notifier.DHAKA_TZ)).astimezone(notifier.DHAKA_TZ)

    # Pre-sort by bookability, user filter preference score, seat abundance, date, and time
    pre_sorted = sorted(
        shows,
        key=lambda s: (
            not s.is_bookable_now,
            -_filter_preference_score(s, active_filters)[0],
            -s.available_seats,
            s.date,
            s.time,
            s.show_id,
        ),
    )

    queue_map: dict[str, QueueStatus] = {}
    if probe_queue:
        for s in pre_sorted[:max_queue_probes]:
            if s.show_id:
                queue_map[s.show_id] = fetch_queue_status(client, s.show_id)

    scored: list[tuple[int, notifier.ShowInfo, QueueStatus, tuple[str, ...]]] = []
    for s in shows:
        q = queue_map.get(
            s.show_id,
            QueueStatus(
                show_id=s.show_id,
                is_active=False,
                protected=False,
                opens_at=None,
                waiting_poll_seconds=5,
            ),
        )
        pts, reasons = score_show(s, q, active_filters, now_bd)
        scored.append((pts, s, q, reasons))

    scored.sort(
        key=lambda item: (
            -item[0],
            not item[1].is_bookable_now,
            item[1].date,
            -item[1].available_seats,
            item[1].time,
            item[1].show_id,
        )
    )

    return [
        RankedShow(rank=idx, show=s, queue=q, score=pts, reasons=reasons)
        for idx, (pts, s, q, reasons) in enumerate(scored, start=1)
    ]


def format_priority_report(ranked: list[RankedShow], limit: int = 8) -> str:
    """Format a human-readable priority ranking report for logs."""
    if not ranked:
        return "Priority List: (no matching shows)"
    lines = ["Priority List (highest priority first):"]
    for item in ranked[:limit]:
        s = item.show
        q_label = "QUEUE:ACTIVE" if item.queue.is_active else "QUEUE:OPEN"
        seats_str = f"{s.available_seats}/{s.total_seats}" if s.total_seats else str(s.available_seats)
        lines.append(
            f"  #{item.rank} [score={item.score}] {s.date} {s.time} | {s.venue_name} | "
            f"{s.hall_name or s.hall_id} ({s.hall_tier or s.format}, {s.format}) | "
            f"seats={seats_str} | {q_label} | {s.seat_url}"
        )
        lines.append(f"      factors: {', '.join(item.reasons)}")
    if len(ranked) > limit:
        lines.append(f"  ...and {len(ranked) - limit} more matching show(s)")
    return "\n".join(lines)


def describe_selection_notices(
    ranked: list[RankedShow],
    filters: notifier.ShowFilters,
) -> list[str]:
    """Explain on the terminal when selection fell back or used dynamic tie-breakers."""
    if not ranked:
        return []
    top = ranked[0]
    s = top.show
    notices: list[str] = []

    if not s.is_bookable_now:
        notices.append(
            "[DYNAMIC NOTICE] Selected show is past online sales cutoff "
            "(no currently bookable show was available)."
        )

    for label, val, prefs, exact in (
        ("dates", s.date, filters.dates, True),
        ("venues", s.venue_name, filters.venues, False),
        ("halls", s.hall_name, filters.halls, False),
        ("tiers", s.hall_tier, filters.tiers, False),
        ("formats", s.format, filters.formats, True),
    ):
        idx = _preference_rank(val, prefs, exact=exact)
        if idx is not None and idx > 0:
            notices.append(
                f"[PRIORITY FALLBACK] {label}[1]='{prefs[0]}' had no bookable matching shows; "
                f"dynamically fell back to {label}[{idx + 1}]='{prefs[idx]}' "
                f"({s.date} {s.time} | {s.venue_name} | {s.hall_name or s.hall_id})."
            )

    top_pref_score = _filter_preference_score(s, filters)[0]
    equal_pref_others = [
        r
        for r in ranked[1:]
        if r.show.is_bookable_now == s.is_bookable_now
        and _filter_preference_score(r.show, filters)[0] == top_pref_score
    ]
    if equal_pref_others:
        dynamic_factors = [
            r
            for r in top.reasons
            if not r.startswith(("bookable-now", "past-cutoff", "date-pref", "venue-pref", "hall-pref", "tier-pref", "fmt-pref"))
        ]
        notices.append(
            f"[DYNAMIC SELECTION] Chose #1 ({s.date} {s.time} | {s.venue_name} | "
            f"{s.hall_name or s.hall_id} | seats={s.available_seats}/{s.total_seats or '?'}) "
            f"dynamically over {len(equal_pref_others)} other equal-priority show(s) via: "
            f"{', '.join(dynamic_factors)}."
        )

    return notices


def _build_alarm_wav(duration_seconds: float = ALARM_DURATION_SECONDS) -> bytes:
    """Generate a ~5s dual-tone pulsing alarm WAV buffer in memory (stdlib only)."""
    sample_rate = 16000
    total_samples = max(1, int(sample_rate * duration_seconds))
    pulse_samples = int(sample_rate * 0.25)
    amplitude = 14000

    frames = bytearray()
    for i in range(total_samples):
        phase = (i // pulse_samples) % 4
        if phase == 3:
            sample = 0  # brief 0.25s silence gap each second for unmistakable urgency
        else:
            freq = 880.0 if phase % 2 == 0 else 1174.66
            sample = int(amplitude * math.sin(2.0 * math.pi * freq * i / sample_rate))
        frames += struct.pack("<h", sample)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def play_alarm(duration_seconds: float = ALARM_DURATION_SECONDS) -> threading.Thread | None:
    """Play a ~5-second alarm sound that stops cleanly at the end of its duration."""
    if sys.platform.startswith("win") and winsound is not None:
        wav_bytes = _build_alarm_wav(duration_seconds)

        def _play_windows() -> None:
            try:
                # SND_MEMORY without SND_ASYNC keeps the buffer alive for the full ~5s
                # inside this daemon thread and stops cleanly when playback finishes.
                winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
            except Exception as exc:
                logger.warning("Failed to play Windows alarm sound: %s", exc)

        thread = threading.Thread(target=_play_windows, name="queue-alarm", daemon=True)
        thread.start()
        return thread

    # Non-Windows fallback: terminal bell pulse over duration
    def _bell_fallback() -> None:
        sys.stdout.write("\a")
        sys.stdout.flush()

    thread = threading.Thread(target=_bell_fallback, name="queue-alarm", daemon=True)
    thread.start()
    return thread


def _escape_ps_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def send_os_notification(title: str, message: str) -> bool:
    """Send a native OS desktop notification without blocking the caller."""
    try:
        if sys.platform.startswith("win"):
            safe_title = _escape_ps_xml(title)
            safe_msg = _escape_ps_xml(message)
            ps_script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] | Out-Null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
                "ContentType = WindowsRuntime] | Out-Null; "
                f"$xml = '<toast><visual><binding template=\"ToastText02\">"
                f"<text id=\"1\">{safe_title}</text>"
                f"<text id=\"2\">{safe_msg}</text>"
                "</binding></visual></toast>'; "
                "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                "$doc.LoadXml($xml); "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc); "
                "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Star Cineplex Queue Join'); "
                "$notifier.Show($toast)"
            )
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True

        if sys.platform == "darwin":
            escaped_t = title.replace('"', '\\"')
            escaped_m = message.replace('"', '\\"')
            subprocess.Popen(
                ["osascript", "-e", f'display notification "{escaped_m}" with title "{escaped_t}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True

        subprocess.Popen(
            ["notify-send", title, message],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError as exc:
        logger.warning("Could not send OS notification: %s", exc)
        return False


def open_seat_map_in_browser(url: str) -> bool:
    """Open the prioritized showtime seat-map URL in the user's default browser."""
    if not url:
        return False
    try:
        opened = webbrowser.open(url, new=2)
        logger.info("Opened default browser to seat map: %s (launched=%s)", url, opened)
        return True
    except Exception as exc:
        logger.error("Failed to open default browser for '%s': %s", url, exc)
        return False


def run_queue_join_cycle(
    client: notifier.StarCineplexClient,
    movies: list[str],
    webhook_url: str | None,
    state: notifier.NotificationState,
    *,
    dry_run: bool = False,
    force: bool = False,
    strict_future: bool = False,
    filters: notifier.ShowFilters | None = None,
    alert_on_restock: bool = False,
    mention: str | None = None,
) -> list[notifier.MovieAvailability]:
    """Check movies, rank matching shows by priority, alert, and open the #1 seat map."""
    client.clear_cycle_caches()
    active_filters = filters or notifier.ShowFilters()
    results: list[notifier.MovieAvailability] = []

    for entry in movies:
        result = notifier.evaluate_movie_availability(
            client,
            entry,
            strict_future=strict_future,
            filters=active_filters,
        )
        results.append(result)
        status_label = "AVAILABLE" if result.is_available else "UNAVAILABLE"
        logger.info("[%s] %s (%s): %s", status_label, result.title_en, result.slug, result.reason)

        matching_shows = [
            s for branch_shows in result.shows_by_branch.values() for s in branch_shows
        ]
        matching_show_ids = {s.show_id for s in matching_shows if s.show_id}

        if result.is_available:
            if alert_on_restock:
                state.prune_unavailable_shows(result.slug, matching_show_ids)

            known_ids = state.get_notified_show_ids(result.slug)
            seen_ids = state.get_seen_show_ids(result.slug)
            new_shows = (
                matching_shows
                if force or not known_ids
                else [s for s in matching_shows if s.show_id not in known_ids]
            )

            if not new_shows:
                logger.info(
                    "Skipping queue-join trigger for '%s' (all %d matching show(s) already notified).",
                    result.slug,
                    len(matching_shows),
                )
                continue

            if force and known_ids and all(s.show_id in known_ids for s in new_shows):
                trigger_kind = "FORCED"
            elif any(s.show_id not in seen_ids for s in new_shows):
                trigger_kind = "NEW"
            else:
                trigger_kind = "RESTOCK"

            ranked = prioritize_shows(client, new_shows, active_filters)
            logger.info("\n%s", format_priority_report(ranked))
            top = ranked[0]

            for notice in describe_selection_notices(ranked, active_filters):
                print(notice, flush=True)

            alert_dates = sorted({s.date for s in new_shows if s.date}) or result.available_dates
            alert_tag = notifier._format_alert_tag(trigger_kind, alert_dates)

            if dry_run:
                logger.info(
                    "[DRY RUN] %s Would open #%d (%s), sound 5s alarm, send OS notification, and Discord alert.",
                    alert_tag,
                    top.rank,
                    top.show.seat_url,
                )
                continue

            # 1. Open top-ranked show immediately so the browser enters the queue/seat map ASAP
            open_seat_map_in_browser(top.show.seat_url)

            # 2. Play 5-second alarm & send OS desktop notification
            alarm_thread = play_alarm(ALARM_DURATION_SECONDS)
            os_title = f"{alert_tag} {result.title_en} - Opening Seat Map"
            os_msg = (
                f"{top.show.date} {top.show.time} | {top.show.venue_name} | "
                f"{top.show.hall_name or top.show.hall_id} ({top.show.available_seats} seats)"
            )
            send_os_notification(os_title, os_msg)

            # 3. Send Discord webhook alert (ordered by priority!)
            if webhook_url:
                prioritized_shows = [item.show for item in ranked]
                notifier.send_discord_alert(
                    webhook_url,
                    result,
                    session=client.session,
                    new_shows=prioritized_shows,
                    mention=mention,
                    trigger_kind=trigger_kind,
                )

            state.mark_notified(result, new_shows)

            # Wait up to 5.5s in single-check mode so the alarm finishes before process exit
            if alarm_thread is not None and alarm_thread.is_alive():
                logger.debug("Waiting for 5s alarm to complete before returning.")
                alarm_thread.join(timeout=ALARM_DURATION_SECONDS + 0.5)

        elif alert_on_restock:
            state.clear_if_unavailable(result.slug)

    return results
