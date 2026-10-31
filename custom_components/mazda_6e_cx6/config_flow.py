"""Config flow for the Mazda 6e & CX-6e integration."""

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import OptionsFlowWithReload
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector

from .mazda import (
    AuthToken,
    MazdaAuthError,
    MazdaClient,
    MazdaError,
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
    CONF_DEVICE_ID,
    CONF_OS_VERSION,
    CONF_ENVIRONMENT,
    CONF_USER_ID,
    CONF_VEHICLE_ID,
    CONF_SCAN_INTERVAL,
    CONF_ENABLE_API_LOGGING,
    CONF_ENABLE_MQTT_CONTROLS,
    DEFAULT_COUNTRY,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_OS_VERSION,
    DEFAULT_ENVIRONMENT,
)
from .mazda.endpoints import MAZDA_ENVIRONMENTS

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


def _vehicle_device_entry(
    hass: HomeAssistant, car_id: str
) -> config_entries.ConfigEntry | None:
    """Return the config entry that owns a vehicle device, if any."""
    registry = dr.async_get(hass)
    # 2026.3 only has async_get_device; newer releases deprecate it because
    # identifiers are no longer unique across config entries, so prefer the
    # plural lookup when the running Home Assistant provides it.
    async_get_devices = getattr(registry, "async_get_devices", None)
    if async_get_devices is not None:
        devices = async_get_devices(identifiers={(DOMAIN, car_id)})
    else:
        device = registry.async_get_device(identifiers={(DOMAIN, car_id)})
        devices = [] if device is None else [device]

    for device in devices:
        if device.primary_config_entry is not None:
            return hass.config_entries.async_get_entry(device.primary_config_entry)
    return None


class MazdaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Mazda 6e & CX-6e."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize flow."""
        self._pending_login: dict[str, Any] = {}
        self._reauth_identity: dict[str, Any] = {}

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

    def _login_client(self, country: str) -> MazdaClient:
        """Build a client reusing the reauth entry identity, when present."""
        return MazdaClient(
            country=country,
            device_id=self._reauth_identity.get(CONF_DEVICE_ID),
            private_key_pem=self._reauth_identity.get(CONF_PRIVATE_KEY),
            public_key=self._reauth_identity.get(CONF_PUBLIC_KEY),
        )

    # -------------------------------------------------------------- password
    async def async_step_email_password(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Log in with the account email and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            country = user_input.get(CONF_COUNTRY, DEFAULT_COUNTRY)
            email = str(user_input[CONF_EMAIL]).strip()
            password = str(user_input["password"])
            client = self._login_client(country)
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
                    return await self._async_finish_login(
                        client,
                        token,
                        {
                            CONF_COUNTRY: country,
                            CONF_EMAIL: email,
                            CONF_LOGIN_METHOD: LOGIN_METHOD_PASSWORD,
                        },
                        step_id="email_password",
                        errors=errors,
                    )

        schema = vol.Schema(
            {
                vol.Required(CONF_COUNTRY, default=DEFAULT_COUNTRY): vol.In(
                    COUNTRY_OPTIONS
                ),
                vol.Required(CONF_EMAIL): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
                ),
                vol.Required("password"): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.PASSWORD
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="email_password", data_schema=schema, errors=errors
        )

    # ----------------------------------------------------------- email code
    async def async_step_intl_email(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Request an email verification code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            country = user_input.get(CONF_COUNTRY, DEFAULT_COUNTRY)
            email = str(user_input[CONF_EMAIL]).strip()
            client = self._login_client(country)
            try:
                await client.request_email_code(email)
            except MazdaError as err:
                _LOGGER.warning("Mazda email code request failed: %s", err)
                errors["base"] = _login_error(err)
            else:
                self._pending_login = {
                    CONF_COUNTRY: country,
                    CONF_EMAIL: email,
                    CONF_LOGIN_METHOD: LOGIN_METHOD_EMAIL,
                }
                return await self.async_step_intl_email_code()
            finally:
                await client.close()

        schema = vol.Schema(
            {
                vol.Required(CONF_COUNTRY, default=DEFAULT_COUNTRY): vol.In(
                    COUNTRY_OPTIONS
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
            client = self._login_client(info.get(CONF_COUNTRY, DEFAULT_COUNTRY))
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
                        client, token, info, step_id="intl_email_code", errors=errors
                    )

        schema = vol.Schema({vol.Required("auth_code"): str})
        return self.async_show_form(
            step_id="intl_email_code", data_schema=schema, errors=errors
        )

    async def _async_finish_login(
        self,
        client: MazdaClient,
        token: AuthToken,
        info: dict[str, Any],
        *,
        step_id: str,
        errors: dict[str, str],
    ) -> FlowResult:
        """Validate the account and create or reauthenticate the entry."""
        try:
            vehicles = await client.get_vehicles()
        except MazdaError as err:
            errors["base"] = _login_error(err)
            await client.close()
            return self.async_show_form(
                step_id=step_id,
                data_schema=vol.Schema({vol.Required("auth_code"): str}),
                errors=errors,
            )
        if not vehicles:
            await client.close()
            errors["base"] = "no_vehicles"
            return self.async_show_form(
                step_id=step_id,
                data_schema=vol.Schema({vol.Required("auth_code"): str}),
                errors=errors,
            )

        if self.source != config_entries.SOURCE_REAUTH:
            for candidate in vehicles:
                if _vehicle_device_entry(self.hass, candidate.car_id) is not None:
                    await client.close()
                    return self.async_abort(reason="already_configured")

        if self.source == config_entries.SOURCE_REAUTH:
            configured = self._get_reauth_entry().data.get(CONF_VEHICLE_ID)
            vehicle = next(
                (candidate for candidate in vehicles if candidate.car_id == configured),
                None,
            )
            if vehicle is None:
                await client.close()
                return self.async_show_form(
                    step_id=step_id,
                    data_schema=vol.Schema({vol.Required("auth_code"): str}),
                    errors={"base": "wrong_account"},
                )
        else:
            vehicle = vehicles[0]
        data_updates = {
            CONF_ACCESS_TOKEN: token.access_token,
            CONF_REFRESH_TOKEN: token.refresh_token or "",
            CONF_CAC_TOKEN: token.cac_token or "",
            CONF_USER_ID: token.user_id or client.user_id or "",
            CONF_PRIVATE_KEY: client.private_key_pem or "",
            CONF_PUBLIC_KEY: client.public_key or "",
            CONF_DEVICE_ID: client.device_id,
            CONF_VEHICLE_ID: vehicle.car_id,
            CONF_COUNTRY: info.get(CONF_COUNTRY, DEFAULT_COUNTRY),
            CONF_EMAIL: info.get(CONF_EMAIL, ""),
        }
        await client.close()

        if self.source == config_entries.SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            return self.async_update_reload_and_abort(
                entry, data_updates=data_updates, reason="reauth_successful"
            )

        await self.async_set_unique_id(vehicle.vin or vehicle.car_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=vehicle.car_name or vehicle.series_name or "Mazda 6e / CX-6e",
            data={
                CONF_ACCESS_TOKEN: data_updates[CONF_ACCESS_TOKEN],
                CONF_REFRESH_TOKEN: data_updates[CONF_REFRESH_TOKEN],
                CONF_CAC_TOKEN: data_updates[CONF_CAC_TOKEN],
                CONF_USER_ID: data_updates[CONF_USER_ID],
                CONF_PRIVATE_KEY: data_updates[CONF_PRIVATE_KEY],
                CONF_PUBLIC_KEY: data_updates[CONF_PUBLIC_KEY],
                CONF_DEVICE_ID: data_updates[CONF_DEVICE_ID],
                CONF_VEHICLE_ID: data_updates[CONF_VEHICLE_ID],
                CONF_COUNTRY: data_updates[CONF_COUNTRY],
                CONF_EMAIL: data_updates[CONF_EMAIL],
                CONF_CONTROL_PIN: "",
            },
        )

    # ------------------------------------------------------------- reauth
    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Start the reauthentication flow."""
        entry = self._get_reauth_entry()
        self._reauth_identity = {
            CONF_DEVICE_ID: entry.data.get(CONF_DEVICE_ID),
            CONF_PRIVATE_KEY: entry.data.get(CONF_PRIVATE_KEY),
            CONF_PUBLIC_KEY: entry.data.get(CONF_PUBLIC_KEY),
        }
        return await self.async_step_user()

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
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_SCAN_INTERVAL,
                    default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=30,
                        max=3600,
                        step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Optional(
                    CONF_CONTROL_PIN, default=options.get(CONF_CONTROL_PIN, "")
                ): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.PASSWORD
                    )
                ),
                vol.Optional(
                    CONF_ENABLE_API_LOGGING,
                    default=options.get(CONF_ENABLE_API_LOGGING, False),
                ): bool,
                vol.Optional(
                    CONF_ENABLE_MQTT_CONTROLS,
                    default=options.get(CONF_ENABLE_MQTT_CONTROLS, False),
                ): bool,
                vol.Optional(
                    CONF_OS_VERSION,
                    default=options.get(CONF_OS_VERSION, DEFAULT_OS_VERSION),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["15", "14", "13", "12", "11", "10", "9"],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_ENVIRONMENT,
                    default=options.get(CONF_ENVIRONMENT, DEFAULT_ENVIRONMENT),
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
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
