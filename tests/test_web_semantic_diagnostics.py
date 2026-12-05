"""Independent Web slot expectations and sanitized validation diagnostics."""

import json

import pytest
from pydantic import ValidationError

from cyberforge.agents.demo import scripted_gateway
from cyberforge.agents.web import WebScenarioAgentV2
from cyberforge.llm.gateway import _validation_issue
from cyberforge.llm.provider_errors import normalize_error
from cyberforge.llm.web_diagnostics import first_web_semantic
from cyberforge.web.contracts import REGISTRY, WebInputV2, WebPageV2, WebSlotsV2
from cyberforge.web.presets import default_component, wire_component
from tests.test_web_generation import source

# Independent from the registry, component field introspection, and wire helper.
MATRIX = {
    "header": (("title", "text"), (), ("items", "fields", "actions")),
    "hero": (("title", "text"), ("actions",), ("items", "fields")),
    "text": (("title", "text"), (), ("items", "fields", "actions")),
    "cards": (("title", "items"), (), ("text", "fields", "actions")),
    "notice": (("title", "text"), (), ("items", "fields", "actions")),
    "form": (("title", "text", "fields", "actions"), (), ("items",)),
    "actions": (("actions",), (), ("title", "text", "items", "fields")),
    "document": (("title", "text"), ("actions",), ("items", "fields")),
    "footer": (("text",), (), ("title", "items", "fields", "actions")),
}
PRIVATE = "private-fixture"
POPULATED = {
    "title": PRIVATE,
    "text": PRIVATE,
    "items": [{"title": PRIVATE, "text": PRIVATE}],
    "fields": [{"id": "synthetic_code", "label": PRIVATE, "kind": "synthetic_text"}],
    "actions": [{"id": "confirm", "label": PRIVATE}],
}


def component(kind, index):
    return default_component(kind, f"fixture-{index}")


def wire_page(*kinds):
    return {
        "schema_version": "web-slots-v2",
        "context_token": "fixture-context",
        "internal_resource_id": "fixture-resource",
        "tab_title": "Синтетичний семінар",
        "display_url": "https://training.example/seminar",
        "theme": "academic",
        "color_mode": "light",
        "layout": "standard",
        "components": [
            wire_component(component(kind, i)) for i, kind in enumerate(kinds)
        ],
    }


def v3_page(v2):
    return v2 | {
        "schema_version": "web-slots-v3",
        "components": [
            {
                name: value
                for name, value in row.items()
                if name not in MATRIX[row["type"]][2]
            }
            for row in v2["components"]
        ],
    }


def rejected(data):
    with pytest.raises(ValidationError) as caught:
        WebSlotsV2.model_validate_json(json.dumps(data))
    issue, detail = _validation_issue(caught.value)
    return issue.value, detail


def test_independent_registry_matrix_is_complete():
    assert set(REGISTRY) == set(MATRIX)
    assert sum(len(forbidden) for _, _, forbidden in MATRIX.values()) == 25


@pytest.mark.parametrize("kind", MATRIX)
def test_empty_placeholders_preserve_canonical_content(kind):
    from cyberforge.web.contracts import canonical_page

    kinds = ["text", kind, "text"]
    if kind == "header":
        kinds = ["header", "text", "text"]
    if kind == "footer":
        kinds = ["text", "text", "footer"]
    required, optional, forbidden = MATRIX[kind]
    wire = wire_page(*kinds)
    index = kinds.index(kind)
    expected = [component(name, i) for i, name in enumerate(kinds)]
    assert set(expected[index]) == {"id", "type", "variant", *required, *optional}
    for key in optional:
        wire["components"][index][key] = expected[index][key] = []
    for key in forbidden:
        assert wire["components"][index][key] == (
            "" if key in {"title", "text"} else []
        )
    page = canonical_page(WebSlotsV2.model_validate_json(json.dumps(wire)))
    assert page.model_dump(mode="json")["components"] == expected


@pytest.mark.parametrize(
    "kind,prop",
    [(kind, prop) for kind, (_, _, forbidden) in MATRIX.items() for prop in forbidden],
)
def test_forbidden_wire_property_reports_only_safe_measurements(kind, prop):
    kinds = (
        ("header", "text", "text")
        if kind == "header"
        else ("text", "text", "footer")
        if kind == "footer"
        else ("text", kind, "text")
    )
    wire = wire_page(*kinds)
    index = 0 if kind == "header" else 2 if kind == "footer" else 1
    value = POPULATED[prop]
    wire["components"][index][prop] = value
    issue, detail = rejected(wire)
    assert issue == "incompatible_component_property"
    is_text = isinstance(value, str)
    assert detail.model_dump(exclude_none=True) == {
        "rule": "incompatible_component_property",
        "validation_stage": "canonical_conversion",
        "contract": "WebPageV2",
        "component_index": index,
        "component_type": kind,
        "property": prop,
        "expected_placeholder": "empty_string" if is_text else "empty_array",
        "populated": True,
        "observed_length" if is_text else "observed_count": len(value),
    }
    assert PRIVATE not in detail.model_dump_json()


