"""Send single ZCL frames to Zigbee2MQTT bulbs (unicast) or a Zigbee2MQTT group (multicast).

Frames go through Zigbee2MQTT's documented ``bridge/request/action`` API with
its built-in ``raw`` action, which hands the ZCL frame to zigbee-herdsman's
``sendRaw`` as is:

* unicast: the coordinator adapter waits for the bulb's own reply (the ZCL
  default response, or the read response), matched by Zigbee sequence number;
* group: one multicast frame, answered once the coordinator has accepted it.

Zigbee2MQTT then publishes the result on ``<base>/bridge/response/action``
with the request's ``transaction``: ``status: ok`` with the bulb's reply frame
(its ZCL status byte fails the frame like ZHA does), or ``status: error`` with
the reason (timeout, no route, adapter busy). That is the frame's
acknowledgement and round trip; nothing depends on Zigbee2MQTT's log output.

The raw action is addressed by network address and endpoint number, so both
come from the retained ``bridge/devices``, which Zigbee2MQTT republishes when
a device's network address changes.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from .engine import GROUP, Command
from .zigbee import (
    ATTR_COLOR_MODE,
    ATTR_COLOR_TEMP,
    ATTR_CURRENT_HUE,
    ATTR_CURRENT_SAT,
    ATTR_CURRENT_X,
    ATTR_CURRENT_Y,
    COLOR_XY,
    MOVE_TO_HUE_SAT,
    READ_TIMEOUT_S,
    SEND_TIMEOUT_S,
    Bulb,
    color_frame,
    color_record,
    group_color_format,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DEFAULT_BASE_TOPIC = "zigbee2mqtt"
DISCOVERY_WAIT_S = 1.5
RETAINED_WAIT_S = 2.0
# How long the coordinator adapter waits for the bulb's reply. Our own wait is
# longer by the MQTT round trips, so the adapter's verdict always arrives first.
ADAPTER_TIMEOUT_S = SEND_TIMEOUT_S - 0.5
# Requests unanswered in a row, with no answer ever seen, before warning that
# Zigbee2MQTT doesn't handle bridge/request/action at all.
UNANSWERED_WARN = 8

FRAME_GLOBAL, FRAME_SPECIFIC = 0, 1
CLIENT_TO_SERVER = 0
ZCL_READ_RSP, ZCL_DEFAULT_RSP = 0x01, 0x0B
ZCL_SUCCESS = 0x00

# Color cluster attributes the hand-back record needs.
_COLOR_ATTR_IDS = (ATTR_COLOR_MODE, ATTR_COLOR_TEMP, ATTR_CURRENT_X, ATTR_CURRENT_Y, ATTR_CURRENT_HUE, ATTR_CURRENT_SAT)
# ZCL data type -> value size in bytes, for the types those attributes use.
_TYPE_SIZES = {0x10: 1, 0x18: 1, 0x20: 1, 0x21: 2, 0x30: 1}


def _mqtt() -> Any:
    from homeassistant.components import mqtt  # noqa: PLC0415

    return mqtt


def reply_frame(data: Any) -> tuple[int, bytes]:
    """(ZCL command id, payload) of the bulb's reply in a raw action response."""
    raw = data.get("data") if isinstance(data, dict) else None
    if isinstance(raw, dict):  # a Node.js Buffer as JSON: {"type": "Buffer", "data": [..]}
        raw = raw.get("data")
    if not isinstance(raw, list) or len(raw) < 3:
        raise HomeAssistantError("Zigbee2MQTT returned no reply frame")
    frame = bytes(raw)
    header = 5 if frame[0] & 0x04 else 3  # frame control, [manufacturer code], sequence number, command id
    if len(frame) < header:
        raise HomeAssistantError("Zigbee2MQTT returned a truncated reply frame")
    return frame[header - 1], frame[header:]


