#!/usr/bin/env bash
# Usage: render_proofs.sh <src_dir> <out_dir> [size=900] [jobs=6]
# Renders small proof JPEGs of every CR3 in <src_dir> with darktable-cli for culling.
# Uses a throwaway config + in-memory library per file, and --apply-custom-presets false,
# so proofs show the camera's as-shot look and nothing touches the real library/sidecars.
set -u
src="$1"; out="$2"; size="${3:-900}"; jobs="${4:-6}"
mkdir -p "$out"
render() {
  f="$1"; out="$2"; size="$3"; n=$(basename "$f"); n="${n%.*}"
  cfg=$(mktemp -d)
  darktable-cli "$f" "$out/$n.jpg" --width "$size" --height "$size" --hq false \
    --apply-custom-presets false --core --configdir "$cfg" --library :memory: >/dev/null 2>&1
  rm -rf "$cfg"
}
export -f render
find "$src" -maxdepth 1 -iname '*.cr3' -print0 \
  | xargs -0 -P"$jobs" -I{} bash -c 'render "$1" "$2" "$3"' _ {} "$out" "$size"
