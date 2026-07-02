# Chapter 1: Introduction

## 1.1 本书为何而存在

Android 开放源代码项目（AOSP）是人类历史上规模最大、最为复杂且影响最深远的开源项目之一。它驱动着超过三十亿台活跃设备，涵盖手机、平板、电视、汽车、可穿戴设备以及嵌入式系统。其代码库横跨数千个 Git 仓库，总计数亿行代码。其架构将用 C 编写的 Linux 内核与 Java/Kotlin 应用框架连接起来，中间通过原生 C++ 服务、定制的进程间通信（IPC）机制（Binder）以及专门构建的 Android 运行时（ART）衔接。

然而，尽管 AOSP 无处不在，人们对它的理解仍然十分有限——即便是在经验丰富的 Android 应用开发者群体中也是如此。典型的 Android 开发者只通过一个狭窄的窗口来接触 AOSP：developer.android.com 上文档中记录的 SDK API。那些掩盖在 API 之下的世界——服务、原生守护进程、硬件抽象层、内核驱动、拼合这一切的构建系统——是鲜有开发者涉足，且更少人能自信穿行的领域。

本书的存在就是为了改变这种现状。

无论你是一家 OEM 的系统工程师、正在集成新型 SoC 的芯片供应商、构建定制发行版的 ROM 开发者、分析平台的安全研究员，抑或仅是一位充满好奇、想要了解调用 `startActivity()` 时背后究竟发生了什么的应用开发者，本书都将赋予你阅读、理解、修改、构建与调试 AOSP 所需的知识。

本书面向 **Android 17** —— API 级别 37，内部代号 **Cinnamon Bun**（在 `frameworks/base/core/java/android/os/Build.java` 中为 `VERSION_CODES.CINNAMON_BUN = 37`，紧接着 `BAKLAVA = 36`）。源码引用均基于 AOSP 的 `main` 分支（开发主干，同时以 `android17-release` 分支发布），截取自 2026 年年中的状态。若 Android 17 新增或重塑了某个子系统，我们会加以说明，并指明全面覆盖该内容的章节。

本章为开篇。我们将精确界定 AOSP 是什么（以及它不是什么），从内核到应用纵览其架构，逐一走访源码树的各个目录，厘清各部分的维护者，回顾平台的版本历史，并勾勒出全书其余部分的路线图。
## 1.2 什么是 AOSP 与 Android（What is AOSP vs. Android）

“AOSP”和“Android”这两个术语经常被混用，但它们指的是不同的事物。理解这一区别是在源码层面使用该平台的基础。

### 1.2.1 AOSP：开源基础

AOSP —— 即 **Android 开源项目（Android Open Source Project）** —— 是 Google 根据 Apache 2.0 许可（部分组件采用 GPL、LGPL 和 BSD 许可）发布的完整、可编译的开源操作系统。它包括：

- 一个 **Linux 内核（Linux kernel）**（包含 Android 特定的补丁）
- 一个 **C 库（C library）**（Bionic，Android 自定义的 libc）
- 一个 **原生运行时（native runtime）** 和原生服务（包括 SurfaceFlinger、AudioFlinger、InputFlinger 等数十个）
- **Android 运行时（Android Runtime，ART）**，用于执行应用程序字节码
- **Java/Kotlin 框架（Java/Kotlin framework）**（即应用开发者使用的 `android.*` API）
- 一个 **构建系统（build system）**（Soong/Blueprint，并支持遗留 Make）
- **系统应用（System applications）**（设置、Launcher3、SystemUI、通讯录、拨号器、相机、日历等）
- 一个 **兼容性测试套件（Compatibility Test Suite，CTS）**，定义了“与 Android 兼容”的含义
- **硬件抽象层（Hardware Abstraction Layers，HAL）**，附有参考实现
- **开发者工具（Developer tools）**（adb、fastboot、模拟器配置）

你可以下载 AOSP，构建它，并刷入受支持的硬件（主要是 Google 的参考设备和 Android 模拟器），而无需 Google 的参与，只需访问源代码仓库即可。最终得到的是一个功能完整的操作系统——但它并非消费者所熟知的“Android”。

### 1.2.2 Google 移动服务：专有层

大多数消费设备上搭载的 Android 包含一个来自 Google 的大量专有层，称为 **Google 移动服务（Google Mobile Services，GMS）**。该层包括：

| 组件 | 描述 |
|---|---|
| **Google Play 商店（Google Play Store）** | 主要的应用市场 |
| **Google Play 服务（Google Play Services）** | 提供位置、认证、推送通知（FCM）、SafetyNet/Play Integrity 等数百个 API 的后台服务 |
| **Google 搜索/助理（Google Search / Assistant）** | 语音助理和搜索集成 |
| **Chrome** | 默认浏览器（替代 AOSP Browser2） |
| **Gmail** | 电子邮件客户端（替代 AOSP Email） |
| **Google 地图（Google Maps）** | 地图和导航 |
| **YouTube** | 视频流媒体 |
| **Google 相册（Google Photos）** | 照片管理（替代 AOSP Gallery） |
| **Google Play 保护机制（Google Play Protect）** | 安全扫描 |
| **Google 拨号器/通讯录（Google Dialer / Contacts）** | AOSP 应用的增强版 |
| **设置向导（SetupWizard）** | 首次开机引导体验 |

GMS 不是开源的。它通过一份称为 **移动应用分发协议（Mobile Application Distribution Agreement，MADA）** 的法律协议授权给原始设备制造商（OEM），该协议历来要求 OEM 捆绑一套最低限度的 Google 应用，并将它们放置在特定位置（例如，主屏幕上的 Google 搜索）。**Android 兼容性定义文档（Android Compatibility Definition Document，CDD）** 和 **CTS** 设定了技术要求；MADA 设定了商业要求。

这一区别具有重大影响：

1. **单独的 AOSP 是“去 Google 化”的。** 如果你从源码构建 AOSP 而不添加 GMS，你将得到一个功能齐全的操作系统，但没有 Google 帐号集成、没有 Play 商店、没有通过 FCM 的推送通知，也没有依赖 Google 的 API。Play 商店中的许多应用将无法正常运行，因为它们依赖于 Google Play 服务。

2. **自定义只读存储器（Custom ROMs）在这个间隙中运行。** 像 LineageOS、GrapheneOS、CalyxOS 和 /e/OS 这样的项目基于 AOSP 构建，要么完全排除 GMS，要么通过 Open GApps 或 MindTheGapps 等软件包可选地包含它，要么用开源替代品（microG）替换其功能。

3. **华为/荣耀（Huawei/Honor）是大规模使用无 GMS 的 AOSP 的最突出例子。** 在美国贸易限制阻止 Google 将 GMS 授权给华为之后，该公司推出了运行 AOSP 并搭载自家华为移动服务（Huawei Mobile Services，HMS）和 AppGallery 商店的设备。

### 1.2.3 OEM 层：厂商定制

在 AOSP 和消费设备之间还有另一层：**OEM 定制（OEM customization）**。主要 OEM 进行了大量修改：

| OEM | 定制品牌 | 关键修改 |
|---|---|---|
| **三星（Samsung）** | One UI | 自定义 SystemUI、多窗口增强、DeX 桌面模式、Knox 安全、S Pen 集成、自定义相机栈 |
| **小米（Xiaomi）** | MIUI / HyperOS | 深度定制的 UI、自启动器、控制中心、安全应用、双开应用支持 |
| **OPPO/一加（OPPO/OnePlus）** | ColorOS / OxygenOS | 自定义息屏显示（AOD）、搁架、禅定模式、自定义相册和相机 |
| **Google** | Pixel Experience | Material You 主题、Pixel 启动器、Pixel 独占功能、Tensor 特定优化 |
| **华为（Huawei）** | EMUI / HarmonyOS | 全面定制——华为逐步用自己的技术栈替换了 AOSP |
| **索尼（Sony）** | 类原生 | 相对接近 AOSP，并增强了相机、音频和显示功能 |
| **摩托罗拉（Motorola）** | My UX | 接近原生，增加了手势操作（切动两下手电筒、扭转相机） |

这些定制触及技术栈的每一层：内核（自定义驱动、调度器调整）、HAL（专有相机、音频和显示实现）、框架（自定义系统服务）、SystemUI（自定义状态栏、快速设置、锁屏）和应用（自定义启动器、相册、相机、设置）。

### 1.2.4 完整图景

消费设备上的完整 Android 技术栈可以理解为三个同心层：

```mermaid
graph TD
    subgraph AOSP
        K[Linux Kernel (GPLv2)]
        HAL[HALs (Hardware Abstraction Layer)]
        NAT[Native Services (Bionic, ART, etc.)]
        FWK[Android Framework (android.* APIs)]
        SYS[System Apps (Settings, Launcher3, etc.)]
        K --> HAL --> NAT --> FWK --> SYS
    end

    subgraph GMS
        GMS1[Google Play Store]
        GMS2[Google Play Services]
        GMS3[Google Apps (Gmail, Maps, etc.)]
        GMS1 --- GMS2 --- GMS3
    end

    subgraph OEM
        OEM1[Custom SystemUI / Launcher]
        OEM2[Custom HALs / Kernel Drivers]
        OEM3[Custom System Services]
        OEM4[Custom Apps]
        OEM1 --- OEM2 --- OEM3 --- OEM4
    end

    AOSP -->|加上| GMS
    GMS -->|加上| OEM
```

**本书的关键洞察：** 我们几乎完全专注于绿色层——AOSP 本身。这里是操作系统的核心。GMS 和 OEM 修改都构建在它之上，理解 AOSP 是理解它们两者的先决条件。

### 1.2.5 AOSP 许可

AOSP 并非基于单一许可。不同组件使用不同的许可，反映了它们的来源：

| 组件 | 许可 | 理由 |
|---|---|---|
| Linux 内核（Linux Kernel） | GPLv2 | 继承自上游 Linux |
| Bionic（libc） | BSD | 避免 GPL 感染用户空间；允许专有应用 |
| 框架（Framework, Java） | Apache 2.0 | 宽松；允许 OEM 修改而不必公开源码 |
| ART | Apache 2.0 | 与框架相同 |
| 工具链（Toolchain, LLVM/Clang） | Apache 2.0，附 LLVM 例外 | 上游 LLVM 许可 |
| 外部库（External libraries） | 多种 | 每个库保留其原始许可（MIT、BSD、LGPL 等） |
| CTS | Apache 2.0 | 允许 OEM 运行测试而无许可顾虑 |
| SELinux 策略 | 公共域（Public Domain） | 衍生自上游 SELinux |

为 Bionic 刻意选择 BSD 许可（而非 glibc 的 LGPL）是一项基础性决定，它使专有应用和专有 HAL 实现在法律上可以安全地链接 Android 的 C 库，而不会触发著佐权（copyleft）义务。这一决定是移动生态能够采用 Android 同时保留专有驱动和应用的原因之一。
## 1.3 AOSP 分层蛋糕：系统架构

Android 的架构是一个分层栈，每一层为上层提供服务，并消费下层的服务。理解这个栈——各个组件分布在哪里、什么组件与什么组件通信以及通过何种机制进行通信——是使用 AOSP 最重要的概念基础。

### 1.3.1 完整架构

```mermaid
graph TB
    subgraph Applications["Layer 7: Applications"]
        SystemApps["System Apps<br/>(SystemUI, Launcher3, Settings,<br/>Contacts, Dialer, Camera2)"]
        UserApps["User Apps<br/>(Third-party APKs)"]
    end

    subgraph FrameworkAPI["Layer 6: Framework APIs"]
        AndroidAPI["android.* packages<br/>(app, content, view, widget,<br/>media, location, telephony,<br/>net, os, graphics, ...)"]
    end

    subgraph FrameworkServices["Layer 5: Framework Services (system_server)"]
        AMS["ActivityManager<br/>Service"]
        WMS["WindowManager<br/>Service"]
        PMS["PackageManager<br/>Service"]
        PKMS["PowerManager<br/>Service"]
        IMS_FW["InputMethod<br/>ManagerService"]
        NMS["Notification<br/>ManagerService"]
        CMS["ConnectivityService"]
        TMS["TelephonyService"]
        Others["60+ more<br/>services"]
    end

    subgraph ART_Layer["Layer 4: Android Runtime"]
        ART["ART<br/>(AOT + JIT + Interpreter)"]
        CoreLibs["Core Libraries<br/>(libcore: java.*, javax.*,<br/>org.apache.*, android.icu.*)"]
        Zygote["Zygote Process<br/>(App process factory)"]
    end

    subgraph NativeLayer["Layer 3: Native Services & Libraries"]
        SF["SurfaceFlinger"]
        AF["AudioFlinger"]
        IF["InputFlinger"]
        MC["MediaCodec /<br/>MediaPlayerService"]
        CamSvc["CameraService"]
        SenSvc["SensorService"]
        NativeBinder["libbinder /<br/>libbinder_ndk"]
        Bionic_Lib["Bionic<br/>(libc, libm, libdl)"]
    end

    subgraph HAL_Layer["Layer 2: Hardware Abstraction Layer"]
        HIDL_HALs["HIDL HALs<br/>(Legacy: camera, audio,<br/>sensors, graphics)"]
        AIDL_HALs["AIDL HALs<br/>(Modern: power, vibrator,<br/>health, light)"]
        HWBinder["hwbinder /<br/>vndbinder"]
    end

    subgraph Kernel_Layer["Layer 1: Linux Kernel"]
        Drivers["Device Drivers<br/>(GPU, Camera, Touch,<br/>Modem, Sensors)"]
        Binder_Driver["Binder Driver<br/>(/dev/binder,<br/>/dev/hwbinder,<br/>/dev/vndbinder)"]
        Subsystems["Kernel Subsystems<br/>(Memory, Scheduler, Filesystems,<br/>Networking, Power)"]
        AndroidKernel["Android-specific<br/>(Binder, ashmem/memfd,<br/>ION/DMA-BUF, fuse)"]
    end

    Applications --> FrameworkAPI
    FrameworkAPI --> FrameworkServices
    FrameworkServices --> ART_Layer
    FrameworkServices --> NativeLayer
    ART_Layer --> NativeLayer
    NativeLayer --> HAL_Layer
    HAL_Layer --> Kernel_Layer

    style Applications fill:#fff9c4,stroke:#f9a825
    style FrameworkAPI fill:#e8f5e9,stroke:#2e7d32
    style FrameworkServices fill:#c8e6c9,stroke:#2e7d32
    style ART_Layer fill:#e3f2fd,stroke:#1565c0
    style NativeLayer fill:#e1f5fe,stroke:#0277bd
    style HAL_Layer fill:#f3e5f5,stroke:#7b1fa2
    style Kernel_Layer fill:#fce4ec,stroke:#c62828
```

让我们自底向上详细审视每一层。

### 1.3.2 第 1 层：Linux 内核（Linux Kernel）

Android 在 Linux 内核上运行。截至 Android 17，内核基于 **Linux 6.x 长期支持（LTS）** 分支（`android17-6.18` GKI 目标为 Linux 6.18，高于 Android 16 的 `android16-6.12`），并通过 **Android 通用内核（Android Common Kernel，ACK）** 和 **通用内核映像（Generic Kernel Image，GKI）** 计划管理 Android 特有的补丁。支持的内核分支及其生命周期记录在 `kernel/configs/kernel-lifetimes.xml` 中，每个分支的 GKI 配置片段存放在 `kernel/configs/` 下。

#### Android 特有的内核特性

Android 内核并非原版的 Linux。它包含了若干 Android 特有的子系统和驱动程序：

| 特性 | 用途 | 源码位置 |
|---|---|---|
| **Binder** | Android 的主要进程间通信（IPC）机制。一个内核驱动程序，提供基于事务的进程间通信。包含三个设备节点：`/dev/binder`（框架）、`/dev/hwbinder`（HAL）、`/dev/vndbinder`（供应商）。 | 内核中的 `drivers/android/binder.c` |
| **Ashmem / memfd** | 匿名共享内存。最初为 `ashmem`，现在正过渡到标准的 Linux `memfd_create`。用于在进程间共享大型数据（例如 GraphicBuffer）。 | `drivers/staging/android/`（旧版） |
| **ION / DMA-BUF Heaps** | 用于硬件缓冲区（GPU、相机、显示器）的内存分配器。ION 是 Android 特有的；DMA-BUF heaps 是其上游友好的替代方案。 | `drivers/dma-buf/` |
| **低内存终止器（Low Memory Killer）** | 在内存压力下终止后台进程。最初是 Android 特有的（`lowmemorykiller`），现在使用用户空间的 `lmkd` 并结合内核的 PSI（压力停滞信息，Pressure Stall Information）。 | 用户空间：`system/memory/lmkd/` |
| **fuse（用于存储）** | FUSE 文件系统提供了作用域存储（scoped storage）层。是应用文件访问的性能关键路径。 | 标准内核 fuse |
| **dm-verity** | 验证启动（verified boot）。确保系统分区未被篡改。 | `drivers/md/dm-verity*` |
| **SELinux** | 强制访问控制（Mandatory Access Control）。Android 使用严格的 SELinux 策略来限制每一个进程。 | 策略：`system/sepolicy/` |

#### 通用内核映像（GKI）

从 Android 12 开始，Google 引入了 **GKI** 架构以解决内核碎片化问题。其核心理念如下：

```mermaid
graph LR
    subgraph Before["Before GKI"]
        Upstream1["Upstream Linux LTS"] --> ACK1["Android Common Kernel"]
        ACK1 --> SoC1["SoC Kernel<br/>(Qualcomm / MediaTek / Samsung)"]
        SoC1 --> OEM1["OEM Kernel<br/>(Samsung / Xiaomi / etc.)"]
    end

    subgraph After["With GKI"]
        Upstream2["Upstream Linux LTS"] --> ACK2["Android Common Kernel"]
        ACK2 --> GKI2["Generic Kernel Image<br/>(Google-maintained, signed)"]
        GKI2 --> Modules["Vendor Modules<br/>(Loadable kernel modules<br/>for SoC/OEM drivers)"]
    end

    style Before fill:#fce4ec,stroke:#c62828
    style After fill:#e8f5e9,stroke:#2e7d32
```

