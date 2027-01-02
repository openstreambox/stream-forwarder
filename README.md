# Stream forwarder

Reads one RTMP stream, for example from OBS over a media server like MediaMTX, and sends it on to an SRT or SRTLA
receiver over all lines at once. A stream keeps running when one line stalls, as long as the others have room for it. A
line is the usual internet connection, any further connection of the host, and the modem of every
[Moblink](https://github.com/datagutt/moblink-rust) relay on the LAN.

The forwarder reads the media server like any other viewer. If it stops, the connection from OBS carries on. One
container sends one stream.

| `MODE` | What it does |
|---|---|
| `off` | Nothing |
| `srt` | Sends to `SRT_URL` over the main line only, without re-encoding. Covers outages of up to about 2 seconds, but not a full line |
| `srtla` | Sends to `SRTLA_URL` over all lines at once, without re-encoding |
| `adapt` | Like `srtla`, but encodes the video again and lowers the bitrate while the lines are too weak for it |

## Start

The image is published as `ghcr.io/openstreambox/stream-forwarder`, for amd64 only. Every version has a dated tag,
and the release of the same name in this repository has its source. `docker-compose.yml` builds the image here instead,
from the same files.

```bash
cp example.env .env && chmod 600 .env    # then enter the addresses
docker compose up -d --build
docker compose logs -f                   # one line per change
curl -s http://127.0.0.1:9099/metrics    # mode, state, bitrate and every line, for Prometheus
```

The stream needs H.264 video and AAC sound. The container runs without root, without capabilities and with a read-only
file system. It only needs a small tmpfs at `/run/forwarder`.

A test picture checks the whole chain without OBS. It publishes to the same path, so stop the stream in OBS first:

```bash
docker compose run --rm test
```

## Settings

All settings are environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `STREAM` | required | Name of the stream, for messages and relays |
| `MODE` | required | See above |
| `SOURCE_URL` | required | `rtmp://host:port/path`, with `?user=…&pass=…` if the media server asks for a login |
| `SRT_URL` | | `srt://host:port?streamid=…&passphrase=…`, for `srt` |
| `SRTLA_URL` | | `srtla://host:port?streamid=…&passphrase=…`, for `srtla` and `adapt` |
| `ADDITIONAL_ADDRESSES` | `none` | One entry for each further line, separated by commas: `address [name] [weight]`, see [Further lines](#further-lines) |
| `LATENCY_MS` | `2000` | SRT latency in whole milliseconds, up to 120000. Longer outages are covered, with more delay |
| `ADAPT_LATENCY_MS` | `LATENCY_MS` | The same, only for `adapt`, from 100 to 10000 |
| `SOURCE_TIMEOUT_MS` | `5000` | Not for `adapt`: how long the source can be silent, from 1000 to 60000, see below |
| `MAX_KBPS`, `MIN_KBPS` | `6000`, `1500` | Only for `adapt`: highest and lowest video bitrate, from 300 to 30000 |
| `FPS`, `PRESET` | `60`, `superfast` | Only for `adapt`: whole frames per second and x264 preset |
| `LOCAL_PORT` | `6000` | Port inside the host, different for every stream in the same network |
| `METRICS_PORT` | `9099` | Port of the metrics, different for every stream in the same network |
| `STREAM_STATUS_ID` | | Random, persistent ID for this forwarder. Enables [IRL Commons reports](#irl-commons-reports) |
| `STREAM_SESSION_ID` | | Optional show ID from stream-session, 32 lowercase hex digits |
| `STREAM_STATUS_TOKEN` | | Optional read token for the JSON endpoints, 64 lowercase hex digits |
| `MOBLINK` | `off` | `on` takes in Moblink relays, see below |
| `MOBLINK_PASSWORD`, `LAN_GATEWAY` | | Only with `MOBLINK=on` |
| `MOBLINK_PORT`, `MOBLINK_WEIGHT` | `7777`, `1` | Only with `MOBLINK=on`. `MOBLINK_WEIGHT` is the weight of every relay |

If a forwarding setting is invalid, the forwarder sends nothing. The log names the mode, the addresses and the further
lines with the stream name in front. For example, `main_srtla_url` is the `SRTLA_URL` of the stream `main`. The other
settings have the names in the table. The value itself is never printed.
Check the settings without starting the stream with this command.

```bash
docker compose run --rm forwarder check
```

A latency or a `mode` in an address is ignored: `LATENCY_MS` decides, and the stream always calls the receiver. A
passphrase has 10 to 79 characters, can't contain `+`, `%` or `&` and can't start or end with a space. If `pbkeylen` is
set, it has to be in bytes (`0`, `16`, `24` or `32`). A stream ID has at most 512 characters. `passphrase`, `pbkeylen`
and `streamid` are written in lowercase. No address can contain a line break.

When the source goes silent without closing its connection, the session at the receiver ends after about twice
`SOURCE_TIMEOUT_MS`, so after 10 s by default. Shorten it only when a fallback is behind the forwarder: at `1000`, a
stall of 2 s can already end the session.

If the receiver stops answering and its name leads to a new address, the stream starts again there by itself.

In `srtla`, `stream_forwarder_suspected_stall` reports whether media still enters `ffmpeg` while at least one line is up
and neither queued packets nor receiver acknowledgements advance on any line for 20 seconds: `0` means no stall, `1`
means a suspected stall (with `stream_forwarder_suspected_stall_since_timestamp_seconds` giving when it began), and `-1`
means unknown because data is missing, old, incomplete or interrupted. After such a gap or a restart of the metrics it
stays `-1` until something is delivered again, so a stall that is still going on then no longer shows as `1`. The
forwarder only reports this; it never stops, signals or restarts the stream. To recover a stuck session by hand, restart
only the sending `ffmpeg` process (for example `docker compose exec -T forwarder pkill -x ffmpeg`), so `srtla_send`
stays up and `forward.sh` starts a fresh sender. In `srt`, `ffmpeg` only counts local output bytes, so
`stream_forwarder_state` can stay `2` (`sending`) while the receiver has stopped reading.

## IRL Commons reports

Set `STREAM_STATUS_ID` in `.env` to the output of `openssl rand -hex 16` once per forwarder. Keep it across restarts.
It can contain 4 to 64 ASCII letters, digits, underscores or hyphens. Keep stream keys, names and device IDs out of it.
If several devices report on the same show, they can share a [stream-session](https://github.com/irl-commons/stream-session)
ID in `STREAM_SESSION_ID`. Leave it blank between shows.

```bash
docker compose up -d --build
docker compose exec -T forwarder cat /run/forwarder/status/status.json
```

The same sample that feeds Prometheus updates three files in `/run/forwarder/status/` about every two seconds.

| File | Optional GET | Contents |
|---|---|---|
| `status.json` | `/status.json` | [stream-status v0](https://github.com/irl-commons/stream-status) snapshot with findings and checks |
| `descriptor.json` | `/sc` | Jobs, input and output protocols, and available report endpoints |
| `state.json` | `/sc/state` | Port states, active routes and the complete status snapshot from that sample |

The last two files are an **experimental stream-components** interface. A route describes activity observed here.
The source and receiver have anonymous placeholders. There is no LAN announcement, pairing or remote control.

**Reading the result.** In `srtla` and `adapt`, `live` means SRTLA data acknowledgements advanced in the last
five seconds. In `srt`, ffmpeg can show local progress only. The output port can be up while delivery stays
`unknown`. Turning the forwarder off or rejecting its settings gives `not_live`. The forwarder cannot verify the
camera picture or the platform. Missing measurements stay `unknown`.

- `link.idle_connected` is informational. A connected line has carried at most 1024 bit/s for 20 seconds while
  another carries more. A backup can do that by design. The finding clears when the line reaches 2048 bit/s,
  when it leaves the bond or when the stream stops.
- `x_openstreambox.link.unavailable` means the line is down or temporarily excluded from sending.
- `x_openstreambox.transport.no_progress` means a measured pause of over five seconds. The finding is informational
  while the forwarder waits for the first stream. After forwarding begins, it's a warning.
- `x_openstreambox.transport.invalid_settings` means a forwarding setting prevents startup.

Each snapshot replaces the previous one. Within a `source.boot`, accept only increasing `source.seq` values.
A repeat read of the same sample does not refresh it. Treat it as unknown after `valid_for_ms` (10 seconds)
without a new sample. Cleared findings normally stay for five minutes. JSON identifies fixed lines as `main`, `second`,
`line-3`, `line-4` and so on. Relays get numbered IDs. A line with a name from `ADDITIONAL_ADDRESSES` carries it as
`label`. URLs, relay names and addresses stay out of the reports.

**HTTP is optional.** With only `STREAM_STATUS_ID` set, the reports stay in the container. To enable the three GETs
on `METRICS_PORT`, set `STREAM_STATUS_TOKEN` in `.env` to the output of `openssl rand -hex 32` and recreate the
container. The port serves plain HTTP on all interfaces. Keep it private and use a TLS proxy for remote access.
`/metrics` remains unauthenticated. With the token in the reader's environment, send it in a header.

```bash
printf 'Authorization: Bearer %s\n' "$STREAM_STATUS_TOKEN" | curl -fsS -H @- http://127.0.0.1:9099/sc/state
```

Invalid report settings fail `forwarder check`. At runtime they disable reports and leave forwarding and
Prometheus running. The JSON endpoints return 404 when disabled, 401 without a valid token and 503 on stale data.

## Further lines

The network has to send traffic from each address in `ADDITIONAL_ADDRESSES` out over its own line. These lines carry
about 1 % of the stream until the main line has trouble, then up to all of it, and parts of it more than once. In
`srtla` a line that has to stand in alone therefore needs more upload than the bitrate of the stream: about twice as
much with a latency of 2000, about 1.25 times with 3000.

Each entry is an address, optionally followed by a name and a weight:

```bash
ADDITIONAL_ADDRESSES=192.0.2.10 cell-a 3, 192.0.2.11 cell-b, 192.0.2.12
```

The name shows up in the log, as the `line` label in Prometheus and in the reports. It has 1 to 32 letters, digits,
dots, underscores or hyphens, at least one of them a letter, and every name is used once. `main` and `second` are
taken. Name the kind of uplink, like `cell-a` or `fiber`, and keep addresses and account names out of it. A line
without a name is called `second`, `line 3` and so on, by its place in the list.

The weight is a whole number from 1 to 10, 1 if it's missing. The main line always has 10. In `srtla` and `adapt`
srtla_send prefers lines with a higher weight while their window is large, and ignores the weight once a line
struggles. The forwarder prints every line with its name, address and weight when it starts.

A new address also starts a new entry, so lists that only use spaces between addresses keep working. An address that
is listed twice or is the one of the main line is used once. If one entry isn't an IPv4 address or has a wrong name or
weight, nothing is sent and the log names the entry. The forwarder works over IPv4 only: the receiver needs an IPv4
address (an A record, or an IPv4 address in the URL), and the extra lines are IPv4 addresses on the LAN.
`SECOND_ADDRESS`, the old name for a single further line, still works while `ADDITIONAL_ADDRESSES` is empty.

In `srtla` and `adapt` without Moblink, a line can get its address after the forwarder has started, and the main line can
get another one, as with DHCP. The forwarder looks every 10 seconds and takes it up without stopping the other lines.

That has one limit. If the main line's address goes away and a check finds that the route to the receiver now selects
another address of the computer that isn't listed, the main line moves there. It then stays there, even when its first
address comes back. With no route to the receiver, the list stays on the old address. If nothing arrives over the new
address, restart the forwarder at a quiet moment. That brings back the first address only if the route selects it again.
To avoid the move, list the second address in `ADDITIONAL_ADDRESSES`: it then carries a part of the stream all the time,
and the running forwarder doesn't move the main line to it.

## When the lines are weaker than the stream

In `adapt` [belacoder](https://github.com/BELABOX/belacoder) encodes the video again with x264, goes down to `MIN_KBPS`
when the lines fill up and climbs back to `MAX_KBPS` afterwards. A 1080p60 stream costs about 1.5 cores of a desktop CPU
all the time, about 0.7 seconds more delay and a little picture quality. The sound goes through unchanged.

`MIN_KBPS` has to fit through the weakest line: below it the picture breaks up instead of getting coarser. A lower value
survives a thinner line, but looks very coarse and takes longer to climb back.

## Modems of other devices (Moblink)

Phones and boxes on the LAN can lend their mobile connection to the stream with a Moblink relay. Each one becomes another
line in `srtla` and `adapt` while it is there. For this the container gets its own address on the LAN and its own network
inside the host. In there it runs as root with `NET_ADMIN`, to set up one tunnel per relay. The host's own routing stays
as it is.

```bash
docker compose -f docker-compose.yml -f moblink.yml up -d --build
```

Relays connect to `ws://<LAN_ADDRESS>:7777`. Keep that port on the LAN, the control connection is not encrypted. The
container needs its interfaces to be named `eth0` (LAN) and `eth1` (bridge to the host), as in `moblink.yml`.

## Lending lines to a stream elsewhere

The same image can also lend this computer's internet lines as Moblink relays to a stream that runs elsewhere, for
example on a phone. This role runs in its own container (`lend.yml`) with its own local image tag
(`stream-forwarder:lend-local`), without root, without capabilities, with a read-only file system and without touching
a running forwarder.

```bash
docker compose -f lend.yml up -d --build lend
# Or alongside a running forwarder without recreating it:
docker compose -f docker-compose.yml -f lend.yml up -d --no-deps --build lend
```

Check the lending settings and host routing fallbacks without starting any relay:

```bash
docker compose -f lend.yml run --rm lend check
```

| Variable | Meaning |
|---|---|
| `LEND_ADDRESSES` | Required. Up to 8 fixed IPv4 lines separated by commas: `address [name]`, for example `192.0.2.10 cell-a, 192.0.2.11 cell-b` (no weight) |
| `LEND_STREAM_URL` | Fixed mode: `ws://host:port` of one Moblink streamer on the LAN |
| `LEND_PASSWORD` | Fixed mode: Moblink password for `LEND_STREAM_URL` |
| `LEND_URL` | Server mode: `https://` endpoint polled every 5 s (`http://` is allowed only for `localhost`) |
| `LEND_TOKEN` | Server mode: bearer token sent in `Authorization: Bearer …` |

Set either `LEND_STREAM_URL` and `LEND_PASSWORD`, or `LEND_URL` and `LEND_TOKEN`, not both.

Each line keeps one UUID across restarts and updates in the `lend-state` volume, locked exclusively while `lend` is
running. Use a separate `lend-state` volume per installation so two installations never share line IDs.

`LEND_ADDRESSES` uses fixed IPv4 addresses, because the host's source-policy routing rules depend on each address too.
If a line's address, carrier or route disappears and returns unchanged, `lend` pauses that line and restarts its relays
automatically. If a line is renumbered to a different address, update the host's routing rules and `LEND_ADDRESSES`, then
recreate `lend` (named lines keep their UUID in `lend-state`).

The host network must send traffic from each address in `LEND_ADDRESSES` out over its own line, as with
`ADDITIONAL_ADDRESSES`. Because `lend` runs without privileges or firewall rights, add a high-metric `unreachable`
default route in each line's own table so packets cannot fall through to the host's default route while `lend` pauses a
line whose route disappears:

```bash
ip route replace default via 192.0.2.1 dev eth1 table 101
ip route replace unreachable default metric 1000 table 101
ip rule add pref 100 from 192.0.2.10 lookup 101
```

If the `lookup 101` rule itself can be removed while the host runs, add a lower-priority unreachable rule before `main`
(`ip rule add pref 32000 from 192.0.2.10 unreachable`) or a host egress firewall rule that only allows `192.0.2.10` to
leave via `eth1`. Without a host fallback, packets can leave over the default route before `lend` stops the relay.

`lend check` can warn about a missing fallback when it can read the line's rules and a default route on another
interface. These warnings are advisory. A successful check alone cannot confirm how the host will route packets
during an outage.

In server mode, `lend` sends a JSON POST every 5 s (measured from request start, with a 4 s total limit per request)
with each line's ID, name and known status per stream (`connecting`, `password` or `waits`), and reads
`{"to": [{"id": "…", "name": "…", "urls": ["ws://…"], "password": "…"}]}` (at most 4 streams, up to 4 URLs each, using
the first answering private IPv4 `ws://` address and rotating to the next address after sustained failure to log in).
Use `Content-Length` or chunked transfer encoding, including for a refusal with an empty body. The client discards
incomplete replies and invalid snapshots. A connection error, redirect or 5xx reply leaves current streams running.
A complete HTTP 401 or 403 stops all relays and sets the retry interval to 60 s.

**Limits.** Lending helps when an internet line fails, not when the Wi-Fi between the streaming device and this host
does. All lent lines share that LAN path. A line that the device's Wi-Fi already uses brings nothing when lent as well.
The streaming device and this host must reach each other directly: TCP from here to the device's Moblink port, and UDP
from the device to any port here.

## Who can read the addresses

ffmpeg and belacoder get the passphrase, the stream ID and the source URL in their environment, which only processes of
the same user and root can read. The process list shows placeholders like `@@SECRET_PASSPHRASE@@` instead, and
`secret-args.so` puts the values in before the programs start (`secret-args.c`). All their output goes through a
filter (`hide.sh`) that replaces these values and the password parts of the source URL with `***`. The test picture
gets its publish URL the same way. Inside the container, `/run/forwarder/pipeline` holds the source URL and
`/run/forwarder/run.log` the last error output. Only the user of the container can read them, and both are only kept in
memory.

The Moblink password is still visible in the process list, because `moblink-streamer` and `moblink-relay` only take it
as an argument. `LEND_TOKEN` and relay passwords never appear in logs or `check` output. Whoever can use Docker can read
all settings of the container.

With a passphrase `adapt` encrypts with AES-128 and ignores `pbkeylen`.

## Building

The base image, belacoder, srtla_send and the Moblink streamer are pinned. The Ubuntu packages that the Dockerfile adds
are the current ones of 24.04, so a build later on gets their security updates. Those that are already in the base
image, like dpkg and perl, only change with its digest. With `--build-arg SNAPSHOT=20261217T000000Z` the added packages
are the ones of that moment, which makes a build repeatable but slower. Only the certificates for the snapshot server are
fetched from the current package lists first, in a stage of their own that the image does not keep.

`--target base` ends before the programs of other projects and has only the Ubuntu packages, `secret-args.so` and
`hide.sh`. It is published too, with `-base` after the tag.

## Checks and releases

Every change goes through `.github/workflows/ci.yml`: ruff, mypy and the report tests for the Python files, ShellCheck
and shfmt for the scripts, hadolint for the Dockerfile, actionlint and zizmor for the workflows, and `tests/smoke.sh` on
a new build. The smoke test streams a test picture through MediaMTX and the image, in `srt` and through the pipeline of
`adapt`. `tests/lend-smoke.sh` lends two lines between container networks and interrupts one. `tests/modes.sh` builds
the image again from a copy made with umask 077 and checks that its files are still readable. The Python-based checks
are pinned with their hashes in `uv.lock`:

```bash
uv run --only-group check ruff check      # likewise ruff format --check, mypy, shellcheck, actionlint, zizmor .
tests/smoke.sh stream-forwarder:local
tests/lend-smoke.sh stream-forwarder:local
tests/modes.sh
```

Run `python3 -m unittest` for the report tests. The `Stream status conformance` CI job checks emitted snapshots
against a pinned commit of [stream-status](https://github.com/irl-commons/stream-status). To run that check locally,
clone `stream-status` alongside this repository and run:

```bash
STREAM_STATUS_TOOLS=../stream-status/tools STREAM_STATUS_REQUIRE=1 \
  uv run --locked --only-group conformance python3 -m unittest -v test_reports
```

A tag like `2026.12.18` publishes a version. `.github/workflows/release.yml` runs `release.sh`, which pushes both images
by digest, runs the smoke test on them, collects the source files, then tags the images and makes the release.
`./release.sh 2026.12.18` does all of that locally without pushing.

## Licence

The scripts and patches in this repository are GPL-3.0-or-later, see [LICENSE](LICENSE). The image has programs of other
projects with their own licences. [THIRD_PARTY.md](THIRD_PARTY.md) lists them and says what has to go along with an
image that you pass on. For every published version, its release in this repository has that source: the Ubuntu source
packages in exactly the versions of the image, the source of belacoder as it was built and the notices.
