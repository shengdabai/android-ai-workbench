# Android AI Workbench

Turn a compatible **Android 6.0+ phone (API 23+)** into a **USB-tethered offline AI workbench, voice command controller, scanner/OCR terminal, and Termux companion for macOS**.

把兼容的 **Android 6.0+ 手机** 改造成 Mac 的 **USB 专属离线 AI 工作台、按住说话语音控制器、离线纸面识字/扫码终端与 Termux 命令入口**。

---

## English Overview

- **Zero-Cloud Mobile Storage**: No cloud API keys or long-lived tokens are ever placed on the Android device. Communication stays over **USB ADB** and loopback-bound **ADB reverse (`127.0.0.1`)** with per-session Bearer tokens.
- **Native Android App (`dev.androidworkbench.station`)**:
  - **On-device Paper OCR** (Tesseract4Android multi-ABI with horizontal/vertical Chinese & English models).
  - **On-device QR Scanner** (ZXing Core 3.3.3 pure-text scanner with safe clipboard/queue handoff).
  - **Offline Productivity Tools** (Focus timer, task checklist, draft editor with crash-safe recovery copies, random picker & dice).
  - **Durable Queue Handshakes** (Voice notes, text notes, and document photos queue safely while the Mac is disconnected and reconcile durably with `fsync`/`F_FULLFSYNC` once USB reconnects).
- **macOS Companion (`station.py`, `desk.py`, `launcher.py`, `usb_bridge.py`, `vision.swift`)**:
  - Local offline Mandarin voice transcription via SenseVoice (`providers.py`).
  - Dual-stage OCR + QR extraction via **Apple Vision** (`vision.swift`) and vertical Tesseract fallback, exportable as clean Markdown work inbox digests (`station.py inbox --export ...`).
  - Verified Termux USB bridge (`awbctl`) exposing strictly allowlisted read/action endpoints (`mac-status`, `phone-status`, `home-status`, `camera-back`, `camera-front`, `quota`).
  - Codex app-server stdio quota check & optional local Home Assistant endpoint check (`ANDROID_WORKBENCH_HA_HOST`).

---

## 核心特性（简体中文）

- **支持兼容的 Android 6.0 / API 23 及以上设备**：构建脚本自动打包 `arm64-v8a`、`armeabi-v7a`、`x86`、`x86_64` 原生库；支持 `./station.py enroll` 绑定目标 USB 设备（单台连接时也可自动识别）。
- **离线优先与零敏感凭据落盘**：手机端不存任何云端 API Key；所有语音、图像、文字速记均经由 **USB ADB** 与本机回环反向隧道（`127.0.0.1`）在手机与 Mac 之间流转，断线期间留存在手机私有目录，重连后经原子校验与 `F_FULLFSYNC` 确认入箱。
- **手机原生独立功能（脱离 Mac 也可用）**：
  - **本机纸面识字**：调用 Tesseract4Android（横排 `chi_sim`/`eng` + 竖排 `chi_sim_vert`），可编辑并保存为草稿或速记。
  - **本机扫码**：使用 ZXing Core 在本机解码，纯文本展示，不自动打开外部链接。
  - **离线工作台与工具箱**：待办任务清单（最多 20 项）、防丢失写作草稿箱、专注计时器、随机抽签与骰子。
- **Mac 侧 AI 增强（`./station.py desk`）**：
  - **按住说话语音控制**：按住手机音量减键或屏幕按钮说话，由 Mac 本地 SenseVoice 离线识别并执行已登记指令（如 `手机状态`、`拍照`、`识别画面`、`拍照识字`、`查看额度`、`记录选题 ...`、`家庭状态`）。
  - **Apple Vision + 竖排汉字识字入箱**：自动识别高分辨率纸面照片中的文字与文本二维码，整理至本机私有 `state/inbox/`，支持关键词检索与导出 Markdown。
  - **Termux 安全命令桥（`awbctl`）**：在手机 Termux 中运行 `~/awbctl mac-status`、`~/awbctl phone-status`、`~/awbctl camera-back`、`~/awbctl quota` 等白名单命令，仅限本机回环 + 每次启动生成的会话级 Bearer Token。

---

## 环境要求 / Requirements

- **Mac**: Apple Silicon macOS，Homebrew 工具 `android-commandlinetools`（`adb`、SDK 34、build-tools `34.0.0`）、OpenJDK 17
- **Android 手机**: Android 6.0+（API 23+），已开启 USB 调试（且本项目中访问 `/data/data/<package>/files` 需 Root ADB 权限，适用于 LineageOS / userdebug / 已 root 备用机）
- **可选能力**:
  - 语音识别：`ffmpeg` 与本地 SenseVoice Python 环境
  - 竖排汉字补充 OCR：`tesseract`
  - 手机终端扩展：Termux

---

## 快速开始 / Quick Start

### 1. 拉取并校验 Android 依赖，编译安装包

```bash
./android/fetch-deps.sh
bash ./android/build.sh --unsigned
```

如需签名发布版（推荐用于持久升级不掉权限；两个变量均须使用**绝对路径**，或直接使用 `"$HOME/..."`，不要写成带引号的 `"~/..."`）：

