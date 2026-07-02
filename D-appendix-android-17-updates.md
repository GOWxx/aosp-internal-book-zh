# 附录 D：Android 17 更新

本附录总结了 Android 16（`android-16.0.0_r4` 标记）与 Android 17（`android17-release` 分支）之间的重要平台变化。其内容源于对两个版本进行按仓库对比（per-repository diff），并经 Android 17 源码树验证。重点介绍新项目、新代码模块及架构变更；`external/*` 依赖仅在其集成方式相关时提及，常规错误修复和版本号提升则予以省略。若某项变更在 17 中仍处于标志控制（flag-gated）或仅搭好框架但未默认启用（scaffolded-but-not-default）状态，则会特别说明。
## D.1 如何阅读本附录

本附录按书籍所属「部分（Part，即子系统）」及章节顺序组织。在每个 Part 内部，变更按以下类别分组：**New projects（新项目）**（新增顶级仓库）、**New modules（新模块）**（现有仓库内的新代码模块、APEX 包或 HAL 包）、**Architecture changes（架构变更）**（结构性重写）以及 **Notable integrations（值得注意的集成）**（新模块或外部组件如何接入平台）。每项说明均引用真实的 AOSP 路径，末尾的 **Key Source Files Reference（关键源文件参考）** 表（D.16）汇总了每个 Part 的突出文件。
## D.2 内核与启动

Android 17 将 USB 配件处理剥离到自己的顶级仓库中，将基于快照的 OTA 迁移至用户空间块设备（UBLK）后端，并发布了首个 `android17-6.18` GKI 配置。此外，init 第一阶段挂载路径也完成了将 Android 特有逻辑与 Microdroid 的分离。

### 新项目

**`system/usb` (`platform/system/usb`)** 是一个全新的顶级仓库，存放 USB 协议栈的用户空间组件。其首个成员是 `aoad`，一个实现 **Android 开放配件（AOA）**协议的用户空间守护进程，该协议以往位于内核的 `f_accessory` USB 函数驱动中。该仓库包含：

- 一份 AIDL 契约 `android.hardware.usb.aoa` (`system/usb/aoa/aidl/android/hardware/usb/aoa/IUsbAoa.aidl`)，暴露了 `openAccessory()`、`openAccessoryForInputStream/OutputStream()`、`getMaxPacketSize()`、`getAccessoryStrings()`、`getInitializationStatus()` 和 `isStartRequested()` 等接口。客户端（如 `UsbDeviceManager`）通过调用 `getInitializationStatus()` 确认用户空间 AOA 路径是否健康。
- 守护进程本身（`system/usb/aoa/daemon/main.cpp`），注册了 `aoad` Binder 服务，以及 `UsbAoaService.cpp`、`VendorControlRequestMonitor.cpp` 和 `AccessoryLegacyBridgeThread.cpp`（根据 `system/usb/aoa/daemon/Android.bp` 编译进 `libaoad_core`）。

架构上的变化是从内核 gadget 函数迁移到 **FunctionFS (FFS) + 用户空间**模型：`VendorControlRequestMonitor`（`system/usb/aoa/daemon/VendorControlRequestMonitor.h`）打开 FFS 控制端点 `ep0`，通过 epoll 等待并解码 AOA 供应商控制请求（`ACCESSORY_GET_PROTOCOL=51`、`..._SEND_STRING=52`、`..._START=53`，HID 请求 `54..57`、`..._SET_AUDIO_MODE=58`）完全在用户空间中完成。HID-over-AOA 被桥接到 `/dev/uhid`。该守护进程默认关闭，仅在选择启用时启动。

用户空间 AOA 守护进程启动门控

```mermaid
flowchart TD
    PROP["property ro.usb.userspace.aoa.enabled=true"] --> START["init starts aoad (class late_start)"]
    START --> FFS["VendorControlRequestMonitor opens FunctionFS ep0"]
    FFS --> EPOLL["epoll loop decodes AOA control requests"]
    EPOLL --> HID["bridge HID requests to /dev/uhid"]
    EPOLL --> DATA["openAccessory() returns bulk data fd to clients"]
    START --> SVC["registers Binder service aoad"]
    SVC --> UDM["UsbDeviceManager queries getInitializationStatus()"]
```

`system/usb/aoa/daemon/aoad.rc` 声明了 `service aoad /system/bin/aoad`，`disabled`，仅在 `on property:ro.usb.userspace.aoa.enabled=true` 时启动，以 `user system` 身份运行，所属组为 `system usb uhid`，安全标签为 `u:r:aoad:s0`。另有一个 `cc_fuzz` 目标（`aoad_fuzzer`）用于对特权面进行模糊测试。

### 架构变更

**OTA 快照迁移至 UBLK 后端（`system/core` + `system/update_engine`）。** 此前由 `snapuserd` 通过内核 `dm-user` 设备提供的虚拟 A/B 快照合并，现在可以基于 **UBLK**（用户空间块驱动）运行。第一阶段 init 在启动时选择模式：`system/core/init/first_stage_mount_android.cpp` 调用 `sm->UpdateUsesUblk()`，然后调用 `LaunchFirstStageSnapuserd(use_ublk)` 并初始化 `/dev/block/ublkb*` / `/dev/ublk*` misc 设备。新增的清单字段 `disable_ublk`（`system/update_engine/update_metadata.proto:385-387`）允许 OEM 在已配置 UBLK 的设备上强制使用 dm-user。双方都移除了旧的 `system snapuserd` 代码路径和 `ro.virtual_ab.userspace.snapshots.enabled` 风格的属性。

**update_engine COW/压缩更新。** Android 17 为 REPLACE 操作增加了 **zstd 压缩**（附带 `zstd_extent_writer` 单元测试），以及一个禁用 REPLACE 压缩的标志。它还移除了 squashfs 支持和 retrofit 动态分区逻辑，删除了 `SnapshotMergeStats`，并在使用后不再保存清单字节/释放清单分区内存，以降低峰值内存占用。大型补丁现在写入文件并通过 fd 应用，而非保存在内存中。

**第一阶段 init：Microdroid 与 Android 的分离。** 第一阶段挂载逻辑被重构，使得 Android 特有的挂载不再编译进 Microdroid（反之亦然）：`system/core/init/first_stage_mount_android.cpp/.h` 和 `first_stage_mount_microdroid.cpp` 现在与共享的 `first_stage_mount.cpp` 并列，`FirstStageMount` 虚拟基类被移除，第二阶段 init 不再引入第一阶段挂载/主流程。

**其他 init/启动变更。** 重新设计的 **启动监视器（boot monitor）** 已落地，尽管在此周期再次撤回了默认启用。启动分析新增了 `ro.boottime.event.*` 属性和更丰富的 bootchart 捕获（通过内核命令行进行早期 bootcharting、完整命令行捕获、从 `/proc/cpuinfo` 检测 CPU 模型）。Init 现在将关机原因传递给内核（重启时），增加了长按电源键的重启原因，挂载了 `securityfs`，并在 TPM 已被清除时移除了交互式 FDR 提示。`ueventd` 新增了 sysfs 属性规范中的通配符匹配，并且可以在完整 APEX 集就绪之前从引导 APEX 中获取固件。

**ION 分配器已移除（仅限 dma-buf heaps）。** `BufferAllocator`（`system/memory/libdmabufheap/BufferAllocator.cpp`）现在仅从 `/dev/dma_heap/*` 进行分配；旧的 ION 路径（`system/memory/libion`）被精简为已弃用的无操作存根，因此 DMA-buf heaps 成为唯一的图形/媒体缓冲区分配器。

**构建时只读的 AOSP 源码树。** Soong 现在在沙盒构建期间将检出目录挂载为只读：`SandboxConfig.SrcDirMountFlag()` 返回 `-R`（`build/soong/ui/build/sandbox_config.go`），因此构建操作无法写回源码树，所有生成输出都限定在 `out/` 目录中。

**内存限制器系统服务。** 新增的 `MemoryLimiter` 服务（`frameworks/base/services/core/java/com/android/server/am/MemoryLimiter.java`，JNI `com_android_server_am_MemoryLimiter.cpp`，标志 `memory_limiter_enable`）对应用 UID 应用 cgroup-v2 每个进程限制，在 `memory.high` 处进行软节流，并杀死匿名内存与交换空间总和超过预算的进程；它补充了系统范围的 `mmd` 交换守护进程和供应商进程范围的 `pmgd`（见 D.7）。

### 值得注意的集成

- **GKI 内核：首个 `android17-6.18` 配置。** `kernel/configs` 新增了针对 Linux 6.18 GKI 内核的 `android17-6.18` 分支，同时清理了 Android R 配置，并刷新了 OGKI 已批准构建列表和 `kernel-lifetimes.xml`。
- **init/fastboot/recovery 共享的 OTA 头文件。** `libupdate_engine_headers` 被导出，以便 `init`、`fastboot` 和 recovery 的 `libinstall` 能够找到 `file_descriptor.h`（位于 `system/core` 和 `bootable/recovery` 中），从而加强了 OTA 引擎与向其提供输入的启动/recovery 工具之间的耦合。
- **Recovery（`bootable/recovery`）。** 引入了 F2FS `packed_ssa` 支持、`MISC_KCMDLINE` 中的 `binder=c` 位，以及可配置的 `recovery_ui` 图形超时。
## D.3 底层基础（Native Foundation）

Android 17 的底层部分主要围绕两个重点：规模更大的 AIDL HAL 层（`hardware/interfaces` 中有 820 个提交，新增框架兼容性矩阵及多项设备合约），以及动态二进制翻译器 berberis 的结构性成熟（439 个提交），它从仅支持 riscv64-on-x86_64 发展为支持多来宾（multi-guest）引擎，并初步加入 arm64 支持。bionic 和 libcore 则通过页大小/内存标记强化（page-size/memory-tagging hardening）以及面向 jdk-25 的 OpenJDK 升级来完善这一层。

### 新项目（New projects）

本部分没有新增完全独立的代码仓库。值得注意的添加包括 `hardware/interfaces` 内的新 *HAL 包* 以及 berberis 内的新 *子目录*（将在“新模块”和“架构变更”中说明）。

### 新模块（New modules）

在 `hardware/interfaces` 中交付并在 Android 17 框架兼容性矩阵 `compatibility_matrices/compatibility_matrix.202704.xml`（FCM `level="202704"`）中声明的新 AIDL HAL 合约：

- **运动上下文 HAL（Motion Context HAL）** — `hardware/interfaces/motioncontext/aidl/android/hardware/motioncontext/` 定义了 `IMotionContext`、`IMotionContextClient`、`IMotionContextCallback`，以及 `MotionState`、`MotionEvent`、`MotionSubscription`、`EventDeliveryReason`：一种基于订阅的设备运动状态流，供框架客户端使用。
- **NPU HAL** — `hardware/interfaces/npu/aidl/android/hardware/npu/` 新增了 `IScheduling` 和 `ISchedulingCallback`，附带 `SchedulingConfig`、`WorkInfo`、`StartReason`、`EndReason`、`Uuid`。根据 `npu/README.md`，第一版允许 Android 向神经处理单元（NPU）通知应用优先级（0-1000，0 为最优先），并在 NPU 工作开始/结束时接收回调。
- **`libwrapfd`（`system/memory/libwrapfd`）** — 一个基于新 `/dev/wrapfd` 内核驱动的新 Rust/LLNDK 库（`rust/lib.rs`、`cc_library_shared libwrapfd`）。它封装一个现有的文件描述符（fd），并控制其 `mmap` 方式：`wrapfd_driver_wrap()` 固定一个 `PROT_READ`/`PROT_WRITE`/`PROT_NONE` 掩码，通过 ioctl 查询状态和获取/释放所有权。它通过 `apex_available` 提供给 `com.android.npumanager`，用于支持 NPU 缓冲区保护。
- **安全执行环境（Secure Execution Environment, SEE）系列** — 一个庞大的新 `hardware/interfaces/security/see/` 目录树，均在 202704 矩阵中声明：
  - `security/see/hwcrypto/aidl/.../hwcrypto/` — `IHwCryptoOperations`、`IOpaqueKey`、`ICryptoOperationContext`（+`CryptoOperation`、`CryptoOperationSet`、`KeyPolicy`、`MemoryBufferParameter`）：使用不透明密钥句柄的 TEE 端加密操作接口。
  - `security/see/storage/aidl/.../storage/` — `ISecureStorage`、`IStorageSession`、`IDir`、`IFile`（+`CreationMode`、`Integrity`、`Availability`、`Filesystem`、`OpenOptions`）：一种防篡改/防回滚的安全文件系统合约。
  - `security/see/devicestate/.../IDeviceState`、`security/see/authmgr/` 和 `security/see/ext/.../ITrustedHalExt.aidl` — 一个扩展点，允许从 SEE 访问受信任的 HAL。
- **现有 HAL 版本升级**：health AIDL V5（电池制造商/型号/最小设计电压）、Weaver V3、Bluetooth Audio V6（LE Audio 外设/广播接收器、基于 HDT 物理层的 LE Audio、ISO 参数更新）、Channel Sounding 新增（`UpdateChannelSoundingConfig`、`GetVelocity`）、wifi Proximity Ranging、USB `PortPartnerStatus`/`Bc12Type`，以及一个新的“时间戳 HAL”。

berberis 新增了一个 `cpu_emulation/` 总括模块（见下文），并将 riscv64 翻译器拆分为独立的库（`translator_riscv64`、`runtime_library`）。

### 架构变更（Architecture changes）

**berberis：从 riscv64 翻译器发展为多来宾、多层引擎。** Android 16 的代码树实质上仅支持 riscv64-on-x86_64。在 17 中，引擎重新组织到 `frameworks/libs/binary_translation/cpu_emulation/` 下，汇集了三个执行层级及共享基础设施：

- `cpu_emulation/interpreter/` — 第一层解释器（riscv64）。
- `cpu_emulation/lite_translator/` — 快速、低优化的 JIT（`lite_translator/riscv64_to_x86_64`）。
- `cpu_emulation/heavy_optimizer/` — 优化型 JIT（`heavy_optimizer/riscv64`），这是 17 周期的重点：实现了全局来宾上下文优化（global guest context optimization）并默认启用，同时为不可规约循环（irreducible loops）添加了 `LoopGuestContextOptimizer`，以及在 `LocalGuestContextOptimizer` 中处理寄存器生存期。
- 共享支持：`cpu_emulation/{decoder,assembler,backend/x86_64,code_gen_lib,intrinsics}/`。

arm64 来宾现已在整个代码树中搭建。新的架构目录出现在 `runtime/arm64/` 和 `runtime/arm64_to_x86_64/`、`guest_loader/arm64/`、`guest_state/arm64/`（包含 `get_cpu_state.cc`）、`guest_abi/arm64/`、`guest_os_primitives/arm64/`、`kernel_api/arm64/`，以及 `cpu_emulation/insn_tests/arm64/` 和内部映射目录（`intrinsics/riscv64_to_arm64/`、`code_gen_lib/arm64_to_x86_64/`、`arm64_to_all/`）。因此，尽管 `README.md` 仍然宣称仅支持 riscv64-on-x86_64，但 17 代码库已泛化抽象，可支持多个来宾 ISA。同一周期的运行时强化将翻译宿主栈（translation host stack）增加到 1 MB 并附带保护页（guard pages），同时添加了 `clone3` 系统调用模拟。

#### berberis 三层翻译流水线（riscv64 来宾，x86_64 宿主）

```mermaid
flowchart LR
  guest["riscv64 guest code<br/>(native_bridge)"] --> dec["cpu_emulation/decoder"]
  dec --> interp["interpreter<br/>(tier 0)"]
  dec --> lite["lite_translator<br/>(tier 1 fast JIT)"]
  dec --> heavy["heavy_optimizer<br/>(tier 2 global ctx opt)"]
  lite --> backend["backend/x86_64 + code_gen_lib"]
  heavy --> backend
  backend --> host["host x86_64 code"]
```

**AIDL 工具链。** `system/tools/aidl`（78 个提交）新增了 `@VersionSupport(version=N)` 接口注解，已在 `system/tools/aidl/aidl_language.cpp` 中注册（`AidlAnnotation::Type::VERSION_SUPPORT`），并通过 `AidlInterface::VersionSpecificCheckValid()` 和 `aidl_language.h:372` 中的 `GetVersionSupportVersion()` 强制执行——它将声明的版本固定到接口的实际版本。Rust 后端增加了 `no_std` 变体，Soong 规则逐步沙箱化，生成的代码中的 C++ 追踪现在默认关闭。

**VINTF。** `system/libvintf` 改动较少（8 个提交，无合约变更），但兼容性接口通过新的 `compatibility_matrix.202704.xml` FCM 以及下一个甜品版本（dessert release）的占位值向前推进。

### 值得注意的集成（Notable integrations）

- **bionic 内存/页大小强化。** 16 KB 页大小迁移持续进行：新增填充版 ELF 测试库、16 KB 向后兼容模式保护页（已添加后又回退）、以及 `RWX_MiddlePageProtection` 回归覆盖。动态链接器在链接器二进制文件中重新启用了只执行内存（XOM），添加了缺失的 BTI 指令/ELF 注释，并优化了 MTE 处理（仅对可读段调用 `get_tagged_address`）。字符串例程向可移植 SIMD 迁移（`strlen.cpp` 来自 psimd，x86_64 的 rustlib strlen 被 psimd 替换），同时优化了 `wmemset`/`wmemcpy`/`memccpy`。
- **libcore OpenJDK 升级。** libcore（205 个提交）从 `jdk-25.0.1-ga` 和 `jdk-25+26` 大规模引入——包括 `java.util.concurrent`（+`.locks`、`.atomic`）、`java.time.chrono`、`Character`、`ClassValue`、`Collections`、`Invokers`/`NamedParameterSpec`——以及 OpenJDK 21 的 3 个新 `String` API 方法。`libcore-openjdk-analyzer` 工具新增了 `OpenJDK 25` 条目，表明类库正朝着 JDK 25 跟进。
## D.4 原生服务与媒体

