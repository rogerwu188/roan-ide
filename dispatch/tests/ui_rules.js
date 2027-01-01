// The one set of sizes for every page (docs/design/ui-rules.md), measured on what the browser really draws.
// Returns [{rule, where, text, is, want}]. A row, seat, chart bar or menu entry is no button of the set: see KIND.
(options) => {
  options = options || {};
  // 终端池 is drawn after its own pictures: a larger title and larger figures, 40 / 44 px controls at the top, rounder cards.
  const found = [], docs = !!options.docs, pool = !!options.pool, touch = innerWidth < 500;
  const phone = innerWidth <= 768 && document.body.classList.contains("signed");
  const box = (e) => e.getBoundingClientRect(), css = (e) => getComputedStyle(e), n1 = (n) => Math.round(n * 10) / 10;
  const clear = (c) => c === "transparent" || /^rgba\(.*, 0\)$/.test(c);
  const seen = (e) => {
    const r = box(e), c = css(e);
    if (r.width < 3 || r.height < 3 || c.visibility === "hidden" || e.closest("[hidden]") || c.clipPath !== "none") return false;
    for (let p = e; p; p = p.parentElement) if (+css(p).opacity < .05) return false;
    return true;
  };
  const open = document.querySelector("dialog:modal") || document.querySelector("dialog[open]"), root = open || document.body;
  const where = (e) => {
    const parts = [];
    for (let n = e; n && n !== document.body && parts.length < 4; n = n.parentElement) {
      parts.unshift(n.id ? "#" + n.id : n.tagName.toLowerCase() + (typeof n.className === "string" && n.className.trim() ? "." + n.className.trim().split(/\s+/).slice(0, 2).join(".") : ""));
      if (n.id && parts.length > 1) break;
    }
    return parts.join(" > ");
  };
  const words = (e) => (e.innerText || e.value || e.getAttribute("aria-label") || "").trim().replace(/\s+/g, " ").slice(0, 24);
  const say = (rule, e, is, want) => found.push({ rule, where: where(e), text: words(e), is: String(is), want: String(want) });
  const near = (a, b, by = .6) => Math.abs(a - b) <= by, one = (a, list, by) => list.some((x) => near(a, x, by));
  const all = (q) => [...root.querySelectorAll(q)].filter(seen);

  // Only the active overview has this frame. Keep the shared menu, dialogs and ordinary text on the usual scale.
  const overview = root.querySelector('#app[data-page="overview"] #ovBoard');
  const ovSize = (wide, medium, small) => innerWidth > 1180 ? wide : innerWidth > 768 ? medium : small;
  const overviewType = e => {
    if (!overview?.contains(e)) return null;
    if (phone) {
      if (e.matches("#ovBoard > .bHead h1")) return [28, 34];
      if (e.matches(".ovHd > h2")) return [20, 26];
      if (e.matches("#ovKpis .ovBig > b:not(.word)")) return [34, 40];
      return null;
    }
    if (e.matches("#ovBoard > .bHead h1")) return ovSize([32, 42], [28, 36], [24, 32]);
    if (e.matches(".ovHd > h2")) return innerWidth <= 768 ? [18, 26] : [20, 28];
    if (e.matches("#ovKpis .ovBig > b")) {
      if (e.matches(".word")) return [15, 36];
      return ovSize([36, 44], [28, 36], [30, 38]);
    }
    return null;
  };
  if (overview && seen(overview)) {
    const app = overview.closest("#app"), pages = app.parentElement;
    const gutter = ovSize(32, 24, 16), padding = ovSize(40, 24, 20);
    const width = Math.min(1280, pages.clientWidth - 2 * gutter);
    const left = box(pages).left + (pages.clientWidth - width) / 2;
    const r = box(overview);
    if (!near(r.width, width)) say("overview-width", overview, n1(r.width), width);
    if (!near(r.left, left)) say("overview-left", overview, n1(r.left), left);
    if (!near(parseFloat(css(app).paddingTop), padding)) say("overview-top", app, css(app).paddingTop, padding);
  }

  if (phone) {
    const targets = all("button, a[href], summary, [role=button], [role=tab], select, textarea, input:not([type=hidden])");
    for (const e of targets) {
      const hit = e.matches("input[type=checkbox],input[type=radio]") ? e.labels?.[0] || e : e;
      let height = box(hit).height;
      // Inline references and task markers extend the hit rectangle without stretching the line.
      if (height < 44 && hit.matches("button.slot,.docsBody a[href],#planPage p a[href],.uLate summary")) {
        const area = getComputedStyle(hit, "::before");
        if (area.content !== "none" && area.position === "absolute" && area.pointerEvents !== "none"
            && parseFloat(area.width) > 0) height = Math.max(height, parseFloat(area.height));
      }
      if (height < 43.95) say("touch-height", hit, n1(height), "at least 44");
    }
    for (const e of all("time,.tm.tn,.time,.dur,.wbConnTime")) {
      if (css(e).textOverflow === "ellipsis" || e.clientWidth && e.scrollWidth > e.clientWidth + 1)
        say("time-cut", e, css(e).textOverflow, "complete time");
    }
    for (const e of all("#pages, main, .card, .uPanel, .sset, .docsTable, .uScroll, .taskPanel, .dbody, .wbDrawerBody")) {
      if (e.clientWidth && e.scrollWidth > e.clientWidth + 1) say("panel-wide", e, e.scrollWidth, e.clientWidth);
    }
    for (const e of all("input:not([type=checkbox],[type=radio]),select,textarea"))
      if (parseFloat(css(e).fontSize) < 16) say("input-text", e, css(e).fontSize, "at least 16");
  }

  // 1 checkboxes, radios, switches
  const checks = all("input[type=checkbox], input[type=radio]");
  for (const e of checks) {
    const r = box(e), sw = e.getAttribute("role") === "switch" || e.classList.contains("sw");
    const [w, h] = sw ? [32, 18] : [16, 16];
    const track = phone && sw && e.matches("td.on > input.sw");
    const width = r.width - (track ? parseFloat(css(e).borderLeftWidth) + parseFloat(css(e).borderRightWidth) : 0);
    const height = r.height - (track ? parseFloat(css(e).borderTopWidth) + parseFloat(css(e).borderBottomWidth) : 0);
    if (!near(width, w) || !near(height, h)) say("check-size", e, `${n1(width)}×${n1(height)}`, `${w}×${h}`);
    const label = e.closest("label") || (e.id && root.querySelector(`label[for="${CSS.escape(e.id)}"]`));
    if (!label || !seen(label)) continue;
    const walk = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
    let line = null;
    while (walk.nextNode() && !line) {
      if (!walk.currentNode.data.trim() || !seen(walk.currentNode.parentElement)) continue;
      const range = document.createRange(); range.selectNodeContents(walk.currentNode);
      line = [...range.getClientRects()].find((x) => x.width > 1);
    }
    if (!line) continue;
    const off = (line.top + line.bottom) / 2 - (r.top + r.bottom) / 2, whole = box(label);
    // beside a title with a second line it may stand in the middle of both
    if (Math.abs(off) > 1.6 && !(whole.height < 60 && Math.abs((whole.top + whole.bottom) / 2 - (r.top + r.bottom) / 2) <= 1.6)) say("check-line", e, `${n1(off)} px`, "0");
    if (!sw && line.left >= r.right && !one(line.left - r.right, [8], 1.1)) say("check-gap", e, `${n1(line.left - r.right)} px`, "8");
  }

  const signIn = e => e.closest("section#login");   // /admin only. The public home uses main#login.
  const loginControl = e => e.closest("#login, #trialRegister, #loginNav, #loginDownload");

  // 2 buttons
  const KIND = options.kinds || ".slot, .seat, .uBar, #menu button, [data-ui=row], .qterm button, button.q";
  const buttons = all("button, a.btn, a.cta, a.abtn, #login a.lrBtn, [role=button]");
  for (const e of buttons) {
    if (e.matches(KIND)) continue;
    const r = box(e), c = css(e), plain = clear(c.backgroundColor) && c.backgroundImage === "none" && (parseFloat(c.borderTopWidth) === 0 || clear(c.borderTopColor));
    const connect = overview?.contains(e) && e.matches("#ovBoard > .bHead > a.cta");
    if (!connect && !loginControl(e) && (r.height > 48 || plain)) continue;           // a row or a text link: the text rules below
    const size = parseFloat(c.fontSize), round = parseFloat(c.borderTopLeftRadius);
    const submit = signIn(e) && e.matches("form .primary"), guide = signIn(e) && e.closest(".lrBtns");
    const heights = phone ? [44, 48] : connect ? [innerWidth > 1180 ? 42 : 36] : submit ? [48] : guide ? [innerWidth <= 768 ? 44 : 40] : loginControl(e) ? [44] :
      touch ? [28, 32, 36, 40, 44] : pool ? [28, 32, 36, 40] : [28, 36];
    const fonts = phone ? [15, 16] : submit ? [15] : r.height > 30 ? [14] : [13, 12];
    if (!one(r.height, heights)) say("button-height", e, n1(r.height), heights.join(" / "));
    else if (!one(size, fonts)) say("button-text", e, size, fonts.join(" / "));
    if (!one(round, [6, 8]) && round < r.height / 2 - 1) say("button-round", e, round, 8);
    if (e.scrollWidth > e.clientWidth + 1 && css(e).overflowX !== "visible" && !e.title) say("button-cut", e, `${e.scrollWidth} > ${e.clientWidth}`, "fits");
  }

  // 3 fields
  for (const e of all("input:not([type=checkbox], [type=radio], [type=range], [type=color], [type=file]), select, textarea")) {
    const r = box(e), c = css(e);
    if (parseFloat(c.borderTopWidth) === 0 && clear(c.backgroundColor)) continue;          // inside a field of its own
    const loginInput = signIn(e) && e.matches("input");
    const heights = phone ? [44] : loginInput ? [48] : loginControl(e) ? [44] : touch ? [36, 40, 44] : [28, 36];
    const fonts = phone ? [16] : loginInput ? [16] : touch ? [14, 16] : r.height > 30 ? [14] : [13];
    if (e.tagName !== "TEXTAREA" && !one(r.height, heights)) say("field-height", e, n1(r.height), heights.join(" / "));
    if (!one(parseFloat(c.fontSize), fonts)) say("field-text", e, c.fontSize, fonts.join(" / "));
    if (!one(parseFloat(c.borderTopLeftRadius), [8])) say("field-round", e, c.borderTopLeftRadius, 8);
  }

  // 4 type: five sizes, three weights
  const sizes = phone ? [13, 14, 15, 16, 17, 20, 24, 28, 34] : docs ? [12, 13, 14, 15, 18, 24] : pool ? [12, 13, 14, 15, 18, 22, 24, 28] : [12, 13, 14, 15, 22, 24], weights = phone || pool ? [400, 500, 600, 700] : [400, 500, 600], done = new Set();
  const text = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (text.nextNode()) {
    const e = text.currentNode.parentElement;
    if (!text.currentNode.data.trim() || !e || done.has(e) || /^(STYLE|SCRIPT|OPTION|TITLE)$/.test(e.tagName) || !seen(e)) continue;
    done.add(e);
    if (e.closest(".brand, .bootStatus, svg, pre, .katex, [data-ui=chart]")) continue;
    const c = css(e), size = parseFloat(c.fontSize), weight = +c.fontWeight;
    const field = touch && /^(INPUT|SELECT|TEXTAREA)$/.test(e.tagName);
    const headline = signIn(e) && e.closest(".lgHead, .lgBrand b");
    const ov = overviewType(e);
    const fonts = phone && e.closest("#mobileTabs") ? [12] : ov ? [ov[0]] : headline ? [26, 32, 36, 40, 48] : signIn(e) ? [...sizes, 16, 18, 20] : sizes;
    const allowedWeights = ov ? [phone ? 700 : 600] : headline ? [700] : weights;
    if (!one(size, fonts, .05) && !field) say("text-size", e, size, fonts.join(" / "));
    if (!allowedWeights.includes(weight)) say("text-weight", e, weight, allowedWeights.join(" / "));
    if (ov && !near(parseFloat(c.lineHeight), ov[1], .05)) say("text-line-height", e, c.lineHeight, ov[1]);
    // a short word that breaks in two, or a column so narrow that a sentence stands on its end
    const own = text.currentNode.data.trim();
    const range = document.createRange(); range.selectNodeContents(text.currentNode);
    const lines = new Set([...range.getClientRects()].filter((x) => x.width > 1).map((x) => Math.round(x.top)));
    const taskTitle = phone && e.matches(".taskPanel .title,.ovTask .tt");
    if (own.length <= 10 && lines.size > (taskTitle ? 2 : 1) && !/\s/.test(own)) say("text-broken", e, `${lines.size} lines`, "1");
    if (lines.size >= 3 && box(e).width < 130) say("text-narrow", e, `${lines.size} lines in ${n1(box(e).width)} px`, "wider");
    if (c.textOverflow === "ellipsis" && e.scrollWidth > e.clientWidth + 1 && !e.title && !e.closest("[title], [aria-label]")) say("text-cut", e, `${e.scrollWidth} > ${e.clientWidth}`, "a title, or room");
  }

  // 5 icons are square, one of three sizes
  for (const e of all("button svg, #menu svg, summary svg, a svg")) {
    if (e.closest("[data-ui=chart], .brand, .ideLogo")) continue;
    const r = box(e);
    if (!near(r.width, r.height) || !one(r.width, [14, 16, 18, 20, 24])) say("icon-size", e, `${n1(r.width)}×${n1(r.height)}`, "14 / 16 / 18 / 20 / 24");
  }

  // 6 controls of one row stand on one line; no control lies on another; none leaves its card or the page
  const controls = [...buttons, ...all("select, input:not([type=checkbox], [type=radio])")].filter((e) => !e.matches(".slot, .seat, .uBar"));
  const rows = new Map();
  for (const e of controls) { const list = rows.get(e.parentElement) || []; list.push(e); rows.set(e.parentElement, list); }
  for (const list of rows.values()) for (let i = 1; i < list.length; i++) {
    const a = box(list[i - 1]), b = box(list[i]), overlap = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
    if (overlap > Math.min(a.height, b.height) / 2 && Math.abs((a.top + a.bottom) - (b.top + b.bottom)) / 2 > 1.1) say("row-line", list[i], `${n1(((b.top + b.bottom) - (a.top + a.bottom)) / 2)} px`, "0");
  }
  // getBoundingClientRect includes parts scrolled out of a panel. Clip only up to
  // the common ancestor so two controls in the same offscreen row are still checked.
  const clipOverlap = (area, e, other) => {
    for (let p = e.parentElement; p && !p.contains(other); p = p.parentElement) {
      const {overflowX, overflowY} = css(p);
      if (overflowX === "visible" && overflowY === "visible") continue;
      const r = box(p), x = r.left + p.clientLeft, y = r.top + p.clientTop;
      if (overflowX !== "visible") {
        area.left = Math.max(area.left, x);
        area.right = Math.min(area.right, x + p.clientWidth);
      }
      if (overflowY !== "visible") {
        area.top = Math.max(area.top, y);
        area.bottom = Math.min(area.bottom, y + p.clientHeight);
      }
    }
  };
  // One snapshot per control. Most pairs are far apart, so only inspect their ancestors when the boxes intersect.
  const bounds = controls.map(box);
  for (let i = 0; i < controls.length; i++) {
    const a = bounds[i];
    if (controls[i].closest("#mobileTabs, .sticky, [popover], header, #releaseInfo") || css(controls[i]).position === "absolute") continue;
    const menu = controls[i].closest("#menu");   // on a phone it stays at the top and the page passes under it
    for (let k = i + 1; k < controls.length; k++) {
      const b = bounds[k];
      const area = {left: Math.max(a.left, b.left), right: Math.min(a.right, b.right), top: Math.max(a.top, b.top), bottom: Math.min(a.bottom, b.bottom)};
      if (area.right - area.left <= 1.5 || area.bottom - area.top <= 1.5) continue;
      if (menu && !menu.contains(controls[k]) && css(menu).position === "sticky") continue;
      if (controls[k].closest("#mobileTabs") || controls[i].contains(controls[k]) || controls[k].contains(controls[i]) || controls[k].closest("#releaseInfo") || css(controls[k]).position === "absolute") continue;
      if (controls[i].closest(".poolMore > div") !== controls[k].closest(".poolMore > div")) continue;   // an open menu lies over the rows
      clipOverlap(area, controls[i], controls[k]);
      clipOverlap(area, controls[k], controls[i]);
      const w = area.right - area.left, h = area.bottom - area.top;
      if (w > 1.5 && h > 1.5) say("overlap", controls[k], `${n1(w)}×${n1(h)} on ${where(controls[i])}`, "none");
    }
  }
  for (const e of controls) {
    const card = e.closest(".card, .uPanel, .sset, dialog, .maCard"), r = box(e);
    if (!card || card === e) continue;
    let clip = e.parentElement; while (clip && clip !== card && !/auto|scroll|hidden|clip/.test(css(clip).overflowX)) clip = clip.parentElement;
    if (clip === card && (r.right > box(card).right + 1 || r.left < box(card).left - 1)) say("outside", e, `${n1(r.left)}–${n1(r.right)}`, `${n1(box(card).left)}–${n1(box(card).right)}`);
  }
  if (document.documentElement.scrollWidth > innerWidth + 1) say("page-wide", document.body, document.documentElement.scrollWidth, innerWidth);

  // 7 cards: one distance, one corner
  const cards = all(".card, .uPanel, .sset").filter((e) => !e.parentElement.closest(".card, .uPanel, .sset") && !clear(css(e).backgroundColor));
  for (const e of cards) {
    const round = parseFloat(css(e).borderTopLeftRadius);
    if (!one(round, [pool && !phone ? 16 : 12])) say("card-round", e, round, pool && !phone ? 16 : 12);
    const next = cards.filter((o) => o !== e && box(o).top >= box(e).bottom - 1 && Math.min(box(o).right, box(e).right) - Math.max(box(o).left, box(e).left) > 40).sort((a, b) => box(a).top - box(b).top)[0];
    if (next && next.parentElement === e.parentElement && next === e.nextElementSibling && !one(box(next).top - box(e).bottom, phone ? [12, 32] : touch ? [12, 16] : pool ? [16, 20, 24] : [16, 24], .8)) say("card-gap", next, `${n1(box(next).top - box(e).bottom)} px`, "16 / 24");
  }
  return found;
}
