# 附录 B：术语表

AOSP 及本书中使用的主要术语、缩写和子系统名称的字母顺序参考。

---

**ABI（Application Binary Interface，应用二进制接口）**
: 编译后代码与操作系统之间的底层接口约定，为特定架构（如 arm64、x86_64、riscv64）指定调用约定、数据布局和系统调用号。

**ADB（Android Debug Bridge，Android 调试桥）**
: 用于通过 USB 或 TCP 与 Android 设备通信的命令行工具和守护进程。提供 shell 访问、文件传输、应用安装和调试功能。

**AIDL（Android Interface Definition Language，Android 接口定义语言）**
: 用于定义进程间 IPC 契约的接口描述语言。从 Android 12+ 开始，现代 AIDL 取代了用于 HAL 接口的 HIDL，并支持 Java 和 C++ 后端。

**AMS（ActivityManagerService，活动管理器服务）**
: 负责管理应用进程、执行权限以及与 ATMS 协调活动生命周期的系统服务。位于 `system_server` 中。

**ANR（Application Not Responding，应用无响应）**
: 当应用主线程阻塞时间过长（输入事件 5 秒，广播接收器 10 秒）时触发的系统对话框。由 AMS 监控并强制执行 ANR 超时。

**AOT（Ahead-Of-Time compilation，预先编译）**
: 在执行前将 DEX 字节码编译为本机机器码，由 `dex2oat` 执行。生成的 OAT 文件存储在磁盘上，以加快冷启动速度。

**APEX（Android Pony EXpress）**
: 用于可更新系统组件（Mainline 模块）的文件格式和安装机制。APEX 是一个类 zip 容器，包含文件系统映像、清单和签名，由 `apexd` 管理。

**ART（Android Runtime，Android 运行时）**
: 执行 Android 应用程序的托管运行时。在 Android 5.0 中取代 Dalvik。结合了 AOT 编译、JIT 编译和带有并发垃圾回收器的解释器。

**ATMS（ActivityTaskManagerService，活动任务管理器服务）**
: 管理活动任务栈、返回栈导航和多窗口模式的系统服务。在 Android 10 中从 AMS 分离出来，以将任务管理与进程管理分开。

**AVB（Android Verified Boot，Android 验证启动）**
: 一种信任链机制，使用加密签名验证每个启动分区的完整性。也称为 `vbmeta`；由引导加载程序和 `fs_mgr` 强制执行。

**AVF（Android Virtualization Framework，Android 虚拟化框架）**
: 支持 Android 上硬件隔离虚拟机的框架。包含虚拟化服务、pKVM 管理程序和 Microdroid 客户操作系统。于 Android 13 中引入。

**Binder**
: Android 的主要 IPC 机制。一个内核驱动程序（`/dev/binder`）与用户空间库相结合，在进程之间提供面向对象的同步远程过程调用，并具有内置的引用计数和死亡通知功能。

**Bionic**
: Android 的自定义 C 库，取代 glibc。包括 `libc`、`libm`、`libdl` 和动态链接器（`linker64`）。针对大小、安全性（MTE 支持）和 Android 特定功能（系统属性）进行了优化。

**BLAST**
: SurfaceFlinger 的代号（源代码仅将其拼写为「Buffer State Layer」路径；无官方缩写扩展）。SurfaceFlinger 中现代缓冲区提交路径，取代了传统的 BufferQueue 模型。通过 `BLASTBufferQueue` 将缓冲区提交与 SurfaceFlinger 事务相结合，实现原子同步更新。

**Blueprint**
: Soong 使用的构建描述语言。`Android.bp` 文件使用类似 JSON 的声明式语法来定义模块（库、二进制文件、APK、APEX 包）。

**BufferHub（遗留/已移除）**
: 以前用于进程间零拷贝缓冲区共享的系统，与旧的 VR 和低延迟显示路径相关。在现代 AOSP 中已有效移除（`libui` 头文件已不存在，VR 支持也已消失）；此处列出仅因为旧参考资料仍提及它。

**BufferQueue**
: 用于在进程间共享图形缓冲区的生产者-消费者队列。生产者（应用）出列/入列缓冲区；消费者（SurfaceFlinger）获取/释放缓冲区。正在被 BLASTBufferQueue 取代。

**CDM（CompanionDeviceManager，配套设备管理器）**
: 管理 Android 设备与配套设备（手表、耳机等）之间关联的系统服务，提供发现、配对和权限委托功能。

