# AOSP 内部机制
## Android 开放源代码项目（Android Open Source Project）开发者指南

---

**第一版**

---

*基于源码引用来探索 Android 开放源代码项目，从内核启动到应用框架。*

---
## 版权声明

版权所有 2026。保留所有权利。

自行出版。

未经作者事先书面许可，本书的任何部分不得以任何形式或任何手段——电子、机械、影印、录制或其他方式——复制、存储于检索系统或传播，除非是嵌入在评论性文章中的简短引用以及版权法允许的某些其他非商业性使用。

本书基于对 Android 开源项目（Android Open Source Project，AOSP）源代码的分析，该项目基于 Apache 2.0 许可证进行授权。所有 AOSP 源代码摘录及文件路径引用均仅用于教育和评论目的。Android 机器人形象复制或修改自 Google 创建并分享的作品，并遵循知识共享 3.0 署名许可协议的条款使用。

Android 是 Google LLC 的商标。本书与 Google LLC 或 Android 开源项目无任何关联、未经其背书，亦未受其赞助。

本书中引用的所有源代码参考均基于 2026 年年中的 AOSP `main` / `android17-release` 分支，对应 Android 17（API 级别 37，代号 Cinnamon Bun）。文件路径、行号和代码摘录可能会在源代码树的过去或未来修订版中有所不同。建议读者根据自己检出的源代码对引用内容进行核实。

**免责声明**：本书所含信息按“原样”提供，不作任何担保。尽管已尽力通过直接源代码验证来确保准确性，但对于因本书所含信息直接或间接引起或声称引起的任何损失或损害，作者和出版方均不对任何个人或实体承担任何责任。

**源代码树基线**：AOSP `main` / `android17-release`（Android 17，API 级别 37，代号 Cinnamon Bun），于 2026 年年中同步。

**引用的构建标识符**：以 `aosp_cf_x86_64_phone`、`aosp_cf_arm64_phone` 和 `aosp_riscv64` lunch 目标为目标的 AOSP 构建。
## 前言

### 本书解决的问题

Android 驱动着全球超过三十亿台活跃设备。其源代码——即「Android 开放源代码项目（Android Open Source Project）」——是有史以来规模最大、影响最深远的开源代码库之一，横跨数百个 Git 仓库、覆盖数百万行代码。它触及现代计算堆栈的每一个层次：一个 Linux 内核分支，一个定制的 C 库（Bionic），一个即时编译虚拟机，一个硬件抽象层（Hardware Abstraction Layer，HAL），一个进程间通信框架（Binder），图形与多媒体管线，一个窗口管理系统，以及一个完整的应用框架。

然而，至今没有一本全面、以源代码为参照的指南来阐释这一切是如何运作的。

官方 Android 文档对于应用开发者来说堪称一流。它会告诉你如何使用这些 API。但如果你需要理解*这些 API 是如何实现的*——例如一次 `startActivity()` 调用如何从 Java 层跨越 Binder（Binder）进入 `system_server` 并返回，一个帧如何从 Canvas 绘制调用途径渲染管线到达 SurfaceFlinger（SurfaceFlinger）并最终显示在屏幕上，启动流程如何从内核移交到 init（init），再到 Zygote（Zygote），再到 `SystemServer`——那你基本上得靠自己。你必须阅读代码。

阅读 AOSP 源码绝非易事。代码库规模庞大，横跨数十种编程语言和构建系统。架构决策很少被记录。那些在 API 表面看来简单的子系统，其底层所揭示出的复杂度令人惊愕。关键行为隐藏在你意想不到的地方。例如，一个尝试理解窗口管理系统的开发者，必须跟踪经过 `WindowManagerService`、`ActivityTaskManagerService`、`SurfaceFlinger`、`InputDispatcher`、`View` 层次结构以及 Linux 内核的 DRM 子系统的代码——这些实体均通过 Binder、共享内存和同步栅进行通信。

本书的存在，就是我希望自己曾经拥有过的那份指南。

### 本书的独特之处

三條原则将本书与其他 Android 参考书籍区分开来：

**每一条论断皆引述实际源代码。** 这不是一本充满含糊其辞的架构图的书籍。当我描述 `Zygote` 如何响应应用程序启动请求而派生（fork）一个新进程时，我会引用发生该派生操作的具体文件和函数。当我解释 `SurfaceFlinger` 如何合成图层时，我会指到具体的合成策略实现。文件路径是绝对的，参照标准的 AOSP 检出目录。在精确性至关重要的地方，会包含行号。

