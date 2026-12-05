"""Offline regressions for the Groq-specific Web wire contract."""

import json
from hashlib import sha256

import httpx
import pytest
from pydantic import ValidationError

from cyberforge.agents.demo import email_input, email_payload
from cyberforge.agents.specialized import EmailScenarioAgent
from cyberforge.agents.web import WebScenarioAgentV2
from cyberforge.llm.config import BackupConfig, GatewayConfig
from cyberforge.llm.contracts import (
    ErrorCategory,
    GenerationError,
    Provider,
    ValidationIssue,
)
from cyberforge.llm.gateway import LLMGateway, _validation_issue
from cyberforge.llm.schemas import groq_output_schema, groq_strict_schema
from cyberforge.web.contracts import (
    PRESETS,
    THEMES,
    WebSlotsV2,
    WebSlotsV3,
    canonical_page,
)
from cyberforge.web.presets import preset_components, wire_component
from cyberforge.web.renderer import render_page
from tests.test_llm_groq import adapter, payload
from tests.test_web_generation import source
from tests.test_web_semantic_diagnostics import (
    MATRIX,
    POPULATED,
    PRIVATE,
    v3_page,
    wire_page,
)


def projected_schema():
    return groq_output_schema(WebSlotsV3, WebSlotsV3.model_json_schema())[0]


def test_closed_schema_has_nine_exact_disjoint_branches():
    schema = projected_schema()
    assert schema["type"] == "object"
    components = schema["properties"]["components"]
    assert components["type"] == "array"
    branches = components["items"]["anyOf"]
    assert [branch["properties"]["type"]["enum"] for branch in branches] == [
        [kind] for kind in MATRIX
    ]
    for kind, branch in zip(MATRIX, branches, strict=True):
        required, optional, forbidden = MATRIX[kind]
        assert set(branch["properties"]) == {
            "id",
            "type",
            "variant",
            *required,
            *optional,
        }
        assert set(forbidden).isdisjoint(branch["properties"])

    def check_closed(node):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert set(node["required"]) == node["properties"].keys()
            for prop in node["properties"].values():
                check_closed(prop)
        elif node.get("type") == "array":
            check_closed(node["items"])
        elif "anyOf" in node:
            for branch in node["anyOf"]:
                check_closed(branch)

    check_closed(schema)
    assert groq_strict_schema(schema, web_slots_v3=True) == schema
    with pytest.raises(GenerationError):
        groq_strict_schema(schema)
    schema["properties"]["tab_title"] = {"anyOf": [{"type": "string"}]}
    with pytest.raises(GenerationError):
        groq_strict_schema(schema, web_slots_v3=True)


@pytest.mark.parametrize(
    "kind,name",
    [
        (kind, field)
        for kind, (_, _, forbidden) in MATRIX.items()
        for field in forbidden
    ],
)
def test_every_forbidden_property_is_rejected_locally_even_when_empty(kind, name):
    kinds = ("text", "text", kind) if kind == "footer" else (kind, "text", "text")
    index = 2 if kind == "footer" else 0
    candidate = v3_page(wire_page(*kinds))
    for value in (POPULATED[name], "" if isinstance(POPULATED[name], str) else []):
        candidate["components"][index][name] = value
        with pytest.raises(ValidationError) as caught:
            WebSlotsV3.model_validate_json(json.dumps(candidate))
        issue, detail = _validation_issue(caught.value, WebSlotsV3)
        assert issue.value == detail.rule == "incompatible_component_property"
        assert (detail.component_index, detail.component_type, detail.property) == (
            index,
            kind,
            name,
        )
        assert PRIVATE not in detail.model_dump_json()


@pytest.mark.parametrize("change", [{"type": PRIVATE}, {PRIVATE: PRIVATE}])
def test_unknown_discriminator_and_extra_property_are_rejected(change):
    candidate = v3_page(wire_page("header", "hero", "footer"))
    candidate["components"][0].update(change)
    with pytest.raises(ValidationError) as caught:
        WebSlotsV3.model_validate_json(json.dumps(candidate))
    assert _validation_issue(caught.value, WebSlotsV3)[0].value == "wire_schema"


