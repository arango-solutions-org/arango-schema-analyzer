"""The host allowlist, secrets in refused requests, and type names in the masked prompt."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
import requests
from arango import ArangoClient
from urllib3.util import parse_url

from schema_analyzer import cli
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.redaction import RedactionOptions, redact_snapshot_for_egress
from schema_analyzer.tool import _check_url_allowed, run_tool

# ---------- Host allowlist ----------

ALLOWED = "good:8529, other.internal, [::1]:8529"

ACCEPTED = [
    "http://good:8529",
    "HTTPS://GOOD:8529/",
    "http://good:08529",
    "http://user:p%40ss@good:8529/arango",
    "http://good:8529,http://other.internal:1",
    "http://good:8529, http://other.internal",
    "http://[::1]:8529",
]
REFUSED = [
    "http://good:8529/,http://evil:8529",
    "http://evil:8529,http://good:8529",
    "http://good:8529,",
    "http://evil:8529\\@good:8529",
    "http://good:8529\\@evil:8529",
    "http://evil:8529/@good:8529",
    "http://evil:8529#@good:8529",
    "http://evil:8529?@good:8529",
    "http://a@evil:1@good:8529",
    "http://good:8529@evil:8529",
    "http://good:85290",
    "http://good:8530",
    "http://good",
    "http://go\tod:8529",
    "http://good:8529\n",
    "http://good:8529/%2e%2e",
    "http://g\u24deod:8529",
    "ftp://good:8529",
    "good:8529",
    "",
]


@pytest.mark.parametrize("url", ACCEPTED)
def test_every_host_of_an_accepted_url_is_one_the_client_connects_to(url, monkeypatch):
    monkeypatch.setenv("SCHEMA_ANALYZER_ALLOWED_HOSTS", ALLOWED)
    _check_url_allowed(url)
    for host_url in ArangoClient(hosts=url).hosts:
        sent = parse_url(requests.Request("GET", f"{host_url}/_db/x").prepare().url)
        assert (sent.host, sent.port) in {("good", 8529), ("[::1]", 8529)} or sent.host == "other.internal"


@pytest.mark.parametrize("url", REFUSED)
def test_a_url_that_could_reach_another_host_is_refused(url, monkeypatch):
    monkeypatch.setenv("SCHEMA_ANALYZER_ALLOWED_HOSTS", ALLOWED)
    with pytest.raises(SchemaAnalyzerError) as err:
        _check_url_allowed(url)
    assert err.value.code == "INVALID_ARGUMENT"
    monkeypatch.delenv("SCHEMA_ANALYZER_ALLOWED_HOSTS")
    _check_url_allowed(url)


def test_a_refused_url_does_not_repeat_its_password(monkeypatch):
    monkeypatch.setenv("SCHEMA_ANALYZER_ALLOWED_HOSTS", ALLOWED)
    for url in ("http://u:HUNTER2@evil:1", "http://u:HUN/TER2@good:8529", "http://u:HUNTER2@good:x"):
        with pytest.raises(SchemaAnalyzerError) as err:
            _check_url_allowed(url)
        assert "HUN" not in str(err.value) and "TER2" not in str(err.value)


def test_eval_checks_the_allowlist_before_it_connects(monkeypatch):
    class NoClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("connected")

    monkeypatch.setattr("arango.ArangoClient", NoClient)
    monkeypatch.setenv("SCHEMA_ANALYZER_ALLOWED_HOSTS", ALLOWED)
    with pytest.raises(SystemExit, match="allowlist"):
        cli.main(["eval", "--url", "http://evil:8529", "--password", "x"])
    with pytest.raises(AssertionError, match="connected"):
        cli.main(["eval", "--url", "http://good:8529", "--password", "x"])


# ---------- Secrets in refused requests ----------

SECRET = "HUNTER2"
CONNECTION = {"url": "http://localhost:8529", "database": "d"}


@pytest.mark.parametrize(
    "part, value, says",
    [
        (
            "connection",
            {**CONNECTION, "password": SECRET, "passwordEnvVar": "X"},
            "both 'password' and 'passwordEnvVar'",
        ),
        ("connection", {**CONNECTION, "password": SECRET * 200}, "connection.password is too long (at most 1024"),
        ("connection", {**CONNECTION, "password": [SECRET]}, "connection.password is not of type 'string'"),
        ("connection", {**CONNECTION, "password": {"value": SECRET}}, "connection.password is not of type"),
        ("connection", {**CONNECTION, "url": f"http://u:{SECRET}@h/" + "a" * 3000}, "connection.url is too long"),
        ("connection", {**CONNECTION, "username": [SECRET]}, "connection.username is not of type"),
        ("connection", {**CONNECTION, "passwrd": SECRET}, "'passwrd' was unexpected"),
        ("connection", {"password": SECRET}, "'url' is a required property"),
        ("connection", [SECRET], "connection is not of type 'object'"),
        ("connection", f"http://u:{SECRET}@h", "connection is not of type 'object'"),
        ("llm", {"provider": "openai", "apiKey": SECRET, "apiKeyEnvVar": "X"}, "both 'apiKey' and 'apiKeyEnvVar'"),
        ("llm", {"provider": "openai", "apiKey": SECRET * 200}, "llm.apiKey is too long"),
        ("llm", {"provider": SECRET}, "llm.provider is not one of ['openai'"),
        ("llm", {"apiKeyEnvVar": ""}, "llm.apiKeyEnvVar is too short"),
    ],
)
def test_a_refused_request_names_the_field_and_not_its_value(part, value, says):
    request = {"contractVersion": "1", "operation": "snapshot", "connection": CONNECTION, part: value}
    response = run_tool(request)
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert says in response["error"]["message"]
    assert SECRET not in json.dumps(response)


def test_other_messages_still_quote_the_value():
    response = run_tool(
        {
            "contractVersion": "1",
            "operation": "snapshot",
            "connection": CONNECTION,
            "outputOptions": {"owlFormat": "xml"},
        }
    )
    assert "'xml'" in response["error"]["message"]


# ---------- Type names in the masked prompt ----------


def _counts(*values: str) -> list[dict[str, Any]]:
    return [{"value": v, "count": 5} for v in values]


#: Only OFTEN and Person are in the sampled counts; the endpoint lists name more.
SNAPSHOT: dict[str, Any] = {
    "collections": [
        {
            "name": "links",
            "type": "edge",
            "candidate_type_fields": ["rel"],
            "sample_field_value_counts": {"rel": _counts("OFTEN"), "status": _counts("open")},
            "edge_endpoints": {
                "from_collections": ["nodes"],
                "to_collections": ["nodes"],
                "entity_types_by_relation": {
                    "OFTEN": {"from_entity_types": ["Person"], "to_entity_types": ["RareType"]},
                    "RARE_ONE": {"from_entity_types": ["Person"], "to_entity_types": ["Person"]},
                },
                "collections_by_relation": {
                    "OFTEN": {"from_collections": ["nodes"], "to_collections": ["nodes"]},
                    "RARE_TWO": {"from_collections": ["nodes"], "to_collections": ["nodes"]},
                },
            },
        },
        {"name": "nodes", "type": "document", "sample_field_value_counts": {"kind": _counts("Person")}},
    ]
}
RELATIONS = {"OFTEN", "RARE_ONE", "RARE_TWO"}
ENTITY_TYPES = {"Person", "RareType"}


def _sent(options: RedactionOptions, snapshot: dict[str, Any] = SNAPSHOT) -> dict[str, Any]:
    before = copy.deepcopy(snapshot)
    out = redact_snapshot_for_egress(snapshot, options)
    assert snapshot == before
    return out


def _named(out: dict[str, Any]) -> set[str]:
    return {name for name in RELATIONS | ENTITY_TYPES if f'"{name}"' in json.dumps(out)}


def test_masking_hides_every_relation_and_entity_type():
    out = _sent(RedactionOptions(mask_field_values=True))
    assert _named(out) == set()
    endpoints = out["collections"][0]["edge_endpoints"]
    often = out["collections"][0]["sample_field_value_counts"]["rel"][0]["value"]
    assert len(endpoints["entity_types_by_relation"]) == len(endpoints["collections_by_relation"]) == 2
    assert endpoints["collections_by_relation"][often] == {"from_collections": ["nodes"], "to_collections": ["nodes"]}


def test_no_masked_name_is_in_the_prompt_the_model_gets(monkeypatch):
    prompts: list[str] = []

    class Provider:
        def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int) -> Any:
            prompts.append(system + prompt)
            raise SchemaAnalyzerError("stop here", code="TEST")

    monkeypatch.setattr("schema_analyzer.analyzer.create_provider", lambda name, *, api_key: Provider())
    analyzer = AgenticSchemaAnalyzer(
        llm_provider="openai", api_key="k", model="m", redaction=RedactionOptions(mask_field_values=True)
    )
    analyzer.analyze_physical_schema(None, use_cache=False, _snapshot=copy.deepcopy(SNAPSHOT))
    assert prompts and '"links"' in prompts[0]
    assert not [name for name in RELATIONS | ENTITY_TYPES if any(f'"{name}"' in p for p in prompts)]


@pytest.mark.parametrize(
    "picked, visible",
    [
        ({("links", "rel")}, ENTITY_TYPES),
        ({("nodes", "kind")}, RELATIONS),
        ({("links", "rel"), ("nodes", "kind")}, set()),
        ({("links", "status")}, RELATIONS | ENTITY_TYPES),
    ],
)
def test_the_screen_hides_the_names_from_the_fields_it_picks(picked, visible):
    out = _sent(RedactionOptions(screen_field_values=lambda c, f, v: (c, f) in picked))
    assert _named(out) == visible


def test_the_screen_covers_an_edge_field_naming_the_endpoint_type():
    snapshot = copy.deepcopy(SNAPSHOT)
    snapshot["collections"][0]["edge_endpoints"]["endpoint_type_fields"] = {"from": "_fromType", "to": "_toType"}
    snapshot["collections"][0]["sample_edges"] = [{"_fromType": "Person", "_toType": "RareType"}]
    out = _sent(RedactionOptions(screen_field_values=lambda c, f, v: f == "_toType"), snapshot)
    endpoints = out["collections"][0]["edge_endpoints"]
    assert "RareType" not in json.dumps(out) and set(endpoints["entity_types_by_relation"]) == {"OFTEN", "RARE_ONE"}
