# 第 11 章：NDK — 原生开发套件（Native Development Kit）

Android NDK（原生开发套件）是使用 C 和 C++ 编写的应用程序访问 Android 平台的入口。与可跨版本自由演进的 Java/Kotlin 框架 API 不同，NDK API 具有严格的稳定性保证：在 API 级别 21 中导出的符号，必须在后续所有版本中保持可用且 ABI 兼容。这一约束从根本上塑造了 NDK 的构建方式、其头文件和桩库（stub libraries）在 AOSP 内部的生成方式，以及三个嵌套的库类别——NDK、LL-NDK 和 VNDK——如何将原生世界划分为稳定的层级。

本章从平台构建者的视角追踪 NDK。我们首先介绍将面向应用的 API 与内部框架代码分离的架构，然后审视生成面向应用开发者的 sysroot 的 Soong 模块类型（`ndk_library`、`ndk_headers`、`llndk_libraries_txt`、`vndk_prebuilt_shared`）。接着，我们探讨 LL-NDK 和 VNDK 层如何将相同的稳定性原则延伸到供应商代码，检查 Camera、Media 和 Binder 的框架绑定，它们通过 NDK 头文件暴露原生服务，探索 `ndk_translation_package` 模块类型如何打包 NativeBridge 依赖，最后以一个将所有这些内容串联起来的动手练习作为结尾。

本章通篇引用了 AOSP 源代码树中的真实文件。此处引用的每个路径、结构体定义和构建规则均可在该树中找到。

---
## 11.1 NDK 架构概览

### 11.1.1 什么是 NDK —— 以及它不是什么

NDK（Native Development Kit，原生开发套件）是一组**稳定的 C/C++ API**，应用开发者可以从通过 `System.loadLibrary()` 加载的原生代码或从纯原生 `NativeActivity` 中调用。“稳定”意味着两点：

1. **ABI 稳定性** —— 给定 API 级别中导出的每个函数的符号名称、调用约定和数据结构布局永远不会改变。
2. **头文件稳定性** —— 安装到 NDK sysroot 中的每个头文件都经过验证，在构建时是自包含且有效的 C 代码。

NDK 明确 _不是_ 平台中所有原生代码的总和。位于 `frameworks/`、`system/` 和 `hardware/` 下的绝大多数 C/C++ 代码都是**框架内部**的，从未暴露给应用。“NDK”与“非 NDK”之间的边界在两个层面强制执行：

- **构建时**：`ndk_library` 和 `ndk_headers` 这两个 Soong 模块类型精确控制哪些符号和头文件被放入 sysroot。
- **运行时**：动态链接器的命名空间隔离机制阻止应用 `dlopen()` 不在 NDK 或 LL-NDK 列表中的库。

### 11.1.2 NDK 调用栈

下图追溯了一个典型的调用过程：从 Java 应用代码通过 JNI 调用 NDK API，再向下到达系统库：

```mermaid
graph TD
    A["Java/Kotlin Application Code"] --> B["JNI Layer<br/>(System.loadLibrary)"]
    B --> C["Application Native Code<br/>(libmyapp.so)"]
    C --> D["NDK APIs<br/>(libc, liblog, libmediandk,<br/>libcamera2ndk, libaaudio, ...)"]
    D --> E["Platform System Libraries<br/>(libbinder, libgui, libcutils,<br/>libstagefright, ...)"]
    E --> F["Kernel Interfaces<br/>(ioctl, Binder driver,<br/>ashmem, ion)"]

    style A fill:#4a90d9,color:white
    style B fill:#7b68ee,color:white
    style C fill:#50c878,color:white
    style D fill:#ff8c00,color:white
    style E fill:#dc143c,color:white
    style F fill:#333,color:white
```

图中每一层代表不同的稳定域：

| 层级 | 稳定性保障 | 谁使用它 |
|-------|-------------------|----------------|
| NDK API | 跨版本 ABI 稳定 | 应用开发者 |
| 平台系统库 | 无稳定性保障 | 框架开发者 |
| 内核接口 | 通过内核 ABI 保持稳定 | 所有原生代码 |

### 11.1.3 NDK 与框架原生代码的对比

区分“使用 NDK 的原生代码”和“属于平台一部分的原生代码”至关重要。考虑两个具体示例：

**使用 NDK 的应用** —— 一个游戏引擎链接了 `libc.so`、`liblog.so`、`libEGL.so`、`libGLESv3.so` 和 `libaaudio.so`。这些库都在 NDK 列表中。该游戏发布一个包含 `lib/arm64-v8a/libgame.so` 的 APK，平台保证其所调用的 API 在运行相同或更高 API 级别的任何设备上行为完全一致。

**框架原生代码** —— `SurfaceFlinger` 合成器链接了 `libgui.so`、`libui.so`、`libsync.so`、`libhwbinder.so` 以及其他数十个内部库。这些库都不具备 NDK 稳定性保障。设备制造商可以（且必须）针对确切的平台树重新构建 `SurfaceFlinger`。

构建系统强制执行这一区分。当一个模块设置了 `sdk_version: "current"`，Soong 会将其共享库依赖解析为 NDK 桩库（stub libraries），而非真实平台实现。如果该模块尝试使用非 NDK 符号，链接会在构建时失败。

### 11.1.4 Sysroot 生成流程

NDK sysroot 并非一个手工维护的头文件和库目录。它是 AOSP 构建的输出。构建系统从三个在 `build/soong/cc/ndk_sysroot.go` 中注册为 Soong 模块类型的组件组装它：

```mermaid
graph LR
    subgraph "Soong Module Types"
        NH["ndk_headers<br/>(headers)"]
        NL["ndk_library<br/>(stub .so)"]
        BS["Bionic static libs<br/>(libc.a, libm.a)"]
    end

    subgraph "NDK Sysroot"
        INC["sysroot/usr/include/**"]
        LIB["sysroot/usr/lib/&lt;triple&gt;/&lt;api&gt;/"]
        STA["sysroot/usr/lib/&lt;triple&gt;/"]
    end

    NH --> INC
    NL --> LIB
    BS --> STA

    TS["ndk.timestamp"] --> INC
    TS --> LIB
    TS --> STA

    style NH fill:#4a90d9,color:white
    style NL fill:#ff8c00,color:white
    style BS fill:#50c878,color:white
```

`build/soong/cc/ndk_sysroot.go` 顶部的注释明确列出了这四种组件：

```
// The platform needs to provide the following artifacts for the NDK:
// 1. Bionic headers.
// 2. Platform API headers.
// 3. NDK stub shared libraries.
// 4. Bionic static libraries.
```

文件 `ndk_sysroot.go` 注册了三种模块类型和一个单例：

```go
// build/soong/cc/ndk_sysroot.go (lines 81-86)
func RegisterNdkModuleTypes(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("ndk_headers", NdkHeadersFactory)
    ctx.RegisterModuleType("ndk_library", NdkLibraryFactory)
    ctx.RegisterModuleType("preprocessed_ndk_headers", preprocessedNdkHeadersFactory)
    ctx.RegisterParallelSingletonType("ndk", NdkSingleton)
}
```

`NdkSingleton` 遍历树中的每个模块，收集头文件、桩库和静态库。它写入三个顶级 Makefile 依赖的时间戳文件：

- `ndk_headers.timestamp` —— 仅依赖于头文件（用于 `.tidy` 检查）
- `ndk_base.timestamp` —— 依赖于头文件 + 桩共享库
- `ndk.timestamp` —— 依赖于基础部分 + 静态库

使用 `m ndk` 构建会触发所有 sysroot 产物的生成。
## 11.2 NDK API 表面（API Surface）

### 11.2.1 NDK 库概览

NDK API 表面是 AOSP 中声明的每个 `ndk_library` 模块的并集。这些是应用开发者可以链接的库。在源码树中搜索 `ndk_library {` 可得到完整列表：

| 库 | 首个 API 级别 | 源代码位置 |
|---------|-----------|----------------|
| `libc` | 9 | `bionic/libc/Android.bp` |
| `libm` | 9 | `bionic/libm/Android.bp` |
| `libdl` | 9 | `bionic/libdl/Android.bp` |
| `liblog` | 9 | `system/logging/liblog/Android.bp` |
| `libz` | 9 | `external/zlib/Android.bp` |
| `libandroid` | 9 | `frameworks/base/native/android/Android.bp` |
| `libEGL` | 9 | `frameworks/native/opengl/libs/Android.bp` |
| `libGLESv1_CM` | 9 | `frameworks/native/opengl/libs/Android.bp` |
| `libGLESv2` | 9 | `frameworks/native/opengl/libs/Android.bp` |
| `libGLESv3` | 18 | `frameworks/native/opengl/libs/Android.bp` |
| `libmediandk` | 21 | `frameworks/av/media/ndk/Android.bp` |
| `libcamera2ndk` | 24 | `frameworks/av/camera/ndk/Android.bp` |
| `libnativewindow` | 26 | `frameworks/native/libs/nativewindow/Android.bp` |
| `libaaudio` | 26 | `frameworks/av/media/libaaudio/Android.bp` |
| `libvulkan` | 24 | `frameworks/native/vulkan/libvulkan/Android.bp` |
| `libbinder_ndk` | 29 | `frameworks/native/libs/binder/ndk/Android.bp` |
| `libsync` | 26 | `system/core/libsync/Android.bp` |
| `libneuralnetworks` | 27 | `packages/modules/NeuralNetworks/runtime/Android.bp` |
| `libicu` | 31 | `external/icu/libicu/Android.bp` |
| `libnativehelper` | 31 (`"S"`) | `system/extras/module_ndk_libs/libnativehelper/Android.bp` |

表中每一项对应一个 Soong `ndk_library` 块，例如：

```
// frameworks/av/camera/ndk/Android.bp (lines 51-56)
ndk_library {
    name: "libcamera2ndk",
    symbol_file: "libcamera2ndk.map.txt",
    first_version: "24",
    unversioned_until: "current",
}
```

### 11.2.2 API 分类

NDK API 覆盖了广泛的功能。以下是概念性分组：

```mermaid
graph TD
    NDK["NDK API Surface"]

    NDK --> BIONIC["Bionic<br/>libc, libm, libdl"]
    NDK --> GRAPHICS["Graphics<br/>libEGL, libGLESv2,<br/>libGLESv3, libvulkan"]
    NDK --> MEDIA["Media<br/>libmediandk, libaaudio,<br/>libOpenSLES, libOpenMAXAL"]
    NDK --> CAMERA["Camera<br/>libcamera2ndk"]
    NDK --> WINDOW["Windowing<br/>libnativewindow,<br/>libandroid"]
    NDK --> IPC["IPC<br/>libbinder_ndk"]
    NDK --> UTIL["Utility<br/>liblog, libz,<br/>libsync, libicu"]
    NDK --> ML["Machine Learning<br/>libneuralnetworks"]

    style NDK fill:#333,color:white
    style BIONIC fill:#4a90d9,color:white
    style GRAPHICS fill:#7b68ee,color:white
    style MEDIA fill:#50c878,color:white
    style CAMERA fill:#ff8c00,color:white
    style WINDOW fill:#dc143c,color:white
    style IPC fill:#8b4513,color:white
    style UTIL fill:#666,color:white
    style ML fill:#9932cc,color:white
```

### 11.2.3 关键 NDK API

本节介绍应用程序使用的最重要的 NDK API。

#### AHardwareBuffer

`AHardwareBuffer` 提供了跨进程访问 GPU 分配内存的句柄。它在 API 26 中作为 `libnativewindow` 的一部分引入，允许在 CPU、GPU、摄像头和视频解码器之间共享图形缓冲区，无需复制数据。

来自 `libnativewindow` 的关键函数：

- `AHardwareBuffer_allocate()` —— 分配具有指定格式和使用标志的缓冲区
- `AHardwareBuffer_lock()` —— 映射缓冲区以供 CPU 访问
- `AHardwareBuffer_sendHandleToUnixSocket()` —— 跨进程共享句柄
- `AHardwareBuffer_recvHandleFromUnixSocket()` —— 从其他进程接收句柄

#### ANativeWindow

`ANativeWindow` 是 `android.view.Surface` 的本地侧。它是直接渲染帧的应用程序（OpenGL ES、Vulkan 或软件渲染）的主要接口。自 API 9 起通过 `libandroid` 提供：

- `ANativeWindow_fromSurface()` —— 将 Java Surface 转换为本地句柄
- `ANativeWindow_setBuffersGeometry()` —— 配置缓冲区尺寸
- `ANativeWindow_lock()` / `ANativeWindow_unlockAndPost()` —— 软件渲染

#### AAudio

AAudio（Android Audio）从 API 26 开始取代 OpenSL ES，成为推荐的低延迟音频 API。定义在 `libaaudio` 中：

- `AAudioStreamBuilder_create()` —— 创建流构建器
- `AAudioStreamBuilder_setPerformanceMode()` —— 请求低延迟
- `AAudioStream_requestStart()` / `AAudioStream_requestStop()` —— 控制播放

AAudio 的 NDK 头文件声明在：
```
// frameworks/av/media/libaaudio/Android.bp (lines 24-31)
ndk_headers {
    name: "libAAudio_headers",
    from: "include",
    to: "",
    srcs: ["include/aaudio/AAudio.h"],
    license: "include/aaudio/NOTICE",
}
```

#### ACamera

Camera NDK 在 API 24 中随 `libcamera2ndk` 引入，将 Camera2 API 暴露给原生代码。我们将在第 16.5.6 节详细分析其实现。

#### ASensor

传感器 API 是 `libandroid` 的一部分，提供对加速度计、陀螺仪等硬件传感器的访问：

- `ASensorManager_getInstance()` —— 获取传感器管理器
- `ASensorManager_getDefaultSensor()` —— 获取特定传感器
- `ASensorEventQueue_enableSensor()` —— 开始接收事件

### 11.2.4 Native App Glue（原生应用胶水层）

NDK 包含一个名为“native app glue”的辅助库，用于简化纯原生应用程序的编写。它以源代码形式随附在：

```
prebuilts/ndk/current/sources/android/native_app_glue/
    android_native_app_glue.c
    android_native_app_glue.h
```

该胶水库提供了一种线程模型，应用程序在其主循环中运行于独立于 Activity UI 线程的线程中。核心数据结构为 `struct android_app`：

```c
// prebuilts/ndk/current/sources/android/native_app_glue/
//     android_native_app_glue.h (lines 109-183)
struct android_app {
    void* userData;
    void (*onAppCmd)(struct android_app* app, int32_t cmd);
    int32_t (*onInputEvent)(struct android_app* app, AInputEvent* event);
    ANativeActivity* activity;
    AConfiguration* config;
    void* savedState;
    size_t savedStateSize;
    ALooper* looper;
    AInputQueue* inputQueue;
    ANativeWindow* window;
    ARect contentRect;
    int activityState;
    int destroyRequested;
    // ... private implementation fields
};
```

应用通过命令码接收生命周期事件：

| 命令 | 含义 |
|---------|---------|
| `APP_CMD_INIT_WINDOW` | 新的 `ANativeWindow` 已就绪 |
| `APP_CMD_TERM_WINDOW` | 窗口正在被销毁 |
| `APP_CMD_GAINED_FOCUS` | Activity 已获得输入焦点 |
| `APP_CMD_LOST_FOCUS` | Activity 已失去输入焦点 |
| `APP_CMD_RESUME` | Activity 已被恢复 |
| `APP_CMD_PAUSE` | Activity 已被暂停 |
| `APP_CMD_SAVE_STATE` | 应用应保存状态 |
| `APP_CMD_DESTROY` | Activity 正在被销毁 |

应用程序的入口点是 `android_main()` 而非 `main()`：

```c
// prebuilts/ndk/current/sources/android/native_app_glue/
//     android_native_app_glue.h (line 346)
extern void android_main(struct android_app* app);
```

### 11.2.5 符号映射文件

每个 NDK 库都由一个 `.map.txt` 符号文件控制。该文件是库 API 表面的权威规范。以下是 Camera NDK 符号文件的片段：

