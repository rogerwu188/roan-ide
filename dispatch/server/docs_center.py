"""Offline HTML for the Markdown dialect used by the three published API guides."""
import json
import re
from html import escape

from server import i18n, self_host_release

# Only these files are published. Cross-document Markdown links use the same slugs.
GUIDES = {
    "openai-entry.md": ("openai-entry", "模型调用", "Model API"),
    "API.md": ("tasks", "任务提交", "Task API"),
    "model-channels.md": ("model-channels", "模型接入", "Model channels"),
}

_INLINE = re.compile(r"`([^`]+)`|\*\*(.+?)\*\*|\[([^\]]+)\]\(([^\s)]+)\)")
_ITEM = re.compile(r"(-|\d+\.) (.+)")


_TERMINAL = {  # i18n-skip: one manual page per language
    "zh": (
        "专属终端",
        "每人都有一台常开的电脑时，适合使用专属终端。几个人共用一台电脑时，建议保留共享。",
        ("管理员开启", "在设置里打开「终端使用方式」，选择「专属」开始准备。准备期间仍共享终端。核对认领名单后，点击「启用」。未认领的成员可以稍后认领，任务会先排队。"),
        ("认领自己的终端", "在「接入工具」点击「接入我的终端」，复制命令到自己的电脑上运行，再登录账号。已有终端可在终端池点击「认领」。换电脑时，请管理员先解除原终端。"),
        ("终端离线时", "任务会等待你的终端上线，不会转给别人。离线等待超过 10 分钟会提醒你一次。终端上线后自动开始，中断的任务会从保留的进度继续。"),
        ("退回共享", "管理员可随时在「终端使用方式」点击「退回共享」。正在运行的任务会做完，排队的任务立即恢复共享。"),
    ),
    "en": (
        "Dedicated terminals",
        "Use dedicated terminals if everyone has a computer they leave on. If several people use one computer, keep shared use.",
        ("Set up as an admin", "In Settings, open Terminal sharing and select Dedicated to start setup. Terminals stay shared during setup. Review the claims and select Enable. Members can claim later. Their tasks will wait until then."),
        ("Claim your terminal", "In Connect tools, select Connect my terminal. Copy and run the command on your computer, then sign in. For an existing terminal, select Claim in the terminal pool. Ask an admin to release your old terminal before switching computers."),
        ("When your terminal is offline", "Tasks wait for your terminal and never move to someone else’s. You get one reminder after a task has waited more than 10 minutes. Work starts automatically when you reconnect. Interrupted tasks resume from saved progress."),
        ("Return to shared use", "An admin can select Return to shared use in Terminal sharing at any time. Running tasks finish where they started. Queued tasks can use the pool immediately."),
    ),
    "ja": (
        "専用端末",
        "各メンバーに常時起動しているパソコンがある場合は専用端末が適しています。複数人で 1 台のパソコンを使う場合は共有をおすすめします。",
        ("管理者による設定", "設定で「端末の利用方式」を開き、「専用」を選択します。準備中は端末を共有できます。登録状況を確認し、「有効にする」をクリックします。メンバーは後からでも登録できます。登録するまでタスクは待機します。"),
        ("自分の端末を登録", "「ツール接続」で「自分の端末を接続」を選択します。コマンドを自分のパソコンにコピーして実行し、ログインします。既存の端末は端末プールの「登録」を選択します。パソコンを変更する場合は、先に管理者に元の端末の解除を依頼してください。"),
        ("端末がオフラインの場合", "タスクは自分の端末がオンラインに戻るまで待機します。他の人の端末には移りません。待ち時間が 10 分を超えると一度だけ通知されます。再接続後に自動で実行が始まり、中断したタスクは保存済みの進捗から再開します。"),
        ("共有に戻す", "管理者は「端末の利用方式」でいつでも「共有に戻す」を選択できます。実行中のタスクはそのまま完了し、待機中のタスクはすぐに共有に戻ります。"),
    ),
    "ko": (
        "전용 터미널",
        "각자 항상 켜 두는 컴퓨터가 있다면 전용 터미널을 사용하세요. 여러 명이 컴퓨터 한 대를 함께 쓴다면 공유를 권장합니다.",
        ("관리자 설정", "설정의 터미널 사용 방식에서 전용을 선택하고 준비를 시작하세요. 준비 중에는 터미널을 공유합니다. 등록 현황을 확인한 뒤 사용 시작을 누르세요. 나중에 등록해도 되지만 등록할 때까지 작업은 대기합니다."),
        ("내 터미널 등록", "도구 연결에서 내 터미널 연결을 누르세요. 명령어를 복사해 내 컴퓨터에서 실행하고 계정에 로그인하세요. 기존 터미널은 터미널 풀에서 등록을 누르세요. 컴퓨터를 바꾸려면 먼저 관리자에게 기존 터미널 해제를 요청하세요."),
        ("오프라인일 때", "다른 사람의 터미널로 작업을 보내지 않고 내 터미널을 기다립니다. 10분 넘게 기다리면 한 번 알림을 받습니다. 다시 연결되면 작업이 자동으로 시작되고 중단된 작업은 저장된 지점부터 계속됩니다."),
        ("공유로 돌아가기", "관리자는 언제든지 터미널 사용 방식에서 공유로 돌아가기를 누를 수 있습니다. 실행 중인 작업은 그대로 끝나고 대기 중인 작업은 즉시 공유 터미널을 사용합니다."),
    ),
    "es": (
        "Terminales exclusivos",
        "Elige el uso exclusivo si cada persona tiene un equipo que deja encendido. Si varias personas usan el mismo equipo, recomendamos el uso compartido.",
        ("Activar como administrador", "En Configuración, abre Uso de terminales y elige Exclusivo para iniciar la preparación. Durante este paso se siguen compartiendo los terminales. Revisa las asignaciones y pulsa Activar. Quien aún no tenga terminal podrá reclamarlo después. Sus tareas esperarán hasta entonces."),
        ("Reclamar tu terminal", "En Integraciones, pulsa Conectar mi terminal. Copia y ejecuta el comando en tu equipo e inicia sesión. Para un terminal existente, pulsa Reclamar en el grupo de terminales. Antes de cambiar de equipo, pide al administrador que desvincule el anterior."),
        ("Si se desconecta tu terminal", "Tus tareas esperan a tu terminal y no pasan al de otra persona. Si la espera supera los 10 minutos, recibirás un aviso una sola vez. Al volver a conectarte, las tareas empiezan automáticamente y las interrumpidas continúan desde el último avance guardado."),
        ("Volver al uso compartido", "El administrador puede pulsar Volver al uso compartido en Uso de terminales en cualquier momento. Las tareas en curso terminan donde empezaron y las que están en cola vuelven a usar el grupo de inmediato."),
    ),
}