在 GKI 之前，每台设备都有独特的内核：上游 Linux LTS 被 Google 分支（ACK），然后被 SoC 供应商再次分支（例如高通（Qualcomm）的 `msm-kernel`），接着又被 OEM 再次分支。这造成了严重的碎片化——设备搭载的内核可能落后上游数年，安全补丁需要数月才能传播开来。

GKI 提供了一个统一的、由 Google 构建的内核二进制文件，可在使用相同 Android 版本和内核版本的所有设备上通用。供应商特定的功能以 **可加载内核模块（LKM）** 和 **vendor_dlkm**（供应商动态加载内核模块）的形式交付，并驻留在独立的分区上。这意味着 Google 可以独立于供应商更新内核。

在 AOSP 源码树中，与内核相关的内容位于：

- `kernel/configs/` -- GKI 内核配置片段
- `kernel/prebuilts/` -- 用于开发的预构建内核映像
- `kernel/tests/` -- 内核测试套件

实际的内核源码通常通过内核清单单独获取（`repo init -u https://android.googlesource.com/kernel/manifest`），因为它非常庞大，而且大多数平台开发者无需修改它。

### 1.3.3 第 2 层：硬件抽象层（Hardware Abstraction Layer，HAL）

HAL 是 Android 用户空间与硬件特定驱动程序之间的接口。它使得 Android 可以在不修改框架的情况下运行在多样化的硬件上。

#### HAL 架构演进

Android 的 HAL 架构经历了显著演变：

```mermaid
timeline
    title HAL Architecture Evolution
    section Legacy (Android 1.0 - 7.x)
        2008-2016 : C-struct HALs
                   : hw_module_t / hw_device_t
                   : Loaded via dlopen() in-process
                   : No versioning, no stability
    section HIDL (Android 8.0 - 12)
        2017-2021 : Hardware Interface Definition Language
                   : Out-of-process HAL services
                   : hwbinder transport
                   : Strict versioning (major.minor)
                   : Enables Treble: framework/vendor split
    section AIDL (Android 11+)
        2020-present : Android Interface Definition Language
                      : Replaces HIDL for new HALs
                      : Uses standard binder transport
                      : Unified language for framework + HAL IPC
                      : NDK backend for vendor stability
```

**旧版 HAL**（Project Treble 之前）是直接加载到调用进程中的共享库。例如，相机 HAL 是一个通过 `dlopen()` 加载到 `cameraserver` 中的 `.so` 文件。这种方式虽然可行，但意味着 HAL 和框架耦合紧密——更新一个就需要更新另一个。

**Project Treble**（Android 8.0）引入了 **HIDL（硬件接口定义语言，Hardware Interface Definition Language）**，将 HAL 移至独立的进程中，通过 `hwbinder` 进行通信。这在框架和供应商实现之间创建了稳定、版本化的接口，从而实现了：

- **更快的系统更新**：OEM 可以在不修改供应商 HAL 的情况下更新 Android 框架
- **通用系统映像（Generic System Images，GSI）**：一个可在多设备上运行的单一系统映像
- **供应商测试套件（Vendor Test Suite，VTS）**：对 HAL 实现进行自动化测试

**稳定版 AIDL**（Android 11 及以上）现在是首选的 HAL 接口语言。它使用了多年来在应用到框架 IPC 中已使用的相同 AIDL，但具有供应商可以基于其实现的稳定 **NDK 后端**。新的 HAL 必须使用 AIDL 编写；HIDL 已冻结，不会再接受新接口。

#### HAL 接口目录

规范的 HAL 接口定义位于 `hardware/interfaces/` 下：

```
hardware/interfaces/
    audio/              -- Audio HAL (capture, playback, effects)
    automotive/         -- Automotive-specific HALs (vehicle, EVS)
    biometrics/         -- Fingerprint, face authentication
    bluetooth/          -- Bluetooth HAL
    boot/               -- Boot control HAL (A/B updates)
    broadcastradio/     -- FM/AM radio
    camera/             -- Camera HAL (camera2 API backend)
    cas/                -- Conditional Access System (DRM for broadcast)
    confirmationui/     -- Trusted UI confirmation
    contexthub/         -- Context Hub (always-on sensor processor)
    drm/                -- DRM plugin HAL (Widevine, etc.)
    dumpstate/          -- Bug report generation
    fastboot/           -- Fastboot HAL
    gatekeeper/         -- Password/PIN verification
    gnss/               -- GPS/GNSS location
    graphics/           -- Graphics HALs:
        allocator/      --   Gralloc (buffer allocation)
        composer/       --   HWC (hardware composer for display)
        mapper/         --   Buffer mapping
    health/             -- Battery/charging health
    identity/           -- Identity credential
    input/              -- Input classifier
    ir/                 -- Infrared (IR blaster)
    keymaster/          -- Cryptographic key management
    light/              -- LED/backlight control
    media/              -- Media codec (OMX/Codec2)
    memtrack/           -- Memory tracking
    neuralnetworks/     -- NNAPI (ML acceleration)
    nfc/                -- NFC
    power/              -- Power management, power hints
    radio/              -- Telephony radio (RIL replacement)
    secure_element/     -- Secure element access
    sensors/            -- Sensor HAL (accelerometer, gyro, etc.)
    soundtrigger/       -- Hotword detection
    thermal/            -- Thermal management
    tv/                 -- TV input framework
    usb/                -- USB HAL
    vibrator/           -- Haptic feedback
    wifi/               -- Wi-Fi HAL
    ... and more (60+ HAL interfaces total)
```

每个 HAL 接口目录包含定义接口的 `.aidl` 或 `.hal` 文件，以及默认的实现和 VTS（供应商测试套件）测试。

#### Treble 边界：VNDK 与供应商（Vendor）分区

Project Treble 在 **系统（system）分区**（框架，由 Google/OEM 更新）和 **供应商（vendor）分区**（HAL/驱动程序，由 SoC 供应商更新）之间建立了严格的边界：

```mermaid
graph LR
    subgraph System_Partition["System Partition (/system)"]
        FW["Framework"]
        SS["System Services"]
        SysApps["System Apps"]
    end

    subgraph Vendor_Partition["Vendor Partition (/vendor)"]
        VendorHALs["Vendor HAL<br/>Implementations"]
        VendorLibs["Vendor Libraries"]
        VendorFW["Vendor Firmware"]
    end

    subgraph Interfaces["Stable Interfaces"]
        AIDL_IF["AIDL HAL Interfaces"]
        HIDL_IF["HIDL HAL Interfaces"]
        VNDK["VNDK<br/>(Vendor NDK: stable<br/>system libraries)"]
    end

    System_Partition <--> Interfaces
    Interfaces <--> Vendor_Partition

    style System_Partition fill:#e8f5e9,stroke:#2e7d32
    style Vendor_Partition fill:#f3e5f5,stroke:#7b1fa2
    style Interfaces fill:#fff9c4,stroke:#f9a825
```

**VNDK（供应商原生开发套件，Vendor NDK）** 是供应商代码允许链接的系统库集合。供应商代码不能链接任意的系统库——只能链接 VNDK 中的那些。这通过在构建时和运行时通过 **链接器命名空间（linker namespace）**（在 `system/linkerconfig/` 中配置）来强制执行。

### 1.3.4 第 3 层：原生（Native）服务与库

在内核和 HAL 之上，坐落着丰富的原生（C/C++）服务与库层。它们是系统的主力——负责处理显示合成、音频混音、输入分发、媒体播放等工作。

#### 核心原生服务

```mermaid
graph TB
    subgraph NativeServices["Native Services (C/C++)"]
        SF["SurfaceFlinger<br/><i>frameworks/native/services/<br/>surfaceflinger/</i>"]
        AF["AudioFlinger<br/><i>frameworks/av/services/<br/>audioflinger/</i>"]
        IF["InputFlinger<br/><i>frameworks/native/services/<br/>inputflinger/</i>"]
        CS["CameraService<br/><i>frameworks/av/services/<br/>camera/</i>"]
        MS["MediaPlayerService<br/><i>frameworks/av/media/<br/>libmediaplayerservice/</i>"]
        SS_native["SensorService<br/><i>frameworks/native/services/<br/>sensorservice/</i>"]
        GPU["GpuService<br/><i>frameworks/native/services/<br/>gpuservice/</i>"]
        IPCS["ServiceManager<br/>(Native)<br/><i>frameworks/native/cmds/<br/>servicemanager/</i>"]
    end

    subgraph NativeLibs["Core Native Libraries"]
        Binder["libbinder<br/><i>frameworks/native/<br/>libs/binder/</i>"]
        BionicLib["Bionic (libc/libm/libdl)<br/><i>bionic/</i>"]
        GUI["libgui (Surface/BufferQueue)<br/><i>frameworks/native/<br/>libs/gui/</i>"]
        UI["libui (Graphic types)<br/><i>frameworks/native/<br/>libs/ui/</i>"]
        Input["libinput<br/><i>frameworks/native/<br/>libs/input/</i>"]
        Utils["libutils / libcutils<br/><i>system/core/<br/>libutils/ libcutils/</i>"]
    end

    SF --> GUI
    SF --> UI
    AF --> Binder
    IF --> Input
    CS --> Binder
    MS --> Binder
    NativeServices --> NativeLibs
    NativeLibs --> BionicLib

    style NativeServices fill:#e1f5fe,stroke:#0277bd
    style NativeLibs fill:#e0f7fa,stroke:#00695c
```

让我们仔细审视最重要的原生服务：

**SurfaceFlinger**（`frameworks/native/services/surfaceflinger/`）是显示合成器。你在 Android 设备上看到的每一帧都是由 SurfaceFlinger 合成的。它通过 `BufferQueue` 机制接收应用窗口的缓冲区，使用 GPU（客户端合成）或显示硬件（通过 HWC HAL 进行硬件合成）将它们合成在一起，并将最终帧发送到显示器。SurfaceFlinger 管理多个显示器，处理 VSYNC 时序，并与 system_server 中的 WindowManagerService 协调窗口布局和可见性。

**AudioFlinger**（`frameworks/av/services/audioflinger/`）是音频混合器和路由器。它从应用和系统服务接收音频数据，根据音频类型（音乐、通知、闹钟、语音通话）混合多个音频流，应用音效，并将混合后的音频路由到适当的输出设备（通过 Audio HAL）。它处理采样率转换、声道映射和延迟管理。

**InputFlinger**（`frameworks/native/services/inputflinger/`）从内核的 `/dev/input/` 设备（触摸、键盘、鼠标、游戏手柄）读取原始输入事件，对其分类，并将其分发到正确的窗口。**InputDispatcher** 组件维护窗口到输入通道的映射，确保触摸事件到达触摸点下的窗口，键盘事件到达焦点窗口，并且系统手势（返回、主页、最近应用）在到达应用之前被拦截。

**CameraService**（`frameworks/av/services/camera/`）在 Camera2 API（应用使用）和 Camera HAL（供应商实现）之间居中协调。它管理相机设备生命周期、请求处理和流管理。

**MediaPlayerService / MediaCodecService**（`frameworks/av/`）提供媒体播放和编码功能。Codec2 框架（初始 OMX/Stagefright 架构的后继者）管理用于视频和音频的硬件和软件编解码器。

**ServiceManager**（`frameworks/native/cmds/servicemanager/`）是原生 Binder 服务注册表。每个希望通过 Binder 访问的系统服务都向 ServiceManager 注册。客户端通过名称查找服务。实际上存在三个 ServiceManager：一个用于框架 binder（`/dev/binder`），一个用于硬件 binder（`/dev/hwbinder`，由 `hwservicemanager` 管理），以及一个用于供应商 binder（`/dev/vndbinder`，由 `vndservicemanager` 管理）。

#### Bionic：Android 的 C 库

Bionic（`bionic/`）是 Android 定制的 C 库。它 **不是** glibc。Bionic 是从头开发的（整合了 BSD 的部分代码），具有以下特定目标：

1. **体积小巧**：移动设备内存有限。Bionic 比 glibc 小得多。
2. **快速启动**：`dlopen()`、`pthread_create()` 等常见操作针对移动工作负载进行了优化。
3. **BSD 许可证**：避免了 LGPL，后者要求 OEM 为用户提供替换 C 库的方法。
4. **Android 特有功能**：属性系统（`__system_property_get`）、Android 日志（`__android_log_print`）、Binder 支持。

Bionic 包含：

- `bionic/libc/` -- C 库本身
- `bionic/libm/` -- 数学库
- `bionic/libdl/` -- 动态链接器库
- `bionic/linker/` -- 动态链接器（`/system/bin/linker64`），负责在运行时加载共享库并解析符号

`bionic/linker/` 中的动态链接器尤为重要，因为它实现了 **链接器命名空间（linker namespace）** 隔离，这强制执行了 Treble 边界。不同的命名空间（default、sphal、vndk、rs）控制哪些库对哪些进程可见，防止供应商代码访问不稳定的系统库。

### 1.3.5 第 4 层：Android 运行时（Android Runtime，ART）

Android 运行时（`art/`）执行应用字节码。ART 在 Android 5.0（Lollipop）中取代 Dalvik 成为默认运行时。

#### ART 编译流程

```mermaid
graph LR
    Source["Java/Kotlin<br/>Source Code"] --> Compiler["javac / kotlinc"]
    Compiler --> Bytecode[".class files<br/>(Java bytecode)"]
    Bytecode --> D8["D8/R8<br/>(Dex compiler)"]
    D8 --> DEX[".dex files<br/>(Dalvik bytecode)"]
    DEX --> APK["APK"]

    subgraph Device["On Device"]
        APK --> dex2oat["dex2oat<br/>(AOT compiler)"]
        dex2oat --> OAT[".oat / .art / .vdex<br/>(Native code +<br/>optimized dex)"]
        APK --> JIT["JIT Compiler<br/>(Runtime)"]
        JIT --> JITCode["JIT-compiled<br/>code in memory"]
        APK --> Interp["Interpreter<br/>(Fallback)"]
    end

    style Source fill:#fff9c4,stroke:#f9a825
    style DEX fill:#e8f5e9,stroke:#2e7d32
    style Device fill:#e3f2fd,stroke:#1565c0
```

ART 使用 **多层编译策略**：

1. **解释器（Interpreter）**：逐条执行字节码指令。最慢但始终可用。用于调试和执行次数极少的代码。

2. **即时（JIT）编译器**：在运行时将热点方法编译成本地代码。JIT 会对代码执行进行剖析，并将剖析数据保存到磁盘。

3. **预先（AOT）编译器**（`dex2oat`）：利用 JIT 生成的剖析文件，在空闲时间或安装时将常用方法预编译成本地代码。这是 Android 7.0 引入的 **配置文件引导优化（Profile-Guided Optimization，PGO）** 方法。

4. **云端配置文件**（Android 9 及以上）：Google Play 分发从其他用户收集的聚合配置文件。当你安装一个应用时，`dex2oat` 就可以利用云端配置文件，在你尚未运行该应用之前就编译最常用的方法。

`art/` 中的 ART 源码树包含：

- `art/runtime/` -- 运行时本身（垃圾回收、类加载、JNI、线程）
- `art/compiler/` -- JIT 和 AOT 编译器
- `art/dex2oat/` -- AOT 编译工具
- `art/libartbase/` -- 基础工具库
- `art/libdexfile/` -- DEX 文件解析
- `art/libnativebridge/` -- 用于在 x86 上运行 ARM 应用的原生桥接（由 Berberis/Houdini 转换使用）
- `art/libnativeloader/` -- 带命名空间隔离的库加载
- `art/odrefresh/` -- ART 模块产物的设备端刷新
- `art/openjdkjvm/` -- JVM 接口实现
- `art/openjdkjvmti/` -- JVMTI（调试/剖析）接口
- `art/profman/` -- 用于 PGO 的配置文件管理器
- `art/imgdiag/` -- 启动映像诊断

#### Zygote：进程工厂

```mermaid
sequenceDiagram
    participant Init as init
    participant Zygote as Zygote
    participant SS as system_server
    participant AMS as ActivityManagerService
    participant App as Application Process

    Init->>Zygote: Start zygote (app_process)
    Note over Zygote: Preload classes<br/>Preload resources<br/>Initialize ART
    Zygote->>SS: Fork system_server
    Note over SS: Start 100+ system services
    SS->>AMS: Start ActivityManagerService

    Note over AMS: User launches app
    AMS->>Zygote: Request new process<br/>(socket command)
    Zygote->>App: fork()
    Note over App: Specialize:<br/>Set UID/GID<br/>Set SELinux context<br/>Load APK<br/>Call Application.onCreate()
    App->>AMS: attachApplication()
    AMS->>App: Schedule Activity launch
```

**Zygote**（`frameworks/base/cmds/app_process/` 和 `system/zygote/`）是 Android 最重要的架构创新之一。它是所有应用进程和 `system_server` 的父进程。

当 Android 启动时：

1. `init` 进程启动 `zygote`（严格来说是 `app_process64` 二进制文件）
2. Zygote 初始化 ART 运行时
3. Zygote **预加载（preloads）** 所有应用需要的数千个 Java 类和资源
4. Zygote 进入一个循环，在一个 Unix 域套接字上监听命令

当需要一个新的应用进程时：

1. `ActivityManagerService` 向 Zygote 的套接字发送命令
2. Zygote 调用 `fork()`，创建一个子进程
3. 子进程通过 **写时复制（copy-on-write）** 内存共享继承所有预加载的类和资源
4. 子进程随即进行特殊化（specializes）：设置其 UID、GID、SELinux 上下文，加载应用的 APK，并开始执行

