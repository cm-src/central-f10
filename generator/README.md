# Central F10 Schedule Generator

Downloads ICS calendars from Profixio and generates schedule data files for the web frontend.

## Quick Start

```bash
uv sync                  # Install dependencies
uv run app.py            # Run generator
```

## Output

Writes to `../data/`:
- `games.json` — Schedule data for the web app
- `games.tsv` — Tab-separated format for Excel/Sheets import
- `calendar.ics` — Calendar format for Google Calendar import

## Configuration

Edit `config.toml` to add or update team calendars. Each entry requires:
- `url` — Profixio ICS calendar URL (found in Profixio → Team → Calendar → Subscribe)
- `filename` — Local cache filename (must end with `.ics`)
- `team_name` — Full team name for display
- `team_slug` — URL-safe identifier (unique)
- `team_display` — Short name for UI badges
- `team_color` — Hex color for UI elements (e.g. `#550f38`)

The optional `[proxy]` section routes downloads through a caching service on
Cloudflare, because GitHub-hosted runners are challenged by Profixio's bot
protection (HTTP 403) while a residential connection is not:

```toml
[proxy]
base_url = "https://<your-proxy-host>"   # empty = download from Profixio directly
```

The bearer token is never stored in the repo. It is read from the
`CALENDAR_PROXY_TOKEN` environment variable, set as a repository secret in CI.
Local runs therefore need it exported, or `base_url` emptied.

### Results for played games

`[results] enabled = true` looks up the final score for every game whose end
time has passed. Profixio publishes no results API and the ICS feed carries
none, so each match page is fetched (through the proxy in CI) and parsed.

This is deliberately **fail-open**: a missing page, a changed layout, a
cancelled game or an unparseable score leaves that game without a `score` key
and logs a warning. It never fails the run — a schedule without scores is still
a correct schedule. Only scores that sit close to both team names are accepted,
so the play-by-play (which repeats the score) cannot be mistaken for the result.

A single failed download fails the run: publishing a schedule that is missing a
team is worse than publishing yesterday's.

When the proxy answers from its cache because Profixio refused the request, the
run continues but logs a warning with the age of the data. A body older than 24
hours fails the run instead (`MAX_STALE_AGE_HOURS` in `data_importer.py`), so a
persistent block cannot quietly freeze the site.

## Commands

```bash
uv run pytest            # Run tests
uv run ruff check .      # Lint
uv run ruff format .     # Format
uv run ty check src/     # Type check
```