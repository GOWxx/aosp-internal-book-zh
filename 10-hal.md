# 第10章：HAL——硬件抽象层（Hardware Abstraction Layer）
## 10.1 HAL 架构概述

### 10.1.1 HAL 为何存在：许可证分歧

硬件抽象层（Hardware Abstraction Layer, HAL）之所以存在，是因为 Android 核心存在一个根本性的法律冲突。Linux 内核采用 GPL v2 许可证，要求任何衍生作品也必须按照 GPL 分发。但 Android 的用户空间框架采用 Apache 2.0 许可证，允许专有衍生作品——正是这一机制让设备制造商无需开放源代码就能实现产品差异化。

硬件供应商面临两难境地。他们的设备驱动程序必须在内核空间运行，因而受 GPL 约束（至少链接到内核头文件的代码部分如此）。但他们的专有算法——相机 ISP 调校、DSP 固件接口、GPU 着色器编译器、调制解调器协议——代表着上亿美元的研发投入，他们不愿将其开源。

HAL 正是解决这一法律与架构问题的方案。它在 Apache 许可的 Android 框架与供应商专有代码之间定义了一道稳定的接口。供应商以共享库（或独立进程）的形式实现 HAL 接口，并可以以闭源二进制的方式分发。框架通过明确定义的契约与 HAL 通信，绝不会直接链接到 GPL 内核代码。

这不仅仅是策略选择——它在构建系统中被强制执行。从 Android 8.0（Project Treble）开始，供应商原生开发套件（Vendor Native Development Kit, VNDK）和链接器命名空间隔离（linker namespace isolation）确保框架代码不能加载供应商库，反之亦然，除非通过获批的 HAL 接口。

### 10.1.2 四层堆栈

下图展示了一个硬件请求如何从应用向下经过 Android 堆栈传递到硬件：

```mermaid
graph TD
    A["Application<br/>(Java/Kotlin)"] --> B["Android Framework<br/>(system_server, Java APIs)"]
    B --> C["HAL Interface<br/>(AIDL / HIDL / libhardware)"]
    C --> D["HAL Implementation<br/>(Vendor binary, Apache 2.0 compatible)"]
    D --> E["Kernel Driver<br/>(GPL v2)"]
    E --> F["Hardware<br/>(SoC, sensors, display, etc.)"]

    style A fill:#e1f5fe
    style B fill:#e8f5e9
    style C fill:#fff3e0
    style D fill:#fce4ec
    style E fill:#f3e5f5
    style F fill:#efebe9
```

每一层都承担着明确的职责：

| 层 | 许可证 | 职责 |
|-------|---------|----------------|
| 应用 | 各不相同 | 面向用户的功能 |
| 框架 | Apache 2.0 | 系统服务，Java/Kotlin API |
| HAL 接口 | Apache 2.0 | 框架与供应商之间的稳定契约 |
| HAL 实现 | 允许专有 | 供应商特定的硬件交互逻辑 |
| 内核驱动 | GPL v2 | 直接访问硬件寄存器，中断处理 |

HAL 接口层是关键的接缝。其上的所有内容由 Google 通过系统分区 OTA 更新进行升级。其下的所有内容由设备供应商通过供应商分区更新进行升级。两侧可以独立更新——这正是 Project Treble 的核心承诺。

### 10.1.3 三代 HAL 架构

Android 先后经历三种不同的 HAL 架构：

```mermaid
timeline
    title HAL Architecture Evolution
    2008 : Legacy HAL libhardware
         : dlopen-based shared libraries
         : In-process, same address space
    2017 : HIDL Android 8.0 Oreo
         : HwBinder IPC or passthrough
         : Versioned interfaces
         : hwservicemanager
    2020 : AIDL HAL Android 11+
         : Standard Binder IPC
         : Unified with framework AIDL
         : servicemanager
```

| 代际 | 引入时间 | 传输方式 | 版本管理 | 当前状态 |
|-----------|-----------|-----------|-----------|---------------|
| 传统 HAL | Android 1.0 (2008) | `dlopen()` 进程内 | 模块 API 版本字段 | 已弃用，仍存在 |
| HIDL | Android 8.0 (2017) | HwBinder 或直通 | 包@主版本.次版本 | 自 Android 13 起弃用 |
| AIDL HAL | Android 11 (2020) | Binder | 包版本整数 | **现行标准** |

每一代都解决了前一代的局限。传统 HAL 虽然简单，但没有 IPC 隔离和版本管理。HIDL 增加了这两者，却引入了一套单独的 IDL 语言和工具链。AIDL HAL 则将 HAL 接口语言与 Android 框架中广泛使用的现有 AIDL 统一起来，消除了重复。

### 10.1.4 HAL 演进时间线

```mermaid
gantt
    title HAL Generation Lifetimes
    dateFormat  YYYY
    axisFormat  %Y

    section Legacy HAL
    Active development   :active, 2008, 2017
    Maintenance only     :done, 2017, 2025

    section HIDL
    Active development   :active, 2017, 2021
    Maintenance only     :done, 2021, 2025
    Deprecated           :crit, 2023, 2026

    section AIDL HAL
    Initial support      :active, 2020, 2022
    Preferred standard   :active, 2022, 2026
```

### 10.1.5 设计原则

三代 HAL 架构共享若干设计原则：

1. **接口稳定性。** 一旦发布，HAL 接口不得发生向后不兼容的变更。旧客户端必须能与新实现协同工作，旧实现也必须能与新客户端协同工作。

2. **供应商隔离。** 框架不得依赖供应商的实现细节。供应商不得依赖框架内部。HAL 是唯一的通信通道。

3. **可发现性。** 系统必须能够枚举出可用的 HAL 有哪些、它们实现了哪些版本以及它们运行在何处。这对 OTA 更新期间的兼容性检查至关重要。

4. **可测试性。** HAL 接口必须能够通过 VTS（供应商测试套件，Vendor Test Suite）进行测试，即使无法访问真实硬件，也可通过模拟或默认实现完成。

### 10.1.5.1 Project Treble 与 HAL

Project Treble 于 Android 8.0（2017 年）引入，正式将 HAL 确立为可独立更新的系统分区与供应商分区之间的边界。在 Treble 出现之前，更新 Android 在每个环节都需要供应商配合——系统和供应商代码相互交织，没有清晰的隔离。

Treble 架构强制实施严格的分层模型：

```mermaid
graph TD
    subgraph "System Partition (Google/OEM)"
        SYS["Android Framework"]
        VNDK["VNDK Libraries<br/>(Shared between system/vendor)"]
    end

    subgraph "HAL Boundary"
        HAL_IF["HAL Interface<br/>(AIDL/HIDL contract)"]
    end

    subgraph "Vendor Partition (SoC vendor)"
        VENDOR["Vendor HAL Implementations"]
        BSP["Board Support Package"]
    end

    subgraph "Kernel"
        KERN["Linux Kernel + Vendor Modules"]
    end

    SYS --> HAL_IF
    VNDK --> HAL_IF
    HAL_IF --> VENDOR
    VENDOR --> KERN
    BSP --> KERN

    style HAL_IF fill:#fff3e0,stroke:#e65100,stroke-width:3px
    style SYS fill:#e1f5fe
    style VENDOR fill:#fce4ec
```

关键的强制机制包括：

1. **链接器命名空间隔离。** 动态链接器强制要求系统库不能加载供应商库，反之亦然，除非通过明确允许的接口（VNDK 库和 HAL 接口）。

2. **VNDK（供应商原生开发套件）。** 一组经过筛选的系统库，供应商代码被允许链接到这些库。这些库拥有稳定的 ABI。

3. **VINTF。** 正式的声明系统（见第 10.5 节），记录每一方提供和要求的 HAL。

4. **SELinux。** 强制访问控制，防止未经授权的跨分区通信。

这些机制共同确保系统分区 OTA 更新不会破坏供应商 HAL，供应商分区更新也不会破坏框架——只要双方都遵守 VINTF 中定义的 HAL 契约。

### 10.1.5.2 分区布局

在符合 Treble 标准的设备上，存储按如下方式分区：

| 分区 | 包含内容 | 更新方 |
|-----------|----------|-----------|
| `/system` | Android 框架、系统应用、VNDK | Google（系统 OTA） |
| `/system_ext` | OEM 框架扩展 | OEM（OTA） |
| `/vendor` | 供应商 HAL 实现、固件 | SoC 供应商（供应商 OTA） |
| `/odm` | ODM 特定定制 | 设备制造商 |
| `/product` | 产品特定应用和叠加层 | 产品团队 |
| `/apex/*` | 可独立更新的模块 | Google Play / OTA |

HAL 接口位于 `/system`（框架侧）和 `/vendor`（供应商侧）之间的边界。当框架 OTA 到达时：

1. 将新的 `/system` 镜像与现有的 `/vendor` 清单进行验证。
2. 如果 VINTF 兼容性检查通过，更新继续。
3. 新框架自动与现有的供应商 HAL 协同工作。

这正是 HAL 存在的根本原因：它是实现独立分区更新的契约。

### 10.1.6 HAL 在磁盘上的位置

在运行中的 Android 设备上，HAL 相关文件分散在多个分区中：

```
/system/lib64/hw/           # Framework-side legacy HAL modules
/vendor/lib64/hw/           # Vendor legacy HAL modules
/odm/lib64/hw/              # ODM-specific legacy HAL modules

/vendor/bin/hw/              # Vendor HAL service binaries (HIDL/AIDL)
/vendor/etc/vintf/           # Vendor VINTF manifests
/system/etc/vintf/           # Framework VINTF manifests

/apex/com.android.hardware.*/ # HALs packaged in APEX modules
```

在 AOSP 源代码树中，关键目录如下：

```
hardware/libhardware/        # Legacy HAL framework and reference modules
hardware/interfaces/         # HIDL and AIDL HAL interface definitions
system/libhidl/             # HIDL runtime libraries and transport
system/libvintf/            # VINTF compatibility checking library
frameworks/native/cmds/servicemanager/  # AIDL service manager
system/hwservicemanager/    # HIDL service manager
```

---
## 10.2 传统 HAL（libhardware）

传统 HAL，实现在 `hardware/libhardware/` 中，是 Android 最初的硬件抽象机制。这是一种基于 C 语言的简单 `dlopen()` 方案：框架在运行时加载一个共享库（shared library），查找一个众所周知的符号，并将其转换为已知的结构体类型。尽管年代久远，理解传统 HAL 仍然至关重要，因为其设计模式影响了后续所有 HAL 的设计，而且一些传统模块至今仍运行在出货设备上。

### 10.2.1 核心数据结构：hw_module_t 和 hw_device_t

整个传统 HAL 架构围绕着定义在 `hardware/libhardware/include/hardware/hardware.h` 中的两个 C 结构体展开。

**hw_module_t** 代表一个已加载的 HAL 模块（一个 `.so` 文件）：

```c
typedef struct hw_module_t {
    uint32_t tag;                // 必须为 HARDWARE_MODULE_TAG
    uint16_t module_api_version; // 模块接口版本（major.minor）
    uint16_t hal_api_version;    // HAL 接口版本
    const char *id;              // 模块标识符，如 "gralloc"
    const char *name;            // 人类可读的名称
    const char *author;
    struct hw_module_methods_t *methods; // 指向 open 函数的指针
    void *dso;                   // 加载后由 dlopen 返回的句柄
    uint32_t reserved[32-7];     // 填充至 128 字节
} hw_module_t;
```

`tag` 字段必须设置为魔术常量 `HARDWARE_MODULE_TAG`，定义为 `MAKE_TAG_CONSTANT('H', 'W', 'M', 'T')`。这是一个四字节标签，编码为 `0x48574D54`——用于检查 `dlsym()` 解析出来的指针是否确实指向一个有效的 HAL 模块结构体。

`module_api_version` 使用主版本.次版本模式，并打包到 16 位中：

```c
#define HARDWARE_MAKE_API_VERSION(maj, min) ((((maj) & 0xff) << 8) | ((min) & 0xff))
```

其中 `HARDWARE_MAKE_API_VERSION` 将主版本号打包在高字节，次版本号打包在低字节。版本 1.0 为 `0x0100`，版本 2.3 为 `0x0203`。

`methods` 指针指向模块的 "open" 函数：

```c
typedef struct hw_module_methods_t {
    int (*open)(const struct hw_module_t *module, const char *id,
                struct hw_device_t **device);
} hw_module_methods_t;
```

而 **hw_device_t** 代表一个已打开的设备实例：

```c
typedef struct hw_device_t {
    uint32_t tag;                // 必须为 HARDWARE_DEVICE_TAG
    uint32_t version;            // 设备接口版本
    struct hw_module_t *module;  // 指向所属模块，用于上下文
    uint32_t reserved[12];       // 预留扩展空间
    int (*close)(struct hw_device_t *device);
} hw_device_t;
```

其模式是一种 C 语言风格的多态：每一种具体的 HAL（gralloc、camera、audio 等）都会定义自己的结构体，该结构体以 `hw_module_t` 或 `hw_device_t` 开头，并在其后追加领域特定的字段和函数指针。框架会将泛型指针强制转换为具体的类型。

```mermaid
classDiagram
    class hw_module_t {
        +uint32_t tag
        +char* id
        +hw_module_methods_t* methods
        +open()
    }
    class gralloc_module_t {
        +hw_module_t common
        +registerBuffer()
        +lock()
        +unlock()
    }
    class hw_device_t {
        +uint32_t tag
        +close()
    }
    class alloc_device_t {
        +hw_device_t common
        +alloc()
        +free()
    }

    hw_module_t <|-- gralloc_module_t : extends
    hw_device_t <|-- alloc_device_t : extends
    gralloc_module_t --> alloc_device_t : open() creates
```

### 10.2.2 模块魔术符号：HAL_MODULE_INFO_SYM

每个传统 HAL 共享库都必须导出一个名为 `HMI`（“Hardware Module Info”的缩写）的符号：

```c
#define HAL_MODULE_INFO_SYM         HMI
#define HAL_MODULE_INFO_SYM_AS_STR  "HMI"
```

当框架加载一个 HAL `.so` 时，它会调用 `dlsym(handle, "HMI")` 来查找该模块的 `hw_module_t` 结构体。该结构体是 `.so` 中的一个全局变量，在编译时初始化，包含模块的所有元数据和函数指针。

以下是 gralloc 模块中的一个真实示例：

```c
// hardware/libhardware/modules/gralloc/gralloc.cpp

static struct hw_module_methods_t gralloc_module_methods = {
    .open = gralloc_device_open
};

struct private_module_t HAL_MODULE_INFO_SYM = {
    .base = {
        .common = {
            .tag = HARDWARE_MODULE_TAG,
            .module_api_version = GRALLOC_MODULE_API_VERSION_0_1,
            .hal_api_version = HARDWARE_HAL_API_VERSION,
            .id = GRALLOC_HARDWARE_MODULE_ID,
            .name = "Graphics Memory Allocator Module",
            .author = "The Android Open Source Project",
            .methods = &gralloc_module_methods,
            .dso = NULL,
            .reserved = {0},
        },
        .registerBuffer = gralloc_register_buffer,
        .unregisterBuffer = gralloc_unregister_buffer,
        .lock = gralloc_lock,
        .unlock = gralloc_unlock,
        .perform = gralloc_perform,
    },
    .framebuffer = NULL,
    .flags = 0,
    .numBuffers = 0,
    .bufferMask = 0,
    .lock = PTHREAD_MUTEX_INITIALIZER,
    .currentBuffer = NULL,
};
```

请注意其嵌套初始化：`private_module_t` 包含一个 `gralloc_module_t`（作为 `.base`），而 `gralloc_module_t` 又包含一个 `hw_module_t`（作为 `.common`）。这就是 C 语言风格的继承链。

### 10.2.3 模块发现：变体搜索顺序

框架并不会硬编码 HAL `.so` 的路径，而是根据硬件类型和设备变体（device variant）编码文件名来搜索对应的模块。搜索逻辑实现在 `hw_module_exists()` 和 `hw_get_module_by_class()` 中。

文件名格式为：

```c
<module_id>.<variant>.so
```

例如，对于 Pixel 设备（`ro.hardware=oriole`），`gralloc` 模块的文件名会是：

```text
gralloc.oriole.so
```

变体的确定依据系统属性，按以下顺序进行检查：

```c
ro.hardware            // 如 "oriole"，来自内核命令行 / proc
ro.product.board       // 来自构建配置
ro.board.platform      // SoC 平台名称，如 "gs101"
ro.arch                // 架构，如 "arm64"
```

搜索路径为：

```c
/vendor/lib64/hw/      // 64 位设备上的供应商 HAL
/system/lib64/hw/      // 系统 HAL
```

其中 `HAL_LIBRARY_SUBDIR` 在 64 位设备上为 `lib64/hw`。

来自 `hw_get_module_by_class()` 的完整搜索算法如下：

```mermaid
flowchart TD
    Start([hw_get_module_by_class]) --> CheckProp{ro.hardware.<class> 是否设置?}
    CheckProp -- 是 --> LoadProp[尝试 dlopen <class>.<prop_value>.so]
    LoadProp --> PropSuccess{加载成功?}
    PropSuccess -- 是 --> Return([返回模块])
    PropSuccess -- 否 --> PropStatus{状态是否为 0?}
    PropStatus -- 是 --> LoopStart
    CheckProp -- 否 --> LoopStart[遍历变体 ro.hardware, ro.product.board, etc.]
    LoopStart --> LoopCheck{还有更多变体?}
    LoopCheck -- 是 --> BuildPath[构建 <class>.<variant>.so 路径]
    BuildPath --> TryDlopen[尝试 dlopen]
    TryDlopen --> DlopenSuccess{成功?}
    DlopenSuccess -- 是 --> Return
    DlopenSuccess -- 否 --> LoopCheck
    LoopCheck -- 否 --> Fallback[尝试 <class>.default.so]
    Fallback --> FallbackSuccess{成功?}
    FallbackSuccess -- 是 --> Return
    FallbackSuccess -- 否 --> Error([返回 -EINVAL])
```

属性特定的检查（`hardware.c` 第 245-250 行）允许设备完全覆盖搜索逻辑：

```c
char prop[PATH_MAX];
snprintf(prop, sizeof(prop), "ro.hardware.%s", class);
if (property_get(prop, value, NULL) > 0) {
    if (hw_module_exists(value)) {
        return hw_get_module(name, path, value);
    }
}
```

例如，设置 `ro.hardware.gralloc=myvendor` 将使系统首先查找 `gralloc.myvendor.so`，而忽略设备板名称。

如果未找到任何特定变体的模块，系统会回退到 `default` 变体（第 263 行）：

```c
return -EINVAL; // 如果未找到默认模块，返回错误
```

### 10.2.4 模块加载：dlopen 和符号解析

`hardware/libhardware/hardware.c` 中的 `load()` 函数（第 79-153 行）负责实际加载 HAL 共享库。其流程十分谨慎：

```c
static int load(const char *id, const char *path, struct hw_module_t **pHmi)
{
    int status = -EINVAL;
    void *handle = NULL;

    handle = dlopen(path, RTLD_NOW);
    if (handle == NULL) {
        char const *err_str = dlerror();
        ALOGE("load: module=%s\n%s", path, err_str ? err_str : "unknown");
        status = -EINVAL;
        goto done;
    }

    const char *sym = HAL_MODULE_INFO_SYM_AS_STR;
    struct hw_module_t *hmi = (struct hw_module_t *)dlsym(handle, sym);
    if (hmi == NULL) {
        ALOGE("load: couldn't find symbol %s", sym);
        status = -EINVAL;
        goto done;
    }

    if (hmi->tag != HARDWARE_MODULE_TAG) {
        ALOGE("load: tag mismatch (0x%08x)", hmi->tag);
        status = -EINVAL;
        goto done;
    }

    hmi->dso = handle;
    *pHmi = hmi;
    status = 0;

done:
    if (status != 0) {
        if (handle != NULL) {
            dlclose(handle);
        }
    }
    return status;
}
```

其中有几个重要细节：

**VNDK 命名空间隔离。** 在 Android 8.0 及以上版本中，供应商库会通过 `android_load_sphal_library()` 而非普通的 `dlopen()` 加载到 SP-HAL（Same-Process HAL，同进程 HAL）链接器命名空间中。这由 `__ANDROID_VNDK__` 和 `__ANDROID_APEX__` 预处理宏控制（第 86 行）。SP-HAL 命名空间限制了供应商 `.so` 可以链接哪些系统库，从而防止对不稳定框架内部实现产生隐式的 ABI 依赖。

**RTLD_NOW 标志。** 库加载时使用 `RTLD_NOW` 标志，立即解析所有符号而非延迟解析。这确保了任何缺失的符号依赖在加载时就会被捕获，而不是在执行过程中的某个不可预测的时刻才暴露出来。

**APEX 感知。** 当运行在 VAPEX（Vendor APEX，供应商 APEX）内部时，搜索将被限制在 APEX 自身的库目录内（第 181-193 行）：

```c
// If we're inside a VAPEX, try its lib64/hw directory
if (android_is_in_vendor_process()) {
    // search only in VAPEX path
}
```

### 10.2.5 一个完整的传统 HAL：gralloc 模块

为了观察所有组件是如何协同工作的，让我们追踪 gralloc（图形内存分配器）模块从定义到使用的全过程。

**1. 头文件定义模块 ID 和扩展结构体：**

文件 `hardware/libhardware/include/hardware/gralloc.h`（未完整展示）定义了 `GRALLOC_HARDWARE_MODULE_ID` 为 `"gralloc"`，并使用图形特有的函数（如 `registerBuffer`、`lock`、`unlock`）扩展了 `hw_module_t`。

**2. 实现导出 HMI 符号：**

如上所示，`hardware/libhardware/modules/gralloc/gralloc.cpp` 定义了一个全局 `HAL_MODULE_INFO_SYM` 变量，其中包含了所有模块元数据和函数指针。

**3. 框架加载模块：**

框架组件（如 SurfaceFlinger 的 gralloc 封装层）调用：

```c
const hw_module_t *module;
hw_get_module(GRALLOC_HARDWARE_MODULE_ID, &module);
```

**4. 框架打开一个设备：**

```c
gralloc_module_t *gralloc = (gralloc_module_t *)module;
alloc_device_t *alloc_dev;
gralloc->common.methods->open(&gralloc->common, GRALLOC_HARDWARE_MODULE_ID,
                               (hw_device_t **)&alloc_dev);
```

