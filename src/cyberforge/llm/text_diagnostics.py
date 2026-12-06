"""Extract only known text-rule metadata from structured validation failures."""

import json
from typing import get_args

from pydantic import ValidationError

from cyberforge.llm.contracts import ComponentType, TextBoundsDiagnostic

_COMPONENT_TYPES = frozenset(get_args(ComponentType))
_PATH_FIELDS = frozenset(
    {
        "page",
        "components",
        "items",
        "fields",
        "actions",
        "title",
        "text",
        "label",
        "id",
        "type",
        "variant",
        "kind",
        "tab_title",
        "context_token",
        "internal_resource_id",
        "schema_version",
        "theme",
        "color_mode",
        "layout",
    }
)


class TextBoundsError(ValueError):
    def __init__(
        self, *, stage, contract, path, value, limit, nonblank, component_type
    ):
        super().__init__("text_bounds")
        self.path = path
        self.stage = stage
        self.contract = contract
        self.actual_length = len(value)
        self.max_length = limit
        self.nonblank_required = nonblank
        self.empty = value == ""
        self.whitespace_only = bool(value) and not value.strip()
        # The existing validator checks required nonblank text first.
        self.reason = "overflow"
        if nonblank and self.empty:
            self.reason = "empty"
        elif nonblank and self.whitespace_only:
            self.reason = "whitespace_only"
        self.component_type = component_type


def _index_after(path, field):
    for name, index in zip(path, path[1:], strict=False):
        if name == field and type(index) is int:
            return index
    return None


def text_bounds_diagnostic(detail: dict, *, response_json: str | None = None):
    error = detail.get("ctx", {}).get("error")
    if type(error) is not TextBoundsError:
        return None
    location = detail.get("loc", ())
    # Canonical union errors can include the discriminator label in the location.
    index = _index_after(location, "components")
    discriminator = (
        location.index("components") + 2 if index is not None else len(location)
    )
    if discriminator < len(location) and location[discriminator] in _COMPONENT_TYPES:
        if (
            discriminator + 1 == len(location)
            or type(location[discriminator + 1]) is not int
        ):
            location = location[:discriminator] + location[discriminator + 1 :]
    path = location + error.path
    if any(
        not (
            type(part) is int
            and part >= 0
            or type(part) is str
            and part in _PATH_FIELDS
        )
        for part in path
    ):
        return None
    component_index = _index_after(path, "components")
    component_type = error.component_type
    if (
        component_type is None
        and component_index is not None
        and response_json is not None
    ):
        try:
            data = json.loads(response_json)
            if path[0] == "page":
                data = data["page"]
            kind = data["components"][component_index].get("type")
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            kind = None
        if isinstance(kind, str) and kind in _COMPONENT_TYPES:
            component_type = kind
    item_index = next(
        (
            index
            for field in ("items", "fields", "actions")
            if (index := _index_after(path, field)) is not None
        ),
        None,
    )
    field_path = "".join(
        f"[{part}]" if type(part) is int else f".{part}" for part in path
    ).lstrip(".")
    return TextBoundsDiagnostic(
        validation_stage=error.stage,
        contract=error.contract,
        field_path=field_path,
        component_type=component_type,
        component_index=component_index,
        item_index=item_index,
        reason=error.reason,
        actual_length=error.actual_length,
        max_length=error.max_length,
        nonblank_required=error.nonblank_required,
        empty=error.empty,
        whitespace_only=error.whitespace_only,
    )


def first_text_bounds(error: ValidationError, *, response_json: str | None = None):
    for detail in error.errors(include_input=False, include_url=False):
        try:
            diagnostic = text_bounds_diagnostic(detail, response_json=response_json)
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            # Diagnostics are optional and never replace the original error.
            continue
        if diagnostic is not None:
            return diagnostic
    return None
