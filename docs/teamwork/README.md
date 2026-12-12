# Project Teamwork Documents

这里的记录是项目过程文档，随仓库公开，写入前要脱敏：不放内网地址、账号、本机路径、
个人网络配置或工作负载细节。个人网络排障记录只留在本机，不进仓库（`.gitignore` 已排除）。

这是本项目自己的 Teamwork 读取侧入口：新会话依赖这个项目已经决定、得出结论
或试过的东西时，先读这里，再跟着索引打开真正相关的那几份。不再有人用的历史文档先把活文档依赖的结论折入这里再删除，原文保留在 git 历史。

## Project current state

- **6.1.4（12 月 12 日）**：补齐直连 CPU 节点可见性与 Agent 调度所需的宿主/硬件计算资源——固定只读探针追加非致命可选行 `arch`、`shm`、`disk`（2 秒超时自动回退本地 `-l`，零端点参数插值）、`gcap`（`compute_cap`/驱动版本）与多卡 `topo`（`nvlink`/`pcie`），新增迁移 `20261212_0050`；`/api/v2/capacity` 与 `gpu_status()` 新增 `cpu_nodes`（严格排除集群登录节点，按 `workspace_path` 匹配工作盘，过期 fail closed），多机分组按单机最大容量口径汇报 CPU/内存/磁盘/`/dev/shm` 并透出 `vram_mib`/`interconnect`/`keepalive` 与委托集群每卡配比；`gpu_apply` 支持 `min_available_cpu_cores` / `min_available_memory_mib` 过滤；桌面端注册纯 CPU 节点明确区分提示；契约预算 4800 → 5050（现 4968 字符）并同步三份生成物。
- **6.1.3（12 月 11 日）**：基于多轮科研实验队列复现的「一直往队尾叠、不更新/不取消旧作业」问题完成 5 项修复——`gpu_queue` 新增 `replace=True` 原地更新 `queued` 作业（保留队位与下游 `after` 链、不静默杀运行中作业）、跨调用同命令去重（`duplicate_command`）、`gpu_status()` / `gpu_status(task)` 透出命令摘要与完整命令、`gpu_queue` 返回 `existing_queued` 旧队提醒、`gpu_release` 接受 `outcome="cancelled"`，并更新 `agent_contract.py`（预算 4500 → 4800）及生成物。
- **6.1.2（12 月 7 日）**：修复占卡节点被队列预留时误报 `keepalive` 并允许未固定节点排队作业无延迟让路；桌面端展示占卡释放冷却期并支持手动跳过冷却立即占卡；及时清理已删除节点上残留的运行中/停止中排队作业。
- **6.1.1（12 月 4 日）**：基于 27 作业队列实盘反馈完成 5 项修正——排队弹性卡数暴露 `max_gpus` 与区间展示且未知开始时间不伪绑服务器、未声明时长作业甘特图改画短渐隐虚线尾、任务页顶部补齐「今日已完成」跳转与已结束耗时、新增 `$SERVERPILOT_PROGRESS_FILE` 抗日志噪声进度上报（迁移 `20261204_0049`）、侧栏服务器组改为 `空闲/总数` + 状态点。
- **6.1.0（12 月 4 日）**：四个 MCP 工具全部支持显式 `project` 并按 `(MCP 进程, project)` 隔离多项目会话，修复 Antigravity 等无 workspace root 客户端的 `project_required` 死锁；`mcp install` / `config` / `policy` 原生支持 Antigravity 与 Gemini CLI（含 `~/.gemini/GEMINI.md` 规则同步与悬空符号链接/非 UTF-8 容错）；按批准范围精简 App（移除手动申请/改派 UI、测试夹具与 `UserNotifications` 链接）、CLI（移除冗余手动命令及 `import-servers`/`gpu-broker` 兼容）与 `prometheus-client` 依赖，并重写 6.0.0/6.1.0 更新日志。
- **6.0.0（11 月 29 日，派发排查）**：用户反映 Agent“老是起不动任务”。查明主因是分组内 `server_id` 被忽略，数据只在某台机器上的任务反复拿到同组别的机器（一个任务空转 25 小时、80 次）；用户选“允许指定”，并要求记下 SSH 报错原文、长期失败的服务器降频探测，均已实现。证据与未验证项见[状态文档](../IMPLEMENTATION_STATUS_zh.md)同日条目。
- **6.0.0（11 月 29 日）**：任务排队（MCP `gpu_queue`，ServerPilot 在直连服务器上启动、看守、归还）、按服务器排线路（单卡作业铺满空卡、卡数范围、保守补空隙）、任务页甘特图，方向由用户选定并推翻“不排队”。第二轮按推荐补上作业依赖 `after`、项目轮流、`gpu_apply` 不占排队预留、登录 shell、重试、启动中途重启接回、有作业时阻止 Mac 空闲睡眠。真实服务器试跑通过，已随 6.0.0 发布；待定项第 5、7–12 项未做。见[计划](plans/task-queue-and-lanes.md)。
- **5.7.1（11 月 29 日）**：占卡服务器空卡回收、异常可见性与轻量跨用户部署加固——对开启 `idle_keepalive` 的服务器，无计算进程的卡连续空闲 10 分钟（`keepalive_idle_reclaim_seconds`）即强制回收，`gpu_status(task)` 心跳与重复 `gpu_apply` 不可续留空卡，`gpu_apply` 与 Agent 契约同步说明；App 总览、服务器列表行与详情页显式标红「占卡异常」并修复 `coverageSummary` 漏报异常的缺陷，后台重复 keepalive 失败日志改为节流单行告警；新增 `serverpilot keepalive install` / `wrapper`（~80 KB 轻量包、零硬编码路径、已删环境按驱动 CUDA 版本自愈探测）。见[空闲回收记录](records/idle-lease-reclaim.md)与[状态文档](../IMPLEMENTATION_STATUS_zh.md)顶部条目。
- **5.7.0（11 月 21 日）**：占卡加入 CPU 目标（默认 0%，口径同服务器表“CPU 负载”，与内存同一套按卡分摊、按余量步进的算法，烧 CPU 用释放 GIL 的哈希线程），并修掉补内存时持有 GIL、启动后约 1 分钟 GPU 利用率接近 0 的问题。原话与取舍见[记录](records/keepalive-target-utilization.md)。同版带上 11 月 19 日的改动：按用户要求删除“提醒”（App 页面、总览卡、菜单栏数字、系统通知、`alerts` 表与接口全部去掉），并改写 Agent 规则为用卡前再申请、不跑就归还，见[状态文档](../IMPLEMENTATION_STATUS_zh.md)同日条目。
- **5.6.0（11 月 15 日）**：每台服务器可分别设置占卡时的 GPU 利用率、显存占用率、内存占用率（用户选定三项分开设、内存按占住的卡分摊；默认都是 85%，内存可设 0 不占）。worker 按目标比例计算、显存补到目标、内存每 5 秒按余量收放并设 `oom_score_adj=1000`；改目标时先停后起。helper 需在各服务器升级后才生效，真实服务器读数未测。原话与取舍见[记录](records/keepalive-target-utilization.md)。同版应用户要求，`gpu_apply` 的每张卡带型号与显存（逐卡写，因为挑卡不分型号），`gpu_status(task)` 按型号合并列出，集群任务的卡数不再报 0，见[状态文档](../IMPLEMENTATION_STATUS_zh.md)同日条目。
- **5.5.0（11 月 11 日）**：容器服务器上归还任务也能结束进程（按 `CUDA_VISIBLE_DEVICES` 认进程，认不出的不碰，不再误报已退出）。按用户要求测试 Agent 调度与 App 交互并修复：超出任何服务器卡数的申请改回不可重试的 `gpu_count_too_large`，错写服务器编号直接说找不到，`take_over` 不再为别的项目的同名任务另开新卡；App 等服务器的操作按服务端最坏耗时给超时，确认框只写真会发生的事，删除被占卡挡住时说明要先结束占卡。测试方法、未验证项见[状态文档](../IMPLEMENTATION_STATUS_zh.md)同日条目。
- **5.4.0（11 月 10 日）**：用户选定：App 里归还任务即结束它的进程（核对后 SIGTERM，10 秒后 SIGKILL，只限登录账号的进程）；Agent 可归还别的项目留下、确认无人在用的任务；服务器页用量改为最近 30 秒平均。另修菜单栏深色模式、统一方块与指标条配色、整理服务器页列宽与悬停。原话与取舍见[决定记录](records/return-ends-processes-and-agent-cleanup.md)。随后：服务器列按地址长度收窄、剩余宽度由任务列和指标平分。
- **5.3.0（11 月 7 日）**：服务器组可以在 App 里建好并放进服务器——侧边栏「服务器组」旁的 + 打开一张表单，填名称、勾选服务器、确认路径，标识按名称自动生成；编辑时增减成员，没移动的服务器逐台说明原因。点击表头、行和按钮不再留下整列宽的焦点框（去掉了强制的 `.focusable()`）。同版带上 Slurm 立即申请失败后的终态对账与重试。见[状态文档](../IMPLEMENTATION_STATUS_zh.md)。
- **5.2.3（11 月 6 日）**：起卡后清理也失败时留下的占卡 worker 以前永远成为“外来进程”；现在记 `cleanup_pending` 并每轮重试停掉，只停 helper 自己记录的 worker，见[状态文档](../IMPLEMENTATION_STATUS_zh.md)。
- **5.2.2（11 月 5 日）**：挂着占卡的空卡申请失败、提示“请升级 helper”，实为停占卡时新建 SSH 连接超时；占卡已改走和采集同一条复用连接，连不上改报可重试的 `keepalive_helper_unreachable`，见[状态文档](../IMPLEMENTATION_STATUS_zh.md)。
- **5.2.1（11 月 4 日）**：指标条按余量着色，绿、黄、橙，红色只表示出错。
- **5.2.0（11 月 4 日）**：参考 cc-switch 的界面第一轮，白底细描边、窄页头、绿色容量环、独立的图表色、分段筛选，字号全部走 `Typography`。第二轮（详情、任务、设置的结构）样稿已出，用户决定先不做，见[讨论](discussions/cc-switch-reference.md)。
- **5.1.1（11 月 4 日）**：更新脚本误报“后台没有就绪”的根因是 LaunchAgent 的 `Background` 优先级，已改成 `Standard`，实测和取舍见[状态文档](../IMPLEMENTATION_STATUS_zh.md)。日常环境已更新到 5.1.1，更新脚本一次跑通。
- **5.1.0（11 月 4 日）**：用户看过 5.0.0 的效果后，服务器列和每张卡列恢复两行，表头改成带图标的横条，总览、服务器页和任务页收成四档字号，见[讨论](discussions/beszel-reference.md)。
- **5.0.0（11 月 4 日）**：参考 Beszel 放松界面，修复合盖唤醒回收和轮询问题，见[讨论](discussions/beszel-reference.md)。磁盘采集和探针分段超时尚未开始，等用户确认只看本地盘是否够用。
- **App 界面重新整理（11 月 2 日，4.1.0；4.1.1 改用系统侧栏并标出趋势线的采集中断；4.2.0 方块改说负载、服务器组各成一张卡片）**：原生 macOS 骨架，总览吸收数据仪表与分组方块，中性底，暂不做深色。契约见 [DESIGN_SYSTEM](../DESIGN_SYSTEM.md)，未验证项见[状态文档](../IMPLEMENTATION_STATUS_zh.md)顶部条目。
- **4.0.0 已发布（10 月 31 日）**：见[计划](plans/v4-agent-and-app-redesign.md)。
  P0–P6 完成，本机运行该构建，直连链路实机通过。Slurm 真实流程经用户决定暂不验证。
  4.0.1 将 MCP 收为三个工具（6.0.0 增至四个）。未验证项见[状态文档](../IMPLEMENTATION_STATUS_zh.md)顶部条目。
