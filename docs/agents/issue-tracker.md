# Issue 跟踪器：GitHub (Issue tracker: GitHub)

本仓库的 Issues 与规格说明（Specs）均作为 GitHub Issues 维护，所有操作统一使用 `gh` CLI。

## 操作规范 (Conventions)

- **创建 Issue**: `gh issue create --title "..." --body "..."`。多行正文建议使用 heredoc。
- **读取 Issue**: `gh issue view <number> --json number,title,body,labels,comments`。
- **列出 Issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'`，按需附加 `--label` 与 `--state` 过滤条件。
- **将 Issue 设为父 Issue 的子任务**: 使用 `gh issue create --parent <parent> ...`，或在创建后执行 `gh issue edit <parent> --add-sub-issue <child>`（`gh` 2.94+）。较旧版本 `gh` 可调用：`gh api --method POST repos/<owner>/<repo>/issues/<parent>/sub_issues -F sub_issue_id=<child-db-id>`（使用数据库数字 ID，获取方式见下方**阻塞依赖**）。若仓库未启用 sub-issues，则在子 Issue 正文顶部注明 `Part of #<parent>`。
- **阻塞依赖 (Blocking)**: 优先使用 GitHub **原生 Issue 依赖关系（native issue dependencies）** 作为界面可见的权威表示。通过 `gh issue create --blocked-by <n>,<n> ...` 或 `gh issue edit <child> --add-blocked-by <blocker>`（`gh` 2.94+）添加依赖边。较旧版本 `gh` 可调用：`gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`，其中 `<blocker-db-id>` 为阻塞项的数字**数据库 ID**（通过 `gh api repos/<owner>/<repo>/issues/<n> --jq .id` 获取，注意**不是** `#number` 或 `node_id`）。若依赖功能不可用，则退化为在子 Issue 正文顶部添加 `Blocked by: #<n>, #<n>`。当全部前置阻塞 Issue 关闭后，当前任务卡即解除阻塞。
- **统计未关闭阻塞项**: `gh api repos/<owner>/<repo>/issues/<n> --jq .issue_dependencies_summary.blocked_by`（仅统计未关闭阻塞项，为 `0` 表示可启动）。注意 `gh issue view <n> --json blockedBy` 会包含已关闭阻塞项，需配合过滤：`--jq '[.blockedBy.nodes[] | select(.state == "OPEN")] | length'`。
- **评论 Issue**: `gh issue comment <number> --body "..."`
- **添加 / 移除标签**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **关闭 Issue**: 先通过 `gh issue comment <number> --body "..."` 说明关闭原因，再执行 `gh issue close <number>`。注意对已关闭的 Issue 执行 `gh issue close --comment` 会忽略评论内容但仍返回退出码 0。

仓库归属由 `git remote -v` 自动推导，在克隆工作区中运行 `gh` 时会自动识别当前仓库。

仅允许向用户本人拥有的仓库提交 Issue。除非用户明确拥有 `mattpocock/skills`（技能来源仓库），否则严禁向其提交 Issue。在 Fork 仓库中 `gh` 可能默认指向上游父仓库，因此每次会话首次执行 `gh issue create` 前，务必先通过 `gh repo view --json nameWithOwner` 校验目标仓库，若非用户所属仓库须先向用户确认。

## 将 Pull Requests 作为分诊入口 (Pull requests as a triage surface)

**PRs as a request surface: no.** _（若本仓库将外部 PR 视为特性需求入口，可将其设为 `yes`；`/triage` 技能会读取该标记。）_

当设为 `yes` 时，PR 将采用与 Issue 相同的标签与状态流转，并使用对应的 `gh pr` 命令：

- **读取 PR**: 先运行 `gh pr view <number>`，再运行 `gh pr view <number> --comments`（非 TTY 环境下 `--comments` 仅输出评论而不包含正文），查看代码变更使用 `gh pr diff <number>`。
- **列出待分诊外部 PR**: `gh api --paginate 'repos/{owner}/{repo}/pulls?state=open' --jq '.[] | select(.author_association | IN("OWNER","MEMBER","COLLABORATOR") | not) | {number, title, author: .user.login, author_association, labels: [.labels[].name]}'`。
- **评论 / 标签 / 关闭**: `gh pr comment`、`gh pr edit --add-label`/`--remove-label`、`gh pr close`。

GitHub 的 Issues 与 PR 共享同一编号空间，因此孤立编号 `#42` 可能是其中任意一种：优先使用 `gh pr view 42` 解析，失败时回退至 `gh issue view 42`。

## 当技能提示 "publish to the issue tracker" 时

创建一个新的 GitHub Issue。

## 当技能提示 "fetch the relevant ticket" 时

按上述**读取 Issue** 规范拉取对应 Issue 详情。

## 探路与规划操作 (Wayfinding operations)

供 `/wayfinder` 技能使用。**Map（全景图）** 为单个主 Issue，各拆解任务卡（tickets）作为其**子 Issue（child）** 挂载。

- **Map（主图）**: 带有 `wayfinder:map` 标签的单一 Issue，正文维护 Notes / Decisions-so-far / Fog。通过 `gh issue create --label wayfinder:map` 创建。
- **Child ticket（子任务卡）**: 按上述**将 Issue 设为父 Issue 的子任务**规范关联到主图 Issue。若未启用 sub-issues，则在主图正文任务列表中添加该子任务，并在子任务正文顶部注明 `Part of #<map>`。标签格式为 `wayfinder:<type>`（`research`/`prototype`/`grilling`/`task`）。认领后将任务指派给推进的开发者。
- **Blocking（阻塞依赖）**: 遵循上述操作规范中的**阻塞依赖**约定。
- **Frontier query（前沿任务查询）**: 列出主图下所有 `open` 状态的子任务（`gh issue list --state open`，范围限定在主图的 sub-issues / 任务列表内），排除仍存在未关闭阻塞项（见**统计未关闭阻塞项**或 `Blocked by` 行中仍未关闭的 Issue）以及已有指派人（assignee）的任务；按主图中的先后顺序取第一个。
- **Claim（认领）**: 执行 `gh issue edit <n> --add-assignee @me` —— 作为该会话的首次写入动作。
- **Resolve（结项）**: 执行 `gh issue comment <n> --body "<answer>"`，随后运行 `gh issue close <n>`，再将结论摘要与链接追加到主图的 Decisions-so-far 章节。
