"""Sanitize SDK exceptions without retaining their message, request or response."""

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import get_args

from cyberforge.llm.contracts import (
    ErrorCategory,
    GenerationError,
    ProviderDiagnostics,
    ValidationIssue,
)

_GROQ_REJECTION_CODES = {
    "invalid_json_schema": "schema_rejected",
    "json_schema_invalid": "schema_rejected",
    "unsupported_response_format": "unsupported_response_format",
    "json_validate_failed": "provider_generation_failed",
    "parameter_unknown": "invalid_parameter",
}
_GROQ_REJECTION_PREFIXES = {
    "unsupported schema keyword:": "unsupported_schema_keyword",
    "schema is too complex": "schema_complexity",
    "incompatible parameters:": "incompatible_parameters",
    "invalid request parameter:": "invalid_parameter",
    "unsupported response format": "unsupported_response_format",
    "invalid json schema": "schema_rejected",
    "invalid schema": "schema_rejected",
    "failed to generate json": "provider_generation_failed",
    "generated json does not match": "provider_generation_failed",
}


def provider_diagnostics(
    error: Exception, status, *, groq_structured: bool = False
) -> ProviderDiagnostics:
    # Inspect only structured SDK error fields. Never keep messages or bodies.
    body = getattr(error, "body", None)
    details = body.get("error", body) if isinstance(body, dict) else {}
    details = details if isinstance(details, dict) else {}
    values = {}
    for field, key in (("error_type", "type"), ("error_code", "code")):
        allowed = get_args(
            get_args(ProviderDiagnostics.model_fields[field].annotation)[0]
        )
        value = details.get(key)
        if key == "code" and value == "parameter_unknown" and not groq_structured:
            continue
        values[field] = value if isinstance(value, str) and value in allowed else None
    code = values.get("error_code")
    if groq_structured and status == 400:
        parameter = details.get("param")
        allowed_parameters = get_args(
            get_args(ProviderDiagnostics.model_fields["request_parameter"].annotation)[
                0
            ]
        )
        if isinstance(parameter, str) and parameter in allowed_parameters:
            values["request_parameter"] = parameter
        reason = _GROQ_REJECTION_CODES.get(code)
        message = details.get("message")
        if reason is None and isinstance(message, str):
            prefix = message[:256].lstrip().lower()
            reason = next(
                (
                    reason
                    for pattern, reason in _GROQ_REJECTION_PREFIXES.items()
                    if prefix.startswith(pattern)
                ),
                None,
            )
        values["rejection_reason"] = reason
    kind = "other"
    if code == "context_length_exceeded":
        kind = "context_limit"
    elif code in {
        "max_tokens_exceeded",
        "max_completion_tokens_exceeded",
        "output_limit_exceeded",
    }:
        kind = "output_limit"
    elif code in {
        "json_validate_failed",
        "invalid_json_schema",
        "json_schema_invalid",
        "unsupported_response_format",
    }:
        kind = "structured_output"
    elif status in {400, 404, 413, 422}:
        kind = "invalid_request"
    return ProviderDiagnostics(
        http_status=status if type(status) is int and 100 <= status <= 599 else None,
        kind=kind,
        **values,
    )


def retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, seconds) if math.isfinite(seconds) else None


def normalize_error(
    error: Exception, *, groq_structured: bool = False
) -> GenerationError:
    if isinstance(error, GenerationError):
        return GenerationError(
            error.category,
            error.retry_after,
            error.diagnostics,
            validation_issue=error.validation_issue,
            text_bounds=error.text_bounds,
            web_semantic=error.web_semantic,
            response_received=error.response_received,
            finish_reason=error.finish_reason,
        )
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    headers = getattr(getattr(error, "response", None), "headers", {})
    retry_after = retry_after_seconds(headers.get("retry-after"))
    if status in {401, 403}:
        category = ErrorCategory.AUTHORIZATION
    elif status == 429:
        category = ErrorCategory.RATE_LIMIT
    elif status in {500, 502, 503, 504}:
        category = ErrorCategory.UNAVAILABLE
    elif status in {408} or "timeout" in type(error).__name__.lower():
        category = ErrorCategory.TIMEOUT
    elif status is not None:
        category = ErrorCategory.REQUEST
    else:
        category = ErrorCategory.TRANSPORT
    diagnostics = provider_diagnostics(error, status, groq_structured=groq_structured)
    return GenerationError(
        category,
        retry_after,
        diagnostics,
        response_received=True if diagnostics.http_status is not None else None,
    )


def generation_message(category: ErrorCategory) -> str:
    return {
        ErrorCategory.UNAVAILABLE: "Провайдер недоступний. Спробуйте пізніше.",
        ErrorCategory.REQUEST: "Провайдер відхилив запит.",
        ErrorCategory.VALIDATION: "Структурована відповідь не пройшла перевірку.",
        ErrorCategory.SCHEMA: "Обрану схему відповіді не підтримано.",
        ErrorCategory.TIMEOUT: "Час очікування генерації вичерпано. Спробуйте пізніше.",
        ErrorCategory.SAFETY: "Генерацію відхилено перевіркою безпеки.",
        ErrorCategory.BUDGET: "Локальний бюджет генерації вичерпано.",
        ErrorCategory.RATE_LIMIT: "Ліміт провайдера вичерпано. Спробуйте пізніше.",
        ErrorCategory.MISSING_CREDENTIALS: "Ключ обраного провайдера не налаштовано.",
        ErrorCategory.AUTHORIZATION: (
            "Провайдер відхилив доступ. Перевірте конфігурацію."
        ),
    }.get(category, "Не вдалося завершити запит. Попередній матеріал збережено.")