**它覆盖全栈。** 大多数 Android 资源要么专注于应用程序框架（面向应用开发者），要么专注于内核和 HAL（面向平台开发者）。本书则涵盖完整垂直层次：从内核如何启动并挂载文件系统，到 Bionic 如何实现 POSIX 系统调用包装器，到 Binder 如何序列化事务，到 Activity Manager 如何调度应用程序生命周期，再到图形管线如何渲染和合成帧。对于任何从事严肃平台工作的工程师而言，理解全栈至关重要，因为每一层都依赖于其下层。

**它是为工作中的工程师构建的。** 每一章既可作为学习资源，也可作为参考资料。各章以架构概览开篇，接着进行详细的源码级分析，最后以使用真实 AOSP 工具进行的实践练习收尾。章节之间的交叉引用连接起相关的概念。Mermaid 图表为复杂子系统提供可视化的图谱。

### 本书面向谁

本书写给需要在平台层面理解 Android 的软件工程师：

- **平台工程师**，从事 Android 系统服务、框架或硬件使能工作的工程师。本书提供架构背景，使代码审查和调试更为迅速。
- **ROM 开发者**，构建定制 Android 发行版的开发者。关于构建系统、启动序列和系统配置的章节为有效定制奠定基础。
- **系统级芯片（System-on-Chip, SoC）工程师**，将 Android 移植到新硬件的工程师。关于内核集成、HAL 架构和硬件抽象的章节解释了你必须实现的接口。
- **安全研究员**，分析 Android 平台的研究员。关于安全模型、TEE 集成、虚拟化和权限框架的章节，以源码级精度描绘出攻击面。
- **应用开发者**，希望理解所调用 API 之下的运作机制的开发者。当你的应用遇到性能悬崖或神秘的框架行为时，理解平台内部通常是找到解决方案的最快途径。
- **学生和研究者**，学习操作系统、移动计算或大规模软件工程的学生和研究者。AOSP 在所有上述领域都是一个极其丰富的案例研究。

你应该能够自如地阅读 Java、Kotlin、C 和 C++ 代码。假定你熟悉 Linux 的基础知识（进程、文件描述符、系统调用、共享内存）。具有 Android 应用开发的先前经验会有帮助，但并非严格必须。

### 关于范围的一点说明

Android 范围广阔。即使跨越六十六章，本书也无法详尽覆盖每个子系统。我专精于对平台层面工作最为重要的领域，并在每个领域内，优先关注架构模式和关键代码路径，而非百科全书式的 API 覆盖。当一个子系统过于庞大而无法完全覆盖时——窗口管理系统便是一个显著的例子——我会聚焦于基础机制和最重要的代码路径，提供足够背景供读者进一步独立探索。

AOSP 源码不断变化。我基于截至 2026 年中期的 `main` / `android17-release` 树（Android 17, API 级别 37, 代号 Cinnamon Bun）进行工作，并在紧要之处注明了特定版本的行为。然而，本书所描述的架构模式往往远比单个实现细节要稳定得多。即使特定行号已经偏移，处理略微不同版本源码的读者仍应发现概念框架完全适用。

### 致谢

若无数千位为 Android 开放源代码项目做出贡献的工程师们的非凡工作，本书便不会存在。他们所构建的代码库是一项卓越的成就，而将其开源的决策更是催生了一个学习、创新和定制的完整生态系统。

同样感谢 Android 社区——ROM 开发者、XDA 贡献者、Stack Overflow 的回答者、多年来拼凑出平台知识碎片的博主。本书建立在他们所筑就的基础上。
## 关于本书

### 本书结构

本书共六十六章，覆盖完整 AOSP 协议栈，从构建系统到专用设备形态。各章节划分为十五个主题部分（第一部分至第十五部分），并附有四个附录，但每章亦可独立阅读。

**第一部分：入门**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 1 | 引言 | AOSP 是什么，其结构如何，以及如何阅读本书 |
| 2 | 源代码与构建系统 | `Repo`, `Soong`, `Blueprint`, `Kati`, `Ninja`, `Make`——将源代码变为系统镜像 |
| 3 | 功能开关与 aconfig | 构建时与运行时门控功能，aconfig 开关系统，主干稳定（trunk-stable）开发 |

