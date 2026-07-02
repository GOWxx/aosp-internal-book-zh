# 第十二章：原生服务（Native Services）

Android 的系统功能并非由单一的整体进程提供。虽然 `system_server` 承载了基于 Java 的系统服务（ActivityManagerService、WindowManagerService、PackageManagerService 以及其他数十个服务），但平台关键功能的相当一部分运行在用 C++ 编写的**独立原生进程**中。这些原生服务处理从屏幕像素合成、触摸事件路由，到在磁盘上安装 APK 等所有事务。

本章探讨这些原生服务的架构和实现，考察它们如何向 `servicemanager` 注册，如何通过 Binder 进行通信，以及如何与硬件（通过硬件抽象层（HAL））和框架的其他部分进行交互。我们将逐行分析实际的 Android 开源项目（AOSP）源代码，跟踪完整管道中的数据流，并理解塑造每个服务的设计决策。
## 12.1 原生服务（Native Service）架构

### 12.1.1 什么是原生服务

**原生服务** 是一个 C++ 进程，它具有以下特征：

1. 作为独立进程启动（由 `init` 从 `.rc` 文件启动）。
2. 向 `servicemanager` 注册一个或多个 Binder 接口。
3. 进入 Binder 线程池或事件循环以处理请求。
4. 在系统整个生命周期内运行（如果崩溃，由 `init` 重启）。

与所有驻留在 `system_server` JVM 中的 Java 系统服务不同，原生服务运行在自己的地址空间中。这提供了进程隔离——SurfaceFlinger 的崩溃不会导致 AudioFlinger 崩溃——并且允许每个服务以所需的最小 Linux 能力（capabilities）和 SELinux 权限集运行。

### 12.1.2 servicemanager 注册中心模式

在 Android 的服务发现机制的中心是 `servicemanager`，它是最早、也是最基础的原生服务。所有其他服务——无论是原生的还是 Java 的——都在这里注册，所有客户端也通过它查找服务。

```mermaid
sequenceDiagram
    participant Init as init
    participant SM as servicemanager
    participant SF as SurfaceFlinger
    participant App as Application

    Init->>SM: Start (PID 1 forks)
    SM->>SM: becomeContextManager()
    SM->>SM: Looper::pollAll(-1)

    Init->>SF: Start SurfaceFlinger
    SF->>SM: addService("SurfaceFlinger", binder)
    SM->>SM: Store in mNameToService map

    App->>SM: getService("SurfaceFlinger")
    SM->>SM: SELinux access check
    SM-->>App: Return IBinder handle
    App->>SF: Direct Binder transactions
```

该架构保证：

- **注册经过认证**：`servicemanager` 在允许 `addService()` 或 `getService()` 调用之前会验证 SELinux 标签。
- **发现集中化**：所有服务均可通过一个众所周知的 Binder 上下文找到。
- **死亡通知传播**：当服务死亡时，`servicemanager` 会通知所有已注册的回调。

### 12.1.3 标准服务生命周期

每个原生服务都遵循一个通用模式。我们以 GPU 服务作为一个具体的最小示例来检验它。入口点位于：

> `frameworks/native/services/gpuservice/main_gpuservice.cpp`

```cpp
int main(int /* argc */, char** /* argv */) {
    signal(SIGPIPE, SIG_IGN);

    // publish GpuService
    sp<GpuService> gpuservice = new GpuService();
    sp<IServiceManager> sm(defaultServiceManager());
    sm->addService(String16(GpuService::SERVICE_NAME), gpuservice, false);

    // limit the number of binder threads to 4.
    ProcessState::self()->setThreadPoolMaxThreadCount(4);

    // start the thread pool
    sp<ProcessState> ps(ProcessState::self());
    ps->startThreadPool();
    ps->giveThreadPoolName();
    IPCThreadState::self()->joinThreadPool();

    return 0;
}
```

该模式包含五个步骤：

| 步骤 | 代码 | 目的 |
|------|------|---------|
| 1 | `signal(SIGPIPE, SIG_IGN)` | 防止因管道破裂导致的崩溃 |
| 2 | `new GpuService()` | 构造服务对象 |
| 3 | `sm->addService(...)` | 向 servicemanager 注册 |
| 4 | `setThreadPoolMaxThreadCount(N)` | 配置 Binder 线程池大小 |
| 5 | `joinThreadPool()` | 阻塞主线程以处理 Binder 调用 |

某些服务使用了稍有不同的模式。`SensorService` 使用 `BinderService<T>` 模板，该模板将步骤 2-5 封装为一次调用：

> `frameworks/native/services/sensorservice/main_sensorservice.cpp`

```cpp
int main(int /*argc*/, char** /*argv*/) {
    signal(SIGPIPE, SIG_IGN);
    SensorService::publishAndJoinThreadPool();
    return 0;
}
```

`BinderService<T>::publishAndJoinThreadPool()` 模板调用 `T::getServiceName()` 来确定注册名称，构造服务，调用 `addService()`，并进入线程池。

### 12.1.4 进程隔离与 init.rc 配置

每个原生服务都在一个 `.rc` 文件中定义，该文件由 `init` 在启动时解析。典型定义如下：

```
service surfaceflinger /system/bin/surfaceflinger
    class core animation
    user system
    group graphics drmrpc readproc
    capabilities SYS_NICE
    onrestart restart --only-if-running zygote
    task_profiles HighPerformance
```

关键属性：

- **`class`**：决定服务在启动过程中何时启动（例如，`core`、`main`、`late_start`）。
- **`user`/`group`**：用于进程隔离的 Linux UID/GID。
- **`capabilities`**：受限制的 Linux 能力集合。
- **`onrestart`**：服务重启时要执行的操作（通常级联重启依赖服务）。
- **`task_profiles`**：用于 CPU 调度的 cgroup 配置。

### 12.1.5 三种 servicemanager 实例

Android 实际上有三种 `servicemanager` 实例：

| 实例 | 二进制文件 | Binder 设备 | 用途 |
|----------|--------|---------------|---------|
| `servicemanager` | `/system/bin/servicemanager` | `/dev/binder` | 框架服务 |
| `vndservicemanager` | `/vendor/bin/vndservicemanager` | `/dev/vndbinder` | 供应商 HAL 服务 |
| `servicemanager`（恢复模式） | 使用 `__ANDROID_RECOVERY__` 构建 | `/dev/binder` | 恢复模式 |

vendor 服务管理器的存在是为了强制执行 Treble 边界：vendor 进程不能直接访问框架服务，反之亦然。这种隔离在内核层面通过不同的 Binder 设备节点来实施。

### 12.1.6 Binder 线程池大小设定

每个原生服务都根据其预期的并发量仔细配置 Binder 线程池大小。这个选择至关重要：

- **线程太少**：客户端阻塞等待线程，增加延迟。
- **线程太多**：浪费内存并增加上下文切换开销。

以下是来自实际源代码的线程池配置：

| 服务 | 最大线程数 | 理由 |
|---------|-------------|-----------|
| `servicemanager` | 0（基于 Looper） | 单线程以避免死锁 |
| `surfaceflinger` | 不等（通常为4） | 由 VSYNC 驱动，并发有限 |
| `gpuservice` | 4 | 适中的并发用于状态/查询 |
| `media.codec` | 64 | 许多并行的编解码会话 |
| `installd` | 默认（约15） | 多个并发的包操作 |
| `sensorservice` | 默认（约15） | 许多并发的传感器客户端 |

在 servicemanager 中调用 `setThreadPoolMaxThreadCount(0)` 值得特别关注。当线程池线程数为零时，所有 Binder 处理都通过 Looper 在主线程上进行。这是有意为之：servicemanager 绝不能同步调用其他服务（这可能会导致死锁），因此其所有传出调用都是单向的，而传入调用则按顺序处理。

### 12.1.7 死亡通知与服务恢复

当原生服务崩溃时，恢复序列如下：

```mermaid
sequenceDiagram
    participant Init as init
    participant SM as servicemanager
    participant Dead as Crashed Service
    participant Clients as Client Processes

    Dead->>Dead: Process dies (SIGKILL/SIGABRT)
    Note over Dead: Kernel closes all file descriptors
    Dead->>SM: Binder death notification (binderDied)
    SM->>SM: Remove from mNameToService
    SM->>Clients: IServiceCallback::onServiceDeath()
    Init->>Init: Detect service death (waitpid)
    Init->>Init: Execute onrestart triggers
    Init->>Dead: Restart service process
    Dead->>SM: addService() (re-registration)
    SM->>Clients: IServiceCallback::onServiceRegistration()
    Clients->>Dead: Re-acquire service handle
```

`.rc` 文件中的 `onrestart` 指令会触发级联重启。例如，当 SurfaceFlinger 崩溃时：

```
onrestart restart --only-if-running zygote
```

这会重启 `zygote` 进程（进而重启所有应用进程），因为 SurfaceFlinger 的状态无法恢复——所有图层句柄和缓冲区队列都会丢失。

### 12.1.8 权限与能力

原生服务使用多层安全机制：

1. **Linux UID/GID**：由 `.rc` 文件中的 `user` 和 `group` 指令设置。例如，SurfaceFlinger 以 `user system` 运行，所属组包括 `graphics`、`drmrpc` 和 `readproc`。

2. **Linux 能力**：细粒度的权限控制。例如，SurfaceFlinger 拥有 `SYS_NICE` 能力用于实时调度：
   ```
   capabilities SYS_NICE
   ```

3. **SELinux 强制访问控制**：每个 IPC 调用都会根据 SELinux 策略进行检查。`service_contexts` 文件将服务名称映射到 SELinux 类型：
   ```
   SurfaceFlinger  u:object_r:surfaceflinger_service:s0
   installd        u:object_r:installd_service:s0
   gpu             u:object_r:gpu_service:s0
   ```

4. **seccomp-bpf 沙盒**：由媒体服务用于限制系统调用。`SetUpMinijail()` 函数应用 seccomp 过滤器，限制进程可以进行的系统调用，减少来自恶意媒体内容的攻击面。

### 12.1.9 原生服务关系图

下图展示了主要的原生服务及其关系：

```mermaid
graph TB
    subgraph "Native Services (Standalone Processes)"
        SM[servicemanager]
        SF[SurfaceFlinger]
        IF[InputFlinger]
        AF[AudioFlinger]
        CS[CameraService]
        MS[MediaCodecService]
        ID[installd]
        GPU[GpuService]
        SS[SensorService]
    end

    subgraph "HAL Layer"
        HWC[HWComposer HAL]
        AudioHAL[Audio HAL]
        CameraHAL[Camera HAL]
        SensorHAL[Sensor HAL]
    end

    subgraph "Framework"
        WMS[WindowManagerService]
        IMS[InputManagerService]
        PMS[PackageManagerService]
        SysSrv[system_server]
    end

    SM --- SF
    SM --- IF
    SM --- AF
    SM --- CS
    SM --- MS
    SM --- ID
    SM --- GPU
    SM --- SS

    SF --> HWC
    AF --> AudioHAL
    CS --> CameraHAL
    SS --> SensorHAL

    WMS --> SF
    IMS --> IF
    PMS --> ID
    SysSrv --> AF
    SysSrv --> CS
```

每个箭头代表一个 Binder 连接。原生服务位于上层的 Java 框架与下层的 HAL 实现之间，将高级 API 调用转换为硬件操作。
## 12.2 SurfaceFlinger

SurfaceFlinger 是 **显示合成服务（SurfaceFlinger）** —— 可以说是 Android 中最复杂、对性能最敏感的原生服务。它从每个应用和系统 UI 组件获取图形缓冲区，将它们合成在一起，并在与垂直同步（VSYNC）信号同步的正确时间将结果呈现在屏幕上。

### 12.2.1 源码布局

SurfaceFlinger 源码树位于 `frameworks/native/services/surfaceflinger/`，非常庞大 —— 大约 546 个文件，按以下结构组织：

| 目录 | 用途 |
|-----------|---------|
| `CompositionEngine/` | 合成管线的抽象 |
| `Display/` | 显示设备管理、模式切换 |
| `DisplayHardware/` | HWComposer HAL 接口、功耗控制 |
| `Effects/` | 色彩校正（为色盲用户提供的 Daltonizer） |
| `FrameTracer/` | 逐帧性能跟踪 |
| `FrontEnd/` | 图层生命周期、快照构建、事务处理 |
| `Jank/` | 卡顿检测与上报 |
| `PowerAdvisor/` | 向内核发送 ADPF 电源提示 |
| `Scheduler/` | VSYNC 预测、帧调度、刷新率选择 |
| `TimeStats/` | 帧时序统计 |
| `Tracing/` | 针对图层和事务的 Perfetto 集成跟踪 |
| `Utils/` | 共享工具类（围栏、转储器） |

主要实现仅在 `SurfaceFlinger.cpp` 中就超过 **10,600 行**。头文件 `SurfaceFlinger.h` 揭示了类层次结构：

> `frameworks/native/services/surfaceflinger/SurfaceFlinger.h`

```cpp
class SurfaceFlinger : public BnSurfaceComposer,
                       public PriorityDumper,
                       private IBinder::DeathRecipient,
                       private HWC2::ComposerCallback,
                       private ICompositor,
                       private scheduler::ISchedulerCallback,
                       private compositionengine::ICEPowerCallback {
```

SurfaceFlinger 继承自：

- **`BnSurfaceComposer`**：`ISurfaceComposer` 的 Binder 原生实现，即客户端使用的 AIDL 接口。
- **`PriorityDumper`**：支持 `dumpsys SurfaceFlinger` 并包含基于优先级的转储段。
- **`HWC2::ComposerCallback`**：从硬件合成器（HWComposer）HAL 接收回调（热插拔、VSYNC、刷新率变化）。
- **`ICompositor`**：调度器用于触发合成的接口。
- **`ISchedulerCallback`**：接收调度决策（模式更改、帧率更新）。

### 12.2.2 高层架构

```mermaid
graph TB
    subgraph "Applications"
        App1["App 1<br/>BufferQueue Producer"]
        App2["App 2<br/>BufferQueue Producer"]
        SysUI["SystemUI<br/>BufferQueue Producer"]
    end

    subgraph "SurfaceFlinger Process"
        direction TB
        FE["FrontEnd<br/>Layer Management"]
        TX[Transaction Handler]
        SCH["Scheduler<br/>VSYNC + Frame Timing"]
        CE[CompositionEngine]
        RE["RenderEngine<br/>GPU Composition"]
    end

    subgraph "Hardware"
        HWC[HWComposer HAL]
        DISP[Display Panel]
    end

    App1 -->|BufferQueue| FE
    App2 -->|BufferQueue| FE
    SysUI -->|BufferQueue| FE
    TX --> FE
    SCH -->|VSYNC callback| CE
    FE --> CE
    CE -->|Overlay layers| HWC
    CE -->|Client layers| RE
    RE -->|Framebuffer| HWC
    HWC --> DISP
```

### 12.2.3 合成周期

SurfaceFlinger 的主循环由调度器（Scheduler）驱动。在每个 VSYNC 周期，执行以下步骤：

1. **提交阶段** (`commit()`)：
   - 应用待处理的事务（图层创建、属性更改、缓冲区更新）。
   - 从前端状态构建图层快照。
   - 更新图层树层次结构。

2. **合成阶段** (`composite()`)：
   - 针对每个显示器，确定可见图层集合。
   - 将图层发送给 HWComposer 进行 `validateDisplay()`。
   - HWC 决定哪些图层可以由硬件合成（覆盖层 overlay），哪些需要回退到 GPU 合成（客户端合成 client composition）。
   - 如果需要客户端合成，使用 RenderEngine（Skia/OpenGL）将这些图层渲染到帧缓冲区。
   - 调用 `presentDisplay()` 将最终帧提交到显示器。

3. **合成后期**：
   - 向应用发出释放围栏信号，以便它们能重用缓冲区。
   - 更新帧时序统计信息。
   - 如果丢失帧，则发送卡顿指标。

关键的性能洞察是：HWC 覆盖层合成本质上是“免费”的 —— 显示硬件以零 GPU 开销合成图层。GPU 合成是 HWC 无法处理的图层（例如，复杂的混合模式、图层过多、颜色空间转换）的回退方案。

### 12.2.4 图层管理

一个 **图层（Layer）** 代表一个矩形区域的图形内容。每个图层具有：

- 一个 **缓冲区队列（BufferQueue）**，用于从生产者接收图形缓冲区。
- **绘制状态** 和 **当前状态**（双缓冲，允许并发更新）。
- 几何属性：位置、大小、裁剪、变换、Z 序。
- 视觉属性：透明度、颜色、混合模式、颜色空间。

来自 `frameworks/native/services/surfaceflinger/Layer.cpp`：

```cpp
Layer::Layer(const surfaceflinger::LayerCreationArgs& args)
      : sequence(args.sequence),
        mFlinger(sp<SurfaceFlinger>::fromExisting(args.flinger)),
        mName(base::StringPrintf("%s#%d", args.name.c_str(), sequence)),
        mWindowType(static_cast<WindowInfo::Type>(
                args.metadata.getInt32(gui::METADATA_WINDOW_TYPE, 0))) {
    ALOGV("Creating Layer %s", getDebugName());

    mDrawingState.crop = {0, 0, -1, -1};
    mDrawingState.sequence = 0;
    mDrawingState.transform.set(0, 0);
    mDrawingState.frameNumber = 0;
    // ...
}
```

`FrontEnd/` 子系统通过以下组件管理图层生命周期：

- **`LayerLifecycleManager`**：跟踪创建和销毁。
- **`LayerSnapshotBuilder`**：为合成引擎生成不可变快照，避免事务线程和合成线程之间的锁争用。
- **`TransactionHandler`**：以原子方式排队并应用事务。

SurfaceFlinger 强制执行最多 4096 个图层的限制 (`MAX_LAYERS = 4096`)，以防止资源耗尽。

### 12.2.5 调度器与 VSYNC

位于 `frameworks/native/services/surfaceflinger/Scheduler/` 的调度器子系统负责：

- **VSYNC 预测**：使用 `VSyncPredictor` 基于历史数据估计未来的 VSYNC 时间戳。
- **刷新率选择**：根据活动图层的帧率选择最佳的显示刷新率（60Hz、90Hz、120Hz 等）。
- **帧调度**：在 VSYNC 之前的正确时间唤醒 SurfaceFlinger 以执行合成。

```mermaid
sequenceDiagram
    participant HWC as HWComposer
    participant VS as VsyncSchedule
    participant SCH as Scheduler
    participant SF as SurfaceFlinger
    participant ET as EventThread

    HWC->>VS: Hardware VSYNC signal
    VS->>VS: VSyncPredictor updates model
    SCH->>SCH: Calculate next wakeup
    SCH->>SF: ICompositor::commit()
    SF->>SF: Apply transactions
    SF->>SF: Build layer snapshots
    SCH->>SF: ICompositor::composite()
    SF->>HWC: validateDisplay() + presentDisplay()
    SCH->>ET: Dispatch VSYNC to apps
    ET->>ET: Apps receive Choreographer callbacks
```

关键类：

- **`Scheduler`** (`Scheduler.h`)：协调所有时序。继承自 `IEventThreadCallback` 和 `MessageQueue`。
- **`VSyncPredictor`** (`VSyncPredictor.cpp`)：将线性模型拟合到硬件 VSYNC 时间戳上以预测未来事件。
- **`VSyncDispatchTimerQueue`** (`VSyncDispatchTimerQueue.cpp`)：为不同的 VSYNC 客户端管理基于定时器的唤醒。
- **`RefreshRateSelector`** (`RefreshRateSelector.cpp`)：选择最能满足所有活动图层需求的显示模式（刷新率+分辨率）。
- **`EventThread`** (`EventThread.cpp`)：通过 `DisplayEventConnection` 向应用程序交付 VSYNC 事件。

### 12.2.6 HWComposer HAL 关系

SurfaceFlinger 通过 HWComposer HAL（硬件合成器）与显示硬件通信。接口被定义为 AIDL HAL，位于：

