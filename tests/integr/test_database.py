"""Тесты на настоящей PostgreSQL: миграции, загрузчик, представления.

Запускаются, только если задан TEST_DATABASE_URL, например:
    TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/vcharte_test

ВНИМАНИЕ: перед каждым тестом схема public этой базы удаляется целиком.
Никогда не указывайте здесь рабочую базу.
"""

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from database.db import settings
from parser.common import build_failure_payload, build_payload

TEST_URL = (settings().get("TEST_DATABASE_URL") or "").strip()

W1 = date(2026, 10, 5)
W2 = date(2026, 10, 12)
W3 = date(2026, 10, 19)
W4 = date(2026, 11, 23)


def tracks(*specs):
    """specs: (позиция, номер трека) → записи музыкального парсера."""
    return [{"position": p, "title": f"Трек {n}", "artists": [f"Артист {n}"]} for p, n in specs]


def steam(*specs):
    return [{"position": p, "title": f"Игра {n}", "steam_app_id": 1000 + n, "tags": []} for p, n in specs]


@unittest.skipUnless(TEST_URL, "TEST_DATABASE_URL не задан: тесты на PostgreSQL пропущены")
class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        from database.db import connect
        from database.migrate import migrate
        self.conn = connect(TEST_URL)
        self.conn.execute("DROP SCHEMA public CASCADE")
        self.conn.execute("CREATE SCHEMA public")
        migrate(self.conn)

    def tearDown(self):
        self.conn.close()

    def load(self, payload):
        from database.load_outbox import load_payload
        with self.conn.transaction():
            return load_payload(self.conn, payload)

    def refresh(self):
        from database.load_outbox import refresh_rankings
        refresh_rankings(self.conn)

    def scalar(self, sql, params=None):
        return self.conn.execute(sql, params).fetchone()[0]

    def rows(self, sql, params=None):
        return self.conn.execute(sql, params).fetchall()


