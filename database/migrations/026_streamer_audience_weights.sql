-- 024 and 025 are already used by the production game cleanup.
CREATE FUNCTION twitch_ranking_weights(ranking_week DATE)
RETURNS TABLE (
    hours_watched_weight DOUBLE PRECISION,
    average_viewers_weight DOUBLE PRECISION,
    peak_viewers_weight DOUBLE PRECISION,
    followers_gained_weight DOUBLE PRECISION,
    followers_per_hour_weight DOUBLE PRECISION,
    hours_streamed_weight DOUBLE PRECISION,
    total_followers_weight DOUBLE PRECISION
)
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT
        CASE WHEN ranking_week >= DATE '2026-12-07' THEN 0.40 ELSE 0.30 END::DOUBLE PRECISION,
        CASE WHEN ranking_week >= DATE '2026-12-07' THEN 0.25 ELSE 0.20 END::DOUBLE PRECISION,
        0.10::DOUBLE PRECISION,
        CASE WHEN ranking_week >= DATE '2026-12-07' THEN 0.10 ELSE 0.20 END::DOUBLE PRECISION,
        CASE WHEN ranking_week >= DATE '2026-12-07' THEN 0.05 ELSE 0.10 END::DOUBLE PRECISION,
        0.05::DOUBLE PRECISION,
        0.05::DOUBLE PRECISION
$$;

-- Replace the Twitch calculation only, preserving the other chart formulas.
-- The regular publication job will materialize the results.
DO $$
DECLARE
    definition TEXT := pg_get_viewdef('v_category_weekly_score'::REGCLASS, true);
    score_start INTEGER := strpos(definition, 'twitch_scores AS (');
    score_end INTEGER := strpos(definition, 'source_scores AS (');
BEGIN
    IF score_start = 0 OR score_end <= score_start THEN
        RAISE EXCEPTION 'Expected Twitch score section in v_category_weekly_score';
    END IF;

    EXECUTE 'CREATE OR REPLACE VIEW v_category_weekly_score AS '
        || left(definition, score_start - 1)
        || $score$
            twitch_scores AS (
                SELECT p.trend_id, p.week_start,
                       p.p_hours_watched * w.hours_watched_weight +
                       p.p_average_viewers * w.average_viewers_weight +
                       p.p_peak_viewers * w.peak_viewers_weight +
                       p.p_followers_gained * w.followers_gained_weight +
                       p.p_followers_per_hour * w.followers_per_hour_weight +
                       p.p_hours_streamed * w.hours_streamed_weight +
                       p.p_total_followers * w.total_followers_weight AS twitch_score
                FROM twitch_percentiles p
                CROSS JOIN LATERAL twitch_ranking_weights(p.week_start) w
            ),
        $score$
        || substr(definition, score_end);
END
$$;
