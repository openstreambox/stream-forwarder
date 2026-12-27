#!/bin/bash
# Collects the licence texts of everything that is linked into srtla_send, moblink-streamer and moblink-relay into notices/.
# usage: notices.sh [directory for downloads]
# Run it again after changing either version in the Dockerfile. Needs cargo, curl, dpkg-deb, git and python3.
set -euo pipefail
shopt -s inherit_errexit
here=$(cd "$(dirname "$0")" && pwd)
work=${1:-$(mktemp -d)}
raw=https://raw.githubusercontent.com
cd "$work"

# collect NAME TARGET MUSL: the files of the release are in NAME/, TARGET is what the project built it for
collect() {
  local name=$1 target=$2 musl=$3 url owner repository tag file rust
  url=$(grep -oE "https://github.com/[^ ]+/releases/download/[^ ]+" "$here/Dockerfile" | grep "$name\|${name%_send}_")
  IFS=/ read -r _ _ _ owner repository _ _ tag file <<< "$url"
  [ -d "$name" ] || git clone -q --depth 1 -b "$tag" "https://github.com/$owner/$repository" "$name" 2> /dev/null
  [ -f "$name.file" ] || curl -fsSL -o "$name.file" "$url"
  if [ "${file##*.}" = deb ]; then
    dpkg-deb -x "$name.file" "$name.deb"
    cp "$name.deb/usr/bin/$name" "$name.program"
  else
    cp "$name.file" "$name.program"
  fi
  # All crates the project depends on. With a Cargo.lock in exactly the versions of the release.
  (cd "$name" && cargo tree -q ${locked:+--locked} -e normal --target "$target" --prefix none -f '{p}') > "$name.tree"
  rust=$(grep -aoE 'rustc version [0-9.]+' "$name.program" | head -n 1)
  curl -fsSL -o "$name.rust" "$raw/rust-lang/rust/${rust##* }/LICENSE-MIT"
  : > "$name.musl"
  # Rust brings its own musl, see src/ci/docker/scripts/musl.sh there.
  [ -z "$musl" ] || curl -fsSL -o "$name.musl" "$raw/kraj/musl/v$musl/COPYRIGHT"
}
locked=1 collect srtla_send x86_64-unknown-linux-gnu ''
locked='' collect moblink-streamer x86_64-unknown-linux-musl 1.2.5
locked='' collect moblink-relay x86_64-unknown-linux-musl 1.2.5

mkdir -p "$here/notices"
python3 -I - "$here/notices" srtla_send moblink-streamer moblink-relay << 'P'
import re, sys, tarfile, urllib.request
from pathlib import Path

out, wanted = Path(sys.argv[1]), re.compile(r"(licen[cs]e|copying|notice|unlicense|copyright)[^/]*$", re.I)
rule = "=" * 80
# phf 0.8 has its licence text only in its repository.
elsewhere = dict.fromkeys(["phf", "phf_shared"], "https://raw.githubusercontent.com/rust-phf/rust-phf/v0.8.0/LICENSE")

def get(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "notices"}), timeout=60).read()

for name in sys.argv[2:]:
    # The program names the crates that can panic, with the versions it was built with. The others come from the project.
    program = Path(f"{name}.program").read_bytes()
    crates = {(c.decode(), v.decode()) for c, v in re.findall(
        rb"index\.crates\.io-[0-9a-f]+/([A-Za-z0-9_-]+?)-(\d+\.\d+\.\d+[0-9A-Za-z.+-]*)/", program)}
    named = {c for c, _ in crates}
    crates |= {(c, v) for c, v, where in re.findall(r"^(\S+) v(\S+)(.*)$", Path(f"{name}.tree").read_text(), re.M)
               if c not in named and "/" not in where}
    text = [f"Licences of {name} and of everything that is linked into it\n", f"{rule}\n{name} itself\n", Path(name, "LICENSE").read_text()]
    text += [f"{rule}\nRust standard library: MIT OR Apache-2.0\n", Path(f"{name}.rust").read_text()]
    if musl := Path(f"{name}.musl").read_text():
        text += [f"{rule}\nmusl: MIT\n", musl]
    seen = {}
    for crate, version in sorted(crates):
        path = Path(f"{crate}-{version}.crate")
        if not path.exists():
            path.write_bytes(get(f"https://static.crates.io/crates/{crate}/{path}"))
        with tarfile.open(path) as tar:
            members = {m.name.split("/", 1)[1]: m for m in tar if m.isfile() and "/" in m.name}
            manifest = tar.extractfile(members["Cargo.toml"]).read().decode()
            files = [tar.extractfile(m).read().decode(errors="replace") for n, m in sorted(members.items()) if wanted.match(n)]
        if not files and crate in elsewhere:
            files = [get(elsewhere[crate]).decode()]
        licence = re.search(r'^license\s*=\s*"([^"]+)"', manifest, re.M)
        text.append(f"{rule}\n{crate} {version}: {licence[1] if licence else 'see below'}\n")
        for body in files:
            first = seen.setdefault(body, f"{crate} {version}")
            text.append(body.strip() + "\n" if first == f"{crate} {version}" else f"(same text as for {first})\n")
        if not files:
            authors = re.search(r"^authors\s*=\s*\[(.*?)\]", manifest, re.M | re.S)
            text.append(f"(no licence file in the crate{', authors: ' + ' '.join(authors[1].split()) if authors else ''})\n")
            print(f"{name}: {crate} {version} has no licence file, {licence[1] if licence else '?'}")
    (out / f"{name}.txt").write_text("\n".join(text))
    print(f"{name}: {len(crates)} crates, {len(named)} of them named in the program")
P
