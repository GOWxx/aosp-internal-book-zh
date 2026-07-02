# 第 5 章：内核

Linux 内核是每台 Android 设备的基础。它管理硬件、强制执行安全边界、调度进程，并提供底层原语——例如 Binder IPC（Binder 进程间通信）和共享内存——整个 Android 框架都构建在这些原语之上。然而，运行在 Android 设备上的内核并非原生的上游 Linux 内核。经过超过十五年的发展，Android 积累了一系列内核修改、树外驱动和配置要求，使其有别于任何桌面或服务器 Linux 发行版。

本章深入剖析 Android 内核：Android 对上游 Linux 添加了什么，通用内核映像（Generic Kernel Image，GKI）架构如何减少碎片化，各个 Android 专用子系统在驱动层面如何工作，设备树如何描述硬件，各版本之间的内核配置如何管理，内核如何集成到 AOSP 构建系统中，以及如何调试真实设备和模拟设备上的内核级问题。

在本章中，我们会引用 AOSP 源代码树中的真实文件。此处引用的每个路径、配置片段和模块名称均可在该树中找到。本章内容基于 Android 17，其 Android 通用内核分支为 `android17-6.18`（上游 LTS 6.18）。第 5.8 节汇总了随 Android 17 引入的内核层变更，包括新的 GKI 分支、逐步成熟的 16 KB 页面大小方案，以及将 `fs_mgr` 及其相关库从 `system/core` 移至新的 `system/fs/` 树。
## 5.1 Android 内核与上游 Linux 对比

### 5.1.1 并非真正分叉的分叉

Android 并没有维护一个永久性的 Linux 内核分叉（Fork）。相反，Google 维护着一组“Android 通用内核（Android Common Kernel，ACK）”分支，这些分支跟踪特定的上游长期支持（Long-Term Support，LTS）版本。每个 ACK 分支都从一个上游 LTS 标签（例如 `6.6`、`6.12`、`6.18`）开始，并添加一组精心筛选的补丁，以提供 Android 特有的功能。Android 17 的分支是 `android17-6.18`，跟踪上游 LTS 6.18。这些补丁可分为以下几类：

1. **Android 专用驱动**，用于实现核心平台功能（Binder、ashmem、incremental-fs）
2. **调度器和内存管理变更**，旨在提升移动设备的交互性能
3. **安全加固**，超出上游默认提供的程度
4. **厂商钩子基础设施**（追踪事件和受限厂商钩子），允许 SoC 厂商在不修改内核核心代码的前提下定制行为
5. **测试与调试基础设施**，深度集成于 Android 的测试流水线

目标是尽可能缩小与上游的差异。多年来，许多最初出现在 Android 树中的补丁已被合入上游———唤醒锁（现为 `PM_WAKELOCKS`）、低内存终止器（已被基于 PSI（压力停顿信息，Pressure Stall Information）的用户空间 lmkd 取代）以及 `ashmem`（正逐渐被 `memfd` 取代）都是这种融合的典型例子。

### 5.1.2 主要的 Android 内核新增功能

下表总结了 Android 在标准上游内核之上所增加或必须依赖的最关键内核级功能：

| 功能 | 内核配置 | 用途 | 状态 |
|------|---------|------|------|
| Binder IPC | `CONFIG_ANDROID_BINDER_IPC` | 为所有框架服务提供跨进程通信 | 已激活，必需 |
| Binderfs | `CONFIG_ANDROID_BINDERFS` | 动态 Binder 设备管理 | 已激活，必需 |
| Ashmem | `CONFIG_ASHMEM` | 匿名共享内存区域 | 已激活，正向 memfd 过渡 |
| 唤醒锁 | `CONFIG_PM_WAKELOCKS` | 在关键操作期间阻止系统挂起 | 已激活，必需 |
| PSI（压力停顿信息） | `CONFIG_PSI` | 为 lmkd 提供内存压力监控 | 已激活，必需 |
| DMA-BUF 堆 | `CONFIG_DMABUF_HEAPS_SYSTEM` | 图形缓冲区分配（ION 的替代方案） | 已激活 |
| FUSE 文件系统 | `CONFIG_FUSE_FS` | 用于存储访问的用户态文件系统 | 已激活，必需 |
| Incremental FS | `CONFIG_INCREMENTAL_FS` | 实现按需的 APK 块加载 | 已激活 |
| dm-verity | `CONFIG_DM_VERITY` | 系统分区的验证启动 | 已激活，必需 |
| FS 加密 | `CONFIG_FS_ENCRYPTION` | 针对用户数据的基于文件的加密 | 已激活，必需 |
| FS verity | `CONFIG_FS_VERITY` | 逐文件的完整性校验 | 已激活，必需 |
| UID 系统统计 | `CONFIG_UID_SYS_STATS` | 按 UID 的 I/O 与 CPU 用量统计 | 已激活，必需 |
| CPU 频率时长 | `CONFIG_CPU_FREQ_TIMES` | 按 UID 的 CPU 频率驻留跟踪 | 已激活，必需 |
| GPU 内存追踪 | `CONFIG_TRACE_GPU_MEM` | GPU 内存分配跟踪 | 已激活，必需 |

这些配置项在 AOSP 源码树 `kernel/configs/` 目录下的 Android 基础配置片段中被标记为必需项。

### 5.1.3 架构对比

下面的图解展示了 Android 内核在分层架构方面与上游 Linux 内核的差异：

```mermaid
graph TB
    subgraph "Android Kernel"
        direction TB
        AUP["Upstream Linux LTS<br/>(e.g., 6.12)"]
        AAN["Android-Specific Drivers<br/>Binder, ashmem, incremental-fs"]
        AVH["Vendor Hook Infrastructure<br/>android_rvh_*, android_vh_*"]
        ASH["Security Hardening<br/>SELinux enforcement, dm-verity,<br/>fs-encryption, CFI"]
        APM["Power Management<br/>Wakelocks, suspend blockers,<br/>CPU freq governor hooks"]
        ADB["Debug & Tracing<br/>GPU mem trace, UID stats,<br/>Perfetto integration"]

        AUP --> AAN
        AUP --> AVH
        AUP --> ASH
        AUP --> APM
        AUP --> ADB
    end

    subgraph "Upstream Linux Kernel"
        direction TB
        UUP["Upstream Linux LTS<br/>(e.g., 6.12)"]
        UDR["Standard Drivers<br/>GPU, network, storage, input"]
        USH["Security<br/>SELinux, AppArmor,<br/>seccomp, namespaces"]
        UPM["Power Management<br/>cpufreq, cpuidle,<br/>runtime PM"]
        UDB["Debug & Tracing<br/>ftrace, perf, eBPF"]

        UUP --> UDR
        UUP --> USH
        UUP --> UPM
        UUP --> UDB
    end

    style AAN fill:#e1f5fe
    style AVH fill:#e1f5fe
    style APM fill:#e1f5fe
    style ADB fill:#e1f5fe
```

### 5.1.4 上游融合趋势

Google 一直在积极努力缩小 Android 通用内核与上游 Linux 之间的差异。一些历史上仅为 Android 所独有的功能已经合入上游，或正在合入过程中：

**已合入上游或正在融合的功能：**

- `PM_WAKELOCKS` —— 唤醒锁基础设施现已成为上游 Linux 的一部分
- PSI（压力停顿信息）—— 最初为 Android 的 lmkd 研发，现已成为标准内核功能
- 旧的内核空间低内存终止器（`CONFIG_ANDROID_LOW_MEMORY_KILLER`）已被移除；Android 现在使用一个读取 PSI 事件的用户态守护进程（lmkd）
- 对于新代码，`memfd_create()` 正在逐渐取代 `ashmem`
- ION 分配器已被上游的 DMA-BUF 堆框架替换

**仍为 Android 独有的功能：**

- Binder 驱动（深度集成于 Android 的 IPC 模型）
- Incremental FS（专为 APK 流式传输定制）
- 厂商钩子（trace_android_rvh_* 和 trace_android_vh_*）
- 基于 UID 的资源统计（`CONFIG_UID_SYS_STATS`、`CONFIG_CPU_FREQ_TIMES`）

对旧的内核空间低内存终止器的显式禁用，在基础配置片段中清晰可见。在 Android 16（分支 `b`）针对内核 6.12 的配置中：

```
# CONFIG_ANDROID_LOW_MEMORY_KILLER is not set
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 2 行。

这一行配置讲述了一个持续多年的迁移故事：内核的进程内 OOM 终止器已被一个复杂的用户态守护进程取而代之，后者利用 PSI 事件做出更智能的内存管理决策。
## 5.2 GKI（Generic Kernel Image，通用内核映像）

### 5.2.1 碎片化问题

在 GKI 之前，每台 Android 设备都搭载独有的内核。SoC 供应商（Qualcomm、MediaTek、Samsung LSI 等）会取一个 Android Common Kernel 分支，为其 SoC 打上数百个补丁，再传给设备 OEM 厂商；OEM 又会为各自的特定硬件打上更多补丁。结果便形成了一个深度碎片化的生态系统：

- 没有供应商配合，安全补丁无法下发到内核
- 每台设备都有无法独立更新的唯一内核二进制文件
- 内核错误需要修复才能在各家供应商的代码树中传播
- 大规模测试不可能进行，因为没有两台设备运行相同的内核

```mermaid
graph TD
    subgraph "Pre-GKI: Fragmented Kernel Ecosystem"
        UL["Upstream Linux LTS"]
        ACK["Android Common Kernel"]
        QC["Qualcomm Kernel Fork"]
        MT["MediaTek Kernel Fork"]
        SS["Samsung Kernel Fork"]
        D1["Device A Kernel"]
        D2["Device B Kernel"]
        D3["Device C Kernel"]
        D4["Device D Kernel"]
        D5["Device E Kernel"]
        D6["Device F Kernel"]

        UL -->|"merge"| ACK
        ACK -->|"fork + SoC patches"| QC
        ACK -->|"fork + SoC patches"| MT
        ACK -->|"fork + SoC patches"| SS
        QC -->|"fork + board patches"| D1
        QC -->|"fork + board patches"| D2
        MT -->|"fork + board patches"| D3
        MT -->|"fork + board patches"| D4
        SS -->|"fork + board patches"| D5
        SS -->|"fork + board patches"| D6
    end

    style UL fill:#c8e6c9
    style D1 fill:#ffcdd2
    style D2 fill:#ffcdd2
    style D3 fill:#ffcdd2
    style D4 fill:#ffcdd2
    style D5 fill:#ffcdd2
    style D6 fill:#ffcdd2
```

### 5.2.2 GKI 2.0 架构

GKI 通过将内核拆分为两个部分来解决这一问题：

1. **GKI 核心内核** —— 由 Google 基于 Android Common Kernel 源码构建的单一二进制文件。该二进制在使用相同内核版本的所有设备上完全一致。

2. **供应商模块** —— 可加载内核模块（`.ko` 文件），包含所有 SoC 相关和特定于设备的代码。这些模块由供应商基于稳定的内核模块接口（KMI，Kernel Module Interface）编译。

```mermaid
graph TB
    subgraph "GKI 2.0 Architecture"
        direction TB

        subgraph "Google-Built (Identical Across Devices)"
            GKI["GKI Core Kernel Image<br/>vmlinux / Image.lz4"]
            GKIM["GKI Kernel Modules<br/>(system_dlkm partition)"]
        end

        subgraph "Kernel Module Interface (KMI)"
            KMI["Stable Symbol List<br/>(tens of thousands of<br/>exported symbols)<br/>abi_symbollist"]
            ABI["ABI Definition<br/>abi.stg (multi-MB)"]
        end

        subgraph "Vendor-Built (SoC/Device Specific)"
            VM["Vendor Kernel Modules<br/>(vendor partition)"]
            VD["Vendor DLKM<br/>(vendor_dlkm partition)"]
        end

        GKI -->|"exports symbols via"| KMI
        KMI -->|"consumed by"| VM
        KMI -->|"consumed by"| VD
        GKIM -->|"also uses"| KMI
    end

    subgraph "Device Partitions"
        BP["boot.img<br/>(GKI kernel)"]
        SD["system_dlkm.img<br/>(GKI modules)"]
        VP["vendor.img<br/>(vendor modules)"]
        VDP["vendor_dlkm.img<br/>(vendor DLKM)"]
    end

    GKI --> BP
    GKIM --> SD
    VM --> VP
    VD --> VDP

    style GKI fill:#c8e6c9
    style GKIM fill:#c8e6c9
    style KMI fill:#fff9c4
    style VM fill:#e1f5fe
    style VD fill:#e1f5fe
```

### 5.2.3 内核模块接口（KMI）

KMI 是 GKI 核心内核与供应商模块之间的契约，它包含：

1. **符号列表** —— 允许供应商模块调用的内核函数与变量的集合。此列表的大小会因分支不同而有所变化，因为 KMI 是经过精心整理的；对于 6.6 内核，它约包含 38,840 个条目，而较新的 6.18 分支则提供更紧凑的列表，大约有 22,961 个条目。

    **源文件**：`kernel/prebuilts/6.6/arm64/abi_symbollist`（38,840 行），
    `kernel/prebuilts/6.18/arm64/abi_symbollist`（22,961 行）

    符号列表以常用符号开头，并按节进行组织：

    ```
    [abi_symbol_list]
    # commonly used symbols
        module_layout
        __put_task_struct
        utf8_data_table

    [abi_symbol_list]
        add_cpu
        add_device_randomness
        add_timer
        ...
    ```

2. **ABI 定义** —— 一种机器可读的描述，涵盖 KMI 导出的类型、结构体和函数签名。对于 6.6 内核，该文件大小约为 7.8 MB；6.18 分支的 `abi.stg` 大小相当（大约 7.7 MB）。

    **源文件**：`kernel/prebuilts/6.6/arm64/abi.stg`（7,819,214 字节），
    `kernel/prebuilts/6.18/arm64/abi.stg`（约 7.7 MB）

3. **模块版本控制**（`CONFIG_MODVERSIONS=y`） —— 基于每个导出符号的原型计算出 CRC 校验和。若某符号的签名发生变更，则基于旧版本编译的模块将无法加载。

KMI 在每个 GKI 版本中被冻结。一旦冻结，Google 保证在该内核分支的生命周期内，符号列表和 ABI 不会发生向后不兼容的变更。这使得供应商可以独立于内核更新发布模块更新，反之亦然。

### 5.2.4 KMI 符号稳定性保障

配置选项 `CONFIG_MODVERSIONS=y`（存在于所有 Android 基础配置中）会在编译时为每个导出符号生成 CRC。当模块加载时，内核会检查模块中的 CRC 与运行内核中的 CRC 是否匹配。若不匹配，模块加载将失败并给出类似如下的错误：

```
disagrees about version of symbol <name>
```

这便是 KMI 稳定性的执行机制：即使符号名称存在，其类型签名的变更也会被检测并拒绝。

### 5.2.5 供应商钩子（Vendor Hooks）

由于供应商无法修改 GKI 核心内核，他们需要一种机制来为其 SoC 定制内核行为。GKI 通过**供应商钩子**提供这一能力 —— 即轻量级的跟踪点（tracepoints），供应商可为其注册回调函数：

- **`android_vh_*`**（供应商钩子） —— 供应商可挂载的标准跟踪点。在任何上下文中调用都是安全的。
- **`android_rvh_*`**（受限供应商钩子） —— 位于性能关键路径中的钩子，其回调必须满足更严格的要求。

KMI 符号列表中包含了供应商钩子的注册函数：

```
android_rvh_probe_register
```

**源文件**：`kernel/prebuilts/6.6/arm64/abi_symbollist`，第 28 行

供应商钩子使 SoC 供应商能够：

- 针对其 big.LITTLE/DynamIQ CPU 拓扑定制调度器
- 添加与特定传感器硬件绑定的温控管理逻辑
- 实现定制的内存管理策略
- 接入电源管理决策

### 5.2.6 AOSP 中的 GKI 预构建内核

AOSP 源码树附带了供模拟器和参考设备使用的预构建 GKI 内核。这些预构建文件包括：

```
kernel/prebuilts/
    6.1/
        arm64/
        x86_64/
    6.6/
        arm64/          # 114 files total, ~96 .ko modules
            kernel-6.6              # Uncompressed kernel image
            kernel-6.6-gz           # Gzip-compressed kernel
            kernel-6.6-lz4          # LZ4-compressed kernel
            kernel-6.6-allsyms      # Debug kernel with all symbols
            kernel-6.6-gz-allsyms   # Debug compressed kernel
            kernel-6.6-lz4-allsyms  # Debug LZ4 compressed kernel
            vmlinux                  # ELF kernel with debug info
            System.map               # Symbol address map
            System.map-allsyms       # Full symbol map
            abi_symbollist           # KMI symbol list (38,840 lines)
            abi_symbollist.raw       # Raw symbol names
            abi.stg                  # ABI definition (~7.8 MB)
            abi-full.stg             # Full ABI definition
            kernel_version.mk        # Version string for build system
            *.ko                     # ~96 GKI kernel modules
        x86_64/
    6.12/
        arm64/
        x86_64/
    6.18/                   # Android 17 GKI prebuilt (LTS 6.18)
        arm64/              # ~104 .ko modules; includes a 16k/ subtree
            16k/            # 16 KB page size variant of the same kernel + modules
            x86_64/
        x86_64/
    common-modules/
        virtual-device/
            6.1/
            6.6/
                arm64/   # 54 device-specific modules
                x86-64/
            6.12/
            6.18/
            mainline/
        trusty/
    mainline/
        arm64/
        x86_64/
