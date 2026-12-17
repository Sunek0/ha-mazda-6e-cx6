"""Unit tests for the international (email login) client."""

import asyncio
import base64
import json
import logging
import ssl
import time
from typing import Any, Optional

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from mazda import (
    CommandResultStatus,
    MazdaAPIError,
    MazdaAuthError,
    MazdaCommandAuthError,
    MazdaCommandNotReady,
    MazdaConnectionError,
    MazdaClient,
    MazdaPinError,
    MazdaRateLimitError,
    SeatCapabilities,
    VehicleCapabilities,
    FLASH_HONK_BEE,
    FLASH_HONK_FLASH,
    FLASH_HONK_FLASH_BEE,
    FLASH_HONK_OFF,
)
from mazda.mqtt import (
    aes_cbc_encrypt,
    build_publish_packet,
    normalize_mqtt_params,
    parse_publish,
)
from mazda.client import (
    CAR_CONTROL_REFRESH_THROTTLE_SECONDS,
    MAZDA_REFRESH_THROTTLE_SECONDS,
)
from mazda.endpoints import (
    MAZDA_CA_GET_CAR_CONF_FUNC,
    MAZDA_CHARGE_ADD_PLAN,
    MAZDA_CHARGE_DELETE_PLAN,
    MAZDA_CHARGE_VALIDITY,
    MAZDA_CHECK_CONTROL_CODE,
    MAZDA_CONDITION_INQUIRY,
    MAZDA_CONTROL_AIR_CONDITIONER,
    MAZDA_CONTROL_DEFROST,
    MAZDA_CONTROL_FOTA_PLAN,
    MAZDA_CONTROL_RESULT,
    MAZDA_CONTROL_SEATS_HEAT,
    MAZDA_CONTROL_SEATS_WIND,
    MAZDA_CONTROL_STEERING_WHEEL_HEAT,
    MAZDA_DEPARTURE_ADD_PLAN,
    MAZDA_DEPARTURE_DELETE,
    MAZDA_DEPARTURE_ENABLED,
    MAZDA_DEPARTURE_MODIFY_PLAN,
    MAZDA_DEPARTURE_PLAN_LIST,
    MAZDA_DEPARTURE_VALIDITY,
    MAZDA_GET_MY_CARS,
    MAZDA_GET_MY_CARS_FALLBACK,
    MAZDA_GET_SECURITY_CODE_STATUS,
    MAZDA_GET_SERIAL_NO,
    MAZDA_HEATING_PLAN_ADD,
    MAZDA_HEATING_PLAN_AVAILABILITY,
    MAZDA_HEATING_PLAN_LIST,
    MAZDA_HEATING_PLAN_REMOVE,
    MAZDA_HEATING_PLAN_UPDATE,
    MAZDA_CHARGE_MODIFY_PLAN,
    MAZDA_CHARGE_PERCENTAGE,
    MAZDA_CONTROL_DOORS,
    MAZDA_CONTROL_FLASHING_HONKING,
    MAZDA_CONTROL_TRUNK,
    MAZDA_CONTROL_WINDOWS,
    MAZDA_GET_VEHICLE_CONDITION,
    MAZDA_LOGIN_BY_EMAIL_CODE,
    MAZDA_LOGIN_BY_EMAIL_PASSWORD,
    MAZDA_LOGIN_BY_EMAIL_PASSWORD_V2,
    MAZDA_LOGOUT,
    MAZDA_REFRESH_TOKEN,
    MAZDA_SEND_EMAIL_CODE,
    MAZDA_SEND_DEVICE_CODE,
    MAZDA_VERIFY_DEVICE_CODE,
)

EMAIL = "test.user@example.com"
CODE = "123456"


def _client(handler) -> MazdaClient:
    transport = httpx.MockTransport(handler)
    return MazdaClient(
        country="GB",
        language="en_GB",
        device_id="test-device-id",
        httpx_client=httpx.AsyncClient(transport=transport),
    )


def _split_mqtt_packet(data: bytes) -> tuple[int, bytes]:
    first = data[0]
    multiplier = 1
    remaining = 0
    pos = 1
    while True:
        byte = data[pos]
        pos += 1
        remaining += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            break
        multiplier *= 128
    return first, data[pos : pos + remaining]


class _FakeMqttBroker:
    """In-process MQTT 5.0 broker for the one-shot S05 exchange."""

    def __init__(
        self,
        params: dict[str, Any],
        *,
        secret_key: str = "secret-key-12345",
        reply_condition_after_pings: int = 0,
        connack_reason_code: int = 0,
        service_code: str = "car_condition",
    ) -> None:
        self.reader = asyncio.StreamReader()
        self.writes: list[bytes] = []
        self.close_count = 0
        self.writes_before_close: Optional[int] = None
        self.connect_packet: Optional[bytes] = None
        self.subscribe_packet: Optional[bytes] = None
        self.login_topic: Optional[str] = None
        self.login_payload: Optional[dict[str, Any]] = None
        self.condition_topic: Optional[str] = None
        self.condition_payload: Optional[dict[str, Any]] = None
        self.pings = 0
        self.params = params
        self.secret_key = secret_key
        self.reply_condition_after_pings = reply_condition_after_pings
        self.connack_reason_code = connack_reason_code
        self.service_code = service_code
        self._condition_sent = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        first, body = _split_mqtt_packet(data)
        if first == 0x10:
            self.connect_packet = data
            self.reader.feed_data(
                bytes([0x20, 0x03, 0x00, self.connack_reason_code & 0xFF, 0x00])
            )
        elif first == 0x82:
            self.subscribe_packet = data
            self.reader.feed_data(b"\x90\x05\x00\x01\x00\x00\x00")
        elif first == 0x30:
            self._on_publish(first, body)
        elif first == 0xC0:
            self.pings += 1
            if (
                not self._condition_sent
                and self.condition_payload is not None
                and self.pings >= self.reply_condition_after_pings
            ):
                self._feed_condition_response()

    def _on_publish(self, first: int, body: bytes) -> None:
        topic, payload, _packet_id = parse_publish(first, body)
        if "loginout" in topic:
            self.login_topic = topic
            self.login_payload = payload
            self.reader.feed_data(
                build_publish_packet(
                    "$vdp/login-did/server/loginout",
                    {
                        "r": payload["r"],
                        "rs": [{"params": {"secretKey": self.secret_key}}],
                    },
                )
            )
            return
        self.condition_topic = topic
        self.condition_payload = payload
        if self.reply_condition_after_pings == 0:
            self._feed_condition_response()

    def _feed_condition_response(self) -> None:
        payload = self.condition_payload
        if payload is None:
            return
        self._condition_sent = True
        req_id = payload["r"]
        encrypted = aes_cbc_encrypt(
            [{"service_code": self.service_code, "params": self.params}],
            self.secret_key,
            req_id,
        )
        self.reader.feed_data(
            build_publish_packet(
                "$vdp/device-did/properties/get/res",
                {"r": req_id, "rs": encrypted},
            )
        )

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.writes_before_close = len(self.writes)
        self.close_count += 1

    async def wait_closed(self) -> None:
        pass


def _install_fake_broker(monkeypatch, broker: _FakeMqttBroker) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def fake_open_connection(host, port, *, ssl=None, server_hostname=None):
        captured["host"] = host
        captured["port"] = port
        captured["ssl"] = ssl
        captured["server_hostname"] = server_hostname
        return broker.reader, broker

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    return captured


MQTT_BROKER_PARAMS: dict[str, Any] = {
    "soc": 71,
    "remainedPowerMile": 320,
    "totalOdometer": 12000,
    "driverDoor": 0,
    "passengerDoor": 0,
    "leftRearDoor": 0,
    "rightRearDoor": 0,
    "trunk": 0,
    "driverDoorLock": 0,
    "passengerDoorLock": 0,
    "diverWindow": 0,
    "passengerWindow": 0,
    "lfTyrePressure": 240,
}


def _mqtt_config(**overrides: Any) -> dict[str, Any]:
    info: dict[str, Any] = {
        "clusterInfos": [{"brokerUrl": "ssl://broker.example", "brokerPort": 8883}],
        "topicInfos": [
            {
                "msgType": "loginout",
                "pubTopics": ["$vdp/login-did/client/loginout"],
                "subTopics": ["$vdp/login-did/server/loginout"],
            },
            {
                "msgType": "properties",
                "pubTopics": ["$vdp/device-did/properties/get/req"],
                "subTopics": ["$vdp/device-did/properties/get/res"],
            },
            {
                "msgType": "event",
                "subTopics": ["$vdp/device-did/device-did/server/event"],
            },
            {
                "msgType": "command",
                "subTopics": ["$vdp/device-did/device-did/client/action"],
            },
        ],
        "vin": "VIN-PLACEHOLDER-1",
        "carId": "car-1",
    }
    info.update(overrides)
    return {"mqttConnectionInfos": [info]}


@pytest.mark.asyncio
async def test_request_email_code_encrypts_email_and_sends_app_headers():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = request.url
        captured["method"] = request.method
        captured["headers"] = request.headers
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    await client.request_email_code(EMAIL)
    await client.close()

    assert captured["method"] == "POST"
    assert captured["url"].path == MAZDA_SEND_EMAIL_CODE
    assert captured["headers"]["appid"] == "cma"
    assert captured["headers"]["appversion"] == "V1.2.3"
    assert captured["headers"]["apptype"] == "IOS"
    assert "x-os-version" not in captured["headers"]
    assert "selectcountry" not in captured["headers"]
    assert captured["headers"]["deviceid"] == "test-device-id"
    assert captured["body"]["type"] == "0"
    assert EMAIL not in captured["body"]["email"]


@pytest.mark.asyncio
async def test_login_with_email_code_returns_tokens():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "token": "test_token_123",
                    "refreshToken": "test_refresh_123",
                    "cacToken": "test_cac_123",
                    "userId": "test-user-1",
                },
            },
        )

    client = _client(handler)
    token = await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert captured["body"]["authCode"] == CODE
    assert captured["body"]["salesCountry"] == "GB"
    assert captured["body"]["pubKey"]
    assert captured["body"]["pubKey"].endswith("\n")
    assert EMAIL not in captured["body"]["email"]
    assert token.access_token == "test_token_123"
    assert token.refresh_token == "test_refresh_123"
    assert token.user_id == "test-user-1"
    assert client.access_token == "test_token_123"
    assert client.cac_token == "test_cac_123"
    assert client.private_key_pem
    assert client.public_key


@pytest.mark.asyncio
async def test_login_uses_provided_pub_key_and_sales_country():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"token": "test_token_123"}}
        )

    client = _client(handler)
    await client.login_with_email_code(EMAIL, CODE, sales_country="PT", pub_key="test_pub_key")
    await client.close()

    assert captured["body"]["pubKey"] == "test_pub_key"
    assert captured["body"]["salesCountry"] == "PT"
    assert client.private_key_pem is None


@pytest.mark.asyncio
async def test_invalid_code_raises_api_error_without_tokens():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_07_002", "msg": "invalid code"},
        )

    client = _client(handler)
    with pytest.raises(MazdaAPIError) as err:
        await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert err.value.code == "APP_1_1_07_002"
    assert client.access_token is None


@pytest.mark.asyncio
async def test_http_401_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"success": False, "code": "401"})

    client = _client(handler)
    with pytest.raises(MazdaAuthError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_transport_error_raises_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    with pytest.raises(MazdaConnectionError):
        await client.request_email_code(EMAIL)
    await client.close()


def test_public_key_body_from_private_matches_generate_login_keypair():
    private_pem, pub_body = MazdaClient.generate_login_keypair()

    derived = MazdaClient.public_key_body_from_private(private_pem)

    assert derived == pub_body


def test_set_login_keypair_derives_public_key_when_missing():
    private_pem, pub_body = MazdaClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))

    resolved = client.set_login_keypair(private_pem)

    assert resolved == pub_body
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_set_login_keypair_keeps_provided_public_key():
    private_pem, _ = MazdaClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))

    resolved = client.set_login_keypair(private_pem, public_key="test_pub_key")

    assert resolved == "test_pub_key"
    assert client.public_key == "test_pub_key"


@pytest.mark.asyncio
async def test_constructor_restores_keypair_and_device_id():
    private_pem, pub_body = MazdaClient.generate_login_keypair()
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        captured["deviceid"] = request.headers.get("deviceid")
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"token": "test_token_123"}}
        )

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="GB",
        device_id="test-device-id",
        private_key_pem=private_pem,
        public_key=pub_body,
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert captured["deviceid"] == "test-device-id"
    assert captured["body"]["pubKey"] == pub_body
    assert client.device_id == "test-device-id"
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_constructor_generates_device_id_only_when_absent():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    client = MazdaClient(
        country="GB", httpx_client=httpx.AsyncClient(transport=transport)
    )

    assert len(client.device_id) == 32
    assert client.device_id == client.device_id.lower()
    assert all(char in "0123456789abcdef" for char in client.device_id)
    assert client.private_key_pem is None
    assert client.public_key is None


def test_ensure_pub_key_reuses_stored_pair():
    private_pem, pub_body = MazdaClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem = private_pem
    client.public_key = pub_body

    assert client._ensure_pub_key() == pub_body
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_ensure_pub_key_derives_public_from_private_only():
    private_pem, pub_body = MazdaClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem = private_pem

    assert client._ensure_pub_key() == pub_body
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


def test_ensure_pub_key_generates_only_when_absent():
    client = _client(lambda request: httpx.Response(200, json={}))

    resolved = client._ensure_pub_key()

    assert client.public_key == resolved
    assert client.private_key_pem
    assert MazdaClient.public_key_body_from_private(
        client.private_key_pem
    ) == resolved


def test_ensure_pub_key_caller_key_does_not_replace_stored_material():
    private_pem, pub_body = MazdaClient.generate_login_keypair()
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem = private_pem
    client.public_key = pub_body

    assert client._ensure_pub_key("caller_key") == "caller_key"
    assert client.private_key_pem == private_pem
    assert client.public_key == pub_body


@pytest.mark.asyncio
async def test_login_with_email_password_uses_v2_body_and_stores_tokens():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_123", "refreshToken": "test_refresh_123"},
            },
        )

    client = _client(handler)
    token = await client.login_with_email_password(EMAIL, "secret-password")
    await client.close()

    assert captured["path"] == MAZDA_LOGIN_BY_EMAIL_PASSWORD_V2
    assert captured["body"]["loginTime"].isdigit()
    assert "salesCountry" not in captured["body"]
    assert captured["body"]["pubKey"]
    assert EMAIL not in captured["body"]["email"]
    assert "secret-password" not in captured["body"]["password"]
    assert token.access_token == "test_token_123"
    assert token.email_verify is False
    assert client.access_token == "test_token_123"


