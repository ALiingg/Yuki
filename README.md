# ❄ Yuki — 私人 AI 助手（Android + Windows 桌面端 + 自托管后端）

**Yuki** 是一款受 Grok Bot 与 Argus 启发的自托管私人 AI 助手，包含：

- **Android 客户端**（Kotlin + Jetpack Compose + Material 3）：雪夜冰蓝无边框 Markdown 阅读流（含 GFM 表格）、持续语音对话模式、后台子智能体并发执行、雪花思考动效、本地通知推送、**GitHub Releases 闭环自动更新**。
- **Windows 桌面端**（Rust + `gpui-kit`）：Argus 风格 Windows 11 Fluent UI、雪花思考动效、`Ctrl+V` 剪贴板识图与本地选图、`Alt+Space` 全局快捷呼出、系统托盘通知、**GitHub Releases 静默自动更新（NSIS 安装包）**。
- **自托管后端与管理台**（FastAPI + SQLite + APScheduler + SearXNG）：多伦多时区随机主动陪伴心跳 + 周期 Cron 日程、无感自动记忆提炼（Auto-Memory）、专属工作区、基础设施巡检与动态 HTTP MCP 挂载。

## 📥 下载安装包

前往 [GitHub Releases](https://github.com/ALiingg/Yuki/releases/latest) 下载最新版本：

- **Android APK**：`Yuki-Android-v<version>.apk`（支持应用内自动检查更新与一键升级）
- **Windows 安装包**：`Yuki-Desktop-Setup-v<version>.exe`（无需管理员权限，自动创建快捷方式，支持应用内一键静默更新并重启）
- **Windows 便携版**：`Yuki-Desktop-Portable-v<version>-win64.zip`

## 🔄 自动更新机制

Android 与 Windows 客户端均会在启动时静默检查 `https://api.github.com/repos/ALiingg/Yuki/releases/latest`（也可在「设置 → 检查更新」手动触发）：
- 自动解析 SemVer 版本号并校验安装包 SHA-256 哈希。
- **Android**：流式下载 APK 并通过 `FileProvider` 调起系统更新器原位覆盖安装。
- **Windows**：流式下载 NSIS 安装包并以 `/S /RELAUNCH` 静默升级并自动重启。

## 🚀 一键发版（维护者）

```powershell
.\scripts\release.ps1 -Version 1.0.1 -Notes "优化与修复说明"
```