```
hardware/interfaces/graphics/composer/aidl/
```

`HWComposer` 封装类 (`DisplayHardware/HWComposer.h`) 将 SurfaceFlinger 的内部表示转换为 HAL 调用：

```mermaid
graph LR
    SF[SurfaceFlinger] --> HWC[HWComposer wrapper]
    HWC --> HAL[IComposer HAL]
    HAL --> DRM[DRM/KMS Driver]
    DRM --> Panel[Display Panel]
```

关键的 HAL 操作有：

| HAL 方法 | 用途 |
|-----------|---------|
| `createLayer()` | 分配一个硬件覆盖平面 |
| `setLayerBuffer()` | 将一个图形缓冲区分配给一个图层 |
| `setLayerCompositionType()` | 标记为 DEVICE（覆盖层）或 CLIENT（GPU） |
| `validateDisplay()` | 要求 HWC 评估图层堆栈 |
| `acceptDisplayChanges()` | 接受 HWC 的合成类型决策 |
| `presentDisplay()` | 提交要显示的帧 |
| `getReleaseFences()` | 获取用于缓冲区回收的围栏 |

### 12.2.7 CompositionEngine

`CompositionEngine`（位于 `CompositionEngine/`）是一种抽象，将合成算法与 SurfaceFlinger 的策略逻辑解耦。它处理一组 `CompositionRefreshArgs`，并为每个显示器生成合成帧。

引擎内部的合成流程：

```mermaid
graph TB
    subgraph "CompositionEngine::present()"
        A["1. Collect visible layers<br/>per display output"]
        B["2. Calculate geometry<br/>Crop, transform, z-order"]
        C["3. validateDisplay<br/>Send to HWC"]
        D{"HWC decides<br/>composition types"}
        E["4a. DEVICE layers:<br/>Hardware overlay"]
        F["4b. CLIENT layers:<br/>GPU composition"]
        G["5. RenderEngine::drawLayers<br/>Skia on GPU"]
        H["6. presentDisplay<br/>Submit to display"]
        I["7. Release fences<br/>Back to producers"]
    end

    A --> B
    B --> C
    C --> D
    D -->|Overlay capable| E
    D -->|Needs GPU fallback| F
    F --> G
    E --> H
    G --> H
    H --> I
```

合成引擎中的每个 `Output` 代表一个物理显示器或虚拟显示器。引擎的 `OutputLayer` 对象将单个图层快照与特定于显示器的合成状态（例如，HWC 在该显示器上分配给该图层的合成类型）封装在一起。

**预测合成策略**

一种现代优化是预测合成，由以下标志控制：

```cpp
// If set, composition engine tries to predict the composition strategy
// provided by HWC based on the previous frame. If the strategy can be
// predicted, gpu composition will run parallel to the hwc validateDisplay
// call and re-run if the prediction is incorrect.
bool mPredictCompositionStrategy = false;
```

启用后，合成引擎会根据上一帧的 HWC 决策预测哪些图层需要 GPU 回退。它在 `validateDisplay()` 调用期间并行启动 GPU 合成。如果预测正确，当 `validateDisplay()` 返回时 GPU 工作已经完成，从而为 GPU 合成路径节省一整帧的延迟。

### 12.2.8 RenderEngine：GPU 合成

当 HWC 无法合成所有图层时（图层过多、不支持的混合模式、需要颜色空间转换），SurfaceFlinger 使用 RenderEngine 进行基于 GPU 的合成。RenderEngine 使用以下技术实现：

- **Skia**：主要的渲染后端，使用 Vulkan 或 GLES。
- **线程化渲染**：RenderEngine 可以在专用线程上运行，以避免阻塞主合成线程。

关键的 RenderEngine 操作是 `drawLayers()`，它接收一组图层设置（源缓冲区、几何形状、混合模式、颜色矩阵），并将它们合成到一个输出缓冲区中，然后作为“客户端目标”图层传递给 HWC。

### 12.2.9 事务模型

应用通过 **事务（transactions）** 修改图层属性。事务是一组原子上应用的更改：

```mermaid
sequenceDiagram
    participant App as Application
    participant SC as SurfaceControl
    participant TX as Transaction
    participant SF as SurfaceFlinger
    participant FE as FrontEnd

    App->>TX: setPosition(layer, x, y)
    App->>TX: setAlpha(layer, 0.5)
    App->>TX: setBuffer(layer, buffer)
    App->>TX: apply()
    TX->>SF: setTransactionState(state, applyToken)
    SF->>SF: Queue transaction
    Note over SF: Next VSYNC...
    SF->>FE: Apply queued transactions
    FE->>FE: Update LayerLifecycleManager
    FE->>FE: Build new snapshots
```

`TransactionHandler` 管理一个待处理事务队列。事务可以分为：

- **立即（Immediate）**：在下一个 VSYNC 应用。
- **延迟（Deferred）**：在未来的帧号或屏障围栏发出信号时应用。
- **同步（Synchronized）**：跨不同 surface 以原子方式应用多个事务。

`LayerLifecycleManager` 尤其值得注意：

> `frameworks/native/services/surfaceflinger/FrontEnd/LayerLifecycleManager.h`

```cpp
// Owns a collection of RequestedLayerStates and manages their lifecycle
// and state changes.
//
// RequestedLayerStates are tracked and destroyed if they have no parent
// and no handle left to keep them alive.
class LayerLifecycleManager {
public:
    void addLayers(std::vector<std::unique_ptr<RequestedLayerState>>);
    void applyTransactions(const std::vector<QueuedTransactionState>&,
                           bool ignoreUnknownLayers = false);
    void onHandlesDestroyed(const std::vector<std::pair<uint32_t,
                            std::string>>&,
                            bool ignoreUnknownHandles = false);
    void fixRelativeZLoop(uint32_t relativeRootId);
    void commitChanges();
    // ...
};
```

### 12.2.10 HWComposer 回调

SurfaceFlinger 从 HWComposer HAL 接收多种回调：

```cpp
// HWC2::ComposerCallback overrides:
void onComposerHalVsync(hal::HWDisplayId, nsecs_t timestamp,
                        std::optional<hal::VsyncPeriodNanos>) override;
void onComposerHalHotplugEvent(hal::HWDisplayId,
                                DisplayHotplugEvent) override;
void onComposerHalRefresh(hal::HWDisplayId) override;
void onComposerHalVsyncPeriodTimingChanged(hal::HWDisplayId,
                        const hal::VsyncPeriodChangeTimeline&) override;
void onComposerHalSeamlessPossible(hal::HWDisplayId) override;
void onComposerHalVsyncIdle(hal::HWDisplayId) override;
void onRefreshRateChangedDebug(
                        const RefreshRateChangedDebugData&) override;
void onComposerHalHdcpLevelsChanged(hal::HWDisplayId,
                        const HdcpLevels& levels) override;
```

| 回调 | 触发条件 | SurfaceFlinger 响应 |
|----------|---------|------------------------|
| `onVsync` | 硬件 VSYNC 脉冲 | 更新 VSyncPredictor 模型 |
| `onHotplugEvent` | 显示器连接/断开 | 创建/销毁 DisplayDevice |
| `onRefresh` | HWC 请求刷新 | 调度立即合成 |
| `onVsyncPeriodTimingChanged` | 刷新率更改进行中 | 更新时序参数 |
| `onVsyncIdle` | 显示器已进入空闲状态（VRR） | 调整空闲时的调度 |
| `onHdcpLevelsChanged` | HDCP 保护级别更改 | 更新内容保护状态 |

### 12.2.11 ISurfaceComposer API

SurfaceFlinger 通过 `ISurfaceComposer` AIDL 接口公开丰富的 API。主要方法类别包括：

**显示管理**：

- `createVirtualDisplay()` / `destroyVirtualDisplay()`
- `getPhysicalDisplayIds()` / `getPhysicalDisplayToken()`
- `setDesiredDisplayModeSpecs()`（刷新率策略）
- `setPowerMode()`（ON、OFF、DOZE、DOZE_SUSPEND）
- `setDisplayBrightness()`

**图层操作**：

- `setTransactionState()`（所有图层更改的主通道）
- `setFrameRate()`（每个 surface 的帧率偏好）
- `setGameModeFrameRateOverride()`（游戏特定的覆盖设置）

**屏幕截图**：

- `captureDisplay()`（显示器的屏幕截图）
- `captureLayers()`（特定图层的屏幕截图）

**监控**：

- `addFpsListener()` / `addHdrLayerInfoListener()`
- `addRegionSamplingListener()`（为自动亮度调节提供的亮度采样）
- `addWindowInfosListener()`（为 InputFlinger 提供的窗口信息更新）

### 12.2.12 可变刷新率 (VRR) 支持

现代显示器支持可变刷新率（VRR），显示器的刷新周期可以动态变化。SurfaceFlinger 通过以下方式处理：

```mermaid
stateDiagram-v2
    [*] --> Active: Content updating
    Active --> Active: Frame submitted before deadline
    Active --> Idle: No frames for timeout period
    Idle --> Active: New frame submitted
    Idle --> Idle: Display holds last frame

    note right of Active
        Display refreshes at
        content frame rate
        (e.g., 60Hz, 90Hz, 120Hz)
    end note

    note right of Idle
        Display holds the frame
        using panel self-refresh
        Saves display power
    end note
```

`VsyncSchedule` 类管理支持 VRR 的调度：

- 当内容主动更新时，VSYNC 以内容的帧率运行。
- 当没有新内容到达时，显示器进入空闲模式并调用 `onComposerHalVsyncIdle()`。
- `vrrDisplayIdle()` 回调通知调度器停止不必要的唤醒。
- `KernelIdleTimerController` 管理内核中显示器的空闲定时器，可以将显示面板置于低功耗自刷新模式。

`VsyncModulator` 根据工作负载调整 VSYNC 偏移：

```cpp
class VsyncModulator {
    // Early offset: Used when SurfaceFlinger needs to wake up earlier
    // (e.g., when a touch event arrives and we expect new frames)
    VsyncConfig mEarlyConfig;

    // Late offset: Used during normal operation when the workload
    // is predictable
    VsyncConfig mLateConfig;

    // Early for GPU composition: Used when we expect GPU fallback
    VsyncConfig mEarlyGpuConfig;
};
```

### 12.2.13 Latch Unsignaled

`LatchUnsignaledConfig` 控制 SurfaceFlinger 是否可以在缓冲区的获取围栏（acquire fence）尚未发出信号之前就锁存（使用）该缓冲区：

```cpp
enum class LatchUnsignaledConfig {
    Disabled,           // Never latch unsignaled buffers
    AutoSingleLayer,    // Latch unsignaled only for single-layer
                        // buffer-only updates
    Always,             // Always latch unsignaled (risky)
};
```

`AutoSingleLayer` 模式是生产环境的默认选项。当单个图层提交缓冲区更新且没有其他待处理事务时，SurfaceFlinger 将缓冲区的获取围栏直接传递给 HWC。如果围栏在显示器截止时间之前发出信号，则显示该帧；否则，显示器显示前一帧。这将简单缓冲区更新的延迟减少了一帧。

### 12.2.14 电源管理

SurfaceFlinger 通过以下方式集成到 Android 电源管理中：

1. **PowerAdvisor**：与 `PowerHAL` 通信，发送 ADPF（Android 动态性能框架）提示。合成前，SurfaceFlinger 报告预期的工作负载持续时间；合成后，报告实际持续时间。电源 HAL 使用此信息调整 CPU/GPU 频率。

2. **显示电源模式**：SurfaceFlinger 控制显示器电源状态：
   - `OFF`：显示器关闭，SurfaceFlinger 停止合成。
   - `ON`：正常运行。
   - `DOZE`：环境显示（低功耗、低亮度）。
   - `DOZE_SUSPEND`：类似于 DOZE，但 SurfaceFlinger 停止合成（显示控制器显示静态图像）。

3. **CPU 负载通知**：`ICEPowerCallback::notifyCpuLoadUp()` 回调在 CPU 负载即将增加时（例如，正在处理大量事务）向电源系统发出警告。

### 12.2.15 显示亮度和色彩管理

SurfaceFlinger 管理显示器的色彩管线：

- **广色域**：支持 Display-P3 和 BT.2020 色彩空间。`defaultCompositionDataspace` 和 `wideColorGamutCompositionDataspace` 控制渲染色彩空间。

- **HDR**：管理 HDR 内容合成，包括 SDR 到 HDR 和 HDR 到 SDR 的色调映射。`HdrLayerInfoReporter` 在屏幕上出现 HDR 内容时通知感兴趣的客户端。

- **颜色矩阵**：可以对整个显示输出应用 4x4 的颜色变换矩阵，以实现无障碍功能（颜色反转、针对色盲的 Daltonizer）。

- **区域采样**：`RegionSamplingThread` 从指定的屏幕区域采样像素值，状态栏使用该值调整文本颜色，以便在背景内容上保持可读性。

### 12.2.16 启动阶段

SurfaceFlinger 跟踪三个启动阶段：

```cpp
enum class BootStage {
    BOOTLOADER,     // Display showing bootloader splash
    BOOTANIMATION,  // Boot animation playing
    FINISHED,       // System fully booted
};
```

在 `BOOTLOADER` 阶段，SurfaceFlinger 进行初始化，但尚未驱动显示器。一旦 `BOOTANIMATION` 开始，SurfaceFlinger 开始合成启动动画帧。当 `system_server` 调用 `bootFinished()` 时，阶段转换为 `FINISHED`，正常操作开始。

### 12.2.17 交叉引用

SurfaceFlinger 与其他章节介绍的图形管线紧密交织在一起：

- **第 13 章（图形渲染管线）**：将缓冲区输送给 SurfaceFlinger 的 BufferQueue 生产者-消费者模型，以及 CompositionEngine、RenderEngine（Skia）和逐帧合成算法的详细覆盖。
- **第 10 章（HAL）**：HWComposer HAL 接口及其 AIDL 定义。

---
## 12.3 InputFlinger

InputFlinger（输入事件处理服务）处理所有用户输入——触摸事件、按键、触控笔笔触、鼠标移动、游戏手柄按钮——并将它们路由到正确的应用窗口。它是 Android 中对延迟最为敏感的服务之一；哪怕额外增加几毫秒的延迟，用户也能感知到。

### 12.3.1 源码布局

InputFlinger 的源码位于 `frameworks/native/services/inputflinger/`，组织结构如下：

| 目录 | 用途 |
|-----------|---------|
| `reader/` | EventHub + InputReader：读取原始内核事件 |
| `dispatcher/` | InputDispatcher：将事件路由至窗口 |
| `reporter/` | InputReporter：上报未处理/丢弃的按键（`InteractionReporter` 位于 inputflinger 根目录，不在此处） |
| `trace/` | Perfetto 追踪集成 |
| `rust/` | 通过 `IInputFlingerRust` 实现的 Rust FFI 组件 |
| `aidl/` | AIDL 接口定义 |
| 根文件 | InputManager、过滤器、拦截器、编排器 |

### 12.3.2 输入流水线

`InputManager.cpp` 中的注释描述了完整的流水线：

> `frameworks/native/services/inputflinger/InputManager.cpp`

```cpp
/**
 * The event flow is via the "InputListener" interface, as follows:
 *   InputReader
 *     -> UnwantedInteractionBlocker
 *     -> InputFilter
 *     -> PointerChoreographer
 *     -> InputProcessor
 *     -> InputDeviceMetricsCollector
 *     -> InteractionReporter
 *     -> InputDispatcher
 */
```

交互上报器（`InteractionReporter`）阶段（位于 `frameworks/native/services/inputflinger/InteractionReporter.cpp`，在 inputflinger 根目录）是分发器之前的倒数第二个监听器。它对交互信号进行上报——例如，当发生用户交互时唤醒注意力服务——而不干扰事件流。（位于 `reporter/` 下名称相似的 `InputReporter` 是一个不同且无关的类，只负责报告未处理和丢弃的按键。）

让我们跟踪这条流水线，从硬件到应用：

```mermaid
graph LR
    subgraph "Kernel"
        DEV["/dev/input/*"]
    end

    subgraph "InputFlinger Pipeline"
        EH[EventHub]
        IR[InputReader]
        UIB["UnwantedInteraction<br/>Blocker"]
        IF[InputFilter]
        PC[PointerChoreographer]
        IP[InputProcessor]
        MC[MetricsCollector]
        REP[InteractionReporter]
        ID[InputDispatcher]
    end

    subgraph "Applications"
        W1[Window 1]
        W2[Window 2]
    end

    DEV --> EH
    EH --> IR
    IR --> UIB
    UIB --> IF
    IF --> PC
    PC --> IP
    IP --> MC
    MC --> REP
    REP --> ID
    ID --> W1
    ID --> W2
```

### 12.3.3 EventHub：读取原始事件

EventHub（事件中心）是输入栈的最底层。它：

1. 使用 `inotify` 监控 `/dev/input/`，以获取设备热插拔事件。
2. 打开输入设备节点，并通过 `epoll` 读取 `struct input_event`。
3. 识别设备功能（键盘、触摸屏、鼠标等）。
4. 使用按键布局映射（`.kl`）和按键字符映射（`.kcm`）文件来映射键码。

来自 `frameworks/native/services/inputflinger/reader/EventHub.cpp`：

```cpp
static const char* DEVICE_INPUT_PATH = "/dev/input";
// v4l2 devices go directly into /dev
static const char* DEVICE_PATH = "/dev";

static constexpr size_t EVENT_BUFFER_SIZE = 256;

// Logs if the difference between the event timestamp and the read time is
// greater than this threshold.
static constexpr nsecs_t SLOW_READ_LOG_THRESHOLD_NS = ms2ns(100);
```

EventHub 使用 `epoll`（高效轮询）接口高效地同时等待多个设备文件描述符。当任何设备上有事件到达时，`epoll_wait()` 返回，EventHub 批量读取最多 `EVENT_BUFFER_SIZE`（256）个原始事件。

每个原始事件是一个 Linux 的 `struct input_event`：

```c
struct input_event {
    struct timeval time;  // Kernel timestamp
    __u16 type;           // EV_KEY, EV_ABS, EV_REL, EV_SYN, ...
    __u16 code;           // KEY_A, ABS_MT_POSITION_X, ...
    __s32 value;          // Key state, coordinate value, ...
};
```

### 12.3.4 InputReader：解读原始事件

InputReader（输入读取器）在自己的线程中运行，从 EventHub 消费原始事件。它维护一组 **InputDevice**（输入设备）对象，每个对象包含一个或多个 **InputMapper**（输入映射器）实例：

```mermaid
graph TB
    subgraph "InputReader"
        IR[InputReader Thread]
    end

    subgraph "InputDevice: Touchscreen"
        MT[MultiTouchInputMapper]
    end

    subgraph "InputDevice: Keyboard"
        KM[KeyboardInputMapper]
    end

    subgraph "InputDevice: Mouse"
        CM[CursorInputMapper]
    end

    IR --> MT
    IR --> KM
    IR --> CM
```

主要的 InputMapper 类型（位于 `reader/mapper/`）：

| 映射器 | 输入类型 | 输出 |
|--------|-----------|--------|
| `KeyboardInputMapper` | `EV_KEY` 事件 | `NotifyKeyArgs` |
| `MultiTouchInputMapper` | `EV_ABS` 多点触摸协议 | `NotifyMotionArgs` |
| `SingleTouchInputMapper` | `EV_ABS` 单点触摸协议 | `NotifyMotionArgs` |
| `CursorInputMapper` | `EV_REL` 相对移动 | `NotifyMotionArgs` |
| `TouchpadInputMapper` | 触摸板手势 | `NotifyMotionArgs` |
| `RotaryEncoderInputMapper` | 旋转编码器（手表、汽车） | `NotifyMotionArgs` |
| `SwitchInputMapper` | `EV_SW` 开关事件（盖子、耳机） | `NotifySwitchArgs` |
| `VibratorInputMapper` | 力反馈/触觉驱动 | 触觉控制 |

