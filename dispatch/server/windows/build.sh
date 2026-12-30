#!/usr/bin/env bash
# Builds setup-base.exe from setup.nsi, run.ps1 and setup.ico. Needs makensis 3.08 or later (Debian/Ubuntu: apt install nsis).
# The result is committed: the server only appends its address and name to it (server/install_pkg.py).
#   server/windows/build.sh [OUTPUT]
set -euo pipefail
cd "$(dirname "$0")"
out="$(realpath -m "${1:-setup-base.exe}")"
sources="$(cat setup.nsi run.ps1 setup.ico | sha256sum | cut -d' ' -f1)"   # tests compare it: a changed source needs a new build
export SOURCE_DATE_EPOCH=1767225600                                # the same input gives the same bytes
"${MAKENSIS:-makensis}" -V2 -WX -INPUTCHARSET UTF8 "-DSOURCES=$sources" "-DOUT=$out" setup.nsi
# The Debian/Ubuntu makensis moves the .reloc section when the resources grow, and leaves two addresses of it as they were.
# Windows loads the program at a random address, so without this it crashes at once.
python3 -I - "$out" <<'PY'
import struct, sys, zlib
data = bytearray(open(sys.argv[1], "rb").read())
def crc():   # NSIS checks itself: everything after the first 512 bytes, the sum in the last four
    return struct.pack("<I", zlib.crc32(data[512:-4]))
assert data[-4:] == crc()
pe, = struct.unpack_from("<I", data, 60)
count, = struct.unpack_from("<H", data, pe + 6)
table = pe + 24 + struct.unpack_from("<H", data, pe + 20)[0]
before, last = table + 40 * (count - 2), table + 40 * (count - 1)
assert data[before:before + 8] == b".rsrc\0\0\0" and data[last:last + 8] == b".reloc\0\0"
size, start = struct.unpack_from("<II", data, before + 16)
data[last + 20:last + 24] = struct.pack("<I", start + size)                   # where it is in the file
data[pe + 24 + 96 + 40:pe + 24 + 96 + 44] = data[last + 12:last + 16]         # where it is in memory
assert struct.unpack_from("<I", data, start + size)[0] == 0x1000              # the first page of the program
data[-4:] = crc()
open(sys.argv[1], "wb").write(data)
PY
chmod 644 "$out"
sha256sum "$out"