```
// frameworks/av/camera/ndk/libcamera2ndk.map.txt (excerpt)
LIBCAMERA2NDK {
  global:
    ACameraCaptureSession_abortCaptures;
    ACameraCaptureSession_capture;
    ACameraCaptureSession_captureV2; # introduced=33
    ACameraCaptureSession_logicalCamera_capture; # introduced=29
    ACameraCaptureSession_close;
    ACameraCaptureSession_getDevice;
    ACameraCaptureSession_setRepeatingRequest;
    ACameraCaptureSession_stopRepeating;
    ACameraCaptureSession_updateSharedOutput; # introduced=28
    ACameraDevice_close;
    ACameraDevice_createCaptureRequest;
    ACameraDevice_createCaptureRequest_withPhysicalIds; # introduced=29
    ACameraDevice_createCaptureSession;
    ACameraDevice_getId;
    ACameraManager_create;
    ACameraManager_delete;
    ACameraManager_deleteCameraIdList;
    ACameraManager_getCameraCharacteristics;
    ACameraManager_getCameraIdList;
    ACameraManager_openCamera;
    ACameraManager_registerAvailabilityCallback;
    ACameraManager_unregisterAvailabilityCallback;
    ACameraMetadata_copy;
    ACameraMetadata_free;
    ACameraMetadata_getAllTags;
    ACameraMetadata_getConstEntry;
    ACameraMetadata_getTagFromName; # introduced=35
    ACameraMetadata_isLogicalMultiCamera; # introduced=29
    ACameraMetadata_fromCameraMetadata; # introduced=30
    ACameraOutputTarget_create;
    ACameraOutputTarget_free;
    ACaptureRequest_addTarget;
    ACaptureRequest_copy; # introduced=28
    ACaptureRequest_free;
    ACaptureRequest_getAllTags;
    ACaptureRequest_getConstEntry;
    ACaptureRequest_setEntry_double;
    ACaptureRequest_setEntry_float;
    ACaptureRequest_setEntry_i32;
    ACaptureRequest_setEntry_i64;
    ACaptureRequest_setEntry_rational;
    ACaptureRequest_setEntry_u8;
    ACaptureSessionOutputContainer_add;
    ACaptureSessionOutputContainer_create;
    ACaptureSessionOutputContainer_free;
    ACaptureSessionOutputContainer_remove;
    ACaptureSessionOutput_create;
    ACaptureSessionOutput_free;
  local:
    *;
};
```

符号映射格式的关键要点：

- **`global:`** —— 此处列出的符号将从桩库（stub library）中导出
- **`local: *;`** —— 所有其他符号均被隐藏（这是默认的通配规则）
- **`# introduced=N`** —— 该符号在 API 级别 N 引入；`ndkstubgen` 工具在生成早期 API 级别的桩时会将其排除
- **`# systemapi`** —— 该符号仅对系统应用可用，不适用于常规第三方应用
- 没有 `# introduced=` 注解的符号从该库的 `first_version` 起即可用（例如 `libcamera2ndk` 的 API 24）

此格式允许在单个文件内精确跟踪每个符号的 API 级别。当 `ndkstubgen` 为 API 28 生成桩库时，它会包含所有在 API 28 或之前引入的符号，而排除在 API 29 或之后引入的符号。

### 11.2.6 Bionic NDK 头文件

Bionic C 库贡献了最庞大的 NDK 头文件集合。在 `bionic/libc/Android.bp` 中，存在多个 `ndk_headers` 模块：

```
// bionic/libc/Android.bp (lines 2084-2089)
ndk_headers {
    name: "common_libc",
    from: "include",
    to: "",
    srcs: ["include/**/*.h"],
    license: "NOTICE",
}
```

其他头文件模块涵盖内核 UAPI 头文件、架构相关头文件等：

```
// bionic/libc/Android.bp (lines 2097-2106)
ndk_headers {
    name: "libc_uapi",
    from: "kernel/uapi",
    to: "",
    srcs: [
        "kernel/uapi/asm-generic/**/*.h",
        // ...
    ],
    license: "NOTICE",
}
```

这些 Bionic 头文件构成了 NDK sysroot 的基础，包括：

- 标准 C 库头文件（`stdio.h`、`stdlib.h`、`string.h` 等）
- POSIX 头文件（`pthread.h`、`unistd.h`、`sys/mman.h` 等）
- Linux 内核 UAPI 头文件（`linux/*.h`、`asm/*.h`）
- Android 专用扩展（`android/log.h`、`android/dlext.h`）

### 11.2.7 CPU 特性

`cpufeatures` 库允许原生代码在运行时查询 CPU 能力。位于：

```
prebuilts/ndk/current/sources/android/cpufeatures/
    cpu-features.c
    cpu-features.h
```

主要 API 包含两个函数：

```c
// prebuilts/ndk/current/sources/android/cpufeatures/cpu-features.h (line 58)
extern AndroidCpuFamily android_getCpuFamily(void);

// cpu-features.h (line 65)
extern uint64_t android_getCpuFeatures(void);
```

`android_getCpuFamily()` 函数返回以下之一：

- `ANDROID_CPU_FAMILY_ARM`
- `ANDROID_CPU_FAMILY_ARM64`
- `ANDROID_CPU_FAMILY_X86`
- `ANDROID_CPU_FAMILY_X86_64`

`android_getCpuFeatures()` 函数返回一个 CPU 能力位掩码。对于 ARM64，标志包括：

```c
// cpu-features.h (lines 246-254)
enum {
    ANDROID_CPU_ARM64_FEATURE_FP      = (1 << 0),
    ANDROID_CPU_ARM64_FEATURE_ASIMD   = (1 << 1),
    ANDROID_CPU_ARM64_FEATURE_AES     = (1 << 2),
    ANDROID_CPU_ARM64_FEATURE_PMULL   = (1 << 3),
    ANDROID_CPU_ARM64_FEATURE_SHA1    = (1 << 4),
    ANDROID_CPU_ARM64_FEATURE_SHA2    = (1 << 5),
    ANDROID_CPU_ARM64_FEATURE_CRC32   = (1 << 6),
};
```

对于 x86/x86_64 架构：

```c
// cpu-features.h (lines 260-271)
enum {
    ANDROID_CPU_X86_FEATURE_SSSE3  = (1 << 0),
    ANDROID_CPU_X86_FEATURE_POPCNT = (1 << 1),
    ANDROID_CPU_X86_FEATURE_MOVBE  = (1 << 2),
    ANDROID_CPU_X86_FEATURE_SSE4_1 = (1 << 3),
    ANDROID_CPU_X86_FEATURE_SSE4_2 = (1 << 4),
    ANDROID_CPU_X86_FEATURE_AES_NI = (1 << 5),
    ANDROID_CPU_X86_FEATURE_AVX    = (1 << 6),
    ANDROID_CPU_X86_FEATURE_RDRAND = (1 << 7),
    ANDROID_CPU_X86_FEATURE_AVX2   = (1 << 8),
    ANDROID_CPU_X86_FEATURE_SHA_NI = (1 << 9),
};
```

这对于提供手工优化的 SIMD 路径的库来说非常宝贵——应用程序可以在启动时检查特性标志，并分支到最适合当前 CPU 的代码路径。

---
## 11.3 NDK 构建集成

AOSP 中的 NDK（原生开发套件）构建集成由 `build/soong/cc/` 中的四个关键 Go 源文件处理：

| 文件 | 行数 | 用途 |
|------|-------|---------|
| `ndk_library.go` | 662 | 桩（stub）共享库的生成 |
| `ndk_headers.go` | 280 | 头文件安装到系统根（sysroot） |
| `ndk_sysroot.go` | 321 | 系统根组装单例（singleton） |
| `ndk_abi.go` | 102 | ABI（应用二进制接口）转储与差异监控 |

### 11.3.1 `ndk_library` 模块类型

`ndk_library` 模块类型是 NDK 桩库的核心构建原语。每个 NDK 库都以成对的方式声明：一个生成桩的 `ndk_library` 模块，以及一个提供真实实现的 `cc_library_shared` 模块。桩是应用开发者链接的目标；真实库则运行在设备上。

该模块类型由 `build/soong/cc/ndk_library.go` 中的 `NdkLibraryFactory()` 实现：

```go
// build/soong/cc/ndk_library.go (lines 658-662)
func NdkLibraryFactory() android.Module {
    module := newStubLibrary()
    android.InitAndroidArchModule(module, android.DeviceSupported,
        android.MultilibBoth)
    return module
}
```

#### 属性

`ndk_library` 模块类型接受以下属性：

```go
// build/soong/cc/ndk_library.go (lines 95-123)
type libraryProperties struct {
    // Relative path to the symbol map.
    Symbol_file *string `android:"path"`

    // The first API level a library was available.
    First_version *string

    // The first API level that library should have the version script
    // applied.
    Unversioned_until *string

    // If true, allow all symbols in this library to be called in
    // native-only app processes (see Section 11.6.5). Should only be
    // used by libraries with no dependency on the Android Runtime;
    // otherwise use the `artless` tag in the symbol map per-symbol.
    Bypass_artless_denylist *bool

    // DO NOT USE THIS
    // NDK libraries should not export their headers.
    Export_header_libs []string
}
```

`Bypass_artless_denylist` 属性是 Android 17 中新增的。它与同一版本中添加到 NDK 工具链的 *artless* 符号标记相关。“Artless”意为“无 Android Runtime”——可从未启动 JVM 的原生纯应用进程（即 11.6.5 节的主题）中调用。默认情况下，每个 `ndk_library` 还会生成一个拒绝列表桩，它 *阻止* 与这类进程不兼容的符号；将 `bypass_artless_denylist: true` 设为 true 会使该拒绝列表为空，从而声明整个库对原生纯使用场景安全。若要选择性启用，可使用 `.map.txt` 文件将单个符号标记为 `artless`。之所以采用默认拒绝的策略，是因为大多数 NDK 入口点都会涉及 Android Runtime，而从未启动 JVM 的进程中调用它们会失败；bionic、`liblog` 以及类似的免运行时库才会被标记为 artless。11.8.2 节会回到该拒绝列表的构建系统机制。

`symbol_file` 属性指向一个 `.map.txt` 文件，该文件列出了每个导出的符号及其引入时的 API 级别。这是 NDK API 表面的权威来源。例如，`libcamera2ndk.map.txt` 列出了 Camera NDK 中的每个函数及其可用的 API 级别。

`first_version` 属性指定生成桩库时应使用的最早 API 级别。构建系统会为从 `first_version` 到当前级别及一个“未来”级别的每一个 API 级别生成单独的桩库。

#### 桩生成过程

```mermaid
sequenceDiagram
    participant BP as Android.bp
    participant SG as ndkstubgen tool
    participant CC as Clang compiler
    participant LD as Linker
    participant SR as NDK Sysroot

    BP->>SG: symbol_file (.map.txt) + API level
    SG->>SG: Parse symbol definitions
    SG-->>CC: Generated stub.c + stub.map
    CC->>LD: Compile stub.c to stub.o
    LD->>LD: Link with version script (stub.map)
    LD-->>SR: Install stub .so to sysroot/<triple>/<api>/
```

桩生成从 `stubDecorator` 的 `compile()` 方法开始：

```go
// build/soong/cc/ndk_library.go (lines 488-521)
func (c *stubDecorator) compile(ctx ModuleContext, flags Flags,
        deps PathDeps) Objects {
    if !strings.HasSuffix(String(c.properties.Symbol_file), ".map.txt") {
        ctx.PropertyErrorf("symbol_file", "must end with .map.txt")
    }
    // ...
    symbolFile := String(c.properties.Symbol_file)
    nativeAbiResult := ParseNativeAbiDefinition(ctx, symbolFile,
        c.apiLevel, "")
    objs := CompileStubLibrary(ctx, flags, nativeAbiResult.StubSrc,
        ctx.getSharedFlags())
    c.versionScriptPath = nativeAbiResult.VersionScript
    // ...
}
```

`ParseNativeAbiDefinition()` 函数调用 `ndkstubgen` 工具：

```go
// build/soong/cc/ndk_library.go (lines 272-300)
func ParseNativeAbiDefinition(ctx android.ModuleContext,
        symbolFile string, apiLevel android.ApiLevel,
        genstubFlags string) NdkApiOutputs {

    stubSrcPath := android.PathForModuleGen(ctx, "stub.c")
    versionScriptPath := android.PathForModuleGen(ctx, "stub.map")
    symbolFilePath := android.PathForModuleSrc(ctx, symbolFile)
    symbolListPath := android.PathForModuleGen(ctx,
        "abi_symbol_list.txt")
    apiLevelsJson := android.GetApiLevelsJson(ctx)
    ctx.Build(pctx, android.BuildParams{
        Rule:        genStubSrc,
        Description: "generate stubs " + symbolFilePath.Rel(),
        Outputs: []android.WritablePath{stubSrcPath,
            versionScriptPath, symbolListPath},
        Input:     symbolFilePath,
        Implicits: []android.Path{apiLevelsJson},
        Args: map[string]string{
            "arch":     ctx.Arch().ArchType.String(),
            "apiLevel": apiLevel.String(),
            "apiMap":   apiLevelsJson.String(),
            "flags":    genstubFlags,
        },
    })
    // ...
}
```

这会触发 `genStubSrc` 规则：

```go
// build/soong/cc/ndk_library.go (lines 39-44)
genStubSrc = pctx.AndroidStaticRule("genStubSrc",
    blueprint.RuleParams{
        Command: "$ndkStubGenerator --arch $arch --api $apiLevel " +
            "--api-map $apiMap $flags $in $out",
        CommandDeps: []string{"$ndkStubGenerator"},
    }, "arch", "apiLevel", "apiMap", "flags")
```

该工具读取 `.map.txt` 符号文件并生成：

1. 一个 `stub.c` 源文件，其中包含每个导出函数的占位实现
2. 一个 `stub.map` 版本脚本，控制哪些符号被导出
3. 一个 `abi_symbol_list.txt`，列举所有符号，用于 ABI 监控

#### 桩编译标志

桩库使用特殊标志编译，以抑制关于占位实现的警告：

```go
// build/soong/cc/ndk_library.go (lines 234-246, comments elided)
var stubLibraryCompilerFlags = []string{
    "-Wno-incompatible-library-redeclaration",
    "-Wno-incomplete-setjmp-declaration",
    "-Wno-builtin-requires-header",
    "-Wno-invalid-noreturn",
    "-Wall",
    "-Werror",
    "-fno-unwind-tables",
}
```

`-fno-unwind-tables` 标志值得注意：由于桩库永远不会实际执行，因此无需展开（unwinding）信息。这减小了生成桩库的大小。

#### 版本管理

每个 `ndk_library` 会为从 `first_version` 到当前版本的每个 API 级别生成桩库：

```go
// build/soong/cc/ndk_library.go (lines 159-169)
func ndkLibraryVersions(ctx android.BaseModuleContext,
        from android.ApiLevel) []string {
    versionStrs := []string{}
    for _, version := range ctx.Config().FinalApiLevels() {
        if version.GreaterThanOrEqualTo(from) {
            versionStrs = append(versionStrs, version.String())
        }
    }
    versionStrs = append(versionStrs,
        android.FutureApiLevel.String())
    return versionStrs
}
```

这意味着 `first_version: "24"` 的 `libcamera2ndk` 会为 API 24、25、26、……、当前版本以及“未来”版本生成桩库。每个带版本的桩库仅导出在该 API 级别可用的符号。

#### 桩库安装

桩库被安装到系统根中带版本的路径下：

```go
// build/soong/cc/ndk_library.go (lines 593-596)
func getVersionedLibraryInstallPath(ctx ModuleContext,
        apiLevel android.ApiLevel) android.OutputPath {
    return getUnversionedLibraryInstallPath(ctx).Join(ctx,
        apiLevel.String())
}
```

这会生成类似以下路径：
```
sysroot/usr/lib/aarch64-linux-android/24/libcamera2ndk.so
sysroot/usr/lib/aarch64-linux-android/26/libaaudio.so
sysroot/usr/lib/aarch64-linux-android/29/libbinder_ndk.so
```

### 11.3.2 `ndk_headers` 模块类型

`ndk_headers` 模块类型将头文件安装到 NDK 系统根中。它在 `build/soong/cc/ndk_headers.go` 中实现。

#### 属性

```go
// build/soong/cc/ndk_headers.go (lines 42-73)
type headerProperties struct {
    // Base directory of the headers being installed.
    From *string

    // Install path within the sysroot relative to usr/include.
    To *string

    // List of headers to install. Glob compatible.
    Srcs []string `android:"path"`

    // Source paths that should be excluded.
    Exclude_srcs []string `android:"path"`

    // Path to the NOTICE file associated with the headers.
    License *string `android:"path"`

    // Set to true if the headers should skip verification.
    Skip_verification *bool
}
```

