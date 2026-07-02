# 第 4 章：启动与初始化（Boot and Init）

从按下电源按钮到看到 Android 主屏幕的过程，是整个系统编程中最精心编排的序列之一。Android 的启动过程跨越多个特权级别——从在裸机机器模式（firmware executing in bare-metal machine mode）下执行的固件，到 Linux 内核的 ring-0 初始化，再到运行在用户空间的基于 Java 的系统服务。对于从事平台移植、调试启动故障、优化启动时间或只是想了解 Android 如何启动的开发者来说，详细理解这一序列至关重要。

本章通过实际的 AOSP 源代码追踪从引导加载程序（bootloader）到主屏幕的完整启动路径。我们将阅读实际的 C++ 和 Java 文件，研究 init.rc 语言，并构建一个关于各组件启动时所遵循的依赖链的心理模型。

---
## 4.1 Android 启动流程概览

### 4.1.1 完整启动流程

Android 启动流程由七个主要阶段组成。每个阶段按照严格定义的顺序将控制权移交给下一个阶段，各阶段之间的严格依赖关系决定了哪些操作可以在何时发生。

```mermaid
flowchart TD
    A["<b>1. Power On</b><br/>ROM code / BROM<br/>executes from SoC mask ROM"]
    B["<b>2. Bootloader</b><br/>ABL / U-Boot / coreboot<br/>Verified Boot (AVB)<br/>Loads kernel + ramdisk"]
    C["<b>3. Linux Kernel</b><br/>Hardware init, driver probing<br/>Mounts initramfs<br/>Launches /init (PID 1)"]
    D["<b>4. init (First Stage)</b><br/>Mount partitions<br/>Load kernel modules<br/>SELinux setup<br/>exec → second stage"]
    E["<b>5. init (Second Stage)</b><br/>Parse init.rc<br/>Start property service<br/>Launch native daemons<br/>Start Zygote"]
    F["<b>6. Zygote</b><br/>Preload classes & resources<br/>Fork system_server<br/>Enter select loop"]
    G["<b>7. system_server</b><br/>Start 100+ system services<br/>Boot phase progression<br/>PHASE_BOOT_COMPLETED"]
    H["<b>8. Home Screen</b><br/>Launcher activity started<br/>sys.boot_completed=1<br/>User interaction begins"]

    A --> B --> C --> D --> E --> F --> G --> H

    style A fill:#2d3436,color:#fff
    style B fill:#6c5ce7,color:#fff
    style C fill:#00b894,color:#fff
    style D fill:#0984e3,color:#fff
    style E fill:#0984e3,color:#fff
    style F fill:#e17055,color:#fff
    style G fill:#d63031,color:#fff
    style H fill:#fdcb6e,color:#333
```

### 4.1.2 逐阶段概述

**第一阶段：上电（ROM Code）**

当电源键被按下时，系统级芯片（System-on-Chip，SoC）开始从其内部的掩膜 ROM（mask ROM）执行代码——这是一段在芯片制造时被固化在其中、不可更改的简短代码。此 ROM 代码会初始化最基本的硬件（时钟生成器、内存控制器），从固定的存储位置（通常是 eMMC/UFS 启动分区的起始处）加载主引导程序（primary bootloader），并将控制权移交给它。此阶段完全由供应商提供，不属于 AOSP 的一部分。

**第二阶段：引导程序（ABL/U-Boot）**

引导程序（bootloader）是设备间可能存在差异的第一个软件组件。在现代 Android 设备上，这通常是高通平台的 Android Bootloader（ABL），或其他各种 SoC 所用的 U-Boot。引导程序的主要职责是：

-   初始化 DRAM 和关键外设
-   实现 Android 验证启动（Android Verified Boot，AVB）以确保系统完整性
-   选择正确的启动槽位（A/B 分区机制）
-   加载 Linux 内核、ramdisk 和 DTB（Device Tree Blob，设备树二进制对象）
-   设置内核命令行参数
-   将控制权移交给内核

**第三阶段：Linux 内核**

Linux 内核初始化硬件子系统，探测设备驱动，挂载初始 RAM 文件系统（initramfs），并启动第一个用户空间进程：`/init`，该进程以 PID 1 运行。内核在启动过程中的行为由引导程序传递的命令行参数和设备树（Device Tree）控制。

**第四阶段：init（第一阶段）**

init 进程分两个阶段执行。第一阶段的 init 在一个最小化环境中从 ramdisk 运行。其任务是挂载关键分区（`/system`、`/vendor`、`/product`），加载内核模块，设置 SELinux 策略，然后通过 `exec()` 将自身转变为第二阶段的 init。这种两阶段设计的存在是因为第一阶段的 init 需要在加载 SELinux 策略之前运行，而第二阶段的 init 则在完全的 SELinux 强制执行下运行。

**第五阶段：init（第二阶段）**

第二阶段的 init 是主要的用户空间编排器（orchestrator）。它解析声明了服务和动作的 init.rc 配置文件，启动属性服务（property service，Android 的键值对配置系统），启动原生守护进程（surfaceflinger、servicemanager、logd），并最终启动 Zygote。

**第六阶段：Zygote**

Zygote 是一个特殊的进程，它将 Android 框架的核心类和资源预加载到内存中，然后进入一个循环，等待 fork 请求。每个 Android 应用程序进程都是通过从 Zygote fork 出来的，这使得每个应用都能以预初始化的框架代码“热启动”。

**第七阶段：system_server**

`system_server` 是从 Zygote fork 出的第一个进程。它承载了超过 100 个系统服务——ActivityManagerService、PackageManagerService、WindowManagerService 等等。这些服务会经历一个严格有序的启动阶段（boot phase）推进过程，每个阶段都会解锁额外的功能。

**第八阶段：主屏幕**

一旦 system_server 达到 `PHASE_BOOT_COMPLETED`，系统即准备就绪。启动器（launcher）活动被启动，启动动画消失，并且属性 `sys.boot_completed` 被设置为 `1`，以此向所有组件发出信号：设备已完全可操作。

---
## 4.2 引导加载程序（Bootloader）与验证启动（Verified Boot）

### 4.2.1 Android 引导加载程序架构

Android 并不强制要求特定的引导加载程序实现。相反，它定义了一组任何引导加载程序都必须满足的要求：

1. **A/B 槽位管理（A/B Slot Management）**：支持通过双引导槽位实现的无缝更新
2. **验证启动（Verified Boot）**：实现 Android 验证启动（AVB）协议
3. **Fastboot 协议**：支持 fastboot 刷写协议
4. **内核加载（Kernel Loading）**：能够加载并解压内核、ramdisk 和 DTB
5. **启动模式选择（Boot Mode Selection）**：支持正常启动、恢复（recovery）、fastboot 和充电模式

Android 生态中最常见的引导加载程序实现包括：

- **ABL（Android Bootloader）**：高通为骁龙平台开发的基于 UEFI 的引导加载程序
- **U-Boot**：众多 ARM SoC 厂商使用的开源引导加载程序
- **coreboot**：部分基于 Chromebook 的 Android 设备采用

### 4.2.2 启动分区（Boot Partitions）

现代 Android 设备采用多分区启动映像布局。理解这些分区对任何从事启动相关工作的人来说都至关重要：

```mermaid
flowchart LR
    subgraph "Boot Partitions"
        BP["<b>boot</b><br/>Generic kernel +<br/>generic ramdisk"]
        VBP["<b>vendor_boot</b><br/>Vendor ramdisk +<br/>vendor kernel modules +<br/>vendor DTB"]
        IBP["<b>init_boot</b><br/>Generic ramdisk<br/>(Android 13+)"]
    end

    subgraph "Composed at Boot"
        K["Linux Kernel"]
        R["Combined Ramdisk<br/>generic + vendor"]
        DTB["Device Tree Blob"]
    end

    BP --> K
    BP --> R
    VBP --> R
    VBP --> DTB
    IBP --> R

    subgraph "Result"
        I["/init (PID 1)"]
    end

    K --> I
    R --> I
    DTB --> I
```

**boot 分区**：包含 Linux 内核映像，在 Android 13 之前还包含通用 ramdisk。启动映像头部（定义于 `system/tools/mkbootimg/include/bootimg/bootimg.h`）中存放着关于内核大小、ramdisk 大小、页大小、操作系统版本和头部版本的元数据。

**vendor_boot 分区**：在 Android 11（启动映像头部 v3）中引入。包含供应商 ramdisk（含设备特定的 init 文件和固件）、供应商内核模块以及设备树 Blob（Device Tree Blob）。该分区使供应商能够独立于通用启动映像更新其启动组件。

**init_boot 分区**：在 Android 13（启动映像头部 v4）中引入。将通用 ramdisk 从 boot 分区移到单独的 init_boot 分区。这样就可以通过 GKI（通用内核映像）更新独立地更新包含第一阶段 init 的通用 ramdisk。

### 4.2.3 Android 验证启动（AVB）

Android 验证启动确保所有执行的代码和数据均来自可信来源。AVB 的实现位于 `external/avb/`，并且是 Android 启动链中最为关键的安全组件之一。

#### AVB 库结构

核心 AVB 库位于 `external/avb/libavb/`。主头文件为 `external/avb/libavb/libavb.h`，它包含了所有的组件头文件：

| 头文件 | 用途 |
|---|---|
| `avb_vbmeta_image.h` | VBMeta 映像格式与解析 |
| `avb_slot_verify.h` | 槽位验证逻辑 |
| `avb_crypto.h` | 加密原语 |
| `avb_hashtree_descriptor.h` | 哈希树（dm-verity）描述符 |
| `avb_hash_descriptor.h` | 启动映像的哈希描述符 |
| `avb_chain_partition_descriptor.h` | 跨分区的信任链 |
| `avb_ops.h` | 引导加载程序操作接口 |
| `avb_footer.h` | 附加到已验证分区的页脚（footer） |

#### VBMeta 映像结构

VBMeta 映像是 AVB 的基石。相关内容在 `external/avb/libavb/avb_vbmeta_image.h`（第 64–116 行）中有定义：

```
+-----------------------------------------+
| Header data - fixed size (256 bytes)    |
+-----------------------------------------+
| Authentication data - variable size     |
+-----------------------------------------+
| Auxiliary data - variable size          |
+-----------------------------------------+
```

头部恰好为 `AVB_VBMETA_IMAGE_HEADER_SIZE`（256）字节，并以魔数字节 `AVB0`（`AVB_MAGIC`）开头。源码第 42–46 行：

```c
// external/avb/libavb/avb_vbmeta_image.h, lines 42-46
#define AVB_VBMETA_IMAGE_HEADER_SIZE 256
#define AVB_MAGIC "AVB0"
#define AVB_MAGIC_LEN 4
#define AVB_RELEASE_STRING_SIZE 48
```

vbmeta 标志控制着验证行为。第 59–62 行：

```c
// external/avb/libavb/avb_vbmeta_image.h, lines 59-62
typedef enum {
  AVB_VBMETA_IMAGE_FLAGS_HASHTREE_DISABLED = (1 << 0),
  AVB_VBMETA_IMAGE_FLAGS_VERIFICATION_DISABLED = (1 << 1)
} AvbVBMetaImageFlags;
```

`HASHTREE_DISABLED` 可关闭 dm-verity 的运行时验证，而 `VERIFICATION_DISABLED` 则会禁用所有验证（包括描述符解析）。这两个标志都只能在设备已解锁时设置。

#### 验证过程

```mermaid
sequenceDiagram
    participant BL as Bootloader
    participant AVB as libavb
    participant Storage as Storage (eMMC/UFS)
    participant Kernel as Linux Kernel

    BL->>AVB: avb_slot_verify()
    AVB->>Storage: Read vbmeta partition
    Storage-->>AVB: VBMeta image
    AVB->>AVB: Verify VBMeta signature<br/>against embedded public key
    AVB->>AVB: Check rollback index
    AVB->>Storage: Read boot partition
    Storage-->>AVB: Boot image
    AVB->>AVB: Verify boot hash<br/>against VBMeta descriptor
    AVB->>Storage: Read chained partitions<br/>(vendor_boot, dtbo, etc.)
    Storage-->>AVB: Partition images
    AVB->>AVB: Verify each partition<br/>hash or hashtree
    AVB-->>BL: AvbSlotVerifyResult
    alt Verification OK
        BL->>Kernel: Boot with dm-verity params
    else Verification Failed (locked)
        BL->>BL: Refuse to boot / show warning
    else Verification Failed (unlocked)
        BL->>Kernel: Boot with warning
    end
```

核心函数是 `avb_slot_verify()`，在 `external/avb/libavb/avb_slot_verify.h` 中定义。其结果代码（第 48–58 行）会确切地告诉引导加载程序发生了什么：

```c
// external/avb/libavb/avb_slot_verify.h, lines 48-58
typedef enum {
  AVB_SLOT_VERIFY_RESULT_OK,
  AVB_SLOT_VERIFY_RESULT_ERROR_OOM,
  AVB_SLOT_VERIFY_RESULT_ERROR_IO,
  AVB_SLOT_VERIFY_RESULT_ERROR_VERIFICATION,
  AVB_SLOT_VERIFY_RESULT_ERROR_ROLLBACK_INDEX,
  AVB_SLOT_VERIFY_RESULT_ERROR_PUBLIC_KEY_REJECTED,
  AVB_SLOT_VERIFY_RESULT_ERROR_INVALID_METADATA,
  AVB_SLOT_VERIFY_RESULT_ERROR_UNSUPPORTED_VERSION,
  AVB_SLOT_VERIFY_RESULT_ERROR_INVALID_ARGUMENT
} AvbSlotVerifyResult;
```

每个结果代码对应一种特定的失败模式：

- `ERROR_VERIFICATION`：哈希不匹配——分区内容已被篡改
- `ERROR_ROLLBACK_INDEX`：尝试刷入较旧、可能存在漏洞的映像（回滚保护）
- `ERROR_PUBLIC_KEY_REJECTED`：签名密钥不在设备的可信密钥集中
- `ERROR_UNSUPPORTED_VERSION`：vbmeta 映像需要更新的 libavb 版本

#### dm-verity 与哈希树验证

对于 `system` 和 `vendor` 等大型分区，在启动时计算整个分区的哈希值将极其缓慢。因此，AVB 使用了 **dm-verity**（一种 Linux 内核 device-mapper 目标），它能在从磁盘读取数据块时实时地进行验证。

dm-verity 使用 Merkle 树（哈希树）结构：

```mermaid
flowchart TD
    R["Root Hash<br/>(stored in VBMeta)"]
    L1A["Level 1<br/>Hash A"]
    L1B["Level 1<br/>Hash B"]
    L2A["Level 2<br/>Hash A"]
    L2B["Level 2<br/>Hash B"]
    L2C["Level 2<br/>Hash C"]
    L2D["Level 2<br/>Hash D"]
    D1["Data Block 0"]
    D2["Data Block 1"]
    D3["Data Block 2"]
    D4["Data Block 3"]
    D5["Data Block 4"]
    D6["Data Block 5"]
    D7["Data Block 6"]
    D8["Data Block 7"]

    R --> L1A
    R --> L1B
    L1A --> L2A
    L1A --> L2B
    L1B --> L2C
    L1B --> L2D
    L2A --> D1
    L2A --> D2
    L2B --> D3
    L2B --> D4
    L2C --> D5
    L2C --> D6
    L2D --> D7
    L2D --> D8

    style R fill:#e74c3c,color:#fff
    style L1A fill:#3498db,color:#fff
    style L1B fill:#3498db,color:#fff
```

当读取一个数据块时，内核会计算其哈希值，并沿树向上将其与根哈希进行比对验证。如果任何数据块被修改，就会检测到哈希不匹配，内核会根据配置的错误模式采取措施。

哈希树错误模式定义在 `avb_slot_verify.h`（第 89–96 行）：

```c
// external/avb/libavb/avb_slot_verify.h, lines 89-96
typedef enum {
  AVB_HASHTREE_ERROR_MODE_RESTART_AND_INVALIDATE,
  AVB_HASHTREE_ERROR_MODE_RESTART,
  AVB_HASHTREE_ERROR_MODE_EIO,
  AVB_HASHTREE_ERROR_MODE_LOGGING,
  AVB_HASHTREE_ERROR_MODE_MANAGED_RESTART_AND_EIO,
  AVB_HASHTREE_ERROR_MODE_PANIC
} AvbHashtreeErrorMode;
```

在生产环境中（`RESTART_AND_INVALIDATE`），如果 dm-verity 检测到损坏，设备会重新启动，并且当前槽位会被标记为无效，从而触发回退到另一个 A/B 槽位。`LOGGING` 模式仅在明确允许验证错误时（已解锁设备）可用，并且仅用于开发和调试。

#### 回滚保护（Rollback Protection）

回滚保护可防止攻击者刷入存在已知漏洞的旧版本 Android。该机制通过回滚索引实现：

1. 每个 vbmeta 映像都包含一个回滚索引——一个单调递增的版本号
2. 设备将最低可接受的回滚索引存储在防篡改的存储器中（通常是 eMMC/UFS 上的 RPMB）
3. 在验证期间，如果 vbmeta 的回滚索引小于存储的最低值，就会返回 `AVB_SLOT_VERIFY_RESULT_ERROR_ROLLBACK_INDEX`
4. 成功启动后，存储的最低值会更新为与当前回滚索引一致

### 4.2.4 恢复模式（Recovery Mode）

Android 恢复系统提供了一个最小化的环境，用于应用系统更新（OTA）和执行恢复出厂设置。恢复模式的代码位于 `bootable/recovery/`。

恢复模式通过启动模式来运作。`BootMode` 枚举声明在 `system/core/init/util.h`（第 43–47 行），并在第一阶段 init 和第二阶段 init 之间共享：

```cpp
// system/core/init/util.h, lines 43-47
enum class BootMode {
    NORMAL_MODE,
    RECOVERY_MODE,
    CHARGER_MODE,
};
```

当处于恢复模式时，第一阶段 init 会走一条不同的路径——跳过正常的第一阶段挂载过程。来自 `first_stage_init.cpp` 第 535–536 行：

```cpp
// system/core/init/first_stage_init.cpp, lines 535-536
if (IsRecoveryMode()) {
    LOG(INFO) << "First stage mount skipped (recovery mode)";
```

现代 A/B 设备从常规的 boot 分区启动 recovery ramdisk，而不是从单独的恢复分区启动。`ForceNormalBoot()` 函数（第 116 行）会决定是否从恢复模式重定向到正常启动：

```cpp
// system/core/init/first_stage_init.cpp, lines 116-119
bool ForceNormalBoot(const std::string& cmdline, const std::string& bootconfig) {
    return bootconfig.find("androidboot.force_normal_boot = \"1\"") != std::string::npos ||
           cmdline.find("androidboot.force_normal_boot=1") != std::string::npos;
}
```

这样同一个启动映像就可以同时支持正常启动和恢复启动，由 bootconfig 参数控制具体走哪条路径。
## 4.3 Init（初始化进程）：第一个进程

Init 是 Android 中最重要的用户空间进程。它是 PID 1 —— 所有其他进程的祖先。如果 init 崩溃，内核将陷入 panic。Init 负责：

- 挂载文件系统
- 加载 SELinux 策略
- 启动所有原生守护进程
- 管理 Android 属性系统（Property System）
- 监控并重启崩溃的服务
- 处理重启和关机请求

### 4.3.1 两阶段设计

Android 的 init 采用两阶段架构。这种设计源于一个根本性的“先有鸡还是先有蛋”问题：SELinux 策略位于 `/system` 分区，但第一阶段 init 需要在挂载任何分区之前运行（因为它就是挂载分区的那一个进程）。解决方案是将 init 拆分为两个阶段，以同一二进制文件的不同执行方式运行。

入口点是 `system/core/init/main.cpp`。单一的 main() 函数充当所有 init 执行模式的分发点：

```cpp
// system/core/init/main.cpp, lines 53-83
int main(int argc, char** argv) {
#if __has_feature(address_sanitizer)
    __asan_set_error_report_callback(AsanReportCallback);
#elif __has_feature(hwaddress_sanitizer)
    __hwasan_set_error_report_callback(AsanReportCallback);
#endif
    // Boost prio which will be restored later
    setpriority(PRIO_PROCESS, 0, -20);
    if (!strcmp(basename(argv[0]), "ueventd")) {
        return ueventd_main(argc, argv);
    }

    if (argc > 1) {
        if (!strcmp(argv[1], "subcontext")) {
            android::base::InitLogging(argv, &android::base::KernelLogger);
            const BuiltinFunctionMap& function_map = GetBuiltinFunctionMap();

            return SubcontextMain(argc, argv, &function_map);
        }

        if (!strcmp(argv[1], "selinux_setup")) {
            return SetupSelinux(argv);
        }

        if (!strcmp(argv[1], "second_stage")) {
            return SecondStageMain(argc, argv);
        }
    }

    return FirstStageMain(argc, argv);
}
```

