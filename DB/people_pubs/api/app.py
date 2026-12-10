"""
people_pubs.api.app

The HTTP side of the read service: routes, request validation and the
response format of version 1 of the read API. create_app() takes the data
source as an argument, so the offline tests serve the same application from
a stand-in.

  GET /v1/publications        a page of canonical publications
  GET /v1/publications/{id}   one canonical publication
  GET /v1/people              a page of the people the roster marks internal
  GET /v1/people/{id}         one of them
  GET /v1/coverage            source coverage of the canonical publications
  GET /v1/openapi.json        the OpenAPI document describing all of this
  GET /livez, GET /readyz     liveness and readiness

Each also answers HEAD. Paths are exact: anything else, a trailing slash
included, is not found.

A page:

  {"items": [...], "limit": 25, "next_after": 41}

Items come in ascending id order. limit (1 to 100, default 25) bounds the
page, and after (an id, default 0) starts it after that id; next_after is the
value of after for the next page, which takes the same filters, or null when
this page is the last. The publications take the filters year_from and
year_to (1 to 9999), doi (exact, either case), person (an internal person's
id) and source (a source family), combined with AND; the people take orcid
(any ORCID iD the person holds). A filter nothing matches gives an empty
page, never "not found". Any other query parameter, or one given twice, is
refused, and so is every query parameter of the other routes.

A publication:

  {"id": 1, "doi": "10.5555/...", "title": "...", "year": 2024, "venue": "...",
   "internal_authors": [{"person_id": 7, "display_name": "Ada Example"}],
   "sources": [{"source": "crossref", "fetched_at": "2026-01-02T03:04:05+00:00",
                "transform_version": "people_pubs/1.15.0"}],
   "field_provenance": {"title": {"source": "crossref"}, "year": null, "venue": null}}

A field's provenance is null while its source is unknown. A person:

  {"id": 7, "display_name": "Ada Example", "orcid": "0000-0000-0000-0001"}

Source coverage:

  {"publications": 3, "single_source_publications": 2,
   "by_source": [{"source": "crossref", "publications": 2}, ...],
   "by_number_of_sources": [{"sources": 1, "publications": 2}, ...]}

An id that is not a whole number from 1 to 9223372036854775807, a merged
duplicate's id, a person who is not internal and a missing row are not
found. An error:

  {"error": {"code": "invalid_parameter", "message": "...", "parameter": "limit"}}

Each code has a fixed message: nothing in a response is taken from an
exception or from the database's error text.

openapi.json, next to this module, is the contract: every route, parameter,
response and error code above, as an OpenAPI 3.1 document, served as it is
shipped. A change to any of them changes that document too;
tests/test_api_openapi.py checks that the two agree.
"""
from __future__ import annotations

import functools
import importlib.resources
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Union

import anyio.to_thread
from starlette.applications import Starlette
from starlette.datastructures import QueryParams
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from people_pubs.api.database import PublicationFilters, ReadUnavailable, SchemaUnavailable

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
#: The largest id PostgreSQL's bigint can hold.
MAX_ID = 2**63 - 1
MAX_YEAR = 9999
#: The fields of a publication whose source is served.
PROVENANCE_FIELDS = ("title", "year", "venue")

NOT_FOUND_MESSAGE = "no such resource"
NO_PARAMETERS_MESSAGE = "this resource takes no query parameters"
YEAR_ORDER_MESSAGE = "year_from must not be greater than year_to"
UNAVAILABLE_MESSAGES = {
    "database_unavailable": "the database is not available; try again later",
    "read_surface_unavailable": "the data is not available; try again later",
}

_DIGITS = re.compile(r"[0-9]{1,19}")
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_FAMILY_METRIC = "publications_with_family="
_BREADTH_METRIC = "publications_with_n_families="


