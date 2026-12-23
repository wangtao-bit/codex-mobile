#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
: "${TOOLS:?Set TOOLS to Android build-tools 35}" "${ANDROID_JAR:?Set ANDROID_JAR to platform 35 android.jar}" "${STORE:?Set STORE to a private keystore outside the source tree}"
if [[ -n ${KS_PASS_FILE:-} ]]; then
  pass_arg="file:$KS_PASS_FILE"
else
  : "${KS_PASS:?Set KS_PASS or KS_PASS_FILE for the signing keystore}"
  pass_arg=env:KS_PASS
fi
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp"/{res/drawable-nodpi,classes,src}
cp -r res/values "$tmp/res/"
cp ../web/icon-192.png "$tmp/res/drawable-nodpi/icon.png"
cp ../web/horizon.png "$tmp/res/drawable-nodpi/horizon.png"
"$TOOLS/aapt2" compile --dir "$tmp/res" -o "$tmp/res.zip"
"$TOOLS/aapt2" link --manifest AndroidManifest.xml -I "$ANDROID_JAR" -o "$tmp/base.apk" --java "$tmp/src" "$tmp/res.zip"
javac -source 8 -target 8 -encoding UTF-8 -bootclasspath "$TOOLS/core-lambda-stubs.jar:$ANDROID_JAR" -d "$tmp/classes" MainActivity.java ComputerBook.java "$tmp/src/local/codex/pocket/R.java"
"$TOOLS/d8" --min-api 26 --lib "$ANDROID_JAR" --output "$tmp" "$tmp/classes/local/codex/pocket/"*.class
(cd "$tmp" && zip -q base.apk classes.dex)
"$TOOLS/zipalign" -f 4 "$tmp/base.apk" "$tmp/aligned.apk"
"$TOOLS/apksigner" sign --ks "$STORE" --ks-pass "$pass_arg" --v4-signing-enabled false --out "$tmp/signed.apk" "$tmp/aligned.apk"
"$TOOLS/apksigner" verify --verbose "$tmp/signed.apk"
python3 - "$tmp/signed.apk" <<'PY'
import hashlib, json, re, sys
from pathlib import Path
from xml.etree import ElementTree

version = ElementTree.parse('AndroidManifest.xml').getroot().attrib['{http://schemas.android.com/apk/res/android}versionName']
if not re.fullmatch(r'(0|[1-9]\d{0,3})(\.(0|[1-9]\d{0,3})){2}', version):
    sys.exit('请设置三段式安卓版本号')
apk = Path(sys.argv[1]).read_bytes()
release = {'version': version, 'sha256': hashlib.sha256(apk).hexdigest()}
Path('../Codex-Mobile.apk').write_bytes(apk)
Path('release.json').write_text(json.dumps(release, indent=2) + '\n')
PY
