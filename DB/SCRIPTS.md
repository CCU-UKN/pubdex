# DB Scripts

This file lists the scripts that interact with the publications/people database,
their purpose, and a minimal example.

Notes:
- Run from `DB/` or set `PYTHONPATH=DB` when using `python -m ...`.
- DB connection uses `PEOPLE_DB_DSN` or `PG*` env vars unless `--dsn` is provided.
- The server has to authenticate every connection by SCRAM, and GSSAPI
  encryption is not negotiated (`require_auth=scram-sha-256`,
  `gssencmode=disable`). A server that asks for
  a cleartext or MD5 password, for GSSAPI or for no authentication at all is
  refused with `authentication method requirement "scram-sha-256" failed`,
  before any password is sent. To use such a server on purpose, set
  `require_auth` in `--dsn` or `PEOPLE_DB_DSN`, or `PGREQUIREAUTH` in the
  environment or `DB/.env` — `PGREQUIREAUTH=none`, for example, for a local
  socket with peer authentication; a value set there is kept, and so is one
  for `gssencmode` or `PGGSSENCMODE`. A connection service file cannot
  loosen it.
- `PEOPLE_DB_PASSWORD_FILE` names a file holding the password instead of
  `PGPASSWORD` (one line; one trailing line break is removed); it takes
  precedence over a password `DB/.env` would fill in, and a different
  `PGPASSWORD` set at the same time is a configuration error (status 2). The
  command then sets `PGPASSWORD` from the file within its own process, so
  that its connections, and those of the commands it starts, use it. The
  Compose deployment gives the ingestion commands their password this way.
- In the Compose deployment of the repository root, the `people_pubs.sync`
  commands run in the application image:
  `docker compose run --rm ingest python -m people_pubs.sync.<command> ...`
  (`../DEPLOYMENT.md`, "Ingestion").

### PubDex canonical web snapshot

`DB/refresh_publications_canon_web.sh`

- Waits for the PostgreSQL container to become ready.
- Refreshes `biblio.publication_dedup_map_web` and `biblio.publications_canon_web`
  concurrently, both inside one transaction: readers keep the previous pair
  until the commit publishes the new pair together, and a failure rolls both
  back.
- Serializes overlapping refreshes with a transaction-level PostgreSQL advisory
  lock, shared with the attribution command's refresh.
- Is intended for a six-hour scheduled cadence, not for serving requests.

### PubDex canon snapshot freshness alert

`DB/check_canon_web_freshness.sh`

- Companion stale-snapshot alert for cron email (`MAILTO`).
- Exits non-zero with an `ALERT:` line on stderr when the freshest
  `biblio.publications_canon_web` row is older than `CANON_WEB_MAX_AGE_HOURS`
  (default 24) — catching a refresh that *never ran* (host down, cron disabled),
  which the refresh script itself cannot detect.
- Schedule on its own cron cadence (e.g. hourly), independent of the refresh:
```
MAILTO=ops@example.org
17 * * * * /path/to/DB/check_canon_web_freshness.sh
```

### DB restore helper
`DB/restore_db.sh`
- Restore `people_db` from backups in `DB/backups` (latest dump by default).
- This development helper uses `--no-owner`: restored objects belong to
  `--db-user` (normally the superuser `postgres`). It retains the dump's
  privileges, including default privileges and read-only access by both
  application roles to `pubdex.schema_changes`. Referenced roles must exist
  already or be restored from the globals file. It does not replay released
  schema changes to repair grants.
- Supports explicit files via `--dump`/`--globals`/`--curation`. After the
  dump it applies `init/010_ingestion_runtime_schema.sql` only when the
  restored database has no record of schema changes (`pubdex.schema_changes`),
  as a dump from before the record existed; it never re-applies it to a
  database with the record, whose schema changes may redefine the baseline's
  views. It then runs the schema upgrade (`python -m people_pubs.schema
  upgrade`), as `--db-user` on `--db-name`, with the host, port and password
  of the environment or `DB/.env`, and imports the timestamp-matched
  `people_curation_*.json` when present.
- Use `--no-globals`, `--no-curation`, `--no-runtime-schema-patch` or
  `--no-schema-upgrade` only for intentional partial restores; with
  `--no-schema-upgrade` the database keeps the backup's schema, which this
  checkout's application refuses while a schema change is outstanding.
- Example:
```
./restore_db.sh -y
```

The canonical Compose restore in `../DEPLOYMENT.md` retains both ownership
and privileges and does not reapply the baseline patch. Its procedure is
separate. `./run_disposable_integration.sh` exercises this development helper
with an explicit disposable container and synthetic dump, with globals,
curation, configuration loading and backup discovery disabled, once with a
dump that has only the baseline and once with one that has the record, then
checks restored values, the schema record, ownership, the type and date
policies, the canonical view, schema support and role boundaries.

### DB role password sync helper
`DB/sync_db_role_passwords.sh`
- Check or apply PostgreSQL role passwords from `DB/.env`.
- Uses:
  - `APP_READONLY_PASSWORD`
  - `APP_WRITER_PASSWORD`
  - `MAINTENANCE_PASSWORD`
- `--check` verifies that the env values currently work.
- `--apply` runs `ALTER ROLE` for any of those variables that are set, then verifies login.
- A new database's roles have no password until `--apply` gives them theirs
  (`init/000_init.sql` creates them without one).
- Examples:
```
./sync_db_role_passwords.sh --check
./sync_db_role_passwords.sh --apply
```

### Role passwords of the Compose deployment
`DB/init/020_role_passwords.sh`
- Runs once, when the PostgreSQL image initialises an empty volume, after the
  SQL files; the Compose deployment runs the copy its application image
  carries, which its `bootstrap` service puts in place. With `PEOPLE_PUBS_APP_READONLY_PASSWORD_FILE` and
  `PEOPLE_PUBS_APP_WRITER_PASSWORD_FILE` set, as `compose.yaml` sets them, it
  gives `app_readonly` and `app_writer` the passwords of those secret files
  and takes the login away from `maintenance`; with neither set it changes
  nothing.
- The password reaches the server only as a SCRAM verifier that psql computes
  (`\password`), never as SQL text, a command-line argument or output. Files
  are checked first: one line, UTF-8, at most 4096 bytes, the two roles with
  different passwords, neither the superuser's.
- `--stdin` sets the passwords of `postgres`, `app_readonly` and
  `app_writer` on a running server from its standard input, one line
  `<role><TAB><password>` each, checked as the files are, and then has to
  open a new TCP connection as each role that the server authenticated by
  that password (`SYSTEM_USER` `scram-sha-256`). It reads no file: a running
  container keeps seeing a file that was replaced on the host in its old
  version. `../set_passwords.sh` calls it with the host's files
  (`../DEPLOYMENT.md`, "Changing a password").

### Compose deployment: secret files and image
`create_secrets.sh`, `set_passwords.sh`, `build_image.sh` (repository root)
- `./create_secrets.sh` creates the deployment's three password files with
  random passwords, in `secrets/` (mode 700; files 444) or the directory
  `PEOPLE_PUBS_SECRETS_DIR` names. It never overwrites a file, prints no
  password, and on a rerun only adds what is missing and checks what is there;
  `--check` creates nothing and only checks.
- `./set_passwords.sh` gives the database roles of the running stack the
  passwords their files hold now, after an operator changed a file, in place
  or by replacement. It checks the files, that PostgreSQL runs, and that new
  containers of the read service and of ingestion read the host's bytes,
  before it sends the passwords to `020_role_passwords.sh --stdin`; any
  options go to `docker compose` (`-p`, `-f`, `--env-file`). Then restart the
  read service: `docker compose restart api`, `docker compose up --wait`
  (`../DEPLOYMENT.md`, "Changing a password").
- `./build_image.sh` builds the deployment's two images from the checkout:
  the application image, as `pubdex:local` or the `--tag` given, and the
  PostgreSQL image, PostgreSQL built from its verified source without
  SQL/XML, as `pubdex-postgres:local` or the `--postgres-tag` given; both
  labelled with the release version (`VERSION`), the source revision
  (`<commit>-dirty` for a working tree with changes) and the build time, the
  application image also with the transform version. It refuses the release
  version as tag for a modified working tree. Details: `../DEPLOYMENT.md`,
  "The application image" and "The PostgreSQL image".
- With `PEOPLE_PUBS_IMAGE=pubdex:local` and
  `PEOPLE_PUBS_POSTGRES_IMAGE=pubdex-postgres:local` in `.env`, they are the
  one-time preparation of a clone; `docker compose up --wait` then starts the stack,
  and creates no secret file and builds no image itself. A published image
  replaces the build and the clone: the image carries `compose.yaml` and both
  scripts (`../DEPLOYMENT.md`, "Setting up").
```
./create_secrets.sh                              # once
./build_image.sh                                 # once
echo 'PEOPLE_PUBS_IMAGE=pubdex:local' >> .env    # once
echo 'PEOPLE_PUBS_POSTGRES_IMAGE=pubdex-postgres:local' >> .env    # once
docker compose up --wait                         # the one command that starts the stack
```

