-- Creates app.canon_date_policy and biblio.publication_tracking_matches, and gives biblio.publications_canon its tracking path: a Membership tracked always admits the publications its person wrote within it.
-- backward-compatible: yes
--
-- A Membership (a row of app.employments) tracked `always` admits to the
-- canonical list every publication its person wrote between its start date
-- and its end date, both included, also one whose metadata does not name the
-- institution. "Its person wrote" means an authorship of the publication, or
-- of one of its duplicates, linked to the person and flagged internal. The
-- Publication date decides (schema change 0005), and only when it can:
-- a publication the dates cannot place inside or outside the Membership is a
-- review case, not admitted on this path, and listed in canon_review_reasons
-- when it is canonical by another path.
--
-- When the payloads state dates on both sides of a boundary, typically an
-- Online date inside the Membership and a Print date outside it, the
-- institution's date policy decides, held in app.canon_date_policy:
--
--   legacy        the default: the boundary stays undecided, a review case.
--   online_first  the date that demonstrably came first decides: the Online
--                 date when its whole interval ends before the Print date's
--                 begins, the Print date when it ends before the Online
--                 date's begins. It admits only when its whole interval lies
--                 inside the Membership. An order the dates cannot show, or
--                 one another stated date contradicts, stays a review case.
--
-- biblio.publications_canon keeps its 14 columns and appends two:
-- canon_reason (curator_include, attribution_signal or tracking_always, the
-- strongest reason a row is canonical) and canon_review_reasons. Its rules
-- are otherwise unchanged: preprints stay out, a curator's exclusion wins,
-- and the type policy acts before it. While no Membership is tracked
-- `always`, the canonical list is exactly the one without the tracking path.
-- biblio.publications_canon_web keeps its 15 columns; the serving snapshots
-- change when they are next refreshed.

CREATE TABLE app.canon_date_policy (
  singleton boolean PRIMARY KEY DEFAULT TRUE,
  mode text NOT NULL DEFAULT 'legacy',
  note text,
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT canon_date_policy_singleton_chk CHECK (singleton),
  CONSTRAINT canon_date_policy_mode_chk CHECK (mode IN ('legacy', 'online_first')),
  -- Leaving the default needs a note recording the decision: who took it,
  -- when and why. IS NOT NULL, because a check passes when it is NULL.
  CONSTRAINT canon_date_policy_note_chk CHECK (
    mode = 'legacy'
    OR (NULLIF(btrim(note), '') IS NOT NULL
        AND note !~* '(<[^>]*>|\mTODO\M|\mTBD\M|\mFIXME\M|\mXXX\M|\mUNKNOWN\M)')
  )
);

COMMENT ON TABLE app.canon_date_policy IS
  'The institution''s canon date policy, one row: how a Membership''s boundary is decided when a publication''s '
  'dates fall on both sides of it. legacy (default): undecided, a review case; online_first: the Online or Print '
  'date that demonstrably came first decides. Set it with DB/queries/set_canon_date_policy.sql, then refresh '
  'the serving snapshots. Without the row, legacy applies.';

CREATE TRIGGER trg_canon_date_policy_updated
  BEFORE UPDATE ON app.canon_date_policy
  FOR EACH ROW EXECUTE FUNCTION app.set_updated_at();

GRANT SELECT, INSERT, UPDATE, DELETE ON app.canon_date_policy TO app_writer;
GRANT SELECT ON app.canon_date_policy TO app_readonly;

INSERT INTO app.canon_date_policy (mode, note)
VALUES ('legacy', 'default: dates on both sides of a Membership''s boundary leave it undecided, a review case');

