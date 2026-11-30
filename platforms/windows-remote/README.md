# 栖伴 Linux 后台的 Windows 远程控制台

在 Windows 启动栖伴，选「连接 Linux 服务器」即可使用个人版的 WebView2 工作台管理 Linux 用户的资料、会客室、平台、运行任务和备份。本机与每个远程连接有独立的窗口会话。角色和 PostgreSQL 在服务器上运行，关闭 Windows 窗口后，服务器继续处理已启动的任务。

## 完整工作台

Windows 需要 WebView2 和 Windows OpenSSH 客户端。服务器需要包含 `qiban-management` 的 Ubuntu 软件包，并在持有栖伴资料的 Linux 用户下启动管理服务。配置 PostgreSQL、桌面桥接及登录环境见 [Linux 部署说明](../linux/bridges/README.md)。本地工作台使用「打开本机」入口。

1. 在 Linux 的栖伴运行账号下启动 `systemctl --user enable --now qiban-management.service`。首次安装默认关闭远程管理。在该账号的「栖伴连接」窗口启用 SSH 管理，或在服务器本机运行 `qiban-management access enable-ssh`。可用 `qiban-management access status` 查询，用 `qiban-management access disable-ssh` 关闭。本机连接继续可用。通过 SSH 登录时也使用这个持有栖伴资料的账号。
2. 在 Windows 选择主机、端口、Linux 用户、SSH 私钥文件，以及通过服务器控制台核对过的 `known_hosts` 文件。已有连接文件可直接载入。对于带口令的密钥，可先在 Windows OpenSSH 身份代理中解锁。连接配置只记录路径。
3. 连接后打开日常使用的工作台页面。配置、资料和任务操作通过 SSH 交给该 Linux 用户的管理服务；断开后可以重新连接查看最新结果。网络中断时，已提交操作可能仍在服务器完成，重连后先查看记录。

已有工作台构建可以用 `Qiban.exe --remote` 打开连接窗口，或用 `Qiban.exe --remote-profile "endpoint.json"` 直接连接。开发者可以从仓库根运行 `.\platforms\windows-remote\start.cmd`，首次运行用 [Windows 桌面构建工具](../../docs/DEVELOPMENT.md) 编译相同宿主。用 JSON 文件时指定下面五个字段，两个文件路径可相对于 JSON 所在目录。

```json
{
  "host": "qiban.example.org",
  "port": 22,
  "user": "role",
  "identity_file": "qiban_ed25519",
  "known_hosts": "known_hosts"
}
```

可为管理端配一把单独的 SSH 公钥，在服务器的 `authorized_keys` 中使用 `restrict,command="/usr/bin/qiban-management gateway"` 限于管理程序。SSH 连接建立后，服务还会按栖伴自身的应用锁和当前用户权限检查每项操作。

## 只读状态窗口

原有 `qiban-status` 专用 SSH 账号可继续从独立窗口查看状态。该窗口需要 Windows PowerShell 5.1、带 C# 编译器的 .NET Framework 4.x 和 Windows OpenSSH 客户端。在仓库根目录运行以下命令。

```powershell
.\platforms\windows-remote\start.cmd --status
```

首次启动会在本机构建 `platforms\windows-remote\build\Qiban.Remote.exe`，随后打开独立窗口。全新检出时窗口处于「已断开」，可先打开查看界面。已有默认本机测试环境时，启动器会预填该环境的连接信息，点击「连接」才会发起 SSH 请求。

更新源码后，关闭旧窗口并显式重新构建，再运行上述启动命令。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\platforms\windows-remote\build.ps1
```

## 连接 Linux 后台

如果已有兼容 SSH v1 的栖伴后台，点击「载入连接文件…」选择受信任的 `endpoint.json`，再点击「连接」。也可在窗口手动填写主机、端口、客户端身份密钥和经服务器控制台核对的 OpenSSH `known_hosts` 文件。

要从零建立本机 Ubuntu 测试后台，先准备 Python 3.11 或更高版本以及运行 Linux 容器的 Docker。以下命令由 Linux 侧生成专用测试密钥、固定的主机公钥文件和连接配置，并启动默认的回环测试实例。

```powershell
python -B platforms/linux/server/lab.py build
python -B platforms/linux/server/lab.py up
.\platforms\windows-remote\start.cmd --status
```

默认实例名为 `qiban-linux-round1`。使用其他实例时，将它实际生成的连接文件传给启动器。例如，按 PostgreSQL 合成会话说明建立 `qiban-linux-core-review` 后，可运行下列命令。该实例另行显示「测试会话」的五项累计数。[Ubuntu 后台与 SSH 协议](../linux/server/README.md) · [PostgreSQL 合成会话](../linux/core/README.md)

```powershell
.\platforms\windows-remote\start.cmd --profile ".dev\linux-status\qiban-linux-core-review\endpoint.json"
```

连接文件的字段为 `host`、数字 `port`、`user`（固定为 `qiban-status`）、`identity_file` 和 `known_hosts`。文件路径可以是 Windows 本机绝对路径，也可以相对于连接文件所在目录。客户端通过系统 OpenSSH 校验完整的主机公钥，使用非默认端口时主机记录采用 `[host]:port` 格式。测试环境将每台机器自己的配置、SSH 文件和验收记录保存在仓库根目录的 `.dev\` 中。

连接成功后，窗口显示服务端采样时间和运行实例。手动断开会保留最后一次采样并标记为离线。临时网络故障会触发自动重连。主机公钥或客户端身份验证失败时，窗口显示错误并等待处理。

## 验证

构建客户端后，在 Windows 交互式桌面的 PowerShell 中运行显示层检查。默认使用合成数据；指定 `-EndpointFile` 可额外用正式连接配置核对采样、断开和重连。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\platforms\windows-remote\Display\verify-display.ps1
```

要复验完整链路，先运行上文的 Ubuntu 镜像构建命令，然后执行下列命令。验证工具默认使用独立实例 `qiban-linux-remote` 和端口 22442；可用 `--name`、`--port` 指定另一组可用的名字和端口。

```powershell
python -B platforms/windows-remote/verify.py
```

验收通过正常窗体连接、主动断开和重连，在 SSH 意外中断后验证自动恢复，并核对错配的主机公钥会被拒绝。客户端断开期间，Ubuntu 侧测试工装投递一项合成文档索引任务并检查检索结果。每次验收的 `result.json` 和 `index.json` 写入 `.dev/windows-remote-check/<运行目录>/`；显示层检查的报告和截图默认位于 `.dev/remote-display-<运行标识>/`。
