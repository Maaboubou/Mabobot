# Mabobot

Mabobot 是运行在 Windows 上的本地微信自动化与 AI 助手。它使用内置 `mabowx` 连接微信，并提供 Web 控制台、AI 助手、插件、模型路由、聊天档案与文件处理能力。

当前版本：`4.4.0`

## 启动

运行前请准备：

- Windows 10/11 与可交互的桌面会话；
- 已安装并登录的微信 4.1 客户端；
- 可访问 Python、Microsoft 与 PyPI 官方下载源的网络；
- 如需 Codex 助手，可在配置向导中准备 WSL 与 Codex CLI；模型可使用 ChatGPT 账号，或第三方 Responses 兼容接口。WSL 安装可能需要管理员权限、重启电脑及创建 Linux 用户。

使用 Git 获取项目：

```powershell
cd C:\Users\你的用户名
git clone https://github.com/Maaboubou/Mabobot.git
cd Mabobot
.\START.bat
```

也可以从 GitHub 下载 ZIP，完整解压后双击根目录的 **`START.bat`**。

无需提前安装 Python。首次启动发现缺少 64 位 Python 3.11/3.12 或 Microsoft WebView2 Runtime 时，会先列出组件并征得确认，再从官方源下载、验证数字签名并安装到当前用户。随后会自动创建 `.venv`、安装项目依赖，并生成本机 `.env`。准备完成后会打开 Mabobot 桌面面板，微信 Bot 与 Web 服务会按原有流程自动启动。

首次打开会显示配置向导，依次引导 AI 环境、模型配置和功能组件安装。浏览器、媒体和文件处理工具可按需安装，下载失败后可在向导中重试，不会阻止进入桌面面板。向导支持“稍后配置”，会保存当前位置；可从 **设置 → 配置向导** 继续，完成后也可重新打开。微信只需自行打开并登录。详见[配置向导与首次安装](docs/SETUP_WIZARD.md)。

日常使用只需要这一个入口。面板中可以：

- 统一启动、停止或重启微信 Bot 与 Web 服务；
- 打开 Web 控制台并查看实时日志；
- 检查或修复本地运行环境；
- 开启“随 Windows 登录启动”；
- 按需开启“启动前自动确认微信登录”。
- 配置全局紧急停止快捷键，默认使用 `Ctrl+Alt+F12` 停止微信操作和托管服务。

首次关闭桌面窗口时，可选择“最小化到系统托盘”或“停止服务并退出”，并记住选择。之后可在“设置 → 窗口行为”中修改关闭方式。

**临时暂停**　关闭 Web 控制台右上角的「消息处理」，微信监听、自动回复、消息插件和定时推送会暂停，控制台与模型进程保持在线。开关状态在重启后保留。重新开启后会恢复已配置的监听，旧回复不会补发，定时任务沿用各自的补跑规则。已经提交给微信的消息无法撤回。需要停止 Bot 进程时，在旁边的「重启」菜单里操作。

**附件发送**　微信出现匹配的本方上传气泡后，机器人立即放行后续消息，不等待上传完成。日志中 `submitted` 表示已提交给微信，`confirmed` 表示看到稳定的已发送气泡。两者都不代表对方已收到。后续上传失败需要在微信中查看，机器人不会自动重发。

**排查附件慢**　在日志里选择 mabowx，按事件 `mabowx.send_confirm` 筛选。附件记录包含文件大小、视频规格、首次匹配、锁等待及提交回执耗时。用同一个 `request_id` 搜索 Web 和微信 Bot 日志，可以对照发送排队与整体耗时。

默认地址：

- Web 控制台：<http://127.0.0.1:8888/>
- Web 健康检查：<http://127.0.0.1:8888/health>
- 微信 Bot 健康检查：<http://127.0.0.1:5555/health>

> Web 控制台默认没有独立登录，只应在可信本机或 Tailnet 中使用，不要把端口直接暴露到公网。

## 开始使用

1. 在 **AI 运行中心 → 回复账号** 中创建或选择默认 Profile，确认引擎可用。
2. 保持微信在线，进入 **聊天管理** 添加群聊或私聊，开启消息接收和需要的功能。
3. 在 **AI 回复** 选择账号和角色。只想调整一个群的语气时，点「复制调整」，试用后创建副本，再保存聊天设置。
4. 在 **助手与角色** 维护共享的角色和接话判断，在 **模型与路由** 指定辅助任务的模型。
5. 从 **概览** 查看服务状态。需要排查具体问题时打开 **运行日志** 或 **用量与调用 → 调用记录**。

[Web 控制台 V2](docs/WEB_CONSOLE_V2.md) 支持用 **Ctrl + K** 或 **⌘ + K** 搜索功能。手机端打开主导航后点「搜索功能」。侧栏的小圆点提示有未保存的编辑。

大部分设置都在 Web 控制台中完成。`.env` 用于端口、运行参数和外部服务凭据；未使用的项目可以留空。

公开版包含聊天记录、翻译助手、Magnet Check、菜单翻译、Summary Plus、Weekly、中国银行汇率、电子书下载、图像编辑和游戏发售日历 10 个插件。翻译助手支持每聊天双语／三语、提示词与模板，启用前请先在模型配置中分配翻译模型。

