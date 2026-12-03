#!/usr/bin/env bash
# Schema smoke test: the baseline from an empty database, re-application of
# the runtime patch, then the schema upgrade, then a second schema upgrade
# with nothing left to do.
#
# Proves that DB/init/ bootstraps the baseline, the full schema of PubDex
# 0.1.0, from an EMPTY PostgreSQL database, without the record of schema
# changes; that the runtime patch (010_ingestion_runtime_schema.sql) is
# idempotent: re-applying it to the baseline must succeed without errors,
# leave every expected object in place, the login roles' use of the schema
# holding the extensions included, and create no record; that it applies as
# well after the maintenance role has been removed from this run's own
# cluster, as in a database restored elsewhere, and does not create the role;
# that the schema upgrade (python -m people_pubs.schema upgrade, run
# as the deployments run it: as the superuser that applied the baseline, with
# the password from the file PEOPLE_DB_PASSWORD_FILE names) then applies every
# schema change of DB/schema/, records each in pubdex.schema_changes, leaves
# app_readonly reading and app_writer writing every table of app, biblio and
# activity and using every sequence there, and lets both read the record and
# nothing else of it; that schema change 0002 copies an attempt of the
# attribution backfill, seeded on the baseline, into activity.backfill_attempts
# and leaves the old table as it was; that schema change 0003 seeds the type
# policy and replaces the memberships view with one that applies it; that
# schema change 0004 adds the tracking policy of a Membership; that schema
# changes 0005 and 0006 replace the date view, seed the date policy and give
# the canonical view its tracking path and two more columns, leaving the
# serving snapshot's columns as they were; and that a second schema upgrade
# finds nothing to do and changes nothing, as status confirms. The runtime patch is re-applied before the schema upgrade, never
# after it: re-applied to an upgraded database it would put back the
# baseline's definitions of the views a schema change redefines.
#
# Runs against a disposable Docker container with its own data volume. Both
# carry a unique per-run name and a run label, and PostgreSQL is published
# only on a loopback port Docker picks, which the schema upgrade, run from
# .venv on the host, connects to. The cleanup is registered before anything is
# created and runs on every ordinary exit and after SIGINT, SIGTERM or SIGHUP
# -- also after a failed start -- ignoring further signals meanwhile. It
# removes only what carries this run's label, and the run's private temporary
# directory, and then confirms that nothing is left. SIGKILL skips the
# cleanup; a failed removal or a daemon that stops answering can leave
# something behind as well, but then the run says so, prints the commands that
# find the leftovers, and fails. Existing containers and volumes are never
# touched: a name collision aborts instead of taking the resource over, and
# parallel runs do not interfere. The superuser password is random,
# independent of the printed run id, and reaches Docker through the
# environment rather than a command line, and the schema upgrade through a
# pipe from the shell; it is on no command line and in no file, and the
# container log tail printed after a failed bootstrap has it masked. This
# lifecycle is shared with the other Docker-backed scripts through
# lib/disposable_postgres.sh.
#
#   ./run_migration_smoke.sh                 # full run (needs Docker and .venv)
#   SMOKE_PG_IMAGE=postgres:16@sha256:<digest> ./run_migration_smoke.sh
#   (DISPOSABLE_PG_IMAGE sets the image of all three Docker-backed scripts at once)
set -euo pipefail
cd "$(dirname "$0")"

DB_DIR="$PWD"
PYTHON="$DB_DIR/../.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
  echo "ERROR: no interpreter at .venv/bin/python" >&2
  echo "Create it from the repository root with:" >&2
  echo "  ./setup_venv.sh" >&2
  exit 1
