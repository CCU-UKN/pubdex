"""The read service on a disposable PostgreSQL: real rows, read through the
real database layer as app_readonly in read-only sessions.

The application is served in process (httpx's ASGI transport) from
people_pubs.api.database.ReadDatabase, configured through the service's own
settings. Its sessions reach the disposable database the integration DSN
names, as the superuser that database was created with, switched to a role by
the role option of the connection string -- so every privilege check is that
role's, and no role password has to be set on the database. The superuser
password goes through the password file, as a deployment's role password
would.

The demonstration test runs the same commands as DB/run_task_1a_demo.sh --
roster import, fixture ingestion, attribution -- and then asks the service
for the publication and the people they produce: once as the superuser, as
that script does, and once as app_writer, as the Compose deployment does,
snapshot refresh included. The dataset tests commit the synthetic dataset of
test_api_v1_snapshots_integration.py -- internal authors out of name order,
a duplicate group, two people of the same name, a stale internal flag,
source tokens without envelopes, a recorded title no longer served -- and ask
for every route and filter on it, page through each filtered list, and
compare source coverage with people_pubs.sync.source_coverage_report. Every
response, error or not, is also checked against the read API's OpenAPI
document (tests/test_api_openapi.py). Like
the other attribution tests, these tests own app.institution_attribution_rules
and the serving snapshots for the length of the run, so they need a
disposable database.
"""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg import errors, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from people_pubs import __version__
from people_pubs.api.app import MAX_ID, create_app, openapi_document
from people_pubs.api.database import ReadDatabase
from people_pubs.api.settings import Settings, load_settings
from people_pubs.sync import attribution_rules, source_coverage_report
from people_pubs.sync.add_people import _iter_csv_records, run_add_people
from people_pubs.sync.fixture_demo import DEMO_AFFILIATION, DEMO_DOI, DEMO_TITLE, run_fixture_demo
from tests.integration.test_api_v1_snapshots_integration import Dataset
from tests.test_api_openapi import assert_conforms

pytestmark = pytest.mark.integration

ROSTER = Path(__file__).resolve().parents[1] / "fixtures" / "golden" / "demo_roster_minimal.csv"
ROSTER_ORCIDS = ["0000-0002-1825-0097", "0000-0000-0000-0001", "0000-0000-0000-001X"]
PUBLICATION_KEYS = ["id", "doi", "title", "year", "venue", "internal_authors", "sources", "field_provenance"]
NOT_FOUND = {"error": {"code": "not_found", "message": "no such resource"}}
#: The routes that read each serving snapshot, and one that does not.
READERS = {
    "api_v1_publications": (["/v1/publications", "/v1/publications/1", "/v1/publications?person=1"], "/v1/people"),
    "api_v1_publication_people": (["/v1/publications?person=1"], "/v1/publications"),
    "api_v1_people": (["/v1/people", "/v1/people/1"], "/v1/coverage"),
    "api_v1_coverage": (["/v1/coverage"], "/v1/people"),
}
#: A column of each snapshot that is not served, or not by every route that
#: reads the snapshot, and the routes that read it: a filter's column is read
#: only when the filter is given, and always by the readiness check.
UNSERVED_COLUMN = {
    "api_v1_publications": ("source_families", ["/v1/publications?source=crossref"]),
    "api_v1_publication_people": ("person_id", ["/v1/publications?person=1"]),
    "api_v1_people": ("orcids", ["/v1/people?orcid=0000-0002-1825-0097"]),
    "api_v1_coverage": ("value", ["/v1/coverage"]),
}


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


@pytest.fixture
def admin() -> Iterator[psycopg.Connection]:
    """A superuser connection for setting up and inspecting the database."""
    with psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        yield conn