**第二部分：内核与启动**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 4 | 启动与 Init 进程 | 从上电到引导加载程序、内核、init、Zygote、system_server |
| 5 | 内核（Kernel） | Android 的 Linux 内核派生版：binder 驱动，ashmem，ION/DMA-BUF，通用内核镜像（GKI） |
| 6 | 系统属性（System Properties） | 属性服务（property service），属性上下文（property contexts），持久化与只读属性 |

**第三部分：原生基础**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 7 | Bionic 与动态链接器（Dynamic Linker） | Android 的 C 库：系统调用包装，动态链接器，malloc，pthreads |
| 8 | 内存管理 | 低内存终止（Low-memory killer），ZRAM 与 `mmd`，kswapd，内存标记（memory tagging），OOM 处理 |
| 9 | Binder 进程间通信（Binder IPC） | IPC 框架：驱动，libbinder，AIDL 代码生成，事务（transactions） |
| 10 | 硬件抽象层（HAL） | 硬件抽象层：HIDL，AIDL HAL，直通模式与 Binder 化模式 |
| 11 | 原生开发套件（NDK） | 原生开发套件：稳定 API，CDD 合约，JNI 桥接 |

**第四部分：原生服务与媒体**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 12 | 原生服务 | SurfaceFlinger，InputDispatcher，SensorService 以及其他 |
| 13 | 图形与渲染管线 | 从 Canvas/RenderNode 通过 HWUI 到 GPU 与 SurfaceFlinger |
| 14 | 动画系统 | 属性动画，RenderThread 动画，过渡框架（transition framework） |
| 15 | 音频系统 | AudioFlinger，AudioPolicyService，AAudio，效果管线（effects pipeline） |
| 16 | 媒体与视频管线 | MediaCodec，MediaExtractor，codec2，DRM 框架，视频解码/编码 |
| 17 | 传感器（Sensors） | SensorService，传感器 HAL，传感器融合（sensor fusion），批处理（batching）与唤醒传感器（wake-up sensors） |

**第五部分：运行时（Runtime）**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 18 | ART 运行时 | Dex 编译，即时编译（JIT），提前编译（AOT），垃圾回收（GC），类加载，性能分析（profiling） |
| 19 | Native Bridge 与二进制转译 | NativeBridge 接口，Berberis，指令转译（instruction translation），客方 ABI（guest ABI） |

**第六部分：框架核心**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 20 | system_server | 进程架构，服务生命周期，Watchdog，SystemServiceManager |
| 21 | Intent 系统深度解析 | Intent 解析，IntentFilter 匹配，PendingIntent，广播分发 |
| 22 | Activity 与窗口管理概述 | AMS，ATMS，任务管理，生命周期状态机 |
| 23 | 窗口系统 | WindowManagerService：布局，焦点，过渡，与输入集成 |
| 24 | 显示系统 | DisplayManagerService，逻辑显示器，刷新率管理 |
| 25 | View 系统与输入分发 | View 层级结构，测量/布局/绘制，输入事件投递 |

**第七部分：框架服务**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 26 | PackageManagerService | APK 解析，安装流程，权限，APK 拆分，验证 |
| 27 | 内容提供器（Content Providers） | ContentResolver，提供器生命周期，URI 权限，游标（cursors） |
| 28 | 通知系统 | NotificationManagerService，通知渠道，排序，通知栏管线 |
| 29 | 电源管理 | PowerManagerService，唤醒锁（wakelocks），Doze 模式，挂起/恢复，热管理（thermal） |
| 30 | 后台任务调度 | JobScheduler，WorkManager，AlarmManager，应用待机存储区（app standby buckets） |
| 31 | 多用户与用户配置 | UserManagerService，用户生命周期，工作资料（work profiles），无界面系统用户（headless system user） |
| 32 | 账号与同步框架 | AccountManager，认证器（authenticators），SyncManager，同步适配器 |
| 33 | 定位服务 | LocationManagerService，融合定位（fused location），地理围栏（geofencing），GNSS HAL |
| 34 | 存储与文件系统 | 分区存储（scoped storage），StorageManager，vold，FUSE，sdcardfs 后继方案 |

**第八部分：连接**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 35 | 网络与连接 | ConnectivityService，NetworkStack，IpClient，通用测距（generic ranging） |
| 36 | 电话与 RIL | TelephonyRegistry，RIL，IMS，卫星/NTN 支持 |
| 37 | 蓝牙（Bluetooth） | 蓝牙协议栈（Gabeldorsche），配置文件（profiles），信道探测（channel sounding） |
| 38 | NFC | NfcService，NFC HAL，安全单元（secure element），点击-to-X 手势交换 |
| 39 | USB、ADB 与 MTP | UsbService，USB 角色与配件，ADB，MTP 传输 |