@pytest.mark.asyncio
async def test_login_with_email_password_v1_fallback_keeps_sales_country():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"token": "test_token_123"}}
        )

    client = _client(handler)
    await client.login_with_email_password(EMAIL, "secret-password", use_v2=False)
    await client.close()

    assert captured["path"] == MAZDA_LOGIN_BY_EMAIL_PASSWORD
    assert captured["body"]["salesCountry"] == "GB"
    assert "loginTime" not in captured["body"]


@pytest.mark.asyncio
async def test_login_reports_pending_device_verification():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "token": "test_token_123",
                    "refreshToken": "test_refresh_123",
                    "emailVerify": True,
                },
            },
        )

    client = _client(handler)
    token = await client.login_with_email_password(EMAIL, "secret-password")
    await client.close()

    assert token.email_verify is True
    assert client.email_verify is True
    assert client.access_token == "test_token_123"


@pytest.mark.asyncio
async def test_request_and_verify_device_code():
    captured: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"success": True, "code": "0", "data": True})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.email_verify = True
    await client.request_device_code(EMAIL)
    await client.verify_device_code(EMAIL, " 123456 ")
    await client.close()

    send_path, send_body = captured[0]
    assert send_path == MAZDA_SEND_DEVICE_CODE
    assert send_body["type"] == "1"
    assert send_body["deviceName"]
    assert send_body["loginTime"].isdigit()
    assert EMAIL not in send_body["email"]

    verify_path, verify_body = captured[1]
    assert verify_path == MAZDA_VERIFY_DEVICE_CODE
    assert verify_body["type"] == "3"
    assert verify_body["authCode"] == "123456"
    assert verify_body["deviceName"]
    assert verify_body["deviceModel"]
    assert verify_body["lastLoginTime"].isdigit()
    assert EMAIL not in verify_body["email"]
    assert client.email_verify is False


@pytest.mark.asyncio
async def test_verify_device_code_rejected_raises_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": False})

    client = _client(handler)
    with pytest.raises(MazdaAPIError):
        await client.verify_device_code(EMAIL, "000000")
    await client.close()


@pytest.mark.asyncio
async def test_login_with_email_password_rejection_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_02_003", "msg": "bad password"},
        )

    client = _client(handler)
    with pytest.raises(MazdaAuthError):
        await client.login_with_email_password(EMAIL, "wrong-password")
    await client.close()

    assert client.access_token is None


@pytest.mark.asyncio
async def test_logout_posts_with_session_and_clears_tokens():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["auth"] = request.headers.get("authorization")
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.refresh_token = "test_refresh_123"
    client.cac_token = "test_cac_123"
    client.rc_token = "test_rc_123"
    client.access_token_expires_at = 1700000000
    await client.logout()
    await client.close()

    assert captured["path"] == MAZDA_LOGOUT
    assert captured["auth"] == "test_token_123|test_cac_123"
    assert captured["tsp"] == "test_token_123"
    assert client.access_token is None
    assert client.refresh_token is None
    assert client.cac_token is None
    assert client.rc_token is None
    assert client.access_token_expires_at is None


@pytest.mark.asyncio
async def test_logout_without_session_makes_no_request():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    await client.logout()
    await client.close()

    assert calls == []
    assert client.access_token is None


@pytest.mark.asyncio
async def test_logout_clears_tokens_when_remote_fails():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    client.access_token = "test_token_123"
    client.refresh_token = "test_refresh_123"
    client.cac_token = "test_cac_123"
    client.rc_token = "test_rc_123"
    await client.logout()
    await client.close()

    assert client.access_token is None
    assert client.refresh_token is None
    assert client.cac_token is None
    assert client.rc_token is None


@pytest.mark.asyncio
async def test_logout_clears_tokens_when_gateway_rejects():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_02_007", "msg": "nope"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.refresh_token = "test_refresh_123"
    client.cac_token = "test_cac_123"
    client.rc_token = "test_rc_123"
    await client.logout()
    await client.close()

    assert client.access_token is None
    assert client.refresh_token is None
    assert client.cac_token is None
    assert client.rc_token is None


@pytest.mark.asyncio
async def test_authorization_includes_cac_token():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [{"carId": "test-car-1", "vin": "TESTVIN123"}],
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.cac_token = "test_cac_123"
    await client.get_vehicles()
    await client.close()

    assert captured["path"] == MAZDA_GET_MY_CARS
    assert captured["auth"] == "test_token_123|test_cac_123"
    assert captured["tsp"] == "test_token_123"
    assert captured["vcs"] == "test_token_123"


@pytest.mark.asyncio
async def test_tsp_headers_use_access_token_without_cac():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [{"carId": "test-car-1", "vin": "TESTVIN123"}],
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "test_token_123"
    assert captured["vcs"] == "test_token_123"
    assert captured["auth"] == "test_token_123"


