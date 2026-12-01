# Linux 实机平台桥接

三个平台以持有资料的 Linux 普通用户运行。QQ 和微信通过用户服务运行官方客户端，按需共用私有 X11 虚拟显示与辅助功能总线。B 站通过与 Windows 共用的 `bili_assistant` 和固定版本的 `bilibili-api-python` 访问平台。来信存入 PostgreSQL，投递由共享的 `Companion.dispatch` 动作账本记录。

| 平台 | 可用入口 | 收件依据 |
| --- | --- | --- |
| QQ | 设备自聊、运维人员已核对的可见私聊，纯文本 | 客户端消息正文、发送方向、当前会话标题和双方核对过的原话 |
| 微信 | 文件传输助手；约定了来信前缀的可见私聊，纯文本 | 文件传输助手里的新增文本算本人的输入，桥接器自己的回显会被排除。普通私聊只接收双方约定前缀开头的消息 |
| B 站 | 私信与收到的评论回复，包括楼中楼 | 账号 UID、平台消息 ID、稿件与评论的 root、parent，由共享连接器提供 |

设备自聊、文件传输助手、B 站私信和楼中楼均有真人账号往返记录。QQ 普通好友、微信约定前缀的普通好友需要在实际使用的账号上分别验收。此入口尚未开放 QQ、微信群聊、多人身份识别和附件。每次配对由操作者确认对端身份，填写的账号和目标标识用于本机隔离，昵称不充当平台 UID。

## 安装

Ubuntu 24.04 的 x86-64 用户可以直接安装发行包。先安装下载的文件，再在需要收件的普通用户下核对入口。

```sh
sudo apt install ./qiban_1.3.1_amd64.deb
qiban-bridges --version
```

### 从 Windows 管理 Linux 角色

先按下文创建专用 PostgreSQL 数据库并执行 `qiban-bridges init`。完整远程控制台使用 `qiban-management.service`。服务以持有资料库、平台客户端和密钥环的普通用户运行。管理入口为用户私有的 Unix 套接字，Windows 客户端通过 SSH 访问。关闭 Windows 后，已启动的平台继续在服务器运行。[Windows 连接说明](../../windows-remote/README.md)

在运行用户的普通终端执行以下命令。从原桥接轮询服务升级时，先停止旧服务，保留原数据库与配对记录。若同一账号的 QQ 或微信已经在其他桌面运行，请从官方客户端正常退出，再启动托管客户端。

```sh
systemctl --user disable --now qiban-bridges.service
systemctl --user enable --now qiban-management.service
systemctl --user status qiban-management.service
```

首次启动允许本机管理。在终端运行 `qiban-connect` 选择本机 Unix 套接字或 SSH，`qiban-connect --terminal --once` 可供脚本读取本机状态。连接其他 Linux 主机可填写主机、端口、用户、私钥和已确认的主机公钥文件，或用 `qiban-connect --terminal --profile endpoint.json` 导入与 Windows 相同格式的连接文件，相对路径从文件所在目录解析。应用锁需要在每次新连接中单独解锁。

若偏好图形界面，在应用菜单打开「栖伴 · 连接与远程管理」，或在已登录的图形会话中运行 `qiban-connect --gui`。要一次性查看，用 `--gui --once`，完成连接和身份核对后，窗口会自动关闭并向调用方输出状态。取消或失败也会结束该次操作。关闭窗口只释放栖伴客户端的管理连接。终端入口和后台服务可保持纯命令行运行。

按实际用途安装可选组件：

| 用途 | Ubuntu 24.04 软件包与会话 |
| --- | --- |
| Linux 图形连接窗口 | `sudo apt install python3-gi gir1.2-gtk-3.0`，在已有图形会话中打开 |
| B 站长期凭据 | `sudo apt install gnome-keyring dbus-user-session`，在运行用户的会话解锁 Secret Service；扫码使用终端二维码 |
| B 站短信人机验证 | 在上述基础上安装 `gir1.2-webkit2-4.1` 和 GTK 组件；只有验证步骤临时显示窗口，结束后关闭窗口和本地验证码服务 |
| QQ、微信官方客户端桥接 | 安装所需平台的 Linux 官方客户端，再执行 `sudo apt install --no-install-recommends xvfb xauth openbox dbus-daemon at-spi2-core python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 xdotool x11-utils python3-pyzbar`。两者在栖伴的虚拟显示里运行 |

