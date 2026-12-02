import os
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from parser import healthcheck, scheduler, twitch, whatstat_categories, wordstat
from parser.common.charts import CHARTS


def test_checks_only_selected_sources_with_a_temporary_circuit_state(monkeypatch, tmp_path, capsys):
    state = tmp_path / "existing.json"
    state.write_text("existing", encoding="utf-8")
    monkeypatch.setenv("CIRCUIT_BREAKER_STATE_FILE", str(state))
    states_used = []

    def fetch(limit):
        assert limit == 1
        states_used.append(Path(os.environ["CIRCUIT_BREAKER_STATE_FILE"]))
        assert states_used[-1].parent.is_dir()
        assert states_used[-1] != state
        return [{"position": 1, "title": "Sample song", "artists": ["Artist"]}]

    monkeypatch.setitem(CHARTS, "zvuk", replace(CHARTS["zvuk"], fetch=fetch))
    vk_fetch = Mock()
    monkeypatch.setitem(CHARTS, "vk", replace(CHARTS["vk"], fetch=vk_fetch))
    display_events = []

    @contextmanager
    def display():
        display_events.append("opened")
        try:
            yield
        finally:
            display_events.append("closed")

    monkeypatch.setattr(scheduler, "_virtual_display", display)
    twitch_fetch = Mock(return_value=[{"position": 1, "channel": "Streamer", "slug": "streamer"}])
    monkeypatch.setattr(twitch, "get_russian_twitch_ranking", twitch_fetch)

    assert healthcheck.main(["--only", "zvuk", "twitch"]) == 0

    result = capsys.readouterr()
    assert "[OK] zvuk: structure OK, sample: Sample song" in result.out
    assert "[OK] twitch: structure OK, sample: Streamer" in result.out
    assert "Checked: 2, failed: 0" in result.out
    assert result.err == ""
    vk_fetch.assert_not_called()
    twitch_fetch.assert_called_once_with(1, cache_path=None)
    assert display_events == ["opened", "closed"]
    assert os.environ["CIRCUIT_BREAKER_STATE_FILE"] == str(state)
    assert state.read_text(encoding="utf-8") == "existing"
    assert not states_used[0].parent.exists()


@pytest.mark.parametrize("count,wordstat_ok", [(0, True), (True, False), (-1, False)])
def test_reports_source_failures_and_continues(monkeypatch, capsys, count, wordstat_ok):
    monkeypatch.delenv("CIRCUIT_BREAKER_STATE_FILE", raising=False)
    whatstat_fetch = Mock(return_value=[{"position": 1}])
    wordstat_fetch = Mock(return_value=count)
    monkeypatch.setattr(whatstat_categories, "get_whatstat_categories", whatstat_fetch)
    monkeypatch.setattr(wordstat, "get_wordstat_count", wordstat_fetch)
    vk_fetch = Mock(return_value=[])
    monkeypatch.setitem(CHARTS, "vk", replace(CHARTS["vk"], fetch=vk_fetch))
    display = Mock()
    monkeypatch.setattr(scheduler, "_virtual_display", display)

    assert healthcheck.main(["--only", "vk", "whatstat", "wordstat"]) == 1

    result = capsys.readouterr()
    assert "[FAIL] vk: RuntimeError: source returned no positions" in result.out
    assert "[FAIL] whatstat: RuntimeError: category table structure has changed" in result.out
    if wordstat_ok:
        assert "[OK] wordstat:" in result.out
        assert "Checked: 3, failed: 2" in result.out
        assert result.err.strip() == "Failed sources: vk, whatstat"
    else:
        assert "[FAIL] wordstat: RuntimeError: API returned an invalid count" in result.out
        assert "Checked: 3, failed: 3" in result.out
        assert result.err.strip() == "Failed sources: vk, whatstat, wordstat"
    whatstat_fetch.assert_called_once_with(pages=1)
    wordstat_fetch.assert_called_once()
    display.assert_not_called()
    assert "CIRCUIT_BREAKER_STATE_FILE" not in os.environ


def test_accepts_whatstat_category_structure(monkeypatch, capsys):
    fetch = Mock(return_value=[{
        "position": 1, "title": "Game", "average_viewers": 100,
        "category_id": "game", "url": "https://example.test/game",
    }])
    monkeypatch.setattr(whatstat_categories, "get_whatstat_categories", fetch)

    assert healthcheck.main(["--only", "whatstat"]) == 0
    assert "[OK] whatstat: structure OK, 1 categories on page 1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "items,converted,expected",
    [
        ([None], {}, "the first position is not an object"),
        ([{}], {"position": 0}, "position is missing or invalid"),
        ([{}], {"position": 1, "title": " "}, "title is missing"),
        ([{}], {"position": 1, "title": "Sample"}, "match_key is missing"),
    ],
)
def test_rejects_malformed_chart_sample(items, converted, expected):
    chart = replace(CHARTS["vk"], to_entry=Mock(return_value=converted))

    with pytest.raises(RuntimeError, match=expected):
        healthcheck._validate_chart_sample("vk", chart, items)
