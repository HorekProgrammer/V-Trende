import io
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from parser import wordstat_batch
from parser.wordstat import get_wordstat_count
from parser.wordstat.browser import _read_response, browser_reader
from parser.wordstat.wordstat_parser import FILTERS


def response(phrase="кино", value=42):
    result = Mock(status=200)
    result.headers = {}
    result.body.return_value = b""
    result.request.post_data = urlencode({**FILTERS, "params[searchValue]": phrase})
    result.json.return_value = {"response": {"table": {}, "totalValue": value}}
    return result


class BrowserTests(unittest.TestCase):
    def test_browser_uses_one_tab_and_no_stored_signature(self):
        config = {"WORDSTAT_SESSION_ID": "session", "WORDSTAT_COOKIE_I": "browser"}
        with patch("parser.wordstat.browser.settings", return_value=config), \
                patch("parser.wordstat.browser.sync_playwright") as start:
            browser = start.return_value.__enter__.return_value.chromium.launch.return_value
            context = browser.new_context.return_value
            page = context.new_page.return_value
            page.url = "about:blank"
            pending = page.expect_response.return_value.__enter__.return_value
            done = page.expect_event.return_value.__enter__.return_value
            pending.value = response()
            done.value = pending.value.request
            with browser_reader() as fetch:
                self.assertEqual(fetch("кино"), 42)
                self.assertEqual(fetch(" кино "), 42)
                page.url = "https://wordstat.yandex.ru/"
                pending.value = response("артист", 0)
                done.value = pending.value.request
                self.assertEqual(fetch("артист"), 0)
            self.assertEqual(page.expect_response.call_count, 2)
            browser.new_context.assert_called_once_with(locale="ru-RU", proxy=None)
            context.new_page.assert_called_once()
            self.assertIn("regions=225", page.goto.call_args.args[0])
            page.get_by_placeholder.return_value.fill.assert_called_once_with("артист")
            page.get_by_placeholder.return_value.press.assert_called_once_with("Enter")
            browser.close.assert_called_once()

    def test_browser_can_use_primary_twitch_proxy_for_one_context(self):
        config = {
            "WORDSTAT_SESSION_ID": "session", "WORDSTAT_COOKIE_I": "browser",
            "WORDSTAT_USE_TWITCH_PROXY": "1",
            "TWITCHTRACKER_PROXY": "http://user%40host:p%3Ass@proxy.example:8118",
            "TWITCHTRACKER_PROXY_BACKUP": "http://other.example:8120",
        }
        with patch("parser.wordstat.browser.settings", return_value=config), \
                patch("parser.wordstat.browser.sync_playwright") as start:
            with browser_reader():
                pass
        browser = start.return_value.__enter__.return_value.chromium.launch.return_value
        browser.new_context.assert_called_once_with(locale="ru-RU", proxy={
            "server": "http://proxy.example:8118", "username": "user@host", "password": "p:ss",
        })

    def test_invalid_proxy_stops_before_chromium_and_does_not_log_credentials(self):
        for raw in ("", "http://login:secret@host:bad", "http://host:123/path"):
            config = {"WORDSTAT_USE_TWITCH_PROXY": "1", "TWITCHTRACKER_PROXY": raw}
            with self.subTest(raw=raw), patch("parser.wordstat.browser.settings", return_value=config), \
                    patch("parser.wordstat.browser.sync_playwright") as start, \
                    self.assertRaisesRegex(ValueError, "TWITCHTRACKER_PROXY") as error:
                with browser_reader():
                    self.fail("unexpected direct connection")
            start.assert_not_called()
            self.assertNotIn("secret", str(error.exception))

    def test_stalled_body_is_never_read_after_timeout(self):
        from playwright.sync_api import TimeoutError
        from parser.wordstat.browser import _fetch
        from unittest.mock import MagicMock

        page = MagicMock()
        page.url = "about:blank"
        item = response()
        item.status = 403
        page.expect_response.return_value.__enter__.return_value.value = item
        page.expect_event.return_value.__exit__.side_effect = TimeoutError("timeout")
        with self.assertRaisesRegex(RuntimeError, r"HTTP 403.*не завершилась"):
            _fetch(page, "кино")
        item.body.assert_not_called()
        item.json.assert_not_called()

    def test_wrong_phrase_and_filters_cannot_be_saved(self):
        for key, value in (("params[searchValue]", "другая"), ("params[filters][region]", "all"),
                           ("params[currentDevice]", "phone"), ("params[dbname]", "other")):
            item = response()
            item.request.post_data = urlencode({**FILTERS, "params[searchValue]": "кино", key: value})
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "не совпали"):
                _read_response(item, "кино")

    def test_session_errors_are_not_zero_counts(self):
        item = response()
        item.json.return_value = {"error": {"code": "INVALID_SIGNATURE"}}
        with self.assertRaisesRegex(RuntimeError, "подпись браузера"):
            _read_response(item, "кино")
        item.json.side_effect = ValueError("private response")
        with self.assertRaisesRegex(RuntimeError, "ожидался JSON") as error:
            _read_response(item, "кино")
        self.assertNotIn("private", str(error.exception))

    def test_http_diagnostics_do_not_reveal_response_or_cookie(self):
        item = response()
        item.status = 403
        item.headers = {"retry-after": "120", "set-cookie": "private"}
        for body, expected in [(b"captcha", "CAPTCHA"), (b"rate limit", "Ограничение частоты"),
                               (b"forbidden", "Причина отказа не определена")]:
            item.body.return_value = body + b" private"
            with self.subTest(body=body), self.assertRaisesRegex(RuntimeError, expected) as error:
                _read_response(item, "кино")
            self.assertNotIn("private", str(error.exception))
            if body != b"captcha":
                self.assertIn("Retry-After: 120", str(error.exception))

    def test_browser_config_also_applies_to_single_queries(self):
        with patch("parser.wordstat.wordstat_parser.settings", return_value={"WORDSTAT_TRANSPORT": "browser"}), \
                patch("parser.wordstat.browser.browser_reader", return_value=nullcontext(lambda q: 12)):
            self.assertEqual(get_wordstat_count("артист"), 12)

    def test_batch_stops_on_denial_and_preserves_partial_counts(self):
        trends = [{"category": "music", "match_key": q, "query": q} for q in ["кино", "песня", "группа"]]
        denied = response("песня")
        denied.status = 429
        fetch = Mock(side_effect=lambda q: _read_response(response() if q == "кино" else denied, q))
        stderr = io.StringIO()
        with patch.object(wordstat_batch, "connect"), \
                patch.object(wordstat_batch, "pending_trends", return_value=trends), \
                patch.object(wordstat_batch, "sleep"), patch.object(wordstat_batch, "save_payload") as save, \
                patch.object(wordstat_batch, "_settings", return_value={}), \
                patch("parser.wordstat.browser.browser_reader", return_value=nullcontext(fetch)), \
                redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            self.assertEqual(wordstat_batch.main(["--browser", "--save", "--defer-publish"]), 1)
        self.assertIn("HTTP 429", stderr.getvalue())
        self.assertEqual(fetch.call_count, 2)
        save.assert_called_once()
        payload = save.call_args.args[0]
        self.assertFalse(payload["publish"])
        self.assertEqual(payload["entries"], [{**trends[0], "search_count": 42}])
