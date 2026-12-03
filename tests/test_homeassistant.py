"""Exercise HA flow/entity APIs on an installed Home Assistant runtime."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.bluetooth.match import ble_device_matches
from homeassistant.components.water_heater import WaterHeaterEntityFeature
from homeassistant.config_entries import ConfigEntriesFlowManager
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.aosmith_ble.client import HeaterState
from custom_components.aosmith_ble.config_flow import ConfigFlow, is_heater, suggested_pin
from custom_components.aosmith_ble.const import DOMAIN, MODE, SERVICE_UUID, SETPOINT, clean_options
from custom_components.aosmith_ble.diagnostics import async_get_config_entry_diagnostics
from custom_components.aosmith_ble.protocol import StatusError
from custom_components.aosmith_ble.sensor import HeaterSensor
from custom_components.aosmith_ble.water_heater import Heater


@pytest.fixture
def coordinator():
    return SimpleNamespace(
        address="AA:BB:CC:DD:EE:FF",
        data=HeaterState(125, 4, 5, 0),
        last_update_success=True,
        options={},
        tariff_plan=None,
        tariff_preference=None,
        tariff_busy=False,
        tariff_status="Not configured",
        tariff_state={},
        async_set_energy_preference=AsyncMock(),
        async_set_value=AsyncMock(),
    )


async def test_temperature_controls_are_standard_and_validated(coordinator):
    heater = Heater(coordinator, SimpleNamespace(options={"enable_setpoint_writes": False}))
    assert heater.target_temperature == 125
    assert heater.current_temperature is None
    assert heater.current_operation == "Hybrid"
    assert heater.supported_features & WaterHeaterEntityFeature.TARGET_TEMPERATURE
    await heater.async_set_operation_mode("Heat pump")
    coordinator.async_set_value.assert_awaited_once_with(MODE, 5)
    await heater.async_set_temperature(temperature=120)
    coordinator.async_set_value.assert_awaited_with(SETPOINT, 0x30E4)
    with pytest.raises(HomeAssistantError):
        await heater.async_set_temperature(temperature=200)
    with pytest.raises(HomeAssistantError):
        await heater.async_set_operation_mode("Unknown")


def test_sensors_preserve_raw_units(coordinator):
    availability = HeaterSensor(coordinator, "availability")
    assert availability.native_value == 50
    assert availability.native_unit_of_measurement == "%"
    assert availability.extra_state_attributes["raw_value"] == 5


def test_discovery_recognizes_name_or_service():
    assert is_heater(SimpleNamespace(name="icomm-example", service_uuids=[]))
    assert is_heater(SimpleNamespace(name="", service_uuids=[SERVICE_UUID.upper()]))
    assert not is_heater(SimpleNamespace(name="Other device", service_uuids=[]))


@pytest.mark.parametrize("name", ["iCOMM-example", "ICOMM-example"])
def test_ha_automatic_discovery_without_advertised_service(name):
    manifest = Path(__file__).parents[1] / "custom_components/aosmith_ble/manifest.json"
    matchers = json.loads(manifest.read_text())["bluetooth"]
    info = SimpleNamespace(name=name, connectable=True, service_uuids=[])
    assert any(ble_device_matches(matcher, info) for matcher in matchers)


async def test_discovery_waits_for_uncached_advertisement(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    flow = ConfigFlow()
    flow.hass = hass
    info = SimpleNamespace(name="ICOMM-test", address="AA:BB:CC:DD:EE:FF", service_uuids=[])
    with (
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_discovered_service_info",
            return_value=[],
        ),
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_request_active_scan", None, create=True
        ),
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_process_advertisements",
            AsyncMock(return_value=info),
        ) as wait,
    ):
        result = await flow.async_step_discover()
    assert result["step_id"] == "discover"
    assert result["data_schema"]({"address": info.address}) == {"address": info.address}
    wait.assert_awaited_once()
    await hass.async_stop()


async def test_empty_discovery_offers_retry_and_manual(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    flow = ConfigFlow()
    flow.hass = hass
    manager = ConfigEntriesFlowManager(hass, MagicMock(), {})
    flow.handler = DOMAIN
    flow.flow_id = "empty-scan"
    flow.context = {"source": "user"}
    manager._async_add_flow_progress(flow)
    with (
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_discovered_service_info",
            return_value=[],
        ),
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_request_active_scan", None, create=True
        ),
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_process_advertisements",
            AsyncMock(side_effect=TimeoutError),
        ),
    ):
        await manager._async_handle_step(flow, "user", None)
        for _ in range(2):
            result = await manager.async_configure(flow.flow_id, {"next_step_id": "discover"})
            assert result["type"] == "menu"
            assert result["step_id"] == "discovery_empty"
            assert set(result["menu_options"]) == {"discover", "manual"}
        result = await manager.async_configure(flow.flow_id, {"next_step_id": "manual"})
        assert result["step_id"] == "manual"
    await hass.async_stop()


async def test_modern_active_scan_refreshes_discovery(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    flow = ConfigFlow()
    flow.hass = hass
    info = SimpleNamespace(name="", address="AA:BB:CC:DD:EE:FF", service_uuids=[SERVICE_UUID])
    with (
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_discovered_service_info",
            side_effect=[[], [info]],
        ),
        patch(
            "custom_components.aosmith_ble.config_flow.bluetooth.async_request_active_scan",
            AsyncMock(),
            create=True,
        ) as scan,
    ):
        result = await flow.async_step_discover()
    assert result["step_id"] == "discover"
    scan.assert_awaited_once_with(hass, duration=5)
    await hass.async_stop()


def test_pin_suggestions_do_not_use_shared_defaults():
    assert suggested_pin("ICOMM-AC000W012123456") == "123456"
    assert suggested_pin("ICOMM-unknown") == ""


@pytest.mark.parametrize("temperature,mode", [(125, 4), (50, 2)])
async def test_existing_pairing_setup_never_enrolls(tmp_path, temperature, mode):
    hass = HomeAssistant(str(tmp_path))
    flow = ConfigFlow()
    flow.hass = hass
    flow._address = "AA:BB:CC:DD:EE:FF"
    result = await flow.async_step_credentials(
        {
            "pin": "123456",
            "pairing": "existing",
            "pairing_identifier": "HA0000000000000001",
        }
    )
    assert result["step_id"] == "confirm"
    client = SimpleNamespace(
        read_state=AsyncMock(return_value=HeaterState(temperature, mode, 5, 0)),
        enroll=AsyncMock(),
        disconnect=AsyncMock(),
        enrollment_attempted=False,
    )
    with patch("custom_components.aosmith_ble.config_flow.make_client", return_value=client):
        result = await flow.async_step_confirm({})
    assert result["type"] == "create_entry"
    assert result["data"]["pairing_identifier"] == "HA0000000000000001"
    client.enroll.assert_not_awaited()
    client.disconnect.assert_awaited_once()
    await hass.async_stop()


async def test_new_pairing_retry_does_not_duplicate_enrollment(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    flow = ConfigFlow()
    flow.hass = hass
    flow._address = "AA:BB:CC:DD:EE:FF"
    result = await flow.async_step_credentials({"pin": "123456", "pairing": "new"})
    generated = result["description_placeholders"]["identifier"]
    assert len(generated) == 18 and generated.startswith("HA")
    client = SimpleNamespace(
        enroll=AsyncMock(),
        read_state=AsyncMock(side_effect=TimeoutError),
        setup_report=lambda: "test trace",
        disconnect=AsyncMock(),
        enrollment_attempted=True,
    )
    with patch("custom_components.aosmith_ble.config_flow.make_client", return_value=client):
        result = await flow.async_step_confirm({})
        assert result["errors"]["base"] == "cannot_connect"
        client.read_state.side_effect = None
        client.read_state.return_value = HeaterState(125, 4, 5, 0)
        result = await flow.async_step_confirm({})
    assert result["type"] == "create_entry"
    assert result["data"]["pairing_identifier"] == generated
    client.enroll.assert_awaited_once()
    await hass.async_stop()


async def test_rejected_enrollment_can_be_retried_in_same_flow(tmp_path, caplog):
    hass = HomeAssistant(str(tmp_path))
    flow = ConfigFlow()
    flow.hass = hass
    flow._address = "AA:BB:CC:DD:EE:FF"
    result = await flow.async_step_credentials({"pin": "123456", "pairing": "new"})
    identifier = result["description_placeholders"]["identifier"]
    client = SimpleNamespace(
        enroll=AsyncMock(side_effect=[StatusError(2), None]),
        read_state=AsyncMock(return_value=HeaterState(125, 4, 5, 0)),
        disconnect=AsyncMock(),
        enrollment_attempted=False,
        setup_report=lambda: "reply 0F status=02",
    )
    with patch("custom_components.aosmith_ble.config_flow.make_client", return_value=client):
        result = await flow.async_step_confirm({})
        assert result["errors"]["base"] == "enrollment_timeout"
        assert "AO Smith pairing report" in caplog.text and "reply 0F status=02" in caplog.text
        assert all(secret not in caplog.text for secret in (identifier, flow._address, "123456"))
        result = await flow.async_step_confirm({})
    assert result["data"]["pairing_identifier"] == identifier
    assert client.enroll.await_count == 2
    await hass.async_stop()


async def test_diagnostics_do_not_dump_entry_credentials(tmp_path, coordinator):
    hass = HomeAssistant(str(tmp_path))
    coordinator.client = SimpleNamespace(diagnostics=lambda: {"events": [], "connections": 2})
    hass.data[DOMAIN] = {"test_entry": coordinator}
    entry = SimpleNamespace(
        entry_id="test_entry", options={}, data={"pin": "123456", "pairing_identifier": "SECRET"}
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diagnostics)
    assert "SECRET" not in text and "123456" not in text
    assert coordinator.address not in text
    assert diagnostics["state"]["target_temperature"] == 125
    await hass.async_stop()


async def test_default_temperature_controls_and_timed_selection(coordinator):
    heater = Heater(coordinator, SimpleNamespace(options={}))
    assert heater.supported_features & WaterHeaterEntityFeature.TARGET_TEMPERATURE
    await heater.async_set_operation_mode("Vacation")
    coordinator.async_set_value.assert_awaited_with(MODE, 0x0702)
    await heater.async_set_operation_mode("Guest")
    coordinator.async_set_value.assert_awaited_with(MODE, 0x0103)
    assert heater.current_temperature is None
    coordinator.data = HeaterState(125, 4, 5, 0, registers={"maximum_setpoint": 0x33AB})
    assert heater.max_temp == 150
    await heater.async_set_temperature(temperature=140)


@pytest.mark.parametrize("current", [95, 124, 125, 140, 150])
@pytest.mark.parametrize("maximum", [None, 0, 0xFFFF, 0x33AB])
async def test_temperature_ceiling_is_stable_with_missing_or_mirroring_data(coordinator, current, maximum):
    from custom_components.aosmith_ble.protocol import encode_temperature

    heater = Heater(coordinator, SimpleNamespace(options={}))
    coordinator.data = HeaterState(current, 4, 5, 0, registers={"maximum_setpoint": maximum})
    assert heater.min_temp == 95 and heater.max_temp == 150
    await heater.async_set_temperature(temperature=140)
    coordinator.async_set_value.assert_awaited_once_with(SETPOINT, encode_temperature(140))
    for invalid in (94, 151, float("inf"), float("nan")):
        with pytest.raises(HomeAssistantError):
            await heater.async_set_temperature(temperature=invalid)


async def test_core_energy_read_is_always_enabled(tmp_path):
    from unittest.mock import Mock

    from custom_components.aosmith_ble.const import CLOCK_STATUS_REGISTERS, ENERGY
    from custom_components.aosmith_ble.coordinator import HeaterCoordinator

    hass = HomeAssistant(str(tmp_path))
    client = SimpleNamespace(optional_registers={})
    entry = SimpleNamespace(
        entry_id="test",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        options={"extended_readings": False, "energy_readings": False},
        pref_disable_polling=False,
        async_on_unload=Mock(),
    )
    with patch("custom_components.aosmith_ble.coordinator.make_client", return_value=client):
        HeaterCoordinator(hass, entry)
    assert client.optional_registers == {
        **CLOCK_STATUS_REGISTERS,
        "energy_wh": ENERGY,
        "hot_water_plus": (11, 20),
        "energy_preference_experimental": (28, 75),
    }
    await hass.async_stop()


async def test_timed_mode_service_targets_only_selected_heater(tmp_path, coordinator):
    from custom_components.aosmith_ble.services import async_register_services

    hass = HomeAssistant(str(tmp_path))
    other = SimpleNamespace(async_set_value=AsyncMock())
    hass.data[DOMAIN] = {"first": coordinator, "other": other}
    async_register_services(hass)
    await hass.services.async_call(
        DOMAIN, "set_timed_mode", {"config_entry_id": "first", "mode": "Vacation", "days": 7}, blocking=True
    )
    coordinator.async_set_value.assert_awaited_once_with(MODE, 0x0702)
    other.async_set_value.assert_not_awaited()
    for data in [
        {"config_entry_id": "first", "mode": "Guest", "days": 8},
        {"config_entry_id": "missing", "mode": "Vacation", "days": 7},
    ]:
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "set_timed_mode", data, blocking=True)
    assert coordinator.async_set_value.await_count == 1
    await hass.async_stop()


async def test_optional_entities_handle_missing_data_and_exact_values(coordinator):
    from custom_components.aosmith_ble.const import HOT_WATER_PLUS
    from custom_components.aosmith_ble.select import HotWaterPlus
    from custom_components.aosmith_ble.sensor import EnergySensor

    boost = HotWaterPlus(coordinator)
    energy = EnergySensor(coordinator)
    for entity in [boost, energy]:
        assert not entity.available
    assert energy.native_value is None
    coordinator.data = HeaterState(
        125,
        4,
        5,
        0,
        registers={
            "hot_water_plus": 2,
            "vacation_days": 100,
            "energy_wh": 350532,
        },
    )
    assert boost.current_option == "Level 2"
    assert energy.native_value == 350.532
    assert energy.native_unit_of_measurement == "kWh"
    assert energy.state_class == "total_increasing"
    await boost.async_select_option("Level 3")
    coordinator.async_set_value.assert_awaited_with(HOT_WATER_PLUS, 3)
    coordinator.data = HeaterState(125, 2, 5, 0, registers={"hot_water_plus": 2})
    with pytest.raises(HomeAssistantError):
        await boost.async_select_option("Off")


async def test_hot_water_plus_is_detected_without_options(tmp_path, coordinator):
    from custom_components.aosmith_ble import PLATFORMS, select
    from custom_components.aosmith_ble.binary_sensor import FLAGS

    hass = HomeAssistant(str(tmp_path))
    hass.data[DOMAIN] = {"test": coordinator}
    entities = []
    entry = SimpleNamespace(entry_id="test", options={})
    await select.async_setup_entry(hass, entry, entities.extend)
    assert len(entities) == 2 and entities[0].name == "Mode duration"
    entities.clear()
    coordinator.data.registers["hot_water_plus"] = 0
    await select.async_setup_entry(hass, entry, entities.extend)
    assert len(entities) == 3
    assert entities[-1].name == "Hot Water Plus"
    assert "switch" in PLATFORMS and set(FLAGS) == {"fault_present"}
    await hass.async_stop()


def test_action_ui_selectors_validate_with_minimum_ha_version():
    from pathlib import Path

    import yaml
    from homeassistant.helpers.selector import selector

    description = yaml.safe_load(Path("custom_components/aosmith_ble/services.yaml").read_text())
    for service in description.values():
        for field in service["fields"].values():
            selector(field["selector"])


async def test_upgrade_retires_only_owned_demand_response_entities(tmp_path):
    from unittest.mock import MagicMock

    from homeassistant.helpers import entity_registry as er

    from custom_components.aosmith_ble import async_setup_entry

    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="test", options={}, async_on_unload=MagicMock(), add_update_listener=MagicMock()
    )
    registry = MagicMock()
    entities = [
        SimpleNamespace(
            platform=DOMAIN,
            unique_id="address_advanced_load_control",
            entity_id="switch.retired",
            disabled_by=None,
        ),
        SimpleNamespace(
            platform=DOMAIN,
            unique_id="address_cta_present",
            entity_id="binary_sensor.already_disabled",
            disabled_by=er.RegistryEntryDisabler.USER,
        ),
        SimpleNamespace(
            platform="another_integration",
            unique_id="address_advanced_load_control",
            entity_id="switch.unrelated",
            disabled_by=None,
        ),
        SimpleNamespace(
            platform=DOMAIN, unique_id="address_water_heater", entity_id="water_heater.keep", disabled_by=None
        ),
    ]
    coordinator = SimpleNamespace(
        async_config_entry_first_refresh=AsyncMock(), client=SimpleNamespace(disconnect=AsyncMock())
    )
    with (
        patch.object(er, "async_get", return_value=registry),
        patch.object(er, "async_entries_for_config_entry", return_value=entities),
        patch("custom_components.aosmith_ble.HeaterCoordinator", return_value=coordinator),
        patch.object(
            hass,
            "config_entries",
            SimpleNamespace(async_forward_entry_setups=AsyncMock(), async_update_entry=MagicMock()),
        ),
    ):
        assert await async_setup_entry(hass, entry)
    assert [call.args[0] for call in registry.async_remove.call_args_list] == [
        "switch.retired",
        "binary_sensor.already_disabled",
    ]
    await hass.async_stop()


@pytest.mark.parametrize("scale,expected", [("hps10_observed", 50), ("unverified", 50), ("five_levels", 50)])
def test_obsolete_availability_options_do_not_change_default_mapping(coordinator, scale, expected):
    coordinator.options = {"availability_scale": scale}
    sensor = HeaterSensor(coordinator, "availability")
    assert sensor.native_value == expected
    assert sensor.native_unit_of_measurement == "%"
    assert sensor.extra_state_attributes["raw_value"] == 5
    assert sensor.unique_id == coordinator.address + "_availability"
    assert sensor.state_class is None


async def test_vacation_hides_temperature_editor_and_rejects_temperature_writes(coordinator):
    heater = Heater(coordinator, SimpleNamespace(options={}))
    coordinator.data = HeaterState(125, 2, 5, 0)
    assert not heater.supported_features & WaterHeaterEntityFeature.TARGET_TEMPERATURE
    with pytest.raises(HomeAssistantError, match="Leave Vacation"):
        await heater.async_set_temperature(temperature=120)
    coordinator.async_set_value.assert_not_awaited()
    await heater.async_set_operation_mode("Hybrid")
    coordinator.async_set_value.assert_awaited_once_with(MODE, 4)
    coordinator.data = HeaterState(125, 4, 5, 0)
    assert heater.supported_features & WaterHeaterEntityFeature.TARGET_TEMPERATURE
    for invalid in (None, "invalid", float("nan")):
        with pytest.raises(HomeAssistantError):
            await heater.async_set_temperature(temperature=invalid)


@pytest.mark.parametrize(
    "mode,option,encoded",
    [
        (2, "7 days", 0x0702),
        (2, "99 days", 0x6302),
        (2, "Until changed", 0x6402),
        (3, "1 day", 0x0103),
        (3, "7 days", 0x0703),
    ],
)
async def test_duration_adjusts_active_vacation_or_guest(coordinator, mode, option, encoded):
    from custom_components.aosmith_ble.select import VacationGuestDuration

    coordinator.data = HeaterState(125, mode, 5, 0)
    control = VacationGuestDuration(coordinator)
    assert control.available
    await control.async_select_option(option)
    coordinator.async_set_value.assert_awaited_once_with(MODE, encoded, expected_mode=mode)


async def test_duration_follows_mode_transitions_and_does_not_enter_a_mode(coordinator):
    from custom_components.aosmith_ble.select import VacationGuestDuration

    control = VacationGuestDuration(coordinator)
    assert control.options == ["Off"] and control.current_option == "Off"
    with pytest.raises(HomeAssistantError):
        await control.async_select_option("7 days")
    coordinator.data = HeaterState(50, 2, 5, 0, mode_days=7)
    assert control.current_option == "7 days"
    coordinator.data = HeaterState(125, 3, 5, 0, registers={"guest_days": 1, "vacation_days": 99})
    assert control.current_option == "1 day"
    assert "8 days" not in control.options and "Until changed" not in control.options
    with pytest.raises(HomeAssistantError):
        await control.async_select_option("Until changed")
    coordinator.data = HeaterState(125, 4, 5, 0, registers={"guest_days": 1})
    assert control.current_option == "Off" and control.options == ["Off"]
    coordinator.async_set_value.assert_not_awaited()


@pytest.mark.parametrize(
    "days,expected",
    [
        (1, "1 day"),
        (7, "7 days"),
        (99, "99 days"),
        (100, "Until changed"),
        (0, None),
        (255, None),
        (None, None),
    ],
)
def test_vacation_uses_reported_countdown(coordinator, days, expected):
    from custom_components.aosmith_ble.select import VacationGuestDuration

    coordinator.data = HeaterState(50, 2, 5, 0, registers={"vacation_days": days})
    assert VacationGuestDuration(coordinator).current_option == expected


async def test_vacation_off_and_invalid_inputs(coordinator):
    from custom_components.aosmith_ble.select import VacationGuestDuration

    control = VacationGuestDuration(coordinator)
    assert control.current_option == "Off"
    await control.async_select_option("Off")
    coordinator.async_set_value.assert_not_awaited()
    for option in ("100 days", "0 days", "7", None):
        with pytest.raises(HomeAssistantError):
            await control.async_select_option(option)
    coordinator.data = HeaterState(50, 2, 5, 0, registers={"vacation_days": 7})
    await control.async_select_option("Off")
    coordinator.async_set_value.assert_awaited_once_with(MODE, 4, expected_mode=2)
    coordinator.async_set_value.reset_mock()
    coordinator.last_update_success = False
    assert not control.available
    with pytest.raises(HomeAssistantError):
        await control.async_select_option("7 days")
    coordinator.async_set_value.assert_not_awaited()


@pytest.mark.parametrize(
    "raw,code,description,problem",
    [
        (0, 0, "No fault reported", False),
        (42, 42, "Clock not set", True),
        (31, 31, "Water leak detected", True),
        (80, 80, "Air filter needs cleaning", True),
        (0xAB2A, 42, "Clock not set", True),
        (255, 255, "Unknown heater fault (255)", True),
    ],
)
def test_single_error_indicator_decodes_clock_and_unknown_faults(
    coordinator, raw, code, description, problem
):
    from custom_components.aosmith_ble.binary_sensor import StatusSensor

    coordinator.data = HeaterState(125, 4, 5, raw)
    entity = StatusSensor(coordinator, "fault_present")
    assert entity.name == "Error status"
    assert entity.unique_id.endswith("_fault_present")
    assert entity.is_on is problem
    assert entity.extra_state_attributes["fault_code"] == code
    assert entity.extra_state_attributes["description"] == description
    assert entity.extra_state_attributes["clock_not_set"] is (code == 42)
    if code == 42:
        assert "Internet" in entity.extra_state_attributes["recommended_action"]
        assert "check that this error clears" in entity.extra_state_attributes["recommended_action"]
    else:
        assert "recommended_action" not in entity.extra_state_attributes
    assert entity.extra_state_attributes["raw_fault_register"] == raw
    coordinator.last_update_success = False
    assert not entity.available
    assert entity.extra_state_attributes == {"description": "Heater status unavailable"}


async def test_tariff_removed_from_options_and_entity_setup(tmp_path, coordinator):
    from unittest.mock import PropertyMock

    from custom_components.aosmith_ble.config_flow import OptionsFlow
    from custom_components.aosmith_ble.sensor import async_setup_entry

    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="test",
        options={"tariff": {"old": "plan"}, "enable_utility_controls": True, "enable_setpoint_writes": False},
    )
    hass.data[DOMAIN] = {"test": coordinator}
    entities = []
    await async_setup_entry(hass, entry, entities.extend)
    assert not any(entity.unique_id.endswith(("_tariff", "_fault")) for entity in entities)
    flow = OptionsFlow()
    flow.hass = hass
    with patch.object(OptionsFlow, "config_entry", new_callable=PropertyMock, return_value=entry):
        form = await flow.async_step_init()
        assert form["type"] == "form" and form["step_id"] == "tariff"
        assert {str(key) for key in form["data_schema"].schema} == {"zipcode"}
    await hass.async_stop()


async def test_upgrade_removes_tariff_cache_and_retires_duplicate_entities(tmp_path):
    from unittest.mock import MagicMock, call

    from homeassistant.helpers import entity_registry as er

    from custom_components.aosmith_ble import async_setup_entry

    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="test",
        options={"tariff": {"private": "plan"}, "enable_utility_controls": True, "poll_interval": 45},
        async_on_unload=MagicMock(),
        add_update_listener=MagicMock(),
    )
    registry = MagicMock()
    entities = [
        SimpleNamespace(
            platform=DOMAIN, unique_id="address_" + key, entity_id="sensor." + key, disabled_by=None
        )
        for key in (
            "tariff",
            "fault",
            "mode_duration",
            "target_temperature",
            "inspect",
            "inspect_schedule",
            "inspect_dr",
            "start_dr_monitor",
            "stop_dr_monitor",
            "refresh",
            "reconnect",
            "integration_version",
            "diagnostic_read_status",
            "dr_monitor_status",
            "fault_present",
            "availability",
        )
    ]
    config_entries = SimpleNamespace(async_forward_entry_setups=AsyncMock(), async_update_entry=MagicMock())
    coordinator = SimpleNamespace(
        async_config_entry_first_refresh=AsyncMock(), client=SimpleNamespace(disconnect=AsyncMock())
    )
    with (
        patch.object(er, "async_get", return_value=registry),
        patch.object(er, "async_entries_for_config_entry", return_value=entities),
        patch("custom_components.aosmith_ble.HeaterCoordinator", return_value=coordinator),
        patch.object(hass, "config_entries", config_entries),
    ):
        await async_setup_entry(hass, entry)
    config_entries.async_update_entry.assert_called_once_with(
        entry, options=clean_options({"poll_interval": 45})
    )
    assert registry.async_remove.call_args_list == [
        call("sensor.tariff"),
        call("sensor.fault"),
        call("sensor.mode_duration"),
        call("sensor.target_temperature"),
        *[
            call("sensor." + key)
            for key in (
                "inspect",
                "inspect_schedule",
                "inspect_dr",
                "start_dr_monitor",
                "stop_dr_monitor",
                "refresh",
                "reconnect",
                "integration_version",
                "diagnostic_read_status",
                "dr_monitor_status",
            )
        ],
    ]
    await hass.async_stop()


async def test_failed_first_refresh_closes_client_and_leaves_no_loaded_entry(tmp_path):
    from unittest.mock import MagicMock

    from homeassistant.exceptions import ConfigEntryNotReady
    from homeassistant.helpers import entity_registry as er

    from custom_components.aosmith_ble import async_setup_entry

    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(entry_id="test", options=clean_options({}))
    coordinator = SimpleNamespace(
        async_config_entry_first_refresh=AsyncMock(side_effect=ConfigEntryNotReady),
        client=SimpleNamespace(disconnect=AsyncMock()),
    )
    with (
        patch.object(er, "async_get", return_value=MagicMock()),
        patch.object(er, "async_entries_for_config_entry", return_value=[]),
        patch("custom_components.aosmith_ble.HeaterCoordinator", return_value=coordinator),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)
    coordinator.client.disconnect.assert_awaited_once()
    assert "test" not in hass.data.get(DOMAIN, {})
    await hass.async_stop()


def test_inactive_countdown_is_not_presented_as_current(coordinator):
    from custom_components.aosmith_ble.select import VacationGuestDuration

    control = VacationGuestDuration(coordinator)
    coordinator.data = HeaterState(125, 4, 5, 0, registers={"vacation_days": 100, "guest_days": 2})
    assert control.current_option == "Off"
    coordinator.data = HeaterState(50, 2, 5, 0, registers={"vacation_days": 100, "guest_days": 2})
    assert control.current_option == "Until changed"


@pytest.mark.parametrize(
    "raw,expected,category", [(0, 0, "Low"), (5, 50, "Medium"), (10, 100, "High"), (1, None, "Unknown")]
)
def test_hps10_category_sensor_preserves_identity_and_uncertainty(coordinator, raw, expected, category):
    coordinator.options = {"availability_scale": "hps10_observed"}
    coordinator.data = HeaterState(125, 4, raw, 0)
    sensor = HeaterSensor(coordinator, "availability")
    assert sensor.native_value == expected
    assert sensor.extra_state_attributes["category"] == category
    assert sensor.extra_state_attributes["raw_value"] == raw
    assert sensor.unique_id == coordinator.address + "_availability"
    assert sensor.state_class is None


async def test_public_release_has_no_diagnostic_entities(tmp_path, coordinator):
    from custom_components.aosmith_ble import binary_sensor, button, select, sensor, switch, water_heater

    hass = HomeAssistant(str(tmp_path))
    hass.data[DOMAIN] = {"test": coordinator}
    entry = SimpleNamespace(entry_id="test", options={})
    entities = []
    for platform in (binary_sensor, button, select, sensor, switch, water_heater):
        await platform.async_setup_entry(hass, entry, entities.extend)
    normal = [e for e in entities if e.entity_registry_enabled_default]
    legacy = [e for e in entities if not e.entity_registry_enabled_default]
    assert len(normal) == 11
    assert len(legacy) == 1 and legacy[0].unique_id.endswith("_availability")
    assert not any(e.entity_category == "diagnostic" for e in entities)
    assert [e.name for e in entities if isinstance(e, button.ButtonEntity)] == ["Synchronize clock"]
    assert not any("Restore" in (e.name or "") or "experimental" in (e.name or "") for e in entities)
    await hass.async_stop()


async def test_debug_default_migration_runs_once_and_preserves_pairing(tmp_path):
    from homeassistant.helpers import entity_registry as er

    from custom_components.aosmith_ble import async_migrate_entry

    hass = HomeAssistant(str(tmp_path))
    credentials = {"pairing_identifier": "HA0000000000000001", "pin": "123456"}
    entry = SimpleNamespace(
        entry_id="test",
        version=1,
        minor_version=1,
        options={"availability_scale": "five_levels", "extended_readings": True},
        data=credentials,
    )
    registry = MagicMock()
    owned = SimpleNamespace(
        platform=DOMAIN,
        domain="button",
        unique_id="address_refresh",
        entity_id="button.refresh",
        disabled_by=None,
    )
    unrelated = SimpleNamespace(
        platform="other",
        domain="button",
        unique_id="address_refresh",
        entity_id="button.other",
        disabled_by=None,
    )
    config_entries = SimpleNamespace(async_update_entry=MagicMock())
    with (
        patch.object(er, "async_get", return_value=registry),
        patch.object(er, "async_entries_for_config_entry", return_value=[owned, unrelated]),
        patch.object(hass, "config_entries", config_entries),
    ):
        assert await async_migrate_entry(hass, entry)
        registry.async_update_entity.assert_called_once_with(
            "button.refresh", disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )
        config_entries.async_update_entry.assert_called_once_with(
            entry, minor_version=6, options=clean_options({})
        )
        entry.minor_version = 6  # Migration does not repeat.
        registry.reset_mock()
        assert await async_migrate_entry(hass, entry)
        registry.async_update_entity.assert_not_called()
    assert entry.data == credentials
    await hass.async_stop()


async def test_public_savings_control_uses_cached_schedule_and_has_no_restore(coordinator):
    from custom_components.aosmith_ble import button, select

    hass = SimpleNamespace(data={DOMAIN: {"test": coordinator}})
    entry = SimpleNamespace(entry_id="test", options={})
    coordinator.tariff_plan = {"schema_version": 1}
    coordinator.tariff_preference = "More Hot Water"
    entities = []
    await select.async_setup_entry(hass, entry, entities.extend)
    control = next(e for e in entities if isinstance(e, select.SavingsPreference))
    assert control.current_option == "More Hot Water" and control.available
    assert control.unique_id.endswith("_energy_preference_experimental")
    await control.async_select_option("More Savings")
    coordinator.async_set_energy_preference.assert_awaited_once_with("More Savings")
    coordinator.tariff_busy = True
    assert not control.available
    coordinator.tariff_busy = False
    coordinator.tariff_plan = None
    assert not control.available
    entities = []
    await button.async_setup_entry(hass, entry, entities.extend)
    assert not any("restore" in e.unique_id for e in entities)


async def test_preference_backup_survives_coordinator_restart(tmp_path):
    from custom_components.aosmith_ble.const import CONF_ENERGY_PREFERENCE
    from custom_components.aosmith_ble.coordinator import HeaterCoordinator

    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="preference_test",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        options={CONF_ENERGY_PREFERENCE: True},
        pref_disable_polling=False,
        async_on_unload=MagicMock(),
    )
    calls = []

    async def change(value, save_original, *, restoring=False):
        await save_original(2 if not calls else 1)
        calls.append((value, restoring))
        return {"outcome": "readback_confirmed"}

    client = SimpleNamespace(optional_registers={}, test_energy_preference=change)
    with patch("custom_components.aosmith_ble.coordinator.make_client", return_value=client):
        first = HeaterCoordinator(hass, entry)
        first.async_request_refresh = AsyncMock()
        await first.async_test_energy_preference("More Hot Water")
        assert first.preference_backup == {"register": [28, 75], "value": 2}
        await first.async_test_energy_preference("More Savings")
        assert first.preference_backup["value"] == 2
        restarted = HeaterCoordinator(hass, entry)
        restarted.async_request_refresh = AsyncMock()
        await restarted.async_test_energy_preference(restore=True)
        assert calls == [(1, False), (0, False), (2, True)]
        assert restarted.preference_backup["value"] == 2
        restarted.options[CONF_ENERGY_PREFERENCE] = False
        with pytest.raises(HomeAssistantError, match="Enable"):
            await restarted.async_test_energy_preference("More Hot Water")
        assert len(calls) == 3
    await hass.async_stop()


async def test_electric_duration_uses_one_day_default_and_seven_day_limit(coordinator):
    from custom_components.aosmith_ble.select import VacationGuestDuration

    heater = Heater(coordinator, SimpleNamespace(options={}))
    await heater.async_set_operation_mode("Electric")
    coordinator.async_set_value.assert_awaited_once_with(MODE, 0x0101)
    coordinator.data = HeaterState(125, 1, 5, 0, registers={"electric_days": 3})
    duration = VacationGuestDuration(coordinator)
    assert duration.current_option == "3 days"
    assert duration.options == ["Off", "1 day", "2 days", "3 days", "4 days", "5 days", "6 days", "7 days"]
    await duration.async_select_option("7 days")
    coordinator.async_set_value.assert_awaited_with(MODE, 0x0701, expected_mode=1)
    await duration.async_select_option("Off")
    coordinator.async_set_value.assert_awaited_with(MODE, 4, expected_mode=1)


async def test_v2_migration_preserves_enabled_inspection_and_tariff(tmp_path):
    from homeassistant.helpers import entity_registry as er

    from custom_components.aosmith_ble import async_migrate_entry

    hass = HomeAssistant(str(tmp_path))
    options = {"tariff": {"schema_version": 1, "tariff_name": "194"}, "tariff_preference": "More Savings"}
    entry = SimpleNamespace(entry_id="test", version=1, minor_version=2, options=options)
    entities = [
        SimpleNamespace(
            platform=DOMAIN,
            domain=domain,
            unique_id="address_" + key,
            entity_id=domain + "." + key,
            disabled_by=None,
        )
        for domain, key in [
            ("button", "inspect"),
            ("sensor", "integration_version"),
            ("sensor", "diagnostic_read_status"),
            ("select", "energy_preference_experimental"),
        ]
    ]
    registry = MagicMock()
    config_entries = SimpleNamespace(async_update_entry=MagicMock())
    with (
        patch.object(er, "async_get", return_value=registry),
        patch.object(er, "async_entries_for_config_entry", return_value=entities),
        patch.object(hass, "config_entries", config_entries),
    ):
        assert await async_migrate_entry(hass, entry)
    assert {call.args[0] for call in registry.async_update_entity.call_args_list} == {
        "sensor.integration_version",
        "sensor.diagnostic_read_status",
    }
    saved = config_entries.async_update_entry.call_args.kwargs
    assert saved["minor_version"] == 6
    assert saved["options"]["tariff"] == options["tariff"]
    assert saved["options"]["tariff_preference"] == "More Savings"
    await hass.async_stop()


@pytest.mark.parametrize("raw,category", [(0, "Low"), (5, "Medium"), (10, "High"), (65535, None)])
def test_hot_water_category_preserves_raw_report_and_old_index(coordinator, raw, category):
    from custom_components.aosmith_ble.sensor import HotWaterLevel

    coordinator.data = HeaterState(
        125, 4, raw, 0, availability_word=raw, availability_read_at="2026-10-08T02:05:00+00:00"
    )
    sensor = HotWaterLevel(coordinator)
    assert sensor.native_value == category
    assert sensor.native_unit_of_measurement is None
    assert sensor.extra_state_attributes["raw_word"] == raw
    assert sensor.extra_state_attributes["last_read_at"] == coordinator.data.availability_read_at
    old = HeaterSensor(coordinator, "availability")
    assert old.unique_id == coordinator.address + "_availability"
    assert not old.entity_registry_enabled_default
    assert sensor.entity_registry_enabled_default


async def test_automatic_clock_switch_preserves_options_and_supports_disabling(tmp_path):
    from test_tariff_clock import entry

    from custom_components.aosmith_ble.const import CONF_AUTO_CLOCK
    from custom_components.aosmith_ble.coordinator import HeaterCoordinator
    from custom_components.aosmith_ble.switch import AutomaticClockCorrection

    hass = HomeAssistant(str(tmp_path))
    test_entry = entry()
    with patch(
        "custom_components.aosmith_ble.coordinator.make_client",
        return_value=SimpleNamespace(optional_registers={}),
    ):
        coordinator = HeaterCoordinator(hass, test_entry)
    switch = AutomaticClockCorrection(coordinator)
    update = MagicMock()
    with patch.object(hass, "config_entries", SimpleNamespace(async_update_entry=update)):
        assert switch.is_on
        await switch.async_turn_off()
        assert not switch.is_on
        assert update.call_args.kwargs["options"][CONF_AUTO_CLOCK] is False
        await switch.async_turn_on()
        assert switch.is_on
    assert clean_options({CONF_AUTO_CLOCK: False})[CONF_AUTO_CLOCK] is False
    await hass.async_stop()
