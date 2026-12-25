# 安装与恢复

在开发机上的 dev-tool 插件目录操作。支持 Linux amd64、arm64 及 Python 3.9+。配套 CLI、Hub、Worker 为 0.9.0。先查实际环境和已有授权，向用户说明需要变更的目录、程序、服务和权限。未获相应同意前只检查。默认不下载、不启动、不登录其他设备。

## 首次使用

1. 在原对话用 remote_dev_setup 建立或复查绑定。记住 conversation 和公开 binding 的不同用途。即使尚未安装，也能看到开发工具，实际可用性要核实 ready 和设备授权。
2. 在插件目录运行 `python3 -I scripts/remote_dev.py plan`。优先复用 REMOTE_DEV_BIN 指定的绝对路径，其次使用 ~/.local/share/remote-dev/current 下的对应架构，最后检查 PATH。计划若报告选中程序不可用，先核对路径。会话或设备为 null 表示相应清单未知。停服后要核对上次在线计划。运行中无法查询时须用原版 CLI 复核。不能假定没有任务或设备。已有程序先用 `python3 -I scripts/remote_dev.py check` 验证实际选择、运行中的 Hub 及握手。
3. 缺少程序时让用户选择已有完整发布目录、授权下载或可信离线包。未发布时用本地 tar.gz 及同名追加 .sha256 的文件。获准初始化并启动时选择下面一条。plan 的 saved_listener 是上次保存的监听，listener 是运行中服务的实际监听。保存过非 off 的监听时必须明确选择 --listen off 或经批准的地址。同一用户的托管版本在多个 Hub 目录间共享。切换前核对全部使用该安装的 Hub、会话和任务，逐一获准后停服。其他 Hub 仍在使用时不要绕过锁或强制关闭。plan 中 legacy_stop_confirmation_required 为 true 时，旧安装没有可核对的共享锁。只有用户确认所有使用旧安装的 Hub 已停止后，才能在 install 或 activate 时加 --confirm-legacy-stopped。activate 只管理托管安装，先校验再切换 current，保留旧目录。只安装文件时不传 --confirm 和 --mode。离线执行 `python3 -I scripts/remote_dev.py install --archive /opt/packages/remote-dev-v0.9.0-linux.tar.gz`。发布且获准下载后可执行 `python3 -I scripts/remote_dev.py install --download`。

```bash
python3 -I scripts/remote_dev.py activate --confirm --mode background --archive /opt/packages/remote-dev-v0.9.0-linux.tar.gz
python3 -I scripts/remote_dev.py activate --confirm --mode background --download
```

4. 管理命令在开发机终端运行。示例使用手工安装的 amd64 完整发布目录，按实际架构和目录调整。下例中的路径替换为已核实的程序和私有目录，匹配客户端环境。已启动时跳过 init 和 start。若宿主不支持修改已启动进程的环境，需用正确的环境重新连接 MCP。默认托管目录在同一进程内可直接复查。

```bash
export REMOTE_DEV_BIN=/opt/remote-dev/amd64/remote-dev
export REMOTE_DEV_DIR="$HOME/.remote-dev-hub"
"$REMOTE_DEV_BIN" version
# 仅首次创建新目录
"$REMOTE_DEV_BIN" init --dir "$REMOTE_DEV_DIR"
"$REMOTE_DEV_BIN" start --mode background --listen off --bin-dir /opt/remote-dev
"$REMOTE_DEV_BIN" status
"$REMOTE_DEV_BIN" doctor
```

start、restart 和插件 activate 省略 --ssh-config 会沿用保存的自定义配置。activate 会固定开始时的 SSH 配置路径或默认选择。若文件已移走或需要恢复 SSH 别名的默认配置，核对目标并获准后追加 --reset-ssh-config。两个选项互斥，不能传空路径。恢复默认配置可能改变别名对应的主机，重新核对连接和指纹。

plan 的 saved_mode 显示保存的启动方式，未配置时为 auto。激活前核对并明确传入获准的 --mode。示例使用普通后台。只有用户明确同意登录自启时才可选择 systemd 或 auto。省略时沿用激活开始时的选择。首次安装时保持目标父目录和短链接稳定。下载期间原 Hub 目录被移动、替换或服务配置发生变化会停止切换，重新核对 plan 并确认授权。

