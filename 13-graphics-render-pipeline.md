# 第 13 章：图形与渲染管线（Graphics and Render Pipeline）

Android 的图形栈（graphics stack）是 Android 开放源代码项目（AOSP）中最复杂的子系统之一。它涵盖的范围，从应用 UI 线程中的 Java `View.draw()` 调用，一路向下穿过原生 C++ 渲染库、GPU 着色器编译、硬件加速合成，直到最终从物理显示面板发出的光子。本章将通过实际的 AOSP 源代码，追踪这趟完整旅程，揭示那些让数十亿设备实现 60+ FPS 渲染的架构、数据结构、同步机制与设计决策。
## 13.1 图形栈概览

### 13.1.1 全管道概览

每一帧在 Android 屏幕上出现之前，都必须经过多个子系统的确定性路径。理解这条路径对性能分析、驱动调试和框架开发至关重要。

```mermaid
graph TD
    A["Application<br/>View.draw()"] --> B["HWUI<br/>RecordingCanvas"]
    B --> C["DisplayList<br/>(SkiaDisplayList)"]
    C --> D["RenderThread<br/>DrawFrameTask"]
    D --> E["SkiaPipeline<br/>(GL or Vulkan)"]
    E --> F["Skia<br/>(Ganesh GPU Backend)"]
    F --> G{"GPU API"}
    G -->|OpenGL ES| H["EGL / GLES<br/>Driver"]
    G -->|Vulkan| I["Vulkan<br/>Driver"]
    H --> J["GPU Hardware"]
    I --> J
    J --> K["BufferQueue"]
    K --> L["SurfaceFlinger"]
    L --> M["RenderEngine<br/>(Skia-based)"]
    M --> N["Hardware Composer<br/>(HWC)"]
    N --> O["Display Panel"]

    style A fill:#4CAF50,color:#fff
    style D fill:#2196F3,color:#fff
    style F fill:#FF9800,color:#fff
    style L fill:#9C27B0,color:#fff
    style N fill:#F44336,color:#fff
```

### 13.1.2 线程架构

Android 的渲染架构本质上是多线程的。每个应用窗口至少涉及两个渲染线程：

```mermaid
sequenceDiagram
    participant UI as UI Thread
    participant RT as RenderThread
    participant SF as SurfaceFlinger
    participant HWC as HWC HAL

    UI->>UI: View.invalidate()
    UI->>UI: Choreographer VSYNC
    UI->>UI: ViewRootImpl.performTraversals()
    UI->>UI: View.draw() → RecordingCanvas
    UI->>RT: DrawFrameTask.drawFrame()
    Note over UI,RT: UI thread blocks on sync

    RT->>RT: syncFrameState()
    RT-->>UI: Unblock UI thread
    RT->>RT: CanvasContext.draw()
    RT->>RT: SkiaPipeline.renderFrame()
    RT->>RT: Skia → GPU commands
    RT->>SF: eglSwapBuffers / vkQueuePresent

    SF->>SF: Acquire buffer
    SF->>SF: RenderEngine composition
    SF->>HWC: setLayerBuffer()
    HWC->>HWC: Hardware compose
    HWC-->>SF: presentDisplay()
```

### 13.1.3 关键源码目录

图形栈跨越 AOSP 中的多个顶级目录：

| 目录 | 用途 | 关键文件 |
|-----------|---------|-----------|
| `frameworks/native/opengl/` | EGL/GLES 加载器和包装器 | `libs/EGL/eglApi.cpp`, `libs/EGL/egl.cpp` |
| `frameworks/native/vulkan/` | Vulkan 加载器 | `libvulkan/driver.cpp`, `libvulkan/api.cpp` |
| `frameworks/base/libs/hwui/` | 硬件 UI 渲染器 | `RenderNode.h`, `renderthread/` |
| `external/skia/` | 2D 渲染引擎 | `src/gpu/ganesh/`, `include/core/` |
| `frameworks/native/services/surfaceflinger/` | 系统合成器 | `SurfaceFlinger.cpp` |
| `hardware/interfaces/graphics/` | HAL 接口 | `composer/`, `allocator/` |
| `external/angle/` | GL-on-Vulkan 转译层 | `src/libGLESv2/`, `src/libEGL/` |

### 13.1.4 管道选择

HWUI（硬件 UI 渲染器）在启动时选择其渲染后端。`Properties.h` 中的 `RenderPipelineType` 枚举列出了所有可能：

```cpp
// frameworks/base/libs/hwui/Properties.h, line 267
enum class RenderPipelineType { SkiaGL, SkiaVulkan, SkiaCpu, NotInitialized = 128 };
```

`SkiaGL` 和 `SkiaVulkan` 是两种由 GPU 支持的管道，通过 `debug.hwui.renderer` 属性（`"skiagl"` 或 `"skiavk"`）进行选择。`SkiaCpu` 是软件管道，用于没有 GPU 表面的无头环境和测试上下文；其 `SkiaCpuPipeline`（`frameworks/base/libs/hwui/pipeline/skia/SkiaCpuPipeline.h`）会禁用图像锁定，完全在 CPU 上渲染。

`RenderThread.cpp` 中的 `pipelineToString()` 辅助函数会在 `dumpsys gfxinfo` 中报告当前的活动管道：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 303
static const char* pipelineToString() {
    switch (auto renderType = Properties::getRenderPipelineType()) {
        case RenderPipelineType::SkiaGL:
            return "Skia (OpenGL)";
        case RenderPipelineType::SkiaVulkan:
            return "Skia (Vulkan)";
        case RenderPipelineType::SkiaCpu:
            return "Skia (CPU)";
        default:
            LOG_ALWAYS_FATAL("canvas context type %d not supported",
                             (int32_t)renderType);
    }
}
```

`CanvasContext.cpp`（第 88 行）中的 `CanvasContext::create()` 工厂方法会实例化正确的管道：

```cpp
// frameworks/base/libs/hwui/renderthread/CanvasContext.cpp, line 88
CanvasContext* CanvasContext::create(RenderThread& thread, bool translucent,
                                     RenderNode* rootRenderNode,
                                     IContextFactory* contextFactory,
                                     pid_t uiThreadId, pid_t renderThreadId) {
    auto renderType = Properties::getRenderPipelineType();
    switch (renderType) {
        case RenderPipelineType::SkiaGL:
            return new CanvasContext(thread, translucent, rootRenderNode,
                contextFactory,
                std::make_unique<skiapipeline::SkiaOpenGLPipeline>(thread),
                uiThreadId, renderThreadId);
        case RenderPipelineType::SkiaVulkan:
            return new CanvasContext(thread, translucent, rootRenderNode,
                contextFactory,
                std::make_unique<skiapipeline::SkiaVulkanPipeline>(thread),
                uiThreadId, renderThreadId);
        case RenderPipelineType::SkiaCpu:
            return new CanvasContext(thread, translucent, rootRenderNode,
                contextFactory,
                std::make_unique<skiapipeline::SkiaCpuPipeline>(thread),
                uiThreadId, renderThreadId);
        default:
            break;
    }
    return nullptr;
}
```

---
## 13.2 OpenGL ES

### 13.2.1 EGL/GLES 加载器架构

Android 的 OpenGL ES 实现采用加载器层架构（loader-layer architecture）。应用从不直接链接到 GPU 供应商驱动，而是链接到 `libEGL.so` 和 `libGLESv2.so`，这两个轻量级分发库（dispatch libraries）维护在 `frameworks/native/opengl/` 中。

```mermaid
graph LR
    A["Application"] --> B["libEGL.so<br/>(EGL Wrapper)"]
    A --> C["libGLESv2.so<br/>(GLES Wrapper)"]
    B --> D["EGL Layers<br/>(Optional)"]
    D --> E["Vendor EGL<br/>Driver"]
    C --> F["GL Hooks<br/>(TLS dispatch)"]
    F --> G["Vendor GLES<br/>Driver"]
    B -.->|ANGLE| H["libEGL_angle.so"]
    C -.->|ANGLE| I["libGLESv2_angle.so"]

    style B fill:#2196F3,color:#fff
    style C fill:#2196F3,color:#fff
    style E fill:#FF9800,color:#fff
    style G fill:#FF9800,color:#fff
```

### 13.2.2 EGL 连接：`egl_connection_t`

核心数据结构是 `egl_connection_t`，声明于 `egldefs.h`。它持有 EGL 和 GLES 调用的函数指针：

```cpp
// frameworks/native/opengl/libs/EGL/egldefs.h
struct egl_connection_t {
    // function tables for EGL platform calls
    platform_impl_t platform;
    // function tables for GL calls - one per GLES version
    gl_hooks_t* hooks[2];
    // handle to the loaded driver shared object
    void* dso;
};
```

全局单例 `gEGLImpl` 在 `egl.cpp`（第 33 行）中声明：

```cpp
// frameworks/native/opengl/libs/EGL/egl.cpp, line 33
egl_connection_t gEGLImpl;
gl_hooks_t gHooks[2];
gl_hooks_t gHooksNoContext;
```

### 13.2.3 驱动初始化

驱动加载在首次 EGL 调用时延迟触发。`egl.cpp` 中的 `egl_init_drivers()` 函数（第 155 行）是入口点：

```cpp
// frameworks/native/opengl/libs/EGL/egl.cpp, line 125
static EGLBoolean egl_init_drivers_locked() {
    // ...
    Loader& loader(Loader::getInstance());
    egl_connection_t* cnx = &gEGLImpl;
    cnx->hooks[egl_connection_t::GLESv1_INDEX] =
        &gHooks[egl_connection_t::GLESv1_INDEX];
    cnx->hooks[egl_connection_t::GLESv2_INDEX] =
        &gHooks[egl_connection_t::GLESv2_INDEX];
    cnx->dso = loader.open(cnx);

    // Check for layers after driver load
    if (cnx->dso) {
        LayerLoader& layer_loader(LayerLoader::getInstance());
        layer_loader.InitLayers(cnx);
    }
    return cnx->dso ? EGL_TRUE : EGL_FALSE;
}
```

`Loader::open()` 方法（位于 `Loader.cpp`）执行对供应商驱动的实际 `dlopen()`。它使用以下命名约定搜索驱动：

1. 来自 `GraphicsEnv` 命名空间的已更新驱动（游戏驱动 / 可更新驱动）
2. 内置供应商驱动：`libEGL_<name>.so`、`libGLESv2_<name>.so`
3. ANGLE（若被系统选中）：`libEGL_angle.so`

### 13.2.4 EGL API 分发

`eglApi.cpp` 中的每个公开 EGL 函数都遵循相同模式：清除线程局部错误，获取全局连接，然后通过 `platform` 函数表进行分发：

```cpp
// frameworks/native/opengl/libs/EGL/eglApi.cpp, line 40
EGLDisplay eglGetDisplay(EGLNativeDisplayType display) {
    ATRACE_CALL();
    if (egl_init_drivers() == EGL_FALSE) {
        return setError(EGL_BAD_PARAMETER, EGL_NO_DISPLAY);
    }
    clearError();
    egl_connection_t* const cnx = &gEGLImpl;
    return cnx->platform.eglGetDisplay(display);
}
```

该模式贯穿 `eglApi.cpp` 全部 660 行。`platform` 表可以直接指向供应商驱动，也可以经由可选的 EGL 层（用于调试、验证或 ANGLE 插层）。

### 13.2.5 通过线程局部存储（TLS）分发 GLES 函数

OpenGL ES 函数使用不同的分发机制——线程局部存储（Thread-Local Storage）。当 `eglMakeCurrent()` 绑定一个上下文时，会设置 TLS 钩子指向正确的驱动：

```cpp
// frameworks/native/opengl/libs/EGL/egl.cpp, line 186
void setGlThreadSpecific(gl_hooks_t const* value) {
    gl_hooks_t const* volatile* tls_hooks = get_tls_hooks();
    tls_hooks[TLS_SLOT_OPENGL_API] = value;
}
```

每个 GLES 函数（例如 `glDrawArrays`）都是一个微小的跳板函数（trampoline），从 TLS 中读取当前钩子，然后跳转到驱动实现。这些函数在构建时由 `entries.in` 和 `entries_gles1.in` 文件生成。

当没有当前上下文时，钩子指向 `gl_no_context()`（第 42 行），该函数会记录一条错误：

```cpp
// frameworks/native/opengl/libs/EGL/egl.cpp, line 42
static int gl_no_context() {
    if (egl_tls_t::logNoContextCall()) {
        const char* const error = "call to OpenGL ES API with "
                                  "no current context (logged once per thread)";
        // ...
    }
    return 0;
}
```

### 13.2.6 EGL 层

AOSP 支持通过一种层机制（layer mechanism）拦截 EGL/GLES 调用，类似于 Vulkan 层。`LayerLoader` 类基于以下信息扫描层：

- `debug.gles.layers` 系统属性
- `GraphicsEnv` 中的应用元数据
- 来自 GPU 调试应用的设置

层以共享库的形式加载，这些库实现基于 `eglGetProcAddress` 的拦截模式。

### 13.2.7 内置扩展

EGL 包装层（wrapper）公开一组内置扩展，这些扩展在包装层自身中实现，独立于供应商驱动。来自 `egl_platform_entries.cpp`（第 86 行）：

```cpp
// frameworks/native/opengl/libs/EGL/egl_platform_entries.cpp, line 86
const char* const gBuiltinExtensionString =
    "EGL_ANDROID_front_buffer_auto_refresh "
    "EGL_ANDROID_get_native_client_buffer "
    "EGL_ANDROID_presentation_time "
    "EGL_EXT_surface_CTA861_3_metadata "
    "EGL_EXT_surface_SMPTE2086_metadata "
    "EGL_KHR_get_all_proc_addresses "
    "EGL_KHR_swap_buffers_with_damage "
    ;
```

Android 特有的扩展，如 `EGL_ANDROID_native_fence_sync` 和 `EGL_ANDROID_presentation_time`，对于帧时序和与 SurfaceFlinger 同步至关重要。

### 13.2.8 MultifileBlobCache

着色器编译开销很大。AOSP 通过 `MultifileBlobCache`（位于 `frameworks/native/opengl/libs/EGL/MultifileBlobCache.cpp`，共 1097 行）实现了持久化着色器缓存。该缓存：

- 在应用多次启动间将编译后的着色器二进制文件存储在磁盘上
- 为增强鲁棒性采用多文件布局（每个缓存项一个文件）
- 在缓存超出大小限制时实现 LRU（最近最少使用）淘汰
- 使用后台工作线程执行延迟磁盘写入
- 使用 CRC 校验和验证缓存项

来自 `MultifileBlobCache.h` 的关键数据结构：

```cpp
// frameworks/native/opengl/libs/EGL/MultifileBlobCache.h, line 44
struct MultifileHeader {
    uint32_t magic;
    uint32_t crc;
    EGLsizeiANDROID keySize;
    EGLsizeiANDROID valueSize;
};
```

该缓存还维护一个「热缓存」——最近使用条目的内存映射子集，无需磁盘 I/O 即可快速访问：

```cpp
// frameworks/native/opengl/libs/EGL/MultifileBlobCache.h, line 64
struct MultifileHotCache {
    int entryFd;
    uint8_t* entryBuffer;
    size_t entrySize;
};
```

### 13.2.9 Java 绑定

Java 侧 OpenGL ES API（`android.opengl.GLES20`、`GLES30` 等）由 `frameworks/native/opengl/tools/glgen/` 生成。该代码生成器读取 OpenGL ES 规范 XML，并生成 Java 类和 JNI 桩（stub）C++ 文件。生成的桩调用原生 GLES 函数，而这些函数又通过 TLS 钩子进行分发。

```mermaid
graph TD
    A["Java: GLES30.glDrawArrays()"] --> B["JNI: android_opengl_GLES30.cpp"]
    B --> C["Native: glDrawArrays()"]
    C --> D["TLS Hook Dispatch"]
    D --> E["Vendor GLES Driver"]

    style A fill:#4CAF50,color:#fff
    style E fill:#FF9800,color:#fff
```

### 13.2.10 EGL 对象生命周期

EGL 包装层为驱动 EGL 对象维护引用计数包装，以防止应用行为不当导致的释放后使用错误：

```mermaid
graph TD
    A["App calls<br/>eglCreateContext()"] --> B["egl_context_t created<br/>(ref count = 1)"]
    B --> C["eglMakeCurrent()<br/>(ref count = 2)"]
    C --> D["App calls<br/>eglDestroyContext()"]
    D --> E["Marks for deletion<br/>(ref count = 1)"]
    E --> F["eglMakeCurrent(NONE)<br/>(ref count = 0)"]
    F --> G["Actually destroyed"]

    style B fill:#4CAF50,color:#fff
    style G fill:#F44336,color:#fff
```

`egl_object.h` 中的基类 `egl_object_t` 提供这一引用计数机制：

- `egl_display_t` —— 包装 `EGLDisplay`
- `egl_context_t` —— 包装 `EGLContext`，跟踪 GL 扩展
- `egl_surface_t` —— 包装 `EGLSurface`

### 13.2.11 线程局部错误处理

每个线程通过 `egl_tls_t` 维护自己的 EGL 错误状态：

```cpp
// frameworks/native/opengl/libs/EGL/egl_tls.cpp
// Thread-local storage for:
// - Current EGL error code
// - Current EGL context
// - "no context call" logging flag
```

每个 EGL 函数开头的 `clearError()` 调用将本线程错误重置为 `EGL_SUCCESS`，随后出现的任何错误会覆盖该值。这符合 EGL 规范要求 `eglGetError()` 返回最近一次错误的规定。

### 13.2.12 EGL 初始化序列

Android 上完整的 EGL 初始化流程：

```mermaid
sequenceDiagram
    participant App as Application
    participant EGL as libEGL.so
    participant Loader as Loader
    participant Driver as Vendor Driver

    App->>EGL: eglGetDisplay()
    EGL->>EGL: egl_init_drivers()
    EGL->>EGL: pthread_once(early_egl_init)
    Note over EGL: Fill gHooksNoContext<br/>with gl_no_context stubs
    EGL->>Loader: Loader::getInstance()
    EGL->>Loader: loader.open(cnx)
    Loader->>Loader: Determine driver path
    Loader->>Driver: dlopen("libEGL_<name>.so")
    Loader->>Driver: dlopen("libGLESv2_<name>.so")
    Loader->>Driver: Resolve all function pointers
    Loader-->>EGL: Driver loaded
    EGL->>EGL: LayerLoader.InitLayers(cnx)
    EGL-->>App: EGLDisplay handle

    App->>EGL: eglInitialize()
    EGL->>Driver: driver.eglInitialize()
    Driver-->>EGL: EGL version
    EGL-->>App: Major, Minor version

    App->>EGL: eglChooseConfig()
    EGL->>Driver: driver.eglChooseConfig()
    Driver-->>EGL: Matching configs
    EGL-->>App: Config list

    App->>EGL: eglCreateContext()
    EGL->>Driver: driver.eglCreateContext()
    Driver-->>EGL: GL context handle
    EGL->>EGL: Create egl_context_t wrapper
    EGL-->>App: EGLContext handle

    App->>EGL: eglMakeCurrent()
    EGL->>Driver: driver.eglMakeCurrent()
    EGL->>EGL: setGlThreadSpecific(driver hooks)
    Note over EGL: GL calls now dispatch<br/>to vendor driver
```

### 13.2.13 扩展字符串管理

EGL 包装层管理两组扩展：

- **内置扩展**：在包装层本身中实现（始终可用）
- **驱动扩展**：从供应商驱动透传（可用性因驱动而异）

组合后的扩展字符串通过 `eglQueryString()` 返回给应用。Android 添加了若干私有扩展：

| 扩展 | 用途 |
|------|------|
| `EGL_ANDROID_native_fence_sync` | GPU↔CPU 栅栏同步 |
| `EGL_ANDROID_presentation_time` | 帧呈现时间戳 |
| `EGL_ANDROID_front_buffer_auto_refresh` | 直接前缓冲渲染 |
| `EGL_ANDROID_get_frame_timestamps` | 每帧时序数据 |
| `EGL_ANDROID_get_native_client_buffer` | AHardwareBuffer↔EGLClientBuffer |
| `EGL_KHR_swap_buffers_with_damage` | 部分屏幕更新 |

### 13.2.14 BlobCache：单文件缓存

在 `MultifileBlobCache` 之前，Android 使用了更简单的 `BlobCache`（及 `FileBlobCache`）实现。这些实现仍保留在代码库中：

- `BlobCache.cpp` —— 带 LRU 淘汰的内存键值缓存
- `FileBlobCache.cpp` —— 扩展 BlobCache，提供文件支持的持久化
- `egl_cache.cpp` —— 将 Blob 缓存与 EGL 驱动的缓存回调集成

`egl_cache` 通过 `EGL_ANDROID_blob_cache` 扩展向驱动注册回调，允许驱动通过 AOSP 缓存基础设施存储和获取编译后的着色器。

```mermaid
graph TD
    A["GPU Driver"] -->|"set(key, value)"| B["egl_cache"]
    B --> C["MultifileBlobCache"]
    C --> D["Disk Storage"]

    E["GPU Driver"] -->|"get(key)"| B
    B --> C
    C -->|"cached value"| E

    style A fill:#FF9800,color:#fff
    style C fill:#2196F3,color:#fff
```

---
## 13.3 Vulkan

### 13.3.1 Vulkan 加载器架构（Vulkan Loader Architecture）

Android 的 Vulkan 加载器（Vulkan loader）位于 `frameworks/native/vulkan/libvulkan/`。与 EGL 不同，Vulkan 从一开始就设计为“加载器 - 层 - ICD（Installable Client Driver）”架构。Android 加载器相对轻量，因为 Vulkan 的显式 API 设计减轻了加载器的职责。

```mermaid
graph TD
    A["Application"] --> B["libvulkan.so<br/>(AOSP Loader)"]
    B --> C["API Layer<br/>(api.cpp)"]
    C --> D["Validation Layers<br/>(Optional)"]
    D --> E["Driver Layer<br/>(driver.cpp)"]
    E --> F["Vendor Vulkan HAL<br/>(vulkan.{name}.so)"]
    F --> G["GPU Hardware"]

    subgraph "Android Additions"
        H["Swapchain<br/>(swapchain.cpp)"]
        I["VkSurfaceKHR<br/>↔ ANativeWindow"]
    end

    C --> H
    H --> I
    I --> E

    style B fill:#2196F3,color:#fff
    style F fill:#FF9800,color:#fff
```

### 13.3.2 驱动加载 (`driver.cpp`)

Vulkan HAL 由 `driver.cpp` 中的 `Hal` 类加载。加载过程按优先级依次尝试多个来源：

```cpp
// frameworks/native/vulkan/libvulkan/driver.cpp, line 241
bool Hal::Open() {
    ATRACE_CALL();
    const nsecs_t openTime = systemTime();

    if (hal_.ShouldUnloadBuiltinDriver()) {
        hal_.UnloadBuiltinDriver();
    }
    if (hal_.dev_) return true;

    // Use a stub device unless we successfully open a real HAL device.
    hal_.dev_ = &stubhal::kDevice;

    int result;
    const hwvulkan_module_t* module = nullptr;

    result = LoadUpdatedDriver(&module);      // 1. Game/updated driver
    if (result == -ENOENT) {
        result = LoadBuiltinDriver(&module);  // 2. Built-in vendor or APEX driver
    }
    // ...
}
```

Android 17 将加载器缩减为两个来源。`LoadUpdatedDriver()`（第 224 行）尝试从 `GraphicsEnv` 加载 Game/可更新驱动命名空间中的驱动。如果该命名空间缺失（`-ENOENT`），则由 `LoadBuiltinDriver()`（第 202 行）加载厂商驱动——该函数现在也直接处理 APEX 场景：当 `ro.vulkan.apex` 属性被设置时，它会解析指定的 APEX 命名空间，并从那里加载 `vulkan.<name>.so`。更早的版本通过 `Hal::Open` 中单独的 `LoadDriverFromApex()` 步骤来路由 APEX 加载；该步骤已被合并到 `LoadBuiltinDriver` 中。

`LoadDriver()` 函数使用系统属性搜索厂商 HAL：

```cpp
// frameworks/native/vulkan/libvulkan/driver.cpp, line 141
const std::array<const char*, 2> HAL_SUBNAME_KEY_PROPERTIES = {{
    "ro.hardware.vulkan",
    "ro.board.platform",
}};
```

这最终会从 vendor 分区加载一个名为 `vulkan.<property_value>.so` 的共享库。

### 13.3.3 从 APEX 加载驱动

Android 支持从 APEX 模块加载 Vulkan 驱动，从而可以在不进行完整 OTA 更新的情况下更新驱动。在 Android 17 中，这一过程在 `LoadBuiltinDriver()`（第 202 行）内部处理：当 `ro.vulkan.apex` 属性指定了一个 APEX 时，内置路径会解析该 APEX 的链接器命名空间，并从那里加载 `vulkan.<name>.so`，而不是从 vendor 分区加载：

```cpp
// frameworks/native/vulkan/libvulkan/driver.cpp, line 202
int LoadBuiltinDriver(const hwvulkan_module_t** module) {
    ATRACE_CALL();
    android_namespace_t* library_namespace = nullptr;
    const char* ns_name = nullptr;

    // Builtin driver is loaded from APEX when ro.vulkan.apex is set
    auto apex_name = android::base::GetProperty(RO_VULKAN_APEX_PROPERTY, "");
    if (apex_name != "") {
        ALOGD("Loading builtin Vulkan driver from APEX: ro.vulkan.apex=%s",
              apex_name.c_str());
        std::replace(apex_name.begin(), apex_name.end(), '.', '_');
        library_namespace = android_get_exported_namespace(apex_name.c_str());
        // ...
    }
    // ... otherwise fall back to the vendor partition driver
}
```

更早的版本在 `Hal::Open` 中使用单独的 `LoadDriverFromApex()` 步骤；该步骤已被合并到 `LoadBuiltinDriver` 中，使得 APEX 和 vendor 分区的驱动加载共享同一代码路径。

### 13.3.4 实例与设备创建 (`api.cpp`)

`api.cpp` 中的 API 层负责处理实例（Instance）/ 设备（Device）的创建、层发现和函数分发。`OverrideLayerNames` 类（第 59 行）管理隐式的 Vulkan 层注入：

```cpp
// frameworks/native/vulkan/libvulkan/api.cpp, line 59
class OverrideLayerNames {
public:
    OverrideLayerNames(bool is_instance,
                       const VkAllocationCallbacks& allocator)
        : is_instance_(is_instance), allocator_(allocator),
          scope_(VK_SYSTEM_ALLOCATION_SCOPE_COMMAND),
          names_(nullptr), name_count_(0), implicit_layers_() {
        implicit_layers_.result = VK_SUCCESS;
    }
    // ...
};
```

层可通过以下方式注入：

1.  `GraphicsEnv::getDebugLayers()` —— 来自 Android 设置界面或开发者选项
2.  `debug.vulkan.layers` 系统属性 —— 用冒号分隔的层列表
3.  `debug.vulkan.layer.<N>` 属性 —— 按优先级逐个选择层

### 13.3.5 `CreateInfoWrapper` 类

`driver.cpp` 中的 `CreateInfoWrapper`（第 78 行）是一个关键的基础设施，用于清洗 `VkInstanceCreateInfo` 和 `VkDeviceCreateInfo` 结构体。它执行以下操作：

-   应用请求与 ICD 能力之间的 API 版本校验
-   扩展过滤（移除 ICD 不支持的扩展）
-   pNext 链清洗（移除无法识别的结构体）
-   层名称解析

```cpp
// frameworks/native/vulkan/libvulkan/driver.cpp, line 78
class CreateInfoWrapper {
public:
    CreateInfoWrapper(const VkInstanceCreateInfo& create_info,
                      uint32_t icd_api_version,
                      const VkAllocationCallbacks& allocator);
    CreateInfoWrapper(VkPhysicalDevice physical_dev,
                      const VkDeviceCreateInfo& create_info,
                      uint32_t icd_api_version,
                      const VkAllocationCallbacks& allocator);

    VkResult Validate();
    const std::bitset<ProcHook::EXTENSION_COUNT>&
        GetHookExtensions() const;
    const std::bitset<ProcHook::EXTENSION_COUNT>&
        GetHalExtensions() const;
    // ...
};
```

### 13.3.6 交换链：Vulkan 对接 Android Surface

`swapchain.cpp` 是 Vulkan 加载器中最重要的文件之一。它通过桥接 Vulkan 的呈现模型与 Android 的 `ANativeWindow` / `BufferQueue` 系统，实现了 `VK_KHR_swapchain`。

关键操作：

**Surface 变换转换** —— Android 原生窗口变换与 Vulkan 的 surface 变换是同构的，但编码方式不同：

```cpp
// frameworks/native/vulkan/libvulkan/swapchain.cpp, line 141
VkSurfaceTransformFlagBitsKHR TranslateNativeToVulkanTransform(
    int native) {
    switch (native) {
        case 0:
            return VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR;
        case NATIVE_WINDOW_TRANSFORM_FLIP_H:
            return VK_SURFACE_TRANSFORM_HORIZONTAL_MIRROR_BIT_KHR;
        case NATIVE_WINDOW_TRANSFORM_ROT_90:
            return VK_SURFACE_TRANSFORM_ROTATE_90_BIT_KHR;
        // ...
    }
}
```

**色彩空间支持** —— 交换链将 Vulkan 色彩空间映射到 Android 数据空间（Data Space）：

```cpp
// frameworks/native/vulkan/libvulkan/swapchain.cpp, line 221
const static VkColorSpaceKHR
    colorSpaceSupportedByVkEXTSwapchainColorspace[] = {
    VK_COLOR_SPACE_DISPLAY_P3_NONLINEAR_EXT,
    VK_COLOR_SPACE_DISPLAY_P3_LINEAR_EXT,
    VK_COLOR_SPACE_DCI_P3_NONLINEAR_EXT,
    VK_COLOR_SPACE_BT709_LINEAR_EXT,
    VK_COLOR_SPACE_BT709_NONLINEAR_EXT,
    VK_COLOR_SPACE_BT2020_LINEAR_EXT,
    VK_COLOR_SPACE_HDR10_ST2084_EXT,
    // ...
};
```

**呈现时序** —— `TimingInfo` 类（第 240 行）为 `VK_GOOGLE_display_timing` 跟踪每帧的时序数据：

```cpp
// frameworks/native/vulkan/libvulkan/swapchain.cpp, line 240
class TimingInfo {
public:
    TimingInfo(const VkPresentTimeGOOGLE* qp, uint64_t nativeFrameId)
        : vals_{qp->presentID, qp->desiredPresentTime, 0, 0, 0},
          native_frame_id_(nativeFrameId) {}
    bool ready() const { /* check all timestamps resolved */ }
    void calculate(int64_t rdur) { /* compute actual timings */ }
};
```

```mermaid
graph LR
    A["VkSwapchainKHR"] --> B["ANativeWindow"]
    B --> C["BufferQueue"]
    C --> D["dequeueBuffer()"]
    D --> E["VkImage<br/>(backed by<br/>AHardwareBuffer)"]
    E --> F["App renders"]
    F --> G["queueBuffer()"]
    G --> H["SurfaceFlinger<br/>acquires buffer"]

    style A fill:#2196F3,color:#fff
    style C fill:#FF9800,color:#fff
    style H fill:#9C27B0,color:#fff
```

### 13.3.7 Vulkan 配置文件（Vulkan Profiles）

`frameworks/native/vulkan/vkprofiles/` 定义了 Android 基线配置文件（Android Baseline Profiles, ABP），这些文件为 Android API 级别指定了最低的 Vulkan 功能集。CTS 和应用程序可以使用这些配置文件来查询保证的能力。

### 13.3.8 Null 驱动（Null Driver）

为了方便测试与开发，`frameworks/native/vulkan/nulldrv/` 提供了一个空的 Vulkan 驱动实现。`null_driver.cpp` 和 `null_driver_gen.cpp` 实现了完整的 Vulkan API 表面，但不执行实际的 GPU 操作。这对于以下场景非常有用：

-   在没有 GPU 支持的模拟器上运行 CTS 测试
-   隔离测试加载器/层基础设施
-   验证应用程序的 Vulkan 使用模式

### 13.3.9 代码生成

Vulkan 加载器的大部分内容是根据 Vulkan 规范 XML 生成的。文件 `api_gen.cpp`、`driver_gen.cpp` 和 `null_driver_gen.cpp` 是自动生成的，提供：

-   所有 Vulkan 入口点的分发表（Dispatch Table）
-   针对扩展相关函数的 ProcHook 表
-   用于 null 驱动的桩实现

### 13.3.10 分发表架构（Dispatch Table Architecture）

Vulkan 使用两级分发表系统：

```mermaid
graph TD
    A["vkCreateBuffer()"] --> B["Instance Dispatch<br/>(api_gen.cpp)"]
    B --> C{"Layer<br/>present?"}
    C -->|Yes| D["Layer intercept"]
    D --> E["Driver Dispatch<br/>(driver_gen.cpp)"]
    C -->|No| E
    E --> F["Vendor ICD"]

    style B fill:#2196F3,color:#fff
    style D fill:#FF9800,color:#fff
    style F fill:#4CAF50,color:#fff