@pytest.mark.asyncio
async def test_get_vehicles_maps_international_fields():
    payload = [
        {
            "carId": "test-car-1",
            "vin": "LS5AXXXXX123456",
            "seriesName": "Mazda S07",
            "seriesCode": "C673",
            "modelName": "S07 Max",
            "modelCode": "C673-G2",
            "nickName": "Mi coche",
            "licensePlate": "1234ABC",
            "imgUrl": "https://img.example/test.png",
            "protocolType": "MQTT",
        },
        {
            "carId": "test-car-2",
            "vin": "LS5AXXXXX654321",
            "seriesName": "Mazda S05",
            "vehicleImageUrl": "https://img.example/s05.png",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {}
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert len(vehicles) == 2
    vehicle = vehicles[0]
    assert vehicle.car_id == "test-car-1"
    assert vehicle.vin == "LS5AXXXXX123456"
    assert vehicle.series_name == "Mazda S07"
    assert vehicle.series_code == "C673"
    assert vehicle.model_name == "S07 Max"
    assert vehicle.model_code == "C673-G2"
    assert vehicle.car_name == "Mi coche"
    assert vehicle.license_plate == "1234ABC"
    assert vehicle.thumbnail_url == "https://img.example/test.png"
    assert vehicle.protocol_type == "MQTT"
    assert vehicles[1].thumbnail_url == "https://img.example/s05.png"


@pytest.mark.asyncio
async def test_get_vehicles_falls_back_to_the_vehicle_route():
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        if request.url.path == MAZDA_GET_MY_CARS:
            data = []
        else:
            data = [{"carId": "test-car-1", "vin": "TESTVIN123"}]
        return httpx.Response(200, json={"success": True, "code": "0", "data": data})

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert captured == [MAZDA_GET_MY_CARS, MAZDA_GET_MY_CARS_FALLBACK]
    assert len(vehicles) == 1
    assert vehicles[0].vin == "TESTVIN123"


@pytest.mark.asyncio
async def test_get_vehicles_falls_back_when_the_first_route_has_no_usable_vehicle():
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        if request.url.path == MAZDA_GET_MY_CARS:
            data = [{"seriesName": "incomplete row"}]
        else:
            data = [{"carId": "test-car-1", "vin": "TESTVIN123"}]
        return httpx.Response(200, json={"success": True, "code": "0", "data": data})

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert captured == [MAZDA_GET_MY_CARS, MAZDA_GET_MY_CARS_FALLBACK]
    assert vehicles[0].vin == "TESTVIN123"


@pytest.mark.asyncio
async def test_get_vehicles_keeps_a_car_id_only_row():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [{"vehicleId": "test-car-1", "seriesName": "Mazda 6e"}],
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert len(vehicles) == 1
    assert vehicles[0].car_id == "test-car-1"
    assert vehicles[0].vin == ""


@pytest.mark.asyncio
async def test_get_vehicles_returns_empty_when_both_routes_are_empty():
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert captured == [MAZDA_GET_MY_CARS, MAZDA_GET_MY_CARS_FALLBACK]
    assert vehicles == []


@pytest.mark.asyncio
async def test_get_vehicles_propagates_the_fallback_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_MY_CARS:
            return httpx.Response(
                200, json={"success": True, "code": "0", "data": []}
            )
        return httpx.Response(
            200,
            json={"success": False, "code": "HW_1_1_01_001", "msg": "Operation failed"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(MazdaAPIError) as err:
        await client.get_vehicles()
    await client.close()

    assert err.value.code == "HW_1_1_01_001"


@pytest.mark.asyncio
async def test_get_vehicles_falls_back_after_a_primary_business_error():
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        if request.url.path == MAZDA_GET_MY_CARS:
            return httpx.Response(
                200,
                json={"success": False, "code": "APP_1_1_01_001", "msg": "route unavailable"},
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [{"carId": "test-car-1", "vin": "TESTVIN123"}],
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    vehicles = await client.get_vehicles()
    await client.close()

    assert captured == [MAZDA_GET_MY_CARS, MAZDA_GET_MY_CARS_FALLBACK]
    assert vehicles[0].vin == "TESTVIN123"


@pytest.mark.asyncio
async def test_get_vehicles_does_not_fallback_on_rate_limit():
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "60"}, json={})

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(MazdaRateLimitError):
        await client.get_vehicles()
    await client.close()

    assert captured == [MAZDA_GET_MY_CARS]


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_international_payload():
    captured = {}
    payload = {
        "lastUpdatedAt": "2023-11-14T22:13:20Z",
        "vehicleStatus": {"soc": 82, "drvMileage": 410, "totalMileage": 12450},
        "door": {
            "doors": [1, 0, 0, 1],
            "trunk": 1,
            "driverLock": 0,
        },
        "hvac": {"acStatus": 1, "remoteTemp": 225},
        "charge": {"chargeStatus": 2, "chargeConStatus": 3},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition(
        "test-car-1", vin="LS5AXXXXX123456"
    )
    await client.close()

    assert captured["path"] == MAZDA_GET_VEHICLE_CONDITION
    assert captured["body"]["vehicleId"] == "test-car-1"
    assert captured["body"]["vechileCriteria"]["door"] == "1"
    assert captured["body"]["vechileCriteria"]["fuel"] == "1"
    assert condition.car_id == "test-car-1"
    assert condition.vin == "LS5AXXXXX123456"
    assert condition.total_odometer_km == 12450
    assert condition.battery.soc_percentage == 82
    assert condition.battery.remaining_range_km == 410
    assert condition.battery.charging_status == "2"
    assert condition.battery.charger_connected is True
    assert condition.doors.locked is True
    assert condition.doors.driver_door_open is True
    assert condition.doors.passenger_door_open is False
    assert condition.doors.rear_left_door_open is False
    assert condition.doors.rear_right_door_open is True
    assert condition.doors.trunk_open is True
    assert condition.climate.power_on is True
    assert condition.climate.target_temperature_c == 22.5
    assert condition.last_updated_timestamp == 1700000000
    assert condition.raw_data == payload


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_the_fuel_block():
    captured = {}
    payload = {
        "vehicleStatus": {"soc": 55},
        "fuel": {
            "leftPercent": 62,
            "leftVolume": 28,
            "tankVolume": 45,
            "temperature": 18.5,
            "fuelNedcRemainingMileage": 310,
            "fuelWltcRemainingMileage": 290,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert captured["body"]["vechileCriteria"]["fuel"] == "1"
    assert condition.fuel.level_percent == 62
    assert condition.fuel.volume_l == 28.0
    assert condition.fuel.tank_capacity_l == 45.0
    assert condition.fuel.remaining_range_km == 290
    assert condition.fuel.temperature_c == 18.5


@pytest.mark.asyncio
async def test_get_vehicle_condition_without_fuel_block_keeps_it_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"vehicleStatus": {}}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.fuel.level_percent is None
    assert condition.fuel.volume_l is None
    assert condition.fuel.tank_capacity_l is None
    assert condition.fuel.remaining_range_km is None
    assert condition.fuel.temperature_c is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_rest_charge_time_sentinel():
    payload = {"charge": {"remainChargeTime": 8191, "chargeStatus": 0}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.remaining_charge_time_min is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_keeps_normal_charge_time():
    payload = {"charge": {"remainChargeTime": 95}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.remaining_charge_time_min == 95


@pytest.mark.asyncio
async def test_get_vehicle_condition_uses_vehicle_status_timestamp_fallback():
    payload = {"vehicleStatus": {"lastUpdatedAt": 1700000000000}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.last_updated_timestamp == 1700000000


@pytest.mark.asyncio
async def test_get_vehicle_condition_accepts_epoch_seconds_timestamp():
    payload = {"lastUpdatedAt": 1700000000}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.last_updated_timestamp == 1700000000


@pytest.mark.asyncio
async def test_get_vehicle_condition_without_raw_vin_uses_parameter():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition(
        "test-car-1", vin="LS5AXXXXX123456"
    )
    await client.close()

    assert condition.vin == "LS5AXXXXX123456"


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_mqtt_mileage_fields():
    payload = {
        "vehicleStatus": {
            "totalMeterYesterday": 42.5,
            "igniteCumulativeMileage": 12.25,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.mileage_yesterday_km == 42.5
    assert condition.trip_mileage_km == 12.25


@pytest.mark.asyncio
async def test_get_vehicle_condition_defaults_for_missing_groups():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.soc_percentage is None
    assert condition.doors.locked is None
    assert condition.doors.driver_door_open is None
    assert condition.climate.power_on is None
    assert condition.climate.steering_wheel_heater_on is None
    assert condition.climate.steering_wheel_heater_level is None
    assert condition.windows.front_left_open is None
    assert condition.windows.rear_right_open is None
    assert condition.seats.front_left.heating_level is None
    assert condition.seats.front_right.ventilation_level is None
    assert condition.tires.front_left.pressure_bar is None
    assert condition.tires.rear_right.alarm is None
    assert condition.mileage_yesterday_km is None
    assert condition.trip_mileage_km is None


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_extended_telemetry():
    payload = {
        "tire": {
            "leftFront": {"pressure": 240, "temperature": 21},
            "rightFront": {"pressure": 239},
            "leftBack": {"pressure": 245},
            "rightBack": {"pressure": 180, "alarm": 1},
        },
        "window": {"windows": [0, 0, 1, 0]},
        "seat": {
            "leftFront": {"heatStatus": 2, "ventStatus": 1},
            "rightFront": {"heatStatus": 0, "ventStatus": 0},
            "leftBack": {"level": 1},
            "rightBack": {"level": 0},
        },
        "vehicleStatus": {"steeringWheelHeater": 1, "steeringWheelHeaterLevel": 3},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.tires.front_left.pressure_bar == 2.4
    assert condition.tires.front_left.temperature_c == 21
    assert condition.tires.front_right.pressure_bar == 2.39
    assert condition.tires.rear_right.pressure_bar == 1.8
    assert condition.tires.rear_right.alarm is True
    assert condition.tires.rear_left.alarm is None
    assert condition.windows.front_left_open is True
    assert condition.windows.front_right_open is False
    assert condition.seats.front_left.heating_level == 2
    assert condition.seats.front_left.ventilation_level == 1
    assert condition.seats.front_right.heating_level == 0
    assert condition.seats.rear_left.heating_level == 1
    assert condition.seats.rear_right.heating_level == 0
    assert condition.climate.steering_wheel_heater_on is True
    assert condition.climate.steering_wheel_heater_level == 3


@pytest.mark.asyncio
async def test_window_array_maps_rear_windows_first():
    payload = {"window": {"windows": [1, 0, 0, 0]}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.windows.rear_left_open is True
    assert condition.windows.rear_right_open is False
    assert condition.windows.front_left_open is False
    assert condition.windows.front_right_open is False


@pytest.mark.asyncio
async def test_refresh_tokens_updates_session():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "token": "test_token_new",
                    "refreshToken": "test_refresh_new",
                    "cacToken": "test_cac_new",
                },
            },
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    token = await client.refresh_tokens()
    await client.close()

    assert captured["path"] == MAZDA_REFRESH_TOKEN
    assert captured["body"]["refreshToken"] == "test_refresh_old"
    assert token.access_token == "test_token_new"
    assert token.refresh_token == "test_refresh_new"
    assert token.cac_token == "test_cac_new"
    assert client.cac_token == "test_cac_new"


@pytest.mark.asyncio
async def test_refresh_tokens_without_refresh_token_raises():
    client = _client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(MazdaAuthError):
        await client.refresh_tokens()
    await client.close()


def test_refresh_throttle_constants_match_app():
    assert MAZDA_REFRESH_THROTTLE_SECONDS == 1800.0
    assert CAR_CONTROL_REFRESH_THROTTLE_SECONDS == 3300.0


def _refresh_request_counter(counter: dict, token: str = "test_token_new"):
    def handler(request: httpx.Request) -> httpx.Response:
        counter["requests"] = counter.get("requests", 0) + 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": token, "refreshToken": "test_refresh_new"},
            },
        )

    return handler


@pytest.mark.asyncio
async def test_refresh_reactive_attempts_are_throttled_inside_window():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    first = await client.refresh_tokens()
    second = await client.refresh_tokens()
    await client.close()

    assert counter["requests"] == 1
    assert first.access_token == "test_token_new"
    assert second.access_token == "test_token_new"
    assert second.refresh_token == "test_refresh_new"


@pytest.mark.asyncio
async def test_refresh_throttle_window_elapsing_allows_next_attempt():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    await client.refresh_tokens()
    assert counter["requests"] == 1

    client._last_refresh_attempt_at -= MAZDA_REFRESH_THROTTLE_SECONDS + 1
    await client.refresh_tokens()
    await client.close()

    assert counter["requests"] == 2


@pytest.mark.asyncio
async def test_refresh_throttle_is_per_client():
    counter_a: dict = {}
    counter_b: dict = {}
    client_a = _client(_refresh_request_counter(counter_a))
    client_b = _client(_refresh_request_counter(counter_b))
    for client in (client_a, client_b):
        client.access_token = "test_token_old"
        client.refresh_token = "test_refresh_old"

    await client_a.refresh_tokens()
    await client_a.refresh_tokens()
    await client_b.refresh_tokens()
    await client_a.close()
    await client_b.close()

    assert counter_a["requests"] == 1
    assert counter_b["requests"] == 1


@pytest.mark.asyncio
async def test_refresh_proactive_bypasses_throttle_near_expiry():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.refresh_token = "test_refresh_old"
    expires = int(time.time()) + 60
    client.access_token = _jwt_with_exp(expires)
    client.access_token_expires_at = expires
    client._last_refresh_attempt_at = time.monotonic()

    token = await client.refresh_tokens()
    await client.close()

    assert counter["requests"] == 1
    assert token.access_token == "test_token_new"


@pytest.mark.asyncio
async def test_refresh_opaque_token_stays_throttled():
    counter: dict = {}
    client = _client(_refresh_request_counter(counter))
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    client._last_refresh_attempt_at = time.monotonic()

    token = await client.refresh_tokens()
    await client.close()

    assert counter.get("requests", 0) == 0
    assert token.access_token == "test_token_old"


@pytest.mark.asyncio
async def test_refresh_single_flight_shares_result():
    counter: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        counter["requests"] = counter.get("requests", 0) + 1
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_new", "refreshToken": "test_refresh_new"},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    first, second = await asyncio.gather(
        client.refresh_tokens(), client.refresh_tokens()
    )
    await client.close()

    assert counter["requests"] == 1
    assert first.access_token == "test_token_new"
    assert second.access_token == "test_token_new"


@pytest.mark.asyncio
async def test_refresh_single_flight_shares_failure():
    counter: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        counter["requests"] = counter.get("requests", 0) + 1
        await asyncio.sleep(0)
        raise httpx.ConnectError("boom", request=request)

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"

    results = await asyncio.gather(
        client.refresh_tokens(), client.refresh_tokens(), return_exceptions=True
    )
    await client.close()

    assert counter["requests"] == 1
    assert len(results) == 2
    assert all(isinstance(result, MazdaConnectionError) for result in results)


@pytest.mark.asyncio
async def test_refresh_keeps_previous_user_id_when_response_omits_it():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"token": "test_token_new"}},
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    client.user_id = "test-user-1"

    token = await client.refresh_tokens()
    await client.close()

    assert client.user_id == "test-user-1"
    assert token.user_id == "test-user-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    ["APP_1_1_02_003", "APP_1_1_02_006", "CAC_1_1_01_045", "46000", 46000],
)
async def test_kick_out_codes_raise_auth_error(code):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": code, "msg": "session kicked out"},
        )

    client = _client(handler)
    with pytest.raises(MazdaAuthError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_unrelated_gateway_code_stays_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "APP_1_1_02_007", "msg": "other failure"},
        )

    client = _client(handler)
    with pytest.raises(MazdaAPIError) as err:
        await client.request_email_code(EMAIL)
    await client.close()

    assert not isinstance(err.value, MazdaAuthError)
    assert err.value.code == "APP_1_1_02_007"


def _login_keypair(key_size: int = 1024) -> tuple[str, object]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return private_pem, key.public_key()


def _encrypted_serial(public_key, serial: str) -> str:
    return base64.b64encode(public_key.encrypt(serial.encode(), padding.PKCS1v15())).decode()


def test_sign_payload_sorts_keys_and_omits_requested_ones():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, public_key = _login_keypair()

    signature = client.sign_payload(
        {"b": 1, "a": True, "sign": "old", "command": "air"},
        omit_keys={"command"},
    )

    public_key.verify(
        base64.b64decode(signature),
        b"a=true&b=1",
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_sign_payload_without_private_key_raises():
    client = _client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(MazdaAuthError):
        client.sign_payload({"a": 1})


@pytest.mark.asyncio
async def test_control_air_conditioner_signs_and_returns_command_id():
    captured = {}
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    command_id = await client.control_air_conditioner("car-1", True, 22.0)
    await client.close()

    assert command_id == "cmd-1"
    assert captured["path"] == MAZDA_CONTROL_AIR_CONDITIONER
    body = captured["body"]
    assert body["command"] == "air"
    assert body["enabled"] is True
    assert body["targetTemp"] == 220
    assert body["runTime"] == 15
    assert "windMode" not in body
    assert body["seriralNo"] == "SN123"
    assert body["vehicleId"] == "car-1"
    assert "rcToken" not in body

    public_key.verify(
        base64.b64decode(body["sign"]),
        (
            "enabled=true&runTime=15&seriralNo=SN123&targetTemp=220"
            "&vehicleId=car-1"
        ).encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


@pytest.mark.asyncio
async def test_control_air_conditioner_can_send_the_apk_shape():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_air_conditioner(
        "car-1", True, 22.0, run_time=30, wind_mode=1
    )
    await client.close()

    body = captured["body"]
    assert body["runTime"] == 30
    assert body["windMode"] == 1
    _verify_signature(
        body,
        "enabled=true&runTime=30&seriralNo=SN123&targetTemp=220"
        "&vehicleId=car-1&windMode=1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_air_conditioner_without_private_key_raises():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(MazdaAuthError):
        await client.control_air_conditioner("car-1", True, 21.0)
    await client.close()

    assert calls == []


@pytest.mark.asyncio
async def test_control_air_conditioner_without_command_id_raises():
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    with pytest.raises(MazdaAPIError):
        await client.control_air_conditioner("car-1", True, 21.0)
    await client.close()


@pytest.mark.asyncio
async def test_check_control_code_returns_and_caches_rc_token():
    captured = {"paths": []}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["paths"].append(request.url.path)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"rcToken": "test_rc_123"}},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    token = await client.check_control_code("1234")
    await client.close()

    assert captured["paths"] == [MAZDA_GET_SECURITY_CODE_STATUS, MAZDA_CHECK_CONTROL_CODE]
    assert "1234" not in captured["body"]["safeCode"]
    assert token == "test_rc_123"
    assert client.rc_token == "test_rc_123"


@pytest.mark.asyncio
async def test_signed_command_requires_control_pin_for_token():
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        raise AssertionError("command must not be sent without a control PIN")

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    with pytest.raises(MazdaAuthError):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock"},
            require_rc_token=True,
        )
    await client.close()


@pytest.mark.asyncio
async def test_control_condition_inquiry_sends_signed_command():
    captured = {}
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-inq"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    command_id = await client.control_condition_inquiry("car-1")
    await client.close()

    assert command_id == "cmd-inq"
    assert captured["path"] == MAZDA_CONDITION_INQUIRY
    assert captured["body"]["command"] == "COMMAND_GET_NEW_CONDITION"
    assert captured["body"]["vehicleId"] == "car-1"
    assert captured["body"]["sign"]


@pytest.mark.asyncio
async def test_control_result_returns_payload():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"resultCode": 0, "errorMsg": ""},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    result = await client.control_result("car-1", "cmd-1")
    await client.close()

    assert captured["path"] == MAZDA_CONTROL_RESULT
    assert captured["body"] == {"vehicleId": "car-1", "commandId": "cmd-1"}
    assert result["resultCode"] == 0


@pytest.mark.asyncio
async def test_control_result_without_data_returns_empty_dict():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0"})

    client = _client(handler)
    client.access_token = "test_token_123"
    result = await client.control_result("car-1", "cmd-1")
    await client.close()

    assert result == {}


@pytest.mark.asyncio
async def test_get_mqtt_config_and_token_use_ca_gateway():
    captured = {"urls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["urls"].append(str(request.url))
        if request.url.path.endswith("/device/getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"mqttConnectionInfos": []},
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"authToken": "tsp-token"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    config = await client.get_mqtt_config("car-1")
    token = await client.get_mqtt_token()
    await client.close()

    assert config == {"mqttConnectionInfos": []}
    assert token == "tsp-token"
    assert all("ca-m.iov.changanauto.com.de" in url for url in captured["urls"])


@pytest.mark.asyncio
async def test_get_mqtt_token_without_user_id_raises():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    with pytest.raises(MazdaAPIError):
        await client.get_mqtt_token()
    await client.close()


@pytest.mark.asyncio
async def test_get_mqtt_token_is_reused_inside_the_ttl():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"authToken": "tok-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    first = await client.get_mqtt_token()
    second = await client.get_mqtt_token()
    forced = await client.get_mqtt_token(force=True)
    await client.close()

    assert first == second == forced == "tok-1"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_get_mqtt_token_refetches_when_the_window_closed():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"authToken": "tok-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    client.mqtt_token_ttl = 0.0
    await client.get_mqtt_token()
    await client.get_mqtt_token()
    await client.close()

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_get_mqtt_token_failure_is_not_cached():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json={"success": False, "code": "HW_1_1_01_001", "msg": "nope"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    with pytest.raises(MazdaAPIError):
        await client.get_mqtt_token()
    with pytest.raises(MazdaAPIError):
        await client.get_mqtt_token()
    await client.close()

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_logout_invalidates_the_cached_mqtt_token():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_LOGOUT:
            return httpx.Response(
                200, json={"success": True, "code": "0", "data": None}
            )
        calls.append(request.url.path)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"authToken": "tok-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    await client.get_mqtt_token()
    await client.logout()
    assert client.user_id is None
    client.access_token = "test_token_123"
    client.user_id = "user-1"
    await client.get_mqtt_token()
    await client.close()

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_ca_gateway_error_exposes_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "APIGW_1_7_02_001",
                "msg": "X-Tsp-User-Token is empty",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(MazdaAPIError) as err:
        await client.get_mqtt_config("car-1")
    await client.close()

    assert err.value.code == "APIGW_1_7_02_001"


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_maps_max_codes():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "confList": [
                        "#driverSeatHeat",
                        "#passengerSeatHeat",
                        "#driverSeatVent",
                        "#passengerSeatVent",
                        "#ota",
                    ]
                },
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert captured == [{"carId": "car-1"}]
    assert capabilities is not None
    assert capabilities.trim_hint == "max"
    assert capabilities.seats["front_left"].ventilation is True
    assert capabilities.seats["front_right"].ventilation is True
    assert capabilities.seats["rear_left"].ventilation is False
    assert capabilities.seats["front_left"].heating is True
    assert capabilities.raw_codes[-1] == "#ota"
    assert capabilities.has_fuel is False


def test_vehicle_capabilities_type_the_extended_function_codes():
    capabilities = VehicleCapabilities.from_codes(
        [
            "ElectricTailWingSW",
            "#airPurification",
            "ACAirCirculatorSW",
            "#windshieldWiperHeat",
            "#windowVentilationBT",
            "TrunkAutoSW",
            "#ota",
        ]
    )

    assert capabilities.has_spoiler is True
    assert capabilities.has_air_purifier is True
    assert capabilities.has_air_recirculation is True
    assert capabilities.has_wiper_heating is True
    assert capabilities.has_window_ventilation is True
    assert capabilities.has_power_tailgate is True
    assert capabilities.raw_codes[0] == "ElectricTailWingSW"


def test_vehicle_capabilities_ignore_unknown_function_codes():
    capabilities = VehicleCapabilities.from_codes(["#ota", "ACAirPurifierSWextra"])

    assert capabilities.has_spoiler is False
    assert capabilities.has_air_purifier is False
    assert capabilities.has_air_recirculation is False
    assert capabilities.has_wiper_heating is False
    assert capabilities.has_window_ventilation is False
    assert capabilities.has_power_tailgate is False
    assert capabilities.raw_codes[-1] == "ACAirPurifierSWextra"


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_maps_the_extended_codes():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "confList": [
                        "ElectricTailWingSW",
                        "#airPurification",
                        "#windshieldWiperHeat",
                        "#windowVentilationBT",
                        "TrunkAutoSW",
                    ]
                },
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert capabilities is not None
    assert capabilities.has_spoiler is True
    assert capabilities.has_air_purifier is True
    assert capabilities.has_wiper_heating is True
    assert capabilities.has_window_ventilation is True
    assert capabilities.has_power_tailgate is True
    assert capabilities.has_air_recirculation is False


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_detects_the_fuel_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"confList": ["#oilMileage", "#Mileage", "#evMileage"]},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert capabilities is not None
    assert capabilities.has_fuel is True
    assert capabilities.raw_codes == ["#oilMileage", "#Mileage", "#evMileage"]


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_tries_next_body_candidate():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if "carId" in body:
            return httpx.Response(
                200,
                json={"success": False, "code": "SYS_1_1_01_002", "msg": "bad carId"},
            )
        return httpx.Response(
            200, json={"success": True, "data": {"confList": ["#ota"]}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert captured == [{"carId": "car-1"}, {"vehicleId": "car-1"}]
    assert capabilities is not None
    assert capabilities.trim_hint == "pro"


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_auth_error_returns_none():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200, json={"success": False, "code": "APP_1_1_02_004", "msg": "no auth"}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    capabilities = await client.get_vehicle_capabilities("car-1")
    await client.close()

    assert capabilities is None
    assert calls == 1


@pytest.mark.asyncio
async def test_get_vehicle_capabilities_without_conf_list_returns_none():
    client = _client(
        lambda request: httpx.Response(200, json={"success": True, "data": {}})
    )
    client.access_token = "test_token_123"
    assert await client.get_vehicle_capabilities("car-1") is None
    await client.close()


def test_vehicle_capabilities_from_codes_keeps_unknown_codes():
    capabilities = VehicleCapabilities.from_codes(["#weirdCode", "#driverSeatVent"])

    assert capabilities.raw_codes == ["#weirdCode", "#driverSeatVent"]
    assert capabilities.trim_hint == "max"
    assert capabilities.seats["rear_left"] == SeatCapabilities()


def test_vehicle_capabilities_without_front_ventilation_hints_pro():
    capabilities = VehicleCapabilities.from_codes(["#ota", "#driverSeatHeat"])

    assert capabilities.trim_hint == "pro"
    assert capabilities.seats["front_left"].heating is True
    assert capabilities.seats["front_left"].ventilation is False


@pytest.mark.asyncio
async def test_mqtt_condition_uses_normalized_params():
    raw_params = {
        "soc": 71,
        "remainedPowerMile": 320,
        "totalOdometer": 12000,
        "driverDoor": 0,
        "passengerDoor": 0,
        "leftRearDoor": 0,
        "rightRearDoor": 0,
        "trunk": 0,
        "driverDoorLock": 0,
        "passengerDoorLock": 0,
        "diverWindow": 0,
        "passengerWindow": 0,
        "leftRearWindow": 0,
        "rightRearWindow": 0,
        "lfTyrePressure": 240,
        "rfTyrePressure": 241,
        "lrTyrePressure": 242,
        "rrTyrePressure": 243,
        "chargeCoverStatus": 3,
    }

    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str) -> dict:
        return dict(raw_params)

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_mqtt_params = fake_params
    condition = await client.mqtt_condition("car-1")
    await client.close()

    assert condition.car_id == "car-1"
    assert condition.battery.soc_percentage == 71
    assert condition.battery.remaining_range_km == 320
    assert condition.total_odometer_km == 12000
    assert condition.doors.locked is True
    assert condition.tires.front_left.pressure_bar == 2.4
    assert condition.mqtt_raw_data == raw_params


@pytest.mark.asyncio
async def test_mqtt_condition_normalizes_connection_eof():
    async def fake_config(vehicle_id: str) -> dict:
        return {}

    async def fake_token() -> str:
        return "tsp-token"

    async def fake_params(config: dict, token: str) -> dict:
        raise asyncio.IncompleteReadError(b"", 1)

    client = _client(lambda request: httpx.Response(200, json={}))
    client.access_token = "test_token_123"
    client.user_id = "test-user-1"
    client.get_mqtt_config = fake_config
    client.get_mqtt_token = fake_token
    client._read_mqtt_params = fake_params

    with pytest.raises(MazdaAPIError) as err:
        await client.mqtt_condition("car-1")
    await client.close()

    assert "MQTT telemetry failed" in str(err.value)


@pytest.mark.asyncio
async def test_read_mqtt_params_logs_unmapped_parameters(monkeypatch, caplog):
    params = {**MQTT_BROKER_PARAMS, "chargeCoverStatus": 3, "keyLowPower": 0}
    broker = _FakeMqttBroker(params)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with caplog.at_level(logging.DEBUG, logger="mazda_sdk"):
        result = await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result["soc"] == 71
    assert "MQTT unmapped parameters" in caplog.text
    assert "chargeCoverStatus" in caplog.text
    assert "keyLowPower" in caplog.text
    assert '"soc"' not in caplog.text


@pytest.mark.asyncio
async def test_read_mqtt_params_accepts_an_injected_connection_factory():
    params = dict(MQTT_BROKER_PARAMS)
    broker = _FakeMqttBroker(params)
    captured: dict[str, Any] = {}

    async def factory(host, port, *, ssl=None, server_hostname=None):
        captured["host"] = host
        captured["port"] = port
        captured["ssl"] = ssl
        return broker.reader, broker

    client = MazdaClient(
        device_id="test-device-id",
        mqtt_connection_factory=factory,
    )
    client.user_id = "test-user-1"

    result = await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result["soc"] == 71
    assert captured["host"] == "broker.example"
    assert captured["port"] == 8883
    assert captured["ssl"] is not None


@pytest.mark.asyncio
async def test_read_mqtt_params_skips_discovery_log_when_debug_disabled(
    monkeypatch, caplog
):
    params = {**MQTT_BROKER_PARAMS, "chargeCoverStatus": 3}
    broker = _FakeMqttBroker(params)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with caplog.at_level(logging.WARNING, logger="mazda_sdk"):
        result = await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert result["soc"] == 71
    assert "chargeCoverStatus" not in caplog.text


def test_mqtt_payload_logs_unknown_service_code(caplog):
    req_id = "req-1"
    encrypted = aes_cbc_encrypt(
        [{"service_code": "Unknown_Service", "params": {"foo": 1}}],
        "secret-key-12345",
        req_id,
    )

    with caplog.at_level(logging.DEBUG, logger="mazda_sdk"):
        params = MazdaClient._mqtt_params_from_payload(
            {"r": req_id, "rs": encrypted}, "secret-key-12345"
        )

    assert params == {}
    assert "Unknown_Service" in caplog.text
    assert "foo" in caplog.text


def test_mqtt_constructor_defaults_and_overrides():
    client = _client(lambda request: httpx.Response(200, json={}))
    assert client.mqtt_client_id is None
    assert client.mqtt_username is None
    assert client.mqtt_keepalive == 60
    assert client.mqtt_clean_start is True
    assert client.mqtt_tls_insecure is False

    overridden = MazdaClient(
        country="GB",
        language="en_GB",
        device_id="test-device-id",
        mqtt_client_id="client-1",
        mqtt_username="user-1",
        mqtt_keepalive=30,
        mqtt_clean_start=False,
        mqtt_tls_insecure=True,
    )
    assert overridden.mqtt_client_id == "client-1"
    assert overridden.mqtt_username == "user-1"
    assert overridden.mqtt_keepalive == 30
    assert overridden.mqtt_clean_start is False
    assert overridden.mqtt_tls_insecure is True


@pytest.mark.asyncio
async def test_read_mqtt_params_runs_mqtt5_exchange(monkeypatch):
    broker = _FakeMqttBroker(MQTT_BROKER_PARAMS)
    captured = _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    params = await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert params["soc"] == 71
    assert captured["host"] == "broker.example"
    assert captured["port"] == 8883
    assert captured["server_hostname"] == "broker.example"
    assert captured["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert captured["ssl"].check_hostname is True

    assert broker.connect_packet is not None
    assert broker.connect_packet[8] == 5
    assert b"login-did" in broker.connect_packet

    assert broker.subscribe_packet is not None
    assert b"$vdp/login-did/server/loginout" in broker.subscribe_packet
    assert b"$vdp/device-did/properties/get/res" in broker.subscribe_packet
    assert b"client/action" not in broker.subscribe_packet

    assert broker.login_topic == "$vdp/login-did/client/loginout"
    assert broker.login_payload is not None
    assert "a" not in broker.login_payload and "pl" not in broker.login_payload
    assert broker.login_payload["b"] == {
        "vin": "VIN-PLACEHOLDER-1",
        "uid": "test-user-1",
        "cid": "car-1",
        "ruid": "login-did",
    }

    assert broker.condition_topic == "$vdp/device-did/properties/get/req"
    assert broker.condition_payload is not None
    assert "a" not in broker.condition_payload
    assert "pl" not in broker.condition_payload
    assert broker.condition_payload["b"] == {
        "vin": "VIN-PLACEHOLDER-1",
        "uid": "test-user-1",
        "cid": "car-1",
        "ruid": "login-did",
    }

    assert broker.writes[-1] == b"\xe0\x02\x00\x00"
    assert broker.writes_before_close == len(broker.writes)
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_read_mqtt_params_rejects_connack_reason_code(monkeypatch):
    broker = _FakeMqttBroker(MQTT_BROKER_PARAMS, connack_reason_code=0x86)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    with pytest.raises(MazdaAPIError) as err:
        await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert "134" in str(err.value)
    assert "bad user name or password" in str(err.value)
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_read_mqtt_params_sends_pingreq_when_keepalive_elapses(monkeypatch):
    broker = _FakeMqttBroker(MQTT_BROKER_PARAMS, reply_condition_after_pings=2)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_keepalive = 0.01

    params = await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert params["soc"] == 71
    assert broker.pings >= 2
    assert broker.writes[-1] == b"\xe0\x02\x00\x00"
    assert broker.writes_before_close == len(broker.writes)
    assert broker.close_count == 1


@pytest.mark.asyncio
async def test_read_mqtt_params_resolves_template_topics(monkeypatch):
    config = {
        "mqttConnectionInfos": [
            {
                "clusterInfos": [{"brokerUrl": "ssl://broker.example:8883"}],
                "clientId": "did-9",
                "topicInfos": [
                    {
                        "msgType": "properties",
                        "subTopics": ["$vdp/did-9/properties/get/res"],
                    }
                ],
            }
        ]
    }
    broker = _FakeMqttBroker(MQTT_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    params = await client._read_mqtt_params(config, "test-mqtt-token")
    await client.close()

    assert params["soc"] == 71
    assert broker.login_topic == "$vdp/did-9/client/loginout"
    assert broker.condition_topic == "$vdp/did-9/properties/get/req"
    assert broker.subscribe_packet is not None
    assert b"$vdp/did-9/server/loginout" in broker.subscribe_packet
    assert b"$vdp/did-9/did-9/server/event" in broker.subscribe_packet


@pytest.mark.asyncio
async def test_read_mqtt_params_uses_configured_identity(monkeypatch):
    broker = _FakeMqttBroker(MQTT_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_client_id = "client-1"
    client.mqtt_username = "user-1"

    await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert broker.connect_packet is not None
    assert b"\x00\x08client-1" in broker.connect_packet
    assert b"\x00\x06user-1" in broker.connect_packet


@pytest.mark.asyncio
async def test_read_mqtt_params_prefers_config_identity(monkeypatch):
    broker = _FakeMqttBroker(MQTT_BROKER_PARAMS)
    _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"

    await client._read_mqtt_params(
        _mqtt_config(clientId="config-client", userName="config-user"),
        "test-mqtt-token",
    )
    await client.close()

    assert broker.connect_packet is not None
    assert b"config-client" in broker.connect_packet
    assert b"config-user" in broker.connect_packet


@pytest.mark.asyncio
async def test_read_mqtt_params_insecure_tls_override(monkeypatch, caplog):
    broker = _FakeMqttBroker(MQTT_BROKER_PARAMS)
    captured = _install_fake_broker(monkeypatch, broker)
    client = _client(lambda request: httpx.Response(200, json={}))
    client.user_id = "test-user-1"
    client.mqtt_tls_insecure = True

    with caplog.at_level(logging.WARNING, logger="mazda_sdk"):
        params = await client._read_mqtt_params(_mqtt_config(), "test-mqtt-token")
    await client.close()

    assert params["soc"] == 71
    assert captured["ssl"].verify_mode == ssl.CERT_NONE
    assert captured["ssl"].check_hostname is False
    assert "mqtt_tls_insecure" in caplog.text


def test_sign_payload_uses_mime_base64():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, public_key = _login_keypair()

    signature = client.sign_payload({"a": 1})

    assert "\n" in signature
    public_key.verify(
        base64.b64decode(signature),
        b"a=1",
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


@pytest.mark.asyncio
async def test_serial_no_signing_rejected_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "COMMON_1_1_01_001",
                "msg": "sign verify failed",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem, _ = _login_keypair()
    with pytest.raises(MazdaAuthError):
        await client.get_serial_data()
    await client.close()


def _stale_rc_token_handler(counts: dict):
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        if path == MAZDA_GET_SECURITY_CODE_STATUS:
            counts["status"] = counts.get("status", 0) + 1
            return httpx.Response(200, json={"success": True, "code": "0", "data": {}})
        if path == MAZDA_CHECK_CONTROL_CODE:
            counts["check"] = counts.get("check", 0) + 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"rcToken": "fresh-token"},
                },
            )
        counts["command"] = counts.get("command", 0) + 1
        if counts["command"] == 1:
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "code": "COMMON_1_1_04_001",
                    "msg": "rcToken expired",
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    return private_pem, handler


@pytest.mark.asyncio
async def test_stale_rc_token_is_re_exchanged_and_retried():
    counts: dict = {}
    private_pem, handler = _stale_rc_token_handler(counts)
    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "stale-token"
    client.control_pin = "1234"

    command_id = await client._signed_command(
        "/intl-app-gw/intl-app-car-control/api/control/doors",
        "car-1",
        {"command": "lock", "open": True},
        require_rc_token=True,
        sign_omit_keys={"command", "rcToken"},
    )
    await client.close()

    assert command_id == "cmd-1"
    assert counts["command"] == 2
    assert counts["check"] == 1
    assert counts["status"] == 1
    assert client.rc_token == "fresh-token"


@pytest.mark.asyncio
async def test_stale_rc_token_without_pin_propagates():
    counts: dict = {}
    private_pem, handler = _stale_rc_token_handler(counts)
    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "stale-token"

    with pytest.raises(MazdaAPIError):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock", "open": True},
            require_rc_token=True,
            sign_omit_keys={"command", "rcToken"},
        )
    await client.close()

    assert counts["command"] == 1
    assert "check" not in counts


@pytest.mark.asyncio
async def test_rate_limit_error_mapped():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "code": "CAC_1_1_01_033", "msg": "too many requests"},
        )

    client = _client(handler)
    with pytest.raises(MazdaRateLimitError):
        await client.request_email_code(EMAIL)
    await client.close()