```bash
export WORKBENCH_KEYSTORE="$HOME/path/to/signing-keystore"
export WORKBENCH_KEYPASS_FILE="$HOME/path/to/signing-pin-file"
bash ./android/build.sh
adb install -r android/.build/android-workbench.apk
```

### 2. 用 USB 连接手机并登记设备

```bash
./station.py enroll
./station.py doctor
```

### 3. 启动一体化 Mac 工作台

```bash
./station.py desk
```

随后在手机端打开 **Android 工作站**，即可按住 **按住说话 / 音量减键**、录制语音速记、拍照识字入箱，或在 Termux 中通过 `~/awbctl` 调用 Mac。

---

## 常用 CLI 命令 / Common Commands

```bash
./station.py enroll                      # 登记当前 USB 连接的 Android 手机
./station.py doctor                      # 排查 USB 枚举、ADB 权限与设备连接
./station.py desk                        # 启动一体化工作台（语音监听 + USB 命令桥）
./station.py status                      # 读取实测电量、温度与硬件信息
./station.py open                        # 在手机前台打开 Android 工作站
./station.py quota                       # 读取官方 Codex 额度并回显到手机
./station.py photo --camera 0 --inbox    # 后置拍照 -> Apple Vision OCR -> 存入收件箱
./station.py note "记录一条候选选题" --idea # 直接写入 Mac 工作收件箱
./station.py inbox --limit 20            # 浏览最近收件箱条目
./station.py inbox --export ~/Desktop/inbox.md
./station.py profile plan                # 预览可选系统应用隐藏方案
./station.py diagnostics --limit 20      # 查看脱敏事件阶段与错误类型诊断
./station.py termux -- bash --version    # 从 Mac 通过 ADB 在 Termux 中执行命令
```

---

## 环境变量配置 / Environment Variables

| 变量名 | 用途 | 默认值 |
|---|---|---|
| `ANDROID_WORKBENCH_SERIAL` | 显式指定目标手机 ADB 序列号 | 读取 `state/device.json` 或自动检测唯一 USB 设备 |
| `ANDROID_WORKBENCH_PACKAGE` | 自定义 Android 应用包名 | `dev.androidworkbench.station` |
| `ANDROID_WORKBENCH_ADB` | 自定义 `adb` 可执行路径 | 自动从 `PATH` 或 `/opt/homebrew/bin/adb` 查找 |
| `ANDROID_WORKBENCH_TESSERACT` | 自定义 `tesseract` 路径 | 自动从 `PATH` 查找 |
| `ANDROID_WORKBENCH_VOICE_HOME` | 本地 SenseVoice 虚拟环境与模型根目录 | `~/.local/share/android-workbench-voice` |
| `ANDROID_WORKBENCH_FFMPEG` | 自定义 `ffmpeg` 路径 | 自动从 `PATH` 查找 |
| `ANDROID_WORKBENCH_CODEX` | 自定义 `codex` CLI 路径 | 自动从 `PATH` 或 `~/.local/bin/codex` 查找 |
| `ANDROID_WORKBENCH_HA_HOST` | 可选局域网 Home Assistant 主机地址 | 未设置（按需配置） |
| `ANDROID_WORKBENCH_TV_MODEL` | 可选 Android TV `ro.product.model` 过滤名 | 未设置 |
| `WORKBENCH_ABIS` | Android APK 打包的原生 ABI 列表 | `armeabi-v7a arm64-v8a x86 x86_64` |

---

## 项目地图 / Project map

- [Android 客户端](android/)保存应用源码、构建入口和依赖校验清单。
- [station.py](station.py) 是 Mac 侧 CLI 入口。[desk.py](desk.py) 管理本机工作台进程，[usb_bridge.py](usb_bridge.py) 管理设备桥接。
- [vision.swift](vision.swift) 是 Mac 侧 OCR 辅助程序，[work_inbox.py](work_inbox.py) 管理本机收件箱。
- [DESIGN.md](DESIGN.md) 说明架构、隐私边界和实际设备复验。

## 测试与验证 / Verification

在 Mac 上运行完整验证需具备 Python 3、`ffmpeg` 和可用的 Swift 工具链。没有安卓手机或账号也能运行这组检查：

```bash
python3 -B -m unittest discover -v
/usr/bin/swiftc -typecheck vision.swift
bash -n android/build.sh && bash -n android/fetch-deps.sh && bash -n termux-shortcuts.sh
```

Python 用例包括合成音频、替身 USB、临时处理进程和回环请求。Mac 上的 Vision 用合成图片测试 OCR 和二维码，另有独立的 Swift 类型检查。Shell 检查只解析语法，不执行构建、下载或安装。见 [Linux CI](.github/workflows/ci.yml) 和 [macOS CI](.github/workflows/macos-arm64.yml)。

这些检查不验收真实 USB、设备权限、签名安装、语音模型、Codex 账号或 Home Assistant。Codex 额度查询和可选 Home Assistant 状态属于运行时操作，不属于离线验证。不要用真实语音、照片、状态文件或会话令牌测试文档入口。

The verification commands use synthetic media and fixture state. They do not validate a real device, installed APK, account, or external service.

## 许可证 / License

项目使用 [MIT License](LICENSE)。Android 附带依赖与模型的声明见 [第三方许可](android/assets/licenses/)。
