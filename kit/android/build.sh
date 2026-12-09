#!/usr/bin/env bash
# Builds the Kit Android app with the official Android SDK (no Gradle needed).
# Needs: ANDROID_HOME with build-tools and platforms;android-34 (GitHub's ubuntu runners have both), a JDK 17+, zip.
# Signing: set KEYSTORE_B64 + KEYSTORE_PASSWORD (alias "kit") to sign with your own key, so updates
# install over the previous version. Without them a throwaway key is generated for this build only.
set -euo pipefail
cd "$(dirname "$0")"

SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
[ -n "$SDK" ] && [ -d "$SDK" ] || { echo "Set ANDROID_HOME to your Android SDK" >&2; exit 1; }
BT="$(ls -d "$SDK"/build-tools/*/ | sort -V | tail -1)"
JAR="$SDK/platforms/android-34/android.jar"
[ -f "$JAR" ] || { echo "Missing $JAR (install platforms;android-34)" >&2; exit 1; }

VERSION_NAME="$(sed -n 's/.*VERSION = "\(.*\)".*/\1/p' src/com/naspi5/kit/BuildInfo.java)"
VERSION_CODE="$(echo "$VERSION_NAME" | awk -F. '{print $1*10000 + $2*100 + $3}')"
echo "Building Kit $VERSION_NAME ($VERSION_CODE) with $(basename "$BT") and android-34"

rm -rf build out && mkdir -p build/gen build/classes build/dex out
"$BT/aapt2" compile --dir res -o build/res.zip
"$BT/aapt2" link -o build/base.apk -I "$JAR" --manifest AndroidManifest.xml --java build/gen \
  --min-sdk-version 30 --target-sdk-version 34 \
  --version-code "$VERSION_CODE" --version-name "$VERSION_NAME" build/res.zip
javac --release 11 -proc:none -encoding UTF-8 -Xlint:-deprecation -classpath "$JAR" -d build/classes \
  $(find src build/gen -name '*.java')
"$BT/d8" --release --min-api 30 --lib "$JAR" --output build/dex $(find build/classes -name '*.class')
cp build/base.apk build/unsigned.apk
(cd build/dex && zip -q -X ../unsigned.apk classes.dex)
"$BT/zipalign" -f -p 4 build/unsigned.apk build/aligned.apk

if [ -n "${KEYSTORE_B64:-}" ] && [ -n "${KEYSTORE_PASSWORD:-}" ]; then
  echo "$KEYSTORE_B64" | base64 -d > build/release.jks
  PASS="$KEYSTORE_PASSWORD"
else
  echo "WARNING: no KEYSTORE_B64/KEYSTORE_PASSWORD, signing with a throwaway key (uninstall before installing the next build)"
  PASS="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)"
  keytool -genkeypair -keystore build/release.jks -storepass "$PASS" -keypass "$PASS" -alias kit \
    -keyalg RSA -keysize 3072 -validity 10000 -dname "CN=Kit" >/dev/null 2>&1
fi
"$BT/apksigner" sign --ks build/release.jks --ks-key-alias kit --ks-pass "pass:$PASS" --key-pass "pass:$PASS" \
  --out "out/kit-$VERSION_NAME.apk" build/aligned.apk
"$BT/apksigner" verify --print-certs "out/kit-$VERSION_NAME.apk"
"$BT/aapt2" dump badging "out/kit-$VERSION_NAME.apk" | sed -n 1,3p
sha256sum "out/kit-$VERSION_NAME.apk" | tee "out/kit-$VERSION_NAME.apk.sha256"