这种基于 `fork` 的架构使得 Android 的应用程序启动速度极快。如果没有 Zygote，每个应用都需要从零开始启动一个新的 ART 实例，加载并验证数千个类，并解析框架资源——这个过程可能需要好几秒。有了 Zygote，`fork()` 只需几毫秒，并且共享页面意味着占用的物理内存更少。

### 1.3.6 第 5 层：框架服务（framework services，即 system_server）

`system_server` 进程是 Android 框架的核心。它是 Zygote `fork` 的第一个进程，并且托管了 **超过 100 项系统服务**，这些服务共同管理用户体验的方方面面。

#### system_server 服务目录

`system_server` 中的服务在源码树中位于 `frameworks/base/services/core/java/com/android/server/` 目录下。该目录包含超过 100 个子目录：

```mermaid
graph TB
    subgraph SS["system_server Process"]
        subgraph Core["Core Services"]
            AMS_detail["ActivityManagerService<br/><i>(am/) - Process lifecycle,<br/>activity stack, tasks, broadcasts</i>"]
            WMS_detail["WindowManagerService<br/><i>(wm/) - Window layout, z-order,<br/>transitions, display management</i>"]
            PMS_detail["PackageManagerService<br/><i>(pm/) - APK install/uninstall,<br/>package queries, permissions</i>"]
            PWR["PowerManagerService<br/><i>(power/) - Wake locks, screen state,<br/>suspend, battery saver</i>"]
        end

        subgraph Input_UI["Input & UI Services"]
            IMMS["InputMethodManagerService<br/><i>(inputmethod/) - Keyboard<br/>management</i>"]
            INPUT["InputManagerService<br/><i>(input/) - Input dispatch policy</i>"]
            ACC["AccessibilityManagerService<br/><i>(accessibility/) - Screen readers,<br/>a11y overlays</i>"]
            NOTIF["NotificationManagerService<br/><i>(notification/) - Notification<br/>management and policies</i>"]
            WALL["WallpaperManagerService<br/><i>(wallpaper/) - Wallpaper<br/>rendering</i>"]
        end

        subgraph System["System Management"]
            ALARM["AlarmManagerService<br/><i>(Alarm scheduling)</i>"]
            JOB["JobSchedulerService<br/><i>(Background job management)</i>"]
            BATTERY["BatteryService<br/><i>(Battery monitoring)</i>"]
            STORAGE["StorageManagerService<br/><i>(storage/) - Volume management,<br/>encryption</i>"]
            DEVICE["DevicePolicyManagerService<br/><i>(devicepolicy/) - Enterprise<br/>management, MDM</i>"]
        end

        subgraph Connectivity["Connectivity Services"]
            CONN["ConnectivityService<br/><i>(connectivity/) - Network<br/>management</i>"]
            WIFI["WifiService<br/><i>(Mainline module)</i>"]
            BT["BluetoothService<br/><i>(Mainline module)</i>"]
            TELE["TelephonyService<br/><i>(telecom/) - Call management</i>"]
            LOC["LocationManagerService<br/><i>(location/) - GPS, network<br/>location providers</i>"]
        end

        subgraph Media_HW["Media & Hardware"]
            DISP["DisplayManagerService<br/><i>(display/) - Display<br/>configuration and policies</i>"]
            AUDIO["AudioService<br/><i>(audio/) - Volume, routing,<br/>focus management</i>"]
            CAM["CameraServiceProxy<br/><i>(camera/) - Camera policy,<br/>multi-camera</i>"]
            SENSOR["SensorService (JNI)<br/><i>(sensors/) - Sensor policies</i>"]
            VIBR["VibratorManagerService<br/><i>(vibrator/) - Haptic patterns</i>"]
        end
    end

    style SS fill:#f5f5f5,stroke:#424242
    style Core fill:#c8e6c9,stroke:#2e7d32
    style Input_UI fill:#bbdefb,stroke:#1565c0
    style System fill:#fff9c4,stroke:#f9a825
    style Connectivity fill:#d1c4e9,stroke:#512da8
    style Media_HW fill:#ffccbc,stroke:#bf360c
```

以下是 `frameworks/base/services/core/java/com/android/server/` 目录下服务子目录的更完整列表：

| 目录 | 服务 | 职责 |
|---|---|---|
| `am/` | ActivityManagerService | 进程生命周期、Activity 栈、任务（task）、最近应用、广播、内容提供器（content provider）、OOM 调整 |
| `wm/` | WindowManagerService | 窗口层次结构、Z 顺序、输入焦点、显示布局、过渡动画、旋转 |
| `pm/` | PackageManagerService | APK 安装、卸载、包解析、权限管理、Intent 解析 |
| `power/` | PowerManagerService | 唤醒锁、屏幕开关、打盹/空闲模式、电池节省、挂起 |
| `display/` | DisplayManagerService | 显示生命周期、亮度、色彩模式、显示策略 |
| `input/` | InputManagerService | 输入设备管理、按键映射、输入分发策略 |
| `inputmethod/` | InputMethodManagerService | 软键盘管理、输入法（IME）切换 |
| `notification/` | NotificationManagerService | 通知发布、排序、策略、勿扰模式 |
| `audio/` | AudioService | 音量控制、音频路由、音频焦点、音效 |
| `connectivity/` | ConnectivityService | 网络管理、默认网络选择、VPN |
| `location/` | LocationManagerService | 位置提供者、地理围栏、GNSS 管理 |
| `telecom/` | TelecomService | 通话管理、通话路由、通话中界面 |
| `camera/` | CameraServiceProxy | 相机访问策略、多摄像头协调 |
| `storage/` | StorageManagerService | 卷管理、加密、融合存储（adoption） |
| `content/` | ContentService | 内容观察者通知、同步管理 |
| `accounts/` | AccountManagerService | 账户管理、认证令牌 |
| `clipboard/` | ClipboardService | 系统剪贴板 |
| `accessibility/` | AccessibilityManagerService | 无障碍事件分发、无障碍服务（a11y services） |
| `app/` | ActivityTaskManagerService | 任务和 Activity 管理（从 AMS 分离） |
| `backup/` | BackupManagerService | 应用备份和恢复 |
| `biometrics/` | BiometricService | 指纹、面部、虹膜认证 |
| `companion/` | CompanionDeviceManagerService | 配对设备管理（手表等） |
| `dreams/` | DreamManagerService | 屏幕保护程序（Daydream）管理 |
| `hdmi/` | HdmiControlService | HDMI-CEC 控制 |
| `incident/` | IncidentManager | 错误报告（Bug report）/ 事件管理 |
| `integrity/` | AppIntegrityManagerService | APK 完整性验证 |
| `lights/` | LightsService | LED 和背光控制 |
| `locksettings/` | LockSettingsService | PIN 码、图案、密码管理 |
| `media/` | MediaSessionService | 媒体会话管理、传输控件 |
| `net/` | NetworkManagementService | 底层网络配置（iptables、路由） |
| `om/` | OverlayManagerService | 运行时资源叠加层（主题化） |
| `people/` | PeopleService | 对话、快捷方式、与人相关的功能 |
| `permission/` | PermissionManagerService | 运行时权限授予与策略 |
| `policy/` | PhoneWindowManager | 硬件按键处理、系统手势策略 |
| `role/` | RoleManagerService | 默认应用角色（浏览器、拨号器、短信） |
| `search/` | SearchManagerService | 搜索框架 |
| `security/` | SecurityStateManager | 安全补丁级别跟踪 |
| `selinux/` | SELinuxService | SELinux 策略管理 |
| `slice/` | SliceManagerService | Slice 内容（应用内容预览） |
| `statusbar/` | StatusBarManagerService | 状态栏图标和通知栏协调 |
| `trust/` | TrustManagerService | 信任代理（Smart Lock） |
| `tv/` | TvInputManagerService | 电视输入框架 |
| `uri/` | UriGrantsManagerService | URI 权限授予 |
| `vibrator/` | VibratorManagerService | 触觉反馈模式 |
| `wallpaper/` | WallpaperManagerService | 壁纸渲染和管理 |
| `webkit/` | WebViewUpdateService | WebView 包管理 |

而以上列表并非全部——总共有超过 100 个子目录。每项服务都通过 Binder IPC 与应用和其他服务通信，并通过 AIDL 定义的接口对外暴露其功能。

#### system_server 启动过程

当 `system_server` 启动时（从 Zygote fork 出来），它会按照 `SystemServer.java`（`frameworks/base/services/java/com/android/server/SystemServer.java`）中定义的特定顺序初始化各项服务：

```mermaid
sequenceDiagram
    participant Z as Zygote
    participant SS as SystemServer
    participant SM as ServiceManager

    Z->>SS: fork() + exec
    SS->>SS: startBootstrapServices()
    Note over SS: Installer<br/>DeviceIdentifiersPolicyService<br/>UriGrantsManagerService<br/>ActivityManagerService<br/>PowerManagerService<br/>RecoverySystemService<br/>PackageManagerService<br/>UserManagerService<br/>OverlayManagerService<br/>SensorPrivacyService

    SS->>SS: startCoreServices()
    Note over SS: BatteryService<br/>UsageStatsService<br/>WebViewUpdateService<br/>CachedDeviceStateService<br/>BinderCallsStatsService

    SS->>SS: startOtherServices()
    Note over SS: (80+ services)<br/>WindowManagerService<br/>InputManagerService<br/>AudioService<br/>ConnectivityService<br/>NotificationManagerService<br/>LocationManagerService<br/>... and many more

    SS->>SS: startApexServices()
    Note over SS: Services from Mainline modules

    SS->>SM: Register all services
    Note over SM: Services now discoverable<br/>via Binder
```

服务启动分为四个阶段：

1. **引导服务（Bootstrap services）** -- 系统运行所需的最基本部分（AMS、PMS、PowerManager）
2. **核心服务（Core services）** -- 必要但非引导所必需的服务（Battery, UsageStats）
3. **其他服务（Other services）** -- 所有其余的服务（Window, Input, Audio, Connectivity, Notification, Location 等）
4. **APEX 服务（APEX services）** -- 来自 Mainline 模块的服务

### 1.3.7 第 6 层：框架 API（Application Programming Interface）

框架 API 层（`frameworks/base/core/java/android/`）是应用开发者与之交互的部分。它是 Android 平台的公开接口，文档位于 developer.android.com，并按 API 级别进行版本控制。

`android.*` 包层级结构大约包含 50 个顶层包：

| 包名 | 用途 |
|---|---|
| `android.app` | Activity, Service, Application, Fragment, Notification, Dialog |
| `android.content` | ContentProvider, ContentResolver, Intent, Context, SharedPreferences |
| `android.view` | View, ViewGroup, Window, MotionEvent, KeyEvent, Surface |
| `android.widget` | TextView, Button, RecyclerView, ImageView 以及所有标准控件 |
| `android.os` | Binder, Handler, Looper, Bundle, Parcel, Process, SystemClock |
| `android.graphics` | Canvas, Paint, Bitmap, drawable.*, animation.* |
| `android.media` | MediaPlayer, MediaRecorder, AudioTrack, AudioRecord, MediaCodec |
| `android.net` | ConnectivityManager, NetworkInfo, Uri, wifi.* |
| `android.telephony` | TelephonyManager, SmsManager, PhoneStateListener |
| `android.location` | LocationManager, LocationListener, Geocoder |
| `android.hardware` | Camera2 API, SensorManager, usb.*, biometrics.* |
| `android.database` | SQLite 封装, Cursor, ContentValues |
| `android.provider` | Contacts, MediaStore, Settings, CallLog |
| `android.security` | KeyStore, KeyChain |
| `android.accounts` | AccountManager |
| `android.animation` | ValueAnimator, ObjectAnimator, AnimatorSet |
| `android.transition` | Scene, Transition 框架 |
| `android.speech` | 语音识别, 文本转语音 |
| `android.print` | 打印框架 |
| `android.service` | 各种服务类型的抽象基类 |
| `android.permission` | 权限相关 API |
| `android.util` | Log, TypedValue, SparseArray, ArrayMap |
| `android.text` | Spannable, TextWatcher, Html, Editable |
| `android.webkit` | WebView, WebSettings, WebChromeClient |

以上每个包中包含的类本质上都是 Binder 客户端代理。当你调用 `startActivity()` 时，`Activity` 类（位于 `android.app`）调用到 `ActivityTaskManager`，后者再调用到一个 `IActivityTaskManager.Stub.Proxy`，该代理向 `system_server` 中的 `ActivityTaskManagerService` 发起一个 Binder 事务。这种模式——**客户端代理封装了到服务端实现的 Binder IPC**——在整个 Android 框架中普遍存在。

### 1.3.8 第 7 层：应用（Applications）

栈的顶层是应用层——包括随操作系统发布的系统应用和用户安装的应用。

#### AOSP 中的系统应用

AOSP 在 `packages/apps/` 中提供了大量系统应用：

| 应用 | 目录 | 描述 |
|---|---|---|
| **SystemUI** | `frameworks/base/packages/SystemUI/` | 状态栏、通知栏、快捷设置、锁屏、音量对话框、电源菜单、最近应用、画中画 |
| **Launcher3** | `packages/apps/Launcher3/` | 主屏幕、应用抽屉、小部件、工作区 |
| **Settings** | `packages/apps/Settings/` | 系统设置应用 |
| **Contacts** | `packages/apps/Contacts/` | 联系人管理 |
| **Dialer** | `packages/apps/Dialer/` | 电话拨号器和通话管理 |
| **Camera2** | `packages/apps/Camera2/` | 相机应用 |
| **Calendar** | `packages/apps/Calendar/` | 日历应用 |
| **Messaging** | `packages/apps/Messaging/` | 短信/彩信应用 |
| **DeskClock** | `packages/apps/DeskClock/` | 时钟、闹钟、计时器、秒表 |
| **Music** | `packages/apps/Music/` | 基本音乐播放器 |
| **Gallery2** | `packages/apps/Gallery2/` | 照片图库 |
| **DocumentsUI** | `packages/apps/DocumentsUI/` | 文件管理器（存储访问框架界面） |
| **Browser2** | `packages/apps/Browser2/` | 基于 WebView 的浏览器 |
| **KeyChain** | `packages/apps/KeyChain/` | 证书管理 |
| **CertInstaller** | `packages/apps/CertInstaller/` | 证书安装 |
| **ManagedProvisioning** | `packages/apps/ManagedProvisioning/` | 企业设备配置（工作资料） |
| **Stk** | `packages/apps/Stk/` | SIM 卡工具包 |
| **StorageManager** | `packages/apps/StorageManager/` | 存储管理 |
| **ThemePicker** | `packages/apps/ThemePicker/` | Material You 主题定制 |
| **Traceur** | `packages/apps/Traceur/` | 系统跟踪（开发者工具） |
| **WallpaperPicker2** | `packages/apps/WallpaperPicker2/` | 壁纸选择 |
| **TV** | `packages/apps/TV/` | Android TV 启动器和 EPG |

SystemUI 值得特别提及，因为它并非一个典型的应用——它是一个拥有系统特权的进程，提供核心用户界面组件：状态栏、通知栏、快捷设置面板、锁屏、音量对话框、电源菜单、画中画控制、最近应用界面（在某些配置中）等。它运行在自己的进程（`com.android.systemui`）中，拥有较高的权限，并与 `WindowManagerService` 及其他系统服务深度集成。

#### 内容提供器（Content Providers）

AOSP 还在 `packages/providers/` 中提供了系统内容提供器：

| 提供器 | 描述 |
|---|---|
| `ContactsProvider` | 联系人数据库（contacts2.db） |
| `MediaProvider` | 媒体数据库（图片、视频、音频）和作用域存储（scoped storage） |
| `CalendarProvider` | 日历事件和提醒 |
| `TelephonyProvider` | 短信/彩信消息、运营商配置 |
| `DownloadProvider` | 系统下载管理器 |
| `SettingsProvider` | 系统、安全及全局设置 |
| `BlockedNumberProvider` | 被阻止的电话号码 |
| `UserDictionaryProvider` | 自定义键盘词典 |
| `BookmarkProvider` | 浏览器书签（旧版） |

---
## 1.4 仓库结构：完整指南

AOSP（Android 开源项目）源码树非常庞大。一次完整的检出（checkout），包括预构建工具链（prebuilt toolchains）和所有默认仓库，可能超过 300 GB。理解顶层目录结构对于高效浏览代码库（codebase）至关重要。

源码由 `repo` 管理，这是一个基于 Git 构建的工具。`.repo/manifest.xml` 文件定义了完整的 Git 仓库集以及它们被检出的位置。一个典型的 AOSP 检出包含超过 1,000 个独立的 Git 仓库，每个仓库对应源码树中的一个子目录。

### 1.4.1 目录地图

以下是 AOSP 源码树中顶层目录的全面列表，包括其用途、大致大小占比以及对不同类型开发者的重要性。

```mermaid
graph TB
    subgraph AOSP["AOSP Source Tree"]
        subgraph Runtime["Runtime & Core"]
            art["art/"]
            bionic["bionic/"]
            libcore["libcore/"]
            libnativehelper["libnativehelper/"]
            dalvik["dalvik/"]
        end

        subgraph Framework["Framework"]
            frameworks["frameworks/"]
            packages["packages/"]
        end

        subgraph BuildSys["Build System"]
            build["build/"]
            toolchain["toolchain/"]
            prebuilts["prebuilts/"]
        end

        subgraph Platform["Platform & Hardware"]
            system["system/"]
            hardware["hardware/"]
            device["device/"]
            kernel["kernel/"]
            bootable["bootable/"]
            trusty["trusty/"]
        end

        subgraph Testing["Testing & Development"]
            cts["cts/"]
            test["test/"]
            platform_testing["platform_testing/"]
            development["development/"]
            tools["tools/"]
            developers["developers/"]
            sdk["sdk/"]
            pdk["pdk/"]
        end

        subgraph Libraries["External Libraries"]
            external["external/"]
        end
    end

    style Runtime fill:#e3f2fd,stroke:#1565c0
    style Framework fill:#e8f5e9,stroke:#2e7d32
    style BuildSys fill:#fff9c4,stroke:#f9a825
    style Platform fill:#f3e5f5,stroke:#7b1fa2
    style Testing fill:#fce4ec,stroke:#c62828
    style Libraries fill:#e0f2f1,stroke:#00695c
```

