from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

from parser.wordstat.wordstat_parser import TABLE_URL, get_wordstat_count, _NoRedirect


class WebTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / ".env"
        self.path.write_text(
            "WORDSTAT_SESSION_ID='fake-session'\nWORDSTAT_COOKIE_I='fake-browser'\nWORDSTAT_CRC='fake-crc'\n",
            encoding="utf-8-sig",
        )
        environment = patch.dict("os.environ", {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        location = patch("parser.wordstat.wordstat_parser.ENV_FILE", self.path)
        location.start()
        self.addCleanup(location.stop)
        transport = patch("parser.wordstat.wordstat_parser.build_opener")
        self.build = transport.start()
        self.addCleanup(transport.stop)
        self.response = self.build.return_value.open.return_value.__enter__.return_value

    def test_count_and_filters(self):
        self.response.read.return_value = b'{"response":{"table":{"isQueryInvalid":false},"totalValue":42}}'
        self.assertEqual(get_wordstat_count("new phrase"), 42)
        request = self.build.return_value.open.call_args.args[0]
        body = parse_qs(request.data.decode("ascii"))
        self.assertEqual(request.full_url, "https://wordstat.yandex.ru/gate/wordstat/top-queries/build/")
        self.assertEqual(body, {
            "params[parentUrl]": ["/?pageType=top-queries&query=new+phrase"],
            "params[searchValue]": ["new phrase"],
            "params[currentDevice]": ["desktop,phone,tablet"],
            "params[dbname]": ["rus"],
            "params[filters][region]": ["225"],
            "crc": ["fake-crc"],
        })
        self.assertEqual(request.get_header("Cookie"), "Session_id=fake-session; i=fake-browser")
        self.assertEqual(request.get_header("Content-type"), "application/x-www-form-urlencoded; charset=UTF-8")

    def test_environment_overrides_file(self):
        self.response.read.return_value = b'{"response":{"table":{},"totalValue":42}}'
        with patch.dict("os.environ", {"WORDSTAT_SESSION_ID": "env-session"}):
            get_wordstat_count("test")
        request = self.build.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header("Cookie"), "Session_id=env-session; i=fake-browser")

    def test_invalid_session_never_sent(self):
        for value in ("", "bad\nheader", "one; other=two", "bad cookie", '"bad"'):
            with patch.dict("os.environ", {"WORDSTAT_SESSION_ID": value}):
                with self.assertRaises(ValueError):
                    get_wordstat_count("test")
        self.path.unlink()
        with self.assertRaises(ValueError):
            get_wordstat_count("test")
        self.build.assert_not_called()

    def test_response_validation(self):
        for data in (b'<html>login</html>', b'{}', b'{"response":{"table":{},"totalValue":true}}',
                     b'{"response":{"table":{},"totalValue":-1}}'):
            self.response.read.return_value = data
            with self.assertRaises(RuntimeError):
                get_wordstat_count("test")
        self.response.read.return_value = b'{"response":{"table":{},"totalValue":0}}'
        self.assertEqual(get_wordstat_count("test"), 0)

    def test_signature_error_reports_refresh_instead_of_zero_count(self):
        self.response.read.return_value = b'{"error":{"code":"INVALID_SIGNATURE"}}'
        with self.assertRaisesRegex(RuntimeError, r"отклонил подпись.*WORDSTAT_CRC"):
            get_wordstat_count("test")

    def test_missing_browser_value_or_signature_never_sent(self):
        for key in ("WORDSTAT_COOKIE_I", "WORDSTAT_CRC"):
            with patch.dict("os.environ", {key: ""}), self.assertRaisesRegex(ValueError, key):
                get_wordstat_count("test")
        self.build.assert_not_called()

    def test_no_redirect(self):
        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))

    def test_login_redirect_reports_session_error(self):
        transport = self.build.return_value.open
        transport.side_effect = HTTPError(
            TABLE_URL, 302, "Found", {"Location": "https://passport.yandex.ru/auth"}, None,
        )
        with self.assertRaisesRegex(RuntimeError, r"HTTP 302.*WORDSTAT_SESSION_ID"):
            get_wordstat_count("test")
        transport.assert_called_once()

    def test_invalid_phrase(self):
        for phrase in (None, " ", "x" * 401):
            with self.assertRaises(ValueError):
                get_wordstat_count(phrase)
        self.build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
