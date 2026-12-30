"""ROAN IDE 图标成品生成：深色底 + 白色 R + 靛紫光标（R_）。

矢量来源只有 roan-icon-source.py；本脚本先运行它得到四个 SVG，再渲染全部成品。
依赖 Pillow，以及 librsvg（rsvg-convert 命令，或 python3-gi 的 Rsvg 绑定）。
"""
import io, os, shutil, struct, subprocess, sys
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
MASTER = 1024
ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]

# 16/32 像素成品的像素对齐坐标（单位：成品像素）；矢量源不受影响。
# w 线宽；x 竖笔中心；top/mid/bot 三条横向基准的中心；bowl 弯笔起点；leg 斜笔 (起点 x, 终点 x)；
# cur 光标左右外沿。
HINTS = {
    ('icon.svg', 16): dict(w=1.5, x=3.75, top=4.75, mid=8.25, bot=11.25, bowl=6.25, leg=(6.5, 8.25), cur=(10, 13)),
    ('icon.svg', 32): dict(w=3, x=8.5, top=9.5, mid=16.5, bot=22.5, bowl=13, leg=(12.5, 16.5), cur=(19, 25)),
    ('icon-mac.svg', 16): dict(w=1.5, x=4.75, top=4.75, mid=7.75, bot=10.25, bowl=6.75, leg=(7, 8.25), cur=(10, 13)),
    ('icon-mac.svg', 32): dict(w=3, x=9.5, top=10.5, mid=16.5, bot=21.5, bowl=13.5, leg=(13, 16.5), cur=(19, 24)),
    ('mark-mono.svg', 16): dict(w=2, x=2, top=3, mid=8, bot=13, bowl=5.5, leg=(5.5, 9), cur=(11, 15)),
    ('mark-mono.svg', 32): dict(w=4, x=4, top=6, mid=17, bot=26, bowl=11, leg=(11, 18), cur=(22, 30)),
}


def rasterize(svg, side):
    if shutil.which('rsvg-convert'):
        png = subprocess.run(['rsvg-convert', '-w', str(side), '-h', str(side)],
                             input=svg.encode(), stdout=subprocess.PIPE, check=True).stdout
    else:
        import cairo, gi
        gi.require_version('Rsvg', '2.0')
        from gi.repository import Rsvg
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, side, side)
        viewport = Rsvg.Rectangle()
        viewport.x = viewport.y = 0
        viewport.width = viewport.height = side
        Rsvg.Handle.new_from_data(svg.encode()).render_document(cairo.Context(surface), viewport)
        out = io.BytesIO()
        surface.write_to_png(out)
        png = out.getvalue()
    return Image.open(io.BytesIO(png)).convert('RGBA')


def hinted_paths(hint, side):
    k = MASTER / side
    w, x, top, mid, bot, bowl = (hint[n] * k for n in ('w', 'x', 'top', 'mid', 'bot', 'bowl'))
    leg_from, leg_to = (v * k for v in hint['leg'])
    left, right = hint['cur'][0] * k + w / 2, hint['cur'][1] * k - w / 2
    r = (mid - top) / 2
    letter = f'M{x} {bot} V{top} H{bowl} a{r} {r} 0 0 1 0 {2 * r} H{x} M{leg_from} {mid} L{leg_to} {bot}'
    return w, letter, f'M{left} {bot} H{right}'


def small_svg(name, svg, side):
    w, letter, cursor = hinted_paths(HINTS[name, side], side)
    if name == 'mark-mono.svg':
        colors, base = ('#000000', '#000000'), '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">\n'
    else:
        # 小尺寸去掉光标外发光，否则会填满 R 与光标之间的空隙。
        colors, base = ('#FFFFFF', '#8780FF'), svg[:svg.rindex('<g')]
    return (f'{base}<g fill="none" stroke-linecap="round" stroke-linejoin="round" stroke-width="{w}">'
            f'<path d="{letter}" stroke="{colors[0]}"/><path d="{cursor}" stroke="{colors[1]}"/></g></svg>')


