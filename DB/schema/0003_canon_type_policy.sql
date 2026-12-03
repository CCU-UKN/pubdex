-- Creates app.canon_type_policy, the institution's rule for which kinds of output enter the canonical list, and applies it in biblio.publication_dedup_memberships.
-- backward-compatible: yes
--
-- Which kinds of output count, journal articles only or every peer-reviewed
-- output, is the institution's reporting decision. One row holds it:
--
--   deny   the canonical list admits every publication except those whose
--          type is listed. A publication whose type no source states is
--          admitted.
--   allow  the canonical list admits only publications whose type is listed.
--          A publication whose type no source states is refused.
--
-- The default is deny with a list that includes every type the per-provider
-- filters of the view exclude and ORCID's types for data sets, software and
-- working papers: nothing the filters exclude is admitted, and a data set
-- only ORCID lists stays out as one Crossref lists does.
--
-- A publication's type is the first one stated by Crossref, ORCID and
-- OpenAlex, in that order, then trimmed and lower-cased. A blank type does
-- not fall through to the next source: the first type stated is blank, so
-- the publication's type is unstated.
--
-- The view keeps its per-provider filters and its 17 columns; the policy only
-- narrows the set they admit. It joins the policy row once per query. Without
-- the row the canonical list is empty. The serving snapshots change when they
-- are next refreshed. Set the policy with an UPDATE that also sets
-- updated_at, then refresh the snapshots.

