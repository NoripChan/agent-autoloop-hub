# Agent-Autoloop 中台（生产源码快照）

2026-12-14 从生产中台机 oracle-v2ray 导出的整套源码：引擎、本地插件、
业务脚本、面板、当前生产规则与服务单元。不含密钥、数据库与运行状态。

- 《技术文档.md》：架构、核心概念、API、安全模型、已知坑
- 《部署文档.md》：从零部署、通道配置、worker 接入、备份恢复、验证清单
- `app/` 引擎源码（上游 https://github.com/KKKKhazix/agent-autoloop，MIT，
  含生产机 10 个文件的本地修改，.git 保留可查 diff）
- `plugins/` 本地插件（agy / telegram / bark / jev / tailscale-source）
- `work/` 业务脚本（投递箱、工作台、巡检、早报、P0、Jev）
- `panel/` 中台面板，`deploy/` systemd 单元，`rules.json` 当前生产规则