从 systemd 切换到普通后台时，若在禁用自启前后中断，plan 会显示 `pending_disable` 为 true。旧单元仍可能按原监听启动。先核对 status、活动会话和用户服务配置，暂停安装切换。确认仍要完成原先的切换后，可用 stop 停服并完成禁用，或在服务已停止时重试 `start --mode background`。restart 会先按停服规则处理当前实例。命令会核对原单元、实际启动命令和自启状态，确认 disabled 后清除标记。doctor 和 doctor --start 只提示中断。恢复后再查 plan，勿手改标记。

替换已有用户单元时若中断，plan 会显示 `pending_unit` 为 true。此时 saved_listener 可能仍是旧值。请先对照实际单元的 --dir、监听、配置、程序路径及当前会话，确认后再用 stop 或重试启停。CLI 核实服务文件及管理器的实际启动命令后，按中断前后哪份单元已写入来恢复对应的配置。遇到文件或覆盖配置不符时先排查差异，保留 service.pending.json。两类中断都会阻止插件切换共享安装，检查并处理提示中对应的 Hub 后重试。旧版没有共享锁的安装需要先确认所有相关 Hub 均已停服，缺少确认时会在下载前拒绝。

有托管程序或托管发布目录参与用户服务启停时，CLI 会在相应的共享安装目录中记录单元路径，文件名以 .remote-dev-unit- 开头。这些文件只保存路径，保留到清理该安装时。安装器核对当前及默认配置目录和已记录的单元，用户管理器可用时还会向它查询。若找不到用户总线且仍有相关单元，先恢复原用户环境并核实服务状态，不要删除记录来跳过检查。

插件 plan 报告 pending restart、installation_blocker 或无法核实 systemd 状态时，暂停切换安装。installation_blocker 提示共享安装正被占用、用户服务待重启或管理器状态无法确认。当前 Hub 自己也会占用托管安装。独立程序用 --bin-dir 指向托管发布目录时同样需要核对。先核对运行中的 Hub 和安装操作，处理阻塞，下载期间有新服务启动时也不能切换。激活中按 Ctrl+C 后等 CLI 完成清理，再用 plan 和 status 核实当前选择及服务状态。doctor --start 只恢复已保存的服务，保留现有登录启动设置。常规 start、restart 选择 systemd 时会开启持久登录启动，须提前说明并获准。用户服务正在自动重启时，先查状态并等待恢复，确需停止时另行取得授权。若管理器实际启动命令或主进程与目标 Hub 不符，先核对用户服务实际启动命令和覆盖文件，不能强制停服。若管理器加载的服务文件与当前路径不符，请核对 XDG_CONFIG_HOME 和用户管理器配置，确认原监听与托管方式后再处理。

自动模式优先启用 systemd 用户服务，登录启动、异常退出后恢复。缺少 systemctl 或用户总线时，首次启动改用普通后台。探测超时或权限不足先核实管理器。现有 systemd 服务切换到普通后台会禁用自启，须获准并指定 --mode background。临时前台用 hub --listen off。服务参数和日志在私有目录。status、logs、doctor 用于诊断。已初始化但未运行时，先用 plan 检查 saved_listener。仅需 SSH 时传入 `--listen off` 并明确选择已获准的启动方式。未保存服务配置时，明确选择 start 的模式和监听。只有核对了已保存的配置且用户明确同意恢复该监听时，才可用 `doctor --start`。启动后用 status 核对实际监听并运行 doctor 复查。stop 和 restart 会结束所有活动授权，先列出会话和影响。不得自动添加 --force。仅需 SSH 时保持反向入口关闭。

## 登记与绑定

使用本对话的公开 binding 替换 BINDING。按用户指定的设备名、别名和目录操作。先看 device list 和 session list，按需选择一条，不要重复添加。管理结果只概述相关设备和权限，不把完整登记记录发给其他人。