@pytest.mark.parametrize("kind", ["hero", "document"])
def test_optional_actions_support_empty_and_populated_collections(kind):
    candidate = v3_page(wire_page("header", kind, "footer"))
    for actions in ([], POPULATED["actions"]):
        candidate["components"][1]["actions"] = actions
        page = canonical_page(WebSlotsV3.model_validate_json(json.dumps(candidate)))
        assert page.model_dump(mode="json")["components"][1]["actions"] == actions


@pytest.mark.parametrize(
    "field,issue",
    [
        ("context_token", ValidationIssue.CONTEXT_TOKEN),
        ("internal_resource_id", ValidationIssue.RESOURCE_ID),
    ],
)
def test_v3_identity_mismatch_fails_before_review(field, issue):
    task = source()
    candidate = v3_page(wire_page("header", "notice", "footer"))
    candidate["context_token"] = WebScenarioAgentV2.context_token(task)
    candidate["internal_resource_id"] = task.context.internal_resource_id
    candidate[field] = PRIVATE
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=payload(json.dumps(candidate)))

    gateway = LLMGateway(
        GatewayConfig(provider=Provider.GROQ, model="openai/gpt-oss-120b"),
        {Provider.GROQ: adapter(respond)},
    )
    result = WebScenarioAgentV2(gateway).run(task)
    assert result.draft is None and result.validation_issue == issue
    assert result.web_semantic.contract == "WebSlotsV3"
    assert result.failure().telemetry.validation_phase == "agent"
    assert PRIVATE not in result.web_semantic.model_dump_json()
    assert len(calls) == result.generation_count == 1


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("theme", THEMES)
def test_valid_v2_and_v3_canonical_json_and_rendering_are_identical(preset, theme):
    legacy = wire_page() | {
        "theme": theme,
        "components": [wire_component(c) for c in preset_components(preset)],
    }
    v2 = canonical_page(WebSlotsV2.model_validate_json(json.dumps(legacy)))
    v3 = canonical_page(WebSlotsV3.model_validate_json(json.dumps(v3_page(legacy))))
    assert v2.model_dump_json() == v3.model_dump_json()
    assert render_page(v2) == render_page(v3)


def test_email_sdk_schema_has_baseline_fingerprint():
    task = email_input()
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=payload(json.dumps(email_payload(task))))

    gateway = LLMGateway(
        GatewayConfig(provider=Provider.GROQ, model="openai/gpt-oss-120b"),
        {Provider.GROQ: adapter(respond)},
    )
    result = EmailScenarioAgent(gateway).run(task)
    assert result.status == "pending_review"
    assert result.prompt_version == "email-prompt-v5"
    (body,) = calls
    schema = body["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert (
        sha256(
            json.dumps(schema["schema"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        == "cb453edaf67b40da811fefae32420eb98a7430ac819be286fa47251febe16b0e"
    )


@pytest.mark.parametrize("provider", [Provider.GROQ, Provider.GEMINI])
def test_web_transport_failure_never_retries_or_switches_provider(provider):
    calls = []
    backup = Provider.GEMINI if provider == Provider.GROQ else Provider.GROQ
    models = {
        Provider.GROQ: "openai/gpt-oss-120b",
        Provider.GEMINI: "gemini-4-hydrogen",
    }

    class Unavailable:
        def generate(self, request, schema):
            calls.append(request.provider)
            raise GenerationError(ErrorCategory.UNAVAILABLE)

    gateway = LLMGateway(
        GatewayConfig(
            provider=provider,
            model=models[provider],
            max_retries=3,
            backup=BackupConfig(
                provider=backup,
                model=models[backup],
                enabled=True,
                access_verified=True,
            ),
        ),
        {provider: Unavailable(), backup: Unavailable()},
        sleep=lambda _: pytest.fail("unexpected retry"),
    )
    result = WebScenarioAgentV2(gateway).run(source())
    assert result.error == ErrorCategory.UNAVAILABLE
    assert calls == [provider] and result.generation_count == 1
