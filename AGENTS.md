<!-- Specification: mcp-server-api-client-agents v1.0.0 (python-mcp) | Updated: 2026-12-03 -->
# Python (MCP SDK v2 + httpx) 协作规范与 AI Agent 行为准则

本规范基于 `oss-template` 全局通用协作基准与 Python 特化基线，针对 **Python 3.11+ + MCP SDK v2 (`MCPServer`) + `httpx` + Pydantic v2** 技术栈进行了 MCP Server 工程化特化，并叠加 **复杂任务三级推进范式** 与 **文档工程测试保真准则**。AI Agent 在本仓库开展研发与协作时，须严格遵守全篇约定。

---

## 1. 交互与交付规范 (Interaction & Delivery)

- **语言与表达规范 (Language & Localization)**：
  - 需求沟通、技术方案、代码文档注释、工单任务卡片及评审汇报统一使用清晰地道的中文字符；
  - 系统命令、源码标识符（变量名、函数名、类型名）、专有名词、第三方依赖库名称与报错原始堆栈一律保持原始英文，严禁生硬机翻。
- **文件优先交付 (File-First Delivery)**：
  - **落盘门槛**：结构化交付物（架构设计方案、技术调研、API 接口契约、数据结构定义等）及超过 50 行的新建源码，一律优先直接写入项目对应路径的文件中，严禁在交互会话中倾泻长文本；
  - **即时交互豁免**：原理机制解答、排错推演过程等上下文即时交互内容直接在会话中展开；若用户显式要求“在聊天框展示/无需落盘”，则遵循即时指令。
- **会话反馈与链接呈现 (Session Feedback & Links)**：
  - **微片段限额**：会话向用户汇报时仅提炼核心结论与提纲；新建源码仅展示对外导出的核心公共接口摘要（≤ 15 行）；局部修改仅展示核心变更锚点（≤ 15 行），严禁在交互界面刷屏输出大段未裁剪代码；
  - **会话直达链接**：会话向用户汇报文件变更时统一提供 `[文件相对路径/基名](file:///绝对路径)` 点击直达链接；Windows 路径**必须将反斜杠 `\` 转换为正斜杠 `/`**，严禁在会话中暴露裸露的长路径；
  - **交付正文零绝对路径**：严禁将 `file:///` 或包含本地盘符（如 `C:/`、`D:/`）的绝对路径写入任何 Markdown 交付物正文；文档间互链 100% 采用相对路径（`./`、`../`），外部信源采用标准 HTTPS URL。
- **本地验证闭环与测试防作弊 (Pre-delivery Verification & Test Integrity)**：
  - **严禁未经验证宣称完成**：代码新增或修改完成后，必须在本地终端以无头非交互模式运行项目的标准检查命令（`uv run ruff check .`、`uv run ruff format --check .`、`uv run pytest`），验证 100% 成功通过后方可进入交付汇报；
  - **缺陷闭环不甩锅**：若编译报错或测试断言失败，排查与修复是当前任务不可分割的一部分，严禁将未解决的错误直接抛还给用户；
  - **严禁弱化存量测试**：除非当前任务明确声明为既有业务契约的破坏性重构，**严禁为了迎合新代码而私自删除、弱化、注释或断言降级既有存量单元测试**；
  - **真实断言有效性**：新增测试必须覆盖关键业务边界与异常分支，必须包含严谨明确的结果断言，严禁编写无实质断言、纯空跑或滥用全 Mock 糊弄覆盖率的假测试。