### 1.4.2 运行时和核心库

#### `art/` -- Android 运行时（Android Runtime）

Android 运行时（Android Runtime）是执行所有 Java/Kotlin 应用代码和框架代码的虚拟机。

```
art/
    runtime/          -- Core runtime: GC, class linker, JNI, threads, monitors
    compiler/         -- Optimizing compiler (for JIT and AOT)
    dex2oat/          -- Ahead-of-time compilation tool
    libdexfile/       -- DEX file format parser and verifier
    libartbase/       -- Base utilities shared across ART components
    libartservice/    -- ART service (manages compilation on device)
    libarttools/      -- Tools library
    libartpalette/    -- Platform abstraction layer
    libnativebridge/  -- Native bridge (for ISA translation, e.g., ARM on x86)
    libnativeloader/  -- Library loading with namespace isolation
    odrefresh/        -- On-device refresh of boot image artifacts
    openjdkjvm/       -- JVM TI and JNI interface implementation
    openjdkjvmti/     -- JVMTI implementation (for debuggers/profilers)
    profman/          -- Profile manager (processes JIT profiles for PGO)
    imgdiag/          -- Boot image diagnostics
    dexdump/          -- DEX file disassembler
    dexlist/          -- DEX file lister
    oatdump/          -- OAT file disassembler
    dalvikvm/         -- ART entry point (dalvikvm command)
    adbconnection/    -- ADB-based debugging connection
    sigchainlib/      -- Signal chain management (for native signal handlers)
    perfetto_hprof/   -- Heap profiling via Perfetto
    test/             -- Extensive test suite (thousands of tests)
    benchmark/        -- Performance benchmarks
    tools/            -- Development utilities
    build/            -- Build configuration
```

**谁该关注此目录：** 运行时工程师、垃圾回收（garbage collection）研究人员、JIT/AOT 编译器开发者，以及任何调试类加载（class loading）或 JNI 问题的人。

#### `bionic/` -- Android 的 C 库

Bionic 是 Android 的 C 库（C library）、数学库和动态链接器（dynamic linker）。

```
bionic/
    libc/             -- C library implementation
        arch-arm/     --   ARM-specific assembly (memcpy, strcmp, etc.)
        arch-arm64/   --   ARM64-specific assembly
        arch-riscv64/ --   RISC-V 64-bit assembly
        arch-x86/     --   x86-specific assembly
        arch-x86_64/  --   x86_64-specific assembly
        bionic/       --   Core C library sources (pthread, malloc, stdio, etc.)
        dns/          --   DNS resolver
        include/      --   C library headers
        kernel/       --   Kernel header wrappers (auto-generated from kernel)
        malloc_debug/ --   Memory debugging tools
        stdio/        --   Standard I/O implementation
        stdlib/       --   Standard library (qsort, bsearch, etc.)
        string/       --   String operations
        system_properties/ -- Android property system client
        upstream-*    --   Code imported from OpenBSD, FreeBSD, NetBSD
    libm/             -- Math library (sin, cos, sqrt, etc.)
    libdl/            -- Dynamic loading library (dlopen, dlsym)
    libstdc++/        -- Minimal C++ standard library (full C++ is libc++)
    linker/           -- Dynamic linker (/system/bin/linker64)
    tests/            -- Test suite
    benchmarks/       -- Performance benchmarks
    tools/            -- Maintenance tools (header generation, symbol checking)
    apex/             -- APEX module configuration
    docs/             -- Documentation
```

**谁该关注此目录：** 在 C 级别工作的原生（native）开发者，任何调试内存问题（malloc_debug）、链接器/加载器（linker/loader）问题或架构特定行为的人。`linker/` 子目录对于理解命名空间隔离（namespace isolation）和 Treble 供应商边界（vendor boundary）至关重要。

#### `libcore/` -- Java 核心库

Android 的 Java 标准库实现。

```
libcore/
    dalvik/           -- Dalvik-specific classes (system, bytecode)
    dom/              -- DOM XML implementation
    harmony-tests/    -- Apache Harmony compatibility tests
    json/             -- org.json (JSON parsing)
    luni/             -- Main library: java.*, javax.*, sun.misc.*
    mmodules/         -- Mainline module boundaries
    ojluni/           -- OpenJDK-derived code (java.util, java.io, etc.)
    xml/              -- XML parsing (SAX, XPath)
```

这些库提供了 `java.lang`、`java.util`、`java.io`、`java.net`、`java.nio`、`java.security`、`java.sql`、`javax.crypto` 和其他标准 Java API。与标准 JDK 不同，Android 的实现经过了大量修改：它使用 Bionic 而非 glibc，使用 `android.icu` 替代部分 `java.text` 功能，并且拥有 Android 特定的安全提供程序。

**谁该关注此目录：** 任何调试 Android 上 Java 标准库行为的人，或者正在开发 ART Mainline 模块的人。

#### `libnativehelper/` -- JNI 辅助库

简化和辅助 JNI（Java Native Interface）编码的实用工具库：

```
libnativehelper/
    header_only_include/  -- Header-only JNI helpers
    include/              -- Public headers
    include_jni/          -- JNI specification headers (jni.h)
    tests/                -- Tests
```

提供 `JNIHelp.h`，其中包含诸如 `jniRegisterNativeMethods()`、`jniThrowException()` 和 `jniCreateString()` 等函数，可减少整个平台中 JNI 代码的样板代码（boilerplate）。

#### `dalvik/` -- 遗留的 Dalvik 虚拟机（Dalvik VM）（主要为历史遗留）

```
dalvik/
    dexgen/           -- DEX file generation utilities
    docs/             -- Historical documentation
    dx/               -- Original dx tool (DEX compiler, replaced by D8)
    opcode-gen/       -- Opcode definition generation
    tools/            -- Utilities
```

当 ART 在 Android 5.0 中取代 Dalvik VM 时，Dalvik VM 本身已被移除。此目录目前主要包含工具、遗留的 `dx` 编译器（在构建系统中被 D8/R8 取代）以及供其他工具使用的字节码（opcode）定义。

### 1.4.3 框架（Framework）

#### `frameworks/` -- Android 框架（Android Framework）

这是 AOSP 中最大且最重要的目录。它包含整个 Android 应用框架（application framework）、原生服务、系统库和系统组件。

```
frameworks/
    base/                 -- The core framework (MASSIVE: ~30M+ lines)
        core/             --   Core API classes (android.* packages)
            java/         --     Java source for framework APIs
            jni/          --     JNI bridge implementations
            res/          --     Framework resources (layouts, drawables, strings)
            proto/        --     Protobuf definitions
        services/         --   system_server services
            core/         --     Core services (AMS, WMS, PMS, 100+ more)
            java/         --     SystemServer.java entry point
            companion/    --     Companion device services
            appfunctions/ --     App functions service
            devicepolicy/ --     Device administration
            contentcapture/ --   Content capture service
            credentials/  --     Credentials manager service
            incremental/  --     Incremental file system service
            midi/         --     MIDI service
            net/          --     Network services
            people/       --     People/conversation services
            permission/   --     Permission service
            print/        --     Print service
            restrictions/ --     App restrictions
            texttospeech/ --     TTS service
            translation/  --     Translation service
            usage/        --     Usage stats service
            usb/          --     USB service
            voiceinteraction/ -- Voice interaction service
            wifi/         --     WiFi service
        packages/         --   Framework-internal applications
            SystemUI/     --     Status bar, notification shade, lock screen
            SettingsLib/  --     Shared settings library
            SettingsProvider/ --  Settings content provider
            Shell/        --     ADB shell utilities
            CompanionDeviceManager/ -- Companion device pairing
            FusedLocation/ --    Fused location provider
            PrintSpooler/ --     Print spooler service
            Tethering/    --     Tethering/hotspot
            MtpDocumentsProvider/ -- MTP file access
            CredentialManager/ -- Credential management UI
        graphics/         --   Graphics classes (Canvas, Paint, etc.)
        libs/             --   Framework libraries
            hwui/         --     Hardware-accelerated 2D rendering (Skia/HWUI)
            androidfw/    --     Asset manager, resource system
            input/        --     Input framework library
            WindowManager/ --    WindowManager library
        media/            --   Media framework Java classes
        location/         --   Location framework Java classes
        telecomm/         --   Telecom framework Java classes
        wifi/             --   WiFi framework Java classes
        cmds/             --   Command-line tools
            app_process/  --     Zygote entry point
            am/           --     Activity Manager CLI (am start, am broadcast)
            pm/           --     Package Manager CLI (pm install, pm list)
            wm/           --     Window Manager CLI (wm size, wm density)
            input/        --     Input CLI (input tap, input text)
            svc/          --     Service control CLI
            settings/     --     Settings CLI (settings put, settings get)
            bootanimation/ --    Boot animation player
            idmap2/       --     Resource overlay compiler
        test-runner/      --   AndroidJUnitRunner
        tools/            --   Build and analysis tools
            aapt2/        --     Android Asset Packaging Tool 2
            lint/         --     Lint rules

    native/               -- Native framework (C/C++)
        services/
            surfaceflinger/  -- Display compositor
            inputflinger/    -- Input event processing
            sensorservice/   -- Sensor event processing
            audiomanager/    -- Audio policy bridge
            gpuservice/      -- GPU management
            batteryservice/  -- Battery state
            displayservice/  -- Display service bridge
            vibratorservice/ -- Vibrator service
            stats/           -- StatsD
        libs/
            binder/          -- libbinder (Binder IPC client library)
            gui/             -- libgui (Surface, BufferQueue)
            ui/              -- libui (Graphic buffer types)
            input/           -- libinput
            sensor/          -- libsensor
            nativewindow/    -- ANativeWindow
            nativedisplay/   -- ADisplay
            renderengine/    -- GPU render engine (for SurfaceFlinger)
            permission/      -- Permission checking
            math/            -- Math utilities (vec, mat)
            ftl/             -- Functional Template Library
        cmds/
            servicemanager/  -- Binder ServiceManager daemon
            dumpsys/         -- dumpsys tool
            dumpstate/       -- Bug report generator
            cmd/             -- cmd tool (talks to services)
            atrace/          -- System trace tool
            installd/        -- Package installation daemon
            lshal/           -- HAL listing tool

    av/                   -- Audio/Video framework
        camera/           --   Camera service and client
        media/            --   Media framework
            libmediaplayerservice/ -- Media player service
            libstagefright/ --       Media codec framework
            codec2/        --        Codec2 (modern codec framework)
            libaudioclient/ --       Audio client library
            audioserver/   --        Audio server process
        services/
            camera/        --   Camera service
            audioflinger/  --   Audio mixer and router
            audiopolicy/   --   Audio routing policy
            mediametrics/  --   Media metrics
            mediadrm/      --   DRM service

    hardware/             -- Hardware abstraction framework layer
    compile/              -- Compilation tools
    ex/                   -- Extension libraries
    libs/                 -- Additional framework libraries
        binary_translation/ -- Berberis (native bridge / ISA translation)
        modules-utils/      -- Mainline module utilities
        native_bridge_support/ -- Native bridge support libraries
        systemui/           -- SystemUI shared libraries
        service_entitlement/ -- Carrier entitlement
    minikin/              -- Text layout engine (used by Skia/HWUI)
    multidex/             -- MultiDex support library
    opt/                  -- Optional framework components (telephony, net)
    proto_logging/        -- Protobuf-based logging
    rs/                   -- RenderScript (deprecated)
    wilhelm/              -- OpenSL ES / OpenMAX AL audio APIs
    layoutlib/            -- Layout rendering library (for Android Studio preview)
```

**谁该关注此目录：** 每个人。这是 Android 框架。应用开发者在此追踪 Bug。系统开发者在此修改服务。OEM 工程师在此定制 SystemUI、设置和服务。SoC 供应商通过此处定义的接口集成 HAL。

#### `packages/` -- 应用、模块、提供程序和服务

```
packages/
    apps/                 -- System applications (55+)
        Launcher3/        --   Home screen and app drawer
        Settings/         --   System settings
        Camera2/          --   Camera application
        Contacts/         --   Contact management
        Dialer/           --   Phone dialer
        Calendar/         --   Calendar
        DeskClock/        --   Clocks and alarms
        Messaging/        --   SMS/MMS
        Music/            --   Music player
        Gallery2/         --   Photo gallery
        DocumentsUI/      --   File manager
        Browser2/         --   Browser
        ThemePicker/      --   Material You theming
        Traceur/          --   System tracing
        WallpaperPicker2/ --   Wallpaper selection
        ManagedProvisioning/ -- Work profile setup
        Car/              --   Android Auto apps
        TV/               --   Android TV app
        TvSettings/       --   Android TV settings
        ...

    modules/              -- Mainline modules (40+)
        Bluetooth/        --   Bluetooth stack
        Wifi/             --   WiFi stack
        Connectivity/     --   Network connectivity
        Telephony/        --   Telephony
        Telecom/          --   Telecom service
        Media/            --   Media framework components
        Permission/       --   Permission controller
        NeuralNetworks/   --   NNAPI runtime
        NpuManager/       --   NPU Manager (added in 17, Chapter 53)
        DnsResolver/      --   DNS resolution
        IPsec/            --   IPsec VPN
        Nfc/              --   NFC stack
        AdServices/       --   Advertising services
        Uwb/              --   Ultra-Wideband
        Virtualization/   --   pVM (protected VMs)
        DeviceLock/       --   Device lock service
        adb/              --   ADB daemon
        Scheduling/       --   Scheduling module
        ...

    providers/            -- Content providers
        ContactsProvider/ --   Contacts database
        MediaProvider/    --   Media files database
        CalendarProvider/ --   Calendar storage
        TelephonyProvider/ --  SMS/MMS storage
        DownloadProvider/ --   Downloads
        SettingsProvider/ --   Settings storage (in frameworks/base/)
        ...

    services/             -- Background services
        Telephony/        --   Telephony service
        Telecomm/         --   Telecom service
        Car/              --   Automotive services
        Mtp/              --   MTP (Media Transfer Protocol)
        ...

    inputmethods/         -- Input methods
    screensavers/         -- Screen savers
    wallpapers/           -- Live wallpapers
```

**谁该关注此目录：** 研究系统应用架构的应用开发者。定制预装应用的 OEM 工程师。Mainline 模块开发者。

### 1.4.4 构建系统（Build System）

#### `build/` -- 构建系统

AOSP 使用混合构建系统：**Soong**（基于 Blueprint，使用 Go 编写）是主要的构建系统，并附带对尚未转换的组件的遗留 **Make** 支持。

```
build/
    soong/            -- Soong build system (Go source)
        android/      --   Android module types
        cc/           --   C/C++ build rules
        java/         --   Java build rules
        apex/         --   APEX package build rules
        rust/         --   Rust build rules
        python/       --   Python build rules
        genrule/      --   Generic build rules
        ...
    make/             -- Legacy Make-based build system
        core/         --   Core Makefile logic
        target/       --   Target configuration
        tools/        --   Build tools (releasetools, zipalign, etc.)
        envsetup.sh   --   Environment setup (lunch, m, mm, mmm commands)
    blueprint/        -- Blueprint build file parser (Soong's frontend)
    pesto/            -- Build analysis tools
    release/          -- Release configuration
    target/           -- Target (device) build configuration
    tools/            -- Build utilities
```

AOSP 中的构建文件命名如下：

- `Android.bp` -- Soong（Blueprint）构建文件（推荐）
- `Android.mk` -- 遗留的 Make 构建文件（正在迁移到 .bp）
- `Makefile` -- 极少使用，用于特殊情况

**谁该关注此目录：** 每个构建 AOSP 的人。构建系统是你最先打交道的部分，也是在构建出问题时你最后调试的部分。

#### `toolchain/` -- 编译器工具链配置

```
toolchain/
    pgo-profiles/     -- Profile-Guided Optimization profiles for the toolchain
```

实际的编译器二进制文件（Clang/LLVM、Rust）位于 `prebuilts/` 中。此目录包含工具链配置和用于优化编译器输出的 PGO（Profile-Guided Optimization）配置文件。

#### `prebuilts/` -- 预构建二进制文件

按原始大小计算，这是 AOSP 源码树中最大的目录。包含预构建的编译器工具链、SDK 和其他在常规 AOSP 构建过程中未从源码构建的工具。

```
prebuilts/
    clang/             -- Clang/LLVM compiler (multiple versions)
    gcc/               -- Legacy GCC compiler (for kernel, being phased out)
    go/                -- Go compiler (for Soong build system)
    jdk/               -- Java Development Kit
    build-tools/       -- aapt2, zipalign, d8, etc.
    gradle-plugin/     -- Android Gradle Plugin
    maven_repo/        -- Maven repository (AndroidX, etc.)
    sdk/               -- Android SDK platforms
    android-emulator/  -- Emulator binaries
    clang-tools/       -- Clang-based analysis tools
    cmake/             -- CMake (for NDK builds)
    cmdline-tools/     -- Android SDK command-line tools
    ktlint/            -- Kotlin linter
    manifest-merger/   -- Manifest merger tool
    bazel/             -- Bazel build tool (experimental)
    devtools/          -- Development tools
    ...
```

**谁该关注此目录：** 更新工具链的构建工程师、调试编译器问题的人，以及搭建构建环境的开发者。