@pytest.mark.asyncio
async def test_serial_decrypt_mismatch_raises_command_auth_error():
    client = _client(lambda request: httpx.Response(200, json={}))
    _, other_public_key = _login_keypair(key_size=2048)
    client.private_key_pem, _ = _login_keypair()
    serial = _encrypted_serial(other_public_key, "SN123")

    with pytest.raises(MazdaCommandAuthError):
        client.decrypt_serial_no(serial)
    await client.close()


@pytest.mark.asyncio
async def test_command_prerequisites_raise_command_not_ready():
    client = _client(lambda request: httpx.Response(200, json={}))

    with pytest.raises(MazdaCommandNotReady):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock"},
        )

    client.private_key_pem, _ = _login_keypair()
    with pytest.raises(MazdaCommandNotReady):
        await client._signed_command(
            "/intl-app-gw/intl-app-car-control/api/control/doors",
            "car-1",
            {"command": "lock"},
            require_rc_token=True,
        )
    await client.close()


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_extended_status_groups():
    payload = {
        "vehicleStatus": {
            "soc": 70,
            "drvMileage": 300,
            "totalMileage": 1000,
            "speed": 42.5,
            "gearSignal": "D",
            "epbSts": 0,
            "powerStatus": 2,
            "status": 1,
            "engineSts": 1,
            "connectStatus": 1,
        },
        "hvac": {
            "insideTemp": 215,
            "outsideTemp": 180,
            "insideHumidity": 445,
            "insidePm25": 12,
            "insideAirQualityLevel": 3,
            "defrostStatus": 1,
        },
        "charge": {
            "dcChargeGunConnectStatus": 0,
            "acChargeCurrent": 16.2,
            "dcChargeCurrent": 0,
            "chargeCurrent": 16.2,
            "remainChargeTime": 95,
            "maxSocPercent": 80,
            "chargePlanList": [
                {"startSwitch": 1, "endSwitch": 1, "startTime": "2300", "endTime": "0700"}
            ],
        },
        "door": {
            "doors": [0, 0, 0, 0],
            "trunk": 0,
            "driverLock": 0,
            "passengerLock": 1,
        },
        "lamp": {
            "highBeam": 1,
            "lowBeam": 0,
            "positionLamp": 1,
            "leftTurn": 0,
            "rightTurn": 1,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.speed_kmh == 42.5
    assert condition.gear == "D"
    assert condition.epb_status == 0
    assert condition.power_status == 2
    assert condition.vehicle_status == 1
    assert condition.engine_on is True
    assert condition.connected is True
    assert condition.climate.inside_temperature_c == 21.5
    assert condition.climate.outside_temperature_c == 18.0
    assert condition.climate.humidity == 44.5
    assert condition.climate.inside_pm25 == 12
    assert condition.climate.air_quality_level == 3
    assert condition.climate.defrost_on is True
    assert condition.climate.fan_level is None
    assert condition.doors.hood_open is None
    assert condition.battery.dc_gun_connected is False
    assert condition.battery.ac_charge_current_a == 16.2
    assert condition.battery.charge_current_a == 16.2
    assert condition.battery.remaining_charge_time_min == 95
    assert condition.battery.charge_limit_percent == 80
    assert condition.battery.charge_schedule_enabled is True
    assert condition.battery.charge_schedule_start == "2300"
    assert condition.battery.charge_schedule_end == "0700"
    assert condition.doors.driver_locked is True
    assert condition.doors.passenger_locked is False
    assert condition.lamps.high_beam is True
    assert condition.lamps.position_lamp is True
    assert condition.lamps.right_turn is True
    assert condition.lamps.low_beam is False
    assert condition.lamps.front_fog is None
    assert condition.lamps.rear_fog is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, 0.0),
        (61, 6.1),
        (100, 10.0),
        (453, 45.3),
        (1000, 100.0),
        (-5, None),
        (1001, None),
        (None, None),
    ],
)
def test_parse_condition_converts_the_humidity_fixed_point_scale(raw, expected):
    client = _client(lambda request: httpx.Response(200, json={}))

    condition = client.parse_condition({"hvac": {"insideHumidity": raw}}, "car-1")

    assert condition.climate.humidity == expected