```

实例分发表以 `VkInstance` 为索引，包含实例级命令的函数指针。设备分发表以 `VkDevice` 为索引，包含设备级函数指针。

### 13.3.11 扩展钩子点（Extension Hook Points）

加载器会拦截某些需要 Android 特定行为的 Vulkan 函数。这些“proc hooks”为例如以下扩展而定义：

| 扩展 | 被钩入的函数 | Android 行为 |
|-----------|-----------------|------------------|
| `VK_KHR_surface` | `vkCreateAndroidSurfaceKHR` | 包装 ANativeWindow |
| `VK_KHR_swapchain` | `vkCreateSwapchainKHR` | 映射到 BufferQueue |
| `VK_GOOGLE_display_timing` | `vkGetPastPresentationTimingGOOGLE` | 查询帧统计信息 |
| `VK_EXT_debug_report` | 所有调试回调 | 路由到 logcat |

### 13.3.12 Vulkan 实例创建流程

```mermaid
sequenceDiagram
    participant App as Application
    participant API as api.cpp
    participant Driver as driver.cpp
    participant HAL as Vendor HAL

    App->>API: vkCreateInstance()
    API->>API: OverrideLayerNames::Parse()
    Note over API: Inject implicit layers<br/>from debug.vulkan.layers

    API->>API: OverrideExtensionNames::Parse()
    Note over API: Add VK_EXT_debug_report<br/>if debug layer present

    API->>Driver: CreateInfoWrapper::Validate()
    Note over Driver: Sanitize API version<br/>Filter extensions<br/>Clean pNext chain

    Driver->>HAL: Hal::Get().Device()<br/>.EnumerateInstanceExtensionProperties()
    HAL-->>Driver: Available extensions

    Driver->>HAL: vkCreateInstance()
    HAL-->>Driver: VkInstance

    Driver->>Driver: Store instance dispatch table
    Driver-->>API: VkInstance
    API-->>App: VkInstance
```

### 13.3.13 物理设备枚举

Vulkan 加载器从 HAL 枚举物理设备：

```cpp
// driver.cpp (in setupDevice, continued from line 197)
uint32_t gpuCount;
mEnumeratePhysicalDevices(mInstance, &gpuCount, nullptr);
// Just returning the first physical device
```

Android 通常只有一个物理设备（移动 GPU）。多 GPU 配置在移动设备上并不常见，因此加载器仅选择第一个可用的设备。

### 13.3.14 队列族选择

VulkanManager 会选择支持图形操作的队列族。队列选择还会考虑 `VK_EXT_global_priority` 扩展，用于请求提升 GPU 调度优先级：

```cpp
// VulkanManager.cpp (sEnableExtensions)
VK_EXT_GLOBAL_PRIORITY_EXTENSION_NAME,
VK_EXT_GLOBAL_PRIORITY_QUERY_EXTENSION_NAME,
VK_KHR_GLOBAL_PRIORITY_EXTENSION_NAME,
```

这使得 HWUI 的渲染队列能够比后台计算工作负载拥有更高的优先级。
## 13.4 ANGLE

### 13.4.1 GL-on-Vulkan 翻译

ANGLE（Almost Native Graphics Layer Engine）是 Google 在 Vulkan 之上实现的 OpenGL ES。在 AOSP 中，它位于 `external/angle/`，充当替代 GLES 驱动程序，将 OpenGL ES 调用翻译为 Vulkan 命令。

```mermaid
graph TD
    A["App GLES Calls"] --> B["libEGL_angle.so"]
    B --> C["ANGLE EGL<br/>Implementation"]
    C --> D["ANGLE GLES<br/>→ Vulkan Translator"]
    D --> E["Vulkan Commands"]
    E --> F["Vendor Vulkan<br/>Driver"]
    F --> G["GPU"]

    style B fill:#4CAF50,color:#fff
    style D fill:#FF9800,color:#fff
    style F fill:#2196F3,color:#fff
```

### 13.4.2 ANGLE 的使用时机

ANGLE 通过 EGL 加载器（EGL loader）集成来选择。`egl_platform_entries.cpp` 文件包含了 `EGL/eglext_angle.h`（第 44 行），表明支持 ANGLE 特定的扩展。选择基于以下条件：

1. 通过开发者设置中的 ANGLE 偏好界面按应用选择加入
2. 通过 `ro.hardware.egl` 系统属性全系统启用 ANGLE
3. 通过 `GraphicsEnv`（图形环境）进行游戏驱动程序选择

### 13.4.3 ANGLE 的优势

- **驱动程序一致性**：在不同 GPU 供应商之间获得相同的 GLES 行为
- **缺陷隔离**：GLES 的缺陷可在 ANGLE 中修复，无需供应商驱动程序更新
- **特性模拟**：ANGLE 可以使用 Vulkan 特性模拟 GLES 扩展
- **可更新性**：ANGLE 可通过 Google Play 系统更新进行更新

### 13.4.4 ANGLE 架构

ANGLE 在命令级别进行翻译，而不是着色器级别：

- GLES 状态跟踪位于“前端（front-end）”
- Vulkan 命令缓冲区录制位于“后端（back-end）”
- 使用 SPIRV-Cross 进行 GLSL 到 SPIR-V 的着色器翻译
- 高效的资源管理（纹理、缓冲区、渲染通道）

---
## 13.5「Skia」

### 13.5.1 Skia 在 Android 中的角色

Skia（`external/skia/`）是驱动 Android 中几乎所有渲染（rendering）的 2D 图形库。它提供：

- 路径（path）绘制（曲线、填充、描边）
- 文本布局与栅格化（rasterization）
- 图像解码与采样
- 通过其“Ganesh”后端进行的 GPU 加速渲染
- 色彩管理（宽色域、HDR）

```mermaid
graph TD
    subgraph "Skia Architecture"
        A["SkCanvas<br/>(API Surface)"]
        B["SkPaint / SkPath<br/>(Primitives)"]
        C["SkSL<br/>(Shader Language)"]

        subgraph "GPU Backends"
            D["Ganesh<br/>(Production)"]
            E["Graphite<br/>(Next-gen)"]
        end

        subgraph "Ganesh Sub-backends"
            F["GL Backend"]
            G["Vulkan Backend"]
            H["Metal Backend"]
        end

        A --> D
        A --> E
        D --> F
        D --> G
        D --> H
        B --> A
        C --> D
    end

    style D fill:#FF9800,color:#fff
    style E fill:#9C27B0,color:#fff
```

### 13.5.2 核心 API（`include/core/`）

Skia 的公共 API 定义在 `external/skia/include/core/`。关键类：

- **`SkCanvas`**：绘图表面，所有绘制命令都通过它发出。
- **`SkPaint`**：描述如何绘制（颜色、样式、混合模式、着色器等）。
- **`SkPath`**：几何路径数据（移动、直线、曲线、弧线）。
- **`SkImage`**：不可变图像数据（可驻留在 GPU 中）。
- **`SkSurface`**：可写入的绘制目标（封装一个画布）。
- **`SkShader`**：逐像素颜色生成器（渐变、图像、自定义）。
- **`SkColorSpace`**：基于 ICC 配置文件的色彩管理。
- **`SkMatrix` / `SkM44`**：2D 和 3D 变换矩阵。

### 13.5.3 Ganesh GPU 后端（`src/gpu/ganesh/`）

Ganesh 是 Skia 当前的生产级 GPU 后端。它将 `SkCanvas` 的绘制调用转换为 OpenGL 或 Vulkan 的 GPU 命令。关键概念：

**GrDirectContext**：拥有所有 GPU 资源的 GPU 上下文。

```cpp
// Used by RenderThread to create the Skia GPU context
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 250
sk_sp<GrDirectContext> grContext(
    GrDirectContexts::MakeGL(std::move(glInterface), options));
```

**GrContextOptions**：GPU 上下文的配置，由 HWUI 在 `RenderThread.cpp`（第 272 行）中设置：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 272
void RenderThread::initGrContextOptions(GrContextOptions& options) {
    options.fPreferExternalImagesOverES3 = true;
    options.fDisableDistanceFieldPaths = true;
    if (android::base::GetBoolProperty(
            PROPERTY_REDUCE_OPS_TASK_SPLITTING, true)) {
        options.fReduceOpsTaskSplitting = GrContextOptions::Enable::kYes;
    }
}
```

**渲染通道（OpsTask）**：Ganesh 将绘制调用批量整合为渲染通道，并重新排序以最小化状态变更和渲染目标切换。`fReduceOpsTaskSplitting` 选项控制 Ganesh 合并渲染通道的激进程度。

### 13.5.4 Graphite：下一代后端

Graphite（`src/gpu/graphite/`）是 Skia 的下一代 GPU 后端，旨在更好地利用现代的显式 API（Vulkan、Metal、D3D12）。与 Ganesh 的主要区别：

| 方面 | Ganesh | Graphite |
|------|--------|----------|
| 录制模式 | 立即式 | 延迟式 |
| 线程模型 | 单线程执行 GPU 工作 | 多线程录制 |
| 命令缓冲区 | 隐式 | 显式 |
| 管线状态 | 惰性编译 | 预编译 |
| 资源管理 | 基于垃圾回收 | 显式所有权 |

Graphite 目前尚未成为 Android HWUI 的默认后端，但正在积极开发中。

### 13.5.5 SkSL：Skia 的着色语言

SkSL 是 Skia 自行设计的着色语言，可根据后端编译为 GLSL、SPIR-V 或 MSL。它驱动以下功能：

- 运行时着色效果（`SkRuntimeEffect`）
- 自定义混合模式
- 颜色滤镜与图像滤镜
- `SkSL::Compiler` 将 SkSL 转换为目标 GPU 着色语言

### 13.5.6 编解码器与图像解码

Skia 内置了 PNG、JPEG、WebP、GIF、BMP、ICO 和 WBMP 的编解码器。这些编解码器被 `BitmapFactory`（通过 HWUI 的 JNI 层）用于解码图像。编解码系统位于 `src/codec/`，并与 Android 的 `ImageDecoder` API 集成。

### 13.5.7 文本渲染

Skia 使用以下方案进行字形栅格化：

- **FreeType**：轮廓与位图字形渲染
- **HarfBuzz**：复杂文本整形（在 Android 上由 minikin 处理）
- **GPU 字形图集**：Ganesh 维护一个用于缓存字形的纹理图集，图集大小由 HWUI 的 `CacheManager` 配置（参见第 13.7.7 节）。

### 13.5.8 SIMD 优化

Skia 在 CPU 端操作中广泛使用 SIMD 指令：

- **NEON** (ARM)：用于混合、颜色转换、图像采样
- **SSE/AVX** (x86)：在 x86 设备上用于相同操作
- 代码路径基于目标架构在编译时选择
- 主要位于 `src/opts/`

### 13.5.9 Skia 的录制与回放模型

Skia 支持立即模式渲染（直接绘制到 GPU）和录制模式（记录为 `SkPicture` 供后续回放）。HWUI 使用录制模型：

```mermaid
graph TD
    A["SkPictureRecorder"] --> B["beginRecording()"]
    B --> C["SkCanvas*<br/>(recording canvas)"]
    C --> D["draw commands<br/>(drawRect, drawPath, ...)"]
    D --> E["finishRecordingAsPicture()"]
    E --> F["sk_sp&lt;SkPicture&gt;"]

    G["Playback"] --> H["canvas->drawPicture(picture)"]
    H --> I["Replays all recorded<br/>commands on target canvas"]

    style A fill:#4CAF50,color:#fff
    style F fill:#2196F3,color:#fff
```

录制方案可实现：

- 延迟渲染（在 UI 线程上录制，在 RenderThread 上渲染）
- 显示列表缓存（无需重新录制即可重新渲染）
- 序列化（通过 SKP 文件保存/加载以用于调试）

### 13.5.10 Ganesh 中的 GPU 资源管理

Ganesh 通过资源缓存管理 GPU 资源：

```mermaid
graph TD
    A["SkImage (CPU data)"] -->|"makeTextureImage()"| B["GrTexture<br/>(GPU texture)"]
    B --> C["GrResourceCache"]
    C --> D{"Referenced?"}
    D -->|Yes| E["Keep alive"]
    D -->|No| F{"Budget<br/>exceeded?"}
    F -->|Yes| G["Purge (LRU)"]
    F -->|No| H["Keep cached"]

    style C fill:#FF9800,color:#fff
```

资源缓存预算由 HWUI 的 CacheManager 设置：

```cpp
// CacheManager.cpp, line 87
mGrContext->setResourceCacheLimit(mMaxResourceBytes);
```

资源分类为：

- **临时资源 (Scratch resources)**：可被重复用于任何目的（渲染目标、顶点缓冲区）
- **特有资源 (Unique resources)**：与特定内容绑定（纹理、着色器程序）

### 13.5.11 Skia 的路径渲染

路径渲染是 Skia 最复杂的子系统之一。对于 GPU 渲染，路径被细分（tessellation）为三角形：

```mermaid
graph LR
    A["SkPath<br/>(moveTo, lineTo,<br/>cubicTo, close)"] --> B["Tessellator"]
    B --> C["Triangle mesh"]
    C --> D["Vertex buffer"]
    D --> E["GPU draw call"]

    style A fill:#4CAF50,color:#fff
    style E fill:#2196F3,color:#fff
```

Ganesh 根据路径复杂度使用多种策略：

- **简单凸路径**：直接细分
- **复杂路径**：先模板测试再覆盖的算法
- **小路径**：栅格化为掩码纹理
- **距离场路径**：基于 SDF 的渲染，实现分辨率无关的路径

HWUI 禁用了距离场路径：
```cpp
// RenderThread.cpp, line 274 (inside initGrContextOptions)
options.fDisableDistanceFieldPaths = true;
```

### 13.5.12 SkSurface 与渲染目标

`SkSurface` 表示绘制目的地。在 HWUI 中，surface 封装了 GPU 渲染目标：

**对于 SkiaGL**：surface 封装 EGL 默认帧缓冲（FBO 0）：
```cpp
// SkiaOpenGLPipeline.cpp
surface = SkSurfaces::WrapBackendRenderTarget(
    mRenderThread.getGrContext(), backendRT,
    getSurfaceOrigin(), colorType,
    mSurfaceColorSpace, &props);
```

**对于 SkiaVulkan**：surface 封装 Vulkan 交换链图像：
```cpp
// SkiaVulkanPipeline.cpp
backBuffer = mVkSurface->getCurrentSkSurface();
```

**对于离屏图层**：surface 作为 GPU 渲染目标创建：
```cpp
// SkiaGpuPipeline.cpp
node->setLayerSurface(SkSurfaces::RenderTarget(
    mRenderThread.getGrContext(),
    skgpu::Budgeted::kYes, info, 0,
    this->getSurfaceOrigin(), &props));
```

### 13.5.13 文本图集管理

Skia 为缓存字形图像维护 GPU 纹理图集。HWUI 中的图集配置：

```cpp
// CacheManager.cpp
contextOptions->fGlyphCacheTextureMaximumBytes =
    mMaxGpuFontAtlasBytes;
```

图集大小根据屏幕面积计算：
```
mMaxGpuFontAtlasBytes = nextPowerOfTwo(screenWidth * screenHeight)
```

对于 1080×2400 的显示屏：`nextPowerOfTwo(2592000) = 4194304`（每个图集 4 MB）

可能分配多个图集：

- A8 图集：用于灰度字形
- ARGB 图集：用于彩色表情符号
- 距离场图集：用于小号文本（如果启用）
## 13.6 HWUI

### 13.6.1 硬件UI（HWUI）的目的

HWUI（Hardware UI）是原生渲染库，架起了 Android Java View 系统与 GPU 之间的桥梁。它位于 `frameworks/base/libs/hwui/` 中，包含 488 个文件，涵盖画布录制、显示列表管理、渲染节点属性、动画以及 GPU 管线集成。

```mermaid
graph TD
    subgraph "HWUI Architecture"
        A["Java View System"]
        B["Canvas.h<br/>(Recording API)"]
        C["RecordingCanvas<br/>(SkiaRecordingCanvas)"]
        D["SkiaDisplayList"]
        E["RenderNode"]
        F["RenderProperties"]
        G["RenderThread"]
        H["SkiaPipeline<br/>(GL or Vulkan)"]
        I["Skia (Ganesh)"]
    end

    A --> B
    B --> C
    C --> D
    D --> E
    E --> F
    E --> G
    G --> H
    H --> I

    style A fill:#4CAF50,color:#fff
    style G fill:#2196F3,color:#fff
    style I fill:#FF9800,color:#fff
```

### 13.6.2 `Canvas` 接口

`hwui/Canvas.h` 中的抽象 `Canvas` 类定义了完整的绘制 API，Java 的 `android.graphics.Canvas` 会映射到这些 API。它包括：

**录制 API**（由 View 系统使用）：

```cpp
// frameworks/base/libs/hwui/hwui/Canvas.h, line 94
static WARN_UNUSED_RESULT Canvas* create_recording_canvas(
    int width, int height,
    uirenderer::RenderNode* renderNode = nullptr);
```

```cpp
// frameworks/base/libs/hwui/hwui/Canvas.h, line 127
virtual void resetRecording(int width, int height,
    uirenderer::RenderNode* renderNode = nullptr) = 0;
virtual void finishRecording(
    uirenderer::RenderNode* destination) = 0;
```

**绘制基本元素**——涵盖 40 多个虚拟方法：

```cpp
// frameworks/base/libs/hwui/hwui/Canvas.h (selection)
virtual void drawColor(int color, SkBlendMode mode) = 0;
virtual void drawRect(float l, float t, float r, float b,
                      const Paint& paint) = 0;
virtual void drawRoundRect(float l, float t, float r, float b,
                           float rx, float ry, const Paint& paint) = 0;
virtual void drawCircle(float x, float y, float radius,
                        const Paint& paint) = 0;
virtual void drawPath(const SkPath& path, const Paint& paint) = 0;
virtual void drawBitmap(Bitmap& bitmap, float left, float top,
                        const Paint* paint) = 0;
virtual void drawRenderNode(
    uirenderer::RenderNode* renderNode) = 0;
```

**View 系统操作**（未在公共 API 中公开）：

```cpp
virtual void enableZ(bool enableZ) = 0;
virtual void drawLayer(
    uirenderer::DeferredLayerUpdater* layerHandle) = 0;
virtual void drawWebViewFunctor(int functor) { }
virtual void punchHole(const SkRRect& rect, float alpha) = 0;
```

### 13.6.3 Canvas 操作类型

可以录制的画布操作在 `CanvasOpTypes.h` 中被枚举：

```cpp
// frameworks/base/libs/hwui/canvas/CanvasOpTypes.h, line 23
enum class CanvasOpType : int8_t {
    // State ops
    Save, SaveLayer, SaveBehind, Restore, BeginZ, EndZ,

    // Clip ops
    ClipRect, ClipPath,

    // Drawing ops
    DrawColor, DrawRect, DrawRegion, DrawRoundRect,
    DrawRoundRectProperty, DrawDoubleRoundRect,
    DrawCircleProperty, DrawRippleDrawable, DrawCircle,
    DrawOval, DrawArc, DrawPaint, DrawPoint, DrawPoints,
    DrawPath, DrawLine, DrawLines, DrawVertices,
    DrawImage, DrawImageRect, DrawImageLattice,
    DrawPicture, DrawLayer, DrawRenderNode,

    COUNT
};
```

### 13.6.4 RenderNode：View 树的镜像

`RenderNode`（`RenderNode.h`，452 行）是 Java `View` 的原生对应对象。UI 层次结构中的每个 `View` 都有一个对应的 `RenderNode`，它保存以下内容：

1.  **RenderProperties**——视觉属性（位置、变换、透明度、裁剪等）
2.  **DisplayList**——录制的绘制命令
3.  **AnimatorManager**——活动的属性动画

```cpp
// frameworks/base/libs/hwui/RenderNode.h, line 77
class RenderNode : public VirtualLightRefBase {
public:
    enum DirtyPropertyMask {
        GENERIC       = 1 << 1,
        TRANSLATION_X = 1 << 2,
        TRANSLATION_Y = 1 << 3,
        TRANSLATION_Z = 1 << 4,
        SCALE_X       = 1 << 5,
        SCALE_Y       = 1 << 6,
        ROTATION      = 1 << 7,
        ROTATION_X    = 1 << 8,
        ROTATION_Y    = 1 << 9,
        X             = 1 << 10,
        Y             = 1 << 11,
        Z             = 1 << 12,
        ALPHA         = 1 << 13,
        DISPLAY_LIST  = 1 << 14,
    };
    // ...
};
```

`DirtyPropertyMask` 枚举实现了细粒度的脏数据跟踪。当 View 的属性发生变化（例如，`setTranslationX()`），只会设置相应的位，从而避免在同步阶段进行不必要的工作。

### 13.6.5 双缓冲属性

为了实现线程安全，RenderNode 使用了双缓冲方案。属性由 UI 线程设置在"暂存"副本上，然后在渲染线程（RenderThread）上同步到"渲染"副本：

```cpp
// frameworks/base/libs/hwui/RenderNode.h, line 138
const RenderProperties& properties() const { return mProperties; }
RenderProperties& animatorProperties() { return mProperties; }
const RenderProperties& stagingProperties() { return mStagingProperties; }
RenderProperties& mutateStagingProperties() { return mStagingProperties; }
```

这种模式允许 UI 线程和渲染线程（RenderThread）并发工作，而无需对属性数据加锁。

### 13.6.6 RenderProperties：完整的属性集

`RenderProperties.h`（627 行）包含了一个 RenderNode 的完整视觉属性集：

```cpp
// frameworks/base/libs/hwui/RenderProperties.h, line 574
struct PrimitiveFields {
    int mLeft = 0, mTop = 0, mRight = 0, mBottom = 0;
    int mWidth = 0, mHeight = 0;
    int mClippingFlags = CLIP_TO_BOUNDS;
    SkColor mSpotShadowColor = SK_ColorBLACK;
    SkColor mAmbientShadowColor = SK_ColorBLACK;
    float mAlpha = 1;
    float mTranslationX = 0, mTranslationY = 0, mTranslationZ = 0;
    float mElevation = 0;
    float mRotation = 0, mRotationX = 0, mRotationY = 0;
    float mScaleX = 1, mScaleY = 1;
    float mPivotX = 0, mPivotY = 0;
    bool mHasOverlappingRendering = false;
    bool mPivotExplicitlySet = false;
    bool mMatrixOrPivotDirty = false;
    bool mProjectBackwards = false;
    bool mProjectionReceiver = false;
    bool mAllowForceDark = true;
    bool mClipMayBeComplex = false;
    Rect mClipBounds;
    Outline mOutline;
    RevealClip mRevealClip;
} mPrimitiveFields;
```

### 13.6.7 LayerProperties 与层提升

一个 RenderNode 可以被"提升"到一个离屏层上进行合成。这种情况发生在：

-   节点具有非 1.0 的透明度，且渲染内容重叠
-   应用了 `SkImageFilter`（模糊、颜色矩阵等）
-   拉伸效果激活时
-   WebView functor 需要进行图层裁剪时

```cpp
// frameworks/base/libs/hwui/RenderProperties.h, line 552
bool promotedToLayer() const {
    return mLayerProperties.mType == LayerType::None &&
           fitsOnLayer() &&
           (mComputedFields.mNeedLayerForFunctors ||
            mLayerProperties.mImageFilter != nullptr ||
            mLayerProperties.getStretchEffect().requiresLayer() ||
            (!MathUtils::isZero(mPrimitiveFields.mAlpha) &&
             mPrimitiveFields.mAlpha < 1 &&
             mPrimitiveFields.mHasOverlappingRendering));
}
```

### 13.6.8 DisplayList：录制命令流

`DisplayList.h` 定义了录制画布操作的容器。AOSP 目前使用 `SkiaDisplayListWrapper` 作为现行实现：

```cpp
// frameworks/base/libs/hwui/DisplayList.h, line 338
using DisplayList = SkiaDisplayListWrapper;
```

`SkiaDisplayListWrapper` 封装了一个 `skiapipeline::SkiaDisplayList`，其中存储了：

-   类似于 `SkPicture` 的 Skia 绘制调用录制
-   子 `RenderNode` 的引用
-   `AnimatedImageDrawable` 的引用
-   WebView functor 的句柄
-   可拉伸向量图形的引用

还有一个 `MultiDisplayList` 变体（第 173 行），它同时支持 Skia 录制和新的 `CanvasOpBuffer` 格式，这表明显示列表系统正在进行现代化改进。

### 13.6.9 Skia 显示列表管线

```mermaid
graph TD
    A["View.draw(Canvas)"] --> B["SkiaRecordingCanvas"]
    B --> C["SkPictureRecorder"]
    C --> D["SkiaDisplayList"]
    D --> E["Child RenderNodes"]
    D --> F["SkDrawable references"]
    D --> G["WebView Functors"]

    H["RenderThread sync"] --> D
    H --> I["SkiaGpuPipeline.renderFrame()"]
    I --> J["RenderNodeDrawable.draw()"]
    J --> K["Replay SkPicture"]
    J --> L["Recurse into children"]

    style B fill:#4CAF50,color:#fff
    style I fill:#2196F3,color:#fff
```

---
## 13.7 渲染线程（RenderThread）

### 13.7.1 专用渲染线程（The Dedicated Render Thread）

RenderThread 是一个单例线程，负责处理应用的所有 GPU 渲染工作。
它会在每个进程启动时创建一次，并统一管理 GPU 上下文（GL 或 Vulkan）、
帧时序以及所有渲染操作。

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 175
RenderThread& RenderThread::getInstance() {
    [[clang::no_destroy]] static sp<RenderThread> sInstance = []() {
        sp<RenderThread> thread = sp<RenderThread>::make();
        thread->start("RenderThread");
        return thread;
    }();
    gHasRenderThreadInstance = true;
    return *sInstance;
}
```

### 13.7.2 初始化

当 RenderThread 启动时，它会在 `initThreadLocals()`（第221行）中初始化若干子系统：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 221
void RenderThread::initThreadLocals() {
    setupFrameInterval();
    initializeChoreographer();
    mEglManager = new EglManager();
    mRenderState = new RenderState(*this);
    mVkManager = VulkanManager::getInstance();
    mCacheManager = new CacheManager(*this);
}
```

该线程以 `PRIORITY_DISPLAY` 优先级运行，并直接与 Choreographer（编舞者）集成，以实现 VSYNC（垂直同步）时序同步。

### 13.7.3 线程循环

`threadLoop()`（第420行）中的主循环遵循经典的工作队列模式：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 420
bool RenderThread::threadLoop() {
    setpriority(PRIO_PROCESS, 0, PRIORITY_DISPLAY);
    Looper::setForThread(mLooper);
    if (gOnStartHook) {
        gOnStartHook("RenderThread");
    }
    initThreadLocals();

    while (true) {
        waitForWork();
        processQueue();
        // Handle VSYNC frame callbacks
        if (mPendingRegistrationFrameCallbacks.size() &&
            !mFrameCallbackTaskPending) {
            mVsyncSource->drainPendingEvents();
            mFrameCallbacks.insert(
                mPendingRegistrationFrameCallbacks.begin(),
                mPendingRegistrationFrameCallbacks.end());
            mPendingRegistrationFrameCallbacks.clear();
            requestVsync();
        }
        mCacheManager->onThreadIdle();
    }
    return false;
}
```

### 13.7.4 VSYNC 集成

RenderThread 通过 `AChoreographer` 监听 VSYNC 信号：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 123
class ChoreographerSource : public VsyncSource {
public:
    virtual void requestNextVsync() override {
        AChoreographer_postVsyncCallback(
            mRenderThread->mChoreographer,
            RenderThread::extendedFrameCallback,
            mRenderThread);
    }
};
```

VSYNC 回调会传递时序数据，包括 vsync ID、帧截止时间以及帧间隔：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 61
void RenderThread::extendedFrameCallback(
    const AChoreographerFrameCallbackData* cbData, void* data) {
    // ...
    AVsyncId vsyncId = AChoreographerFrameCallbackData_getFrameTimelineVsyncId(
        cbData, preferredFrameTimelineIndex);
    int64_t frameDeadline =
        AChoreographerFrameCallbackData_getFrameTimelineDeadlineNanos(
            cbData, preferredFrameTimelineIndex);
    int64_t frameTimeNanos =
        AChoreographerFrameCallbackData_getFrameTimeNanos(cbData);
    int64_t frameInterval =
        AChoreographer_getFrameInterval(rt->mChoreographer);
    rt->frameCallback(vsyncId, frameDeadline, frameTimeNanos,
                      frameInterval);
}
```

### 13.7.5 Egl 管理器（EglManager）

`EglManager.cpp`（共789行）负责管理 SkiaGL 渲染管线的 EGL 上下文。关键操作如下：

**初始化**（第109行）：

```cpp
// frameworks/base/libs/hwui/renderthread/EglManager.cpp, line 109
void EglManager::initialize() {
    if (hasEglContext()) return;
    ATRACE_NAME("Creating EGLContext");
    mEglDisplay = eglGetDisplay(EGL_DEFAULT_DISPLAY);
    EGLint major, minor;
    eglInitialize(mEglDisplay, &major, &minor);
    initExtensions();
    loadConfigs();
    createContext();
    createPBufferSurface();
    makeCurrent(mPBufferSurface, nullptr, true);
    // ...
}
```

**配置选择** —— EglManager 会加载四种针对不同像素格式的配置：

| 配置（Config） | 像素格式（Pixel Format） | 使用场景（Use Case）        |
|----------------|--------------------------|-----------------------------|
| `mEglConfig`   | RGBA8888                 | 默认渲染                    |
| `mEglConfigF16`| RGBA_F16                 | 宽色域 / HDR                |
| `mEglConfig1010102` | RGB10_A2          | 10位色                      |
| `mEglConfigA8` | R8                       | 仅 Alpha（遮罩）            |

**色彩空间处理** —— `createSurface()`（第396行）会将 Android 的 `ColorMode` 映射为 EGL 色彩空间属性：

```cpp
// frameworks/base/libs/hwui/renderthread/EglManager.cpp, line 466
switch (colorMode) {
    case ColorMode::Default:
        attribs[1] = EGL_GL_COLORSPACE_LINEAR_KHR;
        break;
    case ColorMode::Hdr:
        attribs[1] = EGL_GL_COLORSPACE_SCRGB_EXT;
        break;
    case ColorMode::WideColorGamut:
        attribs[1] = EGL_GL_COLORSPACE_DISPLAY_P3_PASSTHROUGH_EXT;
        break;
}
```

**栅栏同步（Fence synchronization）** —— `fenceWait()`（第689行）通过 `EGL_KHR_wait_sync` 实现了 GPU 端的栅栏等待：

```cpp
// frameworks/base/libs/hwui/renderthread/EglManager.cpp, line 689
status_t EglManager::fenceWait(int fence) {
    if (EglExtensions.waitSync && EglExtensions.nativeFenceSync) {
        int fenceFd = ::dup(fence);
        EGLint attribs[] = {
            EGL_SYNC_NATIVE_FENCE_FD_ANDROID, fenceFd, EGL_NONE
        };
        EGLSyncKHR sync = eglCreateSyncKHR(mEglDisplay,
            EGL_SYNC_NATIVE_FENCE_ANDROID, attribs);
        eglWaitSyncKHR(mEglDisplay, sync, 0);
        eglDestroySyncKHR(mEglDisplay, sync);
    } else {
        // Fall back to CPU-side wait
        sync_wait(fence, -1);
    }
    return OK;
}
```

### 13.7.6 Vulkan 管理器（VulkanManager）

`VulkanManager.cpp` 是 EglManager 的 Vulkan 版本。它是一个在多个线程间共享的单例（包括 RenderThread 和 HardwareBitmapUploader 线程）：

```cpp
// frameworks/base/libs/hwui/renderthread/VulkanManager.cpp, line 87
sp<VulkanManager> VulkanManager::getInstance() {
    std::lock_guard _lock{sLock};
    sp<VulkanManager> vulkanManager = sWeakInstance.promote();
    if (!vulkanManager.get()) {
        vulkanManager = new VulkanManager();
        sWeakInstance = vulkanManager;
    }
    return vulkanManager;
}
```

VulkanManager 启用了26个 Vulkan 扩展（第51行）：

```cpp
// frameworks/base/libs/hwui/renderthread/VulkanManager.cpp, line 51
static std::array<std::string_view, 26> sEnableExtensions{
    VK_KHR_EXTERNAL_MEMORY_CAPABILITIES_EXTENSION_NAME,
    VK_KHR_EXTERNAL_MEMORY_EXTENSION_NAME,
    VK_KHR_SURFACE_EXTENSION_NAME,
    VK_KHR_SWAPCHAIN_EXTENSION_NAME,
    VK_KHR_IMAGE_FORMAT_LIST_EXTENSION_NAME,
    VK_EXT_IMAGE_DRM_FORMAT_MODIFIER_EXTENSION_NAME,
    VK_ANDROID_EXTERNAL_MEMORY_ANDROID_HARDWARE_BUFFER_EXTENSION_NAME,
    VK_EXT_QUEUE_FAMILY_FOREIGN_EXTENSION_NAME,
    VK_KHR_EXTERNAL_SEMAPHORE_FD_EXTENSION_NAME,
    VK_KHR_ANDROID_SURFACE_EXTENSION_NAME,
    VK_EXT_GLOBAL_PRIORITY_EXTENSION_NAME,
    VK_EXT_GLOBAL_PRIORITY_QUERY_EXTENSION_NAME,
    VK_KHR_GLOBAL_PRIORITY_EXTENSION_NAME,
    VK_EXT_DEVICE_FAULT_EXTENSION_NAME,
    VK_EXT_FRAME_BOUNDARY_EXTENSION_NAME,
    VK_ANDROID_FRAME_BOUNDARY_EXTENSION_NAME,
};
```

**设备设置**（第127行）遵循标准的 Vulkan 初始化流程：枚举物理设备、选择扩展、创建逻辑设备：

```cpp
// frameworks/base/libs/hwui/renderthread/VulkanManager.cpp, line 127
void VulkanManager::setupDevice() {
    constexpr VkApplicationInfo app_info = {
        VK_STRUCTURE_TYPE_APPLICATION_INFO,
        nullptr,
        "android framework",  // pApplicationName
        0,
        "android framework",  // pEngineName
        0,
        mAPIVersion,
    };
    // Enumerate instance extensions, create instance,
    // enumerate physical devices, create logical device...
}
```

### 13.7.7 缓存管理器（CacheManager）

`CacheManager.cpp`（共364行）负责管理 Skia `GrDirectContext` 的 GPU 内存预算。它在多个级别上实现了内存压力响应：

```cpp
// frameworks/base/libs/hwui/renderthread/CacheManager.cpp, line 122
void CacheManager::trimMemory(TrimLevel mode) {
    if (!mGrContext) return;
    mGrContext->flushAndSubmit(GrSyncCpu::kYes);

    if (mode >= TrimLevel::BACKGROUND) {
        mGrContext->freeGpuResources();
        SkGraphics::PurgeAllCaches();
        mRenderThread.destroyRenderingContext();
    } else if (mode == TrimLevel::UI_HIDDEN) {
        mGrContext->setResourceCacheLimit(mBackgroundResourceBytes);
        SkGraphics::SetFontCacheLimit(mBackgroundCpuFontCacheBytes);
        mGrContext->purgeUnlockedResources(
            toSkiaEnum(mMemoryPolicy.purgeScratchOnly));
        mGrContext->setResourceCacheLimit(mMaxResourceBytes);
        SkGraphics::SetFontCacheLimit(mMaxCpuFontCacheBytes);
    }
}
```

**缓存大小调整**：缓存上限根据屏幕分辨率计算得出：

```cpp
// frameworks/base/libs/hwui/renderthread/CacheManager.cpp, line 45
CacheManager::CacheManager(RenderThread& thread)
    : mRenderThread(thread), mMemoryPolicy(loadMemoryPolicy()) {
    mMaxSurfaceArea = static_cast<size_t>(
        (DeviceInfo::getWidth() * DeviceInfo::getHeight()) *
        mMemoryPolicy.initialMaxSurfaceAreaScale);
    setupCacheLimits();
}
```

```cpp
// line 62
void CacheManager::setupCacheLimits() {
    mMaxResourceBytes = mMaxSurfaceArea *
        mMemoryPolicy.surfaceSizeMultiplier;
    mBackgroundResourceBytes = mMaxResourceBytes *
        mMemoryPolicy.backgroundRetentionPercent;
    mMaxGpuFontAtlasBytes = nextPowerOfTwo(mMaxSurfaceArea);
    mMaxCpuFontCacheBytes = std::max(
        mMaxGpuFontAtlasBytes * 4,
        SkGraphics::GetFontCacheLimit());
}
```

**延迟清理**：每次空闲滴答时，CacheManager 都会执行增量资源清理：

```cpp
// CacheManager.cpp, line 299
void CacheManager::onThreadIdle() {
    if (!mGrContext || mFrameCompletions.size() == 0) return;
    const nsecs_t now = systemTime(CLOCK_MONOTONIC);
    if ((now - mLastDeferredCleanup) > 25_ms) {
        mLastDeferredCleanup = now;
        // ...
        mGrContext->performDeferredCleanup(
            std::chrono::milliseconds(cleanupMillis),
            toSkiaEnum(mMemoryPolicy.purgeScratchOnly));
    }
}
```

### 13.7.8 GPU 上下文生命周期

```mermaid
stateDiagram-v2
    [*] --> NoContext
    NoContext --> GLContext : requireGlContext
    NoContext --> VkContext : requireVkContext
    GLContext --> NoContext : destroyRenderingContext
    VkContext --> NoContext : destroyRenderingContext
    GLContext --> GLContext : frame rendering
    VkContext --> VkContext : frame rendering

    note right of GLContext
        EglManager.initialize()
        GrDirectContexts::MakeGL
    end note

    note right of VkContext
        VulkanManager.initialize()
        VulkanManager.createContext()
    end note