- **通用分配模型与共用节点观测（9 月 8 日）**：用户已接受并要求执行，正式分配记录、连接维持、
  GUI/CLI/MCP 定位与迁移已实现并部署本机；显式接管已有连接、重启保持意图、18 节点和外部
  作业只读核对通过。真实申请／进入／归还和密码／TOTP 重认证仍待现场专用测试分配验证。
  后续按用户纠正改为普通／插件共用节点观测、协议 v5；节点实时用量与作业统计分开。
  用户已批准并登记计算节点主机密钥；严格校验通过，当前实际阻塞为计算节点账号认证拒绝（auth_failed）。
  决策见[插件计划补记](plans/server-plugin-mechanism.md)，交付见[当前实现状态](../IMPLEMENTATION_STATUS_zh.md)。
- **瀚海“三卡”已定位为过期观测**：`IDX:N/A` 解析错误使采集停在 9 月 4 日，
  配置上限实际为 8。解析器已修并更新本机插件，源码已屏蔽过期容量；
  后台采集已恢复 ONLINE，观测到 57 张空卡、单节点最大 8 张；未提交作业，
  控制面修复已部署。节点列表继续沿用原表格，连接列使用 host:port，排序按实际列值且缺失值置后，实机验证已通过；有节点明细时不重复列登录入口行。详见[插件计划补记](plans/server-plugin-mechanism.md)和[状态文档](../IMPLEMENTATION_STATUS_zh.md)对应条目。