**第九部分：安全**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 40 | 安全 | SELinux 策略，Keymint，Gatekeeper，验证启动（verified boot），可信执行环境（TEE），权限 |
| 41 | 凭据管理器与通行密钥（Passkeys） | CredentialManager，FIDO2/通行密钥，凭据提供器（credential providers） |
| 42 | DRM 与内容保护 | MediaDrm，Widevine，DRM HAL，安全解码路径 |
| 43 | 进程内沙箱（LFI In-Process Sandbox） | 轻量级故障隔离（Lightweight Fault Isolation）：对不受信任代码进行进程内沙箱化 |

**第十部分：UI 框架**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 44 | 小部件（Widgets）、RemoteViews 与 RemoteCompose | 跨进程 UI：RemoteViews，AppWidgetService，RemoteCompose 渲染器 |
| 45 | WebView | WebView 模块，Chromium 集成，渲染器进程模型 |
| 46 | 无障碍（Accessibility） | AccessibilityManagerService，无障碍服务，事件管线 |
| 47 | 国际化 | ICU，区域设置（locales），资源限定符，双向文本，字体 |

**第十一部分：系统应用**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 48 | SystemUI | 状态栏，通知栏，快捷设置，锁屏（keyguard），插件系统 |
| 49 | Launcher3 | 主屏幕架构，工作区，全部应用，拖放，小部件 |
| 50 | 设置应用（Settings App） | 设置应用架构，偏好框架，搜索索引 |

**第十二部分：人工智能与设备**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 51 | 人工智能、应用功能（AppFunctions）与计算机控制 | 设备端 AI 集成，AppFunctions 框架，无障碍自动化 |
| 52 | 伙伴设备管理器与虚拟设备 | VDM 架构，虚拟显示器，虚拟输入，CDM 策略 |
| 53 | NPU 管理器（NPU Manager） | 神经处理单元管理器，加速器调度，机器学习卸载 |

**第十三部分：基础设施**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 54 | Mainline 模块 | APEX 打包，模块边界，Train 更新，模块策略 |
| 55 | OTA 更新 | update_engine，A/B 与虚拟 A/B，快照/COW，Payload 生成 |
| 56 | 虚拟化框架 | pKVM，crosvm，受保护的虚拟机（protected VMs），Microdroid，虚拟化 HAL |
| 57 | 测试框架与基础设施 | CTS，VTS，Ravenwood，Atest，TradeFed，主机端与设备端 |
| 58 | 调试与分析工具 | gdb，lldb，Perfetto，systrace，logcat，bugreport，tombstones |

**第十四部分：设备支持**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 59 | 架构支持 | ARM64，x86_64，RISC-V：构建目标，内核配置，ABI 特性 |
| 60 | 模拟器架构 | Cuttlefish，Goldfish，QEMU/crosvm 集成，virtio 设备，快照 |
| 61 | 设备策略与 Android 企业版 | DevicePolicyManager，托管配置文件（managed profiles），配置（provisioning），企业 API |
| 62 | 设备形态 | 汽车 + 软件定义车辆，Android TV（Leanback/TIF），Wear，以及新兴的 Android XR |
| 63 | 打印服务 | PrintManagerService，打印后台处理（print spooler），打印服务插件 |
| 64 | Camera2 管线深度解析 | Camera2/CameraX，相机 HAL3 管线，拍摄会话（capture sessions），请求（requests） |

**第十五部分：实践**

| 章节 | 标题 | 关注点 |
|------|------|--------|
| 65 | 自定义 ROM 指南 | 实践指南：分支管理（forking），设备树（device trees），供应商二进制文件（vendor blobs），OTA，签名 |
| 66 | 在 Android 上运行 Windows 游戏 | 转译层，Wine/Proton，图形转译，输入映射 |

**附录**

| 附录 | 标题 | 关注点 |
|------|------|--------|
| A | 关键文件参考 | 全书最重要的源码路径统一索引 |
| B | 术语表 | 书中使用的关键术语与缩写 |
| C | 为何 AOSP 未为公开框架 API 采用 Kotlin | 关于保持公开 API 界面为 Java 背后的原因 |
| D | Android 17 更新说明 | 从 Android 16 到 Android 17 的重要平台变更摘要 |

### 章节结构

本书每章均遵循统一的结构：

1.  **概述**：简明总结子系统的目的、其在 Android 架构中的定位以及涉及的关键源目录。

