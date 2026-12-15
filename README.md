# autosub-pipeline

在 iPad（或 iPhone）上分享一个视频链接，PC 会自动下载视频、识别语音、翻译成中文字幕，然后你直接在 iPad 上边看视频边看字幕。

支持**英语、日语、韩语**视频，输出**简体中文** `.srt` 字幕，时间轴和说话时间对应。

---

## 目录

- [工作流程](#工作流程)
- [功能](#功能)
- [系统要求](#系统要求)
- [PC 安装](#pc-安装)
- [iPad 设置](#ipad-设置)
- [日常使用](#日常使用)
- [共享文件夹里的文件](#共享文件夹里的文件)
- [配置说明](#配置说明)
- [在外面也能用（Tailscale）](#在外面也能用tailscale)
- [在另一台电脑上部署](#在另一台电脑上部署)
- [更新](#更新)
- [常见问题](#常见问题)
- [已知限制](#已知限制)

---

## 工作流程

```
iPad: Share -> "Send to PC"
        |
        v
PC (runs in background)
  1. yt-dlp downloads the video        -> shared folder
  2. use site subtitles if available,
     otherwise Whisper large-v3 (GPU)  -> original-language cues with timestamps
  3. LLM translates (DeepSeek default) -> <video>.zh.srt
        |
        v
iPad: VLC / Infuse opens the video over SMB, subtitle loads automatically
```

视频和字幕都存在 **PC 的硬盘上**。iPad 通过局域网（SMB）读取，边传边播，不占 iPad 的存储空间。

> yt-dlp 无法解析普通网页时，第 1 步会自动改用内置的**网页备用下载器**。

---

## 功能

**接收视频**

- 用 iPad 快捷指令把链接发给 PC（HTTP 接口，有口令保护）
- 或者往共享文件夹的 `links/` 里放一个包含链接的 `.txt` 文件
- 或者直接把视频文件复制进共享文件夹，也会自动生成字幕

**下载**

- 优先使用 [yt-dlp](https://github.com/yt-dlp/yt-dlp)，支持 YouTube、B站、Niconico、Twitter/X 等上千个网站
- yt-dlp 解析不了的普通网页会自动改用内置的**网页备用下载器**，详细说明见下方
- 网页里有多个视频（比如正片加视频广告）时，yt-dlp 选择最长条目；网页备用下载器会根据页面关键词、`<video>` 来源和广告域名筛选正片
- 先下载到临时文件夹，完成后才移入共享文件夹，iPad 不会看到下载了一半的文件
- 可以读取 PC 上浏览器的 cookies，用来下载需要登录才能看的视频（`cookies_from_browser`，仅 yt-dlp 使用）

**网页备用下载器（内置）**

当 yt-dlp 无法解析普通网页，或检测到系统 DNS 返回不可用地址时，程序会自动启用这套备用下载方式（默认开启，`download.webpage_fallback: true`）：

1. 用 Playwright Chromium 打开网页，静音触发播放器加载，从 `<video>` / `<source>`、网络请求和 HTML 中收集直接视频地址
2. 根据页面 URL 关键词、`<video>` 来源和广告域名过滤候选地址，避开广告并选出正片
3. 用内置 HTTP 下载器下载，并自动带上页面的 Referer、User-Agent 和 Chromium 上下文中的 Cookie；服务器支持 `Range` 时使用 `webpage_threads` 并行分段下载（最多 16 线程），不支持时自动回退单线程
4. 系统 DNS 不可用时自动通过 DoH 查找并固定可用 IP；系统配置了 HTTP 代理时也会自动使用
5. YouTube、B站等已知站点仍只用 yt-dlp，不走网页备用下载；页面需要可见浏览器时可把 `webpage_headless` 改为 `false`

> 网页备用下载器适合页面直接提供 MP4 等视频文件地址的情况。DRM、加密流媒体或依赖登录态的页面仍可能无法下载。

**字幕来源**

- 网站上有英、日、韩**人工字幕**时直接使用（自带准确的时间轴，也省去识别时间）
- 没有人工字幕就用 [faster-whisper](https://github.com/SYSTRAN/faster-whisper) 的 `large-v3` 模型识别
- 不使用 YouTube 自动生成的字幕（质量差，而且有重复滚动的行）

**时间轴**

- 识别时用**词级时间戳**，每条字幕的出现和消失都对应实际说话的时间
- 按**完整句子**切分，句子太长时才在停顿或逗号处断开。日语、韩语的语序和中文不同，这样做可以避免翻译后意思跑到错误的那一条字幕上
- 开启 VAD（语音活动检测），跳过静音和纯音乐段，减少时间漂移和"幻听"；阈值调低到 `0.15`，较轻的对白也会保留
- 每条字幕至少显示 0.8 秒

**翻译**

- 使用任何 OpenAI 兼容的 API，默认 DeepSeek
- 每批约 30 句，附带前几句的译文和视频标题作为上下文，人名、称呼保持前后一致
- 每条字幕带编号，一一对应翻译，**时间轴直接沿用原文**
- 返回的条数不对会自动重试，仍然失败就把这一批拆小再翻

**稳定性**

- 显卡出错时自动退回 CPU 继续处理（会慢很多，但能跑完）
- 原文字幕另存为缓存，翻译失败后重跑不用再识别一遍
- 处理失败会生成 `视频名.failed.txt` 写明原因，删掉这个文件就会重试
- `STATUS.txt` 实时显示当前进度，在 iPad 上就能查看

---

## 系统要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10 / 11 |
| 显卡 | NVIDIA 显卡，显存 6GB 以上（RTX 5060 8GB 可以跑 large-v3）。没有显卡也能用 CPU 跑，但很慢 |
| Python | 3.12（推荐） |
| 其他 | Git、ffmpeg、Playwright Chromium（安装脚本会自动安装） |
| 翻译 API | DeepSeek API key（或其他 OpenAI 兼容的服务） |
| 硬盘 | Whisper 模型约 3GB，再加上视频占用的空间 |

> 本项目不需要安装 PyTorch。faster-whisper 基于 CTranslate2，GPU 依赖（cuBLAS、cuDNN）通过 pip 自动安装。

---

## PC 安装

以下命令都在 **PowerShell** 中运行。

### 1. 安装 Python 和 Git

如果还没装：

```powershell
winget install -e --id Python.Python.3.12
winget install -e --id Git.Git
```

装完后**重新打开** PowerShell。

### 2. 下载项目

```powershell
cd $HOME
git clone https://github.com/<your-username>/autosub-pipeline.git
cd autosub-pipeline
```

私有仓库在第一次 clone 时会弹出 GitHub 登录窗口，按提示登录即可。

### 3. 运行安装脚本

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

这个脚本会：

- 创建虚拟环境 `.venv` 并安装依赖
- 安装 Playwright Chromium（网页回退下载器使用）
- 检查 ffmpeg，没有的话用 winget 自动安装
- 从模板生成 `config.yaml` 和 `.env`（已存在的不会覆盖）

### 4. 填写 `.env`

用记事本打开项目根目录下的 `.env`：

```ini
# Translation API key (https://platform.deepseek.com)
DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxx

# Password the iPad Shortcut must send. Pick any long random string.
AUTOSUB_TOKEN=change-me-to-a-long-random-string

# Optional: Hugging Face mirror if the model download is slow or blocked
# HF_ENDPOINT=https://hf-mirror.com
```

> `.env` 已写在 `.gitignore` 里，**不会被上传到 GitHub**。千万不要把 API key 写进 `config.yaml` 或代码里。

> 不想填写 Token：把 `AUTOSUB_TOKEN=` 后面留空即可。此时网页和快捷指令只需填写或提交链接，但同一局域网内任何设备都可以提交任务，请只在可信网络中使用。

### 5. 检查 `config.yaml`

最重要的是共享文件夹的路径，默认是：

```yaml
share_dir: "D:/Subs"
```

如果你没有 D 盘，或者想放在别的位置，改成别的路径即可。其他选项见 [配置说明](#配置说明)。

### 6. 创建共享文件夹

**以管理员身份**打开 PowerShell（右键开始菜单 → 终端（管理员）），进入项目目录后运行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\create_share.ps1 -Path "D:\Subs"
```

这个脚本会：

- 创建文件夹，并以 `Subs` 为名共享，只有当前 Windows 用户可以访问
- 在防火墙里开放"文件和打印机共享"和端口 8765（仅限专用网络）

然后确认当前 Wi-Fi 的网络类型是**专用**：设置 → 网络和 Internet → Wi-Fi → 当前网络 → 网络配置文件类型 → **专用网络**。设成"公用"的话，iPad 会连不上。

### 7. 自检

```powershell
scripts\run.bat --selftest
```

自检会：

1. 下载并加载 Whisper 模型（第一次大约 3GB，需要等一会儿）
2. 报告实际用的是 GPU 还是 CPU
3. 用一句话测试翻译 API

看到下面这样的输出就说明一切正常：

```
[OK] Whisper large-v3 loaded on cuda (float16)
[OK] Translation API: "Hello, how are you?" -> "..."
```

如果显示 `cpu`，或者有 CUDA 相关的报错，见 [常见问题](#常见问题)。

### 8. 设置开机自动运行

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
```

以后每次登录 Windows，程序都会在后台自动运行（没有窗口）。日志写在 `共享文件夹\_autosub\autosub.log`。

取消开机自启：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1
```

想手动运行、看到实时输出的话，双击 `scripts\run.bat`。**同一时间只运行一个**，所以手动运行前先取消开机自启，或者在任务管理器里结束后台的 `pythonw.exe`。

### 9. 不让 PC 休眠

PC 休眠后就无法处理视频。设置 → 系统 → 电源 → 屏幕和睡眠 → "接通电源时，使设备进入睡眠状态" → **从不**。只关屏幕没关系。

### 10. 查看 PC 的 IP 地址

```powershell
ipconfig
```

找到当前 Wi-Fi 或以太网下的 `IPv4 地址`，比如 `192.168.1.23`，iPad 设置时会用到。

建议在路由器后台给这台 PC 设置**固定 IP**（DHCP 保留），否则 IP 变了 iPad 就连不上。也可以直接用 [Tailscale](#在外面也能用tailscale) 的固定地址。

---

## iPad 设置

### 1. 连接共享文件夹

1. 打开"文件"App → 左侧"浏览" → 右上角 `···` → **连接服务器**
2. 输入 `smb://192.168.1.23`（换成你 PC 的 IP）
3. 选择"注册用户"，输入 Windows 的用户名和密码
   - 如果 Windows 用的是**微软账户**登录：用户名填微软账户邮箱，密码填**微软账户密码**（不是开机 PIN 码）
4. 连接成功后能看到 `Subs` 文件夹

### 2. 创建快捷指令"发送到 PC"

快捷指令负责把视频链接发给 PC。各项名称可能因 iPadOS 版本不同略有差异。

1. 打开"快捷指令"App → 右上角 `+` 新建
2. 把名称改为 **发送到 PC**
3. 点底部的 ⓘ（详细信息）→ 打开 **在共享表单中显示**
4. 回到编辑页面，顶部"接收…输入"处：
   - 类型只勾选 **URL**、**Safari 网页**、**文本**
   - "如果没有输入" 设为 **获取剪贴板**（这样从主屏幕运行时，会使用复制好的链接）
5. 添加动作 **获取 URL 内容**：
   - URL：`http://192.168.1.23:8765/add`（换成你 PC 的 IP）
   - 展开选项，方法选 **POST**
   - 请求体选 **JSON**，添加以下字段：

     | 键 | 类型 | 值 |
     |---|---|---|
     | `url` | 文本 | 选择变量 **快捷指令输入** |
     | `token` | 文本 | 填写 `.env` 中 `AUTOSUB_TOKEN` 的值 |

     > 如果 `.env` 中的 `AUTOSUB_TOKEN` 留空，则不需要添加 `token` 字段，只保留 `url` 字段即可。

6. 添加动作 **显示通知**，内容选择变量 **URL 的内容**

PC 收到链接后会返回类似 `Queued: https://...` 的消息，显示在通知里。如果显示的是错误，说明 IP、端口或口令有误，或者 PC 端程序没在运行。

### 3. 安装播放器

推荐以下两个，都能直接打开 SMB 共享里的视频：

- **VLC**（免费）：网络 → 本地网络 / 网络服务器 → 添加 SMB 服务器，填 PC 的 IP、用户名和密码
- **Infuse**（基础功能免费，高级版付费）：添加文件来源 → SMB

字幕文件和视频同名（例如 `Movie.mp4` 和 `Movie.zh.srt`），播放时一般会自动加载。如果没有自动加载，在播放界面的字幕菜单里手动选择 `.zh.srt` 文件即可。

---

## 日常使用

1. 在 Safari、YouTube 或 B站 App 里打开视频 → 分享 → **发送到 PC**
2. 等几分钟（视频越长等得越久）。想看进度的话，在"文件"App 里打开 `Subs/STATUS.txt`
3. 用 VLC 或 Infuse 打开 `Subs` 里的视频，字幕会自动加载

**其他方式：**

- **复制链接后运行**：复制链接，然后在主屏幕或快捷指令 App 里直接运行"发送到 PC"
- **网页表单**：在 iPad 浏览器打开 `http://192.168.1.23:8765/`，有一个状态页和提交链接的表单
- **放 txt 文件**：在 `Subs/links/` 里新建一个 `.txt` 文件，内容是视频链接
- **直接放视频**：把视频文件复制到 `Subs/` 根目录，会自动识别和翻译。程序会等文件复制完成、大小不再变化后才开始处理

---

## 共享文件夹里的文件

```
D:\Subs\
├── STATUS.txt                     current job / last result
├── Movie Title [abc123]\          one folder per finished video
│   ├── Movie Title [abc123].mp4       the video
│   ├── Movie Title [abc123].en.srt    original-language subtitles (cache)
│   └── Movie Title [abc123].zh.srt    Chinese subtitles  <- the one you watch with
├── New Video.mp4                  just added / still being processed
├── Other Video.mp4                failed: stays here...
├── Other Video.failed.txt         ...with the error; delete it to retry
├── links\
│   ├── 20261206-120501.txt        pending link
│   ├── done\                      processed links
│   └── failed\                    failed links, with the error appended
└── _autosub\
    ├── downloading\               temporary download folder
    └── autosub.log                full log
```

| 文件 | 说明 |
|---|---|
| `*.zh.srt` | 中文字幕，看视频用的就是这个 |
| `*.en.srt` / `*.ja.srt` / `*.ko.srt` | 原文字幕，来自网站或 Whisper 识别。翻译失败重跑时会直接用它，不用重新识别 |
| `*.failed.txt` | 处理失败的原因。**删掉它就会自动重试** |
| `links/failed/*.txt` | 下载失败的链接，文件末尾写有错误原因 |
| `STATUS.txt` | 当前在做什么，或者最后一次的结果 |

想**重新翻译**某个视频：删掉它的 `.zh.srt`，把视频和原文 `.srt` 移回根目录，程序会用缓存的原文字幕重新翻译。
想**重新识别加翻译**：删掉 `.zh.srt` 和原文 `.srt`，再把视频移回根目录。

字幕生成后，视频和它的字幕会一起移进**以视频名命名的新文件夹**（`organize_into_folders: false` 可以关闭）。视频正在被播放时暂时移不动，程序会在之后自动再试。处理失败的视频留在根目录，方便看到和重试。

> 处理只看根目录：放进子文件夹的视频不会被处理。重新翻译、重新识别时，在视频所在的文件夹里删字幕，再把视频移回根目录即可。

程序**不会自动删除视频**，看完后记得手动清理（删掉整个文件夹即可），以免硬盘被占满。

---

## 配置说明

所有设置都在 `config.yaml` 中，没写的项使用默认值。修改后需要重启程序。

```yaml
share_dir: "D:/Subs"        # shared folder
poll_interval: 5            # seconds between folder scans
settle_seconds: 15          # wait until a copied file stops changing
subtitle_suffix: ".zh.srt"
keep_source_srt: true       # also save <stem>.<lang>.srt
organize_into_folders: true # move each finished video + subtitles into its own folder

download:
  source_sub_langs: [en, ja, ko]   # use site subtitles in this order
  min_duration: 0                  # reject videos shorter than N seconds (0 = off)
  cookies_from_browser: null       # "chrome" / "edge" for sites that need login
  concurrent_fragments: 4          # parallel fragment downloads (faster for long videos)
  webpage_fallback: true           # when yt-dlp fails, try Playwright + the built-in downloader
  webpage_headless: true           # set false if a site needs a visible browser
  webpage_threads: 8               # parallel HTTP range threads (1-16) for the webpage fallback

whisper:
  model: large-v3
  device: auto              # auto / cuda / cpu
  compute_type: float16     # int8_float16 uses less VRAM
  language: null            # null = auto detect; or en / ja / ko
  beam_size: 5
  vad: true                 # lower VAD threshold keeps quiet dialogue
  batch_size: 8             # batched GPU inference, about 3x faster; 0 = off. Over 8 can overflow 8 GB VRAM and get much slower

segment:
  max_duration: 7.0         # longest a single cue may stay on screen
  pause_split: 0.8          # split at pauses longer than this
  max_chars_spaced: 84      # English / Korean
  max_chars_cjk: 32         # Japanese
  min_display: 0.8

translator:
  base_url: https://api.deepseek.com
  model: deepseek-chat
  api_key_env: DEEPSEEK_API_KEY
  batch_size: 30
  context_lines: 6
  extra_instructions: ""    # e.g. "Korean variety show, casual tone"
  concurrency: 4            # batches translated in parallel (1 = one after another)

server:
  enabled: true
  port: 8765
  token_env: AUTOSUB_TOKEN
```

**常用调整：**

- **只下电影、彻底排除短视频**：把 `download.min_duration` 设为 `1200`（20 分钟）
- **显存不够或者和游戏同时运行**：把 `whisper.compute_type` 改为 `int8_float16`
- **英语视频想更快**：把 `whisper.model` 改为 `large-v3-turbo`。日韩语建议保留 `large-v3`，turbo 在这两种语言上准确度损失更明显
- **换翻译服务**：改 `translator.base_url`、`translator.model` 和 `api_key_env`。任何 OpenAI 兼容接口都可以，包括本地的 Ollama（`http://localhost:11434/v1`）。如果服务不支持 JSON 模式，把 `json_mode` 设为 `false`
- **翻译风格**：在 `extra_instructions` 里写视频类型，比如 `"Japanese anime"` 或 `"technical lecture, keep English terms"`
- **网页备用下载器**：`webpage_fallback: true` 会在 yt-dlp 失败时启用；`webpage_headless: false` 会显示 Chromium 窗口，方便处理需要可见浏览器的网站；`webpage_threads` 控制并行分段数（1-16），只有服务器支持 `Range` 时才会分段加速。`cookies_from_browser` 只对 yt-dlp 生效

---

## 在外面也能用（Tailscale）

SMB 和链接接口默认只能在同一个 Wi-Fi 下使用。想在外面也能用：

1. 在 PC 和 iPad 上都安装 [Tailscale](https://tailscale.com)（个人使用免费），用同一个账号登录
2. 在 Tailscale 里查到 PC 的地址（`100.x.x.x`）
3. 把 iPad 上 SMB 连接和快捷指令里的 IP 都换成这个地址

这个地址是固定的，在家里也能用，所以可以直接全部改用它。

> 在外面通过 SMB 看视频需要上传带宽，家里宽带的上行速度会决定播放是否流畅。

---

## 用 PC 热点连接

PC 所在的网络不方便用时（比如公寓、宿舍、酒店的公共网络，通常是"公用"网络，设备之间不能互访），可以让 iPad 直接连 PC 开的移动热点。需要 PC 有无线网卡。

1. **以管理员身份**运行一次（会额外放行热点网段 `192.168.137.0/24` 访问 SMB 和端口 8765，其他网络不受影响）：

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\create_share.ps1 -Path "D:\Subs" -AllowHotspot
   ```

2. PC：设置 → 网络和 Internet → **移动热点** → 共享"以太网"，方式选 WLAN → 打开
3. iPad 连上这个热点
4. iPad 上的地址都用 **`192.168.137.1`**：`smb://192.168.137.1`、`http://192.168.137.1:8765/add`

取消热点放行：把 `-AllowHotspot` 换成 `-DisableHotspot` 再运行一次。

---

## 在另一台电脑上部署

1. 按 [PC 安装](#pc-安装) 的第 1～3 步 clone 并运行 `setup.ps1`
2. 把原电脑上的 `.env` 复制过来（或者重新填写）
3. 按需要修改 `config.yaml`（比如共享文件夹路径）
4. 运行第 6～10 步：共享文件夹、自检、开机自启、关闭休眠、查看 IP
5. 在 iPad 上新建一个 SMB 连接，再复制一份快捷指令，把 IP 改成这台电脑的

两台电脑可以同时运行，互不影响，只要 iPad 上分别用各自的快捷指令即可。

---

## 更新

```powershell
cd $HOME\autosub-pipeline
git pull
.venv\Scripts\python -m pip install -U -r requirements.txt
.venv\Scripts\python -m playwright install chromium
```

**yt-dlp 需要经常更新。**网站改版后旧版本会失效，遇到大量下载失败时，先运行上面的命令更新一下。

---

## 常见问题

**自检显示 CPU，或者报 CUDA / cuBLAS / cuDNN 错误**

- 先更新显卡驱动（RTX 50 系列需要较新的驱动）
- 重新安装依赖：`.venv\Scripts\python -m pip install -U -r requirements.txt`
- 如果还是不行，把 `config.yaml` 里的 `compute_type` 改为 `int8_float16` 再试
- 实在不行，程序会自动用 CPU 运行，功能不受影响，只是慢很多

**模型下载很慢或者失败**

在 `.env` 里加一行 `HF_ENDPOINT=https://hf-mirror.com`，然后重新运行自检。

**iPad 连不上 SMB**

- PC 和 iPad 是否在同一个 Wi-Fi 下
- Windows 网络类型是否为**专用**
- 是否以管理员身份运行过 `create_share.ps1`
- 微软账户登录的电脑：用户名是邮箱，密码是账户密码，不是 PIN 码

**一直提示 SMB 需要认证（微软账户 + PIN 登录的电脑）**

Windows 开启了"仅允许 Windows Hello 登录"时，微软账户密码通常无法用于 SMB。建一个只用来访问共享的本地账户（**以管理员身份**运行，按提示设置密码；账户不会出现在登录界面）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\add_share_user.ps1 -Path "D:\Subs"
```

然后在 iPad 上用户名填 `ipad`（不行的话填 `电脑名\ipad`），密码填刚才设置的。不需要时用 `Remove-LocalUser ipad` 删除。

**快捷指令提示连接失败**

- PC 端程序是否在运行（任务管理器里应该有 `pythonw.exe`）
- 在 iPad 浏览器打开 `http://PC的IP:8765/`，能打开的话说明网络没问题，再检查口令
- 第一次运行时，Windows 可能弹出防火墙提示，需要点"允许"

**下载失败**

- 查看 `links/failed/` 里对应文件末尾的错误信息
- 先更新 yt-dlp（见 [更新](#更新)）
- 需要登录的网站：在 `config.yaml` 里设置 `cookies_from_browser: "chrome"`（或 `"edge"`），并确保 PC 的这个浏览器已经登录了该网站
- 普通网页会先用 yt-dlp，失败后自动改用 Playwright + 内置分段下载器；如果仍然失败，可把 `webpage_headless` 改为 `false`（有些网站需要可见浏览器），确认已运行 `.venv\Scripts\python -m playwright install chromium`，并检查页面是否使用了加密流媒体或需要登录
- 仍无法解析的网站可以在 PC 上手动下载视频，放进共享文件夹，字幕依然会自动生成

**下载到的是广告而不是正片**

把 `download.min_duration` 设为一个合适的值，比如 `600`（10 分钟），短于这个时长的视频会被拒绝。

**字幕整体偏早或偏晚**

在 VLC 或 Infuse 的字幕设置里调整延迟。如果经常出现，欢迎提 issue，附上视频类型和偏差的秒数。

**轻声说话的地方没有字幕**

项目已将 VAD 阈值降到 `0.15`，并缩短最短语音片段，轻声对白也会被识别。确认 `whisper.vad` 为 `true`，然后删除旧的原文/中文字幕重新生成。

**翻译质量不好**

- 在 `extra_instructions` 里写明视频类型和语气
- 换用更强的模型
- 检查原文字幕：打开原文 `.srt`，如果原文就识别错了，问题在识别，可以试试关闭或打开 `vad`，或者指定 `language`

---

## 已知限制

- Netflix、Disney+ 等有 DRM 加密的平台**无法下载**
- 部分小网站的播放器是嵌入的第三方页面并做了加密混淆，yt-dlp 可能解析不出来；网页备用下载器只适合页面直接提供视频文件地址的情况，无法处理 DRM、加密流或依赖登录态的页面
- 多人同时说话、背景音乐很响时，识别准确率会下降
- 请只下载你有权观看和保存的内容，遵守所在地的版权法律
