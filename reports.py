"""Read-only reports from one forwarder. Only opaque line IDs, the names given to lines and measurements enter here."""

import datetime
import secrets
from dataclasses import dataclass

VALID_FOR_MS = 10000
MAX_GAP = 5  # two-second samples, including up to one second to reach srtla_send
IDLE = "link.idle_connected"
UNAVAILABLE = "x_openstreambox.link.unavailable"
STALLED = "x_openstreambox.transport.no_progress"
INVALID = "x_openstreambox.transport.invalid_settings"


@dataclass(frozen=True)
class Line:
    up: bool
    bits: int
    acks: int


def timestamp(seconds):
    utc = datetime.datetime.fromtimestamp(seconds, datetime.UTC)
    return utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Reports:
    def __init__(self, source_id, mode, session_id="", moblink=False, input_protocol="rtmp"):
        self.source_id = source_id
        self.mode = mode
        self.session_id = session_id
        self.boot = secrets.token_hex(16)
        self.seq = 0
        self.live = None
        self.previous = {}
        self.last_sample = None
        self.baseline = None
        self.progress = None
        self.started = False
        self.connecting = {}
        self.quiet = {}
        self.findings = {}
        self.expiry = {}
        self.descriptor = self.describe(moblink, input_protocol)

    def describe(self, moblink, input_protocol):
        jobs = []
        if self.mode in ("srt", "srtla", "adapt"):
            protocol = "srt" if self.mode == "srt" else "srtla"
            ports = [
                {"port": "in", "dir": "in", "protocols": [input_protocol]},
                {"port": "out", "dir": "out", "protocols": [protocol]},
            ]
            jobs.append({"job": "forward", "ports": ports})
            if protocol == "srtla":
                jobs.append({"job": "bond", "ports": [{"port": "links", "dir": "in"}]})
                if moblink:
                    jobs.append({"job": "links.use", "api": "moblink"})
            if self.mode == "adapt":
                jobs.append({"job": "encode"})
        return {
            "format": "stream-components",
            "v": 0,
            "type": "descriptor",
            "component": self.source_id,
            "boot": self.boot,
            "version": 1,
            "kinds": ["relay"],
            "software": {"name": "stream-forwarder"},
            "jobs": jobs,
            "can": {"hide": []},
        }

    def forwarding(self, now, sent, lines):
        """True for recent progress, False for a measured pause, None without enough evidence.

        A positive first reading can predate this process. A missing scrape, reset or long
        gap breaks the measurement, including the continuous quiet interval on a backup line.
        """
        counters = {name: line.acks for name, line in lines.items() if line is not None}
        if self.mode == "srt":
            counters = {"sent": sent} if sent is not None else {}
        if self.last_sample is None or now - self.last_sample > MAX_GAP:
            self.previous = {}
            self.quiet.clear()
        self.last_sample = now
        deltas = [n - self.previous[k] for k, n in counters.items() if k in self.previous]
        self.previous = counters
        if any(d > 0 for d in deltas):
            self.started = True
            self.progress = now
        elif not deltas or any(d < 0 for d in deltas) or len(counters) < len(lines):
            self.baseline = now
            self.progress = None
        if self.progress is not None:
            return now - self.progress <= MAX_GAP
        return False if counters and now - self.baseline > MAX_GAP else None

    def registered(self, now, lines):
        """Allow registration time on new lines. A previously working line can fail immediately."""
        for name in self.connecting.keys() - lines.keys():
            del self.connecting[name]
            self.quiet.pop(name, None)
        result = {}
        for name, line in lines.items():
            if line and line.up:
                self.connecting[name] = float("-inf")
                result[name] = line
            elif line and now - self.connecting.setdefault(name, now) <= MAX_GAP:
                result[name] = None
            else:
                result[name] = line
        return result

    def link_finding(self, name, line, carrying, sending, now):
        """The v0 registry's link.idle_connected rule, with separate raise and clear rates."""
        if line is None or not line.up or sending is False or not carrying or line.bits > 1024:
            self.quiet.pop(name, None)
        else:
            self.quiet.setdefault(name, now)
        if line is None:
            return None
        if not line.up:
            return (UNAVAILABLE, "warning", "The line is unavailable for sending.", [])
        if sending is False or line.bits >= 2048:
            return None
        quiet = int(1000 * (now - self.quiet.get(name, now)))
        old = self.findings.get((IDLE, name))
        if quiet < 20000 and (not old or old["status"] == "cleared"):
            return None
        evidence = [
            {"key": "link.tx_rate", "value": line.bits, "unit": "bit/s"},
            {"key": "bond.carrying_links", "value": carrying, "unit": "count"},
        ]
        if name in self.quiet:
            evidence.append({"key": "link.quiet_ms", "value": quiet, "unit": "ms"})
        return (IDLE, "info", "This line is connected and carrying very little.", evidence)

    def checks(self, now, stamp, wrong, sending, lines, labels):
        checked, current, unknown = [], {}, set()

        def check(kind, name, known, problem=None):
            subject = {"kind": kind, "id": name}
            if name in labels:
                subject["label"] = labels[name]
            state = "finding" if problem else "fine" if known else "unknown"
            checked.append({"subject": subject, "state": state, "as_of": stamp if known else None})
            if not known:
                unknown.add(name)
            if problem:
                code, severity, summary, evidence = problem
                current[code, name] = {
                    "code": code,
                    "subject": subject,
                    "severity": severity,
                    "status": "active",
                    "confidence": "measured",
                    "summary": summary,
                    "evidence": evidence,
                    "as_of": stamp,
                }

        problem = None
        if wrong:
            problem = (INVALID, "critical", "A setting prevents forwarding.", [])
        elif self.mode != "off" and sending is False:
            severity = "warning" if self.started else "info"
            problem = (STALLED, severity, "No forwarding progress for over five seconds.", [])
        check("transport", "sender", sending is not None, problem)
        check("capture", "input", False)
        check("platform", "platform", False)
        carrying = sum(1 for line in lines.values() if line and line.up and line.bits > 1024)
        for name, line in list(lines.items())[: 64 - len(checked)]:
            check("link", name, line is not None, self.link_finding(name, line, carrying, sending, now))
        return checked, current, unknown

    def transitions(self, now, wall, stamp, current, unknown, still_live):
        # Keep recently resolved findings for reconnecting readers. Missing telemetry
        # can't prove recovery. A tunnel that left the bond is no longer being checked.
        for key, old in self.findings.items():
            if key in current:
                continue
            if old["status"] == "cleared":
                if now < self.expiry[key] and old["since"] > timestamp(wall - 300):
                    current[key] = old.copy()
            elif key[1] in unknown:
                current[key] = {**old, "status": "unknown"}
            else:
                current[key] = {**old, "status": "cleared", "as_of": stamp}
        for key, finding in current.items():
            old = self.findings.get(key)
            if old and old["status"] == finding["status"]:
                finding["since"] = min(old["since"], stamp)
            else:
                finding["since"] = stamp
            finding["as_of"] = min(finding["as_of"], stamp)
            finding["still_live"] = still_live
        self.findings = dict(list(current.items())[:64])
        self.expiry = {k: self.expiry.get(k, now + 300) for k, f in self.findings.items() if f["status"] == "cleared"}
        return list(self.findings.values())

    def status(self, now, wall, wrong, sent, lines, labels=None):
        """One stream-status v0 snapshot. Timeouts use monotonic time, timestamps use UTC."""
        stamp = timestamp(wall)
        stopped = wrong or self.mode == "off"
        sending = self.forwarding(now, sent, lines) if not stopped else False
        # The SRT byte count stops at ffmpeg. Only SRTLA reports receipt of data packets.
        confirmed = sending and self.mode in ("srtla", "adapt")
        live = "not_live" if stopped else "live" if confirmed else "unknown"
        if not self.live or self.live["state"] != live or (self.live["since"] or "") > stamp:
            self.live = {"state": live, "since": stamp if live != "unknown" else None}
        still_live = {"not_live": False, "live": True, "unknown": None}[live]
        checked, current, unknown = self.checks(now, stamp, wrong, sending, lines, labels or {})
        snapshot = {
            "format": "stream-status",
            "v": 0,
            "generated": stamp,
            "valid_for_ms": VALID_FOR_MS,
            "source": {"id": self.source_id, "boot": self.boot, "seq": self.seq, "software": "stream-forwarder"},
            "live": self.live,
            "checked": checked,
            "findings": self.transitions(now, wall, stamp, current, unknown, still_live),
        }
        if self.session_id:
            snapshot["session_id"] = self.session_id
        self.seq += 1
        return snapshot, sending

    def documents(self, now, wall, wrong, sent, lines, labels=None):
        """labels: the name of each line ID that has one"""
        lines = self.registered(now, lines)
        status, sending = self.status(now, wall, wrong, sent, lines, labels)
        ports, routes = [], []
        if self.descriptor["jobs"]:
            out = "up" if sending else "down" if sending is False else "unknown"
            ports = [{"port": "in", "state": "up" if sending else "unknown"}, {"port": "out", "state": out}]
            if self.mode in ("srtla", "adapt"):
                up = any(line and line.up for line in lines.values())
                known = lines and all(line is not None for line in lines.values())
                ports.append({"port": "links", "state": "up" if up else "down" if known else "unknown"})
            if sending:
                input_port = {"component": self.source_id, "port": "in"}
                output_port = {"component": self.source_id, "port": "out"}
                routes = [
                    {
                        "route": "input",
                        "from": {"passive": "in#1"},
                        "to": input_port,
                        "carries": "media",
                        "state": "active",
                    },
                    {
                        "route": "output",
                        "from": output_port,
                        "to": {"endpoint": "receiver"},
                        "carries": "media",
                        "state": "active",
                    },
                ]
        state = {
            "format": "stream-components",
            "v": 0,
            "type": "state",
            "component": self.source_id,
            "boot": self.boot,
            "version": status["source"]["seq"],
            "valid_for_ms": VALID_FOR_MS,
            "ports": ports,
            "routes": routes,
            "status": status,
        }
        return {"status.json": status, "descriptor.json": self.descriptor, "state.json": state}
