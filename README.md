# AI Marketplace

个人常用 skill 集合，支持 Claude Code、Codex 和 Antigravity (agy) 插件安装。

## 安装

通过 Git 仓库安装，无需提前克隆。在终端执行对应命令，安装后开启新会话。

### Claude Code

```bash
claude plugin marketplace add https://github.com/doudiu4ever/ai-marketplace.git
claude plugin install dev-tool@ai-marketplace
```

### Codex

```bash
codex plugin marketplace add https://github.com/doudiu4ever/ai-marketplace.git
codex plugin add dev-tool@ai-marketplace
```

### Antigravity (agy)

Antigravity 支持直接从 GitHub 仓库安装插件，无需单独注册 marketplace：

```bash
# 安装仓库内的全部插件（自动扫描 plugins/ 目录）
agy plugin install https://github.com/doudiu4ever/ai-marketplace

# 或仅安装单个插件
agy plugin install https://github.com/doudiu4ever/ai-marketplace/tree/main/plugins/dev-tool
```

安装到 `~/.gemini/config/plugins/`，在 Antigravity CLI 和 App 之间自动同步。

## 更新

已按上述方式安装后，在终端刷新或重新安装插件。

### Claude Code

```bash
claude plugin marketplace update ai-marketplace
claude plugin update dev-tool@ai-marketplace
```

更新后重启 Claude Code。

### Codex

```bash
codex plugin marketplace upgrade ai-marketplace
codex plugin add dev-tool@ai-marketplace
```

`upgrade` 刷新 marketplace 的 Git 快照，再用 `add` 安装其中的新版插件。更新后开启新会话。

### Antigravity (agy)

重新执行安装命令即可覆盖为最新版本：

```bash
# 更新仓库内的全部插件
agy plugin install https://github.com/doudiu4ever/ai-marketplace

# 或仅更新单个插件
agy plugin install https://github.com/doudiu4ever/ai-marketplace/tree/main/plugins/dev-tool
```

更新后开启新会话。

## 组件

### dev-tool

开发流程与协作文档工具，包含以下 skill：

- **requirements-to-review** 先只读调查项目和实际使用场景。已有约定直接沿用，能查明的事实自行核实，只逐条询问会改变方案或验收的实质取舍。复述计划后，等你明确同意开始才记录项目约定与本次决定并实现。逐步模式每项审核通过后暂停，全量模式全部实现后统一审核。每轮独立审核全部未提交变更，展示裁定摘要后再修复或补验。每 10 轮[全量复盘](plugins/dev-tool/skills/requirements-to-review/references/review-retrospective.md)，同类问题因相同原因复发或修复引入回归时提前复盘。即使本轮建议全部忽略，也继续复审，直到独立审核明确无问题且必要验证通过。
- **multi-agent-docs**：规范多个 AI agent 协作时的文档组织，保持入口文档同步、共享文档中立，避免工具专属规则混入通用说明。来自 [multi-agent-docs](https://github.com/doudiu4ever/multi-agent-docs)。

安装后可直接要求“使用 requirements-to-review 流程”或“使用 multi-agent-docs 整理文档”。Claude Code 和 Antigravity (agy) 也可输入 `/dev-tool:requirements-to-review` 或 `/dev-tool:multi-agent-docs`。

`requirements-to-review` 会先确认执行模式，再确认审核方式，已指定的选择直接沿用。可平级选择显式提供需求上下文的独立审核，或直接审核工作区未提交变更。Claude Code 可使用只读 reviewer，Codex 可使用 `codex review --uncommitted` 或 `codex review -`，Antigravity (agy) 可使用独立只读子代理、支持此类委派的已安装 skill、本机可用的外部审核工具或手动审核。

### dev-tool 中的远程开发

安装 dev-tool 后可说“使用 remote-dev 打开 build 主机的 api 项目”。同一对话继续使用选定的远端项目，明确切换或返回本地。可组合 requirements-to-review 完成开发与审核。三端共用 [remote-dev Skill](plugins/dev-tool/skills/remote-dev/SKILL.md)，开发机需要 Linux amd64 或 arm64 及 Python 3.9+。目标机使用配套 Worker，Git 操作需要目标机 Git 和 exec 会话。同一设备支持多个对话独立授权，权限可在对话内调整。未安装时可查询状态和建立对话绑定，只有明确同意后才下载、启动服务或授权。

在 dev-tool 插件目录使用已有程序、授权下载或安装离线包。选择一种安装方式，已有 REMOTE_DEV_BIN 优先。

```bash
# 指定已有程序
export REMOTE_DEV_BIN=/opt/remote-dev/bin/amd64/remote-dev
export REMOTE_DEV_DIR="$HOME/.remote-dev-hub"
python3 scripts/remote_dev.py check

# 或从已发布的 GitHub Release 安装
python3 scripts/remote_dev.py install --download

# 或准备同目录的 .sha256 校验文件并离线安装
python3 scripts/remote_dev.py install --archive /opt/packages/remote-dev-v0.9.0-linux.tar.gz
```

未发布版本使用本地包。托管安装的双架构文件位于 `~/.local/share/remote-dev/current`。按[安装说明](plugins/dev-tool/skills/remote-dev/references/setup.md)初始化 Hub，在原对话复查连接。Codex 与 Claude Code 使用 .mcp.json，分别从本市场安装路径和 CLAUDE_PLUGIN_ROOT 启动。Antigravity 使用 mcp_config.json。开发源码是 tools/remote-dev 子模块，插件运行时无需初始化子模块。
