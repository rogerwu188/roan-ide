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


# Setup of the software that customers use with a model key. The files are the same in every language.
_CLIENT_FILES = {
    "env": ("Shell", """# macOS, Linux
export ENTRY_KEY='roan-oe-EXAMPLE'
# Windows
setx ENTRY_KEY "roan-oe-EXAMPLE\""""),
    "codex": ("TOML", """model = "codex/gpt-6.2-astra"
model_provider = "roan"

[model_providers.roan]
name = "roan"
base_url = "https://api.example.com/openai/v1"
env_key = "ENTRY_KEY"
wire_api = "responses\""""),
    "claude": ("JSON", """{
  "env": {
    "ANTHROPIC_BASE_URL": "https://api.example.com/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "roan-oe-EXAMPLE",
    "ANTHROPIC_MODEL": "claude/claude-opus-5-6",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude/claude-opus-5-6"
  }
}"""),
    "workbuddy": ("JSON", """{
  "models": [
    {
      "id": "codex/gpt-6.2-astra",
      "name": "GPT",
      "vendor": "OpenAI",
      "url": "https://api.example.com/openai/v1/chat/completions",
      "apiKey": "roan-oe-EXAMPLE",
      "supportsToolCall": true,
      "supportsImages": true
    }
  ]
}"""),
    "grok": ("TOML", """[models]
default = "roan"

[model.roan]
model = "codex/gpt-6.2-astra"
name = "roan"
base_url = "https://api.example.com/openai/v1"
env_key = "ENTRY_KEY"
api_backend = "chat_completions\""""),
}

