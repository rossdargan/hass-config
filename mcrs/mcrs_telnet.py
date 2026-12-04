#!/usr/bin/env python3
"""Telnet bridge for an MCRS MeshCore repeater, for Home Assistant command_line / shell_command.

  mcrs_telnet.py --host 192.168.86.251 poll            -> JSON with wifi, status, neighbours, mqtt, radio, ota, identity
  mcrs_telnet.py --host 192.168.86.251 cmd <command>   -> JSON with the command's output (allow-listed commands only)

Only the standard library is used. A lock file makes sure only one telnet session runs at a time,
because the repeater's telnet server handles a single slow client at a time.
"""
import json
import os
import re
import socket
import sys
import tempfile
import time

PORT = 23
PROMPT = b"\n> "
CMD_TIMEOUT = 25.0
LOCK_WAIT = 40.0

POLL_COMMANDS = ["wifi status", "status", "neighbours", "mqtt status", "radio", "ota status", "identity"]

# Commands the shell_command service may run. Anything that leaks secrets or can lock the repeater out is excluded.
ALLOWED = {
    "wifi status", "status", "neighbours", "neighbors", "mqtt status", "radio", "ota status", "identity", "id",
    "ver", "version", "board", "clock", "region",
    "advert.zerohop", "advert", "discover.neighbours", "discover.neighbors",
    "mqtt restart", "reboot", "ota start", "ota stop",
}

IAC, DONT, DO, WONT, WILL = 255, 254, 253, 252, 251


class Lock:
    def __init__(self, host):
        self.path = os.path.join(tempfile.gettempdir(), "mcrs_telnet_%s.lock" % re.sub(r"[^0-9A-Za-z]", "_", host))
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "a+")
        try:
            import fcntl
        except ImportError:
            return self
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError("busy: another telnet session is still running")
                time.sleep(0.5)

    def __exit__(self, *exc):
        try:
            import fcntl
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        except ImportError:
            pass
        self.fh.close()


class Session:
    def __init__(self, host):
        self.sock = socket.create_connection((host, PORT), timeout=10)
        self.buf = b""

    def _recv(self, timeout):
        self.sock.settimeout(timeout)
        data = self.sock.recv(4096)
        if not data:
            raise ConnectionError("connection closed by repeater")
        out, reply, i = bytearray(), bytearray(), 0
        while i < len(data):
            b = data[i]
            if b == IAC and i + 2 < len(data) and data[i + 1] in (WILL, WONT, DO, DONT):
                cmd, opt = data[i + 1], data[i + 2]
                if cmd == WILL:
                    reply += bytes([IAC, DO if opt in (1, 3) else DONT, opt])
                elif cmd == DO:
                    reply += bytes([IAC, WILL if opt == 3 else WONT, opt])
                i += 3
                continue
            out.append(b)
            i += 1
        if reply:
            self.sock.sendall(bytes(reply))
        return bytes(out)

    def read_prompt(self, timeout):
        deadline = time.monotonic() + timeout
        while PROMPT not in self.buf.replace(b"\r", b""):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no prompt from repeater")
            self.buf += self._recv(left)
        text = self.buf.replace(b"\r", b"").decode("utf-8", "replace")
        self.buf = b""
        return text[: text.rfind("\n> ")] if "\n> " in text else text

    def run(self, command):
        self.sock.sendall(command.encode() + b"\r\n")
        text = self.read_prompt(CMD_TIMEOUT)
        lines = text.split("\n")
        if lines and lines[0].strip() == command:
            lines = lines[1:]
        return "\n".join(l.rstrip() for l in lines).strip()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def num(v):
    try:
        f = float(v)
        return int(f) if f.is_integer() and "." not in str(v) else f
    except (TypeError, ValueError):
        return v


def parse_wifi(t):
    m = re.search(r"Connected to (.+)", t)
    ip = re.search(r"IP:\s*([\d.]+)", t)
    sig = re.search(r"Signal:\s*(-?\d+)\s*dBm", t)
    return {"connected": bool(m), "ssid": m.group(1).strip() if m else None,
            "ip": ip.group(1) if ip else None, "rssi": int(sig.group(1)) if sig else None}