- **「连接失败」已修复**：见[观测层重做与项目收口](plans/observation-layer-and-consolidation.md)。
  根因是一个超时数字同时当连接和整个观测的预算，且多个探测共享同一期限。传输层已改为
  daemon 持有的 SSH 复用连接。Windows GUI、排队申请、预约、维护窗口和人为停用轴已按该计划删除。
- **两条评审已 ACCEPT**：[server groups + 任务声明式 GPU 需求](records/server-groups-and-gpu-demand-review.md)
  与[范围缩减](records/scope-reduction-review.md)的候选 2 均被判 `ACCEPT`——前者关闭了
  Web 空组、workspace 预填、人类多主机误用三个失败点，同时保留 ungrouped/plugin/keepalive
  串行化/显式跨组 span 的兼容；后者关闭了已删外部调度器仍被文档描述为现有能力、
  浏览器 UI 打包、session setting、死类型/死投影与失效 `profile_id` 列这几个问题，
  受保护的运行路径未被打破。对应的选定方向记在
  [server groups 与 GPU 需求计划](plans/server-groups-and-gpu-demand.md)。
- **开源整改与插件机制两条线**：
  [开源可维护性全面整改](plans/open-source-readiness-overhaul.md)（含 `service.py` 拆分等后续项）与
  [服务器插件机制（瀚海 22 为首个插件）](plans/server-plugin-mechanism.md)。
