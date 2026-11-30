# Linux 实机平台桥接

在持有平台账号的 Linux 普通用户下运行。QQ、微信使用该用户已登录的 X11 桌面和客户端辅助功能。B 站沿用 Windows 使用的同一份 `bili_assistant` 源码和固定版本的 `bilibili-api-python`。收件进入栖伴的 PostgreSQL，发件使用共享的 `Companion.dispatch` 动作账本。单独运行桥接器不调用模型。已接入模型的宿主可以通过 `qiban.linux_bridge.service.adapter` 取得相同的 `PlatformPort`。

| 平台 | 可用入口 | 收件依据 |
| --- | --- | --- |
| QQ | 设备自聊、运维人员已核对的可见私聊，纯文本 | 客户端消息正文、发送方向、当前会话标题和双方核对过的原话 |
| 微信 | 文件传输助手；约定了来信前缀的可见私聊，纯文本 | 文件传输助手里的新增文本算本人的输入，桥接器自己的回显会被排除。普通私聊只接收双方约定前缀开头的消息 |
| B 站 | 私信与收到的评论回复，包括楼中楼 | 账号 UID、平台消息 ID、稿件与评论的 root、parent，由共享连接器提供 |

设备自聊、文件传输助手、B 站私信和楼中楼均有真人账号往返记录。QQ 普通好友、微信约定前缀的普通好友需要在实际使用的账号上分别验收。此入口尚未开放 QQ、微信群聊、多人身份识别和附件。每次配对由操作者确认对端身份，填写的账号和目标标识用于本机隔离，昵称不充当平台 UID。

## 安装

Ubuntu 24.04 的 x86-64 用户可以直接安装发行包。先安装下载的文件，再在需要收件的普通用户下核对入口。

```sh
sudo apt install ./qiban_1.2.0_amd64.deb
qiban-bridges --version
```

软件包提供三个文本桥、共享核心、B 站插件和用户级 systemd 服务。程序文件位于 `/usr/lib/qiban`。安装时无需平台账号。请按下文建立专用数据库，再以运行用户执行 `qiban-bridges init`。使用发行包时，可跳过 Python 虚拟环境和服务文件的复制，直接调用 `/usr/bin/qiban-bridges`。QQ 与微信共用当前用户的 X11 桌面，B 站登录还需可解锁的 Secret Service 密钥环。卸载程序包时，个人资料和数据库由其所有者保管。

以下示例面向 Ubuntu 24.04，假定当前目录是干净的仓库源码目录。先准备 PostgreSQL 16、Python 3.12、`python3-venv`、`python3-gi`、`gir1.2-atspi-2.0`、`gir1.2-gtk-3.0`、`gir1.2-webkit2-4.1`、`gnome-keyring`、`xdotool` 和 `x11-utils`。B 站凭据保存在该用户的 Secret Service 密钥环中。图形会话应已启用辅助功能，系统密钥环需要能解锁。

请数据库管理员为运行用户建立独立数据库。以 `role` 为例，在尚未创建该角色和库时执行以下两行。已有实例可用 PostgreSQL 标准的 `PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER` 和 `.pgpass` 选择连接。

```sh
sudo -u postgres createuser --no-superuser --no-createdb --no-createrole role
sudo -u postgres createdb --owner=role qiban_bridges
```

然后在运行用户的终端执行。轻量依赖清单只安装三个桥所需的 Python 依赖，桌面辅助功能来自系统 Python。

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

在 Linux 客户端打开要配对的私聊，从已核实的对端发一条独特的临时文本，并留在当前聊天历史中。运行 `pair` 后在终端提示处输入这条原话。每次新配对建立独立的会话授权，常规配对从当时的历史末尾开始接收。只有显式使用 `--admit-witness` 时，那一条已核实的原话也进入收件箱。配对其它私聊时须逐个核对真实对象；若是微信私聊，另加 `--incoming-prefix` 指定双方约定的前缀。

```sh
read -rp 'Exact QQ conversation title: ' qq_title
read -rp 'Exact WeChat conversation title: ' wechat_title
qiban-bridges pair qq --account my-qq --target own-device --title "$qq_title" --self-chat
qiban-bridges pair wechat --account my-wechat --target file-transfer --title "$wechat_title" --self-chat
qiban-bridges login bilibili --method sms
qiban-bridges start qq
qiban-bridges start wechat
qiban-bridges start bilibili
qiban-bridges watch
```

标题填写服务端客户端的实际文字。短信模式在本机终端输入手机号与验证码，在本机窗口完成人机验证。能使用手机 App 时也可选择 `--method qr`。登录后的身份由 B 站接口再次核对。`start` 开启平台收发资格，`watch` 按已开启的平台持续收件。单次采样可运行 `qiban-bridges poll qq`。每个平台有独立的启停和失败退避。

```sh
qiban-bridges inbox qq
qiban-bridges inbox bilibili --show-text
qiban-bridges reply bilibili EVENT_ID
qiban-bridges revoke wechat file-transfer
qiban-bridges stop qq
```

`reply` 从终端提示或标准输入读取正文，只能回复这个事件原有的会话。再次回复同一事件会返回原动作记录。QQ、微信发件先检查原会话、草稿及发送按钮，再检查正文是否进入本机聊天历史。`client_history` 表示 Linux 客户端回显，手机已读需另行核对。提交结果不明时保留 `uncertain`。遇到遮挡、同名窗口、已存在的草稿、配对原话不可见或历史不连续时，可在 `status` 查看会话状态，也可从 `reply` 查看动作的错误码。配对标记滚出客户端提供的历史窗口后，需要从对端取得新标记重新配对。

部分 Linux QQ 版本需要用粘贴录入中文。桥接器只使用空闲的 X11 剪贴板或主选择区，并在发送前逐字核对编辑框。若两者均被占用，动作会在提交前取消，保留已有草稿和剪贴板。排除故障后，可以用 `qiban-bridges reply qq EVENT_ID --retry-unsent` 重新处理已明确取消的发件。已成功或回执不明的动作会返回原来的账本记录。

## 断开管理连接后继续运行

有 systemd 用户管理器时，在 **已登录 X11 桌面的终端** 导入当前会话环境，再安装用户服务。下列操作仅需在所选 Linux 用户下执行。使用独立的 Xfce 会话而没有用户管理器时，可直接在该会话的「会话和启动 → 应用程序自启动」中添加 `~/.local/bin/qiban-bridges watch` 的绝对路径。

```sh
systemctl --user import-environment DISPLAY XAUTHORITY DBUS_SESSION_BUS_ADDRESS
mkdir -p ~/.config/systemd/user
cp platforms/linux/bridges/qiban-bridges.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qiban-bridges.service
```

断开 SSH 或关闭 Windows 管理电脑后，后台可以在 Linux 继续收件。注销 Linux 图形会话会影响 QQ 和微信。管理入口只在本机运行，无需新增公网监听端口。
