"""
people_pubs.api.database

The read service's database access: one pool of read-only sessions and fixed
queries over the serving snapshots of version 1 of the read API, which
schema change 0008 creates and biblio.refresh_serving_snapshots() refreshes:

  biblio.api_v1_publications        the canonical publications
  biblio.api_v1_publication_people  (publication, internal author)
  biblio.api_v1_people              the roster's internal people
  biblio.api_v1_coverage            source coverage, (metric, value)

Each query is composed from fixed fragments, chosen by which filters a
request gives; every value is bound as a parameter, never written into the
SQL. Pages are read by keyset: the rows with an id greater than after, in
ascending id order, at most limit of them.

Every session the pool opens runs with default_transaction_read_only=on, the
configured statement_timeout and plan_cache_mode=force_custom_plan, after
any options the connection string sets, so none of them can be configured
away: even a role that could write cannot write through the service, and a
statement the driver has prepared is still planned for each request's
values, so a filter on a rare source family or year is not read with a plan
made for a common one. The pool starts empty and opens connections when a
request needs one, at most PEOPLE_PUBS_API_POOL_SIZE, and a request waits at
most PEOPLE_PUBS_API_DB_WAIT_SECONDS for one. A connection the server has
dropped, after a restart for example, is noticed when it is taken from the
pool and replaced.

The server has to authenticate every session by SCRAM, or, when the service
has no password, may not ask for any authentication, and GSSAPI encryption is
not negotiated, unless the connection string sets require_auth or gssencmode
(people_pubs.connection_security).

Failures reach the HTTP layer as one of two exceptions, whose reason is what
the service reports:

  DatabaseUnavailable     no usable connection in time, or the query ran
                          out of time: "database_unavailable"
  ReadSurfaceUnavailable  connected, but a snapshot, a column the service
                          reads or the privilege to read it is missing, or
                          a snapshot has not been populated:
                          "read_surface_unavailable"

Neither carries the database's message; the failure is logged by exception
class and SQLSTATE only.
"""
from __future__ import annotations

import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple, Type

import psycopg
from psycopg import errors, sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from people_pubs import connection_security, schema
from people_pubs.api.settings import Settings, parse_dsn

LOGGER = logging.getLogger(__name__)

#: The serving snapshots the service reads.
PUBLICATIONS = ("biblio", "api_v1_publications")
PUBLICATION_PEOPLE = ("biblio", "api_v1_publication_people")
PEOPLE = ("biblio", "api_v1_people")
COVERAGE = ("biblio", "api_v1_coverage")
SNAPSHOTS = (PUBLICATIONS, PUBLICATION_PEOPLE, PEOPLE, COVERAGE)
#: The columns a publication, a person and source coverage are served from.
PUBLICATION_COLUMNS = ("pub_id", "doi", "title", "year", "venue", "title_source", "year_source", "venue_source",
                       "internal_authors", "sources")
PERSON_COLUMNS = ("person_id", "display_name", "orcid")
COVERAGE_COLUMNS = ("metric", "value")
#: Also the pool's name in log messages; shows in pg_stat_activity.
APPLICATION_NAME = "people-pubs-api"
#: How long the pool keeps retrying a connection it could not open before it
#: gives up; the next request that needs a connection then starts afresh.
RECONNECT_TIMEOUT_SECONDS = 10.0
#: How long closing the pool waits for its worker threads.
CLOSE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class PublicationFilters:
    """The filters of a page of publications, combined with AND; None leaves
    one out. person is an internal person's id; source a source family."""

    year_from: Optional[int] = None
    year_to: Optional[int] = None
    doi: Optional[str] = None
    person: Optional[int] = None
    source: Optional[str] = None


_PUBLICATION_SELECT = sql.SQL(", ").join(sql.Identifier("v", name) for name in PUBLICATION_COLUMNS)
_PERSON_SELECT = sql.SQL(", ").join(sql.Identifier("p", name) for name in PERSON_COLUMNS)
_COVERAGE_SELECT = sql.SQL(", ").join(sql.Identifier("c", name) for name in COVERAGE_COLUMNS)
_PUBLICATIONS = sql.SQL("{} v").format(sql.Identifier(*PUBLICATIONS))
_PUBLICATION_PEOPLE = sql.SQL("{} l").format(sql.Identifier(*PUBLICATION_PEOPLE))
_PEOPLE = sql.SQL("{} p").format(sql.Identifier(*PEOPLE))
_COVERAGE = sql.SQL("{} c").format(sql.Identifier(*COVERAGE))

#: The fragments of a page of publications. Without the person filter the
#: page is read from the publications by their id; with it, from that
#: person's (publication, person) rows by their unique index, joined to the
#: publications.
_FROM_PUBLICATIONS = (_PUBLICATIONS, sql.SQL("v.pub_id"))
_FROM_PERSON = (sql.SQL("{} JOIN {} ON v.pub_id = l.pub_id").format(_PUBLICATION_PEOPLE, _PUBLICATIONS),
                sql.SQL("l.pub_id"))
