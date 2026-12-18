#!/bin/bash
# Collects the source packages of every Ubuntu package in an image, in exactly the versions that are in it.
# usage: sources.sh image [directory]
#        sources.sh image --size          # only says how much it would be
# Ubuntu's servers drop a version when the next one comes out. Those come from Launchpad, which keeps them all.
# Needs docker and curl.
set -euo pipefail
shopt -s inherit_errexit
export LC_ALL=C
image=${1:?usage: sources.sh image [directory|--size]}
out=${2:-sources}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# file name, size, checksum and address of every file, and a line "missing source=version" for dropped versions
docker run --rm -i -u 0 --entrypoint bash "$image" -s > "$work/list" << 'IN'
set -euo pipefail
shopt -s inherit_errexit
export LC_ALL=C
sed -i "s/^Types: deb$/Types: deb deb-src/" /etc/apt/sources.list.d/ubuntu.sources
apt-get update > /dev/null
# srtla is the only package that does not come from Ubuntu, see THIRD_PARTY.md.
dpkg-query -W -f '${Package} ${source:Package}=${source:Version}\n' | awk '$1 != "srtla" { print $2 }' | sort -u > /tmp/wanted
cut -d= -f1 /tmp/wanted | xargs apt-cache showsrc |
  awk '/^Package: / { p = $2 } /^Version: / { print p "=" $2 }' | sort -u > /tmp/there
comm -12 /tmp/wanted /tmp/there | xargs -r apt-get source --print-uris -qq | tr -d "'" | awk '{ print $2, $3, $4, $1 }'
comm -23 /tmp/wanted /tmp/there | sed 's/^/missing /'
sed 's/^/wanted /' /tmp/wanted
IN
grep -vE '^(missing|wanted) ' "$work/list" > "$work/all" || true
sed -n 's/^missing //p' "$work/list" > "$work/missing"

launchpad=https://launchpad.net/ubuntu/+archive/primary/+files
while read -r source; do
  name=${source%%=*} version=${source#*=}
  dsc=${name}_${version#*:}.dsc
  curl -fsSL --retry 3 -o "$work/dsc" "$launchpad/$dsc" < /dev/null
  echo "$dsc $(stat -c %s "$work/dsc") SHA256:$(sha256sum < "$work/dsc" | cut -d' ' -f1) $launchpad/$dsc"
  awk -v l="$launchpad" '/^[^ ]/ { on = /^Checksums-Sha256:/ } on && NF == 3 { print $3, $2, "SHA256:" $1, l "/" $3 }' "$work/dsc"
done < "$work/missing" >> "$work/all"
sort -u "$work/all" > "$work/files"

# Every package has to be there, in its version. A file name has no epoch, the 1: of 1:2.3-4.
sed -nE 's/^wanted ([^=]+)=([0-9]+:)?(.*)$/\1_\3.dsc/p' "$work/list" | sort -u > "$work/expected"
awk '/\.dsc / { print $1 }' "$work/files" | sort -u > "$work/found"
[ -s "$work/expected" ] && absent=$(comm -23 "$work/expected" "$work/found") && [ -z "$absent" ] ||
  { echo "no source found for: ${absent:-any package}" >&2 && exit 1; }

awk -v m="$(wc -l < "$work/missing")" \
  '/\.dsc / { p++ } { n++; s += $2 } END { printf "%d source packages (%d from Launchpad), %d files, %.0f MB\n", p, m, n, s / 1e6 }' "$work/files"
[ "$out" = --size ] && exit

mkdir -p "$out"
while read -r file size sum url; do
  # The archive gives SHA512 or SHA256, Launchpad SHA256.
  case $sum in
  SHA512:*) check=sha512sum ;;
  SHA256:*) check=sha256sum ;;
  *) echo "no checksum for $file" >&2 && exit 1 ;;
  esac
  [ "$(stat -c %s "$out/$file" 2> /dev/null)" = "$size" ] || curl -fsSL --retry 3 -o "$out/$file" "$url" < /dev/null
  (cd "$out" && echo "${sum#*:}  $file" | $check --quiet -c)
done < "$work/files"
cd "$out" && awk '{ print $1 }' "$work/files" | xargs sha256sum > SHA256SUMS
echo "all files are in $out"
