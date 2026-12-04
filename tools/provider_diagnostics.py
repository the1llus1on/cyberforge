"""One explicitly authorized neutral request per invocation and ledger slot."""

import argparse
import json
import logging
import os
import re
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import httpx
from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError

from cyberforge.llm.config import GatewayConfig
from cyberforge.llm.contracts import (
    Contract,
    GenerationError,
    GenerationParameters,
    GenerationRequest,
    Provider,
)
from cyberforge.llm.gateway import GenerationFailure, LLMGateway
from cyberforge.llm.gemini_provider import GeminiProvider
from cyberforge.llm.groq_provider import GroqProvider

STAGES = ("direct-text", "direct-json", "gateway-text", "gateway-json")
MODELS = {Provider.GROQ: "openai/gpt-oss-120b", Provider.GEMINI: "gemini-4-hydrogen"}
ENDPOINTS = {
    Provider.GROQ: "https://api.groq.com/openai/v1/chat/completions",
    Provider.GEMINI: "https://generativelanguage.googleapis.com/v1/interactions",
}
SDKS = {Provider.GROQ: "groq", Provider.GEMINI: "google-genai"}
KEY_NAMES = {Provider.GROQ: "GROQ_API_KEY", Provider.GEMINI: "GOOGLE_API_KEY"}
TOKEN_LIMIT = 512
PROMPT = "A plain blue square is shown. State its color in English. "
BLOCK_CODES = frozenset(
    (
        "safety",
        "content_filter",
        "blocked",
        "prohibited_content",
        "spii",
        "blocklist",
        "content_blocked",
        "recitation",
    )
)
PLAIN_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}
SAFE_CODES = (
    frozenset(
        """
    invalid_request_error invalid_request permissions_error permission_error
    model_permission_blocked_org model_permission_blocked_project
    rate_limit_error rate_limit_exceeded authentication_error server_error
    invalid_api_key model_not_found context_length_exceeded max_tokens_exceeded
    max_completion_tokens_exceeded json_validate_failed invalid_json_schema
    json_schema_invalid unsupported_response_format invalid_argument
    permission_denied unauthenticated resource_exhausted unavailable
    service_unavailable deadline_exceeded not_found failed_precondition
    parameter_unknown authentication payment_required quota_exceeded
    too_many_requests unimplemented api_error
""".split()
    )
    | BLOCK_CODES
)
MESSAGE_PREFIXES = {
    "failed to generate json": "Provider could not generate JSON matching the schema.",
    "generated json does not match": "Generated JSON did not match the schema.",
    "invalid schema": "Provider rejected the response schema.",
    "invalid json schema": "Provider rejected the response schema.",
    "response_format": "Provider reported a response_format problem.",
    "unsupported response format": "Provider reported an unsupported response format.",
    "the model is overloaded": "Provider reported model overload.",
    "the service is currently unavailable": "Provider reported service unavailability.",
    "the model is not available": "Provider reported model unavailability.",
    "api key not valid": "Provider reported an invalid API key.",
    "invalid api key": "Provider reported an invalid API key.",
}
REQUEST_ID = re.compile(
    r"(?:req_[0-9A-Za-z]{12,64}|[0-9A-Fa-f]{16,64}|"
    r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})"
)


class Answer(Contract):
    answer: str


def safe_code(value):
    if isinstance(value, str) and value.lower() in SAFE_CODES:
        return value
    return None


def safe_http_error(body):
    error = body.get("error", body) if isinstance(body, dict) else {}
    error = error if isinstance(error, dict) else {}
    message = error.get("message")
    summary = None
    if isinstance(message, str):
        lowered = message.lstrip().lower()
        summary = next(
            (
                value
                for pattern, value in MESSAGE_PREFIXES.items()
                if lowered.startswith(pattern)
            ),
            "[redacted: no recognized diagnostic message]",
        )
    return {
        "provider_error_type": safe_code(error.get("type"))
        or safe_code(error.get("status")),
        "provider_error_code": (
            error["code"]
            if type(error.get("code")) is int and 400 <= error["code"] <= 599
            else safe_code(error.get("code"))
        ),
        "redacted_error_message": summary,
    }