@pytest.fixture
def service_settings(tmp_path: Path):
    """Builds the service's settings from its own environment variables."""
    def build(role: str | None = "app_readonly", wait: float = 2.0, **params: str) -> Settings:
        target = conninfo_to_dict(_dsn())
        password_file = tmp_path / f"password-{uuid4().hex[:8]}"
        password_file.write_text(target.pop("password") + "\n", encoding="utf-8")
        password_file.chmod(0o600)
        if role is not None:
            target["options"] = f"-c role={role}"
        target.update(params)
        return load_settings({
            "PEOPLE_PUBS_API_DSN": make_conninfo("", **target),
            "PEOPLE_PUBS_API_DB_PASSWORD_FILE": str(password_file),
            "PEOPLE_PUBS_API_DB_WAIT_SECONDS": str(wait),
            "PEOPLE_PUBS_API_STATEMENT_TIMEOUT_MS": "3000",
        })

    return build


@contextmanager
def serving(settings: Settings) -> Iterator[tuple]:
    source = ReadDatabase(settings)
    source.open()
    try:
        yield create_app(source), source
    finally:
        source.close()


def get(app, target: str) -> httpx.Response:
    """The response to GET target, after checking it is one the OpenAPI
    document allows for that route and status."""
    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://service.test", trust_env=False) as client:
            return await client.get(target)

    response = asyncio.run(send())
    assert_conforms("GET", target, response)
    return response


def ok(app, target: str) -> Any:
    response = get(app, target)
    assert response.status_code == 200, (target, response.text)
    return response.json()


def all_pages(app, path: str, limit: int) -> List[dict]:
    """Every item of a list, paged with limit; path may carry filters."""
    items: List[dict] = []
    after = 0
    separator = "&" if "?" in path else "?"
    while True:
        page = ok(app, f"{path}{separator}limit={limit}&after={after}")
        assert page["limit"] == limit and len(page["items"]) <= limit
        items += page["items"]
        if page["next_after"] is None:
            return items
        assert page["next_after"] == page["items"][-1]["id"]
        after = page["next_after"]


def ids(items: List[dict]) -> List[int]:
    return [item["id"] for item in items]


def refresh_snapshots(conn: psycopg.Connection) -> None:
    """What DB/refresh_publications_canon_web.sql does, as the superuser."""
    with conn.transaction():
        conn.execute("SELECT biblio.refresh_serving_snapshots()")


def reset_demonstration(conn: psycopg.Connection) -> None:
    conn.execute("DELETE FROM biblio.publications WHERE doi = %s", (DEMO_DOI,))
    conn.execute(
        "DELETE FROM app.people WHERE person_id IN "
        "(SELECT person_id FROM app.identities_orcid WHERE orcid = ANY(%s))",
        (ROSTER_ORCIDS,),
    )
    conn.execute("DELETE FROM app.institution_attribution_rules")
    conn.execute("SELECT biblio.recompute_institution_attribution()")
    refresh_snapshots(conn)


def snapshot_ids(conn: psycopg.Connection, relation: str = "biblio.api_v1_publications",
                 key: str = "pub_id") -> List[int]:
    return [row["id"] for row in conn.execute(
        sql.SQL("SELECT {key} AS id FROM {relation} ORDER BY {key}").format(
            key=sql.Identifier(key), relation=sql.SQL(relation))).fetchall()]


def person_with_orcid(conn: psycopg.Connection, orcid: str) -> int:
    return conn.execute("SELECT person_id FROM app.identities_orcid WHERE orcid = %s", (orcid,)).fetchone()["person_id"]


# --- the demonstration --------------------------------------------------------------

