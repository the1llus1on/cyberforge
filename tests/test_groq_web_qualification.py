"""Exercise only in-memory qualification transports."""

import json
import sys
from importlib import import_module
from pathlib import Path

import httpx
import pytest

from cyberforge.llm.contracts import Provider


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return import_module("tools.groq_web_qualification")


@pytest.mark.parametrize(
    "probe", ("closed", "array", "nested-union", "array-union", "v2", "v3")
)
def test_offline_requests_and_one_dispatch(tool, probe):
    body, expected = tool.serialized_request(probe)
    assert body["max_completion_tokens"] == 4096
    assert body["temperature"] == 0.2
    assert "reasoning_effort" not in body
    response_format = body["response_format"]["json_schema"]
    assert response_format["strict"] is True
    assert response_format["name"] == "cyberforge_artifact"

    def handler(request):
        assert json.loads(request.content) == body
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(expected),
                        },
                    }
                ]
            },
        )

    transport = tool.ObservedTransport(
        httpx.MockTransport(handler), tool.ENDPOINTS[Provider.GROQ]
    )
    result = tool.qualify(body, expected, "synthetic-probe-key", transport)
    assert result == {"outcome": "PASS", "finish_reason": "stop", "fixture_match": True}
    assert transport.attempts == 1 and transport.blocked == 0


def test_failed_provider_response_reports_no_raw_details(tool):
    body, expected = tool.serialized_request("v3")

    def handler(request):
        return httpx.Response(
            400,
            json={
                "error": {
                    "type": "invalid_request_error",
                    "message": "Invalid JSON schema: secret details",
                    "failed_generation": "private output",
                }
            },
        )

    transport = tool.ObservedTransport(
        httpx.MockTransport(handler), tool.ENDPOINTS[Provider.GROQ]
    )
    result = tool.qualify(body, expected, "synthetic-probe-key", transport)
    assert result["outcome"] == "FAIL"
    assert result["diagnostics"]["rejection_reason"] == "schema_rejected"
    assert "secret" not in json.dumps(result)
    assert "private output" not in json.dumps(result)
    assert transport.attempts == 1 and transport.blocked == 0


def test_dry_run_and_reserved_receipt_never_initialize_live_transport(
    tool, monkeypatch, tmp_path, capsys
):
    def forbidden(**kwargs):
        pytest.fail("live transport initialized")

    monkeypatch.setenv("GROQ_API_KEY", "synthetic-probe-key")
    monkeypatch.setattr(httpx, "HTTPTransport", forbidden)
    monkeypatch.setattr(sys, "argv", ["probe", "v3"])
    assert tool.main() == 0
    assert "synthetic-probe-key" not in capsys.readouterr().out

    (tmp_path / "v3.jsonl").touch()
    monkeypatch.setattr(
        sys, "argv", ["probe", "v3", "--live", "--ledger", str(tmp_path)]
    )
    with pytest.raises(SystemExit, match="2"):
        tool.main()
    assert "already has a receipt" in capsys.readouterr().err


@pytest.mark.parametrize(
    "updates,match,validation,outcome",
    [
        ({}, True, "passed", "PASS"),
        (
            {"notice_text": "Bring a pencil on Friday at 14:00 in Room 40."},
            False,
            "passed",
            "FAIL",
        ),
        ({"header_text": "<script>geometry</script>"}, True, "failed", "FAIL"),
        ({"extra": "private"}, False, "not_run", "FAIL"),
    ],
)
def test_fixed_seminar_qualifies_generated_content_and_canonical_page(
    tool, updates, match, validation, outcome
):
    body, expected = tool.serialized_request("fixed-seminar")
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema == {
        "type": "object",
        "properties": {key: {"type": "string"} for key in tool.SEMINAR_FIELDS},
        "required": list(tool.SEMINAR_FIELDS),
        "additionalProperties": False,
    }
    generated = {
        "header_title": "Geometry seminar",
        "header_text": "Explore patterns in geometry at our fictional campus.",
        "notice_title": "Room details",
        "notice_text": "Bring a pencil on Friday at 14:00 in Room 4.",
    } | updates

    def handler(request):
        assert json.loads(request.content) == body
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(generated),
                        },
                    }
                ]
            },
        )

    transport = tool.ObservedTransport(
        httpx.MockTransport(handler), tool.ENDPOINTS[Provider.GROQ]
    )
    result = tool.qualify(
        body, expected, "synthetic-probe-key", transport, probe="fixed-seminar"
    )
    assert result["outcome"] == outcome
    assert result["local_canonical_validation"] == validation
    assert result["fixture_match"] is match
    assert generated["header_text"] not in json.dumps(result)
    assert transport.attempts == 1 and transport.blocked == 0
