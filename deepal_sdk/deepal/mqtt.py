"""Minimal MQTT 5.0 transport and S05 payload helpers for the international platform.

This module implements the subset of MQTT 5.0 and the S05 parameter mapping that the
official app uses for MQTT-backed vehicles: CONNECT/SUBSCRIBE/PUBLISH/PUBACK/PINGREQ/
DISCONNECT packets over TLS and the AES-CBC (IV ``MD5(reqId)``) + base64 + gzip
encryption of service payloads. No external MQTT library is required.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import logging
import math
import ssl
import struct
import zlib
from collections.abc import Awaitable, Callable, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Optional

from cryptography.hazmat.primitives import padding as symmetric_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

logger = logging.getLogger("deepal_sdk")

S05_SERVICE_CODES = (
    None,
    "car_condition",
    "BDC_Service",
    "BMS_Service",
    "OBC_Service",
    "THU_Service",
)

# SDA/VOT condition service recovered from the 1.12.0 DEX: CarConditionCmdConstant
# (M = Get_CarCondition, P_ConditionQueryType, P_SignalList, SK = CarCondition) and
# RemoteControlConstant.MQTT_CMD_METHOD_CAR_CONDITION.
SDA_CONDITION_SERVICE = "CarCondition"
SDA_CONDITION_COMMAND = "Get_CarCondition"
SDA_SERVICE_CODES = (SDA_CONDITION_SERVICE, SDA_CONDITION_COMMAND)


def is_condition_service_code(code: Any) -> bool:
    """Return whether a service code names a known condition service.

    Used by the client's plain service-list decoder and by the TLV probe to
    summarize a plain ``sers`` service list: only a non-empty code from the S05
    or SDA family qualifies. ``S05_SERVICE_CODES`` retains a ``None`` entry for
    compatibility with older payloads, but it is not a wildcard here, so an item
    without a code is not a condition service. The encrypted S05 path keeps its
    own membership check.
    """
    return (
        isinstance(code, str)
        and bool(code)
        and (code in S05_SERVICE_CODES or code in SDA_SERVICE_CODES)
    )


# The app's condition sections (CarConditionStrategy.buildStrategy), used as the
# SignalList probe for SDA vehicles.
SDA_CONDITION_SECTIONS = (
    "vehicleStatus",
    "location",
    "door",
    "window",
    "tire",
    "seat",
    "lamp",
    "charge",
    "hvac",
    "fuel",
    "welcome",
    "departurePlan",
    "airConditionPlan",
    "warmCoolingBox",
)

MQTT_PROTOCOL_LEVEL = 5
MQTT_DEFAULT_KEEPALIVE = 50
MQTT_DEFAULT_QOS = 1
MQTT_DEFAULT_CONNECT_TIMEOUT = 15.0
MQTT_MIN_CONNECT_TIMEOUT = 5.0
MQTT_MAX_CONNECT_TIMEOUT = 60.0
MQTT_MIN_KEEPALIVE = 15.0
MQTT_MAX_KEEPALIVE = 3600.0
# Seconds to wait for one SDA probe response before publishing the next variant.
MQTT_SDA_PROBE_GRACE = 3.0

# Topic templates from the app's MqttConstantKt (1.12.0 DEX recovery).
LOGIN_PUB_TOPIC_TEMPLATE = "$vdp/%s/client/loginout"
LOGIN_SUB_TOPIC_TEMPLATE = "$vdp/%s/server/loginout"
EVENT_SUB_TOPIC_TEMPLATE = "$vdp/%s/%s/server/event"
PROPERTIES_SET_TOPIC_TEMPLATE = "$vdp/%s/properties/set/req"

# Command channels the one-shot telemetry exchange never consumes.
COMMAND_TOPIC_MARKERS = ("/commands/", "/set/", "/client/action")
COMMAND_MSG_TYPES = frozenset({"command", "commands", "cmd", "control", "set"})

# Basic identifiers of the app's ReqPayLoad ``b`` object.
BASIC_IDENTIFIER_KEYS = ("vin", "sc", "mc", "uid", "cid", "ruid")

MQTT_CONNACK_REASONS = {
    0x00: "success",
    0x81: "malformed packet",
    0x82: "protocol error",
    0x83: "implementation specific error",
    0x84: "unsupported protocol version",
    0x85: "client identifier not valid",
    0x86: "bad user name or password",
    0x87: "not authorized",
    0x88: "server unavailable",
    0x89: "server busy",
    0x8A: "banned",
    0x8C: "bad authentication method",
    0x8E: "topic name invalid",
    0x93: "receive maximum exceeded",
    0x95: "packet too large",
    0x97: "quota exceeded",
    0x99: "payload format invalid",
    0x9A: "retain not supported",
    0x9B: "qos not supported",
    0x9C: "use another server",
    0x9D: "server moved",
    0x9F: "connection rate exceeded",
}

MQTT_CLIENT_ID_KEYS = ("clientId", "client_id", "clientID", "client")
MQTT_USERNAME_KEYS = ("userName", "username", "user")

# CONNACK reason codes that mean the broker rejected the credentials. A fresh
# MQTT auth token is worth one retry; other rejections are not.
MQTT_AUTH_REJECTION_CODES = frozenset({0x86, 0x87, 0x8C})


def mqtt_string(value: str) -> bytes:
    """Encode a length-prefixed MQTT UTF-8 string."""
    data = value.encode()
    return struct.pack("!H", len(data)) + data


def mqtt_remaining_length(length: int) -> bytes:
    """Encode the MQTT variable-length remaining length field."""
    out = bytearray()
    while True:
        encoded = length % 128
        length //= 128
        if length:
            encoded |= 128
        out.append(encoded)
        if not length:
            return bytes(out)


def build_connect_packet(
    client_id: str,
    username: str,
    password: str,
    keepalive: float = MQTT_DEFAULT_KEEPALIVE,
    clean_start: bool = True,
) -> bytes:
    """Build an MQTT 5.0 CONNECT packet with username/password credentials."""
    flags = 0xC0 | (0x02 if clean_start else 0x00)
    payload = mqtt_string(client_id) + mqtt_string(username) + mqtt_string(password)
    variable = (
        mqtt_string("MQTT")
        + bytes([MQTT_PROTOCOL_LEVEL, flags])
        + struct.pack("!H", max(0, min(0xFFFF, int(keepalive))))
        + b"\x00"
    )
    body = variable + payload
    return bytes([0x10]) + mqtt_remaining_length(len(body)) + body


def build_subscribe_packet(
    packet_id: int, topics: list[str], *, qos: int = 1
) -> bytes:
    """Build an MQTT 5.0 SUBSCRIBE packet with the requested subscription QoS."""
    requested = max(0, min(1, int(qos)))
    payload = b"".join(
        mqtt_string(topic) + bytes([requested]) for topic in topics
    )
    body = struct.pack("!H", packet_id) + b"\x00" + payload
    return bytes([0x82]) + mqtt_remaining_length(len(body)) + body


def build_publish_packet(
    topic: str, payload: dict[str, Any], *, qos: int = 0, packet_id: int = 1
) -> bytes:
    """Build an MQTT 5.0 PUBLISH packet with a JSON payload.

    ``qos`` 1 adds the packet identifier and lets the broker queue the message
    for an offline subscriber session (the vehicle wake relies on it while the
    car sleeps); every other caller keeps QoS 0.
    """
    body = mqtt_string(topic)
    if qos > 0:
        body += struct.pack("!H", packet_id)
    body += (
        b"\x00"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    )
    return (
        bytes([0x30 | ((qos & 0x03) << 1)])
        + mqtt_remaining_length(len(body))
        + body
    )


def build_puback_packet(packet_id: int) -> bytes:
    """Build the MQTT 5.0 PUBACK used to acknowledge a QoS 1 message."""
    return bytes([0x40, 0x04]) + struct.pack("!H", packet_id) + b"\x00\x00"


def build_pingreq_packet() -> bytes:
    """Build a PINGREQ packet."""
    return b"\xc0\x00"


def build_disconnect_packet(reason_code: int = 0x00) -> bytes:
    """Build an MQTT 5.0 DISCONNECT packet."""
    return bytes([0xE0, 0x02, reason_code & 0xFF, 0x00])


async def read_packet(
    reader: asyncio.StreamReader, *, max_size: Optional[int] = None
) -> tuple[int, bytes]:
    """Read one MQTT control packet and return its first byte and body.

    The remaining length uses at most four bytes (MQTT 5.0 section 1.5.5); a
    fifth continuation byte is a malformed packet and raises ``ValueError``.
    """
    first = (await reader.readexactly(1))[0]
    multiplier = 1
    remaining = 0
    for _ in range(4):
        byte = (await reader.readexactly(1))[0]
        remaining += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            break
        multiplier *= 128
    else:
        raise ValueError("MQTT remaining length uses more than four bytes.")
    if max_size is not None and remaining > max_size:
        raise ValueError(
            f"MQTT packet of {remaining} bytes exceeds the broker maximum of "
            f"{max_size} bytes."
        )
    return first, await reader.readexactly(remaining)


def _consume_task_result(task: asyncio.Future[Any]) -> None:
    """Retrieve a finished read's outcome so asyncio does not log it as lost."""
    if not task.cancelled():
        task.exception()


