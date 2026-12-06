"""Bounded, explicit Groq strict subset; canonical validation remains Pydantic."""

from copy import deepcopy
from typing import Literal

from pydantic import BaseModel

from cyberforge.llm.contracts import (
    EmailArtifactV1,
    ErrorCategory,
    GenerationError,
    WebArtifactV1,
)


def groq_output_schema(
    output_type: type[BaseModel], schema: dict
) -> tuple[dict, Literal["groq-artifact-v1-local-resource-id"] | None]:
    """Only canonical V1 artifacts delegate this exact regex to local validation.

    The gateway must validate every response against the original output_type.
    All other patterns/constraints still pass through the rejecting strict check.
    This projection must not be used by the raw provider without that validator.
    """
    from cyberforge.web.contracts import WebSlotsV3

    if output_type is WebSlotsV3:
        return groq_strict_schema(schema, web_slots_v3=True), None
    if output_type not in (EmailArtifactV1, WebArtifactV1):
        return groq_strict_schema(schema), None
    projected = deepcopy(schema)
    try:
        resource_id = projected["$defs"]["ScenarioContextV1"]["properties"][
            "internal_resource_id"
        ]
        if resource_id.get("pattern") != r"^[a-zA-Z0-9_-]{1,64}$":
            raise GenerationError(ErrorCategory.SCHEMA)
        del resource_id["pattern"]
    except KeyError:
        raise GenerationError(ErrorCategory.SCHEMA) from None
    return groq_strict_schema(projected), "groq-artifact-v1-local-resource-id"


def groq_strict_schema(schema: dict, *, web_slots_v3: bool = False) -> dict:
    from cyberforge.web.contracts import REGISTRY, WebSlotsV3

    definitions = schema.get("$defs", {})

    def visit(
        node: dict,
        seen: frozenset[str] = frozenset(),
        depth: int = 0,
        path: tuple[str, ...] = (),
    ) -> dict:
        if depth > 12:
            raise GenerationError(ErrorCategory.SCHEMA)
        node = deepcopy(node)
        node.pop("title", None)
        node.pop("description", None)
        node.pop("$defs", None)
        if "$ref" in node:
            ref = node.pop("$ref")
            if (
                node
                or not ref.startswith("#/$defs/")
                or ref in seen
                or ref[8:] not in definitions
            ):
                raise GenerationError(ErrorCategory.SCHEMA)
            return visit(definitions[ref[8:]], seen | {ref}, depth + 1, path)
        if "const" in node:
            node["enum"] = [node.pop("const")]
        if web_slots_v3 and path == ("components", "[]"):
            # Only the Web component array can use a union. Pydantic uses a
            # tagged oneOf locally; Groq receives its equivalent disjoint anyOf.
            if set(node) == {"discriminator", "oneOf"}:
                discriminator = node["discriminator"]
                if discriminator.get("propertyName") != "type":
                    raise GenerationError(ErrorCategory.SCHEMA)
                branches = node["oneOf"]
                mapping = discriminator.get("mapping", {})
                if mapping != {
                    kind: f"#/$defs/{model.__name__}SlotV3"
                    for kind, model in REGISTRY.items()
                } or branches != [{"$ref": mapping[kind]} for kind in REGISTRY]:
                    raise GenerationError(ErrorCategory.SCHEMA)
            elif set(node) == {"anyOf"}:
                branches = node["anyOf"]
            else:
                raise GenerationError(ErrorCategory.SCHEMA)
            projected = [
                visit(branch, seen, depth + 1, (*path, kind))
                for kind, branch in zip(REGISTRY, branches, strict=False)
            ]
            if len(branches) != len(REGISTRY) or any(
                branch.get("type") != "object"
                or branch.get("properties", {}).get("type")
                != {"type": "string", "enum": [kind]}
                or set(branch["properties"]) != set(model.model_fields)
                for (kind, model), branch in zip(
                    REGISTRY.items(), projected, strict=True
                )
            ):
                raise GenerationError(ErrorCategory.SCHEMA)
            return {"anyOf": projected}
        kind = node.get("type")
        if kind == "object":
            properties = node.get("properties", {})
            if (
                node.get("additionalProperties") is not False
                or set(node.get("required", [])) != set(properties)
                or set(node)
                - {"type", "properties", "required", "additionalProperties"}
            ):
                raise GenerationError(ErrorCategory.SCHEMA)
            node["properties"] = {
                key: visit(value, seen, depth + 1, (*path, key))
                for key, value in properties.items()
            }
        elif kind == "array":
            if set(node) != {"type", "items"}:
                raise GenerationError(ErrorCategory.SCHEMA)
            node["items"] = visit(node["items"], seen, depth + 1, (*path, "[]"))
        elif kind in {"string", "integer", "number", "boolean", "null"}:
            if set(node) - {"type", "enum"}:
                raise GenerationError(ErrorCategory.SCHEMA)
        else:
            raise GenerationError(ErrorCategory.SCHEMA)
        return node

    if schema.get("type") != "object":
        raise GenerationError(ErrorCategory.SCHEMA)
    projected = visit(schema)
    if web_slots_v3:
        properties = projected["properties"]
        if (
            set(properties) != set(WebSlotsV3.model_fields)
            or properties["schema_version"]
            != {"type": "string", "enum": ["web-slots-v3"]}
            or properties["components"].get("type") != "array"
        ):
            raise GenerationError(ErrorCategory.SCHEMA)
    return projected
