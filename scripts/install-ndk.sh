#!/usr/bin/env bash
set -euo pipefail

revision="$(python3 -c 'import json; print(json.load(open("sources.lock.json"))["android"]["ndk_revision"])')"
sdk="$ANDROID_HOME"
ndk="$sdk/ndk/$revision"
if [[ ! -f "$ndk/source.properties" ]]; then
  sdkmanager --sdk_root="$sdk" --install "ndk;$revision"
fi
grep -Fx "Pkg.Revision = $revision" "$ndk/source.properties"
echo "ANDROID_NDK_HOME=$ndk" >> "$GITHUB_ENV"