class MqttPacketReader:
    """Read the packets of one MQTT connection across calls.

    A read that times out leaves its pending ``read_packet`` running, so the
    bytes it already consumed (a type byte, a length, half a payload) are not
    lost and the next call returns that packet. The ping deadline also lives
    here: a caller that loops with windows shorter than the keepalive still
    sends ``PINGREQ`` on time. Use one reader per connection and call
    :meth:`close` when the connection ends.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: Any,
        keepalive: Optional[float] = None,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self._task: Optional[asyncio.Future[tuple[int, bytes]]] = None
        self._interval: Optional[float] = None
        self._next_ping: Optional[float] = None
        self.keepalive = keepalive

    @property
    def keepalive(self) -> Optional[float]:
        """Return the ping interval in seconds, or ``None`` when reads never ping."""
        return self._interval

    @keepalive.setter
    def keepalive(self, value: Optional[float]) -> None:
        interval = float(value) if value and value > 0 else None
        self._interval = interval
        self._next_ping = (
            asyncio.get_running_loop().time() + interval if interval else None
        )

    async def read(
        self, timeout: Optional[float] = None, *, max_size: Optional[int] = None
    ) -> tuple[int, bytes]:
        """Return the next packet, sending PINGREQ when the ping deadline passes.

        ``timeout`` ``None`` waits until a packet arrives or the connection
        ends. On ``asyncio.TimeoutError`` the partial read is kept for the next
        call. ``max_size`` applies to a read that starts in this call.
        """
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        if self._task is None:
            self._task = asyncio.ensure_future(
                read_packet(self.reader, max_size=max_size)
            )
            self._task.add_done_callback(_consume_task_result)
        task = self._task
        while True:
            now = loop.time()
            wait: Optional[float] = None
            if deadline is not None:
                wait = max(0.0, deadline - now)
                if wait <= 0 and not task.done():
                    raise asyncio.TimeoutError
            if self._next_ping is not None:
                until_ping = max(0.0, self._next_ping - now)
                wait = until_ping if wait is None else min(wait, until_ping)
            done, _ = await asyncio.wait({task}, timeout=wait)
            if task in done:
                self._task = None
                return task.result()
            now = loop.time()
            if (
                self._next_ping is not None
                and self._interval is not None
                and now >= self._next_ping
            ):
                self.writer.write(build_pingreq_packet())
                await self.writer.drain()
                self._next_ping = now + self._interval

    async def read_publish(self, timeout: Optional[float] = None) -> Optional[RawPublish]:
        """Return the next PUBLISH with its QoS 1 acknowledgement already sent.

        Any other packet returns ``None``. The acknowledgement goes out before
        the caller decodes the payload, so a QoS 1 message that is not a JSON
        object is still acknowledged and not redelivered. A malformed PUBLISH
        raises ``ValueError``; ``asyncio.TimeoutError`` means the window ended.
        """
        first, body = await self.read(timeout)
        if first >> 4 != 3:
            return None
        raw = parse_publish_raw(first, body)
        if raw.packet_id is not None:
            self.writer.write(build_puback_packet(raw.packet_id))
            await self.writer.drain()
        return raw

    def close(self) -> None:
        """Cancel the pending read; call it when the connection ends."""
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()


async def read_packet_with_keepalive(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    timeout: float,
    keepalive: Optional[float] = None,
    *,
    max_size: Optional[int] = None,
) -> tuple[int, bytes]:
    """Read one packet, sending PINGREQ when the keepalive elapses while waiting.

    This is a single read: a timeout cancels it and loses any partial packet.
    A caller that reads the same connection more than once must use
    :class:`MqttPacketReader`, which keeps the pending read and the ping
    deadline across calls.
    """
    packets = MqttPacketReader(reader, writer, keepalive)
    try:
        return await packets.read(timeout, max_size=max_size)
    finally:
        packets.close()


def read_variable_byte_integer(data: bytes, pos: int = 0) -> tuple[int, int]:
    """Decode an MQTT variable byte integer, returning ``(value, new_pos)``.

    The encoding uses at most four bytes; a fifth continuation byte raises
    ``ValueError`` like a truncated value.
    """
    multiplier = 1
    value = 0
    for _ in range(4):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        value += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            return value, pos
        multiplier *= 128
    else:
        raise ValueError("MQTT variable byte integer uses more than four bytes.")
    raise ValueError("Truncated MQTT variable byte integer.")


@dataclass(frozen=True)
class ConnackInfo:
    """Parsed MQTT 5 CONNACK: session flag, reason code and properties."""

    session_present: bool
    reason_code: int
    properties: dict[str, Any]


def _mqtt_utf8(data: bytes, pos: int) -> tuple[str, int]:
    """Read an MQTT UTF-8 string with its two-byte length prefix."""
    if len(data) < pos + 2:
        raise ValueError("Truncated MQTT UTF-8 string length.")
    length = struct.unpack("!H", data[pos : pos + 2])[0]
    pos += 2
    if len(data) < pos + length:
        raise ValueError("Truncated MQTT UTF-8 string.")
    return data[pos : pos + length].decode(errors="replace"), pos + length


def parse_connack_info(first: int, body: bytes) -> Optional[ConnackInfo]:
    """Parse a CONNACK with its MQTT 5 properties, or ``None`` when malformed."""
    if first != 0x20 or len(body) < 2:
        return None
    if len(body) == 2:
        # Tolerate the MQTT 3.1.1-style CONNACK used by legacy probes and
        # fixtures; a 3.1.1 body carries no properties.
        return ConnackInfo(
            session_present=bool(body[0] & 0x01),
            reason_code=body[1],
            properties={},
        )
    properties: dict[str, Any] = {}
    pos = 2
    try:
        length, pos = read_variable_byte_integer(body, pos)
        end = pos + length
        if end > len(body):
            return None
        while pos < end:
            prop = body[pos]
            pos += 1
            if prop == 0x11:  # Session Expiry Interval
                properties["session_expiry"] = struct.unpack(
                    "!I", body[pos : pos + 4]
                )[0]
                pos += 4
            elif prop in (0x12, 0x1A, 0x1C, 0x1F):  # assigned id / strings
                value, pos = _mqtt_utf8(body, pos)
                properties[
                    {
                        0x12: "assigned_client_id",
                        0x1A: "response_information",
                        0x1C: "server_reference",
                        0x1F: "reason_string",
                    }[prop]
                ] = value
            elif prop in (0x13, 0x21, 0x22):  # two-byte integers
                properties[
                    {
                        0x13: "server_keep_alive",
                        0x21: "receive_maximum",
                        0x22: "topic_alias_maximum",
                    }[prop]
                ] = struct.unpack("!H", body[pos : pos + 2])[0]
                pos += 2
            elif prop in (0x24, 0x25, 0x28, 0x29, 0x2A):  # one-byte values
                properties[
                    {
                        0x24: "maximum_qos",
                        0x25: "retain_available",
                        0x28: "wildcard_subscription_available",
                        0x29: "subscription_identifier_available",
                        0x2A: "shared_subscription_available",
                    }[prop]
                ] = body[pos]
                pos += 1
            elif prop == 0x27:  # Maximum Packet Size
                properties["maximum_packet_size"] = struct.unpack(
                    "!I", body[pos : pos + 4]
                )[0]
                pos += 4
            elif prop == 0x26:  # User Property
                key, pos = _mqtt_utf8(body, pos)
                value, pos = _mqtt_utf8(body, pos)
                properties.setdefault("user_properties", []).append([key, value])
            else:
                properties[f"unknown_{prop:02x}"] = True
                break
    except (ValueError, IndexError, struct.error):
        return None
    return ConnackInfo(
        session_present=bool(body[0] & 0x01),
        reason_code=body[1],
        properties=properties,
    )


def parse_connack(first: int, body: bytes) -> tuple[Optional[int], Optional[int]]:
    """Parse a CONNACK into ``(session_present, reason_code)``."""
    info = parse_connack_info(first, body)
    if info is None:
        return None, None
    return int(info.session_present), info.reason_code


@dataclass(frozen=True)
class RawPublish:
    """One MQTT 5.0 PUBLISH packet with its payload left as bytes."""

    topic: str
    payload: bytes
    packet_id: Optional[int]
    qos: int
    retain: bool
    dup: bool = False


def parse_publish_raw(first: int, body: bytes) -> RawPublish:
    """Parse an MQTT 5.0 PUBLISH body without decoding its payload.

    Malformed packets (truncated topic, packet identifier or properties) raise
    ``ValueError`` so MQTT readers can skip them. The payload is returned as
    bytes, which lets the TLV probe inspect binary reports the S05 JSON parser
    cannot handle.
    """
    pos = 0
    if len(body) < 2:
        raise ValueError("Truncated MQTT PUBLISH topic length.")
    topic_len = struct.unpack("!H", body[pos : pos + 2])[0]
    pos += 2
    if len(body) < pos + topic_len:
        raise ValueError("Truncated MQTT PUBLISH topic.")
    topic = body[pos : pos + topic_len].decode(errors="replace")
    pos += topic_len
    qos = (first >> 1) & 0x03
    packet_id: Optional[int] = None
    if qos:
        if len(body) < pos + 2:
            raise ValueError("Truncated MQTT PUBLISH packet identifier.")
        packet_id = struct.unpack("!H", body[pos : pos + 2])[0]
        pos += 2
    properties_length, pos = read_variable_byte_integer(body, pos)
    if len(body) < pos + properties_length:
        raise ValueError("Truncated MQTT PUBLISH properties.")
    pos += properties_length
    return RawPublish(
        topic=topic,
        payload=body[pos:],
        packet_id=packet_id,
        qos=qos,
        retain=bool(first & 0x01),
        dup=bool(first & 0x08),
    )


def publish_json(raw: RawPublish) -> dict[str, Any]:
    """Decode a PUBLISH payload that must be a JSON object.

    Raises ``ValueError`` for a payload that is not UTF-8 JSON or not an
    object, so readers can skip it after the QoS 1 acknowledgement.
    """
    payload = json.loads(raw.payload.decode())
    if not isinstance(payload, dict):
        raise ValueError("MQTT PUBLISH payload is not a JSON object.")
    return payload


def parse_publish(first: int, body: bytes) -> tuple[str, dict[str, Any], Optional[int]]:
    """Parse an MQTT 5.0 PUBLISH body into ``(topic, payload, packet_id)``.

    Malformed packets (truncated fields, non-JSON payloads and JSON payloads
    that are not objects) raise ``ValueError`` so MQTT readers can skip them
    without leaking ``struct`` or JSON decoder errors to their callers.
    """
    raw = parse_publish_raw(first, body)
    return raw.topic, publish_json(raw), raw.packet_id


def topic_device_id(topic: Optional[str]) -> Optional[str]:
    """Return the device id of a ``$vdp/<did>/...`` topic."""
    if not topic:
        return None
    parts = topic.split("/")
    if len(parts) > 2 and parts[0] == "$vdp":
        return parts[1]
    return None


def topic_with_device(topic: Optional[str], did: Optional[str]) -> Optional[str]:
    """Return the topic with its ``$vdp/<did>`` segment replaced by ``did``."""
    current = topic_device_id(topic)
    if topic and current and did and current != did:
        return topic.replace(current, did)
    return topic


def _first_mapping(value: Any) -> Optional[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, Mapping):
                return item
    return None


def _config_sources(config: Any) -> list[Mapping[str, Any]]:
    """Return the configuration blocks that may carry topics or identity values."""
    if not isinstance(config, Mapping):
        return []
    sources: list[Mapping[str, Any]] = [config]
    info = _first_mapping(config.get("mqttConnectionInfos"))
    if info is not None and info is not config:
        sources.append(info)
        cluster = _first_mapping(info.get("clusterInfos"))
        if cluster is not None:
            sources.append(cluster)
    return sources


def _function_nodes(value: Any) -> list[Mapping[str, Any]]:
    """Collect the ``CarFuncBean``-like nodes of an arbitrary JSON structure."""
    nodes: list[Mapping[str, Any]] = []
    if isinstance(value, Mapping):
        if any(
            key in value
            for key in ("commandCode", "propertyCode", "applicationFuncCode", "deviceId")
        ):
            nodes.append(value)
        for child in value.values():
            nodes.extend(_function_nodes(child))
    elif isinstance(value, (list, tuple)):
        for child in value:
            nodes.extend(_function_nodes(child))
    return nodes


def _is_condition_node(node: Mapping[str, Any]) -> bool:
    text = " ".join(
        str(node.get(key) or "")
        for key in (
            "commandCode",
            "applicationFuncCode",
            "propertyCode",
            "commandName",
            "propertyName",
        )
    ).lower()
    return "carcondition" in text or "get_carcondition" in text


def _unique_strings(values: Iterator[Any]) -> tuple[str, ...]:
    unique: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in unique:
            unique.append(text)
    return tuple(unique)


def sda_condition_plan(config: Any) -> SdaConditionPlan:
    """Derive the SDA condition request plan from the CA function tree.

    The app reads the per-function configuration (``carConfigJson`` inside the
    connection config or the ``appGetCarConfFunc`` response) into
    ``CarFuncBean`` entries and derives the MQTT device id and the condition
    command from it. The tree shape is not fully recovered from the DEX, so the
    walk is defensive: it accepts any nested JSON and only uses the fields it
    recognises.
    """
    nodes: list[Mapping[str, Any]] = []
    for source in [config, *_config_sources(config)]:
        if not isinstance(source, Mapping):
            continue
        for key in ("carConfigJson", "carConfigFuncJson", "carConfigFunc"):
            raw = source.get(key)
            if isinstance(raw, str) and raw.strip():
                try:
                    nodes.extend(_function_nodes(json.loads(raw)))
                except ValueError:
                    continue
    if not nodes:
        nodes = _function_nodes(config)

    condition_nodes = [node for node in nodes if _is_condition_node(node)]
    selected = condition_nodes[0] if condition_nodes else None
    if selected is None:
        device_did = next(
            (str(node.get("deviceId")) for node in nodes if node.get("deviceId")),
            None,
        )
        return SdaConditionPlan(device_did=device_did)

    selected_id = str(selected.get("id") or "")
    subtree = [selected]
    if selected_id:
        # Each node and each id is visited once: a child without an id, or a
        # node that names itself as parent, must not restart the walk.
        visited = {id(selected)}
        seen_ids = {selected_id}
        frontier = {selected_id}
        while frontier:
            children = [
                node
                for node in nodes
                if id(node) not in visited
                and str(node.get("parentId") or "") in frontier
            ]
            if not children:
                break
            visited.update(id(node) for node in children)
            subtree.extend(children)
            frontier = {
                str(node.get("id") or "") for node in children
            } - seen_ids - {""}
            seen_ids |= frontier

    def _candidate_codes() -> Iterator[str]:
        for node in subtree:
            code = node.get("propertyCode")
            if not code:
                application = node.get("applicationFuncCode")
                code = str(application).lstrip("#") if application else None
            if code:
                yield code

    return SdaConditionPlan(
        device_did=next(
            (str(node.get("deviceId")) for node in subtree if node.get("deviceId")),
            None,
        ),
        service_code=str(selected.get("serviceCode") or SDA_CONDITION_SERVICE),
        command_code=str(selected.get("commandCode") or SDA_CONDITION_COMMAND),
        property_codes=_unique_strings(_candidate_codes()),
        strategy_codes=_unique_strings(
            node.get("strategyCode") for node in subtree
        ),
        strategy_ids=_unique_strings(node.get("strategyId") for node in subtree),
    )


def _first_string(source: Mapping[str, Any], keys: tuple[str, ...]) -> Optional[str]:
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def config_mqtt_identity(
    config: Any,
    login_did: Optional[str],
    *,
    client_id: Optional[str] = None,
    username: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve the MQTT client id and username, falling back to the login DID."""
    resolved_client = client_id
    resolved_user = username
    for source in _config_sources(config):
        if resolved_client is None:
            resolved_client = _first_string(source, MQTT_CLIENT_ID_KEYS)
        if resolved_user is None:
            resolved_user = _first_string(source, MQTT_USERNAME_KEYS)
    return resolved_client or login_did, resolved_user or login_did