完整流程：

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HW as hw_get_module
    participant DL as dlopen / dlsym
    participant GR as gralloc.oriole.so
    participant DEV as alloc_device_t

    SF->>HW: hw_get_module("gralloc", &module)
    HW->>HW: 根据属性搜索<br/>ro.hardware, ro.product.board 等
    HW->>HW: 构建路径 "gralloc.oriole.so"
    HW->>DL: dlopen("gralloc.oriole.so")
    DL->>GR: 加载 .so 到内存
    DL-->>HW: 返回句柄
    HW->>DL: dlsym(handle, "HMI")
    DL->>GR: 查找全局符号
    DL-->>HW: 返回 HAL_MODULE_INFO_SYM 指针
    HW->>HW: 验证 tag
    HW->>HW: 设置 module->dso
    HW-->>SF: 返回 hw_module_t*

    SF->>GR: module->methods->open(module, "gralloc", &device)
    GR->>DEV: 创建并初始化 alloc_device_t
    GR-->>SF: 返回 alloc_device_t*
    SF->>DEV: alloc_dev->alloc(width, height, format, ...)
    DEV-->>SF: 返回 buffer_handle_t
```

### 10.2.6 所有传统 HAL 模块

目录 `hardware/libhardware/modules/` 包含了 22 个传统 HAL 模块的参考实现：

| 模块 | 目录 | 用途 |
|--------|-----------|---------|
| audio | `modules/audio` | 主音频 HAL |
| audio_remote_submix | `modules/audio_remote_submix` | 远程子混音音频 |
| camera | `modules/camera` | 相机 HAL |
| consumerir | `modules/consumerir` | 消费级红外发射器 |
| fingerprint | `modules/fingerprint` | 指纹传感器 |
| gralloc | `modules/gralloc` | 图形内存分配器 |
| hwcomposer | `modules/hwcomposer` | 硬件合成器（显示） |
| input | `modules/input` | 输入设备配置 |
| local_time | `modules/local_time` | 本地时间 HAL |
| nfc | `modules/nfc` | NFC 控制器 |
| nfc-nci | `modules/nfc-nci` | NFC 控制器接口 |
| power | `modules/power` | 电源管理 |
| radio | `modules/radio` | FM 广播 |
| sensors | `modules/sensors` | 传感器 HAL（加速度计、陀螺仪等） |
| soundtrigger | `modules/soundtrigger` | 声音触发器（热词检测） |
| thermal | `modules/thermal` | 热管理 |
| tv_input | `modules/tv_input` | TV 输入 HAL |
| usbaudio | `modules/usbaudio` | USB 音频 |
| usbcamera | `modules/usbcamera` | USB 相机 |
| vibrator | `modules/vibrator` | 振动马达 |
| vr | `modules/vr` | 虚拟现实模式 |

头文件目录 `hardware/libhardware/include/hardware/` 包含了所有这些模块的接口定义，此外还包含一些表示同一接口演进版本的附加头文件，如 `camera2.h`、`camera3.h`、`gralloc1.h`、`hwcomposer2.h` 和 `keymaster2.h`。

#### 10.2.6.1 传统 HAL 头文件契约

每种传统 HAL 模块类型在 `hardware/libhardware/include/hardware/` 中都有一个头文件，定义了其特定的结构体扩展和模块 ID。完整的头文件集合包括：

| 头文件 | 模块 ID | 扩展结构体 |
|--------|-----------|-------------------|
| `audio.h` | `AUDIO_HARDWARE_MODULE_ID` | `audio_module`, `audio_stream_out`, `audio_stream_in` |
| `camera.h` | `CAMERA_HARDWARE_MODULE_ID` | `camera_module_t`, `camera_device_t` |
| `camera3.h` | (相同) | `camera3_device_t` (Camera HAL v3) |
| `gralloc.h` | `GRALLOC_HARDWARE_MODULE_ID` | `gralloc_module_t`, `alloc_device_t` |
| `hwcomposer.h` | `HWC_HARDWARE_MODULE_ID` | `hwc_module_t`, `hwc_composer_device_1` |
| `sensors.h` | `SENSORS_HARDWARE_MODULE_ID` | `sensors_module_t`, `sensors_poll_device_1` |
| `power.h` | `POWER_HARDWARE_MODULE_ID` | `power_module_t` |
| `fingerprint.h` | `FINGERPRINT_HARDWARE_MODULE_ID` | `fingerprint_module_t`, `fingerprint_device_t` |
| `gps.h` | `GPS_HARDWARE_MODULE_ID` | `gps_device_t` |
| `bluetooth.h` | `BT_HARDWARE_MODULE_ID` | `bluetooth_module_t`, `bluetooth_device_t` |
| `vibrator.h` | `VIBRATOR_HARDWARE_MODULE_ID` | `vibrator_device_t` |
| `thermal.h` | `THERMAL_HARDWARE_MODULE_ID` | `thermal_module_t` |
| `memtrack.h` | `MEMTRACK_MODULE_API_VERSION_0_1` | `memtrack_module_t` |

每个头文件都遵循相同模式：

1. 为模块 ID 定义一个字符串常量（例如 `"gralloc"`）。
2. 定义一个扩展的 `hw_module_t` 子类型，包含模块级别的函数指针。
3. 定义一个扩展的 `hw_device_t` 子类型，包含设备级别的函数指针。
4. 定义所有关联的数据类型（例如 gralloc 的 `buffer_handle_t`）。

这种模式意味着对于每种传统 HAL 类型，框架和供应商必须在相同的头文件版本上达成一致。如果谷歌向 `gralloc_module_t` 添加一个新的函数指针，所有供应商都必须重新构建他们的 gralloc HAL——无法在运行时检测到不匹配的情况，因为结构体布局在编译时就已经固定了。

#### 10.2.6.2 相机 HAL：多 API 版本共存

相机 HAL 展示了传统系统如何处理 API 演进。三个不同的头文件版本共存：

- `camera.h` -- Camera HAL v1（原始版本，侧重于预览）
- `camera2.h` -- Camera HAL v2（过渡版本，从未广泛使用）
- `camera3.h` -- Camera HAL v3（当前版本，基于请求的流水线）

每个版本都定义了一个不同的 `camera_device_t` 变体，包含不同的函数指针集合。框架中的 Camera Service 会检查 `module_api_version` 字段，并根据供应商提供的版本分派不同的代码路径。这种方法虽然有效，但很脆弱，并且要求框架无限期地保留向后兼容的代码。

### 10.2.7 催生 HIDL 的局限性

传统 HAL 存在几个根本的局限：

1. **无进程隔离。** HAL `.so` 运行在框架进程（例如 SurfaceFlinger）的同一地址空间。供应商 HAL 中的一个错误就可能导致框架进程崩溃。HAL 中的安全漏洞会暴露框架进程所拥有的权限。

2. **无正式版本管理。** `module_api_version` 字段只是一个提示，而非强制契约。没有任何机制能在构建时或启动时验证某个模块是否实现了框架所期望的版本。

3. **不可发现。** 没有一个可用的 HAL 注册表。框架必须尝试 `dlopen()` 一个库，并期望它存在。

4. **无法独立更新。** 由于框架和 HAL 共享地址空间，它们必须基于兼容的头文件进行编译。独立更新框架或供应商分区存在 ABI 破坏的风险。

5. **不支持 IPC。** 由于 HAL 被加载到框架进程内部，无法让 HAL 以降低特权的独立进程方式运行。

这些局限是催生 HIDL 和 Project Treble 的动因。
## 10.3 HIDL (HAL 接口定义语言)

HIDL（HAL Interface Definition Language）于 Android 8.0（Oreo）中引入，作为 Project Treble 的一部分。它是一种专用于硬件 HAL 的接口定义语言，拥有自己的编译器、运行时和服务管理器。HIDL 的目标是将供应商 HAL 变成一种形式化、带版本、可测试的契约，它可以在进程内（直通模式）或单独进程（Binder 化模式）中实现。

HIDL 源码位于 `system/libhidl/`。

### 10.3.1 为什么创建 HIDL

Project Treble 的目标是将 Android 框架与供应商特定代码解耦，以便：

- Google 可以推送框架更新，而无需等待供应商 HAL 更新。
- 供应商可以更新其 HAL，而无需等待框架变更。
- 设备可以更快地收到安全补丁。

HIDL 提供了工程机制：一个带版本的 IPC 接口，位于框架和供应商之间，由一个强制执行接口契约的「服务管理器（service manager）」来协调。

### 10.3.2 HIDL 语法和 .hal 文件

HIDL 拥有自己的接口定义语法。以下是一个代表性示例，来自 HIDL 自身服务管理器所使用的 IServiceManager 接口：

```hal
package android.hidl.manager@1.0;

import IServiceNotification;

interface IServiceManager {
    get(string fqName, string name) generates (interface service);
    add(string name, interface service) generates (bool success);
    list() generates (vec<string> fqInstanceNames);
    listByInterface(string fqName) generates (vec<string> instanceNames);
    registerForNotifications(string fqName, string name, IServiceNotification callback) generates (bool success);
    unregisterForNotifications(string fqName, string name, IServiceNotification callback) generates (bool success);
    debugDump() generates (string output);
    registerPassthroughClient(string fqName, string name) generates (bool success);

    oneway notifySyspropsChanged();

    struct InstanceDebugInfo {
        string interfaceName;
        string instanceName;
        int pid;
        int64_t clientPids;
        int32_t arch;
    };

    enum Transport : uint8_t {
        EMPTY,
        HWBINDER,
        PASSTHROUGH
    };
};
```

关键语法元素：

| 元素 | 示例 | 含义 |
|---------|---------|---------|
| 包（Package） | `android.hidl.manager@1.0` | 带版本的完全限定名称 |
| 接口（Interface） | `interface IServiceManager` | RPC 接口定义 |
| 方法（Method） | `get(string, string) generates (interface)` | 带输入和输出的 RPC 方法 |
| `generates` | `generates (bool success)` | 返回值（HIDL 方法可以有多个返回值） |
| `oneway` | `oneway notifySyspropsChanged()` | 异步（发后即忘）调用 |
| `vec<T>` | `vec<string> fqInstanceNames` | 动态数组类型 |
| `enum` | `enum Transport : uint8_t { ... }` | 带类型的枚举 |
| `struct` | `struct InstanceDebugInfo { ... }` | 复合数据类型 |
| `import` | `import IServiceNotification` | 从同一包中导入 |

HIDL 命名惯例使用如下形式的完全限定名：

```
@<major>.<minor>::interface
```

例如：

```
android.hardware.camera.provider@2.6::ICameraProvider
```

### 10.3.3 直通模式与 Binder 化模式

HIDL 支持两种传输模式，从而允许从传统 HAL 逐步过渡：

```mermaid
flowchart LR
    subgraph Framework[Android Framework]
        Client[HIDL Client]
    end
    subgraph Vendor[Vendor Partition]
        direction LR
        Binderized[Binderized HAL\nSeparate Process]
        Passthrough[Passthrough HAL\nSame Process]
    end
    Client -->|HwBinder IPC| Binderized
    Client -->|Direct Call| Passthrough
```

**Binder 化模式（Binderized mode）** 是标准模式。HAL 运行在自己的进程中，通过 HwBinder（Android Binder IPC 的一种变体，针对 HAL 使用进行了优化）与框架通信。这提供了进程隔离、SELinux 强制访问控制，以及以最小权限运行 HAL 的能力。

**直通模式（Passthrough mode）** 利用 HIDL 接口封装了传统的进程内 HAL 实现。框架调用 HIDL 方法，这些方法被转发到运行在同一进程中的传统 HAL。此模式仅用于向后兼容——它允许现有的传统 HAL `.so` 文件通过 HIDL 接口使用，而无需重写。

每个 HAL 的传输模式在设备的 VINTF 清单中声明。对于 Binder 化模式：

```xml
<hal format="hidl">
    <name>android.hardware.foo</name>
    <transport>hwbinder</transport>
    <interface>
        <name>IFoo</name>
        <instance>default</instance>
    </interface>
</hal>
```

对于直通模式：

```xml
<hal format="hidl">
    <name>android.hardware.foo</name>
    <transport arch="32+64">passthrough</transport>
    <interface>
        <name>IFoo</name>
        <instance>default</instance>
    </interface>
    <impl level="generic" />
</hal>
```

### 10.3.4 hwservicemanager

HIDL 服务管理器（`system/hwservicemanager/`）是一个专用守护进程，负责管理 HIDL HAL 服务的注册与发现。它类似于标准 Android `servicemanager`，但使用 HwBinder 而非普通 Binder 运行。

从 `system/hwservicemanager/ServiceManager.cpp`（第 64-99 行）可以看到，服务管理器维护了一个已注册服务的映射表：

```cpp
struct InstanceInfo {
    // The binder node for the service. Can be set to nullptr if the service
    // is not yet published.
    sp<IBase> service;

    // The PID of the process that registered the service.
    pid_t pid;

    // ... additional metadata ...
};

using ServiceMap = std::map<std::string,               // fqInterfaceName
                      std::map<std::string,             // instance name
                               InstanceInfo>>;
ServiceMap mServiceMap;
```

hwservicemanager 执行两个关键功能：

1.  **注册（Registration）。** 当 HAL 服务启动时，它会调用 `IFoo::registerAsService("instance_name")`，从而将该服务的 HwBinder 端点注册到 hwservicemanager。

2.  **发现（Discovery）。** 当框架组件需要 HAL 时，它会调用 `IFoo::getService("instance_name")`。HIDL 运行时会联系 hwservicemanager，后者返回 HwBinder 代理。

hwservicemanager 还强制实施 VINTF 清单合规性——它检查任何正被注册的 HAL 是否已在设备的 VINTF 清单中声明（当定义了 `ENFORCE_VINTF_MANIFEST` 时）：

```cpp
bool ServiceManager::checkVintf(const std::string& fqName,
                                const std::string& instanceName) {
    // Check against VINTF manifest
    // ...
}
```

随着 HIDL 已被弃用，较新的设备可能根本不再搭载 hwservicemanager。`ServiceManagement.cpp`（第 213-348 行）中的 `NoHwServiceManager` 类充当一个桩（stub），当 hwservicemanager 不存在时返回空结果：

```cpp
struct NoHwServiceManager : public V1_0::IServiceManager {
    Return<sp<IBase>> get(const hidl_string& /* fqName */,
                          const hidl_string& /* name */) override {
        return nullptr;
    }
    Return<bool> add(const hidl_string& /* name */,
                     const sp<IBase>& /* service */) override {
        return false;
    }
    // ... other methods return empty/errors ...
};
```

### 10.3.5 IBase 根接口

每个 HIDL 接口都隐式继承了 `android.hidl.base@1.0::IBase`，定义在 `system/libhidl/transport/base/1.0/IBase.hal` 中。这类似于 Java 中的 `java.lang.Object`。

IBase 提供了所有 HAL 服务继承的几个关键方法：

```hal
package android.hidl.base@1.0;

interface IBase {
    ping() generates (bool success);
    interfaceChain() generates (vec<string> chain);
    interfaceDescriptor() generates (string descriptor);
    getHashChain() generates (vec<uint8_t[]> hashChain);
    setHALInstrumentation();
    linkToDeath(sp<IDeathNotifier> recipient, uint64_t cookie) generates (bool success);
    unlinkToDeath(sp<IDeathNotifier> recipient);
    debug(handle fd, vec<string> args) generates ();
};
```

`interfaceChain()` 方法尤其重要。它返回完整的继承链，允许框架验证一个服务具体实现了哪些接口。例如，对一个 `ICameraProvider@2.6` 服务调用 `interfaceChain()` 会返回：

```
["android.hardware.camera.provider@2.6::ICameraProvider",
 "android.hardware.camera.provider@2.5::ICameraProvider",
 "android.hardware.camera.provider@2.4::ICameraProvider",
 "android.hidl.base@1.0::IBase"]
```

`getHashChain()` 方法提供了对客户端和服务器端接口定义是否匹配的密码学验证。

### 10.3.6 代码生成和构建集成

HIDL 编译器（`hidl-gen`）处理 `.hal` 文件并生成：

1.  **C++ 桩头文件和源文件**，分别用于客户端（代理/Bp）和服务器端（原生/Bn）。
2.  **Java 接口**，用于框架侧。
3.  **VTS（供应商测试套件）模板**，用于自动化测试。

对于像 `android.hardware.foo@1.0::IFoo` 这样的 HIDL 接口，生成的代码包括：

| 生成文件 | 用途 |
|----------------|---------|
| `IFoo.h` | 接口定义 |
| `BpHwFoo.h/cpp` | Binder 代理（客户端） |
| `BnHwFoo.h/cpp` | Binder 原生（服务器端桩） |
| `BsFoo.h` | 直通封装（Passthrough wrapper） |
| `IHwFoo.h` | HwBinder 序列化辅助工具 |
| `FooAll.cpp` | 合并编译单元 |

### 10.3.7 直通封装（Passthrough Wrapping）内部机制

直通模式的封装逻辑位于 `system/libhidl/transport/HidlPassthroughSupport.cpp`。当请求一个直通 HAL 时，运行时会加载供应商 `.so` 并对其进行封装：

```cpp
using BsConstructor = sp<IBase> (*)();

static std::map<const std::string, BsConstructor>& getBsConstructorMap() {
    static std::map<const std::string, BsConstructor> map;
    return map;
}

void registerBsConstructor(const std::string& fqName, BsConstructor constructor) {
    getBsConstructorMap()[fqName] = constructor;
}
```

`BsConstructorMap` 由生成的 `Bs*`（直通垫片）类填充。每个 HIDL 接口库在库加载时（通过静态构造函数）注册其封装器，这样当加载直通 HAL 时，运行时可以通过遍历 `interfaceChain` 找到正确的封装器。

### 10.3.8 HIDL 传输层

HIDL 传输支持层在 `system/libhidl/transport/HidlTransportSupport.cpp` 中实现。它为 Binder 化的 HAL 服务提供线程池管理：

```cpp
void configureRpcThreadpool(size_t maxThreads, bool callerWillJoin) {
    // ... configuration logic ...
}

void joinRpcThreadpool() {
    // ... blocks until the threadpool exits ...
}
```

一个典型的 Binder 化 HIDL HAL 服务 `main()` 函数如下所示：

```cpp
int main() {
    android::hardware::configureRpcThreadpool(4, true /* callerWillJoin */);
    sp<IFoo> foo = new Foo();
    if (foo->registerAsService("default") != android::OK) {
        ALOGE("Failed to register IFoo service");
        return 1;
    }
    android::hardware::joinRpcThreadpool();
    return 0;
}
```

`setMinSchedulerPolicy()` 函数（第 62-96 行）允许 HAL 服务请求更高的调度优先级，这对于像音频这样对延迟敏感的 HAL 很重要：

```cpp
int setMinSchedulerPolicy(const sp<IBase>& service, int policy, int priority) {
    // ... sets scheduling policy and priority for service thread ...
}
```

### 10.3.8.1 HIDL 服务注册流程（详细）

完整的 HIDL 服务注册流程涉及多个组件协同工作。我们追踪一下整个序列：

**1. 服务启动并创建实现：**

```cpp
sp<IFoo> foo = new FooImpl();
```

**2. 服务调用 registerAsService()：**

生成的 `IFoo::registerAsService()` 会调用 `system/libhidl/transport/ServiceManagement.cpp`：

```cpp
status_t IFoo::registerAsService(const std::string& instanceName) {
    return details::registerAsServiceInternal(this, "android.hardware.foo@1.0::IFoo", instanceName);
}
```

**3. 运行时联系 hwservicemanager：**

HIDL 运行时获取 hwservicemanager 单例：

```cpp
sp<IServiceManager1_0> sm = defaultServiceManager1_0();
if (sm == nullptr) return INVALID_OPERATION;
sm->add(instanceName, service);
```

**4. hwservicemanager 根据 VINTF 进行验证：**

服务管理器检查设备的 VINTF 清单，以确认 HAL 已声明。`system/hwservicemanager/` 中的 `Vintf.cpp` 文件执行此检查。

**5. hwservicemanager 存储服务：**

服务的 HwBinder 引用被存储在 `mServiceMap` 中，以完全限定接口名和实例名为索引。

**6. 客户端调用 getService()：**

```cpp
sp<IFoo> foo = IFoo::getService("default");
```

这会触发 `getRawServiceInternal()`，该函数联系 hwservicemanager 以获取 HwBinder 代理：

```cpp
Return<sp<IBase>> ret = sm->get(fqName, instanceName);
if (ret.isOk()) {
    return IFoo::castFrom(ret);
}
```

`retry` 参数控制调用是阻塞直到服务可用（`getService()` 时为 true），还是立即返回（`tryGetService()` 时为 false）。

**7. 对于直通模式，运行时加载供应商 .so：**

如果 VINTF 清单将该 HAL 声明为 `transport=passthrough`，运行时将不联系 hwservicemanager，而是使用直通服务管理器来 `dlopen` 供应商库并调用 `HIDL_FETCH_IFoo()`。

```mermaid
sequenceDiagram
    participant Client as Framework Client
    participant Runtime as HIDL Runtime
    participant SM as hwservicemanager
    participant Service as HAL Service
    participant VendorSO as Vendor .so

    Note over Service: HAL Service Starts
    Service->>Service: new FooImpl()
    Service->>Runtime: registerAsService("default")
    Runtime->>SM: add("default", binder)
    SM-->>Runtime: OK

    Note over Client: Client Needs HAL
    Client->>Runtime: getService("default")
    Runtime->>SM: get(fqName, "default")
    SM-->>Runtime: binder proxy
    Runtime-->>Client: IFoo proxy

    Note over Client,VendorSO: Passthrough Path
    Client->>Runtime: getService("default") [passthrough]
    Runtime->>VendorSO: dlopen(vendor_foo.so)
    Runtime->>VendorSO: HIDL_FETCH_IFoo()
    VendorSO-->>Runtime: sp<IFoo>
    Runtime-->>Client: IFoo proxy
