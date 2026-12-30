// JavaScript half of scripts/i18n_extract.py (which runs it). Uses the acorn parser that ships inside node, so it
// needs no package:  node --expose-internals scripts/i18n_js.mjs < {"src": "...", "write": true}
//
// Turns every Chinese string that is shown into  $t`…`  and lists what it found. `$t` and not `t`: the page already
// has hundreds of local variables called t (a task). Joined strings become one sentence with places for the values:
//   "共 " + n + " 个任务"   ->   $t`共 ${n} 个任务`          key: 共 {0} 个任务
// Left alone: comments, regular expressions, object keys, strings that are compared or searched for (they are data,
// not text on the screen), and anything after an  /* i18n-skip */  comment. After  /* i18n-key */  the strings stay as
// they are too, but go into the word list: Chinese the code still has to compare, put on the screen with $t.said().
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";

const require = createRequire(import.meta.url);
const acorn = process.binding ? loadAcorn() : null;
function loadAcorn() {
  // --expose-internals only opens this door for code that node compiled as CommonJS
  const { Module } = require("node:module");
  const m = new Module("i18n-acorn");
  m.paths = [];
  m._compile("module.exports = require('internal/deps/acorn/acorn/dist/acorn')", "i18n-acorn.js");
  return m.exports;
}

export const TAG = "$t";
const CJK = /[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]/;
// Strings given to these are matched against data, never shown.
const MATCHERS = new Set(["includes", "startsWith", "endsWith", "indexOf", "lastIndexOf", "split", "has", "get", "getItem",
  "querySelector", "querySelectorAll", "$", "matchAll", "match", "test", "warn", "error", "info", "debug", "log"]);
const COMPARE = new Set(["===", "!==", "==", "!=", "in"]);

