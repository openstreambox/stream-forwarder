#!/bin/bash
# Collects the licence texts of the Rust crates that are linked into srtla_send and moblink-streamer into notices/.
# usage: notices.sh [directory for downloads]
# The crates and their versions come from the programs themselves, so run it again after changing either version in the
# Dockerfile. Needs cargo, curl, dpkg-deb, git and python3.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=${1:-$(mktemp -d)}
cd "$work"
urls=$(grep -oE 'https://github.com/[^ ]+/releases/download/[^ ]+' "$here/Dockerfile")
[ -f srtla.deb ] || curl -fsSL -o srtla.deb "$(grep srtla_send <<< "$urls")"
[ -f moblink-streamer ] || curl -fsSL -o moblink-streamer "$(grep moblink <<< "$urls")"
dpkg-deb -x srtla.deb srtla
for url in $urls; do
  IFS=/ read -r _ _ _ owner repository _ _ tag file <<< "$url"
  curl -fsSL -o "licence-${file%%[-_]*}" "https://raw.githubusercontent.com/$owner/$repository/$tag/LICENSE"
done
mkdir -p "$here/notices"
python3 -I - "$here/notices" srtla_send=srtla/usr/bin/srtla_send=licence-srtla \
  moblink-streamer=moblink-streamer=licence-moblink << 'P'
import io, json, re, subprocess, sys, tarfile, urllib.request
from pathlib import Path

out, wanted = Path(sys.argv[1]), re.compile(r"(^|/)(licen[cs]e|copying|notice|unlicense|copyright)[^/]*$", re.I)
for program in sys.argv[2:]:
    name, file, licence_file = program.split("=")
    crates = sorted(set(re.findall(rb"index\.crates\.io-[0-9a-f]+/([A-Za-z0-9_-]+?)-(\d+\.\d+\.\d+[0-9A-Za-z.+-]*)/", Path(file).read_bytes())))
    text, seen = [f"{'=' * 80}\n{name} itself\n", Path(licence_file).read_text()], {}
    for crate, version in crates:
        crate, version = crate.decode(), version.decode()
        path = Path(f"{crate}-{version}.crate")
        if not path.exists():
            request = urllib.request.Request(f"https://static.crates.io/crates/{crate}/{path}", headers={"User-Agent": "notices"})
            path.write_bytes(urllib.request.urlopen(request, timeout=60).read())
        with tarfile.open(path) as tar:
            members = {m.name.split("/", 1)[1]: m for m in tar if m.isfile() and "/" in m.name}
            manifest = tar.extractfile(members["Cargo.toml"]).read().decode()
            licence = re.search(r'^license\s*=\s*"([^"]+)"', manifest, re.M)
            files = [tar.extractfile(m).read().decode(errors="replace") for n, m in sorted(members.items()) if wanted.search(n) and n.count("/") == 0]
        text.append(f"{'=' * 80}\n{crate} {version}: {licence[1] if licence else 'see below'}\n")
        for body in files:
            first = seen.setdefault(body, f"{crate} {version}")
            text.append(body.strip() + "\n" if first == f"{crate} {version}" else f"(same text as for {first})\n")
        if not files:
            text.append("(no licence file in the crate)\n")
            print(f"{name}: {crate} {version} has no licence file")
    (out / f"{name}.txt").write_text(f"Licences of {name} and of the crates linked into it, as far as the program names them\n\n" + "\n".join(text))
    print(f"{name}: {len(crates)} crates")
P