```

6.18 arm64 预构建内核的版本字符串揭示了其来源：

```
BOARD_KERNEL_VERSION := 6.18.16-android17-1-gb61cd7ae4209-ab15097451-4k
```

**源文件**：`kernel/prebuilts/6.18/arm64/kernel_version.mk`

分解如下：

- `6.18.16` —— 上游 LTS 版本 6.18，补丁级别 16
- `android17` —— Android 17 ACK 分支
- `1` —— 来自该分支的第一个发布版本（该分支在 Android 17 中是新分支）
- `gb61cd7ae4209` —— git 提交哈希
- `ab15097451` —— Android 构建 ID
- `4k` —— 4 KB 页大小变体

位于 `kernel/prebuilts/6.18/arm64/16k/` 下的 16 KB 页大小构建版本，除没有 `-4k` 后缀外，具有相同的来源：

```
BOARD_KERNEL_VERSION := 6.18.16-android17-1-gb61cd7ae4209-ab15097451
```

**源文件**：`kernel/prebuilts/6.18/arm64/16k/kernel_version.mk`

作为对比，较旧的 Android 15 / 内核 6.6 预构建版本字符串为 `6.6.119-android15-8-gf79a8f9ddb6e-ab14880967-4k`，解码方式相同（LTS 6.6 补丁级别 100，Android 15 ACK 分支，第八个发布版本）。

**源文件**：`kernel/prebuilts/6.6/arm64/kernel_version.mk`

### 5.2.7 GKI 发布生命周期

每个 GKI 内核分支都有明确的发布和终止支持（EOL，End-of-Life）日期。这些信息记录在 `kernel/configs/kernel-lifetimes.xml` 中：

```xml
<branch name="android16-6.12"
        min_android_release="16"
        version="6.12"
        launch="2024-11-17"
        eol="2029-07-01">
    <lts-versions>
        <release version="6.12.23" launch="2025-06-12" eol="2026-10-01"/>
        <release version="6.12.30" launch="2025-07-11" eol="2026-11-01"/>
        <release version="6.12.38" launch="2025-08-11" eol="2027-01-01"/>
        <release version="6.12.58" launch="2025-12-11" eol="2027-04-01"/>
    </lts-versions>
</branch>
<branch name="android17-6.18"
        min_android_release="17"
        version="6.18"
        launch="2025-11-30"
        eol="2030-07-01">
    <no-releases reason="branch in pre-release phase"/>
</branch>
```

**源文件**：`kernel/configs/kernel-lifetimes.xml`，第 157-167 行

从该文件可得出以下关键结论：

- 内核分支跨越多年（例如 android14-6.1 从 2022 年运行至 2029 年）
- 每个分支包含特定的 LTS 发布版本，并有各自的 EOL 日期
- 季度 GKI 发布版本有 12-15 个月的支持窗口
- 较旧的分支（5.10 之前）被标记为“非 GKI 内核”，因为 GKI 自 Android 12 起随 5.10 内核引入

受支持内核版本的完整谱系：

| 分支 | 内核 | 最低 Android 版本 | 发布 | EOL |
|--------|--------|-------------|--------|-----|
| android12-5.10 | 5.10 | 12 | 2020-12 | 2027-07 |
| android13-5.15 | 5.15 | 13 | 2021-10 | 2028-07 |
| android14-5.15 | 5.15 | 14 | 2021-10 | 2028-07 |
| android14-6.1 | 6.1 | 14 | 2022-12 | 2029-07 |
| android15-6.6 | 6.6 | 15 | 2023-10 | 2028-07 |
| android16-6.12 | 6.12 | 16 | 2024-11 | 2029-07 |
| android17-6.18 | 6.18 | 17 | 2025-11 | 2030-07 |

`android17-6.18` 分支是最新的条目。在 Android 17 源码树切出时，它仍处于预发布阶段：其条目携带 `<no-releases reason="branch in pre-release phase"/>` 标记，而非具体的 LTS 发布列表，因为尚未有其季度 GKI 发布版本。另请注意，Android 11（`r/`）内核配置片段已在本周期移除，这意味着最旧的仍被跟踪的配置目录现已退役。

### 5.2.8 供应商如何在不派生代码的前提下进行扩展

在 GKI 下，供应商扩展模型的工作方式如下：

```mermaid
sequenceDiagram
    participant G as Google
    participant V as Vendor (SoC)
    participant O as OEM

    G->>G: Build GKI kernel from ACK branch
    G->>G: Freeze KMI (symbol list + ABI)
    G->>V: Publish GKI kernel + KMI headers

    V->>V: Build vendor modules against KMI
    V->>V: Register vendor hook callbacks
    V->>O: Ship vendor modules (.ko files)

    O->>O: Assemble boot.img (GKI kernel)
    O->>O: Assemble vendor.img (vendor modules)
    O->>O: Assemble vendor_dlkm.img (optional)

    Note over G,O: Later: Google releases kernel security update
    G->>G: Build updated GKI kernel (KMI preserved)
    G->>O: Ship updated boot.img via OTA
    Note over O: Vendor modules continue to work<br/>because KMI is stable
```

这种分离意味着：

- Google 可以无需供应商参与即可更新内核修复安全问题
- 供应商可以无需等待内核更新即可更新其模块
- OEM 可以在同一 KMI 代际内混搭 GKI 内核版本与供应商模块版本
## 5.3 关键 Android 专用内核特性

### 5.3.1 Binder 驱动

Binder 是 Android 的进程间通信（inter-process communication, IPC）机制。应用与系统服务之间的每一次交互——启动 Activity、绑定 Service、查询 ContentProvider、发送 Intent——都通过 Binder 传递。Binder 驱动是实现这一切的内核组件。

#### 内核配置

Binder 需要在 Android 基础配置中启用两个配置选项：

```
CONFIG_ANDROID_BINDER_IPC=y
CONFIG_ANDROID_BINDERFS=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 18–19 行

`CONFIG_ANDROID_BINDERFS` 选项启用了 `binderfs`，一种专用文件系统，允许动态创建 Binder 设备节点。这替代了此前将 `/dev/binder`、`/dev/hwbinder` 和 `/dev/vndbinder` 作为静态设备节点创建的传统方式。

#### 事务模型

Binder 驱动实现了一种具有以下特征的同步 RPC 机制：

```mermaid
sequenceDiagram
    participant CA as Client Process (App)
    participant BD as Binder Driver (/dev/binder)
    participant SA as Server Process (system_server)

    CA->>BD: ioctl(BINDER_WRITE_READ)<br/>BC_TRANSACTION
    Note over BD: Copy transaction data<br/>from client address space
    BD->>BD: Allocate buffer in<br/>server's mmap region
    Note over BD: Copy data into server's<br/>pre-mapped buffer<br/>(single copy!)
    BD->>SA: Wake server thread<br/>BR_TRANSACTION
    SA->>SA: Process request
    SA->>BD: ioctl(BINDER_WRITE_READ)<br/>BC_REPLY
    Note over BD: Copy reply data<br/>to client's mmap region
    BD->>CA: Wake client thread<br/>BR_REPLY
```

事务模型的关键方面：

1. **单拷贝数据传输**：Binder 驱动使用 `mmap()` 在服务端进程的地址空间中创建一块共享内存区域。当客户端发送事务时，驱动将数据直接从客户端的用户空间缓冲区拷贝到服务端的 mmap 映射区域。这意味着数据只被拷贝一次（从客户端用户空间到服务端内核映射缓冲区），而不是传统 IPC 机制所需的两次拷贝（客户端到内核，内核到服务端）。

2. **对象转换**：当事务跨越进程边界时，Binder 句柄（对远程对象的引用）由驱动进行转换。驱动维护着一个基于引用计数的 Binder 节点及其代理句柄的映射关系。

3. **死亡通知**：进程可以注册在另一个进程中的 Binder 对象终止时的通知。驱动会跟踪这些注册，并在托管进程退出时发送 `BR_DEAD_BINDER` 通知。

4. **安全上下文传递**：驱动将调用者的 PID、UID 和 SELinux 安全上下文嵌入到每个事务中，使服务端能够据此做出授权决策。

#### 内存映射

每个打开 Binder 设备的进程都通过 `mmap()` 映射一块内存区域。驱动使用该区域来投递事务数据：

```mermaid
graph LR
    subgraph "Client Process"
        CUS["User Space<br/>Parcel data buffer"]
    end

    subgraph "Kernel"
        BD["Binder Driver"]
        KBuf["Kernel buffer<br/>(copy_from_user)"]
    end

    subgraph "Server Process"
        SMap["mmap'd region<br/>(1 MB default)"]
        SUS["User Space<br/>Unmarshalled data"]
    end

    CUS -->|"1. copy_from_user"| KBuf
    KBuf -->|"2. copy to mmap region<br/>(already mapped in server)"| SMap
    SMap -->|"3. Direct access<br/>(no copy needed)"| SUS

    style KBuf fill:#fff9c4
    style SMap fill:#c8e6c9
```

默认的 mmap 大小是 1 MB 减去两个页（1,048,576 - 8,192 = 1,040,384 字节）。这是单个进程在任何时刻正在进行中的传入事务所可能传输的最大数据量。

#### 线程管理

Binder 驱动为每个进程管理一个线程池：

- 当进程打开 Binder 设备时，它通过 `BINDER_SET_CONTEXT_MGR` 向 servicemanager 注册自己，或开始处理事务。
- 当所有现有线程都处于忙碌状态时，驱动可以通过 `BR_SPAWN_LOOPER` 请求创建新线程。
- 最大线程数通过 `BINDER_SET_MAX_THREADS` 设置。
- 线程通过 `ioctl(BINDER_WRITE_READ)` 进入驱动，并在事务到达或有待发送的回复之前保持阻塞。

Binder 线程管理的用户空间侧实现在 `frameworks/native/libs/binder/IPCThreadState.cpp` 中：

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp
#include <binder/IPCThreadState.h>
#include <sys/ioctl.h>
#include "binder_module.h"
```

**来源**：`frameworks/native/libs/binder/IPCThreadState.cpp`

#### 三种 Binder 域

现代 Android 使用三个独立的 Binder 域，每个域有自己的设备节点，以强化 Treble 架构分离：

| 域 | 设备 | 目的 | 用户 |
|--------|--------|---------|-------|
| Framework | `/dev/binder` | 应用到框架的 IPC | 应用、system_server |
| Hardware | `/dev/hwbinder` | 框架到 HAL 的 IPC | system_server、HAL 进程 |
| Vendor | `/dev/vndbinder` | 厂商内部 IPC | 仅限厂商进程 |

通过 `binderfs`（`CONFIG_ANDROID_BINDERFS=y`），这些设备节点是通过挂载 binderfs 文件系统动态创建的，而不是通过 `mknod` 静态创建。这使得容器化的 Android 实例可以拥有自己隔离的 Binder 命名空间。

### 5.3.2 DMA-BUF Heap 系统

#### 从 ION 到 DMA-BUF Heaps

ION 内存分配器是 Android 为解决物理连续或具有其他特殊约束的内存缓冲区分配而提出的最初方案，这些缓冲区供 GPU、相机、视频编解码器和显示硬件使用。ION 是一个仅用于 Android 的树外（out-of-tree）驱动，位于 `drivers/staging/android/` 中。

从内核 5.10 开始，ION 已被上游的 **DMA-BUF heap 框架**取代。该框架提供了相同的功能——分配可在硬件设备和用户空间之间共享的 DMA 能力缓冲区——但通过一个标准的、上游的内核接口实现。

```mermaid
graph TB
    subgraph "Old: ION Allocator (Deprecated)"
        ION_DEV["/dev/ion"]
        ION_HEAP["ION Heap<br/>(system, CMA, carveout)"]
        ION_BUF["ION Buffer"]
        ION_FD["DMA-BUF fd"]

        ION_DEV --> ION_HEAP
        ION_HEAP --> ION_BUF
        ION_BUF --> ION_FD
    end

    subgraph "New: DMA-BUF Heaps (Upstream)"
        HEAP_DEV["/dev/dma_heap/{name}"]
        SYS_HEAP["System Heap<br/>/dev/dma_heap/system"]
        CMA_HEAP["CMA Heap<br/>/dev/dma_heap/linux,cma"]
        VENDOR_HEAP["Vendor Heaps<br/>/dev/dma_heap/{vendor}"]
        DMABUF_FD["DMA-BUF fd"]

        HEAP_DEV --> SYS_HEAP
        HEAP_DEV --> CMA_HEAP
        HEAP_DEV --> VENDOR_HEAP
        SYS_HEAP --> DMABUF_FD
        CMA_HEAP --> DMABUF_FD
        VENDOR_HEAP --> DMABUF_FD
    end

    style ION_DEV fill:#ffcdd2
    style HEAP_DEV fill:#c8e6c9
```

#### DMA-BUF Heaps 的工作方式

1. **Heap 注册**：内核驱动向 DMA-BUF heap 框架注册堆，每个堆在 `/dev/dma_heap/` 下表现为一个字符设备。

2. **分配**：用户空间打开相应的堆设备并调用 `ioctl(DMA_HEAP_IOCTL_ALLOC)` 分配缓冲区。返回的文件描述符即为 DMA-BUF fd。

3. **共享**：DMA-BUF fd 可以通过 Unix 域套接字或 Binder 传递给其他进程。任何持有该 fd 的进程都可以将缓冲区映射到其地址空间或将其传递给硬件设备驱动。

4. **零拷贝管线**：GPU、相机和显示器都可以通过 DMA-BUF fd 引用相同的物理内存，从而避免图形管线中的内存拷贝。

模拟器的 goldfish 模块包含一个 `system_heap.ko` 模块，为虚拟设备提供 DMA-BUF system heap：

**来源**：`prebuilts/qemu-kernel/arm64/6.12/goldfish_modules/system_heap.ko`

#### 配置

GKI 基础配置要求启用同步文件（sync file）支持，这是面向用户空间的 DMA-BUF 同步栅栏（fence）接口：

```
CONFIG_SYNC_FILE=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 238 行

### 5.3.3 FUSE Passthrough 与存储访问

#### 存储访问问题

Android 的存储模型经历了多次修订：

1. **Android 10 之前**：SDCardFS（一种可堆叠的文件系统）为每个应用提供具有不同权限集的存储视图。
2. **Android 10 及更高版本**：SDCardFS 被弃用，转而使用 FUSE，并完全在用户空间通过 MediaProvider 进程运行。
3. **Android 12 及更高版本**：引入 FUSE passthrough，以恢复因所有 I/O 都经过用户空间守护进程而损失的性能。

```mermaid
graph TB
    subgraph "App Storage Access Flow"
        APP["Application"]
        VFS["VFS Layer"]

        subgraph "FUSE Path"
            FUSE_K["FUSE Kernel Module"]
            MP["MediaProvider<br/>(userspace daemon)"]
            PT["Passthrough<br/>(direct to lower fs)"]
        end

        FS["Lower Filesystem<br/>(ext4 / f2fs)"]

        APP -->|"open(/storage/emulated/0/...)"| VFS
        VFS -->|"FUSE mount"| FUSE_K
        FUSE_K -->|"permission check"| MP
        MP -->|"authorized"| PT
        PT -->|"direct I/O"| FS
        FUSE_K -.->|"slow path:<br/>data through userspace"| MP
        MP -.->|"slow path"| FS
    end

    style PT fill:#c8e6c9
    style MP fill:#fff9c4
```

#### FUSE Passthrough 的工作方式

FUSE passthrough 允许 FUSE 守护进程（MediaProvider）指明某些文件操作应直接由内核处理，从而在数据传输时绕过 FUSE 用户空间守护进程：

1. 应用通过 FUSE 挂载点打开一个文件（例如 `/storage/emulated/0/Download/photo.jpg`）。
2. FUSE 内核模块向 MediaProvider 发送 `OPEN` 请求。
3. MediaProvider 检查权限，如果获得授权，则在实际文件系统上打开底层文件，并告知 FUSE 内核模块对该文件使用 passthrough。
4. 之后来自应用的 `read()` 和 `write()` 调用将直接从 FUSE 内核模块转到下层文件系统，完全绕过 MediaProvider。

这在提供 MediaProvider 权限检查所带来的安全优势的同时，为实际数据 I/O 恢复了近乎原生的文件系统性能。

#### 配置

Android 基础配置中强制要求 FUSE 文件系统支持：

```
CONFIG_FUSE_FS=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 69 行

### 5.3.4 Incremental FS

#### 目的与设计

Incremental FS（`incfs`）使 Android 能够在 APK 的所有数据下载完成之前就开始使用它。这是支持 Android"增量 APK 安装"功能的内核组件，该功能允许大型应用（尤其是游戏）在仍然流式传输其数据的同时启动。

```mermaid
sequenceDiagram
    participant PM as Package Manager
    participant IDS as Incremental Data Service
    participant INCFS as Incremental FS (kernel)
    participant APP as Application

    PM->>INCFS: Mount incfs for package
    PM->>IDS: Begin streaming APK data
    IDS->>INCFS: Fill initial blocks<br/>(IOC_FILL_BLOCKS)

    APP->>INCFS: Read block N
    alt Block N is present
        INCFS->>APP: Return data immediately
    else Block N is missing
        INCFS->>IDS: Request block N<br/>(via .pending_reads)
        IDS->>IDS: Download block N<br/>from server
        IDS->>INCFS: Fill block N<br/>(IOC_FILL_BLOCKS)
        INCFS->>APP: Return data
    end