`from` 和 `to` 属性控制头文件路径如何从源码树映射到系统根。源码中的注释解释了映射关系：

```
// ndk_headers {
//     name: "foo",
//     from: "include",
//     to: "",
//     srcs: ["include/foo/bar/baz.h"],
// }
//
// Will install $SYSROOT/usr/include/foo/bar/baz.h.
```

#### 头文件验证

每个 NDK 头文件都会被验证为自包含且有效的 C 文件。这一过程在 `ndk_sysroot.go` 的 `NdkSingleton` 中完成：

```go
// build/soong/cc/ndk_sysroot.go (lines 122-160)
func verifyNdkHeaderIsCCompatible(ctx android.SingletonContext,
        src android.Path, dest android.Path) android.Path {
    // ...
    ctx.Build(pctx, android.BuildParams{
        Rule:        verifyCCompat,
        Description: fmt.Sprintf("Verifying C compatibility of %s",
            src),
        Output:      output,
        Input:       dest,
        Implicits:   []android.Path{
            getNdkHeadersTimestampFile(ctx)},
        Args: map[string]string{
            "ccCmd": "${config.ClangBin}/clang",
            "flags": fmt.Sprintf(
                "-target aarch64-linux-android%d --sysroot %s",
                android.FutureApiLevel.FinalOrFutureInt(),
                getNdkSysrootBase(ctx).String(),
            ),
        },
    })
    return output
}
```

它会用 `-fsyntax-only` 编译每个头文件，以确保其作为独立的 C 代码能正确解析。被授予 `skip_verification: true` 的头文件会跳过此检查——但属性定义中的注释指出这种情况应该极为罕见。

#### 预处理头文件

某些 NDK 头文件需要在安装前进行预处理（例如架构特定的定义）。`preprocessed_ndk_headers` 模块类型处理这一情况：

```go
// build/soong/cc/ndk_headers.go (lines 196-219)
type preprocessedHeadersProperties struct {
    // The preprocessor to run.
    Preprocessor *string

    // Source path to the files to be preprocessed.
    Srcs []string

    // Source paths that should be excluded from the srcs glob.
    Exclude_srcs []string

    // Install path within the sysroot relative to usr/include.
    To *string

    // Path to the NOTICE file.
    License *string

    // Set to true if the headers should skip verification.
    Skip_verification *bool
}
```

### 11.3.3 ABI 监控

NDK 的 ABI 稳定性并非仅是一项策略——它通过构建系统中的自动化监控得到强制执行。实现位于 `build/soong/cc/ndk_abi.go`。

#### ABI 转储生成

系统使用 STG（符号/类型图），一个通过 DWARF 调试信息从 ELF 二进制文件提取 ABI 信息的工具：

```go
// build/soong/cc/ndk_library.go (lines 53-58)
stg = pctx.AndroidStaticRule("stg",
    blueprint.RuleParams{
        Command: "$stg -S :$symbolList --file-filter :$headersList " +
            "--elf $in -o $out",
        CommandDeps: []string{"$stg"},
    }, "symbolList", "headersList")
```

`headersList` 十分关键：它告诉 STG 仅监控在 NDK 公有头文件中定义的类型。内部头文件中的类型会被排除在监控之外。这能防止因内部实现细节通过 DWARF 泄漏而产生误报。

头文件过滤逻辑在 `ndk_sysroot.go` 中：

```go
// build/soong/cc/ndk_sysroot.go (lines 187-196)
func writeNdkAbiSrcFilter(ctx android.BuilderContext,
        headerSrcPaths android.Paths,
        outputFile android.WritablePath) {
    var filterBuilder strings.Builder
    filterBuilder.WriteString("[decl_file_allowlist]\n")
    for _, headerSrcPath := range headerSrcPaths {
        filterBuilder.WriteString(headerSrcPath.String())
        filterBuilder.WriteString("\n")
    }
    android.WriteFileRule(ctx, outputFile, filterBuilder.String())
}
```

#### ABI 差异检测

当某个 API 级别存在 ABI 转储时，构建会将其与存储在 `prebuilts/abi-dumps/ndk/` 中的预构建参考转储进行比较：

```go
// build/soong/cc/ndk_library.go (lines 60-68)
stgdiff = pctx.AndroidStaticRule("stgdiff",
    blueprint.RuleParams{
        Command: "$stgdiff $args --stg $in -o $out || " +
            "(cat $out && echo 'Run " +
            "$$ANDROID_BUILD_TOP/development/tools/ndk/" +
            "update_ndk_abi.sh to update the ABI dumps.' " +
            "&& false)",
        CommandDeps: []string{"$stgdiff"},
    }, "args")
```

如果 `stgdiff` 检测到 ABI 变更，构建将失败并显示错误消息，告知开发者运行 `update_ndk_abi.sh`。这是一个有意的摩擦点：破坏 NDK ABI 是一件严肃的事情，需要明确的确认。

差异逻辑检查两件事：

1. **当前 API 级别**：构建的 ABI 必须与此级别的预构建转储完全匹配。任何变更都会被视为错误。
2. **下一 API 级别**：ABI 必须是当前级别的超集。允许新增内容，但不允许移除或修改。

```go
// build/soong/cc/ndk_library.go (lines 411-485)
func (this *stubDecorator) diffAbi(ctx ModuleContext) {
    // Catch any ABI changes compared to the checked-in definition
    // ...
    ctx.Build(pctx, android.BuildParams{
        Rule: stgdiff,
        // ...
        Args: map[string]string{
            "args": "--format=small",
        },
    })
    // Also ensure the next API level is compatible
    // ...
    ctx.Build(pctx, android.BuildParams{
        Rule: stgdiff,
        // ...
        Args: map[string]string{
            "args": "--format=small --ignore=interface_addition",
        },
    })
}
```

`--ignore=interface_addition` 标志是关键：它允许在下一 API 级别中出现新符号，但会标记任何移除或签名变更。

#### ABI 监控流程

```mermaid
graph TD
    SRC["Implementation .so<br/>(from real cc_library_shared)"] --> STG["STG Tool<br/>Extract ABI from DWARF"]
    HDR["NDK Header List<br/>(ndk_abi_headers.txt)"] --> STG
    SYM["Symbol List<br/>(abi_symbol_list.txt)"] --> STG
    STG --> DUMP["ABI Dump<br/>(abi.stg)"]
    PREBUILT["Prebuilt ABI Dump<br/>(prebuilts/abi-dumps/ndk/)"] --> DIFF["stgdiff Tool"]
    DUMP --> DIFF
    DIFF -->|Match| PASS["Build passes"]
    DIFF -->|Mismatch| FAIL["Build FAILS<br/>Run update_ndk_abi.sh"]

    style FAIL fill:#dc143c,color:white
    style PASS fill:#50c878,color:white
```

#### Bionic 例外

有趣的是，bionic 库目前被豁免于 ABI 监控：

```go
// build/soong/cc/ndk_library.go (lines 350-365)
func (this *stubDecorator) canDumpAbi(ctx ModuleContext) bool {
    if runtime.GOOS == "darwin" {
        return false
    }
    if strings.HasPrefix(ctx.ModuleDir(), "bionic/") {
        // Bionic has enough uncommon implementation details like
        // ifuncs and asm code that the ABI tracking here has a ton
        // of false positives. That's causing pretty extreme friction
        // for development there, so disabling it until the workflow
        // can be improved.
        //
        // http://b/358653811
        return false
    }
    return ctx.Config().ReleaseNdkAbiMonitored()
}
```

这是一个务实的让步：bionic 因使用 ifunc（用于运行时分派的间接函数）和手写汇编所生成的 DWARF 信息会使 STG 工具混淆。Bionic 的 ABI 稳定性通过其他方式（CTS 测试、人工审查）来维护。

### 11.3.4 NDK 已知库注册表

每个 `ndk_library` 模块都会将自己注册到全局的已知 NDK 库列表：

```go
// build/soong/cc/ndk_library.go (lines 209-232)
func getNDKKnownLibs(config android.Config) *[]string {
    return config.Once(ndkKnownLibsKey, func() interface{} {
        return &[]string{}
    }).(*[]string)
}

func (c *stubDecorator) compilerInit(ctx BaseModuleContext) {
    c.baseCompiler.compilerInit(ctx)

    name := ctx.baseModuleName()
    // ...
    ndkKnownLibsLock.Lock()
    defer ndkKnownLibsLock.Unlock()
    ndkKnownLibs := getNDKKnownLibs(ctx.Config())
    for _, lib := range *ndkKnownLibs {
        if lib == name {
            return
        }
    }
    *ndkKnownLibs = append(*ndkKnownLibs, name)
}
```

构建系统利用该列表验证由 SDK 构建的模块是否只链接到已批准的 NDK 库。互斥锁（`ndkKnownLibsLock`）保护该列表，因为 `compilerInit()` 会在并行的 `BeginMutator` 阶段运行。

### 11.3.5 端到端：NDK 库如何构建

让我们追踪 `libcamera2ndk` 从声明到安装至系统根的完整生命周期：

```mermaid
sequenceDiagram
    participant BP as frameworks/av/camera/ndk/Android.bp
    participant SOONG as Soong Build System
    participant STUBGEN as ndkstubgen
    participant CLANG as Clang
    participant SYSROOT as NDK Sysroot
    participant STG as STG Tool
    participant ABI as prebuilts/abi-dumps/

    BP->>SOONG: ndk_library "libcamera2ndk"<br/>first_version: "24"
    SOONG->>SOONG: Generate versions [24, 25, ..., current, future]
    loop For each API level
        SOONG->>STUBGEN: libcamera2ndk.map.txt + api level
        STUBGEN-->>SOONG: stub.c + stub.map + symbol_list.txt
        SOONG->>CLANG: Compile stub.c with stub flags
        CLANG-->>SOONG: stub.o
        SOONG->>CLANG: Link with version script
        CLANG-->>SYSROOT: sysroot/usr/lib/<triple>/<api>/libcamera2ndk.so
    end

    Note over BP: Also: ndk_headers "libcamera2ndk_headers"
    BP->>SYSROOT: Copy include/camera/*.h to<br/>sysroot/usr/include/camera/

    SOONG->>STG: Real libcamera2ndk.so + header list
    STG-->>ABI: Compare ABI dump
    ABI-->>SOONG: Pass / Fail
```

---
## 11.4 LL-NDK -- 低层级 NDK

### 11.4.1 什么是 LL-NDK？

LL-NDK（低层级 NDK，Low-Level NDK）是系统库的一个子集，可供 **NDK 应用**和**供应商/产品原生代码**使用。常规 NDK 库仅对运行在应用链接器命名空间中的应用可见，而 LL-NDK 库可以跨命名空间边界访问。

典型的 LL-NDK 库是大家都会依赖的基础系统库：

| 库 | 用途 |
|---------|---------|
| `libc.so` | C 标准库 (bionic) |
| `libm.so` | 数学库 |
| `libdl.so` | 动态链接器接口 |
| `liblog.so` | Android 日志 |
| `libz.so` | zlib 压缩 |
| `libnativewindow.so` | 窗口/缓冲区管理 |
| `libsync.so` | 栅栏同步 |
| `libvulkan.so` | Vulkan graphics API |
| `libEGL.so` | EGL 接口 |
| `libGLESv1_CM.so` | OpenGL ES 1.x |
| `libGLESv2.so` | OpenGL ES 2.0+ |
| `libGLESv3.so` | OpenGL ES 3.x |
| `libmediandk.so` | 媒体框架 |
| `libbinder_ndk.so` | Binder NDK 接口 |

### 11.4.2 在 Soong 中声明 LLNDK

库通过在 `cc_library` 或 `cc_library_shared` 定义中包含 `llndk` 块，来声明自身为 LL-NDK。例如 `libnativewindow`：

```
// frameworks/native/libs/nativewindow/Android.bp (lines 72-80)
cc_library {
    name: "libnativewindow",
    llndk: {
        symbol_file: "libnativewindow.map.txt",
        unversioned: true,
        override_export_include_dirs: [
            "include",
        ],
        export_llndk_headers: [
```

以及 `libbinder_ndk`：

```
// frameworks/native/libs/binder/ndk/Android.bp (lines 77-85)
cc_library {
    name: "libbinder_ndk",
    // ...
    llndk: {
        symbol_file: "libbinder_ndk.map.txt",
    },
```

类似地，`libmediandk`：

```
// frameworks/av/media/ndk/Android.bp (lines 87-91)
cc_library_shared {
    name: "libmediandk",
    llndk: {
        symbol_file: "libmediandk.map.txt",
    },
```

### 11.4.3 LLNDK 属性

LL-NDK 属性结构在 `build/soong/cc/llndk_library.go` 中定义：

```go
// build/soong/cc/llndk_library.go (lines 30-63)
type llndkLibraryProperties struct {
    // Relative path to the symbol map.
    Symbol_file *string `android:"path,arch_variant"`

    // Whether to export headers as -isystem instead of -I.
    Export_headers_as_system *bool

    // Whether the system library uses symbol versions.
    Unversioned *bool

    // List of llndk headers to re-export.
    Export_llndk_headers []string

    // Override export include dirs for the LLNDK variant.
    Override_export_include_dirs []string

    // Whether this module can be directly depended upon by
    // vendor/product libraries.
    Private *bool

    // If true, provide headers to other LLNDK modules.
    Llndk_headers *bool

    // Marks this module as having been distributed through an apex.
    Moved_to_apex *bool
}
```

`Private` 属性值得关注：当设为 `true` 时，该库对其他 VNDK 库可见，但无法直接被供应商代码访问。这允许平台将某个库作为 VNDK 的内部实现细节使用，而无需将其暴露给所有供应商模块。

### 11.4.4 LLNDK 变换器（Mutator）

`llndk_library.go` 中的 `llndkMutator` 在构建过程中将模块标记为 LL-NDK：

```go
// build/soong/cc/llndk_library.go (lines 224-249)
func llndkMutator(mctx android.BottomUpMutatorContext) {
    m, ok := mctx.Module().(*Module)
    if !ok {
        return
    }
    if shouldSkipLlndkMutator(mctx, m) {
        return
    }

    lib, isLib := m.linker.(*libraryDecorator)
    prebuiltLib, isPrebuiltLib := m.linker.(*prebuiltLibraryLinker)

    if m.InVendorOrProduct() && isLib && lib.HasLLNDKStubs() {
        m.VendorProperties.IsLLNDK = true
    }
    if m.InVendorOrProduct() && isPrebuiltLib &&
            prebuiltLib.HasLLNDKStubs() {
        m.VendorProperties.IsLLNDK = true
    }
    // ...
}
```

该变换器会跳过已禁用、非设备目标或 NativeBridge 目标的模块：

```go
// build/soong/cc/llndk_library.go (lines 252-263)
func shouldSkipLlndkMutator(mctx android.BottomUpMutatorContext,
        m *Module) bool {
    if !m.Enabled(mctx) {
        return true
    }
    if !m.Device() {
        return true
    }
    if m.Target().NativeBridge == android.NativeBridgeEnabled {
        return true
    }
    return false
}
```

### 11.4.5 LLNDK 库列表生成

`llndk_libraries_txt` 单例模块会生成一个列出所有 LL-NDK 库的文本文件。该文件由 Make 和链接器配置生成器使用：

```go
// build/soong/cc/llndk_library.go (lines 127-138)
// llndk_libraries_txt is a singleton module whose content is a list
// of LLNDK libraries generated by Soong but can be referenced by
// other modules.
func llndkLibrariesTxtFactory() android.SingletonModule {
    m := &llndkLibrariesTxtModule{}
    android.InitAndroidArchModule(m, android.DeviceSupported,
        android.MultilibCommon)
    return m
}
```

Make 变量 `LLNDK_LIBRARIES` 由此模块设置：

```go
// build/soong/cc/llndk_library.go (lines 210-212)
func (txt *llndkLibrariesTxtModule) MakeVars(
        ctx android.MakeVarsContext) {
    ctx.Strict("LLNDK_LIBRARIES",
        strings.Join(txt.moduleNames, " "))
}
```

### 11.4.6 LL-NDK 与 NDK 对比：架构比较