Android 17 的原生服务与媒体层在多个方面取得进展。SurfaceFlinger 为**进程外渲染（Out-of-Process Rendering，OOPR）** 增加了基础设施——一条共享内存渲染命令通道，让客户端可以记录绘制命令而非推送已完成缓冲区——同时还重构了多显示器模式设置路径。libbinder 增加了通用 netlink 诊断通道。在媒体方面，Codec2 为媒体 APEX 拆分出稳定的 NDK 编解码器表面（`libapexcodecs`），相机服务增加了多客户端*共享会话*模式，照片选择器（Photo Picker）增加了搜索和分类网格。

### 新模块

- **`libapexcodecs`——为媒体 APEX 提供的稳定 C2 编解码器 NDK。** `frameworks/av/media/module/libapexcodecs/include/apex/ApexCodecs.h` 定义了 C ABI（`ApexCodec_ComponentStore`、`ApexCodec_Component`、`ApexCodec_Buffer`，及 `ApexCodec_Component_create/start/flush/reset/process`，全部 `__INTRODUCED_IN(36)`），使得可更新的媒体（swcodec）APEX 能够跨越 APEX 边界暴露 Codec2 软组件。17 周期将真实解码器连接到其上（`C2ApexAacDec`、`C2ApexOpusDec`），并且 `Codec2Client` 学会了枚举和排序基于 ApexCodecs 的组件。
- **libgui 为 OOPR 提供的无锁 IPC 原语。** `frameworks/native/libs/gui/include/gui/` 下的一组新头文件——`RenderCommandBuffer{,Producer,Consumer}.h`，加上无锁构建块 `MagicRingBuffer.h`、`LocklessStaticQueue.h`、`LocklessTripleBuffer.h`、`LocklessQueue.h` 和 `RPointer.h`（用于共享内存的相对指针）——为下方的渲染命令通道提供支持。

### 架构变更

**SurfaceFlinger 进程外渲染（OOPR）。** 这是本周期最大的 SF 主题。客户端不再渲染到 `GraphicBuffer` 并排队，而是将 Skia 绘制操作记录到基于 ashmem 的 `RenderCommandBuffer` 中，由 SurfaceFlinger 在合成时重放。`RenderCommandBufferProducer`（`frameworks/native/libs/gui/include/gui/RenderCommandBufferProducer.h`）拥有 ashmem 的 `IpcRenderRegion`，暴露 `startRecording()`/`finishRecordingAndPostFrame()`，并通过新的 `SurfaceComposerClient::Transaction` 设置器附加到图层；批量上传通过无锁的 `MagicRingBuffer` 进行。SF 端支持添加了 `RenderResourceCache`（`frameworks/native/services/surfaceflinger/RenderResourceCache.{h,cpp}`）、合成着色器、用于同步的端到端 frameId，以及 OOPR 感知的统计信息。该路径位于 aconfig 标志之后；在 17 中，它是基础设施，并非默认渲染路径。

#### OOPR 渲染命令通道与经典缓冲区队列路径对比

```mermaid
flowchart LR
  subgraph client["Client process"]
    rec["RenderCommandBufferProducer<br/>(records Skia ops)"]
    bq["BufferQueue producer<br/>(renders to GraphicBuffer)"]
  end
  subgraph sf["SurfaceFlinger"]
    consumer["RenderCommandBuffer consumer<br/>+ RenderResourceCache"]
    comp["CompositionEngine"]
  end
  rec -->|"ashmem IpcRenderRegion (replay ops)"| consumer
  bq -->|"queue finished buffer"| comp
  consumer -->|"replay + draw"| comp
  comp --> hwc["HWComposer / display"]
```

**多显示器原子模式设置。** SF 重写了跨显示器的模式变更提交方式：新增显示命令模式设置实现和状态机、用于驱动原子模式设置的 `SurfaceControl` API（`gui: Plumb SurfaceControl API for atomic modeset`），以及通过标志门控的启用。相关的调度器工作将节奏选择器移至峰值 FPS 而非 vsync 速率。HIDL 电源已从 SF 中移除。

**libbinder 通用 netlink 报告。** 新增的 `frameworks/native/libs/binder/BinderNetlink.cpp` 打开一个通用 netlink 套接字连接到内核绑定器驱动程序的 `"binder"` 协议族，并消费异步报告：`BinderNetlink::open()/getReport()/readReport()` 解码 `BINDER_A_REPORT_ERROR` / `BINDER_A_REPORT_CONTEXT` 属性，为用户空间提供基于上下文的驱动程序侧绑定器错误诊断流。本周期还继续了 libbinder_rs 的 `no_std` 启用以及 RPC `IAccessor`/Parcel 性能清理，并且 SensorService 挂起冻结客户端的传感器事件。

**相机多客户端共享会话。** 相机服务增加了*共享会话*模式，允许多个客户端观察同一台相机。`frameworks/av/services/camera/libcameraservice/config/SharedSessionConfigReader.h` 解析 XML 描述的共享输出流（`SharedSessionConfig` 包含 `surfaceType`、`streamUseCase`、`dataSpace`、色彩空间）；`camera_multi_client` 标志被移除，并添加了共享模式/当前 surface ID 的指标，在元数据中通过全新部分（如下所述）进行镜像。

### 值得关注的集成

- **新的相机元数据部分（`system/media`）。** `system/media/camera/include/system/camera_metadata_tags.h` 在 `ANDROID_SECTION_COUNT` 之前新增了两个部分：`ANDROID_SHARED_SESSION`（`..._COLOR_SPACE`、`..._OUTPUT_CONFIGURATIONS`，均为 `fwk_only`）支持共享会话功能，以及 `ANDROID_DESKTOP_EFFECTS`（`..._CAPABILITIES`、`..._BACKGROUND_BLUR_MODES`，`system`/HIDL v3.2）用于相机管线的背景虚化。本周期还增加了 AGTM 动态范围配置文件条目，并将 `libcamera_metadata` 提升为 LLNDK。
- **Codec2 Surface 迁移与 10 位色彩。** Codec2 将其 `GraphicsTracker` 和分配器迁移到 `Surface` 上，并且编解码栈获得了 10 位 RGB / YUV 支持。xHE-AAC 编码器（`C2SoftXheAacEnc`）得到完善（演示 ID、帧结束标记、实时模式）。
- **新的 Codec2 软件组件与 AudioFlinger MMAP AIDL。** `frameworks/av/media/codec2/components/` 增加了 APV 编解码器（`libcodec2_soft_apvdec`/`...apvenc`，`apv/C2SoftApvDec.cpp`）和 IAMF 解码器（`libcodec2_soft_iamfdec`，`iamf/C2SoftIamfDec.cpp`）。AudioFlinger 还通过 `IMmapStream`（`frameworks/av/media/libaudioclient/aidl/android/media/IMmapStream.aidl`，`createMmapBuffer`/`startTrack`/`stopTrack`）将 MMAP 流控制迁移到稳定 AIDL。
- **照片选择器：搜索与分类（`packages/providers/MediaProvider`）。** Kotlin 照片选择器在 T+ 上成为默认，并在 `photopicker/src/com/android/photopicker/features/` 下增加了两个主要功能：一个 `search/` 功能（由 AppSearch 支持的本地设备搜索，限制 50k 文档并过滤限制词，外加云提供商的 `SearchMediaService` SPI）和一个 `categorygrid/` 功能（相册/分类浏览，包括 SD 卡分类）。嵌入式选择器增加了 V2 API 表面 `PhotoPickerSelectionParams` 和位置元数据功能标志。
- **`packages/modules/Media` API 表面。** 主要是日常维护，但 `MediaParser` 迁移到了 Media3/ExoPlayer，获得了轨道感知搜索（`MediaFormat` 中每轨道时长），弃用了 `SAMPLE_FLAG_DECODE_ONLY`，并且媒体指标 AIDL 转换成了稳定 AIDL。
- **VVC / H.266 框架管道。** 媒体框架增加了 `MEDIA_MIMETYPE_VIDEO_VVC` MIME 类型（`frameworks/av/media/module/foundation/MediaDefs.cpp`）和 VVC 配置文件/级别映射（`frameworks/av/media/codec2/vndk/C2Config.cpp`，`PROFILE_VVC_MAIN_10`），以便厂商 VVC 编解码器能够接入 `MediaCodec`。与新的 APV/IAMF 组件不同，它不捆绑软件 VVC 编解码器。
- **恒定质量视频录制。** `MediaRecorder.setVideoEncodingQuality(int)`（`frameworks/base/media/java/android/media/MediaRecorder.java`）保持固定质量水平并让比特率浮动，通过 `StagefrightRecorder.cpp` 和 `MediaCodecSource::adjustMediaFormatForConstantQuality()` 传递给支持 `BITRATE_MODE_CQ` 的编码器。
- **动态相机会话输出更新 + 逻辑多相机元数据。** `CameraCaptureSession.updateOutputConfigurations(List<OutputConfiguration>)`（`frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java`，AIDL `ICameraDeviceUser.aidl`）无需拆除会话即可原地、替换会话的输出表面，而 `LOGICAL_MULTI_CAMERA_ADDITIONAL_RESULTS`（`CaptureRequest.java`）请求每物理相机元数据，无需专用物理流。
- **SDK 37 的后台音频强化。** `HardeningEnforcer`（`frameworks/base/services/core/java/com/android/server/audio/HardeningEnforcer.java`）阻止面向 SDK 37 的后台应用发出的音频焦点和音量控制请求，除非它们持有豁免，并通过 AppOps（`OP_TAKE_AUDIO_FOCUS`、`OP_CONTROL_AUDIO`）从 `AudioService` 强制执行。
- **音频管理的蓝牙 SCO。** 音频 HAL 增加了 `IBluetooth.setScoConfig(ScoConfig)`（`hardware/interfaces/audio/aidl/android/hardware/audio/core/IBluetooth.aidl`），以便音频框架拥有 SCO 链路生命周期（通过 `AudioManager.setCommunicationDevice` 选择），而非蓝牙栈，并通过 `bluetooth.sco.managed_by_audio` 和 `AudioDeviceBroker` 的 `mScoManagedByAudio` 进行门控。
- **专用助手音量流。** Android 17 增加了 `AudioManager.MODE_ASSISTANT_CONVERSATION`（= `AudioSystem.MODE_ASSISTANT_CONVERSATION = 7`，`frameworks/base/media/java/android/media/AudioSystem.java:236`，`AudioManager.java:3869`），为助手播放（标记为 `USAGE_ASSISTANT`，`AudioAttributes.java:216`）赋予独立的音量曲线，使其可以与媒体音量独立调节或静音。配套的捕获权限 `BYPASS_CONCURRENT_RECORD_AUDIO_RESTRICTION`（`frameworks/base/core/res/AndroidManifest.xml:7511`）允许特权助手或辅助功能组件在通话或其他独占会话期间捕获音频。参见第 15 章第 15.3.13 节。
- **WebGPU 已公布但不在平台镜像中。** Android 17 开发者材料列出了基于 Vulkan 的 WebGPU Kotlin/Java 图形与计算 API，但它不是 AOSP 平台源码的一部分：没有 `external/dawn` / `external/webgpu` 项目，也没有 `frameworks/base` 中的 `webgpu` API 表面。树内唯一的 WebGPU/Dawn 代码是 Skia 内部的 Graphite/Dawn GPU 后端及其在 `external/skia` 内的 WGSL 着色器代码生成——这是渲染基础设施，而非面向应用的 Android API。面向开发者的 WebGPU 表面作为 Jetpack/库层在平台 Vulkan 栈之上提供（第 13 章）。
## D.5 运行时（Runtime）

Android 17 重塑了托管运行时的最底层。最引人注目的是，Zygote 在 Rust 中作为全新的顶级项目被彻底重写，同时 ART 新增了 x86 微架构目标，并继续缩减 APEX 挂载的运行时表面。

### 新项目

**`system/zygote`（原生 Zygote / `zygote_next`）。** Android 17 引入了一个全新的顶级仓库，用 Rust 实现了 Zygote 进程服务器。它构建了 `zygote_next` 守护进程（`system/zygote/zygote/src/bin/zygote.rs`），并划分为多个专注的 crate（`system/zygote/Android.bp`, `edition: "2024"`）：

- `zygote-sys` 将原始系统调用（`fork`、`clone3`、`epoll_wait`、`setresuid`/`setresgid`、`prctl`）和 `/proc` 自省包装在安全 Rust 中（`system/zygote/zygote-sys/src/`）。
- `zygote-messages` 定义了 system_server 与 Zygote 之间的 IPC，形式为 FlatBuffers 模式（`system/zygote/zygote-messages/schemas/messages.fbs`），并通过来自 `zygote-proc-macros` 的派生宏进行编组。
- `zygote-core` 集中了日志/跟踪初始化，并挂钩到 `atrace`。
- `zygote` 包含了 `Server` 事件循环和 `Species` 抽象。

经典的 `frameworks/base` `ZygoteInit` Java 路径仍然存在；`zygote_next` 是平台正在迁移的原生后继者。它在启动时记录 `NativeZygoteStarted` statsd 原子，以 `nice -20` 运行，并采用 ASYNC MTE（在 `system/zygote/zygote/Android.bp` 中 Soong `sanitize: { memtag_heap: true }`）。

### 架构变化

**Species / 子物种（subspecies）进程模型。** 与旧的 fork-and-specialize 流程不同，`zygote_next` 将每个预加载和生成环境建模为一个 *Species*（`system/zygote/zygote/src/species.rs`）。`Species` trait（第 82-181 行）是一个回调虚表（`gather_reinitialization_data`、`speciate`、`gestate`、`set_seccomp_filters`、`sync_fd_state`、文件/套接字允许列表检查）。静态注册了三个实现：`AndroidNative`（`.../species/android_native.rs`）、`LibApp` 和一个用于测试的 `Mock` “Turtle”。

一个关键的新能力是 **子物种（subspecies）**：模式定义了 `SpawnSubspecies` 和 `SpawnSubspeciesAndroidNative` 载荷（`messages.fbs` 第 31-43 行、第 87-93 行），服务器可以按需生成一个 *原生子 Zygote*，该子 Zygote 将自己重新初始化为一个子物种（`speciate()` 在 `re_initialize_as_subspecies()` 之前运行）。这概括了旧的“子 Zygote”概念，将其变成了一流的、按载荷生成的命令，携带自身的库路径、ABI 列表、预加载函数和 UID/GID 范围。

通过 Species 抽象进行原生 Zygote 生成调度

```mermaid
flowchart TD
    SS["system_server"] -->|"FlatBuffers Parcel<br/>(Spawn / SpawnSubspecies)"| SRV["zygote_next Server<br/>(epoll event loop)"]
    SRV -->|"match SpawnPayload"| SEL{"Select Species"}
    SEL -->|"AndroidNative"| AN["android_native::App"]
    SEL -->|"LibApp"| LA["lib_app::App"]
    SEL -->|"SpawnSubspeciesAndroidNative"| CZ["fork native child Zygote<br/>(re-init as subspecies)"]
    AN --> FORK["fork() child"]
    LA --> FORK
    FORK --> SPEC["speciate() then gestate()<br/>FD sanitize, seccomp, caps, sched"]
    SPEC --> APP["new app process"]
```

FD 继承现在由每个物种中显式、带日期的允许列表控制（`android_native.rs` 第 41-77 行）：每个 `AllowListEntry` 记录审查者和审查日期，一个单元测试（`species.rs` `allow_list_audit`）在条目过期（> 365 天）时导致构建失败。传输也从一个手写循环迁移到 `epoll`，合并了 `SIGCHLD` 处理，并通过未经请求的 Zygote 套接字将子进程退出状态转发给 ActivityManager。

**ART：pantherlake x86 目标。** ART 新增了对 Intel **Panther Lake** 的支持——Intel 的客户端（消费/移动）CPU 代际，比 ART 已知的 Kaby Lake / Alder Lake 部件更新——作为一个可识别的 x86 / x86-64 指令集变体（`art/runtime/arch/x86/instruction_set_features_x86.cc` 第 43-115 行）。与其他 Intel 客户端芯片一样，它暴露 AVX/AVX2 但不暴露仅服务器的 AVX-512，因此该变体注册了 SSSE3、SSE4.1/4.2、POPCNT 和 AVX/AVX2（特性字符串 `ssse3,sse4.1,sse4.2,avx,avx2,popcnt`，位图 63）——与 `alderlake`/`kabylake` 相同的 AVX2 层级，由 `X86FeaturesFromPantherlakeVariant` 单元测试在 32 位和 64 位下验证。命名此变体允许 `dex2oat` 为这些 CPU 在 x86-64 Android 目标（如模拟器和 x86 形态因素）上发出 256 位 AVX2 向量化代码。

**DEX 容器格式 V41。** 运行时将 DEX **版本 41** 视为容器格式（`art/libdexfile/dex/dex_file.h` 第 112 行，`kDexContainerVersion = 41`；第 181 行的 `HeaderV41`）。V41 文件携带容器偏移量/大小，以便多个逻辑 DEX 文件共享一个后备缓冲区；性能分析机制已针对仅 V41 的位置语法进行了更新。`HasDexContainer()` / `ContainerSize()`（第 165-174 行）控制着新行为。