```bash
"$REMOTE_DEV_BIN" device list
"$REMOTE_DEV_BIN" session list
# 新 SSH 设备，成功登记即打开会话
"$REMOTE_DEV_BIN" device add build --ssh build-box --root api=/srv/api --conversation BINDING --fingerprint SHA256:实际指纹
# 已登记设备
"$REMOTE_DEV_BIN" session open build --conversation BINDING --root api=/srv/api
# 调整已有会话前先检查完整范围，记下 generation 作为 N
"$REMOTE_DEV_BIN" session show SESSION_ID
# 若还包含其他项目，且已获准仅保留 api，处理完回执、上传、任务和终端后再执行以下两行
"$REMOTE_DEV_BIN" session roots build --conversation BINDING --session SESSION_ID --generation N --root api=/srv/api
"$REMOTE_DEV_BIN" session show SESSION_ID
# 核实仅有 api=/srv/api 且已获准写入，M 为刚核实的 generation
"$REMOTE_DEV_BIN" session access build --conversation BINDING --session SESSION_ID --generation M --access write
"$REMOTE_DEV_BIN" session show SESSION_ID
```

- SSH 使用配置别名，或 --ip、--user、--port 配合 --identity 文件或 --password。指纹必须由用户通过独立渠道核实。没有已核实的指纹时，去掉 --fingerprint，在交互终端核对提示。密钥变更重新核实。密码仅在本地终端隐藏输入，禁止在聊天、命令参数、环境和日志中传递。
- 反向连接需获准设置可达监听地址并限制来源。Hub 开启监听后使用独立邀请，示例为 `"$REMOTE_DEV_BIN" device invite edge --to hub.example.org:9443 --root api=/srv/api --out /private/edge.invite --require-approval`。通过可信渠道传输邀请文件，不读取到对话中。目标机使用可信的 install-online.sh 或离线 remote-dev-v0.9.0-linux.bin，二者都用 `bash 文件名 --invite /private/edge.invite --mode background`。还可选 foreground 或经授权以 root 安装 systemd 并用 --user 指定低权限账号。先核对 device pending 与目标机公钥指纹，再按授权使用 device approve 或 reject。用 device show 核实 online 和版本，另行打开会话。
- 默认 read。变更前用 `session show SESSION_ID` 核对 host、conversation（本对话的公开 binding）、generation、access 和 projects 中的全部别名及绝对目录。对话变更用 --session 和 --generation 指定获准的会话 ID 与代次。中断时已发给 Worker 的变更仍可能生效。变更后复查，若提示已变化则停止，重新核实范围和授权，禁止自动重试。session access 影响整个会话，session roots 替换全部项目并保留原权限。明确取得变更后完整范围的授权。仅批准部分项目升权时，须先获准缩小范围，核实并处理回执、上传、任务和终端的影响，缩小后复查再升权。写文件或执行命令时，经用户明确同意后用 session access 切换到 write 或 exec。并行写入、强制停任务需额外确认。新会话可设置 --idle 30m，执行会话的 --offline 30m 只控制断线期间托管任务和终端的保留。
- 以原 conversation 复查 remote_dev_setup，依次核对 list_hosts、list_roots、open_workspace 和 project_instructions。失效时暂停相关操作，不转向本地项目。

用户要求接管持续终端时，在本地交互终端使用 `"$REMOTE_DEV_BIN" terminal attach TERMINAL_ID --session SESSION_ID`，提前核对本对话的会话和终端 ID。仅限用户本人交互，Ctrl+] 分离。不要在聊天中代填交互密码。

## 恢复和升级

原句柄可用时先复查会话和工作区。若插件进程已退出，原句柄无法使用。重新 begin 后，只有管理员确认原对话身份、项目、授权和会话 ID，并明确允许转移时，才能执行 `"$REMOTE_DEV_BIN" session bind SESSION_ID --from-conversation OLD_BINDING --generation N --conversation NEW_BINDING --confirm`。OLD_BINDING 和 N 分别取自管理员核对项目和权限时的 `session show SESSION_ID` 输出中的 conversation 和 generation。会话尚未首次上线且没有 generation 字段时填 0。绑定或代次有变化就停止，重新核实并取得授权。成功后旧绑定失效。无法证明原对话时另开独立授权。Hub 重启需重新授权。掉线后先查任务、终端、操作回执及文件现场，不重发命令或输入。

