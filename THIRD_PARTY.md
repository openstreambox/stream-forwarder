# Programs of other projects in the image

| Program | Version | Licence | Where it comes from |
|---|---|---|---|
| [belacoder](https://github.com/BELABOX/belacoder), © BELABOX project | 6588b6b, changed on 17 December 2026 with the two patches in this repository | GPL-3.0-or-later | Built here |
| [srtla_send](https://github.com/openstreambox/srtla-send-rs), © Thomas Lekanger | 4.3.0+git20261218.e4fa335.osb5, a fork of [irlserver/srtla_send](https://github.com/irlserver/srtla_send) by way of [CERALIVE/srtla-send-rs](https://github.com/CERALIVE/srtla-send-rs) | MIT | Release package of the fork |
| [moblink-streamer and moblink-relay](https://github.com/datagutt/moblink-rust), © Thomas Lekanger | 1.1.0 | MIT | Release files of the project |
| [SRT](https://github.com/Haivision/srt) (libsrt-gnutls), © Haivision | 1.5.3 | MPL-2.0 | Ubuntu 24.04 |
| [FFmpeg](https://ffmpeg.org) | 6.1.1 | GPL-2.0-or-later, as Ubuntu builds it | Ubuntu 24.04 |
| [x264](https://www.videolan.org/developers/x264.html) | 0.164 | GPL-2.0-or-later | Ubuntu 24.04 |
| [x265](https://bitbucket.org/multicoreware/x265_git), comes along with FFmpeg and not used | 3.5 | GPL-2.0-or-later | Ubuntu 24.04 |
| [GStreamer](https://gstreamer.freedesktop.org) with the base, good, bad, ugly and libav plugins | 1.24 | LGPL-2.0-or-later or LGPL-2.1-or-later, together with GPL libraries like x264 the GPL applies | Ubuntu 24.04 |
| Everything else from Ubuntu, for example bash, iproute2, procps and Python | | Different ones, many GPL or LGPL | Ubuntu 24.04 |

## Where the licences are

In the image:

- `/usr/share/doc/<package>/copyright` for every Ubuntu package, with the full GPL and LGPL texts in
  `/usr/share/common-licenses/`
- `/usr/share/doc/stream-forwarder/LICENSE` for belacoder and for the scripts of this repository
- `/usr/share/doc/stream-forwarder/srtla_send.txt`, `moblink-streamer.txt` and `moblink-relay.txt` for these programs
  and for everything linked into them: the Rust crates, the Rust standard library and, in the moblink binaries, musl.
  `notices.sh` makes these files. moblink-rust 1.1.0 was released without a list of its exact dependencies. The crates
  that each binary names itself have the right version there, the others the current one.

## Passing on an image

Building and running it yourself needs nothing of this. Whoever passes the image on, for example in a public registry,
also has to offer:

1. **The source of belacoder as it is in the image.** It is in `/usr/share/doc/stream-forwarder/belacoder-source.tar.xz`
   with the patches already applied, so it always goes along. The file `CHANGES` in there says what was changed and when.
2. **The source of the Ubuntu packages under the GPL, the LGPL and the MPL**, in exactly the versions of the image and
   for as long as the image is offered. `sources.sh` collects them, about 1.4 GB. Put them next to the image, for example
   as a file of the same release. A link to Ubuntu alone isn't enough for programs that are only under version 2 of the
   GPL, like iproute2, and Ubuntu's servers drop old versions.
3. **The licence texts and copyright notices** above. They are in the image.

Encoding H.264 and AAC can also touch patents, depending on the country and the use. The licences above don't cover that.
