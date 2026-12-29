# Open-XiaoAI · Windows 智能语音版

**Open-XiaoAI + Songloft + Voice Gateway + Hermes Agent**

在一台 Windows x64 电脑上管理家庭曲库、识别语音、处理点歌和对话。Songloft 管曲库，Open-XiaoAI 连接小爱音箱，Voice Gateway 在本地识别语音，Hermes Agent 负责需要大模型的请求。无需 Docker、WSL、Home Assistant 或 MIoT 插件。

**已经安装？** 先启动 Songloft，确认[曲库网页](http://127.0.0.1:58091/)可用。双击 [center.bat](deploy/windows/center.bat) 打开 [Windows 管理中心](http://127.0.0.1:59420/)，点击「全部启动」。已运行的服务会直接显示状态，不需要重复启动。

## 1. 首次安装：下载什么

实测系统：Windows 10 IoT Enterprise LTSC 2021 x64（19044）。下表是本次验证的版本，不是最低版本要求；官网最新版本可能不同。Windows 整合版基于上游提交 `7fcce9e` 修改，尚未单独发布版本号。

| 组件与官方下载入口                                                                                                                                                                              | 实测版本             | 需要做什么                                             |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- | ------------------------------------------------- |
| [Git for Windows](https://git-scm.com/download/win)                                                                                                                                    | 2.50.0.windows.2 | 安装 x64 版，用于获取源码和安装依赖                              |
| [Python](https://www.python.org/downloads/windows/)                                                                                                                                    | 3.10.11          | 安装 64 位版，包含 pip、venv，勾选加入 PATH；仅用于引导安装            |
| [PowerShell 7](https://learn.microsoft.com/zh-cn/powershell/scripting/install/installing-powershell-on-windows)                                                                        | 7.5.2            | 选 Windows x64 MSI，安装后应能运行 `pwsh`，不是系统自带的 5.1      |
| [Songloft 发布页](https://github.com/songloft-org/songloft/releases/tag/v2.13.17) · [最新完整版](https://github.com/songloft-org/songloft/releases/latest/download/songloft-windows-amd64.exe) | v2.13.17         | 单独下载 `songloft-windows-amd64.exe`；不要选不带网页的 lite 版 |
| [网易云音乐插件](https://github.com/jornihe/songloft-netease-music)                                                                                                                           | 1.7.0            | 可选，在 Songloft 内安装并登录；只用家庭曲库可跳过                    |
| [Hermes Agent](https://github.com/NousResearch/hermes-agent)                                                                                                                           | 1.1.2            | 安装脚本复用已有官方程序，缺少时自动安装稳定版，无需另开网关                    |
| [Open-XiaoAI 桥接](examples/xiaozhi/) · [Voice Gateway](deploy/voice-gateway/)                                                                                                           | 桥接包 1.0.0；网关随源码  | 均已包含在本仓库，由安装脚本构建，无需单独下载                           |

安装基础工具后重新打开 CMD，确认 `git --version`、`python --version`、`pwsh --version` 均能显示版本。从**本仓库**的 Code 菜单克隆或下载 ZIP 并解压，确认有 [deploy/windows](deploy/windows/) 目录。以下路径均相对于仓库根目录。

## 2. 先配置 Songloft

已有 Songloft 的用户可直接复用，不要重复启动第二个实例。新安装可参考 [PowerShell 启动示例](docs/windows-deploy.md#songloft)。

1. 将完整版放在独立的可写目录，按 [Songloft 官方说明](https://github.com/songloft-org/songloft#readme) 设置管理员账号、强密码和音乐目录，运行程序并保持服务开启。打开 <http://127.0.0.1:58091/>，登录后扫描曲库，先在网页试播一首自己的歌曲。
2. 可选：在网页进入 **设置 → 导航与插件 → ⋯ → 商店**，搜索「网易云音乐」，核对作者后安装。按插件提示登录，按需同步歌单。无需安装智能音箱插件。
3. 在网页打开 **设置 → 永久访问 Token**，为 Open-XiaoAI 单独创建凭据。完整令牌只显示一次，复制令牌本身，不含 `Bearer` 前缀。
4. 把 [deploy/xiaozhi/.env.example](deploy/xiaozhi/.env.example) 复制为同目录的 `.env`，已有文件只补缺少的项。按下例填写并保存，不要保存成 `.env.txt`。

```dotenv
SONGLOFT_URL=http://127.0.0.1:58091
SONGLOFT_TOKEN=
SONGLOFT_DAV_PLUGIN=
```

将令牌填在第二行等号后。第一行是实例根地址，若改过端口或部署在子路径下，请填实际地址，不要追加 `/api/v1`。第三行只用于[自有 WebDAV 曲库](docs/songloft.md)，不用时留空。永久令牌权限较高，不要提交、截图或分享。

## 3. 安装 Windows 语音服务

1. 双击 [install.bat](deploy/windows/install.bat)，首次安装需联网并预留数 GB 空间。脚本为网关和桥接分别准备 Python 3.12 环境（实测 3.12.16），下载 Opus、SenseVoiceSmall、KWS、Silero VAD 和 Rust GNU 工具链，编译发布版桥接。看到 `Installation complete` 后再启动服务。
2. 打开自动生成的 `deploy/windows/settings.local.json`（[模板](deploy/windows/settings.example.json)）。保持 `songloft` 和 `netease_metadata` 为 `true`；需要第三级检索时，将 `netease_live_search` 改为 `true`。公开模板默认关闭实时搜索。未接音箱时保持 `speaker_lan` 为 `false`。
3. 需要 AI 对话时，在 [DeepSeek 开放平台](https://platform.deepseek.com/api_keys) 创建密钥，填到 `deploy/windows/.env` 的 `DEEPSEEK_API_KEY=` 后面（[模板](deploy/windows/.env.example)）。模型名由本机 JSON 的 `model` 指定，默认 `deepseek-flash`。未填密钥也能启动、检查曲库和音乐工具，但不能验证模型对话。云端推理可能产生费用。

**点歌顺序：家庭本地 / 自有 WebDAV → 网易云已同步歌单 → 网易云实时搜索。** 前两层确认未命中，才会把点歌关键词交给在线插件。明确点歌不必调用大模型。

> 已验证登录后的 Songloft 网页可以播放网易云音乐。当前 Windows 桥接只检索网易云歌曲信息，不转发平台音频；只有家庭曲目可进入音箱播放队列。网页播放成功不代表音箱播放已验证。

## 4. 日常启动顺序与端口

**先启动 Songloft → 管理中心「全部启动」或双击 [start.bat](deploy/windows/start.bat) → 等待 Hermes、Gateway、Bridge 依次就绪 → 连接已改造的音箱。** 两种启动方式任选一种，管理器会生成配套配置和临时 API 密钥。

| 顺序 | 模块 | 默认 TCP 端口 | 用途 / 检查入口 |
| --- | --- | --- | --- |
| 1 · 手动 | Songloft | 58091 | [曲库网页](http://127.0.0.1:58091/) 和曲库 API；以实际配置为准 |
| 独立运行 | Windows 管理中心 | 59420 | [本机管理网页](http://127.0.0.1:59420/) · [打开](deploy/windows/center.bat) / [退出](deploy/windows/center-stop.bat) |
| 2 · 自动 | Hermes Agent | 8642 | 本机对话 API `/v1`、[健康检查](http://127.0.0.1:8642/health) |
| 3 · 自动 | Voice Gateway | 18000、18003 | 18000 是语音 WebSocket `/xiaozhi/v1/`；18003 是 [HTTP 健康检查](http://127.0.0.1:18003/health) |
| 4 · 自动 | Open-XiaoAI Bridge | 4399、4400 | 4399 接收音箱连接；4400 提供[音乐状态](http://127.0.0.1:4400/music/status)、控制及家庭音频，仅启用音乐时监听 |

管理中心和三个语音服务默认只监听 `127.0.0.1`。音乐 MCP 不额外占用端口。Songloft 由它自己配置和启动。

- **网页管理**：查看 CPU、内存、运行时长、曲库与音箱连接，测试检索、编辑配置和查看脱敏日志。关闭网页不结束后台进程。「全部停止」只停止三个语音服务。登录自启和故障恢复默认关闭，详见[管理中心说明](docs/windows-deploy.md#管理中心)。

- **检查**：[status.bat](deploy/windows/status.bat) 应显示三个 `ready`。若桥接未就绪，先核对 Songloft 网页、地址、凭据和曲库扫描状态。
- **改配置后**：双击 [restart.bat](deploy/windows/restart.bat)。更新依赖前先停止，再运行安装脚本。
- **停止**：[stop.bat](deploy/windows/stop.bat) 按 Bridge → Gateway → Hermes 逆序停止，不会关闭 Songloft。需要全部关闭时，最后自行停止 Songloft。

## 5. 没有音箱也能验证

服务就绪后，在仓库根目录打开 CMD：

```bat
deploy\windows\.runtime\gateway\Scripts\python.exe -X utf8 deploy\windows\smoke.py
```

启用音乐时应看到两条 `PASS`：第一条检查服务及桥接到网关的连接，第二条检查 5 个音乐工具、曲库索引和实时检索开关。自检不播放歌曲、不调用大模型，也不会把电脑麦克风当成音箱。

真机接入前请阅读[设备改造说明](docs/flash.md)和 [Windows 部署指南](docs/windows-deploy.md)。先用防火墙将 4399、4400 限制到可信音箱，再按指南设置 `speaker_lan` 和 `speaker_base_url`。不要把桥接控制端口开放到公网。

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
