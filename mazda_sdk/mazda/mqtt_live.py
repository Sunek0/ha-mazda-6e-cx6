"""Supervised, read-only MQTT telemetry for European production vehicles."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
import ssl
import time
import zlib
from typing import Any, TYPE_CHECKING

from pydantic import BaseModel

from mazda.exceptions import MazdaAPIError, MazdaAuthError, MazdaError, MazdaRateLimitError
from mazda.models import Vehicle, VehicleCondition
from mazda.mqtt import (
    _config_sources,
    _config_topic_entries,
    aes_cbc_decrypt,
    basic_identifiers,
    build_connect_packet,
    build_pingreq_packet,
    build_puback_packet,
    build_publish_packet,
    build_subscribe_packet,
    config_mqtt_identity,
    login_request_payload,
    new_request_id,
    normalize_mqtt_params,
    parse_connack,
    parse_publish,
    parse_suback,
    read_packet,
    secret_from_login_payload,
    topic_device_id,
)

if TYPE_CHECKING:
    from mazda.client import MazdaClient


@dataclass(frozen=True)
class MazdaLiveReport:
    """Mapped values from one report, without defaults for unobserved fields."""

    condition: VehicleCondition
    fields: dict[tuple[str, ...], Any]
    observed_at: float | None


@dataclass(frozen=True)
class MazdaLiveStatus:
    """Connection diagnostics without broker, topic or account identifiers."""

    state: str
    failure: str | None = None
    reports: int = 0
    last_report_at: int | None = None


@dataclass(frozen=True)
class _Subscription:
    host: str
    port: int
    client_id: str
    username: str
    login_id: str
    login_publish: str
    login_subscribe: str
    reports: tuple[str, ...]

    @property
    def connection_key(self) -> tuple[str, int, str]:
        # A broker identifies a connection by client ID, regardless of username.
        return self.host.casefold(), self.port, self.client_id


def live_mqtt_device(value: Any) -> str | None:
    """Find the advertised telematics unit for the European connection."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(reversed(item))
        elif isinstance(item, Mapping):
            device = item.get("deviceId")
            if (
                item.get("msgType") == "commands"
                and item.get("serviceCode") == "THU_Service"
                and isinstance(device, str) and device
            ):
                return device
            pending.append(item.get("children"))
    return None


def _subscription(config: dict[str, Any]) -> _Subscription:
    sources = _config_sources(config)
    broker = next((source for source in reversed(sources) if source.get("brokerUrl")), {})
    host = broker.get("brokerUrl", "")
    if isinstance(host, str):
        host = host.removeprefix("ssl://")
    try:
        port = int(broker.get("brokerPort") or 8883)
    except (TypeError, ValueError, OverflowError):
        port = 0
    try:
        entries = [
            (topic, direction)
            for topic, _, direction in _config_topic_entries(config)
            if topic.startswith("$vdp/") and not any(char in topic for char in "#+\x00")
        ]
    except TypeError as err:
        raise MazdaAPIError(
            "European MQTT topics are unusable.", code="MQTT_UNSUPPORTED"
        ) from err
    login_publish = next((
        topic for topic, direction in entries
        if direction == "pub" and topic.endswith(("/loginout/req", "/client/loginout"))
    ), "")
    login_id = topic_device_id(login_publish)
    login_subscribe = next((
        topic for topic, direction in entries
        if direction == "sub" and topic_device_id(topic) == login_id
        and topic.endswith(("/loginout/res", "/server/loginout"))
    ), "")
    reports = tuple(dict.fromkeys(
        topic for topic, direction in entries
        if direction == "sub" and topic.endswith(("/properties/report", "/events/up", "/server/event"))
        and topic != login_subscribe
    ))
    client_id, username = config_mqtt_identity(config, login_id)
    if (
        not isinstance(host, str) or not host or any(char in host for char in "/:@?#\x00")
        or not 1 <= port <= 65535 or not login_id or not login_subscribe
        or not client_id or not username or not reports
    ):
        raise MazdaAPIError(
            "European MQTT subscription configuration is unusable.",
            code="MQTT_UNSUPPORTED",
        )
    return _Subscription(
        host, port, client_id, username, login_id, login_publish, login_subscribe, reports
    )


def _report_params(payload: dict[str, Any], secret: str) -> dict[str, Any]:
    params: dict[str, Any] = {}
    request_id = payload.get("r")
    for field in ("rs", "sers"):
        services = payload.get(field)
        if isinstance(services, str) and isinstance(request_id, str):
            try:
                services = aes_cbc_decrypt(services, secret, request_id)
            except (ValueError, OSError, EOFError, zlib.error):
                continue
        if not isinstance(services, list):
            continue
        for service in services:
            if not isinstance(service, dict) or service.get("success") is False:
                continue
            for key in ("data", "params"):
                values = service.get(key)
                if isinstance(values, dict):
                    params.update(values)
    return params


