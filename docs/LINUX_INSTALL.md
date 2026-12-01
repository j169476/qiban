# 从 GitHub 在 Ubuntu 24.04 上运行栖伴 1.3.0

本教程适用于 **Ubuntu 24.04、amd64、systemd 和 PostgreSQL 16**。可以从纯 SSH 终端完成安装。文中用 `role` 举例，表示以后持有角色、聊天资料和平台会话的 Linux 普通用户。若用户名不同，将命令中的 `role` 一起替换。可以用现有普通账号；全新服务器上管理员也可先运行 `sudo adduser role` 创建账号。管理员负责安装软件与建库，其余命令在运行账号本人的会话中执行。

## 1. 管理员准备系统与数据库

```bash
. /etc/os-release
printf '%s, architecture: %s\n' "$PRETTY_NAME" "$(dpkg --print-architecture)"
sudo apt update
sudo apt install ca-certificates curl postgresql-16 dbus-user-session openssh-server
sudo systemctl enable --now postgresql ssh
sudo loginctl enable-linger role
pg_isready
```

预期看到 `Ubuntu 24.04`、`amd64` 和 `accepting connections`。启用 lingering 后，最后一个 SSH 会话退出时，运行账号的 systemd 用户服务仍能继续工作。

下列命令查询已有角色和库。新建时使用 UTF-8、以运行用户为所有者。**若已有 `qiban_bridges` 且要保留旧资料，请先看文末「已有数据库时如何从零试装」**，为新实例选独立库名和资料目录。[PostgreSQL 16 建库参数](https://www.postgresql.org/docs/16/app-createdb.html)

```bash
(
  set -eu
  role=$(sudo -u postgres psql -XAtqd postgres -c "SELECT rolname FROM pg_roles WHERE rolname='role'")
  if [ -z "$role" ]; then
    sudo -u postgres createuser --no-superuser --no-createdb --no-createrole role
  fi
  owner=$(sudo -u postgres psql -XAtqd postgres -c "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='qiban_bridges'")
  if [ -z "$owner" ]; then
    sudo -u postgres createdb --owner=role --template=template0 --encoding=UTF8 --locale=C.UTF-8 qiban_bridges
  elif [ "$owner" != role ]; then
    echo "Database belongs to another role; check ownership."; exit 1
  fi
  sudo -u postgres psql -Xqd postgres -c "SELECT datname, pg_get_userbyid(datdba) AS owner, pg_encoding_to_char(encoding) AS encoding FROM pg_database WHERE datname='qiban_bridges'"
)
```

## 2. 从 GitHub 下载并安装 DEB

在管理员终端运行。这个地址固定到 1.3.0 Linux 试装版，校验清单与 DEB 来自同一版附件。

```bash
(
  set -eu
  dir=$(mktemp -d)
  trap 'rm -f -- "$dir/qiban_1.3.0_amd64.deb" "$dir/SHA256SUMS.txt"; rmdir -- "$dir"' EXIT
  chmod 755 "$dir"
  cd "$dir"
  base=https://github.com/j169476/qiban/releases/download/v1.3.0-linux-trial.1
  curl -fL --retry 2 -O "$base/qiban_1.3.0_amd64.deb"
  curl -fL --retry 2 -O "$base/SHA256SUMS.txt"
  sha256sum -c SHA256SUMS.txt
  dpkg-deb -f ./qiban_1.3.0_amd64.deb Package Version Architecture
  sudo apt install ./qiban_1.3.0_amd64.deb
)
qiban-management --version
qiban-bridges --version
dpkg -V qiban
```

校验输出应为 `qiban_1.3.0_amd64.deb: OK`；两条命令都应显示 1.3.0。安装后跳到第 3 节。

### 可选：从源码构建相同版本


管理员先安装 `sudo apt install git python3.12-venv dpkg-dev`。通过 SSH **直接登录为运行账号**，使用一个新的源码目录。下面固定到 1.3.0 试装分支。Python 构建环境在该检出目录内；最终运行的是安装到系统中的软件包。

```bash
whoami
mkdir -p ~/src
git clone --single-branch --branch codex/linux-1.3.0-trial https://github.com/j169476/qiban.git ~/src/qiban-1.3.0
cd ~/src/qiban-1.3.0
git rev-parse --short HEAD
python3.12 -m venv .dev/deb-build-env
.dev/deb-build-env/bin/python -m pip wheel -r platforms/linux/bridges/requirements.txt -w .dev/deb-wheels
.dev/deb-build-env/bin/python platforms/linux/package/build_deb.py --wheels .dev/deb-wheels --output dist
dpkg-deb -f dist/qiban_1.3.0_amd64.deb Package Version Architecture
sha256sum dist/qiban_1.3.0_amd64.deb
```

预期包信息为 `qiban`、`1.3.0`、`amd64`。首次构建需要从 Python 包源下载依赖。源码自行构建可能解析到不同的兼容依赖，记录本次生成文件的 SHA-256 即可。

管理员安装上一步的产物。下面使用绝对路径，管理员和运行用户可以是不同账号。

```bash
sudo apt install /home/role/src/qiban-1.3.0/dist/qiban_1.3.0_amd64.deb
/usr/bin/qiban-management --version
/usr/bin/qiban-bridges --version
dpkg -V qiban
```

两条版本命令都应显示 `1.3.0`，`dpkg -V qiban` 正常时没有输出。

## 3. 初始化并验证后台

回到 **role 的 SSH 会话**执行。首次初始化创建资料目录、`ledger.key` 和数据库表。日后迁移资料时，数据库和原始密钥需要成对保留。

```bash
whoami
psql -X -d "${PGDATABASE:-qiban_bridges}" -c 'SELECT current_user, current_database()'
/usr/bin/qiban-bridges init
systemctl --user daemon-reload
systemctl --user enable --now qiban-management.service
systemctl --user is-active qiban-management.service
qiban-connect --terminal --once
qiban-management access status
```

验收点是 `active`、状态中的 `version` 为 `1.3.0`，本机连接身份为 `local-linux-peer-uid`。首次安装的 SSH 管理开关为关闭；平台尚未登录时，平台显示暂停或未就绪是预期状态。这样就跑通了数据库与管理服务，无须登录平台或花费模型额度。可断开 SSH、重新连接，再执行最后两条核对。

## 4. 从 Windows 使用同一套工作台

1. 在服务器的 role 终端运行 `qiban-management access enable-ssh`。通过服务器控制台运行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 取得主机指纹。
2. 准备能登录 **role** 的 Windows OpenSSH 私钥及对应的 `known_hosts` 文件。若尚无主机记录，首次用 `ssh role@qiban.example.org` 连接，核对显示的指纹与控制台一致后接受。仅能登录另一个服务器用户的密钥需要另行授权给 role。
3. 打开 Windows 栖伴 **1.3.0**，选择「连接 Linux 服务器」。填写主机、端口、用户名、私钥文件、`known_hosts` 文件。进入工作台后先看「监控台」，再打开「会客室」和「设置与备份」。文件上传、配置和任务均归本次连接的服务器用户。
4. 只希望本机管理时，运行 `qiban-management access disable-ssh`。它会关闭栖伴的远程管理连接，系统 SSH 终端和已启动的平台继续运行。

Linux 自身可用 `qiban-connect --terminal`。已有图形会话时安装 `python3-gi gir1.2-gtk-3.0`，运行 `qiban-connect --gui --once` 可用一次性连接窗口。[远程工作台及 SSH 配置文件格式](../platforms/windows-remote/README.md)

**首次配置 Windows 管理公钥。** 在 Windows PowerShell 新建专用密钥，将 `.pub` 的整行复制到 Linux。保留私钥在 Windows 上。使用带口令的私钥时，先启动 Windows OpenSSH Authentication Agent 服务，再运行 `ssh-add "$HOME\.ssh\qiban_management_ed25519"` 解锁。

```powershell
ssh-keygen -t ed25519 -f "$HOME\.ssh\qiban_management_ed25519" -C qiban-management
Get-Content -Raw "$HOME\.ssh\qiban_management_ed25519.pub" | Set-Clipboard
```

在运行账号本人的 Linux 终端执行下段 Bash 并粘贴公钥。它给此密钥授权访问栖伴管理网关。原有的系统管理密钥可继续用于普通 SSH 终端。

```bash
(
  set -eu
  umask 077
  mkdir -p "$HOME/.ssh"
  read -rp 'Paste the Windows Ed25519 public key: ' pub
  case "$pub" in 'ssh-ed25519 '*) ;; *) echo 'Expected an Ed25519 public key'; exit 1;; esac
  printf '%s\n' "$pub" | ssh-keygen -lf - >/dev/null
  entry="restrict,command=\"/usr/bin/qiban-management gateway\" $pub"
  touch "$HOME/.ssh/authorized_keys"
  grep -qxF -- "$entry" "$HOME/.ssh/authorized_keys" || printf '\n%s\n' "$entry" >> "$HOME/.ssh/authorized_keys"
)
```

在 Windows 的连接窗口选择上述私钥和核对过的 `known_hosts`。服务器非默认端口时，录入主机密钥的普通 SSH 命令也要传入相同的 `-p PORT`。

## 5. 选择模型接入方式

机主自己在会客室说话，可以在 Windows 远程工作台的「模型与档位」完成应用内账号登录，选择该账号可用的模型。启动会客室后发送一条自测消息，用实际回复核对。

QQ、微信好友和 B 站用户的来信要触发角色自动回复，需要另行配置按项目计费的 Responses API。在 **role** 的终端准备权限为 `0600` 的文件：

```bash
install -d -m 700 ~/.config/qiban
touch ~/.config/qiban/management.env
chmod 600 ~/.config/qiban/management.env
nano ~/.config/qiban/management.env
```

在编辑器中填入以下两行，替换右侧占位内容，然后保存。

```dotenv
QIBAN_PLATFORM_API_KEY=YOUR_PROJECT_API_KEY
QIBAN_PLATFORM_MODEL=YOUR_PROJECT_MODEL_ID
```

运行 `systemctl --user restart qiban-management.service` 使配置生效，Windows 工作台重新连接。只想测试手动收发时可先跳过本节的模型配置，使用第 7 节的手动路径。

## 6. 登录并配对平台

**B 站。** 管理员安装 `gnome-keyring dbus-user-session`。role 在自己的用户会话解锁 Secret Service 登录密钥环后，运行 `qiban-bridges login bilibili` 扫码核对角色号；也可以在 Windows 的「平台与会话 → 哔哩哔哩」登录。无桌面的 Bash 会话可以按以下方式手工解锁，输入的是该用户的**密钥环口令**。重启后密钥环可能需要重新解锁。[Ubuntu 24.04 密钥环说明](https://manpages.ubuntu.com/manpages/noble/man1/gnome-keyring-daemon.1.html)

```bash
read -rsp 'Keyring password: ' ring_password; echo
printf '%s' "$ring_password" | gnome-keyring-daemon --unlock >/dev/null
unset ring_password
qiban-bridges login bilibili
qiban-bridges status
```

终端短信登录入口为 `qiban-bridges login bilibili --method sms`；人机验证需要 GTK、`gir1.2-webkit2-4.1` 和临时图形窗口。没有 Linux 图形会话时，优先用 Windows 工作台的官方登录入口。

**QQ 与微信。** 先安装所用平台的 Linux 官方客户端。若同一用户已经在原 Linux 桌面登录，请先从官方客户端菜单正常退出，待原进程结束，再交给栖伴托管。管理员安装图形依赖：

```bash
sudo apt install --no-install-recommends xvfb xauth openbox dbus-daemon at-spi2-core python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 xdotool x11-utils python3-pyzbar
```

以 role 运行 `qiban-clients login qq` 或 `qiban-clients login wechat`。也可以在 Windows 工作台对应平台页打开登录二维码。Linux 保持运行官方客户端并共用一个私有虚拟显示，Windows 可在扫码后断开。精简系统上微信的额外库、QQ 官方登录失败等说明见[桥接配置](../platforms/linux/bridges/README.md)。

先用自己的设备会话验证。从手机向 QQ「我的电脑」或微信「文件传输助手」发一句本次独有的配对文字；下方 `--title` 填 **Linux 客户端实际显示的标题**，终端提示时再输入刚发的原话。下例的账号、目标是本机自定的配对标识。

```bash
read -rp 'Exact QQ conversation title: ' qq_title
read -rp 'Exact WeChat conversation title: ' wechat_title
qiban-bridges pair qq --account my-qq --target own-device --title "$qq_title" --self-chat
qiban-bridges pair wechat --account my-wechat --target file-transfer --title "$wechat_title" --self-chat
```

普通好友须逐个核对和配对，去掉 `--self-chat`，微信私聊还要加 `--incoming-prefix 'QIBAN:'`。Linux 当前支持这些会话的纯文本及 B 站私信、评论回复；QQ 和微信群聊、附件暂未接入。

## 7. 验证实际收发，再转为常驻

**手动测试，不调用模型。** 在角色尚未对该平台自动运行时，用一端验证。以下为 QQ 示例。配对后再从手机发一条新消息。终端执行：

```bash
qiban-bridges start qq
qiban-bridges poll qq
qiban-bridges inbox qq --show-text
```

从输出中取刚才来信的 `event`，运行 `qiban-bridges reply qq EVENT_ID`，按提示输入回复，到手机上核对。微信用 `wechat`，B 站用 `bilibili`。若投递记录显示 `uncertain`，先在接收端核对实际到达情况。测完用 `qiban-bridges stop qq` 结束手动模式。

**常驻自动回复。** 模型、配对或 B 站绑定均就绪后，按需要执行以下命令，可只开一个平台。用 Windows 工作台操作时，在监控台启动相同的平台即可。

```bash
qiban-connect --start qq
qiban-connect --start wechat
qiban-connect --start bilibili
qiban-connect --terminal --once
```

从自己控制的对端发一条新消息，在「任务与记录」核对处理与投递回执，再在对端查看实际回复。关闭 Windows 并断开 SSH，用手机发第二条；稍后重连，核对服务仍是 `active`、消息确实到达。常驻工作台由 `qiban-management.service` 调度；若从旧版升级，应先停用旧的 `qiban-bridges.service`、桌面自启动 watcher 或手动 `watch` 进程，避免两个轮询器处理同一账号。

## 8. 日常管理和故障定位

| 情况 | 操作 |
| --- | --- |
| 看后台错误 | `journalctl --user -u qiban-management.service -n 80 --no-pager` |
| DEB 已下载，但 apt 一直等待 | 先按第 2–4 节安装后台并连接 Windows。图形依赖可在第 6 节另装。若 Ubuntu 默认源超时，由管理员选用可达的 Ubuntu 镜像，保留归档签名校验，运行 `sudo apt update` 后重试。 |
| 看官方客户端状态 | `qiban-clients status qq` 或 `qiban-clients status wechat`，必要时查看 `journalctl --user -u qiban-client@qq.service -n 60` |
| 只停一个平台 | `qiban-connect --stop qq`；若仅打开了扫码窗口、还未启用平台，使用 `qiban-clients stop qq`。最后一个托管客户端停止后，私有显示自动回收 |
| 暂停整套服务 | 先停止已开的平台，再运行 `systemctl --user stop qiban-management.service`；恢复用 `systemctl --user start qiban-management.service` |
| `systemctl --user` 报无法连接总线 | 用 role 直接登录 SSH，核对 `id -un`、`echo "$XDG_RUNTIME_DIR"` 和 `loginctl show-user role -p Linger` |
| 远程连接失败 | 在服务器本机先跑 `qiban-connect --terminal --once` 与 `qiban-management access status`，再核对 Windows 登录的确是 role、SSH 端口及主机密钥 |
| 升级或卸载 | 先在「设置与备份」导出并核对资料。更新时安装新 DEB，运行 `systemctl --user daemon-reload` 并重启管理服务；卸载程序用 `sudo apt remove qiban`。数据库、资料目录和系统密钥环由运行用户另行保管 |

## 已有数据库时如何从零试装

同一个 Linux 账号可以保管多套库和密钥，管理服务与官方客户端同一时间运行其中一套。以下步骤适用于已停掉旧后台、准备保留旧资料的机器。旧实例已封存且默认数据库名可用时，直接按正文第 1–8 节操作即可。

管理员完成第 1 节系统准备并确认 PostgreSQL 角色 `role` 存在后，单独建一座空库。如果这个试装库名也已存在，先核对其用途，再选新的库名。接着按第 2 节下载安装包。

```bash
sudo -u postgres createdb --owner=role --template=template0 --encoding=UTF8 --locale=C.UTF-8 qiban_trial_130
```

第 3 节初始化前，以 **role** 执行下面一段。它为命令行和 systemd 服务设置同一对资料位置，避免命令行初始化新库后，常驻服务仍去打开旧库。下面两个配置文件专供本次试装使用。

```bash
install -d -m 700 ~/.config/qiban ~/.local/state/qiban-trial-130 ~/.config/systemd/user/qiban-management.service.d
printf 'PGDATABASE=qiban_trial_130\nXDG_STATE_HOME=%s/.local/state/qiban-trial-130\n' "$HOME" > ~/.config/qiban/trial-130.env
chmod 600 ~/.config/qiban/trial-130.env
printf '[Service]\nEnvironmentFile=%%h/.config/qiban/trial-130.env\n' > ~/.config/systemd/user/qiban-management.service.d/30-trial.conf
set -a
. ~/.config/qiban/trial-130.env
set +a
psql -X -d "$PGDATABASE" -c 'SELECT current_user, current_database()'
```

看到 `role | qiban_trial_130` 再继续第 3 节的 `qiban-bridges init`。新密钥会写入 `~/.local/state/qiban-trial-130/qiban/bridges/`。此后新开 SSH 终端手动运行桥接命令时，再执行一次上面的 `set -a`、加载文件、`set +a` 三行。工作台通过管理服务连接，沿用服务端配置。需要切回旧资料时，先停新平台和管理服务，移走专用的 `30-trial.conf`，运行 `systemctl --user daemon-reload`，在新 SSH 会话中按原库与密钥的配对关系启动。
