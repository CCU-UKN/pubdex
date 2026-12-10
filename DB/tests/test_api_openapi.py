"""The read API's OpenAPI document against the service, offline.

DB/people_pubs/api/openapi.json is the contract of the read API. These tests
check the document's structure (OpenAPI 3.1 with JSON Schema 2020-12: every
schema valid, every reference resolved), that it names exactly the routes,
query parameters, limits and error codes the service has -- read from the
service's own tables, never copied here -- and that every response of the
offline stand-in, errors included, is one the document allows for that
route and status. tests/integration/test_api_integration.py checks every
response of the service on a real database with assert_conforms() too.

Nothing here reads an OpenAPI library or the OpenAPI meta-schema: jsonschema
validates the document's schemas, through a registry that holds the whole
document under one URI. The document leaves its objects open, so that a
later version may add a field without breaking a client that validates; the
responses are validated against a strict copy, which closes every object to
its documented fields, so that a field the service serves but the document
does not name fails here.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import httpx
import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from starlette.exceptions import HTTPException
from starlette.routing import Route

import people_pubs.api.app as api_app
from people_pubs import schema
from people_pubs.api.app import (
    ID,
    PEOPLE_PARAMETERS,
    PUBLICATION_PARAMETERS,
    UNAVAILABLE_MESSAGES,
    Text,
    WholeNumber,
    create_app,
    openapi_document,
    unknown_parameter_message,
)
from people_pubs.api.database import DatabaseUnavailable, ReadSurfaceUnavailable, SchemaUnavailable
from tests.test_api_app import COVERAGE_ROWS, StandInSource, a_source, call, person, publication

DB_DIR = Path(__file__).resolve().parents[1]
DOCUMENT_FILE = DB_DIR / "people_pubs" / "api" / "openapi.json"
URI = "urn:pubdex:openapi"
JSON = "application/json"
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
#: Each served path and the parameters it takes, in the order the service checks them.
ROUTE_PARAMETERS = {
    "/v1/publications": PUBLICATION_PARAMETERS,
    "/v1/publications/{id}": (ID,),
    "/v1/people": PEOPLE_PARAMETERS,
    "/v1/people/{id}": (ID,),
    "/v1/coverage": (),
    "/v1/openapi.json": (),
    "/livez": (),
    "/readyz": (),
}
#: The packages only development and testing need; none of them may reach the
#: runtime lock, which is all the image installs.
DEV_ONLY = {"attrs", "jsonschema", "jsonschema-specifications", "pytest", "pyyaml", "referencing", "rpds-py"}


def _no_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    keys = [key for key, _ in pairs]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    assert not duplicates, f"duplicate keys {duplicates}"
    return dict(pairs)


def _closed(node: Any) -> Any:
    """node with every object schema closed to the properties it names."""
    if isinstance(node, dict):
        node = {key: _closed(value) for key, value in node.items()}
        kinds = node.get("type")
        if "properties" in node and (kinds == "object" or isinstance(kinds, list) and "object" in kinds):
            node.setdefault("additionalProperties", False)
    elif isinstance(node, list):
        node = [_closed(value) for value in node]
    return node


DOCUMENT: Dict[str, Any] = json.loads(DOCUMENT_FILE.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_keys)
REGISTRY = Registry().with_resource(URI, Resource.from_contents(DOCUMENT, default_specification=DRAFT202012))
RESOLVER = REGISTRY.resolver(base_uri=URI)
#: The document with every object closed, which the responses are validated against.
STRICT = _closed(copy.deepcopy(DOCUMENT))
STRICT_REGISTRY = Registry().with_resource(URI, Resource.from_contents(STRICT, default_specification=DRAFT202012))


def escape(token: str) -> str:
    """A JSON Pointer reference token (RFC 6901)."""
    return token.replace("~", "~0").replace("/", "~1")


def resolve(node: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """node, or the object its $ref names, and that object's pointer ("" when inline)."""
    if "$ref" not in node:
        return node, ""
    reference = node["$ref"]
    return RESOLVER.lookup(reference).contents, reference.split("#", 1)[1]


def validator(pointer: str, strict: bool = True) -> Draft202012Validator:
    """A validator for the schema at pointer in the strict copy, or in the
    document as published."""
    return Draft202012Validator({"$ref": f"{URI}#{pointer}"}, registry=STRICT_REGISTRY if strict else REGISTRY)