_UNOBSERVED = {
    ("car_id",), ("vin",), ("raw_data",), ("mqtt_raw_data",),
    ("last_updated_timestamp",), ("battery", "charge_schedule_enabled"),
}


def _observations(
    model: BaseModel, prefix: tuple[str, ...] = ()
) -> Iterable[tuple[tuple[str, ...], Any]]:
    for key, value in model:
        path = (*prefix, key)
        if key not in model.model_fields_set or path in _UNOBSERVED or value is None:
            continue
        if isinstance(value, BaseModel):
            yield from _observations(value, path)
        else:
            yield path, value


def _parse_report(
    client: MazdaClient, vehicle: Vehicle, values: dict[str, Any]
) -> MazdaLiveReport | None:
    raw = normalize_mqtt_params(values, partial=True)
    status = raw["vehicleStatus"]
    # Pydantic range constraints must not discard other valid fields in the
    # same report when the car sends an invalid battery reading.
    if status["soc"] is not None and not 0 <= status["soc"] <= 100:
        status["soc"] = None
    charge = raw["charge"]
    if charge.get("maxSocPercent") is not None and not 0 <= charge["maxSocPercent"] <= 100:
        charge["maxSocPercent"] = None
    for key, known in (
        ("connectStatus", (0, 1)),
        ("engineSts", (0, 1)),
        ("powerStatus", (0, 1, 2)),
        ("status", (1, 2)),
    ):
        if status[key] not in known:
            status[key] = None
    raw["door"]["doors"] = [
        value if value in (0, 1) else None for value in raw["door"]["doors"]
    ]
    for field in ("trunk", "hood", "driverLock", "passengerLock"):
        if raw["door"][field] not in (0, 1):
            raw["door"][field] = None
    raw["window"]["windows"] = [
        value if value in (0, 1) else None for value in raw["window"]["windows"]
    ]
    for field, value in raw["lamp"].items():
        if value not in (0, 1):
            raw["lamp"][field] = None
    condition = client.parse_condition(raw, vehicle.car_id, vin=vehicle.vin, source="mqtt")
    fields = dict(_observations(condition))
    if status["powerStatus"] is None and status["engineSts"] is None:
        fields.pop(("engine_on",), None)
    if not fields:
        return None
    timestamp = raw["lastUpdatedAt"]
    observed_at = timestamp / 1000 if timestamp is not None else None
    if fields.keys() == {("connected",)}:
        condition.last_updated_timestamp = None
    return MazdaLiveReport(condition, fields, observed_at)