class ObservedTransport(httpx.BaseTransport):
    """Measure actual HTTP submissions and refuse any second submission."""

    def __init__(self, delegate: httpx.BaseTransport, endpoint: str):
        self.delegate = delegate
        self.endpoint = httpx.URL(endpoint)
        self.attempts = 0
        self.blocked = 0
        self.metadata = {}

    def handle_request(self, request):
        if self.attempts or request.method != "POST" or request.url != self.endpoint:
            self.blocked += 1
            raise httpx.TransportError("Unexpected diagnostic dispatch.")
        self.attempts += 1
        self.metadata["request_timestamp_utc"] = datetime.now(UTC).isoformat()
        response = self.delegate.handle_request(request)
        self.metadata["http_status"] = response.status_code
        for header in (
            "x-request-id",
            "x-groq-request-id",
            "x-goog-request-id",
            "request-id",
        ):
            candidate = response.headers.get(header, "")
            if REQUEST_ID.fullmatch(candidate):
                self.metadata["provider_request_id"] = candidate
                break
        if response.is_error:
            try:
                response.read()
                self.metadata.update(safe_http_error(response.json()))
            except ValueError:
                self.metadata["redacted_error_message"] = (
                    "[redacted: non-JSON error body]"
                )
        return response

    def close(self):
        self.delegate.close()


def prompt(structured):
    return PROMPT + (
        "Return one JSON object with an answer field."
        if structured
        else "Reply with one word."
    )


def direct(client, provider, key, structured):
    request_prompt = prompt(structured)
    model = MODELS[provider]
    if provider == Provider.GROQ:
        headers = {"Authorization": f"Bearer {key.get_secret_value()}"}
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": request_prompt}],
            "max_completion_tokens": TOKEN_LIMIT,
            "reasoning_effort": "low",
        }
        if structured:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "cyberforge_artifact",
                    "strict": True,
                    "schema": PLAIN_SCHEMA,
                },
            }
    else:
        headers = {"x-goog-api-key": key.get_secret_value()}
        payload = {
            "model": model,
            "input": request_prompt,
            "store": False,
            "background": False,
            "stream": False,
            "generation_config": {
                "thinking_level": "low",
                "thinking_summaries": "none",
                "max_output_tokens": TOKEN_LIMIT,
            },
        }
        if structured:
            payload["response_format"] = {
                "type": "text",
                "mime_type": "application/json",
                "schema": Answer.model_json_schema(),
            }
    result = client.post(ENDPOINTS[provider], json=payload, headers=headers)
    if not result.is_success:
        return None, "http_error"
    body = result.json()
    if provider == Provider.GROQ:
        choice = body["choices"][0]
        if (
            choice["message"].get("refusal")
            or choice.get("finish_reason") == "content_filter"
        ):
            return None, "safety_refusal"
        if choice.get("finish_reason") != "stop":
            return None, "incomplete_response"
        return choice["message"]["content"], None
    if body.get("status") != "completed" or body.get("errors"):
        return None, "interaction_not_completed"
    steps = body["steps"]
    if any(step.get("error") for step in steps):
        return None, "interaction_error_step"
    return "".join(
        part["text"]
        for step in steps
        if step["type"] == "model_output"
        for part in step.get("content", [])
        if part["type"] == "text"
    ), None


def through_gateway(client, provider, key, structured):
    if provider == Provider.GROQ:
        from groq import Groq

        adapter = GroqProvider(
            key, client_factory=lambda **kwargs: Groq(http_client=client, **kwargs)
        )
    else:
        from google import genai

        def gemini_client(**kwargs):
            options = kwargs["http_options"].model_copy(update={"httpx_client": client})
            return genai.Client(**(kwargs | {"http_options": options}))

        adapter = GeminiProvider(key, client_factory=gemini_client)
    config = GatewayConfig(provider=provider, model=MODELS[provider], max_retries=0)
    gateway = LLMGateway(config, {provider: adapter})
    request = GenerationRequest(
        synthetic=True,
        prompt=prompt(structured),
        provider=provider,
        model=config.model,
        operation="structured" if structured else "text",
        prompt_version="neutral-diagnostics-v1",
        schema_version="neutral-answer-v1" if structured else None,
        parameters=GenerationParameters(
            temperature=None, max_output_tokens=TOKEN_LIMIT, thinking="low"
        ),
    )
    return gateway.generate(request, Answer if structured else None)


