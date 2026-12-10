"""Disposable-DB proof of the title-matched repair on synthetic damaged rows.

The Crossref backfill's title fallback can adopt another paper's metadata.
These tests make such damage the way it arises, through the backfill itself
with --title-fallback, and check that repair_title_matched_backfill lists it,
rehearses its repair by running it and rolling it back, repairs it with
--apply (payload gone, title restored with its provider as its field
provenance, year and venue keeping theirs, DOI kept), and then lists nothing. A
row whose source_of_truth is `crossref` alone fails the rehearsal as it would
fail --apply. A payload found through a followed DOI alias carries another
DOI too, and is listed.

Crossref is an in-process stand-in; no network. Titles and DOIs are invented.
"""
from __future__ import annotations

import logging
import os
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from people_pubs.db.publications import upsert_publication
from people_pubs.sync import crossref_backfill, repair_title_matched_backfill as repair

pytestmark = pytest.mark.integration

OWN_TITLE = "Nest choice in Tundra-Steppe voles"
OTHER_TITLE = "The swarm is a single learning agent"
ALIAS_TITLE = "Schooling rules of a synthetic minnow"


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _connect() -> psycopg.Connection:
    return psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True)


#: The source of each field, served only while the recorded value equals the
#: stored one (schema change 0007).
SERVED_SOURCES = ", ".join(
    f"CASE WHEN field_provenance->'{f}'->'value' = to_jsonb({f}) "
    f"THEN field_provenance->'{f}'->>'source' END AS {f}_source"
    for f in ("title", "year", "venue")
)


def _row(pub_id: int) -> dict:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT doi, title, source_of_truth, raw_json, source_provenance, field_provenance, "
            + SERVED_SOURCES + " FROM biblio.publications WHERE pub_id = %s",
            (pub_id,),
        )
        row = cur.fetchone()
    row["served"] = {f: row.pop(f"{f}_source") for f in ("title", "year", "venue")}
    return row


def _listed(pub_ids: list[int]) -> dict:
    with _connect() as conn:
        return {r["pub_id"]: r for r in repair.find_affected(conn) if r["pub_id"] in pub_ids}


class _FakeCrossrefHTTP:
    """No record for any DOI but the alias, which resolves to its primary
    record; the title search finds the other paper."""

    alias: str = ""
    primary: str = ""
    other_doi: str = ""

    def __init__(self, *args, **kwargs):
        pass

    def get_work(self, doi: str):
        if doi == type(self).alias:
            return {"DOI": type(self).primary, "title": [ALIAS_TITLE], "container-title": ["Synthetic Letters"]}
        return None

    def search_best_by_title(self, title, year):
        return {"DOI": type(self).other_doi, "title": [OTHER_TITLE], "container-title": ["Other Journal"],
                "issued": {"date-parts": [[2019]]}}

    def close(self) -> None:
        return None


def _backfill(dsn: str, pub_ids: list[int], *, title_fallback: bool) -> None:
    crossref_backfill.run_crossref_backfill(
        dsn=dsn, mailto=None, max_n=10, only_pub_ids=pub_ids, merge_mode="doi",
        sleep_s=0.0, dry_run=False, force=True, refresh_authorships=False,
        source_token="crossref", include_department=False, title_fallback=title_fallback,
    )


def _fake_crossref(monkeypatch, slug: str) -> None:
    _FakeCrossrefHTTP.alias = f"10.5555/repair-alias-{slug}"
    _FakeCrossrefHTTP.primary = f"10.5555/repair-primary-{slug}"
    _FakeCrossrefHTTP.other_doi = f"10.5555/repair-other-{slug}"
    monkeypatch.setattr(crossref_backfill, "CrossrefHTTP", _FakeCrossrefHTTP)


