#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Copyright Sensors & Signals LLC https://www.snstac.com/
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

"""Worker-level tests for LincotWorker and SensorWorker.

Coroutines are driven with ``asyncio.run()`` (see tests/test_status.py for
why bare ``async def`` tests are avoided). Everything is hermetic: no real
subprocess, gpsd, network or /run writes.
"""

import asyncio
import json
import logging
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, Mock, call

import pytest

from lincot import classes


class _StopLoop(Exception):
    pass


async def _noop_put(_event):
    return None


async def _stop_sleep(_seconds):
    raise _StopLoop


class _RecordingStatus(classes._NoStatus):
    """A _NoStatus that remembers counters and writes."""

    def __init__(self):
        self.counts = []
        self.writes = []
        self.sets = []

    def count(self, name, *args, **kwargs):
        self.counts.append(name)

    def set(self, *args, **kwargs):
        self.sets.append(kwargs)

    def write(self, *args, **kwargs):
        self.writes.append(kwargs)
        return False


def _lincot_worker(config=None):
    worker = classes.LincotWorker.__new__(classes.LincotWorker)
    worker.config = config if config is not None else {}
    worker._logger = logging.getLogger("test")
    worker._position_source = "gpsd"
    worker.status = _RecordingStatus()
    worker.put_queue = _noop_put
    worker.gps_info_cmd = "gpspipe --json -n 5"
    return worker


def _sensor_worker(config=None):
    worker = classes.SensorWorker.__new__(classes.SensorWorker)
    worker.config = config if config is not None else {}
    worker._logger = logging.getLogger("test")
    worker.put_queue = _noop_put
    return worker


class _Proc:
    pid = 4242

    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self._out = (stdout, stderr)

    async def communicate(self):
        return self._out


def _patch_subprocess(monkeypatch, proc):
    async def _create(*_args, **_kwargs):
        return proc

    monkeypatch.setattr(classes.asyncio, "create_subprocess_shell", _create)


# -- _NoStatus ---------------------------------------------------------------


def test_no_status_every_method_is_a_no_op():
    status = classes._NoStatus()
    assert status.count("rx") is None
    assert status.record(fix="3D") is None
    assert status.set(source="gpsd") is None
    assert status.set_health("ok", "fine") is None
    assert status.set_input(source="gpsd") is None
    assert status.set_output("connected") is None
    assert status.write() is False
    assert status.write(force=True) is False


# -- LincotWorker.__init__ ---------------------------------------------------


def _construct(config):
    async def _build():
        return classes.LincotWorker(asyncio.Queue(), config)

    return asyncio.run(_build())


def test_constructor_static_config_sets_static_source(monkeypatch):
    monkeypatch.setattr(classes, "_StatusWriter", None)
    worker = _construct({"STATIC_LAT": "1.0", "STATIC_LON": "2.0"})
    assert worker._position_source == "static"
    assert isinstance(worker.status, classes._NoStatus)


def test_constructor_without_static_keeps_gpsd_source(monkeypatch):
    monkeypatch.setattr(classes, "_StatusWriter", None)
    worker = _construct({})
    assert worker._position_source == "gpsd"
    assert isinstance(worker.status, classes._NoStatus)


# -- get_gps_info ------------------------------------------------------------


def test_get_gps_info_timeout_is_counted(monkeypatch):
    worker = _lincot_worker()

    async def _timeout():
        raise asyncio.TimeoutError

    monkeypatch.setattr(worker, "_read_gps_output", _timeout)
    asyncio.run(worker.get_gps_info())
    assert worker.status.counts == ["gps_cmd_timeout"]
    assert len(worker.status.writes) == 1


def test_get_gps_info_empty_output_is_counted(monkeypatch):
    worker = _lincot_worker()

    async def _empty():
        return ""

    monkeypatch.setattr(worker, "_read_gps_output", _empty)
    asyncio.run(worker.get_gps_info())
    assert worker.status.counts == ["gps_no_output"]
    assert len(worker.status.writes) == 1


def test_get_gps_info_merges_sky_into_tpv(monkeypatch):
    worker = _lincot_worker()
    received = []

    async def _output():
        return (
            '{"class":"VERSION"}\n'
            '{"class":"SKY","uSat":7,"nSat":12,"hdop":1.1}\n'
            '{"class":"TPV","mode":3,"lat":1.0,"lon":2.0}\n'
        )

    async def _handle(data):
        received.append(data)

    monkeypatch.setattr(worker, "_read_gps_output", _output)
    monkeypatch.setattr(worker, "handle_data", _handle)
    asyncio.run(worker.get_gps_info())

    assert len(received) == 1
    assert received[0]["class"] == "TPV"
    assert received[0]["uSat"] == 7
    assert received[0]["nSat"] == 12


# -- _read_gps_output --------------------------------------------------------


def test_read_gps_output_returns_stdout(monkeypatch):
    worker = _lincot_worker()
    _patch_subprocess(monkeypatch, _Proc(stdout=b"hello\n"))
    assert asyncio.run(worker._read_gps_output()) == "hello\n"


