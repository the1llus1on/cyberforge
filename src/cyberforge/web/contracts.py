"""Compact provider slots and richer canonical components; no executable data."""

import json
import re
import unicodedata
from functools import reduce
from hashlib import sha256
from operator import or_
from typing import Annotated, Literal, Self
from urllib.parse import unquote, urlsplit

from pydantic import ConfigDict, Field, create_model, model_validator

from cyberforge.agents.contracts import EmailDraftV2, ScenarioInputV1, resource_id
from cyberforge.domain.scenarios import ScenarioParameters
from cyberforge.llm.contracts import (
    ComponentType,
    Contract,
    MaterialGenerator,
    ScenarioContextV1,
    WebContractName,
    WebSemanticStage,
)
from cyberforge.llm.text_diagnostics import TextBoundsError
from cyberforge.llm.web_diagnostics import WebSemanticError

Preset = Literal["auto", "login", "portal", "notice", "document"]
Theme = Literal["academic", "corporate", "service"]
Variant = Literal["standard", "compact", "emphasis"]
Layout = Literal["standard", "wide", "centered"]
ColorMode = Literal["light", "dark"]
ActionId = Literal["inspect_address", "leave", "report", "confirm", "submit_synthetic"]
Scope = Literal["text", "component", "page"]
COMPONENTS = (
    "header",
    "hero",
    "text",
    "cards",
    "notice",
    "form",
    "actions",
    "document",
    "footer",
)
PRESETS = {
    "auto": "Автоматично",
    "login": "Авторизація",
    "portal": "Портал",
    "notice": "Повідомлення",
    "document": "Документ",
}
THEMES = {"academic": "Академічна", "corporate": "Корпоративна", "service": "Сервісна"}
ACTIONS = {
    "inspect_address": "Перевірити адресу",
    "leave": "Залишити сторінку",
    "report": "Повідомити",
    "confirm": "Підтвердити",
    "submit_synthetic": "Перевірити навчальну форму",
}
COMPONENT_LABELS = dict(
    zip(
        COMPONENTS,
        (
            "Шапка",
            "Головний блок",
            "Текст",
            "Картки",
            "Повідомлення",
            "Форма",
            "Дії",
            "Документ",
            "Підвал",
        ),
        strict=True,
    )
)


BODY_TEXT_MAX = 3000
TITLE_MAX = 200
TAB_TITLE_MAX = 150
FIELD_LABEL_MAX = 200
ACTION_LABEL_MAX = 100
DISPLAY_ADDRESS_MAX = 512
COLLECTION_MAX = 24
COMPONENT_EDGE_POSITIONS = (("header", "first"), ("footer", "last"))
ACTIONS_COMPONENT_TYPE = "actions"
FORM_REQUIRED_ACTION = "submit_synthetic"
CONFIRMATION_FIELD = "synthetic_confirmation"
CONFIRMATION_KIND = "confirmation"


class ComponentPolicy(Contract):
    min_components: int = Field(default=3, ge=1, le=12)
    max_components: int = Field(default=12, ge=3, le=24)
    max_cards: int = Field(default=6, ge=1, le=12)
    max_fields: int = Field(default=3, ge=1, le=6)
    max_actions: int = Field(default=5, ge=1, le=5)
    max_payload: int = Field(default=24000, ge=1000, le=50000)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.min_components > self.max_components:
            raise ValueError("policy_order")
        return self


POLICY = ComponentPolicy()


def text_data(
    value: str,
    *,
    empty: bool = False,
    limit: int = BODY_TEXT_MAX,
    stage: WebSemanticStage | None = None,
    contract: WebContractName = "WebInputV2",
    path: tuple[str | int, ...] = (),
    component_type: ComponentType | None = None,
) -> None:
    # Text is escaped by the renderer even after this mandatory local gate.
    if (not empty and not value.strip()) or len(value) > limit:
        if stage is not None and stage != "source":
            raise TextBoundsError(
                stage=stage,
                contract=contract,
                path=path,
                value=value,
                limit=limit,
                nonblank=not empty,
                component_type=component_type,
            )
        if stage is not None:
            raise WebSemanticError(
                "text_bounds",
                stage,
                contract,
                observed_length=len(value),
                maximum=limit,
            )
        raise ValueError("text_bounds")
    if re.search(
        r"[<>\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|javascript:|data:|file:|"
        r"\b(?:sk-|gsk_)[a-zA-Z0-9_-]{12,}|AIza[a-zA-Z0-9_-]{20,}|"
        r"(?:api[_ -]?key|password|token)\s*[=:]\s*\S+|\$\(|```|"
        r"\b(?:eval|exec|os\.system|subprocess\.\w+)\s*\(",
        value,
        re.I,
    ):
        if stage is None:
            raise ValueError("unsafe_text")
        raise WebSemanticError(
            "unsafe_text",
            stage,
            contract,
            component_type=component_type,
            property=path[-1] if path and isinstance(path[-1], str) else None,
            component_index=next(
                (
                    index
                    for key, index in zip(path, path[1:], strict=False)
                    if key == "components" and type(index) is int
                ),
                None,
            ),
        )