def reply_status(data: Any) -> int:
    """The ZCL status a bulb answered a command with (its default response)."""
    command, payload = reply_frame(data)
    if command != ZCL_DEFAULT_RSP or len(payload) < 2:
        raise HomeAssistantError(f"Unexpected reply to a light command (ZCL command 0x{command:02x})")
    return payload[1]


def read_attributes(data: Any) -> dict[int, int]:
    """Attribute id -> value from a read response (attributes the bulb lacks are left out)."""
    command, payload = reply_frame(data)
    if command != ZCL_READ_RSP:
        raise HomeAssistantError(f"Unexpected reply to an attribute read (ZCL command 0x{command:02x})")
    values: dict[int, int] = {}
    pos = 0
    while pos + 3 <= len(payload):
        attr_id = int.from_bytes(payload[pos : pos + 2], "little")
        status = payload[pos + 2]
        pos += 3
        if status != ZCL_SUCCESS:
            continue
        if pos >= len(payload) or (size := _TYPE_SIZES.get(payload[pos])) is None:
            break  # a type these attributes don't use: stop rather than misread
        value = payload[pos + 1 : pos + 1 + size]
        if len(value) < size:
            break
        values[attr_id] = int.from_bytes(value, "little")
        pos += 1 + size
    return values


def endpoint_id(device: dict[str, Any], endpoint_name: str | None) -> int:
    """The endpoint number a light is on, from its bridge/devices entry.

    A named endpoint (e.g. "l1") is looked up by name; the device's default
    light is the lowest endpoint with the Color, else the Level Control cluster.
    """
    endpoints = device.get("endpoints") if isinstance(device.get("endpoints"), dict) else {}
    if endpoint_name is not None:
        if endpoint_name.isdigit():
            return int(endpoint_name)
        for key, endpoint in endpoints.items():
            if isinstance(endpoint, dict) and endpoint.get("name") == endpoint_name:
                return int(key)
        raise HomeAssistantError(f"{device.get('friendly_name')} has no endpoint '{endpoint_name}'")
    ids = sorted(int(k) for k in endpoints if str(k).isdigit())
    for cluster in ("lightingColorCtrl", "genLevelCtrl"):
        for ep in ids:
            inputs = ((endpoints[str(ep)] or {}).get("clusters") or {}).get("input") or []
            if cluster in inputs:
                return ep
    if not ids:
        raise HomeAssistantError(f"Zigbee2MQTT lists no endpoints for {device.get('friendly_name')}")
    return ids[0]


