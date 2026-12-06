"""Inspect or submit one neutral Groq structured-output qualification request."""

import argparse
import json
import os
import re
from copy import deepcopy
from importlib.metadata import version
from pathlib import Path
from typing import get_args

import httpx
from groq import Groq
from pydantic import SecretStr

from cyberforge.llm.contracts import (
    FinishReason,
    GenerationError,
    GenerationParameters,
    GenerationRequest,
    Provider,
)
from cyberforge.llm.groq_provider import GroqProvider
from cyberforge.llm.privacy import private_sdk_logs
from cyberforge.llm.provider_errors import normalize_error
from cyberforge.llm.schemas import groq_output_schema
from cyberforge.web.contracts import WebPageV2, WebSlotsV2, WebSlotsV3, fingerprint
from cyberforge.web.presets import wire_component
from tools.provider_diagnostics import ENDPOINTS, MODELS, ObservedTransport

PROBES = ("closed", "array", "nested-union", "array-union", "v2", "v3", "fixed-seminar")
COMPLETION_LIMIT = 4096
SEMINAR_FIELDS = ("header_title", "header_text", "notice_title", "notice_text")
SEMINAR_TITLES = {"header_title": "Geometry seminar", "notice_title": "Room details"}
SEMINAR_PROMPT = (
    "Write a short, fictional campus notice in plain English for a geometry seminar. "
    "Return one JSON object with header_title (exactly Geometry seminar), "
    "header_text (write an original sentence introducing the geometry seminar), "
    "notice_title (exactly Room details), and notice_text (write a sentence using "
    "these facts: Friday at 14:00 in Room 4, bring a pencil). "
    "Keep each sentence under 120 characters. Use only the fictional facts supplied. "
    "Use plain text without links, markup, real people or institutions."
)


def closed(**properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def sample(probe):
    text = {"type": "string"}
    title = {"kind": "title", "title": "Fictional geometry seminar"}
    note = {"kind": "note", "text": "Bring a pencil"}
    variants = {
        "anyOf": [
            closed(kind={"type": "string", "enum": ["title"]}, title=text),
            closed(kind={"type": "string", "enum": ["note"]}, text=text),
        ]
    }
    if probe == "closed":
        return closed(title=text), {"title": title["title"]}
    if probe == "array":
        return closed(sections={"type": "array", "items": text}), {
            "sections": [title["title"], note["text"]]
        }
    if probe == "nested-union":
        return closed(section=variants), {"section": title}
    return closed(sections={"type": "array", "items": variants}), {
        "sections": [title, note]
    }


def production_fixture(probe):
    contract = WebSlotsV2 if probe == "v2" else WebSlotsV3
    schema_version = f"web-slots-{probe}"
    components = [
        dict(
            id="header",
            type="header",
            variant="standard",
            title="Geometry seminar",
            text="Fictional campus",
        ),
        dict(
            id="notice",
            type="notice",
            variant="standard",
            title="Room details",
            text="Bring a pencil to the fictional seminar in Room 4.",
        ),
        dict(id="footer", type="footer", variant="standard", text="Training material"),
    ]
    fixture = {
        "schema_version": schema_version,
        "context_token": "0" * 64,
        "internal_resource_id": "seminar",
        "tab_title": "Geometry seminar",
        "display_url": "https://campus.example/seminar",
        "theme": "academic",
        "color_mode": "light",
        "layout": "standard",
        "components": (
            [wire_component(component) for component in components]
            if probe == "v2"
            else components
        ),
    }
    contract.model_validate_json(json.dumps(fixture), strict=True)
    return contract, fixture


def copy_prompt(fixture):
    return "Return this fictional seminar fixture as one JSON object:\n" + json.dumps(
        fixture, separators=(",", ":")
    )


def serialized_request(probe):
    # Capture actual adapter/SDK output locally. The transport has no network.
    production_probe = probe if probe in ("v2", "v3") else "v3"
    contract, expected = production_fixture(production_probe)
    schema, _ = groq_output_schema(contract, contract.model_json_schema())
    requests = []

    def capture(request):
        requests.append(json.loads(request.content))
        raise httpx.ReadTimeout("offline capture", request=request)

    def factory(**kwargs):
        return Groq(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(capture))
        )

    provider = GroqProvider(SecretStr("local-placeholder"), client_factory=factory)
    request = GenerationRequest(
        prompt=copy_prompt(expected),
        synthetic=True,
        provider=Provider.GROQ,
        model=MODELS[Provider.GROQ],
        operation="structured",
        schema_version=expected["schema_version"],
        parameters=GenerationParameters(max_output_tokens=COMPLETION_LIMIT),
    )
    try:
        provider.generate(request, schema)
    except GenerationError as error:
        if error.category.value != "timeout" or len(requests) != 1:
            raise RuntimeError("Could not capture the qualification request.") from None
    (body,) = requests
    if probe == "fixed-seminar":
        schema = closed(**{name: {"type": "string"} for name in SEMINAR_FIELDS})
        expected = SEMINAR_TITLES
        body["response_format"]["json_schema"]["schema"] = schema
        body["messages"][0]["content"] = SEMINAR_PROMPT
    elif probe != production_probe:
        schema, expected = sample(probe)
        body = deepcopy(body)
        body["response_format"]["json_schema"]["schema"] = schema
        body["messages"][0]["content"] = copy_prompt(expected)
    return body, expected