### Compose deployment: acceptance test
`run_stack_acceptance.sh` (repository root)
- Starts `compose.yaml` in a Compose project of its own
  (`pubdex-acceptance-<run id>`), with the images built from the checkout or
  those `--image <reference>` and `--postgres-image <reference>` name (pulled
  first with `--pull`; never built or replaced), runs the synthetic demonstration inside it as
  `app_writer`, reads the publication over HTTP as `app_readonly`, and checks
  readiness across a database restart, persistence across recreation and
  `down`/`up`, and that no password occurs in its output. `--expect-version
  <version>` and `--expect-revision <commit>` require exactly those labels
  of a given image. It starts `compose.yaml` alone in a project directory of
  its own and checks that the stack mounts nothing but its volumes and the
  secret files; it prints the image's identity and whether the image carries
  that `compose.yaml`. `--release` verifies a release: it requires the image
  to carry exactly that version and commit, and starts the `compose.yaml`
  the image carries, which has to name that version; the PostgreSQL image's
  labels have to be the same, and SQL/XML has to be unavailable in its
  server.
- Its project, secret files and run label are its own; it refuses to start
  when any of them exists already, ignores `.env`, `compose.override.yaml` and
  `COMPOSE_*` settings, and afterwards removes exactly what it created,
  confirming it. Stage 6 of `../run_ci_suite.sh`; details:
  `../DEPLOYMENT.md`, "Checking a deployment", and `TESTING_STRATEGY.md`.
```
./run_stack_acceptance.sh
./run_stack_acceptance.sh --release --pull --image ghcr.io/ccu-ukn/pubdex:<version>@sha256:<digest> \
  --postgres-image ghcr.io/ccu-ukn/pubdex-postgres:<version>@sha256:<postgres digest> \
  --expect-version <version> --expect-revision <commit>   # in any clone: it starts the image's compose.yaml
```

### Compose deployment: the operator's workflow
`run_operator_acceptance.sh` (repository root)
- Runs the procedures of `../DEPLOYMENT.md` as written, in a Compose project
  of its own (`pubdex-operator-<run id>`) with the images built from the
  checkout or those `--image <reference>` and `--postgres-image <reference>`
  name (never built or pulled):
  a copy of `compose.yaml`, `create_secrets.sh` and `set_passwords.sh`, and
  nothing else of the checkout — the schema comes from the image — configured by an
  `.env` file — project name, image, a relative secrets directory, a port
  and the log level — on the ordinary network; a synthetic roster of mode
  `0600` imported on standard input with `add_people --csv -
  --no-orcid-lookup`; an attribution rule, the bundled ORCID and Crossref
  payloads through `fixture_demo`, the refresh, `GET /v1/publications` and
  the export; the three passwords changed with `set_passwords.sh`, the files
  overwritten in place and then replaced by rename, without a restart of
  PostgreSQL; a dump restored into a new stack after `docker compose down
  --volumes` (`../DEPLOYMENT.md`, "Backup and restore"); and the role model
  of `../DEPLOYMENT.md`, "Roles and personal data", on the restored
  database. Each step is checked by what it leaves: the database's records,
  the served and exported row, new connections accepted with the new
  passwords and refused with the old, a refusal that changed nothing, the
  same counts and publication after the restore.
- It contacts no metadata provider, refuses to start when its project
  exists already, keeps every password and roster entry out of its output,
  and afterwards removes exactly what it created, confirming it. Stage 7 of
  `../run_ci_suite.sh`; details: `../DEPLOYMENT.md`, "Checking a deployment",
  and `TESTING_STRATEGY.md`.
```
./run_operator_acceptance.sh
./run_operator_acceptance.sh --image ghcr.io/ccu-ukn/pubdex:<version> \
  --postgres-image ghcr.io/ccu-ukn/pubdex-postgres:<version>   # in a clone at its commit
```

### Schema upgrade
`python -m people_pubs.schema upgrade|status` (`people_pubs/schema.py`)
- `upgrade` applies, in number order, every schema change of `schema/` the
  database has not had yet, each in a transaction of its own, and records
  it in `pubdex.schema_changes`; a second run changes nothing. It runs as
  the role that owns the PubDex schema, and refuses a database without the
  baseline, with an edited schema change, or with a later PubDex release's
  schema change that is not backward compatible. `status` reports the
  recorded and the outstanding changes and changes nothing (exit status 3
  when an upgrade would apply something).
- `--wait <seconds>` waits for the server; `--lock-timeout <seconds>`
  (upgrade) bounds the wait for another schema upgrade and for each lock.
  It connects as the ingestion commands do. The Compose deployment runs it
  as its one-shot service `schema-upgrade` at every `docker compose up`,
  the Helm chart as a Job (`../DEPLOYMENT.md`, "Upgrading to a new release";
  `../VERSIONING.md`, "Schema changes and the schema upgrade"; the rules for
  writing a schema change: `../RELEASING.md`).
```
python -m people_pubs.schema status
python -m people_pubs.schema upgrade
```

### Compose deployment: upgrades between PubDex releases
`run_upgrade_acceptance.sh` (repository root)
- Carries out, with an operator's commands, the upgrades and rollbacks of
  the Compose deployment between PubDex releases, in Compose projects of
  its own (`pubdex-upgrade-<run>-...`): `release.sh` builds test release A
  of the checkout and test releases B1 and B2 with the test-only overlay;
  A is upgraded to B1, a backward-compatible schema change, and rolled
  back by swapping the images; then to B2, a schema change that is not
  backward compatible, which A refuses, and rolled back by restoring the
  backup; and the published preceding release, by the digests of the
  release record, is upgraded to A and rolled back. Stage 11 of
  `../run_ci_suite.sh`; details: `TESTING_STRATEGY.md`.
```
./run_upgrade_acceptance.sh
```

### PubDex releases: build, verify, publish, and their checks
`release.sh`, `run_release_rehearsal.sh` (repository root);
`DB/release_record.py`, `DB/check_release_notes.py`, `DB/check_version_guard.py`
- `./release.sh build` builds the artifact set of a PubDex release — the
  source archive, the Helm chart's package, both images, an SBOM of each,
  the provenance record and the checksum file — into
  `dist/pubdex-<version>/` and verifies it; `verify <dir>` checks such a
  directory again; `setup` pulls the pinned SBOM tool once per machine;
  `publish <dir> --repository-prefix <registry>/<namespace>` pushes the two
  images, a step only the maintainer runs. `--test <name>` builds a test
  release of the checkout as it is, which is never published.
  `../RELEASING.md` is the procedure.
- `./run_release_rehearsal.sh` rehearses a PubDex release with a test
  release, publishing nothing: stage 10 of `../run_ci_suite.sh`.
- `DB/release_record.py` reads the release record, `../releases/`
  (`entry`, `field`, `preceding`, `floor`); `DB/check_release_notes.py`
  checks the release notes of `VERSION` in `../CHANGELOG.md` against the
  tree; and `DB/check_version_guard.py` refuses a tree that carries a
  published version but ships other files. Both checks run in stage 1
  (`../run_checks.sh`).
```
./release.sh setup
./release.sh build --test try
./run_release_rehearsal.sh
python3 DB/release_record.py preceding
.venv/bin/python DB/check_release_notes.py
```

### Stateful refresh runner (DB-backed staleness)
`DB/people_pubs/sync/refresh_state_runner.py`
- Uses `activity.source_refresh_state` to run only stale items and persist `last_attempt_at/last_success_at/last_error_at`.
- For `source=orcid_profile`, also propagates ORCID external last-updated into `external_updated_at`.
- If available, writes per-run history rows to `activity.refresh_run_log` (one row per executed job item).
- Automatically reads `DB/.env` (next to `refresh_jobs.json`) and maps `POSTGRES_*` vars to `PG*` for cron-safe DB auth.
- If `PGUSER` is `app_writer`, `app_readonly`, `maintenance`, or `postgres`, password resolution prefers the matching `APP_WRITER_PASSWORD`, `APP_READONLY_PASSWORD`, `MAINTENANCE_PASSWORD`, or `POSTGRES_PASSWORD`.
- Scheduled jobs should normally call `DB/run_refresh_job.sh`; it waits for `peopledb-postgres` readiness before invoking this runner.
- Supports:
  - `scope_type=person`: run one module invocation per due `person_id`
  - `scope_type=query`: run one module invocation per due `scope_key`
- Current default jobs in `refresh_jobs.json`:
  - `orcid_profiles_person` (3 months, limit 30)
  - `orcid_works_person` (14 days, limit 30)
  - `crossref_search_orcid_person` (14 days, limit 30)
  - `crossref_backfill_query` (14 days query-scope; `--attempt-cooldown-days 30`, no title search;
    a run with a failed publication exits 1 and is recorded as failed)
  - `semantic_backfill_query` (30 days query-scope; `--attempt-cooldown-days 30`; searches by
    title where the DOI lookup finds nothing)
  - `dblp_backfill_query` (30 days query-scope; searches by title for a publication without a DOI)
  - `low_source_canon_backfill_query` (6 days query-scope; canon rows with fewer than 4 non-`unknown` `source_of_truth` tokens)
- `stale_after_hours` exists for jobs a daily cron must not skip. With `stale_after_days: 1`, a
  10:00 cron whose previous run finished at 10:05 sees 23h55m elapsed, is judged not due, and
  skips — then drifts. A threshold below the cron period avoids that.
