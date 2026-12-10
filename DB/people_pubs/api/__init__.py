"""
people_pubs.api

The read service: a small HTTP service over the canonical publication list
and the roster's internal people, run with `python -m people_pubs.api`.

It serves version 1 of the read API under /v1/, read from the serving
snapshots biblio.api_v1_*, and its own health, all read-only:

  GET /v1/publications       a page of canonical publications, with filters
  GET /v1/publications/{id}  one canonical publication
  GET /v1/people             a page of the people the roster marks internal
  GET /v1/people/{id}        one of them
  GET /v1/coverage           source coverage of the canonical publications
  GET /v1/openapi.json       the OpenAPI 3.1 document of all of these
  GET /livez                 the process is up (no database access)
  GET /readyz                the database and every serving snapshot the
                             service reads are usable

people_pubs.api.app describes the routes, parameters, response shapes and
error codes, and openapi.json, shipped next to it, is their machine-readable
contract. The response schemas of /v1/ are stable: a later release may
add fields, but neither removes nor renames one. Nothing is served under
/v0/. `python -m people_pubs.api.probe` asks a running service for /readyz or
/livez: the health check of its container.

The service has no authentication: whoever can reach it can read every
publication it serves and the names and ORCID iDs of the internal people.

The service connects as a read-only database role, normally app_readonly,
with its own settings (people_pubs.api.settings). It never reads the
ingestion configuration -- DB/.env, PEOPLE_DB_DSN or libpq's PG* variables --
and never imports the ingestion or provider-client modules, so running it
cannot trigger a database write or a metadata-provider request.
"""