_CLIENTS = {  # i18n-skip: one page per language; {name} puts the file in
    "zh": """# 接入 Codex、Claude Code、Orca 和 WorkBuddy
用模型密钥接入后，可以聊天，也可以让模型读写你电脑上的文件、运行命令。这些操作由你的软件在你的电脑上执行，是否需要确认由软件的权限设置决定。
## 先准备三样东西
1. 密钥。管理员在「对外 API」的「模型调用」里点「新建密钥」。密钥以 `roan-oe-` 开头，只显示一次。
2. 接口地址。在「对外 API」的「接口地址」里查看。下文用 `https://api.example.com` 举例，请换成你的域名。
3. 模型名。在「可用模型」里复制，例如 `codex/…` 或 `claude/…`。下文的模型名只是例子。
## Codex
把密钥存为环境变量。Windows 设置后要重新打开终端。
{env}
打开 `~/.codex/config.toml`（Windows 为 `%USERPROFILE%\\.codex\\config.toml`），写入以下内容。前两行放在文件最上面。
{codex}
重新打开 Codex，发一句话试试。
通过 CC 代理等工具接入时，接口地址填 `https://api.example.com/openai/v1`，接口格式选 Responses，再填密钥和模型名。
## Claude Code
打开 `~/.claude/settings.json`（Windows 为 `%USERPROFILE%\\.claude\\settings.json`），加入以下内容。文件里已有 `env` 时，把这几行合并进去。
{claude}
地址到 `/anthropic` 为止，后面不要加 `/v1`。重新打开 Claude Code 即可使用。
## Orca
Orca 使用电脑上已安装的 Codex 和 Claude Code，并读取它们的配置。
1. 按上面的方法配置 Codex 或 Claude Code，先在终端里确认能正常回复。
2. 打开 Orca 的 Settings → Agents，点 Refresh。
3. 新建会话，选择 Codex 或 Claude Code。
Codex 的密钥在环境变量里。Orca 提示缺少 `ENTRY_KEY` 时，请完全退出 Orca，再重新打开。
## WorkBuddy
在模型设置里添加自定义模型，填写接口地址、密钥和模型名。也可以编辑 `~/.workbuddy-ai/models.json`（Windows 为 `%USERPROFILE%\\.workbuddy-ai\\models.json`）。不同版本的位置可能不同，以模型设置页显示的路径为准。
{workbuddy}
`url` 要填到 `/chat/completions`。文件保存为不带 BOM 的 UTF-8 编码，再重新打开 WorkBuddy，选择这个模型。
## Grok Build
按 Codex 一节设置 `ENTRY_KEY`，再把以下内容写入 `~/.grok/config.toml`。
{grok}
运行 `grok -m roan` 开始使用。
## 遇到问题
- 401：密钥填错或已停用。检查有没有多余的空格。
- 400 `model_not_found`：模型名不对，或这把密钥不能用这个模型。从「可用模型」重新复制。
- 404：地址填错。对照上面的例子检查结尾。
- 503：暂时没有可用的模型线路。提示工位版本不支持工具时，请管理员更新终端。
- 模型不能联网搜索：本站不提供 `web_search` 等由服务商运行的工具，其他功能照常使用。
""",
    "en": """# Connect Codex, Claude Code, Orca and WorkBuddy
With a model key you can chat and let the model read and edit files or run commands on your computer. Your own software does this on your computer, and its permission settings decide what needs your approval.
## Before you start
1. Key. An admin opens Public API → Model requests and selects Create key. Keys start with `roan-oe-` and are shown only once.
2. Address. Find it under Public API → Endpoints. The examples use `https://api.example.com`. Replace it with your domain.
3. Model name. Copy one from Available models, such as `codex/…` or `claude/…`. The model names below are only examples.
## Codex
Save the key as an environment variable. On Windows, open a new terminal afterwards.
{env}
Open `~/.codex/config.toml` (on Windows, `%USERPROFILE%\\.codex\\config.toml`) and add the following. Keep the first two lines at the top of the file.
{codex}
Restart Codex and send a message to check.
If you connect through a tool such as CC proxy, enter `https://api.example.com/openai/v1` as the address, choose the Responses format, then enter the key and model name.
## Claude Code
Open `~/.claude/settings.json` (on Windows, `%USERPROFILE%\\.claude\\settings.json`) and add the following. If the file already has `env`, merge these lines into it.
{claude}
The address ends with `/anthropic`. Do not add `/v1`. Restart Claude Code to use it.
## Orca
Orca runs the Codex and Claude Code installed on your computer and uses their settings.
1. Set up Codex or Claude Code as above and check in a terminal that it replies.
2. In Orca, open Settings → Agents and select Refresh.
3. Start a session and choose Codex or Claude Code.
Codex reads its key from the environment. If Orca reports that `ENTRY_KEY` is missing, quit Orca completely and open it again.
## WorkBuddy
Add a custom model in the model settings and enter the address, key and model name. You can also edit `~/.workbuddy-ai/models.json` (on Windows, `%USERPROFILE%\\.workbuddy-ai\\models.json`). The location can differ by version, so use the path shown in the model settings.
{workbuddy}
`url` must end with `/chat/completions`. Save the file as UTF-8 without BOM, restart WorkBuddy and choose this model.
## Grok Build
Set `ENTRY_KEY` as described for Codex, then add the following to `~/.grok/config.toml`.
{grok}
Run `grok -m roan` to start.
## Troubleshooting
- 401: The key is wrong or disabled. Check for extra spaces.
- 400 `model_not_found`: The model name is wrong, or this key cannot use the model. Copy it again from Available models.
- 404: The address is wrong. Compare its ending with the examples above.
- 503: No route to the model is available right now. If the message says the stations are too old for tool calls, ask an admin to update the terminals.
- No web search: Tools run by the provider, such as `web_search`, are not available here. Everything else works as usual.
""",
    "ja": """# Codex、Claude Code、Orca、WorkBuddy を接続
モデル用のキーで接続すると、チャットのほか、モデルにパソコン上のファイルの読み書きやコマンドの実行を任せられます。これらの操作はお使いのソフトがパソコン上で実行します。確認が必要かどうかは、ソフトの権限設定で決まります。
## 準備するもの
1. キー。管理者が「外部向け API」の「モデル呼び出し」で「キーを作成」を選択します。キーは `roan-oe-` で始まり、一度だけ表示されます。
2. アドレス。「外部向け API」の「API エンドポイント」で確認できます。例では `https://api.example.com` を使います。ご利用のドメインに置き換えてください。
3. モデル名。「利用可能なモデル」から `codex/…` や `claude/…` をコピーします。以下のモデル名は一例です。
## Codex
キーを環境変数に保存します。Windows では設定後に新しいターミナルを開いてください。
{env}
`~/.codex/config.toml`（Windows は `%USERPROFILE%\\.codex\\config.toml`）を開き、次の内容を追加します。最初の 2 行はファイルの先頭に置いてください。
{codex}
Codex を再起動し、メッセージを送って確認します。
CC プロキシなどのツールを使う場合は、アドレスに `https://api.example.com/openai/v1` を入力し、形式に Responses を選択して、キーとモデル名を入力します。
## Claude Code
`~/.claude/settings.json`（Windows は `%USERPROFILE%\\.claude\\settings.json`）を開き、次の内容を追加します。すでに `env` がある場合は、その中に追加してください。
{claude}
アドレスの末尾は `/anthropic` です。`/v1` は付けないでください。Claude Code を再起動すると使えます。
## Orca
Orca はパソコンにインストールされた Codex と Claude Code を起動し、それぞれの設定を使います。
1. 上の手順で Codex または Claude Code を設定し、ターミナルで応答することを確認します。
2. Orca で Settings → Agents を開き、Refresh を選択します。
3. 新しいセッションで Codex または Claude Code を選択します。
Codex のキーは環境変数から読み込まれます。`ENTRY_KEY` がないと表示された場合は、Orca を完全に終了してから開き直してください。
## WorkBuddy
モデル設定でカスタムモデルを追加し、アドレス、キー、モデル名を入力します。`~/.workbuddy-ai/models.json`（Windows は `%USERPROFILE%\\.workbuddy-ai\\models.json`）を編集することもできます。場所はバージョンによって異なるため、モデル設定に表示されるパスを使ってください。
{workbuddy}
`url` は `/chat/completions` まで入力します。BOM なしの UTF-8 で保存し、WorkBuddy を再起動してこのモデルを選択します。
## Grok Build
Codex と同じ手順で `ENTRY_KEY` を設定し、`~/.grok/config.toml` に次の内容を追加します。
{grok}
`grok -m roan` を実行して開始します。
## うまくいかないとき
- 401：キーが間違っているか、無効になっています。余分な空白がないか確認してください。
- 400 `model_not_found`：モデル名が間違っているか、このキーでは使えません。「利用可能なモデル」からコピーし直してください。
- 404：アドレスが間違っています。末尾を上の例と比べてください。
- 503：現在使えるモデルの経路がありません。ツール呼び出しに未対応と表示された場合は、管理者に端末の更新を依頼してください。
- ウェブ検索が使えない：`web_search` など、提供元が実行するツールは利用できません。ほかの機能は通常どおり使えます。
""",
    "ko": """# Codex, Claude Code, Orca, WorkBuddy 연결
모델 키로 연결하면 대화는 물론, 모델이 내 컴퓨터의 파일을 읽고 수정하거나 명령을 실행하게 할 수 있습니다. 이 작업은 사용 중인 소프트웨어가 내 컴퓨터에서 실행하며, 확인이 필요한지는 소프트웨어의 권한 설정에 따릅니다.
## 준비할 것
1. 키. 관리자가 외부 API의 모델 호출에서 키 생성을 누릅니다. 키는 `roan-oe-`로 시작하며 한 번만 표시됩니다.
2. 주소. 외부 API의 API 주소에서 확인하세요. 예시에서는 `https://api.example.com`을 사용합니다. 내 도메인으로 바꾸세요.
3. 모델 이름. 사용 가능한 모델에서 `codex/…` 또는 `claude/…`를 복사하세요. 아래 모델 이름은 예시입니다.
## Codex
키를 환경 변수로 저장하세요. Windows에서는 설정한 뒤 새 터미널을 여세요.
{env}
`~/.codex/config.toml`(Windows는 `%USERPROFILE%\\.codex\\config.toml`)을 열고 다음 내용을 추가하세요. 처음 두 줄은 파일 맨 위에 두세요.
{codex}
Codex를 다시 시작하고 메시지를 보내 확인하세요.
CC 프록시 같은 도구로 연결할 때는 주소에 `https://api.example.com/openai/v1`을 입력하고 형식으로 Responses를 선택한 다음 키와 모델 이름을 입력하세요.
## Claude Code
`~/.claude/settings.json`(Windows는 `%USERPROFILE%\\.claude\\settings.json`)을 열고 다음 내용을 추가하세요. 이미 `env`가 있으면 그 안에 합치세요.
{claude}
주소는 `/anthropic`으로 끝납니다. 뒤에 `/v1`을 붙이지 마세요. Claude Code를 다시 시작하면 사용할 수 있습니다.
## Orca
Orca는 컴퓨터에 설치된 Codex와 Claude Code를 실행하고 그 설정을 사용합니다.
1. 위 방법으로 Codex 또는 Claude Code를 설정하고 터미널에서 응답하는지 확인하세요.
2. Orca에서 Settings → Agents를 열고 Refresh를 누르세요.
3. 새 세션에서 Codex 또는 Claude Code를 선택하세요.
Codex는 환경 변수에서 키를 읽습니다. Orca에 `ENTRY_KEY`가 없다고 표시되면 Orca를 완전히 종료한 뒤 다시 여세요.
## WorkBuddy
모델 설정에서 사용자 지정 모델을 추가하고 주소, 키, 모델 이름을 입력하세요. `~/.workbuddy-ai/models.json`(Windows는 `%USERPROFILE%\\.workbuddy-ai\\models.json`)을 직접 편집해도 됩니다. 위치는 버전마다 다를 수 있으니 모델 설정에 표시된 경로를 사용하세요.
{workbuddy}
`url`은 `/chat/completions`까지 입력하세요. BOM 없는 UTF-8로 저장하고 WorkBuddy를 다시 시작한 뒤 이 모델을 선택하세요.
## Grok Build
Codex와 같은 방법으로 `ENTRY_KEY`를 설정하고 `~/.grok/config.toml`에 다음 내용을 추가하세요.
{grok}
`grok -m roan`을 실행해 시작하세요.
## 문제 해결
- 401: 키가 잘못되었거나 사용 중지되었습니다. 불필요한 공백이 없는지 확인하세요.
- 400 `model_not_found`: 모델 이름이 잘못되었거나 이 키로 사용할 수 없는 모델입니다. 사용 가능한 모델에서 다시 복사하세요.
- 404: 주소가 잘못되었습니다. 끝부분을 위 예시와 비교하세요.
- 503: 지금 사용할 수 있는 모델 경로가 없습니다. 도구 호출을 지원하지 않는 버전이라고 표시되면 관리자에게 단말 업데이트를 요청하세요.
- 웹 검색이 안 될 때: `web_search`처럼 제공업체가 실행하는 도구는 지원하지 않습니다. 다른 기능은 그대로 사용할 수 있습니다.
""",
    "es": """# Conectar Codex, Claude Code, Orca y WorkBuddy
Con una clave de modelo puedes chatear y dejar que el modelo lea y edite archivos o ejecute comandos en tu equipo. Lo hace tu propio programa en tu equipo, y sus permisos deciden qué necesita tu aprobación.
## Antes de empezar
1. Clave. Un administrador abre API pública → Llamadas a modelos y pulsa Crear clave. Las claves empiezan por `roan-oe-` y solo se muestran una vez.
2. Dirección. Está en API pública → Dirección de la API. Los ejemplos usan `https://api.example.com`. Cámbiala por tu dominio.
3. Nombre del modelo. Cópialo de Modelos, por ejemplo `codex/…` o `claude/…`. Los nombres de abajo son solo ejemplos.
## Codex
Guarda la clave como variable de entorno. En Windows, abre después un terminal nuevo.
{env}
Abre `~/.codex/config.toml` (en Windows, `%USERPROFILE%\\.codex\\config.toml`) y añade lo siguiente. Deja las dos primeras líneas al principio del archivo.
{codex}
Reinicia Codex y envía un mensaje para comprobarlo.
Si te conectas con una herramienta como CC proxy, usa la dirección `https://api.example.com/openai/v1`, elige el formato Responses e introduce la clave y el nombre del modelo.
## Claude Code
Abre `~/.claude/settings.json` (en Windows, `%USERPROFILE%\\.claude\\settings.json`) y añade lo siguiente. Si el archivo ya tiene `env`, incluye estas líneas dentro.
{claude}
La dirección termina en `/anthropic`. No añadas `/v1`. Reinicia Claude Code para usarlo.
## Orca
Orca ejecuta el Codex y el Claude Code instalados en tu equipo y usa su configuración.
1. Configura Codex o Claude Code como se indica arriba y comprueba en un terminal que responde.
2. En Orca, abre Settings → Agents y pulsa Refresh.
3. Inicia una sesión y elige Codex o Claude Code.
Codex lee la clave del entorno. Si Orca indica que falta `ENTRY_KEY`, ciérralo por completo y vuelve a abrirlo.
## WorkBuddy
Añade un modelo personalizado en los ajustes de modelos e introduce la dirección, la clave y el nombre del modelo. También puedes editar `~/.workbuddy-ai/models.json` (en Windows, `%USERPROFILE%\\.workbuddy-ai\\models.json`). La ubicación puede variar según la versión. Usa la ruta que aparece en los ajustes de modelos.
{workbuddy}
`url` debe terminar en `/chat/completions`. Guarda el archivo en UTF-8 sin BOM, reinicia WorkBuddy y elige este modelo.
## Grok Build
Configura `ENTRY_KEY` como en Codex y añade lo siguiente a `~/.grok/config.toml`.
{grok}
Ejecuta `grok -m roan` para empezar.
## Solución de problemas
- 401: La clave es incorrecta o está desactivada. Comprueba que no haya espacios de más.
- 400 `model_not_found`: El nombre del modelo es incorrecto o esta clave no puede usarlo. Cópialo de nuevo de Modelos.
- 404: La dirección es incorrecta. Compara el final con los ejemplos de arriba.
- 503: Ahora no hay ninguna ruta disponible para el modelo. Si el mensaje indica que los terminales no admiten herramientas, pide a un administrador que los actualice.
- Sin búsqueda web: Las herramientas que ejecuta el proveedor, como `web_search`, no están disponibles. Todo lo demás funciona con normalidad.
""",
}