```

#### 内核接口

Incremental FS 内核模块通过定义在用户空间头文件 `system/incremental_delivery/incfs/kernel-headers/linux/incrementalfs.h` 中的 ioctl 命令来暴露其接口：

```c
#define INCFS_NAME "incremental-fs"
#define INCFS_MAGIC_NUMBER (0x5346434e49ul & ULONG_MAX)
#define INCFS_DATA_FILE_BLOCK_SIZE 4096

#define INCFS_IOC_CREATE_FILE \
    _IOWR(INCFS_IOCTL_BASE_CODE, 30, struct incfs_new_file_args)
#define INCFS_IOC_FILL_BLOCKS \
    _IOR(INCFS_IOCTL_BASE_CODE, 32, struct incfs_fill_blocks)
#define INCFS_IOC_GET_FILLED_BLOCKS \
    _IOR(INCFS_IOCTL_BASE_CODE, 34, struct incfs_get_filled_blocks_args)
```

**来源**：`system/incremental_delivery/incfs/kernel-headers/linux/incrementalfs.h`

关键设计特征：

1. **块级粒度**：文件被划分为 4 KB 的块。每个块可以独立地存在或不存在。

2. **按需调页（Demand paging）**：当进程读取一个尚未交付的块时，内核会阻塞该读取操作，并通知用户空间数据加载器（通过 `.pending_reads` 特殊文件）去获取该块。

3. **压缩支持**：块可以使用 LZ4 或 Zstd 进行压缩存储：
   ```c
   enum incfs_compression_alg {
     COMPRESSION_NONE = 0,
     COMPRESSION_LZ4 = 1,
     COMPRESSION_ZSTD = 2,
   };
   ```

4. **完整性验证**：Incremental FS 支持按文件哈希树（`INCFS_BLOCK_FLAGS_HASH`）和 fs-verity 集成（`INCFS_XATTR_VERITY_NAME`），用于在块到达时验证其完整性。

5. **特殊文件**：该文件系统会暴露几个用于监控和控制的特殊文件：
   - `.pending_reads`——由数据加载器读取，以发现哪些块是需要的
   - `.log`——用于调试的访问日志
   - `.blocks_written`——跟踪写入进度
   - `.index`——将文件 ID 映射到索引节点（inode）
   - `.incomplete`——列出尚未完全加载的文件

#### 用户空间集成

用户空间组件位于 `system/incremental_delivery/incfs/` 中：

```
system/incremental_delivery/
    incfs/
        Android.bp
        incfs.cpp           # Core incfs library
        incfs_ndk.c         # NDK interface
        MountRegistry.cpp   # Mount point tracking
        path.cpp            # Path utilities
        kernel-headers/
            linux/
                incrementalfs.h  # Kernel UAPI header
    libdataloader/          # Data loader service interface
    sysprop/                # System properties for incfs
```

**来源**：`system/incremental_delivery/incfs/`

### 5.3.5 Ashmem 与共享内存

Android 共享内存（ashmem）提供基于名称、带引用计数的共享内存区域。它被基础配置所要求：

```
CONFIG_ASHMEM=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 20 行

Ashmem 与标准 POSIX 共享内存（`shm_open`）在以下几个方面不同：

- 区域可以被固定（pin）和解除固定（unpin），允许内核在内存压力下回收已解除固定的页
- 区域通过文件描述符进行引用计数——当最后一个 fd 关闭时，内存即被释放
- 区域可以为安全目的而密封（设为不可变）

虽然 ashmem 因向后兼容仍然是必需的，但建议新代码使用 `memfd_create()`，这是上游 Linux 的等价接口，通过标准内核 API 提供了类似的功能。

### 5.3.6 唤醒锁（Wakelocks）与电源管理

Android 的 wakelock 机制可在关键操作进行期间阻止系统进入休眠。其内核组件为：

```
CONFIG_PM_WAKELOCKS=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 210 行

注意，`CONFIG_PM_AUTOSLEEP` 被显式禁用：

```
# CONFIG_PM_AUTOSLEEP is not set
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 12 行

这是因为 Android 从用户空间（通过 PowerManager 服务）管理睡眠/唤醒周期，而不是依赖内核的 autosleep 机制。

Wakelock 接口通过以下路径暴露：

- `/sys/power/wake_lock`——写入 wakelock 名称以获取锁
- `/sys/power/wake_unlock`——写入 wakelock 名称以释放锁

用户空间的 PowerManager 服务（在 system_server 中）利用这些接口来实现 Android 的"机会性休眠"模型，即系统会积极地尝试进入休眠状态，除非有东西持有 wakelock。

### 5.3.7 低内存杀手守护进程（lmkd）

内核中的低内存杀手（`CONFIG_ANDROID_LOW_MEMORY_KILLER`）已从现代 Android 内核中移除。它被一个用户空间守护进程 `lmkd` 所取代，该守护进程在内存压力下能够做出更智能的进程终止决策。

#### 架构

```mermaid
graph TB
    subgraph "Kernel"
        PSI_K["PSI Monitor<br/>/proc/pressure/memory"]
        MEMINFO["/proc/meminfo"]
        VMSTAT["/proc/vmstat"]
        ZONEINFO["/proc/zoneinfo"]
        CGROUPS["cgroups<br/>memory.pressure"]
        VICTIM["Target process<br/>(victim)"]
    end

    subgraph "lmkd Daemon"
        PSI_M["PSI Event Monitor"]
        POLL["epoll Loop"]
        MEM_CALC["Memory Pressure<br/>Calculator"]
        KILL["Process Killer<br/>(reaper threads)"]
        STATS["Statistics<br/>(statslog)"]
        WATCH["Watchdog"]
    end

    subgraph "ActivityManager<br/>(system_server)"
        OOM_ADJ["OOM Adj Scores<br/>(process priority)"]
        PROC_LIST["Process List"]
    end

    PSI_K -->|"PSI events"| PSI_M
    MEMINFO -->|"memory stats"| MEM_CALC
    VMSTAT -->|"paging stats"| MEM_CALC
    ZONEINFO -->|"zone stats"| MEM_CALC
    OOM_ADJ -->|"socket"| POLL
    PSI_M --> POLL
    POLL --> MEM_CALC
    MEM_CALC -->|"kill decision"| KILL
    KILL -->|"pidfd_send_signal() / cgroup.kill"| VICTIM
    KILL --> STATS

    style PSI_K fill:#c8e6c9
    style PSI_M fill:#e1f5fe
    style MEM_CALC fill:#fff9c4
```

#### 基于 PSI 的触发

lmkd 使用内核的压力停滞信息（Pressure Stall Information, PSI）接口来检测内存压力。PSI 是 Google 与内核社区密切合作开发的，现已成为一项标准的内核特性。

lmkd 中的 PSI 监控配置：

```c
#define DEFAULT_PSI_WINDOW_SIZE_MS 1000
#define PSI_POLL_PERIOD_SHORT_MS 10
#define PSI_POLL_PERIOD_LONG_MS 100
```

**来源**：`system/memory/lmkd/lmkd.cpp`，第 122–126 行

PSI 接口通过 libpsi 库进行初始化：

```c
// system/memory/lmkd/libpsi/psi.cpp
int init_psi_monitor(enum psi_stall_type stall_type,
                     int threshold_us,
                     int window_us,
                     enum psi_resource resource) {
    fd = TEMP_FAILURE_RETRY(open(psi_resource_file[resource],
                                 O_WRONLY | O_CLOEXEC));
```

**来源**：`system/memory/lmkd/libpsi/psi.cpp`

#### OOM 调节分值

lmkd 从 system_server 中的 ActivityManager 接收进程优先级信息。每个进程被分配一个反映其重要性的 OOM 调节分值（OOM adjustment score）：

```c
#define SYSTEM_ADJ (-900)        // System processes (never kill)
#define PERCEPTIBLE_APP_ADJ 200  // Perceptible but not foreground
#define PREVIOUS_APP_ADJ 700     // Previous foreground app
```

**来源**：`system/memory/lmkd/lmkd.cpp`，第 84–85、103 行

当检测到内存压力时，lmkd 从最高 OOM 调节分值（最不重要）的进程开始终止，并逐步向下推进，直到释放出足够的内存。

#### 关键源码文件

```
system/memory/lmkd/
    lmkd.cpp            # Main daemon logic (2000+ lines)
    lmkd.rc             # init.rc service definition
    reaper.cpp           # Process kill execution (using pidfd)
    reaper.h
    watchdog.cpp         # Watchdog timer for lmkd hangs
    watchdog.h
    statslog.cpp         # Statistics reporting
    statslog.h
    libpsi/
        psi.cpp          # PSI monitor interface
        include/
            psi/psi.h    # PSI header
    liblmkd_utils.cpp   # Utility functions
```

**来源**：`system/memory/lmkd/`

### 5.3.8 dm-verity 与验证启动（Verified Boot）

dm-verity 是一个设备映射器（device-mapper）目标，提供对块设备的透明完整性检查。Android 使用它在启动期间验证系统分区的完整性：

```
CONFIG_DM_VERITY=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 60 行

dm-verity 通过维护整个分区的哈希树（Merkle 树）来工作。每次读取时，驱动会计算数据块的哈希值，并与哈希树进行比对验证。如果验证失败，读取操作会返回 I/O 错误。

#### dm-verity 的 Merkle 树如何工作

```mermaid
graph TB
    subgraph "Partition Data"
        B0["Block 0<br/>4 KB"]
        B1["Block 1<br/>4 KB"]
        B2["Block 2<br/>4 KB"]
        B3["Block 3<br/>4 KB"]
        BN["Block N<br/>4 KB"]
    end

    subgraph "Hash Tree (Merkle Tree)"
        H0["hash(Block 0)"]
        H1["hash(Block 1)"]
        H2["hash(Block 2)"]
        H3["hash(Block 3)"]
        HN["hash(Block N)"]

        P0["hash(H0 || H1)"]
        P1["hash(H2 || H3)"]
        PN["hash(... || HN)"]

        ROOT["Root Hash<br/>(signed by OEM key)"]
    end

    B0 --> H0
    B1 --> H1
    B2 --> H2
    B3 --> H3
    BN --> HN

    H0 --> P0
    H1 --> P0
    H2 --> P1
    H3 --> P1
    HN --> PN

    P0 --> ROOT
    P1 --> ROOT
    PN --> ROOT

    style ROOT fill:#ffcdd2
```

根哈希由设备 OEM 的密钥签名，并在内核加载之前由引导加载程序（bootloader）进行验证。这构建了一条从引导加载程序到系统分区上每个单独数据块的、不可打破的信任链。

dm-verity 可以在几种模式下运行：

- **强制模式（Enforcing，默认）**：验证失败时返回 I/O 错误。设备可能重启进入恢复模式。
- **日志模式（Logging）**：验证失败会被记录，但读取操作成功。在开发期间使用。
- **EIO 模式**：验证失败时返回 `EIO` 错误，但继续运行。

Android 中的验证启动链结合了多个内核子系统：

```mermaid
graph LR
    BL["Bootloader<br/>(verifies boot.img)"]
    KERNEL["Kernel<br/>(dm-verity for partitions)"]
    FBE["File-Based Encryption<br/>(dm-default-key)"]
    VERITY["fs-verity<br/>(per-file integrity)"]
    APK["APK Signature<br/>(framework-level)"]

    BL -->|"verified boot"| KERNEL
    KERNEL -->|"partition integrity"| FBE
    FBE -->|"data confidentiality"| VERITY
    VERITY -->|"file integrity"| APK
```

完整验证启动链的相关配置选项：

```
CONFIG_DM_DEFAULT_KEY=y          # Default key for dm-crypt
CONFIG_DM_SNAPSHOT=y             # Snapshot support for OTA
CONFIG_FS_ENCRYPTION=y           # File-based encryption
CONFIG_FS_ENCRYPTION_INLINE_CRYPT=y  # Hardware inline crypto
CONFIG_FS_VERITY=y               # Per-file integrity (fs-verity)
CONFIG_BLK_INLINE_ENCRYPTION=y   # Block-level inline encryption
```

#### 基于文件的加密（File-Based Encryption, FBE）

Android 使用基于文件的加密，而非全盘加密。这使得不同文件可以使用不同的密钥进行加密，从而支持 Direct Boot 等特性（允许设备在用户解锁之前显示锁屏界面并接听电话）。

在模拟器的 fstab 中可以看到加密配置：

```
/dev/block/vdc  /data  ext4  ...  fileencryption=aes-256-xts:aes-256-cts,...
```

**来源**：`device/generic/goldfish/board/fstab/arm`

这里指定了：

- `aes-256-xts` 用于文件内容加密（提供机密性）
- `aes-256-cts` 用于文件名加密（防止元数据泄露）

#### fs-verity：按文件完整性校验

dm-verity 保护整个分区，而 fs-verity（`CONFIG_FS_VERITY=y`）则提供按文件的完整性验证。它用于：

- 在安装后验证 APK 文件（补充 APK 签名）
- 保护可写分区上的系统文件
- 确保下载内容的完整性

fs-verity 采用与 dm-verity 相同的 Merkle 树概念，但将其应用于单个文件。一旦文件启用了 fs-verity，对其内容的任何修改都会在下一次读取时被检测为哈希不匹配。

### 5.3.9 eBPF 集成

Android 广泛使用 eBPF（扩展伯克利包过滤器，extended Berkeley Packet Filter）进行网络、监控和安全：

```
CONFIG_BPF_JIT=y
CONFIG_BPF_SYSCALL=y
CONFIG_CGROUP_BPF=y
CONFIG_NETFILTER_XT_MATCH_BPF=y
CONFIG_NET_ACT_BPF=y
CONFIG_NET_CLS_BPF=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`

6.12 内核的配置还额外要求：

```
CONFIG_BPF_JIT_ALWAYS_ON=y
```

eBPF 程序在启动期间从 `/system/etc/bpf/` 加载，并用于：

- 按 UID 的网络流量统计
- 网络防火墙规则
- CPU 频率跟踪
- 跟踪与分析

#### Android 上的 eBPF 架构

```mermaid
graph TB
    subgraph "Userspace"
        LOADER["BPF Loader<br/>(bpfloader service)"]
        PROG_DIR["/system/etc/bpf/<br/>BPF ELF programs"]
        NETD["netd<br/>(network daemon)"]
        TETHERING["Tethering Service"]
        TRAFFIC["Traffic Controller"]
    end

    subgraph "Kernel"
        VERIFIER["BPF Verifier"]
        JIT["BPF JIT Compiler"]
        MAPS["BPF Maps<br/>(per-UID counters,<br/>policy tables)"]
        HOOKS["BPF Hook Points"]

        subgraph "Hook Locations"
            CGH["cgroup/skb<br/>(per-app network)"]
            XDP["XDP<br/>(packet processing)"]
            TPH["tracepoint<br/>(kernel events)"]
            SCH["sched_cls<br/>(traffic control)"]
        end
    end

    PROG_DIR -->|"loaded at boot"| LOADER
    LOADER -->|"bpf() syscall"| VERIFIER
    VERIFIER -->|"verified safe"| JIT
    JIT --> HOOKS
    HOOKS --> CGH
    HOOKS --> XDP
    HOOKS --> TPH
    HOOKS --> SCH
    NETD --> MAPS
    TRAFFIC --> MAPS
    TETHERING --> MAPS

    style VERIFIER fill:#fff9c4
    style JIT fill:#c8e6c9
```

BPF 加载器（`bpfloader`）是启动过程中最早启动的服务之一。它将所有 `.o`（BPF ELF）文件从 `/system/etc/bpf/` 加载到内存，并将它们固定（pin）到 `/sys/fs/bpf/` 下的 BPF 文件系统中。之后，像 `netd` 和 tethering 服务等其他服务会附加到这些固定的程序上。

Android 上关键的 eBPF 使用场景：

1. **按 UID 的流量统计**：附加到 cgroup socket 钩子的 BPF 程序按 UID 统计收发的字节数，从而支持"设置"应用的数据用量显示以及按应用的数据限制。

2. **网络防火墙**：BPF 程序实现了用于按应用网络访问控制的 iptables 替代方案，既提供更好的性能，也提供更精细的控制。

3. **网络共享卸载（Tethering offload）**：BPF 程序处理 USB/WiFi 网络共享的数据包转发，将数据包处理从用户空间（慢速）移至内核 BPF（快速）。

4. **CPU 频率跟踪**：附加到调度器跟踪点（tracepoint）的 BPF 程序跟踪每个 UID 在每个 CPU 频率上所花费的时间，从而实现对电池用量的精确归因。

### 5.3.10 SELinux 强制执行

SELinux（安全增强 Linux，Security-Enhanced Linux）在 Android 上是强制要求的，并在内核层面进行配置：

```
CONFIG_SECURITY=y
CONFIG_SECURITY_NETWORK=y
CONFIG_SECURITY_SELINUX=y
CONFIG_DEFAULT_SECURITY_SELINUX=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 224–226、57 行

在生产设备上，Android 以强制执行（enforcing）模式运行 SELinux。每个进程、文件、套接字和内核对象都被分配了一个安全标签，而 SELinux 策略（由 AOSP 树中的 `.te` 文件编译而成）则定义了被标记对象之间允许执行哪些操作。