def walk(node: Any, pointer: str = "") -> Iterator[Tuple[str, Any]]:
    """Every value in the document with its pointer."""
    yield pointer, node
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, f"{pointer}/{escape(key)}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{pointer}/{index}")


def operations() -> Iterator[Tuple[str, str, Dict[str, Any]]]:
    for path, item in DOCUMENT["paths"].items():
        for method, operation in item.items():
            if method in HTTP_METHODS:
                yield path, method, operation


def schema_pointers() -> List[str]:
    """Every schema the document holds outside the components' schemas:
    those of the media types, parameters and headers."""
    pointers = []
    for pointer, node in walk(DOCUMENT):
        if pointer.startswith("/components/schemas/"):
            continue
        if isinstance(node, dict) and isinstance(node.get("schema"), dict) and (
                "/content/" in pointer or "name" in node or "/headers/" in pointer):
            pointers.append(f"{pointer}/schema")
    return pointers


def _path_pattern(path: str) -> "re.Pattern[str]":
    return re.compile(re.sub(r"\\\{[a-z_]+\\\}", "[^/]+", re.escape(path)))


PATH_PATTERNS = [(_path_pattern(path), path) for path in DOCUMENT["paths"]]


def documented_response(method: str, target: str, status: int) -> Tuple[Dict[str, Any], str]:
    """The response object the document gives for this request and status,
    with the pointer of the object it is."""
    path = target.split("?", 1)[0]
    documented = next((template for pattern, template in PATH_PATTERNS if pattern.fullmatch(path)), None)
    if status == 405:
        return resolve({"$ref": "#/components/responses/MethodNotAllowed"})
    if documented is None:
        assert status == 404, f"{target}: no documented path, but status {status}"
        return resolve({"$ref": "#/components/responses/NotFound"})
    operation = DOCUMENT["paths"][documented][method.lower()]
    responses = operation["responses"]
    assert str(status) in responses, f"{method} {documented}: status {status} is not documented"
    response, pointer = resolve(responses[str(status)])
    if not pointer:
        pointer = f"/paths/{escape(documented)}/{method.lower()}/responses/{status}"
    return response, pointer


def assert_conforms(method: str, target: str, response: httpx.Response) -> None:
    """The response is one the document allows for this request: its status
    is documented for the route, its headers have their documented values,
    and its body validates against the documented schema (HEAD: no body)."""
    documented, pointer = documented_response(method, target, response.status_code)
    for name, header in documented.get("headers", {}).items():
        header, _ = resolve(header)
        assert name.lower() in response.headers, f"{target}: no {name} header"
        if "const" in header["schema"]:
            assert response.headers[name] == header["schema"]["const"], f"{target}: {name}"
    assert response.headers["content-type"] == JSON, target
    if method == "HEAD":
        assert response.content == b"", target
        return
    assert set(documented["content"]) == {JSON}
    validator(f"{pointer}/content/{escape(JSON)}/schema").validate(response.json())


def request(source: StandInSource, target: str, method: str = "GET") -> httpx.Response:
    """The response to the request, after checking it conforms."""
    response = call(create_app(source), method, target)
    assert_conforms(method, target, response)
    return response


# --- the document as a document ---------------------------------------------------

def test_the_file_is_one_json_object_without_duplicate_keys() -> None:
    text = DOCUMENT_FILE.read_text(encoding="utf-8")
    assert text.endswith("}\n") and text.isascii()
    assert isinstance(DOCUMENT, dict)


def test_it_is_an_openapi_3_1_document_without_a_server() -> None:
    assert DOCUMENT["openapi"] == "3.1.0"
    assert DOCUMENT["jsonSchemaDialect"] == "https://json-schema.org/draft/2020-12/schema"
    assert DOCUMENT["info"]["title"] == "PubDex read API"
    # The version of the description, not of a release.
    assert DOCUMENT["info"]["version"] == "1.0.0"
    assert set(DOCUMENT) == {"openapi", "jsonSchemaDialect", "info", "paths", "components"}
    for pointer, node in walk(DOCUMENT):
        assert not (isinstance(node, dict) and "servers" in node), f"{pointer} names a server"
    assert set(DOCUMENT["components"]) == {"schemas", "parameters", "responses", "headers"}