@pytest.mark.parametrize("ingestion_role", [None, "app_writer"], ids=["as-superuser", "as-app_writer"])
def test_the_demonstration_publication_and_people_are_served_as_app_readonly(admin, service_settings,
                                                                           ingestion_role) -> None:
    # DB/run_task_1a_demo.sh ingests as the superuser; the Compose deployment
    # as app_writer, whose privilege checks the role option makes apply.
    dsn = _dsn() if ingestion_role is None else make_conninfo(_dsn(), options=f"-c role={ingestion_role}")
    reset_demonstration(admin)
    try:
        # The demonstration's own steps, in its order (DB/run_task_1a_demo.sh).
        run_add_people(dsn=dsn, records=_iter_csv_records(str(ROSTER), ","), default_person_kind="external",
                       update_existing=False, dry_run=False, lookup_orcid=False)
        run_fixture_demo(dsn=dsn)
        assert attribution_rules.run(mode="set", dsn=dsn, affiliations=[DEMO_AFFILIATION], fundings=[], note=None,
                                     dry_run=False, refresh=True, refresh_only=False) == 0
        stored = admin.execute("SELECT pub_id FROM biblio.publications WHERE doi = %s", (DEMO_DOI,)).fetchone()
        carberry, ada, bert = (person_with_orcid(admin, orcid) for orcid in ROSTER_ORCIDS)

        with serving(service_settings()) as (app, _):
            assert ok(app, "/readyz") == {"status": "ready"}
            items = all_pages(app, "/v1/publications", limit=1)
            by_doi = ok(app, f"/v1/publications?doi={DEMO_DOI.upper()}")
            by_id = ok(app, f"/v1/publications/{stored['pub_id']}")
            by_ada = ok(app, f"/v1/publications?person={ada}&limit=100")
            by_bert = ok(app, f"/v1/publications?person={bert}")
            people = all_pages(app, "/v1/people", limit=1)
            ada_served = ok(app, f"/v1/people/{ada}")
            bert_served = get(app, f"/v1/people/{bert}")
            by_orcid = ok(app, f"/v1/people?orcid={ROSTER_ORCIDS[1]}")
            external_orcid = ok(app, f"/v1/people?orcid={ROSTER_ORCIDS[2]}")
            texts = [get(app, target).text for target in
                     ("/v1/publications?limit=100", f"/v1/publications/{stored['pub_id']}", "/v1/people?limit=100")]

        served = [item for item in items if item["doi"] == DEMO_DOI]
        assert served == by_doi["items"] == [by_id]
        assert by_doi["next_after"] is None
        assert list(by_id) == PUBLICATION_KEYS
        assert {key: by_id[key] for key in ("id", "doi", "title", "year", "venue", "internal_authors")} == {
            "id": stored["pub_id"], "doi": DEMO_DOI, "title": DEMO_TITLE, "year": 2024,
            "venue": "Journal of Synthetic Metadata",
            "internal_authors": [{"person_id": ada, "display_name": "Ada Example"}],
        }
        families = [source["source"] for source in by_id["sources"]]
        assert families == sorted(families) and set(families) >= {"crossref", "orcid"}
        crossref = next(source for source in by_id["sources"] if source["source"] == "crossref")
        assert crossref["transform_version"] == f"people_pubs/{__version__}" and crossref["fetched_at"]
        # The Crossref payload supplied all three fields last.
        assert by_id["field_provenance"] == {field: {"source": "crossref"} for field in ("title", "year", "venue")}
        assert stored["pub_id"] in ids(by_ada["items"])
        assert by_bert == {"items": [], "limit": 25, "next_after": None}
        # The roster's internal people are served; its external one is not.
        assert {carberry, ada} <= set(ids(people)) and bert not in ids(people)
        assert ada_served == {"id": ada, "display_name": "Ada Example", "orcid": ROSTER_ORCIDS[1]}
        assert by_orcid["items"] == [ada_served]
        assert bert_served.status_code == 404 and bert_served.json() == NOT_FOUND
        assert external_orcid["items"] == []
        # The external co-author, the affiliation the payload carries, the
        # payloads themselves and the roster's e-mail address are stored, and
        # none of them is served.
        for text in texts:
            for withheld in ("Bert Example", DEMO_AFFILIATION, "raw_json", "ada.example@example.org",
                             "source_of_truth", "source_families"):
                assert withheld not in text
    finally:
        reset_demonstration(admin)


