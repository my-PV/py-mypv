"""Copyright 2026 my-PV GmbH, Austria.

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.

The my-PV library.
"""

from abc import ABC, abstractmethod
import asyncio
import contextlib
from enum import StrEnum
import logging
import re
import time
from typing import Any, Final

from aiohttp import ClientSession

from .configs import read_config
from .connection import (
    MyPVCloudConnection,
    MyPVConnection,
    MyPVHTTPConnection,
    MyPVHTTPSConnection,
    _MyPVRequestCancelledError,
)
from .exceptions import (
    MyPVAuthenticationError,
    MyPVConnectionError,
    MyPVDeviceNotSupportedError,
    MyPVException,
    MyPVNotSupportedError,
    MyPVTooManyRequestsError,
)

logger = logging.getLogger(__name__)

CLOUD_FRONTEND = "https://live.my-pv.com/"

_IGNORED_SETUP_KEYS: Final[list[str]] = [
    "fwversion",
    "psversion",
    "hwvers",
    "serialno",
    "macadr",
]
_IGNORED_DATA_KEYS: Final[list[str]] = [
    "device",
]
_BOOST_SETUP_KEYS: Final[list[str]] = [
    "boostactive",
    "bsttof1",
    "bsttof2",
    "bstton1",
    "bstton2",
    "bstwd1",
    "bstwd2",
    "bstwd3",
    "bstwd4",
    "bstwd5",
    "bstwd6",
    "bstwd7",
    "ww1boost",
]

_FW_VERSION_COMPARE_RE = re.compile("([<>=]*)[a-z]([0-9]*)")

_AC_ELWA_E_CONFIG: Final = "16012"  # AC ELWA-E family, also used for emulation
_SETUP_REFRESH_EVERY: Final = 6  # refresh setup values on every 6th poll


class MyPVDeviceMainMode(StrEnum):
    """The different modes a my-PV device can support."""

    HOT_WATER = "boiler"
    SPACE_HEATING = "space_heating"
    HEATPUMP = "heatpump"
    PWM = "pwm"


