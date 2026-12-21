<p align="center">
  <img src="desktop/assets/ServerPilot%20Icon.png" width="96" alt="ServerPilot icon">
</p>

<h1 align="center">ServerPilot</h1>

<p align="center">
  <strong>Agent 自己拿卡，人类实时监控。</strong><br>
  给 Agent 的 MCP · 原生桌面 App（macOS）· 开源
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="#-核心功能">核心功能</a> ·
  <a href="#-快速开始">快速开始</a> ·
  <a href="#-agent-用法">Agent 用法</a> ·
  <a href="#-边界与安全">边界与安全</a> ·
  <a href="#-文档">文档</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-2563EB?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/macOS-native%20App-111827?logo=apple&logoColor=white" alt="Native macOS App">
  <img src="https://img.shields.io/badge/MCP-4%20tools-7C3AED" alt="Four MCP tools">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-334155" alt="MIT License"></a>
</p>

<p align="center">
  <img src="docs/assets/serverpilot-workflow-cartoon.png" width="960" alt="ServerPilot：将零散 GPU 汇总为可供 Agent 协作的资源池，并由人类监控">
</p>

<p align="center"><sub>概念示意图，不代表真实资源状态或 App 页面。</sub></p>

> 🤖 Agent 会写代码、跑实验了，GPU 还需要一张张指定吗？

对 Agent，ServerPilot 是一个 MCP：查卡、申请、提交无人值守队列任务，以及归还。对人，它是一个 macOS App：看多台服务器的空闲、占用、任务和异常。目前只支持 macOS。没有浏览器界面。

一个本机用户，管理多台服务器与协作 Agent；资源状态、申请和人工纠错始终围绕同一份本机控制面快照。

| 核心价值 | ServerPilot 提供什么 |
| --- | --- |
| 统一资源事实 | GUI、CLI 和 MCP 共用 daemon 的已提交快照，不再分别推算或采集状态。 |
| Agent 三步闭环 | Agent 通过 `gpu_status → gpu_apply`（或 `gpu_queue`）`→ gpu_release` 完成日常与无人值守 GPU 协调。 |
| 人类实时监控 | 人可以查看服务器、任务、归属和异常，并在需要时执行受限纠错。 |
| 逐卡空闲占卡 | 可选的占卡功能只让出被申请的卡，用后按策略恢复待命，不影响同机其他卡。 |

## 🖼️ 界面预览

*以下截图均由原生 macOS App 基于脱敏演示数据直接渲染。*

### 服务器 — 分组比较空闲卡数与 GPU、显存、CPU、内存负载
<p align="center">
  <img src="docs/assets/screenshot-servers.png" width="960" alt="ServerPilot 服务器页：分组比较空闲卡数与 GPU、显存、CPU、内存负载">
</p>

### 任务 — 按服务器分组的甘特图、实时进度上报与无人值守队列
<p align="center">
  <img src="docs/assets/screenshot-tasks.png" width="960" alt="ServerPilot 任务页的服务器甘特图、运行进度、排队作业和近期结果">
</p>

## ✨ 核心功能

### 🛰️ 人类实时监控：多台服务器，一张表

按设置的采集间隔更新服务器状态；GPU 空闲、占用、任务归属和采集异常，都在 App 里直接看。服务器可以放进一等分组：分组携带共享工作目录、环境说明和数据/权重说明；成员继承该工作目录，或按服务器覆盖。环境说明只供阅读，不会被执行或注入。可申请容量按 组 → 服务器 → SKU 展示，不是逐张空闲卡菜单。

### 🧩 Agent 自主调度：有空卡，Agent 自己领

MCP 正好四个工具：

- 🔎 `gpu_status`：查看空闲卡、自己的任务和队列，或某个任务、某台服务器
- 🎯 `gpu_apply`：声明任务要几张卡，返回进入方式
- 📋 `gpu_queue`：一次交给 ServerPilot 一批命令，轮到就启动，不用 Agent 盯着
- 🧹 `gpu_release`：归还任务的全部或部分卡，或取消、停止排队的作业

有排队作业的服务器各自运行一个小队列（ServerPilot 装在 `~/.serverpilot/queue/` 下，只在有活时运行，需要服务器有 `python3`），按顺序以 SSH 登录账号启动作业：设好 `CUDA_VISIBLE_DEVICES` 和 `SERVERPILOT_GPU_COUNT`，日志写到工作目录下的 `serverpilot-logs/`，进程退出后按退出码记成功或失败，再启动下一个。Mac 合盖或离开内网时照常运行，Mac 回来后按服务器记下的时间补上进度。作业可以写 `after` 等前面的任务成功再开始、写 `retries` 失败后重跑；互不依赖的单卡实验会同时铺到所有空卡上；写了 `max_gpus` 的作业在一台服务器上尽量多拿卡；一台服务器排空时会接走别台上还在等、它也能跑的作业。

