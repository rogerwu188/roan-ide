// Embedded only on verified mirrors with the release gate open. Keep these words
// with the panel so a closed gate does not change the public language bundles.
const ownTerminal = (() => {
  const path = "/v1/own-terminal";
  const guide = () => el("a", {href:"#docs/manual/terminal"}, $t`使用说明`);
  let guideVisible;
  const words = {
    version: ["版本", "Version", "버전", "Versión"],
    title: ["终端使用方式", "Terminal sharing", "터미널 사용 방식", "Uso de terminales"],
    shared: ["共享", "Shared", "공유", "Compartido"],
    exclusive: ["专属", "Dedicated", "전용", "Exclusivo"],
    preparing: ["准备中", "Preparing", "준비 중", "En preparación"],
    enabled: ["已启用", "Enabled", "사용 중", "Activado"],
    prepare: ["开始准备", "Start setup", "준비 시작", "Iniciar preparación"],
    explain: ["选择专属后先进入准备中，成员可提前认领终端。", "Start setup so members can claim terminals before you enable dedicated use.", "전용 모드를 켜기 전에 준비를 시작하면 구성원이 미리 터미널을 등록할 수 있습니다.", "Inicia la preparación para que los miembros puedan reclamar su terminal antes de activar el uso exclusivo."],
    stillShared: ["准备期间仍共享终端。启用后，每人只使用自己的终端。", "Terminals remain shared during setup. Once enabled, each member will use only their own terminal.", "준비 중에는 터미널을 공유합니다. 사용을 시작하면 각자 자신의 터미널만 사용합니다.", "Durante la preparación se siguen compartiendo los terminales. Al activar el modo exclusivo, cada persona solo usará el suyo."],
    enable: ["启用", "Enable", "사용 시작", "Activar"],
    back: ["退回共享", "Return to shared use", "공유로 돌아가기", "Volver al uso compartido"],
    claimed: ["已认领 {0} 人，共 {1} 人", "{0} of {1} members have claimed a terminal", "총 {1}명 중 {0}명 등록 완료", "{0} de {1} miembros con terminal asignado"],
    missing: ["未认领", "Unclaimed", "미등록", "Sin asignar"],
    mine: ["我的终端", "My terminal", "내 터미널", "Mi terminal"],
    assigned: ["已认领", "Claimed", "등록 완료", "Asignado"],
    waiting: ["启用后有 {0} 张排队任务将等待终端", "Queued tasks that will wait for a terminal after activation: {0}", "시작 후 터미널을 기다릴 대기 작업 {0}개", "Tareas en cola que esperarán un terminal tras la activación: {0}"],
    warn: ["未认领的成员需要先认领终端，任务才能开始。", "Members without a terminal will need to claim one before their tasks can start.", "터미널이 없는 구성원은 먼저 터미널을 등록해야 작업을 시작할 수 있습니다.", "Los miembros sin terminal deberán reclamar uno para que se inicien sus tareas."],
    capacity: ["已用 {0} 台，共 {1} 台", "{0} of {1} terminals in use", "총 {1}대 중 {0}대 사용 중", "{0} de {1} terminales en uso"],
    unlimited: ["已用 {0} 台，台数不限", "{0} terminals in use, no limit", "{0}대 사용 중, 수량 제한 없음", "{0} terminales en uso, sin límite"],
    full: ["终端数量已用完，请联系平台增加", "All terminals are in use. Contact support to add more.", "사용 가능한 터미널이 없습니다. 플랫폼에 추가를 요청하세요.", "Todos los terminales están en uso. Contacta con soporte para añadir más."],
    remind: ["提醒未认领成员", "Remind members without a terminal", "미등록 구성원에게 알림 보내기", "Avisar a miembros sin terminal"],
    sent: ["已提醒", "Reminder sent", "알림을 보냈습니다", "Aviso enviado"],
    reminder: ["管理员提醒你认领自己的终端。", "Your administrator has asked you to claim your terminal.", "관리자가 내 터미널 등록을 요청했습니다.", "El administrador te pide que reclames tu terminal."],
    dismiss: ["知道了", "Got it", "확인", "Entendido"],
    pool: ["终端池", "Terminal pool", "터미널 풀", "Grupo de terminales"],
    owners: ["终端归属", "Terminal owners", "터미널 소유자", "Titulares de terminales"],
    owner: ["归属人", "Owner", "소유자", "Titular"],
    claim: ["认领", "Claim", "등록", "Reclamar"],
    release: ["解除", "Release", "해제", "Desvincular"],
    draining: ["当前任务完成后解除", "Releasing when current tasks finish", "진행 중인 작업이 끝나면 해제됩니다", "Se desvinculará al terminar las tareas actuales"],
    assign: ["指定", "Assign", "지정", "Asignar"],
    change: ["更换", "Reassign", "변경", "Reasignar"],
    choose: ["选择成员", "Choose a member", "구성원 선택", "Elegir miembro"],
    confirm: ["如有任务在运行，将在完成后解除当前归属。", "If any tasks are running, the current assignment ends when they finish.", "진행 중인 작업이 있으면 완료 후에 현재 등록이 해제됩니다.", "Si hay tareas en curso, la asignación actual finalizará cuando terminen."],
    connect: ["接入我的终端", "Connect my terminal", "내 터미널 연결", "Conectar mi terminal"],
    setup: ["在自己的电脑上安装终端", "Install the terminal on your computer", "내 컴퓨터에 터미널을 설치하세요", "Instala el terminal en tu equipo"],
    run: ["在自己的电脑上复制并运行命令", "Copy and run this command on your computer", "내 컴퓨터에서 명령어를 복사해 실행하세요", "Copia y ejecuta el comando en tu equipo"],
    login: ["登录账号", "Sign in to your account", "계정 로그인", "Iniciar sesión"],
    privacy: ["这台终端只运行你自己的任务，平台不显示你的账号邮箱。", "This terminal runs only your tasks. The platform does not display your account email.", "이 터미널은 내 작업만 실행하며 플랫폼에 계정 이메일이 표시되지 않습니다.", "Este terminal solo ejecuta tus tareas. La plataforma no muestra el correo de tu cuenta."],
    after: ["启用专属后", "Once dedicated use is enabled", "전용 모드 시작 후", "Al activar el uso exclusivo"],
    pending: ["当前任务完成后，管理员指定的终端将归你使用。", "Your assigned terminal will be available when its current tasks finish.", "현재 작업이 끝나면 관리자가 지정한 터미널을 사용할 수 있습니다.", "El terminal asignado estará disponible cuando terminen las tareas actuales."],
    swap: ["更换电脑前，请联系管理员解除原终端。", "Ask an administrator to release your old terminal before switching computers.", "컴퓨터를 바꾸기 전에 관리자에게 기존 터미널 해제를 요청하세요.", "Antes de cambiar de equipo, pide al administrador que desvincule el terminal anterior."],
    failed: ["操作未完成，请刷新后重试。", "Could not complete this action. Refresh and try again.", "작업을 완료할 수 없습니다. 새로 고침 후 다시 시도하세요.", "No se pudo completar la acción. Actualiza la página e inténtalo de nuevo."]
  };
  const t = (key, ...args) => words[key][{zh:0,en:1,ko:2,es:3}[$t.lang] ?? 1].replace(/\{(\d+)\}/g, (_, i) => args[i]);
  const button = (label, onclick, primary = false) => el("button", {type:"button", class:primary ? "primary" : "", onclick}, label);
  const line = (...kids) => el("div", {class:"otLine"}, ...kids);
  const hint = text => el("span", {class:"muted"}, text);
  const versions = m => m.versions?.length ? " · " + t("version") + " " + m.versions.join(" / ") : "";
  const capacity = d => d.limit == null ? t("unlimited", d.used) : t("capacity", d.used, d.limit);
  const name = m => [m.name, m.email].filter(Boolean).join(" · ");
  const card = el("section", {id:"terminalMode", class:"sset adminOnly", hidden:true});
  const nav = el("a", {href:"#settings/terminal", "data-card":card.id, hidden:true});
  const navIcon = $('#setNav [data-card="heavyCard"] svg').cloneNode(true);
  navIcon.firstElementChild.setAttribute("d", "M3 4h18v12H3zM12 16v4m-4 0h8");
  const navTitle = () => nav.replaceChildren(navIcon, el("span", {}, t("title")));
  $("#heavyCard").before(card);
  $('#setNav [data-card="heavyCard"]').before(nav);
  const connect = el("section", {id:"myTerminal", class:"card otPanel", hidden:true});
  $("#wbClientsBody").prepend(connect);
  const pool = el("section", {id:"terminalOwners", class:"card otPanel adminOnly", hidden:true});
  $("#slotCard").before(pool);
  const notice = el("div", {class:"notice otLine", role:"status", hidden:true});
  $("#app").before(notice);
  const mineTitle = el("h1"), mineBody = el("section", {class:"card otPanel"});
  // The console temporarily moves its project selector into this header.
  const mine = el("div", {id:"memberTerminalPool", class:"page", "data-page":"my-terminal", hidden:true},
    el("div", {class:"mast"}, el("div", {}, mineTitle)), mineBody);
  const mineNav = el("button", {type:"button", "data-v":"my-terminal"});
  document.head.append(el("style", {}, `
    .otPanel { padding: var(--s16); min-width: 0; overflow-wrap: anywhere; }
    .otPanel h2 { font-size: var(--section); margin: 0; }
    .otLine:not([hidden]) { display: flex; gap: var(--s8) var(--s12); align-items: center; flex-wrap: wrap; min-width: 0; overflow-wrap: anywhere; }
    #settingsView #terminalMode button, .otLine button {
      min-height: var(--h); height: auto; max-width: 100%; padding: 4px 14px;
      font-size: 14px; font-weight: 500; line-height: 20px; white-space: normal;
    }
    .otPanel .otLine { padding-block: var(--s8); }
    .otPanel .otLine + .otLine { border-top: 1px solid var(--line2); }
    .otPanel .otLine > :first-child { flex: 1 1 150px; }
    .otPanel select { width: min(220px, 100%); min-width: 0; }
    #myTerminal code { display:block; padding: var(--s12); margin-block: var(--s8); background:var(--line2); white-space: pre-wrap; user-select:all; }
    #myTerminal .winCmd code { margin-block: 0; background: none; }
    #terminalMode .srow { flex-wrap:wrap; overflow-wrap:anywhere; }
    #terminalMode .srow > :first-child { flex:1 1 160px; }
    #menu button[data-v="my-terminal"] { --mi: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'><rect x='3' y='4' width='18' height='6' rx='1.5'/><rect x='3' y='14' width='18' height='6' rx='1.5'/><path d='M7 7h.01M7 17h.01'/></svg>"); }
  `));
  // This page is known only after the first answer, so a reload would otherwise end at the workbench.
  let returning = location.hash === "#my-terminal";
  let request = 0, account = "", last = "", next = 0, command = null, busy = false, windows = null;
  const identity = () => JSON.stringify([accountEpoch, myRole, myEmail]);
  function memberPool(on) {
    const id = "my-terminal";
    if (on) {
      if (!VIEWS.includes(id)) VIEWS.push(id);
      MEMBER_VIEWS.add(id);
      if (!mine.isConnected) {
        $("#app").append(mine);
        $('#menu [data-v="devices"]').after(mineNav);
      }
      mineNav.hidden = false;
      mineNav.replaceChildren(el("span", {class:"lbl"}, t("pool")));
    } else if (mine.isConnected) {
      if (mine.contains($("#projSel"))) $("#projBox").prepend($("#projSel"));
      mine.hidden = true;
      mine.remove(); mineNav.remove(); MEMBER_VIEWS.delete(id);
      VIEWS.splice(VIEWS.indexOf(id), 1);
    }
    paintMenuGroups();
  }
  function clear() {
    guideVisible = undefined;
    request++; account = last = ""; next = 0; command = windows = null; busy = false;
    mineBody.replaceChildren();
    for (const box of [card, nav, pool, notice, connect]) {
      box.hidden = true; box.replaceChildren();
    }
    memberPool(false);
  }
  function settings(d) {
    const shared = d.mode === "shared", preparing = d.mode === "preparing";
    const set = mode => write("/mode", "PUT", {mode});
    navTitle();
    const main = el("div", {class:"smain"});
    const row = (...items) => main.append(el("div", {class:"srow"}, ...items));
    const status = shared ? t("shared") : t("exclusive") + " · " + t(preparing ? "preparing" : "enabled");
    row(el("strong", {}, status), shared ? button(t("exclusive") + " · " + t("prepare"), () => set("preparing"), true)
      : button(t("back"), () => set("shared")));
    if (!shared) {
      const missing = d.members.filter(m => d.missing.includes(m.member_id));
      row(el("span", {}, t("claimed", d.claimed, d.members.length)), hint(capacity(d)));
      row(el("span", {}, t("mine")), el("b", {}, d.host || t("missing")), !d.host && el("a", {href:"#connect"}, t("connect")));
      if (missing.length) row(el("div", {}, t("missing"), el("small", {}, missing.map(name).join($t.lang === "zh" ? "、" : ", "))),
        preparing && (d.reminded ? hint(t("sent")) : button(t("remind"), () => write("/remind"))));
      if (preparing) {
        row(el("div", {}, t("waiting", d.waiting), missing.length ? el("small", {}, t("warn")) : null),
            button(t("enable"), () => set("exclusive"), true));
      }
      main.append(el("div", {class:"sfoot"}, el("a", {href:"#devices"}, t("owners"))));
    }
    card.replaceChildren(el("div", {class:"sside"}, el("h2", {}, t("title")),
      shared || preparing ? el("p", {}, t(shared ? "explain" : "stillShared")) : null, guide()), main);
  }
  function assignments(d) {
    const members = new Map(d.members.map(m => [m.member_id, m]));
    const pending = new Set(d.terminals.map(m => m.next_member_id));
    const available = d.missing.filter(id => !pending.has(id)).map(id => members.get(id));
    return d.terminals.map(m => assignment(m, members, available));
  }
  function assignment(m, members, available) {
    const owner = members.get(m.member_id);
    const label = owner ? name(owner) : [m.owner_email, t("missing")].filter(Boolean).join(" · ");
    const row = line(el("div", {}, el("b", {}, m.host), el("div", {}, hint(t("owner") + " · " + label + versions(m)))));
    if (m.releasing) {
      row.append(hint([t("draining"), members.has(m.next_member_id) && name(members.get(m.next_member_id))].filter(Boolean).join(" · ")));
      return row;
    }
    if (m.can_claim && m.allowed) row.append(claim(m));
    const select = el("select", {"aria-label":m.host + " · " + t("choose")}, el("option", {value:""}, t("choose")),
      ...available.map(r => el("option", {value:r.member_id}, name(r))));
    async function save(mid) {
      const id = identity();
      const label = t(!mid ? "release" : owner ? "change" : "assign");
      if (owner && !await ask(m.host + " · " + label, t("confirm"), label, true)) return;
      if (id === identity()) write("/owner", "PUT", {host:m.host, expected:m.member_id, member_id:mid});
    }
    if (!m.allowed) row.append(hint(t("full")));
    else if (select.options.length > 1) {
      const apply = button(t(owner ? "change" : "assign"), () => save(select.value));
      apply.disabled = true;
      select.onchange = () => { apply.disabled = !select.value; };
      row.append(select, apply);
    }
    if (owner) row.append(button(t("release"), () => save(null)));
    return row;
  }
  const claim = m => button(t("claim"), () => write("/claim", "POST", {host:m.host}));
  function personal(d) {
    const rows = d.terminals.filter(m => m.host === d.host || m.can_claim);
    const status = m => line(el("div", {}, el("b", {}, m.host), " · ", m.online ? $t`在线` : $t`离线`, versions(m),
      el("div", {}, hint(m.releasing ? t("draining") : m.can_claim ? t("missing") : t("assigned")))),
      m.can_claim && (m.allowed ? claim(m) : hint(t("full"))));
    if (!d.members) {
      mineTitle.textContent = t("pool");
      mineBody.replaceChildren(line(el("h2", {}, t("mine")), hint(capacity(d))),
        ...(rows.length ? rows.map(status) : [hint(t(d.pending ? "pending" : "missing"))]),
        line(el("a", {href:"#connect"}, t(isCloudHost(d.host) ? "mine" : d.host ? "login" : "connect"))));
    }
    const full = d.limit != null && d.used >= d.limit;
    const self = rows.find(m => m.host === d.host);
    if (self || full || d.pending) command = null;
    const action = self ? !isCloudHost(d.host) && button(t("login"), e => openAiAccount({host:d.host, lockHost:true, source:"workbench", opener:e.currentTarget}))
      : !full && !d.pending && !command && button(t("connect"), () => write("/enroll"), true);
    connect.replaceChildren(line(el("h2", {}, t("mine")), hint(capacity(d)), action),
      ...rows.map(status), el("p", {}, d.mode === "preparing" ? t("stillShared") : t("privacy")));
    const note = text => connect.append(el("p", {class:"muted"}, text));
    if (d.mode === "preparing") note(t("after") + " · " + t("privacy"));
    // One panel for as long as this account is here: a repaint must not fold it up, and step 5 comes after connecting.
    if (!self && !d.pending && !full && windows?.lang !== $t.lang) windows = windowsSteps();
    windows?.setCommand("");
    if (self) note(t("swap"));
    else if (d.pending) note(t("pending"));
    else if (full) connect.append(el("p", {role:"status"}, t("full")));
    else if (command) {
      const sh = value => "'" + value.replace(/'/g, "'\\''") + "'";
      const code = el("code", {}, "__INSTALL_CURL__ " + sh(location.origin + "/install/worker.sh") + " | bash -s -- --enroll " + sh(command.code));
      const pick = windowsTerminal && installPick(code, code.textContent, command.code,
        () => { if (installOs === "windows") windows.node.open = true; });
      windows.setCommand(code.textContent);
      connect.append(line(el("b", {}, t(pick ? "setup" : "run")), button($t`复制`, e => copyText(code, e.currentTarget, () => code.isConnected))),
        ...(pick ? pick.above : []), code, pick ? pick.below : "", line(hint($t`${""}仅限一次 · 有效至 ${fmtShort(command.expires_at)}`), el("b", {}, t("login"))));
    }
    if (windows && (self || !full && !d.pending)) connect.append(windows.node);
    connect.append(el("p", {}, guide()));
  }
  function paint(d) {
    const active = d.mode !== "shared", admin = myRole === "admin";
    if (active && admin !== Array.isArray(d.members)) return clear();
    const signature = JSON.stringify([d, $t.lang, command?.expires_at]);
    if (signature === last) return;
    if (guideVisible !== undefined && guideVisible !== (admin || active) && docs) {
      docs.reset();
      docs = null;
      if (view === "docs") showView(location.hash.slice(1), true);
    }
    guideVisible = admin || active;
    card.hidden = !admin;
    nav.hidden = !admin;
    pool.hidden = !admin || !active;
    connect.hidden = !active;
    notice.hidden = !d.reminder;
    memberPool(!admin && active);
    if (returning && !admin && active && location.hash === "#workbench") showView("my-terminal");
    returning = false;
    if (admin) settings(d);
    if (active) {
      personal(d);
      if (admin) pool.replaceChildren(line(el("h2", {}, t("owners")), hint(capacity(d))),
        ...assignments(d), !d.terminals.length ? line(el("a", {href:"#connect"}, t("connect"))) : "");
      if (d.reminder) notice.replaceChildren(el("b", {}, t("reminder")), el("a", {href:"#connect"}, t("connect")),
                                           button(t("dismiss"), () => write("/dismiss")));
    } else {
      command = null;
      connect.replaceChildren(); pool.replaceChildren(); notice.replaceChildren();
      if (view === "my-terminal") showView("connect");
    }
    last = signature;
  }
  async function refresh(enter) {
    if (account !== identity()) { clear(); account = identity(); }
    if (!signedIn || !myEmail || busy || (!enter && Date.now() < next)) return;
    next = Date.now() + (command || ["settings", "devices", "connect", "my-terminal"].includes(view) ? 3000 : 30000);
    const id = ++request;
    let d;
    try {
      d = await api(path);
    } catch (err) {
      if (id !== request) return;
      if (err.status === 403 || err.status === 404) clear();
      else if (myRole === "admin" && !last) {
        card.hidden = false;
        navTitle();
        card.replaceChildren(el("div", {class:"sside"}, el("h2", {}, t("title")), el("p", {role:"alert"}, t("failed"))));
      }
      return;
    }
    if (id !== request || account !== identity()) return;
    if (command && Date.parse(command.expires_at) <= Date.now()) command = null;
    paint(d);
  }
  async function write(suffix, method = "POST", body) {
    if (busy) return;
    busy = true;
    const id = ++request;
    try {
      const result = await api(path + suffix, {method, body});
      if (id === request && suffix === "/enroll") command = result;
    } catch (err) {
      if (id === request && account === identity())
        await ask(t("title"), t(err.code === "TERMINAL_LIMIT" ? "full" : err.code === "ALREADY_CLAIMED" ? "swap" : "failed"), $t`确定`);
    } finally {
      if (id === request) { busy = false; last = ""; refresh(true); }
    }
  }
  return {refresh, clear};
})();