**Choreographer**
: 在 Java 端协调绘制、动画和输入回调，使其与显示 VSYNC 信号同步的协调器。是 Android UI 渲染循环的心跳。

**CTS（Compatibility Test Suite，兼容性测试套件）**
: 设备制造商必须通过的大量测试套件，以认证 Android 兼容性。测试涵盖 API 行为、权限、安全和平台功能。

**Cuttlefish**
: Google 的可配置虚拟 Android 设备，专为基于云的测试和开发而设计。在带有 KVM 的 Linux 上运行，提供比传统模拟器更逼真的虚拟设备。

**DEX（Dalvik Executable，Dalvik 可执行文件）**
: Android 应用程序的字节码格式。`.dex` 文件包含编译后的 Java/Kotlin 代码，采用基于寄存器的指令集，针对内存受限设备进行了优化。

**DisplayContent**
: WMS 的容器，代表单个逻辑显示器的所有窗口状态。保存特定显示器的窗口层次结构、策略和配置。

**DMA-BUF**
: 用于在设备和用户空间之间共享缓冲区的 Linux 内核框架。在 Android 图形栈中广泛用于 GPU、显示、摄像头和视频硬件之间的零拷贝共享。

**DRM/KMS（Direct Rendering Manager / Kernel Mode Setting，直接渲染管理器/内核模式设置）**
: Linux 内核图形子系统。KMS 处理显示模式设置和页面翻转；DRM 管理 GPU 命令提交。HWC HAL 通常包装 DRM/KMS。

**EGL**
: OpenGL ES 与本机窗口系统之间的接口。管理显示连接、渲染上下文和表面。Android 的 EGL 实现位于 `libEGL.so` 中。

**Fastboot**
: 用于将固件映像刷写到 Android 设备的协议和工具。在操作系统启动前于引导加载程序中运行，提供对分区的底层访问。

**GKI（Generic Kernel Image，通用内核映像）**
: Google 维护的内核二进制文件，为供应商内核模块提供稳定的 ABI（KMI）。是 Project Treble 内核模块化工作的一部分。

**Goldfish**
: 传统的 Android 模拟器虚拟设备平台。以最初的基于 QEMU 的虚拟硬件命名。在云测试中正逐渐被 Cuttlefish 取代。

**Gralloc（Graphics Allocator，图形分配器）**
: 负责在设备内存中分配图形缓冲区的 HAL。分为 `allocator`（分配）和 `mapper`（CPU 映射）接口。

**GTS（Google Test Suite，Google 测试套件）**
: Google 运行的专有测试套件，用于验证认证设备上的 GMS（Google Mobile Services，Google 移动服务）集成。与开源 CTS 不同。

**HAL（Hardware Abstraction Layer，硬件抽象层）**
: Android 框架与硬件特定驱动代码之间的标准化接口。HAL 将供应商实现在稳定接口（AIDL 或遗留 HIDL）之后隔离开来。

**HIDL（HAL Interface Definition Language，HAL 接口定义语言）**
: 用于随 Project Treble（Android 8.0）引入的 HAL 的接口定义语言。从 Android 12+ 开始，正被用于 HAL 的 AIDL 取代。

**HWC（Hardware Composer，硬件合成器）**
: 驱动显示合成的 HAL。SurfaceFlinger 将图层合成委托给 HWC，由 HWC 决定使用专用硬件覆盖平面还是回退到 GPU 合成。

**HWUI**
: Android 的硬件加速 2D 渲染库。通过基于 Skia 的显示列表架构，将 `Canvas` 绘制命令转换为 GPU 操作。运行在专用的 `RenderThread` 上。

**IME（Input Method Editor，输入法编辑器）**
: 软件键盘和文本输入框架。IME 是一种特殊服务，提供用于文本输入的窗口，由 `InputMethodManagerService` 管理。

**InputFlinger**
: 负责从内核（`/dev/input/`）读取输入事件、处理它们并通过 `InputDispatcher` 分派到正确窗口的本机服务。

**Intent**
: Android 用于向组件请求操作的消息传递对象。Intent 可以启动活动、服务或广播事件，并由 `PackageManagerService` 根据注册的 intent 过滤器进行解析。

**ION**
: 一个遗留的 Android 特定内存分配器，用于在硬件组件之间共享缓冲区。在现代内核中已被上游的 DMA-BUF heaps 框架取代。