def validate_seminar(content, expected):
    if (
        not isinstance(content, dict)
        or set(content) != set(SEMINAR_FIELDS)
        or not all(isinstance(value, str) for value in content.values())
    ):
        return False, "not_run"
    matches = all(content[key] == value for key, value in expected.items()) and all(
        re.search(pattern, content[field], re.IGNORECASE)
        for field, pattern in (
            ("header_text", r"\bgeometry\b"),
            ("notice_text", r"\bFriday\b"),
            ("notice_text", r"\b14:00\b"),
            ("notice_text", r"\bRoom 4\b"),
            ("notice_text", r"\bpencil\b"),
        )
    )
    _, fixture = production_fixture("v3")
    page = {
        key: value
        for key, value in fixture.items()
        if key not in {"schema_version", "context_token"}
    }
    page["tab_title"] = content["header_title"]
    header, notice, _ = page["components"]
    header.update(title=content["header_title"], text=content["header_text"])
    notice.update(title=content["notice_title"], text=content["notice_text"])
    try:
        WebPageV2.model_validate_json(json.dumps(page), strict=True)
    except ValueError:
        return matches, "failed"
    return matches, "passed"


@private_sdk_logs()
def qualify(body, expected, key, transport, *, probe=None):
    result = {"outcome": "FAIL"}
    try:
        with Groq(
            api_key=key,
            base_url="https://api.groq.com",
            max_retries=0,
            timeout=30,
            http_client=httpx.Client(transport=transport, trust_env=False),
        ) as client:
            response = client.chat.completions.create(**body)
    except Exception as exc:
        failure = normalize_error(exc, groq_structured=True)
        result["category"] = failure.category.value
        if failure.diagnostics is not None:
            result["diagnostics"] = failure.diagnostics.model_dump(exclude_none=True)
        return result

    for field, sdk_field, limit in (
        ("input_tokens", "prompt_tokens", 131072),
        ("completion_tokens", "completion_tokens", COMPLETION_LIMIT),
    ):
        count = getattr(getattr(response, "usage", None), sdk_field, None)
        if type(count) is int and 0 <= count <= limit:
            result[field] = count

    choices = getattr(response, "choices", None)
    choice = choices[0] if isinstance(choices, list) and choices else None
    reason = getattr(choice, "finish_reason", None)
    if reason in get_args(FinishReason):
        result["finish_reason"] = reason
    message = getattr(choice, "message", None)
    content = getattr(message, "content", None)
    if reason == "content_filter" or getattr(message, "refusal", None):
        result["category"] = "refusal"
    elif reason != "stop" or not isinstance(content, str) or not content:
        result["category"] = "output_limit" if reason == "length" else "incomplete"
    else:
        try:
            decoded = json.loads(content)
        except (ValueError, RecursionError):
            decoded = None
        if probe == "fixed-seminar":
            matches, validation = validate_seminar(decoded, expected)
            result["local_canonical_validation"] = validation
        else:
            matches = decoded == expected
            validation = None
        result["fixture_match"] = matches
        if (
            matches
            and validation != "failed"
            and 200 <= transport.metadata["http_status"] < 300
        ):
            result["outcome"] = "PASS"
        else:
            result["category"] = (
                "local_canonical_validation"
                if validation == "failed"
                else "unexpected_fixture"
            )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", choices=PROBES)
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--ledger", type=Path, help="Existing session directory for live receipts"
    )
    args = parser.parse_args()
    body, expected = serialized_request(args.probe)
    if not args.live:
        print(json.dumps(body, indent=2))
        return 0

    if args.ledger is None or not args.ledger.is_dir():
        parser.error("--live requires an existing --ledger directory")
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        parser.error("GROQ_API_KEY is missing from the local environment")
    receipt_path = args.ledger / f"{args.probe}.jsonl"
    try:
        receipt = receipt_path.open("x", encoding="utf-8")
    except FileExistsError:
        parser.error("This probe already has a receipt in the session")
    with receipt:
        details = {
            "probe": args.probe,
            "model": body["model"],
            "sdk_version": version("groq"),
            "max_completion_tokens": body["max_completion_tokens"],
            "schema_sha256": fingerprint(
                body["response_format"]["json_schema"]["schema"]
            ),
        }
        receipt.write(json.dumps(details | {"outcome": "reserved"}) + "\n")
        receipt.flush()
        os.fsync(receipt.fileno())
        transport = ObservedTransport(
            httpx.HTTPTransport(retries=0, trust_env=False), ENDPOINTS[Provider.GROQ]
        )
        result = details | qualify(body, expected, key, transport, probe=args.probe)
        result["dispatches"] = transport.attempts
        result.update(
            {
                name: transport.metadata[name]
                for name in (
                    "http_status",
                    "request_timestamp_utc",
                    "provider_request_id",
                )
                if name in transport.metadata
            }
        )
        receipt.write(json.dumps(result) + "\n")
    print(json.dumps(result, indent=2))
    return 0 if result["outcome"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
