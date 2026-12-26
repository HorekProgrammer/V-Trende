"""Search-engine discovery documents for the public website."""

from __future__ import annotations

import html
import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from xml.etree import ElementTree


SITE_URL = "https://vcharte.com"
PUBLIC_PATHS = (
    "/",
    "/category/music",
    "/category/movies",
    "/category/games",
    "/category/streamers",
)
SITEMAP_NAMESPACE = "http://www.sitemaps.org/schemas/sitemap/0.9"
CATEGORY_META = {
    "music": (
        "Популярные песни — музыкальный чарт недели | В ЧАРТЕ",
        "Музыкальный чарт недели: популярные песни и треки по данным музыкальных сервисов. Текущие позиции, изменения и история рейтинга.",
    ),
    "movies": (
        "Топ фильмов недели — рейтинг популярности | В ЧАРТЕ",
        "Топ популярных фильмов за неделю по данным Кинопоиска и зрительского интереса. Текущие позиции, изменения и история рейтинга.",
    ),
    "games": (
        "Топ игр недели — рейтинг популярных игр | В ЧАРТЕ",
        "Топ популярных игр за неделю по данным магазинных чартов и зрительской аудитории. Текущие позиции, изменения и история рейтинга.",
    ),
    "streamers": (
        "Топ стримеров недели — рейтинг популярных стримеров | В ЧАРТЕ",
        "Топ русскоязычных стримеров за неделю по статистике TwitchTracker и поисковому интересу. Позиции, изменения и история рейтинга.",
    ),
}
CATEGORY_CONTEXT = {
    "music": "Популярные песни и треки в музыкальных чартах недели.",
    "movies": "Популярные фильмы в еженедельном рейтинге зрительского интереса.",
    "games": "Популярные игры в еженедельном рейтинге по чартам и аудитории.",
    "streamers": "Популярные русскоязычные стримеры в еженедельном топе.",
}
PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIST_DIR = Path(
    os.getenv("FRONTEND_DIST_DIR", str(PROJECT_ROOT / "frontend" / "dist"))
)


def sitemap_xml(trend_ids: list[int], lastmods: dict[str, datetime] | None = None) -> bytes:
    """Build a sitemap with dates for recorded content changes."""
    ElementTree.register_namespace("", SITEMAP_NAMESPACE)
    root = ElementTree.Element(f"{{{SITEMAP_NAMESPACE}}}urlset")
    paths = [*PUBLIC_PATHS, *(f"/trend/{trend_id}" for trend_id in trend_ids)]
    for path in paths:
        url = ElementTree.SubElement(root, f"{{{SITEMAP_NAMESPACE}}}url")
        location = ElementTree.SubElement(url, f"{{{SITEMAP_NAMESPACE}}}loc")
        location.text = f"{SITE_URL}{path}"
        if lastmods and path in lastmods:
            lastmod = ElementTree.SubElement(url, f"{{{SITEMAP_NAMESPACE}}}lastmod")
            lastmod.text = lastmods[path].astimezone(timezone.utc).isoformat(timespec="seconds")
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def load_frontend_index() -> str:
    """Load the exact Vite shell whose assets are served by Nginx."""
    return (FRONTEND_DIST_DIR / "index.html").read_text(encoding="utf-8")


