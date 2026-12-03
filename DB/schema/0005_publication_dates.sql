-- Creates the date readers of biblio (a publication's Publication date with its precision, its Online date and its Print date) and redefines biblio.publications_with_pub_date with them.
-- backward-compatible: yes
--
-- biblio.publications stores a year; the month and the day of a publication
-- are in its payloads. Three dates are read from them:
--
--   Publication date  the stored year, with the month and the day of the
--                     first source that states them: Crossref issued, then
--                     Crossref published, then Crossref published-print
--                     (each its first date-parts entry), then ORCID, then
--                     OpenAlex. The month and the day are resolved on their
--                     own, so they may come from different sources; a day
--                     beyond the end of the resolved month becomes its last
--                     day. Missing parts are the first of the month or year.
--                     Its precision is day, month or year: what the sources
--                     state, not what was filled in.
--   Online date       Crossref published-online, the date the work was
--                     published online. No other field is read as one.
--   Print date        Crossref published-print, the date the work was
--                     published in print. No other field is read as one:
--                     Crossref issued and published are the earlier of the
--                     two, and an issue's dates are not the article's.
--
-- Every provider date is read whole, by one parser. A date is an entry of
-- one to three parts, [year], [year, month] or [year, month, day]: a
-- Crossref date-parts entry as stored, an ORCID date rebuilt from its parts,
-- an OpenAlex YYYY-MM-DD text split into its three. The entry is ok when
-- its year is 1-9999, its month 1-12 and its day exists in that month, each
-- part one to four (year) or one to two (month, day) ASCII digits, as a
-- JSON number or a string; anything else is malformed: a sign, a decimal,
-- text, a value too large for an integer, a fourth part, a day without a
-- month, a month without a year, 2023-02-30. A malformed date gives nothing,
-- as if its source stated no date, and the next source is read. No reader
-- raises an error on a stored value, so one bad payload never stops a view.
--
-- The stored year counts when it is 1-9999; any other year, like a NULL
-- one, gives no Publication date.
--
-- The Online and Print dates are closed intervals at the precision their
-- source states: a month is its first to its last day, a year 1 January to
-- 31 December. Their status is ok, missing (the field is absent), malformed
-- (no entry, or an entry the parser refuses) or conflicting (two entries
-- stating different dates); only ok carries an interval.
--
-- biblio.publications_with_pub_date keeps its 15 columns and their types.

-- The parser. Each branch of the CASE is reached only after the branches
-- before it proved the part it reads a bounded number of ASCII digits
-- ([0-9], never \d, which matches other scripts' digits too), so no cast
-- below can fail. PL/pgSQL keeps the branches in order.
CREATE FUNCTION biblio.date_parts_status(p_parts jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE
      WHEN jsonb_typeof(p_parts) IS DISTINCT FROM 'array' THEN 'malformed'
      WHEN jsonb_array_length(p_parts) NOT BETWEEN 1 AND 3 THEN 'malformed'
      WHEN NOT COALESCE((p_parts ->> 0) ~ '^[0-9]{1,4}$', FALSE) THEN 'malformed'
      WHEN (p_parts ->> 0)::int NOT BETWEEN 1 AND 9999 THEN 'malformed'
      WHEN jsonb_array_length(p_parts) = 1 THEN 'ok'
      WHEN NOT COALESCE((p_parts ->> 1) ~ '^[0-9]{1,2}$', FALSE) THEN 'malformed'
      WHEN (p_parts ->> 1)::int NOT BETWEEN 1 AND 12 THEN 'malformed'
      WHEN jsonb_array_length(p_parts) = 2 THEN 'ok'
      WHEN NOT COALESCE((p_parts ->> 2) ~ '^[0-9]{1,2}$', FALSE) THEN 'malformed'
      WHEN (p_parts ->> 2)::int BETWEEN 1 AND EXTRACT(DAY FROM
             make_date((p_parts ->> 0)::int, (p_parts ->> 1)::int, 1) + interval '1 month - 1 day')::int
        THEN 'ok'
      ELSE 'malformed'
    END;
END;
$func$;

COMMENT ON FUNCTION biblio.date_parts_status(jsonb) IS
  'Whether a [year], [year, month] or [year, month, day] entry is a real date: ok or malformed. Every date reader '
  'of biblio asks it before it reads a part, so none raises an error on a stored value.';

-- What an ok entry states: its precision, the first and the last day of the
-- interval it names, its month and its day. NULL for a malformed entry, and
-- the month or the day for an entry that does not state it.
CREATE FUNCTION biblio.date_parts_precision(p_parts jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE WHEN biblio.date_parts_status(p_parts) = 'ok' THEN
      CASE jsonb_array_length(p_parts) WHEN 3 THEN 'day' WHEN 2 THEN 'month' ELSE 'year' END
    END;
END;
$func$;

CREATE FUNCTION biblio.date_parts_start(p_parts jsonb) RETURNS date
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE WHEN biblio.date_parts_status(p_parts) = 'ok' THEN
      make_date((p_parts ->> 0)::int,
                CASE WHEN jsonb_array_length(p_parts) >= 2 THEN (p_parts ->> 1)::int ELSE 1 END,
                CASE WHEN jsonb_array_length(p_parts) = 3 THEN (p_parts ->> 2)::int ELSE 1 END)
    END;
END;
$func$;

CREATE FUNCTION biblio.date_parts_end(p_parts jsonb) RETURNS date
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE WHEN biblio.date_parts_status(p_parts) = 'ok' THEN
      CASE jsonb_array_length(p_parts)
        WHEN 3 THEN make_date((p_parts ->> 0)::int, (p_parts ->> 1)::int, (p_parts ->> 2)::int)
        WHEN 2 THEN (make_date((p_parts ->> 0)::int, (p_parts ->> 1)::int, 1) + interval '1 month - 1 day')::date
        ELSE make_date((p_parts ->> 0)::int, 12, 31)
      END
    END;
END;
$func$;

-- A nested CASE, not AND: the order of AND's operands is not defined, and
-- jsonb_array_length raises on anything but an array.
CREATE FUNCTION biblio.date_parts_month(p_parts jsonb) RETURNS int
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE WHEN biblio.date_parts_status(p_parts) = 'ok' THEN
      CASE WHEN jsonb_array_length(p_parts) >= 2 THEN (p_parts ->> 1)::int END
    END;
END;
$func$;

CREATE FUNCTION biblio.date_parts_day(p_parts jsonb) RETURNS int
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE WHEN biblio.date_parts_status(p_parts) = 'ok' THEN
      CASE WHEN jsonb_array_length(p_parts) = 3 THEN (p_parts ->> 2)::int END
    END;
END;
$func$;

-- A Crossref date object, {"date-parts": [[year, month, day], ...]}, as the
-- interval it names. Every entry is read; entries that repeat one date count
-- once.
--
-- This reader and the three below return exactly one row, and say so (ROWS
-- 1): with the default estimate of 1000 rows, a query that joins several of
-- them looks so costly to the planner that it compiles the query before
-- running it, which takes far longer than running it.
CREATE FUNCTION biblio.crossref_date_interval(p_field jsonb)
RETURNS TABLE (interval_start date, interval_end date, interval_precision text, interval_status text)
LANGUAGE plpgsql IMMUTABLE ROWS 1 AS $func$
DECLARE
  v_entry jsonb;
  v_seen boolean := FALSE;
BEGIN
  IF p_field IS NULL OR jsonb_typeof(p_field) = 'null' THEN
    interval_status := 'missing';
    RETURN NEXT;
    RETURN;
  END IF;
  IF jsonb_typeof(p_field -> 'date-parts') IS DISTINCT FROM 'array' THEN
    interval_status := 'malformed';
    RETURN NEXT;
    RETURN;
  END IF;
  IF jsonb_array_length(p_field -> 'date-parts') = 0 THEN
    interval_status := 'malformed';
    RETURN NEXT;
    RETURN;
  END IF;
  FOR v_entry IN SELECT e FROM jsonb_array_elements(p_field -> 'date-parts') AS e LOOP
    IF biblio.date_parts_status(v_entry) <> 'ok' THEN
      interval_start := NULL;
      interval_end := NULL;
      interval_precision := NULL;
      interval_status := 'malformed';
      RETURN NEXT;
      RETURN;
    END IF;
    IF v_seen AND (biblio.date_parts_start(v_entry) <> interval_start
                   OR biblio.date_parts_end(v_entry) <> interval_end) THEN
      interval_start := NULL;
      interval_end := NULL;
      interval_precision := NULL;
      interval_status := 'conflicting';
      RETURN NEXT;
      RETURN;
    END IF;
    interval_start := biblio.date_parts_start(v_entry);
    interval_end := biblio.date_parts_end(v_entry);
    interval_precision := biblio.date_parts_precision(v_entry);
    v_seen := TRUE;
  END LOOP;
  interval_status := 'ok';
  RETURN NEXT;
END;
$func$;

COMMENT ON FUNCTION biblio.crossref_date_interval(jsonb) IS
  'A Crossref date object ({"date-parts": [...]}) as the closed interval its precision names: status ok, missing, '
  'malformed or conflicting; only ok carries an interval. Entries are read by biblio.date_parts_status.';

-- An OpenAlex date, exactly YYYY-MM-DD in a JSON string, as a [year, month,
-- day] entry of three strings; NULL for anything else, which the parser
-- calls malformed. Nothing is cast here.
CREATE FUNCTION biblio.iso_date_parts(p_value jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE
      WHEN jsonb_typeof(p_value) = 'string' AND (p_value #>> '{}') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
        THEN jsonb_build_array(substr(p_value #>> '{}', 1, 4), substr(p_value #>> '{}', 6, 2),
                               substr(p_value #>> '{}', 9, 2))
    END;
END;
$func$;

CREATE FUNCTION biblio.iso_date_interval(p_value jsonb)
RETURNS TABLE (interval_start date, interval_end date, interval_precision text, interval_status text)
LANGUAGE plpgsql IMMUTABLE ROWS 1 AS $func$
DECLARE
  v_parts jsonb := biblio.iso_date_parts(p_value);
BEGIN
  IF p_value IS NULL OR jsonb_typeof(p_value) = 'null' THEN
    interval_status := 'missing';
  ELSE
    interval_status := biblio.date_parts_status(v_parts);
    interval_start := biblio.date_parts_start(v_parts);
    interval_end := biblio.date_parts_end(v_parts);
    interval_precision := biblio.date_parts_precision(v_parts);
  END IF;
  RETURN NEXT;
END;
$func$;

COMMENT ON FUNCTION biblio.iso_date_interval(jsonb) IS
  'A YYYY-MM-DD date in a JSON string as a one-day interval: status ok, missing or malformed (an impossible date '
  'such as 2023-02-30 included); only ok carries an interval.';

-- ORCID's publication-date object, {year, month, day} with each part as
-- {"value": "..."}, as one entry of the parts up to the last one it states.
-- A month without a year, or a day without a month, makes an entry the
-- parser calls malformed: ORCID's month and day count only with its year.
CREATE FUNCTION biblio.orcid_date_parts(p_date jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $func$
BEGIN
  RETURN CASE
      WHEN NULLIF(p_date #> '{day,value}', 'null'::jsonb) IS NOT NULL
        THEN jsonb_build_array(p_date #> '{year,value}', p_date #> '{month,value}', p_date #> '{day,value}')
      WHEN NULLIF(p_date #> '{month,value}', 'null'::jsonb) IS NOT NULL
        THEN jsonb_build_array(p_date #> '{year,value}', p_date #> '{month,value}')
      WHEN NULLIF(p_date #> '{year,value}', 'null'::jsonb) IS NOT NULL
        THEN jsonb_build_array(p_date #> '{year,value}')
    END;
END;
$func$;

-- The month and the day of the Publication date, each from the first
-- source that states it in a real date.
CREATE FUNCTION biblio.publication_raw_month(p_raw_json jsonb) RETURNS int
LANGUAGE sql IMMUTABLE AS $func$
  SELECT COALESCE(
    biblio.date_parts_month(p_raw_json #> '{crossref,issued,date-parts,0}'),
    biblio.date_parts_month(p_raw_json #> '{crossref,published,date-parts,0}'),
    biblio.date_parts_month(p_raw_json #> '{crossref,published-print,date-parts,0}'),
    biblio.date_parts_month(biblio.orcid_date_parts(p_raw_json #> '{orcid,publication-date}')),
    biblio.date_parts_month(biblio.iso_date_parts(p_raw_json #> '{openalex,publication_date}')));
$func$;

CREATE FUNCTION biblio.publication_raw_day(p_raw_json jsonb) RETURNS int
LANGUAGE sql IMMUTABLE AS $func$
  SELECT COALESCE(
    biblio.date_parts_day(p_raw_json #> '{crossref,issued,date-parts,0}'),
    biblio.date_parts_day(p_raw_json #> '{crossref,published,date-parts,0}'),
    biblio.date_parts_day(p_raw_json #> '{crossref,published-print,date-parts,0}'),
    biblio.date_parts_day(biblio.orcid_date_parts(p_raw_json #> '{orcid,publication-date}')),
    biblio.date_parts_day(biblio.iso_date_parts(p_raw_json #> '{openalex,publication_date}')));
$func$;

CREATE FUNCTION biblio.publication_date_precision(p_raw_json jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $func$
  SELECT CASE
    WHEN biblio.publication_raw_day(p_raw_json) IS NOT NULL THEN 'day'
    WHEN biblio.publication_raw_month(p_raw_json) IS NOT NULL THEN 'month'
    ELSE 'year'
  END;
$func$;

COMMENT ON FUNCTION biblio.publication_date_precision(jsonb) IS
  'The precision of the Publication date the payloads give: day when a source states a day, month when one '
  'states only a month, otherwise year.';

-- The year is checked before make_date sees it; the month and the day are
-- parts of real dates, but the day may be another source's, so it is
-- clamped to the end of the resolved month.
CREATE FUNCTION biblio.publication_pub_date(p_year int, p_raw_json jsonb) RETURNS date
LANGUAGE sql IMMUTABLE AS $func$
  SELECT CASE
    WHEN p_year IS NULL OR p_year NOT BETWEEN 1 AND 9999 THEN NULL
    ELSE make_date(
      p_year,
      m.month_value,
      LEAST(COALESCE(biblio.publication_raw_day(p_raw_json), 1),
            EXTRACT(DAY FROM make_date(p_year, m.month_value, 1) + interval '1 month - 1 day')::int))
  END
  FROM (SELECT COALESCE(biblio.publication_raw_month(p_raw_json), 1) AS month_value) AS m;
$func$;

COMMENT ON FUNCTION biblio.publication_pub_date(int, jsonb) IS
  'The Publication date: the stored year (NULL unless 1-9999) with the month and the day of the first source that '
  'states them (Crossref issued, published, published-print, then ORCID, then OpenAlex), each resolved on its own; '
  'missing parts are the first of the month or year, a day beyond the month its last day.';

-- Every date the payloads state for the publication, as the first day of
-- the interval each names: Crossref issued, published, published-print and
-- published-online, and OpenAlex. Only real dates; sorted, each once.
CREATE FUNCTION biblio.publication_date_candidates(p_raw_json jsonb) RETURNS date[]
LANGUAGE sql IMMUTABLE AS $func$
  SELECT COALESCE(array_agg(DISTINCT d ORDER BY d), ARRAY[]::date[])
  FROM (
    SELECT biblio.date_parts_start(p_raw_json #> '{crossref,issued,date-parts,0}') AS d
    UNION ALL
    SELECT biblio.date_parts_start(p_raw_json #> '{crossref,published,date-parts,0}')
    UNION ALL
    SELECT biblio.date_parts_start(p_raw_json #> '{crossref,published-print,date-parts,0}')
    UNION ALL
    SELECT biblio.date_parts_start(p_raw_json #> '{crossref,published-online,date-parts,0}')
    UNION ALL
    SELECT biblio.date_parts_start(biblio.iso_date_parts(p_raw_json #> '{openalex,publication_date}'))
  ) AS c
  WHERE d IS NOT NULL;
$func$;

CREATE FUNCTION biblio.publication_online_date(p_raw_json jsonb)
RETURNS TABLE (online_date_start date, online_date_end date, online_date_precision text,
               online_date_source text, online_date_status text)
LANGUAGE sql IMMUTABLE ROWS 1 AS $func$
  SELECT i.interval_start, i.interval_end, i.interval_precision,
         CASE WHEN i.interval_status <> 'missing' THEN 'crossref.published-online' END,
         i.interval_status
  FROM biblio.crossref_date_interval(p_raw_json #> '{crossref,published-online}') AS i;
$func$;

COMMENT ON FUNCTION biblio.publication_online_date(jsonb) IS
  'The Online date: Crossref published-online, the date the work was published online, as the closed interval its '
  'precision names; status ok, missing, malformed or conflicting. No other field is read as an Online date.';

CREATE FUNCTION biblio.publication_print_date(p_raw_json jsonb)
RETURNS TABLE (print_date_start date, print_date_end date, print_date_precision text,
               print_date_source text, print_date_status text)
LANGUAGE sql IMMUTABLE ROWS 1 AS $func$
  SELECT i.interval_start, i.interval_end, i.interval_precision,
         CASE WHEN i.interval_status <> 'missing' THEN 'crossref.published-print' END,
         i.interval_status
  FROM biblio.crossref_date_interval(p_raw_json #> '{crossref,published-print}') AS i;
$func$;

COMMENT ON FUNCTION biblio.publication_print_date(jsonb) IS
  'The Print date: Crossref published-print, the date the work was published in print, as the closed interval its '
  'precision names; status ok, missing, malformed or conflicting. No other field is read as a Print date.';

CREATE OR REPLACE VIEW biblio.publications_with_pub_date AS
SELECT
  clean.pub_id,
  clean.doi,
  clean.title,
  clean.year,
  clean.venue,
  clean.source_of_truth,
  clean.dedup_candidate_count,
  clean.dedup_canonical_locked,
  clean.dedup_confirm_decision_id,
  clean.internal_authors,
  clean.internal_affiliations,
  d.pub_date,
  EXTRACT(MONTH FROM d.pub_date)::int AS pub_month,
  EXTRACT(DAY FROM d.pub_date)::int AS pub_day,
  CASE WHEN d.pub_date IS NOT NULL THEN biblio.publication_date_precision(p.raw_json) END AS pub_date_precision
FROM biblio.publications_clean AS clean
JOIN biblio.publications AS p ON p.pub_id = clean.pub_id
CROSS JOIN LATERAL (SELECT biblio.publication_pub_date(clean.year, p.raw_json) AS pub_date) AS d;

COMMENT ON VIEW biblio.publications_with_pub_date IS
  'The canonical publications of biblio.publications_clean with their Publication date (biblio.publication_pub_date), '
  'its month, its day and its precision (day, month or year); all four NULL without a year of 1-9999.';