def test_every_operation_has_a_unique_id_and_responses() -> None:
    ids = [operation["operationId"] for _, _, operation in operations()]
    assert len(ids) == len(set(ids))
    for path, method, operation in operations():
        assert operation["responses"], f"{method} {path}"
        assert operation["summary"] and operation["description"], f"{method} {path}"
        for status in operation["responses"]:
            assert re.fullmatch(r"[1-5][0-9][0-9]", status), f"{method} {path}: {status}"


def test_every_parameter_is_in_the_query_or_the_path_with_a_schema() -> None:
    for path, item in DOCUMENT["paths"].items():
        for method, operation in item.items():
            if method in HTTP_METHODS:
                assert "parameters" not in operation, "parameters belong to the path item"
        names = []
        for reference in item.get("parameters", ()):
            parameter, _ = resolve(reference)
            assert parameter["in"] in ("query", "path"), parameter
            assert parameter["schema"]["type"] in ("integer", "string"), parameter
            names.append(parameter["name"])
            if parameter["in"] == "path":
                assert parameter["required"] is True and f"{{{parameter['name']}}}" in path
            else:
                assert parameter["required"] is False
        assert len(names) == len(set(names)), path
        assert set(re.findall(r"\{([a-z_]+)\}", path)) <= set(names), path


def test_every_schema_is_a_valid_draft_2020_12_schema() -> None:
    for name, component in DOCUMENT["components"]["schemas"].items():
        Draft202012Validator.check_schema(component)
    pointers = schema_pointers()
    assert len(pointers) >= 20
    for pointer in pointers:
        node = RESOLVER.lookup(f"#{pointer}").contents
        Draft202012Validator.check_schema(node)


def test_every_reference_resolves() -> None:
    references = {node["$ref"] for _, node in walk(DOCUMENT) if isinstance(node, dict) and "$ref" in node}
    assert references
    for reference in sorted(references):
        assert reference.startswith("#/components/"), reference
        RESOLVER.lookup(reference)


def test_every_component_is_used() -> None:
    references = {node["$ref"] for _, node in walk(DOCUMENT) if isinstance(node, dict) and "$ref" in node}
    for kind, components in DOCUMENT["components"].items():
        for name in components:
            if (kind, name) == ("responses", "MethodNotAllowed"):
                continue  # Answers the methods no operation documents.
            assert f"#/components/{kind}/{name}" in references, f"{kind}/{name}"


def test_objects_are_open_as_published_and_the_strict_copy_closes_every_one() -> None:
    # A later version may add a field; a client that validates with this one
    # has to keep working.
    assert not [pointer for pointer, node in walk(DOCUMENT) if isinstance(node, dict) and "additionalProperties" in node]
    closed = [pointer for pointer, node in walk(STRICT) if isinstance(node, dict) and "additionalProperties" in node]
    assert len(closed) >= 14
    served = api_app.publication_item(publication(1))
    validator("/components/schemas/Publication", strict=False).validate({**served, "added_later": 1})


def test_every_example_is_valid_for_its_schema() -> None:
    examples = 0
    for name, component in DOCUMENT["components"]["schemas"].items():
        for example in component.get("examples", ()):
            validator(f"/components/schemas/{name}").validate(example)
            examples += 1
    for name, parameter in DOCUMENT["components"]["parameters"].items():
        if "example" in parameter:
            validator(f"/components/parameters/{name}/schema").validate(parameter["example"])
            assert api_app.__dict__[name.upper()].parse(parameter["example"]) == parameter["example"]
            examples += 1
    assert examples >= 10


def test_the_schemas_refuse_what_the_service_never_serves() -> None:
    # A key that is not documented, one that is missing, and a wrong type.
    item = publication(1)
    served = api_app.publication_item(item)
    publication_schema = validator("/components/schemas/Publication")
    publication_schema.validate(served)
    for broken in ({**served, "extra": 1}, {key: value for key, value in served.items() if key != "sources"},
                   {**served, "title": None}, {**served, "field_provenance": {"title": None, "year": None}},
                   {**served, "field_provenance": {**served["field_provenance"], "title": "crossref"}}):
        with pytest.raises(ValidationError):
            publication_schema.validate(broken)
    # A code at the wrong status.
    with pytest.raises(ValidationError):
        validator(f"/components/responses/BadRequest/content/{escape(JSON)}/schema").validate(
            {"error": {"code": "not_found", "message": "no such resource"}})
    with pytest.raises(ValidationError):
        validator(f"/components/responses/NotFound/content/{escape(JSON)}/schema").validate(
            {"error": {"code": "not_found", "message": "something else"}})


