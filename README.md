# 栖伴 Qiban

栖伴是一套研究长期对话行为的开源陪伴系统。跨会话交流有两个不同的问题：角色能否记得一条信息，以及它此刻向谁说话、可以引用哪部分信息。栖伴分别记录原始事件、从事件中形成的记忆，以及对特定受众的使用范围。模型据此决定如何回复、是否联系另一会话，或在何时结束一件事。

![栖伴桌面端的像素小屋，分别呈现春日上午和冬季夜间的状态。](output/design-art/room-static-v1/readme-room.webp)

## 运行形态

首次在服务器部署，可按[Ubuntu 24.04 从源码安装与使用](docs/LINUX_INSTALL.md)构建软件包、初始化角色资料、配置 Windows 远程工作台，并用自有会话核对平台收发。

| 组件 | 1.3.1 提供的入口 |
| --- | --- |
| Windows 个人版 | WebView2 桌面、会客室、QQ、哔哩哔哩、上下文工作台与本机 PostgreSQL。支持管理记忆、视频学习记录与备份。[安装与首次使用](docs/GETTING_STARTED.md) |
| Ubuntu 平台桥接 | Ubuntu 24.04 amd64 软件包。官方 QQ 和个人微信通过用户级服务运行，在私有虚拟显示中收发已配对会话的文本。哔哩哔哩通过共享连接器处理私信和评论回复。关闭管理终端后，Linux 仍持有平台进程与动作账本。[安装与配置](platforms/linux/bridges/README.md) |
| Linux 后台与 Windows 远程控制台 | Windows 工作台可经 SSH 操作 Linux 用户的资料和任务。运行状态与投递记录归 Linux 服务持有，断开管理连接后后台继续运行。独立状态窗口仍支持只读账号。[Ubuntu 后台](platforms/linux/README.md) · [远程控制台](platforms/windows-remote/README.md) |

群聊、语音和到期提醒的可用范围取决于运行角色的主机及其平台连接器。[Windows 与 Ubuntu 功能对照](docs/GETTING_STARTED.md#双端功能对照)

## 对话记忆与人物档案

原话、摘要和人物事实分别存储。Windows 与 Ubuntu 共用历史检索模块，在当前会话有权读取的历史中结合关键词匹配与本地向量检索，找回措辞不同但含义相近的片段。群聊片段保留发言者；用户明确更正一项事实时，系统记录来源、生效时间和它替代的旧版本。这样既能回答“现在怎样称呼我”，也能追溯这一称呼从何而来。[历史检索](src/companion_core/hybrid_history.py) · [时序事实](src/companion_core/temporal_facts.py)

本人认可的称呼和多位群友实际使用的称呼可以同时成立。检索时，系统先核对来源和当前受众，再把可用称呼及依据呈给模型。模型可以选其一，也可以省略称呼。同一人在另一个群中的资料范围单独判断。[称呼档案](src/companion_core/address_profile.py) · [受众与来源核对](src/companion_core/privacy.py)

## 上下文、行动与投递

上下文工作台将当前来信、人物设定、历史、工具和润色等组织为可编辑的模块。Windows 与 Ubuntu 使用同一套编译逻辑，各自保存当前生效的方案。使用者可以关闭可选层，查看组合后的提示词、各阶段的输入结构和输出合同。最简方案生成一次正文。开启白话润色后，模型再处理一次草稿，收件人只收到定稿。资料分级属于独立的后台工作。[回复管线](src/companion_core/reply_pipeline.py) · [请求预览](src/companion_core/reply_preview.py)

角色使用普通会话消息和定时唤醒来组织多轮行动。选定收件人后，系统按照该收件人的可见范围重新组装材料。数据库分别记录模型的决定、连接器的实际提交和平台回执。发送后丢失回执时，系统保留结果不明状态，重启后按原动作编号核对，避免重复发送。[事项执行](src/companion_core/matter_runner.py) · [投递账本](src/companion_core/delivery.py)

## 学习材料

聊天中的表达经验可以从获准会话中归纳，供后续回复参考。视频学习则以上游材料为依据。哔哩哔哩模块优先读取可用字幕，启用相应媒体组件后，可对选定片段转写或抽样画面。学习记录保存视频来源和实际覆盖的片段，使用者可以核对一次归纳依据的是哪些内容。[表达学习](src/companion_core/expression_learning.py) · [视频材料处理](src/bili_assistant/video_material.py)

## 数据与验证范围

个人资料、会话账本和备份保存在运行栖伴的机器上。使用云模型时，本轮选入的上下文会发送给模型服务。Windows 个人版通过应用自己的授权直接请求 Responses。订阅授权的适用范围见使用指南。[模型接入与授权](docs/GETTING_STARTED.md) · [使用与隐私声明](docs/桌面声明.md)

Ubuntu 的核心回归使用合成联系人、模型和接收端，可重复检验撤权、重启和重复收件。真实账号另行核对过 QQ 设备自聊、微信文件传输助手、哔哩哔哩私信和楼中楼的双向文本到达。QQ 与微信普通好友须在具体账号上逐一配对，群聊和附件尚未接入 Linux 桌面桥。Linux 平台桥的持续收件与真实云模型的无人值守回复属于不同的验证范围。[桥接范围](platforms/linux/bridges/README.md) · [合成会话验收](platforms/linux/core/README.md)

## 发行与许可

Windows 安装程序、Ubuntu 软件包和校验和由 GitHub Releases 分发。[发行包](https://github.com/j169476/qiban/releases) · [版本说明](docs/RELEASE_NOTES.md) · [构建方法](docs/DEVELOPMENT.md)

开发者为 Ning_Yi和ta的龙娘。栖伴自有代码采用 MIT 许可，随附的第三方组件遵循各自的许可条款。[项目许可](LICENSE) · [第三方许可](THIRD_PARTY_NOTICES.md)
