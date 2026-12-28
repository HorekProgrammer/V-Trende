"""Telegram reports for the scheduled parser jobs."""

import json
import re
import sys
from datetime import date
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from parser.common.charts import CHARTS
from parser.common.upload import _settings


NAMES = {
    "vk": "ВКонтакте", "zvuk": "Звук", "kion": "KION", "twitch": "TwitchTracker",
    "whatstat": "Whatstat", "wordstat": "Wordstat",
    "wordstat_content": "Wordstat · треки, фильмы, игры",
    "wordstat_streamers": "Wordstat · стримеры",
}


def _name(key):
    return NAMES.get(key) or CHARTS[key].name


def _reason(text):
    """Keep arbitrary provider responses and credentials out of Telegram."""
    lower = text.lower()
    if "captcha" in lower or "капч" in lower:
        return "сервис запросил CAPTCHA"
    if code := re.search(r"\bHTTP\s+([1-5]\d{2})\b", text, re.I):
        return f"сервис вернул HTTP {code[1]}"
    if any(fragment in lower for fragment in ("сессия", "сессию", "авторизац", "cookie", "креденциал")):
        return "проверьте авторизацию"
    if any(fragment in lower for fragment in ("таймаут", "timeout", "ошибка сети")):
        return "ошибка сети или таймаут"
    if any(fragment in lower for fragment in ("structure", "позици", "не вернул", "структур", "invalid count",
                                              "неполный", "отклонил часть")):
        return "сервис вернул неполные или некорректные данные"
    return "подробности в журнале планировщика"


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token, chat_id, proxy):
        self._url = f"https://api.telegram.org/bot{token}/"
        self.chat_id = chat_id
        self._proxy = proxy

    @classmethod
    def configured(cls):
        settings = _settings()
        token = (settings.get("TELEGRAM_BOT_TOKEN") or "").strip()
        chat = (settings.get("TELEGRAM_CHAT_ID") or "").strip()
        if not token and not chat:
            return None
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?\d+", chat):
            raise TelegramError("Проверьте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID.")
        proxy_key = (settings.get("TELEGRAM_PROXY_SOURCE") or "").strip()
        if proxy_key not in {"", "VK_PROXY", "TWITCHTRACKER_PROXY", "TWITCHTRACKER_PROXY_BACKUP"}:
            raise TelegramError("Неизвестный TELEGRAM_PROXY_SOURCE.")
        proxy = (settings.get(proxy_key) or "").strip()
        if proxy_key and not proxy:
            raise TelegramError("Выбранный прокси Telegram не задан.")
        return cls(token, int(chat), proxy)

    def call(self, method, **fields):
        proxies = {"https": self._proxy} if self._proxy else {}
        request = Request(self._url + method, data=json.dumps(fields).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
        try:
            with build_opener(ProxyHandler(proxies)).open(request, timeout=40) as response:
                body = json.load(response)
            if not body["ok"]:
                raise TelegramError(f"{method}: API отклонил запрос")
            return body["result"]
        except HTTPError as error:
            status = error.code
            error.close()
            raise TelegramError(f"{method}: HTTP {status}") from None
        except (URLError, OSError, ValueError, KeyError) as error:
            raise TelegramError(f"{method}: {type(error).__name__}") from None


def _button(week):
    return {"inline_keyboard": [[{"text": "Обновить статус", "callback_data": f"parsers:{week}"}]]}


def send_health(results):
    lines = ["✅ Все парсеры прошли проверку" if all(ok for _, ok, _, _ in results)
             else "❌ Есть сбои в проверке парсеров"]
    for key, ok, detail, error in results:
        suffix = f" · {detail}" if re.fullmatch(r"\d+ из \d+", detail) else ""
        status = "✅" if ok else "❌"
        reason = f" · {_reason(error)}" if error else ""
        lines.append(f"{status} {_name(key)}{suffix}{reason}")
    try:
        if bot := Telegram.configured():
            message = bot.call("sendMessage", chat_id=bot.chat_id, text="\n".join(lines))
            print(f"Telegram: отчёт отправлен (message_id {int(message['message_id'])}).",
                  file=sys.stderr, flush=True)
    except TelegramError as error:
        print(f"Telegram: {error}", file=sys.stderr, flush=True)


def announce(week, log_dir):
    try:
        if not (bot := Telegram.configured()):
            return
        marker = log_dir / f"telegram-prepare-{week}"
        if marker.exists():
            return
        sent = bot.call("sendMessage", chat_id=bot.chat_id, text=f"▶ Начался сбор чартов за неделю с {week:%d.%m}",
                        reply_markup=_button(week))
        marker.write_text(str(sent["message_id"]), encoding="ascii")
    except (TelegramError, OSError, KeyError) as error:
        print(f"Telegram: {error}", file=sys.stderr, flush=True)


def render_progress(week):
    from parser.weekly_status import chart_states, latest_prepare, twitch_saved_channels, wordstat_progress

    run = latest_prepare()
    if not run or run.week != week:
        return f"Статус сбора за неделю с {week:%d.%m} больше не доступен."
    states = chart_states(week)
    stages, counts = {}, {}
    for name, value in run.stages:
        if value.startswith("прогресс"):
            counts[name] = value.split()[-1]
        else:
            stages[name] = value
    for key in ("wordstat_content", "wordstat_streamers"):
        counts.pop(key, None)
    counts.update({key: f"{saved}/{total}" for key, (saved, total) in wordstat_progress(week).items()})
    if states.get("twitch", (None, None))[0] == "success" or stages.get("twitch") == "OK":
        saved = twitch_saved_channels(week)
        if saved:
            counts["twitch"] = f"{saved}/{saved}"
    errors = dict(run.errors)
    title = {None: "▶ Сбор идёт", 0: "✅ Сбор завершён"}.get(run.code, "❌ Сбор завершился с ошибкой")
    lines = [f"{title} · неделя с {week:%d.%m}"]
    for key in (*CHARTS, "whatstat", "wordstat_content", "wordstat_streamers"):
        db_status, db_error = states.get(key, ("missing", None))
        stage = stages.get(key)
        if db_status == "success" or stage == "OK":
            status = "✅"
        elif db_status == "failed" or stage == "ОШИБКА":
            status = "❌"
        elif stage == "запуск…" and run.code is None:
            status = "⏳"
        else:
            status = "▫️"
        progress = f" · {counts[key]}" if key in counts else ""
        reason = f" · {_reason(errors.get(key) or db_error or '')}" if status == "❌" else ""
        lines.append(f"{status} {_name(key)}{progress}{reason}")
    return "\n".join(lines)


def _handle_callback(bot, callback):
    from parser.scheduler import LOG_DIR

    message = callback.get("message", {})
    if message.get("chat", {}).get("id") != bot.chat_id:
        return
    data = callback.get("data", "")
    if not re.fullmatch(r"parsers:\d{4}-\d{2}-\d{2}", data):
        return
    bot.call("answerCallbackQuery", callback_query_id=callback["id"])
    week = date.fromisoformat(data.removeprefix("parsers:"))
    marker = LOG_DIR / f"telegram-prepare-{week}"
    if not marker.is_file() or marker.read_text(encoding="ascii") != str(message["message_id"]):
        return
    text = render_progress(week)
    if text != message.get("text"):
        bot.call("editMessageText", chat_id=bot.chat_id, message_id=message["message_id"],
                 text=text, reply_markup=_button(week))


def main():
    try:
        bot = Telegram.configured()
    except TelegramError as error:
        print(f"Telegram: {error}", file=sys.stderr, flush=True)
        return 1
    if bot is None:
        return 0
    offset = 0
    while True:
        try:
            updates = bot.call("getUpdates", offset=offset, allowed_updates=["callback_query"], timeout=25)
            for update in updates:
                offset = update["update_id"] + 1
                if callback := update.get("callback_query"):
                    try:
                        _handle_callback(bot, callback)
                    except Exception as error:
                        print(f"Telegram callback: {type(error).__name__}", file=sys.stderr, flush=True)
        except TelegramError as error:
            print(f"Telegram: {error}", file=sys.stderr, flush=True)
            sleep(10)


if __name__ == "__main__":
    sys.exit(main())