子设备检测会合并多个 Linux 输入设备节点，它们代表同一个物理设备（例如带有集成触摸板的键盘）：

```cpp
bool isSubDevice(const InputDeviceIdentifier& identifier1,
                 const InputDeviceIdentifier& identifier2) {
    return (identifier1.vendor == identifier2.vendor &&
            identifier1.product == identifier2.product &&
            identifier1.bus == identifier2.bus &&
            identifier1.version == identifier2.version &&
            identifier1.uniqueId == identifier2.uniqueId &&
            identifier1.location == identifier2.location);
}
```

### 12.3.5 流水线阶段

在 InputReader 产生 `NotifyArgs`（`NotifyKeyArgs` 或 `NotifyMotionArgs`）之后，事件流经多个处理阶段：

**UnwantedInteractionBlocker（无用交互拦截器）**

过滤非有意的触摸，特别是触摸屏上的手掌触摸。当在屏幕边缘检测到大面积接触时，拦截器会移除个别触点或抑制整个触摸序列。

**InputFilter（输入过滤器）**

应用系统定义的过滤规则。这用于无障碍功能（如慢速键、粘滞键）以及 `InputFilter` AIDL 接口，该接口允许 Rust 组件应用额外的过滤逻辑：

```cpp
mInputFilter = std::make_unique<InputFilter>(
    *mTracingStages.back(), *mInputFlingerRust,
    inputFilterPolicy, env);
```

**PointerChoreographer（指针编排器）**

管理指针图标及其位置。对于触摸板和鼠标输入，它确定指针出现在哪个显示器上，并为多显示器设置应用必要的坐标变换。

**InputProcessor（输入处理器）**

与设备特定的 `IInputProcessor` HAL（硬件抽象层）通信，以应用硬件辅助的事件分类。例如，HAL 可能会将触摸手势分类为掌触拒识候选。

**InputDeviceMetricsCollector（输入设备指标收集器）**

收集每个输入设备的使用统计信息：每个设备的使用频率、延迟测量以及交互模式。这些数据会输入到系统的遥测流水线中。

### 12.3.6 InputDispatcher：路由至窗口

InputDispatcher（输入分发器）是最后也是最复杂的一环。它在自己的线程中运行，负责：

1. **窗口定位**：根据触摸坐标和窗口层次结构决定哪些窗口应接收每个事件。
2. **焦点管理**：跟踪哪个窗口拥有键盘事件的输入焦点。
3. **ANR 检测**：监控窗口是否在超时窗口内（通常为 5 秒）响应事件。
4. **事件注入**：为测试目的支持程序化事件注入。

来自 `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.h` 头部的注释：

```cpp
/* Dispatches events to input targets. Some functions of the input
 * dispatcher, such as identifying input targets, are controlled by a
 * separate policy object.
 *
 * IMPORTANT INVARIANT:
 *     Because the policy can potentially block or cause re-entrance
 *     into the input dispatcher, the input dispatcher never calls
 *     into the policy while holding its internal locks.
 */
class InputDispatcher : public android::InputDispatcherInterface {
```

分发器维护以下几个关键数据结构：

| 数据结构 | 用途 |
|----------------|---------|
| `mInboundQueue` | 等待分发的传入事件 |
| `mConnectionsByToken` | 将窗口令牌映射到 `Connection` 对象 |
| `TouchState`（按 display 区分） | 跟踪正在进行的触摸序列 |
| `FocusResolver` | 确定获得焦点的窗口 |
| `AnrTracker` | 监控响应超时 |

```mermaid
sequenceDiagram
    participant IR as InputReader
    participant ID as InputDispatcher
    participant FR as FocusResolver
    participant TS as TouchState
    participant WMS as WindowManagerService
    participant App as Application Window

    IR->>ID: notifyMotion(MotionArgs)
    ID->>ID: Enqueue in mInboundQueue
    ID->>ID: dispatchOnce() loop wakes
    ID->>TS: findTouchedWindow(x, y)
    TS->>WMS: Query WindowInfo hierarchy
    TS-->>ID: Target window(s)
    ID->>App: Send via InputChannel (socket pair)
    App-->>ID: Finished signal
    ID->>ID: Dequeue, process next

    Note over ID,App: If no response within 5s
    ID->>WMS: notifyAnr(application, window)
```

### 12.3.7 分发器事件类型

InputDispatcher 处理多种类型的事件，定义在 `frameworks/native/services/inputflinger/dispatcher/Entry.h` 中：

```cpp
struct EventEntry {
    enum class Type {
        DEVICE_RESET,             // Input device was reset
        FOCUS,                    // Focus changed to a new window
        KEY,                      // Keyboard key press/release
        MOTION,                   // Touch, mouse, trackpad motion
        SENSOR,                   // Sensor event (rare)
        POINTER_CAPTURE_CHANGED,  // Pointer capture mode changed
        DRAG,                     // Drag-and-drop state change
        TOUCH_MODE_CHANGED,       // Touch mode toggled

        ftl_last = TOUCH_MODE_CHANGED
    };

    int32_t id;
    Type type;
    nsecs_t eventTime;
    uint32_t policyFlags;
    std::shared_ptr<InjectionState> injectionState;
    mutable bool dispatchInProgress;

    // Injected events are from external (untrusted) sources
    inline bool isInjected() const { return injectionState != nullptr; }

    // Synthesized events aren't directly from hardware
    inline bool isSynthesized() const {
        return isInjected() ||
            IdGenerator::getSource(id) != IdGenerator::Source::INPUT_READER;
    }
};
```

关键的专门类型包括：

- **`KeyEntry`**：包含 `deviceId`、`source`、`displayId`、`action`、`keyCode`、`scanCode`、`metaState`、`repeatCount` 和 `flags`。
- **`MotionEntry`**：包含指针数据数组（`PointerProperties`、`PointerCoords`）、`action`、`actionButton`、`edgeFlags`、`xPrecision`、`yPrecision` 以及 `classification`（如 palm、ambiguous）。

### 12.3.8 焦点管理

`FocusResolver`（焦点解析器）类跟踪每个显示器上哪个窗口拥有输入焦点：

> `frameworks/native/services/inputflinger/dispatcher/FocusResolver.h`

```cpp
// Focus Policy:
//   Window focusability - A window token can be focused if there is
//   at least one window handle that is visible with the same token
//   and all window handles with the same token are focusable.
//
//   Focus request - Granted if the window is focusable. If not,
//   persisted and granted when it becomes focusable.
//
//   Conditional focus request - Granted only if the specified focus
//   token is currently focused. Otherwise dropped.
class FocusResolver {
public:
    sp<IBinder> getFocusedWindowToken(
        ui::LogicalDisplayId displayId) const;

    struct FocusChanges {
        sp<IBinder> oldFocus;
        sp<IBinder> newFocus;
        ui::LogicalDisplayId displayId;
        std::string reason;
    };
    // ...
private:
    enum class Focusability {
        OK,
        NO_WINDOW,
        NOT_FOCUSABLE,
        NOT_VISIBLE,
    };
};
```

焦点的变动会生成 `FocusEntry` 事件，这些事件通过和按键与移动事件相同的流水线进行分发。这确保了焦点变动与触发它们的事件之间正确的时序关系。

### 12.3.9 ANR（Application Not Responding）检测

InputDispatcher 会监控应用是否在超时窗口内响应已分发的事件。`AnrTracker`（ANR 追踪器）维护每个连接的截止时间：

```mermaid
graph LR
    subgraph "InputDispatcher"
        DQ[Dispatch Queue]
        AT[AnrTracker]
        WT["Wait Queue<br/>unacknowledged events"]
    end

    subgraph "Application"
        IC["InputChannel<br/>socket pair"]
        LP["Looper<br/>main thread"]
    end

    DQ -->|Send event| IC
    IC -->|Write to socket| LP
    IC -->|Add or remove pending| WT
    AT -->|Monitor timeout| WT
    LP -->|Finished signal| IC
```

如果应用在 5 秒（默认 ANR 超时）内没有发送 `finished` 信号，分发器会通知策略模块：

1. 策略模块（位于 system_server 的 InputManagerService）会显示 ANR 对话框。
2. 用户可以选择等待或强制关闭该应用。
3. 如果强制关闭，该窗口的所有待处理事件都将被取消。

### 12.3.10 触摸状态跟踪

`TouchState`（触摸状态）类跟踪每个显示器上正在进行的多点触摸交互：

- 当前正在被触摸的窗口。
- “已触摸窗口”集合——接收了 `ACTION_DOWN` 且应继续接收移动事件直至 `ACTION_UP` 的窗口。
- 分屏移动支持——单个触摸流可以拆分到多个窗口中（例如，拖拽跨越窗口边界时）。
- 多点触摸区分指向的 Pointer ID 跟踪。

`TouchedWindow`（已触摸窗口）类存储每个窗口的触摸信息：

```
frameworks/native/services/inputflinger/dispatcher/TouchedWindow.h
frameworks/native/services/inputflinger/dispatcher/TouchState.h
```

### 12.3.11 InputChannels 与传输

事件通过 **InputChannels**（输入通道）——Unix 域套接字对——传递给应用。一端由 InputDispatcher 持有，另一端传递给应用进程。`InputTransport`（输入传输）协议定义了一种为“零拷贝”优化的二进制消息格式：

- **`InputMessage::Type::MOTION`**：带有坐标的触摸/鼠标事件。
- **`InputMessage::Type::KEY`**：带有键码的键盘事件。
- **`InputMessage::Type::FINISHED`**：应用确认收到。
- **`InputMessage::Type::TIMELINE`**：帧时序反馈。

基于套接字的传输方式避免了高频输入事件流使用 Binder IPC 的开销。一个典型的触摸屏以 120-240 Hz 的频率产生事件，而 Binder 往返会带来不可接受的延迟。

### 12.3.12 事件注入

InputDispatcher 支持为测试和无障碍目的进行事件注入：

```mermaid
graph LR
    subgraph "Injection Sources"
        ADB[adb input]
        INST[Instrumentation]
        A11Y[Accessibility Service]
        TEST[UI Automator]
    end

    subgraph "InputDispatcher"
        IJ[injectInputEvent]
        IJS[InjectionState]
        Q[mInboundQueue]
    end

    ADB --> IJ
    INST --> IJ
    A11Y --> IJ
    TEST --> IJ
    IJ --> IJS
    IJS --> Q
```

注入的事件带有 `POLICY_FLAG_INJECTED` 标记，并通过 `InjectionState` 对象进行跟踪。分发器可以等待注入完成（同步模式），也可以立即返回（异步模式）。

权限检查确保只有具有特权的调用者才能注入事件：

- 常规注入需要 `INJECT_EVENTS` 权限。
- 无障碍服务对无障碍叠加层拥有特殊的注入权限。
- `adb shell input` 使用 shell UID 的注入权限。

### 12.3.13 延迟追踪

InputDispatcher 包含一个 `LatencyTracker`（延迟追踪器），用于测量端到端的输入延迟：

```
// From LatencyTracker.h / LatencyAggregator.h
// Tracks the timeline for each event:
// 1. Event creation time (kernel timestamp)
// 2. Event read time (EventHub)
// 3. Dispatch time (InputDispatcher)
// 4. Delivery time (written to InputChannel)
// 5. Consumption time (app reads from channel)
// 6. Finish time (app sends finished signal)
// 7. Graphics latency (frame presented on display)
```

`LatencyAggregatorWithHistograms`（带直方图的延迟聚合器）生成直方图数据，上报到系统遥测流水线，从而能够：

- 检测出持续拥有高输入延迟的应用。
- 识别系统性的延迟回归问题。
- 进行设备级别的输入性能基准测试。

### 12.3.14 Rust 组件

当前 AOSP 中一个值得注意的架构演进是通过 `IInputFlingerRust` 将 Rust 引入输入流水线：

```cpp
// Create the Rust component of InputFlinger that uses AIDL interfaces
// as the foreign function interface (FFI).
std::shared_ptr<IInputFlingerRust> createInputFlingerRust() {
    // ...
    create_inputflinger_rust(binderToPointer(*callback));
    // ...
}
```

Rust 实现通过 C++ 回调模式进行引导：

1. C++ 创建一个 `BnInputFlingerRustBootstrapCallback`（引导回调）。
2. 调用 CXX 桥接函数 `create_inputflinger_rust()`。
3. Rust 端创建 `IInputFlingerRust` 实现。
4. 通过回调将其传回 C++ 端。

这种混合方法允许新的输入过滤和处理逻辑用 Rust 编写（享有其内存安全保证），同时保持现有的 C++ 基础设施。

### 12.3.15 InputManager 绑定

`InputManager`（输入管理器）类将所有组件整合在一起，并实现 `BnInputFlinger` Binder 接口：

> `frameworks/native/services/inputflinger/InputManager.h`

```cpp
class InputManager : public InputManagerInterface, public BnInputFlinger {
private:
    std::unique_ptr<InputReaderInterface> mReader;
    std::unique_ptr<UnwantedInteractionBlockerInterface> mBlocker;
    std::unique_ptr<InputFilterInterface> mInputFilter;
    std::unique_ptr<PointerChoreographerInterface> mChoreographer;
    std::unique_ptr<InputProcessorInterface> mProcessor;
    std::unique_ptr<InputDeviceMetricsCollectorInterface> mCollector;
    std::unique_ptr<InteractionReporterInterface> mInteractionReporter;
    std::unique_ptr<InputDispatcherInterface> mDispatcher;
    std::shared_ptr<IInputFlingerRust> mInputFlingerRust;
    std::vector<std::unique_ptr<TracedInputListener>> mTracingStages;
};
```

`start()` 方法启动读取器线程和分发器线程：

```cpp
status_t InputManager::start() {
    status_t result = mDispatcher->start();
    if (result) {
        ALOGE("Could not start InputDispatcher thread due to error %d.", result);
        return result;
    }
    result = mReader->start();
    if (result) {
        ALOGE("Could not start InputReader due to error %d.", result);
        mDispatcher->stop();
        return result;
    }
    return OK;
}
```

InputManager 不是一个独立进程——它由 `system_server` 中的 `InputManagerService` 通过 JNI 创建并持有。然而，整个 C++ 流水线在 `system_server` 进程内的原生线程中运行。

---
## 12.4 AudioFlinger 概述

AudioFlinger 是负责混音（mixing）和路由音频流的原生服务（native service）。它以独立进程（`audioserver`）的形式运行，是 Android 中最成熟的原生服务之一，其根源可以追溯到平台最早的版本。

### 12.4.1 源码位置

AudioFlinger 的实现位于：

```
frameworks/av/services/audioflinger/
```

关键文件包括：

| 文件 | 用途 |
|------|------|
| `AudioFlinger.h` / `.cpp` | 主服务实现 |
| `Threads.h` / `.cpp` | 播放与录制线程管理 |
| `Tracks.cpp` | 音频轨道生命周期与混音 |
| `Effects.h` / `.cpp` | 音效链（audio effect chain）处理 |
| `PatchPanel.h` / `.cpp` | 音频路由补丁管理 |
| `MelReporter.h` / `.cpp` | 声剂量测量（瞬时暴露级，Momentary Exposure Level） |
| `DeviceEffectManager.h` / `.cpp` | 每设备音效 |
| `Client.h` / `.cpp` | 每客户端状态跟踪 |

### 12.4.2 架构概览

```mermaid
graph TB
    subgraph "Applications"
        AT1[AudioTrack 1]
        AT2[AudioTrack 2]
        AR[AudioRecord]
    end

    subgraph "AudioFlinger (audioserver)"
        AF[AudioFlinger]
        PT["PlaybackThread<br/>MixerThread"]
        RT[RecordThread]
        EF[Effects Chain]
        PP[PatchPanel]
    end

    subgraph "HAL"
        AHAL["Audio HAL<br/>AIDL/HIDL"]
    end

    AT1 -->|Shared memory| PT
    AT2 -->|Shared memory| PT
    PT --> EF
    EF --> PP
    PP --> AHAL
    AHAL --> AR
    AR -->|Shared memory| RT
```

AudioFlinger 使用共享内存（ashmem/memfd）缓冲区，实现应用与混音线程（mixer threads）之间零拷贝（zero-copy）的音频数据传输。这对于维持低音频延迟至关重要。

线程模型基于专门的线程类：

- **`MixerThread`**：最常见的播放线程。使用软件混音器（software mixer）混合多个音频轨道（或将工作卸载到硬件）。
- **`DirectOutputThread`**：将单个轨道不经过软件混音直接发送到硬件抽象层（HAL），用于压缩音频直通（passthrough）。
- **`OffloadThread`**：用于硬件卸载（offloaded）的音频解码与播放。
- **`RecordThread`**：从输入设备捕获音频。
- **`MmapThread`**：使用内存映射 I/O（memory-mapped I/O）实现超低延迟路径（AAudio MMAP 模式）。

### 12.4.3 AudioFlinger 线程模型

AudioFlinger 的线程架构是理解其设计的核心。每个音频输出设备（扬声器、耳机、蓝牙、USB）通常拥有一个或多个专用线程：

```mermaid
graph TB
    subgraph "AudioFlinger"
        direction TB
        subgraph "Output Devices"
            MT1["MixerThread<br/>Speaker"]
            MT2["MixerThread<br/>Headphones"]
            DOT["DirectOutputThread<br/>HDMI Passthrough"]
            OT["OffloadThread<br/>DSP Decode"]
            MMAP["MmapPlaybackThread<br/>AAudio MMAP"]
        end

        subgraph "Input Devices"
            RT1["RecordThread<br/>Built-in Mic"]
            RT2["RecordThread<br/>USB Mic"]
            MMAPR["MmapCaptureThread<br/>AAudio MMAP"]
        end

        PP["PatchPanel<br/>Audio Routing"]
        EC["Effect Chains<br/>Per-thread"]
    end

    MT1 --> PP
    MT2 --> PP
    DOT --> PP
    OT --> PP
    RT1 --> PP
    RT2 --> PP
    EC -.->|attached to| MT1
    EC -.->|attached to| MT2
```

**MixerThread** 是主力线程，运行在一个紧密循环中：

1. 等待下一个缓冲区周期（通常 5-20 毫秒）。
2. 从所有活跃的 `Track` 对象中拉取数据（通过共享内存环形缓冲区，ring buffers）。
3. 将所有轨道混合在一起，施加每轨道音量、声像（pan）和辅助效果。
4. 应用输出效果（均衡器、低音增强、虚拟器等）。
5. 将混合后的缓冲区写入音频硬件抽象层（Audio HAL）。

**DirectOutputThread** 对不应混合的格式（例如，发送到 HDMI 接收器进行解码的压缩音频）绕过混音器。

**OffloadThread** 将解码委托给音频数字信号处理器（DSP），允许应用处理器在播放期间休眠。这对音乐播放时的电池续航至关重要。

**MmapThread** 通过将 HAL 缓冲区直接映射到应用地址空间来提供尽可能低的延迟，消除了所有复制操作。AAudio MMAP 模式使用此路径，以服务于专业音频应用。

### 12.4.4 共享内存音频传输

AudioFlinger 使用共享内存实现零拷贝音频数据传输：

```mermaid
sequenceDiagram
    participant App as Application
    participant SM as Shared Memory Ring Buffer
    participant AF as AudioFlinger MixerThread

    App->>SM: Write audio frames
    App->>SM: Update write pointer
    Note over SM: Lock-free FIFO
    AF->>SM: Read audio frames
    AF->>SM: Update read pointer
    AF->>AF: Mix with other tracks
    AF->>AF: Write to Audio HAL
```

共享内存区域包含：

- 一个**控制块**（control block），带有读/写指针和流控标志。
- 一个用于音频数据（PCM 采样）的**循环缓冲区**（circular buffer）。
- 用于高效阻塞的流控**futex**，当缓冲区满（生产者）或空（消费者）时生效。

这种设计将 Binder 进程间通信（IPC）完全排除在音频数据路径之外。仅控制操作（启动、停止、设置音量）使用 Binder —— 实际的音频数据通过共享内存流动，内核查入极少。

