import base64
import json
import math
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from threading import Lock
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from parser.common.covers import twitch_avatar_url
from parser.common.upload import _settings

from .avatars import fill_missing_avatars

from .channel_classifier import (
    classify_channels,
    fetch_page_markdown,
    is_person,
)

RANKING_URL = "https://twitchtracker.com/channels/ranking/russian"
PROFILE_URL = "https://twitchtracker.com/{channel}"
PAGE_SIZE = 50
MAX_CHANNELS = 150
HARDCODED_CHANNELS = (
    {"channel": "evelone2004", "slug": "evelone2004"},
)
PERIOD_DAYS = 7
CHANNEL_DELAY_SECONDS = 1.0
CHANNEL_WORKERS = 4
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_DELAY_SECONDS = 30
PACE_RECOVERY_SECONDS = 120
TRACKER_ACCESS_STATUSES = {401, 403, 429}
CACHE_DIR = Path(__file__).resolve().parents[2] / "data" / "cache" / "twitch"
MOSCOW_TZ = timezone(timedelta(hours=3))

_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "text/html",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

class TrackerHTTPError(RuntimeError):
    def __init__(self, status: int, context: str):
        super().__init__(f"TwitchTracker: HTTP {status} ({context}).")
        self.status = status


class ProfileLoginRequired(TrackerHTTPError):
    def __init__(self, context: str):
        super().__init__(401, f"{context}, проверьте сессию TWITCHTRACKER_COOKIE")


@dataclass
class ProxyPacing:
    interval: float = 0.0
    quota_interval: float = 0.0
    next_request: float = 0.0
    relax_at: float = 0.0


class TrackerProxyRoute:
    """Keep route-specific pacing and one provider-wide cooldown."""

    def __init__(self):
        self.primary = os.getenv("TWITCHTRACKER_PROXY", "").strip()
        self.backup = os.getenv("TWITCHTRACKER_PROXY_BACKUP", "").strip()
        preferred = os.getenv("TWITCHTRACKER_PREFERRED_PROXY", "").strip().lower() or "primary"
        if preferred == "backup":
            if not self.backup:
                raise ValueError("TwitchTracker: не задан TWITCHTRACKER_PROXY_BACKUP.")
            self.primary, self.backup = self.backup, self.primary
        elif preferred != "primary":
            raise ValueError("TWITCHTRACKER_PREFERRED_PROXY должен быть primary или backup.")
        self.active = self.primary
        self.lock = Lock()
        self.resume_at = 0.0
        self.backoff = 0
        self.pacing: dict[str, ProxyPacing] = {}

    def switch_to_backup(self, failed_proxy: str, reason: str) -> bool:
        with self.lock:
            if not self.backup or failed_proxy == self.backup:
                return False
            if self.active != self.backup:
                self.active = self.backup
                print(f"TwitchTracker: switching to backup proxy ({reason}).", flush=True)
            return True

    def wait(self) -> str:
        while True:
            with self.lock:
                proxy = self.active
                pace = self.pacing.setdefault(proxy, ProxyPacing())
                now = monotonic()
                delay = max(self.resume_at, pace.next_request) - now
                if delay <= 0:
                    if pace.interval and now >= pace.relax_at:
                        pace.interval = pace.interval / 2 if pace.interval > CHANNEL_DELAY_SECONDS else 0.0
                        pace.relax_at = now + PACE_RECOVERY_SECONDS
                    pace.next_request = now + max(pace.interval, pace.quota_interval)
                    return proxy
            sleep(delay)

    def observe_quota(self, proxy: str, headers):
        # A channel can cost two requests (profile and weekly statistics).
        # Space both across workers, and reserve room for in-flight requests.
        try:
            limit = int(headers.get("X-RateLimit-Limit"))
            remaining = int(headers.get("X-RateLimit-Remaining"))
        except (TypeError, ValueError):
            return
        if limit <= 0 or not 0 <= remaining < limit:
            return
        interval = CHANNEL_DELAY_SECONDS
        if remaining <= CHANNEL_WORKERS:
            interval *= 4
        elif remaining <= limit / 4:
            interval *= 2
        with self.lock:
            now = monotonic()
            pace = self.pacing.setdefault(proxy, ProxyPacing())
            if interval > pace.quota_interval:
                pace.next_request = max(pace.next_request, now + interval)
            pace.quota_interval = interval
            if remaining == 0:
                delay = max(RATE_LIMIT_DELAY_SECONDS, _retry_after_seconds(headers.get("Retry-After")))
                self.resume_at = max(self.resume_at, now + delay)

    def throttle(self, proxy: str, retry_after: str | None):
        delay = _retry_after_seconds(retry_after)
        with self.lock:
            now = monotonic()
            pace = self.pacing.setdefault(proxy, ProxyPacing())
            new_window = now >= self.resume_at
            if new_window:
                if now >= self.resume_at + PACE_RECOVERY_SECONDS:
                    self.backoff = 0
                self.resume_at = now + RATE_LIMIT_DELAY_SECONDS * (2 ** min(self.backoff, 2))
                self.backoff += 1
            if new_window or not pace.interval:
                pace.interval = min(max(pace.interval * 2, 2 * CHANNEL_DELAY_SECONDS),
                                    4 * CHANNEL_DELAY_SECONDS)
            self.resume_at = max(self.resume_at, now + delay)
            pace.relax_at = self.resume_at + PACE_RECOVERY_SECONDS


