"""Read-only status report for the latest scheduled weekly collection."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from database.db import DatabaseConfigError, connect
from parser.common.charts import CHARTS
from parser.scheduler import LOG_DIR
from parser.twitch.twitch_parser import CACHE_DIR as TWITCH_CACHE_DIR


START_RE = re.compile(r"^\[(?P<time>[^]]+)] prepare: запуск$")
FINISH_RE = re.compile(r"^\[(?P<time>[^]]+)] prepare: код (?P<code>\d+)$")
ERROR_RE = re.compile(r"^\[(?P<name>[^]]+)] ОШИБКА: (?P<message>.+)$")
TWITCH_RETRY_RE = re.compile(r"^TwitchTracker: retrying (\d+) channels after first pass\.$")
TWITCH_PROXY_RE = re.compile(r"^TwitchTracker: switching to backup proxy \((HTTP \d{3}|network error|timeout)\)\.$")
TWITCH_TIMING_RE = re.compile(r"^TwitchTracker: channel collection (\d+\.\d+)s \(counts/cumulative worker time: (.+)\)$")
TWITCH_REQUEST_RE = re.compile(r"(fragments|profile)=(\d+)/(\d+\.\d+)s")
STAGE_RE = re.compile(r"^\[([a-z_]+)] (запуск…|OK|ОШИБКА|прогресс: \d+/\d+)(?:$|:.*)")


@dataclass(frozen=True)
class PrepareRun:
    started_at: datetime
    finished_at: datetime | None
    code: int | None
    errors: tuple[tuple[str, str], ...]
    twitch_lines: tuple[str, ...] = ()
    stages: tuple[tuple[str, str], ...] = ()

    @property
    def week(self) -> date:
        day = self.started_at.date()
        return day + timedelta(days=7 - day.weekday())


def parse_latest_prepare(text: str) -> PrepareRun | None:
    lines = text.splitlines()
    starts = [(index, START_RE.match(line)) for index, line in enumerate(lines)]
    starts = [(index, match) for index, match in starts if match]
    if not starts:
        return None
    index, match = starts[-1]
    started_at = datetime.fromisoformat(match.group("time"))
    finished_at = None
    code = None
    errors: list[tuple[str, str]] = []
    twitch_lines: list[str] = []
    stages = []
    for line in lines[index + 1:]:
        if START_RE.match(line):
            break
        finish = FINISH_RE.match(line)
        if finish:
            finished_at = datetime.fromisoformat(finish.group("time"))
            code = int(finish.group("code"))
            break
        error = ERROR_RE.match(line)
        if error:
            errors.append((error.group("name"), error.group("message")))
        if line.startswith(("[twitch]", "TwitchTracker:")):
            twitch_lines.append(line)
        if stage := STAGE_RE.match(line):
            stages.append(stage.groups())
    return PrepareRun(started_at, finished_at, code, tuple(errors), tuple(twitch_lines), tuple(stages))


def latest_prepare(log_dir: Path = LOG_DIR) -> PrepareRun | None:
    for path in sorted(log_dir.glob("scheduler-*.log"), reverse=True):
        try:
            run = parse_latest_prepare(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if run is not None:
            return run
    return None


def chart_states(week: date) -> dict[str, tuple[str, str | None]]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT c.source, c.name, r.status, r.error
               FROM chart_runs r
               JOIN charts c ON c.id = r.chart_id
               WHERE r.week_start = %s""",
            (week,),
        ).fetchall()
    by_chart = {(source, name): (status, error) for source, name, status, error in rows}
    return {
        key: by_chart.get((chart.source, chart.name), ("missing", None))
        for key, chart in CHARTS.items()
    }


def auxiliary_states(week: date) -> dict[str, int]:
    """Rows saved by the post-chart Whatstat and Wordstat stages."""
    with connect() as conn:
        whatstat = conn.execute(
            "SELECT COUNT(*) FROM game_audience_stats WHERE week_start = %s",
            (week,),
        ).fetchone()[0]
        wordstat = conn.execute(
            """SELECT COUNT(*)
               FROM trend_search_stats s
               JOIN trends t ON t.id = s.trend_id
               WHERE s.week_start = %s AND t.category <> 'games'""",
            (week,),
        ).fetchone()[0]
    return {"whatstat": whatstat, "wordstat": wordstat}


def wordstat_progress(week: date) -> dict[str, tuple[int, int]]:
    """Count saved and eligible Wordstat entries for the whole chart week."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT CASE WHEN t.category = 'streamers' THEN 'wordstat_streamers'
                           ELSE 'wordstat_content' END AS stage,
                      COUNT(s.trend_id), COUNT(*)
               FROM (SELECT DISTINCT trend_id FROM v_chart_entries WHERE week_start = %s) e
               JOIN trends t ON t.id = e.trend_id
               LEFT JOIN trend_search_stats s ON s.week_start = %s AND s.trend_id = e.trend_id
               WHERE t.category IN ('music', 'movies', 'games', 'streamers')
               GROUP BY stage""",
            (week, week),
        ).fetchall()
    return {stage: (saved, total) for stage, saved, total in rows}


def twitch_saved_channels(week: date) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM twitch_weekly_stats WHERE week_start = %s",
            (week,),
        ).fetchone()[0]


