#!/usr/bin/env bash
# SCHEDULE: manual (run by hand to bump the vendored official google plugin)
# Re-vendor NousResearch/hermes-official-plugins google/ at <sha> into
# plugins/model-providers/_google_official/ (bytes unchanged) and record the pin in VENDORED_FROM.
# Usage: scripts/vendor-google-plugin.sh <40-hex sha>
set -euo pipefail
sha="${1:?usage: $0 <40-hex sha of NousResearch/hermes-official-plugins>}"
[[ $sha =~ ^[0-9a-f]{40}$ ]] || { echo "need a full 40-hex sha, got: $sha" >&2; exit 2; }
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
dest="$repo_root/plugins/model-providers/_google_official"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
git -C "$tmp" init -q
git -C "$tmp" fetch -q --depth 1 https://github.com/NousResearch/hermes-official-plugins.git "$sha"
git -C "$tmp" archive FETCH_HEAD google | tar -x -C "$tmp"
rm -rf -- "$dest"
mv "$tmp/google" "$dest"
printf '%s\n' "NousResearch/hermes-official-plugins@$sha google/" > "$dest/VENDORED_FROM"
version="$(sed -n 's/^version: *//p' "$dest/plugin.yaml")"
echo "vendored google plugin $version at $sha -> $dest"
echo "next: set version in plugins/model-providers/google-ai-ultra/plugin.yaml to $version, then run"
echo "  python -m pytest tests/plugins/model_providers/test_google_ai_ultra.py -q"
