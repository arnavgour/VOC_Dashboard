# VOC Dashboard

Collects gas-sensor readings from a Wio Terminal over USB serial, labels each
recording with the item/smell being measured, streams it to a live browser
dashboard, archives it to CSV, and writes it to InfluxDB Cloud.

The label is the point of the whole thing: every point goes to InfluxDB as a
tag, so you can group and compare smells later.

```
air_quality,item=roasted\ coffee,session=20260921-102707 temp=30.98,humd=41.8,pres=102.68,co2=11159i,voc1=31962i,voc2=2.46,no2=2.06,eth=2.74,co=2.78 1789966627777835000
```

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env     # then fill in INFLUX_TOKEN and SERIAL_PORT
```

Find the Wio Terminal's port:

```bash
.venv/bin/python -m app.main --list-ports
```

## Run

```bash
.venv/bin/python -m app.main                      # uses SERIAL_PORT from .env
.venv/bin/python -m app.main -p /dev/cu.usbmodem1101
.venv/bin/python -m app.main --simulate           # fake data, no hardware
```

Then open <http://127.0.0.1:8000>.

The **Simulation** toggle at the top right switches between fake data and the
real board without restarting the server; turning it off reveals a port picker.
The first status pill always tells you which one you are looking at, and reads
`no data from <port>` if a port opens but nothing arrives — which is what
happens if you pick a Bluetooth device, or the board isn't printing CSV.

Switching sources clears the charts and ends any recording in progress, so a
session can never contain a mix of simulated and real readings.

## Collecting a labelled sample

1. Readings stream to the charts continuously. Nothing is saved yet — let the
   sensors settle first, which matters a lot for MOX gas sensors.
2. Type the item into **Item / smell being measured** (`roasted coffee`,
   `petrol`, `rotten banana`, `baseline air`, …).
3. Pick an auto-stop duration and press **Start recording**.

While recording, each sample is appended to
`data/<item>.<timestamp>.csv` and queued for InfluxDB. Recording stops at the
duration limit or when you press stop.

Record a `baseline air` session between items. Without a baseline the gas
readings are hard to interpret, since MOX sensors drift with temperature and
humidity.

## Data model

| Part | Value |
|---|---|
| Measurement | `air_quality` (`INFLUX_MEASUREMENT`) |
| Tags | `item` — the smell label; `session` — one recording run |
| Fields | `temp`, `humd`, `pres`, `voc2`, `no2`, `eth`, `co` as floats; `co2`, `voc1` as integers |
| Timestamp | nanoseconds |

Two settings are effectively permanent once you have data:

- **`INT_FIELDS`** — InfluxDB pins a field's type on first write. Writing
  `co2=11267i` once and `co2=11267` later is rejected as a type conflict.
- **`INFLUX_PRECISION`** — the Postman example uses `precision=s`. At second
  precision, two samples in the same second with the same tags are the *same*
  point and the later one overwrites the earlier. The default here is `ns`.

The `session` tag makes each run individually addressable, so a bad capture can
be deleted without touching the rest of that item's data.

### Querying

```flux
from(bucket: "VOC")
  |> range(start: -24h)
  |> filter(fn: (r) => r._measurement == "air_quality")
  |> filter(fn: (r) => r._field == "co2")
  |> group(columns: ["item"])
  |> mean()
```

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | Source state, current label, session, Influx counters |
| GET | `/api/ports` | Available serial ports |
| POST | `/api/label` | `{"item": "...", "notes": "..."}` — stage a label |
| POST | `/api/record/start` | `{"item": "...", "duration_s": 60}` |
| POST | `/api/record/stop` | End the session |
| GET | `/api/recordings` | Saved CSV files |
| WS | `/ws` | Live sample stream |

Useful for scripted capture runs:

```bash
curl -X POST localhost:8000/api/record/start \
  -H 'Content-Type: application/json' \
  -d '{"item":"roasted coffee","duration_s":60}'
```

## Firmware

`wio_terminal/voc_sensor.ino` is a template that prints the expected CSV format.
Fill in `readSensors()` with your sensor libraries. The column names must match
`FIELD_NAMES` in `.env`, or the sketch can print a header line and the dashboard
will pick the names up from that.

## Testing without hardware or a real bucket

```bash
.venv/bin/python scripts/mock_influx.py    # prints line protocol it receives
INFLUX_URL=http://127.0.0.1:8086 INFLUX_TOKEN=test \
  .venv/bin/python -m app.main --simulate
```

## Failure handling

Points that InfluxDB rejects (bad token, network down, type conflict) are
appended to `data/influx_failed.log` as raw line protocol rather than dropped.
Once the cause is fixed they can be replayed:

```bash
curl --request POST "$INFLUX_URL/api/v2/write?org=Developer&bucket=VOC&precision=ns" \
  --header "Authorization: Token $INFLUX_TOKEN" \
  --header "Content-Type: text/plain; charset=utf-8" \
  --data-binary @data/influx_failed.log
```

The CSV archive is written independently of InfluxDB, so a failed upload never
costs you the session.