class MyPVDevice(ABC):
    """my-PV base class for interfacing with my-PV devices."""

    advanced: bool = False

    _serial_number: str
    _model: str
    _hardware_version: str | None = None
    _firmware_version: str | None = None
    _mac_address: str | None = None

    _connection: MyPVConnection | None = None
    _uri: str
    _setup_uri: str | None = None

    _setup_values: dict[str, Any]
    _cached_setup_values: dict[str, Any]
    _data_values: dict[str, Any]
    _cached_data_values: dict[str, Any]
    _device_config: dict[str, Any]

    _main_modes: tuple[MyPVDeviceMainMode, ...] | None = None

    _firmware_update_lock: asyncio.Lock
    _next_check_fwupd: float | None = None

    _poll_count: int = 0
    _pending_writes: dict[str, asyncio.Event]

    def __init__(self, advanced: bool = False):
        """Initializes a my-PV device."""
        self.advanced = advanced

        self._setup_values = {}
        self._cached_setup_values = {}
        self._data_values = {}
        self._cached_data_values = {}
        self._device_config = {}

        self._firmware_update_lock = asyncio.Lock()

        self._pending_writes = {}

    def _init_device(
        self, setup_values: dict[str, Any], data_values: dict[str, Any]
    ) -> None:
        self._hardware_version = setup_values.get("hwvers")
        self._firmware_version = setup_values.get("fwversion")

        # Format MAC address
        mac_address = setup_values.get("macadr")
        if mac_address:
            mac_address = mac_address.lower()
            mac_address = re.sub("[^0-9a-f]", "", mac_address)
            mac_address = ":".join(mac_address[i : i + 2] for i in range(0, 12, 2))
            self._mac_address = mac_address

        match setup_values.get("mainmode"):
            case 1 | 2 | 3:
                self._main_modes = (MyPVDeviceMainMode.HOT_WATER,)
            case 4:
                self._main_modes = (
                    MyPVDeviceMainMode.HOT_WATER,
                    MyPVDeviceMainMode.HEATPUMP,
                )
            case 5:
                self._main_modes = (
                    MyPVDeviceMainMode.HOT_WATER,
                    MyPVDeviceMainMode.SPACE_HEATING,
                )
            case 6:
                self._main_modes = (MyPVDeviceMainMode.SPACE_HEATING,)
            case 7:
                self._main_modes = (
                    MyPVDeviceMainMode.HOT_WATER,
                    MyPVDeviceMainMode.PWM,
                )
            case _:
                self._main_modes = (MyPVDeviceMainMode.HOT_WATER,)

        # Boost mode on the AC ELWA 2 is special because it depends on mainmode.
        # If mainmode is 1 only option 4 is possible.
        # If mainmode is 3 options 4 and 5 are possible.
        if (
            self.serial_number.startswith(("160150", "160151", "160152"))
            and setup_values.get("mainmode") == 1
        ):
            self._device_config["setup"]["bstmode"].get("options", {}).pop("5", None)

        # Disable Boost Temperature and Hysteresis when temperature sensor is not connected
        if data_values.get("temp1") is None or data_values.get("temp1") == 0:
            self._device_config["setup"].pop("bstmode", None)
            self._device_config["setup"].pop("bsttemp", None)
            self._device_config["setup"].pop("ww1boost", None)
            self._device_config["setup"].pop("ww_boost_h", None)
            self._device_config["setup"].pop("ww_targ_h", None)

        # Disable Maximum Power when Main Mode is Hot water 3.5 kW + 3 kW on AC ELWA 2
        if (
            self.serial_number.startswith(("160150", "160151"))
            and setup_values.get("mainmode") == 3
        ):
            self._device_config["setup"].pop("maxpwr", None)

        # Disable AC THOR boost mode and warm water related setup when mainmodes 5 or 6
        if self.serial_number.startswith(
            ("200100", "200103", "200110", "200113", "200300", "200310")
        ) and setup_values.get("mainmode") in [5, 6]:
            for key in (
                "bstmode",
                "bststrt",
                "ww_boost_h",
                "ww_targ_h",
                *_BOOST_SETUP_KEYS,
            ):
                self._device_config["setup"].pop(key, None)
                self._device_config["data"].pop(key, None)
                self._device_config["commands"].pop(key, None)

        self._update_values(setup_values, data_values)
        self._poll_count = 1

    @abstractmethod
    async def connect(self) -> bool:
        """Connect to my-PV device.

        Returns True when connection could be established else False.
        """
        raise NotImplementedError

    @property
    def connected(self) -> bool:
        """True when connection is established else False."""
        if self._connection:
            return self._connection.is_open()
        return False

    @property
    def setup_uri(self) -> str | None:
        """The location of the my-PV device setup web interface."""
        return self._setup_uri

    @property
    def uri(self) -> str:
        """The underlying connection uri to the my-PV device."""
        return self._uri

    async def disconnect(self) -> bool:
        """Disconnect from my-PV device.

        Returns True when connection could be closed else False.
        """
        if self._connection is None:
            return True

        return await self._connection.close()

    @property
    def serial_number(self) -> str:
        """The device serial number."""
        return self._serial_number

    @property
    def model(self) -> str:
        """The device model."""
        return self._model

    @property
    def hardware_version(self) -> str | None:
        """The device hardware version."""
        return self._hardware_version

    @property
    def firmware_version(self) -> str | None:
        """The device firmware version."""
        return self._firmware_version

    @property
    def latest_firmware_version(self) -> str | None:
        """The device latest available firmware version."""
        value = self._get_data_value("fwversionlatest")
        return str(value) if value is not None else None

    @property
    def supports_firmware_update(self) -> bool:
        """True when the library can install firmware updates on this device.

        Devices without firmware update support remove the firmware_update command
        from their configuration.
        """
        return self.supports_command("firmware_update")

    @property
    def firmware_update_available(self) -> bool:
        """Checks if there is new firmware available for the device."""
        if (
            not self.supports_command("firmware_update")
            or not self.firmware_version
            or not self.latest_firmware_version
        ):
            return False

        return self._get_data_value("upd_state") not in [None, "0"]

    async def update_firmware(self) -> bool:
        """Updates the firmware on the device."""
        if not self.supports_firmware_update:
            return False

        if self._get_data_value("upd_state") in [None, "0"]:
            # Nothing to update.
            return False

        if self._firmware_update_lock.locked():
            return False

        if self.serial_number.startswith("200"):
            return await self._update_firmware_ac_thor()

        return await self._update_firmware_default()

    async def _update_firmware_default(self) -> bool:
        async with self._firmware_update_lock:
            # Download firmware.
            if (
                self.supports_command("firmware_download")
                and self._get_data_value("upd_state") == "1"
            ):
                logger.info("Downloading firmware")
                await self.send_command("firmware_download")

            # Wait for download to be finished.
            if self._get_data_value("upd_state") in [str(x) for x in range(1, 10)]:
                timeout = time.monotonic() + 300  # 5 minutes
                while True:
                    logger.debug(
                        "Downloading firmware %i%%",
                        self.firmware_update_progress or 0,
                    )
                    if self._get_data_value("upd_state") == "10":
                        logger.debug("Downloading finished")
                        break
                    if self._get_data_value("upd_state") == "99":
                        logger.debug("Downloading failed")
                        break
                    if time.monotonic() > timeout:
                        logger.debug("Downloading timeout")
                        return False

                    await asyncio.sleep(1)
                    with contextlib.suppress(MyPVTooManyRequestsError):
                        await self.fetch_data()

            # Update firmware.
            if (
                self.supports_command("firmware_update")
                and self._get_data_value("upd_state") == "10"
            ):
                logger.info("Updating firmware")
                await self.send_command("firmware_update")

            # Wait for update to be finished.
            timeout = time.monotonic() + 300  # 5 minutes
            while True:
                if self._get_data_value("upd_state") == "0":
                    logger.debug("Update finished")
                    return True
                if self._get_data_value("upd_state") == "99":
                    logger.error("Update failed")
                    return False
                if time.monotonic() > timeout:
                    logger.debug("Update timeout")
                    return False

                await asyncio.sleep(1)
                if not self.connected:
                    # Device reboots during the firmware update, reconnect.
                    with contextlib.suppress(MyPVConnectionError):
                        await self.connect()

                with contextlib.suppress(
                    MyPVConnectionError
                ):  # A connection error is expected as the device will reboot during the firmware update.
                    await self.fetch_data()

    async def _update_firmware_ac_thor(self) -> bool:
        """Updates the AC•THOR Control MCU (application firmware).

        Downloads the firmware when needed, waits for the download, starts the
        installation and waits for the device to come back with upd_state 0.
        """
        async with self._firmware_update_lock:
            target_version = self.latest_firmware_version

            # Download firmware.
            if self._get_data_value("upd_state") == "1":
                if not self.supports_command("firmware_download"):
                    return False
                logger.info(
                    "Downloading firmware %s (running %s)",
                    target_version,
                    self.firmware_version,
                )
                if not await self.send_command("firmware_download"):
                    logger.error("Firmware download command failed")
                    return False

            # Wait for the download to be finished.
            started = time.monotonic()
            while (state := self._get_data_value("upd_state")) != "10":
                elapsed = time.monotonic() - started
                if state == "5":
                    logger.error("Firmware download aborted")
                    return False
                if state == "1":
                    if elapsed > 60:
                        logger.error("Firmware download did not start")
                        return False
                elif state not in ("2", "3", "4"):
                    logger.error("Unexpected firmware update state %s", state)
                    return False
                if elapsed > 15 * 60:
                    logger.error("Firmware download timeout")
                    return False

                logger.debug(
                    "Downloading firmware (state %s) %i%%",
                    state,
                    self.firmware_update_progress or 0,
                )
                await asyncio.sleep(1)
                with contextlib.suppress(MyPVTooManyRequestsError):
                    await self.fetch_data()

            logger.debug("Firmware download finished")

            # Install firmware.
            if not self.supports_command("firmware_update"):
                return False
            logger.info("Installing firmware %s", target_version)
            # The installation may already be running and rebooting the device.
            with contextlib.suppress(MyPVConnectionError):
                await self.send_command("firmware_update")

            # Wait for the installation to be finished, the device reboots.
            started = time.monotonic()
            while True:
                await asyncio.sleep(1)
                if not self.connected:
                    with contextlib.suppress(MyPVConnectionError):
                        await self.connect()
                with contextlib.suppress(MyPVConnectionError, MyPVTooManyRequestsError):
                    await self.fetch_data()

                state = self._get_data_value("upd_state")
                if state == "0":
                    logger.info(
                        "Firmware update finished, running %s",
                        self._get_data_value("fwversion") or self.firmware_version,
                    )
                    return True
                if state == "5":
                    logger.error("Firmware update failed")
                    return False
                if time.monotonic() - started > 10 * 60:
                    logger.error("Firmware update timeout")
                    return False
                logger.debug(
                    "Installing firmware %i%%", self.firmware_update_progress or 0
                )

    @property
    def firmware_update_progress(self) -> int | None:
        """Returns the progress of the firmware update in percents, or None if no firmware update is active."""
        if self.serial_number.startswith("200"):
            if self._get_data_value("upd_state") not in ("2", "3", "4", "10"):
                return None
        elif self._get_data_value("upd_state") != "3":
            return None
        if (
            self.supports_data("upd_percentage")
            and (value := self._get_data_value("upd_percentage")) is not None
        ):
            return int(value)
        if (
            self.supports_data("upd_pct")
            and (value := self._get_data_value("upd_pct")) is not None
        ):
            return int(value)
        return None

    @property
    def mac_address(self) -> str | None:
        """The device MAC address."""
        return self._mac_address

    def _fw_version_compare(self, compare_with: str) -> bool:
        result = _FW_VERSION_COMPARE_RE.search(compare_with)
        if result is None:
            return False

        comparator = result.group(1)
        version = int(result.group(2))

        fw_version = self._data_values.get("fwversion2_comp")
        if fw_version is None:
            fw_version = self._data_values.get("fwversion2")
        if fw_version is None:
            return False

        fw_version = int(fw_version[1:])

        match comparator:
            case "==":
                return fw_version == version
            case "<=":
                return fw_version <= version
            case ">=":
                return fw_version >= version
            case "<":
                return fw_version < version
            case ">":
                return fw_version > version

        return False

    async def _read_config(self, setup_values: dict[str, Any] | None = None) -> None:
        """Reads the device configuration.

        An AC ELWA 2 in compmode 1 or 2 emulates an AC ELWA-E and gets the AC ELWA-E
        configuration.
        """
        try:
            config = await read_config(self.serial_number)
            if (
                setup_values is not None
                and self.serial_number.startswith("16015")
                and setup_values.get("compmode") in (1, 2)
            ):
                config = self._emulation_config(
                    await read_config(_AC_ELWA_E_CONFIG), config
                )
        except FileNotFoundError as ex:
            raise MyPVDeviceNotSupportedError(self.serial_number) from ex
        self._device_config = config

    @staticmethod
    def _emulation_config(
        emulated: dict[str, Any], device: dict[str, Any]
    ) -> dict[str, Any]:
        """The emulated device API, with the settings that stay with the hardware.

        The device keeps its AC ELWA 2 name, compmode stays available to switch
        back, the target temperature stays settable (a real AC ELWA-E sets it with
        a potentiometer) and firmware updates keep using the AC ELWA 2 update
        process.
        """
        emulated["setup"]["compmode"] = device["setup"]["compmode"]
        emulated["setup"]["ww1target"] = device["setup"]["ww1target"]
        for section, keys in (
            ("commands", ("check_fwupd", "firmware_download", "firmware_update")),
            ("data", ("upd_percentage", "upd_state")),
        ):
            for key in keys:
                if key in device[section]:
                    emulated[section][key] = device[section][key]
        emulated["name"] = device["name"]
        return emulated

    def _update_values(
        self,
        setup_values: dict[str, Any] | None,
        data_values: dict[str, Any] | None,
    ) -> None:
        """Builds the setup and data values."""
        if setup_values is not None:
            for key, val in setup_values.items():
                if key in _IGNORED_SETUP_KEYS or key in self._pending_writes:
                    continue
                if val in [None, "null"]:
                    self._cached_setup_values.pop(key, None)
                else:
                    self._cached_setup_values[key] = val

        if data_values is not None:
            self._cached_data_values = {
                key: val
                for key, val in data_values.items()
                if key not in _IGNORED_DATA_KEYS
                and val not in [None, "null"]
                and not (
                    key in self._device_config["data"]
                    and self._device_config["data"][key].get("type") == "number"
                    and self._device_config["data"][key].get("unit") == "°C"
                    and val == 0
                )
            }

        setup = self._cached_setup_values
        data = self._cached_data_values

        self._setup_values = {
            key: setup[key]
            for key, config in self._device_config["setup"].items()
            if key in setup and not config.get("readonly", False)
        } | {
            key: data[key]
            for key, config in self._device_config["data"].items()
            if key in data and not config.get("readonly", True)
        }

        self._data_values = {
            key: setup[key]
            for key, config in self._device_config["setup"].items()
            if key in setup and config.get("readonly", False)
        } | {
            key: data[key]
            for key, config in self._device_config["data"].items()
            if key in data and config.get("readonly", True)
        }

    async def fetch_data(self) -> bool:
        """Fetch data from the device.

        Returns True when successful else False.
        """
        if not self._connection or not self.connected:
            return False

        setup_values = None
        if self._poll_count % _SETUP_REFRESH_EVERY == 0:
            setup_values = await self._connection.fetch_setup()
            if not setup_values:
                return False

        data_values = await self._connection.fetch_data()
        if not data_values:
            return False

        self._update_values(setup_values, data_values)

        if self.supports_command("check_fwupd") and (
            not self._next_check_fwupd or time.monotonic() > self._next_check_fwupd
        ):
            with contextlib.suppress(MyPVConnectionError):
                await self.send_command("check_fwupd")
            self._next_check_fwupd = time.monotonic() + 24 * 60 * 60  # Once a  day

        self._poll_count += 1
        return True

    def supports_setup(self, key: str) -> bool:
        """Return True if the device supports the given setup parameter."""
        if key not in self._setup_values:
            return False
        if (
            key in self._device_config["setup"]
            and not self._device_config["setup"][key].get("readonly", False)
            and self._device_config["setup"][key].get("advanced", False)
            in [False, self.advanced]
        ):
            return True
        return (
            key in self._device_config["data"]
            and not self._device_config["data"][key].get("readonly", True)
            and self._device_config["data"][key].get("advanced", False)
            in [False, self.advanced]
        )

    def get_setup_configurations(self) -> dict[str, dict[str, Any]]:
        """Gets the configuration of the available setup parameters."""
        setup_keys = self._setup_values.keys()
        return {
            key: val
            for key, val in self._device_config["setup"].items()
            if key in setup_keys
            and not val.get("readonly", False)
            and val.get("advanced", False) in [False, self.advanced]
        } | {
            key: val
            for key, val in self._device_config["data"].items()
            if key in setup_keys
            and not val.get("readonly", True)
            and val.get("advanced", False) in [False, self.advanced]
        }

    def get_setup_configuration(self, key: str) -> dict[str, Any] | None:
        """Returns the configuration for the the given setup parameter."""
        return self.get_setup_configurations().get(key)

    def get_setup_value(self, key: str) -> bool | int | float | str | None:
        """Gets the value of the given setup parameter."""
        if not self.connected:
            raise MyPVConnectionError("Device not connected")

        if not self.supports_setup(key):
            raise MyPVNotSupportedError(key)

        # Disable all but Device Mode and Target Temperature when Device Mode is Off
        if (
            key
            not in ["devmode", "ww1target", "rh1_target", "rh2_target", "rh3_target"]
            and self._setup_values.get("devmode") == 0
        ):
            return None

        # Disable Boost Active when Boost Mode is Off
        if key in _BOOST_SETUP_KEYS and self._setup_values.get("bstmode", 0) == 0:
            return None

        config = self.get_setup_configuration(key)
        value = self._setup_values.get(key)
        if config and value is not None:
            match config.get("type"):
                case "boolean":
                    value = bool(value)
                case "number":
                    value = int(value)
                    if divider := config.get("divider"):
                        value = value / divider
                    if multiplier := config.get("multiplier"):
                        value = value * multiplier
                case "enumeration":
                    value = str(value)
                case "string":
                    value = str(value)

        return value

    def get_setup_option(self, key: str) -> str | None:
        """Gets the option value of the given enumeration setup parameter.

        Throws MyPVConnectionError if the device is not connected.

        Throws MyPVNotSupportedError if the given setup parameter is not
        supported or is not an enumeration.
        """
        value = self.get_setup_value(key)
        return self._get_option(self.get_setup_configuration(key), key, value)

    async def set_setup_option(self, key: str, option: str) -> bool:
        """Sets the given enumeration setup parameter by its option value.

        Throws MyPVConnectionError if the device is not connected.

        Throws MyPVNotSupportedError if the given setup parameter is not
        supported or is not an enumeration.
        """
        if not self.connected:
            raise MyPVConnectionError("Device not connected")

        config = self.get_setup_configuration(key)
        if not config or config.get("type") != "enumeration":
            raise MyPVNotSupportedError(key)

        for value, name in config["options"].items():
            if name == option:
                return await self.set_setup_value(key, value)
        return False

    @staticmethod
    def _get_option(config: dict[str, Any] | None, key: str, value: Any) -> str | None:
        """Gets the option value for the given value of an enumeration."""
        if not config or config.get("type") != "enumeration":
            raise MyPVNotSupportedError(key)
        if value is None:
            return None
        options: dict[str, str] = config["options"]
        return options.get(str(value))

    def supports_data(self, key: str) -> bool:
        """Returns True when  the given data key is supported by the device."""
        if key not in self._data_values:
            return False
        if (
            key in ["wifi_signal", "wifi_signal_strength"]
            and self._data_values.get("cur_eth_mode") == 0
        ):
            return False
        if (
            key in self._device_config["data"]
            and self._device_config["data"][key].get("readonly", True)
            and self._device_config["data"][key].get("advanced", False)
            in [False, self.advanced]
        ):
            return True

        return (
            key in self._device_config["setup"]
            and self._device_config["setup"][key].get("readonly", False)
            and self._device_config["setup"][key].get("advanced", False)
            in [False, self.advanced]
        )

    def get_data_configurations(self) -> dict[str, dict[str, Any]]:
        """Gets the configuration of the  the given data key."""
        data_keys = self._data_values.keys()
        data_configurations = {
            key: val
            for key, val in self._device_config["setup"].items()
            if key in data_keys
            and val.get("readonly", False)
            and val.get("advanced", False) in [False, self.advanced]
        } | {
            key: val
            for key, val in self._device_config["data"].items()
            if key in data_keys
            and val.get("readonly", True)
            and val.get("advanced", False) in [False, self.advanced]
        }

        if self._data_values.get("cur_eth_mode") == 0:
            data_configurations.pop("wifi_signal", None)
            data_configurations.pop("wifi_signal_strength", None)

        return data_configurations

    def get_data_configuration(self, key: str) -> dict[str, Any] | None:
        """Returns the configuration for the the given data key."""
        return self.get_data_configurations().get(key)

    def _get_data_value(self, key: str) -> bool | int | float | str | None:
        """Gets the value of the given data key or None if the given data key is not supported."""
        config = self.get_data_configuration(key)
        value = self._data_values.get(key)
        if config and value is not None:
            match config.get("type"):
                case "boolean":
                    value = bool(value)
                case "number":
                    value = int(value)
                    if divider := config.get("divider"):
                        value = value / divider
                    if multiplier := config.get("multiplier"):
                        value = value * multiplier
                case "enumeration":
                    value = str(value)
                case "string":
                    value = str(value)

        return value

    def get_data_value(self, key: str) -> bool | int | float | str | None:
        """Gets the value of the given data key.

        Throws MyPVConnectionError if the device is not connected.

        Throws MyPVNotSupportedError if the given data key is not supported.
        """
        if not self.connected:
            raise MyPVConnectionError("Device not connected")

        if not self.supports_data(key):
            raise MyPVNotSupportedError(key)

        return self._get_data_value(key)

    def get_data_option(self, key: str) -> str | None:
        """Gets the option value of the given enumeration data key.

        Throws MyPVConnectionError if the device is not connected.

        Throws MyPVNotSupportedError if the given data key is not supported
        or is not an enumeration.
        """
        value = self.get_data_value(key)
        return self._get_option(self.get_data_configuration(key), key, value)

    async def set_setup_value(self, key: str, value: Any) -> bool:
        """Sets the value of the given setup parameter."""
        if not self._connection or not self.connected:
            raise MyPVConnectionError("Device not connected")

        if not self.supports_setup(key):
            raise MyPVNotSupportedError(key)

        # Disable all but Device Mode and target temperature when Device Mode is Off
        if (
            key
            not in ["devmode", "ww1target", "rh1_target", "rh2_target", "rh3_target"]
            and self._setup_values.get("devmode") == 0
        ):
            return False

        # Disable Boost Active when Boost Mode is Off
        if key in _BOOST_SETUP_KEYS and self._setup_values.get("bstmode", 0) == 0:
            return False

        config = self.get_setup_configuration(key)
        if config:
            command = config.get("command")
            if command:
                result = await self.send_command(command, value)

                if result:
                    self._cached_data_values[key] = value
                    self._update_values(None, None)

                return result

            match config.get("type"):
                case "boolean":
                    value = int(value)
                case "number":
                    if not config.get("min", 0) <= value <= config.get("max", 0):
                        return False

                    if divider := config.get("divider"):
                        value = value * divider
                    if multiplier := config.get("multiplier"):
                        value = value / multiplier

                    value = round(value)
                case "enumeration":
                    if value not in config["options"]:
                        return False
                    value = int(value)

        # A newer write for the same key cancels a pending write.
        if previous := self._pending_writes.get(key):
            previous.set()
        cancel = asyncio.Event()
        self._pending_writes[key] = cancel

        self._cached_setup_values[key] = value
        self._update_values(None, None)

        try:
            response = await self._connection.set_setup_value(key, value, cancel=cancel)
        except _MyPVRequestCancelledError:
            logger.debug("Skipped %s=%s, superseded by a newer value", key, value)
            return True
        except MyPVException:
            self._poll_count = 0  # Enforce an update of the setup values
            raise
        finally:
            if self._pending_writes.get(key) is cancel:
                del self._pending_writes[key]

        if not response:
            self._poll_count = 0  # Enforce an update of the setup values
            return False

        self._update_values(response, None)

        return bool(response.get(key) == value)

    def supports_command(self, command: str) -> bool:
        """Returns True when a command is supported by the device."""
        return command in self._device_config["commands"] and self._device_config[
            "commands"
        ][command].get("advanced", False) in [False, self.advanced]

    def get_command_configurations(self) -> dict[str, dict[str, Any]]:
        """Gets the configuration of the available commands supported by the device."""
        return {
            key: val
            for key, val in self._device_config["commands"].items()
            if val.get("advanced", False) in [False, self.advanced]
        }

    def get_command_configuration(self, command: str) -> dict[str, Any] | None:
        """Returns the configuration for a command."""
        return self.get_command_configurations().get(command)

    async def send_command(self, command: str, value: Any = None) -> bool:
        """Sends a command to the device."""
        if not self._connection or not self.connected:
            raise MyPVConnectionError("Device not connected")

        if not self.supports_command(command):
            raise MyPVNotSupportedError(command)

        config = self.get_command_configuration(command)
        if config:
            if value is None and config.get("type") in ("boolean", "number"):
                return False

            match config.get("type"):
                case "boolean":
                    value = int(value)
                case "number":
                    if not config.get("min", 0) <= value <= config.get("max", 0):
                        return False

                    if divider := config.get("divider"):
                        value = value * divider
                    if multiplier := config.get("multiplier"):
                        value = value / multiplier

                    value = round(value)
                case "fixed":
                    value = config.get("value")
                case "any":
                    value = 1

        return await self._connection.send_command(command, value)

    def supports_main_mode(self, mode: MyPVDeviceMainMode) -> bool:
        """Returns True if device supports the given main device mode."""
        if not self._main_modes:
            return False
        return mode in self._main_modes

    @property
    def primary_mode(self) -> MyPVDeviceMainMode | None:
        """Returns the primary mode of the device."""
        return (
            self._main_modes[0]
            if self._main_modes is not None and len(self._main_modes) >= 1
            else None
        )

    @property
    def current_temperature(self) -> float | None:
        """The current temperature."""
        value = self.get_data_value("temp1") if self.supports_data("temp1") else None
        return float(value) if value is not None else None

    @property
    def target_temperature(self) -> float | None:
        """The target temperature."""
        if self.primary_mode == MyPVDeviceMainMode.SPACE_HEATING:
            value = self.get_setup_value("rh1_target")
        else:
            value = self.get_setup_value("ww1target")
        return float(value) if value is not None else None

    async def set_target_temperature(self, temperature: float) -> bool:
        """Sets the device target temperature."""
        if self.primary_mode == MyPVDeviceMainMode.SPACE_HEATING:
            return await self.set_setup_value("rh1_target", temperature)
        return await self.set_setup_value("ww1target", temperature)

    @property
    def is_on(self) -> bool:
        """Returns True if the device is on."""
        return self.get_setup_value("devmode") is True

    async def turn_on(self) -> bool:
        """Turns the device on."""
        return await self.set_setup_value("devmode", True)

    async def turn_off(self) -> bool:
        """Turns the device off."""
        return await self.set_setup_value("devmode", False)