_PUBLICATION_CONDITIONS = (
    ("person", sql.SQL("l.person_id = %(person)s")),
    ("year_from", sql.SQL("v.year >= %(year_from)s")),
    ("year_to", sql.SQL("v.year <= %(year_to)s")),
    ("doi", sql.SQL("lower(v.doi) = lower(%(doi)s)")),
    ("source", sql.SQL("v.source_families @> ARRAY[%(source)s]::text[]")),
)

GET_PUBLICATION = sql.SQL("SELECT {} FROM {} WHERE v.pub_id = %(id)s").format(_PUBLICATION_SELECT, _PUBLICATIONS)
LIST_PEOPLE = sql.SQL(
    "SELECT {} FROM {} WHERE p.person_id > %(after)s ORDER BY p.person_id LIMIT %(limit)s"
).format(_PERSON_SELECT, _PEOPLE)
#: The people holding an ORCID iD: any of their iDs, not only the one served.
LIST_PEOPLE_BY_ORCID = sql.SQL(
    "SELECT {} FROM {} WHERE p.person_id > %(after)s AND p.orcids @> ARRAY[%(orcid)s]::text[] "
    "ORDER BY p.person_id LIMIT %(limit)s"
).format(_PERSON_SELECT, _PEOPLE)
GET_PERSON = sql.SQL("SELECT {} FROM {} WHERE p.person_id = %(id)s").format(_PERSON_SELECT, _PEOPLE)
GET_COVERAGE = sql.SQL("SELECT {} FROM {}").format(_COVERAGE_SELECT, _COVERAGE)

#: Readiness: for each snapshot, every column any query reads from it, the
#: filters' included, as the service's role, without reading a row. Fails on
#: a missing schema, relation or column, a missing privilege and an
#: unpopulated snapshot alike.
CHECK_SNAPSHOTS = (
    sql.SQL("SELECT {}, v.source_families FROM {} LIMIT 0").format(_PUBLICATION_SELECT, _PUBLICATIONS),
    sql.SQL("SELECT l.pub_id, l.person_id FROM {} LIMIT 0").format(_PUBLICATION_PEOPLE),
    sql.SQL("SELECT {}, p.orcids FROM {} LIMIT 0").format(_PERSON_SELECT, _PEOPLE),
    sql.SQL("SELECT {} FROM {} LIMIT 0").format(_COVERAGE_SELECT, _COVERAGE),
)


def list_publications_query(filters: PublicationFilters) -> Tuple[sql.Composed, Tuple[str, ...]]:
    """The query of a page of publications with these filters, and the names
    of the filter parameters it binds besides after and limit."""
    relation, key = _FROM_PERSON if filters.person is not None else _FROM_PUBLICATIONS
    conditions = [sql.SQL("{} > %(after)s").format(key)]
    names = []
    for name, condition in _PUBLICATION_CONDITIONS:
        if getattr(filters, name) is not None:
            conditions.append(condition)
            names.append(name)
    query = sql.SQL("SELECT {columns} FROM {relation} WHERE {conditions} ORDER BY {key} LIMIT %(limit)s").format(
        columns=_PUBLICATION_SELECT, relation=relation, conditions=sql.SQL(" AND ").join(conditions), key=key)
    return query, tuple(names)


class ReadUnavailable(Exception):
    """The service cannot read what it serves right now."""

    reason = "database_unavailable"


class DatabaseUnavailable(ReadUnavailable):
    reason = "database_unavailable"


class ReadSurfaceUnavailable(ReadUnavailable):
    reason = "read_surface_unavailable"


class SchemaUnavailable(ReadUnavailable):
    """A schema refusal safe to show to the operator."""

    def __init__(self, refusal: schema.Refused) -> None:
        super().__init__(str(refusal))
        self.reason = refusal.reason


# Connected, but what the service reads is missing, not readable by its role,
# or not populated (SQLSTATE 55000, for a snapshot created WITH NO DATA).
_READ_SURFACE_ERRORS = (
    errors.InvalidSchemaName,
    errors.UndefinedTable,
    errors.UndefinedColumn,
    errors.InsufficientPrivilege,
    errors.ObjectNotInPrerequisiteState,
)


def unavailable_error(exc: BaseException) -> Optional[Type[ReadUnavailable]]:
    """Which of the two failures exc is, or None if it is neither."""
    if isinstance(exc, _READ_SURFACE_ERRORS):
        return ReadSurfaceUnavailable
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        # Covers the pool's timeout, a closed pool, a statement timeout
        # (QueryCanceled), a server shutting down and a dropped connection.
        return DatabaseUnavailable
    return None