def test_a_title_matched_row_is_reported_rehearsed_repaired_and_then_gone(monkeypatch, caplog) -> None:
    slug = uuid4().hex[:12]
    dsn = _dsn()
    own_doi = f"10.5555/repair-own-{slug}"
    sole_doi = f"10.5555/repair-sole-{slug}"
    dois = [own_doi, sole_doi]
    _fake_crossref(monkeypatch, slug)
    caplog.set_level(logging.INFO, logger=repair.LOGGER.name)

    with _connect() as conn:
        damaged = int(upsert_publication(conn, {
            "doi": own_doi, "title": OWN_TITLE, "year": 2024,
            "raw_orcid_json": {"title": {"title": {"value": OWN_TITLE}}},
        }))
        # Damaged the same way, but crossref is its only source_of_truth token.
        sole = int(upsert_publication(conn, {
            "doi": sole_doi, "title": OTHER_TITLE, "year": 2019,
            "raw_openalex_json": {"display_name": OWN_TITLE},
            "source_of_truth": "openalex",
        }))
        conn.execute(
            "UPDATE biblio.publications SET source_of_truth = 'crossref', "
            "raw_json = raw_json || %s WHERE pub_id = %s",
            (Jsonb({"crossref": {"DOI": _FakeCrossrefHTTP.other_doi, "title": [OTHER_TITLE]}}), sole),
        )
    ids = [damaged, sole]
    only = ",".join(map(str, ids))
    try:
        _backfill(dsn, [damaged], title_fallback=True)
        hit = _row(damaged)
        assert hit["title"] == OTHER_TITLE, "the fallback adopted the other paper's title"
        assert hit["doi"] == own_doi
        # Crossref supplied all three, from the wrong record.
        assert hit["served"] == {"title": "crossref", "year": "crossref", "venue": "crossref"}

        listed = _listed(ids)
        assert set(listed) == {damaged, sole}
        assert listed[damaged]["verdict"] == "likely_wrong"
        assert listed[sole]["verdict"] == "likely_wrong"

        # Report: nothing changes.
        repair.main(["--dsn", dsn, "--only-pub-id", only])
        assert "report only" in caplog.text
        before = {pid: _row(pid) for pid in ids}

        # The rehearsal runs the repair: the row whose only token is crossref
        # fails it as it would fail --apply, and nothing changes.
        with pytest.raises(psycopg.errors.NotNullViolation):
            repair.main(["--dsn", dsn, "--repair", "--only-pub-id", only])
        assert {pid: _row(pid) for pid in ids} == before

        # Without that row the rehearsal completes, then rolls back.
        caplog.clear()
        repair.main(["--dsn", dsn, "--repair", "--only-pub-id", str(damaged)])
        assert "rehearsal only; nothing written" in caplog.text
        assert {pid: _row(pid) for pid in ids} == before

        # Repair.
        caplog.clear()
        repair.main(["--dsn", dsn, "--repair", "--apply", "--only-pub-id", str(damaged)])
        assert repair.REFRESH_COMMAND in caplog.text
        fixed = _row(damaged)
        assert fixed["title"] == OWN_TITLE and fixed["doi"] == own_doi
        # The restored title is ORCID's; year and venue are not touched.
        assert fixed["served"] == {"title": "orcid", "year": "crossref", "venue": "crossref"}
        assert "crossref" not in fixed["raw_json"] and "orcid" in fixed["raw_json"]
        assert "crossref" not in fixed["source_of_truth"].split("+")
        # The backfill's timestamp and the provenance entries stay.
        assert "crossref_backfill" in fixed["raw_json"]
        assert "crossref" in (fixed["source_provenance"] or {})

        assert set(_listed(ids)) == {sole}

        # Without the fallback the backfill adopts nothing again.
        _backfill(dsn, [damaged], title_fallback=False)
        assert _row(damaged)["title"] == OWN_TITLE
    finally:
        with _connect() as conn:
            conn.execute("DELETE FROM biblio.publications WHERE doi = ANY(%s)", (dois,))


def test_an_alias_redirected_payload_is_listed(monkeypatch) -> None:
    """The followed alias stores the primary record, whose DOI differs from
    the row's own; the listing cannot tell it from a title match. Its title
    agrees, so the repair's default threshold leaves it."""
    slug = uuid4().hex[:12]
    dsn = _dsn()
    _fake_crossref(monkeypatch, slug)
    alias_doi = _FakeCrossrefHTTP.alias

    with _connect() as conn:
        aliased = int(upsert_publication(conn, {
            "doi": alias_doi, "title": ALIAS_TITLE, "year": 2024,
            "raw_orcid_json": {"title": {"title": {"value": ALIAS_TITLE}}},
        }))
    try:
        _backfill(dsn, [aliased], title_fallback=False)
        stored = _row(aliased)
        assert stored["doi"] == alias_doi, "the row keeps its own DOI"
        assert stored["raw_json"]["crossref"]["DOI"] == _FakeCrossrefHTTP.primary

        listed = _listed([aliased])
        assert set(listed) == {aliased}
        assert listed[aliased]["adopted_doi"] == _FakeCrossrefHTTP.primary
        assert listed[aliased]["verdict"] == "likely_correct"
    finally:
        with _connect() as conn:
            conn.execute("DELETE FROM biblio.publications WHERE doi = %s", (alias_doi,))
