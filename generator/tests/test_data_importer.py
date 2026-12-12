"""Tests for data_importer module."""

import logging

import pytest
import requests

from central_f10.config import ProxyConfig
from central_f10.data_importer import (
    _build_request,
    _is_valid_ics_content,
    _log_cache_state,
)


class TestIsValidIcsContent:
    """Tests for _is_valid_ics_content function."""

    def test_is_valid_ics_content_valid(self, sample_ics_content: bytes) -> None:
        """Valid ICS content returns True."""
        assert _is_valid_ics_content(sample_ics_content) is True

    def test_is_valid_ics_content_html(self, sample_html_content: bytes) -> None:
        """HTML content returns False."""
        assert _is_valid_ics_content(sample_html_content) is False

    def test_is_valid_ics_content_empty(self) -> None:
        """Empty content returns False."""
        assert _is_valid_ics_content(b"") is False

    def test_is_valid_ics_content_garbage(self) -> None:
        """Garbage content returns False."""
        assert _is_valid_ics_content(b"\x00\x01\x02\x03") is False

    def test_is_valid_ics_content_case_insensitive(self) -> None:
        """ICS detection is case insensitive."""
        content = b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR"
        assert _is_valid_ics_content(content) is True

    def test_is_valid_ics_content_requires_end_tag(self) -> None:
        """ICS content missing END:VCALENDAR returns False."""
        content = b"BEGIN:VCALENDAR\nVERSION:2.0"
        assert _is_valid_ics_content(content) is False


class TestBuildRequest:
    """Tests for _build_request and its proxy routing."""

    def test_direct_when_no_proxy(self) -> None:
        """Without a proxy the upstream URL is requested unchanged."""
        target, params, headers = _build_request(
            "https://www.profixio.com/a.ics", "team.ics", None, ""
        )
        assert target == "https://www.profixio.com/a.ics"
        assert params is None
        assert headers == {}

    def test_direct_when_proxy_base_url_empty(self) -> None:
        """An empty base_url means direct downloads, not a broken proxy call."""
        target, params, headers = _build_request(
            "https://www.profixio.com/a.ics", "team.ics", ProxyConfig(), "token"
        )
        assert target == "https://www.profixio.com/a.ics"
        assert params is None

    def test_routes_through_proxy(self) -> None:
        """With a proxy the upstream URL travels as the upstream parameter."""
        upstream = (
            "https://www.profixio.com/app/api/calendars/teams/1/matches.ics?sig=x"
        )
        target, params, headers = _build_request(
            upstream,
            "team.ics",
            ProxyConfig(base_url="https://proxy.example/"),
            "secret",
        )
        assert target == "https://proxy.example/ics/team.ics"
        assert params == {"upstream": upstream}
        assert headers["Authorization"] == "Bearer secret"


class TestStaleLogging:
    """Tests for surfacing the proxy's cache state."""

    def test_stale_is_logged_as_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """X-Cache: STALE must be visible, never silent."""
        response = requests.Response()
        response.status_code = 200
        response.headers["X-Cache"] = "STALE"
        response.headers["X-Upstream-Status"] = "403"
        response.headers["X-Fetched-At"] = "2026-12-12T15:43:13.452Z"

        with caplog.at_level(logging.WARNING, logger="central_f10.data_importer"):
            _log_cache_state(response, "f10vinrod.ics")

        assert "stale" in caplog.text.lower()
        assert "403" in caplog.text

    def test_hit_is_not_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """A normal cache hit stays out of the warning stream."""
        response = requests.Response()
        response.status_code = 200
        response.headers["X-Cache"] = "HIT"

        with caplog.at_level(logging.WARNING, logger="central_f10.data_importer"):
            _log_cache_state(response, "f10vinrod.ics")

        assert caplog.text == ""
