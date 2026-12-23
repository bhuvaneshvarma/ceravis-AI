#!/usr/bin/env bash
set -euo pipefail
PC="${CERAVIS_PC_DIR:-$HOME/.ceravis}"
REPO_ON_BENCH="${BENCH_REPO:-~/ceravis}"
if [ $# -gt 0 ]; then SSH=("$@"); else read -r -a SSH <<< "${BENCH_SSH:?give the ssh command to the bench (or BENCH_SSH)}"; fi
remote() { "${SSH[@]}" "$1"; }

echo "== the bench: fingerprints and the files a release needs"
LIST="$(remote "cd $REPO_ON_BENCH && python3 setup/export_models.py --fingerprint" | tr -d '\r')"
DIR="$(sed -n 's/^DIR //p' <<< "$LIST")"
[ -n "$DIR" ] || { echo "the bench gave no models folder:" >&2; echo "$LIST" >&2; exit 1; }
if grep -qE '^(MISSING|NOTRT) ' <<< "$LIST"; then
    echo "the bench is missing something a release needs:" >&2
    grep -E '^(MISSING|NOTRT) ' <<< "$LIST" >&2; exit 1
fi
mapfile -t FILES < <(sed -n 's/^FILE //p' <<< "$LIST")
grep -q '\.engine$' <<< "$(printf '%s\n' "${FILES[@]}")" || { echo "no engine on the bench" >&2; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
echo "== fetching ${#FILES[@]} files from $DIR"
remote "cd '$DIR' && sha256sum ${FILES[*]}" | tr -d '\r' > "$TMP/SHA256SUMS"
remote "cd '$DIR' && tar -cf - ${FILES[*]}" | tar -xf - -C "$TMP"
(cd "$TMP" && sha256sum -c --quiet SHA256SUMS) || { echo "a file arrived damaged — nothing kept" >&2; exit 1; }

rm -rf "$PC/engines.new" && mkdir -p "$PC/engines.new" "$PC/models"
for f in "${FILES[@]}"; do
    case "$f" in
        *.onnx) install -D -m 0644 "$TMP/$f" "$PC/models/$f" ;;
        *)      install -D -m 0644 "$TMP/$f" "$PC/engines.new/$f" ;;
    esac
    echo "   $f"
done
rm -rf "$PC/engines" && mv "$PC/engines.new" "$PC/engines"
echo "== done: ONNX in $PC/models, engines in $PC/engines"
echo "   next:  bash setup/make_release.sh --from prod_ceravis2.0 --package"
