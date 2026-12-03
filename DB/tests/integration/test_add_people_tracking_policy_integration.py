"""Disposable-DB results of a Membership's tracking policy, app.employments.tracking_policy.

A Membership is one row of app.employments. Pins what the database stores
when the roster import (people_pubs.sync.add_people) and the ORCID profile
refresh write Memberships:

- a dated Membership is stored at all, through the roster and through the
  profile refresh, with the unique index of schema change 0004;
- the roster's policy is stored; a row that states none gives a new
  Membership when_mentioned and leaves a stored one's policy as it is, dated
  or not, and so does the profile refresh, which never states one;
- a rerun of the same roster changes nothing, and one that states another
  policy changes it, in both directions;
- several Memberships of one person keep their own policies;
- an unknown policy on any row refuses the whole roster and nothing is
  written, neither a new person nor a changed policy; run as an operator
  runs it, with the roster on standard input, the import exits 1 with its
  message, and the corrected roster then imports in full;
- the option --employment-tracking-policy sets it for one person, run as
  DB/CANON_POLICY.md shows it, and that document's query lists the always
  Memberships;
- the table refuses an unknown policy and a second dated Membership with the
  same person, organisation and start date, and an insert that does not name
  the column, as the preceding release writes, gets when_mentioned.

Synthetic people with checksum-valid iDs reserved for this module; no network.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psycopg
import pytest
from psycopg.rows import dict_row

from people_pubs.db.people import upsert_employment
from people_pubs.sync import add_people, orcid_profiles
from people_pubs.sync.add_people import PreflightError, run_add_people


pytestmark = pytest.mark.integration

ADA = "0000-0000-0000-0618"
BERT = "0000-0000-0000-0626"
CLEO = "0000-0000-0000-0634"
DORA = "0000-0000-0000-0642"
ALL_ORCIDS = (ADA, BERT, CLEO, DORA)

UNIVERSITY = "Example University"
INSTITUTE = "Example Institute"
POLICY_DOCUMENT = Path(__file__).resolve().parents[2] / "CANON_POLICY.md"


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _cleanup(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            """
            DELETE FROM app.people
            WHERE person_id IN (SELECT person_id FROM app.identities_orcid WHERE orcid = ANY(%s))
            """,
            (list(ALL_ORCIDS),),
        )


@pytest.fixture()
def dsn():
    value = _dsn()
    _cleanup(value)
    try:
        yield value
    finally:
        _cleanup(value)


def _person(orcid: str, name: str, **employment: Any) -> Dict[str, Any]:
    row = {"orcid": orcid, "display_name": name, "person_kind": "internal"}
    row.update({f"employment_{key}": value for key, value in employment.items()})
    return row


def _roster() -> List[Dict[str, Any]]:
    return [
        _person(ADA, "Ada Example", org_name=UNIVERSITY, start_date="2021-03-01", end_date="2023-06-30",
                tracking_policy="Always"),
        _person(BERT, "Bert Example", org_name=UNIVERSITY, start_date="2021-03-01", end_date="2023-06-30"),
        _person(CLEO, "Cleo Example", org_name=UNIVERSITY, start_date="2022-01-01",
                tracking_policy="when mentioned"),
    ]


def _import(dsn: str, records: List[Dict[str, Any]], update_existing: bool = False, dry_run: bool = False):
    return run_add_people(dsn=dsn, records=records, default_person_kind="internal",
                          update_existing=update_existing, dry_run=dry_run, lookup_orcid=False)


def _memberships(dsn: str) -> Dict[Tuple[str, str, Optional[dt.date]], Dict[str, Any]]:
    """The Memberships of this module's people, by (iD, organisation, start date)."""
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        rows = conn.execute(
            """
            SELECT io.orcid, e.org_name, e.start_date, e.employment_id, e.tracking_policy,
                   e.role_title, e.end_date, e.source
            FROM app.employments e
            JOIN app.identities_orcid io ON io.person_id = e.person_id
            WHERE io.orcid = ANY(%s)
            """,
            (list(ALL_ORCIDS),),
        ).fetchall()
    return {(row["orcid"], row["org_name"], row["start_date"]): row for row in rows}


def _policies(dsn: str) -> Dict[Tuple[str, str, Optional[dt.date]], str]:
    return {key: row["tracking_policy"] for key, row in _memberships(dsn).items()}


