"""One-shot QRunnable; all delivery uses a queued QObject signal."""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from cyberforge.application.web_materials import WebApplicationValidationError
from cyberforge.domain.accounts import ApplicationError
from cyberforge.llm.contracts import GenerationError
from cyberforge.llm.gateway import GenerationFailure
from cyberforge.llm.provider_errors import (
    constructor_generation_diagnostic,
    generation_message,
)
from cyberforge.ui.constructor_diagnostics import record_failure

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RequestIdentity:
    request_id: str
    session_epoch: str
    scenario_id: int
    version: int
    revision: int
    archive_revision: int
    material_revision: int


class WorkerSignals(QObject):
    finished = Signal(object, object, str)


class EmailWorker(QRunnable):
    def __init__(
        self,
        identity: RequestIdentity,
        signals: WorkerSignals,
        operation: Callable,
        *,
        stage: str,
    ):
        super().__init__()
        self.identity, self.signals, self.operation = identity, signals, operation
        self.stage = stage

    def _generation_error_message(self, error: GenerationError) -> str:
        try:
            explanation, code = constructor_generation_diagnostic(error)
        except Exception:
            explanation = generation_message(error.category)
            code = (
                f"validation.{error.validation_issue.value}"
                if error.validation_issue is not None
                else f"generation.{error.category.value}"
            )
        record_failure(self.identity.request_id, self.stage, error=error)
        telemetry = error.telemetry if isinstance(error, GenerationFailure) else None
        try:
            LOGGER.warning(
                "CyberForge generation stage=%s request_id=%s category=%s issue=%s "
                "provider=%s model=%s prompt_version=%s schema_version=%s "
                "diagnostics=%s",
                self.stage,
                self.identity.request_id,
                error.category.value,
                error.validation_issue.value if error.validation_issue else None,
                telemetry.provider.value if telemetry else None,
                telemetry.effective_model if telemetry else None,
                telemetry.prompt_version if telemetry else None,
                telemetry.schema_version if telemetry else None,
                error.diagnostics.model_dump(exclude_none=True)
                if error.diagnostics
                else None,
            )
        except Exception:
            # Configured logging handlers must not interfere with error delivery.
            pass
        return (
            f"{explanation}\nКод: {code}"
            f"\nІдентифікатор запиту: {self.identity.request_id}"
        )

    @Slot()
    def run(self) -> None:
        draft, message = None, ""
        try:
            draft = self.operation()
        except GenerationError as error:
            message = self._generation_error_message(error)
        except WebApplicationValidationError as error:
            diagnostic = error.diagnostic
            if diagnostic.validation_issue is not None:
                message = self._generation_error_message(diagnostic)
            else:
                record_failure(self.identity.request_id, self.stage, error=diagnostic)
                message = f"{error}\nІдентифікатор запиту: {self.identity.request_id}"
        except ApplicationError as error:
            message = str(error)
        except Exception:
            # Never forward raw provider/graph exceptions, prompts or credentials.
            message = "Генерацію не завершено. Попередній матеріал збережено."
            record_failure(self.identity.request_id, self.stage)
            message += f"\nІдентифікатор запиту: {self.identity.request_id}"
        self.signals.finished.emit(self.identity, draft, message)
