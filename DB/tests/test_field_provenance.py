"""Field provenance of title, year and venue, offline.

biblio.publications.field_provenance (schema change 0007) records, per field,
the source family that wrote the value together with that value. These tests
cover the rules every writer shares -- an entry only for a value the source
supplied, never for one kept from the stored row or passed back as a
fallback; the source served only while the recorded value still matches --
and each writer: the upsert and its callers, the backfills' in-place update
and their DOI merges, the duplicate merge and the repair of title-matched
backfills. tests/integration/test_field_provenance_integration.py runs the
same writers through the real SQL.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from people_pubs.db.publications import (
    PROVENANCE_FIELDS,
    _prepare_publication_row,
    field_provenance_patch,
    field_source,
    holding_field_provenance,
    merge_field_provenance,
    upsert_publication,
)
from people_pubs.orcidkit import works_summary_records
from people_pubs.sync import crossref_backfill as cb
from people_pubs.sync import datacite_backfill, dblp_backfill, openalex_backfill, semantic_scholar_backfill
from people_pubs.sync import merge_publication_duplicates as dedup
from people_pubs.sync.manual_csv_dois import _best_title, _best_venue, _field_sources
from people_pubs.sync.orcid_works import _build_publication_dict
from people_pubs.sync.scaffold import BackfillStats

#: The real update, kept before any test replaces the backfills' reference.
UPDATE_IN_PLACE = cb.update_publication_in_place
SYNC = Path(__file__).resolve().parents[1] / "people_pubs" / "sync"
GOLDEN = Path(__file__).parent / "fixtures" / "golden"
DOI = "10.5555/provenance-0001"


def _golden(name: str) -> Any:
    return json.loads((GOLDEN / name).read_text(encoding="utf-8"))


def apply(stored: Optional[Dict[str, Any]], patch: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the writers' SQL does with a patch: COALESCE(stored, '{}') || patch,
    and the stored column unchanged when there is none."""
    if not patch:
        return stored
    return {**(stored or {}), **patch}


def served(stored: Optional[Dict[str, Any]], row: Dict[str, Any]) -> Dict[str, Optional[str]]:
    return {f: field_source(stored, f, row.get(f)) for f in PROVENANCE_FIELDS}


# ---------------------------------------------------------------------------
# The shared rules
# ---------------------------------------------------------------------------


def test_a_patch_records_each_supplied_value_with_its_source() -> None:
    patch = field_provenance_patch(
        {"title": "A title", "year": 2024, "venue": "A venue"},
        {"title": "crossref", "year": "orcid", "venue": "manual"},
    )
    assert patch == {
        "title": {"source": "crossref", "value": "A title"},
        "year": {"source": "orcid", "value": 2024},
        "venue": {"source": "manual", "value": "A venue"},
    }


@pytest.mark.parametrize("supplied", [
    {"title": ""}, {"title": None}, {"venue": ""}, {"year": None}, {"year": "2024"}, {"year": True}, {"year": 2024.0},
], ids=["empty-title", "no-title", "empty-venue", "no-year", "text-year", "bool-year", "float-year"])
def test_an_empty_value_or_one_the_column_does_not_hold_gets_no_entry(supplied) -> None:
    assert field_provenance_patch(supplied, {f: "crossref" for f in PROVENANCE_FIELDS}) == {}


def test_a_field_without_a_source_gets_no_entry() -> None:
    patch = field_provenance_patch({"title": "T", "year": 2020}, {"title": None, "year": "dblp"})
    assert patch == {"year": {"source": "dblp", "value": 2020}}


@pytest.mark.parametrize("source", ["unknown", "", "crossref-funding", "elsewhere", 7])
def test_only_source_families_are_recorded(source) -> None:
    with pytest.raises(ValueError):
        field_provenance_patch({"title": "T"}, {"title": source})


def test_only_title_year_and_venue_are_recorded() -> None:
    with pytest.raises(ValueError):
        field_provenance_patch({"doi": "10.5555/x"}, {"doi": "crossref"})