def _person_id(dsn: str, orcid: str) -> int:
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT person_id FROM app.identities_orcid WHERE orcid = %s", (orcid,)).fetchone()[0]


MARCH_2021 = dt.date(2021, 3, 1)
JANUARY_2022 = dt.date(2022, 1, 1)


def test_the_roster_stores_each_policy_and_a_row_without_one_gets_the_default(dsn) -> None:
    stats = _import(dsn, _roster())
    assert (stats.inserted, stats.errors, stats.skipped_invalid) == (3, 0, 0)
    assert _policies(dsn) == {
        (ADA, UNIVERSITY, MARCH_2021): "always",
        (BERT, UNIVERSITY, MARCH_2021): "when_mentioned",
        (CLEO, UNIVERSITY, JANUARY_2022): "when_mentioned",
    }


def test_a_dry_run_writes_no_membership(dsn) -> None:
    stats = _import(dsn, _roster(), dry_run=True)
    assert stats.inserted == 3
    assert _memberships(dsn) == {}


def test_a_rerun_of_the_same_roster_changes_nothing(dsn) -> None:
    _import(dsn, _roster())
    before = _memberships(dsn)
    stats = _import(dsn, _roster(), update_existing=True)
    assert (stats.updated, stats.inserted, stats.errors) == (3, 0, 0)
    after = _memberships(dsn)
    assert after.keys() == before.keys()
    assert {key: (row["employment_id"], row["tracking_policy"]) for key, row in after.items()} == {
        key: (row["employment_id"], row["tracking_policy"]) for key, row in before.items()}


def test_a_rerun_that_states_another_policy_changes_it_in_both_directions(dsn) -> None:
    _import(dsn, _roster())
    changed = _roster()
    changed[0]["employment_tracking_policy"] = "when_mentioned"
    changed[1]["employment_tracking_policy"] = "ALWAYS"
    _import(dsn, changed, update_existing=True)
    assert _policies(dsn) == {
        (ADA, UNIVERSITY, MARCH_2021): "when_mentioned",
        (BERT, UNIVERSITY, MARCH_2021): "always",
        (CLEO, UNIVERSITY, JANUARY_2022): "when_mentioned",
    }


def test_a_rerun_that_states_no_policy_keeps_the_stored_one_dated_or_not(dsn) -> None:
    roster = [
        _person(ADA, "Ada Example", org_name=UNIVERSITY, start_date="2021-03-01", tracking_policy="always"),
        _person(BERT, "Bert Example", org_name=UNIVERSITY, tracking_policy="always"),
    ]
    _import(dsn, roster)
    for row in roster:
        row["employment_tracking_policy"] = ""
        row["employment_role_title"] = "Research fellow"
    stats = _import(dsn, roster, update_existing=True)
    assert (stats.updated, stats.errors) == (2, 0)
    memberships = _memberships(dsn)
    assert {key: (row["tracking_policy"], row["role_title"]) for key, row in memberships.items()} == {
        (ADA, UNIVERSITY, MARCH_2021): ("always", "Research fellow"),
        (BERT, UNIVERSITY, None): ("always", "Research fellow"),
    }


def test_several_memberships_of_one_person_keep_their_own_policies(dsn) -> None:
    # One roster row per Membership; the rows after the first update the person.
    roster = [
        _person(ADA, "Ada Example", org_name=UNIVERSITY, start_date="2015-10-01", end_date="2018-09-30",
                tracking_policy="always"),
        _person(ADA, "Ada Example", org_name=UNIVERSITY, start_date="2021-03-01"),
        _person(ADA, "Ada Example", org_name=INSTITUTE, start_date="2019-01-01", end_date="2020-12-31",
                tracking_policy="when-mentioned"),
        _person(ADA, "Ada Example", org_name=INSTITUTE, tracking_policy="always"),
    ]
    stats = _import(dsn, roster, update_existing=True)
    assert (stats.inserted, stats.updated, stats.errors) == (1, 3, 0)
    expected = {
        (ADA, UNIVERSITY, dt.date(2015, 10, 1)): "always",
        (ADA, UNIVERSITY, MARCH_2021): "when_mentioned",
        (ADA, INSTITUTE, dt.date(2019, 1, 1)): "when_mentioned",
        (ADA, INSTITUTE, None): "always",
    }
    assert _policies(dsn) == expected

    # Changing one Membership leaves the other three as they are.
    _import(dsn, [_person(ADA, "Ada Example", org_name=UNIVERSITY, start_date="2021-03-01",
                          tracking_policy="always")], update_existing=True)
    assert _policies(dsn) == {**expected, (ADA, UNIVERSITY, MARCH_2021): "always"}