```

RenderThread 会在首次使用时延迟创建 GPU 上下文：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderThread.cpp, line 235
void RenderThread::requireGlContext() {
    if (mEglManager->hasEglContext()) return;
    mEglManager->initialize();
    sk_sp<const GrGLInterface> glInterface = GrGLMakeNativeInterface();
    GrContextOptions options;
    initGrContextOptions(options);
    cacheManager().configureContext(&options, glesVersion, size);
    sk_sp<GrDirectContext> grContext(
        GrDirectContexts::MakeGL(std::move(glInterface), options));
    setGrContext(grContext);
}

void RenderThread::requireVkContext() {
    if (vulkanManager().hasVkContext() && mGrContext) return;
    mVkManager->initialize();
    GrContextOptions options;
    initGrContextOptions(options);
    cacheManager().configureContext(&options, &vkDriverVersion,
                                   sizeof(vkDriverVersion));
    sk_sp<GrDirectContext> grContext =
        mVkManager->createContext(options);
    setGrContext(grContext);
}
```

---
## 13.8 端到端帧流水线

### 13.8.1 完整帧处理过程

本节追踪单个帧从调用 `View.invalidate()` 到光子离开显示器的整个流程，并引用了确切的源文件和行号。

```mermaid
sequenceDiagram
    participant App as App (UI Thread)
    participant VRI as ViewRootImpl
    participant RC as RecordingCanvas
    participant RN as RenderNode
    participant RP as RenderProxy
    participant DFT as DrawFrameTask
    participant RT as RenderThread
    participant CC as CanvasContext
    participant SP as SkiaPipeline
    participant Skia as Skia (Ganesh)
    participant GPU as GPU
    participant BQ as BufferQueue
    participant SF as SurfaceFlinger
    participant HWC as HWC

    App->>VRI: View.invalidate()
    Note over VRI: Schedules traversal<br/>for next VSYNC

    VRI->>VRI: Choreographer callback
    VRI->>VRI: performTraversals()
    VRI->>VRI: performDraw()

    VRI->>RC: Canvas canvas = node.beginRecording()
    App->>RC: canvas.drawRect(), drawText(), ...
    RC->>RC: Record into SkPictureRecorder
    VRI->>RN: node.endRecording()
    Note over RN: Staging DisplayList set

    VRI->>RP: RenderProxy.syncAndDrawFrame()
    RP->>DFT: drawFrame()
    DFT->>RT: postAndWait() [queue task]
    Note over App: UI thread BLOCKS

    RT->>DFT: run()
    DFT->>CC: syncFrameState(info)
    CC->>RN: prepareTree(info)
    Note over RN: Sync staging → render<br/>properties & display lists

    DFT-->>App: unblockUiThread()
    Note over App: UI thread UNBLOCKED

    CC->>SP: draw(solelyTextureViewUpdates)
    SP->>SP: getFrame() [dequeue buffer]
    SP->>SP: renderFrame()
    SP->>Skia: SkCanvas operations
    Skia->>GPU: GL/VK draw commands
    SP->>SP: FlushAndSubmit()
    SP->>SP: swapBuffers()
    SP->>BQ: eglSwapBuffers / vkQueuePresent

    BQ->>SF: Buffer available signal
    SF->>SF: Composite all layers
    SF->>HWC: setLayerBuffer()
    HWC->>HWC: Hardware composition
    HWC-->>SF: presentDisplay()
```

### 13.8.2 阶段 1：录制（UI 线程）

**步骤 1：失效（Invalidation）。** 当调用 `View.invalidate()` 时，框架将该 View 及其祖先标记为脏。`ViewRootImpl` 会通过 `Choreographer` 调度一次遍历回调。

**步骤 2：遍历（Traversal）。** 在下一个 VSYNC 信号到来时，`ViewRootImpl.performTraversals()` 被调用。这会依次触发测量（measure）、布局（layout）和绘制（draw）流程。

**步骤 3：录制（Recording）。** 在绘制流程中：

```java
// View.java (simplified)
void updateDisplayListIfDirty() {
    RecordingCanvas canvas = renderNode.beginRecording(width, height);
    try {
        draw(canvas);  // View.draw(Canvas) - app code runs here
    } finally {
        renderNode.endRecording();
    }
}
```

`Canvas.create_recording_canvas()` 工厂方法（位于 `Canvas.h` 第 94 行）会创建一个 `SkiaRecordingCanvas`，它内部包装了 `SkPictureRecorder`。所有 `canvas.drawRect()`、`canvas.drawText()` 等调用都会被记录到 SkPicture 里，而不是立即执行。

### 13.8.3 阶段 2：同步（渲染线程）

**步骤 4：投递与等待。** `RenderProxy` 将一个 `DrawFrameTask` 投递到渲染线程（RenderThread）并阻塞：

```cpp
// frameworks/base/libs/hwui/renderthread/DrawFrameTask.cpp, line 82
void DrawFrameTask::postAndWait() {
    ATRACE_CALL();
    AutoMutex _lock(mLock);
    mRenderThread->queue().post([this]() { run(); });
    mSignal.wait(mLock);
}
```

**步骤 5：帧状态同步。** 渲染线程调用 `syncFrameState()`（第 169 行）：

```cpp
// frameworks/base/libs/hwui/renderthread/DrawFrameTask.cpp, line 169
bool DrawFrameTask::syncFrameState(TreeInfo& info) {
    int64_t vsync = mFrameInfo[static_cast<int>(
        FrameInfoIndex::Vsync)];
    mRenderThread->timeLord().vsyncReceived(vsync, ...);
    bool canDraw = mContext->makeCurrent();
    mContext->unpinImages();

    // Apply deferred layer updates (TextureView, etc.)
    for (size_t i = 0; i < mLayers.size(); i++) {
        if (mLayers[i]) mLayers[i]->apply();
    }
    mLayers.clear();

    mContext->setContentDrawBounds(mContentDrawBounds);
    mContext->prepareTree(info, mFrameInfo, mSyncQueued, mTargetNode);
    // ...
}
```

`prepareTree()` 遍历整个 RenderNode 树，将暂存属性（staging properties）和显示列表（display lists）同步到其对应的渲染数据中。同步完成后，UI 线程被解除阻塞：

```cpp
// DrawFrameTask.cpp, line 125
if (canUnblockUiThread) {
    unblockUiThread();
}
```

### 13.8.4 阶段 3：渲染（渲染线程）

**步骤 6：绘制。** `CanvasContext::draw()` 负责协调实际的渲染工作：

```cpp
// CanvasContext.cpp (simplified)
void CanvasContext::draw(bool solelyTextureViewUpdates) {
    Frame frame = mRenderPipeline->getFrame();
    SkRect dirty = computeDirtyRect(frame, ...);
    auto drawResult = mRenderPipeline->draw(
        frame, screenDirty, dirty, lightGeometry,
        &mLayerUpdateQueue, mContentDrawBounds,
        mOpaque, lightInfo, mRenderNodes, ...);
    bool


 requireSwap;
    mRenderPipeline->swapBuffers(frame, drawResult,
        screenDirty, currentFrameInfo, &requireSwap);
}
```

**对于 SkiaGL 管线**（`SkiaOpenGLPipeline.cpp`，第 116 行）：

```cpp
// frameworks/base/libs/hwui/pipeline/skia/SkiaOpenGLPipeline.cpp, line 116
IRenderPipeline::DrawResult SkiaOpenGLPipeline::draw(...) {
    mEglManager.damageFrame(frame, dirty);

    // Create an SkSurface wrapping the EGL default framebuffer
    GrGLFramebufferInfo fboInfo;
    fboInfo.fFBOID = 0;
    fboInfo.fFormat = GL_RGBA8;  // or GL_RGBA16F for HDR

    auto backendRT = GrBackendRenderTargets::MakeGL(
        frame.width(), frame.height(), 0, STENCIL_BUFFER_SIZE, fboInfo);
    sk_sp<SkSurface> surface = SkSurfaces::WrapBackendRenderTarget(
        mRenderThread.getGrContext(), backendRT,
        getSurfaceOrigin(), colorType, mSurfaceColorSpace, &props);

    LightingInfo::updateLighting(localGeometry, lightInfo);
    renderFrame(*layerUpdateQueue, dirty, renderNodes,
        opaque, contentDrawBounds, surface, preTransform);

    skgpu::ganesh::FlushAndSubmit(surface);
    return {true, ...};
}
```

**对于 SkiaVulkan 管线**（`SkiaVulkanPipeline.cpp`，第 74 行）：

```cpp
// frameworks/base/libs/hwui/pipeline/skia/SkiaVulkanPipeline.cpp, line 74
IRenderPipeline::DrawResult SkiaVulkanPipeline::draw(...) {
    sk_sp<SkSurface> backBuffer =
        mVkSurface->getCurrentSkSurface();
    SkMatrix preTransform =
        mVkSurface->getCurrentPreTransform();

    renderFrame(*layerUpdateQueue, dirty, renderNodes,
        opaque, contentDrawBounds, backBuffer, preTransform);

    auto drawResult = vulkanManager().finishFrame(
        backBuffer.get());
    return {true, drawResult.submissionTime,
            std::move(drawResult.presentFence)};
}
```

### 13.8.5 阶段 4：呈现（Presentation）

**步骤 7：交换缓冲区。** 已完成的帧被提交到 BufferQueue：

对于 GL：
```cpp
// EglManager.cpp, line 621
bool EglManager::swapBuffers(const Frame& frame,
                              const SkRect& screenDirty) {
    EGLint rects[4];
    frame.map(screenDirty, rects);
    eglSwapBuffersWithDamageKHR(mEglDisplay, frame.mSurface,
        rects, screenDirty.isEmpty() ? 0 : 1);
    // ...
}
```

对于 Vulkan：
```cpp
// SkiaVulkanPipeline.cpp, line 130
bool SkiaVulkanPipeline::swapBuffers(...) {
    currentFrameInfo->markSwapBuffers();
    if (*requireSwap) {
        vulkanManager().swapBuffers(mVkSurface, screenDirty,
            std::move(drawResult.presentFence));
    }
    return *requireSwap;
}
```

**步骤 8：SurfaceFlinger 合成。** SurfaceFlinger（Surface 合成器）从 BufferQueue 获取缓冲区，合成所有可见图层（使用 RenderEngine 进行 GPU 合成，或使用 HWC 进行硬件叠加合成），并将合成结果呈现在显示器上。

---
## 13.9 SurfaceFlinger 渲染引擎（RenderEngine）

### 13.9.1 渲染引擎的功能

SurfaceFlinger 的渲染引擎在硬件合成器（Hardware Composer, HWC）无法通过硬件叠加处理所有图层时，执行基于 GPU 的图层合成。常见场景包括：

- 具有复杂混合模式的图层
- 需要色彩空间转换的图层
- 图层数量超过 HWC 叠加平面支持的数量
- 圆角或其他视觉效果

### 13.9.2 基于 Skia 的渲染引擎

现代 AOSP 使用基于 Skia 的渲染引擎，取代了旧版基于 OpenGL 的实现。代码位于 `frameworks/native/libs/renderengine/skia/`。在 Android 17 中，该引擎横跨两个维度：*图形 API*（GL 或 Vulkan）和 *Skia 后端*（Ganesh 或 Graphite）。这两个维度由 `frameworks/native/libs/renderengine/include/renderengine/RenderEngine.h`（第 152 行和第 159 行）中的两个枚举表示：

```cpp
// frameworks/native/libs/renderengine/include/renderengine/RenderEngine.h, line 152
enum class GraphicsApi { GL, Vk, ftl_last = Vk };
enum class SkiaBackend { Ganesh, Graphite, ftl_last = Graphite };
```

`RenderEngine::create()` 在 `RenderEngine.cpp`（第 36 行）中将这些枚举映射到具体实现：当后端为 Graphite 时使用 `GraphiteVkRenderEngine`，否则为 `GaneshVkRenderEngine`（Vulkan）或 `SkiaGLRenderEngine`（GL）。Graphite 路径（`frameworks/native/libs/renderengine/skia/GraphiteVkRenderEngine.cpp`）是 Android 17 中新增的，且仅支持 Vulkan。第 13.43 节详细介绍了其推出情况。

```mermaid
graph TD
    A["SurfaceFlinger"] --> B["RenderEngine::create()"]
    B --> RT["RenderEngineThreaded<br/>(always, in A17)"]
    RT --> C["SkiaRenderEngine"]
    C --> D{"Skia backend"}
    D -->|Ganesh GL| F["SkiaGLRenderEngine"]
    D -->|Ganesh Vk| G["GaneshVkRenderEngine"]
    D -->|Graphite Vk| GR["GraphiteVkRenderEngine<br/>(A17)"]
    F --> H["GPU"]
    G --> H
    GR --> H

    style B fill:#9C27B0,color:#fff
    style C fill:#FF9800,color:#fff
    style GR fill:#4CAF50,color:#fff
```

### 13.9.3 渲染引擎操作

渲染引擎负责：

- **图层合成**：将每个图层的缓冲区绘制到输出缓冲区上
- **色彩管理**：在不同图层色彩空间之间进行转换
- **HDR 色调映射**：将 HDR 内容映射至 SDR 显示器
- **阴影渲染**：绘制窗口下方的阴影高度
- **模糊效果**：为通知栏、对话框等提供背景模糊
- **暗化图层**：系统级暗化叠加
- **屏幕截图捕获**：合成可见图层用于屏幕截图

### 13.9.4 合成流程

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWC HAL
    participant RE as RenderEngine

    SF->>HWC: validate(layers)
    HWC-->>SF: composition types<br/>(DEVICE, CLIENT, CURSOR)
    Note over SF: Some layers marked CLIENT

    SF->>RE: drawLayers(clientLayers)
    RE->>RE: For each CLIENT layer:
    RE->>RE: 1. Bind layer buffer as texture
    RE->>RE: 2. Apply color transform
    RE->>RE: 3. Draw to output buffer
    RE-->>SF: Composited output buffer

    SF->>HWC: setClientTarget(outputBuffer)
    SF->>HWC: presentDisplay()
```

### 13.9.5 HWC 图层合成类型

硬件合成器将每个图层分类为一种合成类型：

```mermaid
graph TD
    A["All Visible Layers"] --> B["HWC validate()"]
    B --> C{"HWC Decision"}
    C -->|DEVICE| D["Hardware Overlay<br/>(Direct scanout)"]
    C -->|CLIENT| E["GPU Composition<br/>(RenderEngine)"]
    C -->|CURSOR| F["Hardware Cursor<br/>(Dedicated plane)"]
    C -->|SIDEBAND| G["Sideband Stream<br/>(Video tunnel)"]

    D --> H["Display Controller"]
    E --> I["Client Target Buffer"]
    I --> H
    F --> H
    G --> H

    style D fill:#4CAF50,color:#fff
    style E fill:#FF9800,color:#fff
    style F fill:#2196F3,color:#fff
```

**DEVICE 合成**是首选方式，因为它完全避免 GPU 工作。显示控制器直接从此图层的缓冲区读取数据。该方式适用于：

- 没有复杂混合模式的简单矩形图层
- 视频播放表面
- 状态栏和导航栏

当硬件能力不足时，**CLIENT 合成**回退到 GPU 渲染。常见触发条件：

- 图层多于可用硬件平面
- 复杂混合模式或色彩变换
- 非矩形裁剪区域
- 需要旋转但硬件无法处理的图层

### 13.9.6 渲染引擎着色器管线

基于 Skia 的渲染引擎使用自定义着色器管线进行合成：

```mermaid
graph LR
    A["Layer Buffer<br/>(Texture)"] --> B["Vertex Shader<br/>(Position + UV)"]
    B --> C["Fragment Shader"]
    C --> D["Color Space<br/>Conversion"]
    D --> E["Tone Mapping<br/>(HDR→SDR)"]
    E --> F["Alpha Blend"]
    F --> G["Output Buffer"]

    style C fill:#FF9800,color:#fff
    style D fill:#2196F3,color:#fff
```

### 13.9.7 三重缓冲与缓冲区管理

应用与 SurfaceFlinger 之间的 BufferQueue 通常维护三个缓冲区：

```mermaid
graph TD
    subgraph "Buffer States"
        A["Buffer A<br/>Being Displayed"]
        B["Buffer B<br/>Queued for Display"]
        C["Buffer C<br/>App Rendering"]
    end

    subgraph "Flow"
        D["App dequeues C"] --> E["App renders into C"]
        E --> F["App queues C"]
        F --> G["SF acquires B"]
        G --> H["SF displays B"]
        H --> I["SF releases A"]
        I --> D
    end

    style A fill:#4CAF50,color:#fff
    style B fill:#FF9800,color:#fff
    style C fill:#2196F3,color:#fff
```

这种三重缓冲方案确保：

- 应用始终有缓冲区可渲染（无停顿）
- SurfaceFlinger 始终有缓冲区可供显示
- 可以丢弃帧而不会出现可见的显示故障

### 13.9.8 CompositionEngine：规划器与扁平化器（图层缓存）

决定*是否*对每个图层使用 HWC 或 GPU（13.9.5）只是问题的一半。更关键的问题在于如何避免对多帧未变的图层堆栈进行重复合成。这就是 **CompositionEngine 规划器（Planner）** 及其 **扁平化器（Flattener）** 的职责，位于 `frameworks/native/services/surfaceflinger/CompositionEngine/include/compositionengine/impl/planner/`。整个特性被称为“图层缓存”，在运行时通过 `debug.sf.enable_layer_caching 1`（或 `adb shell service call SurfaceFlinger 1040 i32 1`）启用。

**规划器。** `Planner`（`Planner.h`）是顶层编排器。每个帧，它会接收当前的图层堆栈，用其自己的话说，“启发式地确定当前图层堆栈的合成策略，并将非活跃图层扁平化到一个替代缓冲区中，以便能将其用作图层堆栈部分区域更高效的表示。” 它在选择合成策略之前调用 `plan()` —— 这会要求扁平化器要么将缓存集替换为新的可用扁平化集，要么创建新的缓存集 —— 并在之后再次更新。它拥有两个协作者：一个 `Predictor`，根据图层堆栈哈希记录观察到的合成结果，并从历史中预测 DEVICE/CLIENT 方案；以及 `Flattener`。

**扁平化器和 CachedSet。** 一个 `CachedSet`（`CachedSet.h`）是一组合并到一个缓冲区中的图层集合；单个图层是大小为 1 的 `CachedSet`，而更有意义的情况是多图层集。`Flattener`（`Flattener.h`）监测那些进入*静止*状态的图层并将它们折叠到一起：

- 一个图层的属性和缓冲区在至少 `mActiveLayerTimeout`（默认 **150 毫秒**）内未发生变化，则为“非活跃”，从而成为扁平化的候选对象。
- 扁平化器将稳定的 **Run** 缓存集分组。一个 Run “必须包含多于 1 个 CachedSet 或用于打洞”，因为扁平化单个集没有收益。
- `flattenLayers()` 对堆栈进行哈希运算，找到各个 Run，然后 `mergeWithCachedSets()` 将稳定的 Run 折叠为一个 `CachedSet`。接着 `renderCachedSets()` 将这一组通过 GPU 合成为一个缓冲区，该缓冲区从复用的 `TexturePool` 中获取。从下一帧开始，整个组变为一个缓冲区 —— 硬件合成器可以将其作为单个 **DEVICE** 图层扫描输出 —— 因此该区域每帧的合成开销从多个图层缩减为一个。

**在不占用帧时间的情况下渲染缓存集。** 合成缓存集本身会消耗 GPU 时间，因此扁平化器会仔细安排其执行。它的 `RenderScheduling` 可调参数提供了 `cachedSetRenderDuration` 预算（默认为 ~1.5 毫秒），如果某一帧没有足够的空闲时间，渲染该缓存集将被*推迟*到后续帧 —— 最多推迟 `maxDeferRenderAttempts`（默认 **240**）次，之后无论如何都会渲染，以便后续帧能受益。这避免了将一次性的扁平化开销变为本应避免的卡顿。

**打洞（Hole punching）。** 扁平化一个区域通常会覆盖掉其中包含的视频或 `SurfaceView` 图层。若启用了 `mEnableHolePunch`（默认开启），扁平化器会在扁平化缓冲区中为该图层所在位置打一个透明的洞，这样底层的缓冲区支持图层仍然可以由 HWC 直接扫描输出（DEVICE），而周围内容则由单个缓存缓冲区提供。

```mermaid
graph TD
    LS["Layer stack (per frame)"] --> PL["Planner.plan()"]
    PL --> PRED["Predictor: predict DEVICE/CLIENT<br/>plan from history"]
    PL --> FL["Flattener.flattenLayers()"]
    FL --> ACT{"Layer unchanged ><br/>mActiveLayerTimeout (150 ms)?"}
    ACT -->|"no (active)"| KEEP["Composite normally each frame"]
    ACT -->|"yes (inactive)"| RUN["Group a stable Run<br/>(more than 1 CachedSet)"]
    RUN --> REN["renderCachedSets(): GPU-composite the<br/>group into one pooled buffer<br/>(deferred if over the time budget)"]
    REN --> CS["CachedSet: one buffer for the group"]
    CS --> HWC["HWC scans out one DEVICE layer;<br/>hole-punch keeps video/SurfaceView underneath"]
    style CS fill:#9C27B0,color:#fff
    style HWC fill:#4CAF50,color:#fff
```

这就是 SurfaceFlinger 侧对“由哪部分执行渲染组合与缩减”的答案：规划器/扁平化器将静止图层*组合*到缓存缓冲区中，并将每帧合成*缩减*为更少的图层（通常仅 HWC 图层）。这也是 OOPR 图层（13.41.11 节）在回放后汇聚的地方 —— 一个静态 OOPR 图层只是扁平化器可以折叠到 CachedSet 中的另一个候选，叠加在 13.9.5 节的遮挡和 HWC 卸载缩减之上。
## 13.10 GPU 驱动接口（GPU Driver Interface）

### 13.10.1 HAL 接口（HAL Interfaces）

GPU 驱动接口定义在 `hardware/interfaces/graphics/` 中。关键的 HAL 模块（HAL modules）包括：

```mermaid
graph TD
    subgraph "Graphics HAL Stack"
        A["IComposer<br/>(HWC HAL)"]
        B["IAllocator<br/>(Gralloc HAL)"]
        C["IMapper<br/>(Buffer Mapping)"]
        D["Vulkan HAL<br/>(hwvulkan)"]
        E["EGL/GLES<br/>(Vendor Driver)"]
    end

    F["SurfaceFlinger"] --> A
    F --> B
    F --> C

    G["HWUI / Apps"] --> D
    G --> E

    A --> H["Display Hardware"]
    B --> I["Memory Allocator"]
    D --> J["GPU Hardware"]
    E --> J

    style A fill:#F44336,color:#fff
    style B fill:#FF9800,color:#fff
    style D fill:#2196F3,color:#fff
```

### 13.10.2 Gralloc 分配器（Gralloc Allocator）

缓冲区分配（Buffer allocation）由 Gralloc HAL 处理，该 HAL 通过 AIDL 在 `hardware/interfaces/graphics/allocator/aidl/` 中定义：

```
// hardware/interfaces/graphics/allocator/aidl/android/hardware/graphics/allocator/IAllocator.aidl
interface IAllocator {
    // Deprecated since IMapper 5.0; descriptor is an opaque byte[] built by
    // the client from a BufferDescriptorInfo.
    AllocationResult allocate(in byte[] descriptor, in int count);
    // The current entry point: takes a structured BufferDescriptorInfo.
    AllocationResult allocate2(in BufferDescriptorInfo descriptor, in int count);
    boolean isSupported(in BufferDescriptorInfo descriptor);
    String getIMapperLibrarySuffix();
}
```

Android 17 使用 `allocate2()` 作为当前的分配入口点；原始的接受 opaque `byte[]` 描述符的 `allocate()` 方法依然保留，仅为向后兼容 IMapper-5.0 之前的客户端。

### 13.10.3 EGL 驱动加载（EGL Driver Loading）

EGL 驱动由 `frameworks/native/opengl/libs/EGL/Loader.cpp` 中的 `Loader::open()` 加载。加载器按以下顺序搜索：

1. `libEGL_<name>.so` —— EGL 实现
2. `libGLESv1_CM_<name>.so` —— OpenGL ES 1.x 实现
3. `libGLESv2_<name>.so` —— OpenGL ES 2.0+ 实现

其中 `<name>` 来自 `ro.hardware.egl` 之类的属性或系统板级平台名称。

### 13.10.4 Vulkan 驱动加载（Vulkan Driver Loading）

如 13.3.2 节所述，Vulkan 驱动通过 `hwvulkan` HAL 模块加载。驱动库命名为 `vulkan.<name>.so`，其中 `<name>` 由以下来源决定：

```cpp
// frameworks/native/vulkan/libvulkan/driver.cpp, line 145
const std::array<const char*, 2> HAL_SUBNAME_KEY_PROPERTIES = {{
    "ro.hardware.vulkan",
    "ro.board.platform",
}};
```

### 13.10.5 可更新/游戏驱动机制（Updated/Game Driver Mechanism）

Android 通过 `GraphicsEnv` 系统支持可更新的 GPU 驱动：

```mermaid
graph TD
    A["App Launch"] --> B["GraphicsEnv"]
    B --> C{"Updated Driver<br/>Available?"}
    C -->|Yes| D["Load from<br/>updatable namespace"]
    C -->|No| E{"APEX Driver?"}
    E -->|Yes| F["Load from<br/>APEX namespace"]
    E -->|No| G["Load built-in<br/>vendor driver"]

    style D fill:#4CAF50,color:#fff
    style F fill:#FF9800,color:#fff
    style G fill:#2196F3,color:#fff
```

对于 Vulkan（`driver.cpp`，第 224 行）：
```cpp
int LoadUpdatedDriver(const hwvulkan_module_t** module) {
    auto ns = android::GraphicsEnv::getInstance().getDriverNamespace();
    if (!ns) return -ENOENT;
    android::GraphicsEnv::getInstance().setDriverToLoad(
        android::GpuStatsInfo::Driver::VULKAN_UPDATED);
    int result = LoadDriver(ns, "updatable gfx driver", module);
    if (result != 0) {
        LOG_ALWAYS_FATAL("couldn't find an updated Vulkan implementation");
    }
    return result;
}
```

### 13.10.6 硬件合成器 HAL（Hardware Composer HAL）

HWC HAL（Hardware Composer HAL）是 SurfaceFlinger 与显示硬件之间的接口。它经历了多个版本的演进：

```mermaid
graph TD
    A["HWC 1.x<br/>(Legacy C API)"] --> B["HWC 2.x<br/>(HIDL)"]
    B --> C["HWC 3.x<br/>(AIDL)"]

    style A fill:#F44336,color:#fff
    style B fill:#FF9800,color:#fff
    style C fill:#4CAF50,color:#fff
```

当前基于 AIDL 的 HWC 3 接口定义在 `hardware/interfaces/graphics/composer/aidl/` 中。关键操作：

| 操作（Operation） | 描述（Description） |
|-------------------|---------------------|
| `createDisplay` | 注册一个新的显示设备 |
| `setLayerBuffer` | 将缓冲区分配给一个图层 |
| `setLayerBlendMode` | 设置 alpha 混合模式 |
| `setLayerDataspace` | 设置图层色彩空间 |
| `setLayerTransform` | 设置旋转/翻转变换 |
| `validate` | 对图层进行分类以进行合成 |
| `present` | 将最终帧提交到显示设备 |
| `getReleaseFences` | 获取已释放缓冲区的栅栏（Fence） |

### 13.10.7 Gralloc 缓冲区分配（Gralloc Buffer Allocation）

Android 中所有图形缓冲区都通过 Gralloc HAL 分配。分配流程如下：

```mermaid
sequenceDiagram
    participant App as Application
    participant BQ as BufferQueue
    participant GA as GraphicBufferAllocator
    participant HAL as Gralloc HAL
    participant DMA as DMA-BUF / ION

    App->>BQ: dequeueBuffer()
    Note over BQ: No free buffers
    BQ->>GA: allocate(w, h, format, usage)
    GA->>HAL: IAllocator.allocate()
    HAL->>DMA: Allocate DMA buffer
    DMA-->>HAL: Buffer handle + fd
    HAL-->>GA: AllocationResult
    GA-->>BQ: GraphicBuffer
    BQ-->>App: Buffer ready