def run_stage(provider, stage, key, delegate):
    observed = ObservedTransport(delegate, ENDPOINTS[provider])
    sdk = SDKS[provider]
    report = {
        "provider": provider.value,
        "stage": stage,
        "model": MODELS[provider],
        "endpoint": ENDPOINTS[provider],
        "api_version": "v1",
        "client": "httpx" if stage.startswith("direct-") else sdk,
        "httpx_version": version("httpx"),
        "provider_sdk_version": version(sdk),
        "http_status": None,
        "provider_error_type": None,
        "provider_error_code": None,
        "redacted_error_message": None,
        "provider_request_id": None,
        "request_timestamp_utc": None,
        "local_validation": None,
        "validation_issue": None,
    }
    failure = None
    with httpx.Client(
        transport=observed, timeout=30, trust_env=False, follow_redirects=False
    ) as client:
        structured = stage.endswith("-json")
        try:
            if stage.startswith("direct-"):
                output, failure = direct(client, provider, key, structured)
            else:
                result = through_gateway(client, provider, key, structured)
                output = result.text
                report["local_validation"] = result.telemetry.local_validation
            if failure is None:
                try:
                    answer = (
                        Answer.model_validate_json(output, strict=True).answer
                        if structured
                        else output
                    )
                    if (
                        not isinstance(answer, str)
                        or answer.strip().lower().rstrip(".") != "blue"
                    ):
                        failure = "unexpected_answer"
                except ValidationError:
                    failure = "local_validation"
                if stage.startswith("direct-") and structured:
                    report["local_validation"] = (
                        "failed" if failure == "local_validation" else "passed"
                    )
        except GenerationError as error:
            failure = error.category.value
            if isinstance(error, GenerationFailure):
                report["local_validation"] = error.telemetry.local_validation
                report["validation_issue"] = error.validation_issue
        except httpx.TimeoutException:
            failure = "timeout"
        except httpx.HTTPError:
            failure = "transport"
        except (ValueError, TypeError, KeyError, IndexError):
            failure = "invalid_response" if observed.attempts else "configuration"
    if observed.blocked or (failure is None and observed.attempts != 1):
        failure = "unexpected_dispatch"
    status = observed.metadata.get("http_status")
    if str(observed.metadata.get("provider_error_code")).lower() in BLOCK_CODES:
        failure = "safety_refusal"
    if failure == "http_error":
        failure = {
            400: "invalid_request",
            401: "authorization",
            403: "authorization",
            404: "endpoint_or_model_not_found",
            408: "timeout",
            429: "rate_limit",
        }.get(status, "unavailable" if status >= 500 else "http_error")
    return (
        report
        | observed.metadata
        | {
            "result": failure or "pass",
            "network_requests": observed.attempts,
            "blocked_requests": observed.blocked,
        }
    )


def run_live(provider, stage, directory):
    """Reserve the stage atomically before reaching the network."""
    name = KEY_NAMES[provider]
    value = os.environ.get(name)
    if value is None:
        value = dotenv_values(".env", interpolate=False).get(name)
    if not value or not value.strip():
        raise SystemExit(
            "Missing credential for the selected provider. No request sent."
        )
    key = SecretStr(value)
    position = STAGES.index(stage)
    if position:
        prior = directory / STAGES[position - 1] / "result.json"
        if not prior.is_file() or json.loads(prior.read_text())["result"] != "pass":
            raise SystemExit("Previous stage did not pass. No request sent.")
    slot = directory / stage
    try:
        slot.mkdir(parents=True)
    except FileExistsError:
        raise SystemExit("This stage is already reserved. No request sent.") from None

    report = run_stage(
        provider, stage, key, httpx.HTTPTransport(retries=0, trust_env=False)
    )
    (slot / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["result"] == "pass" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=[p.value for p in MODELS])
    parser.add_argument("stage", choices=STAGES)
    parser.add_argument("--session", required=True)
    parser.add_argument(
        "--live", action="store_true", help="Use only with explicit owner approval."
    )
    args = parser.parse_args()
    if not args.live:
        parser.error("Live dispatch requires explicit authorization and --live.")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", args.session) is None:
        parser.error("Invalid session label.")
    os.umask(0o077)
    # This dedicated process emits only its explicit, sanitized diagnostic record.
    logging.disable(logging.CRITICAL)
    directory = Path(".local/provider-diagnostics") / args.session / args.provider
    return run_live(Provider(args.provider), args.stage, directory)


if __name__ == "__main__":
    raise SystemExit(main())