def display_address(value: str, *, canonical: bool = False) -> None:
    def invalid() -> ValueError:
        if canonical:
            return WebSemanticError(
                "display_url_syntax",
                "canonical_page",
                "WebPageV2",
                property="display_url",
            )
        return ValueError("display_url_syntax")

    if (
        len(value) > DISPLAY_ADDRESS_MAX
        or re.search(r"[\s\\\x00-\x1f\x7f]", value)
        or re.search(r"[\x00-\x20\x7f\\]", unquote(value))
        or any(unicodedata.category(c).startswith("C") for c in unquote(value))
    ):
        raise invalid()
    try:
        url = urlsplit(value)
        host = (url.hostname or "").encode("idna").decode("ascii")
        if (
            url.scheme != "https"
            or not host
            or url.username is not None
            or url.password is not None
            or (url.port is not None and not 1 <= url.port <= 65535)
            or len(host) > 253
            or len(host.split(".")) < 2
            or any(
                not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", s)
                for s in host.split(".")
            )
            or re.search(r'[<>"{}|^`]', value)
        ):
            raise ValueError("display_url_syntax")
    except (ValueError, UnicodeError):
        raise invalid() from None


class Data(Contract):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )

    @model_validator(mode="after")
    def bounded(self) -> Self:
        def walk(value, path=(), component_type=None):
            if isinstance(value, str):
                text_data(
                    value,
                    empty=True,
                    stage="recursive_text",
                    contract=type(self).__name__,
                    path=path,
                    component_type=component_type,
                )
            elif isinstance(value, (list, tuple)):
                if len(value) > COLLECTION_MAX:
                    raise WebSemanticError(
                        "collection_bounds",
                        "recursive_collection",
                        type(self).__name__,
                        property=path[-1],
                        observed_count=len(value),
                        maximum=COLLECTION_MAX,
                        component_type=component_type,
                    )
                for index, item in enumerate(value):
                    walk(item, (*path, index), component_type)
            elif isinstance(value, dict):
                if path and type(path[-1]) is int and path[-2:-1] == ("components",):
                    component_type = value.get("type")
                for key, item in value.items():
                    if key != "display_url":
                        walk(item, (*path, key), component_type)

        walk(self.model_dump(mode="json"), component_type=getattr(self, "type", None))
        return self


class CardV2(Data):
    title: str
    text: str

    @model_validator(mode="after")
    def required(self) -> Self:
        text_data(
            self.title,
            limit=TITLE_MAX,
            stage="nested_text",
            contract="CardV2",
            path=("title",),
        )
        text_data(self.text, stage="nested_text", contract="CardV2", path=("text",))
        return self


class FieldV2(Data):
    id: Literal["synthetic_login", "synthetic_code", "synthetic_confirmation"]
    label: str
    kind: Literal["synthetic_text", "confirmation"]

    @model_validator(mode="after")
    def required(self) -> Self:
        text_data(
            self.label,
            limit=FIELD_LABEL_MAX,
            stage="nested_text",
            contract="FieldV2",
            path=("label",),
        )
        if (self.id == CONFIRMATION_FIELD) != (self.kind == CONFIRMATION_KIND):
            raise WebSemanticError(
                "field_kind", "nested_field", "FieldV2", subrule="field_kind_pair"
            )
        return self


class ActionV2(Data):
    id: ActionId
    label: str

    @model_validator(mode="after")
    def required(self) -> Self:
        text_data(
            self.label,
            limit=ACTION_LABEL_MAX,
            stage="nested_text",
            contract="ActionV2",
            path=("label",),
        )
        return self


class WebComponentSlotV2(Data):
    """All fields required, no unions/defaults/constraints in provider schema.

    Unused collections/text MUST be empty. Canonical conversion enforces exact
    type-specific properties instead of discarding unsupported model fields.
    """

    id: str
    type: ComponentType
    variant: Variant
    title: str
    text: str
    items: list[CardV2]
    fields: list[FieldV2]
    actions: list[ActionV2]


