"""Zigbee2MQTT: bulb resolution, frames over MQTT, acknowledgement from bridge/logging, and rooms."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_mqtt_message

from custom_components.music_light_sync import z2m
from custom_components.music_light_sync.const import (
    CONF_HOST,
    CONF_IDENTITY,
    CONF_LIGHTS,
    CONF_NAME,
    CONF_PORT,
    CONF_Z2M_BASE_TOPIC,
    CONF_ZHA_GROUP_ID,
    DOMAIN,
)
from custom_components.music_light_sync.engine import GROUP, Command
from custom_components.music_light_sync.sendspin_link import SendspinLink, new_identity_hex
from custom_components.music_light_sync.z2m import Z2mBridge, Z2mOutput, effective_level
from custom_components.music_light_sync.zigbee import (
    BulbResolveError,
    MixedZigbeeStacks,
    resolve_bulbs,
    rgb_to_zcl_xy,
)

IEEE = "0x0024d660ff19e8b7"
IEEE2 = "0x00a459bfffc74cff"


@pytest.fixture
def expected_lingering_timers() -> bool:
    """The mocked MQTT client keeps its periodic housekeeping timer (as in Home Assistant's own MQTT tests)."""
    return True


def _z2m_light(
    hass: HomeAssistant, object_id: str, ieee: str, area: str | None = None, unique_suffix: str = "zigbee2mqtt"
) -> str:
    """A Zigbee2MQTT color light as its Home Assistant discovery creates it."""
    owner = MockConfigEntry(domain="mqtt_owner")
    owner.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={("mqtt", f"zigbee2mqtt_{ieee}")},
        manufacturer="IKEA",
        model="KAJPLATS bulb, color/white spectrum (Matter)",
        model_id="KAJPLATS_CWS",
    )
    if area:
        dr.async_get(hass).async_update_device(device.id, area_id=area)
    entry = er.async_get(hass).async_get_or_create(
        "light", "mqtt", f"{ieee}_light_{unique_suffix}", suggested_object_id=object_id, device_id=device.id
    )
    hass.states.async_set(
        entry.entity_id,
        "on",
        {"supported_color_modes": ["color_temp", "xy"], "brightness": 100, "color_mode": "color_temp"},
    )
    return entry.entity_id


async def _publish(mqtt_mock: Any, count: int) -> tuple[str, dict[str, Any]]:
    """Wait for the count-th publish; its topic and JSON payload."""
    for _ in range(100):
        if mqtt_mock.async_publish.call_count >= count:
            break
        await asyncio.sleep(0)
    call = mqtt_mock.async_publish.call_args_list[count - 1]
    return call.args[0], json.loads(call.args[1])


def _log(hass: HomeAssistant, message: str, level: str = "info") -> None:
    async_fire_mqtt_message(
        hass, "zigbee2mqtt/bridge/logging", json.dumps({"level": level, "message": message, "namespace": "zhc:tz"})
    )


async def _bridge(hass: HomeAssistant) -> Z2mBridge:
    bridge = Z2mBridge(hass, "zigbee2mqtt")
    await bridge.async_start()
    async_fire_mqtt_message(
        hass,
        "zigbee2mqtt/bridge/devices",
        json.dumps([{"ieee_address": IEEE, "friendly_name": "attic/sputnik 1"}]),
    )
    async_fire_mqtt_message(
        hass,
        "zigbee2mqtt/bridge/groups",
        json.dumps([{"id": 7, "friendly_name": "attic", "members": [{"ieee_address": IEEE, "endpoint": 1}]}]),
    )
    return bridge


# ---------------------------------------------------------------- resolution


async def test_resolves_zigbee2mqtt_lights_by_ieee_endpoint_and_base_topic(hass: HomeAssistant) -> None:
    plain = _z2m_light(hass, "a", IEEE)
    with_endpoint = _z2m_light(hass, "b", IEEE2, unique_suffix="l1_zigbee2mqtt")
    other_base = _z2m_light(hass, "c", "0x00d44a85ff56824e", unique_suffix="z2m_attic")
    a, b = resolve_bulbs(hass, [plain, with_endpoint])
    assert (a.stack, a.ieee, a.endpoint_name, a.base_topic, a.model) == (
        "zigbee2mqtt",
        IEEE,
        None,
        "zigbee2mqtt",
        "KAJPLATS_CWS",
    )
    assert (b.ieee, b.endpoint_name) == (IEEE2, "l1")
    assert a.network == b.network == "zigbee2mqtt:zigbee2mqtt"
    # A base topic with an underscore is told apart from an endpoint by the known base topics.
    (c,) = resolve_bulbs(hass, [other_base], base_topics=["zigbee2mqtt", "z2m_attic"])
    assert (c.endpoint_name, c.base_topic) == (None, "z2m_attic")
    with pytest.raises(BulbResolveError, match="unknown base topic"):
        resolve_bulbs(hass, [other_base])


