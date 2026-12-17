"""Download ICS files and generate JSON, TSV, and ICS outputs."""

import html as html_module
import json
import logging
import os
import re
import time
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from icalendar import Calendar, Event

from central_f10.config import (
    IcsFileEntry,
    ProxyConfig,
    load_ics_files,
    load_proxy_config,
    load_results_config,
)
from central_f10.models import GameEvent
from central_f10.paths import (
    CACHE_DIR,
    CALENDAR_ICS,
    GAMES_JSON,
    GAMES_TSV,
    ensure_dirs,
)

logger = logging.getLogger(__name__)

# HTTP request settings
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
RETRY_BACKOFF = 2
MAX_ICS_SIZE = 10 * 1024 * 1024  # 10MB limit

# A proxy may serve its cached copy when upstream refuses. That is fine for a
# while and unacceptable forever: past this age the run fails instead of
# publishing data older than the site claims to be.
MAX_STALE_AGE_HOURS = 24

# Swedish timezone
SWEDISH_TZ = ZoneInfo("Europe/Stockholm")


def to_swedish_time(dt: datetime | None) -> datetime | None:
    """Convert UTC datetime to Swedish local time (CET/CEST).

    Args:
        dt: Datetime in UTC (must be timezone-aware).

    Returns:
        Datetime in Swedish timezone (CET/CEST).
    """
    if dt is None:
        return None
    # Ensure it's in UTC first, then convert to Swedish time
    if dt.tzinfo is None:
        logger.warning("Received naive datetime, assuming UTC: %s", dt)
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(SWEDISH_TZ)


def format_swedish_time(dt: datetime | None) -> str | None:
    """Convert UTC datetime to Swedish time and format as ISO string.

    Args:
        dt: Datetime in UTC (must be timezone-aware).

    Returns:
        ISO formatted string in Swedish timezone, or None if dt is None.
    """
    swedish = to_swedish_time(dt)
    return swedish.isoformat() if swedish else None


def download_ics_files(
    files: list[IcsFileEntry],
    save_dir: Path,
    proxy: ProxyConfig | None = None,
    token: str = "",
) -> dict[str, bool]:
    """Download ICS files with retry logic and validation.

    Args:
        files: List of ICS file entries with URL and filename.
        save_dir: Directory to save downloaded files.
        proxy: Optional caching proxy; when set, feeds are fetched through it.
        token: Bearer token for the proxy.

    Returns:
        Dict mapping filename to success status.
    """
    save_dir.mkdir(parents=True, exist_ok=True)

    results: dict[str, bool] = {}

    for entry in files:
        url = entry.url
        filename = entry.filename
        file_path = save_dir / filename

        success = _download_with_retry(url, file_path, proxy=proxy, token=token)
        results[filename] = success

        if success:
            logger.info("Downloaded %s", filename)
        else:
            logger.error("Failed to download %s", filename)

    return results


def _cache_age_hours(response: requests.Response) -> float | None:
    """Age of the served body in hours, from the proxy's X-Fetched-At header.

    Returns None when the header is absent (direct downloads) or unparseable.
    """
    raw = response.headers.get("X-Fetched-At")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        fetched = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        logger.warning("Unparseable X-Fetched-At header: %r", raw)
        return None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=UTC)
    return (datetime.now(UTC) - fetched).total_seconds() / 3600


def _dedupe_location(raw: str) -> str:
    """Collapse a venue Profixio repeats verbatim.

    Profixio sends "Gärdeshallen, Gärdeshallen" for most venues: the arena and the
    sub-venue are the same string. Drop later parts that repeat an earlier one
    (case-insensitively) but keep genuinely different parts, so
    "Tellusborgshallarna 3, Tellusborgshallarna" survives intact.
    """
    parts = [part.strip() for part in raw.split(",")]
    seen: list[str] = []
    lowered: set[str] = set()
    for part in parts:
        if not part or part.casefold() in lowered:
            continue
        lowered.add(part.casefold())
        seen.append(part)
    return ", ".join(seen)


def _build_request(
    url: str,
    filename: str,
    proxy: ProxyConfig | None,
    token: str,
) -> tuple[str, dict[str, str] | None, dict[str, str]]:
    """Build the request target, query params, and headers for one feed.

    Without a proxy this is the upstream Profixio URL and no extra headers.
    With one, the request goes to the Worker and the upstream URL travels as the
    ``upstream`` parameter, validated and cached there.
    """
    if proxy is None or not proxy.base_url:
        return url, None, {}

    target = f"{proxy.base_url.rstrip('/')}/ics/{filename}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "text/calendar"}
    return target, {"upstream": url}, headers