**值类（Value）和记录类（Record）。** `mirror::Class` 新增了一流的 `IsValueClass()`/`SetValueClass()` 和 `IsRecordClass()`/`SetRecordClass()` 访问器（`art/runtime/mirror/class.h` 第 341-357 行），由新的 `mirror::Class` 标志（`kClassFlagValue`/`kClassFlagRecord`）支持。这是 Valhalla 风格值类的基础；记录现在被视为带有记录标志的普通类。

**GC 调优。** 垃圾回收器在并发复制 GC 下重新启用了基于 `MADV_FREE` 的积极页面释放（撤销了之前的临时禁用；`art/runtime/gc/collector/garbage_collector.cc` 约第 465 行），并且 GC 旋钮现在通过拉取的 `ArtDeviceStatus` 原子报告给车队遥测。

**分代标记压缩（CMC）GC。** 标记压缩 GC 在 `use_generational_cmc` aconfig 标志（`art/build/flags/art-flags.aconfig`，`art_performance` 命名空间）背后获得了一个分代模式，在运行时由 `ShouldUseGenerationalGC()`（`art/runtime/gc/collector/mark_compact.cc`）控制。次要 GC 仅跟踪并压缩最近分配的对象，而不是整个堆，根据年龄提升存活者。

**在 SDK 37 下，`static final` 字段不再允许反射修改。** 对于目标 SDK 为 37 的应用，`ArtField::IsUnmodifiable()`（`art/runtime/art_field-inl.h`）对于普通的 `static final` 字段返回 true，因此反射（`java_lang_reflect_Field.cc`）和 JNI（`jni_internal.cc`）写入会抛出 `IllegalAccessException`，而不是静默地修改常量。

**在 SDK 37 下，无锁 `MessageQueue`。** Android 17 新增了一个并发的 `MessageQueue` 重新实现，由 `release_package_messagequeue_implementation` Soong 配置选择；默认的 `CombinedMessageQueue`（`frameworks/base/core/java/android/os/CombinedMessageQueue/MessageQueue.java`，配置的 `conditions_default`）在运行时在传统的 `synchronized` 队列和基于 `VarHandle`-CAS 的“DeliQueue”之间选择，对于系统进程和应用，由 `USE_NEW_MESSAGEQUEUE` 兼容性更改控制（`@EnabledAfter(BAKLAVA)`，SDK 37+）切换到无锁路径。

### 值得注意的集成

**APEX：缩减运行时挂载面。** `apexd` 继续从引导 APEX 集中移除运行时组件。`com.android.runtime` APEX 现在在引导列表中的 `RELEASE_DEPRECATE_RUNTIME_APEX` 之后被控制（`system/apex/apexd/apexd.cpp` 第 169-180 行）：当设置时，运行时 APEX 消失，其内容移至基础系统映像。

**EROFS 文件支持挂载（无 loop 设备）。** 一个主要的挂载更改允许 `apexd` 直接从文件挂载 EROFS 格式的 APEX 负载，完全跳过 loop 设备（`system/apex/apexd/apexd.cpp` 第 522-534 行）：当启用文件支持挂载时，负载使用指向 APEX 内映像的 `fsoffset=` 选项进行挂载。这由 `erofs_file_backed_mount` aconfig 标志和运行时属性控制（`apexd_mount.cpp` 第 38-120 行）。一个配套的 `microdroid_no_loop_device` 标志允许 Microdroid 通过 `dm-linear` 而不是 loop 设备激活块 APEX。它们共同削减了每个 APEX 的 loop 设备成本，因为主线条模块集不断增长。`apexd` 还在 loop 设备和 dm-verity 验证上为 APEX 负载启用了 Direct I/O，并在一个 tasklet 中进行验证。
## D.6 框架核心（Framework Core）

Framework Core 的增量主要由`frameworks/base`（15,196 次提交）主导。本节涵盖真正的平台级变更：新的 SDK 级别、带有公共/系统 API 面的新系统服务、新的主线（Mainline）SDK 扩展版本，以及 WindowManager Shell 中桌面窗口化的成熟。

### 新的 API 级别

Android 17 对应 API 级别 37，代号为 **CINNAMON_BUN**。该常量位于 `frameworks/base/core/java/android/os/Build.java` 中：

- `VERSION_CODES.CINNAMON_BUN = 37`（Build.java:1318），紧随 `BAKLAVA = 36`之后。
- `VERSION_CODES_FULL.CINNAMON_BUN = 3700000`（Build.java:1545）——全版本编码（`SDK_INT_MULTIPLIER = 100000`），用于在主 `SDK_INT` 之外携带次版本号。`SDK_INT_FULL` 和 `VERSION_CODES_FULL.CINNAMON_BUN` 均为公共 API（`core/api/current.txt:34998`、`:35049`）。

Android 17 的公共 API 面位于 `core/api/current.txt`（约 65k 行）；新的功能区域在此文件及 `core/api/system-current.txt` 中暴露。

### 新模块

**AdvancedProtectionService** —— 一个设备强化框架（高级保护模式）。一个面向用户的开关驱动着一组独立的安全“特性”（features），每个特性加固一个子系统。

- 系统服务：`frameworks/base/services/core/java/com/android/server/security/advancedprotection/AdvancedProtectionService.java`，在 `services/java/com/android/server/SystemServer.java:1868` 中注册。
- 公共/系统 API：`frameworks/base/core/java/android/security/advancedprotection/AdvancedProtectionManager.java`，通过 `Context.ADVANCED_PROTECTION_SERVICE = "advanced_protection"`（`Context.java:6873`）访问；`isAdvancedProtectionEnabled()` 以及注册/注销回调均为公共 API（`core/api/current.txt:42225`）。
- 特性钩子位于 `.../advancedprotection/features/` 下：`DisallowCellular2GAdvancedProtectionHook`、`DisallowInstallUnknownSourcesAdvancedProtectionHook`、`UsbDataAdvancedProtectionHook`、`MemoryTaggingExtensionHook`（MTE）。`AdvancedProtectionManager` 中的 `@SystemApi` 特性 ID（DISALLOW_CELLULAR_2G=0 … DISALLOW_USB=2、DISALLOW_WEP=3、ENABLE_MTE=4，以及不安全 Wi-Fi 自动加入和无障碍限制）与这些钩子一一对应。

**SupervisionService** —— 一个一级监管（家长控制）框架，将监管功能从 DevicePolicy 中分离出来。

- 系统服务：`frameworks/base/services/supervision/java/com/android/server/supervision/SupervisionService.java`（包含 `SupervisionSettings`、`SupervisionUserData`、`SupervisionPolicyMigrator`、`SupervisionRecoveryInfoStorage`），在 `SystemServer.java:1705` 中注册。
- API/AIDL 面：`frameworks/base/core/java/android/app/supervision/` —— `SupervisionManager.java`、`ISupervisionManager.aidl`、`Policy.java`/`PolicyKey.java`、`PackageUsagePolicy.java`、`SupervisionRecoveryInfo`。SystemUI 和 SettingsLib 新增了使用它的 `supervision/` 包。

**AiSeal** —— 一个新的系统服务，用于调解对 AiSeal 虚拟机的访问，以供设备端 AI 主机服务使用（上线很晚，2025 年 11 月）。

- 服务：`AiSealSystemService`，在 `SystemServer.java:3024` 中注册。
- API（`@SystemApi`，由标志 `android.aiseal.aiseal_host_apis` 控制）：`frameworks/base/core/java/android/aiseal/AiSealManager.java`，包含 `connectService(String)`，以及 `Context.AISEAL_HOST_SERVICE = "aiseal_host"` 和 `PackageManager.FEATURE_AISEAL`（`core/api/system-current.txt:674`、`:4513`、`:5065`）。

**NpuManager**（`npu`）—— 一个由标志（`com.android.npumanager.npumanager_enabled`）控制的 NPU 模型管理面。仅 `core/java/android/npumanager/mock` 和 `core/java/android/ranging/mock` 下存在模拟目录；API 钩子（`Context.NPU_SERVICE = "npu"`、`PackageManager.FEATURE_NEURAL_PROCESSING_UNIT`、系统权限）在 `core/api/*.txt` 中在该标志后声明，因此将其视为 `frameworks/base` 中的保留/预览面，而非已发布的服务（实际模块位于 `packages/modules/NpuManager` 下，见 D.12）。

### 架构变更

**桌面窗口化成熟（WindowManager Shell）。** WM-Shell 中最大的扩展是 `desktopmode` 包：`frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/` 现在是 WM-Shell 最大的包之一。`DesktopTasksController.kt` 是核心协调器；支持组件包括 `DesktopImmersiveController`、`DesktopUserRepositories`、`DesktopMixedTransitionHandler`、`DragToDesktopTransitionHandler`、`DesktopModeMoveToDisplayTransitionHandler`/`CrossDisplay` 处理、`DesktopWallpaperActivity` 以及一个同级包 `desktopai/`。相对于 Android 16，显著的添加包括多显示屏桌面（移动到显示屏、跨显示屏过渡）、主屏幕窥视热角和按用户桌面存储库。

桌面窗口化过渡流程（Shell）：

```mermaid
flowchart TD
  User["User drag / caption action"] --> Ctrl["DesktopTasksController"]
  Ctrl --> Repo["DesktopUserRepositories (per-user desk state)"]
  Ctrl --> Drag["DragToDesktopTransitionHandler"]
  Ctrl --> Enter["EnterDesktopTaskTransitionHandler"]
  Ctrl --> Move["DesktopModeMoveToDisplayTransitionHandler (cross-display)"]
  Drag --> WMCore["WindowManager core (Transitions)"]
  Enter --> WMCore
  Move --> WMCore
  Ctrl --> Listener["IDesktopTaskListener (SysUI / Launcher)"]
```

**SystemUI 场景容器（flexiglass）。** SystemUI 继续围绕场景框架重写状态栏和锁屏，代码位于 `frameworks/base/packages/SystemUI/src/com/android/systemui/scene/` 下（`data`、`domain`、`ui/{view,viewmodel,compose}`、`shared`）。大量 `[flexiglass]` 和 `[Desktop]` 状态栏/状态栏提交为此提供支撑；基于 Compose 的 `SceneWindowRootView` 路径是状态栏和锁屏的发展方向。

**大屏幕方向/可调整大小退出选项在 SDK 37 中移除。** 对于 target SDK 37 的应用，窗口管理器不再遵循 `resizeableActivity` 和在大屏幕（>600dp）上的受限可调整大小属性，强制通用可调整大小；SDK 门控为 `DISABLE_OPT_OUT_UNIVERSAL_RESIZABLE_BY_DEFAULT`（`frameworks/base/services/core/java/com/android/server/wm/AppCompatResizeOverrides.java`）。

**减少配置变更时的 Activity 重启。** 在 SDK 37 中，一组配置变更（键盘、键盘隐藏、导航、触摸屏、色彩模式）默认不再重建 Activity；屏蔽集合为 `RECREATE_ON_CONFIG_CHANGES_MASK`（`frameworks/base/core/java/android/internal/pm/pkg/component/ParsedActivityUtils.java`），应用可通过 `android:recreateOnConfigChanges` 清单属性将某个变更重新纳入重启，由 `AppCompatRecreateOnConfigChangePolicy` 强制执行。

**自定义通知视图内存上限。** SystemUI 现在通过 `NotificationCustomContentMemoryVerifier`（`frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/row/NotificationCustomContentMemoryVerifier.kt`）验证通知的自定义 `RemoteViews` 是否低于内存限制（`config_notificationStripRemoteViewSizeBytes`，约 5 MB）；对于 SDK 37 的应用，过大的视图会导致通知被丢弃，而不仅仅是记录警告。

### 值得注意的集成

**SDK 扩展版本 22 + 新的“c”扩展。** `packages/modules/SdkExtensions` 将扩展数据库提升至 **版本 22**（`gen_sdk/extensions_db.textpb` 尾部——ART/CONSCRYPT/MEDIA/MEDIAPROVIDER/PERMISSIONS/STATSD/TETHERING/APPSEARCH 等均为 22）。发布机制为 Android 17 新增了一个每甜品扩展轴“**c**”：

- `derive_sdk/derive_sdk.cpp:85` 迭代甜品 `{"r","s","t","ad_services","u","v","b","c"}`；`:244` 添加了 `relevant_modules.insert(kCModules…)` 并在 `IsAtLeastC()` 时设置 `c` 扩展。
- `sdk-extensions-info.xml` 新增了 C 扩展条目；Conscrypt 被添加到 SDK 扩展中（包括 `EchConfigList`/`InvalidEchDataException` ECH API），并且 `android.net.dns`/`DnsResolver` 在 S+ 上暴露。AD_SERVICES/EXT_SERVICES 冻结在 20（根据 `gen_sdk/gen_sdk.py:134`）。

这是主线 API 机制，允许模块独立于操作系统甜品向旧版操作系统发布 API 添加内容；v22 是 Android 17 基线，新的 `c` 轴使得未来的模块更新可以定位“Android 17+”。
## D.7 框架服务（Framework Services）

Android 17 对几个邻近框架服务的子系统进行了重组。最引人注目的是一个全新的原生内存守护进程（`mmd`），它接管了 system_server 中的 ZRAM 管理，并添加了按进程的回写/预取功能。权限/隐私模块扩展了一个代理活动表面和对「私有计算核心（Private Compute Core, PCC）」的感知，同时 UprobeStats 和 Profiling 作为预构建模块 SDK 发布。

### 新项目

**`system/memory/mmd`（现代内存守护进程，Modern Memory Daemon）。** Android 17 引入了 `mmd`，一个基于 Rust 的新原生守护进程，集中管理内存配置和 ZRAM 可调参数（`system/memory/mmd/README.md`），统一了之前分散在 `swapon_all`、`config.xml` 覆盖层和 `ro.zram.*` 属性中的内容，并将交换管理从 system_server 中抽离出来。它注册了一个名为 `mmd` 的 Binder 服务（`system/memory/mmd/src/main.rs:203-205`），暴露了 `IMmd` AIDL 接口（`system/memory/mmd/aidl/android/os/IMmd.aidl`）。一个由 init 启动的专用 `mmd_setup` 服务（`system/memory/mmd/src/mmd_setup.rs`）执行首次启动时的 ZRAM 激活。当设置了 `mmd.zram.enabled` 时，`swapon_all` 内部的 ZRAM 设置将变为空操作，并且旧的覆盖层配置将被忽略。

### 新模块

**UprobeStats 预构建模块 SDK。** 基于 uprobe 的跟踪模块（通过附加 BPF uprobe 来检测方法调用，并将结果以 statsd 原子事件形式发出）现在附带一个预构建模块 SDK：`sdk { name: "uprobestats-module-sdk" }`（`packages/modules/UprobeStats/apex/Android.bp:87-88`）。在 A17 中，它的 Rust `core` 包获得了类型化的 `UprobeStatsError` 和带有 `MAP_PATH`/`PROG_PATH` 常量的 `Handler` trait、更细粒度的 BPF 附加错误报告，以及 `UprobeStatsBridgeServiceImpl` 中的批量事件传递。新的 BPF handler 涵盖了无障碍和“干扰性应用”检测，以及从寄存器解析原始调用参数的通用仪表化。

**Profiling 预构建模块 SDK + 异常检测器。** 设备上的 Profiling 模块同样附带 `sdk { name: "profiling-module-sdk" }`（`packages/modules/Profiling/apex/Android.bp:103-104`）。A17 添加了一个 `AnomalyDetectorService`（`.../anomaly-detector/service/java/com/android/os/profiling/anomaly/AnomalyDetectorService.java`），由 `anomaly_detector_core_c` 标志控制，用于评估基于规则的信号（例如 `BinderSpamAnomalyDetector`）并触发 Perfetto 跟踪。一个专用的 `MemoryAnomalyRateLimiter` 在请求到达 `ProfilingService` 之前，对内存限制异常分析进行限速。

**Web 应用（PWA）服务。** 新的 `com.android.webapp` APEX 安装/管理渐进式 Web 应用，通过 AIDL 系统服务在 `Context.WEB_APP_SERVICE`（`"web_app"`）下发布 `WebAppManager`，由 `enable_web_app_service_v2`（命名空间 `lse_desktop_experience`）控制（`packages/modules/WebApp/framework/java/android/content/pm/webapp/WebAppManager.java`）。

**有线串行 API + 原生守护进程。** 有线串行端口 API（`Context.SERIAL_SERVICE`，`"serial"`），与 USB 串行不同：`SerialManager`/`SerialPort` 位于 `frameworks/base/core/java/android/hardware/serial/`，由 `SystemServer.java` 中的 `SerialManagerService` 支持。一个 Rust 守护进程在 `enable_wired_serial_api` 标志（`frameworks/native/services/serialservice/rust/service.rs:53`）背后注册了惰性 Binder 服务 `native_serial`。

**进程内存监护守护进程（Process Memory Guardian Daemon, pmgd）。** 原生 Rust 的按进程守护进程，监视每个目标进程的 cgroup-v2 `memory.high` 压力和 `anon_limit_in_mb`，在经过回收宽限期后杀死违规进程，并将杀死遥测数据作为 statsd 原子事件发出（`system/memory/guardian/README.md`）。通过细粒度的按进程执行，与 `mmd` 形成互补。

**新的 system_server 服务。** 三个管理器加入 `SystemServer.java`，每个都带有一个 `Context.*_SERVICE` 常量：`MultisensoryService`（音频触觉，`MULTISENSORY_MANAGER_SERVICE`）、`ContentRestrictionService`（`CONTENT_RESTRICTION_SERVICE`）和 `PccSandboxManagerService`（私有计算核心，`PCC_SANDBOX_SERVICE`）（`frameworks/base/core/java/android/content/Context.java`）。