def test_the_source_is_served_only_while_the_recorded_value_matches() -> None:
    stored = {"title": {"source": "crossref", "value": "T"}, "year": {"source": "orcid", "value": 2024}}
    assert field_source(stored, "title", "T") == "crossref"
    assert field_source(stored, "title", "Changed") is None
    assert field_source(stored, "year", 2024) == "orcid"
    assert field_source(stored, "year", 2025) is None
    assert field_source(stored, "venue", "V") is None, "no entry"
    assert field_source(None, "title", "T") is None, "nothing recorded"
    assert field_source(stored, "title", None) is None
    assert field_source({"year": {"source": "orcid", "value": True}}, "year", 1) is None


def test_a_write_without_provenance_leaves_the_changed_field_unknown_and_the_others_known() -> None:
    """The rollback case: a release that does not record provenance changes a value."""
    stored = {
        "title": {"source": "crossref", "value": "T"},
        "year": {"source": "crossref", "value": 2024},
        "venue": {"source": "crossref", "value": "V"},
    }
    after = {"title": "Changed by hand", "year": 2024, "venue": "V"}
    assert served(stored, after) == {"title": None, "year": "crossref", "venue": "crossref"}


def test_holding_entries_are_those_that_match_the_values() -> None:
    loser = {"year": {"source": "dblp", "value": 2019}, "venue": {"source": "dblp", "value": "Old"}}
    assert holding_field_provenance(loser, {"year": 2019, "venue": "New"}) == {
        "year": {"source": "dblp", "value": 2019}}
    assert holding_field_provenance(None, {"year": 2019}) == {}


def test_a_merge_keeps_the_winners_entries_and_takes_the_losers_for_its_values() -> None:
    winner = {"title": {"source": "crossref", "value": "T"}, "venue": {"source": "crossref", "value": "Stale"}}
    loser = {"year": {"source": "orcid", "value": 2020}, "venue": {"source": "dblp", "value": "V"}}
    merged = merge_field_provenance(winner, loser, {"year": 2020, "venue": "V"})
    assert merged == {
        "title": {"source": "crossref", "value": "T"},
        "year": {"source": "orcid", "value": 2020},
        "venue": {"source": "dblp", "value": "V"},
    }
    # A loser's entry that no longer holds is not carried, and the winner's
    # entry for that field goes: the value is not the winner's.
    assert merge_field_provenance(winner, {"venue": {"source": "dblp", "value": "Old"}}, {"venue": "V"}) == {
        "title": {"source": "crossref", "value": "T"}}
    # Nothing taken from the loser: the winner's column as it is.
    assert merge_field_provenance(winner, loser, {}) is winner
    assert merge_field_provenance(None, loser, {}) is None
    assert merge_field_provenance(None, None, {"year": 2020}) is None


# ---------------------------------------------------------------------------
# W1: the upsert
# ---------------------------------------------------------------------------