def _log_cache_state(response: requests.Response, filename: str) -> None:
    """Surface the proxy's cache state, so stale data is never silent."""
    cache_state = response.headers.get("X-Cache")
    if cache_state == "STALE":
        logger.warning(
            "%s is stale: the proxy could not reach Profixio (upstream status %s); "
            "body cached at %s",
            filename,
            response.headers.get("X-Upstream-Status", "unknown"),
            response.headers.get("X-Fetched-At", "unknown"),
        )
    elif cache_state:
        logger.debug("%s served with X-Cache: %s", filename, cache_state)


def _download_with_retry(
    url: str,
    file_path: Path,
    proxy: ProxyConfig | None = None,
    token: str = "",
) -> bool:
    """Download a file with retry logic and content validation.

    Errors name the upstream URL, not the proxy URL: that is what an operator
    has to go and check.
    """
    attempt = 0
    last_error: Exception | None = None
    request_url, params, headers = _build_request(url, file_path.name, proxy, token)

    while attempt < MAX_RETRIES:
        try:
            response = requests.get(
                request_url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )

            if not response.ok:
                logger.warning(
                    "HTTP %d for %s (attempt %d/%d)",
                    response.status_code,
                    url,
                    attempt + 1,
                    MAX_RETRIES,
                )
                attempt += 1
                time.sleep(RETRY_BACKOFF**attempt)
                continue

            _log_cache_state(response, file_path.name)

            age_hours = _cache_age_hours(response)
            if age_hours is not None and age_hours > MAX_STALE_AGE_HOURS:
                last_error = RuntimeError(
                    f"{file_path.name} is {age_hours:.1f} h old "
                    f"(max {MAX_STALE_AGE_HOURS} h); refusing to publish it"
                )
                logger.error(str(last_error))
                attempt += 1
                time.sleep(RETRY_BACKOFF**attempt)
                continue

            content = response.content

            if len(content) > MAX_ICS_SIZE:
                logger.error(
                    "ICS file too large: %d bytes (max %d) from %s",
                    len(content),
                    MAX_ICS_SIZE,
                    url,
                )
                return False

            if not _is_valid_ics_content(content):
                logger.error(
                    "Invalid ICS content from %s - received HTML or unexpected format",
                    url,
                )
                return False

            file_path.write_bytes(content)
            return True

        except requests.exceptions.Timeout as e:
            last_error = e
            logger.warning(
                "Timeout downloading %s (attempt %d/%d)",
                url,
                attempt + 1,
                MAX_RETRIES,
            )
        except requests.exceptions.RequestException as e:
            last_error = e
            logger.warning(
                "Request error for %s: %s (attempt %d/%d)",
                url,
                e,
                attempt + 1,
                MAX_RETRIES,
            )

        attempt += 1
        time.sleep(RETRY_BACKOFF**attempt)

    logger.error(
        "Failed to download %s after %d attempts: %s",
        url,
        MAX_RETRIES,
        last_error,
    )
    return False


def _is_valid_ics_content(content: bytes) -> bool:
    """Validate that content is valid ICS format."""
    try:
        text = content.decode("utf-8", errors="ignore").strip().lower()
        return text.startswith("begin:vcalendar") and "end:vcalendar" in text
    except UnicodeDecodeError:
        return False


# Profixio's ICS export still links matches on the legacy route
# (/app/leagueid<n>/match/<matchid>), which renders the bare game report. The
# team schedule and everything a parent clicks on lives at /app/lx/match/<id>.
#
# Rewriting happens only when a document is published, never on the event
# itself: score lookups fetch that same URL through the caching proxy, whose
# match route allowlists the legacy path only. The event therefore keeps the
# feed URL and every published URL points at the current match page.
_LEGACY_MATCH_URL = re.compile(
    r"^https?://(?:www\.)?profixio\.com/app/leagueid\d+/match/(\d+)/?(?:[?#].*)?$"
)


def normalize_match_url(url: str) -> str:
    """Point Profixio match links at the current match page.

    Args:
        url: Match URL as delivered by the feed.

    Returns:
        The /app/lx/match/<id> form for Profixio league matches, else the URL
        unchanged.
    """
    match = _LEGACY_MATCH_URL.match(url)
    if not match:
        return url
    return f"https://www.profixio.com/app/lx/match/{match.group(1)}"