### 架构变化

**mmd ZRAM 生命周期和按进程的回写/预取。** 启动后，`mmd_setup` 激活 ZRAM 并调用带有可选交换优先级的 `swapon`；A17 添加了显式的交换优先级和多设备支持（`mmd.zram.num_devices`，按设备属性），通过 `SWAP_FLAG_PREFER`（`system/memory/mmd/src/zram/setup.rs:40-73`）将优先级打包到交换标志中。ZRAM 维护（空闲回写、重新压缩）不再由 system_server 自身的逻辑驱动；system_server 通过 Binder 发送 `doZramMaintenanceAsync()` 提示，而 `mmd` 应用其自身的策略。

真正新的低内存路径是**按进程**的 ZRAM 操作。`IMmd` 增加了 `supportsProcessMemoryZramOps()`、`asyncWritebackProcessZramMemory(pidfd, callback)` 和 `asyncPrefetchProcessZramMemory(pidfd)`（`system/memory/mmd/aidl/android/os/IMmd.aidl:51-80`）。回写通过 `pidfd` 针对单个进程，将其 ZRAM 驻留页面推送到后端设备，并通过 `IMmdProcessWritebackCallback` 报告 `WritebackStatus` 和写入的字节数。预取是逆操作：在缓存的应用恢复之前，将进程已回写的页面拉回压缩池。这些操作依赖于新的 zram 内核 ioctl（`ZRAM_ANDROID_IOC_PROCESS_WRITEBACK_CMD`、`..._PREFETCH_CMD`），封装在 `system/memory/mmd/src/zram/per_process_ioctls.rs` 中。

在内部，`MmdService` 运行一个两级工作队列（`system/memory/mmd/src/service.rs:68-146`）：预取进入高优先级的 `prefetch_work` 双端队列，回写和定期维护进入低优先级的 `other_work`。针对某个 pid 的预取请求会取消该进程任何仍待处理的回写（通过 `pidfds_likely_equals` 匹配），因此恢复操作不会与即将逐出正在预取页面的回写操作发生竞争。

mmd 按进程 ZRAM 回写和预取流程

```mermaid
```mermaid
flowchart TD
    SS["system_server<br/>(LMK / cached-app policy)"] -->|"asyncWritebackProcessZramMemory(pidfd, cb)"| MS["mmd MmdService<br/>(IMmd binder)"]
    SS -->|"asyncPrefetchProcessZramMemory(pidfd)"| MS
    MS -->|"low-prio queue"| WB["Writeback worker"]
    MS -->|"high-prio queue<br/>(cancels matching writeback)"| PF["Prefetch worker"]
    WB -->|"PROCESS_WRITEBACK ioctl"| ZR["zram device"]
    PF -->|"PROCESS_PREFETCH ioctl"| ZR
    ZR -->|"evicted pages"| BD["writeback backing device<br/>(/data/per_boot/zram/zram_swap)"]
    BD -->|"pages restored on prefetch"| ZR
    WB -->|"onProcessMemoryWritebackComplete(status, bytesWritten)"| SS
```
```

**权限/隐私：代理活动和 PCC 感知。** 权限模块（PermissionController、角色控制器、安全中心，共 533 个提交）有两个架构线索。首先，一个新的**代理活动/代理时间线（agent activity / agent timeline）**隐私表面跟踪哪些 AI 代理访问了用户数据，提供 24 小时和 7 天窗口，位于新的 `appinteraction` 和 `appfunctions` 源代码树中（例如 `.../permissioncontroller/appinteraction/domain/model/v31/AgentActivityItem.kt`、`.../appfunctions/ui/handheld/v37/AgentUsageDetailsFragment.kt`），由代理活动标志控制。其次，私有计算核心（PCC）感知贯穿权限/安全中心的 UID 检查：安全中心在比较之前将 PCC 沙箱 UID 解析回其所属的应用 UID（`packages/modules/Permission/.../safetycenter/SafetyCenterService.java`），并且 `PERSONAL_CONTEXT_*` 签名权限现在被标记为 `allowedInPrivateComputeCore`。

**私人空间角色策略。** 角色资格获得了按包和跨用户钩子。`RoleBehavior` 添加了 `isPackageAllowedToBypassQualificationAsUser(...)`，并且 `Role` 现在将 `EXCLUSIVITY_PROFILE_GROUP` 角色视为对私人空间配置文件不可用，除非设备是企业所有（`.../role-controller/java/com/android/role/controller/model/{RoleBehavior,Role}.java`）。

### 显著集成

**statsd 指标管道和 io_uring。** StatsD 模块（130 个提交）添加了一个基于 `io_uring` 的套接字监听器用于原子事件摄入，由新的最低 API 级别 37 保护：`IO_URING_API_VERSION 37`，仅在 `flags::use_iouring_socket_listener()` 和运行时支持都存在时激活（`packages/modules/StatsD/statsd/src/main.cpp:52-119`）。statsd 还通过其 `stop()` 路径优雅地处理 `SIGTERM`，并改进了沙箱/SDK 沙箱 UID 的 UID 映射。

**mmd 作为 statsd 生产者。** `mmd` 通过 `statslog_rust` 将其自身的 ZRAM 遥测数据作为 statsd 原子事件报告：来自设置服务的 `ZramSetupExecuted`，以及来自维护的 `ZramMaintenanceExecuted`/`ZramMmStatMmd`/`ZramIoStatMmd`/`ZramBdStatMmd`（`system/memory/mmd/src/atom.rs:29-39`）。UprobeStats 和 Profiling 异常检测器同样是 statsd 生产者，因此 A17 的内存、跟踪、分析和指标子系统通过 statsd 管道日益紧密地结合在一起。

**PartnerBookmarksProvider**（`packages/providers/PartnerBookmarksProvider`）是一个小型只读提供器，暴露 OEM/运营商预加载的浏览器书签；`query()` 通过 `MatrixCursor` 提供来自 `res/values/` 字符串数组的行，而 `insert`/`update`/`delete` 抛出 `UnsupportedOperationException`。

**通知语义颜色 API。** `Notification.createSemanticStyleAnnotation(int)`（`frameworks/base/core/java/android/app/Notification.java:1039`，标志 `api_notification_semantic_style`）允许为 Live Update 标签文本跨度赋予一个**含义（meaning）**——`SEMANTIC_STYLE_INFO`/`SAFE`/`CAUTION`/`DANGER`（`Notification.java:967`-1009）——平台会选择一个调色板（蓝/绿/橙/红），该调色板能适应 Material You 主题、深色模式和高对比度无障碍设置，而不是硬编码 RGB。参见第 28 章，第 28.20.5 节。
## D.8 连接性

Android 17 的连接性领域由一个贯穿性主题主导：**通用测距（Generic Ranging）**。一个新的系统服务将 UWB、蓝牙信道探测（Bluetooth Channel Sounding）、Wi-Fi RTT 和 BLE RSSI 统一在单个 `RangingManager` API 背后，而蓝牙、Wi-Fi 和 UWB 中的控制器级堆栈都增加了支持该 API 的原语。与测距并列，Wi-Fi 新增了非同步服务发现（Unsynchronized Service Discovery, USD）服务，NFC 增加了用于“碰触即 X”的手势交换 API，而电话功能继续扩展卫星/NTN 支持。

### 新项目

**`hardware/nxp/uwb` — NXP UWB 供应商 HAL。** 一个新仓库，为 NXP 的 SR1XX UWB 芯片组系列提供 `android.hardware.uwb` AIDL HAL 的具体供应商实现。此前，源码树仅包含 HAL 接口和一个桩；此仓库附带了一个可直接构建的可发行实现，供使用 NXP 芯片的 OEM 使用。

该 AIDL 服务实现了 `IUwb`/`IUwbChip`（`hardware/nxp/uwb/aidl/uwb.h:33`，`uwb_chip.h:35`），并注册为 `android.hardware.uwb-service.nxp`（init 服务 `vendor.uwb_hal`，声明 `IUwb` v1）。薄层 AIDL 桥接至遗留的 NXP HAL 核心 —— `open()`/`coreInit()`/`sendUciMessage()` 转发至 `phNxpUciHal_open`/`_coreInitialization`/`_write`（`hardware/nxp/uwb/aidl/uwb_chip.cpp:69,90,101`）—— 大部分逻辑（HBCI 固件下载、TML 传输、校准、会话/时间同步）位于 `halimpl/` 下，并带有像 `example_config/SR1XX` 这样的板级配置文件。这使得 UWB 硬件测距能够在上方的测距堆栈支持下的 NXP 设备上工作。

### 新模块

**通用测距堆栈（`packages/modules/Uwb/ranging`）。** 一个多技术测距子系统寄宿在 UWB 模块内部，暴露了公共的 `android.ranging` 框架（`packages/modules/Uwb/ranging/framework/java/android/ranging` 下的 50 个类），由注册为 `Context.RANGING_SERVICE` 系统服务的 `RangingManager` 提供前端（`RangingManager.java:55`）。支持它的 `RangingService extends SystemService` 和 `publishBinderService(Context.RANGING_SERVICE, ...)`（`service/.../RangingService.java:25,38`）；SystemServer 通过 `startServiceFromJar(RANGING_SERVICE_CLASS, RANGING_APEX_SERVICE_JAR_PATH)`（`frameworks/base/services/java/com/android/server/SystemServer.java:3310-3312`）从 UWB apex JAR 加载它。

该服务在公共的 `RangingAdapter`（`service/.../RangingTechnology.java:39-46`）背后抽象了六种底层技术：`UWB`、`CS`（蓝牙信道探测，原 HADM）、`RTT` 和 `RTT_STATION`（Wi-Fi 802.11mc）、`RSSI`（BLE）以及 `WIFI_PD`（Wi-Fi 邻近检测）。每种技术的 API 参数位于子包中（`ble/cs/BleCsRangingParams`、`wifi/rtt/RttRangingParams`、`wifi/pd/WifiPdRangingParams`、`uwb/UwbRangingParams`）。应用表达一个 `RangingPreference`/`SessionConfig`，服务通过一个融合（`fusion`）引擎（`FilteringFusionEngine`、`DataFusers`）和会话`引擎`类（包括“先连后断”和“先断后连”的切换）在运行时选择、融合和切换技术。带外协商（`oob/`）允许两台设备通过 BLE 协商一种技术。

**Wi-Fi USD 服务（`packages/modules/Wifi/.../usd`）。** 非同步服务发现获得了一个专用的 `@SystemApi UsdManager`（`framework/java/android/net/wifi/usd/UsdManager.java:65-67`，由 `Flags.FLAG_USD` 控制），注册为 `Context.WIFI_USD_SERVICE`（`WifiFrameworkInitializer.java:124-132`），带有 `PublishSession`/`SubscribeSession` 和一个新的 `IUsdManager` AIDL。USD 还连接了 Wi-Fi Aware 和 Wi-Fi P2P（`WifiP2pUsdBasedServiceDiscoveryConfig`，以及 `nsd/` 子包中的 `WifiP2pUsdBasedServiceResponse`）。

**USB 设备授权（`frameworks/native/services/usbauthservice`）。** 一个新的 Rust 守护进程实现了 `IUsbAuthManager` 绑定器服务（`service.rs:15`），位于框架内部的 `android.hardware.usb.auth` AIDL 接口（`Android.bp:23`，依赖 `android.hardware.usb.auth-rust`；定义于 `frameworks/base/core/java/Android.bp`，不是供应商 HAL）之后。它根据允许/交互式 PIN 策略引擎（`rules.rs`、`authorization.rs`）授权连接的 USB 设备——桌面/大屏幕安全强化。

**AOSP IMS 堆栈（`packages/modules/ImsStack`）。** 一个完整的树内 IMS 堆栈，作为 `com.android.imsstack` 特权应用（`java/.../ImsStackApp.java`、`java/Android.bp:111`）提供：一个通过 JNI 驱动本地 `libimsstack` C++ SIP 引擎（`native/libimsstack/Android.bp`、`cc_library_shared "libimsstack"`）的 Java 服务。

**LE Audio 外设（服务器）角色（`packages/modules/Bluetooth`）。** 堆栈增加了树内 LE Audio 服务器/接收器角色——"BAP 外设" `LeAudioServer`（`system/bta/le_audio/server/server.cc:63,66`）——由新的 Rust ISO 和周期广播同步管理器（`system/rust/src/le_audio/iso_manager/manager.rs`、`periodic_advertising_sync/manager.rs`）支持，补充了 D.3 中提到的 LE Audio HAL / 广播接收器。

**Mainline 认证请求者（`packages/modules/Wifi`）——架构变更。** wpa_supplicant 正在通过不稳定的 `IMainlineSupplicant` AIDL（`aidl/mainline_supplicant/.../IMainlineSupplicant.aidl:26`）移入 Wi-Fi mainline 模块，通过绑定 `wifi_mainline_supplicant` 服务的 `MainlineSupplicantAidlManager`（`service/.../MainlineSupplicantAidlManager.java:44,46`）访问。

### 架构变更

**蓝牙信道探测为测距堆栈提供数据。** 蓝牙堆栈增加了信道探测管道：GD HCI `channel_sounding/` 度量层、一个驱动 `METHOD_CS` 会话（带安全级别）并产生距离/速度结果的 `distance_measurement_manager_impl`（`system/gd/hci/distance_measurement_manager_impl.cc:45,361`），以及 `system/bta/ras/` 下的 RAS（测距服务 GATT 配置文件）类型。一个新的 `enforce_security_for_ranging` 标志增强了 CS 测距会话的安全性，结果通过通用测距服务中的 `CS` 适配器暴露给应用。蓝牙（`packages/modules/Bluetooth`，该版本中增量最大的模块）也并行地继续其 LE Audio 建设。

通用测距服务如何复用无线电：

```mermaid
graph TD
  App["App"] -->|"RangingManager / RangingPreference"| RS["RangingService (RANGING_SERVICE)"]
  RS --> FE["FusionEngine (FilteringFusionEngine)"]
  FE --> UWBA["UWB adapter"]
  FE --> CSA["CS adapter (Bluetooth Channel Sounding)"]
  FE --> RTTA["Wi-Fi RTT / RTT_STATION adapter"]
  FE --> PDA["Wi-Fi PD adapter"]
  FE --> RSSIA["BLE RSSI adapter"]
  UWBA -->|"UCI"| UHAL["android.hardware.uwb HAL (NXP SR1XX)"]
  CSA --> BT["Bluetooth stack (distance_measurement_manager)"]
  RTTA --> WIFI["Wi-Fi stack (802.11mc / NAN)"]
  PDA --> WIFI
  RSSIA --> BT
```

### 值得注意的集成

**电话卫星/NTN。** 位于 `frameworks/opt/telephony/.../satellite` 下的卫星堆栈持续扩展：运营商漫游 NTN API（`isInCarrierRoamingNtnMode`、`getCarrierRoamingNtnAvailableServices`）、NR-NTN 信号强度密钥（SSRSRP/SSRSRQ/SSSINR）、卫星启用/挂起 API、紧急消息路由运营商配置，以及针对 26Q2 卫星 HAL 的新 RIL 常量。`NtnCapabilityResolver`、`SatellitePlmnNetworkInfo` 和 `SatelliteController` 承载了主要工作；框架现在通过 `updateSystemSelectionChannels` 将卫星 PLMN 和 ICCID 列表发送给调制解调器。在应用端，`packages/services/Telephony` 通过卫星消息/SOS 用户界面和运营商配置管道跟踪这些内容。

**NFC 手势交换 / 碰触即 X。** NFC 增加了 `NfcGestureExchangeCallbackListener` 和受 `PERFORM_GESTURE_EXCHANGE` 控制的 API（`packages/modules/Nfc/framework/java/android/nfc/`），以及主屏幕碰触即 X 路由，构建在现有的观察模式和钱包角色基础设施之上。观察模式的“始终开启”变体已被移除。

**Wi-Fi Aware。** Aware 报告和配对已成熟：组密钥密码套件报告、`AwarePairingConfig` / 受 NPKSA 处理的认证请求者驱动配对验证、基于 USD 的发现，以及携带在 `RangingResult` 中的 `UsdPeerId` —— 另一条将 Aware 发现连接到统一测距结果的路径。

**连接性（网络共享/网络栈）。** 包含 877 次提交的连接性增量主要是对网络共享、网络栈和 ConnectivityService 的渐进式增强；值得注意的新功能项目是位于 `nearby/` 下的设备到设备路径，由 `enable_d2d_connectivity_service` 控制（`packages/modules/Connectivity/nearby/flags/d2d_connectivity.aconfig`）。

**`usesCleartextTraffic` 弃用。** 针对 SDK 37 的应用不再支持 `android:usesCleartextTraffic` 清单标志；兼容性更改 `DEPRECATE_USES_CLEARTEXT_TRAFFIC`（`frameworks/base/packages/NetworkSecurityConfig/.../NetworkSecurityConfig.java`）将明文策略完全通过网络安全配置 XML 进行路由，因此应用的是按域名规则，而不是单一的全局开关。

**Wi-Fi RTT 802.11az 安全测距。** Wi-Fi RTT 在 `secure_ranging` 标志下获得了 802.11az 安全测距：`SecureRangingConfig` 和 `PasnConfig`（`packages/modules/Wifi/framework/java/android/net/wifi/rtt/`）协商 PASN（关联前安全协商，Pre-Association Security Negotiation）以认证和保护 FTM 帧，支持开放/机会/认证模式，以及 `RangingResult.isRangingAuthenticated()`/`isRangingFrameProtected()` 状态。

