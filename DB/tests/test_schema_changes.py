"""The baseline and the schema changes of this checkout, offline.

DB/init/ is the baseline: the schema of PubDex 0.1.0, which every database
starts from and which never changes again; a later release changes the
schema only through a schema change in DB/schema/. The baseline test holds
the SHA-256 of each file of /opt/pubdex/init in the published 0.1.0
application image, ghcr.io/ccu-ukn/pubdex:0.1.0 by its digest
sha256:24d570015b20f222c767a8bb89dd18d792abbd25cc730137f7b8bc285df6a325,
and fails on any difference: a file edited, added or removed.

Each file of DB/schema/ has to follow the rules people_pubs.schema applies
before it connects -- its name, its opening comment and its declaration,
statements that run in a transaction -- and every change of 0.2.0 and 0.3.0
only adds: it declares itself backward compatible and holds none of the
statements the compatibility heuristic refuses.
"""
from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import List

import pytest

from people_pubs import schema

ROOT = Path(__file__).resolve().parents[2]
INIT = ROOT / "DB" / "init"
SCHEMA = ROOT / "DB" / "schema"

#: /opt/pubdex/init of the published 0.1.0 application image.
BASELINE_0_1_0 = {
    "000_init.sql": "609c601a0ff88d6d6df54bf9fcb9c783d6aec90512d2b06820db79c6017c44f4",
    "010_ingestion_runtime_schema.sql": "8a739c9972041a171b3d632c35be6478ce041b5d60b3f1974df86c8bb9ec0cc1",
    "011_member_info_manual.sql": "d2bb2d1a39625c6cae1a65713fa84b8dd940ebe2a9e7c840b8da01a3af2f6fe1",
    "020_role_passwords.sh": "fc1bfea180f5cd8342b00721f4c10062058dc8eb6c4e7386a58846c80d95228b",
}
#: The schema changes PubDex 0.2.0 ships, all of them backward compatible
#: with 0.1.0.
CHANGES_OF_0_2_0 = ["0001_schema_change_record"]
#: The schema changes PubDex 0.3.0 adds, all of them backward compatible with
#: 0.2.0, so that a rollback to 0.2.0 stays an image rollback.
CHANGES_OF_0_3_0 = ["0002_backfill_attempts", "0003_canon_type_policy", "0004_employment_tracking_policy",
                    "0005_publication_dates", "0006_canon_tracking"]


def baseline_differences(directory: Path) -> List[str]:
    """How directory differs from the baseline, one line per file."""
    present = {path.name: path for path in directory.iterdir()}
    found = []
    for name in sorted(set(present) | set(BASELINE_0_1_0)):
        if name not in BASELINE_0_1_0:
            found.append(f"{name}: not part of the baseline")
        elif name not in present:
            found.append(f"{name}: missing")
        elif hashlib.sha256(present[name].read_bytes()).hexdigest() != BASELINE_0_1_0[name]:
            found.append(f"{name}: differs from 0.1.0's")
    return found


def test_db_init_is_the_baseline_of_0_1_0() -> None:
    assert baseline_differences(INIT) == [], (
        "DB/init/ is the baseline and never changes: change the schema with a schema change in DB/schema/")


@pytest.mark.parametrize("edit, expected", [
    (lambda d: (d / "010_ingestion_runtime_schema.sql").write_bytes(
        (d / "010_ingestion_runtime_schema.sql").read_bytes() + b"\n-- one more line\n"),
     ["010_ingestion_runtime_schema.sql: differs from 0.1.0's"]),
    (lambda d: (d / "012_more.sql").write_text("SELECT 1;\n", encoding="utf-8"),
     ["012_more.sql: not part of the baseline"]),
    (lambda d: (d / "011_member_info_manual.sql").unlink(), ["011_member_info_manual.sql: missing"]),
], ids=["edited", "added", "removed"])
def test_the_baseline_test_fails_on_a_changed_copy(tmp_path: Path, edit, expected: List[str]) -> None:
    copy = tmp_path / "init"
    shutil.copytree(INIT, copy)
    assert baseline_differences(copy) == []
    edit(copy)
    assert baseline_differences(copy) == expected


def test_the_runner_finds_db_schema_next_to_the_package() -> None:
    # In the image the package is /opt/pubdex/people_pubs and the changes
    # /opt/pubdex/schema, as DB/people_pubs and DB/schema are here.
    assert schema.SCHEMA_DIR == SCHEMA


def test_every_file_of_db_schema_is_a_usable_schema_change() -> None:
    changes = schema.load_changes(SCHEMA)
    assert [change.number for change in changes] == list(range(1, len(changes) + 1))
    assert sorted(path.name for path in SCHEMA.iterdir()) == [f"{change.name}.sql" for change in changes]
    for change in changes:
        assert change.sha256 == hashlib.sha256((SCHEMA / f"{change.name}.sql").read_bytes()).hexdigest()


