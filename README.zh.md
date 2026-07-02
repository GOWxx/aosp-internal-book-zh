# AOSP 内部原理（中文版）

> **AOSP Internals: A Developer's Guide to the Android Open Source Project** 中文翻译版

原书：[aospbooks/aosp-internal-book](https://github.com/aospbooks/aosp-internal-book) | 英文在线阅读：[aospbooks.github.io/aosp-internal-book](https://aospbooks.github.io/aosp-internal-book/)

## 📖 关于本书

本书深入剖析 Android 开源项目（AOSP）的内部原理，涵盖从 Linux 内核到应用框架的完整技术栈。全书共 66 章 + 4 个附录，包含约 1500 个 Mermaid 架构图。

**目标读者**：系统工程师、ROM 开发者、安全研究员、以及希望深入理解 Android 底层原理的应用开发者。

**覆盖范围**：

| 部分 | 内容 |
|------|------|
| Part I | 入门：源代码、构建系统、Feature Flags |
| Part II | 内核与启动：Boot/Init、内核、系统属性 |
| Part III | 原生基础：Bionic/Linker、内存管理、Binder IPC、HAL、NDK |
| Part IV | 原生服务与媒体：Native Services、图形渲染、动画、音频、相机、传感器 |
| Part V | 运行时：ART、Native Bridge |
| Part VI | 框架核心：system_server、Intent、Activity/Window、Display、View |
| Part VII | 框架服务：Package Manager、Content Providers、通知、电源、后台任务等 |
| Part VIII | 连接：网络、电话、蓝牙、NFC、USB/ADB |
| Part IX | 安全：Security、Credential Manager、DRM、LFI 沙箱 |
| Part X | UI 框架：Widgets、WebView、无障碍、国际化 |
| Part XI | 系统应用：SystemUI、Launcher3、Settings |
| Part XII | AI 与设备：AI/AppFunctions、Companion Device、NPU |
| Part XIII | 基础设施：Mainline、OTA、虚拟化、测试、调试工具 |
| Part XIV | 设备支持：架构支持、模拟器、设备策略、多形态 |
| Part XV | 实战：Custom ROM、Windows Games on Android |

## 🚀 本地构建与预览

### 前置要求

- Python 3.11+
- MkDocs Material（自动安装）

### 快速开始

```bash
# 1. 安装依赖（首次）
pip install mkdocs-material pymdown-extensions

# 2. 创建 docs 符号链接 + 启动预览服务
./serve.sh

# 浏览器访问 http://localhost:8000
```

### 仅构建静态站点

```bash
./serve.sh build
# 输出在 site/ 目录
```

### 清理

```bash
./serve.sh clean
```

## 🛠️ 翻译技术方案

本书使用 **DeepSeek V4** 模型通过 LiteLLM Proxy 进行翻译。

### 翻译流程

1. **分节**：按 `## ` 二级标题将每章拆分为独立小节
2. **保护代码**：用占位符替换代码块和 Mermaid 图表，防止被翻译
3. **逐节翻译**：每节单独调用 DeepSeek V4 API
4. **还原代码**：翻译完成后恢复原始代码块
5. **术语积累**：翻译过程中维护术语表确保一致性

### 翻译脚本

```bash
python translate_simple.py
```

翻译配置：
- API 端点：`http://localhost:4000/v1`（LiteLLM Proxy）
- 模型：`deepseek-v4-pro`
- Temperature：0.3
- 每节最大字符数：6000

## 📄 许可

原书采用其原始许可。中文翻译版遵循相同许可。

## 🙏 致谢

- 原书作者 [utzcoz](https://github.com/utzcoz) 及 [aospbooks](https://github.com/aospbooks) 贡献者
- 翻译由 DeepSeek V4 模型辅助完成，经人工审校