同一托管安装供多个 Hub 使用时，分别设置 REMOTE_DEV_DIR 执行下列检查。切换版本前逐个记录监听、SSH 配置、发布目录、用户单元及自启状态。在 systemd 模式下，stop 保留登录启动。核对单元文件中的 --dir 并用 `systemctl --user is-enabled 单元名` 检查。经逐项授权停服后，对已启用的旧单元另行取得同意再执行 `systemctl --user disable 单元名`，仅本次登录启用的用 `disable --runtime`。禁用后再检查 is-enabled 输出。若仍有另一种启用方式，需单独核对并获准处理，直至确认为 disabled。无法安全处理其他单元时暂停切换。

只在选定的第一个 Hub 执行一次 activate。对每个其余 Hub，在核对其目录、监听及自启方式并获准后，使用新版 CLI 执行 `start --mode systemd --bin-dir 新发布目录 --listen 已批准的监听`，新发布目录取 current 指向的含 VERSION 的实际目录。该命令会启用持久登录启动，需要用户明确同意。原为普通后台的用 --mode background。暂不启动或不更改自启方式时让旧单元保持禁用，待授权后更新并按原约定恢复。逐个核对 status 的 bin_dir 和摘要、用户单元的 ExecStart 及启用状态，再执行 check 和 doctor。所有保留的旧目录在回退期内不删除。

1. 先用 plan 检查版本、设备和会话。用原 CLI 核对每个相关会话及项目，检查任务和终端。0.8 前台 Hub 不保存监听和 SSH 启动参数，停服前从原始启动命令核对 --listen 和 --ssh-config。明确说明重开监听的影响并取得授权。用户同意后处理阻塞并从原终端停服。升级保留 Hub 私有目录、设备登记和证书。
2. 托管安装重新执行 activate。原来有反向设备时，追加获准的原监听地址，例如 `--listen 192.0.2.30:9443`，按需恢复 `--ssh-config /absolute/ssh.conf`。先查 status 确认实际监听、端口映射和原邀请地址一致，再等设备上线。REMOTE_DEV_BIN 为空或恰好指向托管路径 `~/.local/share/remote-dev/current/架构/remote-dev` 的绝对路径时可用 activate。其他自定义路径需独立更新。手工替换时，start 必须显式传入新发布目录的 --bin-dir，避免复用原服务保存的旧目录。用 status 核对 bin_dir 并运行 doctor。失败后检查 current、用户服务、status 和 logs。只有服务配置和用户单元都未变、明确在启动前失败且已确认停服时才可自动恢复旧链接。已提交启动、超时或未确认进程状态时不要重试或切回。只在确认停服后经授权恢复旧目录和匹配服务配置。用 check、doctor 和原对话 status 复查。
3. 旧 Worker 在升级前不能访问项目。核对设备和目标版本并获准后运行 `python3 -I scripts/remote_dev.py upgrade-workers --confirm edge=登记ID1 build=登记ID2`。把示例替换为获准计划的 host 和 id，只列获准设备，不得从新计划自动替换。批内逐台检查登记 ID、连接状态和路由，CLI 通过 --online-id 绑定当前登记，用 --hub-sha256 固定本批开始时核实的 Hub 构建，用 --worker-sha256 核实即将部署的程序及对应版本。首台部署前记录两个架构的摘要。批中任一架构变化时停止，重新核实计划。升级由 CLI 随上传进度刷新空闲时限，慢速传输可能超过五分钟。身份变化时重新核实，不要继续操作同名设备。离线反向设备等它重新上线并再次确认。未连接的 SSH 设备使用交互终端执行 `"$REMOTE_DEV_BIN" device upgrade build`。任一会话的运行任务或终端都可能阻止切换。不要自动结束任务。
4. 用 device show 和 doctor --host NAME 核实版本、摘要、在线状态和项目。若 SSH 升级后没有会话，按授权建立连接再验证。更新或修复之后重新核实工作区及任务。未确认的结果保持未知。
