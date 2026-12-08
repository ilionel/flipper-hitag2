#!/usr/bin/env bash
# Compile-check the FAP off-device: build it with ufbt against the official Flipper SDK,
# after adding the RTF HAL declarations from firmware/rtf-hal.patch (the furi_hal_rfid.h
# hunk + the rtf symbols of the API table) to a local copy of that SDK.
#
# This proves every source compiles (warnings are errors), links, and passes the SDK's
# import check. It is NOT a binary to install: it targets the official SDK's API, not the
# patched Momentum firmware, which would refuse it. For a runnable hitag.fap, build against
# the patched firmware's SDK (see README -> Install).
#
# Usage:  tools/build_check.sh           (from anywhere; needs python3, curl, patch)
# Env:    UFBT_HOME        SDK + toolchain cache (default: ~/.ufbt)
#         FLIPPER_SDK_URL  SDK zip to build against (default: the pinned release below)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SDK_URL="${FLIPPER_SDK_URL:-https://update.flipperzero.one/builds/firmware/1.5.1/flipper-z-f7-sdk-1.5.1.zip}"
UFBT_VERSION="0.2.6"
export UFBT_HOME="${UFBT_HOME:-$HOME/.ufbt}"

if ! python3 -c "import ufbt" 2>/dev/null; then
    python3 -m pip install -q "ufbt==${UFBT_VERSION}"
fi

python3 -m ufbt update --hw-target f7 --url "$SDK_URL"

SDK="$UFBT_HOME/current/sdk_headers/f7_sdk"
python3 - "$SDK" "$REPO/firmware/rtf-hal.patch" <<'EOF'
# Add the RTF HAL declarations to the SDK copy. Idempotent: re-running is a no-op.
import subprocess, sys, tempfile

sdk, patch_path = sys.argv[1], sys.argv[2]
patch = open(patch_path).read()

# 1) furi_hal_rfid.h: apply only that file's section of the firmware patch.
header = sdk + "/targets/f7/furi_hal/furi_hal_rfid.h"
if "furi_hal_rfid_rtf_carrier_out_start" not in open(header).read():
    sections = ["diff --git " + s for s in patch.split("diff --git ")[1:]]
    hunk = next(s for s in sections if s.startswith("diff --git a/targets/f7/furi_hal/furi_hal_rfid.h "))
    with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False) as f:
        f.write(hunk)
    subprocess.run(["patch", "-p1", "-s", "-d", sdk, "-i", f.name], check=True)

# 2) api_symbols.csv: declare the rtf functions so the FAP import check accepts them.
csv = sdk + "/targets/f7/api_symbols.csv"
rtf = [l[1:] for l in patch.splitlines() if l.startswith("+Function,+,furi_hal_rfid_rtf_")]
lines = [l for l in open(csv).read().splitlines() if "furi_hal_rfid_rtf_" not in l]
anchor = next(i for i, l in enumerate(lines) if l.startswith("Function,+,furi_hal_rfid_pins_reset,"))
lines[anchor + 1:anchor + 1] = rtf
open(csv, "w").write("\n".join(lines) + "\n")
print(f"SDK: RTF HAL header + {len(rtf)} API symbols in place")
EOF

cd "$REPO"
python3 -m ufbt build
echo "OK: hitag.fap compiles against $(basename "$SDK_URL") + RTF HAL headers (compile check only)"
