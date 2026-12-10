-- Creates the serving snapshots of version 1 of the read API -- publications with their internal authors, sources and field provenance; internal people; source coverage -- and refreshes them together with the others.
-- backward-compatible: yes
--
-- Four materialized views in biblio, each with the unique index a
-- concurrent refresh needs and the indexes the API's filters use:
--
--   api_v1_publications        one row per canonical publication of
--                              publications_canon_web: its id, DOI, title,
--                              year and venue as that snapshot holds them;
--                              the source of the title, the year and the
--                              venue, where field_provenance (schema change
--                              0007) still records it for the value served,
--                              else NULL (unknown); its internal authors; its
--                              source families and, per family, when that
--                              source's payload was fetched and by which
--                              transform version.
--   api_v1_publication_people  (publication, person) for every internal
--                              author, for the filter by person.
--   api_v1_people              the internal people of the roster: name, the
--                              ORCID iD recorded first and every ORCID iD.
--   api_v1_coverage            source coverage, (metric, value), with the
--                              metrics of people_pubs.sync.source_coverage_report
--                              --summary.
--
-- A publication's internal authors are the people linked to an authorship
-- of the curated overlay of any member of its duplicate group, flagged
-- internal at ingest and internal in the roster, one entry per person,
-- ordered by name and then by id: the people of publications_canon_web's
-- internal_authors, in its order. Two people of the same name are two
-- entries. A person whose roster entry is no longer internal is left out
-- until people_pubs.sync.repair_internal_flags corrects the flags.
--
-- The snapshots read publications_canon_web and publication_dedup_map_web,
-- which biblio.refresh_serving_snapshots() refreshes before them in the same
-- transaction, so the duplicate grouping is evaluated once per refresh and
-- all six change together at its commit, with one snapshot_refreshed_at. The
-- function is replaced with the same signature, owner, SECURITY DEFINER and
-- search_path; its grants stay: app_writer alone may execute it.
--
-- They are created with their data, from the serving snapshots as last
-- refreshed, and analysed, so the read API serves at once after the schema
-- upgrade. Every field's source is unknown until ingestion records it
-- (0007). Each refresh after the upgrade brings them up to date.
--
-- PubDex 0.3.0 and earlier neither read nor refresh these views. After an
-- image rollback, its refresh file refreshes the two snapshots it knows, and
-- its attribution command, through this function, all six.
--
-- DB/init/010_ingestion_runtime_schema.sql drops and re-creates
-- publication_dedup_map_web and publications_canon_web. Re-applied to a
-- database with this change, it stops at the first of those drops, which
-- these snapshots depend on, before it reaches any object a schema change
-- redefines. It is re-applied only to a database without a record of schema
-- changes, before the schema upgrade.