VALIDATION_MESSAGES = {
    ValidationIssue.INVALID_JSON: "Відповідь містить некоректний JSON.",
    ValidationIssue.WIRE_SCHEMA: "Поля відповіді не відповідають очікуваній схемі.",
    ValidationIssue.LOCAL_RULE: "Вміст відповіді порушує правила перевірки.",
    ValidationIssue.INCOMPATIBLE_COMPONENT_PROPERTY: (
        "Відповідь містить недопустиму властивість компонента."
    ),
    ValidationIssue.COMPONENT_COUNT: "Кількість компонентів у відповіді недопустима.",
    ValidationIssue.COMPONENT_ORDER: "Порядок компонентів у відповіді недопустимий.",
    ValidationIssue.DUPLICATE_COMPONENT_ID: "Ідентифікатор компонента повторюється.",
    ValidationIssue.TEXT_BOUNDS: "Текст виходить за дозволені межі довжини.",
    ValidationIssue.DISPLAY_URL_SYNTAX: "Недопустимий формат адреси для відображення.",
    ValidationIssue.CONTEXT_TOKEN: (
        "Ідентифікатор контексту у відповіді не збігається з поточним запитом."
    ),
    ValidationIssue.RESOURCE_ID: "Ідентифікатор навчального ресурсу змінився.",
    ValidationIssue.SENDER_NAME: "Ім’я відправника не відповідає контексту.",
    ValidationIssue.CLAIMED_CUES: "Відповідь містить ознаки поза вибором сценарію.",
    ValidationIssue.SELECTED_COMPONENT: (
        "У відповіді відсутній вибраний компонент або змінився його тип."
    ),
    ValidationIssue.AGENT_RULE: "Відповідь порушує правила поточного сценарію.",
}


_TEXT_FIELDS = {
    "tab_title": "заголовок вкладки",
    "title": "заголовок компонента",
    "text": "текст компонента",
    "label": "підпис",
    "items.title": "заголовок картки",
    "items.text": "текст картки",
    "fields.label": "підпис поля форми",
    "actions.label": "підпис дії",
}


def _text_bounds_message(detail) -> str:
    path = detail.field_path
    leaf = path.rsplit(".", 1)[-1]
    for collection in ("items", "fields", "actions"):
        if f".{collection}[" in path:
            leaf = f"{collection}.{leaf}"
            break
    field = _TEXT_FIELDS.get(leaf, "текстове поле")
    if detail.component_index is not None:
        field += f" (компонент {detail.component_index + 1})"
    if detail.item_index is not None:
        field += f", елемент {detail.item_index + 1}"
    if detail.reason == "empty":
        return f"Обов’язкове поле не заповнено ({field})."
    if detail.reason == "whitespace_only":
        return f"Обов’язкове поле містить лише пробільні символи ({field})."
    return (
        f"Перевищено допустиму довжину ({field}). "
        f"Фактична довжина: {detail.actual_length}. "
        f"Максимальна довжина: {detail.max_length}."
    )


def constructor_generation_diagnostic(error: GenerationError) -> tuple[str, str]:
    issue, diagnostics = error.validation_issue, error.diagnostics
    if issue is not None:
        message = VALIDATION_MESSAGES[issue]
        if issue == ValidationIssue.TEXT_BOUNDS and error.text_bounds is not None:
            message = _text_bounds_message(error.text_bounds)
        detail = error.web_semantic
        if (
            issue == ValidationIssue.INCOMPATIBLE_COMPONENT_PROPERTY
            and detail is not None
            and detail.rule == "incompatible_component_property"
            and detail.component_type is not None
            and detail.property is not None
        ):
            message = (
                f"Компонент «{detail.component_type}» містить несумісне поле "
                f"«{detail.property}»."
            )
        code = f"validation.{issue.value}"
    else:
        message = generation_message(error.category)
        code = f"generation.{error.category.value}"
        if diagnostics is not None:
            code = f"provider.{error.category.value}"
            if diagnostics.error_code or diagnostics.kind != "other":
                code += f".{diagnostics.error_code or diagnostics.kind}"
            message = {
                "structured_output": "Провайдер відхилив структуровану генерацію.",
                "incomplete_response": "Провайдер не повернув завершеної відповіді.",
                "output_limit": "Провайдер повідомив про обмеження обсягу відповіді.",
            }.get(diagnostics.kind, message)
        elif error.category in {
            ErrorCategory.REQUEST,
            ErrorCategory.UNAVAILABLE,
            ErrorCategory.TIMEOUT,
            ErrorCategory.AUTHORIZATION,
            ErrorCategory.SAFETY,
            ErrorCategory.TRANSPORT,
        }:
            code = f"provider.{error.category.value}"
    return message, code


def constructor_generation_message(error: GenerationError) -> str:
    message, code = constructor_generation_diagnostic(error)
    return f"{message}\nКод: {code}"
