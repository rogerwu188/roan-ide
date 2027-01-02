# 每三天核对桌面上游

用 Python 3.10+、Git，在仓库根目录执行。先确认工作区修改已提交。比较对象是三个 Git 树，默认读取当前提交的 ide/，不会读到未提交的改动或依赖。仅使用已核实的本地快照。

```sh
cat attachments/orca.bundle.part0{0,1,2,3} > "$TMPDIR/orca.bundle"
sha256sum "$TMPDIR/orca.bundle"  # 与交付的校验值核对
git fetch --no-tags "$TMPDIR/orca.bundle" base:orca-base new:orca-new
python ide/scripts/orca-sync/sync.py orca-base orca-new "$TMPDIR/orca-329" --stage
```

附件在仓库外时调整相对路径。下一轮使用新的本地分支名，避免覆盖上次的证据。也可直接传两个提交号，或用 `--local 9bc5b00:ide` 指定 ROAN 快照。裁剪过的 bundle 的树和提交号有别于官方发布记录，发布号以材料为准。部分移植后，仍从 UPSTREAM.md 的完整基线比较，另对照已移植清单和最近两个版本间的变化，避免漏掉旧缺口。

## 读报告

- 输出目录必须不存在。`summary.json` 列出树标识、文件数、各项统计。一个冲突文件可以有多个文本冲突段，二者分开计数。
- `conflicts.json` 列出内容冲突、两边都新增、修改与删除、二进制或链接冲突。按改名后的路径对齐，其他移动按删除与新增处理。路径碰撞直接报错。
- `changes.json` 是相对 ROAN 的候选差量。take 是采纳上游，merge 是双方改动自动合入，delete 是建议删除。未变和仅本地文件保留。省略 --stage 只输出报告。加上它会把候选文件写到 changes/，把带 ROAN、共同基础、新版三栏的文本冲突写到 conflicts/。链接只输出目标字符串，按清单中的文件模式识别。
- 不修改工作区、索引或分支。先按功能核查新增依赖、路径移动和删除，再逐个移植。即使无文本冲突，也要排查云、遥测、更新源和 ROAN 特有逻辑。不要整目录覆盖。用 `node --test scripts/orca-sync/artifacts.test.mjs` 检查构建结果。默认递归扫描 ide/out 内的主进程、预加载、界面和其他产物。已有解压后的桌面包时，在 ide 下执行 `ROAN_PACKAGED_DIR=/path/to/unpacked node --test scripts/orca-sync/artifacts.test.mjs`，额外扫描包含 app.asar 的完整目录。扫描针对已知地址和写入密钥，仍需在发行环境核对网络请求。

## 调整规则

rules.json 同时作用于两个上游快照。ignoreRoots 只裁顶层，保留 src 中的测试。手机端独立维护。keepBytes 对许可、署名和资源按字节保留，含空字节或无法解码的文件也跳过内容替换。keepText 中的正则优先保护链接、第三方名和署名。literal 按顺序匹配路径与内容，产品显示名仅对正文的独立词使用 display。检查改名时可运行 `python -B -m unittest discover -s ide/scripts/orca-sync`。