**UWB OOB 测距规范 v2/v3。** UWB 模块扩展了其带外测距数据包格式（`packages/modules/Uwb/ranging/service/oob/oob_packets.pdl`），使得两台设备可以在打开 UWB 会话之前通过侧信道（NFC/BLE）交换测距参数，为 D.8 中的通用测距堆栈提供数据。

**集成 VoIP 通话记录。** 自管理 VoIP 应用可以写入共享系统通话记录（`CallLog.Calls`，新增 `UUID` 列），由 `telecom_integrated_call_log` 标志控制；`CallAttributes.setLogExcluded()`/`setContactUri()`（`frameworks/base/telecomm/framework/java/android/telecom/CallAttributes.java`）控制每次通话的包含，拨号器通过 `INCLUDE_VOIP_CALLS_PARAM_KEY` 查询 VoIP 通话。

**OTT 通话自动路由至优质切片。** 当事务性自管理 VoIP 通话开始时，系统通过 `NET_CAPABILITY_PRIORITIZE_UNIFIED_COMMUNICATIONS`（值 38，`packages/modules/Connectivity/framework/src/android/net/NetworkCapabilities.java`）代表应用请求一个优质 5G 切片；`ConnectivityService` 将请求映射到调制解调器 URSP 规则，应用通过 `PhoneAccount.CAPABILITY_OPT_OUT_OF_PREMIUM_NETWORK` 选择退出。

**SIM 工具包应用（`Stk`）。** 捆绑的 SIM 工具包用户界面（`packages/apps/Stk`，包名 `com.android.stk`）在电话进程中运行，并渲染主动式 SIM 命令：`CatService` 广播 `CAT_CMD_ACTION`（受 `RECEIVE_STK_COMMANDS` 保护）给 `StkAppService`，后者根据 `CommandType` 切换并启动匹配的 Activity（`StkDialogActivity`、`StkMenuActivity`、`StkInputActivity`、提示音播放器）。
## D.9 安全（Security）

Android 17 围绕两个主题重塑了硬件支持的安全堆栈（hardware-backed security stack）：将安全服务（KeyMint、SecureClock、SharedSecret、RKP、Gatekeeper）迁移到受保护虚拟机（protected VM）中，并引入一个通用的进程内沙箱原语（process-in-process sandbox primitive）——轻量级故障隔离（Lightweight Fault Isolation, LFI），使不受信任的原生代码可以在受信任的进程内运行。出现了几个新仓库：专用的 Weaver 实现、SEE AuthMgr，以及一个树外密钥证明验证库（key-attestation verification library）。

### 新项目（New projects）

**`system/lfi` — 轻量级故障隔离（LFI）运行时支持。** 一个新仓库，包含用于编译和加载 LFI 沙箱化库的共享胶水代码。根据 `system/lfi/README.md`，它由三部分组成：`boxrt`（链接到沙箱化库中的运行时存根，例如 `boxrt/boxrt_minimal.c` 中将 `abort`/`brk`/`pause` 实现为原始 `svc` 系统调用）、`allocator`（一个线程安全的自旋锁微型分配器，`allocator/alloc.c`），以及 `relocator`（一个最小化的 `-static-pie` 加载器，负责为 `lfi-bind` 执行重定位，`relocator/relocate.c` + `start.S`）。LFI 是来自斯坦福/LLVM 的软件故障隔离方案，它通过经过验证的机器码而非独立地址空间，将库的内存访问和控制流限制在沙箱区域内。`system/lfi/Android.bp` 定义了 `cc_defaults` `system_lfi_defaults`（`lfi_supported: true`, `nocrt`, `stl: "none"`，静态链接 `libc_lfi`/`libm_lfi`，仅 arm64，`apex_available: ["com.android.media.swcodec"]`）——第一个生产消费者是 `swcodec` APEX。

**`system/weaver` — Weaver 防回滚秘密存储受信任应用（TA）。** 一个新的 Rust 工作区（`Cargo.toml` 成员 `ta`, `wire`），实现了由安全环境受信任应用（secure-environment trusted application）支持的 `IWeaver` HAL。Weaver 为凭据节流（credential throttling）存储每个插槽（slot）的键/值秘密：每个 `Slot`（`ta/src/lib.rs`）持有一个 `slot_key`、`slot_value`、`last_checked_timestamp` 和 `failure_counter`，TA 返回 `Error::IncorrectKey(ms)` / `Error::Throttle(ms)` 以实现硬件支持的、重启后仍保留的重试退避（retry back-off）。HAL 服务（`hal/src/lib.rs`）是一个轻薄的 `IWeaver` 绑定器 shim，它通过 `SerializedChannel` 将请求以 CBOR 格式序列化发送到 TA，复用了共享的 `system/security/hals/*` 通道和 wire crate。

**`system/see/authmgr` — 安全执行环境（Secure Execution Environment）认证管理器。** Rust crate 分为前端（`authmgr-fe`）、后端（`authmgr-be`、`authmgr-be-impl`、`authmgr-be-storage-impl`）和 `authmgr-common`，外加一个 `secure-storage-aidl-wrapper`。AuthMgr 实现了 `hardware/interfaces/security/see/authmgr/IAuthMgrAuthorization.aidl`（在 `authmgr-fe/src/authorization.rs` 中引用），使用 DICE 证书链和策略（policies）对受保护虚拟机（protected VMs, pVMs）进行身份认证，使其能够访问安全端受信任应用：`AuthMgrFe::authenticate` 提交一个 `ExplicitKeyDiceCertChain` + `SignedConnectionRequest`，后端根据实例 ID（instance-id）和 DICE 模式去重实例，并执行回滚保护（rollback protection）。42 个提交为每个实例 ID 增加了两种 DICE 链模式、DICE 策略的覆盖点，以及安全存储的分阶段提交（staging/commit）和 `read_file`/`write_file` API。

### 新模块（New modules）

**`external/lfi/*` — LFI 工具链（外部，仅集成）。** 上游组件被引入以支持进程内沙箱：`lfi-verifier`（验证 ELF 仅发出沙箱安全指令）、`lfi-runtime`（`liblfi`：预留/映射沙箱地址空间，控制进出，模拟宿主调用）、`lfi-bind`（Go 跳板生成器）、`rlbox`/`rlbox-lfi`（具有 LFi 后端的 RLBox API），以及 `disarm`/`fadec`（供验证器使用的 AArch64/x86 解码器）。集成，未修改：构建将 `liblfi` 和沙箱化的 `libopus_lfi` 链接到 `frameworks/av/media/module/libapexcodecs`，并且当设置了 `android.media.codec.in_process_sw_codec_lfi` 时（`frameworks/av/media/codec2/hal/client/client.cpp:1909,2034`），codec2 会走进程内路径——在编解码器进程内运行不受信任的软件解码器，内存安全由经过验证的代码而非独立进程来保证。

**`external/keyattestation` — Android 密钥证明验证器（外部，仅集成）。** 一个 Kotlin 库（`Android.bp` 构建 `java_library "keyattestation"`，对 `//frameworks/base/core/java` 和厂商可见），用于验证由 KeyMint/RKP 生成的密钥证明证书链。其 `Verifier` 接收信任锚（trust-anchor）、吊销序列（revoked-serial）和时间源，返回一个 `VerificationResult`，暴露被证明的公钥、安全级别、验证启动状态（verified-boot state）和设备信息，并支持可插拔的 `ChallengeChecker`。它自带根证书集（`roots.json`，`keyattestation_roots` 文件组），从 `github.com/android/keyattestation` 镜像。

### 架构变更（Architecture changes）

**KeyMint 及其相关服务移入受保护虚拟机（keymint-in-vm）。** 本周期最大的 sepolicy 主题（`system/sepolicy`，452 个提交）是从虚拟机内部暴露硬件安全 HAL。定义了新的 `accessor` 服务支持，并为 `IRemotelyProvisionedComponent`、`ISecureClock`、`ISharedSecret`、`IProvisioning` 以及（单独地）`gatekeeper-in-vm` 的 `IGatekeeper` 添加了访问器权限。在 `service_contexts` 中添加了 `ISharedSecret/security_vm` 和一个 KeyMint 配置服务上下文。效果：KeyMint、RKP、SecureClock、SharedSecret 和 Gatekeeper 可以在 `security_vm`（Microdroid/pVM）中运行，平台通过访问器服务（accessor services）而非宿主上的供应商 HIDL/AIDL HAL 来访问它们。这正是 AuthMgr 的 pVM 身份认证所支撑的内容。

**KeyMint 参考 TA 获得 ML-DSA（后量子）密钥支持。** `system/keymint`（63 个提交）为 Rust 参考 TA 增加了 ML-DSA 签名支持，包括 ML-DSA-87 和 PKCS#8 种子导入。Keystore2 随之更新：`system/security/keystore2/src/key_parameter.rs` 和 `security_level.rs` 处理 ML-DSA，指标记录 ML-DSA 变体，`Algorithm.aidl` 添加了枚举值。KeyMint 还重新设计了证明机制：从 `KeyParam` 列表中解析证明 ID，`Cow` 字符串保存应用证明 ID 和编码的信任根（Root-of-Trust），并在 HAL v5 / AIDL >= 500 中移除了销毁证明 ID 的功能。时间戳接口被整合到 KeyMint HAL 中（`hal_timestamp_service` 从 `hal_keymint` 中移除）。

下图展示了不受信任的软件编解码器如何在 LFI 下运行在受信任的 `swcodec` 进程内。

#### LFI 进程内软件编解码器沙箱流

```mermaid
flowchart TD
  subgraph build["Build time (Soong)"]
    SRC["libopus source"] --> LFIC["LFI compiler (-static-pie)"]
    LFIC --> BIND["lfi-bind: gen init + trampolines"]
    BIND --> VER["lfi-verifier: liblfiv (LFI_BOX_FULL)"]
    VER --> SBLIB["libopus_lfi (verified sandbox lib)"]
  end
  subgraph rt["Runtime: com.android.media.swcodec APEX process"]
    CLIENT["codec2 client (in_process_sw_codec_lfi flag)"] --> APEXC["libapexcodecs"]
    APEXC --> LIBLFI["liblfi runtime: reserve sandbox region + host calls"]
    LIBLFI --> SBLIB2["libopus_lfi runs in-process (boxrt + allocator)"]
  end
  SBLIB --> SBLIB2
```

### 值得注意的集成（Notable integrations）

- **RKP 模块**（`packages/modules/RemoteKeyProvisining`，即 `com.android.rkpd` APEX，55 个提交）：主要是加固而非新架构——当服务器省略或返回错误的供应 URL 时回退到默认供应 URL；在重复失败/启动时重置为默认配置；Widevine 供应移至请求 POST 主体，并取决于型号 + OEMCrypto/加密版本；通过 `UnverifiedDeviceInfo` 报告设备重置；支持更新的 `requestSignedCertificates` 服务器 API 和 Sigma。
- **Weaver 预热/超时标志**（`android.security.enable_weaver_warmup`、`enable_weaver_get_timeout`，位于 `frameworks/base/core/java/android/security/flags.aconfig`）被 `LockSettingsService` 和锁屏/提示 UI 使用，用于在凭据提示前预热 Weaver TA，减少新的节流路径下的解锁延迟。该框架标志与 Weaver v3 中新的 HAL 级 `IWeaver.warmUp()` 提示（`hardware/interfaces/weaver/aidl/android/hardware/weaver/IWeaver.aidl`）配对，允许安全元素在即将到来的读/写操作之前提前进入就绪状态。
- **HPKE JCA SPI**（`HpkeSpi`）。一个公有的混合公钥加密（Hybrid Public Key Encryption）服务提供者接口（Service-Provider Interface）出现在 `libcore/luni/src/main/java/android/crypto/hpke/HpkeSpi.java`；Conscrypt 注册了 `ConscryptHpke.<suite>` 条目，这些条目桥接到该 SPI（`external/conscrypt/.../AndroidHpkeSpi.java`）并路由到 BoringSSL，通过标准 JCA 提供者机制暴露 HPKE。
- **通过内核 ioctl 实现硬件包装的存储密钥（Hardware-wrapped storage keys）。** 元数据加密获得了一种新的包装密钥格式：`system/vold/MetadataCrypt.cpp` 解析 `wrappedkey` 以及原有的 `wrappedkey_v0` fstab 标志，一个 `KeyType` 枚举（`kRaw`/`kHwWrappedV0`/`kHwWrapped`，位于 `system/extras/libfscrypt/include/fscrypt/fscrypt.h`）驱动 `prepareKeyForUse()`，使得硬件包装的密钥材料能够到达 `dm-default-key` 内联加密引擎，而绝不会以明文形式出现。
- **锁屏锁定 UX（Lock-screen lockout UX）。** `LockPatternUtils.getLockoutEndTime(int)`（`frameworks/base/core/java/com/android/internal/widget/LockPatternUtils.java`，由 `ILockSettings.aidl` 支持）返回被节流的用户何时可以再次重试；一个新的 `config_lockscreenLockoutShortlink` 字符串在锁定 UI 中显示一个账户恢复链接。
- **SEPolicy `memfd_class` / `memfd_file`。** 当内核启用 `memfd_class` 策略能力时，`memfd_create()` 描述符被标记为新的 `memfd_file` SELinux 类（`system/sepolicy/private/security_classes`），而非通用的 `file`；Android 17 的策略在其允许规则（`domain.te`、`app.te`）中使用了名称 `memfd_file`，因此设备必须启用该能力以匹配已发布的策略。
- **PCC（Private Compute Core）** 在 sepolicy 中被授予 keystore 访问权限（“允许来自 PCC 内的 keystore 操作”）。
- **API 37 上的按应用（Per-app）Keystore 密钥限制。** `keystore2` 限制单个 UID 可以持有的密钥数量：所有应用的默认回退值为 `DEFAULT_PER_UID_KEY_LIMIT = 200_000`；面向 Android 17 的应用则使用更严格的 `API_37_PER_UID_KEY_LIMIT = 50_000`（`system/security/keystore2/src/security_level.rs:79/82`）。强制执行由 `limit_keys_per_uid` aconfig 标志控制（`security_level.rs:563`，在第 584 行检查）；每个 UID 的计数通过 `KEYS_PER_UID_MAX_UIDS`/`KEYS_PER_UID_MIN_KEY_COUNT`（`maintenance.rs:436`）暴露用于诊断。参见第 40 章第 40.10.10 节。
## D.10 UI 框架

在 Android 16 到 Android 17 发布分支之间，UI 框架仓库的最大变动发生在桌面窗口化路径（Launcher3，1978 次提交）、图形栈（ANGLE 晋升为默认 GLES 驱动程序，1335 次提交）以及共享的 SystemUI/主题库中。

### 新模块

`frameworks/libs/systemui` 新增了一个独立的 `dynamiccolors` Android 库（`frameworks/libs/systemui/dynamiccolors/Android.bp`），携带亮色和暗色 Material 颜色资源（`res/values/colors.xml`、`res/values-night/colors.xml`），以便在不引入整个 Monet 栈的情况下使用动态色调色板。

Launcher3 的最近应用/概览视图现在以*窗口化*表面形式构建，而不是作为完整的 Activity。新的 `com.android.quickstep.window` 包（`quickstep/src/com/android/quickstep/window/RecentsWindowManager.kt`、`RecentsWindowContext.kt`、`RecentsWindowRootView.kt`、`RecentsWindowSwipeHandler.java`、`RecentsWindowTracker.kt`）将 Overview 托管在 `WindowlessWindowManager` / `SurfaceControlViewHost` 中，并通过 `RecentsWindowFlags` 控制，从而使 Overview 能够与自由形态桌面窗口在同一显示屏上共存。

### 架构变更

**每显示屏任务栏。** 任务栏状态不再是单一的全局变量；它通过 `DisplayModel<PerDisplayTaskbarResource>` 按显示屏为键（`quickstep/src/com/android/quickstep/DisplayModel.kt`，由 `SparseArray` 和 `PerDisplayRepository` 支持）。`TaskbarManagerImpl`（`quickstep/src/com/android/launcher3/taskbar/TaskbarManagerImpl.java`）持有一个 `mPrimaryDisplayId` 以及一个 `mResources` 的 `DisplayModel`，并为每个显示屏创建/重建一个 `TaskbarActivityContext`（`getTaskbarForDisplay`、`recreateTaskbarForDisplay`）。每个 `PerDisplayTaskbarResource` 拥有自己的窗口上下文、配置变更回调和广播接收器，从而在桌面模式下于外部/连接显示屏上实现独立的任务栏。

**Launcher 中的桌面窗口化。** `TaskbarDesktopModeController`（`quickstep/src/com/android/launcher3/taskbar/TaskbarDesktopModeController.kt`）监听 `DesktopVisibilityController` 并提供显示屏范围查询（`isInDesktopMode(displayId)`）。`TaskbarRecentAppsController.kt` 根据模式切换任务栏的应用列表：全屏模式显示最近任务，桌面模式显示当前*正在运行*的任务作为 `GroupTask`。桌面应用启动通过新的 `com.android.launcher3.desktop` 包中的专用远程过渡进行路由（`DesktopAppLaunchTransitionManager.kt` 等），桌面模式通过 `DesktopStateProvider.kt` 解析，现已由平台 `android.window.DesktopExperienceFlags` 机制控制，而非 Launcher 的临时标志。

#### Launcher3 桌面窗口化表面所有权