- Person-scope jobs process the `limit` stalest *due* people per run, so with a few hundred ORCID people at limit 30 the real refresh cycle is ~10–14 days. The two daily discovery jobs (`orcid_works`, `crossref_search_orcid`) therefore use `stale_after_days: 14` — a 6-day target is unreachable at that throughput and just makes the state table read perpetually overdue. The 90-day/3-month jobs keep up comfortably.
- Default config: `DB/refresh_jobs.json`
- Example:
```
# list jobs
python -m people_pubs.sync.refresh_state_runner --config refresh_jobs.json --list

# dry-run (does not update state table)
python -m people_pubs.sync.refresh_state_runner --config refresh_jobs.json --dry-run --debug

# run only ORCID person-scope refreshes
python -m people_pubs.sync.refresh_state_runner --config refresh_jobs.json --only orcid_profiles_person --stop-on-error

# run only Crossref-by-ORCID person refreshes
python -m people_pubs.sync.refresh_state_runner --config refresh_jobs.json --only crossref_search_orcid_person --stop-on-error

# run one job directly (per-job invocation still works for ad-hoc runs)
python -m people_pubs.sync.refresh_state_runner --config refresh_jobs.json --only crossref_search_orcid_person --stop-on-error
```

The installed crontab invokes the two bundle scripts rather than listing every
ingestion job, so the job list has a single source of truth
(`RunAllDayly.sh`/`RunAllWeekly.sh`, both git-tracked) and jobs run
sequentially (each waits for the previous instead of racing the shared
advisory lock). Copy the portable `DB/cron.example` to the machine-local,
git-ignored `DB/cron`, replace `REPO_ROOT`, and install it with
`crontab DB/cron`. Keep the independent canon refresh and freshness check in
that file as well:

```
# monthly log rotation
30 09 1 * * cd .../DB && ./rotate_logs.sh >> rotate_logs.log 2>&1
# daily: backup + per-person refresh (RunAllDayly.sh)
00 10 * * * cd .../DB && ./RunAllDayly.sh >> RunAllDayly.log 2>> RunAllDayly.err.log
# weekly Wed: metadata backfills, incl. low_source_canon (RunAllWeekly.sh)
15 12 * * 3 cd .../DB && ./RunAllWeekly.sh >> RunAllWeekly.log 2>> RunAllWeekly.err.log
# canon serving snapshot: six-hour refresh + hourly stale check
17 */6 * * * cd .../DB && ./refresh_publications_canon_web.sh >> refresh_publications_canon_web.log 2>&1
47 * * * * cd .../DB && ./check_canon_web_freshness.sh >> check_canon_web_freshness.log 2>&1
```

### Preflight discovery searches (avoid mass ingestion)

Affiliation/funding discovery jobs can match huge result sets — a Crossref
`query.affiliation` for a research centre matches ~1.4M records (it is an "any
word" match, not a phrase).
Before enabling or widening one, preflight it. `--estimate` reports how many records
a query would match and exits without ingesting or touching the DB:

```
# one query
python -m people_pubs.sync.crossref_search \
  --affiliation "<your centre>" \
  --from-year 2019 --to-year 2026 --estimate

# every scheduled discovery job: table of raw match / cap / post-filter / verdict
python -m people_pubs.sync.estimate_search_jobs
```

Which portals are exact vs "any word", and which require `--require-affiliation-match`
(Crossref) — and why — are documented in `INGEST_SEARCH_SEMANTICS.md`. The guardrails
are enforced offline by `tests/test_refresh_jobs_guardrails.py` and
`tests/test_ingest_caps.py` (both in `./run_tests.sh`).

### Cron wrappers
`DB/wait_for_postgres.sh`
- Waits until `peopledb-postgres` accepts PostgreSQL connections.
- Default timeout: `300` seconds; override with the first argument or `DB_WAIT_TIMEOUT_SECONDS`.

`DB/run_refresh_job.sh`
- Waits for Postgres, then runs `people_pubs.sync.refresh_state_runner`.
- Uses the tracked `refresh_jobs.json`, which runs routine ingestion as `app_writer`.
- Pass runner args directly after the script name.

`DB/run_backup.sh`
- Waits for Postgres, writes a same-timestamp backup bundle under
  `DB/backups/`, and deletes backups older than 30 days.
- Bundle contents:
  - `people_db_*.dump`
  - `people_globals_*.sql`
  - `people_curation_*.json`

Examples:
```
./wait_for_postgres.sh 60
./run_refresh_job.sh --list
./run_refresh_job.sh --only orcid_profiles_person --dry-run
./run_backup.sh
```

Quick status query:
```sql
SELECT source, scope_type, max(last_success_at) AS last_success_at, max(last_error_at) AS last_error_at
FROM activity.source_refresh_state
GROUP BY source, scope_type
ORDER BY source, scope_type;
```

Run history query (if `activity.refresh_run_log` exists):
```sql
SELECT source, status, finished_at, job_name, person_id, scope_key, exit_code
FROM activity.refresh_run_log
ORDER BY finished_at DESC
LIMIT 200;
```

## Current pipeline (people_pubs)

### ORCID profiles
`DB/people_pubs/sync/orcid_profiles.py`
- Refresh ORCID profile data (names, emails, employments) into the DB.
- **Employment matching is configured, and ships empty.** An employment is
  recorded only when the employer name matches one of your organisation
  patterns, from `--org-match` or the `PEOPLE_PUBS_ORG_PATTERNS` environment
  variable (semicolon- or comma-separated; matching is accent-folded,
  case-insensitive and token-based, so `Example University` also matches
  `Universität Example`). **With no patterns set, no employment matches** —
  names and emails still refresh, the `matched_employments` list is simply
  empty. This is deliberate: an unconfigured install records no employer
  rather than every employer.
- This setting is **not** institutional publication attribution (below).
  Employment matching decides which employments are stored on a person;
  attribution decides which publications reach `biblio.publications_canon`.
  Setting one does not set the other.
- A matched employment updates the stored one with the same organisation
  name and start date, or adds it. The refresh states no tracking policy:
  an employment it adds gets `when_mentioned`, and one the roster gave a
  policy keeps it ([`CANON_POLICY.md`](CANON_POLICY.md), *The tracking
  policy*).
- Example:
```
export PEOPLE_PUBS_ORG_PATTERNS="Institute for Example Studies;exinst"
python -m people_pubs.sync.orcid_profiles --max-age-days 180 --limit 20 --debug
```

### Institutional attribution (which publications are canonical)
`DB/people_pubs/sync/attribution_rules.py`

Ingestion stores every publication it fetches in `biblio.publications`.
Whether a publication is *yours* is a separate, installation-specific
decision, held as data in `app.institution_attribution_rules`. The table
**ships empty**, and while it is empty nothing is attributed automatically:
`biblio.publications_canon` then contains only rows a curator has explicitly
included. An unconfigured install cannot silently claim other people's papers.

Matching contract:
- Evidence is the publication's stored provider payloads — the text of
  `biblio.publications.raw_json`. **`source_of_truth` is not evidence**: a
  token such as `crossref-funding` records how a record was discovered, not
  whose it is.
- A rule matches when its pattern occurs as a case-insensitive **substring**
  of that payload text. `affiliation` and `funding` rules match identically;
  the kind exists so the two lists can be managed separately.
- Patterns are literal — `%` and regex metacharacters are not special.
- A publication is attributed when **at least one active rule matches**, so an
  empty rule set attributes nothing. Blank patterns cannot be stored (CHECK
  constraint), and patterns shorter than two characters are rejected, so an
  empty setting can never match everything.
- Short or common patterns over-match. Prefer a distinctive acronym, the full
  organisation name, or a grant number.
- Attribution is stored per publication row; canon membership is per duplicate
  **group**: evidence on any member attributes the whole group, so a finding on
  one version of a paper is not lost when another version wins de-duplication.

Changing the rules is one operation, because
`biblio.publications.institution_attributed` is a cache of
`biblio.institution_attribution_signal(raw_json)`: the command changes the
rules, recomputes the cached flags, and then refreshes the serving snapshots.

Transaction boundaries and coordination with ingestion:

- **Transaction 1 — rules and flags.** The rule change and the flag recompute
  commit together or not at all. Both run under an advisory lock the database
  takes itself: a statement trigger on `app.institution_attribution_rules` and
  `biblio.recompute_institution_attribution()` acquire it exclusively, and the
  trigger that computes the flag on every publication write (inserts, payload
  updates, merges, `COPY` during a restore) holds it shared until that writer
  commits. The command therefore waits for in-flight ingestion transactions,
  recomputes under a snapshot that includes everything they committed, and
  writers that arrive meanwhile wait for the commit and then evaluate the new
  rules. Two rule commands serialise the same way. The cached flags can thus
  never disagree with the committed rules, whichever side commits first. The
  guarantee relies on `READ COMMITTED`, which every shipped writer uses; the
  lock helper refuses `REPEATABLE READ`/`SERIALIZABLE` transactions instead of
  caching a value computed from a snapshot older than the rule change it
  waited for. On the rare deadlock with a writer that already held row locks,
  the command retries the transaction.
- **Transaction 2 — the snapshots.** The serving snapshots
  (`publication_dedup_map_web`, `publications_canon_web` and the read API's
  `api_v1_*`) are refreshed inside one transaction, under the same advisory
  lock as `./refresh_publications_canon_web.sh`, so readers switch from the
  old snapshots to the new ones atomically. It is a separate
  transaction so the attribution lock is not held for the seconds a snapshot
  rebuild takes on a large database. A failed refresh rolls every snapshot
  back to its previous state; the committed rules and flags stay consistent
  and only the served snapshots are stale — retry with
  `recompute --refresh-only` or `./refresh_publications_canon_web.sh`.
  Refreshing is idempotent. It runs through `biblio.refresh_serving_snapshots()`,
  which executes as the snapshots' owner and which `app_writer` alone may
  call, so the whole command works as the ingestion role; a database that
  predates the function needs `init/010_ingestion_runtime_schema.sql`
  re-applied (`README.md` §3.2).
- `--dry-run` runs transaction 1 and rolls it back: nothing is written and no
  snapshot is refreshed. `--no-refresh` commits transaction 1 and skips
  transaction 2 on purpose.

Options are validated before any connection is opened: `list` is read-only and
takes no other option; `set`/`add`/`remove` need at least one
`--affiliation`/`--funding` (`--note` is stored with `set`/`add` only);
`recompute` never touches the rules, takes no rule option, and is the only
command that accepts `--refresh-only`, which excludes `--dry-run` and
`--no-refresh`.

```
# What is configured now?
python -m people_pubs.sync.attribution_rules list

# Replace the whole rule set (recomputes flags, refreshes snapshots)
python -m people_pubs.sync.attribution_rules set \
  --affiliation "Institute for Example Studies" \
  --affiliation "Example Institute" \
  --funding "EX-12345678"

# Add or remove a single term
python -m people_pubs.sync.attribution_rules add --funding "EX-99999999"
python -m people_pubs.sync.attribution_rules remove --affiliation "Example Institute"

# Preview a change: nothing written, no snapshot refreshed
python -m people_pubs.sync.attribution_rules set --affiliation "Example Institute" --dry-run

# Re-sync flags and snapshots without changing rules (e.g. after a restore)
python -m people_pubs.sync.attribution_rules recompute

# Retry only the snapshot refresh
python -m people_pubs.sync.attribution_rules recompute --refresh-only
```

Nothing is lost by changing your mind: `raw_json` is never modified, so any
later rule can be re-derived from the untouched payloads.

### Set the canon date policy
`DB/queries/set_canon_date_policy.sql`

Run this tracked query through psql with `-v mode=legacy|online_first` and
`-v note=…`. It changes exactly one row of `app.canon_date_policy` or
nothing, and prints one line after the commit:
`CANON_DATE_POLICY result=success mode=<mode> updated_at=<timestamptz>`.
The table refuses a blank or placeholder note for `online_first`.

The type policy is set with a plain
`UPDATE app.canon_type_policy SET mode = …, types = ARRAY[…], note = …, updated_at = now();`.
After either policy change, run
`python -m people_pubs.sync.attribution_rules recompute --refresh-only` and
take a backup. [`CANON_POLICY.md`](CANON_POLICY.md) gives the rules, read
queries, both setters and their verification; the deployment guides give
the Compose and Kubernetes psql invocations.

### ORCID works -> publications/authorships
`DB/people_pubs/sync/orcid_works.py`
- Fetch ORCID works, enrich with Crossref, upsert publications/authorships.
- Example:
```
python -m people_pubs.sync.orcid_works --since 2019-01-01 --only-orcid 0000-0000-0000-0060 --debug
```

Publication upsert provenance:
- `upsert_publication()` merges `source_of_truth` and source-keyed `raw_json` by default when DOI already exists.
- Search commands that expose `--rewrite-sot` pass an explicit replacement flag; use that only for deliberate provenance repair.

### Crossref backfill (metadata enrichment)
`DB/people_pubs/sync/crossref_backfill.py`
- Backfill missing metadata for existing publications from Crossref and merge duplicates by DOI.
- Use `--refresh-authorships` (optionally with `--force`) to rebuild affiliations/authorships from Crossref.
- Use `--department` to include department fields in affiliation strings when available.
- `--only-pub-id` accepts a single pub_id or a CSV file with one pub_id column.
- `--source-token` sets the Crossref token in `source_of_truth`; when provided it replaces existing `crossref*` tokens (e.g., `crossref` -> `crossref-funding`).
- `--sleep` adds a fixed delay between Crossref requests.
- For this backfill the normalized DOI is the only automatic identity key.
  It looks a publication up by its DOI; a publication without a DOI is a
  candidate only with `--title-fallback`. The Semantic Scholar, DataCite and
  OpenAlex backfills search by title whenever their DOI lookup finds
  nothing, and the DBLP backfill for a publication without a DOI, with no
  option needed (*Field precedence of the enrichment backfills* says what
  they write).
- `--title-fallback` (off by default): when Crossref has no record for the
  DOI, or the publication has none, search Crossref by title and adopt the
  best match. A candidate is accepted on title similarity alone (at least
  0.70); the year only ranks candidates. Two different papers whose titles
  differ in one word can score far above that, so every adoption is logged
  as a warning and needs checking; *Repair of title-matched Crossref
  payloads* below lists those it can find and undoes wrong ones on request.
- Crossref answers a DOI that is an alias of another with a redirect to the
  primary record. The backfill follows it, logs the alias, and keeps the
  publication's own DOI; with `--merge-mode doi`, a publication that holds
  the primary DOI merges with it. The stored payload carries the primary
  DOI, so the repair below lists such a publication too.
- Attempts: every processed publication's outcome (`updated`, `merged`,
  `no_match` or `error`) is recorded in `activity.backfill_attempts` with
  `backfill = 'crossref'`, not under `--dry-run`. A run over the queue (no
  `--only-pub-id`) serves publications never tried first, then the longest
  untried, and skips those tried within `--attempt-cooldown-days` (default
  30; `0` turns the cooldown off); an `error` is always retried. It logs the
  backlog: candidates, how many rest in the cooldown, how many are
  eligible, and how many it examined. `--only-pub-id` keeps the given order,
  skips nothing and still records.