```

### 10.3.8.2 HIDL 版本控制规则

HIDL 使用基于主版本号.次版本号的严格版本控制方案：

-   **次版本号升级（1.0 -> 1.1）：** 可以添加新方法，但现有方法不得更改。 1.1 的实现也必须实现所有 1.0 的方法。
-   **主版本号升级（1.x -> 2.0）：** 允许破坏性更改。新接口独立于旧接口。

跨次版本的接口继承被强制执行：

```hal
package android.hardware.camera.provider@2.5;
import @2.4::ICameraProvider;
interface ICameraProvider extends @2.4::ICameraProvider {
    // 2.5-specific methods...
};
```

当为 `@2.4::ICameraProvider` 调用 `getService()` 时，运行时会接受提供 2.4、2.5 或 2.6 的任何实现——因为所有更高版本都继承自 2.4。

### 10.3.9 HIDL 弃用状态

HIDL 早在 Android 13（2022）中便已被官方弃用，并且 AOSP 不再接受新的 HIDL 接口。这一弃用是真实的，但并非一刀切：HIDL 是被冻结（frozen），而非移除。Android 17 的代码树仍包含约 726 个 `.hal` 文件，分布在 `hardware/interfaces/` 下——音频、wifi、gnss、radio、camera、keymaster、secure_element、bluetooth 等组件都保留了冻结的 `.hal` 版本，与（或取代）其较新的 `aidl/` 包共存，并且大约有十几个接口目录仍然根本没有顶层的 `aidl/`。这些文件之所以存在，是因为一个多年前冻结了 HIDL 接口的 HAL 必须保持那个确切的线上契约可用，以供面向它的供应商分区使用。HIDL 运行时（`system/libhidl`）和 `hwservicemanager` 同样作为兼容性垫片（compatibility shim）而存在，这样较新的框架仍然可以与冻结了 HIDL HAL 的旧供应商分区通信。

反映这一弃用的关键文件：

-   `system/libhidl/transport/ServiceManagement.cpp` 中包含 `NoHwServiceManager`（第 209 行）——一个备用的 `IServiceManager`，在已完全从 HIDL 迁移的设备上被返回，这样那些仍然尝试访问 HwBinder 服务管理器的调用者会得到一个行为良好的无操作，而不是崩溃。
-   `isHidlSupported()` 函数（第 75 行）检查设备上是否甚至提供了 HwBinder。若其返回 false，则 `gDefaultServiceManager` 被设为 `NoHwServiceManager`（第 367-370 行），并且 HIDL `getService` 查找会短路（第 565 行）。

换句话说，一台搭载 Android 17 的设备可以完全不搭载 HIDL 栈：`system/libhidl` 和 `system/hwservicemanager` 的存在是为了向后兼容，但一个纯净的 AIDL-only 设备绝不会实例化真正的 `hwservicemanager`。

---
## 10.4 AIDL HAL（Current Standard）

从 Android 11 开始，Google 开始将 HAL 接口从 HIDL 迁移到
AIDL（Android 接口定义语言，Android Interface Definition Language）。在当前的 AOSP 中，AIDL HAL 已成为所有新硬件接口以及大多数现有接口的标准。

AIDL 原本就是 Android 框架内部进程间通信的通用语言。通过将 AIDL 扩展为支持 HAL，Google 消除了对单独的 IDL 语言（HIDL）、单独的 IPC 机制（HwBinder）以及单独的服务管理器（hwservicemanager）的需求。

### 10.4.1 AIDL 为何取代 HIDL

| 方面 | HIDL | AIDL HAL |
|--------|------|----------|
| IDL 语言 | 自定义 `.hal` 语法 | 标准 `.aidl` 语法 |
| IPC 传输 | HwBinder | 标准 Binder |
| 服务管理器 | hwservicemanager | servicemanager |
| 语言支持 | C++、Java | C++、Java、Rust、NDK C++ |
| 工具链 | hidl-gen | aidl（现成的） |
| 学习曲线 | 需要学习新语法 | Android 开发者已掌握 |
| 测试基础设施 | 单独的 VTS 测试框架 | 统一的 VTS/CTS 基础设施 |

AIDL HAL 的关键优势：

1. **单一工具链**。AIDL 编译器早已存在且久经考验，无需单独维护 `hidl-gen`。

2. **Rust 支持**。AIDL 可生成 Rust 绑定，从而支持用内存安全的 Rust 实现 HAL。HIDL 不支持 Rust。

3. **NDK 后端**。AIDL HAL 可以使用 NDK 后端，让厂商代码使用稳定的 NDK API，而无需链接平台的 C++ 库。

4. **更简单的版本管理**。AIDL 使用整数版本，而不是 HIDL 的 major.minor 方案。每个版本都是接口的完整快照。

5. **统一的生态系统**。框架服务和 HAL 服务现在使用相同的 IPC 机制、相同的服务管理器和相同的调试工具（如 `dumpsys`）。

### 10.4.2 AIDL HAL 接口定义

AIDL HAL 接口看起来几乎与常规框架 AIDL 接口一模一样，但有一个关键区别：`@VintfStability` 注解。

以下是 Lights HAL 接口，在 Android 17 中冻结于版本 3：

```java
// hardware/interfaces/light/aidl/android/hardware/light/ILights.aidl (lines 17-62)

package android.hardware.light;

import android.hardware.light.HwLight;
import android.hardware.light.HwLightEffect;
import android.hardware.light.HwLightState;

/**
 * Allows controlling logical lights/indicators, mapped to LEDs in a
 * hardware-specific manner by the HAL implementation.
 */
@VintfStability
interface ILights {
    /**
     * Set light identified by id to the provided state.
     *
     * If control over an invalid light is requested, this method must throw an
     * UnsupportedOperationException.
     *
     * @param id ID of logical light to set as returned by getLights()
     * @param state describes what the light should look like.
     */
    void setLightState(in int id, in HwLightState state);

    /**
     * Discover what lights are supported by the HAL implementation.
     *
     * @return List of available lights
     */
    HwLight[] getLights();

    /**
     * Plays light effects on one or more lights.
     *
     * If the effect is ill formed or requests unsupported frame rates this
     * method must throw an IllegalArgumentException.
     *
     * @param effects Effects that should be applied to the different lights.
     */
    void setLightEffects(in HwLightEffect[] effects);
}
```

这是最直观的 AIDL。`@VintfStability` 注解是唯一表明这是一个 HAL 接口而非常规框架服务的标志。版本 3 新增了第三个方法 `setLightEffects`，该方法接收一个 `HwLightEffect` parcelable 数组（每个元素包含一系列颜色控制点、帧调度和插值模式），以便灯光能播放动画，而不是驱动单一的静态状态。

### 10.4.3 @VintfStability 注解

`@VintfStability` 注解有两个作用：

1. **编译期**：AIDL 编译器强制执行更严格的规则。接口引用的所有类型也必须标注 `@VintfStability`。接口在发布前必须进行版本化并冻结。

2. **运行时**：Binder 框架会检查该服务是否已在设备的 VINTF 清单中声明，然后才允许其向 `servicemanager` 注册。

这个注解将 AIDL 世界与 VINTF 兼容性框架连接起来，确保 HAL 接口遵循与 HIDL 接口相同的兼容性保证。

### 10.4.4 走读：Lights HAL

Lights HAL 是最简单的 AIDL HAL 之一，因此是理解整个技术栈的绝佳示例。参考实现使用 Rust。

**接口定义**（`hardware/interfaces/light/aidl/`）：

`Android.bp` 文件定义了 AIDL 接口模块：

```
// hardware/interfaces/light/aidl/Android.bp (lines 10-38)

aidl_interface {
    name: "android.hardware.light",
    vendor_available: true,
    srcs: [
        "android/hardware/light/*.aidl",
    ],
    stability: "vintf",
    frozen: true,
    backend: {
        java: {
            sdk_version: "module_current",
        },
        rust: {
            enabled: true,
        },
    },
    versions_with_info: [
        {
            version: "1",
            imports: [],
        },
        {
            version: "2",
            imports: [],
        },
        {
            version: "3",
            imports: [],
        },
    ],
}
```

关键字段：

- `stability: "vintf"` — 启用 `@VintfStability` 检查。
- `frozen: true` — 最新版本已冻结（不允许修改）。
- `vendor_available: true` — 生成的库可供厂商代码使用。
- `backend.rust.enabled: true` — 生成 Rust 绑定。
- `versions_with_info` — 列出所有已冻结的 API 版本（1、2 和 3）。

**Rust 参考实现**（`hardware/interfaces/light/aidl/default/`）：

主入口点（`main.rs`，第 28-46 行）：

```rust
// hardware/interfaces/light/aidl/default/main.rs (lines 28-46)

fn main() {
    let logger_success = logger::init(
        logger::Config::default()
            .with_tag_on_device(LOG_TAG)
            .with_max_level(LevelFilter::Trace),
    );
    if !logger_success {
        panic!("{LOG_TAG}: Failed to start logger.");
    }

    binder::ProcessState::set_thread_pool_max_thread_count(0);

    let lights_service = LightsService::default();
    let lights_service_binder = BnLights::new_binder(
        lights_service, BinderFeatures::default());

    let service_name = format!("{}/default", LightsService::get_descriptor());
    binder::add_service(&service_name, lights_service_binder.as_binder())
        .expect("Failed to register service");

    binder::ProcessState::join_thread_pool()
}
```

实现（`lights.rs`）：

```rust
// hardware/interfaces/light/aidl/default/lights.rs (lines 132-168)

impl ILights for LightsService {
    fn setLightState(&self, id: i32, state: &HwLightState) -> binder::Result<()> {
        info!("Lights setting state for id={} to color {:x}", id, state.color);

        if let Some(light) = self.lights.lock().unwrap().get_mut(&id) {
            light.state = *state;
            Ok(())
        } else {
            Err(Status::new_exception(
                ExceptionCode::UNSUPPORTED_OPERATION, None))
        }
    }

    fn setLightEffects(&self, effects: &[HwLightEffect]) -> binder::Result<()> {
        info!("Lights setting effect for {} lights", effects.len());

        // Validate every effect first, then apply.
        for effect in effects {
            let validation_err = self.validate_effect(effect);
            if validation_err != ExceptionCode::NONE {
                return Err(Status::new_exception(validation_err, None));
            }
        }
        for effect in effects {
            if let Some(light) = self.lights.lock().unwrap()
                .get_mut(&effect.lightId) {
                light.effect = effect.clone();
            }
        }
        Ok(())
    }

    fn getLights(&self) -> binder::Result<Vec<HwLight>> {
        info!("Lights reporting supported lights");
        Ok(self.lights.lock().unwrap().values()
            .map(|light| light.hw_light).collect())
    }
}
```

版本 3 的 `setLightEffects` 在修改任何灯光之前会校验每个 `HwLightEffect`（帧计数、帧率），这样格式错误的请求会抛出 `IllegalArgumentException`，而不会让灯光处于半更新状态。

**VINTF 清单片段**（`lights-default.xml`）：

```xml
<!-- hardware/interfaces/light/aidl/default/lights-default.xml -->
<manifest version="1.0" type="device">
    <hal format="aidl">
        <name>android.hardware.light</name>
        <version>2</version>
        <fqname>ILights/default</fqname>
    </hal>
</manifest>
```

尽管接口冻结在版本 3 且实现链接了 V3 库，但该片段仍然声明 `<version>2</version>`。清单片段宣传的是该服务保证的*最小*接口版本，需求为 V2 的客户端可以由 V3 实现来满足（AIDL HAL 版本是累加的），因此该参考片段从未提升版本。

**init.rc 服务定义**（`lights-default.rc`）：

```
# hardware/interfaces/light/aidl/default/lights-default.rc
service vendor.light-default /vendor/bin/hw/android.hardware.lights-service.example
    class hal
    user nobody
    group nobody
    shutdown critical
```

**构建定义**（`Android.bp`）：

```
// hardware/interfaces/light/aidl/default/Android.bp (lines 10-23)

rust_binary {
    name: "android.hardware.lights-service.example",
    relative_install_path: "hw",
    init_rc: ["lights-default.rc"],
    vintf_fragments: ["lights-default.xml"],
    vendor: true,
    rustlibs: [
        "liblogger",
        "liblog_rust",
        "libbinder_rs",
        "android.hardware.light-V3-rust",
    ],
    srcs: [ "main.rs" ],
}
```

从构建到运行时的完整流程：

```mermaid
flowchart TD
    subgraph "Build Time"
        A1["ILights.aidl"] -->|"aidl compiler"| A2["Generated Rust bindings<br/>(BnLights, ILights trait)"]
        A2 --> A3["Compiled into<br/>android.hardware.light-V3-rust"]
        A3 --> A4["lights.rs + main.rs"]
        A4 --> A5["Binary:<br/>android.hardware.lights-service.example"]
    end

    subgraph "Boot Time"
        B1["init parses<br/>lights-default.rc"] --> B2["Starts vendor.light-default<br/>service in class 'hal'"]
        B3["VINTF checks<br/>lights-default.xml"] --> B4["Validates HAL declaration<br/>against compatibility matrix"]
    end

    subgraph "Runtime"
        C1["LightsService::default()"] --> C2["BnLights::new_binder()"]
        C2 --> C3["binder::add_service()<br/>'android.hardware.light.ILights/default'"]
        C3 --> C4["servicemanager<br/>registers service"]
        C5["Framework client"] --> C6["servicemanager.getService()"]
        C6 --> C7["Binder proxy<br/>to HAL"]
        C7 --> C8["setLightState() / getLights()"]
    end

    A5 -.-> B2
    B2 --> C1

    style A1 fill:#e1f5fe
    style A5 fill:#e8f5e9
    style C4 fill:#fff3e0
    style C8 fill:#fce4ec
```

### 10.4.4.1 理解 Lights HAL 数据类型

Lights HAL 使用两种辅助 AIDL 类型。`HwLight` 描述一个物理灯光，`HwLightState` 描述该灯光的期望状态。它们被定义为同一包中的 parcelable：

```java
// android/hardware/light/HwLight.aidl (representative)

package android.hardware.light;

@VintfStability
parcelable HwLight {
    /** Unique ID for this light */
    int id;
    /** Ordinal for ordering within the same type */
    int ordinal;
    /** Type of light (BACKLIGHT, KEYBOARD, BUTTONS, etc.) */
    LightType type;
}
```

```java
// android/hardware/light/HwLightState.aidl (representative)

package android.hardware.light;

@VintfStability
parcelable HwLightState {
    /** Color in ARGB format */
    int color;
    /** Flash mode (NONE, TIMED, HARDWARE) */
    FlashMode flashMode;
    /** Flash on time in milliseconds */
    int flashOnMs;
    /** Flash off time in milliseconds */
    int flashOffMs;
    /** Brightness mode (USER, SENSOR, LOW_PERSISTENCE) */
    BrightnessMode brightnessMode;
}
```

`lights.rs` 中的 Rust 实现存储了从灯光 ID 到状态的映射，使用 `Mutex<HashMap<i32, Light>>` 来处理并发访问。`NUM_DEFAULT_LIGHTS` 常量（设置为 3）会创建三个默认背光实例。

错误处理模式值得注意：当 `setLightState` 收到未知 ID 时，它会返回 `ExceptionCode::UNSUPPORTED_OPERATION`，这在 Binder 协议中对应 `EX_UNSUPPORTED_OPERATION`。这是一个标准的 AIDL HAL 约定——能力查询和不支持的操作使用此异常码，允许客户端优雅地进行回退。

### 10.4.5 走读：Audio Core HAL

Audio Core HAL 是 AOSP 中最复杂的 AIDL HAL 之一，展示了 AIDL HAL 框架的全部威力。

IModule 接口
（`hardware/interfaces/audio/aidl/aidl_api/android.hardware.audio.core/current/android/hardware/audio/core/IModule.aidl`）
定义了 35 个以上的音频设备管理方法：

```java
// IModule.aidl (excerpt, lines 36-77)

@VintfStability
interface IModule {
  void setModuleDebug(in ModuleDebug debug);
  @nullable ITelephony getTelephony();
  @nullable IBluetooth getBluetooth();
  @nullable IBluetoothA2dp getBluetoothA2dp();
  @nullable IBluetoothLe getBluetoothLe();
  AudioPort connectExternalDevice(in AudioPort templateIdAndAdditionalData);
  void disconnectExternalDevice(int portId);
  AudioPatch[] getAudioPatches();
  AudioPort getAudioPort(int portId);
  AudioPortConfig[] getAudioPortConfigs();
  AudioPort[] getAudioPorts();
  AudioRoute[] getAudioRoutes();
  OpenInputStreamReturn openInputStream(in OpenInputStreamArguments args);
  OpenOutputStreamReturn openOutputStream(in OpenOutputStreamArguments args);
  SupportedPlaybackRateFactors getSupportedPlaybackRateFactors();
  AudioPatch setAudioPatch(in AudioPatch requested);
  boolean setAudioPortConfig(in AudioPortConfig requested,
                             out AudioPortConfig suggested);
  void resetAudioPatch(int patchId);
  void resetAudioPortConfig(int portConfigId);
  boolean getMasterMute();
  void setMasterMute(boolean mute);
  float getMasterVolume();
  void setMasterVolume(float volume);
  boolean getMicMute();
  void setMicMute(boolean mute);
  MicrophoneInfo[] getMicrophones();
  void updateAudioMode(AudioMode mode);
  void updateScreenRotation(ScreenRotation rotation);
  void updateScreenState(boolean isTurnedOn);
  @nullable ISoundDose getSoundDose();
  // ...
}
```

该接口使用嵌套的 parcelable 类型处理复杂参数：

```java
// IModule.aidl (lines 80-99)

  @VintfStability
  parcelable OpenInputStreamArguments {
    int portConfigId;
    SinkMetadata sinkMetadata;
    long bufferSizeFrames;
  }
  @VintfStability
  parcelable OpenInputStreamReturn {
    IStreamIn stream;
    StreamDescriptor desc;
  }
  @VintfStability
  parcelable OpenOutputStreamArguments {
    int portConfigId;
    SourceMetadata sourceMetadata;
    @nullable AudioOffloadInfo offloadInfo;
    long bufferSizeFrames;
    @nullable IStreamCallback callback;
    @nullable IStreamOutEventCallback eventCallback;
  }
```

`hardware/interfaces/audio/aidl/default/Module.cpp` 中的默认实现展示了一个生产级 HAL 的规模。该文件开头有 66 行仅包含 `using` 声明：

```c++
// hardware/interfaces/audio/aidl/default/Module.cpp (lines 37-67, excerpt)

using aidl::android::hardware::audio::common::SinkMetadata;
using aidl::android::hardware::audio::common::SourceMetadata;
using aidl::android::hardware::audio::core::sounddose::ISoundDose;
using aidl::android::media::audio::common::AudioChannelLayout;
using aidl::android::media::audio::common::AudioDevice;
using aidl::android::media::audio::common::AudioDeviceType;
using aidl::android::media::audio::common::AudioFormatDescription;
using aidl::android::media::audio::common::AudioFormatType;
// ... (many more)
```

`hardware/interfaces/audio/aidl/default/android.hardware.audio.service-aidl.xml` 中的 Audio HAL VINTF 清单片段：

```xml
<!-- hardware/interfaces/audio/aidl/default/android.hardware.audio.service-aidl.xml -->
<manifest version="1.0" type="device">
  <hal format="aidl">
    <name>android.hardware.audio.core</name>
    <version>4</version>
    <fqname>IModule/default</fqname>
  </hal>
  <hal format="aidl">
    <name>android.hardware.audio.core</name>
    <version>4</version>
    <fqname>IModule/r_submix</fqname>
  </hal>
  <hal format="aidl">
    <name>android.hardware.audio.core</name>
    <version>4</version>
    <fqname>IModule/bluetooth</fqname>
  </hal>
  <hal format="aidl">
    <name>android.hardware.audio.core</name>
    <version>4</version>
    <fqname>IConfig/default</fqname>
  </hal>
  <hal format="aidl">
    <name>android.hardware.audio.effect</name>
    <version>3</version>
    <fqname>IFactory/default</fqname>
  </hal>
</manifest>
```

请注意，单个 HAL 服务进程可以承载多个 IModule 实例（default、r_submix、bluetooth）——每个实例都以单独的服务名在 servicemanager 中注册。

init.rc 服务定义
（`hardware/interfaces/audio/aidl/default/android.hardware.audio.service-aidl.example.rc`）
展示了对延迟敏感的 HAL 的安全和性能配置：

```
# android.hardware.audio.service-aidl.example.rc (lines 2-12)

service vendor.audio-hal-aidl /apex/com.android.hardware.audio/bin/hw/android.hardware.audio.service-aidl.example
    class hal
    user audioserver
    group audio camera drmrpc inet media mediadrm net_bt net_bt_admin net_bw_acct wakelock context_hub
    capabilities BLOCK_SUSPEND SYS_NICE
    # setting RLIMIT_RTPRIO allows binder RT priority inheritance
    rlimit rtprio 10 10
    ioprio rt 4
    task_profiles ProcessCapacityHigh HighPerformance
    onrestart restart audioserver
```

关键配置细节：

- **APEX 打包**：二进制文件位于 APEX 模块（`com.android.hardware.audio`）中，可独立更新。
- **能力**：`BLOCK_SUSPEND` 防止在音频播放期间设备休眠；`SYS_NICE` 允许设置实时调度。
- **实时优先级**：`rlimit rtprio 10 10` 和 `ioprio rt 4` 确保音频 HAL 获得调度优先权。
- **重启级联**：`onrestart restart audioserver` 确保如果 HAL 崩溃，音频服务器也会重启以重新初始化。

### 10.4.6 Power HAL：一个复杂的现代接口

Power HAL（`hardware/interfaces/power/aidl/android/hardware/power/IPower.aidl`）
展示了现代 AIDL HAL 如何处理高级特性，如提示（hint）会话和 FMQ（快速消息队列，Fast Message Queue）通道：

```java
// hardware/interfaces/power/aidl/android/hardware/power/IPower.aidl (excerpt, lines 33-200)

@VintfStability
interface IPower {
    oneway void setMode(in Mode type, in boolean enabled);
    boolean isModeSupported(in Mode type);
    oneway void setBoost(in Boost type, in int durationMs);
    boolean isBoostSupported(in Boost type);

    IPowerHintSession createHintSession(
            in int tgid, in int uid, in int[] threadIds, in long durationNanos);

    long getHintSessionPreferredRate();

    IPowerHintSession createHintSessionWithConfig(in int tgid, in int uid,
            in int[] threadIds, in long durationNanos,
            in SessionTag tag, out SessionConfig config);

    ChannelConfig getSessionChannel(in int tgid, in int uid);
    oneway void closeSessionChannel(in int tgid, in int uid);
    SupportInfo getSupportInfo();

    CpuHeadroomResult getCpuHeadroom(in CpuHeadroomParams params);
    GpuHeadroomResult getGpuHeadroom(in GpuHeadroomParams params);

