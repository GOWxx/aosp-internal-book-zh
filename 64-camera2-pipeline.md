# 第64章：Camera2 Pipeline 深入剖析

相机子系统是 AOSP 中最复杂且对性能要求最高的管线之一。单次拍照可能涉及数十个元数据（metadata）键、多个输出表面（output surface）、3A（自动曝光、自动对焦、自动白平衡）收敛循环、硬件 ISP 配置以及多帧降噪——所有这些都需要在 Java 框架代码、原生 C++ 的「CameraService」、AIDL/HIDL HAL 接口以及供应商芯片之间协同完成。

本章将跟踪从应用层「CameraManager」向下经过「CameraService」、「Camera3Device」、相机 HAL，再向上通过「CaptureResult」交付的完整路径。文中提及的每个类、回调函数和线程都标注了其在 AOSP 源码中的精确文件路径。

---
## 64.1 Camera2 架构

### 64.1.1 四层栈

Camera2 子系统涵盖四层：

1. **框架 Java（Framework Java）** -- `android.hardware.camera2.*`。应用程序与 `CameraManager`、`CameraDevice`、`CameraCaptureSession`、`CaptureRequest` 和 `CaptureResult` 交互。

2. **相机服务（Camera Service，C++）** -- 位于 `frameworks/av/services/camera/libcameraservice/` 的 `CameraService`、`CameraDeviceClient` 和 `Camera3Device`。这个原生服务作为 `media.camera` Binder 服务运行，管理客户端连接，强制执行权限，并驱动 HAL。

3. **相机 HAL（Camera HAL）** -- 供应商提供的 `ICameraDevice` / `ICameraDeviceSession` 实现（AIDL 或 HIDL）。HAL 将 Camera2 捕获请求转换为硬件 ISP 寄存器写入。

4. **硬件 ISP / 传感器（Hardware ISP / Sensor）** -- 实际的图像信号处理器和传感器硅片。

### 64.1.2 端到端架构图

```mermaid
graph TD
    subgraph "Application Process"
        APP[Application Code]
        CM[CameraManager]
        CD[CameraDevice]
        CCS[CameraCaptureSession]
        CR[CaptureRequest.Builder]
        IR[ImageReader / SurfaceTexture]
    end

    subgraph "system_server / cameraserver Process"
        CS["CameraService<br/>media.camera Binder"]
        CDC["CameraDeviceClient<br/>api2/"]
        C3D["Camera3Device<br/>device3/"]
        C3OS[Camera3OutputStream]
        RT[RequestThread]
        FP[FrameProcessorBase]
    end

    subgraph "Camera HAL Process"
        HAL["ICameraDeviceSession<br/>AIDL/HIDL HAL"]
        ISP[Image Signal Processor]
    end

    subgraph "Hardware"
        SENSOR[Camera Sensor Module]
    end

    APP --> CM
    CM -->|openCamera| CS
    CS -->|creates| CDC
    CDC -->|owns| C3D
    CD -->|createCaptureSession| CDC
    CCS -->|capture / setRepeatingRequest| CDC
    CR -->|metadata| CDC
    CDC -->|submitRequest| RT
    RT -->|processCaptureRequest| HAL
    HAL --> ISP
    ISP --> SENSOR
    SENSOR -->|raw data| ISP
    ISP -->|processed frames| HAL
    HAL -->|buffers + metadata| C3D
    C3D --> C3OS
    C3OS -->|buffer queue| IR
    C3D --> FP
    FP -->|CaptureResult| CD
```

### 64.1.3 CameraManager -- 入口点

`CameraManager` 是应用程序通过 `Context.getSystemService(Context.CAMERA_SERVICE)` 获取的系统服务。在源代码中，它使用 `@SystemService(Context.CAMERA_SERVICE)` 注解。

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraManager.java
```

关键职责：

| 方法 | 用途 |
|------|------|
| `getCameraIdList()` | 返回可用相机 ID 的字符串数组 |
| `getCameraCharacteristics(id)` | 返回相机的静态元数据 |
| `openCamera(id, callback, handler)` | 异步打开相机设备 |
| `registerAvailabilityCallback()` | 当相机可用/不可用时通知 |
| `getConcurrentCameraIds()` | 返回可以同时操作的相机 ID 集合 |

在内部，`CameraManager` 通过 `ServiceManager.getService("media.camera")` 获取对 `ICameraService` 的引用并缓存它：

```java
// Simplified from CameraManager.java
private ICameraService getCameraServiceLocked() {
    IBinder cameraServiceBinder = ServiceManager.getService("media.camera");
    ICameraService cameraService = ICameraService.Stub.asInterface(cameraServiceBinder);
    // Register a listener for device status changes
    cameraService.addListener(mCameraServiceListener);
    return cameraService;
}
```

`CameraManager` 维护三个内部缓存：

1. **设备 ID 缓存（Device ID cache）** -- 相机 ID 列表，通过 `ICameraServiceListener.onStatusChanged()` 回调更新。

2. **特性缓存（Characteristics cache）** -- 以相机 ID 为键的 `CameraCharacteristics` 对象，在首次调用 `getCameraCharacteristics()` 时惰性填充。

3. **多分辨率配置缓存（Multi-resolution configuration cache）** -- 将逻辑相机 ID 映射到物理相机流配置，由于计算需要多次 Binder 调用而缓存。

### 64.1.4 CameraDevice -- 设备句柄

`CameraDevice` 是一个抽象类，代表已打开的相机。具体实现是 `impl/` 包中的 `CameraDeviceImpl`。

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraDevice.java
        frameworks/base/core/java/android/hardware/camera2/impl/CameraDeviceImpl.java
```

CameraDevice 定义了用于创建预配置捕获请求的请求模板常量：

| 模板常量 | 值 | 用例 |
|-----------|-----|------|
| `TEMPLATE_PREVIEW` | 1 | 预览，高帧率优先 |
| `TEMPLATE_STILL_CAPTURE` | 2 | 静态图像，质量优先 |
| `TEMPLATE_RECORD` | 3 | 视频录制，稳定帧率 |
| `TEMPLATE_VIDEO_SNAPSHOT` | 4 | 视频录制期间拍摄静态图像 |
| `TEMPLATE_ZERO_SHUTTER_LAG` | 5 | ZSL 捕获 |
| `TEMPLATE_MANUAL` | 6 | 手动控制，禁用所有自动 |

`StateCallback` 抽象内部类提供生命周期通知：

```mermaid
stateDiagram-v2
    [*] --> Opening: openCamera
    Opening --> Opened: onOpened
    Opening --> Error: onError
    Opened --> Configured: createCaptureSession
    Configured --> Capturing: capture / setRepeatingRequest
    Capturing --> Configured: stopRepeating
    Configured --> Disconnected: onDisconnected
    Capturing --> Disconnected: onDisconnected
    Opened --> Closed: close
    Configured --> Closed: close
    Capturing --> Closed: close
    Disconnected --> Closed: close
    Error --> Closed: close
    Closed --> [*]
```

### 64.1.5 CameraDeviceImpl -- Java 端实现

`CameraDeviceImpl` 是抽象类 `CameraDevice` 的具体实现。它位于应用程序进程中，通过 `ICameraDeviceUser` Binder 接口与相机服务中的 `CameraDeviceClient` 通信。

```
Source: frameworks/base/core/java/android/hardware/camera2/impl/CameraDeviceImpl.java
```

关键内部组件：

| 组件 | 用途 |
|---------|-------|
| `ICameraDeviceUser mRemoteDevice` | 到 CameraDeviceClient 的 Binder 代理 |
| `FrameNumberTracker mFrameNumberTracker` | 对结果交付进行排序 |
| `SparseArray<CaptureCallbackHolder> mCaptureCallbackMap` | 将序列 ID 映射到回调 |
| `RequestLastFrameNumbersHolder` | 跟踪每种请求类型的最后一个帧号 |
| `CameraDeviceCallbacks` | 从服务接收结果的内部类 |

`CameraDeviceCallbacks` 内部类实现了 `ICameraDeviceCallbacks` AIDL 接口，是主要的结果交付路径。当相机服务完成帧处理时，它会调用此回调对象上的方法：

```java
// Simplified from CameraDeviceImpl.CameraDeviceCallbacks
public class CameraDeviceCallbacks extends ICameraDeviceCallbacks.Stub {

    @Override
    public void onResultReceived(CameraMetadataNative result,
            CaptureResultExtras resultExtras,
            PhysicalCaptureResultInfo[] physicalResults) {
        // Match result to pending request using frame number
        // Deliver partial or total result to application callback
    }

    @Override
    public void onCaptureStarted(CaptureResultExtras resultExtras,
            long timestamp) {
        // Deliver shutter callback to application
    }

    @Override
    public void onDeviceError(int errorCode, CaptureResultExtras resultExtras) {
        // Handle device errors, notify StateCallback
    }
}
```

### 64.1.6 硬件支持级别

Camera2 API 定义了硬件支持级别，指示设备可以提供哪些功能。这些级别通过 `CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL` 查询：

| 级别 | 描述 |
|-------|-------------|
| `LEGACY` | 向后兼容模式，仅提供最小 Camera2 支持 |
| `LIMITED` | 大致相当于已废弃的 Camera API |
| `EXTERNAL` | 可移除相机（例如 USB），略低于 LIMITED |
| `FULL` | 完整的 Camera2 功能集（手动控制、逐帧控制、RAW） |
| `LEVEL_3` | YUV 再处理 + RAW + 完整手动 + 所有 FULL 功能 |

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java
        frameworks/base/core/java/android/hardware/camera2/CameraMetadata.java
```

### 64.1.7 CameraCaptureSession -- 已配置的流水线

`CameraCaptureSession` 表示一组已配置的输出 Surface。创建会话成本较高（数百毫秒），因为相机设备必须配置其内部流水线并分配内存缓冲区。

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java
        frameworks/base/core/java/android/hardware/camera2/impl/CameraCaptureSessionImpl.java
```

会话提供两种捕获提交模式：

1. **单次捕获（Single capture）** -- `capture(CaptureRequest, CaptureCallback, Handler)`。提交一个请求；用于静态照片。

2. **重复请求（Repeating request）** -- `setRepeatingRequest(CaptureRequest, CaptureCallback, Handler)`。请求被连续重新提交，直到调用 `stopRepeating()` 或新的重复请求替换它。用于预览和视频。

会话还支持：

- **连拍捕获（Burst capture）** -- `captureBurst(List<CaptureRequest>, ...)` 原子地提交多个请求。

- **缓冲区预分配（Buffer pre-allocation）** -- `prepare(Surface)` 预分配输出缓冲区以避免首帧分配延迟。

会话生命周期回调：

```mermaid
stateDiagram-v2
    [*] --> Configuring: createCaptureSession
    Configuring --> Configured: onConfigured
    Configuring --> Failed: onConfigureFailed
    Configured --> Active: capture/setRepeatingRequest
    Active --> Ready: onReady - all requests processed
    Ready --> Active: new capture submitted
    Active --> Closed: close / new session created
    Ready --> Closed: close / new session created
    Configured --> Closed: close
    Failed --> [*]
    Closed --> [*]
```

### 64.1.8 通过 OutputConfiguration 进行会话配置

从 API 24 开始，使用 `SessionConfiguration` 和 `OutputConfiguration` 对象配置会话，这些对象提供了对输出流设置方式的更多控制：

```
Source: frameworks/base/core/java/android/hardware/camera2/params/OutputConfiguration.java
        frameworks/base/core/java/android/hardware/camera2/params/SessionConfiguration.java
```

`OutputConfiguration` 支持：

| 特性 | 方法 | 用途 |
|---------|--------|---------|
| Surface 共享 | `enableSurfaceSharing()` | 一个流上的多个消费者 |
| 物理相机 | `setPhysicalCameraId()` | 将流路由到特定物理相机 |
| 延迟 Surface | 使用 `Size` + `Class` 的构造函数 | 在 Surface 存在之前配置流 |
| 组 ID | `OutputConfiguration(int, Surface)` | 对相关输出进行分组 |

`SessionConfiguration` 包装完整的配置：

```java
// Example: Creating a SessionConfiguration
List<OutputConfiguration> outputs = new ArrayList<>();
outputs.add(new OutputConfiguration(previewSurface));
outputs.add(new OutputConfiguration(imageReaderSurface));

SessionConfiguration config = new SessionConfiguration(
    SessionConfiguration.SESSION_REGULAR,  // or SESSION_HIGH_SPEED
    outputs,
    executor,
    stateCallback
);

cameraDevice.createCaptureSession(config);
```

### 64.1.9 无需重新配置即可更新输出 Surface（Android 17）

在 Android 17 之前，更改输出流写入哪个 `Surface` 的唯一方法是 `finalizeOutputConfigurations()`，而且该方法只能填充一次延迟 Surface。替换已有 Surface 的 Surface，或交换 Surface 以在两个预览目标之间移动，意味着需要拆除会话并构建一个新会话，这会在间隙期间丢弃帧。Android 17 在 `CameraCaptureSession` 上添加了 `updateOutputConfigurations()`，用于就地 Surface 更改：

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java, line 1072
        frameworks/base/core/java/android/hardware/camera2/impl/CameraDeviceImpl.java, line 1289
```

```java
@FlaggedApi(Flags.FLAG_SEAMLESS_TRANSITIONS)
public void updateOutputConfigurations(@NonNull List<OutputConfiguration> configurations)
        throws CameraAccessException;
```

列表大小必须等于创建会话时的输出数量；此调用替换 Surface，不会添加或删除流。每个提供的 `OutputConfiguration` 根据其属性（大小、格式等）而不是身份匹配回现有流，因此新配置可以携带通过 `OutputConfiguration.addSurface()` 添加的新 Surface，或通过 `makeDeferredAndRemoveSurfaces()` 再次标记为延迟。该方法受 `FLAG_SEAMLESS_TRANSITIONS` 标志控制，是无缝用例切换的 API：应用程序可以交换预览 Surface，或填充延迟捕获 Surface，而无需重新运行 `createCaptureSession()`。

`CameraDeviceImpl.updateOutputConfigurations()` 的实现构建当前配置输出的两个映射，一个按配置本身键控，另一个按延迟形式键控，然后将每个新配置匹配到流 ID。匹配的流 ID 和新配置通过一次 Binder 调用转发：

```
Source: frameworks/av/camera/aidl/android/hardware/camera2/ICameraDeviceUser.aidl, line 260
```

```aidl
void updateOutputConfigurations(in int[] streamIds, in OutputConfiguration[] configurations);
```

针对被替换 Surface 的活动请求会被此调用停止。当有正在处理的缓冲区的 Surface 被替换时，框架持有对旧 Surface 的弱引用（`CameraDeviceImpl` 中的 `mReplacedOutputs`），以便在旧生产者连接被拆除之前，未完成的缓冲区可以排空并返回。过时的条目会在下一次 `updateOutputConfigurations()` 调用时被清除。

---
## 64.2 CameraService 内部实现

### 64.2.1 CameraService — 原生「Gatekeeper（守护者）」

`CameraService` 是协调所有相机访问的核心原生服务。它运行在自己的进程（`cameraserver`）中，并以名称 `"media.camera"` 注册到服务管理器。

```
Source: frameworks/av/services/camera/libcameraservice/CameraService.h
        frameworks/av/services/camera/libcameraservice/CameraService.cpp