class _Connection:
    """One reader and one write path for one European MQTT connection."""

    def __init__(
        self,
        client: MazdaClient,
        subscription: _Subscription,
        routes: dict[str, Vehicle],
        on_payload: Callable[[Vehicle, dict[str, Any]], None],
    ) -> None:
        self.client = client
        self.subscription = subscription
        self.routes = routes
        self.on_payload = on_payload
        # The broker's advertised keepalive allows its own deadline to be
        # longer than the probe interval. The listener always has a heartbeat.
        self.keepalive = max(1.0, min(float(client.mqtt_keepalive), 65535.0))

    async def open(self, token: str, on_ready: Callable[[], None]) -> None:
        context = await asyncio.to_thread(ssl.create_default_context)
        open_connection = self.client.mqtt_connection_factory or asyncio.open_connection
        host = self.subscription.host
        reader, writer = await asyncio.wait_for(
            open_connection(host, self.subscription.port, ssl=context, server_hostname=host),
            timeout=self.client.timeout,
        )
        try:
            secret = await asyncio.wait_for(
                self._handshake(reader, writer, token), timeout=self.client.timeout
            )
            on_ready()
            await self._listen(reader, writer, secret)
        finally:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)

    async def _send(self, writer: asyncio.StreamWriter, packet: bytes) -> None:
        writer.write(packet)
        await asyncio.wait_for(writer.drain(), timeout=self.client.timeout)

    async def _receive(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> tuple[int, bytes, tuple[str, dict[str, Any]] | None]:
        first, body = await read_packet(reader)
        if first >> 4 == 14:
            raise ConnectionError("MQTT broker disconnected.")
        if first >> 4 != 3:
            return first, body, None
        try:
            topic, payload, identifier = parse_publish(first, body)
        except ValueError:
            return first, body, None
        if identifier is not None:
            await self._send(writer, build_puback_packet(identifier))
        return first, body, (topic, payload)

    async def _handshake(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, token: str
    ) -> str:
        subscription = self.subscription
        await self._send(writer, build_connect_packet(
            subscription.client_id, subscription.username, token, keepalive=self.keepalive,
        ))
        _, reason = parse_connack(*await read_packet(reader))
        if reason in (0x86, 0x87):
            raise MazdaAuthError("MQTT broker rejected the credential.")
        if reason != 0:
            raise MazdaAPIError("MQTT broker rejected the connection.")
        topics = list(dict.fromkeys((subscription.login_subscribe, *self.routes)))
        await self._send(writer, build_subscribe_packet(1, topics))
        while True:
            first, body, _ = await self._receive(reader, writer)
            if first == 0x90:
                packet_id, reasons = parse_suback(first, body)
                if packet_id != 1 or len(reasons) != len(topics) or any(
                    reason not in (0, 1) for reason in reasons
                ):
                    raise MazdaAPIError("MQTT broker rejected telemetry subscriptions.")
                break
        request_id = new_request_id(subscription.login_id)
        await self._send(writer, build_publish_packet(
            subscription.login_publish,
            login_request_payload(
                subscription.login_id, request_id,
                basic_identifiers(ruid=subscription.login_id),
            ),
        ))
        while True:
            first, _, message = await self._receive(reader, writer)
            if message and not first & 1 and message[0] == subscription.login_subscribe:
                payload = message[1]
                if payload.get("r") == request_id:
                    values = payload.get("rs")
                    secret = secret_from_login_payload(payload) if isinstance(values, list) else None
                    if secret is None or len(secret.encode()) not in (16, 24, 32):
                        raise MazdaAuthError("MQTT application login rejected.")
                    return secret

    async def _listen(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, secret: str
    ) -> None:
        loop = asyncio.get_running_loop()
        interval = self.keepalive / 2
        deadline = loop.time() + interval
        pending_ping = False
        read = asyncio.create_task(self._receive(reader, writer))
        try:
            while True:
                ready, _ = await asyncio.wait((read,), timeout=max(0.0, deadline - loop.time()))
                if ready:
                    first, body, message = read.result()
                    if first == 0xD0 and not body:
                        pending_ping = False
                    if message and not first & 1:
                        topic, payload = message
                        vehicle = self.routes.get(topic)
                        if vehicle is not None:
                            params = _report_params(payload, secret)
                            if params:
                                self.on_payload(vehicle, params)
                    read = asyncio.create_task(self._receive(reader, writer))
                if loop.time() >= deadline:
                    if pending_ping:
                        raise TimeoutError("MQTT heartbeat timed out.")
                    await self._send(writer, build_pingreq_packet())
                    pending_ping = True
                    deadline = loop.time() + interval
        finally:
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)


def _failure(error: Exception) -> str:
    if isinstance(error, MazdaRateLimitError):
        return "rate_limited"
    if isinstance(error, MazdaAuthError):
        return "authentication"
    if isinstance(error, ssl.SSLError):
        return "tls"
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(error, (OSError, EOFError)):
        return "network"
    return "protocol"


_INITIAL_DELAY = 5.0
_MAX_DELAY = 300.0
_STABLE_CONNECTION = 60.0


def _retry_delay(delay: float, error: Exception) -> float:
    return max(delay, error.retry_after or 0) if isinstance(error, MazdaRateLimitError) else delay