2.  **架构**：展示主要组件及其关系的 Mermaid 图，随后是对该设计的叙述性描述。

3.  **源码分析**：每章的核心部分。详细走读关键代码路径，并提供文件路径和行号引用。此部分回答：“在代码中这究竟是如何工作的？”。

4.  **关键数据结构与接口**：定义该子系统契约的核心类型、类、接口与协议。

5.  **运行时行为**：子系统在正常运行、启动、错误条件和边缘情况下的行为表现。时序图（Sequence diagrams）展示重要流程。

6.  **配置与调优**：控制行为的系统属性、构建标志和配置文件。

7.  **交叉引用**：使用 `§N.M` 符号链接到相关章节。

8.  **动手试试**：读者可以在运行中的 AOSP 构建上或在源码树中操作的实践练习。

9.  **总结**：以要点形式列出核心收获。
## 如何阅读本书

### 自底向上的架构

本书采用自底向上的组织方式：Android 栈的较低层出现在前面的章节中。这反映了一种经过深思熟虑的教学选择。要理解 `startActivity()` 的工作原理，你需要理解 Binder（进程间通信）。要理解 Binder，你需要理解内核驱动（kernel driver）和共享内存（shared memory）。要理解内核驱动，你需要理解 Android 的 Linux `fork`（分叉）与上游有何不同。

依赖链如下所示：

本书基础章节的各层依赖关系：

```mermaid
graph TD
    A["Ch 2: Source and Build System"] --> B["Ch 4: Boot and Init"]
    B --> C["Ch 5: Kernel"]
    C --> D["Ch 10: HAL"]
    C --> E["Ch 7: Bionic and Linker"]
    C --> F["Ch 9: Binder IPC"]
    F --> G["Ch 11: NDK"]
    F --> H["Ch 12: Native Services"]
    H --> I["Ch 13: Graphics Pipeline"]
    H --> J["Ch 15: Audio System"]
    H --> K["Ch 16: Media Pipeline"]
    F --> L["Ch 20: system_server"]
    L --> M["Ch 22: Activity/Window Mgmt"]
    L --> N["Ch 23: Window System"]
    L --> O["Ch 26: Package Manager"]
    L --> P["Ch 18: ART Runtime"]
    I --> Q["Ch 14: Animation System"]
    N --> R["Ch 24: Display System"]
```

话虽如此，**每一章都设计为自包含的**。如果你已经理解了 Binder 而需要学习窗口系统（window system），可以直接跳到第 23 章。交叉引用（使用 `§N.M` 表示法）会在需要时为你指引预备知识。

### 建议的阅读路径

不同的读者会从不同的阅读路径中受益：

**对于刚接触 AOSP 的平台工程师：**
按顺序阅读第 1 章至第 9 章。这些章节将为你打下 Android 的构建、启动和结构方式的基础。然后继续阅读第 20 章（system_server）和第 22 章（Activity/窗口管理（Activity/Window Management）），以了解框架层（framework layer）。之后，可以按照自己的兴趣继续。

**对于图形/显示专家：**
阅读第 9 章（Binder）以了解 IPC 上下文，然后阅读第 13 章（图形管线（Graphics Pipeline））、第 14 章（动画（Animation））、第 12 章（原生服务，重点关注 SurfaceFlinger）、第 23 章（窗口系统（Window System））和第 24 章（显示系统（Display System））。

**对于安全研究人员：**
阅读第 5 章（内核（Kernel））以了解内核攻击面，第 7 章（Bionic）以了解 libc 实现，第 9 章（Binder）以了解 IPC 攻击面，第 40 章（安全/TEE）以了解安全模型，以及第 56 章（虚拟化（Virtualization））以了解隔离架构。

**对于 ROM 开发者：**
从第 2 章（构建系统（Build System））、第 4 章（启动）和第 10 章（HAL）开始，然后跳到第 65 章（自定义 ROM 指南）进行实践演练。根据需要返回前面的章节以加深理解。

**对于好奇的应用开发者：**
阅读第 9 章（Binder）以了解进行系统调用时发生的情况，第 22 章（Activity/窗口管理）以了解生命周期管理，第 13 章（图形管线）以了解渲染性能，以及第 18 章（ART 运行时）以了解代码如何执行。

### 使用源代码树

本书假设你已经检出并构建了 AOSP 源代码树。书中所有文件路径均相对于 AOSP 源代码树的根目录给出。

例如，当书中引用：

```
frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
```

