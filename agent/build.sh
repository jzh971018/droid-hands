#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_FILE="$ROOT_DIR/agent/src/com/droidhands/agent/DroidUiAgent.java"
ANDROID_JAR="${ANDROID_JAR:-$HOME/.local/opt/android-build-tools/android-33.jar}"
D8_BIN="${D8_BIN:-$(command -v d8 || true)}"
OUT_DIR="$ROOT_DIR/droid_hands/assets"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

if [[ ! -f "$ANDROID_JAR" ]]; then
  echo "ERROR: android.jar not found at $ANDROID_JAR (set ANDROID_JAR=...)" >&2
  exit 1
fi
if [[ -z "$D8_BIN" ]]; then
  echo "ERROR: d8 not found in PATH (set D8_BIN=...)" >&2
  exit 1
fi

mkdir -p "$TMP_DIR/classes" "$TMP_DIR/dex" "$OUT_DIR"

javac \
  -source 8 -target 8 \
  -Xlint:-options \
  -bootclasspath "$ANDROID_JAR" \
  -d "$TMP_DIR/classes" \
  "$SRC_FILE"

"$D8_BIN" \
  --min-api 28 \
  --lib "$ANDROID_JAR" \
  --output "$TMP_DIR/dex" \
  "$TMP_DIR"/classes/com/droidhands/agent/*.class

cp "$TMP_DIR/dex/classes.dex" "$OUT_DIR/droid-ui-agent.dex"
ls -lh "$OUT_DIR/droid-ui-agent.dex"
