"""Bounded local logs for sanitized interactive generation diagnostics."""

import json
import logging
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock

from PySide6.QtCore import QStandardPaths

from cyberforge.agents.prompts import EMAIL_PROMPT_VERSION
from cyberforge.agents.web import WEB_PROMPT_VERSION, WEB_PROMPT_VERSION_V3
from cyberforge.llm.config import APPROVED_MODELS
from cyberforge.llm.contracts import (
    ErrorCategory,
    GenerationError,
    GenerationTelemetry,
    Provider,
)
from cyberforge.llm.gateway import GenerationFailure
from cyberforge.llm.provider_errors import constructor_generation_diagnostic

_MAX_BYTES = 256 * 1024
_BACKUPS = 2
_WRITE_LOCK = Lock()


def diagnostic_path() -> Path:
    app_data = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppLocalDataLocation
    )
    if not app_data:
        raise OSError("local diagnostics path unavailable")
    return Path(app_data) / "diagnostics" / "constructor-failures.jsonl"


class _DiagnosticHandler(RotatingFileHandler):
    def handleError(self, record: logging.LogRecord) -> None:
        raise OSError("could not write constructor diagnostics") from None


def _write(path: Path, record: dict) -> None:
    line = json.dumps(
        {key: value for key, value in record.items() if value is not None}
    )
    with _WRITE_LOCK:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = _DiagnosticHandler(
            path, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8"
        )
        try:
            handler.handle(
                logging.LogRecord(__name__, logging.INFO, "", 0, line, (), None)
            )
        finally:
            handler.close()


def _inference_metadata(telemetry: GenerationTelemetry) -> dict:
    return {
        "provider_request_id": telemetry.provider_request_id,
        "response_format": telemetry.response_format,
        "actual_model": telemetry.actual_model
        if telemetry.actual_model in APPROVED_MODELS[telemetry.provider]
        else None,
        "usage": telemetry.usage.model_dump(exclude_none=True),
        "wire_validation": telemetry.local_validation,
    }


def record_web_inference(
    request_id: str, *, refinement: bool, telemetry: GenerationTelemetry
) -> bool:
    if (
        not re.fullmatch(r"[0-9a-f]{32}", request_id)
        or telemetry.provider != Provider.GROQ
        or telemetry.response_format != "json_object"
        or telemetry.schema_version != "web-slots-v3"
        or telemetry.prompt_version != WEB_PROMPT_VERSION_V3
        or telemetry.response_received is not True
        or telemetry.status != "success"
        or telemetry.local_validation != "passed"
    ):
        return False
    try:
        _write(
            diagnostic_path().with_name("constructor-successes.jsonl"),
            {
                "timestamp_utc": datetime.now(UTC).isoformat(),
                "request_id": request_id,
                "material_type": "web",
                "operation": "refine" if refinement else "initial",
                "outcome": "pending_review",
                "provider": telemetry.provider.value,
                "model": telemetry.effective_model,
                "prompt_version": telemetry.prompt_version,
                "schema_version": telemetry.schema_version,
                "finish_reason": telemetry.finish_reason,
                "attempt": telemetry.attempt,
                "retry_count": telemetry.retry_count,
                "fallback": telemetry.fallback,
                "canonical_validation": "passed",
                "application_validation": "passed",
                "source_binding": "passed",
                **_inference_metadata(telemetry),
            },
        )
    except Exception:
        return False
    return True


def record_failure(
    request_id: str,
    stage: str,
    *,
    error: GenerationError | None = None,
) -> bool:
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        return False
    if stage not in {"email_initial", "email_refine", "web_initial", "web_refine"}:
        return False
    try:
        material_type, operation = stage.split("_")
        record = {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "request_id": request_id,
            "material_type": material_type,
            "operation": operation,
            "outcome": "failed",
        }
        if error is not None:
            record["outcome"] = (
                "validation_failed"
                if error.category == ErrorCategory.VALIDATION
                else "failed"
            )
            record["category"] = error.category.value
            _, record["diagnostic_code"] = constructor_generation_diagnostic(error)
            if error.diagnostics is not None:
                record["provider_diagnostics"] = error.diagnostics.model_dump(
                    exclude_none=True
                )
            if isinstance(error, GenerationFailure):
                telemetry = error.telemetry
                if telemetry.response_format == "json_object":
                    record.update(_inference_metadata(telemetry))
                record["provider"] = telemetry.provider.value
                if telemetry.effective_model in APPROVED_MODELS[telemetry.provider]:
                    record["model"] = telemetry.effective_model
                if telemetry.prompt_version in {
                    EMAIL_PROMPT_VERSION,
                    WEB_PROMPT_VERSION,
                    WEB_PROMPT_VERSION_V3,
                }:
                    record["prompt_version"] = telemetry.prompt_version
                if telemetry.schema_version in {
                    "email-slots-v1",
                    "web-slots-v2",
                    "web-slots-v3",
                }:
                    record["schema_version"] = telemetry.schema_version
                record["attempt"] = telemetry.attempt
                record["validation_phase"] = telemetry.validation_phase
                if telemetry.local_validation == "failed":
                    record["validation_stage"] = "structured_output"
            record["response_received"] = error.response_received
            record["finish_reason"] = error.finish_reason
            if error.text_bounds is not None:
                record.update(error.text_bounds.model_dump(exclude_none=True))
            if error.web_semantic is not None:
                record["semantic_detail"] = error.web_semantic.model_dump(
                    exclude_none=True
                )
                record["validation_stage"] = error.web_semantic.validation_stage
                if record.get("validation_phase") is None:
                    record["validation_phase"] = (
                        "source"
                        if error.category == ErrorCategory.REQUEST
                        or error.web_semantic.validation_stage == "source"
                        else "application"
                    )
        _write(diagnostic_path(), record)
    except Exception:
        # A diagnostic storage failure must never change the generation result.
        return False
    return True
