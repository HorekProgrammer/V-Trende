"""Сбор частоты запросов Wordstat для всех объектов чартов недели.

    python -m parser.wordstat_batch                     # показать результат, ничего не сохраняя
    python -m parser.wordstat_batch --save              # сохранить (бэкенд или data/outbox/)
    python -m parser.wordstat_batch --week 2026-10-19 --max 20
    python -m parser.wordstat_batch --browser --max 3   # одна вкладка Chromium, без записи
    python -m parser.wordstat_batch --week 2026-10-19 --export-pending wordstat.csv
    python -m parser.wordstat_batch --week 2026-10-19 --import-counts wordstat.csv --save

Запускается после загрузки чартов недели в базу: список уникальных объектов
берётся напрямую из успешно сохранённых позиций, поэтому пересчёт рейтинга для
этого не нужен. Объекты, для которых значение за неделю уже есть, пропускаются,
поэтому прерванный запуск можно просто повторить.

Если Wordstat перестал отвечать (истекла сессия, CAPTCHA, ограничение запросов),
сбор останавливается, но уже полученные значения сохраняются; код выхода — 1.
"""

import argparse
import csv
import json
import sys
from contextlib import nullcontext
from datetime import date, datetime
from functools import partial
from pathlib import Path
from time import sleep

from database.db import DatabaseConfigError, connect
from parser.common import SaveError, default_search_query, save_payload, week_start
from parser.common.upload import MOSCOW_TZ, _settings
from parser.wordstat.wordstat_parser import WordstatSession, get_wordstat_count, use_browser

DELAY_SECONDS = 6
CHECKPOINT_SIZE = 10
NETWORK_RETRIES = 3
RETRY_DELAY_SECONDS = 3
CSV_COLUMNS = ("week_start", "query", "search_count")

_PENDING_TRENDS = """
WITH current_trends AS (
    SELECT DISTINCT trend_id
    FROM v_chart_entries
    WHERE week_start = %s
)
SELECT t.category, t.title, t.subtitle, t.match_key, t.search_query
FROM current_trends w
JOIN trends t ON t.id = w.trend_id
LEFT JOIN trend_search_stats s ON s.trend_id = t.id AND s.week_start = %s
WHERE s.trend_id IS NULL
  AND t.category = ANY(%s)
ORDER BY t.category, t.title, t.id
"""


DEFAULT_CATEGORIES = ("music", "movies", "streamers")


def pending_trends(conn, week: date, categories=DEFAULT_CATEGORIES) -> list[dict]:
    rows = conn.execute(_PENDING_TRENDS, (week, week, list(categories))).fetchall()
    return [
        {
            "category": category,
            "match_key": match_key,
            "query": (search_query or "").strip() or default_search_query(category, title, subtitle),
        }
        for category, title, subtitle, match_key, search_query in rows
    ]


def export_pending(path: Path, week: date, trends: list[dict]) -> int:
    queries = dict.fromkeys(trend["query"] for trend in trends)
    with path.open("x", encoding="utf-8-sig", newline="") as file:
        rows = csv.writer(file)
        rows.writerow(CSV_COLUMNS)
        rows.writerows((week.isoformat(), _csv_query(query), "") for query in queries)
    return len(queries)


def _csv_query(query: str) -> str:
    # Keep phrases with spreadsheet formula prefixes as text when opening the CSV.
    return "'" + query if query.startswith(("=", "+", "-", "@", "'")) else query


