"""The read service's HTTP contract, offline.

The application is served in process through httpx's ASGI transport, so no
socket is opened, from a stand-in for the database whose rows and failures
each test chooses. The stand-in holds rows shaped as the serving snapshots
hold them and applies the filters as the queries do.
tests/integration/test_api_integration.py serves the same application from
the real database layer on a disposable PostgreSQL.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Sequence

import httpx
import pytest

from people_pubs.api.app import (
    DEFAULT_LIMIT,
    MAX_ID,
    MAX_LIMIT,
    PEOPLE_PARAMETERS,
    PUBLICATION_PARAMETERS,
    create_app,
)
from people_pubs.api.database import (
    DatabaseUnavailable,
    PublicationFilters,
    ReadSurfaceUnavailable,
)

LEAK_MARKER = "marker-that-must-not-reach-a-response"
PUBLICATION_KEYS = ["id", "doi", "title", "year", "venue", "internal_authors", "sources", "field_provenance"]
PERSON_KEYS = ["id", "display_name", "orcid"]
COVERAGE_ROWS = [
    {"metric": "total_canonical_publications", "value": 5},
    {"metric": "publications_with_family=orcid", "value": 2},
    {"metric": "publications_with_family=crossref", "value": 3},
    {"metric": "publications_with_family=datacite", "value": 1},
    {"metric": "single_source_publications", "value": 3},
    {"metric": "publications_with_n_families=10", "value": 1},
    {"metric": "publications_with_n_families=2", "value": 1},
    {"metric": "publications_with_n_families=1", "value": 3},
]
LISTS = ("/v1/publications", "/v1/people")
RESOURCES = ("/v1/publications/1", "/v1/people/1")
ROUTES = (*LISTS, *RESOURCES, "/v1/coverage")


class StandInSource:
    """Rows and failures chosen by the test; records what it was asked."""

    def __init__(self, publications: Sequence[Dict[str, Any]] = (), people: Sequence[Dict[str, Any]] = (),
                 coverage: Sequence[Dict[str, Any]] = tuple(COVERAGE_ROWS),
                 failure: Optional[BaseException] = None) -> None:
        self.publications = sorted((dict(row) for row in publications), key=lambda row: row["pub_id"])
        self.people = sorted((dict(row) for row in people), key=lambda row: row["person_id"])
        self.coverage_rows = [dict(row) for row in coverage]
        self.failure = failure
        self.calls: List[tuple] = []
        self.opened = 0
        self.closed = 0

    def open(self) -> None:
        self.opened += 1

    def close(self) -> None:
        self.closed += 1

    def _asked(self, *call: Any) -> None:
        self.calls.append(call)
        if self.failure is not None:
            raise self.failure

    def check(self) -> None:
        self._asked("check")

    def list_publications(self, *, after: int, limit: int,
                          filters: PublicationFilters = PublicationFilters()) -> List[Dict[str, Any]]:
        self._asked("publications", after, limit, filters)
        return [row for row in self.publications if row["pub_id"] > after and matches(row, filters)][:limit]

    def get_publication(self, pub_id: int) -> Optional[Dict[str, Any]]:
        self._asked("publication", pub_id)
        return next((row for row in self.publications if row["pub_id"] == pub_id), None)

    def list_people(self, *, after: int, limit: int, orcid: Optional[str] = None) -> List[Dict[str, Any]]:
        self._asked("people", after, limit, orcid)
        return [row for row in self.people
                if row["person_id"] > after and (orcid is None or orcid in row["orcids"])][:limit]

    def get_person(self, person_id: int) -> Optional[Dict[str, Any]]:
        self._asked("person", person_id)
        return next((row for row in self.people if row["person_id"] == person_id), None)

    def coverage(self) -> List[Dict[str, Any]]:
        self._asked("coverage")
        return self.coverage_rows


def matches(row: Dict[str, Any], filters: PublicationFilters) -> bool:
    """The filters as the queries apply them: a NULL year or DOI matches none."""
    year, doi = row["year"], row["doi"]
    return ((filters.year_from is None or (year is not None and year >= filters.year_from))
            and (filters.year_to is None or (year is not None and year <= filters.year_to))
            and (filters.doi is None or (doi is not None and doi.lower() == filters.doi.lower()))
            and (filters.person is None or filters.person in [a["person_id"] for a in row["internal_authors"] or ()])
            and (filters.source is None or filters.source in row["source_families"]))


def publication(pub_id: int, **fields: Any) -> Dict[str, Any]:
    """A row as biblio.api_v1_publications holds it."""
    row = {
        "pub_id": pub_id,
        "doi": f"10.5555/stand-in-{pub_id}",
        "title": f"Stand-in title {pub_id}",
        "year": 2024,
        "venue": "Journal of Synthetic Tests",
        "title_source": "crossref",
        "year_source": None,
        "venue_source": "crossref",
        "internal_authors": [{"person_id": 7, "display_name": "Ada Example"}],
        "source_families": ["crossref", "orcid"],
        "sources": [
            {"source": "crossref", "fetched_at": "2026-01-02T03:04:05+00:00", "transform_version": "people_pubs/1.15.0"},
            {"source": "orcid", "fetched_at": None, "transform_version": None},
        ],
        "snapshot_refreshed_at": "2026-01-02T04:00:00+00:00",
    }
    row.update(fields)
    return row


def person(person_id: int, **fields: Any) -> Dict[str, Any]:
    """A row as biblio.api_v1_people holds it."""
    row = {"person_id": person_id, "display_name": f"Stand-in Person {person_id}", "orcid": None, "orcids": [],
           "snapshot_refreshed_at": "2026-01-02T04:00:00+00:00"}
    row.update(fields)
    return row


def call(app, method: str, target: str) -> httpx.Response:
    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://service.test", trust_env=False) as client:
            return await client.request(method, target)

    return asyncio.run(send())


def get(source: StandInSource, target: str) -> httpx.Response:
    return call(create_app(source), "GET", target)


def assert_json(response: httpx.Response, status: int) -> Any:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    return response.json()


def assert_error(response: httpx.Response, status: int, code: str, message: str,
                 parameter: Optional[str] = None) -> None:
    error = {"code": code, "message": message}
    if parameter is not None:
        error["parameter"] = parameter
    assert assert_json(response, status) == {"error": error}


def ids(page: Dict[str, Any]) -> List[int]:
    return [item["id"] for item in page["items"]]


def a_source() -> StandInSource:
    """Publications 1 to 3 and people 1 and 2, enough for every route to answer 200."""
    return StandInSource([publication(n) for n in (1, 2, 3)], [person(1), person(2, orcids=["0000-0000-0000-0002"])])


# --- health -----------------------------------------------------------------------

def test_liveness_answers_without_the_database() -> None:
    source = StandInSource(failure=DatabaseUnavailable())
    assert assert_json(get(source, "/livez"), 200) == {"status": "alive"}
    assert source.calls == []


def test_readiness_reports_usable_snapshots() -> None:
    source = StandInSource()
    assert assert_json(get(source, "/readyz"), 200) == {"status": "ready"}
    assert source.calls == [("check",)]


@pytest.mark.parametrize("failure, reason", [
    (DatabaseUnavailable(), "database_unavailable"),
    (ReadSurfaceUnavailable(), "read_surface_unavailable"),
])
def test_readiness_names_what_is_unavailable(failure: Exception, reason: str) -> None:
    body = assert_json(get(StandInSource(failure=failure), "/readyz"), 503)
    assert body == {"status": "not_ready", "reason": reason}


# --- publications -----------------------------------------------------------------

def test_a_publication_holds_exactly_its_fields_and_nothing_else_of_its_row() -> None:
    rows = [
        publication(7, raw_json={"crossref": {"secret": LEAK_MARKER}}, source_of_truth=LEAK_MARKER,
                    internal_authors=[{"person_id": 9, "display_name": "Bert Example", "email": LEAK_MARKER},
                                      {"person_id": 7, "display_name": "Ada Example"}]),
        publication(3, doi=None, year=None, venue=None, title_source=None, venue_source=None, internal_authors=[],
                    source_families=[], sources=[]),
    ]
    source = StandInSource(rows)
    body = assert_json(get(source, "/v1/publications"), 200)
    assert list(body) == ["items", "limit", "next_after"]
    assert body["limit"] == DEFAULT_LIMIT and body["next_after"] is None
    assert ids(body) == [3, 7]
    assert [list(item) for item in body["items"]] == [PUBLICATION_KEYS] * 2
    assert body["items"][0] == {
        "id": 3, "doi": None, "title": "Stand-in title 3", "year": None, "venue": None,
        "internal_authors": [], "sources": [],
        "field_provenance": {"title": None, "year": None, "venue": None},
    }
    assert body["items"][1] == {
        "id": 7, "doi": "10.5555/stand-in-7", "title": "Stand-in title 7", "year": 2024,
        "venue": "Journal of Synthetic Tests",
        "internal_authors": [{"person_id": 9, "display_name": "Bert Example"},
                             {"person_id": 7, "display_name": "Ada Example"}],
        "sources": [
            {"source": "crossref", "fetched_at": "2026-01-02T03:04:05+00:00", "transform_version": "people_pubs/1.15.0"},
            {"source": "orcid", "fetched_at": None, "transform_version": None},
        ],
        "field_provenance": {"title": {"source": "crossref"}, "year": None, "venue": {"source": "crossref"}},
    }
    text = get(source, "/v1/publications").text
    for withheld in (LEAK_MARKER, "source_families", "snapshot_refreshed_at", "pub_id", "_source"):
        assert withheld not in text
    # One row more than the page, to learn whether another page follows.
    assert source.calls[0] == ("publications", 0, DEFAULT_LIMIT + 1, PublicationFilters())


def test_one_publication_is_served_by_its_id() -> None:
    source = StandInSource([publication(4), publication(5, year_source="orcid")])
    item = assert_json(get(source, "/v1/publications/5"), 200)
    assert list(item) == PUBLICATION_KEYS and item["id"] == 5
    assert item["field_provenance"] == {"title": {"source": "crossref"}, "year": {"source": "orcid"},
                                        "venue": {"source": "crossref"}}
    assert source.calls == [("publication", 5)]


def test_an_empty_result_is_an_empty_last_page() -> None:
    for target in LISTS:
        body = assert_json(get(StandInSource(), target), 200)
        assert body == {"items": [], "limit": DEFAULT_LIMIT, "next_after": None}


def test_next_after_continues_where_the_page_ended_and_the_last_page_says_so() -> None:
    source = StandInSource([publication(pub_id) for pub_id in (2, 4, 6, 8, 10)])
    first = assert_json(get(source, "/v1/publications?limit=2"), 200)
    assert ids(first) == [2, 4] and first["next_after"] == 4
    second = assert_json(get(source, "/v1/publications?limit=2&after=4"), 200)
    assert ids(second) == [6, 8] and second["next_after"] == 8
    last = assert_json(get(source, "/v1/publications?limit=2&after=8"), 200)
    assert ids(last) == [10] and last["next_after"] is None
    exact = assert_json(get(source, "/v1/publications?limit=5"), 200)
    assert len(exact["items"]) == 5 and exact["next_after"] is None
    assert [c[1:3] for c in source.calls] == [(0, 3), (4, 3), (8, 3), (0, 6)]


FILTERED = [
    publication(1, year=2019, source_families=["crossref"]),
    publication(2, year=2020, doi="10.5555/Mixed-Case", source_families=["orcid"]),
    publication(3, year=2021, internal_authors=[{"person_id": 8, "display_name": "Cleo Example"}]),
    publication(4, year=None, doi=None, source_families=["datacite", "orcid"]),
    publication(5, year=2020, internal_authors=[]),
    publication(6, year=2022, source_families=["orcid"]),
    publication(7, year=2020),
]


@pytest.mark.parametrize("query, filters, expected", [
    ("year_from=2020", PublicationFilters(year_from=2020), [2, 3, 5, 6, 7]),
    ("year_to=2020", PublicationFilters(year_to=2020), [1, 2, 5, 7]),
    ("year_from=2020&year_to=2020", PublicationFilters(year_from=2020, year_to=2020), [2, 5, 7]),
    ("doi=10.5555%2Fmixed-CASE", PublicationFilters(doi="10.5555/mixed-CASE"), [2]),
    ("person=7", PublicationFilters(person=7), [1, 2, 4, 6, 7]),
    ("source=orcid", PublicationFilters(source="orcid"), [2, 3, 4, 5, 6, 7]),
    ("source=crossref", PublicationFilters(source="crossref"), [1, 3, 5, 7]),
    ("source=orcid&year_from=2020&person=7", PublicationFilters(year_from=2020, person=7, source="orcid"), [2, 6, 7]),
    ("source=wikidata", PublicationFilters(source="wikidata"), []),
    ("person=99", PublicationFilters(person=99), []),
])
def test_paging_a_filtered_list_visits_each_match_once_with_the_same_filters(query: str, filters, expected) -> None:
    source = StandInSource(FILTERED)
    seen: List[int] = []
    after = 0
    while True:
        page = assert_json(get(source, f"/v1/publications?{query}&limit=2&after={after}"), 200)
        assert len(page["items"]) <= 2
        seen += ids(page)
        if page["next_after"] is None:
            break
        assert page["next_after"] == page["items"][-1]["id"]
        after = page["next_after"]
    assert seen == expected
    # Every page passed the same filters on, after its own after.
    assert {c[3] for c in source.calls} == {filters} and all(c[2] == 3 for c in source.calls)


# --- people -----------------------------------------------------------------------

def test_a_person_holds_exactly_their_fields() -> None:
    source = StandInSource(people=[
        person(9, display_name="Bert Example", orcid=None, orcids=[]),
        person(7, display_name="Ada Example", orcid="0000-0002-1825-0097",
               orcids=["0000-0002-1825-0097", "0000-0000-0000-0002"], email=LEAK_MARKER),
    ])
    body = assert_json(get(source, "/v1/people"), 200)
    assert body == {"items": [{"id": 7, "display_name": "Ada Example", "orcid": "0000-0002-1825-0097"},
                              {"id": 9, "display_name": "Bert Example", "orcid": None}],
                    "limit": DEFAULT_LIMIT, "next_after": None}
    assert [list(item) for item in body["items"]] == [PERSON_KEYS] * 2
    assert LEAK_MARKER not in get(source, "/v1/people").text and "orcids" not in get(source, "/v1/people").text
    assert assert_json(get(source, "/v1/people/9"), 200) == {"id": 9, "display_name": "Bert Example", "orcid": None}
    assert source.calls[0] == ("people", 0, DEFAULT_LIMIT + 1, None)
    assert source.calls[-1] == ("person", 9)


def test_people_page_by_id_and_filter_by_any_orcid_id_they_hold() -> None:
    source = StandInSource(people=[person(n, orcids=["0000-0000-0000-0002"] if n % 2 else []) for n in range(1, 8)])
    first = assert_json(get(source, "/v1/people?limit=3"), 200)
    assert ids(first) == [1, 2, 3] and first["next_after"] == 3
    seen, after = [], 0
    while True:
        page = assert_json(get(source, f"/v1/people?orcid=0000-0000-0000-0002&limit=2&after={after}"), 200)
        seen += ids(page)
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert seen == [1, 3, 5, 7]
    assert {c[3] for c in source.calls[1:]} == {"0000-0000-0000-0002"}


# --- coverage ---------------------------------------------------------------------

def test_coverage_is_shaped_from_the_report_metrics_in_order() -> None:
    source = StandInSource()
    assert assert_json(get(source, "/v1/coverage"), 200) == {
        "publications": 5,
        "single_source_publications": 3,
        "by_source": [{"source": "crossref", "publications": 3}, {"source": "datacite", "publications": 1},
                      {"source": "orcid", "publications": 2}],
        "by_number_of_sources": [{"sources": 1, "publications": 3}, {"sources": 2, "publications": 1},
                                 {"sources": 10, "publications": 1}],
    }
    assert source.calls == [("coverage",)]


def test_coverage_of_an_empty_list() -> None:
    rows = [{"metric": "total_canonical_publications", "value": 0}, {"metric": "single_source_publications", "value": 0}]
    assert assert_json(get(StandInSource(coverage=rows), "/v1/coverage"), 200) == {
        "publications": 0, "single_source_publications": 0, "by_source": [], "by_number_of_sources": []}


# --- parameters -------------------------------------------------------------------

def test_each_list_takes_exactly_its_documented_parameters() -> None:
    assert [p.name for p in PUBLICATION_PARAMETERS] == ["limit", "after", "year_from", "year_to", "doi", "person",
                                                       "source"]
    assert [p.name for p in PEOPLE_PARAMETERS] == ["limit", "after", "orcid"]


@pytest.mark.parametrize("query, expected", [
    ("limit=1", {"limit": 1}),
    (f"limit={MAX_LIMIT}", {"limit": MAX_LIMIT}),
    ("after=0", {}),
    ("limit=007&after=0042", {"after": 42, "limit": 7}),
    (f"after={MAX_ID}", {"after": MAX_ID}),
    ("year_from=1&year_to=9999", {"year_from": 1, "year_to": 9999}),
    ("year_from=2024&year_to=2024", {"year_from": 2024, "year_to": 2024}),
    ("year_from=02024", {"year_from": 2024}),
    ("person=1", {"person": 1}),
    (f"person={MAX_ID}", {"person": MAX_ID}),
    ("doi=10.5555/example", {"doi": "10.5555/example"}),
    ("doi=10.1000.10/ABC%28x%29%3B-1", {"doi": "10.1000.10/ABC(x);-1"}),
    ("doi=10.5555/a/b%C3%A9", {"doi": "10.5555/a/bé"}),
    ("doi=10.5555/" + "x" * 292, {"doi": "10.5555/" + "x" * 292}),
    ("source=crossref", {"source": "crossref"}),
    ("source=semantic_scholar", {"source": "semantic_scholar"}),
    ("source=a" + "1" * 31, {"source": "a" + "1" * 31}),
])
def test_accepted_publication_parameters_reach_the_source_as_values(query: str, expected: dict) -> None:
    source = StandInSource()
    assert_json(get(source, f"/v1/publications?{query}"), 200)
    filters = dict(expected)
    after, limit = filters.pop("after", 0), filters.pop("limit", DEFAULT_LIMIT)
    assert source.calls == [("publications", after, limit + 1, PublicationFilters(**filters))]


@pytest.mark.parametrize("query, expected", [
    ("orcid=0000-0002-1825-0097", "0000-0002-1825-0097"),
    ("orcid=0000-0000-0000-001X", "0000-0000-0000-001X"),
    ("limit=100&after=5", None),
])
def test_accepted_people_parameters_reach_the_source_as_values(query: str, expected: Optional[str]) -> None:
    source = StandInSource()
    assert_json(get(source, f"/v1/people?{query}"), 200)
    [(_, after, limit, orcid)] = source.calls
    assert orcid == expected
    assert (after, limit) == ((5, 101) if "after" in query else (0, DEFAULT_LIMIT + 1))


WHOLE = {
    "limit": "limit must be a whole number from 1 to 100",
    "after": "after must be a whole number from 0 to 9223372036854775807",
    "year_from": "year_from must be a whole number from 1 to 9999",
    "year_to": "year_to must be a whole number from 1 to 9999",
    "person": "person must be a whole number from 1 to 9223372036854775807",
}
DOI_MESSAGE = "doi must be a DOI such as 10.5555/example, without a resolver prefix"
SOURCE_MESSAGE = "source must be a source family: lowercase letters, digits and underscores"
ORCID_MESSAGE = "orcid must be an ORCID iD such as 0000-0002-1825-0097"
NOT_WHOLE = ["0x10", "-1", "%2B5", "%205", "5%20", "1.5", "1e2", "", "ten", "١", "9" * 40]


@pytest.mark.parametrize("query, parameter, message", [
    *((f"{name}={raw}", name, WHOLE[name]) for name in WHOLE for raw in NOT_WHOLE),
    *((name, name, WHOLE[name]) for name in WHOLE),
    ("limit=0", "limit", WHOLE["limit"]),
    (f"limit={MAX_LIMIT + 1}", "limit", WHOLE["limit"]),
    (f"after={MAX_ID + 1}", "after", WHOLE["after"]),
    ("after=" + "1" * 20, "after", WHOLE["after"]),
    ("year_from=0", "year_from", WHOLE["year_from"]),
    ("year_from=10000", "year_from", WHOLE["year_from"]),
    ("year_to=0", "year_to", WHOLE["year_to"]),
    ("year_to=10000", "year_to", WHOLE["year_to"]),
    ("person=0", "person", WHOLE["person"]),
    (f"person={MAX_ID + 1}", "person", WHOLE["person"]),
    ("year_from=2021&year_to=2020", "year_from", "year_from must not be greater than year_to"),
    ("doi=", "doi", DOI_MESSAGE),
    ("doi", "doi", DOI_MESSAGE),
    ("doi=https%3A%2F%2Fdoi.org%2F10.5555%2Fexample", "doi", DOI_MESSAGE),
    ("doi=doi%3A10.5555%2Fexample", "doi", DOI_MESSAGE),
    ("doi=10.5555%2Fa+b", "doi", DOI_MESSAGE),
    ("doi=%2010.5555%2Fexample", "doi", DOI_MESSAGE),
    ("doi=10.5555%2Fexample%0A", "doi", DOI_MESSAGE),
    ("doi=10.5555%2Fex%00ample", "doi", DOI_MESSAGE),
    ("doi=10.5555%2Fex%7Fample", "doi", DOI_MESSAGE),
    ("doi=10.5555%2F", "doi", DOI_MESSAGE),
    ("doi=10.%2Fexample", "doi", DOI_MESSAGE),
    ("doi=10.5555", "doi", DOI_MESSAGE),
    ("doi=11.5555%2Fexample", "doi", DOI_MESSAGE),
    ("doi=10.5555%2F" + "x" * 293, "doi", DOI_MESSAGE),
    ("source=", "source", SOURCE_MESSAGE),
    ("source=Crossref", "source", SOURCE_MESSAGE),
    ("source=1crossref", "source", SOURCE_MESSAGE),
    ("source=_crossref", "source", SOURCE_MESSAGE),
    ("source=cross-ref", "source", SOURCE_MESSAGE),
    ("source=crossref%0A", "source", SOURCE_MESSAGE),
    ("source=crossref+orcid", "source", SOURCE_MESSAGE),
    ("source=a" + "1" * 32, "source", SOURCE_MESSAGE),
    ("limit=5&limit=6", "limit", "limit may be given only once"),
    ("after=1&after=2", "after", "after may be given only once"),
    ("year_from=1&year_from=1", "year_from", "year_from may be given only once"),
    ("year_to=1&year_to=2", "year_to", "year_to may be given only once"),
    ("doi=10.5555%2Fa&doi=10.5555%2Fa", "doi", "doi may be given only once"),
    ("person=1&person=2", "person", "person may be given only once"),
    ("source=crossref&source=orcid", "source", "source may be given only once"),
    # Repeated before invalid, then in the documented order.
    ("limit=0&source=crossref&source=orcid", "source", "source may be given only once"),
    ("source=X&limit=0", "limit", WHOLE["limit"]),
    ("year_to=2000&year_from=2001&doi=x", "doi", DOI_MESSAGE),
])
def test_invalid_publication_parameters_are_refused_before_the_database_is_asked(query: str, parameter: str,
                                                                                message: str) -> None:
    source = StandInSource([publication(1)])
    assert_error(get(source, f"/v1/publications?{query}"), 400, "invalid_parameter", message, parameter)
    assert source.calls == []


@pytest.mark.parametrize("query, parameter, message", [
    ("limit=0", "limit", WHOLE["limit"]),
    ("after=-1", "after", WHOLE["after"]),
    ("orcid=", "orcid", ORCID_MESSAGE),
    ("orcid", "orcid", ORCID_MESSAGE),
    ("orcid=0000-0002-1825-009", "orcid", ORCID_MESSAGE),
    ("orcid=0000-0002-1825-00977", "orcid", ORCID_MESSAGE),
    ("orcid=0000-0000-0000-000x", "orcid", ORCID_MESSAGE),
    ("orcid=0000000218250097", "orcid", ORCID_MESSAGE),
    ("orcid=https%3A%2F%2Forcid.org%2F0000-0002-1825-0097", "orcid", ORCID_MESSAGE),
    ("orcid=0000-0002-1825-0097%0A", "orcid", ORCID_MESSAGE),
    ("orcid=%200000-0002-1825-0097", "orcid", ORCID_MESSAGE),
    ("orcid=0000-0002-1825-0097&orcid=0000-0002-1825-0097", "orcid", "orcid may be given only once"),
])
def test_invalid_people_parameters_are_refused_before_the_database_is_asked(query: str, parameter: str,
                                                                           message: str) -> None:
    source = StandInSource(people=[person(1)])
    assert_error(get(source, f"/v1/people?{query}"), 400, "invalid_parameter", message, parameter)
    assert source.calls == []


UNKNOWN = ["page=2", "limit=5&sort=title", "LIMIT=5", "fields=raw_json", f"{LEAK_MARKER}=1", "q="]
UNKNOWN_MESSAGES = {
    "/v1/publications": "the only query parameters are limit, after, year_from, year_to, doi, person and source",
    "/v1/people": "the only query parameters are limit, after and orcid",
    "/v1/publications/1": "this resource takes no query parameters",
    "/v1/people/1": "this resource takes no query parameters",
    "/v1/coverage": "this resource takes no query parameters",
    "/v1/openapi.json": "this resource takes no query parameters",
}


@pytest.mark.parametrize("target, message, query", [
    *((target, message, query) for target, message in UNKNOWN_MESSAGES.items() for query in UNKNOWN),
    # The lists' own parameters are unknown to the routes that take none.
    *((target, UNKNOWN_MESSAGES[target], query) for target in (*RESOURCES, "/v1/coverage", "/v1/openapi.json")
      for query in ("after", "limit=1", "orcid=0000-0002-1825-0097")),
])
def test_unknown_parameters_are_refused_without_echoing_them(target: str, message: str, query: str) -> None:
    source = a_source()
    response = get(source, f"{target}?{query}")
    assert_error(response, 400, "unknown_parameter", message)
    assert LEAK_MARKER not in response.text
    assert source.calls == []


def test_parameters_of_one_list_are_unknown_to_the_other() -> None:
    assert_error(get(a_source(), "/v1/people?person=1"), 400, "unknown_parameter",
                 "the only query parameters are limit, after and orcid")
    assert_error(get(a_source(), "/v1/publications?orcid=0000-0002-1825-0097"), 400, "unknown_parameter",
                 "the only query parameters are limit, after, year_from, year_to, doi, person and source")


# --- the {id} segment -------------------------------------------------------------

@pytest.mark.parametrize("segment, expected", [("1", 1), ("0007", 7), (str(MAX_ID), MAX_ID)])
@pytest.mark.parametrize("route, call_name", [("/v1/publications", "publication"), ("/v1/people", "person")])
def test_a_whole_number_id_is_looked_up(route: str, call_name: str, segment: str, expected: int) -> None:
    source = StandInSource()
    assert_error(get(source, f"{route}/{segment}"), 404, "not_found", "no such resource")
    assert source.calls == [(call_name, expected)]


@pytest.mark.parametrize("segment", ["0", str(MAX_ID + 1), "1" * 20, "-1", "%2B1", "1.0", "1e3", "abc", "%20",
                                     "١", "1%0A"])
@pytest.mark.parametrize("route", ["/v1/publications", "/v1/people"])
def test_any_other_id_is_not_found_without_asking_the_database(route: str, segment: str) -> None:
    source = a_source()
    for query in ("", "?unknown=1"):
        assert_error(get(source, f"{route}/{segment}{query}"), 404, "not_found", "no such resource")
    assert source.calls == []


def test_a_missing_row_is_not_found() -> None:
    source = a_source()
    assert_error(get(source, "/v1/publications/4"), 404, "not_found", "no such resource")
    assert_error(get(source, "/v1/people/3"), 404, "not_found", "no such resource")
    assert source.calls == [("publication", 4), ("person", 3)]


# --- failures, other paths and methods --------------------------------------------

@pytest.mark.parametrize("failure, code, message", [
    (DatabaseUnavailable(), "database_unavailable", "the database is not available; try again later"),
    (ReadSurfaceUnavailable(), "read_surface_unavailable", "the data is not available; try again later"),
])
@pytest.mark.parametrize("target", ROUTES)
def test_an_unavailable_database_is_a_503_with_a_fixed_message(failure: Exception, code: str, message: str,
                                                                target: str) -> None:
    assert_error(get(StandInSource(failure=failure), target), 503, code, message)


@pytest.mark.parametrize("target", [*ROUTES, "/readyz"])
def test_an_unexpected_failure_is_a_500_that_reveals_nothing(target: str) -> None:
    response = get(StandInSource(failure=RuntimeError(f"connection detail {LEAK_MARKER}")), target)
    assert_error(response, 500, "internal_error", "internal error")
    assert LEAK_MARKER not in response.text


def test_coverage_without_its_totals_is_an_internal_error() -> None:
    response = get(StandInSource(coverage=[{"metric": "publications_with_family=crossref", "value": 1}]),
                   "/v1/coverage")
    assert_error(response, 500, "internal_error", "internal error")


@pytest.mark.parametrize("target", [
    "/", "/v0/publications", "/v0/publications?limit=1", "/v0/publications/1", "/v0/people", "/v0", "/v1",
    "/v1/", "/v1/publications/", "/v1/people/", "/v1/coverage/", "/v1/publications/1/", "/v1/publications/1/x",
    "/v1/openapi.json/", "/v1/openapi", "/openapi.json", "/v1/person/1", "/V1/publications", "/livez/", "/readyz/",
])
def test_other_paths_are_404(target: str) -> None:
    source = a_source()
    assert_error(get(source, target), 404, "not_found", "no such resource")
    assert source.calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("target", [*ROUTES, "/v1/openapi.json", "/readyz", "/livez"])
def test_there_is_no_write_method(method: str, target: str) -> None:
    source = a_source()
    response = call(create_app(source), method, target)
    body = assert_json(response, 405)
    assert body == {"error": {"code": "method_not_allowed", "message": "only GET and HEAD are served"}}
    assert set(response.headers["allow"].replace(" ", "").split(",")) == {"GET", "HEAD"}
    assert source.calls == []


@pytest.mark.parametrize("target", [*ROUTES, "/v1/publications?source=orcid&limit=1", "/v1/publications/9",
                                    "/v1/people/9", "/v1/publications?limit=0", "/v1/openapi.json",
                                    "/v1/openapi.json?x=1", "/readyz", "/livez"])
def test_head_is_answered_wherever_get_is_with_the_same_status_and_headers(target: str) -> None:
    app = create_app(a_source())
    head, got = call(app, "HEAD", target), call(app, "GET", target)
    assert head.status_code == got.status_code
    for header in ("content-type", "cache-control", "x-content-type-options", "content-length"):
        assert head.headers[header] == got.headers[header], header


def test_the_lifespan_opens_the_source_and_closes_it_again() -> None:
    source = StandInSource()
    app = create_app(source)

    async def serve() -> None:
        async with app.router.lifespan_context(app):
            assert (source.opened, source.closed) == (1, 0)
        assert (source.opened, source.closed) == (1, 1)

    asyncio.run(serve())