async def test_a_room_cannot_mix_zigbee_stacks(hass: HomeAssistant) -> None:
    z2m_light = _z2m_light(hass, "a", IEEE)
    zha = er.async_get(hass).async_get_or_create("light", "zha", "00:17:88:01:0b:00:00:01-11", suggested_object_id="z")
    hass.states.async_set(zha.entity_id, "on")
    with pytest.raises(MixedZigbeeStacks):
        resolve_bulbs(hass, [z2m_light, zha.entity_id])
    tasmota = er.async_get(hass).async_get_or_create("light", "mqtt", "tasmota_ABC_light", suggested_object_id="t")
    hass.states.async_set(tasmota.entity_id, "on")
    with pytest.raises(BulbResolveError, match="not a ZHA or Zigbee2MQTT light"):
        resolve_bulbs(hass, [tasmota.entity_id])


def test_effective_log_level_follows_namespace_parents() -> None:
    assert effective_level({"advanced": {"log_level": "warning"}}) == "warning"
    assert effective_level({"advanced": {"log_level": "warning", "log_namespaced_levels": {"zhc": "info"}}}) == "info"
    config = {"advanced": {"log_level": "info", "log_namespaced_levels": {"zhc": "info", "zhc:tz": "error"}}}
    assert effective_level(config) == "error"
    assert effective_level({}) == "info"  # Zigbee2MQTT's default


# ---------------------------------------------------------------- frames


async def test_unicast_frames_are_raw_zcl_and_acknowledged_by_their_id(hass: HomeAssistant, mqtt_mock: Any) -> None:
    bridge = await _bridge(hass)
    bulbs = resolve_bulbs(hass, [_z2m_light(hass, "a", IEEE)])
    out = Z2mOutput(hass, bulbs, None, bridge)

    task = asyncio.create_task(out.async_send(Command(0, 0, 200, None, 5, 3)))
    topic, body = await _publish(mqtt_mock, 1)
    assert topic == f"zigbee2mqtt/{IEEE}/set"  # by IEEE address: a rename in Zigbee2MQTT doesn't matter
    frame = body["zclcommand"]
    mark = frame["payload"]["mls_id"]
    assert frame["cluster"] == "genLevelCtrl" and frame["command"] == "moveToLevel"
    assert frame["payload"] == {"level": 200, "transtime": 5, "mls_id": mark}  # no options: never switches on
    assert frame["log_payload"] == {"mls_id": mark}
    assert frame["check_status"] is True and frame["logging"] is True
    _log(
        hass,
        f"Invoked ZCL command genLevelCtrl.moveToLevel with payload '{json.dumps(frame['payload'], separators=(',', ':'))}'",
    )
    assert await task >= 0  # the round trip

    task = asyncio.create_task(out.async_send(Command(0, 0, None, (255, 0, 0), 3, 1)))
    _topic, body = await _publish(mqtt_mock, 2)
    frame = body["zclcommand"]
    x, y = rgb_to_zcl_xy((255, 0, 0), hue_gamut=False)
    assert (frame["cluster"], frame["command"]) == ("lightingColorCtrl", "moveToColor")
    assert {k: frame["payload"][k] for k in ("colorx", "colory", "transtime")} == {
        "colorx": x,
        "colory": y,
        "transtime": 3,
    }
    # A ZCL error status (check_status) or a delivery failure: Zigbee2MQTT logs it with our id.
    _log(
        hass,
        f"Publish 'set' 'zclcommand' to 'attic/sputnik 1' failed: 'Error: ZCL command {IEEE}/1 "
        f'lightingColorCtrl.moveToColor({{"mls_id":{frame["payload"]["mls_id"]}}}, {{}}) failed (Delivery failed)\'',
        "error",
    )
    with pytest.raises(HomeAssistantError, match="Delivery failed"):
        await task
    bridge.stop()


