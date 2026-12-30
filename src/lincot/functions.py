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

"""LINCOT functions for parsing position data and generating Cursor on Target."""

import math
import re
import shlex
import subprocess
import xml.etree.ElementTree as ET
from configparser import SectionProxy
from typing import Optional, Union
from xml.etree.ElementTree import Element

import pytak
from defusedxml import ElementTree as safe_xml
from defusedxml.common import DefusedXmlException

import lincot
from lincot.identity import get_callsign, get_uid
from lincot.position import (
    UNKNOWN,
    clean_tpv,
    coordinates,
    current_fix,
    finite,
    first_present,
    fix_kind,
    static_position_configured,
)
from lincot.remarks import build_remarks, get_cockpit_url
from lincot.settings import config_number


def sensor_beacon_enabled(config: Union[dict, SectionProxy]) -> bool:
    """Return whether the periodic receiver beacon is enabled."""
    value = config.get("SENSOR_BEACON", "1")
    return str(value).strip().lower() not in {"0", "false", "no", "off"}


def _detail_children_from_command(
    config: Union[dict, SectionProxy, None],
) -> list[Element]:
    """Run an optional command that emits XML detail children."""
    config = config or {}
    command = str(config.get("COT_DETAIL_XML_CMD") or "").strip()
    if not command:
        return []
    timeout = config_number(
        config,
        "COT_DETAIL_XML_CMD_TIMEOUT",
        lincot.DEFAULT_COT_DETAIL_XML_CMD_TIMEOUT,
        minimum=0.001,
    )
    try:
        run = subprocess.run(
            shlex.split(command),
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    if run.returncode != 0:
        return []
    xml_text = (run.stdout or "").strip()
    if not xml_text or len(xml_text) > 65536:
        return []
    try:
        wrapper = safe_xml.fromstring(
            "<detail-fragment>" + xml_text + "</detail-fragment>", forbid_dtd=True
        )
    except (ET.ParseError, DefusedXmlException):
        return []
    # ElementTree serializes recursively. Do not let a hook exhaust the stack.
    level = [wrapper]
    for _ in range(32):
        level = [child for node in level for child in node]
        if not level:
            return list(wrapper)
    return []


_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _clean_event(event: Element) -> Element:
    """ElementTree escapes markup, but does not reject XML 1.0 control characters."""
    for node in event.iter():
        if node.text:
            node.text = _INVALID_XML.sub("", node.text)
        for name, value in node.items():
            node.set(name, _INVALID_XML.sub("", str(value)))
    return event


def create_tasks(config: Union[dict, SectionProxy], clitool: pytak.CLITool) -> set:
    """Bootstrap coroutine tasks for this PyTAK application."""
    tasks: set[pytak.QueueWorker] = {lincot.LincotWorker(clitool.tx_queue, config)}
    if sensor_beacon_enabled(config):
        tasks.add(lincot.SensorWorker(clitool.tx_queue, config))
    return tasks


def _position_source(config: Union[dict, SectionProxy, None]) -> str:
    if static_position_configured(config):
        return "static"
    return "gpsd"


def _horizontal_error(gps_info: dict) -> str:
    """Return CoT circular error from gpsd TPV accuracy fields."""
    if gps_info.get("eph") is not None:
        return str(gps_info.get("eph"))
    try:
        return str(
            first_present(finite(math.hypot(gps_info["epx"], gps_info["epy"])), UNKNOWN)
        )
    except (KeyError, TypeError, ValueError):
        return "9999999.0"


def _vertical_error(gps_info: dict) -> str:
    """Return CoT linear error from gpsd TPV vertical accuracy."""
    if gps_info.get("epv") is not None:
        return str(gps_info.get("epv"))
    return "9999999.0"


# pylint: disable=too-many-locals
def position_to_cot_xml(
    gps_info: dict,
    config: Union[dict, SectionProxy, None] = None,
) -> Optional[Element]:
    """Convert a TPV position dict to a Cursor on Target event."""
    config = config or {}

    if not isinstance(gps_info, dict) or gps_info.get("class") != "TPV":
        return None

    coords = coordinates(gps_info.get("lat"), gps_info.get("lon"))
    if coords is None:
        return None
    lat, lon = coords
    position_source = _position_source(config)
    if position_source != "static" and not current_fix(gps_info, config):
        return None
    gps_info = clean_tpv(gps_info)

    cot_type: str = str(config.get("COT_TYPE") or lincot.DEFAULT_COT_TYPE)
    cot_stale: int = config_number(
        config, "COT_STALE", int(lincot.DEFAULT_COT_STALE), cast=int, minimum=1
    )
    cot_callsign: str = get_callsign(config)
    uid: str = get_uid(config)
    cockpit_url = get_cockpit_url(config)

    point = pytak.cot_point(
        lat=lat,
        lon=lon,
        hae=first_present(gps_info.get("altHAE"), gps_info.get("altMSL"), "9999999.0"),
        ce=_horizontal_error(gps_info),
        le=_vertical_error(gps_info),
    )

    track = Element("track")
    track.set("course", str(gps_info.get("track") or "0.0"))
    track.set("speed", str(gps_info.get("speed") or "0.0"))

    contact = Element("contact")
    contact.set("callsign", cot_callsign)

    link = Element("link")
    link.set("url", cockpit_url.rstrip("/"))
    link.set("relation", "r-u")
    link.set("type", cot_type)

    # CoT precisionlocation tells TAK clients the fix is GPS-derived; __gps carries
    # nerdy detail (fix type, sats used/seen, HDOP) for operators who want it.
    fix = fix_kind(gps_info)
    precisionlocation = Element("precisionlocation")
    precisionlocation.set("geopointsrc", "GPS" if position_source == "gpsd" else "USER")
    precisionlocation.set("altsrc", "GPS" if position_source == "gpsd" else "USER")

    gps_el = Element("__gps")
    gps_el.set("fix", fix)
    if gps_info.get("uSat") is not None:
        gps_el.set("sats_used", str(gps_info.get("uSat")))
    if gps_info.get("nSat") is not None:
        gps_el.set("sats_seen", str(gps_info.get("nSat")))
    if gps_info.get("hdop") is not None:
        gps_el.set("hdop", str(gps_info.get("hdop")))
    gps_el.set("speed_ms", str(gps_info.get("speed") or "0.0"))
    alt_m = first_present(gps_info.get("altHAE"), gps_info.get("altMSL"))
    gps_el.set("alt_m", "" if alt_m is None else str(alt_m))
    gps_el.set("source", position_source)

    remarks_lines = [build_remarks(config, position_source=position_source)]
    if fix != "none":
        gq = f"GPS: {fix} fix"
        if gps_info.get("uSat") is not None and gps_info.get("nSat") is not None:
            gq += f", {gps_info.get('uSat')}/{gps_info.get('nSat')} sats"
        elif gps_info.get("uSat") is not None:
            gq += f", {gps_info.get('uSat')} sats used"
        if gps_info.get("hdop") is not None:
            gq += f", HDOP {gps_info.get('hdop')}"
        remarks_lines.append(gq)

    detail = pytak.cot_detail(track, contact)
    pytak.add_remarks(detail, remarks_lines)
    detail.append(precisionlocation)
    detail.append(gps_el)
    for child in _detail_children_from_command(config):
        detail.append(child)
    detail.append(link)

    event = pytak.cot_event(
        uid=uid,
        cot_type=cot_type,
        stale=cot_stale,
        point=point,
        detail=detail,
        access=config.get("COT_ACCESS", pytak.DEFAULT_COT_ACCESS),
    )
    return _clean_event(event)


def position_to_cot(
    gps_info: dict,
    config: Union[dict, SectionProxy, None] = None,
    known_gps_info: Optional[dict] = None,
) -> Optional[bytes]:
    """Convert position to CoT XML (TAK Protocol v0)."""
    del known_gps_info  # backward-compatible signature
    cot: Optional[Element] = position_to_cot_xml(gps_info, config)
    return pytak.serialize_cot(cot, trailing_newline=True) if cot is not None else None


def gpspipe_to_cot_xml(
    gps_info: dict,
    config: Union[dict, SectionProxy, None] = None,
) -> Optional[Element]:
    """Backward-compatible alias for position_to_cot_xml."""
    return position_to_cot_xml(gps_info, config)


def gpspipe_to_cot(
    gps_info: dict,
    config: Union[dict, SectionProxy, None] = None,
    known_gps_info: Optional[dict] = None,
) -> Optional[bytes]:
    """Backward-compatible alias for position_to_cot."""
    return position_to_cot(gps_info, config, known_gps_info)


def gen_sensor_cot(
    config: Union[dict, SectionProxy, None] = None,
    lat: float = 0.0,
    lon: float = 0.0,
    hae: float = 0.0,
    ce: str = "9999999.0",
    le: str = "9999999.0",
) -> Optional[Element]:
    """Generate a periodic sensor beacon CoT (a-f-G-E-S-E)."""
    coords = coordinates(lat, lon)
    if coords is None:
        return None
    lat, lon = coords
    errors = clean_tpv({"eph": ce, "epv": le})
    config = config or {}
    sensor_id = config.get("SENSOR_ID") or lincot.DEFAULT_SENSOR_ID
    cot_type = config.get("SENSOR_COT_TYPE") or lincot.DEFAULT_SENSOR_COT_TYPE
    cot_stale = config_number(
        config, "COT_STALE", int(pytak.DEFAULT_COT_STALE), cast=int, minimum=1
    )
    callsign = config.get("SENSOR_CALLSIGN") or sensor_id
    payload_type = (
        config.get("SENSOR_PAYLOAD_TYPE") or lincot.DEFAULT_SENSOR_PAYLOAD_TYPE
    )

    contact = ET.Element("contact")
    contact.set("callsign", callsign)

    sensor_elem = ET.Element("sensor")
    sensor_elem.set("sensor_id", sensor_id)
    sensor_elem.set("type", payload_type)

    detail = pytak.cot_detail(contact, sensor_elem)

    event = pytak.cot_event(
        lat=lat,
        lon=lon,
        hae=str(first_present(finite(hae), UNKNOWN)),
        ce=_horizontal_error(errors),
        le=_vertical_error(errors),
        uid=f"SENSOR.{sensor_id}",
        cot_type=cot_type,
        stale=cot_stale,
        detail=detail,
        access=config.get("COT_ACCESS", pytak.DEFAULT_COT_ACCESS),
    )
    return _clean_event(event)