def with_terminal_guide(body: bytes, lang: str) -> bytes:
    """Insert the localized page next to the existing terminal setup guide."""
    book = json.loads(body)
    title, lead, *sections = _TERMINAL[lang]
    page = dict(id="terminal", title=title, lang=lang, lead=escape(lead),
                html="".join(f"<h2>{escape(h)}</h2><p>{escape(p)}</p>" for h, p in sections))
    for part in book["parts"]:
        for i, item in enumerate(part["pages"]):
            if item["id"] == "2.3":
                part["pages"].insert(i + 1, page)
                return json.dumps(book, ensure_ascii=False).encode()
    return body


def with_self_deployment(body: bytes, chapter: bytes, *, mirror: bool) -> bytes:
    """Add one language of the printed chapter before Reference, preserving bookmarks."""
    book = json.loads(body)
    if mirror:
        chapter = chapter.replace(b"ROAN IDE", b"IDE")
    part = json.loads(chapter)
    # The printed guide and mirrors keep the documented installer examples.
    # Prefer the published commands when reading on the primary site.
    if not mirror:
        release = self_host_release.values()
        for page in part["pages"]:
            if page["id"] in ("5.3", "5.9") and all(release.values()):
                page["links"].append((part["title"], f'/self-host?lang={part["lang"]}'))
            if page["id"] == "5.3":
                for key in ("INSTALL", "BUILD"):
                    command = release[key]
                    if command:
                        pattern = rf'(<pre data-lang="Shell" data-command="{key}"><code>)[^<]*(</code></pre>)'
                        page["html"] = re.sub(pattern, lambda m: m[1] + escape(command) + m[2], page["html"])
    book["parts"].insert(-1, part)
    return json.dumps(book, ensure_ascii=False).encode()


def _inline(text: str) -> str:
    """No raw HTML, embedded resources or unrecognized URL schemes."""
    out, pos = [], 0
    for match in _INLINE.finditer(text):
        out.append(escape(text[pos:match.start()]))
        code, strong, label, target = match.groups()
        if code:
            out.append(f"<code>{escape(code)}</code>")
        elif strong:
            out.append(f"<strong>{escape(strong)}</strong>")
        elif target in GUIDES:
            out.append(f'<a href="#docs/api/{GUIDES[target][0]}">{escape(label)}</a>')
        elif target.startswith("https://"):
            out.append(f'<a href="{escape(target)}" target="_blank" rel="noopener noreferrer">{escape(label)}</a>')
        else:
            out.append(escape(label))
        pos = match.end()
    return "".join(out) + escape(text[pos:])


