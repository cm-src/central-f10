"""Tests for data_importer module."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import requests

from central_f10.config import ProxyConfig
from central_f10.data_importer import (
    MAX_STALE_AGE_HOURS,
    _build_request,
    _cache_age_hours,
    _dedupe_location,
    _download_with_retry,
    _is_valid_ics_content,
    _log_cache_state,
    _match_page_request,
    _match_score,
    _schedule_unchanged,
    collect_scores,
    generate_json_payload,
    load_previous_state,
    normalize_match_url,
    parse_score,
    resolve_proxy_base_url,
    sweep_due,
)
from central_f10.models import GameEvent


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


class TestResolveProxyBaseUrl:
    """Tests for the CALENDAR_PROXY_URL override."""

    def test_config_value_used_without_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without the variable the committed base_url applies."""
        monkeypatch.delenv("CALENDAR_PROXY_URL", raising=False)
        proxy = ProxyConfig(base_url="https://config.example")
        assert resolve_proxy_base_url(proxy).base_url == "https://config.example"

    def test_env_overrides_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The repository variable wins, so CI need not commit the hostname."""
        monkeypatch.setenv("CALENDAR_PROXY_URL", "https://env.example")
        proxy = ProxyConfig(base_url="https://config.example")
        assert resolve_proxy_base_url(proxy).base_url == "https://env.example"

    def test_empty_env_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty variable (unset in the repo) is not an override."""
        monkeypatch.setenv("CALENDAR_PROXY_URL", "   ")
        proxy = ProxyConfig()
        assert resolve_proxy_base_url(proxy).base_url == ""


def _proxy_response(body: bytes, fetched_at: str | None) -> requests.Response:
    """Build a Response that looks like one from the caching proxy."""
    response = requests.Response()
    response.status_code = 200
    response._content = body
    if fetched_at is not None:
        response.headers["X-Fetched-At"] = fetched_at
        response.headers["X-Cache"] = "STALE"
    return response