def _people(dsn: str) -> int:
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT count(*) FROM app.identities_orcid WHERE orcid = ANY(%s)",
                            (list(ALL_ORCIDS),)).fetchone()[0]


def test_an_unknown_policy_refuses_the_whole_roster_and_writes_nothing(dsn) -> None:
    roster = _roster()
    roster[2]["employment_tracking_policy"] = "occasionally"
    with pytest.raises(PreflightError, match=r"^1 validation error\(s\) in 3 row\(s\)$"):
        _import(dsn, roster)
    # The two valid rows before the unknown one are not written either.
    assert _people(dsn) == 0 and _memberships(dsn) == {}

    # A roster that would change stored policies changes none of them.
    _import(dsn, _roster())
    before = _memberships(dsn)
    changed = _roster()
    changed[0]["employment_tracking_policy"] = "when_mentioned"
    changed[1]["employment_tracking_policy"] = "sometimes"
    changed.append(_person(DORA, "Dora Example", org_name=UNIVERSITY, start_date="2021-03-01"))
    with pytest.raises(PreflightError, match=r"^1 validation error\(s\) in 4 row\(s\)$"):
        _import(dsn, changed, update_existing=True)
    assert _memberships(dsn) == before and _people(dsn) == 3


ROSTER_HEADER = "orcid,display_name,employment_org_name,employment_start_date,employment_tracking_policy\n"


def _add_people_command(dsn: str, roster: str) -> subprocess.CompletedProcess:
    """python -m people_pubs.sync.add_people --csv - < roster.csv, as an operator runs it."""
    env = {key: value for key, value in os.environ.items() if key != "PEOPLE_DB_PASSWORD_FILE"}
    env.update(PEOPLE_DB_DSN=dsn, PEOPLE_PUBS_SKIP_DOTENV="1")
    return subprocess.run([sys.executable, "-m", "people_pubs.sync.add_people", "--csv", "-", "--no-orcid-lookup"],
                          cwd=POLICY_DOCUMENT.parent, env=env, input=roster, capture_output=True, text=True,
                          timeout=60)


def test_the_import_exits_with_the_refusal_and_the_corrected_roster_imports(dsn) -> None:
    rows = [
        f"{ADA},Ada Example,{UNIVERSITY},2021-03-01,always\n",
        f"{BERT},Bert Example,{UNIVERSITY},2021-03-01,\n",
        f"{CLEO},Cleo Example,{UNIVERSITY},2022-01-01,whenever\n",
    ]
    refused = _add_people_command(dsn, ROSTER_HEADER + "".join(rows))
    assert refused.returncode == 1, refused.stderr
    assert refused.stderr.splitlines()[-2:] == [
        "  row 3: employment_tracking_policy: Invalid employment_tracking_policy; "
        "expected always|when_mentioned or blank",
        "add_people: refusing to import — 1 validation error(s) in 3 row(s). "
        "Nothing was written; fix the rows listed above and rerun.",
    ]
    assert "whenever" not in refused.stderr and "Cleo" not in refused.stderr
    assert _people(dsn) == 0 and _memberships(dsn) == {}

    rows[2] = rows[2].replace("whenever", "when mentioned")
    imported = _add_people_command(dsn, ROSTER_HEADER + "".join(rows))
    assert imported.returncode == 0, imported.stderr
    assert "add_people: total=3 inserted=3 updated=0 skipped_existing=0 skipped_invalid=0 errors=0" \
        in imported.stderr
    assert _policies(dsn) == {
        (ADA, UNIVERSITY, MARCH_2021): "always",
        (BERT, UNIVERSITY, MARCH_2021): "when_mentioned",
        (CLEO, UNIVERSITY, JANUARY_2022): "when_mentioned",
    }