```mermaid
graph TD
    subgraph "Application Process"
        APP["App .so"] --> NDKLIB["NDK Libraries<br/>(stub at build time,<br/>real at runtime)"]
        APP --> LLNDKLIB1["LL-NDK Libraries<br/>(libc, liblog, ...)"]
    end

    subgraph "Vendor Process"
        VEN["Vendor .so"] --> LLNDKLIB2["LL-NDK Libraries<br/>(same libc, liblog, ...)"]
        VEN --> VNDKLIB["VNDK Libraries"]
    end

    subgraph "System Partition"
        LLNDKLIB1 --> REAL["Real system .so files<br/>/system/lib64/"]
        LLNDKLIB2 --> REAL
    end

    style APP fill:#4a90d9,color:white
    style VEN fill:#ff8c00,color:white
    style LLNDKLIB1 fill:#50c878,color:white
    style LLNDKLIB2 fill:#50c878,color:white
    style VNDKLIB fill:#9932cc,color:white
```

关键区别：LL-NDK 库位于系统分区，但可被供应商分区的代码访问。而常规 NDK 库（如 `libcamera2ndk`）仅在应用链接器命名空间中可用。LL-NDK 库构成了系统分区和供应商分区之间最小的共享 ABI。

### 11.4.7 已移至 APEX 的 LLNDK 库

部分 LL-NDK 库已被移至 APEX 模块中。`movedToApexLlndkLibraries` 单例跟踪这些情况：

```go
// build/soong/cc/llndk_library.go (lines 74-103)
func (s *movedToApexLlndkLibraries) GenerateBuildActions(
        ctx android.SingletonContext) {
    movedToApexLlndkLibrariesMap := make(map[string]bool)
    ctx.VisitAllModuleProxies(func(module android.ModuleProxy) {
        if library, ok := android.OtherModuleProvider(ctx, module,
                LinkableInfoProvider); ok {
            if library.HasLLNDKStubs &&
                    library.IsLLNDKMovedToApex {
                movedToApexLlndkLibrariesMap[
                    library.ImplementationModuleName] = true
            }
        }
    })
    // ...
}
```

这会生成 `LLNDK_MOVED_TO_APEX_LIBRARIES` Make 变量，链接器配置生成器利用该变量设置指向 APEX 目录的命名空间回退路径。

---
## 11.5 VNDK -- 供应商原生开发套件（Vendor NDK）

### 11.5.1 供应商稳定性问题

在 Android 8.0（Oreo）之前，供应商可以链接系统（system）分区上的任何库。这造成了脆弱的耦合：当 Google 在平台版本中更新系统库时，供应商代码通常会崩溃，因为它依赖的内部符号发生了改变。这迫使每个 Android 版本都要进行痛苦的“大爆炸式”集成周期。

VNDK（供应商原生开发套件，Vendor Native Development Kit）在 Android 8.0 中引入，旨在解决这个问题。它定义了一组供应商代码**被允许**使用的系统库，并保证这些库在平台更新中保持 ABI（Application Binary Interface）兼容性。

在开始之前，关于时效性的一点说明：VNDK 自 Android 14 起已被弃用，并且如第 11.5.9 节所述，Android 17 平台已不再将自身的任何库归类为 VNDK。本节按照其设计时的形态解释 VNDK —— 该机制仍然存在于 Soong 中，因为出货设备携带冻结的 VNDK 快照（snapshots）—— 最后会将该设计映射到当前状态。

### 11.5.2 VNDK 架构

```mermaid
graph TD
    subgraph "System Partition (/system)"
        SYSLIBS["System-only Libraries<br/>(libgui, libui, libsurfaceflinger, ...)"]
        LLNDK["LL-NDK Libraries<br/>(libc, libm, libdl, liblog, ...)"]
        VNDK_CORE["VNDK-Core Libraries<br/>(libcutils, libutils, libbase, ...)"]
        VNDK_SP["VNDK-SP Libraries<br/>(Same-Process HALs:<br/>libhardware, libc++, ...)"]
    end

    subgraph "Vendor Partition (/vendor)"
        VENDOR["Vendor Libraries<br/>& HAL Implementations"]
    end

    VENDOR -->|Allowed| LLNDK
    VENDOR -->|Allowed| VNDK_CORE
    VENDOR -->|Allowed| VNDK_SP
    VENDOR -.->|BLOCKED| SYSLIBS

    style SYSLIBS fill:#dc143c,color:white
    style LLNDK fill:#50c878,color:white
    style VNDK_CORE fill:#4a90d9,color:white
    style VNDK_SP fill:#7b68ee,color:white
    style VENDOR fill:#ff8c00,color:white
```

VNDK 被分为若干类别：

| 类别 | 描述 | 示例 |
|----------|-------------|---------|
| VNDK-Core | 标准 VNDK 库 | `libcutils`、`libutils`、`libbase` |
| VNDK-SP | 同进程（Same-Process）VNDK 库（可以与供应商库一同加载到供应商进程中） | `libhardware`、`libc++`、`libhidlbase` |
| VNDK-Private | 供应商代码不能直接使用的 VNDK 库 | VNDK 的内部依赖项 |
| LL-NDK | 最低层级 NDK（跨分区） | `libc`、`libm`、`liblog` |

### 11.5.3 Soong 中的 VNDK 声明

一个库通过在构建文件中包含 `vndk` 块来声明自身为 VNDK。这些属性定义在 `build/soong/cc/vndk.go` 中：

```go
// build/soong/cc/vndk.go (lines 45-77)
type VndkProperties struct {
    Vndk struct {
        // declared as a VNDK or VNDK-SP module.
        Enabled *bool

        // declared as a VNDK-SP module, which is a subset of VNDK.
        // All these modules are allowed to link to VNDK-SP or LL-NDK
        // modules only.
        Support_system_process *bool

        // declared as a VNDK-private module.
        // Only available to other VNDK modules, not to vendor code.
        Private *bool

        // Extending another module
        Extends *string
    }
}
```

典型的 VNDK 声明示例如下：

```
cc_library_shared {
    name: "libcutils",
    vendor_available: true,
    vndk: {
        enabled: true,
    },
    // ...
}
```

对于 VNDK-SP（同进程）库：

```
cc_library_shared {
    name: "libhardware",
    vendor_available: true,
    vndk: {
        enabled: true,
        support_system_process: true,
    },
    // ...
}
```

### 11.5.4 VNDK 链接类型检查

构建系统在构建时强制执行 VNDK 依赖规则。链接约束如下：

| 模块类型 | 可以链接到 |
|-------------|------------|
| **Vendor** | LL-NDK、VNDK-Core、VNDK-SP、其他供应商库 |
| **VNDK-Core** | LL-NDK、VNDK-Core、VNDK-SP |
| **VNDK-SP** | 仅 LL-NDK、VNDK-SP |
| **System** | 任何系统库 |

这些规则创建了严格的层次结构：

```mermaid
graph BT
    LLNDK_LAYER["LL-NDK<br/>(libc, libm, liblog, ...)"]
    VNDKSP_LAYER["VNDK-SP<br/>(libc++, libhardware, ...)"]
    VNDKCORE_LAYER["VNDK-Core<br/>(libcutils, libutils, ...)"]
    VENDOR_LAYER["Vendor Libraries"]

    VENDOR_LAYER --> VNDKCORE_LAYER
    VENDOR_LAYER --> VNDKSP_LAYER
    VENDOR_LAYER --> LLNDK_LAYER
    VNDKCORE_LAYER --> VNDKSP_LAYER
    VNDKCORE_LAYER --> LLNDK_LAYER
    VNDKSP_LAYER --> LLNDK_LAYER

    style LLNDK_LAYER fill:#50c878,color:white
    style VNDKSP_LAYER fill:#7b68ee,color:white
    style VNDKCORE_LAYER fill:#4a90d9,color:white
    style VENDOR_LAYER fill:#ff8c00,color:white
```

如果 VNDK-SP 库尝试链接到 VNDK-Core 库，构建将以链接类型错误失败。这种严格的层次结构防止了困扰 Android Oreo 之前版本的循环依赖问题。

### 11.5.5 VNDK 库列表文件

构建系统会生成若干列举 VNDK 的文本文件：

```go
// build/soong/cc/vndk.go (lines 23-29)
const (
    llndkLibrariesTxt       = "llndk.libraries.txt"
    vndkCoreLibrariesTxt    = "vndkcore.libraries.txt"
    vndkSpLibrariesTxt      = "vndksp.libraries.txt"
    vndkPrivateLibrariesTxt = "vndkprivate.libraries.txt"
    vndkProductLibrariesTxt = "vndkproduct.libraries.txt"
)
```

每个文件都有版本信息：

```go
// build/soong/cc/vndk.go (lines 78-83)
func insertVndkVersion(filename string, vndkVersion string) string {
    if index := strings.LastIndex(filename, "."); index != -1 {
        return filename[:index] + "." + vndkVersion +
            filename[index:]
    }
    return filename
}
```

因此，对于 VNDK 版本 34，文件名变为 `vndkcore.libraries.34.txt`、`vndksp.libraries.34.txt` 等。

### 11.5.6 VNDK 预构建快照

当 Google 发布新的平台版本时，同时也会发布一个 VNDK 快照 —— 一组用于之前版本的预构建 VNDK 库。这允许供应商使用旧平台的 VNDK 而无需重新构建。`vndk_prebuilt_shared` 模块类型处理这一情形：

```go
// build/soong/cc/vndk_prebuilt.go (lines 51-73)
type vndkPrebuiltProperties struct {
    VndkProperties

    // VNDK snapshot version.
    Version *string

    // Target arch name of the snapshot.
    Target_arch *string

    // If the prebuilt snapshot lib is built with 32-bit binder.
    Binder32bit *bool

    // Prebuilt files for each arch.
    Srcs []string `android:"arch_variant"`

    // Flags for linking.
    Export_flags []string `android:"arch_variant"`

    // Check the prebuilt ELF files.
    Check_elf_files *bool `android:"arch_variant"`
}
```

VNDK 预构建声明：

```
// Example from build/soong/cc/vndk_prebuilt.go comments
vndk_prebuilt_shared {
    name: "libfoo",
    version: "27",
    target_arch: "arm64",
    vendor_available: true,
    product_available: true,
    vndk: {
        enabled: true,
    },
    export_include_dirs: [
        "include/external/libfoo/vndk_include"
    ],
    arch: {
        arm64: {
            srcs: ["arm/lib64/libfoo.so"],
        },
        arm: {
            srcs: ["arm/lib/libfoo.so"],
        },
    },
}
```

预构建模块与设备配置相匹配：

```go
// build/soong/cc/vndk_prebuilt.go (lines 186-198)
func (p *vndkPrebuiltLibraryDecorator) MatchesWithDevice(
        config android.DeviceConfig) bool {
    arches := config.Arches()
    if len(arches) == 0 ||
            arches[0].ArchType.String() != p.arch() {
        return false
    }
    if config.BinderBitness() != p.binderBit() {
        return false
    }
    if len(p.properties.Srcs) == 0 {
        return false
    }
    return true
}
```

### 11.5.7 链接器命名空间隔离

VNDK 的稳定性保证在运行时通过动态链接器的命名空间隔励来强制执行。配置由位于 `system/linkerconfig/` 的 `linkerconfig` 工具生成。

`system/core/rootdir/etc/ld.config.txt` 中的静态 `ld.config.txt` 现在只包含一个重定向：

```
# This file is no longer in use.
# Please update linker configuration generator instead.
# You can find the code from /system/linkerconfig
```

生成的配置（在 `system/linkerconfig/testdata/golden_output/vendor_with_vndk/ld.config.txt` 的测试黄金文件中可见）展示了命名空间架构：

对于 **vendor** 部分：

```
[vendor]
additional.namespaces = ...,system,vndk
namespace.default.isolated = true
namespace.default.search.paths = /odm/${LIB}
namespace.default.search.paths += /vendor/${LIB}
namespace.default.search.paths += /vendor/${LIB}/hw
namespace.default.search.paths += /vendor/${LIB}/egl
```

`default` 命名空间中的供应商代码只能从 `/odm/${LIB}` 和 `/vendor/${LIB}` 加载库。要访问系统库，它必须通过到其他命名空间的显式链接：

```
namespace.default.links = rs,system,vndk,...
namespace.default.link.system.shared_libs = libc.so:libm.so:libdl.so:
    liblog.so:libbinder_ndk.so:libmediandk.so:libnativewindow.so:
    libvulkan.so:libEGL.so:libGLESv1_CM.so:libGLESv2.so:libGLESv3.so:
    libsync.so:libvndksupport.so:...
namespace.default.link.vndk.shared_libs = libcutils.so:libutils.so:
    libbase.so:libhidlbase.so:libc++.so:...
```

`link.system.shared_libs` 列表对应 LL-NDK 库。
`link.vndk.shared_libs` 列表对应 VNDK 库。

```mermaid
graph TD
    subgraph "Vendor Process Namespaces"
        DEF["default namespace<br/>/vendor/lib64/<br/>/odm/lib64/"]
        SYS["system namespace<br/>/system/lib64/"]
        VNDK_NS["vndk namespace<br/>/apex/com.android.vndk.v*/lib64/"]
    end

    DEF -->|"LL-NDK libs<br/>(libc, liblog, ...)"| SYS
    DEF -->|"VNDK libs<br/>(libcutils, ...)"| VNDK_NS

    DEF -.->|"BLOCKED:<br/>libgui, libui,<br/>other internal libs"| SYS

    style DEF fill:#ff8c00,color:white
    style SYS fill:#4a90d9,color:white
    style VNDK_NS fill:#9932cc,color:white
```

### 11.5.8 VNDK-SP：同进程库

VNDK-SP（同进程，Same-Process）库是一个特殊的子集，可以在不经过 IPC 边界的情况下加载到与供应商代码相同的进程中。这对于作为共享库直接加载到系统进程中的 HAL（例如，加载到 SurfaceFlinger 中的图形 HAL）是必要的。

VNDK-SP 的关键约束比常规 VNDK 更严格：VNDK-SP 库只能依赖其他 VNDK-SP 库或 LL-NDK 库。这防止了在同一进程中加载的系统代码和供应商代码之间出现循环依赖。

### 11.5.9 VNDK 弃用：Android 17 中的状态

从 Android 14 开始，Google 开始淘汰 VNDK，到 Android 17 时，对于*新*平台代码而言，淘汰实际上已经完成。供应商 API 级别（`RELEASE_BOARD_API_LEVEL`，在 `build/release/flag_values/` 中配置）取代 VNDK 版本，成为系统/供应商兼容性的调节器，并且供应商代码直接链接到系统库，命名空间隔离由链接器配置生成器提供，而非专门的 VNDK 目录。

最明显的证据在源代码树本身中：在 Android 17 源代码中，**任何 `frameworks/`、`system/` 或 `hardware/` 模块中都没有留下 `vndk: {}` 块**。像 `libcutils` 和 `libutils` 这样本章前面几节列为 VNDK-Core 的库，根本不再携带 `vndk:` 属性 —— 它们是普通的 `cc_library` 模块，在仍需要供应商访问的地方设有 `vendor_available: true`。VNDK 仅作为**冻结的预构建快照**保留在 `prebuilts/vndk/`（从 `v31` 到 `v34`）下，这样，基于例如 VNDK 34 构建的旧供应商镜像仍能在较新的系统镜像上运行。没有 `v35`、`v36` 或 `v37` 快照，因为平台不再在每个版本中产生新的 VNDK。

因此，本节描述的 Soong 机制 —— `vndk.go`、`vndk_prebuilt_shared` 模块类型、`vndkcore.libraries.<ver>.txt` 系列文件 —— 仍保留在 `build/soong/cc/` 中，是为了*消费*那些冻结的快照，而不是创建新的。请将本节视为历史记录和向后兼容机制，而不是对全新 Android 17 构建中库如何分类的描述；对于当前构建，第 11.4 节的 LL-NDK 层是有效的系统/供应商 ABI 边界。
## 11.6 NDK（原生开发套件）框架绑定

NDK 并不仅仅暴露底层系统函数。它还为主要 Android 框架服务提供 C 语言绑定：Camera（相机）、Media（媒体）和 Binder。这些绑定遵循一致的架构：一个 C API 层封装内部 C++ 框架对象，并严格控制符号可见性。

### 11.6.1 Camera NDK（原生相机库，`libcamera2ndk`）

Camera NDK 位于 `frameworks/av/camera/ndk/`。它通过 C 函数暴露了 Camera2 API——与 Java 的 `android.hardware.camera2` 包使用的相机流水线相同。

#### 源码结构