在精简版 Ubuntu 24.04 上，微信 4.1.13 的官方包还需要 NSS、Qt 的 XCB 插件和音频运行库。本次安装验证使用了 `libnss3 libxcb-cursor0 libxkbcommon-x11-0 libxcb-icccm4 libxcb-keysyms1 libxcb-render-util0 libxcb-xinerama0 libpulse0 libasound2-plugins`。这些依赖可按需安装在服务器上。Windows 侧显示登录码时，服务器仍运行对应的官方客户端。

允许 Windows 或其他 Linux 客户端连接时，在服务所在机器的窗口点击「开启 SSH」。终端等价命令为 `qiban-management access enable-ssh`。「关闭 SSH」或 `qiban-management access disable-ssh` 会关闭对本机的 SSH 管理连接，保留本机管理和角色后台。使用 `qiban-management access status` 可检查当前设置。Linux 窗口用于连接、查看运行状态和管理本机访问。完整的人物、会话、任务、资料与备份工作台在 Windows 客户端。

在 Windows 客户端的「平台与会话」打开 QQ 或微信，输入两端已核对的会话标题与配对原话。该页可查看和停用已配对的私聊。B 站登录可以在管理页扫码或使用官方网页登录，凭据写入服务器运行用户的 Secret Service 密钥环。模型账号登录的浏览器回调在 SSH 管理连接内仅可消费一次。

「模型与档位」中的 ChatGPT 账号用于机主的会客室输入和机主发起的任务。开启由他人来信触发的自动回复时，使用机主单独配置、按 API 项目计费的 OpenAI Responses。给 `~/.config/qiban/management.env` 设置 `0600` 权限，在该文件填入 `QIBAN_PLATFORM_API_KEY` 和 `QIBAN_PLATFORM_MODEL`，按所选模型支持情况可加 `QIBAN_PLATFORM_EFFORT`。重启用户服务后，在 Windows 监控台启动所需平台。三项均由 Linux 服务读取。登录资料、密钥与项目文件应分别管理。

软件包提供三个文本桥、共享核心、B 站插件和用户级 systemd 服务，程序位于 `/usr/lib/qiban`。请先建立专用数据库，再以运行用户执行 `qiban-bridges init`。发行包使用者可直接运行 `/usr/bin/qiban-bridges`。卸载软件包时，个人资料和数据库由其所有者保管。

从源码运行时，以下示例假定使用 Ubuntu 24.04、PostgreSQL 16、Python 3.12 与 `python3-venv`。可选系统组件按上表准备。托管 QQ、微信时需安装 deb 随附的用户服务和启动程序。

请数据库管理员为运行用户建立独立数据库。以 `role` 为例，在尚未创建该角色和库时执行以下两行。已有实例可用 PostgreSQL 标准的 `PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER` 和 `.pgpass` 选择连接。

```sh
sudo -u postgres createuser --no-superuser --no-createdb --no-createrole role
sudo -u postgres createdb --owner=role --template=template0 --encoding=UTF8 --locale=C.UTF-8 qiban_bridges
```

然后在运行用户的终端执行。依赖清单包含桥接器、共享记忆检索及文档解析所需的软件包，桌面辅助功能来自系统 Python。

```sh
python3 -m venv --system-site-packages ~/.local/share/qiban/bridge-venv
py="$HOME/.local/share/qiban/bridge-venv/bin/python"
"$py" -m pip install -r platforms/linux/bridges/requirements.txt
"$py" -m pip install --no-deps -e .
mkdir -p ~/.local/bin
ln -sfn "$HOME/.local/share/qiban/bridge-venv/bin/qiban-bridges" ~/.local/bin/qiban-bridges
~/.local/bin/qiban-bridges init
~/.local/bin/qiban-bridges status
```

专库默认使用本机 Unix socket 的 peer 身份认证。资料目录默认为 `~/.local/state/qiban/bridges`，权限为 `0700`。首次初始化生成的 `ledger.key` 用于资料加密，恢复该库时需要配套的原密钥。

