#!/usr/bin/env bash
# CI 环境下的 stunnel 构建脚本
# 参考: nooshare-annual-semi-extraction/scripts/ci/build_stunnel.sh

set -euo pipefail

STUNNEL_VERSION="${STUNNEL_VERSION:-5.74}"
STUNNEL_URL="https://www.stunnel.org/archive/2.x/stunnel-${STUNNEL_VERSION}.tar.gz"
BUILD_DIR="${BUILD_DIR:-/tmp/stunnel-build}"

echo "::group::Installing stunnel build dependencies"
sudo apt-get update -qq
sudo apt-get install -y --no-install-recommends build-essential libssl-dev
echo "::endgroup::"

echo "::group::Building stunnel ${STUNNEL_VERSION}"
mkdir -p "$BUILD_DIR"
cd "$BUILD_DIR"

if [ ! -f "stunnel-${STUNNEL_VERSION}.tar.gz" ]; then
  curl -fsSL -o "stunnel-${STUNNEL_VERSION}.tar.gz" "$STUNNEL_URL"
fi

tar xzf "stunnel-${STUNNEL_VERSION}.tar.gz"
cd "stunnel-${STUNNEL_VERSION}"

./configure --prefix=/usr/local
make -j"$(nproc)"
sudo make install
echo "::endgroup::"

stunnel -version