**JIT（Just-In-Time compilation，即时编译）**
: 对频繁执行的 DEX 字节码进行运行时编译，生成本机机器码。ART 的 JIT 编译器使用性能分析数据识别热点方法，在启动速度和峰值性能之间取得平衡。

**JNI（Java Native Interface，Java 本机接口）**
: 用于 Java/Kotlin 托管代码与本机 C/C++ 代码之间调用的标准接口。ART 实现了具有快速路径优化的 JNI，并管理托管栈与本机栈之间的转换。

**Kleaf**
: 基于 Bazel 的内核构建系统，取代了传统的 shell 脚本构建。提供封闭构建、缓存以及与 AOSP 构建系统的更好集成。

**KMI（Kernel Module Interface，内核模块接口）**
: GKI 内核与供应商提供的内核模块之间的稳定 ABI。允许内核和供应商模块独立更新而不会破坏兼容性。

**LLNDK（LL-NDK）**
: 平台和供应商分区均可使用的一组低级 NDK 库。包括 `libc`、`libm`、`liblog`、`libbinder_ndk` 等。在 Android 版本之间保持稳定。

**LMKD（Low Memory Killer Daemon，低内存杀手守护进程）**
: 一个用户空间守护进程，监控内存压力（通过 PSI）并杀死后台进程以防止 OOM 情况。取代了遗留的内核内 lowmemorykiller。

**Looper**
: `Handler` 和 `MessageQueue` 底层的本机事件循环机制。一个 `Looper` 轮询文件描述符（包括 Binder）并分发消息。每个拥有 `Handler` 的线程都有一个 `Looper`。

**Mainline**
: Google 的一项举措，通过 Google Play（以 APEX 或 APK 模块的形式）独立于完整 OTA 更新交付核心 OS 组件的更新。涵盖约 30+ 个模块，包括 Wi-Fi、蓝牙、媒体、DNS 等。

**Microdroid**
: 在 pKVM 虚拟机内使用的最小化基于 Android 的客户操作系统。包含精简的内核、init 和有效负载运行时，用于在 AVF 内运行隔离的工作负载。

**MTE（Memory Tagging Extension，内存标记扩展）**
: ARM 硬件特性，用元数据标记内存分配以检测释放后使用和缓冲区溢出错误。Bionic 和内核在兼容硬件上支持 MTE。

**NDK（Native Development Kit，本机开发工具包）**
: 允许开发者用 C/C++ 编写 Android 应用部分内容的一组工具、头文件和库。NDK 提供了在 Android 版本之间保证稳定的 API 面。

**NNAPI（Neural Networks API，神经网络 API）**
: Android 用于机器学习推理的硬件抽象 API。通过 `neuralnetworks` HAL 将计算委托给加速器（GPU、DSP、NPU）。

**OAT**
: `dex2oat` 生成的文件格式，包含 AOT 编译的本机代码以及原始 DEX 字节码。OAT 文件是 ART 在运行时加载的 ELF 二进制文件。

**OTA（Over-The-Air update，无线更新）**
: 通过无线方式交付系统更新的机制。Android 支持 A/B（无缝）和 Virtual A/B 更新策略，并采用 dm-snapshot 压缩。

**Parcel**
: Binder 用于跨进程边界编组数据的序列化容器。支持基本类型、`IBinder` 引用、文件描述符和 `Parcelable` 对象。

**pKVM（Protected Kernel-based Virtual Machine，基于保护内核的虚拟机）**
: 集成到 Android 内核中的管理程序，提供硬件隔离的虚拟机。AVF 的基础，在 ARM64 上以 EL2 运行以强制内存隔离。

**PMS（PackageManagerService，包管理器服务）**
: 负责安装、卸载和查询包的系统服务。维护包数据库，解析 intent，并管理权限。

**PSI（Pressure Stall Information，压力停滞信息）**
: Linux 内核机制，报告任务因等待 CPU、内存或 I/O 资源而停滞的时间百分比。LMKD 使用 PSI 做出杀死决策。

**RenderEngine**
: SurfaceFlinger 的 GPU 合成后端。使用 Skia（GL 或 Vulkan）合成 HWC 无法在硬件中处理的图层。取代了传统的基于 GLES 的 RenderEngine。