def test_read_gps_output_nonzero_exit_raises_with_stderr(monkeypatch):
    worker = _lincot_worker()
    _patch_subprocess(monkeypatch, _Proc(returncode=2, stderr=b" no gpsd \n"))
    with pytest.raises(OSError, match="^no gpsd$"):
        asyncio.run(worker._read_gps_output())


def test_read_gps_output_nonzero_exit_without_stderr(monkeypatch):
    worker = _lincot_worker()
    _patch_subprocess(monkeypatch, _Proc(returncode=3))
    with pytest.raises(OSError, match="command exited 3"):
        asyncio.run(worker._read_gps_output())


def test_read_gps_output_timeout_survives_vanished_process_group(monkeypatch):
    worker = _lincot_worker({"GPS_INFO_TIMEOUT": "0.01"})
    proc = _Proc()
    killed = []

    async def _wait_for(coro, _timeout):
        coro.close()
        raise asyncio.TimeoutError

    def _killpg(pid, sig):
        killed.append((pid, sig))
        raise ProcessLookupError

    _patch_subprocess(monkeypatch, proc)
    monkeypatch.setattr(classes.asyncio, "wait_for", _wait_for)
    monkeypatch.setattr(classes.os, "killpg", _killpg)
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(worker._read_gps_output())
    assert killed == [(proc.pid, classes.signal.SIGKILL)]


# -- run() -------------------------------------------------------------------


def test_run_without_cot_url_returns_early(monkeypatch):
    worker = _lincot_worker({})
    monkeypatch.setattr(classes.asyncio, "sleep", _stop_sleep)
    assert asyncio.run(worker.run()) is None
    assert worker.status.writes == []


def test_run_gpsd_mode_polls_then_sleeps_and_cancels_heartbeat(monkeypatch):
    worker = _lincot_worker({"COT_URL": "udp://239.2.3.1:6969"})
    calls = []
    state = {}

    async def _get_gps_info():
        calls.append("gps")
        return True

    async def _heartbeat(*_args, **_kwargs):
        state["started"] = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    real_sleep = asyncio.sleep

    async def _sleep(seconds):
        calls.append(("sleep", seconds))
        # Let the heartbeat task start so cancellation is observable.
        await real_sleep(0)
        raise _StopLoop

    async def _drive():
        with pytest.raises(_StopLoop):
            await worker.run()
        # Give the cancelled heartbeat a turn to process cancellation.
        await real_sleep(0)

    monkeypatch.setattr(worker, "get_gps_info", _get_gps_info)
    monkeypatch.setattr(worker, "_heartbeat", _heartbeat)
    monkeypatch.setattr(classes.asyncio, "sleep", _sleep)
    asyncio.run(_drive())

    assert calls == ["gps", ("sleep", classes.lincot.DEFAULT_POLL_INTERVAL)]
    assert worker.gps_info_cmd == classes.lincot.DEFAULT_GPS_INFO_CMD
    assert worker._position_source == "gpsd"
    assert worker.status.writes[0] == {"force": True}
    assert state == {"started": True, "cancelled": True}


def test_reconnect_backoff_caps_and_resets_on_searching_receiver(monkeypatch):
    worker = _lincot_worker({"COT_URL": "udp://example:1", "POLL_INTERVAL": "61"})
    responses = [
        OSError(),
        asyncio.TimeoutError(),
        "",
        "not json",
        '{"class":"TPV","mode":1}',
        OSError(),
    ]
    monkeypatch.setattr(worker, "_read_gps_output", AsyncMock(side_effect=responses))
    monkeypatch.setattr(worker, "_heartbeat", AsyncMock())
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == len(responses):
            raise _StopLoop

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(_StopLoop):
        asyncio.run(worker.run())
    assert delays == [122, 244, 300, 300, 61, 122]


def test_cancel_blocked_command_reaps_process_and_heartbeat(monkeypatch):
    async def drive():
        worker = _lincot_worker({"COT_URL": "udp://example:1"})
        started = asyncio.Event()
        finished = asyncio.Event()
        killed = Mock()

        async def communicate():
            if killed.called:
                return b"", b""
            started.set()
            await asyncio.Event().wait()

        async def heartbeat():
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()

        proc = Mock(pid=1234, communicate=AsyncMock(side_effect=communicate))
        _patch_subprocess(monkeypatch, proc)
        monkeypatch.setattr(classes.os, "killpg", killed)
        monkeypatch.setattr(worker, "_heartbeat", heartbeat)
        task = asyncio.create_task(worker.run())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        killed.assert_called_once_with(proc.pid, classes.signal.SIGKILL)
        assert proc.communicate.await_count == 2
        assert finished.is_set()

    asyncio.run(drive())


# -- SensorWorker ------------------------------------------------------------