## 连接与收发

从已核实的对端向要配对的私聊发一条独特的临时文本，并留在聊天历史中。运行 `pair` 后在终端提示处输入这条原话。若聊天已打开，桥接器直接核对当前标题和原话；若聊天在客户端现有会话列表里，桥接器可以选中唯一同名的会话，再核对标题和原话。每次新配对建立独立的会话授权，常规配对从当时的历史末尾开始接收。只有显式使用 `--admit-witness` 时，那一条已核实的原话也进入收件箱。配对其它私聊时须逐个核对真实对象；若是微信私聊，另加 `--incoming-prefix` 指定双方约定的前缀。

```sh
read -rp 'Exact QQ conversation title: ' qq_title
read -rp 'Exact WeChat conversation title: ' wechat_title
qiban-bridges pair qq --account my-qq --target own-device --title "$qq_title" --self-chat
qiban-bridges pair wechat --account my-wechat --target file-transfer --title "$wechat_title" --self-chat
qiban-bridges login bilibili
qiban-connect --start qq
qiban-connect --start wechat
qiban-connect --start bilibili
```

标题填写服务端客户端的实际文字。B 站默认在终端显示二维码，使用手机 App 授权后由服务器核验账号 UID。需要短信时才选择 `--method sms`，在终端输入手机号与验证码，在栖伴临时窗口完成人机验证。使用 Windows 工作台也可直接在 Windows 端查看服务器生成的二维码，或在 Windows 端的 B 站官方登录窗口操作。`start` 开启平台收发资格，`watch` 按已开启的平台持续收件。单次采样可运行 `qiban-bridges poll qq`。每个平台有独立的启停和失败退避。

```sh
qiban-bridges inbox qq
qiban-bridges inbox bilibili --show-text
qiban-bridges reply bilibili EVENT_ID
qiban-bridges revoke wechat file-transfer
qiban-connect --stop qq
```

`reply` 从终端提示或标准输入读取正文，只能回复这个事件原有的会话。再次回复同一事件会返回原动作记录。QQ、微信发件先检查原会话、草稿及发送按钮，再检查正文是否进入本机聊天历史。`client_history` 表示 Linux 客户端回显，手机已读需另行核对。提交结果不明时保留 `uncertain`。遇到遮挡、同名窗口、已存在的草稿、配对原话不可见或历史不连续时，可在 `status` 查看会话状态，也可从 `reply` 查看动作的错误码。配对标记滚出客户端提供的历史窗口后，需要从对端取得新标记重新配对。

部分 Linux QQ 版本需要用粘贴录入中文。桥接器只使用空闲的 X11 剪贴板或主选择区，并在发送前逐字核对编辑框。若两者均被占用，动作会在提交前取消，保留已有草稿和剪贴板。排除故障后，可以用 `qiban-bridges reply qq EVENT_ID --retry-unsent` 重新处理已明确取消的发件。已成功或回执不明的动作会返回原来的账本记录。

## 断开管理连接后继续运行

要在无人登录或机器重启后继续运行，请由管理员为持有资料的账号启用 systemd lingering。下例中的 `role` 替换为实际账号。后两条以该运行账号执行。

```sh
sudo loginctl enable-linger role
systemctl --user enable --now qiban-management.service
qiban-management access status
```

B 站单独运行时使用平台接口与已解锁的密钥环。首次配置 QQ 或微信，可在终端运行 `qiban-clients login qq` 或 `qiban-clients login wechat`，也可在 Windows 远程工作台点对应平台的登录按钮。遇到可识别的官方扫码登录页，工作台展示登录二维码，扫码后由 Linux 官方客户端保存登录状态。其他验证方式视官方客户端页面而定。

启动已配对平台后，对应的 `qiban-client@qq.service` 或 `qiban-client@wechat.service` 持有客户端，管理窗口随时可关闭。通过 `qiban-clients status qq` 检查服务，通过 `qiban-connect --stop qq` 停用工作台中已开启的平台；仅启动客户端尚未配对时可用 `qiban-clients stop qq`。停用最后一个客户端后，systemd 会回收栖伴的虚拟显示。管理连接沿用 SSH，虚拟显示仅在本机接受连接。