### 12.4.5 交叉引用

要深入探讨 AudioFlinger 的混音管线、效果链、延迟优化和 Audio HAL 接口，请参阅**第 15 章（音频系统）**。该章节涵盖：

- 完整的音频路由模型和 `AudioPolicy` 交互。
- 共享内存环形缓冲区以及 `AudioTrack`/`AudioRecord` 协议。
- 效果处理链和 `EffectModule` 架构。
- AAudio/MMAP 低延迟路径。
- Audio HAL 版本管理（HIDL 到 AIDL 迁移）。
## 12.5 CameraService 概览

CameraService 管理所有相机硬件访问，并充当门卫（gatekeeper），确保多个应用程序能够安全地共享相机资源。

### 12.5.1 源文件位置

CameraService 源码位于：

```
frameworks/av/services/camera/libcameraservice/
```

关键文件：

| 文件 | 用途 |
|------|---------|
| `CameraService.h` / `.cpp` | 主服务，客户端管理 |
| `CameraFlashlight.h` / `.cpp` | 闪光灯/手电筒控制 |
| `CameraServiceWatchdog.h` / `.cpp` | 检测 HAL 挂起并从中恢复 |

一个有趣的新增功能是位于以下位置的**虚拟相机（virtual camera）**子系统：

```
frameworks/av/services/camera/virtualcamera/
```

它提供了基于软件的相机设备，用于测试、远程摄像头和虚拟显示。

### 12.5.2 架构概览

```mermaid
graph TB
    subgraph "Applications"
        App1[Camera App]
        App2[Video Call App]
    end

    subgraph "CameraService (cameraserver)"
        CS[CameraService]
        WD[Watchdog]
        FL[Flashlight Control]
    end

    subgraph "Camera HAL"
        Provider[ICameraProvider]
        Device[ICameraDevice]
        Session[ICameraDeviceSession]
    end

    subgraph "Virtual Camera"
        VCP[VirtualCameraProvider]
        VCD[VirtualCameraDevice]
        VCS[VirtualCameraSession]
    end

    App1 --> CS
    App2 --> CS
    CS --> Provider
    Provider --> Device
    Device --> Session
    CS --> VCP
    VCP --> VCD
    WD -.->|monitors| CS
```

CameraService 执行严格的资源仲裁：

- 一次只能有一个客户端使用相机设备（具有基于优先级的驱逐机制，用于区分前台和后台应用）。
- `CameraServiceWatchdog` 监控 HAL 响应，并在 HAL 无响应时触发恢复。
- 相机访问受 `android.permission.CAMERA` 和 AppOps 检查的限制。

### 12.5.3 客户端优先级与驱逐

CameraService 实现了一个基于优先级的驱逐系统。当高优先级的客户端请求一台已被低优先级客户端占用的相机时，低优先级客户端会被驱逐：

```mermaid
graph TD
    subgraph "Priority Levels (highest to lowest)"
        FG[Foreground Activity]
        FGS[Foreground Service]
        TOP["Top Activity<br/>visible but not focused"]
        BG[Background Process]
        IDLE[Cached/Idle Process]
    end

    FG --> FGS
    FGS --> TOP
    TOP --> BG
    BG --> IDLE
```

驱逐算法：

1. 新客户端请求一台相机。
2. CameraService 检查该相机当前是否正在使用。
3. 如果正在使用，将新客户端的优先级（基于其进程状态）与当前客户端的优先级进行比较。
4. 如果新客户端具有更高优先级，则断开旧客户端并连接新客户端。
5. 旧客户端会收到 `disconnect()` 回调，并且必须释放所有资源。

这确保了前台相机应用始终优先于后台进程，并且系统级相机访问（例如面部解锁）优先于所有用户应用。

### 12.5.4 CameraServiceWatchdog

看门狗（watchdog）监控 HAL 挂起，这是复杂相机硬件常见的故障模式：

```cpp
class CameraServiceWatchdog {
    // Monitors camera operations and triggers recovery if they exceed
    // the configured timeout (typically 10-30 seconds)
};
```

当 HAL 操作耗时过长时：

1. 看门狗会记录详细的诊断转储。
2. 它可能触发相机 HAL 重启。
3. 所有已连接的客户端都会收到断开连接通知。
4. HAL 重新初始化，客户端可以重新连接。

### 12.5.5 虚拟相机

虚拟相机子系统（`frameworks/av/services/camera/virtualcamera/`）提供了软件实现的相机设备。关键组件：

| 类 | 用途 |
|-------|---------|
| `VirtualCameraProvider` | 为虚拟相机实现 `ICameraProvider` |
| `VirtualCameraDevice` | 实现 `ICameraDevice` |
| `VirtualCameraSession` | 实现 `ICameraDeviceSession` |
| `VirtualCameraRenderThread` | 从各种来源生成相机帧 |
| `VirtualCameraStream` | 管理输出流 |

虚拟相机的来源包括：

- 屏幕捕获（用于远程桌面场景）。
- 网络流（用于 IP 摄像头或远程协作）。
- 合成内容（用于测试和开发）。
- 显示输出（用于可折叠设备的后屏摄像头）。

### 12.5.6 交叉引用

有关相机 HAL 接口、采集管线、流配置和 Camera2 API 的完整覆盖，请参阅**第 16 章（媒体与相机）**。该章节涵盖：

- `ICameraDevice` / `ICameraDeviceSession` AIDL HAL 接口。
- 请求/结果元数据处理。
- 流配置和缓冲区管理。
- 多摄像头支持和并发访问。

---
## 12.6 媒体服务（MediaService）概览

媒体子系统被拆分为多个原生服务（native service），每个服务运行在独立的进程中，并拥有受限的权限（通过 seccomp 沙盒实现）。

### 12.6.1 MediaCodecService

这是旧的编解码器服务（codec service）。其二进制文件名为 `android.hardware.media.omx@1.0-service`，仅在启动时将自身的 `argv[0]` 重命名为 `media.codec`；这是一个仅供应商可用的 32 位 HIDL HAL，负责注册 `IOmx`/`IOmxStore` 接口，因此与现代的 Codec2（C2）路径毫无关系。该服务使用 seccomp-bpf 沙盒来限制系统调用：

> `frameworks/av/services/mediacodec/main_codecservice.cpp`

```cpp
int main(int argc __unused, char** argv) {
    strcpy(argv[0], "media.codec");
    LOG(INFO) << "mediacodecservice starting";
    signal(SIGPIPE, SIG_IGN);
    SetUpMinijail(kSystemSeccompPolicyPath, kVendorSeccompPolicyPath);

    android::ProcessState::initWithDriver("/dev/vndbinder");
    android::ProcessState::self()->startThreadPool();

    ::android::hardware::configureRpcThreadpool(64, false);

    // Default codec services
    using namespace ::android::hardware::media::omx::V1_0;
    sp<IOmx> omx = new implementation::Omx();
    // ...
    ::android::hardware::joinRpcThreadpool();
}
```

关键观察点：

- 使用 `/dev/vndbinder`（供应商 binder），使其位于供应商域内。
- 配置了 64 个 RPC 线程，用于并行处理编解码器操作。
- 应用了来自 `/system/etc/seccomp_policy/` 的 minijail seccomp 策略。
- 为基于 OMX 的编解码器注册了 `IOmx` HAL 接口。

OMX 是旧式接口且已被弃用；该服务仅为了兼容旧款供应商编解码器 HAL 而存在。当前的路径是 `mediaswcodec` 二进制文件（`main_swcodecservice.cpp`，`argv[0]` 被重命名为 `media.swcodec`），它会调用 `RegisterCodecServices()` 函数，通过 12.6.3 节所述的 Codec2（C2）框架公开软件编解码器，从而将其与硬件编解码器驱动隔离开来。

### 12.6.2 MediaExtractorService

媒体提取器（media extractor）以 `media.extractor` 的身份运行，负责解析容器格式（MP4、MKV、OGG 等）并将其解复用为基本码流。与编解码器服务类似，它也运行在一个 seccomp 沙盒化进程中。

### 12.6.3 Codec2（C2）框架

现代编解码器框架是 Codec2（C2），其代码位于：

```
frameworks/av/media/codec2/
```

Codec2 用更灵活的架构取代了旧的 OMX（OpenMAX IL）接口：

```mermaid
graph LR
    MC[MediaCodec API] --> C2[Codec2 Framework]
    C2 --> C2Comp[C2Component]
    C2Comp --> HW[Hardware Codec HAL]
    C2Comp --> SW["Software Codec<br/>e.g., AOM, VPX"]

    MC --> OMX["Legacy OMX<br/>deprecated"]
    OMX --> OMXHAL[OMX HAL]
```

Codec2 提供了：

- **基于组件的架构**：每个编解码器都是一个 `C2Component`，具有明确定义的输入/输出工作队列。
- **缓冲区池管理**：高效的缓冲区分配与回收。
- **隧道化播放（Tunneled playback）**：解码器与 SurfaceFlinger 之间直接传递缓冲区，无需 CPU 拷贝。
- **多实例支持**：可同时运行多个编解码器实例。

### 12.6.4 进程隔离架构

媒体服务展现了 Android 的纵深防御（defense-in-depth）方法。每个媒体服务都运行在独立的进程中，拥有受限的权限：

```mermaid
graph TB
    subgraph "Media Processes"
        direction LR
        MC["media.codec<br/>seccomp + vndbinder"]
        ME["media.extractor<br/>seccomp + binder"]
        SWMC["media.swcodec<br/>seccomp + binder"]
        MS["mediaserver<br/>binder"]
    end

    subgraph "Isolation Measures"
        direction TB
        SEC["seccomp-bpf<br/>Syscall filtering"]
        MJ["Minijail<br/>Privilege restriction"]
        SEL["SELinux<br/>Mandatory access control"]
        NS[Namespace isolation]
    end

    MC --- SEC
    MC --- MJ
    MC --- SEL
    ME --- SEC
    ME --- MJ
    SWMC --- SEC
    SWMC --- MJ
```

这种隔离的理由如下：

- **媒体解析器（提取器）** 是恶意媒体文件的主要攻击面。精心构造的 MP4/MKV 文件可能利用解析器漏洞。将解析器运行在沙盒化进程中可以限制此类攻击的影响。
- **硬件编解码器** 与供应商特定的驱动程序交互，这些驱动可能存在自身的漏洞。使用 `/dev/vndbinder` 可以将它们与框架服务隔离开来。
- **软件编解码器** 历来是漏洞来源（例如 Stagefright）。将它们与硬件编解码器运行在不同的进程中，可以防止软件编解码器漏洞被利用来访问硬件编解码器驱动。

seccomp 策略文件将系统调用限制在所需的最小集合：

```
/system/etc/seccomp_policy/mediacodec.policy
/vendor/etc/seccomp_policy/mediacodec.policy
```

### 12.6.5 Codec2 组件生命周期

一个 Codec2 组件会经历明确定义的生命周期：

```mermaid
stateDiagram-v2
    [*] --> UNLOADED
    UNLOADED --> LOADED: create
    LOADED --> RUNNING: start
    RUNNING --> LOADED: stop
    RUNNING --> RUNNING: process
    RUNNING --> FLUSHING: flush
    FLUSHING --> RUNNING: flush complete
    LOADED --> UNLOADED: destroy
    RUNNING --> ERROR: error
    ERROR --> LOADED: reset
```

该组件从输入队列中处理工作项：

1. 客户端提交包含输入缓冲区的 `C2Work` 项。
2. 组件处理每个工作项（解码/编码）。
3. 已完成的工作项连同输出缓冲区一起返回给客户端。
4. 客户端读取输出数据并回收缓冲区。

### 12.6.6 交叉引用

有关完整的媒体管道架构，包括 `MediaCodec`、`MediaPlayer`、`MediaRecorder` 以及 Codec2 内部实现，请参阅 **第 16 章（媒体与相机）**。

---
## 12.7 installd

`installd` 是负责所有与应用安装、数据管理以及 DEX 优化（DEX optimization）相关的磁盘操作的特权守护进程（privileged daemon）。它运行在 `system_server` 自身不具备的提升权限下，为包管理操作提供了一条安全的能力提升路径。

### 12.7.1 为什么需要 installd

`system_server` 以 UID `system`（1000）身份运行，但应用数据目录由各个应用的 UID（10000 以上）所拥有。创建、修改和删除这些目录需要 root 权限或特定的能力（capabilities）。Android 不直接把这些权限授予 `system_server`，而是将文件系统操作委托给 `installd`——它以 root 身份运行，但受到受限能力和 SELinux 强制访问控制的约束。

### 12.7.2 源码布局

源码位于 `frameworks/native/cmds/installd/`：

| 文件 | 用途 |
|------|------|
| `installd.cpp` | 主入口、初始化 |
| `InstalldNativeService.h` / `.cpp` | Binder 服务实现 |
| `dexopt.h` / `.cpp` | DEX 优化（调用 dex2oat） |
| `utils.cpp` | 文件系统工具函数 |
| `CacheTracker.h` | 用于存储管理的缓存大小追踪 |
| `QuotaUtils.h` / `.cpp` | 磁盘配额管理 |
| `CrateManager.cpp` | “Crate” 存储管理 |
| `run_dex2oat.cpp` | dex2oat 进程生成 |
| `installd_constants.h` | 共享常量与标志 |
| `globals.h` | 全局路径变量 |

### 12.7.3 启动与初始化

`installd` 的 main 函数在接受 Binder 调用前会执行谨慎的初始化：

> `frameworks/native/cmds/installd/installd.cpp`

```cpp
int main(const int argc __unused, char *argv[]) {
    // Initialize before accepting binder calls
    if (!initialize_globals()) {
        exit(1);
    }
    if (!initialize_directories()) {
        exit(1);
    }
    // Drop all capabilities except the ones we need
    drop_capabilities(kCapabilities);
    // Start serving binder calls
    ...
}
```

`initialize_directories()` 函数负责处理文件系统布局的升级。它读取位于 `{android_data_dir}/misc/installd/layout_version` 的版本文件，并在布局版本变化时执行迁移操作：

```cpp
bool initialize_directories() {
    int version = read_layout_version();
    if (version == 0) {
        // First boot, initial layout
        create_directories_for_initial_layout();
        write_layout_version(LAYOUT_VERSION_CURRENT);
    } else if (version < LAYOUT_VERSION_CURRENT) {
        // Migrate from version to current
        migrate_from_version(version);
        write_layout_version(LAYOUT_VERSION_CURRENT);
    }
    return true;
}
```

### 12.7.4 InstalldNativeService 接口

`InstalldNativeService` 实现了 `IInstalld` AIDL（Android 接口定义语言，Android Interface Definition Language）接口，向 `PackageManagerService` 暴露了数十个操作：

> `frameworks/native/cmds/installd/InstalldNativeService.h`

```cpp
class InstalldNativeService : public BinderService<InstalldNativeService>,
                              public BnInstalld {
public:
    // App data operations
    binder::Status createAppData(...);
    binder::Status restoreconAppData(...);
    binder::Status migrateAppData(...);
    binder::Status clearAppData(...);
    binder::Status destroyAppData(...);

    // CE/DE storage operations
    binder::Status createUserData(...);
    binder::Status destroyUserData(...);
    binder::Status freeCache(...);

    // DEX optimization
    binder::Status dexopt(...);
    binder::Status mergeProfiles(...);
    binder::Status dumpProfiles(...);

    // Package operations
    binder::Status createOatDir(...);
    binder::Status linkFile(...);
    binder::Status moveAb(...);

    // Storage management
    binder::Status getAppSize(...);
    binder::Status getUserSize(...);
    binder::Status getExternalSize(...);

    // Quota operations
    binder::Status setQuota(...);
    binder::Status getQuota(...);
    ...
};
```

### 12.7.5 应用数据目录结构

安装应用时，`installd` 会创建如下目录结构：

```
/data/data/<package_name>/           (CE storage)
    databases/
    shared_prefs/
    code_cache/
    ...
/data/user_de/<user_id>/<package_name>/  (DE storage)
    ...
/data/misc/profiles/cur/<user_id>/<package_name>/  (current profiles)
/data/misc/profiles/ref/<package_name>/            (reference profiles)
```

CE（凭据加密，Credential Encrypted）和 DE（设备加密，Device Encrypted）存储的区分对于支持直接启动（Direct Boot）至关重要：

| 存储类型 | 可用时机 | 使用场景 |
|----------|----------|----------|
| CE | 用户解锁后 | 应用数据库、用户文件 |
| DE | 设备启动后（解锁前） | 闹钟数据、通知渠道 |

标志在 `installd_constants.h` 中定义：

```cpp
constexpr int FLAG_STORAGE_DE = 1 << 0;
constexpr int FLAG_STORAGE_CE = 1 << 1;
constexpr int FLAG_STORAGE_EXTERNAL = 1 << 2;
```

### 12.7.6 DEX 优化（dexopt）

`installd` 最重要的职责之一是调用 `dex2oat` 将 DEX 字节码编译成本地机器码。`dexopt()` 函数接受大量参数：

> `frameworks/native/cmds/installd/dexopt.h`

```cpp
int dexopt(const char* dex_path,
           uid_t uid,
           const char* package_name,
           const char* instruction_set,
           int dexopt_needed,
           const char* oat_dir,
           int dexopt_flags,
           const char* compiler_filter,
           const char* volume_uuid,
           const char* class_loader_context,
           const char* se_info,
           bool downgrade,
           int target_sdk_version,
           const char* profile_name,
           const char* dex_metadata_path,
           const char* compilation_reason,
           std::string* error_msg);
```

dex2oat 二进制文件位于 ART APEX（APEX 模块）中：

```
/apex/com.android.art/bin/dex2oat  (primary)
/apex/com.android.art/bin/dex2oat32 (32-bit)
/apex/com.android.art/bin/dex2oat64 (64-bit)
```

dexopt 标志控制编译行为：

```cpp
enum DexoptFlags {
    DEXOPT_BOOTCOMPLETE       = 1 << 0,  // Boot is complete
    DEXOPT_DEBUGGABLE         = 1 << 1,  // App is debuggable
    DEXOPT_GENERATE_DEBUG_INFO = 1 << 2, // Include debug info
    DEXOPT_GENERATE_MINI_DEBUG_INFO = 1 << 3, // Minimal debug info
    DEXOPT_FOR_RESTORE        = 1 << 4,  // Compiling during restore
    DEXOPT_STORAGE_CE         = 1 << 5,  // CE storage
    DEXOPT_STORAGE_DE         = 1 << 6,  // DE storage
    DEXOPT_IDLE_BACKGROUND_JOB = 1 << 7, // Background idle job
    DEXOPT_ENABLE_HIDDEN_API_CHECKS = 1 << 8,
    DEXOPT_GENERATE_COMPACT_DEX = 1 << 9, // Generate Compact DEX
};
```

dexopt 需求等级（dexopt needed level）决定了所需的编译类型：

```cpp
enum DexoptNeeded {
    DEXOPT_NEEDED_NONE         = 0,  // Already up to date
    DEXOPT_NEEDED_PRIMARY      = 1,  // Primary dex needs optimization
    DEXOPT_NEEDED_SECONDARY    = 2,  // Secondary dex needs optimization
    DEXOPT_NEEDED_PROFILE      = 3,  // Profile changed, recompile
    DEXOPT_NEEDED_FULL         = 4,  // Full recompilation needed
};
```

### 12.7.7 配置文件管理

`installd` 管理着用于指导性能分析引导优化（PGO，Profile-Guided Optimization）的 ART 配置文件：

1. **当前配置文件**：记录运行时哪些方法被执行的各用户配置文件（`/data/misc/profiles/cur/{userId}/{packageName}/primary.prof`）。
2. **参考配置文件**：作为 dex2oat 输入的合并后的配置文件（`/data/misc/profiles/ref/{packageName}/primary.prof`）。

`mergeProfiles()` 操作会将当前配置文件合并成参考配置文件。当合并后的配置文件表明有显著变化时，系统会调度后台 dexopt，使用更新后的配置文件数据重新编译应用。