# --- paging -------------------------------------------------------------------------

@pytest.fixture
def three_publications(admin) -> Iterator[List[int]]:
    """Three canonical publications of a rule of their own, in the snapshot."""
    slug = uuid4().hex[:12]
    marker = f"Synthetic Paging Institute {slug}"
    pub_ids = []
    try:
        for n in range(3):
            doi = f"10.5555/api-paging-{slug}-{n}"
            pub_ids.append(admin.execute(
                "INSERT INTO biblio.publications (doi, title, year, source_of_truth, raw_json) "
                "VALUES (%s, %s, 2023, 'crossref', %s) RETURNING pub_id",
                (doi, f"Paging title {slug} {n}", Jsonb({"crossref": {"affiliation": marker}})),
            ).fetchone()["pub_id"])
        admin.execute("INSERT INTO app.institution_attribution_rules (rule_kind, pattern) VALUES ('affiliation', %s)",
                      (marker,))
        admin.execute("SELECT biblio.recompute_institution_attribution()")
        refresh_snapshots(admin)
        yield pub_ids
    finally:
        admin.execute("DELETE FROM biblio.publications WHERE pub_id = ANY(%s)", (pub_ids,))
        admin.execute("DELETE FROM app.institution_attribution_rules WHERE pattern = %s", (marker,))
        admin.execute("SELECT biblio.recompute_institution_attribution()")
        refresh_snapshots(admin)


def test_pages_cover_the_snapshot_in_id_order(admin, service_settings, three_publications) -> None:
    expected = snapshot_ids(admin)
    assert set(three_publications) <= set(expected)
    with serving(service_settings()) as (app, _):
        for limit in (1, 2, 100):
            assert ids(all_pages(app, "/v1/publications", limit)) == expected
        before_first = ok(app, f"/v1/publications?limit=2&after={three_publications[0] - 1}")
    assert ids(before_first["items"]) == three_publications[:2]
    assert before_first["next_after"] == three_publications[1]


def test_a_page_after_the_last_item_is_empty(admin, service_settings, three_publications) -> None:
    last = snapshot_ids(admin)[-1]
    with serving(service_settings()) as (app, _):
        for target in (f"/v1/publications?after={last}", f"/v1/publications?after={MAX_ID}",
                       f"/v1/people?after={MAX_ID}", f"/v1/publications?person={MAX_ID}"):
            assert ok(app, target) == {"items": [], "limit": 25, "next_after": None}
        for target in (f"/v1/publications/{MAX_ID}", f"/v1/people/{MAX_ID}"):
            response = get(app, target)
            assert response.status_code == 404 and response.json() == NOT_FOUND


# --- the synthetic dataset -------------------------------------------------------------

@pytest.fixture
def dataset(admin) -> Iterator[Dataset]:
    """test_api_v1_snapshots_integration.py's dataset, committed, so that the
    service's own sessions see it; deleted again afterwards."""
    d = None
    try:
        d = Dataset(admin)
        yield d
    finally:
        if d is not None:
            people = [d.zed, d.ada, d.cleo, d.bert, d.twin_1, d.twin_2, d.stale]
            admin.execute("DELETE FROM biblio.publications WHERE pub_id = ANY(%s)", (d.pub_ids,))
            admin.execute("DELETE FROM app.people WHERE person_id = ANY(%s)", (people,))
            admin.execute("DELETE FROM app.institution_attribution_rules WHERE pattern = %s", (d.marker,))
            admin.execute("SELECT biblio.recompute_institution_attribution()")
            refresh_snapshots(admin)