```

类层次结构：

```mermaid
classDiagram
    class BinderService~CameraService~ {
        +getServiceName() "media.camera"
        +instantiate()
    }
    class BnCameraService {
        <<AIDL generated>>
        +getNumberOfCameras()
        +getCameraInfo()
        +connectDevice()
        +addListener()
    }
    class CameraProviderManager_StatusListener {
        <<interface>>
        +onDeviceStatusChanged()
        +onTorchStatusChanged()
        +onNewProviderRegistered()
    }
    class CameraService {
        -mServiceLock : Mutex
        -mCameraStates : map~String,CameraState~
        -mActiveClientManager : ClientManager
        -mCameraProviderManager : CameraProviderManager
        +connectDevice()
        +makeClient()
        +handleEvictionsLocked()
    }
    class BasicClient {
        #mCameraIdStr : String
        #mCameraFacing : int
        +initialize()
        +disconnect()
    }
    class CameraDeviceClient {
        -mDevice : Camera3Device
        +submitRequestList()
        +beginConfigure()
        +endConfigure()
        +createStream()
        +deleteStream()
    }

    BinderService~CameraService~ <|-- CameraService
    BnCameraService <|-- CameraService
    CameraProviderManager_StatusListener <|-- CameraService
    CameraService --> BasicClient
    BasicClient <|-- CameraDeviceClient
    CameraDeviceClient --> Camera3Device
```

### 64.2.2 服务启动与「Provider（提供者）」注册

当 `cameraserver` 启动时，`CameraService` 通过 `CameraProviderManager` 枚举相机提供者。提供者管理器通过 VINTF 清单发现相机 HAL 实现，并建立连接：

```mermaid
sequenceDiagram
    participant CS as CameraService
    participant CPM as CameraProviderManager
    participant SM as ServiceManager
    participant HAL as ICameraProvider (HAL)

    CS->>CPM: initialize()
    CPM->>SM: Get ICameraProvider instances
    SM-->>CPM: Provider references
    CPM->>HAL: setCallback(listener)
    CPM->>HAL: getCameraIdList()
    HAL-->>CPM: Camera IDs
    loop For each camera
        CPM->>HAL: getCameraDeviceInterface(id)
        CPM->>HAL: getCameraCharacteristics(id)
    end
    CPM-->>CS: onNewProviderRegistered()
    CS->>CS: updateCameraNumAndIds()
```

```
Source: frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.h
        frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp
```

### 64.2.3 客户端连接与「Eviction（驱逐）」

当应用程序调用 `CameraManager.openCamera()` 时，Java 框架通过 AIDL 连接到 `CameraService`。该服务执行多项检查，并可能驱逐现有的相机客户端：

```mermaid
sequenceDiagram
    participant App as Application
    participant CM as CameraManager (Java)
    participant CS as CameraService (C++)
    participant CDC as CameraDeviceClient
    participant C3D as Camera3Device

    App->>CM: openCamera(cameraId, callback, handler)
    CM->>CS: connectDevice(cameraId, ...)
    CS->>CS: validateConnectLocked() — permission/policy checks
    CS->>CS: handleEvictionsLocked() — evict lower priority
    CS->>CS: makeClient() — create CameraDeviceClient
    CS->>CDC: initialize()
    CDC->>C3D: initialize(providerManager)
    C3D->>C3D: Open HAL device session
    CS-->>CM: ICameraDeviceUser binder
    CM->>CM: Create CameraDeviceImpl wrapper
    CM-->>App: StateCallback.onOpened(CameraDevice)
```

驱逐策略基于优先级：

| 优先级级别 | 描述 |
|------------|------|
| 前台 Activity | 最高优先级 |
| 前台 Service | 高优先级 |
| 持久系统进程 | 高优先级 |
| 顶部 Activity（未聚焦） | 中优先级 |
| 可见 Activity | 中优先级 |
| 后台进程 | 最低优先级 |

当更高优先级的客户端请求一个已被占用的相机时，`ClientManager` 会驱逐较低优先级的客户端。被驱逐的客户端会收到 `CameraDevice.StateCallback.onDisconnected()`。

```
Source: frameworks/av/services/camera/libcameraservice/utils/ClientManager.h
```

### 64.2.4 CameraDeviceClient — API2 入口点

`CameraDeviceClient` 是每个客户端独有的对象，实现了 `ICameraDeviceUser` AIDL 接口。它从 Java 框架接收捕获请求，并将其转换为 `Camera3Device` 操作。

```
Source: frameworks/av/services/camera/libcameraservice/api2/CameraDeviceClient.h
        frameworks/av/services/camera/libcameraservice/api2/CameraDeviceClient.cpp
```

关键操作：

| AIDL 方法 | CameraDeviceClient 方法 | 描述 |
|-----------|-------------------------|------|
| `submitRequestList` | `submitRequestList()` | 提交捕获/重复请求 |
| `beginConfigure` | `beginConfigure()` | 开始流配置 |
| `endConfigure` | `endConfigure()` | 完成流配置 |
| `createStream` | `createStream()` | 创建新的输出流 |
| `deleteStream` | `deleteStream()` | 移除输出流 |
| `waitUntilIdle` | `waitUntilIdle()` | 阻塞直到管道排空 |
| `flush` | `flush()` | 中止所有待处理请求 |

### 64.2.5 Camera3Device — HAL 接口驱动

`Camera3Device` 是管理 Camera HAL v3+ 接口的核心引擎。它将框架请求转换为 HAL 捕获请求，并将 HAL 结果路由回框架。

```
Source: frameworks/av/services/camera/libcameraservice/device3/Camera3Device.h
        frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp
```

Camera3Device 继承自 `CameraDeviceBase` 并实现多个接口：

```cpp
// From Camera3Device.h
class Camera3Device :
    public CameraDeviceBase,
    public camera3::SetErrorInterface,
    public camera3::InflightRequestUpdateInterface,
    public camera3::RequestBufferInterface,
    public camera3::FlushBufferInterface,
    public AttributionAndPermissionUtilsEncapsulator {
  friend class HidlCamera3Device;
  friend class AidlCamera3Device;
  // ...
};
```

它有两个与传输方式相关的子类：

- `HidlCamera3Device` — 适用于基于 HIDL 的相机 HAL
- `AidlCamera3Device` — 适用于基于 AIDL 的相机 HAL

### 64.2.6 Camera3Device 内部线程

Camera3Device 运行多个内部线程：

```mermaid
graph LR
    subgraph C3T["Camera3Device Threads"]
        RT["RequestThread<br/>Submits requests to HAL"]
        FP["FrameProcessorBase<br/>Processes result metadata"]
        ST["StatusTracker<br/>Tracks component readiness"]
    end

    subgraph C3S["Camera3Device State"]
        IFR["InFlightRequest Map<br/>frame_number -> request info"]
        SQ["RequestQueue<br/>Pending requests"]
        STREAMS["Stream Map<br/>stream_id -> Camera3Stream"]
    end

    RT -->|dequeue| SQ
    RT -->|processCaptureRequest| HAL[Camera HAL]
    HAL -->|processCaptureResult| FP
    FP -->|update| IFR
    FP -->|notify callback| CDC[CameraDeviceClient]
    ST -->|track| STREAMS
```

**RequestThread** 是最关键的线程。它在一个循环中运行：

1. 从请求队列中出队下一个 `CaptureRequest`
2. 应用任何逐帧元数据覆盖（3A 设置、裁剪区域等）
3. 应用流配置映射器（畸变校正、缩放比例、旋转与裁剪）
4. 在 HAL 接口上调用 `processCaptureRequest()`
5. 在 `InFlightRequest` 映射中跟踪该请求

**FrameProcessorBase** 在独立线程中运行，处理 HAL 返回的结果：

1. 接收部分和最终的 `CaptureResult` 元数据
2. 使用帧编号将结果与飞行中的请求匹配
3. 将结果传递给 `CameraDeviceClient`，由其转发到 Java 层

**StatusTracker** 监控所有流和 HAL 的就绪状态。它会合并状态更新，以避免在“空闲”/“活跃”状态之间频繁切换。

### 64.2.7 元数据映射器

Camera3Device 应用多个元数据映射器，在应用程序坐标空间与 HAL 坐标空间之间转换坐标和数值：

| 映射器 | 源文件 | 用途 |
|--------|--------|------|
| `DistortionMapper` | `device3/DistortionMapper.cpp` | 校正元数据中的镜头畸变 |
| `ZoomRatioMapper` | `device3/ZoomRatioMapper.cpp` | 将缩放比例转换为裁剪区域 |
| `RotateAndCropMapper` | `device3/RotateAndCropMapper.cpp` | 调整元数据以适应旋转与裁剪 |
| `UHRCropAndMeteringRegionMapper` | `device3/UHRCropAndMeteringRegionMapper.cpp` | 超高清裁剪映射 |

这些映射器在请求提交（将应用坐标转换为 HAL 坐标）和结果传递（将 HAL 坐标转换回应用坐标）时依次应用。

### 64.2.8 CameraProviderManager — HAL 发现

`CameraProviderManager` 负责发现、连接和管理相机 HAL 提供者服务。它维护相机 ID 与其底层 HAL 实现之间的映射。

```
Source: frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.h
        frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp
```

提供者管理器同时处理 AIDL 和 HIDL 的 HAL 提供者：

```mermaid
graph TD
    subgraph CameraProviderManager
        CPM[CameraProviderManager]
        PH["ProviderInfo<br/>Per-provider state"]
        DH["DeviceInfo3<br/>Per-device metadata"]
    end

    subgraph AIDLP["AIDL Provider"]
        AP["ICameraProvider<br/>AIDL HAL"]
        AD1["ICameraDevice<br/>Camera 0"]
        AD2["ICameraDevice<br/>Camera 1"]
    end

    subgraph HIDLP["HIDL Provider"]
        HP["ICameraProvider@2.7<br/>HIDL HAL"]
        HD1["ICameraDevice@3.7<br/>Camera 2"]
    end

    CPM --> PH
    PH --> DH
    PH --> AP
    AP --> AD1
    AP --> AD2
    PH --> HP
    HP --> HD1
```

对于每个发现的相机，提供者管理器会缓存：

- **相机特性** — 静态元数据（传感器尺寸、能力等）
- **资源成本** — 表示该相机资源消耗的整数
- **冲突设备** — 无法同时运行的其他相机
- **系统相机种类** — PUBLIC、SYSTEM_ONLY_CAMERA 或 HIDDEN_SECURE_CAMERA

### 64.2.9 相机闪光灯控制

`CameraFlashlight` 独立于相机捕获管道管理相机闪光灯（手电筒模式）：

```
Source: frameworks/av/services/camera/libcameraservice/CameraFlashlight.h
        frameworks/av/services/camera/libcameraservice/CameraFlashlight.cpp
```

手电筒模式通过框架层的 `CameraManager.setTorchMode()` 控制，最终转换为 `CameraService::setTorchMode()`。手电筒可以在不打开相机设备的情况下启用。

当应用程序打开相机设备时，该相机上任何活跃的手电筒会自动关闭（因为 ISP 接管了闪光灯 LED 的控制权）。

### 64.2.10 CameraService 看门狗

`CameraServiceWatchdog` 是一个专用线程，用于监控相机操作是否超时。如果相机 HAL 调用耗时超过配置的超时阈值，看门狗可以触发恢复操作：

```
Source: frameworks/av/services/camera/libcameraservice/CameraServiceWatchdog.h
        frameworks/av/services/camera/libcameraservice/CameraServiceWatchdog.cpp
```

看门狗有助于检测并恢复来自供应商 HAL 的挂起问题，这是生产设备上相机故障最常见的根源之一。

---
## 64.3 拍摄管道（Capture Pipeline）

### 64.3.1 请求-结果模型（Request-Result Model）

Camera2 采用完全异步的**请求-结果管道**。相机拍摄的每一帧都是由应用提交的 `CaptureRequest` 的结果。应用从不“拉取”帧——它配置所需的输出参数，相机将结果推送回来。

```mermaid
sequenceDiagram
    participant App as Application
    participant CDI as CameraDeviceImpl (Java)
    participant CDC as CameraDeviceClient (C++)
    participant RT as RequestThread
    participant HAL as Camera HAL
    participant FP as FrameProcessor

    Note over App,HAL: Request Path (App → HAL)
    App->>CDI: capture(request, callback)
    CDI->>CDI: Assign sequence number
    CDI->>CDC: submitRequestList(requests, streaming)
    CDC->>CDC: Validate targets, convert metadata
    CDC->>RT: Enqueue request
    RT->>RT: Apply metadata mappers
    RT->>HAL: processCaptureRequest(request)

    Note over App,HAL: Result Path (HAL → App)
    HAL-->>FP: processCaptureResult(result) [partial]
    FP-->>CDI: onCaptureProgressed(partialResult)
    CDI-->>App: CaptureCallback.onCaptureProgressed()
    HAL-->>FP: processCaptureResult(result) [final]
    HAL-->>FP: notify(shutter) — timestamp
    FP-->>CDI: onCaptureStarted(timestamp)
    CDI-->>App: CaptureCallback.onCaptureStarted()
    FP-->>CDI: onCaptureCompleted(totalResult)
    CDI-->>App: CaptureCallback.onCaptureCompleted()
```

### 64.3.2 CaptureRequest 详解

一个 `CaptureRequest` 是一个不可变的元组，包含：

1. **目标 Surface（Target Surfaces）**——该请求应接收图像数据的输出 Surface。
2. **元数据键（Metadata Keys）**——数百个相机控制参数。
3. **标签（Tag）**——可选的应用自定义标签，用于跟踪。
4. **物理相机设置（Physical Camera Settings）**——针对逻辑多相机设备中每个物理相机的覆写设置。

```
Source: frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java
```

`CaptureRequest.Builder` 从 `CameraDevice` 获取：

```java
// Creating a capture request
CaptureRequest.Builder builder = cameraDevice.createCaptureRequest(
    CameraDevice.TEMPLATE_STILL_CAPTURE
);
builder.addTarget(imageReaderSurface);
builder.set(CaptureRequest.CONTROL_AE_MODE, CameraMetadata.CONTROL_AE_MODE_ON);
builder.set(CaptureRequest.JPEG_QUALITY, (byte) 95);
builder.set(CaptureRequest.JPEG_ORIENTATION, orientation);
CaptureRequest request = builder.build();
```

CaptureRequest 中的关键元数据类别：

| 类别 | 示例键 | 描述 |
|----------|-------------|-------------|
| **3A 控制** | `CONTROL_AE_MODE`, `CONTROL_AF_MODE`, `CONTROL_AWB_MODE` | 自动曝光、自动对焦、自动白平衡 |
| **传感器** | `SENSOR_EXPOSURE_TIME`, `SENSOR_SENSITIVITY` | 直接传感器控制（手动模式） |
| **镜头** | `LENS_FOCAL_LENGTH`, `LENS_FOCUS_DISTANCE`, `LENS_APERTURE` | 镜头控制 |
| **缩放器** | `SCALER_CROP_REGION`, `CONTROL_ZOOM_RATIO` | 裁剪与缩放 |
| **闪光灯** | `FLASH_MODE`, `CONTROL_AE_PRECAPTURE_TRIGGER` | 闪光灯控制 |
| **JPEG** | `JPEG_QUALITY`, `JPEG_ORIENTATION`, `JPEG_THUMBNAIL_SIZE` | JPEG 编码参数 |
| **降噪** | `NOISE_REDUCTION_MODE` | 降噪级别 |
| **边缘增强** | `EDGE_MODE` | 锐化控制 |
| **色彩校正** | `COLOR_CORRECTION_MODE`, `COLOR_CORRECTION_TRANSFORM` | 色彩处理 |
| **色调映射** | `TONEMAP_MODE`, `TONEMAP_CURVE` | 色调映射控制 |

### 64.3.3 CaptureResult 详解

一个 `CaptureResult` 包含相机设备针对特定帧实际使用的设置，以及关于该次捕获的额外只读元数据：

```
Source: frameworks/base/core/java/android/hardware/camera2/CaptureResult.java
        frameworks/base/core/java/android/hardware/camera2/TotalCaptureResult.java