def parse_status(t):
    out = {}
    for line in t.split("\n"):
        if ":" not in line:
            continue
        k, v = [x.strip() for x in line.split(":", 1)]
        key = re.sub(r"[^a-z0-9]+", "_", k.lower()).strip("_")
        m = re.match(r"^(-?[\d.]+)\s*(ms|s|dBm|mV|%)?", v)
        if key == "duplicates":
            d = re.findall(r"(\d+)", v)
            if len(d) >= 3:
                out.update({"duplicates": int(d[0]), "duplicates_direct": int(d[1]), "duplicates_flood": int(d[2])})
            continue
        out[key] = num(m.group(1)) if m else v
    return out


def parse_neighbours(t):
    rows = []
    for m in re.finditer(r"Neighbour:\s*(.*)", t):
        row = dict(re.findall(r"(\w+)=(\S+)", m.group(1)))
        rows.append({k: num(v) if k != "hash" else v.lower() for k, v in row.items()})
    return rows


def parse_mqtt(t):
    return [{"broker": int(m.group(1)), "state": m.group(2).strip()} for m in re.finditer(r"MQTT (\d+):\s*(.+)", t)]


def parse_radio(t):
    d = dict(re.findall(r"([\w.]+)=(\S+)", t))
    return {"freq": num(d.get("freq")), "bw": num(d.get("bw")), "sf": num(d.get("sf")), "cr": d.get("cr"),
            "tx_power": num(re.sub(r"dBm$", "", d.get("tx_power", "")) or None),
            "dutycycle": num(re.sub(r"%$", "", d.get("dutycycle", "")) or None), "region_default": d.get("region.default")}


def parse_identity(t):
    d = {}
    for line in t.split("\n"):
        if ":" in line:
            k, v = [x.strip() for x in line.split(":", 1)]
            d[re.sub(r"[^a-z0-9]+", "_", k.lower()).strip("_")] = v
    return {"name": d.get("node_name"), "public_key": (d.get("identity_public_key") or "").lower() or None,
            "lat": num(d.get("identity_latitude")), "lon": num(d.get("identity_longitude"))}


PARSERS = {"wifi status": ("wifi", parse_wifi), "status": ("status", parse_status), "neighbours": ("neighbours", parse_neighbours),
           "mqtt status": ("mqtt", parse_mqtt), "radio": ("radio", parse_radio),
           "ota status": ("ota", lambda t: t.replace("OTA:", "").strip()), "identity": ("identity", parse_identity)}


def main(argv):
    host = None
    if "--host" in argv:
        i = argv.index("--host")
        host = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    if not host or not argv or argv[0] not in ("poll", "cmd"):
        print(json.dumps({"ok": False, "error": "usage: --host HOST poll | cmd <command>"}))
        return 2
    result = {"ok": False, "ts": int(time.time())}
    command = " ".join(argv[1:]).strip().lower()
    if argv[0] == "cmd" and command not in ALLOWED:
        result["error"] = "PermissionError: command not allowed: %s" % command
        print(json.dumps(result, separators=(",", ":")))
        return 0
    try:
        with Lock(host):
            s = Session(host)
            try:
                s.read_prompt(CMD_TIMEOUT)
                if argv[0] == "poll":
                    for c in POLL_COMMANDS:
                        key, parse = PARSERS[c]
                        try:
                            result[key] = parse(s.run(c))
                        except (socket.timeout, TimeoutError):
                            result.setdefault("partial", []).append(c)
                    result["ok"] = "wifi" in result or "status" in result
                else:
                    result["command"] = command
                    result["output"] = s.run(command)
                    result["ok"] = True
            finally:
                s.close()
    except Exception as e:  # report every failure as JSON so HA can show it
        result["error"] = "%s: %s" % (type(e).__name__, e)
    result["elapsed"] = round(time.time() - result["ts"], 1)
    print(json.dumps(result, separators=(",", ":")))
    # Always exit 0: command_line discards output on a non-zero exit, and "ok"/"error" carry the result.
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