def connection_kwargs(settings: Settings) -> Dict[str, Any]:
    """What the pool adds to the connection string for every connection."""
    params = parse_dsn(settings.dsn)
    session = (
        "-c default_transaction_read_only=on "
        f"-c statement_timeout={settings.statement_timeout_ms} "
        "-c plan_cache_mode=force_custom_plan"
    )
    # A later -c wins, so these come after any options the string sets.
    options = " ".join(part for part in (str(params.get("options") or "").strip(), session) if part)
    kwargs: Dict[str, Any] = {
        "options": options,
        # libpq waits at least two seconds whatever is set.
        "connect_timeout": max(2, math.ceil(settings.db_wait_seconds)),
        "autocommit": True,
        "row_factory": dict_row,
    }
    if not params.get("application_name"):
        kwargs["application_name"] = APPLICATION_NAME
    if settings.password is not None:
        # A keyword argument, not part of the stored connection string.
        kwargs["password"] = settings.password
    # SCRAM with a password, no authentication at all without one, and no
    # GSSAPI encryption, unless the connection string chooses otherwise. The
    # service reads no PG* variable, so only the string can.
    required = connection_security.SCRAM if settings.password is not None else connection_security.NO_AUTHENTICATION
    kwargs.update(connection_security.defaults(params, {}, required))
    return kwargs


def _reconnect_failed(pool: ConnectionPool) -> None:
    LOGGER.warning(
        "no database connection could be opened for %gs; the next request that needs one tries again",
        RECONNECT_TIMEOUT_SECONDS,
    )


class ReadDatabase:
    """The service's database: a pool of read-only sessions and its queries."""

    def __init__(self, settings: Settings) -> None:
        self._pool = ConnectionPool(
            settings.dsn,
            kwargs=connection_kwargs(settings),
            min_size=0,
            max_size=settings.pool_size,
            open=False,
            timeout=settings.db_wait_seconds,
            reconnect_timeout=RECONNECT_TIMEOUT_SECONDS,
            reconnect_failed=_reconnect_failed,
            check=ConnectionPool.check_connection,
            name=APPLICATION_NAME,
        )

    @property
    def pool(self) -> ConnectionPool:
        return self._pool

    def open(self) -> None:
        """Start accepting requests; connections open when they are needed."""
        self._pool.open(wait=False)

    def close(self) -> None:
        self._pool.close(timeout=CLOSE_TIMEOUT_SECONDS)

    def check(self) -> None:
        """Raise ReadUnavailable unless a connection is available in time and
        every serving snapshot can be read with it."""
        with self._session() as conn:
            for query in CHECK_SNAPSHOTS:
                conn.execute(query)

    def list_publications(self, *, after: int, limit: int,
                          filters: PublicationFilters = PublicationFilters()) -> List[Dict[str, Any]]:
        """Up to limit publication rows matching filters, with a pub_id greater
        than after, by pub_id."""
        query, names = list_publications_query(filters)
        params = {"after": after, "limit": limit, **{name: getattr(filters, name) for name in names}}
        with self._session() as conn:
            return conn.execute(query, params).fetchall()

    def get_publication(self, pub_id: int) -> Optional[Dict[str, Any]]:
        """The row of the canonical publication pub_id, or None."""
        with self._session() as conn:
            return conn.execute(GET_PUBLICATION, {"id": pub_id}).fetchone()

    def list_people(self, *, after: int, limit: int, orcid: Optional[str] = None) -> List[Dict[str, Any]]:
        """Up to limit internal people, holding orcid if it is given, with a
        person_id greater than after, by person_id."""
        query, params = LIST_PEOPLE, {"after": after, "limit": limit}
        if orcid is not None:
            query, params = LIST_PEOPLE_BY_ORCID, {**params, "orcid": orcid}
        with self._session() as conn:
            return conn.execute(query, params).fetchall()

    def get_person(self, person_id: int) -> Optional[Dict[str, Any]]:
        """The row of the internal person person_id, or None."""
        with self._session() as conn:
            return conn.execute(GET_PERSON, {"id": person_id}).fetchone()

    def coverage(self) -> List[Dict[str, Any]]:
        """The (metric, value) rows of source coverage."""
        with self._session() as conn:
            return conn.execute(GET_COVERAGE).fetchall()

    @contextmanager
    def _session(self) -> Iterator[psycopg.Connection]:
        try:
            with self._pool.connection() as conn:
                try:
                    schema.check_supported(conn)
                except schema.Refused as exc:
                    LOGGER.warning("%s: %s", exc.reason, exc)
                    raise SchemaUnavailable(exc) from None
                yield conn
        except Exception as exc:
            failure = unavailable_error(exc)
            if failure is None:
                raise
            sqlstate = getattr(exc, "sqlstate", None)
            LOGGER.warning(
                "%s: %s%s", failure.reason, type(exc).__name__, f" (SQLSTATE {sqlstate})" if sqlstate else ""
            )
            raise failure() from None
