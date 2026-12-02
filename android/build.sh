#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
export PATH="$JAVA_HOME/bin:$PATH"
sdk="${ANDROID_SDK_ROOT:-/opt/homebrew/share/android-commandlinetools}"
tools="$sdk/build-tools/34.0.0"
jar="$sdk/platforms/android-34/android.jar"

if [[ "${1:-}" == --help ]]; then
    printf '%s\n' \
        'build.sh [--unsigned]' \
        'Signing uses WORKBENCH_KEYSTORE, WORKBENCH_KEYPASS_FILE, and optional WORKBENCH_KEY_ALIAS.' \
        'ABIs default to WORKBENCH_ABIS="armeabi-v7a arm64-v8a x86 x86_64".'
    exit 0
fi
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --unsigned ) ]]; then
    printf '%s\n' 'Usage: build.sh [--unsigned]' >&2
    exit 2
fi

umask 077
zxing="$PWD/vendor/zxing-core-3.3.3.jar"
tesseract="$PWD/vendor/tesseract4android-4.9.0.aar"
if [[ ! -f "$zxing" || ! -f "$tesseract" || ! -f "assets/ocr/eng.traineddata" ]]; then
    printf '%s\n' 'Missing build dependencies. Run ./android/fetch-deps.sh first.' >&2
    exit 1
fi
shasum -a 256 -c dependencies.sha256
mkdir -p .build
temp="$(mktemp -d "$PWD/.build/build.XXXXXXXX")"
trap 'rm -r -- "$temp"' EXIT
mkdir "$temp/classes" "$temp/dex" "$temp/lib"
unzip -p "$tesseract" classes.jar > "$temp/tesseract.jar"

abis="${WORKBENCH_ABIS:-armeabi-v7a arm64-v8a x86 x86_64}"
so_relpaths=()
for abi in $abis; do
    mkdir -p "$temp/lib/$abi"
    for library in libjpeg.so libleptonica.so libpngx.so libtesseract.so; do
        if unzip -l "$tesseract" "jni/$abi/$library" >/dev/null 2>&1; then
            unzip -p "$tesseract" "jni/$abi/$library" > "$temp/lib/$abi/$library"
            so_relpaths+=("lib/$abi/$library")
        fi
    done
done
if [[ ${#so_relpaths[@]} -eq 0 ]]; then
    printf '%s\n' 'No matching native libraries extracted from tesseract4android AAR.' >&2
    exit 1
fi

find src -name '*.java' | LC_ALL=C sort > "$temp/sources"
javac -source 8 -target 8 -Xlint:-options -classpath "$jar:$zxing:$temp/tesseract.jar" -d "$temp/classes" "@$temp/sources"
jar cf "$temp/classes.jar" -C "$temp/classes" .
"$tools/d8" --min-api 23 --lib "$jar" --output "$temp/dex" "$temp/classes.jar" "$zxing" "$temp/tesseract.jar"
"$tools/aapt" package -f -M AndroidManifest.xml -I "$jar" -A assets -F "$temp/unaligned.apk"
cp "$temp/dex/classes.dex" "$temp/classes.dex"
(
    cd "$temp"
    "$tools/aapt" add unaligned.apk classes.dex "${so_relpaths[@]}"
)
"$tools/zipalign" -f 4 "$temp/unaligned.apk" "$temp/unsigned.apk"

if [[ "${1:-}" == --unsigned ]]; then
    mv -f "$temp/unsigned.apk" .build/android-workbench-unsigned.apk
    printf '%s\n' "$PWD/.build/android-workbench-unsigned.apk"
    exit 0
fi

: "${WORKBENCH_KEYSTORE:?set WORKBENCH_KEYSTORE to the local PKCS12 signing key path}"
: "${WORKBENCH_KEYPASS_FILE:?set WORKBENCH_KEYPASS_FILE to the protected password file path}"
"$tools/apksigner" sign --ks "$WORKBENCH_KEYSTORE" --ks-key-alias "${WORKBENCH_KEY_ALIAS:-android-workbench}" \
    --ks-pass "file:$WORKBENCH_KEYPASS_FILE" --min-sdk-version 23 \
    --v1-signing-enabled true --v2-signing-enabled true \
    --v3-signing-enabled false --v4-signing-enabled false \
    --out "$temp/android-workbench.apk" "$temp/unsigned.apk"
"$tools/apksigner" verify --min-sdk-version 23 "$temp/android-workbench.apk"
mv -f "$temp/android-workbench.apk" .build/android-workbench.apk
printf '%s\n' "$PWD/.build/android-workbench.apk"