```

结果类型之间的区别：

| 类型 | 类 | 描述 |
|------|-------|-------------|
| **部分结果** | `CaptureResult` | 结果元数据的子集，提前交付 |
| **完整结果** | `TotalCaptureResult` | 包含所有可用元数据的完整结果 |

部分结果允许应用在完整结果就绪之前接收关键元数据（如 3A 状态），从而降低感知延迟。

关键只读结果元数据：

| 键 | 描述 |
|-----|-------------|
| `SENSOR_TIMESTAMP` | 帧开始曝光的确切时间戳 |
| `SENSOR_EXPOSURE_TIME` | 实际使用的曝光时间 |
| `SENSOR_SENSITIVITY` | 实际使用的 ISO |
| `CONTROL_AE_STATE` | AE 收敛状态（SEARCHING/CONVERGED/LOCKED） |
| `CONTROL_AF_STATE` | AF 收敛状态 |
| `CONTROL_AWB_STATE` | AWB 收敛状态 |
| `LENS_STATE` | 静止或移动中 |
| `STATISTICS_FACES` | 检测到的人脸矩形、分数、ID |
| `STATISTICS_LENS_SHADING_MAP` | 每通道镜头阴影校正映射 |

### 64.3.4 帧号追踪（Frame Number Tracking）

通过管道提交的每个请求都被分配一个单调递增的**帧号**。该号码将以下内容关联在一起：

- 应用提交的 `CaptureRequest`
- HAL 的 `processCaptureRequest` 调用
- 快门通知（`notify(SHUTTER, frameNumber, timestamp)`）
- `CaptureResult` 元数据
- 输出图像缓冲区

`CameraDeviceImpl` 维护一个 `FrameNumberTracker`，确保结果按顺序交付给应用：

```
Source: frameworks/base/core/java/android/hardware/camera2/impl/FrameNumberTracker.java
```

```mermaid
graph LR
    subgraph FNF["Frame Number Flow"]
        REQ["CaptureRequest<br/>frame_number = N"]
        HAL_REQ["HAL processCaptureRequest<br/>frame_number = N"]
        SHUTTER["notify SHUTTER<br/>frame_number = N, timestamp T"]
        PARTIAL["processCaptureResult<br/>frame_number = N, partial"]
        TOTAL["processCaptureResult<br/>frame_number = N, final"]
        BUFFER["Output buffer<br/>frame_number = N"]
    end

    REQ --> HAL_REQ
    HAL_REQ --> SHUTTER
    HAL_REQ --> PARTIAL
    PARTIAL --> TOTAL
    HAL_REQ --> BUFFER
```

### 64.3.5 3A 收敛循环（3A Convergence Loop）

拍摄管道中最关键的方面之一就是**3A 收敛循环**——即自动曝光（AE）、自动对焦（AF）、自动白平衡（AWB）算法在拍照前达到稳定设置的过程。

```mermaid
sequenceDiagram
    participant App as Application
    participant CS as CameraService
    participant HAL as Camera HAL

    Note over App,HAL: Pre-capture sequence for still photo

    App->>CS: setRepeatingRequest(preview, AF_TRIGGER=START)
    loop AF convergence
        CS->>HAL: processCaptureRequest (AF_TRIGGER=START)
        HAL-->>CS: CaptureResult (AF_STATE=ACTIVE_SCAN)
        CS-->>App: onCaptureCompleted (AF_STATE=ACTIVE_SCAN)
    end
    HAL-->>CS: CaptureResult (AF_STATE=FOCUSED_LOCKED)
    CS-->>App: onCaptureCompleted (AF_STATE=FOCUSED_LOCKED)

    App->>CS: capture(still, AE_PRECAPTURE_TRIGGER=START)
    loop AE convergence
        HAL-->>CS: CaptureResult (AE_STATE=PRECAPTURE)
        CS-->>App: AE_STATE=PRECAPTURE
    end
    HAL-->>CS: CaptureResult (AE_STATE=CONVERGED)
    CS-->>App: AE_STATE=CONVERGED

    App->>CS: capture(still, AF_TRIGGER=IDLE, AE_LOCK=true)
    HAL-->>CS: Shutter + Result + JPEG buffer
    CS-->>App: onCaptureCompleted + JPEG in ImageReader
```

3A 状态机在 `CameraMetadata` 中定义：

**AF 状态机：**

| 状态 | 含义 |
|-------|---------|
| `INACTIVE` | AF 未进行任何操作 |
| `PASSIVE_SCAN` | 连续 AF 正在扫描 |
| `PASSIVE_FOCUSED` | 连续 AF 已对焦 |
| `PASSIVE_UNFOCUSED` | 连续 AF 无法对焦 |
| `ACTIVE_SCAN` | 触发式 AF 扫描进行中 |
| `FOCUSED_LOCKED` | AF 锁定目标 |
| `NOT_FOCUSED_LOCKED` | AF 对焦失败，已锁定 |

**AE 状态机：**

| 状态 | 含义 |
|-------|---------|
| `INACTIVE` | AE 未激活 |
| `SEARCHING` | AE 正在收敛 |
| `CONVERGED` | AE 已稳定曝光 |
| `LOCKED` | AE 已锁定（用户请求） |
| `FLASH_REQUIRED` | 场景太暗，需要闪光灯 |
| `PRECAPTURE` | 预捕获测光进行中 |

### 64.3.6 飞行中请求管理（In-Flight Request Management）

`Camera3Device` 维护一个 `InFlightRequest` 映射，跟踪 HAL 当前正在处理的每个请求：

```
Source: frameworks/av/services/camera/libcameraservice/device3/InFlightRequest.h
```

每个 `InFlightRequest` 存储：

- **帧号**——唯一标识符
- **请求元数据**——原始 CaptureRequest 设置
- **输出缓冲区追踪**——哪些缓冲区已返回
- **结果元数据**——累积的部分 + 最终元数据
- **快门时间戳**——传感器曝光开始时间
- **错误状态**——是否发生任何错误

只有在以下所有条件都满足后，才会从映射中移除一个飞行中的请求：

1. 快门通知
2. 所有部分结果元数据
3. 最终结果元数据
4. 所有输出缓冲区

### 64.3.7 HAL 契约（The HAL Contract）

相机 HAL 必须满足严格的排序契约：

1. **快门通知**必须按照帧号顺序到达
2. **结果元数据**可以按任意顺序到达（部分结果可能在快门通知之前或之后到达）
3. **输出缓冲区**可以按任意顺序到达，但 HAL 应优先返回预览缓冲区以最小化显示延迟
4. HAL 必须在接受帧 N + `maxPipelineDepth` 之前返回帧 N 的所有输出

```
Source: hardware/interfaces/camera/device/aidl/android/hardware/camera/device/ICameraDeviceSession.aidl
```

### 64.3.8 重处理（Reprocessing）

Camera2 支持重处理——将之前捕获的图像送回到 ISP 进行额外处理（例如 ZSL 捕获）：

```mermaid
sequenceDiagram
    participant App as Application
    participant CS as CameraService
    participant HAL as Camera HAL

    Note over App,HAL: Phase 1 — Capture ZSL buffer
    App->>CS: setRepeatingRequest(ZSL template)
    CS->>HAL: processCaptureRequest → ZSL output stream
    HAL-->>App: ZSL Image in ImageReader

    Note over App,HAL: Phase 2 — Reprocess
    App->>App: User taps shutter
    App->>CS: createReprocessCaptureRequest(inputResult)
    App->>CS: capture(reprocessRequest) with input Image
    CS->>HAL: processCaptureRequest (isReprocess=true)
    HAL->>HAL: Re-run ISP with better NR/HDR settings
    HAL-->>App: High-quality JPEG output
```

关键要求是**可重处理的捕获会话**，通过 `CameraDevice.createReprocessableCaptureSession()` 创建。该会话既有输入配置（用于接收要重处理的帧），也有输出配置（用于重处理后的结果）。

### 64.3.9 DNG Raw 捕获（DNG Raw Capture）

Camera2 支持捕获 DNG（数字负片）原始图像，用于专业摄影工作流：

```
Source: frameworks/base/core/java/android/hardware/camera2/DngCreator.java
```

```java
// Check RAW capability
int[] capabilities = characteristics.get(
    CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES);
boolean hasRaw = Arrays.stream(capabilities)
    .anyMatch(c -> c == CameraMetadata.REQUEST_AVAILABLE_CAPABILITIES_RAW);