class MyPVLocalDevice(MyPVDevice):
    """my-PV class for interfacing with my-PV devices over a (local) TCP/IP connection."""

    _host: str
    _password: str | None
    _connection: MyPVHTTPConnection

    def __init__(
        self,
        host: str,
        password: str | None = None,
        *,
        advanced: bool = False,
        session: ClientSession | None = None,
    ) -> None:
        """Initializes a local connected my-PV device.

        When a session is given it is used for all requests and is never closed
        by the library.
        """
        if not host:
            raise ValueError("host is required")

        super().__init__(advanced=advanced)

        self._host = host
        self._password = password

        if password:
            self._connection = MyPVHTTPSConnection(host, password, session=session)
            self._setup_uri = f"https://{host}/"
        else:
            self._connection = MyPVHTTPConnection(host, session=session)
        self._uri = self._connection.uri

    async def connect(self) -> bool:
        """Connect to my-PV device.

        Returns True when connection could be established else False.
        """
        await self.disconnect()

        connection = self._connection

        try:
            if not await connection.open():
                return False
        except MyPVConnectionError:
            return False
        finally:
            try:
                if connection.mypv_dev:
                    self._serial_number = connection.mypv_dev["sn"]
                    self._firmware_version = connection.mypv_dev.get("fwversion")
                    await self._read_config()
                    self._model = self._device_config.get(
                        "name", connection.mypv_dev.get("device", "")
                    )
            except MyPVDeviceNotSupportedError:
                await connection.close()
                raise

        try:
            # Get the device setup
            setup_values = await connection.fetch_setup()
            data_values = await connection.fetch_data()
            if not setup_values or not data_values:
                await connection.close()
                return False

            # The configuration depends on the setup, compmode selects emulation.
            await self._read_config(setup_values)
            self._init_device(setup_values, data_values)
        except MyPVConnectionError:
            await connection.close()
            return False
        except MyPVAuthenticationError, MyPVDeviceNotSupportedError:
            await connection.close()
            raise

        if not self._setup_uri and setup_values.get("cloudmode"):
            self._setup_uri = CLOUD_FRONTEND

        return True