def _normalize_msg_type(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    return normalized or None


def _topic_entries(value: Any, msg_type: Optional[str] = None) -> list[tuple[str, Optional[str]]]:
    """Flatten a topic map/list into ``(topic, msg_type)`` pairs."""
    entries: list[tuple[str, Optional[str]]] = []
    if value is None:
        return entries
    if isinstance(value, str):
        return [(value, msg_type)]
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            if key_text.startswith("$vdp"):
                if isinstance(item, str) and item:
                    entries.append((key_text, item))
                elif isinstance(item, Mapping):
                    entries.append(
                        (key_text, item.get("msgType") or item.get("msg_type"))
                    )
                else:
                    entries.append((key_text, None))
                continue
            if isinstance(item, str):
                entries.append((item, key_text))
            elif isinstance(item, Mapping):
                nested = (
                    item.get("pubTopics")
                    or item.get("subTopics")
                    or item.get("topics")
                )
                if nested is None and item.get("topic"):
                    nested = [item["topic"]]
                nested_type = item.get("msgType") or item.get("msg_type") or key_text
                entries.extend(_topic_entries(nested, nested_type))
            elif isinstance(item, (list, tuple)):
                for nested_item in item:
                    if isinstance(nested_item, str):
                        entries.append((nested_item, key_text))
                    elif isinstance(nested_item, Mapping):
                        nested_topic = (
                            nested_item.get("topic")
                            or nested_item.get("pubTopic")
                            or nested_item.get("subTopic")
                        )
                        nested_type = (
                            nested_item.get("msgType")
                            or nested_item.get("msg_type")
                            or key_text
                        )
                        if isinstance(nested_topic, str):
                            entries.append((nested_topic, nested_type))
        return entries
    if isinstance(value, (list, tuple)):
        for item in value:
            entries.extend(_topic_entries(item, msg_type))
    return entries


def _classify_topic(
    topic: str, msg_type: Optional[str], direction: Optional[str] = None
) -> Optional[str]:
    """Classify one candidate topic into the exchange role it can serve."""
    if not topic:
        return None
    lowered = topic.lower()
    if "/properties/set/" in lowered:
        if direction == "sub" or lowered.endswith("/res"):
            return "properties_subscribe"
        return "properties_set_publish"
    if any(marker in lowered for marker in COMMAND_TOPIC_MARKERS):
        return "command"
    kind = _normalize_msg_type(msg_type)
    if kind in COMMAND_MSG_TYPES:
        return "command"
    if "loginout" in lowered:
        if (
            "/client/" in lowered
            or direction == "pub"
            or lowered.endswith("/req")
        ):
            return "login_publish"
        return "login_subscribe"
    if kind in {"loginout", "login"}:
        return "login_publish" if direction == "pub" else "login_subscribe"
    if "properties" in lowered:
        if direction == "sub" and not lowered.endswith("/req"):
            return "properties_subscribe"
        if direction != "pub" and (
            lowered.endswith("/res") or lowered.endswith("/report")
        ):
            return "properties_subscribe"
        return "properties_publish"
    if kind in {"properties", "property", "car_condition"}:
        return "properties_publish" if direction == "pub" else "properties_subscribe"
    if "event" in lowered or kind in {"event", "events"}:
        return "event"
    return None


@dataclass(frozen=True)
class MqttTopics:
    """Resolved publish/subscribe topics and device identities for one vehicle."""

    login_publish: Optional[str] = None
    login_subscribe: Optional[str] = None
    properties_publish: Optional[str] = None
    properties_set_publish: Optional[str] = None
    event_subscribe: Optional[str] = None
    subscriptions: tuple[str, ...] = ()
    login_did: Optional[str] = None
    device_did: Optional[str] = None
    dids: tuple[str, ...] = ()

    @property
    def did(self) -> Optional[str]:
        return self.device_did or self.login_did


def _clamp_setting(
    value: Any, default: float, minimum: float, maximum: float
) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return min(maximum, max(minimum, number))


def _optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_setting(source: Mapping[str, Any], *keys: str) -> Any:
    """Return the first present setting, including a legitimate zero."""
    for key in keys:
        if key in source and source[key] is not None:
            return source[key]
    return None


class MqttSessionState(str, Enum):
    """Lifecycle state of the supervised live MQTT session."""

    STOPPED = "stopped"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    BACKOFF = "backoff"
    CONFLICT = "conflict"


@dataclass
class MqttSessionStats:
    """Observable counters of one live MQTT session."""

    state: str = MqttSessionState.STOPPED.value
    connects: int = 0
    reconnects: int = 0
    messages: int = 0
    reports: int = 0
    pushes: int = 0
    events: int = 0
    dropped: int = 0
    last_error: Optional[str] = None
    last_message_at: Optional[float] = None
    last_push_at: Optional[float] = None
    connected_since: Optional[float] = None
    subscriptions: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Return a diagnostics-safe dictionary."""
        return {
            "state": self.state,
            "connects": self.connects,
            "reconnects": self.reconnects,
            "messages": self.messages,
            "reports": self.reports,
            "pushes": self.pushes,
            "events": self.events,
            "dropped": self.dropped,
            "last_error": self.last_error,
            "last_message_at": self.last_message_at,
            "last_push_at": self.last_push_at,
            "connected_since": self.connected_since,
            "subscriptions": list(self.subscriptions),
        }


class MqttKeepalive:
    """Send PINGREQ while the live session is idle and detect a missing PINGRESP."""

    def __init__(
        self,
        writer: Any,
        write_lock: asyncio.Lock,
        keepalive: float,
        *,
        on_timeout: Callable[[str], Awaitable[None]],
        interval_factor: float = 0.5,
    ) -> None:
        self._writer = writer
        self._write_lock = write_lock
        self._keepalive = max(1.0, float(keepalive))
        self._on_timeout = on_timeout
        self._interval = max(0.05, self._keepalive * interval_factor)
        self._loop = asyncio.get_running_loop()
        self._last_send = self._loop.time()
        self._awaiting_pong = False
        self._ping_sent_at = 0.0

    def note_send(self) -> None:
        """Record client-to-broker traffic so an idle ping is not needed yet."""
        self._last_send = self._loop.time()

    def note_pingresp(self) -> None:
        """Clear the outstanding ping after a PINGRESP."""
        self._awaiting_pong = False

    async def run(self, stop_event: asyncio.Event) -> None:
        """Maintain the keepalive until stopped or the broker stops answering."""
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=min(self._interval, 1.0)
                )
                return
            except asyncio.TimeoutError:
                pass
            now = self._loop.time()
            if self._awaiting_pong:
                if now - self._ping_sent_at > self._keepalive:
                    await self._on_timeout(
                        "PINGRESP not received within the keepalive"
                    )
                    return
                continue
            if now - self._last_send < self._interval:
                continue
            # Mark the ping outstanding before draining: the reader can process
            # the PINGRESP while drain() yields, and setting the flag afterwards
            # would miss it and trigger a false keepalive timeout.
            self._awaiting_pong = True
            self._ping_sent_at = now
            try:
                async with self._write_lock:
                    self._writer.write(build_pingreq_packet())
                    await self._writer.drain()
            except (ConnectionError, OSError, RuntimeError) as exc:
                self._awaiting_pong = False
                await self._on_timeout(f"PINGREQ failed: {type(exc).__name__}")
                return
            self._last_send = now


@dataclass(frozen=True)
class MqttBrokerSettings:
    """Broker limits and connection options from the CA ``clusterInfos`` block."""

    host: str = ""
    port: int = 8883
    qos: int = MQTT_DEFAULT_QOS
    connect_timeout: float = MQTT_DEFAULT_CONNECT_TIMEOUT
    keepalive: float = MQTT_DEFAULT_KEEPALIVE
    server_keep_alive: Optional[int] = None
    maximum_qos: Optional[int] = None
    maximum_packet_size: Optional[int] = None

    @property
    def usable(self) -> bool:
        """Whether the block carries a connectable broker."""
        return bool(self.host and self.port)

    @property
    def effective_qos(self) -> int:
        """Return the resolved QoS, capped by the CONNACK maximum."""
        qos = max(0, min(1, self.qos))
        if self.maximum_qos is not None:
            qos = min(qos, max(0, min(1, self.maximum_qos)))
        return qos

    @property
    def effective_keepalive(self) -> float:
        """Return the CONNACK keepalive when present, else the cluster value.

        A ``server_keep_alive`` of ``0`` means "no keepalive" in MQTT 5. The
        session still pings at the cluster interval, which is harmless, instead
        of turning ``0`` into a one-second keepalive.
        """
        if self.server_keep_alive is None or self.server_keep_alive <= 0:
            return self.keepalive
        return float(max(1.0, self.server_keep_alive))

    def with_connack(self, info: ConnackInfo) -> MqttBrokerSettings:
        """Return the settings with the broker-provided CONNACK limits applied."""
        maximum_packet_size = _optional_int(
            info.properties.get("maximum_packet_size")
        )
        return replace(
            self,
            server_keep_alive=_optional_int(info.properties.get("server_keep_alive")),
            maximum_qos=_optional_int(info.properties.get("maximum_qos")),
            maximum_packet_size=(
                maximum_packet_size if maximum_packet_size and maximum_packet_size > 0
                else None
            ),
        )


def parse_mqtt_broker_settings(raw: Any) -> MqttBrokerSettings:
    """Read the broker limits from a CA ``getConnConf`` response.

    Accepts the gateway ``data``/``params`` wrapper and the app's
    ``mqttConnectionInfos[0].clusterInfos[0]`` shape. Every numeric value is
    clamped to a safe range; an absent or unusable value keeps the default.
    """
    payload: Any = raw
    if isinstance(payload, Mapping):
        for key in ("data", "params"):
            value = payload.get(key)
            if isinstance(value, Mapping) and value:
                payload = value
                break
    if not isinstance(payload, Mapping):
        return MqttBrokerSettings()

    info = _first_mapping(payload.get("mqttConnectionInfos"))
    if info is None:
        return MqttBrokerSettings()
    cluster = _first_mapping(info.get("clusterInfos"))
    if cluster is None:
        return MqttBrokerSettings()

    host = str(
        cluster.get("brokerUrl")
        or cluster.get("host")
        or cluster.get("mqttHost")
        or ""
    ).strip()
    for prefix in ("ssl://", "tcp://", "mqtt://", "wss://", "ws://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix) :]
            break
    host = host.rstrip("/")

    return MqttBrokerSettings(
        host=host,
        port=int(
            _clamp_setting(
                _first_setting(cluster, "brokerPort", "port", "mqttPort"),
                8883,
                1,
                65535,
            )
        ),
        qos=int(
            _clamp_setting(
                _first_setting(cluster, "qos"), MQTT_DEFAULT_QOS, 0, 1
            )
        ),
        connect_timeout=_clamp_setting(
            _first_setting(cluster, "timeOutInterval", "timeout", "connectTimeout"),
            MQTT_DEFAULT_CONNECT_TIMEOUT,
            MQTT_MIN_CONNECT_TIMEOUT,
            MQTT_MAX_CONNECT_TIMEOUT,
        ),
        keepalive=_clamp_setting(
            _first_setting(
                cluster, "heartTimeInterval", "heartbeatInterval", "keepAlive"
            ),
            MQTT_DEFAULT_KEEPALIVE,
            MQTT_MIN_KEEPALIVE,
            MQTT_MAX_KEEPALIVE,
        ),
    )


@dataclass(frozen=True)
class SdaConditionPlan:
    """SDA condition request plan derived from the CA function tree."""

    device_did: Optional[str] = None
    service_code: str = SDA_CONDITION_SERVICE
    command_code: str = SDA_CONDITION_COMMAND
    property_codes: tuple[str, ...] = ()
    strategy_codes: tuple[str, ...] = ()
    strategy_ids: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Serialize the plan for diagnostics."""
        return {
            "device_did": self.device_did,
            "service_code": self.service_code,
            "command_code": self.command_code,
            "property_codes": list(self.property_codes),
            "strategy_codes": list(self.strategy_codes),
            "strategy_ids": list(self.strategy_ids),
        }


@dataclass(frozen=True)
class MqttExchangeResult:
    """Raw parameters of one MQTT condition exchange plus its provenance.

    ``source`` names the operation or condition service that produced the
    parameters (``sda-mqtt``, ``sda-mqtt-signal-list``, ``legacy-mqtt``,
    ``wake`` or ``None``), and ``variants`` keeps the raw parameters of every
    request variant that was attempted, empty entries included, for
    diagnostics. ``model_code`` is the vehicle model code advertised by the
    response envelope (``b.mc``) when the vehicle reported one. The remaining
    fields record the resolved broker settings and the one-shot close result
    for diagnostics.
    """

    params: dict[str, Any]
    source: Optional[str] = None
    variants: dict[str, dict[str, Any]] = field(default_factory=dict)
    plan: Optional[SdaConditionPlan] = None
    model_code: Optional[str] = None
    qos: Optional[int] = None
    keepalive: Optional[float] = None
    connect_timeout: Optional[float] = None
    server_keep_alive: Optional[int] = None
    maximum_qos: Optional[int] = None
    effective_qos: Optional[int] = None
    effective_keepalive: Optional[float] = None
    logout_sent: bool = False
    logout_error: Optional[str] = None


def _config_topic_entries(config: Any) -> list[tuple[str, Optional[str], Optional[str]]]:
    """Return ``(topic, msg_type, direction)`` triples from a connection config."""
    entries: list[tuple[str, Optional[str], Optional[str]]] = []
    for source in _config_sources(config):
        for topic_info in source.get("topicInfos") or []:
            if not isinstance(topic_info, Mapping):
                continue
            msg_type = topic_info.get("msgType") or topic_info.get("msg_type")
            for topic in topic_info.get("pubTopics") or []:
                if isinstance(topic, str):
                    entries.append((topic, msg_type, "pub"))
            for topic in topic_info.get("subTopics") or []:
                if isinstance(topic, str):
                    entries.append((topic, msg_type, "sub"))
        for key, direction in (
            ("pubTopicMap", "pub"),
            ("subTopicMap", "sub"),
            ("allSubTopics", "sub"),
        ):
            for topic, msg_type in _topic_entries(source.get(key)):
                entries.append((topic, msg_type, direction))
        topic_to_msgtype = source.get("topicToMsgtype") or source.get("topicToMsgType")
        if isinstance(topic_to_msgtype, Mapping):
            for topic, msg_type in topic_to_msgtype.items():
                if isinstance(topic, str) and isinstance(msg_type, str):
                    entries.append((topic, msg_type, None))
    return entries


def resolve_mqtt_topics(
    config: Any, fallback_did: Optional[str] = None
) -> MqttTopics:
    """Resolve telemetry topics from the CA connection configuration.

    Accepts the ``topicInfos`` list shape and the app's ``pubTopicMap``/
    ``subTopicMap``/``topicToMsgtype`` maps, and falls back to the app templates
    when the configuration omits a login or event topic.
    """
    entries = _config_topic_entries(config)

    configured_dids: list[str] = []
    for topic, _msg_type, _direction in entries:
        topic_did = topic_device_id(topic)
        if topic_did and topic_did not in configured_dids:
            configured_dids.append(topic_did)

    selected: dict[str, str] = {}
    subscriptions: list[str] = []
    for topic, msg_type, direction in entries:
        kind = _classify_topic(topic, msg_type, direction)
        if kind is None:
            if direction == "sub":
                subscriptions.append(topic)
            continue
        if kind == "command":
            continue
        if kind == "event":
            # The broker exposes the event stream as a subTopic (``events/up``
            # or ``<did>/<did>/server/event``); ``events/down`` is the client's
            # publish topic and subscribing to it is rejected as not
            # authorized. Only accept an event topic the configuration lists as
            # a subscription; the template fallback covers the rest.
            lowered = topic.lower()
            is_subscription = direction == "sub" or (
                direction is None
                and (lowered.endswith("/up") or "/server/event" in lowered)
            )
            if is_subscription:
                selected.setdefault(kind, topic)
                subscriptions.append(topic)
            continue
        selected.setdefault(kind, topic)
        if direction == "sub" or kind in {
            "login_subscribe",
            "properties_subscribe",
        }:
            subscriptions.append(topic)

    login_did = topic_device_id(
        selected.get("login_publish") or selected.get("login_subscribe")
    )
    device_did = topic_device_id(
        selected.get("properties_publish")
        or selected.get("properties_subscribe")
        or selected.get("login_publish")
        or selected.get("login_subscribe")
    )

    explicit_did: Optional[str] = None
    for source in _config_sources(config):
        explicit_did = _first_string(
            source, ("clientId", "client_id", "clientID", "client", "did", "userName")
        )
        if explicit_did:
            break
    did = device_did or login_did or explicit_did or fallback_did

    if not selected.get("properties_publish"):
        properties_subscribe = selected.get("properties_subscribe")
        if properties_subscribe and properties_subscribe.endswith("/res"):
            selected["properties_publish"] = properties_subscribe[:-4] + "/req"

    if not selected.get("properties_set_publish"):
        properties_publish = selected.get("properties_publish")
        if properties_publish and "/properties/get/" in properties_publish:
            selected["properties_set_publish"] = properties_publish.replace(
                "/properties/get/", "/properties/set/"
            )

    if did:
        selected.setdefault("login_publish", LOGIN_PUB_TOPIC_TEMPLATE % did)
        selected.setdefault("login_subscribe", LOGIN_SUB_TOPIC_TEMPLATE % did)
        selected.setdefault("event", EVENT_SUB_TOPIC_TEMPLATE % (did, did))
        selected.setdefault("properties_set_publish", PROPERTIES_SET_TOPIC_TEMPLATE % did)
        login_did = login_did or did
        device_did = device_did or did

    for kind in ("login_subscribe", "event"):
        topic = selected.get(kind)
        if topic:
            subscriptions.append(topic)

    dids = tuple(
        value
        for value in dict.fromkeys(
            (
                *configured_dids,
                login_did,
                device_did,
                explicit_did,
                did,
            )
        )
        if value
    )

    return MqttTopics(
        login_publish=selected.get("login_publish"),
        login_subscribe=selected.get("login_subscribe"),
        properties_publish=selected.get("properties_publish"),
        properties_set_publish=selected.get("properties_set_publish"),
        event_subscribe=selected.get("event"),
        subscriptions=tuple(dict.fromkeys(subscriptions)),
        login_did=login_did,
        device_did=device_did,
        dids=dids,
    )


@dataclass(frozen=True)
class SdaBrokerConfig:
    """SDA broker bootstrap parsed from ``get-mqtt-server-config``.

    ``payload`` keeps the flattened response so the capture can confirm the
    remaining open question (which of the two DEX-confirmed config variants the
    app calls) without another round trip.
    """

    host: Optional[str] = None
    port: Optional[int] = None
    cluster_name: Optional[str] = None
    auth_type: Optional[int] = None
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        """Whether the configuration carries a connectable broker."""
        return bool(self.host and self.port)


def parse_sda_broker_config(raw: Any) -> SdaBrokerConfig:
    """Pull host, port, cluster and ``authType`` out of the config response.

    The gateway wraps the payload in ``data``/``params`` and the SDA response
    repeats the CA shape (``mqttConnectionInfos[0]``), so both levels are
    unwrapped before reading. Field names follow the live E07 response
    (issue #2, 1-oct-2026).
    """
    payload: Any = raw
    if isinstance(payload, Mapping):
        for key in ("data", "params"):
            value = payload.get(key)
            if isinstance(value, Mapping) and value:
                payload = value
                break
    if not isinstance(payload, Mapping):
        return SdaBrokerConfig()
    infos = payload.get("mqttConnectionInfos")
    if isinstance(infos, list) and infos and isinstance(infos[0], Mapping):
        payload = {**payload, **infos[0]}
    port = payload.get("port") or payload.get("mqttPort")
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = None
    auth_type = payload.get("authType")
    try:
        auth_type = int(auth_type)
    except (TypeError, ValueError):
        auth_type = None
    return SdaBrokerConfig(
        host=payload.get("host") or payload.get("mqttHost"),
        port=port,
        cluster_name=payload.get("clusterName"),
        auth_type=auth_type,
        payload=dict(payload),
    )


def device_id_candidates(*sources: Any) -> tuple[str, ...]:
    """Collect unique ``deviceId`` strings from broker configs and function trees.

    The SDA CONNECT identity is the car's device DID, but the sources offer
    several candidates (CA connection config, function tree) and only the
    broker knows which one belongs to the MQTT device: the probe tried them in
    order and the SDK keeps the accepted one (issue #2, 15-oct-2026).
    """
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                if str(key).lower() == "deviceid" and isinstance(item, str):
                    if item and item not in found:
                        found.append(item)
                else:
                    walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    for source in sources:
        walk(source)
    return tuple(found)


def sda_session_topics(
    config: Any, device_id: str, car_id: Optional[str] = None
) -> tuple[str, ...]:
    """Return the topics an SDA broker session subscribes to.

    The broker delivers events as ``$vdp/<did>/<car_id>/server/event`` (live
    probe, 15-oct-2026), so the event filter uses the car id when it is known
    instead of the CA fallback that repeats the DID. The account's own publish
    topics are included so the session sees its own login exchange.
    """
    topics = resolve_mqtt_topics(config, device_id)
    did = topics.device_did or device_id
    subscriptions = list(topics.subscriptions)
    if car_id:
        repeated = EVENT_SUB_TOPIC_TEMPLATE % (did, did)
        event = EVENT_SUB_TOPIC_TEMPLATE % (did, car_id)
        subscriptions = [topic for topic in subscriptions if topic != repeated]
        if event not in subscriptions:
            subscriptions.append(event)
    for candidate in (
        topics.login_publish,
        topics.properties_publish,
        topics.properties_set_publish,
    ):
        if candidate and candidate not in subscriptions:
            subscriptions.append(candidate)
    return tuple(dict.fromkeys(subscriptions))


def parse_suback(first: int, body: bytes) -> tuple[Optional[int], list[int]]:
    """Parse an MQTT 5.0 SUBACK into ``(packet_id, reason_codes)``.

    The SUBACK carries MQTT 5 properties between the packet identifier and the
    reason codes. Reading the payload from ``body[2:]`` treats the properties
    length as the first reason code and shifts every topic, so the properties
    block must be skipped explicitly.
    """
    if first >> 4 != 9 or len(body) < 3:
        return None, []
    packet_id = int.from_bytes(body[:2], "big")
    try:
        properties_length, offset = read_variable_byte_integer(body, 2)
    except ValueError:
        return None, []
    offset += properties_length
    if offset > len(body):
        return None, []
    return packet_id, list(body[offset:])


def _b64decode(value: str) -> bytes:
    return base64.b64decode(value + "=" * ((4 - len(value) % 4) % 4))


def aes_cbc_decrypt(encrypted: str, secret_key: str, req_id: str) -> list[dict[str, Any]]:
    """Decrypt a service payload: AES-CBC + base64 + gzip + JSON list."""
    decryptor = Cipher(
        algorithms.AES(secret_key.encode()),
        modes.CBC(hashlib.md5(req_id.encode()).digest()),
    ).decryptor()
    padded = decryptor.update(_b64decode(encrypted)) + decryptor.finalize()
    unpadder = symmetric_padding.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()
    compressed = _b64decode(plaintext.decode().strip())
    try:
        inflated = gzip.decompress(compressed)
    except (EOFError, zlib.error, gzip.BadGzipFile) as err:
        # A truncated or corrupt gzip body raises EOFError, zlib.error or
        # BadGzipFile, not ValueError; readers that skip undecodable payloads
        # catch ValueError.
        raise ValueError(f"Corrupt gzip service payload: {err}") from err
    decoded = json.loads(inflated.decode())
    return decoded if isinstance(decoded, list) else []


def aes_cbc_encrypt(services: list[dict[str, Any]], secret_key: str, req_id: str) -> str:
    """Encrypt service payloads the way the app does: base64(gzip(JSON)) in AES-CBC."""
    compressed_b64 = base64.b64encode(
        gzip.compress(
            json.dumps(services, ensure_ascii=False, separators=(",", ":")).encode()
        )
    )
    padder = symmetric_padding.PKCS7(128).padder()
    padded = padder.update(compressed_b64) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(secret_key.encode()),
        modes.CBC(hashlib.md5(req_id.encode()).digest()),
    ).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


