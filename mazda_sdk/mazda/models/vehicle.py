"""Vehicle telematics data models."""

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field

MQTT_TRIM_MAX = "max"
MQTT_TRIM_PRO = "pro"
MQTT_TRIM_UNKNOWN = "unknown"

# Function codes used by the app for the seat comfort capabilities
# (FunctionConfigManager.SeatHeatType / SeatVentType in the app DEX).
SEAT_HEAT_FUNCTION_CODES = {
    "front_left": "#driverSeatHeat",
    "front_right": "#passengerSeatHeat",
    "rear_left": "#LeftRearSeatHeat",
    "rear_right": "#RightRearSeatHeat",
}
SEAT_VENT_FUNCTION_CODES = {
    "front_left": "#driverSeatVent",
    "front_right": "#passengerSeatVent",
    "rear_left": "#LeftRearSeatVent",
    "rear_right": "#RightRearSeatVent",
}

# Extended function codes from the app's capability table (the `#…` literals of
# the 1.2.3 DEX) and from a live 6e function configuration (see
# docs/mazda-6e-function-config-codes.md). A `…BT` variant means the app drives
# that feature only through the Bluetooth key; the flag only reports that the
# car carries the capability, not that the cloud can control it.
EXTENDED_FUNCTION_CODES = {
    "spoiler": (
        "ElectricTailWingSW",
        "#SpoilerRaiseLowerBT",
        "#openTail",
        "#closeTail",
    ),
    "air_purifier": ("#airPurification", "ACAirPurifierSW"),
    "air_recirculation": ("ACAirCirculatorSW",),
    "wiper_heating": ("#windshieldWiperHeat",),
    "window_ventilation": (
        "WindowSlightlyDown",
        "#windowVentilationBT",
        "#windowControlBT",
    ),
    "power_tailgate": (
        "TrunkAutoSW",
        "#trunkOpenLockBtn",
        "#rearTrunkDoorControl",
        "#rearTrunkDoorBT",
    ),
}


class Vehicle(BaseModel):
    """Mazda Vehicle Summary model."""
    car_id: str = Field(..., description="Unique vehicle ID")
    vin: str = Field(..., description="Vehicle Identification Number (VIN)")
    series_name: Optional[str] = Field(default="Mazda", description="Vehicle series/model name")
    series_code: Optional[str] = Field(default=None, description="Vehicle series code (for example CX-6e)")
    model_name: Optional[str] = Field(default=None, description="Vehicle model name reported by the API")
    model_code: Optional[str] = Field(default=None, description="Vehicle model code reported by the API")
    car_name: Optional[str] = Field(default=None, description="Custom vehicle nickname")
    license_plate: Optional[str] = Field(default=None, description="License plate number")
    thumbnail_url: Optional[str] = Field(default=None, description="Image URL of the vehicle model")
    protocol_type: Optional[str] = Field(
        default=None, description="Backend telemetry protocol, 'MQTT' for MQTT-backed vehicles"
    )


class SeatCapabilities(BaseModel):
    """Heating and ventilation availability of one seat position."""

    heating: bool = False
    ventilation: bool = False


class VehicleCapabilities(BaseModel):
    """Per-vehicle function configuration reported by the app backend."""

    raw_codes: list[str] = Field(default_factory=list, description="Raw function codes")
    seats: dict[str, SeatCapabilities] = Field(
        default_factory=dict, description="Seat capabilities by position"
    )
    has_fuel: bool = Field(
        default=False,
        description="Vehicle reports a fuel tank capability (PHEV / range extender)",
    )
    has_spoiler: bool = Field(
        default=False, description="Electric tail wing reported by the car"
    )
    has_air_purifier: bool = Field(
        default=False, description="Air purifier reported by the car"
    )
    has_air_recirculation: bool = Field(
        default=False, description="Air recirculation reported by the car"
    )
    has_wiper_heating: bool = Field(
        default=False, description="Windshield wiper heating reported by the car"
    )
    has_window_ventilation: bool = Field(
        default=False, description="Window ventilation reported by the car"
    )
    has_power_tailgate: bool = Field(
        default=False, description="Automatic tailgate reported by the car"
    )
    trim_hint: Literal["max", "pro", "unknown"] = Field(
        default=MQTT_TRIM_UNKNOWN,
        description="Trim hint derived from the capabilities, never from telemetry",
    )

    @classmethod
    def from_codes(cls, codes: list[str]) -> "VehicleCapabilities":
        """Build the typed capabilities from the raw function code list."""
        known = {str(code) for code in codes}
        seats = {
            position: SeatCapabilities(
                heating=heat_code in known,
                ventilation=SEAT_VENT_FUNCTION_CODES[position] in known,
            )
            for position, heat_code in SEAT_HEAT_FUNCTION_CODES.items()
        }
        front_ventilation = (
            seats["front_left"].ventilation or seats["front_right"].ventilation
        )
        extended = {
            f"has_{feature}": any(code in known for code in feature_codes)
            for feature, feature_codes in EXTENDED_FUNCTION_CODES.items()
        }
        return cls(
            raw_codes=[str(code) for code in codes],
            seats=seats,
            has_fuel="#oilMileage" in known,
            trim_hint=MQTT_TRIM_MAX if front_ventilation else MQTT_TRIM_PRO,
            **extended,
        )