if (hasRaw) {
    // Get RAW output sizes
    StreamConfigurationMap map = characteristics.get(
        CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
    Size[] rawSizes = map.getOutputSizes(ImageFormat.RAW_SENSOR);

    // Create ImageReader for RAW
    ImageReader rawReader = ImageReader.newInstance(
        rawSizes[0].getWidth(), rawSizes[0].getHeight(),
        ImageFormat.RAW_SENSOR, 2);

    // After capturing, create DNG file
    DngCreator dngCreator = new DngCreator(characteristics, captureResult);
    dngCreator.setOrientation(ExifInterface.ORIENTATION_NORMAL);
    dngCreator.setDescription("AOSP Camera2 RAW capture");
    // Write DNG to output stream
    dngCreator.writeImage(outputStream, rawImage);
    dngCreator.close();
}
```

`DngCreator` 将来自 `CameraCharacteristics` 和 `CaptureResult` 的相机校准数据、镜头校正轮廓、色彩矩阵和噪声模型嵌入到 DNG 文件中。这使得桌面 RAW 处理器（Lightroom、RawTherapee）能够正确显影图像。

### 64.3.10 JPEG/R HDR 照片（JPEG/R HDR Photos）

Android 14 引入了 JPEG/R（也称为 Ultra HDR），它将 HDR 增益映射嵌入到标准 JPEG 文件中。相机服务通过 `JpegRCompositeStream` 实现此功能：

```
Source: frameworks/av/services/camera/libcameraservice/api2/JpegRCompositeStream.h
        frameworks/av/services/camera/libcameraservice/api2/JpegRCompositeStream.cpp
```

```mermaid
graph LR
    subgraph CHO["Camera HAL Output"]
        YUV["YUV Frame<br/>HDR content"]
        SDR["JPEG Frame<br/>SDR content"]
    end

    subgraph JpegRCompositeStream
        GM["Gain Map<br/>Generator"]
        ENC["JPEG/R<br/>Encoder"]
    end

    subgraph Application
        IR["ImageReader<br/>JPEG_R format"]
    end

    YUV --> GM
    SDR --> GM
    GM --> ENC
    ENC --> IR
```

JPEG/R 文件向后兼容：不支持 HDR 的设备显示 SDR JPEG，而支持 HDR 的显示器使用增益映射重建完整的 HDR 内容。

### 64.3.11 刷新与空闲（Flush and Idle）

应用可以通过两种机制排空管道：

- **`flush()`** ——尽快中止所有待处理和处理中的请求。部分完成的请求以错误状态返回。用于切换模式或关闭相机时。
- **`waitUntilIdle()`** ——阻塞直到所有已提交的请求正常完成。当重复请求处于活动状态时不能调用。

```
Source: frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp
  → Camera3Device::flush()
  → Camera3Device::waitUntilStateThenRelock()
```

---
## 64.4 图像流（Image Streams）

### 64.4.1 流架构（Stream Architecture）

Camera2 通过**流**（streams）传递图像数据。每个流由一个 BufferQueue（生产者-消费者对）支持，并在相机服务中由 `Camera3Stream` 子类表示：

```
Source: frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.h
        frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.cpp
        frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.h
        frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.cpp
        frameworks/av/services/camera/libcameraservice/device3/Camera3InputStream.h
        frameworks/av/services/camera/libcameraservice/device3/Camera3InputStream.cpp
```

流类型：

```mermaid
classDiagram
    class Camera3StreamInterface {
        <<interface>>
        +getId() int
        +getWidth() uint32_t
        +getHeight() uint32_t
        +getFormat() int
        +getOriginalDataSpace() android_dataspace
    }
    class Camera3IOStreamBase {
        #mTotalBufferCount: size_t
        #mHandoutTotalBufferCount: size_t
        #mHandoutOutputBufferCount: size_t
    }
    class Camera3OutputStream {
        -mConsumer: IGraphicBufferProducer
        +returnBufferLocked()
        +queueBufferToConsumer()
    }
    class Camera3InputStream {
        -mProducer: IGraphicBufferConsumer
        +getInputBufferLocked()
        +returnInputBufferLocked()
    }
    class Camera3SharedOutputStream {
        -mSurfaces: vector~IGraphicBufferProducer~
        +updateStream()
    }

    Camera3StreamInterface <|-- Camera3IOStreamBase
    Camera3IOStreamBase <|-- Camera3OutputStream
    Camera3IOStreamBase <|-- Camera3InputStream
    Camera3OutputStream <|-- Camera3SharedOutputStream
```

### 64.4.2 ImageReader

`ImageReader` 是应用程序接收相机图像数据以供处理（而非显示）的主要机制：

```java
// Creating an ImageReader for JPEG capture
ImageReader imageReader = ImageReader.newInstance(
    4032, 3024,        // width x height
    ImageFormat.JPEG,  // format
    2                  // maxImages
);

imageReader.setOnImageAvailableListener(reader -> {
    Image image = reader.acquireLatestImage();
    if (image != null) {
        ByteBuffer buffer = image.getPlanes()[0].getBuffer();
        byte[] jpegBytes = new byte[buffer.remaining()];
        buffer.get(jpegBytes);
        // Save JPEG bytes
        image.close();
    }
}, backgroundHandler);
```

ImageReader 支持多种像素格式：

| 格式 | `ImageFormat` 常量 | 用途 |
|--------|----------------------|----------|
| JPEG | `JPEG` | 压缩静止照片 |
| YUV_420_888 | `YUV_420_888` | 用于分析的灵活 YUV 格式 |
| RAW_SENSOR | `RAW_SENSOR` | 拜耳模式原始数据 |
| RAW10 | `RAW10` | 10 位压缩原始数据 |
| DEPTH16 | `DEPTH16` | 深度图 |
| DEPTH_POINT_CLOUD | `DEPTH_POINT_CLOUD` | 点云数据 |
| HEIC | `HEIC` | HEIF 编码的静止照片 |
| JPEG_R | `JPEG_R` | 包含嵌入式增益图（HDR）的 JPEG |
| PRIVATE | `PRIVATE` | 用于预览/视频的不透明格式 |

```
Source: frameworks/base/core/java/android/media/ImageReader.java
        frameworks/base/core/jni/android_media_ImageReader.cpp
```

### 64.4.3 用于预览的 SurfaceTexture（SurfaceTexture for Preview）

对于相机预览，应用程序通常使用 `SurfaceTexture`（通过 `TextureView` 访问）或 `SurfaceView`。相机以 `PRIVATE` 格式流式传输帧，GPU 可直接合成：

```mermaid
graph LR
    subgraph CS["Camera Service"]
        C3OS[Camera3OutputStream]
    end
    subgraph BufferQueue
        BQ["BufferQueue<br/>IGraphicBufferProducer ↔ IGraphicBufferConsumer"]
    end
    subgraph AP["Application Process"]
        ST["SurfaceTexture<br/>GL_TEXTURE_EXTERNAL_OES"]
        TV[TextureView / SurfaceView]
    end
    subgraph SurfaceFlinger
        SF[Display Composition]
    end

    C3OS -->|dequeueBuffer / queueBuffer| BQ
    BQ -->|acquireBuffer| ST
    ST -->|updateTexImage| TV
    TV --> SF
```

预览流使用 `PRIVATE` 格式，原因如下：

1. 精确的像素布局是设备特定的（GPU 优化）
2. 无需 CPU 访问——像素直接从 ISP 传输到显示屏
3. 避免了格式转换的开销

### 64.4.4 多个同时流（Multiple Simultaneous Streams）

Camera2 支持多个同时输出流。保证的流组合取决于硬件级别。对于 `FULL` 设备，最低保证的组合包括：

| 预览 | 静止拍摄 | 录制 | 分析 |
|---------|---------------|-----------|----------|
| `PRIVATE/MAXIMUM` | | | |
| `PRIVATE/PREVIEW` | `JPEG/MAXIMUM` | | |
| `PRIVATE/PREVIEW` | `PRIVATE/PREVIEW` | | |
| `PRIVATE/PREVIEW` | `YUV/PREVIEW` | | |
| `PRIVATE/PREVIEW` | `JPEG/MAXIMUM` | | `YUV/PREVIEW` |
| `PRIVATE/PREVIEW` | | `PRIVATE/MAXIMUM` | |
| `PRIVATE/PREVIEW` | `JPEG/MAXIMUM` | `PRIVATE/PREVIEW` | |

应用程序可以通过 `CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP` 查询确切支持的组合：

```java
StreamConfigurationMap map = characteristics.get(
    CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);

// Get supported output sizes for JPEG
Size[] jpegSizes = map.getOutputSizes(ImageFormat.JPEG);

// Get supported output sizes for preview
Size[] previewSizes = map.getOutputSizes(SurfaceTexture.class);

// Get minimum frame duration for a specific size+format
long minDuration = map.getOutputMinFrameDuration(ImageFormat.JPEG, jpegSizes[0]);
```

### 64.4.5 高速拍摄（High Speed Capture）

Camera2 通过 `CameraConstrainedHighSpeedCaptureSession` 支持高速视频拍摄（120fps 或 240fps）：

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraConstrainedHighSpeedCaptureSession.java
        frameworks/base/core/java/android/hardware/camera2/impl/CameraConstrainedHighSpeedCaptureSessionImpl.java
```

高速会话有显著的约束：

| 约束 | 描述 |
|-----------|-------------|
| 最多 2 个输出表面 | 仅限预览 + 录制 |
| 固定 FPS 范围 | 必须使用广告宣传的高速 FPS 范围之一 |
| 无逐帧控制 | 大部分元数据设置在突发中固定 |
| 无静止拍摄 | 高速录制期间无法拍摄 JPEG |
| 批量请求 | 多个请求作为单个批次提交 |

```java
// Query high-speed capabilities
StreamConfigurationMap map = characteristics.get(
    CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
Size[] highSpeedSizes = map.getHighSpeedVideoSizes();

for (Size size : highSpeedSizes) {
    Range<Integer>[] fpsRanges =
        map.getHighSpeedVideoFpsRangesFor(size);
    for (Range<Integer> range : fpsRanges) {
        // e.g., Range(120, 120) or Range(240, 240)
        System.out.println(size + " @ " + range + " fps");
    }
}

// Create high-speed session
SessionConfiguration config = new SessionConfiguration(
    SessionConfiguration.SESSION_HIGH_SPEED,
    outputs,
    executor,
    stateCallback
);
cameraDevice.createCaptureSession(config);
```

`createHighSpeedRequestList()` 方法生成一批请求，由 HAL 作为一个组处理，从而实现高帧率：

```java
CaptureRequest.Builder builder =
    cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
builder.addTarget(previewSurface);
builder.addTarget(recorderSurface);

// This creates a batch of requests for high-speed capture
CameraConstrainedHighSpeedCaptureSession highSpeedSession =
    (CameraConstrainedHighSpeedCaptureSession) session;
List<CaptureRequest> highSpeedRequests =
    highSpeedSession.createHighSpeedRequestList(builder.build());

highSpeedSession.setRepeatingBurst(highSpeedRequests, callback, handler);
```

### 64.4.6 流用例（Stream Use Cases，Android 13+）

Android 13 引入了 `StreamUseCase`——一个帮助相机 HAL 优化流配置的提示：

| 用例 | 常量 | 优化方向 |
|----------|----------|-------------|
| 默认 | `DEFAULT` | 无特定优化 |
| 预览 | `PREVIEW` | 针对显示优化 |
| 静止拍摄 | `STILL_CAPTURE` | 针对质量优化 |
| 视频录制 | `VIDEO_RECORD` | 针对编码优化 |
| 预览视频静止 | `PREVIEW_VIDEO_STILL` | 三者均衡优化 |
| 视频通话 | `VIDEO_CALL` | 针对会议优化 |
| 裁剪 RAW | `CROPPED_RAW` | 应用裁剪的 RAW 数据 |

### 64.4.7 缓冲区管理（Buffer Management）

Camera3Device 包含一个 `Camera3BufferManager`，提供两种缓冲区管理策略：

```
Source: frameworks/av/services/camera/libcameraservice/device3/Camera3BufferManager.h
        frameworks/av/services/camera/libcameraservice/device3/Camera3BufferManager.cpp
```

**框架管理缓冲区**（传统）：

- 相机服务分配缓冲区并提供给 HAL
- `Camera3OutputStream.getBufferLocked()` 从消费者出队
- 服务控制缓冲区分配时机

**HAL 管理缓冲区**（现代）：

- HAL 按需通过 `requestStreamBuffers()` 请求缓冲区
- 降低缓冲区分配开销
- 允许 HAL 优化跨流的缓冲区使用

```mermaid
sequenceDiagram
    participant RT as RequestThread
    participant OS as Camera3OutputStream
    participant BQ as BufferQueue
    participant HAL as Camera HAL

    alt Framework-managed buffers
        RT->>OS: getBufferLocked()
        OS->>BQ: dequeueBuffer()
        BQ-->>OS: GraphicBuffer
        RT->>HAL: processCaptureRequest(request + buffer)
        HAL-->>RT: processCaptureResult(result + buffer)
        RT->>OS: returnBufferLocked(buffer)
        OS->>BQ: queueBuffer(buffer)
    else HAL-managed buffers
        RT->>HAL: processCaptureRequest(request, no buffer)
        HAL->>RT: requestStreamBuffers(streamId, count)
        RT->>OS: getBufferLocked()
        OS->>BQ: dequeueBuffer()
        BQ-->>RT: GraphicBuffer
        RT-->>HAL: buffers
        HAL-->>RT: processCaptureResult(result + buffer)
        RT->>OS: returnBufferLocked(buffer)
        OS->>BQ: queueBuffer(buffer)
    end
```

### 64.4.8 复合流（Composite Streams）

相机服务实现了几个**复合流**（composite streams），在对 HAL 输出进行额外处理后交付给应用程序：

| 复合流 | 源文件 | 描述 |
|-----------------|-------------|-------------|
| `DepthCompositeStream` | `api2/DepthCompositeStream.cpp` | 结合深度 + 颜色生成动态深度 JPEG |
| `HeicCompositeStream` | `api2/HeicCompositeStream.cpp` | 使用 MediaCodec 编码 HEIC |
| `JpegRCompositeStream` | `api2/JpegRCompositeStream.cpp` | 创建 JPEG/R（带增益图的 HDR 照片） |

这些复合流对应用程序透明——应用程序请求普通的 HEIC 或 DEPTH_JPEG 输出，相机服务内部会设置复合处理管线。

---
## 64.5 多摄像头

### 64.5.1 逻辑摄像头架构

从 Android 9（API 28）开始，Camera2 引入了**逻辑多摄像头（logical multi-camera）**模型。逻辑摄像头是由两个或更多物理摄像头支持的虚拟摄像头：

```mermaid
graph TD
    subgraph LCI["Logical Camera ID 0"]
        LC["Logical Camera<br/>CameraCharacteristics"]
    end

    subgraph PCS["Physical Cameras"]
        PC0["Physical Camera 2<br/>Wide Angle"]
        PC1["Physical Camera 3<br/>Ultra-Wide"]
        PC2["Physical Camera 4<br/>Telephoto"]
    end

    LC --> PC0
    LC --> PC1
    LC --> PC2

    subgraph AV["Application View"]
        APP["Application sees<br/>Camera ID 0<br/>with zoom range 0.5x - 10x"]
    end

    APP --> LC
```

逻辑摄像头：

- 拥有自己的 `CameraCharacteristics`，代表组合后的能力
- 根据变焦比率自动在物理摄像头之间切换
- 处理 ISP 过渡、白平衡匹配和曝光同步

```java
// Query physical camera IDs
Set<String> physicalCameraIds = characteristics.getPhysicalCameraIds();
// Returns e.g., {"2", "3", "4"}

// Check if this is a logical multi-camera
int[] capabilities = characteristics.get(
    CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES);
boolean isLogicalMultiCamera = Arrays.stream(capabilities)
    .anyMatch(c -> c == CameraMetadata.REQUEST_AVAILABLE_CAPABILITIES_LOGICAL_MULTI_CAMERA);
```

### 64.5.2 物理摄像头访问

应用程序可以通过逻辑摄像头访问单个物理摄像头，用于特定场景：

```java
// Route a specific stream to a physical camera
OutputConfiguration ultraWideConfig = new OutputConfiguration(ultraWideSurface);
ultraWideConfig.setPhysicalCameraId("3");  // Ultra-wide physical camera

OutputConfiguration teleConfig = new OutputConfiguration(teleSurface);
teleConfig.setPhysicalCameraId("4");  // Telephoto physical camera

SessionConfiguration sessionConfig = new SessionConfiguration(
    SessionConfiguration.SESSION_REGULAR,
    Arrays.asList(ultraWideConfig, teleConfig),
    executor, stateCallback
);
```

物理摄像头结果元数据通过 `TotalCaptureResult` 访问。旧代码使用 `getPhysicalCameraResults()`，返回 `Map<String, CaptureResult>`。Android 17 弃用了该方法，推荐使用 `getPhysicalCameraTotalResults()`，它为每个物理摄像头返回完整的 `TotalCaptureResult` 对象，而不是简单的 `CaptureResult`：

```
Source: frameworks/base/core/java/android/hardware/camera2/TotalCaptureResult.java, line 187 (deprecated) and 212
```

```java
// Android 17: get the full TotalCaptureResult for a physical camera
Map<String, TotalCaptureResult> physResults = totalResult.getPhysicalCameraTotalResults();
TotalCaptureResult physicalResult = physResults.get("3");
if (physicalResult != null) {
    Long timestamp = physicalResult.get(CaptureResult.SENSOR_TIMESTAMP);
}
```

完整结果形式对于重新处理非常重要：要从 `MultiResolutionImageReader` 重新处理物理摄像头帧，应用程序必须将物理摄像头的 `TotalCaptureResult` 传递给 `createReprocessCaptureRequest()`，而弃用的映射无法提供这一点。

默认情况下，逻辑摄像头仅返回请求实际针对的物理流的物理元数据。Android 17 增加了 `LOGICAL_MULTI_CAMERA_ADDITIONAL_RESULTS` 键（布尔值，存在于 `CaptureRequest` 和 `CaptureResult` 上），请求设备在未请求物理流时也在结果中包含物理摄像头的元数据；应用程序随后通过 `getPhysicalCameraTotalResults()` 读取：

```
Source: frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java, line 4438
        frameworks/base/core/java/android/hardware/camera2/CaptureResult.java, line 6115
```

```java
// Request additional physical metadata (gated by FLAG_LOGICAL_MULTI_CAMERA_ADDITIONAL_RESULTS)
builder.set(CaptureRequest.LOGICAL_MULTI_CAMERA_ADDITIONAL_RESULTS, true);
```

该键映射到 `ANDROID_LOGICAL_MULTI_CAMERA_ADDITIONAL_RESULTS` 元数据标签（HAL 版本 3.12），定义在 `system/media/camera/docs/metadata_definitions.xml` 中，并作为 `LogicalMultiCameraAdditionalResults` 枚举（`OFF`/`ON`）暴露给供应商，位于 `hardware/interfaces/camera/metadata/aidl/`。

### 64.5.3 多摄像头的摄像头特性

逻辑摄像头的 `CameraCharacteristics` 包含描述多摄像头关系的键：

| 键 | 描述 |
|-----|-------------|
| `LOGICAL_MULTI_CAMERA_PHYSICAL_IDS` | 物理摄像头 ID 集合 |
| `LOGICAL_MULTI_CAMERA_SENSOR_SYNC_TYPE` | 近似同步或校准同步 |
| `LENS_POSE_REFERENCE` | 坐标原点（主摄像头或未定义） |
| `LENS_POSE_ROTATION` | 相对于参考的旋转 |
| `LENS_POSE_TRANSLATION` | 相对于参考的平移 |
| `LENS_INTRINSIC_CALIBRATION` | 焦距和主点 |
| `LENS_DISTORTION` | 径向和切向畸变系数 |

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java
```

### 64.5.4 多分辨率流

对于物理摄像头具有不同最大分辨率的逻辑多摄像头，`MultiResolutionImageReader` 提供了统一接口：

```
Source: frameworks/base/core/java/android/hardware/camera2/MultiResolutionImageReader.java
```

```java
// Get multi-resolution stream configurations
MultiResolutionStreamConfigurationMap multiResMap = characteristics.get(
    CameraCharacteristics.SCALER_MULTI_RESOLUTION_STREAM_CONFIGURATION_MAP);

Collection<MultiResolutionStreamInfo> streams =
    multiResMap.getOutputInfo(ImageFormat.JPEG);

// Create a MultiResolutionImageReader
MultiResolutionImageReader multiResReader =
    new MultiResolutionImageReader(streams, ImageFormat.JPEG, 2);

multiResReader.setOnImageAvailableListener(reader -> {
    Image image = reader.acquireNextImage();
    // Image size may vary depending on which physical camera was active
    image.close();
}, handler);
```

### 64.5.5 HAL 级别的物理摄像头流

当请求物理摄像头流时，摄像头服务使用带注释的流配置配置 HAL：

```mermaid
graph TD
    subgraph AR["Application Requests"]
        R1["OutputConfiguration<br/>Surface A → Physical Camera 2"]
        R2["OutputConfiguration<br/>Surface B → Physical Camera 4"]
        R3["OutputConfiguration<br/>Surface C → Logical Camera"]
    end

    subgraph Camera3Device
        SC["Stream Configuration<br/>configureStreams()"]
    end

    subgraph HP["HAL Processing"]
        PS1["Physical Stream 1<br/>physicalCameraId = 2<br/>Wide angle sensor"]
        PS2["Physical Stream 2<br/>physicalCameraId = 4<br/>Telephoto sensor"]
        LS["Logical Stream<br/>No physicalCameraId<br/>Auto-selected sensor"]
    end

    R1 --> SC
    R2 --> SC
    R3 --> SC
    SC --> PS1
    SC --> PS2
    SC --> LS
```

HAL 接收到 `StreamConfiguration` 条目，其中物理流的 `physicalCameraId` 字段已设置。HAL 负责：

1. 将每个流路由到正确的物理传感器
2. 当 `LOGICAL_MULTI_CAMERA_SENSOR_SYNC_TYPE` 为 `CALIBRATED` 时，同步多个物理摄像头的曝光
3. 应用每个物理摄像头的元数据覆盖
4. 对不同传感器的输出进行色彩匹配

### 64.5.6 摄像头姿态与校准

对于增强现实和计算摄影应用，多摄像头框架提供了精确的几何校准数据：

| 特性键 | 类型 | 描述 |
|--------------------|------|-------------|
| `LENS_POSE_ROTATION` | float[4] | 相对于参考的四元数旋转 |
| `LENS_POSE_TRANSLATION` | float[3] | 以米为单位的平移 |
| `LENS_POSE_REFERENCE` | int | 主摄像头、陀螺仪或未定义 |
| `LENS_INTRINSIC_CALIBRATION` | float[5] | fx、fy、cx、cy、s（焦距、主点、倾斜） |
| `LENS_DISTORTION` | float[6] | 径向 k1-k3 和切向 p1-p2 + k4 |
| `LENS_RADIAL_DISTORTION` | float[6] | 弃用——改用 `LENS_DISTORTION` |

这些值使应用程序能够：

- 从立体摄像头对计算深度
- 将 3D 点投影到摄像头图像上
- 在软件中校正镜头畸变
- 对齐来自不同物理摄像头的图像

### 64.5.7 并发摄像头访问

Android 11（API 30）引入了并发摄像头访问，允许应用程序同时打开多个摄像头：

```java
// Query which cameras can operate concurrently
Set<Set<String>> concurrentCameraIds = cameraManager.getConcurrentCameraIds();
// e.g., {{"0", "1"}} means front+back can be open simultaneously

// Check if a specific configuration is supported
boolean supported = cameraManager.isConcurrentSessionConfigurationSupported(
    Map.of(
        "0", sessionConfig0,  // Back camera config
        "1", sessionConfig1   // Front camera config
    )
);
```

### 64.5.8 多摄像头数据流

```mermaid
sequenceDiagram
    participant App as Application
    participant LC as Logical Camera (Camera3Device)
    participant PHY_W as Physical Camera 2 (Wide)
    participant PHY_UW as Physical Camera 3 (Ultra-Wide)
    participant PHY_T as Physical Camera 4 (Telephoto)

    App->>LC: setRepeatingRequest(request, zoomRatio=1.0)
    LC->>PHY_W: processCaptureRequest (active camera)
    PHY_W-->>LC: processCaptureResult + buffers
    LC-->>App: CaptureResult (ACTIVE_PHYSICAL_ID = "2")

    Note over App,PHY_T: User zooms to 5x
    App->>LC: setRepeatingRequest(request, zoomRatio=5.0)
    LC->>LC: Switch to telephoto
    LC->>PHY_T: processCaptureRequest
    PHY_T-->>LC: processCaptureResult + buffers
    LC-->>App: CaptureResult (ACTIVE_PHYSICAL_ID = "4")
```

### 64.5.9 摄像头离线会话

Android 11 引入了 `CameraOfflineSession`，允许应用程序在保留正在进行的捕获请求的同时与摄像头设备断开连接。这对于长时间运行的多帧捕获（如夜景模式）非常有用，应用程序可以释放摄像头以供其他应用使用：

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraOfflineSession.java
        frameworks/av/services/camera/libcameraservice/device3/Camera3OfflineSession.h
        frameworks/av/services/camera/libcameraservice/device3/Camera3OfflineSession.cpp
        frameworks/av/services/camera/libcameraservice/api2/CameraOfflineSessionClient.h
```

```mermaid
sequenceDiagram
    participant App as Application
    participant Session as CameraCaptureSession
    participant Offline as CameraOfflineSession
    participant CS as CameraService
    participant HAL as Camera HAL

    App->>Session: capture(nightModeRequest)
    Note over App,HAL: Multi-frame capture begins

    App->>Session: switchToOffline(surfacesToKeep, executor, callback)
    Session->>CS: switchToOffline(outputConfigs)
    CS->>HAL: switchToOffline(streamsToKeep)
    HAL-->>CS: ICameraOfflineSession handle
    CS-->>Session: CameraOfflineSession
    Session-->>App: CameraOfflineSessionCallback.onReady()

    Note over App: Camera device is now free for other apps

    HAL->>HAL: Continue processing multi-frame capture
    HAL-->>CS: processCaptureResult (frame completed)
    CS-->>Offline: Result delivered
    Offline-->>App: onCaptureCompleted()
    Offline-->>App: CameraOfflineSessionCallback.onIdle()
```

---
## 64.6 相机扩展

### 64.6.1 扩展架构

相机扩展（在 Android 12 中引入，`CameraExtensionSession`）提供了对超出标准 Camera2 能力的设备特定图像处理算法的访问。扩展通常使用多帧捕获和复杂的后处理。

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraExtensionSession.java
        frameworks/base/core/java/android/hardware/camera2/CameraExtensionCharacteristics.java
        frameworks/base/core/java/android/hardware/camera2/impl/CameraAdvancedExtensionSessionImpl.java
        frameworks/base/core/java/android/hardware/camera2/impl/CameraExtensionSessionImpl.java
```

### 64.6.2 支持的扩展类型

| 扩展类型 | 常量 | 值 | 描述 |
|---------------|----------|-------|-------------|
| 自动 | `EXTENSION_AUTOMATIC` | 0 | 设备选择的最佳模式 |
| 面部修饰 | `EXTENSION_FACE_RETOUCH` | 1 | 皮肤平滑和美颜 |
| 虚化 | `EXTENSION_BOKEH` | 2 | 背景模糊/人像模式 |
| HDR | `EXTENSION_HDR` | 3 | 高动态范围合并 |
| 夜景模式 | `EXTENSION_NIGHT` | 4 | 多帧弱光增强 |

这五个公共常量定义在 `CameraExtensionCharacteristics.java` 中；OEM 定义的扩展从 `EXTENSION_VENDOR_START`（`0x4000`）开始。

```java
// Query supported extensions
CameraExtensionCharacteristics extChars =
    cameraManager.getCameraExtensionCharacteristics(cameraId);

List<Integer> supportedExtensions = extChars.getSupportedExtensions();
for (int extension : supportedExtensions) {
    // Get supported sizes for this extension
    List<Size> sizes = extChars.getExtensionSupportedSizes(
        extension, ImageFormat.JPEG);
}
```

### 64.6.3 扩展会话生命周期

创建扩展会话会取代标准的 `CameraCaptureSession`：

```mermaid
sequenceDiagram
    participant App as Application
    participant CDI as CameraDeviceImpl
    participant EXT as CameraExtensionSessionImpl
    participant HAL as Extension HAL Service

    App->>CDI: createExtensionSession(config)
    CDI->>EXT: Create extension session
    EXT->>HAL: Bind to extension service
    HAL-->>EXT: IAdvancedExtenderImpl / IImageCaptureExtenderImpl
    EXT->>EXT: Configure internal capture session
    EXT-->>App: StateCallback.onConfigured(CameraExtensionSession)

    App->>EXT: setRepeatingRequest(request, callback)
    EXT->>EXT: Translate to internal Camera2 requests
    EXT->>HAL: Process frames through extension pipeline
    HAL-->>EXT: Processed output
    EXT-->>App: ExtensionCaptureCallback.onCaptureProcessStarted()

    App->>EXT: capture(request, callback)
    Note over EXT,HAL: Multi-frame burst capture
    EXT->>HAL: Capture N frames
    HAL->>HAL: Post-process (NR, HDR, etc.)
    HAL-->>EXT: Final processed image
    EXT-->>App: ExtensionCaptureCallback.onCaptureResultAvailable()
```

### 64.6.4 扩展实现架构

扩展有两种实现模型：

**基本扩展器**（旧版）：

- 使用 `IImageCaptureExtenderImpl` 和 `IPreviewExtenderImpl`
- 框架管理捕获管线
- 扩展处理单个帧

**高级扩展器**（现代）：

- 使用 `IAdvancedExtenderImpl`
- 扩展控制整个相机管线
- 可以发出自己的捕获请求
- 更灵活，适合复杂算法

```
Source: frameworks/base/core/java/android/hardware/camera2/extension/IAdvancedExtenderImpl.aidl
        frameworks/base/core/java/android/hardware/camera2/extension/IImageCaptureExtenderImpl.aidl
        frameworks/base/core/java/android/hardware/camera2/extension/IPreviewExtenderImpl.aidl
```

### 64.6.5 扩展代理服务

相机扩展由 OEM 提供的 APK 交付，这些 APK 通过代理服务暴露其功能：

```
Source: frameworks/base/core/java/android/hardware/camera2/extension/ICameraExtensionsProxyService.aidl
```

扩展发现过程：

```mermaid
graph TD
    A[CameraExtensionCharacteristics] -->|bind to| B[ICameraExtensionsProxyService]
    B -->|query| C{Extension Type?}
    C -->|Advanced| D[IAdvancedExtenderImpl]
    C -->|Basic| E["IImageCaptureExtenderImpl<br/>+ IPreviewExtenderImpl"]
    D -->|isExtensionAvailable| F[Check hardware capability]
    E -->|isExtensionAvailable| F
    F -->|true| G[Extension available]
    F -->|false| H[Extension unavailable]
```

### 64.6.6 扩展捕获回调

`CameraExtensionSession.ExtensionCaptureCallback` 提供了扩展特定的生命周期回调：

```java
ExtensionCaptureCallback callback = new ExtensionCaptureCallback() {
    @Override
    public void onCaptureStarted(CameraExtensionSession session,
            CaptureRequest request, long timestamp) {
        // Shutter moment -- play sound, update UI
    }

    @Override
    public void onCaptureProcessStarted(CameraExtensionSession session,
            CaptureRequest request) {
        // Multi-frame capture complete, post-processing has begun
        // This is when the extension algorithm starts running
    }

    @Override
    public void onCaptureFailed(CameraExtensionSession session,
            CaptureRequest request) {
        // Extension capture failed
    }

    @Override
    public void onCaptureResultAvailable(CameraExtensionSession session,
            CaptureRequest request, TotalCaptureResult result) {
        // Result metadata available (API 34+)
    }
};
```

### 64.6.7 扩展元数据支持

从 Android 14 开始，扩展可以报告并接受 Camera2 元数据键的子集：

```java
// Query supported request keys for an extension
Set<CaptureRequest.Key> requestKeys =
    extChars.getAvailableCaptureRequestKeys(EXTENSION_NIGHT);

// Query available result keys
Set<CaptureResult.Key> resultKeys =
    extChars.getAvailableCaptureResultKeys(EXTENSION_NIGHT);

// Extensions may support keys like:
// - CONTROL_ZOOM_RATIO
// - CONTROL_AF_MODE
// - CONTROL_AE_MODE
// - JPEG_QUALITY
// - JPEG_ORIENTATION
```

### 64.6.8 扩展强度控制（Android 15+）

Android 15 增加了扩展强度控制，允许应用程序调整扩展效果的强度。强度是每个请求的控制项，即 `CaptureRequest.EXTENSION_STRENGTH`，为 `0` 到 `100` 范围内的单个整数，其中 `0` 表示“不应用后处理，返回普通帧”，`100` 表示最大效果。仅当该键出现在扩展的 `getAvailableCaptureRequestKeys()` 列表中时可用，因此应用程序必须检查该列表，而不是假定该控制存在：

```
Source: frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java
  → EXTENSION_STRENGTH ("android.extension.strength")
```

```java
// Check whether the chosen extension accepts a strength control
Set<CaptureRequest.Key> requestKeys =
    extChars.getAvailableCaptureRequestKeys(
        CameraExtensionCharacteristics.EXTENSION_BOKEH);

if (requestKeys.contains(CaptureRequest.EXTENSION_STRENGTH)) {
    CaptureRequest.Builder builder =
        cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE);
    builder.set(CaptureRequest.EXTENSION_STRENGTH, 75);  // 75% effect
}
```

其解释取决于扩展：对于 `EXTENSION_BOKEH`，强度控制模糊量；对于 `EXTENSION_HDR` 和 `EXTENSION_NIGHT`，它控制合并的帧数和结果的亮度；对于 `EXTENSION_FACE_RETOUCH`，它控制化妆平滑量。如果客户端省略该值，扩展会选择一个默认值，并在相应的捕获结果中返回。

### 64.6.9 扩展后置预览

后置预览提供快速、较低分辨率的预览图像，同时扩展处理全分辨率输出：

```mermaid
sequenceDiagram
    participant App as Application
    participant EXT as CameraExtensionSession
    participant HAL as Extension HAL

    App->>EXT: capture(request)
    EXT->>HAL: Begin multi-frame capture
    HAL-->>EXT: Postview image (quick, lower quality)
    EXT-->>App: onCaptureProcessProgressed(100%)
    Note over App: Display postview as thumbnail
    HAL->>HAL: Full post-processing...
    HAL-->>EXT: Final high-quality image
    EXT-->>App: onCaptureResultAvailable()
    Note over App: Replace postview with final image
