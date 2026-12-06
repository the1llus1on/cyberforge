"""Single retry/fallback/validation boundary for future orchestrators."""

import random
import time
from collections.abc import Callable, Mapping
from typing import Protocol

from pydantic import BaseModel, PydanticInvalidForJsonSchema, ValidationError

from cyberforge.llm.config import (
    APPROVED_MODELS,
    THINKING_LEVELS,
    GatewayConfig,
    validate_selection,
)
from cyberforge.llm.contracts import (
    ErrorCategory,
    GenerationError,
    GenerationRequest,
    GenerationResult,
    GenerationTelemetry,
    Provider,
    ProviderResponse,
    Usage,
    ValidationIssue,
    WebSemanticDiagnostic,
)
from cyberforge.llm.limits import RateLimiter
from cyberforge.llm.schemas import groq_output_schema
from cyberforge.llm.text_diagnostics import TextBoundsError, first_text_bounds
from cyberforge.llm.web_diagnostics import WebSemanticError, semantic_detail

RETRYABLE = {ErrorCategory.TIMEOUT, ErrorCategory.UNAVAILABLE, ErrorCategory.RATE_LIMIT}
FALLBACK_ALLOWED = {ErrorCategory.TIMEOUT, ErrorCategory.UNAVAILABLE}
LOCAL_RULE_ISSUES = {
    issue.value: issue
    for issue in (
        ValidationIssue.INCOMPATIBLE_COMPONENT_PROPERTY,
        ValidationIssue.COMPONENT_COUNT,
        ValidationIssue.COMPONENT_ORDER,
        ValidationIssue.DUPLICATE_COMPONENT_ID,
        ValidationIssue.TEXT_BOUNDS,
        ValidationIssue.DISPLAY_URL_SYNTAX,
    )
}


def _validation_issue(
    error: ValidationError,
    output_type: type[BaseModel] | None = None,
) -> tuple[ValidationIssue, WebSemanticDiagnostic | None]:
    from cyberforge.web.contracts import COMPONENT_CONTENT_FIELDS, REGISTRY, WebSlotsV3

    # A field path or validator message can include model-controlled text.
    # Export only a fixed code, with no input, locations, or messages.
    for detail in error.errors(include_input=False, include_url=False):
        if detail["type"] == "json_invalid":
            return ValidationIssue.INVALID_JSON, None
        if output_type is WebSlotsV3 and detail["type"] == "extra_forbidden":
            path = detail["loc"]
            if len(path) == 4 and path[0] == "components":
                _, index, kind, name = path
                if (
                    type(index) is int
                    and kind in REGISTRY
                    and name in COMPONENT_CONTENT_FIELDS
                    and name not in REGISTRY[kind].model_fields
                ):
                    return (
                        ValidationIssue.INCOMPATIBLE_COMPONENT_PROPERTY,
                        WebSemanticDiagnostic(
                            rule="incompatible_component_property",
                            validation_stage="structured_output",
                            contract="WebSlotsV3",
                            component_index=index,
                            component_type=kind,
                            property=name,
                        ),
                    )
        if detail["type"] == "value_error":
            rule = detail.get("ctx", {}).get("error")
            if type(rule) is TextBoundsError:
                return ValidationIssue.TEXT_BOUNDS, None
            if type(rule) is WebSemanticError:
                return (
                    LOCAL_RULE_ISSUES.get(rule.args[0], ValidationIssue.LOCAL_RULE),
                    semantic_detail(detail),
                )
            if type(rule) is ValueError and len(rule.args) == 1:
                code = rule.args[0]
                if isinstance(code, str) and code in LOCAL_RULE_ISSUES:
                    return LOCAL_RULE_ISSUES[code], None
            return ValidationIssue.LOCAL_RULE, None
    return ValidationIssue.WIRE_SCHEMA, None


class LLMProvider(Protocol):
    def generate(
        self, request: GenerationRequest, schema: dict | None
    ) -> ProviderResponse: ...


class TelemetrySink(Protocol):
    """Optional metadata-only sink; persistence is deferred."""

    def record(self, telemetry: GenerationTelemetry) -> None: ...