def test_parse_condition_converts_mqtt_humidity_exactly_once():
    client = _client(lambda request: httpx.Response(200, json={}))

    for raw, expected in ((61, 6.1), (453, 45.3), (1000, 100.0), (1001, None)):
        condition = client.parse_condition(
            normalize_mqtt_params({"innerHumidity": raw}), "car-1"
        )

        assert condition.climate.humidity == expected


@pytest.mark.asyncio
async def test_get_vehicle_condition_parked_without_gun():
    payload = {
        "charge": {
            "chargeStatus": 0,
            "chargeConStatus": 0,
            "dcChargeGunConnectStatus": 0,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is False
    assert condition.battery.dc_gun_connected is False


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_connected_guns():
    payload = {
        "charge": {
            "chargeStatus": 0,
            "chargeConStatus": 2,
            "dcChargeGunConnectStatus": 3,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is False
    assert condition.battery.dc_gun_connected is False


@pytest.mark.asyncio
async def test_get_vehicle_condition_charging_wins_over_connection_state():
    payload = {
        "charge": {
            "chargeStatus": 2,
            "chargeConStatus": 0,
            "dcChargeGunConnectStatus": 0,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is True
    assert condition.battery.dc_gun_connected is True


@pytest.mark.asyncio
async def test_get_vehicle_condition_without_dc_gun_field():
    payload = {"charge": {"chargeStatus": 0}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("test-car-1")
    await client.close()

    assert condition.battery.charger_connected is False
    assert condition.battery.dc_gun_connected is False


def _command_handler(public_key, captured: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == MAZDA_GET_SERIAL_NO:
            captured.setdefault("serial_bodies", []).append(
                json.loads(request.content)
            )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        if path == MAZDA_GET_SECURITY_CODE_STATUS:
            captured["status_calls"] = captured.get("status_calls", 0) + 1
            return httpx.Response(200, json={"success": True, "code": "0", "data": {}})
        if path == MAZDA_CHECK_CONTROL_CODE:
            captured["check_calls"] = captured.get("check_calls", 0) + 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"rcToken": "rc-1"},
                },
            )
        captured["path"] = path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    return handler


def _verify_signature(body: dict, canonical: str, public_key) -> None:
    public_key.verify(
        base64.b64decode(body["sign"]),
        canonical.encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


@pytest.mark.asyncio
async def test_control_doors_payload_requires_rc_token():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.control_pin = "1234"

    command_id = await client.control_doors("car-1", True)
    await client.close()

    assert command_id == "cmd-1"
    assert captured["path"] == MAZDA_CONTROL_DOORS
    body = captured["body"]
    assert body["command"] == "lock"
    assert body["open"] is True
    assert body["rcToken"] == "rc-1"
    assert body["seriralNo"] == "SN123"
    _verify_signature(
        body,
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )
    assert captured["check_calls"] == 1


@pytest.mark.asyncio
async def test_control_doors_uses_a_per_call_pin():
    private_pem, public_key = _login_keypair()
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == MAZDA_GET_SECURITY_CODE_STATUS:
            return httpx.Response(
                200, json={"success": True, "code": "0", "data": {"retryQuantity": 3}}
            )
        if path == MAZDA_CHECK_CONTROL_CODE:
            captured["pin_body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"success": True, "code": "0", "data": {"rcToken": "rc-pin"}},
            )
        if path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    # A stale token must not be reused when the caller supplies a PIN.
    client.rc_token = "stale-token"

    await client.control_doors("car-1", False, pin="654321")
    await client.close()

    body = captured["body"]
    assert body["rcToken"] == "rc-pin"
    assert "654321" not in captured["pin_body"]["safeCode"]
    _verify_signature(
        body,
        "open=false&rcToken=rc-pin&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_doors_without_any_pin_raises_not_ready():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"success": True, "code": "0", "data": {}})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = _login_keypair()[0]
    with pytest.raises(MazdaCommandNotReady):
        await client.control_doors("car-1", True)
    await client.close()

    assert calls == []


@pytest.mark.asyncio
async def test_control_doors_wrong_per_call_pin_reports_attempts_left():
    private_pem, _ = _login_keypair()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path == MAZDA_GET_SECURITY_CODE_STATUS:
            return httpx.Response(
                200, json={"success": True, "code": "0", "data": {"retryQuantity": 2}}
            )
        if path == MAZDA_CHECK_CONTROL_CODE:
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "code": "APP_1_1_05_001",
                    "msg": "wrong code",
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    with pytest.raises(MazdaPinError) as err:
        await client.control_doors("car-1", True, pin="000000")
    await client.close()

    assert err.value.attempts_left == 1
    assert MAZDA_CONTROL_DOORS not in calls


@pytest.mark.asyncio
async def test_control_windows_payload_omits_command_and_open_type():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"

    await client.control_windows("car-1", False)
    await client.close()

    assert captured["path"] == MAZDA_CONTROL_WINDOWS
    body = captured["body"]
    assert body["command"] == "window"
    assert body["open"] is False
    assert "openType" not in body
    _verify_signature(
        body,
        "open=false&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_windows_accepts_explicit_open_type_override():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"

    await client.control_windows("car-1", False, open_type=10)
    await client.close()

    body = captured["body"]
    assert body["openType"] == 10
    _verify_signature(
        body,
        "open=false&openType=10&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_send_raw_command_returns_the_control_result():
    private_pem, public_key = _login_keypair()
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        if path == MAZDA_CONTROL_RESULT:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"resultCode": 0, "errorMsg": ""},
                },
            )
        captured["path"] = path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"
    result = await client.send_raw_command(
        "car-1", "windows", {"command": "window", "open": False}
    )
    await client.close()

    assert captured["path"] == MAZDA_CONTROL_WINDOWS
    assert captured["body"]["open"] is False
    assert captured["body"]["command"] == "window"
    assert captured["body"]["rcToken"] == "rc-1"
    _verify_signature(
        captured["body"],
        "open=false&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )
    assert result.command_id == "cmd-1"
    assert result.result is not None
    assert result.result.status.value == "success"


@pytest.mark.asyncio
async def test_send_raw_command_rejects_a_path_outside_the_control_family():
    client = _client(lambda request: httpx.Response(200, json={}))
    for control in ("../auth/login", "", "wind ows", "ventanas\u00f1"):
        with pytest.raises(ValueError):
            await client.send_raw_command("car-1", control, {})
    await client.close()


@pytest.mark.asyncio
async def test_send_raw_command_rejects_non_positive_timing():
    client = _client(lambda request: httpx.Response(200, json={}))
    for timeout, interval in ((0, 1), (1, 0), (-1, 1), (1, -1)):
        with pytest.raises(ValueError):
            await client.send_raw_command(
                "car-1", "windows", {}, timeout=timeout, interval=interval
            )
    for timeout, interval in ((float("nan"), 1), (1, float("inf"))):
        with pytest.raises(ValueError):
            await client.send_raw_command(
                "car-1", "windows", {}, timeout=timeout, interval=interval
            )
    await client.close()


@pytest.mark.asyncio
async def test_send_raw_command_times_out_on_a_pending_result():
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        if request.url.path == MAZDA_CONTROL_RESULT:
            return httpx.Response(
                200,
                json={"success": True, "code": "0", "data": {"resultCode": -100}},
            )
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"
    with pytest.raises(MazdaAPIError) as err:
        await client.send_raw_command(
            "car-1", "windows", {}, timeout=0.01, interval=0.001
        )
    await client.close()

    assert "did not confirm" in str(err.value)
    assert err.value.code is None


@pytest.mark.asyncio
async def test_send_raw_command_can_skip_waiting():
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        return httpx.Response(
            200, json={"success": True, "code": "0", "data": {"commandId": "cmd-1"}}
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"
    result = await client.send_raw_command(
        "car-1", "windows", {"command": "window", "open": False}, wait=False
    )
    await client.close()

    assert result.command_id == "cmd-1"
    assert result.result is None


@pytest.mark.asyncio
async def test_control_trunk_payload_omits_command():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.rc_token = "rc-1"

    await client.control_trunk("car-1", True)
    await client.close()

    assert captured["path"] == MAZDA_CONTROL_TRUNK
    body = captured["body"]
    assert body["command"] == "trunk"
    assert body["open"] is True
    _verify_signature(
        body,
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_charge_limit_uses_serial_type_2():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_charge_limit("car-1", 80)
    await client.close()

    assert captured["serial_bodies"] == [{"type": "2"}]
    assert captured["path"] == MAZDA_CHARGE_PERCENTAGE
    body = captured["body"]
    assert body["chargePercentageMax"] == 80
    assert body["command"] == "charge_max"
    assert "rcToken" not in body
    _verify_signature(
        body,
        "chargePercentageMax=80&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )


@pytest.mark.asyncio
async def test_control_charge_schedule_payload_uses_serial_type_2():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_charge_schedule(
        "car-1", "p1", "2300", "0700", True
    )
    await client.close()

    assert captured["serial_bodies"] == [{"type": "2"}]
    assert captured["path"] == MAZDA_CHARGE_MODIFY_PLAN
    body = captured["body"]
    assert body["command"] == "modify-plan"
    assert body["planId"] == "p1"
    assert body["startTime"] == "2300"
    assert body["endTime"] == "0700"
    assert body["endSwitch"] == 1
    assert body["timeZone"] == "GMT+08:00"
    _verify_signature(
        body,
        (
            "endSwitch=1&endTime=0700&planId=p1&planType=1&seriralNo=SN123"
                "&startTime=2300&timeFormat=1&timeZone=GMT+08:00&vehicleId=car-1"
        ),
        public_key,
    )


@pytest.mark.asyncio
async def test_control_flashing_honking_does_not_require_rc_token():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_flashing_honking("car-1", FLASH_HONK_FLASH_BEE)
    await client.close()

    assert "check_calls" not in captured
    assert captured["path"] == MAZDA_CONTROL_FLASHING_HONKING
    body = captured["body"]
    assert body["command"] == "flash_bee"
    assert body["type"] == 3
    assert "rcToken" not in body
    _verify_signature(
        body,
        "seriralNo=SN123&type=3&vehicleId=car-1",
        public_key,
    )


def test_flash_honk_action_codes_match_app_constants():
    assert FLASH_HONK_OFF == 0
    assert FLASH_HONK_FLASH == 1
    assert FLASH_HONK_BEE == 2
    assert FLASH_HONK_FLASH_BEE == 3


@pytest.mark.asyncio
async def test_control_flashing_honking_bee_and_flash_bee_types():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_flashing_honking("car-1", FLASH_HONK_BEE)
    assert captured["body"]["type"] == 2

    await client.control_flashing_honking("car-1", FLASH_HONK_FLASH_BEE)
    assert captured["body"]["type"] == 3
    await client.close()


def test_sign_payload_app_policy_excludes_sign_class_command():
    client = _client(lambda request: httpx.Response(200, json={}))
    client.private_key_pem, public_key = _login_keypair()

    signature = client.sign_payload(
        {
            "sign": "old",
            "class": "CarControlRequest.Air",
            "command": "air",
            "a": True,
            "rcToken": "",
        }
    )

    public_key.verify(
        base64.b64decode(signature),
        b"a=true&rcToken=",
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_sign_payload_unknown_policy_raises():
    with pytest.raises(ValueError):
        MazdaClient(signing_policy="does_not_exist")


@pytest.mark.asyncio
async def test_app_signing_policy_canonical_strings_for_control_family():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.control_pin = "1234"

    await client.control_doors("car-1", True)
    _verify_signature(
        captured["body"],
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_windows("car-1", False)
    _verify_signature(
        captured["body"],
        "open=false&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_trunk("car-1", True)
    _verify_signature(
        captured["body"],
        "open=true&rcToken=rc-1&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_charge_limit("car-1", 80)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        "chargePercentageMax=80&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_charge_schedule("car-1", "p1", "2300", "0700", True)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        (
            "endSwitch=1&endTime=0700&planId=p1&planType=1&seriralNo=SN123"
            "&startTime=2300&timeFormat=1&timeZone=GMT+08:00&vehicleId=car-1"
        ),
        public_key,
    )
    await client.close()


@pytest.mark.asyncio
async def test_pin_free_command_omits_cached_rc_token():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    client.control_pin = "1234"

    await client.control_doors("car-1", True)
    assert captured["body"]["rcToken"] == "rc-1"

    await client.control_air_conditioner("car-1", True, 22.0)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        (
            "enabled=true&runTime=15&seriralNo=SN123&targetTemp=220"
            "&vehicleId=car-1"
        ),
        public_key,
    )

    await client.control_flashing_honking("car-1", FLASH_HONK_BEE)
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        "seriralNo=SN123&type=2&vehicleId=car-1",
        public_key,
    )

    await client.control_condition_inquiry("car-1")
    assert "rcToken" not in captured["body"]
    _verify_signature(
        captured["body"],
        "seriralNo=SN123&vehicleId=car-1",
        public_key,
    )
    await client.close()


@pytest.mark.asyncio
async def test_legacy_signing_policy_keeps_previous_canonical_strings():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    transport = httpx.MockTransport(_command_handler(public_key, captured))
    client = MazdaClient(
        country="GB",
        device_id="test-device-id",
        signing_policy="legacy",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_air_conditioner("car-1", True, 22.0)
    _verify_signature(
        captured["body"],
        "enabled=true&runTime=15&seriralNo=SN123&targetTemp=220&vehicleId=car-1",
        public_key,
    )

    await client.control_charge_limit("car-1", 80)
    _verify_signature(
        captured["body"],
        "chargePercentageMax=80&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_flashing_honking("car-1", FLASH_HONK_BEE)
    _verify_signature(
        captured["body"],
        "seriralNo=SN123&type=2&vehicleId=car-1",
        public_key,
    )
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result_code", "expected_status"),
    [
        (None, CommandResultStatus.PENDING),
        (-100, CommandResultStatus.PENDING),
        (0, CommandResultStatus.SUCCESS),
        (1201, CommandResultStatus.SUCCESS),
        (1015, CommandResultStatus.ALREADY_DONE),
        (-1, CommandResultStatus.FAILED),
        (-2, CommandResultStatus.FAILED),
        (9999, CommandResultStatus.FAILED),
    ],
)
async def test_control_result_status_classifies_result_codes(
    result_code, expected_status
):
    data: dict = {"errorMsg": "boom"}
    if result_code is not None:
        data["resultCode"] = result_code

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": data})

    client = _client(handler)
    client.access_token = "test_token_123"
    result = await client.control_result_status("car-1", "cmd-1")
    await client.close()

    assert result.status is expected_status
    assert result.raw == data
    if expected_status is CommandResultStatus.FAILED:
        assert result.error_message == "boom"


OPTIONAL_COMMAND_CASES = [
    (
        "control_defrost",
        ("car-1", True),
        MAZDA_CONTROL_DEFROST,
        "defrost",
        {"enabled": True},
    ),
    (
        "control_seats_heat",
        ("car-1", 2, 3, 1, 0),
        MAZDA_CONTROL_SEATS_HEAT,
        "seats_heat",
        {
            "masterSwitch": 2,
            "masterLevel": 3,
            "copilotSwitch": 1,
        },
    ),
    (
        "control_seats_wind",
        ("car-1", 1, 2, None, None),
        MAZDA_CONTROL_SEATS_WIND,
        "seats_wind",
        {"masterSwitch": 1, "masterLevel": 2},
    ),
    (
        "control_steering_wheel_heat",
        ("car-1", False),
        MAZDA_CONTROL_STEERING_WHEEL_HEAT,
        "steering_wheel_heating",
        {"open": False},
    ),
    (
        "control_charge_plan_add",
        ("car-1", "2300", "0700", 1),
        MAZDA_CHARGE_ADD_PLAN,
        "add_charge_plan",
        {
            "startTime": "2300",
            "endTime": "0700",
            "endSwitch": 1,
            "planType": 1,
            "timeFormat": 1,
            "timeZone": "GMT+08:00",
        },
    ),
    (
        "control_charge_plan_delete",
        ("car-1", "plan-1"),
        MAZDA_CHARGE_DELETE_PLAN,
        "delete_charge_plan",
        {"planId": "plan-1"},
    ),
    (
        "control_charge_plan_validity",
        ("car-1", "plan-1", True),
        MAZDA_CHARGE_VALIDITY,
        "COMMAND_VALID_CHARGE_PLAN",
        {"enabled": True, "planId": "plan-1"},
    ),
    (
        "control_departure_plan_add",
        ("car-1", "0700", "1,2,3,4,5,6,7"),
        MAZDA_DEPARTURE_ADD_PLAN,
        "COMMAND_TRAVELPLAN_ADD",
        {
            "planType": 1,
            "startTime": "0700",
            "type": 1,
            "weeks": "1,2,3,4,5,6,7",
            "isValid": 1,
        },
    ),
    (
        "control_departure_plan_modify",
        ("car-1", 123, "0700", "1,2,3,4,5"),
        MAZDA_DEPARTURE_MODIFY_PLAN,
        "COMMAND_TRAVELPLAN_MODIFY_PLAN",
        {"planId": 123, "startTime": "0700", "weeks": "1,2,3,4,5"},
    ),
    (
        "control_departure_plan_delete",
        ("car-1", 123),
        MAZDA_DEPARTURE_DELETE,
        "COMMAND_TRAVELPLAN_DELETE",
        {"planId": 123},
    ),
    (
        "control_departure_plan_validity",
        ("car-1", 123, False),
        MAZDA_DEPARTURE_VALIDITY,
        "COMMAND_TRAVELPLAN_MODIFY_VALIDITY",
        {"planId": 123, "enabled": False},
    ),
    (
        "control_departure_plan_enabled",
        ("car-1", 123, True),
        MAZDA_DEPARTURE_ENABLED,
        "COMMAND_TRAVELPLAN_STARTSTOPPINGPLANNOW",
        {"planId": 123, "enabled": True},
    ),
    (
        "control_fota_plan",
        ("car-1", True, "1700000000000"),
        MAZDA_CONTROL_FOTA_PLAN,
        "COMMAND_APPOINT_UPGRADE",
        {"appointment": True, "timestamp": "1700000000000"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "args", "path", "command", "fields"),
    OPTIONAL_COMMAND_CASES,
)
async def test_optional_signed_commands_send_app_payload(
    method_name, args, path, command, fields
):
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    command_id = await getattr(client, method_name)(*args)
    await client.close()

    assert command_id == "cmd-1"
    assert captured["path"] == path
    body = captured["body"]
    assert body["command"] == command
    for key, value in fields.items():
        assert body[key] == value
    assert body["seriralNo"] == "SN123"
    assert body["vehicleId"] == "car-1"
    assert body["sign"]


@pytest.mark.asyncio
async def test_charge_plan_family_uses_serial_type_2():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_charge_plan_add("car-1", "2300", "0700", 1)
    await client.control_charge_plan_delete("car-1", "plan-1")
    await client.control_charge_plan_validity("car-1", "plan-1", True)
    await client.close()

    assert captured["serial_bodies"] == [{"type": "2"}, {"type": "2"}, {"type": "2"}]


@pytest.mark.asyncio
async def test_plan_queries_return_the_raw_lists():
    captured: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.url.path, json.loads(request.content)))
        if request.url.path == MAZDA_DEPARTURE_PLAN_LIST:
            data = [{"planId": 7, "planType": 1, "isValid": 1}]
        else:
            data = [{"planId": "h-1", "isValid": 0, "startData": "0700"}]
        return httpx.Response(200, json={"success": True, "code": "0", "data": data})

    client = _client(handler)
    client.access_token = "test_token_123"
    departure = await client.get_departure_plans("car-1")
    heating = await client.get_heating_plans("car-1")
    await client.close()

    assert departure == [{"planId": 7, "planType": 1, "isValid": 1}]
    assert heating == [{"planId": "h-1", "isValid": 0, "startData": "0700"}]
    assert captured == [
        (MAZDA_DEPARTURE_PLAN_LIST, {"vehicleId": "car-1"}),
        (MAZDA_HEATING_PLAN_LIST, {"vehicleId": "car-1"}),
    ]


@pytest.mark.asyncio
async def test_get_battery_preheat_plan_parses_plan_type_zero():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [
                    {"planId": "charge", "planType": 1, "isValid": 1},
                    {
                        "planId": "heat",
                        "planType": 0,
                        "isValid": "true",
                        "endData": "20261103120000",
                    },
                ],
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    plan = await client.get_battery_preheat_plan("car-1")
    await client.close()

    assert plan is not None
    assert plan.plan_id == "heat"
    assert plan.plan_type == 0
    assert plan.is_valid is True
    assert plan.end_data == "20261103120000"
    assert plan.raw["planId"] == "heat"


@pytest.mark.asyncio
async def test_get_battery_preheat_plan_returns_none_without_plan_zero():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [{"planId": "charge", "planType": 1}],
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    plan = await client.get_battery_preheat_plan("car-1")
    await client.close()

    assert plan is None


@pytest.mark.asyncio
async def test_heating_plan_family_signs_with_serial_type_5():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_heating_plan_add("car-1", "0800", 2)
    body = captured["body"]
    assert captured["path"] == MAZDA_HEATING_PLAN_ADD
    assert body["command"] == "COMMAND_HEATING_PLANS_ADD"
    assert body["endData"] == "0800"
    assert body["planType"] == 2
    assert body["seriralNo"] == "SN123"
    _verify_signature(
        body,
        "endData=0800&planType=2&seriralNo=SN123&vehicleId=car-1",
        public_key,
    )

    await client.control_heating_plan_update("car-1", "h-1", "0900", 1)
    assert captured["path"] == MAZDA_HEATING_PLAN_UPDATE
    assert captured["body"]["planId"] == "h-1"

    await client.control_heating_plan_remove("car-1", "h-1")
    assert captured["path"] == MAZDA_HEATING_PLAN_REMOVE
    assert captured["body"]["command"] == "COMMAND_HEATING_PLANS_DELETE"

    await client.control_heating_plan_availability("car-1", "h-1", True)
    assert captured["path"] == MAZDA_HEATING_PLAN_AVAILABILITY
    assert captured["body"]["enabled"] is True
    await client.close()

    assert captured["serial_bodies"] == [{"type": "5"}] * 4


@pytest.mark.asyncio
async def test_heating_plan_command_surfaces_the_gateway_rejection():
    private_pem, public_key = _login_keypair()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": _encrypted_serial(public_key, "SN123"),
                },
            )
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "APP_1_1_05_001",
                "msg": "Operation Failed",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem
    with pytest.raises(MazdaAPIError) as err:
        await client.control_heating_plan_remove("car-1", "h-1")
    await client.close()

    assert err.value.code == "APP_1_1_05_001"
    assert "Operation Failed" in str(err.value)


@pytest.mark.asyncio
async def test_seats_heat_omits_unused_positions():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_seats_heat("car-1", master_switch=1, master_level=2)
    await client.close()

    body = captured["body"]
    assert body["command"] == "seats_heat"
    assert body["masterSwitch"] == 1
    assert body["masterLevel"] == 2
    assert "copilotSwitch" not in body
    assert "copilotLevel" not in body


@pytest.mark.asyncio
async def test_seat_off_omits_the_level():
    private_pem, public_key = _login_keypair()
    captured: dict = {}
    client = _client(_command_handler(public_key, captured))
    client.access_token = "test_token_123"
    client.private_key_pem = private_pem

    await client.control_seats_wind("car-1", master_switch=0)
    await client.close()

    body = captured["body"]
    assert body["command"] == "seats_wind"
    assert body["masterSwitch"] == 0
    assert "masterLevel" not in body
    assert "copilotSwitch" not in body


@pytest.mark.asyncio
async def test_api_error_message_includes_gateway_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "HW_1_1_01_001",
                "msg": "Operation failed",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(MazdaAPIError) as err:
        await client.get_vehicles()
    await client.close()

    assert "HW_1_1_01_001" in str(err.value)
    assert err.value.code == "HW_1_1_01_001"


@pytest.mark.asyncio
async def test_charge_schedule_disabled_by_is_valid():
    payload = {
        "charge": {
            "chargePlanList": [
                {
                    "planId": 42,
                    "planType": 1,
                    "isValid": 0,
                    "startTime": "2300",
                    "endTime": "0700",
                    "startSwitch": 1,
                    "endSwitch": 1,
                }
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_schedule_enabled is False
    assert condition.battery.charge_schedule_start == "2300"
    assert condition.battery.charge_schedule_end == "0700"
    assert condition.battery.charge_plan_id == "42"


@pytest.mark.asyncio
async def test_charge_schedule_enabled_by_is_valid_without_switches():
    payload = {"charge": {"chargePlanList": [{"isValid": 1}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_schedule_enabled is True


@pytest.mark.asyncio
async def test_condition_without_ac_status_reports_unknown_power():
    payload = {"hvac": {"remoteTemp": 250, "insideTemp": 270}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.climate.power_on is None
    assert condition.climate.target_temperature_c == 25.0
    assert condition.climate.inside_temperature_c == 27.0


@pytest.mark.asyncio
async def test_negative_seat_levels_are_normalized():
    payload = {
        "seat": {
            "leftFront": {"heatStatus": -1, "ventStatus": -1},
            "rightFront": {"heatStatus": 0, "ventStatus": 1},
            "leftBack": {"level": -1},
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.seats.front_left.heating_level is None
    assert condition.seats.front_left.ventilation_level is None
    assert condition.seats.rear_left.heating_level is None
    assert condition.seats.front_right.ventilation_level == 1


def _jwt_with_exp(exp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS512"}').rstrip(b"=").decode()
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode())
        .rstrip(b"=")
        .decode()
    )
    return f"{header}.{payload}.signature"


@pytest.mark.asyncio
async def test_access_token_expiry_parsed_and_checked():
    client = _client(lambda request: httpx.Response(200, json={}))
    expires = int(time.time()) + 3600

    assert client._jwt_expiry("not-a-jwt") is None
    assert client._jwt_expiry(_jwt_with_exp(expires)) == expires

    client.access_token_expires_at = expires
    assert client.access_token_expires_soon(300) is False

    client.access_token_expires_at = int(time.time()) + 60
    assert client.access_token_expires_soon(300) is True

    client.access_token_expires_at = None
    assert client.access_token_expires_soon(300) is False
    await client.close()


@pytest.mark.asyncio
async def test_login_stores_access_token_expiry():
    expires = int(time.time()) + 3600

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": _jwt_with_exp(expires), "refreshToken": "r"},
            },
        )

    client = _client(handler)
    await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert client.access_token_expires_at == expires


@pytest.mark.asyncio
async def test_diagnostic_os_version_header_override():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["xos"] = request.headers.get("x-os-version")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="ES",
        device_id="test-device-id",
        client_profile="apk",
        os_version="9",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    assert captured["xos"] == "9"


@pytest.mark.asyncio
async def test_diagnostic_app_type_and_device_type_overrides():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["apptype"] = request.headers.get("apptype")
        captured["devicetype"] = request.headers.get("devicetype")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="ES",
        device_id="test-device-id",
        app_type="iPhone",
        device_type="pixel",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    assert captured["apptype"] == "iPhone"
    assert captured["devicetype"] == "pixel"


@pytest.mark.asyncio
async def test_identity_header_set_on_every_request():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = request.headers
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    headers = captured["headers"]
    assert headers["appid"] == "cma"
    assert headers["apptype"] == "IOS"
    assert headers["appversion"] == "V1.2.3"
    assert headers["deviceid"] == "test-device-id"
    assert headers["devicetype"] == "iPhone"
    assert "selectcountry" not in headers
    assert headers["language"] == "en_GB"
    assert headers["accept-language"] == "en_GB"
    assert "x-os-version" not in headers
    assert "X-VCS-Nonce" not in headers
    assert "X-VCS-Hu-Token" not in headers
    assert "X-Pkg-Id" not in headers


@pytest.mark.asyncio
async def test_refresh_logs_when_cac_token_not_renewed(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"token": "new_token"}},
        )

    client = _client(handler)
    client.access_token = "old_token"
    client.refresh_token = "old_refresh"

    with caplog.at_level(logging.WARNING, logger="mazda_sdk"):
        await client.refresh_tokens()
    await client.close()

    assert "did not return a new CAC token" in caplog.text


@pytest.mark.asyncio
async def test_refresh_logs_when_cac_token_renewed(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "new_token", "cacToken": "new_cac"},
            },
        )

    client = _client(handler)
    client.access_token = "old_token"
    client.refresh_token = "old_refresh"

    with caplog.at_level(logging.INFO, logger="mazda_sdk"):
        await client.refresh_tokens()
    await client.close()

    assert "returned a new CAC token" in caplog.text
    assert "new_cac" not in caplog.text


@pytest.mark.asyncio
async def test_tsp_token_source_override():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="ES",
        device_id="test-device-id",
        tsp_token_source="cac_user_id",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    client.cac_token = "cac_value"
    client.cac_user_id = "cac_user_value"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "cac_user_value"
    assert captured["vcs"] == "cac_user_value"
    assert captured["auth"] == "test_token_123|cac_value"


@pytest.mark.asyncio
async def test_login_logs_session_fields_without_values(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {
                    "token": "SECRET_TOKEN",
                    "refreshToken": "SECRET_REFRESH",
                    "cacToken": "SECRET_CAC",
                    "caUserId": "SECRET_CA_USER",
                    "cacUserId": "SECRET_CAC_USER",
                    "userId": "SECRET_USER",
                },
            },
        )

    client = _client(handler)
    with caplog.at_level(logging.INFO, logger="mazda_sdk"):
        await client.login_with_email_code(EMAIL, CODE)
    await client.close()

    assert "cacToken=True" in caplog.text
    assert "caUserId=True" in caplog.text
    assert "cacUserId=True" in caplog.text
    assert "SECRET_CAC" not in caplog.text
    assert "SECRET_CA_USER" not in caplog.text


@pytest.mark.asyncio
async def test_environment_selects_regional_gateways():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = request.url
        captured["appid"] = request.headers.get("appid")
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [{"carId": "test-car-1", "vin": "TESTVIN123"}],
            },
        )

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="ES",
        environment="preprod_eu",
        device_id="test-device-id",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"

    assert client.ca_base_url == "https://ca-m-uat.iov.changanauto.com.de"
    await client.get_vehicles()
    await client.close()

    assert captured["url"].host == "cma-m-uat.iov.changanauto.com.de"
    assert captured["url"].path == "/cma-app-gw/cma-app-user/api/car/vehicles"
    assert captured["appid"] == "cma"


async def test_identification_profile_overrides_are_sent():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["appid"] = request.headers.get("appid")
        captured["appversion"] = request.headers.get("appversion")
        captured["user_agent"] = request.headers.get("user-agent")
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": [{"carId": "test-car-1", "vin": "TESTVIN123"}],
            },
        )

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="ES",
        device_id="test-device-id",
        app_id="cma",
        app_version="V1.2.3",
        user_agent="overseas/1.2.3 (com.mazda.mazda6e; build:1; iOS 18.0.0) Alamofire/5.5.0",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    assert captured["appid"] == "cma"
    assert captured["appversion"] == "V1.2.3"
    assert captured["user_agent"].startswith("overseas/1.2.3")


def test_supported_environments_use_the_mazda_app_id():
    from mazda.endpoints import MAZDA_ENVIRONMENTS

    assert MAZDA_ENVIRONMENTS["prod_eu"].app_id == "com.cma.mazda.eu"
    assert MAZDA_ENVIRONMENTS["asia"].app_id == "com.cma.mazda.sg"


def test_unknown_environment_raises():
    with pytest.raises(ValueError):
        MazdaClient(environment="does_not_exist")


def test_environment_labels_have_no_production_suffix():
    from mazda.endpoints import MAZDA_ENVIRONMENTS

    assert sorted(MAZDA_ENVIRONMENTS) == ["asia", "preprod_eu", "prod_eu"]
    assert all("(" not in env.label for env in MAZDA_ENVIRONMENTS.values())


def test_default_environment_is_eu_production():
    client = MazdaClient()
    assert client.environment == "prod_eu"
    assert client.base_url == "https://cma-m.iov.changanauto.com.de"


@pytest.mark.asyncio
async def test_timestamp_headers_are_never_sent():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-Timestamp")
        captured["vcs"] = request.headers.get("X-VCS-Timestamp")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()
    assert captured["tsp"] is None
    assert captured["vcs"] is None


@pytest.mark.asyncio
async def test_get_mqtt_config_falls_back_to_app_endpoint():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("getConnConf"):
            return httpx.Response(
                200,
                json={
                    "success": False,
                    "code": "APIGW_-1_7_01_004",
                    "msg": "invalided token",
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"mqttConnectionInfos": []},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    data = await client.get_mqtt_config("car-1")
    await client.close()

    assert data == {"mqttConnectionInfos": []}
    assert paths[0].endswith("getConnConf")
    assert paths[1] == MAZDA_CA_GET_CAR_CONF_FUNC


@pytest.mark.asyncio
async def test_mqtt_config_fallback_can_be_disabled():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"success": False, "code": "APIGW_-1_7_01_004", "msg": "nope"},
        )

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="GB",
        device_id="test-device-id",
        mqtt_config_fallback=False,
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"

    with pytest.raises(MazdaAPIError):
        await client.get_mqtt_config("car-1")
    await client.close()
    assert len(paths) == 1


@pytest.mark.asyncio
async def test_http_429_maps_to_rate_limit_with_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "60"})

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(MazdaRateLimitError) as err:
        await client.get_vehicles()
    await client.close()

    assert err.value.status_code == 429
    assert err.value.retry_after == 60.0


@pytest.mark.asyncio
async def test_http_429_without_a_usable_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "soon"})

    client = _client(handler)
    client.access_token = "test_token_123"
    with pytest.raises(MazdaRateLimitError) as err:
        await client.get_vehicles()
    await client.close()

    assert err.value.retry_after is None


@pytest.mark.asyncio
async def test_mqtt_fallbacks_skip_rate_limit():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"success": False, "code": "CAC_1_1_01_033", "msg": "slow down"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"

    with pytest.raises(MazdaRateLimitError):
        await client.get_mqtt_config("car-1")
    await client.close()
    assert len(paths) == 1


@pytest.mark.asyncio
async def test_mqtt_fallbacks_skip_auth_errors():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"success": False, "code": "AUTH_1_1_01_001", "msg": "auth"},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    client.user_id = "user-1"

    with pytest.raises(MazdaAuthError):
        await client.get_mqtt_token()
    await client.close()
    assert len(paths) == 1


