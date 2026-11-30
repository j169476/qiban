# Ubuntu 24.04 合成会话与 PostgreSQL

第二阶段在单个本机 Ubuntu 24.04 容器中运行后台、OpenSSH 和 PostgreSQL 16。三个进程共用 2 CPU、4 GiB 的 cgroup 预算。PostgreSQL 有独立持久卷，仅接受 Unix socket 的本机 peer 认证。应用以非超级用户 `qiban` 访问 `qiban_synthetic`。每个环境分别生成客户端密钥、主机密钥和共享存储加密密钥。

## 从零复跑

在活动仓库根目录的 PowerShell 中执行。构建会准备基础状态镜像，然后构建合成会话镜像。默认实例名为 `qiban-linux-core-round2`，SSH 端口为 22452。以下命令使用独立名称和端口，便于复核时自行重启。

```powershell
$core = 'platforms/linux/core/core_lab.py'
python -B $core build
python -B $core --name qiban-linux-core-review up --port 22453
python -B $core --name qiban-linux-core-review status
python -B $core --name qiban-linux-core-review accept
```

`status` 使用 Windows OpenSSH、测试专用私钥和固定的主机公钥，普通 Windows 终端可读。`up` 输出连接文件路径所需的信息，配置保存在 `.dev/linux-status/<实例名>/endpoint.json`。本机 Docker 控制台可用下面的命令独立核对主机指纹。

```powershell
docker exec qiban-linux-core-review ssh-keygen -lf /var/lib/qiban-hostkey/ssh_host_ed25519_key.pub
python -B $core --name qiban-linux-core-review database
python -B $core --name qiban-linux-core-review counters
```

完整验收在所选实例中改变合成会话授权、写入合成消息并重启容器一次。完成后撤销这一会话的授权。报告写入 `.dev/linux-status/<实例名>/core-acceptance.json`。同一实例可再次执行，断言以累计计数的本次增量为准。验收时应由一次运行独占该实例的消息投放与授权变更。

## 实际业务路径

本机控制器将内置合成输入写入 PostgreSQL 队列。后台进程独立领取，调用共享的 `events.ingest` 和 `Companion.handle`。核心构建会话上下文，校验确定性模型的结构化输出，并通过 `Companion.dispatch` 记下动作与结果。适配器使用共享的 `ReplyAuthorizations` 校验入站时固定的授权版本，在最终投递时持有与撤权相同的锁。合成收件端通过独立数据库连接提交收件记录。

合成适配器使用 QQ 私聊和群聊的共享权限结构，收件对象限于内置的测试用户及两个测试群。群授权绑定群号，发言者单独保留。状态快照中的 QQ、微信、B 站和会客室均显示未接入。默认模型为确定性测试实现，历史检索使用共享核心的词法回退。

在专用合成实例上，`preview` 展示当前方案的私聊请求结构，来信正文以占位符表示。`send trace` 将固定来信“刚才有人问「你周五回成都？」我还没定。”投放到后台。后台处理结束后，`inspect` 的 `requests` 按顺序列出实际送入本地模型的 `request`、原始指令、资料、输出结构和模型答复，`received_text` 来自独立收件账本。普通角色请求与 Windows 共用消息构造器。非空指令放在第一条 `developer` 消息，当前资料和图片放在随后的 `user` 消息。指令为空时只发 `user`。这个本地模型可以验证请求形状，云端缓存和推理用量需单独实测。

```powershell
python -B $core --name qiban-linux-core-review grant
python -B $core --name qiban-linux-core-review preview
$sample = python -B $core --name qiban-linux-core-review send trace | ConvertFrom-Json
python -B $core --name qiban-linux-core-review inspect $sample.message
```

本机群聊测试先给目标群授权，再指定本条消息的发言者。可选的 `--mention synthetic-blue` 表示已由合成传输核对的群成员提及。另一个测试群为 `synthetic-other-room`，使用独立授权和收件记录。

```powershell
python -B $core --name qiban-linux-core-review grant synthetic-room
$msg = python -B $core --name qiban-linux-core-review send trace synthetic-room --sender synthetic-peer --text 'Is everyone here?' | ConvertFrom-Json
python -B $core --name qiban-linux-core-review inspect $msg.message
python -B $core --name qiban-linux-core-review revoke synthetic-room
```