    oneway void sendCompositionData(in CompositionData[] data);
    oneway void sendCompositionUpdate(in CompositionUpdate update);
}
```

值得注意的特性：

- **`oneway` 方法**：`setMode`、`setBoost`、`sendCompositionData` 和 `closeSessionChannel` 被标记为 `oneway`，这意味着它们是异步的、即发即忘的调用。这对于不能阻塞调用者的电源提示至关重要。

- **会话管理**：`createHintSession` 和 `createHintSessionWithConfig` 返回 `IPowerHintSession` 子接口，这展示了 AIDL 返回接口引用的能力，从而创建每个会话的新 Binder 连接。

- **FMQ 通道**：`getSessionChannel` 返回一个 `ChannelConfig`，其中包含 FMQ 描述符，用于在框架和 Power HAL 之间进行零拷贝、低延迟的通信。

### 10.4.7 Vibrator HAL：C++ 的 NDK 后端

Vibrator HAL 参考实现
（`hardware/interfaces/vibrator/aidl/default/main.cpp`）展示了 NDK（原生开发套件，Native Development Kit）C++ 后端，这是厂商 HAL 实现的首选后端：

```c++
// hardware/interfaces/vibrator/aidl/default/main.cpp (lines 17-45)

#include "vibrator-impl/Vibrator.h"
#include "vibrator-impl/VibratorManager.h"

#include <android-base/logging.h>
#include <android/binder_manager.h>
#include <android/binder_process.h>

using aidl::android::hardware::vibrator::Vibrator;
using aidl::android::hardware::vibrator::VibratorManager;

int main() {
    ABinderProcess_setThreadPoolMaxThreadCount(0);

    // make a default vibrator service
    auto vib = ndk::SharedRefBase::make<Vibrator>();
    binder_status_t status = AServiceManager_addService(
            vib->asBinder().get(),
            Vibrator::makeServiceName("default").c_str());
    CHECK_EQ(status, STATUS_OK);

    // make the vibrator manager service with a different vibrator
    auto managedVib = ndk::SharedRefBase::make<Vibrator>();
    auto vibManager = ndk::SharedRefBase::make<VibratorManager>(
        std::move(managedVib));
    status = AServiceManager_addService(
        vibManager->asBinder().get(),
        VibratorManager::makeServiceName("default").c_str());
    CHECK_EQ(status, STATUS_OK);

    ABinderProcess_joinThreadPool();
    return EXIT_FAILURE;  // should not reach
}
```

NDK 后端使用 `A*` 前缀的 C API（如 `AServiceManager_addService`、`ABinderProcess_setThreadPoolMaxThreadCount`），而不是 C++ 的 `binder::` 命名空间 API。这很重要，因为：

1. NDK API 具有稳定的 ABI，因此针对某个版本编译的厂商代码将与未来的平台版本兼容。
2. NDK 后端不链接 `libbinder.so`（平台 C++ Binder 库），该库不属于 VNDK。

### 10.4.7.1 Sensors HAL：用于高吞吐量数据的 FMQ

Sensors HAL（`hardware/interfaces/sensors/aidl/android/hardware/sensors/ISensors.aidl`）
展示了一种高级 AIDL HAL 模式：使用快速消息队列（FMQ）进行批量数据传输，而不是单独的 Binder 事务。

传感器事件（加速度计读数、陀螺仪采样等）可能以数百赫兹的速率到达。为每个事件单独进行 Binder 调用成本过高。取而代之的是，Sensors HAL 使用 FMQ——一种具有无锁同步机制的共享内存环形缓冲区：

```java
// hardware/interfaces/sensors/aidl/android/hardware/sensors/ISensors.aidl (excerpt)

@VintfStability
interface ISensors {
    void activate(in int sensorHandle, in boolean enabled);

    void batch(in int sensorHandle, in long samplingPeriodNs,
               in long maxReportLatencyNs);

    void flush(in int sensorHandle);

    SensorInfo[] getSensorsList();

    /**
     * Initialize the Sensors HAL's Fast Message Queues (FMQ) and callback.
     *
     * The Event FMQ is used to transport sensor events from the HAL to the
     * framework.  The Wake Lock FMQ is used by the framework to notify the
     * HAL when it is safe to release its wake_lock.
     */
    void initialize(
        in MQDescriptor<Event, SynchronizedReadWrite> eventQueueDescriptor,
        in MQDescriptor<int, SynchronizedReadWrite> wakeLockDescriptor,
        in ISensorsCallback sensorsCallback);
}
```

`MQDescriptor` 类型是一个可以通过 Binder 序列化的共享内存 FMQ 通道描述。框架创建 FMQ，通过 `initialize()` 将其描述符传递给 HAL，然后双方都可以通过共享内存读取/写入事件，而没有任何 Binder 开销。

这种“Binder 用于建立连接，FMQ 用于传输数据”的模式在性能敏感的 HAL 中很常见：

```mermaid
sequenceDiagram
    participant FW as SensorService (Framework)
    participant HAL as Sensors HAL
    participant FMQ as Shared Memory (Event FMQ)

    FW->>HAL: initialize(eventQueueDescriptor, ...)
    Note over FW,HAL: Binder IPC (once at setup)
    FW->>HAL: activate(accelerometer, true)
    Note over FW,HAL: Binder IPC (once per sensor)

    loop Every sensor sample
        HAL->>FMQ: Write Event to ring buffer
        FMQ->>FW: EventFlag::wake(READ_AND_PROCESS)
        FW->>FMQ: Read Event from ring buffer
    end

    Note over FMQ: Zero-copy, no Binder overhead<br/>for actual sensor data
```

### 10.4.7.2 Health HAL：回调模式

Health HAL（`hardware/interfaces/health/aidl/android/hardware/health/IHealth.aidl`）
展示了回调接口模式，即 HAL 异步地向框架推送数据：

```java
// hardware/interfaces/health/aidl/android/hardware/health/IHealth.aidl (lines 33-258, excerpt)

@VintfStability
interface IHealth {
    const int STATUS_UNKNOWN = 2;
    const int STATUS_CALLBACK_DIED = 4;

    void registerCallback(in IHealthInfoCallback callback);
    void unregisterCallback(in IHealthInfoCallback callback);
    void update();

    int getChargeCounterUah();
    int getCurrentNowMicroamps();
    int getCurrentAverageMicroamps();
    int getCapacity();
    long getEnergyCounterNwh();
    BatteryStatus getChargeStatus();
    StorageInfo[] getStorageInfo();
    DiskStats[] getDiskStats();
    HealthInfo getHealthInfo();

    void setChargingPolicy(BatteryChargingPolicy in_value);
    BatteryChargingPolicy getChargingPolicy();
    BatteryHealthData getBatteryHealthData();
    HingeInfo[] getHingeInfo();
}
```

IHealth 接口结合了两种访问模式：

1. **拉取模型** — 如 `getCapacity()`、`getChargeStatus()`、`getHealthInfo()` 等方法用于按需查询。

2. **推送模型** — `registerCallback()` / `unregisterCallback()` 用于通过 `IHealthInfoCallback` 接口进行异步通知。

`update()` 方法触发 HAL 将最新的健康信息推送到所有已注册的回调。框架会定期调用此方法，在重要电源事件期间（充电器连接/断开、电池电量低）也会调用。

错误处理展示了 AIDL 的异常码：

- `EX_UNSUPPORTED_OPERATION` — 硬件不支持此查询（例如，此设备上不存在 sysfs 文件）。
- 带 `STATUS_UNKNOWN` 的服务特定错误 — 发生了意外错误。
- 带 `STATUS_CALLBACK_DIED` 的服务特定错误 — 先前注册的回调的宿主进程已死亡。

这种区分允许框架适当地处理每种情况：不支持的功能不会重试，而未知错误可能会触发重试或 HAL 重启。

### 10.4.7.3 libfmq：快速消息队列如何工作

上文的 Sensors HAL 通过 Binder 传递一个 `MQDescriptor`，然后对于实际的样本流，就再也不碰 Binder 了。使这成为可能的机制位于 `system/libfmq/` 中（大约 9.5K 行的 C++ 和 Rust 代码，以及 EventFlag futex 辅助程序）。本节将打开这个黑盒：环形缓冲区在共享内存中的布局、读写指针如何无锁地推进、`EventFlag` 如何唤醒阻塞的读取者，以及 `MQDescriptor` 跨越 AIDL 边界时实际携带了什么。

#### 共享内存布局和授予者描述符

一个 FMQ 是一个 ashmem 区域，包含三个（可选的四个）区域：一个写计数器、一个读计数器、环形缓冲区本身，以及——如果需要阻塞操作——一个 32 位的 EventFlag 字。每个区域都由一个 `GrantorDescriptor` 描述，描述符的位置由 `system/libfmq/base/fmq/MQDescriptorBase.h` 中的一个枚举固定：

```c++
// system/libfmq/base/fmq/MQDescriptorBase.h (GrantorType enum)
enum GrantorType : int {
    READPTRPOS = 0,
    WRITEREGIONENDPTRPOS = READPTRPOS,
    WRITEPTRPOS,
    DATAPTRPOS,
    EVFLAGWORDPOS
};
// kMinGrantorCount = DATAPTRPOS + 1                 (no blocking support)
// kMinGrantorCountForEvFlagSupport = EVFLAGWORDPOS + 1   (blocking support)
```

一个没有 EventFlag 支持创建的队列需要三个授予者（读计数器、写计数器、数据缓冲区）；一个阻塞队列需要第四个授予者存放 EventFlag 字。当 `MessageQueueBase::initMemory()` 运行时，它会依次 `mmap` 每个授予者——从 `READPTRPOS` 映射 `mReadPtr`，从 `WRITEPTRPOS` 映射 `mWritePtr`，从 `DATAPTRPOS` 映射环形缓冲区 `mRing`，以及（如果存在）从 `EVFLAGWORDPOS` 映射 `mEvFlagWord`——然后在 futex 字上调用 `EventFlag::createEventFlag()`。读计数器和写计数器都是 `RingBufferPosition`，后者只是一个 `uint64_t`（`system/libfmq/include/fmq/MessageQueueBase.h` 中，`mReadPtr` 和 `mWritePtr` 是 `std::atomic<uint64_t>*`）。

#### 两个计数器和回绕

FMQ 中最重要的设计选择是，读计数器和写计数器是*单调递增的绝对字节位置*——它们永远不会对缓冲区大小取模。可读数据量简单计算为 `writePtr - readPtr`，在 `availableToReadBytes()` 中计算：

```c++
// system/libfmq/include/fmq/MessageQueueBase.h (availableToReadBytes, condensed)
uint64_t writePtr = mWritePtr->load(std::memory_order_acquire);
uint64_t readPtr  = mReadPtr->load(std::memory_order_acquire);
if (writePtr < readPtr) { /* corruption: counters crossed */ return 0; }
return writePtr - readPtr;
```

环形缓冲区内的实际字节偏移量仅在寻址槽位时通过 `writePtr % mDesc->getSize()`（读取偏移同理）恢复。因为计数器是 64 位的，即使在偏移量多次回绕后，差值仍然保持正确；只有真正的指针错误（写计数器落后于读计数器）才会被视为错误。一次超出缓冲区末尾的写入或读取会被拆分为两个连续的区域——这正是 `beginWrite()`/`beginRead()` 返回的 `MemTransaction` 所表示的。`beginWrite()` 计算 `contiguousMessages = (size - writeOffset) / quantum`；如果该值小于请求的数量，它会返回一个 `MemTransaction`，其中包含一个 `first` 区域（位于 `mRing + writeOffset`）和一个 `second` 区域（回绕到 `mRing`）。调用者填充这两个区域，然后调用 `commitWrite(nMessages)`，后者使用 `memory_order_release` 存储推进 `mWritePtr`，以便读取者的获取-加载能看到新数据。

下图展示了绝对计数器和物理环形缓冲区之间的关系。

```mermaid
flowchart TB
    subgraph SHM["Ashmem region (one MQDescriptor)"]
        RC["Read counter<br/>(atomic uint64, READPTRPOS)"]
        WC["Write counter<br/>(atomic uint64, WRITEPTRPOS)"]
        EF["EventFlag word<br/>(atomic uint32, EVFLAGWORDPOS, optional)"]
        subgraph RING["Ring buffer (DATAPTRPOS)"]
            direction LR
            S0["slot 0"] --> S1["slot 1"] --> S2["..."] --> SN["slot N-1"]
        end
    end

    WC -. "writePtr % size = write offset" .-> RING
    RC -. "readPtr % size = read offset" .-> RING
    Note["availableToRead = writePtr - readPtr<br/>(counters never reduced mod size)"]
```

#### SYNC 与 UNSYNC

`MQFlavor`（在 `MQDescriptorBase.h` 中）只有两个值，它们编码了截然不同的契约：

- **`kSynchronizedReadWrite`** — 一个写入者，一个读取者，免等待。会导致缓冲区溢出的写入会*失败*并返回 `false`；会导致下溢的读取同样会失败。不会有数据被静默丢弃。Sensors HAL 对事件队列和唤醒锁队列都使用此风格。

- **`kUnsynchronizedWrite`** — 一个写入者，*多个*读取者。写入总是成功，如果缓冲区已满，会覆盖最早未读取的数据。每个读取者维护自己的读计数器，被覆盖（套圈）的读取者会检测到覆盖并重置其计数器（队列记录日志，读取返回丢失情况）。此风格需要额外的 `WRITEREGIONENDPTRPOS` 授予者（该位置与 `READPTRPOS` 别名），以便能够发布进行中的写入区域。libfmq 甚至会在运行时发出警告，如果非同步写入者试图在单次调用中覆盖整个缓冲区，因为这会绕过溢出检测。

该风格在 AIDL 类型系统中作为 `MQDescriptor<T, Flavor>` 的第二个模板参数传递——`SynchronizedReadWrite` 或 `UnsynchronizedWrite`——因此两端的任何不匹配都是编译期错误，而不是运行时意外。

#### EventFlag：基于 futex 的唤醒

忙等的读取者会浪费 CPU，因此阻塞式 FMQ 使用 `EventFlag`：一个共享的 32 位字，通过 Linux `futex` 系统调用操作（`system/libfmq/EventFlag.cpp`）。每个位都是一个独立的唤醒通道。`EventFlag::wake(bitmask)` 原子性地将位 OR 到该字中，并且只有当它确实翻转了一个原本清零的位时，才发出 `FUTEX_WAKE_BITSET`：

```c++
// system/libfmq/EventFlag.cpp (wake, condensed)
uint32_t old = std::atomic_fetch_or(mEfWordPtr, bitmask);
if ((~old & bitmask) != 0) {   // a previously-clear bit was set
    syscall(__NR_futex, mEfWordPtr, FUTEX_WAKE_BITSET, kIntMax, NULL, NULL, bitmask);
}
```

`EventFlag::wait(bitmask, ...)` 执行镜像操作：它原子性地使用 `atomic_fetch_and` 清除请求的位，并且如果没有任何位已设置，它会使用 `FUTEX_WAIT_BITSET` 将线程挂起。这种“延迟唤醒”处理意味着在对应的 `wait` 之前到达的 `wake` 不会丢失——位已经设置，因此 `wait` 无需系统调用立即返回。队列上的阻塞式 API（`writeBlocking()` / `readBlocking()`）使用标准的 `FMQ_NOT_FULL` / `FMQ_NOT_EMPTY` 通知位自动实现此机制：写入者在提交后设置 `FMQ_NOT_EMPTY`，读取者在排空后设置 `FMQ_NOT_FULL`，各自阻塞在对方的位上。两种阻塞方法都限制在 `kSynchronizedReadWrite` 风格，并要求已配置 EventFlag 字。

#### 跨越 AIDL 传递的 MQDescriptor

当 HAL 方法接收一个 `MQDescriptor<T, Flavor>` 参数时（如 `ISensors.initialize()` 所做的那样），实际通过 Binder 传输的是位于
`hardware/interfaces/common/fmq/aidl/android/hardware/common/fmq/MQDescriptor.aidl` 中的稳定 parcelable：

```java
@VintfStability
parcelable MQDescriptor<@FixedSize T, Flavor> {
    GrantorDescriptor[] grantors;
    NativeHandle handle;
    int quantum;
    int flags;
}
```

`handle` 是一个 `NativeHandle`，携带 ashmem 文件描述符；`grantors` 数组给出该共享内存内每个区域的偏移量和范围；`quantum` 是元素大小，`flags` 编码了风格。元素类型 `T` 必须是 `@FixedSize`——FMQ 拷贝原始字节，因此布局在两端必须相同。在接收端，`AidlMessageQueue<T, Flavor>`（`system/libfmq/include/fmq/AidlMessageQueue.h`）通过 `AidlMQDescriptorShim` 从描述符重建活动队列，映射发送方所创建的同一 ashmem 区域。因为两个进程现在 `mmap` 的是相同的页面，后续的每次 `write()`/`read()` 都直接操作共享内存，零 Binder 事务——这正是 §10.4.7.1 描述的“Binder 用于建立连接，FMQ 用于传输数据”模式，现在落脚于承载它的描述符上。一个 Rust 包装器（`system/libfmq/libfmq.rs`，构建于类型擦除的 `ErasedMessageQueue` 之上）将相同的队列暴露给 Rust HAL 实现和客户端。

### 10.4.8 构建系统集成：aidl_interface

`aidl_interface` Soong 模块类型是 AIDL HAL 的构建系统入口。以下是 Lights HAL 的完整定义：

```
// hardware/interfaces/light/aidl/Android.bp

aidl_interface {
    name: "android.hardware.light",
    vendor_available: true,
    srcs: [
        "android/hardware/light/*.aidl",
    ],
    stability: "vintf",
    frozen: true,
    backend: {
        java: {
            sdk_version: "module_current",
        },
        rust: {
            enabled: true,
        },
    },
    versions_with_info: [
        {
            version: "1",
            imports: [],
        },
        {
            version: "2",
            imports: [],
        },
    ],
}
```

这个单一模块定义生成以下库变体：

| 生成的库 | 语言 | 使用者 |
|-------------------|----------|---------|
| `android.hardware.light-V3-java` | Java | 框架服务 |
| `android.hardware.light-V3-ndk` | C++ (NDK) | 厂商 HAL 实现 (C++) |
| `android.hardware.light-V3-cpp` | C++ (平台) | 框架原生代码 |
| `android.hardware.light-V3-rust` | Rust | 厂商 HAL 实现 (Rust) |

命名约定是 `<package>-V<version>-<backend>`。

### 10.4.9 API 版本管理与冻结

AIDL HAL 使用整数版本管理。每个版本都是接口的完整快照，存储在 `aidl_api/` 目录中：

```
hardware/interfaces/light/aidl/
    android/hardware/light/ILights.aidl          # Current (development) version
    aidl_api/
        android.hardware.light/
            1/                                    # Frozen version 1
                android/hardware/light/ILights.aidl
                android/hardware/light/HwLight.aidl
                android/hardware/light/HwLightState.aidl
            2/                                    # Frozen version 2
                android/hardware/light/ILights.aidl
                android/hardware/light/HwLight.aidl
                android/hardware/light/HwLightState.aidl
            3/                                    # Frozen version 3 (adds HwLightEffect)
                android/hardware/light/ILights.aidl
                android/hardware/light/HwLight.aidl
                android/hardware/light/HwLightState.aidl
                android/hardware/light/HwLightEffect.aidl
            current/                              # Latest snapshot
                android/hardware/light/ILights.aidl
                ...
```

冻结的版本快照是不可变的——文件包含一个警告头：

```java
// From any frozen AIDL snapshot (e.g., IModule.aidl, lines 17-18)

///////////////////////////////////////////////////////////////////////////////
// THIS FILE IS IMMUTABLE. DO NOT EDIT IN ANY CASE.                          //
///////////////////////////////////////////////////////////////////////////////
```

构建系统强制执行这一点：

1. 在开发过程中，可以对主源目录中的 `.aidl` 文件进行更改。
2. 当一个版本准备发布时，通过运行 `m <name>-update-api` 进行“冻结”，该命令将当前文件复制到一个新的编号目录。
3. `Android.bp` 中的 `frozen: true` 标志告诉构建系统验证当前源代码与最新的冻结版本匹配。

向后兼容性被强制执行：版本 N+1 必须是版本 N 的超集。你可以添加新的方法、类型和字段，但不能删除或更改现有的。

**`@VersionSupport` 注解**。AIDL 编译器增加了一个接口级别的注解，该注解将接口绑定到单一的声明版本。其模式在 `system/tools/aidl/aidl_language.cpp`（第 226-229 行）中注册：它被命名为 `VersionSupport`，仅适用于接口声明（`CONTEXT_TYPE_INTERFACE`），并接受一个必需整数参数 `version`。在源代码中，它的写法如下（来自 AIDL 工具链自身的测试接口，`system/tools/aidl/tests/trunk_stable_test/.../ITrunkStableTest.aidl`）：

```java
@VersionSupport(version=2)
interface ITrunkStableTest {
    // ...
}
```

编译器将声明的数字与接口的实际冻结版本进行交叉检查。`system/tools/aidl/aidl_language.cpp` 中的 `AidlInterface::VersionSpecificCheckValid()`（第 1870-1882 行）如果 `@VersionSupport` 版本不等于正在构建的实际版本，就会引发错误，而 `AidlInterface::Version()`（第 1904-1910 行）在有注解的情况下，将该注解作为接口版本的权威来源。这加强了主干稳定（trunk-stable）模型：通过在源码中加入注解，接口声称支持的版本是在类型本身写明的，而不是仅从 `aidl_interface` 构建标志推断得出的，这样被接入错误版本节的接口将导致构建失败，而不是无声地版本错乱。

### 10.4.10 hardware/interfaces/ 目录

`hardware/interfaces/` 目录包含了所有 AOSP HAL 接口定义。在 Android 17 树中，它包含 51 个硬件接口目录（不包括基础设施目录 `common`、`compatibility_matrices`、`scripts`、`staging` 和 `tests`）。大多数都带有一个 `aidl/` 软件包，而早期版本中附带的 HIDL 专用的 `configstore` 接口已不复存在。但是 `.hal`/`hidl/` 子树并*没有*全部被删除：大约仍有 726 个 `.hal` 文件在发布，并且这些目录中大约有十几个（`audio`、`camera`、`biometrics`、`tv`、`automotive`、`graphics`、`input`、`media`、`security`、`renderscript`、`virtualization`、`atrace`、`apexkey`）没有自己顶级的 `aidl/`——它们的接口要么仍然是冻结的 HIDL `.hal` 定义，要么是下一层的嵌套 AIDL 包，或者非 HAL 的构建产物：

| 类别 | HAL 接口 |
|----------|---------------|
| **多媒体** | audio、camera、cas、drm、media、soundtrigger |
| **连接** | bluetooth、nfc、radio、tetheroffload、wifi、uwb、threadnetwork、macsec |
| **显示** | graphics、light |
| **传感器** | sensors、contexthub、motioncontext |
| **计算** | neuralnetworks、npu |
| **生物识别** | biometrics（face、fingerprint） |
| **安全** | gatekeeper、keymaster、security（包括 security/see）、weaver、oemlock、authsecret、confirmationui、identity、secure_element、rebootescrow |
| **电源** | power、thermal、health、memtrack |
| **输入** | input、vibrator、ir |
| **启动/诊断** | boot、fastboot、dumpstate、atrace |
| **汽车** | automotive（vehicle、audiocontrol、evs、can 等） |
| **电视** | tv、broadcastradio |
| **其他** | gnss、renderscript、usb、virtualization、apexkey |
| **基础设施** | common、compatibility_matrices、scripts、staging、tests |

最新的增加项——`motioncontext`、`npu` 和 `security/see` 可信 HAL 系列——将在第 10.8 节中详细讨论。

每个接口目录通常包含：

```
hardware/interfaces/<name>/
    aidl/                          # AIDL interface definition
        Android.bp                 # aidl_interface module
        android/hardware/<name>/   # .aidl files
        aidl_api/                  # Frozen version snapshots
        default/                   # Reference implementation
        vts/                       # VTS tests