```

`BufferUsage` 标志决定了缓冲区可以在哪些场景使用：

| 标志（Flag） | 含义（Meaning） |
|--------------|-----------------|
| `GPU_TEXTURE` | 可作为纹理采样 |
| `GPU_RENDER_TARGET` | 可作为渲染目标 |
| `COMPOSER_OVERLAY` | 可作为 HWC 叠加层使用 |
| `CPU_READ_OFTEN` | 高效的 CPU 读取访问 |
| `VIDEO_ENCODER` | 可被视频编码器消费 |
| `CAMERA` | 可由相机 HAL 生产 |

### 13.10.8 通用 AIDL 类型（Common AIDL Types）

通用图形类型定义在 `hardware/interfaces/graphics/common/aidl/` 中。关键类型包括：

| 类型（Type） | 用途（Purpose） |
|--------------|-----------------|
| `PixelFormat` | 缓冲区像素格式（如 RGBA8888、RGBA_FP16 等） |
| `Dataspace` | 色彩空间 + 传输函数 + 范围 |
| `BufferUsage` | 使用标志（如 GPU_TEXTURE、GPU_RENDER_TARGET 等） |
| `BlendMode` | 硬件合成混合模式 |
| `Transform` | 显示变换（旋转、翻转） |
| `Hdr` | HDR 能力类型（HLG、HDR10、Dolby Vision） |
| `ColorTransform` | 色彩校正矩阵类型 |

---
## 13.11 深入剖析：图层渲染（Layer Rendering）

### 13.11.1 离屏图层架构（Offscreen Layer Architecture）

HWUI（Android 硬件加速 UI 渲染引擎）为需要单独合成的 `View`（视图）使用离屏渲染图层。
这包括具有非 1.0 alpha 值、图像滤镜（模糊、颜色矩阵）或拉伸效果的 `View`。
`SkiaGpuPipeline` 在 `SkiaGpuPipeline.cpp` 中管理这些图层。

```mermaid
graph TD
    A["RenderNode<br/>(LayerType::RenderLayer)"] --> B["SkSurface<br/>(GPU texture)"]
    B --> C["Render layer content<br/>into offscreen texture"]
    C --> D["Composite into parent<br/>with alpha/blend/filter"]

    E["RenderNode<br/>(promotedToLayer)"] --> F["Automatic Layer<br/>Promotion"]
    F --> B

    style A fill:#FF9800,color:#fff
    style E fill:#2196F3,color:#fff
```

### 13.11.2 图层创建与尺寸调整

图层的创建尺寸会向上取整到最近的 `LAYER_SIZE` 边界：

```cpp
// frameworks/base/libs/hwui/pipeline/skia/SkiaGpuPipeline.cpp, line 72
bool SkiaGpuPipeline::createOrUpdateLayer(RenderNode* node,
        const DamageAccumulator& damageAccumulator,
        ErrorHandler* errorHandler) {
    const int surfaceWidth =
        ceilf(node->getWidth() / float(LAYER_SIZE)) * LAYER_SIZE;
    const int surfaceHeight =
        ceilf(node->getHeight() / float(LAYER_SIZE)) * LAYER_SIZE;

    SkSurface* layer = node->getLayerSurface();
    if (!layer || layer->width() != surfaceWidth ||
        layer->height() != surfaceHeight) {
        SkImageInfo info = SkImageInfo::Make(
            surfaceWidth, surfaceHeight,
            getSurfaceColorType(), kPremul_SkAlphaType,
            getSurfaceColorSpace());
        node->setLayerSurface(SkSurfaces::RenderTarget(
            mRenderThread.getGrContext(),
            skgpu::Budgeted::kYes, info, 0,
            this->getSurfaceOrigin(), &props));
        // ...
    }
}
```

### 13.11.3 图层渲染顺序

图层渲染管线在绘制主帧之前处理所有脏图层（dirty layer）：

```cpp
// frameworks/base/libs/hwui/pipeline/skia/SkiaGpuPipeline.cpp, line 36
void SkiaGpuPipeline::renderLayersImpl(
        const LayerUpdateQueue& layers, bool opaque) {
    sk_sp<GrDirectContext> cachedContext;
    for (size_t i = 0; i < layers.entries().size(); i++) {
        RenderNode* layerNode = layers.entries()[i].renderNode.get();
        if (CC_UNLIKELY(layerNode->getLayerSurface() == nullptr)) {
            continue;
        }
        bool rendered = renderLayerImpl(
            layerNode, layers.entries()[i].damage);
        // Batch GPU context flushes
        GrDirectContext* currentContext = GrAsDirectContext(
            layerNode->getLayerSurface()
                ->getCanvas()->recordingContext());
        if (cachedContext.get() != currentContext) {
            if (cachedContext.get()) {
                ATRACE_NAME("flush layers (context changed)");
                cachedContext->flushAndSubmit();
            }
            cachedContext.reset(SkSafeRef(currentContext));
        }
    }
    if (cachedContext.get()) {
        ATRACE_NAME("flush layers");
        cachedContext->flushAndSubmit();
    }
}
```

### 13.11.4 图像固定（Image Pinning）

对于硬件位图，`SkiaGpuPipeline` 会将图像固定为 GPU 纹理，以确保它们在渲染期间可用：

```cpp
// frameworks/base/libs/hwui/pipeline/skia/SkiaGpuPipeline.cpp, line 115
bool SkiaGpuPipeline::pinImages(
        std::vector<SkImage*>& mutableImages) {
    for (SkImage* image : mutableImages) {
        if (skgpu::ganesh::PinAsTexture(
                mRenderThread.getGrContext(), image)) {
            mPinnedImages.emplace_back(sk_ref_sp(image));
        } else {
            return false;
        }
    }
    return true;
}
```

### 13.11.5 硬件缓冲区渲染

两个渲染管线都支持渲染到 `AHardwareBuffer`，用于离屏渲染目标（供 `SurfaceTexture`、`ImageReader` 等使用）：

```cpp
// frameworks/base/libs/hwui/pipeline/skia/SkiaGpuPipeline.cpp, line 153
sk_sp<SkSurface> SkiaGpuPipeline::getBufferSkSurface(
        const HardwareBufferRenderParams& bufferParams) {
    auto bufferColorSpace = bufferParams.getColorSpace();
    if (mBufferSurface == nullptr || mBufferColorSpace == nullptr ||
        !SkColorSpace::Equals(mBufferColorSpace.get(),
                              bufferColorSpace.get())) {
        mBufferSurface = SkSurfaces::WrapAndroidHardwareBuffer(
            mRenderThread.getGrContext(), mHardwareBuffer,
            kTopLeft_GrSurfaceOrigin, bufferColorSpace,
            nullptr, true);
        mBufferColorSpace = bufferColorSpace;
    }
    return mBufferSurface;
}
```

---
## 13.12 深入探究：RenderNode 绘制

### 13.12.1 RenderNodeDrawable

`RenderNodeDrawable` 类（`pipeline/skia/RenderNodeDrawable.cpp`）是连接显示列表树（Display List Tree）与 Skia 绘制系统的桥梁。它实现了 `SkDrawable`，并处理以下工作：

- 为高度与阴影进行的 Z 顺序（Z-order）重排
- 子节点到祖先表面（Ancestor Surface）的投影
- 轮廓裁剪（Outline Clipping）（用于圆角）
- 使用混合模式与滤镜的图层合成

```cpp
// frameworks/base/libs/hwui/pipeline/skia/RenderNodeDrawable.cpp, line 41
RenderNodeDrawable::RenderNodeDrawable(
        RenderNode* node, SkCanvas* canvas,
        bool composeLayer, bool inReorderingSection)
    : mRenderNode(node)
    , mRecordedTransform(canvas->getTotalMatrix())
    , mComposeLayer(composeLayer)
    , mInReorderingSection(inReorderingSection) {}
```

### 13.12.2 反向投影

Android 的 View 系统支持“投影（Projection）”—— 一个子 View 可以将其绘制内容投影到祖先 View 的表面之上。这用于实现可超出视图边界的涟漪效果：

```cpp
// RenderNodeDrawable.cpp, line 54
void RenderNodeDrawable::drawBackwardsProjectedNodes(
        SkCanvas* canvas, const SkiaDisplayList& displayList,
        int nestLevel) const {
    for (auto& child : displayList.mChildNodes) {
        if (!child.getRenderNode()->isRenderable()) continue;
        const RenderProperties& childProperties =
            child.getNodeProperties();
        if (childProperties.getProjectBackwards() &&
            nestLevel > 0) {
            SkAutoCanvasRestore acr2(canvas, true);
            canvas->concat(child.getRecordedMatrix());
            child.drawContent(canvas);
        }
        // Recurse into sub-nodes...
    }
}
```

### 13.12.3 轮廓裁剪

RenderNode 的轮廓裁剪支持矩形、圆角矩形以及任意路径：

```cpp
// RenderNodeDrawable.cpp, line 89
static void clipOutline(const Outline& outline,
        SkCanvas* canvas, const SkRect* pendingClip) {
    Rect possibleRect;
    float radius;
    if (!outline.getAsRoundRect(&possibleRect, &radius)) {
        if (pendingClip) canvas->clipRect(*pendingClip);
        const SkPath* path = outline.getPath();
        if (path) {
            canvas->clipPath(*path, SkClipOp::kIntersect, true);
        }
        return;
    }
    SkRect rect = possibleRect.toSkRect();
    if (radius != 0.0f) {
        if (pendingClip && !pendingClip->contains(rect)) {
            canvas->clipRect(*pendingClip);
        }
        canvas->clipRRect(
            SkRRect::MakeRectXY(rect, radius, radius),
            SkClipOp::kIntersect, true);
    } else {
        if (pendingClip) (void)rect.intersect(*pendingClip);
        canvas->clipRect(rect);
    }
}
```

### 13.12.4 Z 顺序与重排

具有非零 Z 值（即高度值）的节点会在一个专门的重排区段（Reordering Section）中绘制。`onDraw` 方法会在节点处于重排区段但 Z 值为零时跳过绘制：

```cpp
// RenderNodeDrawable.cpp, line 125
void RenderNodeDrawable::onDraw(SkCanvas* canvas) {
    if ((!mInReorderingSection) ||
        MathUtils::isZero(mRenderNode->properties().getZ())) {
        this->forceDraw(canvas);
    }
}
```

具有正 Z 值的节点会先绘制阴影，然后再绘制它们的内容。具有负 Z 值的节点则在其父节点内容之前绘制。由此便构建了 Android 的 Material Design 高度系统。
## 13.13 深入探讨：VulkanSurface

### 13.13.1 表面（Surface）创建

`VulkanSurface.cpp` 管理 Vulkan 与 Android 原生窗口系统之间的集成。在创建表面时，它会连接到原生窗口并配置缓冲区管理：

```mermaid
sequenceDiagram
    participant App
    participant VulkanSurface
    participant ANativeWindow
    participant Gralloc
    App->>VulkanSurface: vkCreateAndroidSurfaceKHR
    VulkanSurface->>ANativeWindow: 查询窗口属性
    ANativeWindow->>VulkanSurface: 返回尺寸/格式
    VulkanSurface->>ANativeWindow: 设置缓冲区数量
    VulkanSurface->>ANativeWindow: 设置使用标志
    Note over VulkanSurface: 创建 Swapchain 图像
```

### 13.13.2 预变换处理

Vulkan 中需要特殊处理显示旋转。VulkanSurface 会计算一个预变换矩阵，以适配显示器当前的方向：

```mermaid
graph TD
    A[原生变换] --> B{预变换模式}
    B -->|90°/270°| C[交换宽高]
    B -->|任意| D[直接映射]
    C --> E[构建旋转矩阵]
    D --> E
    E --> F[合成到最终 VkMatrix]
```

### 13.13.3 像素对齐矩阵

VulkanSurface 还包含一个“像素对齐”矩阵，该矩阵会添加一个微小偏移，以防止已对齐像素的几何体落到亚像素边界上：

```mermaid
classDiagram
    class VulkanSurface {
        +updatePreTransform()
        +getPixelSnapMatrix()
        -mPreTransform: mat4
        -mPixelSnapMatrix: mat4
    }
```

这是一项细微但重要的优化——如果没有像素对齐，非抗锯齿（non-anti-aliased）的轴对齐矩形可能因浮点精度问题而产生发丝般的间隙。
## 13.14 深入探讨：SkiaCanvas 实现

### 13.14.1 SkiaCanvas 类

`SkiaCanvas` (`SkiaCanvas.h`) 是 `Canvas` 抽象类的具体实现。它封装了一个 `SkCanvas` 并添加了 Android 特有的功能：

```cpp
// frameworks/base/libs/hwui/SkiaCanvas.h, line 41
class SkiaCanvas : public Canvas {
public:
    explicit SkiaCanvas(const SkBitmap& bitmap);
    explicit SkiaCanvas(SkCanvas* canvas);

    // State operations
    virtual int getSaveCount() const override;
    virtual int save(SaveFlags::Flags flags) override;
    virtual void restore() override;

    // Drawing operations
    virtual void drawRect(float left, float top, float right,
        float bottom, const Paint& paint) override;
    virtual void drawRenderNode(
        uirenderer::RenderNode* renderNode) override;
    // ... 40+ more draw methods
};
```

### 13.14.2 绘制循环器（Looper）模式

SkiaCanvas 实现了一种“循环器（Looper）”模式，用于应用阴影/模糊效果：

```cpp
// SkiaCanvas.h, line 190
template <typename Proc>
void applyLooper(const Paint* paint, Proc proc,
                 void (*preFilter)(SkPaint&) = nullptr) {
    BlurDrawLooper* looper = paint ? paint->getLooper() : nullptr;
    Paint pnt = paint ? *paint : Paint();
    if (preFilter) preFilter(pnt);
    this->onFilterPaint(pnt);
    if (looper) {
        looper->apply(pnt,
            [&](SkPoint offset, const Paint& modifiedPaint) {
                mCanvas->save();
                mCanvas->translate(offset.fX, offset.fY);
                proc(modifiedPaint);
                mCanvas->restore();
            });
    } else {
        proc(pnt);
    }
}
```

该模式首先绘制阴影层（带有偏移和模糊），然后绘制前景层。它用于文本阴影和投影效果。

### 13.14.3 保存栈管理

SkiaCanvas 维护一个保存栈（Save Stack），用于跟踪部分保存（仅保留矩阵或裁剪，而非两者都保留）：

```cpp
// SkiaCanvas.h, line 210
struct SaveRec {
    int saveCount;
    SaveFlags::Flags saveFlags;
    size_t clipIndex;
};
std::unique_ptr<std::deque<SaveRec>> mSaveStack;
std::vector<Clip> mClipStack;
```
## 13.15 深入探索：RenderProxy 与线程通信

### 13.15.1 RenderProxy 模式

`RenderProxy`（`renderthread/RenderProxy.cpp`）是 UI 线程（UI Thread）操作 RenderThread 的句柄。它为提交工作提供类型安全的接口：

```cpp
// frameworks/base/libs/hwui/renderthread/RenderProxy.cpp, line 48
RenderProxy::RenderProxy(bool translucent,
        RenderNode* rootRenderNode,
        IContextFactory* contextFactory)
    : mRenderThread(RenderThread::getInstance()),
      mContext(nullptr) {
    pid_t uiThreadId = pthread_gettid_np(pthread_self());
    pid_t renderThreadId = getRenderThreadTid();
    mContext = mRenderThread.queue().runSync(
        [=, this]() -> CanvasContext* {
            return CanvasContext::create(mRenderThread,
                translucent, rootRenderNode, contextFactory,
                uiThreadId, renderThreadId);
        });
    mDrawFrameTask.setContext(
        &mRenderThread, mContext, rootRenderNode);
}
```

### 13.15.2 同步与异步操作

RenderProxy 使用两种通信模式：

**同步**（`runSync`）：当 UI 线程需要获取结果时使用。
```cpp
bool RenderProxy::loadSystemProperties() {
    return mRenderThread.queue().runSync([this]() -> bool {
        bool needsRedraw = Properties::load();
        if (mContext->profiler().consumeProperties()) {
            needsRedraw = true;
        }
        return needsRedraw;
    });
}
```

**异步**（`post`）：用于“发后即忘”的操作。
```cpp
void RenderProxy::setSwapBehavior(SwapBehavior swapBehavior) {
    mRenderThread.queue().post(
        [this, swapBehavior]() {
            mContext->setSwapBehavior(swapBehavior);
        });
}
```

### 13.15.3 DrawFrameTask 交接

最关键的通信是 `DrawFrameTask.drawFrame()`，它通过互斥锁（mutex）+条件变量（condition variable）实现精准的交接：

```mermaid
sequenceDiagram
    participant UI as UI Thread
    participant Q as RenderThread Queue
    participant RT as RenderThread

    UI->>UI: DrawFrameTask.drawFrame()
    UI->>UI: mSyncResult = OK
    UI->>UI: mSyncQueued = now()
    UI->>Q: post(run)
    UI->>UI: mSignal.wait(mLock) [BLOCKED]

    RT->>RT: DrawFrameTask.run()
    RT->>RT: syncFrameState(info)
    Note over RT: Copy staging → render

    alt canUnblockUiThread
        RT-->>UI: mSignal.signal() [UNBLOCK]
        Note over UI: UI thread resumes
    end

    RT->>RT: context->draw()
    RT->>RT: GPU commands
    RT->>RT: swapBuffers()

    alt !canUnblockUiThread
        RT-->>UI: mSignal.signal() [UNBLOCK]
    end
```

UI 线程通常在同步阶段完成后即被解除阻塞（在 GPU 工作开始之前），从而允许下一帧的测量（measure）/布局（layout）/记录（record）与当前帧的 GPU 渲染并行进行。
## 13.16 深度解析：色彩管理（Color Management）

### 13.16.1 色彩管线（Color Pipeline）

Android 的图形栈在整个管线中支持广色域（Wide Color Gamut）和高动态范围（HDR）渲染：

```mermaid
graph LR
    A["App Content<br/>(sRGB / P3 / BT2020)"] --> B["HWUI<br/>Color Mode"]
    B --> C["Skia<br/>SkColorSpace"]
    C --> D["EGL/Vulkan Surface<br/>Color Space Attrib"]
    D --> E["BufferQueue<br/>Dataspace"]
    E --> F["SurfaceFlinger<br/>Color Management"]
    F --> G["HWC<br/>Layer Dataspace"]
    G --> H["Display<br/>Panel Gamut"]

    style B fill:#4CAF50,color:#fff
    style F fill:#9C27B0,color:#fff
```

### 13.16.2 HWUI 中的色彩模式（Color Mode）

HWUI 支持多种色彩模式，并通过 `EglManager.createSurface()` 进行管理：

| ColorMode | EGL 属性（Attribute） | Surface 格式（Format） | 使用场景（Use Case） |
|-----------|-----------------------|------------------------|----------------------|
| `Default` | `EGL_GL_COLORSPACE_LINEAR_KHR` | RGBA8888 | 标准 sRGB |
| `WideColorGamut` | `EGL_GL_COLORSPACE_DISPLAY_P3_PASSTHROUGH_EXT` | RGBA8888 | P3 内容 |
| `Hdr` | `EGL_GL_COLORSPACE_SCRGB_EXT` | RGBA_F16 | HDR 内容 |
| `Hdr10` | P3 直通（passthrough） + 覆盖（override） | RGBA_1010102 | HDR10 内容 |
| `A8` | None | R8 | Alpha 蒙版（Alpha masks） |

### 13.16.3 Vulkan 中的广色域

VulkanSurface 也同样支持广色域：

```cpp
// VulkanSurface.cpp (in Create method)
// Color space is set on the Vulkan swapchain through
// VkSwapchainCreateInfoKHR::imageColorSpace
// The actual dataspace is set via
// ANativeWindow_setBuffersDataSpace()
```

### 13.16.4 HDR 覆盖的变通方案（Workaround）

EglManager 包含一个值得注意的 HDR 变通方案：由于没有标准的 EGL 色彩空间用于扩展范围的 P3，它会在表面创建后覆盖数据空间（dataspace）：

```cpp
// EglManager.cpp, line 517
if (overrideWindowDataSpaceForHdr) {
    int32_t err = ANativeWindow_setBuffersDataSpace(
        window, P3_XRB);
    LOG_ALWAYS_FATAL_IF(err,
        "Failed to ANativeWindow_setBuffersDataSpace %d", err);
}
```
## 13.17 深入探索：损坏跟踪与局部更新

### 13.17.1 损坏区域概念

HWUI 会追踪屏幕哪些部分发生了更改（“损坏区域”），以最小化 GPU 工作。只有损坏的区域才需要重新渲染。

### 13.17.2 缓冲区年龄（Buffer Age）

EglManager 实现了用于局部更新的缓冲区年龄跟踪：

```cpp
// frameworks/base/libs/hwui/renderthread/EglManager.cpp, line 578
EGLint EglManager::queryBufferAge(EGLSurface surface) {
    switch (mSwapBehavior) {
        case SwapBehavior::Discard:
            return 0;  // Must redraw everything
        case SwapBehavior::Preserved:
            return 1;  // Previous frame preserved
        case SwapBehavior::BufferAge:
            EGLint bufferAge;
            eglQuerySurface(mEglDisplay, surface,
                EGL_BUFFER_AGE_EXT, &bufferAge);
            return bufferAge;  // Age of buffer contents
    }
    return 0;
}
```

缓冲区年龄告知渲染器缓冲区内容的“陈旧程度”：

- Age 0：未知/新缓冲区，必须重绘所有内容
- Age 1：前一帧的内容，只需更新损坏区域
- Age 2：两帧前的内容，需要更大的损坏区域并集
- Age N：N 帧前的内容

### 13.17.3 损坏与交换

损坏区域通过 `EGL_KHR_partial_update` 传达给驱动程序：

```cpp
// EglManager.cpp, line 604
void EglManager::damageFrame(const Frame& frame,
                              const SkRect& dirty) {
    if (EglExtensions.setDamage &&
        mSwapBehavior == SwapBehavior::BufferAge) {
        EGLint rects[4];
        frame.map(dirty, rects);
        eglSetDamageRegionKHR(mEglDisplay, frame.mSurface,
            rects, 1);
    }
}
```

并且交换操作也会携带损坏信息：

```cpp
// EglManager.cpp, line 621
bool EglManager::swapBuffers(const Frame& frame,
                              const SkRect& screenDirty) {
    EGLint rects[4];
    frame.map(screenDirty, rects);
    eglSwapBuffersWithDamageKHR(mEglDisplay, frame.mSurface,
        rects, screenDirty.isEmpty() ? 0 : 1);
}
```

---
## 13.18 深入探究：动画与帧回调

### 13.18.1 动画框架集成

HWUI 通过 `AnimatorManager`（动画管理器）类与 Android 的动画框架集成。每个 `RenderNode`（渲染节点）都拥有一个 `AnimatorManager`，负责处理在 `RenderThread`（渲染线程）上运行的属性动画：

```cpp
// frameworks/base/libs/hwui/AnimatorManager.h
class AnimatorManager {
public:
    void pushStaging(AnimationHandle handle);
    void onFrame(long long frameTimeNs);
    void animate(long long frameTimeNs);

private:
    std::vector<AnimationHandle> mStagingHandles;
    std::vector<AnimationHandle> mRunningHandles;
    BaseRenderNode* mRenderNode;
};
```

### 13.18.2 帧回调

`RenderThread` 支持为自定义渲染（例如 `TextureView`（纹理视图））提供帧回调：

```cpp
// frameworks/base/libs/hwui/renderthread/FrameCallback.h
class IFrameCallback {
public:
    virtual void onFrameAvailable(long long frameTimeNs) = 0;
    virtual ~IFrameCallback() = default;
};

// Usage in TextureView
class TextureViewLayer : public IFrameCallback {
    void onFrameAvailable(long long frameTimeNs) override {
        // Request a redraw to consume the new frame
        mTextureView->updateLayer();
    }
};
```

### 13.18.3 VSYNC-截止时间调度

`RenderThread` 使用一种复杂的调度算法，充分考虑了帧截止时间（frame deadline）：

```cpp
// Simplified scheduling logic
void RenderThread::nextFrame() {
    nsecs_t vsyncTime = mVsyncSource->getNextVsync();
    nsecs_t deadline = vsyncTime + mFrameInterval;
    nsecs_t workStart = deadline - (mFrameInterval / 4);

    // Schedule frame work at 75% of the frame interval
    // to leave time for UI thread input processing
    mDisplayEventReceiver->scheduleVsync();
    mTaskQueue->postAt(workStart, [this]() {
        processFrame(deadline);
    });
}
```

这种在截止时间前 25% 处开始调度的方式，确保 `RenderThread` 的帧绘制工作足够早地开始，从而在截止时间前完成，同时也为 UI 线程在 VSYNC 之后处理输入事件留出时间。
## 13.19 深入探究：着色器缓存（Shader Cache）与持久图形缓存（Persistent Graphics Cache）

### 13.19.1 ShaderCache

HWUI 通过 `pipeline/skia/ShaderCache.h` 维护一个持久着色器缓存（ShaderCache）。该缓存存储已编译的 GPU 着色器二进制文件，以避免在后续应用启动时重新编译：

```mermaid
graph TD
    A["Skia requests<br/>shader compilation"] --> B["ShaderCache::store()"]
    B --> C["Write to disk<br/>(persistent)"]

    D["Skia needs<br/>cached shader"] --> E["ShaderCache::load()"]
    E --> F["Read from disk"]
    F --> G["Return compiled<br/>binary"]

    style B fill:#4CAF50,color:#fff
    style E fill:#2196F3,color:#fff
```

### 13.19.2 PersistentGraphicsCache

`PersistentGraphicsCache`（持久图形缓存）是 Skia 通过其 `GrContextOptions::fPersistentCache` 接口使用的额外缓存层：

```cpp
// CacheManager.cpp, line 104
void CacheManager::configureContext(
        GrContextOptions* contextOptions,
        const void* identity, ssize_t size) {
    contextOptions->fAllowPathMaskCaching = true;
    contextOptions->fGlyphCacheTextureMaximumBytes =
        mMaxGpuFontAtlasBytes;
    contextOptions->fExecutor = &sDefaultExecutor;

    auto& shaderCache = skiapipeline::ShaderCache::get();
    shaderCache.initShaderDiskCache(identity, size);

    auto& graphicsCache =
        skiapipeline::PersistentGraphicsCache::get();
    contextOptions->fPersistentCache = &graphicsCache;
}
```

`identity` 参数是 GLES 版本字符串（对于 GL）或 Vulkan 驱动程序版本（对于 Vulkan），以确保在驱动程序变更时缓存的着色器失效。

### 13.19.3 缓存执行器（Cache Executor）

HWUI 使用 `CommonPoolExecutor` 将 Skia 的后台工作（着色器编译、纹理上传）卸载到线程池：

```cpp
// CacheManager.cpp, line 97
class CommonPoolExecutor : public SkExecutor {
public:
    virtual void add(std::function<void(void)> func) override {
        CommonPool::post(std::move(func));
    }
};
```
## 13.20 深度解析：提示会话（ADPF）

### 13.20.1 性能提示

HWUI 通过 `HintSessionWrapper` 与 Android 的动态性能框架（ADPF）集成。这使得框架能够向 CPU/GPU 调节器（Governor）传达渲染工作负载预测：

```cpp
// CanvasContext.cpp (constructor)
mHintSessionWrapper = std::make_shared<HintSessionWrapper>(
    uiThreadId, renderThreadId);
```

提示会话报告以下内容：

- 预期帧完成时间
- 实际帧完成时间
- 参与渲染的线程 ID

这使得平台能够：

- 为高负载帧提升 CPU/GPU 频率
- 为轻负载帧降低频率
- 将线程迁移到合适的 CPU 核心
## 13.21 性能特征与设计原则

### 13.21.1 关键设计决策

1. **双缓冲属性（Double-buffered properties）**：在 UI 线程（UI thread）上暂存属性，在渲染线程（RenderThread）上应用渲染属性。热路径中不使用锁。

2. **录制与重放（Recording + replay）**：Canvas 操作被录制到显示列表（display lists）中，然后由渲染线程重放。这解耦了应用代码与 GPU 提交。

3. **惰性 GPU 上下文创建（Lazy GPU context creation）**：GPU 上下文（GPU context）直到第一帧需要渲染时才创建，为后台应用节省内存。

4. **积极的缓存管理（Aggressive cache management）**：CacheManager 会根据屏幕尺寸、内存压力和应用生命周期状态持续修剪 GPU 资源。

5. **预旋转（Pre-rotation）**：VulkanSurface 在渲染变换中处理显示旋转，而不依赖显示控制器，从而降低合成开销。

6. **基于围栏的同步（Fence-based synchronization）**：原生围栏（`EGL_ANDROID_native_fence_sync`）使 GPU 之间可以直接同步，无需 CPU 介入。

### 13.21.2 常见性能陷阱

| 陷阱 | 原因 | 诊断 |
|---------|-------|-----------|
| 首帧卡顿 | 着色器编译（Shader compilation） | 在 Perfetto 中检查“shader compile” |
| 绘制耗时高 | 绘制调用过多 | 降低 View 层次深度 |
| 过多的层创建 | 复杂 View 上的 Alpha 动画 | 设置 `hasOverlappingRendering=false` |
| GPU 内存压力 | 过多的大位图 | 使用 `dumpsys gfxinfo meminfo` 分析 |
| 纹理上传停顿 | 在渲染线程上解码大图 | 使用 `prepareToDraw()` API |
| VSync 丢失 | UI 线程工作耗时过长 | 将工作移出 UI 线程 |

### 13.21.3 管道对比

```mermaid
graph LR
    subgraph "SkiaGL Pipeline"
        A1["EglManager"] --> B1["EGL Context"]
        B1 --> C1["GrDirectContext<br/>(GL)"]
        C1 --> D1["SkSurface wrapping<br/>FBO 0"]
        D1 --> E1["eglSwapBuffers"]
    end

    subgraph "SkiaVulkan Pipeline"
        A2["VulkanManager"] --> B2["VkDevice"]
        B2 --> C2["GrDirectContext<br/>(Vulkan)"]
        C2 --> D2["SkSurface wrapping<br/>VkImage"]
        D2 --> E2["vkQueuePresentKHR"]
    end

    style A1 fill:#4CAF50,color:#fff
    style A2 fill:#2196F3,color:#fff
```

| 方面 | SkiaGL | SkiaVulkan |
|--------|--------|------------|
| 上下文创建 | 更快 | 更慢（更多设置） |
| 每帧开销 | 更高（隐式状态） | 更低（显式状态） |
| 着色器编译 | 依赖驱动程序 | SPIR-V（更可预测） |
| 多线程录制 | 有限 | 更好的支持 |
| 内存管理 | 由驱动程序管理 | 显式（通过 Skia） |
| 预旋转 | 不支持 | 支持（在交换链中） |
| 缓冲区年龄 | 通过 EGL 扩展 | 通过 VkSwapchain |
## 13.22 深入探索：CanvasContext 的绘制流程

### 13.22.1 CanvasContext 的生命周期

`CanvasContext` 是窗口渲染的中央协调器。其生命周期与窗口 surface 绑定：

```mermaid
stateDiagram-v2
    [*] --> Created : CanvasContext create
    Created --> SurfaceSet : setSurface
    SurfaceSet --> Drawing : draw
    Drawing --> Drawing : subsequent frames
    Drawing --> Paused : pauseSurface
    Paused --> Drawing : resumeSurface
    Drawing --> Stopped : setStopped true
    Stopped --> Drawing : setStopped false
    Drawing --> SurfaceLost : surface destroyed
    SurfaceLost --> SurfaceSet : setSurface newWindow
    Stopped --> Destroyed : destroy
    SurfaceLost --> Destroyed : destroy
    Destroyed --> [*]
```

### 13.22.2 Surface 设置

当提供新的 surface 时，CanvasContext 会配置管线与原生窗口：

```cpp
// frameworks/base/libs/hwui/renderthread/CanvasContext.cpp, line 216
void CanvasContext::setSurface(ANativeWindow* window,
                                bool enableTimeout) {
    startHintSession();
    if (window) {
        mNativeSurface =
            std::make_unique<ReliableSurface>(window);
        mNativeSurface->init();
        if (enableTimeout) {
            ANativeWindow_setDequeueTimeout(window, 4000_ms);
        }
    } else {
        mNativeSurface = nullptr;
    }
    setupPipelineSurface();
}
```

`ReliableSurface` 包装器通过处理 `dequeueBuffer` 和 `queueBuffer` 的瞬时错误，增强了原生窗口的健壮性。

### 13.22.3 管线 Surface 配置

```cpp
// CanvasContext.cpp, line 268
void CanvasContext::setupPipelineSurface() {
    bool hasSurface = mRenderPipeline->setSurface(
        mNativeSurface ? mNativeSurface->getNativeWindow()
                       : nullptr,
        mSwapBehavior);

    if (mNativeSurface && !mNativeSurface->didSetExtraBuffers()) {
        setBufferCount(mNativeSurface->getNativeWindow());
    }

    mFrameNumber = 0;
    if (mNativeSurface != nullptr && hasSurface) {
        mHaveNewSurface = true;
        mSwapHistory.clear();
        native_window_enable_frame_timestamps(
            mNativeSurface->getNativeWindow(), true);
        native_window_set_scaling_mode(
            mNativeSurface->getNativeWindow(),
            NATIVE_WINDOW_SCALING_MODE_FREEZE);
    } else {
        mRenderThread.removeFrameCallback(this);
        mGenerationID++;
    }
}
```

### 13.22.4 缓冲区数量管理

缓冲区数量是基于窗口的最小未出队缓冲区数量计算的：

```cpp
// CanvasContext.cpp, line 186
static void setBufferCount(ANativeWindow* window) {
    int query_value;
    int err = window->query(window,
        NATIVE_WINDOW_MIN_UNDEQUEUED_BUFFERS, &query_value);
    auto min_undequeued_buffers =
        static_cast<uint32_t>(query_value);
    // min_undequeued + 2 because renderahead was already
    // factored into the query
    int bufferCount = min_undequeued_buffers + 2;
    native_window_set_buffer_count(window, bufferCount);
}
```

通常这会得到 3 个缓冲区（三重缓冲）：一个正在显示，一个正由 SurfaceFlinger 合成，一个正由应用渲染。

### 13.22.5 prepareTree 阶段

`prepareTree` 是关键的树遍历过程，用于同步所有 RenderNode 属性与显示列表：

```mermaid
graph TD
    A["CanvasContext::prepareTree()"] --> B["TreeInfo setup<br/>(MODE_FULL)"]
    B --> C["Root RenderNode<br/>prepareTree()"]
    C --> D["For each child node:"]
    D --> E["pushStagingPropertiesChanges()"]
    D --> F["pushStagingDisplayListChanges()"]
    D --> G["prepareLayer() if needed"]
    D --> H["Animate properties"]
    D --> I["Recurse into children"]

    E --> J["Copy staging props<br/>to render props"]
    F --> K["Swap staging DL<br/>to render DL"]
    G --> L["Create/resize<br/>offscreen layer"]

    style A fill:#2196F3,color:#fff
    style C fill:#4CAF50,color:#fff