def secret_from_login_payload(payload: dict[str, Any]) -> Optional[str]:
    """Return the MQTT ``secretKey`` carried by a login response, if present."""
    for item in payload.get("rs") or []:
        if not isinstance(item, dict):
            continue
        for key in ("params", "data"):
            value = item.get(key)
            if isinstance(value, dict) and value.get("secretKey"):
                return str(value["secretKey"])
    return None


def iso_now() -> str:
    """Return the current UTC timestamp in the app's ISO format."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def new_request_id(device_id: str) -> str:
    """Build the per-request id used as the AES-CBC IV source."""
    return f"{device_id}_{datetime.now(UTC).timestamp() * 1_000_000:.0f}"


def basic_identifiers(
    *,
    ruid: Optional[str] = None,
    vin: Optional[str] = None,
    uid: Optional[str] = None,
    cid: Optional[str] = None,
    sc: Optional[str] = None,
    mc: Optional[str] = None,
) -> dict[str, Any]:
    """Build the ``b`` object of the app's ReqPayLoad, omitting unknown values."""
    candidates = {"vin": vin, "sc": sc, "mc": mc, "uid": uid, "cid": cid, "ruid": ruid}
    return {
        key: candidates[key]
        for key in BASIC_IDENTIFIER_KEYS
        if candidates[key] is not None
    }


def _filter_basic_info(basic_info: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    if not basic_info:
        return {}
    return {
        key: basic_info[key]
        for key in BASIC_IDENTIFIER_KEYS
        if basic_info.get(key) is not None
    }


def _set_optional_fields(
    payload: dict[str, Any],
    *,
    rt: Optional[str],
    ms: Optional[int],
    st: Optional[int],
    time_type: Optional[int],
) -> None:
    if rt is not None:
        payload["rt"] = rt
    if ms is not None:
        payload["ms"] = ms
    if st is not None:
        payload["st"] = st
    if time_type is not None:
        payload["timeType"] = time_type


def login_request_payload(
    login_did: str,
    req_id: str,
    basic_info: Optional[Mapping[str, Any]] = None,
    *,
    rt: Optional[str] = None,
    ms: Optional[int] = None,
    st: Optional[int] = None,
    time_type: Optional[int] = None,
) -> dict[str, Any]:
    """Build the MQTT ``loginout`` request that returns the ``secretKey``."""
    payload: dict[str, Any] = {
        "did": login_did,
        "r": req_id,
        "v": "v1.0.0",
        "mt": "loginout",
        "e": 0,
        "z": "unzip",
        "tf": 0,
        "dt": iso_now(),
        "sers": [
            {
                "service_code": "login",
                "params": {
                    "encryptEnable": 1,
                    "zipType": "gzip",
                    "ts": int(datetime.now(UTC).timestamp() * 1000),
                },
            }
        ],
        "b": _filter_basic_info(basic_info),
    }
    _set_optional_fields(payload, rt=rt, ms=ms, st=st, time_type=time_type)
    return payload


def logout_request_payload(
    login_did: str,
    req_id: str,
    basic_info: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Build the MQTT ``loginout`` request that releases an open session."""
    payload: dict[str, Any] = {
        "did": login_did,
        "r": req_id,
        "v": "v1.0.0",
        "mt": "loginout",
        "e": 0,
        "z": "unzip",
        "tf": 0,
        "dt": iso_now(),
        "sers": [
            {
                "service_code": "logout",
                "params": {
                    "deviceTimeStamp": int(datetime.now(UTC).timestamp() * 1000),
                },
            }
        ],
        "b": _filter_basic_info(basic_info),
    }
    return payload


def condition_request_services() -> list[dict[str, Any]]:
    """Return the plaintext services carried by a legacy condition request."""
    return [{"service_code": "car_condition", "params": {"fetchPropertyType": 0}}]


def condition_request_payload(
    device_did: str,
    login_did: str,
    secret_key: str,
    req_id: str,
    basic_info: Optional[Mapping[str, Any]] = None,
    *,
    rt: Optional[str] = "",
    ms: Optional[int] = None,
    st: Optional[int] = None,
    time_type: Optional[int] = None,
) -> dict[str, Any]:
    """Build the MQTT ``properties/get/req`` message that returns the condition."""
    services = condition_request_services()
    identifiers = dict(basic_info or {})
    identifiers.setdefault("ruid", login_did)
    payload: dict[str, Any] = {
        "did": device_did,
        "r": req_id,
        "v": "v1.0.0",
        "mt": "properties",
        "e": 1,
        "z": "gzip",
        "tf": 0,
        "dt": iso_now(),
        "b": _filter_basic_info(identifiers),
        "sers": aes_cbc_encrypt(services, secret_key, req_id),
    }
    _set_optional_fields(payload, rt=rt, ms=ms, st=st, time_type=time_type)
    return payload


def sda_condition_request_services(
    *,
    condition_query_type: int = 0,
    signal_list: Optional[list[str]] = None,
    service_code: str = SDA_CONDITION_SERVICE,
    command_code: str = SDA_CONDITION_COMMAND,
    strategy_code: Optional[str] = None,
    strategy_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return the plaintext services carried by an SDA condition request."""
    params: dict[str, Any] = {"ConditionQueryType": condition_query_type}
    if signal_list:
        params["SignalList"] = list(signal_list)
    service: dict[str, Any] = {
        "service_code": service_code,
        "command_code": command_code,
        "params": params,
    }
    if strategy_code:
        service["strategy_code"] = strategy_code
    if strategy_id:
        service["strategy_id"] = strategy_id
    return [service]


def sda_condition_request_payload(
    device_did: str,
    login_did: str,
    secret_key: str,
    req_id: str,
    basic_info: Optional[Mapping[str, Any]] = None,
    *,
    condition_query_type: int = 0,
    signal_list: Optional[list[str]] = None,
    service_code: str = SDA_CONDITION_SERVICE,
    command_code: str = SDA_CONDITION_COMMAND,
    strategy_code: Optional[str] = None,
    strategy_id: Optional[str] = None,
    rt: Optional[str] = "",
    ms: Optional[int] = None,
    st: Optional[int] = None,
    time_type: Optional[int] = None,
) -> dict[str, Any]:
    """Build the MQTT ``properties/get/req`` message with the SDA condition service.

    The 1.12.0 app builds the SDA request from the VOT service DTO
    (``CarConditionCmdConstant``): ``service_code`` ``CarCondition``,
    ``command_code`` ``Get_CarCondition`` and a ``params`` object with
    ``ConditionQueryType`` plus an optional ``SignalList``. When the function
    tree provides service/command/strategy values, they replace the defaults.
    """
    services = sda_condition_request_services(
        condition_query_type=condition_query_type,
        signal_list=signal_list,
        service_code=service_code,
        command_code=command_code,
        strategy_code=strategy_code,
        strategy_id=strategy_id,
    )
    identifiers = dict(basic_info or {})
    identifiers.setdefault("ruid", login_did)
    payload: dict[str, Any] = {
        "did": device_did,
        "r": req_id,
        "v": "v1.0.0",
        "mt": "properties",
        "e": 1,
        "z": "gzip",
        "tf": 0,
        "dt": iso_now(),
        "b": _filter_basic_info(identifiers),
        "sers": aes_cbc_encrypt(services, secret_key, req_id),
    }
    _set_optional_fields(payload, rt=rt, ms=ms, st=st, time_type=time_type)
    return payload


@dataclass(frozen=True)
class SdaSessionResult:
    """Outcome of one read-only SDA broker session.

    ``attempts`` records one entry per CONNECT identity tried; ``messages``
    keeps the events received during the window (topic, payload, ``qos`` and
    ``dup``) with QoS 1 already acknowledged; ``secret_key`` is the login
    ``secretKey`` when the broker sent it.
    """

    connected: bool = False
    device_id: Optional[str] = None
    connack_reason: Optional[int] = None
    attempts: tuple[dict[str, Any], ...] = ()
    subscriptions: tuple[dict[str, Any], ...] = ()
    messages: tuple[dict[str, Any], ...] = ()
    secret_key: Optional[str] = None


async def sda_broker_session(
    host: str,
    port: int,
    *,
    device_ids: Sequence[str],
    password: str,
    topics: Sequence[str] | Callable[[str], Sequence[str]] = (),
    seconds: float = 10.0,
    timeout: float = 20.0,
    keepalive: float = MQTT_DEFAULT_KEEPALIVE,
    ssl_context: Optional[ssl.SSLContext] = None,
    login: bool = False,
) -> SdaSessionResult:
    """Open a read-only session on the SDA broker with the app's identity.

    The app's ``authType 2`` session uses ``clientId`` = device DID,
    ``username`` = the same DID and ``password`` = the ``vot-auth`` token
    (issue #2, 15-oct-2026); the DIDs are tried in order and the accepted one is
    kept in the result. A DID whose connection fails, closes or is rejected
    leaves the next one to try. ``topics`` is a fixed list or a callable that
    receives the accepted DID, so the subscriptions follow the identity the
    broker accepted. The session subscribes to the event topics and
    acknowledges QoS 1 deliveries (without the ack the broker retransmits the
    whole burst), and never publishes a command: ``login`` only opts into the
    ``client/loginout`` exchange that opens the app's session. The caller owns
    the broker configuration, the token and the device DID resolution. The
    socket is closed on every exit path; a transport failure after the CONNACK
    propagates as ``OSError``, ``EOFError``, ``ValueError`` or
    ``asyncio.TimeoutError``.
    """
    candidates = tuple(dict.fromkeys(str(item) for item in device_ids if item))
    if not candidates:
        return SdaSessionResult()

    context = ssl_context or ssl.create_default_context()
    packets: Optional[MqttPacketReader] = None
    writer: Optional[asyncio.StreamWriter] = None
    accepted: Optional[str] = None
    reason: Optional[int] = None
    attempts: list[dict[str, Any]] = []

    for device_id in candidates:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    host, port, ssl=context, server_hostname=host
                ),
                timeout,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            attempts.append({"device_id": device_id, "error": type(exc).__name__})
            continue
        packets = MqttPacketReader(reader, writer)
        try:
            writer.write(
                build_connect_packet(
                    device_id, device_id, password, keepalive=keepalive
                )
            )
            await writer.drain()
            first, body = await packets.read(timeout)
            _session_present, reason = parse_connack(first, body)
        except (OSError, EOFError, asyncio.TimeoutError, ValueError) as exc:
            # EOFError covers IncompleteReadError: the broker closed the
            # connection instead of answering this identity.
            attempts.append({"device_id": device_id, "error": type(exc).__name__})
            packets.close()
            await _close_writer(writer, timeout)
            packets = writer = None
            continue
        except BaseException:
            packets.close()
            await _close_writer(writer, timeout)
            raise
        attempts.append({"device_id": device_id, "connack_reason": reason})
        if reason == 0:
            accepted = device_id
            break
        packets.close()
        await _close_writer(writer, timeout)
        packets = writer = None

    if accepted is None or packets is None or writer is None:
        return SdaSessionResult(
            connected=False,
            connack_reason=reason,
            attempts=tuple(attempts),
        )

    subscriptions: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    secret_key: Optional[str] = None
    try:
        session_topics = list(topics(accepted) if callable(topics) else topics)
        if session_topics:
            writer.write(build_subscribe_packet(1, session_topics))
            await writer.drain()
            first, body = await packets.read(timeout)
            _packet_id, reasons = parse_suback(first, body)
            subscriptions = [
                {"topic": topic, "reason": code}
                for topic, code in zip(session_topics, reasons)
            ]
        if login:
            writer.write(
                build_publish_packet(
                    LOGIN_PUB_TOPIC_TEMPLATE % accepted,
                    login_request_payload(
                        accepted,
                        new_request_id(accepted),
                        basic_info=basic_identifiers(ruid=accepted),
                    ),
                )
            )
            await writer.drain()
        packets.keepalive = keepalive / 2
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, seconds)
        while loop.time() < deadline:
            try:
                raw = await packets.read_publish(
                    min(5.0, max(0.1, deadline - loop.time()))
                )
            except asyncio.TimeoutError:
                continue
            except ValueError:
                continue
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                break
            if raw is None:
                continue
            try:
                payload = publish_json(raw)
            except ValueError:
                continue
            found = secret_from_login_payload(payload)
            if found and not secret_key:
                secret_key = found
            messages.append(
                {
                    "topic": raw.topic,
                    "payload": payload,
                    "qos": raw.qos,
                    "dup": raw.dup,
                }
            )
    finally:
        packets.close()
        await _close_writer(writer, timeout)

    return SdaSessionResult(
        connected=True,
        device_id=accepted,
        connack_reason=0,
        attempts=tuple(attempts),
        subscriptions=tuple(subscriptions),
        messages=tuple(messages),
        secret_key=secret_key,
    )