def _retry_after_seconds(header: str | None) -> float:
    if not header:
        return 0.0
    try:
        delay = float(header)
    except ValueError:
        try:
            delay = parsedate_to_datetime(header).timestamp() - time()
        except (ValueError, OverflowError, OSError):
            return 0.0
    return max(0.0, delay) if math.isfinite(delay) else 0.0


class ChannelRequests:
    """Share fragment metadata and measurements across channel workers."""

    def __init__(self, route: TrackerProxyRoute | None = None):
        self.route = route if route is not None else TrackerProxyRoute()
        self._cookie = (_settings().get("TWITCHTRACKER_COOKIE") or "").strip()
        if self._cookie and (
            "=" not in self._cookie or not self._cookie.isascii() or not self._cookie.isprintable()
        ):
            raise RuntimeError("TwitchTracker: неверный формат TWITCHTRACKER_COOKIE.")
        self.lock = Lock()
        self.fragments = {}
        self.timings = {}

    def record(self, stage: str, elapsed: float):
        with self.lock:
            count, seconds = self.timings.get(stage, (0, 0.0))
            self.timings[stage] = (count + 1, seconds + elapsed)

    def read(self, request: Request, timeout: float, context: str, stage: str) -> str:
        target = urlparse(request.full_url)
        if self._cookie and target.scheme == "https" and target.netloc.lower() == "twitchtracker.com":
            # Keep the authenticated session on the original HTTPS request only.
            request.add_unredirected_header("Cookie", self._cookie)
        started = monotonic()
        try:
            return _read(request, timeout, context, rate_limit_retries=0, channel_requests=self)
        except TrackerHTTPError as error:
            if stage == "profile" and error.status == 401:
                raise ProfileLoginRequired(context) from None
            raise
        finally:
            self.record(stage, monotonic() - started)


class _RankingParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_table = False
        self.in_body = False
        self.row = None
        self.cell = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "table" and attributes.get("id") == "channels":
            self.in_table = True
        elif self.in_table and tag == "tbody":
            self.in_body = True
        elif self.in_body and tag == "tr":
            self.row = []
        elif self.row is not None and tag == "td":
            self.cell = {"text": [], "href": None, "img": None}
        elif self.cell is not None and tag == "a" and self.cell["href"] is None:
            self.cell["href"] = attributes.get("href")
        elif self.cell is not None and tag == "img" and self.cell["img"] is None:
            for name in ("data-src", "data-original", "data-lazy-src", "src"):
                if twitch_avatar_url(attributes.get(name)):
                    self.cell["img"] = attributes.get(name)
                    break

    def handle_data(self, data):
        if self.cell is not None:
            self.cell["text"].append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None and self.row is not None:
            self.cell["text"] = " ".join("".join(self.cell["text"]).split())
            self.row.append(self.cell)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None
        elif tag == "tbody" and self.in_body:
            self.in_body = False
        elif tag == "table" and self.in_table:
            self.in_table = False


def _integer(value: str) -> int:
    if not re.fullmatch(r"\+?[\d\s,]+", value):
        raise ValueError
    return int(value.lstrip("+").replace(" ", "").replace(",", ""))