async def test_group_frames_use_the_command_converter(hass: HomeAssistant, mqtt_mock: Any) -> None:
    bridge = await _bridge(hass)
    out = Z2mOutput(hass, resolve_bulbs(hass, [_z2m_light(hass, "a", IEEE)]), 7, bridge)
    task = asyncio.create_task(out.async_send(Command(0, GROUP, 254, None, 0, 5)))
    topic, body = await _publish(mqtt_mock, 1)
    assert topic == "zigbee2mqtt/7/set"
    payload = body["command"]["payload"]
    _log(hass, f"Invoked 'genLevelCtrl.moveToLevel' with payload '{json.dumps(payload, separators=(',', ':'))}'")
    assert await task >= 0
    # An empty group has no converters, so its failure carries no id: it fails the group's oldest frame.
    task = asyncio.create_task(out.async_send(Command(0, GROUP, 100, None, 0, 5)))
    await _publish(mqtt_mock, 2)
    _log(hass, "Publish 'set' 'command' to 'attic' failed: 'Error: no converter'", "error")
    with pytest.raises(HomeAssistantError, match="no converter"):
        await task
    bridge.stop()


async def test_without_acknowledgements_frames_are_paced_not_failed(hass: HomeAssistant, mqtt_mock: Any) -> None:
    bridge = await _bridge(hass)
    async_fire_mqtt_message(
        hass, "zigbee2mqtt/bridge/info", json.dumps({"config": {"advanced": {"log_level": "warning"}}})
    )
    assert bridge.logs_commands is False and not bridge.confirming
    out = Z2mOutput(hass, resolve_bulbs(hass, [_z2m_light(hass, "a", IEEE)]), None, bridge)
    with patch.object(z2m, "UNCONFIRMED_HOLD_S", 0.01):
        assert await out.async_send(Command(0, 0, 200, None, 5, 3)) is None
        assert await out.async_read_color(0) is None  # read results aren't logged either
    assert out.diagnostics()["z2m_acknowledged"] is False
    bridge.stop()


async def test_acknowledgements_that_stop_switch_to_pacing_and_back(hass: HomeAssistant, mqtt_mock: Any) -> None:
    bridge = await _bridge(hass)
    out = Z2mOutput(hass, resolve_bulbs(hass, [_z2m_light(hass, "a", IEEE)]), None, bridge)
    with patch.object(z2m, "SEND_TIMEOUT_S", 0.01), patch.object(z2m, "UNCONFIRMED_HOLD_S", 0.2):
        for _ in range(z2m.SILENT_TIMEOUTS):
            with pytest.raises(HomeAssistantError, match="No acknowledgement"):
                await out.async_send(Command(0, 0, 200, None, 5, 3))
        assert bridge.silent and not bridge.confirming
        task = asyncio.create_task(out.async_send(Command(0, 0, 100, None, 5, 3)))
        _topic, body = await _publish(mqtt_mock, z2m.SILENT_TIMEOUTS + 1)
        _log(hass, f"Invoked ZCL command x with payload '{{\"mls_id\":{body['zclcommand']['payload']['mls_id']}}}'")
        assert await task is not None  # acknowledged again: timed, and the bridge is trusted again
    assert bridge.confirming
    bridge.stop()


async def test_with_logging_confirmed_unanswered_frames_stay_failures(hass: HomeAssistant, mqtt_mock: Any) -> None:
    """Bulbs off at the wall must keep failing (to be rested), not be flooded unacknowledged."""
    bridge = await _bridge(hass)
    config = {"advanced": {"log_level": "warning", "log_namespaced_levels": {"zhc:tz": "info"}}}
    async_fire_mqtt_message(hass, "zigbee2mqtt/bridge/info", json.dumps({"config": config}))
    out = Z2mOutput(hass, resolve_bulbs(hass, [_z2m_light(hass, "a", IEEE)]), None, bridge)
    with patch.object(z2m, "SEND_TIMEOUT_S", 0.01):
        for _ in range(z2m.SILENT_TIMEOUTS + 2):
            with pytest.raises(HomeAssistantError, match="No acknowledgement"):
                await out.async_send(Command(0, 0, 200, None, 5, 3))
    assert bridge.confirming
    bridge.stop()


async def test_offline_bridge_fails_frames_at_once(hass: HomeAssistant, mqtt_mock: Any) -> None:
    bridge = await _bridge(hass)
    async_fire_mqtt_message(hass, "zigbee2mqtt/bridge/state", json.dumps({"state": "offline"}))
    out = Z2mOutput(hass, resolve_bulbs(hass, [_z2m_light(hass, "a", IEEE)]), None, bridge)
    with pytest.raises(HomeAssistantError, match="offline"):
        await out.async_send(Command(0, 0, 200, None, 5, 3))
    assert mqtt_mock.async_publish.call_count == 0
    bridge.stop()