```

### 10.4.11 AIDL HAL 注册流程

下图展示了 AIDL HAL 服务从启动到客户端访问的完整生命周期：

```mermaid
sequenceDiagram
    participant Init as init
    participant HAL as HAL Service Process
    participant SM as servicemanager
    participant VINTF as libvintf
    participant Client as Framework Client

    Init->>HAL: Start service (init.rc)
    HAL->>HAL: Create implementation object
    HAL->>HAL: Create Binder stub (BnFoo)
    HAL->>SM: AServiceManager_addService("android.hardware.foo.IFoo/default")
    SM->>VINTF: Check VINTF manifest for declaration
    VINTF-->>SM: HAL is declared (OK)
    SM->>SM: Store service reference
    SM-->>HAL: STATUS_OK
    HAL->>HAL: ABinderProcess_joinThreadPool()

    Note over HAL: Service is now running and accepting calls

    Client->>SM: AServiceManager_getService("android.hardware.foo.IFoo/default")
    SM-->>Client: Binder proxy (BpFoo)
    Client->>HAL: method() via Binder IPC
    HAL-->>Client: result
```

如果 HAL 未在 VINTF 清单中声明，`servicemanager` 将拒绝注册：

```mermaid
sequenceDiagram
    participant HAL as HAL Service Process
    participant SM as servicemanager
    participant VINTF as libvintf

    HAL->>SM: AServiceManager_addService("android.hardware.foo.IFoo/default")
    SM->>VINTF: Check VINTF manifest for declaration
    VINTF-->>SM: HAL NOT declared
    SM-->>HAL: Registration REJECTED
    Note over HAL: Service fails to start
```

### 10.4.12 多语言支持：Rust、Java、C++、NDK

AIDL 的一个主要优势是其多语言支持。单个 `.aidl` 文件即可为四种语言后端生成绑定：

```mermaid
graph TD
    A["ILights.aidl<br/>(interface definition)"] --> B["AIDL Compiler"]
    B --> C["Java bindings<br/>(android.hardware.light-V3-java)"]
    B --> D["C++ bindings<br/>(android.hardware.light-V3-cpp)"]
    B --> E["NDK C++ bindings<br/>(android.hardware.light-V3-ndk)"]
    B --> F["Rust bindings<br/>(android.hardware.light-V3-rust)"]

    C --> G["Framework services<br/>(system partition)"]
    D --> H["Framework native code<br/>(system partition)"]
    E --> I["Vendor HAL impl<br/>(vendor partition, C++)"]
    F --> J["Vendor HAL impl<br/>(vendor partition, Rust)"]

    style A fill:#e1f5fe
    style B fill:#fff3e0
    style C fill:#e8f5e9
    style D fill:#e8f5e9
    style E fill:#fce4ec
    style F fill:#fce4ec
```

| 后端 | 库后缀 | 链接对象 | 稳定性 | 主要用途 |
|---------|---------------|-------------|-----------|-------------|
| Java | `-java` | framework.jar | 平台 | 框架 Java 服务 |
| C++ (平台) | `-cpp` | libbinder.so | 仅限平台 | 框架原生代码 |
| NDK C++ | `-ndk` | libbinder_ndk.so | **NDK 稳定版** | **厂商 HAL 实现** |
| Rust | `-rust` | libbinder_rs | **NDK 稳定版** | **厂商 HAL 实现** |

NDK 和 Rust 后端是厂商代码的正确选择，因为它们链接的是 NDK 稳定库，这些库不会因平台版本不同而改变。

---
## 10.5 VINTF（Vendor Interface，供应商接口）

VINTF（Vendor Interface，供应商接口）框架在 `system/libvintf/` 中实现，是一个确保框架分区（framework partitions）与供应商分区（vendor partitions）之间兼容性的系统。它在 Android 8.0 中与 HIDL 一同引入，现在同时用于 HIDL 和 AIDL HAL。

### 10.5.1 VINTF 解决的问题

在 Project Treble 之前，升级 Android 框架（系统分区）需要重新测试，并可能需要修改所有供应商 HAL。当时没有正式的方法来验证新框架版本是否与现有的供应商分区兼容。

VINTF 提供了一套正式的兼容性检查机制：

1. **供应商**（vendor）声明它提供哪些 HAL（设备清单）。
2. **框架**（framework）声明它需要哪些 HAL（框架兼容性矩阵）。
3. **框架**声明它提供哪些 HAL（框架清单）。
4. **供应商**声明它需要哪些框架功能（设备兼容性矩阵）。

兼容性在三个时间点进行验证：

```mermaid
graph LR
    A["Build Time"] --> B["OTA Time"]
    B --> C["Boot Time"]

    A -.->|"assemble_vintf<br/>check_vintf"| D["Verify manifests<br/>match matrices"]
    B -.->|"OTA update<br/>package check"| E["Verify new partition<br/>compatible with existing"]
    C -.->|"VintfObject::<br/>checkCompatibility()"| F["Verify running<br/>system consistent"]

    style A fill:#e1f5fe
    style B fill:#fff3e0
    style C fill:#fce4ec
```

### 10.5.2 清单文件（Manifest Files）

VINTF 清单声明了一个分区提供的内容。有两种类型：

**设备清单**（vendor 提供的内容）：

位于 `/vendor/etc/vintf/manifest.xml`，它列出了供应商分区实现的所有 HAL 服务。下面是一个具有代表性的片段：

```xml
<manifest version="1.0" type="device">
    <!-- AIDL HAL -->
    <hal format="aidl">
        <name>android.hardware.light</name>
        <version>2</version>
        <fqname>ILights/default</fqname>
    </hal>

    <!-- AIDL HAL with multiple instances -->
    <hal format="aidl">
        <name>android.hardware.audio.core</name>
        <version>4</version>
        <fqname>IModule/default</fqname>
    </hal>
    <hal format="aidl">
        <name>android.hardware.audio.core</name>
        <version>4</version>
        <fqname>IModule/r_submix</fqname>
    </hal>
    <hal format="aidl">
        <name>android.hardware.audio.core</name>
        <version>4</version>
        <fqname>IModule/bluetooth</fqname>
    </hal>

    <!-- Legacy HIDL HAL (for older devices) -->
    <hal format="hidl">
        <name>android.hardware.graphics.mapper</name>
        <transport>passthrough</transport>
        <version>4.0</version>
        <interface>
            <name>IMapper</name>
            <instance>default</instance>
        </interface>
    </hal>
</manifest>
```

**框架清单**（framework 提供的内容）：

位于 `/system/etc/vintf/manifest.xml`，它列出了供应商代码可能依赖的框架端服务。

### 10.5.3 兼容性矩阵（Compatibility Matrices）

兼容性矩阵声明一个分区对另一个分区的要求。

框架兼容性矩阵（`hardware/interfaces/compatibility_matrices/compatibility_matrix.202504.xml`）是一个 736 行的 XML 文件，列出了框架可能需要的每个 HAL。以下是摘录：

```xml
<!-- hardware/interfaces/compatibility_matrices/compatibility_matrix.202504.xml (lines 1-36) -->

<compatibility-matrix version="1.0" type="framework" level="202504">
    <hal format="aidl">
        <name>android.hardware.audio.core</name>
        <version>1-3</version>
        <interface>
            <name>IModule</name>
            <instance>default</instance>
            <instance>a2dp</instance>
            <instance>bluetooth</instance>
            <instance>hearing_aid</instance>
            <instance>msd</instance>
            <instance>r_submix</instance>
            <instance>stub</instance>
            <instance>usb</instance>
        </interface>
        <interface>
            <name>IConfig</name>
            <instance>default</instance>
        </interface>
    </hal>
    <hal format="aidl">
        <name>android.hardware.audio.effect</name>
        <version>1-3</version>
        <interface>
            <name>IFactory</name>
            <instance>default</instance>
        </interface>
    </hal>
    <hal format="aidl" updatable-via-apex="true">
         <name>android.hardware.authsecret</name>
         <version>1</version>
         <interface>
             <name>IAuthSecret</name>
             <instance>default</instance>
         </interface>
    </hal>
    <!-- ... 700+ more lines -->
</compatibility-matrix>
```

兼容性矩阵的关键元素：

| XML 元素 | 含义 |
|-------------|---------|
| `<hal format="aidl">` | 这是一个 AIDL HAL 要求 |
| `<name>` | 包名 |
| `<version>1-3</version>` | 可接受的版本范围（1 到 3） |
| `<interface>` | 必需的接口 |
| `<instance>` | 必需的实例名 |
| `<regex-instance>` | 实例名称模式（例如 `[a-z]+/[0-9]+`） |
| `updatable-via-apex="true"` | 该 HAL 可以通过 APEX 更新 |
| `level="202504"` | FCM（Framework Compatibility Matrix，框架兼容性矩阵）级别 |

请注意音频核心的版本范围 `<version>1-3</version>`。这意味着框架可以与任何提供音频核心 HAL 版本 1、2 或 3 的供应商协同工作。这个范围对于兼容性至关重要——它允许较旧的供应商镜像与较新的框架镜像一起工作。

未在兼容性矩阵中列出（或列出时没有 `<version>` 范围）的 HAL 是可选的。只有明确列出版本要求的 HAL 才是设备在该 FCM 级别上必须实现的。

### 10.5.4 兼容性检查算法

兼容性检查验证以下内容：

1. 对于框架兼容性矩阵中的每个**必需** HAL，设备清单都提供了一个兼容版本的实现。

2. 对于设备清单中的每个 HAL，其版本都在框架兼容性矩阵可接受的范围内。

3. 内核要求（配置选项、版本）得到满足。

4. SELinux 策略版本要求得到满足。

```mermaid
flowchart TD
    A["VintfObject::checkCompatibility()"] --> B["Load device manifest"]
    A --> C["Load framework compatibility matrix"]
    B --> D["For each required HAL in matrix"]
    C --> D
    D --> E{"Device manifest<br/>provides HAL?"}
    E -->|No| F{"HAL is<br/>optional?"}
    F -->|Yes| D
    F -->|No| G["FAIL: Missing required HAL"]
    E -->|Yes| H{"Version in<br/>acceptable range?"}
    H -->|No| I["FAIL: Version mismatch"]
    H -->|Yes| J{"All instances<br/>declared?"}
    J -->|No| K["FAIL: Missing instance"]
    J -->|Yes| D
    D -->|"All HALs<br/>checked"| L["Check kernel requirements"]
    L --> M["Check SELinux requirements"]
    M --> N["PASS: Compatible"]

    style G fill:#fce4ec
    style I fill:#fce4ec
    style K fill:#fce4ec
    style N fill:#e8f5e9
```

### 10.5.4.1 详细的兼容性矩阵分析

为了理解兼容性检查的规模，我们来分析一下 FCM 级别 202604 的框架兼容性矩阵（`hardware/interfaces/compatibility_matrices/compatibility_matrix.202604.xml`），这是搭载 Android 17 的设备必须满足的矩阵。它编码了此版本完整的 HAL 要求集。

该矩阵包含每个硬件子系统的条目（以下版本来自 Android 17 矩阵）：

| HAL 包 | 所需版本 | 实例模式 |
|-------------|------------------|------------------|
| `android.hardware.audio.core` | 1-4 | default, a2dp, bluetooth, hearing_aid, msd, r_submix, stub, usb |
| `android.hardware.audio.effect` | 1-4 | default |
| `android.hardware.biometrics.face` | 3-5 | default, virtual |
| `android.hardware.biometrics.fingerprint` | 3-5 | default, virtual |
| `android.hardware.bluetooth` | (latest) | default |
| `android.hardware.bluetooth.audio` | 3-6 | default |
| `android.hardware.camera.provider` | 1-4 | 正则表达式: `[^/]+/[0-9]+` |
| `android.hardware.gnss` | 2-7 | default |
| `android.hardware.graphics.allocator` | 1-3 | default |
| `android.hardware.graphics.composer3` | 4-5 | default |
| `android.hardware.health` | 3-5 | default |
| `android.hardware.identity` | 1-5 | default |
| `android.hardware.power` | (latest) | default |
| `android.hardware.sensors` | (latest) | default |
| `android.hardware.security.secretkeeper` | 1-2 | default, nonsecure |
| `android.hardware.thermal` | (latest) | default |
| `android.hardware.vibrator` | (latest) | default |

某些条目使用 `<regex-instance>` 进行动态命名：

```xml
<!-- Camera provider uses regex to allow provider/id naming -->
<hal format="aidl" updatable-via-apex="true">
    <name>android.hardware.camera.provider</name>
    <version>1-3</version>
    <interface>
        <name>ICameraProvider</name>
        <regex-instance>[^/]+/[0-9]+</regex-instance>
    </interface>
</hal>

<!-- Broadcast radio allows any instance name -->
<hal format="aidl">
    <name>android.hardware.broadcastradio</name>
    <version>1-3</version>
    <interface>
        <name>IBroadcastRadio</name>
        <regex-instance>.*</regex-instance>
    </interface>
</hal>
```

摄像头和生物识别 HAL 上的 `updatable-via-apex="true"` 属性表示这些 HAL 可以通过 APEX 模块进行交付，从而允许它们通过 Google Play 系统更新机制进行更新，而无需进行完整的 OTA。

### 10.5.4.2 版本范围语义

版本范围语法 `<version>1-3</version>` 意味着框架可以与任何提供该 HAL 版本 1、2 或 3 的供应商协同工作。这个范围会随着时间推移而扩大：

- 当引入新的 HAL 版本时，上限会增加。
- 当旧版本被弃用时（所有使用它的设备均已达到生命周期终点），下限会增加。

例如，GNSS HAL 的版本范围 `2-6` 告诉我们：

- 版本 1 已被弃用（没有受支持的设备仍在使用）。
- 当前框架支持版本 2 到 6。
- 框架的 GNSS 代码针对每个版本都有向后兼容的逻辑。

这种版本范围机制是 Treble 兼容性承诺的关键：一个交付 GNSS HAL 版本 2 的供应商可以接收添加了版本 6 支持的框架更新，而无需更新其 HAL。

### 10.5.5 FCM 级别与时间线

框架兼容性矩阵级别（FCM level）标识了设备所针对的 Android 版本。`hardware/interfaces/compatibility_matrices/` 目录包含了每个级别的矩阵：

Android 17 代码树为 `7.xml` 和 `8.xml` 以及四个基于日期的级别提供了矩阵，其中 `202704` 是为下一个版本新增的：

| 文件 | FCM 级别 | Android 版本 |
|------|-----------|----------------|
| `compatibility_matrix.7.xml` | 7 | Android 13 |
| `compatibility_matrix.8.xml` | 8 | Android 14 |
| `compatibility_matrix.202404.xml` | 202404 | Android 15 |
| `compatibility_matrix.202504.xml` | 202504 | Android 16 |
| `compatibility_matrix.202604.xml` | 202604 | Android 17 |
| `compatibility_matrix.202704.xml` | 202704 | Android 18 |

从 Android 15 开始，级别命名从简单的整数改为基于日期的标识符（`YYYYMM`，其中月份始终为 `04`）。这个映射并非臆断：`system/libvintf/include/vintf/Level.h`（第 32-59 行）中的枚举 `Level` 为每个级别分配了符号字母（`V = 202404`、`B = 202504`、`C = 202604`、`D = 202704`），而 `system/libvintf/analyze_matrix/analyze_matrix.cpp`（第 87-94 行）中的 `GetDescription()` 将它们打印为 "Android 15 (V)" 直到 "Android 18 (D)"。根据该表，**搭载 Android 17 的设备的目标 FCM 级别是 202604**；同一代码树中的 `202704` 矩阵是下一个版本（Android 18）的在研矩阵，这就是 AOSP 在当前版本仍在交付时，逐步为下一年 HAL 需求做准备的方式。

设备在设备清单中声明其目标 FCM 级别。框架根据该级别选择合适的兼容性矩阵。这就是旧设备可以继续与新框架一起工作的方式——框架知道该设备时代支持哪些 HAL 版本，并且只要求这些版本。

运行时还会直接从 GKI 内核版本推导出 FCM 级别。`system/libvintf/RuntimeInfo.cpp`（第 186-218 行）中的 `RuntimeInfo::gkiAndroidReleaseToLevel()` 将 Android 版本号映射到一个 `Level`：版本 17 映射到 `Level::C`（202604），版本 18 映射到 `Level::D`（202704）。这为 VINTF 在启动时验证兼容性提供了第二个独立的信号，表明内核是为哪个版本构建的。

### 10.5.6 libvintf 内部结构

VINTF 检查逻辑在 `system/libvintf/` 中实现。主要的入口点是 `system/libvintf/include/vintf/VintfObject.h` 中定义的 `VintfObject` 类：

```c++
// system/libvintf/include/vintf/VintfObject.h (lines 93-151, key methods)

class VintfObject {
   public:
    virtual ~VintfObject() = default;

    // Return the device-side HAL manifest
    virtual std::shared_ptr<const HalManifest> getDeviceHalManifest();

    // Return the framework-side HAL manifest
    virtual std::shared_ptr<const HalManifest> getFrameworkHalManifest();

    // Return the device-side compatibility matrix
    virtual std::shared_ptr<const CompatibilityMatrix>
        getDeviceCompatibilityMatrix();

    // Return the framework-side compatibility matrix
    // (automatically selects by target-level)
    virtual std::shared_ptr<const CompatibilityMatrix>
        getFrameworkCompatibilityMatrix();

    // Return device runtime info (kernel version, configs, etc.)
    std::shared_ptr<const RuntimeInfo> getRuntimeInfo(
        RuntimeInfo::FetchFlags flags = RuntimeInfo::FetchFlag::ALL);

    // Check compatibility between all manifests and matrices
    int32_t checkCompatibility(std::string* error = nullptr,
                               CheckFlags::Type flags = CheckFlags::DEFAULT);

    // Check for deprecated HALs
    int32_t checkDeprecation(
        const std::vector<HidlInterfaceMetadata>& hidlMetadata,
        std::string* error = nullptr);

    // Return kernel FCM version
    Level getKernelLevel(std::string* error = nullptr);
};
```

`HalManifest` 类（`system/libvintf/include/vintf/HalManifest.h`）提供了清单数据模型：

```c++
// system/libvintf/include/vintf/HalManifest.h (lines 64-91, key members)

struct HalManifest : public HalGroup<ManifestHal>,
                     public XmlFileGroup<ManifestXmlFile>,
                     public WithFileName {
   public:
    HalManifest() : mType(SchemaType::DEVICE) {}

    bool add(ManifestHal&& hal, std::string* error = nullptr);
    bool addAllHals(HalManifest* other, std::string* error = nullptr);

    // Get transport for a specific HIDL HAL
    Transport getHidlTransport(const std::string& name, const Version& v,
                               const std::string& interfaceName,
                               const std::string& instanceName) const;

    // Check compatibility against a compatibility matrix
    bool checkCompatibility(const CompatibilityMatrix& mat,
                            std::string* error = nullptr,
                            CheckFlags::Type flags = CheckFlags::DEFAULT) const;

    // Generate a matrix that this manifest is compatible with
    CompatibilityMatrix generateCompatibleMatrix() const;

    // Get all HAL names declared in the manifest
    std::set<std::string> getHalNames() const;
};
```

`CompatibilityMatrix` 类（`system/libvintf/include/vintf/CompatibilityMatrix.h`）提供了矩阵数据模型：

```c++
// system/libvintf/include/vintf/CompatibilityMatrix.h (lines 49-80)

struct CompatibilityMatrix : public HalGroup<MatrixHal>,
                             public XmlFileGroup<MatrixXmlFile>,
                             public WithFileName {
    CompatibilityMatrix() : mType(SchemaType::FRAMEWORK) {}

    SchemaType type() const;
    Level level() const;

    std::string getXmlSchemaPath(const std::string& xmlFileName,
                                 const Version& version) const;

    std::string getVendorNdkVersion() const;
    std::vector<SepolicyVersionRange> getSepolicyVersions() const;

    bool add(MatrixHal&&, std::string* error = nullptr);
    bool addAllHals(CompatibilityMatrix* other, std::string* error = nullptr);
};
```

### 10.5.7 启动时的 VINTF

在启动期间，`servicemanager` 使用 libvintf 验证 HAL 注册。来自 `frameworks/native/cmds/servicemanager/ServiceManager.cpp`（第 74-111 行）：

```c++
// frameworks/native/cmds/servicemanager/ServiceManager.cpp (lines 76-97)

struct ManifestWithDescription {
    std::shared_ptr<const vintf::HalManifest> manifest;
    const char* description;
};

static std::vector<ManifestWithDescription> GetManifestsWithDescription() {
    auto vintfObject = vintf::VintfObject::GetInstance();
    if (vintfObject == nullptr) {
        ALOGE("NULL VintfObject!");
        return {};
    }
    return {
        ManifestWithDescription{
            vintfObject->getDeviceHalManifest(), "device"},
        ManifestWithDescription{
            vintfObject->getFrameworkHalManifest(), "framework"}
    };
}

static bool forEachManifest(
    const std::function<bool(const ManifestWithDescription&)>& func) {
    for (const ManifestWithDescription& mwd : GetManifestsWithDescription()) {
        if (mwd.manifest == nullptr) {
            ALOGE("NULL VINTF MANIFEST!: %s", mwd.description);
            continue;
        }
        if (func(mwd)) return true;
    }
    return false;
}
```

这段代码表明，`servicemanager` 在启动时会加载设备清单和框架清单，并使用它们来验证每个 HAL 注册请求。`VintfObject.cpp`（第 82-100 行）中的 `isAllowedToUseLibvintf()` 函数限制了哪些进程可以查询 VINTF 信息，以防止不必要的内存使用：

```c++
// system/libvintf/VintfObject.cpp (lines 82-100)