内核的 SELinux 子系统：

- 标记所有内核对象（索引节点、套接字、进程、IPC 对象）
- 通过 Linux 安全模块（LSM）钩子拦截与安全相关的系统调用
- 根据加载的策略检查每个操作
- 拒绝未被明确允许的操作
- 将拒绝的操作记录到审计子系统（`CONFIG_AUDIT=y`）

SELinux 是将应用限制在其沙箱内、防止权限提升以及限制受损系统服务影响的主要机制。

### 5.3.11 Seccomp 过滤器

除了 SELinux，Android 还使用 seccomp-BPF 过滤器来限制每个进程可用的系统调用：

```
CONFIG_SECCOMP=y
CONFIG_SECCOMP_FILTER=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 222–223 行

Seccomp 过滤器使用 BPF 程序（注意并非 eBPF，而是经典 BPF）来检查每个系统调用及其参数。如果某个系统调用不在允许列表中，进程将被 SIGSIG 信号杀死。这提供了纵深防御：即使攻击者逃逸了 SELinux 沙箱，他们仍然无法调用危险的系统调用。

Android 的 seccomp 策略是按架构定义的，并由 Zygote 进程在 fork 出应用进程之前应用。

### 5.3.12 Cgroups 与资源控制

Android 广泛使用 Linux cgroups（控制组，control groups）进行资源管理：

```
CONFIG_CGROUPS=y
CONFIG_CGROUP_BPF=y
CONFIG_CGROUP_CPUACCT=y
CONFIG_CGROUP_FREEZER=y
CONFIG_CGROUP_SCHED=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 34–38 行

这些 cgroup 服务于特定的 Android 目的：

| Cgroup 子系统 | 配置选项 | Android 用法 |
|-----------------|--------|---------------|
| cpuacct | `CONFIG_CGROUP_CPUACCT` | 按 UID 的 CPU 时间统计 |
| freezer | `CONFIG_CGROUP_FREEZER` | 冻结缓存/后台应用 |
| cpu (sched) | `CONFIG_CGROUP_SCHED` | 为应用组设置 CPU 调度优先级 |
| bpf | `CONFIG_CGROUP_BPF` | 基于 BPF 的按应用网络控制 |

Android 上的 cgroup 层级由 `init` 和 `system_server` 进程管理。模拟器的 init 脚本展示了顶层的 cgroup 设置：

```
on init
    mkdir /dev/cpuctl/foreground
    mkdir /dev/cpuctl/background
    mkdir /dev/cpuctl/top-app
    mkdir /dev/cpuctl/rt
```

**来源**：`device/generic/goldfish/init/init.ranchu.rc`，第 49–52 行

这些 cgroup 目录对应 Android 的进程调度组：

- **top-app**：当前对用户可见的前台应用
- **foreground**：用户可感知的进程（例如音乐播放器）
- **background**：在后台运行的进程
- **rt**：实时优先级进程（音频、传感器处理）

---
## 5.4 设备树（Device Tree）与板级支持

### 5.4.1 设备树基础

设备树是一种描述系统硬件拓扑结构的数据结构。在 ARM 和 RISC-V 平台上，引导加载程序（bootloader）会将设备树二进制对象（Device Tree Blob，DTB）传递给内核，内核利用它来发现并配置硬件设备。

之所以需要设备树，是因为与 x86 系统（使用 ACPI 进行硬件发现）不同，ARM 和 RISC-V 系统并没有一个标准机制供内核探测硬件。设备树填补了这一空白。

Android 基础配置强制要求至少存在一种硬件描述机制：

```xml
<!-- CONFIG_ACPI || CONFIG_OF -->
<group>
    <conditions>
        <config>
            <key>CONFIG_ACPI</key>
            <value type="bool">n</value>
        </config>
    </conditions>
    <config>
        <key>CONFIG_OF</key>
        <value type="bool">y</value>
    </config>
</group>
```

**来源**：`kernel/configs/b/android-6.12/android-base-conditional.xml`，第 148-172 行

这一条件性要求意味着：如果禁用了 ACPI，就必须启用设备树（`CONFIG_OF`），反之亦然。ARM 设备使用 OF（开放固件 / 设备树）；x86 设备通常使用 ACPI。

### 5.4.2 DTS、DTB 与 DTBO

设备树数据会经过多种格式的流转：

```mermaid
graph LR
    DTS[".dts<br/>Device Tree Source<br/>(human-readable)"]
    DTSI[".dtsi<br/>Include files<br/>(shared definitions)"]
    DTC["dtc<br/>(DT Compiler)"]
    DTB[".dtb<br/>Device Tree Blob<br/>(binary, for kernel)"]
    DTBO[".dtbo<br/>DT Overlay Blob<br/>(binary overlay)"]

    DTSI -->|"#include"| DTS
    DTS -->|"compile"| DTC
    DTC -->|"output"| DTB
    DTC -->|"output"| DTBO

    subgraph "Boot Process"
        BL["Bootloader"]
        MERGED["Merged DTB"]
        KERNEL["Linux Kernel"]

        BL -->|"base DTB + overlays"| MERGED
        MERGED -->|"passed at boot"| KERNEL
    end

    DTB --> BL
    DTBO --> BL
```

- **DTS**（Device Tree Source，设备树源文件）：人类可读的文本文件，用于描述硬件。它们采用树形结构，节点代表设备，属性描述其配置。
- **DTSI**（Device Tree Source Include，设备树源文件包含）：供多个 DTS 文件共用的共享定义。通常，SoC 的定义放在 DTSI 中，各板级的 DTS 将其包含后，再添加特定于板卡的节点。
- **DTB**（Device Tree Blob，设备树二进制对象）：DTS 文件编译后的二进制形式。这是内核实际解析的对象。
- **DTBO**（Device Tree Blob Overlay，设备树二进制叠加层）：编译后的叠加层，可以应用到基础 DTB 之上。利用叠加层，就能在不修改基础 SoC DTB 的前提下进行板级定制。

### 5.4.3 设备树叠加层（DTBO）

Android 大量使用设备树叠加层，将 SoC 层与板级的硬件描述分开：

```mermaid
graph TB
    subgraph "SoC Vendor"
        BASE_DTB["Base DTB<br/>(SoC definition)<br/>CPU, memory controller,<br/>interrupt controller,<br/>bus topology"]
    end

    subgraph "Device OEM"
        OV1["DTBO: Display Panel<br/>resolution, timing,<br/>backlight GPIO"]
        OV2["DTBO: Camera Sensor<br/>I2C address, lanes,<br/>clock configuration"]
        OV3["DTBO: Audio Codec<br/>I2S configuration,<br/>amplifier GPIOs"]
        OV4["DTBO: Touch Controller<br/>interrupt GPIO,<br/>I2C address"]
    end

    subgraph "Bootloader"
        MERGE["Overlay Application<br/>(libufdt)"]
        FINAL["Final Merged DTB"]
    end

    BASE_DTB --> MERGE
    OV1 --> MERGE
    OV2 --> MERGE
    OV3 --> MERGE
    OV4 --> MERGE
    MERGE --> FINAL
    FINAL -->|"Passed to kernel<br/>at boot"| KERNEL["Linux Kernel"]
```

DTBO 分区是一种标准的 Android 分区，其中包含一个或多个叠加层。启动期间，引导加载程序会读取基础 DTB（通常编译进内核映像，或存放在独立分区），从 DTBO 分区读取叠加层，使用 libufdt 库进行合并，再将合并后的结果传递给内核。

### 5.4.4 模拟器（Goldfish）设备树

Android 模拟器使用设备树来描述其虚拟硬件。Goldfish 虚拟设备包含一个预编译的 DTB：

**来源**：`kernel/prebuilts/common-modules/virtual-device/6.6/arm64/fvp-base-revc.dtb`

`device/generic/goldfish/` 中的模拟器板卡配置明确指出，启动镜像中不包含 DTB：

```makefile
BOARD_INCLUDE_DTB_IN_BOOTIMG := false
```

**来源**：`device/generic/goldfish/board/BoardConfigCommon.mk`，第 76 行

相反，模拟器的 QEMU 宿主机通过以下组合来提供设备信息：

1. QEMU 传递给虚拟机的设备树
2. 用于准虚拟化设备（paravirtualized devices）的 virtio 设备发现
3. 针对 goldfish 特定虚拟硬件的平台设备注册

模拟器的 goldfish 虚拟平台包含以下特定于设备的 kernel 模块：

```
goldfish_address_space.ko  # Virtual address space for host communication
goldfish_battery.ko        # Virtual battery with host-controlled state
goldfish_pipe.ko           # High-bandwidth host-guest communication pipe
goldfish_sync.ko           # Synchronization primitives for GPU emulation
```

**来源**：`prebuilts/qemu-kernel/arm64/6.12/goldfish_modules/`

### 5.4.5 虚拟设备模块

除了 goldfish 特有的模块，模拟器还会加载大量的 GKI（通用内核映像）模块和虚拟设备模块。针对 kernel 6.6 arm64 的虚拟设备通用模块包含 54 个模块：

```
kernel/prebuilts/common-modules/virtual-device/6.6/arm64/
    virtio_dma_buf.ko       # DMA buffer sharing via virtio
    virtio_mmio.ko          # Memory-mapped virtio transport
    virtio-rng.ko           # Virtual random number generator
    virtio_net.ko           # Virtual network adapter
    virtio_input.ko         # Virtual input devices
    virtio_snd.ko           # Virtual sound device
    virtio-gpu.ko           # Virtual GPU (3D acceleration)
    virtio-media.ko         # Virtual media device
    cfg80211.ko             # Wireless configuration
    mac80211.ko             # IEEE 802.11 wireless stack
    mac80211_hwsim.ko       # Simulated wireless hardware
    system_heap.ko          # DMA-BUF system heap
    ...
```

**来源**：`kernel/prebuilts/common-modules/virtual-device/6.6/arm64/`

### 5.4.6 设备树语法参考

下面是一个简化的 goldfish 风格设备树示例：

```dts
/dts-v1/;

/ {
    compatible = "android,goldfish";
    #address-cells = <2>;
    #size-cells = <2>;

    chosen {
        bootargs = "8250.nr_uarts=1";
    };

    memory@80000000 {
        device_type = "memory";
        reg = <0x0 0x80000000 0x0 0x80000000>;  /* 2 GB */
    };

    cpus {
        #address-cells = <1>;
        #size-cells = <0>;

        cpu@0 {
            device_type = "cpu";
            compatible = "arm,armv8";
            reg = <0x0>;
            enable-method = "psci";
        };
    };

    virtio_mmio@a003c00 {
        compatible = "virtio,mmio";
        reg = <0x0 0xa003c00 0x0 0x200>;
        interrupts = <0 43 4>;
        /* Block device for /data partition */
    };

    /* Additional virtio devices for network, GPU, etc. */
};
```

关键元素：

- `compatible` 字符串标识出应与各设备绑定的驱动程序
- `reg` 属性指定内存映射 I/O 的地址与大小
- `interrupts` 指定中断号与类型
- `chosen` 节点用于传递内核命令行参数

### 5.4.7 设备树与驱动绑定

内核利用 `compatible` 属性将设备树节点与驱动程序进行匹配。当内核遇到某个设备树节点时，会遍历所有已注册的平台驱动（platform driver），寻找 `of_match_table` 中包含匹配 `compatible` 字符串的驱动。

```mermaid
sequenceDiagram
    participant BL as Bootloader
    participant K as Kernel
    participant OF as OF Subsystem (Device Tree Parser)
    participant BUS as Platform Bus
    participant DRV as Platform Driver

    BL->>K: Pass DTB address at boot
    K->>OF: Parse DTB into device nodes
    OF->>OF: Build device tree in memory
    OF->>BUS: Register platform devices<br/>from device tree nodes
    BUS->>BUS: For each device node
    BUS->>DRV: Match compatible string<br/>against driver of_match_table
    DRV->>DRV: probe() function called
    Note over DRV: Driver initializes hardware<br/>using DT properties<br/>(reg, interrupts, clocks, etc.)
```

例如，virtio MMIO 传输驱动会匹配 `"virtio,mmio"` 这一 compatible 字符串。当设备树中包含 `virtio_mmio` 节点时，内核会自动加载并探测 virtio MMIO 驱动，后者再通过 virtio 设备协商协议，发现各个具体的 virtio 设备（网络、块设备、GPU 等）。

### 5.4.8 设备树属性参考

Android 设备树中常见的设备树属性：

| 属性 | 类型 | 示例 | 作用 |
|----------|------|---------|---------|
| `compatible` | 字符串列表 | `"arm,armv8"` | 驱动匹配 |
| `reg` | 地址、大小对 | `<0x0 0xa003c00 0x0 0x200>` | MMIO 寄存器 |
| `interrupts` | 中断标识符 | `<0 43 4>` | IRQ 配置 |
| `clocks` | phandle + 时钟 ID | `<&cru CLK_UART0>` | 时钟源 |
| `clock-names` | 字符串列表 | `"uartclk", "apb_pclk"` | 命名时钟引用 |
| `status` | 字符串 | `"okay"` 或 `"disabled"` | 启用/禁用节点 |
| `#address-cells` | u32 | `<2>` | 子节点中的地址宽度 |
| `#size-cells` | u32 | `<2>` | 子节点中的大小宽度 |
| `pinctrl-0` | phandle 列表 | `<&uart0_pins>` | 引脚配置 |
| `dma-ranges` | 范围 | `<0x0 0x0 ...>` | DMA 地址转换 |

### 5.4.9 DTBO 分区格式

DTBO 分区采用 Android 定义的特定二进制格式：

```mermaid
graph TB
    subgraph "DTBO Partition Layout"
        HDR["Header<br/>magic: 0xd7b7ab1e<br/>total_size, header_size<br/>dt_entry_count"]
        E1["Entry 1<br/>dt_size, dt_offset<br/>id, rev, custom[4]"]
        E2["Entry 2<br/>dt_size, dt_offset<br/>id, rev, custom[4]"]
        EN["Entry N<br/>..."]
        D1["DTBO Blob 1"]
        D2["DTBO Blob 2"]
        DN["DTBO Blob N"]
    end

    HDR --> E1
    E1 --> E2
    E2 --> EN
    E1 -.->|"dt_offset"| D1
    E2 -.->|"dt_offset"| D2
    EN -.->|"dt_offset"| DN
```

引导加载程序根据入口元数据中存储的硬件标识符（板卡 ID、版本等）选择要应用的叠加层。这样，单个 DTBO 分区就可以同时包含多种硬件变体的叠加层。

### 5.4.10 测试设备树修改

Android 提供了多种验证设备树修改的方法：

1. **dtc（Device Tree Compiler，设备树编译器）**：编译和反编译 DTS 文件，用于语法验证：
   ```bash
   # Compile DTS to DTB
   dtc -I dts -O dtb -o board.dtb board.dts

   # Decompile DTB to DTS (for inspection)
   dtc -I dtb -O dts -o decompiled.dts board.dtb
   ```

2. **fdtdump**：以人类可读的格式转储 DTB：
   ```bash
   fdtdump board.dtb
   ```

3. **运行设备上的 `/proc/device-tree`**：内核将解析后的设备树暴露为文件系统层次结构：
   ```bash
   adb shell ls /proc/device-tree/
   adb shell cat /proc/device-tree/compatible
   ```

4. **VTS 测试**：供应商测试套件（VTS）中包含的测试会验证设备树属性是否与框架兼容性矩阵匹配。
## 5.5 内核配置

### 5.5.1 配置架构

Android 的内核配置管理是一个建立在 Linux 标准 Kconfig 基础设施之上的分层系统。Android 并不维护单一的“defconfig”文件，而是使用一组**配置片段（configuration fragments）**，将它们组合起来生成最终的内核配置。

```mermaid
graph TB
    subgraph "Configuration Layers"
        ARCH_DEF["Architecture defconfig<br/>arch/arm64/configs/gki_defconfig"]
        BASE["android-base.config<br/>(mandatory requirements)"]
        COND["android-base-conditional.xml<br/>(architecture-specific requirements)"]
        REC["android-recommended.config<br/>(optional enhancements)"]
        NONDEBUG["non_debuggable.config<br/>(production builds only)"]
        VENDOR["Vendor fragments<br/>(SoC-specific configs)"]
        BOARD["Board fragments<br/>(device-specific configs)"]
    end

    subgraph "Merge Process"
        MERGE["scripts/kconfig/merge_config.sh"]
        DOTCONFIG[".config<br/>(final kernel config)"]
    end

    ARCH_DEF --> MERGE
    BASE --> MERGE
    COND --> MERGE
    REC --> MERGE
    NONDEBUG --> MERGE
    VENDOR --> MERGE
    BOARD --> MERGE
    MERGE --> DOTCONFIG

    style BASE fill:#ffcdd2
    style COND fill:#ffcdd2
    style REC fill:#fff9c4
    style VENDOR fill:#e1f5fe
    style BOARD fill:#e1f5fe
```

### 5.5.2 kernel/configs 仓库

内核配置片段存储在 `kernel/configs/` 中，结构如下：