这揭示了 `/system/bin/init` 二进制文件实际上根据调用方式提供五种不同的角色：

| 调用方式 | 函数 | 用途 |
|---|---|---|
| `init`（无参数） | `FirstStageMain()` | 第一阶段初始化 |
| `init selinux_setup` | `SetupSelinux()` | 加载 SELinux 策略 |
| `init second_stage` | `SecondStageMain()` | 主 init 循环 |
| `init subcontext` | `SubcontextMain()` | SELinux 子上下文工作进程 |
| `ueventd`（符号链接） | `ueventd_main()` | 设备节点管理器 |

注意第 60 行：进程优先级立即提升至 -20（最高优先级），以确保 init 在启动期间尽可能获得 CPU 时间。该优先级稍后在 `init.cpp` 第 1289 行，即进入主事件循环之前，恢复为 0（正常优先级）。

第一阶段 init 在 `system/core/init/first_stage_main.cpp` 有一个独立的、精简的入口点：

```cpp
// system/core/init/first_stage_main.cpp, lines 19-21
int main(int argc, char** argv) {
    return android::init::FirstStageMain(argc, argv);
}
```

这是因为第一阶段 init 被链接为一个单独、更小的、驻留在 ramdisk 中的二进制文件，而完整的 `main.cpp` 二进制文件位于 `/system` 分区。

### 4.3.2 第一阶段 Init：构建基础

第一阶段 init 的实现位于 `system/core/init/first_stage_init.cpp`。`FirstStageMain()` 函数（从第 338 行开始）是整个 Android 中最关键的代码之一 —— 如果它失败，设备将无法启动。

#### 阶段 1：应急基础设施

Init 所做的第一件事是记录启动时钟开始时间，然后构建与外部世界通信所需的最小文件系统基础设施：

```cpp
// system/core/init/first_stage_init.cpp, lines 338-352
int FirstStageMain(int argc, char** argv) {
    boot_clock::time_point start_time = boot_clock::now();

    std::vector<std::pair<std::string, int>> errors;
#define CHECKCALL(x) \
    if ((x) != 0) errors.emplace_back(#x " failed", errno);

    // Clear the umask.
    umask(0);

    CHECKCALL(clearenv());
    CHECKCALL(setenv("PATH", _PATH_DEFPATH, 1));
    // Get the basic filesystem setup we need put together in the initramdisk
    // on / and then we'll let the rc file figure out the rest.
    CHECKCALL(mount("tmpfs", "/dev", "tmpfs", MS_NOSUID, "mode=0755"));
```

`CHECKCALL` 宏值得注意：它不是在第一次失败时就中止，而是收集所有错误并稍后报告。这是因为此时日志系统尚未初始化（我们甚至还没有 `/dev/kmsg`），因此只有在基础文件系统挂载完成后，才能报告错误。（请注意，在 Android 17 中，panic 重启信号处理程序不再在 `FirstStageMain()` 的最顶部安装；它们稍后安装，仅当设备创建完毕且设备并非正尝试启动新的槽位时。参见阶段 3。）

关键的文件系统设置继续包含设备节点和伪文件系统（第 353-405 行）：

```cpp
// system/core/init/first_stage_init.cpp, lines 353-382
CHECKCALL(mkdir("/dev/pts", 0755));
CHECKCALL(mkdir("/dev/socket", 0755));
CHECKCALL(mkdir("/dev/dm-user", 0755));
CHECKCALL(mount("devpts", "/dev/pts", "devpts", 0, NULL));
CHECKCALL(mount("proc", "/proc", "proc", 0,
    "hidepid=2,gid=" MAKE_STR(AID_READPROC)));
// ...
CHECKCALL(mount("sysfs", "/sys", "sysfs", 0, NULL));
CHECKCALL(mount("selinuxfs", "/sys/fs/selinux", "selinuxfs", 0, NULL));

CHECKCALL(mknod("/dev/kmsg", S_IFCHR | 0600, makedev(1, 11)));
// ...
CHECKCALL(mknod("/dev/random", S_IFCHR | 0666, makedev(1, 8)));
CHECKCALL(mknod("/dev/urandom", S_IFCHR | 0666, makedev(1, 9)));
CHECKCALL(mknod("/dev/ptmx", S_IFCHR | 0666, makedev(5, 2)));
CHECKCALL(mknod("/dev/null", S_IFCHR | 0666, makedev(1, 3)));
```

注意这里的安全考量：

- `/proc` 以 `hidepid=2` 挂载，这将其他进程的信息对非 root 用户隐藏
- `/dev/kmsg` 的权限为 0600（仅 root），防止未经授权的访问内核信息
- `/sys/fs/selinux` 处的 `selinuxfs` 挂载是后续加载 SELinux 策略所必需的

只有这些挂载完成后，init 才能真正记录消息：

```cpp
// system/core/init/first_stage_init.cpp, lines 413-425
SetStdioToDevNull(argv);
// Now that tmpfs is mounted on /dev and we have /dev/kmsg, we can actually
// talk to the outside world...
InitKernelLogging(argv);

if (!errors.empty()) {
    for (const auto& [error_string, error_errno] : errors) {
        LOG(ERROR) << error_string << " " << strerror(error_errno);
    }
    LOG(FATAL) << "Init encountered errors starting first stage, aborting";
}

LOG(INFO) << "init first stage started!";
```

#### 阶段 2：内核模块加载

现代 Android 设备采用模块化内核，许多驱动程序作为内核模块（Kernel Module）加载，而非直接编译进内核。第一阶段 init 必须在挂载分区之前加载这些模块（因为存储控制器驱动本身可能就是模块）：

```cpp
// system/core/init/first_stage_init.cpp, lines 453-470
boot_clock::time_point module_start_time = boot_clock::now();
int module_count = 0;
BootMode boot_mode = GetBootMode(cmdline, bootconfig);
if (!LoadKernelModules(boot_mode, want_console, want_parallel_mode, want_parallel_test,
                       module_count)) {
    if (want_console != FirstStageConsoleParam::DISABLED) {
        LOG(ERROR) << "Failed to load kernel modules, starting console";
    } else {
        LOG(FATAL) << "Failed to load kernel modules";
    }
}
if (module_count > 0) {
    auto module_elapse_time = std::chrono::duration_cast<std::chrono::milliseconds>(
            boot_clock::now() - module_start_time);
    setenv(kEnvInitModuleDurationMs,
           std::to_string(module_elapse_time.count()).c_str(), 1);
    LOG(INFO) << "Loaded " << module_count << " kernel modules took "
              << module_elapse_time.count() << " ms";
}
```

在 Android 17 中，并行模块加载不再是一个简单的开/关布尔值。`want_parallel_mode` 在调用上述代码之前从 bootconfig 选择（第 439-451 行）：`androidboot.load_modules_parallel` 可以是 `"true"`（NORMAL）、`"performance"`（PERFORMANCE）或 `"conservative"`（CONSERVATIVE），每种模式都调整了 `libmodprobe` 并行化依赖图的积极程度，默认值为 NONE。单独的 `androidboot.load_modules_parallel_test=true` 启用测试模式。`LoadKernelModules()` 函数（第 218-296 行）在 `/lib/modules/` 下搜索模块目录，匹配运行中的内核版本，并应用选择的并行模式：

```cpp
// system/core/init/first_stage_init.cpp, lines 287-290
bool retval = (want_parallel_mode != Modprobe::LoadParallelMode::NONE)
                      ? m.LoadModulesParallel(std::thread::hardware_concurrency(),
                                              want_parallel_mode, want_parallel_test)
                      : m.LoadListedModules(!want_console);
```

在 Android 17 中，模块目录搜索也考虑页大小：带有 `_16k` 或 `_64k` 后缀的目录会被跳过，除非后缀与运行中内核的页大小匹配，因此一个 `/lib/modules` 树可以同时提供 4K、16K 和 64K 模块集（`GetPageSizeSuffix()`，第 237-263 行）。

模块加载列表根据启动模式变化。充电模式只加载更少的模块，因为设备仅需要显示充电动画：

```cpp
// system/core/init/first_stage_init.cpp, lines 190-212
std::string GetModuleLoadList(BootMode boot_mode, const std::string& dir_path) {
    std::string module_load_file;
    switch (boot_mode) {
        case BootMode::NORMAL_MODE:
            module_load_file = "modules.load";
            break;
        case BootMode::RECOVERY_MODE:
            module_load_file = "modules.load.recovery";
            break;
        case BootMode::CHARGER_MODE:
            module_load_file = "modules.load.charger";
            break;
    }
    // ...
}
```

#### 阶段 3：挂载分区

加载内核模块（包括存储驱动）后，第一阶段 init 现在可以挂载必需的分区。在 Android 17 中，首先运行一个休眠恢复钩子：`MaybeResumeFromHibernation()`（第 472 行）检查 bootconfig 中的 `androidboot.hibernation_resume_device`，如果存在，则将其写入 `/sys/power/resume`，以便内核恢复休眠镜像而非冷启动。然后第一阶段挂载运行：

```cpp
// system/core/init/first_stage_init.cpp, lines 538-553
if (!fsm) {
    fsm = CreateFirstStageMount(cmdline);
}
if (!fsm) {
    LOG(FATAL) << "FirstStageMount not available";
}

if (!created_devices && !fsm->DoCreateDevices()) {
    LOG(FATAL) << "Failed to create devices required for first stage mount";
} else if (REBOOT_BOOTLOADER_ON_PANIC && !AttemptingToBootNewSlot()) {
    InstallRebootSignalHandlers();
}

if (!fsm->DoFirstStageMount()) {
    LOG(FATAL) << "Failed to mount required partitions early ...";
}
```

注意在 Android 17 中，panic 重启处理程序安装的位置：仅在所需的块设备存在之后，且仅当设备*没有*正在尝试启动新的 A/B 槽位（`AttemptingToBootNewSlot()`）时才安装。过早安装它们会带来在失败的更新期间重启回已知坏槽位的风险。

这就是配置 dm-verity 的地方。Android 17 将第一阶段挂载拆分到三个文件中。`FirstStageMount` 基类在 `system/core/init/first_stage_mount.cpp` 中，包含与设备无关的逻辑（读取 fstab、创建设备映射器节点、挂载分区），而 Android 特定的行为 —— 逻辑/超级分区、DSU、snapuserd、叠加层和 verity —— 则驻留在 `FirstStageMountAndroid` 子类中，位于 `system/core/init/first_stage_mount_android.cpp`。工厂方法 `FirstStageMount::Create()`（在 `first_stage_mount_android.cpp`，第 48 行）构建正确的子类；Microdroid 使用单独的 `first_stage_mount_microdroid.cpp`。这次重构将仅限 Android 的挂载代码与轻量级 Microdroid VM 路径隔离开来。

#### 阶段 4：交接至 SELinux 设置

分区挂载完成后，第一阶段 init 为 SELinux 过渡做准备，并通过 `exec()` 将自身作为 "selinux_setup" 阶段执行：

```cpp
// system/core/init/first_stage_init.cpp, lines 571-589
const char* path = "/system/bin/init";
const char* args[] = {path, "selinux_setup", nullptr};
auto fd = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);
dup2(fd, STDOUT_FILENO);
dup2(fd, STDERR_FILENO);
close(fd);
// (HWASan builds also re-export HWASAN_OPTIONS here.)
execv(path, const_cast<char**>(args));

// execv() only returns if an error happened, in which case we
// panic and never fall through this conditional.
PLOG(FATAL) << "execv(\"" << path << "\") failed";
```

注意关键细节：`execv()` 调用将第一阶段 init 二进制文件（来自 ramdisk）替换为 `/system/bin/init` 中的完整 init 二进制文件。这现在可以做到，因为 `/system` 已经挂载。在 exec 之前，ramdisk 文件系统被释放以回收内存（第 563 行），第一阶段启动时间被导出到环境变量（通过 `kEnvFirstStageStartedAt`），以便第二阶段能够为 bootstat 记录阶段启动时间：

```cpp
// system/core/init/first_stage_init.cpp, lines 562-564
if (old_root_dir && old_root_info.st_dev != new_root_info.st_dev) {
    FreeRamdisk(old_root_dir.get(), old_root_info.st_dev);
}
```

### 4.3.3 SELinux 设置：安全过渡

SELinux 设置阶段在 `system/core/init/selinux.cpp` 中实现。该文件以一个出色的注释块（第 18-50 行）开头，解释了整个 SELinux 策略加载策略。两个关键概念是：

1. **单片式策略**：旧式设备使用单个 `/sepolicy` 文件
2. **拆分式策略**：Treble 设备组合来自 `/system`、`/vendor`、`/product` 和 `/odm` 分区的策略

`SetupSelinux()` 函数（第 785-841 行）编排该过程：

```cpp
// system/core/init/selinux.cpp, lines 785-841 (abridged)
int SetupSelinux(char** argv) {
    SetStdioToDevNull(argv);
    InitKernelLogging(argv);
    // ...
    SelinuxSetupKernelLogging();

    bool use_overlays = EarlySetupOverlays();

    if (IsMicrodroid()) {
        LoadSelinuxPolicyMicrodroid();
    } else {
        LoadSelinuxPolicyAndroid();
    }

    SelinuxSetEnforcement();
    // ...
    if (selinux_android_restorecon("/system/bin/init", 0) == -1) {
        PLOG(FATAL) << "restorecon failed of /system/bin/init failed";
    }
    // ...
    const char* path = "/system/bin/init";
    const char* args[] = {path, "second_stage", nullptr};
    execv(path, const_cast<char**>(args));
```

`LoadSelinuxPolicyAndroid()` 函数（第 690-713 行）展示了当 snapuserd（虚拟 A/B 快照守护进程）运行时所需的谨慎五步过程：

```cpp
// system/core/init/selinux.cpp, lines 675-713 (comment + function)
// We use a five-step process to address this:
//  (1) Read the policy into a string, with snapuserd running.
//  (2) Rewrite the snapshot device-mapper tables, to generate new dm-user
//      devices and to flush I/O.
//  (3) Kill snapuserd, which no longer has any dm-user devices to attach to.
//  (4) Load the sepolicy and issue critical restorecons in /dev, carefully
//      avoiding anything that would read from /system.
//  (5) Re-launch snapuserd and attach it to the dm-user devices from step (2).
void LoadSelinuxPolicyAndroid() {
    MountMissingSystemPartitions();

    LOG(INFO) << "Opening SELinux policy";
    std::string policy;
    ReadPolicy(&policy);

    auto snapuserd_helper = SnapuserdSelinuxHelper::CreateIfNeeded();
    if (snapuserd_helper) {
        snapuserd_helper->StartTransition();
    }

    LoadSelinuxPolicy(policy);

    if (snapuserd_helper) {
        snapuserd_helper->FinishTransition();
        snapuserd_helper = nullptr;
    }
}
```

加载 SELinux 策略并设置强制模式后，`SetupSelinux()` 对 `/system/bin/init` 自身执行 `restorecon`，以便下一个 `exec()` 将 init 从内核域转换到正确的 init SELinux 域。然后它 exec 进入第二阶段 init。

### 4.3.4 完整的第一阶段流程

```mermaid
flowchart TD
    Start["Kernel launches /init (PID 1)"]
    FS["Mount tmpfs, proc, sysfs, selinuxfs<br/>Create /dev/kmsg, /dev/null, etc."]
    Log["Initialize kernel logging<br/>Report any earlier errors"]
    Mod["Load kernel modules from<br/>/lib/modules/"]
    Mount["Mount /system, /vendor, /product<br/>via FirstStageMount + dm-verity"]
    Free["Free ramdisk memory"]
    Exec1["exec /system/bin/init selinux_setup"]
    SELoad["Load SELinux policy<br/>(split or monolithic)"]
    SEEnforce["Set SELinux enforcement mode"]
    Restorecon["restorecon /system/bin/init"]
    Exec2["exec /system/bin/init second_stage"]

    Start --> FS --> Log --> Mod --> Mount --> Free --> Exec1
    Exec1 --> SELoad --> SEEnforce --> Restorecon --> Exec2

    style Start fill:#2d3436,color:#fff
    style Exec1 fill:#e17055,color:#fff
    style Exec2 fill:#e17055,color:#fff
```

### 4.3.5 第二阶段 Init：主事件

第二阶段 init 是真正的编排开始的地方。`SecondStageMain()` 函数在 `system/core/init/init.cpp`（从第 1066 行开始）是 Android 用户空间启动的核心。

#### 初始设置

```cpp
// system/core/init/init.cpp, lines 1066-1069
int SecondStageMain(int argc, char** argv) {
    if (REBOOT_BOOTLOADER_ON_PANIC && !AttemptingToBootNewSlot()) {
        InstallRebootSignalHandlers();
    }

    boot_clock::time_point start_time = boot_clock::now();

    trigger_shutdown = [](const std::string& command) {
        shutdown_state.TriggerShutdown(command);
    };

    SetStdioToDevNull(argv);
    InitKernelLogging(argv);
    LOG(INFO) << "init second stage started!";
```

第二阶段 init 然后快速执行一系列设置步骤：

1. **属性初始化**（第 1126 行）：`PropertyInit()` 设置属性系统，这是 Android 的全局键值配置存储
2. **SELinux 上下文恢复**（第 1140-1141 行）：恢复第一阶段期间创建的 `/dev` 节点的安全标签
3. **Epoll 事件循环设置**（第 1143-1154 行）：创建将驱动 init 主循环的事件循环，注册 SIGCHLD（子进程死亡）和 SIGTERM 的信号处理程序
4. **属性服务启动**（第 1155 行）：`StartPropertyService()` 启动属性服务线程，该线程处理来自其他进程的属性设置请求
5. **启动脚本加载**（第 1208 行）：`LoadBootScripts()` 解析所有 init.rc 文件

```cpp
// system/core/init/init.cpp, lines 1126-1208
PropertyInit();

// Umount second stage resources after property service has read the .prop files.
UmountSecondStageRes();
// ...
MountExtraFilesystems();

// Now set up SELinux for second stage.
SelabelInitialize();
SelinuxRestoreContext();

Epoll epoll;
if (auto result = epoll.Open(); !result.ok()) {
    PLOG(FATAL) << result.error();
}
// ...
InstallSignalFdHandler(&epoll);
InstallInitNotifier(&epoll);
StartPropertyService(&property_fd);
// ...
ActionManager& am = ActionManager::GetInstance();
ServiceList& sm = ServiceList::GetInstance();

LoadBootScripts(am, sm);
```

#### 加载启动脚本

`LoadBootScripts()` 函数是解析 init.rc 文件的地方：

```cpp
// system/core/init/init.cpp, lines 347-371
static void LoadBootScripts(ActionManager& action_manager, ServiceList& service_list) {
    Parser parser = CreateParser(action_manager, service_list);

    std::string bootscript = GetProperty("ro.boot.init_rc", "");
    if (bootscript.empty()) {
        parser.ParseConfig("/system/etc/init/hw/init.rc");
        if (!parser.ParseConfig("/system/etc/init")) {
            late_import_paths.emplace_back("/system/etc/init");
        }
        parser.ParseConfig("/system_ext/etc/init");
        if (!parser.ParseConfig("/vendor/etc/init")) {
            late_import_paths.emplace_back("/vendor/etc/init");
        }
        if (!parser.ParseConfig("/odm/etc/init")) {
            late_import_paths.emplace_back("/odm/etc/init");
        }
        if (!parser.ParseConfig("/product/etc/init")) {
            late_import_paths.emplace_back("/product/etc/init");
        }
    } else {
        parser.ParseConfig(bootscript);
    }
}
```

Init.rc 文件从六个位置按特定顺序加载：

1. `/system/etc/init/hw/init.rc` —— 主 init.rc 文件
2. `/system/etc/init/` —— 系统分区服务
3. `/system_ext/etc/init/` —— 系统扩展服务
4. `/vendor/etc/init/` —— 厂商服务
5. `/odm/etc/init/` —— ODM（原始设计制造商）服务
6. `/product/etc/init/` —— 产品特定服务

解析器识别三种段落类型（来自 `CreateParser()`，第 283-292 行）：

