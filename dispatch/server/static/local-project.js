// an earlier change-WEB. Only the opaque server binding survives a reload. Never persist files, paths or handles.
"use strict";
window.roanLocalProject = function ({ $, el, api, queueLabels, uploadOne, fmtSize, projectLabel, account, project, submitted, adminView, ask, fmtTime, beforeSend }) {
  const endpoint = "/v1/me/local-snapshot";
  const turns = endpoint + "/turns";
  const maxFiles = 2000, maxFile = 1 << 20, maxBytes = 12 << 20;
  const encoder = new TextEncoder(), decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const byteSize = text => encoder.encode(text).length;
  const id = () => [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, "0")).join("");
  const validId = key => typeof key === "string" && /^[a-f0-9]{32}$/.test(key);
  const limits = () => $t`仅支持已保存的 UTF-8 文本。每个文件上限 1 MiB，快照上限 12 MiB、2,000 个文件。`;
  const manual = () => $t`请下载 JSON 变更包，核对后手动应用到本地。`;
  const pending = new Set(["queued", "leased", "running"]);
  const states = $t.live(() => ({ queued: $t`排队中`, leased: $t`准备中`, running: $t`运行中`, succeeded: $t`已完成`, cancelled: $t`已取消`, failed: $t`失败` }));
  const disabled = () => $t`本地接入未开放，仍可查看已交付的变更。`;
  const support = name => endpoint + (name ? "?project=" + encodeURIComponent(name) : "");
  const sameAccount = user => user && user.epoch === account()?.epoch && user.email === account()?.email;
  async function enabled(name) {
    try {
      const state = await api(support(name));
      return state.version === 1 && typeof state.enabled === "boolean" ? state.enabled : null;
    } catch { return null; }
  }

  // Mirror the sender restrictions for the preview. The server and worker independently check the data.
  const excluded = /^(node_modules|vendor|dist|build|target|out|coverage|__pycache__|venv|env)$/i;
  const secret = /(^|[._-])(credentials?|secrets?|tokens?|passwords?|id_rsa|id_ed25519|id_ecdsa|id_dsa|private[._-]?key)([._-]|$)|\.(pem|key|p12|pfx|jks|keystore|env)$/i;
  const device = /^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(\.|$)/i;
  const unsafeText = s => s.includes("\0") || /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/i.test(s);
  function filter(path) {
    const parts = path.split("/");
    if (parts.length > 64) return $t`目录超过 64 层`;
    for (const part of parts) {
      if (!part || /[<>:"\\|?*\x00-\x1f\x7f]|[. ]$/.test(part) || byteSize(part) > 255 || device.test(part)) return $t`不支持该文件名`;
      if (part.startsWith(".")) return $t`隐藏项`;
      if (excluded.test(part)) return $t`依赖或生成目录`;
      if (secret.test(part)) return $t`疑似敏感文件`;
    }
    return "";
  }
  function folder(files) {
    const path = files[0]?.webkitRelativePath || "";
    const name = path.split("/")[0];
    if (!name || !path.includes("/") || filter(name) || files.some(f => !f.webkitRelativePath.startsWith(name + "/")))
      throw new Error($t`请选择普通项目目录，避开隐藏目录、依赖目录和敏感目录。`);
    return name;
  }
  function checkPaths(paths) {
    const seen = new Set(paths.map(p => p.normalize("NFC").toLowerCase()));
    if (seen.size !== paths.length) throw new Error($t`文件重名，请检查大小写和字符差异。`);
    for (const name of seen) {
      const parts = name.split("/");
      if (parts.some((_, i) => i && seen.has(parts.slice(0, i).join("/"))))
        throw new Error($t`目录与文件重名，请检查 ${name}`);
    }
  }

  // Only positive rules from visible .gitignore files can remove files. Never re-include a sensitive file.
  // Use a conservative subset of glob syntax, with no evaluation of arbitrary regular expressions.
  async function ignoreRules(entries) {
    const rules = [];
    for (const { path, file } of entries) {
      const base = path.slice(0, path.lastIndexOf("/") + 1);
      if (path !== base + ".gitignore" || (base && filter(base.slice(0, -1)))) continue;
      if (file.size > maxFile) throw new Error($t`忽略规则过大，请选择更小的项目目录。`);
      let text;
      try { text = decoder.decode(await file.arrayBuffer()); }
      catch { throw new Error($t`无法读取 ${path}，请检查权限和 UTF-8 编码。`); }
      for (let pattern of text.replace(/^\uFEFF/, "").split(/\r?\n/)) {
        pattern = pattern.trimEnd();
        if (!pattern || pattern.startsWith("#") || pattern.startsWith("!")) continue;
        if (pattern.length > 512 || rules.length >= 2000) throw new Error($t`忽略规则过多或过长，请先选择子目录。`);
        const anchored = pattern.replace(/\/$/, "").includes("/");
        const glob = pattern.replace(/^\//, "").replace(/\/$/, "").replace(/\\(.)/g, "$1");
        if (!glob) continue;
        // A wider exclusion is safe. Collapse complex glob tails instead of constructing backtracking chains.
        const chunks = glob.split(/(\*\*\/|\*\*|\*|\?|\[[^\]]+\])/);
        const source = chunks.slice(0, 7).map(part => {
          if (part === "**/") return "(?:.*/)?";
          if (part === "**") return ".*";
          if (part === "*") return "[^/]*";
          if (part === "?" || part.startsWith("[")) return "[^/]";
          return part.replace(/[.*+?^$(){}|[\]\\]/g, "\\$&");
        }).join("") + (chunks.length > 7 ? ".*" : "");
        rules.push({ base, re: new RegExp((anchored ? "^" : "(?:^|/)") + source + "(?:/|$)", "iu") });
      }
    }
    return rules;
  }
  async function scan(list, active) {
    const name = folder(list);
    const files = [], skipped = [];
    const entries = list.map(file => ({ file, path: file.webkitRelativePath.slice(name.length + 1) }));
    const rules = await ignoreRules(entries);
    let total = 0;
    for (const { file, path } of entries) {
      if (!active()) return;
      let reason = filter(path);
      if (!reason && rules.some(({ base, re }) => path.startsWith(base) && re.test(path.slice(base.length)))) reason = $t`忽略规则`;
      if (!reason && file.size > maxFile) reason = $t`超过 1 MiB`;
      let text;
      if (!reason) {
        try {
          text = decoder.decode(await file.arrayBuffer());
          if (unsafeText(text)) reason = $t`二进制或疑似私钥`;
        } catch { reason = $t`无法读取 UTF-8 文本`; }
      }
      if (reason) skipped.push([path, reason]);
      else {
        files.push({ path, text });
        total += file.size;
        if (files.length > maxFiles || total > maxBytes) throw new Error($t`快照超限，请选择更小的文件夹。${limits()}`);
      }
    }
    checkPaths(files.map(f => f.path));
    return { name, files, skipped };
  }

  function prepare(files) {
    const snapshot = { version: 1, id: id(), files };
    const file = new File([JSON.stringify(snapshot)], "roan-local-v1.json", { type: "application/json" });
    const largest = files.reduce((n, f) => Math.max(n, byteSize(f.text)), 0);
    if (!files.length) throw new Error($t`暂无可提交的文件，请重新选择文件夹。`);
    if (file.size > maxBytes || files.length > maxFiles || largest > maxFile) throw new Error($t`快照超限。${limits()}`);
    return { file, snapshotInfo: { snapshot_file_count: files.length, snapshot_max_file_bytes: largest } };
  }
  const asMap = files => new Map(files.map(({ path, text }) => [path, text]));
  function apply({ input, output }) {
    if (!input || !output || input.version !== 1 || output.version !== 1 || input.id !== output.id || !validId(input.id)
        || !Array.isArray(input.files) || !Array.isArray(output.changes)) throw new Error($t`变更包与快照不匹配，请重新上传。`);
    const files = asMap(input.files);
    checkPaths(output.changes.map(f => f.path));
    for (const { path, text } of output.changes) {
      if (filter(path) || (text !== null && (typeof text !== "string" || unsafeText(text)))) throw new Error($t`变更包中存在不支持的文件。`);
      if (text === null) files.delete(path); else files.set(path, text);
    }
    checkPaths([...files.keys()]);
    return [...files].map(([path, text]) => ({ path, text }));
  }
  function cumulative(first, latest) {
    const before = asMap(first.input.files), after = asMap(latest);
    const changes = [];
    for (const path of new Set([...before.keys(), ...after.keys()])) {
      if (before.get(path) !== after.get(path)) changes.push({ path, text: after.get(path) ?? null });
    }
    return { version: 1, id: first.input.id, changes };
  }

  const button = (text, onclick, attrs) => el("button", { type: "button", onclick, ...attrs }, text);
  const note = (text, cls = "") => el("div", { class: "wbLabel " + cls }, text);
  const heading = el("h2", { id: "lpHeading" });
  const chooser = el("input", { type: "file", id: "lpFiles", webkitdirectory: "", multiple: true, hidden: true });
  const pick = button("", () => chooser.click(), { id: "lpPick" });
  const done = button("", () => close());
  const body = el("div", { id: "lpBody" });
  const message = el("div", { id: "lpMessage", class: "wbLabel", role: "status" });
  const prompt = el("textarea", { id: "lpPrompt", rows: 3 });
  const submit = button("", () => send(current), { id: "lpSend", class: "primary" });
  const action = el("div", { class: "wbLine" }, message, submit);
  const dialog = el("dialog", { id: "lpDialog", class: "wbPanel", "aria-labelledby": "lpHeading" },
    el("header", { class: "wbLine" }, heading, chooser, pick, done), body, el("footer", {}, prompt, action));
  document.body.append(dialog);
  $t.now(() => {
    pick.textContent = $t`选择文件夹`; done.textContent = $t`关闭`; submit.textContent = $t`上传并提交`;
    prompt.setAttribute("aria-label", $t`本地项目任务说明`);
    prompt.placeholder = $t`描述任务要求，例如为首页添加搜索框。`;
  });
  let current = null, settingsSeq = 0, createSeq = 0, openSeq = 0;
  const storageKey = (user, name) => "roan-local-v1:" + JSON.stringify([user.email, name]);
  function remembered(user, name) {
    try {
      const key = localStorage.getItem(storageKey(user, name));
      if (validId(key)) return key;
    } catch { /* Browser storage is optional. */ }
    return null;
  }
  function active(ctx) {
    const user = account();
    return ctx === current && dialog.open && user?.epoch === ctx.user.epoch && user.email === ctx.user.email && project() === ctx.project;
  }
  function close() {
    openSeq++;
    if (current) {
      clearTimeout(current.timer);
      current.controller.abort();
      if (current.upload) {
        current.upload.removed = true;
        current.upload.xhr?.abort();
      }
    }
    current = null;
    dialog.close();
    chooser.value = prompt.value = message.textContent = heading.textContent = "";
    body.replaceChildren();
  }
  dialog.oncancel = e => { e.preventDefault(); if (!done.disabled) close(); };
  function say(text, error = false) {
    message.className = error ? "err" : "wbLabel";
    message.textContent = text;
  }
  function controls(ctx) {
    done.disabled = !!ctx.sending;
    pick.hidden = ctx.readOnly;
    pick.disabled = !!ctx.sending || !!ctx.scanning;
    pick.textContent = ctx.binding || ctx.prepared ? $t`重新选择` : $t`选择文件夹`;
    prompt.hidden = submit.hidden = ctx.readOnly || !ctx.prepared;
    prompt.readOnly = !!ctx.sending;
    submit.disabled = ctx.readOnly || !ctx.prepared || !prompt.value.trim() || !!ctx.sending;
    submit.textContent = ctx.binding ? $t`上传并继续` : $t`上传并提交`;
  }
  prompt.oninput = () => controls(current);
  function entries(title, items, expanded = false) {
    const list = el("ul", { class: "lpList" });
    const details = el("details", { open: expanded }, el("summary", {}, title + " · " + items.length), list);
    // Large dependency trees can contain many thousands of filtered files. Render only requested rows.
    let offset = 0;
    const more = button($t`显示更多`, page);
    function page() {
      for (const [path, info] of items.slice(offset, offset + 100)) list.append(el("li", {}, path, el("span", {}, info)));
      offset += 100;
      if (offset < items.length) details.append(more); else more.remove();
    }
    details.ontoggle = () => { if (!offset && details.open) page(); };
    if (expanded) page();
    return details;
  }
  async function preview(ctx, files) {
    ctx.scanning = true;
    say($t`正在筛选本地文件`);
    controls(ctx);
    try {
      const scanned = await scan(files, () => active(ctx));
      if (!active(ctx)) return;
      ctx.name = scanned.name;
      body.replaceChildren(el("h3", {}, ctx.name), note($t`目录授权仅限本次选择。请核对清单，避免上传敏感文件。`),
        entries($t`将上传`, scanned.files.map(f => [f.path, fmtSize(byteSize(f.text))]), true),
        entries($t`已过滤`, scanned.skipped), note(limits()));
      ctx.prepared = prepare(scanned.files);
      say($t`快照 ${fmtSize(ctx.prepared.file.size)} · 待确认`);
    } catch (e) {
      if (active(ctx)) say(e.message, true);
    } finally {
      if (active(ctx)) { ctx.scanning = false; controls(ctx); }
    }
  }
  function download(pack) {
    const url = URL.createObjectURL(new Blob([JSON.stringify(pack)], { type: "application/json" }));
    const a = el("a", { href: url, download: "roan-changes-v1.json" });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }
  function changes(input, output) {
    const original = asMap(input.files);
    const group = el("div", { class: "wbStack" });
    const counts = { [$t`新增`]: 0, [$t`修改`]: 0, [$t`删除`]: 0 };
    for (const { path, text } of output.changes) {
      const kind = text === null ? $t`删除` : original.has(path) ? $t`修改` : $t`新增`;
      counts[kind]++;
      const row = el("details", {}, el("summary", {}, kind + " · " + path));
      row.ontoggle = () => {
        if (!row.open || row.children.length > 1) return;
        if (original.has(path)) row.append(note($t`修改前`), el("pre", { class: "lpBefore" }, original.get(path)));
        if (text !== null) row.append(note($t`修改后`), el("pre", { class: "lpAfter" }, text));
      };
      group.append(row);
    }
    group.prepend(el("strong", {}, Object.entries(counts).map(([kind, n]) => kind + " " + n).join(" · ")));
    return group;
  }
  const route = (ctx, version) => turns + "/" + encodeURIComponent(ctx.binding) + (version ? "/files" : "")
    + "?project=" + encodeURIComponent(ctx.project) + (version ? "&version=" + encodeURIComponent(version) : "");
  const get = (ctx, version) => api(route(ctx, version), { signal: ctx.controller.signal });
  function report(ctx, e) {
    if (!active(ctx)) return;
    if (e.code === "LOCAL_SNAPSHOT_DISABLED") {
      ctx.readOnly = true;
      $("#lpSetting").hidden = true;
      controls(ctx);
      say(disabled());
      return;
    }
    if (e.status === 403 || e.status === 404 || e.code === "LOCAL_SNAPSHOT_STALE") {
      ctx.prepared = null;
      controls(ctx);
      if (e.status === 403) body.replaceChildren();
      say($t`权限或快照版本失效，请重新选择文件夹。`, true);
    } else say(e.message || $t`加载失败，请重试。`, true);
  }
  async function showFiles(ctx, turn, panel, latest, first, resumeStatus) {
    panel.replaceChildren(note($t`正在核对快照和变更包`));
    try {
      const pair = await get(ctx, turn.version);
      if (!active(ctx) || !panel.isConnected) return;
      const files = apply(pair);
      const tools = el("div", { class: "lpActions" }, button($t`下载本轮变更包`, () => download(pair.output)));
      panel.replaceChildren(changes(pair.input, pair.output), tools, note(manual()));
      if (!latest) return;
      if (first.version !== turn.version) {
        const all = button($t`下载累计变更包`, async () => {
          all.disabled = true;
          try {
            const initial = await get(ctx, first.version);
            if (!active(ctx) || !panel.isConnected) return;
            const pack = cumulative(initial, files);
            try { checkPaths(pack.changes.map(c => c.path)); }
            catch { throw new Error($t`累计变更存在路径冲突，请按顺序下载各轮变更包。`); }
            if (pack.changes.length > maxFiles || byteSize(JSON.stringify(pack)) > maxBytes)
              throw new Error($t`累计变更超限，请按顺序下载各轮变更包。`);
            download(pack);
          } catch (e) { if (active(ctx)) say(e.message, true); }
          finally { all.disabled = false; }
        });
        tools.append(all);
        panel.append(note($t`首次应用请选择累计包。已应用上一轮变更时，请选本轮包。`));
      }
      if (!ctx.readOnly) {
        ctx.prepared = prepare(files);
        ctx.version = turn.version;
      }
      if (ctx.readOnly) say(disabled());
      else if (resumeStatus) say($t`本轮${resumeStatus}，继续对话将使用上一轮成功结果。`, true);
      else say($t`继续对话将上传本轮修改后的快照。`);
      controls(ctx);
    } catch (e) {
      if (!active(ctx) || !panel.isConnected) return;
      const err = note(e.message, "lpWarn");
      if (!panel.querySelector(".lpActions")) panel.replaceChildren(err, button($t`重新加载变更`, () => showFiles(ctx, turn, panel, latest, first, resumeStatus)));
      else panel.append(err);
      if (latest) report(ctx, e);
    }
  }
  async function refresh(ctx) {
    clearTimeout(ctx.timer);
    try {
      const data = await get(ctx);
      if (!active(ctx)) return;
      if (data.project !== ctx.project || data.binding !== ctx.binding || !data.history?.length || !validId(data.version))
        throw new Error($t`无法确认会话归属或版本，请重新选择文件夹。`);
      ctx.name = data.name;
      const latest = data.history[data.history.length - 1];
      if (latest.version !== data.version) throw new Error($t`会话版本不一致，请重新上传。`);
      const recovering = data.outputs_delivery === "pending";
      const status = recovering ? $t`变更包补传中` : states[data.status] || data.status;
      if (recovering || pending.has(data.status)) {
        const task = data.status === "queued" && await api("/v1/tasks/" + encodeURIComponent(latest.id),
          { signal: ctx.controller.signal }).catch(() => null);
        if (!active(ctx)) return;
        ctx.timer = setTimeout(() => refresh(ctx), 4000);
        say(task?.queue_reason === "sandbox_unavailable" ? status + " · " + queueLabels.sandbox_unavailable
          : $t`${status} · 关闭后可从项目设置返回`);
        if (ctx.lastStatus === status) return;
        ctx.lastStatus = status;
      }
      body.replaceChildren(el("h3", {}, $t`${data.name} · ${data.history.length} 轮对话`));
      for (const turn of data.history) {
        const panel = el("div", { class: "wbStack" });
        const article = el("article", { class: "wbStack" },
          note((states[turn.status] || turn.status) + " · " + turn.id), el("div", { class: "lpAsk" }, turn.prompt),
          turn.final_text && el("div", { class: "lpReply" }, turn.final_text),
          turn.error_msg && note(turn.error_msg, "lpWarn"),
          Array.isArray(turn.local_snapshot_skipped) && turn.local_snapshot_skipped.length
            ? note($t`已跳过以下文件：${turn.local_snapshot_skipped.join($t`、`)}`, "lpWarn") : null,
          panel);
        body.append(article);
        if (turn === latest && recovering) panel.append(note($t`变更包补传完成后自动加载差异。`));
        else if (turn.status === "succeeded") {
          if (turn === latest) {
            say($t`正在加载最近一轮变更…`);
            await showFiles(ctx, turn, panel, true, data.history[0]);
            if (!active(ctx)) return;
          } else panel.append(button($t`查看本轮变更`, () => showFiles(ctx, turn, panel, false)));
        } else if (turn === latest && !pending.has(data.status)) {
          const previous = data.history.filter(t => t.status === "succeeded").at(-1);
          if (["failed", "cancelled"].includes(data.status) && validId(data.resume_version) && previous?.version === data.resume_version) {
            article.insertBefore(note($t`本轮${status}。以下变更来自上一轮成功结果 · ${previous.id}`, "lpWarn"), panel);
            say($t`正在加载上一轮成功结果…`);
            await showFiles(ctx, previous, panel, true, data.history[0], status);
            if (!active(ctx)) return;
          } else say(status + (previous ? $t`。请下载并手动应用之前的变更，再重新选择文件夹。` : $t`。请查看任务详情或重新选择文件夹。`), true);
        }
        if (turn === latest) article.scrollIntoView({ block: "start" });
      }
    } catch (e) {
      if (!active(ctx)) return;
      report(ctx, e);
      body.append(button($t`重新加载对话`, e => { e.currentTarget.remove(); refresh(ctx); }));
    }
  }

  async function send(ctx) {
    const text = prompt.value.trim();
    if (!ctx || !active(ctx) || ctx.readOnly || ctx.sending || !ctx.prepared || !text) return;
    if (beforeSend && !beforeSend()) return;
    ctx.sending = true;
    controls(ctx);
    try {
      say($t`正在检查可用工位`);
      const available = await api(support(ctx.project), { signal: ctx.controller.signal });
      if (!active(ctx)) return;
      if (available.version !== 1) throw new Error($t`本地项目协议版本不一致，请刷新页面后重试。`);
      if (available.enabled !== true || ctx.readOnly) return report(ctx, { code: "LOCAL_SNAPSHOT_DISABLED" });
      if (available.available !== true) throw new Error($t`暂无支持本地项目的在线工位，请稍后重试。`);
      if (!ctx.uploaded) {
        const f = ctx.upload = { file: ctx.prepared.file,
          snapshotInfo: { ...ctx.prepared.snapshotInfo, snapshot_project: ctx.project }, pct: 0, onTick: () => {
          if (active(ctx)) say(f.phase + " " + Math.round(f.pct * 100) + "%");
        } };
        await uploadOne(f, {});
        if (!active(ctx) || ctx.readOnly) return;
        ctx.uploaded = f.att.id;
      }
      if (ctx.retry?.prompt !== text) ctx.retry = { prompt: text, idempotency_key: id() };
      say($t`正在提交任务`);
      const result = await api(turns, { method: "POST", signal: ctx.controller.signal, body: {
        project: ctx.project, attachment_id: ctx.uploaded, ...ctx.retry,
        ...(ctx.binding ? { binding: ctx.binding, version: ctx.version } : { name: ctx.name }),
      } });
      if (!active(ctx)) return;
      if (!validId(result.binding) || !validId(result.version) || result.project !== ctx.project || (ctx.binding && result.binding !== ctx.binding))
        throw new Error($t`任务回执异常，请重新提交同一条消息。`);
      ctx.binding = result.binding;
      ctx.prepared = ctx.upload = ctx.uploaded = ctx.retry = ctx.lastStatus = null;
      try { localStorage.setItem(storageKey(ctx.user, ctx.project), ctx.binding); }
      catch { /* Tasks remain available from the workbench even without local storage. */ }
      prompt.value = "";
      body.replaceChildren(note($t`已提交任务 · ${result.id}`));
      settings(ctx.project);
      submitted();
      refresh(ctx);
    } catch (e) {
      report(ctx, e);
    } finally {
      if (active(ctx)) { ctx.sending = false; controls(ctx); }
    }
  }

  async function open(name, files, binding) {
    const user = account();
    if (!user || !name || project() !== name) return;
    const seq = ++openSeq, allowed = await enabled(name);
    if (seq !== openSeq || !sameAccount(user) || project() !== name) return;
    if (!allowed && !binding) {
      $("#lpSetting").hidden = true;
      await ask($t`本地项目`, $t`本地接入未开放或权限无法确认，文件未上传。`, $t`确定`);
      return;
    }
    close();
    const ctx = current = { user, project: name, readOnly: !allowed, controller: new AbortController(), binding: files ? null : binding || remembered(user, name) };
    heading.textContent = $t`本地项目 · ${projectLabel(name)}`;
    body.replaceChildren(note($t`选择文件夹后可预览清单，确认提交时上传。`), note(limits()), note(manual()));
    controls(ctx);
    dialog.showModal();
    if (files) preview(ctx, files);
    else if (ctx.binding) { say($t`正在加载本地对话…`); refresh(ctx); }
  }
  chooser.onchange = () => {
    const files = [...chooser.files];
    chooser.value = "";
    if (!current || !active(current) || current.readOnly || !files.length) return;
    if (current.binding && !window.confirm($t`选择新文件夹并开启新对话？首次提交后将切换至新对话，原任务和变更包可在工作台查看。`)) return;
    open(current.project, files);
  };
  async function settings(name, visible = true) {
    const user = account(), seq = ++settingsSeq;
    if (current && (!active(current) || (name && name !== current.project))) close();
    const entry = $("#lpSetting");
    // The workbench updates every four seconds. Only check rollout while the entry or dialog is on screen.
    if (!name || !user || project() !== name || (!visible && !current)) {
      entry.hidden = true;
      return;
    }
    if (entry.dataset.project !== name) entry.hidden = true;
    entry.dataset.project = name;
    const allowed = await enabled(name);
    if (seq !== settingsSeq || !sameAccount(user) || project() !== name) return;
    entry.hidden = !allowed;
    if (!allowed) {
      if (allowed === false && current && active(current) && !current.readOnly) report(current, { code: "LOCAL_SNAPSHOT_DISABLED" });
      return;
    }
    $("#lpOpen").textContent = remembered(user, name) ? $t`查看对话` : $t`选择文件夹`;
    $("#lpOpen").onclick = () => open(name);
  }

  const newFiles = $("#lpNewFiles");
  function clearSelection() {
    newFiles.value = "";
    $("#lpSelection").textContent = $t`创建后可预览清单，提交时上传文件。`;
    $("#lpNewPick").textContent = $t`选择文件夹`;
    $("#lpClear").hidden = true;
  }
  $("#lpClear").onclick = clearSelection;
  $("#lpNewPick").onclick = () => newFiles.click();
  $("#wbCreateDlg").addEventListener("close", () => { createSeq++; clearSelection(); $("#lpCreate").hidden = true; });
  newFiles.onchange = () => {
    try {
      const name = folder([...newFiles.files]);
      $("#lpSelection").textContent = $t`${name} · ${newFiles.files.length} 个候选文件，创建后可预览`;
      $("#lpNewPick").textContent = $t`重新选择`;
      $("#lpClear").hidden = false;
    } catch (e) {
      clearSelection();
      $("#lpSelection").textContent = e.message;
    }
  };

  // Keep the settings and redacted task controls separate: closing intake must not prevent cancellation.
  const configPath = "/v1/settings/local-snapshot", toggle = $("#lpEnabled"), scope = $("#lpScope");
  const choices = $("#lpProjects"), save = $("#lpSave"), hint = $("#lpAdminHint");
  const rows = $("#lpActive"), status = $("#lpActiveHint"), refreshTasks = $("#lpActiveRefresh");
  let config, configSeq = 0, tasksSeq = 0;
  const selected = () => [...choices.querySelectorAll("input:checked")].map(input => input.value);
  function pendingConfig() {
    if (!toggle.checked) return { enabled: false, projects: config.projects };
    return { enabled: true, projects: scope.value === "all" ? [] : selected() };
  }
  function syncConfig() {
    const limited = scope.value === "selected";
    $("#lpScopeField").hidden = !toggle.checked;
    choices.hidden = !toggle.checked || !limited;
    const candidate = pendingConfig();
    const invalid = candidate.enabled && limited && !candidate.projects.length;
    const changed = config.enabled !== candidate.enabled || config.projects.length !== candidate.projects.length
      || config.projects.some(p => !candidate.projects.includes(p));
    save.disabled = !changed || invalid;
    hint.classList.remove("err");
    hint.textContent = invalid ? $t`请至少选择一个项目。` : changed ? $t`有未保存的更改` : !config.enabled ? $t`已关闭‖功能开关`
      : limited ? $t`已对 ${config.projects.length} 个项目开放` : $t`已对全部项目开放`;
  }
  function resetAdmin() {
    configSeq++; tasksSeq++;
    config = null;
    $("#lpAdmin").hidden = true;
    toggle.checked = false;
    toggle.disabled = save.disabled = true;
    $("#lpScopeField").hidden = choices.hidden = $("#lpReload").hidden = true;
    choices.replaceChildren();
    rows.replaceChildren();
    hint.textContent = status.textContent = "";
  }
  async function loadConfig(body) {
    const view = adminView(), seq = ++configSeq;
    if (view == null) return;
    const valid = () => view === adminView() && seq === configSeq;
    toggle.disabled = scope.disabled = save.disabled = true;
    for (const input of choices.querySelectorAll("input")) input.disabled = true;
    $("#lpReload").hidden = true;
    hint.textContent = body ? $t`保存中` : $t`加载中…`;
    try {
      const [data, catalog] = await Promise.all([
        api(configPath, body ? { method: "PUT", body } : {}),
        body ? null : api("/v1/projects"),
      ]);
      if (!valid()) return;
      if (typeof data.enabled !== "boolean" || !Array.isArray(data.projects)) throw new Error();
      config = data;
      if (catalog) {
        const names = new Map(catalog.projects.filter(p => !p.archived).map(p => [p.name, p.display_name || projectLabel(p.name)]));
        for (const key of data.projects) if (!names.has(key)) names.set(key, $t`${key}（已归档或不可用）`);
        choices.replaceChildren(...[...names].map(([key, label]) =>
          el("label", { title: key }, el("input", { type: "checkbox", value: key }), label)));
        if (!names.size) choices.append($t`暂无可选项目`);
      }
      toggle.checked = data.enabled;
      scope.value = data.enabled && !data.projects.length ? "all" : "selected";
      for (const input of choices.querySelectorAll("input")) {
        input.disabled = false;
        input.checked = data.projects.includes(input.value);
      }
      toggle.disabled = scope.disabled = false;
      syncConfig();
    } catch {
      if (!valid()) return;
      hint.classList.add("err");
      hint.textContent = body ? $t`无法确认保存结果，请重新加载。` : $t`设置加载失败，请重试。`;
      $("#lpReload").hidden = false;
    }
  }
  toggle.onchange = scope.onchange = choices.onchange = syncConfig;
  $("#lpReload").onclick = () => loadConfig();
  save.onclick = () => { if (!save.disabled) loadConfig(pendingConfig()); };

  async function loadActive() {
    const view = adminView(), seq = ++tasksSeq;
    if (view == null) return;
    const valid = () => view === adminView() && seq === tasksSeq;
    refreshTasks.disabled = true;
    rows.replaceChildren();
    status.textContent = $t`加载中…`;
    try {
      const { tasks } = await api("/v1/admin/local-snapshot/active");
      if (!valid()) return;
      status.textContent = tasks.length ? $t`本地任务 · ${tasks.length} 个` : $t`暂无待完成的本地任务`;
      for (const task of tasks) {
        const label = projectLabel(task.project) + " · " + (task.status === "queued" ? $t`排队中` : $t`运行中`);
        const stop = button($t`取消任务`, async () => {
          if (!valid() || !await ask($t`取消本地任务？`, $t`${label}\n${task.id}\n取消后，任务将停止运行或退出队列。`, $t`取消任务`, true) || !valid()) return;
          stop.disabled = true;
          try {
            await api("/v1/tasks/" + encodeURIComponent(task.id) + "/cancel", { method: "POST" });
            if (valid()) loadActive();
          } catch {
            if (valid()) { status.textContent = $t`无法确认取消结果，请刷新。`; stop.disabled = false; }
          }
        }, { class: "danger" });
        rows.append(el("div", { class: "relayRow" }, el("div", {}, label, el("small", {},
          [task.id, task.worker_id, fmtTime(task.created_at)].filter(Boolean).join(" · "))), stop));
      }
    } catch {
      if (valid()) status.textContent = $t`本地任务加载失败，请刷新。`;
    } finally { if (valid()) refreshTasks.disabled = false; }
  }
  refreshTasks.onclick = loadActive;
  return {
    settings,
    resetAdmin,
    showAdmin() {
      resetAdmin();
      if (adminView() == null) return;
      $("#lpAdmin").hidden = false;
      loadConfig();
      loadActive();
    },
    historyButton(task) {
      if (!account() || !task.local_snapshot || !validId(task.local_binding) || task.project !== project()) return null;
      return button($t`打开本地项目对话`, () => open(task.project, null, task.local_binding));
    },
    async startCreate() {
      const user = account(), seq = ++createSeq;
      clearSelection();
      $("#lpCreate").hidden = true;
      if (user && await enabled() && sameAccount(user) && seq === createSeq && $("#wbCreateDlg").open)
        $("#lpCreate").hidden = false;
    },
    created(name) { if (!$("#lpCreate").hidden && newFiles.files.length) open(name, [...newFiles.files]); },
    reset() {
      settingsSeq++; createSeq++;
      close(); clearSelection(); $("#lpSetting").hidden = $("#lpCreate").hidden = true;
    },
  };
};