```cpp
// frameworks/av/camera/ndk/
impl/
  ACameraManager.cpp       // 内部实现
  ACameraMetadata.cpp      // 元数据包装器
  ACameraDevice.cpp        // 设备管理
  ACaptureRequest.cpp      // 拍照请求构建器
include/
  camera/
    NdkCameraManager.h     // 公共 C API
    NdkCameraMetadata.h
    NdkCameraDevice.h
    NdkCaptureRequest.h
    NdkCameraError.h
Android.bp                  // Soong 构建定义
libcamera2ndk.map.txt       // 符号可见性映射
```

#### NDK 和头文件声明

Camera NDK 在同一个 `Android.bp` 中声明其桩库和头文件：

```bp
// frameworks/av/camera/ndk/Android.bp (节选)
ndk_library {
    name: "libcamera2ndk",
    symbol_file: "libcamera2ndk.map.txt",
    first_version: "24",
    exports: [
        "include/camera/NdkCameraManager.h",
        "include/camera/NdkCameraMetadata.h",
        "include/camera/NdkCameraDevice.h",
        "include/camera/NdkCaptureRequest.h",
        "include/camera/NdkCameraError.h",
    ],
}
```

#### 实现模式

Camera NDK 函数遵循统一的模式：一个薄 C 封装层，将调用委托给内部 C++ 实现。以 `ACameraManager_create()` 为例：

```cpp
// frameworks/av/camera/ndk/impl/ACameraManager.cpp
camera_status_t ACameraManager_create(
        ACameraManager** outManager) {
    ATRACE_CALL();
    CameraManagerGlobal& global =
            CameraManagerGlobal::getInstance();
    return global.createManager(outManager);
}
```

以及 `ACameraDevice_close()`：

```cpp
// frameworks/av/camera/ndk/impl/ACameraDevice.cpp
camera_status_t ACameraDevice_close(
        ACameraDevice* device) {
    ATRACE_CALL();
    if (device == nullptr) return ACAMERA_ERROR_INVALID_PARAMETER;
    return device->close();
}
```

`EXPORT` 宏定义为 `__attribute__((visibility("default")))`，且库以 `-fvisibility=hidden` 编译。这确保只有显式标记为 `EXPORT` 的函数才会出现在共享库的动态符号表中：

```txt
# libcamera2ndk.map.txt (节选)
LIBCAMERA2NDK_24 {
  global:
    ACameraManager_create;
    ACameraManager_delete;
    ACameraManager_getCameraIdList;
    ACameraManager_getCameraCharacteristics;
    ACameraDevice_close;
    # ... 其他公共符号
  local: *;
};
```

#### 系统（Vendor）与非系统变体

Camera NDK 有两个变体。标准库（`libcamera2ndk`）使用框架内部的 `CameraService` Binder 接口：

```bp
// 标准变体
cc_library_shared {
    name: "libcamera2ndk",
    srcs: ["impl/*.cpp"],
    shared_libs: [
        "libcamera_client",     // CameraService 客户端
    ],
}
```

系统变体（`libcamera2ndk_vendor`）改用 AIDL 相机服务 HAL 接口，允许系统代码在不经过系统相机服务的情况下访问相机。

#### Camera NDK 调用流程

```mermaid
sequenceDiagram
    participant App as 原生应用
    participant Ndk as libcamera2ndk
    participant Cam as CameraManagerGlobal
    participant CS as CameraService (Binder)
    participant HAL as 相机 HAL

    App->>Ndk: ACameraManager_create()
    Ndk->>Cam: CameraManagerGlobal::getInstance()
    Cam->>CS: 通过 Binder 连接
    CS->>HAL: 打开相机设备

    App->>Ndk: ACameraDevice_createCaptureRequest()
    Ndk->>Cam: 创建拍照请求
    Cam-->>Ndk: ACameraCaptureRequest*
    Ndk-->>App: 返回请求对象

    App->>Ndk: ACameraCaptureSession_capture()
    Ndk->>Cam: 提交请求到流水线
    Cam->>HAL: 配置并触发拍照
    HAL-->>Cam: 图像数据
    Cam-->>App: 通过回调提供图像
```

### 11.6.2 Media NDK（原生媒体库，`libmediandk`）

Media NDK 位于 `frameworks/av/media/ndk/`，提供对媒体编解码器、提取器、DRM 和图像读取器的原生访问。

#### 源码结构

```cpp
// frameworks/av/media/ndk/
NdkMediaCodec.cpp        // 公共 API 封装层
NdkMediaExtractor.cpp
NdkMediaDrm.cpp
NdkImageReader.cpp
NdkMediaMuxer.cpp
NdkMediaError.h
impl/
  AMediaCodecImpl.cpp    // 内部实现
  AMediaExtractorImpl.cpp
include/
  media/
    NdkMediaCodec.h      // 公共头文件
    NdkMediaExtractor.h
    NdkMediaDrm.h
    NdkImageReader.h
    NdkMediaError.h
    NdkMediaFormat.h
    NdkMediaMuxer.h
```

#### NDK 声明

```bp
// frameworks/av/media/ndk/Android.bp (节选)
ndk_library {
    name: "libmediandk",
    symbol_file: "libmediandk.map.txt",
    first_version: "21",
    unversioned: true,
    unique_host_soname: false,
    exports: [
        "include/media/NdkMediaCodec.h",
        "include/media/NdkMediaExtractor.h",
        "include/media/NdkMediaDrm.h",
        "include/media/NdkImageReader.h",
        "include/media/NdkMediaFormat.h",
        "include/media/NdkMediaMuxer.h",
        "include/media/NdkMediaError.h",
    ],
}
```

Media NDK 是使用最广泛的 NDK 库之一。它在 API 21 中引入，并在此后大幅扩展。该库也被标记为 LL-NDK，使得系统代码可以访问：

```bp
// frameworks/av/media/ndk/Android.bp (节选)
llndk_library {
    name: "libmediandk",
    symbol_file: "libmediandk.map.txt",
    export_include_dirs: ["include"],
}
```

#### 关键 API

Media NDK 暴露了几个主要的 API 族：

**MediaCodec（媒体编解码器）** -- 硬件加速的视频/音频编码和解码：

- `AMediaCodec_createDecoderByType()` -- 根据 MIME 类型创建解码器
- `AMediaCodec_configure()` -- 用格式参数进行配置
- `AMediaCodec_start()` / `AMediaCodec_stop()` -- 生命周期管理
- `AMediaCodec_dequeueInputBuffer()` / `AMediaCodec_queueInputBuffer()`
- `AMediaCodec_dequeueOutputBuffer()` / `AMediaCodec_releaseOutputBuffer()`

**MediaExtractor（媒体提取器）** -- 容器格式解封装：

- `AMediaExtractor_new()` -- 创建提取器
- `AMediaExtractor_setDataSource()` -- 设置输入源
- `AMediaExtractor_getTrackCount()` / `AMediaExtractor_getTrackFormat()`
- `AMediaExtractor_readSampleData()` -- 读取压缩样本数据

**ImageReader（图像读取器）** -- 从相机或视频获取图像缓冲区：

- `AImageReader_new()` -- 按格式和尺寸创建读取器
- `AImageReader_acquireNextImage()` -- 获取下一帧可用图像
- `AImage_getPlaneData()` -- 访问像素数据

### 11.6.3 Binder NDK（原生 Binder 库，`libbinder_ndk`）

Binder NDK 位于 `frameworks/native/libs/binder/ndk/`，提供了 Android Binder IPC（进程间通信）机制的 C 语言接口。这对于需要从原生代码访问的 AIDL 服务至关重要。

#### 源码结构

```cpp
// frameworks/native/libs/binder/ndk/
include/
  android/
    binder_auto_utils.h
    binder_enums.h
    binder_internal.h
    binder_status.h
    ibinder.h
    parcel.h
    process_state.h
    service_manager.h
    stability.h
    status.h
ibinder.cpp               // AIBinder 实现
parcel.cpp                // AParcel 实现
service_manager.cpp       // AServiceManager 实现
process_state.cpp
stability.cpp
Android.bp
libbinder_ndk.map.txt
```

#### NDK 和 LLNDK 声明

Binder NDK 既是 NDK 库（供应用使用），也是 LL-NDK 库（供系统代码使用）：

```bp
// frameworks/native/libs/binder/ndk/Android.bp (节选)
ndk_library {
    name: "libbinder_ndk",
    symbol_file: "libbinder_ndk.map.txt",
    first_version: "29",
    exports: [
        "include/android/ibinder.h",
        "include/android/parcel.h",
        "include/android/process_state.h",
        "include/android/service_manager.h",
        "include/android/status.h",
    ],
}

llndk_library {
    name: "libbinder_ndk",
    symbol_file: "libbinder_ndk.map.txt",
    export_include_dirs: ["include"],
}
```

#### 实现模式

Binder NDK 将 `libbinder` 的 C++ 类封装成与 C 兼容的类型。`ibinder.cpp` 的实现展示了这种模式：

```cpp
// frameworks/native/libs/binder/ndk/ibinder.cpp (节选)
struct AIBinder {
    AIBinder(const sp<BBinder>& binder)
        : mBinder(binder) {}
    sp<BBinder> mBinder;
    // ... 其他内部状态
};

AIBinder* AIBinder_new(
        AIBinder_Class* clazz, void* userData) {
    sp<BBinder> impl =
            sp<BBinder>::make(clazz->mClass, userData);
    return new AIBinder(impl);
}
```

#### 关键 API

Binder NDK 提供：

**服务管理：**

- `AServiceManager_addService()` -- 注册服务
- `AServiceManager_getService()` -- 按名称查找服务
- `AServiceManager_waitForService()` -- 阻塞直到服务出现

**Binder 对象：**

- `AIBinder_Class_define()` -- 定义 Binder 接口类
- `AIBinder_new()` -- 创建本地 Binder 对象
- `AIBinder_prepareTransaction()` / `AIBinder_transact()` -- IPC 调用
- `AIBinder_linkToDeath()` / `AIBinder_unlinkToDeath()` -- 死亡通知

**Parcel（数据包）：**

- `AParcel_writeInt32()` / `AParcel_readInt32()` -- 基本类型序列化/反序列化
- `AParcel_writeString()` / `AParcel_readString()` -- 字符串序列化/反序列化
- `AParcel_writeStrongBinder()` / `AParcel_readStrongBinder()` -- 传递 Binder 对象

**AIDL 集成：**
为 NDK 后端生成的 AIDL 代码会生成 C++ 包装器，这些包装器通过 `libbinder_ndk` 的 C API 进行调用。这使得在 AIDL 中定义的服务可以用纯原生代码实现和使用，而无需任何 Java 依赖。

#### Binder NDK 调用流程

```mermaid
sequenceDiagram
    participant Client as 原生客户端
    participant Ndk as libbinder_ndk
    participant Bp as BpBinder (C++)
    participant Driver as /dev/binder
    participant Bn as BBinder (C++)
    participant Server as 原生服务

    Client->>Ndk: AServiceManager_getService("foo")
    Ndk->>Bp: ServiceManager::getService()
    Bp->>Driver: ioctl (事务)
    Driver-->>Bn: 交付事务
    Bn-->>Server: 处理请求
    Server-->>Client: 返回 AIBinder*

    Client->>Ndk: AIBinder_transact(code, &parcel)
    Ndk->>Bp: transact()
    Bp->>Driver: ioctl
    Driver-->>Bn: 向上调用到 Server
    Server->>Ndk: AIBinder_onTransact()
```

### 11.6.4 框架绑定架构总结

所有三种框架绑定都共享一种通用架构：

```mermaid
graph TD
    A[C 应用程序] -->|调用| B[NDK C 函数]
    B -->|EXPORT 可见性| C[libndkfoo.so]
    C -->|委托| D[内部 C++ 类]
    D -->|Binder IPC| E[框架服务]

    subgraph "实现细节"
        C
        D
    end
    subgraph "框架层"
        E
    end
```

其模式总是：

1. **C 头文件**（如 `NdkFoo.h`）——定义带有不透明指针类型的公共 API
2. **C 源文件**（如 `NdkFoo.cpp`）——标记有 `EXPORT` 的薄封装层
3. **C++ 实现**（如 `impl/AFoo.cpp`）——使用框架 API 的实际逻辑
4. **符号映射文件**（如 `libfoo.map.txt`）——控制导出哪些符号
5. **可见性控制**——`-fvisibility=hidden` 与 `EXPORT` 宏结合

### 11.6.5 原生活动线程（Rust）——纯原生服务进程

11.6.1 至 11.6.3 节介绍了 NDK *绑定*——即允许原生代码访问用 Java 或 C++ 实现的框架子系统的 C API。API 级别 37 增加了一项配套能力：一个纯原生应用进程，该进程可托管 `ANativeService` 实例，且完全不会加载 JVM（Java 虚拟机）。其实现位于 `frameworks/base/libs/native_activity_thread/`，这是一个 Rust crate（`libnative_activity_thread`），由 zygote 派生的进程加载，且该进程的清单中声明了原生服务入口点。本小节将介绍该 crate 的功能，以及它为何代表了 Android 承载应用代码方式的结构性变化。

#### ANativeService 契约

公共 C 接口位于 `frameworks/native/include/android/native_service.h`，其中的每个符号都标注了 `__INTRODUCED_IN(37)`。服务句柄是不透明的，入口点是一个由加载器按名称解析的自由函数，生命周期回调通过设置函数*注册*，而非填充到结构中：

```c
// frameworks/native/include/android/native_service.h (节选)
typedef struct ANativeService ANativeService;

typedef void (*ANativeService_onBind)(
        ANativeService* service, uint64_t bindToken,
        const char* intentName, int intentFd);
typedef void (*ANativeService_onUnbind)(
        ANativeService* service, uint64_t bindToken);
typedef void (*ANativeService_onRebind)(
        ANativeService* service, uint64_t bindToken);
typedef void (*ANativeService_onDestroy)(
        ANativeService* service);
typedef void (*ANativeService_onTrimMemory)(int level);

typedef void (*ANativeService_createFunc)(
        ANativeService* service, void* params, size_t paramsSize);

void ANativeService_setOnBindCallback(
        ANativeService* service, ANativeService_onBind callback)
        __INTRODUCED_IN(37);
void ANativeService_setOnUnbindCallback(
        ANativeService* service, ANativeService_onUnbind callback)
        __INTRODUCED_IN(37);
// ... 其他 setter 和 getter
```

应用的 `.so` 导出一个入口点（默认为 `ANativeService_onCreate`，可通过清单中 `<property>` 的 `android.app.PROPERTY_NATIVE_SERVICE_FUNCTION_NAME` 覆盖——这不同于 `NativeActivity` 旧式的 `android.app.func_name` 元数据）。框架会在服务实例创建时，在进程的主线程上调用该函数一次；在函数内部，应用通过 `ANativeService_setOn*Callback` 设置器注册它关心的回调。除 `onBind` 外，每个回调都接受 NULL 实现，此时系统运行一个什么都不做的默认实现。随后，框架通过在主线程上调用注册的指针来分发生命周期事件（`onBind`/`onUnbind`/`onRebind`/`onDestroy`/`onTrimMemory`），并通过每个绑定的 `uint64_t bindToken` 来标识。

这有意比 Java 的 `Service` 更窄：没有 `onStartCommand`，没有 `Application.onCreate`，没有 `Activity`。Rust 实现明确体现了第二点——当 ActivityManager 发送 `bindApplication` 请求时，处理程序只做它能做的进程级设置（重置时区、加载共享字体映射），然后*在不创建 `Application` 的情况下完成附加过程*：

```rust
// frameworks/base/libs/native_activity_thread/src/native_activity_thread.rs (节选)
fn handle_bind_application(
    &mut self, data: BindApplicationData
) {
    // 进行进程级设置
    set_timezone_from_icu(&data.time_zone);
    load_shared_font_map(&data.font_paths);

    // 发送完成信号，而不创建 Application
    self.am.attach_application_complete(
        self.process_token, data.start_seq
    );
}
```

其动机与 API 9 中的 `NativeActivity` 相同：针对延迟敏感、内存敏感或受许可证限制的代码（如游戏运行时、媒体引擎、ML 推理），没有必要为 JVM 付出代价。区别在于作用域：`NativeActivity` 分割出*一种*组件类型；而原生活动线程则分割出*整个进程*。

#### Crate 布局

该 crate 约有 2200 行 Rust 代码，分布在八个源文件和一个 bindgen 包装器中：