# --- the document against the service --------------------------------------------

def test_the_routes_served_are_the_paths_documented_each_with_get_and_head() -> None:
    routes = [route for route in create_app(a_source()).routes if isinstance(route, Route)]
    assert {route.path for route in routes} == set(DOCUMENT["paths"]) == set(ROUTE_PARAMETERS)
    for route in routes:
        assert route.methods == {"GET", "HEAD"}, route.path
        assert {method for method in DOCUMENT["paths"][route.path] if method in HTTP_METHODS} == {"get", "head"}


@pytest.mark.parametrize("path", sorted(ROUTE_PARAMETERS))
def test_each_route_documents_exactly_the_parameters_it_takes_with_their_limits(path: str) -> None:
    documented = [resolve(reference)[0] for reference in DOCUMENT["paths"][path].get("parameters", ())]
    expected = ROUTE_PARAMETERS[path]
    assert [parameter["name"] for parameter in documented] == [parameter.name for parameter in expected]
    for parameter, served in zip(documented, expected):
        schema_ = parameter["schema"]
        if isinstance(served, WholeNumber):
            assert {key: schema_[key] for key in ("type", "minimum", "maximum")} == {
                "type": "integer", "minimum": served.low, "maximum": served.high}, served.name
            assert schema_.get("default") == served.default, served.name
        else:
            assert isinstance(served, Text)
            assert schema_ == {"type": "string", "maxLength": served.max_length, "pattern": served.pattern}, \
                served.name
            assert served.default is None


def test_both_operations_of_a_path_share_its_responses() -> None:
    for path, item in DOCUMENT["paths"].items():
        assert set(item["get"]["responses"]) == set(item["head"]["responses"]), path


def _codes_the_service_has() -> set:
    """The error codes in the service's source, its unavailability reasons and
    the schema check's refusal reasons."""
    source = Path(api_app.__file__).read_text(encoding="utf-8")
    codes = set(re.findall(r'InvalidQuery\("([a-z_]+)"', source))
    codes |= set(re.findall(r'error_response\(\s*[\w.]+,\s*"([a-z_]+)"', source))
    codes |= set(UNAVAILABLE_MESSAGES)
    codes |= {value for name, value in vars(schema).items() if name.startswith("SCHEMA_") and isinstance(value, str)
              and re.fullmatch(r"schema_[a-z_]+", value)}
    return codes


def test_the_error_codes_documented_are_those_the_service_has() -> None:
    codes = _codes_the_service_has()
    assert {"unknown_parameter", "not_found", "http_error", "schema_not_supported"} <= codes
    error = DOCUMENT["components"]["schemas"]["Error"]["properties"]["error"]["properties"]
    assert set(error["code"]["enum"]) == codes
    names = {parameter.name for parameter in (*PUBLICATION_PARAMETERS, *PEOPLE_PARAMETERS)}
    assert set(error["parameter"]["enum"]) == names
    reasons = DOCUMENT["components"]["schemas"]["NotReady"]["properties"]["reason"]["enum"]
    assert set(reasons) == set(UNAVAILABLE_MESSAGES) | {schema.SCHEMA_UPGRADE_REQUIRED, schema.SCHEMA_NOT_SUPPORTED}


def test_the_unknown_parameter_messages_documented_are_the_services() -> None:
    bad_request = DOCUMENT["components"]["responses"]["BadRequest"]["content"][JSON]["schema"]
    [unknown] = [case for case in bad_request["allOf"][1]["properties"]["error"]["anyOf"]
                 if case["properties"]["code"].get("const") == "unknown_parameter"]
    assert set(unknown["properties"]["message"]["enum"]) == {
        unknown_parameter_message(parameters) for parameters in ROUTE_PARAMETERS.values() if ID not in parameters}


# --- the service's responses ------------------------------------------------------