### 1.4.5 平台与硬件

#### `system/` -- 核心系统组件

位于内核与框架之间的底层系统组件。

```
system/
    core/                 -- Core system utilities
        init/             --   init process (PID 1, first userspace process)
        rootdir/          --   Root filesystem init.rc files
        fastboot/         --   Fastboot protocol implementation
        adb/              --   Android Debug Bridge daemon (in Mainline now)
        debuggerd/        --   Crash handler (generates tombstones)
        libcutils/        --   C utility library (properties, threads, etc.)
        libutils/         --   C++ utility library (RefBase, String, Vector)
        liblog/           --   Android logging library
        libsparse/        --   Sparse image handling
        healthd/          --   Battery health daemon
        bootstat/         --   Boot statistics
        storaged/         --   Storage health monitoring
        watchdogd/        --   Hardware watchdog daemon
        run-as/           --   run-as command (debuggable app access)
        sdcard/           --   FUSE-based SD card emulation (legacy)
        toolbox/          --   Small command-line utilities
        property_service/ --   Property service
        llkd/             --   Live lock daemon
        libprocessgroup/  --   Cgroup management
        trusty/           --   Trusty TEE client libraries

    sepolicy/             -- SELinux policy
        private/          --   Platform-private policy
        public/           --   Public policy (visible to vendor)
        vendor/           --   Vendor-extendable policy
        prebuilts/        --   Prebuilt policies

    apex/                 -- APEX module infrastructure
        apexd/            --   APEX daemon (manages module installation)
        apexer/           --   APEX package creation tool
        tools/            --   APEX utilities

    security/             -- Security components
    bpf/                  -- BPF (Berkeley Packet Filter) programs
    connectivity/         -- Connectivity components
    media/                -- Low-level media components
    memory/               -- Memory management:
        lmkd/             --   Low-memory killer daemon (PSI-driven)
        libmeminfo/       --   Memory accounting library
        mmd/              --   Memory Management Daemon (compaction/reclaim policy)
        guardian/         --   pmgd Process Memory Guardian (heap-dump triggering)
    fs/                   -- Filesystem stack (split out of system/core in 17):
        fs_mgr/           --   Filesystem manager (mount, verity, overlayfs)
        casefolding_remover/ -- Case-folding migration tool
    lfi/                  -- Lightweight Fault Isolation runtime (Chapter 43):
        boxrt/            --   Runtime stubs linked into the sandboxed library
        allocator/        --   Minimal thread-safe allocator
        relocator/        --   Static-PIE loader for lfi-bind libraries
    software_defined_vehicle/ -- SDV platform (covered in Chapter 62)
    netd/                 -- Network daemon
    vold/                 -- Volume daemon (disk encryption, mounting)
    update_engine/        -- OTA update engine
    hardware/             -- Hardware service manager
    libhidl/              -- HIDL runtime library
    libhwbinder/          -- Hardware binder library
    libvintf/             -- VINTF (Vendor Interface) manifest library
    linkerconfig/         -- Linker namespace configuration
    logging/              -- Logd (centralized log daemon)
    extras/               -- Additional system tools
    zygote/               -- Zygote configuration
    ...
```

在 Android 17 中，`system/` 衍生出了几个顶层目录树。**`fs_mgr` 从 `system/core` 中移出**，进入新的 `system/fs/` 目录树。内存管理功能得到了扩展，新增了 **`mmd`**（内存管理守护进程 Memory Management Daemon，集中管理内存压缩和回收策略）和 **`guardian`**（`pmgd` 进程内存守护程序 Process Memory Guardian，在检测到内存异常时触发堆转储），两者与现有的 `lmkd` 协同工作。Android 17 还新增了 **`system/lfi/`**，这是轻量级故障隔离（Lightweight Fault Isolation）的运行时支持（一种进程内软件沙箱，见第 43 章），以及 **`system/software_defined_vehicle/`**，即新的 SDV（Software Defined Vehicle）平台，相关介绍见第 62 章（设备形态）。

**谁该关注此目录：** 系统工程师、安全研究人员（sepolicy、lfi）、启动工程师（init、fs_mgr）、存储工程师（vold）、网络工程师（netd）、内存工程师（lmkd、mmd、guardian），以及任何调试系统守护进程的人。

#### `hardware/` -- 硬件抽象

```
hardware/
    interfaces/       -- HAL interface definitions (AIDL and HIDL)
        audio/        --   Audio HAL
        camera/       --   Camera HAL
        graphics/     --   Graphics HAL (HWC, Gralloc)
        sensors/      --   Sensor HAL
        bluetooth/    --   Bluetooth HAL
        wifi/         --   WiFi HAL
        radio/        --   Telephony HAL
        power/        --   Power HAL
        vibrator/     --   Vibrator HAL
        health/       --   Battery health HAL
        neuralnetworks/ -- NNAPI HAL
        ... (60+ interfaces)

    libhardware/      -- Legacy HAL loading library (hw_get_module)
    libhardware_legacy/ -- Even older HAL loading
    ril/              -- Radio Interface Layer (telephony, legacy)
    sdv/              -- SDV HAL interfaces (Software Defined Vehicle, added in 17)

    google/           -- Google-specific hardware support
    qcom/             -- Qualcomm hardware support
    samsung/          -- Samsung hardware support
    broadcom/         -- Broadcom (WiFi, Bluetooth)
    nxp/              -- NXP (NFC)
    invensense/       -- InvenSense (sensors)
    ti/               -- Texas Instruments
    st/               -- STMicroelectronics
    synaptics/        -- Synaptics (touch)
```

Android 17 新增了 **`hardware/sdv/`**（当前为 `hardware/sdv/interfaces/`），这是软件定义车辆平台的 HAL 接口层，与 `system/software_defined_vehicle/` 和 `device/google/sdv/` 配套。SDV 的详细介绍见第 62 章（设备形态）。

**谁该关注此目录：** HAL 实现者、SoC 供应商、设备启动（bring-up）工程师、驱动程序开发者。

#### `device/` -- 设备配置

每个受支持的设备在此处都有一个配置目录：

```
device/
    generic/          -- Generic device configurations
        goldfish/     --   Emulator (QEMU-based)
        car/          --   Android Automotive emulator
        tv/           --   Android TV emulator
        common/       --   Common configuration shared across generics
    google/           -- Google devices (Pixel)
        sdv/          --   Software Defined Vehicle products (added in 17;
                      --   sdv_base, sdv_cf, sdv_core_*, sdv_ivi_arm64, etc.)
    google_car/       -- Google Automotive
    amlogic/          -- Amlogic SoC devices
    linaro/           -- Linaro reference boards
    sample/           -- Sample device configuration (template)
```

Android 17 引入了 **`device/google/sdv/`**，这是面向软件定义车辆平台的一组产品配置（基于 Cuttlefish 的 `sdv_cf`、`arm64` 变体以及更轻量的 `sdv_core_*` 层级）。请参阅第 62 章（设备形态）。

一个设备配置目录通常包含：

- `BoardConfig.mk` -- 板级配置（分区大小、内核配置、架构）
- `device.mk` -- 设备级配置（包含哪些包）
- `AndroidProducts.mk` -- 产品定义（lunch 目标）
- `<product>.mk` -- 特定产品的配置
- `overlay/` -- 运行时资源叠加层（自定义框架资源）
- `sepolicy/` -- 设备特定的 SELinux 策略
- `init.*.rc` -- 设备特定的 init 脚本
- 内核配置片段

当你运行 `lunch` 选择构建目标时，你正是在选择某个设备目录下定义的产品。

#### `kernel/` -- 内核配置与预构建软件

```
kernel/
    configs/          -- GKI kernel configuration fragments
    prebuilts/        -- Prebuilt kernel images
    tests/            -- Kernel test suites
```

如前所述，完整的内核源码通常位于单独的仓库中。此目录包含配置片段、用于开发的预构建镜像（prebuilt images）以及测试基础设施。

#### `bootable/` -- 启动与恢复

```
bootable/
    recovery/         -- Recovery mode implementation
    deprecated-ota/   -- Legacy OTA update tools
    libbootloader/    -- Bootloader libraries
```

恢复系统（recovery）负责处理 OTA 更新（应用更新包）、恢复出厂设置和侧载（sideloading）。现代设备使用 `update_engine`（`system/update_engine/`）实现 A/B 无缝更新，但恢复模式仍保留，用于非 A/B 设备及恢复出厂设置。

#### `trusty/` -- 可信执行环境（Trusted Execution Environment）

```
trusty/
    device/           -- TEE device configurations
    hardware/         -- TEE hardware abstraction
    host/             -- Host-side tools
    kernel/           -- Trusty kernel (separate OS)
    user/             -- Trusty userspace applications
    vendor/           -- Vendor TEE components
```

Trusty 是 Google 的可信执行环境（TEE）操作系统。它与 Android 运行在同一处理器上，但位于独立的安全世界（通常使用 ARM TrustZone）。Trusty 承载着安全敏感操作，如密钥存储（Keymaster）、生物特征模板存储和 DRM 密钥处理。并非所有设备都使用 Trusty——有些使用高通的 QSEE 或其他 TEE 实现——但 Trusty 是 AOSP 中的参考 TEE。

### 1.4.6 测试与开发

#### `cts/` -- 兼容性测试套件（Compatibility Test Suite）

```
cts/
    tests/            -- CTS test cases (organized by API area)
    hostsidetests/    -- Tests that run on the host (controlling the device)
    apps/             -- Test helper applications
    libs/             -- Test libraries
    common/           -- Common test utilities
    helpers/          -- Test helper utilities
    suite/            -- Test suite configuration
```

CTS 是 Android 生态系统的支柱之一。要推出带有 Google Play（GMS）的设备，OEM 必须通过 CTS——这是一套包含数十万项测试的套件，用于验证 API 兼容性。CTS 确保针对 Android SDK 编写的应用在三星 Galaxy 上与在 Google Pixel 上以相同方式运行。

CTS 测试涵盖：

- API 行为（例如 `Context.getSystemService()` 是否返回正确的服务？）
- 权限强制执行（非特权应用在预期情况下是否抛出 SecurityException？）
- 媒体编解码器（设备是否以所需质量支持要求的编解码器？）
- 图形（OpenGL ES / Vulkan 行为是否正确？）
- 安全性（SELinux 是否处于强制模式？文件权限是否正确？）
- 性能（设备是否达到最低基准？）
- 以及成千上万个其他测试用例

#### `test/` -- 测试基础设施

```
test/
    vts/              -- Vendor Test Suite (tests HAL implementations)
    mlts/             -- Machine Learning Test Suite
    catbox/           -- Test suite for automotive
    mts/              -- Mainline Test Suite
    ...
```

VTS（供应商测试套件 Vendor Test Suite）是 CTS 的配套，用于测试供应商分区。它测试 HAL 实现，确保其符合 HIDL/AIDL 接口规范。

#### `platform_testing/` -- 平台级测试

```
platform_testing/
    tests/            -- Platform integration tests
    libraries/        -- Test utility libraries
    build/            -- Test build configuration
```

超越 CTS 的平台级测试，测试不属于公共 API 合约的内部平台行为。

#### `development/` -- 开发工具

```
development/
    apps/             -- Sample applications
    samples/          -- SDK samples
    tools/            -- Development tools
    ide/              -- IDE configuration
    scripts/          -- Helper scripts
    vndk/             -- VNDK tools
    ...
```

包含示例代码、开发工具和 IDE 配置。此处的示例与 SDK 示例不同——它们通常演示系统级功能。

#### `developers/` -- 开发者文档与示例

```
developers/
    build/            -- Build configuration for samples
    samples/          -- Developer-facing code samples
```

面向开发者的额外示例和文档支持。

#### `tools/` -- 开发与分析工具

```
tools/
    metalava/         -- API signature extraction and checking tool
    tradefederation/  -- Trade Federation (test harness framework)
    apksig/           -- APK signing library
    apkzlib/          -- APK ZIP library
    treble/           -- Treble compliance tools
    acloud/           -- Cloud-based Android Virtual Devices
    asuite/           -- Test suite management (atest, etc.)
    security/         -- Security analysis tools
    dexter/           -- DEX analysis tool
    repohooks/        -- Repo pre-upload hooks
    netsim/           -- Network simulation
    rootcanal/        -- Bluetooth emulation
    external_updater/ -- Tool for updating external/ projects
    carrier_settings/ -- Carrier configuration tools
    lint_checks/      -- Custom lint checks
    ...
```

**Metalava** 值得特别提及：它是一个从源代码中提取 Android API 签名、与之前版本进行比较并强制执行 API 兼容性规则（不删除公共 API、不改变方法签名等）的工具。它生成的 API 表面文件（`current.txt`、`removed.txt`、`system-current.txt`）是 Android API 的规范定义。

**Trade Federation（TradeFed）** 是用于运行 CTS、VTS 等测试套件的测试框架。它负责设备管理、测试执行、结果收集和报告。

#### `sdk/` -- SDK 构建支持

```
sdk/
    build_tools/      -- SDK build tools configuration
    emulator/         -- Emulator configuration
    ...
```

用于构建通过 Android Studio 分发给应用开发者的 Android SDK 的支持文件。

#### `pdk/` -- 平台开发套件（Platform Development Kit）

```
pdk/
    build/            -- PDK build support
    ...
```

平台开发套件（PDK）帮助 OEM 和 SoC 供应商在新 Android 版本公开发布之前就着手进行定制工作。Google 根据保密协议（NDA）与合作伙伴分享 PDK，使他们能够提前开始移植工作。

### 1.4.7 外部库

#### `external/` -- 第三方库

具有超过 **470 个子目录**，`external/` 是 AOSP 中范围最广的目录之一。它包含平台中广泛使用的第三方开源库：

| 分类 | 示例 |
|---|---|
| **压缩** | zlib, zstd, brotli, lz4, xz |
| **加密** | boringssl（Google 的 OpenSSL 分支）, conscrypt |
| **数据库** | sqlite |
| **图形** | skia（2D 渲染引擎）, vulkan-\*, angle, mesa3d |
| **媒体** | libvpx, libaom, opus, flac, tremolo, libmpeg2 |
| **网络** | curl, okhttp, grpc, protobuf |
| **字体** | noto-fonts, roboto-fonts |
| **文本/Unicode** | icu, harfbuzz_ng, libxml2, expat |
| **语言** | kotlin-\*, python3, lua |
| **测试** | googletest, junit, mockito, robolectric |
| **机器学习/AI** | tensorflow-lite, XNNPACK, flatbuffers |
| **构建** | cmake, ninja, gyp |
| **调试** | lldb, valgrind, strace, elfutils |
| **安全** | selinux, pcre, libcap |
| **蓝牙** | aac（用于 A2DP）, libldac |
| **汽车** | android_onboarding |
| **其他** | libjpeg-turbo, libpng, giflib, webp, freetype |

`external/` 中的每个子目录都有其自己的上游项目、许可证和更新节奏。`tools/external_updater/` 工具通过跟踪上游版本并自动化更新来帮助维护这些依赖项。

Android 17 新增了 **`external/lfi/`**，即轻量级故障隔离的上游工具链：`lfi-verifier`（验证受沙箱约束的机器码不会超出其区域）、`lfi-bind` 和 `lfi-runtime` 粘合层、`disarm`/`fadec` ARM/x86 解码器，以及 `rlbox`/`rlbox-lfi` 沙箱化包装器。它与源码树内 `system/lfi/` 中的运行时支持配套；完整的设计在第 43 章中介绍。

**谁该关注此目录：** 任何调试第三方库行为、更新外部依赖项或审计许可证的人。

### 1.4.8 构建输出

#### `out/` -- 构建输出

```
out/
    target/                       -- Device build artifacts
        product/<device>/
            system/               --   System partition image contents
            vendor/               --   Vendor partition image contents
            system.img            --   System image
            vendor.img            --   Vendor image
            boot.img              --   Boot image (kernel + ramdisk)
            recovery.img          --   Recovery image
            super.img             --   Super image (dynamic partitions)
    host/                         -- Host tool build artifacts
    soong/                        -- Soong intermediate files
        .intermediates/           --   Build intermediates (MASSIVE)
    .module_paths/                -- Module path cache
```

`out/` 目录不被纳入版本控制。所有构建产物都在此生成。一次完整构建可能产生 100 GB 以上的中间产物和最终产物。`out/target/product/<device>/` 目录包含可刷写的镜像。

### 1.4.9 源码树大小透视

为直观感受其规模：

```mermaid
pie title AOSP Source Tree - Approximate Size Distribution
    "prebuilts/ (toolchains, SDKs)" : 45
    "external/ (third-party libs)" : 20
    "frameworks/ (Android framework)" : 12
    "out/ (build output)" : 10
    "cts/ + test/ (testing)" : 5
    "art/ + bionic/ (runtime)" : 3
    "system/ (core system)" : 2
    "Everything else" : 3
```

源码树磁盘消耗的绝大部分来自预构建二进制文件（编译器、SDK、模拟器镜像）和外部第三方库。实际的 Android 特定代码——框架、运行时、系统组件和构建系统——仅占总磁盘用量的一小部分，尽管其本身仍然非常庞大（数千万行代码）。
## 1.5 谁维护什么

Android 生态系统是 Google、芯片供应商、OEM 厂商和开源社区多方协作的成果。了解各层栈由谁负责，对于知晓向哪里提交缺陷、向哪里发送补丁以及谁的限制条件塑造了架构至关重要。

### 1.5.1 利益相关方图谱