配置文件分析的结果为以下之一：

```cpp
enum ProfileAnalysisResult {
    PROFILE_ANALYSIS_NOT_NEEDED = 0,   // No significant change
    PROFILE_ANALYSIS_OPTIMIZE = 1,     // Optimize based on profile
    PROFILE_ANALYSIS_DEGRADE = 2,      // Performance degraded
};
```

### 12.7.8 dexopt 流程

从包安装到生成优化代码的完整 dexopt 流程：

```mermaid
sequenceDiagram
    participant PMS as PackageManagerService
    participant installd
    participant dex2oat
    participant Storage

    PMS->>installd: createAppData()
    installd->>Storage: Create CE/DE directories
    PMS->>installd: dexopt(dex_path, ...)
    installd->>installd: Determine compiler filter
    installd->>dex2oat: Fork dex2oat process
    dex2oat->>dex2oat: Compile DEX → OAT
    dex2oat-->>installd: Return result
    installd-->>PMS: Return dexopt status
    PMS->>PMS: Update package state
```

编译器过滤器（compiler filter）决定了优化级别：

| 过滤器 | 行为 | 使用场景 |
|--------|------|----------|
| `verify` | 仅验证 DEX，不编译 | 首次安装（最小延迟） |
| `quicken` | 验证 + 字节码优化 | 快速安装优化 |
| `speed` | 全 AOT（预编译，Ahead-of-Time）编译 | 后台优化 |
| `speed-profile` | 仅对配置文件中的热方法进行 AOT 编译 | 体积与速度的最佳平衡 |
| `everything` | 编译所有方法 | 测试 / 基准测试 |

`dex2oat` 进程以 `installd` 子进程的形式运行。它继承了受限的能力并受到资源限制（CPU、内存）的约束。以后台作业（`DEXOPT_IDLE_BACKGROUND_JOB`）运行时，`dex2oat` 会使用更低的 CPU 优先级，并可能包含额外的调试信息。

### 12.7.9 存储管理

`installd` 跨多个卷和用户管理存储：

```mermaid
graph TD
    installd --> Volume1[Internal Volume]
    installd --> Volume2[Adoptable Volume]
    Volume1 --> User0[User 0]
    Volume1 --> User10[User 10]
    Volume2 --> User0_Ext[User 0 External]
    User0 --> App1[App 1 Data]
    User0 --> App2[App 2 Data]
    User0 --> Cache1[App Cache]
    User0 --> Odex1[DEX Opt]
```

当磁盘空间不足时会调用 `freeCache()` 方法。它会遍历应用缓存目录，并移除最近最少使用的缓存文件，直到达到目标空闲空间。`CacheTracker` 使用文件修改时间戳来决定优先清理哪些缓存。

磁盘配额通过 `QuotaUtils` 模块管理，该模块与 Linux 文件系统配额系统（当文件系统支持时）交互：

```cpp
status_t setProjectQuota(const std::string& path,
                         long softLimit,
                         long hardLimit);
```

### 12.7.10 批量操作

为了提升批量操作（例如在创建用户后为所有应用创建数据目录）的性能，`installd` 支持批量变体：

```cpp
binder::Status createAppDataBatched(
    const std::vector<CreateAppDataArgs>& args,
    std::vector<CreateAppDataResult>* results);
```

批量 API 通过在单次 IPC（进程间通信，Inter-Process Communication）调用中处理多个操作来减少 Binder 往返的开销。

### 12.7.11 SDK 沙箱数据

对于隐私沙箱（Privacy Sandbox），`installd` 为 SDK 沙箱管理隔离的数据目录：

```cpp
binder::Status createSdkSandboxData(
    const std::string& packageName,
    int userId,
    int appId,
    int sdkSandboxUid,
    int flags);
```

这些目录与主应用的数据目录相隔离，防止 SDK 访问宿主应用的私有数据。

### 12.7.12 fs-verity 支持

现代的 `installd` 支持使用 fs-verity 进行 APK 完整性验证。`createFsveritySetupAuthToken()` 和 `enableFsverity()` 方法允许 `PackageManagerService` 对已安装的 APK 文件启用基于 Merkle 树的完整性检查：

```cpp
binder::Status createFsveritySetupAuthToken(
    const std::unique_ptr<NativeHandle>& authToken);

binder::Status enableFsverity(
    const std::string& apkPath,
    const NativeHandle& authToken);
```

验证令牌（auth token）模式确保了只有打开该文件的进程才能为其启用 fs-verity，从而防止 TOCTOU（检查时间与使用时间，time-of-check-time-of-use）竞争条件。

### 12.7.13 并发控制

`installd` 使用细粒度锁来允许对不同包并发执行操作：

```cpp
std::mutex mPackageLock;
std::map<std::string, std::shared_mutex*> mPackageMutexes;
std::mutex mUserIdLock;
std::map<int, std::shared_mutex*> mUserIdLocks;
```

对不同包的操作可以并行进行，而针对同一包的操作则被串行化。`mUserIdLock` 映射为每个用户 ID 提供共享锁，允许同一用户下不同包的多个包操作并发运行。

---
## 12.8 GPU 服务（GpuService）

GpuService 管理 GPU 相关功能，包括驱动程序统计信息、内存跟踪、工作负载监控和游戏驱动程序管理。

### 12.8.1 源码布局

源码位于 `frameworks/native/services/gpuservice/`：

| 目录 | 用途 |
|-----------|---------|
| `gpustats/` | GPU 驱动程序加载统计 |
| `gpumem/` | 通过 eBPF 实现的每进程 GPU 内存跟踪 |
| `gpuwork/` | 通过 eBPF 实现的 GPU 工作负载跟踪 |
| `tracing/` | 基于 Perfetto 的 GPU 内存跟踪 |
| `feature_override/` | ANGLE 功能覆盖配置 |
| 根文件 | 主要服务实现 |

### 12.8.2 服务实现

> `frameworks/native/services/gpuservice/include/gpuservice/GpuService.h`

```cpp
class GpuService : public BnGpuService, public PriorityDumper {
public:
    static const char* const SERVICE_NAME ANDROID_API;  // "gpu"

    GpuService() ANDROID_API;

private:
    // Components
    std::shared_ptr<GpuMem> mGpuMem;
    std::shared_ptr<gpuwork::GpuWork> mGpuWork;
    std::unique_ptr<GpuStats> mGpuStats;
    std::unique_ptr<GpuMemTracer> mGpuMemTracer;
    std::mutex mLock;
    std::string mDeveloperDriverPath;
    FeatureOverrideParser mFeatureOverrideParser;
};
```

### 12.8.3 子系统

**GpuStats**

跟踪每个应用的驱动程序加载统计信息，包括：

- 驱动程序包名和版本。
- GL、Vulkan 和 ANGLE 的加载成功/失败次数。
- 每个应用的加载时间。
- Vulkan 引擎名称（用于游戏识别）。

来自 `frameworks/native/services/gpuservice/gpustats/GpuStats.cpp`：

```cpp
static void addLoadingCount(GpuStatsInfo::Driver driver, bool isDriverLoaded,
                            GpuStatsGlobalInfo* const outGlobalInfo) {
    switch (driver) {
        case GpuStatsInfo::Driver::GL:
        case GpuStatsInfo::Driver::GL_UPDATED:
            outGlobalInfo->glLoadingCount++;
            if (!isDriverLoaded) outGlobalInfo->glLoadingFailureCount++;
            break;
        case GpuStatsInfo::Driver::VULKAN:
        case GpuStatsInfo::Driver::VULKAN_UPDATED:
            outGlobalInfo->vkLoadingCount++;
            if (!isDriverLoaded) outGlobalInfo->vkLoadingFailureCount++;
            break;
        case GpuStatsInfo::Driver::ANGLE:
            outGlobalInfo->angleLoadingCount++;
            if (!isDriverLoaded) outGlobalInfo->angleLoadingFailureCount++;
            break;
        // ...
    }
}
```

此数据会报告给 statsd 用于遥测。

**GpuMem（GPU 内存跟踪）**

使用 eBPF（扩展的伯克利包过滤器）程序跟踪每个进程的 GPU 内存分配。eBPF 程序附加到 GPU 驱动程序跟踪点，并维护一个 PID 到内存使用量的映射，该映射可从用户空间读取。

```mermaid
graph TB
    subgraph "Kernel"
        TP[GPU Driver Tracepoints]
        BPF[eBPF Program]
        MAP["eBPF Map<br/>pid -> memory"]
    end

    subgraph "GpuService"
        GM[GpuMem]
        GMT[GpuMemTracer]
    end

    TP --> BPF
    BPF --> MAP
    MAP --> GM
    GM --> GMT
    GMT -->|Perfetto| Trace[Trace File]
```

**GpuWork（GPU 工作负载跟踪）**

与 GpuMem 类似，使用 eBPF 跟踪每个进程的 GPU 工作负载，包括在 GPU 上执行所花费的时间。BPF 程序头位于：

```
frameworks/native/services/gpuservice/gpuwork/bpfprogs/include/gpuwork/gpuWork.h
```

**ANGLE 集成**

GpuService 将 ANGLE（几乎原生图形层引擎）作为系统驱动程序进行管理。`toggleAngleAsSystemDriver() ` 方法设置 `persist.graphics.egl` 属性：

```cpp
void GpuService::toggleAngleAsSystemDriver(bool enabled) {
    // Permission check: only system_server allowed
    if (multiuserappid != AID_SYSTEM ||
        !PermissionCache::checkPermission(sAccessGpuServicePermission, pid, uid)) {
        ALOGE("Permission Denial: can't set persist.graphics.egl");
        return;
    }

    if (enabled) {
        android::base::SetProperty("persist.graphics.egl", sAngleGlesDriverSuffix);
    } else {
        android::base::SetProperty("persist.graphics.egl", "");
    }
}
```

**功能覆盖解析器**

解析来自以下路径的 ANGLE 功能覆盖配置：

```cpp
const std::string kConfigFilePath =
    "/system/etc/angle/feature_config_vk.binarypb";
```

这允许 OEM 根据每个应用或每台设备覆盖特定的 Vulkan/GLES 功能。

### 12.8.4 用于 GPU 监控的 eBPF 程序

GPU 服务使用 eBPF（extended Berkeley Packet Filter）程序进行内核级监控。eBPF 程序在内核中运行，可以高效地跟踪事件，而无需为每个事件进行用户-内核切换的开销。

**GPU 内存跟踪（GpuMem）**：

eBPF 程序附加到 GPU 驱动程序跟踪点，并维护一个每进程内存映射：

```mermaid
graph TB
    subgraph "Kernel Space"
        TP[gpu_mem tracepoint]
        BPF_PROG["eBPF Program:<br/>gpu_mem_total"]
        BPF_MAP["eBPF Map:<br/>gpu_mem_total_map<br/>key: pid<br/>value: bytes"]
    end

    subgraph "User Space"
        GM[GpuMem::initialize]
        READ[Read eBPF map]
        DUMP[dumpsys gpu --gpumem]
    end

    TP -->|triggers| BPF_PROG
    BPF_PROG -->|updates| BPF_MAP
    GM -->|loads program| BPF_PROG
    READ -->|reads| BPF_MAP
    READ --> DUMP
```

`GpuMem::initialize()` 方法加载 eBPF 程序并设置映射。`GpuMemTracer` 定期读取映射，并将数据导出到 Perfetto，以便在跟踪文件中可视化。

**GPU 工作负载跟踪（GpuWork）**：

类似地，GPU 工作跟踪器使用 eBPF 来监视每个进程在 GPU 上执行所花费的时间。BPF 程序头：

```
frameworks/native/services/gpuservice/gpuwork/bpfprogs/include/gpuwork/gpuWork.h
```

此数据用于：

- 功率归因：确定哪个应用在消耗 GPU 功率。
- 性能分析：识别 GPU 使用量过高的应用。
- 调试：理解 GPU 调度行为。

这两个 eBPF 程序都由受限 C 语言编译，并在服务启动时加载到内核中。它们以最小的开销运行，因为它们直接在内核上下文中执行，避免了上下文切换。

### 12.8.5 异步初始化

GpuService 异步初始化其 eBPF 子系统，以避免延迟服务注册：

```cpp
GpuService::GpuService()
      : mGpuMem(std::make_shared<GpuMem>()),
        mGpuWork(std::make_shared<gpuwork::GpuWork>()),
        mGpuStats(std::make_unique<GpuStats>()),
        mGpuMemTracer(std::make_unique<GpuMemTracer>()),
        mFeatureOverrideParser(kConfigFilePath) {

    mGpuMemAsyncInitThread = std::make_unique<std::thread>([this]() {
        mGpuMem->initialize();
        mGpuMemTracer->initialize(mGpuMem);
    });

    mGpuWorkAsyncInitThread = std::make_unique<std::thread>([this]() {
        mGpuWork->initialize();
    });
};
```

eBPF 程序加载和映射创建在专用线程上执行，使 GpuService 能够立即开始接受 Binder 调用。析构函数会 join 两个线程以确保干净关闭：

```cpp
GpuService::~GpuService() {
    mGpuMem->stop();
    mGpuWork->stop();
    mGpuWorkAsyncInitThread->join();
    mGpuMemAsyncInitThread->join();
}
```

### 12.8.6 游戏驱动程序支持

Android 通过游戏驱动程序机制支持可更新的 GPU 驱动程序。GpuService 跟踪两个驱动程序槽位：

```cpp
void dumpGameDriverInfo(std::string* result) {
    char stableGameDriver[PROPERTY_VALUE_MAX] = {};
    property_get("ro.gfx.driver.0", stableGameDriver, "unsupported");
    StringAppendF(result, "Stable Game Driver: %s\n", stableGameDriver);

    char preReleaseGameDriver[PROPERTY_VALUE_MAX] = {};
    property_get("ro.gfx.driver.1", preReleaseGameDriver, "unsupported");
    StringAppendF(result, "Pre-release Game Driver: %s\n", preReleaseGameDriver);
}
```

`setUpdatableDriverPath()` 方法允许 `system_server` 为开发目的指定一个替代的驱动程序路径。

### 12.8.7 Shell 命令

GpuService 通过 `adb shell cmd gpu` 支持 shell 命令：

| 命令 | 用途 |
|---------|---------|
| `vkjson` | 以 JSON 格式转储 Vulkan 设备属性 |
| `vkprofiles` | 打印对 Vulkan 配置文件的支持情况 |
| `featureOverrides` | 显示 ANGLE 功能覆盖 |

---
## 12.9 传感器服务

传感器服务（SensorService）管理对所有硬件和虚拟传感器的访问——加速度计、陀螺仪、磁力计、气压计、接近传感器等。

### 12.9.1 源码布局

源码位于 `frameworks/native/services/sensorservice/`：

| 文件 | 目的 |
|------|---------|
| `SensorService.h` / `.cpp` | 主服务实现 |
| `SensorDevice.h` / `.cpp` | HAL 抽象（单例） |
| `SensorEventConnection.cpp` | 每客户端连接处理 |
| `SensorDirectConnection.h` | 直接传感器通道（低延迟） |
| `ISensorHalWrapper.h` | HAL 包装接口 |
| `AidlSensorHalWrapper.h` | AIDL HAL 实现 |
| `SensorFusion.cpp` | 软件传感器融合 |
| `RotationVectorSensor.cpp` | 计算的旋转矢量 |
| `CorrectedGyroSensor.cpp` | 偏差校正的陀螺仪 |
| `OrientationSensor.cpp` | 计算的方向 |
| `LimitedAxesImuSensor.h` | 有限轴 IMU 传感器 |
| `SensorInterface.h` / `.cpp` | 抽象传感器接口 |
| `SensorRecord.h` | 每传感器激活跟踪 |
| `RecentEventLogger.h` | 最近事件历史 |
| `BatteryService.h` | 传感器电池使用跟踪 |

### 12.9.2 架构

```mermaid
graph TB
    subgraph "Applications"
        SM1["SensorManager<br/>App 1"]
        SM2["SensorManager<br/>App 2"]
    end

    subgraph "SensorService"
        SS["SensorService<br/>Thread"]
        SEC["SensorEventConnection<br/>per client"]
        SDC["SensorDirectConnection<br/>low-latency"]
        SD["SensorDevice<br/>Singleton"]
        SF[SensorFusion]
        VS["Virtual Sensors<br/>RotationVector, etc."]
    end

    subgraph "HAL"
        HW[ISensorHalWrapper]
        AIDL[AidlSensorHalWrapper]
        HIDL[HidlSensorHalWrapper]
    end

    SM1 --> SEC
    SM2 --> SEC
    SM1 --> SDC
    SEC --> SS
    SDC --> SD
    SS --> SD
    SD --> HW
    HW --> AIDL
    HW --> HIDL
    SS --> SF
    SF --> VS
```

### 12.9.3 服务启动

SensorService 使用 `BinderService` 模板进行注册：

> `frameworks/native/services/sensorservice/main_sensorservice.cpp`

```cpp
int main(int /*argc*/, char** /*argv*/) {
    signal(SIGPIPE, SIG_IGN);
    SensorService::publishAndJoinThreadPool();
    return 0;
}
```

`SensorService` 类继承自三个基类：

```cpp
class SensorService :
        public BinderService<SensorService>,
        public BnSensorServer,
        protected Thread
{
```

- **`BinderService<SensorService>`**：处理与 servicemanager 的注册。
- **`BnSensorServer`**：`ISensorServer` 的 Binder 原生实现。
- **`Thread`**：SensorService 运行自己的轮询线程。

### 12.9.4 SensorDevice 单例

`SensorDevice` 是一个与传感器 HAL 交互的单例：

> `frameworks/native/services/sensorservice/SensorDevice.cpp`

```cpp
ANDROID_SINGLETON_STATIC_INSTANCE(SensorDevice)

SensorDevice::SensorDevice() : mInHalBypassMode(false) {
    if (!connectHalService()) {
        return;
    }
    initializeSensorList();
    mIsDirectReportSupported =
        (mHalWrapper->unregisterDirectChannel(-1) != INVALID_OPERATION);
}
```

HAL 包装接口（`ISensorHalWrapper`）抽象了 AIDL 和 HIDL HAL 版本：

```cpp
class ISensorHalWrapper {
public:
    enum HalConnectionStatus {
        CONNECTED,
        DOES_NOT_EXIST,
        FAILED_TO_CONNECT,
        UNKNOWN,
    };

    virtual bool connect(SensorDeviceCallback *callback) = 0;
    virtual ssize_t poll(sensors_event_t *buffer, size_t count) = 0;
    virtual ssize_t pollFmq(sensors_event_t *buffer,
                            size_t maxNumEventsToRead) = 0;
    virtual std::vector<sensor_t> getSensorsList() = 0;
    virtual status_t activate(int32_t sensorHandle, bool enabled) = 0;
    virtual status_t batch(int32_t sensorHandle, int64_t samplingPeriodNs,
                           int64_t maxReportLatencyNs) = 0;
    virtual status_t flush(int32_t sensorHandle) = 0;
    // ...
};
```

该包装器支持两种轮询模式：

- **传统轮询**（`poll()`）：当事件可用时返回的阻塞调用。
- **快速消息队列**（`pollFmq()`）：使用共享内存 FIFO 实现更低延迟的事件传递（HAL 2.0+）。

### 12.9.5 传感器融合与虚拟传感器

SensorService 创建了多个**虚拟传感器**，它们不对应于物理硬件。这些传感器通过传感器融合算法根据物理传感器数据计算得出：

摘录自 `frameworks/native/services/sensorservice/RotationVectorSensor.cpp`：

```cpp
RotationVectorSensor::RotationVectorSensor(int mode) : mMode(mode) {
    const sensor_t sensor = {
        .name       = getSensorName(),
        .vendor     = "AOSP",
        .version    = 3,
        .handle     = getSensorToken(),
        .type       = getSensorType(),
        .maxRange   = 1,
        .resolution = 1.0f / (1<<24),
        .power      = mSensorFusion.getPowerUsage(),
        .minDelay   = mSensorFusion.getMinDelay(),
    };
    mSensor = Sensor(&sensor);
}
```