它指的是你在运行 `repo init` 和 `repo sync` 的目录下的该文件（该目录通常称为 `<AOSP_ROOT>`）。

为了从本书中获得最大收益，你应该能够浏览源代码树。如果你能阅读周围的代码，而不仅仅是书中展示的摘录，许多章节会更有意义。第 2 章（源代码和构建系统）提供了检出和构建 AOSP 源代码树的说明，附录 A（关键文件参考）则列出了最重要的源路径，以帮助你高效地浏览代码树。

### 交叉引用

章节和节采用层级编号。当你看到类似 `§9.3` 的引用时，它表示第 9 章第 3 节。类似 `§22.3` 的引用指向第 22 章第 3 节。这些交叉引用被广泛使用，以便在不重复材料的情况下连接全书中相关的概念。

当一个概念首次被引入时，会得到完整的解释。之后对该概念的引用则使用交叉引用符号，指向原始的说明。

### “试一试”练习

大多数章节的末尾都有一个名为“试一试”的章节，其中包含实践练习。这些练习旨在通过与源代码和运行中系统的直接交互来巩固所学内容。它们分为几类：

- **源代码探索**：使用 `grep`、`cs`（代码搜索）或 IDE 在代码库中查找特定模式。
- **构建练习**：修改构建文件，添加日志语句，并重新构建特定组件。
- **运行时观察**：使用 `adb shell`、`dumpsys`、`logcat` 和跟踪工具在运行的设备或模拟器上观察系统行为。
- **调试练习**：附加调试器，设置断点，并逐步执行关键代码路径。
- **修改挑战**：对 AOSP 子系统进行特定修改，并观察结果。

这些练习假定你可以访问运行 AOSP 版本的物理设备或 Cuttlefish（虚拟设备）。大多数练习推荐使用 Cuttlefish，因为它无需物理硬件即可提供完整的 AOSP 功能。有关检出和构建的说明，请参阅第 2 章（源代码和构建系统）；有关 Cuttlefish 设置，请参阅第 60 章（模拟器架构）。
## 本书所使用的约定

### 代码与文件路径

**行内代码**用于类名（`WindowManagerService`）、方法名（`startActivity()`）、变量名（`mGlobalLock`）、文件名（`AndroidManifest.xml`）、Shell 命令（`adb shell dumpsys window`）与系统属性（`ro.build.type`）。

**代码块**用于源代码摘录、Shell 会话与配置文件。所有从 AOSP 提取的代码块均包含指明来源文件的头部注释：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java

@Override
public final int startActivity(IApplicationThread caller, String callingPackage,
        String callingFeatureId, Intent intent, String resolvedType,
        IBinder resultTo, String resultWho, int requestCode,
        int startFlags, ProfilerInfo profilerInfo, Bundle bOptions) {
    return startActivityAsUser(caller, callingPackage, callingFeatureId,
            intent, resolvedType, resultTo, resultWho, requestCode,
            startFlags, profilerInfo, bOptions,
            UserHandle.getCallingUserId());
}
```

当代码摘录为清晰起见而经过简化——例如移除了错误检查或日志语句——头部注释会包含标记 `(simplified)`：

```java
// frameworks/base/core/java/android/app/ActivityThread.java (simplified)

private void handleBindApplication(AppBindData data) {
    Application app = data.info.makeApplicationInner(data.restrictedBackupMode, null);
    mInitialApplication = app;
    app.onCreate();
}
```

**文件路径**始终使用相对于源码树根目录的完整路径。在正文中被提及时，它们以行内代码的形式呈现：

> 窗口布局逻辑在 `frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java` 中实现。

当相关行号重要时，会以冒号追加：

> 关于帧计算逻辑，请参见 `frameworks/base/services/core/java/com/android/server/wm/WindowState.java:1247`。

行号与版权声明部分所载明的源码树基线相对应。仅当特定行对理解至关重要时才会注明行号；大多数引用均省略行号，因为它们会随每一次提交而变动。

### 图表

本书大量使用 Mermaid 图表来可视化架构、数据流与运行时行为。使用了三种图表类型：

**框图**（`graph TD` 或 `graph LR`）用于展现组件关系的高层架构概览：

```mermaid
graph TD
    App[Application Process] -->|Binder Transaction| SS[system_server]
    SS -->|Binder Transaction| SF[SurfaceFlinger]
    SF -->|DRM/KMS| K[Kernel]
    K -->|VSYNC| SF