```mermaid
graph TB
    subgraph Google["Google"]
        direction TB
        G_FW["Framework<br/>(frameworks/)"]
        G_RT["Runtime<br/>(art/, bionic/, libcore/)"]
        G_BUILD["Build System<br/>(build/, blueprint/)"]
        G_CTS["CTS / VTS / GTS<br/>(cts/, test/)"]
        G_MAIN["Mainline Modules<br/>(packages/modules/)"]
        G_SEC["SELinux Policy<br/>(system/sepolicy/)"]
        G_TOOLS["Tools<br/>(metalava, tradefed, etc.)"]
        G_PIXEL["Pixel Devices<br/>(device/google/)"]
        G_GMS["GMS / Play Services<br/>(proprietary)"]
    end

    subgraph SoC["SoC Vendors (Qualcomm, MediaTek, Samsung LSI, etc.)"]
        direction TB
        S_KERNEL["Kernel BSP<br/>(Board Support Package)"]
        S_HAL["HAL Implementations<br/>(Camera, Audio, Graphics,<br/>Sensors, Modem)"]
        S_GPU["GPU Drivers<br/>(Adreno, Mali, Xclipse)"]
        S_MODEM["Modem / Telephony<br/>(RIL implementation)"]
        S_ISP["Camera ISP<br/>(Image Signal Processor)"]
        S_NPU["NPU / DSP Drivers<br/>(AI acceleration)"]
    end

    subgraph OEM["OEMs (Samsung, Xiaomi, OPPO, etc.)"]
        direction TB
        O_UI["SystemUI Customization"]
        O_LAUNCH["Custom Launcher"]
        O_SET["Settings Modifications"]
        O_APPS["Preinstalled Apps"]
        O_FW["Framework Extensions<br/>(Multi-window, pen support,<br/>foldable hinge, etc.)"]
        O_THEME["Theming / Look & Feel"]
    end

    subgraph Community["Community"]
        direction TB
        C_ROM["Custom ROMs<br/>(LineageOS, GrapheneOS,<br/>CalyxOS, /e/OS)"]
        C_KERNEL["Custom Kernels<br/>(Kirisakura, ElementalX,<br/>Franco Kernel)"]
        C_MOD["Xposed / Magisk Modules"]
        C_REVIEW["Code Review /<br/>Bug Reports"]
    end

    Google --> SoC
    Google --> OEM
    SoC --> OEM
    Google --> Community
    OEM --> Community

    style Google fill:#e8f5e9,stroke:#2e7d32
    style SoC fill:#e3f2fd,stroke:#1565c0
    style OEM fill:#fff9c4,stroke:#f9a825
    style Community fill:#f3e5f5,stroke:#7b1fa2
```

### 1.5.2 Google 的角色

Google 是 AOSP（Android 开放源代码项目）的主要维护者。Google 工程师编写了大部分框架代码、运行时改进、构建系统变更以及测试基础设施。Google 的具体职责包括：

**框架开发：**

- `system_server` 中的所有系统服务（AMS（Activity 管理器服务）、WMS（窗口管理器服务）、PMS（包管理器服务）以及其他 100 多个）
- Android API 层（`frameworks/base/core/`）
- 原生服务（SurfaceFlinger、AudioFlinger、InputFlinger）
- 媒体框架（`frameworks/av/`）
- 构建系统（Soong、Blueprint、Make）

**API 治理：**

- API 设计审查（每个新的公共 API 都要经过 API 委员会审核）
- API 兼容性强制（通过 Metalava 和 CTS（兼容性测试套件））
- API 级别管理（每次 Android 发布都会递增 API 级别）
- 弃用政策（API 会被标记为弃用，但很少被移除）

**兼容性：**

- CTS 的开发和维护
- CDD（兼容性定义文档）的编写
- VTS（供应商测试套件）用于 HAL 合规性检测
- GTS（Google 测试套件，专有）用于 GMS（Google 移动服务）合规性检测
- Treble / VNDK 稳定性要求

**主线模块：**

- Google 开发并维护主线模块，这些模块可以通过 Play 商店独立于完整的操作系统更新进行更新。截至 Android 17，超过 30 个模块已"主线化"，包括：
  - 连接功能（Wi-Fi、蓝牙、网络共享、DNS）
  - 媒体（编解码器、提取器）
  - 权限
  - ART（运行时本身！）
  - ADB
  - 调度
  - 神经网络（NNAPI）
  - 以及更多

**参考硬件：**

- Pixel 设备作为参考实现
- Android 模拟器（Goldfish/Cuttlefish）提供软件参考
- Google Tensor 芯片使 Google 能够优化整个软件栈

**安全性：**

- 每月安全公告和补丁
- SELinux 策略开发
- 验证启动实现
- Keystore/Keymaster/StrongBox 规范

### 1.5.3 芯片（SoC）供应商的职责

芯片供应商（Qualcomm、MediaTek、三星 LSI、Google Tensor、Unisoc 等）提供软件栈的最底层：

**内核板级支持包（BSP）：**

- SoC 的设备树定义
- 所有片内外设的驱动程序实现
- 电源管理（DVFS（动态电压频率调整）、空闲状态）
- 热管理
- 内核调度器调优

**HAL 实现：**

| HAL | SoC 供应商提供的内容 |
|---|---|
| **相机** | ISP 驱动程序、3A 算法（自动对焦、自动曝光、自动白平衡）、HDR 处理、多相机同步 |
| **图形** | GPU 内核驱动、用户空间 GL/Vulkan 库、用于显示合成的 HWC（硬件合成器） |
| **音频** | ALSA/音频内核驱动、音频 DSP 固件与控制、编解码器配置 |
| **传感器** | 传感器中枢固件、传感器 HAL 实现 |
| **调制解调器 / 电话** | RIL（无线接口层）实现、调制解调器固件、IMS（VoLTE/VoWiFi） |
| **视频编解码** | 硬件编解码器驱动、Codec2 HAL 实现 |
| **AI/ML** | NPU/DSP 驱动、NNAPI HAL 实现 |
| **Wi-Fi** | Wi-Fi 驱动、Wi-Fi HAL 实现、固件 |
| **蓝牙** | BT 控制器驱动、BT HAL 实现、固件 |
| **GNSS（全球导航卫星系统）** | GNSS 驱动、位置 HAL 实现 |

SoC 供应商通常以大量专有源代码和预构建二进制文件的形式交付 BSP。OEM 接收此 BSP 并将其与设备配置集成。

Treble 架构意味着 SoC 供应商可以一次性交付 HAL 实现，而 OEM 可以独立更新 Android 框架。实际上，主要操作系统升级仍然需要 SoC 供应商更新 BSP，但次要更新和安全补丁可以在无需供应商参与的情况下应用。

### 1.5.4 OEM 厂商的职责

OEM 厂商（三星、小米、OPPO、一加、摩托罗拉、索尼、Google 自身以及许多其他厂商）负责最终消费产品。其工作涵盖：

**设备启动引导：**

- 板级特定配置（设备树、分区布局）
- 设备特定的 init 脚本
- SELinux 策略定制
- 内核配置（启用/禁用功能）

**用户体验定制：**

- SystemUI 修改（状态栏、快捷设置、锁屏）
- 自定义启动器（三星 One UI 桌面、小米 Poco 启动器等）
- 设置应用定制（添加 OEM 特定的设置页面）
- 主题化和视觉设计（图标、颜色、动画、字体）
- 声音（铃声、通知音、UI 音效）
- 开机动画

**功能开发：**

- 多窗口增强（三星 DeX、可折叠分屏）
- 笔/触控笔支持（三星 S Pen、摩托罗拉智能触控笔）
- 相机软件（计算摄影、滤镜、模式）
- 安全增强（三星 Knox、小米安全）
- 辅助功能
- 区域定制（双卡行为、本地支付集成）

**测试与认证：**

- 运行 CTS 以获得 Android 兼容性认证
- 运行 GTS 以获得 GMS 认证
- 运营商认证测试
- 区域法规测试（FCC、CE 等）

**更新：**

- 将新的 Android 版本移植到现有设备
- 每月安全补丁集成
- 主线模块更新（通过 Play 商店）
- 固件更新（调制解调器、TrustZone、引导加载程序）

### 1.5.5 社区贡献

开源社区扮演多个角色：

**自定义 ROM 开发：**
自定义 ROM 基于 AOSP 构建替代发行版。主要项目：

| 项目 | 侧重点 |
|---|---|
| **LineageOS** | CyanogenMod 的继任者。广泛的设备支持，接近 AOSP 并加入有用的附加功能。最大的自定义 ROM 社区。 |
| **GrapheneOS** | 注重安全和隐私。加固的内存分配器、改进的沙箱机制、默认不依赖 Google 服务。仅限 Pixel 设备。 |
| **CalyxOS** | 注重隐私，可选 microG（开源的 Play 服务替代）。支持 Pixel 及少数其他设备。 |
| **/e/OS** | 去 Google 化的 Android，提供云服务。面向希望获得隐私而不增加复杂性的主流用户。 |
| **Paranoid Android** | 注重 UI 创新和设计。以引入后来被 AOSP 采纳的功能而闻名（沉浸模式、悬浮通知）。 |
| **crDroid** | 功能丰富，融合了多来源的定制。 |
| **Android-x86** | 将 AOSP 移植到 x86/x86_64 PC 的基础性社区项目。添加键盘、鼠标、触控板和以太网的驱动和输入处理，是大多数"PC 版 Android"发行版的构建基础。 |
| **BlissOS** | 从 Android-x86 衍生的 x86/x86_64 桌面发行版，通常跟随 LineageOS。添加桌面式任务栏、多窗口优化和针对笔记本/PC 使用的主题。 |
| **BlissROMs** | BlissOS 的 ARM 手机/平板对应版本。基于 LineageOS 构建的、注重定制和主题的 ROM。 |
| **RemixOS** | 已停更（2017年），由技德公司开发的商业 PC 版 Android 发行版，基于 Android-x86。以早期桌面式窗口管理和类似"开始"菜单的启动器而闻名。 |

**缺陷报告和代码审查：**
AOSP Gerrit 实例（android-review.googlesource.com）接受外部贡献，但流程比典型开源项目更严格。社区成员也会在 AOSP 问题跟踪器（issuetracker.google.com）上提交缺陷，并参与邮件列表。

**自定义内核：**
独立内核开发者为特定设备构建优化内核，通常会在官方发布周期之前融入上行 Linux 改进、调度器调整和性能优化。

**Xposed / Magisk：**
模组社区使用 Xposed（运行时 Java 方法挂钩）和 Magisk（无系统修改的 root）等框架来修改 Android 行为，而无需更改系统分区。这些工具展示了开发者对 ART 内部机制、init 系统和 dm-verity 的深刻理解。
## 1.6 AOSP 版本历史

Android 自最初发布以来经历了巨大的演变。下表记录了从 Android 1.0 到 Android 17 的每一个主要版本。

### 1.6.1 完整版本表

| 版本 | API 级别 | 代号 | 发布日期 | 关键亮点 |
|---|---|---|---|---|
| **1.0** | 1 | (无) | 2008 年 9 月 | 第一个公开版本。HTC Dream（T-Mobile G1）。具备 Gmail、地图、浏览器、应用市场的基本智能手机操作系统。 |
| **1.1** | 2 | Petit Four（内部） | 2009 年 2 月 | 缺陷修复，API 优化。 |
| **1.5** | 3 | **Cupcake** | 2009 年 4 月 | 虚拟键盘、视频录制、小部件（Widgets）、AppWidget 框架、动画过渡。 |
| **1.6** | 4 | **Donut** | 2009 年 9 月 | CDMA 支持、不同屏幕尺寸、快速搜索框、电池使用情况显示。 |
| **2.0** | 5 | **Eclair** | 2009 年 10 月 | 多账户支持、Exchange 支持、HTML5、蓝牙 2.1、动态壁纸（Live Wallpapers）、新浏览器。 |
| **2.0.1** | 6 | Eclair | 2009 年 12 月 | 小幅更新。 |
| **2.1** | 7 | Eclair MR1 | 2010 年 1 月 | 动态壁纸 API，五个主屏。 |
| **2.2** | 8 | **Froyo** | 2010 年 5 月 | JIT 编译（Dalvik）、USB 网络共享、Wi-Fi 热点、SD 卡安装应用、Chrome V8 JS 引擎。 |
| **2.3** | 9 | **Gingerbread** | 2010 年 12 月 | NFC 支持、SIP VoIP、陀螺仪/气压计 API、并发垃圾回收（Concurrent GC）、采用绿黑主题的新界面。 |
| **2.3.3** | 10 | Gingerbread MR1 | 2011 年 2 月 | NFC API 改进、新传感器。 |
| **3.0** | 11 | **Honeycomb** | 2011 年 2 月 | 纯平板版本。动作栏、片段（Fragments）、硬件加速 2D 图形、全息界面。 |
| **3.1** | 12 | Honeycomb MR1 | 2011 年 5 月 | USB 主机 API、MTP/PTP、手柄支持。 |
| **3.2** | 13 | Honeycomb MR2 | 2011 年 7 月 | 屏幕兼容性改进。 |
| **4.0** | 14 | **Ice Cream Sandwich** | 2011 年 10 月 | 手机与平板统一体验。面部解锁、流量监控、Android Beam（NFC 分享）、全新 Holo 主题。 |
| **4.0.3** | 15 | Ice Cream Sandwich MR1 | 2011 年 12 月 | 社交信息流 API、日历提供程序改进。 |
| **4.1** | 16 | **Jelly Bean** | 2012 年 7 月 | Project Butter（三重缓冲、VSYNC 编排、60fps 流畅度）、可展开通知、Google Now。 |
| **4.2** | 17 | Jelly Bean MR1 | 2012 年 11 月 | 多用户支持（平板）、Daydream 屏幕保护、SELinux（宽容模式）。 |
| **4.3** | 18 | Jelly Bean MR2 | 2013 年 7 月 | 低功耗蓝牙（Bluetooth Low Energy）、受限配置文件、OpenGL ES 3.0、SELinux（强制模式）。 |
| **4.4** | 19 | **KitKat** | 2013 年 10 月 | Project Svelte（低内存优化，适配 512MB 设备）、存储访问框架、打印框架、**ART（Android Runtime，Android 运行时）** 作为开发者选项引入。 |
| **5.0** | 21 | **Lollipop** | 2014 年 11 月 | **ART 取代 Dalvik**（AOT 编译）。Material Design 设计语言。64 位 ABI 支持。Project Volta（JobScheduler、电池历史记录）。多网络 API。 |
| **5.1** | 22 | Lollipop MR1 | 2015 年 3 月 | 多 SIM 卡支持、设备保护（恢复出厂保护）、HD 语音通话。 |
| **6.0** | 23 | **Marshmallow** | 2015 年 10 月 | **运行时权限**（取代仅安装时授权模式）。Doze 休眠模式、应用待机、指纹 API、USB-C、可合并存储（Adoptable Storage）。 |
| **7.0** | 24 | **Nougat** | 2016 年 8 月 | 多窗口（分屏）、通知直接回复、Vulkan API、**JIT 编译器**（ART 现使用 JIT+AOT 混合模式）。基于文件加密、无缝 A/B 系统更新。 |
| **7.1** | 25 | Nougat MR1 | 2016 年 10 月 | 应用快捷方式、图片键盘、增强动态壁纸、Daydream VR。 |
| **8.0** | 26 | **Oreo** | 2017 年 8 月 | **Project Treble（框架/供应商分离）**。通知渠道、自动填充框架、画中画（PIP）、自适应图标、神经网络 API（NNAPI）。 |
| **8.1** | 27 | Oreo MR1 | 2017 年 12 月 | Android Go（低内存设备）、神经网络 API 1.0。 |
| **9** | 28 | **Pie** | 2018 年 8 月 | 手势导航、自适应电池/亮度（基于机器学习）、显示开孔 API、室内定位（WiFi RTT）。生物识别 API。基于 TLS 的 DNS。 |
| **10** | 29 | **Android 10** | 2019 年 9 月 | 首个取消甜点代号（公共）的版本。深色主题、**分区存储（Scoped Storage）**、手势导航、可折叠设备支持、5G API、**主线项目（Project Mainline）**（APEX 模块）、气泡 API。 |
| **11** | 30 | **Android 11** | 2020 年 9 月 | 通知中的对话、气泡、一次性权限、**HAL 的稳定 AIDL**、5G 增强、无线调试、设备控制（智能家居）。 |
| **12** | 31 | **Android 12** | 2021 年 10 月 | **Material You**（基于壁纸的动态主题）。**GKI**（通用内核镜像，Generic Kernel Image）。隐私面板、大致位置、麦克风/相机指示灯、启动屏 API、主线模块扩展。 |
| **12L** | 32 | Android 12L | 2022 年 3 月 | 大屏优化（平板、可折叠、ChromeOS）。任务栏、多列布局、改进的分屏。 |
| **13** | 33 | **Android 13** | 2022 年 8 月 | 应用级语言偏好、主题应用图标、通知权限、照片选择器、预测性返回手势、可编程着色器（AGSL）。 |
| **14** | 34 | **Android 14** | 2023 年 10 月 | 语法变体 API、区域偏好、路径互操作、凭证管理器、健康连接（Health Connect）、超高动态范围（Ultra HDR）、无损 USB 音频。**平台稳定性**改进。 |
| **15** | 35 | **Android 15（Vanilla Ice Cream）** | 2024 年 | 应用存档、部分屏幕共享、卫星连接 API、改进的 PDF 渲染、**AV1 软件编解码器**、NFC 点触支付改进、私人空间（敏感应用的独立配置文件）、录屏/投屏安全性增强、健康连接扩展。 |
| **16** | 36 | **Android 16（Baklava）** | 2025 年 6 月 | 针对目标 API 36 的新应用必须支持 **16 KB 页面大小**。用于持续性任务（打车、外卖、导航）的**实时通知（Live Updates）** API。针对目标 API 36 的应用默认开启**预测性返回手势**。**全边缘显示**强制要求进一步扩展（必须显式退出）。大屏/可折叠应用需提供**自适应布局**。Linux **6.12** LTS GKI。主线模块持续扩展。性能等级 16。 |
| **17** | 37 | **Android 17（Cinnamon Bun）** | 2026 年 | 新增 **软件定义汽车（Software Defined Vehicle, SDV）** 平台（`system/software_defined_vehicle/`、`device/google/sdv/`、`hardware/sdv/`）。**NPU 管理器**主线模块（`packages/modules/NpuManager`），用于设备端 NPU/AI 加速器。**轻量级故障隔离（Lightweight Fault Isolation, LFI）** 进程内沙箱（`system/lfi`、`external/lfi`），最先由 swcodec APEX 使用。内存管理守护进程 **mmd** 及 **pmgd** 进程内存监护器。`fs_mgr` 从 `system/core` 迁移至 `system/fs`。用于小版本的全版本号编码（`SDK_INT_FULL`）。首个 `android17-6.18`（Linux **6.18**）GKI 配置。 |