def import_counts(path: Path, week: date, trends: list[dict]) -> list[dict]:
    counts = {}
    week_labels = {week.isoformat(), week.strftime("%d.%m.%Y")}
    exported_queries = {_csv_query(trend["query"]): trend["query"] for trend in trends}
    with path.open(encoding="utf-8-sig", newline="") as file:
        delimiter = ";" if file.readline().strip() == ";".join(CSV_COLUMNS) else ","
        file.seek(0)
        reader = csv.reader(file, delimiter=delimiter, strict=True)
        if next(reader, None) != list(CSV_COLUMNS):
            raise ValueError(f"Ожидались столбцы CSV: {', '.join(CSV_COLUMNS)}.")
        for row in reader:
            line = reader.line_num
            if not row:
                continue
            if len(row) != 3 or row[0] not in week_labels or not row[1].strip():
                raise ValueError(f"Строка {line}: проверьте неделю, фразу и число столбцов.")
            raw_count = "".join(row[2].split())
            if not raw_count:
                continue
            if not raw_count.isascii() or not raw_count.isdecimal() or len(raw_count) > 10:
                raise ValueError(f"Строка {line}: ожидается целое неотрицательное число запросов.")
            count = int(raw_count)
            if count > 2_147_483_647:
                raise ValueError(f"Строка {line}: число запросов превышает допустимый диапазон.")
            query = exported_queries.get(row[1], row[1])
            if query in counts and counts[query] != count:
                raise ValueError(f"Строка {line}: для одной фразы указаны разные значения.")
            counts[query] = count
    return [{**trend, "search_count": counts[trend["query"]]} for trend in trends if trend["query"] in counts]


def collect(
    trends: list[dict],
    *,
    fetch=None,
    checkpoint=None,
    delay: float = DELAY_SECONDS,
    network_retries: int = NETWORK_RETRIES,
    retry_delay: float = RETRY_DELAY_SECONDS,
    log=print,
) -> tuple[list[dict], str | None]:
    """Возвращает (значения, причина остановки или None)."""
    entries = []
    if trends and fetch is None:
        try:
            fetch = partial(get_wordstat_count, session=WordstatSession())
        except ValueError as error:
            return entries, str(error)
    for index, trend in enumerate(trends):
        if index and delay:
            sleep(delay)
        for attempt in range(network_retries + 1):
            try:
                count = fetch(trend["query"])
                break
            except ValueError as error:
                if "отклонил" in str(error):
                    # Wordstat не принял именно эту фразу: пропускаем объект.
                    log(f"[пропуск] {trend['query']!r}: {error}")
                    count = None
                    break
                return entries, str(error)
            except RuntimeError as error:
                transient = "ошибка сети или таймаут" in str(error).lower()
                if not transient or attempt == network_retries:
                    return entries, str(error)
                log(
                    f"[повтор {attempt + 1}/{network_retries}] "
                    f"{trend['query']!r}: {error}"
                )
                if retry_delay:
                    sleep(retry_delay)
        if count is None:
            continue
        entries.append({**trend, "search_count": count})
        if checkpoint and len(entries) % CHECKPOINT_SIZE == 0:
            checkpoint(entries)
    return entries, None


def build_payload(week: date, entries: list[dict], *, publish: bool = True) -> dict:
    payload = {
        "type": "search_stats",
        "week_start": week.isoformat(),
        "collected_at": datetime.now(MOSCOW_TZ).isoformat(timespec="seconds"),
        "entries": entries,
    }
    if not publish:
        payload["publish"] = False
    return payload