def twitch_cache_progress(run: PrepareRun, cache_dir: Path) -> tuple[int, datetime] | None:
    # Twitch caches the source week, while the chart is filed under the next week.
    source_week = run.started_at.date() - timedelta(days=run.started_at.weekday())
    try:
        with (cache_dir / f"{source_week.isoformat()}.json").open(encoding="utf-8") as file:
            data = json.load(file)
            modified_at = datetime.fromtimestamp(
                os.fstat(file.fileno()).st_mtime, tz=run.started_at.tzinfo,
            )
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return sum(isinstance(entry, dict) for entry in data.values()), modified_at


def print_twitch_status(
    run: PrepareRun | None,
    state: tuple[str, str | None],
    saved_channels: int | None,
) -> None:
    print("TwitchTracker:")
    status, stored_error = state
    lines = run.twitch_lines if run else ()
    error = next((message for name, message in reversed(run.errors) if name == "twitch"), None) if run else None
    if error:
        print(f"  Сбой: {error}")
    elif any(line.startswith("[twitch] OK:") for line in lines):
        print("  Этап завершён, чарт принят.")
    elif run and run.code is None and lines:
        print("  Этап выполняется.")
    elif status == "failed":
        print(f"  Сбой: {stored_error or 'причина не записана'}")
    elif status == "success":
        print("  Чарт сохранён.")
    elif run and run.code is None:
        print("  Ожидает запуска.")
    else:
        print("  Чарт пока отсутствует.")

    if saved_channels is not None:
        print(f"  В базе за целевую неделю: {saved_channels} каналов.")
    if run is not None:
        progress = twitch_cache_progress(run, TWITCH_CACHE_DIR)
        if progress is not None:
            count, modified_at = progress
            print(f"  Кэш статистики исходной недели: {count} каналов, обновлён {modified_at:%d.%m %H:%M:%S}.")
        elif run.code is None and lines and error is None:
            print("  Статистика каналов ещё не записана в кэш.")

    for line in lines:
        if match := TWITCH_PROXY_RE.fullmatch(line):
            print(f"  Переключение на запасной прокси ({match[1]}).")
        elif match := TWITCH_RETRY_RE.fullmatch(line):
            print(f"  Повтор после первого прохода: {match[1]} каналов.")
        elif match := TWITCH_TIMING_RE.fullmatch(line):
            print(f"  Запросы статистики каналов: {match[1]} с.")
            labels = {"fragments": "Запросы к фрагментам статистики", "profile": "Запросы к профилям"}
            for kind, count, seconds in TWITCH_REQUEST_RE.findall(match[2]):
                print(f"    {labels[kind]}: {count}, суммарно {seconds} с.")


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description="Статус последнего планового сбора «В Чарте»")
    cli.add_argument("--week", type=date.fromisoformat, help="целевая неделя YYYY-MM-DD")
    args = cli.parse_args(argv)

    run = latest_prepare()
    if run is None and args.week is None:
        print("Статус: НЕТ ДАННЫХ — в журнале ещё нет планового запуска.")
        return 1
    week = args.week or run.week
    if week.weekday() != 0:
        cli.error("--week должен указывать на понедельник")
    if run is not None and run.week != week:
        run = None

    if run is not None:
        print(f"Последний запуск: {run.started_at:%d.%m.%Y %H:%M:%S %Z}")
        print(f"Целевая неделя: {week.isoformat()}")
        if run.code is None:
            print("Статус процесса: ЕЩЁ РАБОТАЕТ")
        else:
            result = "УСПЕШНО" if run.code == 0 else "С ОШИБКОЙ"
            print(f"Статус процесса: {result} (код {run.code})")
            print(f"Завершён: {run.finished_at:%d.%m.%Y %H:%M:%S %Z}")

    try:
        states = chart_states(week)
        auxiliary = auxiliary_states(week)
        saved_channels = twitch_saved_channels(week)
    except DatabaseConfigError as error:
        print(f"База данных: НЕДОСТУПНА — {error}")
        print_twitch_status(run, ("missing", None), None)
        return 1

    successful = [key for key, (status, _) in states.items() if status == "success"]
    failed = [(key, error) for key, (status, error) in states.items() if status == "failed"]
    pending = [key for key, (status, _) in states.items() if status in {"missing", "running"}]
    print(f"Чарты: {len(successful)}/{len(states)} успешно")
    if failed:
        print("Ошибки чартов:")
        for key, error in failed:
            print(f"  - {key}: {error or 'причина не записана'}")
    if pending:
        print("Ещё не готовы: " + ", ".join(pending))
    print_twitch_status(run, states.get("twitch", ("missing", None)), saved_channels)
    print("Дополнительные этапы:")
    for name, count in auxiliary.items():
        status = f"ГОТОВО ({count} записей)" if count else "НЕ ГОТОВО"
        print(f"  - {name}: {status}")
    if run is not None:
        logged_only = [(name, message) for name, message in run.errors if name not in states]
        if logged_only:
            print("Ошибки дополнительных этапов:")
            for name, message in logged_only:
                print(f"  - {name}: {message}")

    complete = not failed and not pending and all(auxiliary.values())
    if run is not None and run.code is None:
        print("Итог: сбор ещё выполняется; запустите проверку позже.")
        return 2
    if complete and (run is None or run.code == 0):
        print("Итог: все парсеры завершились успешно.")
        return 0
    print("Итог: сбор требует внимания.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