@pytest.mark.parametrize(
    "kind,key,value,issue,rule,expected",
    [
        (
            "text",
            "id",
            "private / invalid",
            "local_rule",
            "resource_id",
            {"component_index": 1},
        ),
        (
            "text",
            "title",
            "<script>",
            "local_rule",
            "unsafe_text",
            {"property": "title", "component_index": 1},
        ),
        ("text", "title", " \t", "text_bounds", None, {}),
        ("text", "title", "a" * 201, "text_bounds", None, {}),
        (
            "cards",
            "items",
            [],
            "local_rule",
            "card_bounds",
            {"observed_count": 0, "minimum": 1, "maximum": 6},
        ),
        (
            "cards",
            "items",
            POPULATED["items"] * 25,
            "local_rule",
            "collection_bounds",
            {"observed_count": 25, "maximum": 24},
        ),
        (
            "actions",
            "actions",
            [],
            "local_rule",
            "actions_required",
            {"observed_count": 0, "minimum": 1},
        ),
        (
            "hero",
            "actions",
            POPULATED["actions"] * 2,
            "local_rule",
            "action_bounds",
            {"subrule": "duplicate"},
        ),
        (
            "hero",
            "actions",
            POPULATED["actions"] * 6,
            "local_rule",
            "action_bounds",
            {"subrule": "count"},
        ),
        (
            "form",
            "fields",
            [],
            "local_rule",
            "form_contract",
            {"subrule": "count", "observed_count": 0},
        ),
        (
            "form",
            "fields",
            POPULATED["fields"] * 2,
            "local_rule",
            "form_contract",
            {"subrule": "duplicate"},
        ),
        (
            "form",
            "fields",
            [dict(POPULATED["fields"][0], kind="confirmation")],
            "local_rule",
            "field_kind",
            {"component_index": 1, "item_index": 0},
        ),
        (
            "form",
            "actions",
            [],
            "local_rule",
            "form_contract",
            {"subrule": "missing_actions"},
        ),
        (
            "form",
            "actions",
            POPULATED["actions"],
            "local_rule",
            "form_contract",
            {"subrule": "missing_submit"},
        ),
    ],
)
def test_component_semantic_rules(kind, key, value, issue, rule, expected):
    wire = wire_page("header", kind, "footer")
    wire["components"][1][key] = value
    actual_issue, detail = rejected(wire)
    assert actual_issue == issue
    if rule is None:
        assert detail is None
    else:
        assert detail.rule == rule
        assert all(getattr(detail, name) == value for name, value in expected.items())
        assert PRIVATE not in detail.model_dump_json()


@pytest.mark.parametrize(
    "kinds,key,value,issue,rule,expected",
    [
        (
            ("text",) * 2,
            "tab_title",
            "x",
            "component_count",
            "component_count",
            {"observed_count": 2, "maximum": 12},
        ),
        (
            ("text",) * 2,
            "display_url",
            "https://a.example/%0a",
            "display_url_syntax",
            "display_url_syntax",
            {"property": "display_url"},
        ),
        (
            ("text", "header", "text"),
            "tab_title",
            "x",
            "component_order",
            "component_order",
            {"expected_position": "first", "component_index": 1},
        ),
        (
            ("text", "footer", "footer"),
            "tab_title",
            "x",
            "component_order",
            "component_order",
            {"subrule": "duplicate", "conflicting_index": 1},
        ),
        (
            ("text",) * 3,
            "internal_resource_id",
            PRIVATE + "/invalid",
            "local_rule",
            "resource_id",
            {"property": "internal_resource_id"},
        ),
    ],
)
def test_page_semantic_rules_and_precedence(kinds, key, value, issue, rule, expected):
    wire = wire_page(*kinds)
    wire[key] = value
    if rule == "component_count":
        wire["components"][1]["id"] = wire["components"][0]["id"]
    actual_issue, detail = rejected(wire)
    assert actual_issue == issue and detail.rule == rule
    assert all(getattr(detail, name) == value for name, value in expected.items())


def test_duplicate_identifier_precedes_order_and_excludes_identifier():
    wire = wire_page("text", "header", "footer")
    for row in wire["components"][:2]:
        row["id"] = PRIVATE
    issue, detail = rejected(wire)
    assert issue == detail.rule == "duplicate_component_id"
    assert (detail.conflicting_index, detail.component_index) == (0, 1)
    assert PRIVATE not in detail.model_dump_json()


