# agnet-study

一个以通用 Coding Agent 为目标的 Python 单 Agent 项目：通过命令行接收自然语言需求，调用受控工具阅读代码、修改文件、运行检查，并保存可恢复的任务会话。

项目使用 **OpenAI Python SDK** 连接 **DeepSeek 兼容接口**，由宿主程序负责工具权限、人工审批、任务状态和执行环境。执行后端支持本地工作区，以及阿里云 Agent Sandbox + OSS。

目前处于持续开发阶段，适合学习和验证 Agent 的工具调用、执行控制与恢复机制。

## 功能概览

| 能力 | 说明 |
| --- | --- |
| 代码阅读与修改 | 文件读取、目录枚举、文本搜索、文件创建与编辑；受路径策略和审批规则约束。 |
| 受限代码执行 | Python 代码执行，以及白名单内的测试、编译和 JSON 检查；不提供任意 shell。 |
| 交互式规划 | `/plan` 发起规划，必要时通过选项澄清需求，再生成计划。 |
| 持久会话 | 创建、列出和恢复命名会话；事件记录支持任务追踪与结果核验。 |
| [按需读取历史](#会话架构与按需读取历史) | 在同一会话内按轮次、事件编号或关键词查找已结束任务的可见内容。 |
| [并发读取](#并发读取) | 同一步中相互独立的只读调用默认最多 4 个同时执行，结果按模型发起顺序返回。 |
| [工具防循环](#工具防循环) | 允许持续翻页和多步操作，检测到 3 次重复无效调用时停止本轮。 |
| 异步任务 | 查询任务列表、查看单个任务、取消任务或中断当前请求。 |
| 权限控制 | `partial-control` 与 `full-access` 两种模式，权限由终端宿主控制。 |
| 云端工作区 | 阿里云双沙箱分别承担代码执行与 OSS 持久化访问，已提交文件可恢复。 |
| 联网与 Skills | 支持 Brave 搜索、受控网页读取，以及按需加载项目内的 Skill 说明。 |

## 快速开始

需要 Python **3.11 或更高版本**、Git，以及可用的模型服务 API Key。以下命令在 Windows PowerShell 中执行。

### 1. 下载并安装

```powershell
git clone https://github.com/Luck-dog12/agnet-study.git
cd agnet-study

py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item .env.example .env
```

如果没有 `py` 启动器，可用已安装的 Python 3.11+ 执行 `python -m venv .venv`。后续运行和测试均使用项目的 `.venv`。

### 2. 配置模型

编辑根目录 `.env`，填写自己的配置：

```dotenv
DEEPSEEK_API_KEY=填写你的模型服务密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-v4-flash
```

以上地址和模型名来自配置模板。使用兼容服务时，请改为该服务提供的地址和账号实际可用的模型名；模型需要支持本项目使用的工具调用。系统环境变量优先于 `.env`。

`.env` 已加入 Git 忽略规则，不要把真实密钥写进代码或提交到仓库。

### 3. 启动会话

```powershell
.\agent.cmd --new-session first-task
```

看到交互提示符后，直接输入自然语言，例如：

```text
阅读项目结构，说明程序入口、工具注册位置和测试目录。
```

默认使用 `partial-control` 权限模式。配置模板默认选择 `local` 后端；本地模式的工作区以本仓库目录为基础，启动脚本会先切换到该目录。

无需激活虚拟环境即可使用 `agent.cmd`。安装后也可以激活 `.venv`，直接运行 `agent`。

<details>
<summary>Linux / macOS 启动方式</summary>

```bash
git clone https://github.com/Luck-dog12/agnet-study.git
cd agnet-study
python3 -m venv .venv
.venv/bin/python -m pip install -e .
cp .env.example .env
# 编辑 .env 后启动
sh agent.sh --new-session first-task
```

</details>

## 日常使用

### 会话管理

```powershell
.\agent.cmd                         # 打开或恢复 current 会话
.\agent.cmd --new-session feature-a # 新建指定名称的会话
.\agent.cmd --new-session           # 自动生成新会话名称
.\agent.cmd --list-sessions         # 列出已有会话，不调用模型
.\agent.cmd --resume feature-a      # 恢复已有会话
.\agent.cmd --plain                 # 使用纯文本终端显示
.\agent.cmd --help                  # 查看启动参数，不调用模型
```

同一会话同时只允许一个进程写入。会话被占用时，请关闭原进程或创建另一个会话，不要删除锁文件。

### 交互命令

| 输入 | 用途 |
| --- | --- |
| 普通自然语言 | 发起当前任务。 |
| `/plan 需求` | 进入本次需求的规划流程。 |
| `/status` | 统一查看运行阶段、最近请求结果、后台任务数量、待恢复数量和运行配置。 |
| `/permissions` | 查看权限模式及切换方式。 |
| `/permissions partial-control` | 在空闲提示符切换为受控权限。 |
| `/permissions full-access` | 请求提升权限，终端会要求明确确认。 |
| `/tasks` | 列出异步任务。 |
| `/task ID` | 查看指定任务。 |
| `/cancel ID` | 取消指定任务。 |
| `/interrupt 说明` | 中断当前请求并提供重新评估的说明。 |
| `/recovery` | 只读查看需要核验的修改结果。 |
| `exit` 或 `quit` | 退出。 |

遇到审批或规划选项时，按当前提示回复。执行结果无法确认的修改会进入恢复核验流程；已经发生的操作不会因为模型报错而自动撤销。

`/status` 和 Python 宿主接口 `agent.get_status()` 使用同一套状态查询。`run_state`
表示前台阶段：`idle`、`running`、`waiting_approval`、`waiting_plan`、
`waiting_async`、`stopped` 或 `failed`。最近一轮的 `completed` / `interrupted` /
`error` 单独保存在 `last_turn.kind`，不会把空闲误认为任务成功。`completed` 表示
该轮回复结束，不保证用户目标已经通过验收；`/interrupt` 仍会触发重新评估和继续执行。

已有 `CodingAgent` 实例时，可以直接查询并转换成 JSON 数据供界面或 API 使用：

```python
status = agent.get_status()
print(status.run_state)
print(status.last_turn.kind if status.last_turn else "尚无已结束的请求")
print(status.task_counts.active, status.pending_recovery_count)
payload = status.model_dump(mode="json")
```

返回值是不可变快照，含当前/最近轮次、安全的后台任务元数据、任务统计和事件序号
`last_event_seq`。查询不调用模型、不创建沙箱、不写入或强制刷新事件；任务事实取自
一次已提交事件快照，尚未提交的进度可能稍有延迟。前台空闲时，先前派发的后台任务
仍可能运行，应同时看 `task_counts.active`。Plan 成功前没有持久轮次，因此规划期间
`mode="plan"`，而 `current_turn` 可以为空；取消 Plan 不改变最近持久轮次。

## 会话架构与按需读取历史

**本次更新将已结束任务的历史改为按需读取，取消了默认 8 个工具步骤的上限。**
普通对话的模型请求会带上当前任务的对话和工具步骤，以及必要的系统提示、技能目录和
恢复通知。已结束的任务保存在同一会话中，模型先看目录，再按需读取相关内容。
用户只需在普通对话中说明想查什么。

> 回顾第 2 轮的工具调用，找出当时修改沙箱配置的依据，再核对当前代码有没有变化。

```mermaid
flowchart TD
    A["用户输入、模型回复、工具调用与结果"] --> B["会话事件流 · 只追加，按 seq 编号"]
    B --> C["SessionEventWorkflow.project_context"]
    C --> D["messages · 宿主查看完整消息投影"]
    C --> E["request_messages · 当前任务上下文"]
    C --> F["history · 允许查阅的历史正文"]
    B --> G["按轮次组织的事件目录"]
    E --> H["模型请求"]
    G -->|"工具说明附带简短目录"| H
    H -->|"按需调用"| I["列目录、搜关键词、读历史"]
    G --> I
    F --> I
    I -->|"追加调用和结果"| B
    B --> J["ToolLoopGuard · 检查本轮已提交的结果"]
    J -->|"达到重复阈值"| K["停止本轮并保留已执行结果"]
```

### 从事件到模型上下文

[事件工作流](app/workflow.py) 校验新事件，在每个会话中为事件分配从 1 开始的连续编号
`seq`。一轮从 `turn/start` 到 `turn/end`，可以包含多次模型请求和工具调用。
每次请求前，[Agent 主循环](app/agent.py) 从同一份事件快照生成上图中的三种视图。
其中 `request_messages` 决定本次自动发送的内容，`history` 决定模型还能主动查阅哪些正文。

例如，第一轮共 11 个事件。模型调用 `read_session_events` 并传入 `{"turn":1}`，
可能读到以下 5 个块。编号间隔对应步骤边界等记录，原始日志仍保留全部 11 个事件。

```text
第 1 轮  seq 1–11
├── #2  user/message       用户要求检查配置
├── #4  assistant/message  模型发起工具调用，正文为空
│   ├── #5  tool/call      调用 read_file
│   └── #6  tool/result    读取成功，call_seq=5，assistant_seq=4
└── #9  assistant/message  模型给出结论
```

**目录折叠和摘要覆盖的作用不同。** 会话超过 24 条事件时，目录默认按轮折叠，
展开后仍能查看各事件的编号。若宿主已用摘要覆盖某些完整轮次，读取其中任一轮只返回
当前有效摘要及其覆盖范围。摘要追加在日志末尾，在消息投影中占据被覆盖内容的原位置。

### 模型如何查找历史

[工具注册表](tool/registry.py) 在普通对话的工具说明中附带简短目录。下表中的 JSON
是模型调用[历史工具](tool/session_events.py)时使用的参数。这些工具只能查询当前会话，
规划模式（`/plan`）不启用工具。

| 需求 | 工具 | 参数示例 |
| --- | --- | --- |
| 查看当前会话的轮次和编号范围 | `list_session_events` | `{}` |
| 展开第 2 轮，查看事件类型和关联编号 | `list_session_events` | `{"turn":2}` |
| 查找同时包含“沙箱”和“配置”的内容 | `search_session_events` | `{"query":"沙箱 配置"}` |
| 按消息投影顺序读取整轮的可见问答、调用和结果 | `read_session_events` | `{"turn":2}` |
| 按事件编号读取指定正文 | `read_session_events` | `{"seqs":[2,6,9]}` |

关键词搜索按字面匹配，忽略大小写，无需向量数据库。整轮读取每页最多 24 个块，
正文合计最多 8192 个字符。若 `next_cursor` 非空，下一次保留轮号并把该值传给 `cursor`。
按编号读取每次最多 8 个编号，单条长文本可把上次返回的 `next_offset` 传给 `offset` 续读。

目录里的编号只用于定位。历史工具遵循消息投影的可见范围，原始工具参数、模型推理过程
和仅供审计的内容不会作为历史正文返回。历史结果只供查证，涉及修改时仍需核对当前文件
和本次授权。更多示例见[历史查询指南](data/user_guide.md#按需查找历史正文)。

### 并发读取

当模型在一条回复中连续请求多项独立读取时，[Agent 主循环](app/agent.py) 会把它们分组。
例如，读取 A 和 B、修改 A、再读取 A 和 C，前两次读取可以同时执行。等两项结果都记录后
才处理修改，修改结束后再同时读取 A 和 C。

| 操作 | 调度方式 |
| --- | --- |
| 本地 `read_file`、`list_files`、`grep` | 同组并发 |
| `web_search`、`web_fetch`、`get_async_task` | 同组并发 |
| `list_session_events`、`search_session_events`、`read_session_events` | 同组并发，共用该模型步骤开始时的会话快照 |
| 文件修改、审批、恢复核验、Skill 加载及其他未列入并发名单的前台操作 | 按顺序处理，前后读取分组 |
| 阿里云沙箱工作区读写 | 沿用同一工作区的互斥锁 |
| 后台计算和异步命令 | 沿用后台任务管理器，单独限制并发数 |

宿主先把同组的 `tool/call` 写入会话，再启动读取。结果按 `call_id` 配对，按发起顺序写入
`tool/result`，同组结果可能与调用记录不相邻。普通读取直接返回结果，无需轮询后台任务。
相同请求和可能触发防循环的调用会分批处理。

在终端输入 `/status` 可查看 `max_parallel_reads`。用 Python 创建 `CodingAgent` 时可传入
1 到 32 的整数，默认值为 4，设为 1 可让普通读取逐个执行。参见[并发读取示例](data/user_guide.md#并发读取示例)。

### 工具防循环

`CodingAgent` 默认使用 `max_tool_rounds=None`。[防循环检查](app/tool_loop.py) 按本轮
已提交的调用结果比较工具名、参数和返回内容，忽略调用 ID、参数键顺序和历史查询自身
引起的事件编号增长。后台任务在收到实际终态后计入，`accepted` 占位消息不计数。

| 同一轮中的调用 | Agent 的行为 |
| --- | --- |
| 相同工具和参数连续 3 次失败、被拒绝或以非零状态退出 | 保存第 3 次结果，停止本轮 |
| 相同工具和参数连续 3 次成功，内容相同 | 停止本轮 |
| 依次读取 A、B、A、B、A，两个文件内容均未变化 | 第 3 次读取 A 后停止 |
| 使用新游标翻页，或查询到新的任务进度 | 继续执行 |

停止时，同一批尚未执行的调用会标为 `not_started`。已执行的操作不会自动撤销，
队列中的下一条用户请求可以继续，计数从头开始。用 `/status` 可查看当前限制。
检查最多识别周期为 64 次调用的重复序列。若模型持续改变参数或返回内容，仍可能漏判。
需要固定预算时，可在创建 `CodingAgent` 时显式传入非负整数 `max_tool_rounds`，
额外限制每轮含工具调用的模型步骤数。

## 权限与执行后端

**权限模式决定哪些操作允许执行，执行后端决定代码在哪里运行。** 两者独立设置。

| 选项 | 默认值 | 作用 |
| --- | --- | --- |
| `--permission-mode` | `partial-control` | 普通项目操作按策略执行，敏感操作需要审批。`full-access` 放宽已支持操作的权限，并允许本地普通文件使用绝对路径。 |
| `--execution-backend` | 新会话读取配置，缺省为 `local` | `local` 在宿主执行受限工具；`aliyun-sandbox` 将工作区工具路由到云端。 |

`partial-control` 会实际修改允许访问的普通项目文件。`full-access` 也不会开放任意 shell，或绕过密钥、凭据、受保护路径及工具参数的硬性限制。远端多文件 `format_json` 保留 diff 审批。

执行后端与会话身份持久绑定。已有本地会话不能直接改为远端会话，需要新建；恢复远端会话时可以省略后端参数。远端不可用时，工作区工具不会自动改在宿主运行。

## 使用阿里云沙箱

本地使用无需配置云沙箱。远端使用前，需要准备阿里云 Agent Sandbox 接入信息、OSS Bucket 和限定目录权限的 RAM Role，并填写 `.env.example` 中的相关项：

- `E2B_API_KEY`、`E2B_API_URL`、`E2B_DOMAIN`，以及可选的 `E2B_TEMPLATE`。
- `ALIYUN_OSS_BUCKET`、`ALIYUN_OSS_ENDPOINT`、`ALIYUN_OSS_BUCKET_PATH`、`ALIYUN_OSS_ROLE_ARN`。
- `ALIYUN_OSS_MOUNT_DIR`、`ALIYUN_OSS_READ_ONLY` 等配置保留适合当前读写流程的值。

然后在 PowerShell 中启用并创建远端会话：

```powershell
$env:ALIYUN_SANDBOX_PROBE_ENABLED = "true"
.\agent.cmd --new-session cloud-task --execution-backend aliyun-sandbox --permission-mode partial-control
```

之后保持云配置有效，即可恢复同一会话：

```powershell
.\agent.cmd --resume cloud-task
```

沙箱按需创建，首次需要远端工作区的工具才分配实例。一个远端会话使用两个独立实例：执行实例运行项目代码，持久化实例通过宿主受控接口访问 OSS。模型调用、权限和审批仍在宿主处理；持久化恢复面向已提交文件，不保留任意进程或内存现场。

当前已提交版本的 `ALIYUN_SANDBOX_TIMEOUT_SECONDS` 默认值为 **300 秒**，是固定存活期限，工具运行不会自动延长它。退出时会尝试销毁实例，恢复时会清理该会话的残留。两个实例和 OSS 分别产生资源开销，超时设置不等于金额预算。

公网出口默认关闭，仅在任务确实需要时配置 `ALIYUN_SANDBOX_ALLOW_INTERNET_ACCESS=true`。权限示例见 [OSS 最小权限模板](config/aliyun-oss-persistence-minimal-policy.json)，云端验收步骤见 [生产金丝雀运行手册](docs/PRODUCTION_CANARY_RUNBOOK.md)。

## 常用配置

完整配置以 [.env.example](.env.example) 为准。

| 环境变量 | 默认值 / 说明 |
| --- | --- |
| `DEEPSEEK_API_KEY` | 必填；模型服务密钥。 |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com`；兼容服务的接口地址。 |
| `DEEPSEEK_MODEL` | `deepseek-v4-flash`；需与账号可用模型一致。 |
| `DEEPSEEK_TIMEOUT_SECONDS` | `180`；模型请求超时，范围 10–600 秒。 |
| `DEEPSEEK_MAX_RETRIES` | `2`；SDK 重试次数，范围 0–5。 |
| `AGENT_DEFAULT_EXECUTION_BACKEND` | `local`；只影响尚未建立后端绑定的新会话，显式 CLI 参数优先。 |
| `BRAVE_SEARCH_API_KEY` | 可选；使用 Brave 联网搜索时填写。 |
| `ALIYUN_SANDBOX_PROBE_ENABLED` | `false`；同时控制远端后端的显式启用。 |
| `ALIYUN_SANDBOX_TIMEOUT_SECONDS` | `300`；云实例存活期限，范围 30–3600 秒。 |

## 项目结构

```text
agnet-study/
├── app/                  # Agent 主循环、会话、权限、异步任务和沙箱运行时
├── tool/                 # 工具注册、文件操作、受限执行与联网工具
├── .agent/               # 工具权限策略
├── config/               # 云资源权限配置示例
├── skills/               # 按需加载的 Skill 说明和模板
├── tests/                # 离线回归与独立门控的真实云测试
├── docs/                 # 运维与验收文档
├── data/                 # 使用说明及本地运行数据
├── .env.example          # 配置模板
├── pyproject.toml        # Python 项目与命令行入口
└── AGENT_STATUS.md       # 项目进度、验证记录和已知限制
```

主要入口是 `app/main.py`，Agent 逻辑在 `app/agent.py`，工具注册位于 `tool/registry.py`。新增 Skill 的格式和加载规则见 [Skills 说明](skills/README.md)。

## 开发与验证

GitHub Actions 会在推送 `main`、`codex/**` 或向 `main` 提交 PR 时，在 Windows/Ubuntu
和 Python 3.11/3.13 上运行离线检查。全部通过后可下载该提交的源码包；推送与项目版本
一致的 `v*` 标签会在重新通过同一套检查后发布到 GitHub Releases。具体触发方式、
权限和发布步骤见 [CI/CD 说明](docs/CI_CD.md)。自动 CI 不调用真实模型或云沙箱。

在项目根目录使用虚拟环境运行离线回归。下面先关闭当前终端中可能遗留的 `RUN_*` 测试开关，避免误启用真实云测试：

```powershell
$env:PYTHONUTF8 = "1"
Get-ChildItem Env:RUN_* | ForEach-Object { Set-Item -LiteralPath ("Env:" + $_.Name) -Value "0" }
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
.\.venv\Scripts\python.exe -m compileall -q app tool tests
.\.venv\Scripts\python.exe -m pip check
```

真实云测试有独立开关，需要有效凭据并会创建收费资源；执行前按运行手册确认测试范围、清理和验证步骤。具体历史验证结果与尚未完成的工作见 [项目进度](AGENT_STATUS.md) 和 [云端验证报告](ALIYUN_CLOUD_VALIDATION_REPORT.md)。

统一状态查询有独立的真实模型测试，覆盖流式执行与完成、生成中主动停止，以及一次
固定的本地后台计算。它使用现有模型配置并产生模型请求费用，最多 5 次请求，不创建云沙箱；
默认离线回归会跳过这些用例。需要运行时在项目虚拟环境中执行：

```powershell
$env:PYTHONUTF8 = "1"
$env:RUN_AGENT_STATUS_LIVE_E2E = "1"
try {
    .\.venv\Scripts\python.exe -m unittest tests.test_agent_status_live_e2e -v
} finally {
    Remove-Item Env:RUN_AGENT_STATUS_LIVE_E2E -ErrorAction SilentlyContinue
}
```

## 常见问题

- **提示找不到虚拟环境**：先完成 `.venv` 创建和依赖安装；启动脚本不会自动安装依赖。
- **模型请求失败**：核对 API Key、接口地址、模型名和服务状态。
- **工具重复调用后停止**时，请核对最近的工具结果，补充缺少的信息或换一种查询方式。详见[工具防循环](#工具防循环)。
- **远端配置填写后仍在本地执行**：确认是新会话且指定了 `--execution-backend aliyun-sandbox`；已有会话保持原后端绑定。
- **工具被拒绝**：查看 `/permissions` 和当前操作的路径限制。密钥与凭据限制不能通过提升权限解除。
- **终端颜色或排版异常**：使用 `--plain`；若编码异常，可先设置 `$env:PYTHONUTF8="1"`。

欢迎通过 Issue 描述可复现的问题，或通过 Pull Request 提交改进。反馈时请提供启动参数、操作步骤与脱敏后的错误信息。
