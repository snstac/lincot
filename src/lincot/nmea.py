"""Convert checksummed NMEA sentences from a bounded GPS_INFO_CMD sample."""

import re
from datetime import datetime, timedelta, timezone
from functools import reduce
from operator import xor
from typing import Optional

from lincot.position import finite


def _degrees(value: str, side: str, hemispheres: str) -> float:
    width = 2 if hemispheres == "NS" else 3
    if len(side) != 1 or side not in hemispheres:
        raise ValueError("missing or invalid hemisphere")
    if not re.fullmatch(rf"\d{{{width + 2}}}(?:\.\d+)?", value):
        raise ValueError("invalid degrees/minutes")
    minutes = float(value[width:])
    if minutes >= 60:
        raise ValueError("invalid minutes")
    degrees = int(value[:width]) + minutes / 60
    return degrees if side == hemispheres[0] else -degrees


def _timestamp(clock: str, date: Optional[str]) -> str:
    if not re.fullmatch(r"\d{6}(?:\.\d+)?", clock):
        raise ValueError("invalid UTC time")
    now = datetime.now(timezone.utc)
    if date is not None and not re.fullmatch(r"\d{6}", date):
        raise ValueError("invalid RMC date")
    fmt = "%d%m%y%H%M%S" + (".%f" if "." in clock else "")
    stamp = datetime.strptime(
        (date or now.strftime("%d%m%y")) + clock[:13], fmt
    ).replace(tzinfo=timezone.utc)
    # GGA carries UTC time but no date. Choose the nearest UTC day.
    if date is None:
        if stamp - now > timedelta(hours=12):
            stamp -= timedelta(days=1)
        elif now - stamp > timedelta(hours=12):
            stamp += timedelta(days=1)
    return stamp.isoformat()


def parse_nmea(line: str) -> Optional[dict]:
    """Return TPV, including explicit loss of lock; ignore corrupt/other frames."""
    if len(line) > 128 or not line.isascii():
        return None
    frame = re.fullmatch(r"\$([A-Z]{2}(GGA|RMC),[^*]+)\*([0-9a-fA-F]{2})", line)
    if not frame:
        return None
    body, kind, checksum = frame.groups()
    if reduce(xor, body.encode("ascii")) != int(checksum, 16):
        return None
    fields = body.split(",")
    tpv: dict = {"class": "TPV", "mode": 1}
    try:
        if kind == "RMC":
            if fields[2] != "A" or (
                len(fields) > 12 and fields[12] not in ("", "A", "D", "F", "P", "R")
            ):
                return tpv
            tpv["time"] = _timestamp(fields[1], fields[9])
            speed = finite(fields[7])
            if speed is not None:
                tpv["speed"] = speed * 1852 / 3600
            tpv["track"] = fields[8]
            offset = 3
        else:
            if fields[6] not in ("1", "2", "3", "4", "5"):
                return tpv
            tpv.update(time=_timestamp(fields[1], None), uSat=fields[7], hdop=fields[8])
            msl = finite(fields[9])
            if msl is not None and fields[10] == "M":
                tpv["altMSL"] = msl
                separation = finite(fields[11])
                if separation is not None and fields[12] == "M":
                    tpv["altHAE"] = msl + separation
            offset = 2
        tpv["lat"] = _degrees(fields[offset], fields[offset + 1], "NS")
        tpv["lon"] = _degrees(fields[offset + 2], fields[offset + 3], "EW")
    except (IndexError, ValueError):
        return None
    tpv["mode"] = 3 if "altMSL" in tpv else 2
    return tpv