```

**时序图**（`sequenceDiagram`）用于展示组件间操作顺序的运行时交互：

```mermaid
sequenceDiagram
    participant App
    participant AMS as ActivityManagerService
    participant ATMS as ActivityTaskManagerService
    participant AS as ActivityStarter
    participant ATS as ActivityTaskSupervisor
    participant Zygote

    App->>AMS: startActivity()
    AMS->>ATMS: startActivityAsUser()
    ATMS->>AS: obtainStarter().execute()
    AS->>ATS: resolveIntent()
    ATMS->>Zygote: fork new process
    Zygote-->>ATMS: process started
    ATMS-->>App: result
```

**状态图**（`stateDiagram-v2`）用于生命周期与状态机描述：

```mermaid
stateDiagram-v2
    [*] --> INITIALIZING
    INITIALIZING --> RESUMED : launch
    RESUMED --> PAUSED : pause
    PAUSED --> STOPPED : stop
    STOPPED --> RESUMED : restart
    STOPPED --> DESTROYED : destroy
    DESTROYED --> [*]
```

图表旨在提供直观的概览。它们始终伴有解释细节的叙述性文字。您无需 Mermaid 渲染器即可理解本书，但若能渲染图表，则其用处更大——绝大多数现代 Markdown 查看器与文档工具都原生支持 Mermaid。

### 交叉引用记法

交叉引用使用 `§` 符号后跟章节号：

| 记法 | 含义 |
|------|------|
| `§9` | 第 9 章（Binder） |
| `§9.3` | 第 9 章第 3 节 |
| `§22.3` | 第 22 章第 3 节 |
| `§A` | 附录 A |

当作为辅助指示出现时，交叉引用以括号形式呈现：

> 事务被序列化到一个 `Parcel`（§9.3）中，并通过内核驱动（§9.5）进行派发。

当交叉引用的内容是必不可少的材料时，会以直接引用的形式出现：

> 在继续之前，请确保您已理解 §9.3 中描述的 Binder 事务模型。

### 术语

以下术语在本书中具有特定含义：

| 术语 | 含义 |
|------|------|
| **AOSP** | Android 开源项目（Android Open Source Project）—— 开源代码库 |
| **Framework** | 位于 `frameworks/base/` 的 Java/Kotlin 层 |
| **系统服务（System services）** | 运行在 `system_server` 进程中的 Java 服务 |
| **原生服务（Native services）** | 运行在各自进程中的 C++ 服务（如 SurfaceFlinger） |
| **HAL** | 硬件抽象层（Hardware Abstraction Layer）—— 框架与硬件之间的接口 |
| **Binder** | Android 的进程间通信（IPC）机制，包括驱动、用户空间库与 AIDL 工具链 |
| **ART** | Android 运行时（Android Runtime）—— 执行应用程序代码的虚拟机 |
| **AIDL** | Android 接口定义语言（Android Interface Definition Language）—— 用于定义 Binder 接口 |
| **HIDL** | HAL 接口定义语言（HAL Interface Definition Language）—— 早期的 HAL 接口定义 |
| **SoC** | 片上系统（System on Chip）—— 处理器与集成组件 |
| **CDD** | 兼容性定义文档（Compatibility Definition Document）—— Android 兼容性要求 |
| **CTS** | 兼容性测试套件（Compatibility Test Suite）—— 验证 CDD 合规性的测试 |
| **VTS** | 供应商测试套件（Vendor Test Suite）—— 验证 HAL 合规性的测试 |
| **GKI** | 通用内核映像（Generic Kernel Image）—— Google 统一 Android 内核的成果 |
| **Mainline** | Project Mainline（主线项目）—— 通过 APEX/APK 模块实现的可更新系统组件 |
| **pKVM** | 受保护的内核虚拟机（Protected Kernel-based Virtual Machine）—— Android 的虚拟机监控器（hypervisor） |
| **TEE** | 可信执行环境（Trusted Execution Environment）—— 隔离的安全处理环境 |
| **DRM/KMS** | 直接渲染管理器 / 内核模式设置（Direct Rendering Manager / Kernel Mode Setting）—— Linux 显示子系统 |

### 代码讨论中的缩写

在代码讨论中，以下缩写用于经常引用的组件：

| 缩写 | 全称 |
|------|------|
| **AMS** | `ActivityManagerService` |
| **ATMS** | `ActivityTaskManagerService` |
| **WMS** | `WindowManagerService` |
| **PMS** | `PackageManagerService` |
| **SF** | `SurfaceFlinger` |
| **HWUI** | 硬件 UI 渲染库 |
| **BQ** | `BufferQueue` |
| **DMS** | `DisplayManagerService` |
| **IMS** | `InputManagerService` |
| **NBS** | `NativeBridgeService` |

### 提示标记

正文中常用以下提示形式来标记需要注意的特定内容：

> **注意**：补充说明，增添上下文或阐明细微之处。对于理解正文并非必需，但有助于更深入理解。

> **重要**：对于正确理解至关重要的信息。若误解此点，可能会导致后续章节出现困惑。

> **警告**：陷阱、常见错误或违反直觉的行为。请特别留意这些内容。

> **历史记录**：关于某项设计为何如此的背景信息，通常涉及遗留决策或向后兼容性约束。理解历史有助于解释那些不如此便显得随意的设计。

> **性能说明**：与系统性能相关的信息，包括关键路径、延迟敏感代码与优化策略。

### Shell 会话

Shell 命令中，`$` 提示符代表用户命令，`#` 代表 root 命令。输出内容无提示符显示：