def _followers(value: str) -> int:
    """Parse the ranking follower count, which TwitchTracker may leave unknown."""
    return 0 if value.strip() == "--" else _integer(value)


def _parse_ranking_entries(html: str, *, expected_start: int | None = None) -> list[dict]:
    parser = _RankingParser()
    parser.feed(html)
    result = []
    try:
        for cells in parser.rows:
            if not cells or not re.fullmatch(r"#\d+", cells[0]["text"]):
                continue
            if len(cells) != 11:
                raise ValueError
            position = _integer(cells[0]["text"].removeprefix("#"))
            channel = cells[2]["text"]
            href = cells[2]["href"]
            slug_match = re.fullmatch(r"/([A-Za-z0-9_]+)", href or "")
            if not channel or slug_match is None:
                raise ValueError
            result.append({
                "position": position,
                "channel": channel,
                "total_followers": _followers(cells[9]["text"]),
                "_slug": slug_match.group(1),
                "_cover": twitch_avatar_url(cells[1]["img"] or cells[2]["img"]),
            })
    except (TypeError, ValueError):
        raise RuntimeError(
            "TwitchTracker: некорректная строка рейтинга; возможно, формат сайта изменился."
        ) from None

    if not result:
        raise RuntimeError("TwitchTracker: таблица рейтинга не найдена.")
    start = expected_start if expected_start is not None else result[0]["position"]
    positions = [entry["position"] for entry in result]
    if positions != list(range(start, start + len(result))):
        raise RuntimeError("TwitchTracker: позиции рейтинга идут не по порядку.")
    return result


def parse_ranking_html(html: str, *, expected_start: int | None = None) -> list[dict]:
    return [
        {"channel": entry["channel"], "total_followers": entry["total_followers"]}
        for entry in _parse_ranking_entries(html, expected_start=expected_start)
    ]


def parse_ranking_positions_html(html: str, *, expected_start: int | None = None) -> list[dict]:
    """Позиции каналов в рейтинге без статистики: для сохранения в базу."""
    return [
        {"position": entry["position"], "channel": entry["channel"], "slug": entry["_slug"],
         "cover_url": entry["_cover"]}
        for entry in _parse_ranking_entries(html, expected_start=expected_start)
    ]


_JTVNW_IMAGE_RE = re.compile(r"https://static-cdn\.jtvnw\.net/jtv_user_pictures/[^\s)\]\"'|]+")


def parse_ranking_markdown(markdown: str, *, expected_start: int | None = None) -> list[dict]:
    result = []
    for match in re.finditer(r"(?m)^#(\d+)\s*\|\s*([A-Za-z0-9_]+)\s*\|.*$", markdown):
        avatar = _JTVNW_IMAGE_RE.search(match.group(0))
        result.append({
            "position": int(match.group(1)),
            "channel": match.group(2),
            "total_followers": 0,
            "_slug": match.group(2).lower(),
            "_cover": twitch_avatar_url(avatar.group(0)) if avatar else None,
        })
    if not result:
        raise RuntimeError("DeepSeek Fetch: TwitchTracker ranking table was not found.")
    start = expected_start if expected_start is not None else result[0]["position"]
    positions = [entry["position"] for entry in result]
    if positions != list(range(start, start + len(result))):
        raise RuntimeError("DeepSeek Fetch: TwitchTracker ranking positions are not sequential.")
    return result


def _page_url(page: int) -> str:
    return RANKING_URL if page == 1 else f"{RANKING_URL}?{urlencode({'page': page})}"