- Exit status 1 when any processed publication failed, so the scheduled
  runner records the run as failed and the job stays due; otherwise 0.
- Example (not run by the suite; the integration stage runs the backfill's
  queue and attempt rules against a disposable database with Crossref
  replaced):
```
python -m people_pubs.sync.crossref_backfill --max 200 --merge-mode doi --debug
```

### Repair of title-matched Crossref payloads (DB-only)
`DB/people_pubs/sync/repair_title_matched_backfill.py`
- Lists the publications whose Crossref payload carries a DOI other than
  their own: what the Crossref backfill's title search adopts, and what it
  stores for a DOI that Crossref resolves as an alias of another. The
  adopted title of an alias normally agrees with the publication's own. A
  publication that had no DOI takes the DOI of its title match; this
  command cannot tell it from a correct one and does not list it. Nor does
  it list a publication that a title match merged, with `--merge-mode doi`,
  with the publication holding the match's DOI. It reads only Crossref
  payloads: the title matches of the other backfills are not listed.
- Scores each adopted title against an independent title, from the
  publication's ORCID payload, else its OpenAlex payload: `likely_correct`
  (0.90 or more), `suspect` (0.70 to 0.90: a person should look),
  `likely_wrong` (below 0.70), `no_independent_title` (never repaired).
- **Reporting is the default**: counts per verdict and how many of the
  publications are in the canonical set; `--out <file>` writes every listed
  publication with its titles and score as CSV. It changes nothing.
  `--apply` without `--repair` reports too.
- `--repair` rehearses the repair of the publications scoring below
  `--threshold` (default 0.90): it runs the repair in a transaction, logs
  each publication and rolls the transaction back, so it fails where
  `--apply` would fail and writes nothing. Only `--repair --apply` writes.
  `--only-pub-id` (a list, or a CSV with a `pub_id` column such as the
  audit) narrows the publications considered; the threshold still applies.
- The repair removes the Crossref payload from `raw_json`, drops the token
  `crossref` from `source_of_truth`, and restores the title from the
  independent source. It keeps the publication, its DOI, year, venue and
  authorships, the backfill's timestamp `raw_json.crossref_backfill` and the
  payload's entries in `source_provenance`. A later Crossref backfill
  without `--title-fallback` adopts nothing for it.
- A publication whose `source_of_truth` is `crossref` alone cannot be
  repaired: `source_of_truth` may not be empty, so the rehearsal and
  `--apply` stop with an error and write nothing. Leave it out with
  `--only-pub-id`.
- After `--apply`, refresh the serving snapshots
  (`python -m people_pubs.sync.attribution_rules recompute --refresh-only`)
  and back up the database: the repair changed stored metadata. The
  repair does not refresh them itself.
- The ingestion role `app_writer` can run it; the schema upgrade never does.
- Examples (not run by the suite as written; the integration stage runs the
  report, the rehearsal and `--apply` through the module's `main()` on
  synthetic damaged publications in a disposable database):
```
# Report only; the full list as CSV
python -m people_pubs.sync.repair_title_matched_backfill --out title-matched.csv

# Rehearse the repair: run it, then roll it back
python -m people_pubs.sync.repair_title_matched_backfill --repair

# Write the repair, then refresh the serving snapshots
python -m people_pubs.sync.repair_title_matched_backfill --repair --apply
python -m people_pubs.sync.attribution_rules recompute --refresh-only
```