def _hours_ago(hours: float) -> str:
    return (
        (datetime.now(UTC) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
    )


class TestCacheAgeHours:
    """Tests for _cache_age_hours parsing."""

    def test_missing_header_is_none(self) -> None:
        """A direct download has no X-Fetched-At and no age."""
        assert _cache_age_hours(_proxy_response(b"", None)) is None

    def test_unparseable_header_is_none(self) -> None:
        """Garbage in the header must not crash the run."""
        assert _cache_age_hours(_proxy_response(b"", "not-a-date")) is None

    def test_reports_age(self) -> None:
        """A timestamp two hours back reads as roughly two hours."""
        age = _cache_age_hours(_proxy_response(b"", _hours_ago(2)))
        assert age is not None and 1.9 < age < 2.1


class TestStaleAgeGuard:
    """A proxy may serve stale data, but not indefinitely."""

    def test_recent_body_accepted(
        self, temp_dir: Path, sample_ics_content: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A one-hour-old body is written normally."""
        response = _proxy_response(sample_ics_content, _hours_ago(1))
        monkeypatch.setattr(
            "central_f10.data_importer.requests.get", lambda *a, **k: response
        )
        monkeypatch.setattr("central_f10.data_importer.time.sleep", lambda *_: None)

        target = temp_dir / "team.ics"
        assert _download_with_retry("https://upstream.example/a.ics", target) is True
        assert target.read_bytes() == sample_ics_content

    def test_body_older_than_limit_is_refused(
        self, temp_dir: Path, sample_ics_content: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A body past MAX_STALE_AGE_HOURS fails the download instead of publishing."""
        response = _proxy_response(
            sample_ics_content, _hours_ago(MAX_STALE_AGE_HOURS + 6)
        )
        monkeypatch.setattr(
            "central_f10.data_importer.requests.get", lambda *a, **k: response
        )
        monkeypatch.setattr("central_f10.data_importer.time.sleep", lambda *_: None)

        target = temp_dir / "team.ics"
        assert _download_with_retry("https://upstream.example/a.ics", target) is False
        assert not target.exists()


class TestDedupeLocation:
    """Profixio repeats the arena name as the sub-venue; the UI must not."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Gärdeshallen, Gärdeshallen", "Gärdeshallen"),
            (
                "Grimsta sporthall (Vällingby), Grimsta sporthall (Vällingby)",
                "Grimsta sporthall (Vällingby)",
            ),
            (
                "Tellusborgshallarna 3, Tellusborgshallarna",
                "Tellusborgshallarna 3, Tellusborgshallarna",
            ),
            ("Vinstahallen 2 Bana 1, Vinstahallen 2 Bana 1", "Vinstahallen 2 Bana 1"),
            ("Liljeholshallen", "Liljeholshallen"),
            ("", ""),
            ("  Enskedehallen L  ,  Enskedehallen L ", "Enskedehallen L"),
            ("Hall A, hall a, Hall B", "Hall A, Hall B"),
            ("A,,B", "A, B"),
        ],
    )
    def test_dedupe(self, raw: str, expected: str) -> None:
        assert _dedupe_location(raw) == expected


def _event(gameid: str) -> GameEvent:
    return GameEvent(
        team="F10 Vinröd",
        game="Hemma - Borta",
        starttm=datetime(2026, 9, 12, 11, 45, tzinfo=UTC),
        endtm=datetime(2026, 9, 12, 13, 15, tzinfo=UTC),
        location="Gärdeshallen",
        gameid=gameid,
        url="https://www.profixio.com/app/leagueid1/match/2",
        team_slug="f10vinrod",
        team_display="DU17 VR",
        team_color="#6E1A48",
    )


FIXTURES = Path(__file__).parent / "fixtures"


class TestParseScore:
    """Score extraction from a Profixio match page must be strict and fail open."""

    FIXTURE = FIXTURES / "match_32731016.html"

    def test_reads_the_final_score(self) -> None:
        score = parse_score(
            self.FIXTURE.read_text(),
            "KFUM Örebro Basket",
            "KFUM Central Basket Vinröd",
        )
        assert score == {"home": 40, "away": 129}

    def test_ignores_play_by_play_lines(self) -> None:
        """'38 - 129' appears later in the timeline; only the pairing counts."""
        score = parse_score(
            self.FIXTURE.read_text(),
            "KFUM Örebro Basket",
            "KFUM Central Basket Vinröd",
        )
        assert score is not None
        assert (score["home"], score["away"]) != (38, 129)

    def test_ignores_the_dashless_scoreboard(self) -> None:
        """The big scoreboard boxes carry no separator; without a result line
        there is nothing to trust, so no score is returned."""
        scoreboard_only = (
            "<html><body><div><span>KFUM Örebro Basket</span>"
            "<span>40</span><span>129</span>"
            "<span>KFUM Central Basket Vinröd</span></div></body></html>"
        )
        assert (
            parse_score(
                scoreboard_only, "KFUM Örebro Basket", "KFUM Central Basket Vinröd"
            )
            is None
        )

    def test_cancelled_game_has_no_score(self) -> None:
        html = self.FIXTURE.read_text().replace("Matchen är slut", "Inställd match")
        assert (
            parse_score(html, "KFUM Örebro Basket", "KFUM Central Basket Vinröd")
            is None
        )

    def test_requires_both_team_names_near_the_score(self) -> None:
        html = self.FIXTURE.read_text()
        assert parse_score(html, "Annan Förening", "Tredje Lag") is None

    def test_diacritics_are_folded(self) -> None:
        """A caller stripping accents still matches the page's 'Ö' and 'ö'."""
        score = parse_score(
            self.FIXTURE.read_text(),
            "KFUM Orebro Basket",
            "KFUM Central Basket Vinrod",
        )
        assert score == {"home": 40, "away": 129}

    def test_implausible_numbers_rejected(self) -> None:
        html = """<html><body><p>Matchen är slut</p>
        <p>A Lag 999 - 1000 B Lag</p></body></html>"""
        assert parse_score(html, "A Lag", "B Lag") is None

    def test_script_and_style_content_ignored(self) -> None:
        html = """<html><body><p>Matchen är slut</p>
        <script>window.x = "A Lag 40 - 129 B Lag"</script>
        <p>A Lag 88 - 64 B Lag</p></body></html>"""
        assert parse_score(html, "A Lag", "B Lag") == {"home": 88, "away": 64}


class TestResultsInPayload:
    """Scores are additive: absent for unplayed games, never null."""

    def test_payload_includes_scores_when_supplied(self) -> None:
        events = [_event("id-1"), _event("id-2")]
        payload = json.loads(
            generate_json_payload(events, {"id-1": {"home": 88, "away": 64}})
        )
        assert payload["games"][0]["score"] == {"home": 88, "away": 64}
        assert "score" not in payload["games"][1]

    def test_payload_without_scores_is_unchanged(self) -> None:
        payload = json.loads(generate_json_payload([_event("id-1")]))
        assert "score" not in payload["games"][0]


class TestNormalizeMatchUrl:
    """The ICS links the legacy match route; the site must link the current one."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                "https://www.profixio.com/app/leagueid27811/match/32731460",
                "https://www.profixio.com/app/lx/match/32731460",
            ),
            (
                "https://profixio.com/app/leagueid1/match/2?utm=x",
                "https://www.profixio.com/app/lx/match/2",
            ),
            (
                "https://www.profixio.com/app/lx/match/32731460",
                "https://www.profixio.com/app/lx/match/32731460",
            ),
            (
                "https://www.profixio.com/app/leagueid27811/match/32731460/live",
                "https://www.profixio.com/app/leagueid27811/match/32731460/live",
            ),
            (
                "https://example.com/cup/2026/result/match/7",
                "https://example.com/cup/2026/result/match/7",
            ),
            ("", ""),
        ],
    )
    def test_normalize(self, raw: str, expected: str) -> None:
        assert normalize_match_url(raw) == expected


class TestMatchScoreRefresh:
    """A cache HIT without a result must trigger one refresh, not a six-hour wait."""

    def _response(self, body: bytes, cache: str) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response._content = body
        response.headers["X-Cache"] = cache
        return response

    def test_request_carries_refresh_flag(self) -> None:
        proxy = ProxyConfig(base_url="https://proxy.example")
        target, params, headers = _match_page_request(
            "https://www.profixio.com/app/leagueid1/match/2",
            "2",
            proxy,
            "t",
            refresh=True,
        )
        assert target == "https://proxy.example/match/2"
        assert params == {
            "upstream": "https://www.profixio.com/app/leagueid1/match/2",
            "refresh": "1",
        }
        assert headers["Accept"] == "text/html"

    def test_no_refresh_parameter_by_default(self) -> None:
        proxy = ProxyConfig(base_url="https://proxy.example")
        _, params, _ = _match_page_request("https://x/1", "1", proxy, "t")
        assert params == {"upstream": "https://x/1"}

    def test_hit_without_result_retries_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        final = (FIXTURES / "match_32731016.html").read_text().encode()
        responses = [
            self._response(b"<html>no result</html>", "HIT"),
            self._response(final, "MISS"),
        ]
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append(kwargs.get("params") or {})
            return responses.pop(0)

        monkeypatch.setattr("central_f10.data_importer.requests.get", fake_get)

        score = _match_score(
            "https://www.profixio.com/app/leagueid1/match/2",
            "2",
            "KFUM Örebro Basket",
            "KFUM Central Basket Vinröd",
            ProxyConfig(base_url="https://proxy.example"),
            "t",
        )
        assert score == {"home": 40, "away": 129}
        assert len(calls) == 2
        assert calls[1].get("refresh") == "1"

    def test_miss_without_result_does_not_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append(kwargs.get("params") or {})
            return self._response(b"<html>no result</html>", "MISS")

        monkeypatch.setattr("central_f10.data_importer.requests.get", fake_get)
        score = _match_score(
            "https://www.profixio.com/app/leagueid1/match/2",
            "2",
            "A Lag",
            "B Lag",
            ProxyConfig(base_url="https://proxy.example"),
            "t",
        )
        assert score is None
        assert len(calls) == 1

    def test_hit_with_result_does_not_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        final = (FIXTURES / "match_32731016.html").read_text().encode()
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append(kwargs.get("params") or {})
            return self._response(final, "HIT")

        monkeypatch.setattr("central_f10.data_importer.requests.get", fake_get)
        score = _match_score(
            "https://www.profixio.com/app/leagueid1/match/2",
            "2",
            "KFUM Örebro Basket",
            "KFUM Central Basket Vinröd",
            ProxyConfig(base_url="https://proxy.example"),
            "t",
        )
        assert score == {"home": 40, "away": 129}
        assert len(calls) == 1


class TestScoreSweep:
    """Scores move once a day at most, so a published score is reused verbatim.

    Every run used to re-open one Profixio page per played game — 36 requests
    that returned numbers already in data/games.json. Now only a due sweep does.
    """

    FINAL = (FIXTURES / "match_32731016.html").read_text().encode()

    def _played_event(self, gameid: str) -> GameEvent:
        return GameEvent(
            team="F10 Vinröd",
            game="KFUM Örebro Basket - KFUM Central Basket Vinröd",
            starttm=datetime(2026, 9, 12, 11, 45, tzinfo=UTC),
            endtm=datetime(2026, 9, 12, 13, 15, tzinfo=UTC),
            location="Gärdeshallen",
            gameid=gameid,
            url="https://www.profixio.com/app/leagueid27812/match/32731016",
            team_slug="f10vinrod",
            team_display="DU17 VR",
            team_color="#6E1A48",
        )

    def _response(self) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response._content = self.FINAL
        response.headers["X-Cache"] = "MISS"
        return response

    def _forbid_requests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail(*args, **kwargs):
            raise AssertionError("no Profixio lookup expected")

        monkeypatch.setattr("central_f10.data_importer.requests.get", fail)

    def test_published_score_is_reused_between_sweeps(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._forbid_requests(monkeypatch)
        known = {"pro-mce-32731016": {"home": 40, "away": 129}}

        scores = collect_scores(
            [self._played_event("pro-mce-32731016")],
            enabled=True,
            known=known,
            sweep=False,
        )

        assert scores == known

    def test_due_sweep_looks_the_game_up_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = []
        monkeypatch.setattr(
            "central_f10.data_importer.requests.get",
            lambda *a, **k: (calls.append(1), self._response())[1],
        )
        known = {"pro-mce-32731016": {"home": 1, "away": 2}}

        scores = collect_scores(
            [self._played_event("pro-mce-32731016")],
            enabled=True,
            known=known,
            sweep=True,
        )

        assert scores == {"pro-mce-32731016": {"home": 40, "away": 129}}
        assert len(calls) == 1

    def test_missing_score_is_fetched_even_between_sweeps(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reuse must never hide a game that has no published score yet."""
        calls = []
        monkeypatch.setattr(
            "central_f10.data_importer.requests.get",
            lambda *a, **k: (calls.append(1), self._response())[1],
        )

        scores = collect_scores(
            [self._played_event("pro-mce-32731016")],
            enabled=True,
            known={},
            sweep=False,
        )

        assert scores == {"pro-mce-32731016": {"home": 40, "away": 129}}
        assert len(calls) == 1

    def test_disabled_results_never_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._forbid_requests(monkeypatch)
        assert collect_scores([self._played_event("pro-1")], enabled=False) == {}


class TestSweepDue:
    """The sweep is driven by a stored timestamp, not by the clock hour.

    A scheduled run can drift, be skipped, or be started by hand; an hour
    comparison would quietly skip the sweep in all three cases.
    """

    NOW = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)

    def test_first_run_always_sweeps(self) -> None:
        assert sweep_due(None, 24, self.NOW) is True

    def test_recent_sweep_is_not_due(self) -> None:
        assert sweep_due("2026-12-14T06:00:00+00:00", 24, self.NOW) is False

    def test_old_sweep_is_due(self) -> None:
        assert sweep_due("2026-12-13T06:00:00+00:00", 24, self.NOW) is True

    def test_unparseable_stamp_sweeps(self) -> None:
        assert sweep_due("igår", 24, self.NOW) is True

    def test_naive_stamp_is_read_as_utc(self) -> None:
        assert sweep_due("2026-12-14T06:00:00", 24, self.NOW) is False


class TestSweepStatePersistence:
    """The stamp has to round-trip through data/games.json, or every run sweeps."""

    def test_payload_carries_the_stamp(self) -> None:
        payload = json.loads(
            generate_json_payload(
                [_event("id-1")], scores_checked="2026-12-14T06:00:00+00:00"
            )
        )
        assert payload["scoresChecked"] == "2026-12-14T06:00:00+00:00"

    def test_stamp_change_alone_is_written(self, tmp_path: Path) -> None:
        path = tmp_path / "games.json"
        before = generate_json_payload(
            [_event("id-1")], scores_checked="2026-12-13T06:00:00+00:00"
        )
        after = generate_json_payload(
            [_event("id-1")], scores_checked="2026-12-14T06:00:00+00:00"
        )
        path.write_text(before, encoding="utf-8")

        assert _schedule_unchanged(path, after) is False

    def test_identical_documents_are_unchanged(self, tmp_path: Path) -> None:
        path = tmp_path / "games.json"
        payload = generate_json_payload(
            [_event("id-1")], scores_checked="2026-12-14T06:00:00+00:00"
        )
        path.write_text(payload, encoding="utf-8")

        assert _schedule_unchanged(path, payload) is True

    def test_previous_state_reads_published_scores(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = tmp_path / "games.json"
        path.write_text(
            generate_json_payload(
                [_event("id-1"), _event("id-2")],
                {"id-1": {"home": 88, "away": 64}},
                "2026-12-14T06:00:00+00:00",
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("central_f10.data_importer.GAMES_JSON", path)

        scores, checked = load_previous_state()

        assert scores == {"id-1": {"home": 88, "away": 64}}
        assert checked == "2026-12-14T06:00:00+00:00"

    def test_previous_state_without_a_file_sweeps(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            "central_f10.data_importer.GAMES_JSON", tmp_path / "missing.json"
        )
        assert load_previous_state() == ({}, None)
