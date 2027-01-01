"""Run the actual pool status and summary functions with synthetic rows, without a browser."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "server/static"


@pytest.mark.skipif(not shutil.which("node"), reason="node unavailable")
def test_recovery_red_dot_and_space_text():
    html = (STATIC / "admin.html").read_text()
    start = html.index("  function terminalStatus(")
    status = html[start:html.index("\n  }", html.index("  function terminalState(", start))] + "\n  }"
    status += html[html.index("  function preparingTerminal("):].split("\n  }", 1)[0] + "\n  }"
    preview = html[html.index("  function recoveryText("):].split("\n  }", 1)[0] + "\n  }"
    summary = html[html.index("  function cleanupReport("):].split("\n  }", 1)[0] + "\n  }"
    summary += html[html.index("  function cleanupState("):].split("\n  }", 1)[0] + "\n  }"
    notice = html[html.index("  const recoveryRefused ="):html.index("  function recoveryFiles(")]
    task = next(line for line in html.splitlines() if "const recoveryTask =" in line)
    script = """
    const $t = (lits, ...args) => String.raw({raw:lits}, ...args);
    $t.lang = "zh";
    const statusKey = () => '', diskClass = () => '', diskGB = String, hhmm = String;
    const el = (tag, attrs, ...rest) => rest.join('');
    const deep = {needs_confirm: [], uploading: 19}, cleanup = {deep};
    const row = {info:{cleanup}, online:true, active:[], probes:[], groups:[], free:8};
    """ + status + notice + summary + task + preview + """
    const careLabel = x => x, fmtSize = n => n + " B";
    const original = ["failed", ...Array.from({length: 300}, (_, i) => "record-"+i)].join("\\n");
    const sample = recoveryText({action:original});
    if (!sample.includes("300") || !sample.includes("record-4") || sample.includes("record-5")) throw Error("preview");
    const good = terminalStatus(row), space = cleanupReport(cleanup)[0];
    row.info.low_disk = true;
    const low = terminalStatus(row);
    row.info.low_disk = false;
    deep.uploading = 0;
    deep.needs_confirm = [{path:'/.task-recovery/'+'a'.repeat(16)+'/t_'+'1'.repeat(16)+'/'+'2'.repeat(64),
        bytes: 9, action: '补传授权失败 HTTP 409（任务不归本机）。未保存'}];
    const failed = terminalStatus(row);
    console.log(JSON.stringify([good, space, low, failed]));
    """
    result = subprocess.run(["node", "-"], input=script, text=True, capture_output=True, check=True, timeout=15)
    good, space, low, failed = json.loads(result.stdout)
    assert good["pending"] == 19 and failed["pending"] == 1
    assert good["tone"] == "ok" and not good.get("attention") and "正常" in good["text"]
    assert "19 项成果正在上传" in space and "待确认删除" not in space and "手动清理" not in space
    assert low["attention"] and "磁盘" in low["text"]
    assert failed["attention"] and not failed.get("problem") and not failed.get("hint")
    assert failed["tone"] == "ok" and "正常" in failed["text"] and failed["files"]["text"] == (
        "1 个旧任务的文件还没保存到云端（共 9 B）。原因：任务后来换了机器，服务器拒绝接收。系统会自动处理，不影响接单。")
    for lang in ("en", "ko", "es"):
        words = json.loads((STATIC / f"i18n/{lang}.json").read_text())
        assert "{0" in words["{0} 项成果正在上传"] and words["旧任务文件待保存"]