def read_ical(ics_file: Path, entry: IcsFileEntry) -> list[GameEvent]:
    """Parse ICS file and return validated events.

    Args:
        ics_file: Path to ICS file.
        entry: ICS file entry with team metadata from config.

    Returns:
        List of validated GameEvent instances.
    """
    with open(ics_file, "rb") as f:
        cal = Calendar.from_ical(f.read())

    url_head = cal.get("URL")
    cal_url = url_head if url_head and len(url_head) > 0 else ""

    events: list[GameEvent] = []
    for comp in cal.walk():
        if comp.name != "VEVENT":
            continue

        dtstart = comp.get("DTSTART")
        dtend = comp.get("DTEND")

        # Use per-event URL if present, fall back to calendar-level URL
        event_url = str(comp.get("URL", "") or "").strip()
        url = event_url if event_url else cal_url

        raw_uid = str(comp.get("UID", "") or "").strip()
        gameid = raw_uid
        if not gameid:
            logger.warning("Skipping event with empty gameid in %s", ics_file.name)
            continue

        # Synthesize Cup Manager detail URLs when none is provided
        if not url and "@cupmanager.net" in raw_uid:
            year = dtstart.dt.year if dtstart else datetime.now(tz=UTC).year
            gameid_for_url = raw_uid.split("-")[0]
            domain = urlparse(entry.url).netloc
            url = f"https://{domain}/{year}/result/match/{gameid_for_url}"

        raw_event = {
            "team": entry.team_name,
            "team_slug": entry.team_slug,
            "team_display": entry.team_display,
            "team_color": entry.team_color,
            "game": str(comp.get("SUMMARY", "") or "").strip(),
            "starttm": dtstart.dt if dtstart else None,
            "endtm": dtend.dt if dtend else None,
            "location": _dedupe_location(str(comp.get("LOCATION", "") or "")),
            "gameid": gameid,
            "url": url,
        }

        try:
            validated = GameEvent.model_validate(raw_event)
            events.append(validated)
        except Exception as e:
            logger.warning(
                "Skipping invalid event in %s (uid=%s): %s", ics_file.name, raw_uid, e
            )

    return events


# --- Results -----------------------------------------------------------------
#
# Profixio publishes no results API and no results in the ICS feed: the final
# score exists only in the server-rendered match page. Every lookup here is
# best-effort by design — a missing page, a changed layout or a challenge body
# leaves the game without a score and never fails the run. A schedule without
# scores is still a correct schedule; a schedule that fails to publish is not.

RESULTS_TIMEOUT_SECONDS = 15
RESULT_LOOKUP_LIMIT = 60  # per run, guards against a runaway backfill

_SCORE = re.compile(r"(?<!\d)(\d{1,3})\s*[-–]\s*(\d{1,3})(?!\d)")
_TAGS = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"\s+")
# Profixio renders "Matchen är slut" client-side, so it cannot be required here.
# The server does send the result line itself ("<home> 40 - 129 <away>"), which
# is what the parser keys on. Only games whose ICS end time has passed are ever
# looked up, so an unplayed page is never asked for a score.
_CANCELLED_MARKERS = ("inställd", "installd", "walk over", "w.o.")


def _page_text(html: str) -> str:
    """Flatten a page to text so scores can be found regardless of markup."""
    without_scripts = re.sub(
        r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I
    )
    return _SPACES.sub(
        " ", html_module.unescape(_TAGS.sub(" ", without_scripts))
    ).strip()


def _fold(value: str) -> str:
    """Lowercase and strip diacritics, so 'Vinröd' matches 'Vinrod'."""
    return "".join(
        char
        for char in unicodedata.normalize("NFD", value.lower())
        if unicodedata.category(char) != "Mn"
    )


