import zlib, struct, math, os, sys

def png_bytes(w, h, pixels):  # pixels: list of rows of (r,g,b,a) 0-255
    raw = bytearray()
    for row in pixels:
        raw.append(0)
        for r,g,b,a in row:
            raw += bytes((r,g,b,a))
    def chunk(t, d):
        c = struct.pack('>I', len(d)) + t + d
        return c + struct.pack('>I', zlib.crc32(t+d) & 0xffffffff)
    sig = b'\x89PNG\r\n\x1a\n'
    ihdr = struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0)
    return sig + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(bytes(raw), 9)) + chunk(b'IEND', b'')

def clamp(v, a=0.0, b=1.0): return a if v < a else b if v > b else v
def smoothstep(e0, e1, x):
    t = clamp((x-e0)/(e1-e0)); return t*t*(3-2*t)
def sd_round_rect(px, py, cx, cy, hw, hh, r):
    dx = abs(px-cx) - (hw - r); dy = abs(py-cy) - (hh - r)
    return math.hypot(max(dx,0), max(dy,0)) + min(max(dx,dy), 0) - r
def sd_segment(px, py, ax, ay, bx, by):
    pax, pay = px-ax, py-ay; bax, bay = bx-ax, by-ay
    h = clamp((pax*bax + pay*bay)/(bax*bax + bay*bay))
    return math.hypot(pax - bax*h, pay - bay*h)

def render(size):
    S = 1024.0
    scale = size / S
    rows = []
    # background gradient endpoints
    c1 = (0x4f, 0x46, 0xe5); c2 = (0x43, 0x38, 0xca)
    for j in range(size):
        y = (j + 0.5) / scale
        row = []
        for i in range(size):
            x = (i + 0.5) / scale
            px = x/scale; py = y/scale  # in 1024 space rescale
            # map pixel center to 1024 canvas
            cx = (i + 0.5) * (S/size); cy = (j + 0.5) * (S/size)
            d_bg = sd_round_rect(cx, cy, 512, 512, 448, 448, 210)
            a_bg = 1.0 - smoothstep(-0.75, 0.75, d_bg)
            t = clamp(((cx-64)+(cy-64))/(2*896.0))
            r = c1[0] + (c2[0]-c1[0])*t; g = c1[1] + (c2[1]-c1[1])*t; b = c1[2] + (c2[2]-c1[2])*t
            # subtle top-left highlight
            hl = clamp(1 - math.hypot(cx-360, cy-300)/700.0) * 18
            r += hl; g += hl; b += hl
            # glyph: chevron + underscore
            th = 37.0
            d1 = sd_segment(cx, cy, 330, 356, 486, 512) - th
            d2 = sd_segment(cx, cy, 486, 512, 330, 668) - th
            d3 = sd_segment(cx, cy, 560, 668, 724, 668) - th
            dg = min(d1, d2, d3)
            a_g = 1.0 - smoothstep(-0.75, 0.75, dg)
            r = r*(1-a_g) + 255*a_g; g = g*(1-a_g) + 255*a_g; b = b*(1-a_g) + 255*a_g
            row.append((int(clamp(r,0,255)), int(clamp(g,0,255)), int(clamp(b,0,255)), int(round(a_bg*255))))
        rows.append(row)
    return png_bytes(size, size, rows)

def ico_bytes(pngs, sizes):
    # ICONDIR + entries + PNG data
    out = struct.pack('<HHH', 0, 1, len(pngs))
    offset = 6 + 16*len(pngs)
    entries = b''; data = b''
    for sz, data_png in zip(sizes, pngs):
        w = 0 if sz >= 256 else sz; h = 0 if sz >= 256 else sz
        entries += struct.pack('<BBBBHHII', w, h, 0, 0, 1, 32, len(data_png), offset + len(data))
        data += data_png
    return out + entries + data


# 写入项目资源（由 generate.sh 调用时传入项目根目录）
def install(project_dir):
    import tempfile, shutil, subprocess
    out = os.path.join(project_dir, 'resources')
    tmp = tempfile.mkdtemp(prefix='roan-icons-')
    for s in [16, 24, 32, 48, 64, 128, 256, 512, 1024]:
        with open(os.path.join(tmp, f'icon-{s}.png'), 'wb') as f: f.write(render(s))
    shutil.copy(os.path.join(tmp, 'icon-1024.png'), os.path.join(out, 'build', 'icon.png'))
    shutil.copy(os.path.join(tmp, 'icon-256.png'), os.path.join(out, 'icon.png'))
    shutil.copy(os.path.join(tmp, 'icon-512.png'), os.path.join(out, 'icon-dev.png'))
    shutil.copy(os.path.join(tmp, 'icon-512.png'), os.path.join(out, 'icon-dev-mac.png'))
    for name in ('roan-watercolor.png', 'roan-watercolor-mac.png'):
        shutil.copy(os.path.join(tmp, 'icon-512.png'), os.path.join(out, 'app-icons', name))
    shutil.copy(os.path.join(tmp, 'icon-256.png'), os.path.join(out, 'app-icons', 'roan-blue.png'))
    sizes = [16, 24, 32, 48, 64, 128, 256]
    with open(os.path.join(out, 'build', 'icon.ico'), 'wb') as f:
        f.write(ico_bytes([render(s) for s in sizes], sizes))
    # .icns on macOS
    iconset = os.path.join(tmp, 'icon.iconset'); os.mkdir(iconset)
    pairs = [(16,'icon_16x16.png'),(32,'icon_16x16@2x.png'),(32,'icon_32x32.png'),(64,'icon_32x32@2x.png'),
             (128,'icon_128x128.png'),(256,'icon_128x128@2x.png'),(256,'icon_256x256.png'),
             (512,'icon_256x256@2x.png'),(512,'icon_512x512.png'),(1024,'icon_512x512@2x.png')]
    for s, n in pairs:
        shutil.copy(os.path.join(tmp, f'icon-{s}.png'), os.path.join(iconset, n))
    try:
        subprocess.run(['iconutil', '-c', 'icns', iconset, '-o', os.path.join(out, 'build', 'icon.icns')], check=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        print('iconutil unavailable; skipped .icns (run on macOS)')
    shutil.rmtree(tmp, ignore_errors=True)

if __name__ == '__main__':
    if len(sys.argv) < 2:
        raise SystemExit('usage: generate-icons.py <project-root>')
    install(sys.argv[1])
    print('ROAN icons written')
