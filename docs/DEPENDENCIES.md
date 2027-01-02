# ROAN OS server dependencies and distribution licenses

This list covers the [server](../dispatch/requirements.txt), [workers](../dispatch/deploy/requirements-worker.txt), installers, code embedded in web pages and [test tools](../dispatch/requirements-dev.txt). For the IDE, see [NOTICE](../NOTICE).

**Summary**. We found no Python runtime libraries or embedded code that need replacing in the current source package or installation process. The Windows installer’s compression module has a specific linking exception. Chrome and Claude Code are proprietary programs obtained separately. Administrators import proxy exit ranges themselves. Region names ship with the Unicode license.

“Yes” means the component can ship with the [AGPL-3.0](../dispatch/LICENSE) project if you retain its license and notices. When distributing modified versions and binaries, also provide the license, a description of changes and the corresponding source as required by sections 4–6. If you modify the software and offer it over a network, make the corresponding source available to users under section 13. A commercial ROAN OS license does not change third-party licenses.

## Bundled code and data

| Component | Location or source | License | Distribution and conditions |
| --- | --- | --- | --- |
| Tabler Icons | Icons embedded in the admin page, [notice](../dispatch/third-party/tabler-icons/LICENSE) | MIT | Yes. Retain author credits and the license. |
| QRCode for JavaScript | QRCode code from qrcode-terminal in the [admin page](../dispatch/server/static/admin.html) | MIT | Yes. Retain Kazuhiko Arase’s embedded notice. |
| @xterm/xterm 6.0.0 | Web terminal JS and CSS, [license](../dispatch/server/static/xterm/LICENSE) | MIT | Yes. Retain the attribution in the CSS and the license file. |
| @xterm/addon-fit 0.11.0 | Terminal resizing, [license](../dispatch/server/static/xterm/LICENSE-addon-fit) | MIT | Yes. Retain the license. |
| NSIS installer and standard plugins | [Setup script](../dispatch/server/windows/setup.nsi) and setup-base.exe | [Zlib](https://nsis.sourceforge.io/License) | Yes. Credit the source, mark changes and never claim original authorship. |
| NSIS LZMA compression module | Compression method selected by the installer above | [CPL-1.0 with the NSIS linking exception](https://nsis.sourceforge.io/License) | Conditional. The exception permits linking. Distribute the module under its original license, retain notices and provide [access to its source](https://sourceforge.net/projects/nsis/files/NSIS%203/). You cannot directly relicense CPL source under the AGPL. If you cannot verify the exception or provide the corresponding source, switch to NSIS zlib compression and rebuild with [build.sh](../dispatch/server/windows/build.sh). |
| Cloudflare exit ranges | [Official Cloudflare list](https://api.cloudflare.com/local-ip-ranges.csv) | No redistribution license stated in the file | Not bundled. Administrators can import the list from the official URL using the [installation guide](INSTALL.en.md#options-and-precautions). |
| iCloud Private Relay exit ranges | [Official Apple list](https://mask-api.icloud.com/egress-ip-ranges.csv) | No redistribution license stated in the file | Not bundled. The same [import command](../dispatch/server/import_proxy_ranges.py) fetches both lists. Proxy exits remain unmarked until import. |
| Multilingual region names | [Region table](../dispatch/server/regions.json) from `common/main` in Unicode CLDR 32.0.1 | [Unicode Data License](../dispatch/server/UNICODE-LICENSE.txt) | Yes. Retain copyright and license notices. A [Python standard library script](../dispatch/scripts/build_regions.py) generates the table offline, preserving the project’s translations of short names and renamed regions. It covers 250 regions in Chinese, English, Japanese, Korean and Spanish. |
| Product names and logos | Icons for connected tools and platforms | Each owner’s trademarks and usage rules | Identification only. Check usage rules before distribution. Use plain text if unsure. |

## Python runtime dependencies

We resolved the January 1, 2027 requirements for Python 3.10, 3.11 and 3.12 on Linux and Python 3.12 on Windows. We also checked package metadata in the test environment. Each row links to PyPI. Versions cover both the resolution results and the test environment. Transitive dependencies may vary by installation date. The installer fetches dependencies with pip. The source package excludes these wheels. When repackaging binary libraries, also retain their third-party notices and corresponding source.

| Package | Version | Purpose | License | Distribution and conditions |
| --- | --- | --- | --- | --- |
| [fastapi](https://pypi.org/project/fastapi/) | 0.162.5, 0.167.0 | Server routing | MIT | Yes. Retain the copyright notice and license. |
| [uvicorn](https://pypi.org/project/uvicorn/) | 0.54.0, 0.56.0 | Running the service | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [httpx](https://pypi.org/project/httpx/) | 0.28.1, 0.29.0 | Server and worker HTTP requests | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [sse-starlette](https://pypi.org/project/sse-starlette/) | 3.5.1, 3.7.1 | Event streaming | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [mcp](https://pypi.org/project/mcp/) | 2.3.0 | Tool integration | MIT | Yes. Retain the copyright notice and license. |
| [cryptography](https://pypi.org/project/cryptography/) | 51.0.1 | Server and worker encryption | Apache-2.0 OR BSD-3-Clause | Yes. Use the BSD option, retain notices and check the OpenSSL bundled in the wheel. |
| [python-multipart](https://pypi.org/project/python-multipart/) | 0.0.32, 0.0.37 | File uploads | Apache-2.0 | Yes. Retain the license and any applicable NOTICE file. Mark changes. |
| [websockets](https://pypi.org/project/websockets/) | 16.1.1 | Persistent server and worker connections | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [annotated-doc](https://pypi.org/project/annotated-doc/) | 0.0.6, 0.0.7 | API documentation | MIT | Yes. Retain the copyright notice and license. |
| [annotated-types](https://pypi.org/project/annotated-types/) | 0.8.0, 0.9.0 | Type constraints | MIT | Yes. Retain the copyright notice and license. |
| [anyio](https://pypi.org/project/anyio/) | 4.16.0, 4.17.0 | Asynchronous communication | MIT | Yes. Retain the copyright notice and license. |
| [attrs](https://pypi.org/project/attrs/) | 26.2.0 | Data structures | MIT | Yes. Retain the copyright notice and license. |
| [certifi](https://pypi.org/project/certifi/) | 2026.11.20 | Root certificates | MPL-2.0 | Yes. Retain the MPL and provide the corresponding source and changes for the certificate files you distribute. |
| [cffi](https://pypi.org/project/cffi/) | 2.1.1 | Native library calls | MIT-0 | Yes. Redistribution is permitted. |
| [click](https://pypi.org/project/click/) | 8.5.1 | Command line | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [exceptiongroup](https://pypi.org/project/exceptiongroup/) | 1.3.2 | Python 3.10 exception groups | MIT | Yes. Retain the copyright notice and license. |
| [h11](https://pypi.org/project/h11/) | 0.16.0 | HTTP protocol | MIT | Yes. Retain the copyright notice and license. |
| [httpcore](https://pypi.org/project/httpcore/) | 1.0.9 | HTTPX connection pool | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [httpcore2](https://pypi.org/project/httpcore2/) | 2.14.0, 2.18.4 | HTTPX2 connection pool | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [httpx2](https://pypi.org/project/httpx2/) | 2.14.0, 2.18.4 | MCP network requests | BSD-3-Clause for 2.14.0, BSD-3-Clause AND MIT for 2.18.4 | Yes. Retain one or both notices as required by the version. |
| [idna](https://pypi.org/project/idna/) | 3.22 | Internationalized domain names | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [jsonschema](https://pypi.org/project/jsonschema/) | 4.26.0 | JSON validation | MIT | Yes. Retain the copyright notice and license. |
| [jsonschema-specifications](https://pypi.org/project/jsonschema-specifications/) | 2025.9.1 | JSON specifications | MIT | Yes. Retain the copyright notice and license. |
| [mcp-types](https://pypi.org/project/mcp-types/) | 2.3.0 | MCP data types | MIT | Yes. Retain the copyright notice and license. |
| [opentelemetry-api](https://pypi.org/project/opentelemetry-api/) | 1.46.2 | Tracing API | Apache-2.0 | Yes. Retain the license and any applicable NOTICE file. Mark changes. |
| [pycparser](https://pypi.org/project/pycparser/) | 3.11, 3.12, 3.13 | C declaration parsing | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [pydantic](https://pypi.org/project/pydantic/) | 2.14.4 | Request validation | MIT | Yes. Retain the copyright notice and license. |
| [pydantic-core](https://pypi.org/project/pydantic-core/) | 2.50.5 | Validation engine | MIT | Yes. Retain the copyright notice and license. |
| [pyjwt](https://pypi.org/project/pyjwt/) | 2.15.1 | Token handling | MIT | Yes. Retain the copyright notice and license. |
| [pywin32](https://pypi.org/project/pywin32/) | 312 | Native Windows only | PSF, BSD, MIT, Scintilla, LGPL-2.1 and others | Yes. Follow each component’s terms as described below. |
| [referencing](https://pypi.org/project/referencing/) | 0.37.0 | JSON references | MIT | Yes. Retain the copyright notice and license. |
| [rpds-py](https://pypi.org/project/rpds-py/) | 0.30.0, 2026.12.2, 2026.9.1 | Persistent data structures | MIT | Yes. Retain the copyright notice and license. |
| [starlette](https://pypi.org/project/starlette/) | 1.11.2, 1.7.0 | Web framework | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [truststore](https://pypi.org/project/truststore/) | 0.10.5 | System trust store | MIT | Yes. Retain the copyright notice and license. |
| [typing-extensions](https://pypi.org/project/typing-extensions/) | 4.16.0 | Type compatibility | PSF-2.0 | Yes. Retain notices and mark changes. |
| [typing-inspection](https://pypi.org/project/typing-inspection/) | 0.4.5 | Type checking | MIT | Yes. Retain the copyright notice and license. |

The first eight packages are direct dependencies. The source includes the [BSD notice](../dispatch/third-party/websockets/LICENSE) for websockets. Binary packages of cryptography may include OpenSSL. Retain the Apache-2.0 notice for OpenSSL 3. Keep the certifi certificate files separately licensed under [MPL-2.0](https://www.mozilla.org/en-US/MPL/2.0/FAQ/) and include the [matching source](https://pypi.org/project/certifi/2026.11.20/#files).

[pywin32](https://pypi.org/project/pywin32/312/) is a dependency only on native Windows. In the wheel, PythonWin and the win32 modules use BSD-style terms. IDLE retains the Python license. Scintilla and MAPIStubLibrary use the Scintilla and MIT licenses respectively. Keep adodbapi (LGPL-2.1) separate and replaceable, provide its corresponding source files and retain its license. On WSL, follow the Linux installation procedure.

## Optional worker checks

| Package | Purpose | License | Distribution and conditions |
| --- | --- | --- | --- |
| [pyflakes](https://github.com/PyCQA/pyflakes/blob/main/LICENSE) | [Checks for undefined names](../dispatch/worker/merge_names.py). Falls back to the Python standard library if unavailable. | MIT | Yes. Retain the copyright notice and license. |

## Development and testing

| Package | Version | Purpose | License | Distribution and conditions |
| --- | --- | --- | --- | --- |
| [greenlet](https://pypi.org/project/greenlet/) | 3.5.6 | Test tools | MIT AND PSF-2.0 | Yes. Retain both licenses. |
| [iniconfig](https://pypi.org/project/iniconfig/) | 2.3.1 | Test tools | MIT | Yes. Retain the copyright notice and license. |
| [nodejs-wheel-binaries](https://pypi.org/project/nodejs-wheel-binaries/) | 24.19.0 | Test tools | MIT | Yes. Retain notices for Node.js and its bundled components. |
| [packaging](https://pypi.org/project/packaging/) | 26.4 | Test tools | Apache-2.0 OR BSD-2-Clause | Yes. Use the BSD option and retain notices. |
| [playwright](https://pypi.org/project/playwright/) | 1.66.0 | Test tools | Apache-2.0 | Yes. Retain applicable notices. Browser terms apply separately. |
| [pluggy](https://pypi.org/project/pluggy/) | 1.7.0 | Test tools | MIT | Yes. Retain the copyright notice and license. |
| [pygments](https://pypi.org/project/pygments/) | 2.21.1 | Test tools | BSD-2-Clause | Yes. Retain the copyright notice and disclaimer. |
| [pytest](https://pypi.org/project/pytest/) | 9.2.0 | Test tools | MIT | Yes. Retain the copyright notice and license. |
| [colorama](https://pypi.org/project/colorama/) | Platform-dependent | Windows tests | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [tomli](https://pypi.org/project/tomli/) | Platform-dependent | Python 3.10 tests | MIT | Yes. Retain the copyright notice and license. |

The test environment supplies the following libraries separately, without pinned versions. The first two support API compatibility tests and the last two support [QR code recognition tests](../dispatch/tests/test_trial_ui.py).

| Package | License | Distribution and conditions |
| --- | --- | --- |
| [OpenAI Python SDK](https://github.com/openai/openai-python/blob/main/LICENSE) | Apache-2.0 | Yes. Retain the license and applicable notices. Mark changes. |
| [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python/blob/main/LICENSE) | Apache-2.0 | Yes. Retain the license and applicable notices. Mark changes. |
| [opencv-python](https://pypi.org/project/opencv-python/) | MIT for packaging scripts, Apache-2.0 for OpenCV 4.5 and later, BSD for earlier versions | Yes. Retain each component’s notices. Check FFmpeg and Qt in binary packages separately. Provide the corresponding source and a way to replace them under the LGPL. Tests without a GUI can use the headless build to omit Qt. |
| [NumPy](https://numpy.org/doc/stable/license.html) | BSD-3-Clause | Yes. Retain notices and licenses for math libraries and other components in the wheel. |

## Separately installed programs

Installation scripts, workers or tests call the following programs. The ROAN OS source package excludes their binaries. “Separate distribution” means placing unmodified programs on the same medium and following each program’s terms. You cannot directly incorporate GPL-2.0-only code into an AGPL-3.0 program. Use a compatible library if you need to combine code, or keep the programs in separate processes.

| Tool | License | Distribution and conditions |
| --- | --- | --- |
| [CPython, venv](https://docs.python.org/3/license.html) | PSF-2.0 and others | Yes. Include notices for Python and bundled components. |
| [pip](https://github.com/pypa/pip) | MIT | Yes. Retain the license and notices for bundled libraries. |
| [OpenSSL 3](https://openssl-library.org/source/license/) | Apache-2.0 | Yes. Retain the license, notices and descriptions of changes. |
| [SQLite](https://sqlite.org/copyright.html) | Public domain | Yes. |
| [HAProxy](https://github.com/haproxy/haproxy/blob/master/LICENSE) | GPL-2.0, LGPL for some headers, with an OpenSSL exception | Separate distribution allowed. Include the original license and corresponding source. |
| [Certbot](https://github.com/certbot/certbot) | Apache-2.0 | Yes. Retain the license and applicable notices. |
| [ca-certificates](https://packages.ubuntu.com/noble/ca-certificates) | Separate licenses for certificates and packaging code, including MPL-2.0 | Separate distribution allowed. Retain the distribution’s copyright list and source links. |
| [curl](https://curl.se/docs/copyright.html) | curl | Yes. Retain notices. |
| [Git](https://git-scm.com/about/free-and-open-source) | GPL-2.0-only | Separate distribution allowed. Include the corresponding source. |
| [OpenSSH](https://github.com/openssh/openssh-portable/blob/master/LICENCE) | BSD, ISC and others | Separate distribution allowed. Retain all notices. |
| [Bash](https://www.gnu.org/software/bash/) | GPL-3.0-or-later | Separate distribution allowed. Include the corresponding source. |
| [systemd](https://github.com/systemd/systemd) | LGPL-2.1-or-later and others | Separate distribution allowed. Include the corresponding source and keep libraries replaceable. |
| [Node.js](https://github.com/nodejs/node/blob/main/LICENSE) | MIT and bundled component licenses | Yes. Retain the full LICENSE file. |
| [npm CLI](https://github.com/npm/cli) | Artistic-2.0 | Yes. Follow its distribution terms and retain licenses for bundled dependencies. |
| [mcp-remote](https://github.com/punkpeye/mcp-remote) | MIT | Yes. Retain notices. |
| [bubblewrap](https://github.com/containers/bubblewrap) | LGPL-2.1-or-later | Separate distribution allowed. Include the corresponding source. |
| [socat](http://www.dest-unreach.org/socat/) | GPL-2.0 | Separate distribution allowed. Include the corresponding source. |
| [RustDesk client](https://github.com/rustdesk/rustdesk) | AGPL-3.0 | Separate distribution allowed. Check the source for the matching version and the branding terms. |
| [Codex CLI](https://github.com/openai/codex) | Apache-2.0 | Yes. Retain the license and applicable notices. |
| [Gemini CLI](https://github.com/google-gemini/gemini-cli) | Apache-2.0 | Yes. Retain the license and applicable notices. |
| [Claude Code](https://github.com/anthropics/claude-code/blob/main/LICENSE.md) | Anthropic proprietary terms | Do not bundle without separate permission. Users can install it from the official source or choose an open source command-line client. |
| [Google Chrome](https://www.google.com/chrome/terms/) | Google proprietary terms | Do not bundle without separate permission. Users can install it from the official source, or you can adapt the software for Chromium separately. |
| [WSL](https://github.com/microsoft/WSL) | MIT for open source parts, separate terms for Windows system components | Do not bundle system components. Use the system feature or a Linux worker directly. |
| [uv](https://github.com/astral-sh/uv) | Apache-2.0 OR MIT | Yes. Retain the chosen license and notices. |
| [age](https://github.com/FiloSottile/age) | BSD-3-Clause | Yes. Retain notices and do not use the authors’ names for endorsement. |
| [Blender](https://www.blender.org/about/license/) | GPL-3.0-or-later, separate terms for some files | Separate distribution allowed. Include the corresponding source and notices. |
| [Tesseract](https://github.com/tesseract-ocr/tesseract) | Apache-2.0 | Yes. Retain the license and applicable notices. |
| [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast) | Apache-2.0 | Yes. Retain language data notices. |
| [micromamba](https://github.com/mamba-org/mamba) | BSD-3-Clause | Yes. Retain notices for micromamba and its bundled libraries. |
| [Whisper models](https://github.com/openai/whisper#license) | MIT | Yes. Retain the model license and check converted versions separately. |
| [FFmpeg](https://ffmpeg.org/legal.html) | LGPL or GPL depending on the build | Separate distribution of compliant builds is allowed. Include the corresponding source. Replace builds that prohibit redistribution with a standard release. |

Basic tools, graphics libraries and fonts installed from system repositories on Ubuntu, WSL or desktop environments retain their individual package licenses. For a full system image, check the actual versions of system packages, browsers, drivers and user project dependencies in the image. This source package list cannot replace that review. Model API terms apply separately.

[AGPL-3.0 text](https://www.gnu.org/licenses/agpl-3.0.txt) · [Apache compatibility](https://apache.org/licenses/GPL-compatibility.html) · [MPL compatibility](https://www.mozilla.org/en-US/MPL/2.0/FAQ/) · [NSIS license and linking exception](https://nsis.sourceforge.io/License)
