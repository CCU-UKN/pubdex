"""The read service's database layer, logging and process, offline.

No database is reached: the queries are inspected as text, the pool's
configuration as data, and failures are injected into its connection
method. The server-process tests start the real `python -m people_pubs.api`
on a Unix-domain socket in a temporary directory -- the network guard lets
local sockets through and still refuses any network or database connection
from the child -- and only ask it for liveness, which needs no database.
"""
from __future__ import annotations

import io
import itertools
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Set, Tuple

import httpx
import psycopg
import pytest
from psycopg import errors
from psycopg_pool import PoolClosed, PoolTimeout

from people_pubs.api import database, server
from people_pubs.api.app import create_app
from people_pubs.api.database import (
    APPLICATION_NAME,
    CHECK_SNAPSHOTS,
    GET_COVERAGE,
    GET_PERSON,
    GET_PUBLICATION,
    LIST_PEOPLE,
    LIST_PEOPLE_BY_ORCID,
    PERSON_COLUMNS,
    PUBLICATION_COLUMNS,
    SNAPSHOTS,
    DatabaseUnavailable,
    PublicationFilters,
    ReadDatabase,
    ReadSurfaceUnavailable,
    connection_kwargs,
    list_publications_query,
    unavailable_error,
)
from people_pubs.api.settings import Settings

DB_DIR = Path(__file__).resolve().parents[1]
DSN = "host=db.example.org dbname=people_db user=app_readonly"
MARKER = "marker-value-81c3"


# --- the queries -----------------------------------------------------------

FILTER_VALUES = {"year_from": 2000, "year_to": 2020, "doi": "10.5555/x", "person": 7, "source": "crossref"}
#: Every combination of the publication filters.
ALL_FILTERS = [PublicationFilters(**{name: FILTER_VALUES[name] for name in names})
               for names in itertools.chain.from_iterable(
                   itertools.combinations(FILTER_VALUES, n) for n in range(len(FILTER_VALUES) + 1))]
ALIASES = {"v": '"biblio"."api_v1_publications" v', "l": '"biblio"."api_v1_publication_people" l',
           "p": '"biblio"."api_v1_people" p', "c": '"biblio"."api_v1_coverage" c'}


def _all_queries() -> List[str]:
    queries = [list_publications_query(filters)[0] for filters in ALL_FILTERS]
    queries += [GET_PUBLICATION, LIST_PEOPLE, LIST_PEOPLE_BY_ORCID, GET_PERSON, GET_COVERAGE, *CHECK_SNAPSHOTS]
    return [query.as_string(None) for query in queries]


def _columns(text: str) -> Set[Tuple[str, str]]:
    """(alias, column) of every column the query names."""
    quoted = {match for match in re.findall(r'"([a-z])"\."([a-z_]+)"', text)}
    bare = {match for match in re.findall(r'\b([a-z])\.([a-z_]+)\b', text)}
    return quoted | bare


@pytest.mark.parametrize("text", _all_queries())
def test_each_query_is_one_select_from_the_v1_snapshots(text: str) -> None:
    assert text.startswith("SELECT ")
    assert "*" not in text and ";" not in text and "--" not in text
    words = {word.upper() for word in re.split(r"[\s,()]+", text)}
    assert not words & {"INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP", "TRUNCATE",
                        "GRANT", "REFRESH", "CALL", "DO", "COPY", "LOCK", "UNION", "WITH"}
    relations = re.findall(r'"biblio"\."[a-z_0-9]+" [a-z]', text)
    assert relations and set(relations) <= set(ALIASES.values())
    # Every alias a column names is a relation of this query.
    assert {alias for alias, _ in _columns(text)} <= {relation[-1] for relation in relations}
    # Values are bound, never written into the SQL.
    assert not re.search(r"'|\b[0-9]{2,}\b", text), text


def test_the_snapshots_are_the_four_of_version_1() -> None:
    assert [".".join(name) for name in SNAPSHOTS] == [
        "biblio.api_v1_publications", "biblio.api_v1_publication_people", "biblio.api_v1_people",
        "biblio.api_v1_coverage"]


def test_readiness_reads_every_column_any_query_reads_from_each_snapshot_without_a_row() -> None:
    assert len(CHECK_SNAPSHOTS) == len(SNAPSHOTS)
    texts = [query.as_string(None) for query in CHECK_SNAPSHOTS]
    for text, (schema_name, name) in zip(texts, SNAPSHOTS):
        assert re.fullmatch(rf'SELECT .+ FROM "{schema_name}"\."{name}" [a-z] LIMIT 0', text), text
    checked = set().union(*(_columns(text) for text in texts))
    read = set().union(*(_columns(text) for text in _all_queries()))
    assert read == checked
    assert {column for alias, column in checked if alias == "v"} >= set(PUBLICATION_COLUMNS) | {"source_families"}
    assert {column for alias, column in checked if alias == "p"} == set(PERSON_COLUMNS) | {"orcids"}