def _row(pub: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return _prepare_publication_row({"doi": DOI, **pub}, existing)


EXISTING = {
    "title": "Stored title", "year": 2020, "venue": "Stored venue", "source_of_truth": "crossref",
    "raw_json": {"crossref": {"DOI": DOI}}, "is_preprint": False,
}
STORED_PROV = {
    "title": {"source": "crossref", "value": "Stored title"},
    "year": {"source": "crossref", "value": 2020},
    "venue": {"source": "crossref", "value": "Stored venue"},
}


def test_upsert_of_a_new_record_records_every_supplied_field() -> None:
    row = _row({"title": "  New title  ", "year": 2024, "venue": "V", "field_source": "datacite"})
    assert row["field_provenance"] == {
        "title": {"source": "datacite", "value": "New title"},
        "year": {"source": "datacite", "value": 2024},
        "venue": {"source": "datacite", "value": "V"},
    }
    assert served(row["field_provenance"], row) == {f: "datacite" for f in PROVENANCE_FIELDS}


def test_upsert_that_changes_a_field_records_the_new_source_and_leaves_the_others() -> None:
    row = _row({"title": "Corrected title", "field_source": "semantic"}, EXISTING)
    assert row["field_provenance"] == {"title": {"source": "semantic", "value": "Corrected title"}}
    after = apply(STORED_PROV, row["field_provenance"])
    assert served(after, row) == {"title": "semantic", "year": "crossref", "venue": "crossref"}


def test_upsert_of_the_same_value_records_the_source_of_that_write() -> None:
    row = _row({"title": "Stored title", "field_source": "dblp"}, {**EXISTING})
    assert served(apply(None, row["field_provenance"]), row)["title"] == "dblp"


@pytest.mark.parametrize("incoming", [
    {"title": "", "venue": "", "year": None},
    {"title": "   ", "venue": None},
    {},
], ids=["empty", "blank", "absent"])
def test_upsert_records_nothing_for_values_filled_from_the_stored_row(incoming) -> None:
    row = _row({**incoming, "field_source": "crossref"}, EXISTING)
    assert (row["title"], row["year"], row["venue"]) == ("Stored title", 2020, "Stored venue")
    assert row["field_provenance"] is None
    assert apply(STORED_PROV, row["field_provenance"]) == STORED_PROV


def test_upsert_records_journal_name_as_the_venue() -> None:
    row = _row({"journal_name": "Journal of Synthetic Metadata", "field_source": "crossref"})
    assert row["field_provenance"] == {"venue": {"source": "crossref", "value": "Journal of Synthetic Metadata"}}


def test_upsert_takes_per_field_sources_over_the_call_family() -> None:
    row = _row({"title": "T", "year": 2021, "venue": "V", "field_source": "crossref",
                "field_sources": {"year": "orcid", "venue": None}})
    assert row["field_provenance"] == {
        "title": {"source": "crossref", "value": "T"},
        "year": {"source": "orcid", "value": 2021},
    }


def test_upsert_without_a_source_records_nothing() -> None:
    assert _row({"title": "T", "year": 2021})["field_provenance"] is None


class _Cursor:
    def __init__(self, conn: "_Conn") -> None:
        self.conn = conn

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.executed.append((" ".join(sql.split()), params))
        self._rows = self.conn.answer(" ".join(sql.split()), params)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> List[Any]:
        return list(self._rows)


class _Conn:
    def __init__(self, answers: Optional[Dict[str, List[Any]]] = None) -> None:
        self.answers = answers or {}
        self.executed: List[Tuple[str, Any]] = []

    def cursor(self, row_factory: Any = None) -> _Cursor:
        return _Cursor(self)

    def answer(self, sql: str, params: Any) -> List[Any]:
        for prefix, rows in self.answers.items():
            if sql.startswith(prefix):
                return rows
        return [{"pub_id": 1}] if "RETURNING pub_id" in sql else []


def test_upsert_binds_the_patch_and_merges_it_over_the_stored_column() -> None:
    conn = _Conn()
    assert upsert_publication(conn, {"doi": DOI, "title": "T", "year": 2024, "field_source": "crossref"}) == 1
    sql, params = conn.executed[-1]
    assert params["field_provenance"].obj == {
        "title": {"source": "crossref", "value": "T"}, "year": {"source": "crossref", "value": 2024}}
    assert ("field_provenance = CASE WHEN EXCLUDED.field_provenance IS NULL THEN biblio.publications.field_provenance "
            "ELSE COALESCE(biblio.publications.field_provenance, '{}'::jsonb) || EXCLUDED.field_provenance END") in sql


def test_upsert_refuses_an_unknown_source_instead_of_skipping_the_record() -> None:
    with pytest.raises(ValueError, match="source family"):
        upsert_publication(_Conn(), {"doi": DOI, "title": "T", "field_source": "unknown"})
    assert upsert_publication(_Conn(), {"doi": "", "title": "T", "field_source": "crossref"}) is None


#: The searches that call the upsert with one source family.
SEARCH_FAMILIES = {
    "crossref_search.py": "crossref",
    "datacite_search.py": "datacite",
    "semantic_scholar_search.py": "semantic",
    "dblp_search.py": "dblp",
    "dblp_search_people.py": "dblp",
    "openalex_search.py": "openalex",
}


@pytest.mark.parametrize("module, family", sorted(SEARCH_FAMILIES.items()))
def test_every_publication_a_search_upserts_names_its_family(module: str, family: str) -> None:
    tree = ast.parse((SYNC / module).read_text(encoding="utf-8"))
    pub_dicts = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        and any(isinstance(k, ast.Constant) and k.value == "replace_source_of_truth" for k in node.keys)
    ]
    assert pub_dicts, module
    for node in pub_dicts:
        entries = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
        assert isinstance(entries.get("field_source"), ast.Constant), f"{module}:{node.lineno}"
        assert entries["field_source"].value == family, f"{module}:{node.lineno}"


