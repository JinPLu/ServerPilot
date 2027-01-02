<p align="center">
  <img src="desktop/assets/ServerPilot%20Icon.png" width="96" alt="ServerPilot icon">
</p>

<h1 align="center">ServerPilot</h1>

<p align="center">
  <strong>Agent 自己拿卡、排队跑实验，人类一屏监控全局。</strong><br>
  本机 MCP 调度控制面 · 原生 macOS 桌面 App · 离线过夜队列 · 远端零安装
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="#-界面预览">界面预览</a> ·
  <a href="#-核心亮点">核心亮点</a> ·
  <a href="#-快速开始">快速开始</a> ·
  <a href="#-边界与安全">边界与安全</a> ·
  <a href="#-文档">文档</a>
</p>

<p align="center">
  <a href="https://github.com/JinPLu/ServerPilot/releases"><img src="https://img.shields.io/github/v/release/JinPLu/ServerPilot?label=%E7%89%88%E6%9C%AC&color=111827" alt="最新版本"></a>
  <img src="https://img.shields.io/badge/%E6%94%AF%E6%8C%81%E5%AE%A2%E6%88%B7%E7%AB%AF-Claude%20Code%20%C2%B7%20Codex%20%C2%B7%20Cursor%20%C2%B7%20Antigravity%20%C2%B7%20Gemini%20%C2%B7%20OpenCode-2563EB" alt="支持主流 AI 客户端">
  <img src="https://img.shields.io/badge/MCP-8%20tools-7C3AED" alt="8 个 MCP 工具">
  <img src="https://img.shields.io/badge/macOS-%E5%8E%9F%E7%94%9F%20Swift%20App-0F172A?logo=apple&logoColor=white" alt="原生 macOS App">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-334155" alt="MIT License"></a>
</p>

<p align="center">
  <img src="docs/assets/serverpilot-workflow-cartoon.png" width="960" alt="ServerPilot：将零散 GPU 汇总为可供 Agent 协作的资源池，并由人类实时监控">
</p>

<p align="center"><sub>概念示意图，不代表真实资源状态或 App 页面。</sub></p>

> 🤖 **AI Agent 已经会自己改代码、跑实验了，GPU 还要靠你一张张手工 `nvidia-smi` 分吗？**

同时开几个编程 Agent 窗口跑实验，手工查卡分卡太耗精力；直接放手让它们各自 SSH 抢卡，又容易撞卡或忘了归还。

**一个本机用户，管理多台服务器与协作 Agent**——ServerPilot 用一套本机控制面把后台 daemon、8 工具 MCP 与原生 macOS App 连在同一份已提交快照上（无浏览器界面）：

| 核心价值 | ServerPilot 提供什么 |
| --- | --- |
| **统一资源事实** | GUI、CLI 与 MCP 共用同一份本机快照，多窗口不再各自瞎猜或撞卡。 |
| **Agent 自主办理** | 在项目授权的组与并发额度内，自主查卡、领卡、提交离线排队作业并按卡归还。 |
| **人类实时监控** | 一屏查看裸机 GPU、纯 CPU 节点与共享集群的负载、甘特图与归属，异常时一键纠错。 |
| **逐卡空闲占卡** | 可选占卡让空闲卡按目标待命；Agent 申请时只让出目标卡，归还后自动恢复，不碰他人任务。 |

---

## 🖼️ 界面预览

*以下截图均由原生 macOS SwiftUI App 基于脱敏演示数据直接渲染。*

### 服务器 — 多机空闲卡、逐卡负载与归属一目了然

<p align="center">
  <img src="docs/assets/screenshot-servers.png" width="960" alt="ServerPilot 服务器页：分组比较空闲卡数与 GPU、显存、CPU、内存负载">
</p>

- **逐卡状态与归属直观可读**：每张卡独立状态点、GPU / 显存 / CPU / 内存 / 温度条，以及当前持卡任务标签（如 `Claude · project-a`）。
- **异构资源同屏纳管**：直连裸机（固定只读 SSH 探针，远端零安装）、纯 CPU 节点与共享集群（通过本地插件如 `slurm-immediate`）统一展示。

