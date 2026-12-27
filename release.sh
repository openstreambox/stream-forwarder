#!/bin/bash
# Builds and checks both images of a version, and collects the files of its release in release/: the source packages
# of every Ubuntu package in the images, belacoder as it was built, and the notices.
# usage: release.sh VERSION         builds and checks locally, and only says how big the sources would be
#        release.sh VERSION push    pushes the images, collects the files, then tags the images with the version
# The images are pushed by digest first and only get their tags once everything is there. Pushing needs a
# `docker login ghcr.io` and a buildx builder that can push attestations. Needs docker, curl and python3.
set -euo pipefail
# Without this a failed build inside $(build …) would go unnoticed, and an older image would be checked and released.
shopt -s inherit_errexit
version=${1:?usage: release.sh VERSION [push]}
push=${2:-}
image=${IMAGE:-ghcr.io/openstreambox/stream-forwarder}
[[ $version =~ ^[0-9]{4}\.[0-9]{2}\.[0-9]{2}(\.[0-9]+)?$ ]] || { echo "a version looks like 2026.12.18" >&2 && exit 1; }
[[ $push =~ ^(push)?$ ]] || { echo "usage: release.sh VERSION [push]" >&2 && exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
cd "$here"
work=$(mktemp -d)
trap 'docker rm -f "release-$$" > /dev/null 2>&1 || true; rm -rf "$work"' EXIT
labels=(--label "org.opencontainers.image.version=$version" --label "org.opencontainers.image.revision=$(git rev-parse HEAD)")

# build TARGET: builds the image and prints a reference to it
build() {
  if [ -n "$push" ]; then
    docker buildx build --target "$1" "${labels[@]}" --provenance mode=max --sbom true --metadata-file "$work/$1.json" \
      --output "type=image,name=$image,push-by-digest=true,name-canonical=true,push=true" . >&2
    # Checked here, before the next build pushes anything, and in Python: $(…) drops trailing newlines and every NUL
    # from what it reads, so a check in Bash would pass a digest that has them.
    local digest
    digest=$(python3 -c '
import json, re, sys
digest = json.load(open(sys.argv[1])).get("containerimage.digest")
if not (isinstance(digest, str) and re.fullmatch("sha256:[0-9a-f]{64}", digest)):
    sys.exit(f"no digest for the pushed {sys.argv[2]} image: {digest!r} is not sha256:<64 lowercase hex digits>")
print(digest)' "$work/$1.json" "$1") || exit 1
    echo "$image@$digest"
  else
    docker buildx build --target "$1" "${labels[@]}" --load --tag "stream-forwarder:$version-$1" . >&2
    echo "stream-forwarder:$version-$1"
  fi
}
base=$(build base)
forwarder=$(build forwarder)
echo "built $base and $forwarder"
tests/smoke.sh "$forwarder"

# The forwarder image has every package of the base image, and srtla, which is not an Ubuntu package.
if [ -z "$push" ]; then
  ./sources.sh "$forwarder" --size
  exit
fi
rm -rf release
mkdir release
./sources.sh "$forwarder" release/sources
reproducible=(--sort=name --owner=0 --group=0 --numeric-owner --mtime=@0)
tar "${reproducible[@]}" -C release -cf release/ubuntu-sources.tar sources
rm -rf release/sources
# A release file can have at most 2 GiB.
[ "$(stat -c %s release/ubuntu-sources.tar)" -lt $((2 << 30)) ] || { echo "ubuntu-sources.tar needs splitting" >&2 && exit 1; }

# belacoder's source and the notices exactly as they are in the image
docker create --name "release-$$" "$forwarder" > /dev/null
docker cp "release-$$:/usr/share/doc/stream-forwarder" "$work/doc"
mv "$work/doc/belacoder-source.tar.xz" release/
tar "${reproducible[@]}" -C "$work/doc" -cJf release/notices.tar.xz .
(cd release && sha256sum belacoder-source.tar.xz notices.tar.xz ubuntu-sources.tar > SHA256SUMS)

docker buildx imagetools create --tag "$image:$version-base" "$base"
docker buildx imagetools create --tag "$image:$version" "$forwarder"
# digest TAG: what the tag points to now
digest() { docker buildx imagetools inspect --format '{{ .Manifest.Digest }}' "$image:$1"; }
for tag in "$version" "$version-base"; do
  ref=$forwarder
  [ "$tag" = "$version" ] || ref=$base
  [ "$(digest "$tag")" = "${ref#*@}" ] || { echo "$image:$tag is not $ref" >&2 && exit 1; }
done

cat > release/NOTES.md << NOTES
The images of this version, built from this tag:

- \`$image:$version\`, \`${forwarder#*@}\`
- \`$image:$version-base\`, \`${base#*@}\`

Both are for amd64. Pull them by digest.

The files below are the source that goes with both images:

- \`ubuntu-sources.tar\`: the source packages of every Ubuntu package in the images, in exactly these versions, with their checksums in \`sources/SHA256SUMS\`
- \`belacoder-source.tar.xz\`: belacoder as it was built for the images, with the patches applied and a dated list of the changes in \`CHANGES\`
- \`notices.tar.xz\`: the licence and the notices for belacoder, srtla_send, moblink-streamer, moblink-relay and everything linked into them
- \`SHA256SUMS\`: checksums of these three files
NOTES
echo "release/ has the files of $version"
