#!/usr/bin/env bash
set -euo pipefail

# Build patched node-pty on the target OS/CPU. Linux also needs the target libc.
prebuild=config/scripts/roand-distribution/prebuilds/build-roand-prebuilds.mjs
files=(out/roand-prebuilds)
case "$SLOT" in
  linux-*-musl)
    docker run --rm -v "$PWD:/work" -w /work node:24-alpine sh -ec '
      apk add --no-cache python3 make g++ linux-headers binutils
      node "$1"
    ' sh "$prebuild"
    ;;
  linux-*-glibc)
    # Build against glibc 2.28, including on arm64 runners.
    machine=$(uname -m)
    rustup target add "$machine-unknown-linux-musl"
    docker run --rm -v "$PWD:/work" -w /work \
      -v "$(dirname "$(command -v node)"):/node-bin:ro" \
      -v "$HOME/.cargo:/root/.cargo" -v "$HOME/.rustup:/root/.rustup" \
      "quay.io/pypa/manylinux_2_28_$machine" bash -ec '
        export PATH="/node-bin:/root/.cargo/bin:/opt/python/cp312-cp312/bin:$PATH"
        node "$1"
      ' bash "$prebuild"
    ;;
  win32-*)
    node "$prebuild"
    arch=${SLOT#win32-}
    tools=config/scripts/native-build/windows
    for addon in process-tree security registry; do
      node "$tools/build-windows-$addon-addon.mjs" --arch="$arch"
      files+=(".build/windows-$addon/$arch/windows-$addon.node")
    done
    launcher=".build/windows-cli-launcher/$arch/roan.exe"
    node "$tools/build-windows-cli-launcher.mjs" --arch "$arch" --output "$launcher"
    files+=("$launcher")
    ;;
  darwin-*) node "$prebuild" ;;
  *) echo "Unsupported platform $SLOT" >&2; exit 1 ;;
esac

node "$prebuild" --require-slots="$SLOT"
inputs="$RUNNER_TEMP/roand-inputs"
if [[ "$RUNNER_OS" == Windows ]]; then inputs=$(cygpath -u "$inputs"); fi
mkdir -p "$inputs"
tar -czf "$inputs/$SLOT.tar.gz" "${files[@]}"