- **跨平台一致性与编码标准 (Cross-Platform & Encoding Standards)**：
  - **代码内零硬编码操作系统分隔符**：源码、配置文件与脚本中处理文件路径，一律使用 `pathlib.Path` 或标准正斜杠 `/`，严禁硬编码宿主机反斜杠 `\`；
  - **文本编码与换行符**：新建源码、配置文件、脚本与文档一律采用 UTF-8 编码（无 BOM），换行符统一使用 Unix LF，防止破坏 Linux CI 与容器运行环境。
- **最小影响面原则 (Minimal Blast Radius)**：
  - 代码改动必须严格聚焦于当前指令与目标缺陷；
  - **严禁对无关源码进行大面积重新格式化、缩进重排或无意义的字符变动**，确保版本控制 Diff 干净、清晰、高可读。
- **幂等性与可重入保证 (Idempotency Invariant)**：
  - AI Agent 编写的任何自动化脚本、环境配置逻辑或批量数据流转操作，**必须具备天然的幂等性**。

---

## 2. 代码与文档注释规范 (Code & Comments)

- **顶层架构与文件注释 (Module & File Doc Comments)**：
  - **单一职责陈述**：新建源文件必须包含遵循 Python Docstring 标准的模块顶层文档注释，首段直接清晰陈述该模块的核心职责与架构意图（严禁添加 `职责说明：`、`功能：` 等冗余前缀）；
  - **既有注释保护**：修改存量文件时严格保留原作者与既有注释，仅在受影响处同步维护。
- **公共契约与行为注释 (Public API Contracts)**：
  - **核心边界说明**：所有对外导出的公共接口、MCP Tool 函数、核心领域服务方法及关键数据结构字段，必须编写清晰的 Google 风格 Docstring（`Args:`、`Returns:`、`Raises:`）；
  - **信息增量**：重点说明调用前置条件、业务边界约束、入参空值行为、返回值语义以及可能触发的错误/失败场景；自解释的私有小函数免除冗余注释。
- **主干流程与编排注释 (Flow & Steps)**：
  - **关键动作编排**：仅在包含 2 个及以上关键动作 (≥ 2) 的复杂业务流程编排中，采用提纲化步骤标注（如 `# 1. ...`、`# 2. ...`）；**严禁出现仅有单个孤立步骤号的伪步骤**；
  - **提炼自解释单元**：简单流转或透传逻辑无需步骤标注；复杂逻辑应优先提炼为命名清晰的私有辅助函数。
- **清洁代码红线 (Clean Code)**：
  - **命名即文档**：优先通过严谨自解释的命名与常量/枚举表达语义，**严禁使用注释为硬编码或魔法值打补丁**；
  - **意图与防御性说明**：行内注释聚焦说明“为什么这么做”与防御性决策（如超时限制、流式缓冲与零脱敏边界）；修改代码时同步修正或清理失效注释；
  - **待办闭环**：严禁随手留空；外部依赖未就绪确需留待办时，统一规范为 `# TODO(Ateng): <原因与后续动作>`。

---

## 3. 代码质量与工程健壮性 (Code Quality & Robustness)

- **空安全与前置防御契约 (Null-Safety & Nil Defense)**：
  - **容器查询零空引用**：凡查询或返回一组数据的接口（列表、集合、字典），无匹配数据时**统一返回对应类型的空容器（如 `[]`、`{}`），严禁返回 `None`**；
  - **可空标量前置防卫**：任何可能为 `None` 的单一对象引用，在解引用前**必须立即通过前置卫语句显式拦截或判空**。
- **并发安全与无状态设计 (Concurrency & Statelessness)**：
  - **服务保持无状态**：MCP Tool 注册处理器与公共服务不得将单次请求的临时凭据或响应挂在可变全局单例上；
  - **共享可变状态受管与同步**：并发访问内存环境配置或连接池时，必须使用线程/协程安全原语（如 `asyncio.Lock`）并明确生命周期归属。
- **错误与异常处理闭环 (Error & Exception Invariants)**：
  - **零静默吞没**：严禁出现空的 `except Exception: pass` 或吞没异常；所有错误分支必须有明确的降级补偿或语义化向上传递；
  - **杜绝日志风暴**：遵循“要么本地降级并受管记录，要么转化为上层可理解的错误抛出/返回”原则；严禁在同一异常处理分支中既打印全量堆栈又原样向上抛出；
  - **受管日志门面**：**严禁在生产源码中使用 `print()`**；在 MCP `stdio` 模式下 `stdout` 专用于 JSON-RPC 通信，全部日志必须经由绑定至 `sys.stderr` 的标准 `logging` 记录器输出。
- **边界解耦与单一职责 (Architectural Decoupling)**：
  - **薄接入层**：MCP Tool 定义仅负责参数接收、契约转换与服务调度，严禁在 Tool 胶水函数中堆积复杂协议解析或长流程网络重试；
  - **杜绝巨石文件**：单个源文件保持高内聚与单一关注点；复杂能力按领域拆分为独立模块。