fi
IMAGE="${SMOKE_PG_IMAGE:-${DISPOSABLE_PG_IMAGE:-postgres:16}}"
WAIT_SECONDS="${SMOKE_WAIT_SECONDS:-120}"
LABEL_KEY="pubdex.migration-smoke.run"
RESOURCE_PREFIX="pubdex-migration-smoke-"
PASSWORD_PREFIX="smoke"
# The schema changes the schema upgrade has to apply, in order.
SCHEMA_CHANGES=()
for change in "$DB_DIR"/schema/*.sql; do
  if [ -e "$change" ]; then
    SCHEMA_CHANGES+=("$(basename "$change" .sql)")
  fi
done
if [ "${#SCHEMA_CHANGES[@]}" -eq 0 ]; then
  echo "ERROR: DB/schema/ holds no schema change." >&2
  exit 1
fi
RELEASE="$(tr -d '[:space:]' < "$DB_DIR/../VERSION")"
# shellcheck source=lib/disposable_postgres.sh
source "$DB_DIR/lib/disposable_postgres.sh"
pg_begin_run
pg_make_workdir

echo "[1/7] Starting disposable PostgreSQL ($IMAGE) with DB/init/ mounted (run $RUN_ID)..."
pg_start loopback

echo "[2/7] Waiting for bootstrap (${PG_INIT_SCRIPTS[*]}) to finish, up to ${WAIT_SECONDS}s..."
pg_wait_for_bootstrap
pg_report_server
pg_loopback_port

# The schema upgrade, in a subshell whose environment holds only what it
# needs, every connection setting naming the disposable database. The
# password reaches it as the deployments hand it over, in the file
# PEOPLE_DB_PASSWORD_FILE names: here a pipe, which printf, a shell builtin,
# fills, so it appears on no command line and in no file.
schema_runner() (
  home="${HOME:-$WORKDIR}"
  path="$PATH"
  lang="${LANG:-C.UTF-8}"
  clear_exports
  export HOME="$home" PATH="$path" LANG="$lang" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$DB_DIR" PEOPLE_PUBS_SKIP_DOTENV=1 \
    PGHOST=127.0.0.1 PGHOSTADDR=127.0.0.1 PGPORT="$PORT" PGUSER=postgres PGDATABASE=people_db \
    PGSSLMODE=disable PGSERVICEFILE=/dev/null PGSYSCONFDIR="$WORKDIR" PGPASSFILE=/dev/null \
    PEOPLE_DB_PASSWORD_FILE=/dev/fd/3
  exec "$PYTHON" -m people_pubs.schema "$@" 3< <(printf '%s\n' "$PGPASS")
)

check_objects() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
DECLARE
  missing text := '';
  rel text;
BEGIN
  FOREACH rel IN ARRAY ARRAY[
    -- 000_init.sql bootstrap tables
    'app.people', 'app.identities_orcid', 'app.employments', 'app.person_keys',
    'biblio.publications', 'biblio.authorships',
    'pii.people_pii', 'pii.orcid_payloads', 'pii.orcid_emails',
    'pii.publication_author_emails',
    'activity.source_refresh_state', 'activity.refresh_run_log',
    -- 010 runtime-patch tables (curation durability)
    'biblio.publication_dedup_decisions', 'biblio.publication_dedup_overrides',
    'biblio.authorship_manual_overrides', 'biblio.curation_review_queue',
    'app.person_name_aliases_manual', 'app.institution_attribution_rules',
    -- 010 view chain consumed by the read layer
    'biblio.publications_clean', 'biblio.publications_canon',
    'biblio.publications_canon_web', 'biblio.authorships_curated',
    'biblio.member_open_access_pdfs'
  ] LOOP
    IF to_regclass(rel) IS NULL THEN
      missing := missing || ' ' || rel;
    END IF;
  END LOOP;
  IF missing <> '' THEN
    RAISE EXCEPTION 'schema smoke failed, missing relations:%', missing;
  END IF;
  -- Narrow SECURITY DEFINER PII functions must exist (PII write path)
  IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
      WHERE n.nspname = 'pii') < 4 THEN
    RAISE EXCEPTION 'schema smoke failed: expected pii.* helper functions';
  END IF;
  -- Per-source ingest envelope column
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'biblio' AND table_name = 'publications'
      AND column_name = 'source_provenance'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: biblio.publications.source_provenance missing';
  END IF;
  -- Institutional attribution: configurable rules, cached flag, and a signal
  -- that reads the rules table (so it must be STABLE, never IMMUTABLE).
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'biblio' AND table_name = 'publications'
      AND column_name = 'institution_attributed'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: biblio.publications.institution_attributed missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'biblio' AND p.proname = 'institution_attribution_signal'
      AND p.provolatile = 's'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: biblio.institution_attribution_signal missing or not STABLE';
  END IF;
  IF (SELECT count(*) FROM app.institution_attribution_rules) <> 0 THEN
    RAISE EXCEPTION 'schema smoke failed: attribution rules must ship empty';
  END IF;
  IF (SELECT biblio.institution_attribution_signal('{"any": "payload"}'::jsonb)) THEN
    RAISE EXCEPTION 'schema smoke failed: an empty rule set must attribute nothing';
  END IF;

  -- Provisional flag on the canon view
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'biblio' AND table_name = 'publications_canon'
      AND column_name = 'is_provisional'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: publications_canon.is_provisional missing';
  END IF;
  -- Member OA-PDF harvesting view: stable manifest fields and read-only access.
  IF (
    SELECT count(*)
    FROM information_schema.columns
    WHERE table_schema = 'biblio'
      AND table_name = 'member_open_access_pdfs'
      AND column_name IN (
        'pub_id', 'pdf_url', 'pdf_license', 'rights_tier',
        'member_count', 'member_person_ids', 'members'
      )
  ) <> 7 THEN
    RAISE EXCEPTION 'schema smoke failed: member_open_access_pdfs columns missing';
  END IF;
  IF NOT has_table_privilege(
    'app_readonly',
    'biblio.member_open_access_pdfs',
    'SELECT'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: app_readonly cannot read member_open_access_pdfs';
  END IF;
END $$;
SQL
}

check_member_oa_view() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
DECLARE
  member_id BIGINT;
  external_id BIGINT;
  direct_pub_id BIGINT;
  fallback_pub_id BIGINT;
  external_pub_id BIGINT;
  no_pdf_pub_id BIGINT;
  matched_count INT;
  fallback_url TEXT;
  fallback_rights TEXT;
BEGIN
  INSERT INTO app.people (person_kind, display_name)
  VALUES ('internal', 'Migration Smoke Member')
  RETURNING person_id INTO member_id;

  INSERT INTO app.people (person_kind, display_name)
  VALUES ('external', 'Migration Smoke External')
  RETURNING person_id INTO external_id;

  INSERT INTO biblio.publications (doi, title, source_of_truth, raw_json)
  VALUES (
    '10.0000/member-oa-direct-smoke',
    'Member OA direct PDF smoke',
    'openalex',
    jsonb_build_object(
      'openalex', jsonb_build_object(
        'id', 'https://openalex.org/W000000001',
        'open_access', jsonb_build_object('is_oa', TRUE, 'oa_status', 'gold'),
        'best_oa_location', jsonb_build_object(
          'pdf_url', 'https://example.invalid/direct.pdf',
          'landing_page_url', 'https://example.invalid/direct',
          'license', 'cc-by'
        ),
        'locations', jsonb_build_array()
      )
    )
  )
  RETURNING pub_id INTO direct_pub_id;

  INSERT INTO biblio.publications (doi, title, source_of_truth, raw_json)
  VALUES (
    '10.0000/member-oa-fallback-smoke',
    'Member OA fallback PDF smoke',
    'openalex',
    jsonb_build_object(
      'openalex', jsonb_build_object(
        'id', 'https://openalex.org/W000000002',
        'open_access', jsonb_build_object('is_oa', TRUE, 'oa_status', 'green'),
        'best_oa_location', jsonb_build_object(
          'landing_page_url', 'https://example.invalid/fallback'
        ),
        'locations', jsonb_build_array(
          jsonb_build_object('landing_page_url', 'https://example.invalid/no-pdf'),
          jsonb_build_object(
            'pdf_url', 'https://example.invalid/fallback.pdf',
            'license', 'cc-by-nc'
          )
        )
      )
    )
  )
  RETURNING pub_id INTO fallback_pub_id;

  INSERT INTO biblio.publications (doi, title, source_of_truth, raw_json)
  VALUES (
    '10.0000/external-oa-smoke',
    'External OA PDF smoke',
    'openalex',
    jsonb_build_object(
      'openalex', jsonb_build_object(
        'open_access', jsonb_build_object('is_oa', TRUE, 'oa_status', 'gold'),
        'best_oa_location', jsonb_build_object(
          'pdf_url', 'https://example.invalid/external.pdf',
          'license', 'cc-by'
        ),
        'locations', jsonb_build_array()
      )
    )
  )
  RETURNING pub_id INTO external_pub_id;

  INSERT INTO biblio.publications (doi, title, source_of_truth, raw_json)
  VALUES (
    '10.0000/member-oa-no-pdf-smoke',
    'Member OA without PDF smoke',
    'openalex',
    jsonb_build_object(
      'openalex', jsonb_build_object(
        'open_access', jsonb_build_object('is_oa', TRUE, 'oa_status', 'green'),
        'best_oa_location', jsonb_build_object(
          'landing_page_url', 'https://example.invalid/member-no-pdf'
        ),
        'locations', jsonb_build_array()
      )
    )
  )
  RETURNING pub_id INTO no_pdf_pub_id;

  INSERT INTO biblio.authorships (pub_id, person_id, author_position)
  VALUES
    (direct_pub_id, member_id, 1),
    (fallback_pub_id, member_id, 1),
    (external_pub_id, external_id, 1),
    (no_pdf_pub_id, member_id, 1);

  SELECT count(*)
    INTO matched_count
  FROM biblio.member_open_access_pdfs
  WHERE pub_id IN (direct_pub_id, fallback_pub_id, external_pub_id, no_pdf_pub_id);

  IF matched_count <> 2 THEN
    RAISE EXCEPTION
      'member OA view smoke failed: expected 2 eligible publications, got %',
      matched_count;
  END IF;

  SELECT pdf_url, rights_tier
    INTO fallback_url, fallback_rights
  FROM biblio.member_open_access_pdfs
  WHERE pub_id = fallback_pub_id;

  IF fallback_url IS DISTINCT FROM 'https://example.invalid/fallback.pdf'
     OR fallback_rights IS DISTINCT FROM 'explicit_open_license' THEN
    RAISE EXCEPTION
      'member OA view smoke failed: fallback URL/license selection is wrong';
  END IF;

  DELETE FROM biblio.publications
  WHERE pub_id IN (direct_pub_id, fallback_pub_id, external_pub_id, no_pdf_pub_id);
  DELETE FROM app.people
  WHERE person_id IN (member_id, external_id);
END $$;
SQL
}

# Seeds authorship rows whose is_internal_at_ingest disagrees with the linked
# person's app.people.person_kind -- the shape older ingestion produced, when
# the flag was set from "a person was matched at all". Re-applying the runtime
# patch must repair them.
seed_legacy_internal_flags() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
DECLARE
  internal_id BIGINT;
  external_id BIGINT;
  pub BIGINT;
BEGIN
  INSERT INTO app.people (person_kind, display_name)
  VALUES ('internal', 'Smoke Internal Author')
  RETURNING person_id INTO internal_id;

  INSERT INTO app.people (person_kind, display_name)
  VALUES ('external', 'Smoke External Author')
  RETURNING person_id INTO external_id;

  INSERT INTO biblio.publications (doi, title, source_of_truth)
  VALUES ('10.0000/internal-flag-repair-smoke', 'Internal flag repair smoke', 'crossref')
  RETURNING pub_id INTO pub;

  INSERT INTO biblio.authorships
    (pub_id, person_id, author_position, author_name, is_internal_at_ingest)
  VALUES
    (pub, internal_id, 1, 'Smoke Internal Author', FALSE),
    (pub, external_id, 2, 'Smoke External Author', TRUE),
    (pub, NULL,        3, 'Smoke Unlinked Author', TRUE);
END $$;
SQL
}

check_internal_flag_repair() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
DECLARE
  seeded INT;
  wrong INT;
BEGIN
  -- Guard against a vacuous pass: the seeded rows must actually be there.
  SELECT count(*)
    INTO seeded
  FROM biblio.authorships a
  JOIN biblio.publications p ON p.pub_id = a.pub_id
  WHERE p.doi = '10.0000/internal-flag-repair-smoke';

  IF seeded <> 3 THEN
    RAISE EXCEPTION
      'internal-flag repair check is vacuous: expected 3 seeded rows, found %',
      seeded;
  END IF;

  SELECT count(*)
    INTO wrong
  FROM biblio.authorships a
  JOIN biblio.publications p ON p.pub_id = a.pub_id
  LEFT JOIN app.people pe ON pe.person_id = a.person_id
  WHERE p.doi = '10.0000/internal-flag-repair-smoke'
    AND a.is_internal_at_ingest
        IS DISTINCT FROM COALESCE(pe.person_kind = 'internal', FALSE);

  IF wrong <> 0 THEN
    RAISE EXCEPTION
      'internal-flag repair failed: % authorship row(s) still disagree with person_kind',
      wrong;
  END IF;

  DELETE FROM biblio.publications WHERE doi = '10.0000/internal-flag-repair-smoke';
  DELETE FROM app.people
  WHERE display_name IN ('Smoke Internal Author', 'Smoke External Author');
END $$;
SQL
}

# Schema change 0003 seeds the type policy, deny with the 13 default types,
# and replaces biblio.publication_dedup_memberships with a view that reads it.
check_type_policy() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM app.canon_type_policy WHERE singleton AND mode = 'deny' AND cardinality(types) = 13) THEN
    RAISE EXCEPTION 'schema smoke failed: the type policy is not deny with the 13 default types';
  END IF;
  IF pg_get_viewdef('biblio.publication_dedup_memberships') NOT LIKE '%app.canon_type_policy%' THEN
    RAISE EXCEPTION 'schema smoke failed: biblio.publication_dedup_memberships does not apply the type policy';
  END IF;
END $$;
SQL
}

# Schema change 0004 adds the tracking policy of a Membership, NOT NULL with
# the default when_mentioned and its check, the unique index the employment
# upsert's ON CONFLICT names, and the index of the always Memberships. A
# Membership seeded on the baseline before the schema upgrade has to get the
# default.
seed_membership() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
INSERT INTO app.people (person_kind, display_name) VALUES ('internal', 'Smoke Membership Person');
INSERT INTO app.employments (person_id, org_name, start_date)
SELECT person_id, 'Smoke Organisation', DATE '2021-03-01'
FROM app.people WHERE display_name = 'Smoke Membership Person';
SQL
}

check_tracking_policy() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT FROM information_schema.columns
    WHERE table_schema = 'app' AND table_name = 'employments' AND column_name = 'tracking_policy'
      AND data_type = 'text' AND is_nullable = 'NO' AND column_default = '''when_mentioned''::text'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: app.employments.tracking_policy is not text NOT NULL DEFAULT when_mentioned';
  END IF;
  IF NOT EXISTS (
    SELECT FROM pg_constraint
    WHERE conrelid = 'app.employments'::regclass AND conname = 'employments_tracking_policy_chk'
      AND pg_get_constraintdef(oid) LIKE '%always%when_mentioned%'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: the check of app.employments.tracking_policy is missing';
  END IF;
  IF NOT EXISTS (
    SELECT FROM pg_indexes
    WHERE schemaname = 'app' AND indexname = 'ux_employments_person_org_start'
      AND indexdef LIKE 'CREATE UNIQUE INDEX % ON app.employments USING btree (person_id, org_name, start_date)'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: the unique index of (person_id, org_name, start_date) is missing';
  END IF;
  IF NOT EXISTS (
    SELECT FROM pg_indexes
    WHERE schemaname = 'app' AND indexname = 'idx_employments_tracking_always'
      AND indexdef LIKE '%WHERE (tracking_policy = ''always''::text)'
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: the index of the always Memberships is missing';
  END IF;
  IF (SELECT tracking_policy FROM app.employments e JOIN app.people p USING (person_id)
      WHERE p.display_name = 'Smoke Membership Person') IS DISTINCT FROM 'when_mentioned' THEN
    RAISE EXCEPTION 'schema smoke failed: a Membership of the baseline did not get when_mentioned';
  END IF;
END $$;
SQL
}

# Schema changes 0005 and 0006: the date view reads the date readers, the
# date policy is legacy with a note, the canonical view keeps its 14 columns
# and appends canon_reason and canon_review_reasons, its serving snapshot keeps
# its 15, and the tracking view is empty while no Membership is tracked always.
check_canon_tracking() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
DECLARE
  canon text[];
  snapshot text[];
BEGIN
  IF pg_get_viewdef('biblio.publications_with_pub_date') NOT LIKE '%publication_pub_date%' THEN
    RAISE EXCEPTION 'schema smoke failed: biblio.publications_with_pub_date does not read the date readers';
  END IF;
  IF NOT EXISTS (SELECT FROM app.canon_date_policy WHERE singleton AND mode = 'legacy' AND btrim(note) <> '') THEN
    RAISE EXCEPTION 'schema smoke failed: the date policy is not legacy with a note';
  END IF;
  SELECT array_agg(attname::text ORDER BY attnum) INTO canon FROM pg_attribute
  WHERE attrelid = 'biblio.publications_canon'::regclass AND attnum > 0 AND NOT attisdropped;
  SELECT array_agg(attname::text ORDER BY attnum) INTO snapshot FROM pg_attribute
  WHERE attrelid = 'biblio.publications_canon_web'::regclass AND attnum > 0 AND NOT attisdropped;
  IF cardinality(canon) <> 16 OR canon[15:16] <> ARRAY['canon_reason', 'canon_review_reasons']
     OR canon[1:14] <> snapshot[1:14] OR cardinality(snapshot) <> 15
     OR snapshot[15] <> 'snapshot_refreshed_at' THEN
    RAISE EXCEPTION 'schema smoke failed: the canonical view has %, its snapshot %', canon, snapshot;
  END IF;
  IF EXISTS (SELECT FROM app.employments WHERE tracking_policy = 'always')
     OR EXISTS (SELECT FROM biblio.publication_tracking_matches) THEN
    RAISE EXCEPTION 'schema smoke failed: a Membership is tracked always or the tracking view is not empty';
  END IF;
END $$;
SQL
}

# Schema change 0002 copies the attribution backfill's attempts from
# activity.attribution_backfill_attempts into activity.backfill_attempts and
# leaves the old table as it is. One attempt in the old table's shape, seeded
# on the baseline before the schema upgrade, has to arrive intact.
seed_attribution_attempt() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
INSERT INTO biblio.publications (doi, title, source_of_truth)
VALUES ('10.5555/smoke-attribution-attempt', 'Smoke attribution attempt', 'orcid');
INSERT INTO activity.attribution_backfill_attempts
  (pub_id, attempt_count, first_attempt_at, last_attempt_at, last_outcome,
   missing_before, missing_after, became_attributed)
SELECT pub_id, 3, '2026-01-02T03:04:05Z', '2026-02-03T04:05:06Z', 'no_new_payload',
       ARRAY['crossref'], ARRAY['crossref'], FALSE
FROM biblio.publications WHERE doi = '10.5555/smoke-attribution-attempt';
SQL
}

check_attribution_copy() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM activity.backfill_attempts b
    JOIN biblio.publications p ON p.pub_id = b.pub_id
    WHERE p.doi = '10.5555/smoke-attribution-attempt'
      AND b.backfill = 'attribution'
      AND b.attempt_count = 3
      AND b.first_attempt_at = '2026-01-02T03:04:05Z'
      AND b.last_attempt_at = '2026-02-03T04:05:06Z'
      AND b.last_outcome = 'no_new_payload'
      AND b.details = '{"missing_before": ["crossref"], "missing_after": ["crossref"], "became_attributed": false}'::jsonb
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: the attribution attempt was not copied into activity.backfill_attempts';
  END IF;
  IF (SELECT count(*) FROM activity.backfill_attempts) <> 1 THEN
    RAISE EXCEPTION 'schema smoke failed: activity.backfill_attempts holds more than the copied attempt';
  END IF;
  IF NOT EXISTS (
    SELECT 1
    FROM activity.attribution_backfill_attempts a
    JOIN biblio.publications p ON p.pub_id = a.pub_id
    WHERE p.doi = '10.5555/smoke-attribution-attempt'
      AND a.attempt_count = 3 AND a.missing_after = ARRAY['crossref']
  ) THEN
    RAISE EXCEPTION 'schema smoke failed: activity.attribution_backfill_attempts lost the attempt it held';
  END IF;
  DELETE FROM biblio.publications WHERE doi = '10.5555/smoke-attribution-attempt';
  IF EXISTS (SELECT 1 FROM activity.backfill_attempts)
     OR EXISTS (SELECT 1 FROM activity.attribution_backfill_attempts) THEN
    RAISE EXCEPTION 'schema smoke failed: deleting the publication left an attempt behind';
  END IF;
END $$;
SQL
}

# The login roles may use the schema that holds the extensions -- citext and
# its operators are found only then -- and may not create objects there;
# maintenance reaches no application schema. `check_role_grants absent`
# instead requires that the maintenance role does not exist.
check_role_grants() {
  local maintenance=false
  if [ "$1" = present ]; then maintenance=true; fi
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db \
    -v maintenance="$maintenance" <<'SQL'
DO $$
DECLARE
  role_name TEXT;
BEGIN
  FOREACH role_name IN ARRAY ARRAY['app_readonly', 'app_writer'] LOOP
    IF NOT has_schema_privilege(role_name, 'public', 'USAGE')
       OR has_schema_privilege(role_name, 'public', 'CREATE') THEN
      RAISE EXCEPTION 'schema smoke failed: % needs USAGE but not CREATE on schema public', role_name;
    END IF;
  END LOOP;
END $$;
\if :maintenance
DO $$
BEGIN
  IF NOT has_schema_privilege('maintenance', 'public', 'USAGE')
     OR has_schema_privilege('maintenance', 'public', 'CREATE') THEN
    RAISE EXCEPTION 'schema smoke failed: maintenance needs USAGE but not CREATE on schema public';
  END IF;
  IF has_schema_privilege('maintenance', 'app', 'USAGE')
     OR has_schema_privilege('maintenance', 'biblio', 'USAGE')
     OR has_schema_privilege('maintenance', 'activity', 'USAGE') THEN
    RAISE EXCEPTION 'schema smoke failed: maintenance reaches an application schema';
  END IF;
END $$;
\else
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'maintenance') THEN
    RAISE EXCEPTION 'schema smoke failed: re-applying the runtime patch created the maintenance role';
  END IF;
END $$;
\endif
SQL
}

reapply_runtime_patch() {
  docker exec "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db \
    -f /docker-entrypoint-initdb.d/010_ingestion_runtime_schema.sql >/dev/null
}

# The baseline has had no schema change: DB/init/ creates no record.
check_baseline_without_record() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DO $$
BEGIN
  IF to_regnamespace('pubdex') IS NOT NULL THEN
    RAISE EXCEPTION 'schema smoke failed: the baseline already holds the schema pubdex';
  END IF;
END $$;
SQL
}

# The record holds exactly the schema changes of DB/schema/, numbered from 1,
# applied by this checkout's release; the application roles read it and
# nothing else of the schema pubdex, maintenance (where it exists) and PUBLIC
# nothing of it;
# app_readonly reads every table of app, biblio and activity, app_writer
# writes each of them and uses each sequence there.
check_schema_upgrade() {
  local changes
  changes="$(IFS=,; echo "${SCHEMA_CHANGES[*]}")"
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db \
    -v changes="$changes" -v release="$RELEASE" <<'SQL'
SELECT set_config('smoke.changes', :'changes', false), set_config('smoke.release', :'release', false) \g /dev/null
DO $$
DECLARE
  recorded text[];
  missing text;
BEGIN
  SELECT array_agg(name ORDER BY number) INTO recorded FROM pubdex.schema_changes;
  IF recorded IS DISTINCT FROM string_to_array(current_setting('smoke.changes'), ',') THEN
    RAISE EXCEPTION 'schema smoke failed: the record holds %, not the schema changes of DB/schema/ (%)',
      recorded, current_setting('smoke.changes');
  END IF;
  IF EXISTS (SELECT FROM pubdex.schema_changes WHERE number <> left(name, 4)::integer
             OR release <> current_setting('smoke.release') OR applied_by <> 'postgres') THEN
    RAISE EXCEPTION 'schema smoke failed: a recorded change has another number, release or role';
  END IF;
  IF NOT (has_schema_privilege('app_readonly', 'pubdex', 'USAGE')
          AND has_schema_privilege('app_writer', 'pubdex', 'USAGE')
          AND has_table_privilege('app_readonly', 'pubdex.schema_changes', 'SELECT')
          AND has_table_privilege('app_writer', 'pubdex.schema_changes', 'SELECT')) THEN
    RAISE EXCEPTION 'schema smoke failed: the application roles cannot read the record';
  END IF;
  -- A list of privileges asks whether any of them is held.
  IF has_table_privilege('app_readonly', 'pubdex.schema_changes', 'INSERT, UPDATE, DELETE, TRUNCATE')
     OR has_table_privilege('app_writer', 'pubdex.schema_changes', 'INSERT, UPDATE, DELETE, TRUNCATE')
     OR has_schema_privilege('app_readonly', 'pubdex', 'CREATE')
     OR has_schema_privilege('app_writer', 'pubdex', 'CREATE')
     -- In parentheses: PL/pgSQL ends an IF condition at its first THEN outside them.
     OR (CASE WHEN EXISTS (SELECT FROM pg_roles WHERE rolname = 'maintenance')
              THEN has_schema_privilege('maintenance', 'pubdex', 'USAGE') ELSE false END)
     OR EXISTS (SELECT FROM pg_namespace n, aclexplode(n.nspacl) a
                WHERE n.nspname = 'pubdex' AND a.grantee = 0) THEN
    RAISE EXCEPTION 'schema smoke failed: a role may do more with the record than read it';
  END IF;
  SELECT string_agg(format('%I.%I', n.nspname, c.relname), ', ') INTO missing
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname IN ('app', 'biblio', 'activity')
    AND CASE WHEN c.relkind = 'S' THEN NOT has_sequence_privilege('app_writer', c.oid, 'USAGE')
             WHEN c.relkind IN ('r', 'p') THEN NOT (
               has_table_privilege('app_readonly', c.oid, 'SELECT')
               AND has_table_privilege('app_writer', c.oid, 'SELECT')
               AND has_table_privilege('app_writer', c.oid, 'INSERT')
               AND has_table_privilege('app_writer', c.oid, 'UPDATE')
               AND has_table_privilege('app_writer', c.oid, 'DELETE'))
             ELSE false END;
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'schema smoke failed: the application roles lack their privileges on %', missing;
  END IF;
END $$;
SQL
}

# The record, row by row, to compare before and after a step that must not
# change it.
record_snapshot() {
  docker exec "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -At -U postgres -d people_db -c \
    "SELECT number, name, sha256, backward_compatible, release, applied_at, applied_by
     FROM pubdex.schema_changes ORDER BY number"
}

check_record_unchanged() {  # check_record_unchanged <snapshot> <step>
  local now
  now="$(record_snapshot)"
  if [ "$now" != "$1" ]; then
    echo "ERROR: schema smoke failed: $2 changed the record of schema changes." >&2
    exit 1
  fi
}

echo "[3/7] Verifying expected schema objects after fresh bootstrap..."
check_objects
check_member_oa_view
check_role_grants present
check_baseline_without_record
echo "      OK — the baseline, without a record of schema changes"

seed_legacy_internal_flags

echo "[4/7] Re-applying 010_ingestion_runtime_schema.sql (idempotency)..."
reapply_runtime_patch
check_objects
check_member_oa_view
check_internal_flag_repair
check_role_grants present
check_baseline_without_record
echo "      OK — patch re-applied cleanly, all objects still present, still no record"

# A database restored into another cluster can lack the maintenance role,
# which only 000_init.sql creates; the runtime patch has to apply there too,
# and must not create the role.
echo "[5/7] Re-applying it once more after removing the maintenance role from this run's cluster..."
docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -q -U postgres -d people_db <<'SQL'
DROP OWNED BY maintenance;
DROP ROLE maintenance;
SQL
reapply_runtime_patch
check_objects
check_member_oa_view
check_role_grants absent
check_baseline_without_record
echo "      OK — patch re-applied without the role, and did not create it"

seed_attribution_attempt
seed_membership

echo "[6/7] Applying the schema upgrade (python -m people_pubs.schema upgrade)..."
schema_runner upgrade
check_schema_upgrade
check_objects
check_role_grants absent
check_attribution_copy
check_type_policy
check_tracking_policy
check_canon_tracking
echo "      OK — ${#SCHEMA_CHANGES[@]} schema change(s) applied and recorded: ${SCHEMA_CHANGES[*]}"
echo "      OK — the attribution backfill's attempt copied into activity.backfill_attempts; the old table kept it"
echo "      OK — the type policy seeded and applied by the memberships view"
echo "      OK — the tracking policy and the employment indexes added; the baseline's Membership got when_mentioned"
echo "      OK — the date view replaced, the date policy legacy, canon's two columns appended, its snapshot's kept"

echo "[7/7] Applying the schema upgrade again: nothing is left to do..."
record="$(record_snapshot)"
schema_runner upgrade
schema_runner status
check_record_unchanged "$record" "the second schema upgrade"
check_schema_upgrade
check_type_policy
check_tracking_policy
check_canon_tracking
echo "      OK — the second schema upgrade changed nothing"

echo "PASS: the schema upgrade applied every schema change of DB/schema/ once, and a second run had nothing to do."
echo "PASS: schema bootstraps from empty DB and the runtime patch is re-runnable."