def test_the_changes_of_0_2_0_only_add() -> None:
    changes = {change.name: change for change in schema.load_changes(SCHEMA)}
    assert list(changes)[:len(CHANGES_OF_0_2_0)] == CHANGES_OF_0_2_0
    for name in CHANGES_OF_0_2_0:
        assert changes[name].backward_compatible, name
        assert schema.compatibility_findings(changes[name].text) == [], name


def test_the_changes_of_0_3_0_follow_those_of_0_2_0_and_only_add() -> None:
    changes = {change.name: change for change in schema.load_changes(SCHEMA)}
    published = CHANGES_OF_0_2_0 + CHANGES_OF_0_3_0
    assert list(changes)[:len(published)] == published
    for name in CHANGES_OF_0_3_0:
        assert changes[name].backward_compatible, name
        assert schema.compatibility_findings(changes[name].text) == [], name


def test_the_attempts_table_is_granted_like_the_table_it_succeeds_and_keeps_it() -> None:
    change = {change.name: change for change in schema.load_changes(SCHEMA)}["0002_backfill_attempts"]
    words = [statement.words for statement in schema.statements(change.text)]
    assert any(w.startswith("CREATE TABLE ACTIVITY.BACKFILL_ATTEMPTS (") for w in words)
    grants = [w for w in words if w.startswith(("GRANT", "REVOKE", "ALTER DEFAULT PRIVILEGES"))]
    assert grants == ["GRANT SELECT, INSERT, UPDATE, DELETE ON ACTIVITY.BACKFILL_ATTEMPTS TO APP_WRITER",
                      "GRANT SELECT ON ACTIVITY.BACKFILL_ATTEMPTS TO APP_READONLY"]
    # The attribution backfill's own table is read, never changed: the
    # preceding release keeps writing it after an image rollback.
    touching = [w for w in words if "ATTRIBUTION_BACKFILL_ATTEMPTS" in w]
    assert len(touching) == 1 and touching[0].startswith("INSERT INTO ACTIVITY.BACKFILL_ATTEMPTS")


def test_the_type_policy_is_granted_to_both_roles_and_replaces_only_the_memberships_view() -> None:
    change = {change.name: change for change in schema.load_changes(SCHEMA)}["0003_canon_type_policy"]
    words = [statement.words for statement in schema.statements(change.text)]
    grants = [w for w in words if w.startswith(("GRANT", "REVOKE", "ALTER DEFAULT PRIVILEGES"))]
    assert grants == ["GRANT SELECT, INSERT, UPDATE, DELETE ON APP.CANON_TYPE_POLICY TO APP_WRITER",
                      "GRANT SELECT ON APP.CANON_TYPE_POLICY TO APP_READONLY"]
    # The one baseline object it redefines: re-applying DB/init/010 after it
    # would put back the view without the policy.
    replaced = [w.split(" AS ", 1)[0] for w in words if w.startswith("CREATE OR REPLACE")]
    assert replaced == ["CREATE OR REPLACE VIEW BIBLIO.PUBLICATION_DEDUP_MEMBERSHIPS"]
    created = sorted(w.split("(", 1)[0].split(" AS ", 1)[0] for w in words if w.startswith("CREATE "))
    assert created == [
        "CREATE FUNCTION BIBLIO.PUBLICATION_RESOLVED_TYPE",
        "CREATE FUNCTION BIBLIO.PUBLICATION_TYPE_ADMITTED",
        "CREATE OR REPLACE VIEW BIBLIO.PUBLICATION_DEDUP_MEMBERSHIPS",
        "CREATE TABLE APP.CANON_TYPE_POLICY ",
    ]


def test_the_tracking_policy_only_adds_to_the_employments_table() -> None:
    change = {change.name: change for change in schema.load_changes(SCHEMA)}["0004_employment_tracking_policy"]
    words = [statement.words for statement in schema.statements(change.text)]
    # The index the employment upsert's ON CONFLICT (person_id, org_name,
    # start_date) names, the column with its default and its check, and the
    # index of the always Memberships; no grant, as the table's own apply.
    assert [w.split(" WHERE ", 1)[0] for w in words if not w.startswith("COMMENT ON")] == [
        "CREATE UNIQUE INDEX UX_EMPLOYMENTS_PERSON_ORG_START ON APP.EMPLOYMENTS (PERSON_ID, ORG_NAME, START_DATE)",
        "ALTER TABLE APP.EMPLOYMENTS ADD COLUMN TRACKING_POLICY TEXT NOT NULL DEFAULT '' "
        "CONSTRAINT EMPLOYMENTS_TRACKING_POLICY_CHK CHECK (TRACKING_POLICY IN ('', ''))",
        "CREATE INDEX IDX_EMPLOYMENTS_TRACKING_ALWAYS ON APP.EMPLOYMENTS (PERSON_ID, START_DATE, END_DATE)",
    ]
    assert "ADD COLUMN tracking_policy text NOT NULL DEFAULT 'when_mentioned'" in change.text
    assert "CHECK (tracking_policy IN ('always', 'when_mentioned'))" in change.text
    assert "WHERE tracking_policy = 'always';" in change.text