```cpp
// system/core/init/init.cpp, lines 283-292
Parser CreateParser(ActionManager& action_manager, ServiceList& service_list) {
    Parser parser;

    parser.AddSectionParser("service",
                            std::make_unique<ServiceParser>(&service_list, GetSubcontext()));
    parser.AddSectionParser("on",
                            std::make_unique<ActionParser>(&action_manager, GetSubcontext()));
    parser.AddSectionParser("import", std::make_unique<ImportParser>(&parser));

    return parser;
}
```

#### 动作队列和触发序列

加载所有脚本后，init 将驱动整个启动的触发序列排入队列：

```cpp
// system/core/init/init.cpp, lines 1238-1282
am.QueueBuiltinAction(SetupCgroupsAction, "SetupCgroups");
am.QueueBuiltinAction(TestPerfEventSelinuxAction, "TestPerfEventSelinux");
am.QueueEventTrigger("early-init");
am.QueueBuiltinAction(ConnectEarlyStageSnapuserdAction, "ConnectEarlyStageSnapuserd");

// Queue an action that waits for coldboot done so we know ueventd has set up
// all of /dev...
am.QueueBuiltinAction(wait_for_coldboot_done_action, "wait_for_coldboot_done");
// ...
// ... so that we can start queuing up actions that require stuff from /dev.
am.QueueBuiltinAction(SetMmapRndBitsAction, "SetMmapRndBits");
// ...

// Trigger all the boot actions to get us started.
am.QueueEventTrigger("init");

// Don't mount filesystems or start core system services in charger mode.
std::string bootmode = GetProperty("ro.bootmode", "");
if (bootmode == "charger") {
    am.QueueEventTrigger("charger");
} else {
    am.QueueEventTrigger("late-init");
}

// Run all property triggers based on current state of the properties.
am.QueueBuiltinAction(queue_property_triggers_action, "queue_property_triggers");
```

这确立了触发顺序：`early-init` -> `init` -> `late-init`，这是 init.rc 触发链的骨干。

#### 主事件循环

然后 init 进入其无限事件循环：

```cpp
// system/core/init/init.cpp, lines 1289-1331
// Restore prio before main loop
setpriority(PRIO_PROCESS, 0, 0);
while (true) {
    const boot_clock::time_point far_future = boot_clock::time_point::max();
    boot_clock::time_point next_action_time = far_future;

    auto shutdown_command = shutdown_state.CheckShutdown();
    if (shutdown_command) {
        LOG(INFO) << "Got shutdown_command '" << *shutdown_command
                  << "' Calling HandlePowerctlMessage()";
        HandlePowerctlMessage(*shutdown_command);
    }

    if (!(prop_waiter_state.MightBeWaiting() || Service::is_exec_service_running())) {
        am.ExecuteOneCommand();
        if (am.HasMoreCommands()) {
            next_action_time = boot_clock::now();
        }
    }

    if (!IsShuttingDown()) {
        auto next_process_action_time = HandleProcessActions();
        if (next_process_action_time) {
            next_action_time = std::min(next_action_time, *next_process_action_time);
        }
    }

    std::optional<std::chrono::milliseconds> epoll_timeout;
    if (next_action_time != far_future) {
        epoll_timeout = std::chrono::ceil<std::chrono::milliseconds>(
                std::max(next_action_time - boot_clock::now(), 0ns));
    }
    auto epoll_result = epoll.Wait(epoll_timeout);
    if (!epoll_result.ok()) {
        LOG(ERROR) << epoll_result.error();
    }
    if (!IsShuttingDown()) {
        HandleControlMessages();
        SetUsbController();
    }
}
```

此循环的每次迭代：

1. 检查挂起的关机命令
2. 执行一个排队的动作（如果未在等待属性或 exec 服务）
3. 处理进程超时和重启
4. 在 epoll 上等待信号、属性变更或超时

这种单线程、事件驱动的设计是有意为之：它确保动作以确定的顺序执行，并防止多线程执行可能产生的竞态条件。

### 4.3.6 Android 属性系统

属性系统是 Android 的全局键值存储，实现在 `system/core/init/property_service.cpp` 中。属性是启动期间配置和进程间通信的主要机制。

属性遵循命名约定，以决定其行为：

| 前缀 | 行为 |
|---|---|
| `ro.*` | 只读；只能设置一次（通常在启动期间） |
| `persist.*` | 持久化到磁盘；重启后保留 |
| `sys.*` | 系统属性；通用 |
| `init.svc.*` | 由 init 自动设置以跟踪服务状态 |
| `ctl.*` | 控制属性；触发 init 动作（启动/停止/重启服务） |
| `next_boot.*` | 持久化，在下次启动时应用 |

属性服务对所有属性操作强制执行 SELinux MAC（强制访问控制）。从 `property_service.cpp` 中，`CheckPermissions()` 函数（在第 498 行附近声明）验证调用进程是否具有 SELinux 权限来设置给定属性：

```cpp
// system/core/init/property_service.cpp, lines 498-499
uint32_t CheckPermissions(const std::string& name, const std::string& value,
                          const std::string& source_context, const ucred& cr,
                          std::string* error) {
```

控制属性（`ctl.*`）得到特殊处理。当进程将 `ctl.start` 设置为服务名称时，属性服务将其作为控制消息转发给 init 的主循环，后者随后启动该服务。从第 439-465 行，`SendControlMessage()` 函数处理此情况：

```cpp
// system/core/init/property_service.cpp, lines 439-466
static uint32_t SendControlMessage(const std::string& msg, const std::string& name,
                                   pid_t pid, SocketConnection* socket,
                                   std::string* error) {
    auto lock = std::lock_guard{accept_messages_lock};
    if (!accept_messages) {
        if (msg == "stop") return PROP_SUCCESS;
        *error = "Received control message after shutdown, ignoring";
        return PROP_ERROR_HANDLE_CONTROL_MESSAGE;
    }
    // ...
    bool queue_success = QueueControlMessage(msg, name, pid, fd);
```

`init.cpp` 中的 `PropertyChanged()` 函数（第 365-388 行）展示了属性变更如何在系统中流动：

```cpp
// system/core/init/init.cpp, lines 365-388
void PropertyChanged(const std::string& name, const std::string& value) {
    if (name == "sys.powerctl") {
        trigger_shutdown(value);
    } else if (name == "sys.shutdown.requested") {
        HandleShutdownRequestedMessage(value);
    }

    if (property_triggers_enabled) {
        ActionManager::GetInstance().QueuePropertyChange(name, value);
        WakeMainInitThread();
    }

    prop_waiter_state.CheckAndResetWait(name, value);
}
```

`sys.powerctl` 属性以最高紧急度处理 —— 它绕过正常事件队列来触发即时关机/重启。

### 4.3.7 init.rc 语言

init.rc 语言是一种领域特定语言，用于声明 init 管理的服务和动作。主文件位于 `system/core/rootdir/init.rc`。

#### 文件结构和导入

init.rc 文件以导入语句开头，引入额外的配置文件：

```
# system/core/rootdir/init.rc, lines 7-13
import /init.environ.rc
import /system/etc/init/hw/init.usb.rc
import /init.${ro.hardware}.rc
import /vendor/etc/init/hw/init.${ro.hardware}.rc
import /system/etc/init/hw/init.usb.configfs.rc
import /system/etc/init/hw/init.${ro.zygote}.rc
```

注意属性扩展的使用：`${ro.hardware}` 被替换为设备的硬件名称，而 `${ro.zygote}` 决定使用哪种 Zygote 配置（32位、64位或两者）。

#### 动作和触发器

动作是在触发条件满足时执行的命令块：

```
on <trigger>
    <command>
    <command>
    ...
```

`early-init` 触发器最先运行，设置基本的内核参数：

```
# system/core/rootdir/init.rc, lines 15-46
on early-init
    # Disable sysrq from keyboard
    write /proc/sys/kernel/sysrq 0

    # Android doesn't need kernel module autoloading, and it causes SELinux
    # denials.  So disable it by setting modprobe to the empty string.
    write /proc/sys/kernel/modprobe \n

    # Set the security context of /adb_keys if present.
    restorecon /adb_keys

    # Set the security context of /postinstall if present.
    restorecon /postinstall

    # memory.pressure_level used by lmkd
    chown root system /dev/memcg/memory.pressure_level
    chmod 0040 /dev/memcg/memory.pressure_level
    # app mem cgroups, used by activity manager, lmkd and zygote
    mkdir /dev/memcg/apps/ 0755 system system
    # cgroup for system_server and surfaceflinger
    mkdir /dev/memcg/system 0550 system system
```

`late-init` 触发器是主要的启动编排器，将文件系统挂载和服务启动序列串联起来：

```
# system/core/rootdir/init.rc, lines 518-546
on late-init
    trigger early-fs

    # Mount fstab in init.{$device}.rc by mount_all command. Optional parameter
    # '--early' can be specified to skip entries with 'latemount'.
    # /system and /vendor must be mounted by the end of the fs stage,
    # while /data is optional.
    trigger fs
    trigger post-fs

    # Mount fstab in init.{$device}.rc by mount_all with '--late' parameter
    # to only mount entries with 'latemount'. This is needed if '--early' is
    # specified in the previous mount_all command on the fs stage.
    trigger late-fs

    # Now we can mount /data. File encryption requires keymaster to decrypt
    # /data, which in turn can only be loaded when system properties are present.
    trigger post-fs-data

    # Should be before netd, but after apex, properties and logging is available.
    trigger load-bpf-programs

    # Now we can start zygote.
    trigger zygote-start

    # Remove a file to wake up anything waiting for firmware.
    trigger firmware_mounts_complete
```

在 Android 17 中，这里只有单个 `trigger load-bpf-programs`。更早的版本还会排队一个单独的 `bpf-progs-loaded` 触发器（以及一个 `wait_for_prop bpf.progs_loaded 1`）；该额外触发器已被移除，因此在当前的 `init.rc` 中不要期待它。

触发器链图：

```mermaid
flowchart TD
    LI["late-init"]
    EFS["early-fs"]
    FS["fs<br/>(mount_all --early)"]
    PFS["post-fs"]
    LFS["late-fs<br/>(mount_all --late)"]
    PFSD["post-fs-data<br/>(mount /data)"]
    BPF["load-bpf-programs"]
    ZS["zygote-start"]
    BOOT["boot"]

    LI --> EFS --> FS --> PFS --> LFS --> PFSD --> BPF --> ZS --> BOOT

    style LI fill:#2d3436,color:#fff
    style PFSD fill:#e17055,color:#fff
    style ZS fill:#d63031,color:#fff
    style BOOT fill:#00b894,color:#fff
```

`post-fs-data` 触发器特别重要，因为它准备 `/data` 分区：

```
# system/core/rootdir/init.rc, lines 663-680
on post-fs-data

    # Start checkpoint before we touch data
    exec - system system -- /system/bin/vdc checkpoint prepareCheckpoint

    # We chown/chmod /data again so because mount is run as root + defaults
    chown system system /data
    chmod 0771 /data
    # We restorecon /data in case the userdata partition has been reset.
    restorecon /data

    # Make sure we have the device encryption key.
    installkey /data

    # Start bootcharting as soon as possible after the data partition is
    # mounted to collect more data.
    mkdir /data/bootchart 0755 shell shell encryption=Require
    bootchart start
```

`zygote-start` 触发器是关键 Java 运行时开始的地方：

```
# system/core/rootdir/init.rc, lines 1091-1095
on zygote-start
    wait_for_prop odsign.verification.done 1
    start statsd
    start zygote
    start zygote_secondary
```

注意 `wait_for_prop` 命令：Zygote 启动被 `odsign.verification.done` 门控，这表明设备签名验证已经完成。这确保了 Zygote 将要加载的 ART 工件已经被验证。

#### 属性触发器

动作也可以由属性变更触发：

```
on property:sys.boot_completed=1 && property:ro.config.batteryless=true
    write /proc/sys/vm/dirty_expire_centisecs 200
    write /proc/sys/vm/dirty_writeback_centisecs 200
```

每当任何属性变更时都会评估属性触发器。如果条件匹配，则执行关联的命令。复合触发器（使用 `&&`）要求所有条件同时为真。

#### 服务定义

服务是 init 管理的持久进程。以下是来自 `system/core/rootdir/init.zygote64.rc` 的主要 Zygote 服务定义：

```
# system/core/rootdir/init.zygote64.rc, lines 1-20
service zygote /system/bin/app_process64 -Xzygote /system/bin --zygote --start-system-server --socket-name=zygote
    class main
    priority -20
    user root
    group root readproc reserved_disk
    socket zygote stream 660 root system
    socket usap_pool_primary stream 660 root system
    onrestart exec_background - system system -- /system/bin/vdc volume abort_fuse
    onrestart write /sys/power/state on
    onrestart write /sys/power/wake_lock zygote_kwl
    onrestart restart audioserver
    onrestart restart cameraserver
    onrestart restart media
    onrestart restart --only-if-running media.tuner
    onrestart restart netd
    onrestart restart wificond
    task_profiles ProcessCapacityHigh MaxPerformance
    critical window=${zygote.critical_window.minute:-off} target=zygote-fatal
```

让我们逐一解析每个指令：

| 指令 | 含义 |
|---|---|
| `service zygote` | 声明一个名为 "zygote" 的服务 |
| `/system/bin/app_process64` | 可执行文件路径 |
| `-Xzygote` | 传递给 Dalvik/ART 虚拟机 |
| `--zygote` | 告知 app_process 以 Zygote 模式启动 |
| `--start-system-server` | 初始化后 fork system_server |
| `class main` | 属于 "main" 服务类 |
| `priority -20` | 以最高调度优先级运行 |
| `user root` / `group root` | 以 root 运行（Zygote 需要 root 来 fork 和设置 UID） |
| `socket zygote stream 660` | 在 `/dev/socket/zygote` 创建 UNIX 套接字 |
| `socket usap_pool_primary` | USAP（未特殊化应用进程）池的套接字 |
| `onrestart restart audioserver` | 当 Zygote 重启时，也重启这些服务 |
| `critical window=...` | 如果 Zygote 崩溃过于频繁，则重启设备 |

`critical` 指令是一个安全网：如果 Zygote 在指定时间窗口内反复崩溃，init 将重启设备进入恢复模式，以防止崩溃循环。

对于同时支持 64 位和 32 位应用的设备，使用文件 `init.zygote64_32.rc`：

```
# system/core/rootdir/init.zygote64_32.rc, lines 1-11
import /system/etc/init/hw/init.zygote64.rc

service zygote_secondary /system/bin/app_process32 -Xzygote /system/bin --zygote --socket-name=zygote_secondary --enable-lazy-preload
    class main
    priority -20
    user root
    group root readproc reserved_disk
    socket zygote_secondary stream 660 root system
    socket usap_pool_secondary stream 660 root system
    onrestart restart zygote
    task_profiles ProcessCapacityHigh MaxPerformance
```

次要 Zygote 使用 `--enable-lazy-preload`，意味着它将类预加载推迟到第一次应用 fork 请求。这节省了启动时间，因为在现代设备上 32 位应用相对较少。

### 4.3.8 init.rc 解析流程

```mermaid
flowchart TD
    PS["Parse /system/etc/init/hw/init.rc"]
    PI["Process 'import' directives<br/>(init.environ.rc, init.usb.rc,<br/>init.{hw}.rc, init.{zygote}.rc)"]
    PSP["Parse /system/etc/init/*.rc"]
    PV["Parse /vendor/etc/init/*.rc"]
    PO["Parse /odm/etc/init/*.rc"]
    PP["Parse /product/etc/init/*.rc"]
    PSE["Parse /system_ext/etc/init/*.rc"]
    BQ["Build Action Queue<br/>(sorted by trigger order)"]
    EI["Queue: early-init trigger"]
    IN["Queue: init trigger"]
    LI["Queue: late-init trigger"]
    ML["Enter main loop:<br/>ExecuteOneCommand() per iteration"]

    PS --> PI --> PSP --> PSE --> PV --> PO --> PP --> BQ
    BQ --> EI --> IN --> LI --> ML

    style PS fill:#0984e3,color:#fff
    style BQ fill:#e17055,color:#fff
    style ML fill:#00b894,color:#fff
```

### 4.3.9 常用 init.rc 内置命令摘要

下表列出了最常用的 init.rc 命令：

| 命令 | 示例 | 描述 |
|---|---|---|
| `mkdir` | `mkdir /data/system 0775 system system` | 创建具有权限的目录 |
| `write` | `write /proc/sys/kernel/sysrq 0` | 将字符串写入文件 |
| `chmod` | `chmod 0660 /dev/kmsg` | 更改文件权限 |
| `chown` | `chown system system /data` | 更改文件所有者 |
| `mount` | `mount ext4 /dev/block/sda1 /system` | 挂载文件系统 |
| `mount_all` | `mount_all /vendor/etc/fstab.device` | 挂载 fstab 中的所有条目 |
| `start` | `start servicemanager` | 启动服务 |
| `stop` | `stop console` | 停止服务 |
| `restart` | `restart zygote` | 重启服务 |
| `setprop` | `setprop ro.build.type userdebug` | 设置系统属性 |
| `trigger` | `trigger late-init` | 触发事件 |
| `exec` | `exec -- /system/bin/vdc ...` | Fork+exec 并等待完成 |
| `exec_start` | `exec_start apexd-bootstrap` | 启动服务并等待 |
| `wait` | `wait /dev/block/sda1 5` | 等待文件出现（超时） |
| `wait_for_prop` | `wait_for_prop sys.odsign.status done` | 等待属性值 |
| `symlink` | `symlink ../tun /dev/net/tun` | 创建符号链接 |
| `restorecon` | `restorecon /dev` | 恢复 SELinux 上下文 |
| `installkey` | `installkey /data` | 安装加密密钥 |
| `class_start` | `class_start core` | 启动某类中的所有服务 |
| `class_stop` | `class_stop late_start` | 停止某类中的所有服务 |
| `enable` | `enable some_service` | 启用已禁用的服务 |
| `setrlimit` | `setrlimit nice 40 40` | 设置资源限制 |
| `import` | `import /init.${ro.hardware}.rc` | 导入另一个 rc 文件 |

---
## 4.4 Zygote：应用孵化器

Zygote 是让 Android 实现极快应用启动速度的进程。它并非为每个新应用从头加载整个 Android 框架，而是预先加载一次框架后复制自身。子进程通过 Linux 的写时复制（copy-on-write）内存共享继承所有预加载的代码和数据，使得从框架角度看，应用启动几乎是即时的。

### 4.4.1 从 init 到 Zygote：原生桥接

当 init 启动 Zygote 服务时，它会执行 `app_process64`（或 `app_process32`），这是定义在 `frameworks/base/cmds/app_process/app_main.cpp` 中的原生入口点。

第 173 行的 `main()` 函数首先创建了 `AppRuntime`，它是 `AndroidRuntime` 的子类，为 app_process 上下文定制了行为：

```cpp
// frameworks/base/cmds/app_process/app_main.cpp, lines 173-189
int main(int argc, char* const argv[])
{
    // ...
    AppRuntime runtime(argv[0], computeArgBlockSize(argc, argv));
    // Process command line arguments
    // ignore argv[0]
    argc--;
    argv++;
```

在解析命令行参数后，第 257–282 行的关键决策点通过 `--zygote` 标志决定执行路径：

```cpp
// frameworks/base/cmds/app_process/app_main.cpp, lines 257-282
bool zygote = false;
bool startSystemServer = false;
bool application = false;
String8 niceName;
String8 className;

++i;  // Skip unused "parent dir" argument.
while (i < argc) {
    const char* arg = argv[i++];
    if (strcmp(arg, "--zygote") == 0) {
        zygote = true;
        niceName = ZYGOTE_NICE_NAME;
    } else if (strcmp(arg, "--start-system-server") == 0) {
        startSystemServer = true;
    } else if (strcmp(arg, "--application") == 0) {
        application = true;
    } else if (strncmp(arg, "--nice-name=", 12) == 0) {
        niceName = (arg + 12);
    } else if (strncmp(arg, "--", 2) != 0) {
        className = arg;
        break;
    } else {
        --i;
        break;
    }
}
```

在 Zygote 模式下，会创建 Dalvik 缓存、收集 ABI 信息，然后以 `ZygoteInit` 作为入口类启动 Android 运行时：

```cpp
// frameworks/base/cmds/app_process/app_main.cpp, lines 305-343
if (!className.empty()) {
    // Not in zygote mode...
} else {
    // We're in zygote mode.
    maybeCreateDalvikCache();

    if (startSystemServer) {
        args.add(String8("start-system-server"));
    }

    char prop[PROP_VALUE_MAX];
    if (property_get(ABI_LIST_PROPERTY, prop, NULL) == 0) {
        LOG_ALWAYS_FATAL("app_process: Unable to determine ABI list...");
        return 11;
    }

    String8 abiFlag("--abi-list=");
    abiFlag.append(prop);
    args.add(abiFlag);
    // ...
}

if (zygote) {
    runtime.start("com.android.internal.os.ZygoteInit", args, zygote);
} else if (!className.empty()) {
    runtime.start("com.android.internal.os.RuntimeInit", args, zygote);
}
```

