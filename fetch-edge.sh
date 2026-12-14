#!/bin/sh
# Bundle frpc and lego for the public entrance (content/edge.py). Pinned by version and SHA-256 (the checksums
# frp and lego publish with each release); a mismatch aborts the build. Nothing is downloaded at run time.
set -eu
cd "$(dirname "$0")"
FRP=0.71.1
FRP_SHA=1d9875210972a5d1a62b2dc4c48df45ab0af05d3ca1b5e494a014428259df803
LEGO=5.10.3
LEGO_SHA=7cc659e72831edb002a772269b8c23eddb258f620ab2b3406bda52ea3223aa24
mkdir -p vendor-src/edge content/bin
F1=vendor-src/edge/frp_${FRP}_linux_amd64.tar.gz
F2=vendor-src/edge/lego_v${LEGO}_linux_amd64.tar.gz
[ -f "$F1" ] || curl -fsSL -o "$F1" "https://github.com/fatedier/frp/releases/download/v$FRP/frp_${FRP}_linux_amd64.tar.gz"
[ -f "$F2" ] || curl -fsSL -o "$F2" "https://github.com/go-acme/lego/releases/download/v$LEGO/lego_v${LEGO}_linux_amd64.tar.gz"
echo "$FRP_SHA  $F1" | shasum -a 256 -c -
echo "$LEGO_SHA  $F2" | shasum -a 256 -c -
tar -xzf "$F1" -O "frp_${FRP}_linux_amd64/frpc" > content/bin/frpc
tar -xzf "$F2" -O lego > content/bin/lego
chmod 755 content/bin/frpc content/bin/lego