class WebSlots(Data):
    schema_version: str
    context_token: str
    internal_resource_id: str
    tab_title: str
    display_url: str
    theme: Theme
    color_mode: ColorMode
    layout: Layout

    @model_validator(mode="after")
    def canonical_check(self) -> Self:
        canonical_page(self)
        return self


class WebSlotsV2(WebSlots):
    schema_version: Literal["web-slots-v2"]
    components: list[WebComponentSlotV2]


def check_resource_id(
    value: str,
    stage: WebSemanticStage,
    contract: WebContractName,
    property_name: Literal["id", "internal_resource_id"],
    component_type: ComponentType | None = None,
) -> None:
    try:
        resource_id(value)
    except ValueError:
        raise WebSemanticError(
            "resource_id",
            stage,
            contract,
            property=property_name,
            component_type=component_type,
        ) from None


class Component(Data):
    id: str
    variant: Variant = "standard"

    @model_validator(mode="after")
    def identifier(self) -> Self:
        check_resource_id(
            self.id,
            "component_identity",
            type(self).__name__,
            "id",
            getattr(self, "type", None),
        )
        return self


class Header(Component):
    type: Literal["header"] = "header"
    title: str
    text: str


class Hero(Component):
    type: Literal["hero"] = "hero"
    title: str
    text: str
    actions: tuple[ActionV2, ...] = ()


class Text(Component):
    type: Literal["text"] = "text"
    title: str
    text: str


class Cards(Component):
    type: Literal["cards"] = "cards"
    title: str
    items: tuple[CardV2, ...]


class Notice(Component):
    type: Literal["notice"] = "notice"
    title: str
    text: str


class Form(Component):
    type: Literal["form"] = "form"
    title: str
    text: str
    fields: tuple[FieldV2, ...]
    actions: tuple[ActionV2, ...]


class Actions(Component):
    type: Literal["actions"] = "actions"
    actions: tuple[ActionV2, ...]


class Document(Component):
    type: Literal["document"] = "document"
    title: str
    text: str
    actions: tuple[ActionV2, ...] = ()


class Footer(Component):
    type: Literal["footer"] = "footer"
    text: str


REGISTRY = {
    c.model_fields["type"].default: c
    for c in (Header, Hero, Text, Cards, Notice, Form, Actions, Document, Footer)
}
WebComponentV2 = Annotated[
    Header | Hero | Text | Cards | Notice | Form | Actions | Document | Footer,
    Field(discriminator="type"),
]


