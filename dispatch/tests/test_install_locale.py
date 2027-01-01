"""Exercise the two installers together without installing software or starting services."""
import json
import shlex
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from server import install_pkg

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = str(ROOT / "deploy/install-worker.sh")


@pytest.mark.parametrize("locale, chinese", [
    ({}, False),
    ({"LANG": ""}, False),
    ({"LANG": "C"}, False),
    ({"LANG": "C.UTF-8"}, False),
    ({"LANG": "en_US.UTF-8"}, False),
    ({"LANG": "ko_KR.UTF-8"}, False),
    ({"LANG": "zh_CN.UTF-8"}, True),
    ({"LANG": "zh_TW", "LC_MESSAGES": "C"}, False),
    ({"LANG": "C", "LC_MESSAGES": "zh_TW.UTF-8", "LC_ALL": ""}, True),
    ({"LANG": "zh", "LC_MESSAGES": "zh_CN.UTF-8", "LC_ALL": "C"}, False),
    ({"LANG": "C", "LC_MESSAGES": "en_US.UTF-8", "LC_ALL": "zh_CN.UTF-8"}, True),
])
def test_locale_precedence(tmp_path, locale, chinese):
    script = install_pkg.bootstrap_script("https://example.org", {"sha256": "x", "build": "test"})
    for args, text, status, en, zh in [
        (["bash", "-s"], script, 1, "--enroll CODE is required", "登记码"),
        (["bash", INSTALLER], "", 1, "--name is required", "指定终端名"),
        (["bash", INSTALLER, "--help"], "", 0, "Required (install)", "安装必填项"),
    ]:
        result = subprocess.run(args, input=text, text=True, timeout=10, capture_output=True,
                                env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", **locale})
        output = result.stdout + result.stderr
        assert result.returncode == status, output
        assert (zh if chinese else en) in output
        assert output.isascii() != chinese


@pytest.mark.parametrize("lang", ["C.UTF-8", "zh_CN.UTF-8"])
@pytest.mark.parametrize("failure", [None, "expired", "register"])
def test_install_output(tmp_path, lang, failure):
    pkg = install_pkg.build(ROOT)
    requests = []

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(pkg["data"])

        def do_POST(self):
            requests.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/w/enroll":
                status, data = ((403, {"error_code": "ENROLL_CODE_EXPIRED"}) if failure == "expired"
                                else (200, {"worker_token": "wkt_example"}))
            else:
                status, data = (403 if failure == "register" else 200), {"label": "站点返回的中文"}
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(data, ensure_ascii=False).encode())

    def stub(path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

    tools = tmp_path / "bin"
    stub(tools / "uname", "echo Linux")
    stub(tools / "id", 'if [[ "$1" == -un ]]; then echo ubuntu; else echo 1000; fi')
    stub(tools / "loginctl", "echo yes")
    for binary in ("systemctl", "sleep"):
        stub(tools / binary, "exit 0")
    stub(tmp_path / "agent-runtime-worker/.venv/bin/python",
         'if [[ "$1 $2" == "-m pip" ]]; then exit 0; fi\nexec ' + shlex.quote(sys.executable) + ' "$@"')
    env = {"HOME": str(tmp_path), "PATH": f"{tools}:/usr/bin:/bin", "TMPDIR": str(tmp_path), "LANG": lang,
           "AGENT_RUNTIME_CLOUD_SETUP": "1", "AGENT_RUNTIME_OSRELEASE": "/dev/null",
           "AGENT_RUNTIME_ENROLL_CODE": "enr_example"}
    with HTTPServer(("127.0.0.1", 0), Site) as site:
        thread = Thread(target=site.serve_forever, args=(0.05,))
        thread.start()
        try:
            url = f"http://127.0.0.1:{site.server_port}"
            script = install_pkg.bootstrap_script(url, pkg, "1.2.3")
            result = subprocess.run(["bash", "-s", "--", "--name", "worker", "--python", sys.executable],
                                    input=script, text=True, env=env, capture_output=True, timeout=30)
        finally:
            site.shutdown()
            thread.join()

    output = result.stdout + result.stderr
    chinese = lang.startswith("zh")
    assert result.returncode == (1 if failure == "expired" else 0), output
    assert requests == ["/install/worker.tar.gz", "/w/enroll"] + ([] if failure == "expired" else ["/w/register"])
    assert output.isascii() != chinese
    assert ("安装包已下载（版本 1.2.3）" if chinese else "Package downloaded and verified (version 1.2.3)") in output
    assert "enr_example" not in output and "wkt_example" not in output and "站点返回的中文" not in output
    if failure == "expired":
        assert ("登记码已过期" if chinese else "enrollment code has expired") in result.stderr
    elif failure == "register":
        assert "HTTP 403" in result.stderr and ("检查失败" if chinese else "check failed") in result.stdout
        assert "Connected." not in output and "已接入" not in output
    else:
        last = result.stdout.splitlines()[-1]
        assert ("已接入" if chinese else "Connected.") in last
        assert ("终端池" if chinese else "Terminals") in last
        assert ("登录自己的 Claude 或 GPT" if chinese else "Sign in to Claude or GPT") in last
        assert ("只跑本站的 API 任务" if chinese else "run API tasks only") in last
