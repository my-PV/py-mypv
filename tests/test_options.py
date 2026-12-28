"""Tests the enumeration option functions."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from my_pv import MyPVLocalDevice, MyPVNotSupportedError

DEVICE_CONFIG = {
    "data": {
        "status": {
            "type": "enumeration",
            "options": {"2": "heat", "3": "standby"},
        },
        "power": {"type": "number"},
    },
    "setup": {
        "bstmode": {
            "type": "enumeration",
            "options": {"0": "off", "2": "offline_active"},
        },
        "ww1target": {"type": "number", "min": 0, "max": 90},
    },
}


def _device(
    data_values: dict[str, Any], setup_values: dict[str, Any]
) -> MyPVLocalDevice:
    device = MyPVLocalDevice("192.168.0.2")
    device._device_config = DEVICE_CONFIG
    device._data_values = data_values
    device._setup_values = setup_values
    connection = MagicMock()
    connection.is_open.return_value = True
    connection.set_setup_value = AsyncMock(
        side_effect=lambda key, value, cancel: {key: value}
    )
    device._connection = connection
    return device


async def test_get_data_option() -> None:
    """Test getting the option value of an enumeration data key."""
    device = _device({"status": 3, "power": 100}, {})

    assert device.get_data_option("status") == "standby"

    device._data_values["status"] = 99
    assert device.get_data_option("status") is None

    with pytest.raises(MyPVNotSupportedError):
        device.get_data_option("power")
    with pytest.raises(MyPVNotSupportedError):
        device.get_data_option("unknown")


async def test_get_setup_option() -> None:
    """Test getting the option value of an enumeration setup parameter."""
    device = _device({}, {"bstmode": 2, "ww1target": 600})

    assert device.get_setup_option("bstmode") == "offline_active"

    with pytest.raises(MyPVNotSupportedError):
        device.get_setup_option("ww1target")
    with pytest.raises(MyPVNotSupportedError):
        device.get_setup_option("unknown")


async def test_set_setup_option() -> None:
    """Test setting an enumeration setup parameter by its option value."""
    device = _device({}, {"bstmode": 2, "ww1target": 600})

    assert await device.set_setup_option("bstmode", "off")
    device._connection.set_setup_value.assert_awaited_once()
    assert device._connection.set_setup_value.await_args.args[:2] == ("bstmode", 0)

    assert not await device.set_setup_option("bstmode", "unknown")

    with pytest.raises(MyPVNotSupportedError):
        await device.set_setup_option("ww1target", "off")
    with pytest.raises(MyPVNotSupportedError):
        await device.set_setup_option("unknown", "off")