# ---------------------------------------------------------------------------
# W1f, W1g: ORCID works and the manual DOI import, per field
# ---------------------------------------------------------------------------


def _orcid_pub(cr_msg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    work = _golden("orcid_work_minimal.json")
    summary = works_summary_records({"group": [{"work-summary": [work]}]})[0]
    return _build_publication_dict(summary, cr_msg, work)


def test_orcid_works_records_crossref_for_each_field_crossref_supplied() -> None:
    row = _prepare_publication_row(_orcid_pub(_golden("crossref_work_minimal.json")))
    assert {f: e["source"] for f, e in row["field_provenance"].items()} == {
        "title": "crossref", "year": "crossref", "venue": "crossref"}


def test_orcid_works_records_orcid_for_its_own_title_and_year() -> None:
    row = _prepare_publication_row(_orcid_pub(None))
    assert row["field_provenance"] == {
        "title": {"source": "orcid", "value": "Synthetic Collective Behaviour Paper"},
        "year": {"source": "orcid", "value": 2024},
    }


def test_orcid_works_mixes_sources_where_crossref_states_only_some_fields() -> None:
    cr_msg = _golden("crossref_work_minimal.json")
    del cr_msg["title"], cr_msg["issued"]
    row = _prepare_publication_row(_orcid_pub(cr_msg))
    assert {f: e["source"] for f, e in row["field_provenance"].items()} == {
        "title": "orcid", "year": "orcid", "venue": "crossref"}


def test_the_manual_import_records_crossref_or_manual_per_field() -> None:
    cr_msg = _golden("crossref_work_minimal.json")
    assert _field_sources(cr_msg) == {"title": "crossref", "year": "crossref", "venue": "crossref"}
    assert _field_sources(None) == {"title": "manual", "year": "manual", "venue": "manual"}
    del cr_msg["container-title"], cr_msg["issued"]
    assert _field_sources(cr_msg) == {"title": "crossref", "year": "manual", "venue": "manual"}
    # The values the sources describe: Crossref's where it states them.
    assert _best_title(cr_msg, "CSV title") == "Synthetic Collective Behaviour Paper"
    assert _best_venue(cr_msg, "CSV venue") == "CSV venue"
    row = _row({"title": "CSV title", "year": 2019, "venue": "CSV venue", "field_sources": _field_sources(None)})
    assert {f: e["source"] for f, e in row["field_provenance"].items()} == {f: "manual" for f in PROVENANCE_FIELDS}


# ---------------------------------------------------------------------------
# W2: the backfills' in-place update
# ---------------------------------------------------------------------------


def _in_place(**kw: Any) -> Tuple[str, Dict[str, Any]]:
    conn = _Conn()
    args = dict(doi=None, title=None, year=None, venue=None, source_of_truth=None, raw_json_patch=None,
                is_preprint=None, dry_run=False, source="crossref", supplied_fields=())
    args.update(kw)
    UPDATE_IN_PLACE(conn, 7, **args)
    assert len(conn.executed) == 1
    return conn.executed[0]


def _patch(params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    value = params.get("field_provenance_patch")
    return value.obj if value is not None else None


def test_in_place_update_records_the_supplied_fields() -> None:
    sql, params = _in_place(title="  T  ", year=2024, venue="V", source="datacite",
                            supplied_fields={"title", "year", "venue"})
    assert "field_provenance = COALESCE(field_provenance, '{}'::jsonb) || %(field_provenance_patch)s" in sql
    assert _patch(params) == {
        "title": {"source": "datacite", "value": "T"},
        "year": {"source": "datacite", "value": 2024},
        "venue": {"source": "datacite", "value": "V"},
    }


def test_in_place_update_records_nothing_for_a_value_passed_back() -> None:
    sql, params = _in_place(title="Source title", year=2019, venue="Row venue", source="semantic",
                            supplied_fields={"title"})
    assert _patch(params) == {"title": {"source": "semantic", "value": "Source title"}}
    assert "year = %(year)s" in sql and "venue = %(venue)s" in sql


def test_in_place_update_without_a_recorded_field_leaves_the_column_alone() -> None:
    for kw in (dict(title="   ", supplied_fields={"title"}), dict(year=2019, supplied_fields=()),
               dict(title="T", source=None, supplied_fields={"title"})):
        sql, params = _in_place(**kw)
        assert "field_provenance" not in sql and "field_provenance_patch" not in params


def test_in_place_update_carries_the_entries_that_hold_for_values_taken_from_another_record() -> None:
    carried = {"year": {"source": "dblp", "value": 2019}, "venue": {"source": "dblp", "value": "Other"},
               "title": {"source": "dblp", "value": "Source title"}}
    _sql, params = _in_place(title="Source title", year=2019, venue="Row venue", source="semantic",
                             supplied_fields={"title"}, carried_provenance=carried)
    assert _patch(params) == {
        "title": {"source": "semantic", "value": "Source title"},
        "year": {"source": "dblp", "value": 2019},
    }


def test_in_place_update_refuses_an_unknown_field() -> None:
    with pytest.raises(ValueError):
        _in_place(title="T", supplied_fields={"doi"})


def test_in_place_dry_run_writes_nothing() -> None:
    conn = _Conn()
    cb.update_publication_in_place(conn, 7, doi=None, title="T", year=None, venue=None, source_of_truth=None,
                                   raw_json_patch=None, is_preprint=None, dry_run=True,
                                   source="crossref", supplied_fields={"title"})
    assert conn.executed == []


def _pub(**kw: Any) -> cb.PubRow:
    fields = dict(pub_id=12, doi=DOI, title="Row title", year=2019, venue="Row venue",
                  source_of_truth="orcid", raw_json={}, is_preprint=False)
    fields.update(kw)
    return cb.PubRow(**fields)


def _capture(monkeypatch, module) -> List[Tuple[int, Dict[str, Any]]]:
    updates: List[Tuple[int, Dict[str, Any]]] = []
    monkeypatch.setattr(module, "update_publication_in_place",
                        lambda conn, pub_id, **kw: updates.append((pub_id, kw)))
    return updates


def _recorded(kw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The patch the real update writes for the captured call."""
    return _patch(_in_place(**{k: kw[k] for k in ("title", "year", "venue", "source", "supplied_fields")},
                            carried_provenance=kw.get("carried_provenance"))[1])


class _Crossref:
    def __init__(self, msg: Dict[str, Any]) -> None:
        self.msg = msg

    def get_work(self, doi: str) -> Dict[str, Any]:
        return self.msg


def _crossref_one(conn: Any, msg: Dict[str, Any], pub: cb.PubRow, **kw: Any) -> str:
    args = dict(source_token="crossref", merge_mode="none", dry_run=True, refresh_authorships=False,
                include_department=False, stats=BackfillStats())
    args.update(kw)
    return cb.backfill_one(conn, _Crossref(msg), pub, **args)


def test_crossref_backfill_records_crossrefs_fields_and_not_the_rows_own_year(monkeypatch) -> None:
    updates = _capture(monkeypatch, cb)
    msg = _golden("crossref_work_minimal.json")
    msg["DOI"] = DOI
    assert _crossref_one(None, msg, _pub()) == "updated"
    kw = updates[0][1]
    assert kw["source"] == "crossref" and kw["supplied_fields"] == {"title", "year", "venue"}
    del msg["issued"], msg["container-title"]
    _crossref_one(None, msg, _pub())
    kw = updates[1][1]
    assert kw["year"] == 2019, "the row's own year is passed back"
    assert kw["supplied_fields"] == {"title"}
    assert _recorded(kw) == {"title": {"source": "crossref", "value": "Synthetic Collective Behaviour Paper"}}


@pytest.mark.parametrize("pub_loses", [True, False], ids=["row-loses", "row-wins"])
def test_crossref_doi_merge_carries_the_losers_entries_only_when_the_row_loses(monkeypatch, pub_loses) -> None:
    updates = _capture(monkeypatch, cb)
    other = _pub(pub_id=40, doi=DOI, source_of_truth="crossref" if pub_loses else "openalex")
    pub = _pub(doi="10.5555/provenance-alias", source_of_truth="orcid" if pub_loses else "manual")
    monkeypatch.setattr(cb, "find_pub_by_doi", lambda conn, doi: other)
    monkeypatch.setattr(cb, "_clear_publication_doi", lambda *a, **kw: None)
    monkeypatch.setattr(cb, "merge_publications", lambda conn, **kw: None)
    loaded: List[int] = []
    stored = {"year": {"source": "orcid", "value": 2019}}
    monkeypatch.setattr(cb, "load_field_provenance", lambda conn, pub_id: loaded.append(pub_id) or stored)
    msg = _golden("crossref_work_minimal.json")
    msg["DOI"] = DOI
    del msg["issued"]
    assert _crossref_one(object(), msg, pub, merge_mode="doi", dry_run=False) == "merged"
    winner_id, kw = updates[0]
    if pub_loses:
        assert winner_id == 40 and loaded == [12]
        assert kw["carried_provenance"] == stored
        assert _recorded(kw)["year"] == {"source": "orcid", "value": 2019}
    else:
        assert winner_id == 12 and loaded == []
        assert kw["carried_provenance"] is None
        assert "year" not in _recorded(kw), "the winner's own year keeps its entry"


def test_the_loser_is_not_read_in_a_dry_run() -> None:
    assert cb.loser_field_provenance(None, _pub(), _pub(pub_id=40), dry_run=True) is None
    assert cb.loser_field_provenance(None, _pub(), _pub(), dry_run=False) is None


class _Semantic:
    def __init__(self, paper: Dict[str, Any]) -> None:
        self.paper = paper

    def get_paper_by_doi(self, doi: str) -> Dict[str, Any]:
        return self.paper


class _DataCite:
    def __init__(self, entry: Dict[str, Any]) -> None:
        self.entry = entry

    def get_doi(self, doi: str) -> Dict[str, Any]:
        return self.entry


class _Dblp:
    def __init__(self, info: Dict[str, Any]) -> None:
        self.info = info

    def search_by_doi(self, doi: str) -> Dict[str, Any]:
        return self.info


def _fallback_backfill(module, family: str, without_venue: bool, monkeypatch):
    common = dict(merge_mode="none", source_token=family, rewrite_sot=None, dry_run=True,
                  refresh_authorships=False, include_department=False, stats=BackfillStats())
    provider = dict(force=False, search_count=5, debug_json=False, debug_json_max_chars=100)
    if module is semantic_scholar_backfill:
        client, args = _Semantic(_golden("semantic_scholar_paper_minimal.json")), {**common, **provider}
        venue_reader = "semantic_venue"
    elif module is datacite_backfill:
        client, args = _DataCite(_golden("datacite_work_minimal.json")), {**common, **provider}
        venue_reader = "datacite_venue"
    else:
        client, args = _Dblp(_golden("dblp_hit_minimal.json")["info"]), {**common, "title_fallback": False}
        venue_reader = "_info_venue"
    if without_venue:
        monkeypatch.setattr(module, venue_reader, lambda *a, **kw: None)
    module.backfill_one(None, client, _pub(), **args)


@pytest.mark.parametrize("module, family", [
    (semantic_scholar_backfill, "semantic"), (datacite_backfill, "datacite"), (dblp_backfill, "dblp"),
], ids=["semantic", "datacite", "dblp"])
def test_a_backfill_records_its_own_values_and_not_the_row_value_it_passes_back(monkeypatch, module, family) -> None:
    updates = _capture(monkeypatch, module)
    _fallback_backfill(module, family, False, monkeypatch)
    _fallback_backfill(module, family, True, monkeypatch)
    full, partial = updates[0][1], updates[1][1]
    assert full["source"] == partial["source"] == family
    assert full["supplied_fields"] == {"title", "year", "venue"}
    assert {f: e["source"] for f, e in _recorded(full).items()} == {f: family for f in PROVENANCE_FIELDS}
    assert partial["venue"] == "Row venue", "the row's own venue is passed back"
    assert partial["supplied_fields"] == {"title", "year"}
    assert set(_recorded(partial)) == {"title", "year"}


def test_a_fallback_backfills_doi_merge_carries_the_losers_entry_for_its_passed_back_value(monkeypatch) -> None:
    updates = _capture(monkeypatch, semantic_scholar_backfill)
    other = _pub(pub_id=40, source_of_truth="crossref")
    monkeypatch.setattr(semantic_scholar_backfill, "find_pub_by_doi", lambda conn, doi: other)
    monkeypatch.setattr(semantic_scholar_backfill, "_clear_publication_doi", lambda *a, **kw: None)
    monkeypatch.setattr(semantic_scholar_backfill, "merge_publications", lambda conn, **kw: None)
    monkeypatch.setattr(semantic_scholar_backfill, "semantic_venue", lambda *a, **kw: None)
    stored = {"venue": {"source": "manual", "value": "Row venue"}}
    monkeypatch.setattr(cb, "load_field_provenance", lambda conn, pub_id: stored if pub_id == 12 else None)
    semantic_scholar_backfill.backfill_one(
        object(), _Semantic(_golden("semantic_scholar_paper_minimal.json")), _pub(doi="10.5555/other"),
        merge_mode="doi", source_token="semantic", rewrite_sot=None, dry_run=False, force=False,
        refresh_authorships=False, include_department=False, search_count=5, debug_json=False,
        debug_json_max_chars=100, stats=BackfillStats())
    winner_id, kw = updates[0]
    assert winner_id == 40
    assert _recorded(kw)["venue"] == {"source": "manual", "value": "Row venue"}
    assert _recorded(kw)["title"]["source"] == "semantic"


class _OpenAlex:
    def __init__(self, work: Dict[str, Any]) -> None:
        self.work = work

    def get_work_by_doi(self, doi: str) -> Dict[str, Any]:
        return self.work


def test_the_openalex_backfill_records_only_the_fields_it_may_write(monkeypatch) -> None:
    updates = _capture(monkeypatch, openalex_backfill)
    work = _golden("openalex_work_minimal.json")
    args = dict(merge_mode="none", dry_run=True, source_token="openalex", rewrite_sot=None,
                refresh_authorships=False, include_department=False, stats=BackfillStats())
    # A more trusted source holds title and year; the venue is missing.
    openalex_backfill.backfill_one(None, _OpenAlex(work), _pub(source_of_truth="crossref", venue=None), **args)
    kw = updates[0][1]
    assert kw["source"] == "openalex" and kw["title"] is None and kw["year"] is None
    assert set(_recorded(kw)) == {"venue"}
    # A record OpenAlex alone holds takes all three.
    openalex_backfill.backfill_one(None, _OpenAlex(work), _pub(source_of_truth="openalex"), **args)
    assert {f: e["source"] for f, e in _recorded(updates[1][1]).items()} == {f: "openalex" for f in PROVENANCE_FIELDS}


# ---------------------------------------------------------------------------
# W3: merge_publication_duplicates, both directions
# ---------------------------------------------------------------------------


def _dedup_merge(keep: Dict[str, Any], drop: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    base = {"doi": None, "source_of_truth": "crossref", "raw_json": None, "source_provenance": None,
            "is_preprint": False, "field_provenance": None}
    rows = [{**base, "pub_id": 1, **keep}, {**base, "pub_id": 2, **drop}]
    conn = _Conn({"SELECT pub_id, doi, year, venue, source_of_truth, raw_json, source_provenance, field_provenance": rows})
    dedup.merge_publications(conn, keep_pub_id=1, drop_pub_id=2, dry_run=False)
    update = [(s, p) for s, p in conn.executed if s.startswith("UPDATE biblio.publications SET doi")]
    assert len(update) == 1
    sql, params = update[0]
    assert "field_provenance = %s" in sql
    value = params[6]
    return value.obj if value is not None else None


def test_duplicate_merge_keeps_the_kept_records_entries() -> None:
    keep = {"year": 2020, "venue": "K", "field_provenance": {"year": {"source": "crossref", "value": 2020},
                                                             "venue": {"source": "crossref", "value": "K"}}}
    drop = {"year": 2019, "venue": "D", "field_provenance": {"year": {"source": "dblp", "value": 2019},
                                                             "venue": {"source": "dblp", "value": "D"}}}
    assert _dedup_merge(keep, drop) == keep["field_provenance"]


def test_duplicate_merge_gives_a_value_taken_from_the_dropped_record_its_entry() -> None:
    keep = {"year": None, "venue": None, "field_provenance": {"title": {"source": "crossref", "value": "T"}}}
    drop = {"year": 2019, "venue": "D", "field_provenance": {"year": {"source": "dblp", "value": 2019},
                                                             "venue": {"source": "manual", "value": "Old"}}}
    assert _dedup_merge(keep, drop) == {
        "title": {"source": "crossref", "value": "T"},
        "year": {"source": "dblp", "value": 2019},
    }
    assert _dedup_merge({"year": None, "venue": None}, {"year": 2019, "venue": "D"}) is None
