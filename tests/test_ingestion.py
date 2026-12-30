"""Synthetic receiver samples through the worker, PyTAK queue and wire XML."""

import asyncio
import json
import shlex
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from defusedxml import ElementTree as xml

import lincot
from lincot import classes, nmea, position


@pytest.fixture(autouse=True)
def receiver_clock(monkeypatch):
    class UTCClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)

    monkeypatch.setattr(position, "datetime", UTCClock)
    monkeypatch.setattr(nmea, "datetime", UTCClock)
    monkeypatch.setattr(classes, "_StatusWriter", None)


@pytest.fixture
def tpv():
    return {
        "class": "TPV",
        "device": "/dev/ttyUSB0",
        "mode": 3,
        "time": "2026-01-01T00:00:09.500Z",
        "lat": 38.5,
        "lon": -77.25,
        "altHAE": 12.5,
        "epv": 4.0,
    }


def sentence(body):
    checksum = 0
    for char in body:
        checksum ^= ord(char)
    return f"${body}*{checksum:02X}\r\n"


GGA = "GPGGA,235959.50,3830.000,N,07715.000,W,1,08,0.9,50.0,M,-20.0,M,,"
RMC = "GNRMC,000009.00,A,3830.000,S,07715.000,E,10.0,120.0,010126,,,A"


def ingest(*samples, **settings):
    """One real transmit queue, no transport, no /run or GPS hardware."""

    async def drive():
        queue = asyncio.Queue()
        worker = lincot.LincotWorker(queue, {"COT_UID": "offline", **settings})
        worker.gps_info_cmd = "fixture"
        worker._read_gps_output = AsyncMock(side_effect=samples)
        results = []
        for _ in samples:
            await worker.get_gps_info()
            results.append(
                None if queue.empty() else xml.fromstring(queue.get_nowait())
            )
            assert queue.empty()
        return results

    return asyncio.run(drive())


@pytest.mark.parametrize(
    "mode,hae,le", [(2, "9999999.0", "9999999.0"), (3, "12.5", "4.0")]
)
def test_tpv_wire_contract(tpv, mode, hae, le):
    tpv["mode"] = mode
    sample = "\n".join(
        [
            "not-json",
            '["TPV"]',
            '{"class":"SKY","satellites":[null]}',
            '{"class":"SKY","device":"/dev/ttyUSB0","uSat":7}',
            '{"class":"SKY","device":"/dev/ttyUSB1","uSat":2}',
            json.dumps(tpv),
            '{"class":"VERSION","note":"TPV"}',
        ]
    )
    (event,) = ingest(sample, COT_STALE="90")
    assert event.get("uid") == "offline"
    assert event.get("version") == "2.0"
    start, stale = (
        datetime.fromisoformat(event.get(key).replace("Z", "+00:00"))
        for key in ("start", "stale")
    )
    assert (stale - start).total_seconds() == pytest.approx(90, abs=1)
    point = event.find("point")
    assert (point.get("lat"), point.get("lon")) == ("38.5", "-77.25")
    assert (point.get("hae"), point.get("le")) == (hae, le)
    gps = event.find("detail/__gps")
    assert gps.get("fix") == f"{mode}D"
    assert gps.get("sats_used") == "7"
    assert gps.get("alt_m") == ("" if mode == 2 else "12.5")


@pytest.mark.parametrize(
    "change",
    [
        {"mode": 0},
        {"mode": 1},
        {"mode": None},
        {"mode": []},
        {"mode": 4},
        {"mode": "3"},
        {"status": 0},
        {"status": 8},
        {"time": None},
        {"time": "bad"},
        {"time": "2026-01-01T00:00:09"},
        {"time": "2026-01-01T00:00:16Z"},
        {"time": "2025-12-31T23:58:09Z"},
        {"lat": None},
        {"lon": None},
    ],
)
def test_lost_or_unusable_fix_never_replays_previous_position(tpv, change):
    good = json.dumps(tpv)
    bad = json.dumps({**tpv, **change})
    events = ingest(good, good + "\n" + bad, bad, good)
    assert [event is not None for event in events] == [True, False, False, True]


