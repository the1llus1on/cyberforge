"""Exercise neutral diagnostics with the pinned SDKs and in-memory HTTP only."""

import json
from pathlib import Path
from runpy import run_path

import httpx
import pytest
from pydantic import SecretStr

from cyberforge.llm.contracts import Provider

tool = run_path(
    str(Path(__file__).resolve().parents[1] / "tools/provider_diagnostics.py")
)
KEY = SecretStr("fixture-credential")


@pytest.mark.parametrize("provider", [Provider.GROQ, Provider.GEMINI])
@pytest.mark.parametrize("mode", ["text", "json"])
def test_neutral_gateway_matches_direct_request(provider, mode):
    requests = []
    model = tool["MODELS"][provider]
    output = '{"answer":"blue"}' if mode == "json" else "blue"

    def send(request):
        requests.append(json.loads(request.content))
        assert str(request.url) == tool["ENDPOINTS"][provider]
        if provider == Provider.GROQ:
            result = {
                "model": model,
                "choices": [{"finish_reason": "stop", "message": {"content": output}}],
            }
        else:
            result = {
                "id": "synthetic",
                "status": "completed",
                "model": model,
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": output}],
                    }
                ],
            }
        return httpx.Response(200, json=result)

    for client in ("direct", "gateway"):
        report = tool["run_stage"](
            provider, f"{client}-{mode}", KEY, httpx.MockTransport(send)
        )
        assert report["result"] == "pass"
        assert report["network_requests"] == 1 and report["blocked_requests"] == 0
        assert report["http_status"] == 200 and report["request_timestamp_utc"]
        assert report["local_validation"] == ("passed" if mode == "json" else None)
        assert KEY.get_secret_value() not in str(report)
    assert requests[0] == requests[1]


@pytest.mark.parametrize("stage", ["direct-json", "gateway-json"])
def test_known_error_records_only_fixed_message_and_request_id(stage):
    def send(request):
        return httpx.Response(
            400,
            headers={"x-request-id": "req_012345678901"},
            json={
                "error": {
                    "type": "invalid_request_error",
                    "code": "json_validate_failed",
                    "message": (
                        "Failed to generate JSON. Sensitive suffix: alice@example.com."
                    ),
                    "failed_generation": "fixture-credential",
                }
            },
        )

    report = tool["run_stage"](Provider.GROQ, stage, KEY, httpx.MockTransport(send))
    assert report["result"] == "invalid_request"
    assert (
        report["redacted_error_message"]
        == "Provider could not generate JSON matching the schema."
    )
    assert report["provider_request_id"] == "req_012345678901"
    assert report["provider_error_code"] == "json_validate_failed"
    assert report["network_requests"] == 1
    assert "alice@example.com" not in str(report) and "fixture-credential" not in str(
        report
    )


@pytest.mark.parametrize("code", [503, "service_unavailable"])
def test_unknown_gemini_message_and_header_never_leak(code):
    def send(request):
        return httpx.Response(
            503,
            headers={"x-request-id": "fixture-credential"},
            json={
                "error": {
                    "code": code,
                    "status": "UNAVAILABLE",
                    "message": "Private response@example.com",
                }
            },
        )

    report = tool["run_stage"](
        Provider.GEMINI, "gateway-text", KEY, httpx.MockTransport(send)
    )
    assert report["network_requests"] == 1
    assert report["result"] == "unavailable" and report["http_status"] == 503
    assert (
        report["provider_error_code"] == code
        and report["provider_error_type"] == "UNAVAILABLE"
    )
    assert report["provider_request_id"] is None
    assert "response@example.com" not in str(
        report
    ) and "fixture-credential" not in str(report)


@pytest.mark.parametrize("stage", ["direct-text", "gateway-text"])
def test_reported_content_block_stops_the_stage(stage):
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            400, json={"error": {"code": "content_blocked", "message": "private"}}
        )
    )
    report = tool["run_stage"](Provider.GEMINI, stage, KEY, transport)
    assert report["result"] == "safety_refusal"
    assert report["provider_error_code"] == "content_blocked"
    assert report["network_requests"] == 1
    assert "private" not in str(report)


def test_transport_rejects_other_endpoints_and_repeat_submissions():
    endpoint = tool["ENDPOINTS"][Provider.GROQ]
    transport = tool["ObservedTransport"](
        httpx.MockTransport(lambda _: httpx.Response(200)), endpoint
    )
    with httpx.Client(transport=transport) as client:
        with pytest.raises(httpx.TransportError):
            client.post(endpoint + "?extra=1")
        assert transport.attempts == 0
        client.post(endpoint)
        with pytest.raises(httpx.TransportError):
            client.post(endpoint)
    assert transport.attempts == 1 and transport.blocked == 2


def test_ledger_blocks_repeat_and_later_stage_after_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEY.get_secret_value())

    def factory(**kwargs):
        assert kwargs == {"retries": 0, "trust_env": False}
        return httpx.MockTransport(lambda _: httpx.Response(503))

    monkeypatch.setattr(httpx, "HTTPTransport", factory)
    assert tool["run_live"](Provider.GROQ, "direct-text", tmp_path) == 1
    report = json.loads((tmp_path / "direct-text" / "result.json").read_text())
    assert report["network_requests"] == 1
    with pytest.raises(SystemExit, match="already reserved"):
        tool["run_live"](Provider.GROQ, "direct-text", tmp_path)
    with pytest.raises(SystemExit, match="Previous stage did not pass"):
        tool["run_live"](Provider.GROQ, "direct-json", tmp_path)
