# ServerPilot Agent / MCP 使用指南

ServerPilot 负责确认和协调算力归属；项目自己启动、停止已获授权的工作负载。工具参数和完整约束以 MCP server instructions / schema 为准，本页只写安装和日常路径。

## 安装与注册

在本仓库根目录安装本机 daemon：

```bash
uv tool install --force .
serverpilot daemon install --source-root "$PWD"
serverpilot daemon status
```

按客户端注册 MCP：

```bash
serverpilot mcp install --client codex     # 或 claude、cursor、antigravity、gemini、opencode
```

`install` 只写入该客户端的启动命令，不刷新客户端已经缓存的工具列表。升级后需要让客户端重连 MCP 并重新 `tools/list`：Cursor 在设置里 Disable → Enable 或重载窗口；Antigravity 在 **MCP Servers** 面板刷新/重连或重启客户端；Gemini CLI 重启会话（可用 `/mcp` 核对状态）；OpenCode 会监听配置文件热重载（必要时运行 `/reload` 或在 `/mcps` 中重连）。漏做这一步时，客户端仍按旧 schema 调工具。

`install` 走各客户端自己的配置机制：Codex 与 Claude Code 调用它们的 `mcp add`；Cursor 合并进 `~/.cursor/mcp.json`；Antigravity 合并进 `~/.gemini/antigravity/mcp_config.json`（若该路径已指向 `~/.gemini/config/mcp_config.json` 或存在 `~/.gemini/config/`，则直接更新共享文件并保持符号链接不断开）；Gemini CLI 合并进 `~/.gemini/settings.json`；OpenCode 合并进 `~/.config/opencode/opencode.json`（遵循 `XDG_CONFIG_HOME`，采用 V2 `mcp.servers` 格式并保留同目录 `opencode.jsonc` 中的其他配置）。写入 JSON 时保留已有的其他 server 和无关配置项，JSON 损坏或 server 节点结构异常时拒绝覆盖。客户端 CLI 不在 PATH 上时命令会明确失败，并提示改用 `config` 自行注册。

`serverpilot mcp config --client all` 只打印不写盘，输出每个客户端的注册命令或配置文件内容，用于手工粘贴与核对。

| 客户端 | MCP 注册 | 全局规则 |
| --- | --- | --- |
| Codex | `serverpilot mcp install --client codex` | `serverpilot mcp policy --install --client codex` |
| Claude Code | `serverpilot mcp install --client claude` | `serverpilot mcp policy --install --client claude` |
| Cursor | `serverpilot mcp install --client cursor` | `serverpilot mcp policy --print --client cursor` 后粘贴到 User Rules |
| Antigravity | `serverpilot mcp install --client antigravity` | `serverpilot mcp policy --install --client antigravity`（写入 `~/.gemini/GEMINI.md`） |
| Gemini CLI | `serverpilot mcp install --client gemini` | `serverpilot mcp policy --install --client gemini`（与 Antigravity 共用 `~/.gemini/GEMINI.md`） |
| OpenCode | `serverpilot mcp install --client opencode` | `serverpilot mcp policy --install --client opencode`（写入 `~/.config/opencode/AGENTS.md`） |

标准配置块（手工注册时使用）：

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

源码 / `uv tool install` 安装后 `serverpilot-mcp` 在 PATH 上，直接写命令名即可。`serverpilot mcp config` 会自动解析出当前安装实际可用的那一个。客户端接入和配置检查都在命令行完成。

daemon 未运行时，macOS 上的 MCP 会尝试启动同一用户的 LaunchAgent；daemon 不兼容或未就绪时，调用会明确失败，不会创建备用数据库，也不会改走 SSH。

`serverpilot-mcp` 的行为约束（instructions 与随包安装的规则文本）由 `src/serverpilot/agent_contract.py` 一处渲染；每个工具的参数及其说明写在 `src/serverpilot/mcp_server.py` 的工具 schema 里，改参数说明去那里。两者由 `tests/test_agent_policy.py` 交叉校验，确保契约里提到的参数确实存在。默认配置不需要 `enabled_tools` 白名单。

集群申请需显式提供 `duration_seconds`（任务预计使用秒数，到期自动结束）；直连服务器可选。普通 SSH 分配使用返回的 CUDA 选择器；
`entry.kind=allocation` 时先按提供方指引进入已有分配，注意 `verified` 状态和实际截止时间。
物理卡号与环境内设备编号不能互换；未知映射不猜测。`allocation_unconfirmed` 要核对原申请，
`release_pending` 表示仍保留占有。