class MyPVCloudDevice(MyPVDevice):
    """my-PV class for interfacing with my-PV devices over the cloud."""

    _setup_uri = CLOUD_FRONTEND

    _host: str | None
    _serial_number: str
    _api_token: str
    _connection: MyPVCloudConnection

    def __init__(
        self,
        serial_number: str,
        api_token: str,
        advanced: bool = False,
        *,
        host: str | None = None,
        session: ClientSession | None = None,
    ) -> None:
        """Initializes a cloud connected my-PV device.

        When a session is given it is used for all requests and is never closed
        by the library.
        """
        assert serial_number is not None
        assert api_token is not None

        super().__init__(advanced=advanced)

        self._host = host
        self._serial_number = serial_number
        self._api_token = api_token

        self._connection = MyPVCloudConnection(
            serial_number, api_token, host=host, session=session
        )
        self._uri = self._connection.uri

    async def connect(self) -> bool:
        """Connect to my-PV device.

        Returns True when connection could be established else False.
        """
        await self.disconnect()

        connection = self._connection

        try:
            if not await connection.open():
                return False
        except MyPVConnectionError:
            return False
        finally:
            await self._read_config()
            self._model = self._device_config["name"]

        try:
            # Get the device setup
            setup_values = await connection.fetch_setup()
            data_values = await connection.fetch_data()
            if not setup_values or not data_values:
                await connection.close()
                return False

            self._init_device(setup_values, data_values)
        except MyPVConnectionError:
            await connection.close()
            return False

        await self._read_config()

        return True
