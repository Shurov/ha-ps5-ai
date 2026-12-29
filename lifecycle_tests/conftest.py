"""Fixtures for isolated lifecycle tests; no Bluetooth components are loaded."""

import pytest


@pytest.fixture(scope="session")
def mock_bluetooth_adapters():
    """The lifecycle test does not initialize Bluetooth."""
