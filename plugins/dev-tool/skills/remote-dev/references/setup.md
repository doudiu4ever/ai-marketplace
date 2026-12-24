# 开发机安装

开发机需要 Linux amd64 或 arm64 和 Python 3.9+。在 dev-tool 插件目录运行 `python3 -I scripts/remote_dev.py check`。该命令检查程序版本以及 Hub 是否可连接且版本匹配。只有明确授权后才安装、启动服务或登记设备。

## 选定程序和 Hub

已有 0.8.0 程序时，设置 REMOTE_DEV_BIN 为其绝对路径。已有托管安装可在 ~/.local/share/remote-dev/current/amd64/remote-dev 查找，ARM64 改用 arm64。也可核实 PATH 中的程序。Hub 需要完整的双架构发布目录。

新安装选择一条命令，记下输出的程序绝对路径。下载使用对应版本的 GitHub Release。未发布时使用经确认的本地包，包旁需有同名追加 .sha256 的校验文件。安装器校验包与双架构程序，切换 current，保留旧目录及 Hub 数据。升级先核对 Hub 与 Worker，避免中断活跃任务。

```bash
python3 -I scripts/remote_dev.py install --download
# 或离线安装
python3 -I scripts/remote_dev.py install --archive /absolute/remote-dev-v0.8.0-linux.tar.gz
```

在每个管理终端和启动客户端的环境设置相同变量，按实际路径替换。REMOTE_DEV_BIN 优先于托管安装和 PATH。Hub 默认目录是 ~/.remote-dev-hub。不要在不同终端混用版本或目录。

```bash
export REMOTE_DEV_BIN=/absolute/path/to/remote-dev
export REMOTE_DEV_DIR="$HOME/.remote-dev-hub"
"$REMOTE_DEV_BIN" version
# 仅首次创建新目录
"$REMOTE_DEV_BIN" init --dir "$REMOTE_DEV_DIR"
# 前台启动，仅 SSH。已有 Hub 时不要重复启动
"$REMOTE_DEV_BIN" hub --dir "$REMOTE_DEV_DIR" --listen off
```

## 登记与授权

另开已设置上述变量的开发机终端，按实际授权替换设备名、SSH 别名和目录。管理员核对主机指纹，使用已有的非交互 SSH 配置。不要在对话中收集密码、自动确认指纹或输出邀请内容。

```bash
# 新 SSH 设备，登记后自动打开首次会话，默认只读
"$REMOTE_DEV_BIN" device add --host build --ssh build-box --root api=/srv/api
# 查看设备和会话
"$REMOTE_DEV_BIN" device list
"$REMOTE_DEV_BIN" session list
# 仅在设备已登记且会话已关闭时使用，例如 Hub 重启后
"$REMOTE_DEV_BIN" session open --host build --root api=/srv/api
```

仅在相应授权下为 device add 或 session open 追加 --writable 或 --exec。切换权限前核对现有任务及关闭会话的影响。反向接入需管理员改用可达的监听地址、创建邀请、在目标机登记并启动 Worker、打开会话。详见配套 remote-dev README 的“内网反向接入”。

确认 check 通过后重新加载 MCP。依次用 list_hosts、list_roots、open_workspace 核对主机、项目和权限。没有在线会话时先查设备与会话状态，禁止改用本地项目。