可以在聊天中说“每天九点整理 AI 新闻发到本群”来创建计划任务，随后用“以后只要五条并附原文链接”改进任务。在 Web 的“计划任务”页面可统一编辑、暂停、执行、查看结果与恢复历史版本。详见[计划任务使用与运行规则](docs/SCHEDULED_TASKS.md)。

AI 助手可在群聊回复时自主选择需要提醒的成员，调用 `wechat.mention_reply` 后，首段回复会带真正的微信 @。支持多人、群昵称与联系人备注差异；找不到或无法唯一定位成员时取消发送，不会退化为普通的“@昵称”文字。

在“创作服务 → 音乐与视频”绑定项目 Chrome 中的 Google Flow Music 和 Google Flow，选择允许的聊天并设定积分使用比例。可以直接说“写首歌，再把对应的 MV 做出来”。详见[音乐、视频与本地剪辑](docs/MUSIC_VIDEO.md)。

在“创作服务 → 图片生成”管理图片 API 渠道、模型与备用顺序，支持聊天及插件分别设置、参考图编辑、动图合成，以及已生成图片的继续编辑和恢复重发。升级后默认继续使用 Codex 内置生图；API 渠道需自行配置并启用。详见[图片生成](docs/IMAGE_GENERATION.md)。

在“运维管理 → 终端”页面选择引擎及项目的 Codex / OpenCode Profile，可直接操作项目目录中的原生 CLI，支持 Codex 完整访问、多个会话、刷新后重连及 Tailscale Serve 远程访问。运行环境使用 Linux／WSL，需要 ttyd 1.7.0 或更新版本及 tmux。详见[终端接入](docs/TERMINAL.md)。

Codex / OpenCode 的独立安装、模型验证、任务路由和备份迁移见 [AI 引擎配置与迁移](docs/AI_ENGINES.md)。新路由需显式启用，已有 Codex 配置可继续使用。

真实密钥、Cookie、数据库、聊天记录和下载文件不要提交到 Git。运行数据主要位于 `data/`、`logs/` 和 `tmp/`。

## 开发与排障

`START.bat` 是唯一的用户启动入口。开发时仍可分别运行两个内部服务：

```powershell
.\.venv\Scripts\python.exe wx_bot.py
.\.venv\Scripts\python.exe start.py --host 127.0.0.1 --port 8888
```

运行测试（详见[测试分级与回归规范](docs/TESTING_POLICY.md)）：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q -m core          # 日常核心契约回归
.\.venv\Scripts\python.exe -m pytest -q -m "not legacy"  # 跳过重度历史 UIA 回归
.\.venv\Scripts\python.exe -m pytest -q                  # 发版前全量回归
```

需要远程访问时，请参考 [Tailscale Serve](docs/TAILSCALE_SERVE.md)。

## 架构

```text
START.bat
   ↓ 环境检查与首次安装
mabobot_launcher/                 独立桌面窗口、进程监管、托盘与登录启动
   ├── wx_bot.py + mabowx         微信监听、读取与发送（:5555）
   └── start.py + app/ + web/     应用服务与 Web 控制台（:8888）
```

主要目录：

```text
mabobot_launcher/  桌面启动器及本地界面
app/               应用核心、AI 助手、服务与插件
mabowx/            微信 UI 自动化、选择器与消息模型
web/               Web 控制台
scripts/           安装、运维与文件工具
```

进一步说明：

- [内置图片与引用视频出处检索（Google Lens）](docs/google_lens.md)
- [图片生成、编辑与资产恢复](docs/IMAGE_GENERATION.md)
- [本机 Codex 终端接入](docs/TERMINAL.md)
- [插件开发规范（Manifest / Runtime API v2）](app/plugins/README.md)
- [每聊天插件配置与模板开发指南](docs/PLUGIN_CHAT_CONFIGURATION.md)
- [翻译助手配置说明](docs/TRANSLATION_CHAT_CONFIG_UPGRADE.md)
- [mabowx 与主程序边界](docs/MABOWX_BOUNDARY.md)
- [Web 控制台架构](docs/WEB_CONSOLE_ARCHITECTURE.md)
- [Codex Profile 配置与权限架构](docs/CODEX_PROFILE_ARCHITECTURE.md)
- [计划任务与聊天反馈改进](docs/SCHEDULED_TASKS.md)
- [刘局如何组合能力](docs/ASSISTANT_CAPABILITIES.md)
- [聊天档案与线程上下文](docs/CHAT_ARCHIVE_OPERATIONS.md)
- [模型用量与计价](docs/LLM_USAGE.md)
- [测试分级与回归规范](docs/TESTING_POLICY.md)
- [安全策略](SECURITY.md)

项目主体使用 [MIT License](LICENSE)，内置第三方代码许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 备份、存储与日志

- [系统备份与恢复](docs/BACKUP_RESTORE.md)
- [存储空间管理](docs/STORAGE_MANAGEMENT.md)
- [日志标准](docs/LOGGING_STANDARD.md)