CREATE MATERIALIZED VIEW biblio.api_v1_publications AS
WITH authors AS (
  SELECT DISTINCT m.canonical_pub_id AS pub_id, a.person_id, pe.display_name::text AS display_name
  FROM biblio.authorships_curated a
  JOIN biblio.publication_dedup_map_web m ON m.pub_id = a.pub_id
  JOIN app.people pe ON pe.person_id = a.person_id
  WHERE a.person_id IS NOT NULL
    AND a.is_internal_at_ingest IS TRUE
    AND pe.person_kind = 'internal'
),
author_lists AS (
  SELECT pub_id,
         jsonb_agg(jsonb_build_object('person_id', person_id, 'display_name', display_name)
                   ORDER BY display_name, person_id) AS internal_authors
  FROM authors
  GROUP BY pub_id
),
families AS (
  -- people_pubs.config.source_tokens and source_family, as the source
  -- coverage report applies them to source_of_truth.
  SELECT DISTINCT w.pub_id, split_part(lower(btrim(t.token, E' \t\n\r\f\x0b')), '-', 1) AS family
  FROM biblio.publications_canon_web w
  CROSS JOIN LATERAL unnest(string_to_array(w.source_of_truth, '+')) AS t(token)
  WHERE btrim(t.token, E' \t\n\r\f\x0b') <> ''
),
source_lists AS (
  SELECT f.pub_id,
         array_agg(f.family ORDER BY f.family COLLATE "C") AS source_families,
         jsonb_agg(jsonb_build_object('source', f.family,
                                      'fetched_at', e.entry ->> 'fetched_at',
                                      'transform_version', e.entry ->> 'transform_version')
                   ORDER BY f.family COLLATE "C") AS sources
  FROM families f
  LEFT JOIN biblio.publications p ON p.pub_id = f.pub_id
  LEFT JOIN LATERAL (
    -- The family's envelope in source_provenance; manual_csv belongs to
    -- manual, and with several the latest fetch wins. Other keys, such as a
    -- backfill's, name no family.
    SELECT env.value AS entry
    FROM jsonb_each(CASE WHEN jsonb_typeof(p.source_provenance) = 'object'
                         THEN p.source_provenance ELSE '{}'::jsonb END) AS env(key, value)
    WHERE CASE env.key WHEN 'manual_csv' THEN 'manual' ELSE env.key END = f.family
      AND jsonb_typeof(env.value) = 'object'
    ORDER BY env.value ->> 'fetched_at' DESC NULLS LAST
    LIMIT 1
  ) e ON TRUE
  GROUP BY f.pub_id
)
SELECT
  w.pub_id,
  w.doi,
  w.title,
  w.year,
  w.venue,
  CASE WHEN p.field_provenance -> 'title' -> 'value' = to_jsonb(w.title)
       THEN p.field_provenance -> 'title' ->> 'source' END AS title_source,
  CASE WHEN p.field_provenance -> 'year' -> 'value' = to_jsonb(w.year)
       THEN p.field_provenance -> 'year' ->> 'source' END AS year_source,
  CASE WHEN p.field_provenance -> 'venue' -> 'value' = to_jsonb(w.venue)
       THEN p.field_provenance -> 'venue' ->> 'source' END AS venue_source,
  COALESCE(al.internal_authors, '[]'::jsonb) AS internal_authors,
  COALESCE(sl.source_families, '{}'::text[]) AS source_families,
  COALESCE(sl.sources, '[]'::jsonb) AS sources,
  statement_timestamp() AS snapshot_refreshed_at
FROM biblio.publications_canon_web w
LEFT JOIN biblio.publications p ON p.pub_id = w.pub_id
LEFT JOIN author_lists al ON al.pub_id = w.pub_id
LEFT JOIN source_lists sl ON sl.pub_id = w.pub_id
WITH DATA;

CREATE UNIQUE INDEX api_v1_publications_pub_id_uq ON biblio.api_v1_publications (pub_id);
CREATE INDEX api_v1_publications_doi_idx ON biblio.api_v1_publications (lower(doi)) WHERE doi IS NOT NULL;
CREATE INDEX api_v1_publications_year_idx ON biblio.api_v1_publications (year, pub_id);
-- Without a pending list: a lookup of a rare source reads the index alone.
CREATE INDEX api_v1_publications_sources_idx ON biblio.api_v1_publications USING gin (source_families)
  WITH (fastupdate = off);

COMMENT ON MATERIALIZED VIEW biblio.api_v1_publications IS
  'Serving snapshot of the read API v1: the canonical publications of publications_canon_web with their internal '
  'authors, sources and field provenance (a field''s source while field_provenance records it for the value served, '
  'else NULL). Refreshed by biblio.refresh_serving_snapshots().';

CREATE MATERIALIZED VIEW biblio.api_v1_publication_people AS
SELECT DISTINCT v.pub_id, (x.author ->> 'person_id')::bigint AS person_id
FROM biblio.api_v1_publications v
CROSS JOIN LATERAL jsonb_array_elements(v.internal_authors) AS x(author)
WITH DATA;

CREATE UNIQUE INDEX api_v1_publication_people_uq ON biblio.api_v1_publication_people (person_id, pub_id);

COMMENT ON MATERIALIZED VIEW biblio.api_v1_publication_people IS
  'Serving snapshot of the read API v1: (pub_id, person_id) for each internal author of api_v1_publications. '
  'Refreshed by biblio.refresh_serving_snapshots().';

CREATE MATERIALIZED VIEW biblio.api_v1_people AS
SELECT
  pe.person_id,
  pe.display_name::text AS display_name,
  o.orcid,
  COALESCE(o.orcids, '{}'::text[]) AS orcids,
  statement_timestamp() AS snapshot_refreshed_at
