#!/usr/bin/env bash
# nono Android smoke test
#
# Runs from the host against a connected Android device or emulator (adb).
# Pushes the nono binary, then checks that Landlock enforcement allows and
# denies the expected operations when nono runs from `adb shell`.
#
# Usage:
#   scripts/test-android.sh [path/to/android/nono]
#
# Environment:
#   ADB             adb binary (default: adb on PATH)
#   ANDROID_SERIAL  device to use when several are attached (read by adb)
#   NONO            path to an aarch64-linux-android nono binary
#                   (default: target/aarch64-linux-android/release/nono,
#                    falling back to the debug build)

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

ADB="${ADB:-adb}"
NONO="${1:-${NONO:-}}"
if [ -z "$NONO" ]; then
    # Default build outputs are relative to the repository root.
    cd "$(dirname "$0")/.."
    for candidate in target/aarch64-linux-android/release/nono target/aarch64-linux-android/debug/nono; do
        if [ -f "$candidate" ]; then
            NONO="$candidate"
            break
        fi
    done
fi

# Device-side layout. Everything lives under one directory so cleanup is a
# single, fixed path.
DEV_ROOT="/data/local/tmp/nono-smoke"
DEV_NONO="$DEV_ROOT/nono"
DEV_WORK="$DEV_ROOT/work"
DEV_SECRET="$DEV_ROOT/secret"
DEV_ENV="HOME=$DEV_ROOT/home TMPDIR=$DEV_ROOT/tmp"

PASSED=0
FAILED=0

pass() {
    echo -e "  ${GREEN}PASS${NC}: $1"
    PASSED=$((PASSED + 1))
}

fail() {
    echo -e "  ${RED}FAIL${NC}: $1"
    FAILED=$((FAILED + 1))
}

# Run a command on the device and return its exit code.
dev() {
    "$ADB" shell "$1"
}

# Run a command inside the nono sandbox on the device, from the work dir.
# $1: extra nono flags, $2: command to run in the sandbox.
sandboxed() {
    dev "cd $DEV_WORK && $DEV_ENV $DEV_NONO run --silent --allow $DEV_WORK $1 -- $2" >/dev/null 2>&1
}

expect_allowed() {
    local desc="$1" flags="$2" cmd="$3"
    if sandboxed "$flags" "$cmd"; then pass "$desc"; else fail "$desc (expected success)"; fi
}

expect_denied() {
    local desc="$1" flags="$2" cmd="$3"
    if sandboxed "$flags" "$cmd"; then fail "$desc (expected denial)"; else pass "$desc"; fi
}

# --- Preflight ---------------------------------------------------------------

if ! command -v "$ADB" >/dev/null 2>&1; then
    echo "adb not found. Set ADB or add platform-tools to PATH." >&2
    exit 2
fi
if [ "$("$ADB" get-state 2>/dev/null)" != "device" ]; then
    echo "No single Android device/emulator available (adb get-state); set ANDROID_SERIAL if several are attached." >&2
    exit 2
fi
if [ -z "$NONO" ] || [ ! -f "$NONO" ]; then
    echo "Android nono binary not found. Build it with 'make build-android' or pass a path." >&2
    exit 2
fi

echo -e "${BLUE}nono Android smoke test${NC}"
echo "  device:  $(dev 'getprop ro.product.model') / Android $(dev 'getprop ro.build.version.release') ($(dev 'getprop ro.build.characteristics'))"
echo "  kernel:  $(dev 'uname -r')"
echo "  binary:  $NONO"

cleanup() {
    dev "rm -rf $DEV_ROOT" >/dev/null 2>&1 || true
}
trap cleanup EXIT

dev "mkdir -p $DEV_WORK $DEV_SECRET $DEV_ROOT/home $DEV_ROOT/tmp && echo TOPSECRET > $DEV_SECRET/s.txt && rm -f $DEV_WORK/a.txt $DEV_ROOT/outside.txt"
"$ADB" push "$NONO" "$DEV_NONO" >/dev/null
dev "chmod 755 $DEV_NONO"

# Capture the whole report: cutting nono's output short (e.g. grep -m1 on the
# device) makes it abort on a broken pipe.
if ! CHECK="$(dev "$DEV_ENV $DEV_NONO setup --check-only 2>&1")"; then
    echo -e "${RED}nono setup --check-only failed on the device:${NC}"
    printf '%s\n' "$CHECK" | sed 's/^/    /'
    if [[ "$CHECK" == *"Landlock is not available"* ]]; then
        echo -e "${YELLOW}This device's kernel lacks Landlock; nono refuses to run unsandboxed.${NC} Kernel config:"
        dev "zcat /proc/config.gz 2>/dev/null | grep LANDLOCK || echo '  (unable to read /proc/config.gz)'"
    fi
    exit 1
fi
echo "  landlock: $(printf '%s\n' "$CHECK" | grep -m1 -E 'Landlock V[0-9]+' | sed 's/^[[:space:]]*\* //')"

# --- Tests -------------------------------------------------------------------

echo ""
echo "Filesystem:"
expect_allowed "write and read inside the allowed directory" "" "sh -c 'echo inside > a.txt && cat a.txt'"
expect_denied  "read a file outside the allowed directory" "" "cat $DEV_SECRET/s.txt"
expect_denied  "write a file outside the allowed directory" "" "sh -c 'echo pwned > $DEV_ROOT/outside.txt'"
if dev "ls /sdcard/" >/dev/null 2>&1; then
    expect_denied "list shared storage (/sdcard)" "" "ls /sdcard/"
else
    echo -e "  ${YELLOW}SKIP${NC}: list shared storage (/sdcard not readable outside the sandbox)"
fi
expect_allowed "read-only grant allows reading" "--read $DEV_SECRET" "cat $DEV_SECRET/s.txt"
expect_denied  "read-only grant blocks writing" "--read $DEV_SECRET" "sh -c 'echo x > $DEV_SECRET/s.txt'"

echo ""
echo "Android system access:"
expect_allowed "run a system binary (/system/bin/toybox)" "" "toybox true"
expect_allowed "read system properties (getprop)" "" "getprop ro.build.version.release"

echo ""
echo "Network:"
# toybox nc ships on every Android image (curl is missing from some, e.g. the
# phone emulator). It exits 0 only if the TCP connection succeeds.
PROBE="nc -w 5 connectivitycheck.gstatic.com 80 </dev/null"
# Without a working unsandboxed probe, a denial would prove nothing.
if dev "$PROBE" >/dev/null 2>&1; then
    expect_allowed "commands still run with --block-net" "--block-net" "true"
    expect_denied  "outbound TCP blocked with --block-net" "--block-net" "$PROBE"
    expect_allowed "outbound TCP allowed without --block-net" "" "$PROBE"
else
    echo -e "  ${YELLOW}SKIP${NC}: network tests (device has no network)"
fi

if dev "ls $DEV_ROOT/outside.txt" >/dev/null 2>&1; then
    fail "no file was created outside the allowed directory"
else
    pass "no file was created outside the allowed directory"
fi

# --- Summary -----------------------------------------------------------------

echo ""
echo -e "Passed: ${GREEN}${PASSED}${NC}  Failed: ${RED}${FAILED}${NC}"
[ "$FAILED" -eq 0 ]