### 1.6.2 架构里程碑

```mermaid
timeline
    title Major Architectural Changes in Android History
    section Foundations
        2008 (1.0)       : First release
                          : Dalvik VM
                          : Basic framework
        2010 (2.2)       : Dalvik JIT compiler
                          : V8 JavaScript engine
    section Maturity
        2012 (4.1)       : Project Butter
                          : VSYNC + triple buffering
                          : Choreographer framework
        2013 (4.3)       : SELinux enforcing mode
                          : BLE support
        2013 (4.4)       : ART introduced (opt-in)
                          : Project Svelte (memory)
    section Modern Era
        2014 (5.0)       : ART replaces Dalvik (AOT)
                          : 64-bit support
                          : Material Design
        2015 (6.0)       : Runtime permissions
                          : Doze mode
        2016 (7.0)       : ART JIT + AOT hybrid
                          : A/B seamless updates
                          : Vulkan API
    section Treble Era
        2017 (8.0)       : Project Treble
                          : HIDL HALs
                          : VNDK
        2019 (10)        : Project Mainline (APEX)
                          : Scoped storage
        2020 (11)        : Stable AIDL for HALs
    section Modular Era
        2021 (12)        : GKI (Generic Kernel Image)
                          : Material You
        2022 (12L)       : Large-screen architecture
        2023 (14)        : Credential Manager
                          : Health Connect
        2024 (15)        : ART Mainline updates
                          : Private Space
        2025 (16)        : 16 KB page size
                          : Live Updates API
                          : Adaptive layouts mandate
        2026 (17)        : Software Defined Vehicle platform
                          : NPU Manager module
                          : LFI in-process sandbox
                          : mmd memory daemon
```
## 1.7 开发者的旅程：本书路线图

使用 AOSP（Android 开放源代码项目）是一段旅程，始于下载源代码，并逐步深入到理解、修改、构建、测试以及向平台贡献代码。本节概述典型的开发者旅程，并将其映射到本书的各个章节。

### 1.7.1 旅程

```mermaid
flowchart LR
    S[下载源代码并构建] --> T[理解架构]
    T --> U[探索与调试]
    U --> V[修改与开发]
    V --> W[测试与贡献]
    W --> X[高级主题与精通]
    
    S -->|第 2 章| Y[设置环境]
    T -->|第 4、9、20 章| Z[核心子系统]
    U -->|第 58、18、13、22 章| AA[工具与内部机制]
    V -->|第 10、48、49、54 章| AB[HAL 与系统应用]
    X -->|第 58、40、57 章| AC[性能、安全、测试]
```

### 1.7.2 第一阶段：获取源代码并构建

第一步是下载 AOSP 源代码并进行构建。此内容在**第 2 章：搭建开发环境**中讲述。

```bash
source build/envsetup.sh
lunch aosp_cf_x86_64_phone-trunk_staging-eng
m
```

`lunch` 命令选择一个**产品（product）**（设备配置）、一个**发布版本（release）**和一个**变体（variant）**（eng、userdebug 或 user）：

| 变体（Variant） | 描述 | 调试能力 | 性能 |
|---|---|---|---|
| `eng` | 工程构建。完整的调试功能，包含所有开发工具。 | 完整：adb root、所有日志、调试断言 | 较低（调试开销） |
| `userdebug` | 类似生产版本但保留调试功能。**推荐用于开发。** | adb root，调试日志可用 | 接近生产版本 |
| `user` | 生产构建。最终交付给消费者的版本。 | 无 adb root，日志受限 | 完全生产性能 |

构建完成后，你可以启动模拟器：

```bash
emulator
```

### 1.7.3 第二阶段：理解架构

下载了源代码并有了可运行的构建版本后，下一步是理解各个部分如何组合在一起。这是前面几章的重点：

- **第1章（本章）**：全局视图——架构、源代码树、利益相关者（stakeholders）
- **第2章**：构建环境、repo 工具、Soong/Blueprint、`Android.bp` 模块、构建目标与变体
- **第4章**：启动过程——从引导加载程序（bootloader）到锁屏界面
- **第9章**：Binder IPC（进程间通信）——所有进程间通信的基石
- **第20章**：system_server 与框架服务（framework services）——Android 的核心

### 1.7.4 第三阶段：探索与调试

一旦你理解了架构，就可以探索运行中的系统：

- **第58章**：调试工具——logcat、dumpsys、Perfetto、LLDB、Android Studio 平台调试
- **第18章**：ART 内部机制——垃圾回收（garbage collection）、JIT/AOT、类加载（class loading）
- **第13章**：图形管线（graphics pipeline）——SurfaceFlinger、HWUI、BufferQueue、HWC
- **第22章**：活动（Activity）与窗口管理——AMS、WMS、任务堆栈（task stacks）

### 1.7.5 第四阶段：修改与开发

理解之后便有了修改的能力：

- **第10章**：HAL 开发——实现一个硬件抽象层（HAL）
- **第48-49章**：系统应用开发——自定义 SystemUI、启动器（Launcher）、设置（Settings）
- **第54章**：主线模块（Mainline modules）——开发可更新的组件

### 1.7.6 第五阶段：高级主题与精通

- **第58章**：性能优化——剖析（profiling）、追踪（tracing）、基准测试（benchmarking）
- **第40章**：安全架构——SELinux、密钥库（Keystore）、验证启动（verified boot）、沙盒机制（sandboxing）
- **第57章**：测试——CTS、VTS、编写平台测试

### 1.7.7 端到端追踪一个 API 调用

为了具体说明在实践中“理解架构”意味着什么，让我们追踪一下当应用程序调用 `startActivity(intent)` 时发生了什么：

```mermaid
sequenceDiagram
    participant App as 应用<br/>(App process)
    participant Binder as Binder<br/>(Kernel driver)
    participant ATMS as ActivityTaskManagerService<br/>(system_server)
    participant Zygote as Zygote<br/>(孵化进程)
    participant Target as 目标应用<br/>(新进程)
    participant WMS as WindowManagerService<br/>(system_server)
    participant SF as SurfaceFlinger<br/>(原生层)
    participant HAL as 显示 HAL<br/>(供应商)
    
    App->>ATMS: startActivity(intent)<br/>via Binder
    ATMS->>ATMS: 解析 intent，检查权限，<br/>解析 Activity 信息
    ATMS->>Zygote: fork() 新进程（如需）
    Zygote-->>Target: 创建并初始化应用进程
    ATMS->>Target: 调度 Activity 生命周期
    Target->>Target: onCreate(), onStart(), onResume()
    Target->>WMS: 添加窗口，请求布局
    WMS->>SF: 创建图层，请求合成
    SF->>HAL: 提交帧进行显示
    HAL-->>App: 用户看到新的 Activity
```

这个单一的 API 调用会经过：

1. **应用进程（Application process）**（Java）—— `Activity.startActivity()`
2. **Binder IPC**（内核驱动）—— 跨进程事务
3. **system_server**（Java）—— `ActivityTaskManagerService` 解析意图（intent）、检查权限、管理任务/活动堆栈
4. **Zygote（孵化进程）**（原生层）—— 如有需要，分叉（fork）一个新进程
5. **目标应用进程**（Java）—— Activity 生命周期回调
6. **WindowManagerService**（Java）—— 窗口创建与布局
7. **SurfaceFlinger**（原生 C++）—— 显示合成
8. **显示 HAL**（供应商）—— 硬件合成与显示输出

一次 `startActivity()` 的调用几乎触及 Android 软件栈的每一层。这就是为什么理解完整的架构如此有价值——当出现问题时（启动缓慢、权限拒绝、显示闪烁），你需要知道该去调查哪一层。
## 1.8 关键概念速查

本节简要介绍你在本书及整个 AOSP 开发过程中会遇到的几个最重要的概念。每个概念都将在后续章节中深入探讨；本节仅作为速查和概览。

### 1.8.1 Binder（Android 进程间通信机制）

**Binder** 是 Android 的进程间通信（IPC）机制。它是 Android 中最重要的一项架构要素——几乎所有进程间的通信都通过 Binder 完成。

```mermaid
graph LR
    subgraph Client_Process["Client Process"]
        Proxy["AIDL Proxy<br/>(auto-generated)"]
    end

    subgraph Kernel["Kernel"]
        BinderDriver["/dev/binder<br/>(Binder Driver)"]
    end

    subgraph Server_Process["Server Process"]
        Stub["AIDL Stub<br/>(auto-generated)"]
        Impl["Service<br/>Implementation"]
    end

    Proxy -->|"transact()"| BinderDriver
    BinderDriver -->|"onTransact()"| Stub
    Stub --> Impl

    style Client_Process fill:#e3f2fd,stroke:#1565c0
    style Kernel fill:#fce4ec,stroke:#c62828
    style Server_Process fill:#e8f5e9,stroke:#2e7d32
```

**核心特性：**

- **基于事务（Transaction-based）**：客户端发送一个数据包（parcel），并接收一个回复包
- **默认同步**：调用方会阻塞，直到服务端处理完请求并返回
- **面向对象**：Binder 引用以对象句柄（object handle）的形式跨进程传递
- **内核介入**：内核驱动负责数据复制、UID/PID 校验以及引用计数
- **三种实例**：`/dev/binder`（框架 IPC）、`/dev/hwbinder`（框架到 HAL）、`/dev/vndbinder`（vendor 间通信）

**源码位置：**

- 内核驱动：`drivers/android/binder.c`（位于内核源码中）
- 原生库：`frameworks/native/libs/binder/`
- Java 层：`frameworks/base/core/java/android/os/Binder.java`
- AIDL 编译器：`system/tools/aidl/`
- ServiceManager：`frameworks/native/cmds/servicemanager/`

Binder 将在**第 9 章**深入介绍。

### 1.8.2 HAL（硬件抽象层）

**硬件抽象层**（Hardware Abstraction Layer，HAL）是 Android 框架与特定硬件供应商实现之间的标准化接口，它让同一套 Android 框架可以运行在不同的硬件平台上。

```mermaid
graph TB
    FW["Framework Service<br/>(e.g., SensorService)"]
    HAL_IF["HAL Interface<br/>(e.g., ISensors.aidl)"]
    HAL_IMPL["HAL Implementation<br/>(vendor-specific)"]
    Driver["Kernel Driver"]

    FW --> HAL_IF
    HAL_IF --> HAL_IMPL
    HAL_IMPL --> Driver

    style FW fill:#e8f5e9,stroke:#2e7d32
    style HAL_IF fill:#fff9c4,stroke:#f9a825
    style HAL_IMPL fill:#f3e5f5,stroke:#7b1fa2
    style Driver fill:#fce4ec,stroke:#c62828
```

**核心特性：**

- 由 AIDL（现代方式）或 HIDL（遗留方式）接口定义
- 由 SoC 供应商和 OEM 厂商实现
- 在独立进程中运行（进程外 HAL），以提高稳定性和安全性
- 通过 VTS（供应商测试套件）进行测试
- 带版本控制，以保证向后兼容

**源码位置：** `hardware/interfaces/`（接口定义）

HAL 开发将在**第 10 章**介绍。

### 1.8.3 AIDL（Android 接口定义语言）

**AIDL**（Android Interface Definition Language）是一种用于定义可通过 Binder IPC 使用的接口的语言。AIDL 编译器会生成 Java、C++、NDK C++ 或 Rust 的客户端代理（proxy）和服务端桩（stub）代码。

```aidl
interface IMyService {
    int add(int a, int b);
}
```

**核心特性：**

- 同时用于框架 IPC 和 HAL 接口（Stable AIDL）
- 支持可打包（parcelable）的数据类型（自定义数据结构）
- 生成 Java、C++（libbinder）、NDK C++（libbinder_ndk）和 Rust 代码
- Stable AIDL 接口带版本控制且向后兼容
- 在 Android 11 及更高版本中，用于新 HAL 接口替代 HIDL

**源码位置：**

- AIDL 编译器：`system/tools/aidl/`
- 框架 AIDL 文件：分布在 `frameworks/base/core/java/` 中
- HAL AIDL 文件：`hardware/interfaces/`

### 1.8.4 HIDL（硬件接口定义语言）

**HIDL**（Hardware Interface Definition Language）随 Project Treble（Android 8.0）引入，作为当时 HAL 接口的定义语言。目前，对于新接口它已被 Stable AIDL 取代，但在现有 HAL 中仍继续使用。

```hidl
interface IDevice {
    int doSomething(vec<uint8_t> data) generates (int result);
};
```

**核心特性：**

- 使用 `hwbinder` 传输（与框架 binder 分离）
- 严格的版本控制（例如 `android.hardware.camera.device@3.5`）
- 支持 binderized（跨进程）和 passthrough（进程内）两种模式
- 已冻结：不再接受新的 HIDL 接口
- 现有 HIDL 接口将一直维护到迁移至 AIDL 为止

**源码位置：**

- HIDL 编译器：`system/tools/hidl/`
- HAL HIDL 文件：`hardware/interfaces/`（`.hal` 文件）
- 运行时：`system/libhidl/`

### 1.8.5 APEX（Android Pony EXpress）

**APEX** 是 Mainline 模块的打包格式，这些模块是 Android 中可以独立于完整系统更新而单独更新的组件，通过 Google Play 商店交付。

```mermaid
graph TB
    subgraph APEX_Package["APEX Package (.apex)"]
        Manifest["apex_manifest.json"]
        Payload["Payload Image<br/>(ext4 filesystem)"]
        PubKey["Public Key"]
    end

    subgraph Contents["Payload Contents"]
        Libs["Shared Libraries"]
        Bins["Binaries"]
        Jars["Java Libraries"]
        FW_Res["Framework Resources"]
    end

    Payload --> Contents

    subgraph Boot["At Boot"]
        APEXd["apexd daemon"]
        Mount["Mount at<br/>/apex/{name}/"]
    end

    APEXd --> APEX_Package
    APEX_Package --> Mount

    style APEX_Package fill:#e3f2fd,stroke:#1565c0
    style Contents fill:#e8f5e9,stroke:#2e7d32
    style Boot fill:#fff9c4,stroke:#f9a825
```

**核心特性：**

- 自包含的软件包，拥有自己的文件系统镜像
- 启动时挂载到 `/apex/<name>/`
- 经过加密签名并验证
- 支持回滚（如果新版本出现问题）
- 通过 Play 商店更新（无需完整 OTA）
- 由 `apexd`（`system/apex/apexd/`）管理
- 示例：ART、Conscrypt、Media、DNS Resolver、WiFi、Tethering

**源码位置：** `system/apex/`（基础设施），`packages/modules/`（各模块）

### 1.8.6 Mainline

**Project Mainline**（在 Android 10 中引入）是一项将 Android 模块化的计划，以便核心组件可以通过 Play 商店独立更新。每个 Mainline 模块都以 APEX 或更新的 APK 形式交付。

```mermaid
graph TB
    subgraph Traditional["Traditional Update Model"]
        Google1["Google releases<br/>new Android version"]
        SoC1["SoC vendor updates BSP"]
        OEM1["OEM integrates & tests"]
        Carrier1["Carrier approves"]
        User1["User receives update<br/>(6-18 months later)"]

        Google1 --> SoC1 --> OEM1 --> Carrier1 --> User1
    end

    subgraph Mainline_Model["Mainline Update Model"]
        Google2["Google updates<br/>Mainline module"]
        PlayStore["Google Play Store<br/>delivers update"]
        User2["User receives update<br/>(days/weeks)"]

        Google2 --> PlayStore --> User2
    end

    style Traditional fill:#fce4ec,stroke:#c62828
    style Mainline_Model fill:#e8f5e9,stroke:#2e7d32
```

截至 Android 17，Mainline 模块包括：

| 模块 | 类型 | 更新内容 |
|---|---|---|
| **ART** | APEX | 运行时本身（GC、JIT、AOT、核心库） |
| **Conscrypt** | APEX | TLS/SSL（证书处理、加密） |
| **DNS Resolver** | APEX | DNS 解析 |
| **Media** | APEX | 媒体编解码器、提取器、框架 |
| **WiFi** | APEX | WiFi 协议栈 |
| **Tethering** | APEX | 热点与网络共享 |
| **Bluetooth** | APEX | 蓝牙协议栈 |
| **Connectivity** | APEX | 网络连接 |
| **Telephony** | APEX | 电话框架 |
| **Permission Controller** | APK | 权限界面 |
| **Neural Networks** | APEX | NNAPI 运行时 |
| **NPU Manager** | APEX | NPU / AI 加速器管理（Android 17 新增，见第 53 章） |
| **StatsD** | APEX | 指标收集 |
| **IPsec** | APEX | VPN |
| **SDK Extensions** | APEX | API 扩展机制 |
| **AdServices** | APEX | 隐私保护广告 |
| **UWB** | APEX | 超宽带 |
| **ADB** | APEX | Android 调试桥 |
| **Health Connect** | APK | 健康与健身数据 |
| **Scheduling** | APEX | 任务调度 |
| **Profiling** | APEX | 性能剖析 |
| **On-Device Personalization** | APEX | 机器学习个性化 |