static bool isAllowedToUseLibvintf() {
    if constexpr (!kIsTarget) {
        return true;
    }
    auto execPath = android::base::GetExecutablePath();
    if (android::base::StartsWith(execPath, "/data/")) {
        return true;
    }
    std::vector<std::string> allowedBinaries{
        "/system/bin/servicemanager",
        "/system/bin/hwservicemanager",
        "/system_ext/bin/hwservicemanager",
        "/system/bin/app_process32",
        "/system/bin/app_process64",
        "/system/bin/lshal",
        // ...
    };
    // ...
}
```

### 10.5.7.1 清单装配

设备清单并非单个文件。它由分散在多个分区和 APEX 模块中的片段装配而成。装配过程如下：

```mermaid
flowchart TD
    A["/vendor/etc/vintf/manifest.xml<br/>(main vendor manifest)"] --> M["Merged Device<br/>Manifest"]
    B["/vendor/etc/vintf/manifest/*.xml<br/>(vendor fragments)"] --> M
    C["/odm/etc/vintf/manifest.xml<br/>(ODM manifest)"] --> M
    D["/odm/etc/vintf/manifest/*.xml<br/>(ODM fragments)"] --> M
    E["APEX manifests<br/>(vintf_fragments in Android.bp)"] --> M

    F["/system/etc/vintf/manifest.xml<br/>(main framework manifest)"] --> N["Merged Framework<br/>Manifest"]
    G["/system/etc/vintf/manifest/*.xml<br/>(framework fragments)"] --> N
    H["/system_ext/etc/vintf/manifest/*.xml<br/>(system_ext fragments)"] --> N
    I["/product/etc/vintf/manifest/*.xml<br/>(product fragments)"] --> N

    M --> O["VintfObject::<br/>checkCompatibility()"]
    N --> O
    P["Framework Compatibility<br/>Matrix"] --> O
    Q["Device Compatibility<br/>Matrix"] --> O

    style M fill:#fce4ec
    style N fill:#e1f5fe
    style O fill:#e8f5e9
```

`Android.bp` 中的 `vintf_fragments` 指令（如 Lights 和 Vibrator HAL 中所示）使构建系统自动将清单片段安装到正确的位置。在启动时，`libvintf` 会扫描这些目录，并将所有片段合并为一个逻辑上的清单。

这种基于片段的装配有几个优点：

1. **模块化**：每个 HAL 可以提供自己的清单片段，而无需修改集中式文件。
2. **APEX 支持**：APEX 模块可以声明在安装 APEX 时动态添加到清单中的 HAL。
3. **冲突检测**：当两个片段以不兼容的版本声明同一个 HAL 时，`libvintf` 会检测并报告冲突。

### 10.5.7.2 构建时的 VINTF 检查

构建系统在构建期间运行 VINTF 兼容性检查，以便尽早发现问题。使用了两个工具：

**assemble_vintf**（`system/libvintf/assemble_vintf_main.cpp`）：
将清单和矩阵片段组装成完整的文件，检查其格式正确性和内部一致性。

**check_vintf**（`system/libvintf/check_vintf.cpp`）：
验证设备镜像的清单和矩阵是否相互兼容。该工具作为 `make check-vintf` 的一部分运行，并在 VTS 测试期间运行。

```bash
# Build-time check (run automatically during make)
check_vintf \
    --check-compat \
    --device-manifest /vendor/etc/vintf/manifest.xml \
    --framework-matrix /system/etc/vintf/compatibility_matrix.xml
```

如果检查失败，构建会停止，并显示清晰的错误消息，指明哪个 HAL 缺失或版本不兼容。

### 10.5.8 VINTF 与 OTA 更新

VINTF 在 OTA（Over The Air，无线下载）更新中扮演着关键角色。当应用系统分区更新时，更新系统会检查新框架的兼容性矩阵与现有供应商的清单。如果它们不兼容，OTA 将被拒绝。

这就是 Project Treble 独立更新承诺得以实现的原因：只要 VINTF 兼容性检查通过，就可以在不触及供应商分区的情况下更新框架。

```mermaid
sequenceDiagram
    participant OTA as OTA System
    participant New as New Framework Image
    participant Vendor as Existing Vendor Partition

    OTA->>New: Extract framework compatibility matrix
    OTA->>Vendor: Read vendor manifest
    OTA->>OTA: checkCompatibility(matrix, manifest)
    alt Compatible
        OTA->>OTA: Proceed with update
    else Incompatible
        OTA->>OTA: REJECT update
        Note over OTA: "New framework requires HAL X v3,<br/>vendor only provides v1"
    end
```

### 10.5.9 xsdc：为配置文件生成解析器

本节中的清单和兼容性矩阵是 XML 文档，跨越系统/供应商边界的数十个其他配置文件也是如此——例如媒体编解码器列表、apex 信息列表、音频策略配置等。Treble 将每个文件的**模式**（schema）视为一个稳定的接口，这带来了一个实际问题：每个消费者都需要一个与模式保持同步的解析器，而手动编写这些解析器既繁琐又容易导致系统/供应商不一致。`xsdc`（`system/tools/xsdc/`，大约 5K 行 Java 代码生成代码，外加一个小的 `XsdcSupport.h` 运行时头文件）通过将 XSD 模式编译成解析器来解决这个问题，这样模式文件就是唯一的真相来源。

#### xsd_config Soong 规则

`xsdc` 通过 `xsd_config` 模块类型连接到构建系统，该类型在 `system/tools/xsdc/build/xsdc.go` 中注册。消费者将该规则指向一个 `.xsd` 文件，并指定生成的代码应位于的包名：

```
// system/libvintf/xsd/halManifest/Android.bp (excerpt)
xsd_config {
    name: "hal_manifest",
    srcs: ["hal_manifest.xsd"],
    package_name: "hal.manifest",
    api_dir: "schema",
}
```

在构建时，该规则调用 `xsdc` 宿主工具，该工具解析模式并生成解析器。`xsdc.go` 中的 `xsdConfigProperties` 结构体暴露了实际中重要的控制选项：

- `package_name` -- 生成代码的 Java 包名（以及 C++ 命名空间 / 文件主干）。
- `gen_writer` -- 同时生成一个**写入器**（writer），将数据模型序列化回 XML，而不仅仅是读取器。apexd 使用它来生成 `/apex/apex-info-list.xml`。
- `enums_only` / `parser_only`（仅限 C++）-- 拆分输出，使得消费者可以仅依赖枚举转换器，而无需引入 libxml2，从而减少内存占用。
- `tinyxml` -- 生成链接 libtinyxml2 而非 libxml2 的代码，同样是为了减少内存占用。
- `root_elements` -- 将生成限制为特定的根元素，而不是所有可能作为根元素的元素，以删减死代码。
- `nullability` / `boolean_getter` -- 在 Java 端生成 `@NonNull`/`@Nullable` 注解，并选择 `isX()` 与 `getX()` 访问器命名方式。

由于模式是一种 API，`xsd_config` 还会在 `api_dir` 下生成一个 `current.txt`（一个 Treble "ConfigFile as API" 签名，描述见 `system/tools/xsdc/README.md`）。向 XSD 添加一个属性，就会向生成的类中添加一对 `getNumber()`/`setNumber()` 方法，而 `make update-api` 会将该差异记录在 API 文件中——这与第 10.4.9 节中 AIDL 接口所遵循的冻结和审核规则相同，只不过应用到了 XML 模式上。

#### 生成的代码长什么样

`xsdc` 有两个后端，由宿主工具的 `--java` 和 `--cpp` 标志选择（参见 `system/tools/xsdc/src/main/java/com/android/xsdc/Main.java`）：一个 Java 生成器位于 `.../xsdc/java/`，一个 C++ 生成器位于 `.../xsdc/cpp/`。对于每个 `complexType`，它生成一个带有类型化 getter（以及 setter，如果 `gen_writer` 开启）的类；对于每个 `simpleType` 枚举，它生成一个枚举类型以及字符串转换辅助函数。C++ 枚举与微小的运行时头文件 `system/tools/xsdc/utils/include/xsdc/XsdcSupport.h` 协作，该文件定义了 `xsdc_enum_range<Enum>`，以便调用方可以迭代每个枚举值：

```c++
// system/tools/xsdc/utils/include/xsdc/XsdcSupport.h (usage)
for (const auto v : android::xsdc_enum_range<Enum>()) { /* ... */ }
```

生成器会生成 `xsdc_enum_range` 读取的特化，因此这个循环可以工作，而消费者无需维护自己的值列表。

#### 谁在使用它

`xsd_config` 出现在整个代码树的数十个 `Android.bp` 文件中——在平台中执行 `grep -c 'xsd_config {'` 会发现它在 `xsdc` 之外被声明了超过五十次。与本章最相关的消费者是 VINTF 模式：`system/libvintf/xsd/halManifest/` 和 `system/libvintf/xsd/compatibilityMatrix/` 分别定义了 `hal_manifest.xsd` 和 `compatibility_matrix.xsd`，它们是第 10.5.2 节和第 10.5.3 节中展示的清单和矩阵 XML 的正式模式，而生成的解析器则支撑着验证每个设备清单是否符合模式的 VTS 测试。其他重度用户包括 `system/apex/apexd/`（`apex-info-list` 解析器 **和** 用于 `/apex/apex-info-list.xml` 的写入器）、`frameworks/av/media/libstagefright/xmlparser/`（`media_codecs` 模式，为 `MediaCodecsXmlParser` 提供支持）和 `frameworks/av/media/libmedia/xsd/`（`media_profiles` 模式）。在每种情况下，模式都是相同的：`.xsd` 作为契约签入，`xsdc` 将其转换为解析器，没有人需要手动维护可能与模式不一致的 XML 解析代码。
## 10.6 HAL 生命周期（HAL Lifecycle）

### 10.6.1 注册与发现（Registration and Discovery）

HAL 服务经历注册、发现、使用以及可能取消注册的生命周期：

```mermaid
stateDiagram-v2
    [*] --> Starting : init starts service
    Starting --> Registering : Service creates Binder stub
    Registering --> Running : servicemanager accepts registration
    Running --> InUse : Client connects
    InUse --> Running : Client disconnects
    Running --> Dying : Process crashes or exits
    Dying --> Starting : init restarts service

    Registering --> Failed : VINTF check fails
    Failed --> [*] : Service cannot start
```

对于 AIDL HAL，注册接口因语言而异：

**C++（NDK 后端，NDK backend）：**

```c++
// Used by most vendor HAL implementations
AServiceManager_addService(binder.get(), "android.hardware.foo.IFoo/default");
```

**Rust：**

```rust
// Used by Rust HAL implementations
binder::add_service(&service_name, binder_object.as_binder())
    .expect("Failed to register service");
```

**C++（平台后端，platform backend）：**

```c++
// Used by framework-side services (not typical for HALs)
defaultServiceManager()->addService(String16("android.hardware.foo.IFoo/default"),
                                    service);
```

对于 HIDL HAL，注册使用：

```c++
service->registerAsService("default");
```

发现机制遵循类似模式。对于 AIDL：

```c++
// C++ (NDK)
auto binder = AServiceManager_getService("android.hardware.foo.IFoo/default");
auto service = IFoo::fromBinder(ndk::SpAIBinder(binder));

// Rust
let service = binder::get_interface::<dyn IFoo>("android.hardware.foo.IFoo/default")?;

// Java
IFoo service = IFoo.Stub.asInterface(
    ServiceManager.getService("android.hardware.foo.IFoo/default"));
```

对于 HIDL：

```c++
sp<IFoo> service = IFoo::getService("default");
```

### 10.6.2 servicemanager 与 hwservicemanager

Android 为两个时代提供了两个服务管理器：

```mermaid
graph TD
    subgraph "Current Architecture (AIDL HALs)"
        SM["servicemanager<br/>(frameworks/native/cmds/servicemanager/)"]
        SM --> AIDL_HAL["AIDL HAL Services"]
        SM --> FW_SVC["Framework Services<br/>(activity, window, etc.)"]
    end

    subgraph "Legacy Architecture (HIDL HALs)"
        HWSM["hwservicemanager<br/>(system/hwservicemanager/)"]
        HWSM --> HIDL_HAL["HIDL HAL Services"]
    end

    style SM fill:#e8f5e9
    style HWSM fill:#fff3e0
```

| 方面 | servicemanager | hwservicemanager |
|--------|---------------|-----------------|
| 源码（Source） | `frameworks/native/cmds/servicemanager/` | `system/hwservicemanager/` |
| IPC | 标准 Binder | HwBinder |
| 使用者 | AIDL HAL + 框架服务（framework services） | 仅 HIDL HAL |
| VINTF | 检查设备与框架清单（device and framework manifests） | 检查设备清单（device manifest） |
| 状态 | **活跃（Active）** | 已弃用（deprecated，新设备上可能不存在） |
| 命名规范 | `<package>.<interface>/<instance>` | `<package>@<version>::<interface>/<instance>` |

统一到单个 `servicemanager` 是一项重大简化。此前，需要同时发现 AIDL 服务和 HIDL HAL 的框架服务必须与两个不同的服务管理器通信。现在，AIDL HAL 与常规框架服务一同注册，简化了发现过程。

`servicemanager` 在 `frameworks/native/cmds/servicemanager/ServiceManager.cpp` 中执行 VINTF 清单检查。当服务尝试注册时，`servicemanager` 调用 `forEachManifest()` 来验证 HAL 是否已声明：

```c++
// frameworks/native/cmds/servicemanager/ServiceManager.cpp (lines 113-115)

static std::string getNativeInstanceName(
    const vintf::ManifestInstance& instance) {
    return instance.package() + "/" + instance.instance();
}
```

AIDL HAL 在 `servicemanager` 中的服务名格式为：

```
<package>/<instance>
```

例如：

```
android.hardware.light.ILights/default
android.hardware.audio.core.IModule/bluetooth
android.hardware.vibrator.IVibrator/default
```

### 10.6.3 惰性 HAL（Lazy HALs）

并非所有 HAL 服务都需要持续运行。设备可能拥有仅偶尔使用到的硬件（如指纹传感器或红外发射器）。为这些硬件持续运行 HAL 服务会浪费内存。

**惰性 HAL** 是指在客户端请求时按需启动，并在没有客户端连接时关闭的服务。这是一项显著的内存优化——每个空闲的 HAL 进程就要消耗数兆字节 RAM。

对于 HIDL HAL，惰性支持实现在 `system/libhidl/transport/HidlLazyUtils.cpp` 中。`LazyServiceRegistrar` 类（第 280-305 行）提供了注册机制：

```c++
// system/libhidl/transport/HidlLazyUtils.cpp (lines 280-305)

LazyServiceRegistrar::LazyServiceRegistrar() {
    mImpl = std::make_shared<details::LazyServiceRegistrarImpl>();
}

LazyServiceRegistrar& LazyServiceRegistrar::getInstance() {
    static auto registrarInstance = new LazyServiceRegistrar();
    return *registrarInstance;
}

status_t LazyServiceRegistrar::registerService(
    const sp<::android::hidl::base::V1_0::IBase>& service,
    const std::string& name) {
    return mImpl->registerService(service, name);
}

bool LazyServiceRegistrar::tryUnregister() {
    return mImpl->tryUnregister();
}

void LazyServiceRegistrar::reRegister() {
    mImpl->reRegister();
}
```

核心机制是一个 `ClientCounterCallback`（第 35-95 行），它接收来自 hwservicemanager 的客户端连接或断开通知：

```c++
// system/libhidl/transport/HidlLazyUtils.cpp (lines 157-191)

Return<void> ClientCounterCallback::onClients(
    const sp<::android::hidl::base::V1_0::IBase>& service, bool clients) {
    std::lock_guard<std::mutex> lock(mMutex);
    Service& registered = assertRegisteredServiceLocked(service);
    // ...
    registered.clients = clients;

    size_t numWithClients = 0;
    for (const Service& registered : mRegisteredServices) {
        if (registered.clients) numWithClients++;
    }

    LOG(INFO) << "Process has " << numWithClients << " (of "
              << mRegisteredServices.size() << " available) client(s)";

    // If no clients for any service, try to shut down
    if (!handledInCallback && numWithClients == 0) {
        tryShutdownLocked();
    }
    return Status::ok();
}
```

当 `tryShutdownLocked()` 判断没有客户端剩余时，它会注销所有服务并退出：

```c++
// system/libhidl/transport/HidlLazyUtils.cpp (lines 231-243)

void ClientCounterCallback::tryShutdownLocked() {
    LOG(INFO) << "Trying to exit HAL. No clients in use for any service.";

    if (tryUnregisterLocked()) {
        LOG(INFO) << "Unregistered all clients and exiting";
        exit(EXIT_SUCCESS);
    }

    // If we failed to unregister some services, re-register them
    // to maintain consistency
    reRegisterLocked();
}
```

对于 AIDL HAL，存在相同的模式，但使用的是 `libbinder` 中的标准 `LazyServiceRegistrar`。

惰性 HAL 生命周期：

```mermaid
sequenceDiagram
    participant Init as init
    participant SM as servicemanager
    participant HAL as HAL Process
    participant Client as Framework Client

    Note over Init: init knows HAL is "lazy"<br/>(interface_start in AIDL manifest)

    Client->>SM: getService("android.hardware.foo.IFoo/default")
    SM->>SM: Service not registered
    SM->>Init: Request start of HAL service
    Init->>HAL: Start process
    HAL->>SM: LazyServiceRegistrar::registerService()
    SM-->>Client: Binder proxy

    Client->>HAL: method calls

    Note over Client: Client disconnects

    SM->>HAL: onClients(false)
    HAL->>HAL: numWithClients == 0
    HAL->>SM: tryUnregister()
    HAL->>HAL: exit(EXIT_SUCCESS)

    Note over HAL: Process exits, memory freed

    Client->>SM: getService("android.hardware.foo.IFoo/default")
    SM->>Init: Request start again
    Init->>HAL: Start process again
```

### 10.6.3.1 AIDL 的惰性 HAL

对于 AIDL HAL，惰性注册模式更简单。框架的 `libbinder` 提供了 `LazyServiceRegistrar`：

```c++
#include <binder/LazyServiceRegistrar.h>

int main() {
    ABinderProcess_setThreadPoolMaxThreadCount(0);

    auto greeting = ndk::SharedRefBase::make<Greeting>();

    auto lazyRegistrar = android::binder::LazyServiceRegistrar::getInstance();
    lazyRegistrar.registerService(
        greeting->asBinder().get(),
        "android.hardware.greeting.IGreeting/default");

    ABinderProcess_joinThreadPool();
    return EXIT_FAILURE;
}
```

惰性 HAL 的 `init.rc` 使用 `interface` 声明来告诉 init 要监控哪些服务名：

```
service vendor.greeting-lazy /vendor/bin/hw/android.hardware.greeting-service.lazy
    interface aidl android.hardware.greeting.IGreeting/default
    class hal
    user nobody
    group nobody
    disabled  # Not started at boot!
    oneshot   # Don't auto-restart
```

`disabled` 关键字意味着 init 在启动时不会启动此服务。当客户端调用 `AServiceManager_waitForService()` 或 `AServiceManager_getService()` 时，servicemanager 会要求 init 启动该服务。`interface aidl` 声明告诉 init 哪个 AIDL 服务名映射到此 init 服务。

惰性 AIDL HAL 的生命周期：

1. 设备启动——惰性 HAL 服务 不 启动。
2. 客户端向 servicemanager 请求该服务。
3. servicemanager 告知 init 启动该服务。
4. init 启动 HAL 进程。
5. HAL 使用 LazyServiceRegistrar 注册。
6. LazyServiceRegistrar 向 servicemanager 注册并请求客户端计数通知。
7. 客户端获取 Binder 代理（Binder proxy）并使用 HAL。
8. 客户端断开连接（Binder 引用计数降为零）。
9. servicemanager 通知 LazyServiceRegistrar 客户端计数为零。
10. LazyServiceRegistrar 注销服务并调用 `exit()`。
11. 进程消失，内存释放。

### 10.6.4 init.rc 中的 HAL 进程生命周期

HAL 服务由 Android 的 init 系统启动。`init.rc` 中的服务定义控制安全性、优先级和重启行为。

一个典型的 HAL 服务定义：

```
service vendor.light-default /vendor/bin/hw/android.hardware.lights-service.example
    class hal
    user nobody
    group nobody
    shutdown critical
```

关键指令：

| 指令 | 含义 |
|-----------|---------|
| `class hal` | 将此服务与其他 HAL 归为一组；所有服务一起启动 |
| `user nobody` | 以非特权用户运行（最小权限原则） |
| `group nobody` | 最小的组成员资格 |
| `shutdown critical` | 在关机过程中必须是最后一批停止的服务 |
| `capabilities` | 授予进程的 Linux 能力（Linux capabilities） |
| `rlimit rtprio` | 最大实时调度优先级 |
| `ioprio` | I/O 调度类和优先级 |
| `task_profiles` | CPU 调度的 CGroup 配置 |
| `onrestart restart <service>` | 若此 HAL 崩溃则级联重启 |

对于对延迟敏感的 HAL（如音频），`init.rc` 包含提升的权限：

```
# From audio HAL init.rc
service vendor.audio-hal-aidl ...
    class hal
    user audioserver
    group audio camera drmrpc inet media mediadrm net_bt net_bt_admin net_bw_acct wakelock context_hub
    capabilities BLOCK_SUSPEND SYS_NICE
    rlimit rtprio 10 10
    ioprio rt 4
    task_profiles ProcessCapacityHigh HighPerformance
    onrestart restart audioserver
```

### 10.6.5 死亡接收者与恢复（Death Recipients and Recovery）

当 HAL 进程崩溃时，客户端需要知道以便从容恢复。HIDL 和 AIDL 均提供死亡通知机制。

在 HIDL 中，死亡接收者内置于 IBase：

```
// From IBase.hal (lines 87-97)

linkToDeath(death_recipient recipient, uint64_t cookie)
    generates (bool success);

unlinkToDeath(death_recipient recipient) generates (bool success);
```

在 AIDL 中，Binder 框架提供了等效的死亡通知：

```c++
// C++ (NDK)
AIBinder_DeathRecipient* deathRecipient =
    AIBinder_DeathRecipient_new(onServiceDied);
AIBinder_linkToDeath(binder, deathRecipient, cookie);

// Rust
binder.link_to_death(&mut death_recipient)?;