class WebPageV2(Data):
    schema_version: Literal["web-page-v2"] = "web-page-v2"
    tab_title: str
    display_url: str
    internal_resource_id: str
    theme: Theme
    color_mode: ColorMode = "light"
    layout: Layout = "standard"
    components: tuple[WebComponentV2, ...]

    @model_validator(mode="after")
    def composition(self) -> Self:
        display_address(self.display_url, canonical=True)
        text_data(
            self.tab_title,
            limit=TAB_TITLE_MAX,
            stage="canonical_page",
            contract="WebPageV2",
            path=("tab_title",),
        )
        check_resource_id(
            self.internal_resource_id,
            "canonical_page",
            "WebPageV2",
            "internal_resource_id",
        )
        count = len(self.components)
        if not POLICY.min_components <= count <= POLICY.max_components:
            raise WebSemanticError(
                "component_count",
                "canonical_page",
                "WebPageV2",
                observed_count=count,
                minimum=POLICY.min_components,
                maximum=POLICY.max_components,
            )
        indices = {}
        for index, component in enumerate(self.components):
            if component.id in indices:
                raise WebSemanticError(
                    "duplicate_component_id",
                    "canonical_page",
                    "WebPageV2",
                    component_index=index,
                    conflicting_index=indices[component.id],
                )
            indices[component.id] = index
        types = [c.type for c in self.components]
        for kind, position in COMPONENT_EDGE_POSITIONS:
            if types.count(kind) > 1:
                first = types.index(kind)
                raise WebSemanticError(
                    "component_order",
                    "canonical_page",
                    "WebPageV2",
                    component_type=kind,
                    subrule="duplicate",
                    expected_position=position,
                    component_index=types.index(kind, first + 1),
                    conflicting_index=first,
                )
        for kind, position in COMPONENT_EDGE_POSITIONS:
            exact_index = 0 if position == "first" else count - 1
            if kind in types and types[exact_index] != kind:
                raise WebSemanticError(
                    "component_order",
                    "canonical_page",
                    "WebPageV2",
                    component_type=kind,
                    expected_position=position,
                    component_index=types.index(kind),
                )
        for index, c in enumerate(self.components):
            for name in ("title", "text"):
                if hasattr(c, name):
                    text_data(
                        getattr(c, name),
                        limit=TITLE_MAX if name == "title" else BODY_TEXT_MAX,
                        stage="canonical_page",
                        contract="WebPageV2",
                        path=("components", index, name),
                        component_type=c.type,
                    )
            actions = getattr(c, "actions", ())
            if len(actions) > POLICY.max_actions or len({a.id for a in actions}) != len(
                actions
            ):
                raise WebSemanticError(
                    "action_bounds",
                    "canonical_page",
                    "WebPageV2",
                    component_index=index,
                    component_type=c.type,
                    observed_count=len(actions),
                    maximum=POLICY.max_actions,
                    subrule="count"
                    if len(actions) > POLICY.max_actions
                    else "duplicate",
                )
            if c.type == ACTIONS_COMPONENT_TYPE and not actions:
                raise WebSemanticError(
                    "actions_required",
                    "canonical_page",
                    "WebPageV2",
                    component_index=index,
                    component_type=c.type,
                    observed_count=0,
                    minimum=1,
                )
            if isinstance(c, Cards) and not 1 <= len(c.items) <= POLICY.max_cards:
                raise WebSemanticError(
                    "card_bounds",
                    "canonical_page",
                    "WebPageV2",
                    component_index=index,
                    component_type=c.type,
                    observed_count=len(c.items),
                    minimum=1,
                    maximum=POLICY.max_cards,
                )
            if isinstance(c, Form):
                subrule = None
                if not 1 <= len(c.fields) <= POLICY.max_fields:
                    subrule = "count"
                elif not actions:
                    subrule = "missing_actions"
                elif len({f.id for f in c.fields}) != len(c.fields):
                    subrule = "duplicate"
                elif FORM_REQUIRED_ACTION not in {a.id for a in actions}:
                    subrule = "missing_submit"
                if subrule is not None:
                    raise WebSemanticError(
                        "form_contract",
                        "canonical_page",
                        "WebPageV2",
                        component_index=index,
                        component_type=c.type,
                        subrule=subrule,
                        observed_count=len(c.fields)
                        if subrule in {"count", "duplicate"}
                        else len(actions),
                        minimum=1 if subrule == "count" else None,
                        maximum=POLICY.max_fields if subrule == "count" else None,
                    )
        payload_length = len(self.model_dump_json())
        if payload_length > POLICY.max_payload:
            raise WebSemanticError(
                "page_bounds",
                "canonical_page",
                "WebPageV2",
                observed_length=payload_length,
                maximum=POLICY.max_payload,
            )
        return self


COMPONENT_CONTENT_FIELDS = ("title", "text", "items", "fields", "actions")


def _wire_branch(model: type[Component]) -> type[Contract]:
    # The registry defines presence; the existing wire fields define JSON types.
    return create_model(
        f"{model.__name__}SlotV3",
        __config__=Data.model_config,
        **{
            name: (
                model.model_fields[name].annotation
                if name == "type"
                else field.annotation,
                ...,
            )
            for name, field in WebComponentSlotV2.model_fields.items()
            if name in model.model_fields
        },
    )


WebComponentSlotV3 = Annotated[
    reduce(or_, (_wire_branch(model) for model in REGISTRY.values())),
    Field(discriminator="type"),
]


class WebSlotsV3(WebSlots):
    schema_version: Literal["web-slots-v3"]
    components: list[WebComponentSlotV3]


def canonical_page(slots: WebSlotsV2 | WebSlotsV3) -> WebPageV2:
    components = []
    for index, slot in enumerate(slots.components):
        data = slot.model_dump(mode="json")
        model = REGISTRY[slot.type]
        for key in COMPONENT_CONTENT_FIELDS:
            if isinstance(slot, WebComponentSlotV2) and key not in model.model_fields:
                value = data.pop(key)
                if value:
                    is_text = isinstance(value, str)
                    raise WebSemanticError(
                        "incompatible_component_property",
                        "canonical_conversion",
                        "WebPageV2",
                        component_index=index,
                        component_type=slot.type,
                        property=key,
                        expected_placeholder="empty_string"
                        if is_text
                        else "empty_array",
                        populated=True,
                        observed_length=len(value) if is_text else None,
                        observed_count=None if is_text else len(value),
                    )
        components.append(data)
    return WebPageV2.model_validate_json(
        json.dumps(
            {
                **slots.model_dump(
                    mode="json",
                    exclude={"schema_version", "context_token", "components"},
                ),
                "components": components,
            }
        )
    )