def parse_score(html: str, home: str, away: str) -> dict[str, int] | None:
    """Extract the final score from a Profixio match page.

    Returns ``{"home": n, "away": n}`` or None. The score must sit *between* the
    two team names, in order — the play-by-play repeats the score many times and
    a wrong pairing would be worse than no score at all.
    """
    text = _page_text(html)
    lowered = text.lower()
    if any(marker in lowered for marker in _CANCELLED_MARKERS):
        return None

    home_key, away_key = _fold(home), _fold(away)
    if not home_key or not away_key:
        return None

    # Two page layouts exist: the result line is sometimes "<home> 40 - 129
    # <away>" and sometimes "40 - 129 ... <home> <away>". Rather than assume an
    # order, take the *tightest* window that contains both names — the
    # play-by-play repeats the score hundreds of characters away from the team
    # names, so it only ever wins the widest radius, and by then a real result
    # line has already matched.
    for radius in (80, 140, 220, 320):
        for match in _SCORE.finditer(text):
            window = _fold(text[max(0, match.start() - radius) : match.end() + radius])
            if home_key in window and away_key in window:
                home_score, away_score = int(match.group(1)), int(match.group(2))
                if home_score <= 250 and away_score <= 250:
                    return {"home": home_score, "away": away_score}
    return None


def _match_page_request(
    url: str,
    match_id: str,
    proxy: ProxyConfig | None,
    token: str,
    *,
    refresh: bool = False,
) -> tuple[str, dict[str, str] | None, dict[str, str]]:
    """Proxy or direct request for one Profixio match page.

    ``refresh`` asks the proxy to bypass its fresh-cache window: a page cached
    before the scorekeeper entered the result looks identical to a finished one.
    """
    if proxy is None or not proxy.base_url:
        return url, None, {}
    target = f"{proxy.base_url.rstrip('/')}/match/{match_id}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "text/html"}
    params = {"upstream": url}
    if refresh:
        params["refresh"] = "1"
    return target, params, headers


def _match_score(
    url: str,
    match_id: str,
    home: str,
    away: str,
    proxy: ProxyConfig | None,
    token: str,
) -> dict[str, int] | None:
    """Score for one played game, retrying once when the cached page is stale.

    A proxy HIT can be up to the match TTL old, and a page fetched minutes after
    the final whistle often has no result yet. Asking again with ``refresh=1``
    turns a six-hour wait into a next-run wait.
    """
    target, params, headers = _match_page_request(url, match_id, proxy, token)
    response = requests.get(
        target, params=params, headers=headers, timeout=RESULTS_TIMEOUT_SECONDS
    )
    if response.status_code != 200:
        logger.warning(
            "Score lookup for %s returned HTTP %s", match_id, response.status_code
        )
        return None

    score = parse_score(response.text, home, away)
    if score is not None or response.headers.get("x-cache") != "HIT":
        return score

    logger.info("Cached page for %s has no result yet; asking again", match_id)
    target, params, headers = _match_page_request(
        url, match_id, proxy, token, refresh=True
    )
    fresh = requests.get(
        target, params=params, headers=headers, timeout=RESULTS_TIMEOUT_SECONDS
    )
    if fresh.status_code != 200:
        logger.warning("Refresh for %s returned HTTP %s", match_id, fresh.status_code)
        return None
    return parse_score(fresh.text, home, away)


def collect_scores(
    events: list["GameEvent"],
    *,
    proxy: ProxyConfig | None = None,
    token: str = "",
    enabled: bool = False,
    now: datetime | None = None,
    known: dict[str, dict[str, int]] | None = None,
    sweep: bool = True,
) -> dict[str, dict[str, int]]:
    """Look up final scores for games that have already been played.

    Scores move far slower than fixtures: they are entered once, after the game,
    and corrected only rarely. So a published score is reused verbatim unless
    ``sweep`` is due (see ``sweep_due``) — one Profixio request per game per day
    instead of one per game per run.

    Never raises: every failure is a warning and an absent score.
    """
    if not enabled:
        return {}

    known = known or {}
    moment = now or datetime.now(tz=UTC)
    played = [
        event
        for event in events
        if event.endtm is not None and _ensure_utc(event.endtm) < moment and event.url
    ]
    if len(played) > RESULT_LOOKUP_LIMIT:
        logger.warning(
            "Only looking up scores for the %d most recent games (of %d played)",
            RESULT_LOOKUP_LIMIT,
            len(played),
        )
        played = played[-RESULT_LOOKUP_LIMIT:]

    scores: dict[str, dict[str, int]] = {}
    reused = 0
    for event in played:
        # Backfill always wins over reuse: an absent score is the one thing that
        # still has to be fetched, however recently we swept.
        if not sweep and event.gameid in known:
            scores[event.gameid] = known[event.gameid]
            reused += 1
            continue

        match_id = str(event.gameid).rsplit("-", 1)[-1]
        if not match_id.isdigit():
            continue
        home, away = _split_fixture(event.game)
        if not home or not away:
            continue
        try:
            score = _match_score(event.url, match_id, home, away, proxy, token)
        except Exception as error:  # noqa: BLE001 - results must never break the run
            logger.warning("Score lookup failed for %s: %s", event.gameid, error)
            continue

        if score:
            scores[event.gameid] = score
        else:
            logger.info(
                "No score found for %s (page may not be final or markup changed)",
                event.gameid,
            )

    if reused:
        logger.info("Reused %d known score(s); no lookup", reused)
    if scores:
        logger.info("Collected %d result(s)", len(scores))
    return scores


