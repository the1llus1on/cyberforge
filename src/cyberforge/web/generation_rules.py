"""Trusted generation rules for the closed Web wire contract."""

import json
from dataclasses import dataclass
from typing import get_args, get_origin

from cyberforge.agents.contracts import RESOURCE_ID_PATTERN
from cyberforge.web.contracts import (
    ACTION_LABEL_MAX,
    ACTIONS_COMPONENT_TYPE,
    BODY_TEXT_MAX,
    COLLECTION_MAX,
    COMPONENT_CONTENT_FIELDS,
    COMPONENT_EDGE_POSITIONS,
    CONFIRMATION_FIELD,
    CONFIRMATION_KIND,
    DISPLAY_ADDRESS_MAX,
    FIELD_LABEL_MAX,
    FORM_REQUIRED_ACTION,
    POLICY,
    REGISTRY,
    TAB_TITLE_MAX,
    TITLE_MAX,
    ActionId,
    ActionV2,
    CardV2,
    ColorMode,
    FieldV2,
    Layout,
    Theme,
    Variant,
    WebComponentSlotV2,
)
from cyberforge.web.presets import wire_component

_IDENTITY_FIELDS = ("id", "type", "variant")


@dataclass(frozen=True)
class ComponentRule:
    required: tuple[str, ...]
    optional: tuple[str, ...]
    forbidden: tuple[str, ...]


def component_rules() -> dict[str, ComponentRule]:
    wire_fields = WebComponentSlotV2.model_fields
    if tuple(wire_fields) != (*_IDENTITY_FIELDS, *COMPONENT_CONTENT_FIELDS) or any(
        not field.is_required() for field in wire_fields.values()
    ):
        raise ValueError("unrepresented Web wire fields")

    rules = {}
    for kind, model in REGISTRY.items():
        fields = model.model_fields
        if (
            set(fields) - set(wire_fields)
            or not set(_IDENTITY_FIELDS) <= fields.keys()
            or fields["type"].default != kind
        ):
            raise ValueError("unrepresented Web component fields")
        required, optional, forbidden = [], [], []
        for name in COMPONENT_CONTENT_FIELDS:
            canonical = fields.get(name)
            if canonical is None:
                forbidden.append(name)
                continue
            annotation = wire_fields[name].annotation
            compatible = (
                canonical.annotation is str
                if annotation is str
                else (
                    get_origin(annotation) is list
                    and get_origin(canonical.annotation) is tuple
                    and get_args(canonical.annotation) == (*get_args(annotation), ...)
                )
            )
            if not compatible:
                raise ValueError("unrepresented Web component field type")
            if canonical.is_required():
                required.append(name)
            elif annotation is not str and canonical.default == ():
                optional.append(name)
            else:
                raise ValueError("unrepresented optional Web component field")
        rules[kind] = ComponentRule(tuple(required), tuple(optional), tuple(forbidden))
    return rules


def generation_rules(*, component_specific: bool = False) -> str:
    rules = component_rules()
    text_fields = [
        field
        for field in COMPONENT_CONTENT_FIELDS
        if WebComponentSlotV2.model_fields[field].annotation is str
    ]
    collection_fields = [
        field for field in COMPONENT_CONTENT_FIELDS if field not in text_fields
    ]
    matrix = "\n".join(
        f"{kind}: {','.join(rule.required)}"
        + (
            f"; include {','.join(rule.optional)} (use [] when unused)"
            if rule.optional and component_specific
            else f"; optional {','.join(rule.optional)} (may be [])"
            if rule.optional
            else ""
        )
        for kind, rule in rules.items()
    )
    component_order = "; ".join(
        f"{kind} at most once and {position} if present"
        for kind, position in COMPONENT_EDGE_POSITIONS
    )
    field_ids = get_args(FieldV2.model_fields["id"].annotation)
    (text_kind,) = (
        kind
        for kind in get_args(FieldV2.model_fields["kind"].annotation)
        if kind != CONFIRMATION_KIND
    )
    text_ids = "/".join(field for field in field_ids if field != CONFIRMATION_FIELD)
    example = wire_component(
        dict(
            id="note", type="notice", variant="standard", title="Семінар", text="Огляд"
        )
    )
    slot = WebComponentSlotV2.model_validate(example)
    REGISTRY[slot.type].model_validate(
        slot.model_dump(exclude=set(rules[slot.type].forbidden))
    )
    if component_specific:
        example = {
            k: v for k, v in example.items() if k not in rules[slot.type].forbidden
        }
        component_shape = f"""Every component has {",".join(_IDENTITY_FIELDS)}.
Include exactly the content fields listed for its type. Omit all other fields:
{matrix}"""
    else:
        wire_fields = ",".join(WebComponentSlotV2.model_fields)
        component_shape = f"""All wire component keys required: {wire_fields}.
Required content by type (optional content marked). Other content is forbidden:
{matrix}
Forbidden {",".join(text_fields)} = ""; forbidden {",".join(collection_fields)} = []."""
    action_fields = ",".join(ActionV2.model_fields)
    wire_contract = "WebSlotsV3" if component_specific else "WebSlotsV2"
    return f"""Hard {wire_contract} rules:
Page: {POLICY.min_components}–{POLICY.max_components} components; unique IDs matching
{RESOURCE_ID_PATTERN}; {component_order}.
Theme {"/".join(get_args(Theme))}; color mode {"/".join(get_args(ColorMode))};
layout {"/".join(get_args(Layout))}; variant {"/".join(get_args(Variant))}.
{component_shape}
Wire component example: {json.dumps(example, ensure_ascii=False, separators=(",", ":"))}
Required text contains a non-whitespace character. Max characters:
tab title {TAB_TITLE_MAX}; component/card title {TITLE_MAX}; body {BODY_TEXT_MAX};
field label {FIELD_LABEL_MAX}; action label {ACTION_LABEL_MAX}.
Cards: 1–{POLICY.max_cards} {{{",".join(CardV2.model_fields)}}} items. Actions:
{{{action_fields}}}, unique IDs per component, max {POLICY.max_actions}, at least one in
{ACTIONS_COMPONENT_TYPE}. Allowed IDs: {"/".join(get_args(ActionId))}.
Form: 1–{POLICY.max_fields} {{{",".join(FieldV2.model_fields)}}} fields with unique IDs;
{text_ids} → {text_kind}; {CONFIRMATION_FIELD} → {CONFIRMATION_KIND}.
Form actions must include {FORM_REQUIRED_ACTION}. No values or destinations.
Recursive collections max {COLLECTION_MAX}; serialized canonical page max
{POLICY.max_payload} characters.
Display URL: inert HTTPS, max {DISPLAY_ADDRESS_MAX} characters, valid dotted hostname,
no embedded credentials, whitespace, controls or unsafe characters (also check
decoded whitespace and controls). Optional port 1–65535. Use the requested
reserved domain when specified.
"""