```

### 13.22.6 跳帧逻辑

CanvasContext 可以在若干条件下决定跳过某一帧的渲染：

```cpp
// DrawFrameTask.cpp, line 107
canDrawThisFrame = !info.out.skippedFrameReason.has_value();
```

在以下情况下会跳过帧：

- 没有输出目标（surface 丢失）
- 上下文已停止（应用进入后台）
- 内容没有变化，且没有强制重绘

当帧被跳过时，任何待处理的纹理上传操作仍会被刷新：

```cpp
// DrawFrameTask.cpp, line 143
if (CC_LIKELY(canDrawThisFrame)) {
    context->draw(solelyTextureViewUpdates);
} else {
    // Flush pending texture uploads
    if (GrDirectContext* grContext =
            mRenderThread->getGrContext()) {
        grContext->flushAndSubmit();
    }
    context->waitOnFences();
}
```

---
## 13.23 深入探讨：WebView 集成（WebView Integration）

### 13.23.1 WebView 函子（Functors）

WebView 使用特殊的渲染路径，因为它拥有自己的 GL/Vulkan 上下文。
HWUI 通过“函子”——即 WebView 注册的用于绘制其内容的回调——来支持这一点：

```cpp
// Canvas.h, line 150
virtual void drawWebViewFunctor(int /*functor*/) {
    LOG_ALWAYS_FATAL("Not supported");
}
```

### 13.23.2 VkInteropFunctorDrawable

当运行在 Vulkan 管线（Pipeline）上时，WebView 的 GL 内容必须与 Vulkan 进行互操作。
`VkInteropFunctorDrawable` 类负责处理这种转换：

```mermaid
graph TD
    A["HWUI Vulkan Pipeline"] --> B["VkInteropFunctorDrawable"]
    B --> C["Allocate shared<br/>AHardwareBuffer"]
    C --> D["WebView renders<br/>GL content<br/>into AHardwareBuffer"]
    D --> E["Import AHardwareBuffer<br/>as VkImage"]
    E --> F["Composite into<br/>Vulkan frame"]

    style A fill:#2196F3,color:#fff
    style D fill:#4CAF50,color:#fff
```

### 13.23.3 函子图层要求（Functor Layer Requirements）

当渲染树中存在 WebView 函子时，HWUI 可能需要强制创建图层以实现正确的裁剪行为：

```cpp
// RenderProperties.h, line 167
bool prepareForFunctorPresence(
        bool willHaveFunctor,
        bool ancestorDictatesFunctorsNeedLayer) {
    bool functorsNeedLayer =
        ancestorDictatesFunctorsNeedLayer ||
        CC_UNLIKELY(isClipMayBeComplex()) ||
        CC_UNLIKELY(getOutline().willComplexClip()) ||
        CC_UNLIKELY(getRevealClip().willClip()) ||
        CC_UNLIKELY(getTransformMatrix() &&
            !getTransformMatrix()->isScaleTranslate());
    mComputedFields.mNeedLayerForFunctors =
        (willHaveFunctor && functorsNeedLayer);
    return CC_LIKELY(
        effectiveLayerType() == LayerType::None) &&
        functorsNeedLayer;
}
```

---
## 13.24 深入探究：阴影与立体高度（Shadows and Elevation）

### 13.24.1 立体高度（Elevation）模型

Android 的 Material Design 立体高度系统为具有正 Z 值的视图（View）创建环境阴影和点光源阴影：

```cpp
// RenderProperties.h, line 528
bool hasShadow() const {
    return getZ() > 0.0f &&
           getOutline().getPath() != nullptr &&
           getOutline().getAlpha() != 0.0f;
}
```

### 13.24.2 阴影颜色

每个 RenderNode 拥有独立的阴影颜色：

```cpp
// RenderProperties.h, line 533
SkColor getSpotShadowColor() const {
    return mPrimitiveFields.mSpotShadowColor;
}
SkColor getAmbientShadowColor() const {
    return mPrimitiveFields.mAmbientShadowColor;
}
```

### 13.24.3 光源

`LightingInfo` 模块维护一个全局光源位置，用于点光源阴影计算。光源几何信息在每一帧之前更新：

```cpp
// SkiaOpenGLPipeline.cpp, line 163
SkPoint lightCenter = preTransform.mapXY(
    lightGeometry.center.x, lightGeometry.center.y);
LightGeometry localGeometry = lightGeometry;
localGeometry.center.x = lightCenter.fX;
localGeometry.center.y = lightCenter.fY;
LightingInfo::updateLighting(localGeometry, lightInfo);
```

### 13.24.4 Skia 中的阴影渲染

Skia 使用 `SkShadowUtils` 来渲染阴影。阴影计算会考虑以下因素：

- 视图立体高度（Z 轴平移 + 静态立体高度）
- 光源位置和半径
- 环境光强度
- 轮廓形状（矩形、圆角矩形或路径）

```mermaid
graph TD
    A["RenderNode with Z > 0"] --> B["Compute shadow params"]
    B --> C["SkShadowUtils::DrawShadow()"]
    C --> D["Ambient shadow<br/>(soft, all around)"]
    C --> E["Spot shadow<br/>(directional, below)"]
    D --> F["Composited<br/>on canvas"]
    E --> F

    style C fill:#FF9800,color:#fff
```

---
## 13.25 深入探究：损坏累加器（DamageAccumulator）

### 13.25.1 用途

`DamageAccumulator` 跟踪在树遍历过程中屏幕的哪些区域需要重绘。当 `prepareTree` 遍历渲染节点（RenderNode）树时，每个已修改的节点会将其损坏信息报告给累加器。

### 13.25.2 变换跟踪

损坏累加器还跟踪从每个节点到根节点的当前变换（transform），这对于以下方面是必需的：

- 将节点局部损坏映射到屏幕坐标
- 计算相对于每个图层的光源位置
- 确定阴影参数

### 13.25.3 损坏传播

当渲染节点（RenderNode）属性发生变化时，损坏信息会沿着树向上传播：

```cpp
// RenderNode.h, line 248
void damageSelf(TreeInfo& info);
```

如果某个节点更改了 alpha、变换（transform）或裁剪（clip），其整个边界都会被损坏。如果只有显示列表（display list）内容发生变化，则只有旧内容边界和新内容边界的并集被损坏。
## 13.26 深入探讨：内存策略

### 13.26.1 内存策略配置

`CacheManager` 使用一个 `MemoryPolicy` 结构，该结构根据设备特性定义内存行为：

```mermaid
graph TD
    A["Device Boot"] --> B["loadMemoryPolicy()"]
    B --> C{"System or<br/>Persistent?"}
    C -->|Yes| D["Higher limits<br/>Longer retention"]
    C -->|No| E{"Foreground<br/>Service?"}
    E -->|Yes| F["Standard limits"]
    E -->|No| G["Lower limits<br/>Shorter retention"]

    style D fill:#4CAF50,color:#fff
    style F fill:#2196F3,color:#fff
    style G fill:#FF9800,color:#fff
```

### 13.26.2 资源预算计算

GPU 内存预算源自屏幕面积：

```
maxResourceBytes = screenWidth * screenHeight *
                   surfaceSizeMultiplier
```

对于 1080x2400 的显示屏，乘数为 8 时：
```
maxResourceBytes = 1080 * 2400 * 8 = 20,736,000 bytes (~20 MB)
```

### 13.26.3 后台保留

当应用进入后台时，GPU 资源会减少到前台预算的一部分：

```
backgroundResourceBytes = maxResourceBytes *
                          backgroundRetentionPercent
```

通常为 50%，因此 20MB 的前台预算在后台变为 10MB。

### 13.26.4 上下文销毁超时

当所有 CanvasContext 都停止（所有窗口隐藏）时，CacheManager 会在此超时后安排销毁 GPU 上下文：

```cpp
// CacheManager.cpp, line 316
void CacheManager::scheduleDestroyContext() {
    if (mMemoryPolicy.contextTimeout > 0) {
        mRenderThread.queue().postDelayed(
            mMemoryPolicy.contextTimeout,
            [this, genId = mGenerationId] {
                if (mGenerationId != genId) return;
                if (!areAllContextsStopped()) return;
                mRenderThread.destroyRenderingContext();
            });
    }
}
```

这会释放完全后台化应用的所有 GPU 内存。
## 13.27 深入探究：围栏同步（Fence Synchronization）

### 13.27.1 围栏（Fence）的作用

围栏是 Android 图形栈中的主要同步机制。它们允许在不阻塞 CPU 的情况下跟踪 GPU 工作。

```mermaid
graph TD
    subgraph "Fence Types"
        A["EGL Fence Sync<br/>(eglCreateSyncKHR)"]
        B["Native Fence<br/>(Android sync fd)"]
        C["Vulkan Semaphore<br/>(VkSemaphore)"]
        D["Vulkan Fence<br/>(VkFence)"]
    end

    subgraph "Usage Points"
        E["Buffer release"] --> A
        E --> B
        F["Frame presentation"] --> B
        F --> C
        G["CPU wait on GPU"] --> D
        G --> A
    end

    style A fill:#4CAF50,color:#fff
    style B fill:#2196F3,color:#fff
    style C fill:#FF9800,color:#fff
    style D fill:#F44336,color:#fff