App 启动后直接显示服务器表。任务页按服务器显示运行进度和预计开始时间，每台服务器最多预览 5 个排队作业，下方保留完整队列。取消时会核对作业编号，避免停掉同名的新作业。近 24 小时结束的作业每次只读取 15 条，可按结果筛选、按作业名或项目搜索，点开一行查看命令、退出码和日志路径。

申请成功后，Agent 会拿到 SSH 连接、远端工作目录、CUDA selector 和 `lease_id`，不用再猜服务器、目录或 GPU 编号。删除服务器只在 App 和 REST，不是 MCP 工具；该服务器还有进行中租约时会拒绝。

### 🛠️ 人类纠错反馈：平时不打扰，需要时再纠正

Agent 正常干活时，人只看全局。发现归属不对、连接异常或遗留占用，再人工确认后纠正：可以归还任务（同时结束对应卡上的进程）、取消排队作业，或结清遗留租约。

在直连服务器上停止进程需要 `python3` 和 Linux 的 pidfd 支持。无法安全确认身份时，App 会说明原因并跳过该进程。如果人工归还中断，App 会保留卡的归属，等服务器持续确认空闲后再完成归还，期间不会重复停止进程。

### 🐶 一个小彩蛋：空闲 GPU，先占着（可选）

逐卡占卡可以把确认空闲的 GPU 保持在待命状态。Agent 申请时只让出目标卡，归还后恢复待命，不影响同机其他 GPU。占卡时的 GPU 利用率、显存占用率、CPU 负载和内存占用率按这台服务器的「占卡目标」控制（在服务器详情里分别改；CPU 默认 0%，其余默认 85%；CPU 和内存按卡分摊，别的程序要用时占卡会退让）；这需要服务器上的占卡 helper 与控制面同版本。

只用于你有管理权限的服务器，不碰未知或他人正在运行的任务。

占卡 worker 以独立会话启动（`start_new_session=True`），与控制面分离。控制面停止后，这些卡会一直被占着，直到控制面恢复后 reconcile，或有人手动停掉它们；控制面退出时不会自动释放。

控制面不可用时，可以用这三条命令把状态恢复回来，它们都不依赖 daemon 在线：

```bash
serverpilot keepalive inspect --endpoint <server-id>   # 看远端在跑哪些占卡 worker
serverpilot keepalive stop --endpoint <server-id>      # 停掉它们，放开这些卡
serverpilot daemon reclaim                             # 端口被非 launchd 进程占住时交还
```

`daemon reclaim` 只处理「有 ServerPilot 在应答 8787、但不归 launchd 管」这一种情况；daemon 归属正常时它什么都不做。端口归属校验失败的提示会指出占用进程的 PID 和命令行。

## 🚀 快速开始

