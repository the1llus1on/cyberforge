"""Authorized generation/editing and explicit transactional Web persistence."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import select, update

from cyberforge.agents.contracts import EmailDraftV2
from cyberforge.agents.web import WebScenarioAgentV2
from cyberforge.application.email_materials import EmailMaterialService, MaterialState
from cyberforge.domain.accounts import ApplicationError, Role
from cyberforge.domain.scenarios import Scenario
from cyberforge.llm.contracts import (
    ErrorCategory,
    GenerationError,
    GenerationTelemetry,
    MaterialGenerator,
    Provider,
    ValidationIssue,
    WebSemanticRule,
)
from cyberforge.llm.gateway import GenerationFailure
from cyberforge.llm.text_diagnostics import first_text_bounds
from cyberforge.llm.web_diagnostics import WebSemanticError, first_web_semantic
from cyberforge.persistence.models import EmailMaterial, WebMaterial
from cyberforge.web.contracts import (
    EmailBindingV2,
    Preset,
    Scope,
    Theme,
    WebDraftV3,
    WebInputV2,
    WebPageV2,
    email_digest,
    source_digest,
)

STALE_MESSAGE = (
    "Збережений лист або параметри змінилися. Сайт збережено для перегляду, "
    "але він потребує нової генерації. Попередні матеріали не перезаписано."
)


class WebApplicationValidationError(ApplicationError):
    def __init__(self, message: str, diagnostic: GenerationError) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic

    @classmethod
    def binding(cls, message: str, rule: WebSemanticRule):
        detail = WebSemanticError(rule, "application", "WebDraftV3").detail
        return cls(
            message, GenerationError(ErrorCategory.VALIDATION, web_semantic=detail)
        )


@dataclass(frozen=True)
class WebWorkspace:
    scenario: Scenario
    revision: int = 0
    state: MaterialState = MaterialState.EMPTY
    draft: WebDraftV3 | None = field(default=None, repr=False)
    email: EmailDraftV2 | None = field(default=None, repr=False)
    email_binding: EmailBindingV2 | None = None


class WebMaterialService:
    def __init__(self, emails: EmailMaterialService, *, demo: bool = False):
        self.emails = emails
        self.scenarios, self.accounts, self.gateway = (
            emails.scenarios,
            emails.accounts,
            emails.gateway,
        )
        self.demo = demo

    @property
    def available(self) -> bool:
        return self.demo or (not self.emails.demo and self.emails.available)

    @property
    def provider_label(self) -> str:
        if self.demo:
            return "Офлайн-демо · MockLLMProvider / mock-v1 · без AI та мережі"
        if self.emails.demo:
            return "Генерацію сайту не налаштовано."
        return self.emails.provider_label

    def _email(self, db, version, scenario):
        row = db.get(EmailMaterial, version.id)
        if row is None:
            return None, None
        try:
            email = self.emails._validated(
                EmailDraftV2.model_validate_json(json.dumps(row.payload)), scenario
            )
            if (
                row.scenario_revision != scenario.revision
                or row.schema_version != email.schema_version
                or row.source_digest != email.provenance.source_digest
                or row.context != email.artifact.context.model_dump(mode="json")
            ):
                raise ValueError("stale_email")
            return email, EmailBindingV2(
                revision=row.revision, digest=email_digest(email)
            )
        except (
            ValidationError,
            GenerationError,
            ValueError,
            TypeError,
            AttributeError,
        ):
            return None, None

    @staticmethod
    def _revision(db, version_id):
        return (
            db.scalar(
                select(WebMaterial.revision).where(WebMaterial.version_id == version_id)
            )
            or 0
        )

    @staticmethod
    def _validated(draft, scenario, email, binding) -> WebDraftV3:
        value = WebDraftV3.model_validate_json(draft.model_dump_json(warnings=False))
        if (
            email is None
            or binding is None
            or value.scenario_id != scenario.id
            or value.scenario_version != scenario.version
            or value.parameters != scenario.parameters
            or value.context != email.artifact.context
            or value.email_binding != binding
            or value.source_digest
            != source_digest(
                scenario.id,
                scenario.version,
                scenario.parameters,
                email.artifact.context,
                binding,
            )
        ):
            raise WebSemanticError("web_source_binding", "application", "WebDraftV3")
        return value

    def load(self, token, expected: Scenario) -> WebWorkspace:
        with self.accounts.transaction() as db:
            current, version = self.emails._current(db, token, expected, write=False)
            email, binding = self._email(db, version, current)
            row = db.get(WebMaterial, version.id)
            if row is None:
                return WebWorkspace(current, email=email, email_binding=binding)
            value = None
            try:
                value = WebDraftV3.model_validate_json(json.dumps(row.payload))
                # Never expose even stale content from a different resource/version.
                if (
                    value.scenario_id != current.id
                    or value.scenario_version != current.version
                ):
                    value = None
                    raise ValueError("identity")
                self._validated(value, current, email, binding)
                if (
                    row.scenario_revision != current.revision
                    or row.email_revision != binding.revision
                    or row.email_digest != binding.digest
                    or row.source_digest != value.source_digest
                    or row.schema_version != value.schema_version
                ):
                    raise ValueError("stale_web")
            except (
                ValidationError,
                GenerationError,
                ValueError,
                TypeError,
                AttributeError,
            ):
                return WebWorkspace(
                    current, row.revision, MaterialState.REVIEW, value, email, binding
                )
            return WebWorkspace(
                current, row.revision, MaterialState.SAVED, value, email, binding
            )

    def _check(self, db, token, workspace, *, write):
        current, version = self.emails._current(
            db, token, workspace.scenario, write=write
        )
        if self._revision(db, version.id) != workspace.revision:
            raise WebApplicationValidationError.binding(
                "Сайт змінено в іншому редакторі. Чернетку залишено.", "web_revision"
            )
        email, binding = self._email(db, version, current)
        if email is None or binding is None:
            raise WebApplicationValidationError.binding(
                "Спочатку збережіть валідний лист цієї версії сценарію.",
                "saved_email_binding",
            )
        if workspace.email_binding != binding:
            raise WebApplicationValidationError.binding(
                STALE_MESSAGE, "saved_email_binding"
            )
        return current, version, email, binding

    def check(self, token, workspace, *, write=True):
        with self.accounts.transaction() as db:
            current, _, _, _ = self._check(db, token, workspace, write=write)
            return current

    def generate(
        self,
        token,
        workspace,
        *,
        previous=None,
        refinement=None,
        refinement_scope: Scope = "page",
        selected_component=None,
        preset: Preset = "auto",
        theme: Theme = "academic",
        request_id: str | None = None,
        on_validated: Callable[[GenerationTelemetry], None] | None = None,
    ) -> WebDraftV3:
        with self.accounts.transaction() as db:
            current, _, email, binding = self._check(db, token, workspace, write=True)
        if not self.available:
            raise ApplicationError(self.provider_label)
        result = None
        try:
            if previous is not None:
                previous = self._validated(previous, current, email, binding)
            source = WebInputV2(
                synthetic=True,
                scenario_id=current.id,
                scenario_version=current.version,
                parameters=current.parameters,
                context=email.artifact.context,
                email=email,
                email_binding=binding,
                previous=previous,
                refinement=refinement or None,
                refinement_scope=refinement_scope,
                selected_component=selected_component,
                preset=preset,
                theme=theme,
            )
            gateway = None if self.demo else self.emails.generation_gateway(token)
            if gateway is None or (
                self.emails.interactive and gateway.config.provider == Provider.MOCK
            ):
                from cyberforge.application.web_demo import demo_gateway

                gateway = demo_gateway(source)
            result = WebScenarioAgentV2(gateway).run(source)
            if result.draft is None or result.status != "pending_review":
                raise result.failure()
            value = self._validated(
                result.draft.model_copy(
                    update={
                        "generator": MaterialGenerator.from_response(
                            result.telemetry[-1], request_id=request_id
                        )
                    }
                ),
                current,
                email,
                binding,
            )
        except (ValidationError, ValueError, TypeError) as error:
            message = (
                "Дані сайту або межі змін не пройшли перевірку. "
                "Використовуйте синтетичний текст і дозволені компоненти."
            )
            text_bounds = (
                first_text_bounds(error)
                if result is not None and isinstance(error, ValidationError)
                else None
            )
            semantic = first_web_semantic(error)
            if text_bounds is not None or semantic is not None:
                metadata = dict(
                    validation_issue=ValidationIssue.TEXT_BOUNDS
                    if text_bounds is not None
                    else None,
                    text_bounds=text_bounds,
                    web_semantic=semantic,
                )
                diagnostic = (
                    GenerationFailure(
                        ErrorCategory.VALIDATION,
                        result.telemetry[-1].model_copy(
                            update={
                                "status": "error",
                                "error": ErrorCategory.VALIDATION,
                                "validation_phase": "application",
                                **metadata,
                            }
                        ),
                    )
                    if result is not None
                    else GenerationError(ErrorCategory.VALIDATION, **metadata)
                )
                raise WebApplicationValidationError(message, diagnostic) from None
            raise ApplicationError(message) from None
        try:
            self.check(token, workspace)
        except WebApplicationValidationError as error:
            diagnostic = GenerationFailure(
                ErrorCategory.VALIDATION,
                result.telemetry[-1].model_copy(
                    update={
                        "status": "error",
                        "error": ErrorCategory.VALIDATION,
                        "validation_phase": "application",
                        "web_semantic": error.diagnostic.web_semantic,
                    }
                ),
            )
            raise WebApplicationValidationError(str(error), diagnostic) from None
        if on_validated is not None:
            on_validated(result.telemetry[-1])
        return value

    def edit(self, token, workspace, draft, page: WebPageV2) -> WebDraftV3:
        with self.accounts.transaction() as db:
            current, _, email, binding = self._check(db, token, workspace, write=True)
            try:
                value = self._validated(draft, current, email, binding)
                candidate = WebDraftV3.model_validate_json(
                    json.dumps(
                        value.model_dump(mode="json")
                        | {"page": page.model_dump(mode="json")}
                    )
                )
                return self._validated(candidate, current, email, binding)
            except (ValidationError, ValueError, TypeError, AttributeError):
                raise ApplicationError(
                    "Неприпустима композиція або властивості сайту."
                ) from None

    def save(self, token, workspace, draft) -> WebWorkspace:
        with self.accounts.transaction(write=True) as db:
            current, version, email, binding = self._check(
                db, token, workspace, write=True
            )
            try:
                value = self._validated(draft, current, email, binding)
            except (ValidationError, ValueError, TypeError, AttributeError):
                raise ApplicationError(STALE_MESSAGE) from None
            now = datetime.now(UTC).replace(tzinfo=None)
            values = dict(
                revision=workspace.revision + 1,
                scenario_revision=current.revision,
                email_revision=binding.revision,
                email_digest=binding.digest,
                source_digest=value.source_digest,
                schema_version=value.schema_version,
                payload=value.model_dump(mode="json"),
                updated_at=now,
            )
            if workspace.revision == 0:
                actor = self.accounts.require(
                    db, token, Role.INSTRUCTOR, Role.ADMINISTRATOR
                )
                db.add(
                    WebMaterial(
                        version_id=version.id,
                        created_by=actor.id,
                        created_at=now,
                        **values,
                    )
                )
            else:
                result = db.execute(
                    update(WebMaterial)
                    .where(
                        WebMaterial.version_id == version.id,
                        WebMaterial.revision == workspace.revision,
                    )
                    .values(**values)
                )
                if result.rowcount != 1:
                    raise ApplicationError("Сайт уже змінено в іншому редакторі.")
            db.flush()
            saved = WebWorkspace(
                current, values["revision"], MaterialState.SAVED, value, email, binding
            )
        return saved