Mainline 的重要性怎么强调都不过分。在 Mainline 出现之前，DNS 解析器或媒体框架中的一个安全漏洞就需要通过一套完整的系统更新来修复，而该更新必须走完 OEM/运营商整个推送流程。有了 Mainline，Google 可以在几周内将修复推送到数十亿台设备，无论 OEM 是否已发布系统更新。

### 1.8.7 ART（Android 运行时）

**ART**（Android Runtime）是 Android 上执行应用与框架代码的托管运行时，在 Android 5.0 中取代了 Dalvik。

**核心特性：**

- 执行 DEX 字节码（Dalvik Executable 格式）
- 多层级执行：解释器、JIT 编译器、AOT 编译器（`dex2oat`）
- 基于配置文件指导的优化：JIT 生成的 profile 信息指导 AOT 编译
- 并发、分代式垃圾回收器（CC：Concurrent Copying，并发复制）
- 支持 32 位和 64 位架构（ARM、ARM64、x86、x86_64、RISC-V）
- 自身就是一个 Mainline 模块（可通过 Play 商店更新）

**源码位置：** `art/`

ART 内部实现见**第 18 章**。

### 1.8.8 Zygote

**Zygote** 是所有 Android 应用进程以及 `system_server` 的父进程。

**核心特性：**

- 在启动早期由 `init` 启动
- 预加载常用类（约 6000 多个）和资源
- 监听一个 Unix 域套接字，等待 fork 请求
- 通过 `fork()` 利用写时复制（copy-on-write）实现快速创建进程
- 在 64 位系统上有两个实例：`zygote64`（主）和 `zygote`（32 位，用于旧应用）

**源码位置：**

- 入口点：`frameworks/base/cmds/app_process/`
- Java：`frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`
- 配置：`system/zygote/`

### 1.8.9 system_server

**system_server** 是一个承载所有基于 Java 的框架服务的进程。它是 Zygote 在启动过程中 fork 的第一个进程。

**核心特性：**

- 承载 100 多个系统服务（AMS、WMS、PMS 等）
- 服务通过 Binder IPC 与应用通信
- 以 `system` 用户（UID 1000）身份运行，拥有广泛的权限
- system_server 发生崩溃会导致系统完全重启（软重启）
- 在内核和 init 之后，它是最关键的进程

**源码位置：**

- 入口点：`frameworks/base/services/java/com/android/server/SystemServer.java`
- 服务：`frameworks/base/services/core/java/com/android/server/`
- 原生组件：`frameworks/base/services/core/jni/`

### 1.8.10 SurfaceFlinger

**SurfaceFlinger** 是负责将所有可见表面（窗口、图层）合成到最终屏幕显示图像的系统服务。

```mermaid
graph LR
    App1["App 1<br/>Window"] --> BQ1["BufferQueue"]
    App2["App 2<br/>Window"] --> BQ2["BufferQueue"]
    SysUI["SystemUI<br/>(Status Bar)"] --> BQ3["BufferQueue"]
    Nav["Navigation<br/>Bar"] --> BQ4["BufferQueue"]

    BQ1 --> SF["SurfaceFlinger"]
    BQ2 --> SF
    BQ3 --> SF
    BQ4 --> SF

    SF --> HWC["HWC HAL<br/>(Hardware<br/>Composer)"]
    HWC --> Display["Display"]

    style SF fill:#e3f2fd,stroke:#1565c0
    style HWC fill:#f3e5f5,stroke:#7b1fa2
    style Display fill:#e8f5e9,stroke:#2e7d32
```

**核心特性：**

- 通过 `BufferQueue` 从所有可见窗口接收缓冲区
- 硬件图层使用 HWC（硬件合成器，Hardware Composer）进行合成，客户端合成使用 GPU
- 管理 VSYNC 时序与帧调度
- 支持多个屏幕（内置、外接、虚拟）
- 对显示性能至关重要（丢帧 = 可见卡顿）

**源码位置：** `frameworks/native/services/surfaceflinger/`

图形管线将在**第 13 章**介绍。

### 1.8.11 WindowManagerService（WMS）

**WindowManagerService** 管理窗口层次结构——决定哪些窗口可见、它们的大小和位置、Z 轴顺序（堆叠）、输入焦点，以及过渡动画。

**核心特性：**

- 管理所有屏幕上的所有窗口
- 根据屏幕尺寸、系统栏和显示区域确定窗口布局
- 与 SurfaceFlinger 协调进行图层创建和销毁
- 管理窗口过渡与动画
- 执行窗口策略（哪些窗口可以显示在顶层、焦点规则等）
- 与 ActivityTaskManagerService 紧密协作以管理 Activity 窗口

**源码位置：**
`frameworks/base/services/core/java/com/android/server/wm/`

### 1.8.12 ActivityManagerService（AMS） / ActivityTaskManagerService（ATMS）

**ActivityManagerService** 管理应用进程，包括进程生命周期（启动、停止、终止）、OOM 调整（在内存压力下选择终止哪些进程），以及广播分发。

**ActivityTaskManagerService**（从 Android 10 中由 AMS 分离）负责管理 Activity、任务和 Activity 堆栈——这些是用户可见的“任务管理”，决定哪个 Activity 处于前台、处理任务切换以及管理最近应用列表。

**核心特性：**

- AMS：进程生命周期、OOM adj、广播分发、ContentProvider、Service 绑定
- ATMS：Activity 生命周期、任务管理、最近应用、多窗口
- 这两者共同构成了 system_server 中最复杂的服务
- 源码目录 `am/` 包含 AMS，`wm/` 包含 ATMS 与 WMS（反映了 Activity 与窗口管理之间的紧密关系）

**源码位置：**

- AMS：`frameworks/base/services/core/java/com/android/server/am/`
- ATMS：`frameworks/base/services/core/java/com/android/server/wm/`

Activity 与窗口管理将在**第 22 章**介绍。

### 1.8.13 PackageManagerService（PMS）

**PackageManagerService** 负责与 APK 包相关的一切：安装、卸载、包查询、权限管理、Intent 解析以及 APK 验证。

**核心特性：**

- 在启动时扫描并索引所有已安装的软件包
- 处理 APK 安装（包括拆分 APK）
- 将 Intent 解析到目标组件
- 管理权限（安装时和运行时）
- 强制执行软件包签名与验证
- 维护软件包状态（启用/禁用的组件、默认处理程序）
- 是 system_server 中最复杂的服务之一

**源码位置：**
`frameworks/base/services/core/java/com/android/server/pm/`
## 1.9 AOSP 开发工具概览

在深入了解后续章节的细节之前，先熟悉一下日常使用 AOSP 时会用到的核心工具，会很有帮助。

### 1.9.1 源码管理

| 工具 | 命令 | 用途 |
|---|---|---|
| **repo** | `repo init`, `repo sync` | 多仓库管理（封装了 Git） |
| **git** | `git log`, `git diff`, `git commit` | 单个仓库的版本控制 |
| **Gerrit** | Web UI | 用于 AOSP 贡献的代码审查系统（Gerrit） |

### 1.9.2 构建工具

| 工具 | 命令 | 用途 |
|---|---|---|
| **lunch** | `lunch <target>` | 选择构建目标（设备 + 变体） |
| **m** | `m` | 构建整个平台 |
| **mm** | `mm` | 构建当前目录下的模块 |
| **mmm** | `mmm <path>` | 构建指定目录下的模块 |
| **mma** | `mma` | 构建并包含依赖 |
| **soong_ui** | （内部） | 构建系统入口点 |
| **blueprint** | （内部） | `.bp` 文件解析器 |

### 1.9.3 调试与分析

| 工具 | 命令示例 | 用途 |
|---|---|---|
| **adb** | `adb shell`, `adb logcat` | 设备通信、日志查看 |
| **logcat** | `adb logcat -s TAG` | 系统与应用日志查看器 |
| **dumpsys** | `adb shell dumpsys activity` | 转储系统服务状态 |
| **am** | `adb shell am start -n com.pkg/.Activity` | Activity 管理器命令 |
| **pm** | `adb shell pm list packages` | 包管理器命令 |
| **wm** | `adb shell wm size` | 窗口管理器命令 |
| **settings** | `adb shell settings get system font_scale` | 读取/写入系统设置 |
| **cmd** | `adb shell cmd package list packages` | 通用服务命令接口 |
| **Perfetto** | `perfetto -c config.pbtxt` | 全系统追踪 |
| **systrace** | `systrace.py --time=5 gfx view` | 旧版系统追踪 |
| **simpleperf** | `simpleperf record -p <pid>` | CPU 性能分析 |
| **LLDB** | `lldb` | 原生代码调试器 |
| **Android Studio** | IDE | Java/Kotlin 调试、布局检查 |

### 1.9.4 设备相关工具

| 工具 | 命令 | 用途 |
|---|---|---|
| **fastboot** | `fastboot flash system system.img` | 刷写分区镜像 |
| **adb sideload** | `adb sideload update.zip` | 在 recovery 模式下安装 OTA 包 |
| **make snod** | `make snod` | 仅重新生成系统镜像，无需全量构建 |
| **emulator** | `emulator` | 基于 QEMU 的 Android 模拟器 |
| **launch_cvd** | `launch_cvd` | Cuttlefish 虚拟设备 |
| **lshal** | `adb shell lshal` | 列出 HAL 服务 |
| **service** | `adb shell service list` | 列出 Binder 服务 |

### 1.9.5 `dumpsys` 命令：你的最佳搭档

`dumpsys`（系统服务状态转储）命令值得特别关注，因为它是 AOSP 开发中最有用的诊断工具。它会查询系统服务并将它们的内部状态以可读文本的形式打印出来：

```bash
adb shell dumpsys <service_name>
```

每个系统服务都实现了一个 `dump()` 方法，用于以人类可读的文本输出其当前状态。在调试任何问题时，通常第一个要执行的命令就是查询相应服务的 `dumpsys` 输出。
## 1.10 本书所使用的约定

在本书中，我们使用以下约定：

### 1.10.1 源代码路径

所有源代码路径均相对于 AOSP 根目录给出。当我们写：

```
frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
```

这意味着文件位于：

```
<AOSP_ROOT>/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
```

其中 `<AOSP_ROOT>` 是你运行 `repo init` 和 `repo sync` 的目录。
本书中的所有路径均相对于该根目录。

### 1.10.2 代码清单

代码清单包含语言标识符，并在相关时包含源代码文件路径：

```java
// frameworks/base/core/java/android/app/Activity.java
public void startActivity(Intent intent) {
    this.startActivity(intent, null);
}
```

当代码被缩写时，省略号（`...`）表示省略的部分：

```java
public class ActivityManagerService extends IActivityManager.Stub {
    // ... hundreds of fields ...

    @Override
    public void startActivity(...) {
        // ... implementation ...
    }
}
```

### 1.10.3 Shell 命令

Shell 命令以 `$` 前缀表示用户命令，以 `#` 前缀表示 root 命令：

```bash
$ adb shell                      # Connect to device shell
$ source build/envsetup.sh       # Set up build environment
# setenforce 0                   # Disable SELinux (root required)
```

### 1.10.4 Mermaid 图表

本书大量使用 Mermaid 图表来进行架构可视化、序列图和流程图。这些图表可由任何支持 Mermaid 的 Markdown 查看器渲染（包括 GitHub、GitLab 和大多数现代文档工具）。

### 1.10.5 术语表

| 术语 | 含义 |
|---|---|
| **AOSP** | Android 开源项目（Android Open Source Project） |
| **Framework** | 框架（Java/Kotlin 层，在 system_server 和 `android.*` API 中） |
| **Native** | 原生层（C/C++ 代码，与 Java/Kotlin 相对） |
| **HAL** | 硬件抽象层（Hardware Abstraction Layer） |
| **Service** | 系统服务（运行在 system_server 中的 Java 服务，或作为独立守护进程的原生服务） |
| **Process** | 进程（操作系统级别的进程，拥有自己的 PID 和内存空间） |
| **Binder service** | Binder 服务（可通过 Binder IPC 访问的服务） |
| **Client** | 客户端（调用 Binder 服务的进程） |
| **Server** | 服务端（承载 Binder 服务实现的进程） |
| **SoC** | 片上系统（System on Chip，例如高通骁龙、联发科天玑） |
| **OEM** | 原始设备制造商（Original Equipment Manufacturer，设备制造商，如三星、小米） |
| **BSP** | 板级支持包（Board Support Package，针对特定 SoC 的内核+驱动程序） |
| **CTS** | 兼容性测试套件（Compatibility Test Suite） |
| **VTS** | 供应商测试套件（Vendor Test Suite） |
| **GMS** | 谷歌移动服务（Google Mobile Services） |
| **CDD** | 兼容性定义文档（Compatibility Definition Document） |
| **GKI** | 通用内核映像（Generic Kernel Image） |
| **GSI** | 通用系统映像（Generic System Image） |

### 1.10.6 配合 AI 助手使用本书

每一章都是纯 Markdown 格式，并显式引用了源文件路径，这使得本书非常适合让 AI 助手在回答关于 AOSP 代码的问题时，作为背景知识来使用。

要让助手免于抓取整个网站，可以将其指向 <https://aospbooks.github.io/aosp-internal-book/llms.txt>。这是一个 [llmstxt.org](https://llmstxt.org/) 风格的索引文件，列出了每一章和附录，附有一行描述及其发布 URL，并按部分分组。助手可以先阅读 `llms.txt`，确定与您询问的子系统相关的章节，然后只获取该章节——既节省 tokens，又能给出更精准的回答。

实用工作流程：

- **将 URL 放入系统提示或项目上下文中。** 大多数编码助手（Claude Code、Cursor、Copilot Workspace、Aider）都接受任意 URL 作为背景知识。`llms.txt` 文件很小（约 15 KB），因此可以轻松容纳。
- **通过章节编号引用章节。** 像 `9.4.2` 这样的章节编号在不同编辑中保持稳定，因此当您（或助手）想要引用特定主题时，章节编号是一个持久的句柄。
- **配合 `cs.android.com` 使用。** 书中的源代码路径和行号可以直接在 Android 代码搜索（Android Code Search）上解析，因此助手可以通过跟随路径来验证或扩展书中的任何说法。
## 1.11 延伸阅读

- **AOSP 源代码 (AOSP Source)**：https://source.android.com/
- **AOSP 代码搜索 (AOSP Code Search)**：https://cs.android.com/
- **AOSP Gerrit（代码审查）**：https://android-review.googlesource.com/
- **AOSP 问题跟踪器 (AOSP Issue Tracker)**：https://issuetracker.google.com/issues?q=componentid:192735
- **Android 架构概览**：https://source.android.com/docs/core/architecture
- **Treble 项目**：https://source.android.com/docs/core/architecture/treble
- **Mainline 项目**：https://source.android.com/docs/core/ota/modular-system
- **通用内核映像 (GKI)**：https://source.android.com/docs/core/architecture/kernel/generic-kernel-image
- **兼容性测试套件 (CTS) 文档**：https://source.android.com/docs/compatibility/cts
- **兼容性定义文档 (CDD)**：https://source.android.com/docs/compatibility/cdd
- **Android API 参考**：https://developer.android.com/reference
- **Android 平台架构**：https://developer.android.com/guide/platform
## 1.12 本章小结

本章建立了与 AOSP 协作所需的基础知识：

1.  **AOSP 是开源基座**，Android 生态系统构建于其上。
    Google 叠加 GMS（Google Mobile Services，谷歌移动服务，闭源部分）。OEM 厂商添加定制。社区构建替代发行版。理解你正工作在哪个分层至关重要。

2.  **Android 的架构是一个分层软件栈**，从 Linux 内核经由 HAL（Hardware Abstraction Layer，硬件抽象层）、原生服务、ART（Android Runtime，Android 运行时）、框架服务（`system_server`）、公开 API 一直延伸到应用程序。每一层都有明确的职责，并与相邻层之间定义了清晰的接口。

3.  **源代码树规模庞大但组织有序。** 30 多个顶级目录各司其职：`art/` 负责运行时，`bionic/` 负责 C 库，`frameworks/` 负责应用框架，`hardware/` 负责 HAL 接口，`system/` 负责核心系统组件，`packages/` 负责应用程序和模块，`build/` 负责构建系统，等等。

4.  **生态系统是多方协作的成果**，参与者包括 Google（框架、CTS（Compatibility Test Suite，兼容性测试套件）、Mainline 主线模块）、SoC 供应商（内核、HAL、驱动程序）、OEM 厂商（定制化、设备点亮）以及社区（自定义 ROM、缺陷报告、代码贡献）。

5.  **Android 历经 15 年以上及 37 个 API 级别发生了巨大演进**，其中重大的架构变迁包括从 Dalvik 迁移到 ART、用于厂商分区的 Project Treble、用于模块化更新的 Project Mainline，以及用于内核标准化的 GKI（Generic Kernel Image，通用内核映像）。

6.  **开发者的旅程**始于下载和构建源代码，进而深入理解架构，并逐步发展到修改、测试并向平台做贡献。

7.  **核心概念** —— Binder、HAL、AIDL（Android Interface Definition Language，Android 接口定义语言）、HIDL（HAL Interface Definition Language，HAL 接口定义语言）、APEX（Android Pony EXpress，Android 轻量级软件包）、Mainline、ART、Zygote、`system_server`、SurfaceFlinger、WMS（Window Manager Service，窗口管理服务）、AMS（Activity Manager Service，Activity 管理服务）、PMS（Package Manager Service，包管理服务） —— 构成了 AOSP 开发的词汇表。在后续的每一章中你都会遇到它们。

在下一章，我们将卷起袖子，搭建一个完整的 AOSP 开发环境：安装依赖、下载源码、配置构建，并在模拟器上运行我们的第一次构建。