### 任务 — 服务器甘特图、实时进度与离线无人值守队列

<p align="center">
  <img src="docs/assets/screenshot-tasks.png" width="960" alt="ServerPilot 任务页：服务器甘特图、运行进度与排队作业">
</p>

- **Mac 合盖或离网照常续跑**：排队作业由目标服务器上的轻量循环（`~/.serverpilot/queue/`）按序拉起，自动注入 `CUDA_VISIBLE_DEVICES`、`SERVERPILOT_GPU_COUNT` 与 `SERVERPILOT_PROGRESS_FILE`，重连后自动回填真实起止时间与退出码。
- **平时不打扰，异常秒介入**：实时看进度与预计开始时间，按需翻查近 24 小时历史；遇到卡死或归属异常时，确认后一键**停止**或**取消**。

---

## ✨ 核心亮点

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🤖 6 大主流 AI 客户端一键接入</h3>
      原生支持 <strong>Claude Code、Codex、Cursor、Antigravity、Gemini CLI 与 OpenCode V2</strong>。8 个精炼 MCP 工具覆盖查容量、领卡、提交过夜队列、归还、登记机器、维护分组指引与项目额度委托。
    </td>
    <td width="50%" valign="top">
      <h3>🌙 过夜队列，合盖不中断</h3>
      支持无依赖单卡铺满全空卡、<code>after</code> 串行依赖、<code>retries</code> 失败自动重试、<code>max_gpus</code> 弹性多卡及空机自动接活；Mac 休眠或离开内网照常跑完一整夜实验。
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🛡️ 默认 Fail-Closed 安全护栏</h3>
      采集过期、连接异常或检测到未知外部进程一律拒绝分配。新机器首次 SSH 指纹须由你确认；人工停止进程前通过 Linux <code>pidfd</code> 核验身份，不误杀无关进程。
    </td>
    <td width="50%" valign="top">
      <h3>🐶 可选彩蛋：逐卡空闲占卡</h3>
      仅用于你有管理权限的机器，可按服务器自定义 GPU / 显存 / CPU / 内存待命目标；领卡时只让出目标卡、归还后恢复待命，绝不碰未知或他人正在运行的任务。
    </td>
  </tr>
</table>

### 日常直接这样跟 Agent 说

```text
「帮我把 ssh user@gpu-01 登记到训练组并检查连通性。」
「给 project-a 授权使用训练组，上限 4 张卡，允许提交过夜队列。」
「看看训练组还有没有单机 2 张空卡；如果满载，把这 4 组消融实验排进过夜队列，失败重试 1 次。」
```

---

## 🚀 快速开始