```mermaid
flowchart TD
    DM["DisplayModel&lt;PerDisplayTaskbarResource&gt;<br/>(SparseArray keyed by displayId)"]
    TM["TaskbarManagerImpl<br/>(per-display TaskbarActivityContext)"]
    DVC["DesktopVisibilityController"]
    TDC["TaskbarDesktopModeController"]
    RAC["TaskbarRecentAppsController<br/>(running apps in desktop mode)"]
    RWM["RecentsWindowManager<br/>(Overview in WindowlessWindowManager)"]
    DT["DesktopAppLaunch* transitions"]

    DM --> TM
    TM --> TDC
    DVC --> TDC
    TDC --> RAC
    TM --> RWM
    TDC --> DT
```

**多种子 Material 色彩方案。** `ColorScheme`（`frameworks/libs/systemui/monet/src/com/android/systemui/monet/ColorScheme.java`）现在接受一组种子颜色——一个 `private final List<Integer> mSeeds` 字段、一个 `ColorScheme(List<Integer> seeds， boolean isDark, ...)` 构造函数和 `getSeeds()` 访问器——因此一张壁纸可以驱动多个调色板，而不仅仅是一个主导种子。

### 值得注意的集成

**ANGLE 作为默认 GLES 驱动程序。** Android 17 在每个基础系统镜像中内置了 ANGLE（GLES-over-Vulkan）驱动程序：`base_system.mk` 无条件地将 `libEGL_angle`、`libGLESv1_CM_angle` 和 `libGLESv2_angle` 添加到 `PRODUCT_PACKAGES`（`build/make/target/product/base_system.mk:493`）。产品可以通过继承 `angle_default.mk` 使 ANGLE 成为*默认* GLES 实现，该文件通过 `PRODUCT_SYSTEM_EXT_PROPERTIES` 设置 `persist.graphics.egl=angle`。设置该属性后，平台 EGL 加载器将 `libEGL`/`libGLESv2` 解析为 ANGLE 而非供应商 GL 驱动程序，因此每个 GLES 应用都通过 ANGLE 的转换器运行在 Vulkan 之上——一个通过一致性测试、与驱动程序无关的前端。（1335 次 ANGLE 提交是上游刷新；只有上述构建时集成是平台可见的。）

**SurfaceFlinger RenderEngine 迁移至 Vulkan/Graphite。** 同一 Vulkan 融合的合成器端。`RenderEngine` 通过 `frameworks/native/services/surfaceflinger/surfaceflinger_flags*.aconfig` 中的标志阶梯脱离 GL：`vulkan_renderengine`（"在切换到 Graphite 之前，在 RenderEngine 中使用 Vulkan 后端"）选择 `GaneshVkRenderEngine`，而 `graphite_renderengine` / `force_compile_graphite_renderengine` 加上分阶段的 `graphite_renderengine_preview_rollout`、`graphite_renderengine_preview2_rollout`（17 中新增）和 `graphite_renderengine_desktop_rollout` 标志——每个均受设备特定的 `debug.renderengine.graphite*_optin` 系统属性控制——启用 Skia 的**仅 Vulkan** `GraphiteVkRenderEngine`。17 中新增的支持机制包括管线预编译/预热可观测性（`skia/compat/PipelineCallbackHandler.{h,cpp}`、`Base64.{h,cpp}`）以及一个每上下文的 `CacheManagementPolicy` 枚举（`SkiaRenderEngine.h`），用于在现在频繁的保护/非保护上下文切换中防止过早清理 GPU 资源。Ganesh（GL/Vulkan）仍是默认选项；Graphite 按设备逐步推出。完整说明请参见第 13 章（第 13.9.2 节和第 13.43 节）。

**壁纸/主题 UI 中的主题服务。** WallpaperPicker2 现在通过平台主题服务路由颜色叠加应用，受框架标志 `android.server.Flags.enableThemeService`（`packages/apps/WallpaperPicker2/src/com/android/wallpaper/config/BaseFlags.kt`、`isThemeServiceEnabled()`）控制，同时还包括壁纸轮播中的桌面形态因子工作以及主屏幕的命名自定义图标主题。
## D.11 系统应用

Android 17 平台特性的入口体现在两个应用中：**设置（Settings）**（2145 个提交，第二大应用增量）和 **DocumentsUI**（667 个提交）。设置新增了功能仪表盘（监督、桌面体验），并持续推进偏好框架迁移；DocumentsUI 重新设计了文件信息体验、重构了搜索功能，并针对桌面/大屏幕进行了优化。

### 新模块

**设置：监督仪表盘。** 17 中最重要的新设置界面是家长监督区域，这是 `src/com/android/settings/supervision/` 下的一个新包（首次提交 2025-01-21），基于平台 `android.app.supervision.SupervisionManager` 和新角色 `ROLE_SUPERVISION` 构建。着陆页 `SupervisionDashboardScreen.kt` 提供了一个主开关、动态构建的功能列表以及 PIN 管理入口。子区域包括：

- `webcontentfilters/` — 安全搜索/安全网站开关，以及按应用划分的浏览器/搜索过滤器界面。
- `appstorefilters/` — 应用商店内容过滤（`SupervisionAppStoreFiltersScreen.kt`）。
- `credentialmanagement/` — 监督 PIN 的设置/更改/删除与恢复（`SupervisionPinManagementScreen.kt`、`SupervisionPinRecoveryActivity.kt`）。
- `ipc/` — 一个 `SupervisionMessengerClient` 以及请求/响应数据类，允许监督客户端应用将偏好设置和被监督的应用列表注入仪表盘。

设置/拆除使用专门的 Activity（`SetupSupervisionActivity.kt`、`EnableSupervisionActivity.kt`、`DisableSupervisionActivity.kt`），并由 `android.app.supervision.flags.Flags`（例如 `enableSupervisionSettingsUiUpdates`）控制开启。

**设置：桌面体验开发者开关。** 在开发者选项下新增了一个包 `src/com/android/settings/development/desktopexperience/`（首次提交 2025-02-13），展示了桌面窗口化工作：`DesktopExperiencePreferenceController.java`（主开关 `override_desktop_experience_features`，由 `Settings.Global.DEVELOPMENT_OVERRIDE_DESKTOP_EXPERIENCE_FEATURES` 和 `android.window.DesktopModeFlags` 支持），以及 `DesktopModePreferenceController`、`DesktopModeSecondaryDisplayPreferenceController`、`FreeformWindowsPreferenceController`——这些是连接显示器/桌面模式的入口。

### 架构变更

**设置：持续的 Catalyst 偏好界面迁移。** 越来越多的界面使用 Kotlin 类，并通过 `@ProvidePreferenceScreen` 注解实现 `settingslib.metadata` 接口（`PreferenceScreenMixin`、`PreferenceAvailabilityProvider`、`PreferenceLifecycleProvider`），取代了之前的 XML + `PreferenceController` 对。自 16 分支以来，新增了约 217 个 `*Screen.kt` 文件；现在约 233 个文件引用了 `@ProvidePreferenceScreen`。框架还提供了 App Functions 元数据，因此每个迁移后的界面都同时作为机器可读的表面，供设备端代理使用。

**DocumentsUI：功能开关统一到 `FlagUtils`。** 几乎每个行为变更都通过单一的 `src/com/android/documentsui/util/FlagUtils.kt`（本轮新增）进行控制，集中了约 24 个 aconfig 标志并提供了开发者覆写——这是最清晰的变更映射：`isUseMaterial3FlagEnabled`、`isSearchV2Enabled`、`isGetInfoDialogEnabled`、`isUsePeekPreviewFlagEnabled`、`isDesktopFileHandlingFlagEnabled`、`isDesktopUxPhase2FlagEnabled`、`isSingleClickToSelectEnabled`、`isTrashFlowEnabled`、`isUseApprovedDocumentHandlerEnabled`、`isMovingContentIntoPrivateSpaceEnabled`、`isUseLocalSearchProviderEnabled` 等。多个开关与 `isUseMaterial3FlagEnabled()` 进行与运算，因此 Material 3 重新设计是其他功能依赖的总开关。

### 值得注意的集成

**DocumentsUI：“获取信息”/元数据重新设计。** 新增了 `src/com/android/documentsui/files/getinfo/` 包（`GetInfoDialogFragment.kt`、`GetInfoViewModel.kt`、`MetadataUtils.kt`）和 `peek/` 包（`PeekFragment.kt`、`PeekViewManager.kt`、`Metadata*SheetController.kt`），添加了丰富的文件详情对话框和预览 peek，由 `isGetInfoDialogEnabled` / `isUsePeekPreviewFlagEnabled` 控制。响应式摘要列由 `dirlist/SummaryProviderManager.kt` 和 `SummaryConsentFragment.kt` 驱动。

**DocumentsUI：搜索 V2。** 在 `queries/` 下重建了搜索栈（`SearchOptionsController.kt`、`SearchOptionsState.kt`、`FileTypeOption.kt`、`LastModifiedOption.kt`、`SearchLocationOption.kt`），加上新的加载器（`loaders/SearchLoader.kt`、`loaders/QueryOptions.kt`），支持按类型/日期/位置进行过滤搜索，以及可选的本地搜索提供者（`isUseLocalSearchProviderEnabled`）。

**DocumentsUI：桌面/大屏幕优化。** 将侧边栏用 Kotlin 重写为 RecyclerView 导航栏（`sidebar/RecyclerRootsAdapter.kt`、`RootsRecyclerViewHandler.kt`）和 Kotlin 面包屑导航栈（`breadcrumbs/Breadcrumb{Controller,Model,View}.kt`），支持桌面 UX 第二阶段，同时支持单击选择和从其他应用拖放。

**DocumentsUI：已批准文档处理程序与私密空间。** 新增了 `approveddochandlers/` 包（`ApprovedDocHandlers.kt`、`ApprovedDocMenuController.kt`，由 `isUseApprovedDocumentHandlerEnabled` 控制），用于管理哪些应用可以通过基于签名的信任打开文档。文件选择器还增加了“将内容移动到私密空间”（`isMovingContentIntoPrivateSpaceEnabled`）功能，以及新的 `picker/TrampolineActivity.kt` / `PickFilesFragment.kt`。

**联系人选择器隐私 API。** 一个新的应用无关的联系人选择器（`ACTION_PICK_CONTACTS`，应用 `packages/apps/ContactsPicker`，提供者 `packages/providers/ContactsProvider/.../picker/ContactsPickerSessionProvider.java`）返回一个短期有效的会话 URI，仅允许对用户选中的行进行临时读取访问，这样应用无需持有 `READ_CONTACTS` 权限即可请求单个联系人。

**设置智能应用。** 设置搜索移至一个独立的 APK `packages/apps/SettingsIntelligence`（`com.android.settings.intelligence`），该 APK 拥有 FTS 搜索索引（`search_index.db`）和推荐排序，对所有 `SearchIndexablesProvider` 进行索引，而不仅限于设置应用。

**位置隐私指示器。** SystemUI 将位置指示器重新设计为一个独立的隐私芯片，由 `android.location.flags.location_indicators_enabled` 控制（`frameworks/base/location/java/android/location/flags/location.aconfig`，在 `frameworks/base/packages/SystemUI/.../privacy/` 中使用），保持时间更长，并提供了可选的轮廓样式，与相机/麦克风芯片分开。

**取色器应用。** 新增了 `packages/apps/EyeDropper`（`com.android.eyedropper`，由 `enable_eye_dropper_api` 控制），响应 `OPEN_EYE_DROPPER` Intent，返回用户点击像素的 ARGB 值，提供了一个系统颜色选择器，任何应用都可以调用。
## D.12 AI 与设备（AI & Devices）

Android 17 将端侧 AI（on-device AI）进一步深入平台：新增了 NPU 管理器主线模块（NPU Manager mainline module），用于仲裁对神经加速器的访问；新增了个人上下文系统应用（PersonalContext system app），构建端侧个人上下文（personal-context）层；首次引入 Khronos OpenXR SDK 头文件的供应商化，并附带标志门控的 Android XR API 表面（涵盖头戴式设备和 MicroXR 眼镜）。CHRE 新增了一个高吞吐量数据流子系统，用于常开传感。

### 新项目（New projects）

`packages/modules/NpuManager` 是一个新启动的 APEX（`com.android.npumanager`，`min_sdk_version: 36`），在 17 中提供了自己的模块 SDK（`apex/Android.bp` 定义了 `npumanager-module-sdk`）。它由发布标志 `RELEASE_NPUMANAGER_MODULE` 和 aconfig 标志 `npumanager_enabled`（`machine_learning` 命名空间，`flags/npumanager_flags.aconfig`）门控，并贡献了一个启动类路径（bootclasspath）片段（`framework-npumanager`）和一个系统服务（systemserver）片段（`service-npumanager`）。详见下文“新模块”部分。

`packages/apps/PersonalContext`（`com.android.personalcontext`）是一个新的特权、平台签名、`product_specific` 系统应用（`Android.bp` 中的 `PersonalContext_defaults`：`privileged: true`，`certificate: "platform"`），构建一个端侧个人上下文层，为助手风格界面提供数据。其 `AndroidManifest.xml` 声明了 `ContextUnderstanderService` 实现（`ChatUnderstanderService`、`NotificationUnderstanderService`、`ContextMenuUnderstanderService`，位于 `src/com/android/personalcontext/understander/` 下），绑定到 `android.service.personalcontext.UnderstanderService`，并由 `BIND_CONTEXT_COMPONENT_SERVICE` 保护。

其工作组件标记为 `android:privateComputeCore`，该应用持有新的 `PERSONAL_CONTEXT_*` 权限（`PUBLISH_INSIGHTS`、`READ_SETTINGS`、`RECEIVE_HINTS`）以及 `USE_ON_DEVICE_INTELLIGENCE`，因此在私有计算核心（Private Compute Core）沙箱中运行，并与端侧模型（而非网络）通信。源子包（`memorygeneration/`、`magicrecall/`、`magicactions/`、`appfunctions/`、`aicore/`、基于 AppSearch 的 `storage/appsearch/`）指向个人记忆存储，用于驱动回忆和“魔法动作”建议，由 aconfig 主标志 `enable_osi`（`personal_context` 命名空间）门控。

### 新模块（New modules）

NpuManager 在竞争的应用之间复用端侧神经加速器。框架表面是 `@SystemApi`、`@FlaggedApi` 门控的 `NpuManager` 类（`Context.NPU_SERVICE`），位于 `framework/java/android/npumanager/NpuManager.java`。应用无法直接访问原始 NPU，而是请求加载模型的许可，服务在合适时响应。Binder 契约（`framework/java/android/npumanager/INpuManagerService.aidl`）包含准入控制加内存管理：

- `canLoadModel`、`cancelModelLoad`、`notifyModelLoaded`、`notifyModelUnloaded`、`setPolicy`
- `createAllocator(INpuAllocatorCallback)` 返回 `INpuAllocator`。

系统服务端（`service/java/com/android/server/npumanager/`，`NpuManagerService` / `NpuManagerServiceImpl`）实现了抽象 `NpuModelLoadingPolicy` 后面的可插拔模型加载策略：`BudgetModelLoadingPolicy`（基于 `KEY_MAX_BUDGET` 和粗粒度 `NpuModelSize` 桶（<1GB / 1-2GB / >2GB）的内存预算仲裁）、`TurnTakingModelLoadingPolicy`、`StatusQuoModelLoadingPolicy`，所有策略由 `PriorityManager` 支持。原生缓冲区管理基于 Rust（`service/jni/lib.rs`、`ndk/*.rs`），并通过 C NDK 表面（`ndk/include/android/npumanager/buffer.h`）暴露，`ANpuBuffer` 优先级范围为 0-1000。

该模块与新的供应商 HAL `android.hardware.npu`（`hardware/interfaces/npu/`，AIDL v1）配对，NpuManager 通过该 HAL 将每个应用的优先级告知 NPU，并接收工作回调（`IScheduling`、`ISchedulingCallback`、`WorkInfo`、`StartReason`、`EndReason`、`SchedulingConfig`）。

#### NpuManager 准入控制流（NpuManager admission-control flow）

```mermaid
flowchart LR
    App["App<br/>(NpuManager API)"] -->|"canLoadModel(request)"| Svc["NpuManagerServiceImpl<br/>(system server)"]
    Svc --> Policy["NpuModelLoadingPolicy<br/>(Budget | TurnTaking | StatusQuo)"]
    Policy --> Prio["PriorityManager"]
    Svc -->|"set priority / get WorkInfo"| HAL["android.hardware.npu HAL<br/>(IScheduling)"]
    HAL -.->|"ISchedulingCallback<br/>(StartReason/EndReason)"| Svc
    Svc -.->|"IModelLoadCallback<br/>(onCanLoadModel | onRequestUnloadModel)"| App
    Svc --> Alloc["INpuAllocator<br/>(Rust NDK ANpuBuffer)"]
```

### 架构变化（Architecture changes）

CHRE（`system/chre`，536 次提交）新增了一个**数据流**子系统，用于在单个源与多个接收端（nanoapps 和其他端点）之间进行高吞吐量流式传输，使用共享内存区域以减少拷贝。公共 API 是 `chre_api/include/chre_api/chre/data_flow.h`（事件 `CHRE_EVENT_DATA_FLOW_CREATED`、`_SINK_CREATED`、`_ALERT`、`_SINK_CONFIGURE_DONE`；调用如 `chreDataFlowSinkEnable()`）。流通过源消息中心 ID 加数据流 ID 进行标识，与端点/消息中心模型对齐；参考实现位于 `system/chre/data_flow/`（共享区域核心 + 主机端管理器），新增的 `WakeupStatsManager` 集中了主机唤醒归因。这些共同针对低功耗、常开传感和机器学习卸载，而无需唤醒应用处理器。

`packages/modules/OnDevicePersonalization` 在 17 中重新打包/移动，保留了其私有计算模型：框架 + 系统服务（`framework/`、`systemservice/`）、一个 `pluginlib/` 沙箱，以及一个用于联邦学习/分析（federated learning/analytics）的 `federatedcompute/` 子树，使个性化信号保持在端侧。

