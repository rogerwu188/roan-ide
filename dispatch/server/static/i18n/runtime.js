// The page's language: 中文 (written in the page itself) / English / 日本語 / Español / 한국어 (server/static/i18n/<lang>.json).
// Source of truth is server/static/i18n/runtime.js; scripts/i18n_extract.py copies it into the pages.
//
//   $t`共 ${n} 个任务`          the Chinese sentence is the key (共 {0} 个任务); shown in the chosen language
//   $t`设置‖按钮`                the same Chinese with another meaning elsewhere: what follows ‖ is a note, never shown
//   $t.live(() => ({...}))     a table of labels made at load: made again in place when the language changes
//   $t.now(fn)                 runs fn now and again after each change (text put on the page once)
//   data-i18n-skip             nothing inside this element is touched
//   data-i18n-note="多个"        the note (‖多个) for the words right inside this element
//
// A missing word falls back: chosen language -> English (the server merges it into ja / es / ko) -> Chinese. Text people
// wrote themselves never goes through $t, and the page is never searched for words: only the page's own HTML, before
// any data is in it, is translated by its text.
const $t = (() => {
  "use strict";
  const LANGS = { zh: ["zh-CN", "中文"], en: ["en", "English"], ja: ["ja", "日本語"], es: ["es", "Español"], ko: ["ko", "한국어"] };
  const STORE = "ar_lang", CJK = /[　-〿㐀-鿿＀-￯]/;
  let versions = {};
  try { versions = JSON.parse('__I18N_VERSIONS__'); } catch (e) { /* opened without the server */ }
  // a language is offered once it has its words: the server names those (language_versions)
  const ready = (l) => Object.hasOwn(LANGS, l) && (l === "zh" || !Object.keys(versions).length || Object.hasOwn(versions, l));
  const read = () => { try { return localStorage.getItem(STORE); } catch (e) { return null; } };
  const detect = () => {
    const first = String(navigator.language || "").toLowerCase().split("-")[0];
    return ready(first) ? first : "en";
  };
  const url = (l) => "/admin/i18n/" + l + ".json" + (versions[l] ? "?v=" + versions[l] : "");
  const keys = new WeakMap(), plurals = {}, onces = [], after = [], fixed = [];
  const heard = new Map(), raw = new Set();
  let lang = "zh", words = null, turn = 0;

  const keyOf = (s) => {
    let k = keys.get(s);
    if (k === undefined) { k = s.reduce((out, x, i) => out + (i ? "{" + (i - 1) + "}" : "") + x, ""); keys.set(s, k); }
    return k;
  };
  // {0} is the first value ({host}: by name); {0, plural, one {# task} other {# tasks}} picks by number (# is the value as given)
  const HOLE = /\{(\w+)(?:, plural,((?:\s*=?\w+ \{[^{}]*\})+)\s*)?\}/g;
  // Apply only to our literal text, never to interpolation values or to translated output a second time.
  const siteName = document.querySelector?.('meta[name="ar-brand"]')?.content || "";
  const PRODUCT = /(?<![\w./@-])(?:ROAN(?: (?:IDE|OS))?|Roan(?= 多智能体| Multi-Agent))(?![\w/-])/g;
  const product = word => word === "ROAN IDE" ? "IDE" : siteName;
  const branded = value => siteName && typeof value === "string" ? value.replace(PRODUCT, product) : value;
  const tokens = siteName ? new RegExp(HOLE.source + "|" + PRODUCT.source, "g") : HOLE;
  function fill(text, args) {
    return text.replace(tokens, (all, i, forms) => {
      if (i === undefined) return product(all);
      const value = args[i];
      if (value === undefined && !Object.hasOwn(args, i)) return all;
      if (!forms) return String(value);
      const n = Number(String(value).replace(/,/g, "")), pick = {};
      for (const m of forms.matchAll(/(=?\w+) \{([^{}]*)\}/g)) pick[m[1]] = m[2];
      const rule = Number.isFinite(n) && String(value).trim() ? (plurals[lang] ||= new Intl.PluralRules(LANGS[lang][0])).select(n) : "other";
      return (pick["=" + n] ?? pick[rule] ?? pick.other ?? "").replace(/#/g, () => String(value));
    });
  }
  const NOTE = /‖.*$/s;                       // 设置‖按钮: same Chinese, another meaning; the part after ‖ is never shown
  const text = (key, args = []) => fill((words && Object.hasOwn(words, key) && words[key]) || key.replace(NOTE, ""), args);
  function tag(strings, ...args) {
    if (words || siteName) return text(keyOf(strings), args);
    let out = strings[0];
    for (let i = 0; i < args.length; i++) out += String(args[i]) + strings[i + 1];
    const last = strings[args.length];
    return last.includes("‖") ? out.slice(0, out.length - last.length + last.indexOf("‖")) : out;
  }

  // ---- the page's own HTML and CSS
  const ATTRS = ["title", "aria-label", "placeholder", "alt", "label", "data-label"];
  const squash = (s) => s.replace(/\s+/g, " ").trim();
  const translatable = value => CJK.test(value) || (siteName && /ROAN|Roan/.test(value));
  function collect(root) {
    const walk = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, (n) =>
      n.nodeType === 1 && (/^(SCRIPT|STYLE)$/.test(n.tagName) || n.hasAttribute("data-i18n-skip") || (n.tagName === "TITLE" && siteName && n.textContent === siteName)) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT);
    for (let n = walk.currentNode; n; n = walk.nextNode()) {
      if (n.nodeType === 3) {
        if (translatable(n.data)) fixed.push({ get: () => n.data, set: (v) => { n.data = v; }, zh: n.data, last: n.data, note: n.parentElement?.dataset.i18nNote,
          gap: /[。；，]$/.test(n.data) && n.nextSibling ? " " : "" });   // "一句。<b>又一句</b>" needs a space elsewhere
      } else for (const a of ATTRS) {
        const v = n.getAttribute(a);
        if (v && translatable(v)) fixed.push({ get: () => n.getAttribute(a), set: (x) => n.setAttribute(a, x), zh: v, last: v });
      }
    }
  }
  function paint() {
    for (const f of fixed) {
      if (f.get() !== f.last) continue;      // the page has put something else there since
      const key = squash(f.zh) + (f.note ? "‖" + f.note : ""), step = /^(\d+\. )(.+)$/.exec(key), known = words && Object.hasOwn(words, key);
      const value = !words ? branded(key.replace(NOTE, "")) : step && !known ? step[1] + text(step[2]) : text(key);   // "2. 接入 AI 工具"
      const next = value === key.replace(NOTE, "") ? f.zh : f.zh.match(/^\s*/)[0] + value + (f.gap || f.zh.match(/\s*$/)[0]);
      if (next !== f.last) { f.set(next); f.last = next; }
    }
    const root = document.documentElement;
    root.lang = LANGS[lang][0];
    for (const style of document.querySelectorAll("style")) {   // content: var(--i18n-xxxx, "中文")
      for (const m of style.textContent.matchAll(/var\((--i18n-\w+), ?"([^"]*)"\)/g)) {
        const key = squash(m[2]);
        if (words && text(key) !== key) root.style.setProperty(m[1], JSON.stringify(m[2].match(/^\s*/)[0] + text(key) + m[2].match(/\s*$/)[0]));
        else root.style.removeProperty(m[1]);
      }
    }
  }
  function renew(old, next) {                // new labels into the same object, so whoever holds it sees them
    if (old instanceof Map) { old.clear(); for (const [k, v] of next) old.set(k, v); return; }
    if (old instanceof Set) { old.clear(); for (const v of next) old.add(v); return; }
    for (const k of Object.keys(next)) {
      const a = old[k], b = next[k], plain = (x) => Array.isArray(x) || (x && Object.getPrototypeOf(x) === Object.prototype);
      if (plain(a) && plain(b)) renew(a, b); else old[k] = b;
    }
  }

  const api = {
    LANGS, ready, text, branded, siteName,
    get lang() { return lang; },
    get locale() { return LANGS[lang][0]; },
    live(make) { const made = make(); onces.push(() => renew(made, make())); return made; },
    now(fn) { fn(); onces.push(fn); },
    changed(fn) { after.push(fn); },         // told after every switch: draw the page again
    start(root = document.documentElement) { collect(root); if (words || siteName) paint(); document.documentElement.style.visibility = ""; },
    // Labels the page's own code compares with stay in Chinese in the data; $t.said(label) is what to show for one.
    raw(...names) { for (const n of names) raw.add(n); },
    said: (zh) => words && typeof zh === "string" ? heard.get(zh) ?? text(zh) : zh,
    // What the server says comes with its sentence and values when asked for (X-AR-Lang): {"error_msg": "…",
    // "error_msg_i18n": {"key": "…{0}…", "args": [..]}}. Puts the translation in place; Chinese is left as it is.
    server(data) {
      if (!words || !data || typeof data !== "object") return data;
      if (Array.isArray(data)) { data.forEach(api.server); return data; }
      for (const k of Object.keys(data)) {
        const v = data[k], old = k.slice(0, -3);
        if (k.endsWith("_en") && v && typeof v === typeof data[old] && (typeof v === "string" || Array.isArray(v)) &&
            !data[old + "_i18n"] && !raw.has(old)) {
          data[old] = v;                      // an answer with the server's own English only
          continue;
        }
        if (v && typeof v === "object") {
          if (k.endsWith("_i18n") && typeof v.key === "string") {
            const into = k.slice(0, -5);
            if (typeof data[into] === "string") {
              if (heard.size > 5000) heard.clear();
              heard.set(data[into], say(v));
              if (!raw.has(into)) data[into] = say(v);
            }
          } else api.server(v);
        }
      }
      return data;
    },
    async set(next, { save = true } = {}) {
      if (!Object.hasOwn(LANGS, next)) return false;
      const mine = ++turn;
      let got = null;
      if (next !== "zh") {
        const r = await fetch(url(next), { credentials: "same-origin" });
        if (!r.ok) throw new Error("HTTP " + r.status);
        got = await r.json();
      }
      if (mine !== turn) return false;       // another choice was made while this one was loading
      if (save) try { localStorage.setItem(STORE, next); } catch (e) { /* private window: this page only */ }
      if (next === lang) return true;
      lang = next; words = got; heard.clear();
      paint();
      for (const f of onces) f();
      for (const f of after) f(lang);
      return true;
    },
  };
  const say = (v) => {
    const args = Array.isArray(v.args) ? [...v.args] : { ...v.args };
    for (const k of Object.keys(args)) if (args[k] && typeof args[k] === "object") args[k] = say(args[k]);
    return text(v.key, args);
  };

  const first = ready(read() || "") ? read() : detect();
  if (first !== "zh") {
    document.documentElement.style.visibility = "hidden";   // no flash of the other language while the page arrives
    setTimeout(() => { document.documentElement.style.visibility = ""; }, 8000);
    try {
      const x = new XMLHttpRequest();        // before anything is drawn; from the browser's cache after the first time
      x.open("GET", url(first), false); x.send();
      if (x.status === 200) { words = JSON.parse(x.responseText); lang = first; }
    } catch (e) { /* no words: the page stays in Chinese */ }
    document.documentElement.lang = LANGS[lang][0];
  }
  return Object.defineProperties(tag, Object.getOwnPropertyDescriptors(api));
})();
