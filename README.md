# 汽水音乐自动化 · Qishui Music Automation

> Android / iPhone 双平台的本地自动化控制台：自动识别并观看激励视频，领取「免费听」时长，全程在本机运行，不上传日志、截图或账号信息。

- 当前版本：**v1.4.0**
- 运行环境：Windows 10 / 11 64 位
- 适用对象：个人学习、研究与非商业使用

> 本项目为**非官方个人项目**，与汽水音乐及其运营方无关联，也不代表其官方立场。使用时请遵守相关平台的服务条款和当地法律法规。

---

## 功能特性

- **双平台支持**：Android（USB 调试 + ADB）与 iPhone（USB 直连 / WebDriverAgent）在同一控制台切换。
- **实时画面预览**：浏览器内显示手机当前画面，便于确认识别与点击位置。
- **天数自动同步**：读取首页与奖励弹窗的免费听天数，双源校验，达到上限后自动停止。
- **广告流程自动化**：识别跳过 / 领取 / 提前领按钮，自动关闭优惠券、落地页与外部广告 App 并返回流程。
- **统计看板**：本地记录挂机场次、轮次、点击次数、错误数与天数曲线，生成图表。
- **日志持久化与导出**：运行日志本地留存，支持一键导出。
- **模拟器引导**：提供安卓模拟器一键检测、连接入口与官网下载跳转。
- **异常恢复**：断线、黑屏、停桌面等场景自动尝试恢复并重新拉起 App。
- **环境自检**：启动前检查系统、Python 运行库、ADB 与 iPhone 驱动；也可通过命令行单独自检。

## 兼容范围

| 平台 / 系统 | 兼容情况 | 连接方式 |
| --- | --- | --- |
| Android 7.0 及以上 | 支持 | 开发者选项开启 USB 调试，数据线连接；小米 / 红米需额外打开「USB 调试（安全设置）」 |
| iPhone iOS 27.0 及以上 | 支持 | 免签直连，无需证书、不越狱 |
| iPhone iOS 17.0 – 26.x | 支持 | 通过内置向导安装 / 续签 WebDriverAgent（WDA） |
| iPhone iOS 16 及以下 | 暂不支持 | 建议先升级系统 |

## 快速开始

### 方式一：便携版（推荐普通用户）

1. 把完整压缩包解压到硬盘，**不要直接在压缩包里运行**。
2. 双击 `一键启动.bat`。
3. 首次启动会检查系统、运行库、ADB 和 iPhone 驱动。
4. 按向导选择 Android 或 iPhone，查看对应连接步骤。
5. 浏览器会自动打开控制台（默认地址 `http://127.0.0.1:8788`，端口被占用时自动顺延）。

以后也可双击 `连接向导.bat` 重新打开环境与驱动指引。

### 方式二：源码运行（适合开发者）

GitHub 仓库为**纯源码**，不内置便携运行库（`python/`、`platform-tools/`、`drivers/`）。需要自备 Python 3.10 – 3.12（3.14 可能缺少 onnxruntime 轮子）、ADB（Android）与手机驱动。

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 启动控制台
python launcher.py
```

启动脚本会优先使用目录内的便携 Python；检测不到时自动回退到系统 Python（`python` / `py`）。若提示缺少运行依赖，先执行上面的 `pip install -r requirements.txt`。

> 完整便携包（内置 Python 3.11、ADB / platform-tools、OpenCV、ONNX Runtime、RapidOCR 中文模型、pymobiledevice3、cryptography 等运行库）以 Releases 发布包为准；源码运行需自行准备这些环境。

## 连接步骤

### Android

1. 设置 → 关于手机 → 连续点击版本号，开启开发者选项。
2. 开发者选项 → 打开「USB 调试」（小米 / 红米同时打开「USB 调试（安全设置）」）。
3. 数据线连接电脑，在手机上点「允许 USB 调试」。
4. 控制台顶部选择 Android → 读取当前设备 → 开始。

### iPhone

1. Windows 需安装 Apple 手机驱动（Apple Mobile Device Service）。首次连接时启动器会提示自动安装，也可自行安装 Apple 官方 iTunes / Apple Devices。
2. 解锁 iPhone → 数据线连接 → 点「信任此电脑」并输入锁屏密码。
3. 设置 → 隐私与安全性 → 开发者模式 → 打开并重启手机。
4. 控制台顶部选择 iPhone → 读取 iPhone → 开始。
5. 首次点开始会自动准备 Apple 开发者组件，需要联网，可能需要几分钟。
   - **iOS 27.0 及以上**：免签直连，无需证书、签名或越狱。
   - **iOS 17.0 – 26.x**：自动弹出兼容向导，依次在登录入口完成 Apple ID 登录 → 安装 / 续签 WDA → 启动 WDA，显示就绪后返回开始任务。免费 Apple ID 签名通常约 7 天有效，到期后在向导中一键续签。
   - Apple ID 密码只在 Impactor 登录窗口输入，本程序不读取、不保存密码。

> iOS 17.0 – 26.x 手动签名备选：可使用 `assets/ios/WDA.ipa`，配合 [Sideloadly](https://sideloadly.io/) 签名，图文教程见 `assets/ios/iOS自签安装教程.webp`。

## 界面参数

| 参数 | 说明 |
| --- | --- |
| OCR 宽 | 截图缩放到该宽度再识别。`720` 通用；识别不准可调 `800`，卡顿可调 `640`。 |
| 广告极速 | 默认开启，优先识别跳过按钮并减少无效扫描；个别广告识别不到按钮时可临时关闭，回退完整扫描。 |
| WDA 地址 | 默认 `http://127.0.0.1:8100`，由兼容向导自动配置。 |
| Bundle | iOS 应用标识，汽水音乐为 `com.soda.music`。 |

