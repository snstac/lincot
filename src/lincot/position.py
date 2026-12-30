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

"""Position source helpers for LINCOT."""

import json
import math
from configparser import SectionProxy
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional, Union

from lincot.settings import Config, config_number

# Satellite/DOP fields worth lifting out of the gpsd SKY report.
SKY_FIELDS = ("hdop", "pdop", "vdop", "gdop", "nSat", "uSat")
UNKNOWN = "9999999.0"


def finite(value: object) -> Optional[float]:
    """Parse numeric fields without accepting JSON booleans as 0 or 1."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def coordinates(lat: object, lon: object) -> Optional[tuple[float, float]]:
    """Only accept complete positions that survive PyTAK's four-place truncation."""
    y, x = finite(lat), finite(lon)
    if y is None or x is None or abs(y) > 90 or abs(x) > 180:
        return None
    if abs(y) < 0.0001 and abs(x) < 0.0001:
        return None
    return y, x


def fix_kind(tpv: dict) -> str:
    mode = tpv.get("mode")
    if isinstance(mode, int) and mode in (2, 3):
        return f"{mode}D"
    return "none"


def current_fix(tpv: dict, config: Config) -> bool:
    """Require lock and reject delayed, malformed or future-dated observations."""
    if fix_kind(tpv) == "none" or tpv.get("status") in (0, 8):
        return False
    # Some gpsd receivers lack a clock. Never reuse a previous poll's fix.
    if "time" not in tpv:
        return True
    stamp = tpv["time"]
    if not isinstance(stamp, str):
        return False
    try:
        observed = datetime.fromisoformat(
            stamp.removesuffix("Z") + "+00:00" if stamp.endswith("Z") else stamp
        )
        age = (datetime.now(timezone.utc) - observed).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return False
    return -5 <= age <= config_number(config, "GPS_MAX_AGE", 120.0, minimum=0.001)


def clean_tpv(tpv: dict) -> dict:
    """Drop unusable telemetry before it reaches XML or status JSON."""
    result = tpv.copy()
    for key in (
        "lat",
        "lon",
        "altHAE",
        "altMSL",
        "epx",
        "epy",
        "eph",
        "epv",
        "speed",
        "track",
        *SKY_FIELDS,
    ):
        if key not in result:
            continue
        number = finite(result[key])
        if (
            number is None
            or (number < 0 and key not in ("lat", "lon", "altHAE", "altMSL"))
            or (key == "track" and number > 360)
            or (key in ("altHAE", "altMSL", "epv") and tpv.get("mode") == 2)
        ):
            del result[key]
        elif key in ("nSat", "uSat"):
            result[key] = int(number)
        else:
            result[key] = number
    return result


def merge_sky(
    gps_info: Dict[str, Any], sky_lines: Optional[Iterable[Union[str, dict]]]
) -> Dict[str, Any]:
    """Merge satellite/DOP quality from gpsd SKY reports into a TPV dict.

    gpsd emits SKY in two flavors: a full sky view carrying ``satellites`` (and
    ``uSat``/``nSat``), and DOP-only updates in between — on a u-blox 7 only
    every third SKY is the full one. Taking just the last SKY in a sample
    therefore loses the satellite counts most of the time, which is exactly what
    happened in the field (HDOP present, sats missing). So scan every SKY and
    keep the last non-null value per field, and fall back to counting the
    ``satellites`` array when the explicit counts are absent.
    """
    for line in sky_lines or []:
        try:
            sky = json.loads(line) if isinstance(line, str) else line
        except (ValueError, RecursionError):
            continue
        if not isinstance(sky, dict) or sky.get("class") != "SKY":
            continue
        if gps_info.get("device") and sky.get("device") not in (
            None,
            gps_info["device"],
        ):
            continue

        for key in SKY_FIELDS:
            val = sky.get(key)
            if finite(val) is not None:
                gps_info[key] = val

        sats = sky.get("satellites")
        if isinstance(sats, list) and sats and all(isinstance(s, dict) for s in sats):
            gps_info.setdefault("nSat", len(sats))
            if gps_info.get("uSat") is None:
                gps_info["uSat"] = sum(1 for s in sats if s.get("used"))
    return gps_info


def first_present(*values: Any) -> Any:
    """Return the first value that is not None or blank; 0.0 counts."""
    for value in values:
        if value is not None and str(value).strip():
            return value
    return None


def static_position_configured(config: Union[dict, SectionProxy, None]) -> bool:
    """Return True when STATIC_LAT and STATIC_LON are both set."""
    config = config or {}
    lat = config.get("STATIC_LAT")
    lon = config.get("STATIC_LON")
    return bool(
        lat is not None and lon is not None and str(lat).strip() and str(lon).strip()
    )


def static_tpv(config: Union[dict, SectionProxy, None]) -> Optional[dict]:
    """Build a gpspipe-compatible TPV dict from static coordinates."""
    if not static_position_configured(config):
        return None
    config = config or {}
    coords = coordinates(config.get("STATIC_LAT"), config.get("STATIC_LON"))
    if coords is None:
        return None
    lat, lon = coords
    return {
        "class": "TPV",
        "lat": lat,
        "lon": lon,
        "altHAE": first_present(config.get("STATIC_HAE"), UNKNOWN),
        "track": config.get("STATIC_COURSE") or "0.0",
        "speed": config.get("STATIC_SPEED") or "0.0",
    }