| 文件 | 角色 |
|------|------|
| `src/lib.rs` | 入口点 `run_native_activity_thread(start_seq)`。启动 Binder 线程池，查找 `IActivityManagerStructured`，作为 `INativeApplicationThread` 附加，运行 looper。 |
| `src/native_activity_thread.rs` | 每进程状态——服务映射、命名空间工厂、进程状态缓存。实现 `HandlerCallback<NativeApplicationThreadRequest>`。 |
| `src/native_application_thread.rs` | Binder 服务端，实现 `INativeApplicationThread`。将每个调度的方法整理为类型化的 `NativeApplicationThreadRequest` 并发送到主线程。 |
| `src/task.rs` | 基于 C `ALooper` API 的对 Rust 友好的 `Handler`。使用 `eventfd` + `mpsc::channel` 在工作从 Binder 线程到达时唤醒主线程。 |
| `src/library_loader.rs` | `NamespaceFactory`、`LinkerNamespace` 和 `LoadedLibrary`——基于 `android_create_namespace` + `android_dlopen_ext` 构建的每服务隔离链接器命名空间。 |
| `src/font.rs`、`src/preload.rs`、`src/utils.rs` | 共享字体映射加载、库预加载，以及小型 FFI/字符串辅助函数。 |
| `src/bindings.h` | 唯一的 `rust_bindgen` 包装头文件，引入 `dlext.h`、looper 头文件和 `native_service.h`，并生成 Rust 类型及 `extern "C"` 声明。 |

构建系统将该包装器连接为一个 `rust_bindgen` 模块，并以 `rlib` 形式提供给 `rust_library`：

```bp
// frameworks/base/libs/native_activity_thread/Android.bp (节选)
rust_bindgen {
    name: "libnative_activity_thread_bindgen",
    source_stem: "bindings",
    crate_name: "bindgen",
    wrapper_src: "src/bindings.h",
    // ...
}

rust_library {
    name: "libnative_activity_thread",
    srcs: [
        "src/lib.rs",
        "src/native_activity_thread.rs",
        // ...
    ],
    rustlibs: [
        ":libnative_activity_thread_bindgen",
    ],
    // ...
}
```

该 crate 的 `default_visibility` 设置为 `["//system/zygote:__subpackages__"]`——只有 zygote 可以链接它，因为只有 zygote 才应决定启动原生进程。

#### 进程启动流程

当 zygote 派生出原生应用进程时，它会调用 `run_native_activity_thread(start_seq)`。该函数永不返回，它将线程交给 `ALooper`：

```mermaid
sequenceDiagram
    participant Z as Zygote
    participant N as libnative_activity_thread
    participant L as ALooper (主线程)
    participant AM as ActivityManager

    Z->>N: run_native_activity_thread(seq)
    N->>N: ProcessState::start_thread_pool()
    N->>AM: 查找 IActivityManagerStructured
    N->>AM: attachApplicationNative(seq, …)
    AM-->>N: bindApplication(data)
    N->>N: 设置时区、字体等
    N->>AM: attach_application_complete(token, seq)
    AM-->>N: scheduleCreateService(data)
    N->>N: 创建链接器命名空间，dlopen 服务 .so
    N->>N: dlsym "ANativeService_onCreate"
    N->>N: 调用入口点，注册回调
    N->>L: 进入 looper，等待后续生命周期事件
```

有两个设计选择值得关注：

- **单一主线程，单一状态。** `NativeActivityThread` 拥有服务映射和命名空间工厂；Binder 线程从不直接接触应用状态。每个请求都通过 mpsc 通道序列化，通过注册到 looper 的 eventfd 唤醒。这精确地镜像了 Java `ActivityThread` 的 `H` 处理器，但使用了 Rust 的 `mpsc` 和明确的 eventfd，而非 `Looper` / `Message`。
- **一个 IPC 接口，两个 AIDL。** `INativeApplicationThread` 是*服务端*（框架调用进程以安排工作）；`IActivityManagerStructured` 是*客户端*（进程回调 ActivityManager 以报告进度）。这对接口用更小、纯原生的接口取代了 Java 的 `IApplicationThread` / `IActivityManager`。

#### 每服务链接器命名空间

一个原生应用进程可以托管来自不同库的多个服务，且这些库不能看到彼此的符号。`library_loader.rs` 通过为每个服务提供独立隔离的链接器命名空间来实现这一点，该命名空间通过 bionic 的 `android_create_namespace` 之上安全的 `LinkerNamespace::create` 辅助函数创建：

```rust
// frameworks/base/libs/native_activity_thread/src/library_loader.rs (节选)
impl LinkerNamespace {
    pub fn create(
        name: &CStr,
        library_path: &CStr,
        permitted_path: &CStr,
        is_shared: bool,
    ) -> Result<Self> {
        let mut flags = ANDROID_NAMESPACE_TYPE_ISOLATED;
        if is_shared {
            flags |= ANDROID_NAMESPACE_TYPE_SHARED;
        }
        let ns = unsafe {
            android_create_namespace(
                name.as_ptr(),
                library_path.as_ptr(),
                permitted_path.as_ptr(),
                ptr::null(),
                0,
                flags,
                ptr::null_mut(),
            )
        };
        if ns.is_null() {
            return Err(LoadingError::NamespaceCreation);
        }
        Ok(LinkerNamespace { ns })
    }
}
```

命名空间以 `ISOLATED` 模式构建（这样它无法看到进程中的任意库），对于共享库，还附加 `SHARED` 标志——这是框架用于 WebView 和 Java 应用类加载器的标志组合。`permitted_path` 白名单限制了命名空间可以从中加载的路径，防止一个服务访问另一个服务的私有依赖；随后显式的 `link_*` 调用将新命名空间桥接到公开库集合（NDK/LL-NDK 库、APEX 公共库、供应商和产品公共库），以便服务仍可访问本章描述的平台接口。每个 `LoadedLibrary`（`dlopen` 句柄，通过 `android_dlopen_ext` 加载）在 drop 时调用 `dlclose`，因此销毁服务时也会拆除其命名空间。

这也解释了为什么 AIDL 的 `scheduleCreateService` 携带 `zipPaths`、`libraryPaths`、`permittedLibsDir`、`libraryName` 和 `baseSymbolName`（还有 `targetSdkVersion`、`isShared` 和 `processState`），而非仅一个类名。框架无法预链接任何内容——每次服务加载都是一次全新的命名空间 + `dlopen` + `dlsym` 流程，最后将解析出的符号 `transmute` 为 `ANativeService_createFunc` 并调用它。

#### 内存裁剪与进程状态

`scheduleTrimMemory` 和 `setProcessState` 使原生进程参与与系统其余部分相同的生命周期：

```rust
// frameworks/base/libs/native_activity_thread/src/native_activity_thread.rs (节选)
fn handle_trim_memory(&self, level: i32) {
    // 仅当服务未在前台时执行
    if self.process_state >= IMPORTANCE_FOREGROUND {
        return;
    }
    if level >= TRIM_MEMORY_BACKGROUND {
        self.service.on_trim_memory(level);
    }
}
```

原生端只暴露两个裁剪级别（`UI_HIDDEN = 20`、`BACKGROUND = 40`）——有意少于 Java 的 `ComponentCallbacks2` 常量，且头文件告诉调用者使用 `>=` 比较而非相等，以便新的中间级别保持向前兼容。Rust 的守卫使用相同的 `>=` 比较来短路前台情况：当服务运行在 `IMPORTANT_FOREGROUND` 或以上时，在短暂的状态变化中不会收到 `BACKGROUND` 或更重的裁剪调用。进程状态本身通过 `setProcessState` 传入，并缓存在 `self.process_state` 中，以便此守卫可以查询。

#### 在 NDK 故事中的位置

此 crate 契合了 NDK 更广泛的演进方向：第 11.6 节中的每个 API 都以 JVM 中介的便利性换取直接 C 语言控制。Camera2、Media 和 Binder NDK 使应用*使用*框架服务而无需跨入 Java。原生活动线程则更进一步，使应用完全无需 JVM 即可*成为*框架客户端。这在任何纯原生设计讨论中都值得注意其连锁影响：

- 没有 `Application` 类，也没有 `ContextWrapper`——此进程中根本不存在 `Context`。任何需要 `Context` 的内容（平台的大多数高级 API）都无法使用。
- 仅支持服务。没有 `Activity`，没有 `BroadcastReceiver`，没有 `ContentProvider`。需要展示 UI 或接收任意广播的组件仍需要一个 Java 进程。
- 链接器命名空间隔离是*进程内*而非跨进程的：同一原生应用中的两个服务无法访问彼此的私有库，但它们共享相同的地址空间。
- 在启动过程中，`ProcessState::start_thread_pool()` 启动了 Binder 线程池，因此进程从附加那一刻起就是正常的 Binder 参与者。

对于大多数应用，使用 JVM 托管的 Service 仍然是正确的选择，因其库生态系统、工具支持以及应用二进制接口（ABI）变更保护。原生活动线程适用于那些值得为避开 JVM 付出代价的场景：长时间运行的设备端推理、每个兆字节堆内存都至关重要的音频/视频管线，以及已有自己的服务抽象层的原生代码库移植（如模拟器、运行时）。
## 11.7 NDK 翻译包

### 11.7.1 什么是 NDK 翻译包？

NDK 翻译包是一种构建系统机制，用于打包 **原生桥（NativeBridge）** 所需的库和二进制文件——该系统负责将原生代码从一种架构翻译到另一种架构（例如，在 x86 设备上运行 ARM 代码）。`ndk_translation_package` 模块类型于 2025 年在 `build/soong/cc/ndk_translation_package.go` 中引入，它收集与翻译相关的依赖，并生成可分发的 zip 归档文件。

### 11.7.2 `ndk_translation_package` 模块类型

该模块类型的注册方式如下：

```go
// build/soong/cc/ndk_translation_package.go (lines 28-29)
func init() {
    android.RegisterModuleType("ndk_translation_package",
        NdkTranslationPackageFactory)
}
```

工厂函数会创建一个面向多架构的模块：

```go
// build/soong/cc/ndk_translation_package.go (lines 32-37)
func NdkTranslationPackageFactory() android.Module {
    module := &ndkTranslationPackage{}
    module.AddProperties(&module.properties)
    android.InitAndroidMultiTargetsArchModule(module,
        android.DeviceSupported, android.MultilibCommon)
    return module
}
```

### 11.7.3 属性

`ndk_translation_package` 模块类型拥有一组丰富的依赖属性，反映了翻译的多架构特性：

```go
// build/soong/cc/ndk_translation_package.go (lines 46-80)
type ndkTranslationPackageProperties struct {
    // Dependencies with native bridge variants that should be
    // packaged (e.g. arm and arm64 on an x86_64 device)
    Native_bridge_deps proptools.Configurable[[]string]

    // Non-native bridge variants that should be packaged
    // (e.g. x86 and x86_64 on an x86_64 device)
    Device_both_deps []string

    // Non-native bridge variants with lib64
    Device_64_deps []string

    // Non-native bridge variants with lib32
    Device_32_deps []string

    // Non-native bridge first variant
    Device_first_deps []string

    // First variant, always into lib/ directories
    Device_first_to_32_deps []string

    // Dependencies for build file generation only
    Device_both_extra_allowed_deps []string
    Device_32_extra_allowed_deps   []string

    // Version for sysprops
    Version *string

    // Path to Android.bp generator
    Android_bp_gen_path *string

    // Path to product.mk generator
    Product_mk_gen_path *string

    // Whether to generate build files (default true)
    Generate_build_files *bool
}
```

### 11.7.4 依赖解析

`DepsMutator` 将每个依赖类别映射到对应的架构变体：

```go
// build/soong/cc/ndk_translation_package.go (lines 108-127)
func (n *ndkTranslationPackage) DepsMutator(
        ctx android.BottomUpMutatorContext) {
    for index, t := range ctx.MultiTargets() {
        if t.NativeBridge == android.NativeBridgeEnabled {
            ctx.AddFarVariationDependencies(t.Variations(),
                ndkTranslationPackageTag,
                n.properties.Native_bridge_deps.GetOrDefault(
                    ctx, nil)...)
        } else if t.Arch.ArchType == android.X86_64 {
            ctx.AddFarVariationDependencies(t.Variations(),
                ndkTranslationPackageTag,
                n.properties.Device_64_deps...)
            ctx.AddFarVariationDependencies(t.Variations(),
                ndkTranslationPackageTag,
                n.properties.Device_both_deps...)
        } else if t.Arch.ArchType == android.X86 {
            ctx.AddFarVariationDependencies(t.Variations(),
                ndkTranslationPackageTag,
                n.properties.Device_32_deps...)
            // ...
        }
        if index == 0 { // Primary arch
            ctx.AddFarVariationDependencies(t.Variations(),
                ndkTranslationPackageTag,
                n.properties.Device_first_deps...)
        }
    }
}
```

这使得包能够收集：

- **原生桥变体（NativeBridge variants）**——为 x86 设备编译的 ARM/ARM64 库，供翻译层使用
- **设备变体（Device variants）**——翻译宿主部分所需的 x86/x86_64 库

### 11.7.5 RISC-V 考量

依赖标签中包含对已禁用 RISC-V 模块的特殊处理：

```go
// build/soong/cc/ndk_translation_package.go (lines 90-93)
func (_ ndkTranslationPackageDepTag) AllowDisabledModuleDependency(
        target android.Module) bool {
    return target.Target().NativeBridge ==
            android.NativeBridgeEnabled &&
        target.Target().Arch.ArchType == android.Riscv64
}
```

这是前瞻性的设计：RISC-V 原生桥支持仍处于发展早期，某些翻译依赖可能还没有 RISC-V 变体。模块类型会优雅地处理缺失的 RISC-V 依赖，而不会中断构建。

### 11.7.6 包生成

`GenerateAndroidBuildActions` 方法收集所有依赖文件，并将它们打包到一个 zip 归档中：

```go
// build/soong/cc/ndk_translation_package.go (lines 129-181)
func (n *ndkTranslationPackage) GenerateAndroidBuildActions(
        ctx android.ModuleContext) {
    var files []android.PackagingSpec
    var files64 []android.PackagingSpec

    ctx.VisitDirectDepsProxy(func(child android.ModuleProxy) {
        tag := ctx.OtherModuleDependencyTag(child)
        info := android.OtherModuleProviderOrDefault(ctx, child,
            android.InstallFilesProvider)
        // ... categorize files by architecture
        files = append(files, info.PackagingSpecs...)
    })

    outZip := android.PathForModuleOut(ctx,
        ctx.ModuleName()+".zip")
    builder := android.NewRuleBuilder(pctx, ctx)
    cmd := builder.Command().
        BuiltTool("soong_zip").
        FlagWithOutput("-o ", outZip)

    // Generate build files if enabled
    if proptools.BoolDefault(
            n.properties.Generate_build_files, true) {
        outBp := n.genAndroidBp(ctx, files)
        outArm64ArmMk, outArm64Mk := n.genProductMk(ctx,
            files, files64, extraFiles, extraFiles64)
        // ...
    }

    for _, file := range files {
        cmd.
            FlagWithArg("-e ", "system/"+
                file.RelPathInPackage()).
            FlagWithInput("-f ", file.SrcPath())
    }

    builder.Build("ndk_translation_package.zip", ...)
}
```

### 11.7.7 构建文件生成

该包会生成两种类型的构建文件：

1. **Android.bp** —— 用于将翻译包作为平台构建的一部分进行构建
2. **product.mk** —— 用于包含在设备 Makefile 中

Android.bp 生成器：

```go
// build/soong/cc/ndk_translation_package.go (lines 184-199)
func (n *ndkTranslationPackage) genAndroidBp(
        ctx android.ModuleContext,
        files []android.PackagingSpec) android.Path {
    genDir := android.PathForModuleOut(ctx, "android_bp_dir")
    generator := android.PathForModuleSrc(ctx,
        proptools.String(n.properties.Android_bp_gen_path))
    builder := android.NewRuleBuilder(pctx, ctx).Sbox(
        genDir,
        android.PathForModuleOut(ctx,
            "Android.bp.sbox.textproto"),
    )
    outBp := genDir.Join(ctx, "Android.bp")
    builder.Command().
        Input(generator).
        Implicits(specsToSrcPaths(files)).
        Flag(strings.Join(
            filesRelativeToInstallDir(ctx, files), " ")).
        FlagWithOutput("> ", outBp)
    builder.Build("ndk_translation_package.Android.bp", ...)
    return outBp
}
```

product.mk 生成器会创建两个变体——一个用于 ARM64+ARM，另一个仅用于 ARM64：