NULL_PUBLICATION = publication(5, doi=None, year=None, venue=None, title_source=None, year_source=None,
                               venue_source=None, internal_authors=[], source_families=[], sources=[])
NO_FETCH = publication(6, internal_authors=None, sources=None, source_families=["orcid"])


def full_source() -> StandInSource:
    return StandInSource([publication(1), publication(2), NULL_PUBLICATION, NO_FETCH],
                         [person(1, orcid="0000-0002-1825-0097", orcids=["0000-0002-1825-0097"]), person(2)])


@pytest.mark.parametrize("target", [
    "/v1/publications", "/v1/publications?limit=1", "/v1/publications?limit=100&after=2",
    "/v1/publications?year_from=2000&year_to=2030&source=crossref&person=7&doi=10.5555/STAND-IN-1",
    "/v1/publications/1", "/v1/publications/5", "/v1/publications/6",
    "/v1/people", "/v1/people?limit=1", "/v1/people?orcid=0000-0002-1825-0097", "/v1/people/1", "/v1/people/2",
    "/v1/coverage", "/v1/openapi.json", "/livez", "/readyz", "/readyz?anything=1",
])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_every_route_answers_as_documented(target: str, method: str) -> None:
    assert request(full_source(), target, method).status_code == 200


@pytest.mark.parametrize("target", [
    "/v1/publications?year_from=3000", "/v1/publications?doi=10.5555/none", "/v1/publications?source=none",
    "/v1/publications?person=99", "/v1/publications?after=6", "/v1/people?after=2",
    "/v1/people?orcid=0000-0000-0000-0000",
])
def test_empty_pages_are_as_documented(target: str) -> None:
    body = request(full_source(), target).json()
    assert body["items"] == [] and body["next_after"] is None


def test_null_fields_are_as_documented() -> None:
    body = request(full_source(), "/v1/publications/5").json()
    assert (body["doi"], body["year"], body["venue"], body["internal_authors"], body["sources"]) == (
        None, None, None, [], [])
    assert body["field_provenance"] == {"title": None, "year": None, "venue": None}
    assert request(full_source(), "/v1/people/2").json()["orcid"] is None
    sources = request(full_source(), "/v1/publications/1").json()["sources"]
    assert {"source": "orcid", "fetched_at": None, "transform_version": None} in sources
    empty = StandInSource(coverage=[{"metric": "total_canonical_publications", "value": 0},
                                    {"metric": "single_source_publications", "value": 0}])
    assert request(empty, "/v1/coverage").json() == {"publications": 0, "single_source_publications": 0,
                                                    "by_source": [], "by_number_of_sources": []}
    assert request(StandInSource(coverage=COVERAGE_ROWS), "/v1/coverage").status_code == 200
    # Publications without a recorded source family count under 0 sources.
    unsourced = [*COVERAGE_ROWS, {"metric": "publications_with_n_families=0", "value": 1}]
    assert request(StandInSource(coverage=unsourced), "/v1/coverage").json()["by_number_of_sources"][0] == {
        "sources": 0, "publications": 1}


#: A request for each error the routes can answer with, and the status and code it gives.
ERRORS = [
    ("/v1/publications?x=1", 400, "unknown_parameter"),
    ("/v1/people?person=1", 400, "unknown_parameter"),
    ("/v1/publications/1?limit=1", 400, "unknown_parameter"),
    ("/v1/people/1?x", 400, "unknown_parameter"),
    ("/v1/coverage?x=1", 400, "unknown_parameter"),
    ("/v1/openapi.json?x=1", 400, "unknown_parameter"),
    *((f"/v1/publications?{query}", 400, "invalid_parameter") for query in (
        "limit=0", "after=-1", "year_from=0", "year_to=10000", "year_from=2025&year_to=2024", "doi=doi:10.5555/x",
        "person=0", "source=Crossref", "limit=1&limit=2")),
    *((f"/v1/people?{query}", 400, "invalid_parameter") for query in ("limit=101", "orcid=0000", "after=x")),
    ("/v1/publications/99", 404, "not_found"),
    ("/v1/publications/0", 404, "not_found"),
    ("/v1/people/99", 404, "not_found"),
    ("/v1/people/x", 404, "not_found"),
    ("/v0/publications", 404, "not_found"),
    ("/v1/coverage/", 404, "not_found"),
]


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("target, status, code", ERRORS)
def test_every_refusal_is_documented_for_its_route_and_status(target: str, status: int, code: str,
                                                                method: str) -> None:
    response = request(full_source(), target, method)
    assert response.status_code == status
    if method == "GET":
        assert response.json()["error"]["code"] == code