### OpenAlex backfill (metadata enrichment)
`DB/people_pubs/sync/openalex_backfill.py`
- Backfill missing metadata for existing publications from OpenAlex and merge duplicates by DOI.
- OpenAlex is the last known-source fallback: it stores raw provenance and can
  fill missing title/year/venue values, but it does not overwrite metadata or
  authorships already backed by more trusted sources such as Crossref or
  DataCite.
- Use `--refresh-authorships` (optionally with `--force`) to rebuild affiliations/authorships from OpenAlex.
- Use `--department` to include department fields in affiliation strings when available.
- `--only-pub-id` accepts a single pub_id or a CSV file with one pub_id column.
- `--source-token` sets the OpenAlex token in `source_of_truth`.
- `--sleep` adds a fixed delay between OpenAlex requests.
- Attempts are recorded in `activity.backfill_attempts` with
  `backfill = 'openalex'`, as for the Crossref backfill: outcomes `updated`,
  `merged`, `no_match`, `no_new_payload` (a record whose fields a more
  trusted source holds) or `error`; `--attempt-cooldown-days` (default 30)
  rests the publications a queue run tried; errors are counted and always
  retried.
- Example:
```
python -m people_pubs.sync.openalex_backfill --max 200 --merge-mode doi --debug
```
- Safe demo run (small scope, throttled, polite mailto) is documented step by
  step in the repo-root `QUICKSTART_CURATION.md` §1.

### Semantic Scholar backfill (metadata enrichment)
`DB/people_pubs/sync/semantic_scholar_backfill.py`
- Backfill missing metadata for existing publications from Semantic Scholar and merge duplicates by DOI.
- Use `--refresh-authorships` (optionally with `--force`) to rebuild affiliations/authorships from Semantic Scholar.
- Use `--department` to include department fields in affiliation strings when available.
- `--only-pub-id` accepts a single pub_id or a CSV file with one pub_id column.
- `--source-token` sets the Semantic Scholar token in `source_of_truth`.
- `--count` controls the title-search rows; `--debug-json` prints Semantic Scholar JSON payloads.
- `--sleep` adds a fixed delay between Semantic Scholar requests.
- Attempts are recorded in `activity.backfill_attempts` with
  `backfill = 'semantic'`, as for the Crossref backfill;
  `--attempt-cooldown-days` (default 30) rests the publications a queue run
  tried, and errors such as throttling are always retried. Each publication
  is committed on its own, so a later failure keeps earlier updates.
- Example:
```
export SEMANTIC_SCHOLAR_API_KEY="..."
python -m people_pubs.sync.semantic_scholar_backfill --max 200 --merge-mode doi --debug
```

### DataCite backfill (metadata enrichment)
`DB/people_pubs/sync/datacite_backfill.py`
- Backfill missing metadata for existing publications from DataCite and merge duplicates by DOI.
- Use `--refresh-authorships` (optionally with `--force`) to rebuild affiliations/authorships from DataCite.
- Use `--department` to include department fields in affiliation strings when available.
- `--only-pub-id` accepts a single pub_id or a CSV file with one pub_id column.
- `--source-token` sets the DataCite token in `source_of_truth`.
- `--count` controls the title-search rows; `--debug-json` prints DataCite JSON payloads.
- `--sleep` adds a fixed delay between DataCite requests.
- Attempts are recorded in `activity.backfill_attempts` with
  `backfill = 'datacite'`, as for the Crossref backfill;
  `--attempt-cooldown-days` (default 30) rests the publications a queue run
  tried, and errors are always retried.
- Example:
```
python -m people_pubs.sync.datacite_backfill --max 200 --merge-mode doi --debug
```

### DBLP backfill (metadata enrichment)
`DB/people_pubs/sync/dblp_backfill.py`
- Backfill missing metadata for existing publications from DBLP and merge duplicates by DOI.
- Use `--refresh-authorships` (optionally with `--force`) to rebuild authorships when DBLP has affiliations.
- Use `--department` to include department fields in affiliation strings when available.
- `--only-pub-id` accepts a single pub_id or a CSV file with one pub_id column.
- `--source-token` sets the DBLP token in `source_of_truth`.
- `--sleep` adds a fixed delay between DBLP requests.
- Example:
```
python -m people_pubs.sync.dblp_backfill --max 200 --merge-mode doi --debug
```

### Field precedence of the enrichment backfills
Which publications a backfill selects ("missing metadata" above: no payload
from that source yet, or a missing DOI, year or venue; every selected row
with `--force`) is separate from which stored values it replaces once it has
a match:
- Crossref, DataCite, DBLP and Semantic Scholar replace the title, year and
  venue with any value the provider supplies, whatever source supplied the
  stored one; a value the provider does not supply stays, and an existing DOI
  is never rewritten.
- OpenAlex alone consults the trust order (`TRUST_ORDER_PUBLICATIONS` in
  `people_pubs/config.py`): it fills missing values but replaces none that a
  more trusted source backed.
- So a DataCite, DBLP or Semantic Scholar run, especially with `--force` as
  in the weekly low-source canon backfill, can replace values stored from
  Crossref, and a DBLP run values stored from ORCID, although the trust order
  ranks both higher. Whether these three should defer to the trust order as
  OpenAlex does is an open decision; until it is taken, the
  characterization tests described in `TESTING_STRATEGY.md` pin the current
  behaviour, so that it changes only deliberately.

### All backfills (default: Crossref + DataCite + Semantic Scholar)
`DB/people_pubs/sync/backfill_all.py`
- Runs the standard backfills in sequence with shared flags.
- Use `--refresh-authorships` (optionally with `--force`) to rebuild affiliations/authorships for each source.
- Use `--department` to include department fields in affiliation strings when available.
- Source tokens can be customized per source (e.g., `--crossref-source-token crossref-funding`).
- `--only-pub-id` accepts a single pub_id or a CSV file with one pub_id column.
- `--only-low-source-canon --source-threshold 4` selects rows from `biblio.publications_canon`
  whose current canonical `source_of_truth` has fewer than four non-`unknown`
  source tokens. Use it with `--force` for the weekly enrichment policy so rows
  that already have complete title/year/venue/raw JSON still get checked against
  other sources.
- Low-source canon backfills select canonical rows after the durable
  dedup/canon-scope views have been applied. Updates still go through the
  existing per-source backfill paths, so provenance tokens are merged rather
  than replaced and DOI collisions use the shared publication dedupe policy.
- The scheduled `low_source_canon_backfill_query` skips Semantic Scholar for now
  because the live API path returned 403 responses in testing. Keep using
  Semantic Scholar manually, or remove `--skip-semantic` from the job once API
  access is known-good.
- `--only-unattributed-missing-payload` selects publications that carry a linked internal author
  but no institutional attribution signal (see *Institutional attribution*) **and** are still
  missing a `crossref` payload. With no attribution rules configured nothing is
  attributed, so this selector offers every eligible publication.
  This is the attribution catch-up selector, and it differs from `--only-low-source-canon` in three
  ways that matter:
  - It reads `biblio.publications`, not `biblio.publications_canon` — an unattributed row is by
    definition *not* in canon, so the canon-scoped selector can never see it.
  - It selects on **which payload is missing**, not on a token count. `-funding`/`-affiliation`
    tokens record how a paper was *discovered*, so a row found via ORCID can never earn one by being
    re-fetched; the only lever is pulling a payload we do not hold and letting the
    attribution trigger re-read `raw_json`.
  - Every attempt is written to `activity.backfill_attempts` with
    `backfill = 'attribution'`, and `--attempt-cooldown-days` (default 30)
    skips recently completed rows.
    Without this the selector never advances: a publication the provider simply
    does not hold stays "missing" forever and is re-served on every run.
- `last_outcome = 'no_new_payload'` means all relevant provider calls completed
  without adding a missing payload. A per-publication provider exception is
  recorded as `last_outcome = 'error'`; error rows bypass the cooldown and are
  eligible for the next scheduled run. `details` holds `missing_before`,
  `missing_after` and `became_attributed`, and `attempt_count` the number of
  attempts: the audit context.
- `activity.backfill_attempts` is the attempt memory of every backfill: one
  row per backfill and publication. The provider backfills that
  `backfill_all` runs over its own selection (`--only-pub-id`,
  `--only-low-source-canon`, `--only-unattributed-missing-payload`) record
  their attempts too, but rest nothing: the selection decides.
  `activity.attribution_backfill_attempts` stays in the schema for the
  PubDex releases before 0.3.0, which write it after an image rollback;
  schema change `0002` copied its rows into `activity.backfill_attempts`,
  and this release neither reads nor writes it.
- Expect a `merged_away` count in the summary: `--merge-mode doi` deletes a row when a DOI collision
  makes it the loser of a merge. Its content moves to the winner, which the selector picks up on its
  own merits, so no attempt row is written for the deleted pub_id.
