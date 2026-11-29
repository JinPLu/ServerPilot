# ServerPilot (`serverpilot` package)

- 本机 loopback GPU 协作控制面；GUI、CLI、MCP 共用 REST/领域逻辑。ServerPilot 管理自己的占卡进程与插件侧分配的生命周期，不启动、迁移或抢占你的 workload；例外有两个。一是经队列提交的作业（`job_runner.py`，用户 2026-11-29 批准）：轮到时以 SSH 登录账号在 `setsid` 下启动它的命令，退出后归还卡，取消时只向它自己的进程组发 TERM、10 秒后 KILL，PID 与启动时的 boot id、内核启动时间不符就不碰。二是人在 App 里归还任务并确认时，结束这个任务的卡上、属于 SSH 登录账号的进程（`process_stop.py`：核对身份后先 SIGTERM，10 秒后 SIGKILL；容器里 nvidia-smi 报的是宿主机 PID，改按 `CUDA_VISIBLE_DEVICES` 只属于该任务的卡、运行时长不超过任务来认进程，认不出的不碰）。
- `README.md` 是用户入口；当前交付与 gate 只写 `docs/IMPLEMENTATION_STATUS_zh.md`；全局 MCP 安装见 `docs/AGENT_MCP_zh.md`，外部 Agent 的运行契约以 MCP instructions 为准。
- 源码在 `src/serverpilot/`；`build/`、`dist/`、`*.egg-info/`、`state/` 是生成物或运行状态。`inventory.yaml` 仅描述静态资产，不能证明 GPU 可用。

## 实现边界

- `service.py` 拥有调度、租约、队列、状态和审计；`api.py` 组合接口；持久化契约在 `database.py`、`models.py`、`src/serverpilot/migrations/`。CLI 的运营命令和 MCP 必须走 REST；仅 `init`、`serve`、`backup`、`restore`、`collect once` 等本地维护入口可直接组合领域服务，不得直连 SQLite 或复制领域规则。
- `daemon reclaim`、`keepalive inspect`、`keepalive stop` 是控制面不可用时的人工恢复入口。它们只读控制面数据库取端点连接事实，其余一律经密封 adapter 与只读采集；不得写库，也不得复制领域规则。只能由人或 Agent 显式调用，不得成为后台策略。
- Collector 对内置 profile 只能执行固定只读 SSH 探针；对已发现插件只调用 `observe`。插件 v5 的固定动词按调用方分工：发现流程调 `info`，Collector 调 `observe`，`service.py` 在分配与归还时调 `apply`、`release`（后两者仅在插件声明对应能力时）；daemon 的单一连接协调器调用可选 `connect`、`disconnect`，这两个动词只管理连接，不触碰分配和用户程序。不得接收 shell、读取私钥、完整命令或环境。插件是本机可执行文件，密封的是调用契约而不是实现来源。
- GPU UUID 与 endpoint `id` 是身份边界；同 IP 不同端口不可合并。telemetry/采集异常、非托管进程、维护或冲突一律 fail closed；这是对采集所报告事实的本机校验，SSH 用户与远端采集入口被假定为受信。
- `project_id + task_ref` 是工作任务的稳定身份。面向 Agent 的七工具契约与卡状态词表只有一个源：`src/serverpilot/agent_contract.py`；MCP instructions、`docs/AGENT_MCP_policy.en.md`、`.cursor/rules/serverpilot.mdc` 和 `CardVocabulary.generated.swift` 都由它渲染，后三个是生成物，`serverpilot mcp policy --check` 校验。改契约改这个模块并重新生成，不要在别处再写一份。ServerPilot 不实现浏览器 GUI。
- 控制面无认证：`X-ServerPilot-Actor` 是审计标签，同一用户下的本机进程都相当于操作者。非 loopback、访问控制、远端运行时或自动 allocator 的开放须单独批准；作业队列是已获批准的那一项，范围只到直连服务器上经队列提交的命令。
- 测试和迁移使用临时数据库与 fake provider，不碰实时 `state/`；迁移不得覆盖活动数据库。

## 修改与验证

- 目前只维护 macOS：Windows 不进 CI，也不是发布门槛；现有跨平台代码不主动删除。
- Python 3.12；依赖改动同步 `uv.lock`。持久化或公共行为改动同步 migration、文档和测试。
- 运行最贴近改动面的测试与 Ruff；除非用户明确要求只读 shadow 采集，否则不得连接真实 GPU。
- 仓库中的唯一桌面应用固定为根目录 `ServerPilot.app`。不得在 `dist/`、`build/`、`~/Applications` 或仓库其他位置创建、复制或保留第二个 `ServerPilot*.app`，也不得用编号副本规避覆盖。
- 每次桌面端修改后必须运行 `zsh desktop/build-macos-app.sh`，该脚本原地替换根目录 `ServerPilot.app`；随后运行 `zsh desktop/verify-macos-app.sh`。评审和启动一律使用根目录这一份，不能打开旧路径或缓存副本。
- 用户要求更新本机运行环境时，必须运行 `zsh desktop/update-macos-app.sh`：同步覆盖唯一根目录 App 与正式后端、重启两者并验证实际运行的构建标识和新进程；仅构建、安装包装或推送提交不算更新完成。`build-macos-app.sh` 仍用于单独构建和 CI。

## 发布与版本

- 推送含用户可见行为的改动前，先在 `CHANGELOG.md` 和 `CHANGELOG.en.md` 的 `Unreleased` 中用简短、面向结果的文字记录；不要把测试、内部 gate 或提交历史写成发布说明。
- 仅推送提交不等于正式发布。正式版本发布须经用户明确要求，并完成所需验证后：更新 `src/serverpilot/__init__.py` 的 `__version__`（打包与桌面版本都从它派生）、将两边 changelog 的 `Unreleased` 折成该版本条目、提交到获准分支，然后打并推送 `v{version}` tag。推送 tag 即发布：`release.yml` 校验 tag 与版本一致、用 `CHANGELOG.en.md` 对应条目创建 GitHub Release。
- 获准正式发布时默认使用 `master`；其他 Git 工作流、分支、PR 或发布目标须由用户明确指定。

<!-- TEAMWORK_PROJECT_START -->
## Teamwork Project Instructions

- Project label: `ServerPilot`.
- Teamwork adds no required project-local workflow or state. It creates no empty directory, schema, or mandatory stage chain. Native host modes stay in charge. Follow this project's normal instructions and invoke a named Skill only when its trigger matches.
- This project's Teamwork context lives under `docs/teamwork/` at the repository root, with `docs/teamwork/README.md` as the reading-side entry point; the global policy's project-context contract owns it, and this block only adds project-specific detail.
<!-- TEAMWORK_PROJECT_END -->
