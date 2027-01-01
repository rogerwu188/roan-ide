# 安装调度中心和工位

请先阅读[构建要求](../README.md)。调度中心和工位可以在不同的机器上运行。

## ROAN OS 0.5.272

- 构建自管站安装包时会自动读取 `dispatch/VERSION`。可用 `--version` 指定其他三段数字版本。
- The self-managed site build reads `dispatch/VERSION`. Use `--version` to specify a different three-part numeric version.
- 자체 관리 사이트 설치 패키지를 만들 때 `dispatch/VERSION`을 읽습니다. 다른 버전을 지정하려면 `--version` 뒤에 점으로 구분한 숫자 세 개를 입력하세요.
- Al crear el paquete del sitio autogestionado se lee `dispatch/VERSION`. Para indicar otra versión, usa `--version` con tres números separados por puntos.

```sh
cd dispatch
python3 deploy/selfhost/build.py --out ../../dist
```

## 安装和接入

1. 按[自管站安装指南](../dispatch/deploy/selfhost/README.md)验证安装包，运行安装向导并完成站点开通和管理员设置。
2. 点击「打开管理后台」，用向导里填写的管理员邮箱收取验证码并登录。
3. 在工位上准备专用系统用户、Git、curl 和 Python 3.10 或更高版本。Ubuntu 还需要与 Python 版本匹配的 venv 组件和可用的用户级 systemd 服务。用该用户安装所需执行器，完成登录并确认在终端里能调用。
4. 在网页后台打开「终端池」→「添加终端」→「生成安装命令」。在 Mac 或 Linux 上用刚才的专用用户运行复制的命令。Windows 请展开「Windows 接入步骤」。安装码仅供一台机器使用，过期后重新生成。
5. 在终端池确认新工位上线。Linux 工位如需开机后无人登录也能接单，请让系统管理员执行 `sudo loginctl enable-linger 用户名`，将用户名替换成工位的系统用户。
6. 先派发一张不需要仓库的任务，例如「计算 17 加 25，只返回数字」，确认任务已完成且回执为 42。接入仓库前确认工位有读权限。需要提交改动时，再按项目授权写权限。

不要把调度中心的环境文件复制到工位。工位有单独的凭据，管理员可在后台撤销。

新项目默认使用完全访问模式，工位无需安装沙箱组件。只有管理员将某个项目设为沙箱模式时，运行该项目任务的工位才需要安装这些组件。

New projects have full access by default. Workers need sandbox components only when an administrator enables sandbox mode for a project they run.