class MazdaLiveTelemetry:
    """Own and supervise a set of live connections for one account."""

    def __init__(
        self,
        client: MazdaClient,
        vehicles: Iterable[Vehicle],
        on_report: Callable[[str, MazdaLiveReport], None],
        on_status: Callable[[str, MazdaLiveStatus], None],
    ) -> None:
        self._client = client
        self._vehicles = {vehicle.car_id: vehicle for vehicle in vehicles}
        self._on_report = on_report
        self._on_status = on_status
        self._states: dict[str, MazdaLiveStatus] = {}
        self._owner: asyncio.Task | None = None
        self._stopping = False

    def _status(self, car_id: str, state: str, failure: str | None = None) -> None:
        previous = self._states.get(car_id, MazdaLiveStatus(state))
        status = replace(previous, state=state, failure=failure)
        self._states[car_id] = status
        self._on_status(car_id, status)

    def _report(self, vehicle: Vehicle, values: dict[str, Any]) -> None:
        report = _parse_report(self._client, vehicle, values)
        if report is None:
            return
        current = self._states[vehicle.car_id]
        status = replace(current, reports=current.reports + 1, last_report_at=int(time.time()))
        self._states[vehicle.car_id] = status
        self._on_status(vehicle.car_id, status)
        self._on_report(vehicle.car_id, report)

    async def _discover(
        self, car_id: str, results: asyncio.Queue[tuple[str, _Subscription] | Exception]
    ) -> None:
        delay = _INITIAL_DELAY
        self._status(car_id, "connecting")
        while True:
            try:
                config = await self._client._get_live_mqtt_config(car_id)
                results.put_nowait((car_id, _subscription(config)))
                return
            except (MazdaError, OSError, ValueError, asyncio.TimeoutError) as err:
                if isinstance(err, MazdaAPIError) and err.code == "MQTT_UNSUPPORTED":
                    self._status(car_id, "unsupported", "configuration")
                    return
                self._status(car_id, "reconnecting", _failure(err))
                await asyncio.sleep(_retry_delay(delay, err))
                delay = min(delay * 2, _MAX_DELAY)

    async def _supervise(self, members: dict[str, _Subscription]) -> None:
        subscription = next(iter(members.values()))
        routes: dict[str, Vehicle] = {}
        ambiguous: set[str] = set()
        for car_id, item in members.items():
            for topic in item.reports:
                if topic in routes and routes[topic].car_id != car_id:
                    ambiguous.add(topic)
                routes[topic] = self._vehicles[car_id]
        # A report shared by multiple cars is not enough to identify its sender.
        for topic in ambiguous:
            routes.pop(topic)
        eligible = {vehicle.car_id for vehicle in routes.values()}
        for car_id in eligible:
            self._status(car_id, "connecting")
        for car_id in members.keys() - eligible:
            self._status(car_id, "unsupported", "configuration")
        if not eligible:
            return

        delay = _INITIAL_DELAY
        loop = asyncio.get_running_loop()
        while True:
            connected_at = None

            def on_ready() -> None:
                nonlocal connected_at
                connected_at = loop.time()
                for car_id in eligible:
                    self._status(car_id, "connected")

            try:
                token = await self._client._get_live_mqtt_token()
                connection = _Connection(self._client, subscription, routes, self._report)
                await connection.open(token, on_ready)
            except (MazdaError, OSError, ValueError, EOFError, asyncio.TimeoutError) as err:
                for car_id in eligible:
                    self._status(car_id, "reconnecting", _failure(err))
                if connected_at is not None and loop.time() - connected_at >= _STABLE_CONNECTION:
                    delay = _INITIAL_DELAY
                await asyncio.sleep(_retry_delay(delay, err))
                delay = min(delay * 2, _MAX_DELAY)

    async def run(self) -> None:
        """Discover vehicles and keep their eligible sessions alive until stopped."""
        if self._owner is not None:
            raise RuntimeError("The live MQTT listener is already running.")
        if not self._vehicles:
            return
        self._owner = asyncio.current_task()
        results: asyncio.Queue[tuple[str, _Subscription] | Exception] = asyncio.Queue()

        def watch(task: asyncio.Task) -> None:
            if not task.cancelled() and (error := task.exception()) is not None:
                results.put_nowait(error)

        discoveries = [
            asyncio.create_task(self._discover(car_id, results)) for car_id in self._vehicles
        ]
        for task in discoveries:
            task.add_done_callback(watch)
        groups: dict[tuple[str, int, str], dict[str, _Subscription]] = {}
        workers: dict[tuple[str, int, str], asyncio.Task] = {}
        try:
            while True:
                result = await results.get()
                # Assemble immediately available discovery results before connecting.
                affected = set()
                while True:
                    if isinstance(result, Exception):
                        raise result
                    car_id, subscription = result
                    key = subscription.connection_key
                    groups.setdefault(key, {})[car_id] = subscription
                    affected.add(key)
                    if results.empty():
                        break
                    result = results.get_nowait()
                for key in affected:
                    previous = workers.get(key)
                    if previous is not None:
                        previous.cancel()
                        await asyncio.gather(previous, return_exceptions=True)
                    workers[key] = asyncio.create_task(self._supervise(dict(groups[key])))
                    workers[key].add_done_callback(watch)
        finally:
            self._stopping = True
            tasks = [*discoveries, *workers.values()]
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
                for car_id in self._vehicles:
                    if self._states.get(car_id, MazdaLiveStatus("stopped")).state != "unsupported":
                        self._status(car_id, "stopped")
            finally:
                self._owner = None
                self._stopping = False

    async def close(self) -> None:
        """Cancel the running listener and wait for its sockets to close."""
        owner = self._owner
        if owner is not None and owner is not asyncio.current_task():
            if not self._stopping:
                self._stopping = True
                owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