def test_required_fields_and_age_boundary(tpv):
    for key in ("class", "mode", "lat", "lon"):
        assert (
            lincot.position_to_cot({k: v for k, v in tpv.items() if k != key}) is None
        )
    tpv["time"] = "2026-01-01T01:00:00+01:00"
    assert lincot.position_to_cot(tpv, {"GPS_MAX_AGE": "10"})
    assert lincot.position_to_cot(tpv, {"GPS_MAX_AGE": "9"}) is None
    del tpv["time"]
    assert lincot.position_to_cot(tpv)


@pytest.mark.parametrize(
    "lat,lon",
    [
        (0, 0),
        ("-0.0", "0"),
        (0.00001, -0.00002),
        ("nan", 2),
        (1, float("nan")),
        (float("inf"), 2),
        (1, "-inf"),
        (1, 181),
        (-91, 2),
        (True, 2),
        (1, []),
        ("", 2),
        ("1e500", 2),
        (10**500, 1),
    ],
)
def test_all_position_sources_reject_invalid_pairs(tpv, lat, lon):
    assert lincot.position_to_cot(dict(tpv, lat=lat, lon=lon)) is None
    assert lincot.gen_sensor_cot({}, lat, lon) is None
    assert position.static_tpv({"STATIC_LAT": lat, "STATIC_LON": lon}) is None


@pytest.mark.parametrize("lat,lon", [(0, 1), (-1, 0), (90, -180), (-90, 180)])
def test_equator_meridian_and_boundaries_are_valid(tpv, lat, lon):
    assert lincot.position_to_cot(dict(tpv, lat=lat, lon=lon))
    assert lincot.gen_sensor_cot({}, lat, lon) is not None


def test_serial_reader_command_to_real_queue():
    """Exercise subprocess framing, CRLF decoding and queue delivery together."""

    async def drive():
        queue = asyncio.Queue()
        worker = lincot.LincotWorker(queue, {"COT_UID": "serial"})
        sample = "noise\r\n" + sentence(GGA)
        worker.gps_info_cmd = "printf '%s' " + shlex.quote(sample)
        assert await worker.get_gps_info()
        event = xml.fromstring(queue.get_nowait())
        assert event.get("uid") == "serial"
        assert event.find("point").get("hae") == "30.0"

    asyncio.run(drive())


def test_nmea_wire_values_and_midnight_rollover():
    gga, rmc = ingest(sentence(GGA), sentence(RMC))
    assert gga.find("detail/__gps").get("fix") == "3D"
    assert gga.find("detail/__gps").get("sats_used") == "8"
    assert gga.find("detail/__gps").get("hdop") == "0.9"
    assert gga.find("point").get("hae") == "30.0"
    assert gga.find("point").get("lon") == "-77.25"
    assert rmc.find("point").get("lat") == "-38.5"
    assert rmc.find("point").get("lon") == "77.25"
    assert rmc.find("detail/__gps").get("fix") == "2D"
    assert rmc.find("point").get("hae") == "9999999.0"
    assert rmc.find("detail/track").get("course") == "120.0"
    assert float(rmc.find("detail/track").get("speed")) == pytest.approx(
        5.14444, abs=0.00001
    )


