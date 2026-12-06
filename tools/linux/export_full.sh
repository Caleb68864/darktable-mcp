#!/usr/bin/env bash
# Usage: export_full.sh <raw> <out.jpg> [xmp=<raw>.xmp]
# Full-resolution headless render of a raw using an XMP sidecar edit (darktable-cli).
# Pass another image's XMP as the 3rd arg to reuse an edit across frames shot in the same light.
# The XMP is copied first so the CLI never rewrites the real sidecar.
set -u
raw="$1"; out="$2"; xmp="${3:-$1.xmp}"
cfg=$(mktemp -d)
cp "$xmp" "$cfg/edit.xmp"
darktable-cli "$raw" "$cfg/edit.xmp" "$out" --hq true --apply-custom-presets false \
  --core --configdir "$cfg" --library :memory: \
  --conf plugins/imageio/format/jpeg/quality=95 >"$cfg/log" 2>&1
rc=$?
[ $rc -ne 0 ] && tail -5 "$cfg/log"
rm -rf "$cfg"
exit $rc