FAILURES = [
    (DatabaseUnavailable(), 503, "database_unavailable"),
    (ReadSurfaceUnavailable(), 503, "read_surface_unavailable"),
    (SchemaUnavailable(schema.Refused("the database has no recorded schema version", schema.SCHEMA_UPGRADE_REQUIRED)),
     503, "schema_upgrade_required"),
    (SchemaUnavailable(schema.Refused("database schema version unreadable")), 503, "schema_not_supported"),
    (RuntimeError("unexpected"), 500, "internal_error"),
]


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("failure, status, code", FAILURES)
@pytest.mark.parametrize("target", ["/v1/publications", "/v1/publications/1", "/v1/people", "/v1/people/1",
                                    "/v1/coverage", "/readyz"])
def test_every_failure_is_documented_for_its_route_and_status(target: str, failure: Exception, status: int,
                                                              code: str, method: str) -> None:
    response = request(StandInSource(failure=failure), target, method)
    assert response.status_code == status
    if method == "GET" and target == "/readyz" and status == 503:
        assert response.json()["reason"] == code
    elif method == "GET":
        assert response.json()["error"]["code"] == code


def test_coverage_without_its_totals_is_a_documented_internal_error() -> None:
    response = request(StandInSource(coverage=[{"metric": "single_source_publications", "value": 1}]),
                       "/v1/coverage")
    assert response.status_code == 500


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("target", sorted(path.replace("{id}", "1") for path in ROUTE_PARAMETERS))
def test_every_other_method_is_answered_as_documented(target: str, method: str) -> None:
    response = request(a_source(), target, method)
    assert response.status_code == 405
    allow = DOCUMENT["components"]["responses"]["MethodNotAllowed"]["headers"]
    assert "Allow" in allow and set(response.headers["allow"].replace(" ", "").split(",")) == {"GET", "HEAD"}


@pytest.mark.parametrize("status", [400, 406, 413, 431])
def test_any_other_client_error_is_an_http_error_the_error_schema_allows(status: int) -> None:
    # Starlette's routing raises 404 and 405 only; the handler answers any
    # other HTTPException with http_error and the request's own status.
    response = asyncio.run(api_app._http_error(None, HTTPException(status)))
    assert response.status_code == status and response.headers["cache-control"] == "no-store"
    body = json.loads(response.body)
    assert body == {"error": {"code": "http_error", "message": "the request cannot be served"}}
    validator("/components/schemas/Error").validate(body)


def test_the_document_is_served_byte_for_byte() -> None:
    for method in ("GET", "HEAD"):
        response = request(a_source(), "/v1/openapi.json", method)
        assert response.status_code == 200
        assert int(response.headers["content-length"]) == DOCUMENT_FILE.stat().st_size
    response = call(create_app(a_source()), "GET", "/v1/openapi.json")
    assert response.content == DOCUMENT_FILE.read_bytes() == openapi_document()


def test_serving_the_document_does_not_ask_the_database() -> None:
    source = StandInSource(failure=DatabaseUnavailable())
    assert request(source, "/v1/openapi.json").status_code == 200
    assert source.calls == []


# --- the development lock --------------------------------------------------------

def _locked_names(lock: str) -> set:
    text = (DB_DIR / lock).read_text(encoding="utf-8")
    return {match.lower() for match in re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==", text, re.M)}


def test_the_schema_validator_is_in_the_development_lock_only() -> None:
    development, runtime = _locked_names("requirements-dev.txt"), _locked_names("requirements.txt")
    assert DEV_ONLY <= development
    assert not DEV_ONLY & runtime
    runtime_in = (DB_DIR / "requirements.in").read_text(encoding="utf-8").lower()
    for name in DEV_ONLY:
        assert not re.search(rf"^{re.escape(name)}\b", runtime_in, re.M), name
    assert "jsonschema==4.26.0" in (DB_DIR / "requirements-dev.in").read_text(encoding="utf-8")