```
kernel/configs/
    README.md                    # Comprehensive documentation
    kernel-lifetimes.xml         # Branch lifecycle and EOL dates
    approved-ogki-builds.xml     # Approved OEM GKI builds
    Android.bp                   # Build rules
    build/
        Android.bp
        kernel_config.go         # Soong config processing
    tools/
        Android.bp
        bump.py                  # Version bump utility
        check_fragments.sh       # Fragment validation
        kconfig_xml_fixup.py     # XML fixup utility
    xsd/
        approvedBuild/           # XML schema definitions
    b/                           # Android 16 release fragments
        android-6.12/
            Android.bp
            android-base.config
            android-base-conditional.xml
            android-tv-base.config
            android-tv-base-conditional.xml
    c/                           # next release letter, kernel 6.18 fragments
        android-6.18/
    d/                           # Android 17 release fragments, kernel 6.18
        android-6.18/
            Android.bp
            android-base.config
            android-base-conditional.xml
            android-tv-base.config
            android-tv-base-conditional.xml
    v/                           # Android 15 (Vanilla Ice Cream)
        android-6.1/
        android-6.6/
    u/                           # Android 14 (Upside Down Cake)
        android-5.15/
        android-6.1/
    t/                           # Android 13 (Tiramisu)
        android-5.10/
        android-5.15/
    s/                           # Android 12 (Snow Cone)
        android-4.19/
        android-5.4/
        android-5.10/
```

**来源**：`kernel/configs/`

目录命名遵循连续的发布字母，大致对应 Android 甜点代号的第一个字母：`v` 代表 Vanilla Ice Cream（Android 15），`b` 代表 Baklava（Android 16），而为 Android 17 引入的内核 6.18 片段则使用 `c` 和 `d` 目录。Android 17 新增了 `c/android-6.18` 和 `d/android-6.18` 目录（参见第 5.8 节）。同时，最早跟踪的 `r/` 目录（Android 11 的片段）在本周期中被移除，因此树中不再包含 Android 12 之前的配置集。

### 5.5.3 基础配置片段

`android-base.config` 文件包含 Android 正常运行所**必须**的所有内核配置选项。这些选项会作为 VTS（供应商测试套件，Vendor Test Suite）的一部分进行测试，并在启动时通过 VINTF（供应商接口兼容性矩阵，Vendor Interface）进行验证。

查看 Android 16 / 内核 6.12 的基础配置（`kernel/configs/b/android-6.12/android-base.config`），共 261 行，结构如下：

**显式禁用的选项**（第 1-15 行）：
```
# CONFIG_ANDROID_LOW_MEMORY_KILLER is not set
# CONFIG_ANDROID_PARANOID_NETWORK is not set
# CONFIG_BPFILTER is not set
# CONFIG_DEVMEM is not set
# CONFIG_FHANDLE is not set
# CONFIG_FW_CACHE is not set
# CONFIG_IP6_NF_NAT is not set
# CONFIG_MODULE_FORCE_UNLOAD is not set
# CONFIG_NFSD is not set
# CONFIG_NFS_FS is not set
# CONFIG_PM_AUTOSLEEP is not set
# CONFIG_RT_GROUP_SCHED is not set
# CONFIG_SYSVIPC is not set
# CONFIG_USELIB is not set
```

值得注意的禁用项：

- `CONFIG_DEVMEM` -- 出于安全考虑禁用 `/dev/mem`（阻止原始物理内存访问）
- `CONFIG_MODULE_FORCE_UNLOAD` -- 阻止强制卸载模块（稳定性）
- `CONFIG_SYSVIPC` -- SysV IPC 在 Android 上未被使用（已被 Binder 取代）
- `CONFIG_USELIB` -- 出于安全考虑禁用旧版系统调用

**核心 Android 依赖项**（第 16-261 行）：

- IPC（进程间通信）：`CONFIG_ANDROID_BINDER_IPC`、`CONFIG_ANDROID_BINDERFS`
- 内存：`CONFIG_ASHMEM`、`CONFIG_SHMEM`
- 文件系统：`CONFIG_FUSE_FS`、`CONFIG_FS_ENCRYPTION`、`CONFIG_FS_VERITY`
- 安全：`CONFIG_SECURITY_SELINUX`、`CONFIG_SECCOMP`、`CONFIG_SECCOMP_FILTER`、`CONFIG_STACKPROTECTOR_STRONG`
- 电源：`CONFIG_PM_WAKELOCKS`、`CONFIG_SUSPEND`
- 网络：广泛配置 netfilter/iptables（80 多个选项）
- 监控：`CONFIG_PSI`、`CONFIG_UID_SYS_STATS`、`CONFIG_TRACE_GPU_MEM`
- 构建工具链：`CONFIG_CC_IS_CLANG`、`CONFIG_AS_IS_LLVM`、`CONFIG_LD_IS_LLD`

### 5.5.4 条件配置

`android-base-conditional.xml` 文件表达了依赖于目标体系结构或其他内核配置值的配置需求。对于 Android 16 / 内核 6.12：

**最低 LTS 版本：**
```xml
<kernel minlts="6.12.0" />
```

**体系结构特定需求：**

对于 ARM64：
```xml
<group>
    <conditions>
        <config>
            <key>CONFIG_ARM64</key>
            <value type="bool">y</value>
        </config>
    </conditions>
    <config><key>CONFIG_ARM64_PAN</key><value type="bool">y</value></config>
    <config><key>CONFIG_CFI_CLANG</key><value type="bool">y</value></config>
    <config><key>CONFIG_SHADOW_CALL_STACK</key><value type="bool">y</value></config>
    <config><key>CONFIG_RANDOMIZE_BASE</key><value type="bool">y</value></config>
    <config><key>CONFIG_KFENCE</key><value type="bool">y</value></config>
    <config><key>CONFIG_USERFAULTFD</key><value type="bool">y</value></config>
</group>
```

**来源**：`kernel/configs/b/android-6.12/android-base-conditional.xml`，第 27-90 行

这些 ARM64 特定需求包含重要的安全特性：

- **CFI_CLANG** -- 控制流完整性，防止控制流劫持攻击
- **SHADOW_CALL_STACK** -- 使用单独的栈保存返回地址，防止 ROP 攻击
- **ARM64_PAN** -- 特权访问禁止，防止内核意外访问用户空间内存
- **RANDOMIZE_BASE** -- KASLR（内核地址空间布局随机化），随机化内核地址空间布局
- **KFENCE** -- 内核电围栏，低开销的内存错误检测器

对于 x86：
```xml
<group>
    <conditions>
        <config>
            <key>CONFIG_X86</key>
            <value type="bool">y</value>
        </config>
    </conditions>
    <config><key>CONFIG_MITIGATION_PAGE_TABLE_ISOLATION</key><value type="bool">y</value></config>
    <config><key>CONFIG_MITIGATION_RETPOLINE</key><value type="bool">y</value></config>
    <config><key>CONFIG_RANDOMIZE_BASE</key><value type="bool">y</value></config>
</group>
```

x86 特定的安全需求包含针对熔断（Meltdown，PTI）和幽灵（Spectre，Retpoline）漏洞的缓解措施。

### 5.5.5 不同内核版本间的配置差异

比较 Android 15（v）基于内核 6.6 的配置与 Android 16（b）基于内核 6.12 的配置，可以发现 Android 内核需求的演进：

| 配置选项 | 6.6（Android 15） | 6.12（Android 16） | 说明 |
|--------------|-------------------|---------------------|-------|
| `CONFIG_BPF_JIT_ALWAYS_ON` | 未包含 | `y` | 为安全强制启用 JIT 编译 |
| `CONFIG_SCHED_DEBUG` | `y` | 未包含 | 从强制列表中移除 |
| `CONFIG_HID_WACOM` | `y` | 未包含 | 移至可选 |
| `CONFIG_IP_NF_MATCH_RPFILTER` | 未包含 | `y` | 添加反向路径过滤 |

### 5.5.6 kernel-lifetimes.xml

`kernel-lifetimes.xml` 文件跟踪每个 Android 内核分支的支持生命周期。它是以下信息的权威来源：

1. **分支名称和版本** -- Android 版本与内核版本的对应关系
2. **发布与终止支持日期** -- 每个分支的首次可用时间和支持结束时间
3. **LTS 发布跟踪** -- 各个 GKI 发布及其各自的发布和终止支持日期

```xml
<branch name="android15-6.6"
        min_android_release="15"
        version="6.6"
        launch="2023-10-29"
        eol="2028-07-01">
    <lts-versions>
        <release version="6.6.30" launch="2024-07-12" eol="2025-11-01"/>
        <release version="6.6.46" launch="2024-09-16" eol="2025-11-01"/>
        <!-- ... more releases ... -->
        <release version="6.6.98" launch="2025-08-11" eol="2027-01-01"/>
        <release version="6.6.102" launch="2025-10-09" eol="2027-02-01"/>
        <release version="6.6.118" launch="2026-01-12" eol="2027-05-01"/>
    </lts-versions>
</branch>
```

**来源**：`kernel/configs/kernel-lifetimes.xml`，第 137-155 行

这些数据被 VTS 测试、框架兼容性矩阵检查器以及构建系统消费，用以强制要求设备搭载受支持的内核版本。

### 5.5.7 approved-ogki-builds.xml

`approved-ogki-builds.xml` 文件列出了已批准供 OEM（原始设备制造商，Original Equipment Manufacturer）使用的特定 GKI 构建。OGKI 代表 OEM GKI —— 它指代 OEM 被明确允许在其设备上搭载的 GKI 构建。

每个条目包含：

- 唯一标识该构建的 SHA-256 哈希值 (`id`)
- 链接到审批跟踪的缺陷编号 (`bug`)

```xml
<ogki-approved version="1">
    <branch name="android14-6.1">
        <build id="ac5884e09bd22ecd..." bug="352795077"/>
    </branch>
    <branch name="android15-6.6">
        <build id="9541494216af24d2..." bug="359105495"/>
        <!-- ... 80+ approved builds ... -->
    </branch>
    <branch name="android16-6.12">
        <build id="38a0ecd98b0b73ee..." bug="435129220"/>
        <!-- ... 10+ approved builds ... -->
    </branch>
</ogki-approved>
```

**来源**：`kernel/configs/approved-ogki-builds.xml`

这一审批流程确保只有经过测试和验证的内核构建才会用于量产设备。

### 5.5.8 电视专用配置

Android 电视设备拥有额外的内核配置需求。对于 Android 16 / 内核 6.12，有专用的电视配置片段：

```
kernel/configs/b/android-6.12/
    android-tv-base.config
    android-tv-base-conditional.xml
```

**来源**：`kernel/configs/b/android-6.12/android-tv-base.config`

电视基础配置与标准基础配置基本一致，这反映了 Android TV 与主线 Android 平台的趋同。主要差异涉及媒体编解码器支持以及用于 HDMI 设备的 CEC（消费类电子控制，Consumer Electronics Control）。

### 5.5.9 配置验证

Android 在多个阶段验证内核配置：

1. **构建时**：构建系统检查内核配置是否匹配 VINTF 兼容性矩阵。

2. **VTS（供应商测试套件）**：`VtsKernelConfig` 测试验证运行中的内核配置是否包含该设备启动级别所需的所有选项。

3. **启动时**：VINTF 框架将运行中的内核配置与框架兼容性矩阵进行比较，若发现不兼容，则记录警告或阻止启动。

构建规则由 `kernel/configs/build/kernel_config.go` 从配置片段生成，它将 `.config` 和 `.xml` 文件处理为兼容性矩阵格式。

**来源**：`kernel/configs/build/kernel_config.go`

脚本 `kernel/configs/tools/check_fragments.sh` 可用于验证配置片段是否格式正确且无冲突：

**来源**：`kernel/configs/tools/check_fragments.sh`

---
## 5.6 内核构建集成

### 5.6.1 两条路径：预构建与源码构建

AOSP 构建系统支持两种引入内核的方式：

```mermaid
graph TB
    subgraph "Path 1: Prebuilt Kernels (Default)"
        PB["Prebuilt kernel binary<br/>(kernel/prebuilts/6.x/arch/)"]
        PM["Prebuilt modules<br/>(kernel/prebuilts/common-modules/)"]
        QK["QEMU kernel prebuilts<br/>(prebuilts/qemu-kernel/)"]
        BI["Build system copies<br/>to output images"]
    end

    subgraph "Path 2: Build from Source"
        KS["Android Common Kernel<br/>source tree"]
        KLEAF["Kleaf (Bazel-based)<br/>kernel build system"]
        KB["Built kernel + modules"]
        INT["Integrated into<br/>AOSP build"]
    end

    PB --> BI
    PM --> BI
    QK --> BI
    KS --> KLEAF
    KLEAF --> KB
    KB --> INT

    style PB fill:#c8e6c9
    style KLEAF fill:#e1f5fe
```

#### 预构建内核（模拟器的默认方式）

对于模拟器和参考构建，AOSP 使用存放在以下位置的预构建内核：

1. **GKI 预构建件**：`kernel/prebuilts/{6.1,6.6,6.12}/{arm64,x86_64}/`
2. **虚拟设备模块**：`kernel/prebuilts/common-modules/virtual-device/{6.1,6.6,6.12}/`
3. **QEMU 专用预构建件**：`prebuilts/qemu-kernel/{arm64,x86_64}/`

模拟器板级配置会选择内核版本：

```makefile
TARGET_KERNEL_USE ?= 6.12
KERNEL_ARTIFACTS_PATH := prebuilts/qemu-kernel/arm64/$(TARGET_KERNEL_USE)
EMULATOR_KERNEL_FILE := $(KERNEL_ARTIFACTS_PATH)/kernel-$(TARGET_KERNEL_USE)-gz
```

**源码**：`device/generic/goldfish/board/kernel/arm64.mk`，第 20-21、65 行

注意 `?=` 赋值：`TARGET_KERNEL_USE` 默认为 6.12，但可以在命令行中覆盖，以便使用不同内核版本进行测试：

```bash
# Build emulator with kernel 6.6 instead of 6.12
make TARGET_KERNEL_USE=6.6 sdk_phone64_arm64
```

#### 使用 Kleaf 从源码构建

对于厂商特定内核，推荐使用的构建系统是 Kleaf —— 一个基于 Bazel 的内核构建系统。Kleaf 在第 2 章（构建系统）中已详细介绍，但它与 AOSP 构建的关键集成点包括：

1. Kleaf 独立于平台构建来编译内核
2. 输出（内核镜像 + 模块）被放置在一个暂存目录中
3. AOSP 平台构建在生成镜像时拾取内核构建产物

### 5.6.2 模拟器内核更新流程

`prebuilts/qemu-kernel/update_emu_kernels.sh` 脚本记录了更新模拟器预构建内核的过程：

```bash
#!/bin/bash
KERNEL_VERSION="6.12"

# ./update_emu_kernel.sh --bug 123 --bid 123456
```

**源码**：`prebuilts/qemu-kernel/update_emu_kernels.sh`

该脚本执行以下操作：

1. 从内部 CI 构建中获取构建 ID（`--bid`）
2. 为每种架构获取内核二进制文件和 GKI 模块
3. 获取 goldfish 特定的虚拟设备模块
4. 将它们放入 `prebuilts/qemu-kernel/` 目录树中
5. 记录缺陷编号以便跟踪

### 5.6.3 模块组织

GKI 模块分为几大类，每类通过不同的分区交付：

```mermaid
graph TB
    subgraph "Module Categories"
        direction TB

        subgraph "Ramdisk Modules (Boot-Critical)"
            RM1["virtio_dma_buf.ko"]
            RM2["virtio_mmio.ko"]
            RM3["virtio-rng.ko"]
        end

        subgraph "System Ramdisk Modules (Stage 2)"
            SM1["virtio_blk.ko"]
            SM2["virtio_console.ko"]
            SM3["virtio_pci.ko"]
            SM4["vmw_vsock_virtio_transport.ko"]
        end

        subgraph "System DLKM (system_dlkm partition)"
            SYS["~96 GKI kernel modules<br/>Networking, USB, Bluetooth,<br/>filesystems, crypto"]
        end

        subgraph "Vendor Modules (vendor partition)"
            VEN["Device-specific modules<br/>goldfish_pipe.ko,<br/>goldfish_battery.ko, etc."]
        end
    end

    subgraph "Load Order"
        BOOT["Boot (initramfs)"] --> STAGE2["Second stage init"]
        STAGE2 --> SYSTEM["System modules loaded"]
        SYSTEM --> VENDOR_LOAD["Vendor modules loaded"]
    end

    style RM1 fill:#ffcdd2
    style RM2 fill:#ffcdd2
    style RM3 fill:#ffcdd2
    style SM1 fill:#fff9c4
    style SYS fill:#c8e6c9
    style VEN fill:#e1f5fe
```

模拟器的 arm64 板级配置明确定义了这种分类：

```makefile
# Boot-critical modules loaded from vendor ramdisk
RAMDISK_KERNEL_MODULES := \
    virtio_dma_buf.ko \
    virtio_mmio.ko \
    virtio-rng.ko \

# System modules loaded during second stage
RAMDISK_SYSTEM_KERNEL_MODULES := \
    virtio_blk.ko \
    virtio_console.ko \
    virtio_pci.ko \
    virtio_pci_legacy_dev.ko \
    virtio_pci_modern_dev.ko \
    vmw_vsock_virtio_transport.ko \

# All GKI modules go to system_dlkm
BOARD_SYSTEM_KERNEL_MODULES := \
    $(wildcard $(KERNEL_MODULES_ARTIFACTS_PATH)/*.ko)

# Vendor modules (minus ramdisk ones)
BOARD_VENDOR_KERNEL_MODULES := \
    $(filter-out $(BOARD_VENDOR_RAMDISK_KERNEL_MODULES) \
                 $(EMULATOR_EXCLUDE_KERNEL_MODULES), \
                 $(wildcard $(VIRTUAL_DEVICE_KERNEL_MODULES_PATH)/*.ko))
```

