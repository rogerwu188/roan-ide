  // Inserted inside the admin page's closure. All assets are local. No persistent session storage.
  const webTerminal = (() => {
    const bytes = text => new TextEncoder().encode(text);
    const decode = text => Uint8Array.from(atob(text), c => c.charCodeAt(0));
    const encode = data => btoa(String.fromCharCode(...new Uint8Array(data)));
    function params(direction, number) {
      const iv = new DataView(new ArrayBuffer(12));
      iv.setUint32(0, direction); iv.setBigUint64(4, BigInt(number));
      return {name: "AES-GCM", iv};
    }
    async function sessionKey(pair, peer, id) {
      const algo = {name: "ECDH", namedCurve: "P-256"};
      const other = await crypto.subtle.importKey("raw", decode(peer), algo, false, []);
      const secret = await crypto.subtle.deriveBits({name: "ECDH", public: other}, pair.privateKey, 256);
      const material = await crypto.subtle.importKey("raw", secret, "HKDF", false, ["deriveKey"]);
      return crypto.subtle.deriveKey({name: "HKDF", hash: "SHA-256", salt: bytes(id), info: bytes("web_terminal_v1")},
        material, {name: "AES-GCM", length: 256}, false, ["encrypt", "decrypt"]);
    }
    const hosts = {
      claude_code: ["claude.ai", "console.anthropic.com", "platform.claude.com"],
      codex: ["auth.openai.com", "chatgpt.com", "platform.openai.com"]
    };
    // Parse the unwrapped byte stream before xterm splits it into screen rows.
    // Some CLIs also insert newlines themselves when formatting a long query.
    function official(text, mode, cols) {
      const lines = text.split(/\r?\n/);
      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        for (const match of line.matchAll(/https:\/\/[^\s<>"'`]+/gi)) {
          let raw = match[0];
          for (let j = i; j + 1 < lines.length && lines[j].endsWith(raw.slice(-1)); j++) {
            const next = lines[j+1].trim();
            if (!next || /\s/.test(next) || /^https?:/i.test(next) ||
                (mode === "codex" && /^[A-Z0-9]{3,6}-[A-Z0-9]{3,6}$/.test(next)) ||
                !(lines[j].length >= cols - 2 || /^[?&%]/.test(next) || /[?&=]$/.test(raw))) break;
            raw += next;
          }
          try {
            const url = new URL(raw);
            if (url.protocol === "https:" && !url.username && !url.password && !url.port &&
                !raw.includes("\\") && hosts[mode].includes(url.hostname) &&
                /^\/(?:oauth|authorize|login|auth|codex|device)(?:\/|$)/i.test(url.pathname)) return url.href;
          } catch { /* incomplete address */ }
        }
      }
      return "";
    }
    function loginPanel(worker, mode, term, input, container, dialog, reopen) {
      const claude = mode === "claude_code", name = AI_NAMES[mode];
      const msg = el("div", {class:"wtMessage", role:"status"}, $t`正在准备登录…`);
      const controls = el("div", {class:"wtControls"});
      const details = el("p", {}, $t`账号和密码只在官网输入，本站不收集或保存账号、密码、令牌和登录代码，也不读取终端上的凭据文件。`);
      container.append(msg, controls, details);
      const decoder = new TextDecoder();
      let raw = "", timer, active = false, done = false, url = "", code = "", failedDevice = false;
      const launch = el("a", {class:"wtLaunch", target:"_blank", rel:"noopener noreferrer", referrerpolicy:"no-referrer"}, $t`打开登录页`);
      function clear() {
        active = false; clearTimeout(timer);
        raw = code = url = "";
        launch.removeAttribute("href");
        controls.replaceChildren();
      }
      function showCode() {
        const field = el("input", {type:"password", autocomplete:"off", spellcheck:"false", maxlength:"4096",
          placeholder:$t`在这里粘贴官网给出的授权码`, "aria-label":$t`授权码`});
        const submit = poolButton($t`提交‖授权码`, () => {
          const value = field.value.trim();
          if (!value || /[\x00-\x20\x7f]/.test(value)) { field.focus(); return; }
          input(value + "\r"); field.value = "";
          msg.textContent = $t`已提交，请等待官网确认。`;
        });
        field.onkeydown = e => { if (e.key === "Enter" && !e.isComposing) submit.click(); };
        controls.append(el("div", {class:"wtSubmit"}, field, submit));
      }
      function detect() {
        if (!active) return;
        const text = raw.replace(/\x1b\][^\x07]*?(?:\x07|\x1b\\)/g, "").replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, "");
        const next = official(text, mode, term.cols);
        if (next && next !== url) {
          launch.href = url = next;
          if (!launch.isConnected) {
            controls.prepend(launch);
            msg.textContent = claude ? $t`在 Claude 官网确认授权。如果看到授权码，请贴回这里。` :
              $t`复制一次性代码，在 ChatGPT 官网输入并确认。`;
            if (claude) showCode();
          }
        }
        if (!claude && url && !code) {
          const found = text.match(/(?:^|[\s:])([A-Z0-9]{3,6}-[A-Z0-9]{3,6})(?=\s|$)/m);
          if (!found) return;
          code = found[1];
          const copy = poolButton($t`复制`, async () => {
            try { await navigator.clipboard.writeText(code); copy.textContent = $t`已复制`; }
            catch { msg.textContent = $t`请使用系统的复制功能。`; }
          });
          controls.append(el("div", {class:"wtCode"}, el("code", {}, code), copy));
        }
      }
      function event(step) {
        if (done) return true;
        if (step === "missing") {
          msg.textContent = $t`这台终端还没有安装 ${name} 的命令行工具。`;
          controls.replaceChildren(poolButton($t`安装`, () => input("install\r"), {class:"primary"}));
        } else if (step === "installing") {
          clear(); msg.textContent = $t`正在安装，完成后会自动开始登录。`;
        } else if (step === "login") {
          clear(); active = true; msg.textContent = $t`正在获取官方登录页…`;
        } else if (["success","failed","install_failed"].includes(step)) {
          done = true;
          const device = !claude && failedDevice;
          clear();
          if (step === "success") {
            msg.textContent = $t`已登录`; msg.classList.add("success");
            setTimeout(() => { if (dialog.open) term.reset(); }, 0);
            const current = lastWorkers.find(w => w.id === worker.id);
            if (current) {
              current.terminal_accounts = {...current.terminal_accounts, [mode]:true};
              if (view === "devices") paintTerminalPool();
              aiSync();
            }
          } else {
            msg.textContent = step === "install_failed" ? $t`安装失败。请检查终端的网络和安装权限后重试。` :
              device && !standalone ? $t`请在 ChatGPT 的「设置」里打开「安全」，开启设备代码登录。团队账号请联系管理员检查工作区权限。` :
                $t`登录未完成。请重新打开登录页并确认授权。`;
            controls.append(poolButton($t`重试`, reopen));
          }
        }
        return true;
      }
      term.parser.registerOscHandler(7110, event);
      return {
        inspect(data) {
          if (!done && !claude)
            failedDevice ||= /disabled|not enabled|enable device|403|permission|not allowed/i.test(raw.slice(-60) + new TextDecoder().decode(data));
        },
        consume(data) {
          if (done) return;
          raw = (raw + decoder.decode(data, {stream:true})).slice(-32768);
          clearTimeout(timer);
          timer = setTimeout(detect, 100);
        },
        connected(online) { controls.inert = !online && !done; },
        end(reason) { if (!done) { event("failed"); if (reason) msg.textContent = reason; } },
        clear
      };
    }
    function open(worker, title, mode = "shell") {
      const guide = mode === "shell" ? null : el("div", {class:"wtGuide"});
      const connecting = $t`正在连接`;
      const unavailable = $t`暂时连不上这台终端，请稍后再试`;
      const status = el("span", {class: "wtStatus", role: "status"}, connecting);
      const screen = el("div", {class: "wtScreen"});
      const copy = poolButton($t`复制`, async () => {
        try { await navigator.clipboard.writeText(term.getSelection()); term.focus(); }
        catch { status.textContent = $t`请使用系统的复制功能。`; }
      }, {disabled: true});
      const paste = poolButton($t`粘贴`, async () => {
        term.focus();
        try { term.paste(await navigator.clipboard.readText()); }
        catch { status.textContent = $t`请使用系统的粘贴功能。`; }
      });
      const dialog = el("dialog", {class: "wt", "aria-label": title},
        el("div", {class: "wtBar"}, el("b", {}, title), copy, paste,
          poolButton($t`关闭`, () => dialog.close(), {class: "wtClose"})),
        guide, el("div", {class: "wtBody"}, screen),
        el("div", {class: "wtFoot"}, status, el("span", {}, $t`30 分钟没有输入将自动关闭`)));
      document.body.append(dialog);
      dialog.showModal();
      const term = new Terminal({cursorBlink: true, scrollback: 3000, fontSize: innerWidth < 600 ? 13 : 15,
        lineHeight: 1.22, fontFamily: 'Menlo, Consolas, "Liberation Mono", monospace',
        allowProposedApi: false, disableStdin: true, theme: {background: "#101826", foreground: "#e0ebfc",
          cursor: "#80efd0", selectionBackground: "#3b527b"}});
      const fit = new FitAddon.FitAddon();
      term.loadAddon(fit);
      term.open(screen);
      term.parser.registerOscHandler(8, () => true); // Links are only offered by the validated login action.
      const panel = guide && loginPanel(worker, mode, term, input, guide, dialog, reopen);
      term.onSelectionChange(() => { copy.disabled = !term.hasSelection(); });
      term.attachCustomKeyEventHandler(e => {
        if (e.key === "Escape") e.preventDefault();
        if (e.type === "keydown" && e.ctrlKey && e.shiftKey && ["C","V"].includes(e.key)) {
          e.preventDefault();
          (e.key === "C" ? copy : paste).click();
          return false;
        }
        return true;
      });
      const observer = new ResizeObserver(() => fit.fit());
      observer.observe(screen);
      const full = $t`这台终端已打开 3 个窗口。请先关闭一个。`;
      const ended = $t`连接已结束。请重新打开终端。`;
      const waiting = $t`正在连接，等待终端响应。请确认终端在线。`;
      const reconnecting = $t`网络已断开，正在重新连接。`;
      let socket, pair, pub, peer, box, id = "", received = 0, sent = 0, stopped = false, ready = false;
      let retry, firstAttempt, everConnected = false, lost = 0, reading = Promise.resolve(), writing = Promise.resolve();
      function state(text, online = false) {
        ready = online;
        panel?.connected(online);
        term.options.disableStdin = !online;
        status.textContent = text;
        status.classList.toggle("online", online);
        if (online) { everConnected = true; clearTimeout(firstAttempt); lost = 0; }
      }
      function finish(text) {
        if (stopped) return;
        stopped = true;
        clearTimeout(retry); clearTimeout(firstAttempt);
        if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({op: "close"}));
        socket?.close();
        if (!dialog.open) return;
        panel?.end(text === full || text === unavailable ? text : "");
        state(panel ? $t`终端已关闭` : text);
        if (!panel && text === unavailable) {
          status.after(poolButton($t`重试`, reopen, {class:"wtRetry"}));
        }
      }
      function reopen() {
        dialog.addEventListener("close", () => open(worker, title, mode), {once:true});
        dialog.close();
      }
      function dispose() {
        finish(ended);
        window.removeEventListener("pagehide", dispose);
        panel?.clear();
        observer.disconnect();
        term.dispose();
        dialog.remove();
      }
      dialog.addEventListener("close", dispose, {once: true});
      window.addEventListener("pagehide", dispose);
      function write(raw) {
        if (!ready || stopped) return;
        const ws = socket;
        writing = writing.then(async () => {
          if (ws !== socket || ws.readyState !== WebSocket.OPEN || !ready) return;
          const n = ++sent;
          const data = encode(await crypto.subtle.encrypt(params(0, n), box, raw));
          ws.send(JSON.stringify({op:"data", n, data}));
        }).catch(() => finish(ended));
      }
      function input(text) {
        const data = bytes(text);
        for (let i = 0; i < data.length; i += 16384)
          write(new Uint8Array([73, ...data.subarray(i, i + 16384)]));
      }
      function size() {
        const {cols, rows} = term;
        write(new Uint8Array([82, cols >> 8, cols, rows >> 8, rows]));
      }
      term.onData(input);
      term.onResize(size);
      async function read(ws, f) {
        if (ws !== socket || stopped) return;
        if (f.op === "session") id = f.id;
        if (f.op === "waiting" && everConnected) state(waiting);
        if (f.op === "ready") {
          if (peer && peer !== f.key) return finish(ended);
          peer = f.key;
          box ||= await sessionKey(pair, peer, id);
          if (ws !== socket || stopped) return;
          state($t`已连接`, true);
          fit.fit(); size();
          if (!panel) term.focus();
        }
        if (f.op === "data") {
          if (f.n > received) {
            const data = new Uint8Array(await crypto.subtle.decrypt(params(1, f.n), box, decode(f.data)));
            if (stopped) return;
            panel?.inspect(data);
            await new Promise(done => term.write(data, done));
            panel?.consume(data);
            received = f.n;
          }
          ws.send(JSON.stringify({op:"ack", n:received}));
        }
      }
      function reconnect() {
        if (stopped) return;
        if (everConnected) {
          lost ||= Date.now();
          if (Date.now() - lost >= 60000) return finish(ended);
        }
        state(everConnected ? reconnecting : connecting);
        retry = setTimeout(connect, 900);
      }
      async function connect() {
        try {
          if (!pair) {
            pair = await crypto.subtle.generateKey({name:"ECDH", namedCurve:"P-256"}, false, ["deriveBits"]);
            pub = encode(await crypto.subtle.exportKey("raw", pair.publicKey));
          }
          const {ticket} = await api("/v1/terminal/ticket", {method:"POST", body:{worker_id:worker.id, resume:id}});
          if (stopped) return;
          const ws = socket = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/v1/terminal/channel");
          ws.onopen = () => ws.send(JSON.stringify({ticket, key:pub, mode}));
          ws.onmessage = e => {
            reading = reading.then(() => read(ws, JSON.parse(e.data))).catch(() => finish(ended));
          };
          ws.onclose = e => reading.then(() => {
            if (e.code === 4409) finish(full);
            else if (everConnected && [1000,1008].includes(e.code)) finish(ended);
            else reconnect();
          });
        } catch (e) {
          if (e.status === 409) finish(full);
          else if (!pair || [401,403].includes(e.status) || (everConnected && [404,410].includes(e.status))) finish(ended);
          else reconnect();
        }
      }
      // One deadline across tickets, failed handshakes and waiting for the first terminal prompt.
      firstAttempt = setTimeout(() => finish(unavailable), 15000);
      connect();
    }
    function signed(worker, mode) {
      const report = worker.terminal_accounts?.[mode];
      if (typeof report === "boolean") return report;
      const u = worker.usage?.find(x => x.adapter === mode);
      return !!u && !u.stale && !payPerUse(u) && ["ok","quota"].includes(u.health);
    }
    function login(worker, title, mode) {
      if (!worker?.web_terminal || myRole !== "admin" || apiKey || !hosts[mode]) return null;
      const name = AI_NAMES[mode], ok = signed(worker, mode);
      return el("span", {class:"wtAccount", "data-service":mode},
        ok && el("span", {}, $t`${name} · 已登录`),
        poolButton(ok ? $t`重新登录` : mode === "codex" ? $t`登录 GPT` : $t`登录 Claude`,
          () => open(worker, title, mode), ok ? {"aria-label": $t`${name} · 重新登录`} : {}));
    }
    function actions(row, title) {
      const worker = row.active.find(w => w.web_terminal);
      if (!worker || myRole !== "admin" || apiKey) return null;
      return el("div", {class: "wtActions"}, poolButton($t`打开终端`, () => open(worker, title), {class:"wtOpen"}),
        login(worker, title, "claude_code"), login(worker, title, "codex"));
    }
    return {actions, login};
  })();
