# 新用户接入流程

1. **接受邀请**。管理员在「成员与接入」填写邮箱并选择「成员」，发送邮件或私下分享邀请链接。受邀者在 72 小时内打开链接，确认后即成为成员并登录。
2. **接入主控 agent**。在「我的工作台」生成个人接入密钥，立即保存仅显示一次的完整密钥。选 Claude 桌面、Claude Code、Codex 或 Cursor，运行对应命令并按提示粘贴密钥，重启客户端并连接，确认工作台显示「主控 agent 已接入」。一个人用多台机器、多个项目时，仍是每人一把个人密钥；每个工作目录只装一个连接器。Claude Code / Cursor 可运行 `connect.sh --client claude_code --project <项目名>`（cursor 同理）把当前目录绑定到一个项目：只写项目级配置（`./.mcp.json` 或 `./.cursor/mcp.json`），密钥仍从 `ROAN_KEY` 读取，不会写进目录里的文件。
3. **新建项目**。在工作台选择「更多 → 新建项目」，或请主控 agent 调用 `create_project(name="我的项目")`。创建者是项目负责人，默认每人最多创建 10 个未归档项目。所有新项目默认开启完全访问，无需申请或审批。成员关联仓库仍需管理员确认。确认后，派单时带上 `repo` 且只有一个项目关联该仓库，就会自动派到那个项目。
4. **查看算力**。新项目自动使用全局派单策略，默认最多同时运行 5 张执行单。工作台显示并发上限和策略版本，无需申请机器。
5. **派单**。新开一个对话，直接说要做的事。还没有项目时，说「用算力池新建一个项目，名称是……」。主控 agent 用 `list_my_projects()` 查看可用项目，再用 `submit_task` 派单。项目按「显式 `project` → 任务带的 `repo` 匹配关联仓库 → 当前目录的 `X-Roan-Project` → 唯一可用项目」的顺序确定；有多个项目又没有任何线索时会提示列出可用项目并要求说明，不会默认派到某一个。超出并发上限的任务会排队。

## 项目执行权限

网页、调度工具、IDE 和手机端使用相同的创建规则。只有本站管理员能在创建时取消勾选「完全访问」，或在后台项目页关闭它。镜像站由该站管理员管理。权限关闭后，创建者或项目负责人可在项目页点击「申请完全访问」。已有项目保持原设置，终端自身的沙箱限制始终有效。

- **English** — New projects have full access without approval. Only an admin on this site can uncheck Full access at creation or turn it off later. The creator or project lead can then request access on the project page.
- **한국어** — 새 프로젝트는 승인 없이 전체 접근이 기본으로 허용됩니다. 이 사이트의 관리자만 생성 시 전체 접근을 선택 해제하거나 나중에 끌 수 있습니다. 꺼진 경우 생성자나 프로젝트 책임자가 프로젝트 페이지에서 전체 접근을 신청할 수 있습니다.
- **Español** — Los proyectos nuevos tienen acceso total sin aprobación previa. Solo los administradores del sitio pueden desmarcar Acceso total al crear el proyecto o desactivarlo después. Si se desactiva, quien creó el proyecto o lo dirige puede solicitarlo en la página del proyecto.