@pytest.mark.parametrize(
    "frame",
    [
        sentence(GGA)[:-5] + "*FF",
        GGA,
        "$GPGGA,broken",
        "$GPGGA,\ufffd*CA",
        sentence("GPGGA,1"),
        sentence("GPGSV,1,2,3"),
        sentence("GPRMC," + "x" * 150),
        sentence(GGA.replace("3830", "3860")),
        sentence(GGA.replace("3830", "383")),
        sentence(GGA.replace(",W,", ",X,")),
        sentence(RMC.replace("010126", "310225")),
        sentence(RMC.replace("010126", "")),
        sentence(RMC.replace("000009.00", "no-clock")),
        sentence(RMC.replace("000009", "260009")),
        sentence(RMC.replace("010126", "010125")),
        sentence(GGA.replace("235959", "000100")),
        sentence(GGA.replace("3830", "0000").replace("07715", "00000")),
    ],
)
def test_bad_serial_frames_do_not_poison_next_poll(frame):
    bad, recovered = ingest(frame, frame + "\n" + sentence(RMC))
    assert bad is None
    assert recovered is not None


@pytest.mark.parametrize(
    "loss", [GGA.replace(",1,08,", ",0,08,"), RMC.replace(",A,", ",V,"), RMC[:-1] + "N"]
)
def test_nmea_loss_wins_over_earlier_fix(loss):
    assert ingest(sentence(GGA) + sentence(loss)) == [None]


def test_real_pytak_workers_and_static_marker():
    async def drive():
        queue = asyncio.Queue()
        config = {
            "SENSOR_GPSD": "0",
            "STATIC_LAT": "0",
            "STATIC_LON": "15",
            "STATIC_HAE": "0",
        }
        workers = lincot.create_tasks(config, SimpleNamespace(tx_queue=queue))
        assert {type(w) for w in workers} == {lincot.SensorWorker, lincot.LincotWorker}
        for worker in workers:
            if isinstance(worker, lincot.SensorWorker):
                await worker.handle_data(None)
                await worker.handle_data(await worker._get_position())
            else:
                await worker.handle_data(position.static_tpv(config))
        assert queue.qsize() == 2
        events = [xml.fromstring(queue.get_nowait()) for _ in range(2)]
        assert {e.get("type") for e in events} == {"a-f-G-E-S", "a-f-G-E-S-E"}
        assert all(e.find("point").get("lon") == "15.0" for e in events)

    asyncio.run(drive())


def test_invalid_optional_numbers_cannot_corrupt_wire_xml(tpv):
    tpv.update(
        speed="nan", track=400, altHAE="inf", epv=-3, eph="bad", hdop=[], uSat=False
    )
    event = xml.fromstring(lincot.position_to_cot(tpv))
    assert event.find("detail/track").attrib == {"course": "0.0", "speed": "0.0"}
    assert all(event.find("point").get(k) == "9999999.0" for k in ("hae", "ce", "le"))
    assert event.find("detail/__gps").get("hdop") is None


@pytest.mark.parametrize(
    "fragment",
    [
        '<!DOCTYPE x [<!ENTITY y "unwanted">]><extra>&y;</extra>',
        "<extra>&unknown;</extra>",
        "</detail-fragment><extra/>",
        "<extra>" * 40 + "</extra>" * 40,
        "<extra>" + "a" * 65536 + "</extra>",
    ],
)
def test_invalid_xml_hook_is_discarded_without_losing_event(tpv, fragment, monkeypatch):
    monkeypatch.setattr(
        "lincot.functions.subprocess.run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout=fragment)),
    )
    event = xml.fromstring(
        lincot.position_to_cot(tpv, {"COT_DETAIL_XML_CMD": "fixture"})
    )
    assert event.find(".//extra") is None
    assert event.find("detail/contact") is not None


def test_xml_escaping_and_control_characters(tpv):
    name = 'unit<&"'
    config = {
        "CALLSIGN": name + "\x00",
        "REMARKS_EXTRA": "<bogus/>\x01&",
        "SENSOR_ID": name + "\x02",
    }
    event = xml.fromstring(lincot.position_to_cot(tpv, config))
    assert event.find("detail/contact").get("callsign") == name
    assert "<bogus/>&" in event.findtext("detail/remarks")
    assert event.find(".//bogus") is None
    assert lincot.gen_sensor_cot(config, 1, 2).get("uid") == "SENSOR." + name
