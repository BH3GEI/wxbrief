#!/bin/sh
# Bundle the PP-OCR engine wxsend reads the WeChat window with (content/ocr, unpacked at run time by ppocr.py):
#   * the Alpine 3.23 packages of python3, numpy and onnxruntime and everything they need (the Lazycat image is
#     Alpine 3.20, which has no onnxruntime), listed with their SHA-256 in ocr-apks.txt;
#   * the PP-OCRv5 mobile text-line recognition model and its character list (RapidOCR's ONNX export of PaddleOCR,
#     Apache-2.0), pinned in ocr-model.sha256.
# Every file is checked against its pinned SHA-256; a mismatch aborts the build. Downloads are kept in vendor-src/ocr.
set -eu
cd "$(dirname "$0")"
ALPINE=https://dl-cdn.alpinelinux.org/alpine/v3.23
MODELS=https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0
mkdir -p vendor-src/ocr/apk vendor-src/ocr/model
check() {  # check <sha256> <file>
  echo "$1  $2" | shasum -a 256 -c - >/dev/null || { echo "checksum mismatch: $2" >&2; rm -f "$2"; exit 1; }
}
while read -r sha name repo; do
  f=vendor-src/ocr/apk/$name
  [ -f "$f" ] || curl -fsSL -o "$f" "$ALPINE/$repo/x86_64/$name"
  check "$sha" "$f"
done < ocr-apks.txt
while read -r sha name; do
  f=vendor-src/ocr/model/$name
  case $name in
    *.onnx) url=$MODELS/onnx/PP-OCRv5/rec/$name ;;
    *) url=$MODELS/paddle/PP-OCRv5/rec/ch_PP-OCRv5_rec_mobile/$name ;;
  esac
  [ -f "$f" ] || curl -fsSL -o "$f" "$url"
  check "$sha" "$f"
done < ocr-model.sha256
rm -rf content/ocr/apk content/ocr/model
mkdir -p content/ocr/apk content/ocr/model
cp vendor-src/ocr/apk/*.apk content/ocr/apk/
awk '{print $1 "  " $2}' ocr-apks.txt > content/ocr/apk/SHA256SUMS
cp vendor-src/ocr/model/* content/ocr/model/
awk '{print $1 "  " $2}' ocr-model.sha256 > content/ocr/model/SHA256SUMS