def render(name, side):
    with open(os.path.join(HERE, name), encoding='utf-8') as f:
        svg = f.read()
    if (name, side) in HINTS:
        svg = small_svg(name, svg, side)
    # 先按整数倍渲染，再用预乘透明度做面积平均，避免小尺寸噪点和边缘白边。
    factor = max(1, MASTER // side)
    big = rasterize(svg, side * factor)
    return big if factor == 1 else big.convert('RGBa').resize((side, side), Image.BOX).convert('RGBA')


def png_bytes(image):
    out = io.BytesIO()
    image.save(out, 'PNG', optimize=True)
    return out.getvalue()


def ico_bytes(images):
    entries = data = b''
    for image in images:
        png, side = png_bytes(image), image.width % 256
        entries += struct.pack('<BBBBHHII', side, side, 0, 0, 1, 32, len(png), 6 + 16 * len(images) + len(data))
        data += png
    return struct.pack('<HHH', 0, 1, len(images)) + entries + data


def icns_rle(channel):
    """icns 行程编码：0–127 为 n+1 个原样字节，128–255 为 n-125 次重复。"""
    out, literal, i = bytearray(), bytearray(), 0

    def flush():
        for at in range(0, len(literal), 128):
            part = literal[at:at + 128]
            out.append(len(part) - 1)
            out.extend(part)
        literal.clear()

    while i < len(channel):
        run = 1
        while run < 130 and i + run < len(channel) and channel[i + run] == channel[i]:
            run += 1
        if run >= 3:
            flush()
            out += bytes((run + 125, channel[i]))
        else:
            literal += channel[i:i + run]
        i += run
    flush()
    return bytes(out)


def argb_bytes(image):
    r, g, b, a = image.split()
    return b'ARGB' + b''.join(icns_rle(c.tobytes()) for c in (a, r, g, b))


def icns_bytes(images):
    # 与 macOS iconutil 相同的条目：16/32 的 1x 用 ARGB，其余用 PNG。
    entries = [(b'ic04', argb_bytes(images[16])), (b'ic05', argb_bytes(images[32]))]
    for kind, side in ((b'ic11', 32), (b'ic12', 64), (b'ic07', 128), (b'ic13', 256), (b'ic08', 256),
                       (b'ic14', 512), (b'ic09', 512), (b'ic10', 1024)):
        entries.append((kind, png_bytes(images[side])))
    body = b''.join(kind + struct.pack('>I', len(data) + 8) + data for kind, data in entries)
    return b'icns' + struct.pack('>I', len(body) + 8) + body


def install(project_dir):
    subprocess.run([sys.executable, os.path.join(HERE, 'roan-icon-source.py')], check=True)
    resources = os.path.join(project_dir, 'resources')

    def write(path, data):
        with open(os.path.join(resources, *path.split('/')), 'wb') as f:
            f.write(data)

    full = {s: render('icon.svg', s) for s in ICO_SIZES + [512, 1024]}
    mac = {s: render('icon-mac.svg', s) for s in (16, 32, 64, 128, 256, 512, 1024)}
    write('build/icon.icns', icns_bytes(mac))
    write('build/icon.ico', ico_bytes([full[s] for s in ICO_SIZES]))
    for path, image in {
        'build/icon.png': full[1024],
        'icon.png': full[256],
        'icon-dev.png': full[512],
        'icon-dev-mac.png': mac[512],
        'app-icons/roan-watercolor.png': full[512],
        'app-icons/roan-watercolor-mac.png': mac[512],
        'app-icons/roan-blue.png': full[256],
        'tray/roan-menu-barTemplate.png': render('mark-mono.svg', 16),
        'tray/roan-menu-barTemplate@2x.png': render('mark-mono.svg', 32),
    }.items():
        write(path, png_bytes(image))
    # 设置页图标预览与网页版 favicon。
    previews = os.path.join(project_dir, 'src', 'renderer', 'src', 'assets', 'app-icons')
    for name in ('roan-blue-preview.webp', 'roan-watercolor-preview.webp'):
        full[256].save(os.path.join(previews, name), 'WEBP', lossless=True)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: generate-icons.py <project-root>')
    install(sys.argv[1])
    print('ROAN icons written')