融合模式产生不同的旋转矢量：

| 模式 | 传感器类型 | 输入传感器 |
|------|-------------|---------------|
| `FUSION_9AXIS` | `ROTATION_VECTOR` | Accel + Gyro + Mag |
| `FUSION_NOMAG` | `GAME_ROTATION_VECTOR` | Accel + Gyro |
| `FUSION_NOGYRO` | `GEOMAGNETIC_ROTATION_VECTOR` | Accel + Mag |

`GyroDriftSensor` 根据传感器融合算法计算陀螺仪偏差估计，使其他组件能够纠正陀螺仪漂移。

### 12.9.6 客户端连接模型

每个注册传感器事件的客户端都会获得一个 `SensorEventConnection`：

```cpp
SensorService::SensorEventConnection::SensorEventConnection(
        const sp<SensorService>& service, uid_t uid, String8 packageName,
        bool isDataInjectionMode, const String16& opPackageName,
        const String16& attributionTag)
    : mService(service), mUid(uid), mWakeLockRefCount(0),
      mHasLooperCallbacks(false), mDead(false),
      mDataInjectionMode(isDataInjectionMode), mEventCache(nullptr),
      mCacheSize(0), mMaxCacheSize(0), /* ... */ {
    mUserId = multiuser_get_user_id(mUid);
    mChannel = new BitTube(mService->mSocketBufferSize);
}
```

事件通过 `BitTube` 对象传递——这是针对批量事件传递优化的低层套接字对。套接字缓冲区大小可配置：

```cpp
#define MAX_SOCKET_BUFFER_SIZE_BATCHED (100 * 1024)    // 100 KB
#define SOCKET_BUFFER_SIZE_NON_BATCHED (4 * 1024)      // 4 KB
```

### 12.9.7 速率限制与隐私

为了保护隐私，SensorService 对面向 Android 12 及以上版本且缺少 `HIGH_SAMPLING_RATE_SENSORS` 权限的应用限制采样率：

```cpp
// Capped at 200 Hz
#define SENSOR_SERVICE_CAPPED_SAMPLING_PERIOD_NS (5 * 1000 * 1000)
// Direct channel rate capped to NORMAL (<=110 Hz)
#define SENSOR_SERVICE_CAPPED_SAMPLING_RATE_LEVEL SENSOR_DIRECT_RATE_NORMAL
```

这可以防止应用利用高频传感器数据进行侧信道攻击（例如，从加速度计数据推断屏幕点击）。

### 12.9.8 SensorService 轮询循环

SensorService 继承自 `Thread` 并运行连续的轮询循环：

```mermaid
graph TB
    subgraph "SensorService Thread Loop"
        A[threadLoop start]
        B["SensorDevice::poll<br/>Block until events available"]
        C{Events received?}
        D[Process physical sensor events]
        E[Feed to SensorFusion]
        F[Generate virtual sensor events]
        G["Distribute to all<br/>SensorEventConnections"]
        H[Write to BitTube sockets]
        I[Track battery usage]
    end

    A --> B
    B --> C
    C -->|Yes| D
    C -->|No events / error| B
    D --> E
    E --> F
    F --> G
    G --> H
    H --> I
    I --> B
```

该循环旨在提高效率：

1. `poll()` 在内核中阻塞，直到有传感器事件可用，使用传统的阻塞读取或快速消息队列（FMQ）。
2. 事件是批处理的——HAL 可以在一次轮询返回中传递多达数百个事件。
3. 虚拟传感器处理（融合）与物理事件处理同步进行，延迟极小。
4. 向客户端的分发是批量的——一个轮询周期中的所有事件一同写入客户端套接字。

基于 FMQ 的轮询（`pollFmq()`）在 HAL 2.0+ 中是首选，因为它避免了每个轮询周期进行 Binder/HIDL 调用的开销。FMQ 是 SensorService 与 HAL 之间的共享内存环形缓冲区，并使用 eventfd 或 futex 实现轻量级的信号机制。

### 12.9.9 动态传感器支持

SensorService 支持动态传感器——这些传感器可以在运行时连接和断开（例如，USB 传感器、蓝牙传感器）：

```cpp
class ISensorHalWrapper {
public:
    class SensorDeviceCallback {
    public:
        virtual void onDynamicSensorsConnected(
            const std::vector<sensor_t>& dynamicSensorsAdded) = 0;
        virtual void onDynamicSensorsDisconnected(
            const std::vector<int32_t>& dynamicSensorHandlesRemoved) = 0;
    };
};
```

当动态传感器连接时：

1. HAL 通过回调通知 SensorDevice。
2. SensorDevice 将新传感器添加到其内部列表中。
3. SensorService 为动态传感器创建一个新的 `SensorInterface`。
4. 注册了动态传感器通知的客户端将收到通知。

### 12.9.10 运行模式

SensorService 支持多种运行模式：

```cpp
enum Mode {
    NORMAL = 0,         // Regular operation
    DATA_INJECTION = 1, // HAL accepts injected data (testing)
    RESTRICTED = 2,     // Only allowlisted apps can access sensors
    // ...
};
```

`DATA_INJECTION` 模式被 CTS 测试用来提供已知的传感器值。`RESTRICTED` 模式只允许已加入允许列表的应用（通常是 CTS）访问传感器，禁用所有其他连接。

### 12.9.11 直接传感器通道

为了实现超低延迟的传感器传递，SensorService 支持**直接通道**。事件不经过基于套接字的 `SensorEventConnection`，而是直接写入应用程序映射的共享内存区域：

```
SensorHAL -> Shared Memory (GRALLOC/ashmem) -> Application
```

这绕过了所有 SensorService 处理，为需要即时传感器数据的 VR 等应用实现了最低延迟。

---
## 12.10 servicemanager 与 dumpsys

### 12.10.1 servicemanager：基础

`servicemanager` 是第一个启动的原生服务（在 `init` 之后），也是 Android 服务基础设施的基石。所有其他服务——无论是原生服务还是 Java 服务——都依赖它进行注册和发现。

**源码位置**：`frameworks/native/cmds/servicemanager/`

| 文件 | 用途 |
|------|---------|
| `main.cpp` | 入口点，Binder 设置，事件循环 |
| `ServiceManager.h` / `.cpp` | 核心服务注册表 |
| `Access.h` / `.cpp` | SELinux 权限检查 |
| `NameUtil.h` | 服务名称解析实用工具 |

### 12.10.2 servicemanager 启动

`main.cpp` 中的启动序列是 Binder 架构的典范：

> `frameworks/native/cmds/servicemanager/main.cpp`

```cpp
int main(int argc, char** argv) {
    android::base::InitLogging(argv, android::base::KernelLogger);

    const char* driver = argc == 2 ? argv[1] : "/dev/binder";

    sp<ProcessState> ps = ProcessState::initWithDriver(driver);
    ps->setThreadPoolMaxThreadCount(0);
    ps->setCallRestriction(ProcessState::CallRestriction::FATAL_IF_NOT_ONEWAY);

    IPCThreadState::self()->disableBackgroundScheduling(true);

    sp<ServiceManager> manager =
        sp<ServiceManager>::make(std::make_unique<Access>());
    manager->setRequestingSid(true);

    if (!manager->addService("manager", manager, false,
            IServiceManager::DUMP_FLAG_PRIORITY_DEFAULT).isOk()) {
        LOG(ERROR) << "Could not self register servicemanager";
    }

    IPCThreadState::self()->setTheContextObject(manager);
    if (!ps->becomeContextManager()) {
        LOG(FATAL) << "Could not become context manager";
    }

    sp<Looper> looper = Looper::prepare(false);
    sp<BinderCallback> binderCallback = BinderCallback::setupTo(looper);
    ClientCallbackCallback::setupTo(looper, manager, binderCallback);

    if (!SetProperty("servicemanager.ready", "true")) {
        LOG(ERROR) << "Failed to set servicemanager ready property";
    }

    while(true) {
        looper->pollAll(-1);
    }

    return EXIT_FAILURE;
}
```

关键初始化步骤：

1. **`ProcessState::initWithDriver("/dev/binder")`**：打开 Binder 驱动。对于 vendor servicemanager，这里会是 `/dev/vndbinder`。

2. **`setThreadPoolMaxThreadCount(0)`**：servicemanager 使用单线程 Looper 模型，而不是线程池。所有 Binder 调用都在主线程上顺序处理。

3. **`setCallRestriction(FATAL_IF_NOT_ONEWAY)`**：由于 servicemanager 在单线程上处理所有调用，允许对其他服务进行同步（双向）调用会有死锁风险。此限制确保 servicemanager 只进行单向调用。

4. **`becomeContextManager()`**：这个特殊的 Binder ioctl（`BINDER_SET_CONTEXT_MGR`）使当前进程成为默认的 Binder 上下文管理器。任何发往句柄 0（“null”句柄）的 Binder 事务都会被路由到此进程。这就是 `defaultServiceManager()` 的工作原理——它返回一个指向句柄 0 的代理。

5. **自注册**：servicemanager 将自身注册为 `"manager"`，使得它可以像所有其他服务一样被发现。

6. **基于 Looper 的事件循环**：servicemanager 没有使用 `joinThreadPool()`，而是使用一个带有基于回调的 FD 监听的 `Looper`。这使得它也能处理用于客户端回调管理的定时器事件。

### 12.10.3 服务注册表

`ServiceManager` 类维护了三个关键数据结构：

```cpp
ServiceMap mNameToService;                     // name -> Service
ServiceCallbackMap mNameToRegistrationCallback; // name -> callbacks
ClientCallbackMap mNameToClientCallback;        // name -> client callbacks
```

`Service` 结构体存储了关于已注册服务的所有信息：

```cpp
struct Service {
    sp<IBinder> binder;       // not null
    bool allowIsolated;       // Accessible from isolated processes?
    int32_t dumpPriority;     // CRITICAL, HIGH, NORMAL, DEFAULT
    bool hasClients = false;  // Client notification state
    bool guaranteeClient = false;
    Access::CallingContext ctx; // Who registered this service
};
```

### 12.10.4 SELinux 访问控制

servicemanager 上的每个操作都受到 SELinux 策略的管控。`Access` 类封装了 SELinux 检查：

> `frameworks/native/cmds/servicemanager/Access.cpp`

```cpp
bool Access::canFind(const CallingContext& ctx, const std::string& name) {
    return actionAllowedFromLookup(ctx, name, "find");
}

bool Access::canAdd(const CallingContext& ctx, const std::string& name) {
    return actionAllowedFromLookup(ctx, name, "add");
}

bool Access::canList(const CallingContext& ctx) {
    return actionAllowed(ctx, mThisProcessContext, "list", "service_manager");
}
```

该实现从 `service_contexts` 文件中查找服务的 SELinux 上下文（Context），然后执行权限检查：

```cpp
bool Access::actionAllowedFromLookup(const CallingContext& sctx,
        const std::string& name, const char *perm) {
    char *tctx = nullptr;
    if (selabel_lookup(getSehandle(), &tctx, name.c_str(),
                       SELABEL_CTX_ANDROID_SERVICE) != 0) {
        LOG(ERROR) << "SELinux: No match for " << name
                   << " in service_contexts.";
        return false;
    }
    bool allowed = actionAllowed(sctx, tctx, perm, name);
    freecon(tctx);
    return allowed;
}
```

这套机制阻止了任意应用注册为系统服务或查询它们无权访问的服务。例如，一个不受信任的应用进程无法查找 `"installd"`，因为它的 SELinux 域（Domain）没有针对该服务上下文的 `find` 权限。

调用方的上下文是从 Binder 事务中提取的：

```cpp
Access::CallingContext Access::getCallingContext() {
    IPCThreadState* ipc = IPCThreadState::self();
    const char* callingSid = ipc->getCallingSid();
    pid_t callingPid = ipc->getCallingPid();

    return CallingContext {
        .debugPid = callingPid,
        .uid = ipc->getCallingUid(),
        .sid = callingSid ? std::string(callingSid)
                          : getPidcon(callingPid),
    };
}
```

### 12.10.5 服务注册流程

当一个服务调用 `addService()` 时，会发生以下过程：

```mermaid
sequenceDiagram
    participant Svc as New Service
    participant SM as ServiceManager
    participant SEL as SELinux
    participant CB as Registered Callbacks

    Svc->>SM: addService("name", binder, allowIsolated, priority)
    SM->>SM: getCallingContext()
    SM->>SEL: canAdd(ctx, "name")
    SEL->>SEL: selabel_lookup + selinux_check_access
    SEL-->>SM: allowed = true
    SM->>SM: mNameToService["name"] = Service{binder, ...}
    SM->>SM: binder->linkToDeath(this)
    SM->>CB: Notify all mNameToRegistrationCallback["name"]
    SM-->>Svc: Status::ok()
```

`linkToDeath()` 调用确保如果服务进程死亡，servicemanager 会收到死亡通知并从其注册表中移除该服务。通过 `registerForNotifications()` 注册了回调的客户端会在服务出现或消失时收到通知。

### 12.10.6 getService 与 addService 流程

我们来追踪注册和发现两方面的完整代码路径。

**addService 流程**：

当一个服务调用 `sm->addService("SurfaceFlinger", binder, ...)` 时，servicemanager 内部会执行以下代码路径：

```cpp
// ServiceManager.cpp (simplified)
binder::Status ServiceManager::addService(
        const std::string& name, const sp<IBinder>& binder,
        bool allowIsolated, int32_t dumpPriority) {
    auto ctx = mAccess->getCallingContext();

    // 1. Validate the service name
    std::optional<std::string> accessor;
    auto status = canAddService(ctx, name, &accessor);
    if (!status.isOk()) return status;

    // 2. Check Binder stability
    // Only stable services can be registered

    // 3. Store in the service map
    mNameToService[name] = Service {
        .binder = binder,
        .allowIsolated = allowIsolated,
        .dumpPriority = dumpPriority,
        .ctx = ctx,
    };

    // 4. Register for death notifications
    binder->linkToDeath(sp<ServiceManager>::fromExisting(this));

    // 5. Notify waiting clients
    auto it = mNameToRegistrationCallback.find(name);
    if (it != mNameToRegistrationCallback.end()) {
        for (const auto& cb : it->second) {
            cb->onRegistration(name, binder);
        }
    }

    return Status::ok();
}
```

**getService 流程**：

当客户端调用 `sm->getService("SurfaceFlinger")` 时：

```cpp
binder::Status ServiceManager::getService(
        const std::string& name, sp<IBinder>* outBinder) {
    *outBinder = tryGetService(name, true /* startIfNotFound */).binder;
    return Status::ok();
}

Service ServiceManager::tryGetService(const std::string& name,
                                       bool startIfNotFound) {
    auto ctx = mAccess->getCallingContext();

    // 1. SELinux permission check
    std::optional<std::string> accessor;
    if (!canFindService(ctx, name, &accessor).isOk()) {
        return {};
    }

    // 2. Look up in the service map
    auto it = mNameToService.find(name);
    if (it != mNameToService.end()) {
        return it->second;
    }

    // 3. If not found and startIfNotFound, try to start it
    if (startIfNotFound) {
        tryStartService(ctx, name);
    }

    return {};
}
```

`tryStartService()` 方法设置一个系统属性（`ctl.interface_start`），触发 `init` 启动该服务：

```cpp
void ServiceManager::tryStartService(
        const Access::CallingContext& ctx,
        const std::string& name) {
    // ... property-based service start
    android::base::SetProperty("ctl.interface_start",
                               "aidl/" + name);
}
```

这就是“惰性服务（Lazy Service）”机制：HAL 服务仅在首次被请求时才启动，从而减少启动时间和内存占用。

### 12.10.7 VINTF 集成

对于非 vendor 的 servicemanager，`isDeclared()` 方法会检查服务是否在 VINTF（供应商接口，Vendor Interface）清单中声明：

```cpp
binder::Status ServiceManager::isDeclared(const std::string& name,
                                          bool* outReturn) {
    // ... checks VINTF manifest for the service name
}
```

这在启动过程中用于验证所有必需的 HAL 服务都已声明并最终会被注册。`getDeclaredInstances()` 方法返回特定 HAL 接口的所有已声明实例。

### 12.10.8 客户端回调机制

servicemanager 提供了一种通知机制，使服务可以跟踪自己是否还有活跃的客户端：

```cpp
binder::Status registerClientCallback(const std::string& name,
                                      const sp<IBinder>& service,
                                      const sp<IClientCallback>& cb);
```

一个定时器每 5 秒触发一次，用于检查客户端引用计数：

```cpp
// From main.cpp
itimerspec timespec {
    .it_interval = { .tv_sec = 5, .tv_nsec = 0, },
    .it_value = { .tv_sec = 5, .tv_nsec = 0, },
};
```

当引用计数降至零（不再有客户端）时，回调会通知服务，服务随后可以决定停止或进入空闲状态。

### 12.10.9 tryUnregisterService 方法

服务可以主动取消注册自己。当一个服务确定自己不再需要时会使用此方法：

```cpp
binder::Status tryUnregisterService(const std::string& name,
                                     const sp<IBinder>& binder);
```

该方法仅在以下情况下成功：

1. 调用方是注册该服务的同一个进程。
2. 该服务没有剩余的客户端（或者 `hasClients` 标志指示所有客户端都已被通知）。

这是“惰性服务”模式的一部分：HAL 服务在首次请求时启动，服务客户端，然后在所有客户端断开连接后取消注册。服务进程随后可以退出，释放内存和 CPU 资源。

### 12.10.10 服务调试信息

`getServiceDebugInfo()` 方法返回所有已注册服务的详细信息：

```cpp
binder::Status getServiceDebugInfo(
    std::vector<ServiceDebugInfo>* outReturn);
```

每个 `ServiceDebugInfo` 条目包含：

- 服务名称
- 宿主进程的 PID
- 服务是否存活
- 服务是否有客户端

系统监控工具和 `bugreport` 使用这些信息来提供服务生态系统的快照。

### 12.10.11 Perfetto 跟踪集成

系统 servicemanager（而非 vendor servicemanager）集成了 Perfetto，用于跟踪服务注册和查找事件：

```cpp
#if !defined(VENDORSERVICEMANAGER) && !defined(__ANDROID_RECOVERY__)
#define PERFETTO_SM_CATEGORIES(C) \
    C(servicemanager, "servicemanager", "Service Manager category")
PERFETTO_TE_CATEGORIES_DECLARE(PERFETTO_SM_CATEGORIES);
#endif
```

这使开发者可以在 Perfetto 跟踪中查看服务注册和查找事件，有助于诊断启动时的性能问题（例如，某个服务启动时间过长是因为它所依赖的 HAL 注册很慢）。

### 12.10.12 dumpsys：诊断瑞士军刀

`dumpsys` 是用于查询系统服务状态的命令行工具。它位于 `frameworks/native/cmds/dumpsys/`。

**用法**：

```bash
# Dump all services
adb shell dumpsys

# Dump a specific service
adb shell dumpsys SurfaceFlinger

# List all registered services
adb shell dumpsys -l

# Dump with priority filter
adb shell dumpsys --priority CRITICAL

# Dump with timeout
adb shell dumpsys -t 30 SurfaceFlinger

# Dump PID of service host process
adb shell dumpsys --pid SurfaceFlinger

# Dump thread usage
adb shell dumpsys --thread SurfaceFlinger

# Dump client PIDs
adb shell dumpsys --clients SurfaceFlinger

# Dump binder stability info
adb shell dumpsys --stability SurfaceFlinger

# Skip certain services
adb shell dumpsys --skip SurfaceFlinger,input
```

### 12.10.13 dumpsys 实现

`Dumpsys` 类封装了 `IServiceManager` 接口：

> `frameworks/native/cmds/dumpsys/dumpsys.h`