@pytest.mark.parametrize("filters", ALL_FILTERS)
def test_a_page_of_publications_adds_exactly_the_given_filters_and_reads_by_keyset(filters) -> None:
    query, names = list_publications_query(filters)
    text = query.as_string(None)
    # The person condition first, beside its keyset; then the others.
    given = [name for name in ("person", "year_from", "year_to", "doi", "source") if getattr(filters, name) is not None]
    assert list(names) == given
    expected = {
        "person": "l.person_id = %(person)s",
        "year_from": "v.year >= %(year_from)s",
        "year_to": "v.year <= %(year_to)s",
        "doi": "lower(v.doi) = lower(%(doi)s)",
        "source": "v.source_families @> ARRAY[%(source)s]::text[]",
    }
    key = "l.pub_id" if filters.person is not None else "v.pub_id"
    conditions = [f"{key} > %(after)s", *(expected[name] for name in given)]
    assert text.endswith(f" WHERE {' AND '.join(conditions)} ORDER BY {key} LIMIT %(limit)s")
    columns = ", ".join(f'"v"."{name}"' for name in PUBLICATION_COLUMNS)
    if filters.person is None:
        assert text.startswith(f'SELECT {columns} FROM "biblio"."api_v1_publications" v WHERE ')
    else:
        assert text.startswith(f'SELECT {columns} FROM "biblio"."api_v1_publication_people" l '
                               'JOIN "biblio"."api_v1_publications" v ON v.pub_id = l.pub_id WHERE ')
    assert set(re.findall(r"%\(([a-z_]+)\)s", text)) == {"after", "limit", *given}


def test_the_other_queries_read_by_id_or_keyset() -> None:
    person = ", ".join(f'"p"."{name}"' for name in PERSON_COLUMNS)
    assert GET_PUBLICATION.as_string(None).endswith('FROM "biblio"."api_v1_publications" v WHERE v.pub_id = %(id)s')
    assert LIST_PEOPLE.as_string(None) == (
        f'SELECT {person} FROM "biblio"."api_v1_people" p WHERE p.person_id > %(after)s '
        "ORDER BY p.person_id LIMIT %(limit)s")
    assert LIST_PEOPLE_BY_ORCID.as_string(None) == (
        f'SELECT {person} FROM "biblio"."api_v1_people" p WHERE p.person_id > %(after)s '
        "AND p.orcids @> ARRAY[%(orcid)s]::text[] ORDER BY p.person_id LIMIT %(limit)s")
    assert GET_PERSON.as_string(None) == f'SELECT {person} FROM "biblio"."api_v1_people" p WHERE p.person_id = %(id)s'
    assert GET_COVERAGE.as_string(None) == 'SELECT "c"."metric", "c"."value" FROM "biblio"."api_v1_coverage" c'


class _Recorder:
    """A connection that records what is executed and returns no row."""

    def __init__(self) -> None:
        self.executed: List[tuple] = []

    def execute(self, query, params=None):
        self.executed.append((query.as_string(None), params))
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None


@pytest.fixture
def recorded(monkeypatch):
    source = ReadDatabase(_settings())
    conn = _Recorder()

    @contextmanager
    def session():
        yield conn

    monkeypatch.setattr(source, "_session", session)
    return source, conn


def test_each_read_binds_exactly_its_values(recorded) -> None:
    source, conn = recorded
    source.check()
    assert [params for _, params in conn.executed] == [None] * len(CHECK_SNAPSHOTS)
    conn.executed.clear()
    source.list_publications(after=3, limit=26)
    source.list_publications(after=0, limit=2, filters=PublicationFilters(person=7, source="orcid"))
    source.get_publication(5)
    source.list_people(after=1, limit=11)
    source.list_people(after=0, limit=11, orcid="0000-0002-1825-0097")
    source.get_person(9)
    source.coverage()
    assert [params for _, params in conn.executed] == [
        {"after": 3, "limit": 26},
        {"after": 0, "limit": 2, "person": 7, "source": "orcid"},
        {"id": 5},
        {"after": 1, "limit": 11},
        {"after": 0, "limit": 11, "orcid": "0000-0002-1825-0097"},
        {"id": 9},
        None,
    ]
    assert conn.executed[3][0] == LIST_PEOPLE.as_string(None)
    assert conn.executed[4][0] == LIST_PEOPLE_BY_ORCID.as_string(None)