@pytest.mark.asyncio
async def test_tsp_headers_default_to_access_token():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        captured["vcs"] = request.headers.get("X-VCS-User-Token")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    client = _client(handler)
    client.access_token = "test_token_123"
    client.cac_token = "test_cac_123"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "test_token_123"
    assert captured["vcs"] == "test_token_123"


@pytest.mark.asyncio
async def test_tsp_headers_can_be_forced_to_cac_token():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tsp"] = request.headers.get("X-Tsp-User-Token")
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="ES",
        device_id="test-device-id",
        tsp_token_source="cac",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    client.cac_token = "test_cac_123"
    await client.get_vehicles()
    await client.close()

    assert captured["tsp"] == "test_cac_123"


@pytest.mark.asyncio
async def test_managed_http_client_is_created_lazily():
    client = MazdaClient(country="GB", device_id="test-device-id")
    assert client._client is None

    http_client = await client._http_client()
    assert isinstance(http_client, httpx.AsyncClient)
    assert await client._http_client() is http_client

    await client.close()
    assert http_client.is_closed


@pytest.mark.asyncio
async def test_first_request_creates_the_managed_client(monkeypatch):
    import mazda.client as client_module

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        created = real_client(*args, **kwargs)
        captured["client"] = created
        return created

    monkeypatch.setattr(client_module.httpx, "AsyncClient", factory)
    client = MazdaClient(device_id="test-device-id")
    assert client._client is None
    try:
        client.access_token = "test_token_123"
        await client.get_vehicles()
        assert client._client is captured["client"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_close_without_requests_is_a_noop():
    client = MazdaClient(country="GB", device_id="test-device-id")
    await client.close()
    assert client._client is None


@pytest.mark.asyncio
async def test_injected_client_is_never_closed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MazdaClient(httpx_client=http_client)
    client.access_token = "test_token_123"
    try:
        await client.get_vehicles()
        await client.close()
        assert not http_client.is_closed
    finally:
        await http_client.aclose()


def test_access_token_expiry_is_computed_lazily():
    client = MazdaClient(country="GB", device_id="test-device-id")
    client.access_token = _jwt_with_exp(int(time.time()) - 10)
    assert client.access_token_expires_soon() is True

    valid = MazdaClient(country="GB", device_id="test-device-id")
    valid.access_token = _jwt_with_exp(int(time.time()) + 3600)
    assert valid.access_token_expires_soon() is False

    opaque = MazdaClient(country="GB", device_id="test-device-id")
    opaque.access_token = "opaque-token"
    assert opaque.access_token_expires_soon() is False
    assert opaque.access_token_expires_at is None


@pytest.mark.asyncio
async def test_forced_refresh_bypasses_the_throttle_window():
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_new", "refreshToken": "test_refresh_new"},
            },
        )

    client = _client(handler)
    client.access_token = "test_token_old"
    client.refresh_token = "test_refresh_old"
    client._last_refresh_attempt_at = time.monotonic()
    try:
        token = await client.refresh_tokens(force=True)
    finally:
        await client.close()

    assert captured == [MAZDA_REFRESH_TOKEN]
    assert token.access_token == "test_token_new"
    assert client.access_token == "test_token_new"


