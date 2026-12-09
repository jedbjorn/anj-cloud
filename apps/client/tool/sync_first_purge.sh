#!/usr/bin/env bash
# Spec #62 acceptance row 2 on a desktop seat: seed an incident-shaped profile,
# open it with the candidate (its one-time purge runs in the engine's
# constructor), kill it with SIGKILL after the first committed chunk, open it
# again, and verify the end state (tool/sync_first_seed.dart).
#
#   tool/sync_first_purge.sh WORK OUT [seed options, e.g. --terminal 1000 --downloads 600 --phone]
#
# WORK must not exist (a disposable folder; nothing outside it is touched).
# OUT receives seed.json, the two opens' output, verify.json and verdict.txt.
# Needs the pinned Dart SDK (FLUTTER_SDK) and the native root library
# (ANJ_ROOTFS_LIBRARY, built by tool/build_rootfs.sh). Exits non-zero unless
# the purge was killed mid-way and every claim passed.
set -euo pipefail
[ $# -ge 2 ] || { sed -n '2,14p' "$0"; exit 2; }
WORK="$1"; OUT="$2"; shift 2
cd "$(dirname "$0")/.."
: "${FLUTTER_SDK:=$HOME/.local/share/anj-cloud/toolchains/flutter-3.47.9}"
: "${ANJ_ROOTFS_LIBRARY:=$PWD/.dart_tool/libanj_rootfs.so}"
export ANJ_ROOTFS_LIBRARY
DART="$FLUTTER_SDK/bin/dart"
mkdir -p "$OUT"
[ ! -e "$WORK" ] || { echo "WORK must not exist: $WORK" >&2; exit 2; }
"$DART" run tool/sync_first_seed.dart seed "$WORK" "$@" > "$OUT/seed.out"
cp "$WORK/seed.json" "$OUT/seed.json"
# First open: pauses 3 s after each committed chunk; killed after the first.
"$DART" run tool/sync_first_seed.dart open "$WORK" --pause-ms 3000 > "$OUT/open-1.out" 2>&1 &
opener=$!
for _ in $(seq 1 600); do
  grep -q '^chunk ' "$OUT/open-1.out" 2>/dev/null && break
  kill -0 "$opener" 2>/dev/null || break
  sleep 0.1
done
killed=no
if grep -q '^chunk terminal' "$OUT/open-1.out"; then
  pkill -KILL -P "$opener" 2>/dev/null || true
  kill -KILL "$opener" 2>/dev/null || true
  killed=yes
fi
wait "$opener" 2>/dev/null || true
echo "killed=$killed" > "$OUT/kill.txt"
# The purge's state as the kill left it (sqlite3, when installed).
if command -v sqlite3 >/dev/null; then
  sqlite3 "$WORK/profile/manifest.sqlite" \
    "select value from settings where key='syncFirstCleanupV1'" > "$OUT/after-kill.txt" || true
fi
"$DART" run tool/sync_first_seed.dart open "$WORK" > "$OUT/open-2.out" 2>&1
"$DART" run tool/sync_first_seed.dart verify "$WORK" > "$OUT/verify.out" 2>&1 || true
sed -n 's/^[^{]*\({"claims".*\)$/\1/p' "$OUT/verify.out" | tail -1 > "$OUT/verify.json"
if [ "$killed" = yes ] && [ -s "$OUT/verify.json" ] && ! grep -q '"failed"' "$OUT/verify.json"; then
  echo PASS | tee "$OUT/verdict.txt"
else
  echo FAIL | tee "$OUT/verdict.txt"
  exit 1
fi