- Skip standard sources with `--skip-crossref`, `--skip-datacite`, `--skip-semantic`.
- OpenAlex is not part of the default set because it currently introduces too many metadata mistakes to be treated as a standard source. Opt in with `--with-openalex`.
- DBLP is not part of the default set because its fallback/backfill path is comparatively slow. Opt in with `--with-dblp`.
- Example:
```
export SEMANTIC_SCHOLAR_API_KEY="..."
python -m people_pubs.sync.backfill_all --max 200 --merge-mode doi --debug

# Standard set plus OpenAlex + DBLP when explicitly desired
python -m people_pubs.sync.backfill_all --with-openalex --with-dblp --max 200 --merge-mode doi --debug

# Weekly low-provenance canon enrichment policy
python -m people_pubs.sync.backfill_all --only-low-source-canon --source-threshold 4 --max 150 --merge-mode doi --force --skip-semantic --debug

# Attribution catch-up (manual; no scheduled job ships for it)
python -m people_pubs.sync.backfill_all --only-unattributed-missing-payload \
    --attempt-cooldown-days 30 --max 50 --merge-mode doi --force \
    --skip-semantic --skip-datacite --debug

# What the attempts of each backfill say
psql -c "SELECT backfill, last_outcome, count(*), max(attempt_count) FROM activity.backfill_attempts GROUP BY 1, 2 ORDER BY 1, 2"
```
These commands are not run by the suite; its integration stage runs the
attribution backfill's attempt records and selector against a disposable
database.

### Authorship source inspector
`DB/people_pubs/sync/authorship_sources.py`
- Report whether Crossref/OpenAlex/DataCite/Semantic Scholar/DBLP raw JSON includes authors/affiliations for a given pub.
- Examples:
```
python -m people_pubs.sync.authorship_sources --pub-id 5184
python -m people_pubs.sync.authorship_sources --doi 10.1038/s41598-021-01441-w
```

### Rebuild authorships from raw_json (DB-only)
`DB/people_pubs/sync/rebuild_authorships.py`
- Reconstruct `biblio.authorships` using stored `publications.raw_json` (no API calls).
- `--exclude-source` lets you ignore a stored source such as OpenAlex when choosing author data.
- Examples:
```
python -m people_pubs.sync.rebuild_authorships --debug
python -m people_pubs.sync.rebuild_authorships --only-pub-id refresh.csv --debug
python -m people_pubs.sync.rebuild_authorships --replace-existing --debug
python -m people_pubs.sync.rebuild_authorships --only-pub-id 834 --replace-existing --exclude-source openalex --dry-run --debug
```

### Crossref search (grant/affiliation ingest)
`DB/people_pubs/sync/crossref_search.py`
- Search Crossref by award/funder/affiliation and/or ORCID and ingest publications/authorships.
- Useful throttling flags for broad queries:
  - `--skip-existing` to skip DOIs already present in `biblio.publications`
  - `--max-new-records N` to stop after N inserted/updated publications
- ORCID mode options:
  - `--author-orcid 0000-0000-0000-0000` (repeatable)
  - `--only-person-id <id|csv|id1,id2>` to resolve ORCID(s) from DB
- Example:
```
python -m people_pubs.sync.crossref_search \
  --award 12345678 \
  --affiliation "Example University" \
  --from-year 2019 --to-year 2025 \
  --count 100 --min-interval 0.2 \
  --source-token crossref-funding \
  --debug

# If Crossref rejects award filters, use query mode:
python -m people_pubs.sync.crossref_search --award 12345678 --award-mode query --debug

# Per-person ORCID search via person_id lookup:
python -m people_pubs.sync.crossref_search --only-person-id 213 --from-year 2019 --to-year 2026 --min-interval 1.0 --debug
```

### OpenAlex search (grant/affiliation ingest)
`DB/people_pubs/sync/openalex_search.py`
- Search OpenAlex by award/affiliation and ingest publications/authorships.
- Example:
```
python -m people_pubs.sync.openalex_search \
  --award 12345678 \
  --affiliation "Example University" \
  --from-year 2019 --to-year 2025 \
  --count 100 --min-interval 0.2 \
  --source-token openalex-funding \
  --debug

# If OpenAlex rejects award filters, use query mode:
python -m people_pubs.sync.openalex_search --award 12345678 --award-mode query --debug
```

### Semantic Scholar search (grant/affiliation ingest)
`DB/people_pubs/sync/semantic_scholar_search.py`
- Search Semantic Scholar by full-text query terms (awards/affiliations/addresses are treated as free-text terms).
- Example:
```
export SEMANTIC_SCHOLAR_API_KEY="..."
python -m people_pubs.sync.semantic_scholar_search \
  --award 12345678 \
  --affiliation "Example University" \
  --from-year 2019 --to-year 2025 \
  --count 100 --min-interval 1.0 \
  --source-token semantic-funding \
  --debug
```

### DataCite search (grant/affiliation ingest)
`DB/people_pubs/sync/datacite_search.py`
- Search DataCite with full-text query terms and ingest publications/authorships.
- Example:
```
python -m people_pubs.sync.datacite_search \
  --award 12345678 \
  --affiliation "Example University" \
  --from-year 2019 --to-year 2025 \
  --count 100 --min-interval 0.2 \
  --source-token datacite-funding \
  --debug
```

### DBLP search (series/venue/query ingest)
`DB/people_pubs/sync/dblp_search.py`
- Search DBLP by series/venue/author/title (award/affiliation/address are plain text terms).
- Example:
```
python -m people_pubs.sync.dblp_search \
  --series lni --series-mode stream \
  --from-year 2019 --to-year 2025 \
  --count 100 --min-interval 0.2 \
  --source-token dblp-lni \
  --debug
```

### DBLP search from DB people
`DB/people_pubs/sync/dblp_search_people.py`
- Search DBLP per person in `app.people` using author-name queries.
- `--no-db` is not supported for this command (it must read people from DB); use `--dry-run` for no-write tests.
- Example:
```
python -m people_pubs.sync.dblp_search_people \
  --limit-people 200 \
  --max-per-person 25 \
  --series lni --series-mode stream \
  --from-year 2019 --to-year 2025 \
  --debug
```

### Manual CSV DOI ingest
`DB/people_pubs/sync/manual_csv_dois.py`
- Ingest a curated CSV of DOIs; writes a report CSV; updates authorships/aliases.
- Example:
```
python -m people_pubs.sync.manual_csv_dois --csv my_pubs.csv --report manual_csv_report.csv --dry-run
```

### Merge duplicate publications by DOI
`DB/people_pubs/sync/merge_publication_duplicates.py`
- Merge multiple publication rows that share the same DOI.
- Uses the shared canonical publication policy in `people_pubs.dedupe_policy`.
- Authorship rows move, with their person, to their position on the kept
  publication unless it is taken. Each moved row's internal flag follows its
  person (see *Internal authors and the repair of their flags*).
- When the kept publication already lists a moved row's person at another
  position, the merge stops with `duplicate key value violates unique
  constraint "authorships_pub_person_uniq"` and exit status 1, and changes
  nothing. A run with `--dry-run` writes nothing and does not detect it.
- Example:
```
python -m people_pubs.sync.merge_publication_duplicates --doi 10.1234/abc123 --debug
```

### Enqueue provisional (DOI-less) publications for review
`DB/people_pubs/sync/enqueue_provisional.py`
- Inserts one *pending* `biblio.curation_review_queue` entry
  (`review_type='publication.provisional_no_doi'`) per publication with
  `doi IS NULL` that does not already have one.
- DOI-less records are provisional: no automatic identity key, no Crossref
  enrichment, and they stay out of `biblio.publications_canon` unless a
  curator recovers a DOI (see *Crossref search* / *Manual CSV DOI ingest*) or
  includes them via a canon scope decision. `publications_canon.is_provisional`
  flags any manually included DOI-less row.
- Idempotent: publications with an existing entry of this review_type are
  skipped regardless of that entry's status, so curator resolutions are never
  re-opened by reruns.
- Examples:
```
python -m people_pubs.sync.enqueue_provisional --dry-run
python -m people_pubs.sync.enqueue_provisional
```
- End of run logs `candidates / inserted / skipped_existing / errors`.

### Manual dedup overrides (publications_clean)
`DB/people_pubs/sync/publication_dedup_overrides.py`
- Manage manual dedup overrides for `biblio.publications_clean`:
  - `merge_to`: force loser `pub_id` to map to winner `pub_id`
  - `keep_separate`: keep a `pub_id` as its own canonical row (both entries can stay visible)
- Writes both the current `pub_id` override and a durable decision in `biblio.publication_dedup_decisions`.
- Durable decisions are keyed by DOI where possible, with title/year snapshots as a fallback, so curated preprint/final-version choices can be reapplied after publication reset or reingest.
- Current `pub_id` overrides still take precedence while those rows exist; durable decisions are the recovery layer when `pub_id`s change.
- If present, also writes audit entries to `biblio.manual_corrections_log`.
- `--applied-by` sets provenance user in the corrections log (defaults to `$USER`).
- Examples:
```
# Force conference/preprint loser -> canonical winner
python -m people_pubs.sync.publication_dedup_overrides \
  set-merge --loser-pub-id 12554 --winner-pub-id 5259 --note "Conference -> journal"

# Keep same-title rows separate (different venues)
python -m people_pubs.sync.publication_dedup_overrides \
  set-keep-separate --pub-id 6449 --pub-id 3763 --note "Same title, different conference"

# List / clear overrides
python -m people_pubs.sync.publication_dedup_overrides list
python -m people_pubs.sync.publication_dedup_overrides list --include-inactive
python -m people_pubs.sync.publication_dedup_overrides clear --pub-id 12554
python -m people_pubs.sync.publication_dedup_overrides clear --decision-id 17 --note "Wrong chosen version"

# Backfill durable decisions from existing current overrides
python -m people_pubs.sync.publication_dedup_overrides backfill-current --dry-run
python -m people_pubs.sync.publication_dedup_overrides backfill-current --applied-by curation_admin
```

