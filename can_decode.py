#!/usr/bin/env python3
"""Decode CAN frames in candump log format into CSV, offline or live.

  can_decode.py LOG                         decode a candump -l log into LOG.csv
  can_decode.py -                           decode candump -L output from stdin
  can_decode.py --live can0 [can1,100:7FF]  run candump -L and decode live
"""

import argparse
import csv
import json
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
from pathlib import Path

LINE_RE = re.compile(
    r"^\((?P<ts>\d+\.\d+)\)\s+(?P<iface>\S+)\s+(?P<id>[0-9A-Fa-f]+)"
    r"(?P<sep>##?)(?P<payload>\S*)"
)


FLOAT_FMT = {16: "<e", 32: "<f", 64: "<d"}


class ConfigError(Exception):
    pass


def load_config(path):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)

    messages = {}
    columns = []
    seen = set()

    for key, msg in raw.items():
        if key.startswith("_"):
            continue
        try:
            can_id = int(key, 0)
        except ValueError:
            raise ConfigError(f"invalid CAN id '{key}'")

        msg_order = msg.get("byte_order", "little")
        signals = []
        for sig in msg.get("signals", []):
            name = sig.get("name")
            if not name:
                raise ConfigError(f"id {key}: signal without name")
            if name in seen:
                raise ConfigError(f"duplicate signal name '{name}'")
            seen.add(name)

            order = sig.get("byte_order", msg_order)
            if order not in ("little", "big"):
                raise ConfigError(f"{name}: byte_order must be 'little' or 'big'")

            start = int(sig["start_bit"])
            length = int(sig["length"])
            if not 1 <= length <= 64 or start < 0:
                raise ConfigError(f"{name}: invalid start_bit/length")
            is_float = bool(sig.get("float", False))
            if is_float and length not in FLOAT_FMT:
                raise ConfigError(f"{name}: float needs length 16, 32 or 64")

            signals.append({
                "name": name,
                "start": start,
                "length": length,
                "order": order,
                "signed": bool(sig.get("signed", False)),
                "float": is_float,
                "scale": float(sig.get("scale", 1.0)),
                "offset": float(sig.get("offset", 0.0)),
                "unit": sig.get("unit", ""),
            })
            columns.append(signals[-1])

        if can_id in messages:
            raise ConfigError(f"duplicate CAN id {key}")
        messages[can_id] = signals

    return messages, columns