def main(argv: list[str] | None = None, *, progress_label: str | None = None) -> int:
    cli = argparse.ArgumentParser(description="Собрать Wordstat для всех объектов чартов недели")
    cli.add_argument("--week", type=date.fromisoformat, help="Понедельник недели; по умолчанию текущая")
    cli.add_argument("--max", type=int, help="Не больше N запросов (для проверки)")
    cli.add_argument("--browser", action="store_true", help="Получать данные через Chromium")
    cli.add_argument("--categories", nargs="+", choices=(*DEFAULT_CATEGORIES, "games"))
    cli.add_argument("--save", action="store_true", help="Сохранить результат")
    cli.add_argument("--defer-publish", action="store_true",
                     help="Сохранить Wordstat без публикации нового рейтинга")
    csv_mode = cli.add_mutually_exclusive_group()
    csv_mode.add_argument("--export-pending", type=Path, help="Выгрузить недостающие фразы в CSV")
    csv_mode.add_argument("--import-counts", type=Path, help="Прочитать введённые частоты из CSV")
    args = cli.parse_args(argv)
    week = args.week or week_start()
    if week.weekday() != 0:
        cli.error("--week должен быть понедельником")
    if args.export_pending and args.save:
        cli.error("--export-pending нельзя использовать с --save")

    def log(message):
        print(message, file=sys.stderr, flush=True)

    def report_error(message):
        prefix = f"[{progress_label}] ОШИБКА: " if progress_label else ""
        log(prefix + message)

    def progress(done, total):
        if progress_label:
            log(f"[{progress_label}] прогресс: {done}/{total}")

    try:
        with connect() as conn:
            trends = pending_trends(conn, week, args.categories) if args.categories else pending_trends(conn, week)
    except DatabaseConfigError as error:
        report_error(f"Ошибка: {error}")
        return 1
    if args.max is not None:
        trends = trends[:max(args.max, 0)]
    if args.export_pending:
        try:
            count = export_pending(args.export_pending, week, trends)
        except OSError as error:
            log(f"Ошибка записи CSV: {error}")
            return 1
        log(f"В CSV записано фраз: {count}.")
        return 0
    if args.import_counts:
        try:
            entries = import_counts(args.import_counts, week, trends)
            payload = build_payload(week, entries, publish=False)
            if args.save and entries:
                log(save_payload(payload))
        except (OSError, ValueError, csv.Error, SaveError) as error:
            log(f"Ошибка импорта CSV: {error}")
            return 1
        if not args.save:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        log(f"Подходящих значений в CSV: {len(entries)} из {len(trends)} объектов.")
        return 0

    progress(0, len(trends))
    if not trends:
        log(f"За неделю {week} собирать нечего: чартов нет или Wordstat уже собран.")
        if args.save:
            # Пустой пакет завершает конвейер и пересчитывает рейтинг даже тогда,
            # когда все значения Wordstat уже были собраны предыдущим запуском.
            try:
                log(save_payload(build_payload(week, [], publish=not args.defer_publish)))
            except SaveError as error:
                log(f"Ошибка финального пересчёта: {error}")
                return 1
        return 0

    log(f"Запросов к Wordstat: {len(trends)} (≈{len(trends) * DELAY_SECONDS / 60:.0f} мин)")
    saved = 0
    backend = args.save and bool((_settings().get("BACKEND_URL") or "").strip())

    def checkpoint(entries):
        nonlocal saved
        # В outbox один файл на неделю, поэтому он содержит все полученные значения.
        batch = entries[saved:] if backend else entries.copy()
        save_payload(build_payload(week, batch, publish=False))
        saved = len(entries)
        progress(saved, len(trends))
        log(f"Wordstat: сохранено {saved} из {len(trends)}.")

    try:
        reader = nullcontext()
        if args.browser or use_browser():
            from parser.wordstat.browser import browser_reader
            reader = browser_reader()
        with reader as fetch:
            entries, stopped = collect(trends, fetch=fetch, log=log, checkpoint=checkpoint if args.save else None)
    except SaveError as error:
        report_error(f"Ошибка промежуточного сохранения Wordstat: {error}")
        return 1
    except (ValueError, RuntimeError) as error:
        report_error(f"Сбор Wordstat остановлен: {error}")
        return 1
    if stopped:
        report_error(f"Сбор остановлен: {stopped}")

    payload = build_payload(week, entries, publish=not args.defer_publish)
    if not progress_label:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    if args.save and entries and (saved < len(entries) or not args.defer_publish):
        try:
            remaining = entries[saved:] if backend else entries
            log(save_payload({**payload, "entries": remaining}))
        except SaveError as error:
            report_error(f"Ошибка сохранения: {error}")
            return 1
    log(f"Получено значений: {len(entries)} из {len(trends)}.")
    progress(len(entries), len(trends))
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
