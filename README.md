# Open-XiaoAI · Windows 智能语音版

让改造后的小爱音箱通过 Windows 电脑识别语音、播放家庭曲库、与 AI 对话。默认在本机运行 **Open-XiaoAI Bridge + Voice Gateway + Hermes Agent**，用 **Songloft** 管理音乐。无需 Docker、WSL、Home Assistant 或 MIoT 插件。

[首次安装](#首次安装) · [管理中心](#管理中心) · [音箱接入](#音箱接入) · [语音点歌](#语音点歌) · [端口与自检](#端口与自检) · [常见问题](#常见问题) · [Docker 部署](#docker-版本使用说明)

**已经安装？** 双击 [center.bat](deploy/windows/center.bat) 打开 [本机管理中心](http://127.0.0.1:59420/)。如果启用了曲库但未设置联动，先启动 Songloft。服务未运行时点「全部启动」，已就绪则无需重复启动。

**还没有改造音箱？** 可以先安装、验证服务连接、检索曲库。电脑不会自动充当音箱；真实唤醒、语音控制和音箱播放需要完成[设备改造](docs/flash.md)与[局域网接入](docs/windows-deploy.md#端口与真机接入)。

## 先选语音模式

| 你的目标 | 管理中心选择 | 本机语音进程 | 正常状态 |
| --- | --- | --- | --- |
| 家庭曲库点歌、本地识别、自选对话模型 | **本地智能（默认）** | Hermes、Voice Gateway、Bridge | 3 / 3 |
| 使用小智官方智能体 | 小智 AI 官方云 | Bridge | 1 / 1，另看「小智已连接」 |
| 已有兼容小智协议的服务器 | 自定义小智服务端 | Bridge | 1 / 1，另看「小智已连接」 |

管理中心和 Songloft 单独显示，不计入就绪数。外部模式只减少运行中的本机进程，首次安装仍使用同一套 Windows 安装脚本。

- **想换大模型**：保留本地智能模式，在「Hermes Agent · 对话模型」选择 DeepSeek 官方或 OpenAI 兼容的 Chat Completions 服务。语音在本机识别，但使用云模型时，对话和工具结果可能发往模型服务商。
- **想换语音服务器**：在「小智 · 语音服务模式」切换。官方云和自建服务接收唤醒后的语音，使用小智 WebSocket v1 协议，不能填大模型 API 地址。两种模式都可保留网页曲库检索，但不会自动调用本机 Songloft 点歌。[查看绑定、地址与令牌说明](docs/windows-deploy.md#小智语音服务模式)

## 首次安装

### 1. 下载与准备

实测环境：Windows 10 IoT Enterprise LTSC 2021 x64（19044）。以下为验证时的版本，不是最低版本要求。Windows 整合版基于上游提交 `7fcce9e` 修改，尚未单独发布版本号。

| 组件与下载入口 | 实测版本 | 安装方式 |
| --- | --- | --- |
| [Git for Windows](https://git-scm.com/download/win) | 2.50.0.windows.2 | 安装 x64 版，用于获取源码和安装依赖 |
| [Python](https://www.python.org/downloads/windows/) | 3.10.11 | 安装 64 位版，包含 pip、venv，勾选加入 PATH；用于引导安装 |
| [PowerShell 7](https://learn.microsoft.com/zh-cn/powershell/scripting/install/installing-powershell-on-windows) | 7.5.2 | 选 Windows x64 MSI，命令为 `pwsh`，不是系统自带的 5.1 |
| [Songloft 发布页](https://github.com/songloft-org/songloft/releases/tag/v2.13.17) · [最新完整版](https://github.com/songloft-org/songloft/releases/latest/download/songloft-windows-amd64.exe) | v2.13.17 | 使用曲库时单独安装 Windows x64 完整版；已有实例可复用 |
| [网易云音乐插件](https://github.com/jornihe/songloft-netease-music) | 1.7.0 | 可选，在 Songloft 内安装并登录 |
| [Hermes Agent](https://github.com/NousResearch/hermes-agent) | 1.1.2 | 安装脚本复用已有官方程序，缺少时自动安装稳定版 |
| [Open-XiaoAI Bridge](examples/xiaozhi/) · [Voice Gateway](deploy/voice-gateway/) | 桥接包 1.0.0；网关随源码 | 仓库内置，安装脚本自动构建并准备独立环境 |

装好前三项后，重新打开 CMD，确认 `git --version`、`python --version`、`pwsh --version` 均可运行。从**本仓库**的 Code 菜单克隆或下载 ZIP 并解压。下文路径均相对于仓库根目录。

### 2. 安装 Windows 服务

1. 双击 [deploy/windows/install.bat](deploy/windows/install.bat)。首次安装需联网，建议预留数 GB 空间。
2. 等待显示 `Installation complete`。脚本为管理中心、网关和桥接创建独立 Python 3.12 环境（实测 3.12.16），准备 Opus、SenseVoiceSmall、KWS、Silero VAD 和 Rust GNU 工具链，编译发布版桥接。[安装位置与依赖](docs/windows-deploy.md#安装位置与实测依赖)
3. 双击 [deploy/windows/center.bat](deploy/windows/center.bat)，进入「配置管理」。**安装完成不等于服务已启动**，先保存下面的设置。

### 3. 接入曲库或跳过音乐

**只试语音对话**：关闭「启用 Songloft」并保存，直接进入下一步。此时不启动音乐接口，也不会自动改为扫描电脑目录。

**使用家庭曲库**：

1. 按 [Songloft 官方说明](https://github.com/songloft-org/songloft#readme) 或 [Windows 启动示例](docs/windows-deploy.md#songloft) 设置管理员账号、强密码和音乐目录。打开 [Songloft 网页](http://127.0.0.1:58091/)，扫描曲库，先试播一首自有歌曲。已有实例不要重复启动。
2. 在 Songloft 的「设置 → 永久访问 Token」为本项目创建专用令牌。回到管理中心，在「Songloft · 曲库与检索」填写实例根地址和令牌。地址不要追加 `/api/v1`，令牌不要附加 `Bearer` 前缀。
3. 点击「保存配置」→「验证已保存的令牌」，在按钮下方查看结果。自有 WebDAV 还需按 [Songloft 指南](docs/songloft.md) 设置来源标识，参考[曲库配置模板](deploy/xiaozhi/.env.example)。
4. 可选：在 Songloft「设置 → 导航与插件 → ⋯ → 商店」安装网易云音乐插件，登录并同步歌单。管理中心可开启「网易云同步歌单」和「未命中时联网检索」，实时检索默认关闭。

### 4. 配置对话并启动

- **本地智能**：需要对话时，在「Hermes Agent · 对话模型」填写 [DeepSeek 密钥](https://platform.deepseek.com/api_keys)，或选择 [OpenAI 兼容服务](docs/windows-deploy.md#hermes-对话模型) 并填写基础地址、模型 ID 和对应密钥。本机免密服务可留空。默认 DeepSeek 模式没有密钥也可先验证曲库和音乐工具。云端推理可能产生费用。
- **小智官方云**：使用预设地址和独立设备 ID，首次连接如有验证码，请按语音提示到 [小智后台](https://xiaozhi.me/) 绑定设备。
- **自定义小智**：填写小智 WebSocket 地址，可选 OTA 地址、访问令牌及设备 ID。公网使用 WSS / HTTPS。只连接可信服务器。

保存后回到「运行概览」点「全部启动」。如果服务已运行且提示配置待生效，请在空闲时点「全部重启」。首次启动 Hermes 可能需要几分钟。

## 管理中心

[管理中心](http://127.0.0.1:59420/) 只允许本机访问。概览显示进程、CPU、内存、运行时间、曲库与音箱连接；点服务行的「配置」可直接跳到对应设置。

| 要做什么 | 如何操作 |
| --- | --- |
| 设置唤醒词 | 「Open-XiaoAI Bridge → 配置」逐条增删，保留 1–16 个。可恢复默认词、调整退出词、静音超时和唤醒阈值。保存后全部重启 |
| 验证连接 | 在对应配置卡片点击验证，结果显示在按钮下方。模型检查只查模型列表；小智检查只验证连接，不发送语音 |
| 调整识别与播报 | 本地模式在 Voice Gateway 设置识别线程和小爱原生语音或 Edge 在线合成。使用 Edge 会把播报文本发往云端 |
| 查看问题 | 「运行日志」查看脱敏事件。完整日志可能含对话和设备信息，不要直接公开 |
| 停止服务 | 「全部停止」只停本项目语音进程，不退出管理中心或 Songloft。关闭浏览器也不会停服务 |

### 登录自启与故障恢复

1. **可选曲库联动**：在「配置管理 → Songloft · 本机启动」点击「选择启动脚本…」，选择与 `songloft-windows-amd64.exe` 同目录、可信且无需交互的 `start.bat`。开启「联动启动 Songloft」并保存。远程曲库不使用此功能。[联动要求与排障](docs/windows-deploy.md#联动启动-songloft)
2. **启用登录自启**：在「运行概览」开启「登录 Windows 后启动」。只需一个当前用户快捷方式，不要再添加重复任务。它在用户登录后运行，不是无人登录时的系统服务。
3. **按需开启恢复**：语音服务和 Songloft 分别设置，管理中心运行时各最多连续尝试 3 次，稳定 5 分钟后重置。手动停语音会暂停语音恢复；维护曲库前请先关闭「Songloft 退出后恢复」并保存。

登录顺序：**管理中心先上线 → 按需复用或启动 Songloft → 本地模式启动 Hermes、Voice Gateway → 启动 Bridge**。外部模式跳过 Hermes 和 Voice Gateway。联动等待约 90 秒，曲库异常时仍可在管理中心排查。

不使用网页时可双击 [启动](deploy/windows/start.bat) / [状态](deploy/windows/status.bat) / [重启](deploy/windows/restart.bat) / [停止](deploy/windows/stop.bat)。[退出管理中心](deploy/windows/center-stop.bat) 不会停止其他服务。升级依赖前先退出中心，再停止语音服务。

## 音箱接入

只在电脑上验证服务时跳过本节。接入真机前，先完成[设备改造](docs/flash.md)，让音箱和电脑连接同一家庭网络，在路由器里查到**音箱 IP**。建议给两台设备都设置 DHCP 地址保留。

1. 打开[管理中心](http://127.0.0.1:59420/) → **音箱接入**，打开「启用局域网接入」，选择电脑连接家庭网络的网卡，填写音箱 IPv4。不要选 VMware 或 VPN 网卡。
2. 点击「检查配置」。首次使用点「配置 / 修复桥接规则」，确认 Windows 授权和规则范围后点「保存接入设置」。只允许指定音箱访问桥接的 TCP 4399，启用音乐时另加 4400。Hermes、语音网关及管理中心仅供本机访问，无需向音箱放行。
   若启用 Songloft 在线音箱播放，启动本机 Songloft 后再次检查配置，按第 4 步单独检查或修复其放行规则（默认 TCP 58091）。该端口也提供管理页面，仅对可信音箱 IP 授权，见[网络诊断与规则维护](docs/windows-deploy.md#网络诊断与规则维护)。
3. 回到运行概览，首次点「全部启动」，已有进程点「全部重启」。按[配套客户端说明](packages/client-rust/README.md#快速开始)安装音箱端程序，将页面复制的连接地址写入音箱的 `/data/open-xiaoai/server.txt`，启动客户端。地址里的 IP 是**电脑 IP**，不是音箱 IP。
4. 在概览中确认音箱 IP 和在线时间。手动测试通过后再设置音箱端自启，断电重启一次确认自动连接。Windows 登录自启不能代替音箱端自启。

遇到超时、换网卡、升级 Python 或需要撤销规则，查看[网络诊断与规则维护](docs/windows-deploy.md#网络诊断与规则维护)。

## 语音点歌

**推荐本地智能模式。** 唤醒音箱后说「播放〈歌手〉的〈歌名〉」「暂停」「继续播放」「下一首」。明确的音乐指令由网关直接交给桥接，不必等待大模型回答。

| 检索顺序 | 来源 | 音箱播放范围 |
| --- | --- | --- |
| 1 | 家庭本地曲库、自有 WebDAV | 支持匹配可播放的自有音频并加入队列 |
| 2 | 已同步网易云歌单 | 仅匹配歌曲信息 |
| 3 | 网易云实时检索（可选） | 仅匹配歌曲信息，检索词可能联网 |

只有前两层明确未命中才尝试联网。**Songloft 网页能播放，不等于桥接能播放。** 当前桥接不转发网易云平台音频。官方云和自建小智能返回语音，也不代表它们已获得家庭曲库控制能力。

## 端口与自检

| 模块 | 默认 TCP 端口 | 用途与检查入口 |
| --- | --- | --- |
| Windows 管理中心 | 59420 | [管理网页](http://127.0.0.1:59420/)，独立于语音服务 |
| Songloft | 58091 | [曲库网页](http://127.0.0.1:58091/) 和 API，以实例实际配置为准 |
| Hermes Agent | 8642 | 本地模式的对话 API `/v1`、[健康检查](http://127.0.0.1:8642/health) |
| Voice Gateway | 18000、18003 | 本地模式的语音 WebSocket `/xiaozhi/v1/` 和 [HTTP 健康检查](http://127.0.0.1:18003/health) |
| Open-XiaoAI Bridge | 4399、4400 | 4399 接收音箱连接；4400 提供[音乐状态](http://127.0.0.1:4400/music/status)、控制与家庭音频，仅启用音乐时监听 |

**不用音箱也能验证**：在「音乐测试」搜索一首家庭曲目的歌名，核对来源和匹配结果。搜索不改变播放队列；「电脑本地试听」只播放浏览器中选取的文件，不是音箱播放测试。

服务就绪且没有待重启配置时，在仓库根目录打开 CMD 执行只读自检：

```bat
deploy\windows\.runtime\gateway\Scripts\python.exe -X utf8 deploy\windows\smoke.py
```

本地模式检查服务及网关客户端；开启音乐时还检查 5 个 MCP 工具、曲库索引和实时检索开关。外部模式检查桥接和小智连接。自检不调用大模型、不播放音频，不能代替真实设备绑定与音箱验证。

默认仅监听 `127.0.0.1`。真机请按[音箱接入](#音箱接入)配置，切勿把管理或桥接控制端口映射到公网。

## 常见问题

| 现象 | 先检查 |
| --- | --- |
| 网页打不开 | 双击 [center.bat](deploy/windows/center.bat)，用本机 `127.0.0.1:59420` 访问；升级后按 Ctrl + F5 刷新 |
| Bridge 未就绪 | 检查 Songloft 网页、已保存令牌和扫描进度。暂时不使用音乐可关闭「启用 Songloft」后全部重启 |
| 服务就绪，但音箱未连接 | 在「音箱接入」检查监听、程序路径、网卡和规则，再核对音箱客户端是否启动、目标是否为电脑的 4399 端口 |
| 显示 1 / 1，但无法对话 | 确认语音模式，再看小智连接和绑定状态。1 / 1 只代表本机桥接就绪 |
| 本地模式能点歌但不能对话 | 检查模型名称、基础地址、密钥与服务商额度。模型列表可访问不保证模型可对话或调用工具 |
| 修改配置后效果没变 | 确认已经保存，按提示「全部重启」。不要直接改 `.runtime` 下自动生成的文件 |

更多：[本机配置位置](docs/windows-deploy.md#本机配置) · [排障与回滚](docs/windows-deploy.md#排障与回滚) · [Songloft 接入](docs/songloft.md)。请勿提交 `.env`、`settings.local.json`、含凭据的启动脚本、日志或运行目录。

---

本项目基于 [OwnDing/open-xiaoai](https://github.com/OwnDing/open-xiaoai)，感谢原作者 [Del Wang](https://github.com/idootop/open-xiaoai) 和上游贡献者。本项目非小米官方产品，设备改造有损坏及脱保风险。下载或运行前请阅读[用户协议](agreement.md)和 [MIT 许可证](LICENSE)。

## Docker 版本使用说明

使用 Docker 的读者可跳过 Windows 安装脚本。先按 [Songloft 官方说明](https://github.com/songloft-org/songloft#readme) 准备曲库，已有实例可复用。再按以下顺序阅读各模块的部署说明：

| 顺序 | 使用说明 | Compose 配置 | 启动前检查 |
| --- | --- | --- | --- |
| 1 | [Hermes Agent](deploy/hermes/README.md#deploy-windows-mini-powershell) | [Hermes Compose](deploy/hermes/docker-compose.yml) | 准备外部网络 `xiaozhi-server_default`、数据卷 `hermes-data` 和独立密钥 |
| 2 | [Voice Gateway](deploy/voice-gateway/README.md#部署与灰度切换windows-mini-pc) | [网关 Compose](deploy/voice-gateway/docker-compose.yml) | 使用同一外部网络，核对配置文件和 ASR 模型挂载目录 |
| 3 | [Open-XiaoAI 桥接](examples/xiaozhi/README.md#docker-运行) · [Songloft 接入](docs/songloft.md#手动启动桥接或使用容器) | [桥接 Compose](deploy/xiaozhi/docker-compose.yml) | 使用本仓库构建的本地镜像，配置容器能访问的网关和曲库地址 |

这些是独立的模块说明，不是整套一键部署。请将示例中的主机路径替换为实际路径。容器内的 `127.0.0.1` 指向容器自身；同机运行 Windows 原生版时，请先停掉冲突的服务或调整端口映射。Docker 组合尚未按本版完成端到端验证。