### 值得注意的集成（Notable integrations）

**Android XR：仅 API 脚手架。** `external/openxr-sdk`（Khronos OpenXR SDK，`release-1.1.50`）是新增的只读供应商化版本：其 `Android.bp` 在 `include/` 上构建了一个 `cc_library_headers { name: "openxr_headers" }` —— 即 OpenXR 头文件，没有加载器，也没有树内消费者。匹配的框架表面在 `frameworks/base/core/api/current.txt` 中同样处于休眠状态：`FEATURE_XR_API_OPENXR`（"android.software.xr.api.openxr"）和 `FEATURE_XR_API_SPATIAL`；`FEATURE_XR_INPUT_*` 字符串（控制器、眼动追踪、手部追踪）；`XrWindowProperties` 及其全空间和家庭空间活动启动模式；`DisplayManager.DISPLAY_CATEGORY_XR_PROJECTED`；以及危险的身体/环境追踪权限加 AppOps（`EYE_TRACKING_COARSE/FINE`、`FACE_TRACKING`、`HAND_TRACKING`、`HEAD_TRACKING`、`SCENE_UNDERSTANDING_COARSE/FINE`）全部由 `@FlaggedApi` 门控，通过 `android.xr.xr_manifest_entries` aconfig 标志（`core/java/android/content/pm/xr.aconfig`）控制，默认禁用。框架明确说明：运行时、合成器（compositor）、OpenXR 加载器以及场景/空间 SDK 不在 AOSP 中——由供应商运行时加上树外的 Jetpack XR SDK 提供。上游唯一的 XR 行为代码是头戴式设备端的记录器 statsd 原子（`frameworks/proto_logging/stats/atoms/xr/recorder/`，`XrRecorderSessionStatusReported`）。

**MicroXR：XR 眼镜外设类。** 与头戴式设备表面不同，轻量级可穿戴 XR 眼镜由另一个标志单独控制：`com.android.microxr` 的 `xr_glasses_feature`（`frameworks/base/core/java/android/content/pm/glasses.aconfig`，也默认关闭）。它门控了 `FEATURE_XR_PERIPHERAL`（`android.hardware.type.xr_peripheral`），这是一个设备类标记（相当于 `FEATURE_PC` / `FEATURE_WATCH`），其 `PackageManager` javadoc 将 XR 外设定义为一个可穿戴的全栈 Android 设备，没有用户可安装的应用，可能需要配套设备进行交互。与休眠的头戴式设备功能不同，此标记实际上在树内被读取：WiFi（`WifiGlobals`）、蓝牙音频（`Util.isXrDevice()`）和 MediaProvider 都通过 `hasSystemFeature(FEATURE_XR_PERIPHERAL)` 分支将眼镜视为受限设备类。其眼镜遥测数据位于 `frameworks/proto_logging/stats/atoms/microxr/`（`MicroXrDonDoffStateChanged` 用于佩戴/摘除状态，`MicroXrPhotoCaptured` / `MicroXrVideoCaptured` 用于按钮或语音触发的捕获，`MicroXrMcuCrashOccurred` 用于单独的 MCU）。AOSP 中没有提供 MicroXR 模块、服务、HAL 或设备目标。

Health Connect（`packages/modules/HealthFitness`，689 次提交）主要是增量 API/UX 工作：新增批量 `grantHealthPermissions` / `revokeHealthPermissions` API，从步数数据推导距离和卡路里，减少 Changelogs API 中的转换层，并持续构建跨设备“匹配”（matchmaking）/设备数据提供者流程（`service/.../onboarding/matchmaking/`、`apk/src/.../controller/matchmaking/`、`.../newDevices/DeviceDataProvider*`）。

**CompanionDeviceManager：设备信任和电源豁免处理器。** CDM 服务在 17 中新增了两个处理器包，均位于 `frameworks/base/services/companion/java/com/android/server/companion/` 下：`devicetrust/`（`TrustedDeviceProcessor`、`TrustedDeviceStore`）用于受信任设备密钥交换，以及 `powerexemption/`（`CompanionExemptionProcessor`、`CompanionExemptionStore`）用于电源和自动撤销豁免。现有的 `actionrequest/` 处理器（自 16 以来就已存在）新增了更多结果常量。`AssociationRequest`（`frameworks/base/core/java/android/companion/AssociationRequest.java`，标志 `FLAG_BAND_DEVICE_PROFILE` / `FLAG_ENABLE_MEDICAL_PROFILE`）中的 `DEVICE_PROFILE_FITNESS_TRACKER` / `DEVICE_PROFILE_MEDICAL` 关联配置文件已在 Android 16 中提供，因此它们不是 16 到 17 的新增内容。

**Handoff（任务连续性）：跨设备活动连续性。** Android 17 在 CDM 传输层之上增加了面向用户的 Handoff 功能。活动通过 `Activity.setHandoffEnabled()` 选择加入，并通过 `onHandoffActivityDataRequested()`（`frameworks/base/core/java/android/app/Activity.java:7789`/10240）提供可恢复状态，返回一个 `HandoffActivityData` —— 包含一个 `ComponentName`、一个 `PersistableBundle` 附加数据以及一个可选的 web `fallbackUri`（`HandoffActivityData.java:48`）。新的 `TaskContinuityManager` 系统服务（`@SystemService(Context.TASK_CONTINUITY_SERVICE)`）及其 `RemoteTask` 描述符允许启动器（launcher）展示来自已配对设备的任务；负载作为 `MESSAGE_ONEWAY_TASK_CONTINUITY`（`CompanionDeviceManager.java:361`）通过两台真实用户拥有的设备之间的安全 CDM 通道传输。由 aconfig 标志 `task_continuity`（`frameworks/base/core/java/android/companion/flags.aconfig:69`，命名空间 `companion`）/ `CompanionDeviceManager.FLAG_TASK_CONTINUITY` 门控。参见第 52 章，第 52.3.9 - 52.3.11 节。
## D.13 基础设施

Android 17 的构建和虚拟化基础设施在两个方向上推进。Soong 构建系统新增了第一类机器可读的「API/合规性」数据库，并继续从 Kati 时代的 Make 逻辑迁移；而 AVF（Android 虚拟化框架）将受保护虚拟机转化为支持多租户、可运行 Trusty 的平台。新增的顶级仓库 `tools/mainline` 承载了开源主线列车（mainline-train）构建工具。

### 新项目

**`tools/mainline`（主线列车构建工具）。** Android 17 新增了一个顶级仓库，用于组装主线「列车」（即作为整体发布的 APEX/APK 模块包）。其 `train_build/` 目录包含一组 Python 宿主机二进制文件和库（`tools/mainline/train_build/Android.bp`），实现了将每个模块的制品转换为经过签名和版本化的列车的步骤：

- `trim_action.py` 将捆绑的 APEX 裁剪为目标所需的架构，将模块的 ABI 映射到 DCLA 架构集（`DCLA_ARCH_BY_MODULE_ARCH`）。
- `dcla_build_action.py` 构建共享的「DCLA」库 APEX（`com.google.mainline.primary.libs` / `...go.primary.libs`），用于对跨模块的通用原生库进行去重（`BIG_ANDROID_DCLA`/`GO_DCLA`）。
- `versioning_action.py` 提升模块版本号；`pack_action.py` 打包结果。
- `generic_train_build_action.py` 和 `primary_train_build_action.py` 作为编排器，将每个列车建模为 `TrainBuildSpec`，并根据 `TrainType`（TELEMETRY、ADSERVICES、NPU、NONUPDATABLE、TIMEZONE、PRELOAD、Go 变体）进行分发。

大部分旧版模拟数据和专有脚本已移至 `vendor/google/train_build`；留在 AOSP 中的是可复用的裁剪/DCLA/版本管理/打包机制以及宿主机单元测试。

### 新模块

**`cipd_package`（`build/soong/android/cipd/cipd_package.go`）。** 一种新的 Soong 模块类型，在构建时从 CIPD（Chrome 基础设施包部署）获取预构建制品，并发布一个包含完整包名和固定版本的 `CipdPackageInfoProvider`。受限的 `cipdPool`（深度 8）限制了并发获取数量。许多 `prebuilt_*` 模块类型现在会记录其 CIPD 源，以便流入合规性元数据。

**`android_filesystem_prebuilt`（`build/soong/filesystem/prebuilt.go`）。** 一个通用的预构建镜像模块，将现有的系统镜像文件（`Src`）包装到常规的 `filesystem` 机制中，使得供应商提供的分区镜像能够像 Soong 构建的镜像一样参与打包和 AVB。

**`trusty_vm_signing_tool`（`packages/modules/Virtualization/guest/trusty/tools/Android.bp`）。** 一个新的 Rust 宿主机工具，用于为 pvmfw 签名 Trusty pVM 有效负载。

### 架构变更

**Soong API / 合规性数据库（`soong_api`）。** 构建系统中最大的变化是新增了一个单例 `soong_api_db`（`build/soong/soong_api/soong_api.go`），它会遍历每个模块代理并发出每个模块的 `SoongApiModuleRecord`（标识/类型、安装/构建的文件、许可证元数据、`trendy_team_id`、Java/CC/Rust 依赖边、CIPD 源），并将 `soong_api.json`/`.zip` 以及 SQLite 数据库 `soong_api.db` 导出到 `out/soong/soong_api/<product>/` 下。它取代了旧的 `metadata.db`/`metadata_db_loader` 系列，并支撑了 SBOM/出处（provenance）生成，替代了已移除的原生 gRPC 查询路径。

下面的流程图展示了模块提供者如何将数据馈送给下游的 SBOM/合规性工具所使用的数据库。

Soong API 数据库收集与导出流程

```mermaid
flowchart TD
    MODS["All module proxies<br/>(VisitAllModuleProxies)"] --> SING["soong_api_db singleton"]
    PROV["CommonModuleInfoProvider<br/>+ CipdPackageInfoProvider<br/>+ license/team providers"] --> SING
    SING -->|"one SoongApiModuleRecord<br/>per module"| EXP["exportRecords()"]
    EXP --> JSON["soong_api.json"]
    EXP --> ZIP["soong_api.zip"]
    EXP --> DB["soong_api.db<br/>(SQLite)"]
    DB --> SBOM["SBOM / compliance<br/>+ provenance"]
```

**部分分析和按需变体。** Soong 新增了一个可选的环境变量 `SOONG_PARTIAL_ANALYSIS`（`build/soong/ui/build/config.go`），用于将分析图限制在指定的目标集及其传递闭包内。Blueprint 新增了一个在部分分析之前运行的 `PrePartial()` 变异器组（`build/blueprint/context.go`），以及一个用于尚未加入构建图的模块组的「被动」`moduleGroup` 标志。变体系统转向了「按需变体」（VoD）：不再急切地为每个 os/arch/image 变体进行拆分，Blueprint 通过 `createVariantOnDemand`/`searchOnDemandVariant` 延迟创建和变异依赖变体。在过渡期间，为了正确性，保留了若干急切拆分的路径（测试模块类型、`PRODUCT_HOST_PACKAGES`、`vndk_prebuilt_library`）。

**发布配置的成熟化。** 属于 Make 时代的发布配置逻辑现在完全位于 Soong 之下（`build/soong/cmd/release_config/`），并且强制执行命名约定：映射文件必须命名为 `release_config_map.textproto`（`.../release_config_lib/release_configs.go`）。build/make 中新增 871 次提交、删除 154 次提交，主要是构建 ID 提升以及移除遗留产品条目，逐步淘汰 Kati 路径。

**Android Canary 发布渠道。** 除了构建变更外，发布*流程*还增加了一个持续的 Canary 渠道：从主干稳定分支切出的滚动构建会持续发布给测试人员，取代了周期性的开发者预览版。`CANARY` 代码名称映射到 API 级别 10000（`build/soong/android/api_levels.go`）；源码构建仍使用 `trunk_staging` 发布配置。

### 值得注意的集成

**AVF 多租户。** 从 Android 26Q2 开始，单个受保护虚拟机可以托管多个相互隔离的租户（`packages/modules/Virtualization/docs/multitenancy.md`）。虚拟机所有者分发一个经过签名的 `TenancyConfig`（位于 APK 内的 JSON 有效负载配置，通过 `VirtualMachineConfig#setPayloadConfigPath` 设置），其中声明了每个租户的 `package`、`[10000, 65534]` 范围内的唯一 `uid`、`min_version` 以及一个按构建风味映射签名哈希的 `expected_authority`。virtmgr 会根据操作系统的签名状态验证每个租户的 authority，并将其反映在 pVM 的 DICE 证书中；每个租户的 cgroup 和 SELinux 域实现了隔离，不匹配的有效负载会被丢弃。

**Trusty 作为 pVM。** Trusty 操作系统现在作为由 AVF 管理的受保护虚拟机运行（`packages/modules/Virtualization/guest/trusty/docs/trusty_vm.md`）。Trusty 内核新增了通过 PCI 的 virtio-vsock（用于宿主机/虚拟机 IPC）、通过 virtio-msg over FF-A 的 virtio-vsock（用于宿主机到安全世界 TEE 的不透明通道）、对 crosvm 生成的设备树（包括 pvmfw DICE 区域）的解析、PSCI CPU 开关以及 ARM TRNG 熵源。有效负载通过 Soong genrule 构建、签名（通过新的 `trusty_vm_signing_tool`）并打包给 pvmfw，生成位于 `.../guest/trusty/` 下的 `security_vm`/`test_vm` 镜像。

**Linux/终端虚拟机的虚拟机内代理和 pVM TEE 服务。** AVF 新增了 `linux_vm_manager`，这是一个用于 Linux/终端虚拟机的虚拟机内 Rust 代理（`packages/modules/Virtualization/guest/linux_vm_manager/`），它通过 vsock（`src/main.rs`）连接回宿主机，并注册一个 `IGuestAgent` binder，其处理器（例如 `shutdownAsync`）位于 `src/guest_agent.rs` 中。libavf LLNDK 还暴露了 `AVirtualMachineRawConfig_addTeeService`（`libs/libavf/include/android/virtualization.h`，`introduced=37`），允许受保护虚拟机声明其可能访问的 TrustZone/TEE 服务。
## D.14 设备支持

Android 17 最重要的设备支持变更是**软件定义车辆（SDV）**平台。SDV 并非单一仓库，而是以一个全新的顶层目录树（`system/software_defined_vehicle/`）加上参考设备（`device/google/sdv`）、新的 HAL 接口包（`hardware/sdv/interfaces`）以及一个汽车显示安全服务（`packages/services/display_safety`）的形式呈现。该模式是*无头*车辆 Android 系统：SDV「核心」在自身虚拟机中运行车辆服务，无用户界面，通过 SOME/IP 与一个或多个 AAOS 车载信息娱乐系统（IVI）虚拟机以及非 Android 汽车电子控制单元（ECU）通信。

### 新增项目

`manifest-snapshots/_compare/android-16.0.0_r4-to-android17-release/added-removed.txt` 列出了 84 个新增项目；其中 SDV 集群占绝大部分：

- **16 个新的 `system/software_defined_vehicle/*` 仓库**：`middleware`、`orchestration`、`some_ip`、`vsidl`、`telemetry`、`update_manager`、`sdv_gateway`、`lifecycle_management`、`health_monitor`、`service_bundles_registry`、`automotive_services`、`platform`、`common`、`samples`、`tools`、`vpm`。
- **`device/google/sdv`**（sha `f4bfa128`，分组 `swcar, pdk`）——包含所有 SDV lunch 目标的参考设备。
- **`device/google/sdv_display_safety`**（sha `0971a467`）——显示安全产品叠加层。
- **`hardware/sdv/interfaces`**——新的 SDV HAL/AIDL 合约包。
- **`packages/services/display_safety`**——汽车显示安全（「HARry」）服务。

`packages/services/Car`（Android Automotive CarService）是*移动/扩展*的现有仓库（561 次提交），而非新项目。

### 新增模块

根据 `device/google/sdv/sdv_core_base/sdv_packages_core_services.mk`，SDV 核心虚拟机安装了以下代理（agents）和 APEX：

- **通信栈（`middleware/`）**：`sdv_sd_agent`（服务发现）、`dt_agent`（数据通道发布/订阅，`com.android.sdv.dt`）、`rpcagent`（`middleware/rpc_agent`）；共享客户端库 `libsdv_comms`（`middleware/sdv_comms`），基于 `wire_format` 和 `transport`（Rust）。
- **生命周期与编排（Lifecycle & orchestration）**：`sdv_lifecycle_agent`、`lifecycle_service_bundle_runner`、`sdv_orchestration_agent`（`com.android.sdv.orchestrator`）、`sdv_service_bundles_registry_agent`——编排器根据 `orch_config.textproto` 驱动机器人生命周期。
- **VSIDL 工具链（主机端）**：`vsidlc`、`vsidl_rc_generator`、`someip_translation_generator`；设备端 `sdv_vsidl_provider_agent`。
- **SOME/IP**：`sdv_someip_stack_agent` + `vsomeip_config.json`、`sdv_someip_broker_agent_comms`。
- **平台/运维（Platform/ops）**：`sdv_health_monitor`、`sdv_update_manager_agent`、`sdv_diagnostics_agent`、`vepsm`（车辆电源状态管理器）。

`hardware/sdv/interfaces` 定义了稳定的 AIDL 接口面：`ISdvGateway`/`ISdvGatewaySession`（`sdv_gateway/google/sdv/gateway/`）、`IRpcAgent`（`middleware/rpc/`）、`IRegistry`（`service_bundles_registry/`，版本 3，位于 `aidl_api/` 下）、生命周期 `IService`/`IServiceManager`、车辆电源管理器 AIDL，以及特权服务发现/身份代理。