def sweep_due(last_sweep: str | None, hours: int, now: datetime | None = None) -> bool:
    """True when scores may be re-checked, i.e. never swept or swept long ago.

    Driven by the stored timestamp rather than the clock hour: a scheduled run
    can drift, be skipped, or be triggered by hand, and an hour comparison would
    silently skip the sweep in all three cases.
    """
    if not last_sweep:
        return True
    try:
        previous = datetime.fromisoformat(last_sweep)
    except ValueError:
        return True
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=UTC)
    age = (now or datetime.now(tz=UTC)) - previous
    return age.total_seconds() >= hours * 3600


def _split_fixture(summary: str) -> tuple[str, str]:
    """Split 'Home Team - Away Team' into its two sides."""
    for separator in (" - ", " – "):
        if separator in summary:
            home, away = summary.split(separator, 1)
            return home.strip(), away.strip()
    return "", ""


def _ensure_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def generate_json_payload(
    events: list[GameEvent],
    scores: dict[str, dict[str, int]] | None = None,
    scores_checked: str | None = None,
) -> str:
    """Build the games.json document for the web app (no I/O).

    ``scores`` is optional and additive: games without a known score simply
    carry no ``score`` key, so the frontend needs no null branch.
    ``scores_checked`` stamps the last full score sweep; it is the only state
    the generator keeps between runs.
    """
    games_data = {
        "updated": datetime.now(tz=UTC).isoformat(),
        "timezone": "Europe/Stockholm",
        "scoresChecked": scores_checked,
        "games": [
            {
                "id": event.gameid,
                "team": event.team_slug,
                "teamDisplay": event.team_display,
                "teamFull": event.team,
                "teamColor": event.team_color,
                "game": event.game,
                "location": event.location,
                "start": format_swedish_time(event.starttm),
                "end": format_swedish_time(event.endtm),
                "url": normalize_match_url(event.url),
                **(
                    {"score": scores[event.gameid]}
                    if scores and event.gameid in scores
                    else {}
                ),
            }
            for event in events
        ],
    }
    return json.dumps(games_data, indent=2, ensure_ascii=False)


def generate_json(events: list[GameEvent]) -> None:
    """Generate games.json for the web app.

    Times are converted to Swedish timezone (CET/CEST) for local display.
    """
    _atomic_write(GAMES_JSON, generate_json_payload(events))
    logger.info("Generated %s (%d games)", GAMES_JSON, len(events))


def _escape_tsv(value: str) -> str:
    """Escape tabs and newlines in TSV field values."""
    return value.replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def generate_tsv_payload(events: list[GameEvent]) -> str:
    """Build the games.tsv document for Excel/Sheets import (no I/O)."""
    lines = ["team\tgame\tlocation\tstart\tend\turl"]

    for event in events:
        start_local = to_swedish_time(event.starttm)
        end_local = to_swedish_time(event.endtm)
        start_str = start_local.strftime("%Y-%m-%d %H:%M") if start_local else ""
        end_str = end_local.strftime("%Y-%m-%d %H:%M") if end_local else ""
        lines.append(
            f"{_escape_tsv(event.team)}\t{_escape_tsv(event.game)}\t{_escape_tsv(event.location)}\t{start_str}\t{end_str}\t{_escape_tsv(normalize_match_url(event.url))}"
        )

    return "\n".join(lines) + "\n"


def generate_tsv(events: list[GameEvent]) -> None:
    """Generate games.tsv for Excel/Sheets import.

    Times are converted to Swedish timezone (CET/CEST) for local display.
    """
    _atomic_write(GAMES_TSV, generate_tsv_payload(events))
    logger.info("Generated %s", GAMES_TSV)