class MigrationTests(DatabaseTestCase):
    def test_second_run_applies_nothing(self):
        from database.migrate import migrate, status
        self.assertEqual(migrate(self.conn), [])
        self.assertTrue(all(applied for _, _, applied in status(self.conn)))

    def test_changed_applied_migration_is_detected(self):
        from database.migrate import MIGRATIONS_DIR, MigrationError, migrate
        with tempfile.TemporaryDirectory() as tmp:
            for path in MIGRATIONS_DIR.glob("*.sql"):
                text = path.read_text(encoding="utf-8")
                if path.name.startswith("002"):
                    text += "\n-- изменено"
                (Path(tmp) / path.name).write_text(text, encoding="utf-8")
            with self.assertRaises(MigrationError):
                migrate(self.conn, directory=Path(tmp))

    def test_new_migration_is_applied_and_failed_one_is_rolled_back(self):
        from database.migrate import MIGRATIONS_DIR, MigrationError, migrate
        with tempfile.TemporaryDirectory() as tmp:
            migration_paths = list(MIGRATIONS_DIR.glob("*.sql"))
            for path in migration_paths:
                (Path(tmp) / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            last_version = max(int(path.name.split("_", 1)[0]) for path in migration_paths)
            extra_version = f"{last_version + 1:03d}"
            broken_version = f"{last_version + 2:03d}"
            (Path(tmp) / f"{extra_version}_extra.sql").write_text(
                "CREATE TABLE extra (id INT);", encoding="utf-8"
            )
            self.assertEqual(migrate(self.conn, directory=Path(tmp)), [extra_version])
            (Path(tmp) / f"{broken_version}_broken.sql").write_text(
                "CREATE TABLE half_done (id INT); SELECT * FROM no_such_table;", encoding="utf-8")
            with self.assertRaises(MigrationError):
                migrate(self.conn, directory=Path(tmp))
        self.assertIsNone(self.scalar("SELECT to_regclass('half_done')"))
        self.assertFalse(self.scalar(
            "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = %s)",
            (broken_version,),
        ))

    def test_baseline_for_database_created_from_schema_sql(self):
        from database.migrate import MIGRATIONS_DIR, migrate
        self.conn.execute("DROP SCHEMA public CASCADE")
        self.conn.execute("CREATE SCHEMA public")
        # База, созданная вручную старым schema.sql (= миграция 001).
        self.conn.execute((MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8"))
        self.assertEqual(
            migrate(self.conn, baseline="001"),
            ["002", "003", "004", "005", "006", "007", "008", "009", "010", "011", "012", "013", "014", "015", "016", "017", "018", "019", "020", "021", "022", "023", "026", "027"],
        )

    def test_genres_are_seeded_and_category_is_enforced(self):
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM genres"), 20)
        self.load(build_payload("zvuk", tracks((1, 1)), week=W1))
        rock = self.scalar("SELECT id FROM genres WHERE category = 'music' AND name = 'Рок'")
        rpg = self.scalar("SELECT id FROM genres WHERE category = 'games' AND name = 'RPG'")
        self.conn.execute("UPDATE trends SET genre_id = %s", (rock,))
        with self.assertRaises(Exception):
            self.conn.execute("UPDATE trends SET genre_id = %s", (rpg,))

    def test_multiple_genres_are_ordered_and_category_safe(self):
        self.load(build_payload("zvuk", tracks((1, 1)), week=W1))
        trend_id = self.scalar("SELECT id FROM trends")
        pop = self.scalar("SELECT id FROM genres WHERE category = 'music' AND name = 'Поп'")
        indie = self.scalar("SELECT id FROM genres WHERE category = 'music' AND name = 'Инди'")
        rpg = self.scalar("SELECT id FROM genres WHERE category = 'games' AND name = 'RPG'")
        self.conn.execute("UPDATE trends SET genre_id = %s WHERE id = %s", (pop, trend_id))
        self.conn.execute(
            "INSERT INTO trend_genres (trend_id, genre_id, category, position) VALUES (%s, %s, 'music', 2)",
            (trend_id, indie),
        )
        self.assertEqual(self.scalar("SELECT trend_genre_names(%s)", (trend_id,)), ["Поп", "Инди"])
        with self.assertRaises(Exception):
            self.conn.execute(
                "INSERT INTO trend_genres (trend_id, genre_id, category, position) VALUES (%s, %s, 'music', 3)",
                (trend_id, rpg),
            )


class SitemapRevisionTests(DatabaseTestCase):
    def test_only_content_changes_update_revision_dates(self):
        from backend.repository import sitemap_entries

        def music_week(week, entries):
            for source in ("zvuk", "vk"):
                self.load(build_payload(source, entries, week=week))

        music_week(W1, tracks((1, 1)))
        self.assertEqual(sitemap_entries(self.conn), ([], {}))
        before_publication = self.scalar("SELECT clock_timestamp()")
        self.refresh()
        trend_ids, published = sitemap_entries(self.conn)
        self.assertEqual(len(trend_ids), 1)
        trend_id = trend_ids[0]
        trend_path = f"/trend/{trend_id}"
        self.assertEqual(set(published), {"/", "/category/music", trend_path})
        self.assertTrue(all(date >= before_publication for date in published.values()))

        self.refresh()
        self.assertEqual(sitemap_entries(self.conn)[1], published)

        music_week(W2, tracks((1, 2)))
        self.refresh()
        archived = sitemap_entries(self.conn)[1]
        self.assertGreater(archived[trend_path], published[trend_path])
        self.assertGreater(archived["/category/music"], published["/category/music"])
        self.assertGreater(archived["/"], published["/"])

        key = self.scalar("SELECT match_key FROM trends WHERE id = %s", (trend_id,))
        self.load({"type": "search_stats", "week_start": W1.isoformat(), "entries": [
            {"category": "music", "match_key": key, "query": "q", "search_count": 250},
        ]})
        self.refresh()
        corrected = sitemap_entries(self.conn)[1]
        self.assertGreater(corrected[trend_path], archived[trend_path])
        self.assertEqual(corrected["/"], archived["/"])
        self.assertEqual(corrected["/category/music"], archived["/category/music"])

        self.conn.execute("UPDATE trends SET title = title || ' (edit)' WHERE id = %s", (trend_id,))
        edited = sitemap_entries(self.conn)[1]
        self.assertGreater(edited.pop(trend_path), corrected.pop(trend_path))
        self.assertEqual(edited, corrected)

        genre = self.scalar("SELECT min(id) FROM genres WHERE category = 'music'")
        self.conn.execute(
            "INSERT INTO trend_genres (trend_id, genre_id, category, position) VALUES (%s, %s, 'music', 1)",
            (trend_id, genre),
        )
        with_genre = sitemap_entries(self.conn)[1]
        with self.conn.transaction():
            self.conn.execute("DELETE FROM trend_genres WHERE trend_id = %s", (trend_id,))
            self.conn.execute(
                "INSERT INTO trend_genres (trend_id, genre_id, category, position) VALUES (%s, %s, 'music', 1)",
                (trend_id, genre),
            )
        self.assertEqual(sitemap_entries(self.conn)[1], with_genre)
        self.conn.execute("UPDATE genres SET name = name || ' (edit)' WHERE id = %s", (genre,))
        self.assertGreater(sitemap_entries(self.conn)[1][trend_path], with_genre[trend_path])


class LoaderTests(DatabaseTestCase):
    def test_chart_is_loaded_and_reload_does_not_duplicate(self):
        payload = build_payload("zvuk", tracks((1, 1), (2, 2), (3, 3)), week=W1)
        self.load(payload)
        self.load(payload)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trends"), 3)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM chart_runs"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trend_history"), 3)
        self.assertEqual(self.scalar("SELECT status FROM chart_runs"), "success")

    def test_reload_with_new_positions_replaces_them(self):
        self.load(build_payload("zvuk", tracks((1, 1), (2, 2)), week=W1))
        self.load(build_payload("zvuk", tracks((1, 2), (2, 1), (3, 3)), week=W1))
        positions = dict(self.rows(
            "SELECT t.title, h.position FROM trend_history h JOIN trends t ON t.id = h.trend_id"))
        self.assertEqual(positions, {"Трек 2": 1, "Трек 1": 2, "Трек 3": 3})

    def test_same_track_in_two_services_is_one_trend(self):
        self.load(build_payload("zvuk", tracks((1, 1)), week=W1))
        self.load(build_payload("vk", [{"position": 4, "title": "ТРЕК 1 (feat. X)", "artists": ["Артист 1", "X"]}],
                                week=W1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trends"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trend_history"), 2)
        self.assertEqual(self.scalar("SELECT subtitle FROM trends"), "Артист 1")

    def test_manual_cover_overrides_source_cover(self):
        payload = build_payload("yandex_music", [{
            "position": 1,
            "title": "Billie Jean",
            "artists": ["Michael Jackson"],
            "cover_url": "https://example.com/wrong.jpg",
        }], week=W1)
        local_cover = "/media/covers/manual-billie-jean.jpg"
        with patch("database.load_outbox.localize_image", return_value=local_cover) as localized:
            self.load(payload)
        localized.assert_called_once_with(
            "https://is1-ssl.mzstatic.com/image/thumb/Music115/v4/32/4f/fd/"
            "324ffda2-9e51-8f6a-0c2d-c6fd2b41ac55/074643811224.jpg/600x600bb.jpg"
        )
        self.assertEqual(
            self.rows("SELECT cover_url, cover_source FROM trends"),
            [(local_cover, "manual")],
        )

    def test_external_id_links_steam_charts_and_title_links_epic(self):
        self.load(build_payload("steam", steam((1, 1)), week=W1))
        self.load(build_payload("steam_players", steam((7, 1)), week=W1))
        self.load(build_payload("epic_popular", [{"position": 2, "title": "Игра 1", "epic_offer_id": "e1",
                                                  "epic_namespace": "n", "epic_slug": "igra-1"}], week=W1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trends"), 1)
        self.assertEqual(
            sorted(self.rows("SELECT source, external_id FROM trend_source_items")),
            [("epic", "e1"), ("steam", "1001")],
        )

    def test_renamed_object_is_found_by_external_id(self):
        self.load(build_payload("steam", steam((1, 1)), week=W1))
        renamed = [{"position": 1, "title": "Игра 1: Remastered", "steam_app_id": 1001, "tags": []}]
        self.load(build_payload("steam", renamed, week=W2))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trends"), 1)

    def test_two_entries_of_one_object_keep_best_position(self):
        payload = build_payload("steam", steam((1, 1)), week=W1)
        twin = dict(payload["entries"][0], position=5, match_key="другой ключ")
        payload["entries"].append(twin)
        message = self.load(payload)
        self.assertIn("пропущено повторов: 1", message)
        self.assertEqual(self.rows("SELECT position FROM trend_history"), [(1,)])

    def test_failed_run_does_not_replace_success(self):
        self.load(build_payload("vk", tracks((1, 1)), week=W1))
        message = self.load(build_failure_payload("vk", "cookies", week=W1))
        self.assertIn("уже собрана", message)
        self.assertEqual(self.scalar("SELECT status FROM chart_runs"), "success")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trend_history"), 1)

    def test_failure_then_success(self):
        self.load(build_failure_payload("vk", "cookies", week=W1))
        self.assertEqual(self.rows("SELECT status, error FROM chart_runs"), [("failed", "cookies")])
        self.load(build_payload("vk", tracks((1, 1)), week=W1))
        self.assertEqual(self.rows("SELECT status, error FROM chart_runs"), [("success", None)])

    def test_genre_from_payload_is_set_once(self):
        payload = build_payload("zvuk", tracks((1, 1)), week=W1)
        payload["entries"][0]["genre"] = "Рок"
        self.load(payload)
        payload["entries"][0]["genre"] = "Поп"
        self.load(payload)
        self.assertEqual(self.scalar(
            "SELECT g.name FROM trends t JOIN genres g ON g.id = t.genre_id"), "Рок")

    def test_invalid_payload_is_rolled_back_entirely(self):
        from database.load_outbox import PayloadError
        bad_genre = build_payload("zvuk", tracks((1, 1), (2, 2)), week=W1)
        bad_genre["entries"][1]["genre"] = "Шансон"
        bad_week = build_payload("zvuk", tracks((1, 1)), week=W1)
        bad_week["week_start"] = "2026-10-07"
        bad_position = build_payload("zvuk", tracks((1, 1)), week=W1)
        bad_position["entries"][0]["position"] = 151
        for payload in (bad_genre, bad_week, bad_position, {"type": "unknown"}):
            with self.subTest(payload=str(payload)[:60]), self.assertRaises(PayloadError):
                self.load(payload)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM trends"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM chart_runs"), 0)

    def test_search_stats(self):
        self.load(build_payload("zvuk", tracks((1, 1)), week=W1))
        key = self.scalar("SELECT match_key FROM trends")
        stats = {"type": "search_stats", "week_start": W1.isoformat(), "entries": [
            {"category": "music", "match_key": key, "query": "артист 1 трек 1", "search_count": 500},
            {"category": "music", "match_key": "нет такого", "query": "x", "search_count": 1},
        ]}
        self.assertIn("объектов нет в базе: 1", self.load(stats))
        stats["entries"][0]["search_count"] = 700
        self.load(stats)
        self.assertEqual(self.rows("SELECT search_count FROM trend_search_stats"), [(700,)])

    def test_game_audience_stats(self):
        self.load(build_payload("steam", steam((1, 1)), week=W1))
        key = self.scalar("SELECT match_key FROM trends")
        payload = {"type": "game_audience_stats", "week_start": W1.isoformat(), "entries": [{
            "match_key": key,
            "source_title": "Game One",
            "source_category_id": "game-one",
            "source_url": "https://whatstat.ru/twitch/categories/game-one",
            "position": 1,
            "average_viewers": 12_345,
        }]}
        self.load(payload)
        self.assertEqual(
            self.rows("SELECT position, average_viewers FROM game_audience_stats"),
            [(1, 12_345)],
        )

    def test_game_audience_stats_create_a_whatstat_only_game(self):
        payload = {"type": "game_audience_stats", "week_start": W1.isoformat(), "entries": [{
            "match_key": "grand theft auto vi",
            "source_title": "Grand Theft Auto VI",
            "source_category_id": "gta-vi",
            "source_url": "https://whatstat.ru/twitch/categories/gta-vi",
            "position": 1,
            "average_viewers": 500_000,
        }]}

        self.load(payload)

        self.assertEqual(
            self.rows("""SELECT t.title, s.position, s.average_viewers
                         FROM game_audience_stats s JOIN trends t ON t.id = s.trend_id"""),
            [("Grand Theft Auto VI", 1, 500_000)],
        )

    def test_twitch_weekly_metrics_are_saved(self):
        channel = {
            "position": 1, "channel": "Streamer", "slug": "streamer",
            "total_followers": 100_000, "hours_streamed": 40.5,
            "average_viewers": 2_000, "peak_viewers": 5_000,
            "hours_watched": 81_000, "followers_gained": 500,
            "followers_per_hour": 12.346,
        }
        self.load(build_payload("twitch", [channel], week=W1))
        self.assertEqual(
            self.rows("SELECT hours_watched, average_viewers, followers_gained FROM twitch_weekly_stats"),
            [(81_000, 2_000, 500)],
        )

    def test_twitch_audience_weights_apply_from_december_7_in_ranking_and_details(self):
        from backend.repository import trend

        audience = {
            "position": 1, "channel": "Audience", "slug": "audience",
            "total_followers": 100_000, "hours_streamed": 40,
            "average_viewers": 2_000, "peak_viewers": 5_000,
            "hours_watched": 80_000, "followers_gained": 500,
            "followers_per_hour": 12.5,
        }
        growth = {
            **audience, "position": 2, "channel": "Growth", "slug": "growth",
            "total_followers": 200_000, "hours_streamed": 50,
            "average_viewers": 1_000, "peak_viewers": 2_000,
            "hours_watched": 50_000, "followers_gained": 1_000,
            "followers_per_hour": 20,
        }
        previous, effective = date(2026, 11, 30), date(2026, 12, 7)
        for week in (previous, effective):
            self.load(build_payload("twitch", [audience, growth], week=week))
        self.refresh()

        trend_id = self.scalar("SELECT id FROM trends WHERE title = 'Audience'")
        cases = (
            (previous, 58.20, [0.30, 0.20, 0.20, 0.10, 0.10, 0.05, 0.05]),
            (effective, 72.75, [0.40, 0.25, 0.10, 0.10, 0.05, 0.05, 0.05]),
        )
        for week, score, weights in cases:
            with self.subTest(week=week):
                item = trend(self.conn, trend_id, week)
                self.assertEqual(item["score"], score)
                self.assertEqual(
                    [component["weight"] for component in item["scoreBreakdown"]["components"]],
                    weights,
                )

    def test_load_outbox_moves_good_files_and_keeps_bad(self):
        from database.load_outbox import load_outbox
        with tempfile.TemporaryDirectory() as tmp:
            outbox = Path(tmp)
            (outbox / "a.json").write_text(json.dumps(build_payload("zvuk", tracks((1, 1)), week=W1),
                                                      ensure_ascii=False), encoding="utf-8")
            (outbox / "b.json").write_text("{не json", encoding="utf-8")
            loaded, failed = load_outbox(self.conn, outbox, log=lambda message: None)
            self.assertEqual([p.name for p in loaded], ["a.json"])
            self.assertEqual([p.name for p in failed], ["b.json"])
            self.assertTrue((outbox / "loaded" / "a.json").exists())
            self.assertTrue((outbox / "b.json").exists())
        # Рейтинг пересчитан автоматически.
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM v_category_top_latest"), 1)


class RankingTests(DatabaseTestCase):
    """Музыка: min_charts = 2, поэтому объект из одного чарта в общий топ не попадает."""

    def setUp(self):
        super().setUp()
        # Неделя 1: трек 1 — 1-е и 3-е места, трек 2 — 2-е и 1-е, трек 3 только в одном чарте.
        self.load(build_payload("zvuk", tracks((1, 1), (2, 2), (3, 3)), week=W1))
        self.load(build_payload("vk", tracks((1, 2), (3, 1)), week=W1))
        # Неделя 2: трек 1 вырос до первого места везде, появился трек 4.
        self.load(build_payload("zvuk", tracks((1, 1), (2, 4), (3, 2)), week=W2))
        self.load(build_payload("vk", tracks((1, 1), (2, 4), (5, 2)), week=W2))
        self.load(build_failure_payload("shazam", "сбой", week=W2))
        self.refresh()

    def top(self, week):
        return self.rows(
            "SELECT title, rank, avg_position, chart_count, charts_collected, prev_rank, rank_change, "
            "peak_rank, weeks_in_top, is_new FROM v_category_top WHERE category = 'music' "
            "AND week_start = %s ORDER BY rank", (week,))

    def test_average_position_and_min_charts(self):
        week1 = self.top(W1)
        self.assertEqual([(r[0], r[1], float(r[2]), r[3]) for r in week1],
                         [("Трек 2", 1, 1.5, 2), ("Трек 1", 2, 2.0, 2)])

    def test_dynamics_and_failed_chart_is_not_counted(self):
        week2 = {r[0]: r for r in self.top(W2)}
        self.assertEqual(list(week2), ["Трек 1", "Трек 4", "Трек 2"])
        track1 = week2["Трек 1"]
        self.assertEqual(track1[4], 2)                       # провал Shazam не учитывается
        self.assertEqual((track1[5], track1[6]), (2, 1))     # было 2-е место, рост на 1
        self.assertEqual((track1[7], track1[8]), (1, 2))     # пик 1, две недели в топе
        self.assertTrue(week2["Трек 4"][9])                  # новинка
        self.assertIsNone(week2["Трек 4"][5])
        self.assertEqual(week2["Трек 2"][6], -2)             # падение с 1-го на 3-е

    def test_latest_main_feed_and_history(self):
        latest = self.rows("SELECT DISTINCT week_start FROM v_category_top_latest")
        self.assertEqual(latest, [(W2,)])
        key = self.scalar("SELECT match_key FROM trends WHERE title = 'Трек 2'")
        self.load({"type": "search_stats", "week_start": W2.isoformat(), "entries": [
            {"category": "music", "match_key": key, "query": "q", "search_count": 10_000}]})
        self.refresh()
        feed = self.rows("SELECT feed_rank, title, search_count FROM v_main_feed ORDER BY feed_rank")
        self.assertEqual(feed[0][1], "Трек 1")  # Wordstat весит 3% и не перекрывает лидерство в чартах
        trend = self.scalar("SELECT id FROM trends WHERE title = 'Трек 2'")
        history = self.rows("SELECT week_start, category_rank, search_count FROM v_trend_history "
                            "WHERE trend_id = %s ORDER BY week_start", (trend,))
        self.assertEqual(history, [(W1, 1, None), (W2, 3, 10_000)])

    def test_chart_top_prev_position(self):
        rows = self.rows("SELECT title, position, prev_position FROM v_chart_top "
                         "WHERE source = 'zvuk' AND week_start = %s ORDER BY position", (W2,))
        self.assertEqual(rows, [("Трек 1", 1, 1), ("Трек 4", 2, None), ("Трек 2", 3, 2)])

    def test_week_gap_breaks_prev_rank(self):
        self.load(build_payload("zvuk", tracks((1, 1)), week=W3 + timedelta(weeks=1)))
        self.load(build_payload("vk", tracks((1, 1)), week=W3 + timedelta(weeks=1)))
        self.refresh()
        row = self.rows("SELECT prev_rank, weeks_in_top FROM v_category_top_latest WHERE title = 'Трек 1'")
        self.assertEqual(row, [(None, 3)])

    def test_prepared_week_is_hidden_until_refresh(self):
        future = W3
        self.load(build_payload("zvuk", tracks((1, 1)), week=future))
        self.load(build_payload("vk", tracks((1, 1)), week=future))
        self.assertEqual(
            self.rows("SELECT DISTINCT week_start FROM v_category_top_latest"),
            [(W2,)],
        )
        self.refresh()
        self.assertEqual(
            self.rows("SELECT DISTINCT week_start FROM v_category_top_latest"),
            [(future,)],
        )


    def test_repository_returns_published_weeks_feed_and_pagination(self):
        from backend import repository

        self.assertEqual(repository.weeks(self.conn), [W2.isoformat(), W1.isoformat()])
        self.assertTrue(repository.week_exists(self.conn, W1))
        self.assertFalse(repository.week_exists(self.conn, W3))

        latest = repository.feed(self.conn)
        self.assertEqual(latest["weekStart"], W2.isoformat())
        self.assertEqual([item["title"] for item in latest["global"]], ["Трек 1", "Трек 4", "Трек 2"])
        self.assertEqual([item["title"] for item in latest["new"]], ["Трек 4"])
        self.assertEqual([item["weeks"] for item in latest["legendary"]], [2, 2, 1])
        groups = {group["category"]["id"]: group["items"] for group in latest["top3"]}
        self.assertEqual([item["rank"] for item in groups["music"]], [1, 2, 3])
        self.assertEqual(groups["games"], [])

        historical = repository.feed(self.conn, W1)
        self.assertEqual(historical["weekStart"], W1.isoformat())
        self.assertEqual([item["title"] for item in historical["global"]], ["Трек 2", "Трек 1"])
        self.assertEqual(repository.main_trends(self.conn, 1, 1, W1), {
            "items": historical["global"][1:], "limit": 1, "offset": 1,
        })
        self.assertIsNone(repository.feed(self.conn, W3)["weekStart"])

    def test_repository_filters_genres_and_sorts_category_results(self):
        from backend import repository

        self.conn.execute(
            """UPDATE trends SET genre_id = (SELECT id FROM genres WHERE category = 'music' AND name = %s)
               WHERE title = %s""",
            ("Рок", "Трек 2"),
        )
        self.assertIn("Рок", next(c["genres"] for c in repository.categories(self.conn) if c["id"] == "music"))
        filtered = repository.category_trends(self.conn, "music", "popular", ["Рок"], limit=1, week=W1)
        self.assertEqual(filtered["weekStart"], W1.isoformat())
        self.assertEqual([(item["title"], item["rank"]) for item in filtered["items"]], [("Трек 2", 1)])
        self.assertEqual(filtered["items"][0]["genres"], ["Рок"])

        newest = repository.category_trends(self.conn, "music", "new", [])
        rising = repository.category_trends(self.conn, "music", "rising", [], limit=1, offset=1)
        self.assertEqual(newest["items"][0]["title"], "Трек 4")
        self.assertEqual(rising["items"][0]["title"], "Трек 2")
        self.assertEqual(repository.category_trends(self.conn, "music", "popular", ["Поп"], week=W1), {
            "weekStart": W1.isoformat(), "items": [], "limit": 100, "offset": 0,
        })

    def test_repository_trend_details_use_selected_week_and_preserve_history_gaps(self):
        from backend import repository

        for source in ("zvuk", "vk"):
            self.load(build_payload(source, tracks((1, 2)), week=W3))
            self.load(build_payload(source, tracks((1, 1)), week=W4))
        key = self.scalar("SELECT match_key FROM trends WHERE title = 'Трек 1'")
        self.load({"type": "search_stats", "week_start": W1.isoformat(), "entries": [
            {"category": "music", "match_key": key, "query": "q", "search_count": 250},
        ]})
        self.refresh()

        trend_id = self.scalar("SELECT id FROM trends WHERE title = 'Трек 1'")
        unpublished_id = self.scalar("SELECT id FROM trends WHERE title = 'Трек 3'")
        self.assertTrue(repository.published_trend_exists(self.conn, trend_id))
        self.assertFalse(repository.published_trend_exists(self.conn, unpublished_id))
        sitemap_ids, _ = repository.sitemap_entries(self.conn)
        self.assertIn(trend_id, sitemap_ids)
        self.assertNotIn(unpublished_id, sitemap_ids)

        latest = repository.trend(self.conn, trend_id)
        historical = repository.trend(self.conn, trend_id, W1)
        self.assertEqual((latest["weekStart"], latest["rank"], latest["isBack"]), (W4.isoformat(), 1, True))
        self.assertEqual((historical["weekStart"], historical["rank"]), (W1.isoformat(), 2))
        self.assertEqual(historical["searchCount"], 250)
        breakdown = historical["scoreBreakdown"]
        self.assertEqual((breakdown["auxiliary"]["label"], breakdown["auxiliary"]["position"]), ("Wordstat", 1))
        self.assertEqual(
            {item["label"]: item["position"] for item in breakdown["components"]},
            {"VK Музыка": 3, "Звук": 1},
        )
        self.assertEqual(latest["history"], historical["history"])
        points = {point["weekStart"]: point for point in latest["history"]}
        self.assertIsNone(points[W3.isoformat()]["rank"])
        self.assertIsNone(points[W3.isoformat()]["score"])
        self.assertIsNone(repository.trend(self.conn, trend_id, W3))
        self.assertIsNone(repository.trend(self.conn, unpublished_id))
        self.assertIsNone(repository.trend_history(self.conn, -1))


class GameRankingTests(DatabaseTestCase):
    def test_games_use_best_chart_and_whatstat_instead_of_wordstat(self):
        self.load(build_payload("steam", steam((1, 1)), week=W1))
        self.load(build_payload("steam_players", steam((1, 2)), week=W1))
        keys = dict(self.rows("SELECT title, match_key FROM trends WHERE category = 'games'"))
        self.load({"type": "search_stats", "week_start": W1.isoformat(), "entries": [
            {"category": "games", "match_key": keys["Игра 1"], "query": "game one", "search_count": 1_000_000},
            {"category": "games", "match_key": keys["Игра 2"], "query": "game two", "search_count": 1},
        ]})
        self.load({"type": "game_audience_stats", "week_start": W1.isoformat(), "entries": [
            {"match_key": keys["Игра 1"], "source_title": "Game One", "source_category_id": "one",
             "source_url": "https://whatstat.ru/twitch/categories/one", "position": 2,
             "average_viewers": 100},
            {"match_key": keys["Игра 2"], "source_title": "Game Two", "source_category_id": "two",
             "source_url": "https://whatstat.ru/twitch/categories/two", "position": 1,
             "average_viewers": 10_000},
        ]})
        self.refresh()

        rows = self.rows(
            "SELECT title, rank, source_score, wordstat_score, chart_count "
            "FROM v_category_top_latest WHERE category = 'games' ORDER BY rank"
        )
        self.assertEqual(rows[0][0], "Игра 2")
        self.assertEqual(rows[1][0], "Игра 1")
        self.assertEqual(rows[0][2:], (100, 100, 1))
        self.assertEqual(rows[1][2:], (100, 0, 1))

    def test_future_whatstat_only_games_use_80_percent_but_store_games_do_not(self):
        self.load(build_payload("steam", steam((1, 1)), week=W1))
        self.load(build_payload("steam", steam((1, 2)), week=W4))
        keys = dict(self.rows("SELECT title, match_key FROM trends WHERE category = 'games'"))
        self.load({"type": "game_audience_stats", "week_start": W4.isoformat(), "entries": [
            {"match_key": "grand theft auto vi", "source_title": "Grand Theft Auto VI",
             "source_category_id": "gta6", "source_url": "https://whatstat/gta6",
             "position": 1, "average_viewers": 15_000},
            {"match_key": keys["Игра 1"], "source_title": "Игра 1",
             "source_category_id": "game1", "source_url": "https://whatstat/game1",
             "position": 2, "average_viewers": 10_000},
            {"match_key": keys["Игра 2"], "source_title": "Игра 2",
             "source_category_id": "game2", "source_url": "https://whatstat/game2",
             "position": 3, "average_viewers": 100},
        ]})
        self.refresh()

        rows = self.rows(
            """SELECT title, rank, score, source_score, wordstat_score, chart_count
               FROM v_category_top_latest WHERE category = 'games' ORDER BY rank"""
        )

        self.assertEqual(rows[0], ("Grand Theft Auto VI", 1, 100, 0, 100, 0))
        self.assertEqual(rows[1][0:4], ("Игра 2", 2, 65, 100))
        self.assertEqual(rows[2][0], "Игра 1")
        self.assertEqual(rows[2][5], 0)

        from backend import repository

        games = repository.category_trends(self.conn, "games", "popular", [], week=W4)["items"]
        detail_by_title = {
            game["title"]: repository.trend(self.conn, int(game["key"]), W4)["scoreBreakdown"]
            for game in games
        }
        whatstat_only = detail_by_title["Grand Theft Auto VI"]
        self.assertEqual(whatstat_only["components"], [])
        self.assertEqual(whatstat_only["auxiliary"], {"label": "Whatstat", "position": 1, "value": 100.0})
        self.assertEqual(whatstat_only["weights"], {"source": 0.0, "auxiliary": 1.0})
        self.assertEqual(detail_by_title["Игра 1"]["weights"], {"source": 0.0, "auxiliary": 0.35})
        with_chart = detail_by_title["Игра 2"]
        self.assertEqual(with_chart["weights"], {"source": 0.65, "auxiliary": 0.35})
        self.assertEqual(
            [(source["position"], source["value"]) for source in with_chart["components"]],
            [(1, 100.0)],
        )


class SeedTests(DatabaseTestCase):
    def test_seed_fills_every_category_within_limits(self):
        from database.seed import seed
        seed(self.conn, weeks=4, random_seed=3, last_week=W3)
        rows = dict(self.rows("SELECT category, MAX(rank) FROM v_category_top_latest GROUP BY category"))
        self.assertEqual(set(rows), {"music", "games", "movies", "streamers"})
        limits = dict(self.rows("SELECT category, top_limit FROM category_settings"))
        for category, max_rank in rows.items():
            self.assertLessEqual(max_rank, limits[category])
        self.assertGreater(self.scalar("SELECT COUNT(*) FROM trend_search_stats"), 0)

    def test_wordstat_batch_skips_games(self):
        from database.seed import seed
        from parser.wordstat_batch import pending_trends
        seed(self.conn, weeks=1, random_seed=3, last_week=W3)
        self.conn.execute("DELETE FROM trend_search_stats")
        pending = pending_trends(self.conn, W3)
        self.assertEqual(len(pending), self.scalar(
            "SELECT COUNT(DISTINCT trend_id) FROM v_chart_entries "
            "WHERE week_start = %s AND category <> 'games'", (W3,)))
        self.conn.execute("UPDATE trends SET search_query = 'своя фраза' WHERE match_key = %s",
                          (pending[0]["match_key"],))
        self.assertEqual(pending_trends(self.conn, W3)[0]["query"], "своя фраза")


if __name__ == "__main__":
    unittest.main()
