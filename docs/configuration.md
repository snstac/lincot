# Configuration

LINCOT reads a `[lincot]` INI section or equivalent environment variables (PyTAK convention: ALL CAPS).

`POLL_INTERVAL`, `GPS_INFO_TIMEOUT`, `GPS_MAX_AGE`, `COT_STALE` and
`SENSOR_KEEPALIVE_PERIOD` fall back to the default shown below,
with a logged warning, when they are empty or not a number (for example
`POLL_INTERVAL=` left blank in `/etc/default/lincot`); they do not stop the
service. `STATIC_LAT`/`STATIC_LON` that are not valid coordinates disable
static mode output and are reported as `bad_static_position`.

## Required

| Key | Description |
|-----|-------------|
| `COT_URL` | CoT destination URL (`udp://`, `tcp://`, `tls://`, etc.) |

## Identity

| Key | Default | Description |
|-----|---------|-------------|
| `CALLSIGN` | hostname | Marker callsign |
| `COT_UID` | `/etc/machine-id` | Stable CoT event UID |

## Position

| Key | Default | Description |
|-----|---------|-------------|
| `STATIC_LAT` | — | Fixed latitude (requires `STATIC_LON`) |
| `STATIC_LON` | — | Fixed longitude (requires `STATIC_LAT`) |
| `STATIC_HAE` | unknown | Optional altitude |
| `STATIC_COURSE` | `0.0` | Optional track course |
| `STATIC_SPEED` | `0.0` | Optional track speed (m/s) |
| `GPS_INFO_CMD` | `gpspipe --json -n 12` | Command to fetch TPV + SKY JSON. Keep at least ~12 records: gpsd interleaves DOP-only SKY reports, and fewer records usually miss the satellite counts |
| `GPS_INFO_TIMEOUT` | `15` | Seconds before `GPS_INFO_CMD` is killed (counted as `gps_cmd_timeout`) |
| `GPS_MAX_AGE` | `120` | Maximum age of a timestamped live fix in seconds, independent of the outgoing event's `COT_STALE` |
| `POLL_INTERVAL` | `61` | Seconds between reports (minimum 1) |

When both `STATIC_LAT` and `STATIC_LON` are set, static mode is used instead of gpsd.

### Live fixes and serial receivers

Let gpsd own the serial port and use the default JSON command for full
TPV and SKY detail. Alternatively, `GPS_INFO_CMD = gpspipe -r -n 12` or a
trusted, finite serial reader can supply checksummed NMEA GGA and RMC lines.
The reader owns device setup and must exit before `GPS_INFO_TIMEOUT`.
LinCoT uses the last position report in each sample, including loss of lock.
It does not combine altitude and motion from different sentences. GGA has no
date, so LinCoT assumes the nearest UTC day. Use dated RMC or GPSd JSON if
replayed data from an earlier day is a concern.

Live GPSd reports require mode 2 or 3. A 2D fix has unknown altitude and
vertical error. Missing timestamps are accepted for clockless receivers, but
malformed timestamps, fixes older than `GPS_MAX_AGE`, and times more than
five seconds ahead of the host clock are rejected. No previous fix is reused.
All sources require finite, in-range coordinates. A point that would be
`0,0` at PyTAK's four decimal places is suppressed; either axis alone can be zero.

Command failures, timeouts and samples without a position report double the
poll delay up to 300 seconds (never below `POLL_INTERVAL`). A report resets
the delay even when the receiver is searching. PyTAK handles TAK transport
reconnections separately.

## CoT

| Key | Default | Description |
|-----|---------|-------------|
| `COT_TYPE` | `a-f-G-E-S` | CoT event type |
| `COT_STALE` | `3600` | Stale time in seconds |

## Receiver beacon

A second, periodic `a-f-G-E-S-E` marker for the GPS receiver itself, sent by
`SensorWorker`. It tries local gpsd if enabled, then a complete
`SENSOR_LAT`/`SENSOR_LON` pair, then a complete `STATIC_LAT`/`STATIC_LON` pair.
Without a valid pair it sends nothing. The local GPSd poll uses a cancellable
socket with `GPS_INFO_TIMEOUT` and backs off connection failures independently.

| Key | Default | Description |
|-----|---------|-------------|
| `SENSOR_BEACON` | `1` | Set `0` (or `false`/`no`/`off`) to disable the receiver marker |
| `SENSOR_GPSD` | Auto | Set `1` to poll `127.0.0.1:2947` or `0` to use only configured coordinates. By default enabled if the legacy `gpsd` Python module is installed |
| `SENSOR_KEEPALIVE_PERIOD` | `30` | Seconds between receiver beacons (minimum 1) |
| `SENSOR_ID` | `lincot_{hostname}` | Sensor id; CoT uid is `SENSOR.{SENSOR_ID}` |
| `SENSOR_CALLSIGN` | `SENSOR_ID` | Receiver marker callsign |
| `SENSOR_COT_TYPE` | `a-f-G-E-S-E` | Receiver marker CoT type |
| `SENSOR_PAYLOAD_TYPE` | `GPS-Receiver` | `<sensor type>` attribute |
| `SENSOR_LAT` / `SENSOR_LON` / `SENSOR_HAE` | — | Receiver position when gpsd has no fix |

## Edge node metadata (remarks + link)

| Key | Default | Description |
|-----|---------|-------------|
| `COCKPIT_URL` | `http://{host-ip}:9090/` | Cockpit URL in remarks and `<link>`. Defaults to the default-route (then `wifi0`/`wlan0`) IPv4 address, else `{hostname}.local`. A `localhost` override is rewritten to that address |
| `SSH_USER` | `pi` | SSH user hint in remarks |
| `REMARKS_EXTRA` | — | Additional freeform remark text |
| `REMARKS_EXTRA_CMD` | — | Command to run for dynamic freeform remark text; stdout is appended |
| `REMARKS_EXTRA_CMD_TIMEOUT` | `2` | Seconds before the dynamic remarks command is abandoned |
| `COT_DETAIL_XML_CMD` | — | Trusted command producing XML children for `<detail>`. Malformed fragments, DTDs, entities, output over 65,536 characters and nesting beyond 31 levels are discarded |
| `COT_DETAIL_XML_CMD_TIMEOUT` | `2` | Seconds before the dynamic detail command is abandoned |
| `COT_HOST_ID` | `lincot@{hostname}` | Source attribution in remarks |

## PyTAK transport / TLS

LINCOT uses PyTAK for networking. See the [PyTAK configuration guide](https://pytak.rtfd.io/en/latest/configuration/) for:

- `TAK_PROTO`, `DEBUG`, `PREF_PACKAGE`
- `PYTAK_TLS_CLIENT_CERT`, `PYTAK_TLS_CLIENT_KEY`, and related TLS options

See [example-config.ini](https://github.com/snstac/lincot/blob/main/example-config.ini) in the repository.
