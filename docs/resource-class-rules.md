# 资源等级（heavy / light）判断规则 · an earlier change v5

维护者 2026-12-19 定：替代旧版关键词判断。实现见 `server/resource_rules.py`，版本 `RESOURCE_RULES_VERSION = "5"`（`server/app.py`）。

## 规则

1. 调用方显式给出 `resource_class`（heavy / light，大小写不敏感）时，以它为准，来源 `explicit`。
2. 未指定时，带仓库并要求改动的编程任务自动判 **heavy**，来源 `code_change`。按项目默认值和续单继承后的要求判断。单独指定仓库、只读检查和合并检查不会触发这条规则。
3. 其余任务默认 **light**，来源 `default`。**正文**（`prompt`，调用方自己的文字，规则前缀和标题都不看）明确要求**实际执行**下面五类之一时，自动判 **heavy**，来源 `keyword`。每台机器勾选的操作只影响这一步。

| 类别 | 中文例 | English |
|---|---|---|
| 全量测试 | 跑全量测试、执行全部用例、全量回归跑一遍；短命令「全量测试」「全量测试项目」 | run the full test suite, run all tests |
| 构建 | 执行构建、完整构建、构建项目/这个项目/前端/后端、构建安装包/镜像、`npm run build`、`docker build` | do a full build, build the project / app / docker image |
| 盒子包打包 | 打盒子包、盒子包打包、生成盒子包 | build the box package |
| 视频生成 | 生成/渲染/合成/剪辑视频、出片、视频生成 | render / generate a video |
| 完整克隆 | 完整克隆、克隆整个仓库、`git clone --mirror`、`--unshallow` | full clone, clone the entire repository |

以下操作本身不触发正文规则：回读数据、复审、查状态、解释说明、背景、局部单测、普通文件压缩/打包 zip、截图、Playwright/E2E、发布/发版/部署、转码等。

## 不算「实际执行」的写法

五类动作出现在下列语境中时不算：

- **否定**：不/不要/禁止/别/无需/跳过（「不生成」「不正式」也算否定；「不生效」「不正确」不算），或 don't / do not / no / never / skip / without；也包括后置的「…不需要」「… not needed」。
- **解释、举例**：例如/比如/举例（含「例如：」引导的下一句），e.g. / for example / such as。
- **保留既有**：保留/保持/兼容/keep/preserve；但动作前紧挨 重新/执行/正式 时仍算执行。
- **只读、复审、查状态、询问**：这一段以 查询/查看/看一下/核对/确认/检查/复审/审阅/回读/只读/排查 或 check/verify/review/inspect/look at/read/query 开头；或动作前有 是否/要不要/能否/whether。例：「查询构建镜像是否完成」「复审盒子包打包方案」。
  动作前紧挨执行词或 and/then 时仍算，如 "read the docs and build the project"。查完后另起要求也仍算，如「先查构建状态，再构建镜像」。
- **历史背景**：动作前紧挨 上次/此前/历次/曾经/当时 等过去时间词。
- **名词或评价**：如「构建脚本」「构建失败」「视频生成页面」「全量测试太慢」「构建镜像是否完成」「打包方案」「build logs」「build status」「box package plan」。
- **写关于动作的文字或设置**：动作后接「的」再接 文案/脚本/稿子/标题/说明/提示词/设置页/页面/配置/文档/状态/日志 等时，要做的是那份文字或设置，不是动作本身。如「生成视频的产品介绍文案」「只做生成视频的设置页」「构建项目的说明文档」；英文 "generate copy for the video" 同理。
- 短命令「全量测试」只在它本身就是这一段的完整指令时算（可带 请/一下/项目）。「复审全量测试」「全量测试太慢」「全量测试结果发我」不算。「构建」要带明确的项目对象才算，「构建索引」不算。
- **引号内的文案**：如「执行构建」按钮。

子句按句号、分号、换行、逗号、冒号，以及 但/然后/并且/but/then 等切开。否定、解释、举例、保留的作用范围到 只/仅/并/再/…后 为止。所以「禁止发布，但要跑全量测试」「不改代码只跑全量测试」是 heavy。

## 已排队的单

启动时，已排队且要求修改仓库代码的自动分类编程单按高负载处理。已租用、运行中、已结束和显式指定等级的任务不变。每台机器的高负载上限独立生效，内存充足也不额外接高负载任务。

正文规则 v5 的迁移按版本号执行一次（meta `resource_rules_version`，按数字比较，无标记、2、3、4 或非法值都会执行，执行后写 5）：

- 只看 `status='queued' AND kind='run' AND resource_class='heavy' AND resource_class_from='keyword'`（系统自动判重的单），新规则判轻的改为 `light / default`。
- 显式指定、已租用、运行中、已结束的单不改；回执和事件不改；不调重任务上限、会话或机器。
- 只做 重 → 轻，不会把轻单升为重。
- `resource_class` 为空的老行仍在读取时按当前规则计算。