```

此模式可见于 Google 相机和类似应用中——稍显模糊的预览会立即显示，然后在处理完成时变清晰。

### 64.6.10 扩展延迟

扩展可以报告其预期的捕获延迟：

```java
// Get estimated capture latency range (milliseconds)
Range<Long> latencyRange = extChars.getEstimatedCaptureLatencyRangeMillis(
    EXTENSION_NIGHT, captureSize, outputFormat
);
// e.g., Range(2000, 5000) means 2-5 seconds for night mode
```

这允许应用程序在多帧捕获和后处理阶段显示进度指示器。

---
## 64.7 Camera NDK（相机 NDK）

### 64.7.1 NDK Camera API 概述

Camera NDK（`libcamera2ndk.so`）为原生应用提供了对 Camera2 pipeline（相机2管线）的 C 语言访问接口。它通过 C 函数前缀镜像了 Java API 的结构：

```
Source: frameworks/av/camera/ndk/NdkCameraManager.cpp
        frameworks/av/camera/ndk/NdkCameraDevice.cpp
        frameworks/av/camera/ndk/NdkCameraCaptureSession.cpp
        frameworks/av/camera/ndk/NdkCaptureRequest.cpp
        frameworks/av/camera/ndk/NdkCameraMetadata.cpp
```

头文件：

```
Source: frameworks/av/camera/ndk/include/camera/NdkCameraManager.h
        frameworks/av/camera/ndk/include/camera/NdkCameraDevice.h
        frameworks/av/camera/ndk/include/camera/NdkCameraCaptureSession.h
        frameworks/av/camera/ndk/include/camera/NdkCaptureRequest.h
        frameworks/av/camera/ndk/include/camera/NdkCameraMetadata.h
        frameworks/av/camera/ndk/include/camera/NdkCameraError.h
```

### 64.7.2 NDK API 映射

| Java API | NDK 结构体 / 函数前缀 | 头文件 |
|----------|------------------------------|--------|
| `CameraManager` | `ACameraManager_*` | `NdkCameraManager.h` |
| `CameraDevice` | `ACameraDevice_*` | `NdkCameraDevice.h` |
| `CameraCaptureSession` | `ACameraCaptureSession_*` | `NdkCameraCaptureSession.h` |
| `CaptureRequest` | `ACaptureRequest_*` | `NdkCaptureRequest.h` |
| `CameraMetadata` | `ACameraMetadata_*` | `NdkCameraMetadata.h` |
| `CaptureResult` | 使用 `ACameraMetadata` | `NdkCameraMetadata.h` |

### 64.7.3 NDK 相机生命周期

```c
// 1. Get camera manager
ACameraManager* manager = ACameraManager_create();

