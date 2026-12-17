"""Exercise the European live connection with HTTP and stream doubles."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from mazda import MazdaAPIError, MazdaClient, Vehicle
from mazda.endpoints import MAZDA_CA_GET_AUTH_TOKEN, MAZDA_CA_GET_CAR_CONF_FUNC, MAZDA_CA_GET_CONN_CONF
from mazda.mqtt import (
    aes_cbc_encrypt,
    build_publish_packet,
    mqtt_remaining_length,
    parse_publish,
    read_variable_byte_integer,
)
from mazda.mqtt_live import _parse_report

_SECRET = "0123456789ABCDEF"


def _vehicle(car_id="car-a"):
    return Vehicle(car_id=car_id, vin=f"TEST-{car_id}")


def _config(*devices, session="app", host="broker.example"):
    return {"mqttConnectionInfos": [{
        "clusterInfos": [{"brokerUrl": f"ssl://{host}", "brokerPort": 8883}],
        "topicInfos": [
            {
                "msgType": "loginout",
                "pubTopics": [f"$vdp/{session}/client/loginout/req"],
                "subTopics": [f"$vdp/{session}/server/loginout/res"],
            },
            {
                "msgType": "properties",
                "subTopics": [f"$vdp/{device}/properties/report" for device in devices],
                "pubTopics": [f"$vdp/{device}/properties/get/req" for device in devices],
            },
            {
                "msgType": "events",
                "subTopics": [f"$vdp/{device}/events/up" for device in devices],
                "pubTopics": [f"$vdp/{device}/events/down" for device in devices],
            },
        ],
    }]}


async def test_live_bootstrap_uses_thu_and_fresh_account_credential():
    payloads = {}
    seen_tokens = []

    def handler(request):
        assert request.url.host == "ca-m.iov.changanauto.com.de"
        assert request.headers["authorization"] == "test_access|test_cac"
        assert request.headers["x-tsp-user-token"] == "test_cac"
        payloads[request.url.path] = json.loads(request.content)
        if request.url.path == MAZDA_CA_GET_CAR_CONF_FUNC:
            return httpx.Response(200, json={"data": [{"children": [{
                "msgType": "commands", "serviceCode": "THU_Service", "deviceId": "TEST-THU",
            }]}]})
        if request.url.path == MAZDA_CA_GET_CONN_CONF:
            return httpx.Response(200, json={"data": _config("device-a")})
        assert request.url.path == MAZDA_CA_GET_AUTH_TOKEN
        token = f"mqtt-test-{len(seen_tokens)}"
        seen_tokens.append(token)
        return httpx.Response(200, json={"data": {"authToken": token}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = MazdaClient(httpx_client=http)
        client.access_token = "test_access"
        client.cac_token = "test_cac"
        vehicle = _vehicle()
        assert vehicle.protocol_type is None
        assert await client._get_live_mqtt_config(vehicle.car_id) == _config("device-a")
        assert await client._get_live_mqtt_token() == "mqtt-test-0"
        assert await client._get_live_mqtt_token() == "mqtt-test-1"
    assert payloads == {
        MAZDA_CA_GET_CAR_CONF_FUNC: {"carId": "car-a"},
        MAZDA_CA_GET_CONN_CONF: {"deviceType": "1", "deviceId": "TEST-THU"},
        MAZDA_CA_GET_AUTH_TOKEN: {},
    }


@pytest.mark.parametrize("env", ["asia", "preprod_eu"])
async def test_live_bootstrap_never_calls_other_regions(env):
    def handler(_):
        pytest.fail("A non-production-Europe entry called the live gateway")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = MazdaClient(environment=env, httpx_client=http)
        with pytest.raises(MazdaAPIError) as err:
            await client._get_live_mqtt_config("car-a")
    assert err.value.code == "MQTT_UNSUPPORTED"


async def test_live_bootstrap_reports_missing_thu():
    def handler(request):
        assert request.url.path == MAZDA_CA_GET_CAR_CONF_FUNC
        return httpx.Response(200, json={"data": [{
            "msgType": "properties", "serviceCode": "THU_Service", "deviceId": "OTHER",
        }]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = MazdaClient(httpx_client=http)
        client.access_token = "test_access"
        with pytest.raises(MazdaAPIError) as err:
            await client._get_live_mqtt_config("car-a")
    assert err.value.code == "MQTT_UNSUPPORTED"


@pytest.mark.parametrize("code,label", [
    (0, "not_charging"), (1, "charging"), (2, "completed"), (3, "paused"), (4, "waiting"),
])
def test_alternate_charge_enum_does_not_infer_connector_type(code, label):
    report = _parse_report(MazdaClient(), _vehicle(), {"batteryChargeStatus": code})
    assert report.condition.charge_state_label == label
    assert report.condition.battery.charging_status == str(code)
    assert ("battery", "charger_connected") not in report.fields
    assert ("battery", "ac_gun_connected") not in report.fields
    assert ("battery", "dc_gun_connected") not in report.fields


def test_alternate_charge_connector_fields_and_unknown_code():
    client = MazdaClient()
    car = _vehicle()
    plugged = _parse_report(client, car, {
        "batteryChargeStatus": 2, "acChargeGunConnectionState": 1,
    })
    unplugged = _parse_report(client, car, {
        "acChargeGunConnectionState": 0, "dcChargeGunConnectionState": 0,
    })
    assert plugged.fields[("battery", "charger_connected")] is True
    assert plugged.fields[("battery", "ac_gun_connected")] is True
    assert ("battery", "dc_gun_connected") not in plugged.fields
    assert unplugged.fields[("battery", "charger_connected")] is False
    assert unplugged.fields[("battery", "ac_gun_connected")] is False
    assert unplugged.fields[("battery", "dc_gun_connected")] is False
    assert _parse_report(client, car, {"batteryChargeStatus": 99}) is None


def test_charge_enum_precedence_and_equal_raw_code_between_transports():
    client = MazdaClient()
    car = _vehicle()
    legacy = _parse_report(client, car, {"ChrgSts": 4, "batteryChargeStatus": 2})
    alternate = _parse_report(client, car, {"ChrgSts": 42, "batteryChargeStatus": 4})
    rest = client.parse_condition({"charge": {"chargeStatus": 4}}, car.car_id)
    assert legacy.condition.charge_state_label == "dc_charging"
    assert legacy.condition.battery.dc_gun_connected is True
    assert alternate.condition.charge_state_label == "waiting"
    assert rest.charge_state_label == "completed"


def test_partial_report_keeps_explicit_zero_false_and_ignores_invalid_fields():
    client = MazdaClient()
    car = _vehicle()
    report = _parse_report(client, car, {
        "speed": 42, "soc": 900, "totalOdometer": "NaN", "lowBeam": 0,
        "driverDoor": 3, "engineStatus": 0, "lastUpdatedTime": "2026-09-18T10:00:00Z",
    })
    assert report.fields == {("lamps", "low_beam"): False, ("engine_on",): False}
    assert report.observed_at == 1789725600
    undated = _parse_report(client, car, {"soc": 0, "innerHumidity": 0})
    assert undated.fields == {("battery", "soc_percentage"): 0, ("climate", "humidity"): 0}
    assert undated.observed_at is None
    connectivity = _parse_report(client, car, {
        "connectStatus": 0, "lastUpdatedTime": "2026-09-18T10:00:00.900Z",
    })
    assert connectivity.fields == {("connected",): False}
    assert connectivity.observed_at == 1789725600.9
    assert connectivity.condition.last_updated_timestamp is None


class _Socket:
    """A stream peer that replies to only the MQTT handshake and keepalive."""

    def __init__(self, *, pong=True):
        self.reader = asyncio.StreamReader()
        self.closed = False
        self.pong = pong
        self.subscribed = []
        self.published = []
        self.ping = asyncio.Event()

    def write(self, packet):
        kind = packet[0] >> 4
        _, pos = read_variable_byte_integer(packet, 1)
        if kind == 1:
            self.reader.feed_data(b"\x20\x03\x00\x00\x00")
        elif kind == 8:
            body = packet[pos:]
            offset = 3  # packet identifier and zero-length properties
            while offset < len(body):
                length = int.from_bytes(body[offset:offset + 2], "big")
                self.subscribed.append(body[offset + 2:offset + 2 + length].decode())
                offset += length + 3
            suback = body[:3] + bytes(len(self.subscribed))
            self.reader.feed_data(b"\x90" + mqtt_remaining_length(len(suback)) + suback)
        elif kind == 3:
            topic, payload, _ = parse_publish(packet[0], packet[pos:])
            self.published.append(topic)
            login_id = topic.split("/")[1]
            self.reader.feed_data(build_publish_packet(f"$vdp/{login_id}/server/loginout/res", {
                "r": payload["r"], "rs": [{"params": {"secretKey": _SECRET}}],
            }))
        elif kind == 12:
            self.ping.set()
            if self.pong:
                self.reader.feed_data(b"\xd0\x00")

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass

    def report(self, device, fields, *, retained=False, encrypted=False):
        request_id = "TEST-REPORT"
        items = [{"service_code": "car_condition", "data": fields}]
        services = aes_cbc_encrypt(items, _SECRET, request_id) if encrypted else items
        packet = build_publish_packet(
            f"$vdp/{device}/properties/report", {"r": request_id, "rs": services},
        )
        return bytes([packet[0] | int(retained)]) + packet[1:]


async def _until(predicate):
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(.002)
    pytest.fail("Expected MQTT condition did not arrive")


async def test_shared_connection_routes_fragmented_reports_and_ignores_retained():
    socket = _Socket(pong=False)

    async def connect(host, port, *, ssl, server_hostname):
        assert host == server_hostname == "broker.example"
        assert port == 8883 and ssl.check_hostname
        return socket.reader, socket

    client = MazdaClient(mqtt_connection_factory=AsyncMock(side_effect=connect), mqtt_keepalive=1)
    client._get_live_mqtt_config = AsyncMock(side_effect=lambda car: _config(car))
    client._get_live_mqtt_token = AsyncMock(return_value="test-credential")
    reports = []
    statuses = {}
    session = client.live_telemetry(
        [_vehicle("car-a"), _vehicle("car-b")],
        lambda car, report: reports.append((car, report.fields)),
        lambda car, status: statuses.__setitem__(car, status),
    )
    task = asyncio.create_task(session.run())
    try:
        await _until(lambda: len(statuses) == 2 and all(s.state == "connected" for s in statuses.values()))
        assert client.mqtt_connection_factory.await_count == 1
        assert socket.published == ["$vdp/app/client/loginout/req"]
        assert set(socket.subscribed) == {
            "$vdp/app/server/loginout/res", "$vdp/car-a/properties/report", "$vdp/car-a/events/up",
            "$vdp/car-b/properties/report", "$vdp/car-b/events/up",
        }
        socket.reader.feed_data(socket.report("car-a", {"soc": 100}, retained=True))
        socket.reader.feed_data(socket.report("unknown", {"soc": 100}))
        socket.reader.feed_data(b"\x30\x01\xff")
        packet = socket.report("car-a", {"soc": 0}, encrypted=True)
        socket.reader.feed_data(packet[:1])
        await asyncio.wait_for(socket.ping.wait(), timeout=1.5)
        # MQTT packets are ordered on the stream. Complete the split packet
        # before the broker's following PINGRESP.
        socket.reader.feed_data(packet[1:])
        socket.reader.feed_data(b"\xd0\x00")
        socket.reader.feed_data(socket.report("car-b", {"soc": 60}))
        await _until(lambda: len(reports) == 2)
        assert reports == [
            ("car-a", {("battery", "soc_percentage"): 0}),
            ("car-b", {("battery", "soc_percentage"): 60}),
        ]
        assert statuses["car-a"].reports == 1 and statuses["car-a"].last_report_at
    finally:
        await session.close()
    assert task.done() and socket.closed
    assert all(status.state == "stopped" for status in statuses.values())


async def test_live_reconnect_refreshes_token_and_isolates_broker_group(monkeypatch):
    from mazda import mqtt_live

    monkeypatch.setattr(mqtt_live, "_INITIAL_DELAY", .01)
    monkeypatch.setattr(mqtt_live, "_MAX_DELAY", .02)
    sockets = {}
    credentials = []

    async def connect(host, *_args, **_kwargs):
        socket = _Socket(pong=host == "steady.example")
        sockets.setdefault(host, []).append(socket)
        return socket.reader, socket

    async def token():
        credentials.append(f"test-{len(credentials)}")
        return credentials[-1]

    client = MazdaClient(mqtt_connection_factory=connect, mqtt_keepalive=1)
    client._get_live_mqtt_config = AsyncMock(side_effect=lambda car: _config(
        car, host="steady.example" if car == "steady" else "retry.example",
    ))
    client._get_live_mqtt_token = token
    states = []
    session = client.live_telemetry(
        [_vehicle("steady"), _vehicle("retry")],
        lambda *_: None,
        lambda car, status: states.append((car, status.state, status.failure)),
    )
    task = asyncio.create_task(session.run())
    try:
        await _until(lambda: len(sockets.get("retry.example", ())) == 2)
        assert ("retry", "reconnecting", "timeout") in states
        assert len(credentials) == 3
        assert len(sockets["steady.example"]) == 1
        assert not sockets["steady.example"][0].closed
        assert sockets["retry.example"][0].closed
    finally:
        await session.close()
    assert task.done() and all(socket.closed for group in sockets.values() for socket in group)


async def test_close_cancels_long_backoff_and_reports_unsupported_independently():
    client = MazdaClient()
    client._get_live_mqtt_config = AsyncMock(side_effect=[
        MazdaAPIError("no THU", code="MQTT_UNSUPPORTED"),
        MazdaAPIError("temporary gateway failure"),
    ])
    statuses = {}
    session = client.live_telemetry(
        [_vehicle("unsupported"), _vehicle("retry")], lambda *_: None,
        lambda car, status: statuses.__setitem__(car, status),
    )
    task = asyncio.create_task(session.run())
    await _until(lambda: len(statuses) == 2 and statuses["retry"].state == "reconnecting")
    await asyncio.wait_for(session.close(), timeout=.2)
    assert task.done()
    assert statuses["unsupported"].state == "unsupported"
    assert statuses["retry"].state == "stopped"
    assert client._get_live_mqtt_config.await_count == 2


def test_unknown_primary_charge_code_retains_legacy_connector_rule():
    report = _parse_report(MazdaClient(), _vehicle(), {
        "ChrgSts": 99, "acChargeGunConnectionState": 1, "dcChargeGunConnectionState": 2,
    })
    assert report.fields == {
        ("battery", "charger_connected"): True,
        ("battery", "ac_gun_connected"): False,
        ("battery", "dc_gun_connected"): True,
    }


def test_live_climate_maps_valid_flags_and_preserves_invalid_or_conflicting_fields():
    client = MazdaClient()
    car = _vehicle()
    report = _parse_report(client, car, {"airStatus": 0, "frontDefrostStatus": 1})
    assert report.fields == {("climate", "power_on"): False, ("climate", "defrost_on"): False}
    report = _parse_report(client, car, {"airStatus": 1, "frontDefrostStatus": 2})
    assert report.fields == {("climate", "power_on"): True, ("climate", "defrost_on"): True}
    assert _parse_report(client, car, {"airStatus": 99, "frontDefrostStatus": 99}) is None
    assert _parse_report(client, car, {"frontDefrostStatus": 1, "frontDefrosterSwitch": 1}) is None


def test_corrupt_encrypted_service_does_not_discard_other_fields(monkeypatch):
    from mazda import mqtt_live

    def corrupt(*_):
        raise mqtt_live.zlib.error("invalid compressed data")

    monkeypatch.setattr(mqtt_live, "aes_cbc_decrypt", corrupt)
    assert mqtt_live._report_params({
        "r": "TEST-REPORT", "rs": "bad-compression", "sers": [{"data": {"soc": 42}}],
    }, _SECRET) == {"soc": 42}


async def test_live_connection_exponential_backoff_caps_at_five_minutes(monkeypatch):
    from mazda import mqtt_live

    delays = []
    observed = asyncio.Event()

    def schedule(delay, _error):
        delays.append(delay)
        if len(delays) == 8:
            observed.set()
        return 0

    client = MazdaClient(mqtt_connection_factory=AsyncMock(side_effect=OSError))
    client._get_live_mqtt_config = AsyncMock(return_value=_config("car-a"))
    client._get_live_mqtt_token = AsyncMock(return_value="test-credential")
    monkeypatch.setattr(mqtt_live, "_retry_delay", schedule)
    session = client.live_telemetry([_vehicle()], lambda *_: None, lambda *_: None)
    task = asyncio.create_task(session.run())
    try:
        await asyncio.wait_for(observed.wait(), timeout=2)
        assert delays[:8] == [5, 10, 20, 40, 80, 160, 300, 300]
    finally:
        await session.close()
    assert task.done()


async def test_caller_can_cancel_listener_before_it_starts():
    client = MazdaClient()
    client._get_live_mqtt_config = AsyncMock()
    session = client.live_telemetry([_vehicle()], lambda *_: None, lambda *_: None)

    task = asyncio.create_task(session.run())
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()
    client._get_live_mqtt_config.assert_not_awaited()
