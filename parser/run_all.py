"""Еженедельный сбор всех чартов.

    python -m parser.run_all            # собрать и показать сводку, ничего не сохраняя
    python -m parser.run_all --save     # собрать недостающие, Whatstat/Wordstat и рейтинг
    python -m parser.run_all --save --force  # пересобрать все чарты этой недели
    python -m parser.run_all --save --next-week --defer-publish  # воскресная подготовка
    python -m parser.run_all --only steam twitch --save
    python -m parser.run_all --save --skip-wordstat

Падение одного парсера не останавливает остальные; с --save сбой сохраняется
отдельным пакетом, и в базе запуск получает статус failed. Если хотя бы один чарт
не собран или не сохранён, процесс завершается с кодом 1.

При --save успешно собранные за текущую неделю чарты пропускаются. После
недостающих парсеров запускаются Whatstat для игр и Wordstat для остальных
категорий; финальная загрузка атомарно публикует рейтинг для backend и frontend.
"""

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from database.db import DatabaseConfigError, connect
from parser.common import CHARTS, SaveError, save_chart, save_chart_failure, week_start


def missing_chart_keys(keys: list[str], week: date | None = None) -> tuple[list[str], list[str]]:
    """Возвращает (нужно собрать, уже успешно собрано) за выбранную неделю."""
    week = week or week_start()
    with connect() as conn:
        rows = conn.execute(
            """SELECT c.source, c.name
               FROM chart_runs r
               JOIN charts c ON c.id = r.chart_id
               WHERE r.week_start = %s AND r.status = 'success'""",
            (week,),
        ).fetchall()
        twitch_metrics_ready = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM twitch_weekly_stats WHERE week_start = %s)",
            (week,),
        ).fetchone()[0]
    completed = set(rows)
    skipped = [
        key for key in keys
        if (CHARTS[key].source, CHARTS[key].name) in completed
        and (key != "twitch" or twitch_metrics_ready)
    ]
    return [key for key in keys if key not in skipped], skipped


def run_wordstat(week: date | None = None, *, publish: bool = True, categories=None, label=None) -> int:
    from parser import wordstat_batch
    args = ["--save"]
    if week is not None:
        args.extend(["--week", week.isoformat()])
    if not publish:
        args.append("--defer-publish")
    if categories:
        args.extend(["--categories", *categories])
    return wordstat_batch.main(args, progress_label=label) if label else wordstat_batch.main(args)


def run_whatstat(week: date | None = None) -> int:
    from parser import whatstat_batch
    args = ["--save", "--pages", "10"]
    if week is not None:
        args.extend(["--week", week.isoformat()])
    return whatstat_batch.main(args)


def run_music_genres(week: date) -> int:
    from parser.music_genres import fill_music_genres
    saved, unknown = fill_music_genres(week)
    print(f"Жанры музыки: сохранено {saved}, неизвестно {unknown}.", file=sys.stderr)
    return 0


def run_game_genres(week: date) -> int:
    from parser.game_genres import fill_game_genres
    saved, unknown = fill_game_genres(week)
    print(f"Жанры игр: сохранено {saved}, неизвестно {unknown}.", file=sys.stderr)
    return 0


def run_movie_genres(week: date) -> int:
    from parser.movie_genres import fill_movie_genres
    saved, unknown = fill_movie_genres(week)
    print(f"Жанры фильмов: сохранено {saved}, неизвестно {unknown}.", file=sys.stderr)
    return 0


def run_streamer_genres(week: date) -> int:
    from parser.streamer_genres import fill_streamer_genres
    saved, unknown = fill_streamer_genres(week)
    print(f"Жанры стримеров: сохранено {saved}, неизвестно {unknown}.", file=sys.stderr)
    return 0


def run_game_covers() -> int:
    from parser.game_covers import fill_game_covers
    with connect() as conn:
        stats = fill_game_covers(conn, log=lambda message: print(message, file=sys.stderr))
    print(f"Обложки игр: найдено {stats['found']}, нет на StopGame {stats['missing']}, "
          f"ошибок сети {stats['errors']}.", file=sys.stderr)
    return 0