```

### 13.27.2 EGL 中的原生围栏同步

EglManager 创建原生围栏文件描述符，用于跨进程同步：

```cpp
// EglManager.cpp, line 732
status_t EglManager::createReleaseFence(
        bool useFenceSync, EGLSyncKHR* eglFence,
        int* nativeFence) {
    *nativeFence = -1;
    if (EglExtensions.nativeFenceSync) {
        EGLSyncKHR sync = eglCreateSyncKHR(
            mEglDisplay,
            EGL_SYNC_NATIVE_FENCE_ANDROID,
            nullptr);
        glFlush();
        int fenceFd = eglDupNativeFenceFDANDROID(
            mEglDisplay, sync);
        eglDestroySyncKHR(mEglDisplay, sync);
        *nativeFence = fenceFd;
        *eglFence = EGL_NO_SYNC_KHR;
    } else if (useFenceSync && EglExtensions.fenceSync) {
        // Fall back to EGL fence sync
        *eglFence = eglCreateSyncKHR(
            mEglDisplay, EGL_SYNC_FENCE_KHR, nullptr);
        glFlush();
    }
    return OK;
}
```

### 13.27.3 GPU 侧的围栏等待

关键的 `fenceWait` 方法允许 GPU 等待围栏，而不会阻塞 CPU：

```cpp
// EglManager.cpp, line 689
status_t EglManager::fenceWait(int fence) {
    if (EglExtensions.waitSync && EglExtensions.nativeFenceSync) {
        // GPU-side wait: no CPU blocking
        int fenceFd = ::dup(fence);
        EGLint attribs[] = {
            EGL_SYNC_NATIVE_FENCE_FD_ANDROID, fenceFd,
            EGL_NONE
        };
        EGLSyncKHR sync = eglCreateSyncKHR(mEglDisplay,
            EGL_SYNC_NATIVE_FENCE_ANDROID, attribs);
        eglWaitSyncKHR(mEglDisplay, sync, 0);
        eglDestroySyncKHR(mEglDisplay, sync);
    } else {
        // CPU-side wait: blocks the calling thread
        sync_wait(fence, -1);
    }
    return OK;
}
```

GPU 侧的等待强烈推荐，因为它可以让 CPU 在 GPU 等待围栏发出信号的同时，继续准备下一帧。
## 13.28 深入探讨：拉伸与过度滚动效果

### 13.28.1 拉伸效果（Stretch Effect）

Android 12 引入了一种拉伸/过度滚动效果，可在用户滚动过界时使内容变形。这是通过 `StretchEffect` 类实现的：

```cpp
// RenderProperties.h, line 103
const StretchEffect& getStretchEffect() const {
    return mStretchEffect;
}
StretchEffect& mutableStretchEffect() {
    return mStretchEffect;
}
```

### 13.28.2 拉伸所需的图层

拉伸效果需要将变形作为后处理步骤应用到图层上：

```cpp
// RenderProperties.h, line 555
bool promotedToLayer() const {
    return mLayerProperties.mType == LayerType::None &&
           fitsOnLayer() &&
           (// ...
            mLayerProperties.getStretchEffect().requiresLayer() ||
            // ...);
}
```

### 13.28.3 StretchMask

每个 `RenderNode` 上的 `StretchMask` 定义了拉伸效果所应用的区域：

```cpp
// RenderNode.h, line 130
StretchMask& getStretchMask() { return mStretchMask; }
```
## 13.29 深入探索：强制深色（暗色主题）

### 13.29.1 自动暗色主题

HWUI 包含一种「强制深色（force dark）」模式，该模式会自动为不支持深色主题的应用反转颜色：

```cpp
// RenderNode.h (private methods)
void handleForceDark(TreeInfo* info);
bool shouldEnableForceDark(TreeInfo* info);
bool isForceInvertDark(TreeInfo& info);
```

### 13.29.2 按节点选择退出

单个视图（View）可以选择退出强制深色变换：

```cpp
// RenderProperties.h, line 564
bool setAllowForceDark(bool allow) {
    return RP_SET(mPrimitiveFields.mAllowForceDark, allow);
}
bool getAllowForceDark() const {
    return mPrimitiveFields.mAllowForceDark;
}
```

### 13.29.3 颜色变换

当强制深色模式处于活跃状态时，显示列表会经历一个颜色变换，该变换在保留色调的同时反转亮度：

```cpp
// DisplayList.h, line 151
void applyColorTransform(ColorTransform transform) {
    if (mImpl) {
        mImpl->applyColorTransform(transform);
    }
}
```

---
## 13.30 深度解析：挖洞（Hole Punching）

### 13.30.1 什么是挖洞

挖洞（Hole Punching）是一种技术，HWUI 在其渲染内容中创建一个透明的“洞”，从而允许硬件叠加层（例如视频表面或摄像头预览）透显出来：

```cpp
// Canvas.h, line 154
virtual void punchHole(const SkRRect& rect, float alpha) = 0;
```

### 13.30.2 在流程中的用法

```mermaid
graph TD
    A["App Window<br/>(HWUI rendered)"] --> B["Hole Punch<br/>(transparent region)"]
    B --> C["Hardware Overlay<br/>(video decoder output)"]
    C --> D["Display"]

    E["SurfaceFlinger"] --> F["App layer with hole"]
    E --> G["Video layer underneath"]
    F --> D
    G --> D

    style B fill:#FF9800,color:#fff
    style C fill:#4CAF50,color:#fff
```

挖洞会按每个 RenderNode（渲染节点）进行跟踪：

```cpp
// RenderNode.h, line 295
bool mHasHolePunches;
```

---
## 13.31 编译系统集成

### 13.31.1 HWUI 编译配置

HWUI 作为 `frameworks/base` 的一部分进行编译，并同时链接 Skia 与原生图形库。主要的编译目标：

- `libhwui` -- 主 HWUI 动态链接库
- `hwui_unit_tests` -- 原生单元测试
- `hwui_static_deps` -- 静态依赖库

### 13.31.2 Skia 编译集成

Skia 从 `external/skia/` 目录编译，采用 Android 专有编译配置，特点如下：

- 启用 Ganesh GPU 后端（GL 和 Vulkan）
- 启用 Android 专有 SkSurface 扩展
- 为目标架构配置 SIMD 优化
- 排除未使用的后端（Metal、Dawn、D3D）

### 13.31.3 Vulkan 加载器编译

Vulkan 加载器（`libvulkan.so`）从 `frameworks/native/vulkan/libvulkan/` 编译，其调度表根据 Vulkan 规范 XML 自动生成。
## 13.32 测试基础设施

### 13.32.1 HWUI 测试

HWUI 包含多个测试套件：

- **单元测试** (`tests/unit/`): 测试独立类，如 `RenderNode`、
  `RenderProperties`、`DamageAccumulator`
- **渲染测试** (`tests/rendering/`): 像素级精确的渲染对比测试
- **宏基准测试** (`tests/macrobench/`): 针对完整渲染管线的性能基准测试

### 13.32.2 CTS 图形测试

兼容性测试套件（Compatibility Test Suite）包含广泛的图形测试：

- **CtsGraphicsTestCases**: 测试 `Canvas`、`Paint`、`Path`、`Bitmap`
- **CtsUiRenderingTestCases**: 测试硬件加速渲染
- **CtsVulkanTestCases**: Vulkan CTS（基于 dEQP）
- **CtsEglTestCases**: EGL 一致性测试

### 13.32.3 用于测试的 Perfetto 集成

HWUI 的 ATRACE 集成支持自动化性能测试：

```cpp
// DrawFrameTask.cpp, line 91
ATRACE_FORMAT("DrawFrames %" PRId64, vsyncId);
```

```cpp
// RenderThread.cpp, line 92
ATRACE_FORMAT("queue mFrameCallbackTask to run after %.2fms",
    toFloatMillis(runAt - SteadyClock::now()).count());
```

这些 trace 事件可以在 CI 流水线中捕获并分析，以检测性能衰退。

---
## 13.33 演进与未来方向（Evolution and Future Directions）

### 13.33.1 历史管线演进

```mermaid
timeline
    title Android Graphics Pipeline Evolution
    section Early Android (1.0-2.x)
        Software rendering only : Skia CPU backend
    section Honeycomb (3.0)
        Hardware acceleration : HWUI v1 with OpenGL ES 2.0
    section Ice Cream Sandwich (4.0)
        GPU rendering default : DisplayList renderer
    section Lollipop (5.0)
        RenderThread : Async GPU rendering
    section Nougat (7.0)
        Vulkan 1.0 : New GPU API support
    section Pie (9.0)
        Skia pipeline : Replaced legacy GLES renderer
    section Android 10
        ANGLE : GL-on-Vulkan translation layer
    section Android 12
        Vulkan default : Primary render pipeline
        Stretch overscroll : New visual effect
    section Android 13+
        Graphite development : Next-gen Skia backend
        ADPF integration : Performance hints
    section Android 17
        Graphite in RenderEngine : GraphiteVkRenderEngine rollout
        Display LUTs : HWC/SurfaceFlinger HDR tone-map LUTs
        Multi-display modeset : State-machine driven mode switching
        GPU composition offload : Threaded RenderEngine for virtual displays
```

### 13.33.2 Graphite 采用路径

Skia 的 Graphite 后端是 Ganesh 的继任者。在 Android 17 中，它已在 SurfaceFlinger 的 RenderEngine（`GraphiteVkRenderEngine`，受第 13.43 节中描述的发布标志控制）中达到生产代码级别，而 HWUI 仍然使用 Ganesh 渲染（其 `RenderPipelineType` 枚举中没有 Graphite 变体）。它在 Android 上的采用路径如下：

1. 针对 Android 用例（优先合成）实现与 Ganesh 的功能对等
2. 在代表性工作负载上进行性能验证
3. 在特性标志后逐步发布 -- 在 A17 中，先是手机上的 RenderEngine，然后是桌面平台
4. 最终扩展至 HWUI 的每个应用渲染

### 13.33.3 Vulkan 优先策略（Vulkan-First Strategy）

AOSP 正朝着 Vulkan 优先的策略迈进，具体表现为：

- Vulkan 成为 HWUI 的默认渲染 API
- ANGLE 在 Vulkan 之上提供 GLES 兼容性
- Vulkan 驱动可通过 APEX 模块更新
- SurfaceFlinger 中的 RenderEngine 使用 Vulkan 后端

这通过 ANGLE 保持向后兼容性的同时，拥有了单一的 GPU API 路径，从而简化了技术栈。

### 13.33.4 GPU 驱动可更新性

基于 APEX 的驱动加载机制（合入 `driver.cpp` 第 202 行的 `LoadBuiltinDriver` 中，如 13.3.3 节所述）使得以下成为可能：

- 每月无需 OTA 即可进行 GPU 驱动更新
- 更快地修复 GPU 相关问题
- 针对每个设备进行驱动优化
- 驱动的 A/B 测试

---
## 13.34 深度解析：IRenderPipeline 接口（IRenderPipeline Interface）

### 13.34.1 管线抽象（Pipeline Abstraction）

`IRenderPipeline` 接口定义了 `SkiaOpenGLPipeline` 与 `SkiaVulkanPipeline` 都需要实现的契约。该接口是渲染逻辑与 GPU API 之间的抽象边界：

```mermaid
classDiagram
    class IRenderPipeline {
        <<interface>>
        +makeCurrent() MakeCurrentResult
        +getFrame() Frame
        +draw() DrawResult
        +swapBuffers() bool
        +setSurface() bool
        +createTextureLayer() DeferredLayerUpdater*
        +onStop()
        +onContextDestroyed()
        +isSurfaceReady() bool
        +isContextReady() bool
        +flush() unique_fd
    }

    class SkiaPipeline {
        #mRenderThread : RenderThread&
        #mColorMode : ColorMode
        +renderFrame()
        +renderLayers()
    }

    class SkiaGpuPipeline {
        -mPinnedImages : vector
        +createOrUpdateLayer()
        +pinImages()
        +unpinImages()
        +getBufferSkSurface()
    }

    class SkiaOpenGLPipeline {
        -mEglManager : EglManager&
        -mEglSurface : EGLSurface
        +makeCurrent()
        +draw()
        +swapBuffers()
    }

    class SkiaVulkanPipeline {
        -mVkSurface : VulkanSurface*
        +makeCurrent()
        +draw()
        +swapBuffers()
    }

    IRenderPipeline <|-- SkiaPipeline
    SkiaPipeline <|-- SkiaGpuPipeline
    SkiaGpuPipeline <|-- SkiaOpenGLPipeline
    SkiaGpuPipeline <|-- SkiaVulkanPipeline
```

### 13.34.2 DrawResult 结构体（The DrawResult Structure）

绘制结果将耗时信息回传给调用方：

```cpp
struct DrawResult {
    bool success;            // Whether the draw succeeded
    int64_t submissionTime;  // When GPU work was submitted
    android::base::unique_fd presentFence; // Fence for presentation
};
```

### 13.34.3 管线选择决策树（Pipeline Selection Decision Tree）

```mermaid
graph TD
    A["System Property<br/>debug.hwui.renderer"] --> B{"Value?"}
    B -->|"skiavk"| C["SkiaVulkan"]
    B -->|"skiagl"| D["SkiaGL"]
    B -->|"not set"| E["Default Selection"]
    E --> F{"Vulkan Driver<br/>Available?"}
    F -->|Yes| G{"Device Config<br/>Prefers Vulkan?"}
    G -->|Yes| C
    G -->|No| D
    F -->|No| D

    style C fill:#2196F3,color:#fff
    style D fill:#4CAF50,color:#fff
```

---
## 13.35 深入探究：RenderState

### 13.35.1 目的

`RenderState` 跟踪 RenderThread（渲染线程）上的全局渲染状态，包括：

- 活动图层（用于内存跟踪）
- 上下文销毁回调
- GPU 资源清理

### 13.35.2 上下文回调

`SkiaOpenGLPipeline` 和 `SkiaVulkanPipeline` 都注册为上下文回调：

```cpp
// SkiaOpenGLPipeline.cpp, line 49
SkiaOpenGLPipeline::SkiaOpenGLPipeline(RenderThread& thread)
    : SkiaGpuPipeline(thread), mEglManager(thread.eglManager()) {
    thread.renderState().registerContextCallback(this);
}
```

当 GPU 上下文被销毁时（例如，在内存裁剪期间），所有注册的回调都会收到通知，以便它们可以释放其 GPU 资源。

### 13.35.3 图层跟踪

RenderState 维护一组活动图层，用于内存报告：

```cpp
// CacheManager.cpp, line 244
for (std::set<Layer*>::iterator it =
        renderState->mActiveLayers.begin();
     it != renderState->mActiveLayers.end(); it++) {
    const Layer* layer = *it;
    log.appendFormat("    %s size %dx%d\n",
        layerType, layer->getWidth(), layer->getHeight());
    layerMemoryTotal +=
        layer->getWidth() * layer->getHeight() * 4;
}
```

---
## 13.36 深入探讨：帧时序与卡顿检测

### 13.36.1 JankTracker

HWUI 内置了一个卡顿检测器（`JankTracker.h`），用于监控帧时序并对丢帧进行分类：

```mermaid
graph TD
    A["Frame Completed"] --> B["JankTracker::finishFrame()"]
    B --> C{"Frame Duration<br/>> Deadline?"}
    C -->|Yes| D["Classify Jank"]
    C -->|No| E["Normal Frame"]

    D --> F{"Cause?"}
    F -->|"UI thread slow"| G["JANK_UI_THREAD"]
    F -->|"RenderThread slow"| H["JANK_RT"]
    F -->|"GPU slow"| I["JANK_GPU"]
    F -->|"Buffer stall"| J["JANK_DEQUEUE_BUFFER"]
    F -->|"Swap stall"| K["JANK_SWAP_BUFFERS"]

    style D fill:#F44336,color:#fff
    style E fill:#4CAF50,color:#fff
```

### 13.36.2 帧信息（Frame Info）追踪

每帧的时序数据被记录在一个 `FrameInfo` 数组中，包含以下时间戳：

| 索引 | 名称 | 线程 | 描述 |
|-------|------|--------|-------------|
| 0 | IntendedVsync | UI | 目标垂直同步（VSYNC）时间 |
| 1 | Vsync | UI | 实际垂直同步（VSYNC）时间 |
| 2 | HandleInputStart | UI | 输入处理开始 |
| 3 | AnimationStart | UI | 动画开始 |
| 4 | PerformTraversalsStart | UI | 测量（measure）/布局（layout）开始 |
| 5 | DrawStart | UI | 绘制记录（draw recording）开始 |
| 6 | SyncQueued | UI | 同步入队时间 |
| 7 | SyncStart | RT | 渲染线程（RenderThread）上的同步开始 |
| 8 | IssueDrawCommandsStart | RT | GPU 命令发送开始 |
| 9 | SwapBuffers | RT | 缓冲区交换时间 |
| 10 | FrameCompleted | RT | 帧完全完成 |
| 11 | DequeueBufferDuration | RT | 缓冲区出队耗时 |
| 12 | QueueBufferDuration | RT | 缓冲区入队耗时 |
| 13 | GpuCompleted | GPU | GPU 工作完成时间 |
| 14 | SwapBuffersDuration | RT | 交换操作耗时 |
| 15 | FrameDeadline | - | 本帧截止时间 |
| 16 | FrameStartTime | - | 帧起始时间戳 |
| 17 | FrameInterval | - | 期望的帧间隔 |
| 18 | VsyncId | - | 垂直同步（VSYNC）标识符 |

### 13.36.3 GPU 性能可视化

`FrameInfoVisualizer` 会在屏幕上绘制彩色条形图，显示每帧的时序信息：

```cpp
// SkiaOpenGLPipeline.cpp, line 172
if (CC_UNLIKELY(Properties::showDirtyRegions ||
    ProfileType::None != Properties::getProfileType())) {
    std::scoped_lock lock(profilerLock);
    SkCanvas* profileCanvas = surface->getCanvas();
    SkiaProfileRenderer profileRenderer(
        profileCanvas, frame.width(), frame.height());
    profiler->draw(profileRenderer);
}
```

这些条形图直接绘制在主帧内容之后的 surface canvas 上，提供了实时的性能可视化效果。

---
## 13.37 深入探讨：CommonPool 线程池（CommonPool）

### 13.37.1 后台工作分配

HWUI 使用 `CommonPool` 线程池来处理非时间关键性工作：

```cpp
// CacheManager.cpp, line 97
class CommonPoolExecutor : public SkExecutor {
public:
    virtual void add(std::function<void(void)> func) override {
        CommonPool::post(std::move(func));
    }
};
```

该线程池负责：

- 后台线程上的着色器编译
- 纹理上传调度
- 延迟的 GPU 资源清理
- 图像解码任务

### 13.37.2 与 Skia 的集成

Skia 通过该执行器（Executor）并行化内部工作：

```cpp
// CacheManager.cpp, line 108
contextOptions->fExecutor = &sDefaultExecutor;
```

这使得 Ganesh 能够将 GPU 命令录制工作分散到多个 CPU 线程上，从而缩短复杂帧的实际运行时间。

---
## 13.38 深入探讨：位图（Bitmap）处理

### 13.38.1 硬件位图（Hardware Bitmap）

Android 支持直接存储在 GPU 内存中的「硬件位图（hardware bitmap）」：

```mermaid
graph TD
    A["Bitmap.createBitmap()"] --> B{"Hardware<br/>Bitmap?"}
    B -->|Yes| C["AHardwareBuffer<br/>allocation"]
    C --> D["GPU texture<br/>(via Gralloc)"]
    B -->|No| E["Java heap<br/>allocation"]
    E --> F["CPU memory"]

    G["Draw bitmap"] --> H{"Source?"}
    H -->|Hardware| I["Direct texture<br/>binding (fast)"]
    H -->|CPU| J["Upload to GPU<br/>(slow first time)"]

    style C fill:#4CAF50,color:#fff
    style E fill:#FF9800,color:#fff
```

### 13.38.2 位图上传优化

`SkiaGpuPipeline::prepareToDraw()` 在帧渲染阶段之前将位图预上传到 GPU 内存：

```cpp
// SkiaGpuPipeline.cpp, line 137
void SkiaGpuPipeline::prepareToDraw(
        const RenderThread& thread, Bitmap* bitmap) {
    GrDirectContext* context = thread.getGrContext();
    if (context && !bitmap->isHardware()) {
        ATRACE_FORMAT("Bitmap#prepareToDraw %dx%d",
            bitmap->width(), bitmap->height());
        auto image = bitmap->makeImage();
        if (image.get()) {
            skgpu::ganesh::PinAsTexture(context, image.get());
            skgpu::ganesh::UnpinTexture(context, image.get());
            context->flushAndSubmit();
        }
    }
}
```

pin/unpin 序列会强制立即触发上传并释放引用，但纹理（texture）会保留在 GPU 资源缓存中以备后续使用。

### 13.38.3 HardwareBitmapUploader

`HardwareBitmapUploader` 类负责将软件位图转换为硬件位图，它可以使用 GL 或 Vulkan 上下文：

```mermaid
graph TD
    A["Software Bitmap"] --> B["HardwareBitmapUploader"]
    B --> C["Allocate AHardwareBuffer"]
    C --> D["Create VkImage from AHB"]
    D --> E["Copy pixel data to VkImage"]
    E --> F["Hardware Bitmap Ready"]

    style B fill:#2196F3,color:#fff
    style F fill:#4CAF50,color:#fff
```
## 13.39 附录：关键文件参考

### 13.39.1 OpenGL ES 栈

| 文件 | 路径 | 行数 | 用途 |
|------|------|-------|---------|
| `eglApi.cpp` | `frameworks/native/opengl/libs/EGL/` | 660 | EGL API 入口点 |
| `egl.cpp` | `frameworks/native/opengl/libs/EGL/` | 224 | 驱动初始化 |
| `egl_platform_entries.cpp` | `frameworks/native/opengl/libs/EGL/` | ~2,000 | 平台 EGL 实现 |
| `Loader.cpp` | `frameworks/native/opengl/libs/EGL/` | ~765 | 驱动加载 |
| `MultifileBlobCache.cpp` | `frameworks/native/opengl/libs/EGL/` | ~1,097 | 着色器缓存 |
| `egl_display.cpp` | `frameworks/native/opengl/libs/EGL/` | ~600 | 显示管理 |
| `egl_object.cpp` | `frameworks/native/opengl/libs/EGL/` | ~200 | 对象引用计数 |
| `gl2.cpp` | `frameworks/native/opengl/libs/GLES2/` | ~50 | GLES2 跳板 |

### 13.39.2 Vulkan 栈

| 文件 | 路径 | 行数 | 用途 |
|------|------|-------|---------|
| `api.cpp` | `frameworks/native/vulkan/libvulkan/` | ~1,484 | API 层 / 层管理 |
| `driver.cpp` | `frameworks/native/vulkan/libvulkan/` | ~1,953 | 驱动加载 / HAL 接口 |
| `swapchain.cpp` | `frameworks/native/vulkan/libvulkan/` | ~2,000 | 交换链（Swapchain）↔ ANativeWindow |
| `layers_extensions.cpp` | `frameworks/native/vulkan/libvulkan/` | ~500 | 层/扩展发现 |
| `api_gen.cpp` | `frameworks/native/vulkan/libvulkan/` | ~1,000 | 生成的分派 |
| `driver_gen.cpp` | `frameworks/native/vulkan/libvulkan/` | ~800 | 生成的驱动分派 |
| `null_driver.cpp` | `frameworks/native/vulkan/nulldrv/` | ~500 | 用于测试的空驱动 |
| `vkprofiles.cpp` | `frameworks/native/vulkan/vkprofiles/` | ~200 | Android 基线配置 |

### 13.39.3 HWUI 栈

| 文件 | 路径 | 行数 | 用途 |
|------|------|-------|---------|
| `RenderNode.h` | `frameworks/base/libs/hwui/` | 452 | 原生中的 View 镜像 |
| `RenderProperties.h` | `frameworks/base/libs/hwui/` | 627 | 视觉属性存储 |
| `Canvas.h` | `frameworks/base/libs/hwui/hwui/` | 298 | 抽象绘制 API |
| `SkiaCanvas.h` | `frameworks/base/libs/hwui/` | 241 | Skia Canvas 实现 |
| `DisplayList.h` | `frameworks/base/libs/hwui/` | 342 | 命令流容器 |
| `CanvasOpTypes.h` | `frameworks/base/libs/hwui/canvas/` | 75 | 操作类型枚举 |
| `RenderThread.cpp` | `frameworks/base/libs/hwui/renderthread/` | 486 | 单例渲染线程 |
| `DrawFrameTask.cpp` | `frameworks/base/libs/hwui/renderthread/` | 227 | 帧同步 + 绘制任务 |
| `CanvasContext.cpp` | `frameworks/base/libs/hwui/renderthread/` | ~1,000 | 窗口渲染协调器 |
| `EglManager.cpp` | `frameworks/base/libs/hwui/renderthread/` | 789 | EGL 上下文管理 |
| `VulkanManager.cpp` | `frameworks/base/libs/hwui/renderthread/` | ~1,200 | Vulkan 上下文管理 |
| `VulkanSurface.cpp` | `frameworks/base/libs/hwui/renderthread/` | ~500 | Vulkan 窗口表面 |
| `CacheManager.cpp` | `frameworks/base/libs/hwui/renderthread/` | 364 | GPU 内存管理 |
| `SkiaOpenGLPipeline.cpp` | `frameworks/base/libs/hwui/pipeline/skia/` | 306 | GL 渲染管线 |
| `SkiaVulkanPipeline.cpp` | `frameworks/base/libs/hwui/pipeline/skia/` | 227 | Vulkan 渲染管线 |
| `SkiaGpuPipeline.cpp` | `frameworks/base/libs/hwui/pipeline/skia/` | 195 | 通用 GPU 管线 |
| `RenderNodeDrawable.cpp` | `frameworks/base/libs/hwui/pipeline/skia/` | ~400 | 节点绘制逻辑 |
| `RenderProxy.cpp` | `frameworks/base/libs/hwui/renderthread/` | ~300 | UI 线程代理 |

### 13.39.4 系统属性参考

| 属性 | 默认值 | 描述 |
|----------|---------|-------------|
| `debug.hwui.renderer` | (因设备而异) | 强制管线：`skiagl` 或 `skiavk` |
| `debug.hwui.profile` | `false` | 启用帧时间分析 |
| `debug.hwui.overdraw` | `false` | 显示过度绘制可视化 |
| `debug.hwui.capture_skp_enabled` | `false` | 启用 SKP 捕获 |
| `debug.egl.callstack` | `false` | 在 EGL 错误时记录调用栈 |
| `debug.vulkan.layers` | (空) | 冒号分隔的 Vulkan 层 |
| `debug.gles.layers` | (空) | 冒号分隔的 GLES 层 |
| `ro.hardware.vulkan` | (设备商提供) | Vulkan 驱动名称 |
| `ro.hardware.egl` | (设备商提供) | EGL 驱动名称 |
| `ro.vulkan.apex` | (空) | Vulkan APEX 模块名称 |
| `debug.hwui.use_buffer_age` | `true` | 启用缓冲区老化优化 |
| `debug.hwui.trace_gpu_resources` | `false` | 跟踪 GPU 内存 |
| `debug.hwui.show_dirty_regions` | `false` | 闪烁显示脏区域 |
| `persist.sys.gpu.context_priority` | `0` | EGL 上下文优先级 |
| `debug.hwui.disable_vsync` | `false` | 禁用 VSYNC 同步 |
| `debug.hwui.wait_for_gpu_completion` | `false` | 在交换前强制等待 GPU 完成 |

### 13.39.5 Mermaid：完整数据流

此图总结了从 View 属性变更到显示器上像素的完整数据流：

```mermaid
graph TD
    subgraph "Java Layer"
        A1["View.setAlpha(0.5f)"]
        A2["View.invalidate()"]
        A3["ViewRootImpl.scheduleTraversals()"]
        A4["Choreographer VSYNC callback"]
        A5["ViewRootImpl.performDraw()"]
        A6["View.updateDisplayListIfDirty()"]
        A7["RecordingCanvas.drawRect()"]
    end

    subgraph "HWUI Native (UI Thread)"
        B1["RenderNode.mutateStagingProperties()"]
        B2["Canvas.create_recording_canvas()"]
        B3["SkPictureRecorder.beginRecording()"]
        B4["SkCanvas draw operations"]
        B5["RenderNode.setStagingDisplayList()"]
    end

    subgraph "HWUI Native (RenderThread)"
        C1["DrawFrameTask.run()"]
        C2["syncFrameState()"]
        C3["RenderNode.prepareTree()"]
        C4["pushStagingPropertiesChanges()"]
        C5["pushStagingDisplayListChanges()"]
        C6["CanvasContext.draw()"]
        C7["SkiaPipeline.renderFrame()"]
        C8["RenderNodeDrawable.draw()"]
        C9["SkPicture.playback()"]
    end

    subgraph "GPU Layer"
        D1["Skia Ganesh"]
        D2["GrOpsTask batching"]
        D3["GPU command buffer"]
        D4["Shader compilation"]
        D5["GPU execution"]
    end

    subgraph "Composition Layer"
        E1["BufferQueue.queueBuffer()"]
        E2["SurfaceFlinger.onMessageInvalidate()"]
        E3["HWC.validate()"]
        E4["RenderEngine (if CLIENT)"]
        E5["HWC.present()"]
        E6["Display Controller"]
        E7["Physical Display"]
    end

    A1 --> B1
    A2 --> A3
    A3 --> A4
    A4 --> A5
    A5 --> A6
    A6 --> B2
    B2 --> B3
    B3 --> B4
    A7 --> B4
    B4 --> B5

    B5 --> C1
    C1 --> C2
    C2 --> C3
    C3 --> C4
    C3 --> C5
    C2 --> C6
    C6 --> C7
    C7 --> C8
    C8 --> C9

    C9 --> D1
    D1 --> D2
    D2 --> D3
    D3 --> D4
    D4 --> D5

    D5 --> E1
    E1 --> E2
    E2 --> E3
    E3 --> E4
    E4 --> E5
    E3 --> E5
    E5 --> E6
    E6 --> E7

    style A1 fill:#4CAF50,color:#fff
    style C1 fill:#2196F3,color:#fff
    style D1 fill:#FF9800,color:#fff
    style E2 fill:#9C27B0,color:#fff
    style E7 fill:#F44336,color:#fff
```
## 13.40 术语表

| 术语 | 定义 |
|------|-----------|
| **跨进程 GPU 缓冲区句柄 (AHardwareBuffer)** | 跨进程的 GPU 缓冲区句柄 |
| **几乎原生图形层引擎 (ANGLE)** | Almost Native Graphics Layer Engine（在 Vulkan 上运行 OpenGL） |
| **缓冲区队列 (BufferQueue)** | 应用与 SurfaceFlinger 之间的生产者-消费者缓冲区管理机制 |
| **兼容性测试套件 (CTS)** | Compatibility Test Suite |
| **损伤区域 (DamageRegion)** | 需要重绘的屏幕区域 |
| **显示列表 (DisplayList)** | 录制的画布操作流 |
| **EGL** | GPU 上下文本机平台接口 |
| **帧缓冲对象 (FBO)** | Framebuffer Object（OpenGL 离屏渲染目标） |
| **Ganesh** | Skia 当前使用的 GPU 后端 |
| **嵌入式系统 OpenGL (GLES)** | OpenGL for Embedded Systems |
| **Graphite** | Skia 的下一代 GPU 后端 |
| **图形内存分配器 (Gralloc)** | 图形内存分配器 HAL |
| **GrContext** | Skia 的 GPU 上下文对象 |
| **硬件抽象层 (HAL)** | Hardware Abstraction Layer |
| **硬件合成器 (HWC)** | Hardware Composer |
| **HWUI** | 硬件 UI（Android 的原生渲染库） |
| **可安装客户端驱动 (ICD)** | Installable Client Driver（Vulkan 驱动） |
| **卡顿 (Jank)** | 可见的丢帧或画面停顿 |
| **图层 (Layer)** | 用于合成的离屏渲染目标 |
| **ProcHook** | Vulkan 加载器函数拦截点 |
| **渲染引擎 (RenderEngine)** | SurfaceFlinger 的 GPU 合成引擎 |
| **RenderNode** | Java View 的原生对应对象 |
| **渲染线程 (RenderThread)** | 每个应用中用于 GPU 渲染的专用线程 |
| **SKP** | Skia Picture（序列化的绘制命令录制数据） |
| **SkSL** | Skia 着色语言 |
| **SPIR-V** | Vulkan 的标准可移植中间表示 |
| **SurfaceFlinger** | 系统合成器 |
| **线程局部存储 (TLS)** | Thread-Local Storage |
| **VSYNC** | 来自显示器的垂直同步信号 |
| **VulkanSurface** | HWUI 的 Vulkan 窗口表面封装 |
## 13.41 Android 17: 线程化 RenderEngine 与 GPU 合成卸载

### 13.41.1 线程化 RenderEngine

SurfaceFlinger 长期以来支持在其进程内的专用工作线程上运行其 RenderEngine（渲染引擎）。实现此功能的包装器为 `RenderEngineThreaded`，声明于 `frameworks/native/libs/renderengine/threaded/RenderEngineThreaded.h`（第 38 行）。它拥有一个单独的工作线程和一个工作项队列；每次调用 `RenderEngine` API 都会被转换为一个 lambda 并排入该线程的队列：

```cpp
// frameworks/native/libs/renderengine/threaded/RenderEngineThreaded.h, line 100
const char* const mThreadName = "RenderEngine";
std::thread mThread GUARDED_BY(mThreadMutex);
// ...
using Work = std::function<void(renderengine::RenderEngine&)>;
mutable std::queue<Work> mFunctionCalls GUARDED_BY(mThreadMutex);
```

构造函数启动线程，该线程运行 `threadMain()` 并消耗工作队列：

```cpp
// frameworks/native/libs/renderengine/threaded/RenderEngineThreaded.cpp, line 50
mThread = std::thread(&RenderEngineThreaded::threadMain, this, factory);
```

此包装器在另一个*线程*上运行 RenderEngine，但仍处于 SurfaceFlinger 自己的地址空间内；其好处在于 GPU 命令的记录与提交从 SurfaceFlinger 主线程移出，从而使其可以继续锁定缓冲区并处理事务。在 Android 17 中，非线程化路径已被移除：`frameworks/native/libs/renderengine/RenderEngine.cpp`（第 66-71 行）中的 `RenderEngine::create()` *始终*返回 `RenderEngineThreaded::create(...)`，如果调用者请求了 `Threaded::No`，它会记录一个错误（“Non-threaded RenderEngine not supported”），然后仍然继续使用线程化引擎。`Threaded::Yes/No` 构建器选项、`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`（第 887 行）中的 `chooseRenderEngineType()` 以及 `mRenderEngine->isThreaded()` 查询都仍然存在，并为诸如后续的卸载合成标志之类的功能门提供输入，但底层的引擎对象始终是线程化包装器。

需要注意的是，这种离开主线程的线程化与*进程外渲染（Out-Of-Process Rendering，OOPR）*是*不同*的功能。RenderEngineThreaded 将合成保留在 SurfaceFlinger 内部，仅将 GPU 提交移至工作线程。Android 17 也附带的独立、真正的跨进程 OOPR 渲染命令通道将在 13.41.3 节中介绍。

### 13.41.2 卸载虚拟显示器合成（Android 17）

Android 17 利用线程化 RenderEngine 将*虚拟显示器*的客户端合成完全从主线程卸载。这由 `offload_gpu_composition` 标志控制：

```
# frameworks/native/services/surfaceflinger/surfaceflinger_flags_new.aconfig
flag {
  name: "offload_gpu_composition"
  namespace: "window_surfaces"
  description: "Offload virtual display client composition from main thread"
  is_fixed_read_only: true
}
```

该决定在 `SurfaceFlinger.cpp` 中做出，它结合了该标志与引擎的线程化能力：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp, line 3258
const bool canOffloadGpuComposition =
        FlagManager::getInstance().offload_gpu_composition() &&
        mRenderEngine->isThreaded();
```

当 `canOffloadGpuComposition` 成立且不需要主线程客户端合成时，SurfaceFlinger 会让虚拟 GPU 显示器在 RenderEngine 线程上异步合成，返回一个用于 present fence 的 future，而不是阻塞主线程。

```mermaid
graph TD
    A["SurfaceFlinger main thread"] --> B{"offload_gpu_composition<br/>and isThreaded()?"}
    B -->|"No"| C["Composite on main thread<br/>(blocking)"]
    B -->|"Yes (virtual display)"| D["Enqueue Work lambda"]
    D --> E["RenderEngine thread<br/>(threadMain drains queue)"]
    E --> F["GPU command record + submit"]
    F --> G["Present fence future<br/>returned to main thread"]

    style A fill:#9C27B0,color:#fff
    style E fill:#2196F3,color:#fff
    style G fill:#4CAF50,color:#fff
```

相关的 `force_slower_follower_gpu_composition_platform` 标志（同一 aconfig 文件）强制将“跟随”连接的显示器使用 GPU 合成，这样较慢的第二显示器就不会限制主显示器；这些标志共同使 SurfaceFlinger 在多显示器设置中对合成运行的位置和线程拥有更精细的控制。

### 13.41.3 真正的 OOPR：客户端记录的渲染命令通道

与线程化 RenderEngine 不同，Android 17 提供了实际的进程外渲染基础设施：一个跨进程通道，其中*客户端*进程记录 Skia 绘图命令，而 SurfaceFlinger 重放它们，而不是客户端渲染到 GraphicBuffer（图形缓冲区）并提交完成的像素。此功能由 `frameworks/native/libs/gui/libgui_flags.aconfig` 中命名空间 `window_surfaces` 下的 `out_of_process_rendering` 标志控制，目前还不是默认路径，但相关机制已完全存在于代码树中。

该通道由共享内存区域和一对生产者/消费者端点构建：

- `RenderCommandBufferProducer`（`frameworks/native/libs/gui/RenderCommandBufferProducer.cpp`）位于客户端中。其构造函数（第 51 行）在 ashmem 区域（`ashmem_create_region`，第 33 行）中分配一个 `IpcRenderRegion`，并公开 `startRecording()`（第 73 行）/ `finishRecordingAndPostFrame()`（第 79 行），以便客户端记录一帧所需的绘图操作。文件描述符通过 `SurfaceComposerClient::Transaction::setRenderCommandBuffer()`（`SurfaceComposerClient.cpp`，第 2564 行）和配对的 `setRenderCommandBufferFrameId()` 将生产者序列化到事务中（`writeToParcel` 复制了 ashmem 文件描述符）传递给 SurfaceFlinger。
- `RenderCommandBufferConsumer`（`frameworks/native/libs/gui/RenderCommandBufferConsumer.cpp`）是 SurfaceFlinger 端。它采用文件描述符，映射相同的 `IpcRenderRegion`，并通过 `consumerAcquire(frameNumber)` / `getCurrentBuffer()` 将记录的 `RenderCommandBuffer` 交给 SurfaceFlinger 进行重放。
- `IpcRenderRegion`（定义于 `gui/RenderCommandBuffer.h`）是共享结构：一个命令缓冲区的 `LocklessStaticQueue` 加上一个 `MagicRingBuffer` 上传缓冲区（`gui/MagicRingBuffer.h`），这是一个无锁的单生产者/单消费者环形缓冲区，在虚拟内存中将相同的物理页映射两次，因此环绕是自动的，读取是零拷贝且连续的。无锁队列是生产者和消费者跨进程边界共享该区域而不使用互斥锁的方式。
- `RenderResourceCache`（`frameworks/native/services/surfaceflinger/RenderResourceCache.{h,cpp}`，在 `SurfaceFlinger.h` 第 1718 行中作为 `mIpcCache` 持有）跟踪客户端注册用于其记录命令的 GraphicBuffer，以客户端的 binder 令牌为键，并在客户端死亡时通过 `DeathRecipient` 回收它们。

在合成器端，一个图层通过其 `LayerFECompositionState` 携带 `renderCommandBufferFrameId`，并且 SurfaceFlinger 处理 `eRenderCommandBufferChanged` / `eRenderCommandBufferFrameIdChanged` 事务位（`SurfaceFlinger.cpp`，约第 6016 行）来获取正确的已记录帧。甚至还有一个 `--render-command-buffer` dumpsys 钩子（`dumpRenderCommandBuffers`，`SurfaceFlinger.cpp` 第 7122 行），可将图层的记录缓冲区转储到文件。因此，与 RenderEngineThreaded 不同，这是真正的进程外：绘图命令源自另一个进程，并通过共享内存而非作为完成的帧缓冲区进入 SurfaceFlinger。

### 13.41.4 HWUI 客户端：记录而非渲染

第 13.41.3 节描述了*通道*。另一半是向其提供数据的内容：在 OOPR 应用中，正常的 HWUI 管道被替换为一个记录绘图命令而非执行它们的管道。一个进程是否使用 OOPR 是按包决定的，而不是全局的。`ViewRootImpl.useIpcRendering()` 查询系统属性，且仅当应用的基础包在允许列表中时才返回 true：

```java
// frameworks/base/core/java/android/view/ViewRootImpl.java, line 14748
private boolean useIpcRendering() {
    if (SystemProperties.get("viewroot.ipc_rendering_packages", "")
                    .contains(mBasePackageName)) {
        return true;
    }
    return false;
}
```

该布尔值一直传递到管道选择。调用链为 `ThreadedRenderer.create(context, translucent, name, useIpcRendering)` (`ThreadedRenderer.java:239`) -> `HardwareRenderer(boolean useIpcCanvas)` (`HardwareRenderer.java:266`) -> JNI `nCreateProxy(..., useIpcCanvas)` (`android_graphics_HardwareRenderer.cpp:189`) -> `RenderProxy(..., useIpcCanvas)` (`RenderProxy.cpp:50`) -> `CanvasContext::create(...)`。最后的分支选择管道对象：

```cpp
// frameworks/base/libs/hwui/renderthread/CanvasContext.cpp, line 90
CanvasContext* CanvasContext::create(RenderThread& thread, bool translucent,
                                     RenderNode* rootRenderNode, IContextFactory* contextFactory,
                                     pid_t uiThreadId, pid_t renderThreadId, bool useIpcCanvas) {
    auto renderType = Properties::getRenderPipelineType();
#ifdef __ANDROID__
    if (useIpcCanvas) {
        return new CanvasContext(thread, translucent, rootRenderNode, contextFactory,
                                 std::make_unique<skiapipeline::SkiaIpcPipeline>(thread),
                                 uiThreadId, renderThreadId);
    }
#endif
    // ...otherwise SkiaGL / SkiaVulkan as usual
```

#### 管道选择：SkiaIpcPipeline 对比 GPU 管道

```mermaid
graph TD
    VP["ViewRootImpl.useIpcRendering()<br/>system prop viewroot.ipc_rendering_packages<br/>contains this package?"]
    VP -->|"yes"| Y["useIpcCanvas = true"]
    VP -->|"no"| N["useIpcCanvas = false"]
    Y --> CHAIN["ThreadedRenderer -> HardwareRenderer<br/>-> nCreateProxy -> RenderProxy<br/>-> CanvasContext::create"]
    N --> CHAIN
    CHAIN --> CC{"useIpcCanvas?"}
    CC -->|"true"| IPC["SkiaIpcPipeline<br/>records ops, touches no GPU"]
    CC -->|"false"| GPU["SkiaOpenGLPipeline /<br/>SkiaVulkanPipeline<br/>renders into a GraphicBuffer"]
    style IPC fill:#2196F3,color:#fff
    style GPU fill:#4CAF50,color:#fff
```

`SkiaIpcPipeline`（`frameworks/base/libs/hwui/pipeline/skia/SkiaIpcPipeline.{h,cpp}`，Android 17 新增）是一个简化的 `IRenderPipeline`：它从不接触 GPU。`makeCurrent()`、`getFrame()`、`flush()`、`pinImages()`、`getSurface()` 和 `createTextureLayer()` 都是返回空/假/null 的存根，并且 `isContextReady()` 硬编码为 `true`，因为没有本地 GPU 上下文需要等待。相反，构造函数连接了一个记录器并启用了 OOPR 客户端：

```cpp
// frameworks/base/libs/hwui/pipeline/skia/SkiaIpcPipeline.cpp, line 41
SkiaIpcPipeline::SkiaIpcPipeline(renderthread::RenderThread& thread)
        : SkiaPipeline(thread), mOoprClient(OoprClient::getInstance()) {
    mIPCRecordingCanvas = std::make_shared<IPCRecordingCanvas>(mOoprClient->getIPCResourceCache());
    // ...
    mOoprClient->enableOutOfProcessRendering();
```

`IPCRecordingCanvas`（`frameworks/native/libs/ipcrenderbuffer/`，也是新增的）是记录的核心。它继承自 `SkCanvasVirtualEnforcer<SkNoDrawCanvas>`——一个不绘制任何内容的 Skia 画布——并重写每个 `onDraw*`、`onClip*`、`willSave`、`willRestore` 和矩阵钩子，以将调用*序列化*到命令缓冲区中，而不是光栅化它。完整的操作词汇是 `RenderBufferOpType` 枚举（`RenderBufferOpTypes.h`），范围从 `TYPE_SAVE` 到 `TYPE_UPLOADTYPEFACE`（共 46 种操作类型），且与 Skia 画布 API 一一对应：`TYPE_DRAWRECT`、`TYPE_DRAWPATH`、`TYPE_DRAWTEXTBLOB`、`TYPE_CLIPRRECT`、`TYPE_DRAWWEBVIEW`、`TYPE_DRAWVECTORDRAWABLE` 等。一帧变成了一个序列化的操作列表，而非像素堆。

#### 线程化：OOPR 复用现有的 RenderThread

OOPR 不会向应用进程添加线程，也不会将记录移出 RenderThread。`SkiaIpcPipeline` 是一个普通的 `IRenderPipeline`，与 GPU 管道完全一样：`class SkiaIpcPipeline : public SkiaPipeline`（`SkiaIpcPipeline.h:45`）以及 `class SkiaPipeline : public renderthread::IRenderPipeline`（`SkiaPipeline.h:42`）。`CanvasContext::create` 中的选择分支（如上所示，`CanvasContext.cpp:90`）将*相同的* `RenderThread&` 传递给它，就像传递给 `SkiaOpenGLPipeline` 或 `SkiaVulkanPipeline` 一样，并且基类构造函数存储了它（`SkiaPipeline.cpp:61`——`SkiaPipeline(RenderThread& thread) : mRenderThread(thread)`）。因此，帧的生成保持在进程已拥有的单个 RenderThread 上；OOPR 更换了*管道*，而不是*线程模型*。

变化的是该线程在每一帧上执行的操作。使用 GPU 管道时，RenderThread 调用 EGL/Vulkan 上下文上的 `makeCurrent()`，将 RenderNode 显示列表重放到该上下文中，并提交 GPU 工作。使用 OOPR 时，相同的 `CanvasContext::draw()` -> `SkiaIpcPipeline::draw()` 调用（`SkiaIpcPipeline.cpp:157`）改为将帧记录到 `IPCRecordingCanvas` 中，并序列化到 RenderCommandBuffer 中。客户端上完全没有 GPU 部分：`makeCurrent()` 返回 `MakeCurrentResult::AlreadyCurrent`，而 `isContextReady()` 硬编码为 `true`（`SkiaIpcPipeline.cpp:148`），因为没有 EGL surface 或 Vulkan 设备需要设置为当前。唯一保留的、类似上下文的调用是在分配图层后备时使用的 `mRenderThread.getGrContext()`（`SkiaIpcPipeline.cpp:138`），它借用 RenderThread 的共享上下文用于记录，而非用于绘制窗口。

| | SkiaGL / SkiaVulkan 管道 | SkiaIpcPipeline (OOPR) |
|---|---|---|
| 运行于 | RenderThread | RenderThread（相同） |
| `draw()` 所做 | 将显示列表重放到 GPU 上下文中 | 将操作记录到 RenderCommandBuffer 中 |
| 客户端 GPU 上下文 | 创建并设置为当前的 EGL/Vulkan surface | 无——`makeCurrent()` 返回 `AlreadyCurrent` |
| 光栅化 | RenderThread 自己的 GPU 上下文 | SurfaceFlinger 的 RenderEngine（不同进程） |
| OOPR 添加的线程 | -- | 0 |

因此，RenderThread 不变地被复用为每个进程的帧编排器；OOPR 将其工作从*光栅化并提交*缩小为*记录并通过 IPC 提交*，像素稍后由 SurfaceFlinger 的 RenderEngine 生成（第 13.41.6 节）。这种复用解释了为什么 OOPR 客户端永远不会阻塞在自己的 GPU 栅栏上，以及为什么一帧的 GPU 成本完全离开应用的 RenderThread（第 13.41.9 节）。

### 13.41.5 共享资源：OoprClient 与资源缓存

记录的操作列表仅对基元是自包含的。位图、硬件图像和图层渲染目标不能内联到命令流中，因此 OOPR 以带外方式携带它们。单例 `OoprClient`（`frameworks/base/libs/hwui/hwui/OutOfProcessRendering.{h,cpp}`，Android 17 新增）跟踪帧引用的每个资源，并根据像素所在位置使用两种策略：

- **由 GraphicBuffer 支持的图像**（硬件位图和 HWUI 图层渲染目标）被注册为共享的 `GraphicBuffer`。`OoprClient::registerBuffer()` 在 `IPCClientResourceCache` 中记录该缓冲区；`sendPendingBitmapRegistrations()`（`OutOfProcessRendering.cpp:268`），每帧从 `SkiaIpcPipeline::draw()` 调用，通过 `ComposerService::getComposerService()->registerGraphicBuffers(registerInfo)` 将批次刷新到 SurfaceFlinger。每次注册都携带客户端的 `renderResourceToken`——一个客户端拥有的 `BBinder`——以便服务器可以将缓冲区限定到该客户端。
- **堆位图**没有 GraphicBuffer，因此 `registerBitmap()` 改为在命令缓冲区的上传区域中发出一个内联的 `UploadBitmap` 操作（`TYPE_UPLOADBITMAP`），并在图像被丢弃时发出 `FreeBitmap`（`TYPE_FREEBITMAP`）。

HWUI 图层需要一个 SurfaceFlinger 稍后可以绘入的渲染目标，因此 `OoprClient::createLayerSurface()`（`OutOfProcessRendering.cpp:138`）分配一个带有 `USAGE_HW_TEXTURE | USAGE_HW_RENDER` 的 `GraphicBuffer`，通过后端纹理将其包装为一个 Skia `SkSurface`，并返回两者；`SkiaIpcPipeline::createOrUpdateLayer()` 使用它，使得图层的像素存在于合成器可以采样的缓冲区中。

#### 端到端 OOPR 数据流

```mermaid
graph LR
    subgraph APP["App process (RenderThread)"]
        V["View.draw() -> RecordingCanvas"] --> RN["RenderNode display list"]
        RN --> SIP["SkiaIpcPipeline.draw()"]
        SIP --> IRC["IPCRecordingCanvas<br/>(SkNoDrawCanvas recorder)"]
        IRC --> RCB["RenderCommandBuffer<br/>(ashmem, lock-free queue)"]
        SIP --> OC["OoprClient<br/>resource registration"]
    end
    subgraph SF["SurfaceFlinger process"]
        CONS["RenderCommandBufferConsumer"]
        RRC["RenderResourceCache<br/>(keyed by render token)"]
        RE["SkiaRenderEngine<br/>renderCommandBufferToCanvas()"]
        CONS --> RE
        RRC --> RE
        RE --> OUT["Composited layer pixels"]
    end
    RCB -->|"Transaction.setRenderCommandBuffer<br/>+ setRenderCommandBufferFrameId"| CONS
    OC -->|"ComposerService.registerGraphicBuffers"| RRC
    style SIP fill:#2196F3,color:#fff
    style RE fill:#9C27B0,color:#fff
    style OUT fill:#4CAF50,color:#fff
```

`SkiaIpcPipeline::setSurfaceControl()` 是将两半连接到图层的地方：它调用 `Transaction.setRenderResourceToken(sc, token)` 和 `Transaction.setRenderCommandBuffer(sc, producer)`（`SkiaIpcPipeline.cpp:83-86`），并且每帧提交 `setRenderCommandBufferFrameId(sc, frameNumber)`（第 287/293 行）。在服务器端，匹配的 `RenderResourceCache`（作为 `SurfaceFlinger.h` 中的 `mIpcCache` 持有，见 13.41.3 节）由相同的令牌键控，并在客户端进程死亡时通过 `DeathRecipient` 回收客户端的缓冲区。

### 13.41.6 在 RenderEngine 中重放命令缓冲区

记录的操作最终在 SurfaceFlinger 的 RenderEngine 内部变成像素。当图层携带 `renderCommandBuffer` 时，`SkiaRenderEngine::drawLayersInternal()` 首先将已注册的 GraphicBuffer 具体化为 Skia 对象——每个都成为一个后端纹理和一个 `SkImage`（或用于渲染目标的 `SkSurface`）——然后将操作列表直接重放到图层的合成画布上：

```cpp
// frameworks/native/libs/renderengine/skia/SkiaRenderEngine.cpp, line 1577
if (layer.renderCommandBuffer) {
    SFTRACE_NAME("RenderCommandBuffer");
    if (layer.renderResourceCache) {
        for (auto& [id, bitmap] : layer.renderResourceCache->bitmaps) {
            // turn each registered GraphicBuffer into a backend texture / SkImage / SkSurface
        }
    }
    // ...
    renderCommandBufferToCanvas(layer.renderResourceCache.get(),
                                layer.renderCommandBuffer.get(), canvas, [&](int) {});
}
```

由于重放直接绘制到合成目标上，这些图层永远不会有独立的、每个应用的帧缓冲区：应用的绘制配方在合成时由合成器的单一 GPU 上下文执行。`renderCommandBufferToCanvas()` 本身位于 `frameworks/native/libs/ipcrenderbuffer/src/RenderBufferOps.cpp:335`，遍历操作列表，将每个 `IPCRenderBufferOp` 分发回真实的 `SkCanvas`。相同的例程被一个独立的调试工具 `replay_render_buffer`（`replay_render_buffer.cpp`，带有自己的 `main()`）复用，该工具可以加载捕获的缓冲区并将其重放为 PNG，也被 `dumpsys SurfaceFlinger --render-command-buffer` 钩子（`dumpRenderCommandBuffers`，13.41.3 节）复用。

#### 一个 OOPR 帧端到端

```mermaid
sequenceDiagram
    participant UI as UI thread
    participant RT as RenderThread (SkiaIpcPipeline)
    participant SF as SurfaceFlinger
    participant RE as RenderEngine

    UI->>RT: syncAndDrawFrame (display list)
    RT->>RT: IPCRecordingCanvas records ops into RenderCommandBuffer
    RT->>SF: OoprClient.sendPendingBitmapRegistrations -> registerGraphicBuffers
    RT->>SF: Transaction.setRenderCommandBuffer + setRenderCommandBufferFrameId
    SF->>SF: Layer picks up renderCommandBufferFrameId
    SF->>RE: composite layer
    RE->>RE: materialize registered GraphicBuffers as SkImages
    RE->>RE: renderCommandBufferToCanvas (replay ops)
    RE-->>SF: composited pixels
```

整体的架构效果是，对于允许列表中的应用，GPU 渲染完全移出应用进程：应用进程记录并发送一个显示列表加上共享缓冲区，而 SurfaceFlinger 的 RenderEngine 在单个共享的 GPU 上下文中进行实际的绘制。收益是更少的每应用 GPU 上下文（更少的驱动内存）、合成器选择跳过绘制完全遮挡图层的可能性，以及一个不需要自己的 GPU 驱动映射的应用进程。截至 Android 17，它仍然是实验性的，并按包控制，因此 13.6 节中的进程内 SkiaGL/SkiaVulkan 管道仍然是绝大多数应用运行的管道。

### 13.41.7 多个客户端，多个窗口，一个 GPU 上下文

上面的单窗口走查隐藏了 OOPR 真正发挥价值的地方：屏幕几乎从不显示一个窗口。带有动态壁纸的启动器、分屏中的两个应用、带有多个窗口的自由形式桌面，或显示主窗口加对话框的一个应用，都是常见情况，而 OOPR 正是围绕此构建的。有两个边界很重要，并且它们被故意设为*不同*。

**每个窗口：独立的命令通道。** 每个窗口是一个独立的 `ViewRootImpl`，拥有自己的 `HardwareRenderer`，因此每个窗口都有自己的 `SkiaIpcPipeline`、自己的 `IPCRecordingCanvas`，因而有自己的 `RenderCommandBuffer`。一个多窗口应用将每个窗口的帧记录到单独的 ashmem 通道，并将其附加到该窗口的 `SurfaceControl`。在服务器端，每个图层在其 `LayerSnapshot`（`frameworks/native/services/surfaceflinger/FrontEnd/LayerSnapshot.cpp:606`）中携带自己的 `renderCommandBuffer` 和 `renderCommandBufferFrameId`，因此合成器独立获取每个窗口的帧。

**每个进程：一个共享的资源令牌和缓存。** `OoprClient::getInstance()` 是一个进程级单例，具有单个 `renderResourceToken`（一个 `BBinder`）和单个 `IPCClientResourceCache`。进程中的每个 `SkiaIpcPipeline` 都使用相同的令牌标记其 `SurfaceControl`（`SkiaIpcPipeline::setSurfaceControl` 调用 `setRenderResourceToken(sc, getDefaultRenderResourceToken())`）。收益是：应用上传一次的硬件位图被注册一次，并被该应用的*所有*窗口复用，而不是每个窗口重新发送。在服务器端，`LayerSnapshotBuilder` 按令牌解析每个图层的缓存，因此共享令牌的图层共享一个 `IPCServerResourceCache`：

```cpp
// frameworks/native/services/surfaceflinger/FrontEnd/LayerSnapshotBuilder.cpp, line 1076
snapshot.renderResourceToken = requested.renderResourceToken;
if (snapshot.renderResourceToken) {
    snapshot.renderResourceCache =
            args.renderResourceCache->getCache(snapshot.renderResourceToken);
}
```

同一应用的两个窗口解析到*相同*的服务器缓存；两个不同的应用得到两个不同的缓存。服务器端的 `mCaches` 映射（13.41.4 / `RenderResourceCache.cpp`）因此为每个客户端进程持有一个 `IPCServerResourceCache`，并且当该进程死亡时，`DeathRecipient` 通过一次 `mCaches.erase(token)` 回收整个进程的资源。

#### 多个 OOPR 客户端在单个 GPU 上下文中合成

```mermaid
graph TD
    subgraph PA["App A process (multi-window)"]
        A1["Window A1<br/>SkiaIpcPipeline + cmd buffer"]
        A2["Window A2 / dialog<br/>SkiaIpcPipeline + cmd buffer"]
        TA["OoprClient singleton<br/>token Ta, shared resource cache"]
        A1 -->|"shares token Ta"| TA
        A2 -->|"shares token Ta"| TA
    end
    subgraph PB["App B process (split-screen)"]
        B1["Window B1<br/>SkiaIpcPipeline + cmd buffer"]
        TB["OoprClient singleton<br/>token Tb, shared resource cache"]
        B1 -->|"shares token Tb"| TB
    end
    subgraph SF["SurfaceFlinger: one GPU context"]
        SCA["server cache for Ta"]
        SCB["server cache for Tb"]
        RE["threaded RenderEngine<br/>replays every visible layer"]
        SCA --> RE
        SCB --> RE
        RE --> OUT["single composited frame"]
    end
    A1 -->|"layer + cmd buffer"| RE
    A2 -->|"layer + cmd buffer"| RE
    B1 -->|"layer + cmd buffer"| RE
    TA -->|"registerGraphicBuffers"| SCA
    TB -->|"registerGraphicBuffers"| SCB
    style RE fill:#9C27B0,color:#fff
    style OUT fill:#4CAF50,color:#fff
```

所有这些命令缓冲区汇聚到 SurfaceFlinger 的*一个*线程化 RenderEngine（13.41.1），该引擎使用单个 GPU 上下文将每个可见图层的操作重放到单个合成帧中。比较一下屏幕上带有 N 个可见 OOPR 窗口（分布在多个应用）的两种模型：

| | 经典进程内 HWUI | OOPR |
|---|---|---|
| GPU 上下文 | 每个应用进程一个 + SurfaceFlinger | 仅 SurfaceFlinger |
| 每个应用发送 | 每个窗口一个完成的 GraphicBuffer | 一个记录的命令缓冲区 + 共享资源句柄 |
| 重复的驱动/GPU 内存 | 每个进程 | 应用进程中无 |
| 被遮挡的窗口 | 仍由应用渲染，然后丢弃 | 配方完全无需重放 |
| 应用进程 GPU 驱动映射 | 需要 | 不需要 |

最后两行是结构性的优势。因为绘制工作在合成时于合成器内部进行，合成器——已经计算了每个图层的可见区域和遮挡——可以在窗口完全被覆盖时拒绝重放其命令缓冲区，因此被遮挡的应用的帧“渲染”成本为零。而且，由于 OOPR 应用从不接触 GPU，其进程完全不需要 GPU 驱动映射，这减小了其内存占用和攻击面。这些优势随同时可见的窗口数量而扩展，这正是该功能围绕多窗口和多客户端布局而非单个前台应用设计的原因。

### 13.41.8 帧生命周期与跨进程同步

帧的归宿是共享内存中的 `IpcRenderRegion`，它容纳两样东西：一个 `LocklessStaticQueue<RenderCommandBuffer, 4>`（一个四深度的命令缓冲区环形队列）和一个用于内嵌位图像素的 `MagicRingBuffer<16 * 1024 * 1024>`（13.41.3）。该队列是跨进程同步原语。它携带两个单调递增的原子计数器：

```cpp
// frameworks/native/libs/gui/include/gui/LocklessStaticQueue.h, line 34
alignas(cacheAlign) std::atomic<uint64_t> mLo{0};   // oldest unconsumed frame
alignas(cacheAlign) std::atomic<uint64_t> mHi{0};   // next write slot
// mLo == mHi  => empty ; mHi == mLo + N => full ; release/acquire, no lock
```

生产者写入 `mBuffer[mHi % 4]` 然后递增 `mHi`；消费者读取 `mBuffer[mLo % 4]` 然后递增 `mLo`。没有互斥锁穿越进程边界——这两个计数器上的释放/获取排序就是完整的同步。一个帧经历五个阶段：

1. **记录**（应用 RenderThread，`SkiaIpcPipeline::draw`）。`IPCRecordingCanvas::startRecording()` 调用 `RenderCommandBufferProducer::startRecording()`，它返回写入槽位 `mBuffer[mHi % 4]` 并重置它。重放 RenderNode 显示列表将操作序列化到该缓冲区（以及将大位图放入上传环形缓冲区），`sendPendingBitmapRegistrations` 刷新任何 GraphicBuffer 注册，并且 `endRecording()` 调用 `finishRecordingAndPostFrame()` -> `pushBack()`，它通过释放存储递增 `mHi`。现在帧已发布，其帧号就是 `mHi`（`getFrameNumber()`）。
2. **发布与同步**（`SkiaIpcPipeline::swapBuffers`，第 238 行）。它标记交换，构建一个 `SurfaceComposerClient::Transaction`，并调用 `setRenderCommandBufferFrameId(mSurfaceControl, getFrameNumber())`。这是握手：它告诉 SurfaceFlinger “对于这个图层，锁定已记录的帧 N”。然后它附加一个事务完成回调，合并任何针对此帧号的待处理几何事务（`mergePendingTransactions`），并 `apply()`。因为图层的几何变化和其渲染命令帧 id 搭乘*相同*的原子事务，记录的内容和匹配的图层状态一起锁定——没有新命令针对旧尺寸绘制的时间窗口。
3. **获取**（SurfaceFlinger，`RenderCommandBufferConsumer::consumerAcquire`）。它推进 `mLo` 向请求的帧，丢弃任何更旧的内容：

   ```cpp
   // frameworks/native/libs/gui/RenderCommandBufferConsumer.cpp, line 54
   void RenderCommandBufferConsumer::consumerAcquire(uint64_t frameNumber) {
       while (!mRenderRegion->mCommandBuffers.empty()) {
           uint64_t lo = mRenderRegion->mCommandBuffers.getLo();
           uint64_t hi = mRenderRegion->mCommandBuffers.getHi();
           // stop at the requested frame OR the newest available one
           if (lo + 1 >= frameNumber || lo + 1 == hi) {
               return;
           }
           mRenderRegion->mCommandBuffers.popFront();
       }
   }
   ```

   然后 `getCurrentBuffer()` 返回 `front()` = `mBuffer[mLo % 4]`。因此 SurfaceFlinger 总是重放事务指定的帧，并且如果应用超前运行，消费者会丢弃过期帧，而不是积累积压。
4. **重放**（RenderEngine，`renderCommandBufferToCanvas`，13.41.6）将操作绘制到合成帧中。
5. **退役**（`SkiaIpcPipeline::transactionCallback`，第 210 行）。当事务完成时，SurfaceFlinger 报告 `SurfaceControlStats`；客户端将它们与待处理的 `SurfaceControl` 匹配，并用锁定时间、GPU-合成完成栅栏和显示呈现栅栏填充每个帧的 `FrameEvents` 槽位（一个十深度的环形队列）。`getFrameTimestamps()` 按帧号读回这些信息。

#### 一个 OOPR 帧通过无锁队列

```mermaid
sequenceDiagram
    participant RT as RenderThread producer
    participant Q as Shared ashmem queue
    participant TX as Binder transaction
    participant SF as SurfaceFlinger consumer
    participant RE as RenderEngine

    RT->>Q: startRecording, getWriteSlot at mBuffer[mHi mod 4]
    RT->>Q: record ops, big bitmaps into upload ring
    RT->>Q: finishRecordingAndPostFrame, pushBack increments mHi
    Note over RT,Q: frameNumber = mHi
    RT->>TX: setRenderCommandBufferFrameId(sc, frameNumber), apply
    TX->>SF: latch transaction for this frame id
    SF->>Q: consumerAcquire(frameNumber), drop stale, advance mLo
    SF->>RE: getCurrentBuffer = front at mBuffer[mLo mod 4]
    RE->>RE: renderCommandBufferToCanvas replays the ops
    SF-->>RT: transaction completed: latch + present fences
    Note over RT: FrameEvents[frameNumber] filled, getFrameTimestamps works
```

关键的是，时序路径在移出进程后幸存下来。`setFrameTimelineInfo()` 将 vsync id、输入事件 id 和其余的 `FrameTimeline` 数据（第 14 章）在匹配的帧号处转发到事务中，因此该帧仍然归属于正确的 vsync 时间线，用于 ADPF 和卡顿分类。并且由于呈现和 GPU-合成栅栏通过 `transactionCallback` 返回，OOPR 应用报告与正常渲染应用相同的 `FrameMetrics` 和呈现时间线——即使它自己未发出任何 GPU 工作——时间从 SurfaceFlinger 的合成中恢复，并按帧号映射回来。

### 13.41.9 OOPR 如何解决性能问题

OOPR 不仅仅是一个隔离功能；上述帧路径移除了经典进程内管道在每帧上付出的两项成本。

**应用 RenderThread 上无 GPU 工作。** 通常，RenderThread 既记录显示列表*又*驱动 GPU——EGL/Vulkan 上下文、着色器编译、命令提交、`eglSwapBuffers`。在 OOPR 下，RenderThread 仅将操作序列化到共享内存中；没有需要设置为当前状态的 GPU 上下文，没有要提交的内容，也没有要交换的内容，因此它完成帧的速度快得多，而繁重的 GPU 工作移至 SurfaceFlinger 已经线程化的 RenderEngine（13.41.1）。该管道直接广告了这一点：`getLastDequeueDuration()` 返回 0，而 `setWaitForBufferReleaseCallback()` 是空操作，因为没有 GPU 缓冲区需要出队或释放栅栏需要等待。

**无 BufferQueue 往返。** 经典窗口通过 `dequeueBuffer`/`queueBuffer` 发布帧，并等待缓冲区释放栅栏——这是出队阻塞和三重缓冲延迟的来源。OOPR 用四深度的无锁命令队列替换了每窗口的 BufferQueue：发布一帧是共享内存中的单个原子 `mHi++`，无系统调用，无每操作复制，而大型像素作为由 id 引用的 GraphicBuffer 共享一次，而不是每帧重新复制。

#### 每帧路径：经典 BufferQueue 对比 OOPR 命令通道

```mermaid
graph TB
    subgraph CL["Classic in-process pipeline (per app, per window)"]
        C1["RenderThread records display list"]
        C2["GPU draws into a GraphicBuffer<br/>(app's own GPU context)"]
        C3["dequeueBuffer / queueBuffer<br/>through a BufferQueue"]
        C4["wait on buffer-release fence<br/>(dequeue stalls, triple buffering)"]
        C1 --> C2 --> C3 --> C4
    end
    subgraph OO["OOPR pipeline"]
        O1["RenderThread records display list"]
        O2["serialize ops to lock-free queue<br/>(no GPU, no syscall per op)"]
        O3["apply transaction with frame id"]
        O4["SurfaceFlinger replays + composites<br/>(one shared GPU context)"]
        O1 --> O2 --> O3 --> O4
    end
    style C2 fill:#E53935,color:#fff
    style C4 fill:#E53935,color:#fff
    style O2 fill:#2196F3,color:#fff
    style O4 fill:#9C27B0,color:#fff
```

**无阻塞的背压。** 由于队列是无锁单生产者/单消费者环形队列，任一方永远不会获取跨进程锁。`consumerAcquire` 通过跳过过期帧到最新帧来限制延迟，因此暂时慢速的合成器永远不会阻塞应用或积累积压——它只是丢弃到当前帧——而四槽环形队列限制了快速应用在必须等待之前可以记录多超前。

**系统范围收益叠加（13.41.7）。** 将所有可见窗口合并到 SurfaceFlinger 的单个 GPU 上下文上，移除了每个应用的 GPU 上下文切换开销和重复的驱动内存，使合成器可以跳过重放完全被遮挡的窗口，并允许应用进程避免映射 GPU 驱动程序。这些节省随同时可见窗口的数量而增长。

该设计在不放弃可观察性的前提下获得了所有这些：完整的 `FrameMetrics`、呈现栅栏和 FrameTimeline/vsync 归属仍然流回（13.41.8），因此 JankTracker 和 ADPF（第 14 章）继续工作。唯一的每帧新增成本是序列化显示列表和跨越一个 binder 事务，并且两者都是有界的——显示列表通过共享内存无锁传输，资源注册一次而非每帧。该功能仍是实验性的，且按包控制，并且代码树中有一些路径明确未完成（`syncNextTransaction` 中的连续同步和 `getLastDequeueDuration` 都带有 TODO），因此它补充而非取代 13.6 节中的进程内 SkiaGL/SkiaVulkan 管道。

### 13.41.10 GPU、CPU、Perfetto 和 HAL 适配

将一帧拆分为两个进程对堆栈的每一层产生不同的影响。有三层获得了真正的新机制；一层被有意保持不动。

**Perfetto / 追踪。** OOPR 将单个进程内帧变为两个进程中的切片，并且代码已插桩，以便追踪可以将它们重新拼接在一起。在客户端，`OoprClient` 为每个资源事件发出命名的 atrace 切片——`registerBuffer bufferId=... imageId=...`、`registerBitmap ...`、`createLayerSurface bufferId=...` 和 `deregisterBuffer ...`（`OutOfProcessRendering.cpp`）——而记录本身是 `SkiaIpcPipeline::draw` 中的一个 `ATRACE_CALL()` 切片。在服务器端，重放包裹在 `SFTRACE_NAME("RenderCommandBuffer")`（`SkiaRenderEngine.cpp:1578`）中，每次注册则包裹在 `SFTRACE_CALL()` / `SFTRACE_FORMAT("Registering buffer %" PRIu64, ...)`（`RenderResourceCache.cpp`）中。跨进程关联键是帧号：`SkiaIpcPipeline::getFrameTimestamps` 发出一个携带 `frameNumber`、`presentTime` 和 `acquireFence` 的 `ATRACE_FORMAT_INSTANT`（由 `debug_gpu_present_times` 标志控制，第 433 行），因此 Perfetto 追踪可以在一根时间线上对齐应用的记录切片、SurfaceFlinger 的重放切片以及呈现/GPU-合成栅栏。对于离线工作，有 `dumpsys SurfaceFlinger --render-command-buffer`，它转储图层的记录缓冲区，以及独立的 `replay_render_buffer` 工具，它将捕获的缓冲区重放为 PNG，并使用 `--dump-ops` 通过 `RenderBufferDebugUtils`（`opTypeToString` / `opToString`）打印每个操作。

**捕获与回读工具。** OOPR 应用不持有自己的已渲染像素，因此进程内回读路径没有可读的内容：`SkiaIpcPipeline::getSurface()` 返回 `nullptr`，并且管道不保持 GPU 上下文，因此 OOPR 窗口的屏幕截图或每窗口像素回读来自 SurfaceFlinger 的合成结果，而不是来自应用的 RenderThread（GPU 管道使用的 `RenderProxy::copySurfaceInto` / 图片捕获路径假定存在应用端的 surface）。层级检查不受影响：Android Studio 的 Layout Inspector 和类似工具是 IDE 端的，仍然从应用接收实时的 `View` 树和 `RenderNode` 层级，应用像以前一样记录它们——只有*像素*移动了。平台自身的 OOPR 调试入口点是上述三个：`--render-command-buffer` dumpsys 钩子、`replay_render_buffer` 工具，以及按帧号键控的 Perfetto 切片。

**GPU。** 要点是每个应用的 GPU 上下文消失了：SurfaceFlinger 的单个 Skia RenderEngine 上下文完成所有绘制。共享像素资源作为由 `AHardwareBuffer` 支持的 `GraphicBuffer`（使用 `USAGE_HW_TEXTURE | USAGE_HW_RENDER` 分配）传递，并作为 Skia 后端纹理导入到 SurfaceFlinger 的 `GrDirectContext` 中——图层端为 `AutoBackendTextureRelease(context, buffer->toAHardwareBuffer())`，重放端为 `getOrCreateBackendTexture(...)` 然后 `makeImage` / `getOrCreateSurface`——因此它们通过句柄采样，永不重新上传。有一个后果值得指出：由于应用完全不发出 GPU 命令，其 `debug.hwui.renderer` 选择（skiagl 对比 skiavk，13.5 节）在 OOPR 下无关紧要；唯一重要的 GPU 后端是 SurfaceFlinger 的 RenderEngine 运行的那个。

**CPU。** 传输设计为保持生产者和消费者远离彼此的缓存线并远离内核。队列的两个计数器是 `alignas(cacheAlign) std::atomic<uint64_t>`，因此生产者的 `mHi` 和消费者的 `mLo` 永不伪共享，而 `MagicRingBuffer` 在虚拟内存中将其后备页面映射两次，因此即使环绕读取也是连续、无拷贝的跨度。发布一帧是单个释放存储（`mHi++`），而不是系统调用。在应用端，RenderThread 现在执行纯 CPU 序列化，无 GPU 驱动线程，无 GPU 停顿，这使得其每帧 CPU 成本更低且更可预测。

**HAL。** 没有新的供应商 HAL，这是有意为之。OOPR 利用现有堆栈：**gralloc** 分配共享 GraphicBuffer，而 **Composer / HWC HAL** 像以前一样合成并输出 SurfaceFlinger 的输出——OOPR 只改变*什么填充了图层*（重放的命令而非应用发布的缓冲区），而不是合成或显示契约。唯一真正的新接口 surface 是框架内部的 `ISurfaceComposer` / `Transaction` binder API（libgui C++，非稳定 AIDL）——`registerGraphicBuffers` / `unregisterGraphicBuffers`、`setRenderCommandBuffer` / `setRenderResourceToken` / `setRenderCommandBufferFrameId`，以及 `eRenderCommandBuffer*` 图层状态位——它是平台内部的一个 binder 接口，而不是供应商 HAL。结果是该功能完全落实在 framework + SurfaceFlinger + libgui 中，不需要 SoC 或供应商更改即可启用。

#### OOPR 增加了什么对比它利用了哪些现有部分

```mermaid
graph TB
    subgraph ADD["New OOPR machinery: framework + SurfaceFlinger + libgui (no vendor/HAL change)"]
        FW["HWUI client: SkiaIpcPipeline, OoprClient, IPCRecordingCanvas"]
        AIDL["ISurfaceComposer / Transaction binder API (libgui C++): registerGraphicBuffers,<br/>setRenderCommandBuffer, render-command frame-id state bits"]
        SFL["SurfaceFlinger: RenderResourceCache + RenderEngine replay"]
        CPU["CPU transport: cache-aligned lock-free SPSC queue<br/>+ double-mapped MagicRingBuffer (zero-copy)"]
        TR["Perfetto: ATRACE / SFTRACE slices joined by frameNumber + fences"]
    end
    subgraph RIDE["Existing layers it rides unchanged"]
        GPU["One Skia RenderEngine GPU context (Ganesh, GL or Vulkan)"]
        GR["gralloc HAL: shared GraphicBuffers (USAGE_HW_TEXTURE / HW_RENDER)"]
        HWC["Composer / HWC HAL: composites and scans out as usual"]
    end
    FW --> AIDL --> SFL
    FW --> CPU --> SFL
    SFL --> GPU --> HWC
    FW --> GR --> GPU
    SFL --> TR
    style GPU fill:#9C27B0,color:#fff
    style HWC fill:#607D8B,color:#fff
```

### 13.41.11 OOPR 在合成组合中：游戏引擎、TextureView、扁平化和遮挡

OOPR 记录来自 HWUI 的 *Skia 2D 画布操作*。一整类窗口从未经过 HWUI，设计有意不去影响它们。

**引擎渲染的游戏窗口。** 基于 Unity、Unreal 或 Godot 构建的游戏使用自己的 Vulkan 或 GLES 上下文直接渲染到 `Surface`——几乎总是 `SurfaceView`，它是与应用视图层次结构分离的*独立* `SurfaceControl`，或是来自 `GameActivity` / `NativeActivity` 的原生窗口。这些都未触及 HWUI 的 `RecordingCanvas`：引擎生成完成的 `GraphicBuffer`，并通过 BufferQueue/BLAST 像往常一样发布它们。因此 OOPR 根本不适用——没有东西可记录，因为任意 3D 帧（自定义着色器、深度、计算）无法用 `RenderBufferOpType` 2D 画布词汇（13.41.4）表达。按包的开关（`viewroot.ipc_rendering_packages`）以 HWUI `ViewRootImpl` 为键，而游戏的 GPU surface 不是它。因此，基于 `SurfaceView` 的游戏无论进程是否启用 OOPR，都作为正常的缓冲区支持图层进行合成。

**TextureView 边界。** 引擎内容*可能*流向 HWUI 的一个地方是 `TextureView`，它作为视图层次结构中的硬件纹理绘制，而不是作为同级 surface。这里 OOPR 有一个明确的限制：`SkiaIpcPipeline::createTextureLayer()` 返回 `nullptr`（并且 `setHardwareBuffer()` / `hasHardwareBuffer()` 是存根），因此 IPC 管道当前不支持托管 `TextureView` / `SurfaceTexture` 支持的图层。因此，通过 `TextureView` 组合引擎输出的应用今天不是 OOPR 的候选；`SurfaceView` 是干净共存的道路。

**混合场景：谁组合谁归约。** 常见的形状是一个游戏 `SurfaceView`（引擎 GPU 输出）之上有薄薄的 HWUI 覆盖层（菜单、HUD、由 View 绘制的系统栏）。启用 OOPR 时，只有覆盖层记录命令；游戏图层保持缓冲区支持。SurfaceFlinger 合成两者，而就在这里，其合成优化进行了组合和归约：

- **组合——Planner / Flattener。** CompositionEngine 的 *Planner* 和 *Flattener*（`frameworks/native/services/surfaceflinger/CompositionEngine/include/compositionengine/impl/planner/`）监视连续多帧保持静止的图层“序列”，并将它们*扁平化*为单个 **CachedSet**：一个 GPU 合成的缓冲区，然后硬件合成器扫描输出它，因此一个由不变图层组成的堆栈成本是一次合成而不是多次。一个 OOPR 图层像任何其他图层一样参与其中——一旦 RenderEngine 重放了它，结果只是一个 Flattener 可以折叠到 CachedSet 中的图层。
- **归约——遮挡和 HWC 卸载。** SurfaceFlinger 计算每个图层的可见区域并分配一种合成类型：硬件合成器可以处理的图层交给 **HWC (DEVICE)** 并且从不接触 GPU；只有其余的落入 **RenderEngine (CLIENT)**，并且完全被遮挡的图层被丢弃。OOPR 增加了一项额外的归约（13.41.7）：被遮挡的 OOPR 图层的命令缓冲区完全无需重放，因此被遮挡的 HWUI 窗口渲染成本为零。

OOPR 下的混合游戏 + HWUI 覆盖层场景：

```mermaid
graph TD
    subgraph GAME["Game window (Unity / Unreal / Godot)"]
        GE["Engine's own Vulkan/GLES context"] --> GB["Finished GraphicBuffer<br/>(SurfaceView, posted via BLAST)"]
    end
    subgraph UIW["HWUI overlay window (OOPR enabled)"]
        REC["SkiaIpcPipeline records HUD/overlay ops"] --> CB["RenderCommandBuffer"]
    end
    GB --> L1["SF layer: buffer-backed (not OOPR)"]
    CB --> L2["SF layer: OOPR (replayed by RenderEngine)"]
    L1 --> SF["SurfaceFlinger composition"]
    L2 --> SF
    SF --> COMBINE["Combine: Flattener folds static<br/>layers into a CachedSet"]
    SF --> REDUCE["Reduce: occlusion culling +<br/>HWC DEVICE offload"]
    COMBINE --> OUT["Scanout"]
    REDUCE --> OUT
    style GE fill:#E53935,color:#fff
    style OUT fill:#4CAF50,color:#fff
```

从性能角度看，这是理想的分工：游戏不支付 OOPR 代价——其繁重的 GPU 工作未被触及，而且本来也无法移入合成器——而轻量级的 View 覆盖层是唯一被记录的部分。OOPR 是一项仅针对 HWUI 的优化，它融入现有的合成管道；引擎渲染的 surface 保持自己的 GPU 路径，而 SurfaceFlinger 的扁平化和遮挡/HWC 机制为整个混合场景执行跨图层的组合和归约。

### 13.41.12 鲁棒性：丢帧和 GPU 隔离

将渲染跨进程边界移动并放到一个共享的 GPU 上下文上，引发了两种合理的担忧：当单个应用丢帧时会发生什么，以及什么阻止一个应用独占 GPU 以影响所有人。

**丢帧遏制。** 每个窗口拥有自己的四深度 `RenderCommandBuffer` 环形队列，并通过携带帧 id 的事务发布帧（13.41.8）。如果应用错过了一个 vsync，它只是不推进其帧 id；SurfaceFlinger 以*自己的* vsync 节奏运行，使用其最后提交的帧合成该图层——重放先前的命令缓冲区，或者，如果图层已变为静态，则使用 13.9.8 节中的扁平化 CachedSet——就像今天缓慢的缓冲区生成应用显示其先前的缓冲区一样。队列是无锁单生产者/单消费者环形队列，`consumerAcquire(frameNumber)` 永不阻塞：它推进到请求的帧或最新的可用帧，丢弃过期帧。因此，一个客户端的缓慢不能阻塞合成器或任何其他客户端，而一个运行超前的*快速*客户端也被限制——四槽环形队列限制了它在必须等待之前可以记录多超前，并且消费者跳到最新帧，因此不会积累积压。OOPR 保留了经典缓冲区模型的每客户端丢帧隔离，而不是将客户端耦合在一起。

一个缓慢的客户端不会阻塞其邻居：

```mermaid
graph TD
    A1["Client A: posts frame N+1<br/>(frame id advances)"] --> SF["SurfaceFlinger composites<br/>on its own vsync"]
    B1["Client B: misses the frame<br/>(frame id stays at M)"] --> SF
    SF --> RA["Layer A: replay frame N+1"]
    SF --> RB["Layer B: reuse last frame M<br/>(or its flattened CachedSet)"]
    RA --> OUT["Composited frame"]
    RB --> OUT
    style RB fill:#FF9800,color:#fff
    style OUT fill:#4CAF50,color:#fff
```

**避免 GPU 抢占。** 更尖锐的担忧是，由于每个 OOPR 客户端现在在 SurfaceFlinger 的*单一* GPU 上下文中重放（13.41.7），一个应用中繁重或病态的帧可能独占 GPU，并阻塞所有人的合成。有几个属性约束了这一点：

1. **记录的工作是有界的且为 2D。** 一个 `RenderCommandBuffer` 是一个固定大小的 `IpcArena`——`RENDER_COMMAND_BUFFER_DEFAULT_SIZE` 为 1 MiB——的*画布操作*，而非任意的 GPU 提交。没有计算，没有长的自定义着色器，并且有严格的每帧大小上限，因此最坏情况的重放成本比应用自己的 GPU 上下文可以提交的要受限得多。（这也是为什么引擎渲染的游戏被有意排除在 OOPR 之外的原因，13.41.11：任意的 3D 工作没有有界的记录形式。）
2. **SurfaceFlinger 控制提交；应用不能。** OOPR 应用从不接触 GPU——它发送一个配方。SurfaceFlinger 在合成时、以其控制和节奏、在其显示优先级的线程化 RenderEngine（13.41.1）上重放记录的列表。没有路径可以让客户端直接向共享上下文发出命令。
3. **工作在运行前被减少。** 被遮挡的图层不被重放（13.41.11），静态图层折叠为 CachedSet（13.9.8），并且 Flattener 的渲染调度在完成一个昂贵的缓存集渲染会导致超过帧的 `renderDeadline` 时*推迟*该渲染（它权衡 `now + cachedSetRenderDuration` 与截止时间，最多推迟 `maxDeferRenderAttempts` 次）。
4. **无首次使用编译停顿。** 管道预编译和预热（13.43.3）以及缓存管理策略（13.43.4）防止客户端首次使用管道时通过同步着色器或管道编译独占上下文。

要诚实面对限制：这些都不是硬 GPU *抢占*——一个有效但昂贵的 1 MiB 操作列表在 SurfaceFlinger 的上下文中仍然消耗实际的 GPU 时间。而物理 GPU 始终是一个单一的共享、串行化资源，在所有应用上下文加合成器之间时间切片；OOPR 合并了*上下文*（更少的切换，更少的驱动内存），而不改变硬件是共享的这一事实。该设计*限制并减少*了每客户端成本，而不是保证隔离，这是 OOPR 保持实验性和按包控制（13.41.4）的另一个原因。

### 13.41.13 每窗口帧率与帧率上限

OOPR 改变的是*帧在哪里*渲染，而不是*何时*调度，因此不同的窗口像今天一样继续以不同的帧率运行。两种机制使用 OOPR 已经使用的相同每窗口事务（13.41.8），因为 OOPR 窗口仍然是一个普通的 `SurfaceControl`：

- **帧率投票。** 应用的 `Surface.setFrameRate` / `ANativeWindow_setFrameRate` 变成窗口的 `SurfaceControl` 上的每图层帧率投票。SurfaceFlinger 的 `Scheduler` 和 `RefreshRateSelector` 聚合来自每个图层的投票，并选择一个显示刷新率；OOPR 图层的投票完全相同。
- **每帧 FrameTimeline。** `SkiaIpcPipeline::setFrameTimelineInfo()` 转发完整的 `FrameTimelineInfo`——`vsyncId`、`useForRefreshRateSelection`、抖动、动画时间——按帧号键控，并在匹配的帧处合并到事务中（13.41.8）。因此，每个记录的帧都归属于正确的 vsync 时间线，并为刷新率选择提供输入，就像正常渲染的窗口一样。

单个显示器每次以一个物理刷新率运行，但每图层投票加上帧率匹配使 60 Hz 的 UI、120 Hz 的游戏 surface 和 24 fps 的视频可以共存：面板以选定的高刷新率刷新，低帧率图层每 N 个 vsync 呈现一次，而 SurfaceFlinger 合成每个图层的最新提交帧。跨显示器（多显示器模式集，13.44），每个显示器有自己的帧率，而窗口的每 `SurfaceControl` 命令缓冲区跟随它所处的显示器。记录节奏本身仍然由应用的 `Choreographer`/vsync 驱动——应用在它*原本*要绘制时记录——因此帧率契约没有任何改变。

```mermaid
graph TD
    W1["UI window: votes 60 Hz"] --> SCH["SF Scheduler / RefreshRateSelector:<br/>aggregate per-layer votes +<br/>FrameTimelineInfo (useForRefreshRateSelection)"]
    W2["Game window: votes 120 Hz"] --> SCH
    W3["Video layer: votes 24 fps"] --> SCH
    SCH --> DR["Pick display refresh rate (e.g. 120 Hz)"]
    DR --> COMP["Composite each layer's latest committed frame;<br/>lower-rate layers present every Nth vsync"]
    style DR fill:#9C27B0,color:#fff
    style COMP fill:#4CAF50,color:#fff
```

**最高帧率。** 没有 OOPR 特定的上限。上限是显示器的最大刷新率（120 Hz / 144 Hz / LTPO 面板）和 SurfaceFlinger 的重放加合成吞吐量——限制任何图层的两个相同限制。如果有任何不同，OOPR 下*生产者*端扩展得更好：记录命令列表是无 GPU 的，且在应用的 RenderThread 上很廉价，因此它比受 GPU 限制的进程内渲染器更不可能成为瓶颈。每窗口环形队列可容纳四帧（最多四帧提前量，13.41.8），且帧号是单调的 `uint64`，因此两者都不施加实际的频率限制。简言之，高刷新率 OOPR 窗口受限于面板和合成器，而不是 IPC 路径。

---
## 13.42 Android 17: Display LUTs for HDR Tone Mapping

### 13.42.1 显示 LUT 是什么

图形管线中长期存在的一项开销是 HDR 到 SDR 的色调映射（tone mapping）：当 HDR 图层显示在无法达到内容峰值亮度的面板上时，颜色必须重新映射。Android 17 引入了一种 *显示 LUT*（display look-up table）路径，可以将这种重新映射表示为 1D 或 3D 表，每个缓冲区生成一次，并通过 RenderEngine 的 GPU 着色器或显示硬件（通过 HWC）应用。

HAL 合约位于 `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/` 目录下：

| AIDL 文件 | 用途 |
|-----------|------|
| `Luts.aidl` | 一个共享内存（`ParcelFileDescriptor`）中的 32 位浮点 LUT 数据块，附带 `offsets[]` 和每个 LUT 的 `LutProperties[]` |
| `LutProperties.aidl` | 每个 LUT 的元数据：维度和采样键 |
| `DisplayLuts.aidl` | 每个显示器的聚合信息；允许 HWC 将候选 LUT 回传给 SurfaceFlinger |

`LutProperties.aidl` 定义了描述一个 LUT 的两个枚举：

```aidl
// hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/LutProperties.aidl
@VintfStability enum Dimension { ONE_D = 1, THREE_D = 3 }
@VintfStability enum SamplingKey { RGB, MAX_RGB, CIE_Y }
```

1D LUT 会独立地对每个通道进行重新映射；3D LUT 是一个 RGB 立方体，通过三线性插值进行采样。`SamplingKey` 用于选择查找索引的推导方式：按通道的 `RGB`、通道最大值 `MAX_RGB` 或亮度 `CIE_Y`。

### 13.42.2 通过 SurfaceFlinger 的传递链路

图层将其 LUT 携带在 `LayerState` 中：

```cpp
// frameworks/native/libs/gui/include/gui/LayerState.h, line 535
std::shared_ptr<gui::DisplayLuts> luts;
```

`gui::DisplayLuts` C++ 类（`frameworks/native/libs/gui/include/gui/DisplayLuts.h`）包装了 LUT 文件描述符、偏移量以及一个 `Entry{dimension, size, samplingKey}` 记录向量，并通过 `getLutFileDescriptor()` 向外提供描述符。

SurfaceFlinger 的合成引擎在 `OutputLayerCompositionState`（`frameworks/native/services/surfaceflinger/CompositionEngine/include/compositionengine/impl/OutputLayerCompositionState.h`）中为每个输出图层跟踪最多三个 LUT 来源：应用提供的 `luts`、HWC 提供的 `appLuts` 以及根据缓冲区自适应全局色调映射（Adaptive Global Tone Map，AGTM）元数据计算出的 `generatedLuts`。生成过程发生在 `OutputLayer::createLutsFromAgtm()`（`frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp`，第 76 行），该函数解析 SMPTE 2094-50 AGTM 数据，从显示器的亮度和 SDR 白点推导出目标 HDR/SDR 比率，并将色调映射 LUT 烘焙到一个 ashmem 区域中。

### 13.42.3 在 RenderEngine 中应用 LUT

当合成任务交给 GPU 时，Skia RenderEngine 会通过 `frameworks/native/libs/renderengine/skia/filters/LutShader.cpp` 中实现的 Skia 运行时效果着色器来应用 LUT。该着色器会根据 LUT 维度和采样键进行分支处理，对 1D 表采用线性插值，对 3D 表采用三线性插值，并将 3D 立方体扁平化为 `index = z + N * (y + N * x)`。入口点是 `LutShader::lutShader()`，声明在 `frameworks/native/libs/renderengine/skia/filters/LutShader.h` 第 35 行；它会映射并 mmap LUT 文件描述符，并为每个 `LutProperties` 条目构建一个运行时着色器。`renderengine::LayerSettings`（`frameworks/native/libs/renderengine/include/renderengine/LayerSettings.h`）携带 `std::shared_ptr<gui::DisplayLuts> luts` 向下传入绘制调用。

```mermaid
graph TD
    A["HDR buffer<br/>(AGTM / SMPTE 2094-50)"] --> B["OutputLayer::createLutsFromAgtm()"]
    B --> C["gui::DisplayLuts<br/>(ashmem fd + LutProperties)"]
    C --> D{"Composition path"}
    D -->|"HWC (DEVICE)"| E["HWC applies LUT<br/>in display hardware"]
    D -->|"GPU (CLIENT)"| F["LutShader runtime effect"]
    F --> G["1D linear / 3D trilinear<br/>tone-mapped output"]

    style A fill:#4CAF50,color:#fff
    style C fill:#FF9800,color:#fff
    style F fill:#2196F3,color:#fff
```

将色调映射推入 LUT 意味着昂贵的逐像素传递函数数学运算只需在构建表时运行一次，之后 GPU 着色器和显示控制器都能以较低成本应用它——而原生支持 LUT 的显示器甚至可以完全跳过该图层的 GPU 合成。
## 13.43 Android 17：SurfaceFlinger 渲染引擎（RenderEngine）中的 Graphite

### 13.43.1 Graphite 后端

Skia 的 Graphite 后端——专为显式现代 API 和多线程录制（recording）而设计——在 Android 17 中已进入正式 AOSP 代码，具体位于 SurfaceFlinger 的 RenderEngine 内部。其实现为 `GraphiteVkRenderEngine`
（`frameworks/native/libs/renderengine/skia/GraphiteVkRenderEngine.cpp`），这是一个纯 Vulkan 的引擎，返回 `SkiaBackend::Graphite`：

```cpp
// frameworks/native/libs/renderengine/skia/GraphiteVkRenderEngine.h, line 51
SkiaBackend backend() const override { return SkiaBackend::Graphite; }
```

`RenderEngine::create()` 在请求的后端为 Graphite 时分发到该实现，否则分发到 Ganesh 引擎：

```cpp
// frameworks/native/libs/renderengine/RenderEngine.cpp, line 43
if (args.skiaBackend == SkiaBackend::Graphite) {
    // ...
    return android::renderengine::skia::GraphiteVkRenderEngine::create(args);
}
// ... else GaneshVkRenderEngine::create(args) or the GL engine
```

支撑代码位于 `frameworks/native/libs/renderengine/skia/compat/` 下（例如 `GraphiteBackendTexture`、`GraphiteGpuContext`、`GraphitePipelineManager`），它们将 Graphite 的资源和管线模型适配到 Ganesh 所使用的同一个 `SkiaRenderEngine` 接口。

`GraphiteVkRenderEngine` *仅支持 Vulkan*，这正是其长远发展轨迹的关键所在：代码树中将 `vulkan_renderengine` 标志描述为“在切换到 Graphite 之前使用 RenderEngine 的 Vulkan 后端”，因此路径为 GL（`SkiaGLRenderEngine`）→ 基于 Vulkan 的 Ganesh（`GaneshVkRenderEngine`）→ Graphite，并且没有 Graphite 的 GL 后端。因此，启用 Graphite 也意味着在设备上淘汰了 GL 合成路径。这是 Android 17 平台级向 Vulkan 迁移中合成器（compositor）一侧的举措：此版本还在每个基础映像中搭载了 ANGLE（在 Vulkan 上运行 GLES 的驱动）驱动，并允许产品将 ANGLE 设为默认的 GLES 实现（13.4），这样应用端 GLES 和合成器的 RenderEngine 都可以在 Vulkan 上运行，将厂商 GL 驱动排除在热路径之外。

### 13.43.2 推出标志

Graphite 由 `frameworks/native/services/surfaceflinger/` 下的若干标志控制：

| 标志 | 含义 |
|------|---------|
| `graphite_renderengine` | 编译并启用 Graphite Vulkan 后端（固定只读） |
| `force_compile_graphite_renderengine` | 编译 Graphite，但除非同时设置了 `graphite_renderengine`，否则不启用 |
| `graphite_renderengine_preview_rollout` | 可读/写标志，当系统属性 `debug.renderengine.graphite_preview_optin` 已设置时启用 Graphite |
| `graphite_renderengine_preview2_rollout` | 第二波推出使用的可读/写标志 |
| `graphite_renderengine_desktop_rollout` | 桌面设备推出使用的可读/写标志 |

SurfaceFlinger 在 `shouldUseGraphiteIfSupported()` 中组合这些标志：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp, line 877
bool shouldUseGraphiteIfSupported() {
    return FlagManager::getInstance().graphite_renderengine() ||
            (FlagManager::getInstance().graphite_renderengine_preview_rollout() &&
             base::GetBoolProperty(PROPERTY_DEBUG_RENDERENGINE_GRAPHITE_PREVIEW_OPTIN, false)) ||
            // preview2 and desktop rollout checks ...
            (FlagManager::getInstance().graphite_renderengine_desktop_rollout() &&
             base::GetBoolProperty(PROPERTY_DEBUG_RENDERENGINE_GRAPHITE_DESKTOP_OPTIN, false));
}
```

然后，`chooseRenderEngineType()` 仅在 `shouldUseGraphiteIfSupported()` 为 true *且* 设备支持 Vulkan（`RenderEngine::canSupport(GraphicsApi::Vk)`）时将 `SkiaBackend::Graphite`；否则回退到 Ganesh。

```mermaid
graph TD
    A["chooseRenderEngineType()"] --> B{"debug.renderengine.backend<br/>set?"}
    B -->|"skiagl / skiavk / *threaded"| C["Honor explicit backend<br/>(Ganesh)"]
    B -->|"unset"| D{"shouldUseGraphiteIfSupported()<br/>and canSupport(Vk)?"}
    D -->|"Yes"| E["SkiaBackend::Graphite<br/>GraphiteVkRenderEngine"]
    D -->|"No"| F["SkiaBackend::Ganesh<br/>GaneshVk or GL engine"]

    style E fill:#4CAF50,color:#fff
    style F fill:#FF9800,color:#fff
```

注意适用范围：这仅涉及 RenderEngine（系统合成器）。HWUI 的每个应用端的 `RenderPipelineType` 枚举（第 13.1.4 节）在 Android 17 中仍然没有 Graphite 变体，因此应用渲染继续使用 Ganesh。

### 13.43.3 管线预编译与预热

Ganesh 将*已编译着色器（compiled shaders）*缓存到持久化 Blob 缓存（第 13.19 节的持久着色器缓存）。Graphite 则是编译整个*管线（pipelines）*（管线状态对象），在首次使用时进行冷编译（cold pipeline compiled）是产生延迟（jank）的来源之一。Android 17 通过两个部分来解决此问题。
`GraphitePipelineManager::PrecompilePipelines()`
（`frameworks/native/libs/renderengine/skia/compat/GraphitePipelineManager.cpp`）预编译一组精选的管线集合——该列表在上游 Skia 中维护，便于迭代和测试——通过 Graphite 的 `PrecompileContext`。新增的 `PipelineCallbackHandler`
（`skia/compat/PipelineCallbackHandler.h`，Android 17 新增）是围绕它的配套工具：Skia 在每个管线缓存事件上调用其回调（当管线被编译并添加时触发 `PipelineCacheOp::kAddingPipeline`，当重用预编译管线时触发 `kPipelineFound`，并带有一个 `fromPrecompile` 标志），并以 `beginWarmup()` / `endWarmup()` 包裹，可选地存储 Base64 序列化的缓存键（新的 `skia/compat/Base64.{h,cpp}`）。其 `report()` 方法为 dumpsys 提供数据，因此预编译覆盖率——即预热避免了多少运行时编译——是可衡量的。

### 13.43.4 缓存管理策略

一个更微妙但切实的性能修复是 `SkiaRenderEngine.h` 中新增的 `CacheManagementPolicy` 枚举。SurfaceFlinger 现在要比以往更频繁地在其*受保护（protected）*和*非受保护（unprotected）* GPU 上下文之间切换——有时甚至在帧之间——而之前的行为在每次上下文切换时清除可清除资源（`kUponContextSwitch`，它会调用 `purgeUnlockedScratchResources()`），这丢弃了即将被重用的资源，迫使进行代价高昂的重新创建。Android 17 允许每个上下文选择一种策略：
`kClearStaleResourcesPostRender` 仅在渲染后清除在一段时间内未使用的资源（`purgeResourcesNotUsedIn`），而 `kOnlyWhenOverBudget` 则完全交由 Skia 自身的预算管理（无需 RenderEngine 执行任何操作）。`GraphiteVkRenderEngine` 本身是第一个脱离默认 `kUponContextSwitch` 的后端，对其受保护和非受保护上下文均采用 `kClearStaleResourcesPostRender`。源代码中的一个 `TODO`（b/471228757）跟踪了将所有后端统一到单一策略的工作。

### 13.43.5 HDR 色调映射与模糊

另外两个较小的 Skia 相关更新使此版本更加完善。图层绘制（layer paint）获得了可选的 `skhdr::AdaptiveGlobalToneMap`（AGTM）和 `ColorSpaceOptions`（`SkiaRenderEngine.h`），这是 Skia 的自适应全局色调映射（adaptive global tone-mapping）路径，对第 13.42 节中基于显示查找表（LUT）的 HDR 工作形成了补充。此外，背景模糊（background-blur）管线（`skia/filters/` 下的 Kawase 双滤波器、高斯滤波器和 `RuntimeEffectManager`）也进行了改进，由新增的标志 `small_blur_region_improvements`（Android 17 新增）和 `restore_blur_step` 控制，针对小模糊区域和模糊输入绘制顺序，提升了模糊质量并降低了成本。
## 13.44 Android 17：多显示器模式切换（Multi-Display Modeset）

### 13.44.1 模式切换状态机（The Modeset State Machine）

随着 Android 从手机扩展到连接显示器和桌面显示器，切换显示模式（分辨率和刷新率）必须同时协调多个显示器，并且必须避免那种简单的“下一帧设置”方法所带来的数据竞争。Android 17 在
`frameworks/native/services/surfaceflinger/Display/DisplayModeController.h`（第 46 行）中围绕一个显式状态机重新设计了这个流程。

每个物理显示器的模式请求流经三种状态——*期望（desired）*、*待处理（pending）* 和 *活动（active）*：

```cpp
// frameworks/native/services/surfaceflinger/Display/DisplayModeController.h
enum class DesiredModeAction {
    None,
    InitiateDisplayModeSwitch,
    MergeDisplayModeSwitch,
    InitiateRenderRateSwitch,
};
enum class ModeChangeResult { Changed, Rejected, Aborted };
```

`setDesiredMode()`（第 82 行）记录请求；一帧内的多个请求会合并为一个期望请求。在下一帧，期望请求被传递给 HWC，变为 *待处理*（由 `pendingModeOpt` 和 `isModeSetPending()` 跟踪）；只有当 HWC 发出确认模式设置完成的呈现栅栏（present fence）信号时，才会变为 *活动*。`initiateModeChange()`（第 112 行）有单显示器和多显示器重载，最终调用 HWC：

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp, line 767
status_t HWComposer::setActiveModeWithConstraints(
        PhysicalDisplayId displayId, hal::HWConfigId hwcModeId,
        const hal::VsyncPeriodChangeConstraints& constraints,
        hal::VsyncPeriodChangeTimeline* outTimeline) {
    auto error = mDisplayData[displayId].hwcDisplay
            ->setActiveConfigWithConstraints(hwcModeId, constraints, outTimeline);
    // ...
}
```

### 13.44.2 守卫标志（The Guard Flags）

`frameworks/native/services/surfaceflinger/surfaceflinger_flags_new.aconfig` 中的四个 aconfig 标志控制着新的机制（全部位于 `core_graphics` 命名空间）：

| 标志（Flag） | 描述 |
|-------------|------|
| `display_command_modeset` | 守卫基于显示命令的新模式切换的使用 |
| `modeset_state_machine` | 防止导致模式切换失败和死锁的数据竞争（问题修复） |
| `modeset_multi_display` | 允许同时为多个显示器设置模式 |
| `synced_resolution_switch` | 将分辨率模式切换与帧缓冲区大小调整同步 |

`modeset_state_machine` 在 `SurfaceFlinger.cpp` 的提交和模式切换路径的许多位置被检查；启用后，它会通过 `DisplayModeController` 的待处理/最终确认逻辑（pending/finalize logic）进行模式更改，而不是使用旧代码路径。

### 13.44.3 通过 DisplayCommand 实现原子模式设置（Atomic Modeset via DisplayCommand）

新路径还可以将模式设置批处理到与帧的其余部分相同的原子 HWC 命令流中。composer3 的 `DisplayCommand.aidl` 增加了一个 `ActiveConfigCommand` 字段，`ActiveConfigCommand.aidl` 携带目标配置以及无缝要求：

```aidl
// hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/ActiveConfigCommand.aidl
parcelable ActiveConfigCommand {
    int configId;            // config to make active
    boolean seamlessRequired; // fail if a seamless transition is impossible
}
```

如果设置了 `seamlessRequired` 且无法实现无缝过渡，则该命令会失败；如果不是无缝的，即使没有附带的呈现或验证命令，也必须更新显示模式。将模式设置批处理到显示命令中，可以让多个显示器同步更改模式。

```mermaid
graph TD
    A["DisplayManager policy"] --> B["DMC::setDesiredMode()<br/>(desired)"]
    B --> C["commit: takeDesiredMode<br/>if resolution matches"]
    C --> D["DMC::initiateModeChange()<br/>(pending)"]
    D --> E["HWC setActiveModeWithConstraints<br/>or ActiveConfigCommand"]
    E --> F["Present fence signals"]
    F --> G["DMC::finalizeModeChange()<br/>(active)"]

    style B fill:#4CAF50,color:#fff
    style D fill:#FF9800,color:#fff
    style G fill:#2196F3,color:#fff
```

---
## 13.45 RenderScript（已弃用）

RenderScript 曾是 AOSP 的数据并行计算与图像处理框架：一种源自 C99 的内核语言，平台将其即时编译（JIT-compile）并调度到 CPU 各核心（部分设备还会调度到 GPU）上，用以实现图像滤镜和模糊等任务。其运行时和 HAL 位于 `frameworks/rs/`（`libRS_internal` 引擎、`libRSDriver` 参考驱动、`cpu_ref/` 中的多核 CPU 后端，以及 `driver/` 中的 GPU/驱动胶水代码），而基于 LLVM 的离线编译器链则位于 `frameworks/compile/{slang,libbcc,mclinker}`。RenderScript 已被弃用，且源码树内没有后继运行时。`frameworks/rs/rsApiStubs.h` 中的每个公开入口点都带有 `__DEPRECATED_IN(31, "RenderScript is deprecated. See ...")` 注解，对应的 SDK `android.renderscript` 类自 API 级别 31（Android 12）起已被标记为 `@Deprecated`。开发者应使用平台替代方案：Vulkan 计算用于通用 GPU 工作，`RenderEffect` 用于模糊和视觉效果，基于 SkSL 的 GPU 着色器（AGSL/RuntimeShader）用于自定义图像效果。运行时和编译器链仅为了旧版应用兼容性而保留在源码树中；上文中描述的现代流水线不依赖它们。

---
## 13.46 动手尝试：追踪一帧

### 13.46.1 使用 Perfetto 追踪帧渲染

Perfetto（系统级追踪工具，system-wide tracing tool）是观察图形流水线实际运行的主要方式。代码中散布的 ATRACE 调用（`ATRACE_CALL()`、`ATRACE_NAME()`、`ATRACE_FORMAT()`）会生成 Perfetto 可捕获的追踪事件。

**第 1 步：使用 GPU 和图形类别捕获追踪。**

```bash
# On a rooted device or emulator:
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/trace.perfetto-trace \
<<EOF
buffers: {
    size_kb: 63488
    fill_policy: RING_BUFFER
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "ftrace/print"
            atrace_categories: "gfx"
            atrace_categories: "view"
            atrace_categories: "hwui"
            atrace_categories: "input"
            atrace_apps: "com.example.myapp"
        }
    }
}
duration_ms: 10000
EOF
```

**第 2 步：在 10 秒捕获窗口内与应用交互。**

**第 3 步：拉取并分析追踪结果。**

```bash
adb pull /data/misc/perfetto-traces/trace.perfetto-trace .
# Open at https://ui.perfetto.dev
```

### 13.46.2 在追踪中查看什么

在 Perfetto UI 中，你会看到这些关键轨道：

```mermaid
graph LR
    subgraph "Perfetto Trace Tracks"
        A["UI Thread<br/>- Choreographer#doFrame<br/>- performTraversals<br/>- draw"]
        B["RenderThread<br/>- DrawFrames<br/>- syncFrameState<br/>- flush commands"]
        C["GPU Completion<br/>- Actual GPU work time"]
        D["SurfaceFlinger<br/>- onMessageInvalidate<br/>- composite"]
        E["HWC<br/>- present"]
    end

    A --> B
    B --> C
    C --> D
    D --> E
```

### 13.46.3 关键追踪事件

| 追踪事件 | 源文件 | 含义 |
|-------------|------------|---------|
| `Choreographer#doFrame` | `Choreographer.java` | VSYNC 触发的帧开始 |
| `Record View#draw()` | `ViewRootImpl.java` | Canvas 记录阶段 |
| `DrawFrames <vsyncId>` | `DrawFrameTask.cpp:91` | RenderThread 帧开始 |
| `syncFrameState` | `DrawFrameTask.cpp:170` | 属性/DL 同步 |
| `flush commands` | `SkiaOpenGLPipeline.cpp:181` | GPU 命令提交 |
| `eglSwapBuffers` | `eglApi.cpp:260` | 缓冲区展示 |
| `dequeueBuffer` | `BufferQueueProducer.cpp` | 缓冲区获取 |
| `queueBuffer` | `BufferQueueProducer.cpp` | 缓冲区完成 |

### 13.46.4 使用 `dumpsys gfxinfo` 测量帧时序

```bash
# Enable frame stats collection
adb shell setprop debug.hwui.profile true

# Run your app, then:
adb shell dumpsys gfxinfo com.example.myapp

# Output includes per-frame timing:
# Draw    Prepare Process  Execute
# 1.20    0.82    5.43     3.21
# 0.98    0.73    4.87     2.95
```

这四列分别对应：

- **Draw**：UI 线程记录时间
- **Prepare**：同步时间（纹理上传等）
- **Process**：RenderThread GPU 命令记录
- **Execute**：GPU 执行与交换时间

### 13.46.5 GPU 内存调试

```bash
# Dump HWUI memory usage
adb shell dumpsys gfxinfo com.example.myapp meminfo

# Output shows:
# Pipeline=Skia (Vulkan)
# Memory policy:
#   Max surface area: 2764800
#   Max resource usage: 22.12MB (x8)
#   Background retention: 50%
# CPU Caches:
#   Bitmaps: 2.45 MB
#   Glyph Cache: 1.23 MB
# GPU Caches:
#   Textures: 15.67 MB
#   Buffers: 3.21 MB
```

### 13.46.6 Vulkan 验证层

启用 Vulkan 验证以便调试：

```bash
# Enable validation layers
adb shell setprop debug.vulkan.layers VK_LAYER_KHRONOS_validation

# Or per-app via developer settings:
# Settings > Developer options > Graphics driver preferences
# Select the target app and enable "Vulkan validation"
```

### 13.46.7 GPU 渲染性能分析条

设备端的 GPU 渲染分析器以彩色条的形式可视化帧时序：

```bash
# Enable via developer options or:
adb shell setprop debug.hwui.profile visual_bars
```

这些条分别表示：

- **蓝色**：Draw（UI 线程）
- **紫色**：Prepare
- **红色**：Process（RenderThread）
- **橙色**：Execute（GPU + 交换）
- **绿色线**：16ms 时间预算阈值

### 13.46.8 ANGLE 调试

强制指定应用使用 ANGLE：

```bash
# Enable ANGLE for a specific package
adb shell settings put global angle_gl_driver_selection_pkgs \
    com.example.myapp
adb shell settings put global angle_gl_driver_selection_values \
    angle
```

### 13.46.9 检查渲染流水线

```bash
# Check which pipeline is active
adb shell getprop debug.hwui.renderer
# Returns: "skiavk" or "skiagl"

# Force a specific pipeline (requires reboot)
adb shell setprop debug.hwui.renderer skiavk
adb shell stop
adb shell start
```

### 13.46.10 构建与测试图形修改

修改 HWUI 时：

```bash
# Build HWUI
cd frameworks/base/libs/hwui
mm -j$(nproc)

# Run HWUI unit tests
adb sync
adb shell /data/nativetest64/hwui_unit_tests/hwui_unit_tests

# Run rendering tests
adb shell am instrument -w \
    android.uirendering.cts/androidx.test.runner.AndroidJUnitRunner
```

修改 Vulkan 加载器时：

```bash
# Build the Vulkan loader
cd frameworks/native/vulkan
mm -j$(nproc)

# Run loader tests
adb sync
adb shell /data/nativetest64/libvulkan_test/libvulkan_test
```

### 13.46.11 用于调试的 SKP 捕获

HWUI 支持捕获 Skia Picture（SKP）文件，这些文件记录了所有绘制命令，用于离线分析：

```bash
# Enable SKP capture
adb shell setprop debug.hwui.capture_skp_enabled true

# Capture frames from a specific app
adb shell setprop debug.hwui.capture_skp_filename \
    /data/local/tmp/frame.skp

# Trigger capture (the next frame will be captured)
adb shell kill -10 $(pidof com.example.myapp)

# Pull the captured file
adb pull /data/local/tmp/frame.skp

# Analyze with Skia's viewer tool or https://debugger.skia.org
```

SKP 文件包含：

- 每个 `SkCanvas` 绘制调用的完整参数
- 所有引用的 `SkImage` 数据（位图）
- 每个操作的 `SkPaint` 状态
- 变换与裁剪状态变化

这对于调试渲染问题非常宝贵，因为你可以在 Skia 调试工具中精确回放绘制调用序列。

### 13.46.12 过度绘制调试

HWUI 可以可视化过度绘制（每帧中多次绘制的区域）：

```bash
# Enable overdraw visualization
adb shell setprop debug.hwui.overdraw show

# Color coding:
# No color    = drawn once (ideal)
# Blue        = drawn twice
# Green       = drawn three times
# Pink        = drawn four times
# Red         = drawn five or more times (problematic)
```

```mermaid
graph TD
    A["No Overdraw<br/>(1x draw)"] -->|"Normal"| B["Optimal Performance"]
    C["2x Overdraw<br/>(Blue)"] -->|"Common"| D["Usually Acceptable"]
    E["3x Overdraw<br/>(Green)"] -->|"Watch"| F["Consider Optimization"]
    G["4x+ Overdraw<br/>(Red)"] -->|"Issue"| H["Needs Optimization"]

    style A fill:#FFFFFF,color:#000
    style C fill:#6495ED,color:#fff
    style E fill:#4CAF50,color:#fff
    style G fill:#F44336,color:#fff
```

### 13.46.13 GPU 完成时间线

如需详细的 GPU 时序分析：

```bash
# Enable GPU completion fence timestamps
adb shell setprop debug.hwui.profile true

# The timing data includes:
# - handlePlayback: Time to issue GPU commands
# - sync: Time for frame state sync
# - draw: Time for GPU command recording
# - dequeueBuffer: Time to acquire a buffer
# - queueBuffer: Time to submit a buffer
```

### 13.46.14 检查 BufferQueue 状态

```bash
# Dump BufferQueue state for all surfaces
adb shell dumpsys SurfaceFlinger --list

# Dump detailed layer info
adb shell dumpsys SurfaceFlinger

# This shows:
# - Layer name and bounds
# - Buffer size and format
# - Composition type (DEVICE/CLIENT)
# - Visible region
# - Damage region
# - Buffer queue state (slots, pending buffers)
```

### 13.46.15 硬件合成器（Hardware Composer）调试

```bash
# Dump HWC state
adb shell dumpsys SurfaceFlinger --hwc

# Shows for each display:
# - Active config (resolution, refresh rate)
# - Layer composition decisions
# - Hardware overlay usage
# - GPU fallback reasons
```

### 13.46.16 追踪 GPU 内存

```bash
# Trace GPU memory allocations
adb shell setprop debug.hwui.trace_gpu_resources true

# Or use Perfetto with GPU memory counters:
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/gpu_mem.perfetto-trace \
<<EOF
buffers: {
    size_kb: 32768
}
data_sources: {
    config {
        name: "android.gpu.memory"
    }
}
duration_ms: 5000
EOF
```

### 13.46.17 强制特定渲染行为

```bash
# Force all rendering through GPU composition (no HWC overlays)
adb shell service call SurfaceFlinger 1008 i32 1

# Disable GPU composition (force HWC overlays only)
adb shell service call SurfaceFlinger 1008 i32 0

# Show surface update flashes
adb shell service call SurfaceFlinger 1002

# These are useful for diagnosing composition-related issues
```

### 13.46.18 使用 RenderDoc 进行交互式 GPU 调试

对于高级 GPU 调试，可以在 Android 上使用 RenderDoc：

```bash
# Install RenderDoc server on device
adb install renderdoc-server.apk

# Connect from desktop RenderDoc application
# Capture individual frames
# Inspect:
#   - All GPU draw calls
#   - Shader source code
#   - Texture/buffer contents
#   - Pipeline state at each draw
#   - GPU timing per draw call
```

### 13.46.19 监控丢帧

```bash
# Watch for jank in real-time
adb shell dumpsys gfxinfo com.example.myapp framestats

# Output includes per-frame columns:
# FLAGS|INTENDED_VSYNC|VSYNC|OLDEST_INPUT_EVENT|
# NEWEST_INPUT_EVENT|HANDLE_INPUT_START|
# ANIMATION_START|PERFORM_TRAVERSALS_START|
# DRAW_START|SYNC_QUEUED|SYNC_START|
# ISSUE_DRAW_COMMANDS_START|SWAP_BUFFERS|
# FRAME_COMPLETED|DEADLINE|GPU_COMPLETED
```

每一列是纳秒级的时间戳。连续列之间的差值精确揭示了每个帧阶段所花费的时间。
## 总结

本章追踪了 Android 图形管线从应用代码到显示硬件的全过程，并详细检查了每一层：

| 层/模块 | 关键文件 | 代码行数 |
|---------|----------|----------|
| EGL/GLES 加载器 (EGL/GLES Loader) | `eglApi.cpp`, `egl.cpp`, `Loader.cpp` | ~2,500 |
| 多文件 Blob 缓存 (MultifileBlobCache) | `MultifileBlobCache.cpp/.h` | ~1,300 |
| Vulkan 加载器 (Vulkan Loader) | `api.cpp`, `driver.cpp`, `swapchain.cpp` | ~5,400 |
| HWUI 核心 (HWUI Core) | `RenderNode.h`, `RenderProperties.h`, `Canvas.h` | ~1,400 |
| HWUI 显示列表 (HWUI Display List) | `DisplayList.h`, `CanvasOpTypes.h` | ~400 |
| 渲染线程 (RenderThread) | `RenderThread.cpp`, `DrawFrameTask.cpp` | ~710 |
| EGL 管理器 (EglManager) | `EglManager.cpp` | ~789 |
| Vulkan 管理器 (VulkanManager) | `VulkanManager.cpp` | ~1,200 |
| 缓存管理器 (CacheManager) | `CacheManager.cpp` | ~364 |
| SkiaGL 管线 (SkiaGL Pipeline) | `SkiaOpenGLPipeline.cpp` | ~306 |
| SkiaVulkan 管线 (SkiaVulkan Pipeline) | `SkiaVulkanPipeline.cpp` | ~227 |
| Skia（外部）(Skia (external)) | `src/gpu/ganesh/`, `include/core/` | ~500,000+ |

该架构反映了数十年的演进历程：

1. **Android 1.0-2.x**：仅支持软件渲染
2. **Android 3.0**：引入硬件加速渲染（Hardware-accelerated rendering, HWUI v1）
3. **Android 4.0**：GPU 渲染成为所有应用的默认方式
4. **Android 5.0**：增加了渲染线程（RenderThread）用于异步 GPU 工作
5. **Android 7.0**：Vulkan 1.0 支持
6. **Android 9.0**：基于 Skia 的管线（取代了传统的 OpenGL 显示列表渲染器）
7. **Android 10.0**：集成 ANGLE 以实现基于 Vulkan 的 GL（GL-on-Vulkan）
8. **Android 12.0**：在受支持的设备上将 Vulkan 作为默认渲染管线
9. **Android 13.0+**：Skia Graphite 后端开始开发
10. **Android 17**：Graphite 在 SurfaceFlinger 的 RenderEngine 中达到生产就绪状态
    (`GraphiteVkRenderEngine`)；显示 LUT 将 HDR 色调映射卸载到每层的 Skia
    着色器；一个模式设置状态机（modeset state machine）协调多个显示屏的模式切换；
    并且一个线程化的 RenderEngine 将虚拟显示屏的 GPU 合成从主线程中卸载

贯穿始终的关键设计原则是**关注点分离，并尽可能减少跨线程同步**。UI 线程记录，渲染线程绘制，SurfaceFlinger 合成，HWC 呈现 —— 每个环节都有明确定义的交接点，并且依赖基于栅栏（fence）的同步而非锁。