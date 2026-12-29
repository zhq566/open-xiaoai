# 用 Songloft 管理小爱的家庭曲库（不需要 MIoT）

在原有小爱桥接上启用可选的 Songloft 后端。Voice Gateway、Hermes、音箱端客户端和播放器沿用现有方案。Songloft 管曲库，不控制音箱。两个入口（明确点歌和 Hermes 音乐工具）共用同一个曲库、播放队列和设备会话。默认仍从目录读文件。

## 先明确能力

启用三级检索后，明确点歌、Hermes 点歌工具和搜索预览都按以下顺序查找，命中即停止：

1. **家庭曲库**：Songloft 已收录的本地音频和可选的自有 WebDAV，等价副本优先本地。只有这一层能进音箱播放队列。
2. **已同步网易云歌单**：匹配网易云插件已同步到 Songloft 总曲库的记录（`plugin_entry_path=daily-recommendation`），不逐个请求歌单，不按歌单名称搜索。
3. **实时单曲搜索**：前两层均未命中时，向已授权的 Songloft 网易云插件发送点歌关键词（`POST /api/v1/jsplugin/daily-recommendation/netease/search`，`kind=song`）。按歌名、歌手、版本和同音规则重新匹配，不直接采用第一条推荐。

- 后两层仅返回元数据，不获取或转发平台音频，不修改歌单，不会打断当前曲目。能搜到歌曲不代表拥有播放权限。
- 首次同步未完成、同步失败后无法确认缺歌、家庭曲目格式不可用、匹配有歧义时，不向下继续查找。随机播放、曲库统计和不明确的指令不触发实时搜索。实时搜索超时或授权失败会提示服务不可用，不等同于没有这首歌。
- 不安装智能音箱插件。真机需要已连接的兼容音箱客户端；不能用该功能直接控制原厂未接入的音箱。远端家庭文件没有本地 MP3 帧位置，暂停后继续会从曲首开始。指定歌曲只创建该曲目的队列，沿用播放器队列循环规则；要连续听多首可点歌手。

## 配置

**Windows 智能语音版**：按[项目首页](../README.md)配置 `deploy/xiaozhi/.env` 和 `deploy/windows/settings.local.json`，再用 [restart.bat](../deploy/windows/restart.bat) 重启。无需修改 `config.py`。Windows 模板默认启用同步歌单、关闭实时检索；下文的 Python 配置和目录模式回滚方法针对直接启动桥接或使用容器的用户。

### 手动启动桥接或使用容器

1. 在 Songloft 中先扫描一首有歌名和歌手标签的自有测试音频。群晖可以挂载在 Songloft 服务器上，以本地目录扫描；也可以由已配置的自有 WebDAV 插件导入。无需在 Open-XiaoAI 机器上再挂载同一曲库。
2. 在 Songloft 创建单独的、可撤销的集成凭据。将它放在**桥接进程**的环境变量 `SONGLOFT_TOKEN`，不要在源代码、音箱地址、命令历史或截图中存放凭据。使用现有 Compose 时可在 [deploy/xiaozhi](../deploy/xiaozhi/) 的未跟踪 `.env` 中配置后重建桥接容器。Windows 原生运行时设置运行账户的环境变量并重启进程。
3. 修改 [config.py](../examples/xiaozhi/config.py) 中已有的 `music` 配置，保留其他键。示例（示例地址必须替换）：

```python
"enabled": True,
"backend": "songloft",
"songloft_url": "https://music.example.org/songloft",
"songloft_dav_plugin": "",
"songloft_netease_metadata": True,
"songloft_netease_live_search": True,
"base_url": "http://192.168.1.20:4400",
```

- `songloft_url` 是**桥接能访问**的 Songloft 实例根地址，可含部署子路径，不要附加 `/api/v1`、登录参数或重定向地址。优先使用证书有效的 HTTPS，HTTP 仅限可信内网。桥接不跟随重定向。容器内的 localhost 不是 Windows 宿主机。
- `base_url` 是**音箱能访问**的 Open-XiaoAI 桥接地址，不是 Songloft 地址。原音乐 HTTP 服务没有管理接口认证；用防火墙将 4400 限制到可信音箱和服务端，不应公开到互联网。媒体请求使用临时票据，停止或切歌即失效。不要在代理日志中记录完整请求地址。
- `songloft_dav_plugin` 只有用户自行确认是自有 WebDAV 来源时才填写实际入口，目前仅允许 dav、webdav、wendav。不要填写音乐平台插件名。若不匹配，推荐用服务器挂载目录。未识别的网络来源、视频和电台不加入队列。
- 两个网易云选项默认关闭。只开 `songloft_netease_metadata` 时仅增加第二层。开启 `songloft_netease_live_search` 自动包含第二层，允许把未命中的点歌关键词经插件发往网易云。先在 Songloft 中完成插件授权，按需同步歌单；没有同步记录时第二层为空。不要将私人对话、地址或凭据作为搜索词。
- 现有 Hermes 快捷点歌和工具地址仍指向桥接端口，不要改为 Songloft 地址。详见[原音乐服务说明](xiaoqi-music.md)。

## 检查与回滚

- 启动自动同步，默认每 10 分钟扫描一次。`GET /music/status` 查看 `backend`、`library_ready`、`library_tracks`、`stale`、`netease_metadata_tracks` 和 `netease_live_search`。家庭曲目数仅包含配置支持的格式。`POST /music/rescan` 可手动同步，分页失败保留上次完整索引。内存索引重启后需重建。
- 用 `GET /music/search?q=帕莎女孩` 预览，不播放。单曲的 `source` 为 `local` / `dav`（家庭）、`netease`（已同步）或 `netease_live`（实时）。网易云命中返回 `kind=metadata`、`playable=false`；服务故障为 `unavailable`。遇到 `ambiguous` 请重说完整歌手和歌名；当前不记忆上一轮候选序号。
- 先用一首自有测试音频验证本机与群晖实际出声，再验证暂停、继续、上下曲、唤醒压低和对话结束恢复。原播放器启动确认只是获得进程号，不等于已经出声。若音箱没声音，确认桥接到 Songloft、音箱到桥接两个方向的连通性和媒体格式。
- 回滚：将 `backend` 改回 `folder`，配置原 `library` 目录并重启。无需修改 Songloft 数据；不用时撤销专用凭据。

在 [examples/xiaozhi](../examples/xiaozhi/) 下用 Python 3.12 和项目依赖运行 `python -m unittest -b tests.test_songloft tests.test_music_library tests.test_music_player`。测试仅使用本机模拟 HTTP 服务、虚构曲目和测试字节。
