#!/usr/bin/python3
"""Tells Prometheus on METRICS_PORT what this stream is doing, in every mode.

Lines get a name here. Addresses, stream IDs and passphrases are never passed on.
The same text is in /run/forwarder/metrics. Optional JSON reports share this sample.
"""

import hmac
import http.client
import http.server
import itertools
import json
import math
import os
import re
import socketserver
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from reports import VALID_FOR_MS, Line, Reports

RUN = Path("/run/forwarder")
MODE = os.environ.get("MODE", "")
if MODE not in ("off", "srt", "srtla", "adapt"):
    MODE = "invalid"


def port(name, default):
    """The port, or None if the setting can't be one. forward.sh says so, and the state is still in the file."""
    value = os.environ.get(name) or default
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,4}", value) and int(value) <= 65535 else None


METRICS_PORT = port("METRICS_PORT", "9099")
SRTLA_PORT = port("LOCAL_PORT", "6000")
OFF, NOT_SENDING, SENDING, WRONG_SETTING = range(4)

HELP = {
    "mode": "Mode of this stream",
    "state": "0 off, 1 not sending, 2 sending, 3 wrong setting",
    "state_since_timestamp_seconds": "Unix time of the last change of state",
    "bits_per_second": "What is sent, over all lines",
    "encoder_bits_per_second": "Video bitrate that adapt asks its encoder for",
    "packets_total": "Packets sent, over all lines",
    "repeated_packets_total": "Packets the receiver asked for again",
    "line_up": "1 if the receiver answers on this line",
    "line_bits_per_second": "What is sent over this line",
    "line_rtt_seconds": "Round trip to the receiver on this line",
}


def valid_name(name):
    """What forward.sh lets through as the name of a further line."""
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{1,32}", name)) and re.search("[A-Za-z]", name) is not None