// 2. Get camera ID list
ACameraIdList* cameraIdList = NULL;
ACameraManager_getCameraIdList(manager, &cameraIdList);
const char* cameraId = cameraIdList->cameraIds[0];

// 3. Get camera characteristics
ACameraMetadata* characteristics = NULL;
ACameraManager_getCameraCharacteristics(manager, cameraId, &characteristics);

// 4. Open camera
ACameraDevice* device = NULL;
ACameraDevice_StateCallbacks deviceCallbacks = {
    .context = myContext,
    .onDisconnected = onDeviceDisconnected,
    .onError = onDeviceError,
};
ACameraManager_openCamera(manager, cameraId, &deviceCallbacks, &device);

// 5. Create capture request
ACaptureRequest* request = NULL;
ACameraDevice_createCaptureRequest(device, TEMPLATE_PREVIEW, &request);

// 6. Create output
ACaptureSessionOutput* output = NULL;
ACaptureSessionOutput_create(previewWindow, &output);
ACaptureSessionOutputContainer* outputs = NULL;
ACaptureSessionOutputContainer_create(&outputs);
ACaptureSessionOutputContainer_add(outputs, output);

// 7. Add target to request
ACameraOutputTarget* target = NULL;
ACameraOutputTarget_create(previewWindow, &target);
ACaptureRequest_addTarget(request, target);

// 8. Create capture session
ACameraCaptureSession* session = NULL;
ACameraCaptureSession_stateCallbacks sessionCallbacks = {
    .context = myContext,
    .onClosed = onSessionClosed,
    .onReady = onSessionReady,
    .onActive = onSessionActive,
};
ACameraDevice_createCaptureSession(device, outputs, &sessionCallbacks, &session);

// 9. Start repeating request
ACameraCaptureSession_setRepeatingRequest(session, NULL, 1, &request, NULL);
```

### 64.7.4 NDK 捕获回调

```c
ACameraCaptureSession_captureCallbacks captureCallbacks = {
    .context = myContext,
    .onCaptureStarted = onCaptureStarted,
    .onCaptureProgressed = NULL,
    .onCaptureCompleted = onCaptureCompleted,
    .onCaptureFailed = onCaptureFailed,
    .onCaptureSequenceCompleted = onCaptureSequenceCompleted,
    .onCaptureSequenceAborted = onCaptureSequenceAborted,
    .onCaptureBufferLost = NULL,
};

void onCaptureCompleted(void* context,
        ACameraCaptureSession* session,
        ACaptureRequest* request,
        const ACameraMetadata* result) {
    // Read result metadata
    ACameraMetadata_const_entry entry;
    ACameraMetadata_getConstEntry(result, ACAMERA_SENSOR_TIMESTAMP, &entry);
    int64_t timestamp = entry.data.i64[0];
}
```

### 64.7.5 NDK 到 Framework 的映射

在内部，NDK 相机调用与 Java API 一样，都经过相同的 `CameraService`。NDK 实现封装了 `ICameraDeviceUser`：

```mermaid
graph TD
    subgraph NDKL["NDK Layer"]
        NC[NdkCameraDevice.cpp]
        NI[impl/ACameraDevice.cpp]
    end

    subgraph BIPC["Binder IPC"]
        BINDER[ICameraDeviceUser.aidl]
    end

    subgraph CSV["Camera Service"]
        CDC[CameraDeviceClient]
        C3D[Camera3Device]
    end

    NC --> NI
    NI -->|Binder| BINDER
    BINDER --> CDC
    CDC --> C3D
```

NDK 使用相同的请求模板（request templates）、相同的元数据标签空间（metadata tag space，前缀为 `ACAMERA_` 而非 `CaptureRequest.`）以及相同的错误码（映射为 `camera_status_t` 枚举值）。

### 64.7.6 NDK Window 目标（Window Targets）

NDK 相机使用 `ANativeWindow` 作为曲面（surface）抽象。通常从以下方式获取：

- `ANativeWindow_fromSurface()` —— 通过 JNI 传入的 Java `Surface`
- `ASurfaceTexture_acquireANativeWindow()` —— 从 `ASurfaceTexture` 获取
- `AImageReader_getWindow()` —— 从用于 CPU 处理的 `AImageReader` 获取

```c
// Using AImageReader with NDK camera
AImageReader* imageReader = NULL;
AImageReader_new(width, height, AIMAGE_FORMAT_JPEG, maxImages, &imageReader);

AImageReader_ImageListener listener = {
    .context = myContext,
    .onImageAvailable = onImageAvailable,
};
AImageReader_setImageListener(imageReader, &listener);

ANativeWindow* readerWindow = NULL;
AImageReader_getWindow(imageReader, &readerWindow);
// Use readerWindow as a capture target
```

### 64.7.7 NDK 物理相机访问（Physical Camera Access）

NDK 相机 API 也支持多相机特性（API 级别 29+）：

```c
// Get physical camera IDs
ACameraMetadata* chars = NULL;
ACameraManager_getCameraCharacteristics(manager, logicalCameraId, &chars);

ACameraMetadata_const_entry physicalCameraIds;
ACameraMetadata_getConstEntry(chars,
    ACAMERA_LOGICAL_MULTI_CAMERA_PHYSICAL_IDS, &physicalCameraIds);

// Create a physical-camera-aware capture request: the trailing array
// lists the physical IDs whose per-camera settings the request may carry.
ACaptureRequest* request = NULL;
const char* physicalIds[] = {"2", "4"};
ACameraDevice_createCaptureRequest_withPhysicalIds(
    device, TEMPLATE_PREVIEW,
    2, physicalIds,
    &request);

// Per-physical-camera settings are written with the
// ACaptureRequest_setEntry_physicalCamera_* family, keyed by physical ID:
uint8_t aeMode = ACAMERA_CONTROL_AE_MODE_ON;
ACaptureRequest_setEntry_physicalCamera_u8(
    request, "2", ACAMERA_CONTROL_AE_MODE, 1, &aeMode);
```

本章之前的 Java 示例使用 `OutputConfiguration.setPhysicalCameraId()` 将整个流（stream）绑定到某个传感器；在 NDK 层，相同的路由通过正常添加输出目标，并使用 `_physicalCamera_*` 设置器（setters）提供每个物理相机的设置来实现。

### 64.7.8 NDK 元数据访问（Metadata Access）

NDK 通过标签常量（tag constants）提供类型化的元数据访问：

```c
// Read characteristics
ACameraMetadata_const_entry entry;

// Get sensor orientation
ACameraMetadata_getConstEntry(chars, ACAMERA_SENSOR_ORIENTATION, &entry);
int32_t orientation = entry.data.i32[0];

// Get supported output sizes for a format
ACameraMetadata_getConstEntry(chars,
    ACAMERA_SCALER_AVAILABLE_STREAM_CONFIGURATIONS, &entry);
// Entry contains quads of [format, width, height, input]
for (uint32_t i = 0; i < entry.count; i += 4) {
    int32_t format = entry.data.i32[i];
    int32_t width = entry.data.i32[i + 1];
    int32_t height = entry.data.i32[i + 2];
    int32_t isInput = entry.data.i32[i + 3];
    if (format == AIMAGE_FORMAT_JPEG && !isInput) {
        // Available JPEG output size: width x height
    }
}

// Set capture request parameters
uint8_t aeMode = ACAMERA_CONTROL_AE_MODE_ON;
ACaptureRequest_setEntry_u8(request,
    ACAMERA_CONTROL_AE_MODE, 1, &aeMode);

int32_t afRegion[] = {100, 100, 300, 300, 1000};  // x,y,w,h,weight
ACaptureRequest_setEntry_i32(request,
    ACAMERA_CONTROL_AF_REGIONS, 5, afRegion);

float zoomRatio = 2.0f;
ACaptureRequest_setEntry_float(request,
    ACAMERA_CONTROL_ZOOM_RATIO, 1, &zoomRatio);
```

### 64.7.9 NDK 错误处理（Error Handling）

NDK 相机返回 `camera_status_t` 错误码：

| 错误码 | 值 | 含义 |
|------------|-------|---------|
| `ACAMERA_OK` | 0 | 成功 |
| `ACAMERA_ERROR_UNKNOWN` | -10000 | 未指定的失败（`ACAMERA_ERROR_BASE`） |
| `ACAMERA_ERROR_INVALID_PARAMETER` | -10001 | 无效参数 |
| `ACAMERA_ERROR_CAMERA_DISCONNECTED` | -10002 | 相机断开连接 |
| `ACAMERA_ERROR_NOT_ENOUGH_MEMORY` | -10003 | 内存分配失败 |
| `ACAMERA_ERROR_METADATA_NOT_FOUND` | -10004 | 元数据键未在结果中 |
| `ACAMERA_ERROR_CAMERA_DEVICE` | -10005 | 致命的相机设备错误 |
| `ACAMERA_ERROR_CAMERA_SERVICE` | -10006 | 相机服务错误 |
| `ACAMERA_ERROR_SESSION_CLOSED` | -10007 | 捕获会话已关闭 |
| `ACAMERA_ERROR_INVALID_OPERATION` | -10008 | 无效的内部操作 |
| `ACAMERA_ERROR_STREAM_CONFIGURE_FAIL` | -10009 | 不支持的流配置 |
| `ACAMERA_ERROR_CAMERA_IN_USE` | -10010 | 相机已打开 |
| `ACAMERA_ERROR_MAX_CAMERA_IN_USE` | -10011 | 同时使用的相机达到上限 |
| `ACAMERA_ERROR_CAMERA_DISABLED` | -10012 | 相机被策略禁用 |
| `ACAMERA_ERROR_PERMISSION_DENIED` | -10013 | 无相机权限 |
| `ACAMERA_ERROR_UNSUPPORTED_OPERATION` | -10014 | 不支持的操作 |

```
Source: frameworks/av/camera/ndk/include/camera/NdkCameraError.h
```

---
## 64.8 多客户端共享会话（Android 17）

在 Android 17 之前，相机是一种独占资源：恰好一个客户端持有给定的相机 ID，更高优先级的客户端只能通过驱逐当前所有者来获取它（第 64.2.3 节）。Android 17 新增了可选加入的 **共享模式（shared mode）**，在此模式下多个客户端可以同时持有同一台相机，并遵循单一的共享流配置。这适用于大屏视频会议等场景，系统「特效」层和应用层需要同时获取相同的传感器帧。

### 64.8.1 在共享模式下打开相机

共享模式是一项特权功能，需要客户端主动选择。应用首先询问设备是否支持该功能，然后通过 `openCamera` 的共享变体打开：

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraManager.java
  → isCameraDeviceSharingSupported(String)
  → openSharedCamera(String, Executor, CameraDevice.StateCallback)
```

```java
// Both APIs are @SystemApi and require SYSTEM_CAMERA + CAMERA permissions.
if (cameraManager.isCameraDeviceSharingSupported(cameraId)) {
    cameraManager.openSharedCamera(cameraId, executor, new CameraDevice.StateCallback() {
        @Override
        public void onOpenedInSharedMode(CameraDevice camera, boolean isPrimaryClient) {
            // isPrimaryClient tells this client whether it currently controls capture.
        }
        @Override
        public void onClientSharedAccessPriorityChanged(
                CameraDevice camera, boolean isPrimaryClient) {
            // Primary/secondary status can flip as higher-priority clients come and go.
        }
        @Override public void onOpened(CameraDevice camera) { /* non-shared path */ }
        @Override public void onDisconnected(CameraDevice camera) { camera.close(); }
        @Override public void onError(CameraDevice camera, int error) { camera.close(); }
    });
}
```

当 `isCameraDeviceSharingSupported` 返回 false 时，`openSharedCamera` 会被拒绝并抛出 `UnsupportedOperationException`，并且它同时需要 `android.permission.SYSTEM_CAMERA` 和 `android.permission.CAMERA` 权限。两个新的 `StateCallback` 钩子——`onOpenedInSharedMode()` 和 `onClientSharedAccessPriorityChanged()`——定义在 `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` 中。

### 64.8.2 主客户端与次要客户端

在所有以共享模式打开相机的客户端中，恰好有一个是 **主（primary）** 客户端，其余都是 **次要（secondary）** 客户端。优先级的计算基于与驱逐策略相同的两个信号：进程状态和内存不足评分，因此前台或系统客户端的优先级高于后台客户端。随着客户端加入或离开，主客户端可能发生变化，每个客户端都会通过 `onClientSharedAccessPriorityChanged()` 收到通知。

两种角色的能力差异显著：

| 能力 | 主客户端 | 次要客户端 |
|------|----------|------------|
| 创建捕获请求，设置任意捕获参数 | 是 | 否 |
| `capture` / `setRepeatingRequest` / `stopRepeating` | 是 | 否 |
| `startStreaming` / `stopStreaming`（默认参数） | 是 | 是 |
| `captureBurst` / `setRepeatingBurst` / `switchToOffline` / `prepare` | 否（共享会话中不支持） | 否 |

次要客户端不能创建捕获请求；它们只能通过 `startStreaming(List<Surface>)` 要求会话使用默认参数将帧传输到自己的 Surface，并通过 `stopStreaming()` 停止。

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraSharedCaptureSession.java
  → startStreaming(List<Surface>, ...) / stopStreaming()
```

### 64.8.3 共享捕获会话

当以共享模式打开相机时，唯一合法的会话类型是 `SessionConfiguration.SESSION_SHARED`；任何其他值都会抛出 `IllegalArgumentException`。得到的 `CameraCaptureSession` 可以转换为 `CameraSharedCaptureSession`。

```
Source: frameworks/base/core/java/android/hardware/camera2/params/SessionConfiguration.java
  → SESSION_SHARED = CameraDevice.SESSION_OPERATION_MODE_SHARED
```

至关重要的是，共享会话不允许每个客户端选择自己的流几何参数。每个客户端必须使用通过 `CameraCharacteristics.SHARED_SESSION_CONFIGURATION`（第 64.9.1 节）公开的单一设备发布配置；提供任何其他输出配置都会导致会话创建失败。框架根据相机服务解析的供应商 XML 文件合成该键：

```
Source: frameworks/av/services/camera/libcameraservice/config/SharedSessionConfigReader.h
        frameworks/av/services/camera/libcameraservice/config/SharedSessionConfigUtils.h
```

`SharedSessionConfigReader::SharedSessionConfig` 捕获一个允许的输出：Surface 类型、宽度、高度、可选的物理相机 ID、流用例、时间戳基准、镜像模式、读出时间戳标志、格式、用途和数据空间，全部由 `parseSharedSessionConfig()` 从共享会话 XML 中解析得到。

### 64.8.4 通过服务的共享模式

Binder 接口新增了显式的 `sharedMode` 标志。`ICameraService.connectDevice()` 现在接受一个尾随的 `boolean sharedMode` 参数，`ICameraDeviceUser` 公开了 `isPrimaryClient()` 方法供客户端查询自己的角色；`ICameraDeviceCallbacks` 则将 `onClientSharedAccessPriorityChanged(boolean primaryClient)` 通知传回框架。

```
Source: frameworks/av/camera/aidl/android/hardware/ICameraService.aidl
  → connectDevice(..., boolean sharedMode)
        frameworks/av/camera/aidl/android/hardware/camera2/ICameraDeviceUser.aidl
  → isPrimaryClient()
        frameworks/av/camera/aidl/android/hardware/camera2/ICameraDeviceCallbacks.aidl
  → onClientSharedAccessPriorityChanged(boolean primaryClient)
