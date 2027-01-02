const selfUpdate = (() => {
  const messages = {
    zh: ["当前版本", "可升级到", "备份并升级", "正在升级，网站将短暂重启。", "已恢复旧版本。", "无法检查或安装更新，请查看服务器日志。", "升级完成。"],
    en: ["Current version", "Available", "Back up and update", "Updating. The site will restart briefly.", "Previous version restored.", "Could not check or apply updates. Check the server logs.", "Update complete."],
    ko: ["현재 버전", "새 버전", "백업 후 업데이트", "업데이트 중입니다. 사이트가 잠시 재시작됩니다.", "이전 버전이 복원되었습니다.", "업데이트 확인 또는 설치 실패. 서버 로그를 확인하세요.", "업데이트 완료."],
    es: ["Versión actual", "Disponible", "Guardar copia y actualizar", "Actualizando. El sitio se reiniciará brevemente.", "Versión anterior restaurada.", "No se pudo buscar o instalar la actualización. Revise los registros.", "Actualización completada."]
  };
  const box = document.createElement("div"), path = "/v1/settings/self-update";
  box.className = "notice";
  box.setAttribute("role", "status");
  box.hidden = true;
  $("#app").prepend(box);
  let next = 0, pending = false, generation = 0;
  function clear() {
    box.hidden = true;
    box.replaceChildren();
    next = 0;
    generation++;
  }
  async function poll(enter) {
    if (standalone || myRole !== "admin" || !signedIn) return clear();
    if (pending || (!enter && Date.now() < next)) return;
    pending = true;
    const seq = generation, t = messages[$t.lang] || messages.en;
    try {
      const {current, latest, state} = await api(path);
      const numeric = value => typeof value === "string" && /^\d+\.\d+\.\d+$/.test(value);
      if (seq !== generation || !signedIn || myRole !== "admin") return;
      next = Date.now() + (state === "upgrading" ? 3000 : 60000);
      box.hidden = state === "current";
      const note = {upgrading:t[3], rollback:t[4], failed:t[5], updated:t[6]}[state] || "";
      box.replaceChildren(note + " " + t[0] + " " + (numeric(current) ? current : $t`未知版本`));
      if ((state === "available" || state === "rollback") && numeric(latest)) {
        const button = document.createElement("button");
        button.className = "cta";
        button.textContent = t[2];
        button.onclick = async () => {
          button.disabled = true;
          try {
            await api(path + "?version=" + encodeURIComponent(latest), {method:"POST"});
            if (seq === generation) box.textContent = t[3];
          } catch {
            if (seq === generation) box.textContent = t[5];
          } finally { next = 0; }
        };
        box.append(" · " + t[1] + " " + latest + " ", button);
      }
    } catch { next = Date.now() + 5000; }
    finally { pending = false; }
  }
  return {poll, clear, check: signal => api(path + "/check", {method:"POST", signal})};
})();
