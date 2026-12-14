from http.cookiejar import Cookie, CookieJar
import json
from pathlib import Path
import os

from dotenv import dotenv_values
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
SITE_URL = "https://wordstat.yandex.ru"
TABLE_URL = f"{SITE_URL}/gate/wordstat/top-queries/build/"
COOKIES = (("Session_id", "WORDSTAT_SESSION_ID"), ("i", "WORDSTAT_COOKIE_I"))
FILTERS = {
    "params[currentDevice]": "desktop,phone,tablet",
    "params[dbname]": "rus",
    "params[filters][region]": "225",
}


def settings() -> dict:
    return {**dotenv_values(ENV_FILE, encoding="utf-8-sig", interpolate=False), **os.environ}


def use_browser() -> bool:
    transport = (settings().get("WORDSTAT_TRANSPORT") or "http").strip().lower()
    if transport not in {"http", "browser"}:
        raise ValueError("WORDSTAT_TRANSPORT должен быть http или browser.")
    return transport == "browser"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _cookie(settings: dict, key: str) -> str:
    value = (settings.get(key) or "").strip()
    if not value:
        raise ValueError(f"Укажите {key} в .env или окружении.")
    if any(ord(char) < 33 or ord(char) > 126 or char in ';,"\\' for char in value):
        raise ValueError(f"{key} содержит недопустимые символы.")
    return value


class WordstatSession:
    """Один набор cookie на запуск. Секреты остаются в памяти процесса."""

    def __init__(self):
        config = settings()
        self.crc = (config.get("WORDSTAT_CRC") or "").strip()
        if not self.crc:
            raise ValueError("Укажите WORDSTAT_CRC из запроса браузера в .env или окружении.")
        jar = CookieJar()
        for name, key in COOKIES:
            jar.set_cookie(Cookie(
                version=0, name=name, value=_cookie(config, key),
                port=None, port_specified=False, domain=".yandex.ru",
                domain_specified=True, domain_initial_dot=True, path="/", path_specified=True,
                secure=True, expires=None, discard=True, comment=None, comment_url=None, rest={},
            ))
        self.opener = build_opener(_NoRedirect, HTTPCookieProcessor(jar))


def _http_error_message(error: HTTPError) -> str:
    try:
        body = error.read(16_384)
    except OSError:
        body = b""
    return describe_failure(error.code, error.headers or {}, body)


def describe_failure(status, headers, body: bytes, *, browser: bool = False) -> str:
    headers = {key.lower(): value for key, value in headers.items()}
    location = headers.get("location", "")
    prefix = f"Wordstat {'Browser' if browser else 'Web'}: HTTP {status}."
    if status == 401 or (300 <= status < 400 and urlsplit(location).hostname == "passport.yandex.ru"):
        return f"{prefix} Требуется вход в Яндекс. Проверьте WORDSTAT_SESSION_ID."
    body = body[:16_384].lower()
    if b"invalid_signature" in body:
        if browser:
            return f"{prefix} Wordstat отклонил подпись браузера. Проверьте авторизацию в Яндексе."
        return f"{prefix} Wordstat отклонил подпись. Проверьте WORDSTAT_CRC."
    if b"captcha" in body or "captcha" in location.lower():
        return f"{prefix} В ответе есть признаки CAPTCHA. Проверьте Вордстат в браузере."
    if status == 429 or b"too many requests" in body or b"rate limit" in body:
        prefix += " Ограничение частоты запросов."
    elif status == 403:
        prefix += " Доступ запрещён. Причина отказа не определена."
    retry_after = headers.get("retry-after", "").strip()
    if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 10:
        prefix += f" Retry-After: {retry_after} с."
    return prefix


def validate_phrase(phrase: str) -> str:
    if not isinstance(phrase, str) or not 1 <= len(phrase.strip()) <= 400:
        raise ValueError("Фраза должна содержать от 1 до 400 символов.")
    return phrase.strip()


def get_wordstat_count(phrase: str, *, session: WordstatSession | None = None, browser: bool = False) -> int:
    phrase = validate_phrase(phrase)
    if session is None:
        if browser or use_browser():
            from .browser import browser_reader
            with browser_reader() as fetch:
                return fetch(phrase)
        session = WordstatSession()
    page_path = "/?" + urlencode({"pageType": "top-queries", "query": phrase})
    headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json",
        "Origin": SITE_URL,
        "Referer": SITE_URL + page_path,
    }
    body = {
        "params[parentUrl]": page_path,
        "params[searchValue]": phrase,
        **FILTERS,
        "crc": session.crc,
    }
    request = Request(TABLE_URL, data=urlencode(body).encode("ascii"),
                      headers=headers, method="POST")
    try:
        with session.opener.open(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        with error:
            raise RuntimeError(_http_error_message(error)) from None
    except (URLError, OSError):
        raise RuntimeError("Wordstat Web: ошибка сети или таймаут.") from None
    except (ValueError, UnicodeError):
        raise RuntimeError("Wordstat вернул не JSON. Проверьте вход/CAPTCHA в браузере и обновите WORDSTAT_SESSION_ID в .env.") from None

    return parse_count(payload)


def parse_count(payload, *, browser: bool = False) -> int:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("code") == "INVALID_SIGNATURE":
            if browser:
                raise RuntimeError("Wordstat отклонил подпись браузера. Проверьте авторизацию в Яндексе.")
            raise RuntimeError("Wordstat отклонил подпись. Обновите WORDSTAT_CRC и куки из одного запроса браузера.")
        payload = payload.get("response")
    if not isinstance(payload, dict) or not isinstance(payload.get("table"), dict):
        raise RuntimeError("Wordstat не вернул таблицу: проверьте сессию или изменение формата ответа.")
    if payload["table"].get("isQueryInvalid") is True:
        raise ValueError("Wordstat отклонил поисковую фразу.")
    count = payload.get("totalValue")
    if type(count) is not int or count < 0:
        raise RuntimeError("Wordstat не вернул корректный totalValue.")
    return count
