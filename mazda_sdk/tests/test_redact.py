"""Unit tests for the log redaction helpers."""

import logging

import httpx
import pytest

from mazda import MazdaClient
from mazda.redact import is_sensitive_key, redact_for_log, safe_headers


def test_sensitive_keys_masked():
    payload = {
        "email": "user@example.com",
        "vin": "LS5AXXXXX123456",
        "seriralNo": "SN123",
        "soc": 50,
        "nested": {"access_token": "test_token_123"},
    }

    out = redact_for_log(payload)

    assert out["email"] == "[redacted]"
    assert out["vin"] == "[redacted]"
    assert out["seriralNo"] == "[redacted]"
    assert out["soc"] == 50
    assert out["nested"]["access_token"] == "[redacted]"


def test_long_strings_truncated():
    out = redact_for_log({"note": "x" * 600})

    assert "truncated 100 chars" in out["note"]


def test_safe_headers_keeps_region_only():
    out = safe_headers(
        {
            "selectcountry": "ES",
            "appversion": "V1.12.0",
            "language": "es_ES",
            "x-os-version": "9",
            "authorization": "secret",
        }
    )

    assert out == {
        "selectcountry": "ES",
        "appversion": "V1.12.0",
        "language": "es_ES",
        "x-os-version": "9",
    }


def test_is_sensitive_key():
    assert is_sensitive_key("X-Tsp-User-Token")
    assert is_sensitive_key("seriralNo")
    assert not is_sensitive_key("soc")


@pytest.mark.asyncio
async def test_api_logging_redacts_payloads(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "secret_token", "vin": "LS5AXXXXX123456"},
            },
        )

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="GB",
        language="en_GB",
        device_id="test-device-id",
        enable_api_logging=True,
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"

    with caplog.at_level(logging.WARNING, logger="mazda_sdk"):
        await client.get_vehicles()
    await client.close()

    assert "[redacted]" in caplog.text
    assert "secret_token" not in caplog.text
    assert "test_token_123" not in caplog.text


def test_safe_headers_keeps_timestamps():
    out = safe_headers(
        {
            "X-Tsp-Timestamp": "1700000000000",
            "X-VCS-Timestamp": "1700000000000",
            "X-Tsp-User-Token": "secret",
        }
    )

    assert out == {
        "x-tsp-timestamp": "1700000000000",
        "x-vcs-timestamp": "1700000000000",
    }


@pytest.mark.parametrize("body", ["invalid gateway body with test_command_id", None])
async def test_rejected_response_never_echoes_sensitive_data(caplog, body):
    from mazda import MazdaAPIError
    from mazda.endpoints import MAZDA_CONTROL_RESULT

    def respond(request):
        if body:
            return httpx.Response(503, text=body)
        return httpx.Response(
            503, json={"msg": "failed for test_command_id at https://example.com/hidden_path",
                       "vin": "hidden_vin", "command_id": "test_command_id"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = MazdaClient(httpx_client=http, enable_api_logging=True)
        client.access_token = "test_access_token"
        with caplog.at_level(logging.WARNING, logger="mazda_sdk"):
            with pytest.raises(MazdaAPIError) as caught:
                await client._request(
                    MAZDA_CONTROL_RESULT, {"commandId": "test_command_id"}, auth_required=True
                )
        combined = f"{caplog.text} {caught.value}"
        assert "test_command_id" not in combined
        assert "hidden_vin" not in combined
        assert "hidden_path" not in combined
