# 在 Windows 原生运行 Open-XiaoAI、Voice Gateway 和 Hermes

适用于已有 Songloft 的 Windows x64 主机。音箱没刷机也能先验证服务、模型加载和音乐工具。无需 Docker、WSL、额外虚拟机、Home Assistant、MIoT 插件或独立小智服务端。此入口使用小爱原生语音输出，不会自动把电脑麦克风和扬声器当成音箱。

官方软件下载、实测版本、Songloft 首次配置和端口表见[项目首页](../README.md)。本页补充安装位置、自检、局域网接入与回滚。

## 管理中心

先启动 Songloft，再双击 [center.bat](../deploy/windows/center.bat)。它会打开 **[http://127.0.0.1:59420/](http://127.0.0.1:59420/)**。已装旧版 Windows 环境的用户首次打开时会自动补装管理中心依赖，不需要重编译桥接。首次全新安装请先执行下文的安装步骤。管理中心使用独立的 `.runtime/center/` 环境，不依赖语音服务在线。

| 操作 | 实际效果 |
| --- | --- |
| 全部启动 / 停止 / 重启 | 只管理 Hermes、Voice Gateway 和 Bridge；前两者共享临时密钥，不单独重启。全部停止后网页仍可用。 |
| 单独管理桥接 | 需 Hermes 和网关就绪。桥接停止时音乐服务也停止。配置有待生效的改动时，请用全部重启。 |
| 关闭网页 / 退出管理中心 | 关闭浏览器标签页不会停服务。[center-stop.bat](../deploy/windows/center-stop.bat) 只退出管理中心，语音服务仍运行，自动恢复暂停。更新或重装前先退出中心，再停止语音服务。 |
| 登录后自启 | 概览页开启后，在当前用户的 Windows 启动文件夹创建本项目快捷方式。下次登录会在后台启动中心与语音服务，不自动打开浏览器，不是系统级开机服务。关闭开关即移除快捷方式，移动项目或卸载前请先关闭。**不接管 Songloft**，需自行安排它先启动。 |
| 故障恢复 | 在配置管理中启用并保存。只有中心运行、且曾检测到三项服务进程齐全时才监控异常退出；桥接退出优先单独恢复。最多连续尝试 3 次，进程稳定 5 分钟后重置。网页和批处理手动停止都会暂停恢复。不会因曲库短时离线反复重启。 |

- **运行概览**：每 5 秒更新进程组的 CPU、内存和运行时长。Songloft 独立运行，显示版本接口连通性，令牌请另点「测试曲库连接」。音箱区域显示 4399 上的 TCP 对端和管理中心观察到的在线时长，不等于音箱型号或声音输出已核实。网关客户端是另一条 WebSocket 连接。
- **音乐测试**：检索调用已有桥接，不播放、不修改队列。启用实时检索后，曲库未命中的关键词可能联网。电脑试听只在浏览器中播放自己选择的本地文件，不上传，不等于音箱或网易云播放测试。
- **配置管理**：可修改模型名、Songloft 根地址、检索开关、唤醒词、会话超时、识别线程、语音检测阈值与输出模式。唤醒词每行一个，空列表沿用原配置；使用模型支持的中文或英文。默认使用小爱原生语音，选择 Edge 在线合成会将播报文本发送至云端。密钥不会回显，留空保留原值；更换 Songloft 地址时须同时重新输入该实例令牌。连接测试只使用已保存配置。DeepSeek 检查仅在点击后请求模型列表。保存后按提示重启，未保存的修改可用「重新读取」放弃。
- **运行日志**：显示本次管理操作和三个服务输出中的分类事件，不返回日志原文。需要详细排障时在本机查看 `.runtime` 下的日志文件。进程重启时对应服务的输出日志会重建。
- **访问边界**：仅支持本机 IPv4 回环地址，不支持局域网、反向代理或端口转发。没有多用户登录隔离，只适用于可信个人电脑。共享 Windows 账号的其他程序也可能操作服务。端口被占用时请确认占用者，不要按端口终止进程。

## Songloft

已有实例可跳过。新安装时，将 Windows x64 完整版放入独立的可写目录，例如 `D:\Apps\Songloft`，准备一个已有的音乐目录。打开新的 **PowerShell 7** 窗口，替换下面两处目录，按提示输入管理员用户名和强密码。密码输入时会隐藏，不要把密码写入命令或项目配置。

```powershell
Set-Location 'D:\Apps\Songloft'
$env:MUSIC_DIR = 'D:\Music'
$env:ADMIN_USERNAME = Read-Host 'Songloft 管理员用户名'
$env:ADMIN_PASSWORD = Read-Host 'Songloft 管理员密码' -MaskInput
try {
    .\songloft-windows-amd64.exe
} finally {
    Remove-Item Env:ADMIN_PASSWORD, Env:ADMIN_USERNAME, Env:MUSIC_DIR -ErrorAction SilentlyContinue
}
```

保持窗口运行，用浏览器打开 <http://127.0.0.1:58091/>。使用这个示例时，每次从同一目录启动并使用相同配置；默认数据库相对路径为 `data/songloft.db`。如需改端口，在启动程序前指定 `LISTEN_PORT` 环境变量，并同步修改桥接的 `SONGLOFT_URL`。本项目启动脚本不管理 Songloft，也不需要它的管理员密码，只使用网页生成的专用令牌。

## 首次安装

1. 准备 Git、可从命令行调用的 64 位 Python（含 venv 和 pip，本机验证为 3.10）和 PowerShell 7（pwsh）。已在 Windows 10 IoT Enterprise LTSC 2021 x64 上验证。建议用较短的本地路径，预留数 GB 空间。首次需要联网访问 PyPI、Python 分发源、Rust、GitHub、ModelScope、conda-forge 和 Hermes 安装源。
2. 双击 [install.bat](../deploy/windows/install.bat)。再次安装或升级前先停止本项目服务。脚本建立独立的 Python 3.12 网关和桥接环境，准备 Opus、SenseVoiceSmall、KWS、Silero VAD 和 Rust GNU 工具链，编译并试载发布版扩展。安装完成不代表服务已启动。
3. 已有 Hermes 时默认复用 `%LOCALAPPDATA%\hermes\bin\hermes.exe`。自定义位置可在运行安装前复制 [配置模板](../deploy/windows/settings.example.json) 为同目录的 `settings.local.json`，设置 `hermes_exe` 为完整路径（JSON 中可用正斜杠）。缺少默认程序时调用官方稳定版安装器，不注册网关开机服务。这里验证的 Hermes 版本为 1.1.2。脚本、模型、直接下载的二进制包如校验失败，应先核查来源和版本，不要跳过校验。
4. 检查下表的本机配置。先启动自己的 Songloft，再双击 [start.bat](../deploy/windows/start.bat)。首次初始化独立 Hermes 环境可能需要几分钟。按顺序看到 hermes、gateway、bridge 三条 ready 后即可检查状态。

### 安装位置与实测依赖

以下位置相对于 `deploy/windows/`。安装器选择 Python 3.12 系列，补丁版本及未锁定的依赖可能随安装时间变化。

| 位置 | 内容 |
| --- | --- |
| `.runtime/gateway/` | 网关环境：Python 3.12.16、sherpa-onnx 1.13.8、MCP SDK 1.30.0 |
| `.runtime/bridge/` | 桥接环境：Python 3.12.16、sherpa-onnx 1.12.32、ONNX Runtime 1.23.2；原生扩展在 `Lib/site-packages/` |
| `.runtime/sensevoice/`、`.runtime/models/` | SenseVoiceSmall 识别模型、KWS 唤醒模型及 Silero VAD |
| `.runtime/bootstrap/`、`.runtime/cargo/`、`.runtime/rustup/`、`.runtime/target/` | 安装工具、Rust 工具链与编译缓存 |
| `.runtime/hermes/` | 本项目的独立助手配置、会话和日志。官方程序位于用户目录下的 `%LOCALAPPDATA%\hermes`，不在仓库中 |

## 本机配置

| 文件（仓库根目录下） | 填写内容 |
| --- | --- |
| `deploy/xiaozhi/.env` | 复用已有 `SONGLOFT_URL` 和 `SONGLOFT_TOKEN`。仅在确认拥有内容权限后设置 `SONGLOFT_DAV_PLUGIN`，详见 [Songloft 指南](songloft.md)。 |
| `deploy/windows/.env` | 对应[密钥模板](../deploy/windows/.env.example)。把自己的密钥填到 `DEEPSEEK_API_KEY=` 等号后，只在本地编辑。未填写时可以启动和检查音乐桥接，但无法验证模型对话。 |
| `deploy/windows/settings.local.json` | 安装时从模板创建。`model` 是 DeepSeek 模型名；`songloft` 控制音乐服务和音乐工具。关闭时不启用 4400 端口，也不会切到目录模式。 |

同名环境变量优先于密钥文件。如需修改配置，请保存为 UTF-8 后重启。管理器每次启动都会重建网关及 Hermes 配置，不要直接编辑 `.runtime` 内生成的 YAML 和 SOUL 文件。独立 Hermes 数据放在 `deploy/windows/.runtime/hermes`，不使用日常 Hermes 的会话目录。每次启动都会为本机 Hermes API 生成临时密钥，通过进程环境交给网关和 Hermes；它不是 DeepSeek 密钥。启动会检查未认证请求被拒、带密钥请求可读取模型列表，不发送聊天请求。

### 音乐检索

在本机 JSON 中将 `songloft`、`netease_metadata`、`netease_live_search` 三项都设为 `true`，实现 **家庭曲库 → 已同步网易云歌单 → 网易云实时搜索**。公开模板默认关闭最后一项。开启实时搜索也会包含同步索引；明确点歌且前两层确认未命中时，才会把检索关键词交给 Songloft 的网易云插件。同步失败、候选歧义与不支持的家庭格式不会触发在线兜底。网易云结果仅用于元数据匹配，不提供平台音频播放。

明确点歌由语音网关优先交给桥接；需要模型理解的请求可经 Hermes 的音乐 MCP 调用同一桥接。使用云模型时，请考虑对话和工具结果可能发送给模型提供商。关闭网易云实时搜索并不等于关闭云端对话。

## 操作和验证

- [start.bat](../deploy/windows/start.bat)：启动三个后台进程，不启动或修改 Songloft。启动失败会尝试回滚本次启动的进程。
- [status.bat](../deploy/windows/status.bat)：检查进程身份、端口归属及健康状态。ready 不代表已配置模型密钥或音箱已经连接。
- [restart.bat](../deploy/windows/restart.bat)：停止后重新生成配置并启动。修改密钥或检索开关后使用。
- [stop.bat](../deploy/windows/stop.bat)：逆序停止本项目进程。Hermes 使用 1.1.2 的 Windows 定向停止标记，最多等待 30 秒；不兼容或未退出时才终止核验过的剩余进程。请在空闲时停机，桥接和语音网关会直接退出。

在 `deploy\windows` 下用 CMD 执行以下命令，第一条是离线管理器测试，第二条要求服务已启动：

```bat
.runtime\gateway\Scripts\python.exe -X utf8 -m unittest -b test_manage
.runtime\gateway\Scripts\python.exe -X utf8 smoke.py
```

只读自检会检查服务和网关的 WebSocket 客户端；启用音乐时，按生成配置单独启动 MCP 子进程，列出 5 个工具并调用 music_status。不请求大模型、不执行点歌或播放。它不能证明模型能自主选择工具，也不能代替真实音箱的唤醒与播放测试。

## 端口与真机接入

默认所有监听均为 `127.0.0.1`。

| TCP 端口 | 用途 |
| --- | --- |
| 8642 | Hermes 本地 API |
| 18000 | 桥接连接 Voice Gateway 的 WebSocket |
| 18003 | Voice Gateway 健康与状态 |
| 4399 | 改造后的小爱音箱连接桥接 |
| 4400 | 音乐控制、状态与家庭媒体拉流（启用音乐时） |

没有改造音箱时保留 `speaker_lan: false` 和空的 `speaker_base_url`。硬件准备好后，**先在防火墙仅允许可信音箱地址访问 TCP 4399、4400**，再把 `speaker_lan` 改为 `true`，`speaker_base_url` 填 Windows 主机可被音箱访问的地址，例如 `http://192.168.1.20:4400`，重启后让音箱连接同一主机的 4399。不要填 Songloft 地址或回环地址。这个开关让桥接监听所有 IPv4 接口，包括虚拟网卡，不会开放另外三个端口。桥接控制接口没有完整的管理认证，媒体票据不能替代网络隔离。不要映射到公网。

## 排障与回滚

- 端口冲突时先确认占用者，不要直接按端口杀进程。重复启动请改用状态或重启入口。安装时若有残留 PID 记录，先运行停止入口；若 PID 文件损坏，核对实际进程后再处理。
- bridge 不就绪时检查 Songloft 是否运行、地址和令牌是否有效；首次同步需要时间。可先设置 `songloft` 为 `false` 隔离排查。Hermes 首次准备依赖超时可检查网络后重试。
- 查看 `deploy/windows/.runtime` 下对应服务的本地日志。日志、对话、设备标识和曲库信息可能涉及隐私，分享前先脱敏。不要提交密钥、本机配置、运行环境、模型或日志。
- 回滚时先停止服务。保留私有配置和需要的独立 Hermes 数据备份后，可移除本项目的 `.runtime` 以重装。此操作会清除其中的会话、设备标识、模型及编译缓存。不要删除已有 Songloft 数据或共用的 Hermes 安装。原有目录及容器入口不依赖此 Windows 目录。