def test_the_date_readers_only_add_functions_and_replace_only_the_date_view() -> None:
    change = {change.name: change for change in schema.load_changes(SCHEMA)}["0005_publication_dates"]
    words = [statement.words for statement in schema.statements(change.text)]
    # A function is executable by every role unless revoked; the replaced view
    # keeps its grants.
    assert not [w for w in words if w.startswith(("GRANT", "REVOKE", "ALTER DEFAULT PRIVILEGES"))]
    replaced = [w.split(" AS ", 1)[0] for w in words if w.startswith("CREATE OR REPLACE")]
    assert replaced == ["CREATE OR REPLACE VIEW BIBLIO.PUBLICATIONS_WITH_PUB_DATE"]
    created = sorted(w.split("(", 1)[0] for w in words if w.startswith("CREATE FUNCTION"))
    assert created == [f"CREATE FUNCTION BIBLIO.{name}" for name in (
        "CROSSREF_DATE_INTERVAL", "DATE_PARTS_DAY", "DATE_PARTS_END", "DATE_PARTS_MONTH", "DATE_PARTS_PRECISION",
        "DATE_PARTS_START", "DATE_PARTS_STATUS", "ISO_DATE_INTERVAL", "ISO_DATE_PARTS", "ORCID_DATE_PARTS",
        "PUBLICATION_DATE_CANDIDATES", "PUBLICATION_DATE_PRECISION", "PUBLICATION_ONLINE_DATE",
        "PUBLICATION_PRINT_DATE", "PUBLICATION_PUB_DATE", "PUBLICATION_RAW_DAY", "PUBLICATION_RAW_MONTH")]
    assert [w for w in words if not w.startswith(("CREATE FUNCTION", "CREATE OR REPLACE VIEW", "COMMENT ON"))] == []
    # Each set-returning reader returns one row and says so, or the planner
    # takes a query joining several of them for one worth compiling.
    returning_tables = re.findall(r"CREATE FUNCTION (biblio\.\w+)\([^)]*\)\s*RETURNS TABLE[^$]*?AS \$func\$",
                                  change.text)
    assert len(returning_tables) == 4
    assert all(" ROWS 1 AS $func$" in m.group(0) for m in re.finditer(
        r"CREATE FUNCTION biblio\.\w+\([^)]*\)\s*RETURNS TABLE[^$]*?AS \$func\$", change.text))


def test_the_tracking_path_grants_its_table_and_view_and_replaces_only_canon() -> None:
    change = {change.name: change for change in schema.load_changes(SCHEMA)}["0006_canon_tracking"]
    words = [statement.words for statement in schema.statements(change.text)]
    grants = [w for w in words if w.startswith(("GRANT", "REVOKE", "ALTER DEFAULT PRIVILEGES"))]
    assert grants == ["GRANT SELECT, INSERT, UPDATE, DELETE ON APP.CANON_DATE_POLICY TO APP_WRITER",
                      "GRANT SELECT ON APP.CANON_DATE_POLICY TO APP_READONLY",
                      "GRANT SELECT ON BIBLIO.PUBLICATION_TRACKING_MATCHES TO APP_READONLY, APP_WRITER"]
    replaced = [w.split(" AS ", 1)[0] for w in words if w.startswith("CREATE OR REPLACE")]
    assert replaced == ["CREATE OR REPLACE VIEW BIBLIO.PUBLICATIONS_CANON"]
    created = sorted(w.split("(", 1)[0].split(" AS ", 1)[0] for w in words if w.startswith("CREATE "))
    assert created == [
        "CREATE OR REPLACE VIEW BIBLIO.PUBLICATIONS_CANON",
        "CREATE TABLE APP.CANON_DATE_POLICY ",
        "CREATE TRIGGER TRG_CANON_DATE_POLICY_UPDATED BEFORE UPDATE ON APP.CANON_DATE_POLICY FOR EACH ROW EXECUTE FUNCTION APP.SET_UPDATED_AT",
        "CREATE VIEW BIBLIO.PUBLICATION_TRACKING_MATCHES",
    ]
    # No refresh inside a schema change: the operator refreshes afterwards.
    assert not [w for w in words if "REFRESH" in w]


def test_every_change_that_declares_itself_backward_compatible_passes_the_heuristic() -> None:
    for change in schema.load_changes(SCHEMA):
        if change.backward_compatible:
            assert schema.compatibility_findings(change.text) == [], change.name


def test_the_first_change_creates_the_record_and_grants_only_reading_it() -> None:
    first = schema.load_changes(SCHEMA)[0]
    words = [statement.words for statement in schema.statements(first.text)]
    assert words[0] == "CREATE SCHEMA PUBDEX"
    assert any(w.startswith("CREATE TABLE PUBDEX.SCHEMA_CHANGES (") for w in words)
    grants = [w for w in words if w.startswith(("GRANT", "REVOKE", "ALTER DEFAULT PRIVILEGES"))]
    assert grants == ["GRANT USAGE ON SCHEMA PUBDEX TO APP_READONLY, APP_WRITER",
                      "GRANT SELECT ON PUBDEX.SCHEMA_CHANGES TO APP_READONLY, APP_WRITER"]