从源码启动需要 [Python 3.12+](https://www.python.org/)、[uv](https://docs.astral.sh/uv/) 和 macOS。

### 1. 🧰 启动本机控制面

macOS 上 **CLI 就是后端**。`uv tool install` 装的是 daemon 实际会跑的那份控制面；桌面 App 只是界面，打开 App 不会启动或替换这个进程。

**macOS**，从源码安装，需要 [Python 3.12+](https://www.python.org/) 和 [uv](https://docs.astral.sh/uv/)：

```bash
git clone https://github.com/JinPLu/ServerPilot.git
cd ServerPilot
uv tool install --force .
serverpilot daemon install --source-root "$PWD"
serverpilot daemon status
```

`daemon install` 注册用户 LaunchAgent，由它拉起这份 `uv tool` 安装，且只在 macOS 上可用。

以后更新本机环境，先将当前检出的源码同步到要运行的内容，再执行完整更新入口；需要 macOS Swift 工具链：

```bash
zsh desktop/update-macos-app.sh
```

这条命令同时原地替换根目录 `ServerPilot.app` 和正式后端，重启两者，再核对运行版本与代码内容构建标识。流程会清理经身份确认的旧 App 副本，并要求只有一个从根目录重新启动的 App；重启失败或标识不一致都会报失败。现有数据和 GPU workload 保留。脚本部署当前检出内容，Git 同步、版本号和 tag 发布另行执行。MCP 客户端和远端 helper 的后续检查见[升级检查清单](docs/UPGRADE_CHECKLIST_zh.md)。

无论哪边，服务都监听 `http://127.0.0.1:8787`。

### 2. 🖥️ 登记你的 GPU 服务器

普通服务器 / 自建节点用内置的 `linux` 观测 profile：远端不需要安装任何东西，直接在 App 里登记 SSH 连接和一个绝对远端工作目录即可。最新一次采集成功后，GPU 才进入可申请状态。详细契约见[观测与占卡](docs/OBSERVATION_zh.md)。

共享集群（Slurm / LSF / PBS）不要按裸机接入：用本机插件接管观测，只登记当前用户自己的作业，申请走该插件的 `apply` / `release`。随包参考插件是 `slurm-immediate`，没有另一套调度器提交面。接入方式见[观测与占卡](docs/OBSERVATION_zh.md)。

### 3. 🤖 接入 Agent

```bash
serverpilot mcp install --client codex     # 或 claude、cursor、antigravity、gemini
serverpilot mcp policy --install --client codex
```

Claude Code 安装时会询问是否允许 Agent 调用这些工具时不再确认，`--allow-tools` 表示同意。不放行时，Claude Code 可能暂停询问，或在 auto mode 下拒绝归还 GPU，让无人值守的任务卡住。它只向 `~/.claude/settings.json` 添加 `mcp__serverpilot`。已安装的用户重新运行即可。Codex、Cursor、Antigravity 和 Gemini CLI 使用各自的审批设置，ServerPilot 不改动。

`serverpilot mcp install` 只写启动命令：Codex 与 Claude Code 调用它们的 `mcp add`，Cursor 合并进 `~/.cursor/mcp.json`，Antigravity 合并进 `~/.gemini/antigravity/mcp_config.json`（若存在或指向 `~/.gemini/config/mcp_config.json` 则写入共享文件），Gemini CLI 合并进 `~/.gemini/settings.json`，都不会覆盖你已有的其他 server 或无关配置。`serverpilot mcp policy --install` 会为 Antigravity 和 Gemini CLI 更新共享的 `~/.gemini/GEMINI.md` 中 ServerPilot 受管块，不影响文件里的其他规则。安装不会刷新客户端已经缓存的工具列表；升级后要重连该 server（Cursor：Disable → Enable 或重载窗口；Antigravity：在 **MCP Servers** 中刷新/重连或重启；Gemini CLI：重启并用 `/mcp` 核对）才会重新 `tools/list`。

对于不提供 MCP `roots` 且以 `/` 为工作目录的全局共享 MCP 客户端（如 Antigravity），每次调用按「显式 `project` → `roots` → `SERVERPILOT_PROJECT` → 工作目录」独立解析且不跨调用缓存：多项目共用同一份全局配置时不要写死 `SERVERPILOT_PROJECT`，而是让 Agent 在 `gpu_status`、`gpu_apply`、`gpu_queue`、`gpu_release` 上显式传 `project`（每个 `(MCP 进程, project)` 拥有独立 session，互不串用任务）。仅单项目专用配置才适合设置 `SERVERPILOT_PROJECT`。

想自己粘贴配置就用 `serverpilot mcp config --client all`，它只打印不写盘。标准配置块是：

```json
{
  "mcpServers": {
    "serverpilot": {
      "command": "serverpilot-mcp",
      "env": { "SERVERPILOT_URL": "http://127.0.0.1:8787" }
    }
  }
}
```

各客户端的完整说明见 [Agent / MCP 指南](docs/AGENT_MCP_zh.md)。

## 🤖 Agent 用法

```text
准备好代码和数据（不需要卡）→ gpu_status → gpu_apply(server_group_id=<分组>, gpu_count=<启动配置>, task="任务名") → 立即启动任务 → gpu_release(lease_id)
```

- 任务准备好要上卡时才申请，不要在写代码、调环境时先占着卡；下一次运行不会马上开始，就先归还，准备好再申请。

- 日常申请签名是 `gpu_apply(task, gpu_count=1, server_group_id?, server_id?, duration_seconds?, change?, take_over?, project?)`。Agent 不传 GPU ID，`gpu_apply` 负责选卡，一份租约始终只落在一台机器上。`gpu_count` 来自启动脚本或配置中的任务并行度，安全默认 1，绝不从空闲容量推断。
- 已分组主机（裸机 `direct` 和插件 `delegated`）传 `server_group_id`，再由分配器在组内 best-fit；数据或容器只在某台机器上时可再指定 `server_id`，未分组主机也用 `server_id`。插件接入的集群以正常分组出现，带 `allocation`、`limits` 和 `largest_allocatable_block`（一次申请能拿到的最大卡数，不是池子剩余总数；`null` 表示未知，不要编造数字）。
- 登记和更新主机用 `serverpilot endpoint add` / `update` 或 App；在 App 或 REST 移除服务器，有进行中租约时会拒绝。
- 申请前先看分组的工作目录、环境说明和数据/权重说明。成员继承组工作目录，或按服务器覆盖。环境说明只供阅读，不会被执行或注入。
- `gpu_status` 按 组 → 服务器 → SKU 讲可申请容量（`name`、`vram_mib`、`total_count`、`available_count`），不是逐张空闲卡菜单，也不带遥测：空闲卡上能看到的负载来自 ServerPilot 自己的占卡程序，分配前会被停掉，不能据此认为这张卡被占用。遥测跟着租约走——`gpu_status(task=…, telemetry=true)` 返回 `leased_gpus` 的近 10 分钟均值和 `lease` 汇总（`min_memory_free_mib`、`slowest_gpu`），用来判断自己的任务有没有把卡用好。GUI 与 MCP 读的都是 daemon 同一份 REST 快照，不会重复 SSH 采集；GUI 的逐卡瞬时遥测另有 REST 投影。首次只读采集会把 endpoint 标记为 GPU、纯 CPU 或尚未确认；纯 CPU 服务器保留 CPU/内存监控，会在 `cpu_only_servers` 里列出供参考，但不参与 GPU 分配；这里和 GUI 的 CPU/内存都按该服务器实际拥有的额度算——容器上是 cgroup 配额，不是宿主机的核数和 MemTotal。
- SSH 后先进入返回的 `cwd`，再设置返回的 `env`。`cwd` 是远端工作目录，不是代码仓库。
- CUDA 初始化或工作负载启动失败时，立即 `gpu_release`。
- `no_capacity` 表示不分配、不排队；不要在同一轮反复申请。

## 🖥️ 打开桌面 App

设置页会显示本机 MCP 入口的绝对路径和可直接粘贴的 `mcpServers` JSON。复制后即可交给 Codex、Claude Code、Cursor、Antigravity 或 Gemini CLI。找不到可执行文件时，同一处会说明原因并给出安装提示，而不会编造路径。

### macOS

先装 CLI——那才是后端。然后打开桌面 App 看状态、归属和异常。App 不自己跑控制面。

```bash
open "./ServerPilot.app"
```

没有浏览器界面。

## 🛡️ 边界与安全

- ServerPilot 管理自己的占卡进程和插件侧分配，不启动、迁移或抢占你的工作负载（经队列提交的无人值守作业由 ServerPilot 在轮到时按 SSH 登录账号启动，退出后归还卡，取消时停止该作业进程组）。唯一会结束交互任务进程的情况：你在 App 里归还一个任务并确认，ServerPilot 会核对后结束这个任务的卡上、属于 SSH 登录账号的进程（先 SIGTERM，10 秒后 SIGKILL）。占卡功能会在远端启停每卡一个 CUDA 占卡进程，把该卡的 GPU 利用率、显存和它那一份 CPU、主机内存拉到这台服务器设置的目标（别的程序要用 CPU 和内存时会退让）；`gpu_apply` 交出该卡前会先停掉它。声明了 `apply` / `release` 的插件会在申请、归还时执行对应的分配操作。
- 服务器状态来自固定采集：内置 `linux` 探针（固定只读查询，远端不需要安装任何东西），或本机插件的 `observe`。插件调用契约是 v5 固定动词：`info`、`observe`、`apply`、`release`，以及可选的 `connect` / `disconnect`。不接收任意远端命令，也不提供密码或私钥。契约见 [观测与占卡](docs/OBSERVATION_zh.md)。
- 采集过期、连接异常、未知进程或资源冲突时，本机校验一律拒绝分配（fail closed）。这只对采集**报告的事实**成立：SSH 用户属于受信前提，委托型集群还额外信任插件可执行文件。插件若被替换或本身恶意，漏报了计算进程，该卡就会被判为可申请。
- 控制面默认只监听本机 loopback。没有认证：`X-ServerPilot-Actor` 只是审计标签，任意本机进程都可以带上这个头，以 `allocator` 角色创建 endpoint、改占卡策略、申请 GPU，甚至冒充其他 actor 释放其租约。同一用户账户下的本机进程互不隔离，都相当于操作者本人。GPU UUID 与 endpoint 是资源身份边界。

## 📚 文档

- [Agent / MCP 指南](docs/AGENT_MCP_zh.md)
- [观测与占卡](docs/OBSERVATION_zh.md)
- [升级检查清单](docs/UPGRADE_CHECKLIST_zh.md)
- [当前实现与验证状态](docs/IMPLEMENTATION_STATUS_zh.md)
- [安全说明](SECURITY.md) · [贡献指南](CONTRIBUTING.md)

## License

[MIT](LICENSE)
