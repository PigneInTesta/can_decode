# can_decode

Decode CAN frames from [candump](https://github.com/linux-can/can-utils) into CSV, from a log file or live from the bus.
Signals are described in a simple JSON file. The output is ready for plotting tools such as [PlotJuggler](https://github.com/facontidavide/PlotJuggler).

## Usage

```bash
# Offline: decode a log recorded with candump -l
candump -l can0
python3 can_decode.py candump-2026-12-08_162900.log    # -> .csv next to it

# Live: let the script run candump
python3 can_decode.py --live can0

# Live: pipe candump yourself (e.g. to keep the raw log too)
candump -L can0 | tee raw.log | python3 can_decode.py -
```

Arguments after `--live` are passed unchanged to `candump -L`, so candump filters work:

```bash
python3 can_decode.py --live can0,100:7FF -o run.csv --udp 9870
```

### Options

| Option | Description |
|---|---|
| `LOG` / `-` | candump log file, or `-` to read `candump -L` output from stdin |
| `--live IFACE...` | run `candump -L IFACE...` and decode in real time |
| `-c, --config FILE` | JSON signal definition (default `signals.json`) |
| `-o, --output FILE` | output CSV (default `<log>.csv` offline, none when live) |
| `-i, --interface IF` | only decode frames from this interface |
| `--hold` | repeat the last known value instead of leaving empty cells |
| `--units` | add units to column names and printed output |
| `--udp [HOST:]PORT` | stream decoded values as JSON over UDP |
| `-q, --quiet` | don't print decoded frames when live / stdin |

When live, decoded frames are printed in candump style, and the CSV is flushed after every frame. A summary of decoded, unknown and invalid frames is printed when the script ends.

## Output

- **CSV:** the first column is `timestamp` (epoch seconds, taken from the log as it is), then one column per signal. Each decoded frame is one row. Cells for signals not in that frame are empty, unless you use `--hold`.
- **UDP:** one JSON object per frame, e.g. `{"timestamp": 1764514000.13, "strain_ch1": 10.0}`.
  In PlotJuggler, choose *Streaming -> UDP Server*, port `9870`, protocol *JSON*, and use the field `timestamp` as the time.

## Signal definition

```json
{
  "_comment": "keys starting with _ are ignored",

  "0x123": {
    "name": "MESSAGE_1",
    "byte_order": "little",
    "signals": [
      {"name": "signal_a", "start_bit": 0,  "length": 16, "signed": true, "scale": 0.01, "unit": "V"},
      {"name": "signal_b", "start_bit": 16, "length": 8,  "scale": 0.5, "offset": -40, "unit": "degC"},
      {"name": "flag_c",   "start_bit": 24, "length": 1}
    ]
  },

  "0x124": {
    "name": "MESSAGE_2",
    "byte_order": "big",
    "signals": [
      {"name": "signal_d", "start_bit": 7,  "length": 12, "unit": "rpm"},
      {"name": "signal_e", "start_bit": 39, "length": 32, "float": true, "unit": "Nm"}
    ]
  },

  "0x18FF0001": {
    "name": "MESSAGE_3",
    "signals": [
      {"name": "counter", "start_bit": 0, "length": 8},
      {"name": "mixed",   "start_bit": 15, "length": 16, "byte_order": "big"}
    ]
  }
}
```

- **Key:** CAN ID, written in hex (`"0x101"`) or decimal. Extended IDs work too. Keys starting with `_` are ignored, so you can use them for comments.
- **`byte_order`:** `little` (Intel, the default) or `big` (Motorola). Set it on the message, and override it on a single signal if needed.

Each signal has these fields:

| Field | Required | Description |
|---|---|---|
| `name` | yes | CSV column name; must be unique across the whole file |
| `start_bit` | yes | DBC convention: LSB for `little`, MSB for `big` |
| `length` | yes | 1–64 bits; for a float, 16, 32 or 64 |
| `signed` | no | two's complement (default `false`) |
| `float` | no | read the bits as an IEEE-754 float (default `false`) |
| `scale`, `offset` | no | `physical = raw * scale + offset` (default `1`, `0`) |
| `unit` | no | only used for display (`--units`) |

## Supported frames

Classic CAN and CAN FD (`id##flags data`), with 11-bit and 29-bit IDs. Remote frames are skipped, and so are IDs that aren't in the config.

## TO DO:
- [ ] Add support to DBC file as config file