# --- failures ---------------------------------------------------------------

@pytest.mark.parametrize("exc, expected", [
    (PoolTimeout("couldn't get a connection after 5.00 sec"), DatabaseUnavailable),
    (PoolClosed("the pool is closed"), DatabaseUnavailable),
    (psycopg.OperationalError("connection failed"), DatabaseUnavailable),
    (errors.QueryCanceled("canceling statement due to statement timeout"), DatabaseUnavailable),
    (errors.AdminShutdown("terminating connection due to administrator command"), DatabaseUnavailable),
    (psycopg.InterfaceError("the connection is closed"), DatabaseUnavailable),
    (errors.UndefinedTable("relation does not exist"), ReadSurfaceUnavailable),
    (errors.UndefinedColumn("column does not exist"), ReadSurfaceUnavailable),
    (errors.InvalidSchemaName("schema does not exist"), ReadSurfaceUnavailable),
    (errors.InsufficientPrivilege("permission denied"), ReadSurfaceUnavailable),
    (errors.ObjectNotInPrerequisiteState("materialized view has not been populated"), ReadSurfaceUnavailable),
    (errors.SyntaxError("syntax error"), None),
    (errors.ReadOnlySqlTransaction("cannot execute INSERT in a read-only transaction"), None),
    (ValueError("anything else"), None),
])
def test_failures_are_sorted_into_the_two_reasons(exc: BaseException, expected) -> None:
    assert unavailable_error(exc) is expected


def _settings(**fields) -> Settings:
    return Settings(**{"dsn": DSN, "user": "app_readonly", **fields})


@pytest.mark.parametrize("failure, expected", [
    (PoolTimeout(f"couldn't get a connection: {MARKER}"), DatabaseUnavailable),
    (errors.UndefinedTable(f'relation "{MARKER}" does not exist'), ReadSurfaceUnavailable),
])
def test_a_translated_failure_carries_no_database_text(failure, expected, monkeypatch, caplog) -> None:
    source = ReadDatabase(_settings())

    @contextmanager
    def failing_connection(timeout=None):
        raise failure
        yield  # pragma: no cover

    monkeypatch.setattr(source.pool, "connection", failing_connection)
    with caplog.at_level(logging.WARNING, logger="people_pubs.api.database"):
        with pytest.raises(expected) as raised:
            source.check()
    assert str(raised.value) == "" and raised.value.__suppress_context__
    assert MARKER not in caplog.text
    assert f"{expected.reason}: {type(failure).__name__}" in caplog.text


def test_an_unexpected_failure_passes_through_unchanged(monkeypatch) -> None:
    source = ReadDatabase(_settings())

    @contextmanager
    def failing_connection(timeout=None):
        raise errors.SyntaxError("syntax error")
        yield  # pragma: no cover

    monkeypatch.setattr(source.pool, "connection", failing_connection)
    with pytest.raises(errors.SyntaxError):
        source.list_publications(after=0, limit=1)


# --- the pool ---------------------------------------------------------------

def test_every_session_is_read_only_with_a_statement_timeout_and_custom_plans_that_win() -> None:
    kwargs = connection_kwargs(_settings(
        dsn=DSN + " options='-c default_transaction_read_only=off -c statement_timeout=0 "
                  "-c plan_cache_mode=force_generic_plan'",
        statement_timeout_ms=1500,
    ))
    options = kwargs["options"].split(" -c ")
    # A later -c wins, so the service's settings come last.
    assert options[-3:] == ["default_transaction_read_only=on", "statement_timeout=1500",
                            "plan_cache_mode=force_custom_plan"]
    assert kwargs["options"].startswith("-c default_transaction_read_only=off")
    assert kwargs["autocommit"] is True


def test_the_connection_settings_are_complete_and_keep_the_password_separate() -> None:
    kwargs = connection_kwargs(_settings(password=MARKER, db_wait_seconds=0.5))
    assert kwargs["password"] == MARKER
    assert kwargs["connect_timeout"] == 2, "libpq waits at least two seconds"
    assert kwargs["application_name"] == APPLICATION_NAME
    assert kwargs["options"] == ("-c default_transaction_read_only=on -c statement_timeout=5000 "
                                 "-c plan_cache_mode=force_custom_plan")
    assert "password" not in connection_kwargs(_settings())
    assert connection_kwargs(_settings(db_wait_seconds=7.2))["connect_timeout"] == 8
    named = connection_kwargs(_settings(dsn=DSN + " application_name=reader"))
    assert "application_name" not in named, "a name the connection string sets is kept"