**源码**：`device/generic/goldfish/board/kernel/arm64.mk`，第 27-58 行

### 5.6.4 模块屏蔽列表

部分模块包含在预构建集合中，但不应在运行时加载。模拟器维护了一份屏蔽列表：

```
blocklist vkms.ko
# When enabled, hijacks the first audio device that's expected to be backed by
# virtio-snd. See also: aosp/3391025
blocklist snd-aloop.ko
```

**源码**：`device/generic/goldfish/board/kernel/kernel_modules.blocklist`

- `vkms.ko`（虚拟内核模式设置）被屏蔽，因为模拟器使用 `virtio-gpu.ko` 进行显示。
- `snd-aloop.ko`（ALSA 回环）被屏蔽，因为它与提供实际音频设备的 `virtio_snd.ko` 冲突。

### 5.6.5 启动镜像生成

启动镜像（`boot.img`）包含内核镜像、ramdisk 和启动参数。模拟器的板级配置指定了：

```makefile
BOARD_BOOT_HEADER_VERSION := 4
BOARD_MKBOOTIMG_ARGS += --header_version $(BOARD_BOOT_HEADER_VERSION)
BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE := 0x06000000
BOARD_RAMDISK_USE_LZ4 := true
```

**源码**：`device/generic/goldfish/board/BoardConfigCommon.mk`，第 76-80 行

启动镜像版本 4 是最新的格式，支持：

- 分离的厂商启动镜像（`vendor_boot.img`）
- `boot.img` 中的通用 ramdisk
- `vendor_boot.img` 中的厂商 ramdisk
- 单独的 `bootconfig` 区域中的启动配置

内核命令行通过文件而非启动镜像头部传递：

```makefile
# BOARD_KERNEL_CMDLINE is not supported (b/361341981), use the file below
PRODUCT_COPY_FILES += \
    device/generic/goldfish/board/kernel/arm64_cmdline.txt:kernel_cmdline.txt
```

**源码**：`device/generic/goldfish/board/kernel/arm64.mk`，第 67-69 行

arm64 内核命令行非常精简：
```
8250.nr_uarts=1
```

**源码**：`device/generic/goldfish/board/kernel/arm64_cmdline.txt`

x86_64 命令行添加了时钟源（clocksource）说明：
```
8250.nr_uarts=1 clocksource=pit
```

**源码**：`device/generic/goldfish/board/kernel/x86_64_cmdline.txt`

### 5.6.6 16K 页面大小支持

现代 Android（16 及以上版本）支持 16K 页面大小内核，可以提供更好的 TLB（翻译后备缓冲器，Translation Lookaside Buffer）利用率，并提升内存密集型工作负载的性能。模拟器包含了专用的 16K 页面大小配置：

```
device/generic/goldfish/board/kernel/
    arm64.mk             # Standard 4K page size
    arm64_16k.mk         # 16K page size variant
    arm64_16k_cmdline.txt
    x86_64.mk
    x86_64_16k.mk
    x86_64_16k_cmdline.txt
```

**源码**：`device/generic/goldfish/board/kernel/`

16K 页面大小变体使用一组单独的预构建内核：

```makefile
TARGET_KERNEL_USE := 6.12
KERNEL_ARTIFACTS_PATH := prebuilts/qemu-kernel/arm64_16k/$(TARGET_KERNEL_USE)
```

**源码**：`device/generic/goldfish/board/kernel/arm64_16k.mk`，第 20-21 行

4K 页面大小构建的内核版本字符串包含 `-4k` 后缀，而 16K 构建则带有 `-16k` 后缀。

### 5.6.7 GSI（通用系统镜像）与内核

通用系统镜像（Generic System Image）是 Google 的参考 AOSP 构建，应能在任何符合 GKI 规范的设备上运行。GSI 板级配置揭示了在此上下文中内核的处理方式：

```makefile
# build/make/target/board/BoardConfigGsiCommon.mk
TARGET_NO_KERNEL := true
```

**源码**：`build/make/target/board/BoardConfigGsiCommon.mk`

`TARGET_NO_KERNEL := true` 设置意味着 GSI 不包含内核。这是有意为之：GSI 的系统镜像设计为与设备现有的内核（位于启动分区中）配对使用。正是这种清晰的分离使得可以在任何符合 GKI 规范的设备上运行 GSI，而无需替换其内核。

GSI 还启用了 system_dlkm 以保证模块兼容性：

```makefile
BOARD_USES_SYSTEM_DLKMIMAGE := true
BOARD_SYSTEM_DLKMIMAGE_FILE_SYSTEM_TYPE := ext4
TARGET_COPY_OUT_SYSTEM_DLKM := system_dlkm
```

**源码**：`build/make/target/board/BoardConfigGsiCommon.mk`

### 5.6.8 构建系统中的内核版本管理

构建系统需要知道内核版本以进行兼容性检查。对于预构建内核，版本信息由 `kernel_version.mk` 文件提供：

```makefile
BOARD_KERNEL_VERSION := 6.6.119-android15-8-gf79a8f9ddb6e-ab14880967-4k
```

**源码**：`kernel/prebuilts/6.6/arm64/kernel_version.mk`

版本字符串的各组成部分被以下系统使用：

- **VINTF 兼容性矩阵**：确保框架与内核兼容
- **VTS 测试**：验证内核是否满足所声明 Android 版本的要求
- **OTA 系统**：确保内核更新保持兼容性

### 5.6.9 超级分区与动态分区

模拟器使用了 Android 的动态分区系统，并配备一个超级分区：

```makefile
BOARD_BUILD_SUPER_IMAGE_BY_DEFAULT := true
BOARD_SUPER_PARTITION_SIZE ?= 8598323200  # 8G + 8M
BOARD_SUPER_PARTITION_GROUPS := emulator_dynamic_partitions

BOARD_EMULATOR_DYNAMIC_PARTITIONS_PARTITION_LIST := \
    system \
    system_dlkm \
    system_ext \
    product \
    vendor
```

**源码**：`device/generic/goldfish/board/BoardConfigCommon.mk`，第 45-58 行

`system_dlkm` 分区专门用于 GKI 内核模块：

```makefile
BOARD_USES_SYSTEM_DLKMIMAGE := true
BOARD_SYSTEM_DLKMIMAGE_FILE_SYSTEM_TYPE := erofs  # we never write here
TARGET_COPY_OUT_SYSTEM_DLKM := system_dlkm
```

**源码**：`device/generic/goldfish/board/BoardConfigCommon.mk`，第 68-70 行

注释 “we never write here” 确认了 `system_dlkm` 是一个只读分区 —— 内核模块从此分区加载，但从不在运行时被修改。使用 `erofs`（增强型只读文件系统，Enhanced Read-Only File System）进一步确保了这种不可变性。

---
## 5.7 内核调试（Kernel Debugging）

### 5.7.1 内核跟踪基础设施（Kernel Tracing Infrastructure）

Linux 内核提供了多种强大的跟踪机制，Android 将其与自身工具链进行集成：

```mermaid
graph TB
    subgraph "Kernel Tracing Mechanisms"
        FT["ftrace<br/>/sys/kernel/tracing/"]
        TP["Tracepoints<br/>(static instrumentation)"]
        KP["kprobes<br/>(dynamic instrumentation)"]
        EBPF["eBPF Programs<br/>(programmable tracing)"]
    end

    subgraph "Android Tracing Tools"
        ATRACE["atrace<br/>(Android trace tool)"]
        PERFETTO["Perfetto<br/>(system-wide tracing)"]
        SYSTRACE["Systrace<br/>(legacy, uses atrace)"]
        SIMPLEPERF["simpleperf<br/>(CPU profiling)"]
    end

    subgraph "Output"
        UI["Perfetto UI<br/>(ui.perfetto.dev)"]
        REPORT["Trace reports"]
        FLAME["Flame graphs"]
    end

    FT --> ATRACE
    FT --> PERFETTO
    TP --> PERFETTO
    KP --> PERFETTO
    EBPF --> PERFETTO
    ATRACE --> PERFETTO
    PERFETTO --> UI
    SIMPLEPERF --> FLAME
    PERFETTO --> REPORT

    style PERFETTO fill:#c8e6c9
    style FT fill:#e1f5fe
```

### 5.7.2 ftrace

ftrace 是内核内置的跟踪框架。Android 要求在基础配置中启用性能分析支持：

```
CONFIG_PROFILING=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 214 行

ftrace 提供：

- **函数跟踪（Function tracing）**：跟踪每个内核函数调用（或特定函数）
- **函数图跟踪（Function graph tracing）**：跟踪函数的进入与退出并记录时序
- **事件跟踪（Event tracing）**：记录特定的内核事件（如调度、I/O、内存分配等）
- **跟踪标记（Trace markers）**：用户空间可向 `/sys/kernel/tracing/trace_marker` 写入内容，将事件注入内核跟踪流

关键的 ftrace 虚拟文件：

```
/sys/kernel/tracing/
    available_tracers       # List of available tracers
    current_tracer          # Currently active tracer
    trace                   # Human-readable trace output
    trace_pipe              # Streaming trace output
    tracing_on              # Enable/disable tracing
    buffer_size_kb          # Per-CPU buffer size
    events/                 # Available tracepoints
        sched/              # Scheduler events
            sched_switch/
            sched_wakeup/
        binder/             # Binder IPC events
            binder_transaction/
            binder_lock/
        block/              # Block I/O events
        ext4/               # ext4 filesystem events
        f2fs/               # f2fs filesystem events
```

#### 在 Android 上使用 ftrace

在运行中的设备上启用函数跟踪：

```bash
# Enable tracing
adb shell "echo 1 > /sys/kernel/tracing/tracing_on"

# Set the tracer
adb shell "echo function_graph > /sys/kernel/tracing/current_tracer"

# Filter to specific functions (e.g., binder)
adb shell "echo 'binder_*' > /sys/kernel/tracing/set_ftrace_filter"

# Read the trace
adb shell cat /sys/kernel/tracing/trace

# Disable
adb shell "echo 0 > /sys/kernel/tracing/tracing_on"
```

### 5.7.3 跟踪点（Tracepoints）

跟踪点是编译进内核的静态插桩点，在内核代码的特定位置提供结构化的 event 数据。Android 广泛使用跟踪点来实现：

- **调度器跟踪**：`sched_switch`、`sched_wakeup`、`sched_process_exit`
- **Binder 跟踪**：`binder_transaction`、`binder_return`、`binder_lock`
- **内存跟踪**：`mm_page_alloc`、`mm_page_free`、`oom_score_adj_update`
- **GPU 内存跟踪**：`gpu_mem_total`（由 `CONFIG_TRACE_GPU_MEM=y` 要求）
- **电源管理**：`cpu_frequency`、`cpu_idle`、`suspend_resume`

Android 基础配置中的 `CONFIG_TRACE_GPU_MEM=y` 要求启用了 GPU 内存跟踪的跟踪点：

```
CONFIG_TRACE_GPU_MEM=y
```

**来源**：`kernel/configs/b/android-6.12/android-base.config`，第 244 行

### 5.7.4 与 Perfetto 的集成

Perfetto 是 Android 的全系统跟踪基础设施（将在后续章节详述）。其内核集成通过 `traced_probes` 守护进程工作，该守护进程从内核跟踪环形缓冲区读取 ftrace 事件。

Perfetto ftrace 集成代码位于：

```
external/perfetto/src/traced/probes/ftrace/
    cpu_reader.cc           # Reads ftrace per-CPU ring buffers
    cpu_reader.h
    event_info.cc           # Maps ftrace event IDs to names
    event_info_constants.cc # Known event definitions
    compact_sched.cc        # Compact encoding for scheduler events
    atrace_hal_wrapper.cc   # Android trace HAL integration
    atrace_wrapper.cc       # atrace command integration
```

**来源**：`external/perfetto/src/traced/probes/ftrace/`

Perfetto 的 ftrace 集成流程：

1. 为每个 CPU 打开 `/sys/kernel/tracing/per_cpu/cpuN/trace_pipe_raw`
2. 通过 `/sys/kernel/tracing/events/<category>/<event>/enable` 启用所需的跟踪点
3. 从环形缓冲区读取二进制跟踪数据
4. 将事件编码为 Perfetto 的 protobuf 跟踪格式
5. 将跟踪数据写入文件或流式传输至 Perfetto 跟踪查看器

#### 使用 Perfetto 捕获内核跟踪

```bash
# Record a 10-second trace with scheduler and binder events
adb shell perfetto \
    -c - \
    -o /data/misc/perfetto-traces/trace.perfetto-trace \
    <<EOF
buffers {
    size_kb: 63488
}
data_sources {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "sched/sched_wakeup"
            ftrace_events: "binder/binder_transaction"
            ftrace_events: "power/cpu_frequency"
            ftrace_events: "power/cpu_idle"
        }
    }
}
duration_ms: 10000
EOF

# Pull the trace
adb pull /data/misc/perfetto-traces/trace.perfetto-trace .

# Open in Perfetto UI: https://ui.perfetto.dev
```

### 5.7.5 kprobes 与动态跟踪

kprobes 允许在运行时对任意内核函数进行插桩，无需重新编译内核。其原理是在目标地址插入断点指令，当被命中时执行处理程序。

Android 的基础配置要求 `CONFIG_PROFILING=y`，这启用了 kprobes 所需的基础设施。当与 eBPF（`CONFIG_BPF_SYSCALL=y`、`CONFIG_BPF_JIT=y`）结合时，kprobes 便成为一个强大的自定义内核插桩工具。

#### 基于 eBPF 的内核跟踪

Android 广泛的 eBPF 配置启用了内核跟踪程序：

```bash
# List loaded BPF programs
adb shell bpftool prog list

# Show BPF maps (key-value stores used by BPF programs)
adb shell bpftool map list
```

在启动时从 `/system/etc/bpf/` 加载的 eBPF 程序提供：

- 每个 UID 的网络流量统计
- 每个 UID 的 CPU 时间跟踪
- 内存事件监测

### 5.7.6 使用 debuggerd 进行内核崩溃分析

当 Android 上的进程崩溃时，`debuggerd`（具体是 `crash_dump`）会捕获一个 tombstone——一份详细的崩溃报告，包含寄存器状态、堆栈追踪、内存映射以及信号信息。

崩溃转储机制的实现位于：

```
system/core/debuggerd/
    crash_dump.cpp          # Main crash handler
    debuggerd.cpp           # Debuggerd daemon
    libdebuggerd/
        tombstone.cpp       # Tombstone generation
        tombstone_proto.cpp # Protobuf tombstone format
        backtrace.cpp       # Stack unwinding
        utility.cpp         # Utility functions
    handler/                # Signal handler installed in processes
    crasher/                # Test crash program
```

**来源**：`system/core/debuggerd/`

#### debuggerd 工作原理

```mermaid
sequenceDiagram
    participant P as Crashing Process
    participant SH as Signal Handler (in-process)
    participant CD as crash_dump
    participant TS as Tombstone Writer
    participant LOG as logcat

    P->>P: SIGSEGV / SIGABRT / etc.
    P->>SH: Signal delivered
    SH->>SH: Clone crash_dump process
    SH->>CD: fork + execve crash_dump
    CD->>CD: ptrace(ATTACH) to crashed process
    CD->>CD: Read registers, memory maps
    CD->>CD: Unwind stack (libunwindstack)
    CD->>TS: Generate tombstone
    TS->>TS: Write /data/tombstones/tombstone_NN
    TS->>LOG: Log crash summary to logcat
    CD->>P: Resume (process will exit)
```

#### 内核崩溃信息来源

debuggerd 读取多个内核提供的文件来构建 tombstone：

- `/proc/<pid>/maps` —— 崩溃进程的内存映射
- `/proc/<pid>/status` —— 进程状态（UID、状态、线程数）
- `/proc/<pid>/task/<tid>/status` —— 每个线程的状态
- `/proc/<pid>/comm` —— 进程命令名
- `/proc/<pid>/cmdline` —— 完整命令行
- `/proc/version` —— 内核版本字符串

内核的 `ptrace()` 系统调用对于崩溃分析至关重要——它允许 crash_dump 读取崩溃进程的寄存器和内存。

### 5.7.7 内核日志分析

内核环形缓冲区（`dmesg`）是最重要的调试工具之一。在 Android 上，内核消息还会以 `kernel` 标签转发至 `logcat`。

```bash
# Read kernel ring buffer
adb shell dmesg

# Follow kernel messages in real time
adb shell dmesg -w

# Read kernel messages from logcat
adb logcat -b kernel

