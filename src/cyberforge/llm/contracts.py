"""Versioned contracts independent of provider SDKs and scenario persistence."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Provider(StrEnum):
    MOCK = "mock"
    GEMINI = "gemini"
    GROQ = "groq"


class ErrorCategory(StrEnum):
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    RATE_LIMIT = "rate_limit"
    BUDGET = "budget_exhausted"
    AUTHORIZATION = "authorization"
    MISSING_CREDENTIALS = "missing_credentials"
    CONFIGURATION = "configuration"
    SCHEMA = "unsupported_schema"
    VALIDATION = "validation"
    SAFETY = "safety_refusal"
    REQUEST = "invalid_request"
    TRANSPORT = "transport"


class ValidationIssue(StrEnum):
    INVALID_JSON = "invalid_json"
    WIRE_SCHEMA = "wire_schema"
    LOCAL_RULE = "local_rule"
    INCOMPATIBLE_COMPONENT_PROPERTY = "incompatible_component_property"
    COMPONENT_COUNT = "component_count"
    COMPONENT_ORDER = "component_order"
    DUPLICATE_COMPONENT_ID = "duplicate_component_id"
    TEXT_BOUNDS = "text_bounds"
    DISPLAY_URL_SYNTAX = "display_url_syntax"
    CONTEXT_TOKEN = "context_token"
    RESOURCE_ID = "resource_id"
    SENDER_NAME = "sender_name"
    CLAIMED_CUES = "claimed_cues"
    SELECTED_COMPONENT = "selected_component"
    AGENT_RULE = "agent_rule"


ComponentType = Literal[
    "header", "hero", "text", "cards", "notice", "form", "actions", "document", "footer"
]
FinishReason = Literal[
    "stop",
    "length",
    "content_filter",
    "tool_calls",
    "function_call",
    "completed",
    "budget_exceeded",
]


class TextBoundsDiagnostic(Contract):
    validation_stage: Literal["recursive_text", "nested_text", "canonical_page"]
    contract: Literal[
        "WebSlotsV2",
        "WebSlotsV3",
        "WebComponentSlotV2",
        "WebPageV2",
        "WebDraftV3",
        "CardV2",
        "FieldV2",
        "ActionV2",
        "Header",
        "Hero",
        "Text",
        "Cards",
        "Notice",
        "Form",
        "Actions",
        "Document",
        "Footer",
    ]
    field_path: str = Field(
        pattern=(
            r"^(?:page\.)?(?:components\[[0-9]+\]\.)?"
            r"(?:(?:items|fields|actions)\[[0-9]+\]\.)?"
            r"(?:title|text|label|id|type|variant|kind|tab_title|context_token|"
            r"internal_resource_id|schema_version|theme|color_mode|layout)$"
        ),
        max_length=160,
    )
    component_type: ComponentType | None = None
    component_index: int | None = Field(default=None, ge=0)
    item_index: int | None = Field(default=None, ge=0)
    reason: Literal["empty", "whitespace_only", "overflow"]
    actual_length: int = Field(ge=0)
    max_length: int = Field(ge=1)
    nonblank_required: bool
    empty: bool
    whitespace_only: bool


WebContractName = Literal[
    "WebSlotsV2",
    "WebSlotsV3",
    "WebComponentSlotV2",
    "WebPageV2",
    "WebContentV3",
    "WebDraftV3",
    "WebInputV2",
    "CardV2",
    "FieldV2",
    "ActionV2",
    "Header",
    "Hero",
    "Text",
    "Cards",
    "Notice",
    "Form",
    "Actions",
    "Document",
    "Footer",
]
WebSemanticStage = Literal[
    "structured_output",
    "recursive_text",
    "recursive_collection",
    "nested_field",
    "canonical_conversion",
    "canonical_page",
    "component_identity",
    "agent_output",
    "source",
    "application",
]
WebSemanticRule = Literal[
    "incompatible_component_property",
    "component_count",
    "duplicate_component_id",
    "component_order",
    "collection_bounds",
    "resource_id",
    "display_url_syntax",
    "field_kind",
    "action_bounds",
    "actions_required",
    "card_bounds",
    "form_contract",
    "page_bounds",
    "unsafe_text",
    "text_bounds",
    "context_token",
    "resource_identity",
    "selected_component",
    "web_source_binding",
    "saved_email_binding",
    "stale_web_source",
    "selected_component_required",
    "previous_required",
    "context_bounds",
    "web_revision",
]


class WebSemanticDiagnostic(Contract):
    """Allowlisted measurements only. Provider values and identifiers stay local."""

    model_config = ConfigDict(strict=True)
    rule: WebSemanticRule
    validation_stage: WebSemanticStage
    contract: WebContractName
    component_index: int | None = Field(default=None, ge=0, le=2**63 - 1)
    conflicting_index: int | None = Field(default=None, ge=0, le=2**63 - 1)
    item_index: int | None = Field(default=None, ge=0, le=2**63 - 1)
    component_type: ComponentType | None = None
    property: (
        Literal[
            "title",
            "text",
            "items",
            "fields",
            "actions",
            "components",
            "label",
            "id",
            "tab_title",
            "internal_resource_id",
            "display_url",
        ]
        | None
    ) = None
    expected_placeholder: Literal["empty_string", "empty_array"] | None = None
    populated: bool | None = None
    observed_length: int | None = Field(default=None, ge=0, le=2**63 - 1)
    observed_count: int | None = Field(default=None, ge=0, le=2**63 - 1)
    minimum: int | None = Field(default=None, ge=0, le=50000)
    maximum: int | None = Field(default=None, ge=0, le=50000)
    expected_position: Literal["first", "last"] | None = None
    subrule: (
        Literal[
            "duplicate",
            "count",
            "missing_actions",
            "missing_submit",
            "field_kind_pair",
            "resource",
            "source_digest",
        ]
        | None
    ) = None


class GenerationError(Exception):
    """Only normalized categories cross the integration boundary."""

    def __init__(
        self,
        category: ErrorCategory,
        retry_after: float | None = None,
        diagnostics: "ProviderDiagnostics | None" = None,
        *,
        validation_issue: ValidationIssue | None = None,
        text_bounds: TextBoundsDiagnostic | None = None,
        web_semantic: WebSemanticDiagnostic | None = None,
        response_received: bool | None = None,
        finish_reason: FinishReason | None = None,
        provider_request_id: str | None = None,
    ):
        self.category = category
        self.retry_after = retry_after
        self.diagnostics = diagnostics
        self.validation_issue = validation_issue
        self.text_bounds = text_bounds
        self.web_semantic = web_semantic
        self.response_received = response_received
        self.finish_reason = finish_reason
        self.provider_request_id = provider_request_id
        super().__init__(category.value)


class GenerationParameters(Contract):
    temperature: float | None = Field(default=0.2, ge=0, le=2)
    max_output_tokens: int | None = Field(default=None, ge=1)
    thinking: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None
    timeout_seconds: float = Field(default=30, gt=0, le=120)


class GenerationRequest(Contract):
    # Callers must construct synthetic input, never pass account/scoring records.
    prompt: str = Field(min_length=1, max_length=24000, repr=False, exclude=True)
    synthetic: Literal[True]
    provider: Provider = Provider.MOCK
    model: str = "mock-v1"
    operation: Literal["text", "structured"] = "text"
    response_format: Literal["json_object"] | None = None
    prompt_version: str = Field(default="connectivity-v1", pattern=r"^[\w.-]{1,64}$")
    schema_version: str | None = Field(default=None, pattern=r"^[\w.-]{1,64}$")
    parameters: GenerationParameters = Field(default_factory=GenerationParameters)


class Usage(Contract):
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)


class ProviderDiagnostics(Contract):
    http_status: int | None = Field(default=None, ge=100, le=599)
    error_type: (
        Literal[
            "invalid_request_error",
            "invalid_request",
            "rate_limit_error",
            "server_error",
            "authentication_error",
            "permission_error",
        ]
        | None
    ) = None
    error_code: (
        Literal[
            "context_length_exceeded",
            "max_tokens_exceeded",
            "max_completion_tokens_exceeded",
            "output_limit_exceeded",
            "json_validate_failed",
            "invalid_json_schema",
            "json_schema_invalid",
            "unsupported_response_format",
            "parameter_unknown",
            "invalid_request",
            "rate_limit_exceeded",
        ]
        | None
    ) = None
    rejection_reason: (
        Literal[
            "schema_rejected",
            "unsupported_schema_keyword",
            "schema_complexity",
            "invalid_parameter",
            "incompatible_parameters",
            "unsupported_response_format",
            "provider_generation_failed",
        ]
        | None
    ) = None
    request_parameter: (
        Literal[
            "model",
            "messages",
            "response_format",
            "response_format.json_schema",
            "response_format.json_schema.name",
            "response_format.json_schema.schema",
            "max_completion_tokens",
            "temperature",
            "reasoning_effort",
        ]
        | None
    ) = None
    kind: Literal[
        "context_limit",
        "output_limit",
        "structured_output",
        "invalid_request",
        "incomplete_response",
        "other",
    ] = "other"


class ProviderResponse(Contract):
    text: str = Field(repr=False, exclude=True)
    actual_model: str | None = None
    usage: Usage = Field(default_factory=Usage)
    finish_reason: FinishReason | None = Field(default=None, exclude=True)
    provider_request_id: str | None = Field(
        default=None, pattern=r"^req_[a-z0-9]{20,64}$", exclude=True
    )


class GenerationTelemetry(Contract):
    provider: Provider
    requested_provider: Provider
    requested_model: str
    effective_model: str
    actual_model: str | None = None
    operation: Literal["text", "structured"]
    prompt_version: str
    schema_version: str | None
    response_format: Literal["json_schema", "json_object"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    provider_request_id: str | None = Field(
        default=None, pattern=r"^req_[a-z0-9]{20,64}$", exclude=True
    )
    requested_parameters: GenerationParameters
    effective_parameters: GenerationParameters
    schema_projection: Literal["groq-artifact-v1-local-resource-id"] | None = None
    elapsed_seconds: float = Field(ge=0)
    usage: Usage = Field(default_factory=Usage)
    status: Literal["success", "error"]
    retry_count: int = Field(default=0, ge=0)
    fallback: bool = False
    error: ErrorCategory | None = None
    local_validation: Literal["passed", "failed"] | None = None
    validation_issue: ValidationIssue | None = None
    provider_diagnostics: ProviderDiagnostics | None = None
    text_bounds: TextBoundsDiagnostic | None = Field(default=None, exclude=True)
    web_semantic: WebSemanticDiagnostic | None = Field(default=None, exclude=True)
    validation_phase: Literal["provider_output", "agent", "application"] | None = Field(
        default=None, exclude=True
    )
    response_received: bool | None = Field(default=None, exclude=True)
    finish_reason: FinishReason | None = Field(default=None, exclude=True)
    attempt: int | None = Field(default=None, ge=1, exclude=True)


class MaterialGenerator(Contract):
    provider: Provider
    model: str | None = Field(
        default=None, max_length=200, pattern=r"^[A-Za-z0-9._:/-]+$"
    )
    response_format: Literal["json_object"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    request_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$", exclude_if=lambda value: value is None
    )

    @classmethod
    def from_response(cls, telemetry: GenerationTelemetry, *, request_id=None):
        import re

        name = telemetry.actual_model
        if telemetry.provider == Provider.MOCK:
            name = telemetry.effective_model
        return cls(
            provider=telemetry.provider,
            model=name
            if name and re.fullmatch(r"[A-Za-z0-9._:/-]{1,200}", name)
            else None,
            response_format="json_object"
            if telemetry.response_format == "json_object"
            else None,
            request_id=request_id
            if telemetry.response_format == "json_object"
            else None,
        )

    def label(self) -> str:
        return f"{self.provider.value} / {self.model or 'модель не вказана'}"


class GenerationResult(Contract):
    text: str = Field(repr=False, exclude=True)
    structured: BaseModel | None = Field(default=None, repr=False, exclude=True)
    telemetry: GenerationTelemetry


class ScenarioContextV1(Contract):
    """Synthetic consistency anchor; carries no learner/account identifiers."""

    schema_version: Literal["scenario-context-v1"]
    organization: str
    sender_name: str
    premise: str
    internal_resource_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class EmailArtifactV1(Contract):
    schema_version: Literal["email-artifact-v1"]
    context: ScenarioContextV1
    subject: str
    body_text: str


class WebArtifactV1(Contract):
    """Plain content slots only; no executable markup or navigable URL."""

    schema_version: Literal["web-artifact-v1"]
    context: ScenarioContextV1
    heading: str
    body_text: str
    action_label: str
