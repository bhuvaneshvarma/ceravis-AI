#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

OUT="${CERAVIS_VERSIONS_FILE:-/etc/ceravis/versions.json}"

first_line() { "$@" 2>/dev/null | head -1 | tr -d '\r' || true; }
MTX_BIN="${CERAVIS_MEDIAMTX_BIN:-/usr/local/bin/mediamtx}"
FRPC_BIN="${CERAVIS_FRPC_BIN:-/usr/local/bin/frpc}"
MTX=""; FRPC=""
[ -x "$MTX_BIN" ] && MTX="$(first_line "$MTX_BIN" --version)"
[ -x "$FRPC_BIN" ] && FRPC="$(first_line "$FRPC_BIN" --version)"
GIT_COMMIT="$(git -C "$CERAVIS_ROOT" rev-parse --short HEAD 2>/dev/null || true)"
GIT_BRANCH="$(git -C "$CERAVIS_ROOT" branch --show-current 2>/dev/null || true)"

JSON="$(MTX="$MTX" FRPC="$FRPC" GIT_COMMIT="$GIT_COMMIT" GIT_BRANCH="$GIT_BRANCH" \
        "$CERAVIS_PYTHON" -I - "$CERAVIS_ROOT" <<'PY'
import json, os, platform, sys, time
root = sys.argv[1]

def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""

def manifest():
    try:
        return json.loads(read(os.path.join(root, "manifest.json")) or "{}")
    except ValueError:
        return {}

m = manifest()
l4t = read("/etc/nv_tegra_release").splitlines()
print(json.dumps({
    "release": {"version": read(os.path.join(root, "edge/VERSION")).strip(),
                "commit": m.get("commit") or os.environ.get("GIT_COMMIT", ""),
                "branch": m.get("branch") or os.environ.get("GIT_BRANCH", "")},
    "mediamtx": os.environ.get("MTX", ""),
    "frpc": os.environ.get("FRPC", ""),
    "python": platform.python_version(),
    "l4t": l4t[0].lstrip("# ").strip() if l4t else "",
    "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
}, indent=2))
PY
)"

TMP="$(mktemp)"
printf '%s\n' "$JSON" > "$TMP"
sudo install -d -m 0755 "$(dirname "$OUT")"
sudo install -m 0644 "$TMP" "$OUT"
rm -f "$TMP"
cat "$OUT"
