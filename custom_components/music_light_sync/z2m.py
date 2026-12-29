"""Send single ZCL frames to Zigbee2MQTT bulbs (unicast) or a Zigbee2MQTT group (multicast).

Zigbee2MQTT's ``/set`` topic has no response, so frames go through its built-in
generic converters, which every supported device has:

* ``zclcommand`` (unicast): the exact ZCL command ZHA would send, with
  ``check_status`` so a ZCL error status fails it, and ``logging`` so success
  is logged once the bulb's default response arrives;
* ``command`` (group): one multicast frame, logged once it has been sent;
* ``read``: Color cluster attributes, logged as a read result.

Each frame carries a unique id (``mls_id``) in its payload. Zigbee herdsman
only encodes the parameters the ZCL command defines, so the bulb never sees it,
but it appears in the "Invoked ..." success log and in the "... failed" error
log, both of which Zigbee2MQTT publishes on ``<base>/bridge/logging``. That is
the frame's acknowledgement and round trip.

The success log is an info message in the ``zhc:tz`` namespace, so Zigbee2MQTT
must log that namespace at info (``advanced.log_namespaced_levels``). When its
settings (``bridge/info``) say it doesn't, or are unknown and acknowledgements
never arrive, frames are sent unacknowledged and paced at a fixed rate instead.
When the settings say it does, a missing acknowledgement is a failed frame.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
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
MARK = "mls_id"
_MARK_RE = re.compile(rf'"{MARK}":(\d+)')
_FAILED_RE = re.compile(r"Publish '(?:set|get)' '(\w+)' to '(.*?)' failed: '(.*)'", re.DOTALL)
_READ_RESULT = "Read result of 'lightingColorCtrl': "

# Without acknowledgements a frame holds its in-flight slot this long, which
# paces the governor (6 slots -> at most ~17 frames/s) instead of the round trip.
UNCONFIRMED_HOLD_S = 0.35
# Frames timing out in a row, with no acknowledgement in between, before a
# bridge whose log settings are unknown is treated as not logging them.
SILENT_TIMEOUTS = 8
DISCOVERY_WAIT_S = 1.5
RETAINED_WAIT_S = 2.0

# Color cluster attribute names as zigbee-herdsman reports them.
_COLOR_ATTRS = {
    "colorMode": ATTR_COLOR_MODE,
    "colorTemperature": ATTR_COLOR_TEMP,
    "currentX": ATTR_CURRENT_X,
    "currentY": ATTR_CURRENT_Y,
    "currentHue": ATTR_CURRENT_HUE,
    "currentSaturation": ATTR_CURRENT_SAT,
}


def _mqtt() -> Any:
    from homeassistant.components import mqtt  # noqa: PLC0415

    return mqtt


def effective_level(config: dict[str, Any], namespace: str = "zhc:tz") -> str:
    """The log level Zigbee2MQTT applies to a namespace (namespaced levels fall back to their parent)."""
    advanced = config.get("advanced") or {}
    levels = advanced.get("log_namespaced_levels") or {}
    parts = namespace.split(":")
    while parts:
        if (level := levels.get(":".join(parts))) is not None:
            return str(level)
        parts.pop()
    return str(advanced.get("log_level", "info"))


@dataclass
class _Pending:
    future: asyncio.Future[None]
    target: str
    sent_s: float = field(default_factory=time.monotonic)


class Z2mBridge:
    """One Zigbee2MQTT instance (base topic): its devices, groups and command log."""

    def __init__(self, hass: HomeAssistant, base_topic: str) -> None:
        self.hass = hass
        self.base = base_topic
        self.online: bool | None = None
        self.devices: dict[str, dict[str, Any]] = {}  # ieee ("0x...") -> bridge/devices entry
        self.groups: dict[int, dict[str, Any]] = {}  # id -> bridge/groups entry
        self.logs_commands: bool | None = None  # from bridge/info; None until known
        self.silent = False  # acknowledgements stopped arriving although expected
        self._marks = itertools.count(random.randrange(1, 1 << 30))
        self._pending: dict[int, _Pending] = {}
        self._read: asyncio.Future[dict[str, Any]] | None = None
        self._read_lock = asyncio.Lock()
        self._silent_timeouts = 0
        self._ever_acknowledged = False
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
            ("bridge/info", self._on_info),
            ("bridge/devices", self._on_devices),
            ("bridge/groups", self._on_groups),
            ("bridge/logging", self._on_logging),
        ):
            self._unsubs.append(await mqtt.async_subscribe(self.hass, f"{self.base}/{suffix}", handler, qos=0))

    def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for pending in self._pending.values():
            if not pending.future.done():
                pending.future.set_exception(HomeAssistantError("Zigbee2MQTT link stopped"))
        self._pending.clear()

    @property
    def confirming(self) -> bool:
        """Whether frames are acknowledged (and so can be timed and failed)."""
        return self.logs_commands is not False and not self.silent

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
    def _on_info(self, msg: Any) -> None:
        data = self._json(msg.payload)
        if not isinstance(data, dict) or not isinstance(data.get("config"), dict):
            return
        level = effective_level(data["config"])
        logs = level in ("info", "debug")
        if logs != self.logs_commands:
            self.logs_commands = logs
            if not logs:
                _LOGGER.warning(
                    "Zigbee2MQTT (%s) logs 'zhc:tz' at %s, so light frames can't be acknowledged; "
                    "set advanced.log_namespaced_levels: {zhc:tz: info} for timing and backoff",
                    self.base,
                    level,
                )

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
    def _on_logging(self, msg: Any) -> None:
        data = self._json(msg.payload)
        if not isinstance(data, dict) or not isinstance(message := data.get("message"), str):
            return
        if _READ_RESULT in message and self._read is not None and not self._read.done():
            result = self._json(message.split(_READ_RESULT, 1)[1])
            if isinstance(result, dict):
                self._read.set_result(result)
            return
        failed = _FAILED_RE.search(message)
        if (match := _MARK_RE.search(message)) is not None:
            pending = self._pending.get(int(match[1]))
            if pending is None or pending.future.done():
                return
            if failed is not None or " failed (" in message:
                pending.future.set_exception(HomeAssistantError(message))
            elif "Invoked " in message:
                self._acknowledged()
                pending.future.set_result(None)
            return
        if failed is None:
            return
        key, target, error = failed.groups()
        if key == "read" and self._read is not None and not self._read.done():
            self._read.set_exception(HomeAssistantError(error))
            return
        # A failure without our id (e.g. an empty group has no converter): the oldest frame to that target.
        for pending in sorted(self._pending.values(), key=lambda p: p.sent_s):
            if pending.target == target and not pending.future.done():
                pending.future.set_exception(HomeAssistantError(error))
                return

    def _acknowledged(self) -> None:
        self._silent_timeouts = 0
        self._ever_acknowledged = True
        if self.silent:
            self.silent = False
            _LOGGER.info("Zigbee2MQTT (%s) acknowledges light frames again", self.base)

    def _timed_out(self) -> None:
        self._silent_timeouts += 1
        if self._silent_timeouts != SILENT_TIMEOUTS or self.silent:
            return
        if self.logs_commands:
            # Zigbee2MQTT says it logs them, so these are real failures (e.g. the bulbs
            # are off at the wall): keep failing them so they are rested, not flooded.
            if not self._ever_acknowledged:
                _LOGGER.warning(
                    "Zigbee2MQTT (%s) logs 'zhc:tz' at info but no light frame has been acknowledged; "
                    "its log format may have changed",
                    self.base,
                )
            return
        self.silent = True
        _LOGGER.warning(
            "Zigbee2MQTT (%s) is not acknowledging light frames; sending them unacknowledged at a fixed pace",
            self.base,
        )

    # ------------------------------------------------------------ names

    def device_name(self, ieee: str) -> str:
        device = self.devices.get(ieee.lower())
        return str(device.get("friendly_name")) if device and device.get("friendly_name") else ieee

    def group_name(self, group_id: int) -> str:
        group = self.groups.get(group_id)
        return str(group.get("friendly_name")) if group and group.get("friendly_name") else str(group_id)

    # ------------------------------------------------------------ requests

    async def async_request(self, topic: str, payload: dict[str, Any], mark: int, target: str) -> float | None:
        """Publish one marked frame and wait for its acknowledgement.

        Returns the round trip in seconds, or None when Zigbee2MQTT isn't
        acknowledging frames (then the frame has been held for a fixed time).
        Raises when Zigbee2MQTT reports the frame failed, or on timeout.
        """
        if self.online is False:
            raise HomeAssistantError(f"Zigbee2MQTT ({self.base}) is offline")
        future: asyncio.Future[None] = self.hass.loop.create_future()
        self._pending[mark] = _Pending(future, target)
        confirming = self.confirming
        start = time.monotonic()
        try:
            await _mqtt().async_publish(self.hass, f"{self.base}/{topic}", json.dumps(payload), qos=0, retain=False)
            try:
                async with asyncio.timeout(SEND_TIMEOUT_S if confirming else UNCONFIRMED_HOLD_S):
                    await future
            except TimeoutError:
                if not confirming:
                    return None
                self._timed_out()
                raise HomeAssistantError(f"No acknowledgement from Zigbee2MQTT for {target}") from None
            return time.monotonic() - start
        finally:
            self._pending.pop(mark, None)

    def next_mark(self) -> int:
        return next(self._marks)

    async def async_read(self, topic: str, payload: dict[str, Any]) -> dict[str, Any]:
        """One attribute read at a time: its result log names the cluster but not the device."""
        async with self._read_lock:
            self._read = self.hass.loop.create_future()
            try:
                await _mqtt().async_publish(self.hass, f"{self.base}/{topic}", json.dumps(payload), qos=0, retain=False)
                async with asyncio.timeout(READ_TIMEOUT_S):
                    return await self._read
            finally:
                self._read = None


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
        """Nothing is cached per frame."""

    def diagnostics(self) -> dict[str, Any]:
        return {
            "zigbee_stack": "zigbee2mqtt",
            "z2m_base_topic": self.bridge.base,
            "z2m_online": self.bridge.online,
            "z2m_acknowledged": self.bridge.confirming,
        }

    def _topic(self, target: int) -> tuple[str, str]:
        """MQTT topic (below the base) and the name Zigbee2MQTT logs for the target."""
        if target == GROUP:
            assert self.group_id is not None
            return f"{self.group_id}/set", self.bridge.group_name(self.group_id)
        bulb = self.bulbs[target]
        endpoint = f"/{bulb.endpoint_name}" if bulb.endpoint_name else ""
        # By IEEE address, so renaming the device in Zigbee2MQTT doesn't break the room.
        return f"{bulb.ieee}{endpoint}/set", self.bridge.device_name(bulb.ieee)

    def _frame(self, cmd: Command) -> tuple[str, str, dict[str, int]]:
        if cmd.level is not None:
            return "genLevelCtrl", "moveToLevel", {"level": cmd.level, "transtime": cmd.transition_ds}
        if cmd.target == GROUP:
            fmt, hue_gamut = self.group_format, self._group_hue
        else:
            bulb = self.bulbs[cmd.target]
            fmt, hue_gamut = bulb.color_format, bulb.is_hue
        command, params = color_frame(cmd.rgb, cmd.transition_ds, fmt, hue_gamut=hue_gamut)
        return "lightingColorCtrl", _COMMAND_NAMES[command], {_PARAM_NAMES[k]: v for k, v in params.items()}

    async def _async_command(self, target: int, cluster: str, command: str, params: dict[str, int]) -> float | None:
        topic, name = self._topic(target)
        mark = self.bridge.next_mark()
        params = {**params, MARK: mark}
        if target == GROUP:
            # The generic "zclcommand" converter is endpoint-only; "command" works on groups.
            body = {"command": {"cluster": cluster, "command": command, "payload": params}}
        else:
            body = {
                "zclcommand": {
                    "cluster": cluster,
                    "command": command,
                    "frametype": 1,  # cluster specific
                    "payload": params,
                    "log_payload": {MARK: mark},  # what the failure log shows instead of the payload
                    "check_status": True,
                    "logging": True,
                }
            }
        return await self.bridge.async_request(topic, body, mark, name)

    async def async_send(self, cmd: Command) -> float | None:
        """Send one frame; return its round trip in seconds (None if unacknowledged). Raises on failure."""
        if cmd.target == GROUP and self.group_id is None:
            raise HomeAssistantError("Group command without a Zigbee2MQTT group configured")
        cluster, command, params = self._frame(cmd)
        return await self._async_command(cmd.target, cluster, command, params)

    async def async_read_color(self, target: int) -> dict[str, Any] | None:
        """The color a bulb holds (also while off), in the hand-back record's format; None if unreadable."""
        if not self.bridge.confirming:
            return None
        topic, _name = self._topic(target)
        try:
            result = await self.bridge.async_read(
                topic, {"read": {"cluster": "lightingColorCtrl", "attributes": list(_COLOR_ATTRS)}}
            )
        except Exception:  # noqa: BLE001 - bulb slow or unreachable: nothing to record
            return None
        return color_record({_COLOR_ATTRS[k]: v for k, v in result.items() if k in _COLOR_ATTRS})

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