class GenerationFailure(GenerationError):
    def __init__(
        self,
        category: ErrorCategory,
        telemetry: GenerationTelemetry,
        retry_after: float | None = None,
    ):
        super().__init__(
            category,
            retry_after,
            telemetry.provider_diagnostics,
            validation_issue=telemetry.validation_issue,
            text_bounds=telemetry.text_bounds,
            web_semantic=telemetry.web_semantic,
            response_received=telemetry.response_received,
            finish_reason=telemetry.finish_reason,
            provider_request_id=telemetry.provider_request_id,
        )
        self.telemetry = telemetry


class LLMGateway:
    def __init__(
        self,
        config: GatewayConfig,
        providers: Mapping[Provider, LLMProvider],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        sink: TelemetrySink | None = None,
        limiter: RateLimiter | None = None,
    ) -> None:
        self.config = config
        self._providers = dict(providers)
        self._clock, self._sleep, self._jitter = clock, sleep, jitter
        self._limiter = limiter or RateLimiter(config.limits, clock)
        self._sink = sink

    @staticmethod
    def topic_advisory(request, prepared, key, admit):
        from cyberforge.llm.topic_transport import send_topic_request

        return send_topic_request(request, prepared, key, admit)

    def _backup_for(self, request: GenerationRequest) -> tuple[Provider, str] | None:
        if request.provider == Provider.MOCK:
            return None
        backup = self.config.backup
        if backup is not None:
            if (
                backup.enabled
                and backup.access_verified
                and (request.provider, request.model)
                == (self.config.provider, self.config.model)
            ):
                return backup.provider, backup.model
            return None
        # Deprecated compatibility path, using the same one-hop execution loop.
        if self.config.fallback_to_groq and request.provider == Provider.GEMINI:
            return Provider.GROQ, "openai/gpt-oss-120b"
        return None

    def generate(
        self, request: GenerationRequest, output_type: type[BaseModel] | None = None
    ) -> GenerationResult:
        from cyberforge.web.contracts import WebSlotsV2, WebSlotsV3

        started = self._clock()
        active = request
        retries = 0
        fallback = False
        response = None
        validation = None
        error = None
        retry_after = None
        structured = None
        schema_projection = None
        response_format = None
        provider_request_id = None
        diagnostics = None
        validation_issue = None
        text_bounds = web_semantic = response_received = finish_reason = None
        dispatches = 0
        single_dispatch = output_type in (WebSlotsV2, WebSlotsV3)
        try:
            if (request.operation == "structured") != (output_type is not None):
                raise GenerationError(ErrorCategory.CONFIGURATION)
            if output_type is not None and request.schema_version is None:
                raise GenerationError(ErrorCategory.CONFIGURATION)
            if (
                request.response_format == "json_object"
                and output_type is not WebSlotsV3
            ):
                raise GenerationError(ErrorCategory.CONFIGURATION)
            if output_type is WebSlotsV3 and (
                request.provider != Provider.GROQ
                or request.model != "openai/gpt-oss-120b"
                or request.schema_version != "web-slots-v3"
            ):
                raise GenerationError(ErrorCategory.CONFIGURATION)
            while True:
                validate_selection(
                    active.provider, active.model, active.parameters.thinking
                )
                if (
                    active.model == "gemini-4-hydrogen"
                    and active.parameters.temperature is not None
                ):
                    active = active.model_copy(
                        update={
                            "parameters": active.parameters.model_copy(
                                update={"temperature": None}
                            )
                        }
                    )
                schema_projection = None
                try:
                    schema = (
                        output_type.model_json_schema()
                        if output_type and active.response_format is None
                        else None
                    )
                except PydanticInvalidForJsonSchema:
                    raise GenerationError(ErrorCategory.SCHEMA) from None
                if schema is not None and active.provider == Provider.GROQ:
                    schema, schema_projection = groq_output_schema(output_type, schema)
                provider = self._providers.get(active.provider)
                if provider is None:
                    raise GenerationError(ErrorCategory.CONFIGURATION)
                attempt = 0
                try:
                    while True:
                        self._limiter.reserve(active, schema)
                        try:
                            if attempt:
                                retries += 1
                            dispatches += 1
                            if active.provider == Provider.GROQ:
                                response_format = active.response_format
                                if schema is not None:
                                    response_format = "json_schema"
                            else:
                                response_format = None
                            response = provider.generate(active, schema)
                            break
                        except GenerationError as exc:
                            delay = min(
                                self.config.max_backoff_seconds,
                                2**attempt + self._jitter(),
                            )
                            if exc.category == ErrorCategory.RATE_LIMIT:
                                self._limiter.defer(
                                    active.provider.value,
                                    exc.retry_after
                                    if exc.retry_after is not None
                                    else delay,
                                )
                            if (
                                single_dispatch
                                or exc.category not in RETRYABLE
                                or attempt >= self.config.max_retries
                            ):
                                raise
                            if exc.retry_after is not None:
                                if exc.retry_after > self.config.max_backoff_seconds:
                                    raise
                                delay = max(delay, exc.retry_after)
                            self._sleep(delay)
                            attempt += 1
                    break
                except GenerationError as exc:
                    target = None if single_dispatch else self._backup_for(request)
                    if (
                        not fallback
                        and target is not None
                        and exc.category in FALLBACK_ALLOWED
                    ):
                        target_provider, target_model = target
                        validate_selection(target_provider, target_model, None)
                        parameters = request.parameters
                        thinking = parameters.thinking
                        if (
                            thinking is not None
                            and thinking not in THINKING_LEVELS[target_model]
                        ):
                            # Fixed compatibility mappings; no AUTO routing.
                            mapped = {"minimal": "low", "xhigh": "high"}.get(thinking)
                            if mapped is None:
                                raise GenerationError(
                                    ErrorCategory.CONFIGURATION
                                ) from None
                            parameters = parameters.model_copy(
                                update={"thinking": mapped}
                            )
                        active = active.model_copy(
                            update={
                                "provider": target_provider,
                                "model": target_model,
                                "parameters": parameters,
                            }
                        )
                        fallback = True
                    else:
                        raise
            if output_type is not None:
                try:
                    structured = output_type.model_validate_json(
                        response.text, strict=True
                    )
                    validation = "passed"
                except ValidationError as exc:
                    validation = "failed"
                    issue, detail = _validation_issue(exc, output_type)
                    raise GenerationError(
                        ErrorCategory.VALIDATION,
                        validation_issue=issue,
                        web_semantic=detail,
                        text_bounds=(
                            first_text_bounds(exc, response_json=response.text)
                            if issue == ValidationIssue.TEXT_BOUNDS
                            else None
                        ),
                    ) from None
        except GenerationError as exc:
            error = exc.category
            retry_after = exc.retry_after
            diagnostics = exc.diagnostics
            validation_issue = exc.validation_issue
            text_bounds = exc.text_bounds
            web_semantic = exc.web_semantic
            response_received = exc.response_received
            finish_reason = exc.finish_reason
            provider_request_id = exc.provider_request_id
        except Exception:
            # Unexpected transport/schema implementation details are never exported.
            error = ErrorCategory.TRANSPORT
        telemetry = GenerationTelemetry(
            provider=active.provider,
            requested_provider=request.provider,
            requested_model=request.model
            if request.model in APPROVED_MODELS[request.provider]
            else "<invalid-model>",
            effective_model=active.model
            if active.model in APPROVED_MODELS[active.provider]
            else "<invalid-model>",
            actual_model=response.actual_model if response else None,
            operation=request.operation,
            prompt_version=request.prompt_version,
            schema_version=request.schema_version,
            response_format=response_format,
            provider_request_id=response.provider_request_id
            if response
            else provider_request_id,
            requested_parameters=request.parameters,
            effective_parameters=active.parameters,
            schema_projection=schema_projection,
            elapsed_seconds=max(0, self._clock() - started),
            usage=response.usage if response else Usage(),
            status="error" if error else "success",
            retry_count=retries,
            fallback=fallback,
            error=error,
            local_validation=validation,
            validation_issue=validation_issue,
            provider_diagnostics=diagnostics,
            text_bounds=text_bounds,
            web_semantic=web_semantic,
            validation_phase="provider_output" if validation == "failed" else None,
            response_received=(True if response is not None else response_received)
            if dispatches
            else False,
            finish_reason=response.finish_reason
            if response is not None
            else finish_reason,
            attempt=dispatches or None,
        )
        if self._sink is not None:
            try:
                self._sink.record(telemetry)
            except Exception:
                # Best-effort observability must not leak sink errors or cause
                # callers to repeat an otherwise completed cloud generation.
                pass
        if error is not None:
            raise GenerationFailure(error, telemetry, retry_after) from None
        return GenerationResult(
            text=response.text, structured=structured, telemetry=telemetry
        )