async def close_mqtt_writer(writer: Any, timeout: float) -> None:
    """Close a writer and wait for the peer at most ``timeout`` seconds.

    asyncio waits up to 30 seconds for a silent TLS peer to confirm the close.
    After ``timeout`` the transport is aborted instead. Writers without a
    transport (test fakes) are only closed.
    """
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=max(0.05, timeout))
    except asyncio.TimeoutError:
        abort_mqtt_writer(writer)
    except (ConnectionError, OSError, ssl.SSLError):
        pass


def abort_mqtt_writer(writer: Any) -> None:
    """Drop a connection at once, without waiting for the peer."""
    transport = getattr(writer, "transport", None)
    if transport is not None:
        transport.abort()
    else:
        writer.close()


async def _close_writer(writer: asyncio.StreamWriter, timeout: float = 20.0) -> None:
    """Send DISCONNECT and close a session writer, tolerating dead sockets."""
    try:
        writer.write(build_disconnect_packet())
        await asyncio.wait_for(writer.drain(), timeout=max(0.05, timeout))
    except (ConnectionError, OSError, ssl.SSLError, asyncio.TimeoutError):
        pass
    await close_mqtt_writer(writer, timeout)


# Vehicle wake service (live-verified 2026-09-30): TxWakeup / Cnr_ReWakeup on
# the properties/set/req topic makes the car publish a fresh report in ~20 s.
WAKE_SERVICE_CODE = "TxWakeup"
WAKE_COMMAND_CODE = "Cnr_ReWakeup"


def wake_request_services(req_id: str) -> list[dict[str, Any]]:
    """Return the plaintext services carried by a wake request."""
    return [
        {
            "service_code": WAKE_SERVICE_CODE,
            "command_code": WAKE_COMMAND_CODE,
            "service_req_id": req_id,
            "params": {},
        }
    ]


