# 开发与构建

## 源码入口

Windows WebView2 工作台有本机与远程两种连接。前者使用本机管理管道，后者通过 OpenSSH 的固定命令 `qiban-management gateway` 连接 Linux 用户的管理套接字。两端使用 `DesktopManagement` 处理工作台操作。后端随 Linux 用户服务运行，SSH 会话仅承载管理请求和选定文件的分块传输。[Windows 桌面源码](../scripts/desktop_probe/) · [Ubuntu 后台](../platforms/linux/README.md) · [Windows 远程控制台](../platforms/windows-remote/README.md) · [共享核心源码](../src/companion_core/)

两端支持同一平台时，优先共用一份插件实现和依赖版本。以 B 站为例，扫码结果解析、私信与评论的事件标识、楼中楼回复目标和投递回执都在共享连接器中维护；登录窗口、凭据保存和进程启停由各自的宿主提供。修改收发行为时，在两端用同一条来信核对事件标识、回复目标及重复通知的处理结果。[B 站连接器](../src/bili_assistant/bilibili.py) · [扫码登录](../src/bili_assistant/qr_login.py) · [依赖版本](../pyproject.toml)

## 当前源码版本

| 组件 | 版本及读取位置 |
| --- | --- |
| Python 包与插件 | 主项目、共享核心、连接器、运行时与两份栖伴插件清单均使用 `1.3.1`。 |
| Windows 个人版与安装器 | 桌面程序和安装器的产品版本为 `1.3.1`，文件版本为 `1.3.1.0`。安装器默认从根目录 `pyproject.toml` 读取产品版本。 |
| Linux 应用与 Debian 软件包 | 与 Windows 同为 `1.3.1`，deb 和 Windows 安装器均从根项目读取版本。安装后用 `qiban-management --version` 和 `qiban-bridges --version` 核对。SSH 管理协议为 v1。 |
| Ubuntu 后台 | 两套镜像构建时复制共享核心，可在镜像内读取 `companion_core.__version__`。SSH 握手和状态快照报告 `protocol_version: 1`。 |
| Windows 只读远程控制台 | 使用 SSH 状态协议 v1。该客户端尚未指定独立产品版号，现有编译方式生成的 EXE 文件版本为 `0.0.0.0`。 |