def test_the_pool_starts_empty_bounded_and_without_the_password_in_its_connection_string() -> None:
    source = ReadDatabase(_settings(password=MARKER, pool_size=3, db_wait_seconds=1.5))
    pool = source.pool
    assert (pool.min_size, pool.max_size, pool.timeout) == (0, 3, 1.5)
    assert pool.name == APPLICATION_NAME
    assert pool.conninfo == DSN and MARKER not in pool.conninfo
    assert pool.kwargs == connection_kwargs(_settings(password=MARKER, pool_size=3, db_wait_seconds=1.5))
    assert pool.reconnect_timeout == database.RECONNECT_TIMEOUT_SECONDS
    assert pool.closed, "the pool opens with the service, not before"


# --- logging, environment and server configuration -------------------------

@pytest.fixture
def root_logging() -> Iterator[None]:
    """Restores the logging configuration a test changes."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    pool_level = logging.getLogger("psycopg.pool").level
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("psycopg.pool").setLevel(pool_level)


def test_the_password_is_masked_in_messages_arguments_and_tracebacks(root_logging) -> None:
    stream = io.StringIO()
    server.configure_logging("INFO", [MARKER], stream=stream)
    logging.getLogger("psycopg.pool").warning("error connecting: password %s rejected", MARKER)
    logging.getLogger("people_pubs.api").info(f"literal {MARKER} in the message")
    try:
        raise RuntimeError(f"failure mentioning {MARKER}")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    text = stream.getvalue()
    assert MARKER not in text
    assert text.count(server.MASK) == 3
    assert "Traceback" in text and "RuntimeError" in text


def test_routine_pool_messages_are_not_logged(root_logging) -> None:
    stream = io.StringIO()
    server.configure_logging("INFO", [], stream=stream)
    logging.getLogger("psycopg.pool").info("connection requested from 'people-pubs-api'")
    logging.getLogger("people_pubs.api").info("kept")
    assert stream.getvalue().count("\n") == 1 and "kept" in stream.getvalue()


def test_libpq_settings_are_removed_from_the_service_environment() -> None:
    environ = {"PGHOST": "db", "PGPASSWORD": MARKER, "PGSERVICEFILE": "/dev/null", "PGOPTIONS": "-c x=y",
               "PATH": "/usr/bin", "PEOPLE_PUBS_API_DSN": DSN, "APP_PGLIKE": "kept"}
    assert server.remove_libpq_settings(environ) == ["PGHOST", "PGOPTIONS", "PGPASSWORD", "PGSERVICEFILE"]
    assert environ == {"PATH": "/usr/bin", "PEOPLE_PUBS_API_DSN": DSN, "APP_PGLIKE": "kept"}


def test_the_server_configuration() -> None:
    app = create_app(ReadDatabase(_settings()))
    config = server.server_config(app, _settings(host="0.0.0.0", port=8123))
    assert (config.host, config.port, config.uds) == ("0.0.0.0", 8123, None)
    assert config.lifespan == "on" and config.log_config is None
    assert config.proxy_headers is False and config.server_header is False
    assert config.timeout_graceful_shutdown == server.GRACEFUL_SHUTDOWN_SECONDS < 10
    assert config.limit_concurrency == server.MAX_CONCURRENCY
    assert (config.http, config.ws, config.loop) == ("h11", "none", "asyncio")
    unix = server.server_config(app, _settings(unix_socket="/run/api/api.sock"))
    assert unix.uds == "/run/api/api.sock"


def test_the_service_imports_no_ingestion_configuration_or_provider_code() -> None:
    code = (
        "import sys, people_pubs.api.server; "
        "print(' '.join(sorted(name for name in sys.modules if name.split('.')[0] in ('people_pubs', 'httpx'))))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=DB_DIR, env=_child_environment(),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    # people_pubs.password_file is the shared reader of password files, and
    # people_pubs.connection_security the connection options shared with
    # ingestion. The shared schema contract imports no ingestion configuration
    # or provider code either.
    assert proc.stdout.split() == [
        "people_pubs", "people_pubs.api", "people_pubs.api.app", "people_pubs.api.database",
        "people_pubs.api.server", "people_pubs.api.settings", "people_pubs.connection_security",
        "people_pubs.password_file", "people_pubs.schema",
    ]


# --- the server process ------------------------------------------------------

def _child_environment(**extra: str) -> dict:
    """The test environment, network guard included, with the package on the
    path and no libpq settings but those a test adds."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
    env["PYTHONPATH"] = os.pathsep.join(part for part in (env.get("PYTHONPATH"), str(DB_DIR)) if part)
    env.update(extra)
    return env