def _read(
    request: Request,
    timeout: float,
    context: str,
    *,
    rate_limit_retries: int = RATE_LIMIT_RETRIES,
    channel_requests: ChannelRequests | None = None,
    route: TrackerProxyRoute | None = None,
) -> str:
    if channel_requests is not None:
        route = channel_requests.route
    if route is None:
        route = TrackerProxyRoute()
    is_tracker = urlparse(request.full_url).hostname == "twitchtracker.com"
    attempt = 0
    while True:
        waiting_since = monotonic()
        proxy = route.wait() if is_tracker else ""
        waited = monotonic() - waiting_since
        if channel_requests is not None and waited >= 0.01:
            channel_requests.record("cooldown_wait", waited)
        try:
            if proxy:
                # ProxyHandler mutates the tunnel destination and authorization on the request.
                response_context = build_opener(
                    ProxyHandler({"http": proxy, "https": proxy})
                ).open(deepcopy(request), timeout=timeout)
            else:
                response_context = urlopen(request, timeout=timeout)
            with response_context as response:
                if is_tracker:
                    route.observe_quota(proxy, response.headers)
                return response.read().decode("utf-8")
        except HTTPError as error:
            status = error.code
            retry_after = error.headers.get("Retry-After") if error.headers else None
            error.close()
            if status == 429:
                if is_tracker:
                    route.throttle(proxy, retry_after)
                if channel_requests is not None:
                    channel_requests.record("http_429", 0.0)
                if attempt < rate_limit_retries:
                    if not is_tracker:
                        sleep(max(_retry_after_seconds(retry_after), RATE_LIMIT_DELAY_SECONDS * (2 ** attempt)))
                    attempt += 1
                    continue
            elif is_tracker and status == 407 and route.switch_to_backup(proxy, "HTTP 407"):
                continue
            raise TrackerHTTPError(status, context) from None
        except (URLError, OSError) as error:
            # urllib can report a rejected CONNECT as a transport exception.
            if tunnel := re.match(r"Tunnel connection failed: (\d{3})", str(getattr(error, "reason", error))):
                status = int(tunnel[1])
                if status in TRACKER_ACCESS_STATUSES:
                    if is_tracker and status == 429:
                        route.throttle(proxy, None)
                    raise TrackerHTTPError(status, context) from None
            if is_tracker and route.switch_to_backup(proxy, "network failure"):
                continue
            raise RuntimeError(f"TwitchTracker: ошибка сети или таймаут ({context}).") from None
        except UnicodeError:
            raise RuntimeError(f"TwitchTracker: некорректная кодировка страницы ({context}).") from None


def _fetch_ranking_page(page: int, timeout: float, route: TrackerProxyRoute | None = None) -> list[dict]:
    route = route if route is not None else TrackerProxyRoute()
    request = Request(_page_url(page), headers=_HEADERS)
    expected_start = (page - 1) * PAGE_SIZE + 1
    try:
        html = _read(request, timeout, f"страница рейтинга {page}", route=route)
    except RuntimeError as error:
        if (isinstance(error, TrackerHTTPError) and error.status in TRACKER_ACCESS_STATUSES) or not route.active:
            raise
        markdown = fetch_page_markdown(request.full_url, timeout=timeout)
        return parse_ranking_markdown(markdown, expected_start=expected_start)
    return _parse_ranking_entries(html, expected_start=expected_start)


def _decode_ecs(html: str) -> dict:
    match = re.search(r'<meta\s+id=["\']ecs["\']\s+content=["\']([^"\']+)', html)
    if match is None:
        raise ValueError
    encoded = unescape(match.group(1)).split("!")
    if len(encoded) < 2:
        raise ValueError

    decoded = []
    for part in encoded:
        part = part.replace("#", "W")
        part += "=" * (-len(part) % 4)
        decoded.append(json.loads(base64.b64decode(part, validate=True).decode("utf-8")))
    keys = decoded.pop()
    if not isinstance(keys, list) or len(keys) != len(decoded):
        raise ValueError
    return dict(zip(keys, decoded))


def _number(value) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError
    if not math.isfinite(value):
        raise ValueError
    return value


def _whole_number(value) -> int:
    value = _number(value)
    if not float(value).is_integer():
        raise ValueError
    return int(value)


def parse_weekly_stats_html(html: str) -> dict:
    try:
        current = _decode_ecs(html)["performance"]["week"]["curr"]
        metric_names = (
            "duration",
            "avg_viewers",
            "max_viewers",
            "man_hours",
            "followers",
            "followers_hour",
        )
        if all(current[name] is None for name in metric_names):
            return {
                "hours_streamed": 0.0,
                "average_viewers": 0,
                "peak_viewers": 0,
                "hours_watched": 0,
                "followers_gained": 0,
                "followers_per_hour": 0.0,
            }
        values = {
            "hours_streamed": round(_number(current["duration"]) / 60, 1),
            "average_viewers": _whole_number(current["avg_viewers"]),
            "peak_viewers": _whole_number(current["max_viewers"]),
            "hours_watched": _whole_number(current["man_hours"]),
            "followers_gained": _whole_number(current["followers"]),
            "followers_per_hour": _number(current["followers_hour"]),
        }
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeError):
        raise RuntimeError(
            "TwitchTracker: недельная статистика не найдена; возможно, формат сайта изменился."
        ) from None
    return values