- **端点连通性与容量边界**：
  [端点 monitor 状态的两条正交轴拆分](records/endpoint-monitor-status-axis-split.md) 与
  [端点连通性状态的两条轴与单一判据](records/endpoint-reachability-axes-and-single-criterion.md) 将连通性统一为 `last_success_at` 单一年龄判据；
  [端点 CPU/内存容量的权威来源](records/endpoint-capacity-authority.md) 将容器 cgroup 份额统一收口到 `_host_capacity`。
- **p8908 占卡/任务同卡相撞的四条修法已落地**：见
  [占卡程序与 agent 工作负载相撞（p8908）](records/keepalive-workload-collision-p8908.md)——
  控制面新增唯一存活原语 `_lease_liveness_age_seconds`（现在查询任务 `gpu_status(task)` 即心跳），进程缺席改由 `process_observations.absent_since` 的证据链计时（断连重置，窗口 60 秒）；人工「释放空闲占用」与自动回收共用 `_manual_release_verdict`；占卡起卡新增 `keepalive_start_cooldown_seconds`。
- **agent 分不清「占卡」与「任务占用」的根因已定位并补上契约文本**：见
  [MCP 投影瘦身与 macOS GUI 优化](records/mcp-projection-and-macos-gui-optimization.md)——
  已在 `agent_contract.py` 中补齐卡状态词表与 `KEEPALIVE` 定义并重新渲染生成物。
- **已折叠并删除的早期 1.x / `gpu-broker` 历史文档（原文留存于 git 历史）**：
  - 早期 `/api/v1` 控制面收口计划、原生 UI 下一阶段计划（inspector/协调轨未采用）、整机 `gpu_set_keepalive` 讨论与扩展计划均已被现行 `/api/v2` 控制面、[DESIGN_SYSTEM](../DESIGN_SYSTEM.md)（含用户定下的「占卡」术语）与[per-GPU 占卡范围](records/per-gpu-keepalive-scope.md)取代。
  - `gpu-broker` 更名迁移、1.x 打包分叉（结论：桌面端 `build-macos-app.sh` 与 `verify-macos-app.sh` 必须串行执行，禁止并发构建同一根目录 `ServerPilot.app`）、1.5.x–1.8.x 阶段性评审及 `docs/archive/` 旧版测试证据归档均已完结并清理。

## Document index

### discussions/

- [参考 cc-switch 的界面](discussions/cc-switch-reference.md) — 容量圆环为什么难懂、cc-switch 值得学什么、三轮改造的安排；第一轮已随 5.2.0 发布，第二轮暂缓
- [参考 Beszel 的功能与界面](discussions/beszel-reference.md) — Beszel 的松弛感来自哪里、哪些功能值得融入、讨论中发现的 ServerPilot 问题；首页选方案 A，5.0.0 已交付，磁盘采集未决

### experiments/

