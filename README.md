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
| `ADDITIONAL_ADDRESSES` | `none` | More addresses of this host or container, separated by commas, one for each further line |
| `LATENCY_MS` | `2000` | SRT latency. Longer outages are covered, with more delay |
| `ADAPT_LATENCY_MS` | `LATENCY_MS` | The same, only for `adapt` |
| `MAX_KBPS`, `MIN_KBPS` | `6000`, `1500` | Only for `adapt`: highest and lowest video bitrate |
| `FPS`, `PRESET` | `60`, `superfast` | Only for `adapt`: frame rate and x264 preset |
| `LOCAL_PORT` | `6000` | Port inside the host, different for every stream in the same network |
| `METRICS_PORT` | `9099` | Port of the metrics, different for every stream in the same network |
| `MOBLINK` | `off` | `on` takes in Moblink relays, see below |
| `MOBLINK_PASSWORD`, `LAN_GATEWAY` | | Only with `MOBLINK=on` |
| `MOBLINK_PORT`, `MOBLINK_WEIGHT` | `7777`, `1` | Only with `MOBLINK=on`. The main line has the weight 10, every further line 1 |

If a setting can't work, nothing is sent and the log names it with the name of the stream in front: `main_srtla_url` is
the `SRTLA_URL` of the stream `main`. The value itself is never printed. This checks the settings without starting:

```bash
docker compose run --rm forwarder check
```

A latency or a `mode` in an address is ignored: `LATENCY_MS` decides, and the stream always calls the receiver. A
passphrase has 10 to 79 characters and can't contain `+`, `%` or `&`. If `pbkeylen` is set, it has to be in bytes (`0`,
`16`, `24` or `32`).

If the receiver stops answering and its name leads to a new address, the stream starts again there by itself.

## Further lines

The network has to send traffic from each address in `ADDITIONAL_ADDRESSES` out over its own line. These lines carry
about 1 % of the stream until the main line has trouble, then up to all of it, and parts of it more than once. In
`srtla` a line that has to stand in alone therefore needs more upload than the bitrate of the stream: about twice as
much with a latency of 2000, about 1.25 times with 3000.

An address that is listed twice or is the one of the main line is used once. If one entry isn't an IPv4 address, nothing
is sent and the log says so. `SECOND_ADDRESS`, the old name for a single further line, still works while
`ADDITIONAL_ADDRESSES` is empty.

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

## Who can read the addresses

ffmpeg and belacoder get the passphrase, the stream ID and the source URL in their environment, which only processes of
the same user and root can read. The process list shows placeholders like `@@SECRET_PASSPHRASE@@` instead, and
`secret-args.so` puts the values in before the programs start (`secret-args.c`). All their output goes through a
filter (`hide.sh`) that replaces these values and the password parts of the source URL with `***`. The test picture
gets its publish URL the same way. Inside the container, `/run/forwarder/pipeline` holds the source URL and
`/run/forwarder/run.log` the last error output. Only the user of the container can read them, and both are only kept in
memory.

The Moblink password is still visible in the process list, because the Moblink streamer only takes it as an argument.
Whoever can use Docker can read all settings of the container.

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

Every change goes through `.github/workflows/ci.yml`: ruff and mypy for `metrics.py`, ShellCheck and shfmt for the
scripts, hadolint for the Dockerfile, actionlint and zizmor for the workflows, and `tests/smoke.sh` on a new build. The
smoke test streams a test picture through MediaMTX and the image, in `srt` and through the pipeline of `adapt`. The
Python-based checks are pinned with their hashes in `uv.lock`:

```bash
uv run --only-group check ruff check      # likewise ruff format --check, mypy, shellcheck, actionlint, zizmor .
tests/smoke.sh stream-forwarder:local
```

A tag like `2026.12.18` publishes a version. `.github/workflows/release.yml` runs `release.sh`, which pushes both images
by digest, runs the smoke test on them, collects the source files, then tags the images and makes the release.
`./release.sh 2026.12.18` does all of that locally without pushing.

## Licence

The scripts and patches in this repository are GPL-3.0-or-later, see [LICENSE](LICENSE). The image has programs of other
projects with their own licences. [THIRD_PARTY.md](THIRD_PARTY.md) lists them and says what has to go along with an
image that you pass on. For every published version, its release in this repository has that source: the Ubuntu source
packages in exactly the versions of the image, the source of belacoder as it was built and the notices.