async def test_off_bulb_color_is_read_and_put_back_without_switching_it_on(hass: HomeAssistant, mqtt_mock: Any) -> None:
    bridge = await _bridge(hass)
    out = Z2mOutput(hass, resolve_bulbs(hass, [_z2m_light(hass, "a", IEEE)]), None, bridge)

    task = asyncio.create_task(out.async_read_color(0))
    _topic, body = await _publish(mqtt_mock, 1)
    assert body == {
        "read": {
            "cluster": "lightingColorCtrl",
            "attributes": ["colorMode", "colorTemperature", "currentX", "currentY", "currentHue", "currentSaturation"],
        }
    }
    _log(hass, 'Read result of \'lightingColorCtrl\': {"colorMode":2,"colorTemperature":370,"currentX":1}')
    assert await task == {"mode": "color_temp", "mireds": 370}

    task = asyncio.create_task(out.async_set_color_while_off(0, {"mode": "color_temp", "mireds": 370}))
    _topic, body = await _publish(mqtt_mock, 2)
    frame = body["zclcommand"]
    assert frame["command"] == "moveToColorTemp"
    assert {k: v for k, v in frame["payload"].items() if k != "mls_id"} == {
        "colortemp": 370,
        "transtime": 0,
        "optionsMask": 1,  # ZCL "execute if off", per frame: nothing on the bulb changes for good
        "optionsOverride": 1,
    }
    _log(hass, f"Invoked ZCL command x with payload '{{\"mls_id\":{frame['payload']['mls_id']}}}'")
    await task
    bridge.stop()


async def test_base_topics_are_found_from_bridge_state(hass: HomeAssistant, mqtt_mock: Any) -> None:
    with patch.object(z2m, "DISCOVERY_WAIT_S", 0.05):
        task = asyncio.create_task(z2m.async_find_base_topics(hass))
        for _ in range(20):
            await asyncio.sleep(0)
        async_fire_mqtt_message(hass, "zigbee2mqtt/bridge/state", '{"state":"online"}')
        async_fire_mqtt_message(hass, "home/z2m_attic/bridge/state", '{"state":"online"}')
        assert await task == ["home/z2m_attic", "zigbee2mqtt"]


# ---------------------------------------------------------------- rooms


def test_group_must_hold_exactly_the_rooms_bulbs() -> None:
    from custom_components.music_light_sync.zigbee import Bulb  # noqa: PLC0415

    bulbs = [Bulb("light.a", IEEE, 0, stack="zigbee2mqtt", base_topic="zigbee2mqtt")]
    groups = [
        {"id": 7, "members": [{"ieee_address": IEEE, "endpoint": 1}]},
        {"id": 8, "members": [{"ieee_address": IEEE, "endpoint": 1}, {"ieee_address": IEEE2, "endpoint": 1}]},
    ]
    assert z2m.group_mismatch(groups, 7, bulbs) is None
    assert z2m.group_mismatch(groups, 8, bulbs) == "members"
    assert z2m.group_mismatch(groups, 9, bulbs) == "missing"
    assert z2m.group_mismatch(None, 9, bulbs) is None  # Zigbee2MQTT unreachable: can't check


@pytest.fixture
def _no_network():
    with (
        patch.object(SendspinLink, "async_start", AsyncMock()),
        patch.object(SendspinLink, "async_stop", AsyncMock()),
    ):
        yield


@pytest.mark.usefixtures("_no_network")
async def test_zigbee2mqtt_room_has_its_own_budget_and_output(hass: HomeAssistant, mqtt_mock: Any) -> None:
    from custom_components.music_light_sync.hub import async_get_hub  # noqa: PLC0415

    zha = er.async_get(hass).async_get_or_create("light", "zha", "00:17:88:01:0b:00:00:01-11", suggested_object_id="z")
    hass.states.async_set(zha.entity_id, "on", {"brightness": 100})
    rooms = []
    for name, lights in (("Kitchen", [zha.entity_id]), ("Attic", [_z2m_light(hass, "a", IEEE)])):
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "127.0.0.1",
                CONF_PORT: 1,
                CONF_NAME: name,
                CONF_LIGHTS: lights,
                CONF_IDENTITY: new_identity_hex(),
                **({CONF_Z2M_BASE_TOPIC: "zigbee2mqtt"} if name == "Attic" else {}),
            },
        )
        entry.add_to_hass(hass)
        rooms.append(entry)
    assert await hass.config_entries.async_setup(rooms[0].entry_id)
    await hass.async_block_till_done()
    kitchen, attic = (e.runtime_data for e in rooms)
    assert isinstance(attic.output, Z2mOutput) and attic.network == "zigbee2mqtt:zigbee2mqtt"
    assert kitchen.governor.airtime is async_get_hub(hass).airtime  # ZHA
    assert attic.governor.airtime is not kitchen.governor.airtime  # another coordinator, its own budget
    assert attic.status_attributes()["zigbee_stack"] == "zigbee2mqtt"
    assert kitchen.status_attributes()["zigbee_stack"] == "zha"
    assert await hass.config_entries.async_unload(rooms[1].entry_id)
    assert not async_get_hub(hass).z2m  # no Zigbee2MQTT room left: its link is closed
    assert await hass.config_entries.async_unload(rooms[0].entry_id)


