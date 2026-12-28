"""Tests the device functions."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from my_pv import MyPVAuthenticationError, MyPVDeviceNotSupportedError, MyPVLocalDevice


def _password_protected_device(serial_number: str) -> MyPVLocalDevice:
    """Returns a device that requires authentication when connecting."""
    device = MyPVLocalDevice("192.168.0.2")
    connection = MagicMock()
    connection.open = AsyncMock(side_effect=MyPVAuthenticationError)
    connection.close = AsyncMock(return_value=True)
    connection.mypv_dev = {"sn": serial_number, "device": "Device name"}
    device._connection = connection
    return device


async def test_model_on_authentication_error() -> None:
    """Test the model is available when authentication is required."""
    device = _password_protected_device("1601502101230004")

    with pytest.raises(MyPVAuthenticationError):
        await device.connect()

    assert device.serial_number == "1601502101230004"
    assert device.model == "AC ELWA 2"


async def test_unsupported_device_on_authentication_error() -> None:
    """Test an unsupported device is reported before authentication."""
    device = _password_protected_device("9999992101230004")

    with pytest.raises(MyPVDeviceNotSupportedError):
        await device.connect()