def _initial_data_script(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    payload = (
        payload.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return f"<script>window.__VCHARTE_INITIAL_DATA__={payload}</script>"


def _absolute_url(value: str | None) -> str | None:
    if not value:
        return None
    if value.startswith("https://"):
        return value
    if value.startswith("/"):
        return f"{SITE_URL}{value}"
    return None


def _metadata(
    index_html: str,
    *,
    title: str,
    description: str,
    canonical: str,
    image: str | None = None,
) -> str:
    escaped_title = html.escape(title, quote=True)
    escaped_description = html.escape(description, quote=True)
    escaped_canonical = html.escape(canonical, quote=True)
    index_html = index_html.replace(
        index_html[index_html.index("<title>"):index_html.index("</title>") + 8],
        f"<title>{escaped_title}</title>",
        1,
    )
    tags = [
        f'<meta name="description" content="{escaped_description}">',
        f'<link rel="canonical" href="{escaped_canonical}">',
        f'<meta property="og:title" content="{escaped_title}">',
        f'<meta property="og:description" content="{escaped_description}">',
        f'<meta property="og:url" content="{escaped_canonical}">',
        '<meta property="og:type" content="website">',
        '<meta property="og:site_name" content="В ЧАРТЕ">',
        '<meta property="og:locale" content="ru_RU">',
    ]
    absolute_image = _absolute_url(image)
    if absolute_image:
        tags.append(
            f'<meta property="og:image" content="{html.escape(absolute_image, quote=True)}">'
        )
    return index_html.replace("</head>", f"  {' '.join(tags)}\n  </head>", 1)


def _ranking(items: list[dict], heading: str) -> str:
    rows = []
    for item in items:
        trend_id = int(item["key"])
        rank = html.escape(str(item.get("rank", "")))
        title = html.escape(str(item.get("title", "")))
        subtitle = html.escape(str(item.get("subtitle", "")))
        rows.append(
            '<li class="seo-ranking-card">'
            f'<a class="seo-ranking-link" href="/trend/{trend_id}">'
            f'<span aria-label="Позиция {rank}">#{rank}</span> '
            f"<strong>{title}</strong>"
            f"<span>{subtitle}</span>"
            "</a>"
            "</li>"
        )
    return (
        '<section class="seo-ranking">'
        f"<h2>{html.escape(heading)}</h2>"
        f"<ol>{''.join(rows)}</ol>"
        "</section>"
    )


def home_prerender(feed: dict) -> str:
    """Semantic snapshot of the same live rankings consumed by React."""
    sections = [_ranking(feed.get("global", []), "Глобальный рейтинг")]
    for group in feed.get("top3", []):
        category = group.get("category", {})
        sections.append(
            _ranking(group.get("items", []), f"Топ-3: {category.get('label', '')}")
        )
    week = html.escape(str(feed.get("weekStart") or ""))
    return (
        '<div class="seo-prerender">'
        '<header><a href="/">В ЧАРТЕ</a>'
        '<nav aria-label="Категории">'
        '<a href="/category/music">Музыка</a>'
        '<a href="/category/movies">Фильмы</a>'
        '<a href="/category/games">Игры</a>'
        '<a href="/category/streamers">Стримеры</a>'
        "</nav></header>"
        '<main><h1>Всё, что сейчас обсуждают — в одной ленте</h1>'
        '<p>Музыкальные чарты, популярные игры и фильмы, топ стримеров — всё в одном рейтинговом медиа.</p>'
        f'<p>Актуальные рейтинги за неделю <time datetime="{week}">{week}</time>.</p>'
        f"{''.join(sections)}"
        "</main></div>"
    )


def category_prerender(
    category: str, label: str, ranking: dict, week_links: list[tuple[str, str]],
    archive_links: list[tuple[str, str]], canonical_path: str,
) -> str:
    week = html.escape(str(ranking.get("weekStart") or ""))
    items = ranking.get("items", [])
    navigation = "".join(
        f'<a href="{html.escape(path, quote=True)}">{text}</a> '
        for path, text in week_links
    )
    if navigation:
        navigation = f'<nav aria-label="Недели рейтинга">{navigation}</nav>'
    archive_items = []
    for path, text in archive_links:
        active = ' aria-current="page"' if path == canonical_path else ""
        archive_items.append(f'<li><a href="{html.escape(path, quote=True)}"{active}>{text}</a></li>')
    archive = (
        f'<nav aria-label="Архив по неделям"><h2>Архив по неделям</h2><ul>{"".join(archive_items)}</ul></nav>'
        if archive_items else ""
    )
    return (
        '<div class="seo-prerender">'
        '<header><a href="/">В ЧАРТЕ</a></header>'
        f'<main><h1>{html.escape(label)}</h1>'
        f'<p>{html.escape(CATEGORY_CONTEXT[category])}</p>'
        f'<p>Рейтинг за неделю <time datetime="{week}">{week}</time>.</p>'
        f'{navigation}'
        f'{_ranking(items, f"Рейтинг: {label}")}'
        f'{archive}'
        '<p><a href="/">Все категории рейтинга</a></p>'
        "</main></div>"
    )


def _week_label(iso: str) -> str:
    months = ("января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря")
    start = date.fromisoformat(iso)
    end = start + timedelta(days=6)
    if start.month == end.month:
        return f"{start.day}–{end.day} {months[end.month - 1]} {end.year}"
    year = f" {start.year}" if start.year != end.year else ""
    return f"{start.day} {months[start.month - 1]}{year} – {end.day} {months[end.month - 1]} {end.year}"


def _rank_context(item: dict) -> tuple[str | None, bool]:
    # History includes published weeks without a rank, unlike the week switcher.
    history = item.get("history") or []
    selected = item.get("weekStart")
    if not history or not selected or selected == history[-1]["weekStart"]:
        return None, False
    outside = history[-1].get("rank") is None
    last = next((p["weekStart"] for p in reversed(history) if p.get("rank") is not None), None)
    label = "Последняя позиция" if outside and selected == last else "Позиция"
    return f"{label} за {_week_label(selected)}", outside


def _score_text(value: float, places: int) -> str:
    # Match the React card's Number.toFixed rounding for the same JSON number.
    step = Decimal(1).scaleb(-places)
    return str(Decimal.from_float(float(value)).quantize(step, rounding=ROUND_HALF_UP))


def _trend_week_facts(item: dict) -> str:
    selected = item.get("weekStart")
    rank = item.get("rank")
    prev_rank = item.get("prevRank")
    facts = []
    debut = next(
        (point for point in (item.get("history") or [])
         if point.get("rank") is not None and (not selected or point["weekStart"] <= selected)),
        None,
    )
    if debut:
        week = date.fromisoformat(debut["weekStart"])
        facts.append(
            f'<dt>Дебют</dt><dd><time datetime="{week.isoformat()}">{week:%d/%m/%y}</time>, '
            f'место #{html.escape(str(debut["rank"]))}</dd>'
        )
    if rank is not None and prev_rank is not None:
        delta = prev_rank - rank
        movement = f"{delta:+d} (с #{prev_rank} до #{rank})" if delta else f"Без изменений (#{rank})"
        facts.append(f"<dt>Изменение позиции за неделю</dt><dd>{movement}</dd>")
    elif rank is not None and item.get("isBack"):
        facts.append("<dt>Изменение позиции за неделю</dt><dd>Возвращение в чарт</dd>")

    if item.get("score") is not None:
        facts.append(f'<dt>Итоговый рейтинг</dt><dd>{_score_text(item["score"], 1)}</dd>')
    return "".join(facts)


def _trend_score_breakdown(item: dict) -> str:
    breakdown = item.get("scoreBreakdown") or {}
    rows = list(breakdown.get("components") or [])
    auxiliary = breakdown.get("auxiliary")
    if auxiliary and (auxiliary.get("position") is not None or auxiliary.get("value")):
        rows.append(auxiliary)
    if item.get("score") is None or not rows:
        return ""
    details = []
    for row in rows:
        label = html.escape(row["label"])
        value = _score_text(row["value"], 2)
        position = row.get("position")
        position_text = f"Позиция: #{position} → " if position is not None else ""
        details.append(f"<dt>{label}</dt><dd>{position_text}{value} балла</dd>")
    return f'<section><h2>Разбивка рейтинга по источникам</h2><dl>{"".join(details)}</dl></section>'


def trend_prerender(item: dict) -> str:
    title = html.escape(str(item.get("title", "")))
    subtitle = html.escape(str(item.get("subtitle", "")))
    category = html.escape(str(item.get("categoryLabel", "")))
    category_id = html.escape(str(item.get("sphere", "")), quote=True)
    raw_rank = item.get("rank")
    raw_peak = item.get("peak")
    rank = "Вне чарта" if raw_rank is None else f"#{html.escape(str(raw_rank))}"
    label, outside = _rank_context(item)
    status = "<p>Сейчас вне чарта</p>" if outside else ""
    peak = "—" if raw_peak is None else f"#{html.escape(str(raw_peak))}"
    weeks = html.escape(str(item.get("weeks", "—")))
    selected = item.get("weekStart")
    period = f"<p>Показатели за {_week_label(selected)}</p>" if selected else ""
    genres = item.get("genres") or [item.get("genre")]
    genre_text = ", ".join(html.escape(genre) for genre in genres if genre)
    characteristics = f"<p>Жанры: {genre_text}</p>" if genre_text else ""
    history_rows = []
    for point in item.get("history", []):
        week = html.escape(str(point.get("weekStart", "")))
        point_rank = point.get("rank")
        rank_text = "вне чарта" if point_rank is None else f"место {point_rank}"
        history_rows.append(
            f'<li><time datetime="{week}">{week}</time>: {html.escape(rank_text)}</li>'
        )
    history = (
        '<section><h2>История позиций</h2>'
        f'<ol>{"".join(history_rows)}</ol></section>'
        if history_rows
        else ""
    )
    return (
        '<div class="seo-prerender"><header><a href="/">В ЧАРТЕ</a></header><main>'
        f'<p><a href="/category/{category_id}">{category}</a></p>'
        f"<h1>{title}</h1><p>{subtitle}</p>"
        f'{characteristics}{status}{period}<dl class="seo-trend-stats">'
        f"<dt>{label or 'Текущая позиция'}</dt><dd>{rank}</dd>"
        f"<dt>Лучшее место</dt><dd>{peak}</dd>"
        f"<dt>Недель в рейтинге</dt><dd>{weeks}</dd>"
        f"{_trend_week_facts(item)}"
        "</dl>"
        f"{_trend_score_breakdown(item)}"
        f"{history}"
        f'<p><a href="/category/{category_id}">Вернуться в рейтинг «{category}»</a></p>'
        "</main></div>"
    )


def _page_html(
    index_html: str,
    *,
    body: str,
    title: str,
    description: str,
    canonical: str,
    initial_data: dict,
    image: str | None = None,
) -> str:
    marker = '<div id="root"></div>'
    if marker not in index_html:
        raise ValueError("Vite index.html does not contain the root marker")
    index_html = _metadata(
        index_html,
        title=title,
        description=description,
        canonical=canonical,
        image=image,
    )
    index_html = index_html.replace(marker, f'<div id="root">{body}</div>', 1)
    return index_html.replace(
        "</body>", f"  {_initial_data_script(initial_data)}\n  </body>", 1
    )


def spa_html(index_html: str, feed: dict | None = None) -> str:
    """Return the Vite shell, optionally with a real home-page snapshot."""
    marker = '<div id="root"></div>'
    if marker not in index_html:
        raise ValueError("Vite index.html does not contain the root marker")
    if feed is None:
        return index_html
    return _page_html(
        index_html,
        body=home_prerender(feed),
        title="В ЧАРТЕ — рейтинги музыки, игр, фильмов и стримеров",
        description=(
            "В ЧАРТЕ — еженедельные рейтинги популярности: музыкальные чарты, "
            "популярные игры, фильмы и топ стримеров. Позиции, изменения и история."
        ),
        canonical=f"{SITE_URL}/",
        initial_data={"homeFeed": feed},
    )


def category_html(
    index_html: str,
    category: str,
    label: str,
    ranking: dict,
    *,
    weeks: list[str],
    week: str | None = None,
) -> str:
    title, description = CATEGORY_META[category]
    latest = weeks[0] if weeks else None
    archive_week = week if week != latest else None
    category_path = f"/category/{category}"
    canonical_path = f"{category_path}?week={archive_week}" if archive_week else category_path
    archive_links = [
        (category_path if published == latest else f"{category_path}?week={published}", _week_label(published))
        for published in weeks
    ]
    week_links = []
    if weeks:
        index = weeks.index(archive_week) if archive_week else 0
        if index + 1 < len(weeks):
            week_links.append((f"{category_path}?week={weeks[index + 1]}", "Предыдущая неделя"))
        if index:
            newer = category_path if index == 1 else f"{category_path}?week={weeks[index - 1]}"
            week_links.append((newer, "Следующая неделя"))
    data_key = f"category:{category}" + (f":{week}" if week else "")
    return _page_html(
        index_html,
        body=category_prerender(category, label, ranking, week_links, archive_links, canonical_path),
        title=title,
        description=description,
        canonical=f"{SITE_URL}{canonical_path}",
        initial_data={data_key: ranking, f"publishedWeeks:{category}": weeks},
    )


def trend_html(index_html: str, item: dict, week=None) -> str:
    title = str(item.get("title", ""))
    subtitle = str(item.get("subtitle", "")).strip()
    category = str(item.get("categoryLabel", ""))
    rank = item.get("rank")
    rank_text = f"место #{rank}" if rank is not None else "вне чарта"
    label, outside = _rank_context(item)
    if label and rank is not None:
        prefix = "сейчас вне чарта, " if outside else ""
        rank_text = f"{prefix}{label.lower()} — #{rank}"
    peak = item.get("peak")
    peak_text = f"#{peak}" if peak is not None else "—"
    description = (
        f"{title}: {rank_text} в рейтинге «{category}», "
        f"лучшее место {peak_text}, недель в рейтинге: {item.get('weeks', '—')}."
    )
    trend_id = int(item["key"])
    return _page_html(
        index_html,
        body=trend_prerender(item),
        title=(
            f"{title} — {subtitle} — популярность и история | В ЧАРТЕ"
            if subtitle
            else f"{title} — популярность, место в рейтинге и история | В ЧАРТЕ"
        ),
        description=description,
        canonical=f"{SITE_URL}/trend/{trend_id}",
        initial_data={
            f"trend:{trend_id}{f':{week.isoformat()}' if week else ''}": item
        },
        image=item.get("cover"),
    )
