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

"""LINCOT Class Definitions."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
import xml.etree.ElementTree as ET
from importlib.util import find_spec
from multiprocessing.queues import Queue
from typing import Optional, Union

import pytak

import lincot
from lincot.nmea import parse_nmea
from lincot.position import (
    UNKNOWN,
    clean_tpv,
    coordinates,
    current_fix,
    first_present,
    merge_sky,
    static_position_configured,
    static_tpv,
)
from lincot.position import fix_kind as _fix_kind
from lincot.settings import Config, config_number

# Retain the previous opt-in for hosts with gpsd-py3 installed. Its synchronous
# global socket has no timeout, so use a cancellable connection for each poll.
_GPSD_DEFAULT = find_spec("gpsd") is not None


class _NoStatus:
    """Stand-in for pytak.StatusWriter on a pytak too old to have one.

    AryaOS boxes are updated as packages, so lincot can land on a host whose
    pytak predates StatusWriter (added in 7.4.0) -- 7.3.13 is still in the
    field. A hard reference would raise AttributeError at import and take the
    gateway down over its telemetry helper, which is exactly backwards: putting
    the host on the map is the job, reporting on it is not.

    Degrading here is safe because it is VISIBLE. With nothing writing
    /run/lincot/status.json, the Cockpit plugin reports "No status from this
    gateway ... may be running a pytak too old to report status" rather than
    rendering an empty feed as though the GPS were merely searching.
    """

    def count(self, *args: object, **kwargs: object) -> None:
        return None

    def record(self, *args: object, **kwargs: object) -> None:
        return None

    def set(self, *args: object, **kwargs: object) -> None:
        return None

    def set_health(self, *args: object, **kwargs: object) -> None:
        return None

    def set_input(self, *args: object, **kwargs: object) -> None:
        return None

    def set_output(self, *args: object, **kwargs: object) -> None:
        return None

    def write(self, *args: object, **kwargs: object) -> bool:
        return False


# Resolved at import so a missing StatusWriter is a startup-time decision
# rather than an AttributeError on the first fix.
_StatusWriter = getattr(pytak, "StatusWriter", None)


def make_status(app_name: str, version: str) -> Union[_NoStatus, pytak.StatusWriter]:
    """Return a status writer, or a no-op if this pytak has none."""
    if _StatusWriter is None:
        return _NoStatus()
    return _StatusWriter(app_name, version=version)


def _sample(output: str) -> tuple[Optional[dict], str]:
    """Keep the last position report, including explicit loss of lock."""
    tpv = None
    sky = []
    reason = "no_tpv"
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("$"):
            sentence = parse_nmea(line)
            if sentence is not None:
                tpv = sentence
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            reason = "bad_json"
            continue
        if not isinstance(record, dict):
            continue
        if record.get("class") == "TPV":
            tpv = record
        elif record.get("class") == "SKY":
            sky.append(record)
    if tpv is not None:
        merge_sky(tpv, sky)
    return tpv, reason


class LincotWorker(pytak.QueueWorker):
    """Poll GPS or static position and emit CoT events."""

    # Resolved again in run(); defaulted here so handle_data() can report the
    # source even if it is driven directly (tests, or a future caller).
    _position_source = "gpsd"

    def __init__(self, queue: Union[asyncio.Queue, Queue], config: Config) -> None:
        """Initialize this class."""
        super().__init__(queue, config)
        if static_position_configured(config):
            self._position_source = "static"

        # Runtime status for Cockpit. Systemd gives us /run/lincot via
        # RuntimeDirectory=, so this lands where the plugin looks for it.
        #
        # LincotWorker owns the file, not SensorWorker: two workers writing one
        # path would clobber each other, and this is the worker whose silence
        # actually means something is wrong.
        self.status = make_status("lincot", lincot.__version__)
        self.status.set_health("degraded", "waiting for position")
        self.status.set_input(source=self._position_source)
        self.status.set_output("connected")

    async def handle_data(self, data: object) -> None:
        """Handle received GPS Info data."""
        if not isinstance(data, dict) or not data:
            # Nothing was read. Deliberately NOT counted as received, so a
            # receiver producing nothing cannot be mistaken for one with a fix.
            return

        data = clean_tpv(data)
        self.status.count("rx")
        self.status.set_input(
            last_observation=time.time(),
            source=self._position_source,
            fix=_fix_kind(data),
        )

        event: Optional[bytes] = lincot.position_to_cot(data, self.config)

        # Record EVERY poll, not only the ones that place the host. A GPS that
        # is powered and searching still proves the chain works; a feed showing
        # only successful fixes would sit empty on a box that is merely indoors,
        # which reads as a fault. The `placed` flag keeps the two distinct.
        self.status.record(
            fix=_fix_kind(data),
            lat=data.get("lat"),
            lon=data.get("lon"),
            alt=first_present(data.get("altHAE"), data.get("altMSL")),
            speed=data.get("speed"),
            track=data.get("track"),
            sats_used=data.get("uSat"),
            sats_seen=data.get("nSat"),
            hdop=data.get("hdop"),
            source=self._position_source,
            placed=event is not None,
        )

        if event:
            self.status.count("emitted")
            self.status.set_health("ok", "position output active")
            self.status.set_output("connected")
            self.status.write()
            await self.put_queue(event)
            return

        # The common indoor case: a TPV with mode 0/1 carries no lat/lon.
        self.status.count("no_fix")
        self.status.set_health("degraded", "GNSS receiver has no position fix")
        self.status.write()

    def _poll_failure(self, reason: str) -> bool:
        self.status.count(reason)
        self.status.set_health("degraded", reason)
        self.status.write()
        return False

    async def get_gps_info(self) -> bool:
        """Return whether the receiver responded, even if it has no lock."""
        try:
            gpspipe_data = await self._read_gps_output()
        except asyncio.TimeoutError:
            self._logger.warning("GPS command timed out: %s", self.gps_info_cmd)
            return self._poll_failure("gps_cmd_timeout")
        except OSError as exc:
            self._logger.warning("GPS command failed: %s", exc)
            # Each failure mode gets its own counter: "gpspipe will not run" and
            # "gpsd answers but has no fix" need different fixes, and a single
            # error count would not tell an operator which one they have.
            return self._poll_failure("gps_cmd_failed")

        if not gpspipe_data.strip():
            self._logger.debug("No output from %s", self.gps_info_cmd)
            return self._poll_failure("gps_no_output")
        gps_info, reason = _sample(gpspipe_data)
        if gps_info is None:
            return self._poll_failure(reason)
        await self.handle_data(gps_info)
        return True

    async def _read_gps_output(self) -> str:
        """Run the configured GPS command without blocking the event loop.

        ``os.popen().read()`` blocked every coroutine in Lincot when gpspipe
        waited indefinitely for an absent receiver. That included the status
        heartbeat, so an otherwise healthy service looked wedged. Use an
        asyncio subprocess and bound it so polling can recover too.
        """
        timeout = config_number(
            self.config, "GPS_INFO_TIMEOUT", 15.0, cast=float, minimum=0.001
        )
        proc = await asyncio.create_subprocess_shell(
            self.gps_info_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # gpspipe is launched through /bin/sh. Give the command its own
            # process group so a timeout kills both the shell and its child;
            # killing only the shell orphaned gpspipe with the stdout pipe open
            # and made the subsequent communicate() wait forever.
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.communicate()
            raise
        if proc.returncode:
            error = stderr.decode("utf-8", errors="replace").strip()
            raise OSError(error or f"command exited {proc.returncode}")
        return stdout.decode("utf-8", errors="replace")

    async def run(self, number_of_iterations: int = -1) -> None:
        """Run worker loop: read position and output CoT."""
        cot_url = self.config.get("COT_URL")
        if not cot_url:
            self._logger.error("COT_URL not set, exiting.")
            return
        self._logger.info("Sending to: %s", cot_url)

        poll_interval: int = config_number(
            self.config,
            "POLL_INTERVAL",
            lincot.DEFAULT_POLL_INTERVAL,
            cast=int,
            minimum=1,
        )
        self.gps_info_cmd = self.config.get("GPS_INFO_CMD", lincot.DEFAULT_GPS_INFO_CMD)
        use_static = static_position_configured(self.config)
        self._position_source = "static" if use_static else "gpsd"

        # Write immediately, before the first poll. POLL_INTERVAL defaults to 61
        # seconds, so without this the management UI would report "no status
        # from this gateway" -- indistinguishable from a gateway that failed to
        # start -- for a full minute after every restart.
        self.status.set(
            source=self._position_source,
            poll_interval_s=poll_interval,
        )
        self.status.write(force=True)

        heartbeat = asyncio.create_task(self._heartbeat())
        delay = poll_interval
        try:
            while True:
                if use_static:
                    self._logger.info(
                        "Sending static position to %s every %s seconds.",
                        cot_url,
                        poll_interval,
                    )
                    tpv = static_tpv(self.config)
                    if tpv:
                        await self.handle_data(tpv)
                    else:
                        self._logger.warning(
                            "STATIC_LAT/STATIC_LON are not valid coordinates."
                        )
                        self.status.count("bad_static_position")
                        self.status.set_health(
                            "degraded", "STATIC_LAT/STATIC_LON are invalid"
                        )
                        self.status.write()
                else:
                    self._logger.info(
                        "Sending position from %s to %s every %s seconds.",
                        self.gps_info_cmd,
                        cot_url,
                        poll_interval,
                    )
                    if await self.get_gps_info():
                        delay = poll_interval
                    else:
                        delay = min(delay * 2, max(300, poll_interval))

                await asyncio.sleep(delay)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _heartbeat(self, interval: float = 5.0) -> None:
        """Keep the status file fresh between polls.

        The UI decides liveness from whether this file keeps changing. Writing
        only on a successful fix would make a 61-second poll interval -- or a
        GPS that is simply searching -- look like a wedged service.
        """
        while True:
            await asyncio.sleep(interval)
            self.status.write(force=True)


SensorPosition = tuple[float, float, float, str, str]


class SensorWorker(pytak.QueueWorker):
    """Periodic receiver beacon. Never manufacture a missing coordinate."""

    async def handle_data(self, data: object) -> None:
        """Queue a validated receiver position, if available."""
        if isinstance(data, tuple) and len(data) == 5:
            cot = lincot.gen_sensor_cot(self.config, *data)
            if cot is not None:
                await self.put_queue(ET.tostring(cot))

    async def run(self, _: int = -1) -> None:
        """Keep the beacon cadence independent of GPS connection backoff."""
        period = config_number(
            self.config,
            "SENSOR_KEEPALIVE_PERIOD",
            lincot.DEFAULT_SENSOR_KEEPALIVE_PERIOD,
            cast=int,
            minimum=1,
        )
        while True:
            await self.handle_data(await self._get_position())
            await asyncio.sleep(period)

    _retry_at = 0.0
    _backoff = 1

    async def _get_position(self) -> Optional[SensorPosition]:
        """Resolve sensor position: local gpsd, SENSOR_* pair, then STATIC_* pair."""
        enabled = str(self.config.get("SENSOR_GPSD", _GPSD_DEFAULT)).lower()
        if enabled in ("1", "true", "yes", "on") and time.monotonic() >= self._retry_at:
            timeout = config_number(
                self.config, "GPS_INFO_TIMEOUT", 15.0, minimum=0.001
            )
            try:
                result = await asyncio.wait_for(self._poll_gpsd(), timeout)
            except (asyncio.TimeoutError, OSError, ValueError, RecursionError) as exc:
                self._logger.debug("gpsd unavailable: %s", exc)
                self._retry_at = time.monotonic() + self._backoff
                self._backoff = min(self._backoff * 2, 300)
            else:
                self._backoff = 1
                if result is not None:
                    return result

        for prefix in ("SENSOR", "STATIC"):
            coords = coordinates(
                self.config.get(f"{prefix}_LAT"), self.config.get(f"{prefix}_LON")
            )
            if coords is not None:
                hae = config_number(
                    self.config, f"{prefix}_HAE", lincot.DEFAULT_SENSOR_HAE
                )
                return *coords, hae, UNKNOWN, UNKNOWN
        return None

    async def _poll_gpsd(self) -> Optional[SensorPosition]:
        """Read one local GPSd POLL, closing the stream even on cancellation."""
        reader, writer = await asyncio.open_connection("127.0.0.1", 2947)
        try:
            writer.write(b'?WATCH={"enable":true};\n')
            await writer.drain()
            while line := await reader.readline():
                report = json.loads(line)
                if not isinstance(report, dict):
                    continue
                if report.get("class") == "WATCH":
                    writer.write(b"?POLL;\n")
                    await writer.drain()
                if report.get("class") != "POLL":
                    continue
                reports = report.get("tpv")
                if (
                    not report.get("active")
                    or not isinstance(reports, list)
                    or not reports
                ):
                    return None
                tpv = reports[-1]
                if (
                    not isinstance(tpv, dict)
                    or tpv.get("class") != "TPV"
                    or not current_fix(tpv, self.config)
                ):
                    return None
                coords = coordinates(tpv.get("lat"), tpv.get("lon"))
                if coords is None:
                    return None
                data = clean_tpv(tpv)
                hae = first_present(data.get("altHAE"), data.get("altMSL"), UNKNOWN)
                ce = first_present(data.get("eph"), data.get("epx"), UNKNOWN)
                return *coords, float(hae), str(ce), str(data.get("epv", UNKNOWN))
            raise OSError("gpsd closed before POLL")
        finally:
            writer.close()
            await writer.wait_closed()
