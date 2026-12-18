# 上游来源

- 上游仓库：https://github.com/stablyai/orca （stablyai/orca，MIT）
- 上游发布 tag：`v1.4.312`
- 上游 commit：`9e391d93703592dabfb638e4a057bd48c2c52d3e`（release: v1.4.312，2026-12-16）
- 快照方式：取该 tag 的源码归档（codeload tar.gz），不带上游 `.git`、`node_modules`、构建产物；另剔除与本桌面交付无关的顶层 `mobile/`、`docs/`、`cloud/`、`examples/`、`tests/`、`.github/`、`Casks/` 以及大体积 onboarding 媒体。
- 原始许可证见同目录 `LICENSE`（原文保留）；修改与署名见 `NOTICE`。

ROAN IDE 基于该快照改造：品牌换为 ROAN（产品名 ROAN IDE，应用标识 `life.roan.ide`），
派单/登录/任务/改动预览/算力池接入 ROAN 调度中心（https://agents.roan.life），并关闭上游遥测、云服务与自动更新。