def test_each_route_serves_the_dataset_as_its_snapshots_hold_it(admin, dataset, service_settings) -> None:
    d = dataset
    duplicate_kept = d.canonical[d.duplicates[0]]
    [duplicate_merged] = [pub_id for pub_id in d.duplicates if pub_id != duplicate_kept]
    first_orcid = admin.execute("SELECT orcid FROM app.identities_orcid WHERE person_id = %s "
                                "ORDER BY created_at LIMIT 1", (d.ada,)).fetchone()["orcid"]
    with serving(service_settings()) as (app, _):
        main = ok(app, f"/v1/publications/{d.main}")
        tokens = ok(app, f"/v1/publications/{d.tokens}")
        kept = ok(app, f"/v1/publications/{duplicate_kept}")
        twins = ok(app, f"/v1/publications/{d.twins}")
        stale = ok(app, f"/v1/publications/{d.stale_pub}")
        unsourced = ok(app, f"/v1/publications/{d.unsourced}")
        merged = get(app, f"/v1/publications/{duplicate_merged}")
        people = {person_id: get(app, f"/v1/people/{person_id}") for person_id in
                  (d.ada, d.zed, d.twin_1, d.twin_2, d.bert, d.stale)}
        by_first_orcid = ok(app, f"/v1/people?orcid={first_orcid}")
        by_later_orcid = ok(app, "/v1/people?orcid=0000-0000-0000-0002")
        document = get(app, "/v1/openapi.json")

    assert main == {
        "id": d.main, "doi": f"10.5555/snapshots-{d.slug}-main", "title": d.title("main"), "year": 2024,
        "venue": "Journal of Synthetic Metadata",
        "internal_authors": [d.entry(d.ada), d.entry(d.zed)],
        "sources": [
            {"source": "crossref", "fetched_at": "2026-01-02T03:04:05+00:00", "transform_version": "people_pubs/1.15.0"},
            {"source": "orcid", "fetched_at": "2025-12-01T00:00:00+00:00", "transform_version": "people_pubs/1.14.0"},
        ],
        "field_provenance": {"title": {"source": "crossref"}, "year": {"source": "orcid"},
                             "venue": {"source": "crossref"}},
    }
    assert tokens == {
        "id": d.tokens, "doi": None, "title": d.title("tokens"), "year": None, "venue": None,
        "internal_authors": [],
        "sources": [
            {"source": "crossref", "fetched_at": "2026-03-01T00:00:00+00:00", "transform_version": "people_pubs/1.15.0"},
            {"source": "datacite", "fetched_at": None, "transform_version": None},
            {"source": "manual", "fetched_at": "2026-02-01T00:00:00+00:00", "transform_version": "people_pubs/1.14.0"},
        ],
        # The recorded title is no longer the one served.
        "field_provenance": {"title": None, "year": None, "venue": None},
    }
    # A duplicate group is served once, under its kept id, with the internal
    # authors of both members; the merged id is not found.
    assert kept["internal_authors"] == [d.entry(d.ada), d.entry(d.cleo)]
    assert merged.status_code == 404 and merged.json() == NOT_FOUND
    assert twins["internal_authors"] == sorted([d.entry(d.twin_1), d.entry(d.twin_2)],
                                               key=lambda entry: entry["person_id"])
    assert stale["internal_authors"] == [] and unsourced["sources"] == []
    # Internal people only; the iD served is the one recorded first, and the
    # filter finds a person by any iD they hold.
    assert people[d.ada].json() == {"id": d.ada, "display_name": d.name(d.ada), "orcid": first_orcid}
    assert people[d.zed].json() == {"id": d.zed, "display_name": d.name(d.zed), "orcid": None}
    assert people[d.twin_1].json()["display_name"] == people[d.twin_2].json()["display_name"]
    for person_id in (d.bert, d.stale):
        assert people[person_id].status_code == 404 and people[person_id].json() == NOT_FOUND
    assert by_first_orcid["items"] == by_later_orcid["items"] == [people[d.ada].json()]
    assert document.status_code == 200 and document.content == openapi_document()