```bash
$ adb shell dumpsys window displays
Display: mDisplayId=0
  init=1080x2400 base=1080x2400 cur=1080x2400 app=1080x2244 rng=1080x1017-2400x2337
```

多行命令使用反斜杠续行：

```bash
$ source build/envsetup.sh && \
    lunch aosp_cf_x86_64_phone-trunk_staging-userdebug && \
    m -j$(nproc)
```

### 构建与运行时目标

除非特别说明，构建示例均面向 Cuttlefish x86_64 虚拟设备：

```bash
$ lunch aosp_cf_x86_64_phone-trunk_staging-userdebug
```

在讨论架构特定行为时（尤其是第 19 章、第 54 章与第 57 章），会明确给出相关目标。所引用的三个主要架构目标为：

- `aosp_cf_x86_64_phone-trunk_staging-userdebug` —— x86_64，主要开发目标
- `aosp_cf_arm64_phone-trunk_staging-userdebug` —— ARM64，主要生产架构
- `aosp_riscv64-trunk_staging-userdebug` —— RISC-V 64 位，新兴架构

### 源码导航建议

AOSP 源码树极其庞大，但掌握一些策略可使导航更易管理：

**熟悉主要目录。** 最重要的顶层目录如下：

| 目录 | 内容 |
|------|------|
| `frameworks/base/` | 核心框架：服务、核心库、UI 工具包 |
| `frameworks/native/` | 原生框架：Binder、SurfaceFlinger、传感器服务 |
| `frameworks/libs/` | 框架库：二进制转译、原生桥接支持 |
| `system/core/` | 核心系统：init、adbd、logd、libcutils |
| `art/` | Android 运行时：编译器、垃圾回收器、解释器 |
| `bionic/` | C 库、动态链接器、数学库 |
| `packages/` | 系统应用：Settings、SystemUI、Launcher3 |
| `hardware/interfaces/` | AIDL/HIDL HAL 接口定义 |
| `build/` | 构建系统：Soong、Make、Kati 集成 |
| `kernel/` | 内核源码与预构建文件 |
| `external/` | 第三方库与工具 |

**使用 Android 代码搜索。** `cs.android.com` 在线工具提供跨 AOSP 源码的全文搜索、交叉引用与调用层次分析。在初步探索阶段，它往往比本地 `grep` 更快。

**跟踪 Binder 接口。** 当需跨越进程边界追踪某项功能时，首先找到 AIDL 接口定义。它展示了客户端与服务端之间的确切约定，从而能轻松找到实现的两侧。

**阅读服务注册代码。** 大多数系统服务在 `SystemServer.java` 中注册自身。注册顺序揭示了依赖关系，并可帮助你发现原本未知的服务。
## 在开始之前

Android 开放源代码项目（AOSP）是一个活的代码库（codebase）。当你读到这句话时，源代码已经发生了变化。方法已被重构。类已被移走。新的子系统被添加，旧的子系统被弃用。

这便是这项事业的本性。一本关于活的代码库的书，在某种意义上，是一张快照（snapshot）——对移动目标的精细摄影。但本书的价值并不在于具体的行号或确切的方法签名，而在于对*架构的理解（architectural understanding）*：那些即使在实现细节演化时，也保持稳定的模式、设计决策和结构关系。

学习了架构，你就能驾驭任何版本的源代码。理解了系统为何如此设计，你就能在未曾见过的代码中，预判出该去哪里寻找答案。

让我们开始吧。