```

在相机服务内部，`CameraService` 将 `sharedMode` 标志贯穿所有连接路径，跟踪共享每台相机的 PID 集合，并保持它们的相对优先级同步。下图显示了完整的共享模式连接过程，次要客户端稍后加入：

```mermaid
sequenceDiagram
    participant A1 as Primary App
    participant A2 as Secondary App
    participant CS as CameraService (C++)
    participant CDC as CameraDeviceClient
    participant HAL as Camera HAL

    A1->>CS: connectDevice(sharedMode=true)
    CS->>CS: makeClient(sharedMode=true)
    CS->>CDC: initialize() — first shared client
    CS-->>A1: onOpenedInSharedMode(isPrimaryClient=true)

    A2->>CS: connectDevice(sharedMode=true)
    CS->>CS: addSharedClientPid() + updateSharedClientAccessPriorities()
    CS-->>A2: onOpenedInSharedMode(isPrimaryClient=false)

    A1->>CDC: setRepeatingRequest(preview)
    CDC->>HAL: processCaptureRequest
    A2->>CDC: startStreaming(secondarySurfaces)
    CDC->>CDC: matchSharedStreamingRequest()
    Note over CS: If A2 gains higher priority, primary flips
    CS-->>A1: onClientSharedAccessPriorityChanged(false)
    CS-->>A2: onClientSharedAccessPriorityChanged(true)
```

`CameraService` 提供了支持机制，包括 `getHighestPrioritySharedClient()`、`addSharedClientPid()` / `removeSharedClientPid()`、`updateSharedClientAccessPriorities()` 和 `notifySharedClientPrioritiesChanged()`，全部声明在 `frameworks/av/services/camera/libcameraservice/CameraService.h` 中。在客户端一侧，`CameraDeviceClient` 跟踪共享流式请求和共享请求映射（`mSharedStreamingRequest`、`mSharedRequestMap`），并实现 `isPrimaryClient()`。

```
Source: frameworks/av/services/camera/libcameraservice/api2/CameraDeviceClient.h
  → isPrimaryClient(), matchSharedStreamingRequest(), matchSharedCaptureRequest()
```

### 64.8.5 NDK 中的共享模式

原生 API 与 Java 层镜像。`ACameraManager_isCameraDeviceSharingSupported()` 报告支持情况，`ACameraManager_openSharedCamera()` 以共享模式打开相机，次要客户端通过 `ACameraCaptureSessionShared_startStreaming()` / `ACameraCaptureSessionShared_stopStreaming()`（以及逻辑多相机变体 `ACameraCaptureSessionShared_logicalCamera_startStreaming()`）驱动帧传输。

```
Source: frameworks/av/camera/ndk/include/camera/NdkCameraManager.h
  → ACameraManager_openSharedCamera, ACameraManager_isCameraDeviceSharingSupported
        frameworks/av/camera/ndk/include/camera/NdkCameraCaptureSession.h
  → ACameraCaptureSessionShared_startStreaming / _stopStreaming
```

---
## 64.9 新的相机元数据区段（Android 17）

相机元数据标签空间被划分为编号的**区段**（每个子系统一个：控制、传感器、镜头、缩放器等），每个区段占据标签命名空间的16位空间。Android 17 在 `system/media/camera/include/system/camera_metadata_tags.h` 的全局枚举中新增了两个区段，紧接在 `ANDROID_SECTION_COUNT` 之前：

```
Source: system/media/camera/include/system/camera_metadata_tags.h
  → ANDROID_SHARED_SESSION, ANDROID_DESKTOP_EFFECTS (then ANDROID_SECTION_COUNT)
        system/media/camera/docs/metadata_definitions.xml
  → <section name="sharedSession">, <section name="desktopEffects">
```

这两个相同的区段被镜像到 HAL 的元数据 AIDL 中（`hardware/interfaces/camera/metadata/aidl/.../CameraMetadataSection.aidl`），以保持框架和 HAL 标签命名空间一致。

### 64.9.1 sharedSession 区段

该区段支持第64.8节中的共享会话功能。它定义了设备允许的单一共享配置：

| 标签 | 类型 | 可见性 | 用途 |
|-----|------|-----------|---------|
| `ANDROID_SHARED_SESSION_COLOR_SPACE` | 枚举 | 仅框架 | 所有共享输出使用的色彩空间（`UNSPECIFIED`、`SRGB`、`DISPLAY_P3`、`BT2020_HLG`） |
| `ANDROID_SHARED_SESSION_OUTPUT_CONFIGURATIONS` | int64[] | 仅框架 | 允许的共享输出打包列表（表面类型、尺寸、格式、镜像模式、读取时间戳标志、时间戳基准、数据空间、用途、流用例、物理ID） |

这两个原始标签均不由 HAL 设置：它们由 Android 相机框架在相机可以以共享模式打开时生成。然后，它们作为合成的 `@SystemApi` 键 `CameraCharacteristics.SHARED_SESSION_CONFIGURATION` 暴露给系统客户端，其值是一个 `SharedSessionConfiguration` 对象，列举了允许的输出配置。

```
Source: frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java
  → SHARED_SESSION_COLOR_SPACE, SHARED_SESSION_OUTPUT_CONFIGURATIONS,
    SHARED_SESSION_CONFIGURATION (@SystemApi, @SyntheticKey)
        frameworks/base/core/java/android/hardware/camera2/params/SharedSessionConfiguration.java
```

### 64.9.2 desktopEffects 区段

`desktopEffects` 区段暴露了由相机设备本身应用的大屏视频会议特效，位于 `desktop_effects` aconfig 标志之后。其所有标签均为 `system` 可见性，因此不属于公共 SDK 的一部分。设备通过 `ANDROID_DESKTOP_EFFECTS_CAPABILITIES` 告知它可以应用哪些特效：

| 能力 | 控制标签 | 模式 |
|-----------|-------------|-------|
| `BACKGROUND_BLUR` | `ANDROID_DESKTOP_EFFECTS_BACKGROUND_BLUR_MODE` | `OFF`、`LIGHT`、`FULL` |
| `FACE_RETOUCH` | `ANDROID_DESKTOP_EFFECTS_FACE_RETOUCH_MODE`（+ `_FACE_RETOUCH_STRENGTH`） | `OFF`、`ON` |
| `PORTRAIT_RELIGHT` | `ANDROID_DESKTOP_EFFECTS_PORTRAIT_RELIGHT_MODE` | `OFF`、`ON` |

静态数组 `ANDROID_DESKTOP_EFFECTS_BACKGROUND_BLUR_MODES` 列出了设备支持的模糊模式；只有当 `BACKGROUND_BLUR` 出现在能力列表中时，该键才存在。面部修饰带有一个可选的 `ANDROID_DESKTOP_EFFECTS_FACE_RETOUCH_STRENGTH` 字节。

```
Source: system/media/camera/docs/metadata_definitions.xml
  → <section name="desktopEffects"> (aconfig_flag="desktop_effects")
        hardware/interfaces/camera/metadata/aidl/android/hardware/camera/metadata/
  → DesktopEffectsCapabilities.aidl, DesktopEffectsBackgroundBlurMode.aidl,
    DesktopEffectsFaceRetouchMode.aidl, DesktopEffectsPortraitRelightMode.aidl
```

由于这些特效在相机设备内部运行，而非在应用端扩展中，它们与第64.6节中的相机扩展不同：这里相同的概念性操作（模糊、修饰、补光）成为一级、由 HAL 报告的元数据控制，专用于系统会议表面。

---
## 64.10 动手做

### 练习 64.1：相机设备枚举

枚举设备上的所有相机并打印其特性：

```java
import android.hardware.camera2.*;
import android.util.Size;

public class CameraEnumerator {

    public void enumerateCameras(CameraManager cameraManager) throws Exception {
        String[] cameraIds = cameraManager.getCameraIdList();
        System.out.println("Found " + cameraIds.length + " cameras:");

        for (String id : cameraIds) {
            CameraCharacteristics chars =
                cameraManager.getCameraCharacteristics(id);

            // Facing direction
            Integer facing = chars.get(CameraCharacteristics.LENS_FACING);
            String facingStr = facing == CameraCharacteristics.LENS_FACING_FRONT
                ? "FRONT" : facing == CameraCharacteristics.LENS_FACING_BACK
                ? "BACK" : "EXTERNAL";

            // Hardware level
            Integer hwLevel = chars.get(
                CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL);
            String levelStr;
            switch (hwLevel) {
                case CameraMetadata.INFO_SUPPORTED_HARDWARE_LEVEL_LEGACY:
                    levelStr = "LEGACY"; break;
                case CameraMetadata.INFO_SUPPORTED_HARDWARE_LEVEL_LIMITED:
                    levelStr = "LIMITED"; break;
                case CameraMetadata.INFO_SUPPORTED_HARDWARE_LEVEL_FULL:
                    levelStr = "FULL"; break;
                case CameraMetadata.INFO_SUPPORTED_HARDWARE_LEVEL_3:
                    levelStr = "LEVEL_3"; break;
                case CameraMetadata.INFO_SUPPORTED_HARDWARE_LEVEL_EXTERNAL:
                    levelStr = "EXTERNAL"; break;
                default: levelStr = "UNKNOWN"; break;
            }

            // Physical cameras
            Set<String> physicalIds = chars.getPhysicalCameraIds();

            // Max JPEG size
            StreamConfigurationMap map = chars.get(
                CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
            Size[] jpegSizes = map.getOutputSizes(ImageFormat.JPEG);
            Size maxJpeg = jpegSizes[0]; // First is largest

            System.out.println("Camera " + id + ":");
            System.out.println("  Facing: " + facingStr);
            System.out.println("  HW Level: " + levelStr);
            System.out.println("  Max JPEG: " + maxJpeg);
            System.out.println("  Physical cameras: " + physicalIds);

            // Zoom range (API 30+)
            Range<Float> zoomRange = chars.get(
                CameraCharacteristics.CONTROL_ZOOM_RATIO_RANGE);
            if (zoomRange != null) {
                System.out.println("  Zoom range: " + zoomRange);
            }
        }
    }
}
```

**观察要点：**

- 逻辑相机如何报告物理相机 ID
- 「硬件等级（hardware level）」与可用功能之间的关系
- 指示多相机拼接的变焦比例范围

---

### 练习 64.2：预览 + 静态拍照流水线

构建一个最小的预览 + 静态拍照流水线：

```java
import android.hardware.camera2.*;
import android.media.ImageReader;
import android.view.SurfaceHolder;

public class MinimalCameraCapture {

    private CameraDevice mCamera;
    private CameraCaptureSession mSession;
    private ImageReader mImageReader;

    public void startCamera(CameraManager manager, String cameraId,
            SurfaceHolder previewHolder) throws Exception {

        // Step 1: Create ImageReader for JPEG capture
        CameraCharacteristics chars =
            manager.getCameraCharacteristics(cameraId);
        StreamConfigurationMap map = chars.get(
            CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        Size maxJpeg = map.getOutputSizes(ImageFormat.JPEG)[0];
        mImageReader = ImageReader.newInstance(
            maxJpeg.getWidth(), maxJpeg.getHeight(),
            ImageFormat.JPEG, 2);

        mImageReader.setOnImageAvailableListener(reader -> {
            Image image = reader.acquireLatestImage();
            if (image != null) {
                // Process JPEG data
                System.out.println("Got JPEG: " +
                    image.getWidth() + "x" + image.getHeight());
                image.close();
            }
        }, backgroundHandler);

        // Step 2: Open camera
        manager.openCamera(cameraId, new CameraDevice.StateCallback() {
            @Override
            public void onOpened(CameraDevice camera) {
                mCamera = camera;
                createSession(previewHolder.getSurface());
            }
            @Override
            public void onDisconnected(CameraDevice camera) {
                camera.close();
            }
            @Override
            public void onError(CameraDevice camera, int error) {
                camera.close();
            }
        }, backgroundHandler);
    }

    private void createSession(Surface previewSurface) {
        try {
            // Step 3: Create session with preview + JPEG outputs
            SessionConfiguration config = new SessionConfiguration(
                SessionConfiguration.SESSION_REGULAR,
                Arrays.asList(
                    new OutputConfiguration(previewSurface),
                    new OutputConfiguration(mImageReader.getSurface())
                ),
                executor,
                new CameraCaptureSession.StateCallback() {
                    @Override
                    public void onConfigured(CameraCaptureSession session) {
                        mSession = session;
                        startPreview(previewSurface);
                    }
                    @Override
                    public void onConfigureFailed(CameraCaptureSession session) {
                        System.err.println("Session configuration failed!");
                    }
                }
            );
            mCamera.createCaptureSession(config);
        } catch (CameraAccessException e) {
            e.printStackTrace();
        }
    }

    private void startPreview(Surface previewSurface) {
        try {
            // Step 4: Start repeating preview request
            CaptureRequest.Builder previewBuilder =
                mCamera.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            previewBuilder.addTarget(previewSurface);
            mSession.setRepeatingRequest(previewBuilder.build(),
                null, backgroundHandler);
        } catch (CameraAccessException e) {
            e.printStackTrace();
        }
    }

    public void captureStillPhoto() {
        try {
            // Step 5: Submit single still capture request
            CaptureRequest.Builder captureBuilder =
                mCamera.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE);
            captureBuilder.addTarget(mImageReader.getSurface());
            captureBuilder.set(CaptureRequest.JPEG_QUALITY, (byte) 95);

            mSession.capture(captureBuilder.build(),
                new CameraCaptureSession.CaptureCallback() {
                    @Override
                    public void onCaptureCompleted(
                            CameraCaptureSession session,
                            CaptureRequest request,
                            TotalCaptureResult result) {
                        Long exposureTime = result.get(
                            CaptureResult.SENSOR_EXPOSURE_TIME);
                        Integer sensitivity = result.get(
                            CaptureResult.SENSOR_SENSITIVITY);
                        System.out.println("Captured! Exposure: " +
                            exposureTime + "ns, ISO: " + sensitivity);
                    }
                }, backgroundHandler);
        } catch (CameraAccessException e) {
            e.printStackTrace();
        }
    }
}
```

**观察要点：**

- 每个操作的异步特性
- 预览作为重复请求运行；拍照是一次性请求
- 必须事先使用所有「Surface」配置会话
- JPEG 图像通过 `ImageReader` 接收

---

### 练习 64.3：YUV 帧分析流水线

在预览的同时添加使用 YUV 流的实时帧分析：

```java
// Create YUV ImageReader for real-time analysis
ImageReader analysisReader = ImageReader.newInstance(
    640, 480,
    ImageFormat.YUV_420_888,
    3  // Triple-buffer
);

analysisReader.setOnImageAvailableListener(reader -> {
    Image image = reader.acquireLatestImage();
    if (image == null) return;

    // Access Y, U, V planes
    Image.Plane yPlane = image.getPlanes()[0];
    Image.Plane uPlane = image.getPlanes()[1];
    Image.Plane vPlane = image.getPlanes()[2];

    ByteBuffer yBuffer = yPlane.getBuffer();
    int yRowStride = yPlane.getRowStride();
    int yPixelStride = yPlane.getPixelStride();

    // Calculate average luminance (simple brightness meter)
    long totalLuminance = 0;
    int pixelCount = 0;
    for (int row = 0; row < image.getHeight(); row += 10) {
        for (int col = 0; col < image.getWidth(); col += 10) {
            totalLuminance += yBuffer.get(row * yRowStride + col) & 0xFF;
            pixelCount++;
        }
    }
    float avgBrightness = (float) totalLuminance / pixelCount;
    System.out.println("Average brightness: " + avgBrightness);

    image.close();  // CRITICAL: always close to return buffer
}, backgroundHandler);
```

**观察要点：**

- `YUV_420_888` 保证了一种与设备无关的 YUV 格式
- 必须遵守「像素步长（PixelStride）」和「行步长（RowStride）」（并非总是连续的）
- `acquireLatestImage()` 会丢弃旧帧，防止流水线堵塞
- `image.close()` 是必须的——不关闭会泄漏缓冲区

---

### 练习 64.4：手动曝光控制

实现手动曝光控制，演示逐帧元数据：

```java
// Check if manual sensor control is available
int[] capabilities = characteristics.get(
    CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES);
boolean hasManualSensor = Arrays.stream(capabilities)
    .anyMatch(c -> c == CameraMetadata
        .REQUEST_AVAILABLE_CAPABILITIES_MANUAL_SENSOR);

if (hasManualSensor) {
    // Get sensor exposure time range
    Range<Long> exposureRange = characteristics.get(
        CameraCharacteristics.SENSOR_INFO_EXPOSURE_TIME_RANGE);
    // e.g., Range(13000, 683709000) = 13us to 683ms

    // Get sensor sensitivity (ISO) range
    Range<Integer> isoRange = characteristics.get(
        CameraCharacteristics.SENSOR_INFO_SENSITIVITY_RANGE);
    // e.g., Range(100, 6400)

    // Create manual exposure request
    CaptureRequest.Builder builder =
        cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_MANUAL);
    builder.addTarget(previewSurface);