def _refresh_profile(monkeypatch, dsn: str, orcid: str, employments: List[Dict[str, Any]]) -> None:
    """The ORCID profile refresh of one person, with the profile given instead of fetched."""
    profile = {"verified_emails": [], "matched_employments": employments, "last_updated": None}
    monkeypatch.setattr(orcid_profiles, "sync_orcid_names_for_person", lambda *args, **kwargs: None)
    monkeypatch.setattr(orcid_profiles, "fetch_orcid_profile_enrichment", lambda *args, **kwargs: profile)
    person = {"person_id": _person_id(dsn, orcid), "display_name": "", "orcid": orcid}
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        orcid_profiles.refresh_orcid_profile_for_person(conn, None, person, org_patterns=["Example"])


def _profile_employment(org_name: str, start_date: Optional[str], role_title: str) -> Dict[str, Any]:
    # The shape people_pubs.orcidkit gives a matched employment: no policy.
    return {"org_name": org_name, "department": None, "role_title": role_title,
            "start_date": start_date, "end_date": None, "is_current": True}


def test_the_profile_refresh_stores_a_dated_membership_and_keeps_the_rosters_policy(monkeypatch, dsn) -> None:
    _import(dsn, [
        _person(DORA, "Dora Example", org_name=UNIVERSITY, start_date="2021-03-01", tracking_policy="always"),
        _person(DORA, "Dora Example", org_name=UNIVERSITY, tracking_policy="always"),
    ], update_existing=True)
    _refresh_profile(monkeypatch, dsn, DORA, [
        _profile_employment(UNIVERSITY, "2021-03-01", "Refreshed title"),
        _profile_employment(UNIVERSITY, None, "Refreshed title"),
        _profile_employment(INSTITUTE, "2024-05-01", "Visiting researcher"),
    ])
    memberships = _memberships(dsn)
    assert {key: (row["tracking_policy"], row["role_title"]) for key, row in memberships.items()} == {
        (DORA, UNIVERSITY, MARCH_2021): ("always", "Refreshed title"),
        (DORA, UNIVERSITY, None): ("always", "Refreshed title"),
        (DORA, INSTITUTE, dt.date(2024, 5, 1)): ("when_mentioned", "Visiting researcher"),
    }
    assert memberships[(DORA, INSTITUTE, dt.date(2024, 5, 1))]["source"] == "orcid"


def _tracking_section() -> str:
    return POLICY_DOCUMENT.read_text(encoding="utf-8").split("\n## The tracking policy\n", 1)[1].split("\n## ", 1)[0]


def _documented_command() -> List[str]:
    """The add_people arguments of DB/CANON_POLICY.md, for this module's Ada."""
    [block] = re.findall(r"```bash\n(.*?)```", _tracking_section(), re.S)
    words = shlex.split(block.replace("\\\n", " "), comments=True)
    assert words[:3] == ["python", "-m", "people_pubs.sync.add_people"], words
    arguments = words[3:]
    arguments[arguments.index("--orcid") + 1] = ADA
    return arguments


def test_the_documented_option_sets_the_policy_and_a_rerun_without_it_keeps_it(dsn) -> None:
    arguments = _documented_command()
    assert arguments[arguments.index("--employment-tracking-policy") + 1] == "always"
    add_people.main(["--dsn", dsn, "--no-orcid-lookup", *arguments])
    assert _policies(dsn) == {(ADA, UNIVERSITY, MARCH_2021): "always"}

    without = arguments[:arguments.index("--employment-tracking-policy")]
    add_people.main(["--dsn", dsn, "--no-orcid-lookup", *without])
    assert _policies(dsn) == {(ADA, UNIVERSITY, MARCH_2021): "always"}


def test_the_query_of_the_policy_document_lists_the_always_memberships(dsn) -> None:
    [query] = re.findall(r"```sql\n(.*?)```", _tracking_section(), re.S)
    _import(dsn, _roster())
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        rows = [row for row in conn.execute(query).fetchall() if row["orcid"] in ALL_ORCIDS]
    assert rows == [{"orcid": ADA, "org_name": UNIVERSITY, "start_date": MARCH_2021,
                     "end_date": dt.date(2023, 6, 30)}]


def test_the_table_refuses_an_unknown_policy_and_a_second_dated_membership(dsn) -> None:
    _import(dsn, _roster()[:1])
    person_id = _person_id(dsn, ADA)
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match="employments_tracking_policy_chk"):
            conn.execute("UPDATE app.employments SET tracking_policy = 'occasionally' WHERE person_id = %s",
                         (person_id,))
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.errors.UniqueViolation, match="ux_employments_person_org_start"):
            conn.execute("INSERT INTO app.employments (person_id, org_name, start_date) VALUES (%s, %s, %s)",
                         (person_id, UNIVERSITY, MARCH_2021))
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.errors.NotNullViolation):
            conn.execute("UPDATE app.employments SET tracking_policy = NULL WHERE person_id = %s", (person_id,))
    assert _policies(dsn) == {(ADA, UNIVERSITY, MARCH_2021): "always"}


