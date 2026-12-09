"""Characterize the position sender on an isolated loopback destination."""

import json
import os
import shlex
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager

import pytest


@contextmanager
def running_sender(tmp_path, gps_report, **overrides):
    """Run the real CLI, with only its GPS input replaced by a fixture."""
    gps = tmp_path / "gps.py"
    gps.write_text(
        "from pathlib import Path\n"
        "Path('gps-polled').touch()\n"
        f"print({json.dumps(gps_report)!r})\n",
        encoding="utf-8",
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        config = {
            "COT_URL": f"udp+wo://127.0.0.1:{receiver.getsockname()[1]}",
            "CALLSIGN": "Example position sender",
            "COT_UID": "example-node",
            "SENSOR_BEACON": "0",
            "PYTAK_NO_HELLO": "1",  # Transport hello is not a position fix.
            "POLL_INTERVAL": "1",
            "GPS_INFO_CMD": shlex.join([sys.executable, "-B", str(gps)]),
            **overrides,
        }
        settings = tmp_path / "position.ini"
        settings.write_text(
            "[lincot]\n"
            + "".join(f"{key} = {value}\n" for key, value in config.items()),
            encoding="utf-8",
        )
        # Do not inherit a destination, preference package, or local credentials.
        env = {
            key: os.environ[key] for key in ("PATH", "PYTHONPATH") if key in os.environ
        }
        with (tmp_path / "sender.log").open("wb") as log, subprocess.Popen(
            [sys.executable, "-B", "-m", "lincot.commands", "-c", str(settings)],
            cwd=tmp_path,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        ) as sender:
            try:
                receiver.settimeout(5)
                yield sender, receiver
            finally:
                if sender.poll() is None:
                    sender.terminate()
                    try:
                        sender.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        sender.kill()
                        sender.wait(timeout=3)


def receive_event(receiver, tmp_path):
    try:
        return ET.fromstring(receiver.recv(65535))
    except socket.timeout as error:
        raise AssertionError(
            (tmp_path / "sender.log").read_text(encoding="utf-8")
        ) from error


FIX = {"class": "TPV", "mode": 3, "lat": 12.5, "lon": -23.5, "altHAE": 45.0}
NO_FIX = {"class": "TPV", "mode": 1}


def test_gps_fix_reaches_configured_destination(tmp_path):
    with running_sender(tmp_path, FIX) as (_, receiver):
        event = receive_event(receiver, tmp_path)
    assert event.get("uid") == "example-node"
    assert event.find("detail/contact[@callsign='Example position sender']") is not None
    point = event.find("point")
    assert point is not None
    assert [float(point.attrib[key]) for key in ("lat", "lon", "hae")] == [
        12.5,
        -23.5,
        45.0,
    ]
    assert event.find("detail/precisionlocation[@geopointsrc='GPS']") is not None


def test_configured_static_position_works_without_a_fix(tmp_path):
    # This pins the current static mode, not automatic GPS-to-static failover.
    with running_sender(
        tmp_path, NO_FIX, STATIC_LAT="0", STATIC_LON="42.25", STATIC_HAE="18"
    ) as (_, receiver):
        event = receive_event(receiver, tmp_path)
    point = event.find("point")
    assert point is not None
    assert [float(point.attrib[key]) for key in ("lat", "lon", "hae")] == [0, 42.25, 18]
    assert event.find("detail/precisionlocation[@geopointsrc='USER']") is not None


def test_remarks_arrive_as_literal_text(tmp_path):
    text = "Check antenna <west> & feed"
    with running_sender(tmp_path, FIX, REMARKS_EXTRA=text) as (_, receiver):
        event = receive_event(receiver, tmp_path)
    remarks = event.find("detail/remarks")
    assert remarks is not None
    assert text in (remarks.text or "")
    assert len(remarks) == 0


def test_no_fix_without_static_does_not_send_position(tmp_path):
    with running_sender(tmp_path, NO_FIX) as (sender, receiver):
        deadline = time.monotonic() + 5
        while not (tmp_path / "gps-polled").exists():
            assert sender.poll() is None
            assert time.monotonic() < deadline, "GPS fixture was not polled"
            time.sleep(0.02)
        receiver.settimeout(1.25)  # At least one complete configured poll interval.
        with pytest.raises(socket.timeout):
            receiver.recv(65535)
        assert sender.poll() is None


def test_stopping_active_sender_stops_position_output(tmp_path):
    with running_sender(tmp_path, FIX) as (sender, receiver):
        assert receive_event(receiver, tmp_path).get("uid") == "example-node"
        sender.terminate()
        sender.wait(timeout=3)
        receiver.setblocking(False)
        with pytest.raises(BlockingIOError):
            while True:
                receiver.recv(65535)  # Drain any packets queued before exit.
        receiver.settimeout(1.25)
        with pytest.raises(socket.timeout):
            receiver.recv(65535)