    // Set manual AE off and specify exposure + ISO
    builder.set(CaptureRequest.CONTROL_AE_MODE,
        CameraMetadata.CONTROL_AE_MODE_OFF);
    builder.set(CaptureRequest.SENSOR_EXPOSURE_TIME,
        33_333_333L);  // 1/30 second
    builder.set(CaptureRequest.SENSOR_SENSITIVITY, 800);  // ISO 800

    session.setRepeatingRequest(builder.build(),
        new CameraCaptureSession.CaptureCallback() {
            @Override
            public void onCaptureCompleted(
                    CameraCaptureSession session,
                    CaptureRequest request,
                    TotalCaptureResult result) {
                // Verify actual values used
                Long actualExposure = result.get(
                    CaptureResult.SENSOR_EXPOSURE_TIME);
                Integer actualIso = result.get(
                    CaptureResult.SENSOR_SENSITIVITY);
                // These may differ slightly from requested values
            }
        }, handler);
}
```

**观察要点：**

- 手动控制需要 `MANUAL_SENSOR` 能力（FULL 或更高）
- 手动曝光必须将 `CONTROL_AE_MODE` 设置为 `OFF`
- 结果报告的是使用的实际值，可能与请求值不同
- 逐帧控制意味着每帧可以有不同的设置

---

### 练习 64.5：多相机变焦

演示跨越物理相机的平滑变焦：

```java
// Get zoom ratio range
Range<Float> zoomRange = characteristics.get(
    CameraCharacteristics.CONTROL_ZOOM_RATIO_RANGE);
// e.g., Range(0.5, 10.0) for ultra-wide to telephoto

// Smooth zoom animation
float startZoom = 1.0f;
float endZoom = 5.0f;
int steps = 30;

for (int i = 0; i <= steps; i++) {
    float zoom = startZoom + (endZoom - startZoom) * i / steps;

    CaptureRequest.Builder builder =
        cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
    builder.addTarget(previewSurface);
    builder.set(CaptureRequest.CONTROL_ZOOM_RATIO, zoom);

    session.capture(builder.build(),
        new CameraCaptureSession.CaptureCallback() {
            @Override
            public void onCaptureCompleted(
                    CameraCaptureSession session,
                    CaptureRequest request,
                    TotalCaptureResult result) {
                // Check which physical camera is active
                String activePhysicalId = result.get(
                    CaptureResult.LOGICAL_MULTI_CAMERA_ACTIVE_PHYSICAL_ID);
                Float actualZoom = result.get(
                    CaptureResult.CONTROL_ZOOM_RATIO);
                System.out.println("Zoom: " + actualZoom +
                    " Active camera: " + activePhysicalId);
            }
        }, handler);
}
```

**观察要点：**

- 逻辑相机在变焦变化时自动切换物理相机
- `LOGICAL_MULTI_CAMERA_ACTIVE_PHYSICAL_ID` 揭示当前激活的传感器
- 相机之间的过渡是无缝的（ISP 处理颜色/曝光匹配）
- 小于 1.0 的变焦比例表示超广角（如果支持）

---

### 练习 64.6：相机扩展——夜景模式

使用相机扩展拍摄夜景模式照片：

```java
// Check if night mode extension is available
CameraExtensionCharacteristics extChars =
    cameraManager.getCameraExtensionCharacteristics(cameraId);

if (extChars.getSupportedExtensions().contains(
        CameraExtensionCharacteristics.EXTENSION_NIGHT)) {

    // Get supported sizes
    List<Size> nightSizes = extChars.getExtensionSupportedSizes(
        CameraExtensionCharacteristics.EXTENSION_NIGHT, ImageFormat.JPEG);
    Size captureSize = nightSizes.get(0);  // Largest

    // Check latency
    Range<Long> latency = extChars.getEstimatedCaptureLatencyRangeMillis(
        CameraExtensionCharacteristics.EXTENSION_NIGHT,
        captureSize, ImageFormat.JPEG);
    System.out.println("Night mode latency: " + latency + " ms");

    // Create extension session
    OutputConfiguration captureOutput = new OutputConfiguration(
        imageReader.getSurface());
    OutputConfiguration previewOutput = new OutputConfiguration(
        previewSurface);

    ExtensionSessionConfiguration extConfig =
        new ExtensionSessionConfiguration(
            CameraExtensionCharacteristics.EXTENSION_NIGHT,
            Arrays.asList(captureOutput, previewOutput),
            executor,
            new CameraExtensionSession.StateCallback() {
                @Override
                public void onConfigured(CameraExtensionSession session) {
                    // Start preview
                    CaptureRequest.Builder previewBuilder =
                        cameraDevice.createCaptureRequest(
                            CameraDevice.TEMPLATE_PREVIEW);
                    previewBuilder.addTarget(previewSurface);
                    session.setRepeatingRequest(previewBuilder.build(),
                        executor, extensionCallback);

                    // Capture night mode photo
                    CaptureRequest.Builder captureBuilder =
                        cameraDevice.createCaptureRequest(
                            CameraDevice.TEMPLATE_STILL_CAPTURE);
                    captureBuilder.addTarget(imageReader.getSurface());
                    session.capture(captureBuilder.build(),
                        executor, extensionCallback);
                }
                @Override
                public void onClosed(CameraExtensionSession session) {}
                @Override
                public void onConfigureFailed(CameraExtensionSession session) {}
            }
        );

    cameraDevice.createExtensionSession(extConfig);
}
```

**观察要点：**

- 扩展会话完全替代标准拍摄会话
- 夜景模式可能需要几秒钟（由于多帧采集）
- 扩展处理了帧叠加和降噪的所有复杂性
- 并非所有设备都支持扩展；始终检查 `getSupportedExtensions()`

---

### 练习 64.7：NDK 相机预览

使用 C API 实现一个最小的 NDK 相机预览：

```c
#include <camera/NdkCameraManager.h>
#include <camera/NdkCameraDevice.h>
#include <camera/NdkCameraCaptureSession.h>
#include <camera/NdkCaptureRequest.h>

// Global state
static ACameraManager* cameraManager = NULL;
static ACameraDevice* cameraDevice = NULL;
static ACameraCaptureSession* captureSession = NULL;
static ACaptureRequest* captureRequest = NULL;

// Device callbacks
static void onDisconnected(void* ctx, ACameraDevice* dev) {
    LOGI("Camera disconnected");
}
static void onError(void* ctx, ACameraDevice* dev, int err) {
    LOGE("Camera error: %d", err);
}

// Session callbacks
static void onSessionReady(void* ctx, ACameraCaptureSession* session) {
    LOGI("Session ready");
}
static void onSessionActive(void* ctx, ACameraCaptureSession* session) {
    LOGI("Session active");
}
static void onSessionClosed(void* ctx, ACameraCaptureSession* session) {
    LOGI("Session closed");
}

camera_status_t startNdkPreview(ANativeWindow* window) {
    camera_status_t status;

    // Create camera manager
    cameraManager = ACameraManager_create();

    // Get first camera ID
    ACameraIdList* idList = NULL;
    status = ACameraManager_getCameraIdList(cameraManager, &idList);
    if (status != ACAMERA_OK || idList->numCameras < 1) return status;

    const char* cameraId = idList->cameraIds[0];

    // Open camera
    ACameraDevice_StateCallbacks deviceCb = {
        .onDisconnected = onDisconnected,
        .onError = onError,
    };
    status = ACameraManager_openCamera(cameraManager, cameraId,
        &deviceCb, &cameraDevice);
    if (status != ACAMERA_OK) return status;

    // Create request
    status = ACameraDevice_createCaptureRequest(cameraDevice,
        TEMPLATE_PREVIEW, &captureRequest);
    if (status != ACAMERA_OK) return status;

    // Setup output
    ACameraOutputTarget* outputTarget = NULL;
    ACameraOutputTarget_create(window, &outputTarget);
    ACaptureRequest_addTarget(captureRequest, outputTarget);

    ACaptureSessionOutput* sessionOutput = NULL;
    ACaptureSessionOutput_create(window, &sessionOutput);
    ACaptureSessionOutputContainer* outputs = NULL;
    ACaptureSessionOutputContainer_create(&outputs);
    ACaptureSessionOutputContainer_add(outputs, sessionOutput);

    // Create session
    ACameraCaptureSession_stateCallbacks sessionCb = {
        .onReady = onSessionReady,
        .onActive = onSessionActive,
        .onClosed = onSessionClosed,
    };
    status = ACameraDevice_createCaptureSession(cameraDevice,
        outputs, &sessionCb, &captureSession);
    if (status != ACAMERA_OK) return status;

    // Start repeating request
    status = ACameraCaptureSession_setRepeatingRequest(captureSession,
        NULL, 1, &captureRequest, NULL);

    // Cleanup ID list
    ACameraManager_deleteCameraIdList(idList);

    return status;
}

void stopNdkPreview() {
    if (captureSession) {
        ACameraCaptureSession_stopRepeating(captureSession);
        ACameraCaptureSession_close(captureSession);
        captureSession = NULL;
    }
    if (cameraDevice) {
        ACameraDevice_close(cameraDevice);
        cameraDevice = NULL;
    }
    if (cameraManager) {
        ACameraManager_delete(cameraManager);
        cameraManager = NULL;
    }
}
```

**观察要点：**

- NDK API 与 Java API 模式完全镜像
- 资源清理是手动的（没有垃圾回收）
- 所有操作仍通过回调实现异步
- 底层使用的是同一个 `CameraService`

---

### 练习 64.8：使用 dumpsys 追踪相机流水线

使用 `dumpsys` 检查运行中的相机状态：

```bash
# List camera devices and their status
adb shell dumpsys media.camera

# Key sections in the output:
# 1. Camera provider HAL information
# 2. Active camera clients
# 3. Camera device state
# 4. Stream configurations
# 5. Last few capture requests/results
# 6. Error events

# Watch for specific tags during capture
adb shell dumpsys media.camera --watch \
    android.control.aeState \
    android.control.afState \
    android.sensor.exposureTime

# Trace camera HAL calls
adb shell atrace --async_start -c camera
# ... perform camera operations ...
adb shell atrace --async_stop -c camera -o /data/local/tmp/trace.txt
adb pull /data/local/tmp/trace.txt

# Monitor camera framerate
adb shell dumpsys SurfaceFlinger --latency <surface-name>
```

**观察要点：**

- 活跃客户端信息（包名、PID、优先级）
- 流配置详情（分辨率、格式、使用标志）
- 3A 收敛状态实时情况
- 从 HAL 到显示的帧交付延迟

---

### 练习 64.9：源码探索

探索相机源码以理解架构：

```bash
# Count classes in the Camera2 framework API
find frameworks/base/core/java/android/hardware/camera2/ \
    -name "*.java" | wc -l

# Explore the Camera3Device implementation
wc -l frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp
# Typically 5000+ lines -- one of the largest files in the camera service

# Find all capture request metadata keys
grep -r "public static final Key" \
    frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java \
    | wc -l
# Over 100 controllable parameters per frame

# See all stream types
ls frameworks/av/services/camera/libcameraservice/device3/Camera3*Stream*

# Find the HAL interface definition
find hardware/interfaces/camera/device/ -name "ICameraDeviceSession.aidl"

# Examine composite stream implementations
ls frameworks/av/services/camera/libcameraservice/api2/*CompositeStream*
```

**观察要点：**

- 相机子系统的庞大规模（超过 10 万行代码）
- 可用于逐帧控制的元数据键数量
- 针对不同输出格式的多种复合流实现
- AIDL HAL 接口如何映射到框架概念

---
## 总结

Camera2 管道是 AOSP 中最复杂的子系统之一。本章的关键架构洞见如下：

1. **请求-结果模型（Request-result model）**——每一帧都显式请求，结果以异步方式到达，并附带精确的逐帧元数据。

2. **三个进程边界（Three process boundaries）**——从 Java 框架到 `cameraserver`（Binder），从 `cameraserver` 到相机 HAL（AIDL/HIDL），再从 HAL 到硬件。

3. **Camera3Device 是引擎**——它通过专用线程（RequestThread、FrameProcessor、StatusTracker）管理 HAL 生命周期、请求排队、结果路由和流管理。

4. **流（Streams）本质上是 BufferQueue**——每个输出表面都映射到一个 Camera3OutputStream，该输出后端由生产者-消费者缓冲队列支持。

5. **元数据映射器（Metadata mappers）**——应用与 HAL 之间的坐标空间变换（畸变校正、缩放、旋转）以透明方式应用。

6. **扩展（Extensions）在无需替换的前提下扩展**——相机扩展构建于 Camera2 之上，使用相同的基础设施，但增加了 OEM 专用的多帧算法。

7. **NDK 对等（NDK parity）**——NDK 相机 API 通过同一底层服务提供与 Java API 完全相同的功能。

8. **共享模式打破单一所有者规则（Shared mode breaks the single-owner rule）**——Android 17 允许若干特权客户端通过 `openSharedCamera` 同时持有一台相机，其中一个主要客户端驱动拍摄，其余辅助客户端根据单个设备发布的配置使用默认参数进行流式传输。

9. **元数据标签空间扩大**——Android 17 新增了 `sharedSession` 和 `desktopEffects` 部分，后者将系统侧的视频会议效果（背景虚化、面部修饰、人像补光）作为 HAL 报告的控件暴露出来。

下一章是「自定义 ROM 指南」——这是全书的收官之作，通过讲解如何构建、定制和发布你自己的 Android 发行版，将书中的所有内容串联起来。