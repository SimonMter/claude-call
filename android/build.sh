#!/bin/bash
# Builds ~/voicebridge/voicebridge.apk with the Android SDK's own tools, no Gradle.
# The PC's address comes from config.env and the signing key stays in ~/voicebridge.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
home=${VOICEBRIDGE_HOME:-$HOME/voicebridge}
sdk=${ANDROID_HOME:-$HOME/Android/Sdk}; tools=$sdk/build-tools/36.0.0; jar=$sdk/platforms/android-36/android.jar
url=${VOICEBRIDGE_URL:-https://$(sed -n 's/^PUBLIC_HOST=//p' "$home/config.env")}
out=$(mktemp -d); trap 'rm -r "$out"' EXIT
mkdir -p "$out"/{gen/app/voicebridge,classes,dex}
printf 'package app.voicebridge;\nfinal class Config { static final String URL = "%s"; }\n' "$url" > "$out/gen/app/voicebridge/Config.java"
# Your own name (APP_NAME in config.env) and pictures (custom/android/res) replace the ones of this repo.
name=$(sed -n 's/^APP_NAME=//p' "$home/config.env" 2>/dev/null | tail -1 | sed 's/&/\&amp;/g; s/</\&lt;/g')
cp -r res "$out/res"
[ -d "$home/custom/android/res" ] && cp -r "$home/custom/android/res/." "$out/res/"
printf '<resources><string name="app_name">%s</string></resources>\n' "${name:-Voicebridge}" > "$out/res/values/name.xml"
"$tools/aapt2" compile --dir "$out/res" -o "$out/res.zip"
"$tools/aapt2" link -I "$jar" --manifest AndroidManifest.xml --min-sdk-version 31 --target-sdk-version 34 \
  --version-code "$(date +%s)" --version-name "$(date +%Y.%m.%d)" --java "$out/gen" -o "$out/app.apk" "$out/res.zip"
javac -nowarn -Xlint:-options -source 17 -target 17 -classpath "$jar" -d "$out/classes" src/app/voicebridge/*.java $(find "$out/gen" -name '*.java')
"$tools/d8" --release --min-api 31 --lib "$jar" --output "$out/dex" $(find "$out/classes" -name '*.class')
(cd "$out/dex" && zip -q ../app.apk classes.dex)
"$tools/zipalign" -f 4 "$out/app.apk" "$out/aligned.apk"
key=$home/android.keystore
if [ ! -e "$key" ]; then
  (umask 077; head -c 24 /dev/urandom | base64 > "$key.pass"
   keytool -genkeypair -keystore "$key" -storepass:file "$key.pass" -alias voicebridge -keyalg RSA -keysize 3072 -validity 10000 -dname CN=Voicebridge 2>/dev/null)
fi
"$tools/apksigner" sign --ks "$key" --ks-pass "file:$key.pass" --out "${1:-$home/voicebridge.apk}" "$out/aligned.apk"
rm -f "${1:-$home/voicebridge.apk}.idsig"
ls -la "${1:-$home/voicebridge.apk}"