# Filter for specific subsystems
adb shell dmesg | grep -i binder
adb shell dmesg | grep -i "low memory"
adb shell dmesg | grep -i "oom"
```

#### 需要关注的常见内核消息

| 消息模式 | 子系统 | 含义 |
|----------------|-----------|---------|
| `binder: ...: ... got transaction` | Binder | 事务处理 |
| `lowmemorykiller:` | lmkd/OOM | 因内存不足终止进程 |
| `oom_reaper:` | OOM | 内核 OOM 回收器活动 |
| `CPU: ... MHz` | cpufreq | CPU 频率变化 |
| `audit: ` | SELinux | 策略违规 |
| `init: ` | init | 服务生命周期事件 |
| `dm_verity: ` | dm-verity | 完整性验证事件 |
| `FUSE: ` | FUSE | 文件系统操作 |
| `incfs: ` | Incremental FS | 增量加载事件 |

#### pstore：在重启后保留内核崩溃信息

pstore（persistent store，持久存储）子系统可在重启后保留内核日志，这对于诊断内核恐慌至关重要：

```mermaid
graph LR
    subgraph "Before Crash"
        DMESG["Kernel Ring Buffer<br/>(dmesg)"]
        PSTORE_W["pstore Writer<br/>(ramoops backend)"]
        RAM["Reserved Memory Region<br/>(survives reboot)"]
    end

    subgraph "After Reboot"
        RAM2["Reserved Memory Region"]
        PSTORE_R["pstore Reader"]
        FILES["/sys/fs/pstore/<br/>dmesg-ramoops-0<br/>console-ramoops-0<br/>pmsg-ramoops-0"]
    end

    DMESG --> PSTORE_W
    PSTORE_W --> RAM
    RAM -.->|"survives reboot"| RAM2
    RAM2 --> PSTORE_R
    PSTORE_R --> FILES
```

在已配置 pstore 的设备上，发生内核恐慌之前的最后内核消息会保存在一块预留的内存区域中。设备重启后，这些消息会以文件形式出现在 `/sys/fs/pstore/` 下：

```bash
# Check for pstore data after a crash
adb shell ls /sys/fs/pstore/
# Output might include:
#   dmesg-ramoops-0     # Last kernel log
#   console-ramoops-0   # Last console output
#   pmsg-ramoops-0      # Last userspace messages

# Read the crash log
adb shell cat /sys/fs/pstore/dmesg-ramoops-0
```

### 5.7.8 内核恐慌与 Ramdump 分析

当内核本身崩溃（区别于用户空间进程）时，适用不同的机制：

1. **内核恐慌日志**：发生内核恐慌前的最后内核消息保存在 `pstore`（持久存储）中，通常由一块预留内存区域支持。下次启动时，这些消息会出现在 `/sys/fs/pstore/` 中。

2. **Ramdump**：某些 SoC 支持在内核恐慌时捕获完整的内存转储，可使用 `crash` 或 `gdb` 等工具配合 vmlinux 符号文件进行分析。

3. **SysRq**：基础配置启用了 Magic SysRq 键（`CONFIG_MAGIC_SYSRQ=y`），即使在系统看似挂起时也可触发内核调试动作：

   ```bash
   # Trigger a kernel panic (for testing ramdump capture)
   adb shell "echo c > /proc/sysrq-trigger"

   # Show all running tasks
   adb shell "echo t > /proc/sysrq-trigger"

   # Show memory information
   adb shell "echo m > /proc/sysrq-trigger"
   ```

### 5.7.9 调试 Binder 子系统

Binder 通过 `debugfs` 暴露了一系列调试接口：

```
/sys/kernel/debug/binder/
    state           # Global binder state (all processes)
    stats           # Binder transaction statistics
    transactions    # Active transactions
    proc/<pid>      # Per-process binder state
    failed_reply    # Failed transaction details
```

读取 Binder 状态：

```bash
# Show binder statistics
adb shell cat /sys/kernel/debug/binder/stats

# Show binder state for system_server (PID varies)
adb shell cat /sys/kernel/debug/binder/proc/$(adb shell pidof system_server)
```

#### 解读 Binder 调试输出

Binder 统计文件提供了系统 IPC 健康状况的重要信息：

```
# Example binder stats output structure
binder stats:
BC_TRANSACTION: 12345          # Total transactions sent
BC_REPLY: 12340                # Total replies sent
BR_TRANSACTION: 12345          # Total transactions received
BR_REPLY: 12340                # Total replies received
BR_DEAD_BINDER: 5              # Death notifications
proc: 42                       # Number of processes using binder
  threads: 8                   # Average threads per process
  requested_threads: 4
  requested_threads_started: 4
  ready_threads: 6
  free_async_space: 524288
```

需要监控的关键指标：

- **BR_DEAD_BINDER 计数偏高**：服务频繁死亡；需排查 OOM 终止或崩溃
- **ready_threads 接近 0**：线程池耗尽；进程无法处理更多传入的事务
- **free_async_space 接近 0**：异步事务缓冲区已满；单向调用将被丢弃
- **BC_TRANSACTION >> BR_REPLY**：事务超时；服务端进程过载

### 5.7.10 温控与电源调试

Android 内核级的电源管理可通过以下接口进行调试：

```bash
# CPU frequency information
adb shell cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq
adb shell cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_available_frequencies

# CPU idle state information
adb shell cat /sys/devices/system/cpu/cpu0/cpuidle/state0/name
adb shell cat /sys/devices/system/cpu/cpu0/cpuidle/state0/time

# Thermal zone information
adb shell cat /sys/class/thermal/thermal_zone0/type
adb shell cat /sys/class/thermal/thermal_zone0/temp

# Wakelock information
adb shell cat /sys/power/wake_lock
adb shell cat /d/wakeup_sources
```

### 5.7.11 内存调试

以下内核特性有助于内存调试：

1. **KFENCE**（Kernel Electric Fence，内核电子围栏）：条件配置要求 ARM64 和 x86 启用。KFENCE 使用一组保护页检测 slab 对象的释放后使用（use-after-free）和越界访问（out-of-bounds）。

2. **PSI 监控**：除了 lmkd，可直接读取 PSI：
   ```bash
   adb shell cat /proc/pressure/memory
   # Output: some avg10=0.00 avg60=0.00 avg300=0.00 total=0
   #         full avg10=0.00 avg60=0.00 avg300=0.00 total=0
   ```

3. **meminfo 与 vmstat**：标准内核内存报告：
   ```bash
   adb shell cat /proc/meminfo
   adb shell cat /proc/vmstat
   ```

4. **UID 系统统计**：每个应用的 I/O 统计：
   ```bash
   adb shell cat /proc/uid_io/stats
   ```

---
## 5.8 Android 17 内核变更

Android 17 带来了一些与内核层直接相关的变更。最明显的是基于较新上游 LTS 的新的泛用内核镜像（Generic Kernel Image）分支；最具结构性的是将文件系统管理库（`fs_mgr`、`liblp`、`libsnapshot`、`libdm` 及相关组件）从 `system/core` 迁移至一个独立的 `system/fs/` 树中。本节将这些变更集中在一起，以便本章其余部分在仍然适用于 Android 17 的前提下，继续以稳定的 Android 16 / 内核 6.12 片段作为工作示例。

### 5.8.1 android17-6.18 GKI 分支

每个 Android 版本都会与一个或多个 Android 通用内核（Android Common Kernel）分支配对。Android 17 引入了 `android17-6.18`，跟踪上游 LTS 6.18。该分支与较旧的分支一同注册在内核生命周期数据中：

```xml
<branch name="android17-6.18"
        min_android_release="17"
        version="6.18"
        launch="2025-11-30"
        eol="2030-07-01">
    <no-releases reason="branch in pre-release phase"/>
</branch>
```

**来源**：`kernel/configs/kernel-lifetimes.xml`，第 165–167 行

有两个细节值得注意：

1. **预发布状态。** 与较旧的分支不同，`android17-6.18` 带有一个 `<no-releases reason="branch in pre-release phase"/>` 标记，而不是季度 LTS 发布列表。在 Android 17 树被切出的时点，尚未为该分支发布任何稳定的 GKI 发布版本，因此没有按发布版本的启动和失效日期可跟踪。

2. **最低 LTS 版本。** 匹配的条件片段将分支的最低 LTS 版本固定为：

   ```xml
   <kernel minlts="6.18.0" />
   ```

   **来源**：`kernel/configs/d/android-6.18/android-base-conditional.xml`

该分支的 GKI 预构建版本已随树发布。其版本字符串编码了完整的谱系：

```
BOARD_KERNEL_VERSION := 6.18.16-android17-1-gb61cd7ae4209-ab15097451-4k
```

**来源**：`kernel/prebuilts/6.18/arm64/kernel_version.mk`

这是上游 LTS 6.18 补丁级别 16，Android 17 ACK 分支，该分支的第一个发布版本，一个 git 提交哈希，一个 Android 构建 ID，以及 4 KB 页面大小变体。6.18 预构建版本大约提供了 104 个 GKI `.ko` 模块和一个精简的 KMI：其 `abi_symbollist` 包含约 22,961 个条目，显著小于 6.6 分支约 38,840 个条目，这反映了 Google 对稳定符号表面的持续整理。

**来源**：`kernel/prebuilts/6.18/arm64/abi_symbollist`、`kernel/prebuilts/6.18/arm64/abi.stg`

#### 新的 release-letter 配置目录

内核配置片段按 release-letter 目录（第 5.5.2 节）进行组织。Android 17 为内核 6.18 添加了两个新的目录：

```
kernel/configs/
    c/
        android-6.18/      # android-base.config, conditional XML, TV fragments
    d/
        android-6.18/      # android-base.config, conditional XML, TV fragments
```

**来源**：`kernel/configs/d/android-6.18/`、`kernel/configs/c/android-6.18/`

在本章使用的快照中，`c/android-6.18` 和 `d/android-6.18` 下的 `android-base.config` 文件仍然是空的占位符（分支的需求正在准备中），而条件 XML 已经声明了 `minlts="6.18.0"`。因此，本章中实质性的配置引用将继续使用 `kernel/configs/b/android-6.12/` 下完全填充的 Android 16 / 内核 6.12 片段，这些片段仍然存在于树中且未更改。在同一个周期中，`kernel/configs/r/` 下的 Android 11 片段被移除，淘汰了最旧的跟踪配置集。

**来源**：`kernel/configs/d/android-6.18/Android.bp`

新目录的 `Android.bp` 通过 `kernel_config_d_6.18` 规则将片段连接到 Soong，并且（与其他目录一样）支持通过 `using_tv_gki` Soong 配置变量选择的 Google TV 变体。

将模拟器与内核版本配对的构建系统顺序在 Android 17 中没有改变。goldfish 模拟器仍然默认使用 `prebuilts/qemu-kernel/` 下的内核 6.12 预构建版本（`device/generic/goldfish/board/kernel/arm64.mk` 中的 `TARGET_KERNEL_USE ?= 6.12`）；6.18 镜像位于 GKI 预构建树（`kernel/prebuilts/6.18/`）中，等待模拟器切换到它。因此，第 5.6 节中的机制仍然适用。

### 5.8.2 16 KB 页面大小趋于成熟

第 5.6.6 节介绍了 16 KB 页面大小内核。在 Android 17 时间框架内，16 KB 方案不再是实验性的附属构建：6.18 GKI 预构建版本在 4 KB 版本旁边提供了完整的 16 KB 变体。在 `kernel/prebuilts/6.18/arm64/` 下存在一个 `16k/` 子树，其中包含自己的内核镜像和一套完整的 `.ko` 模块，与父目录中的 4 KB 模块不同。

```
kernel/prebuilts/6.18/arm64/
    kernel_version.mk        # 4 KB build: ...-ab15097451-4k
    *.ko                     # 4 KB modules
    16k/
        kernel_version.mk    # 16 KB build (no -4k suffix)
        *.ko                 # 16 KB modules
```

**来源**：`kernel/prebuilts/6.18/arm64/16k/`

版本字符串仅页面大小后缀不同。4 KB 构建附加 `-4k`；16 KB 构建省略它：

```
# 4 KB:  6.18.16-android17-1-gb61cd7ae4209-ab15097451-4k
# 16 KB: 6.18.16-android17-1-gb61cd7ae4209-ab15097451
```

**来源**：`kernel/prebuilts/6.18/arm64/16k/kernel_version.mk`

在模拟器方面，页面大小变体仍然通过指向 `*_16k` 预构建路径的独立板级 makefile（`arm64_16k.mk`、`x86_64_16k.mk`）来选择，正如第 5.6.6 节所述。运行 16 KB 内核的设备或模拟器需要其所有可加载模块都编译为 16 KB 页面，这就是为什么 6.18 预构建版本提供了一套并行的 `16k/` 模块集，而不是重用 4 KB 的 `.ko` 文件。

### 5.8.3 fs_mgr 迁移至 system/fs

过去，分区和文件系统管理代码位于 `system/core` 下：`fs_mgr`（挂载和 fstab 处理）、`liblp`（逻辑/动态分区元数据）、`libsnapshot`（基于快照的“虚拟 A/B”OTA）、`libdm`（一个设备映射器包装器），以及如 `libfiemap`、`libfs_avb`、`libfstab` 和 `libvbmeta` 等支持库。Android 17 将整个家族迁移至一个新的顶级树 `system/fs/` 中。

```
system/fs/
    fs_mgr/
        fs_mgr.cpp
        fs_mgr_dm_linear.cpp
        liblp/
        libsnapshot/
        libdm/
        libfiemap/
        libfs_avb/
        libfstab/
        libvbmeta/
        libstorage_literals/
        ...
    casefolding_remover/
```

**来源**：`system/fs/fs_mgr/`

`system/core` 下相应的目录（`system/core/fs_mgr`、`system/core/liblp`、`system/core/libsnapshot`、`system/core/libdm`）在 Android 17 树中不再存在。这是一次迁移，而非重写：`system/fs/fs_mgr` 下的 `Android.bp` 仍然带有原始的 2017 年版权声明和 `system_core_fs_mgr_license` 名称，并且模块名称（`libfs_mgr`、`liblp`、`libsnapshot`、`libdm`）未更改，因此依赖这些 Soong 模块的使用者无需修改即可构建。

**来源**：`system/fs/fs_mgr/Android.bp`

这为什么对内核章节很重要？因为 `fs_mgr` 及其同类直接位于内核存储栈之上：

- `fs_mgr` 读取 fstab 并执行第一阶段挂载，包括设置第 5.3.8 节讨论的 **dm-verity** 和 **dm-default-key** 设备映射器目标。
- `liblp` 管理超级分区（第 5.6.9 节）内部的**动态（逻辑）分区**元数据。
- `libsnapshot` 使用内核的 `dm-snapshot` 和用户空间快照（`dm-user`）机制实现基于快照的 OTA（空中下载更新）。
- `libdm` 是上述所有组件所依赖的内核设备映射器 ioctl 之上的轻量级用户空间包装器。

因此，本章所描述的整个设备映射器和动态分区机制现在由 `system/fs/` 下的代码驱动，而不是 `system/core/`。在 Android 17 源代码中追踪验证启动或 OTA 代码路径时，请在 `system/fs/fs_mgr/` 下查找（例如，快照/OTA 逻辑在 `system/fs/fs_mgr/libsnapshot/`，超级分区元数据在 `system/fs/fs_mgr/liblp/`）。

### 5.8.4 mmd：集中化的 ZRAM 和内存调优

Android 17 引入了一个新的原生守护进程 **mmd**（Android 内存管理守护进程，Android Memory Management Daemon），位于 `system/memory/mmd/`。其职责是集中化 ZRAM（压缩交换）的设置和维护，这些功能之前分散在 `init`、`fs_mgr` 和 `system_server` 中。

**来源**：`system/memory/mmd/README.md`

mmd 承担了两项直接与内核交互的职责：

1. **ZRAM 设置。** 启动时，`mmd_setup` 配置 `zramN` 块设备并调用 `swapon`，取代了临时的 `swapon_all` 路径。配置（设备数量、压缩算法、交换优先级）由系统属性驱动，如 `mmd.zram.enabled` 和 `mmd.zram.comp_algorithm`。

   **来源**：`system/memory/mmd/mmd.rc`

2. **ZRAM 维护。** 一旦运行，mmd 会按照自己的调度执行 ZRAM 写回和重压缩，通过网络接口 `IMmd` AIDL 接受来自 `system_server` 的 Binder 请求，而不是由 `system_server` 直接操作内核的 zram sysfs 文件。

这一交接在已迁移的 `fs_mgr` 中可见：传统的 `swapon_all` 路径现在明确被弃用，转而推荐 mmd，并且当 mmd 被配置为管理 zram 时，它会跳过 zram 设置。

```cpp
// swapon_all is deprecated to setup zram after mmd is launched. swapon_all
// command should skip setting up zram if mmd is enabled by AConfig flag and
// mmd is configured to set up zram.
```

**来源**：`system/fs/fs_mgr/fs_mgr.cpp`（swapon_all 处理）

对于模拟器，旧流程仍然适用：`init.ranchu.rc` 在早期初始化过程中通过 `modprobe` 加载 `zram.ko`，并直接写入 zram 压缩算法（第 5.9 节练习引用了这些行），因此模拟器尚不依赖 mmd 来启用交换。

### 5.8.5 casefolding_remover：一个新的 system/fs 工具

在迁移后的 `fs_mgr` 旁边，新的 `system/fs/` 树添加了一个小型 Rust 工具 **casefolding_remover**。它的作用是在相关系统属性配置发生变化时，将 `/data/media` 目录在区分大小写和不区分大小写的布局之间进行迁移。

**来源**：`system/fs/casefolding_remover/src/main.rs`

大小写折叠（Case folding）是一项内核 ext4/f2fs 特性（`FS_CASEFOLD_FL` inode 标志），它使目录执行不区分大小写的名称查找，Android 可将其用于外部存储模拟。当请求的大小写折叠状态与磁盘上的当前状态不匹配时，该工具的任务是：

1.  在全新的 `/data/media_temp` 目录上设置正确的大小写折叠标志。
2.  将原始的 `/data/media` 移至 `/data/media_temp` 下。
3.  将 `/data/media_temp` 重命名到位，成为新的 `/data/media`。
4.  启动一个服务，在其加密密钥可用时将文件夹迁移回来（以便与基于文件的加密和 Direct Boot 协同工作）。

它被实现为一个 Rust 二进制文件，并提供一个 `android.os.casefoldingremover` AIDL 接口，并作为一次性 init 服务运行：

```
service casefolding_remover /system/bin/casefolding_remover
    user media_rw
    group media_rw
    capabilities DAC_OVERRIDE CHOWN
    class core
    oneshot
    disabled