def wake_request_payload(
    device_did: str,
    login_did: str,
    secret_key: str,
    req_id: str,
    basic_info: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Build the MQTT ``properties/set/req`` message that wakes the vehicle."""
    services = wake_request_services(req_id)
    identifiers = dict(basic_info or {})
    identifiers.setdefault("ruid", login_did)
    return {
        "did": device_did,
        "r": req_id,
        "v": "v1.0.0",
        "mt": "properties",
        "e": 1,
        "z": "gzip",
        "tf": 0,
        "dt": iso_now(),
        "b": _filter_basic_info(identifiers),
        "sers": aes_cbc_encrypt(services, secret_key, req_id),
    }


def _as_float(value: Any) -> Optional[float]:
    """Return a finite float, or None for a missing or non-numeric value.

    ``NaN`` and ``Infinity`` parse as floats (``json.loads`` accepts both) but
    are never a measurement, so they are unknown instead of a sensor state.
    """
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_int(value: Any) -> Optional[int]:
    """Return an integer, or None for a missing or non-numeric value.

    Integers pass through exactly. Numeric strings such as ``"85"``, ``"85.0"``
    or ``"85.7"`` follow the same truncation as the float ``85.7``; a value that
    is not finite (``inf``, ``nan``) is unknown rather than an ``OverflowError``
    that would abort the whole coordinator refresh.
    """
    if value is None:
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    number = _as_float(value)
    return None if number is None else int(number)


def _steering_wheel_heater_state(value: Any) -> Optional[int]:
    """Map the MQTT steering-wheel enum to the REST 0/1 field.

    Confirmed on 2026-11-20 with the app and the physical wheel: ``2`` means
    on and ``1`` means off; ``0`` is also off. The old mapping treated any
    nonzero value as on, so the constant ``1`` reports made the Home Assistant
    switch flap while the heater was off.
    """
    parsed = _as_int(value)
    if parsed is None:
        return None
    return 1 if parsed >= 2 else 0


# The app reports 8191 in chargDeltMins when it has no remaining-time estimate.
CHARGE_TIME_SENTINEL = 8191

# S05 ChrgSts charging states (observed live on the reference car, 2026-10-15,
# moving the gun through every state): 0 not charging, 1 AC gun connected,
# 2 DC gun connected, 3 AC charging, 4 DC charging. State 5 was observed on
# 2026-10-25 with the AC wallbox disabled while the cable stayed connected:
# the car reported 5, zero current and no remaining-time estimate, so 5 means
# the charge stopped/finished and is not charging. State 8 was observed on the
# reference S05 BEV on 2026-11-18/19 with the charge schedule enabled
# (chargePlanList.isValid=1): the car stayed plugged with zero current and no
# remaining-time estimate before the 00:00 window and again after an
# interrupted session. With the plan disabled the same car reported state 1
# while plugged and idle, and state 3 when charging. State 8 therefore means
# "AC cable connected, waiting for the scheduled charge window" and is not
# charging. The raw AC gun field can lag by one report during an unplug; the
# state is authoritative for the gun like states 1 and 3. Any other value means
# the state is unknown and MUST NOT be translated into one.
CHARGE_STATE_NOT_CHARGING = 0
CHARGE_STATE_AC_CONNECTED = 1
CHARGE_STATE_DC_CONNECTED = 2
CHARGE_STATE_AC_CHARGING = 3
CHARGE_STATE_DC_CHARGING = 4
CHARGE_STATE_CHARGE_STOPPED = 5
CHARGE_STATE_WAITING_SCHEDULE = 8
CHARGE_STATES = (
    CHARGE_STATE_NOT_CHARGING,
    CHARGE_STATE_AC_CONNECTED,
    CHARGE_STATE_DC_CONNECTED,
    CHARGE_STATE_AC_CHARGING,
    CHARGE_STATE_DC_CHARGING,
    CHARGE_STATE_CHARGE_STOPPED,
    CHARGE_STATE_WAITING_SCHEDULE,
)
CHARGING_STATES = frozenset({CHARGE_STATE_AC_CHARGING, CHARGE_STATE_DC_CHARGING})
#: States that mean the AC gun is plugged in (charging or only connected).
AC_GUN_STATES = frozenset(
    {
        CHARGE_STATE_AC_CONNECTED,
        CHARGE_STATE_AC_CHARGING,
        CHARGE_STATE_WAITING_SCHEDULE,
    }
)
#: States that mean the DC gun is plugged in (charging or only connected).
DC_GUN_STATES = frozenset({CHARGE_STATE_DC_CONNECTED, CHARGE_STATE_DC_CHARGING})

# Charge codes of the S07 REST condition, from captures of an Australian S07.
# They are not the S05 ``ChrgSts`` states above: AC charging reports ``6`` with
# ``chargeConStatus=3``; a car that is not charging reports ``1`` with both
# connection fields at ``1``, even while switched on; and ``0`` (charge
# complete) is also sent after a drive with nothing plugged in. The live MQTT
# guns use ``0``/``1`` instead and are normalized to booleans.
S07_REST_CHARGE_COMPLETE = 0
S07_REST_NOT_CHARGING = 1
S07_REST_CHARGING = 6
S07_REST_GUN_DISCONNECTED = 1
S07_REST_GUN_CONNECTED = 3

# No S05 charging current can approach this: the reference car sent 2538 in
# BattDCChrgInCurr while parked after a DC session whose history showed real
# amperes (0 -> 60 -> 0 -> 2538), so a reading outside 0..MAX_CHARGE_CURRENT_A
# is a raw glitch and is dropped instead of published as amperes. The S05 BEV
# DC peak is about 425-480 A, so the bound leaves margin and still rejects 2538.
MAX_CHARGE_CURRENT_A = 600.0

# The S05 PHEV never charges above about 200 A. On 2026-11-13 a PHEV session
# published 400 A in BattDCChrgInCurr while the real current was about 17-18 A,
# so the PHEV gets a tighter ceiling: 250 A leaves 25 % margin over the real
# peak and still rejects the 400 A value. This bound MUST NOT be applied to the
# S05 BEV, whose real peak is above it.
MAX_PHEV_CHARGE_CURRENT_A = 250.0

# DC current the S05 publishes while its modules initialise: every wake of the
# live capture (2026-11-21) carried ``-400.0`` with no charging state, always
# about two seconds after a valid full snapshot. A real 400 A DC current only
# happens while DC charging (state 4), so the sentinel is dropped only when no
# charging state is recognised.
WAKE_DC_CURRENT_SENTINEL_A = 400.0

# Cabin target-temperature range the gateway accepts (18.0-32.0 °C). The car
# cannot hold a setpoint outside it, so an out-of-range sample is a module-init
# default: the same capture published ``17.5`` on every wake.
CABIN_TARGET_MIN_C = 18.0
CABIN_TARGET_MAX_C = 32.0

# S05 charge-connection aliases: the app's AC gun name plus the DC gun names the
# mapping still accepts (the app writes "dcDhargeGun..." with the typo).
S05_CHARGE_GUN_KEYS = (
    "acChargeGunConnectionState",
    "dcDhargeGunConnectionState",
    "dcChargeGunConnectionState",
)
# S05 DC-gun aliases (the AC gun key is not one of them).
S05_DC_GUN_KEYS = (
    "dcDhargeGunConnectionState",
    "dcChargeGunConnectionState",
)


def _as_charge_time(value: Any) -> Optional[int]:
    """Return remaining charge minutes, mapping the app sentinel to unknown."""
    minutes = _as_int(value)
    if minutes == CHARGE_TIME_SENTINEL:
        return None
    return minutes


def _remaining_charge_time(value: Any, state_value: Any) -> Optional[int]:
    """Return the S05 remaining charge time, dropping the wake-burst zero.

    ``8191`` is the app sentinel for "no estimate". ``0`` is only meaningful
    while the car is actively charging (states 3/4); a parked car reports a
    ``0.0`` module default when it wakes (live S05 BEV, 2026-11-21), which would
    otherwise reach Home Assistant as "0 min left".
    """
    minutes = _as_charge_time(value)
    if minutes != 0:
        return minutes
    state = _as_int(state_value)
    if state in CHARGING_STATES:
        return minutes
    logger.debug(
        "S05 chargDeltMins=0 dropped: no active charging state (ChrgSts=%r)",
        state_value,
    )
    return None


def _cabin_target_tenths(value: Any) -> Optional[float]:
    """Return the reported cabin target in tenths, or None when impossible.

    The API carries the target in tenths of a degree and the gateway accepts
    18.0-32.0 °C, so the car cannot hold a setpoint outside that range. An
    out-of-range sample is the HVAC module default the car publishes while it
    wakes (``17.5`` on the live S05 BEV, 2026-11-21) and must not reach the
    climate entity.
    """
    target = _as_float(value)
    if target is None or not CABIN_TARGET_MIN_C <= target <= CABIN_TARGET_MAX_C:
        if target is not None:
            logger.debug(
                "S05 airConditioningSetTemperature=%r dropped: outside %g-%g °C",
                value,
                CABIN_TARGET_MIN_C,
                CABIN_TARGET_MAX_C,
            )
        return None
    return target * 10


def _as_bool(value: Any) -> Optional[bool]:
    """Return a boolean for zero/non-zero values, ``None`` when absent."""
    number = _as_int(value)
    return None if number is None else number != 0


def _warning_light(value: Any, power_status: Optional[int]) -> Optional[bool]:
    """Return a dashboard light bit, unknown while the vehicle reports off.

    A sleeping car woken for a refresh reports the bits as ``1`` on a healthy
    vehicle (owner report 2026-10-17: ABS and brake after a wake), so they are
    only trusted while the payload says the vehicle is on. A payload without
    the power state keeps the reported bit.
    """
    if power_status == 0:
        return None
    return _as_bool(value)


#: S05 dashboard light bits: model field -> wire parameter. One mapping feeds
#: both the normalizer and the live-session reset below, so every mapped light
#: is covered when the accumulated power state becomes ready.
S05_DASHBOARD_LIGHT_KEYS: dict[str, str] = {
    "battery12v": "batt12VLightStatus",
    "tpms": "tpmsLightStatus",
    "abs": "absLightStatus",
    "airbag": "airBagLightStatus",
    "brakeFluid": "brakeFluidLightStatus",
    "brake": "brakeLightStatus",
    "eps": "epsLightStatus",
    "powerLimit": "powerLimitLightStatus",
    "powerSystem": "powerSystemLightStatus",
    "tractionBatteryLow": "bcuBattSocLightStatus",
    "coolantTemperature": "coolanTemperatureLightStatus",
}

#: Wire parameter that carries the S05 power state gating those bits.
S05_POWER_STATUS_KEY = "powerStatusFeedBack"


def drop_stale_s05_light_bits(
    accumulated: MutableMapping[str, Any], report: Mapping[str, Any]
) -> bool:
    """Drop accumulated dashboard bits that a ready report leaves behind.

    The live session re-parses the merged state of every partial report, so a
    dashboard bit can be compared with a power state that a later report
    supplied. When the report crosses the power gate from off/unknown to on, the
    bits it does not carry belong to the pre-ready state (the wake self-check)
    and must not be trusted. Returns whether a key was removed.

    See ``docs/investigations/brake-warning-false-positive-2026-11-21.md``.
    """
    incoming = _as_int(report.get(S05_POWER_STATUS_KEY))
    if incoming is None or incoming == 0:
        return False
    previous = _as_int(accumulated.get(S05_POWER_STATUS_KEY))
    if previous is not None and previous != 0:
        return False
    dropped = False
    for key in S05_DASHBOARD_LIGHT_KEYS.values():
        if key in report or key not in accumulated:
            continue
        del accumulated[key]
        dropped = True
    return dropped


# Dashboard lights that have a REST ``vehicleStatus`` subsystem register. The
# MQTT light bits (notably ``airBagLightStatus``) glitch to 1 on a healthy car,
# while the app paints these registers, which read 0 on a healthy car.
REST_SUBSYSTEM_WARNING_KEYS = {
    "airbag": "airBagSysStatus",
    "abs": "absAntiLockBrakingSysStatus",
    "eps": "powerSteeringSysStatus",
}


def rest_subsystem_warnings(
    status: Any, live_power_status: Optional[int] = None
) -> dict[str, Optional[bool]]:
    """Return the airbag, ABS and power steering lights from the REST registers.

    The registers read ``0`` on a healthy car; any other number is a fault
    (the polarity is the app's label and a fault has not been observed yet).
    Everything is unknown when the REST ``powerStatus`` is ``0`` (cached
    snapshot of a sleeping T-Box), when the live MQTT power state is not ``2``
    (ready): ``0`` is off, ``3`` is the transient seen at start (the airbag
    light showed a fault at that exact moment on the S05 2026-11-12) and the
    REST block can keep the last awake values after the car is already off.
    It is also unknown when the block is missing or a register is missing or
    not a number.
    """
    unknown: dict[str, Optional[bool]] = {
        field: None for field in REST_SUBSYSTEM_WARNING_KEYS
    }
    if live_power_status != 2:
        return unknown
    if not isinstance(status, dict) or _as_int(status.get("powerStatus")) == 0:
        return unknown
    result = dict(unknown)
    for warning_field, key in REST_SUBSYSTEM_WARNING_KEYS.items():
        value = _as_int(status.get(key))
        result[warning_field] = None if value is None else value != 0
    return result


def _first(params: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = params.get(key)
        if value is not None:
            return value
    return None


def _seat_level(value: Any) -> Optional[int]:
    """Return a seat heating or ventilation level, or None when it is unknown.

    The vehicle reports both functions 1:1 with the app's 0-3 levels. The
    value 6 is the sleep sentinel: the app shows the function off, so it maps
    to 0 (verified live on 2026-11-20 after turning seat ventilation off; the
    car went 1 → 6 and the app showed 0). Any other out-of-range value means
    the level is unknown, so callers can keep the last valid value.
    """
    parsed = _as_int(value)
    if parsed == 6:
        return 0
    if parsed is None or not 0 <= parsed <= 3:
        return None
    return parsed


def charge_state(value: Any) -> Optional[int]:
    """Return the S05 charging-state code, or None when the value is not one."""
    parsed = _as_int(value)
    return parsed if parsed in CHARGE_STATES else None


def charge_is_active(value: Any) -> Optional[bool]:
    """Return whether a charging state means the car is charging (None = unknown)."""
    state = charge_state(value)
    return None if state is None else state in CHARGING_STATES


def s07_rest_charge_is_active(value: Any) -> Optional[bool]:
    """Return whether an S07 REST ``chargeStatus`` means charging.

    Only the codes seen on real cars are decoded; any other value is unknown.
    """
    status = _as_int(value)
    if status == S07_REST_CHARGING:
        return True
    if status in (S07_REST_CHARGE_COMPLETE, S07_REST_NOT_CHARGING):
        return False
    return None


def s07_gun_connected(value: Any) -> Optional[bool]:
    """Return whether an S07 gun field means connected (None = unknown).

    Accepts the REST codes and the booleans the live normalizer already
    resolved from the ``0``/``1`` MQTT guns.
    """
    if isinstance(value, bool):
        return value
    code = _as_int(value)
    if code == S07_REST_GUN_CONNECTED:
        return True
    if code in (0, S07_REST_GUN_DISCONNECTED):
        return False
    return None


def clean_charge_current(value: Any, field: str = "chargeCurrent") -> Optional[float]:
    """Return a positive charging current in amperes, or None.

    A reading outside ``0..MAX_CHARGE_CURRENT_A`` is a raw glitch (the live car
    published 2538 while parked), so it is logged at debug level and dropped
    instead of being exposed as amperes. The SDA ``BcuBattI`` mapping uses this
    strict rule because that field is a signed battery current; the S05 and REST
    paths use :func:`clean_charge_current_magnitude`.
    """
    current = _as_float(value)
    if current is None:
        return None
    if not 0 <= current <= MAX_CHARGE_CURRENT_A:
        logger.debug(
            "S05 %s=%r dropped: outside 0-%g A",
            field,
            value,
            MAX_CHARGE_CURRENT_A,
        )
        return None
    return current


def clean_charge_current_magnitude(
    value: Any,
    field: str = "chargeCurrent",
    *,
    max_current: float = MAX_CHARGE_CURRENT_A,
) -> Optional[float]:
    """Return the magnitude of a believable charging current, or None.

    The car reports the current with the battery sign convention, so a negative
    value can be a real charging current (for example ``-60.5`` while DC
    charging). A reading is valid when its absolute value is within
    ``0..max_current`` and the public model exposes its magnitude. The caller
    passes a tighter ceiling for an S05 PHEV; the default is the global bound.
    A reading whose absolute value exceeds the bound is a raw glitch (the live
    car published 2538 while parked), so it is logged at debug level and
    dropped.
    """
    current = _as_float(value)
    if current is None:
        return None
    magnitude = abs(current)
    if magnitude > max_current:
        logger.debug(
            "Charge current %s=%r dropped: magnitude above %g A",
            field,
            value,
            max_current,
        )
        return None
    return magnitude


def charge_currents(
    ac_value: Any,
    dc_value: Any,
    state_value: Any,
    *,
    max_current: float = MAX_CHARGE_CURRENT_A,
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Return the (AC, DC, active) charging currents of one S05 report.

    The car keeps reporting the current of the charger it is not using and the
    flat mapping used to pick the AC field first, so a present AC ``0`` hid the
    real DC current. Both fields are resolved against ``ChrgSts``: the field of
    the active mode is the active current, the other one is zeroed when the car
    reported a value, and connected-without-charging (``1``, ``2``), stopped
    (``5``), waiting for the schedule (``8``) or unplugged (``0``) report ``0``
    instead of a stale value or the post-session sentinel. An unrecognized state
    keeps the sanitized readings, preferring a non-zero one. ``max_current`` is
    the model-specific plausibility ceiling; the S05 PHEV passes the tighter
    bound. With no recognized state a DC reading at or above
    :data:`WAKE_DC_CURRENT_SENTINEL_A` is the module-init sentinel and becomes
    unknown instead of a made-up current.
    """
    state = charge_state(state_value)
    ac_reported = _as_float(ac_value) is not None
    dc_reported = _as_float(dc_value) is not None
    ac = clean_charge_current_magnitude(
        ac_value, "BattACChrgInCurr", max_current=max_current
    )
    dc = clean_charge_current_magnitude(
        dc_value, "BattDCChrgInCurr", max_current=max_current
    )
    if state is None and dc is not None and dc >= WAKE_DC_CURRENT_SENTINEL_A:
        # The module-init burst reports -400.0 A with no charging state; a real
        # 400 A DC current only happens while DC charging (state 4), where the
        # state branch below decides the current.
        logger.debug(
            "S05 BattDCChrgInCurr=%r dropped: module-init sentinel without a "
            "charging state",
            dc_value,
        )
        dc = None

    if state == CHARGE_STATE_DC_CHARGING:
        return (0.0 if ac_reported else None), dc, dc
    if state == CHARGE_STATE_AC_CHARGING:
        return ac, (0.0 if dc_reported else None), ac
    if state is not None:
        return (
            0.0 if ac_reported else None,
            0.0 if dc_reported else None,
            0.0 if (ac_reported or dc_reported) else None,
        )

    active = ac if ac not in (None, 0) else dc
    if active is None and ac is not None:
        active = 0.0
    return ac, dc, active


def is_phev_model(model_code: Any) -> bool:
    """Return whether a wire model code identifies a plug-in hybrid.

    The S05 family carries ``BEV`` in the battery-electric model code
    (``SC6464AAKBEV``) and ``HEV`` in the plug-in hybrid code
    (``SC6460AAAA7HEV``). The check uses the normalized alphanumerics and
    rejects a code that also carries the ``BEV`` token, so a BEV is never
    treated as a PHEV.
    """
    text = "".join(
        character for character in str(model_code or "").upper() if character.isalnum()
    )
    return "HEV" in text and "BEV" not in text


def is_s05_model(model_code: Any) -> bool:
    """Return whether a wire model or series code identifies an S05.

    The S05 family uses the ``SC6460`` (PHEV) and ``SC6464`` (BEV) model codes
    and the ``C857`` series code. The check normalizes the alphanumerics so a
    series name (``S05``), a series code (``C857-EU``) or a model code with
    punctuation still matches. Other models (for example the E07 ``SC6501``)
    return false.
    """
    text = "".join(
        character for character in str(model_code or "").upper() if character.isalnum()
    )
    return "S05" in text or text.startswith("SC646") or "C857" in text


def is_s07_model(model_code: Any) -> bool:
    """Return whether a wire model or series code identifies an S07.

    The S07 family uses the ``C673`` series code (``C673-ASE``) and the
    ``SC6471`` model code (``SC6471EAHBEV``). The check normalizes the
    alphanumerics so a series name (``S07``), a series code with punctuation or
    a lower-case value still matches. ``SC6501`` is the E07 (``CD701-G2``), not
    an S07, and does not match.
    """
    text = "".join(
        character for character in str(model_code or "").upper() if character.isalnum()
    )
    return "S07" in text or text.startswith("SC6471") or "C673" in text


def _gun_code_connected(value: Any) -> Optional[bool]:
    """Return whether a raw gun connection code means connected (None = absent).

    The live S05 reports ``0`` when no gun is connected and ``1`` while the AC
    gun is connected (verified while AC charging at 25 A, 2026-10-25); higher
    codes also mean connected. An absent value stays unknown, so callers can
    tell it apart from a reported "not connected". State ``0`` never uses this
    fallback for an S05: the raw AC field can stay at ``1`` after the cable is
    removed.
    """
    code = _as_int(value)
    if code is None:
        return None
    return code != 0


def charge_gun_flags(
    state_value: Any,
    *,
    ac_gun_value: Any = None,
    dc_gun_value: Any = None,
    phev: bool = False,
) -> tuple[Optional[bool], Optional[bool], Optional[bool]]:
    """Return the (charger plugged, AC gun, DC gun) flags of one report.

    States ``1``-``4`` identify the gun (`2`/`4` DC, `1`/`3` AC) and are
    authoritative. State ``8`` is the AC schedule waiting state: the cable is
    connected and the AC gun is on, because the schedule only applies to AC and
    the car reports the state with the cable connected. State ``0`` (not
    charging) means no gun is connected for every S05 model: the raw AC field
    can stay at ``1`` while unplugged (the PHEV for hours on 2026-10-26, the BEV
    for at least 25 minutes while driving on 2026-10-30), so it MUST be ignored.
    State ``5`` (charge stopped) means a cable stayed connected: the raw DC
    field selects DC and the AC gun is assumed otherwise.

    An absent or unrecognized state falls back to the raw fields; in that
    fallback ``0`` means not connected and any other reported value means
    connected. For a PHEV (``phev=True``) an absent or unrecognized state keeps
    the AC gun unknown and reads only the DC field, because its AC field can be
    stale even when the state is not available.
    """
    state = charge_state(state_value)
    if state in AC_GUN_STATES | DC_GUN_STATES:
        return True, state in AC_GUN_STATES, state in DC_GUN_STATES

    if state == CHARGE_STATE_CHARGE_STOPPED:
        if _gun_code_connected(dc_gun_value):
            return True, False, True
        return True, True, False

    if state == CHARGE_STATE_NOT_CHARGING:
        return False, False, False

    dc_gun = _gun_code_connected(dc_gun_value)
    if phev:
        if dc_gun:
            return True, False, True
        return False, None, dc_gun

    ac_gun = _gun_code_connected(ac_gun_value)
    if ac_gun or dc_gun:
        plugged: Optional[bool] = True
    elif ac_gun is False or dc_gun is False:
        plugged = False
    else:
        plugged = None
    return plugged, ac_gun, dc_gun


def _to_millis(value: Any) -> int:
    """Return a timestamp in milliseconds; bad or absent input gives now.

    A non-finite number (``NaN``, ``Infinity``) counts as absent.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return int(datetime.now(UTC).timestamp() * 1000)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value:
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return int(datetime.now(UTC).timestamp() * 1000)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return int(parsed.timestamp() * 1000)
    return int(datetime.now(UTC).timestamp() * 1000)


def s05_report_timestamp(params: Mapping[str, Any]) -> Optional[int]:
    """Return the report timestamp in seconds, or ``None`` when it is absent.

    Unlike :func:`_to_millis`, an absent or unparseable timestamp stays
    ``None``: a partial delta without a timestamp must not look like the
    current time and defeat the stale-report filter. Numeric timestamps are
    milliseconds, matching :func:`normalize_s05_params`. A non-finite number
    (``NaN``, ``Infinity``) counts as absent.
    """
    latest = _first(params, "lastUpdatedTime", "lastUpdatedAt", "latestDate")
    if latest is None or latest == "":
        return None
    if isinstance(latest, float) and not math.isfinite(latest):
        return None
    if isinstance(latest, (int, float)):
        return int(latest) // 1000
    text = str(latest).strip()
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text) // 1000
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp())


def normalize_s05_params(
    params: dict[str, Any], *, model_code: Optional[str] = None
) -> dict[str, Any]:
    """Map S05 MQTT parameter names into the shared international condition shape.

    Values keep the REST units (tenths for temperatures and humidity) so
    ``parse_condition`` converts them exactly once. ``model_code`` is the wire
    model code from the MQTT envelope (``b.mc``) when available; it selects the
    PHEV fallback for an absent or unrecognized charging state. State ``0`` and
    state ``5`` apply to every S05 model, so the stale AC gun field cannot turn
    the cable on while unplugged. State ``8`` is the AC schedule waiting state:
    it resolves the cable and the AC gun as connected but reports no current.
    """
    latest = _first(params, "lastUpdatedTime", "lastUpdatedAt", "latestDate")
    charge_status = _as_int(params.get("ChrgSts"))
    phev = is_phev_model(model_code)
    ac_current, dc_current, active_current = charge_currents(
        _first(params, "BattACChrgInCurr", "battACChrgInCurr"),
        _first(params, "BattDCChrgInCurr", "battDCChrgInCurr"),
        charge_status,
        max_current=MAX_PHEV_CHARGE_CURRENT_A if phev else MAX_CHARGE_CURRENT_A,
    )
    charge_con_status, ac_gun, dc_gun = charge_gun_flags(
        charge_status,
        ac_gun_value=params.get("acChargeGunConnectionState"),
        dc_gun_value=_first(params, *S05_DC_GUN_KEYS),
        phev=phev,
    )
    power_status = _as_int(params.get(S05_POWER_STATUS_KEY))
    outside_temp = _as_float(
        _first(params, "outsideTemperature", "externalTemperature")
    )
    return {
        "lastUpdatedAt": _to_millis(latest),
        "vehicleStatus": {
            "soc": _as_int(_first(params, "soc", "socDsp", "remainPower")),
            "drvMileage": _as_int(
                _first(params, "remainedPowerMile", "totalResidualMileage")
            ),
            "totalMileage": _as_float(params.get("totalOdometer")),
            "engineSts": _as_int(params.get("engineStatus")),
            "connectStatus": 1,
            "powerStatus": power_status,
            "epbSts": _as_int(params.get("electronichandbrakeStatus")),
            # 2 = on, 1 = off (verified live 2026-11-20); see docs/intl-api.md.
            "steeringWheelHeater": _steering_wheel_heater_state(
                params.get("steeringWheelHeating")
            ),
        },
        "hvac": {
            "insideTemp": _as_float(params.get("vehicleTemperature")) * 10
            if _as_float(params.get("vehicleTemperature")) is not None
            else None,
            # The S05 reports this in Celsius like the inside temperature; the
            # shared condition keeps tenths, so ``parse_condition`` scales it.
            "outsideTemp": outside_temp * 10 if outside_temp is not None else None,
            # Raw tenths of a percent; ``parse_condition`` applies the scale.
            "insideHumidity": _as_float(params.get("innerHumidity")),
            "remoteTemp": _cabin_target_tenths(
                params.get("airConditioningSetTemperature")
            ),
            "acStatus": _as_int(params.get("airStatus")),
            "defrostStatus": _as_int(params.get("frontDefrostStatus")),
            "insideAirQualityLevel": _as_int(params.get("airPurifierStatus")),
            "fanLevel": _as_int(params.get("airConditioningHairRatings")),
        },
        "charge": {
            "chargeStatus": charge_status,
            "chargeConStatus": charge_con_status,
            "acChargeGunConnectStatus": ac_gun,
            "dcChargeGunConnectStatus": dc_gun,
            "acChargeCurrent": ac_current,
            "dcChargeCurrent": dc_current,
            "chargeCurrent": active_current,
            "remainChargeTime": _remaining_charge_time(
                params.get("chargDeltMins"), charge_status
            ),
        },
        "fuel": {
            "leftPercent": _as_int(params.get("remainingFuel")),
            "remainingRange": _as_int(params.get("remainedOilMile")),
            # Litres left in the tank: 27 with remainingFuel 53 % on the live
            # S05 PHEV (about 51 L tank, 2026-11-10/11 capture).
            "leftVolume": _as_float(params.get("fuelLeftover")),
        },
        "door": {
            "doors": [
                _as_int(params.get("driverDoor")),
                _as_int(params.get("passengerDoor")),
                _as_int(params.get("leftRearDoor")),
                _as_int(params.get("rightRearDoor")),
            ],
            "trunk": _as_int(params.get("trunk")),
            "hood": _as_int(_first(params, "hood", "hoodStatus")),
            "driverLock": _as_int(params.get("driverDoorLock")),
            "passengerLock": _as_int(params.get("passengerDoorLock")),
        },
        "window": {
            "windows": [
                _as_int(params.get("diverWindow")),
                _as_int(params.get("passengerWindow")),
                _as_int(params.get("leftRearWindow")),
                _as_int(params.get("rightRearWindow")),
            ]
        },
        "lamp": {
            "highBeam": _as_int(params.get("highBeam")),
            "lowBeam": _as_int(params.get("lowBeam")),
            "positionLamp": _as_int(params.get("positionLamp")),
            "frontFoglamp": _as_int(params.get("frontFoglamp")),
            "rearFoglamp": _as_int(params.get("rearFoglamp")),
            "leftTurn": _as_int(params.get("turnLndicatorLeft")),
            "rightTurn": _as_int(params.get("turnLndicatorRight")),
        },
        "warningLights": {
            field: _warning_light(params.get(key), power_status)
            for field, key in S05_DASHBOARD_LIGHT_KEYS.items()
        },
        "windowOpenings": {
            "frontLeft": _as_int(params.get("leftAnteriorWindowDegree")),
            "frontRight": _as_int(params.get("rightAnteriorWindowDegree")),
            "rearLeft": _as_int(params.get("leftRearWindowDegree")),
            "rearRight": _as_int(params.get("rightRearWindowDegree")),
        },
        "keyBatteryLow": _as_bool(params.get("keyLowPower")),
        "airRecirculation": _as_bool(params.get("airRecycleStatus")),
        "tire": {
            "leftFront": {
                "pressure": _as_float(params.get("lfTyrePressure")),
                "temperature": _as_float(params.get("leftFrontTireTemperature")),
                "alarm": _as_int(params.get("lfPressureWarning")),
            },
            "rightFront": {
                "pressure": _as_float(params.get("rfTyrePressure")),
                "temperature": _as_float(params.get("rightFrontTireTemperature")),
                "alarm": _as_int(params.get("rfPressureWarning")),
            },
            "leftBack": {
                "pressure": _as_float(params.get("lrTyrePressure")),
                "temperature": _as_float(params.get("leftRearTireTemperature")),
                "alarm": _as_int(params.get("lrPressureWarning")),
            },
            "rightBack": {
                "pressure": _as_float(params.get("rrTyrePressure")),
                "temperature": _as_float(params.get("rightRearTireTemperature")),
                "alarm": _as_int(params.get("rrPressureWarning")),
            },
        },
        "seat": {
            "leftFront": {
                "heatStatus": _seat_level(params.get("driverSeatHeatStatus")),
                "ventStatus": _seat_level(params.get("driverSeatAirStatus")),
            },
            "rightFront": {
                "heatStatus": _seat_level(params.get("passengerSeatHeatStatus")),
                "ventStatus": _seat_level(params.get("passengerSeatAirStatus")),
            },
            "leftBack": {
                "heatStatus": _seat_level(params.get("leftBackSeatHeatStatus")),
                "ventStatus": _seat_level(
                    params.get("leftBackSeatVentilateStatus")
                ),
            },
            "rightBack": {
                "heatStatus": _seat_level(params.get("rightBackSeatHeatStatus")),
                "ventStatus": _seat_level(
                    params.get("rightBackSeatVentilateStatus")
                ),
            },
        },
    }


# S07 plausibility bounds for the unverified ``vehicleSpeed`` unit. The first
# beta only publishes a speed inside a plausible km/h range; anything else stays
# unknown and raw.
S07_MIN_SPEED_KMH = 0.0
S07_MAX_SPEED_KMH = 300.0
# Per-field no-reading sentinels the S07 modules publish while the car is awake.
S07_NO_READING_VALUE = 3
S07_PM25_SENTINEL = 1023.0
#: An awake S07 reports every 30 seconds. After this long without a report the
#: car or the session stopped, and REST may know something newer.
S07_LIVE_STALE_SECONDS = 300.0
#: Signals a partial report must not repeat after such a gap: the car can be
#: unplugged, charged, driven or aired meanwhile. Body states are kept.
S07_VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        # Plug and charge
        "acChargeGunConnectionState",
        *S05_DC_GUN_KEYS,
        "obcChrgInpAcI",
        "remainChargeTime",
        "chargDeltMins",
        # Battery
        "soc",
        "socDsp",
        "remainPower",
        "remainedPowerMile",
        "totalResidualMileage",
        "totalVoltage",
        "totalCurrent",
        # Drive
        "carStatus",
        "vehicleSpeed",
        # Cabin
        "vehicleTemperature",
        "innerHumidity",
        "frontReqWindLevel",
        "airConditioningHairRatings",
        # Position
        "lat",
        "latitude",
        "lng",
        "lon",
        "longitude",
        "gpsTime",
    }
)


def _s07_speed(value: Any) -> Optional[float]:
    """Return an S07 speed inside the plausible km/h range, else unknown."""
    speed = _as_float(value)
    if speed is None or not S07_MIN_SPEED_KMH <= speed <= S07_MAX_SPEED_KMH:
        return None
    return speed


def _s07_pm25(value: Any) -> Optional[float]:
    """Return the cabin PM2.5, or None for the ``1023`` no-reading value."""
    reading = _as_float(value)
    if reading is None or reading >= S07_PM25_SENTINEL:
        return None
    return reading


def _s07_gun_state(value: Any) -> Optional[bool]:
    """Map an S07 gun ``0``/``1`` field; any other value is unknown."""
    code = _as_int(value)
    if code not in (0, 1):
        return None
    return code == 1


def _s07_car_status(value: Any) -> Optional[int]:
    """Return the S07 live vehicle status only for the verified codes."""
    status = _as_int(value)
    return status if status in (1, 2) else None


def _s07_warning_light(value: Any) -> Optional[bool]:
    """Return an S07 dashboard light bit; only ``1`` is lit and ``3`` is unknown."""
    code = _as_int(value)
    if code == 1:
        return True
    if code == 0:
        return False
    return None


def _s07_inside_temperature(value: Any) -> Optional[float]:
    """Return the S07 cabin temperature in tenths of a degree.

    The verified wire value is Celsius (22/27 = 220/270 tenths). A value that
    already looks like tenths is accepted as-is, so an app or cluster change
    cannot turn 22 °C into 220 °C.
    """
    temperature = _as_float(value)
    if temperature is None or temperature <= 0:
        return None
    if temperature <= 60:
        return temperature * 10
    if temperature <= 600:
        return temperature
    return None


def s07_relative_humidity(value: Any) -> Optional[float]:
    """Return the S07 cabin humidity in percent.

    The live ``innerHumidity`` and the REST ``insideHumidity`` use the same
    percent scale (22 = 22 %). Values above 100 are read as tenths of a
    percent, matching the reference implementation; zero and values that stay
    outside 0-100 are unknown.
    """
    humidity = _as_float(value)
    if humidity is None:
        return None
    if humidity > 100:
        humidity /= 10
    return humidity if 0 < humidity <= 100 else None


def _s07_charge_minutes(value: Any) -> Optional[int]:
    """Return remaining charge minutes; ``0`` and ``8191`` are no estimate."""
    minutes = _as_int(value)
    if minutes is None or minutes <= 0 or minutes >= CHARGE_TIME_SENTINEL:
        return None
    return minutes


def _s07_front_doors(
    doors: list[Any], drive_side: Optional[str]
) -> list[Any]:
    """Place the role-based S07 front doors in their positional slots.

    ``driverDoor``/``passengerDoor`` are roles while the shared model stores
    front-left/front-right positions. An RHD car has the driver on the right;
    an unknown side keeps the legacy driver-left arrangement.
    """
    if len(doors) < 2 or (drive_side or "").upper() != "RHD":
        return doors
    return [doors[1], doors[0], *doors[2:]]


def normalize_s07_params(
    params: dict[str, Any], drive_side: Optional[str] = None
) -> dict[str, Any]:
    """Map an S07 plain MQTT report into the shared condition shape.

    The S07 shares the S05 JSON envelope and most parameter groups, so the
    shared mapping provides doors, windows, lamps, tires, seats and climate.
    The S07-only rules are applied afterwards:

    - ``chargeSoc`` is the charge limit, not the state of charge; ``socDsp`` is
      preferred over ``soc`` when both are present.
    - ``obcChrgInpAcI`` is the AC charge current.
    - ``vehicleSpeed`` is only published inside a plausible km/h range.
    - ``carStatus`` is limited to the verified 1/2 codes and ``connectStatus``
      is the REST connected state.
    - ``frontReqWindLevel`` is the fan level; ``airConditioningHairRatings`` is
      not the fan speed.
    - ``vehicleTemperature`` maps to inside temperature (tenths) and
      ``innerHumidity`` to relative humidity (percent); both are verified.
    - ``totalCurrent``/``totalVoltage`` are the traction-pack current and
      voltage; power is derived by the integration.
    - ``environmentalTemp`` (155) stays raw and is never the outside
      temperature.
    - ``chargeStatus``/``batteryChargeStatus``/``dcStatus`` never replace the
      REST charging state; the coordinator keeps the last REST value and uses
      the live guns for an explicit charging override.
    - ``3`` is a per-signal no-reading marker for lamps, warning lights, trunk
      and the front locks; ``155``/``1023``/``8191`` are sentinels. A report is
      not a sleep flag: the values it does carry are still mapped. The raw lamp
      ``3`` stays in the normalized lamp group so ``parse_condition`` maps it to
      unknown instead of ``False``. Seat ``6`` keeps the shared S05 mapping to
      off.
    """
    normalized = normalize_s05_params(params, model_code=None)

    status = normalized["vehicleStatus"]
    status["soc"] = _as_int(_first(params, "socDsp", "soc", "remainPower"))
    status["speed"] = _s07_speed(params.get("vehicleSpeed"))
    status["status"] = _s07_car_status(params.get("carStatus"))
    status["connectStatus"] = _as_int(params.get("connectStatus"))

    hvac = normalized["hvac"]
    # Verified on an AU S07: vehicleTemperature 22/27 = 220/270 tenths and
    # innerHumidity 22 = 22 % relative humidity.
    hvac["insideTemp"] = _s07_inside_temperature(
        params.get("vehicleTemperature")
    )
    hvac["insideHumidity"] = None
    hvac["relativeHumidity"] = s07_relative_humidity(
        params.get("innerHumidity")
    )
    # environmentalTemp (155) is not the outside temperature.
    hvac["outsideTemp"] = None
    hvac["insidePm25"] = _s07_pm25(_first(params, "insidePm25", "pm25"))
    hvac["fanLevel"] = _as_int(params.get("frontReqWindLevel"))
    # ``airStatus``/``frontDefrostStatus`` read 1 in every report, even with the
    # climate off. They must not drive the climate or defrost state.
    hvac["acStatus"] = None
    hvac["defrostStatus"] = None

    charge = normalized["charge"]
    charge["chargeStatus"] = None
    charge["maxSocPercent"] = _as_int(params.get("chargeSoc"))
    # Only the AC input current is confirmed; the inherited S05 active current
    # comes from ``BattACChrgInCurr``/``BattDCChrgInCurr``, which the S07 signal
    # table does not verify.
    charge["chargeCurrent"] = None
    charge["acChargeCurrent"] = clean_charge_current_magnitude(
        params.get("obcChrgInpAcI"), "obcChrgInpAcI"
    )
    charge["dcChargeCurrent"] = None
    charge["liveBatteryVoltage"] = _as_float(params.get("totalVoltage"))
    charge["liveBatteryCurrent"] = _as_float(params.get("totalCurrent"))
    charge["remainChargeTime"] = _s07_charge_minutes(
        _first(params, "remainChargeTime", "chargDeltMins")
    )
    ac_gun = _s07_gun_state(params.get("acChargeGunConnectionState"))
    dc_gun = _s07_gun_state(_first(params, *S05_DC_GUN_KEYS))
    charge["acChargeGunConnectStatus"] = ac_gun
    charge["dcChargeGunConnectStatus"] = dc_gun
    charge["chargeConStatus"] = (
        bool(ac_gun or dc_gun) if ac_gun is not None or dc_gun is not None else None
    )

    door = normalized["door"]
    door["doors"] = _s07_front_doors(door.get("doors") or [], drive_side)
    if _as_int(params.get("trunk")) == S07_NO_READING_VALUE:
        door["trunk"] = None
    for key, lock_field in (
        ("driverDoorLock", "driverLock"),
        ("passengerDoorLock", "passengerLock"),
    ):
        if _as_int(params.get(key)) == S07_NO_READING_VALUE:
            door[lock_field] = None
    front_trunk = _as_int(params.get("energytrunk"))
    door["liveFrontTrunk"] = (
        None if front_trunk == S07_NO_READING_VALUE else front_trunk
    )

    warnings = {
        field: _s07_warning_light(params.get(key))
        for field, key in S05_DASHBOARD_LIGHT_KEYS.items()
    }
    normalized["warningLights"] = warnings

    return normalized


def normalize_condition_params(
    params: dict[str, Any],
    model_code: Optional[str],
    drive_side: Optional[str] = None,
) -> dict[str, Any]:
    """Normalize an MQTT report with the model-specific mapping.

    ``TLV``/S07 models use :func:`normalize_s07_params`; every other model
    keeps :func:`normalize_s05_params` and its PHEV charge rules.
    """
    if is_s07_model(model_code):
        return normalize_s07_params(params, drive_side)
    return normalize_s05_params(params, model_code=model_code)


# Every S05 parameter ``normalize_s05_params`` consumes, including the aliases
# it accepts. Diagnostics and the debug discovery log use this inventory to
# tell apart mapped fields from the ones the vehicle sends but nothing reads
# yet. Keep it in sync when the mapping grows (there is a test that compares it
# against the normalization source).
MAPPED_S05_KEYS: frozenset[str] = frozenset(
    {
        # Report time
        "lastUpdatedTime",
        "lastUpdatedAt",
        "latestDate",
        # Battery and range
        "soc",
        "socDsp",
        "remainPower",
        "remainedPowerMile",
        "totalResidualMileage",
        # Drivetrain and mileage
        "totalOdometer",
        "engineStatus",
        "powerStatusFeedBack",
        "electronichandbrakeStatus",
        # Climate
        "vehicleTemperature",
        "outsideTemperature",
        "externalTemperature",
        "innerHumidity",
        "airConditioningSetTemperature",
        "airStatus",
        "frontDefrostStatus",
        "airPurifierStatus",
        "airConditioningHairRatings",
        "steeringWheelHeating",
        # Charging
        "ChrgSts",
        "acChargeGunConnectionState",
        "dcDhargeGunConnectionState",
        "dcChargeGunConnectionState",
        "BattACChrgInCurr",
        "battACChrgInCurr",
        "BattDCChrgInCurr",
        "battDCChrgInCurr",
        "chargDeltMins",
        # Fuel (PHEV / range extender)
        "remainingFuel",
        "remainedOilMile",
        "fuelLeftover",
        # Doors, trunk and locks
        "driverDoor",
        "passengerDoor",
        "leftRearDoor",
        "rightRearDoor",
        "trunk",
        "hood",
        "hoodStatus",
        "driverDoorLock",
        "passengerDoorLock",
        # Windows
        "diverWindow",
        "passengerWindow",
        "leftRearWindow",
        "rightRearWindow",
        # Lamps
        "highBeam",
        "lowBeam",
        "positionLamp",
        "frontFoglamp",
        "rearFoglamp",
        "turnLndicatorLeft",
        "turnLndicatorRight",
        # Dashboard warning lights and key fob battery
        "batt12VLightStatus",
        "tpmsLightStatus",
        "absLightStatus",
        "airBagLightStatus",
        "brakeFluidLightStatus",
        "brakeLightStatus",
        "epsLightStatus",
        "powerLimitLightStatus",
        "powerSystemLightStatus",
        "bcuBattSocLightStatus",
        "coolanTemperatureLightStatus",
        "keyLowPower",
        # Air recirculation
        "airRecycleStatus",
        # Window opening degrees
        "leftAnteriorWindowDegree",
        "rightAnteriorWindowDegree",
        "leftRearWindowDegree",
        "rightRearWindowDegree",
        # Tires
        "lfTyrePressure",
        "leftFrontTireTemperature",
        "lfPressureWarning",
        "rfTyrePressure",
        "rightFrontTireTemperature",
        "rfPressureWarning",
        "lrTyrePressure",
        "leftRearTireTemperature",
        "lrPressureWarning",
        "rrTyrePressure",
        "rightRearTireTemperature",
        "rrPressureWarning",
        # Seats
        "driverSeatHeatStatus",
        "driverSeatAirStatus",
        "passengerSeatHeatStatus",
        "passengerSeatAirStatus",
        "leftBackSeatHeatStatus",
        "leftBackSeatVentilateStatus",
        "rightBackSeatHeatStatus",
        "rightBackSeatVentilateStatus",
    }
)


#: S05 keys the S07 normalizer deliberately leaves on REST or keeps raw. They
#: must not count as "mapped" in the S07 diagnostics.
S07_UNUSED_KEYS: frozenset[str] = frozenset(
    {
        "ChrgSts",
        "BattACChrgInCurr",
        "battACChrgInCurr",
        "BattDCChrgInCurr",
        "battDCChrgInCurr",
        "remainingFuel",
        "remainedOilMile",
        "fuelLeftover",
        "outsideTemperature",
        "externalTemperature",
        "airStatus",
        "frontDefrostStatus",
        "airPurifierStatus",
        "airConditioningHairRatings",
        "trunk",
    }
)

#: S07-specific keys consumed by ``normalize_s07_params`` or the live parser.
S07_EXTRA_MAPPED_KEYS: frozenset[str] = frozenset(
    {
        "carStatus",
        "connectStatus",
        "vehicleSpeed",
        "chargeSoc",
        "obcChrgInpAcI",
        "remainChargeTime",
        "totalVoltage",
        "totalCurrent",
        "frontReqWindLevel",
        "energytrunk",
        "insidePm25",
        "pm25",
        "lat",
        "lng",
    }
)

MAPPED_S07_KEYS: frozenset[str] = frozenset(
    (MAPPED_S05_KEYS - S07_UNUSED_KEYS) | S07_EXTRA_MAPPED_KEYS
)


def unmapped_s05_keys(params: dict[str, Any]) -> set[str]:
    """Return the S05 parameter keys that no model field consumes."""
    return set(params) - MAPPED_S05_KEYS


def unmapped_s07_keys(params: dict[str, Any]) -> set[str]:
    """Return the S07 parameter keys that no model field consumes."""
    return set(params) - MAPPED_S07_KEYS


#: Keys a parked S07 sends in its periodic keep-alive. Such a report is not
#: telemetry: it has no condition values and must not refresh the live state.
S07_KEEPALIVE_KEYS: frozenset[str] = frozenset(
    {"latestDate", "lastUpdatedTime", "lastUpdatedAt", "connectStatus"}
)


def is_s07_keepalive_report(params: Mapping[str, Any]) -> bool:
    """Return whether a report carries only the S07 keep-alive fields."""
    return bool(params) and set(params) <= S07_KEEPALIVE_KEYS


def _sda_value(params: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = params.get(key)
        if value is not None:
            return value
    return None


def _sda_status(value: Any, closed_value: int) -> int:
    """Map an SDA status signal to 1 (open/unlocked) or 0 (closed/locked)."""
    parsed = _as_int(value)
    if parsed is None:
        return 0
    return 0 if parsed == closed_value else 1


def _sda_lock(value: Any) -> Optional[int]:
    """Map an SDA lock signal to the REST convention (0 = locked).

    The E07 reports ``2`` while the car is locked (same convention as the
    ``2`` closed state), so only that value means locked; ``1`` is unlocked and
    missing values stay unknown.
    """
    parsed = _as_int(value)
    if parsed is None:
        return None
    return 0 if parsed == 2 else 1


def _sda_tenths(value: Any) -> Optional[float]:
    parsed = _as_float(value)
    return parsed * 10 if parsed is not None else None


def normalize_sda_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """Map the flat SDA condition signals into the shared nested condition shape.

    The SDA REST condition (``getCarConditionByCarId``) returns a flat object
    with SDA-specific names (for example ``BcuSocDisp``, ``VcuResiMilg``,
    ``CdcTotMilg``, ``DrvrDoorSts``). The mapping follows the values seen in
    the official app trace for an E07: status ``2`` means closed, lock ``2``
    means locked (``1`` is unlocked), window positions are percentages with
    ``0`` closed.
    Unmapped keys stay in the raw payload for diagnostics.
    """
    soc = _as_int(_sda_value(params, "VIUSocDisp"))
    if soc is None:
        raw_soc = _as_float(_sda_value(params, "BcuSocDisp"))
        soc = round(raw_soc) if raw_soc is not None else None

    ac_connected = _as_int(_sda_value(params, "AcChrgCnctrSts"))
    dc_connected = _as_int(_sda_value(params, "DcChrgCnctrSts"))
    connected = (
        1
        if (ac_connected not in (None, 0) or dc_connected not in (None, 0))
        else 0
    )
    # The SDA AC connector status follows its own rule (0 = not connected,
    # anything else = connected), the same one ``connected`` uses above.
    ac_gun_connected = (
        None if ac_connected is None else ac_connected != 0
    )

    return {
        "vehicleStatus": {
            "soc": soc,
            "drvMileage": _as_int(_sda_value(params, "VcuResiMilg")),
            "totalMileage": _as_float(_sda_value(params, "CdcTotMilg")),
            "speed": _as_float(_sda_value(params, "EspVehSpd")),
            "engineSts": _as_int(_sda_value(params, "VcuRdySts")),
            "powerStatus": _as_int(_sda_value(params, "BcmPwrStsFb")),
            "steeringWheelHeater": _as_int(_sda_value(params, "SteeringHeat")),
        },
        "charge": {
            "chargeStatus": _as_int(_sda_value(params, "BcuChrgSts")),
            "chargeConStatus": connected,
            "acChargeGunConnectStatus": ac_gun_connected,
            "dcChargeGunConnectStatus": dc_connected,
            "chargeCurrent": clean_charge_current(
                _sda_value(params, "BcuBattI"), "BcuBattI"
            ),
            "acChargeCurrent": clean_charge_current(
                _sda_value(params, "ObcChrgInpAcIL1"), "ObcChrgInpAcIL1"
            ),
            "dcChargeCurrent": clean_charge_current(
                _sda_value(params, "ObcChrgDcI"), "ObcChrgDcI"
            ),
            "remainChargeTime": _as_charge_time(
                _sda_value(params, "BcuChrgTiDisp")
            ),
            "maxSocPercent": _as_int(_sda_value(params, "TboxSocChrgTarSet")),
        },
        "door": {
            "doors": [
                _sda_status(_sda_value(params, "DrvrDoorSts"), 2),
                _sda_status(_sda_value(params, "PassDoorSts"), 2),
                _sda_status(_sda_value(params, "LeReDoorSts"), 2),
                _sda_status(_sda_value(params, "RiReDoorSts"), 2),
            ],
            "trunk": _sda_status(_sda_value(params, "ObjStTypePLGDoorSt"), 2),
            "hood": _sda_status(_sda_value(params, "FrtGateSts"), 2),
            "driverLock": _sda_lock(_sda_value(params, "DrvrDoorLockLogicSts")),
            "passengerLock": _sda_lock(
                _sda_value(params, "PassDoorLockLogicSts")
            ),
        },
        "window": {
            "windows": [
                _as_int(_sda_value(params, "DrvrWinPos")),
                _as_int(_sda_value(params, "PassWinPos")),
                _as_int(_sda_value(params, "LeReWinPos")),
                _as_int(_sda_value(params, "RiReWinPos")),
            ],
        },
        "hvac": {
            "insideTemp": _sda_tenths(_sda_value(params, "ITMSAcIntT")),
            "remoteTemp": _sda_tenths(_sda_value(params, "ITMSDrvrAutT")),
            "acStatus": _as_int(_sda_value(params, "ITMSACOnOff")),
            "insidePm25": _as_float(_sda_value(params, "ITMSPm25InCarDens")),
            "insideAirQualityLevel": _as_int(
                _sda_value(params, "ITMSAirQlyInCarLvl")
            ),
            "defrostStatus": _as_int(_sda_value(params, "ITMSFrntDefroster")),
        },
        "seat": {
            "leftFront": {
                "heatStatus": _as_int(_sda_value(params, "DrHeatGear")),
                "ventStatus": _as_int(_sda_value(params, "DrVentGear")),
            },
            "rightFront": {
                "heatStatus": _as_int(_sda_value(params, "PsgHeatGear")),
                "ventStatus": _as_int(_sda_value(params, "PsgVentGear")),
            },
            "leftBack": {
                "heatStatus": _as_int(_sda_value(params, "RearLeHeatGear")),
                "ventStatus": _as_int(_sda_value(params, "RearLeVentGear")),
            },
            "rightBack": {
                "heatStatus": _as_int(_sda_value(params, "RearRiHeatGear")),
                "ventStatus": _as_int(_sda_value(params, "RearRiVentGear")),
            },
        },
        "lamp": {
            "highBeam": max(
                _as_int(_sda_value(params, "HCM_LeHiBeSt")) or 0,
                _as_int(_sda_value(params, "HCM_RiHiBeSt")) or 0,
            ),
            "lowBeam": max(
                _as_int(_sda_value(params, "HCM_LeLoBeSt")) or 0,
                _as_int(_sda_value(params, "HCM_RiLoBeSt")) or 0,
            ),
        },
    }