### Manual curation backup
`DB/people_pubs/sync/curation_backup.py`
- Export/import the manual curation tables that should survive older-dump restores:
  - `biblio.publication_dedup_decisions`
  - `biblio.publication_dedup_overrides`
  - `biblio.authorship_manual_overrides`
  - `app.person_name_aliases_manual`
  - `biblio.manual_corrections_log` (always included since 2026-07-04;
    `--include-correction-log` is still accepted as a deprecated no-op)
- Import supports `--dry-run`; use it before writing to a restored DB.
- Examples:
```
python -m people_pubs.sync.curation_backup export --output backups/curation.json
python -m people_pubs.sync.curation_backup import --input backups/curation.json --dry-run
```

### Alias backfill (DB-only)
`DB/people_pubs/sync/alias_backfill.py`
- Backfill name aliases from existing authorship rows, read through
  `biblio.authorships_curated` so curator detach (`force_null`) decisions are
  honored.
- Example:
```
python -m people_pubs.sync.alias_backfill --dry-run --debug
```
- The operator review-and-correction workflow around aliases uses the
  attach/detach and dedup-override commands documented below.

### Relink authorships (DB-only)
`DB/people_pubs/sync/relink_authorships.py`
- Link authorship rows with missing `person_id` using ORCID/name aliases.
  Ambiguous or low-confidence names are skipped (`skipped_no_match`) and stay
  reviewable through the attach/detach commands below.
- Example:
```
python -m people_pubs.sync.relink_authorships --only-pub-id 275 --debug
```

### Attach authorship (DB-only)
`DB/people_pubs/sync/attach_authorship.py`
- Manually attach authorship rows and write name aliases.
- Single mode: attach one row to an explicit `person_id`.
- CSV mode: resolve `person_id` by existing ORCID (`paper_orcid`) and attach in batch.
  - Required CSV columns: `paper_orcid`, `pub_id`
  - Selector columns: `author_position` and/or `display_name_at_pub`
  - Only existing people are used; unknown ORCIDs are skipped.
- If present, writes/updates `biblio.authorship_manual_overrides` (`mode='force_person'`) for each successful attach.
- If present, writes audit entries to `biblio.manual_corrections_log`.
- `--applied-by` sets provenance user in both tables (defaults to `$USER`).
- Example:
```
python -m people_pubs.sync.attach_authorship --pub-id 9507 --author-position 2 --person-id 16 --debug

python -m people_pubs.sync.attach_authorship \
  --csv attach_authorship.csv \
  --dry-run --debug
```

### Internal authors and the repair of their flags (DB-only)
`DB/people_pubs/sync/repair_internal_flags.py`
- PubDex links external co-authors to person rows too, so a link alone does
  not make an author internal. An authorship's
  `biblio.authorships.is_internal_at_ingest` is TRUE exactly when the row is
  linked to a person whom the roster marks internal
  (`app.people.person_kind = 'internal'`), and FALSE for a row linked to any
  other person or to no person. `biblio.publications_clean.internal_authors`,
  which the read service serves, names the linked authors whose flag is TRUE.
- Every writer sets the flag from the person the row ends up linked to: the
  importers' authorship upsert, relink and attach, the Crossref DOI merge,
  `merge_publication_duplicates` and `merge_people`. A curated `force_person`
  override in `biblio.authorships_curated` follows the forced person's kind.
- A row keeps the flag it was last written with, so it disagrees with its
  person after that person's `person_kind` changes (for example through
  `add_people --update-existing`). A re-ingestion of the publication corrects
  its rows; `repair_internal_flags` corrects every row at once.
- Without `--apply`, the command reports how many rows disagree, by cause, and
  on how many publications; it prints no names and changes nothing. With
  `--apply`, it sets each such row's flag from its person and refreshes the
  serving snapshots through `biblio.refresh_serving_snapshots()`, in one
  transaction: flags and snapshots change together, or nothing changes. When
  no row disagrees, nothing is written and no snapshot is refreshed. The
  ingestion role `app_writer` can run it; the schema upgrade never does.
- Exit status: 0 when the report or the repair completed, 1 when the database
  refused or failed it, 2 for a usage error.
- Examples (not run by the suite as written; the integration stage runs the
  report and `--apply` through the module's `main()` against a disposable
  database):
```
# Report only
python -m people_pubs.sync.repair_internal_flags

# Fix the rows and refresh the serving snapshots
python -m people_pubs.sync.repair_internal_flags --apply
```

### Add people (single or CSV; ORCID required)
`DB/people_pubs/sync/add_people.py`
- Insert people into `app.people` + `app.identities_orcid` (and `pii.people_pii`).
- Optional: insert one employment row into `app.employments`.
- Examples:
```
python -m people_pubs.sync.add_people \
  --orcid 0000-0002-1825-0097 \
  --display-name "Jane Doe" \
  --person-kind internal \
  --primary-email jane@example.org

python -m people_pubs.sync.add_people \
  --orcid 0000-0002-1825-0097 \
  --display-name "Jane Doe" \
  --employment-org-name "Example University" \
  --employment-start-date 2024-10-01 \
  --employment-role-title "Postdoc"

python -m people_pubs.sync.add_people --csv people.csv --person-kind internal --debug

# The roster on standard input, from a file the importer's user need not be able to read
python -m people_pubs.sync.add_people --csv - < people.csv
```

`--csv -` reads the roster from standard input (a file named `-` is `./-`)
and refuses a terminal there. In the Compose deployment this is how a private
roster reaches the container: `docker compose run --rm -T ingest python -m
people_pubs.sync.add_people --csv - < roster.csv` ([`DEPLOYMENT.md`](../DEPLOYMENT.md),
*Importing a roster*).

#### Roster CSV columns
Only `orcid` is required. Recognized columns:

| Column | Required | Notes |
|---|---|---|
| `orcid` | yes | Bare iD (`0000-0002-1825-0097`) or `orcid.org/...` URL; format- **and** ISO 7064 checksum-validated (2026-07-10) |
| `display_name` | no* | *Derived from `first_name` + `last_name` when blank; a row with neither is rejected |
| `first_name`, `last_name` | no | |
| `person_kind` | no | `internal` or `external`; blank falls back to `--person-kind` (default `internal`); anything else rejects the row |
| `primary_email`, `emails`/`email` | no | Multiple emails split on `,`/`;`. Stored only in `pii.people_pii` — never exported or served to a reader |
| `employment_org_name`, `employment_department`, `employment_role_title`, `employment_start_date`, `employment_end_date`, `employment_is_current`, `employment_source` | no | Employment is written only when `employment_org_name` is non-empty; other employment values without it log a warning and are skipped |
| `employment_tracking_policy` | no | The employment's tracking policy: `always`, every publication of the person within the employment's dates counts, or `when_mentioned`, a publication counts when its metadata names the institution (also written `when mentioned` or `when-mentioned`, in any case). Blank states no policy: a new employment gets `when_mentioned` and a stored one keeps its own. Anything else, on any row, refuses the whole roster and nothing is written (below). The option `--employment-tracking-policy` sets it for a single person. The policy takes effect through the canon rules ([`CANON_POLICY.md`](CANON_POLICY.md), *The tracking policy*) |

A safe synthetic demo roster lives at `DB/tests/fixtures/golden/demo_roster_minimal.csv`.

