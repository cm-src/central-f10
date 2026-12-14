"""Load and validate ICS configuration from config.toml."""

import tomllib
from pathlib import Path

from pydantic import BaseModel, ValidationError, field_validator

from central_f10.paths import CONFIG_FILE
from central_f10.validation import validate_hex_color, validate_http_url


class ResultsConfig(BaseModel):
    """Optional results enrichment (scores for played games).

    Scores live only in Profixio's server-rendered match pages; there is no API.
    Lookups are therefore best-effort: a missing or unparseable score leaves the
    game without a score and never fails the run.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = False

    # A known score is re-checked at most this often. Scores arrive hours after
    # the final whistle and are occasionally corrected, so once a day is enough;
    # between sweeps the published score is reused without touching Profixio.
    sweep_hours: int = 24


class ProxyConfig(BaseModel):
    """Optional caching proxy in front of the ICS feeds.

    GitHub-hosted runners get HTTP 403 from Profixio's bot protection, so CI
    fetches through a Cloudflare Worker instead. The Worker's bearer token is
    never kept here — it comes from the CALENDAR_PROXY_TOKEN environment
    variable.
    """

    model_config = {"extra": "forbid"}

    base_url: str = ""

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, v: str) -> str:
        """Accept an empty string (direct downloads) or a valid http(s) URL."""
        return validate_http_url(v, allow_empty=True)


class IcsFileEntry(BaseModel):
    """ICS file entry with URL, filename, and team metadata.

    All team fields are required for proper UI display. Unknown keys (e.g.
    a typo in config.toml) are rejected rather than silently ignored.
    """

    model_config = {"extra": "forbid"}

    url: str
    filename: str
    team_name: str  # Full team name for calendar exports
    team_slug: str  # URL-safe identifier for web filtering (must be unique)
    team_display: str  # Short name for UI badges
    team_color: str  # Hex color for UI elements

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        """Validate URL uses http or https and has a valid host."""
        return validate_http_url(v)

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, v: str) -> str:
        """Validate filename ends with .ics."""
        if not v.endswith(".ics"):
            raise ValueError(f"filename must end with .ics, got '{v}'")
        return v

    @field_validator("team_color")
    @classmethod
    def validate_color(cls, v: str) -> str:
        """Validate hex color format."""
        return validate_hex_color(v)


def load_ics_files(config_file: Path | None = None) -> list[IcsFileEntry]:
    """Load and validate ICS URLs from config.toml.

    Args:
        config_file: Path to config.toml. Defaults to CONFIG_FILE from paths module.

    Returns:
        List of IcsFileEntry instances with all required team metadata.

    Raises:
        FileNotFoundError: If config.toml doesn't exist.
        ValueError: If config.toml is missing required fields or has invalid entries.
    """
    config_path = config_file or CONFIG_FILE

    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with open(config_path, "rb") as f:
        config = tomllib.load(f)

    try:
        ics_files = config["ics"]["files"]
    except KeyError as e:
        raise ValueError(
            f"Config missing required key: {e}. "
            "Expected structure: [[ics.files]] with 'url' and 'filename' fields."
        ) from e

    # Validate each entry via Pydantic model
    validated: list[IcsFileEntry] = []
    for i, entry in enumerate(ics_files):
        try:
            validated.append(IcsFileEntry.model_validate(entry))
        except Exception as e:
            raise ValueError(f"Entry {i}: {e}") from e

    return validated


def load_results_config(config_file: Path | None = None) -> ResultsConfig:
    """Load the optional [results] section from config.toml."""
    config_path = config_file or CONFIG_FILE
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)

    section = raw.get("results", {})
    try:
        return ResultsConfig.model_validate(section)
    except ValidationError as error:
        raise ValueError(
            f"Invalid [results] section in {config_path}: {error}"
        ) from error


def load_proxy_config(config_file: Path | None = None) -> ProxyConfig:
    """Load the optional [proxy] section from config.toml.

    Args:
        config_file: Path to config.toml. Defaults to CONFIG_FILE from paths module.

    Returns:
        ProxyConfig. ``base_url`` is empty when the section is absent, which
        means feeds are downloaded from Profixio directly.

    Raises:
        FileNotFoundError: If config.toml doesn't exist.
        ValueError: If the [proxy] section has invalid or unknown keys.
    """
    config_path = config_file or CONFIG_FILE

    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with open(config_path, "rb") as f:
        config = tomllib.load(f)

    try:
        return ProxyConfig.model_validate(config.get("proxy", {}))
    except Exception as e:
        raise ValueError(f"[proxy]: {e}") from e
