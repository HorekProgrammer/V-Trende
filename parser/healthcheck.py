"""Fast, read-only checks for every external weekly data source.

Unlike ``parser.run_all``, this module requests only the smallest useful sample,
does not save chart data and does not populate the Twitch weekly cache.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from contextlib import nullcontext
from time import monotonic


EXTRA_CHECKS = ("whatstat", "wordstat")
WORDSTAT_PHRASES = (
    "В чарте", "музыка", "КиноПоиск", "Steam", "VK Музыка", "Твич", "Звук", "KION", "Shazam",
    "Apple Music", "Яндекс Музыка", "Epic Games", "Дота 2", "Minecraft", "Counter-Strike 2",
    "StRoGo", "buster", "Nix", "MACAN", "ICEGERGERT", "Кино", "сериалы", "кинотеатр", "видеоигры", "стримеры",
)


class SeriesFailure(RuntimeError):
    def __init__(self, count, size, error):
        self.progress = f"{count} из {size}"
        super().__init__(f"{self.progress}. {error}")


def _validate_chart_sample(key: str, chart, items: object) -> str:
    if not isinstance(items, list) or not items:
        raise RuntimeError("source returned no positions")
    item = items[0]
    if not isinstance(item, dict):
        raise RuntimeError("the first position is not an object")
    entry = chart.to_entry(item)
    if not isinstance(entry.get("position"), int) or entry["position"] < 1:
        raise RuntimeError("position is missing or invalid")
    if not str(entry.get("title") or "").strip():
        raise RuntimeError("title is missing")
    if not str(entry.get("match_key") or "").strip():
        raise RuntimeError("match_key is missing")
    return f"structure OK, sample: {entry['title']}"


def _check_chart(key: str, chart) -> str:
    if key == "twitch":
        # A single complete channel checks both the ranking and weekly-stat pages,
        # while deliberately bypassing the persistent production cache.
        from parser.twitch import get_russian_twitch_ranking

        items = get_russian_twitch_ranking(1, cache_path=None)
    else:
        items = chart.fetch(1)
    return _validate_chart_sample(key, chart, items)


def _check_whatstat() -> str:
    from parser.whatstat_categories import get_whatstat_categories

    rows = get_whatstat_categories(pages=1)
    first = rows[0]
    required = {"position", "title", "average_viewers", "category_id", "url"}
    if not required.issubset(first):
        raise RuntimeError("category table structure has changed")
    return f"structure OK, {len(rows)} categories on page 1"


def _check_wordstat() -> str:
    from parser.wordstat import get_wordstat_count

    count = get_wordstat_count("В чарте")
    if type(count) is not int or count < 0:
        raise RuntimeError("API returned an invalid count")
    return f"authorization and response structure OK, count: {count}"


def _check_wordstat_series(size: int) -> str:
    from parser.wordstat_batch import collect, use_browser
    from parser.wordstat.browser import browser_reader

    phrases = [{"query": phrase} for phrase in WORDSTAT_PHRASES[:size]]
    rows = []
    try:
        with browser_reader() if use_browser() else nullcontext() as fetch:
            rows, stopped = collect(phrases, fetch=fetch, network_retries=0, log=lambda _: None)
    except Exception as error:
        raise SeriesFailure(len(rows), size, error) from None
    if stopped or len(rows) != size:
        raise SeriesFailure(len(rows), size, stopped or "Wordstat отклонил часть запросов")
    return f"{size} из {size}"


def _check_twitch_series(size: int, chart) -> str:
    from parser.twitch import twitch_parser as twitch

    route = twitch.TrackerProxyRoute()
    stats = {}
    try:
        channels = twitch._fetch_ranking(size, 30, route)
        requests = twitch.ChannelRequests(route)
        for channel in channels:
            slug = channel["_slug"]
            values = twitch._fetch_channel_stats_from_tracker(slug, 30, requests)
            _validate_chart_sample("twitch", chart, [{
                **channel, **values, "slug": slug, "cover_url": channel.get("_cover"),
            }])
            stats[slug] = values
            if len(stats) < size:
                twitch.sleep(twitch.CHANNEL_DELAY_SECONDS)
        if len(stats) != size:
            raise RuntimeError("TwitchTracker вернул неполный список каналов")
    except Exception as error:
        raise SeriesFailure(len(stats), size, error) from None
    return f"{size} из {size}"


def main(argv: list[str] | None = None, *, report=None) -> int:
    # Health checks must not open or reset production circuit breakers.
    temporary = tempfile.TemporaryDirectory(prefix="v-charte-healthcheck-")
    previous_state_file = os.environ.get("CIRCUIT_BREAKER_STATE_FILE")
    os.environ["CIRCUIT_BREAKER_STATE_FILE"] = os.path.join(temporary.name, "circuits.json")

    from parser.common.charts import CHARTS
    from parser.scheduler import _virtual_display

    names = [*CHARTS, *EXTRA_CHECKS]
    cli = argparse.ArgumentParser(description="Fast read-only check of parser sources")
    cli.add_argument("--only", nargs="+", choices=names, help="check selected sources only")
    cli.add_argument("--series", type=int, choices=range(1, 26), default=1, metavar="1–25")
    args = cli.parse_args(argv)
    selected = args.only or names
    failures: list[str] = []
    results = []

    try:
        display = _virtual_display() if any(name == "zvuk" for name in selected) else nullcontext()
        with display:
            for name in selected:
                started = monotonic()
                try:
                    if name == "whatstat":
                        message = _check_whatstat()
                    elif name == "wordstat":
                        message = _check_wordstat_series(args.series) if args.series > 1 else _check_wordstat()
                    elif name == "twitch" and args.series > 1:
                        message = _check_twitch_series(args.series, CHARTS[name])
                    else:
                        message = _check_chart(name, CHARTS[name])
                except Exception as error:  # noqa: BLE001 - each source must be reported
                    failures.append(name)
                    message = f"{type(error).__name__}: {error}"
                    status = "FAIL"
                    results.append((name, False, getattr(error, "progress", ""), str(error)))
                else:
                    status = "OK"
                    results.append((name, True, message, ""))
                elapsed = monotonic() - started
                print(f"[{status}] {name}: {message} ({elapsed:.1f}s)", flush=True)
    finally:
        if previous_state_file is None:
            os.environ.pop("CIRCUIT_BREAKER_STATE_FILE", None)
        else:
            os.environ["CIRCUIT_BREAKER_STATE_FILE"] = previous_state_file
        temporary.cleanup()

    print(f"Checked: {len(selected)}, failed: {len(failures)}", flush=True)
    if report:
        report(results)
    if failures:
        print("Failed sources: " + ", ".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
