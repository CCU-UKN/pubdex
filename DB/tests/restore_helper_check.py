"""Exercise the development restore helper on the runner's disposable database.

Called only by run_disposable_integration.sh, with its container, private
temporary directory and isolated connection environment. No backup discovery,
globals import, curation import or local configuration is used.

Two backups are restored into the runner's database, each through
restore_db.sh with its defaults for the schema:

- one of a database that has only the baseline, as from before the record of
  schema changes existed: the helper applies init/010 and then the schema
  upgrade, which applies and records every schema change of this checkout;
- one of the runner's own database, which has the record: the helper does not
  re-apply init/010, and the schema upgrade finds nothing to do. This one
  stays, for the tests the runner reruns on it.

After each, the values of the backup, the record, the owner, schema support
for both application roles, the type policy of schema change 0003 and the
date view, date policy and canonical view of schema changes 0005 and 0006 are
checked.
"""
from pathlib import Path
import os
import subprocess
import sys

import psycopg

from people_pubs import schema

BASELINE = ("000_init.sql", "010_ingestion_runtime_schema.sql", "011_member_info_manual.sql")
SCRATCH_DB = "restore_helper_baseline"


def _docker(container: str, *args: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "exec", container, *args], check=True, **kwargs)


def _dump(container: str, database: str, path: Path) -> None:
    with path.open("wb") as output:
        _docker(container, "pg_dump", "-U", "postgres", "-d", database, "-Fc", stdout=output)


def _restore(db: Path, container: str, directory: str, dump: Path) -> str:
    done = subprocess.run(["bash", str(db / "restore_db.sh"), "--dump", str(dump), "--backup-dir", directory,
                           "--container", container, "--db-user", "postgres", "--db-name", "people_db",
                           "--no-start", "--no-globals", "--no-curation", "--yes"],
                          check=True, capture_output=True, text=True)
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    return done.stdout


def _baseline_dump(container: str, directory: str) -> Path:
    """A backup of a database holding only the baseline and one synthetic value."""
    _docker(container, "createdb", "-U", "postgres", SCRATCH_DB)
    try:
        for name in BASELINE:
            _docker(container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", SCRATCH_DB,
                    "-f", f"/docker-entrypoint-initdb.d/{name}", stdout=subprocess.DEVNULL)
        _docker(container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", SCRATCH_DB, "-c",
                "INSERT INTO biblio.publications (doi, title, year) "
                "VALUES ('10.5555/restore-helper-baseline', 'Synthetic baseline value', 2023)")
        dump = Path(directory) / "baseline.dump"
        _dump(container, SCRATCH_DB, dump)
        return dump
    finally:
        _docker(container, "dropdb", "-U", "postgres", SCRATCH_DB)


def _check(dsn: str, record: list, doi: str, value: tuple) -> None:
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT * FROM pubdex.schema_changes ORDER BY number").fetchall() == record
        assert conn.execute("SELECT title, year FROM biblio.publications WHERE doi = %s", (doi,)).fetchone() == value
        owners = conn.execute(
            "SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname IN ('pubdex', 'app', 'biblio', 'pii', 'activity')"
        ).fetchall()
        assert owners == [("postgres",)], owners
        # The view chain is schema change 0003's, not the baseline's.
        definition = conn.execute("SELECT pg_get_viewdef('biblio.publication_dedup_memberships')").fetchone()[0]
        assert "app.canon_type_policy" in definition, "the memberships view lost the type policy"
        assert conn.execute("SELECT mode FROM app.canon_type_policy").fetchone() == ("deny",)
        # And those of schema changes 0005 and 0006.
        for view, reads in (("biblio.publications_with_pub_date", "publication_pub_date"),
                            ("biblio.publications_canon", "publication_tracking_matches")):
            definition = conn.execute("SELECT pg_get_viewdef(%s::regclass)", (view,)).fetchone()[0]
            assert reads in definition, f"{view} lost its schema change's definition"
        assert conn.execute("SELECT mode FROM app.canon_date_policy").fetchone() == ("legacy",)
        for role in ("app_readonly", "app_writer"):
            conn.execute(f"SET LOCAL ROLE {role}")
            assert conn.execute("SELECT * FROM pubdex.schema_changes ORDER BY number").fetchall() == record
            schema.check_supported(conn)
            conn.execute("RESET ROLE")


def main() -> None:
    container, directory = sys.argv[1:]
    db = Path(__file__).resolve().parents[1]
    dump = Path(directory) / "synthetic.dump"
    dsn = os.environ["PEOPLE_PUBS_INTEGRATION_DSN"]
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO biblio.publications (doi, title, year) "
                     "VALUES ('10.5555/restore-helper', 'Synthetic restore value', 2024)")
        before = conn.execute("SELECT * FROM pubdex.schema_changes ORDER BY number").fetchall()
        assert before
    _dump(container, "people_db", dump)
    # A successful comparison must come from the backup, not surviving rows.
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE biblio.publications SET title = 'Changed after backup' "
                     "WHERE doi = '10.5555/restore-helper'")

    older = _baseline_dump(container, directory)
    output = _restore(db, container, directory, older)
    assert "The dump has no record of schema changes: applying the runtime schema patch" in output
    with psycopg.connect(dsn) as conn:
        upgraded = conn.execute("SELECT * FROM pubdex.schema_changes ORDER BY number").fetchall()
    assert [row[1] for row in upgraded] == [change.name for change in schema.load_changes(db / "schema")]
    _check(dsn, upgraded, "10.5555/restore-helper-baseline", ("Synthetic baseline value", 2023))
    print("Restored a backup without a record: baseline patch, then every schema change applied and recorded.")

    output = _restore(db, container, directory, dump)
    assert "The dump has a record of schema changes: 010_ingestion_runtime_schema.sql is not re-applied" in output
    _check(dsn, before, "10.5555/restore-helper", ("Synthetic restore value", 2024))
    print("Restored schema record, synthetic values, owner, type and date policies, canonical view and schema "
          "support verified for both application roles.")


if __name__ == "__main__":
    main()