def _markdown_number(markdown: str, label: str) -> int | float:
    match = re.search(
        rf"(?m)^(?:#\d+\s+)?([+-]?[\d,.]+(?:[KMB])?)\s*\n\n{re.escape(label)}\s*$",
        markdown,
    )
    if match is None:
        raise ValueError
    raw = match.group(1).replace(",", "")
    multiplier = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get(raw[-1:], 1)
    if multiplier != 1:
        raw = raw[:-1]
    value = float(raw) * multiplier
    return int(value) if value.is_integer() else value


def parse_weekly_stats_markdown(markdown: str) -> dict:
    try:
        hours_streamed = float(_markdown_number(markdown, "Hours streamed"))
        average_viewers = int(_markdown_number(markdown, "Average viewers"))
        peak_viewers = int(_markdown_number(markdown, "Peak viewers"))
        followers_gained = int(_markdown_number(markdown, "Followers gained"))
    except (TypeError, ValueError, OverflowError):
        if "No streams for selected period" in markdown:
            return {
                "hours_streamed": 0.0,
                "average_viewers": 0,
                "peak_viewers": 0,
                "hours_watched": 0,
                "followers_gained": 0,
                "followers_per_hour": 0.0,
            }
        raise RuntimeError(
            "DeepSeek Fetch: weekly TwitchTracker channel statistics were not found."
        ) from None

    try:
        hours_watched = int(_markdown_number(markdown, "Hours watched"))
    except (TypeError, ValueError, OverflowError):
        hours_watched = round(hours_streamed * average_viewers)
    try:
        followers_per_hour = float(_markdown_number(markdown, "Followers / hour"))
    except (TypeError, ValueError, OverflowError):
        followers_per_hour = round(followers_gained / hours_streamed, 3) if hours_streamed else 0.0

    result = {
        "hours_streamed": hours_streamed,
        "average_viewers": average_viewers,
        "peak_viewers": peak_viewers,
        "hours_watched": hours_watched,
        "followers_gained": followers_gained,
        "followers_per_hour": followers_per_hour,
    }
    try:
        result["total_followers"] = int(_markdown_number(markdown, "Total followers"))
    except (TypeError, ValueError, OverflowError):
        pass
    return result


def _channel_bootstrap(html: str, slug: str) -> tuple[int, str]:
    channel_id_match = re.search(r"window\.channel\s*=\s*\{.*?\bid\s*:\s*(\d+)", html, re.DOTALL)
    try:
        channel_id = int(channel_id_match.group(1))
        fragments_url = _decode_ecs(html)["fragments"]
        parsed = urlparse(fragments_url)
    except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeError):
        raise RuntimeError(f"TwitchTracker: данные канала {slug} не найдены.") from None

    expected_path = f"/{slug.lower()}/fragments"
    if (
        parsed.scheme != "https"
        or parsed.hostname != "twitchtracker.com"
        or parsed.path.lower() != expected_path
        or not parsed.query
    ):
        raise RuntimeError(f"TwitchTracker: некорректный адрес статистики канала {slug}.")
    return channel_id, fragments_url


def _fetch_fragment(slug: str, channel_id: int, fragments_url: str, timeout: float,
                    requests: ChannelRequests) -> dict:
    profile_url = PROFILE_URL.format(channel=quote(slug))
    body = urlencode({"id": channel_id}).encode("ascii")
    fragments_request = Request(
        fragments_url,
        data=body,
        headers={
            **_HEADERS,
            "Referer": profile_url,
            "X-Requested-With": "XMLHttpRequest",
        },
        method="POST",
    )
    fragments_html = requests.read(fragments_request, timeout, f"статистика канала {slug}", "fragments")
    try:
        return parse_weekly_stats_html(fragments_html)
    except RuntimeError as error:
        raise RuntimeError(f"{error} Канал: {slug}.") from None


def _fragment_expiry(url: str) -> int:
    try:
        return int(parse_qs(urlparse(url).query)["expires"][0])
    except (KeyError, ValueError):
        return 0