class TireStatus(BaseModel):
    """Tire Pressure & Temperature."""
    pressure_bar: Optional[float] = None
    temperature_c: Optional[float] = None
    alarm: Optional[bool] = Field(
        default=None, description="Tire alarm state; None when not reported"
    )


class TiresCondition(BaseModel):
    """Four tires condition."""
    front_left: Optional[TireStatus] = None
    front_right: Optional[TireStatus] = None
    rear_left: Optional[TireStatus] = None
    rear_right: Optional[TireStatus] = None


class BatteryCondition(BaseModel):
    """EV Battery telemetry."""
    soc_percentage: Optional[int] = Field(default=None, ge=0, le=100, description="Battery State of Charge (%)")
    remaining_range_km: Optional[int] = Field(default=None, description="Estimated remaining range in km")
    charging_status: Optional[str] = Field(default=None, description="Charging / Discharging / Idle")
    charger_connected: Optional[bool] = Field(
        default=None, description="Is charging cable plugged in; None when not reported"
    )
    dc_gun_connected: Optional[bool] = Field(
        default=None, description="Is the DC charging gun connected; None when not reported"
    )
    ac_gun_connected: Optional[bool] = Field(
        default=None,
        description="Is the AC charging gun connected; None when the vehicle did not report it",
    )
    charge_current_a: Optional[float] = Field(default=None, description="Charging current in amperes")
    ac_charge_current_a: Optional[float] = Field(default=None, description="AC charging current in amperes")
    dc_charge_current_a: Optional[float] = Field(default=None, description="DC charging current in amperes")
    remaining_charge_time_min: Optional[int] = Field(default=None, description="Remaining charge time in minutes")
    charge_limit_percent: Optional[int] = Field(default=None, ge=0, le=100, description="Maximum charge percentage")
    charge_schedule_enabled: bool = Field(default=False, description="Is the charging schedule enabled")
    charge_schedule_end_switch: Optional[int] = Field(
        default=None, description="Raw endSwitch value of the charging plan"
    )
    charge_schedule_start: Optional[str] = Field(default=None, description="Charging schedule start time")
    charge_schedule_end: Optional[str] = Field(default=None, description="Charging schedule end time")
    charge_plan_id: Optional[str] = Field(default=None, description="Charging plan identifier")
    charge_plan_type: Optional[int] = Field(default=None, description="Charging plan type")
    charge_plan_time_format: Optional[int] = Field(default=None, description="Charging plan time format")
    charge_plan_time_zone: Optional[str] = Field(default=None, description="Charging plan time zone")


class BatteryPreheatPlan(BaseModel):
    """The car's own battery preheating plan (planType 0)."""

    plan_id: Optional[str] = Field(default=None, description="Plan identifier")
    plan_type: int = Field(default=0, description="Plan type; 0 is the battery preheat plan")
    end_data: Optional[str] = Field(default=None, description="Plan end time, YYYYmmddHHMMSS")
    is_valid: bool = Field(default=False, description="Is the plan enabled in the car")
    raw: dict[str, Any] = Field(default_factory=dict, repr=False, description="Raw plan payload")

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "BatteryPreheatPlan":
        """Build the typed plan from a raw gateway entry."""
        plan_id = payload.get("planId")
        end_data = payload.get("endData")
        valid = payload.get("isValid", payload.get("enabled", False))
        return cls(
            plan_id=str(plan_id) if plan_id is not None else None,
            plan_type=int(payload.get("planType") or 0),
            end_data=str(end_data) if end_data is not None else None,
            is_valid=valid is True or str(valid).lower() in ("1", "true"),
            raw=dict(payload),
        )


class FuelCondition(BaseModel):
    """Fuel tank telemetry of a PHEV / range-extender vehicle."""
    level_percent: Optional[int] = Field(default=None, description="Fuel level (%)")
    volume_l: Optional[float] = Field(default=None, description="Fuel volume in litres")
    tank_capacity_l: Optional[float] = Field(default=None, description="Tank capacity in litres")
    remaining_range_km: Optional[int] = Field(default=None, description="Fuel remaining range in km")
    temperature_c: Optional[float] = Field(default=None, description="Fuel temperature in Celsius")


class DoorsCondition(BaseModel):
    """Vehicle doors and trunk status."""
    locked: Optional[bool] = Field(
        default=None, description="Are doors locked; None when not reported"
    )
    driver_locked: Optional[bool] = Field(default=None, description="Is the driver door locked")
    passenger_locked: Optional[bool] = Field(default=None, description="Is the passenger door locked")
    driver_door_open: Optional[bool] = None
    passenger_door_open: Optional[bool] = None
    rear_left_door_open: Optional[bool] = None
    rear_right_door_open: Optional[bool] = None
    trunk_open: Optional[bool] = None
    hood_open: Optional[bool] = None


