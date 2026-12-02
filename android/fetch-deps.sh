#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

mkdir -p vendor assets/ocr

download() {
    local url="$1"
    local dest="$2"
    if [[ -f "$dest" ]]; then
        return 0
    fi
    echo "Downloading ${dest}..."
    curl --fail --location --retry 3 --output "${dest}.tmp" "$url"
    mv -f "${dest}.tmp" "$dest"
}

download "https://repo1.maven.org/maven2/com/google/zxing/core/3.3.3/core-3.3.3.jar" \
    "vendor/zxing-core-3.3.3.jar"
download "https://repo1.maven.org/maven2/cz/adaptech/tesseract4android/tesseract4android/4.9.0/tesseract4android-4.9.0.aar" \
    "vendor/tesseract4android-4.9.0.aar"
download "https://github.com/tesseract-ocr/tessdata_fast/raw/4.1.0/eng.traineddata" \
    "assets/ocr/eng.traineddata"
download "https://github.com/tesseract-ocr/tessdata_fast/raw/4.1.0/chi_sim.traineddata" \
    "assets/ocr/chi_sim.traineddata"
download "https://github.com/tesseract-ocr/tessdata_best/raw/4.1.0/chi_sim_vert.traineddata" \
    "assets/ocr/chi_sim_vert.traineddata"

shasum -a 256 -c dependencies.sha256
echo "All Android build dependencies verified."