def extract_raw(data, start, length, order):
    nbits = len(data) * 8
    if order == "little":
        if start + length > nbits:
            return None
        value = int.from_bytes(data, "little") >> start
    else:
        msb = (start // 8) * 8 + (7 - start % 8)
        lsb = msb + length - 1
        if lsb >= nbits:
            return None
        value = int.from_bytes(data, "big") >> (nbits - 1 - lsb)
    return value & ((1 << length) - 1)


def decode_signal(data, sig):
    raw = extract_raw(data, sig["start"], sig["length"], sig["order"])
    if raw is None:
        return None
    if sig["float"]:
        value = struct.unpack(FLOAT_FMT[sig["length"]],
                              raw.to_bytes(sig["length"] // 8, "little"))[0]
        return value * sig["scale"] + sig["offset"]
    if sig["signed"] and raw & (1 << (sig["length"] - 1)):
        raw -= 1 << sig["length"]
    value = raw * sig["scale"] + sig["offset"]
    return int(value) if value.is_integer() and sig["scale"].is_integer() else value


def parse_line(line):
    m = LINE_RE.match(line.strip())
    if not m:
        return None
    payload = m.group("payload")
    if payload.startswith("R"):
        return None
    if m.group("sep") == "##":
        payload = payload[1:]
    if len(payload) % 2:
        return None
    try:
        data = bytes.fromhex(payload)
    except ValueError:
        return None
    return m.group("ts"), m.group("iface"), int(m.group("id"), 16), data


class CsvSink:
    def __init__(self, path, columns, units, hold, flush):
        self.file = open(path, "w", newline="", encoding="utf-8")
        self.writer = csv.writer(self.file)
        self.index = {c["name"]: i + 1 for i, c in enumerate(columns)}
        self.hold = hold
        self.flush = flush
        self.last = [""] * (len(columns) + 1)
        self.writer.writerow(["timestamp"] + [
            f"{c['name']} [{c['unit']}]" if units and c["unit"] else c["name"]
            for c in columns
        ])

    def write(self, ts, iface, can_id, values, signals):
        row = list(self.last) if self.hold else [""] * len(self.last)
        row[0] = ts
        for name, value in values.items():
            row[self.index[name]] = value
        if self.hold:
            self.last = row
        self.writer.writerow(row)
        if self.flush:
            self.file.flush()

    def close(self):
        self.file.close()


class PrintSink:
    def __init__(self, units):
        self.units = units

    def write(self, ts, iface, can_id, values, signals):
        width = 8 if can_id > 0x7FF else 3
        fields = []
        for sig in signals:
            if sig["name"] in values:
                unit = f" {sig['unit']}" if self.units and sig["unit"] else ""
                fields.append(f"{sig['name']}={values[sig['name']]}{unit}")
        print(f"({ts}) {iface} {can_id:0{width}X}  " + "  ".join(fields), flush=True)

    def close(self):
        pass


class UdpSink:
    def __init__(self, target):
        host, _, port = target.rpartition(":")
        self.addr = (host or "127.0.0.1", int(port))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def write(self, ts, iface, can_id, values, signals):
        msg = {"timestamp": float(ts), **values}
        try:
            self.sock.sendto(json.dumps(msg).encode(), self.addr)
        except OSError:
            pass

    def close(self):
        self.sock.close()


def start_candump(ifaces):
    candump = shutil.which("candump")
    if not candump:
        sys.exit("candump not found (install can-utils)")
    cmd = [candump, "-L", *ifaces]
    if shutil.which("stdbuf"):
        cmd = ["stdbuf", "-oL", *cmd]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, bufsize=1,
                            errors="replace")


def main():
    ap = argparse.ArgumentParser(
        description="Decode candump frames into CSV, offline or live.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("\n", 2)[2],
    )
    ap.add_argument("log", nargs="?", help="candump -l log file, or '-' for stdin")
    ap.add_argument("--live", nargs="+", metavar="IFACE",
                    help="run 'candump -L IFACE...' (candump filter syntax allowed)")
    ap.add_argument("-c", "--config", type=Path, default=Path("signals.json"),
                    help="JSON message definition (default: signals.json)")
    ap.add_argument("-o", "--output", type=Path,
                    help="output CSV (default: <log>.csv offline, none when live)")
    ap.add_argument("-i", "--interface", help="only decode frames from this interface")
    ap.add_argument("--hold", action="store_true",
                    help="repeat the last known value instead of leaving empty cells")
    ap.add_argument("--units", action="store_true", help="show units in column names/output")
    ap.add_argument("--udp", metavar="[HOST:]PORT",
                    help="stream decoded values as JSON over UDP (e.g. PlotJuggler, port 9870)")
    ap.add_argument("-q", "--quiet", action="store_true",
                    help="do not print decoded frames when live/stdin")
    args = ap.parse_args()

    if bool(args.log) == bool(args.live):
        ap.error("give either a log file / '-' or --live IFACE")

    try:
        messages, columns = load_config(args.config)
    except (OSError, json.JSONDecodeError, ConfigError, KeyError, ValueError) as e:
        sys.exit(f"config error: {e}")

    offline = args.log not in (None, "-")
    proc = None
    if args.live:
        proc = start_candump(args.live)
        source = proc.stdout
    elif args.log == "-":
        source = sys.stdin
    else:
        source = open(args.log, encoding="utf-8", errors="replace")

    out_path = args.output or (Path(args.log).with_suffix(".csv") if offline else None)
    sinks = []
    if out_path:
        sinks.append(CsvSink(out_path, columns, args.units, args.hold, flush=not offline))
    if args.udp:
        sinks.append(UdpSink(args.udp))
    if not offline and not args.quiet:
        sinks.append(PrintSink(args.units))

    stats = {"decoded": 0, "unknown": 0, "invalid": 0}
    unknown_ids = set()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        for line in iter(source.readline, ""):
            if not line.strip():
                continue
            frame = parse_line(line)
            if frame is None:
                stats["invalid"] += 1
                continue
            ts, iface, can_id, data = frame
            if args.interface and iface != args.interface:
                continue
            signals = messages.get(can_id)
            if signals is None:
                stats["unknown"] += 1
                unknown_ids.add(can_id)
                continue

            values = {}
            for sig in signals:
                value = decode_signal(data, sig)
                if value is not None:
                    values[sig["name"]] = value
            for sink in sinks:
                sink.write(ts, iface, can_id, values, signals)
            stats["decoded"] += 1
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        if proc:
            proc.terminate()
            proc.wait()
        if offline:
            source.close()
        for sink in sinks:
            sink.close()

        target = f"{out_path}: " if out_path else ""
        print(f"\n{target}{stats['decoded']} frames decoded, "
              f"{stats['unknown']} unknown, {stats['invalid']} invalid lines", file=sys.stderr)
        if unknown_ids:
            ids = ", ".join(f"0x{i:X}" for i in sorted(unknown_ids))
            print(f"unknown ids: {ids}", file=sys.stderr)
        if proc and proc.returncode not in (0, -signal.SIGTERM, -signal.SIGINT):
            print(f"candump exited with code {proc.returncode}", file=sys.stderr)


if __name__ == "__main__":
    main()