@pytest.mark.asyncio
async def test_periodic_refresh_respects_the_throttle_window():
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "success": True,
                "code": "0",
                "data": {"token": "test_token_new", "refreshToken": "test_refresh_new"},
            },
        )

    client = _client(handler)
    client.access_token = _jwt_with_exp(int(time.time()) + 3600)
    client.refresh_token = "test_refresh_old"
    client._last_refresh_attempt_at = time.monotonic()
    try:
        token = await client.refresh_tokens()
    finally:
        await client.close()

    assert captured == []
    assert token.access_token == client.access_token


@pytest.mark.asyncio
async def test_check_control_code_refuses_when_no_attempts_remain():
    captured = {"paths": []}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["paths"].append(request.url.path)
        return httpx.Response(
            200,
            json={"success": True, "code": "0", "data": {"retryQuantity": 0}},
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        with pytest.raises(MazdaRateLimitError):
            await client.check_control_code("1234")
    finally:
        await client.close()

    assert captured["paths"] == [MAZDA_GET_SECURITY_CODE_STATUS]


@pytest.mark.asyncio
async def test_control_code_lockout_code_maps_to_rate_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": False,
                "code": "HW_1_1_01_047",
                "msg": "Too many attempts. Please try again later.",
            },
        )

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        with pytest.raises(MazdaRateLimitError) as err:
            await client.check_control_code("1234")
    finally:
        await client.close()

    assert "wait" in str(err.value).lower()
    assert "HW_1_1_01_047" in str(err.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["HW_1_1_01_073", "HW_1_1_01_074"])