def read(name):
    try:
        return (RUN / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def read_number(name):
    """None if there is no number in the file, also while it is being written."""
    match = re.fullmatch(r"([0-9]+)\n?", read(name))
    return int(match[1]) if match else None


def links():
    """What srtla_send reports, as {address: {metric: value}}."""
    found: defaultdict[str, dict[str, float]] = defaultdict(dict)
    if not SRTLA_PORT:
        return found
    connection = http.client.HTTPConnection("127.0.0.1", SRTLA_PORT, timeout=1)
    try:
        connection.request("GET", "/metrics")
        response = connection.getresponse()
        if response.status != 200:
            return found
        text = response.read().decode(errors="replace")
    except (OSError, http.client.HTTPException):
        return found
    finally:
        connection.close()
    for metric, address, value in re.findall(r'^srtla_send_link_(\w+)\{[^}]*ip="([^"]+)"[^}]*\} (\S+)', text, re.M):
        try:
            number = float(value)
        except ValueError:
            continue
        if math.isfinite(number) and number >= 0:
            found[address][metric] = number
    return found


class Totals:
    """Totals over lines that come and go. Each line starts at 0 again when it returns.

    Without an answer from srtla_send the last values stay, or the next answer would count everything once more.
    """

    def __init__(self):
        self.total = defaultdict(int)
        self.last = {}

    def add(self, address, link):
        for metric in ("data_packets_queued_total", "nak_total", "srtla_ack_entries_total"):
            if metric in link:
                before = self.last.get((address, metric), 0)
                value = link[metric]
                self.total[metric] += value - before if value >= before else value
                self.last[address, metric] = value


class Stream:
    def __init__(self):
        self.state, self.since = None, 0
        # What the receiver confirmed or ffmpeg sent, and when that last grew
        self.counter, self.grew = 0, float("-inf")
        self.totals = Totals()
        self.history: deque[tuple[float, int]] = deque()
        self.sent = None
        self.observed = {}
        self.labels = {}
        # Keep each Moblink tunnel's label stable while that tunnel exists so removing an earlier duplicate
        # doesn't move another tunnel's traffic onto the departed relay's label in Grafana.
        self.relays = {}
        self.relay_number = itertools.count(1)

    def lines(self):
        """Address, Prometheus label, anonymous report ID and name or None of each line.

        The report ID stays the position of a fixed line, so its history keeps its key when it gets a name.
        """
        defaults = itertools.chain(["main", "second"], (f"line {n}" for n in itertools.count(3)))
        # defaults never ends
        pairs = zip(read("fixed").splitlines(), defaults, strict=False)
        fixed = [(line.split()[0], default) for line, default in pairs if line.split()]
        given = read("names").splitlines()
        taken = {"main", "second"}
        result = []
        for n, (address, default) in enumerate(fixed):
            name = given[n] if n < len(given) else ""
            # forward.sh only writes names that pass. Anything else here can't become a label.
            if n == 0 or not valid_name(name) or name.lower() in taken:
                name = ""
            else:
                taken.add(name.lower())
            result.append((address, name or default, default.replace(" ", "-"), name or None))
        # Further lines whose address someone else had at the start. srtla_send doesn't know them, so they stay down.
        for line in read("skipped").splitlines():
            if not line.split():
                continue
            address, _, name = line.partition(" ")
            default = next(defaults)
            if not valid_name(name) or name.lower() in taken:
                name = ""
            else:
                taken.add(name.lower())
            result.append((address, name or default, default.replace(" ", "-"), name or None))
        used = {label for _, label, _, _ in result}

        relays = re.findall(r"^(\S+) (mob\d+-(.*))", read("relays"), re.M)
        active = {(address, iface) for address, iface, _ in relays}
        self.relays = {key: names for key, names in self.relays.items() if key in active}
        used.update(label for label, _ in self.relays.values())

        for address, iface, raw_name in relays:
            key = (address, iface)
            if key not in self.relays:
                base = re.sub(r"[^\w .-]", "-", raw_name, flags=re.A) or iface
                label = base
                for n in itertools.count(2):
                    if label not in used:
                        break
                    label = f"{base} {n}"
                self.relays[key] = label, f"relay-{next(self.relay_number)}"
                used.add(label)
            label, line_id = self.relays[key]
            result.append((address, label, line_id, None))
        return result

    def count(self, now, counter):
        if counter > self.counter:
            self.grew = now
        self.counter = counter

    def bonded(self, now):
        """Bitrate and samples of srtla and adapt."""
        bitrate, samples = 0, []
        answer = links()
        self.observed = {}
        self.labels = {}
        skipped = {line.split()[0] for line in read("skipped").splitlines() if line.split()}
        for address, name, line_id, label in self.lines():
            if label:
                self.labels[line_id] = label
            link = answer.get(address, {})
            # srtla_send keeps the last bitrate of a line it lost.
            bits = 8 * link.get("bitrate_bytes_per_second", 0) if link.get("up") else 0
            bitrate += bits
            self.totals.add(address, link)
            # A silent line is gated after about a second, but only counts as down after 15.
            up = bool(link.get("up")) and not link.get("stall_gated")
            # Prometheus historically reports zero for missing series. The JSON reports
            # distinguish no evidence from a link that actually reported zero.
            required = ("up", "stall_gated", "bitrate_bytes_per_second", "srtla_ack_entries_total")
            if all(key in link for key in required):
                self.observed[line_id] = Line(up, int(bits), int(link["srtla_ack_entries_total"]))
            elif address in skipped:
                # srtla_send never says anything about it, but it surely carries nothing.
                self.observed[line_id] = Line(False, 0, 0)
            else:
                self.observed[line_id] = None
            samples += [("line_up", int(up), name), ("line_bits_per_second", bits, name)]
            if up:
                samples.append(("line_rtt_seconds", link.get("rtt_ms", 0) / 1000, name))
        # Not per line: what the second line carries arrives a little later, so the receiver asks for most of it again.
        total = self.totals.total
        if total:
            samples += [
                ("packets_total", total["data_packets_queued_total"], None),
                ("repeated_packets_total", total["nak_total"], None),
            ]
        # The receiver confirms what arrives, so this also notices when nothing gets through.
        self.count(now, total.get("srtla_ack_entries_total", 0))
        return bitrate, samples

    def single(self, now):
        """Bitrate and samples of srt. ffmpeg only knows how much it handed to SRT, and stops without an answer."""
        self.sent = read_number("sent")
        sent = self.sent or 0
        if sent < self.counter:
            self.history.clear()
        self.count(now, sent)
        self.history.append((now, sent))
        while now - self.history[0][0] > 10:
            self.history.popleft()
        start, sent_before = self.history[0]
        bitrate = 8 * (sent - sent_before) / (now - start) if now > start else 0
        return bitrate, [("line_up", 1, "main"), ("line_bits_per_second", bitrate, "main")]

    def samples(self):
        """(metric, value, name of the line or None) of everything there is to say now."""
        now = time.monotonic()
        bitrate, of_lines = 0, []
        if MODE in ("srtla", "adapt"):
            bitrate, of_lines = self.bonded(now)
        elif MODE == "srt":
            bitrate, of_lines = self.single(now)

        if MODE == "off":
            state = OFF
        elif (RUN / "wrong").exists():
            state = WRONG_SETTING
        else:
            state = SENDING if now - self.grew <= 5 else NOT_SENDING
        if state != self.state:
            self.state, self.since = state, int(time.time())

        yield "state", state, None
        yield "state_since_timestamp_seconds", self.since, None
        if state not in (SENDING, NOT_SENDING):
            return
        yield "bits_per_second", bitrate if state == SENDING else 0, None
        if MODE == "adapt" and state == SENDING and (encoder := read_number("encoder")) is not None:
            yield "encoder_bits_per_second", encoder, None
        # Without an answer from the receiver, srt can't tell whether the line or the source is the reason.
        if MODE != "srt" or state == SENDING:
            yield from of_lines

    def page(self):
        metrics = defaultdict(list, mode=[f'{{mode="{MODE}"}} 1'])
        for metric, value, line in self.samples():
            shown = int(value) if metric.endswith("bits_per_second") else value
            label = f'{{line="{line}"}}' if line is not None else ""
            metrics[metric].append(f"{label} {shown:.15g}")
        text = ""
        for metric, values in sorted(metrics.items()):
            name = f"stream_forwarder_{metric}"
            text += f"# HELP {name} {HELP[metric]}\n"
            text += f"# TYPE {name} {'counter' if metric.endswith('_total') else 'gauge'}\n"
            text += "".join(f"{name}{value}\n" for value in values)
        return text


REPORT_PATHS = {"/status.json": "status.json", "/sc": "descriptor.json", "/sc/state": "state.json"}


def report_settings():
    source = os.environ.get("STREAM_STATUS_ID", "")
    session = os.environ.get("STREAM_SESSION_ID", "")
    token = os.environ.get("STREAM_STATUS_TOKEN", "")
    if not (source or session or token):
        return None, None
    if not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", source):
        raise ValueError("STREAM_STATUS_ID needs 4 to 64 letters, digits, underscores or hyphens")
    if session and not re.fullmatch(r"[a-f0-9]{32}", session):
        raise ValueError("STREAM_SESSION_ID needs 32 lowercase hex digits")
    if token and not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ValueError("STREAM_STATUS_TOKEN needs 64 lowercase hex digits")
    protocol = "rtmps" if os.environ.get("SOURCE_URL", "").startswith("rtmps://") else "rtmp"
    reports = Reports(source, MODE, session, os.environ.get("MOBLINK") == "on", protocol)
    if token:
        reports.descriptor["endpoints"] = [
            {"api": "stream-status", "path": "/status.json"},
            {"api": "stream-components", "path": "/sc"},
            {"api": "stream-components.state", "path": "/sc/state"},
        ]
    return reports, token


def publish(reports, stream):
    now = time.monotonic()
    wrong = stream.state == WRONG_SETTING
    documents = reports.documents(now, time.time(), wrong, stream.sent, stream.observed, stream.labels)
    pages = {name: (json.dumps(doc, separators=(",", ":")) + "\n").encode() for name, doc in documents.items()}
    Handler.reports = now, pages
    folder = RUN / "status"
    folder.mkdir(mode=0o700, exist_ok=True)
    for name, page in pages.items():
        tmp = folder / (name + ".new")
        tmp.write_bytes(page)
        tmp.replace(folder / name)


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 5
    text = ""
    token: str | None = None
    reports: tuple[float, dict[str, bytes]] | None = None

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path in ("/", "/metrics"):
            return self.reply(200, "text/plain; version=0.0.4", Handler.text.encode())
        if path not in REPORT_PATHS or not Handler.token:
            return self.reply(404)
        auth = self.headers.get("Authorization", "").encode("latin-1")
        if not hmac.compare_digest(auth, b"Bearer " + Handler.token.encode()):
            return self.reply(401)
        reports = Handler.reports
        if not reports or time.monotonic() - reports[0] >= VALID_FOR_MS / 1000:
            return self.reply(503)
        self.reply(200, "application/json", reports[1][REPORT_PATHS[path]])

    def reply(self, status, content_type="text/plain", body=b""):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, *_):
        """Someone hung up early, which is nothing to log."""


def main():
    check = sys.argv[1:] == ["check"]
    try:
        reports, Handler.token = report_settings()
    except ValueError as error:
        print(f"JSON reports disabled: {error}", file=sys.stderr)
        if check:
            return 1
        reports = None
    if check:
        return 0
    stream, server = Stream(), None
    write_failed = file_failed = False
    while True:
        Handler.text = stream.page()
        # Starting again would count from 0 again, so go on without the file.
        try:
            (RUN / "metrics.new").write_text(Handler.text, encoding="utf-8")
            (RUN / "metrics.new").replace(RUN / "metrics")
        except OSError as error:
            if not file_failed:
                print(f"Could not write the metrics file: {error.strerror}", file=sys.stderr)
            file_failed = True
        else:
            file_failed = False
        if reports:
            try:
                publish(reports, stream)
                write_failed = False
            except OSError:
                if not write_failed:
                    print("Could not write JSON reports", file=sys.stderr)
                write_failed = True
        if not server and METRICS_PORT:
            # The port can be taken for a moment after a restart. The stream itself doesn't need it.
            try:
                server = Server(("", METRICS_PORT), Handler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
            except OSError:
                pass
        time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