class WindowsCondition(BaseModel):
    """Vehicle window positions."""
    front_left_open: Optional[bool] = None
    front_right_open: Optional[bool] = None
    rear_left_open: Optional[bool] = None
    rear_right_open: Optional[bool] = None


class SeatStatus(BaseModel):
    """Heating and ventilation level of one seat."""
    heating_level: Optional[int] = Field(
        default=None, description="0-3 level, None when the vehicle did not report it"
    )
    ventilation_level: Optional[int] = Field(
        default=None, description="0-3 level, None when the vehicle did not report it"
    )


class SeatsCondition(BaseModel):
    """Per-position seat comfort status."""
    front_left: SeatStatus = Field(default_factory=SeatStatus)
    front_right: SeatStatus = Field(default_factory=SeatStatus)
    rear_left: SeatStatus = Field(default_factory=SeatStatus)
    rear_right: SeatStatus = Field(default_factory=SeatStatus)


class ClimateCondition(BaseModel):
    """AC and Climate status."""
    power_on: Optional[bool] = Field(
        default=None, description="AC power state; None when the vehicle did not report it"
    )
    target_temperature_c: Optional[float] = None
    inside_temperature_c: Optional[float] = None
    outside_temperature_c: Optional[float] = None
    humidity: Optional[float] = None
    inside_pm25: Optional[float] = None
    air_quality_level: Optional[int] = None
    defrost_on: Optional[bool] = Field(
        default=None, description="Front defrost state; None when not reported"
    )
    fan_level: Optional[int] = None
    steering_wheel_heater_on: Optional[bool] = Field(
        default=None, description="Steering wheel heater state; None when not reported"
    )
    steering_wheel_heater_level: Optional[int] = Field(
        default=None, description="Steering wheel heater level; None when not reported"
    )
    driver_seat_ventilation_level: int = 0
    driver_seat_heating_level: int = 0


class LampsCondition(BaseModel):
    """Exterior lamp status."""
    high_beam: Optional[bool] = None
    low_beam: Optional[bool] = None
    position_lamp: Optional[bool] = None
    front_fog: Optional[bool] = None
    rear_fog: Optional[bool] = None
    left_turn: Optional[bool] = None
    right_turn: Optional[bool] = None


class VehicleCondition(BaseModel):
    """Full Vehicle Status / Telemetry snapshot."""
    car_id: str
    vin: str
    total_odometer_km: Optional[float] = Field(default=None, description="Total odometer in km")
    mileage_yesterday_km: Optional[float] = Field(
        default=None, description="Mileage driven yesterday in km (MQTT)"
    )
    trip_mileage_km: Optional[float] = Field(
        default=None, description="Mileage since the current ignition cycle in km (MQTT)"
    )
    speed_kmh: Optional[float] = Field(default=None, description="Vehicle speed in km/h")
    gear: Optional[str] = Field(default=None, description="Raw gear signal value")
    epb_status: Optional[int] = Field(default=None, description="Raw electronic parking brake status")
    power_status: Optional[int] = Field(default=None, description="Raw power status value")
    vehicle_status: Optional[int] = Field(default=None, description="Raw vehicle status value")
    vehicle_state_label: Optional[str] = Field(
        default=None, description="Human-readable vehicle state (driving/parked)"
    )
    power_state_label: Optional[str] = Field(
        default=None, description="Human-readable power state (off/accessory/on)"
    )
    charge_state_label: Optional[str] = Field(
        default=None,
        description="Human-readable charge state (not_charging/ac_connected/...)",
    )
    engine_on: bool = Field(default=False, description="Is the engine/drivetrain running")
    connected: Optional[bool] = Field(default=None, description="Is the vehicle connected to the cloud")
    battery: BatteryCondition = Field(default_factory=BatteryCondition)
    fuel: FuelCondition = Field(default_factory=FuelCondition)
    doors: DoorsCondition = Field(default_factory=DoorsCondition)
    windows: WindowsCondition = Field(default_factory=WindowsCondition)
    seats: SeatsCondition = Field(default_factory=SeatsCondition)
    climate: ClimateCondition = Field(default_factory=ClimateCondition)
    tires: TiresCondition = Field(default_factory=TiresCondition)
    lamps: LampsCondition = Field(default_factory=LampsCondition)
    last_updated_timestamp: Optional[int] = Field(default=None, description="Unix timestamp of last report")
    raw_data: Optional[dict[str, Any]] = Field(default=None, description="Raw JSON telemetry response")
    mqtt_raw_data: Optional[dict[str, Any]] = Field(
        default=None,
        description="Original decrypted MQTT parameters, kept for diagnostics",
    )