`packages/services/display_safety` 是一个 Rust 工作区（根目录 `Cargo.toml`），实现了 **HARry** 驾驶员界面（Driver-UI）运行时：`framework/`（Impeller 图形、音频、布局、监控）、`reference/`（`harry-app`、`safety-monitor`、ADAS 可视化），以及 `service/har-sdv-service`，其 `libhar_sdv_service_bundle` 发布车辆数据并通过中间件上的 gRPC 提供驾驶员界面服务。

### 架构变更

SDV 技术栈在 AAOS 之下（及旁边）构建了一层车辆服务织物。新增的目录树提供了通信中间件和代理；`device/google/sdv` 将它们组合成 lunch 目标；`hardware/sdv/interfaces` 定义了合约；CarService 和 IVI 虚拟机通过网关消费这些合约。

**Lunch 目标组合**（`device/google/sdv/AndroidProducts.mk`、`README.md`）：OEM 产品继承一个 SDV「基础」加上一个供应商目标。基础包括 `sdv_base`（仅通信栈）、`sdv_core_base`（完整 SDV 核心服务）、`sdv_media_base`（核心 + 媒体 API）和 `sdv_ivi_base`（一个 AAOS IVI，与其他虚拟机上的 SDV 服务通信）。示例目标 `sdv_core_cf`、`sdv_media_cf`、`sdv_ivi_cf`（Cuttlefish）及其 `*_arm64` 对等项可启动多个虚拟机实例（`cvd_config_sdv_core_instance{1,2,3}.json`）。

**VSIDL → 生成的 Rust。** 服务通过 `.vsidl` 服务包定义以及目录中的 `.proto` 消息模式描述。`vsidlc`（`vsidl/vsidlc`）遍历目录并生成 Rust 中间件绑定到 `generated_rs/`；`someip_translation_generator` 为标记为 `INTERPRET_AS_BYTES`（静态）或 `DYNAMIC_LIBRARY`（动态）的消息生成 SOME/IP↔proto 翻译代码。这是 SDV 中 AIDL 桩生成的等价物。

**车辆服务接口层。** 在虚拟机内部，通信栈分为服务发现、数据通道（命名发布/订阅主题）和 RPC（`IRpcAgent`）。跨虚拟机和跨 ECU 的流量通过 SOME/IP 栈代理和代理-中间件-通信层，使用 vsomeip 作为传输层。非 SDV 感知的原生/Java 应用通过 **SDV 网关**（`sdv_gateway/`）访问该织物：网关的 `vhal_proxy`（`libvhal_proxy`）允许 VHAL 服务调用 `initComms` 并发布车辆属性，受 `sdv_gateway_config.json`（`/vendor/etc/sdv_gateway_config.json`）控制，该配置按进程 UID 白名单列允许 SDV 包名。SDV-RPC 流量使用专用 VLAN（`androidboot.sdv.rpc.interface`，默认 `sdv_rpc`）。

**显示安全。** 在 IVI 侧，`packages/services/display_safety` 将 HARry 驾驶员界面作为 SDV 服务包（`har-sdv-service`）运行，并带有 `safety-monitor` 强制执行分心/安全约束。该提交将 ADAS 框架容器和 DriverUI SELinux 策略迁移到该仓库，并仅针对 SDV 构建提供 `com.google.display_safety.har.apex`。

该技术栈：

```mermaid
%% SDV stack: Core VM services, comm fabric, SOME/IP, and the IVI VM with display safety
graph TB
    subgraph CoreVM["SDV Core VM (headless)"]
        ORCH["Orchestration agent<br/>(orch_config.textproto)"]
        LCM["Lifecycle Manager<br/>+ bundle runner"]
        REG["Service Bundles Registry<br/>(IRegistry)"]
        HM["Health Monitor"]
        UM["Update Manager"]
        TEL["Telemetry"]
        BUNDLE["Service bundles<br/>(VSIDL generated_rs)"]
    end

    subgraph Comm["SDV middleware comm stack"]
        SD["Service Discovery<br/>(sd_agent)"]
        DT["Data Tunnel<br/>(pub/sub)"]
        RPC["RPC agent<br/>(IRpcAgent)"]
    end

    subgraph Wire["Cross-VM / cross-ECU"]
        SOMEIP["SOME/IP stack agent<br/>+ broker (vsomeip)"]
        ECU["External ECUs<br/>(non-Android)"]
    end

    subgraph IVI["AAOS IVI VM"]
        GW["SDV Gateway<br/>(ISdvGateway + vhal_proxy)"]
        VHAL["Vehicle HAL<br/>(sdv-emulator-service)"]
        CAR["CarService<br/>(packages/services/Car)"]
        DS["Display Safety / HARry<br/>(har-sdv-service)"]
    end

    ORCH --> LCM
    LCM --> BUNDLE
    REG --- ORCH
    BUNDLE --> SD
    BUNDLE --> DT
    BUNDLE --> RPC
    HM -.heartbeats.-> BUNDLE
    SD --> SOMEIP
    DT --> SOMEIP
    RPC --> SOMEIP
    SOMEIP <--> ECU
    GW --> RPC
    GW --> DT
    VHAL --> GW
    CAR --> VHAL
    DS --> GW
    UM -.OTA.-> BUNDLE
    TEL -.metrics.-> DT
```

### 值得注意的集成

- **CarService ↔ SDV。** `packages/services/Car`（迁移仓库，561 次提交）增加了 IVI 侧所需的驾驶员界面管道：`com.android.car.driverui` 私有应用权限和 `ACCESS_LOCAL_NETWORK` 默认授予，以及 SDV 代码检查器。IVI lunch 目标专门为 SDV 连接了 Vehicle HAL：`LOCAL_VHAL_PRODUCT_PACKAGE := android.hardware.automotive.vehicle@V1-sdv-emulator-service`（`device/google/sdv/sdv_ivi_cf/sdv_ivi_cf.mk`），因此 CarService 与最终由 SDV 核心通过网关提供的车辆属性进行通信。
- **AIDL 迁入 `hardware/sdv/interfaces`。** 多个接口集从 `system/` 移入新的 HAL 包：SDV 网关接口、服务包注册表 AIDL、vpm 稳定版 AIDL，以及（一次回退后）遥测 AIDL。这使得 SDV 硬件合约成为一个版本化、VINTF 稳定的接口面，独立于代理实现。
- **VHAL 代理桥接与 OEM/PDK。** `sdv_gateway/vhal_proxy`（`libvhal_proxy`、`config_loader`）允许未经修改的 VHAL 在白名单中的 SDV 包名下加入 SDV 织物。参考设备支持一个自定义的 `/oem_ab` 分区（`sdv_core_base/oem_ab/`）用于 OEM 服务包，核心目标可基于 PDK 构建（强制添加 SDV KeyMint，因为 PDK 测试时不含 `system/software_defined_vehicle/` 源码）。
- **安全模型。** 虚拟机级别的权限是一个 ID 为 `com.oem.sdv.authz` 的 APEX（参考 `com.oem.sdv.authz.allow_all.{core,ivi}`）；网关配置还通过 UID 限制原生客户端，中间件带有 `crypto_rpc` 和 `service_authz` 用于认证 RPC。
- **大屏应用兼容性 RRO 开关。** 新的运行时叠加配置布尔值用于调整大屏/折叠屏行为：`config_isCameraCompatSimulateRequestedOrientationTreatmentEnabled`（以及横屏变体）通过 `AppCompatCameraSimReqOrientationPolicy`（`frameworks/base/services/core/java/com/android/server/wm/AppCompatConfiguration.java`）驱动相机兼容性信箱模式；`config_enableSelfKillRecoveryBetweenInternalDisplays`（`frameworks/base/core/res/res/values/config.xml`）允许在折叠过渡期间自我终止的应用被重新启动以保持其会话。
## D.15 实践

实用开发/测试工具改动适度：Cuttlefish（乌贼）新增一个桌面产品、统一 VKMS 控制器、NPU HAL 和 AiSeal（设备端 AI 密封）集成（共 290 次提交），Traceur 新增两个 Perfetto 跟踪类别。

### 新项目

`vsoc_x86_64_only/desktop/` 是新的 Cuttlefish 产品 `aosp_cf_x86_64_desktop`（在 `AndroidProducts.mk:40` 中注册），面向 Android 桌面形态。它仅支持 HSUM（`PRODUCT_USE_HSUM := true`）、仅 64 位、使用带 lz4 虚拟-AB 压缩的动态分区，并附带一个 `desktop_init_dev_config` 服务，首次启动时选择 APEX/设备配置（`shared/desktop/common.mk`）。该产品默认开启 verity+encryption，启用 Trusty gatekeeper/keymint 以及 `pvmfw-cf`（`vsoc_x86_64_only/desktop/desktop.mk`）。

### 新模块

- `guest/commands/vkms_controller/` 是一个新的客户机端二进制程序，用于虚拟内核模式设置（`main.cpp`）。它整合了分散的 VKMS 逻辑，使主机 CLI 成为无状态的 `adb shell vkms_controller ...` 代理，测试框架共享同一设置路径，客户机将虚拟硬件（ConfigFS 索引）与 SurfaceFlinger 显示 ID 关联。以 `vendor` 分区 `cc_binary` 形式发布（`guest/commands/vkms_controller/Android.bp`）。
- NPU 支持：`shared/device.mk:489` 安装 `com.android.hardware.npu.cf` HAL APEX，并将 `android.hardware.npu.xml` 复制为供应商功能权限，在虚拟设备上宣告新的 NPU HAL 接口。

### 架构变更

- AiSeal（设备端 AI 密封）现已通过 `shared/aiseal/device_vendor.mk` 接入 Cuttlefish，受 `RELEASE_AISEAL_FRAMEWORK` 控制，并在 AppSearch 可选启用。由于 Cuttlefish 不支持受保护 VM，它强制设置 `service.aiseal.protected_vm=0`，在非受保护 VM 中运行 AiSeal；`aosp_cf_x86_64_only_phone` 选择启用该功能。
- 主机工具清理：acloud 转换器已从 Cuttlefish 主机包中删除，`cvd-host-package` 现在以沙盒（Sbox）方式构建，并使用增量遍历依赖跟踪，提高开发者主机 tarball 的可复现性。
- 变体数量不变，但在所有四个 `minidroid` 目标（`vsoc_{arm64,arm,riscv64,x86_64}_minidroid`）以及用于验证 16 KB 页构建的页面大小无关产品 `vsoc_x86_64_pgagnostic` / `vsoc_arm64_pgagnostic` 上均得到确认。

### 值得注意的集成

Traceur 在系统跟踪 UI（`src_common/com/android/traceur/TraceUtils.java:127`）中新增两个 Perfetto 跟踪类别，开发者可切换启用：

- `wattson`（"Wattson 功耗估算"）：启用后，Traceur 发出最小 Perfetto 配置，包含 `linux.sys_stats`（cpufreq/cpuidle 轮询）和一个 `linux.ftrace` 块，捕获 CPU 热插拔、devfreq、cpu_frequency/idle、suspend_resume 和 sched_switch 事件（`src_common/com/android/traceur/PerfettoUtils.java:821`）。
- `mq`（"消息队列跟踪"）：为 Looper/MessageQueue 调度跟踪启用 `mq` `track_event` 类别（`src_common/com/android/traceur/PerfettoUtils.java:851`）。

Traceur 还将 `targetSdk` 升级到 36，启用 R8 字节码优化，移除了已失效的 `bitmaps_in_traceur` 标志和 WinscopeUtils/视图捕获路径。

**DeviceDiagnostics**（`packages/apps/DeviceDiagnostics`，包名 `com.android.devicediagnostics`）是“设置 > 重置选项 > 设备诊断”背后的硬件健康与以旧换新应用：组件检查（屏幕、触摸、电池、存储、传感器、铰链）收集包含密钥证明链的 `DeviceReport` protobuf，独立的 `tradeinmode/` 组件通过 `persist.adb.tradeinmode` 控制 `adbd`，使合作伙伴无需解锁即可通过 adb 读取已认证的报告。
## D.16 关键源文件参考（Key Source Files Reference）

| 部分（Part） | 关键文件（Key files） |
| --- | --- |
| 内核与启动（Kernel & Boot） | `system/usb/aoa/{aidl/.../IUsbAoa.aidl, daemon/main.cpp, daemon/VendorControlRequestMonitor.h, daemon/aoad.rc}`; `system/core/init/first_stage_mount_android.cpp`; `system/update_engine/update_metadata.proto:385`; `kernel/configs` (`android17-6.18`) |
| 原生基础（Native Foundation） | `hardware/interfaces/compatibility_matrices/compatibility_matrix.202704.xml`; `hardware/interfaces/{motioncontext,npu,security/see}/aidl/`; `frameworks/libs/binary_translation/cpu_emulation/`; `system/tools/aidl/aidl_language.cpp` |
| 原生服务与媒体（Native Services & Media） | `frameworks/av/media/module/libapexcodecs/include/apex/ApexCodecs.h`; `frameworks/native/libs/gui/include/gui/RenderCommandBufferProducer.h`; `frameworks/native/services/surfaceflinger/RenderResourceCache.{h,cpp}`; `frameworks/native/libs/binder/BinderNetlink.cpp`; `system/media/camera/include/system/camera_metadata_tags.h` |
| 运行时（Runtime） | `system/zygote/{Android.bp, zygote/src/species.rs, zygote/src/species/android_native.rs, zygote-messages/schemas/messages.fbs}`; `art/runtime/arch/x86/instruction_set_features_x86.cc`; `art/libdexfile/dex/dex_file.h`; `system/apex/apexd/apexd.cpp` |
| 框架核心（Framework Core） | `frameworks/base/core/java/android/os/Build.java`; `.../services/core/.../advancedprotection/AdvancedProtectionService.java`; `.../services/supervision/.../SupervisionService.java`; `.../libs/WindowManager/Shell/.../desktopmode/`; `packages/modules/SdkExtensions/derive_sdk/derive_sdk.cpp` |
| 框架服务（Framework Services） | `system/memory/mmd/{src/main.rs, aidl/android/os/IMmd.aidl, src/service.rs, src/zram/per_process_ioctls.rs, src/atom.rs}`; `packages/modules/{UprobeStats,Profiling}/apex/Android.bp`; `packages/modules/StatsD/statsd/src/main.cpp` |
| 连接性（Connectivity） | `hardware/nxp/uwb/aidl/{uwb_chip.cpp, nxp-uwb-service.rc}`; `packages/modules/Uwb/ranging/{framework/.../RangingManager.java, service/.../RangingTechnology.java}`; `packages/modules/Wifi/.../usd/UsdManager.java`; `system/gd/hci/distance_measurement_manager_impl.cc` |
| 安全性（Security） | `system/lfi/{boxrt/boxrt_minimal.c, allocator/alloc.c, relocator/relocate.c, Android.bp}`; `frameworks/av/media/codec2/hal/client/client.cpp:1909`; `system/weaver/{ta/src/lib.rs, hal/src/lib.rs}`; `system/see/authmgr/authmgr-fe/src/authorization.rs`; `external/keyattestation/{Android.bp, roots.json}`; `system/keymint`; `system/sepolicy` 访问器服务上下文（accessor service contexts） |
| UI 框架（UI Framework） | `frameworks/libs/systemui/dynamiccolors/Android.bp`; `quickstep/src/com/android/quickstep/{window/RecentsWindowManager.kt, DisplayModel.kt}`; `.../launcher3/taskbar/TaskbarManagerImpl.java`; `frameworks/libs/systemui/monet/.../ColorScheme.java`; `build/make/target/product/{base_system.mk:493, angle_default.mk}` |
| 系统应用（System Apps） | `packages/apps/Settings/src/com/android/settings/{supervision/SupervisionDashboardScreen.kt, development/desktopexperience/}`; `packages/apps/DocumentsUI/src/com/android/documentsui/{util/FlagUtils.kt, files/getinfo/, queries/}` |
| AI 与设备（AI & Devices） | `packages/modules/NpuManager/{apex/Android.bp, framework/.../NpuManager.java, service/.../NpuManagerServiceImpl, ndk/include/android/npumanager/buffer.h}`; `packages/apps/PersonalContext/AndroidManifest.xml`; `system/chre/{chre_api/include/chre_api/chre/data_flow.h, data_flow/}`; `external/openxr-sdk` |
| 基础设施（Infrastructure） | `tools/mainline/train_build/{Android.bp, primary_train_build_action.py}`; `build/soong/{soong_api/soong_api.go, android/cipd/cipd_package.go, filesystem/prebuilt.go}`; `packages/modules/Virtualization/{docs/multitenancy.md, guest/trusty/docs/trusty_vm.md, guest/trusty/tools/Android.bp}` |
| 设备支持（SDV） | `system/software_defined_vehicle/*` (16 个仓库（repos）：`middleware`, `orchestration`, `some_ip`, `vsidl`, `sdv_gateway`, …); `device/google/sdv/{AndroidProducts.mk, sdv_core_base/sdv_packages_core_services.mk, sdv_ivi_cf/sdv_ivi_cf.mk}`; `hardware/sdv/interfaces`; `packages/services/display_safety`; `packages/services/Car` |
| 实践（Practical） | `device/google/cuttlefish/vsoc_x86_64_only/desktop/desktop.mk`; `device/google/cuttlefish/guest/commands/vkms_controller/main.cpp`; `device/google/cuttlefish/shared/aiseal/device_vendor.mk`; `.../traceur/{TraceUtils.java, PerfettoUtils.java}` |