"""Entity availability tests for the Mazda integration platforms.

The platform builders are called with a lightweight fake coordinator, so the
tests assert which entities a vehicle gains or loses without starting Home
Assistant.
"""

from custom_components.mazda_6e_cx6.binary_sensor import build_binary_sensors
from custom_components.mazda_6e_cx6.button import _build_buttons
from custom_components.mazda_6e_cx6.mazda import (
    MazdaClient,
    Vehicle,
    VehicleCapabilities,
    VehicleCondition,
)
from custom_components.mazda_6e_cx6.number import build_control_numbers
from custom_components.mazda_6e_cx6.sensor import build_sensors
from custom_components.mazda_6e_cx6.switch import (
    _build_control_switches,
    _build_profile_switches,
)
from custom_components.mazda_6e_cx6.time import _build_times
from custom_components.mazda_6e_cx6.vehicle_model import (
    is_bev,
    seat_supported,
    supports_fuel,
)

VEHICLE = Vehicle(car_id="car-1", vin="TESTVIN0000000001", series_name="Mazda 6e")
BEV_VEHICLE = Vehicle(
    car_id="car-2", vin="TESTVIN0000000002", series_name="Mazda 6e BEV"
)


def _coordinator(capabilities):
    class _Coordinator:
        data: dict = {}
        client = MazdaClient(device_id="test-device-id")

        def vehicle_capabilities(self, car_id):
            return capabilities

        def vehicle_uses_mqtt(self, car_id):
            return False

        def battery_preheat_plan(self, car_id):
            return None

    return _Coordinator()


def _seat_sensors(entities):
    return {
        (entity._position, entity._kind)
        for entity in entities
        if type(entity).__name__ == "MazdaSeatLevelSensor"
    }


def _translation_keys(entities):
    return {
        getattr(entity, "_attr_translation_key", None) for entity in entities
    }


def test_rear_seat_entities_follow_capabilities():
    capabilities = VehicleCapabilities.from_codes(
        ["#driverSeatHeat", "#passengerSeatHeat", "#driverSeatVent"]
    )
    coordinator = _coordinator(capabilities)

    seats = _seat_sensors(build_sensors(coordinator, VEHICLE))
    assert ("front_left", "heating_level") in seats
    assert ("front_right", "heating_level") in seats
    assert ("front_left", "ventilation_level") in seats
    assert ("rear_left", "heating_level") not in seats
    assert ("rear_right", "heating_level") not in seats

    binary_keys = _translation_keys(build_binary_sensors(coordinator, VEHICLE))
    assert "front_left_seat_heating" in binary_keys
    assert "rear_left_seat_heating" not in binary_keys
    assert "rear_right_seat_heating" not in binary_keys


def test_unknown_capabilities_keep_the_seat_entities():
    coordinator = _coordinator(None)
    seats = _seat_sensors(build_sensors(coordinator, VEHICLE))
    assert ("rear_left", "heating_level") in seats
    assert ("rear_right", "heating_level") in seats
    assert seat_supported(None, None, "rear_left", "heating") is None


def test_fuel_sensors_only_for_fuel_vehicles():
    fuel_capabilities = VehicleCapabilities.from_codes(["#oilMileage"])
    assert supports_fuel(VEHICLE, fuel_capabilities) is True
    assert supports_fuel(BEV_VEHICLE, fuel_capabilities) is False
    assert is_bev(BEV_VEHICLE) is True

    fuel_sensors = _translation_keys(
        build_sensors(_coordinator(fuel_capabilities), VEHICLE)
    )
    assert "fuel_level" in fuel_sensors

    no_fuel_sensors = _translation_keys(
        build_sensors(_coordinator(VehicleCapabilities.from_codes([])), VEHICLE)
    )
    assert "fuel_level" not in no_fuel_sensors


def test_charge_limit_number_is_created_for_command_capable_vehicles():
    numbers = build_control_numbers(_coordinator(None), VEHICLE)
    assert any(type(number).__name__ == "MazdaChargeLimitNumber" for number in numbers)


def test_seat_controls_follow_capabilities():
    capabilities = VehicleCapabilities.from_codes(["#driverSeatHeat"])
    coordinator = _coordinator(capabilities)
    coordinator.data = {
        "car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)
    }
    keys = _translation_keys(build_control_numbers(coordinator, VEHICLE))
    assert "seat_heating_level_front_left" in keys
    assert "seat_heating_level_front_right" not in keys
    assert "seat_ventilation_level_front_left" not in keys


def test_seat_controls_fall_back_to_reported_levels():
    capabilities = VehicleCapabilities.from_codes([])
    coordinator = _coordinator(capabilities)
    condition = VehicleCondition(car_id="car-1", vin=VEHICLE.vin)
    condition.seats.front_left.heating_level = 2
    coordinator.data = {"car-1": condition}
    keys = _translation_keys(build_control_numbers(coordinator, VEHICLE))
    assert "seat_heating_level_front_left" in keys
    assert "seat_heating_level_front_right" not in keys