```

**来源**：`system/fs/casefolding_remover/casefolding_remover.rc`

该工具的 `Android.bp` 头部仍然为 `// system/core/casefolding_remover`，这是目录放置在 `system/fs/` 下之前遗留的痕迹，这是一个有用的提醒，表明 `system/fs/` 的整合发生在周期的后期。

**来源**：`system/fs/casefolding_remover/Android.bp`

### 5.8.6 Android 17 内核层变更汇总

| 领域 | Android 16 | Android 17 | 来源 |
|------|------------|------------|--------|
| GKI 分支 | `android16-6.12` (LTS 6.12) | 新增 `android17-6.18` (LTS 6.18) | `kernel/configs/kernel-lifetimes.xml` |
| 内核预构建 | `kernel/prebuilts/6.12/` | 新增 `kernel/prebuilts/6.18/` (~104 个模块) | `kernel/prebuilts/6.18/arm64/` |
| KMI 符号列表 | ~38,840 (6.6) | ~22,961 (6.18) | `kernel/prebuilts/6.18/arm64/abi_symbollist` |
| 配置目录 | `b/android-6.12` | 新增 `c/`、`d/android-6.18`；移除 `r/` | `kernel/configs/d/android-6.18/` |
| 16 KB 页面大小 | 附属构建 | `6.18/arm64/16k/` 中包含完整的 16 KB 模块集 | `kernel/prebuilts/6.18/arm64/16k/` |
| fs_mgr 家族 | `system/core/{fs_mgr,liblp,libsnapshot,libdm}` | 移至 `system/fs/fs_mgr/` | `system/fs/fs_mgr/` |
| ZRAM/swap 设置 | `init` + `fs_mgr` `swapon_all` | 新 `mmd` 守护进程负责 ZRAM | `system/memory/mmd/` |
| 新 fs 工具 | 无 | `casefolding_remover` (Rust) | `system/fs/casefolding_remover/` |

---
## 5.9 试一试：检查模拟器内核

本节提供动手练习，用于探索Android模拟器的内核（kernel）。这些练习假设你已经同步了AOSP源代码树并构建了模拟器镜像（或能够使用预构建镜像）。

### 练习1：检查预构建内核

首先查看AOSP树中的内核预构建文件：

```bash
# List the available prebuilt kernel versions
ls kernel/prebuilts/
# Output: 6.1  6.6  6.12  common-modules  mainline

# Check the kernel version string
cat kernel/prebuilts/6.6/arm64/kernel_version.mk
# Output: BOARD_KERNEL_VERSION := 6.6.119-android15-8-gf79a8f9ddb6e-ab14880967-4k

# Count the GKI modules
ls kernel/prebuilts/6.6/arm64/*.ko | wc -l
# Output: 96

# List some notable modules
ls kernel/prebuilts/6.6/arm64/*.ko | head -20
```

**要关注的内容：**

- 内核版本字符串编码了LTS（长期支持）版本、Android发布版本、git提交哈希、构建ID和页面大小
- GKI（Generic Kernel Image，通用内核映像）模块覆盖了网络（bluetooth、USB、WiFi）、文件系统、加密和设备驱动
- vmlinux文件包含完整的调试符号，用于内核调试

### 练习2：检查KMI符号列表

KMI（Kernel Module Interface，内核模块接口）符号列表定义了GKI内核与供应商（vendor）模块之间的契约：

__CODE_78f0d14d__

**要关注的内容：**

- `ANDROID_GKI_*`符号是针对内核结构的Android特定扩展
- `android_rvh_*`符号是受限的供应商钩子注册函数
- 符号列表被组织到`[abi_symbol_list]`节中
- 像`module_layout`这样的常用符号出现在顶部

### 练习3：探索虚拟设备模块

模拟器结合使用GKI模块和设备特定模块：

```bash
# List goldfish-specific modules
ls prebuilts/qemu-kernel/arm64/6.12/goldfish_modules/

# List GKI modules used by the emulator
ls prebuilts/qemu-kernel/arm64/6.12/gki_modules/ | head -20

# Count total emulator modules
ls prebuilts/qemu-kernel/arm64/6.12/goldfish_modules/ | wc -l
ls prebuilts/qemu-kernel/arm64/6.12/gki_modules/ | wc -l

# Check the module blocklist
cat device/generic/goldfish/board/kernel/kernel_modules.blocklist
```

**要关注的内容：**

- Goldfish模块（`goldfish_*.ko`）是模拟器虚拟硬件所特有的
- Virtio模块（`virtio_*.ko`）实现半虚拟化设备（网络、GPU、输入、声音）
- `system_heap.ko`模块提供DMA-BUF分配
- 被列入黑名单的模块（`vkms.ko`、`snd-aloop.ko`）会与virtio对应模块冲突

### 练习4：阅读内核配置

检查Android基础配置，了解内核需要什么：

```bash
# Read the Android 16 base config for kernel 6.12
cat kernel/configs/b/android-6.12/android-base.config

# Count mandatory config options
grep -c "=y" kernel/configs/b/android-6.12/android-base.config
# (Count of options that must be enabled)

# Count explicitly disabled options
grep -c "is not set" kernel/configs/b/android-6.12/android-base.config

# Check architecture-specific requirements
cat kernel/configs/b/android-6.12/android-base-conditional.xml

# Compare across releases
diff kernel/configs/v/android-6.6/android-base.config \
     kernel/configs/b/android-6.12/android-base.config
```

**要关注的内容：**

- 基础配置按字母顺序排序，便于维护
- 安全选项（SELinux、seccomp、加密）是强制性的
- 网络选项（netfilter、iptables）非常丰富，因为Android的防火墙依赖它们
- 条件XML添加了架构特定的安全特性（CFI（控制流完整性）、SCS（影子调用栈）、KFENCE（内核电围栏））

### 练习5：检查内核生命周期数据

```bash
# View kernel branch lifecycles
cat kernel/configs/kernel-lifetimes.xml

# Check approved OGKI builds
cat kernel/configs/approved-ogki-builds.xml | head -20

# Count approved builds per branch
grep -c "<build" kernel/configs/approved-ogki-builds.xml
```

**要关注的内容：**

- 每个分支都定义了在未来的EOL（生命周期终结）年份（4-6年支持）
- 一个分支内的LTS版本有较短的单独生命周期（12-15个月）
- android16-6.12分支是最新的，从2025年开始发布
- approved-ogki-builds.xml文件中android15-6.6条目远多于android16-6.12，反映了成熟度差异

### 练习6：提取正在运行的模拟器的内核配置

如果你有一个正在运行的模拟器，你可以提取编译进内核的配置：

```bash
# Start the emulator
emulator -avd <your_avd> &

# Wait for boot
adb wait-for-device

# Extract the kernel config (CONFIG_IKCONFIG_PROC=y is required)
adb shell "zcat /proc/config.gz" > emulator_kernel_config.txt

# Check the kernel version
adb shell cat /proc/version

# List loaded modules
adb shell lsmod

# Check memory info
adb shell cat /proc/meminfo

# Check PSI status
adb shell cat /proc/pressure/memory
adb shell cat /proc/pressure/cpu
adb shell cat /proc/pressure/io
```

基础配置中的`CONFIG_IKCONFIG=y`和`CONFIG_IKCONFIG_PROC=y`选项确保了内核的配置在运行时始终可通过`/proc/config.gz`访问。这对于调试与配置相关的问题非常宝贵。

### 练习7：在模拟器上探索Binder（Android进程间通信机制）

```bash
# Check binder devices
adb shell ls -la /dev/binderfs/

# Check binder stats
adb shell cat /sys/kernel/debug/binder/stats 2>/dev/null || \
adb shell cat /dev/binderfs/binder-control/../stats 2>/dev/null

# Watch binder transactions in real time (root required)
adb root
adb shell "echo 1 > /sys/kernel/tracing/events/binder/binder_transaction/enable"
adb shell cat /sys/kernel/tracing/trace_pipe
# (Open an app while watching to see transactions flow)
```

### 练习8：使用atrace（Android跟踪工具）追踪内核活动

```bash
# List available trace categories
adb shell atrace --list_categories

# Capture a 5-second trace including scheduler and binder events
adb shell atrace -t 5 sched binder -o /data/local/tmp/trace.txt

# Pull and examine
adb pull /data/local/tmp/trace.txt
```

### 练习9：检查启动时的模块加载

模拟器的初始化脚本展示了模块在启动期间是如何加载的：

```bash
# Read the emulator's init script
cat device/generic/goldfish/init/init.ranchu.rc
```

来自`init.ranchu.rc`的关键行：

```
on early-init
    start vendor.dlkm_loader
    exec u:r:modprobe:s0 -- /system/bin/modprobe -a -d /system/lib/modules zram.ko
```

**来源**：`device/generic/goldfish/init/init.ranchu.rc`，第39-40行

这表明：

1. `vendor.dlkm_loader`服务从`vendor_dlkm`加载供应商模块
2. 在早期初始化期间，通过modprobe从`system_dlkm`加载`zram.ko`
3. modprobe命令在`modprobe` SELinux域（`u:r:modprobe:s0`）中运行

初始化脚本还配置了用于交换（swap）的zram（压缩内存块）：

```
on init
    write /sys/block/zram0/comp_algorithm lz4
    write /proc/sys/vm/page-cluster 0
```

**来源**：`device/generic/goldfish/init/init.ranchu.rc`，第43-44行

### 练习10：检查模拟器的文件系统布局

模拟器的fstab揭示了分区布局：

```bash
cat device/generic/goldfish/board/fstab/arm
```

关键条目：

```
system       /system       erofs   ro    wait,logical,first_stage_mount
system       /system       ext4    ro    wait,logical,first_stage_mount
vendor       /vendor       erofs   ro    wait,logical,first_stage_mount
system_dlkm  /system_dlkm  erofs   ro    wait,logical,first_stage_mount
/dev/block/vdc  /data      ext4    ...   wait,check,quota,fileencryption=...
/dev/block/zram0  none     swap    defaults  zramsize=75%
```

**来源**：`device/generic/goldfish/board/fstab/arm`

值得注意的观察：

- 系统（system）、供应商（vendor）和system_dlkm分区以只读方式挂载（使用erofs或ext4）
- 数据分区（data）使用基于文件的加密（`fileencryption=aes-256-xts:...`）
- 数据分区启用了fs-verity（`fsverity`）
- zram交换使用75%的RAM作为压缩交换空间
- 动态分区使用Android的逻辑分区系统（位于超级分区内）

---
## 5.10 总结

Android 内核是 Linux 内核经过精心管理的扩展版本，增加了对 Android 特有需求的支持，包括：进程间通信（IPC，Binder）、内存管理（lmkd + PSI）、存储（FUSE 直通、增量文件系统（incremental FS））、安全（dm-verity、基于文件的加密、SELinux）以及电源管理（唤醒锁（wakelocks））。

GKI 架构代表了 Android 内核管理方式的根本性转变。通过将内核拆分为 Google 构建的核心映像和供应商提供的、拥有稳定接口（KMI）的模块，GKI 实现了：

- 独立的内核安全更新
- 减少整个生态系统中的碎片化
- 更长的内核支持周期（每个分支 4-6 年）
- 为生产设备提供经过验证和批准的内核构建

内核配置系统确保所有 Android 设备均满足一套最低要求，并在构建时、测试时（VTS）和启动时（VINTF 兼容性矩阵）进行验证。生命周期管理系统（`kernel-lifetimes.xml`）提供了哪些内核受支持以及支持期限的透明度。

Android 17 在几个具体方面推进了这一图景，相关内容汇总在第 5.8 节：一个新的 `android17-6.18` GKI 分支（基于上游 LTS 6.18），带有其自有预构建和精简的 KMI；一个完备的 16 KB 页大小构建与 4 KB 构建一同发布；`fs_mgr`/`liblp`/`libsnapshot`/`libdm` 系列从 `system/core` 迁移到新的 `system/fs/` 树中；以及新的 `mmd` 守护进程从 `init` 和 `fs_mgr` 手中接管了 ZRAM 的设置和维护工作。

对于使用 AOSP 的开发者来说，理解内核层对于以下方面至关重要：

- 调试涉及调度器、内存或 I/O 行为的性能问题
- 理解安全模型（该模型在内核层面强制执行）
- 处理需要修改内核模块或设备树的硬件特定功能
- 为已部署设备维护和更新内核

第 5.9 节的练习为使用 Android 模拟器进行动手内核探索提供一个起点，该模拟器包含一个功能完备的 GKI 内核，其架构与生产设备相同。

值得留意的几点：Android 内核是上游 Linux 加上针对性扩展，并且随着原先 Android 独有的功能被上游化，这种差异在不断缩小。GKI 现在是强制性的：从 Android 12 和内核 5.10 开始，每台新设备都搭载基于稳定 KMI 的 GKI 架构，这使得独立的内核更新和减少碎片化成为可能。配置以片段形式存在于 `kernel/configs/` 下，而非整体的 defconfig，并在构建、测试（VTS）和启动（VINTF）时进行验证。安全在每一层都得到执行，从 dm-verity 和基于文件的加密，到 SELinux、seccomp、CFI 和 SCS。调试手段非常丰富，结合了 ftrace、Perfetto、eBPF、debuggerd 和 pstore。而 goldfish 模拟器是一个功能完备的 GKI 目标，运行着与生产硬件相同的架构，这使其成为内核工作的良好平台。

后续几章将基于本材料展开：第 2 章介绍 Kleaf，即基于 Bazel 的内核构建系统；第 4 章介绍内核如何加载以及 init 如何开始；第 10 章介绍依赖内核驱动的 HAL；第 40 章介绍 SELinux 策略、seccomp 过滤器和验证启动链；第 58 章介绍 Perfetto 跟踪、CPU 调度和内存调优。

### 关键文件参考

| 文件 / 目录 | 用途 |
|-----------------|---------|
| `kernel/configs/` | 内核配置片段和生命周期数据 |
| `kernel/configs/b/android-6.12/android-base.config` | Android 16 强制内核配置 |
| `kernel/configs/b/android-6.12/android-base-conditional.xml` | 架构特定要求 |
| `kernel/configs/d/android-6.18/` | Android 17 内核 6.18 配置片段 |
| `kernel/configs/kernel-lifetimes.xml` | 分支支持生命周期（包含 `android17-6.18`） |
| `kernel/configs/approved-ogki-builds.xml` | 经批准的 OEM GKI 构建 |
| `kernel/prebuilts/6.6/arm64/` | GKI 6.6 预构建内核和模块 |
| `kernel/prebuilts/6.6/arm64/abi_symbollist` | KMI 符号列表（38,840 符号） |
| `kernel/prebuilts/6.18/arm64/` | Android 17 GKI 6.18 预构建（4 KB），约 104 模块 |
| `kernel/prebuilts/6.18/arm64/16k/` | Android 17 GKI 6.18 预构建（16 KB 页大小） |
| `kernel/prebuilts/6.18/arm64/kernel_version.mk` | 6.18 内核版本字符串 |
| `kernel/prebuilts/common-modules/virtual-device/` | 虚拟设备内核模块 |
| `prebuilts/qemu-kernel/arm64/6.12/` | 模拟器内核预构建 |
| `device/generic/goldfish/` | 模拟器设备配置 |
| `device/generic/goldfish/board/kernel/arm64.mk` | 模拟器 arm64 内核配置 |
| `device/generic/goldfish/board/BoardConfigCommon.mk` | 模拟器板级配置 |
| `device/generic/goldfish/init/init.ranchu.rc` | 模拟器 init 脚本 |
| `system/memory/lmkd/` | 低内存杀手守护进程（Low Memory Killer Daemon） |
| `system/memory/lmkd/lmkd.cpp` | lmkd 主逻辑 |
| `system/memory/lmkd/libpsi/psi.cpp` | PSI 监视器接口 |
| `system/incremental_delivery/incfs/` | 增量文件系统用户空间库 |
| `system/memory/mmd/` | 内存管理守护进程（ZRAM 设置/维护，Android 17） |
| `system/fs/fs_mgr/` | fs_mgr、liblp、libsnapshot、libdm（Android 17 中从 `system/core` 移出） |
| `system/fs/casefolding_remover/` | `/data/media` 大小写折叠迁移工具（Android 17） |
| `system/core/debuggerd/` | 崩溃转储处理程序 |
| `frameworks/native/libs/binder/IPCThreadState.cpp` | Binder 用户空间 IPC |
| `external/perfetto/src/traced/probes/ftrace/` | Perfetto 内核跟踪集成 |
| `build/make/target/board/BoardConfigGsiCommon.mk` | GSI 板级配置 |