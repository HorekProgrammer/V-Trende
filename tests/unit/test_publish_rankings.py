from unittest.mock import Mock

import pytest

from parser import publish_rankings
from parser.common import SaveError, upload


def test_publish_command_calls_the_publish_endpoint(monkeypatch, capsys):
    monkeypatch.setattr(upload, "_settings", lambda: {
        "BACKEND_URL": "https://example.test",
        "INTERNAL_API_TOKEN": "test-token",
    })
    post = Mock()
    monkeypatch.setattr(upload, "_post_to", post)

    assert publish_rankings.main() == 0

    post.assert_called_once_with(
        {}, "/api/v1/internal/publish-rankings", "https://example.test", "test-token", 120,
    )
    result = capsys.readouterr()
    assert result.out.strip() == "рейтинг опубликован"
    assert result.err == ""


@pytest.mark.parametrize(
    "settings,error",
    [
        ({}, "BACKEND_URL"),
        ({"BACKEND_URL": "https://example.test"}, "INTERNAL_API_TOKEN"),
        ({"BACKEND_URL": "https://example.test", "INTERNAL_API_TOKEN": "test-token"}, "HTTP 503"),
    ],
)
def test_publish_command_reports_configuration_and_request_failures(monkeypatch, capsys, settings, error):
    monkeypatch.setattr(upload, "_settings", lambda: settings)
    post = Mock(side_effect=SaveError("HTTP 503"))
    monkeypatch.setattr(upload, "_post_to", post)

    assert publish_rankings.main() == 1

    result = capsys.readouterr()
    assert result.out == ""
    assert "Ошибка публикации:" in result.err
    assert error in result.err
    assert post.call_count == (1 if "INTERNAL_API_TOKEN" in settings else 0)
