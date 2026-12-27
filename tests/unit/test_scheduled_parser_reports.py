from datetime import date, datetime
from threading import Event
from unittest.mock import Mock, patch
import pytest

from parser import run_all, telegram_status, weekly_status


def test_scheduled_wordstat_runs_with_twitch_and_then_collects_streamers():
    week = date(2026, 12, 28)
    content_started = Event()
    twitch_finished = Event()
    chart_order = []

    def chart(key, save, target):
        chart_order.append(key)
        if key == "twitch":
            assert content_started.wait(2)
            twitch_finished.set()
        return True

    def wordstat(target, label, categories):
        assert target == week
        if label == "wordstat_content":
            assert categories == ("music", "movies", "games")
            content_started.set()
            return twitch_finished.wait(2)
        assert categories == ("streamers",)
        assert twitch_finished.is_set()
        return True

    with patch("parser.common.upload._settings", return_value={"BACKEND_URL": "http://backend"}), \
            patch.object(run_all, "missing_chart_keys", return_value=(["vk", "steam", "twitch"], [])), \
            patch.object(run_all, "log_chart", side_effect=chart), \
            patch.object(run_all, "collect_wordstat_stage", side_effect=wordstat) as batches, \
            patch.object(run_all, "run_whatstat", return_value=0), \
            patch.object(run_all, "run_music_genres"), patch.object(run_all, "run_game_genres"), \
            patch.object(run_all, "run_movie_genres"), patch.object(run_all, "run_streamer_genres"), \
            patch.object(run_all, "run_game_covers"):
        assert run_all.main(["--save", "--defer-publish", "--parallel-wordstat", "--week", str(week)]) == 0
    assert chart_order == ["vk", "steam", "twitch"]
    assert batches.call_count == 2


def test_telegram_wordstat_counts_include_previously_saved_entries():
    week = date(2026, 12, 28)
    run = weekly_status.PrepareRun(
        datetime(2026, 12, 27, 22, 32), None, None, (),
        stages=(("wordstat_content", "прогресс: 0/0"), ("wordstat_content", "OK"),
                ("wordstat_streamers", "запуск…"), ("wordstat_streamers", "прогресс: 3/8")),
    )
    with patch.object(weekly_status, "latest_prepare", return_value=run), \
            patch.object(weekly_status, "chart_states", return_value={}), \
            patch.object(weekly_status, "wordstat_progress", return_value={
                "wordstat_content": (632, 632), "wordstat_streamers": (130, 135),
            }):
        message = telegram_status.render_progress(week)

    assert "✅ Wordstat · треки, фильмы, игры · 632/632" in message
    assert "⏳ Wordstat · стримеры · 130/135" in message


@pytest.mark.parametrize(("chart_state", "stages", "expected"), [
    ("missing", (("twitch", "запуск…"), ("twitch", "прогресс: 88/135")), "⏳ TwitchTracker · 88/135"),
    ("failed", (("twitch", "прогресс: 88/135"),), "❌ TwitchTracker · 88/135"),
    ("success", (), "✅ TwitchTracker · 135/135"),
    ("success", (("twitch", "прогресс: 88/135"),), "✅ TwitchTracker · 135/135"),
])
def test_telegram_twitch_progress_and_saved_total(chart_state, stages, expected):
    week = date(2026, 12, 28)
    run = weekly_status.PrepareRun(datetime(2026, 12, 27, 21), None, None, (), stages=stages)
    with patch.object(weekly_status, "latest_prepare", return_value=run), \
            patch.object(weekly_status, "chart_states", return_value={"twitch": (chart_state, None)}), \
            patch.object(weekly_status, "wordstat_progress", return_value={}), \
            patch.object(weekly_status, "twitch_saved_channels", return_value=135) as saved:
        message = telegram_status.render_progress(week)

    assert expected in message
    assert saved.call_count == int(chart_state == "success")


def test_callback_edits_original_message_and_keeps_button(tmp_path):
    week = date(2026, 12, 28)
    (tmp_path / f"telegram-prepare-{week}").write_text("123", encoding="ascii")
    bot = Mock(chat_id=42)
    callback = {"id": "click", "data": f"parsers:{week}",
                "message": {"chat": {"id": 42}, "message_id": 123, "text": "previous progress"}}

    with patch("parser.scheduler.LOG_DIR", tmp_path), \
            patch.object(telegram_status, "render_progress", return_value="new progress"):
        telegram_status._handle_callback(bot, callback)

    assert [call.args[0] for call in bot.call.call_args_list] == ["answerCallbackQuery", "editMessageText"]
    assert bot.call.call_args.kwargs == {
        "chat_id": 42, "message_id": 123, "text": "new progress",
        "reply_markup": telegram_status._button(week),
    }


def test_health_report_formats_counts_and_omits_raw_error():
    bot = Mock(chat_id=42)
    bot.call.return_value = {"message_id": 123}
    with patch.object(telegram_status.Telegram, "configured", return_value=bot):
        telegram_status.send_health([
            ("vk", True, "structure OK", ""),
            ("wordstat", True, "25 из 25", ""),
            ("twitch", False, "16 из 25", "HTTP 401 session=<sensitive>"),
        ])
    assert bot.call.call_args.args == ("sendMessage",)
    message = bot.call.call_args.kwargs["text"]
    assert "✅ ВКонтакте" in message and "✅ Wordstat · 25 из 25" in message
    assert "❌ TwitchTracker · 16 из 25 · сервис вернул HTTP 401" in message
    assert "<sensitive>" not in message