def fingerprint(value: dict) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def email_digest(email: EmailDraftV2) -> str:
    payload = email.model_dump(mode="json", exclude={"generator"})
    payload["slots"].pop("context_token", None)
    return fingerprint(payload)


class EmailBindingV2(Contract):
    revision: int = Field(ge=1)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def source_digest(
    scenario_id: int,
    scenario_version: int,
    parameters: ScenarioParameters,
    context: ScenarioContextV1,
    email: EmailBindingV2,
) -> str:
    return fingerprint(
        dict(
            scenario_id=scenario_id,
            scenario_version=scenario_version,
            parameters=parameters.model_dump(mode="json"),
            context=context.model_dump(mode="json"),
            email=email.model_dump(mode="json"),
        )
    )


class WebContentV3(Contract):
    schema_version: Literal["web-draft-v3"] = "web-draft-v3"
    renderer_version: Literal["web-renderer-v1"] = "web-renderer-v1"
    scenario_id: int = Field(ge=1)
    scenario_version: int = Field(ge=1)
    parameters: ScenarioParameters
    context: ScenarioContextV1
    email_binding: EmailBindingV2
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    preset: Preset
    page: WebPageV2

    @model_validator(mode="after")
    def bound(self) -> Self:
        if (
            self.page.internal_resource_id != self.context.internal_resource_id
            or self.source_digest
            != source_digest(
                self.scenario_id,
                self.scenario_version,
                self.parameters,
                self.context,
                self.email_binding,
            )
        ):
            raise WebSemanticError(
                "web_source_binding",
                "source",
                type(self).__name__,
                subrule="resource"
                if self.page.internal_resource_id != self.context.internal_resource_id
                else "source_digest",
            )
        return self


class WebDraftV3(WebContentV3):
    """Constructor envelope; generator identity is outside published content."""

    generator: MaterialGenerator | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WebInputV2(ScenarioInputV1):
    schema_version: Literal["web-input-v2"] = "web-input-v2"
    scenario_id: int = Field(ge=1)
    scenario_version: int = Field(ge=1)
    email: EmailDraftV2
    email_binding: EmailBindingV2
    preset: Preset = "auto"
    theme: Theme = "academic"
    previous: WebDraftV3 | None = Field(default=None, repr=False)
    refinement_scope: Scope = "page"
    selected_component: str | None = None

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        # V2 permits realistic display addresses in instructions. Keep the
        # legacy .invalid-only source validation unchanged for V1 callers.
        self.parameters.bounded_payload()
        check_resource_id(
            self.context.internal_resource_id,
            "source",
            "WebInputV2",
            "internal_resource_id",
        )
        for value in (
            self.parameters.topic,
            self.parameters.audience,
            self.parameters.description,
            self.parameters.learning_objective,
            *self.parameters.tactics,
            self.context.organization,
            self.context.sender_name,
            self.context.premise,
            self.refinement,
        ):
            if value:
                text_data(value, limit=10000, stage="source")
        context_length = len(self.context.model_dump_json())
        if context_length > 6000:
            raise WebSemanticError(
                "context_bounds",
                "source",
                "WebInputV2",
                observed_length=context_length,
                maximum=6000,
            )
        return self

    @model_validator(mode="after")
    def linkage(self) -> Self:
        if (
            self.email.scenario_id != self.scenario_id
            or self.email.scenario_version != self.scenario_version
            or self.email.parameters != self.parameters
            or self.email.artifact.context != self.context
            or self.email.provenance is None
            or email_digest(self.email) != self.email_binding.digest
        ):
            raise WebSemanticError("saved_email_binding", "source", "WebInputV2")
        if self.previous is not None:
            draft = WebDraftV3.model_validate_json(self.previous.model_dump_json())
            if draft.source_digest != source_digest(
                self.scenario_id,
                self.scenario_version,
                self.parameters,
                self.context,
                self.email_binding,
            ):
                raise WebSemanticError("stale_web_source", "source", "WebInputV2")
            if self.refinement_scope == "component" and self.selected_component not in {
                c.id for c in draft.page.components
            }:
                raise WebSemanticError(
                    "selected_component_required", "source", "WebInputV2"
                )
        elif self.refinement_scope != "page":
            raise WebSemanticError("previous_required", "source", "WebInputV2")
        return self