- **性能底线与资源安全 (Performance & Resource Safety)**：
  - **网络请求显式超时**：所有外部 HTTP/HTTPS/GraphQL 请求必须显式设置连接与读取超时（如 `httpx.Timeout`），严禁无超时裸调；
  - **资源可靠释放**：`httpx.AsyncClient`、文件句柄与会话上下文必须通过 `async with`、上下文管理器或服务生命周期钩子可靠关闭；
  - **依赖克制与锁文件卫生**：严禁未经确认私自引入外部第三方依赖；调整依赖后必须同步更新 `uv.lock`。

---

## 4. Git 提交与版本管理 (Git Conventions)

- **显式两级授权 (Explicit Triggers)**：
  - **本地提交**：仅当用户明确发出“提交/commit/保存变更”指令时方可触发，代码改动默认停留在本地工作区供审阅；
  - **远程推送**：仅当用户明确发出“推送/push/发布到远端”指令时方可操作。
- **精准路径暂存 (Safe Path Staging)**：
  - 暂存代码必须显式指定目标文件路径（`git add <file-path>`）；**严禁使用 `git add .` 或 `-A` 等通配符全量暂存**。
- **规范化提交 (Conventional Commits)**：
  - **格式约束**：统一遵循 Conventional Commits：`<type>(<scope>): <清晰中文描述>`；
  - **多项改动清单**：单次提交包含多个独立模块或功能点时，在提交正文中分行逐项清晰罗列；
  - **工单闭环标准**：使用符合 RFC 5147 规范的 Git Trailer 关联或闭环工单（如 `Closes #12`、`Refs #14`）；
  - **提交门面优先**：优先通过 [scripts/commit.sh](./scripts/commit.sh) 进行演练（`-n`）与提交，本地提交受 [`.githooks/commit-msg`](./.githooks/commit-msg) 守门。

---

## 5. 工具链执行策略与安全防护 (Toolchain Strategy & Safeguards)

- **环境优先序 (Environment Precedence)**：工具链优先使用仓库配置的 `uv`（`uv run`、`uv sync`、`uv build`），严禁猜测非标准路径命令。
- **非交互与无阻塞执行 (Non-Interactive & Headless First)**：命令行任务必须使用无头非交互参数，严禁执行挂起等待 `stdin` 或交互编辑器的命令。
- **破坏性操作熔断红线 (Destructive Action Circuit Breaker)**：严禁未经用户显式二次确认执行不可逆破坏性命令（如 `git reset --hard`、`git clean -f`、`git push --force`、递归物理删除非临时目录等）。

---

## 6. 信息安全与机密脱敏红线 (Zero-Secret Invariant)

- **零明文不变量 (Zero-Secret Invariant)**：源码、配置、文档、脚本及测试中一律使用大写语义占位符（如 `YOUR_API_TOKEN`、`user@example.com`）或环境变量（如 `${API_KEY}`），严禁硬编码任何真实密钥、Token、Cookie 或隐私信息。
- **服务端日志与工程资产脱敏防线**：记录服务端 `stderr` 运行诊断日志时，必须对敏感字段（如 `--auth-token`、调试日志中的认证头）进行掩码脱敏；面向 API 联调的 MCP 工具请求/响应返回值遵循 [ADR-0001](./docs/adr/0001-transparent-unredacted-echo.md) 保持 100% 原样透明回显，不做环境变量替换或字段掩码。
- **测试夹具语义化桩豁免**：单测仅允许使用明显无价值的语义化桩数据（如 `test-token`、`https://example.invalid` 或本地 `127.0.0.1` 回环测试桩）。

---

## 7. AI 交付前自检清单 (Pre-flight Self-Check Checklist)

在正式向用户宣告交付或提交前，AI Agent 必须在心智中核对以下卡点：