## 目录结构

```
qishui-music-auto/
├── qishui_gui.py          # 内嵌单页控制台（HTML 模板 + HTTP 服务 + 状态管理）
├── qishui_auto.py         # 识别 / 点击 / ADB / 天数解析核心逻辑
├── launcher.py            # 启动器、环境自检（--check）与向导
├── ios_core.py            # iPhone CoreDevice 直连（iOS 27+）
├── ios_wda.py             # WebDriverAgent 客户端
├── wda_runner.py          # WDA 运行辅助
├── requirements.txt       # 源码运行依赖
├── version.json            # 版本与内置组件版本
├── CHANGELOG.md           # 更新记录
├── THIRD_PARTY_NOTICES.md # 第三方组件说明
├── LICENSE                 # 非商业使用许可
├── assets/
│   ├── avatar.png / .webp  # 界面头像
│   ├── theme-preview.webp  # 主题预览
│   └── ios/                # WDA.ipa、自签教程与许可证说明
├── 一键启动.bat
├── 双击启动.bat
├── 环境自检.bat
└── 连接向导.bat
```

> 便携运行库（`python/`、`platform-tools/`、`drivers/`）、运行产物（`debug_clicks/`、`_shots/`、`logs/`、`__pycache__/`）与本机状态文件不纳入源码仓库，随 Releases 分发包提供或在首次运行时自动生成。

## 常见问题

- **提示运行库缺失**：重新解压完整压缩包，不要只复制 bat 文件。
- **安卓插着但读不到**：换数据线 / USB 口；在手机上重新允许调试；设备管理器有黄色感叹号时安装手机厂商 USB 驱动。
- **iPhone 读不到**：确认 Apple 驱动服务已安装、手机已信任电脑、开发者模式已开启。
- **提示 iOS 17.0 – 26.x 需要 WDA**：这是 Apple CoreDevice 的系统限制，在控制台打开「旧版 iPhone 兼容通道」按向导登录、安装、启动。
- **WDA 提示签名过期**：免费签名通常约 7 天，重新点「安装 / 续签 WDA」。
- **端口被占用**：程序会自动换端口，看控制台窗口打印的地址。
- **首次 iPhone 准备很慢**：Apple 开发者组件需要下载，之后会快很多。
- **天数显示 `--`**：广告页没有「第 N 日免费听」时读不到，开始运行后会自动补。

## 数据与隐私

全部在本机运行，不上传日志、截图或账号信息。运行过程中生成的本机配置与状态文件（如 `device_profile.json`、`vip_state.json`、`audio_state.json`、`stats_state.json`）仅保存在本地，不进入源码仓库。

## 许可与免责声明

本项目按「现状」提供，不提供任何明示或默示担保。使用者应自行评估并承担使用、修改或分发本项目产生的全部风险；版权所有者不对数据丢失、账号异常、设备问题、平台限制或任何间接损失负责。

仅限个人学习、研究与非商业使用；转载、搬运、镜像、二次分发或发布修改版本时，须保留项目名称、作者标识与原仓库链接，并注明是否修改及主要修改内容。完整条款见 [LICENSE](LICENSE)。

## 作者与仓库

- 作者：zmy531
- 仓库：https://github.com/zmy531/qishui-music-auto