def test_a_write_that_does_not_name_the_column_gets_when_mentioned(dsn) -> None:
    # The preceding release's writes, after an image rollback: they name no
    # policy, and its dated upsert finds the unique index.
    _import(dsn, [_person(ADA, "Ada Example")])
    person_id = _person_id(dsn, ADA)
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO app.employments (person_id, org_name) VALUES (%s, %s)", (person_id, INSTITUTE))
        for role in ("Postdoc", "Group leader"):
            conn.execute(
                """
                INSERT INTO app.employments (person_id, org_name, role_title, start_date, source)
                VALUES (%s, %s, %s, %s, 'manual')
                ON CONFLICT (person_id, org_name, start_date) DO UPDATE SET role_title = EXCLUDED.role_title
                """,
                (person_id, UNIVERSITY, role, MARCH_2021),
            )
    memberships = _memberships(dsn)
    assert {key: row["tracking_policy"] for key, row in memberships.items()} == {
        (ADA, INSTITUTE, None): "when_mentioned",
        (ADA, UNIVERSITY, MARCH_2021): "when_mentioned",
    }
    assert memberships[(ADA, UNIVERSITY, MARCH_2021)]["role_title"] == "Group leader"


def test_the_release_notes_query_finds_what_stops_the_unique_index(dsn) -> None:
    # A database whose employments collide, as one written by other means can:
    # without the index, inside a transaction that is rolled back.
    notes = (POLICY_DOCUMENT.parents[1] / "CHANGELOG.md").read_text(encoding="utf-8")
    section = notes.split("\n## PubDex 0.3.0", 1)[1].split("\n## ", 1)[0]
    [query] = [block for block in re.findall(r"```sql\n(.*?)```", section, re.S) if "app.employments" in block]
    change = (POLICY_DOCUMENT.parent / "schema" / "0004_employment_tracking_policy.sql").read_text(encoding="utf-8")
    [index] = re.findall(r"^CREATE UNIQUE INDEX [^;]*;", change, re.M)
    _import(dsn, [_person(ADA, "Ada Example")])
    person_id = _person_id(dsn, ADA)
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        try:
            conn.execute("DROP INDEX app.ux_employments_person_org_start")
            for _ in range(2):
                conn.execute("INSERT INTO app.employments (person_id, org_name, start_date) VALUES (%s, %s, %s)",
                             (person_id, UNIVERSITY, MARCH_2021))
            conn.execute("INSERT INTO app.employments (person_id, org_name) VALUES (%s, %s), (%s, %s)",
                         (person_id, INSTITUTE, person_id, INSTITUTE))
            rows = [row for row in conn.execute(query).fetchall() if row["person_id"] == person_id]
            assert [(row["org_name"], row["start_date"], len(row["employment_ids"])) for row in rows] == [
                (UNIVERSITY, MARCH_2021, 2)]
            with pytest.raises(psycopg.errors.UniqueViolation) as excinfo:
                with conn.transaction():
                    conn.execute(index)
            assert excinfo.value.diag.message_primary == \
                'could not create unique index "ux_employments_person_org_start"'
        finally:
            conn.rollback()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT to_regclass('app.ux_employments_person_org_start') IS NOT NULL").fetchone()[0]


def test_upsert_employment_keeps_a_policy_a_payload_does_not_state(dsn) -> None:
    _import(dsn, _roster()[:1])
    person_id = _person_id(dsn, ADA)
    with psycopg.connect(dsn) as conn:
        upsert_employment(conn, person_id, {"org_name": UNIVERSITY, "start_date": "2021-03-01",
                                            "role_title": "Refreshed title", "source": "orcid"})
        upsert_employment(conn, person_id, {"org_name": UNIVERSITY, "start_date": "2021-03-01",
                                            "role_title": "Refreshed title", "tracking_policy": None})
    row = _memberships(dsn)[(ADA, UNIVERSITY, MARCH_2021)]
    assert (row["tracking_policy"], row["role_title"]) == ("always", "Refreshed title")
