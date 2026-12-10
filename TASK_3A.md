# Task 3a — versioned read API, field provenance and source coverage

**PubDex 0.4.0, not yet published. Implemented and verified locally, stage
by stage, on the working tree of the work branch. The complete suite runs
as the pull request's CI run; that run and the published release are
recorded with the next pull request.**

This result adds version 1 of PubDex's read API: publications and internal
people over HTTP, with paging, filters, stable response schemas and a
defined error format; the source of each publication's title, year and
venue, and the sources behind each publication and the whole list; a
machine-readable description of the API; two example clients; and tests
that run all of it against a disposable database without any network
access. External acceptance is not asserted.

Project page: [PubDex at NLnet](https://nlnet.nl/project/PubDex/). Earlier
results are recorded in [`TASK_2A.md`](TASK_2A.md), [`TASK_2B.md`](TASK_2B.md)
and [`TASK_2C.md`](TASK_2C.md), the last for release automation and the
upgrade tests this result's release goes through.

## The agreed task

> 3a. We'll publish a versioned read API for people and publications, with
> pagination, filtering, stable response schemas, a defined error format,
> field provenance and source coverage. The repository will include
> machine-readable API documentation, example clients and offline
> integration tests.

The implementation, the local verification, public CI and the published
PubDex release are separate results. The first two are established here,
each attached to what it tested; the other two follow with the next pull
request ([Public CI and the published PubDex release](#public-ci-and-the-published-pubdex-release)).

## What task 3a adds

- **Version 1 of the read API**, served by the read service,
  [`DB/people_pubs/api/`](DB/people_pubs/api/), under `/v1/`:
  `GET /v1/publications` and `/v1/publications/{id}`, the canonical
  publications; `GET /v1/people` and `/v1/people/{id}`, the people the
  roster marks internal, with their names and ORCID iDs;
  `GET /v1/coverage`, the source coverage; and `GET /v1/openapi.json`.
  Keyset paging, filters by year, DOI, internal person and source family
  (and by ORCID iD for people), and one error object with a fixed message
  per code. The preliminary `/v0/publications` is removed. The service
  stays read-only and without authentication; the guides say what it
  exposes.
- **Field provenance**, recorded at write time: schema change `0007` adds
  `biblio.publications.field_provenance`, and every writer of a
  publication's title, year and venue records the source family of the
  value it writes, with the value. A field's source is served only while
  the field still holds that value, so a change by an older release or by
  hand leaves it unknown, never wrong. Ingestion's transform version is
  1.15.0.
- **Source coverage**: each publication's source families with the time
  and transform version of their records, and the counts of
  `python -m people_pubs.sync.source_coverage_report --summary` for the
  whole canonical list.
- **Serving snapshots for the API**: schema change `0008` adds four
  materialized views that the API reads, refreshed together with the
  existing ones in one transaction, so that no answer mixes two refreshes.
- **Machine-readable documentation**: a hand-written OpenAPI 3.1 document,
  [`DB/people_pubs/api/openapi.json`](DB/people_pubs/api/openapi.json),
  shipped in the image and served by the service; [`API.md`](API.md), the
  guide for the API's clients.
- **Example clients**, [`examples/`](examples/): a POSIX shell script with
  curl, and a Python script, standard library only, that writes one
  person's publications as CSV with the source of each field.
- **Tests**: offline tests of the service, the document and the examples
  (stage 1), and integration tests on a disposable PostgreSQL (stage 5)
  that run the service, the examples and the writers. The Compose, operator,
  cluster and upgrade stages (6, 7, 9 and 11) read `/v1/`, and `/v0/`
  from the published releases that stages 9 and 11 start from.
- **PubDex 0.4.0**, a minor release: two backward-compatible schema
  changes and a new transform version, with its notes in
  [`CHANGELOG.md`](CHANGELOG.md). The upgrade is supported from 0.3.0, the
  preceding release, and from 0.1.0, the floor; the way back is an image
  rollback. [`RELEASING.md`](RELEASING.md) steps 4 and 9 follow the
  repository's rule of one pull request per change, tested once: the pull
  request's run is the complete test, and a release's record goes into the
  next pull request.

## Acceptance matrix

| Required | What was built and where documented | What tests it | Established result |
|---|---|---|---|
| a versioned read API | `/v1/` routes in [`app.py`](DB/people_pubs/api/app.py); [`API.md`](API.md), *Versions* | stage 1, [`test_api_app.py`](DB/tests/test_api_app.py); stage 5, [`test_api_integration.py`](DB/tests/integration/test_api_integration.py); stages 6, 7, 9 and 11 over HTTP | every route answers on a disposable database, in the Compose deployment, through a port forward on Kubernetes 1.37.0 and 1.35.8, and after the upgrades from 0.3.0 and 0.1.0; `/v0/` answers 404 |
| for people and publications | `api_v1_publications`, `api_v1_publication_people` and `api_v1_people` of schema change [`0008`](DB/schema/0008_api_v1_snapshots.sql); [`API.md`](API.md), *Endpoints* | stage 5, [`test_api_v1_snapshots_integration.py`](DB/tests/integration/test_api_v1_snapshots_integration.py) and the route tests; stage 6 reads the demonstration's publication and people | internal people only, external co-authors never served; internal authors through merged duplicates; every column checked on an invented dataset |
| with pagination | keyset paging by id, `limit`, `after`, `next_after`; [`API.md`](API.md), *Paging* | stage 1 refusals and envelopes; stage 5 pages through every list with several limits and past the last id | pages complete, in order and without repeats on both lists |
| filtering | `year_from`, `year_to`, `doi`, `person`, `source`; `orcid` for people; indexes in `0008`; [`API.md`](API.md), *Filters* | stage 1 checks every rule and refusal; stage 5 runs each filter, alone and combined, against the database | filters agree with the data; a filter that matches nothing gives an empty page |
| stable response schemas | fixed shapes, every key present; [`API.md`](API.md), *Versions*: fields may be added, none removed or renamed within `/v1/` | stage 1 and stage 5 validate every response against the OpenAPI document's schemas, closed to unknown fields in the tests | every response observed matches its schema; the stability promise is documented, and its formal compatibility policy and golden contract tests are not part of this result |
| a defined error format | `{"error": {"code", "message", "parameter"}}`, ten codes with fixed messages; [`API.md`](API.md), *Errors* | stage 1, [`test_api_app.py`](DB/tests/test_api_app.py) and [`test_api_openapi.py`](DB/tests/test_api_openapi.py): every code the code can give is documented, and every refusal answers with its code; stage 5 the 503 reasons on a missing or unreadable snapshot | no answer carries an exception text or a value from the request |
| field provenance | schema change [`0007`](DB/schema/0007_field_provenance.sql), the writers, `field_provenance` in each publication; [`API.md`](API.md), *Field provenance*; [`CHANGELOG.md`](CHANGELOG.md), 0.4.0, *Ingestion changes* | stage 1, [`test_field_provenance.py`](DB/tests/test_field_provenance.py); stage 5, [`test_field_provenance_integration.py`](DB/tests/integration/test_field_provenance_integration.py), with its rollback case: a write that records nothing, as the preceding release's code makes; outside the suite, once, on 2026-12-10, the published 0.3.0's ingestion after an image rollback from images built from this tree | every writer records the source of the values it supplies; a value changed without a record leaves its source unknown; in the rollback case, a write that records nothing leaves the fields it changes unknown and the others known; in the run outside the suite, 0.3.0's ingestion changed the title, and after the return to this tree's images the title's source was unknown while the year's and the venue's were kept |
| source coverage | `sources` in each publication, `api_v1_coverage`, `GET /v1/coverage`; [`API.md`](API.md), *Source coverage* | stage 5 compares the snapshot with `source_coverage_report --summary` on the same data; stage 6 reads the demonstration's coverage | the counts agree with the report |
| machine-readable API documentation | [`openapi.json`](DB/people_pubs/api/openapi.json), OpenAPI 3.1, served at `/v1/openapi.json` | stage 1, [`test_api_openapi.py`](DB/tests/test_api_openapi.py): structure and references, every route, parameter, limit and error code of the code, the served document equal to the file; stage 5 validates real responses | the document and the service agree; the document is checked structurally, not against the OpenAPI meta-schema |
| example clients | [`examples/curl.sh`](examples/curl.sh), [`examples/person_publications.py`](examples/person_publications.py); [`API.md`](API.md), *Example clients* | stage 1, [`test_examples.py`](DB/tests/test_examples.py); stage 5, [`test_examples_integration.py`](DB/tests/integration/test_examples_integration.py), runs both against the service process | both produce the expected answers and CSV rows, and fail as documented |
| offline integration tests | the stage 5 additions above, on a disposable PostgreSQL, behind the suite's network guard, which refuses every connection but the database and the service's own loopback port | stage 5 | no metadata provider or other host is reached |

## Local verification record

The stages below ran on the working tree of the work branch between
2026-12-04 and 2026-12-10, each through its own script while the code it
tests was written; the table gives the last run of each stage, and the
trees differ:

- Stage 1 and the secrets check ran on 2026-12-10 on the final tree, with
  this record and the guides written.
- Stage 5 ran on 2026-12-10 on the final code, tests and example clients,
  before the last changes to the guides and to this record.
- Stages 6, 7, 9, 10 and 11, which build the images, ran on 2026-12-10 on
  the final base images, before the last changes to the fixed message of
  `read_surface_unavailable`, to the example clients, to the guides and to
  this record.
- Stage 8 ran on 2026-12-08 on the chart as it stands; it does not use the
  images.
- Outside the suite, once, on 2026-12-10, the upgrade and the image
  rollback of [`DEPLOYMENT.md`](DEPLOYMENT.md), *Upgrading to a new
  release*, ran by hand on Compose, between the published 0.3.0 by digest
  and images built from the final tree, with 0.3.0's ingestion after the
  rollback (the last row of the table).

The complete suite, `./run_ci_suite.sh`, was not run locally: the
pull request's CI run is the complete test of the tree.

| Stage | Seconds | Result |
|---|---|---|
| 1, offline checks | 490 | 3,256 passed, 477 expected skips; links, release notes and version guard passed |
| 2, secrets and local configuration | — | publishable tree passed (370 files), run as its own command |
| 3, baseline and schema upgrade | — | not run locally |
| 4, fixture demonstration | — | not run locally |
| 5, disposable integration | 167 | 474 passed, 0 skipped; then the restore check, 303 passed |
| 6, Compose acceptance | 57 | passed; cleanup confirmed |
| 7, operator workflow | 66 | passed; cleanup confirmed |
| 8, chart checks | 27 | 471 passed |
| 9, Kubernetes acceptance | 619 | all steps passed on 1.37.0 and 1.35.8; the published 0.3.0 read on `/v0/`, the checkout's chart on `/v1/`; cleanup confirmed |
| 10, release rehearsal | 31 | test release built twice and verified; nothing published; cleanup confirmed |
| 11, Compose upgrades | 168 | test release A to B1 and to B2, the published 0.3.0 and 0.1.0 to A, each rolled back; cleanup confirmed |
| outside the suite: upgrade, image rollback and 0.3.0's ingestion | 40 | the published 0.3.0 by digest and its demonstration; steps 1 to 4 to images built from the final tree, which applied `0007` and `0008`; the demonstration recorded `crossref` for title, year and venue; step 5 back to 0.3.0, whose schema upgrade logged the two later, backward-compatible schema changes and `nothing to do`; 0.3.0's ingestion changed the title; step 3 back: `"title": null`, year and venue still `crossref`; cleanup confirmed |

The host was Linux 6.8 on x86_64, CPython 3.11.17, Docker Engine 29.10.1
with Compose 5.8.1, and the pinned helm 4.3.1, kubectl 1.36.6 and kind
0.33.0 with the node images of Kubernetes 1.37.0 and 1.35.8. Every Docker
stage removed what it created.

## Verification limits

- **No complete suite yet.** The stages ran separately on a tree that
  changed between them: only stage 1 and the secrets check ran on the
  final tree; stage 5 ran on its code, stage 8 on its chart, and the
  stages that build the images on its base images, before the last
  changes to the service's fixed message, the example clients and the
  documents. Stages 3 and 4 did not run locally. The
  pull request's CI run is the first run of all eleven stages on one tree.
- **One host.** The local runs used one Linux x86_64 machine with
  psycopg's Python implementation; public CI uses its own runner.
- **What the clients were run against.** The examples ran against the
  read service on loopback, on a disposable database with invented data;
  no proxy, TLS or remote host was in between.
- **Field provenance of existing data.** Records gain field provenance at
  their next ingestion. The tests show the writers and the read rule on
  synthetic records; how long an existing database takes to gain it depends
  on its schedules and was not measured.
- **Ingestion after an image rollback.** No suite stage runs the preceding
  release's ingestion after an image rollback. Stages 9 and 11 run its
  read service; stage 5 simulates its writes, with an SQL write that
  records nothing. The real sequence ran once, by hand, outside the suite,
  on Compose with one synthetic publication (*Local verification
  record*); the pull request's run does not repeat it.
- **The OpenAPI document** is checked against the service and structurally,
  not against the OpenAPI meta-schema, and no client was generated from it.

## Public CI and the published PubDex release

This section follows with the next pull request, together with PubDex
0.4.0's record ([`RELEASING.md`](RELEASING.md), *The record*): the commit
the pull request's run checked and its result, the published images by
digest and the checks made on them without credentials.

## Not part of this result

- **Task 3b:** the API's formal compatibility policy and its golden
  contract tests; write paths; authentication.
- **Task 3c:** export profiles. The CSV export is unchanged.
- **Task 5a:** match scores and their evidence.
- In the API: read authentication, CORS, rate limits, an interactive
  documentation page or generated clients; a publication's type, dates,
  full author list or the time of the last refresh; a redirect from a
  merged duplicate's id; text search and sort options; a command that
  fills in field provenance for existing records.
- Journal identity.
- Any change of the Python minor version or of PostgreSQL.