需要 **macOS**、[Python 3.12+](https://www.python.org/) 与 [uv](https://docs.astral.sh/uv/)。

### 1. 安装并启动本机后台

```bash
git clone https://github.com/JinPLu/ServerPilot.git
cd ServerPilot
uv tool install --force .
serverpilot daemon install --source-root "$PWD"
serverpilot daemon status
```

后台由用户 LaunchAgent 启动，监听 `http://127.0.0.1:8787`。macOS 上 **CLI 就是后端**，桌面 App 连接该控制面运行。

### 2. 一键接入你的 AI 客户端

支持 `claude`、`codex`、`cursor`、`antigravity`、`gemini`、`opencode`：

```bash
serverpilot mcp install --client opencode
serverpilot mcp policy --install --client opencode
```

| 客户端 | 接入方式与全局规则位置 |
| --- | --- |
| **Claude Code** | `mcp install --client claude`（可加 `--allow-tools` 避免无人值守中断）+ `mcp policy --install --client claude`（`~/.claude/CLAUDE.md`） |
| **Codex** | `mcp install --client codex`（调用 `codex mcp add`）+ `mcp policy --install --client codex`（`~/.codex/AGENTS.md`） |
| **OpenCode V2** | `mcp install --client opencode`（写入 `~/.config/opencode/opencode.json` 并热重载）+ `mcp policy --install --client opencode`（`~/.config/opencode/AGENTS.md`） |
| **Cursor** | `mcp install --client cursor`（`~/.cursor/mcp.json`）+ `mcp policy --print --client cursor` 后粘贴至 User Rules |
| **Antigravity / Gemini CLI** | `mcp install --client antigravity\|gemini` + `mcp policy --install --client antigravity\|gemini`（共用 `~/.gemini/GEMINI.md`） |

### 3. 打开桌面 App 并登记服务器

```bash
open "./ServerPilot.app"
```

把 SSH 地址和组名直接发给 Agent 即可完成登记（裸机只需本机免密可执行 `ssh user@host nvidia-smi -L`，远端零安装），在对话或 App 里核对首次 SSH 指纹后即可开始调度。

<details>
<summary><strong>本机完整更新、手工配置与共享集群接入</strong></summary>

- **源码更新本机 App 与后端（需要 macOS Swift 工具链）：**
  ```bash
  zsh desktop/update-macos-app.sh
  ```
  原地替换根目录 `ServerPilot.app` 与正式后端、重启并核对运行 build id，现有数据与在途实验完整保留。MCP 重连与远端 helper 升级见[升级检查清单](docs/UPGRADE_CHECKLIST_zh.md)。
- **手工查看/粘贴配置**：运行 `serverpilot mcp config --client all`（只打印不写盘）。升级后让客户端重连 MCP 以刷新工具列表（Cursor：Disable → Enable；Antigravity：在 **MCP Servers** 重连；Gemini CLI：重启并用 `/mcp` 核对；OpenCode：自动热重载或运行 `/reload`）。
- **多项目共享全局 MCP 的客户端**（如 Antigravity 以 `cwd=/` 启动单一全局进程）：每次调用显式传 `project`，勿在全局配置里写死 `SERVERPILOT_PROJECT`。
- **共享集群（Slurm / LSF / PBS）**：不要按裸机接入，请使用本机 v5 插件（随包参考：`slurm-immediate`），详见[观测与占卡](docs/OBSERVATION_zh.md)。

</details>

<details>
<summary><strong>可选占卡与离线恢复命令</strong></summary>

占卡 worker 以独立会话运行（`start_new_session=True`），控制面退出后不会自动释放。控制面不可用时，以下三条命令可离线恢复状态：

```bash
serverpilot keepalive inspect --endpoint <server-id>   # 查看远端在跑的占卡 worker
serverpilot keepalive stop --endpoint <server-id>      # 停止占卡并释放显卡
serverpilot daemon reclaim                             # 端口被非 launchd 进程占用时收回
```

</details>

---

## 🛡️ 边界与安全

- **单用户本机信任模型**：默认仅监听 `127.0.0.1:8787`，**无认证**（`X-ServerPilot-Actor` 仅作审计标签）。同一系统用户下的本机进程均视作操作者本人；GPU UUID 与 endpoint 是资源身份边界。
- **凭据不外流**：复用你本机已有 SSH 凭据，绝不向插件或 Agent 暴露 shell、密码或私钥。
- **固定采集与 Fail-Closed**：裸机仅跑固定只读 SSH 探针，集群走受限 v5 插件动词（`info`、`observe`、`apply`、`release`，可选 `connect`/`disconnect`）；采集过期、报错或发现未知进程一律拒绝分配（前提是 SSH 用户与本地插件本身可信）。
- **人类掌握关键确认**：首次主机密钥信任、带 `pidfd` 核验的停止进程操作以及项目委托授权与撤销，均需明确确认。

---

## 📚 文档

- [Agent / MCP 接入指南](docs/AGENT_MCP_zh.md) · [自动生成的 MCP 契约（英文）](docs/AGENT_MCP_policy.en.md)
- [观测、集群插件与占卡](docs/OBSERVATION_zh.md) · [升级检查清单](docs/UPGRADE_CHECKLIST_zh.md) · [当前实现与验证状态](docs/IMPLEMENTATION_STATUS_zh.md)
- [更新日志（中文）](CHANGELOG.md) · [Changelog (EN)](CHANGELOG.en.md) · [安全说明](SECURITY.md) · [贡献指南](CONTRIBUTING.md)

## License

[MIT](LICENSE)