def run_chart(key: str, save: bool, week: date | None = None) -> tuple[bool, str]:
    chart = CHARTS[key]
    try:
        items = chart.fetch(chart.limit)
    except Exception as error:  # noqa: BLE001 — сбой одного источника не должен останавливать остальные
        message = f"сбор не удался: {error}"
        if save:
            # Записываем сбой: иначе рейтинг примет его за выпадение объектов из чарта.
            try:
                save_chart_failure(chart, error, week=week)
                message += " (сбой записан)"
            except SaveError as save_error:
                message += f" (сбой не записан: {save_error})"
        return False, message
    if not save:
        return True, f"собрано {len(items)} позиций (не сохранено, нужен --save)"
    try:
        return True, save_chart(chart, items, week=week)
    except SaveError as error:
        return False, f"сохранение не удалось: {error}"


def log_chart(key, save, week):
    print(f"[{key}] запуск…", file=sys.stderr, flush=True)
    ok, message = run_chart(key, save, week)
    print(f"[{key}] {'OK' if ok else 'ОШИБКА'}: {message}", file=sys.stderr, flush=True)
    return ok


def collect_wordstat_stage(week, label, categories):
    print(f"[{label}] запуск…", file=sys.stderr, flush=True)
    try:
        ok = run_wordstat(week, publish=False, categories=categories, label=label) == 0
    except Exception as error:
        print(f"[{label}] ОШИБКА: {error}", file=sys.stderr, flush=True)
        return False
    print(f"[{label}] {'OK' if ok else 'ОШИБКА'}", file=sys.stderr, flush=True)
    return ok


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description="Собрать все чарты за неделю")
    cli.add_argument("--save", action="store_true", help="Сохранить результаты")
    cli.add_argument("--only", nargs="+", choices=sorted(CHARTS), metavar="CHART",
                     help=f"Только указанные чарты: {', '.join(CHARTS)}")
    cli.add_argument("--skip-wordstat", action="store_true",
                     help="Не запускать Whatstat и Wordstat после сохранения чартов")
    cli.add_argument("--force", action="store_true",
                     help="Пересобрать уже сохранённые чарты текущей недели")
    week_group = cli.add_mutually_exclusive_group()
    week_group.add_argument("--week", type=date.fromisoformat, metavar="YYYY-MM-DD",
                            help="Неделя, к которой относятся данные (понедельник)")
    week_group.add_argument("--next-week", action="store_true",
                            help="Сохранить данные как замер следующего понедельника")
    cli.add_argument("--defer-publish", action="store_true",
                     help="Собрать Wordstat, но не обновлять рейтинг до отдельной публикации")
    cli.add_argument("--parallel-wordstat", action="store_true",
                     help="Собирать Wordstat параллельно с Twitch, публиковать отдельно")
    args = cli.parse_args(argv)

    target_week = week_start() + timedelta(weeks=1) if args.next_week else (args.week or week_start())
    if target_week.weekday() != 0:
        cli.error("--week должен быть понедельником")
    if args.defer_publish and not args.save:
        cli.error("--defer-publish используется только вместе с --save")
    if args.parallel_wordstat and (not args.defer_publish or args.skip_wordstat or args.only):
        cli.error("--parallel-wordstat требует полного сбора с --save и --defer-publish")
    if args.parallel_wordstat:
        from parser.common.upload import _settings

        if not (_settings().get("BACKEND_URL") or "").strip():
            cli.error("--parallel-wordstat требует BACKEND_URL для сохранения отдельных партий")

    keys = args.only or list(CHARTS)
    skipped = []
    if args.save and not args.force:
        try:
            keys, skipped = missing_chart_keys(keys, target_week)
        except DatabaseConfigError as error:
            print(f"Ошибка проверки данных: {error}", file=sys.stderr)
            return 1
        except Exception as error:  # noqa: BLE001 — понятная ошибка до долгого запуска парсеров
            print(f"Ошибка проверки данных за текущую неделю: {error}", file=sys.stderr)
            return 1
        if skipped:
            print(f"Уже собрано, пропущено: {', '.join(skipped)}", file=sys.stderr)
    failed = []
    wordstat_failed = False
    twitch_pending = args.parallel_wordstat and "twitch" in keys
    if twitch_pending:
        keys.remove("twitch")
    for key in keys:
        if not log_chart(key, args.save, target_week):
            failed.append(key)

    if args.parallel_wordstat:
        with ThreadPoolExecutor(max_workers=1) as executor:
            content = executor.submit(collect_wordstat_stage, target_week, "wordstat_content",
                                      ("music", "movies", "games"))
            if twitch_pending:
                keys.append("twitch")
                if not log_chart("twitch", True, target_week):
                    failed.append("twitch")
            wordstat_failed = not content.result()
        if "twitch" not in failed and not wordstat_failed:
            wordstat_failed = not collect_wordstat_stage(target_week, "wordstat_streamers", ("streamers",))

    print(f"\nИтого: собрано {len(keys) - len(failed)} из {len(keys)}, пропущено {len(skipped)}.", file=sys.stderr)
    if failed:
        print(f"С ошибкой: {', '.join(failed)}", file=sys.stderr)

    whatstat_failed = False
    genres_failed = False
    if args.save and not args.skip_wordstat:
        print("\n[whatstat] запуск…", file=sys.stderr, flush=True)
        whatstat_failed = run_whatstat(target_week) != 0
        print(f"[whatstat] {'ОШИБКА' if whatstat_failed else 'OK'}", file=sys.stderr, flush=True)
        if not whatstat_failed and not args.parallel_wordstat:
            print("\n[wordstat] запуск…", file=sys.stderr, flush=True)
            wordstat_failed = run_wordstat(target_week, publish=not args.defer_publish) != 0
            print(f"[wordstat] {'ОШИБКА' if wordstat_failed else 'OK'}", file=sys.stderr, flush=True)

        if not wordstat_failed:
            print("\n[music_genres] запуск…", file=sys.stderr, flush=True)
            try:
                run_music_genres(target_week)
            except Exception as error:  # noqa: BLE001 — ошибка обогащения должна попасть в итог планировщика
                genres_failed = True
                print(f"[music_genres] ОШИБКА: {error}", file=sys.stderr, flush=True)
            else:
                print("[music_genres] OK", file=sys.stderr, flush=True)

            print("\n[game_genres] запуск…", file=sys.stderr, flush=True)
            try:
                run_game_genres(target_week)
            except Exception as error:  # noqa: BLE001 — ошибка обогащения должна попасть в итог планировщика
                genres_failed = True
                print(f"[game_genres] ОШИБКА: {error}", file=sys.stderr, flush=True)
            else:
                print("[game_genres] OK", file=sys.stderr, flush=True)

            for name, step in (("movie_genres", run_movie_genres), ("streamer_genres", run_streamer_genres)):
                print(f"\n[{name}] запуск…", file=sys.stderr, flush=True)
                try:
                    step(target_week)
                except Exception as error:  # noqa: BLE001 — ошибка обогащения должна попасть в итог планировщика
                    genres_failed = True
                    print(f"[{name}] ОШИБКА: {error}", file=sys.stderr, flush=True)
                else:
                    print(f"[{name}] OK", file=sys.stderr, flush=True)

            print("\n[game_covers] запуск…", file=sys.stderr, flush=True)
            try:
                run_game_covers()
            except Exception as error:  # noqa: BLE001
                print(f"[game_covers] пропущено: {error}", file=sys.stderr, flush=True)
            else:
                print("[game_covers] OK", file=sys.stderr, flush=True)

    return 1 if failed or whatstat_failed or wordstat_failed or genres_failed else 0


if __name__ == "__main__":
    sys.exit(main())
