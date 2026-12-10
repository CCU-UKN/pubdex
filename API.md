# The PubDex read API

This page is for whoever writes a client of a running PubDex: a script, a
web page's back end, a reporting tool. It describes version 1 of the read
API, everything served under `/v1/`. Operators who run the service read
[`DEPLOYMENT.md`](DEPLOYMENT.md) (Docker Compose) or
[`KUBERNETES.md`](KUBERNETES.md) (the Helm chart); the service's own
settings are in [`DB/README.md`](DB/README.md), section 11.

The examples below use `http://127.0.0.1:8000`, the address the Compose
deployment publishes the service on; use the address your operator gives
you. They show the synthetic demonstration's data, which every deployment
can load ([`QUICKSTART.md`](QUICKSTART.md)): the publication with the DOI
`10.5555/pubdex-fixture-001` and the invented people Ada Example and Josiah
Carberry.

## Contents

- [What the API is](#what-the-api-is)
- [Versions](#versions)
- [Requests and answers](#requests-and-answers)
- [Endpoints](#endpoints)
- [Paging](#paging)
- [Filters](#filters)
- [Errors](#errors)
- [Field provenance](#field-provenance)
- [Source coverage](#source-coverage)
- [Freshness](#freshness)
- [Example clients](#example-clients)
- [The OpenAPI document](#the-openapi-document)
- [What ran these commands](#what-ran-these-commands)

## What the API is

The read API serves, over HTTP and as JSON, three things PubDex holds:

- the ***canonical publications***: the publications the institution
  reports, one record for each work after duplicates are merged
  ([`DB/CANON_POLICY.md`](DB/CANON_POLICY.md) says which publications
  belong there);
- the ***internal people***: the people the institution's roster marks as
  its own, with their names and ORCID iDs. People outside the institution,
  such as external co-authors, are never served as people;
- the ***source coverage***: how many canonical publications each source
  contributed to.

It only reads. Nothing in it changes data, and it has **no
authentication**: anyone who can reach the service can read every
publication it serves and the names and ORCID iDs of the internal people.
Who can reach it is the operator's decision. It sends no CORS headers, so
a web page from another origin cannot read its answers in a browser, and
it has no rate limits; it serves at most 100 connections at once.

## Versions

The ***API version*** is the number in the path: `/v1/`. Within version 1
the response schemas are stable: a later PubDex release may add fields to
an object, but neither removes nor renames one, so a client ignores fields
it does not know. Nothing is served under `/v0/`: a client of the
preliminary `/v0/publications` finds what changed for it in
[`CHANGELOG.md`](CHANGELOG.md), PubDex 0.4.0, *Upgrade and rollback*.

The API version is not the PubDex release version: PubDex 0.4.0 is the
first release that serves `/v1/`.

## Requests and answers

- Every route answers `GET` and `HEAD`. `HEAD` gives the same status and
  headers as `GET`, without a body. Any other method is refused with 405
  and an `Allow` header naming `GET` and `HEAD`.
- Paths are exact: `/v1/people/` with a trailing slash, like every other
  path the service does not serve, is 404 `not_found`.
- Every answer is `application/json` and carries
  `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.
- Every key of a publication, a person, the coverage and a page is always
  present; a value the service does not have is `null`, and a list it does
  not have is `[]`. An error's `parameter` and the `message` of `/readyz`
  are present only where [Errors](#errors) and the table of
  [Endpoints](#endpoints) say.
- Ids are whole numbers from 1 to 9223372036854775807 (PostgreSQL's
  `bigint`).
- Query parameters are checked before anything is read. A route refuses a
  parameter it does not take, and every parameter may be given once ([Errors](#errors)).

Two answers come from the HTTP server itself, as plain text, not JSON: 503
while it already holds its maximum of 100 connections, and 400 for a
request that is not valid HTTP.

## Endpoints

| Route | What it serves |
|---|---|
| `GET /v1/publications` | a page of canonical publications, with [filters](#filters) |
| `GET /v1/publications/{id}` | one canonical publication |
| `GET /v1/people` | a page of internal people, with the filter `orcid` |
| `GET /v1/people/{id}` | one internal person |
| `GET /v1/coverage` | the source coverage of the canonical publications |
| `GET /v1/openapi.json` | the [OpenAPI document](#the-openapi-document) of all of these |
| `GET /livez` | `{"status": "alive"}` while the process runs; for orchestrators |
| `GET /readyz` | `{"status": "ready"}` when the service can read what it serves, else 503 with `"status": "not_ready"` and the `reason`, one of the 503 codes of [Errors](#errors), and a `message` with `schema_upgrade_required` and `schema_not_supported`; for orchestrators |

`/livez` and `/readyz` sit outside `/v1/` and ignore any query string;
every `/v1/` route except the two lists takes no query parameter.

### A publication

`GET /v1/publications/{id}` answers with one publication:

```json
{
  "id": 1,
  "doi": "10.5555/pubdex-fixture-001",
  "title": "Synthetic Collective Behaviour Paper",
  "year": 2024,
  "venue": "Journal of Synthetic Metadata",
  "internal_authors": [{"person_id": 2, "display_name": "Ada Example"}],
  "sources": [
    {"source": "crossref", "fetched_at": "2026-12-04T01:00:39+00:00", "transform_version": "people_pubs/1.15.0"},
    {"source": "orcid", "fetched_at": "2026-12-04T01:00:38+00:00", "transform_version": "people_pubs/1.15.0"}
  ],
  "field_provenance": {"title": {"source": "crossref"}, "year": {"source": "crossref"}, "venue": {"source": "crossref"}}
}
```

| Field | Meaning |
|---|---|
| `id` | the canonical publication's id |
| `doi` | its DOI, without a resolver prefix, or `null` |
| `title` | its title; never `null` |
| `year` | its publication year, or `null` |
| `venue` | the journal, proceedings or other venue, or `null` |
| `internal_authors` | the internal people among its authors, each with `person_id` (the id `/v1/people/{id}` serves) and `display_name`, ordered by name; `[]` when none |
| `sources` | each ***source family*** that supplied a record of it (see [Source coverage](#source-coverage)), in alphabetical order, with `fetched_at`, when the newest record of that family was fetched (ISO 8601 with its offset), and `transform_version`, the transform version of the ingestion code that wrote it, as stored, such as `people_pubs/1.15.0`: the version of PubDex's ingestion code, not the PubDex release; either may be `null` |
| `field_provenance` | the source family of the title, the year and the venue: [Field provenance](#field-provenance) |

An author counts as internal when ingestion marked the authorship as the
institution's and the roster marks the person internal now. The id of a
duplicate that was merged into another publication is not found: the
publication goes on under the id of the record it was merged into.

### A person

`GET /v1/people/{id}` answers with one internal person:

```json
{"id": 2, "display_name": "Ada Example", "orcid": "0000-0000-0000-0001"}
```

`orcid` is the person's ORCID iD, or `null` when the roster has none; a
person with several iDs is served with the first one recorded. A person who
is not internal is not found.

### Source coverage

`GET /v1/coverage`:

```json
{
  "publications": 1,
  "single_source_publications": 0,
  "by_source": [{"source": "crossref", "publications": 1}, {"source": "orcid", "publications": 1}],
  "by_number_of_sources": [{"sources": 2, "publications": 1}]
}
```

[Source coverage](#source-coverage) defines each number.

## Paging

Both lists answer with a page:

```json
{"items": [...], "limit": 25, "next_after": 41}
```

Items come in ascending order of `id`. `limit`, a whole number from 1 to
100, default 25, is the most items a page holds. `after`, an id, default 0,
starts the page after that id. `next_after` is the value of `after` that
gives the next page, or `null` when this page is the last. To read a whole
list, start without `after`, then repeat the same request, with the same
filters and `limit`, adding `after=<next_after>`, until `next_after` is
`null`. An empty list is `{"items": [], "limit": 25, "next_after": null}`.

Each page is read from the data as last refreshed ([Freshness](#freshness)).
Since pages follow the id, a list read across a refresh never repeats an
item; it can miss one that the refresh added with an id lower than the
page it had reached, and it no longer shows one the refresh removed.

## Filters

`GET /v1/publications` takes these filters, combined with AND:

| Parameter | Value | Keeps the publications |
|---|---|---|
| `year_from` | a year, 1 to 9999 | whose year is at least this one; a publication without a year is left out |
| `year_to` | a year, 1 to 9999, not less than `year_from` | whose year is at most this one; a publication without a year is left out |
| `doi` | a DOI such as `10.5555/pubdex-fixture-001`, without a resolver prefix, at most 300 characters | with exactly this DOI, in either case |
| `person` | an internal person's id | with that person among `internal_authors` |
| `source` | a source family such as `crossref`: lowercase letters, digits and underscores, at most 32 | with that family among `sources` |

`GET /v1/people` takes `orcid`, an ORCID iD such as `0000-0002-1825-0097`
(its check digit is not verified), and keeps the person who holds that iD,
whether or not it is the one served.

A filter that matches nothing gives an empty page, never "not found": a
person who does not exist or is not internal, an unknown source family. Both
lists also take `limit` and `after` ([Paging](#paging)).

## Errors

An error is a JSON object:

```json
{"error": {"code": "invalid_parameter", "message": "limit must be a whole number from 1 to 100", "parameter": "limit"}}
```

`code` says what went wrong; `message` is a fixed sentence for people, the
same each time; `parameter`, present only with `invalid_parameter`, names
the query parameter refused. Nothing in an error repeats a value from the
request, and nothing comes from the database's error text.

| Status | Code | When |
|---|---|---|
| 400 | `unknown_parameter` | a query parameter the route does not take. The message lists the ones it takes, or says it takes none |
| 400 | `invalid_parameter` | a value outside its rule (the message gives the rule), a parameter given twice (`<name> may be given only once`), or `year_from` greater than `year_to` (`parameter` is `year_from`) |
| 404 | `not_found` | any path not served, an `{id}` that is not a whole number in range, a merged duplicate's id, a person who is not internal, or nothing with that id (`no such resource`) |
| 405 | `method_not_allowed` | a method other than `GET` and `HEAD` |
| 4xx | `http_error` | any other request the server refuses (`the request cannot be served`) |
| 500 | `internal_error` | a fault in the service (`internal error`) |
| 503 | `database_unavailable` | no database connection in time, or the query ran out of time: try again later |
| 503 | `read_surface_unavailable` | the database answers, but the data the service reads is not there or not readable: try again later |
| 503 | `schema_upgrade_required` | the database lacks a schema change this release needs; the message names the schema upgrade the operator runs |
| 503 | `schema_not_supported` | the database has a schema this release cannot work with; the message says why |

The parameters are checked in this order: an unknown name first, then a
repeated one, then each value in the order of the table in
[Filters](#filters), `limit` and `after` first. On `/v1/publications/{id}`
and `/v1/people/{id}`, the id is checked before the query string.

## Field provenance

***Field provenance*** says which source family supplied a publication's
title, year and venue. `field_provenance` always holds the three keys; each
is `{"source": "<family>"}` or `null`. It is an object rather than a bare
name, so that a later release can add to it.

PubDex records the source of a field when ingestion writes its value, and
serves it only while the field still holds the value it was recorded with.
A field's provenance is `null`, unknown, when:

- the record has not been rewritten by ingestion since the PubDex release
  that began to record provenance (0.4.0). Records gain it when ingestion
  next rewrites them. The scheduled jobs rewrite many records, but not
  necessarily every one: the Crossref backfill's queue selects only rows
  that lack a DOI, a year, a venue or a Crossref record, the forced
  backfill only canonical publications with few sources, and ORCID works
  are imported again from 2019 on. The 0.4.0 notes in
  [`CHANGELOG.md`](CHANGELOG.md), *Ingestion changes*, give the commands
  that rewrite records sooner;
- the value was changed since by something that does not record its
  source: an earlier PubDex release, after the operator went back to it, or
  an edit by hand;
- ingestion kept a stored value that no source it read supplied.

Provenance is never wrong in this way: a value that changed without a
recorded source has no source served, rather than the old one.

## Source coverage

A ***source family*** is the source a record came from, without the way it
was found: `crossref`, `orcid`, `openalex`, `datacite`, `dblp`, `semantic`
(Semantic Scholar) or `manual`, for example. A canonical publication's
source families are those of every record merged into it.

`GET /v1/coverage` counts the canonical publications:

| Field | What it counts |
|---|---|
| `publications` | all canonical publications |
| `single_source_publications` | those with exactly one source family |
| `by_source` | for each source family, in alphabetical order, the publications it contributed to; a publication with several families counts once for each |
| `by_number_of_sources` | for each number of distinct source families, in ascending order, the publications with that many; `0` for a publication with no source recorded |

These are the counts of `python -m people_pubs.sync.source_coverage_report
--summary` ([`DB/SCRIPTS.md`](DB/SCRIPTS.md)), computed at each refresh.

## Freshness

The API serves ***serving snapshots***: copies of the canonical list, the
internal people and the coverage that PubDex makes at each refresh, all
together, so that one answer never mixes two refreshes. What ingestion
writes is served after the next refresh. The example schedules refresh
every six hours ([`DB/cron.example`](DB/cron.example)); an operator may
refresh at other times, and a change of the attribution rules refreshes at
once. The time of the last refresh is not served.

## Example clients

[`examples/`](examples/) holds two clients, each with its use in its first
lines:

- [`examples/curl.sh`](examples/curl.sh), for a POSIX shell and curl,
  reads the first page of publications, follows `next_after` once, reads
  the first internal person by id and the source coverage, and prints each
  answer;
- [`examples/person_publications.py`](examples/person_publications.py),
  for Python 3.9 or later and its standard library alone, pages through one
  internal person's publications and writes them as CSV, with the source of
  each field.

```sh
examples/curl.sh http://127.0.0.1:8000
python3 examples/person_publications.py --base-url http://127.0.0.1:8000 --person 2 --output person-2.csv
```

The same requests by hand, with curl:

```sh
curl -s 'http://127.0.0.1:8000/v1/publications?limit=2'
curl -s 'http://127.0.0.1:8000/v1/publications?limit=2&after=<next_after>'
curl -s 'http://127.0.0.1:8000/v1/people?limit=1'
curl -s 'http://127.0.0.1:8000/v1/people/<id>'
curl -s 'http://127.0.0.1:8000/v1/coverage'
```

## The OpenAPI document

`GET /v1/openapi.json` serves an OpenAPI 3.1 document of every route,
parameter, answer and error code above, written by hand and shipped with
the service: the file
[`DB/people_pubs/api/openapi.json`](DB/people_pubs/api/openapi.json). Its
`info.version`, `1.0.0`, is the version of the document, which changes when
the API does; it is neither the API version nor the PubDex release.

```sh
curl -s http://127.0.0.1:8000/v1/openapi.json
```

## What ran these commands

| Block | Ran by | Notes |
|---|---|---|
| `examples/curl.sh` | stage 5 | [`DB/tests/integration/test_examples_integration.py`](DB/tests/integration/test_examples_integration.py) runs both examples, as shown, against the read service process on a disposable database, at an address of its own on 127.0.0.1, with `--page-size` as well for `person_publications.py`, and checks every answer and CSV row |
| `curl -s 'http://127.0.0.1:8000/v1/publications?limit=2'` | not run by the suite | the same requests, in this order, are those `examples/curl.sh` sends in stage 5 |
| `curl -s http://127.0.0.1:8000/v1/openapi.json` | not run by the suite | [`DB/tests/integration/test_api_integration.py`](DB/tests/integration/test_api_integration.py), in stage 5, asks the application, on a disposable database, for the document; [`DB/tests/test_api_openapi.py`](DB/tests/test_api_openapi.py), in stage 1, checks it against the service |

[`DB/TESTING_STRATEGY.md`](DB/TESTING_STRATEGY.md) describes the stages;
stage 1 is `./run_checks.sh` and stage 5 `DB/run_disposable_integration.sh`.
