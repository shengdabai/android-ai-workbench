# Android AI Workbench 设计与安全边界

## 目标与架构

将任意 **Android 6.0+（API 23+）** 手机改造为 Mac 的 USB 专属终端、按键语音控制器、按需文档相机与离线工作站。

| 模块 | 实现 | 说明 |
|---|---|---|
| USB 身份与登记 | `station.py enroll` / `verify_usb()` | 校验 USB 传输、API >= 23、支持架构与设备登记指纹，禁止非 USB / 非匹配设备混用 |
| 按住说话控制 | `desk.py` + `providers.py` | 手机前台按住音量减或按钮采集最长 12s AAC，Mac 本地 SenseVoice 解码后执行已登记白名单指令 |
| AI 相机与 OCR | Android Camera1 + `vision.swift` + Tesseract | 文档模式拍照并原子校验 JPEG 首尾字节；Mac 先跑 Apple Vision（文字 + 纯文本二维码），空白时自动尝试竖排 Tesseract |
| 工作收件箱 | `work_inbox.py` | 支持离线 6 条文字队列、6 条录音速记、3 张待传照片；Mac 端经 `F_FULLFSYNC` 落盘后再通知手机清除 |
| Termux USB 命令桥 | `usb_bridge.py` (`awbctl`) | 仅监听 `127.0.0.1` 随机端口 + `adb reverse` + 每次会话一次性 Bearer Token，仅开放白名单固定接口 |
| 本机离线工具 | `QrActivity` / `PaperOcrActivity` / `OfflineWorkActivity` / `ToolsActivity` | 扫码（ZXing）、纸面识字（Tesseract4Android）、专注计时、任务清单与草稿均完全离线运行在手机侧 |

## 安全边界与隐私设计

- **无云端密钥落盘**：Android APK 与 Termux 侧不保存任何云端 API Key；额度查询直接由 Mac 本机调用官方 `codex app-server`。
- **显式设备登记**：`station.py enroll` 将 `serial / model / api / abi` 写入权限 `0700` 的 `state/device.json`，避免多台设备连接时误操作。
- **USB 传输隔离**：启动服务（`launcher.py`）和命令桥会校验传输会话号与端口占用租约，网络 ADB（TCP 5555）开启时拒绝继续接收启动请求。
- **非覆盖原子写盘**：照片、入箱 JSON、Markdown 导出与设备配置均使用临时文件 + `os.fsync` + `os.link`/`os.replace`，目标已存在时拒绝覆盖。
- **最小诊断日志**：`diagnostics.py` 仅在 Mac 本机 `state/` 记录事件编号、阶段、结果和异常类名，绝不记录录音原文、速记内容或认证信息，支持最多两份 256 KiB 轮转。

```mermaid
flowchart LR
    phone[手机离线队列] --> usb[USB ADB 传输校验]
    usb -->|校验完整 + F_FULLFSYNC| inbox[Mac 私有工作收件箱]
    inbox --> ack[手机确认清除队列条目]
    usb -->|传输中断或写盘失败| phone
```

## 重建与复验步骤

1. 运行 `./android/fetch-deps.sh` 验证 5 个上游二进制/模型校验和（`android/dependencies.sha256`）。
2. 使用 SDK platform 34、build-tools 34.0.0、JDK 17 运行 `bash android/build.sh --unsigned` 或带签名配置构建 APK。
3. 运行 `python3 -B -m unittest discover -v` 与 `/usr/bin/swiftc -typecheck vision.swift`。
4. 通过 USB 连接目标 Android 6.0+ 手机，执行 `./station.py enroll` 和 `./station.py doctor` 验证 ADB 通道就绪。
