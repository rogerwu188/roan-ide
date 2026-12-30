import math
def squircle(cx, cy, a, n=5.0, steps=720):
    pts=[]
    for i in range(steps):
        t=2*math.pi*i/steps
        c,s=math.cos(t),math.sin(t)
        pts.append(f"{cx+a*(abs(c)**(2/n))*(1 if c>=0 else -1):.2f},{cy+a*(abs(s)**(2/n))*(1 if s>=0 else -1):.2f}")
    return "M"+" L".join(pts)+"Z"
W=84
MARK_R='M294 693 V331 H435 a99 99 0 0 1 0 198 H294 M419 529 L540 693'
MARK_C='M652 693 H730'
def defs(top, bot):
    return f'''<linearGradient id="bg" gradientUnits="userSpaceOnUse" x1="512" y1="{top}" x2="512" y2="{bot}"><stop offset="0" stop-color="#171826"/><stop offset="1" stop-color="#090A10"/></linearGradient>
<radialGradient id="glow" gradientUnits="userSpaceOnUse" cx="230" cy="{top}" r="900"><stop offset="0" stop-color="#6F66FF" stop-opacity="0.46"/><stop offset="0.3" stop-color="#6F66FF" stop-opacity="0.22"/><stop offset="0.65" stop-color="#6F66FF" stop-opacity="0.06"/><stop offset="1" stop-color="#6F66FF" stop-opacity="0"/></radialGradient>
<linearGradient id="edge" gradientUnits="userSpaceOnUse" x1="512" y1="{top}" x2="512" y2="{bot}"><stop offset="0" stop-color="#FFFFFF" stop-opacity="0.28"/><stop offset="0.25" stop-color="#FFFFFF" stop-opacity="0.05"/><stop offset="1" stop-color="#FFFFFF" stop-opacity="0"/></linearGradient>
<linearGradient id="acc" gradientUnits="userSpaceOnUse" x1="652" y1="651" x2="730" y2="735"><stop offset="0" stop-color="#A49DFF"/><stop offset="1" stop-color="#6A63FF"/></linearGradient>
<filter id="cg" color-interpolation-filters="sRGB" filterUnits="userSpaceOnUse" x="540" y="580" width="310" height="230"><feGaussianBlur stdDeviation="20"/></filter>
<filter id="grain" color-interpolation-filters="sRGB" filterUnits="userSpaceOnUse" x="0" y="0" width="1024" height="1024"><feTurbulence type="fractalNoise" baseFrequency="0.85" numOctaves="2" seed="7"/><feColorMatrix type="matrix" values="0 0 0 0 1  0 0 0 0 1  0 0 0 0 1  0.07 0 0 0 0"/></filter>'''
def mark(scale=1.0):
    t=f' transform="translate(512 512) scale({scale}) translate(-512 -512)"' if scale!=1 else ''
    return f'''<g{t} fill="none" stroke-linecap="round" stroke-linejoin="round" stroke-width="{W}">
<path d="{MARK_C}" stroke="#6F66FF" opacity="0.55" filter="url(#cg)"/>
<path d="{MARK_R}" stroke="#FFFFFF"/>
<path d="{MARK_C}" stroke="url(#acc)"/>
</g>'''
SQ=squircle(512,512,412)
mac=f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">
<defs>{defs(100,924)}
<filter id="sh" color-interpolation-filters="sRGB" filterUnits="userSpaceOnUse" x="0" y="0" width="1024" height="1024"><feGaussianBlur stdDeviation="14"/></filter>
</defs>
<path d="{SQ}" transform="translate(0 12)" fill="#000000" opacity="0.30" filter="url(#sh)"/>
<path d="{SQ}" fill="url(#bg)"/>
<path d="{SQ}" fill="url(#glow)"/>
<clipPath id="cl"><path d="{SQ}"/></clipPath><g clip-path="url(#cl)"><rect width="1024" height="1024" filter="url(#grain)"/></g>
<path d="{SQ}" fill="none" stroke="url(#edge)" stroke-width="4"/>
{mark()}
</svg>'''
RR='<rect x="64" y="64" width="896" height="896" rx="208"'
full=f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">
<defs>{defs(64,960)}</defs>
{RR} fill="url(#bg)"/>
{RR} fill="url(#glow)"/>
<clipPath id="cl">{RR}/></clipPath><g clip-path="url(#cl)"><rect width="1024" height="1024" filter="url(#grain)"/></g>
{RR} fill="none" stroke="url(#edge)" stroke-width="4"/>
{mark(1.09)}
</svg>'''
markonly=f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="210 247 604 530">
<g fill="none" stroke-linecap="round" stroke-linejoin="round" stroke-width="{W}">
<path d="{MARK_R}" stroke="currentColor"/>
<path d="{MARK_C}" stroke="#6F66FF"/>
</g></svg>'''
mono=f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="210 247 604 530">
<g fill="none" stroke="#000000" stroke-linecap="round" stroke-linejoin="round" stroke-width="{W}">
<path d="{MARK_R}"/><path d="{MARK_C}"/>
</g></svg>'''
for n,s in (("icon-mac.svg",mac),("icon.svg",full),("mark.svg",markonly),("mark-mono.svg",mono)):
    open(__import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)),n),"w").write(s)