def test_payload_length_and_non_form_submit_semantics():
    wire = wire_page(*(["hero"] + ["text"] * 8))
    wire["components"][0]["actions"] = [
        {"id": "submit_synthetic", "label": "Навчальна дія"}
    ]
    assert WebSlotsV2.model_validate_json(json.dumps(wire))
    for row in wire["components"]:
        row["text"] = "я" * 3000
    issue, detail = rejected(wire)
    assert issue == "local_rule" and detail.rule == "page_bounds"
    assert detail.observed_length > detail.maximum == 24000


def test_wire_nested_rule_precedes_forbidden_property_and_page_rules():
    wire = wire_page("header", "footer")
    wire["components"][0]["fields"] = [
        dict(POPULATED["fields"][0], kind="confirmation")
    ]
    issue, detail = rejected(wire)
    assert issue == "local_rule" and detail.rule == "field_kind"
    assert detail.component_index == 0
    wire["components"][0]["fields"][0]["kind"] = "synthetic_text"
    issue, detail = rejected(wire)
    assert issue == detail.rule == "incompatible_component_property"


@pytest.mark.parametrize(
    "key,rule",
    [("context_token", "context_token"), ("internal_resource_id", "resource_identity")],
)
def test_agent_identity_diagnostics_survive_normalization(key, rule):
    original = source()
    candidate = wire_page("header", "notice", "footer")
    candidate["context_token"] = WebScenarioAgentV2.context_token(original)
    candidate["internal_resource_id"] = original.context.internal_resource_id
    candidate[key] = PRIVATE
    gateway, provider = scripted_gateway(candidate)
    result = WebScenarioAgentV2(gateway).run(original)
    assert result.status == "failed" and result.generation_count == provider.calls == 1
    error = normalize_error(result.failure())
    assert error.validation_issue.value == key.replace("internal_", "")
    assert error.web_semantic.rule == rule
    assert PRIVATE not in error.web_semantic.model_dump_json()


def test_binding_diagnostics_stay_local():
    original = source()
    candidate = original.model_dump(mode="json")
    candidate["email_binding"]["digest"] = "a" * 64
    with pytest.raises(ValidationError) as caught:
        WebInputV2.model_validate_json(json.dumps(candidate))
    detail = first_web_semantic(caught.value)
    assert detail.model_dump(exclude_none=True) == {
        "contract": "WebInputV2",
        "validation_stage": "source",
        "rule": "saved_email_binding",
    }


@pytest.mark.parametrize(
    "kind,key,length",
    [
        ("text", "title", 200),
        ("text", "text", 3000),
        ("cards", "items", 200),
        ("actions", "actions", 100),
        ("form", "fields", 200),
    ],
)
def test_text_exact_boundaries(kind, key, length):
    wire = wire_page("header", kind, "footer")
    row = wire["components"][1]
    field = "title" if key == "items" else "label"
    target, name = (row, key) if key in {"title", "text"} else (row[key][0], field)
    for value in ("я" * length, "я" * (length + 1), "", " \t"):
        target[name] = value
        if len(value) == length:
            assert WebSlotsV2.model_validate_json(json.dumps(wire))
        else:
            assert rejected(wire)[0] == "text_bounds"


def test_direct_resource_identity_diagnostic_uses_canonical_discriminator():
    wire = wire_page("header", "hero", "footer")
    wire["components"][1] = component("hero", 1) | {"id": PRIVATE + "/invalid"}
    wire["components"][0] = component("header", 0)
    wire["components"][2] = component("footer", 2)
    del wire["schema_version"], wire["context_token"]
    with pytest.raises(ValidationError) as caught:
        WebPageV2.model_validate_json(json.dumps(wire))
    detail = first_web_semantic(caught.value)
    assert detail.component_index == 1 and detail.component_type == "hero"


def test_selected_component_mismatch_preserves_agent_code_and_single_dispatch():
    from cyberforge.application.web_demo import demo_gateway

    original = source()
    previous = WebScenarioAgentV2(demo_gateway(original)).run(original).draft
    ref_source = original.model_copy(
        update={
            "previous": previous,
            "refinement_scope": "component",
            "selected_component": previous.page.components[1].id,
        }
    )
    candidate = wire_page("header", "notice", "footer")
    candidate.update(
        context_token=WebScenarioAgentV2.context_token(ref_source),
        internal_resource_id=original.context.internal_resource_id,
    )
    gateway, provider = scripted_gateway(candidate)
    error = WebScenarioAgentV2(gateway).run(ref_source).failure()
    assert error.validation_issue.value == "selected_component"
    assert error.web_semantic.model_dump(exclude_none=True) == {
        "rule": "selected_component",
        "validation_stage": "agent_output",
        "contract": "WebSlotsV2",
    }
    assert error.telemetry.validation_phase == "agent"
    assert provider.calls == 1