def test_paging_each_filtered_list_visits_each_match_once(admin, dataset, service_settings) -> None:
    d = dataset
    rows = admin.execute("SELECT pub_id, doi, year, source_families FROM biblio.api_v1_publications "
                         "ORDER BY pub_id").fetchall()

    authored = {person_id: {row["pub_id"] for row in admin.execute(
        "SELECT pub_id FROM biblio.api_v1_publication_people WHERE person_id = %s", (person_id,)).fetchall()}
        for person_id in (d.ada, d.twin_2, d.bert, d.stale)}
    assert authored[d.bert] == authored[d.stale] == set(), "external and stale-flagged people author nothing"

    main_doi = f"10.5555/snapshots-{d.slug}-main"
    cases: Dict[str, Callable[[Dict[str, Any]], bool]] = {
        "year_from=2022&year_to=2024": lambda r: r["year"] is not None and 2022 <= r["year"] <= 2024,
        "year_from=2023": lambda r: r["year"] is not None and r["year"] >= 2023,
        "year_to=2021": lambda r: r["year"] is not None and r["year"] <= 2021,
        f"doi={main_doi.upper()}": lambda r: r["doi"] == main_doi,
        f"person={d.ada}": lambda r: r["pub_id"] in authored[d.ada],
        f"person={d.twin_2}": lambda r: r["pub_id"] in authored[d.twin_2],
        f"person={d.bert}": lambda r: False,
        f"person={d.stale}": lambda r: False,
        "source=datacite": lambda r: "datacite" in r["source_families"],
        "source=manual": lambda r: "manual" in r["source_families"],
        "source=orcid&year_from=2023": lambda r: "orcid" in r["source_families"] and (r["year"] or 0) >= 2023,
        f"source=orcid&person={d.ada}&year_to=2024&year_from=2023":
            lambda r: "orcid" in r["source_families"] and r["pub_id"] in authored[d.ada] and r["year"] in (2023, 2024),
        "source=no_such_family": lambda r: False,
    }
    with serving(service_settings()) as (app, _):
        for query, keep in cases.items():
            expected = [row["pub_id"] for row in rows if keep(row)]
            for limit in (1, 2, 100):
                served = all_pages(app, f"/v1/publications?{query}", limit)
                assert ids(served) == expected, (query, limit)
        people = all_pages(app, "/v1/people", 1)
    assert ids(people) == snapshot_ids(admin, "biblio.api_v1_people", "person_id")
    # The cases reach the dataset: each of these finds what it was written for.
    assert d.main in [row["pub_id"] for row in rows if cases[f"doi={main_doi.upper()}"](row)]
    assert {d.main, d.canonical[d.duplicates[0]]} <= authored[d.ada]
    assert d.tokens in [row["pub_id"] for row in rows if cases["source=datacite"](row)]


def test_coverage_is_the_source_coverage_report_of_the_served_list(admin, dataset, service_settings) -> None:
    refresh_snapshots(admin)
    rows = admin.execute(source_coverage_report._COVERAGE_SQL).fetchall()
    report = dict(source_coverage_report.summarize_coverage(source_coverage_report.build_coverage_rows(rows)))
    with serving(service_settings()) as (app, _):
        coverage = ok(app, "/v1/coverage")
    family, breadth = "publications_with_family=", "publications_with_n_families="
    assert coverage == {
        "publications": report["total_canonical_publications"],
        "single_source_publications": report["single_source_publications"],
        "by_source": [{"source": metric[len(family):], "publications": value}
                      for metric, value in sorted(report.items()) if metric.startswith(family)],
        "by_number_of_sources": sorted(({"sources": int(metric[len(breadth):]), "publications": value}
                                        for metric, value in report.items() if metric.startswith(breadth)),
                                       key=lambda entry: entry["sources"]),
    }
    # The dataset's families and breadths are among them.
    assert {"datacite", "manual"} <= {entry["source"] for entry in coverage["by_source"]}
    assert {0, 3} <= {entry["sources"] for entry in coverage["by_number_of_sources"]}