```go
// build/soong/cc/ndk_translation_package.go (lines 203-239)
func (n *ndkTranslationPackage) genProductMk(
        ctx android.ModuleContext,
        files, files64, extraFiles, extraFiles64
        []android.PackagingSpec) (android.Path, android.Path) {
    // Both arches
    // ...
    builder.Command().
        Input(generator).
        FlagWithArg("--version=",
            proptools.String(n.properties.Version)).
        Flag("--arm64 --arm").
        // ...
    // ARM64 only
    // ...
    builder.Command().
        Input(generator).
        FlagWithArg("--version=",
            proptools.String(n.properties.Version)).
        Flag("--arm64").
        // ...
}
```

### 11.7.8 NDK 翻译包架构

```mermaid
graph TD
    subgraph "ndk_translation_package Module"
        PROPS["Properties<br/>native_bridge_deps<br/>device_64_deps<br/>device_32_deps"]
        DEPS["DepsMutator<br/>Resolve multi-arch<br/>dependencies"]
        GEN["GenerateAndroidBuildActions<br/>Package into .zip"]
    end

    subgraph "Inputs"
        NB_ARM["NativeBridge ARM libs<br/>(translated libraries)"]
        NB_ARM64["NativeBridge ARM64 libs<br/>(translated libraries)"]
        HOST_X86["Host x86 libs<br/>(translator runtime)"]
        HOST_X64["Host x86_64 libs<br/>(translator runtime)"]
    end

    subgraph "Outputs"
        ZIP["ndk_translation.zip<br/>system/lib/<br/>system/lib64/<br/>system/bin/"]
        BP["Android.bp<br/>(generated)"]
        MK["product_arm64_arm.mk<br/>product_arm64.mk<br/>(generated)"]
    end

    NB_ARM --> DEPS
    NB_ARM64 --> DEPS
    HOST_X86 --> DEPS
    HOST_X64 --> DEPS

    PROPS --> DEPS
    DEPS --> GEN
    GEN --> ZIP
    GEN --> BP
    GEN --> MK

    style PROPS fill:#4a90d9,color:white
    style ZIP fill:#50c878,color:white
    style BP fill:#ff8c00,color:white
    style MK fill:#ff8c00,color:white
```

### 11.7.9 与原生桥（NativeBridge）的连接

NDK 翻译包是原生桥实现的打包层。原生桥接口本身定义在 `frameworks/libs/binary_translation/native_bridge/` 中，并提供了翻译引擎需要实现的 `NativeBridgeCallbacks` 结构。翻译包将所有原生桥实现运行在设备上所需的共享库、配置文件和宿主端工具打包在一起。

在启用了原生桥的（例如，运行 ARM 应用的 x86 设备上）设备上，翻译包提供 `libnativebridge.so` 运行时加载的库，以便执行指令翻译。`Native_bridge_deps` 属性专门针对被翻译的（客户机）架构变体，而 `Device_*_deps` 属性则针对宿主机架构变体。

---
## 11.8 Android 17 中的 NDK 新增内容（API 级别 37）

Android 17 最终确定了 NDK **API 级别 37**。该级别定义在
`build/soong/android/api_levels.go` 中，其中代号 `CinnamonBun` 映射到
37（恰好在代表 Android 16 级别的 `Baklava` = 36 之后）：

```go
// build/soong/android/api_levels.go (lines 507-508)
"Baklava":     36,
"CinnamonBun": 37,
```

因此，如第 11.3.1 节所述，为直至 37 的每个级别以及 `future`（`10000`）哨兵级别都生成了存根库。本周期添加的每个 NDK 符号在 `.map.txt` 文件中都标记为 `# introduced=37`，在其头文件中标记为 `__INTRODUCED_IN(37)`，因此针对较旧 `minSdkVersion` 的构建仍然无法链接这些新的入口点。本节将对这些新符号进行分类，并介绍伴随它们的唯一一个结构性构建系统补充：*无运行时（artless）阻止名单（denylist）*。

### 11.8.1 各库的新增 API

API 37 的新增内容涉及七个 NDK 库。下表中的每一行均根据公开头文件（`__INTRODUCED_IN(37)`）和库的符号映射（`# introduced=37`）进行了验证：

| 库 | 新增 API（选择） | 头文件 |
|---------|--------------------|---------------|
| `libnativewindow` | `ANativeWindow_setProducerThrottlingEnabled`、`ANativeWindow_isProducerThrottlingEnabled` | `frameworks/native/libs/nativewindow/include/android/native_window.h` |
| `libbinder_ndk` | `AIBinder_addFrozenStateChangeCallback`、`AIBinder_removeFrozenStateChangeCallback`、`AIBinder_FrozenStateChangeCallback_new`/`_delete`、`AParcel_getDataCapacity`、`AParcel_setDataCapacity`、`APersistableBundle_putByteVector`/`getByteVector`/`getByteVectorKeys` | `frameworks/native/libs/binder/ndk/include_ndk/android/binder_ibinder.h`、`binder_parcel.h`、`persistable_bundle.h` |
| `libaaudio` | `AAudioStream_setPlaybackParameters`/`getPlaybackParameters`、`AAudioStream_flushFromFrame`、`AAudio_getFlushFromFrameSupport`、`AAudioStreamBuilder_setPartialDataCallback`/`setRoutingChangedCallback` | `frameworks/av/media/libaaudio/include/aaudio/AAudio.h` |
| `libmediandk` | `AImageReader_setDefaultBufferSize`/`setDefaultBufferDataSpace`/`setDefaultAHardwareBufferFormat`、`AImage_getTransform`、`ACodecEncoderCapabilities_getSupportedLayeringSchemas`，以及新的 `AMEDIAFORMAT_KEY_*` 键（`HORIZONTAL_FLIP`、`VIDEO_BITRATE_LAYERING`、`CSD_VVC`、`HDR_ST2094_50_INFO`） | `frameworks/av/media/ndk/include/media/NdkImageReader.h`、`NdkImage.h`、`NdkMediaCodecInfo.h`、`NdkMediaFormat.h` |
| `libc`（bionic） | `free_sized`、`free_aligned_sized`、`sched_setattr`、`sched_getattr` | `bionic/libc/include/stdlib.h`、`bionic/libc/include/sched.h` |
| `libandroid` | `android_getnetworkblockedreason`（多网络） | `frameworks/native/include/android/multinetwork.h` |

其中有几个值得仔细看看。

**`ANativeWindow` 上的生产者节流（Producer throttling）。** 当 CPU 生成帧的速度快于 GPU 消耗它们时，缓冲区队列会施加自然的背压（back-pressure）。这两个新增的访问器允许显式地打开或关闭 CPU 端的节流：

```c
// frameworks/native/libs/nativewindow/include/android/native_window.h:414
int32_t ANativeWindow_setProducerThrottlingEnabled(
        ANativeWindow* _Nonnull window, bool enabled) __INTRODUCED_IN(37);
int32_t ANativeWindow_isProducerThrottlingEnabled(
        ANativeWindow* _Nonnull window, bool* _Nonnull outEnabled) __INTRODUCED_IN(37);
```

该设置器在异步模式下无效，因为节流在该模式下始终处于启用状态。

**Binder 冻结状态回调（FrozenStateChangeCallback）。** 应用待机（App-standby）和缓存进程冻结意味着远程 Binder 的进程可能会在调用者不知情的情况下被冻结。新增的 `AIBinder_FrozenStateChangeCallback` 系列允许原生代码注册以响应状态转换，这与 C++ 的 `IBinder::FrozenStateChangeCallback` 镜像对应。这些符号与一组新的平台/`systemapi` Binder 符号一同被收集在符号映射（symbol map）中的一个新版本节点下：

```
// frameworks/native/libs/binder/ndk/libbinder_ndk.map.txt:225
LIBBINDER_NDK37 { # introduced=37
  global:
    AServiceManager_checkServiceAccess; # systemapi llndk
    AIBinder_setMinRpcThreads; # systemapi
    AServiceManager_registerLazyServiceWithFlags; # systemapi llndk
    AIBinder_FrozenStateChangeCallback_new;
    AIBinder_FrozenStateChangeCallback_delete;
    AIBinder_addFrozenStateChangeCallback;
    AIBinder_removeFrozenStateChangeCallback;
    APersistableBundle_putByteVector;
    APersistableBundle_getByteVector;
    APersistableBundle_getByteVectorKeys;
    AParcel_getDataCapacity;
    AParcel_setDataCapacity;
};
```

`# systemapi` 注释很重要：如此标记的符号（第 11.2.5 节）可供系统应用和 LL-NDK 使用者使用，但被排除在第三方应用的 sysroot 之外，因此 `AServiceManager_checkServiceAccess` 和 `AIBinder_setMinRpcThreads` 不会为普通应用扩大公开的 NDK 范围。

**bionic 中的 `free_sized` / `free_aligned_sized`。** 这些与 C23 标准库新增内容一致；如果一个调用者知道原始分配大小（或大小与对齐），就可以将其传回分配器，从而使 bionic 的 `malloc` 实现能够跳过大小查找：

```c
// bionic/libc/include/stdlib.h:197
void free_sized(void* _Nullable __ptr, size_t __size) __INTRODUCED_IN(37);
void free_aligned_sized(void* _Nullable __ptr, size_t __alignment,
                        size_t __size) __INTRODUCED_IN(37);
```

`sched_setattr`/`sched_getattr` 同样将 Linux 截止时间调度器（deadline-scheduler）属性系统调用暴露给原生代码。

### 11.8.2 无运行时（Artless）阻止名单构建机制

第 11.3.1 节介绍了 `ndk_library` 上新增的 `bypass_artless_denylist` 属性。其背后的机制位于本次周期新增的构建文件 `build/soong/cc/artless_denylist.go`（版权 2026）中。该机制用于在构建时强制执行哪些 NDK 符号可以从第 11.6.5 节所述的纯原生应用进程（即没有 Android 运行时（Android Runtime）的“无运行时”进程）中安全调用。

该文件注册了两个单例模块类型以及一个以新模式运行 `ndkstubgen` 的构建规则：

```go
// build/soong/cc/artless_denylist.go (lines 29-41)
func RegisterBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("all_artless_denylists", AllArtlessDenylistsFactory)
    ctx.RegisterModuleType("all_artless_blocked_symbol_files",
        AllArtlessBlockedSymbolFilesFactory)
}

var genNativeStubSrc = pctx.AndroidStaticRule("genNativeStubSrc",
    blueprint.RuleParams{
        Command: "$ndkStubGenerator --arch $arch --api current " +
            "--api-map $apiMap --artless-denylist $flags $in $out",
        // ...
    }, "arch", "apiMap", "flags")
```

`--artless-denylist` 标志是新增的 `ndkstubgen` 开关。该工具接收一个库的 `.map.txt` 文件，并生成一个*阻止列表*存根静态库，该库会解析在无 JVM 进程中**不安全**的符号，从而使这类进程在链接这些符号时失败。符号映射解析器新增了一个匹配的 `artless` 标签，用于将个别符号重新选择加入：

```python
# build/soong/cc/symbolfile/__init__.py (line 58, 116)
Tag('artless'),
# ...
def has_artless_tags(self) -> bool:
    return 'artless' in self.tags
```

每个 `ndk_library` 都会自动从其符号文件创建一个关联的 `<name>_denylist` 模块。而设置 `bypass_artless_denylist: true` 则会创建一个*空的*阻止列表，声明所有符号都是安全的——这就是为什么 bionic、`liblog`、OpenGL ES 库以及 `libnativewindow`（它们都不涉及 Android 运行时）会设置该属性：

```go
// build/soong/cc/ndk_library.go (lines 629-639)
if proptools.Bool(stub.properties.Bypass_artless_denylist) {
    // Create an empty denylist to satisfy all_artless_denylists, which
    // unconditionally adds dependencies for all NDK libraries.
    props := &struct{ Name *string }{
        Name: proptools.StringPtr(libName + "_denylist"),
    }
    ctx.CreateModule(ArtlessDenylistFactory, props)
    return
}
```

这些阻止列表存根使用 `-fvisibility=default` 进行编译（阻止列表必须暴露其要阻止的每个符号），这与第 11.6 节中框架绑定所使用的可见性机制相反。

### 11.8.3 API 37 所在层级位置

这 17 项新增内容完美融入了本章构建的稳定性层级。下图按层级将新增符号分组；层级之间的关系没有任何变化，只是每个层级现在包含的内容有所不同。

```mermaid
graph TD
    NDK37["API 37 additions"]

    NDK37 --> APP["App-only NDK<br/>(third-party apps)"]
    NDK37 --> SYS["systemapi / LL-NDK<br/>(system apps + vendor)"]
    NDK37 --> ART["Artless build gate<br/>(native-only processes)"]

    APP --> APPLIST["ANativeWindow throttling<br/>AAudio playback params<br/>AImageReader defaults<br/>free_sized, sched_*attr"]
    SYS --> SYSLIST["AServiceManager_checkServiceAccess<br/>AIBinder_setMinRpcThreads<br/>FrozenStateChange callbacks"]
    ART --> ARTLIST["artless tag + --artless-denylist<br/>bypass_artless_denylist<br/>per-library denylist stub"]

    style NDK37 fill:#333,color:white
    style APP fill:#4a90d9,color:white
    style SYS fill:#8b4513,color:white
    style ART fill:#ff8c00,color:white
    style APPLIST fill:#50c878,color:white
    style SYSLIST fill:#9932cc,color:white
    style ARTLIST fill:#dc143c,color:white
```

总体而言，API 37 的主题是增量式接口扩展（音频、图像、窗口背压、C23 分配器辅助工具），外加一个真正新颖的构建系统概念：无运行时阻止列表（artless denylist），它是纯原生进程故事的工具链部分，而运行时部分则是第 11.6.5 节中的 Rust crate。
## 11.9 动手尝试：编写一个原生 NDK 应用

本节将逐步指导你创建一个使用多种 NDK API 的最小原生 Android 应用。我们将构建一个原生 Activity，它会初始化窗口、记录日志并查询传感器信息。

### 11.9.1 项目结构

```
native-demo/
    AndroidManifest.xml
    Android.bp
    src/
        main.cpp
```

### 11.9.2 Manifest 文件

原生 Activity 需要一个特定的 manifest 配置：

```xml
<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.nativedemo">

    <application
        android:label="Native Demo"
        android:hasCode="false">

        <activity
            android:name="android.app.NativeActivity"
            android:exported="true"
            android:configChanges=
                "orientation|keyboardHidden|screenSize">

            <meta-data
                android:name="android.app.lib_name"
                android:value="native-demo" />

            <intent-filter>
                <action android:name=
                    "android.intent.action.MAIN" />
                <category android:name=
                    "android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
```

关键点：

- `android:hasCode="false"` -- 不含 Java/Kotlin 代码
- `android:name="android.app.NativeActivity"` -- 平台内置的原生 Activity 宿主
- `android.app.lib_name` -- 共享库的名称（不含 `lib` 前缀和 `.so` 后缀）

### 11.9.3 构建文件

使用 Soong 在 AOSP 树中构建：

```
cc_library_shared {
    name: "libnative-demo",
    srcs: ["src/main.cpp"],
    shared_libs: [
        "libandroid",
        "liblog",
        "libnativewindow",
    ],
    static_libs: [
        "libandroid_native_app_glue",
    ],
    sdk_version: "current",
    stl: "c++_shared",
    cflags: [
        "-Wall",
        "-Werror",
    ],
}
```

使用 CMake 进行外部 NDK 构建：

```cmake
cmake_minimum_required(VERSION 3.18)
project(native-demo)

add_library(native-demo SHARED src/main.cpp)

# Find the native_app_glue
find_library(log-lib log)
find_library(android-lib android)

target_link_libraries(native-demo
    android
    log
    nativewindow
)

# Enable native app glue
set(APP_GLUE_DIR ${ANDROID_NDK}/sources/android/native_app_glue)
add_library(app-glue STATIC ${APP_GLUE_DIR}/android_native_app_glue.c)
target_include_directories(app-glue PUBLIC ${APP_GLUE_DIR})
target_link_libraries(native-demo app-glue)
```

### 11.9.4 应用代码