def _fetch_channel_stats_from_tracker(slug: str, timeout: float, requests: ChannelRequests) -> dict:
    cached = requests.fragments.get(slug)
    if cached and _fragment_expiry(cached[1]) > time() + 5:
        try:
            stats = _fetch_fragment(slug, *cached, timeout, requests)
            requests.record("profile_skipped", 0.0)
            return stats
        except TrackerHTTPError as error:
            if error.status not in {400, 401, 403, 404, 410, 422}:
                raise
            # The signature can be rejected before its advertised expiry.

    requests.fragments.pop(slug, None)
    profile_url = PROFILE_URL.format(channel=quote(slug))
    profile_request = Request(profile_url, headers={**_HEADERS, "Referer": RANKING_URL})
    profile_html = requests.read(profile_request, timeout, f"канал {slug}", "profile")
    try:
        return parse_weekly_stats_html(profile_html)
    except RuntimeError:
        channel_id, fragments_url = _channel_bootstrap(profile_html, slug)
    requests.fragments[slug] = (channel_id, fragments_url)
    return _fetch_fragment(slug, channel_id, fragments_url, timeout, requests)


def _fetch_channel_stats(slug: str, timeout: float, requests: ChannelRequests | None = None) -> dict:
    requests = requests if requests is not None else ChannelRequests()
    profile_url = PROFILE_URL.format(channel=quote(slug))
    try:
        return _fetch_channel_stats_from_tracker(slug, timeout, requests)
    except RuntimeError as tracker_error:
        if isinstance(tracker_error, TrackerHTTPError) and tracker_error.status in TRACKER_ACCESS_STATUSES:
            raise
        started = monotonic()
        try:
            markdown = fetch_page_markdown(profile_url, timeout=timeout)
            return parse_weekly_stats_markdown(markdown)
        except RuntimeError as fallback_error:
            raise RuntimeError(f"{tracker_error} Резервный источник: {fallback_error} Канал: {slug}.") from None
        finally:
            requests.record("fallback", monotonic() - started)


def _validate_arguments(limit, timeout) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_CHANNELS:
        raise ValueError(f"limit должен быть целым числом от 1 до {MAX_CHANNELS}.")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout должен быть положительным конечным числом.")


def _fetch_ranking(limit: int, timeout: float, route: TrackerProxyRoute | None = None) -> list[dict]:
    route = route if route is not None else TrackerProxyRoute()
    ranking = []
    for page in range(1, math.ceil(limit / PAGE_SIZE) + 1):
        entries = _fetch_ranking_page(page, timeout, route)
        if len(entries) != PAGE_SIZE:
            raise RuntimeError("TwitchTracker: страница рейтинга загружена не полностью.")
        ranking.extend(entries)
    return ranking[:limit]


def _fetch_candidates(limit: int, timeout: float, route: TrackerProxyRoute | None = None) -> list[dict]:
    result = _fetch_ranking(limit, timeout, route)
    if limit != MAX_CHANNELS:
        return result
    known = {entry["_slug"].lower() for entry in result}
    for channel in HARDCODED_CHANNELS:
        slug = channel["slug"].lower()
        if slug in known:
            continue
        result.append({
            "position": len(result) + 1,
            "channel": channel["channel"],
            "total_followers": 0,
            "_slug": slug,
            "_cover": None,
        })
        known.add(slug)
    return result


def _fetch_personal_candidates(limit: int, timeout: float, route: TrackerProxyRoute | None = None) -> list[dict]:
    candidates = _fetch_candidates(limit, timeout, route)
    classifications = classify_channels(candidates, timeout=timeout)
    result = []
    for entry in candidates:
        classification = classifications.get(entry["_slug"].lower())
        if classification is None:
            raise RuntimeError(f'DeepSeek did not return a classification for {entry["_slug"]}.')
        if is_person(classification):
            result.append(entry)
    return result


def get_russian_twitch_positions(limit: int = MAX_CHANNELS, *, timeout: float = 30) -> list[dict]:
    """Только позиции каналов в рейтинге — без запросов статистики каждого канала."""
    _validate_arguments(limit, timeout)
    return [
        {"position": entry["position"], "channel": entry["channel"], "slug": entry["_slug"],
         "cover_url": entry.get("_cover")}
        for entry in _fetch_personal_candidates(limit, timeout)
    ]


