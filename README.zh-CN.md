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
  <img src="https://img.shields.io/badge/MCP-8%20tools-7C3AED" alt="Eight MCP tools">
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
| Agent 自主办理 | 按授权接入服务器，在项目额度内申请资源或托管作业。 |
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
  <img src="docs/assets/screenshot-tasks.png" width="960" alt="ServerPilot 任务页的服务器甘特图、运行进度和排队作业">
</p>

## ✨ 核心功能

### 🛰️ 人类实时监控：多台服务器，一张表

服务器页按设置的间隔更新空闲卡、任务归属和采集异常。分组名称可以修改，已有任务仍指向原组。服务器默认继承分组工作目录，也可单独指定。App 的说明供人阅读，Agent 通过 MCP 按需获取环境和存储指引。

### 🧩 Agent 接入与运行

明确给出 SSH 地址和组名后，Agent 可查重、登记和验证连接。首次见到或更换 SSH 公钥时，需要你核对地址、端口和指纹。打开服务器详情即可核对 Agent 发起的有效指纹请求。确认后自动复查，失败时保留登记。移除登记不会删除远端文件。

告诉 Agent 项目可用哪些组、并发卡数、是否允许托管和可选期限，Agent 据此设置项目委托。多个窗口共用额度。你可以在设置里核对范围、用量和期限，随时撤销。撤销不会停止已启动的任务。离线服务器仍可能启动已接收的作业，确认前会显示待处理的数量。

有排队作业的服务器各自运行一个小队列（ServerPilot 装在 `~/.serverpilot/queue/` 下，只在有活时运行，需要服务器有 `python3`），按顺序以 SSH 登录账号启动作业：设好 `CUDA_VISIBLE_DEVICES` 和 `SERVERPILOT_GPU_COUNT`，日志写到工作目录下的 `serverpilot-logs/`，进程退出后按退出码记成功或失败，再启动下一个。Mac 合盖或离开内网时照常运行，Mac 回来后按服务器记下的时间补上进度。作业可以写 `after` 等前面的任务成功再开始、写 `retries` 失败后重跑；互不依赖的单卡实验会同时铺到所有空卡上；写了 `max_gpus` 的作业在一台服务器上尽量多拿卡；一台服务器排空时会接走别台上还在等、它也能跑的作业。

App 启动后直接显示服务器表。任务页按服务器显示运行进度和预计开始时间，每台服务器最多预览 5 个排队作业，下方保留完整队列。取消时会核对作业编号，避免停掉同名的新作业。近 24 小时结束的作业每次只读取 15 条，可按结果筛选、按作业名或项目搜索，点开一行核对项目、服务器和卡数。运行中的作业会说明能否离线继续。排队顺序、命令与日志交给 Agent 处理。

交互任务申请成功后，Agent 会拿到 SSH 连接、远端工作目录、CUDA 选择器和本次运行的引用。归还闲卡不会停止任务。取消排队时若命令已启动，原操作失效。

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

把 SSH 指令和组名交给 Agent 登记。Agent 查重、继承组路径并检查连接，也负责建组、改名、说明及连接配置。首次信任或公钥变化时，你只需核对地址、端口和指纹。

App 里点「管理分组」查看说明和成员、删除空组。点开机器可以换组、管理占卡和移除。移动前会显示工作路径怎样变化。所有管理操作都可点选完成。

内置的 `linux` 采集方式无需在远端安装软件。最新一次采集成功后，GPU 才进入可申请状态。详见[观测与占卡](docs/OBSERVATION_zh.md)。

共享集群（Slurm / LSF / PBS）不要按裸机接入：用本机插件接管观测，只登记当前用户自己的作业，申请走该插件的 `apply` / `release`。随包参考插件是 `slurm-immediate`，没有另一套调度器提交面。接入方式见[观测与占卡](docs/OBSERVATION_zh.md)。

### 3. 🤖 接入 Agent

```bash
serverpilot mcp install --client codex     # 或 claude、cursor、antigravity、gemini、opencode
serverpilot mcp policy --install --client codex
```

Claude Code 安装时会询问是否允许 Agent 调用这些工具时不再确认，`--allow-tools` 表示同意。不放行时，Claude Code 可能暂停询问，或在 auto mode 下拒绝归还 GPU，让无人值守的任务卡住。它只向 `~/.claude/settings.json` 添加 `mcp__serverpilot`。已安装的用户重新运行即可。Codex、Cursor、Antigravity、Gemini CLI 和 OpenCode 使用各自的审批设置，ServerPilot 不改动。

`serverpilot mcp install` 只写启动命令：Codex 与 Claude Code 调用它们的 `mcp add`，Cursor 合并进 `~/.cursor/mcp.json`，Antigravity 合并进 `~/.gemini/antigravity/mcp_config.json`（若存在或指向 `~/.gemini/config/mcp_config.json` 则写入共享文件），Gemini CLI 合并进 `~/.gemini/settings.json`，OpenCode 合并进 `~/.config/opencode/opencode.json`（`mcp.servers`，遵循 `XDG_CONFIG_HOME`），都不会覆盖你已有的其他 server 或无关配置。`serverpilot mcp policy --install` 会更新 Antigravity / Gemini CLI 共用的 `~/.gemini/GEMINI.md` 以及 OpenCode 的 `~/.config/opencode/AGENTS.md` 中 ServerPilot 受管块，不影响文件里的其他规则。安装不会刷新客户端已经缓存的工具列表；升级后要重连该 server（Cursor：Disable → Enable 或重载窗口；Antigravity：在 **MCP Servers** 中刷新/重连或重启；Gemini CLI：重启并用 `/mcp` 核对；OpenCode 自动热重载或运行 `/reload`）才会重新 `tools/list`。

如果客户端不提供 MCP 工作区根目录且启动目录为 `/`，每次调用都传入项目名。多项目共享客户端时不要在全局配置里固定 `SERVERPILOT_PROJECT`，以免不同窗口的任务混在一起。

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

可以直接让 Agent 检查某组是否有单机能容纳实验。试算不会占卡。即时实验由 Agent 准备好环境后申请并启动，托管实验由服务器按顺序执行，重新连接后可查看退出结果和日志。

[自动生成的 MCP 契约](docs/AGENT_MCP_policy.en.md)列出八个工具。新版移除了旧工具名。升级时需同步更新本机后台、客户端入口和受管规则，重新连接 MCP。

## 🖥️ 打开桌面 App

日常用「服务器」看机器、分组和占卡，用「任务」看进度、取消排队或停止运行。打开「设置」就能核对或撤销项目委托。App 仅在搜索时可以输入文字。客户端接入见 [MCP 安装指南](docs/AGENT_MCP_zh.md)。

### macOS

先装 CLI——那才是后端。然后打开桌面 App 看状态、归属和异常。App 不自己跑控制面。

```bash
open "./ServerPilot.app"
```

没有浏览器界面。

## 🛡️ 边界与安全

- 托管队列以 SSH 登录账号执行已提交的命令。明确停止时，服务会检查运行实例、卡集和进程身份，App 会要求确认。占卡进程在交出卡前让位。支持申请和归还的插件按提供方协议处理分配。
- 服务器状态来自固定采集：内置 `linux` 探针（固定只读查询，远端不需要安装任何东西），或本机插件的 `observe`。插件调用契约是 v5 固定动词：`info`、`observe`、`apply`、`release`，以及可选的 `connect` / `disconnect`。插件不会收到 shell、密码或私钥。契约见 [观测与占卡](docs/OBSERVATION_zh.md)。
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