```cpp
class Dumpsys {
public:
    explicit Dumpsys(android::IServiceManager* sm) : sm_(sm) {}

    int main(int argc, char* const argv[]);

    enum Type {
        TYPE_DUMP = 0x1,
        TYPE_PID = 0x2,
        TYPE_STABILITY = 0x4,
        TYPE_THREAD = 0x8,
        TYPE_CLIENTS = 0x10,
    };

    // ...
};
```

dump 机制的工作原理如下：

1. 调用 `sm_->listServices()` 获取所有已注册的服务。
2. 对每个服务，调用 `sm_->checkService()` 获取 `IBinder`。
3. 生成一个线程，在该线程中调用服务上的 `service->dump(fd, args)`。
4. 从一个管道读取输出，并设置一个可配置的超时时间（默认 10 秒）。
5. 将输出写入 stdout，并附上节标题和耗时信息。

带有超时的多线程 dump 至关重要，因为 `dump()` 调用会进入服务进程并可能挂起：

```cpp
status_t Dumpsys::startDumpThread(int dumpTypeFlags,
        const String16& serviceName, const Vector<String16>& args) {
    sp<IBinder> service = sm_->checkService(serviceName);
    if (service == nullptr) {
        std::cerr << "Can't find service: " << serviceName << std::endl;
        return NAME_NOT_FOUND;
    }

    int sfd[2];
    if (pipe(sfd) != 0) { /* error handling */ }

    redirectFd_ = unique_fd(sfd[0]);
    unique_fd remote_end(sfd[1]);

    // dump blocks until completion, so spawn a thread..
    activeThread_ = std::thread([=, remote_end{std::move(remote_end)}]() {
        if (dumpTypeFlags & TYPE_DUMP) {
            status_t err = service->dump(remote_end.get(), args);
            reportDumpError(serviceName, err, "dumping");
        }
        // ... other dump types
    });
    return OK;
}
```

### 12.10.14 基于优先级的 Dump

服务在调用 `addService()` 时会注册一个 dump 优先级：

```cpp
sm->addService(name, binder, allowIsolated, dumpPriority);
```

优先级级别如下：

| 优先级 | 标志 | 用途 |
|----------|------|-----|
| `DUMP_FLAG_PRIORITY_CRITICAL` | 关键系统状态 | 在错误报告中优先处理 |
| `DUMP_FLAG_PRIORITY_HIGH` | 重要但不关键 | 在报告中排第二位 |
| `DUMP_FLAG_PRIORITY_NORMAL` | 标准服务 | dump 输出的主体 |
| `DUMP_FLAG_PRIORITY_DEFAULT` | 未指定优先级 | 同 NORMAL |

`PriorityDumper` 辅助类（被 SurfaceFlinger、GpuService 等使用）根据优先级参数将 dump 请求路由到合适的处理程序：

```cpp
status_t dumpCritical(int fd, const Vector<String16>& args, bool asProto);
status_t dumpHigh(int fd, const Vector<String16>& args, bool asProto);
status_t dumpNormal(int fd, const Vector<String16>& args, bool asProto);
status_t dumpAll(int fd, const Vector<String16>& args, bool asProto);
```

这使得 `bugreport` 等工具可以先收集关键信息（在超时之前），然后再收集非关键信息。

### 12.10.15 dumpsys 超时机制

超时处理值得特别关注，因为如果服务死锁，服务 dump 可能会挂起：

```cpp
status_t Dumpsys::writeDump(int fd, const String16& serviceName,
        std::chrono::milliseconds timeout, bool asProto,
        std::chrono::duration<double>& elapsedDuration,
        size_t& bytesWritten) const {
    // ...
    struct pollfd pfd = {.fd = serviceDumpFd, .events = POLLIN};

    while (true) {
        auto time_left_ms = [end]() {
            auto now = std::chrono::steady_clock::now();
            auto diff = std::chrono::duration_cast<
                std::chrono::milliseconds>(end - now);
            return std::max(diff.count(), 0LL);
        };

        int rc = TEMP_FAILURE_RETRY(poll(&pfd, 1, time_left_ms()));
        if (rc == 0 || time_left_ms() == 0) {
            status = TIMED_OUT;
            break;
        }

        char buf[4096];
        rc = TEMP_FAILURE_RETRY(read(redirectFd_.get(), buf, sizeof(buf)));
        // ... write to output
    }
}
```

该机制的工作原理如下：

1. dump 在一个单独的线程中运行，该线程向管道的一端写入。
2. 主线程使用 `poll()` 从管道的另一端读取。
3. 如果 `poll()` 超时（默认 10 秒），则放弃此次 dump。
4. dump 线程被分离（detached，不 join），以避免无限期阻塞。

当发生超时时，dumpsys 会输出：

```
*** SERVICE 'SurfaceFlinger' DUMP TIMEOUT (10000ms) EXPIRED ***
```

这可以防止一个挂起的服务阻塞整个 `bugreport` 收集过程。

### 12.10.16 dumpsys 的其他 Dump 类型

除了标准的 `dump()` 调用之外，dumpsys 还可以提取其他信息：

```cpp
enum Type {
    TYPE_DUMP = 0x1,       // Call service->dump()
    TYPE_PID = 0x2,        // Get host process PID
    TYPE_STABILITY = 0x4,  // Binder stability information
    TYPE_THREAD = 0x8,     // Thread pool usage
    TYPE_CLIENTS = 0x10,   // Client process PIDs
};
```

**线程 dump** 在诊断线程池耗尽时特别有用：

```cpp
static status_t dumpThreadsToFd(const sp<IBinder>& service,
                                 const unique_fd& fd) {
    pid_t pid;
    service->getDebugPid(&pid);
    BinderPidInfo pidInfo;
    getBinderPidInfo(BinderDebugContext::BINDER, pid, &pidInfo);
    WriteStringToFd("Threads in use: " +
        std::to_string(pidInfo.threadUsage) + "/" +
        std::to_string(pidInfo.threadCount) + "\n", fd.get());
    return OK;
}
```

**客户端 dump** 显示哪些进程连接到了某个服务：

```cpp
static status_t dumpClientsToFd(const sp<IBinder>& service,
                                 const unique_fd& fd) {
    // ... uses Binder debug interface to find client PIDs
    WriteStringToFd("Client PIDs: " +
        ::android::base::Join(pids, ", ") + "\n", fd.get());
    return OK;
}
```

### 12.10.17 服务名称约定

服务名称遵循特定的约定，并由 `NameUtil.h` 验证：

> `frameworks/native/cmds/servicemanager/NameUtil.h`

```cpp
struct NativeName {
    std::string package;
    std::string instance;

    // Parse {package}/{instance}
    static bool fill(std::string_view name, NativeName* nname) {
        size_t slash = name.find('/');
        if (slash == std::string_view::npos) return false;
        if (name.find('/', slash + 1) != std::string_view::npos) return false;
        if (slash == 0 || slash + 1 == name.size()) return false;
        if (name.rfind('.', slash) != std::string_view::npos) return false;
        nname->package = name.substr(0, slash);
        nname->instance = name.substr(slash + 1);
        return true;
    }
};
```

AIDL HAL 服务使用 `{包名}/{实例}` 格式（例如 `android.hardware.sensors.ISensors/default`），而框架服务则使用简单的名称（例如 `SurfaceFlinger`、`installd`、`gpu`）。

---
## 12.11 Android 17 中的原生服务

原生服务架构已趋成熟，因此 Android 17 的大多数变动属于渐进式改进，而非新增顶层服务。本节汇总了上文提及的各项服务中的改动。每一项均以 `android-16.0.0_r4` 基线为参照进行差异比较，因此这里的所有内容均为 17 相对 16 新增的部分。

### 12.11.1 installd：私有计算核心数据目录

本章所涉仓库中最大的一项单体改动是 `installd`（安装守护进程）获得了对 **私有计算核心（Private Compute Core，PCC）** 数据目录的原生支持。PCC 是承载隐私敏感推理的隔离片上计算环境（与 Android Private Compute Core / AICore 技术栈同属一族）。在 17 中，`PackageManagerService` 可以请求 `installd` 为某个软件包（package）设置第二套隔离数据目录，与软件包的常规应用数据目录相互独立。

这些目录复用软件包名并添加固定后缀：

> `frameworks/native/cmds/installd/installd_constants.h`

```cpp
constexpr const char* kPccDataSuffix = "-pcc";
```

因此软件包 `com.example.app` 会获得诸如 `/data/user/{userId}/com.example.app-pcc/`（CE）和 `/data/user_de/{userId}/com.example.app-pcc/`（DE）的 PCC 目录，其属主为由 `PackageManagerService` 提供的一个独立 PCC UID。PCC 目录遵循与普通应用数据相同的 CE/DE 分离策略（12.7.5），因此隐私敏感状态可按需在设备加密（Direct Boot 时可用）或凭据加密（凭据加密）状态下存储。

`IInstalld` AIDL 接口得到扩展，以携带 PCC 身份信息。创建/清除/销毁操作现在通过参数传递 PCC UID 和 inode：

> `frameworks/native/cmds/installd/binder/android/os/CreateAppDataArgs.aidl`

```aidl
int pccId;
int previousPccId;
```

> `frameworks/native/cmds/installd/InstalldNativeService.h`

```cpp
binder::Status clearAppData(const std::optional<std::string>& uuid,
                            const std::string& packageName, int32_t userId, int32_t flags,
                            int64_t ceDataInode, int64_t pccCeDataInode);
binder::Status destroyAppData(const std::optional<std::string>& uuid,
                              const std::string& packageName, int32_t userId, int32_t flags,
                              int64_t ceDataInode, int64_t pccCeDataInode);
binder::Status destroyPccData(const std::optional<std::string>& uuid,
                              const std::string& packageName, int32_t userId, int32_t flags,
                              int64_t ceDataInode);
```

根据 `InstalldNativeService.cpp` 中的实现，其行为如下：

- **`createAppData`**：当 `CreateAppDataArgs` 中提供了有效 PCC UID 时，创建 `{pkg}-pcc` CE 和 DE 目录；若 PCC UID 无效（软件包不再需要 PCC），则移除任何已存在的 `{pkg}-pcc` 目录。
- **`clearAppData`**：清除 `{pkg}-pcc` 目录的内容。
- **`destroyAppData`**（以及专用的 `destroyPccData`）：删除这些目录。

整个特性由 `android.app.privatecompute.flags.enable_pcc_framework_support` 这个 aconfig 标志开关控制。

还新增了一对相关操作 `moveAppDataPath()` 和 `copyAppDataPath()`，用于在应用目录之间移动或复制数据（在数据迁入或迁出 PCC 目录时使用）：

> `frameworks/native/cmds/installd/InstalldNativeService.h`

```cpp
binder::Status copyAppDataPath(const std::optional<std::string>& uuid,
                               const std::string& fromPath, const std::string& toPath,
                               int32_t userId, int32_t appId, const std::string& seInfo,
                               int32_t flags, int32_t callerUid,
                               const android::sp<IAppDataOperationCallback>& callback);
binder::Status moveAppDataPath(const std::optional<std::string>& uuid,
                               const std::string& fromPath, const std::string& toPath,
                               int32_t userId, int32_t appId, const std::string& seInfo,
                               int32_t flags, int32_t callerUid,
                               const android::sp<IAppDataOperationCallback>& callback);
```

其实现有意基于操作打开文件描述符的 `*at()` 系列系统调用，而非 `std::filesystem`，专门用于避免 TOCTOU 攻击：一个经检查不为符号链接的路径可能在操作过程中被替换，而通过文件描述符进行操作可将操作锁定在已验证的 inode 上。这些方法自身强制实施的唯一结构限制是：源路径和目标路径都必须位于 CE 或 DE 应用数据根目录之下；更上层的策略由调用者负责。

`installd` 在 17 中还加强了存储卫生措施：现在会验证应用数据操作中的源属主，将 inode 配额设置限制为应用 UID，并默认禁用硬 inode 配额。这些是对 12.7.9 中所述配额及属主处理机制的纵深防御修复，而非新增 API。

### 12.11.2 InputFlinger：InteractionReporter 阶段

输入管线（12.3.2）在指标收集器与分发器之间新增了一个监听器阶段。17 中的 `frameworks/native/services/inputflinger/InputManager.cpp` 内 `InputListener` 流程变为：

```
InputReader
  -> UnwantedInteractionBlocker
  -> InputFilter
  -> PointerChoreographer
  -> InputProcessor
  -> InputDeviceMetricsCollector
  -> InteractionReporter
  -> InputDispatcher
```

`InteractionReporter`（位于 `frameworks/native/services/inputflinger/InteractionReporter.cpp`，在 `Android.bp` 第 93 行列出）观察事件流，并向感兴趣的系统组件报告用户交互信号——例如，将交互提供程序与注意力服务（attention service）的唤醒 API 关联起来，从而使注意力感知特性保持活跃。它是一个纯粹的观察者：作为 `TracedInputListener` 位于管线中，并将每个事件原样转发给分发器，因此不会对事件路由引入任何行为变化。

相应地，`InputManager` 将其作为一个专用成员持有：

> `frameworks/native/services/inputflinger/InputManager.h`

```cpp
std::unique_ptr<InteractionReporterInterface> mInteractionReporter;
```

### 12.11.3 SensorService：挂起冻结客户端

17 中的 SensorService 停止向进程被**冻结**（由框架通过 freezer cgroup 冻结的缓存应用）的客户端发送传感器事件。此前，一个被冻结客户端的 `SensorEventConnection` 会保持其传感器处于活动状态，白白浪费电量产生该应用无法消费的事件。

该机制挂钩 Binder 的冻结状态通知。SensorService 为每个连接记录客户端 PID，并注册一个 `ClientStateRecipient`，它同时实现了针对该客户端的死亡通知接收和冻结状态回调：

> `frameworks/native/services/sensorservice/SensorService.h`

```cpp
class ClientStateRecipient : public IBinder::DeathRecipient,
                             public IBinder::FrozenStateChangeCallback {
    // ...
    bool isFrozen() const { /* ... */ return mIsFrozen; }
};
```

当客户端进程被冻结时，`onStateChanged()` 触发，对应的传感器连接会以专用原因（`DISABLED_REASON_PID_FROZEN`，定义于 `SensorDevice.h`）被禁用，暂停事件传递；当进程解冻时，连接重新启用。该特性由 `android.hardware.flags.suspend_sensor_event_delivery_on_frozen_pid` 开关控制。

SensorService 在 17 中还加入了**按传感器活跃时间跟踪**功能：旧的按连接 `FlushInfo` 被重构为 `SensorConnectionRecord`，一个新的 `UsageStats` 结构体现在跟踪每个传感器的激活时间和总活跃时长，并计入 UID 空闲挂起。这些信息体现在 `dumpsys sensorservice` 输出中，并为平台的功耗归因机制提供数据。

### 12.11.4 SurfaceFlinger：带裁剪的镜像、显示 LUT 和内容过滤

SurfaceFlinger 内部的 `mirrorLayer()` 新增了裁剪句柄，可将镜像表面裁剪到源表面的某个子区域，而非镜像整个图层子树：

> `frameworks/native/services/surfaceflinger/SurfaceFlinger.h`

```cpp
status_t mirrorLayer(const LayerCreationArgs& args, const sp<IBinder>& mirrorFromHandle,
                     const sp<IBinder>& stopAtHandle, const sp<IBinder>& cropByHandle,
                     gui::CreateSurfaceResult& outResult);
```

在 16 中，该方法仅接受 `mirrorFromHandle` 和 `stopAtHandle`；`cropByHandle` 参数是 17 新增。

在色彩管理方面（12.2.15），17 推进了逐层**显示查找表（Display LUT）**功能：图层可选择启用 LUT，由其绘制状态中的 `useLuts` 标志跟踪，SurfaceFlinger 可从 **SMPTE ST 2094-50** 动态色调映射元数据生成 LUT。合成路径和 `dumpsys SurfaceFlinger` 现在会记录应用提供的 LUT、生成的 LUT 以及 2094-50 元数据，有助于诊断 HDR 色调映射决策。

另外两个标志值得关注，因为它们影响前文已涵盖的行为：

- **`virtual_display_content_filtering`**（命名空间 `window_surfaces`）允许 SurfaceFlinger 过滤虚拟显示器允许捕获的内容，增强安全应用抵御通过虚拟显示器未经授权的捕获。
- **`synced_resolution_switch`**（命名空间 `core_graphics`）将显示器分辨率模式切换与帧缓冲区大小调整同步。SurfaceFlinger 仅在启动完成后才应用它：

> `frameworks/native/services/surfaceflinger/SurfaceFlinger.h`

```cpp
bool shouldSyncResolutionSwitch() const {
    return FlagManager::getInstance().synced_resolution_switch() &&
            mBootStage == BootStage::FINISHED;
}
```

这些标志位于 `surfaceflinger_flags_new.aconfig` 中，该文件是尚未合并到长期存在的 `surfaceflinger_flags.aconfig` 中的标志暂存文件。

### 12.11.5 servicemanager、dumpsys 和 GpuService 改进

**servicemanager：隔离应用现在可以等待懒加载服务。** 早期版本直接以 `EX_SECURITY` 拒绝来自隔离应用进程的 `registerForNotifications()`，这破坏了隔离客户端（如 AICore）尝试联系懒加载服务时对 `AServiceManager_waitForService()` 的调用。在 17 中，`servicemanager` 允许隔离应用注册通知，并将安全决策推迟到注册时。新增的 `RegistrationCallback` 结构记录等待客户端的 UID，而 `tryStartService()` 和 `addService()` 在触发任何回调之前会查询服务的 `allowIsolated` 标志。若某服务注册时带有 `allowIsolated=false`，则对隔离客户端的通知会被静默丢弃，因此不会暴露任何受限服务。最终效果是：隔离客户端现在可以成功等待并连接到选择允许隔离访问的懒加载服务，而不会泄露不提供的服务。

> `frameworks/native/cmds/servicemanager/ServiceManager.cpp`

**dumpsys：`-w` 等待懒加载服务。** `dumpsys` 新增了 `-w` 标志，与 `cmd -w` 相呼应。使用该标志时，`dumpsys` 会无限期等待懒加载（按需）服务就绪后再进行转储，而不是在服务尚未注册时快速失败：

> `frameworks/native/cmds/dumpsys/dumpsys.cpp`

```
-w: wait for service indefinitely to be ready before dumping
```

这与 12.10.9 描述的懒加载服务生命周期自然搭配：一个仅在需要时启动的服务现在可以无竞态地用 `dumpsys -w <service>` 进行转储，而无需与其首个客户端抢跑。

**GpuService：笔记本电脑上的 GPU 工作跟踪。** eBPF GPU 工作跟踪器（12.8.4）在笔记本电脑形态上不再硬性要求 `power/gpu_work_period` 内核跟踪点，因为该跟踪点可能缺失。GpuService 还将其 BPF 映射表改为 `BpfMap::init`（而非构建时创建），以便优雅处理加载失败而非中止，并移除了一个过时的 ANGLE `angle_feature_overrides` 标志引用。这些是对监控子系统的健壮性改进；12.8 中所描述的 GpuStats、GpuMem、GpuWork 以及 ANGLE-as-system-driver 特性在其他方面保持不变。
## 12.12 动手实践

本节提供动手练习，帮助你探索本章所涉及的原生服务（native services）。

### 12.12.1 概述

以下练习设计用于可通过 `adb` 访问的开发设备或模拟器。部分练习需要 `root` 权限（在 `userdebug` 或 `eng` 版本上可用）。每个练习都建立在章节概念之上，从简单观察逐步过渡到主动实验。

### 练习 1：列出所有运行中的服务

连接设备或模拟器并列出所有已注册的服务：

```bash
# List all services registered with servicemanager
adb shell service list

# List with dumpsys (shows running status)
adb shell dumpsys -l

# Count the total number of services
adb shell service list | wc -l
```

你通常会看到 150-200 个已注册的服务。注意原生服务（名称简洁，如 `SurfaceFlinger`、`gpu`、`installd`）与 Java 服务（名称如 `activity`、`window`、`package`）混合排列。