async def test_control_code_state_codes_map_to_command_auth(code):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "code": code, "msg": "state"})

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        with pytest.raises(MazdaCommandAuthError):
            await client.check_control_code("1234")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_check_control_code_does_not_map_a_gateway_error_to_a_pin():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == MAZDA_GET_SECURITY_CODE_STATUS:
            return httpx.Response(
                200,
                json={"success": True, "code": "0", "data": {"retryQuantity": 3}},
            )
        return httpx.Response(500, json={})

    client = _client(handler)
    client.access_token = "test_token_123"
    try:
        with pytest.raises(MazdaAPIError) as err:
            await client.check_control_code("1234")
    finally:
        await client.close()

    assert not isinstance(err.value, MazdaPinError)
    assert err.value.status_code == 500


@pytest.mark.asyncio
async def test_get_vehicle_condition_uses_power_status_for_engine_on():
    payload = {
        "vehicleStatus": {"engineSts": 0, "powerStatus": 2},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.engine_on is True
    assert condition.power_status == 2


@pytest.mark.asyncio
async def test_get_vehicle_condition_maps_ac_gun_and_magnitude_current():
    payload = {
        "charge": {
            "chargeStatus": 3,
            "acChargeGunConnectStatus": True,
            "acChargeCurrent": 16.2,
            "dcChargeCurrent": 0,
            "chargeCurrent": -16.2,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charger_connected is True
    assert condition.battery.ac_gun_connected is True
    assert condition.battery.ac_charge_current_a == 16.2
    assert condition.battery.charge_current_a == 16.2


@pytest.mark.asyncio
async def test_apk_profile_sends_the_apk_headers():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = request.headers
        return httpx.Response(200, json={"success": True, "code": "0", "data": []})

    transport = httpx.MockTransport(handler)
    client = MazdaClient(
        country="ES",
        device_id="test-device-id",
        client_profile="apk",
        httpx_client=httpx.AsyncClient(transport=transport),
    )
    client.access_token = "test_token_123"
    await client.get_vehicles()
    await client.close()

    headers = captured["headers"]
    assert headers["appid"] == "com.cma.mazda.eu"
    assert headers["appversion"] == "V1.2.0"
    assert headers["apptype"] == "Android"
    assert headers["devicetype"] == "samsung"
    assert headers["selectcountry"] == "ES"
    assert headers["x-os-version"] == "9"


def test_asia_environment_resolves_the_gateway():
    client = MazdaClient(environment="asia")
    assert client.base_url == "https://cma.iov.changanauto.sg"
    assert client.ca_base_url == "https://ca-m.iov.changanauto.sg"


@pytest.mark.asyncio
async def test_charge_plan_selection_and_end_switch():
    payload = {
        "charge": {
            "chargePlanList": [
                {"planType": 0, "planId": "battery", "endData": "20261103120000"},
                {
                    "planType": 1,
                    "planId": "charge",
                    "startTime": "2200",
                    "endTime": "0600",
                    "endSwitch": 0,
                    "isValid": 1,
                },
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charge_plan_id == "charge"
    assert condition.battery.charge_schedule_start == "2200"
    assert condition.battery.charge_schedule_end == "0600"
    assert condition.battery.charge_schedule_end_switch == 0
    assert condition.battery.charge_schedule_enabled is True


@pytest.mark.asyncio
async def test_condition_exposes_human_readable_states():
    payload = {
        "vehicleStatus": {"status": 2, "powerStatus": 1},
        "charge": {"chargeStatus": 3},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.vehicle_state_label == "parked"
    assert condition.power_state_label == "accessory"
    assert condition.charge_state_label == "ac_charging"


@pytest.mark.asyncio
async def test_reported_zero_doors_and_lamps_are_explicitly_false():
    payload = {
        "door": {"doors": [0, 0, 0, 0], "trunk": 0, "hood": 0},
        "lamp": {"highBeam": 0, "lowBeam": 0},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.doors.driver_door_open is False
    assert condition.doors.trunk_open is False
    assert condition.doors.hood_open is False
    assert condition.lamps.high_beam is False
    assert condition.lamps.low_beam is False


@pytest.mark.asyncio
async def test_tire_status_wins_when_alarm_is_explicitly_zero():
    payload = {
        "tire": {
            "leftFront": {"pressure": 240, "alarm": 0, "status": 1},
            "rightFront": {"pressure": 240, "alarm": 0},
            "leftBack": {"pressure": 240},
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.tires.front_left.alarm is True
    assert condition.tires.front_right.alarm is False
    assert condition.tires.rear_left.alarm is None


@pytest.mark.asyncio
async def test_rest_charge_enum_labels():
    for code, label in ((0, "not_charging"), (4, "completed"), (6, "charging"), (7, "paused")):
        def handler(request: httpx.Request, code=code) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0",
                    "data": {"charge": {"chargeStatus": code}},
                },
            )

        client = _client(handler)
        client.access_token = "test_token_123"
        condition = await client.get_vehicle_condition("car-1")
        await client.close()
        assert condition.charge_state_label == label


@pytest.mark.asyncio
async def test_rest_gun_flags_treat_one_as_connected():
    payload = {
        "charge": {
            "chargeStatus": 6,
            "acChargeGunConnectStatus": 1,
            "dcChargeGunConnectStatus": 0,
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0", "data": payload})

    client = _client(handler)
    client.access_token = "test_token_123"
    condition = await client.get_vehicle_condition("car-1")
    await client.close()

    assert condition.battery.charger_connected is True
    assert condition.battery.ac_gun_connected is True
    assert condition.battery.dc_gun_connected is False


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (200, "APP_1_1_02_003", MazdaAuthError),
        (401, "TRANSPORT_AUTH", MazdaAuthError),
        (403, "ACCESS_DENIED", MazdaAuthError),
        (429, "RATE_LIMIT", MazdaRateLimitError),
        (503, "APP_1_1_02_003", MazdaAPIError),
    ],
)
async def test_structured_http_errors_preserve_metadata(status, code, error):
    client = _client(
        lambda request: httpx.Response(
            status, json={"code": code, "msg": "Request declined"},
            headers={"Retry-After": "45"},
        )
    )
    try:
        with pytest.raises(error) as caught:
            await client.request_email_code(EMAIL)
        assert type(caught.value) is error
        assert caught.value.status_code == status
        assert caught.value.code == code
        assert "Request declined" in str(caught.value)
        if error is MazdaRateLimitError:
            assert caught.value.retry_after == 45
    finally:
        await client.close()


async def test_refresh_reuses_session_for_late_rejection():
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"data": {"token": "new_access_token"}})

    client = _client(respond)
    client.access_token = "old_access_token"
    client.refresh_token = "test_refresh_token"
    try:
        first = await client.refresh_tokens(force=True, rejected_token="old_access_token")
        second = await client.refresh_tokens(force=True, rejected_token="old_access_token")
        assert first == second
        assert calls == [MAZDA_REFRESH_TOKEN]
    finally:
        await client.close()


async def test_refresh_cannot_repopulate_session_after_logout():
    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(request):
        if request.url.path == MAZDA_REFRESH_TOKEN:
            started.set()
            await release.wait()
            return httpx.Response(200, json={"data": {"token": "late_access_token"}})
        assert request.url.path == MAZDA_LOGOUT
        return httpx.Response(200, json={"success": True})

    client = _client(respond)
    client.access_token = "old_access_token"
    client.refresh_token = "test_refresh_token"
    refresh = asyncio.create_task(client.refresh_tokens())
    try:
        await started.wait()
        await client.logout()
        release.set()
        with pytest.raises(MazdaAuthError, match="session changed"):
            await refresh
        assert client.access_token is None
        assert client.refresh_token is None
    finally:
        release.set()
        await client.close()


@pytest.mark.parametrize(
    "failure_status, message, error",
    [
        (503, "rcToken expired", MazdaAPIError),
        (200, "Request declined", MazdaAPIError),
        (401, "Cannot determine whether rcToken is expired", MazdaCommandAuthError),
    ],
)
async def test_command_does_not_retry_ambiguous_submission(failure_status, message, error):
    private_pem, public_key = _login_keypair()
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(
                200, json={"data": _encrypted_serial(public_key, "SN123")}
            )
        return httpx.Response(failure_status, json={"success": False, "msg": message})

    client = _client(respond)
    client.access_token = "test_access_token"
    client.private_key_pem = private_pem
    client.rc_token = "test_rc_token"
    client.control_pin = "123456"
    try:
        with pytest.raises(error):
            await client.control_doors("car-1", True)
        assert paths == [MAZDA_GET_SERIAL_NO, MAZDA_CONTROL_DOORS]
    finally:
        await client.close()


async def test_concurrent_commands_keep_their_own_pin_token(monkeypatch):
    client = _client(lambda request: pytest.fail("unexpected network call"))
    client.access_token = "test_access_token"
    client.private_key_pem = "test_private_key"
    client.rc_token = "stored_rc_token"
    reached_serial = asyncio.Event()
    proceed = asyncio.Event()
    submitted = []

    async def exchange(pin):
        return f"token_for_{pin}"

    async def serial(serial_type):
        reached_serial.set()
        await proceed.wait()
        return "encrypted_serial"

    async def request(path, json_data, *, auth_required, sensitive_values):
        submitted.append((json_data["vehicleId"], json_data["rcToken"]))
        return {"commandId": "test-command"}

    monkeypatch.setattr(client, "_exchange_control_code", exchange)
    monkeypatch.setattr(client, "get_serial_data", serial)
    monkeypatch.setattr(client, "decrypt_serial_no", lambda value: "serial")
    monkeypatch.setattr(client, "sign_payload", lambda *args, **kwargs: "signature")
    monkeypatch.setattr(client, "_request", request)
    first = asyncio.create_task(client.control_doors("car-1", True, pin="111111"))
    try:
        await reached_serial.wait()
        second = asyncio.create_task(client.control_doors("car-2", True, pin="222222"))
        proceed.set()
        await asyncio.gather(first, second)
        assert dict(submitted) == {"car-1": "token_for_111111", "car-2": "token_for_222222"}
        assert client.rc_token == "stored_rc_token"
    finally:
        proceed.set()
        await client.close()


@pytest.mark.parametrize("error", [OSError("private-broker-id"), EOFError("private-broker-id")])
async def test_mqtt_transport_errors_omit_broker_details(monkeypatch, error):
    from unittest.mock import AsyncMock

    client = _client(lambda request: pytest.fail("unexpected network call"))
    monkeypatch.setattr(client, "get_mqtt_config", AsyncMock(return_value={}))
    monkeypatch.setattr(client, "get_mqtt_token", AsyncMock(return_value="test-mqtt-token"))
    monkeypatch.setattr(client, "_read_mqtt_params", AsyncMock(side_effect=error))

    try:
        with pytest.raises(MazdaAPIError) as caught:
            await client.mqtt_condition("car-1")
        assert "private-broker-id" not in str(caught.value)
    finally:
        await client.close()


async def test_rejected_http_request_records_sent_session_without_logging_it():
    client = None

    def respond(request):
        client.access_token = "test-new-access"
        client.cac_token = "test-new-cac"
        return httpx.Response(401, json={"msg": "test-old-access test-old-cac"})

    client = _client(respond)
    client.access_token = "test-old-access"
    client.cac_token = "test-old-cac"
    try:
        with pytest.raises(MazdaAuthError) as caught:
            await client._request(MAZDA_GET_VEHICLE_CONDITION, auth_required=True)
        assert caught.value._request_session == ("test-old-access", "test-old-cac")
        assert "test-old-access" not in repr(caught.value)
        assert "test-old-cac" not in repr(caught.value)
    finally:
        await client.close()


async def test_control_token_retry_is_exhausted_after_one_resubmission():
    private_pem, public_key = _login_keypair()
    counts = {"check": 0, "send": 0}

    def respond(request):
        if request.url.path == MAZDA_GET_SERIAL_NO:
            return httpx.Response(200, json={"data": _encrypted_serial(public_key, "SN123")})
        if request.url.path == MAZDA_GET_SECURITY_CODE_STATUS:
            return httpx.Response(200, json={"data": {}})
        if request.url.path == MAZDA_CHECK_CONTROL_CODE:
            counts["check"] += 1
            return httpx.Response(200, json={"data": {"rcToken": "new-rc-token"}})
        assert request.url.path == MAZDA_CONTROL_DOORS
        counts["send"] += 1
        return httpx.Response(200, json={"success": False, "msg": "rcToken expired"})

    client = _client(respond)
    client.access_token = "test_access_token"
    client.private_key_pem = private_pem
    client.rc_token = "previous-rc-token"
    client.control_pin = "123456"
    try:
        with pytest.raises(MazdaAPIError, match="control token rejected"):
            await client.control_doors("car-1", True)
        assert counts == {"check": 1, "send": 2}
    finally:
        await client.close()


async def test_replacing_session_during_pin_status_prevents_pin_verification():
    started = asyncio.Event()
    release = asyncio.Event()
    paths = []

    async def respond(request):
        paths.append(request.url.path)
        if request.url.path == MAZDA_GET_SECURITY_CODE_STATUS:
            started.set()
            await release.wait()
            return httpx.Response(200, json={"data": {}})
        if request.url.path == MAZDA_LOGOUT:
            return httpx.Response(200, json={"success": True})
        pytest.fail("The old account's PIN must not be sent")

    client = _client(respond)
    client.access_token = "test_session_a"
    check_pin = asyncio.create_task(client.check_control_code("123456"))
    try:
        await started.wait()
        await client.logout()
        client.access_token = "test_session_b"
        release.set()
        with pytest.raises(MazdaCommandAuthError, match="session changed"):
            await check_pin
        assert paths == [MAZDA_GET_SECURITY_CODE_STATUS, MAZDA_LOGOUT]
    finally:
        release.set()
        await client.close()
