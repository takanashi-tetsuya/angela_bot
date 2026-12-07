#!/usr/bin/env bash
# Compile the upstream Linux sandbox and the fixed Angela adapter, not Codex CLI.
set -euo pipefail
cd "$(dirname "$0")/.."
root="$PWD"
source_dir="$root/.cache/native-diagnostics/codex"
commit=6ff1e1ca3b30fc8b914720681fcf5fe62e95f856
command -v cargo >/dev/null || { echo 'Rust Cargo is required at build time.' >&2; exit 1; }
command -v bwrap >/dev/null || { echo 'Install system bubblewrap before building.' >&2; exit 1; }
[[ -d "$root/.venv/bin" ]] || { echo 'Run ./start --setup-only --no-models first.' >&2; exit 1; }
mkdir -p "$(dirname "$source_dir")"
if [[ ! -d "$source_dir/.git" ]]; then
  git clone --depth 1 --branch rust-v0.166.0 https://github.com/openai/codex.git "$source_dir"
fi
[[ "$(git -C "$source_dir" rev-parse HEAD)" == "$commit" ]] || {
  echo 'Unexpected upstream revision; refusing to build.' >&2; exit 1;
}
# Refuse tracked changes to the pinned upstream workspace.
git -C "$source_dir" diff --quiet HEAD --
mkdir -p "$source_dir/codex-rs/linux-sandbox/src/bin"
install -m644 "$root/infra/native_diagnostics/angela-host-diagnostic.rs" \
  "$source_dir/codex-rs/linux-sandbox/src/bin/angela-host-diagnostic.rs"
cargo build --manifest-path "$source_dir/codex-rs/Cargo.toml" --release --locked \
  --target-dir "$root/.cache/native-diagnostics/target" -p codex-linux-sandbox \
  --bin codex-linux-sandbox --bin angela-host-diagnostic
for name in codex-linux-sandbox angela-host-diagnostic; do
  install -m755 "$root/.cache/native-diagnostics/target/release/$name" "$root/.venv/bin/$name"
done
printf 'Built fixed diagnostic adapter at %s\n' "$root/.venv/bin/angela-host-diagnostic"
