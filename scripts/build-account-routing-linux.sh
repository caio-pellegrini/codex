#!/usr/bin/env bash
set -euo pipefail

# Run in the Rust Docker image, with the patched Codex checkout mounted at /src.
build_dir=/src/.local-build
v8_src="$build_dir/rusty-v8"
assets="$build_dir/v8"
target=x86_64-unknown-linux-gnu
profile=ptrcomp_sandbox_release
cd /src/codex-rs

apt-get update -qq
apt-get install -y --no-install-recommends build-essential pkg-config \
  libcap-dev libasound2-dev libssl-dev cmake git ca-certificates python3 clang lld curl

v8_commit=90a65f887a0c0f048f3784afbcb320b373c8a2e0
v8_git=https://github.com/openai-oss-forks/rusty_v8.git
v8_patch="v8 = { git = \"$v8_git\", rev = \"$v8_commit\" }"
grep -Fxq "$v8_patch" Cargo.toml
mkdir -p "$assets"
if [[ ! -d "$v8_src/.git" ]]; then
  git init -q "$v8_src"
fi
if ! git -C "$v8_src" cat-file -e "$v8_commit^{commit}" 2>/dev/null; then
  git -C "$v8_src" fetch --depth 1 "$v8_git" "$v8_commit"
fi
git -C "$v8_src" -c advice.detachedHead=false checkout --detach "$v8_commit"

# Use the assets and checksums from the same upstream V8 release as Codex.
version="$(python3 /src/.github/scripts/rusty_v8_bazel.py resolved-v8-crate-version)"
release_url="https://github.com/openai/codex/releases/download/rusty-v8-v$version"
manifest="rusty_v8_${profile}_${target}.sha256"
archive="librusty_v8_${profile}_${target}.a.gz"
binding="src_binding_${profile}_${target}.rs"
trusted="/src/third_party/v8/rusty_v8_${version//./_}_release_manifests.sha256"
(
  cd "$assets"
  curl -fsSL --retry 2 "$release_url/$manifest" -o "$manifest"
  grep -F "  $manifest" "$trusted" | sha256sum --check -
  curl -fsSL --retry 2 "$release_url/$archive" -o "$archive"
  curl -fsSL --retry 2 "$release_url/$binding" -o "$binding"
  sha256sum --check "$manifest"
)

# Resolve the pinned sources locally so Cargo can skip downloading Chromium submodules.
backup="$(mktemp -d "$build_dir/cargo-original.XXXXXX")"
cp Cargo.toml Cargo.lock "$backup/"
restore_cargo_files() {
  cp "$backup/Cargo.toml" "$backup/Cargo.lock" /src/codex-rs/
  rm -f "$backup/Cargo.toml" "$backup/Cargo.lock"
  rmdir "$backup"
}
trap restore_cargo_files EXIT
python3 - "$v8_patch" <<'PYTHON'
from pathlib import Path
import sys

path = Path("Cargo.toml")
contents = path.read_text()
original = sys.argv[1]
assert contents.count(original) == 1
path.write_text(contents.replace(original, 'v8 = { path = "../.local-build/rusty-v8" }'))
PYTHON

export RUSTY_V8_ARCHIVE="$assets/$archive"
export RUSTY_V8_SRC_BINDING_PATH="$assets/$binding"
cargo build --profile dev-small -p codex-cli --bin codex -j "${CARGO_BUILD_JOBS:-2}"
