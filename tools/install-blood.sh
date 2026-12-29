#!/bin/sh
# Downloads the Blood compiler this project is built with, checks it and unpacks it into a folder.
# Used by the Dockerfile and the GitHub workflows. To change the version, change it here, with the
# checksums from SHA256SUMS.txt of the release, and in package.blood (toolchain).
#   tools/install-blood.sh FOLDER
set -eu
version=0.0.23
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) system=linux-x86_64 sum=22bc7b4896607dfc0d69dab91db54416b94367b81646e77d12054f682866ec9a ;;
  Linux-aarch64) system=linux-arm64 sum=d91624e00ac7560d213b17b6e0e44bd147710971a15a4fbd6985bf6efb506d7e ;;
  Darwin-arm64) system=macos-arm64 sum=f211878a859e2c230a952092a10b07979783afc18d68ab321f4ea927c3e34355 ;;
  *) echo "Blood $version is not available for $(uname -s) on $(uname -m)." >&2; exit 1 ;;
esac
mkdir -p "$1"
archive=$1/blood.tar.gz
curl -fsSL --retry 3 -o "$archive" "https://github.com/anomalyco/blood/releases/download/v$version/blood-$version-$system.tar.gz"
if command -v sha256sum >/dev/null; then check="sha256sum -c -"; else check="shasum -a 256 -c -"; fi
echo "$sum  $archive" | $check
tar -xzf "$archive" -C "$1"
rm "$archive"