- [ ] **两级授权与精准暂存**：变更是否在授权范围？暂存是否显式指定文件路径且未使用 `git add .` / `-A`？
- [ ] **本地验证真实闭环**：是否已实际运行 `uv run ruff check .`、`uv run ruff format --check .` 与 `uv run pytest` 且全部通过？
- [ ] **测试真实有效性**：是否 100% 保留且未弱化存量单测？新增测试是否包含有约束力的真实断言？
- [ ] **Stdio 通道纯净度**：源码中是否彻底杜绝了向 `stdout` 打印调试信息（`print`），全部日志均受控输出到 `stderr`？
- [ ] **空安全与超时边界**：容器查询无匹配时是否均返回空容器？外部 HTTP 请求是否均配置显式超时并正确关闭客户端？
- [ ] **机密脱敏 100%**：代码、`stderr` 日志、示例与测试中是否零真实凭据（工具调试输出遵循 ADR-0001 透明回显）？
- [ ] **Python 现代类型规范**：是否全量采用 `X | None` 与原生容器类型（`list`/`dict`）？是否杜绝了可变默认参数？
- [ ] **Python Pydantic v2 范式**：是否 100% 遵循 `model_config`、`@field_validator`、`.model_dump()` 与 `Field(...)`？
- [ ] **Python 异步非阻塞**：`async def` 中是否绝无 `time.sleep`、`requests` 等同步阻塞调用？
- [ ] **文档与代码同源**：新增对外能力是否已在文档同步映照且所有示例均可直接溯源至通过的测试用例？

---

## 8. Python (MCP SDK v2 + httpx + Python 3.11+) 特化工程规约

### 8.1 现代 Python 3.11+ 类型标注与防御
- **原生联合与容器类型**：
  - 联合类型统一使用 `X | None` 与 `X | Y`；**严禁使用已过时的 `typing.Optional` 与 `typing.Union`**；
  - 容器类型直接使用内置原生泛型（`list[str]`、`dict[str, Any]`、`set[int]`、`tuple[str, ...]`）；**严禁使用 `typing.List`、`typing.Dict`、`typing.Set`**。
- **可变默认参数陷阱 (Mutable Default Argument Trap)**：
  - **函数形参严禁使用任何可变对象作为默认值**（如 `headers: dict = {}` 或 `tags: list = []`），统一以 `None` 占位并在函数体内做显式兜底初始化。

### 8.2 Pydantic v2 强契约校验模型
- **契约模型继承**：所有 MCP 工具复杂入参、结构化响应视图与运行时配置模型必须继承自 `pydantic.BaseModel`；
- **严格遵循 Pydantic v2 语法标准**：
  - 使用 `model_config = ConfigDict(...)`，**严禁使用 Pydantic v1 内部 `class Config:`**；
  - 使用 `@field_validator` 与 `@model_validator`，**严禁使用 `@validator` 与 `@root_validator`**；
  - 使用 `.model_dump()` 与 `.model_dump_json()`，**严禁使用 `.dict()` 与 `.json()`**；
  - 字段声明必须使用 `Field(..., description="...")` 明确语义与边界约束，便于 `MCPServer` 生成高质量 JSON Schema。

### 8.3 异步事件循环与 HTTP 非阻塞防线
- **严禁在 `async def` 中运行同步阻塞 I/O**：严禁调用 `time.sleep()`、`requests.*` 或 `urllib.request`；网络请求统一使用 `httpx.AsyncClient`（显式配置 `timeout` 与 `follow_redirects` 策略），延迟使用 `asyncio.sleep()`；
- **不可避免的同步操作隔离**：如解析大型文档或 CPU 密集型计算，必要时通过 `asyncio.to_thread(...)` 或 `anyio.to_thread.run_sync(...)` 移交工作线程池。

### 8.4 MCP Server 分层解耦与传输纯净度
- **推荐分层结构**：
  - `server.py` / `tools/`：`MCPServer` 实例与工具注册层（薄接入层，负责 Schema 对齐、参数转换与异常包装）；
  - `core/` / `engine/`：HTTP/GraphQL 执行引擎、`ApiSession` 会话注册表、`SseSubscription`/`WsConnection` 异步缓冲池、响应分流与轻量 JSONPath 提取器；
  - `schemas/`：基于 Pydantic v2 的入参/出参 DTO 与配置模型；
  - `config.py`、`doctor.py`、`errors.py` & `__main__.py`：CLI 入口、环境自检、`ToolError` 错误映射、`stderr` 受管日志与传输模式调度（`stdio` / `sse` / `streamable-http`）。
- **Stdio 通道不变量**：在 `stdio` 传输模式下，`sys.stdout` 专供 MCP JSON-RPC 帧使用，任何诊断日志或告警信息必须输出至 `sys.stderr`。