async def test_config_flow_finds_zigbee2mqtt_lights_and_records_the_instance(
    hass: HomeAssistant, mqtt_mock: Any
) -> None:
    attic = ar.async_get(hass).async_create("Attic")
    lights = [_z2m_light(hass, f"s{i}", f"0x0024d660ff19e8b{i}", attic.id) for i in range(3)]
    with patch("custom_components.music_light_sync.config_flow._can_connect", return_value=True):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"area": attic.id, CONF_HOST: "192.168.1.2", CONF_PORT: 8927}
        )
    assert result["step_id"] == "room"
    suggested = {
        str(k): k.description["suggested_value"]
        for k in result["data_schema"].schema
        if isinstance(k.description, dict) and "suggested_value" in k.description
    }
    assert suggested[CONF_LIGHTS] == sorted(lights)
    with patch(
        "custom_components.music_light_sync.config_flow.async_find_base_topics",
        AsyncMock(return_value=["zigbee2mqtt"]),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_NAME: "Music Sync - Attic", CONF_LIGHTS: lights}
        )
    assert result["step_id"] == "unsupported"  # KAJPLATS isn't one of the tested bulbs
    with patch("custom_components.music_light_sync.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_Z2M_BASE_TOPIC] == "zigbee2mqtt"


async def test_config_flow_refuses_a_mixed_room(hass: HomeAssistant, mqtt_mock: Any) -> None:
    attic = ar.async_get(hass).async_create("Attic")
    lights = [_z2m_light(hass, "s1", IEEE, attic.id)]
    zha = er.async_get(hass).async_get_or_create("light", "zha", "00:17:88:01:0b:00:00:01-11", suggested_object_id="z")
    hass.states.async_set(zha.entity_id, "on")
    with patch("custom_components.music_light_sync.config_flow._can_connect", return_value=True):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"area": attic.id, CONF_HOST: "192.168.1.2", CONF_PORT: 8927}
        )
    with patch("custom_components.music_light_sync.config_flow.async_find_base_topics", AsyncMock(return_value=[])):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_NAME: "Attic", CONF_LIGHTS: [*lights, zha.entity_id]}
        )
    assert result["errors"] == {CONF_LIGHTS: "mixed_stacks"}


async def test_options_offer_and_check_zigbee2mqtt_groups(hass: HomeAssistant, mqtt_mock: Any) -> None:
    lights = [_z2m_light(hass, "s1", IEEE), _z2m_light(hass, "s2", IEEE2)]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "127.0.0.1",
            CONF_PORT: 1,
            CONF_NAME: "Attic",
            CONF_LIGHTS: lights,
            CONF_IDENTITY: new_identity_hex(),
            CONF_Z2M_BASE_TOPIC: "zigbee2mqtt",
        },
    )
    entry.add_to_hass(hass)
    groups = [
        {"id": 3, "friendly_name": "attic", "members": [{"ieee_address": IEEE}, {"ieee_address": IEEE2}]},
        {"id": 4, "friendly_name": "floor 3", "members": [{"ieee_address": IEEE}]},
    ]
    with patch("custom_components.music_light_sync.config_flow.async_retained", AsyncMock(return_value=groups)):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        options = result["data_schema"].schema
        selector = next(v for k, v in options.items() if str(k) == CONF_ZHA_GROUP_ID)
        assert [o["value"] for o in selector.config["options"]] == ["none", "3", "4"]
        base = {
            "rate_max": 20,
            "group_min_interval": 2,
            "min_brightness": 15,
            "max_brightness": 100,
            "end_delay": 10,
            "ambient_period": 10,
            "pause_adaptive_lighting": True,
            "show_mode": "mirrored",
            "color_format": "auto",
            "layout_source": "manual",
        }
        result = await hass.config_entries.options.async_configure(result["flow_id"], {**base, CONF_ZHA_GROUP_ID: "4"})
        assert result["errors"] == {CONF_ZHA_GROUP_ID: "group_members"}
        with patch("custom_components.music_light_sync.async_setup_entry", return_value=True):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {**base, CONF_ZHA_GROUP_ID: "3"}
            )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_ZHA_GROUP_ID] == 3