# --- sessions, outages and readiness ----------------------------------------------------

def test_the_sessions_run_as_app_readonly_with_custom_plans_and_cannot_write(service_settings) -> None:
    with serving(service_settings()) as (_, source):
        with source.pool.connection() as conn:
            session = conn.execute(
                "SELECT current_user AS role, current_setting('transaction_read_only') AS read_only, "
                "current_setting('statement_timeout') AS timeout, current_setting('application_name') AS name, "
                "current_setting('plan_cache_mode') AS plans"
            ).fetchone()
            assert session == {"role": "app_readonly", "read_only": "on", "timeout": "3s", "name": "people-pubs-api",
                               "plans": "force_custom_plan"}
            with pytest.raises((errors.ReadOnlySqlTransaction, errors.InsufficientPrivilege)):
                conn.execute("INSERT INTO biblio.publications (doi, title) VALUES ('10.5555/api-write', 'x')")


def test_a_session_of_a_role_that_could_write_is_read_only_all_the_same(admin, service_settings) -> None:
    # Misconfigured on purpose: no role option, so the session is the superuser's.
    with serving(service_settings(role=None)) as (app, source):
        assert get(app, "/readyz").status_code == 200
        with source.pool.connection() as conn:
            with pytest.raises(errors.ReadOnlySqlTransaction):
                conn.execute("INSERT INTO biblio.publications (doi, title) VALUES ('10.5555/api-write', 'x')")
            with pytest.raises(errors.ReadOnlySqlTransaction):
                conn.execute("CREATE TABLE biblio.api_write_probe (probe int)")
    assert admin.execute("SELECT count(*) AS n FROM biblio.publications WHERE doi = '10.5555/api-write'"
                         ).fetchone()["n"] == 0


ROUTES = ("/v1/publications", "/v1/publications?person=1&source=crossref", "/v1/publications/1", "/v1/people",
          "/v1/people/1", "/v1/coverage")


def test_a_database_that_cannot_be_reached_is_reported_within_the_wait(service_settings) -> None:
    absent = f"people_db_absent_{uuid4().hex[:8]}"
    with serving(service_settings(wait=1.0, dbname=absent)) as (app, _):
        started = time.monotonic()
        ready = get(app, "/readyz")
        assert time.monotonic() - started < 5
        pages = [get(app, target) for target in ROUTES]
    assert ready.status_code == 503
    assert ready.json() == {"status": "not_ready", "reason": "database_unavailable"}
    for page in pages:
        assert page.status_code == 503 and page.json()["error"]["code"] == "database_unavailable"
    for text in [ready.text, *(page.text for page in pages)]:
        assert absent not in text and "FATAL" not in text and "127.0.0.1" not in text


def test_a_schema_record_the_role_cannot_read_is_reported(service_settings) -> None:
    # maintenance has no USAGE on pubdex.
    with serving(service_settings(role="maintenance")) as (app, _):
        ready = get(app, "/readyz")
        pages = [get(app, target) for target in ROUTES]
    assert ready.status_code == 503
    assert ready.json()["reason"] == "schema_not_supported"
    assert "schema version unreadable" in ready.json()["message"]
    for page in pages:
        assert page.status_code == 503 and page.json()["error"]["code"] == "schema_not_supported"
        assert page.json()["error"]["message"] == ready.json()["message"]
        assert "permission" not in page.text and "biblio" not in page.text


