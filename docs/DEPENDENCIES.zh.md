# ROAN OS 服务端依赖与分发许可

范围包括 [服务端](../dispatch/requirements.txt)、[工位](../dispatch/deploy/requirements-worker.txt)、安装器、网页内嵌代码和[测试工具](../dispatch/requirements-dev.txt)。IDE 另见 [NOTICE](../NOTICE)。

**结论**。按当前源码包和安装方式，未发现必须替换的 Python 运行库或内嵌代码。Windows 安装器的压缩模块有专门的链接例外。Chrome 和 Claude Code 是另行获取的专有程序。代理出口网段由管理员自行导入。地区名随包提供，并附 Unicode 许可。

“可”指保留原组件授权和声明后可随 [AGPL-3.0](../dispatch/LICENSE) 项目分发。分发修改版和二进制包时还应按第 4 至 6 条提供协议、修改说明和对应源码。修改后通过网络提供服务时按第 13 条向用户提供对应源码。购买 ROAN OS 商业授权不改变第三方许可。

## 包内代码与数据

| 组件 | 随包位置或来源 | 许可 | 能否一起分发及条件 |
| --- | --- | --- | --- |
| Tabler Icons | 管理页内嵌图标，[声明](../dispatch/third-party/tabler-icons/LICENSE) | MIT | 可，保留作者与许可 |
| QRCode for JavaScript | [管理页](../dispatch/server/static/admin.html) 中来自 qrcode-terminal 的 QRCode 代码 | MIT | 可，保留 Kazuhiko Arase 的内嵌声明 |
| @xterm/xterm 6.0.0 | 网页终端 JS 和 CSS，[许可](../dispatch/server/static/xterm/LICENSE) | MIT | 可，保留 CSS 内的署名和许可文件 |
| @xterm/addon-fit 0.11.0 | 终端尺寸适配，[许可](../dispatch/server/static/xterm/LICENSE-addon-fit) | MIT | 可，保留许可 |
| NSIS 安装程序及标准插件 | [安装脚本](../dispatch/server/windows/setup.nsi) 与 setup-base.exe | [Zlib](https://nsis.sourceforge.io/License) | 可，保留来源，标明修改，不冒称原作者 |
| NSIS 的 LZMA 压缩模块 | 上述安装器选择的压缩方式 | [CPL-1.0 及 NSIS 链接例外](https://nsis.sourceforge.io/License) | 有条件。例外允许链接，模块仍按原许可分发，保留声明并提供[模块源码获取途径](https://sourceforge.net/projects/nsis/files/NSIS%203/)。不能直接把 CPL 源码改授 AGPL。若无法确认例外或提供相应源码，改用 NSIS 的 zlib 压缩并按 [build.sh](../dispatch/server/windows/build.sh) 重建 |
| Cloudflare 出口网段 | [Cloudflare 官方列表](https://api.cloudflare.com/local-ip-ranges.csv) | 文件未标再分发许可 | 不随包分发。管理员可按[安装指南](INSTALL.md#选项与注意事项)从官方地址导入 |
| iCloud Private Relay 出口网段 | [Apple 官方列表](https://mask-api.icloud.com/egress-ip-ranges.csv) | 文件未标再分发许可 | 不随包分发。同一条[导入命令](../dispatch/server/import_proxy_ranges.py)获取两份列表，未导入时不标记代理出口 |
| 多语言地区名 | [地区表](../dispatch/server/regions.json)，来自 Unicode CLDR 32.0.1 的 `common/main` | [Unicode 数据许可](../dispatch/server/UNICODE-LICENSE.txt) | 可，保留版权和许可声明。用 [Python 标准库脚本](../dispatch/scripts/build_regions.py)离线生成，保留项目对简称及更名地区的译法，覆盖 250 个地区的中、英、日、韩、西五种语言 |
| 产品名称和标识 | 接入工具和平台图标 | 各权利人商标及使用规则 | 仅作识别。分发前核对使用规范，不确定时改为纯文字 |

## Python 运行依赖

按 2027 年 1 月 1 日的依赖文件解析 Linux 上的 Python 3.10、3.11、3.12 和 Windows 上的 Python 3.12，另核对测试环境的包元数据。每行链接指向 PyPI。列出的版本覆盖这些解析结果和测试环境，间接依赖可随安装时间改变。安装器用 pip 获取依赖，源码包没有打包这些 wheel。重新打包二进制库时也要保留其中的第三方声明和相应源码。

| 包 | 版本 | 用途 | 许可 | 能否一起分发及条件 |
| --- | --- | --- | --- | --- |
| [fastapi](https://pypi.org/project/fastapi/) | 0.162.5、0.167.0 | 服务端路由 | MIT | 可，保留版权和许可 |
| [uvicorn](https://pypi.org/project/uvicorn/) | 0.54.0、0.56.0 | 运行服务 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [httpx](https://pypi.org/project/httpx/) | 0.28.1、0.29.0 | 服务端与工位 HTTP 请求 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [sse-starlette](https://pypi.org/project/sse-starlette/) | 3.5.1、3.7.1 | 事件流 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [mcp](https://pypi.org/project/mcp/) | 2.3.0 | 工具接入 | MIT | 可，保留版权和许可 |
| [cryptography](https://pypi.org/project/cryptography/) | 51.0.1 | 服务端与工位加密 | Apache-2.0 OR BSD-3-Clause | 可，选用 BSD，保留声明，核对 wheel 内的 OpenSSL |
| [python-multipart](https://pypi.org/project/python-multipart/) | 0.0.32、0.0.37 | 文件上传 | Apache-2.0 | 可，保留许可和适用的 NOTICE，注明修改 |
| [websockets](https://pypi.org/project/websockets/) | 16.1.1 | 服务端与工位长连接 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [annotated-doc](https://pypi.org/project/annotated-doc/) | 0.0.6、0.0.7 | 接口文档 | MIT | 可，保留版权和许可 |
| [annotated-types](https://pypi.org/project/annotated-types/) | 0.8.0、0.9.0 | 类型约束 | MIT | 可，保留版权和许可 |
| [anyio](https://pypi.org/project/anyio/) | 4.16.0、4.17.0 | 异步通信 | MIT | 可，保留版权和许可 |
| [attrs](https://pypi.org/project/attrs/) | 26.2.0 | 数据结构 | MIT | 可，保留版权和许可 |
| [certifi](https://pypi.org/project/certifi/) | 2026.11.20 | 根证书 | MPL-2.0 | 可，保留 MPL，提供所分发证书文件的对应源码及改动 |
| [cffi](https://pypi.org/project/cffi/) | 2.1.1 | 调用本地库 | MIT-0 | 可，允许再分发 |
| [click](https://pypi.org/project/click/) | 8.5.1 | 命令行 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [exceptiongroup](https://pypi.org/project/exceptiongroup/) | 1.3.2 | Python 3.10 异常组 | MIT | 可，保留版权和许可 |
| [h11](https://pypi.org/project/h11/) | 0.16.0 | HTTP 协议 | MIT | 可，保留版权和许可 |
| [httpcore](https://pypi.org/project/httpcore/) | 1.0.9 | HTTPX 连接池 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [httpcore2](https://pypi.org/project/httpcore2/) | 2.14.0、2.18.4 | HTTPX2 连接池 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [httpx2](https://pypi.org/project/httpx2/) | 2.14.0、2.18.4 | MCP 网络请求 | 2.14.0 为 BSD-3-Clause，2.18.4 为 BSD-3-Clause AND MIT | 可，按版本保留一份或两份声明 |
| [idna](https://pypi.org/project/idna/) | 3.22 | 国际化域名 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [jsonschema](https://pypi.org/project/jsonschema/) | 4.26.0 | JSON 校验 | MIT | 可，保留版权和许可 |
| [jsonschema-specifications](https://pypi.org/project/jsonschema-specifications/) | 2025.9.1 | JSON 规范 | MIT | 可，保留版权和许可 |
| [mcp-types](https://pypi.org/project/mcp-types/) | 2.3.0 | MCP 数据类型 | MIT | 可，保留版权和许可 |
| [opentelemetry-api](https://pypi.org/project/opentelemetry-api/) | 1.46.2 | 跟踪接口 | Apache-2.0 | 可，保留许可和适用的 NOTICE，注明修改 |
| [pycparser](https://pypi.org/project/pycparser/) | 3.11、3.12、3.13 | C 声明解析 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [pydantic](https://pypi.org/project/pydantic/) | 2.14.4 | 请求校验 | MIT | 可，保留版权和许可 |
| [pydantic-core](https://pypi.org/project/pydantic-core/) | 2.50.5 | 校验引擎 | MIT | 可，保留版权和许可 |
| [pyjwt](https://pypi.org/project/pyjwt/) | 2.15.1 | 令牌处理 | MIT | 可，保留版权和许可 |
| [pywin32](https://pypi.org/project/pywin32/) | 312 | 原生 Windows 条件依赖 | PSF、BSD、MIT、Scintilla、LGPL-2.1 等 | 可，按组件分别履约，见下文 |
| [referencing](https://pypi.org/project/referencing/) | 0.37.0 | JSON 引用 | MIT | 可，保留版权和许可 |
| [rpds-py](https://pypi.org/project/rpds-py/) | 0.30.0、2026.12.2、2026.9.1 | 持久化数据结构 | MIT | 可，保留版权和许可 |
| [starlette](https://pypi.org/project/starlette/) | 1.11.2、1.7.0 | Web 框架 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [truststore](https://pypi.org/project/truststore/) | 0.10.5 | 系统信任库 | MIT | 可，保留版权和许可 |
| [typing-extensions](https://pypi.org/project/typing-extensions/) | 4.16.0 | 类型兼容 | PSF-2.0 | 可，保留声明，注明修改 |
| [typing-inspection](https://pypi.org/project/typing-inspection/) | 0.4.5 | 类型检查 | MIT | 可，保留版权和许可 |

前八项为直接依赖。websockets 的 [BSD 声明](../dispatch/third-party/websockets/LICENSE) 也随源码提供。cryptography 的二进制包可能含 OpenSSL，使用 OpenSSL 3 时保留 Apache-2.0 声明。certifi 的证书文件按 [MPL-2.0](https://www.mozilla.org/en-US/MPL/2.0/FAQ/) 单独保留许可，附上[相应版本源码](https://pypi.org/project/certifi/2026.11.20/#files)。

[pywin32](https://pypi.org/project/pywin32/312/) 仅在原生 Windows 条件下引入。wheel 内 PythonWin 和 win32 系列使用 BSD 类条款，IDLE 沿用 Python 许可，Scintilla 和 MAPIStubLibrary 分别按 Scintilla 和 MIT 许可分发。adodbapi 使用 LGPL-2.1，保持独立可替换，提供相应源文件并保留许可。使用 WSL 时按 Linux 环境安装。

## 可选的工位检查

| 包 | 用途 | 许可 | 能否一起分发及条件 |
| --- | --- | --- | --- |
| [pyflakes](https://github.com/PyCQA/pyflakes/blob/main/LICENSE) | [检查未定义的名称](../dispatch/worker/merge_names.py)，未安装时用 Python 标准库 | MIT | 可，保留版权和许可 |

## 开发和测试

| 包 | 版本 | 用途 | 许可 | 能否一起分发及条件 |
| --- | --- | --- | --- | --- |
| [greenlet](https://pypi.org/project/greenlet/) | 3.5.6 | 测试工具 | MIT AND PSF-2.0 | 可，两份许可均保留 |
| [iniconfig](https://pypi.org/project/iniconfig/) | 2.3.1 | 测试工具 | MIT | 可，保留版权和许可 |
| [nodejs-wheel-binaries](https://pypi.org/project/nodejs-wheel-binaries/) | 24.19.0 | 测试工具 | MIT | 可，保留 Node.js 及内含组件的声明 |
| [packaging](https://pypi.org/project/packaging/) | 26.4 | 测试工具 | Apache-2.0 OR BSD-2-Clause | 可，选用 BSD，保留声明 |
| [playwright](https://pypi.org/project/playwright/) | 1.66.0 | 测试工具 | Apache-2.0 | 可，保留适用声明，浏览器另计 |
| [pluggy](https://pypi.org/project/pluggy/) | 1.7.0 | 测试工具 | MIT | 可，保留版权和许可 |
| [pygments](https://pypi.org/project/pygments/) | 2.21.1 | 测试工具 | BSD-2-Clause | 可，保留版权及免责条款 |
| [pytest](https://pypi.org/project/pytest/) | 9.2.0 | 测试工具 | MIT | 可，保留版权和许可 |
| [colorama](https://pypi.org/project/colorama/) | 按平台解析 | Windows 测试 | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [tomli](https://pypi.org/project/tomli/) | 按平台解析 | Python 3.10 测试 | MIT | 可，保留版权和许可 |

以下测试库由测试环境另行提供，未固定版本。前两项供接口兼容测试使用，后两项供[二维码识别测试](../dispatch/tests/test_trial_ui.py)使用。

| 包 | 许可 | 能否一起分发及条件 |
| --- | --- | --- |
| [OpenAI Python SDK](https://github.com/openai/openai-python/blob/main/LICENSE) | Apache-2.0 | 可，保留许可和适用声明，注明修改 |
| [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python/blob/main/LICENSE) | Apache-2.0 | 可，保留许可和适用声明，注明修改 |
| [opencv-python](https://pypi.org/project/opencv-python/) | 打包脚本 MIT，OpenCV 4.5 起为 Apache-2.0，旧版为 BSD | 可，保留各组件声明。二进制包中的 FFmpeg 和 Qt 需另核对，按 LGPL 提供对应源码和替换方式。无图形界面的测试可用 headless 版本免带 Qt |
| [NumPy](https://numpy.org/doc/stable/license.html) | BSD-3-Clause | 可，保留声明及 wheel 内数学库等组件的授权 |

## 独立安装的程序

安装脚本、工位或测试会调用下列独立程序。它们的程序文件不在 ROAN OS 源码包内。表中的“独立分发”指把不同程序原样放在同一介质，分别遵守各自条款。GPL-2.0-only 代码不能直接并入 AGPL-3.0 程序。需要组合代码时请换用兼容库，或保留进程边界。

| 工具 | 许可 | 能否一起分发及条件 |
| --- | --- | --- |
| [CPython、venv](https://docs.python.org/3/license.html) | PSF-2.0 等 | 可，附 Python 及内含组件声明 |
| [pip](https://github.com/pypa/pip) | MIT | 可，保留许可和自带库声明 |
| [OpenSSL 3](https://openssl-library.org/source/license/) | Apache-2.0 | 可，保留许可、声明和修改说明 |
| [SQLite](https://sqlite.org/copyright.html) | 公有领域 | 可 |
| [HAProxy](https://github.com/haproxy/haproxy/blob/master/LICENSE) | GPL-2.0，部分头文件 LGPL，含 OpenSSL 例外 | 可独立分发，附原许可及相应源码 |
| [Certbot](https://github.com/certbot/certbot) | Apache-2.0 | 可，保留许可及适用声明 |
| [ca-certificates](https://packages.ubuntu.com/noble/ca-certificates) | 证书及打包代码分别许可，含 MPL-2.0 | 可独立分发，保留发行版版权清单与源码入口 |
| [curl](https://curl.se/docs/copyright.html) | curl | 可，保留声明 |
| [Git](https://git-scm.com/about/free-and-open-source) | GPL-2.0-only | 可独立分发，附相应源码 |
| [OpenSSH](https://github.com/openssh/openssh-portable/blob/master/LICENCE) | BSD、ISC 等 | 可独立分发，保留各项声明 |
| [Bash](https://www.gnu.org/software/bash/) | GPL-3.0-or-later | 可独立分发，附相应源码 |
| [systemd](https://github.com/systemd/systemd) | LGPL-2.1-or-later 等 | 可独立分发，附相应源码，保持库可替换 |
| [Node.js](https://github.com/nodejs/node/blob/main/LICENSE) | MIT 及随附组件许可 | 可，保留完整 LICENSE |
| [npm CLI](https://github.com/npm/cli) | Artistic-2.0 | 可，按其条款分发并保留自带依赖的许可 |
| [mcp-remote](https://github.com/punkpeye/mcp-remote) | MIT | 可，保留声明 |
| [bubblewrap](https://github.com/containers/bubblewrap) | LGPL-2.1-or-later | 可独立分发，附相应源码 |
| [socat](http://www.dest-unreach.org/socat/) | GPL-2.0 | 可独立分发，附相应源码 |
| [RustDesk 客户端](https://github.com/rustdesk/rustdesk) | AGPL-3.0 | 可独立分发，核对相应版本源码及品牌条款 |
| [Codex CLI](https://github.com/openai/codex) | Apache-2.0 | 可，保留许可和适用声明 |
| [Gemini CLI](https://github.com/google-gemini/gemini-cli) | Apache-2.0 | 可，保留许可和适用声明 |
| [Claude Code](https://github.com/anthropics/claude-code/blob/main/LICENSE.md) | Anthropic 专有条款 | 无单独授权时不捆绑。由使用者从官方安装，或选用开源命令行客户端 |
| [Google Chrome](https://www.google.com/chrome/terms/) | Google 专有条款 | 无单独授权时不捆绑。由用户从官方安装，或另行适配 Chromium |
| [WSL](https://github.com/microsoft/WSL) | 开源部分 MIT，Windows 系统组件另计 | 不捆绑系统组件。使用系统功能，或直接使用 Linux 工位 |
| [uv](https://github.com/astral-sh/uv) | Apache-2.0 OR MIT | 可，保留所选许可及声明 |
| [age](https://github.com/FiloSottile/age) | BSD-3-Clause | 可，保留声明，不以作者名义背书 |
| [Blender](https://www.blender.org/about/license/) | GPL-3.0-or-later，部分文件另计 | 可独立分发，附相应源码和声明 |
| [Tesseract](https://github.com/tesseract-ocr/tesseract) | Apache-2.0 | 可，保留许可及适用声明 |
| [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast) | Apache-2.0 | 可，保留语言数据声明 |
| [micromamba](https://github.com/mamba-org/mamba) | BSD-3-Clause | 可，保留本体和内含库的声明 |
| [Whisper 模型](https://github.com/openai/whisper#license) | MIT | 可，保留模型许可，另核对转换版本 |
| [FFmpeg](https://ffmpeg.org/legal.html) | LGPL 或 GPL，取决于构建 | 可独立分发合规构建，附对应源码。禁止重分发的构建需换成标准发行版 |

Ubuntu、WSL 或桌面环境按系统软件源安装的基础工具、图形库和字体沿用各软件包的许可。若另行制作整机镜像，需按镜像实际版本核对系统包、浏览器、驱动和用户项目依赖，不能用这张源码包清单代替。模型 API 的服务条款另计。

[AGPL-3.0 原文](https://www.gnu.org/licenses/agpl-3.0.txt) · [Apache 兼容性说明](https://apache.org/licenses/GPL-compatibility.html) · [MPL 兼容性说明](https://www.mozilla.org/en-US/MPL/2.0/FAQ/) · [NSIS 许可和链接例外](https://nsis.sourceforge.io/License)