CREATE TABLE app.canon_type_policy (
  singleton   boolean PRIMARY KEY DEFAULT TRUE CHECK (singleton),
  mode        text NOT NULL DEFAULT 'deny' CHECK (mode IN ('deny', 'allow')),
  types       text[] NOT NULL DEFAULT ARRAY[
                'dataset', 'data-set', 'posted-content', 'preprint', 'peer-review',
                'reference-entry', 'other', 'paratext', 'editorial', 'erratum',
                'data paper', 'software', 'working-paper'
              ],
  note        text,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO app.canon_type_policy (singleton, note)
VALUES (TRUE, 'default: deny the types the per-provider filters exclude and the types of data sets, software and working papers')
ON CONFLICT (singleton) DO NOTHING;

COMMENT ON TABLE app.canon_type_policy IS
  'The institution''s canon type policy, one row. deny: the canonical list admits every publication except those '
  'whose type (biblio.publication_resolved_type) is listed, and admits one whose type no source states; allow: it '
  'admits only the listed types. Set it with an UPDATE that also sets updated_at, then refresh the serving '
  'snapshots. Without the row the canonical list is empty.';

GRANT SELECT, INSERT, UPDATE, DELETE ON app.canon_type_policy TO app_writer;
GRANT SELECT ON app.canon_type_policy TO app_readonly;

CREATE FUNCTION biblio.publication_resolved_type(p_raw_json jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $func$
  SELECT lower(NULLIF(btrim(COALESCE(
    p_raw_json -> 'crossref' ->> 'type',
    p_raw_json -> 'orcid' ->> 'type',
    p_raw_json -> 'openalex' ->> 'type'
  )), ''));
$func$;

COMMENT ON FUNCTION biblio.publication_resolved_type(jsonb) IS
  'The publication''s type: the first one Crossref, ORCID and OpenAlex state, in that order, trimmed and '
  'lower-cased; NULL when no source states one or the first one stated is blank.';

-- For queries of one's own. It reads the policy row on every call; the view
-- joins the row once per query instead.
CREATE FUNCTION biblio.publication_type_admitted(p_raw_json jsonb) RETURNS boolean
LANGUAGE sql STABLE AS $func$
  SELECT CASE
    WHEN (SELECT mode FROM app.canon_type_policy WHERE singleton) = 'allow'
      THEN biblio.publication_resolved_type(p_raw_json)
             = ANY (SELECT lower(unnest(types)) FROM app.canon_type_policy WHERE singleton)
    ELSE COALESCE(
      biblio.publication_resolved_type(p_raw_json)
        <> ALL (SELECT lower(unnest(types)) FROM app.canon_type_policy WHERE singleton),
      TRUE)   -- deny: a type no source states is admitted
  END;
$func$;

COMMENT ON FUNCTION biblio.publication_type_admitted(jsonb) IS
  'Whether app.canon_type_policy admits the publication with this raw_json, by the policy alone, without the '
  'per-provider filters of the view. It lower-cases the listed types without trimming them; under allow it gives '
  'NULL for a publication whose type no source states; without the policy row it admits every publication.';

CREATE OR REPLACE VIEW biblio.publication_dedup_memberships AS
WITH pub_keys AS (
  SELECT
    p.*,
    lower(regexp_replace(btrim(p.title), '\s+', ' ', 'g')) AS norm_title,
    NULLIF(lower(
      regexp_replace(
        regexp_replace(btrim(COALESCE(p.doi, '')), '^\s*doi:\s*', '', 'i'),
        '^\s*https?://(?:dx\.)?doi\.org/', '', 'i'
      )
    ), '') AS doi_key
  FROM biblio.publications p
),
durable_override_matches AS (
  SELECT
    p.pub_id,
    d.decision_id,
    d.mode,
    CASE WHEN d.mode IN ('merge_to', 'confirm_winner') THEN winner.pub_id ELSE NULL END AS winner_pub_id,
    row_number() OVER (
      PARTITION BY p.pub_id
      ORDER BY
        CASE
          WHEN d.subject_doi_key IS NOT NULL AND p.doi_key = d.subject_doi_key THEN 0
          ELSE 1
        END,
        d.updated_at DESC,
        d.decision_id DESC
    ) AS rn
  FROM pub_keys p
  JOIN biblio.publication_dedup_decisions d
    ON d.active IS TRUE
   AND (
      (d.subject_doi_key IS NOT NULL AND p.doi_key = d.subject_doi_key)
      OR
      (
        d.subject_doi_key IS NULL
        AND
        d.subject_title_key IS NOT NULL
        AND p.norm_title = d.subject_title_key
        AND (d.subject_year IS NULL OR p.year = d.subject_year)
      )
    )
  LEFT JOIN LATERAL (
    SELECT wp.pub_id
    FROM pub_keys wp
    WHERE d.mode IN ('merge_to', 'confirm_winner')
      AND (
        (d.winner_doi_key IS NOT NULL AND wp.doi_key = d.winner_doi_key)
        OR
        (
          d.winner_doi_key IS NULL
          AND
          d.winner_title_key IS NOT NULL
          AND wp.norm_title = d.winner_title_key
          AND (d.winner_year IS NULL OR wp.year = d.winner_year)
        )
      )
    ORDER BY
      CASE
        WHEN d.winner_doi_key IS NOT NULL AND wp.doi_key = d.winner_doi_key THEN 0
        ELSE 1
      END,
      wp.is_preprint,
      wp.pub_id
    LIMIT 1
  ) winner ON TRUE
  WHERE d.mode = 'keep_separate'
     OR winner.pub_id IS NOT NULL
),
durable_overrides AS (
  SELECT pub_id, decision_id, mode, winner_pub_id
  FROM durable_override_matches
  WHERE rn = 1
),
canon_type_policy AS (
  -- Read once and joined, never called per row: a function that reads the
  -- policy table for every publication makes the snapshot refresh slow.
  SELECT
    mode,
    ARRAY(SELECT lower(btrim(t)) FROM unnest(types) t) AS types
  FROM app.canon_type_policy
  WHERE singleton
),
source_typed AS (
  SELECT
    p.pub_id,
    p.title,
    p.year,
    p.venue,
    p.doi,
    p.source_of_truth,
    p.is_preprint,
    COALESCE(o.mode, durable.mode) AS dedup_override_mode,
    CASE
      WHEN o.mode IS NOT NULL THEN o.winner_pub_id
      ELSE durable.winner_pub_id
    END AS dedup_override_winner_pub_id,
    durable.decision_id AS durable_dedup_decision_id,
    p.norm_title,
    CASE
      WHEN COALESCE(o.mode, durable.mode) = 'keep_separate'
        THEN p.norm_title || '#pub:' || p.pub_id::TEXT
      ELSE p.norm_title
    END AS dedup_key,
    CASE
      WHEN pol.mode = 'allow'
        THEN biblio.publication_resolved_type(p.raw_json) = ANY (pol.types)
      ELSE COALESCE(biblio.publication_resolved_type(p.raw_json) <> ALL (pol.types), TRUE)
    END AS type_admitted,
    COALESCE((p.raw_json -> 'crossref' ->> 'type') = ANY (
      ARRAY['dataset', 'posted-content', 'peer-review', 'reference-entry', 'other', 'preprint']
    ), FALSE) AS excluded_by_crossref_type,
    (
      COALESCE((p.raw_json -> 'openalex' ->> 'type') = ANY (
        ARRAY['dataset', 'preprint', 'paratext', 'peer-review', 'other', 'editorial', 'erratum']
      ), FALSE)
      AND (p.raw_json -> 'crossref' ->> 'type') IS NULL
    ) AS excluded_by_openalex_type
  FROM pub_keys p
  CROSS JOIN canon_type_policy pol
  LEFT JOIN biblio.publication_dedup_overrides o ON o.pub_id = p.pub_id
  LEFT JOIN durable_overrides durable ON durable.pub_id = p.pub_id
),
base AS (
  SELECT *
  FROM source_typed
  WHERE NOT (
    excluded_by_crossref_type
    OR excluded_by_openalex_type
  )
    -- The institution's policy, after the per-provider filters: it only
    -- narrows what they admit. Under allow, a type no source states leaves
    -- type_admitted NULL, which the WHERE clause treats as false.
    AND type_admitted
),
confirmed_winners AS (
  SELECT DISTINCT ON (b.dedup_key)
    b.dedup_key,
    COALESCE(b.dedup_override_winner_pub_id, b.pub_id) AS confirmed_pub_id,
    b.durable_dedup_decision_id AS confirm_decision_id
  FROM base b
  WHERE b.dedup_override_mode = 'confirm_winner'
    AND EXISTS (
      SELECT 1
      FROM base bw
      WHERE bw.pub_id = COALESCE(b.dedup_override_winner_pub_id, b.pub_id)
    )
  ORDER BY
    b.dedup_key,
    b.durable_dedup_decision_id DESC NULLS LAST,
    b.pub_id DESC
),
dedup AS (
  SELECT
    dedup_key,
    (array_agg(
      pub_id
      ORDER BY
        is_preprint,
        CASE
          WHEN source_of_truth ILIKE '%manual%' THEN 0
          WHEN source_of_truth ILIKE '%funding%' THEN 0
          ELSE 1
        END,
        CASE
          WHEN doi ~* '(/v[0-9]+$|\.v[0-9]+$|_v[0-9]+$)' THEN 1
          ELSE 0
        END,
        pub_id
    ))[1] AS canonical_pub_id
  FROM base
  GROUP BY dedup_key
),
merge_winners AS (
  SELECT DISTINCT b.dedup_override_winner_pub_id AS pub_id
  FROM base b
  WHERE b.dedup_override_mode = 'merge_to'
    AND b.dedup_override_winner_pub_id IS NOT NULL
    AND EXISTS (
      SELECT 1 FROM base bw WHERE bw.pub_id = b.dedup_override_winner_pub_id
    )
),
canonical_map AS (
  SELECT
    b.pub_id,
    b.dedup_key,
    CASE
      WHEN cw.confirmed_pub_id IS NOT NULL THEN cw.confirmed_pub_id
      WHEN mw.pub_id IS NOT NULL THEN b.pub_id
      WHEN b.dedup_override_mode = 'merge_to'
        AND b.dedup_override_winner_pub_id IS NOT NULL
        AND EXISTS (
          SELECT 1 FROM base bw WHERE bw.pub_id = b.dedup_override_winner_pub_id
        )
        THEN b.dedup_override_winner_pub_id
      ELSE d.canonical_pub_id
    END AS canonical_pub_id,
    cw.confirmed_pub_id,
    cw.confirm_decision_id
  FROM base b
  JOIN dedup d ON d.dedup_key = b.dedup_key
  LEFT JOIN merge_winners mw ON mw.pub_id = b.pub_id
  LEFT JOIN confirmed_winners cw ON cw.dedup_key = b.dedup_key
),
group_sizes AS (
  SELECT canonical_pub_id, count(*) AS candidate_count
  FROM canonical_map
  GROUP BY canonical_pub_id
)
SELECT
  b.pub_id,
  cm.canonical_pub_id,
  (b.pub_id = cm.canonical_pub_id) AS is_canonical,
  gs.candidate_count,
  b.doi,
  b.title,
  b.year,
  b.venue,
  b.source_of_truth,
  b.is_preprint,
  b.dedup_key,
  b.dedup_override_mode,
  b.dedup_override_winner_pub_id,
  b.durable_dedup_decision_id,
  cm.confirmed_pub_id,
  (cm.confirmed_pub_id IS NOT NULL AND cm.canonical_pub_id = cm.confirmed_pub_id) AS canonical_locked,
  cm.confirm_decision_id AS confirm_winner_decision_id
FROM base b
JOIN canonical_map cm ON cm.pub_id = b.pub_id
JOIN group_sizes gs ON gs.canonical_pub_id = cm.canonical_pub_id;
