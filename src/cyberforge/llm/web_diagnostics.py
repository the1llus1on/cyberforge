"""Carry fixed Web rule metadata across Pydantic without exporting its inputs."""

from typing import get_args

from pydantic import ValidationError

from cyberforge.llm.contracts import (
    ComponentType,
    WebContractName,
    WebSemanticDiagnostic,
    WebSemanticRule,
    WebSemanticStage,
)
from cyberforge.llm.text_diagnostics import _index_after


class WebSemanticError(ValueError):
    def __init__(
        self,
        rule: WebSemanticRule,
        stage: WebSemanticStage,
        contract: WebContractName,
        **measurements,
    ) -> None:
        super().__init__(rule)
        try:
            self.detail = WebSemanticDiagnostic(
                rule=rule, validation_stage=stage, contract=contract, **measurements
            )
        except (ValueError, TypeError):
            self.detail = None


def semantic_detail(detail: dict) -> WebSemanticDiagnostic | None:
    error = detail.get("ctx", {}).get("error")
    if type(error) is not WebSemanticError or error.detail is None:
        return None
    result = error.detail
    location = detail.get("loc", ())
    position = _index_after(location, "components")
    if result.component_index is None and position is not None:
        # Nested Pydantic errors can carry a fixed discriminator after the index.
        discriminator = location.index("components") + 2
        component_type = (
            location[discriminator] if discriminator < len(location) else None
        )
        result = result.model_copy(
            update={
                "component_index": position,
                "component_type": (
                    component_type
                    if component_type in get_args(ComponentType)
                    else result.component_type
                ),
            }
        )
    if result.item_index is None:
        for field in ("items", "fields", "actions"):
            if (index := _index_after(location, field)) is not None:
                result = result.model_copy(update={"item_index": index})
                break
    return result


def first_web_semantic(error: ValueError) -> WebSemanticDiagnostic | None:
    if type(error) is WebSemanticError:
        return error.detail
    if isinstance(error, ValidationError):
        for detail in error.errors(include_input=False, include_url=False):
            if detail["type"] == "value_error":
                return semantic_detail(detail)
    return None
