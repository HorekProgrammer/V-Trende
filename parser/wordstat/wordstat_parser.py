import json
from pathlib import Path
import os

from dotenv import dotenv_values
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
SITE_URL = "https://wordstat.yandex.ru"
TABLE_URL = f"{SITE_URL}/gate/wordstat/top-queries/build/"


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


def get_wordstat_count(phrase: str) -> int:
    if not isinstance(phrase, str) or not 1 <= len(phrase.strip()) <= 400:
        raise ValueError("Фраза должна содержать от 1 до 400 символов.")
    phrase = phrase.strip()
    settings = {**dotenv_values(ENV_FILE, encoding="utf-8-sig", interpolate=False), **os.environ}
    session_id = _cookie(settings, "WORDSTAT_SESSION_ID")
    browser_id = _cookie(settings, "WORDSTAT_COOKIE_I")
    crc = (settings.get("WORDSTAT_CRC") or "").strip()
    if not crc:
        raise ValueError("Укажите WORDSTAT_CRC из запроса браузера в .env или окружении.")
    page_path = "/?" + urlencode({"pageType": "top-queries", "query": phrase})
    headers = {
        "Cookie": f"Session_id={session_id}; i={browser_id}",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json",
        "Origin": SITE_URL,
        "Referer": SITE_URL + page_path,
    }
    body = {
        "params[parentUrl]": page_path,
        "params[searchValue]": phrase,
        "params[currentDevice]": "desktop,phone,tablet",
        "params[dbname]": "rus",
        "params[filters][region]": "225",
        "crc": crc,
    }
    request = Request(TABLE_URL, data=urlencode(body).encode("ascii"),
                      headers=headers, method="POST")
    try:
        with build_opener(_NoRedirect).open(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        status = error.code
        location = error.headers.get("Location", "") if error.headers else ""
        error.close()
        if status in {301, 302, 303, 307, 308} and urlsplit(location).hostname == "passport.yandex.ru":
            raise RuntimeError(
                f"Wordstat Web: HTTP {status}, перенаправление на вход в Яндекс. "
                "Обновите WORDSTAT_SESSION_ID в .env."
            ) from None
        raise RuntimeError(
            f"Wordstat Web: HTTP {status}. Откройте Wordstat в браузере, "
            "проверьте вход и обновите WORDSTAT_SESSION_ID в .env; при ограничении запросов повторите позже."
        ) from None
    except (URLError, OSError):
        raise RuntimeError("Wordstat Web: ошибка сети или таймаут.") from None
    except (ValueError, UnicodeError):
        raise RuntimeError("Wordstat вернул не JSON. Проверьте вход/CAPTCHA в браузере и обновите WORDSTAT_SESSION_ID в .env.") from None

    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("code") == "INVALID_SIGNATURE":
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