def test_sensor_run_puts_serialized_cot(monkeypatch):
    worker = _sensor_worker({"SENSOR_KEEPALIVE_PERIOD": "5"})
    sent = []
    cot = ET.Element("event", {"uid": "x"})

    async def _put(event):
        sent.append(event)

    async def _position():
        return 1.0, 2.0, 3.0, "4", "5"

    worker.put_queue = _put
    monkeypatch.setattr(worker, "_get_position", _position)
    monkeypatch.setattr(classes.lincot, "gen_sensor_cot", lambda config, *pos: cot)
    monkeypatch.setattr(classes.asyncio, "sleep", _stop_sleep)
    with pytest.raises(_StopLoop):
        asyncio.run(worker.run())
    assert sent == [ET.tostring(cot)]


def test_sensor_run_skips_none_cot(monkeypatch):
    worker = _sensor_worker()
    sent = []

    async def _put(event):
        sent.append(event)

    async def _position():
        return 0.0, 0.0, 0.0, "9", "9"

    worker.put_queue = _put
    monkeypatch.setattr(worker, "_get_position", _position)
    monkeypatch.setattr(classes.lincot, "gen_sensor_cot", lambda *a: None)
    monkeypatch.setattr(classes.asyncio, "sleep", _stop_sleep)
    with pytest.raises(_StopLoop):
        asyncio.run(worker.run())
    assert sent == []


@pytest.fixture
def gpsd_stream(monkeypatch):
    """Serve protocol replies without opening a TCP socket."""
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())

    def serve(*lines):
        reader = Mock(readline=AsyncMock(side_effect=[*lines, b""]))
        connect = AsyncMock(return_value=(reader, writer))
        monkeypatch.setattr(asyncio, "open_connection", connect)
        return writer

    monkeypatch.setattr(classes, "_GPSD_DEFAULT", True)
    return serve


def _poll(**fields):
    tpv = {"class": "TPV", "mode": 3, "lat": 1.0, "lon": 2.0, "altHAE": 30.0}
    tpv.update(fields)
    return json.dumps({"class": "POLL", "active": 1, "tpv": [tpv]}).encode()


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"epx": 3.2, "epv": 5.1}, (30.0, "3.2", "5.1")),
        ({"epx": 0.0, "epv": 0}, (30.0, "0.0", "0.0")),
        ({"epx": None, "epv": None}, (30.0, "9999999.0", "9999999.0")),
        ({}, (30.0, "9999999.0", "9999999.0")),
        ({"mode": 2, "epv": 1}, (9999999.0, "9999999.0", "9999999.0")),
    ],
)
def test_receiver_gpsd_fix_and_accuracy(gpsd_stream, fields, expected):
    writer = gpsd_stream(b'{"class":"VERSION"}', b'{"class":"WATCH"}', _poll(**fields))
    worker = _sensor_worker({"SENSOR_LAT": "10", "SENSOR_LON": "20"})
    assert asyncio.run(worker._get_position()) == (1.0, 2.0, *expected)
    assert writer.write.call_args_list == [
        call(b'?WATCH={"enable":true};\n'),
        call(b"?POLL;\n"),
    ]
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.parametrize(
    "reply",
    [
        _poll(mode=1),
        _poll(mode=0),
        _poll(lat=None),
        _poll(lat=0, lon=0),
        _poll(lon="nan"),
        _poll(time="2000-01-01T00:00:00Z"),
        b'{"class":"POLL","active":0}',
        b'{"class":"POLL","active":1,"tpv":[]}',
        b'{"class":"POLL","active":1,"tpv":[null]}',
        b"not json",
        b"",
    ],
)
def test_receiver_falls_back_on_no_fix_or_broken_stream(gpsd_stream, reply):
    worker = _sensor_worker({"SENSOR_LAT": "10.5", "SENSOR_LON": "20.5"})
    writer = gpsd_stream(reply)
    assert asyncio.run(worker._get_position()) == (
        10.5,
        20.5,
        0.0,
        "9999999.0",
        "9999999.0",
    )
    writer.wait_closed.assert_awaited_once()


def test_receiver_connection_backoff_and_reset(monkeypatch):
    worker = _sensor_worker({"SENSOR_GPSD": "1", "STATIC_LAT": "7", "STATIC_LON": "8"})
    poll = AsyncMock(side_effect=[ConnectionRefusedError(), OSError(), None])
    monkeypatch.setattr(worker, "_poll_gpsd", poll)
    clock = Mock(return_value=100)
    monkeypatch.setattr(classes, "time", Mock(monotonic=clock))
    for now, attempts in [(100, 1), (100.5, 1), (101, 2), (102, 2), (103, 3)]:
        clock.return_value = now
        assert asyncio.run(worker._get_position())[:2] == (7, 8)
        assert poll.await_count == attempts
    assert worker._backoff == 1


def test_cancel_blocked_receiver_closes_socket(monkeypatch):
    async def drive():
        started = asyncio.Event()

        async def blocked():
            started.set()
            await asyncio.Event().wait()

        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        reader = Mock(readline=blocked)
        monkeypatch.setattr(
            asyncio, "open_connection", AsyncMock(return_value=(reader, writer))
        )
        worker = _sensor_worker({"SENSOR_GPSD": "1"})
        task = asyncio.create_task(worker.run())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()

    asyncio.run(drive())
