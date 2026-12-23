CREATE TABLE sitemap_rank_revisions (
    path TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    last_modified TIMESTAMPTZ
);

CREATE VIEW v_sitemap_rank_signatures AS
WITH category_weeks AS (
    SELECT category, array_agg(DISTINCT week_start ORDER BY week_start) AS weeks,
           max(week_start) AS latest_week
    FROM mv_category_rank
    GROUP BY category
), card_history AS (
    SELECT r.trend_id, min(r.week_start) AS debut_week,
           jsonb_agg(jsonb_build_array(
               r.week_start, r.category, r.rank, r.score, r.source_score, r.wordstat_score,
               r.prev_rank, r.peak_rank, r.weeks_in_top
           ) ORDER BY r.week_start, r.category) AS ranks
    FROM mv_category_rank r
    GROUP BY r.trend_id
), latest_rankings AS (
    SELECT w.category, w.weeks, w.latest_week,
           jsonb_agg(jsonb_build_array(
               r.trend_id, r.rank, r.score, r.source_score, r.wordstat_score,
               r.prev_rank, r.peak_rank, r.weeks_in_top, r.search_count, r.prev_search_count
           ) ORDER BY r.rank, r.trend_id) AS ranks
    FROM category_weeks w
    JOIN v_category_top r ON r.category = w.category AND r.week_start = w.latest_week
    GROUP BY w.category, w.weeks, w.latest_week
)
SELECT '/trend/' || c.trend_id AS path,
       md5(jsonb_build_array(c.ranks, (
           SELECT jsonb_agg(jsonb_build_array(week, s.search_count) ORDER BY week)
           FROM unnest(w.weeks) AS published(week)
           LEFT JOIN trend_search_stats s ON s.week_start = week AND s.trend_id = c.trend_id
           WHERE week >= c.debut_week
       ))::text) AS signature
FROM card_history c
JOIN trends t ON t.id = c.trend_id
LEFT JOIN category_weeks w ON w.category = t.category
UNION ALL
SELECT '/category/' || category, md5(jsonb_build_array(weeks, ranks)::text)
FROM latest_rankings
UNION ALL
SELECT '/', md5(jsonb_agg(jsonb_build_array(category, latest_week, ranks) ORDER BY category)::text)
FROM latest_rankings
HAVING count(*) > 0;

-- Existing ranking data has no trustworthy publication timestamps.
INSERT INTO sitemap_rank_revisions (path, signature)
SELECT path, signature FROM v_sitemap_rank_signatures;

CREATE FUNCTION record_sitemap_rank_publication() RETURNS void
LANGUAGE sql AS $$
    WITH current_ranks AS MATERIALIZED (
        SELECT path, signature FROM v_sitemap_rank_signatures
    ), removed AS (
        DELETE FROM sitemap_rank_revisions old
        WHERE NOT EXISTS (SELECT 1 FROM current_ranks new WHERE new.path = old.path)
    )
    INSERT INTO sitemap_rank_revisions AS old (path, signature, last_modified)
    SELECT path, signature, statement_timestamp() FROM current_ranks
    ON CONFLICT (path) DO UPDATE
    SET signature = excluded.signature,
        last_modified = greatest(old.last_modified, excluded.last_modified)
    WHERE old.signature IS DISTINCT FROM excluded.signature;
$$;

CREATE TABLE sitemap_characteristic_revisions (
    trend_id BIGINT PRIMARY KEY REFERENCES trends(id) ON DELETE CASCADE,
    signature TEXT NOT NULL,
    last_modified TIMESTAMPTZ
);

CREATE VIEW v_sitemap_characteristic_signatures AS
SELECT t.id AS trend_id,
       md5(jsonb_build_array(
           t.category, t.title, t.subtitle, t.cover_url,
           COALESCE(NULLIF(trend_genre_names(t.id), ARRAY[]::TEXT[]), ARRAY[g.name])
       )::text) AS signature
FROM trends t LEFT JOIN genres g ON g.id = t.genre_id;

CREATE FUNCTION record_sitemap_characteristics(p_trend_id BIGINT) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO sitemap_characteristic_revisions AS old (trend_id, signature, last_modified)
    SELECT trend_id, signature, clock_timestamp()
    FROM v_sitemap_characteristic_signatures
    WHERE trend_id = p_trend_id
    ON CONFLICT (trend_id) DO UPDATE
    SET signature = excluded.signature,
        last_modified = greatest(old.last_modified, excluded.last_modified)
    WHERE old.signature IS DISTINCT FROM excluded.signature;
$$;

CREATE FUNCTION track_sitemap_characteristics() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'trends' THEN
        PERFORM record_sitemap_characteristics(NEW.id);
    ELSIF TG_TABLE_NAME = 'genres' THEN
        PERFORM record_sitemap_characteristics(affected.trend_id)
        FROM (
            SELECT id AS trend_id FROM trends WHERE genre_id = NEW.id
            UNION
            SELECT trend_id FROM trend_genres WHERE genre_id = NEW.id
        ) affected
        ORDER BY affected.trend_id;
    ELSE
        IF TG_OP = 'DELETE' OR (TG_OP = 'UPDATE' AND NEW.trend_id <> OLD.trend_id) THEN
            PERFORM record_sitemap_characteristics(OLD.trend_id);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            PERFORM record_sitemap_characteristics(NEW.trend_id);
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

-- Compare the final values, including when a genre list is replaced in a transaction.
CREATE CONSTRAINT TRIGGER sitemap_trend_characteristics
AFTER INSERT OR UPDATE OF category, title, subtitle, cover_url, genre_id ON trends
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION track_sitemap_characteristics();

CREATE CONSTRAINT TRIGGER sitemap_trend_genre_characteristics
AFTER INSERT OR UPDATE OR DELETE ON trend_genres
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION track_sitemap_characteristics();

CREATE CONSTRAINT TRIGGER sitemap_genre_characteristics
AFTER UPDATE OF name ON genres
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION track_sitemap_characteristics();

INSERT INTO sitemap_characteristic_revisions (trend_id, signature)
SELECT trend_id, signature FROM v_sitemap_characteristic_signatures;