// Java
binder.linkToDeath(deathRecipient, 0);
```

当 HAL 崩溃时，init（启动它的系统）会自动重启该服务。`init.rc` 中的 `onrestart` 指令确保相关服务也会被重启。例如，如果音频 HAL 崩溃，音频服务器会被重歇以重建其 HAL 连接。

### 10.6.5.1 死亡通知实践

以下是一个框架服务处理 HAL 死亡的具体示例。考虑 system_server 中的 Light 服务：

```java
// Simplified Java client with death handling
public class LightService {
    private ILights mLights;
    private final IBinder.DeathRecipient mDeathRecipient = () -> {
        Log.w(TAG, "Lights HAL died, reconnecting...");
        synchronized (this) {
            mLights = null;
        }
        connectToHal();  // Attempt to reconnect
    };

    private void connectToHal() {
        IBinder binder = ServiceManager.getService(
            "android.hardware.light.ILights/default");
        if (binder != null) {
            try {
                binder.linkToDeath(mDeathRecipient, 0);
                synchronized (this) {
                    mLights = ILights.Stub.asInterface(binder);
                }
            } catch (RemoteException e) {
                Log.e(TAG, "Failed to link to death", e);
            }
        }
    }
}
```

死亡通知模式确保：

1. 框架立即检测到 HAL 崩溃（通过 Binder 内核驱动死亡通知，而非轮询）。
2. 框架将失效的引用置空，防止在死亡后使用。
3. 当 init 重启 HAL 时，框架可以尝试重新连接。
4. 正在进行的 Binder 调用以 `DeadObjectException` 优雅失败。

```mermaid
sequenceDiagram
    participant FW as Framework Client
    participant SM as servicemanager
    participant HAL as HAL Process
    participant Kernel as Binder Kernel Driver
    participant Init as init

    FW->>HAL: linkToDeath(deathRecipient)
    FW->>HAL: Normal method calls...

    Note over HAL: HAL process crashes!
    HAL->>Kernel: Process exits
    Kernel->>FW: Death notification
    FW->>FW: mDeathRecipient.binderDied()
    FW->>FW: Nullify reference, log warning

    Kernel->>Init: Process terminated
    Init->>HAL: Restart service (oneshot/restart)
    HAL->>SM: Re-register service

    FW->>SM: getService() (reconnect)
    SM-->>FW: New Binder proxy
    FW->>HAL: linkToDeath(deathRecipient)
    FW->>HAL: Resume normal operations
```

### 10.6.5.2 SELinux 与 HAL 服务

SELinux 在 HAL 服务安全中扮演关键角色。每个 HAL 服务运行在特定的 SELinux 域（domain）中，策略控制如下：

1. **服务注册**：`service_manager_type` 上的 `add` 权限控制哪些域可以注册哪些服务名。

2. **服务查找**：`find` 权限控制哪些域可以发现哪些服务。

3. **Binder 通信**：`call` 权限控制哪些域可以向其他域发送 Binder 事务。

4. **硬件访问**：文件访问规则控制哪些域可以读写设备节点（如 `/dev/lights`、`/sys/class/leds/`）。

一个典型的 HAL 服务 SELinux 策略包括：

```
# Type declarations
type hal_greeting_default, domain;
type hal_greeting_default_exec, exec_type, vendor_file_type, file_type;

# Service registration
allow hal_greeting_default greeting_service:service_manager add;

# Allow clients to find the service
allow system_server greeting_service:service_manager find;

# Allow Binder communication
binder_call(system_server, hal_greeting_default)
binder_call(hal_greeting_default, system_server)

# Hardware access (if needed)
allow hal_greeting_default sysfs_greeting:file { read write };
```

如果没有正确的 SELinux 策略，HAL 服务将会：

- 在注册时静默失败（AVC 拒绝记录记录在 `dmesg` 中）
- 即使已注册，对客户端也不可见
- 尝试访问硬件设备节点时崩溃

调试 SELinux 问题：

```bash
# Check for AVC denials
adb shell dmesg | grep "avc: denied"

# Generate policy from denials (development only!)
adb shell dmesg | audit2allow
```

### 10.6.6 HAL 客户端访问模式

访问 HAL 服务有三种常见模式：

**模式 1：获取并持有（最常用）**

客户端在启动时获取 HAL 的引用，并在进程的整个生命周期内持有它。

```c++
// Obtained once during initialization
auto service = IFoo::fromBinder(
    ndk::SpAIBinder(AServiceManager_waitForService(
        "android.hardware.foo.IFoo/default")));
// Used throughout the process lifetime
service->doSomething();
```

`AServiceManager_waitForService` 会阻塞直到服务可用，这适用于在引导期间启动的系统服务。

**模式 2：按需获取**

客户端仅在需要时获取 HAL 的引用，并在使用完毕后释放。这与惰性 HAL 模式配合良好。

```c++
void doOperation() {
    auto service = IFoo::fromBinder(
        ndk::SpAIBinder(AServiceManager_checkService(
            "android.hardware.foo.IFoo/default")));
    if (service == nullptr) {
        // Service not available
        return;
    }
    service->doSomething();
    // service reference released when function returns
}
```

`AServiceManager_checkService` 立即返回，如果服务当前未注册则返回 `nullptr`。

**模式 3：基于通知**

客户端注册监听器，当服务变为可用时接收通知。

```c++
AServiceManager_registerForServiceNotifications(
    "android.hardware.foo.IFoo/default",
    [](const char* instance, AIBinder* binder) {
        auto service = IFoo::fromBinder(ndk::SpAIBinder(binder));
        // Service is now available, begin using it
    });
```

---
## 10.7 Android 17 中的新 HAL 层面

每个版本都会增加少量HAL包，Android 17的新增内容值得单独一节，因为它们展示了平台的发展方向：设备端运动智能、一流的NPU契约，以及一系列运行在TEE内且只能从受保护的虚拟机访问的“可信HAL”。所有这些接口都是AIDL的 `@VintfStability` 接口——这里完全没有HIDL——并且它们都（作为可选）列在Android 17框架兼容性矩阵（FCM）
`hardware/interfaces/compatibility_matrices/compatibility_matrix.202604.xml`中。

### 10.7.1 运动上下文HAL

`android.hardware.motioncontext` 是一个卸载的运动分类服务。客户端订阅粗粒度的运动信号（步行、在车内、静止等），HAL从低功耗岛上交付事件，而不必为每次采样唤醒应用处理器。根接口非常小巧——它是一个工厂，为每个客户端返回一个单独的对象：

```java
// hardware/interfaces/motioncontext/aidl/android/hardware/motioncontext/IMotionContext.aidl (lines 28-44)

@VintfStability
interface IMotionContext {
    IMotionContextClient registerClient(in IMotionContextCallback callback);
}
```

支持的类型位于同一个包中：
`IMotionContextClient`（用于配置订阅的每客户端句柄）、
`IMotionContextCallback`（事件接收器），以及数据可打包类
`MotionEvent`、`MotionState`、`MotionSubscription`、`EventDeliveryReason`和
`ErrorCode`。客户端可以为订阅附加一个“停留时间”，以便HAL在卸载引擎上过滤瞬时事件，这正是其核心价值：客户端获得完整运动信号套件的优势，同时保持应用处理器处于休眠状态。

位于
`hardware/interfaces/motioncontext/aidl/default/`的参考实现注册了一个
`default`实例。其 `init` 服务定义将守护进程作为
`context_hub`用户运行，将其绑定到拥有Context Hub HAL的同一低功耗子系统：

```
# hardware/interfaces/motioncontext/aidl/default/motioncontext-service-default.rc

service vendor.motioncontext-default /vendor/bin/hw/android.hardware.motioncontext-service.default
    class hal
    user context_hub
    group context_hub
```

该接口冻结在版本1
(`hardware/interfaces/motioncontext/aidl/aidl_api/android.hardware.motioncontext/1/`)。
在Android 17矩阵中，它作为一个可选的 `aidl` HAL出现，固定为
`<version>1</version>`，并带有一个 `default` 实例。

### 10.7.2 NPU HAL

`android.hardware.npu` 标准化了平台告诉神经网络处理单元（NPU）哪些工作负载重要的方式。它不是推理API——推理仍然是
`android.hardware.neuralnetworks`——而是一个*调度*契约。框架向NPU提供一组基于UID的优先级，以便硬件能够在后台工作之前运行高优先级工作：

```java
// hardware/interfaces/npu/aidl/android/hardware/npu/IScheduling.aidl (lines 35-67)

@VintfStability
interface IScheduling {
    void setSchedulingConfigs(in SchedulingConfig[] schedulingConfigs);
    void updateSchedulingConfigs(in SchedulingConfig[] configs);
    void setCallback(in @nullable ISchedulingCallback callback);
}
```

每个 `SchedulingConfig` 携带一个Linux `uid`、一个范围在
`MIN_PRIORITY = 0`（最高）到 `MAX_PRIORITY = 1000`（最低）之间的 `priority`，以及两个策略布尔值——
`hasDirectAccess`（此UID是否可以直接向NPU提交工作？）
和 `canAttributeOtherUid`（它是否可以将工作计费到其他UID？），这些定义在
`hardware/interfaces/npu/aidl/android/hardware/npu/SchedulingConfig.aidl`
（第24-54行）中。 `ISchedulingCallback` 允许NPU使用同包中的 `WorkInfo`、`StartReason`、`EndReason`和 `Uuid` 可打包类将调度决策回报回来。

对于平台故事而言，值得注目的是NPU HAL的交付方式。它的
`aidl_interface` 模块在 `hardware/interfaces/npu/aidl/Android.bp` 中将Java和NDK后端标记为
`apex_available`，适用于 `//apex_available:platform` 和
`com.android.npumanager`，并且 `min_sdk_version: "36"`。换句话说，NPU HAL契约是为NPU管理器APEX——一个主线风格的更新模块——打包的，而不是永久地烘培在系统镜像中。在Android 17矩阵中，该HAL作为可选的 `aidl` HAL列出，版本为 `<version>1</version>`，带有一个 `default` 实例。

### 10.7.3 可信HAL家族：security/see

最大的新集群是 `hardware/interfaces/security/see/`——"see"代表
*安全嵌入式环境（SEE）*。这些是**可信HAL**：其实现驻留在TEE（可信执行环境）中的AIDL接口，并且对Android**受保护的虚拟机（protected VM，pVM）**可用。该目录自己的README文档明确陈述了这一规则：

> 此目录包含的是在TEE中实现并对Android受保护虚拟机可用的服务的AIDL接口定义。
> (`hardware/interfaces/security/see/README.md`)

该家族包含几个独立的HAL：

| 包名 | 根接口 | 用途 |
|---------|---------------|---------|
| `android.hardware.security.see.hwcrypto` | `IHwCryptoKey` | 基于DICE的密钥派生和批量加密命令列表，全部在安全环境内进行 |
| `android.hardware.security.see.storage` | `ISecureStorage` | 面向可信服务的防篡改、防回滚文件系统 |
| `android.hardware.security.see.authmgr` | `IAuthMgrAuthorization` | 在客户端访问可信服务之前，将pVM的AuthMgr前端认证到TEE端后端 |
| `android.hardware.security.see.devicestate` | `IDeviceState` | 将安全的设备状态（例如启动/锁定状态）暴露给可信代码 |
| `android.hardware.security.see.hdcp` | `IHdcpAuthControl` | 用于受保护媒体路径的HDCP认证控制 |
| `android.hardware.security.see.ext` | `ITrustedHalExt` | 每个可信HAL根绑定器上必需的、*非*VINTF稳定的扩展 |

HwCrypto HAL是主力。它的README
(`hardware/interfaces/security/see/hwcrypto/aidl/README.md`) 描述了基于设备身份组合引擎（DICE）的密钥派生（密钥在密码学上与设备身份和调用者的软件版本绑定）、密钥材料永不离开安全环境的不透明密钥（`IOpaqueKey`）、在一次IPC中执行一系列加密操作的命令列表接口，以及将密钥使用限制到特定内存区域（例如可信视频缓冲区）的 `ProtectionId` 范围密钥。入口点是 `IHwCryptoKey`
(`hardware/interfaces/security/see/hwcrypto/aidl/android/hardware/security/see/hwcrypto/IHwCryptoKey.aidl`)。

AuthMgr HAL是守门员。`IAuthMgrAuthorization`
(`hardware/interfaces/security/see/authmgr/aidl/android/hardware/security/see/authmgr/IAuthMgrAuthorization.aidl`)
运行一个两阶段协议：第一阶段通过验证对后端颁发的挑战的签名来将AuthMgr前端（在pVM内运行）认证到AuthMgr后端（在TEE中），签名使用的密钥从经过验证的DICE证书链中恢复，同时实施回滚保护；然后第二阶段授权该pVM中的各个客户端访问可信服务。这就是为什么该包中的数据类型都是DICE产物——`DiceLeafArtifacts`、
`DiceChainEntry`、`DicePolicy`、`ExplicitKeyDiceCertChain` 和
`SignedConnectionRequest`。

`ITrustedHalExt` 要求是一个巧妙的VTS挂接点。每个顶级可信HAL必须在其根绑定器上添加 `ITrustedHalExt`
(`hardware/interfaces/security/see/ext/aidl/android/hardware/security/see/ext/ITrustedHalExt.aidl`)
作为扩展。接口体是空的——它的存在仅仅是为了让VTS能够确认暴露可信HAL的绑定器库是在正确的*厂商*稳定性保证下构建的。故意地，此扩展*不是*VINTF稳定的，这正是整个测试：一个正确构建的可信绑定器可以携带它，而一个错误构建的则不能。

### 10.7.4 exclusive-to="virtual-machine" 与VINTF图景

可信HAL引入了一个本章之前不需要的VINTF概念：一个完全无法从Android宿主机访问的HAL。在Android 17矩阵中，三个 `security.see` 条目带有一个新的属性：

```xml
<!-- hardware/interfaces/compatibility_matrices/compatibility_matrix.202604.xml (security.see.storage stanza) -->
<hal format="aidl" exclusive-to="virtual-machine">
    <name>android.hardware.security.see.storage</name>
    <version>1</version>
    <interface>
        <name>ISecureStorage</name>
        <instance>default</instance>
    </interface>
</hal>
```

`exclusive-to` 属性由 `system/libvintf/include/vintf/ExclusiveTo.h`（第26-40行）中的 `ExclusiveTo` 枚举支持，该枚举恰好有两个值：`EMPTY`（默认——正常的宿主机可访问服务）和 `VM`，序列化为字符串 `"virtual-machine"`。其注释即是契约：一个 `VM` 专属的服务是“设备上虚拟机内进程专属”，并且“宿主机进程无权访问这些服务。” VINTF通过在 `system/libvintf/` 中的清单和矩阵匹配传递 `ExclusiveTo`（它出现在 `HalManifest`、`ManifestHal`、`CompatibilityMatrix`、`MatrixHal` 以及实例类中），因此一个声明为 `exclusive-to="virtual-machine"` 的可信HAL是与pVM清单匹配，而非宿主机清单。`devicestate`、`storage` 和 `authmgr` 都被这样标记；`hwcrypto` 则不是，因为它也可以从宿主机访问。

此图展示了每个新HAL相对于宿主操作系统、一个受保护虚拟机和TEE的位置。

```mermaid
graph TD
    subgraph "Application Processor (Android host)"
        APP["App / framework"]
        MC["motioncontext HAL<br/>(user context_hub)"]
        NPU["npu HAL<br/>(IScheduling, NPU Manager APEX)"]
        HWC["security.see.hwcrypto<br/>(IHwCryptoKey, host-reachable)"]
        APP --> MC
        APP --> NPU
        APP --> HWC
    end

    subgraph "Protected VM (pVM)"
        FE["AuthMgr frontend"]
        TS["Trusted-service clients"]
    end

    subgraph "TEE (Trusted Execution Environment)"
        BE["AuthMgr backend<br/>(IAuthMgrAuthorization)"]
        SS["security.see.storage<br/>(ISecureStorage)"]
        DS["security.see.devicestate<br/>(IDeviceState)"]
    end

    FE -->|"DICE-authenticated channel"| BE
    TS -->|"exclusive-to=virtual-machine"| SS
    TS -->|"exclusive-to=virtual-machine"| DS
    HWC -.->|"keys live in"| BE

    style SS fill:#e8f5e9
    style DS fill:#e8f5e9
    style BE fill:#fff3e0
```

### 10.7.5 202704矩阵与下一版本预置模式

虽然Android 17的目标FCM级别是202604，但同一源码树已经携带了
`hardware/interfaces/compatibility_matrices/compatibility_matrix.202704.xml`，
其根元素声明的 `level="202704"`。根据 `system/libvintf/include/vintf/Level.h`（第48行）中的 `Level` 枚举，202704是 `Level::D`，`analyze_matrix.cpp` 将其打印为 "Android 18 (D)"。这是AOSP的标准预置模式：下一版本的兼容性矩阵会被提交到当前树中（它于2026年被添加），以便HAL所有者在当前版本还在发布时就能为即将到来的版本注册新的版本要求。本节中的新HAL同时出现在202604和202704矩阵中，因此采用这些HAL的设备也能向前兼容下一级别。

```mermaid
flowchart LR
    A["compatibility_matrix.202404.xml<br/>Level V (Android 15)"] --> B["compatibility_matrix.202504.xml<br/>Level B (Android 16)"]
    B --> C["compatibility_matrix.202604.xml<br/>Level C (Android 17, target)"]
    C --> D["compatibility_matrix.202704.xml<br/>Level D (Android 18, staged)"]

    style C fill:#e8f5e9
    style D fill:#fff3e0
```

---
## 10.8 动手试一试：编写一个最小的 AIDL HAL

本节我们将从零开始编写一个完整的 AIDL HAL：接口定义、C++ 与 Rust 两种实现、VINTF 清单（VINTF Manifest）、init.rc、构建规则以及客户端。我们将创建一个简单的“Greeting” HAL，用于演示本章涵盖的所有概念。

### 10.8.1 步骤 1：定义 AIDL 接口

创建目录结构：

```
hardware/interfaces/greeting/
└── aidl/
    └── android/
        └── hardware/
            └── greeting/
                ├── IGreeting.aidl
                └── GreetingResponse.aidl
```

首先定义接口类型。一个响应 Parcelable（可打包对象）：

```
// hardware/interfaces/greeting/aidl/android/hardware/greeting/GreetingResponse.aidl
package android.hardware.greeting;

@VintfStability
parcelable GreetingResponse {
    String greeting;
    int length;
}
```

然后是主接口：

```
// hardware/interfaces/greeting/aidl/android/hardware/greeting/IGreeting.aidl
package android.hardware.greeting;

import android.hardware.greeting.GreetingResponse;

@VintfStability
interface IGreeting {
    GreetingResponse greet(in String name);

    int close();

    const int MAX_NAME_LENGTH = 100;
}
```

要点观察：

- 接口和 Parcelable 上的 `@VintfStability` 注解将它们标记为 HAL 类型，这些类型在发布之前必须冻结版本。
- `String name` 参数上的 `in` 关键字表示该参数仅用于输入（由调用方提供）。AIDL 也支持 `out`（由服务端填充）和 `inout`（双向）。
- 错误报告使用 `ServiceSpecificException`，它映射到 Binder 协议中的 `EX_SERVICE_SPECIFIC`。

### 10.8.2 步骤 2：创建构建定义

```
// hardware/interfaces/greeting/aidl/android/hardware/greeting/Android.bp
aidl_interface {
    name: "android.hardware.greeting",
    vendor_available: true,
    srcs: ["android/hardware/greeting/*.aidl"],
    stability: "vintf",
    owner: "you",
    versions_with_info: [
        {
            version: "1",
            frozen: false,  // Will be set to true when version 1 is frozen
        },
    ],
    backend: {
        java: { enabled: true },
        cpp: { enabled: true },
        ndk: { enabled: true },
        rust: { enabled: true },
    },
}
```

这会为所有四种后端（backend）生成库：

- `android.hardware.greeting-V1-java`
- `android.hardware.greeting-V1-cpp`
- `android.hardware.greeting-V1-ndk`
- `android.hardware.greeting-V1-rust`

### 10.8.3 步骤 3：用 C++ 实现 HAL（NDK 后端）

对于 C++ 供应商 HAL 实现，推荐使用 NDK 后端。

**Greeting.h:**

```cpp
// hardware/interfaces/greeting/service/Greeting.h
#pragma once

#include <aidl/android/hardware/greeting/BnGreeting.h>
#include <android/binder_auto_utils.h>
#include <string>

namespace aidl::android::hardware::greeting {

class Greeting : public BnGreeting {
public:
    ndk::ScopedAStatus greet(const std::string& in_name,
                             GreetingResponse* _aidl_return) override;

    ndk::ScopedAStatus close(int32_t* _aidl_return) override;
};

}  // namespace aidl::android::hardware::greeting
```

**Greeting.cpp:**

```cpp
// hardware/interfaces/greeting/service/Greeting.cpp
#include "Greeting.h"
#include <android/binder_auto_utils.h>
#include <sstream>

namespace aidl::android::hardware::greeting {

ndk::ScopedAStatus Greeting::greet(const std::string& in_name,
                                   GreetingResponse* _aidl_return) {
    if (in_name.empty()) {
        return ndk::ScopedAStatus::fromServiceSpecificErrorWithMessage(
            -1, "Name must not be empty");
    }

    if (in_name.length() > IGrEeting::MAX_NAME_LENGTH) {
        return ndk::ScopedAStatus::fromServiceSpecificErrorWithMessage(
            -2, "Name too long (max " +
                std::to_string(IGrEeting::MAX_NAME_LENGTH) + " chars)");
    }

    std::ostringstream oss;
    oss << "Hello, " << in_name << "! Welcome to Android HAL.";

    _aidl_return->greeting = oss.str();
    _aidl_return->length = _aidl_return->greeting.length();

    return ndk::ScopedAStatus::ok();
}

ndk::ScopedAStatus Greeting::close(int32_t* _aidl_return) {
    *_aidl_return = 0;
    return ndk::ScopedAStatus::ok();
}

}  // namespace aidl::android::hardware::greeting
```

**main.cpp:**

```cpp
// hardware/interfaces/greeting/service/main.cpp
#include "Greeting.h"
#include <android/binder_manager.h>
#include <android/binder_process.h>

using aidl::android::hardware::greeting::Greeting;

int main() {
    ABinderProcess_setThreadPoolMaxThreadCount(1);

    std::shared_ptr<Greeting> greeting = ndk::SharedRefBase::make<Greeting>();

    const std::string instance = "default";
    const std::string fqname =
        std::string(Greeting::descriptor) + "/" + instance;

    binder_status_t status =
        AServiceManager_addService(greeting->asBinder().get(), fqname.c_str());

    if (status != STATUS_OK) {
        ALOGE("Failed to register service: %s", fqname.c_str());
        return 1;
    }

    ALOGI("Greeting HAL registered as: %s", fqname.c_str());
    ABinderProcess_joinThreadPool();
    return 0;
}
```