def generate_ics_payload(events: list[GameEvent]) -> bytes:
    """Build the combined calendar.ics for Google Calendar import (no I/O)."""
    cal = Calendar()
    cal.add("prodid", "-//Central F10 Basketball//central-f10//")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("name", "Central F10 Matchschema")
    cal.add("description", "Basketball schedule for Central F10 teams")
    cal.add("x-publish-url", "https://basket.mtln.se/")

    for event in events:
        cal_event = Event()
        cal_event.add("uid", f"central-{event.gameid}")
        cal_event.add("dtstamp", datetime.now(tz=UTC))
        cal_event.add("summary", f"[{event.team_display}] {event.game}")
        cal_event.add("location", event.location)
        cal_event.add("dtstart", event.starttm)
        cal_event.add("dtend", event.endtm)
        if event.url:
            cal_event.add("url", normalize_match_url(event.url))
        cal.add_component(cal_event)

    return cal.to_ical()


def generate_ics(events: list[GameEvent]) -> None:
    """Generate combined calendar.ics for Google Calendar import."""
    _atomic_write(CALENDAR_ICS, generate_ics_payload(events))
    logger.info("Generated %s", CALENDAR_ICS)


def _atomic_write(path: Path, data: str | bytes) -> None:
    """Write to a temp sibling then os.replace for an atomic, crash-safe swap."""
    tmp = path.with_name(path.name + ".tmp")
    if isinstance(data, str):
        tmp.write_text(data, encoding="utf-8")
    else:
        tmp.write_bytes(data)
    os.replace(tmp, path)


def load_previous_state() -> tuple[dict[str, dict[str, int]], str | None]:
    """Published scores and the last sweep timestamp, from data/games.json.

    data/ is committed by CI, so the file is the state store across runs: a
    missing or unreadable file simply means "first run, sweep everything".
    """
    try:
        existing = json.loads(GAMES_JSON.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}, None

    scores = {
        game["id"]: game["score"]
        for game in existing.get("games", [])
        if isinstance(game, dict)
        and game.get("id")
        and isinstance(game.get("score"), dict)
    }
    checked = existing.get("scoresChecked")
    return scores, checked if isinstance(checked, str) else None


def _schedule_unchanged(path: Path, new_json_str: str) -> bool:
    """True if the existing JSON has the same `games` array and sweep stamp.

    Compares the games list (not the `updated` timestamp) so unchanged
    schedules don't produce spurious commits, but *does* compare
    `scoresChecked`: without it a sweep that found nothing new could never
    persist, and every run would sweep again.
    """
    if not path.exists():
        return False
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        new = json.loads(new_json_str)
    except (json.JSONDecodeError, OSError):
        return False
    return existing.get("games") == new.get("games") and existing.get(
        "scoresChecked"
    ) == new.get("scoresChecked")


def resolve_proxy_base_url(proxy: ProxyConfig) -> ProxyConfig:
    """Prefer CALENDAR_PROXY_URL over the base_url in config.toml.

    In CI the address comes from a non-secret repository variable, so a
    deployment does not have to publish its proxy hostname in this repo.
    """
    override = os.environ.get("CALENDAR_PROXY_URL", "").strip()
    if not override:
        return proxy
    return ProxyConfig(base_url=override)