## 日常 GPU 路径

```text
申请 → 使用返回的分配 → 释放
```

这条路径上的规则只有一个来源：`src/serverpilot/agent_contract.py`。Agent 在运行时从 MCP server instructions 读到它；同一份文本渲染成 `docs/AGENT_MCP_policy.en.md`，`.cursor/rules/serverpilot.mdc` 是它加上 Cursor 的 frontmatter。这两个文件是生成物：改契约改 `agent_contract.py` 再重新生成，`serverpilot mcp policy --check` 会把不一致直接打成 diff。本页不再复述规则，因为复述出来的那一份会先失效。

返回体里每个字段的形状不属于契约文本：以 MCP 工具 schema 和 REST 响应为准。每个工具的响应大小有预算，由 `tests/test_mcp_tools.py` 约束。

全局规则需要单独安装：`serverpilot mcp policy --install`（可加 `--client codex|claude|antigravity|gemini|opencode` 单独写入；仅替换 `<!-- SERVERPILOT_GLOBAL_START -->` 与 `<!-- SERVERPILOT_GLOBAL_END -->` 之间的块，保留文件里的其他内容）。

工具权限：`serverpilot mcp install --client claude` 在终端里会询问是否放行，`--allow-tools` 直接同意，`--no-allow-tools` 不改动。放行只向 `~/.claude/settings.json` 的 `permissions.allow` 添加 `mcp__serverpilot`，其余内容不变，文件无法解析时拒绝写入。这会让该服务器的工具不再经过确认和 auto mode 分类器，默认不放行。Codex、Cursor、Antigravity、Gemini CLI 和 OpenCode 走各自的审批设置。

每次调用依次从显式 `project`、客户端 MCP `roots`、`SERVERPILOT_PROJECT` 和工作目录确定项目。根目录和用户主目录不算项目。编辑长期委托必须明确指定项目。项目名使用同一套规范化规则，多窗口并发额度合并计算。

- Claude Code 和 Cursor 通过 MCP `roots` 提供项目；Codex、Gemini CLI 与 OpenCode 默认按工作区目录启动本地 `serverpilot-mcp`（以工作区为 `cwd`，在项目目录外或显式开启 `pool: true` 共享连接时回退到 `SERVERPILOT_PROJECT` 或显式 `project`）。
- Antigravity 以单一全局 `serverpilot-mcp` 进程服务多个工作区，启动目录为 `/` 且不提供 MCP `roots`：不要在全局 `mcp_config.json` 中固定写死 `SERVERPILOT_PROJECT`（否则多个项目会混成同一个项目，只有单项目专用配置才适合设置该环境变量）；让 Agent 在每次工具调用时显式传 `project`。缺省时会返回 `project_required` 与可执行的 `next` 提示；同一全局 MCP 进程上的不同 `project` 会隔离到各自的 session，互不串用 `mine` 任务与租约。

经 `queue` 启动的作业会自动注入环境变量 `SERVERPILOT_PROGRESS_FILE`：驱动脚本向该文件覆写一行 `done/total`（如 `1893/2000` 或 `1893/2000 episodes`）、百分比（如 `94.7%`）或 `0..1` 小数（如 `0.947`），即可避开 stdout 日志噪声，在 `status(task=...)` 与桌面端进度条中实时展示准确进度。

## 边界

- 本版替换旧的四工具接口，部署后同步刷新后台、MCP、受管规则和客户端工具列表。受管规则之外手写的旧工具名也需要改掉。
- 人在 App 管理机器、分组和占卡，核对或撤销委托，必要时取消排队或停止运行。Agent 按明确指令设置项目范围和限额，日常安排队列、检查日志、交还资源。
- 登记、连接配置、建组和改名交给 Agent。App 保留查看、移组、移除和必要确认。Agent 可代写给人看的一句话分组说明，与自己的结构化指引独立保存。旧版环境说明保留在原字段，不自动转为可执行命令、授权或新指引。
- 首次信任或公钥更换要核对具体地址、端口和指纹。人可以在对话中确认，也可以从 App 直接核对同一次请求。打开详情不会触发扫描或延长确认期限。请求过期、复查失败或指纹变化后，需重新检查并核对。采集失败时保留登记。只在本机单用户环境使用，项目委托仅用于协调资源。
- ServerPilot 返回 SSH 连接参数但不提供密码、私钥或 shell；它复用当前用户已有凭据，也不代替项目自己的远端执行授权。

## 自检

```bash
serverpilot daemon status --json
serverpilot --help
```