def test_any_door_open_is_unknown_when_the_block_is_missing():

    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    coordinator.data = {"car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)}
    entity = next(
        entity
        for entity in build_binary_sensors(coordinator, VEHICLE)
        if getattr(entity, "_attr_translation_key", None) == "any_door_open"
    )
    assert entity.is_on is None


def test_optional_telemetry_is_disabled_by_default():
    capabilities = VehicleCapabilities.from_codes([])
    coordinator = _coordinator(capabilities)
    from custom_components.mazda_6e_cx6.mazda import VehicleCondition

    coordinator.data = {"car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)}
    sensors = {
        getattr(entity, "_attr_translation_key", None): entity
        for entity in build_sensors(coordinator, VEHICLE)
    }
    assert sensors["ac_charge_current"].entity_registry_enabled_default is False
    assert sensors["dc_charge_current"].entity_registry_enabled_default is False
    assert sensors["inside_pm25"].entity_registry_enabled_default is False
    assert sensors["speed"].entity_registry_enabled_default is False

    binary = {
        getattr(entity, "_attr_translation_key", None): entity
        for entity in build_binary_sensors(coordinator, VEHICLE)
    }
    assert binary["high_beam"].entity_registry_enabled_default is False
    assert binary["low_beam"].entity_registry_enabled_default is False


def test_state_sensors_expose_labels_and_raw_codes():
    from custom_components.mazda_6e_cx6.mazda import VehicleCondition

    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    condition = VehicleCondition(
        car_id="car-1",
        vin=VEHICLE.vin,
        vehicle_status=1,
        power_status=2,
        vehicle_state_label="driving",
        power_state_label="on",
        charge_state_label="ac_charging",
    )
    condition.battery.charging_status = "3"
    coordinator.data = {"car-1": condition}
    sensors = {
        getattr(entity, "_attr_translation_key", None): entity
        for entity in build_sensors(coordinator, VEHICLE)
    }
    assert sensors["vehicle_status"].native_value == "driving"
    assert sensors["power_status"].native_value == "on"
    assert sensors["charge_status"].native_value == "ac_charging"
    assert sensors["charge_status"].extra_state_attributes == {"raw_code": "3"}


def test_find_car_buttons_follow_the_capability():
    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    coordinator.data = {"car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)}
    keys = _translation_keys(_build_buttons(coordinator, VEHICLE))
    assert "refresh_vehicle_data" in keys
    assert "flash_lights" not in keys
    assert "honk_horn" not in keys

    coordinator = _coordinator(VehicleCapabilities.from_codes(["#findCar"]))
    coordinator.data = {"car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)}
    keys = _translation_keys(_build_buttons(coordinator, VEHICLE))
    assert "flash_lights" in keys
    assert "honk_horn" in keys


def test_charge_schedule_entities_require_a_plan():
    from custom_components.mazda_6e_cx6.mazda import VehicleCondition

    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    coordinator.data = {"car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)}
    delay_keys = _translation_keys(_build_times(coordinator, VEHICLE))
    switch_keys = _translation_keys(_build_control_switches(coordinator, VEHICLE))
    assert "charge_schedule_start" not in delay_keys
    assert "charge_schedule" not in switch_keys

    condition = VehicleCondition(car_id="car-1", vin=VEHICLE.vin)
    condition.battery.charge_plan_id = "plan-1"
    coordinator.data = {"car-1": condition}
    delay_keys = _translation_keys(_build_times(coordinator, VEHICLE))
    switch_keys = _translation_keys(_build_control_switches(coordinator, VEHICLE))
    assert "charge_schedule_start" in delay_keys
    assert "charge_schedule" in switch_keys


def test_sensor_device_info_uses_the_vin_identity():
    from custom_components.mazda_6e_cx6.const import DOMAIN

    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    coordinator.data = {"car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)}
    sensor = next(
        entity
        for entity in build_sensors(coordinator, VEHICLE)
        if getattr(entity, "_attr_translation_key", None) == "battery_level"
    )
    info = sensor.device_info
    assert info["identifiers"] == {(DOMAIN, VEHICLE.vin)}
    assert info["serial_number"] == VEHICLE.vin


def test_profile_battery_switch_requires_a_plan():
    class _Preconditioner:
        settings = {"enabled": False, "steering_wheel": False, "defrost": False, "battery": False}

    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    keys = _translation_keys(
        _build_profile_switches(coordinator, VEHICLE, _Preconditioner())
    )
    assert "precondition_battery" not in keys

    coordinator.battery_preheat_plan = lambda car_id: object()
    keys = _translation_keys(
        _build_profile_switches(coordinator, VEHICLE, _Preconditioner())
    )
    assert "precondition_battery" in keys


def test_rest_charging_state_drives_the_binary_and_mode_sensors():
    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    condition = VehicleCondition(
        car_id="car-1", vin=VEHICLE.vin, charge_state_label="charging"
    )
    condition.battery.charging_status = "6"
    condition.battery.ac_gun_connected = True
    condition.battery.dc_gun_connected = False
    coordinator.data = {"car-1": condition}

    binary = {
        getattr(entity, "_attr_translation_key", None): entity
        for entity in build_binary_sensors(coordinator, VEHICLE)
    }
    sensors = {
        getattr(entity, "_attr_translation_key", None): entity
        for entity in build_sensors(coordinator, VEHICLE)
    }
    assert binary["charging"].is_on is True
    assert sensors["charge_mode"].native_value == "ac"


def test_mqtt_vehicles_keep_the_schedule_entities_without_a_rest_plan():
    coordinator = _coordinator(VehicleCapabilities.from_codes([]))
    coordinator.data = {"car-1": VehicleCondition(car_id="car-1", vin=VEHICLE.vin)}
    coordinator.vehicle_uses_mqtt = lambda car_id: True
    assert "charge_schedule" in _translation_keys(
        _build_control_switches(coordinator, VEHICLE)
    )
    assert "charge_schedule_start" in _translation_keys(
        _build_times(coordinator, VEHICLE)
    )