- [冒名 daemon 占住 8787](experiments/impostor-daemon-holds-8787.md) — 断言「8787 被冒名 daemon 占住，而非 daemon 未启动或远端 keepalive 孤儿占卡」，以 `launchctl list`、`lsof`、`/health/ready` 作判别

### plans/

- [任务排队、按服务器排线路与任务进度](plans/task-queue-and-lanes.md) — 用户 11 月 29 日选定：ServerPilot 启动经队列提交的作业、单卡作业并行铺满空卡且可写卡数范围、补空隙不推迟排头作业、进度按时长与作业数；推翻 4.0 的“不排队”
- [4.0 Agent 与 App 重设计](plans/v4-agent-and-app-redesign.md) — 已批准并合入 `master`；含决定表、P0 实测与分阶段计划
- [ServerPilot 服务器插件机制](plans/server-plugin-mechanism.md) — ServerPilot 服务器插件机制（瀚海 22 为首个插件）与共用节点观测补记
- [Server groups and task-declared GPU demand](plans/server-groups-and-gpu-demand.md) — ServerPilot 一等公民 server groups 与常规 GPU 需求选择；已被评审 ACCEPT
- [观测层重做与项目收口](plans/observation-layer-and-consolidation.md) — 「连接失败（常常六台同时）」的根因与选定修法；传输层改 SSH 复用连接并收口观测面、删除死路径与 Windows GUI
- [ServerPilot 开源可维护性全面整改](plans/open-source-readiness-overhaul.md) — ServerPilot 从「能用的个人项目」整改为可对外维护的开源项目

### records/

- [占卡目标按服务器设置](records/keepalive-target-utilization.md) — 用户要求自定义占卡利用率、显存、内存、CPU 目标（分开设、按卡分摊、CPU 默认 0）；改目标先停后起与旧 helper 兼容
- [归还即结束进程、Agent 清理无人任务、30 秒平均](records/return-ends-processes-and-agent-cleanup.md) — 改变“ServerPilot 不停止用户程序”边界的用户决定原话，以及三处取舍
- [空闲租约两阶段回收与占卡可见性](records/idle-lease-reclaim.md) — 空闲 GPU 回收（Agent 释放不及时 / 占卡服务器 10 分钟空卡强收 / 占卡异常可见性）
- [占卡程序与 agent 工作负载相撞（p8908）](records/keepalive-workload-collision-p8908.md) — 唯一存活原语、`absent_since` 证据链计时、共用 `_manual_release_verdict`、起卡冷却期
- [per-GPU 占卡范围](records/per-gpu-keepalive-scope.md) — ServerPilot 空闲占卡从整机切换为逐 GPU
- [keepalive 失控后如何拨回正轨](records/keepalive-recovery-not-lease-ttl.md) — 控制面不可用时，被 keepalive 占住的 GPU 如何经显式命令回到可用状态
- [端点 CPU/内存容量的权威来源](records/endpoint-capacity-authority.md) — 容量口径由 `_host_capacity` 单独拥有，容器取 cgroup 配额，算不出时 fail closed
- [端点 monitor 状态的两条正交轴拆分](records/endpoint-monitor-status-axis-split.md) — 连通性轴与人为设定轴拆分并通过对抗性审查
- [端点连通性状态的两条轴与单一判据](records/endpoint-reachability-axes-and-single-criterion.md) — 连通性只用 `last_success_at` 年龄单一判据
- [四项核心功能产品范围](records/four-core-product-scope.md) — ServerPilot 产品范围收敛为四项核心功能
- [Scope reduction 审查判决](records/scope-reduction-review.md) — 范围缩减候选的审查判决；候选 2 已 ACCEPT
- [Server groups and GPU demand 审查判决](records/server-groups-and-gpu-demand-review.md) — server group + 任务声明式 GPU 需求实现候选的审查判决；候选 2 已 ACCEPT
- [MCP 投影瘦身与 macOS GUI 优化](records/mcp-projection-and-macos-gui-optimization.md) — MCP 响应投影优化、状态词表与 `KEEPALIVE` 定义补齐、WCAG 对比度校准
- [macOS App 设计契约一致性与可访问性审计](records/macos-design-contract-audit.md) — macOS App 设计契约一致性与可访问性审计基准
- [ServerPilot 1.8.0 开源可维护性审查](records/open-source-readiness-review.md) — ServerPilot 1.8.0 + 插件工作的开源可维护性审查

### guides/

目前没有文档。