def _weekly_cache_path() -> Path:
    today = datetime.now(MOSCOW_TZ).date()
    week = today - timedelta(days=today.weekday())
    return CACHE_DIR / f"{week.isoformat()}.json"


def _load_stats_cache(path: Path) -> dict[str, dict]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_stats_cache(path: Path, cache: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _collect_missing_channels(missing, timeout, stats_by_slug, cache_path, cache, route):
    requests = ChannelRequests(route)
    total = len(stats_by_slug) + len(missing)
    if cache_path is not None:
        print(f"[twitch] прогресс: {len(stats_by_slug)}/{total}", flush=True)
    started = False
    start_time = monotonic()
    try:
        with ThreadPoolExecutor(max_workers=CHANNEL_WORKERS) as executor:
            for retry in (False, True):
                errors = {}
                for offset in range(0, len(missing), CHANNEL_WORKERS):
                    futures = {}
                    login_errors = []
                    for slug in missing[offset:offset + CHANNEL_WORKERS]:
                        if started:
                            sleep(CHANNEL_DELAY_SECONDS)
                        future = executor.submit(_fetch_channel_stats, slug, timeout, requests)
                        futures[future] = slug
                        started = True
                    for future in as_completed(futures):
                        slug = futures[future]
                        try:
                            stats = future.result()
                        except RuntimeError as error:
                            errors[slug] = error
                            if isinstance(error, ProfileLoginRequired):
                                login_errors.append(error)
                            continue
                        stats_by_slug[slug] = stats
                        if cache_path is not None:
                            cache[slug] = stats
                            _save_stats_cache(cache_path, cache)
                            print(f"[twitch] прогресс: {len(stats_by_slug)}/{total}", flush=True)
                    # Drain the batch before stopping so completed results survive a session expiry.
                    if len(login_errors) == len(futures):
                        raise login_errors[0]
                if not errors:
                    return
                missing = [slug for slug in missing if slug in errors]
                if not retry:
                    print(f"TwitchTracker: retrying {len(missing)} channels after first pass.", flush=True)
        first = missing[0]
        raise RuntimeError(f"TwitchTracker: {len(missing)} channels incomplete. {first}: {errors[first]}") from None
    finally:
        timings = ", ".join(
            f"{stage}={count}/{seconds:.1f}s" for stage, (count, seconds) in sorted(requests.timings.items())
        )
        print(f"TwitchTracker: channel collection {monotonic() - start_time:.1f}s "
              f"(counts/cumulative worker time: {timings or 'no requests'})", flush=True)


def get_russian_twitch_ranking(
    limit: int = MAX_CHANNELS,
    *,
    timeout: float = 30,
    cache_path: Path | None = None,
) -> list[dict]:
    _validate_arguments(limit, timeout)
    route = TrackerProxyRoute()
    ranking = _fetch_personal_candidates(limit, timeout, route)
    cache = _load_stats_cache(cache_path) if cache_path is not None else {}

    stats_by_slug = {}
    missing = []
    for entry in ranking:
        slug = entry["_slug"]
        stats = cache.get(slug)
        required = {
            "hours_streamed", "average_viewers", "peak_viewers", "hours_watched",
            "followers_gained", "followers_per_hour",
        }
        if not isinstance(stats, dict) or not required.issubset(stats):
            stats = None
        if stats is None:
            missing.append(slug)
        else:
            stats_by_slug[slug] = stats

    if missing:
        _collect_missing_channels(missing, timeout, stats_by_slug, cache_path, cache, route)

    result = []
    for entry in ranking:
        slug = entry["_slug"]
        stats = stats_by_slug[slug]
        result.append({
            "position": len(result) + 1,
            "channel": entry["channel"],
            "slug": slug,
            "total_followers": entry["total_followers"],
            "cover_url": entry.get("_cover"),
            **stats,
        })
    return result


def get_cached_russian_twitch_ranking(limit: int = MAX_CHANNELS, *, timeout: float = 30) -> list[dict]:
    """Полный недельный рейтинг с поканальным возобновлением после сетевого сбоя."""
    ranking = get_russian_twitch_ranking(limit, timeout=timeout, cache_path=_weekly_cache_path())
    fill_missing_avatars(ranking, timeout=timeout)
    return ranking