`runtime.start()` 调用会启动 ART 虚拟机，加载指定的 Java 类并调用其 `main()` 方法。这是从原生 C++ 代码到 Java 代码的转接点。

`AppRuntime` 类为生命周期事件提供了回调方法。`onZygoteInit()` 回调（第 92–97 行）会在从 Zygote 复刻出进程时启动 Binder 线程池：

```cpp
// frameworks/base/cmds/app_process/app_main.cpp, lines 92-97
virtual void onZygoteInit()
{
    sp<ProcessState> proc = ProcessState::self();
    ALOGV("App process: starting thread pool.\n");
    proc->startThreadPool();
}
```

这一点至关重要：Zygote 自身并不会启动 Binder 线程池（因为它不需要），但每个从 Zygote 复刻出的子进程在完成特化后会立即启动一个。这便是应用进程能够进行进程间通信（IPC）的原因。

### 4.4.2 ZygoteInit.java：Java 侧入口点

`frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`（第 824 行）中的 `ZygoteInit.main()` 是 Java 入口点：

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 824-941
@UnsupportedAppUsage
public static void main(String[] argv) {
    ZygoteServer zygoteServer = null;

    // Mark zygote start. This ensures that thread creation will throw
    // an error.
    ZygoteHooks.startZygoteNoThreadCreation();

    // Zygote goes into its own process group.
    try {
        Os.setpgid(0, 0);
    } catch (ErrnoException ex) {
        throw new RuntimeException("Failed to setpgid(0,0)", ex);
    }

    Runnable caller;
    try {
        // ...
        boolean startSystemServer = false;
        String zygoteSocketName = "zygote";
        String abiList = null;
        boolean enableLazyPreload = false;
        for (int i = 1; i < argv.length; i++) {
            if ("start-system-server".equals(argv[i])) {
                startSystemServer = true;
            } else if ("--enable-lazy-preload".equals(argv[i])) {
                enableLazyPreload = true;
            } else if (argv[i].startsWith(ABI_LIST_ARG)) {
                abiList = argv[i].substring(ABI_LIST_ARG.length());
            } else if (argv[i].startsWith(SOCKET_NAME_ARG)) {
                zygoteSocketName = argv[i].substring(SOCKET_NAME_ARG.length());
            }
        }
```

`ZygoteHooks.startZygoteNoThreadCreation()` 调用是一项安全措施：它标记当前状态，使得任何创建新线程的尝试都会抛出异常。这是因为在多线程进程中执行 `fork()` 是危险的——只有调用线程会被复制到子进程中，导致互斥锁和其他同步原语处于未定义状态。

### 4.4.3 类与资源预加载

`preload()` 方法（第 127–173 行）是 Zygote 一次性支付加载 Android 框架开销的地方：

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 127-173
static void preload(TimingsTraceLog bootTimingsTraceLog) {
    Log.d(TAG, "begin preload");
    bootTimingsTraceLog.traceBegin("BeginPreload");
    beginPreload();
    bootTimingsTraceLog.traceEnd(); // BeginPreload
    bootTimingsTraceLog.traceBegin("PreloadClasses");
    preloadClasses();
    bootTimingsTraceLog.traceEnd(); // PreloadClasses
    bootTimingsTraceLog.traceBegin("CacheNonBootClasspathClassLoaders");
    cacheNonBootClasspathClassLoaders();
    bootTimingsTraceLog.traceEnd(); // CacheNonBootClasspathClassLoaders
    bootTimingsTraceLog.traceBegin("PreloadResources");
    Resources.preloadResources();
    bootTimingsTraceLog.traceEnd(); // PreloadResources
    Trace.traceBegin(Trace.TRACE_TAG_DALVIK, "PreloadAppProcessHALs");
    nativePreloadAppProcessHALs();
    Trace.traceEnd(Trace.TRACE_TAG_DALVIK);
    Trace.traceBegin(Trace.TRACE_TAG_DALVIK, "PreloadGraphicsDriver");
    maybePreloadGraphicsDriver();
    Trace.traceEnd(Trace.TRACE_TAG_DALVIK);
    preloadSharedLibraries();
    preloadTextResources();
    // ...
    WebViewFactory.prepareWebViewInZygote();
    endPreload();
    warmUpJcaProviders();
    Log.d(TAG, "end preload");

    sPreloadComplete = true;
}
```

预加载的顺序为：

1. **`preloadClasses()`**：从 `/system/etc/preloaded-classes` 加载约 15,000 多个类（路径在第 111 行定义为 `PRELOADED_CLASSES`）。文件中的每一行都是一个完整限定类名，通过 `Class.forName()` 加载。

2. **`cacheNonBootClasspathClassLoaders()`**：为不在引导类路径（boot classpath）上但旧应用需要的遗留库预创建类加载器（ClassLoader）：
   - `android.hidl.base-V1.0-java.jar`
   - `android.hidl.manager-V1.0-java.jar`
   - `android.test.base.jar`
   - `org.apache.http.legacy.jar`

3. **`Resources.preloadResources()`**：将系统的默认资源（可绘制对象、布局、主题）加载到内存中。

4. **`nativePreloadAppProcessHALs()`**：预加载应用进程所需的 HAL（硬件抽象层）库。

5. **`maybePreloadGraphicsDriver()`**：通过调用一次 OpenGL/Vulkan 将图形驱动强制加载到内存中。

6. **`preloadSharedLibraries()`**：加载关键的原生库：

    ```java
    // frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 195-207
    private static void preloadSharedLibraries() {
        Log.i(TAG, "Preloading shared libraries...");
        System.loadLibrary("android");
        System.loadLibrary("jnigraphics");
        // ...
    }
    ```

7. **`warmUpJcaProviders()`**：预先初始化 Java 加密体系结构（Java Cryptography Architecture）提供者，以避免加密操作的冷启动延迟。

`preloadClasses()` 方法（第 284–397 行）是最耗时的步骤。它在加载类时临时放弃 root 权限（以防止静态初始化代码获得意外的访问权限），之后恢复：

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 306-315
boolean droppedPriviliges = false;
if (reuid == ROOT_UID && regid == ROOT_GID) {
    try {
        Os.setregid(ROOT_GID, UNPRIVILEGED_GID);
        Os.setreuid(ROOT_UID, UNPRIVILEGED_UID);
    } catch (ErrnoException ex) {
        throw new RuntimeException("Failed to drop root", ex);
    }
    droppedPriviliges = true;
}
```

### 4.4.4 复刻出 system_server

预加载完成后，Zygote 会复刻出它的第一个也是最重要的子进程：`system_server`。`forkSystemServer()` 方法（第 691–799 行）设置复刻参数：

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 718-729
/* Hardcoded command line to start the system server */
String[] args = {
        "--setuid=1000",
        "--setgid=1000",
        "--setgroups=1001,1002,1003,1004,1005,1006,1007,1008,1009,1010,1018,1021,1023,"
                + "1024,1032,1065,3001,3002,3003,3005,3006,3007,3009,3010,3011,3012",
        "--capabilities=" + capabilities + "," + capabilities,
        "--nice-name=system_server",
        "--runtime-args",
        "--target-sdk-version=" + VMRuntime.SDK_VERSION_CUR_DEVELOPMENT,
        "com.android.server.SystemServer",
};
```

关键细节：

- **UID 1000**：`system` 用户，而非 root。system_server 会放弃 root 权限。
- **组（Groups）**：一组特定的附加组，赋予访问网络、蓝牙、日志等功能的能力。
- **Capabilities**：Linux 权能（Capabilities，不要与 Android 权限混淆），包括 `CAP_KILL`、`CAP_NET_ADMIN`、`CAP_SYS_NICE` 等。
- **入口类**：`com.android.server.SystemServer`

实际的复刻发生在第 777 行：

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 777-783
/* Request to fork the system server process */
pid = Zygote.forkSystemServer(
        parsedArgs.mUid, parsedArgs.mGid,
        parsedArgs.mGids,
        parsedArgs.mRuntimeFlags,
        null,
        parsedArgs.mPermittedCapabilities,
        parsedArgs.mEffectiveCapabilities);
```

在子进程（pid == 0）中，服务器套接字被关闭（子进程不接收复刻请求），随后开始系统服务器初始化：

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 789-796
/* For child process */
if (pid == 0) {
    if (hasSecondZygote(abiList)) {
        waitForSecondaryZygote(socketName);
    }
    zygoteServer.closeServerSocket();
    return handleSystemServerProcess(parsedArgs);
}
```

### 4.4.5 Zygote 选择循环

复刻出 system_server 后，Zygote 进入选择循环（select loop），等待来自 `system_server` 的复刻请求（通过 `zygote` 套接字）：

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java, lines 901-916
if (startSystemServer) {
    Runnable r = forkSystemServer(abiList, zygoteSocketName, zygoteServer);
    if (r != null) {
        r.run();
        return;
    }
}

Log.i(TAG, "Accepting command socket connections");

// The select loop returns early in the child process after a fork and
// loops forever in the zygote.
caller = zygoteServer.runSelectLoop(abiList);
```

选择循环在 Zygote 进程中永远运行。当 ActivityManagerService 需要启动新应用时，它会向 Zygote 套接字发送命令，指定 UID、GID、权能、SELinux 上下文等参数。Zygote 执行复刻并应用这些参数，子进程即成为新的应用。

### 4.4.6 USAP：未特化应用进程

现代 Android 包含 USAP（Unspecialized App Process，未特化应用进程）池，这是一种优化：Zygote 会预先复刻出一批未特化进程。当需要启动新应用时，不再执行 fork+specialize（耗时操作），而是直接对已复刻的 USAP 进行特化，从而降低应用启动延迟。

USAP 套接字与主 Zygote 套接字一同创建（如 `init.zygote64.rc` 服务定义所示）：

```
socket usap_pool_primary stream 660 root system
```

### 4.4.7 完整的 Zygote 流程

```mermaid
flowchart TD
    IS["init starts<br/>app_process64 --zygote"]
    NI["app_main.cpp: Create AppRuntime<br/>Start ART VM"]
    JE["ZygoteInit.main()<br/>Disable thread creation"]

    subgraph "Preloading"
        PC["preloadClasses()<br/>~15,000 classes from<br/>/system/etc/preloaded-classes"]
        PR["preloadResources()<br/>System drawables, layouts"]
        PH["preloadAppProcessHALs()"]
        PG["preloadGraphicsDriver()"]
        PL["preloadSharedLibraries()<br/>libandroid, libjnigraphics"]
        PW["prepareWebViewInZygote()"]
        PJ["warmUpJcaProviders()"]
    end

    GC["gcAndFinalize()<br/>Clean up before forking"]
    NS["initNativeState()<br/>Enable thread creation"]
    SS["Create ZygoteServer<br/>Listen on /dev/socket/zygote"]

    FS["forkSystemServer()<br/>fork() → system_server (PID ~500)"]

    subgraph "Parent (Zygote)"
        SL["runSelectLoop()<br/>Wait for fork requests<br/>Forever..."]
        FK["On request: fork() → specialize → app"]
    end

    subgraph "Child (system_server)"
        CS["Close Zygote socket"]
        HSP["handleSystemServerProcess()"]
        SSM["SystemServer.main()"]
    end

    IS --> NI --> JE
    JE --> PC --> PR --> PH --> PG --> PL --> PW --> PJ
    PJ --> GC --> NS --> SS --> FS
    FS -->|"pid == 0"| CS --> HSP --> SSM
    FS -->|"pid > 0"| SL --> FK

    style IS fill:#2d3436,color:#fff
    style FS fill:#d63031,color:#fff
    style SL fill:#00b894,color:#fff
    style SSM fill:#e17055,color:#fff
```

---
## 4.5 system_server 的启动

`system_server` 进程是 Android 框架（Framework）的核心中枢。它承载了超过 100 项系统服务（System Services），这些服务共同提供了应用程序所依赖的 API 与功能。其入口点是位于 `frameworks/base/services/java/com/android/server/SystemServer.java` 的 `SystemServer.java`。

### 4.5.1 SystemServer 入口点

位于第 726 行的 `main()` 方法极为简洁：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 726-728
public static void main(String[] args) {
    new SystemServer().run();
}
```

构造函数（第 730-743 行）记录了启动信息：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 730-743
public SystemServer() {
    // Check for factory test mode.
    mFactoryTestMode = FactoryTest.getMode();

    // Record process start information.
    mStartCount = SystemProperties.getInt(SYSPROP_START_COUNT, 0) + 1;
    mRuntimeStartElapsedTime = SystemClock.elapsedRealtime();
    mRuntimeStartUptime = SystemClock.uptimeMillis();

    // Remember if it's runtime restart or reboot.
    mRuntimeRestart = mStartCount > 1;
}
```

`mStartCount` 用于记录自上次重启以来 system_server 已启动的次数。若该计数大于 1，则表示发生了一次运行时重启（runtime restart），即 system_server 崩溃后由 Zygote 重新启动，而 Zygote 本身又是由 init 重新启动的。

### 4.5.2 `run()` 方法：引导阶段

私有方法 `run()`（第 852-1099 行）包含了完整的 system_server 初始化序列。它首先进行关键的设置：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 852-1001 (abridged)
private void run() {
    // ...
    t.traceBegin("InitBeforeStartServices");

    // Record the process start information in sys props.
    SystemProperties.set(SYSPROP_START_COUNT, String.valueOf(mStartCount));
    // ...

    // Here we go!
    Slog.i(TAG, "Entered the Android system server!");
    // ...

    // Mmmmmm... more memory!
    VMRuntime.getRuntime().clearGrowthLimit();

    // Ensure binder calls into the system always run at foreground priority.
    BinderInternal.disableBackgroundScheduling(true);

    // Increase the number of binder threads in system_server
    BinderInternal.setMaxThreads(sMaxBinderThreads);

    // Prepare the main looper thread (this thread).
    android.os.Process.setThreadPriority(
            android.os.Process.THREAD_PRIORITY_FOREGROUND);
    Looper.prepareMainLooper();
    // ...

    // Initialize native services.
    System.loadLibrary("android_servers");
    // ...

    // Initialize the system context.
    createSystemContext();
    // ...

    // Create the system service manager.
    mSystemServiceManager = new SystemServiceManager(mSystemContext);
```

关键设置步骤：

- **`clearGrowthLimit()`**：移除堆（Heap）增长限制，使 system_server 能够访问所有可用的堆内存。
- **`setMaxThreads(31)`**：将 Binder 线程的最大数量设置为 31（即第 510 行的常量 `sMaxBinderThreads`），远高于普通应用的默认值。
- **`Looper.prepareMainLooper()`**：为主线程设置消息循环（Message Loop）。
- **`System.loadLibrary("android_servers")`**：加载包含系统服务 JNI 实现的原生伴生库（Native Companion Library）。
- **`createSystemContext()`**：创建供服务使用的系统级 `Context`。

### 4.5.3 四个服务启动阶段

初始化完成后，`run()` 方法分四个不同的阶段启动服务（第 1047-1050 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 1041-1050
// Start services.
try {
    t.traceBegin("StartServices");
    // ...
    startBootstrapServices(t);
    startCoreServices(t);
    startOtherServices(t);
    startApexServices(t);
    // ...
    CriticalEventLog.getInstance().logSystemServerStarted();
} catch (Throwable ex) {
    Slog.e("System", "************ Failure starting system services", ex);
    throw ex;
}
```

当所有服务启动完毕后，system_server 进入其主循环：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 1080-1082
// Loop forever.
Looper.loop();
throw new RuntimeException("Main thread loop unexpectedly exited");
```

### 4.5.4 引导服务（Bootstrap Services）

`startBootstrapServices()` 方法（第 1192-1461 行）会启动那些具有复杂相互依赖关系，因此必须一起初始化的服务。它们是系统的绝对基础：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 1186-1191
/**
 * Starts the small tangle of critical services that are needed to get the
 * system off the ground.  These services have complex mutual dependencies
 * which is why we initialize them all in one place here.
 */
private void startBootstrapServices(@NonNull TimingsTraceAndSlog t) {
```

引导服务的启动顺序（摘自实际源代码）：

| 顺序 | 服务 | 源代码行号 | 用途 |
|---|---|---|---|
| 1 | ArtModuleServiceInitializer | 1195 | ART 运行时集成 |
| 2 | Watchdog | 1208 | 死锁检测 |
| 3 | ProtoLogConfigurationService | 1215 | ProtoLog 框架 |
| 4 | PlatformCompat | 1226 | 应用兼容性框架（App Compatibility Framework） |
| 5 | FileIntegrityService | 1237 | 文件系统完整性 |
| 6 | Installer | 1244 | 包安装支持 |
| 7 | DeviceIdentifiersPolicyService | 1250 | 设备标识符访问策略 |
| 8 | FeatureFlagsService | 1256 | 运行时功能标志（Runtime Feature Flags） |
| 9 | UriGrantsManagerService | 1261 | 内容 URI 权限 |
| 10 | PowerStatsService | 1265 | 功耗测量 |
| 11 | IStatsService | 1270 | 统计信息收集（原生） |
| 12 | MemtrackProxyService | 1276 | 内存跟踪 |
| 13 | AccessCheckingService | 1281 | 权限与 AppOp 管理 |
| 14 | ActivityTaskManagerService + ActivityManagerService | 1290-1294 | Activity 生命周期、进程管理 |
| 15 | DataLoaderManagerService | 1302 | 增量数据加载 |
| 16 | IncrementalService | 1308 | 增量 APK 安装 |
| 17 | PowerManagerService | 1316 | 电源状态管理 |
| 18 | ThermalManagerService | 1320 | 温度监控 |
| 19 | RecoverySystemService | 1331 | OTA 与恢复 |
| 20 | LightsService | 1336 | LED 与背光控制 |
| 21 | DisplayManagerService | 1349 | 显示管理 |
| 22 | PHASE_WAIT_FOR_DEFAULT_DISPLAY | 1355 | *首个启动阶段检查点* |
| 23 | DomainVerificationService | 1366 | 应用链接验证 |
| 24 | PackageManagerService | 1372 | 包管理 |
| 25 | DexUseManagerLocal | 1389 | DEX 文件使用跟踪 |
| 26 | UserManagerService | 1406 | 多用户管理 |
| 27 | OverlayManagerService | 1435 | 运行时资源叠加（Runtime Resource Overlays） |
| 28 | SensorPrivacyService | 1446 | 传感器访问控制 |
| 29 | SensorService | 1458 | 硬件传感器管理 |

注意第 22 步（第 1355 行）的 `PHASE_WAIT_FOR_DEFAULT_DISPLAY`：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 1354-1356
// We need the default display before we can initialize the package manager.
t.traceBegin("WaitForDisplay");
mSystemServiceManager.startBootPhase(t, SystemService.PHASE_WAIT_FOR_DEFAULT_DISPLAY);
t.traceEnd();
```

该启动阶段是一个同步点：`PackageManagerService` 需要显示指标（Display Metrics）才能正确处理资源选择，因此它必须等到显示器可用之后才能启动。

### 4.5.5 核心服务（Core Services）

`startCoreServices()` 方法（第 1467-1544 行）会启动那些没有引导服务那样复杂依赖关系的基本服务：

| 顺序 | 服务 | 用途 |
|---|---|---|
| 1 | SystemConfigService | 系统配置 |
| 2 | BatteryService | 电池电量跟踪 |
| 3 | UsageStatsService | 应用使用统计 |
| 4 | WebViewUpdateService | WebView 组件更新 |
| 5 | CachedDeviceStateService | 设备状态缓存 |
| 6 | BinderCallsStatsService | Binder 调用分析 |
| 7 | LooperStatsService | Handler 消息分析 |
| 8 | RollbackManagerService | APK 回滚管理 |
| 9 | NativeTombstoneManagerService | 原生崩溃跟踪 |
| 10 | BugreportManagerService | 错误报告采集 |
| 11 | GpuService | GPU 驱动管理 |
| 12 | RemoteProvisioningService | 远程密钥预置 |

### 4.5.6 其他服务（Other Services）

`startOtherServices()` 方法（从第 1550 行开始）会启动剩余的约 70 多项系统服务。这是整个 SystemServer 中最长的方法，它会启动如下服务：

- WindowManagerService
- InputManagerService
- NetworkManagementService
- ConnectivityService
- NotificationManagerService
- LocationManagerService
- AudioService
- 以及更多

该方法还会根据设备的功能标志（Feature Flags）启动由 APEX 交付的服务，以及遗留的 Wear OS、TV 和 Automotive 相关服务。

### 4.5.7 启动阶段推进（Boot Phase Progression）

系统服务会经历一系列定义良好的启动阶段。每个阶段都代表系统就绪状态的一个里程碑。服务可以注册以在到达某个阶段时收到通知，从而执行依赖于其他服务可用性的额外初始化。

```mermaid
flowchart LR
    P1["<b>PHASE_WAIT_FOR_<br/>DEFAULT_DISPLAY</b><br/>(100)<br/>Display available"]
    P2["<b>PHASE_LOCK_<br/>SETTINGS_READY</b><br/>(480)<br/>Lock screen ready"]
    P3["<b>PHASE_SYSTEM_<br/>SERVICES_READY</b><br/>(500)<br/>Core services ready"]
    P4["<b>PHASE_DEVICE_<br/>SPECIFIC_SERVICES_READY</b><br/>(520)<br/>Device services ready"]
    P5["<b>PHASE_ACTIVITY_<br/>MANAGER_READY</b><br/>(550)<br/>AMS ready"]
    P6["<b>PHASE_THIRD_PARTY_<br/>APPS_CAN_START</b><br/>(600)<br/>Apps can launch"]
    P7["<b>PHASE_BOOT_<br/>COMPLETED</b><br/>(1000)<br/>Boot done"]

    P1 --> P2 --> P3 --> P4 --> P5 --> P6 --> P7

    style P1 fill:#0984e3,color:#fff
    style P3 fill:#e17055,color:#fff
    style P6 fill:#00b894,color:#fff
    style P7 fill:#d63031,color:#fff
```

| 阶段 | 值 | 描述 |
|---|---|---|
| `PHASE_WAIT_FOR_DEFAULT_DISPLAY` | 100 | 默认显示器已可用 |
| `PHASE_LOCK_SETTINGS_READY` | 480 | 锁屏设置已就绪 |
| `PHASE_SYSTEM_SERVICES_READY` | 500 | 核心系统服务已就绪 |
| `PHASE_DEVICE_SPECIFIC_SERVICES_READY` | 520 | 设备特定服务已就绪 |
| `PHASE_ACTIVITY_MANAGER_READY` | 550 | ActivityManagerService 已准备好启动 Activity |
| `PHASE_THIRD_PARTY_APPS_CAN_START` | 600 | 可以启动第三方应用 |
| `PHASE_BOOT_COMPLETED` | 1000 | 启动完成，所有服务正在运行 |

当达到 `PHASE_BOOT_COMPLETED` 时，系统属性 `sys.boot_completed` 会被设置为 `1`，启动动画被解除，主屏幕（启动器）Activity 被启动。这是向所有系统组件发出的、设备已完全可操作的信号。

### 4.5.8 启动动画生命周期

启动动画进程（`bootanim`）由 init.rc 作为服务启动，并通过循环显示默认的 Android 标志或自定义的制造商动画。该进程会一直运行，直到 system_server 通过将 `service.bootanim.exit` 属性设置为 `1` 来发出完成信号，这发生在到达 `PHASE_BOOT_COMPLETED` 的过程中。

### 4.5.9 完整的 system_server 启动时间线

```mermaid
sequenceDiagram
    participant Z as Zygote
    participant SS as system_server
    participant SM as SystemServiceManager
    participant AMS as ActivityManagerService
    participant WMS as WindowManagerService
    participant PMS as PackageManagerService

    Z->>SS: fork() + specialize
    SS->>SS: SystemServer.run()
    SS->>SS: Load native library<br/>Create system context
    SS->>SM: Create SystemServiceManager

    rect rgb(200, 220, 255)
        Note over SS,PMS: startBootstrapServices()
        SS->>SM: Start Watchdog
        SS->>SM: Start ActivityManagerService
        SS->>SM: Start PowerManagerService
        SS->>SM: Start DisplayManagerService
        SM-->>SS: PHASE_WAIT_FOR_DEFAULT_DISPLAY (100)
        SS->>SM: Start PackageManagerService
        SS->>SM: Start UserManagerService
        SS->>SM: Start SensorService
    end

    rect rgb(200, 255, 220)
        Note over SS,PMS: startCoreServices()
        SS->>SM: Start BatteryService
        SS->>SM: Start UsageStatsService
        SS->>SM: Start BugreportManagerService
    end

    rect rgb(255, 220, 200)
        Note over SS,PMS: startOtherServices()
        SS->>SM: Start WindowManagerService
        SS->>SM: Start InputManagerService
        SS->>SM: Start NetworkManagementService
        SS->>SM: Start ConnectivityService
        SS->>SM: Start NotificationManagerService
        SM-->>SS: PHASE_SYSTEM_SERVICES_READY (500)
        SM-->>SS: PHASE_ACTIVITY_MANAGER_READY (550)
        SM-->>SS: PHASE_THIRD_PARTY_APPS_CAN_START (600)
    end

    rect rgb(255, 255, 200)
        Note over SS,AMS: startApexServices()
        SS->>SM: Start APEX-delivered services
    end

    SM-->>SS: PHASE_BOOT_COMPLETED (1000)
    SS->>AMS: sys.boot_completed=1
    AMS->>WMS: Dismiss boot animation
    AMS->>AMS: Start Home/Launcher activity

    SS->>SS: Looper.loop() [forever]
```

---
## 4.6 深入探究：init.rc 语言

本节为 init.rc 语言提供一份全面的参考，每位 Android 平台开发者都需要理解它。

### 4.6.1 节（Sections）

Init.rc 文件由三种类型的节组成：

**动作（Actions）** 以 `on` 关键字开头：

```
on <trigger> [&& <trigger>]*
    <command>
    <command>
    ...
```

**服务（Services）** 以 `service` 关键字开头：

```
service <name> <pathname> [ <argument> ]*
    <option>
    <option>
    ...
```

**导入（Imports）** 用于引入其他 rc 文件：

```
import <path>
```

导入语句会在当前文件的所有节解析完毕后进行处理。属性展开（`${property.name}`）在导入路径中有效，可实现与硬件相关的配置：`import /init.${ro.hardware}.rc`。

### 4.6.2 触发器类型（Trigger Types）

Init 支持多种触发器类型：

**启动触发器（Boot triggers）** 在启动过程中仅触发一次：

| 触发器 | 触发时机 |
|---|---|
| `early-init` | 启动极早期，在大多数设置之前 |
| `init` | 基础设备设置之后 |
| `late-init` | 主启动编排触发器 |
| `early-fs` | 文件系统挂载之前 |
| `fs` | 文件系统挂载阶段 |
| `post-fs` | `/system` 和 `/vendor` 挂载之后 |
| `late-fs` | 稍晚的文件系统挂载阶段 |
| `post-fs-data` | `/data` 挂载之后 |
| `zygote-start` | 启动 Zygote 的时刻 |
| `boot` | 系统已为启动服务准备就绪 |
| `charger` | 设备处于仅充电模式 |

**属性触发器（Property triggers）** 在属性值匹配时触发：

```
on property:ro.debuggable=1
    start adbd

on property:vold.decrypt=trigger_restart_framework
    start surfaceflinger
    start zygote
```

**复合触发器（Compound triggers）** 组合了启动触发器和属性触发器：

```
on boot && property:ro.config.low_ram=true
    write /proc/sys/vm/dirty_expire_centisecs 200
    write /proc/sys/vm/dirty_background_ratio 5
```

复合触发器中的所有条件都必须为真，动作才会执行。当属性触发器作为复合触发器的一部分时，动作会在属性变更为指定值且所有其他条件均已满足时触发。

### 4.6.3 init 触发器：系统配置

`init` 触发器（位于 `system/core/rootdir/init.rc` 的第 106 行）负责执行基础的系统配置。下面是该动作的完整内容及注解：

```
# system/core/rootdir/init.rc, lines 106-184 (selected)
on init
    sysclktz 0

    # Mix device-specific information into the entropy pool
    copy /proc/cmdline /dev/urandom
    copy /proc/bootconfig /dev/urandom

    symlink /proc/self/fd/0 /dev/stdin
    symlink /proc/self/fd/1 /dev/stdout
    symlink /proc/self/fd/2 /dev/stderr

    # cpuctl hierarchy for devices using utilclamp
    mkdir /dev/cpuctl/foreground
    mkdir /dev/cpuctl/background
    mkdir /dev/cpuctl/top-app
    mkdir /dev/cpuctl/rt
    mkdir /dev/cpuctl/system
    mkdir /dev/cpuctl/system-background
    mkdir /dev/cpuctl/dex2oat
```

此动作设置了系统时钟时区，利用启动信息为熵池（entropy pool）播种（提升启动早期随机数的质量），创建标准 I/O 符号链接，并建立用于进程调度的 CPU 控制组（cgroup）层次结构。

CPU 控制组（foreground、background、top-app 等）对 Android 的进程调度至关重要。`ActivityManagerService` 随后会根据进程的重要性将其分配到这些组中，确保前台应用获得比后台进程更多的 CPU 时间。

### 4.6.4 服务选项参考

以下是 init.rc 中可用的全套服务选项：

| 选项 | 示例 | 描述 |
|---|---|---|
| `class <name>` | `class main` | 服务类别，用于成组启动/停止 |
| `user <name>` | `user system` | 以此用户身份运行 |
| `group <name> [<name>]*` | `group system inet` | 主组和附加组 |
| `capabilities <cap>+` | `capabilities NET_ADMIN NET_RAW` | 保留的 Linux 权能（capabilities） |
| `socket <name> <type> <perm> [user [group]]` | `socket zygote stream 660 root system` | 创建 UNIX 域套接字 |
| `file <path> <type>` | `file /dev/kmsg w` | 打开一个文件描述符 |
| `onrestart <command>` | `onrestart restart audioserver` | 重启时要运行的命令 |
| `oneshot` | | 进程退出后不重新启动 |
| `disabled` | | 不随所在类自动启动 |
| `critical [window=<min>] [target=<target>]` | `critical window=10 target=zygote-fatal` | 若崩溃过于频繁则重启设备 |
| `priority <int>` | `priority -20` | 调度优先级（-20 至 19） |
| `oom_score_adjust <int>` | `oom_score_adjust -1000` | OOM 杀手分数调整 |
| `namespace <ns>` | `namespace mnt` | 在挂载命名空间中运行 |
| `seclabel <label>` | `seclabel u:r:healthd:s0` | SELinux 安全标签 |
| `writepid <file>+` | `writepid /dev/cpuset/system/tasks` | 将 PID 写入这些文件 |
| `task_profiles <profile>+` | `task_profiles ProcessCapacityHigh` | 应用 cgroup/任务配置文件 |
| `interface <name> <instance>` | `interface aidl android.hardware.power.IPower/default` | 注册一个接口 |
| `stdio_to_kmsg` | | 将 stdout/stderr 重定向到 kmsg |
| `enter_namespace <ns> <path>` | `enter_namespace net /proc/1/ns/net` | 进入一个已存在的命名空间 |
| `gentle_kill` | | 在停止服务时先发送 SIGTERM，然后再发送 SIGKILL |
| `shutdown <behavior>` | `shutdown critical` | 系统关机期间的行为 |
| `restart_period <seconds>` | `restart_period 5` | 两次重启之间的最小间隔 |
| `timeout_period <seconds>` | `timeout_period 10` | 在 N 秒后终止服务 |
| `updatable` | | 服务可被 APEX 覆盖 |
| `sigstop` | | 在 fork 后发送 SIGSTOP（便于调试器附加） |

### 4.6.5 服务类别（Service Classes）

服务被分组到不同的类别中，这使 init 能够一次性启动或停止成组的服务。标准类别包括：

| 类别 | 用途 | 由什么启动 |
|---|---|---|
| `core` | Zygote 启动前需要的核心服务 | `on post-fs-data` / `class_start core` |
| `main` | 包括 Zygote 在内的主要服务 | `on zygote-start` / `class_start main` |
| `late_start` | 启动完成后才开始启动的服务 | `on boot` / `class_start late_start` |
| `hal` | 硬件抽象层服务 | 设备特定的触发器 |
| `early_hal` | 需要较早启动的 HAL 服务 | 在 `late-init` 之前 |

当执行 `class_start main` 时，所有类别为 `main` 且未被标记为 `disabled` 的服务都会被启动。类似地，`class_stop main` 会停止该类别中的所有服务。

### 4.6.6 Ueventd：设备节点管理

正如 4.3.1 节所述，当 init 以 `ueventd` 的名称被调用时，它将充当设备节点管理器。Ueventd 会监听内核 uevent，并在 `/dev/` 中以恰当的权限创建设备节点。

Ueventd 的配置位于 `ueventd.rc` 文件中。它们定义了设备节点的所有权和权限：

```
# Example ueventd rules
/dev/null                 0666   root       root
/dev/zero                 0666   root       root
/dev/full                 0666   root       root
/dev/random               0666   root       root
/dev/urandom              0666   root       root
/dev/ashmem               0666   root       root
/dev/binder               0666   root       root
/dev/hwbinder             0666   root       root
/dev/vndbinder            0666   root       root
```

一个独立的 Rust 库 `system/libueventd-rs/`（约 1900 行代码）提供了安全的抽象，用于通过内核 uevent（netlink）、sysfs 和 `/dev` 枚举和监视设备——基于 inotify 和 netlink 的事件流（inotify 监视 `/dev` 设备节点，而 kernel-uevent 和 net-interface 路径使用 netlink/rtnetlink）。这是一个通用设备库，被 `frameworks/native/services/serialservice/` 和 `frameworks/native/services/usbauthservice/` 等辅助服务所使用；它尚未集成到 init 中，也不创建 `/dev` 节点。C++ 版本的 `ueventd`（`system/core/init/ueventd.cpp`、`devices.cpp`）依然是实际生效的设备节点管理器。

### 4.6.7 init.rc 的处理顺序

理解 init.rc 文件的处理顺序对于调试启动问题至关重要。完整的处理顺序如下：

1. 首先解析 `/system/etc/init/hw/init.rc`
2. 收集 `init.rc` 中的所有 `import` 语句（但尚未处理）
3. 解析 `/system/etc/init/` 中的文件（按字母顺序）
4. 解析 `/system_ext/etc/init/` 中的文件
5. 解析 `/vendor/etc/init/` 中的文件
6. 解析 `/odm/etc/init/` 中的文件
7. 解析 `/product/etc/init/` 中的文件
8. 处理所有收集到的 `import` 语句（递归进行）

在每个目录内，`.rc` 文件按字母顺序处理。这意味着用数字前缀（例如 `01-myservice.rc`）为 rc 文件命名可能会影响处理顺序，但并不推荐依赖这一行为。

---
## 4.7 深入探索：属性服务（Property Service）内部机制

属性服务是启动过程中使用最频繁的 IPC（进程间通信）机制之一。本节将详细分析其实现。

### 4.7.1 属性存储

Android 属性存储在映射于 `/dev/__properties__/` 的共享内存区域中。属性区域被组织为字典树（trie，前缀树），以实现高效查找。每个属性区域文件会被内存映射到读取属性的每个进程中，使得读取操作极为快速（无需 IPC）。

属性存储的初始化在 `PropertyInit()` 中完成，该函数由 `init.cpp` 中的 `SecondStageMain()`（第 1126 行）调用。属性信息区域（`/dev/__properties__/property_info`）描述了字典树结构，并由 `property_info_area`（定义在 `property_service.cpp` 第 116 行）进行解析：

```cpp
// system/core/init/property_service.cpp, line 116
[[clang::no_destroy]] static PropertyInfoAreaFile property_info_area;
```

### 4.7.2 属性设置流程

当进程调用 `SystemProperties.set()`（Java）或 `__system_property_set()`（原生）时，请求通过 UNIX 域套接字（UNIX domain socket）流向运行在 init 进程内部的属性服务线程。流程如下：

```mermaid
sequenceDiagram
    participant App as App Process
    participant PS as Property Service (init thread)
    participant SE as SELinux
    participant SM as Shared Memory (/dev/__properties__)
    participant ML as Init Main Loop

    App->>PS: Connect to /dev/socket/property_service<br/>Send: name + value
    PS->>SE: selinux_check_access()<br/>Can this process set this property?
    alt Permission Denied
        SE-->>PS: Denied
        PS-->>App: PROP_ERROR_PERMISSION_DENIED
    else Permission Granted
        SE-->>PS: OK
        PS->>PS: Validate property name and value
        alt Control Property (ctl.*)
            PS->>ML: QueueControlMessage()
            PS->>ML: WakeMainInitThread()
        else Regular Property
            PS->>SM: __system_property_update() or<br/>__system_property_add()
            PS->>ML: NotifyPropertyChange()
            alt Persistent Property
                PS->>PS: WritePersistentProperty()
            end
        end
        PS-->>App: PROP_SUCCESS
    end
```

### 4.7.3 SELinux 属性访问控制

每个属性设置操作都会对照 SELinux 策略进行检查。`CheckMacPerms()` 函数（`property_service.cpp` 第 162-176 行）执行此检查：

```cpp
// system/core/init/property_service.cpp, lines 162-176
static bool CheckMacPerms(const std::string& name, const char* target_context,
                          const char* source_context, const ucred& cr) {
    if (!target_context || !source_context) {
        return false;
    }

    PropertyAuditData audit_data;
    audit_data.name = name.c_str();
    audit_data.cr = &cr;

    auto lock = std::lock_guard{selinux_check_access_lock};
    return selinux_check_access(source_context, target_context,
                                "property_service", "set",
                                &audit_data) == 0;
}
```

属性信息区域将属性名称映射到 SELinux 上下文。例如，`ro.build.*` 属性可能映射到 `build_prop`，而 `persist.sys.*` 可能映射到 `system_prop`。每个上下文都有独立的 SELinux 规则，控制哪些域可以读取或写入具有该上下文的属性。

审计回调（第 123-134 行）针对 SELinux 拒绝提供详细的日志记录：

```cpp
// system/core/init/property_service.cpp, lines 123-134
static int PropertyAuditCallback(void* data, security_class_t /*cls*/,
                                  char* buf, size_t len) {
    auto* d = reinterpret_cast<PropertyAuditData*>(data);

    if (!d || !d->name || !d->cr) {
        LOG(ERROR) << "AuditCallback invoked with null data arguments!";
        return 0;
    }

    snprintf(buf, len, "property=%s pid=%d uid=%d gid=%d",
             d->name, d->cr->pid, d->cr->uid, d->cr->gid);
    return 0;
}
```

### 4.7.4 属性服务线程

属性服务在独立于 init 主循环的线程中运行。这种设计至关重要：属性设置请求可能随时来自任何进程，若在主循环中处理这些请求将会延迟动作的执行。`SocketConnection` 类（起始于第 223 行）处理属性请求的传输协议：

```cpp
// system/core/init/property_service.cpp, lines 223-226
class SocketConnection {
  public:
    SocketConnection() = default;
    SocketConnection(int socket, const ucred& cred) : socket_(socket), cred_(cred) {}
```

每个连接通过 UNIX 套接字接收调用方的凭证（`ucred`），其中包含调用进程的 PID、UID 和 GID。这些凭证与 SELinux 上下文相结合，共同决定是否允许属性设置。

### 4.7.5 持久属性

具有 `persist.` 前缀的属性会被持久化存储在磁盘上的 `/data/property/` 目录下，它们在重启后依然存在。写入操作采用异步方式处理，以避免属性设置调用因磁盘 I/O 而阻塞：

```cpp
// system/core/init/property_service.cpp, lines 414-423
bool need_persist = StartsWith(name, "persist.") || StartsWith(name, "next_boot.");
if (socket && persistent_properties_loaded && need_persist) {
    if (persist_write_thread) {
        persist_write_thread->Write(name, value, std::move(*socket));
        return {};
    }
    WritePersistentProperty(name, value);
}
```

具有 `next_boot.` 前缀的属性同样会被持久化，但这些属性会在下次启动时方才应用，而非立即生效。

### 4.7.6 属性变更通知

当属性发生变更时，所有相关方都会收到通知。`NotifyPropertyChange()` 函数（第 178-185 行）在属性服务线程与 init 主循环之间架起了桥梁：

```cpp
// system/core/init/property_service.cpp, lines 178-185
void NotifyPropertyChange(const std::string& name, const std::string& value) {
    auto lock = std::lock_guard{accept_messages_lock};
    if (accept_messages) {
        PropertyChanged(name, value);
    }
}
```

该函数会调用 `init.cpp` 中的 `PropertyChanged()`，后者会将属性触发器加入队列并唤醒主线程。唤醒机制采用了 eventfd，如 `InstallInitNotifier()`（init.cpp 第 143-156 行）所示：

```cpp
// system/core/init/init.cpp, lines 143-156
static void InstallInitNotifier(Epoll* epoll) {
    wake_main_thread_fd = eventfd(0, EFD_CLOEXEC);
    if (wake_main_thread_fd == -1) {
        PLOG(FATAL) << "Failed to create eventfd for waking init";
    }
    auto clear_eventfd = [] {
        uint64_t counter;
        TEMP_FAILURE_RETRY(read(wake_main_thread_fd, &counter, sizeof(counter)));
    };

    if (auto result = epoll->RegisterHandler(wake_main_thread_fd, clear_eventfd);
        !result.ok()) {
        LOG(FATAL) << result.error();
    }
}
```

---
## 4.8 深入探究：system_server 服务类别

system_server 会启动远超 100 个服务。理解这些类别和关键服务对平台开发者至关重要。

### 4.8.1 startOtherServices：框架的主体部分

`SystemServer.java` 中的 `startOtherServices()` 方法（从第 1550 行开始）是该类中最长的方法。它会启动构成 Android 框架的“大杂烩”服务。以下是该方法中启动的关键服务的详细分解：

**输入和显示服务（约第 1707-1765 行）：**

```java
// frameworks/base/services/java/com/android/server/SystemServer.java
t.traceBegin("StartInputManagerService");
inputManager = mSystemServiceManager.startService(
        InputManagerService.Lifecycle.class).getService();
t.traceEnd();

t.traceBegin("StartWindowManagerService");
mSystemServiceManager.startBootPhase(t, SystemService.PHASE_WAIT_FOR_SENSOR_SERVICE);
wm = WindowManagerService.main(context, inputManager, !mFirstBoot,
        new PhoneWindowManager(), mActivityManagerService.mActivityTaskManager);
ServiceManager.addService(Context.WINDOW_SERVICE, wm, /* allowIsolated= */ false,
        DUMP_FLAG_PRIORITY_CRITICAL | DUMP_FLAG_PRIORITY_HIGH | DUMP_FLAG_PROTO);
t.traceEnd();
```

请注意 `PHASE_WAIT_FOR_SENSOR_SERVICE` 启动阶段关卡——WindowManagerService 需要传感器服务（用于旋转检测）才能完全初始化。

**存储和内容服务：**

```java
t.traceBegin("StartStorageManagerService");
mSystemServiceManager.startService(StorageManagerService.Lifecycle.class);
storageManager = IStorageManager.Stub.asInterface(
        ServiceManager.getService("mount"));
t.traceEnd();
```

StorageManagerService 必须在 NotificationManagerService 之前启动，因为有关 USB 连接和存储事件的通知依赖于它。

**连接服务：**

网络协议栈特别复杂，包含多个相互依赖的服务：

```java
t.traceBegin("StartBluetoothService");
mSystemServiceManager.startServiceFromJar(BLUETOOTH_SERVICE_CLASS,
    BLUETOOTH_APEX_SERVICE_JAR_PATH);
t.traceEnd();

t.traceBegin("IpConnectivityMetrics");
mSystemServiceManager.startService(IpConnectivityMetrics.class);
t.traceEnd();
```

蓝牙是从 APEX jar 文件（`/apex/com.android.bt/javalib/service-bluetooth.jar`）加载的，这展示了模块化系统服务已经变得多么完善。

### 4.8.2 APEX 交付的服务

现代 Android 通过 APEX 包交付许多系统服务。`startApexServices()` 方法启动来自可更新 APEX 模块的服务：

| APEX 模块 | 服务类 | 用途 |
|---|---|---|
| `com.android.os.statsd` | `StatsCompanion` | 统计信息收集 |
| `com.android.scheduling` | `RebootReadinessManagerService` | 安全重启调度 |
| `com.android.wifi` | `WifiService`, `WifiScanningService` | WiFi 管理 |
| `com.android.tethering` | `ConnectivityServiceInitializer` | 网络连接 |
| `com.android.uwb` | `UwbService` | 超宽带 |
| `com.android.bt` | `BluetoothService` | 蓝牙 |
| `com.android.devicelock` | `DeviceLockService` | 设备锁定/解锁 |
| `com.android.profiling` | `ProfilingService` | 系统性能分析 |

这些服务从各自 APEX 挂载点下的 JAR 文件加载，位于 `/apex/` 目录下。例如：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java
private static final String WIFI_APEX_SERVICE_JAR_PATH =
        "/apex/com.android.wifi/javalib/service-wifi.jar";
private static final String WIFI_SERVICE_CLASS =
        "com.android.server.wifi.WifiService";
```

### 4.8.3 安全模式检测

在启动其他大部分服务之前，WindowManagerService 会检查安全模式（第 1887 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1887
final boolean safeMode = wm.detectSafeMode();
if (safeMode) {
    Settings.Global.putInt(context.getContentResolver(),
            Settings.Global.AIRPLANE_MODE_ON, 1);
}
```

当用户在启动过程中按住特定按钮时会触发安全模式。在安全模式下，第三方应用会被禁用，并且飞行模式会自动启用。

### 4.8.4 服务启动时序约束

system_server 使用 `SystemServerInitThreadPool` 来尽可能并行化初始化。例如，辅助 Zygote 预加载和 HIDL 服务初始化在后台线程中运行：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 1781-1786
SystemServerInitThreadPool.submit(() -> {
    TimingsTraceAndSlog traceLog = TimingsTraceAndSlog.newAsyncLog();
    traceLog.traceBegin(START_HIDL_SERVICES);
    startHidlServices();
    traceLog.traceEnd();
}, START_HIDL_SERVICES);
```

然而，并行化受到 Watchdog（看门狗）的约束：如果某个线程持有锁的时间过长，Watchdog 将杀死 system_server。Watchdog 在引导服务中很早就启动了，以确保它能从尽可能早的时候检测到死锁。

### 4.8.5 最终移交

当所有服务都已启动且启动阶段完成后，system_server 进入其主 Looper（第 1097 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, lines 1096-1098
// Loop forever.
Looper.loop();
throw new RuntimeException("Main thread loop unexpectedly exited");
```

`Looper.loop()` 调用在正常操作下永远不会返回。主线程处理来自各种系统服务的消息，包括 ActivityManagerService 的处理程序消息、WindowManagerService 的显示更新等。如果主循环退出，RuntimeException 将导致 system_server 崩溃，进而触发 Zygote 重启，而 Zygote 的重启又会触发 init 重启 Zygote——整个 Java 框架重新启动。

---
## 4.9 启动时间测量与优化

理解启动性能对平台开发者至关重要。Android 提供了用于测量和优化启动时间的内置工具。

### 4.9.1 启动时间属性

Init 在系统属性中记录计时信息：

| 属性 | 描述 |
|---|---|
| `ro.boottime.init` | 第一阶段 init 启动时的时间戳 |
| `ro.boottime.init.first_stage` | 第一阶段 init 的持续时间 |
| `ro.boottime.init.selinux` | SELinux 设置的持续时间 |
| `ro.boottime.init.modules` | 内核模块加载的持续时间 |
| `ro.boottime.init.cold_boot_wait` | Init 等待 ueventd 的时间 |

这些值在 `RecordStageBoottimes()`（init.cpp 第 904-931 行）中设置：

```cpp
static void RecordStageBoottimes(const boot_clock::time_point& boot_start) {
    using namespace std::chrono_literals;
    auto first_stage_start = boot_start + 20ms; // approximate
    auto first_stage_duration =
        std::chrono::duration_cast<std::chrono::milliseconds>(
            boot_clock::now() - first_stage_start);
    SetProperty("ro.boottime.init.first_stage", first_stage_duration.count());

    auto selinux_duration =
        std::chrono::duration_cast<std::chrono::milliseconds>(
            boot_clock::now() - first_stage_start - first_stage_duration);
    SetProperty("ro.boottime.init.selinux", selinux_duration.count());

    auto modules_duration =
        std::chrono::duration_cast<std::chrono::milliseconds>(
            boot_clock::now() - first_stage_start - first_stage_duration -
            selinux_duration);
    SetProperty("ro.boottime.init.modules", modules_duration.count());
}
```

### 4.9.2 Bootchart（启动图表）

Android 支持 Bootchart，这是一种在启动过程中记录 CPU、磁盘 I/O 和进程活动的工具。在 Android 17 上，Bootchart 在两个地方启动。为了从第二阶段 init 的最开始捕获，`on early-init` 块会在 tmpfs 目录上启动它：

```rc
on early-init
    mkdir /dev/bootchart 0750 shell shell
    bootchart start
```

之后在 `/data` 挂载后从 `on post-fs-data` 重新启动，以便跟踪信息能够在重启后保留：

```rc
on post-fs-data && property:ro.boot.bootchart.enabled=""
    mkdir /data/bootchart 0755 shell system
    bootchart start
```

Android 17 还添加了早期 Bootchart 功能，该功能可以直接从内核命令行/bootconfig (`ro.boot.bootchart.enabled`) 启用，这样甚至可以在 `bootchart start` 命令运行之前就开始绘制图表；`on early-init && property:ro.boot.bootchart.enabled=""` (init.rc 第 113 行) 会在该功能关闭时删除该目录。

要捕获 Bootchart：

```bash
# 启用 Bootchart
adb shell 'setprop persist.bootchart.enabled 1'
# 重启设备
adb reboot
# 提取结果
adb root && adb shell 'tar -czf /data/bootchart.tgz -C /data/bootchart .'
adb pull /data/bootchart.tgz .
```

### 4.9.3 systrace/Perfetto 启动追踪

Android 的追踪基础架构（Perfetto）可以捕获启动追踪。system_server 在其整个初始化过程中使用 `TimingsTraceAndSlog` 来记录每个服务启动的精确时间：

```java
TimingsTraceAndSlog t = new TimingsTraceAndSlog("SystemServer",
        Trace.TRACE_TAG_SYSTEM_SERVER);
t.traceBegin("StartServices");
// ... 启动服务
t.traceEnd();
```

这些追踪可以用以下命令捕获：

```bash
# 通过 Perfetto 捕获启动追踪
perfetto -c - --txt -o /data/misc/perfetto-traces/boottrace.perfetto-trace <<EOF
buffers: {
    size_kb: 32768
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "task/task_newtask"
            ftrace_events: "task/task_rename"
        }
    }
}
duration_ms: 30000
EOF
```

### 4.9.4 启动监控器

对于可调试构建，init 支持一个启动超时监控器，如果启动未在指定时间内完成，它会触发内核恐慌（kernel panic）。Android 17 将其重构为一个线程，仅在 `ro.debuggable` 构建且设置了 `ro.boot.boottimeout` 时生成（init.cpp 第 1158-1163 行对其进行门控；`StartSecondStageBootMonitor()` 在第 1061 行）。监控器主体是 `SecondStageBootMonitor()`（第 1035-1059 行）：

```cpp
static void SecondStageBootMonitor(int timeout_sec) {
    if (IsRecoveryMode()) {
        return;
    }

    auto until = std::chrono::steady_clock::now() + std::chrono::seconds(timeout_sec);
    while (std::chrono::steady_clock::now() < until) {
        if (GetProperty("sys.boot_completed", "") == "1") {
            return;
        }
        std::this_thread::sleep_for(100ms);
    }
    trigger_kernel_panic("boot monitor timed out, rebooting");
}
```

请注意 Android 17 增加了 `IsRecoveryMode()` 的早期返回：在恢复模式启动期间，`sys.boot_completed` 永远不会被设置，因此监控器总会触发；现在它被跳过了。这个安全网在开发过程中非常宝贵：如果代码更改导致无限启动循环，设备最终会恐慌，并且（在启用了 `REBOOT_BOOTLOADER_ON_PANIC` 的设备上）重新启动到引导加载程序（bootloader），允许开发者刷入修复后的镜像。

### 4.9.5 常见启动优化技术

1. **并行内核模块加载**：在 bootconfig 中设置 `androidboot.load_modules_parallel`，以在第一阶段 init 期间启用并行模块加载。在 Android 17 上，它接受 `true` (NORMAL)、`performance` 或 `conservative` 来调整 `libmodprobe` 并行走查依赖图的积极程度。

2. **惰性 Zygote 预加载**：辅助（32 位）Zygote 使用 `--enable-lazy-preload` 将类预加载推迟到首次使用时。

3. **SystemServerInitThreadPool**：system_server 使用线程池并行化独立服务的初始化。

4. **挂载数据分区前的 APEX 激活**：在 Android 17 上，当设置了 `com.android.apex.flags.mount_before_data` 构建标志时，apexd 可以在挂载 `/data` 之前激活 APEX 包。为避免 apexd 在 `/dev/block/by-name/userdata` 符号链接上停滞，第一阶段 init 会预先初始化 `userdata` 块设备。钩子函数是 `system/core/init/first_stage_mount_android.cpp` 中的 `FirstStageMountAndroid::GetExtraBlockDevices()`（第 117-126 行）：

    ```cpp
    std::vector<BlockDeviceInfo> FirstStageMountAndroid::GetExtraBlockDevices() {
        std::vector<BlockDeviceInfo> devices;
        // Pre-initialize userdata block device for apexd
        BlockDeviceInfo userdata = {
            .partition_name = "userdata",
            .dev_path = "/dev/block/by-name/userdata",
            .flags = 0,
        };
        devices.push_back(userdata);
        return devices;
    }
    ```

   （早期版本是在 init 中预创建一组循环设备；那个 apexd 特定的循环设备预创建已被还原，而挂载数据分区前的路径现在依赖于上面的 userdata 设备钩子以及 `system/core/init/mount_namespace.cpp` 中的引导挂载命名空间。）

5. **Bootchart 分析**：使用 Bootchart 确定运行时间最长的启动步骤，并优化它们。

---
## 4.10 调试启动问题

### 4.10.1 获取启动日志

如果设备无法启动，可以使用以下方法获取启动日志：

**内核日志（dmesg）**：
```bash
adb shell dmesg
```
**上次启动日志（如果设备至少启动过一次）**：
```bash
adb shell cat /sys/fs/pstore/console-ramoops
```
**Init 日志**：
```bash
adb shell cat /dev/kmsg
```
**服务状态**：
```bash
adb shell getprop | grep init.svc
```
### 4.10.2 常见启动失败情况

**"Failed to mount required partitions early"**

这种情况发生在第一阶段 init 中，当 `DoFirstStageMount()` 失败时。常见原因：

- fstab 损坏
- dm-verity 失败（系统镜像损坏）
- 块设备缺失（存储驱动程序未加载）

**"SELinux: Could not load policy"**

SELinux 策略在 selinux_setup 阶段加载失败。常见原因：

- system/vendor 的 SELinux 策略版本不匹配
- precompiled_sepolicy 损坏
- 策略文件缺失

**"Zygote: Unable to determine ABI list"**

`ro.product.cpu.abilist` 属性未设置。这通常表明属性加载出现问题或缺少 `build.prop` 文件。

**服务循环崩溃**

如果带有 `critical` 标记的服务反复崩溃，init 会重启设备。请检查 logcat 中的崩溃痕迹，并使用 `adb shell getprop init.svc.<name>` 监控服务状态。

### 4.10.3 第一阶段控制台

要调试第一阶段 init 失败，可以启用控制台。在内核命令行或 bootconfig 中添加 `androidboot.first_stage_console=1`。这会在第一阶段挂载之前进入 shell，以便检查早期启动环境。

控制台支持位于 `first_stage_init.cpp`（第 437-476 行）：

```cpp
if (android::base::GetBoolProperty("ro.boot.first_stage_console", false)) {
    // Start a shell for debugging
    auto fd = open("/dev/console", O_RDWR);
    if (fd >= 0) {
        dup2(fd, 0);
        dup2(fd, 1);
        dup2(fd, 2);
        close(fd);
        LOG(INFO) << "Starting first stage console...";
        execl("/system/bin/sh", "/system/bin/sh", nullptr);
    }
}
```
### 4.10.4 使用 adb 调试 init.rc

检查哪些触发器已触发以及哪些服务正在运行：

```bash
# List all active properties
adb shell getprop

# Check service status
adb shell getprop init.svc.zygote

# Manually trigger an action
adb shell setprop ctl.start bootanim
```
## 4.11 深度解析：init 中的信号处理

由于 init 是 PID 1，它在信号处理上承担着独特的职责。如果 PID 1 退出，内核将触发 panic。因此，init 必须极其谨慎地处理信号。

### 4.11.1 SIGCHLD：子进程终止

当任何子进程终止时，init 会收到 SIGCHLD 信号。这正是 init 获知需要重启服务的来源。信号处理的设置代码位于 `InstallSignalFdHandler()`（init.cpp 第 782-808 行）：

```cpp
// system/core/init/init.cpp, lines 782-808
static void InstallSignalFdHandler(Epoll* epoll) {
    // Applying SA_NOCLDSTOP to a defaulted SIGCHLD handler prevents the
    // signalfd from receiving SIGCHLD when a child process stops or
    // continues (b/77867680#comment9).
    const struct sigaction act {
        .sa_flags = SA_NOCLDSTOP, .sa_handler = SIG_DFL
    };
    sigaction(SIGCHLD, &act, nullptr);

    // Register a handler to unblock signals in the child processes.
    const int result = pthread_atfork(nullptr, nullptr, &UnblockSignals);
    if (result != 0) {
        LOG(FATAL) << "Failed to register a fork handler: " << strerror(result);
    }

    Result<void> cs_result = RegisterSignalFd(epoll, SIGCHLD, Service::GetSigchldFd());
    if (!cs_result.ok()) {
        PLOG(FATAL) << cs_result.error();
    }

    if (!IsRebootCapable()) {
        Result<int> cs_result = CreateAndRegisterSignalFd(epoll, SIGTERM);
        if (!cs_result.ok()) {
            PLOG(FATAL) << cs_result.error();
        }
        sigterm_fd = cs_result.value();
    }
}
```

关键设计决策：

1. **SA_NOCLDSTOP**：仅当子进程终止时才收到 SIGCHLD，子进程停止/继续时不接收。这避免了进程被 SIGSTOP 调试时产生无谓的唤醒。

2. **pthread_atfork**：将 `UnblockSignals()` 注册为 fork 后的处理函数。这确保 init 通过 `fork()` 创建的子进程拥有正常的信号处理方式，而不会继承 init 阻塞的信号掩码。

3. **signalfd**：不使用传统的信号处理函数（本身存在竞态问题），init 采用 `signalfd` 将信号转换为文件描述符事件，从而可借助 `epoll()` 进行多路复用。这使得信号处理能无缝集成到 init 的事件循环中。

### 4.11.2 SIGTERM：容器关机

在容器环境中（init 不作为根 PID 命名空间运行），SIGTERM 被用来请求优雅关机。出自第 713-721 行：

```cpp
// system/core/init/init.cpp, lines 713-721
static void HandleSigtermSignal(const signalfd_siginfo& siginfo) {
    if (siginfo.ssi_pid != 0) {
        // Drop any userspace SIGTERM requests.
        LOG(DEBUG) << "Ignoring SIGTERM from pid " << siginfo.ssi_pid;
        return;
    }

    HandlePowerctlMessage("shutdown,container");
}
```

注意安全检查：仅当 SIGTERM 来自 PID 0（内核）时才会被处理。任何用户空间进程向 init 发送的 SIGTERM 都会被静默忽略。

### 4.11.3 子进程中的信号处理

当 init fork 出一个子进程（用于启动服务）时，子进程必须解阻塞 init 以前阻塞的信号。`UnblockSignals()` 函数（第 745-759 行）负责处理：

```cpp
// system/core/init/init.cpp, lines 745-759
static void UnblockSignals() {
    const struct sigaction act {
        .sa_handler = SIG_DFL
    };
    sigaction(SIGCHLD, &act, nullptr);

    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGCHLD);
    sigaddset(&mask, SIGTERM);

    if (sigprocmask(SIG_UNBLOCK, &mask, nullptr) == -1) {
        PLOG(FATAL) << "failed to unblock signals for PID " << getpid();
    }
}
```

这会恢复默认的 SIGCHLD 处理程序，并在子进程中解阻塞 SIGCHLD 和 SIGTERM。若缺少这一步，由 init 启动的服务将继承 init 的阻塞信号掩码，从而无法检测到它们自己的子进程是否退出。
## 4.12 深度剖析：关机序列（The Shutdown Sequence）

关机序列与开机序列相反，并且同样经过精心编排。

### 4.12.1 触发关机

关机通过设置 `sys.powerctl` 属性触发：

```bash
# Reboot the device
setprop sys.powerctl reboot

# Shutdown the device
setprop sys.powerctl shutdown

# Reboot to bootloader
setprop sys.powerctl reboot,bootloader

# Reboot to recovery
setprop sys.powerctl reboot,recovery
```

`init.cpp` 中的 `PropertyChanged()` 函数（第 372 行）会立即拦截 `sys.powerctl`，绕过正常的事件队列：

```cpp
// system/core/init/init.cpp, lines 365-373
void PropertyChanged(const std::string& name, const std::string& value) {
    if (name == "sys.powerctl") {
        trigger_shutdown(value);
    } else if (name == "sys.shutdown.requested") {
        HandleShutdownRequestedMessage(value);
    }
    // ...
}
```

### 4.12.2 关机状态机（Shutdown State Machine）

`ShutdownState` 类（`init.cpp` 第 241-268 行）管理关机过程：

```cpp
// system/core/init/init.cpp, lines 241-268
static class ShutdownState {
  public:
    void TriggerShutdown(const std::string& command) {
        auto lock = std::lock_guard{shutdown_command_lock_};
        shutdown_command_ = command;
        do_shutdown_ = true;
        WakeMainInitThread();
    }

    std::optional<std::string> CheckShutdown() {
        auto lock = std::lock_guard{shutdown_command_lock_};
        if (do_shutdown_ && !IsShuttingDown()) {
            do_shutdown_ = false;
            return shutdown_command_;
        }
        return {};
    }
  private:
    std::mutex shutdown_command_lock_;
    std::string shutdown_command_;
    bool do_shutdown_ = false;
} shutdown_state;
```

该设计是线程安全的：`TriggerShutdown()` 可以从属性服务（property service）线程调用，而 `CheckShutdown()` 从主 init 线程调用。锁确保关机命令可以安全地在线程之间传递。

### 4.12.3 关机处理顺序

触发关机时，init 会执行以下序列：

```mermaid
flowchart TD
    T["sys.powerctl set"]
    SC["TriggerShutdown()"]
    HPC["HandlePowerctlMessage()"]
    SS["Fire 'shutdown' trigger in init.rc"]
    SK["Send SIGTERM to all services<br/>(except critical ones)"]
    WT["Wait for services to exit<br/>(with timeout)"]
    KL["Send SIGKILL to remaining services"]
    UM["Unmount filesystems"]
    SY["sync() - flush buffers to disk"]
    RB["reboot() system call"]

    T --> SC --> HPC --> SS --> SK --> WT --> KL --> UM --> SY --> RB

    style T fill:#e74c3c,color:#fff
    style RB fill:#2d3436,color:#fff
```

标记为 `shutdown critical` 的服务最后停止，确保关键操作（如文件系统写入）在设备断电前能够完成。
## 4.13 高级主题

### 4.13.1 挂载命名空间（Mount Namespaces）

Init 支持挂载命名空间，以便为不同进程提供不同的文件系统视图。`SetupMountNamespaces()` 函数（从第 1198 行 `SecondStageMain()` 中调用）创建独立的挂载命名空间：

```cpp
// init.cpp Lines 1198-1212
static void SetupMountNamespaces() {
    // Set up bootstrap mount namespace
    if (unshare(CLONE_NEWNS) == -1) {
        PLOG(FATAL) << "Failed to unshare mount namespace";
    }
    // ... namespace configuration
    if (!SwitchToMountNamespace("/apex", &ns)) {
        LOG(FATAL) << "Failed to set up mount namespace";
    }
}
```

挂载命名空间用于：

- **APEX 管理**：APEX 在默认命名空间与引导命名空间中的挂载方式不同
- **Vendor 隔离**：Vendor 进程可能对 `/apex` 的视图与系统进程不同
- **linkerconfig**：不同进程基于其命名空间可能拥有不同的链接器配置

### 4.13.2 子上下文（Subcontext）

Init 支持“子上下文”执行，即某些 init 命令在具有不同 SELinux 上下文的独立进程中运行。这用于需要以 vendor 特定的 SELinux 权限运行的 vendor init 脚本。

来自 `main.cpp`（第 66-70 行）：

```cpp
if (auto result = subcontext->Launch(); !result) {
    LOG(FATAL) << "Could not launch subcontext for " << subcontext->path()
               << ": " << result.error();
}
```

子上下文进程通过套接字与 init 主进程通信，接收要执行的命令并返回结果。这种设计允许 vendor init 脚本运行需要 vendor SELinux 权限的命令，而无需将这些权限授予 init 本身。

### 4.13.3 APEX Init 脚本

APEX 可以包含自己的 init.rc 脚本。当 APEX 被激活时，init 解析其脚本并将其集成到 action 和 service 列表中。`CreateApexConfigParser()` 函数（init.cpp 第 320-345 行）创建专门用于 APEX 脚本的解析器：

```cpp
Parser CreateApexConfigParser() {
    Parser parser;
    parser.AddSectionParser("service", std::make_unique<ServiceParser>(...));
    parser.AddSectionParser("on", std::make_unique<ActionParser>(...));
    // ... APEX-specific restrictions
    return parser;
}
```

APEX init 脚本可以定义新的服务和操作，但仅限于其 SELinux 策略允许的操作。在 Android 17 上，解析器还会读取 `/apex/apex-info-list.xml`，并且对于每个子上下文，将接受其脚本的 APEX 集合缩小为分区与该子上下文匹配的那些 APEX。

### 4.13.4 控制消息：start/stop/restart

控制消息是系统服务在运行时启动和停止 init 管理的服务的机制。控制消息映射定义在 init.cpp（第 528-542 行）中：

```cpp
static const std::map<std::string, ControlMessageFunction>& GetControlMessageMap() {
    static const std::map<std::string, ControlMessageFunction> control_message_functions = {
        {"start",        &HandleControlMessage},
        {"stop",         &HandleControlMessage},
        {"restart",      &HandleControlMessage},
        {"interface_start",   &HandleControlMessage},
        {"interface_stop",    &HandleControlMessage},
        {"interface_restart", &HandleControlMessage},
        // ...
    };
    return control_message_functions;
}
```

除了标准的 start/stop/restart，控制消息还支持：

- `sigstop_on`/`sigstop_off`：启用/禁用在 fork 之后向服务发送 SIGSTOP，在服务运行任何代码之前附加调试器时很有用
- `oneshot_on`/`oneshot_off`：动态更改服务退出后是否重新启动
- `interface_start`/`interface_stop`/`interface_restart`：通过注册的接口名称而不是服务名称控制服务

APEX 控制消息（`apex_load`/`apex_unload`）单独处理，允许在运行时加载和卸载 APEX init 脚本。

### 4.13.5 基于 Epoll 的事件循环架构

Init 的主循环建立在 Linux 的 `epoll` 机制之上，提供了一个高效的事件多路复用机制。该架构值得详细分析，因为它是 init 全部操作的骨干。

epoll 实例在 `SecondStageMain()` 中创建：

```cpp
// init.cpp Line 1264
Epoll epoll;
if (auto result = epoll.Open(); !result.ok()) {
    LOG(FATAL) << result.error();
}
```

三种类型的文件描述符注册到 epoll：

1. **信号文件描述符**：SIGCHLD（子进程终止）和 SIGTERM（关机请求）通过 `signalfd()` 转换为文件描述符事件。这避免了传统信号处理程序固有的竞态条件。

2. **唤醒 eventfd**：一个非阻塞的 eventfd，用于在其他线程属性更改或控制消息到达时唤醒主循环。

3. **挂载事件处理器**：监视文件系统的挂载/卸载事件并相应地更新属性。

epoll 具有“优先回调”机制，确保子进程回收始终在任何其他事件处理之前发生：

```cpp
// init.cpp Lines 1280-1287
auto child_fd_handler = [&](const epoll_event&) -> Result<void> {
    ReapAnyOutstandingChildren();
    return {};
};
epoll.RegisterHandler(epoll_event_data{.events = EPOLLIN}, child_fd_handler);
epoll.SetFirstCallback(child_fd_handler);
```

这避免了一个竞态条件：某个服务监视另一个服务的退出（通过 `init.svc.*` 属性），并在 init 回收僵尸进程之前请求重启。

主循环的结构（第 1289-1331 行）遵循经典的事件驱动模式：

1. 检查是否有待处理的关机
2. 执行一个排队的 action（来自 init.rc 触发器）
3. 处理进程重启和超时
4. 根据待处理的工作计算休眠超时
5. 等待 epoll（带超时）
6. 处理控制消息

每次迭代执行一个 action 的设计（第 1305 行，`am.ExecuteOneCommand()`）是有意的：它防止任何一次性 burst 的操作导致信号处理或属性处理得不到及时响应。如果有更多 action 待处理，下一个 action 时间被设置为“现在”，这会导致 epoll 立即返回。

当没有待处理工作时，init 调用 `mallopt(M_PURGE_ALL, 0)`（第 1330 行）将内存释放回内核。这是一个微小但重要的优化：在稳态运行期间（启动之后），init 大部分时间空闲，释放其堆页可以减少系统的内存压力。

### 4.13.6 GSI（通用系统映像）检查

Init 在第二阶段的启动过程中检查设备是否运行 GSI（init.cpp 第 1215-1224 行）：

```cpp
if (access("/system/system", F_OK) == 0) {
    SetProperty("ro.gsid.image_running", "true");
    SetProperty("ro.boot.dynamic_system", "true");
    LOG(INFO) << "GSI detected";
}
```

这些属性允许 init.rc 脚本和系统服务在运行 GSI 时调整行为，GSI 通常用于 VTS（供应商测试套件）测试。

---
## 4.14 Android 17 启动与 Init 变更

Android 17 对启动路径的多个角落进行了重构。这些变更围绕四个主题展开：将 Android 特定的第一阶段挂载（first‑stage mount）逻辑从 Microdroid 虚拟机路径中分离出来的重构、新的 OTA 快照（snapshot）后端（UBLK）、作为 init 服务运行的桌面/x86 固件崩溃收集器，以及更细粒度的启动测量（boot instrumentation）。本节将逐一阐述。

### 4.14.1 第一阶段挂载重构与 data 分区前挂载（Mount‑Before‑Data）

早期版本只有一个 `FirstStageMount` 实现，它将 Android 特定的关注点（逻辑“super”分区、DSU（Dynamic System Updates）、Virtual A/B 的 snapuserd 守护进程、overlay、dm‑verity）与通用的挂载逻辑混在一起。Android 17 将这部分拆分成一个类层次结构（class hierarchy），这样轻量级的 Microdroid 虚拟机环境就不再需要携带那些仅 Android 使用的代码。

基类 `FirstStageMount` 位于 `system/core/init/first_stage_mount.h` 和 `first_stage_mount.cpp` 中。它包含与设备无关的步骤——读取 fstab、创建所需的块设备（block device）以及挂载分区——并暴露出子类可以填充的虚函数（virtual hook）：

标题：第一阶段挂载类层次结构

```mermaid
classDiagram
    class FirstStageMount {
        +FirstStageMount(Fstab fstab)
        +DoCreateDevices() bool
        +DoFirstStageMount() bool
        #GetRequiredDevices() Set~string~
        #CreateLogicalPartitions(DeviceHandler&) bool
        #CreateDevice(const std::string&, DevType, DeviceHandler&) bool
        #GetDmVerityDevices() Set~string~
        #DmVeritySetup() bool
        #EnableDmVerity() bool
        #InitDmDevice(std::string, std::string) bool
        #InitMappedDevice(std::string) bool
        #SetUpDmVerity(FstabEntry*) bool
        #SetUpPinVerity(FstabEntry* fstab_entry) bool
        #MountPartition(const FstabEntry&) bool
        #GetExtraBlockDevices() std::vector~std::unique_ptr~BlockDevices~~
    }
    class FirstStageMountAndroid {
        +FirstStageMountAndroid(Fstab fstab)
        #GetRequiredDevices() Set~string~
        #GetExtraBlockDevices() std::vector~std::unique_ptr~BlockDevices~~ override
        #CreateLogicalPartitions(DeviceHandler&) bool
        #DmVeritySetup() bool
        +MountPartitions() bool
    }
    FirstStageMount <|-- FirstStageMountAndroid
```

工厂方法 `FirstStageMount::Create()` 有两个在构建上互斥的定义。Android 构建链接 `system/core/init/first_stage_mount_android.cpp`（第 48 行）：它读取默认的 fstab，决定 `/data` 是否由 `userdata` 分区支持，过滤 fstab 以得到第一阶段所需的条目，并返回一个 `FirstStageMountAndroid` 实例。而 Microdroid 构建则链接 `system/core/init/first_stage_mount_microdroid.cpp`，其 `Create()` 返回一个基于 microdroid 专用 fstab 的普通基类 `FirstStageMount`。整体效果是，`first_stage_init.cpp` 仍然按照之前的顺序调用 `CreateFirstStageMount()` -> `DoCreateDevices()` -> `DoFirstStageMount()`，但那些繁重的、仅 Android 使用的逻辑现在被隔离在子类中，而不再编译进 Microdroid 虚拟机镜像。

这次重构使 **data 分区前挂载** 优化成为可能。当构建标志 `com.android.apex.flags.mount_before_data` 被设置时，apexd 可以在 `/data` 挂载之前激活 APEX 包，从而缩短关键启动路径的耗时。apexd 需要支持 `/data` 的块设备，因此 `FirstStageMountAndroid` 通过 `GetExtraBlockDevices()` 钩子（如第 4.9.5 节所示）预先初始化 `userdata` 设备，而不是让 apexd 等待 `/dev/block/by-name/userdata` 符号链接出现。该优化所涉及的引导（bootstrap）和默认挂载命名空间（mount namespace）在 `system/core/init/mount_namespace.cpp` 中设置（第 92 行和第 208 行的 `mount_before_data` 分支）。请注意，data 分区前挂载在 DSU/GSI（Generic System Image）上有意被禁用，因为这些场景的分区布局与常规启动不同。

第一阶段 init 还获得了一个休眠恢复（hibernation‑resume）钩子。`first_stage_init.cpp` 中的 `MaybeResumeFromHibernation()`（第 472 行，由 `FirstStageMain()` 调用）从 bootconfig 中读取 `androidboot.hibernation_resume_device`，若存在则将值写入 `/sys/power/resume`，从而允许内核恢复休眠镜像，而不是执行完整的冷启动。

### 4.14.2 UBLK：新的 OTA 快照后端

Virtual A/B OTA 在将更新应用到非活动分区时，会以写时复制（COW，Copy‑on‑Write）快照的形式保存变更，并在运行时由用户空间守护进程提供服务。历史上，该守护进程通过 `dm‑user` 块设备进行附着。Android 17 引入了 **UBLK**（用户空间块设备，Userspace BLock device）作为替代后端：COW 快照可以通过内核的 `ublk` 驱动来提供服务，而不是 `dm‑user`。

这一选择通过更新载荷（payload）进行传递。`system/update_engine/update_metadata.proto` 添加了一个 `disable_ublk` 字段（动态分区元数据中的字段 8）：

```protobuf
// Set to true to disable usage of ublk in update_engine even when the device
// supports it and the feature flag is enabled.
optional bool disable_ublk = 8;
```

因此，设备可以*配置*为支持基于 UBLK 的快照，但 OTA 载荷仍然可以通过 `disable_ublk` 强制走 dm‑user 路径。更新成功后，update_engine 会报告是否实际使用了 UBLK；清理动作读取 `report.ublk_used()` 并将其纳入 OTA 指标中（`system/update_engine/aosp/cleanup_previous_update_action.cc`，大约第 500 行）。在 init 侧，在 SELinux 设置过程中运行的 snapuserd 切换（如第 4.3.3 节所述）负责在策略加载后重新附着快照守护进程；UBLK 的工作改变的是这些快照设备在内核中的支持机制，而不是那五步切换流程本身。

### 4.14.3 ACPI BERT 收集器：桌面/x86 上的固件崩溃报告

Android 的桌面和 x86 形态运行在具有 UEFI/ACPI 固件的平台上。当这些固件在启动过程中检测到致命错误时，会按照 ACPI APEI 规范记录一个 **BERT**（启动错误记录表，Boot Error Record Table）。Android 17 添加了一个小型 init 服务 `bert_collector`，它在下一次启动时拾取这张表，并将其归档到 DropBox 中，从而作为崩溃报告留存下来。代码位于新的仓库 `system/acpi/bert_collector` 中（改编自 ChromiumOS 的崩溃报告器）。

该收集器是一个在启动后期启动的一次性守护进程，其声明在 `system/acpi/bert_collector/bert_collector.rc` 中：

```init
service bert_collector /system/bin/bert_collector
    class main
    user root
    group root
    oneshot
    disabled
    seclabel u:r:bert_collector:s0

on property:sys.boot_completed=1
    start bert_collector
```

由于 BERT 表仅在固件遇到严重错误时才会创建，因此在健康启动中该服务不做任何事情：它检查表是否存在，未找到，然后退出。其流程如下：

标题：BERT 收集器数据流

```mermaid
sequenceDiagram
    participant FW as 固件
    participant Kernel as 内核
    participant SysFS as /sys/firmware/acpi/tables
    participant Collector as bert_collector
    participant DropBox as DropBoxManager
    Note over FW: 在崩溃启动时记录 BERT 表
    FW->>Kernel: 在内存中提供 BERT 表
    Kernel->>SysFS: 导出 BERT 和 data/BERT
    Note over Collector: 属性触发启动
    Collector->>SysFS: 读取 BERT 表
    SysFS-->>Collector: 原始表字节
    Collector->>SysFS: 读取 data/BERT
    SysFS-->>Collector: 原始数据字节
    Collector->>Collector: 验证（BertCheckTable） & 编码为 Base64 报告
    Collector->>DropBox: dumpReport(tag="DesktopFirmwareCrash", report)
```

在 `system/acpi/bert_collector/bert_collector.cpp` 中的实现会读取内核在 `/sys/firmware/acpi/tables` 下导出的两个文件：固定大小的 `BERT` 表和可变长度的 `data/BERT` 区域（路径定义在 `system/acpi/bert_collector/bert_collector.h` 中）。它验证表（`BertCheckTable()` 确认 `BERT` 签名、预期的结构体长度以及合理的区域长度），组装一份文本报告，其头部包含 `ro.build.fingerprint`、`ro.product.device`、`ro.revision` 和 `/proc/version`，然后将原始表和数据进行 Base64 编码，放入报告正文。最后，`DumpReport()` 将报告以标签 `DesktopFirmwareCrash` 提交给 `DropBoxManager`：

```cpp
void DumpReport(const std::string& report) {
    android::sp<android::DropBoxManager> dropbox =
            android::defaultServiceManager()->getService(
                    android::String16("dropbox"));
    if (dropbox != nullptr) {
        dropbox->addText(android::String16("DesktopFirmwareCrash"), report);
    }
}
```

将记录存入 DropBox 意味着固件崩溃会通过与 tombstones 和 ANR 相同的管道被收集起来，因此可以通过错误报告和遥测（telemetry）进行呈现，而不会在下一次启动时丢失。该收集器仅适用于具有 ACPI 固件的平台；在不暴露 `/sys/firmware/acpi/tables/BERT` 的手机和其他设备上，它什么也不做。

### 4.14.4 启动测量：事件时间戳和功能标志

Android 17 在 `system/core/init/init.aconfig` 中引入了 init 功能标志（feature flags），属于 `com.android.init.flags` 包。有两个标志与启动相关：

| 标志 | 效果 |
|---|---|
| `enable_init_event_timestamp` | 记录每个 `on <event>` 触发的时间戳，以便启动时间分析工具可以将时间归因到特定的 init 阶段 |
| `ignore_bionic_signal_profiler_before_exec` | 在 init 子进程执行 `exec()` 之前，忽略 bionic 信号剖析器（signal profiler），避免在 fork/exec 窗口期间产生虚假的剖析信号 |

`enable_init_event_timestamp` 标志与第 4.9.2 节中的 bootchart 变更相配合：通过早期 bootchart（可以通过内核命令行 `ro.boot.bootchart.enabled` 启动）和每个事件的时间戳，Android 17 提供了对第二阶段 init 时间消耗更精细的拆分能力，并且无需 userdebug 构建即可启用单独的跟踪。

这些标志在构建时是只读的（`is_fixed_read_only: true`），因此对于给定的系统镜像它们是固定的，不会在运行时切换。

---
## 4.15 一张图看懂完整启动序列

下图总结了本章涵盖的整个启动序列，展示了所有主要组件之间的流程：

```mermaid
flowchart TD
    subgraph "Hardware / Firmware"
        PO["Power On"]
        BROM["Boot ROM"]
        BL["Bootloader (ABL/U-Boot)"]
        AVB["Android Verified Boot<br/>Verify vbmeta → boot → vendor_boot"]
    end

    subgraph "Linux Kernel"
        KI["Kernel Init"]
        DP["Driver Probing"]
        RM["Mount initramfs"]
        PI["Launch /init (PID 1)"]
    end

    subgraph "First Stage Init"
        FS["Mount tmpfs, proc, sysfs"]
        KM["Load Kernel Modules"]
        FSM["Mount /system, /vendor<br/>(with dm-verity)"]
        FRR["Free ramdisk"]
        SEL["exec → selinux_setup"]
    end

    subgraph "SELinux Setup"
        SLP["Load SELinux Policy<br/>(split or monolithic)"]
        ENF["Set Enforcement Mode"]
        RC["restorecon /system/bin/init"]
        EX2["exec → second_stage"]
    end

    subgraph "Second Stage Init"
        PI2["Property Init"]
        PS["Start Property Service"]
        EP["Create Epoll Loop"]
        LBS["Load Boot Scripts<br/>(init.rc + all directories)"]
        TQ["Queue Triggers:<br/>early-init → init → late-init"]
    end

    subgraph "Trigger Chain"
        EI["early-init"]
        IN["init"]
        LI["late-init"]
        EFS["early-fs → fs → post-fs"]
        LFS["late-fs"]
        PFD["post-fs-data<br/>(mount /data)"]
        ZS["zygote-start"]
    end

    subgraph "Zygote"
        AP["app_process64 --zygote"]
        ART["Start ART VM"]
        PRE["Preload ~15K classes<br/>+ resources + drivers"]
        FSS["Fork system_server"]
        SSL["Enter select loop<br/>(wait for fork requests)"]
    end

    subgraph "system_server"
        SM["SystemServer.main()"]
        BS["startBootstrapServices()<br/>AMS, PMS, WMS, DisplayManager"]
        CS["startCoreServices()<br/>Battery, Usage, WebView"]
        OS["startOtherServices()<br/>70+ framework services"]
        AS["startApexServices()<br/>WiFi, BT, Connectivity"]
        P100["PHASE 100: Default Display"]
        P500["PHASE 500: System Services Ready"]
        P600["PHASE 600: Apps Can Start"]
        P1K["PHASE 1000: Boot Completed"]
    end

    subgraph "Home Screen"
        BC["sys.boot_completed=1"]
        BA["Dismiss boot animation"]
        HL["Launch Home/Launcher"]
        UI["User Interaction"]
    end

    PO --> BROM --> BL --> AVB --> KI
    KI --> DP --> RM --> PI
    PI --> FS --> KM --> FSM --> FRR --> SEL
    SEL --> SLP --> ENF --> RC --> EX2
    EX2 --> PI2 --> PS --> EP --> LBS --> TQ
    TQ --> EI --> IN --> LI
    LI --> EFS --> LFS --> PFD --> ZS
    ZS --> AP --> ART --> PRE --> FSS
    FSS --> SSL
    FSS --> SM --> BS --> CS --> OS --> AS
    BS --> P100
    OS --> P500
    OS --> P600
    AS --> P1K
    P1K --> BC --> BA --> HL --> UI

    style PO fill:#2d3436,color:#fff
    style AVB fill:#6c5ce7,color:#fff
    style PI fill:#00b894,color:#fff
    style SEL fill:#fdcb6e,color:#333
    style EX2 fill:#fdcb6e,color:#333
    style ZS fill:#e17055,color:#fff
    style FSS fill:#d63031,color:#fff
    style P1K fill:#d63031,color:#fff
    style UI fill:#00b894,color:#fff
```

---
## 4.16 参考资料：架构、词汇表与延伸阅读

### 4.16.1 架构洞察

引导序列揭示了 Android 的数个基本设计原则：

**通过 exec 链实现关注点分离**：第一阶段 init、SELinux 设置和第二阶段 init 都是同一个二进制文件（`/system/bin/init`），但通过 `exec()` 作为独立进程映像执行。每个阶段都有明确的职责，并通过命令行参数和环境变量向下一阶段提供定义清晰的接口。

**事件驱动的单线程主循环**：Init 的主循环特意设计为单线程以保证确定性。属性、信号和定时器均通过 epoll 多路复用。唯一的多线程部分是属性服务线程，它通过 eventfd 与主循环通信。

**基于 fork 的进程创建**：Zygote 的 fork 模型是关键优化，使得 Android 的应用启动时间成为可能。通过在 Zygote 中一次性付出框架加载的成本，并通过写时复制跨所有应用共享，Android 避免了若每个应用独立加载框架将会出现的 2 到 5 秒启动延迟。

**引导阶段推进**：system_server 的分阶段引导允许服务进行分阶段初始化。一个服务可以在其构造函数中完成基本设置，然后等待 `PHASE_SYSTEM_SERVICES_READY` 后再访问其他服务，等待 `PHASE_BOOT_COMPLETED` 后再假定系统已完全就绪。这消除了服务尝试使用尚未启动的其他服务时可能出现的时序相关错误。

**属性触发器作为协调机制**：属性系统在引导期间充当轻量级的发布-订阅机制。服务通过设置属性（例如 `init.svc.zygote=running`）来宣告其状态，而 init.rc 触发器响应这些状态变化以编排引导序列。`wait_for_prop` 命令在需要严格顺序时提供同步等待。

**纵深防御**：引导序列实现了多层安全：

- AVB 确保仅运行已验证的代码
- dm-verity 提供运行时完整性检查
- SELinux 将每个进程限制在其安全域中
- 属性系统对所有配置变更实施强制访问控制（MAC）
- 服务以最小权限运行（用户/组/能力）

本章引用的源文件是 Android 引导流程的权威文档。当代码变更时，本文档也随之变更，这就是为什么阅读实际源代码总是比任何外部文档（包括本书）更可靠的原因。

### 4.16.2 术语表

| 术语 | 定义 |
|---|---|
| **ABL** | Android 引导加载程序（Android Bootloader）；Qualcomm 的基于 UEFI 的引导加载程序 |
| **APEX** | Android Pony EXpress；可更新的系统组件包 |
| **AVB** | Android 验证启动（Android Verified Boot）；信任链验证系统 |
| **BPF** | 伯克利包过滤器（Berkeley Packet Filter）；内核级包过滤 |
| **DTB** | 设备树 Blob（Device Tree Blob）；内核的硬件描述 |
| **dm-verity** | 设备映射器验证（Device-mapper verity）；运行时文件系统完整性验证 |
| **epoll** | Linux I/O 事件通知机制 |
| **fstab** | 文件系统表；描述挂载点及选项 |
| **GKI** | 通用内核映像（Generic Kernel Image）；标准化的 Android 内核 |
| **GSI** | 通用系统映像（Generic System Image）；用于测试的标准化系统分区 |
| **init.rc** | Init 配置语言文件 |
| **PID 1** | 第一个用户空间进程；在 Android 中为 init |
| **RPMB** | 重放保护内存块（Replay Protected Memory Block）；eMMC/UFS 上的安全存储 |
| **SELinux** | 安全增强型 Linux（Security-Enhanced Linux）；强制访问控制 |
| **SoC** | 片上系统（System on Chip）；集成了 CPU、GPU 等的集成电路 |
| **USAP** | 非特化应用进程（Unspecialized App Process）；预 fork 的 Zygote 子进程 |
| **VBMeta** | 验证启动元数据（Verified Boot Metadata）；已签名的分区验证数据 |
| **Zygote** | 预加载框架并 fork 出所有应用进程的进程 |
| **system_server** | 托管 100 多个系统服务的核心框架进程 |

### 4.16.3 延伸阅读

继续探索本章涵盖的主题：

- **第 22 章** 将介绍 Android 的进程管理，以及 ActivityManagerService 如何管理 Zygote 创建的应用进程的生命周期
- **第 9 章** 将考察 system_server 服务用来与应用程序通信的 Binder IPC 机制
- Android 源代码中的 `system/core/init/README.md` 包含有关 init.rc 语言的附加文档
- `external/avb/README.md` 文件提供了 AVB 协议和工具的详细文档

---
## 4.17 动手实践：添加自定义 Init 服务

既然我们已经理解了完整的启动序列，现在让我们完成一个实践练习：添加一个在启动期间启动的自定义原生守护进程（daemon）。

### 4.17.1 步骤 1：编写原生守护进程

创建一个简单的守护进程，每隔几秒向内核日志记录一条消息。

创建文件 `device/generic/car/mybootdaemon/mybootdaemon.cpp`：

```cpp
#include <android/log.h>
#include <unistd.h>

int main() {
    // 简单守护进程：定期向 logcat 写日志
    while (true) {
        __android_log_print(ANDROID_LOG_INFO, "MyBootDaemon",
                            "MyBootDaemon 正在运行...");
        sleep(5);
    }
    return 0;
}
```

### 4.17.2 步骤 2：创建构建文件

创建 `device/generic/car/mybootdaemon/Android.bp`：

```json
cc_binary {
    name: "mybootdaemon",
    srcs: ["mybootdaemon.cpp"],
    shared_libs: ["liblog"],
    init_rc: ["mybootdaemon.rc"],
    cflags: ["-Wall", "-Werror"],
    sdk_version: "current",
    vendor: true,
}
```

`init_rc` 字段告诉构建系统将我们的 init.rc 文件与二进制文件一同安装。构建系统会将其放置在 `/system/etc/init/mybootdaemon.rc`，该目录是 init 在 `LoadBootScripts()` 过程中解析的目录之一。

### 4.17.3 步骤 3：创建 init.rc 文件

创建 `device/generic/car/mybootdaemon/mybootdaemon.rc`：

```rc
service mybootdaemon /system/bin/mybootdaemon
    class late_start
    user system
    group system log
    disabled
    oneshot

on property:sys.boot_completed=1
    start mybootdaemon
```

我们来逐一分析每条指令：

- **`service mybootdaemon`**：声明服务名称
- **`/system/bin/mybootdaemon`**：可执行文件路径
- **`class late_start`**：属于 `late_start` 类，该类在 `zygote-start` 之后启动
- **`user system`**：以 `system` 用户（UID 1000）运行，而非 root
- **`group system log`**：用于系统访问和日志记录的补充组
- **`disabled`**：该服务不会随其类自动启动——必须显式触发启动
- **`oneshot`**：该服务只运行一次，退出后不会重启

`on property:sys.boot_completed=1` 触发器在系统完全启动后启动我们的守护进程。这是启动自定义守护进程的最安全时机，因为所有系统服务都已就绪。

### 4.17.4 步骤 4：添加 SELinux 策略

对于真实设备，你必须为守护进程创建 SELinux 策略。没有策略，SELinux 会拒绝所有操作，你的守护进程将无法正常工作。

创建 `device/generic/car/sepolicy/private/mybootdaemon.te`：

```te
type mybootdaemon, domain;
type mybootdaemon_exec, exec_type, file_type, vendor_file_type;

init_daemon_domain(mybootdaemon)

allow mybootdaemon kernel:system syslog_read;
allow mybootdaemon logd:unix_dgram_socket sendto;
```

并在 `device/generic/car/sepolicy/private/file_contexts` 中添加文件上下文：

```
/system/bin/mybootdaemon                          u:object_r:mybootdaemon_exec:s0
```

### 4.17.5 步骤 5：构建与测试

将模块添加到你的设备 makefile 中（例如 `device/generic/car/device.mk`）：

```makefile
PRODUCT_PACKAGES += mybootdaemon
```

构建系统镜像：

```bash
make systemimage -j$(nproc)
```

若要构建完整系统镜像：

```bash
make -j$(nproc)
```

### 4.17.6 步骤 6：验证

刷写镜像或启动模拟器后：

```bash
# 检查守护进程是否在运行
adb shell getprop init.svc.mybootdaemon
# 应输出 "running" 或 "stopped"（oneshot 服务）

# 查看日志输出
adb logcat -s MyBootDaemon
```

### 4.17.7 常见陷阱

**问题：服务因“权限拒绝”启动失败**

这几乎总是 SELinux 问题。检查审计日志：

```bash
adb shell dmesg | grep avc
# 或
adb logcat -b events | grep den
```

使用 `audit2allow` 生成必要的策略规则。

**问题：服务启动后立即退出**

检查 init 是否正在终止该服务。查找 `SVC_RESTARTING` 标志：

```bash
adb shell dumpsys init | grep mybootdaemon
```

如果显示 “restarting”，说明你的服务正在崩溃。检查 logcat 和 dmesg 获取崩溃信息。如果你的服务是 `oneshot` 且正常退出，状态将为 “stopped”——这是预期行为。

**问题：服务在依赖项就绪之前启动**

使用属性触发器来控制启动时机。例如，等待网络栈就绪：

```rc
on property:sys.boot_completed=1 && property:net.tcp.default_init_rwnd=1
    start mybootdaemon
```

**问题：服务运行在错误的 SELinux 上下文**

验证文件上下文：

```bash
adb shell ls -Z /system/bin/mybootdaemon
```

并验证进程上下文：

```bash
adb shell ps -Z | grep mybootdaemon
```

### 4.17.8 理解服务状态

Init 通过一组状态标志跟踪每个服务。理解这些状态对于调试服务启动问题至关重要：

| 状态 | 属性值 | 含义 |
|---|---|---|
| `stopped` | `init.svc.<name>=stopped` | 服务未运行 |
| `starting` | `init.svc.<name>=starting` | 服务正在启动中 |
| `running` | `init.svc.<name>=running` | 服务正在运行 |
| `stopping` | `init.svc.<name>=stopping` | 服务正在停止中 |
| `restarting` | `init.svc.<name>=restarting` | 服务将在延迟后重启 |

状态机：

```mermaid
stateDiagram-v2
    [*] --> stopped
    stopped --> starting : Start()
    starting --> running : fork() + execve()
    starting --> stopped : fork() 失败
    running --> stopping : Stop()
    stopping --> stopped : SIGKILL + 清理
    running --> restarting : 进程退出 (非 oneshot)
    restarting --> stopped : 超时 / 手动停止
    restarting --> starting : 重启延迟已过
    stopped --> [*]
```

重启延迟（默认：5 秒）可防止崩溃的服务在紧凑循环中重启而耗尽所有 CPU。该延迟可通过 `restart_period` 选项对每个服务进行自定义。

`HandleProcessActions()` 函数（init.cpp 第 390-418 行）驱动重启逻辑：

```cpp
static std::optional<std::chrono::milliseconds> HandleProcessActions() {
    std::optional<std::chrono::milliseconds> next_process_action_time;
    for (const auto& s : ServiceList::GetInstance()) {
        if ((s->flags() & SVC_RUNNING) && s->timeout_period()) {
            auto now = boot_clock::now();
            if (now > s->time_started() + *s->timeout_period()) {
                // 服务超时，杀死它
                kill(s->pid(), SIGKILL);
            }
        }

        if (!(s->flags() & SVC_RESTARTING)) continue;

        auto restart_time = s->time_started() + s->restart_period();
        if (boot_clock::now() > restart_time) {
            // 重启延迟已过，启动服务
            if (auto result = s->Start(); result) {
                // 启动成功，清除重启标志
                s->ClearFlag(SVC_RESTARTING);
            }
        } else {
            // 需要等待更长时间
            if (!next_process_action_time ||
                restart_time < *next_process_action_time) {
                next_process_action_time = restart_time;
            }
        }
    }
    return next_process_action_time;
}
```

此函数遍历所有服务，检查两个条件：

1. **超时**：如果运行中的服务设置了 `timeout_period` 且已超时，则终止该服务
2. **重启**：如果服务处于 `SVC_RESTARTING` 状态且重启延迟已过，则重启该服务

该函数返回下一次需要运行的时间，用于在主循环中设置 epoll 超时。

### 4.17.9 进阶：创建持久守护进程

要创建在崩溃时由 init 自动重启的守护进程，修改 rc 文件：

```rc
service mybootdaemon /system/bin/mybootdaemon
    class late_start
    user system
    group system log
    # 删除 'oneshot' 使 init 在进程退出时自动重启
    # 使用 'enable' 而非 'start'，以便服务随其类启动

on property:sys.boot_completed=1
    enable mybootdaemon
```

去掉 `oneshot` 指令后，如果服务退出，init 会自动重启它。使用 `enable` 命令替代 `start`，可以让服务随其类一同启动。

对于关键服务，如果它们崩溃次数太多则触发设备重启：

```rc
service mybootdaemon /system/bin/mybootdaemon
    class core
    critical
    user system
    group system log
    # 如果 4 分钟内崩溃超过 4 次，init 将重启设备
```

`critical` 指令告诉 init，如果该服务在四分钟内崩溃超过四次，就重启设备。这与 Zygote 本身所使用的机制相同。

---
## 摘要

本章追溯了从开机到主屏幕的完整 Android 引导（boot）序列：

1. **引导加载程序（Bootloader）** 使用 AVB（Android Verified Boot，`external/avb/libavb/`）加载并校验内核
2. **Linux 内核（Linux kernel）** 以 PID 1 启动 `/init`
3. **第一阶段初始化（first-stage init）**（`system/core/init/first_stage_init.cpp`）挂载分区并加载内核模块
4. **SELinux 设置**（`system/core/init/selinux.cpp`）加载安全策略并转移到正确的安全域
5. **第二阶段初始化（second-stage init）**（`system/core/init/init.cpp`）解析 `init.rc` 文件，启动属性服务（property service），并启动所有原生守护进程（native daemons）
6. **Zygote**（`frameworks/base/cmds/app_process/app_main.cpp` 和 `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`）预加载 Android 框架并派生 `system_server`
7. **system_server**（`frameworks/base/services/java/com/android/server/SystemServer.java`）分四个阶段启动 100 多个系统服务，历经引导阶段里程碑，直至 `PHASE_BOOT_COMPLETED`

关键架构见解：

- **两阶段初始化（two-stage init）** 解决了 SELinux 的“鸡与蛋”难题：第一阶段在策略加载前运行，第二阶段在完全强制执行下运行
- **init.rc 触发链**（`early-init` -> `init` -> `late-init` -> `early-fs` -> `fs` -> `post-fs` -> `post-fs-data` -> `zygote-start` -> `boot`）为整个引导序列强制执行依赖顺序
- **Zygote 的 fork 模型** 通过预加载框架代码的写时复制（copy-on-write）内存共享实现快速应用启动
- **system_server 中的引导阶段推进** 允许服务根据其他服务的可用性进行分阶段初始化
- **属性系统（property system）** 同时充当配置存储和 IPC 机制，属性触发器驱动着大部分引导编排

### 关键源文件参考

下表全面列出了本章讨论的每个源文件：

| 文件路径 | 用途 | 章节 |
|---|---|---|
| `system/core/init/first_stage_main.cpp` | 第一阶段 init 入口点 | 4.3.1 |
| `system/core/init/first_stage_init.cpp` | 第一阶段 init 实现 | 4.3.2 |
| `system/core/init/main.cpp` | Init 调度（所有模式） | 4.3.1 |
| `system/core/init/init.cpp` | 第二阶段 init + 主循环 | 4.3.5 |
| `system/core/init/selinux.cpp` | SELinux 策略加载 | 4.3.3 |
| `system/core/init/property_service.cpp` | 属性服务实现 | 4.3.6, 4.7 |
| `system/core/rootdir/init.rc` | 主 init.rc 配置 | 4.3.7 |
| `system/core/rootdir/init.zygote64.rc` | 64 位 Zygote 服务定义 | 4.3.7 |
| `system/core/rootdir/init.zygote64_32.rc` | 双 Zygote（64 + 32）定义 | 4.3.7 |
| `frameworks/base/cmds/app_process/app_main.cpp` | Zygote 原生入口点 | 4.4.1 |
| `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` | Zygote Java 入口点 | 4.4.2-4.4.5 |
| `frameworks/base/services/java/com/android/server/SystemServer.java` | system_server 入口点 | 4.5 |
| `external/avb/libavb/avb_vbmeta_image.h` | VBMeta 镜像格式 | 4.2.3 |
| `external/avb/libavb/avb_slot_verify.h` | Slot 验证 API | 4.2.3 |
| `external/avb/libavb/avb_hashtree_descriptor.h` | dm-verity 哈希树格式 | 4.2.3 |