class InvalidQuery(ValueError):
    """A query string a route does not accept."""

    def __init__(self, code: str, message: str, parameter: Optional[str] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.parameter = parameter


@dataclass(frozen=True)
class WholeNumber:
    """A query parameter holding a whole number from low to high, in decimal
    digits; default when it is not given."""

    name: str
    low: int
    high: int
    default: Optional[int] = None

    @property
    def message(self) -> str:
        return f"{self.name} must be a whole number from {self.low} to {self.high}"

    def parse(self, raw: str) -> int:
        number = whole_number(raw, self.low, self.high)
        if number is None:
            raise InvalidQuery("invalid_parameter", self.message, self.name)
        return number


@dataclass(frozen=True)
class Text:
    """A query parameter holding text of at most max_length characters that
    pattern matches in full; None when it is not given."""

    name: str
    pattern: str
    max_length: int
    message: str
    default: Optional[str] = None

    def parse(self, raw: str) -> str:
        if len(raw) > self.max_length or not re.fullmatch(self.pattern, raw):
            raise InvalidQuery("invalid_parameter", self.message, self.name)
        return raw


Parameter = Union[WholeNumber, Text]

LIMIT = WholeNumber("limit", 1, MAX_LIMIT, DEFAULT_LIMIT)
AFTER = WholeNumber("after", 0, MAX_ID, 0)
YEAR_FROM = WholeNumber("year_from", 1, MAX_YEAR)
YEAR_TO = WholeNumber("year_to", 1, MAX_YEAR)
#: 10., the registrant, a slash and the suffix: no resolver prefix, no
#: whitespace and no control character.
DOI = Text("doi", r"^10\.[^/\s\x00-\x1f\x7f]+/[^\s\x00-\x1f\x7f]+$", 300,
           "doi must be a DOI such as 10.5555/example, without a resolver prefix")
PERSON = WholeNumber("person", 1, MAX_ID)
SOURCE = Text("source", r"^[a-z][a-z0-9_]{0,31}$", 32,
              "source must be a source family: lowercase letters, digits and underscores")
#: The form of an ORCID iD; its check digit is not verified.
ORCID = Text("orcid", r"^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]$", 19,
             "orcid must be an ORCID iD such as 0000-0002-1825-0097")
#: The {id} segment of a resource's path: an id outside this range is not found.
ID = WholeNumber("id", 1, MAX_ID)

#: The query parameters each list takes, in the order they are checked.
PUBLICATION_PARAMETERS = (LIMIT, AFTER, YEAR_FROM, YEAR_TO, DOI, PERSON, SOURCE)
PEOPLE_PARAMETERS = (LIMIT, AFTER, ORCID)


class ReadSource(Protocol):
    """What the application reads from; people_pubs.api.database.ReadDatabase."""

    def open(self) -> None: ...

    def close(self) -> None: ...

    def check(self) -> None: ...

    def list_publications(self, *, after: int, limit: int,
                          filters: PublicationFilters = ...) -> List[Dict[str, Any]]: ...

    def get_publication(self, pub_id: int) -> Optional[Dict[str, Any]]: ...

    def list_people(self, *, after: int, limit: int, orcid: Optional[str] = ...) -> List[Dict[str, Any]]: ...

    def get_person(self, person_id: int) -> Optional[Dict[str, Any]]: ...

    def coverage(self) -> List[Dict[str, Any]]: ...


def whole_number(raw: str, low: int, high: int) -> Optional[int]:
    """raw as a whole number from low to high, or None if it is not one."""
    if not _DIGITS.fullmatch(raw) or not low <= int(raw) <= high:
        return None
    return int(raw)


def unknown_parameter_message(parameters: Sequence[Parameter]) -> str:
    """The message refusing a query parameter a route does not take."""
    names = [parameter.name for parameter in parameters]
    if not names:
        return NO_PARAMETERS_MESSAGE
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return f"the only query parameters are {listed}"


def parse_query(query: QueryParams, parameters: Sequence[Parameter]) -> Dict[str, Any]:
    """Each parameter's value from the query string, or its default when it is
    not given; InvalidQuery if the query string is unusable. An unknown name
    is refused first, then a repeated one, then each value in order."""
    names = [name for name, _ in query.multi_items()]
    known = {parameter.name for parameter in parameters}
    if any(name not in known for name in names):
        raise InvalidQuery("unknown_parameter", unknown_parameter_message(parameters))
    for parameter in parameters:
        if names.count(parameter.name) > 1:
            raise InvalidQuery("invalid_parameter", f"{parameter.name} may be given only once", parameter.name)
    values: Dict[str, Any] = {}
    for parameter in parameters:
        raw = query.get(parameter.name)
        values[parameter.name] = parameter.default if raw is None else parameter.parse(raw)
    return values


def parse_publication_query(query: QueryParams) -> Dict[str, Any]:
    """parse_query for the publications, with year_from at most year_to."""
    values = parse_query(query, PUBLICATION_PARAMETERS)
    if values["year_from"] is not None and values["year_to"] is not None and values["year_from"] > values["year_to"]:
        raise InvalidQuery("invalid_parameter", YEAR_ORDER_MESSAGE, YEAR_FROM.name)
    return values


def publication_item(row: Mapping[str, Any]) -> Dict[str, Any]:
    """A publication as served, from its row of biblio.api_v1_publications."""
    return {
        "id": row["pub_id"],
        "doi": row["doi"],
        "title": row["title"],
        "year": row["year"],
        "venue": row["venue"],
        "internal_authors": [
            {"person_id": author.get("person_id"), "display_name": author.get("display_name")}
            for author in row["internal_authors"] or ()
        ],
        "sources": [
            {"source": source.get("source"), "fetched_at": source.get("fetched_at"),
             "transform_version": source.get("transform_version")}
            for source in row["sources"] or ()
        ],
        "field_provenance": {
            field: None if row[f"{field}_source"] is None else {"source": row[f"{field}_source"]}
            for field in PROVENANCE_FIELDS
        },
    }


def person_item(row: Mapping[str, Any]) -> Dict[str, Any]:
    """A person as served, from their row of biblio.api_v1_people."""
    return {"id": row["person_id"], "display_name": row["display_name"], "orcid": row["orcid"]}


def coverage_document(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Source coverage as served, from the (metric, value) rows of
    biblio.api_v1_coverage, which carry the metrics of
    people_pubs.sync.source_coverage_report --summary."""
    metrics = {row["metric"]: row["value"] for row in rows}
    by_source = sorted((metric[len(_FAMILY_METRIC):], value) for metric, value in metrics.items()
                       if metric.startswith(_FAMILY_METRIC))
    by_breadth = sorted((int(metric[len(_BREADTH_METRIC):]), value) for metric, value in metrics.items()
                        if metric.startswith(_BREADTH_METRIC))
    return {
        "publications": metrics["total_canonical_publications"],
        "single_source_publications": metrics["single_source_publications"],
        "by_source": [{"source": source, "publications": count} for source, count in by_source],
        "by_number_of_sources": [{"sources": breadth, "publications": count} for breadth, count in by_breadth],
    }


@functools.lru_cache(maxsize=1)
def openapi_document() -> bytes:
    """The OpenAPI document of the read API, as the package ships it."""
    return importlib.resources.files("people_pubs.api").joinpath("openapi.json").read_bytes()


def respond(status: int, payload: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers=_HEADERS)


def error_response(
    status: int,
    code: str,
    message: str,
    parameter: Optional[str] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> JSONResponse:
    error: Dict[str, Any] = {"code": code, "message": message}
    if parameter is not None:
        error["parameter"] = parameter
    response = respond(status, {"error": error})
    if headers:
        response.headers.update(headers)
    return response


def not_found() -> JSONResponse:
    return error_response(404, "not_found", NOT_FOUND_MESSAGE)


def unavailable(exc: ReadUnavailable) -> JSONResponse:
    message = str(exc) if isinstance(exc, SchemaUnavailable) else UNAVAILABLE_MESSAGES[exc.reason]
    return error_response(503, exc.reason, message)


async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
    if exc.status_code == 404:
        return not_found()
    if exc.status_code == 405:
        return error_response(405, "method_not_allowed", "only GET and HEAD are served", headers=exc.headers)
    return error_response(exc.status_code, "http_error", "the request cannot be served")


async def _internal_error(request: Request, exc: Exception) -> JSONResponse:
    # Starlette re-raises the exception after this response, so the server
    # logs it; the client learns nothing from it.
    return error_response(500, "internal_error", "internal error")


def create_app(source: ReadSource) -> Starlette:
    """The read service's application, reading from source.

    The lifespan opens source when the server starts and closes it when the
    server stops. The endpoints are synchronous, so Starlette runs them in its
    thread pool, where they may wait for the database without holding up the
    event loop. Every query parameter is checked before the database is
    asked anything.
    """

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        source.open()
        try:
            yield
        finally:
            await anyio.to_thread.run_sync(source.close)

    def livez(request: Request) -> JSONResponse:
        return respond(200, {"status": "alive"})

    def readyz(request: Request) -> JSONResponse:
        try:
            source.check()
        except ReadUnavailable as exc:
            payload = {"status": "not_ready", "reason": exc.reason}
            if isinstance(exc, SchemaUnavailable):
                payload["message"] = str(exc)
            return respond(503, payload)
        return respond(200, {"status": "ready"})

    def page(read: Callable[[int], List[Dict[str, Any]]], limit: int,
             item: Callable[[Mapping[str, Any]], Dict[str, Any]]) -> JSONResponse:
        try:
            # One row more than the page holds tells whether another page exists.
            rows = read(limit + 1)
        except ReadUnavailable as exc:
            return unavailable(exc)
        items = [item(row) for row in rows[:limit]]
        next_after = items[-1]["id"] if len(rows) > limit else None
        return respond(200, {"items": items, "limit": limit, "next_after": next_after})

    def resource(request: Request, read: Callable[[int], Optional[Dict[str, Any]]],
                 item: Callable[[Mapping[str, Any]], Dict[str, Any]]) -> JSONResponse:
        resource_id = whole_number(request.path_params["id"], ID.low, ID.high)
        if resource_id is None:
            return not_found()
        try:
            parse_query(request.query_params, ())
        except InvalidQuery as exc:
            return error_response(400, exc.code, exc.message, exc.parameter)
        try:
            row = read(resource_id)
        except ReadUnavailable as exc:
            return unavailable(exc)
        return not_found() if row is None else respond(200, item(row))

    def publications(request: Request) -> JSONResponse:
        try:
            values = parse_publication_query(request.query_params)
        except InvalidQuery as exc:
            return error_response(400, exc.code, exc.message, exc.parameter)
        filters = PublicationFilters(year_from=values["year_from"], year_to=values["year_to"], doi=values["doi"],
                                     person=values["person"], source=values["source"])
        return page(lambda limit: source.list_publications(after=values["after"], limit=limit, filters=filters),
                    values["limit"], publication_item)

    def publication(request: Request) -> JSONResponse:
        return resource(request, source.get_publication, publication_item)

    def people(request: Request) -> JSONResponse:
        try:
            values = parse_query(request.query_params, PEOPLE_PARAMETERS)
        except InvalidQuery as exc:
            return error_response(400, exc.code, exc.message, exc.parameter)
        return page(lambda limit: source.list_people(after=values["after"], limit=limit, orcid=values["orcid"]),
                    values["limit"], person_item)

    def person(request: Request) -> JSONResponse:
        return resource(request, source.get_person, person_item)

    def coverage(request: Request) -> JSONResponse:
        try:
            parse_query(request.query_params, ())
        except InvalidQuery as exc:
            return error_response(400, exc.code, exc.message, exc.parameter)
        try:
            rows = source.coverage()
        except ReadUnavailable as exc:
            return unavailable(exc)
        return respond(200, coverage_document(rows))

    def openapi(request: Request) -> Response:
        try:
            parse_query(request.query_params, ())
        except InvalidQuery as exc:
            return error_response(400, exc.code, exc.message, exc.parameter)
        return Response(document, status_code=200, media_type="application/json", headers=_HEADERS)

    # Read when the application is made, so that a package without its
    # document fails at start rather than on the first request.
    document = openapi_document()
    app = Starlette(
        routes=[
            Route("/livez", livez, methods=["GET"]),
            Route("/readyz", readyz, methods=["GET"]),
            Route("/v1/publications", publications, methods=["GET"]),
            Route("/v1/publications/{id}", publication, methods=["GET"]),
            Route("/v1/people", people, methods=["GET"]),
            Route("/v1/people/{id}", person, methods=["GET"]),
            Route("/v1/coverage", coverage, methods=["GET"]),
            Route("/v1/openapi.json", openapi, methods=["GET"]),
        ],
        exception_handlers={HTTPException: _http_error, Exception: _internal_error},
        lifespan=lifespan,
    )
    # Exact paths only: "/livez/" is not found rather than redirected.
    app.router.redirect_slashes = False
    return app