```cpp
// src/main.cpp -- Minimal NDK native activity

#include <android/log.h>
#include <android/native_activity.h>
#include <android/sensor.h>
#include <android_native_app_glue.h>

#include <cassert>
#include <cstring>

#define LOG_TAG "NativeDemo"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGW(...) __android_log_print(ANDROID_LOG_WARN, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

// Application state
struct AppState {
    struct android_app* app;
    ASensorManager* sensorManager;
    const ASensor* accelerometer;
    ASensorEventQueue* sensorEventQueue;
    bool windowReady;
    bool running;
};

// Handle sensor events
static int handleSensorEvents(int /* fd */, int /* events */,
                              void* data) {
    auto* state = static_cast<AppState*>(data);
    ASensorEvent event;

    while (ASensorEventQueue_getEvents(
               state->sensorEventQueue, &event, 1) > 0) {
        if (event.type == ASENSOR_TYPE_ACCELEROMETER) {
            LOGI("Accelerometer: x=%.2f y=%.2f z=%.2f",
                 event.acceleration.x,
                 event.acceleration.y,
                 event.acceleration.z);
        }
    }
    return 1; // Continue receiving events
}

// Initialize sensors
static void initSensors(AppState* state) {
    state->sensorManager = ASensorManager_getInstance();
    if (state->sensorManager == nullptr) {
        LOGW("No sensor manager available");
        return;
    }

    state->accelerometer = ASensorManager_getDefaultSensor(
        state->sensorManager, ASENSOR_TYPE_ACCELEROMETER);
    if (state->accelerometer == nullptr) {
        LOGW("No accelerometer available");
        return;
    }

    state->sensorEventQueue =
        ASensorManager_createEventQueue(
            state->sensorManager, state->app->looper,
            LOOPER_ID_USER, handleSensorEvents, state);

    LOGI("Sensors initialized successfully");
}

// Enable accelerometer
static void enableSensors(AppState* state) {
    if (state->accelerometer != nullptr &&
        state->sensorEventQueue != nullptr) {
        ASensorEventQueue_enableSensor(
            state->sensorEventQueue, state->accelerometer);
        // Set event rate to 60 Hz
        ASensorEventQueue_setEventRate(
            state->sensorEventQueue, state->accelerometer,
            (1000L / 60) * 1000);
        LOGI("Accelerometer enabled");
    }
}

// Disable accelerometer
static void disableSensors(AppState* state) {
    if (state->accelerometer != nullptr &&
        state->sensorEventQueue != nullptr) {
        ASensorEventQueue_disableSensor(
            state->sensorEventQueue, state->accelerometer);
        LOGI("Accelerometer disabled");
    }
}

// Handle application commands
static void handleCmd(struct android_app* app, int32_t cmd) {
    auto* state = static_cast<AppState*>(app->userData);

    switch (cmd) {
        case APP_CMD_INIT_WINDOW:
            LOGI("Window initialized: %p", app->window);
            if (app->window != nullptr) {
                // Query window properties
                int32_t width = ANativeWindow_getWidth(app->window);
                int32_t height =
                    ANativeWindow_getHeight(app->window);
                int32_t format =
                    ANativeWindow_getFormat(app->window);
                LOGI("Window size: %dx%d, format: %d",
                     width, height, format);
                state->windowReady = true;
            }
            break;

        case APP_CMD_TERM_WINDOW:
            LOGI("Window terminated");
            state->windowReady = false;
            break;

        case APP_CMD_GAINED_FOCUS:
            LOGI("Gained focus -- enabling sensors");
            enableSensors(state);
            break;

        case APP_CMD_LOST_FOCUS:
            LOGI("Lost focus -- disabling sensors");
            disableSensors(state);
            break;

        case APP_CMD_RESUME:
            LOGI("Activity resumed");
            state->running = true;
            break;

        case APP_CMD_PAUSE:
            LOGI("Activity paused");
            state->running = false;
            break;

        case APP_CMD_DESTROY:
            LOGI("Activity destroyed");
            break;

        case APP_CMD_CONFIG_CHANGED:
            LOGI("Configuration changed");
            break;

        case APP_CMD_LOW_MEMORY:
            LOGW("Low memory warning");
            break;
    }
}

// Handle input events
static int32_t handleInput(struct android_app* /* app */,
                           AInputEvent* event) {
    int32_t type = AInputEvent_getType(event);

    if (type == AINPUT_EVENT_TYPE_MOTION) {
        float x = AMotionEvent_getX(event, 0);
        float y = AMotionEvent_getY(event, 0);
        int32_t action =
            AMotionEvent_getAction(event) &
            AMOTION_EVENT_ACTION_MASK;

        switch (action) {
            case AMOTION_EVENT_ACTION_DOWN:
                LOGI("Touch DOWN at (%.1f, %.1f)", x, y);
                return 1;
            case AMOTION_EVENT_ACTION_MOVE:
                // Suppress move logs to avoid spam
                return 1;
            case AMOTION_EVENT_ACTION_UP:
                LOGI("Touch UP at (%.1f, %.1f)", x, y);
                return 1;
        }
    }

    return 0; // Event not handled
}

// Main entry point -- called by native_app_glue
void android_main(struct android_app* app) {
    LOGI("=== Native Demo Starting ===");

    AppState state = {};
    state.app = app;
    state.running = true;

    app->userData = &state;
    app->onAppCmd = handleCmd;
    app->onInputEvent = handleInput;

    // Initialize sensors
    initSensors(&state);

    // Main event loop
    LOGI("Entering main loop");
    while (!app->destroyRequested) {
        int events;
        struct android_poll_source* source;

        // Block if not running (paused/stopped),
        // poll without blocking if running
        int timeout = state.running ? 0 : -1;

        while (ALooper_pollOnce(timeout, nullptr, &events,
                                reinterpret_cast<void**>(&source))
                   >= 0) {
            if (source != nullptr) {
                source->process(app, source);
            }

            if (app->destroyRequested) {
                break;
            }
        }

        // Application rendering/logic would go here
        if (state.running && state.windowReady) {
            // In a real app, you would:
            // 1. Lock the ANativeWindow buffer
            // 2. Draw to the buffer
            // 3. Unlock and post the buffer
            //
            // Or use EGL/Vulkan for GPU rendering
        }
    }

    // Cleanup
    if (state.sensorEventQueue != nullptr) {
        ASensorManager_destroyEventQueue(
            state.sensorManager, state.sensorEventQueue);
    }

    LOGI("=== Native Demo Exiting ===");
}
```

### 11.9.5 代码解析

#### 入口点与线程模型

原生应用粘合层（native app glue）库会创建一个新线程，并在其上调用 `android_main()`。主 UI 线程由粘合层内部的 `android_app_entry()` 函数处理，该函数通过管道（pipe）将来自 `NativeActivity` 的生命周期回调转发给应用线程。

`ALooper_pollOnce()` 调用是事件循环的核心。它等待来自三个源的事件：

- `LOOPER_ID_MAIN`（命令管道） -- 生命周期事件，如 `APP_CMD_INIT_WINDOW`
- `LOOPER_ID_INPUT`（输入队列） -- 触摸、按键和运动事件
- `LOOPER_ID_USER` 及以上 -- 自定义事件源，如传感器事件

#### 使用的 NDK API

本例使用了四个 NDK 库：

1. **`liblog`** -- `__android_log_print()` 用于日志记录
2. **`libandroid`** -- `ANativeWindow_*` 用于窗口访问，`ASensor*` 用于传感器，`AInputEvent_*` 和 `AMotionEvent_*` 用于输入，`ALooper_*` 用于事件循环
3. **`libnativewindow`** -- `ANativeWindow`（与 `libandroid` 共享）
4. **原生应用粘合层**（静态库） -- `android_app`，事件循环粘合代码

#### 事件流

```mermaid
sequenceDiagram
    participant UI as UI Thread (NativeActivity)
    participant Pipe as Command Pipe
    participant App as App Thread (android_main)
    participant Looper as ALooper

    UI->>Pipe: Write APP_CMD_INIT_WINDOW
    App->>Looper: ALooper_pollOnce()
    Looper->>App: LOOPER_ID_MAIN
    App->>App: source->process()
    App->>App: handleCmd(APP_CMD_INIT_WINDOW)

    Note over App: Window is ready,<br/>start rendering

    UI->>Pipe: Write APP_CMD_GAINED_FOCUS
    App->>Looper: ALooper_pollOnce()
    Looper->>App: LOOPER_ID_MAIN
    App->>App: handleCmd(APP_CMD_GAINED_FOCUS)
    App->>App: enableSensors()

    Note over App: Sensor events start<br/>arriving on LOOPER_ID_USER
```

### 11.9.6 构建与运行

#### 在 AOSP 内构建

如果模块放置在 AOSP 树中（例如，位于 `packages/apps/NativeDemo/` 下），使用以下命令构建：

```bash
source build/envsetup.sh
lunch <target>
m libnative-demo
```

输出的 `.so` 文件位于：
```
out/target/product/<device>/system/lib64/libnative-demo.so
```

使用 `aapt2` 或 Android Gradle 插件将其打包成 APK。

#### 使用独立 NDK 构建

如果在 AOSP 树外使用 NDK 工具链构建：

```bash
# Set NDK path
export ANDROID_NDK=/path/to/android-ndk-r27

# Create build directory
mkdir build && cd build

# Configure with CMake
cmake -DCMAKE_TOOLCHAIN_FILE=$ANDROID_NDK/build/cmake/android.toolchain.cmake \
      -DANDROID_ABI=arm64-v8a \
      -DANDROID_PLATFORM=android-26 \
      ..

# Build
cmake --build .
```

#### 在设备上运行

```bash
# Install the APK
adb install native-demo.apk

# Launch
adb shell am start -n com.example.nativedemo/.NativeActivity

# Watch logs
adb logcat -s NativeDemo:V
```

预期输出：

```
I NativeDemo: === Native Demo Starting ===
I NativeDemo: Sensors initialized successfully
I NativeDemo: Entering main loop
I NativeDemo: Window initialized: 0x7a3c4d1000
I NativeDemo: Window size: 1080x2340, format: 1
I NativeDemo: Gained focus -- enabling sensors
I NativeDemo: Accelerometer enabled
I NativeDemo: Accelerometer: x=0.18 y=0.24 z=9.77
I NativeDemo: Touch DOWN at (540.0, 1170.0)
I NativeDemo: Touch UP at (540.0, 1170.0)
```

### 11.9.7 扩展点

从这个最小示例出发，一个真正的应用需要添加以下内容：

1. **EGL/Vulkan 渲染** -- 将 `ANativeWindow_lock()` 路径替换为 `eglCreateWindowSurface()` 或 `vkCreateAndroidSurfaceKHR()`，以实现 GPU 渲染。
2. **AAudio 播放** -- 将 `libaaudio` 添加到 `shared_libs`，并使用 `AAudioStreamBuilder` 实现低延迟音频输出。
3. **相机采集** -- 添加 `libcamera2ndk`，并使用 `ACameraManager` 打开相机并将帧流传送到窗口。
4. **AIDL 服务** -- 添加 `libbinder_ndk`，并使用 AIDL 生成的 NDK 存根与系统服务通信。
5. **神经网络** -- 添加 `libneuralnetworks`，使用 NNAPI 进行设备端机器学习推理。

### 11.9.8 调试 NDK 应用

#### Logcat 过滤

使用基于标签的过滤来关注应用的输出：

```bash
# Filter by tag
adb logcat -s NativeDemo:V

# Filter by PID
adb logcat --pid=$(adb shell pidof com.example.nativedemo)

# Show native crashes
adb logcat -s DEBUG:V
```

#### 地址消毒器（Address Sanitizer, ASan）

NDK 支持 ASan 来检测内存错误。将其添加到构建配置中：

```
cc_library_shared {
    name: "libnative-demo",
    // ...
    sanitize: {
        address: true,
    },
}
```

或使用 CMake：

```cmake
target_compile_options(native-demo PRIVATE -fsanitize=address)
target_link_options(native-demo PRIVATE -fsanitize=address)
```

ASan 能够检测：

- 堆缓冲区溢出
- 栈缓冲区溢出
- 释放后使用（Use after free）
- 双重释放（Double free）
- 内存泄漏（通过 LeakSanitizer）

#### GDB / LLDB 调试

调试原生崩溃：

```bash
# Start the app in debug mode
adb shell am start -D -n com.example.nativedemo/.NativeActivity

# Attach lldb-server
adb forward tcp:1234 tcp:1234
lldb
(lldb) platform select remote-android
(lldb) platform connect connect://localhost:1234
(lldb) process attach --name native-demo
```

#### Simpleperf 性能分析

分析 NDK 代码的性能：

```bash
# Record CPU profile
adb shell simpleperf record -p $(adb shell pidof com.example.nativedemo) \
    --duration 5 -o /data/local/tmp/perf.data

# Pull and report
adb pull /data/local/tmp/perf.data
simpleperf report -i perf.data
```

### 11.9.9 常见陷阱

1. **缺少 `sdk_version`** -- 如果忘记设置 `sdk_version: "current"`，模块将链接到平台库而非 NDK 桩（stub），这意味着可能会使用并非在所有设备上都可用的符号。
2. **不同 API 级别间的 ABI 差异** -- 像 `ANativeWindow` 这样的结构体在不同 API 级别上大小可能不同。务必使用访问函数而不是直接访问结构体成员。
3. **线程安全** -- 原生应用粘合层使用管道在 UI 线程和应用线程之间通信。在没有适当同步的情况下从两个线程访问 `android_app` 字段会导致竞态条件。始终使用互斥锁：
   ```c
   pthread_mutex_lock(&app->mutex);
   // access shared state
   pthread_mutex_unlock(&app->mutex);
   ```
4. **忘记处理 `APP_CMD_TERM_WINDOW`** -- 如果在此回调之后仍持有对 `ANativeWindow` 的引用，后续对它的操作将导致崩溃。务必在 `TERM_WINDOW` 处理函数中将窗口指针置空。
5. **链接非 NDK 库** -- 如果原生代码尝试 `dlopen("libgui.so")` 或链接到非 NDK 库，在运行 Android 7.0+ 的设备上，动态链接器将在运行时拒绝加载。链接器命名空间隔离会阻止访问未在 NDK 列表中的库。
## 摘要

本章从平台构建者的角度考察了 Android NDK（原生开发套件）——不是作为 developer.android.com 的下载项，而是作为内嵌在 AOSP 源代码树中的一组构建规则、头文件模块、桩（stub）生成器和 ABI（应用二进制接口）监视器。

我们涵盖的关键架构层次如下：

| 层次 | 稳定性范围 | 关键 Soong（构建系统）模块类型 |
|-------|---------------|----------------------|
| **NDK** | 应用开发者 | `ndk_library`, `ndk_headers` |
| **LL-NDK（底层 NDK）** | 应用 + 供应商代码 | `cc_library` 中的 `llndk:` 块 |
| **VNDK（供应商 NDK）** | 供应商代码 | `cc_library` 中的 `vndk:` 块, `vndk_prebuilt_shared` |
| **NDK 翻译** | NativeBridge（原生桥接） | `ndk_translation_package` |

构建系统通过以下方式强制保持稳定性：

1. **符号映射** (`.map.txt`) 精确定义导出的 API 表面
2. **桩库** 应用在构建时链接
3. **ABI 监视** 通过 STG（符号类型图）转储和 `stgdiff` 捕获不兼容的更改
4. **头文件验证** 确保每个 NDK 头文件都是自包含且有效的 C
5. **链接器命名空间隔离** 阻止运行时访问非 NDK 库

Camera、Media 和 Binder 的框架绑定展示了通过稳定的 C API 暴露复杂 C++ 服务的标准模式：不透明指针类型、`EXPORT` 标记的包装函数、`fvisibility=hidden` 和版本脚本。

供进一步探索的关键源文件：

| 文件 | 用途 |
|------|---------|
| `build/soong/cc/ndk_library.go` | 桩库生成 |
| `build/soong/cc/ndk_headers.go` | 头文件安装 |
| `build/soong/cc/ndk_sysroot.go` | Sysroot 组装 |
| `build/soong/cc/ndk_abi.go` | ABI 监视 |
| `build/soong/cc/llndk_library.go` | LL-NDK 支持 |
| `build/soong/cc/vndk.go` | VNDK 属性 |
| `build/soong/cc/vndk_prebuilt.go` | VNDK 快照 |
| `build/soong/cc/ndk_translation_package.go` | 翻译打包 |
| `frameworks/av/camera/ndk/` | Camera NDK 实现 |
| `frameworks/av/media/ndk/` | Media NDK 实现 |
| `frameworks/native/libs/binder/ndk/` | Binder NDK 实现 |
| `system/linkerconfig/` | 链接器命名空间配置 |
| `prebuilts/ndk/current/sources/android/` | 应用胶水和 CPU 特性 |