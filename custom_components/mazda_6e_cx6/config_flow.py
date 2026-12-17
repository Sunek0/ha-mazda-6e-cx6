"""Config flow for the Mazda 6e & CX-6e integration."""

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import (
    ConfigEntryState,
    ConfigSubentryFlow,
    OptionsFlowWithReload,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector

from .mazda import (
    AuthToken,
    MazdaAuthError,
    MazdaClient,
    MazdaConnectionError,
    MazdaError,
    MazdaPinError,
    MazdaRateLimitError,
    Vehicle,
)
from .const import (
    DOMAIN,
    CONF_EMAIL,
    CONF_LOGIN_METHOD,
    CONF_COUNTRY,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_CAC_TOKEN,
    CONF_PRIVATE_KEY,
    CONF_PUBLIC_KEY,
    CONF_CONTROL_PIN,
    CONF_STORE_PIN,
    CONF_DEVICE_ID,
    CONF_OS_VERSION,
    CONF_ENVIRONMENT,
    CONF_USER_ID,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_IDS,
    CONF_SCAN_INTERVAL,
    CONF_ENABLE_API_LOGGING,
    CONF_ENABLE_MQTT_CONTROLS,
    CONF_LIVE_TELEMETRY,
    CONF_CLIENT_PROFILE,
    CLIENT_PROFILE_REFERENCE,
    CLIENT_PROFILES,
    CONFIG_ENTRY_VERSION,
    MIN_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
    FROST_BELOW_DEFAULT,
    FROST_BELOW_MAX,
    FROST_BELOW_MIN,
    PLAN_ENABLED,
    PLAN_FROST,
    PLAN_FROST_BELOW,
    PLAN_TEMPERATURE,
    PLAN_TIME,
    PLAN_VEHICLE,
    PLAN_WEEKDAYS,
    SUBENTRY_PLAN,
    DEFAULT_COUNTRY,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_OS_VERSION,
    DEFAULT_ENVIRONMENT,
)
from .mazda.endpoints import MAZDA_ENVIRONMENTS
from .precondition import LEAD_MAX, LEAD_MIN, WEEKDAYS

_LOGGER = logging.getLogger(__name__)

LOGIN_METHOD_PASSWORD = "password"
LOGIN_METHOD_EMAIL = "email"
LOGIN_METHOD_OPTIONS = {
    LOGIN_METHOD_PASSWORD: "Email and password",
    LOGIN_METHOD_EMAIL: "Email verification code",
}

COUNTRY_OPTIONS = {
    "ES": "España (+34)",
    "PT": "Portugal (+351)",
    "GB": "United Kingdom (+44)",
    "IE": "Ireland (+353)",
    "FR": "France (+33)",
    "DE": "Germany (+49)",
    "IT": "Italy (+39)",
    "GR": "Greece (+30)",
    "NL": "Netherlands (+31)",
    "BE": "Belgium (+32)",
    "LU": "Luxembourg (+352)",
    "CH": "Switzerland (+41)",
    "AT": "Austria (+43)",
    "IL": "Israel (+972)",
}

CODE_SCHEMA = vol.Schema({vol.Required("code"): str})
AUTH_CODE_SCHEMA = vol.Schema({vol.Required("auth_code"): str})


def _login_error(err: MazdaError) -> str:
    """Map a login failure to a user-facing form error key."""
    if isinstance(err, MazdaRateLimitError):
        return "too_many_codes"
    message = str(err)
    if "CAC_1_1_01_024" in message:
        return "account_not_registered"
    if "APP_1_1_07_002" in message:
        return "bad_code"
    if isinstance(err, MazdaAuthError):
        return "invalid_auth"
    return "cannot_connect"


def _account_email(entry: config_entries.ConfigEntry) -> str:
    """Get the verified identity used by both current and migrated entries."""
    email = str(entry.data.get(CONF_EMAIL) or "").strip().lower()
    if email:
        return email
    unique_id = entry.unique_id or ""
    return unique_id.strip().lower() if "@" in unique_id else ""


def _matches_account(
    entry: config_entries.ConfigEntry, user_id: str, email: str, vehicles: list[Vehicle]
) -> bool:
    previous_user_id = entry.data.get(CONF_USER_ID)
    if previous_user_id and user_id:
        return str(previous_user_id) == str(user_id)
    if previous_email := _account_email(entry):
        return email.strip().lower() == previous_email
    if previous_user_id:
        return False

    vehicle_ids = {
        str(identifier)
        for identifier in (
            *(entry.data.get(CONF_VEHICLE_IDS) or []),
            entry.data.get(CONF_VEHICLE_ID),
            entry.unique_id,
        )
        if identifier
    }
    return any(vehicle_ids.intersection((vehicle.car_id, vehicle.vin)) for vehicle in vehicles)


def _vehicle_device_entry(
    hass: HomeAssistant, car_id: str, vin: str | None = None
) -> config_entries.ConfigEntry | None:
    """Return the config entry that owns a vehicle device, if any."""
    registry = dr.async_get(hass)
    identity = vin or car_id
    # 2026.3 only has async_get_device; newer releases deprecate it because
    # identifiers are no longer unique across config entries, so prefer the
    # plural lookup when the running Home Assistant provides it.
    async_get_devices = getattr(registry, "async_get_devices", None)
    if async_get_devices is not None:
        devices = async_get_devices(identifiers={(DOMAIN, identity)})
    else:
        device = registry.async_get_device(identifiers={(DOMAIN, identity)})
        devices = [] if device is None else [device]

    for device in devices:
        if device.primary_config_entry is not None:
            return hass.config_entries.async_get_entry(device.primary_config_entry)
    return None


class MazdaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Mazda 6e & CX-6e."""

    VERSION = CONFIG_ENTRY_VERSION

    def __init__(self) -> None:
        """Initialize flow."""
        self._pending_login: dict[str, Any] = {}
        self._pending_client: MazdaClient | None = None
        self._pending_token: AuthToken | None = None
        self._pending_email: str = ""
        self._reauth_identity: dict[str, Any] = {}

    @callback
    def async_remove(self) -> None:
        """Close a pending login client when the flow is discarded."""
        if self._pending_client is not None:
            self.hass.async_create_task(self._pending_client.close())
            self._pending_client = None
            self._pending_token = None

    # ------------------------------------------------------------------ user
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step (login method selection)."""
        if user_input is not None:
            if user_input[CONF_LOGIN_METHOD] == LOGIN_METHOD_EMAIL:
                return await self.async_step_intl_email()
            return await self.async_step_email_password()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_LOGIN_METHOD, default=LOGIN_METHOD_PASSWORD
                ): vol.In(LOGIN_METHOD_OPTIONS),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    def _login_client(
        self,
        country: str,
        environment: str = DEFAULT_ENVIRONMENT,
        client_profile: str = CLIENT_PROFILE_REFERENCE,
    ) -> MazdaClient:
        """Build a client reusing the reauth entry identity, when present."""
        return MazdaClient(
            country=country,
            environment=environment,
            client_profile=client_profile,
            device_id=self._reauth_identity.get(CONF_DEVICE_ID),
            private_key_pem=self._reauth_identity.get(CONF_PRIVATE_KEY),
            public_key=self._reauth_identity.get(CONF_PUBLIC_KEY),
        )

    # -------------------------------------------------------------- password
    def _password_schema(
        self,
        country: str = DEFAULT_COUNTRY,
        email: str = "",
        environment: str = DEFAULT_ENVIRONMENT,
    ) -> vol.Schema:
        """Return the email/password form, keeping the entered values."""
        return vol.Schema(
            {
                vol.Required(CONF_COUNTRY, default=country): vol.In(COUNTRY_OPTIONS),
                vol.Required(CONF_ENVIRONMENT, default=environment): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=item.id, label=item.label
                            )
                            for item in MAZDA_ENVIRONMENTS.values()
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_EMAIL, default=email): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
                ),
                vol.Required("password"): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.PASSWORD
                    )
                ),
            }
        )

    async def async_step_email_password(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Log in with the account email and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            country = user_input.get(CONF_COUNTRY, DEFAULT_COUNTRY)
            environment = user_input.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT)
            email = str(user_input[CONF_EMAIL]).strip()
            password = str(user_input["password"])
            client = self._login_client(
                country,
                environment,
                self._reauth_identity.get(
                    CONF_CLIENT_PROFILE, CLIENT_PROFILE_REFERENCE
                ),
            )
            try:
                token = await client.login_with_email_password(
                    email, password, sales_country=country
                )
            except MazdaError as err:
                _LOGGER.warning("Mazda password login failed: %s", err)
                errors["base"] = _login_error(err)
                await client.close()
            else:
                if client.private_key_pem is None:
                    await client.close()
                    errors["base"] = "cannot_connect"
                else:
                    info = {
                        CONF_COUNTRY: country,
                        CONF_ENVIRONMENT: environment,
                        CONF_EMAIL: email,
                        CONF_LOGIN_METHOD: LOGIN_METHOD_PASSWORD,
                    }
                    if token.email_verify:
                        return await self._async_begin_device_verification(
                            client, token, info, errors=errors
                        )
                    return await self._async_finish_login(
                        client,
                        token,
                        info,
                        step_id="email_password",
                        errors=errors,
                        data_schema=self._password_schema(country, email),
                    )

        default_country = (
            str(user_input.get(CONF_COUNTRY, DEFAULT_COUNTRY))
            if user_input
            else self._reauth_identity.get(CONF_COUNTRY, DEFAULT_COUNTRY)
        )
        default_environment = (
            str(user_input.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT))
            if user_input
            else self._reauth_identity.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT)
        )
        default_email = (
            str(user_input.get(CONF_EMAIL, ""))
            if user_input
            else self._reauth_identity.get(CONF_EMAIL, "")
        )
        return self.async_show_form(
            step_id="email_password",
            data_schema=self._password_schema(
                default_country, default_email, default_environment
            ),
            errors=errors,
        )

    # ----------------------------------------------------------- email code
    async def async_step_intl_email(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Request an email verification code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            country = user_input.get(CONF_COUNTRY, DEFAULT_COUNTRY)
            environment = user_input.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT)
            email = str(user_input[CONF_EMAIL]).strip()
            client = self._login_client(
                country,
                environment,
                self._reauth_identity.get(
                    CONF_CLIENT_PROFILE, CLIENT_PROFILE_REFERENCE
                ),
            )
            try:
                await client.request_email_code(email)
            except MazdaError as err:
                _LOGGER.warning("Mazda email code request failed: %s", err)
                errors["base"] = _login_error(err)
            else:
                self._pending_login = {
                    CONF_COUNTRY: country,
                    CONF_ENVIRONMENT: environment,
                    CONF_EMAIL: email,
                    CONF_LOGIN_METHOD: LOGIN_METHOD_EMAIL,
                }
                return await self.async_step_intl_email_code()
            finally:
                await client.close()

        default_environment = self._reauth_identity.get(
            CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_COUNTRY, default=DEFAULT_COUNTRY): vol.In(
                    COUNTRY_OPTIONS
                ),
                vol.Required(
                    CONF_ENVIRONMENT, default=default_environment
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=item.id, label=item.label
                            )
                            for item in MAZDA_ENVIRONMENTS.values()
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_EMAIL): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
                ),
            }
        )
        return self.async_show_form(
            step_id="intl_email", data_schema=schema, errors=errors
        )

    async def async_step_intl_email_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Complete the email login with the verification code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            info = self._pending_login
            client = self._login_client(
                info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
                info.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT),
                self._reauth_identity.get(
                    CONF_CLIENT_PROFILE, CLIENT_PROFILE_REFERENCE
                ),
            )
            try:
                token = await client.login_with_email_code(
                    info[CONF_EMAIL],
                    str(user_input["auth_code"]).strip(),
                    sales_country=info[CONF_COUNTRY],
                )
            except MazdaError as err:
                errors["base"] = _login_error(err)
                await client.close()
            else:
                if client.private_key_pem is None:
                    await client.close()
                    errors["base"] = "cannot_connect"
                else:
                    return await self._async_finish_login(
                        client,
                        token,
                        info,
                        step_id="intl_email_code",
                        errors=errors,
                        data_schema=AUTH_CODE_SCHEMA,
                    )

        return self.async_show_form(
            step_id="intl_email_code", data_schema=AUTH_CODE_SCHEMA, errors=errors
        )

    async def _async_begin_device_verification(
        self,
        client: MazdaClient,
        token: AuthToken,
        info: dict[str, Any],
        *,
        errors: dict[str, str],
    ) -> FlowResult:
        """Request the code for an unknown device and show the code step."""
        self._pending_client = client
        self._pending_token = token
        self._pending_login = info
        self._pending_email = str(info.get(CONF_EMAIL, ""))
        try:
            await client.request_device_code(self._pending_email)
        except MazdaError as err:
            _LOGGER.warning("Mazda device code request failed: %s", err)
            await client.close()
            email = self._pending_email
            self._pending_client = None
            self._pending_token = None
            self._pending_login = {}
            self._pending_email = ""
            errors["base"] = _login_error(err)
            return self.async_show_form(
                step_id="email_password",
                data_schema=self._password_schema(
                    info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
                    email,
                    info.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT),
                ),
                errors=errors,
            )
        return await self.async_step_intl_device_code()

    async def async_step_intl_device_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Complete the new-device email verification."""
        errors: dict[str, str] = {}
        client = self._pending_client
        token = self._pending_token
        if client is None or token is None:
            return self.async_abort(reason="login_expired")

        if user_input is not None:
            try:
                await client.verify_device_code(
                    self._pending_email, str(user_input["code"]).strip()
                )
            except MazdaConnectionError:
                errors["base"] = "cannot_connect"
            except MazdaRateLimitError:
                errors["base"] = "too_many_codes"
            except MazdaAuthError:
                errors["base"] = "invalid_auth"
            except MazdaError as err:
                _LOGGER.warning("Mazda device verification failed: %s", err)
                errors["base"] = "bad_code"
            else:
                info = self._pending_login
                country = info.get(CONF_COUNTRY, DEFAULT_COUNTRY)
                email = info.get(CONF_EMAIL, "")
                self._pending_client = None
                self._pending_token = None
                self._pending_login = {}
                self._pending_email = ""
                return await self._async_finish_login(
                    client,
                    token,
                    info,
                    step_id="email_password",
                    errors=errors,
                    data_schema=self._password_schema(country, email),
                )

        return self.async_show_form(
            step_id="intl_device_code",
            data_schema=CODE_SCHEMA,
            errors=errors,
            description_placeholders={"email": self._pending_email},
        )

    async def _async_finish_login(
        self,
        client: MazdaClient,
        token: AuthToken,
        info: dict[str, Any],
        *,
        step_id: str,
        errors: dict[str, str],
        data_schema: vol.Schema | None = None,
    ) -> FlowResult:
        """Validate the account and create or reauthenticate the entry."""
        try:
            vehicles = await client.get_vehicles()
        except MazdaError as err:
            errors["base"] = _login_error(err)
            await client.close()
            return self.async_show_form(
                step_id=step_id,
                data_schema=data_schema or AUTH_CODE_SCHEMA,
                errors=errors,
            )
        if not vehicles:
            await client.close()
            errors["base"] = "no_vehicles"
            return self.async_show_form(
                step_id=step_id,
                data_schema=data_schema or AUTH_CODE_SCHEMA,
                errors=errors,
            )

        if self.source != config_entries.SOURCE_REAUTH:
            for candidate in vehicles:
                if _vehicle_device_entry(
                    self.hass, candidate.car_id, candidate.vin
                ) is not None:
                    await client.close()
                    return self.async_abort(reason="already_configured")

        email = str(info.get(CONF_EMAIL, "")).strip()
        data_updates = {
            CONF_ACCESS_TOKEN: token.access_token,
            CONF_REFRESH_TOKEN: token.refresh_token or "",
            CONF_CAC_TOKEN: token.cac_token or "",
            CONF_USER_ID: token.user_id or client.user_id or "",
            CONF_PRIVATE_KEY: client.private_key_pem or "",
            CONF_PUBLIC_KEY: client.public_key or "",
            CONF_DEVICE_ID: client.device_id,
            CONF_COUNTRY: info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
            CONF_EMAIL: email,
        }
        await client.close()

        if self.source == config_entries.SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            options = {
                **entry.options,
                CONF_ENVIRONMENT: info.get(
                    CONF_ENVIRONMENT,
                    entry.options.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT),
                ),
                CONF_CLIENT_PROFILE: self._reauth_identity.get(
                    CONF_CLIENT_PROFILE, CLIENT_PROFILE_REFERENCE
                ),
            }
            unique_id = email.lower() if email else entry.unique_id
            taken = any(
                other.entry_id != entry.entry_id
                and other.unique_id == unique_id
                for other in self.hass.config_entries.async_entries(DOMAIN)
            )
            if taken or not _matches_account(entry, data_updates[CONF_USER_ID], email, vehicles):
                errors["base"] = "wrong_account"
                return self.async_show_form(
                    step_id=step_id,
                    data_schema=data_schema or AUTH_CODE_SCHEMA,
                    errors=errors,
                )
            if not data_updates[CONF_USER_ID]:
                data_updates[CONF_USER_ID] = entry.data.get(CONF_USER_ID, "")
            return self.async_update_reload_and_abort(
                entry,
                unique_id=unique_id,
                data_updates=data_updates,
                options=options,
                reason="reauth_successful",
            )

        await self.async_set_unique_id(email.lower())
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=email,
            options={
                CONF_ENVIRONMENT: info.get(
                    CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT
                ),
                CONF_CLIENT_PROFILE: CLIENT_PROFILE_REFERENCE,
            },
            data={
                CONF_ACCESS_TOKEN: data_updates[CONF_ACCESS_TOKEN],
                CONF_REFRESH_TOKEN: data_updates[CONF_REFRESH_TOKEN],
                CONF_CAC_TOKEN: data_updates[CONF_CAC_TOKEN],
                CONF_USER_ID: data_updates[CONF_USER_ID],
                CONF_PRIVATE_KEY: data_updates[CONF_PRIVATE_KEY],
                CONF_PUBLIC_KEY: data_updates[CONF_PUBLIC_KEY],
                CONF_DEVICE_ID: data_updates[CONF_DEVICE_ID],
                CONF_COUNTRY: data_updates[CONF_COUNTRY],
                CONF_EMAIL: data_updates[CONF_EMAIL],
                CONF_CONTROL_PIN: "",
            },
        )

    # ------------------------------------------------------------- reauth
    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Start the reauthentication flow from the stored account identity."""
        entry = self._get_reauth_entry()
        self._reauth_identity = {
            CONF_DEVICE_ID: entry.data.get(CONF_DEVICE_ID),
            CONF_PRIVATE_KEY: entry.data.get(CONF_PRIVATE_KEY),
            CONF_PUBLIC_KEY: entry.data.get(CONF_PUBLIC_KEY),
            CONF_EMAIL: _account_email(entry),
            CONF_COUNTRY: entry.data.get(CONF_COUNTRY, DEFAULT_COUNTRY),
            CONF_ENVIRONMENT: entry.options.get(
                CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT
            ),
            CONF_CLIENT_PROFILE: entry.options.get(
                CONF_CLIENT_PROFILE, CLIENT_PROFILE_REFERENCE
            ),
        }
        return await self.async_step_email_password()

    # ------------------------------------------------------------- subentries
    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: config_entries.ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the departure-plan subentry flow for command-capable entries."""
        if not config_entry.data.get(CONF_PRIVATE_KEY):
            return {}
        return {SUBENTRY_PLAN: DeparturePlanFlow}

    # ------------------------------------------------------------- options
    @staticmethod
    @config_entries.callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OptionsFlowWithReload:
        """Create the options flow."""
        return MazdaOptionsFlow()


class MazdaOptionsFlow(OptionsFlowWithReload):
    """Options for Mazda 6e & CX-6e entries."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage integration options."""
        options = self.config_entry.options
        errors: dict[str, str] = {}
        placeholders = {"attempts": "?"}
        current_environment = options.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT)

        if user_input is not None:
            new_options = {
                key: value
                for key, value in user_input.items()
                if key not in (CONF_CONTROL_PIN, CONF_STORE_PIN)
            }
            pin = str(user_input.get(CONF_CONTROL_PIN) or "").strip()
            if user_input.get(CONF_STORE_PIN):
                if pin:
                    errors = await self._async_check_pin(pin, placeholders)
                    if not errors:
                        new_options[CONF_CONTROL_PIN] = pin
                elif options.get(CONF_CONTROL_PIN):
                    new_options[CONF_CONTROL_PIN] = options[CONF_CONTROL_PIN]
                else:
                    errors[CONF_CONTROL_PIN] = "pin_required"
            if not errors:
                if new_options.get(CONF_ENVIRONMENT, current_environment) != DEFAULT_ENVIRONMENT:
                    new_options.pop(CONF_LIVE_TELEMETRY, None)
                return self.async_create_entry(title="", data=new_options)

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_SCAN_INTERVAL,
                    default=defaults.get(
                        CONF_SCAN_INTERVAL,
                        options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                    ),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="min",
                    )
                ),
                vol.Optional(
                    CONF_STORE_PIN,
                    default=bool(
                        defaults.get(
                            CONF_STORE_PIN, options.get(CONF_CONTROL_PIN)
                        )
                    ),
                ): bool,
                vol.Optional(
                    CONF_CONTROL_PIN,
                    default=defaults.get(CONF_CONTROL_PIN, ""),
                ): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.PASSWORD
                    )
                ),
                vol.Optional(
                    CONF_ENABLE_API_LOGGING,
                    default=defaults.get(
                        CONF_ENABLE_API_LOGGING,
                        options.get(CONF_ENABLE_API_LOGGING, False),
                    ),
                ): bool,
                vol.Optional(
                    CONF_ENABLE_MQTT_CONTROLS,
                    default=defaults.get(
                        CONF_ENABLE_MQTT_CONTROLS,
                        options.get(CONF_ENABLE_MQTT_CONTROLS, False),
                    ),
                ): bool,
                **(
                    {
                        vol.Optional(
                            CONF_LIVE_TELEMETRY,
                            default=defaults.get(
                                CONF_LIVE_TELEMETRY, options.get(CONF_LIVE_TELEMETRY, False)
                            ),
                        ): bool,
                    }
                    if current_environment == DEFAULT_ENVIRONMENT
                    else {}
                ),
                vol.Optional(
                    CONF_OS_VERSION,
                    default=defaults.get(
                        CONF_OS_VERSION,
                        options.get(CONF_OS_VERSION, DEFAULT_OS_VERSION),
                    ),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["15", "14", "13", "12", "11", "10", "9"],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_ENVIRONMENT,
                    default=defaults.get(
                        CONF_ENVIRONMENT,
                        options.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT),
                    ),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=environment.id, label=environment.label
                            )
                            for environment in MAZDA_ENVIRONMENTS.values()
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_CLIENT_PROFILE,
                    default=defaults.get(
                        CONF_CLIENT_PROFILE,
                        options.get(
                            CONF_CLIENT_PROFILE, CLIENT_PROFILE_REFERENCE
                        ),
                    ),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(CLIENT_PROFILES),
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_CLIENT_PROFILE,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_check_pin(
        self, pin: str, placeholders: dict[str, str]
    ) -> dict[str, str]:
        """Validate the PIN against the gateway before saving it."""
        if len(pin) != 6 or not pin.isdigit():
            return {CONF_CONTROL_PIN: "invalid_pin_format"}
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None:
            return {"base": "not_loaded"}
        try:
            await coordinator.client.check_control_code(pin)
        except MazdaPinError as err:
            if err.attempts_left is not None:
                placeholders["attempts"] = str(err.attempts_left)
                return {CONF_CONTROL_PIN: "invalid_pin_attempts"}
            return {CONF_CONTROL_PIN: "invalid_pin"}
        except MazdaRateLimitError as err:
            code = getattr(err, "code", None)
            if code == "HW_1_1_01_047" or "control-code" in str(err).lower():
                return {CONF_CONTROL_PIN: "pin_locked"}
            return {"base": "rate_limited"}
        except MazdaConnectionError:
            return {"base": "cannot_connect"}
        except MazdaError:
            _LOGGER.exception("Could not verify the Mazda control PIN")
            return {"base": "unknown"}
        return {}