### 8.5 统一异常处理与防御性边界
- 定义清晰的领域异常体系（如 `ApiClientError` 及其子类），携带可机器识别的错误码与中文可读诊断提示，并在 MCP 工具边界统一转换为 `ToolError`；
- 工具返回或异常转换时不得向外透传原始内部堆栈或服务端自身敏感配置（如 `--auth-token`），目标接口请求与响应值遵循 ADR-0001 保持原样透明回显；
- 若支持响应体返回给 LLM，必须默认施加合理的体积截断（Max Body Bytes）与二进制内容保护，防止超长响应撑爆上下文窗口。

### 8.6 代差排斥清单 (Forbidden Legacy APIs)
- ❌ **严禁使用 Pydantic v1 语法**（`class Config:`、`@validator`、`@root_validator`、`.dict()`、`.json()`）；
- ❌ **严禁在 `async def` 工具或协程中调用 `time.sleep()` 或 `requests`**；
- ❌ **严禁在生产源码中使用 `print()` 向 `stdout` 输出内容**；
- ❌ **严禁使用 `typing.Optional`、`typing.Union`、`typing.List`、`typing.Dict`**；
- ❌ **严禁在函数定义中使用可变默认参数**。

---

## 9. 复杂任务推进范式：总纲蓝图 ➔ Spec 契约 ➔ Ticket 切片

为防止面对大型系统工程或跨模块重构时盲目动工，本仓库针对**重型系统级任务**强制执行三级演进流水线：

### 9.1 触发门槛
- **强制触发场景**：全新核心引擎或子系统构建、影响 ≥ 2 个模块的公共契约重构、协议栈替换、用户明确要求“系统设计/架构蓝图”。
- **排除场景**：单一 Bug 修复、局部工具小改进、常规文档维护直接敏捷推进，严禁过度工程化。

### 9.2 三阶段流水线与双重人类门禁
1. **阶段 1 — 总纲蓝图 (Blueprint)**：落盘 `docs/blueprints/<system-name>.md`，包含系统目标、Mermaid 架构拓扑、领域划分与 Spec 演进路线图；产出后触发 **🚨 门禁 1（人类审批蓝图）**，未经确认严禁进入 Spec 或编码。
2. **阶段 2 — 规格说明 (Spec)**：按模块落盘 `docs/specs/<module-name>.md`，明确对外契约、Mermaid 时序/状态机、异常防御策略、测试策略与原子 Ticket 拆解；产出后触发 **🚨 门禁 2（人类确认 Spec）**，获得批准后方可启动切片编码。
3. **阶段 3 — 工单切片落地 (Ticket Execution)**：每个 Ticket 严格遵循“**先行测试 ➔ 功能编码 ➔ 文档映照 ➔ 本地验证**”四部曲闭环推进。

---

## 10. 文档工程与测试保真准则 (Tested Documentation & Feature Coverage)

- **零未文档化功能红线**：所有对外公开 MCP Tools、CLI 参数、环境变量与错误码必须在文档中有清晰映照，未文档化即视为未完成。
- **测试先行提炼生产用例**：
  1. 文档中的可运行代码示例、请求负载与 CLI 命令必须源自已实际运行通过的测试或本地验证；
  2. 主动剥离 `assert` 与测试环境 Mock 桩，转化为地道可复用的生产用法；
  3. 严禁虚构尚未实现的参数、工具名或预期输出；推荐在文档代码块上方标注 `<!-- Tested-By: tests/... -->` 溯源标记。
- **三板斧交付标准**：每个对外特性文档需完整包含 **场景痛点**、**最小可运行用例** 与 **真实预期输出**。

---

## Agent skills

### Issue tracker

本仓库使用 GitHub Issues（通过 `gh` CLI）跟踪需求、缺陷与规格说明。详见 `docs/agents/issue-tracker.md`。

### Triage labels

使用默认的 5 个标准分诊角色标签（`needs-triage`、`needs-info`、`ready-for-agent`、`ready-for-human`、`wontfix`）。详见 `docs/agents/triage-labels.md`。

### Domain docs

采用单上下文（single-context）布局：根目录下维护单一 `CONTEXT.md` 与 `docs/adr/` 架构决策记录。详见 `docs/agents/domain.md`。
