#!/usr/bin/env bash
# Build the tinyasr-run native helper and install it into the fast-market cache.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/fast-market/stt/tinyasr/bin"
mkdir -p "$CACHE_DIR"

if ! command -v cargo >/dev/null 2>&1; then
  if [ -f "$HOME/.cargo/env" ]; then
    # shellcheck disable=SC1091
    source "$HOME/.cargo/env"
  fi
fi

if ! command -v cargo >/dev/null 2>&1; then
  echo "cargo not found — install Rust (https://rustup.rs) and retry" >&2
  exit 1
fi

REV="c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
VENDOR="$SCRIPT_DIR/vendor/tinyasr"
if [ ! -f "$VENDOR/Cargo.toml" ]; then
  rm -rf "$VENDOR"
  mkdir -p "$(dirname "$VENDOR")"
  # Blobless sparse clone: the upstream repo commits ~1.5 GB of model files,
  # but the Rust crate only needs src/ and include/.
  git clone --filter=blob:none --no-checkout https://github.com/dkaraush/tinyasr "$VENDOR"
  git -C "$VENDOR" sparse-checkout init --cone
  git -C "$VENDOR" sparse-checkout set src include
  git -C "$VENDOR" checkout "$REV"
fi

cd "$SCRIPT_DIR"
cargo build --release
install -m 0755 target/release/tinyasr-run "$CACHE_DIR/tinyasr-run"
echo "Installed $CACHE_DIR/tinyasr-run"