def _plan_schema(
    defaults: dict[str, Any], vehicles: dict[str, str]
) -> vol.Schema:
    """Build the departure-plan form."""
    fields: dict[Any, Any] = {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): selector.TextSelector(),
        vol.Required(
            PLAN_TIME, default=defaults.get(PLAN_TIME, "07:30:00")
        ): selector.TimeSelector(),
        vol.Required(
            PLAN_WEEKDAYS, default=list(defaults.get(PLAN_WEEKDAYS, WEEKDAYS[:5]))
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(WEEKDAYS),
                multiple=True,
                mode=selector.SelectSelectorMode.LIST,
                translation_key="weekday",
            )
        ),
        vol.Required(
            PLAN_TEMPERATURE, default=defaults.get(PLAN_TEMPERATURE, 21.0)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=16.0,
                max=30.0,
                step=0.5,
                mode=selector.NumberSelectorMode.BOX,
                unit_of_measurement="°C",
            )
        ),
        vol.Required(
            PLAN_FROST, default=defaults.get(PLAN_FROST, False)
        ): selector.BooleanSelector(),
        vol.Required(
            PLAN_FROST_BELOW,
            default=defaults.get(PLAN_FROST_BELOW, FROST_BELOW_DEFAULT),
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=FROST_BELOW_MIN,
                max=FROST_BELOW_MAX,
                step=0.5,
                mode=selector.NumberSelectorMode.BOX,
                unit_of_measurement="°C",
            )
        ),
    }
    if len(vehicles) > 1:
        fields[
            vol.Required(
                PLAN_VEHICLE,
                default=defaults.get(PLAN_VEHICLE, next(iter(vehicles))),
            )
        ] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=vid, label=name)
                    for vid, name in vehicles.items()
                ],
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
    return vol.Schema(fields)