Windows 个人版的会客室、QQ 和哔哩哔哩共用 Responses 适配器。使用 ChatGPT 套餐的请求须由登录用户本人的活动或其事先明确授权的后台任务触发，并为该用户执行。其他用户的活动不得触发这类请求。单独授权的 API 使用另计。[OpenAI 登录条款第 3.1 条](https://openai.com/policies/sign-in-with-chatgpt-terms/)

在仓库根目录执行以下命令，可复核本地源码和桌面版本资源声明。

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python scripts/check_release.py
```

## 构建 Windows 个人版

桌面程序使用 .NET 和 WebView2，存储后台使用 Windows x64 的 CPython 3.11。准备 PostgreSQL 运行组件、Inno Setup 及所需的平台运行资源后，在仓库根目录执行以下命令。示例中的工具路径需要替换成本机位置。

```powershell
python -m venv .dev/storage-python
.dev/storage-python/Scripts/python.exe -m pip install --require-hashes -r scripts/desktop_probe/storage-requirements-lock.txt
.dev/storage-python/Scripts/python.exe scripts/desktop_probe/build_storage.py --output .dev/storage --work .dev/storage-work
python scripts/desktop_probe/build_postgres.py --source "C:/BuildTools/postgresql" --output .dev/postgres
./scripts/desktop_probe/build.ps1 -ManagedApplication -SubscriptionValidation -OutputDirectory .dev/desktop
python scripts/desktop_probe/assemble_application.py --desktop .dev/desktop --storage .dev/storage/Qiban.Storage --postgres .dev/postgres --qq-runtime .dev/qq --speech .dev/speech --output dist/Qiban-1.3.1
python scripts/desktop_probe/installer/build_installer.py --app dist/Qiban-1.3.1 --output-dir dist/Qiban-1.3.1-Installer --iscc "C:/BuildTools/InnoSetup/ISCC.exe"
```

公开安装包使用 `--qq-support` 从已核验的本机资源复制 Node.js 和项目自己的适配组件，使用 `--speech` 打包语音。腾讯组件由用户从本机安装目录导入。自用构建可改用 `--qq-runtime` 指定完整的 QQ 组件目录。Windows 安装程序的清单记录每个文件和最终安装包的 SHA-256。个人微信收发使用 Linux 桌面桥接。

## 构建 Ubuntu 24.04 amd64 软件包

在 Ubuntu 24.04 amd64 使用 Python 3.12 和 `dpkg-deb`，从仓库根目录执行以下命令。第一步将依赖解析为 Linux wheels，第二步从本地 wheels 和仓库源码构建。安装时使用 Ubuntu 提供的 GTK、AT-SPI 和 X11 系统库。

```sh
python3 -m venv .dev/deb-build-env
.dev/deb-build-env/bin/pip wheel -r platforms/linux/bridges/requirements.txt -w .dev/deb-wheels
.dev/deb-build-env/bin/python platforms/linux/package/build_deb.py --wheels .dev/deb-wheels --output dist
```

## Windows 1.1.0 引入的角色运行机制

桌面后台从 `storage_worker.py` 建立 `DesktopRuntime`。已获准的 QQ、B 站公开回复与私信以及会客室消息，经 `Companion.handle` 进入 `RoleRuntime.react`。模型可以在收到消息的这一轮回复当前会话，也可以通过 `message.reply` 选择一个或多个有权联系的会话。选择其他会话时只提交目标，后台为每个收件会话分别检索资料、生成正文并记录投递结果。Linux 个人微信桥接在已配对的会话回复原事件。

模型可以等待新消息、设置下次唤醒时间或结束事项。闹钟只约定时间，角色醒来后再决定是否发消息以及发给谁。连续唤醒且没有新进展时，后台逐步延长间隔，最终等待新输入。此前已保存的提醒继续沿用原 ID、许可和投递账本。B 站公开探索在定时唤醒中选择工具，收藏、视频和公开资料使用各自的账号权限。管理员可在「任务与记录」停止事项，在「人物与记忆 → 资料共享」查看或更正片段的受众。投递回执不明时，后台停止该次投递的重试。

后台隐私审查使用已配置的模型和同一额度，在独立任务中领取所属账号的短片段。更换收件人会重新取材并校验来源版本和受众，已更正或撤回的片段会使旧投递依据失效。适用群成员及受邀活动由服务端判定。

## 回复调用与归档分级

1.1.1 的最简回复方案只生成正文时调用模型 1 次，启用「白话润色」后再调用 1 次。后台资料分级独立运行，也会使用同一模型预算。一条消息可以同时对应带有实际发言者的原始事件和可单独编辑的会话归档，两份资料可能各触发一次分级。

对会话归档（`conversation_turns`），分级输入只取消息正文和附件标题。会话标识、收发方向、来源引用等路由信息由本地程序用于追溯来源和校验访问权限。升级改变了归档分级输入的版本，后台会在原有资料授权和模型预算内分批复审旧版本的归档。[分级输入与版本](../src/companion_core/privacy.py) · [后台审查与预算检查](../src/companion_core/privacy_review.py)

私密成长记录（`interaction_growth`）使用分级输入版本 `growth-content-1/`。只审查情绪标签及原因、兴趣名称、性格特征、表达习惯、意见、反思和经历正文。这些字段都没有文字时，后台在本地完成该项审查，模型调用为 0 次。旧成长记录与会话归档按相同规则分批复审，沿用原有资料权限和模型预算，并保留对同一资料版本手动收窄的可见范围。

## 测试和公开源码

在独立测试库设置 `COMPANION_TEST_DATABASE` 和 `COMPANION_REQUIRE_POSTGRES=1` 后，可执行以下合成回归。

```powershell
python -m pytest -q tests_postgres/test_windows_generic_actions.py tests_postgres/test_windows_role_matters.py tests_postgres/test_windows_fragment_review.py tests_postgres/test_windows_role_upgrade.py
```

项目的 Windows 验证流程见 [GitHub Actions 配置](../.github/workflows/tests.yml)。数据库集成测试使用独立测试实例。前端浏览器检查位于 `scripts/desktop_probe`。

```powershell
python scripts/prepare_release.py
python scripts/prepare_release.py --output .dev/releases/qiban-1.3.1
```

发布工具导出经审查的源码、使用文档、许可与美术素材。公开仓库保留当前用户指南和模型参考表。原始测试记录、交接文档和完整安装包存放在本机。

## 隐藏的单次回复计时

详细计时默认关闭，没有前端按钮。普通回复保留原有摘要记录；开发者显式调用后台后，才采集指定平台的下一次回复。一次只允许一个采集请求，10 分钟没有触发就失效；完成、失败或取消的回复均消耗这次请求，不会继续采集后续回复。

应用后台运行时，在应用目录执行（开发版与安装包共用同一入口）：

```powershell
$profileConfig = Join-Path $env:LOCALAPPDATA 'Qiban\Profile\data\installation\storage-config.json'
.\resources\storage\Qiban.Storage.exe --config $profileConfig --developer-reply-timing arm --timing-platform qq
.\resources\storage\Qiban.Storage.exe --config $profileConfig --developer-reply-timing report
.\resources\storage\Qiban.Storage.exe --config $profileConfig --developer-reply-timing cancel
```

`arm` 只开启计时，不启动平台、不发送消息。平台可选 `qq`、`wechat`、`bilibili`、`local`。源码调试时可用 `python scripts/desktop_probe/storage_worker.py` 替代后台程序路径。入口沿用当前 Windows 用户的凭据库和个人资料代次，不启动第二个数据库或模型后台。

报告为 JSON，最多保留最近一次报告、256 个计时区间，不含消息正文、账号、模型输入输出或异常原文。`analysis` 给出总耗时、各主阶段占比、最慢主阶段和未单独归类的时间。`spans` 中 `parent` 表示父阶段，`start_ms` 为相对开始时间，`duration_ms` 含子阶段，`self_ms` 扣除子阶段区间的并集；父子耗时不能直接相加，平行任务的总工作时间也不能当作墙钟时间。超出区间上限时 `limited` 为真。

`reply.total` 从回复处理入口开始，包括会话锁等待、上下文、模型、保存、平台发送和回执。平台轮询、合并等待和入站网络传输发生在计时开始之前。

历史工具实际调用 Codex App Server 时才查找本机 Codex CLI。这条历史路径的 `model.total` 包括准备、进程启动、初始化、请求与等待、结果校验及清理。未单独标记的清理等耗时计入 `self_ms`。`model.request_and_wait` 记录应用观测到的服务往返时间，其中的服务端排队与推理用时无法拆分。详细计时仅适用于开启后采集的回复。
