# syntax=docker/dockerfile:1
FROM ubuntu:24.04@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18 AS ubuntu
# SNAPSHOT=20261217T000000Z installs the packages as they were at that time. Slower, so it is off by default.
ARG SNAPSHOT=
ARG DEBIAN_FRONTEND=noninteractive

# The server of the snapshots needs https, and the base image has no certificates. Only used while building.
FROM ubuntu AS certificates
RUN touch /ca.crt; [ -z "$SNAPSHOT" ] || { apt-get update && apt-get install -y --no-install-recommends ca-certificates && \
    cp /etc/ssl/certs/ca-certificates.crt /ca.crt; }

# Keeps the passphrase, the stream ID and the source URL out of the process list, see secret-args.c.
FROM ubuntu AS secret-args
RUN --mount=type=bind,from=certificates,source=/ca.crt,target=/run/ca.crt set -eu; \
    apt-get update ${SNAPSHOT:+-S "$SNAPSHOT" -o Acquire::https::CaInfo=/run/ca.crt}; \
    apt-get install -y --no-install-recommends ${SNAPSHOT:+-S "$SNAPSHOT" -o Acquire::https::CaInfo=/run/ca.crt} gcc libc6-dev
COPY secret-args.c /src/
RUN gcc -O2 -Wall -Wextra -Werror -shared -fPIC -o /secret-args.so /src/secret-args.c

# Ubuntu 24.04 with ffmpeg, GStreamer, x264 and SRT from its own packages.
FROM ubuntu AS base
LABEL org.opencontainers.image.source=https://github.com/openstreambox/stream-forwarder
# Only needed for a screen, a desktop or speech. The packages that bring them along stay registered.
COPY --chmod=644 dpkg-excludes /etc/dpkg/dpkg.cfg.d/stream-forwarder
# ca-certificates is for rtmps:// sources in adapt. iproute2, procps and python3 are for the scripts.
# The Moblink streamer also calls `ip`, for one tunnel per relay.
RUN --mount=type=bind,from=certificates,source=/ca.crt,target=/run/ca.crt set -eu; \
    apt-get update ${SNAPSHOT:+-S "$SNAPSHOT" -o Acquire::https::CaInfo=/run/ca.crt}; \
    apt-get install -y --no-install-recommends ${SNAPSHOT:+-S "$SNAPSHOT" -o Acquire::https::CaInfo=/run/ca.crt} \
      ffmpeg libsrt1.5-gnutls \
      gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly \
      gstreamer1.0-libav \
      ca-certificates iproute2 procps python3; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin /var/cache/debconf/*-old /var/log/apt /var/log/dpkg.log \
      /var/log/alternatives.log
COPY --from=secret-args /secret-args.so /usr/local/lib/
COPY --chmod=644 hide.sh /usr/local/lib/

FROM base AS belacoder
RUN apt-get update ${SNAPSHOT:+-S "$SNAPSHOT"} && \
    apt-get install -y --no-install-recommends ${SNAPSHOT:+-S "$SNAPSHOT"} build-essential pkg-config xz-utils \
    libgnutls28-dev libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev libsrt-gnutls-dev nettle-dev
ADD https://github.com/BELABOX/belacoder.git#6588b6bddc3e0aed2eefe9506423e6f6057370c3 /src/belacoder
# passphrase: send with SRT_PASSPHRASE and exit on connection errors, so that the script can report them and try again.
# encoder-rate: write down which bitrate it asks the encoder for, see metrics.py.
COPY belacoder-passphrase.patch belacoder-encoder-rate.patch /src/
RUN set -eu; cd /src; \
    for p in belacoder-passphrase belacoder-encoder-rate; do patch -d belacoder -p1 < $p.patch; done; \
    tar --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 -cJf belacoder-source.tar.xz belacoder; \
    make -C belacoder belacoder VERSION=6588b6b

FROM base AS forwarder
ADD --checksum=sha256:1e832b5315246b005ceca8b7377b38636e0f0da4ab930b5a97860e4d7252e288 \
    https://github.com/openstreambox/srtla-send-rs/releases/download/v4.3.0+git20261218.e4fa335.osb5/srtla_4.3.0+git20261218.e4fa335.osb5_amd64.deb /tmp/srtla.deb
RUN dpkg -i /tmp/srtla.deb && rm /tmp/srtla.deb /var/log/dpkg.log && srtla_send -v
ADD --checksum=sha256:6d8823b1fb9a30576214cb7cb68fab8c2d395b166315e37fa756400ae0ed92b4 --chmod=755 \
    https://github.com/datagutt/moblink-rust/releases/download/v1.1.0/moblink-streamer-x86_64-unknown-linux-musl \
    /usr/local/bin/moblink-streamer
ADD --checksum=sha256:12cb09dd7de17ec79fcad1901cd7883d39f3565fdb22b3425fc4625d8a003171 --chmod=755 \
    https://github.com/datagutt/moblink-rust/releases/download/v1.1.0/moblink-relay-x86_64-unknown-linux-musl \
    /usr/local/bin/moblink-relay
COPY --from=belacoder /src/belacoder/belacoder /usr/local/bin/
# Files from the checkout get an explicit mode: in a checkout made with umask 077 they are 0600, see tests/modes.sh.
COPY --chmod=755 forward.sh lend.py metrics.py moblink.sh test-picture.sh /usr/local/bin/
COPY --chmod=644 reports.py /usr/local/bin/
# State directory for persistent relay line IDs when lend.yml mounts a volume as nobody.
RUN install -d -o nobody -g nogroup -m 0755 /var/lib/stream-forwarder
# Licences and the source of belacoder as it was built here.
COPY --from=belacoder /src/belacoder-source.tar.xz /usr/share/doc/stream-forwarder/
COPY --chmod=644 LICENSE THIRD_PARTY.md notices /usr/share/doc/stream-forwarder/

USER nobody
ENTRYPOINT ["/bin/bash", "/usr/local/bin/forward.sh"]