class Z2mBridge:
    """One Zigbee2MQTT instance (base topic): its devices, groups and raw requests."""

    def __init__(self, hass: HomeAssistant, base_topic: str) -> None:
        self.hass = hass
        self.base = base_topic
        self.online: bool | None = None
        self.devices: dict[str, dict[str, Any]] = {}  # ieee ("0x...") -> bridge/devices entry
        self.groups: dict[int, dict[str, Any]] = {}  # id -> bridge/groups entry
        self.answering: bool | None = None  # whether bridge/request/action answers; None until known
        self._prefix = f"mls-{random.randrange(1 << 32):08x}-"
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._unanswered = 0
        self._unsubs: list[Callable[[], None]] = []
        self.users = 0

    # ------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        if self._unsubs:
            return
        mqtt = _mqtt()
        if "mqtt" not in self.hass.config.components or not await mqtt.async_wait_for_mqtt_client(self.hass):
            raise HomeAssistantError("MQTT is not available")
        for suffix, handler in (
            ("bridge/state", self._on_state),
            ("bridge/devices", self._on_devices),
            ("bridge/groups", self._on_groups),
            ("bridge/response/action", self._on_response),
        ):
            self._unsubs.append(await mqtt.async_subscribe(self.hass, f"{self.base}/{suffix}", handler, qos=0))

    def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(HomeAssistantError("Zigbee2MQTT link stopped"))
        self._pending.clear()

    # ------------------------------------------------------------ bridge topics

    @staticmethod
    def _json(payload: Any) -> Any:
        try:
            return json.loads(payload)
        except TypeError, ValueError:
            return None

    @callback
    def _on_state(self, msg: Any) -> None:
        data = self._json(msg.payload)
        state = data.get("state") if isinstance(data, dict) else msg.payload
        self.online = state == "online"

    @callback
    def _on_devices(self, msg: Any) -> None:
        data = self._json(msg.payload)
        if isinstance(data, list):
            self.devices = {
                str(d["ieee_address"]).lower(): d for d in data if isinstance(d, dict) and "ieee_address" in d
            }

    @callback
    def _on_groups(self, msg: Any) -> None:
        data = self._json(msg.payload)
        if isinstance(data, list):
            self.groups = {int(g["id"]): g for g in data if isinstance(g, dict) and "id" in g}

    @callback
    def _on_response(self, msg: Any) -> None:
        data = self._json(msg.payload)
        if not isinstance(data, dict) or not isinstance(transaction := data.get("transaction"), str):
            return
        future = self._pending.get(transaction)
        if future is not None and not future.done():
            future.set_result(data)

    # ------------------------------------------------------------ names and addresses

    def device_name(self, ieee: str) -> str:
        device = self.devices.get(ieee.lower())
        return str(device.get("friendly_name")) if device and device.get("friendly_name") else ieee

    def group_name(self, group_id: int) -> str:
        group = self.groups.get(group_id)
        return str(group.get("friendly_name")) if group and group.get("friendly_name") else str(group_id)

    def address(self, ieee: str, endpoint_name: str | None) -> tuple[int, int]:
        """(network address, endpoint number) of a light, from bridge/devices."""
        device = self.devices.get(ieee.lower())
        if device is None or not isinstance(device.get("network_address"), int):
            raise HomeAssistantError(f"Zigbee2MQTT ({self.base}) doesn't list {ieee} (yet)")
        return device["network_address"], endpoint_id(device, endpoint_name)

    # ------------------------------------------------------------ requests

    async def async_raw(self, params: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        """Send one raw ZCL request and wait for Zigbee2MQTT's answer to it.

        Returns the response's ``data`` (the bulb's reply for a unicast).
        Raises when Zigbee2MQTT answers with an error, or doesn't answer in time.
        """
        if self.online is False:
            raise HomeAssistantError(f"Zigbee2MQTT ({self.base}) is offline")
        transaction = f"{self._prefix}{next(self._ids)}"
        future: asyncio.Future[dict[str, Any]] = self.hass.loop.create_future()
        self._pending[transaction] = future
        body = {"action": "raw", "params": params, "transaction": transaction}
        try:
            await _mqtt().async_publish(
                self.hass, f"{self.base}/bridge/request/action", json.dumps(body), qos=0, retain=False
            )
            try:
                async with asyncio.timeout(timeout_s):
                    response = await future
            except TimeoutError:
                self._not_answered()
                raise HomeAssistantError(f"No answer from Zigbee2MQTT ({self.base})") from None
        finally:
            self._pending.pop(transaction, None)
        self._unanswered = 0
        self.answering = True
        if response.get("status") != "ok":
            raise HomeAssistantError(str(response.get("error") or "Zigbee2MQTT reported an error"))
        data = response.get("data")
        return data if isinstance(data, dict) else {}

    def _not_answered(self) -> None:
        self._unanswered += 1
        if self._unanswered == UNANSWERED_WARN and not self.answering:
            self.answering = False
            _LOGGER.warning(
                "Zigbee2MQTT (%s) has not answered any light frame on bridge/response/action; "
                "Music Light Sync needs a Zigbee2MQTT version with the 'raw' action",
                self.base,
            )


# ---------------------------------------------------------------- output


_COMMAND_NAMES = {0x00: "moveToLevel", 0x06: "moveToHueAndSaturation", 0x07: "moveToColor", 0x0A: "moveToColorTemp"}
# ZHA (zigpy) parameter names -> zigbee-herdsman's.
_PARAM_NAMES = {
    "level": "level",
    "hue": "hue",
    "saturation": "saturation",
    "color_x": "colorx",
    "color_y": "colory",
    "color_temp_mireds": "colortemp",
    "transition_time": "transtime",
}


class Z2mOutput:
    """Turns engine commands into ZCL frames through Zigbee2MQTT and reports each frame's round trip."""

    def __init__(self, hass: HomeAssistant, bulbs: list[Bulb], group_id: int | None, bridge: Z2mBridge) -> None:
        self._hass = hass
        self.bulbs = bulbs
        self.group_id = group_id
        self.bridge = bridge
        self.group_format = group_color_format(bulbs) or COLOR_XY
        self._group_hue = all(b.is_hue for b in bulbs)

    def invalidate(self) -> None:
        """Nothing is cached (addresses are read from bridge/devices for every frame)."""

    def diagnostics(self) -> dict[str, Any]:
        return {
            "zigbee_stack": "zigbee2mqtt",
            "z2m_base_topic": self.bridge.base,
            "z2m_online": self.bridge.online,
            "z2m_acknowledged": self.bridge.answering,
        }

    def _destination(self, target: int) -> dict[str, Any]:
        """Where a raw frame goes: the group id, or the bulb's network address and endpoint."""
        if target == GROUP:
            assert self.group_id is not None
            return {"group_id": self.group_id}
        bulb = self.bulbs[target]
        network_address, endpoint = self.bridge.address(bulb.ieee, bulb.endpoint_name)
        return {"ieee_address": bulb.ieee, "network_address": network_address, "dst_endpoint": endpoint}

    def _frame(self, cmd: Command) -> tuple[str, str, dict[str, int]]:
        if cmd.level is not None:
            # No options: "moveToLevel" (not "...WithOnOff") never switches a bulb on.
            return "genLevelCtrl", "moveToLevel", {"level": cmd.level, "transtime": cmd.transition_ds}
        if cmd.target == GROUP:
            fmt, hue_gamut = self.group_format, self._group_hue
        else:
            bulb = self.bulbs[cmd.target]
            fmt, hue_gamut = bulb.color_format, bulb.is_hue
        command, params = color_frame(cmd.rgb, cmd.transition_ds, fmt, hue_gamut=hue_gamut)
        return "lightingColorCtrl", _COMMAND_NAMES[command], {_PARAM_NAMES[k]: v for k, v in params.items()}

    async def _async_command(self, target: int, cluster: str, command: str, params: dict[str, int]) -> float:
        raw = {
            **self._destination(target),
            "cluster_key": cluster,
            "zcl": {
                "frame_type": FRAME_SPECIFIC,
                "direction": CLIENT_TO_SERVER,
                "command_key": command,
                "payload": params,
            },
            "timeout": int(ADAPTER_TIMEOUT_S * 1000),
        }
        start = time.monotonic()
        data = await self.bridge.async_raw(raw, SEND_TIMEOUT_S)
        rtt = time.monotonic() - start
        # A multicast has no reply: Zigbee2MQTT answers once the coordinator has sent it.
        if target != GROUP and (status := reply_status(data)) != ZCL_SUCCESS:
            raise HomeAssistantError(f"Bulb answered with ZCL status {status}")
        return rtt

    async def async_send(self, cmd: Command) -> float:
        """Send one frame; return its round trip in seconds. Raises on failure."""
        if cmd.target == GROUP and self.group_id is None:
            raise HomeAssistantError("Group command without a Zigbee2MQTT group configured")
        cluster, command, params = self._frame(cmd)
        return await self._async_command(cmd.target, cluster, command, params)

    async def async_read_color(self, target: int) -> dict[str, Any] | None:
        """The color a bulb holds (also while off), in the hand-back record's format; None if unreadable."""
        try:
            raw = {
                **self._destination(target),
                "cluster_key": "lightingColorCtrl",
                "zcl": {
                    "frame_type": FRAME_GLOBAL,
                    "direction": CLIENT_TO_SERVER,
                    "command_key": "read",
                    "payload": [{"attrId": attr} for attr in _COLOR_ATTR_IDS],
                },
                "timeout": int(READ_TIMEOUT_S * 1000),
            }
            data = await self.bridge.async_raw(raw, READ_TIMEOUT_S + 0.5)
            return color_record(read_attributes(data))
        except Exception:  # noqa: BLE001 - bulb slow or unreachable: nothing to record
            return None

    async def async_set_color_while_off(self, target: int, color: dict[str, Any]) -> None:
        """Put a recorded color back on a bulb that is off, without switching it on (ZCL "execute if off")."""
        mode = color.get("mode")
        if mode == "color_temp":
            command, params = "moveToColorTemp", {"colortemp": int(color["mireds"])}
        elif mode == "xy":
            command, params = "moveToColor", {"colorx": int(color["x"]), "colory": int(color["y"])}
        elif mode == "hs":
            command, params = (
                _COMMAND_NAMES[MOVE_TO_HUE_SAT],
                {
                    "hue": int(color["hue"]),
                    "saturation": int(color["saturation"]),
                },
            )
        else:
            return
        params |= {"transtime": 0, "optionsMask": 1, "optionsOverride": 1}
        await self._async_command(target, "lightingColorCtrl", command, params)


# ---------------------------------------------------------------- discovery


async def async_find_base_topics(hass: HomeAssistant) -> list[str]:
    """Base topics of the Zigbee2MQTT instances on the broker (their retained bridge/state)."""
    if "mqtt" not in hass.config.components:
        return []
    mqtt = _mqtt()
    found: set[str] = set()

    @callback
    def _on_state(msg: Any) -> None:
        found.add(msg.topic.removesuffix("/bridge/state"))

    unsubs = []
    try:
        for pattern in ("+/bridge/state", "+/+/bridge/state"):
            unsubs.append(await mqtt.async_subscribe(hass, pattern, _on_state, qos=0))
        await asyncio.sleep(DISCOVERY_WAIT_S)
    except HomeAssistantError:
        return []
    finally:
        for unsub in unsubs:
            unsub()
    return sorted(found, key=len, reverse=True)


async def async_retained(hass: HomeAssistant, topic: str) -> Any:
    """The retained JSON payload of a topic, or None."""
    if "mqtt" not in hass.config.components:
        return None
    mqtt = _mqtt()
    future: asyncio.Future[Any] = hass.loop.create_future()

    @callback
    def _on_message(msg: Any) -> None:
        if not future.done():
            future.set_result(Z2mBridge._json(msg.payload))  # noqa: SLF001

    try:
        unsub = await mqtt.async_subscribe(hass, topic, _on_message, qos=0)
    except HomeAssistantError:
        return None
    try:
        async with asyncio.timeout(RETAINED_WAIT_S):
            return await future
    except TimeoutError:
        return None
    finally:
        unsub()


def group_options(groups: Any) -> list[tuple[int, str]]:
    """(id, label) for each Zigbee2MQTT group in a bridge/groups payload."""
    if not isinstance(groups, list):
        return []
    return sorted((int(g["id"]), f"{g.get('friendly_name', g['id'])} ({g['id']})") for g in groups if "id" in g)


def group_mismatch(groups: Any, group_id: int, bulbs: list[Bulb]) -> str | None:
    """Why a Zigbee2MQTT group is unsafe for these bulbs ("missing" / "members"), or None.

    Compared by device: a room's bulbs are one light endpoint each.
    """
    if not isinstance(groups, list):
        return None  # Zigbee2MQTT unreachable: cannot check, allow it
    group = next((g for g in groups if isinstance(g, dict) and int(g.get("id", -1)) == group_id), None)
    if group is None:
        return "missing"
    members = sorted(str(m.get("ieee_address", "")).lower() for m in group.get("members") or [])
    return None if members == sorted(b.ieee for b in bulbs) else "members"