#### Validation and error behavior
- **The roster as a whole** — UTF-8 text, a byte-order mark allowed, whose first line is the header. An empty roster, one without an `orcid` column (a roster without its header row among them) or one that is not UTF-8 stops the run before it connects to the database. The whole roster is then read and checked before the run connects: a line the CSV reader cannot read stops it with that line's number, so nothing is written. A file that cannot be opened is reported with the reason, and `permission denied` with the standard-input alternative.
- **Missing ORCID** — row rejected: `skipped_invalid` + `WARNING Skipping invalid row 3: Missing or invalid ORCID`, numbering the data rows from 1 and never quoting the row; the run continues.
- **Malformed ORCID** (wrong shape, e.g. `not-an-orcid` or too few digits) — same as missing. A *format-valid* iD with a wrong ISO 7064 check digit — i.e. a mistyped iD that would otherwise become a durable identity key — is likewise rejected (`ORCID checksum invalid`; added 2026-07-10, closing the caveat previously documented here).
- **Invalid tracking policy** — a value of `employment_tracking_policy` other than the ones above, on any row, refuses the whole roster before the run connects: each such row is logged at error level as `row 2: employment_tracking_policy: Invalid employment_tracking_policy; expected always|when_mentioned or blank`, numbering the data rows from 1 and without quoting the value; nothing is written, and the run exits with status 1 and `add_people: refusing to import — 1 validation error(s) in 3 row(s). Nothing was written; fix the rows listed above and rerun.` (the second number counts every row of the roster). This applies to `--dry-run` too. Every other invalid row is skipped as described here.
- **Employment identity** — an employment is the same one again when its person, `employment_org_name` and `employment_start_date` match, or, without a start date, its person and `employment_org_name`; a rerun with `--update-existing` updates it instead of adding a second one, and `app.employments` holds one dated employment per person, organisation and start date.
- **Duplicate ORCID** (vs. the DB or an earlier row in the same file) — skipped with `INFO Skipping existing ORCID ... (person_id=...)` and counted as `skipped_existing`; with `--update-existing` the existing person is updated instead. `ON CONFLICT DO NOTHING` guards on `app.identities_orcid` and `app.person_keys` back this at the DB level, so re-imports never duplicate people (idempotent).
- **Duplicate local member ID** — not applicable by design: the roster carries no institution-supplied ID column. ORCID is the required stable roster key (its duplicate handling is above), and `app.people.person_id` — assigned by the database at import — is the local member ID afterwards. `person_id` is **not** stable across a rebuild from CSV; anything external that needs a durable member reference should key on ORCID. If an institutional ID (LDAP uid, HR number) is ever adopted, it goes into `app.person_keys` as a new `key_type` — never as an email, and never as a new column on `app.people`.
- **Database errors on a row** — `errors` + `logging.exception`, then a rollback to a per-record savepoint (2026-07-10; previously a full `conn.rollback()` that also discarded rows inserted earlier in the same run while their counters survived into the summary). Only the failing record's writes are discarded; earlier and later rows commit normally at the end of the run, and the stats summary counts exactly what was persisted. Re-imports stay idempotent, so re-running after fixing the cause adds just the failed rows (covered by `tests/integration/test_add_people_partial_failure.py`).
- End of run logs a stats summary: `total / inserted / updated / skipped_existing / skipped_invalid / errors`.
- The importer's own messages name people by ORCID iD and `person_id` only; `--dry-run`, which shows what would be written, also prints names, email addresses and employment.

### Export canonical publications (CSV; read-only)
`DB/people_pubs/sync/export_publications.py`
- Deterministic, public-safe CSV of `biblio.publications_canon` for reporting.
- Columns: `pub_id, doi, title, year, venue, source_of_truth, internal_authors` (documented in the module docstring; no contact PII exists in the source view).
- Ordering: year descending (missing years last), then case-insensitive title, then `pub_id` — repeated exports of the same data are byte-identical.
- Golden-file locked by `tests/test_roster_and_export.py`.
- Examples:
```
python -m people_pubs.sync.export_publications --output publications.csv
python -m people_pubs.sync.export_publications > publications.csv   # stdout works too
```

### Read service (HTTP API; read-only)
`DB/people_pubs/api/`
- `python -m people_pubs.api` serves version 1 of the read API from the
  serving snapshots: the canonical publications, the internal people and
  source coverage under `/v1/`, with its OpenAPI document at
  `GET /v1/openapi.json`, plus `GET /livez` (process) and `GET /readyz`
  (database, schema and serving snapshots usable).
  [`../API.md`](../API.md) documents the API for its clients. It has no
  authentication: whoever reaches it can read the publications and the
  internal people's names and ORCID iDs.
- Read-only by construction: no write path, read-only sessions, normally as
  `app_readonly`. It is configured by `PEOPLE_PUBS_API_*` variables only, the
  password from a file; it never reads `DB/.env` or the `PG*` variables and
  makes no metadata-provider request.
- Settings and an example run: `README.md` §11; response format and errors: `../API.md`.
- `python -m people_pubs.api.probe` is its health check in a container: it
  asks the service on the same host for `/readyz` (`--live`: `/livez`) and
  exits with 0 on 200, with 1 and one line saying why otherwise.
- Example (from `DB/`, with the password in a file only you can read):
```
PEOPLE_PUBS_API_DSN="host=127.0.0.1 dbname=people_db user=app_readonly" \
PEOPLE_PUBS_API_DB_PASSWORD_FILE="$HOME/.people_pubs_api_password" \
  ../.venv/bin/python -m people_pubs.api
```

### Source coverage report (CSV; read-only)
`DB/people_pubs/sync/source_coverage_report.py`
- Reports which metadata providers contributed to each canonical publication
  (`biblio.publications_canon`), by splitting the cumulative `source_of_truth`
  tokens and folding specialized tokens into their source family
  (`crossref-funding` counts as `crossref`).
- Per-publication columns: `pub_id, doi, title, year, n_source_families, source_families, source_tokens`; sorted by `pub_id`, byte-identical across repeated runs.
- Summary output: total canonical publications, publications per source family, single-source count, and a provenance-breadth histogram.
- Golden-file locked by `tests/test_source_coverage_report.py`. No contact PII exists in the source view.
- Examples:
```
python -m people_pubs.sync.source_coverage_report --summary
python -m people_pubs.sync.source_coverage_report --output coverage.csv --summary-output coverage_summary.csv
```

### Member open-access PDF manifest (SQL view; read-only)

`biblio.member_open_access_pdfs`

- One row per OpenAlex-confirmed OA publication with a non-empty PDF URL and at
  least one current internal member linked through
  `biblio.authorships_curated`.
- Includes canon and non-canon publications.
- Prefers `best_oa_location.pdf_url`; if absent, selects the first deterministic
  PDF-bearing entry in `locations[]`. License and source fields describe the
  selected location.
- `member_person_ids` and `members` provide local IDs plus names/ORCIDs;
  remember that local `person_id` values are not stable across a rebuild, while
  ORCID is the durable member key.
- `rights_tier` classifies explicit CC/public-domain labels, other source terms,
  and missing licenses. It is not legal permission and must not be used alone
  to authorize redistribution.
- Examples:

```sql
SELECT pub_id, doi, pdf_url, pdf_license, rights_tier, members
FROM biblio.member_open_access_pdfs
ORDER BY pub_id;

SELECT rights_tier, count(*)
FROM biblio.member_open_access_pdfs
GROUP BY rights_tier
ORDER BY rights_tier;
```

### Merge duplicate people (DB-only)
`DB/people_pubs/sync/merge_people.py`
- Merge one duplicate `app.people.person_id` into a canonical `person_id`.
- Rewires live `person_id` references across `app`, `biblio`, `activity`, and `pii`.
  Moved authorship rows take the kept person's internal flag.
- Merges refresh state, selected ORCID identities, person keys, manual aliases, and `pii.people_pii`.
- Moves the dropped person's Memberships (`app.employments`) as they are. When both people have a Membership
  with the same organisation and start date, the merge stops with `duplicate key value violates unique
  constraint "ux_employments_person_org_start"` and exit status 1, and changes nothing. A preview (without
  `--execute`) writes nothing and does not detect it.
- ORCIDs are not silently merged: choose which ORCID(s) to keep with `--keep-orcid`, or run interactively and the script will ask.
- If `--keep-person-id` / `--drop-person-id` are omitted in an interactive terminal, the script will ask for them.
- Aborts if both people already appear on the same publication in `biblio.authorships`.
- Dry-run by default; pass `--execute` to commit.
- Intended to be run as `postgres` because it touches `pii.*`.
- Examples:
```
# Preview (omit --execute):
python -m people_pubs.sync.merge_people \
  --keep-person-id 62 \
  --drop-person-id 281 \
  --keep-orcid 0000-0002-1825-0097 \
  --debug

# Apply the merge (include --execute):
python -m people_pubs.sync.merge_people \
  --keep-person-id 62 \
  --drop-person-id 281 \
  --keep-orcid 0000-0002-1825-0097 \
  --execute --debug

# Preview, asking for the person ids interactively:
python -m people_pubs.sync.merge_people --debug
```

### Batch ORCID + publication refresh (one-off helper)
`DB/people_pubs/sync/batch_orcid_pub_refresh.py`
- Runs a manual refresh workflow from a CSV with columns:
  - `pub_id`, `paper_orcid`, `display_name_at_pub`
- Per unique ORCID, runs:
  1. `add_people`
  2. `orcid_profiles --only-orcid`
  3. `orcid_works --since ... --only-orcid`
  4. `crossref_search --author-orcid`
- Per unique `pub_id` (optional), runs:
  5. `crossref_backfill --only-pub-id ... --force --refresh-authorships`
- Supports `--dry-run`, `--debug`, `--stop-on-error`, `--print-only`, and step skipping flags.
- Examples:
```
# Safe preview (no DB writes)
python -m people_pubs.sync.batch_orcid_pub_refresh \
  --csv batch_refresh.csv \
  --dry-run --debug --stop-on-error

# Real run
python -m people_pubs.sync.batch_orcid_pub_refresh \
  --csv batch_refresh.csv \
  --debug --stop-on-error

# Only run Crossref backfill for pub_ids in CSV
python -m people_pubs.sync.batch_orcid_pub_refresh \
  --csv batch_refresh.csv \
  --skip-add-people --skip-orcid-profiles --skip-orcid-works --skip-crossref-search \
  --dry-run --debug
```

## CLI wrapper (optional)
`DB/people_pubs/cli/people_pubs_cli.py`
- Convenience wrapper for common tasks.
- Examples:
```
python -m people_pubs.cli.people_pubs_cli orcid:profiles --limit 5 --debug
python -m people_pubs.cli.people_pubs_cli orcid:works --since 2019-01-01 --debug
python -m people_pubs.cli.people_pubs_cli crossref:backfill --limit 100 --debug
```