**RenderThread**
: 每个 Android 进程中执行 GPU 绘制命令的专用线程。将 GPU 工作与主（UI）线程解耦，允许 UI 线程在 GPU 完成当前帧时开始下一帧。

**RRO（Runtime Resource Overlay，运行时资源叠加）**
: 一种在运行时无需修改原始 APK 即可在现有包之上叠加资源（布局、字符串、可绘制对象）的机制。用于主题化和 OEM 定制。

**SELinux（Security-Enhanced Linux，安全增强型 Linux）**
: Android 上强制执行的强制访问控制（MAC）系统。每个进程和文件都有安全上下文；`sepolicy` 规则定义允许的交互。Android 在强制模式下使用 SELinux。

**Skia**
: Android 中使用的 2D 图形库。提供 `Canvas` 绘制操作、文本渲染、图像解码和 PDF 生成。后端包括 OpenGL、Vulkan（Ganesh）和下一代 Graphite。

**Soong**
: Android 的构建系统，处理 `Android.bp` 文件（Blueprint 语法）以生成 Ninja 构建规则。对于大多数模块，取代了传统的基于 Make 的构建。

**SurfaceFlinger**
: Android 的系统合成器。接收来自应用程序和系统 UI 的缓冲区，合成它们（通过 HWC 和/或 GPU），并将最终帧呈现到显示器。

**SystemUI**
: 始终运行的 Android 系统应用程序，提供状态栏、通知栏、快速设置、锁屏、导航栏、音量对话框和其他系统界面元素。

**TEE（Trusted Execution Environment，可信执行环境）**
: 与主 OS 隔离的安全处理环境。Android 使用 TEE（通常是 ARM TrustZone）进行 Keymaster/Keymint、Gatekeeper 和生物特征模板存储。

**Tombstone**
: 当本机进程崩溃时生成的崩溃转储文件。包含寄存器状态、回溯、内存映射和其他诊断信息。存储在 `/data/tombstones/` 中。

**TradeFed（Trade Federation）**
: Android 的测试框架，用于运行 CTS、VTS 和其他测试套件。管理设备分配、测试执行、结果收集和报告。

**Treble**
: Google 的 Android 架构倡议（Android 8.0+），旨在将平台框架与供应商特定的 HAL 实现分离。通过解耦供应商分区实现更快的 OS 更新。

**Trusty**
: Google 的开源 TEE 操作系统。与 Android 一起在安全世界中运行，并托管用于密钥管理、DRM 和安全 UI 的可信应用程序。

**VDEX**
: 一种文件格式，存储原始 DEX 字节码和验证元数据，与 OAT 文件一起。允许 ART 在无需原始 APK 的情况下重新验证和重新优化 DEX 代码。

**VDM（VirtualDeviceManager，虚拟设备管理器）**
: 创建和管理具有自己显示器、输入、传感器和音频的虚拟设备的系统服务。用于多设备体验和流媒体。

**VINTF（Vendor Interface，供应商接口）**
: 描述供应商分区与平台分区之间接口的兼容性框架。`VINTF` 清单声明设备提供哪些 HAL 以及框架需要哪些 HAL。

**VNDK（Vendor NDK，供应商 NDK）**
: 供应商 HAL 实现可使用的框架共享库集合。VNDK 快照确保供应商代码针对已知的库版本集运行。

**VSYNC（Vertical Synchronization，垂直同步）**
: 用于同步整个图形流水线渲染的显示刷新信号。Choreographer、SurfaceFlinger 和 HWC 都围绕 VSYNC 事件进行协调。

**VTS（Vendor Test Suite，供应商测试套件）**
: 验证供应商 HAL 实现与其接口契约的测试套件。确保平台分区与供应商分区之间的 Treble 兼容性。

**Vulkan**
: 一种低开销、跨平台的 3D 图形 API。Android 支持 Vulkan 作为 OpenGL ES 的替代方案，提供对 GPU 资源、命令缓冲区和同步的显式控制。

**WMS（WindowManagerService，窗口管理器服务）**
: 管理窗口放置、z 顺序、转换和输入焦点的系统服务。与 SurfaceFlinger 密切协作以控制屏幕上可见的内容。

**Zygote**
: 所有 Android 应用程序进程从其分叉的父进程。预加载常用类和资源，以便新应用进程通过写时复制内存共享快速启动。

---

> **交叉引用**：术语在各自主要主题领域对应的章节中有详细讨论。另请参阅**附录 A** 了解关键源文件的位置。