export const parse = (src) => {
  const comments = [];
  const ast = acorn.parse(src, { ecmaVersion: "latest", locations: true, onComment: comments });
  return { ast, comments };
};
const isStr = (n) => n.type === "Literal" && typeof n.value === "string";
const isText = (n) => isStr(n) || n.type === "TemplateLiteral";
const isTagged = (n) => n.type === "TaggedTemplateExpression" && n.tag.type === "Identifier" && n.tag.name === TAG;
const esc = (s) => s.replace(/\\/g, "\\\\").replace(/`/g, "\\`").replace(/\$\{/g, "\\${")
  .replace(/\n/g, "\\n").replace(/\r/g, "\\r").replace(/\t/g, "\\t").replace(/[\u0000-\u001f]/g, (c) => "\\x" + c.charCodeAt(0).toString(16).padStart(2, "0"));
export const keyOf = (cooked) => cooked.reduce((out, s, i) => out + (i ? "{" + (i - 1) + "}" : "") + s, "");

export function transform(src, { dual = new Set() } = {}) {
  const { ast, comments } = parse(src);
  const marks = (word) => comments.filter((c) => c.type === "Block" && c.value.trim() === word);
  const skips = marks("i18n-skip"), asKeys = marks("i18n-key");
  const skipped = [], entries = [], once = [], problems = [];
  const marked = (list, n) => list.some((c) => c.end <= n.start && !src.slice(c.end, n.start).trim());
  const isSkip = (n) => marked(skips, n);
  const hasComment = (a, b) => comments.some((c) => c.start >= a && c.end <= b);
  const at = (n) => n.loc.start.line;
  const isDual = (n) => n.type === "CallExpression" && n.callee.type === "Identifier" && dual.has(n.callee.name) && n.arguments.length === 2
    && n.arguments.some((a) => a.type === "ConditionalExpression" || operands(a).some(isText));
  // the operands of a + chain, in order; what is added up before the first string stays one value
  function operands(n) {
    if (n.type !== "BinaryExpression" || n.operator !== "+") return [n];
    const left = operands(n.left);
    const right = n.right.type === "BinaryExpression" && n.right.operator === "+" && operands(n.right).some(stringy) && stringy(operands(n.right)[0])
      ? operands(n.right) : [n.right];
    if (!left.some(stringy) && !right.some(stringy)) return [n];
    if (!left.some(stringy)) return [n.left, ...right];
    return [...left, ...right];
  }
  const stringy = (n) => isText(n) || isTagged(n) || isDual(n);
  const quoted = (n) => isText(n) && CJK.test(isStr(n) ? n.value : n.quasis.map((q) => q.value.cooked).join(""));
  // -> {cooked: [..], args: [source..], en: {cooked, args}|null}
  function pieces(n, side) {
    const cooked = [""], args = [];
    const text = (s) => { cooked[cooked.length - 1] += s; };
    const value = (node) => { args.push(walk(node)); cooked.push(""); };
    for (const part of operands(n)) {
      if (isStr(part)) text(part.value);
      else if (part.type === "TemplateLiteral" || isTagged(part)) {
        const tpl = isTagged(part) ? part.quasi : part;
        tpl.quasis.forEach((q, i) => { if (i) value(tpl.expressions[i - 1]); text(q.value.cooked); });
      } else if (isDual(part)) {
        const sub = pieces(part.arguments[side], side);
        sub.cooked.forEach((s, i) => { if (i) { args.push(sub.args[i - 1]); cooked.push(""); } text(s); });
      } else value(part);
    }
    return { cooked, args };
  }
  const emit = (p) => TAG + "`" + p.cooked.map((s, i) => (i ? "${" + p.args[i - 1] + "}" : "") + esc(s)).join("") + "`";
  function english(n, zh) {
    const en = pieces(n, 1);
    const used = zh.args.map((a, i) => ({ a, i }));
    return en.cooked.map((s, i) => {
      if (!i) return s;
      const arg = en.args[i - 1];
      const hit = used.findIndex((u) => u.a === arg);
      if (hit < 0) return "{?" + arg + "?}" + s;
      return "{" + used.splice(hit, 1)[0].i + "}" + s;
    }).join("");
  }
  const scope = [];                       // are we in code that runs once, when the page loads?
  function record(n, p, en) {
    const key = keyOf(p.cooked);
    entries.push({ key, line: at(n), args: p.args, ...(en != null ? { en } : {}) });
    if (!scope.some((f) => f === "call")) once.push({ key, line: at(n) });
  }
  const edits = (n, inner) => {           // the source of n with its children's rewrites applied
    inner.sort((a, b) => a.start - b.start);
    let out = "", pos = n.start;
    for (const e of inner) { out += src.slice(pos, e.start) + e.text; pos = e.end; }
    return out + src.slice(pos, n.end);
  };
  function children(n) {
    const kids = [];
    for (const k of Object.keys(n)) {
      if (k === "loc") continue;
      const v = n[k];
      if (Array.isArray(v)) for (const x of v) { if (x && typeof x.type === "string") kids.push([k, x]); }
      else if (v && typeof v.type === "string") kids.push([k, v]);
    }
    return kids;
  }
  function data(n) { skipped.push({ text: isStr(n) ? n.value : src.slice(n.start, n.end), line: at(n) }); }
  function matched(n, parent, field) {     // is this string compared or looked up?
    if (parent.type === "BinaryExpression" && COMPARE.has(parent.operator)) return true;
    if (parent.type === "SwitchCase" && field === "test") return true;
    if ((parent.type === "Property" || parent.type === "MemberExpression") && (field === "key" || field === "property")) return true;
    if (parent.type === "CallExpression" && field === "arguments") {
      const name = parent.callee.type === "Identifier" ? parent.callee.name : parent.callee.property?.name;
      if (MATCHERS.has(name)) return true;
      if ((name === "replace" || name === "replaceAll") && parent.arguments[0] === n) return true;
    }
    return parent.type === "NewExpression" && parent.callee.name === "RegExp";
  }
  function keep(n) {                       // record the strings inside n, change nothing
    if (isStr(n) && CJK.test(n.value)) entries.push({ key: n.value, line: at(n), args: [] });
    for (const [, kid] of children(n)) keep(kid);
    return src.slice(n.start, n.end);
  }
  function walk(n, parent = { type: "" }, field = "") {
    if (asKeys.length && n.type !== "Program" && marked(asKeys, n)) return keep(n);
    if (skips.length && n.type !== "Program" && isSkip(n)) { if (isText(n)) data(n); return src.slice(n.start, n.end); }
    if (isTagged(n)) {
      const p = pieces(n, 0);
      if (CJK.test(p.cooked.join(""))) record(n, p);
      return emit(p) === src.slice(n.start, n.end) ? src.slice(n.start, n.end) : edits(n, n.quasi.expressions.map((x) => ({ start: x.start, end: x.end, text: walk(x) })));
    }
    if (isDual(n) || isText(n) || (n.type === "BinaryExpression" && n.operator === "+")) {
      const parts = operands(n), mine = parts.length > 1 || isText(n) || isDual(n);
      const chinese = parts.some((x) => quoted(x) || isDual(x) || isTagged(x));
      if (mine && chinese) {
        if (matched(n, parent, field)) { data(n); return src.slice(n.start, n.end); }
        if (isDual(n) && !n.arguments.every((a) => operands(a).some(isText))) {
          const [zh, en] = n.arguments;      // localCopy(cond ? "中" : "文", cond ? "a" : "b"), localCopy(d.text, d.text_en)
          if (zh.type === "ConditionalExpression" && en.type === "ConditionalExpression") {
            return branch(zh, en);
          }
          problems.push({ line: at(n), text: src.slice(n.start, n.end) });
          return src.slice(n.start, n.end);
        }
        if (parts.length === 1 || !hasComment(n.start, n.end)) {
          const p = pieces(n, 0);
          const complete = parts.every((x) => !quoted(x)) && parts.some(isDual);
          record(n, p, complete ? english(n, p) : undefined);
          return emit(p);
        }
      }
    }
    // A table of labels made while the page loads: $t.live() makes it again when the language is switched.
    if (n.type === "VariableDeclarator" && n.init && !scope.includes("call") && (["ObjectExpression", "ArrayExpression"].includes(n.init.type)
        || n.init.type === "NewExpression" && ["Map", "Set"].includes(n.init.callee.name))) {
      const had = once.length, init = walk(n.init, n, "init");
      if (once.length > had) {
        once.length = had;
        return src.slice(n.start, n.init.start) + TAG + ".live(() => " + (n.init.type === "ObjectExpression" ? "(" + init + ")" : init) + ")";
      }
    }
    const fn = /Function/.test(n.type);
    if (fn) scope.push(parent.type === "CallExpression" && field === "callee" && !n.async ? "once" : "call");
    const inner = [];
    for (const [k, kid] of children(n)) {
      if (kid.type === "TemplateElement") continue;
      const text = walk(kid, n, k);
      if (text !== src.slice(kid.start, kid.end)) inner.push({ start: kid.start, end: kid.end, text });
    }
    if (fn) scope.pop();
    if (n.type === "Property" && n.shorthand) return src.slice(n.start, n.end);
    return edits(n, inner);
  }
  function branch(zh, en) {
    const one = (a, b) => {
      if (a.type === "ConditionalExpression" && b.type === "ConditionalExpression") return branch(a, b);
      if (!operands(a).some(isText) || !operands(b).some(isText)) {
        problems.push({ line: at(a), text: src.slice(a.start, a.end) + " / " + src.slice(b.start, b.end) });
        return walk(a);
      }
      const p = pieces(a, 0);
      record(a, p, english(b, p));
      return CJK.test(p.cooked.join("")) ? emit(p) : src.slice(a.start, a.end);
    };
    return walk(zh.test) + " ? " + one(zh.consequent, en.consequent) + " : " + one(zh.alternate, en.alternate);
  }
  return { code: walk(ast), entries, skipped, once, problems };
}

if (process.argv[1] && import.meta.url === new URL("file://" + process.argv[1]).href) {
  const input = JSON.parse(readFileSync(0, "utf8"));
  process.stdout.write(JSON.stringify(input.map(({ src, dual }) => transform(src, { dual: new Set(dual || []) }))));
}