@pytest.mark.parametrize("snapshot", sorted(READERS))
def test_a_missing_unreadable_or_unpopulated_snapshot_is_not_ready_until_it_is_repaired(admin, service_settings,
                                                                                    snapshot: str) -> None:
    name = f"biblio.{snapshot}"
    column, column_readers = UNSERVED_COLUMN[snapshot]
    snapshot_readers, other = READERS[snapshot]
    breakages = {
        "missing": (f"ALTER MATERIALIZED VIEW {name} RENAME TO {snapshot}_hidden",
                    f"ALTER MATERIALIZED VIEW biblio.{snapshot}_hidden RENAME TO {snapshot}", snapshot_readers),
        "missing column": (f"ALTER MATERIALIZED VIEW {name} RENAME COLUMN {column} TO {column}_hidden",
                           f"ALTER MATERIALIZED VIEW {name} RENAME COLUMN {column}_hidden TO {column}",
                           column_readers),
        "unreadable": (f"REVOKE SELECT ON {name} FROM app_readonly", f"GRANT SELECT ON {name} TO app_readonly",
                       snapshot_readers),
        "unpopulated": (f"REFRESH MATERIALIZED VIEW {name} WITH NO DATA", f"REFRESH MATERIALIZED VIEW {name}",
                        snapshot_readers),
    }
    with serving(service_settings()) as (app, _):
        assert ok(app, "/readyz") == {"status": "ready"}
        for what, (breaking, repairing, readers) in breakages.items():
            admin.execute(breaking)
            try:
                assert get(app, "/readyz").json() == {"status": "not_ready", "reason": "read_surface_unavailable"}, what
                for target in readers:
                    response = get(app, target)
                    assert response.status_code == 503, (what, target)
                    assert response.json() == {"error": {
                        "code": "read_surface_unavailable",
                        "message": "the data is not available; try again later"}}, (what, target)
                    assert snapshot not in response.text and column not in response.text
                # The routes that do not read it still answer.
                assert get(app, other).status_code == 200, (what, other)
            finally:
                admin.execute(repairing)
            assert ok(app, "/readyz") == {"status": "ready"}, what


def _service_backends(conn: psycopg.Connection, name: str) -> List[int]:
    return [row["pid"] for row in conn.execute(
        "SELECT pid FROM pg_stat_activity WHERE application_name = %s ORDER BY pid", (name,)).fetchall()]


def test_connections_the_server_drops_are_replaced_without_a_failed_request(admin, service_settings) -> None:
    name = f"people-pubs-api-test-{uuid4().hex[:8]}"
    with serving(service_settings(wait=5.0, application_name=name)) as (app, _):
        assert get(app, "/readyz").status_code == 200
        dropped = _service_backends(admin, name)
        assert dropped, "the pool keeps its connection"
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s", (name,))
        assert get(app, "/readyz").json() == {"status": "ready"}
        assert get(app, "/v1/publications?limit=1").status_code == 200
        replaced = _service_backends(admin, name)
    assert replaced and not set(replaced) & set(dropped)


def test_readiness_fails_while_the_database_refuses_connections_and_recovers(service_settings) -> None:
    name = f"people-pubs-api-test-{uuid4().hex[:8]}"
    target = conninfo_to_dict(_dsn())
    database = sql.Identifier(target.get("dbname") or "people_db")
    # PostgreSQL refuses to close the database it is connected to, so this
    # connection goes to the server's maintenance database; it stays open
    # while new connections to the tested database, the superuser's
    # included, are refused.
    with psycopg.connect(make_conninfo("", **{**target, "dbname": "postgres"}), row_factory=dict_row,
                         autocommit=True) as server_admin:
        with serving(service_settings(wait=1.0, application_name=name)) as (app, _):
            assert get(app, "/readyz").status_code == 200
            try:
                server_admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(database))
                server_admin.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s", (name,))
                started = time.monotonic()
                refused = get(app, "/readyz")
                assert time.monotonic() - started < 5
                assert refused.status_code == 503
                assert refused.json() == {"status": "not_ready", "reason": "database_unavailable"}
            finally:
                server_admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(database))
            deadline = time.monotonic() + 30
            while get(app, "/readyz").status_code != 200:
                assert time.monotonic() < deadline, "readiness did not recover once connections were allowed again"
                time.sleep(0.5)
            assert get(app, "/v1/publications?limit=1").status_code == 200