### 练习 2：探索 SurfaceFlinger 状态

```bash
# Full SurfaceFlinger dump
adb shell dumpsys SurfaceFlinger

# Look for specific information
adb shell dumpsys SurfaceFlinger | grep "Display"
adb shell dumpsys SurfaceFlinger | grep "VSYNC"
adb shell dumpsys SurfaceFlinger | grep "Layer"

# Count visible layers
adb shell dumpsys SurfaceFlinger --list
```

在转储输出中，寻找以下信息：

- **显示配置（Display configuration）**：分辨率、刷新率、色彩模式。
- **图层列表（Layer list）**：当前提交给合成的所有表面。
- **合成类型（Composition type）**：哪些图层是 DEVICE（硬件覆盖层），哪些是 CLIENT（GPU 合成）。
- **VSYNC 信息**：预测的 VSYNC 时间戳和调度参数。
- **帧统计**：丢失帧数、卡顿计数、合成耗时。

### 练习 3：监控输入事件

```bash
# Watch raw input events
adb shell getevent -lt

# Watch interpreted input events (requires root)
adb shell dumpsys input

# Look for input devices
adb shell dumpsys input | grep "Device"
```

在 `getevent` 运行时触摸屏幕，观察以下事件：

1. `EV_ABS ABS_MT_TRACKING_ID` -- 触摸开始（分配追踪 ID）。
2. `EV_ABS ABS_MT_POSITION_X/Y` -- 触摸坐标。
3. `EV_ABS ABS_MT_PRESSURE` -- 触摸压力。
4. `EV_SYN SYN_REPORT` -- 事件包结束。
5. `EV_ABS ABS_MT_TRACKING_ID ffffffff` -- 触摸结束（追踪 ID 为 -1）。

### 练习 4：检查 installd 操作

```bash
# Watch installd operations in real time
adb logcat -s installd

# Dump installd state
adb shell dumpsys installd

# Check app data directories (requires root)
adb shell ls -la /data/user/0/com.android.settings/
adb shell ls -la /data/user_de/0/com.android.settings/
```

在安装新应用时观察 `logcat`，查看 `createAppData`、`dexopt` 以及配置文件设置操作。

### 练习 5：GPU 服务诊断

```bash
# Dump GPU service state
adb shell dumpsys gpu

# Get Vulkan device properties
adb shell cmd gpu vkjson

# Check Vulkan profile support
adb shell cmd gpu vkprofiles

# View GPU memory usage (if available)
adb shell dumpsys gpu --gpumem

# View GPU driver statistics
adb shell dumpsys gpu --gpustats
```

### 练习 6：传感器服务探索

```bash
# Dump all sensor information
adb shell dumpsys sensorservice

# Look for virtual sensors
adb shell dumpsys sensorservice | grep "AOSP"

# Watch sensor registrations
adb shell dumpsys sensorservice | grep "Connection"
```

在输出中，识别：

- **物理传感器（Physical sensors）**：带有供应商名称的硬件传感器。
- **虚拟传感器（Virtual sensors）**：AOSP 提供的融合传感器（旋转向量、游戏旋转向量等）。
- **活跃连接（Active connections）**：哪些应用当前正在接收传感器数据以及接收速率。

### 练习 7：servicemanager 内部机制

```bash
# Dump servicemanager state
adb shell dumpsys -t 5 manager

# Check if a specific service is registered
adb shell service check SurfaceFlinger
adb shell service check installd

# View service debug info
adb shell cmd -w servicemanager getServiceDebugInfo
```

### 练习 8：端到端跟踪一次 Binder 调用

使用 Perfetto 跟踪一次完整的 Binder 事务：

```bash
# Record a 5-second trace with Binder and scheduling info
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/native-services.perfetto-trace \
  <<EOF
buffers: {
    size_kb: 63488
    fill_policy: DISCARD
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "binder/binder_transaction"
            ftrace_events: "binder/binder_transaction_received"
        }
    }
}
duration_ms: 5000
EOF

# Pull and analyze in the Perfetto UI
adb pull /data/misc/perfetto-traces/native-services.perfetto-trace
```

在 Perfetto UI（https://ui.perfetto.dev）中打开跟踪文件，查找：

- 应用程序进程与原生服务之间的 Binder 事务。
- SurfaceFlinger 合成周期的线程调度情况。
- VSYNC 时序关系。

### 练习 9：构建并修改原生服务

为了理解构建系统集成，尝试修改一个简单的原生服务：

```bash
# Navigate to the GPU service
cd $AOSP_ROOT/frameworks/native/services/gpuservice/

# Edit main_gpuservice.cpp - add a log message at startup
# Before sm->addService(...), add:
# ALOGI("GpuService starting - custom build");

# Build just the GPU service module
cd $AOSP_ROOT
m gpuservice

# The output binary will be at:
# out/target/product/<device>/system/bin/gpuservice
```

### 练习 10：观察 SurfaceFlinger 合成类型

```bash
# Dump SurfaceFlinger layer state
adb shell dumpsys SurfaceFlinger --list

# Get detailed composition information
adb shell dumpsys SurfaceFlinger | grep -A5 "Composition type"

# Watch composition type changes in real-time with systrace
adb shell atrace --list_categories | grep gfx
```

打开一个视频播放器，同时观察 SurfaceFlinger 转储。注意：

- 视频表面通常以 `DEVICE`（硬件覆盖层）方式合成，以避免 GPU 拷贝视频帧。
- UI 覆盖层（播放按钮、进度条）如果混合模式复杂，可能会以 `CLIENT`（GPU）方式合成。
- 状态栏和导航栏是独立图层，具有各自的合成类型。

### 练习 11：探索输入流水线延迟

```bash
# Enable input event tracing
adb shell atrace -c input -b 32768 -t 5 > /tmp/input-trace.txt

# Or use Perfetto for more detailed analysis
cat > /tmp/input_trace_config.txt << 'EOF'
buffers { size_kb: 32768 fill_policy: DISCARD }
data_sources {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "input/input_event"
            ftrace_events: "sched/sched_switch"
            ftrace_events: "sched/sched_wakeup"
        }
    }
}
duration_ms: 5000
EOF

adb push /tmp/input_trace_config.txt /data/local/tmp/
adb shell perfetto -c /data/local/tmp/input_trace_config.txt \
    -o /data/misc/perfetto-traces/input.perfetto-trace
adb pull /data/misc/perfetto-traces/input.perfetto-trace
```

在跟踪捕获期间触摸屏幕，然后分析跟踪来测量：

- **硬件到 EventHub**：从内核事件时间戳到 EventHub 读取的时间。
- **EventHub 到 InputReader**：读取器线程中的处理时间。
- **InputReader 到 InputDispatcher**：流水线各阶段的耗时。
- **InputDispatcher 到应用**：套接字写入 + 应用主线程唤醒时间。
- **应用处理**：从收到事件到完成信号的时间。

### 练习 12：在应用安装期间监控 installd

```bash
# In one terminal, watch installd logs
adb logcat -s installd:* &

# In another terminal, install an APK
adb install some-app.apk

# Watch for these key operations:
# - createAppData: Creating the app's data directories
# - dexopt: Optimizing the DEX code
# - restorecon: Setting SELinux labels
# - Profile operations: Setting up profiling
```

安装完成后，验证数据布局：

```bash
# List the app's data directories (requires root)
adb shell su -c "ls -la /data/user/0/com.example.app/"
adb shell su -c "ls -la /data/user_de/0/com.example.app/"

# Check the OAT (compiled code) files
adb shell su -c "find /data/app/ -name '*.oat' -o -name '*.vdex' | head -10"

# Check the profile
adb shell su -c "ls -la /data/misc/profiles/cur/0/com.example.app/"
adb shell su -c "ls -la /data/misc/profiles/ref/com.example.app/"
```

### 练习 13：检查服务进程隔离

```bash
# View the processes and their UIDs
adb shell ps -A | grep -E "surface|sensor|audio|camera|install|gpu"

# Check the capabilities of a service process (requires root)
adb shell su -c "cat /proc/$(pidof surfaceflinger)/status | grep Cap"

# Decode the capabilities
adb shell su -c "capsh --decode=$(cat /proc/$(pidof surfaceflinger)/status | grep CapEff | awk '{print $2}')"

# Check SELinux context of a service
adb shell ps -Z | grep -E "surfaceflinger|installd|sensorservice"

# View the seccomp filter (if applicable)
adb shell su -c "cat /proc/$(pidof media.codec)/status | grep Seccomp"
```

### 练习 14：服务死亡与恢复

在 `userdebug` 或 `eng` 版本上，你可以观察崩溃恢复：

```bash
# In one terminal, watch for crash/recovery
adb logcat -s init:* servicemanager:* &

# Kill a non-critical service (DO NOT kill surfaceflinger on
# production -- it will restart zygote and all apps!)
adb shell su -c "kill -9 $(pidof gpuservice)"

# Watch the logs for:
# 1. init detecting the death
# 2. servicemanager getting the death notification
# 3. init restarting the service
# 4. The service re-registering with servicemanager

# Verify the service came back
adb shell service check gpu
```

对于 SurfaceFlinger，恢复动作会更显著：

```bash
# WARNING: This will restart all applications!
# Only do this on a test device.
adb shell su -c "kill -9 $(pidof surfaceflinger)"

# Watch for the cascading restart:
# 1. SurfaceFlinger dies
# 2. init restarts SurfaceFlinger
# 3. onrestart triggers zygote restart
# 4. All app processes are killed and restarted
# 5. The boot animation briefly plays
# 6. The lock screen appears
```

### 练习 15：比较 servicemanager 变体

检查同一份源代码如何构建成不同的二进制文件：

```bash
# System servicemanager
adb shell ls -la /system/bin/servicemanager

# Vendor servicemanager
adb shell ls -la /vendor/bin/vndservicemanager

# Check which binder device each uses
adb shell cat /proc/$(pidof servicemanager)/cmdline | tr '\0' ' '
adb shell cat /proc/$(pidof vndservicemanager)/cmdline | tr '\0' ' '
```

供应商 servicemanager 使用 `-DVENDORSERVICEMANAGER` 编译，这将禁用 VINTF 清单检查和 Perfetto 跟踪，并将 SELinux 上下文查找改为使用 `vendor_service_contexts` 而非 `service_contexts`。

---

### 练习 16：分析 GPU 驱动程序统计信息

```bash
# Dump complete GPU service state
adb shell dumpsys gpu

# Get Vulkan device properties in JSON format
adb shell cmd gpu vkjson | python3 -m json.tool | head -50

# Check which GPU driver is in use
adb shell getprop ro.gfx.driver.0
adb shell getprop persist.graphics.egl

# View per-app GPU stats
adb shell dumpsys gpu --gpustats
```

### 练习 17：传感器融合实战

```bash
# List all registered sensors
adb shell dumpsys sensorservice | grep "handle"

# Identify virtual sensors (vendor = "AOSP")
adb shell dumpsys sensorservice | grep -B2 "AOSP"

# Watch sensor activity
adb shell dumpsys sensorservice | grep "active"

# Check sensor direct channel support
adb shell dumpsys sensorservice | grep "direct"
```

在设备上使用指南针或水平仪应用，然后转储传感器服务，查看哪些物理传感器（加速度计、陀螺仪、磁力计）被激活，以及它们如何输入到虚拟旋转向量传感器中。

### 练习 18：servicemanager SELinux 策略

```bash
# View the service_contexts file
adb shell cat /system/etc/selinux/plat_service_contexts | head -30

# Check which SELinux domain a service runs in
adb shell ps -Z | grep surfaceflinger
# Output: u:r:surfaceflinger:s0

# Verify that an app cannot access installd directly
# (This should fail due to SELinux policy)
adb shell run-as com.android.settings service call installd 1
```

### 练习 19：检查 Binder 线程池

```bash
# View Binder threads for a service
adb shell su -c "ls /proc/$(pidof surfaceflinger)/task/"

# Count Binder threads
adb shell su -c "ls /proc/$(pidof surfaceflinger)/task/ | wc -l"

# View thread names
for tid in $(adb shell su -c "ls /proc/$(pidof surfaceflinger)/task/"); do
    name=$(adb shell su -c "cat /proc/$(pidof surfaceflinger)/task/$tid/comm")
    echo "  $tid: $name"
done
```

观察不同服务拥有不同的线程数量：

- `servicemanager`：非常少（1-2 个）—— 单线程 Looper 模型。
- `surfaceflinger`：适中（10-20 个）—— 合成线程、Binder 线程、事件线程。
- `audioserver`：很多线程 —— 每个活跃音频流一个线程，外加 Binder 线程。

### 练习 20：端到端触摸事件跟踪

这是总结性练习。从内核开始，通过整个原生服务栈跟踪一次触摸事件：

```bash
# Step 1: Start tracing
adb shell atrace -c input view gfx -b 65536 -t 10 &

# Step 2: Touch the screen and interact with an app

# Step 3: Pull the trace
adb pull /sdcard/trace.html

# Or use Perfetto for a more detailed trace:
cat > /tmp/e2e_config.pbtx << 'EOF'
buffers { size_kb: 65536 }
data_sources {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "input/*"
            ftrace_events: "sched/sched_switch"
            ftrace_events: "sched/sched_wakeup"
            ftrace_events: "binder/binder_transaction"
            ftrace_events: "binder/binder_transaction_received"
            ftrace_events: "mdss/*"
        }
    }
}
data_sources {
    config { name: "android.surfaceflinger.frametimeline" }
}
duration_ms: 10000
EOF
```

在跟踪中，跟踪单次触摸事件依次经过：

1. **内核**（`input_event`）：触摸屏驱动程序生成原始事件。
2. **EventHub**（`input_reader` 线程）：从 `/dev/input/eventN` 读取。
3. **InputReader**：将原始事件转换为 `NotifyMotionArgs`。
4. **流水线阶段**：`UnwantedInteractionBlocker` -> `InputFilter` ->
   `PointerChoreographer` -> `InputProcessor` -> `MetricsCollector`。
5. **InputDispatcher**（`input_dispatcher` 线程）：分发到目标窗口。
6. **应用**（`main` 线程）：通过 `InputChannel` 套接字接收。
7. **应用渲染**：应用处理事件并渲染一帧。
8. **SurfaceFlinger**：在下一个 VSYNC 时合成新帧。
9. **显示**：帧出现在屏幕上。

在现代设备上，从触摸到发出光子的端到端总延迟通常为 40-100ms，其中本流水线贡献了约 4-8ms。

---
##  总结

本章概述了构成 Android 系统功能主干的主要原生服务。以下是关键服务及其角色的回顾：

| 服务 | 二进制文件 | 注册名称 | 主要角色 |
|---------|--------|-------------------|--------------|
| 服务管理器（servicemanager） | `servicemanager` | `manager` | 服务注册与发现 |
| SurfaceFlinger（SurfaceFlinger） | `surfaceflinger` | `SurfaceFlinger` | 显示合成 |
| InputFlinger（InputFlinger） | （位于 system_server 中） | `inputflinger` | 输入事件路由 |
| AudioFlinger | `audioserver` | `media.audio_flinger` | 音频混音与路由 |
| CameraService（CameraService） | `cameraserver` | `media.camera` | 相机硬件管理 |
| MediaCodecService（旧版 OMX） | `android.hardware.media.omx@1.0-service` （argv[0] 为 `media.codec`） | `IOmx`（HIDL） | 旧版厂商 OMX 编解码器 HAL；当前通过 Codec2 和 `mediaswcodec` 实现 |
| installd | `installd` | `installd` | APK 安装，dex 优化（dexopt） |
| GpuService（GpuService） | `gpuservice` | `gpu` | GPU 统计与驱动管理 |
| SensorService（SensorService） | `sensorservice` | `sensorservice` | 传感器访问与融合 |

我们在所有服务中观察到的关键架构模式：

1.  **基于 Binder 的 IPC**：每个服务都通过 Binder 通信，SELinux 对每项事务强制执行访问控制。

2.  **HAL 抽象**：面向硬件的服务（SurfaceFlinger、AudioFlinger、SensorService）使用 HAL 封装类，这些类对 AIDL 和 HIDL HAL 版本进行了抽象。

3.  **线程模型**：服务在基于 Looper 的事件循环（servicemanager）、线程池（大多数服务）和专用线程（SurfaceFlinger 的调度器、InputFlinger 的读取器/分发器线程）之间进行选择。

4.  **优先级转储**：服务实现 `PriorityDumper`，以通过 `dumpsys` 支持结构化的诊断输出。

5.  **权限分离**：服务以所需的最低权限运行，使用 Linux 能力（capabilities）、SELinux 和 seccomp-bpf 沙箱。

6.  **崩溃恢复**：`init` 进程监视所有原生服务，并在它们崩溃时重新启动它们，`onrestart` 触发器会级联影响依赖服务。

### 架构经验

通过研究这些原生服务，可以总结出几条设计原则：

**1. 数据路径与控制路径分离**

性能最高的服务（AudioFlinger、SensorService、InputFlinger）将高频数据路径与低频控制路径分开：

*   **数据路径**：共享内存（AudioFlinger）、套接字对（InputFlinger、SensorService）或直接内存映射（SensorService 直接通道）。这些完全绕过 Binder。
*   **控制路径**：Binder IPC 用于执行频率较低的设置、配置和拆卸操作。

**2. 双缓冲状态**

SurfaceFlinger 和 InputFlinger 都使用双缓冲状态来允许并发读写：

*   SurfaceFlinger 有 `mCurrentState`（由 Binder 线程写入）和 `mDrawingState`（由合成线程读取）。
*   InputFlinger 有独立的读取器线程和分发器线程，中间有队列。

这种模式消除了热路径上的锁竞争。

**3. 预测性调度**

SurfaceFlinger 的 `VSyncPredictor` 为硬件 VSYNC 时间戳拟合数学模型，使其能够预测未来的 VSYNC 时间并在恰到好处的时刻唤醒。这最大限度地减少了延迟（唤醒过晚）和浪费的 CPU 时间（唤醒过早）。

**4. 分级权限**

将特权操作委托给专用守护进程的 `installd` 模式在整个 Android 中反复出现：

*   `installd` 处理 `PackageManagerService` 的文件系统操作。
*   `vold` 处理 `StorageManagerService` 的卷挂载。
*   `keystore2` 处理 `KeychainService` 的密钥操作。

这最大限度地减少了 Java 系统服务的权限，这些服务更复杂，因此更可能存在漏洞。

**5. HAL 抽象**

每个面向硬件的服务都在其 HAL 接口外包一层抽象层，该层支持多个 HAL 版本：

*   `SensorDevice` 封装 `ISensorHalWrapper`（AIDL 和 HIDL）。
*   `HWComposer` 封装 `IComposer`（AIDL v3）。
*   `AudioFlinger` 封装 Audio HAL（AIDL）。

这使得服务能够在持续的 HIDL 到 AIDL 迁移期间同时与旧版和新版 HAL 实现协同工作。

### 源文件参考

本章引用的所有源路径均相对于 AOSP 根目录：

| 组件 | 关键源路径 |
|-----------|-----------------|
| servicemanager | `frameworks/native/cmds/servicemanager/` |
| SurfaceFlinger | `frameworks/native/services/surfaceflinger/` |
| InputFlinger | `frameworks/native/services/inputflinger/` |
| AudioFlinger | `frameworks/av/services/audioflinger/` |
| CameraService | `frameworks/av/services/camera/` |
| MediaCodecService | `frameworks/av/services/mediacodec/` |
| Codec2 | `frameworks/av/media/codec2/` |
| installd | `frameworks/native/cmds/installd/` |
| GpuService | `frameworks/native/services/gpuservice/` |
| SensorService | `frameworks/native/services/sensorservice/` |
| dumpsys | `frameworks/native/cmds/dumpsys/` |

在接下来的章节中，我们将深入探讨特定子系统：图形合成流水线（第 13 章）、音频流水线（第 15 章）以及媒体/相机流水线（第 16 章）。