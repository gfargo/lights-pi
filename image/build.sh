#!/usr/bin/env bash
# Build the lights-pi SD card image with Raspberry Pi's rpi-image-gen.
#
#   image/build.sh                 on a Debian trixie arm64 host (a Pi 4 or 5,
#                                  a VM, or CI's arm64 runner)
#   image/build.sh --docker        anywhere with Docker on arm64 (a Mac with
#                                  Apple silicon): runs the same in a container
#
# Options:
#   --config NAME   config to build (default: lights-pi)
#   --extra DIR     more config/ and layer/ (and other files) to lay over image/
#   --out DIR       where the results go (default: image/out)
#
# Builds the committed tree (HEAD): untracked files and .env never get in.
# Results: <name>-<version>-arm64.img.xz, its .sha256 and an SPDX SBOM.
set -euo pipefail

# rpi-image-gen, pinned. Update both together.
IG_TAG="v2.10.0"
IG_COMMIT="465677024ad3396144819fdb81646cce882af14f"
DOCKER_IMAGE="arm64v8/debian:trixie"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(dirname "$here")"
config="lights-pi"
extra=""
out="${here}/out"
docker=0

usage() { sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) config="$2"; shift 2 ;;
    --extra)  extra="$(cd "$2" && pwd)"; shift 2 ;;
    --out)    mkdir -p "$2"; out="$(cd "$2" && pwd)"; shift 2 ;;
    --docker) docker=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done
mkdir -p "$out"

version="${IMAGE_VERSION:-$(git -C "$repo" describe --tags --always --match 'v*' 2>/dev/null || date +%Y-%m-%d)}"

# A clean source tree for rpi-image-gen: image/ plus the committed code as
# payload/, then whatever --extra adds.
stage() {
  local dir="$1"
  mkdir -p "$dir/payload"
  git -C "$repo" -c safe.directory="$repo" archive HEAD image | tar -x -C "$dir" --strip-components=1
  git -C "$repo" -c safe.directory="$repo" archive HEAD control-server mcp-server scripts lightsctl.sh \
    | tar -x -C "$dir/payload"
  cp "$dir/files/default.qxw" "$dir/payload/default.qxw"
  if [[ -n "$extra" ]]; then
    cp -R "$extra/." "$dir/"
  fi
}

if [[ $docker == 1 ]]; then
  # Stage on this side (the container needs no git), build in the container's
  # own filesystem (mmdebstrap needs a real Linux one), copy the results back.
  staging="$(mktemp -d "${out}/.staging.XXXXXX")"
  trap 'rm -rf "$staging"' EXIT
  stage "$staging"
  docker run --rm --privileged \
    -v "$staging:/staging:ro" -v "$out:/out" \
    -e IMAGE_VERSION="$version" -e IG_STAGED=/staging -e IG_CONFIG="$config" \
    "$DOCKER_IMAGE" bash -c '
      set -euo pipefail
      apt-get update -qq && apt-get install -y -qq git sudo >/dev/null
      bash /staging/build.sh --config "$IG_CONFIG" --out /out'
  exit 0
fi

if [[ "$(dpkg --print-architecture 2>/dev/null)" != "arm64" ]]; then
  echo "This needs a Debian arm64 host. On a Mac with Apple silicon: $0 --docker" >&2
  exit 1
fi

work="${IG_WORK:-$(mktemp -d /var/tmp/lights-pi-image.XXXXXX)}"
mkdir -p "$work/build"
# apt inside the build's user namespace has to be able to walk down to here.
chmod 755 "$work"

ig="${RPI_IMAGE_GEN_DIR:-$work/rpi-image-gen}"
if [[ ! -x "$ig/rpi-image-gen" ]]; then
  git clone --quiet --depth 1 --branch "$IG_TAG" https://github.com/raspberrypi/rpi-image-gen.git "$ig"
  got="$(git -C "$ig" rev-parse HEAD)"
  [[ "$got" == "$IG_COMMIT" ]] || { echo "rpi-image-gen $IG_TAG is $got, expected $IG_COMMIT" >&2; exit 1; }
  if [[ $EUID == 0 ]]; then "$ig/install_deps.sh"; else sudo "$ig/install_deps.sh"; fi
fi

src="$work/src"
rm -rf "$src"
if [[ -n "${IG_STAGED:-}" ]]; then
  mkdir -p "$src" && cp -R "$IG_STAGED/." "$src/"
else
  stage "$src"
fi

"$ig/rpi-image-gen" build -S "$src" -c "$config.yaml" -B "$work/build" -- \
  IGconf_artefact_version="$version" \
  IGconf_lightspi_version="$version" \
  IGconf_lightspi_source="$src/payload"

# The names rpi-image-gen gave things come from the config's image.name.
deploy="$work/build/deploy-$version"
image="$(find "$deploy" -maxdepth 1 -name '*.img' | head -1)"
sbom="$(find "$deploy" -maxdepth 1 -name '*.sbom' | head -1)"
[[ -n "$image" && -n "$sbom" ]] || { echo "No image or SBOM in $deploy" >&2; ls -l "$deploy" >&2; exit 1; }

# One card boots a Pi 4 and a Pi 5: the Pi 4's kernel can't mount blocks over 4 KB.
root_fs="$(find "$work/build" -name root.ext4 | head -1)"
block="$(PATH="$PATH:/usr/sbin:/sbin" dumpe2fs -h "$root_fs" 2>/dev/null | awk '/^Block size:/ { print $3 }')"
[[ "$block" == 4096 ]] || { echo "Root filesystem block size is '$block', not 4096" >&2; exit 1; }

name="$(basename "$image" .img)-${version}-arm64"
echo "Compressing ${name}.img.xz"
xz -T0 -6 -c "$image" > "$out/$name.img.xz"
cp "$sbom" "$out/$name.sbom.spdx.json"
(cd "$out" && sha256sum "$name.img.xz" > "$name.img.xz.sha256")
ls -l "$out"