def _row(line: str, tag: str) -> str:
    cells = line.strip("|").split("|")
    return "<tr>" + "".join(f"<{tag}>{_inline(c.strip())}</{tag}>" for c in cells) + "</tr>"


# A published page with the same slug keeps existing help links useful on a mirror.
_MIRROR_CHANNELS = (  # i18n-skip: all five languages on the same documentation page
    """# 模型接入

在「模型接入」查看通道状态和型号，或在终端登录订阅账号。管理员可在「设置 › 可用模型」修改 GPT 推理强度。

English — View channel status and models or sign in to a subscription on your terminal. Admins can change GPT reasoning effort in Settings → Available models.

日本語　「モデル接続」でチャネルの状態とモデルを確認するか、端末でサブスクリプションアカウントにログインします。管理者は「設定」→「利用可能なモデル」で GPT の推論の強度を変更できます。

한국어 — 채널 상태와 모델을 확인하거나 터미널에서 구독 계정에 로그인하세요. 관리자는 설정 → 사용 가능한 모델에서 GPT 추론 강도를 변경할 수 있습니다.

Español — Consulta el estado de los canales y los modelos o inicia sesión con tu suscripción en el terminal. Los administradores pueden cambiar el esfuerzo de razonamiento de GPT en Ajustes → Modelos disponibles.
"""
)


def render(filename: str, source: str, *, mirror=False) -> dict:
    """Turn each heading into a shareable section. Consume fenced blocks before looking for headings."""
    slug, label, english = GUIDES[filename]
    pages, body = [], []
    if mirror and filename == "model-channels.md":
        source = _MIRROR_CHANNELS
    # Sections and inline notes about primary administration are marked in the shared guides.
    source = re.sub(r"<!-- primary -->(.*?)<!-- /primary -->", "" if mirror else r"\1", source, flags=re.S)
    lines = source.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            continue
        if line.startswith("```"):
            start = i
            while i < len(lines) and lines[i] != "```":
                i += 1
            code = escape("\n".join(lines[start:i]), quote=False)
            body.append(f'<pre data-lang="{escape(line[3:].strip())}"><code>{code}</code></pre>')
            i += 1
        elif heading := re.fullmatch(r"(#{1,3}) (.+)", line):
            if pages:
                pages[-1]["html"] = "\n".join(body)
                body.clear()
            marks, title = heading.groups()
            section = slug
            if len(marks) > 1:
                section += "/" + re.sub(r"[^\w]+", "-", title.lower()).strip("-")
            pages.append(dict(id=section, title=title, level=len(marks)))
        elif line.startswith("|") and i < len(lines) and re.fullmatch(r"\|[ |:-]+\|", lines[i]):
            i += 1
            body.append("<table><thead>" + _row(line, "th") + "</thead><tbody>")
            while i < len(lines) and lines[i].startswith("|"):
                body.append(_row(lines[i], "td"))
                i += 1
            body.append("</tbody></table>")
        elif first := _ITEM.match(line):
            tag = "ul" if first[1] == "-" else "ol"
            body.append(f"<{tag}>")
            i -= 1
            while i < len(lines) and (item := _ITEM.match(lines[i])):
                text = item[2]
                i += 1
                while i < len(lines) and lines[i].startswith("  "):
                    text += " " + lines[i].strip()
                    i += 1
                body.append("<li>" + _inline(text) + "</li>")
            body.append(f"</{tag}>")
        else:
            while i < len(lines) and lines[i].strip() and not lines[i].startswith(("#", "|", "```", "- ")) and not _ITEM.match(lines[i]):
                line += " " + lines[i].strip()
                i += 1
            body.append("<p>" + _inline(line) + "</p>")
    if not pages:
        raise ValueError(f"Missing title in {filename}")
    pages[-1]["html"] = "\n".join(body)
    return dict(title=label, english=english, pages=pages)


def japanese_guides(body: bytes) -> bytes:
    """Translate catalogued text in published guides, preserving examples, identifiers and links."""
    book = json.loads(body)
    for part in book["parts"]:
        for page in part["pages"]:
            page["title"] = i18n.tr("ja", page["title"])
            parts = re.split(r"(<code>.*?</code>)", page["html"], flags=re.S)
            page["html"] = "".join(s if i % 2 else i18n.page(s, "ja") for i, s in enumerate(parts))
    return json.dumps(book, ensure_ascii=False).encode()
