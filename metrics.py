#!/usr/bin/python3
"""Tells Prometheus on METRICS_PORT what this stream is doing, in every mode.

Lines get a name here. Addresses, stream IDs and passphrases are never passed on.
The same text is in /run/forwarder/metrics.
"""

import http.client
import http.server
import itertools
import os
import re
import socketserver
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

RUN = Path("/run/forwarder")
MODE = os.environ.get("MODE", "")
if MODE not in ("off", "srt", "srtla", "adapt"):
    MODE = "invalid"
METRICS_PORT = int(os.environ["METRICS_PORT"])
SRTLA_PORT = int(os.environ["LOCAL_PORT"])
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
    connection = http.client.HTTPConnection("127.0.0.1", SRTLA_PORT, timeout=1)
    try:
        connection.request("GET", "/metrics")
        text = connection.getresponse().read().decode(errors="replace")
    except (OSError, http.client.HTTPException):
        return found
    finally:
        connection.close()
    for metric, address, value in re.findall(r'^srtla_send_link_(\w+)\{[^}]*ip="([^"]+)"[^}]*\} (\S+)', text, re.M):
        found[address][metric] = float(value)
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
        # Keep each Moblink tunnel's label stable while that tunnel exists so removing an earlier duplicate
        # doesn't move another tunnel's traffic onto the departed relay's label in Grafana.
        self.relay_names = {}

    def lines(self):
        """(address, name) of every line: first the fixed ones, then the Moblink relays, which bring their own names."""
        names = itertools.chain(["main", "second"], (f"line {n}" for n in itertools.count(3)))
        # names never ends
        pairs = zip(read("fixed").splitlines(), names, strict=False)
        fixed = [(line.split()[0], name) for line, name in pairs if line.split()]
        used = {name for _, name in fixed}

        relays = re.findall(r"^(\S+) (mob\d+-(.*))", read("relays"), re.M)
        active = {(address, iface) for address, iface, _ in relays}
        self.relay_names = {key: label for key, label in self.relay_names.items() if key in active}
        used.update(self.relay_names.values())

        result = list(fixed)
        for address, iface, raw_name in relays:
            key = (address, iface)
            label = self.relay_names.get(key)
            if label is None:
                base = re.sub(r"[^\w .-]", "-", raw_name, flags=re.A) or iface
                label = base
                for n in itertools.count(2):
                    if label not in used:
                        break
                    label = f"{base} {n}"
                self.relay_names[key] = label
                used.add(label)
            result.append((address, label))
        return result

    def count(self, now, counter):
        if counter > self.counter:
            self.grew = now
        self.counter = counter

    def bonded(self, now):
        """Bitrate and samples of srtla and adapt."""
        bitrate, samples = 0, []
        answer = links()
        for address, name in self.lines():
            link = answer.get(address, {})
            bits = 8 * link.get("bitrate_bytes_per_second", 0)
            bitrate += bits
            self.totals.add(address, link)
            # A silent line is gated after about a second, but only counts as down after 15.
            up = bool(link.get("up")) and not link.get("stall_gated")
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
        sent = read_number("sent") or 0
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


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 5
    text = ""

    def do_GET(self):
        body = Handler.text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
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
    stream, server = Stream(), None
    while True:
        Handler.text = stream.page()
        (RUN / "metrics.new").write_text(Handler.text, encoding="utf-8")
        (RUN / "metrics.new").replace(RUN / "metrics")
        if not server:
            # The port can be taken for a moment after a restart. The stream itself doesn't need it.
            try:
                server = Server(("", METRICS_PORT), Handler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
            except OSError:
                pass
        time.sleep(2)


main()