-- One row for each canonical publication, author and Membership tracked
-- `always`: whether the Membership admits the publication, and why or why
-- not, in window_verdict. In this order, the first that applies:
--
--   membership_window_missing  the Membership has no start or no end date
--   missing_date               the publication has no year of 1-9999
--   year_only_boundary         only a year is known, and it is the year of
--                              the start or of the end date
--   online_issue_boundary      the payloads state dates on both sides of a
--                              boundary (biblio.publication_date_candidates)
--   in_window                  admitted: the Publication date lies within
--                              the Membership, both dates included
--   outside_window             the Publication date lies outside it
--
-- Under the online_first date policy an online_issue_boundary row takes the
-- verdict of the online rule instead, which online_rule_verdict shows under
-- either policy, so that the effect of a switch can be seen before it:
--
--   online_date_missing, online_date_malformed, online_date_conflicting
--                              the Online date is not usable
--   online_print_order_unknown the dates do not show which came first: the
--                              Print date is not usable, the two intervals
--                              touch or overlap, or another stated date
--                              (Crossref issued or published, or OpenAlex's
--                              date) lies wholly before the one that would
--                              decide (online_print_order contradicted)
--   online_date_inside, print_date_inside
--                              admitted: the deciding date's whole interval
--                              lies within the Membership
--   online_date_before, online_date_after, print_date_before,
--   print_date_after           decided: wholly outside it
--   online_date_too_coarse, print_date_too_coarse
--                              the deciding date's interval, a month or a
--                              year, straddles a boundary
--
-- in_window, online_date_inside and print_date_inside admit. Every other
-- verdict except outside_window and the four decided ones is a review case.
CREATE VIEW biblio.publication_tracking_matches AS
WITH always_employments AS (
  SELECT e.employment_id, e.person_id, e.start_date, e.end_date
  FROM app.employments e
  WHERE e.tracking_policy = 'always'
),
group_authors AS (
  -- An authorship of any duplicate counts for the group's canonical
  -- publication, as for the attribution rules. The uncorrelated EXISTS is
  -- evaluated once, before the join: while no Membership is tracked
  -- `always`, the memberships view is not read at all.
  SELECT DISTINCT m.canonical_pub_id AS pub_id, a.person_id
  FROM biblio.authorships_curated a
  JOIN biblio.publication_dedup_memberships m ON m.pub_id = a.pub_id
  WHERE EXISTS (SELECT 1 FROM app.employments WHERE tracking_policy = 'always')
    AND a.person_id IS NOT NULL
    AND a.is_internal_at_ingest IS TRUE
    AND EXISTS (SELECT 1 FROM always_employments ae WHERE ae.person_id = a.person_id)
),
date_policy AS (
  SELECT COALESCE((SELECT mode FROM app.canon_date_policy WHERE singleton), 'legacy') AS mode
),
verdict_rows AS (
  SELECT
    ga.pub_id,
    ga.person_id,
    ae.employment_id,
    ae.start_date,
    ae.end_date,
    p.year AS publication_year,
    biblio.publication_pub_date(p.year, p.raw_json) AS pub_date,
    biblio.publication_date_precision(p.raw_json) AS pub_date_precision,
    CASE
      WHEN ae.start_date IS NULL OR ae.end_date IS NULL THEN 'membership_window_missing'
      WHEN p.year IS NULL OR p.year NOT BETWEEN 1 AND 9999 THEN 'missing_date'
      WHEN biblio.publication_date_precision(p.raw_json) = 'year'
       AND (p.year = EXTRACT(YEAR FROM ae.start_date)::int OR p.year = EXTRACT(YEAR FROM ae.end_date)::int)
        THEN 'year_only_boundary'
      WHEN EXISTS (SELECT 1 FROM unnest(biblio.publication_date_candidates(p.raw_json)) AS c
                   WHERE c BETWEEN ae.start_date AND ae.end_date)
       AND EXISTS (SELECT 1 FROM unnest(biblio.publication_date_candidates(p.raw_json)) AS c
                   WHERE c < ae.start_date OR c > ae.end_date)
        THEN 'online_issue_boundary'
      WHEN biblio.publication_pub_date(p.year, p.raw_json) BETWEEN ae.start_date AND ae.end_date THEN 'in_window'
      ELSE 'outside_window'
    END AS legacy_verdict,
    od.online_date_start,
    od.online_date_end,
    od.online_date_precision,
    od.online_date_source,
    od.online_date_status,
    pd.print_date_start,
    pd.print_date_end,
    pd.print_date_precision,
    pd.print_date_source,
    pd.print_date_status,
    -- The end of the earliest other stated date, each read like the Online
    -- and Print dates. Only used to refuse an order these dates contradict.
    LEAST(iss.interval_end, pbl.interval_end, oax.interval_end) AS other_date_end
  FROM group_authors ga
  JOIN always_employments ae ON ae.person_id = ga.person_id
  JOIN biblio.publications p ON p.pub_id = ga.pub_id
  CROSS JOIN LATERAL biblio.publication_online_date(p.raw_json) od
  CROSS JOIN LATERAL biblio.publication_print_date(p.raw_json) pd
  CROSS JOIN LATERAL biblio.crossref_date_interval(p.raw_json #> '{crossref,issued}') iss
  CROSS JOIN LATERAL biblio.crossref_date_interval(p.raw_json #> '{crossref,published}') pbl
  CROSS JOIN LATERAL biblio.iso_date_interval(p.raw_json #> '{openalex,publication_date}') oax
),
ordered AS (
  SELECT
    v.*,
    CASE
      WHEN v.online_date_status IS DISTINCT FROM 'ok' OR v.print_date_status IS DISTINCT FROM 'ok' THEN 'unknown'
      WHEN v.online_date_end < v.print_date_start
        THEN CASE WHEN v.other_date_end < v.online_date_start THEN 'contradicted' ELSE 'online_first' END
      WHEN v.print_date_end < v.online_date_start
        THEN CASE WHEN v.other_date_end < v.print_date_start THEN 'contradicted' ELSE 'print_first' END
      ELSE 'unknown'
    END AS online_print_order
  FROM verdict_rows v
),
decided AS (
  SELECT
    o.*,
    CASE
      WHEN o.legacy_verdict <> 'online_issue_boundary' THEN NULL
      WHEN o.online_date_status = 'missing' THEN 'online_date_missing'
      WHEN o.online_date_status = 'malformed' THEN 'online_date_malformed'
      WHEN o.online_date_status = 'conflicting' THEN 'online_date_conflicting'
      WHEN o.online_print_order = 'online_first' THEN
        CASE
          WHEN o.online_date_start >= o.start_date AND o.online_date_end <= o.end_date THEN 'online_date_inside'
          WHEN o.online_date_end < o.start_date THEN 'online_date_before'
          WHEN o.online_date_start > o.end_date THEN 'online_date_after'
          ELSE 'online_date_too_coarse'
        END
      WHEN o.online_print_order = 'print_first' THEN
        CASE
          WHEN o.print_date_start >= o.start_date AND o.print_date_end <= o.end_date THEN 'print_date_inside'
          WHEN o.print_date_end < o.start_date THEN 'print_date_before'
          WHEN o.print_date_start > o.end_date THEN 'print_date_after'
          ELSE 'print_date_too_coarse'
        END
      ELSE 'online_print_order_unknown'
    END AS online_rule_verdict
  FROM ordered o
)
SELECT
  d.pub_id,
  d.person_id,
  d.employment_id,
  d.start_date,
  d.end_date,
  d.publication_year,
  d.pub_date,
  d.pub_date_precision,
  CASE WHEN dp.mode = 'online_first' AND d.online_rule_verdict IS NOT NULL THEN d.online_rule_verdict
       ELSE d.legacy_verdict
  END AS window_verdict,
  dp.mode AS date_policy,
  d.online_date_start,
  d.online_date_end,
  d.online_date_precision,
  d.online_date_source,
  d.online_date_status,
  d.online_rule_verdict,
  d.print_date_start,
  d.print_date_end,
  d.print_date_precision,
  d.print_date_source,
  d.print_date_status,
  d.online_print_order
FROM decided d
CROSS JOIN date_policy dp;

COMMENT ON VIEW biblio.publication_tracking_matches IS
  'One row per canonical publication, internal author and Membership tracked always: window_verdict says whether '
  'the Membership admits the publication (in_window; under the online_first date policy also online_date_inside and '
  'print_date_inside) or why not. online_rule_verdict shows the online_first decision of a boundary row under '
  'either policy. Read by biblio.publications_canon.';

GRANT SELECT ON biblio.publication_tracking_matches TO app_readonly, app_writer;

CREATE OR REPLACE VIEW biblio.publications_canon AS
WITH scope_matches AS (
  SELECT pub_id, mode, decision_id
  FROM biblio.canon_scope_matches
  WHERE scope_type = 'global'
    AND scope_person_id IS NULL
),
attributed AS (
  -- Group-level attribution: the persisted flag on any member of the group
  -- of duplicates attributes the group.
  SELECT pm.canonical_pub_id AS pub_id
  FROM biblio.publication_dedup_memberships pm
  JOIN biblio.publications p ON p.pub_id = pm.pub_id
  WHERE p.institution_attributed IS TRUE
  GROUP BY pm.canonical_pub_id
),
tracking AS (
  -- Empty while no Membership is tracked always. online_date_inside and
  -- print_date_inside admit only under online_first: the row's date_policy
  -- is checked as well as its verdict.
  SELECT
    t.pub_id,
    bool_or(t.window_verdict = 'in_window'
            OR (t.window_verdict IN ('online_date_inside', 'print_date_inside') AND t.date_policy = 'online_first'))
      AS always_in_window,
    array_agg(DISTINCT t.window_verdict) FILTER (WHERE t.window_verdict IN (
      'membership_window_missing', 'missing_date', 'year_only_boundary', 'online_issue_boundary',
      'online_date_missing', 'online_date_malformed', 'online_date_conflicting', 'online_print_order_unknown',
      'online_date_too_coarse', 'print_date_too_coarse')) AS review_reasons
  FROM biblio.publication_tracking_matches t
  GROUP BY t.pub_id
)
SELECT
  pc.pub_id,
  pc.doi,
  pc.title,
  pc.year,
  pc.venue,
  pc.source_of_truth,
  pc.dedup_candidate_count,
  pc.dedup_canonical_locked,
  pc.dedup_confirm_decision_id,
  sm.mode AS canon_scope_mode,
  sm.decision_id AS canon_scope_decision_id,
  pc.internal_authors,
  pc.internal_affiliations,
  (pc.doi IS NULL) AS is_provisional,
  CASE
    WHEN sm.mode = 'include' THEN 'curator_include'
    WHEN att.pub_id IS NOT NULL THEN 'attribution_signal'
    WHEN tr.always_in_window IS TRUE THEN 'tracking_always'
  END AS canon_reason,
  tr.review_reasons AS canon_review_reasons
FROM biblio.publications_clean pc
JOIN biblio.publications pcanon ON pc.pub_id = pcanon.pub_id
LEFT JOIN scope_matches sm ON sm.pub_id = pc.pub_id
LEFT JOIN attributed att ON att.pub_id = pc.pub_id
LEFT JOIN tracking tr ON tr.pub_id = pc.pub_id
WHERE pcanon.is_preprint IS NOT TRUE
  AND COALESCE(sm.mode, '') <> 'exclude'
  AND (sm.mode = 'include' OR att.pub_id IS NOT NULL OR tr.always_in_window IS TRUE);

COMMENT ON COLUMN biblio.publications_canon.canon_reason IS
  'Why the publication is canonical, the strongest reason first: curator_include, attribution_signal (the '
  'attribution rules attribute its group of duplicates) or tracking_always (a Membership tracked always admits it).';

COMMENT ON COLUMN biblio.publications_canon.canon_review_reasons IS
  'The verdicts of biblio.publication_tracking_matches that a Membership tracked always could not decide for this '
  'publication; NULL when there are none.';
