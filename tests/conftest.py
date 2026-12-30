"""Keep position tests independent of host interfaces and routing."""

import pytest


@pytest.fixture(autouse=True)
def offline_host(monkeypatch):
    monkeypatch.setattr("lincot.remarks.get_host_ip", lambda: "192.0.2.1")