FROM app.people pe
LEFT JOIN LATERAL (
  SELECT (array_agg(io.orcid ORDER BY io.created_at, io.orcid))[1] AS orcid,
         array_agg(io.orcid ORDER BY io.orcid) AS orcids
  FROM app.identities_orcid io
  WHERE io.person_id = pe.person_id
) o ON TRUE
WHERE pe.person_kind = 'internal'
WITH DATA;

CREATE UNIQUE INDEX api_v1_people_person_id_uq ON biblio.api_v1_people (person_id);
CREATE INDEX api_v1_people_orcids_idx ON biblio.api_v1_people USING gin (orcids) WITH (fastupdate = off);

COMMENT ON MATERIALIZED VIEW biblio.api_v1_people IS
  'Serving snapshot of the read API v1: the internal people of app.people, with the ORCID iD recorded first (orcid) '
  'and every ORCID iD (orcids). Refreshed by biblio.refresh_serving_snapshots().';

CREATE MATERIALIZED VIEW biblio.api_v1_coverage AS
WITH f AS (
  SELECT cardinality(source_families) AS n, source_families FROM biblio.api_v1_publications
)
SELECT 'total_canonical_publications'::text AS metric, count(*)::bigint AS value FROM f
UNION ALL
SELECT 'publications_with_family=' || fam, count(*) FROM f CROSS JOIN LATERAL unnest(f.source_families) AS fam GROUP BY fam
UNION ALL
SELECT 'single_source_publications', count(*) FILTER (WHERE n = 1) FROM f
UNION ALL
SELECT 'publications_with_n_families=' || n, count(*) FROM f GROUP BY n
WITH DATA;

CREATE UNIQUE INDEX api_v1_coverage_metric_uq ON biblio.api_v1_coverage (metric);

COMMENT ON MATERIALIZED VIEW biblio.api_v1_coverage IS
  'Serving snapshot of the read API v1: source coverage of api_v1_publications as (metric, value), with the metrics '
  'of people_pubs.sync.source_coverage_report --summary. Refreshed by biblio.refresh_serving_snapshots().';

GRANT SELECT ON biblio.api_v1_publications, biblio.api_v1_publication_people,
  biblio.api_v1_people, biblio.api_v1_coverage TO app_readonly, app_writer;

-- Statistics now, so that the first requests are planned with them.
ANALYZE biblio.api_v1_publications, biblio.api_v1_publication_people, biblio.api_v1_people, biblio.api_v1_coverage;

-- As in DB/init/010_ingestion_runtime_schema.sql, which says why the
-- function runs as the snapshots' owner with this search_path: the advisory
-- lock that serializes every refresh, then every serving snapshot, each
-- after those it reads, in the caller's transaction.
-- DB/refresh_publications_canon_web.sql calls it.
CREATE OR REPLACE FUNCTION biblio.refresh_serving_snapshots()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $func$
BEGIN
  PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('biblio.publications_canon_web.refresh'));
  REFRESH MATERIALIZED VIEW CONCURRENTLY biblio.publication_dedup_map_web;
  REFRESH MATERIALIZED VIEW CONCURRENTLY biblio.publications_canon_web;
  REFRESH MATERIALIZED VIEW CONCURRENTLY biblio.api_v1_publications;
  REFRESH MATERIALIZED VIEW CONCURRENTLY biblio.api_v1_publication_people;
  REFRESH MATERIALIZED VIEW CONCURRENTLY biblio.api_v1_people;
  REFRESH MATERIALIZED VIEW CONCURRENTLY biblio.api_v1_coverage;
END;
$func$;

COMMENT ON FUNCTION biblio.refresh_serving_snapshots() IS
  'Refreshes the serving snapshots together -- biblio.publication_dedup_map_web, biblio.publications_canon_web, '
  'biblio.api_v1_publications, biblio.api_v1_publication_people, biblio.api_v1_people and biblio.api_v1_coverage -- '
  'as their owner, under the advisory lock that serializes every refresh; DB/refresh_publications_canon_web.sql '
  'calls it. EXECUTE is granted to app_writer only.';
