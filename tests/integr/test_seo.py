from datetime import date, datetime, timedelta, timezone
import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from fastapi.testclient import TestClient

from backend.app import app, database
from backend.seo import (
    CATEGORY_META,
    PUBLIC_PATHS,
    SITE_URL,
    SITEMAP_NAMESPACE,
    category_html,
    sitemap_xml,
    spa_html,
    trend_html,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
INDEX_HTML = '<!doctype html><html><head><title>В Чарте</title></head><body><div id="root"></div><script src="/assets/app.js"></script></body></html>'
PUBLISHED_WEEKS = ["2026-11-30", "2026-11-16", "2026-11-09"]
FEED = {
    "weekStart": "2026-11-16",
    "global": [
        {
            "key": "7",
            "rank": 1,
            "title": "Настоящий лидер",
            "subtitle": "Автор & соавтор",
        }
    ],
    "top3": [
        {
            "category": {"id": "music", "label": "Музыка"},
            "items": [
                {
                    "key": "8",
                    "rank": 2,
                    "title": "Второй трек",
                    "subtitle": "Исполнитель",
                }
            ],
        }
    ],
}


def initial_data(html):
    return json.loads(html.split("window.__VCHARTE_INITIAL_DATA__=", 1)[1].split("</script>", 1)[0])


class SeoDocumentTests(unittest.TestCase):
    def setUp(self):
        app.dependency_overrides[database] = lambda: object()

    def tearDown(self):
        app.dependency_overrides.clear()

    def test_robots_allows_public_pages_and_points_to_sitemap(self):
        content = (PROJECT_ROOT / "frontend" / "public" / "robots.txt").read_text(
            encoding="utf-8"
        )
        self.assertIn("User-agent: *", content)
        self.assertIn("Allow: /", content)
        self.assertIn("Disallow: /api/", content)
        self.assertIn(f"Sitemap: {SITE_URL}/sitemap.xml", content)
        rules = [
            (kind == "Allow", path)
            for kind, path in (line.split(": ", 1) for line in content.splitlines() if ": " in line)
            if kind in {"Allow", "Disallow"}
        ]
        for path, expected in {
            "/trend/8634": True,
            "/api/v1/trends/8634": True,
            "/api/v1/trends/8599?week=2026-12-14": True,
            "/api/v1/weeks?category=music": True,
            "/api/v1/feed": True,
            "/api/v1/feed?week=2026-12-14": True,
            "/api/v1/categories/games/trends?sort=popular&limit=100": True,
            "/api/v1/categories/movies/trends": True,
            "/api/v1/internal/publish-rankings": False,
            "/api/v1/auth/me": False,
            "/api/v1/admin": False,
            "/api/v1/weeks-private": False,
        }.items():
            with self.subTest(path=path):
                matches = [
                    (len(rule), allow) for allow, rule in rules
                    if re.match(re.escape(rule.removesuffix("$")).replace(r"\*", ".*")
                                + ("$" if rule.endswith("$") else ""), path)
                ]
                self.assertEqual(max(matches)[1], expected)

    @patch("backend.app.repository.trend", return_value={"key": "8634"})
    def test_api_responses_have_noindex(self, trend):
        client = TestClient(app)
        response = client.get("/api/v1/trends/8634")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex")
        trend.return_value = None
        response = client.get("/api/v1/trends/999999")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex")

    def test_sitemap_contains_only_public_absolute_urls(self):
        root = ElementTree.fromstring(sitemap_xml([7, 42]))
        locations = [
            node.text
            for node in root.findall(f"{{{SITEMAP_NAMESPACE}}}url/{{{SITEMAP_NAMESPACE}}}loc")
        ]
        self.assertEqual(
            locations,
            [
                *(f"{SITE_URL}{path}" for path in PUBLIC_PATHS),
                f"{SITE_URL}/trend/7",
                f"{SITE_URL}/trend/42",
            ],
        )
        self.assertTrue(all(url.startswith("https://vcharte.com/") for url in locations))
        self.assertFalse(
            any(
                "/api/" in url or "/auth" in url or "/login" in url
                for url in locations
            )
        )
        self.assertNotIn(b"lastmod", sitemap_xml([7]))

    @patch("backend.app.repository.sitemap_entries")
    def test_sitemap_endpoint_serializes_only_known_dates(self, entries):
        publication = datetime(2026, 12, 21, 0, 0, tzinfo=timezone(timedelta(hours=3)))
        entries.return_value = ([11, 12], {
            "/": publication,
            "/category/music": publication,
            "/trend/11": publication,
        })
        response = TestClient(app).get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/xml")
        self.assertNotIn("X-Robots-Tag", response.headers)
        ns = {"s": SITEMAP_NAMESPACE}
        actual = {
            url.findtext("s:loc", namespaces=ns): url.findtext("s:lastmod", namespaces=ns)
            for url in ElementTree.fromstring(response.content).findall("s:url", ns)
        }
        self.assertEqual(set(actual), {
            *(f"{SITE_URL}{path}" for path in PUBLIC_PATHS),
            f"{SITE_URL}/trend/11", f"{SITE_URL}/trend/12",
        })
        self.assertEqual(
            {path: value for path, value in actual.items() if value is not None},
            {f"{SITE_URL}{path}": "2026-12-20T21:00:00+00:00" for path in entries.return_value[1]},
        )
        entries.assert_called_once()

    def test_home_prerender_contains_real_ranking_and_safe_initial_data(self):
        rendered = spa_html(INDEX_HTML, FEED)
        self.assertIn("<h1>Всё, что сейчас обсуждают", rendered)
        self.assertIn("Настоящий лидер", rendered)
        self.assertIn('href="/trend/7"', rendered)
        self.assertIn('<li class="seo-ranking-card">', rendered)
        self.assertIn('<a class="seo-ranking-link" href="/trend/7">', rendered)
        self.assertIn("Автор &amp; соавтор", rendered)
        self.assertIn("window.__VCHARTE_INITIAL_DATA__", rendered)
        self.assertEqual(initial_data(rendered), {"homeFeed": FEED})
        self.assertIn('<meta name="description"', rendered)
        self.assertNotIn("data-state--error", rendered)
        self.assertNotIn("Не удалось загрузить данные", rendered)
        self.assertIn("В ЧАРТЕ — рейтинги музыки, игр, фильмов и стримеров", rendered)
        self.assertIn("Музыкальные чарты, популярные игры и фильмы, топ стримеров", rendered)

        hostile = {**FEED, "global": [{**FEED["global"][0], "title": "</script>"}]}
        self.assertNotIn("</script></strong>", spa_html(INDEX_HTML, hostile))

    @patch("backend.app.load_frontend_index", return_value=INDEX_HTML)
    @patch("backend.app.repository.feed", return_value=FEED)
    def test_home_web_route_returns_prerendered_html(self, feed, load_index):
        response = TestClient(app).get("/web/home")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertNotIn("X-Robots-Tag", response.headers)
        self.assertIn("Настоящий лидер", response.text)
        self.assertIn("<h1>", response.text)
        self.assertIn('<a class="seo-ranking-link" href="/trend/7">', response.text)
        self.assertNotIn("data-state--error", response.text)
        feed.assert_called_once()
        load_index.assert_called_once()

    def test_category_html_contains_ranking_links_and_unique_metadata(self):
        ranking = {"weekStart": "2026-11-16", "items": FEED["global"]}
        rendered = category_html(INDEX_HTML, "games", "Игры", ranking, weeks=PUBLISHED_WEEKS)
        self.assertEqual(initial_data(rendered), {
            "category:games": ranking, "publishedWeeks:games": PUBLISHED_WEEKS,
        })
        self.assertIn("<h1>Игры</h1>", rendered)
        self.assertIn("Настоящий лидер", rendered)
        self.assertIn('href="/trend/7"', rendered)
        self.assertIn("Топ игр недели — рейтинг популярных игр | В ЧАРТЕ", rendered)
        self.assertIn("Популярные игры в еженедельном рейтинге", rendered)
        self.assertIn(
            '<link rel="canonical" href="https://vcharte.com/category/games">',
            rendered,
        )
        self.assertIn('property="og:title"', rendered)
        self.assertNotIn("data-state--error", rendered)

    def test_public_pages_have_unique_titles_and_descriptions(self):
        home = spa_html(INDEX_HTML, FEED)
        pages = [home] + [
            category_html(INDEX_HTML, key, label, {"weekStart": "2026-11-16", "items": []}, weeks=[])
            for key, label in {
                "music": "Музыка", "movies": "Фильмы",
                "games": "Игры", "streamers": "Стримеры",
            }.items()
        ]
        titles = [page.split("<title>", 1)[1].split("</title>", 1)[0] for page in pages]
        descriptions = [
            page.split('<meta name="description" content="', 1)[1].split('">', 1)[0]
            for page in pages
        ]
        self.assertEqual(len(titles), len(set(titles)))
        self.assertEqual(len(descriptions), len(set(descriptions)))
        self.assertEqual(len(CATEGORY_META), 4)

    def test_position_is_dated_when_selected_week_is_not_the_latest_release(self):
        history = [
            {"weekStart": "2026-11-16", "rank": 84},
            {"weekStart": "2026-11-23", "rank": 86},
            {"weekStart": "2026-11-30", "rank": None},
        ]
        item = {**FEED["global"][0], "sphere": "games", "categoryLabel": "Игры",
                "peak": 84, "weeks": 2, "history": history, **history[1]}
        rendered = trend_html(INDEX_HTML, item)
        self.assertIn("Сейчас вне чарта", rendered)
        self.assertIn("Последняя позиция за 23–29 ноября 2026</dt><dd>#86", rendered)
        self.assertIn("сейчас вне чарта, последняя позиция за 23–29 ноября 2026 — #86", rendered)
        self.assertNotIn("Текущая позиция", rendered)
        older = trend_html(INDEX_HTML, {**item, **history[0]}, date(2026, 11, 16))
        self.assertIn("Позиция за 16–22 ноября 2026</dt><dd>#84", older)
        self.assertNotIn("Последняя позиция", older)
        history.append({"weekStart": "2026-12-07", "rank": 33})
        returned = trend_html(INDEX_HTML, {**item, **history[-1]})
        self.assertIn("Текущая позиция</dt><dd>#33", returned)
        self.assertNotIn("Сейчас вне чарта", trend_html(INDEX_HTML, item))

    def test_trend_html_contains_facts_history_links_and_metadata(self):
        item = {
            **FEED["global"][0],
            "sphere": "games",
            "categoryLabel": "Игры",
            "peak": 1,
            "weeks": 4,
            "cover": "/media/covers/example.jpg",
            "history": [{"weekStart": "2026-11-16", "rank": 1}],
        }
        rendered = trend_html(INDEX_HTML, item)
        self.assertEqual(initial_data(rendered), {"trend:7": item})
        self.assertEqual(
            initial_data(trend_html(INDEX_HTML, item, date(2026, 11, 16))),
            {"trend:7:2026-11-16": item},
        )
        self.assertIn("<h1>Настоящий лидер</h1>", rendered)
        self.assertIn("Настоящий лидер — Автор &amp; соавтор — популярность", rendered)
        self.assertIn("Текущая позиция</dt><dd>#1", rendered)
        self.assertIn("Лучшее место</dt><dd>#1", rendered)
        self.assertIn("Недель в рейтинге</dt><dd>4", rendered)
        self.assertIn("История позиций", rendered)
        self.assertIn('href="/category/games"', rendered)
        self.assertIn(
            '<link rel="canonical" href="https://vcharte.com/trend/7">', rendered
        )
        self.assertIn('content="https://vcharte.com/media/covers/example.jpg"', rendered)

    def test_trend_facts_use_selected_week_and_preserve_missing_values(self):
        item = {
            **FEED["global"][0], "sphere": "streamers", "categoryLabel": "Стримеры",
            "weekStart": "2026-11-23", "rank": 4, "prevRank": 7, "peak": 4, "weeks": 2,
            "score": 62.25, "genres": ["Игры", "<Разговоры>"],
            "history": [{"weekStart": "2026-11-16", "rank": 7},
                        {"weekStart": "2026-11-23", "rank": 4},
                        {"weekStart": "2026-11-30", "rank": None}],
            "scoreBreakdown": {
                "components": [{"label": "Средние зрители", "position": 11, "value": 82.4}],
                "auxiliary": {"label": "Wordstat", "position": 42, "value": 0.0},
            },
        }
        rendered = trend_html(INDEX_HTML, item)
        self.assertIn("Показатели за 23–29 ноября 2026", rendered)
        self.assertIn("Сейчас вне чарта", rendered)
        self.assertIn('Дебют</dt><dd><time datetime="2026-11-16">16/11/26</time>, место #7', rendered)
        self.assertIn("Изменение позиции за неделю</dt><dd>+3 (с #7 до #4)", rendered)
        self.assertIn("Итоговый рейтинг</dt><dd>62.3", rendered)
        self.assertIn("Средние зрители</dt><dd>Позиция: #11 → 82.40 балла", rendered)
        self.assertIn("Wordstat</dt><dd>Позиция: #42 → 0.00 балла", rendered)
        self.assertIn("Жанры: Игры, &lt;Разговоры&gt;", rendered)
        self.assertEqual(initial_data(rendered), {"trend:7": item})

        older = trend_html(INDEX_HTML, {**item, "weekStart": "2026-11-16", "rank": 7,
                                      "prevRank": None, "score": None, "scoreBreakdown": None})
        self.assertNotIn("Изменение позиции за неделю", older)
        self.assertNotIn("Итоговый рейтинг", older)
        self.assertNotIn("Разбивка рейтинга по источникам", older)

    @patch("backend.app.load_frontend_index", return_value=INDEX_HTML)
    @patch("backend.app.repository.weeks", return_value=PUBLISHED_WEEKS)
    @patch("backend.app.repository.category_trends", return_value={"weekStart": "2026-11-16", "items": []})
    def test_web_routes_reject_unknown_category_and_trend(self, category_trends, weeks, load_index):
        client = TestClient(app)
        self.assertEqual(client.get("/web/category/music").status_code, 200)
        self.assertEqual(client.get("/web/category/unknown").status_code, 404)
        item = {
            **FEED["global"][0],
            "sphere": "games",
            "categoryLabel": "Игры",
            "peak": 1,
            "weeks": 4,
            "cover": None,
            "history": [],
        }
        with patch("backend.app.repository.trend", return_value=item):
            self.assertEqual(client.get("/web/trend/7").status_code, 200)
        with patch("backend.app.repository.trend", return_value=None):
            self.assertEqual(client.get("/web/trend/999999").status_code, 404)

    @patch("backend.app.load_frontend_index", return_value=INDEX_HTML)
    @patch("backend.app.repository.weeks", return_value=PUBLISHED_WEEKS)
    @patch("backend.app.repository.category_trends")
    def test_published_archive_graph_and_canonical(self, category_trends, weeks, load_index):
        historic = {"weekStart": "2026-11-16", "items": FEED["global"]}
        category_trends.return_value = historic
        client = TestClient(app)
        for category in CATEGORY_META:
            path = f"/category/{category}"
            route = "/web" + path
            with self.subTest(category=category):
                current = client.get(route)
                self.assertIn(f'href="{path}?week=2026-11-16"', current.text)
                archive = current.text.split('<nav aria-label="Архив по неделям">', 1)[1].split("</nav>", 1)[0]
                self.assertIn(f'href="{path}" aria-current="page"', archive)
                self.assertIn(f'href="{path}?week=2026-11-09"', archive)
                self.assertEqual(archive.count("<a "), 3)
                middle = client.get(f"{route}?week=2026-11-16")
                self.assertEqual(middle.status_code, 200)
                self.assertEqual(category_trends.call_args.kwargs["week"], date(2026, 11, 16))
                self.assertEqual(initial_data(middle.text)[f"category:{category}:2026-11-16"], historic)
                self.assertIn(f'rel="canonical" href="{SITE_URL}{path}?week=2026-11-16"', middle.text)
                self.assertIn(f'href="{path}?week=2026-11-09"', middle.text)
                self.assertIn(f'href="{path}">Следующая неделя', middle.text)
                self.assertIn(f'href="{path}?week=2026-11-16" aria-current="page"', middle.text)
                self.assertNotIn("?week=2026-11-30", middle.text)
                self.assertNotIn("2026-11-23", middle.text)
                oldest = client.get(f"{route}?week=2026-11-09")
                self.assertNotIn("Предыдущая неделя", oldest.text)
                self.assertIn(f'href="{path}?week=2026-11-16"', oldest.text)
                latest_alias = client.get(f"{route}?week=2026-11-30")
                self.assertIn(f'rel="canonical" href="{SITE_URL}{path}"', latest_alias.text)
                for query in ("week=2026-11-23", "week=invalid", "week=", "week=2026-11-16&week=2026-11-09"):
                    self.assertEqual(client.get(f"{route}?{query}").status_code, 404)

    @patch("backend.app.repository.weeks", return_value=PUBLISHED_WEEKS)
    def test_api_exposes_published_weeks_for_requested_category(self, weeks):
        response = TestClient(app).get("/api/v1/weeks?category=movies")
        self.assertEqual(response.json(), PUBLISHED_WEEKS)
        self.assertEqual(weeks.call_args.args[1], "movies")
        self.assertEqual(TestClient(app).get("/api/v1/weeks?category=unknown").status_code, 404)

    @patch("backend.app.repository.published_trend_exists")
    def test_legacy_redirects_go_directly_to_published_canonical(self, exists):
        exists.side_effect = lambda conn, trend_id: trend_id in {7, 11582, 8103}
        client = TestClient(app)
        for path, target in (
            ("/web/legacy-trend/7", 7),
            ("/web/legacy-trend/8009", 11582),
            ("/web/legacy-trend/8173", 8103),
            ("/web/trend/8009", 11582),
            ("/web/trend/8173", 8103),
        ):
            with self.subTest(path=path):
                response = client.get(path, follow_redirects=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["location"], f"{SITE_URL}/trend/{target}")
        for trend_id in (8163, 999999, 2**63):
            response = client.get(f"/web/legacy-trend/{trend_id}", follow_redirects=False)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("location", response.headers)
        exists.return_value = False
        exists.side_effect = None
        self.assertEqual(client.get("/web/legacy-trend/8009", follow_redirects=False).status_code, 404)
        self.assertEqual(client.get("/feed", follow_redirects=False).status_code, 404)

    @patch("backend.app.repository.feed", return_value=FEED)
    def test_feed_api_remains_json(self, feed):
        response = TestClient(app).get("/api/v1/feed")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), FEED)


if __name__ == "__main__":
    unittest.main()