def with_client_guide(body: bytes, lang: str) -> bytes:
    """Insert the localized client setup page right behind the overview of the model API."""
    title, lead, *lines = _CLIENTS[lang].splitlines()
    out = []
    for line in lines:
        if line[:1] == "{":
            kind, code = _CLIENT_FILES[line.strip("{}")]
            out.append(f'<pre data-lang="{kind}"><code>{escape(code, quote=False)}</code></pre>')
        elif line.startswith("## "):
            out.append(f"<h2>{escape(line[3:])}</h2>")
        elif item := _ITEM.match(line):
            tag = "ul" if item[1] == "-" else "ol"
            if out[-1].endswith(f"</{tag}>"):
                out[-1] = out[-1].removesuffix(f"</{tag}>") + f"<li>{_inline(item[2])}</li></{tag}>"
            else:
                out.append(f"<{tag}><li>{_inline(item[2])}</li></{tag}>")
        else:
            out.append(f"<p>{_inline(line)}</p>")
    page = dict(id="openai-entry/clients", title=title[2:], level=2, lang=lang, lead=_inline(lead), html="\n".join(out))
    book = json.loads(body)
    for part in book["parts"]:
        if part["pages"][0]["id"] == "openai-entry":
            part["pages"].insert(1, page)
    return json.dumps(book, ensure_ascii=False).encode()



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