def _plan_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Validate the departure-plan fields that need a cross-field check."""
    if not str(user_input.get(CONF_NAME, "")).strip():
        return {CONF_NAME: "name_required"}
    if not user_input.get(PLAN_WEEKDAYS):
        return {PLAN_WEEKDAYS: "weekday_required"}
    return {}


def _plan_data(user_input: dict[str, Any]) -> dict[str, Any]:
    """Normalize the form values into subentry data."""
    return {
        PLAN_TIME: str(user_input[PLAN_TIME])[:5],
        PLAN_WEEKDAYS: [day for day in WEEKDAYS if day in user_input[PLAN_WEEKDAYS]],
        PLAN_TEMPERATURE: float(user_input[PLAN_TEMPERATURE]),
        PLAN_FROST: bool(user_input[PLAN_FROST]),
        PLAN_FROST_BELOW: float(user_input[PLAN_FROST_BELOW]),
    }


class DeparturePlanFlow(ConfigSubentryFlow):
    """Add or reconfigure a departure plan."""

    def _vehicles(self) -> dict[str, str]:
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return {}
        coordinator = entry.runtime_data.coordinator
        return {
            vehicle.car_id: vehicle.car_name
            or vehicle.series_name
            or "Mazda 6e / CX-6e"
            for vehicle in coordinator.vehicles
        }

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Create a departure plan."""
        vehicles = self._vehicles()
        if not vehicles:
            return self.async_abort(reason="not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _plan_errors(user_input)
            if not errors:
                return self.async_create_entry(
                    title=str(user_input[CONF_NAME]).strip(),
                    data={
                        **_plan_data(user_input),
                        PLAN_VEHICLE: user_input.get(
                            PLAN_VEHICLE, next(iter(vehicles))
                        ),
                        PLAN_ENABLED: True,
                    },
                )
        return self.async_show_form(
            step_id="user",
            data_schema=_plan_schema(user_input or {}, vehicles),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit an existing departure plan."""
        subentry = self._get_reconfigure_subentry()
        vehicles = self._vehicles()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _plan_errors(user_input)
            if not errors:
                vehicle = (
                    {PLAN_VEHICLE: user_input[PLAN_VEHICLE]}
                    if PLAN_VEHICLE in user_input
                    else {}
                )
                return self.async_update_and_abort(
                    self._get_entry(),
                    subentry,
                    title=str(user_input[CONF_NAME]).strip(),
                    data={**subentry.data, **_plan_data(user_input), **vehicle},
                )
        defaults = user_input or {
            **subentry.data,
            CONF_NAME: subentry.title,
            PLAN_TIME: f"{subentry.data[PLAN_TIME]}:00",
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_plan_schema(defaults, vehicles),
            errors=errors,
        )