需要独立模拟模型时，可在专用验收实例内以工作进程用户启动本地 Unix socket `/run/qiban/fixture-model.sock`（权限 `0600`）。每次连接接收一行 UTF-8 JSON，包含阶段 `stage` 和实际角色请求 `request`。模拟模型返回一行符合该请求输出结构的 JSON 决定，后台照常检查权限和投递。测试结束应关闭并移除此 socket，以恢复内置模型。

验收逐条核对以下事实。

1. 成功回复的正文摘要、收件对象、收件端回执能和核心动作账本对应。相同消息重放后，模型调用和收件记录均未增加。
2. 已经进入模型处理的消息，在处理期间撤权后产生零投递。撤权后新来的消息止于入站校验。重新授权后，旧消息携带的旧版本继续失效。
3. 收件端已经提交但回执丢失时，核心保留 `uncertain`。重新启动后重放，收件端仍只有一条记录。
4. 另一条消息在收件端已提交、核心仍为 `dispatching` 时重启。后台核对旧代次动作和同版本原消息，直接完成原工作项。动作保留不确定结果，模型判断和收件次数都应保持为一。

SSH v1 的 `progress` 统计文档索引任务。第二阶段的 `runtime.status` 另外提供可选的 `synthetic_dialogue`，其中 `backend` 为 `postgresql`，`mode` 为 `synthetic`。五项累计计数依次为 `confirmed`（已确认）、`uncertain`（回执不明）、`submissions`（收件端实际提交）、`denied`（被拒输入）和 `replays`（识别为重复的输入）。

## 核对逐收件人投递

下面的命令创建两个独立的合成私聊，再从原会话投放一件事项。默认方案下，后台先处理来信，然后通过共享事项调度依次为蓝组生成问句、为绿组生成转告。每名收件人各有一次 `reply.compose` 调用，可以选择沉默。自定义来意模板会使用 `reply.purpose` 和 `reply.draft` 两个阶段，关闭来意后直接成文，开启润色后增加独立的 `reply.polish`。

```powershell
$lab = 'qiban-linux-core-review'
foreach ($target in 'synthetic-peer', 'synthetic-blue', 'synthetic-green') {
    python -B $core --name $lab grant $target
}
python -B $core --name $lab send anchor synthetic-blue
python -B $core --name $lab send anchor synthetic-green
$route = python -B $core --name $lab send route | ConvertFrom-Json
python -B $core --name $lab inspect $route.message
python -B $core --name $lab role-log
```

后台异步处理，可再次执行最后两条命令。默认方案完成后，`inspect` 的两条正文、收件目标和各自独立回执按收件先后排列。`role-log` 列出事项状态、调度阶段及其实际请求和答复，每次最多读取 100 次调用，可将上一页最后的 `seq` 作为下一次命令的参数。用 `target synthetic-blue silent` 或 `target synthetic-blue lost` 可以分别复验静默和收件已提交但回执不明，再用 `target synthetic-blue confirm` 恢复正常行为。

本机合成的 `send anchor` 和 `send route` 也支持 `--text`，可投入最多 1,000 字的测试来信。排练样例可以先问房间、再转告携带谱架的消息，并在收到房间回复后转回原会话。`role-log` 中的 `matter_material[].speaker` 显示收件侧模型实际得到的发言者。要核对收件人可知的称呼，先提供该收件人有权看到的本人称呼依据。合成模型只用于核对请求、投递和回执，陌生题目的语言表现需要另行实测。

`pause` 停止合成角色，SSH 状态和文档索引继续运行。`resume` 显式恢复。角色停止时新来信留在队列中。已提交且回执不明的投递保留原账本；重启后，正在处理的事项可能要等原有五分钟领取期限到期，才能核对原回执。

## 逐步核对与生命周期

```powershell
python -B $core --name qiban-linux-core-review grant
$sent = python -B $core --name qiban-linux-core-review send confirm | ConvertFrom-Json
python -B $core --name qiban-linux-core-review inspect $sent.message
python -B $core --name qiban-linux-core-review replay $sent.message
python -B $core --name qiban-linux-core-review revoke
python -B $core --name qiban-linux-core-review restart
python -B $core --name qiban-linux-core-review stop
```

`preview`、`send`、`grant`、`revoke`、`inspect` 和生命周期操作通过本机 Docker 控制台执行。SSH 连接只允许协商和读取状态。停止容器会保留三个命名卷。再次 `up` 可核对原安装、主机指纹与持久任务账本。第一阶段的联调环境继续使用自己的容器、凭据和数据卷。