class Service:
    """`python -m people_pubs.api` on a Unix-domain socket in tmp_path."""

    def __init__(self, tmp_path: Path, **extra: str) -> None:
        self.socket = tmp_path / "api.sock"
        self.log = tmp_path / "service.log"
        settings = {
            # Never contacted: the service does not connect until a request needs it.
            "PEOPLE_PUBS_API_DSN": "host=db.example.invalid dbname=people_db user=app_readonly",
            "PEOPLE_PUBS_API_UNIX_SOCKET": str(self.socket),
        }
        env = _child_environment(**{**settings, **extra})
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen([sys.executable, "-m", "people_pubs.api"], cwd=tmp_path, env=env,
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)

    def wait_until_listening(self, seconds: float = 30) -> None:
        deadline = time.monotonic() + seconds
        while not (self.socket.exists() and "Uvicorn running on unix socket" in self.output()):
            assert self.proc.poll() is None, self.output()
            assert time.monotonic() < deadline, self.output()
            time.sleep(0.05)

    def get(self, path: str) -> httpx.Response:
        transport = httpx.HTTPTransport(uds=str(self.socket))
        with httpx.Client(transport=transport, base_url="http://service.test", trust_env=False, timeout=10) as client:
            return client.get(path)

    def stop(self, sig: int, seconds: float = 20) -> int:
        self.proc.send_signal(sig)
        return self.proc.wait(timeout=seconds)

    def output(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=20)


@pytest.fixture
def service(tmp_path: Path):
    started = []

    def start(**extra: str) -> Service:
        started.append(Service(tmp_path, **extra))
        return started[-1]

    yield start
    for each in started:
        each.kill()


def test_the_service_starts_without_a_database_and_answers_liveness(service, tmp_path: Path) -> None:
    password_file = tmp_path / "password"
    password_file.write_text(MARKER + "\n", encoding="utf-8")
    running = service(PEOPLE_PUBS_API_DB_PASSWORD_FILE=str(password_file), PGHOST="db.example.invalid",
                      PGPASSWORD=MARKER)
    running.wait_until_listening()
    response = running.get("/livez")
    assert response.status_code == 200 and response.json() == {"status": "alive"}
    assert running.stop(signal.SIGTERM) == -signal.SIGTERM
    log = running.output()
    assert "ignoring libpq settings in the environment: PGHOST, PGPASSWORD" in log
    assert "as database user app_readonly" in log
    assert "Application shutdown complete" in log and "Traceback" not in log
    assert MARKER not in log


def test_sigint_stops_it_gracefully_with_status_130_and_removes_its_socket(service) -> None:
    running = service()
    running.wait_until_listening()
    started = time.monotonic()
    assert running.stop(signal.SIGINT) == server.INTERRUPTED
    assert time.monotonic() - started < server.GRACEFUL_SHUTDOWN_SECONDS + 5
    assert "Application shutdown complete" in running.output() and "Traceback" not in running.output()
    assert not running.socket.exists()


def test_a_configuration_error_exits_with_2_and_does_not_repeat_the_value(tmp_path: Path) -> None:
    env = _child_environment(PEOPLE_PUBS_API_DSN=f"postgresql://app_readonly:{MARKER}@db/people_db")
    proc = subprocess.run([sys.executable, "-m", "people_pubs.api"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == server.CONFIGURATION_ERROR
    assert "configuration error: PEOPLE_PUBS_API_DSN must not contain a password" in proc.stderr
    assert MARKER not in proc.stderr + proc.stdout and "Traceback" not in proc.stderr


def test_an_address_in_use_exits_with_3(service) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        running = service(PEOPLE_PUBS_API_UNIX_SOCKET="", PEOPLE_PUBS_API_PORT=str(taken.getsockname()[1]))
        assert running.proc.wait(timeout=30) == server.STARTUP_FAILURE, running.output()
    assert "Traceback" not in running.output()


def test_a_service_that_cannot_listen_exits_with_3_and_leaves_what_was_there(service, tmp_path: Path) -> None:
    # A regular file where the socket should go: the bind fails, and the
    # clean-up after the failed start must not delete what is not a socket.
    (tmp_path / "api.sock").write_text("an operator's file, not a socket\n", encoding="utf-8")
    running = service()
    assert running.proc.wait(timeout=30) == server.STARTUP_FAILURE, running.output()
    assert running.socket.read_text(encoding="utf-8") == "an operator's file, not a socket\n"