def generate_all(
    *,
    config_path: Path | None = None,
    dry_run: bool = False,
    refresh_scores: bool = False,
) -> int:
    """Main function: download ICS files and generate all outputs.

    Args:
        config_path: Path to config.toml. Defaults to CONFIG_FILE.
        dry_run: If True, download and parse but don't write outputs.
        refresh_scores: Ignore published scores and look every played game up
            again, for the rare correction that lands after the sweep window.

    Returns:
        Number of events processed.

    Raises:
        RuntimeError: If no events were imported from any source.
    """
    ensure_dirs()

    # Load config (validates all required fields)
    files = load_ics_files(config_file=config_path)
    logger.info("Loading %d ICS sources from config", len(files))

    results_config = load_results_config(config_file=config_path)
    proxy = resolve_proxy_base_url(load_proxy_config(config_file=config_path))
    token = os.environ.get("CALENDAR_PROXY_TOKEN", "").strip()
    if proxy.base_url and not token:
        raise RuntimeError(
            "A proxy is configured (CALENDAR_PROXY_URL or [proxy].base_url) but "
            "CALENDAR_PROXY_TOKEN is empty. Set the token (repository secret in "
            "CI) or clear the proxy URL to download from Profixio directly."
        )
    if proxy.base_url:
        logger.info("Fetching ICS feeds through proxy %s", proxy.base_url)

    # Build set of configured filenames (used to clean stale cache files)
    config_filenames: set[str] = {entry.filename for entry in files}

    # Clean up stale cache files (not in current config)
    for cache_file in CACHE_DIR.glob("*.ics"):
        if cache_file.name not in config_filenames:
            logger.info("Removing stale cache file: %s", cache_file.name)
            cache_file.unlink()

    # Download files
    results = download_ics_files(files, CACHE_DIR, proxy=proxy, token=token)
    successful = sum(1 for v in results.values() if v)
    failed = len(results) - successful

    # A single failed feed used to be a warning, which silently dropped that
    # team from the published schedule. Fail instead: a stale-but-complete site
    # beats a fresh one that is missing games.
    if failed > 0:
        failed_names = ", ".join(sorted(n for n, ok in results.items() if not ok))
        raise RuntimeError(
            f"ICS download failed for {failed_names} "
            f"({successful}/{len(results)} succeeded). Refusing to publish a "
            "schedule with missing teams; check the proxy and Profixio."
        )

    # Parse only successfully downloaded files. The download result is the
    # source of truth — a failed download's leftover cache file must never be
    # served as fresh data (e.g. 403 on an expired Profixio signature).
    all_events: list[GameEvent] = []
    for entry in files:
        if not results.get(entry.filename):
            logger.warning("Skipping %s (download failed)", entry.filename)
            continue

        ics_file = CACHE_DIR / entry.filename
        events = read_ical(ics_file, entry=entry)
        all_events.extend(events)
        logger.info("Parsed %d events from %s", len(events), ics_file.name)

    if not all_events:
        raise RuntimeError("No events found in any ICS files.")

    # Sort once by start time
    sorted_events = sorted(all_events, key=lambda e: e.starttm)

    if dry_run:
        logger.info(
            "Dry run: skipping output generation (%d events)",
            len(sorted_events),
        )
        return len(sorted_events)

    # Scores are enrichment, not truth: any failure leaves the game without one.
    # A sweep is only due once per sweep_hours; between sweeps the published
    # scores are reused, which is the whole point — 36 requests per run bought
    # nothing when the numbers had not moved.
    previous_scores, last_sweep = load_previous_state()
    sweep = sweep_due(
        None if refresh_scores else last_sweep, results_config.sweep_hours
    )
    if refresh_scores:
        logger.info("Score sweep forced; ignoring the published scores")
    elif not sweep:
        logger.info(
            "Score sweep not due (last %s, every %d h); reusing published scores",
            last_sweep,
            results_config.sweep_hours,
        )

    scores = collect_scores(
        sorted_events,
        proxy=proxy,
        token=token,
        enabled=results_config.enabled,
        known=previous_scores,
        sweep=sweep,
    )
    scores_checked = datetime.now(tz=UTC).isoformat() if sweep else last_sweep
    if results_config.enabled:
        played = sum(
            1
            for event in sorted_events
            if event.endtm and _ensure_utc(event.endtm) < datetime.now(tz=UTC)
        )
        logger.info(
            "Results: %d score(s) found for %d played game(s)", len(scores), played
        )

    # Build all payloads in memory first so a serialization failure leaves
    # data/ unchanged (all-or-nothing across the three outputs).
    json_payload = generate_json_payload(sorted_events, scores, scores_checked)
    tsv_payload = generate_tsv_payload(sorted_events)
    ics_payload = generate_ics_payload(sorted_events)

    # Skip writing (and the downstream commit) when the schedule is unchanged.
    if _schedule_unchanged(GAMES_JSON, json_payload):
        logger.info("No schedule changes; skipping output writes")
        return len(sorted_events)

    _atomic_write(GAMES_JSON, json_payload)
    logger.info("Generated %s (%d games)", GAMES_JSON, len(sorted_events))
    _atomic_write(GAMES_TSV, tsv_payload)
    logger.info("Generated %s", GAMES_TSV)
    _atomic_write(CALENDAR_ICS, ics_payload)
    logger.info("Generated %s", CALENDAR_ICS)

    logger.info("Complete! Processed %d events", len(sorted_events))
    return len(sorted_events)