**实现的 Android.bp：**

```
// hardware/interfaces/greeting/service/Android.bp
cc_binary {
    name: "android.hardware.greeting-service",
    vendor: true,
    relative_install_path: "hw",
    init_rc: ["android.hardware.greeting-service.rc"],
    vintf_fragments: ["android.hardware.greeting-service.xml"],
    srcs: [
        "main.cpp",
        "Greeting.cpp",
    ],
    shared_libs: [
        "libbase",
        "libbinder_ndk",
    ],
    static_libs: [
        "android.hardware.greeting-V1-ndk",
    ],
}
```

关键构建标志：

- `vendor: true` — 安装到 `/vendor/bin/hw/`。
- `relative_install_path: "hw"` — HAL 二进制文件的标准子目录。
- `init_rc` — 自动安装 init.rc 文件。
- `vintf_fragments` — 自动安装 VINTF 清单片段。
- `static_libs` 包含生成的 NDK 接口库。

### 10.8.4 步骤 4：用 Rust 实现 HAL

用 Rust 实现的备选方案（如 Lights HAL 所示）：

**main.rs:**

```rust
// hardware/interfaces/greeting/service-rust/main.rs
use binder::{self, BinderFeatures, Interface};
use greeting::binder::android::hardware::greeting::{
    GreetingResponse, IGREeting,
};

struct GreetingService;

impl IGREeting for GreetingService {
    fn greet(&self, name: &str) -> binder::Result<GreetingResponse> {
        if name.is_empty() {
            return Err(binder::Status::new_service_specific_error(
                -1,
                "Name must not be empty",
            ));
        }

        let max_len = <Self as IGREeting>::MAX_NAME_LENGTH as usize;
        if name.len() > max_len {
            return Err(binder::Status::new_service_specific_error(
                -2,
                &format!("Name too long (max {} chars)", max_len),
            ));
        }

        let greeting =
            format!("Hello, {}! Welcome to Android HAL.", name);
        let length = greeting.len() as i32;

        Ok(GreetingResponse { greeting, length })
    }

    fn close(&self) -> binder::Result<i32> {
        Ok(0)
    }
}

fn main() {
    binder::ProcessState::start_thread_pool();
    let service = GreetingService;
    let binder = service.as_binder();
    binder::add_service("android.hardware.greeting.IGREeting/default", &binder)
        .expect("Failed to register service");
    binder::ProcessState::join_thread_pool();
}
```

**Rust 实现的 Android.bp：**

```
// hardware/interfaces/greeting/service-rust/Android.bp
rust_binary {
    name: "android.hardware.greeting-service-rust",
    vendor: true,
    relative_install_path: "hw",
    init_rc: ["android.hardware.greeting-service-rust.rc"],
    vintf_fragments: ["android.hardware.greeting-service.xml"],
    srcs: ["main.rs"],
    edition: "2021",
    rustlibs: [
        "android.hardware.greeting-V1-rust",
        "libbinder_rs",
        "libutils",
    ],
}
```

### 10.8.5 步骤 5：编写 VINTF 清单片段

```
<!-- hardware/interfaces/greeting/service/android.hardware.greeting-service.xml -->
<manifest version="1.0" type="device">
    <hal format="aidl">
        <name>android.hardware.greeting</name>
        <version>1</version>
        <fqname>IGrEeting/default</fqname>
    </hal>
</manifest>
```

该片段会在构建时（通过 `Android.bp` 中的 `vintf_fragments` 指令）自动合并到设备的 VINTF 清单中。

片段声明：

- **format**： “aidl”（而非 “hidl”）
- **name**： AIDL 包的名称
- **version**： 此实现所提供的已冻结 API 版本
- **fqname**： `InterfaceName/instance`

### 10.8.6 步骤 6：编写 init.rc 服务定义

```
# hardware/interfaces/greeting/service/android.hardware.greeting-service.rc
service vendor.greeting /vendor/bin/hw/android.hardware.greeting-service
    class hal
    user nobody
    group nobody
    shutdown critical
```

对于这样一个简单的 HAL，最小配置就已足够：

- `class hal` 确保它与其他 HAL 服务一同启动。
- `user nobody` / `group nobody` 遵循最小权限原则。
- `shutdown critical` 确保有序关机。

如果 HAL 需要额外的权限，可以通过如下方式添加：

```
    # Additional groups if needed
    group nobody system
```

### 10.8.7 步骤 7：编写客户端

**C++ 客户端（NDK）：**

```cpp
// test-client.cpp
#include <aidl/android/hardware/greeting/IGREeting.h>
#include <android/binder_manager.h>
#include <iostream>

using aidl::android::hardware::greeting::IGREeting;
using aidl::android::hardware::greeting::GreetingResponse;
using ndk::SpAIBinder;

int main() {
    SpAIBinder binder = AServiceManager_checkService(
        "android.hardware.greeting.IGREeting/default");
    if (binder == nullptr) {
        std::cerr << "Service not found!" << std::endl;
        return 1;
    }

    auto greeting = IGREeting::fromBinder(binder);
    if (greeting == nullptr) {
        std::cerr << "Failed to get interface!" << std::endl;
        return 1;
    }

    GreetingResponse response;
    ndk::ScopedAStatus status = greeting->greet("Android", &response);
    if (status.isOk()) {
        std::cout << "Greeting: " << response.greeting << std::endl;
        std::cout << "Length: " << response.length << std::endl;
    } else {
        std::cerr << "Error: " << status.getStatus() << std::endl;
    }

    int32_t result;
    greeting->close(&result);
    return 0;
}
```

**Rust 客户端：**

```rust
// test-client.rs
use greeting::binder::android::hardware::greeting::{IGREeting, GreetingResponse};

fn main() {
    let service = binder::get_interface::<dyn IGREeting>(
        "android.hardware.greeting.IGREeting/default")
        .expect("Service not found");

    match service.greet("Android") {
        Ok(response) => {
            println!("Greeting: {}", response.greeting);
            println!("Length: {}", response.length);
        }
        Err(e) => eprintln!("Error: {}", e),
    }

    service.close().expect("Close failed");
}
```

### 10.8.8 步骤 8：构建与测试

**构建 HAL：**

```bash
m android.hardware.greeting-service
```

**在设备上部署并测试：**

```bash
adb root
adb remount
adb push $ANDROID_PRODUCT_OUT/vendor/bin/hw/android.hardware.greeting-service \
         /vendor/bin/hw/
adb reboot
```

**预期输出：**

```
# After reboot, the service should be running
adb shell ps -A | grep greeting
system         8842     1  10876  7148 0                   0 S vendor.greeting

# Test with dumpsys
adb shell dumpsys android.hardware.greeting.IGREeting/default
```

**用 dumpsys 验证：**

```bash
adb shell dumpsys android.hardware.greeting.IGREeting/default
```

### 10.8.9 步骤 9：冻结 API

在发布 HAL 之前，冻结 API 以创建一个不可变的版本快照：

```bash
m android.hardware.greeting-update-api
```

这会将当前的 `.aidl` 文件复制到 `aidl_api/android.hardware.greeting/1/`，并向 `Android.bp` 的 `versions_with_info` 列表中添加版本 1：

```
// Android.bp after freezing version 1
aidl_interface {
    name: "android.hardware.greeting",
    vendor_available: true,
    srcs: ["android/hardware/greeting/*.aidl"],
    stability: "vintf",
    owner: "you",
    versions_with_info: [
        {
            version: "1",
            frozen: true,
        },
    ],
    backend: {
        java: { enabled: true },
        cpp: { enabled: true },
        ndk: { enabled: true },
        rust: { enabled: true },
    },
}
```

冻结后，在 `Android.bp` 中将 `frozen` 设为 `true`。构建系统将开始验证当前源文件是否与冻结快照匹配。任何变更都需要一个新的版本（2）。

在未来版本中添加新方法的步骤：

1. 暂时移除 `frozen: true`。
2. 在 `.aidl` 文件中添加新方法（不能移除或修改已有方法）。
3. 充分测试。
4. 运行 `m android.hardware.greeting-update-api` 来创建版本 2。
5. 重新添加 `frozen: true`。

### 10.8.9.1 理解 API 演进

API 演进是长期 HAL 维护中最重要的方面。让我们演练一下如何在版本 2 中为 Greeting HAL 添加一个新方法。

**步骤 1：修改当前的 .aidl 文件：**

添加一个新方法（切勿移除或修改已有方法）：

```
// Added to IGREeting.aidl
GreetingResponse greetInLanguage(in String name, in String languageTag);
```

**步骤 2：如果需要，更新 Parcelable：**

```
parcelable GreetingResponse {
    String greeting;
    int length;
    @nullable String languageTag = null;  // New field for version 2
}
```

注意新字段使用了 `@nullable` —— 这能确保向后兼容，因为不知道此字段的旧客户端会将其视为 null/默认值。

**步骤 3：冻结版本 2：**

```bash
m android.hardware.greeting-update-api
```

**步骤 4：更新 Android.bp：**

```
versions_with_info: [
    { version: "1", frozen: true },
    { version: "2", frozen: true },
],
```

**步骤 5：在 HAL 服务中实现：**

实现新增方法的同时保持所有已有方法：

```cpp
// In Greeting.cpp
ndk::ScopedAStatus Greeting::greetInLanguage(
    const std::string& in_name,
    const std::string& in_languageTag,
    GreetingResponse* _aidl_return) {

    if (in_name.empty()) {
        return ndk::ScopedAStatus::fromServiceSpecificErrorWithMessage(
            -1, "Name must not be empty");
    }

    std::string greeting;

    if (in_languageTag == "es") {
        greeting = "¡Hola, " + in_name + "!";
    } else if (in_languageTag == "fr") {
        greeting = "Bonjour, " + in_name + "!";
    } else if (in_languageTag == "zh") {
        greeting = "你好，" + in_name + "！";
    } else {
        // Default to English
        greeting = "Hello, " + in_name + "!";
    }

    _aidl_return->greeting = greeting;
    _aidl_return->length = greeting.length();
    _aidl_return->languageTag = in_languageTag;

    return ndk::ScopedAStatus::ok();
}
```

**向后兼容性：**

- 版本 1 的客户端与版本 2 的服务端通信：工作正常。客户端从不会调用 `greetInLanguage()`。`GreetingResponse` 中新增加的 `languageTag` 字段会被旧客户端忽略（它不会读取该字段）。

- 版本 2 的客户端与版本 1 的服务端通信：客户端可以调用 `greetInLanguage()`，但服务端会返回 `EX_UNSUPPORTED_OPERATION` 或一个事务错误。客户端必须妥善处理这种情况，通常是通过回退到 `greetByName()`。

### 10.8.10 调试 HAL 服务

在运行时调试 HAL 服务有多种工具可用：

**dumpsys —— 列出所有服务：**

```bash
adb shell dumpsys -l
```

**lshal —— 列出 HAL 服务（HIDL 与 AIDL）：**

```bash
adb shell lshal
```

**logcat —— HAL 服务日志：**

```bash
adb logcat -s libc : S vendor.greeting: *
```

**VINTF 检查：**

```bash
adb shell vintf
```

**Binder 调试：**

```bash
adb shell cat /sys/kernel/debug/binder/proc/<pid>
```

### 10.8.11 常见陷阱

在开发 AIDL HAL 时，会遇到几个常见问题：

**1. 缺少 @VintfStability 注解。** 接口所引用的任何类型如果忘记添加此注解，都会导致构建错误。VINTF 稳定接口所使用的每一个 Parcelable、枚举和联合体都必须标记 `@VintfStability`。

**2. 服务名称错误。** VINTF 清单、注册代码以及客户端查找中的服务名称必须完全匹配。约定是 `<package>.<InterfaceName>/<instance>`。

**3. 生产环境中存在未冻结的接口。** 如果 `Android.bp` 中没有设置 `frozen: true`，构建系统将不会强制保持 API 不可变性。这可能导致意外的向后不兼容变更。

**4. 供应商代码使用了错误的后端。** 供应商代码使用 `cpp` 后端而非 `ndk` 后端，会导致链接到 `libbinder.so`，而该库不属于 VNDK。在强制实施命名空间隔离的实际设备上，这会引发链接器错误。

**5. 未处理版本差异。** 当框架比供应商 HAL 更新时，框架可能会调用 HAL 中不存在的方法。框架必须检查 HAL 的接口版本并妥善处理 `EX_UNSUPPORTED_OPERATION`。

**6. SELinux 策略。** 每个 HAL 服务都需要适当的 SELinux 策略以实现：
   - 向 servicemanager 注册
   - 被客户端发现
   - 访问其管理的硬件设备

缺少 SELinux 策略会导致静默失败：`addService()` 返回成功，但客户端从 `getService()` 获取到的却是 `nullptr`。

---
## 10.9 总结

### 10.9.1 架构对比

下图总结了三种 HAL 代际及其与系统架构的关系：

```mermaid
graph TD
    subgraph "Generation 1: Legacy HAL (2008)"
        L_FW["Framework Process<br/>(e.g., SurfaceFlinger)"]
        L_HAL["Vendor .so<br/>(dlopen'd in-process)"]
        L_DRV["Kernel Driver"]
        L_FW --> L_HAL
        L_HAL --> L_DRV
        style L_HAL fill:#fce4ec
    end

    subgraph "Generation 2: HIDL (2017)"
        H_FW["Framework Process"]
        H_HWSM["hwservicemanager"]
        H_HAL["HAL Process<br/>(HwBinder IPC)"]
        H_DRV["Kernel Driver"]
        H_FW -->|"HwBinder"| H_HAL
        H_FW -.->|"discover"| H_HWSM
        H_HAL -.->|"register"| H_HWSM
        H_HAL --> H_DRV
        style H_HAL fill:#fff3e0
    end

    subgraph "Generation 3: AIDL HAL (2020+)"
        A_FW["Framework Process"]
        A_SM["servicemanager<br/>(unified)"]
        A_HAL["HAL Process<br/>(Standard Binder IPC)"]
        A_DRV["Kernel Driver"]
        A_FW -->|"Binder"| A_HAL
        A_FW -.->|"discover"| A_SM
        A_HAL -.->|"register"| A_SM
        A_HAL --> A_DRV
        style A_HAL fill:#e8f5e9
    end
```

### 10.9.2 关键指标

| 指标 | 传统 HAL（Legacy HAL） | HIDL | AIDL HAL |
|--------|-----------|------|----------|
| 源文件数（接口定义） | 约 30 个头文件 | 约 200 个 .hal 文件 | 约 400 个 .aidl 文件 |
| 进程隔离 | 否 | 是 | 是 |
| 每次调用 IPC 开销 | 无（进程内） | 约 2-5 微秒（HwBinder） | 约 2-5 微秒（Binder） |
| 语言支持 | 仅 C | C++、Java | C++、Java、Rust、NDK |
| VINTF 集成 | 否 | 是 | 是 |
| 延迟 HAL（Lazy HAL）支持 | 否 | 是 | 是 |
| APEX 可更新性 | 否 | 有限 | 是 |
| 每个 HAL 内存占用 | 与宿主共享 | 每个进程 2-8 MB | 每个进程 2-8 MB |

### 10.9.3 决策树：该使用哪种 HAL 技术

```mermaid
flowchart TD
    A["Starting a new HAL?"] --> B{"New or existing<br/>interface?"}
    B -->|New| C["Use AIDL HAL<br/>(always)"]
    B -->|Existing| D{"Currently<br/>which type?"}
    D -->|Legacy| E{"Can migrate?"}
    D -->|HIDL| F{"Can migrate?"}
    D -->|Already AIDL| G["Continue with AIDL"]
    E -->|Yes| C
    E -->|No| H["Maintain legacy<br/>(but plan migration)"]
    F -->|Yes| C
    F -->|No| I["Maintain HIDL<br/>(but plan migration)"]

    style C fill:#e8f5e9
    style G fill:#e8f5e9
    style H fill:#fce4ec
    style I fill:#fff3e0
```

### 10.9.4 全景图

HAL 是 Android 开源框架与供应商专有硬件支持之间的关键边界。其设计历经三代演进：

**传统 HAL（Legacy HAL）（libhardware）** 引入了基本概念：通过系统属性发现模块，使用 `dlopen()` 加载，以及通过 `hw_module_t` / `hw_device_t` 实现 C 风格的多态。`hardware/libhardware/hardware.c`（279 行）中的代码至今仍是 AOSP 中理解 Android 如何桥接硬件最重要的文件之一。

**HIDL** 加入了版本化的 IPC 接口，将 HAL 实现分离到自己的进程中。`system/libhidl/transport/` 下的传输层管理着直通式封装、通过 HwBinder 进行的 Binder 化通信，以及 `system/hwservicemanager/` 中的 `hwservicemanager`。HIDL 现已废弃，但仍保留在代码库中以实现向后兼容。

**AIDL HAL** 是当前标准，将 HAL 接口与现有的 AIDL 生态系统统一起来。`hardware/interfaces/` 下的 55 个接口目录定义了 Android 中的每一个硬件接口，从音频到振动器。AIDL 的多语言支持（C++、Java、Rust、NDK）及其与 `frameworks/native/cmds/servicemanager/` 下标准 `servicemanager` 的集成，使其成为迄今为止能力最强的 HAL 框架。

**VINTF**（`system/libvintf/`）将所有部分连接起来，提供兼容性检查，支持独立更新框架和供应商部分。`hardware/interfaces/compatibility_matrices/` 下的兼容性矩阵编码了每个 Android 版本中框架与供应商之间的约定。

供进一步探索的关键文件：

| 文件 | 行数 | 用途 |
|------|-------|---------|
| `hardware/libhardware/hardware.c` | 279 | 传统 HAL 模块加载 |
| `hardware/libhardware/include/hardware/hardware.h` | 245 | 核心 HAL 数据结构 |
| `system/libhidl/transport/ServiceManagement.cpp` | ~500 | HIDL 服务发现 |
| `system/libhidl/transport/HidlLazyUtils.cpp` | 309 | 延迟 HAL 支持 |
| `system/libhidl/transport/base/1.0/IBase.hal` | 141 | HIDL 根接口 |
| `system/libhidl/transport/manager/1.0/IServiceManager.hal` | 165 | HIDL 服务管理器接口 |
| `hardware/interfaces/light/aidl/android/hardware/light/ILights.aidl` | 47 | 简单的 AIDL HAL 示例 |
| `hardware/interfaces/light/aidl/default/main.rs` | 46 | Rust HAL 服务示例 |
| `hardware/interfaces/light/aidl/default/lights.rs` | 80 | Rust HAL 实现 |
| `hardware/interfaces/vibrator/aidl/default/main.cpp` | 45 | NDK C++ HAL 服务示例 |
| `hardware/interfaces/audio/aidl/default/Module.cpp` | ~2000 | 复杂的生产级 HAL |
| `hardware/interfaces/power/aidl/android/hardware/power/IPower.aidl` | 200 | 高级 AIDL 特性 |
| `system/libvintf/include/vintf/VintfObject.h` | ~200 | VINTF 兼容性检查 API |
| `system/libvintf/include/vintf/HalManifest.h` | ~100 | VINTF 清单数据模型 |
| `frameworks/native/cmds/servicemanager/ServiceManager.cpp` | ~120 | 服务管理器 VINTF 集成 |
| `hardware/interfaces/compatibility_matrices/compatibility_matrix.202504.xml` | 736 | 框架兼容性矩阵 |

### 10.9.5 当你按下电源键时会发生什么：一次 HAL 调用追踪

为了让 HAL 架构更加具体，我们来追踪当用户按下电源键唤醒设备时发生的事情。这需要多个 HAL 协同工作：

```mermaid
sequenceDiagram
    participant HW as Hardware (Power Button)
    participant Kernel as Linux Kernel
    participant Input as InputManagerService
    participant Power as PowerManagerService
    participant PHAL as Power HAL (IPower)
    participant LHAL as Light HAL (ILights)
    participant Display as SurfaceFlinger
    participant GHAL as Graphics HAL (IComposer)

    HW->>Kernel: GPIO interrupt
    Kernel->>Input: Input event (KEY_POWER)
    Input->>Power: Power button press
    Power->>PHAL: setMode(INTERACTIVE, true)
    Note over PHAL: Boost CPU frequency,<br/>disable deep sleep
    Power->>LHAL: setLightState(BACKLIGHT, {color: 0xFFFFFFFF})
    Note over LHAL: Set LCD backlight brightness
    Power->>Display: Unblank display
    Display->>GHAL: setPowerMode(ON)
    Note over GHAL: Enable display controller,<br/>start VSYNC
```

在这个序列中：

1. **电源 HAL（Power HAL）**（`IPower`）调整 CPU/GPU 调速器以进入交互状态。
2. **灯光 HAL（Light HAL）**（`ILights`）设置屏幕背光亮度。
3. **图形 HAL（Graphics HAL）**（`IComposer`）开启显示硬件。

每个 HAL 都是一个独立的进程，运行在自己的 SELinux 域（SELinux domain）中，通过 Binder IPC 进行访问。框架在不了解实现细节的情况下协调它们 —— 仅需它们的 AIDL 接口。

### 10.9.6 未来方向

HAL 架构仍在持续演进：

1. **APEX HAL。** 越来越多的 HAL 被打包为 APEX 模块，允许通过 Google Play 系统更新进行升级，而无需完整的 OTA。音频 HAL 已展示了这种模式。

2. **Rust HAL。** Google 鼓励在新的 HAL 实现中使用 Rust。Light HAL 的 Rust 参考实现是内存安全型 HAL 开发的模板。

3. **虚拟 HAL。** 对于汽车和嵌入式应用，运行在容器或虚拟机中的虚拟 HAL 变得愈发重要。

4. **HAL 精简。** 部分曾位于供应商 HAL 中的功能正被迁移到可配置的框架代码中，从而减少供应商需要实现的 HAL 数量。

5. **全面使用 Stable AIDL。** 长期目标是让所有交叉分区接口都使用 stable AIDL，包括当前使用其他机制的接口。

从 `dlopen()` 到版本化 Binder IPC 的演进，折射出 Android 从一个手机操作系统转变为必须支持数万种设备配置独立更新的平台这一过程。对于从事设备启动、系统架构或框架-供应商兼容性工作的人来说，理解 HAL 层至关重要。