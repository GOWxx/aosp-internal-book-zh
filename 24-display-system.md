# 第24章：显示系统

Android 显示系统横跨三个主要进程——`system_server`、`surfaceflinger` 和客户端应用——并桥接两种语言（框架层的 Java 和原生合成器的 C++）。其职责涵盖从发现物理面板、在精确 VSYNC 间隔调度帧刷新，到将数百个图形层合成单幅输出图像。本章探讨每个主要子系统：拥有显示生命周期管理的 Java 端 `DisplayManagerService`；组织窗口 Z 序的 `DisplayArea` 层级结构；从硬件中断经 `Choreographer` 的 VSYNC 管线；屏幕旋转与折叠屏管理；显示缺口与圆角处理；SurfaceFlinger 前端重构与 `CompositionEngine`；通过 `BLASTBufferQueue` 的缓冲区管理；虚拟显示与投屏；色彩管理；以及显示电源控制。

已在第13章学习过图形渲染管线、在第20章学习过 system_server 架构的读者会发现，本章将这些基础自然延伸至显示专属领域。

---
## 24.1 显示系统架构

### 24.1.1 三层模型

Android 显示子系统分为三个不同的层，每层运行在不同的进程和地址空间中：

```mermaid
graph TB
    subgraph "Application Process"
        VRI["ViewRootImpl"]
        CH["Choreographer"]
        BBQ["BLASTBufferQueue"]
    end

    subgraph "system_server"
        DMS["DisplayManagerService"]
        WMS["WindowManagerService"]
        DPC["DisplayPowerController"]
        CDS["ColorDisplayService"]
        DSMS["DeviceStateManagerService"]
    end

    subgraph "surfaceflinger"
        SCH["Scheduler"]
        FE["FrontEnd<br/>(LayerLifecycleManager)"]
        CE["CompositionEngine"]
        HWC["HWComposer (HAL)"]
    end

    subgraph "Kernel / Hardware"
        DRM["DRM/KMS"]
        PANEL["Display Panel"]
    end

    VRI -->|"relayout/setFrame"| WMS
    CH -->|"VSYNC callback"| VRI
    BBQ -->|"SurfaceControl.Transaction"| FE
    DMS -->|"DisplayAdapter events"| WMS
    DMS -->|"DisplayPowerRequest"| DPC
    DMS <-->|"device state changes"| DSMS
    WMS -->|"layer state"| FE
    SCH -->|"VSYNC"| CE
    FE -->|"LayerSnapshots"| CE
    CE -->|"HWC calls"| HWC
    HWC -->|"DRM ioctl"| DRM
    DRM -->|"scanout"| PANEL
```

**第1层 —— Framework（system_server）。** `DisplayManagerService` 掌握每个显示器的生命周期。它通过 `DisplayAdapter` 实现发现物理显示器，创建映射到物理 `DisplayDevice` 实例的 `LogicalDisplay` 对象，并通知 `WindowManagerService` 显示器的添加、移除和配置变化。

**第2层 —— 原生合成器（surfaceflinger）。** SurfaceFlinger 通过 `SurfaceControl.Transaction` 接收缓冲区更新，在 VSYNC 上调度合成，并将实际的像素混合委托给硬件合成器 HAL（覆盖平面）或 GPU（通过 RenderEngine 进行客户端合成）。

**第3层 —— 内核（DRM/KMS）。** Linux DRM 子系统管理显示硬件：模式设置、CRTC/编码器/连接器拓扑以及触发合成帧缓冲区扫描输出的页面翻转 ioctl。

### 24.1.2 DisplayManagerService

`DisplayManagerService`（DMS）是在 `system_server` 启动期间注册的 `SystemService`。在 Android 17 中超过 7300 行，是框架中最大的服务之一。其 Javadoc 解释了该架构：

> DisplayManagerService 管理显示器的全局生命周期，根据当前连接的实际显示设备决定如何配置逻辑显示器，并在状态变化时向系统和应用发送通知。

DMS 使用 `DisplayThread`（一个共享的 `HandlerThread`，优先级为 `THREAD_PRIORITY_DISPLAY`）作为其主 handler。所有内部状态由单个 `SyncRoot` 锁保护——该锁被所有显示适配器和逻辑显示对象使用：

```java
// frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java
private final SyncRoot mSyncRoot = new SyncRoot();
```

锁的顺序约束至关重要：DMS 可以持有 `mSyncRoot` 并调用 SurfaceFlinger（通过 `SurfaceControl`），但绝不能在持有 `mSyncRoot` 时调用 `WindowManagerService`，因为 WMS 持有自己的 `mGlobalLock` 并可能回调 DMS。所有可能重入的外部调用都通过 handler 异步调度。

### 24.1.3 显示适配器架构

DMS 通过一组 `DisplayAdapter` 实现发现显示器：

```mermaid
classDiagram
    class DisplayAdapter {
        <<abstract>>
        +registerLocked()
        +Listener onDisplayDeviceEvent()
    }

    class LocalDisplayAdapter {
        -mPhysicalDisplays: SparseArray
        +hotplugEventLocked()
    }

    class VirtualDisplayAdapter {
        -mVirtualDisplayDevices: ArrayMap
        +createVirtualDisplayLocked()
    }

    class WifiDisplayAdapter {
        -mWifiDisplayController
        +requestConnectLocked()
    }

    class OverlayDisplayAdapter {
        -mOverlays: ArrayList
        +updateOverlayDisplayDevicesLocked()
    }

    DisplayAdapter <|-- LocalDisplayAdapter
    DisplayAdapter <|-- VirtualDisplayAdapter
    DisplayAdapter <|-- WifiDisplayAdapter
    DisplayAdapter <|-- OverlayDisplayAdapter

    class DisplayDeviceRepository {
        -mDisplayDevices: List
        +onDisplayDeviceEvent()
        +Listener interface
    }

    DisplayAdapter --> DisplayDeviceRepository : reports events
```

- **LocalDisplayAdapter** 处理 SurfaceFlinger 热插拔机制报告的物理显示器（内置和外接）。它接收 `EVENT_ADD`、`EVENT_REMOVE` 和 `EVENT_CHANGE` 通知，并创建由 SurfaceFlinger 显示令牌支持的 `LocalDisplayDevice` 实例。
- **VirtualDisplayAdapter** 代表应用创建虚拟显示器，接收包含尺寸、密度、标志以及用于生命周期管理的 `IVirtualDisplayCallback` 的 `VirtualDisplayConfig`。
- **WifiDisplayAdapter** 通过 `WifiDisplayController` 管理 Miracast（Wi-Fi Display / WFD）连接。
- **OverlayDisplayAdapter** 创建开发者覆盖显示器，此类显示器从 `Settings.Global.OVERLAY_DISPLAY_DEVICES` 设置（`overlay_display_devices`）解析。

所有适配器向 `DisplayDeviceRepository` 报告，后者维护活动 `DisplayDevice` 对象的规范列表，并通知 DMS 变化。

### 24.1.4 LogicalDisplay 与物理映射

`LogicalDisplay` 和 `DisplayDevice` 之间的分离是基础性的。`LogicalDisplay` 表示系统其他部分（窗口管理器、应用）所看到的显示器，而 `DisplayDevice` 表示底层的物理或虚拟硬件。

```mermaid
classDiagram
    class LogicalDisplay {
        -mDisplayId: int
        -mLayerStack: int
        -mPrimaryDisplayDevice: DisplayDevice
        -mOverrideDisplayInfo: DisplayInfo
        -mDesiredDisplayModeSpecs
        -mIsEnabled: boolean
        -mIsInTransition: boolean
        +getDisplayInfoLocked()
        +configureDisplayLocked()
        +setDisplayInfoOverrideFromWindowManagerLocked()
    }

    class DisplayDevice {
        <<abstract>>
        -mDisplayAdapter: DisplayAdapter
        -mDisplayToken: IBinder
        -mUniqueId: String
        -mCurrentLayerStack: int
        +getDisplayDeviceInfoLocked()
        +performTraversalLocked()
        +getDisplaySurfaceDefaultSizeLocked()
    }

    class DisplayDeviceInfo {
        +width: int
        +height: int
        +densityDpi: float
        +xDpi: float
        +yDpi: float
        +refreshRate: float
        +supportedModes: Display.Mode[]
        +type: int
        +flags: int
    }

    LogicalDisplay "1" --> "1" DisplayDevice : mPrimaryDisplayDevice
    DisplayDevice --> DisplayDeviceInfo : getDisplayDeviceInfoLocked()
```

`LogicalDisplay` Javadoc 中阐述的关键设计见解：

> 逻辑显示器和显示设备是正交概念。逻辑显示器和显示设备之间可能存在某种映射，但可能是多对多的，有些可能完全没有关系。

实际上，对于单屏手机，映射是 1:1。对于可折叠设备，映射变得动态——单个逻辑显示器（默认显示器，ID 0）可以在折叠/展开转换期间在内屏和外屏物理显示设备之间切换。这种切换由 `LogicalDisplayMapper` 管理。

### 24.1.5 显示配置流程

当显示器首次连接时，配置流经多个组件：

```mermaid
sequenceDiagram
    participant HW as Hardware / SurfaceFlinger
    participant LDA as LocalDisplayAdapter
    participant DDR as DisplayDeviceRepository
    participant LDM as LogicalDisplayMapper
    participant DMS as DisplayManagerService
    participant WMS as WindowManagerService

    HW->>LDA: Hotplug callback (connected)
    LDA->>LDA: Create LocalDisplayDevice
    LDA->>DDR: sendDisplayDeviceEventLocked(device, ADDED)
    DDR->>LDM: onDisplayDeviceAdded(device)
    LDM->>LDM: Create LogicalDisplay with assigned displayId
    LDM->>DMS: Listener.onLogicalDisplayEventLocked(ADDED)
    DMS->>DMS: sendDisplayEventLocked(EVENT_ADDED)
    DMS->>WMS: onDisplayAdded(displayId)
    WMS->>WMS: Create DisplayContent, build DisplayArea hierarchy
```

DMS 维护两个用于事件传递的关键数据结构：

```java
// All callback records indexed by calling process id
private final SparseArray<CallbackRecord> mCallbacks = new SparseArray<>();
// All callback records indexed by [uid][pid]
private final SparseArray<SparseArray<CallbackRecord>> mCallbackRecordByPidByUid =
        new SparseArray<>();
```

事件通过发布到 handler 的 `MSG_DELIVER_DISPLAY_EVENT` 来传递，确保异步传递而不持有 `mSyncRoot`。

### 24.1.6 显示组

显示器被组织成共享电源状态和亮度的 `DisplayGroup` 实例。主显示组包含内置显示器；虚拟显示器可以使用 `VIRTUAL_DISPLAY_FLAG_OWN_DISPLAY_GROUP` 创建自己的组，或使用 `VIRTUAL_DISPLAY_FLAG_DEVICE_DISPLAY_GROUP` 成为设备显示组的一部分。`DisplayGroupAllocator` 分配组 ID：

```java
// LogicalDisplayMapper events related to groups
public static final int DISPLAY_GROUP_EVENT_ADDED = 1;
public static final int DISPLAY_GROUP_EVENT_CHANGED = 2;
public static final int DISPLAY_GROUP_EVENT_REMOVED = 3;
```

显示组影响电源管理——当默认显示组进入休眠时，该组中的所有显示器一起关闭。

### 24.1.7 DisplayInfo 与覆盖

应用可见的 `DisplayInfo` 对象通过分层覆盖机制构建：

1. **基础信息**——从主显示设备的 `DisplayDeviceInfo`（物理尺寸、密度、支持的模式）派生。
2. **DMS 覆盖**——显示模式选择、用户禁用的 HDR 类型、帧率覆盖。
3. **WMS 覆盖**——窗口管理器为应用可见尺寸（考虑过扫描、挖孔、旋转）设置 `DisplayInfo` 字段。这些通过 `setDisplayInfoOverrideFromWindowManagerLocked()` 应用。

`DisplayInfoOverrides` 中设置的 `WM_OVERRIDE_FIELDS` 常量精确定义了允许 WMS 覆盖哪些字段，防止意外覆盖硬件派生值。

### 24.1.8 DisplayBlanker：电源状态协调

`DisplayBlanker` 接口为 `DisplayPowerController` 和 SurfaceFlinger 之间的显示电源状态变化提供了桥梁。DMS 实现了一个匿名的 `DisplayBlanker`，协调多个显示器之间的状态变化：

```java
// frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java
private final DisplayBlanker mDisplayBlanker = new DisplayBlanker() {
    @Override
    public synchronized void requestDisplayState(int displayId, int state,
            float brightness, float sdrBrightness) {
        // Check if ALL displays are inactive or off
        boolean allInactive = true;
        boolean allOff = true;
        // ... iterate over mDisplayStates
        if (state == Display.STATE_OFF) {
            requestDisplayStateInternal(displayId, state, brightness, sdrBrightness);
        }
        if (stateChanged) {
            mDisplayPowerCallbacks.onDisplayStateChange(allInactive, allOff);
        }
        if (state != Display.STATE_OFF) {
            requestDisplayStateInternal(displayId, state, brightness, sdrBrightness);
        }
    }
};
```

顺序至关重要：对于关闭转换，在通知 PowerManager 之前设置显示状态；对于开启转换，先通知 PowerManager。这可以防止竞争条件，即系统认为显示器已开启而它仍在关闭过程中。

### 24.1.9 显示模式主管与投票系统

`DisplayModeDirector`（位于 `display/mode/` 包中）是框架端的策略引擎，它将来自多个来源的高级模式请求（应用的 `setFrameRate` 调用、用户的峰值刷新率设置、性能提示、接近传感器、皮肤温度）转换为 DMS 交给 SurfaceFlinger 的 `DesiredDisplayModeSpecs`。它基于*投票*抽象：每个输入在 `VotesStorage` 中以固定优先级注册一个 `Vote`，`VoteSummary` 将某个显示器的投票合并为一组解析后的尺寸和刷新率约束。

```mermaid
graph TD
    subgraph "Vote Sources"
        APP["App Request<br/>(RequestedRefreshRateVote)"]
        SET["Settings<br/>(SupportedRefreshRatesVote)"]
        PERF["Performance Hint<br/>(SystemRequestObserver)"]
        LOW["Low Power Mode<br/>(RefreshRateVote)"]
        PROX["Proximity<br/>(ProximitySensorObserver)"]
        SKIN["Skin Temperature<br/>(SkinThermalStatusObserver)"]
        HDR["HDR Preference<br/>(HdrPreferenceVote)"]
    end

    subgraph "DisplayModeDirector"
        VS["VotesStorage<br/>(priority-keyed Votes)"]
        SUM["VoteSummary<br/>(resolve conflicts)"]
        SPEC["DesiredDisplayModeSpecs"]
    end

    APP --> VS
    SET --> VS
    PERF --> VS
    LOW --> VS
    PROX --> VS
    SKIN --> VS
    HDR --> VS
    VS --> SUM
    SUM --> SPEC
    SPEC --> DMS_OUT["DisplayManagerService<br/>(applies to LogicalDisplay)"]
```

每个 `Vote` 通过数字优先级键控，`VoteSummary` 通过让更高优先级的系统约束（热、低功耗）缩小或否决较低优先级源（如应用）请求的范围来解决冲突。具体的投票类（`SizeVote`、`RefreshRateVote`、`SupportedRefreshRatesVote`、`RequestedRefreshRateVote`、`WorkDurationsVote`、`HdrPreferenceVote` 等）与 `DisplayModeDirector` 一起位于 `frameworks/base/services/core/java/com/android/server/display/mode/`。请注意，从该规范中选择最终硬件模式的 SurfaceFlinger 端选择器是一个独立的 C++ 类 `RefreshRateSelector`（第 24.3.6 节）；框架从不直接引用它。

### 24.1.10 Handler 消息协议

DMS 使用基于 handler 的消息协议进行异步操作：

| 消息 | 常量 | 用途 |
|------|------|------|
| 注册默认适配器 | `MSG_REGISTER_DEFAULT_DISPLAY_ADAPTERS` (1) | 启动时适配器设置 |
| 注册额外适配器 | `MSG_REGISTER_ADDITIONAL_DISPLAY_ADAPTERS` (2) | 启动后适配器设置 |
| 传递显示事件 | `MSG_DELIVER_DISPLAY_EVENT` (3) | 通知回调显示变化 |
| 请求遍历 | `MSG_REQUEST_TRAVERSAL` (4) | 触发 SurfaceFlinger 显示配置 |
| 更新视口 | `MSG_UPDATE_VIEWPORT` (5) | 更新输入视口映射 |
| 加载亮度配置 | `MSG_LOAD_BRIGHTNESS_CONFIGURATIONS` (6) | 加载亮度曲线 |
| 帧率覆盖事件 | `MSG_DELIVER_DISPLAY_EVENT_FRAME_RATE_OVERRIDE` (7) | 通知 FRO 变化 |
| 显示组事件 | `MSG_DELIVER_DISPLAY_GROUP_EVENT` (8) | 通知组的添加/移除 |
| 设备状态接收 | `MSG_RECEIVED_DEVICE_STATE` (9) | 处理可折叠状态变化 |
| 调度待处理事件 | `MSG_DISPATCH_PENDING_PROCESS_EVENTS` (10) | 批量事件传递 |
| 传递显示快照 | `MSG_DELIVER_DISPLAY_SNAPSHOT` (11) | 将所有显示器的快照发送给新注册的回调 |

`MSG_DELIVER_DISPLAY_SNAPSHOT` 消息（添加此消息是为了让新注册的监听器一次接收完整的当前显示器集）定义在 `frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java:314`。

`MSG_REQUEST_TRAVERSAL` 消息尤为重要：当显示配置变化时，DMS 必须在 SurfaceFlinger 中调度一次遍历，以应用新的显示参数（层栈分配、显示投射、显示模式）。
## 24.2 DisplayArea 层次结构

### 24.2.1 什么是 DisplayArea？

在 `DisplayContent`（代表完整逻辑显示器的 `WindowContainer`）之下，Android 将窗口组织成 `DisplayArea` 容器的树状结构。每个 `DisplayArea` 对共享共同特性或 Z 轴顺序区域的窗口进行分组。其类层次结构为：

```mermaid
classDiagram
    class WindowContainer~T~ {
        +getChildCount()
        +getChildAt(index)
        +positionChildAt()
    }

    class DisplayArea~T~ {
        #mType: Type
        #mName: String
        #mFeatureId: int
        #mOrganizer: IDisplayAreaOrganizer
        +setIgnoreOrientationRequest()
    }

    class RootDisplayArea {
        +mFeatureId: int
    }

    class TaskDisplayArea {
        +mTasks: ArrayList
    }

    class DisplayContent {
        +mDisplayId: int
    }

    class DisplayArea_Tokens {
        +addChild(WindowToken)
    }

    class DisplayArea_Dimmable {
        +dim layer support
    }

    WindowContainer <|-- DisplayArea
    DisplayArea <|-- RootDisplayArea
    DisplayArea <|-- TaskDisplayArea
    RootDisplayArea <|-- DisplayContent
    DisplayArea <|-- DisplayArea_Tokens
    DisplayArea <|-- DisplayArea_Dimmable
```

`DisplayArea` 的 Javadoc 解释了确保 Z 轴顺序正确性的三种变体：

__CODE_6ebdc70ic__

### 24.2.2 特性 ID

每个 `DisplayArea` 携带一个标识其用途的 `mFeatureId`。标准特性 ID 在 `DisplayAreaOrganizer` 中定义：

| 特性 ID | 常量 | 值 | 用途 |
|-----------|----------|-------|---------|
| `FEATURE_ROOT` | `FEATURE_SYSTEM_FIRST` | 0 | 层次结构的根 |
| `FEATURE_DEFAULT_TASK_CONTAINER` | `FEATURE_SYSTEM_FIRST + 1` | 1 | Task 的默认容器 |
| `FEATURE_WINDOW_TOKENS` | `FEATURE_SYSTEM_FIRST + 2` | 2 | 非 Task 窗口令牌的容器 |
| `FEATURE_ONE_HANDED` | `FEATURE_SYSTEM_FIRST + 3` | 3 | 单手模式缩放 |
| `FEATURE_TOP_LEVEL_ZOOM` | `FEATURE_SYSTEM_FIRST + 4` | 4 | 顶层缩放层（此处绑定的 AOSP 特性名为 "WindowedMagnification"） |
| `FEATURE_FULLSCREEN_MAGNIFICATION` | `FEATURE_SYSTEM_FIRST + 5` | 5 | 全屏放大 |
| `FEATURE_HIDE_DISPLAY_CUTOUT` | `FEATURE_SYSTEM_FIRST + 6` | 6 | 显示挖孔下方内容 |
| `FEATURE_IME_PLACEHOLDER` | `FEATURE_SYSTEM_FIRST + 7` | 7 | IME 容器位置 |
| `FEATURE_IME` | `FEATURE_SYSTEM_FIRST + 8` | 8 | 实际的 IME 容器 |
| `FEATURE_WINDOWING_LAYER` | `FEATURE_SYSTEM_FIRST + 9` | 9 | 回退窗口层 |
| `FEATURE_APP_ZOOM_OUT` | `FEATURE_SYSTEM_FIRST + 10` | 10 | 应用缩小支持 |

厂商特性使用 `FEATURE_VENDOR_FIRST` (10001) 到 `FEATURE_VENDOR_LAST` (20001)，允许 OEM 定义自定义的 DisplayArea 层次节点（例如，车载后部显示区域、双屏特性）。

### 24.2.3 DisplayAreaPolicyBuilder

`DisplayAreaPolicyBuilder` 通过接受一组 `Feature` 定义并构建必要的中间 `DisplayArea` 节点来满足 Z 轴排序约束，从而构建层次结构树。

典型的 AOSP `DefaultDisplayAreaPolicy` 构建如下层次结构：

```mermaid
graph TD
    DC["DisplayContent<br/>(RootDisplayArea, FEATURE_ROOT)"]
    WM["WindowedMagnification<br/>(FEATURE_TOP_LEVEL_ZOOM)"]
    BT["DisplayArea.Tokens<br/>(Wallpapers below tasks)"]
    TDA["TaskDisplayArea<br/>(FEATURE_DEFAULT_TASK_CONTAINER)"]
    ATI["DisplayArea.Tokens<br/>(Above tasks, below IME)"]
    IME["ImeContainers<br/>(FEATURE_IME_PLACEHOLDER)"]
    ATW["DisplayArea.Tokens<br/>(Above IME, below Magnification Overlay)"]
    MAG["DisplayArea.Tokens<br/>(TYPE_ACCESSIBILITY_MAGNIFICATION_OVERLAY and above)"]

    DC --> WM
    DC --> MAG
    WM --> BT
    WM --> TDA
    WM --> ATI
    WM --> IME
    WM --> ATW
```

该构建器的工作原理是：

1. 收集所有 `Feature` 定义，每个定义针对一系列窗口类型（例如，"WindowedMagnification" 覆盖所有类型直到 `TYPE_ACCESSIBILITY_MAGNIFICATION_OVERLAY`）。
2. 对于每个 Z 轴顺序槽位（窗口类型常量中的 36 层模型），确定哪些特性适用。
3. 在特性边界跨越 Z 轴边界的位置创建中间 `DisplayArea` 节点，分割树以保持正确的顺序。

### 24.2.4 用于多根层次结构的 DisplayAreaGroup

构建器通过 `DisplayAreaGroup` 支持多个根层次结构，这对于汽车设备和可折叠设备至关重要。`DisplayAreaPolicyBuilder` 中的代码示例展示了如何为前置和后置显示屏创建独立的根：

```java
// Example from DisplayAreaPolicyBuilder Javadoc:
RootDisplayArea firstRoot = new RootDisplayArea(wmService, "FirstRoot",
        FEATURE_FIRST_ROOT);
DisplayAreaPolicyBuilder.HierarchyBuilder firstGroupHierarchy =
    new DisplayAreaPolicyBuilder.HierarchyBuilder(firstRoot)
        .setTaskDisplayAreas(firstTdaList);

return new DisplayAreaPolicyBuilder()
    .setRootHierarchy(rootHierarchy)
    .addDisplayAreaGroupHierarchy(firstGroupHierarchy)
    .setSelectRootForWindowFunc(selectRootForWindowFunc)
    .build(wmService, content);
```

`selectRootForWindowFunc` 是一个 `BiFunction<Integer, Bundle, RootDisplayArea>`，根据窗口类型和启动选项将每个窗口令牌路由到适当的根。

### 24.2.5 层次结构验证规则

`DisplayAreaPolicyBuilder.validate()` 方法对层次结构强制执行严格的结构约束：

1. **根和 TDA 的唯一 ID**：每个 `RootDisplayArea` 和 `TaskDisplayArea` 必须具有全局唯一的特性 ID。
2. **每个根下特性 ID 唯一**：同一 `RootDisplayArea` 下的 `Feature` 节点必须具有唯一 ID，但不同根下的特性可以共享 ID（允许跨根组织）。
3. **恰好一个 IME 容器**：IME 容器必须恰好存在于一个层次结构构建器中。
4. **恰好一个默认 TDA**：一个 `TaskDisplayArea` 必须具有 ID `FEATURE_DEFAULT_TASK_CONTAINER`。
5. **ID 范围限制**：任何 ID 不得超过 `FEATURE_VENDOR_LAST` (20001)。
6. **有效的窗口层**：根层次结构必须在顶层包含一个窗口层（`FEATURE_TOP_LEVEL_ZOOM` 或 `FEATURE_WINDOWING_LAYER`）。如果缺少，构建器会自动插入一个 `FEATURE_WINDOWING_LAYER`。

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java
if (!mRootHierarchyBuilder.hasValidWindowingLayer()) {
    mRootHierarchyBuilder.mFeatures.add(0 /* top level index */,
        new Feature.Builder(wmService.mPolicy, "WindowingLayer",
            FEATURE_WINDOWING_LAYER)
            .setExcludeRoundedCornerOverlay(false).all().build());
}
```

### 24.2.6 特性定义与窗口类型定位

每个 `Feature` 使用一个支持范围和排除的构建器模式来定位一组窗口类型：

```java
// Example: WindowedMagnification targets everything below
// the accessibility magnification overlay
new Feature.Builder(wmService.mPolicy, "WindowedMagnification",
        FEATURE_TOP_LEVEL_ZOOM)
    .upTo(TYPE_ACCESSIBILITY_MAGNIFICATION_OVERLAY)
    .except(TYPE_ACCESSIBILITY_MAGNIFICATION_OVERLAY)
    .setNewDisplayAreaSupplier(DisplayArea.Dimmable::new)
    .build()
```

`Feature.Builder` 方法：

- `all()` – 定位所有窗口类型
- `upTo(type)` – 定位所有类型直到并包括给定类型
- `except(type)` – 从范围中排除特定类型
- `and(type)` – 向集合中添加特定类型
- `setNewDisplayAreaSupplier()` – 自定义 DisplayArea 工厂（例如，用于放大调暗支持的 `Dimmable`）
- `setExcludeRoundedCornerOverlay()` – 是否排除圆角覆盖窗口

### 24.2.7 构建算法

`HierarchyBuilder.build()` 方法实现了生成 DisplayArea 树的核心算法：

```mermaid
flowchart TD
    A["Collect all Features"] --> B["Sort by Z-order precedence"]
    B --> C["For each Z-order slot (0..36):"]
    C --> D["Determine which Features<br/>include this slot"]
    D --> E{"Same Feature set as<br/>previous slot?"}
    E -->|"Yes"| F["Extend current leaf DA"]
    E -->|"No"| G["Create new intermediate<br/>DisplayArea nodes"]
    G --> H["Close DAs for Features<br/>that no longer apply"]
    H --> I["Open DAs for Features<br/>that newly apply"]
    I --> F
    F --> J{"More slots?"}
    J -->|"Yes"| C
    J -->|"No"| K["Attach TDA at APPLICATION_LAYER"]
    K --> L["Attach IME container"]
    L --> M["Complete hierarchy"]
```

该算法确保：

- 为每个共享相同 Feature 集的连续 Z 轴顺序槽位范围创建一个 `DisplayArea`。
- 仅跨 Z 轴空间子集的特性获得它们自己的嵌套 `DisplayArea` 节点。
- `TaskDisplayArea` 被精确插入到 `APPLICATION_LAYER`（任务下方窗口和上方窗口之间的 Z 轴位置）。

### 24.2.8 DefaultSelectRootForWindowFunction

当存在多个根时（例如，汽车前后显示屏），`DefaultSelectRootForWindowFunction` 路由窗口令牌：

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java
public RootDisplayArea apply(Integer windowType, Bundle options) {
    if (mDisplayAreaGroupRoots.isEmpty()) {
        return mDisplayRoot;
    }
    if (options != null) {
        final int rootId = options.getInt(KEY_ROOT_DISPLAY_AREA_ID, FEATURE_UNDEFINED);
        if (rootId != FEATURE_UNDEFINED) {
            for (RootDisplayArea root : mDisplayAreaGroupRoots) {
                if (root.mFeatureId == rootId) return root;
            }
        }
    }
    return mDisplayRoot;
}
```

路由关键字是 `ActivityOptions` 包中的 `KEY_ROOT_DISPLAY_AREA_ID`，允许启动器和系统组件将窗口定向到特定根。

### 24.2.9 DisplayArea 组织器

Shell 和 SystemUI 可以注册 `IDisplayAreaOrganizer` 实现，以在特定特性的 DisplayArea 出现、改变或消失时接收回调。这是实现以下功能的机制：

- **单手模式**：注册 `FEATURE_ONE_HANDED`，然后缩放和平移该 DisplayArea。
- **窗口化放大**：注册 "WindowedMagnification" 特性，该特性绑定到 `FEATURE_TOP_LEVEL_ZOOM`。
- **应用缩小**：注册 `FEATURE_APP_ZOOM_OUT`。

`DisplayAreaOrganizerController` 管理注册过程并分发 `onDisplayAreaAppeared`、`onDisplayAreaInfoChanged` 和 `onDisplayAreaVanished` 回调。组织器收到一个 `SurfaceControl` 缰绳，可以重新父级化或变换。

### 24.2.10 DisplayArea 中的方向处理

`DisplayArea` 通过 `mSetIgnoreOrientationRequest` 标志在方向管理中扮演关键角色。设置后，该 DisplayArea 会忽略其下应用的固定方向请求，以非全屏信箱模式显示它们，而不是旋转整个显示屏：

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayArea.java
boolean setIgnoreOrientationRequest(boolean ignoreOrientationRequest) {
    if (mSetIgnoreOrientationRequest == ignoreOrientationRequest) {
        return false;
    }
    mSetIgnoreOrientationRequest = ignoreOrientationRequest;
    // Check whether we should notify Display to update orientation
    // ...
}
```

这在大型屏幕设备（平板电脑、展开状态的可折叠设备）上使用，因为为仅竖屏应用旋转整个显示屏是不可取的。DisplayArea 会抑制该方向请求，并在当前显示屏方向中以信箱模式显示应用。

---
## 24.3 显示刷新与 VSYNC

### 24.3.1 VSYNC 流水线（Pipeline）

VSYNC（垂直同步，Vertical Synchronization）是显示系统的心跳。屏幕上显示的每一帧都始于来自显示硬件的 VSYNC 信号。Android 的 VSYNC 流水线将原始硬件中断转换为渲染链中多个节点上精确定时的回调。

```mermaid
graph LR
    subgraph "Hardware"
        HWV["HW VSYNC<br/>(display panel interrupt)"]
    end

    subgraph "SurfaceFlinger Scheduler"
        VP["VSyncPredictor<br/>(timing model)"]
        VD["VSyncDispatchTimerQueue<br/>(callback scheduling)"]
        ET_SF["EventThread<br/>(sf)"]
        ET_APP["EventThread<br/>(app)"]
    end

    subgraph "system_server"
        CH["Choreographer"]
        VRI2["ViewRootImpl"]
    end

    subgraph "App Process"
        APP["Application<br/>onDraw()"]
    end

    HWV -->|"timestamp samples"| VP
    VP -->|"predicted VSYNC"| VD
    VD -->|"sf callback"| ET_SF
    VD -->|"app callback"| ET_APP
    ET_APP -->|"VSYNC event via BitTube"| CH
    CH -->|"doFrame()"| VRI2
    VRI2 -->|"measure/layout/draw"| APP
    ET_SF -->|"wakeup"| CE2["CompositionEngine<br/>present()"]
```

### 24.3.2 VSyncPredictor：定时模型

`VSyncPredictor` 维护了一个 VSYNC 定时的线性回归模型。它并非仅依赖最新的硬件时间戳，而是收集历史时间戳并拟合一条直线（斜率 + 截距）来预测未来的 VSYNC 事件：

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/VSyncPredictor.h
struct Model {
    nsecs_t slope;     // period between VSYNCs
    nsecs_t intercept; // phase offset
};
```

预测器通过 `addVsyncTimestamp()` 接收时间戳，过滤异常值（使用 `outlierTolerancePercent`），并在生成预测前要求最少数量的样本（`minimumSamplesForPrediction`）。这种过滤至关重要，因为硬件 VSYNC 时间戳可能因显示控制器定时的粒度而抖动数十微秒。

`nextAnticipatedVSyncTimeFrom()` 方法返回从给定时间点开始的下一个预测 VSYNC 时间，调度系统使用该时间精确安排回调。

### 24.3.3 VSyncDispatchTimerQueue：回调调度

`VSyncDispatchTimerQueue` 将预测的 VSYNC 时间转换为实际的基于定时器的唤醒。每个已注册的回调由一个 `VSyncDispatchTimerQueueEntry` 表示，具有三种状态：

```mermaid
stateDiagram-v2
    [*] --> Disarmed
    Disarmed --> Armed : schedule
    Armed --> Running : timer fires, executing
    Running --> Disarmed : callback completes
    Armed --> Disarmed : cancel
```

每个条目携带 `ScheduleTiming`，指定：

- **workDuration** —— 回调需要在 VSYNC 之前多久唤醒（例如，应用渲染可能需要 16 毫秒）
- **readyDuration** —— 工作完成后到 VSYNC 截止时间之前所需的额外时间
- **earliestVsync** —— 该回调感兴趣的最早 VSYNC

定时器队列将在时间上接近（在 `timerSlack` 内）的回调合并为一次定时器唤醒，从而减少上下文切换次数。

### 24.3.4 EventThread：向客户端分发 VSYNC

SurfaceFlinger 中运行着两个 `EventThread` 实例：

1. **sf EventThread** —— 唤醒 SurfaceFlinger 的主循环以进行合成。
2. **app EventThread** —— 通过 `IDisplayEventConnection` / `BitTube` 向应用程序分发 VSYNC 事件。

`EventThreadConnection` 包装了一个 `BitTube`（一对套接字），用于向客户端零拷贝传递 VSYNC 事件。该连接支持三种请求模式：

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/EventThread.h
enum class VSyncRequest {
    None = -2,        // No VSYNC events
    Single = -1,      // Wake for next two frames (avoid scheduler overhead)
    SingleSuppressCallback = 0,  // Wake for next frame only
    Periodic = 1,     // Continuous VSYNC delivery
    // Values > 1 specify a divisor (every Nth VSYNC)
};
```

### 24.3.5 Choreographer：Java 端的 VSYNC 消费

在 Java 端，`Choreographer` 通过 `DisplayEventReceiver` 从应用 EventThread 接收 VSYNC 事件，并按优先级顺序分发给已注册的回调：

1. **CALLBACK_INPUT** —— 输入事件处理
2. **CALLBACK_ANIMATION** —— 属性动画、过渡动画
3. **CALLBACK_INSETS_ANIMATION** —— WindowInsets 动画
4. **CALLBACK_TRAVERSAL** —— View 测量/布局/绘制
5. **CALLBACK_COMMIT** —— 绘制后提交

每个 Activity 的 `ViewRootImpl` 向 Choreographer 注册一个 `CALLBACK_TRAVERSAL`。当调用 `requestLayout()` 或 `invalidate()` 时，ViewRootImpl 会向 Choreographer 安排自身，Choreographer 等待下一个 VSYNC 后再执行遍历。

### 24.3.6 RefreshRateSelector：显示模式选择

`RefreshRateSelector` 是策略引擎，负责从硬件支持的模式中选择最优的显示刷新率。它考虑多种输入：

```mermaid
graph TD
    subgraph "Layer Votes"
        LR1["Layer 1: ExplicitExact 60Hz"]
        LR2["Layer 2: Heuristic 90Hz"]
        LR3["Layer 3: NoVote"]
        LR4["Layer 4: ExplicitCategory Normal"]
    end

    subgraph "Global Signals"
        IDLE["Idle timer expired"]
        TOUCH["Touch active"]
        PWR["Power hint"]
    end

    subgraph "Policy"
        DMP["DisplayManager Policy<br/>(primaryRanges, appRequestRanges)"]
        OVR["Override Policy<br/>(CTS testing)"]
    end

    LR1 --> RRS["RefreshRateSelector"]
    LR2 --> RRS
    LR3 --> RRS
    LR4 --> RRS
    IDLE --> RRS
    TOUCH --> RRS
    PWR --> RRS
    DMP --> RRS
    OVR --> RRS
    RRS --> MODE["Selected FrameRateMode<br/>(e.g., 120Hz display, 60Hz render)"]
```

`LayerVoteType` 枚举捕获了一个图层表达其刷新率偏好的不同方式：

| 投票类型 | 描述 |
|-----------|-------------|
| `NoVote` | 图层不关心刷新率 |
| `Min` | 请求最低可用刷新率（省电） |
| `Max` | 请求最高可用刷新率（流畅） |
| `Heuristic` | 平台根据内容分析计算出的刷新率 |
| `ExplicitDefault` | 应用请求的刷新率，使用默认兼容性 |
| `ExplicitExactOrMultiple` | 应用请求的刷新率，精确或整数倍 |
| `ExplicitExact` | 应用请求的刷新率，仅精确匹配 |
| `ExplicitGte` | 应用请求的刷新率，大于等于 |
| `ExplicitCategory` | 应用请求的帧率类别（Normal/High） |

选择器在一个 `Policy` 下运行，该策略定义了：

- `defaultMode` —— 当没有强烈偏好时使用的模式
- `primaryRanges` —— 物理和渲染 FPS 范围
- `appRequestRanges` —— 应用可见的 FPS 范围
- `allowGroupSwitching` —— 是否允许在模式组之间切换
- `idleScreenConfigOpt` —— 空闲定时器配置

最低支持的帧率为 20 Hz——低于此值，内容将明显卡顿。帧率类别定义了阈值：Normal 从 60 Hz 开始，High 从 90 Hz 开始。

### 24.3.7 Scheduler：协调帧生成

`Scheduler` 类是顶层协调器，将 VSYNC 预测、事件线程和模式选择结合在一起。它同时继承自 `IEventThreadCallback` 和 `MessageQueue`：

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/Scheduler.h
class Scheduler : public IEventThreadCallback, android::impl::MessageQueue {
    // ...
};
```

关键概念：

- **节拍器显示（Pacesetter display）**：在多显示配置中，一个物理显示被指定为“节拍器”，驱动合成节奏。调度器使用 `designatePacesetterDisplay()` 自动选择，或使用 `forcePacesetterDisplay()` 覆盖。
- **VsyncModulator**：根据工作负载动态调整 VSYNC 偏移量。当一帧即将错过截止时间时，调制器可以提前应用 VSYNC 相位，以提供更多渲染时间。
- **LayerHistory**：使用启发式方法跟踪每层帧生成速率，为 `RefreshRateSelector` 提供 `LayerRequirement` 输入。

### 24.3.8 VsyncConfiguration：相位偏移

`VsyncConfiguration` 将刷新率映射到 VSYNC 偏移配置。每个配置定义了三种场景的定时：

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/VsyncConfiguration.h
struct VsyncConfigSet {
    VsyncConfig early;     // During transaction processing
    VsyncConfig earlyGpu;  // During GPU composition
    VsyncConfig late;      // Normal steady-state
};
```

每个 `VsyncConfig` 包含：

- **sfOffset** / **sfWorkDuration**：SurfaceFlinger 相对于 VSYNC 唤醒的时间
- **appOffset** / **appWorkDuration**：应用相对于 VSYNC 唤醒的时间

偏移策略：

- **Late（正常）**：应用在 VSYNC 周期早期唤醒并渲染，然后 SF 稍后唤醒进行合成和呈现。这最大化了应用可用的渲染时间。
- **Early（事务繁重）**：应用和 SF 都更早唤醒，以处理额外的事务处理工作。
- **Early GPU（GPU 合成）**：SF 更早唤醒，因为 GPU 合成比 HWC 覆盖合成花费更长时间。

传统的 `PhaseOffsets` 实现使用固定的纳秒偏移。现代的 `WorkDuration` 实现使用基于持续时间的调度，能更好地适应不同的刷新率。

### 24.3.9 VsyncModulator：动态偏移切换

`VsyncModulator` 根据运行时条件在 Early、EarlyGpu 和 Late VSYNC 配置之间切换：

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/VsyncModulator.h
class VsyncModulator : public IBinder::DeathRecipient {
    static constexpr int MIN_EARLY_TRANSACTION_FRAMES = 2;
    static constexpr int MIN_EARLY_GPU_FRAMES = 2;
    // ...
};
```

调制器维护帧计数器：

- **Early transaction frames**：在事务被调度后，至少保持 early 偏移 `MIN_EARLY_TRANSACTION_FRAMES`（2）帧加上一个时间延迟（`MIN_EARLY_TRANSACTION_TIME`），以避免与事务提交发生竞争。
- **Early GPU frames**：在使用 GPU 合成后，作为对抗交替合成策略的低通滤波器，保持 early GPU 偏移 `MIN_EARLY_GPU_FRAMES`（2）帧。

状态转换：

```mermaid
stateDiagram-v2
    Late --> Early : setTransactionSchedule
    Early --> Late : frames elapsed,<br/>no pending tx
    Late --> EarlyGpu : onDisplayRefresh<br/>usedGpu=true
    EarlyGpu --> Late : frames elapsed,<br/>no GPU comp
    Early --> EarlyGpu : onDisplayRefresh<br/>usedGpu=true
    EarlyGpu --> Early : setTransactionSchedule
    Late --> Early : onRefreshRateChangeInitiated
    Early --> Late : onRefreshRateChangeCompleted
```

### 24.3.10 VsyncSchedule：按显示 VSYNC

`VsyncSchedule` 封装了单个物理显示完整的 VSYNC 基础设施：

- 一个 `VSyncTracker`（通常是 `VSyncPredictor`）用于定时模型
- 一个 `VSyncDispatch`（通常是 `VSyncDispatchTimerQueue`）用于回调调度
- 一个 `VSyncController` 用于接收硬件 VSYNC 时间戳

在多显示配置中，每个物理显示都有自己的 `VsyncSchedule`。节拍器显示的调度驱动主合成循环，而辅助显示使用各自的调度进行 VSYNC 事件分发。

### 24.3.11 帧时间线（Frame Timeline）

Android 的 `FrameTimeline`（位于 Scheduler 目录中）跟踪系统中每一帧的生命周期，记录：

- 预期的和实际的应用渲染开始时间
- 预期的和实际的呈现时间（VSYNC）
- GPU 完成围栏（fence）
- 来自显示的呈现围栏（present fence）

这些数据为 `dumpsys SurfaceFlinger --frametimeline` 调试输出提供支持，并馈入 `perfetto` 跟踪以进行性能分析。

### 24.3.12 空闲定时器与功耗优化

`RefreshRateSelector` 支持空闲屏幕配置，当显示内容静态时降低刷新率：

```cpp
// RefreshRateSelector.h
struct Policy {
    // ...
    std::optional<gui::DisplayModeSpecs::IdleScreenRefreshRateConfig>
        idleScreenConfigOpt;
};
```

调度器中的 `OneShotTimer` 在可配置的空闲时间后触发，向 `RefreshRateSelector` 发送信号以降低刷新率。任何新的内容更新（缓冲区队列活动、触摸事件）都会重置定时器。这是一项重要的功耗优化：显示静态文档的手机在几秒钟无操作后，从 120 Hz 降至 60 Hz（或更低）。

### 24.3.13 小区域检测（SmallAreaDetection）

`SmallAreaDetectionAllowMappings` 支持按 UID 设置小区域检测阈值。启用后，SurfaceFlinger 可以降低仅更新屏幕很小百分比（例如闪烁的光标）的图层的刷新率，防止这些图层迫使整个显示以高刷新率运行。`DisplayManagerService` 中的 `SmallAreaDetectionController` 管理 UID 的白名单。

---
## 24.4 屏幕旋转

### 24.4.1 DisplayRotation：策略引擎

`DisplayRotation`（约 2,275 行）负责管理从顶层 Activity 请求的方向与实际物理旋转之间的映射关系。它驻留在 `WindowManagerService` 中，并为每个 `DisplayContent` 实例化：

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayRotation.java
public class DisplayRotation {
    private final WindowManagerService mService;
    private final DisplayContent mDisplayContent;
    private final DisplayPolicy mDisplayPolicy;
    private final FoldController mFoldController;
    private final DeviceStateController mDeviceStateController;
    private final DisplayRotationCoordinator mDisplayRotationCoordinator;
    // ...
}
```

旋转决策的流水线：

```mermaid
flowchart TD
    A["Activity requests orientation<br/>(screenOrientation attribute)"] --> B["DisplayRotation.updateOrientationFromApp()"]
    B --> C{"Orientation locked<br/>by user setting?"}
    C -->|Yes| D["Use user rotation"]
    C -->|No| E["rotationForOrientation()"]
    E --> F{"Fixed to user<br/>rotation mode?"}
    F -->|Yes| G["User rotation"]
    F -->|No| H["Sensor-based rotation"]
    H --> I{"Lid open?<br/>Dock mode?"}
    I -->|Lid/dock| J["Use lid/dock rotation"]
    I -->|Normal| K["Sensor orientation"]
    K --> L["OrientationListener<br/>(SensorManager)"]
    L --> M["proposedRotation"]
    M --> N["Apply rotation"]
```

### 24.4.2 旋转生命周期

当旋转发生时，系统必须协调多个子系统：

```mermaid
sequenceDiagram
    participant Sensor as OrientationListener
    participant DR as DisplayRotation
    participant DC as DisplayContent
    participant WMS as WindowManagerService
    participant SF as SurfaceFlinger
    participant Shell as Shell Transitions

    Sensor->>DR: onProposedRotationChanged(rotation)
    DR->>DC: updateOrientation()
    DC->>DC: Calculate new rotation
    DC->>WMS: sendNewConfiguration()
    WMS->>Shell: Request CHANGE transition
    Shell->>SF: Set display projection (new rotation)
    SF->>SF: Apply rotation transform
    Shell->>Shell: Play rotation animation
    Note over Shell: Wait for windows to redraw
    Shell->>WMS: Transition complete
```

### 24.4.3 SeamlessRotator：零闪屏旋转

`SeamlessRotator` 通过对每个窗口应用反向变换，实现无黑屏旋转。在无缝旋转期间，每个窗口的 `SurfaceControl` 会被变换以抵消显示旋转效果，因此从用户视角看，内容似乎保持静止，而底层显示方向在变化。

构造函数计算变换矩阵：

```java
// frameworks/base/services/core/java/com/android/server/wm/SeamlessRotator.java
public SeamlessRotator(@Rotation int oldRotation, @Rotation int newRotation,
        DisplayInfo info, boolean applyFixedTransformationHint) {
    // Convert from old logical coords -> physical coords -> new logical coords
    CoordinateTransforms.transformLogicalToPhysicalCoordinates(
            oldRotation, pW, pH, mTransform);
    CoordinateTransforms.transformPhysicalToLogicalCoordinates(
            newRotation, pW, pH, tmp);
    mTransform.postConcat(tmp);
}
```

`unrotate()` 方法将此变换应用到每个窗口的 `SurfaceControl`：

```java
public void unrotate(Transaction transaction, WindowContainer win) {
    applyTransform(transaction, win.getSurfaceControl());
    float[] winSurfacePos = {win.mLastSurfacePosition.x, win.mLastSurfacePosition.y};
    mTransform.mapPoints(winSurfacePos);
    transaction.setPosition(win.getSurfaceControl(), winSurfacePos[0], winSurfacePos[1]);
}
```

此外，`mApplyFixedTransformHint` 会在 `SurfaceControl` 上设置一个缓冲区变换提示，使得图形生产者（例如应用的 `Surface`）不会过早地按新方向分配缓冲区——该提示将预期的缓冲区方向固定为旧旋转方向，直到生产者赶上。

### 24.4.4 AsyncRotationController：非 Activity 窗口

Activity 可以在新方向上重新绘制，但非 Activity 窗口（状态栏、导航栏、屏幕装饰覆盖层）可能需要额外帧才能更新。`AsyncRotationController` 在过渡期间管理它们的外观：

```java
// frameworks/base/services/core/java/com/android/server/wm/AsyncRotationController.java
class AsyncRotationController extends FadeAnimationController
        implements Consumer<WindowState> {
    private final ArrayMap<WindowToken, Operation> mTargetWindowTokens;
    // ...
}
```

该控制器支持四种过渡操作：

| 操作 | 常量 | 行为 |
|------|------|------|
| `OP_LEGACY` | 0 | 传统非过渡路径 |
| `OP_APP_SWITCH` | 1 | 应用打开/关闭伴随旋转（淡出，然后淡入） |
| `OP_CHANGE` | 2 | 普通旋转（通过父级 leash 隐藏，重绘后淡入） |
| `OP_CHANGE_MAY_SEAMLESS` | 3 | 可能无缝（由 Shell 决定） |

对于系统窗口的无缝旋转（例如必须无缝的屏幕装饰覆盖层），控制器会请求单独的同步事务，并将 `SeamlessRotator` 的反向变换应用于每个窗口令牌（window token）。

### 24.4.5 可折叠设备的旋转协调

`FoldController`（`DisplayRotation` 的内部类）处理折叠/展开事件过程中的旋转。当折叠到闭合状态时，它引入一个 `FOLDING_RECOMPUTE_CONFIG_DELAY_MS`（800ms）延迟，以避免在机械折叠运动中发生配置更改和视觉跳跃。

`DisplayRotationCoordinator` 同步多个显示器（例如可折叠设备的内屏和外屏）的旋转。当默认显示器旋转变化时，它通过回调机制通知其他显示器，以便它们协调自身的旋转响应。

### 24.4.6 旋转历史与调试

`DisplayRotation` 维护一个 `RotationHistory` 环形缓冲区，记录每次旋转更改及其时间戳、来源（传感器、用户、策略）、旧旋转和新旋转。这对于调试旋转问题非常宝贵：

```
dumpsys window | grep -A 20 "RotationHistory"
```

类似地，`RotationLockHistory` 跟踪旋转锁定何时被切换以及由哪种机制切换（用户设置、设备状态、相机兼容性）。

### 24.4.7 DisplayRotationReversionController

`DisplayRotationReversionController` 处理显示旋转应被临时覆盖的情况：

| 回退类型 | 常量 | 触发条件 |
|----------|------|----------|
| 相机兼容 | `REVERSION_TYPE_CAMERA_COMPAT` | 相机应用需要特定方向 |
| 半折叠 | `REVERSION_TYPE_HALF_FOLD` | 设备处于桌面姿态 |
| 无传感器 | `REVERSION_TYPE_NOSENSOR` | 传感器禁用/不可用 |

当回退处于激活状态时，`DisplayRotation` 使用回退后的旋转方向而不是传感器检测到的旋转方向。回退操作按顺序堆叠和展开。

### 24.4.8 旋转与过渡的集成

屏幕旋转与 Shell Transitions（第 23 章）深度集成。当旋转改变时，过渡系统：

1. **捕获旋转前状态的截图**（或使用 `SeamlessRotator` 实现无缝过渡）。
2. **启动一个 CHANGE 过渡**，包含该 `DisplayContent`。
3. **与 `AsyncRotationController` 协调**，处理非 Activity 窗口。
4. **播放旋转动画**（通常是从截图到实时内容的交叉淡入）。
5. **等待所有窗口在新方向重绘完成**，然后结束过渡。

传统的旋转路径（Shell Transitions 之前）使用 `ScreenRotationAnimation`，它渲染一个 GPU 加速的旋转前截图旋转。新路径将此完全委托给 Shell，Shell 可以应用更复杂的动画。

---
## 24.5 可折叠显示支持

### 24.5.1 DeviceStateManagerService：状态机

`DeviceStateManagerService` 管理可变状态设备（如可折叠设备）的物理配置。它是回答“设备当前处于何种姿态？”的核心权威。

```java
// frameworks/base/services/core/java/com/android/server/devicestate/
//     DeviceStateManagerService.java
public final class DeviceStateManagerService extends SystemService {
    private final DeviceStatePolicy mDeviceStatePolicy;
    private final BinderService mBinderService;
    // ...
}
```

每个设备状态由一个 `DeviceState` 描述，其行为编码为一组整数*属性*常量。这些常量定义在公共 API 类 `android.hardware.devicestate.DeviceState`（`frameworks/base/core/java/android/hardware/devicestate/DeviceState.java`）中，而非服务自身：

| 属性 | 描述 |
|----------|-------------|
| `PROPERTY_FOLDABLE_HARDWARE_CONFIGURATION_FOLD_IN_CLOSED` | 设备完全折叠 |
| `PROPERTY_FOLDABLE_HARDWARE_CONFIGURATION_FOLD_IN_HALF_OPEN` | 桌面/帐篷姿态 |
| `PROPERTY_FOLDABLE_HARDWARE_CONFIGURATION_FOLD_IN_OPEN` | 完全展开 |
| `PROPERTY_FOLDABLE_DISPLAY_CONFIGURATION_INNER_PRIMARY` | 内屏为主屏 |
| `PROPERTY_FOLDABLE_DISPLAY_CONFIGURATION_OUTER_PRIMARY` | 外屏为主屏 |
| `PROPERTY_FEATURE_DUAL_DISPLAY_INTERNAL_DEFAULT` | 双屏模式 |
| `PROPERTY_FEATURE_REAR_DISPLAY` | 后置显示模式 |
| `PROPERTY_POWER_CONFIGURATION_TRIGGER_SLEEP` | 该状态触发休眠 |
| `PROPERTY_POWER_CONFIGURATION_TRIGGER_WAKE` | 该状态触发唤醒 |

### 24.5.2 设备状态提供者

`DeviceStateProvider` 接口提供物理设备状态。`FoldableDeviceStateProvider` 是标准实现，它读取铰链角度传感器和霍尔效应传感器以确定折叠姿态。提供者将状态变化报告给 `DeviceStateManagerService`，后者再咨询 `DeviceStatePolicy` 以确定合适的系统响应。可折叠设备提供者及策略位于专用模块 `frameworks/base/services/foldables/devicestateprovider/` 中（`FoldableDeviceStateProvider.java`、`BookStyleDeviceStatePolicy.java`），而 `DeviceStatePolicy` 接口位于 `frameworks/base/services/core/java/com/android/server/devicestate/`。

```mermaid
graph TD
    subgraph "Hardware"
        HA["Hinge Angle Sensor"]
        HE["Hall Effect Sensor"]
    end

    subgraph "DeviceStateManagerService"
        FDSP["FoldableDeviceStateProvider"]
        DSMS2["DeviceStateManagerService"]
        DSP["DeviceStatePolicy<br/>(BookStyleDeviceStatePolicy)"]
    end

    subgraph "Consumers"
        DMS2["DisplayManagerService"]
        WMS2["WindowManagerService"]
        PM["PowerManager"]
    end

    HA --> FDSP
    HE --> FDSP
    FDSP -->|"new base state"| DSMS2
    DSMS2 --> DSP
    DSP -->|"committed state"| DMS2
    DSP -->|"committed state"| WMS2
    DSP -->|"wake/sleep trigger"| PM
```

### 24.5.3 LogicalDisplayMapper：显示切换

`LogicalDisplayMapper` 是实现可折叠显示过渡的关键组件。当设备在状态之间转换（例如从 CLOSED 到 OPEN）时，该映射器需要：

1. **识别新状态下哪些物理显示器已启用**：通过 `DeviceStateToLayoutMap`（从设备状态标识符到 `Layout` 对象的映射，描述哪些显示器处于活动状态及其位置）。

2. **为默认 `LogicalDisplay` 交换底层的 `DisplayDevice`**：逻辑显示 ID（0）保持不变，但其背后的物理显示从外屏变为内屏（或相反）。

3. **管理过渡**：使用 `mIsInTransition` 标志和超时（`TIMEOUT_STATE_TRANSITION_MILLIS = 500ms`）来处理过渡耗时过长的情况。

```mermaid
sequenceDiagram
    participant DSM as DeviceStateManagerService
    participant DMS3 as DisplayManagerService
    participant LDM2 as LogicalDisplayMapper
    participant LD as LogicalDisplay (ID=0)

    DSM->>DMS3: onStateChanged(STATE_OPEN)
    DMS3->>LDM2: setDeviceStateLocked(STATE_OPEN)
    LDM2->>LDM2: Look up Layout for STATE_OPEN
    LDM2->>LDM2: Mark displays in transition
    Note over LDM2: Layout says: inner display enabled,<br/>outer display disabled
    LDM2->>LD: setPrimaryDisplayDeviceLocked(innerDevice)
    LDM2->>LDM2: Send LOGICAL_DISPLAY_EVENT_SWAPPED
    LDM2->>LDM2: Disable outer LogicalDisplay
    LDM2->>DMS3: Listener.onLogicalDisplayEvent(SWAPPED)
    DMS3->>DMS3: Notify WindowManager of display change
```

映射器会针对不同场景发出特定事件。完整的事件位定义在 `frameworks/base/services/core/java/com/android/server/display/LogicalDisplayMapper.java` 中；与显示切换相关的事件为：

```java
public static final int LOGICAL_DISPLAY_EVENT_SWAPPED = 1 << 3;
public static final int LOGICAL_DISPLAY_EVENT_DEVICE_STATE_TRANSITION = 1 << 5;
```

此外，Android 17 为已连接（外部）显示器和设备状态生命周期引入了专用位：
`LOGICAL_DISPLAY_EVENT_CONNECTED`（`1 << 7`）、
`LOGICAL_DISPLAY_EVENT_DISCONNECTED`（`1 << 8`）、
`LOGICAL_DISPLAY_EVENT_REFRESH_RATE_CHANGED`（`1 << 9`）、
`LOGICAL_DISPLAY_EVENT_STATE_CHANGED`（`1 << 10`）以及
`LOGICAL_DISPLAY_EVENT_COMMITTED_STATE_CHANGED`（`1 << 11`）。连接和断开事件与添加和移除事件不同：显示器可以在系统决定为其启用 `LogicalDisplay` 之前就物理上连接（并报告给已选择加入的应用）。

### 24.5.4 BookStyleDeviceStatePolicy

对于书本式可折叠设备（折叠轴垂直，类似书本），`BookStyleDeviceStatePolicy` 实现了 `DeviceStatePolicy` 以管理：

- **外屏到内屏过渡**：展开时，外屏内容迁移至内屏。该策略与 `DisplayManagerService` 和 `WindowManagerService` 协调，确保应用看到平滑过渡。

- **后置显示模式**：允许在设备打开时，将外屏用作取景器，内屏背对用户。此模式由 `PROPERTY_FEATURE_REAR_DISPLAY` 启用。

- **双屏模式**：内屏和外屏同时激活，由 `PROPERTY_FEATURE_DUAL_DISPLAY_INTERNAL_DEFAULT` 启用。

### 24.5.5 并发显示

现代可折叠设备可同时运行两块屏幕。`DisplayTopologyCoordinator` 管理显示器之间的空间关系，`DisplayTopologyStore` 接口持久化拓扑配置。在 Android 17 中，其具体实现为 `DisplayTopologyXmlStore`（`frameworks/base/services/core/java/com/android/server/display/DisplayTopologyXmlStore.java`），它在凭据加密系统目录下写入每个用户的 `display_topology.xml`（第 24.12 节将完整介绍多显示器拓扑 API）。当并发显示激活时，系统会：

- 如果显示器服务于不同目的，则分配独立的 `DisplayGroup` 实例
- 应用更严格的热亮度降低（并发模式下热数据 ID 发生变化）
- 根据触摸坐标将输入事件路由到正确的显示器

### 24.5.6 DeviceStateToLayoutMap

`DeviceStateToLayoutMap` 提供从设备状态标识符到 `Layout` 对象的映射，这些对象描述哪些显示器处于活动状态及其位置。默认状态 `STATE_DEFAULT` 映射到包含单个默认显示器的初始布局。每个布局指定：

- 哪些 `DisplayDevice` 已启用
- 每个显示器的位置（前、后、未知）
- 每个显示器的 `DisplayGroup` 名称
- 显示器之间的主从关系（用于亮度控制）

```mermaid
graph TD
    subgraph "Device State: CLOSED (0)"
        LC["Layout: outer display enabled<br/>Position: FRONT"]
    end

    subgraph "Device State: HALF_OPEN (1)"
        LH["Layout: inner display enabled<br/>Position: FRONT"]
    end

    subgraph "Device State: OPEN (2)"
        LO["Layout: inner display enabled<br/>Position: FRONT"]
    end

    subgraph "Device State: REAR (3)"
        LR["Layout: outer display enabled<br/>Position: REAR"]
    end

    subgraph "Device State: DUAL (4)"
        LD["Layout: both displays enabled<br/>Inner: FRONT, Outer: REAR"]
    end
```

### 24.5.7 显示切换事件

在显示切换期间，`LogicalDisplayMapper` 会发出一系列精心排序的事件：

```mermaid
sequenceDiagram
    participant LDM3 as LogicalDisplayMapper
    participant DMS6 as DisplayManagerService
    participant WMS3 as WindowManagerService
    participant APPS as Applications

    LDM3->>DMS6: LOGICAL_DISPLAY_EVENT_DEVICE_STATE_TRANSITION
    Note over DMS6: Transition begins, display may flicker
    LDM3->>DMS6: LOGICAL_DISPLAY_EVENT_SWAPPED
    DMS6->>WMS3: Display configuration changed
    WMS3->>WMS3: Recalculate DisplayContent bounds
    WMS3->>APPS: Configuration change callbacks
    LDM3->>DMS6: LOGICAL_DISPLAY_EVENT_BASIC_CHANGED
    Note over DMS6: Transition complete, new display active
```

`TIMEOUT_STATE_TRANSITION_MILLIS`（500ms）守卫确保停滞的过渡不会使系统处于不确定状态。

### 24.5.8 FoldSettingProvider

`FoldSettingProvider` 管理用户对可折叠行为的偏好：

- 折叠时是否镜像默认显示器
- 是否在显示拓扑中包含默认显示器
- 每个显示器的分辨率模式偏好

这些设置通过 `Settings.Secure` 读取，并影响 `LogicalDisplayMapper` 的布局决策。
## 24.6 显示器裁切区域（Display Cutout）与圆角（Rounded Corners）

### 24.6.1 DisplayCutout：非矩形屏幕的建模

`DisplayCutout` 表示显示器上无法用于显示内容的区域，通常是刘海（notch）、打孔摄像头（hole-punch camera）或灵动岛（dynamic island）。它是不可变对象，作为 `DisplayInfo` 和 `WindowInsets` 的一部分在系统中传递。

```java
// frameworks/base/core/java/android/view/DisplayCutout.java
public final class DisplayCutout {
    private final Rect mSafeInsets;
    private final Insets mWaterfallInsets;
    private final Rect[] mBounds;  // One rect per side (left, top, right, bottom)
    // ...
}
```

裁切区域定义了：

- **安全内边距（Safe insets）**——保证无裁切区域的矩形区域，以各边的内边距表示
- **边界矩形（Bounding rectangles）**——裁切区域在四个边上的精确边界
- **瀑布屏内边距（Waterfall insets）**——针对曲面（瀑布屏）显示器，显示面弯曲偏离平面的内边距

### 24.6.2 CutoutSpecification：配置 DSL

裁切区域形状通过设备覆盖资源 `R.string.config_mainBuiltInDisplayCutout` 定义，使用由 `CutoutSpecification` 解析的自定义规格语言：

```java
// frameworks/base/core/java/android/view/CutoutSpecification.java
```

规格支持类似 SVG 的路径命令（M、L、C、Q、Z 等），这些命令相对于显示器尺寸定义裁切区域的形状。解析器处理：

- **`@dp` 后缀**：以密度无关像素表示的值
- **`@bottom`、`@right`、`@center_vertical`**：定位快捷方式
- **`@left` 关键字**：将路径绑定到显示器的左侧

一个典型的居中打孔摄像头规格：

```
M 0,0
L -24,0
C -24,0 -24,24 0,24
L 0,48
C 0,48 24,48 24,24
L 24,0
C 24,0 0,0 0,0
@dp
@center_horizontal
```

### 24.6.3 裁切区域模式（Cutout Modes）

应用通过 `WindowManager.LayoutParams.layoutInDisplayCutoutMode` 声明其裁切区域处理偏好：

| 模式 | 常量 | 行为 |
|------|------|------|
| `LAYOUT_IN_DISPLAY_CUTOUT_MODE_DEFAULT` | 0 | 竖屏时内容避开裁切区域，横屏时使用全屏 |
| `LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES` | 1 | 内容扩展到短边上的裁切区域 |
| `LAYOUT_IN_DISPLAY_CUTOUT_MODE_NEVER` | 2 | 内容从不扩展到裁切区域 |
| `LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS` | 3 | 内容始终扩展到裁切区域 |

窗口管理器在计算窗口框架时，于 `DisplayPolicy` 中评估这些模式。对于 `ALWAYS`，窗口获得整个显示区域；对于 `NEVER`，窗口按裁切区域的安全内边距进行内缩。

### 24.6.4 WmDisplayCutout

`WmDisplayCutout`
(`frameworks/base/services/core/java/com/android/server/wm/utils/WmDisplayCutout.java`)
是窗口管理器内部的包装类，为 `DisplayCutout` 增加了旋转感知能力。当显示器旋转时，裁切区域边界也必须相应旋转。`WmDisplayCutout` 缓存旋转后的变体以避免重复计算：

```mermaid
graph LR
    DC2["DisplayCutout<br/>(from device config)"] --> WDC["WmDisplayCutout<br/>(rotation-aware)"]
    WDC --> R0["Rotation 0<br/>(original)"]
    WDC --> R90["Rotation 90<br/>(rotated bounds)"]
    WDC --> R180["Rotation 180"]
    WDC --> R270["Rotation 270"]
```

### 24.6.5 RoundedCorners 与 DisplayShape

现代显示器具有圆角，需要在布局中加以考虑：

- **`RoundedCorners`** 描述每个圆角的半径（左上、右上、左下、右下）。应用通过 `WindowInsets.getRoundedCorner()` 访问。
- **`DisplayShape`** 提供显示器的完整轮廓路径，同时考虑裁切区域和圆角。SystemUI 使用它绘制精确贴合显示器边缘的装饰。
- **`PrivacyIndicatorBounds`** 定义保留给隐私指示器（摄像头、麦克风）的区域，这些指示器可能与裁切区域重叠。

框架通过 `WindowDecoration` 向 `DecorCaptionView` 提供圆角半径信息，以便窗口装饰（自由模式下的标题栏）能够匹配显示器的圆角半径。

### 24.6.6 裁切区域旋转（Cutout Rotation）

当显示器旋转时，裁切区域必须随之旋转。`DisplayCutout` 类通过 `CutoutPathParserInfo` 提供旋转功能：

```java
// frameworks/base/core/java/android/view/DisplayCutout.java
private static final class CutoutPathParserInfo {
    final int displayWidth;
    final int physicalDisplayHeight;
    final int displayHeight;
    final float density;
    final String cutoutSpec;
    final int rotation;
    final float scale;
    final float physicalPixelDisplaySizeRatio;
}
```

路径在每次旋转时重新解析，解析器将旋转变换应用于 SVG 路径坐标。结果按 `(spec, width, height, density, rotation)` 元组缓存，以避免重复解析：

```java
// Static cache fields in DisplayCutout
@GuardedBy("CACHE_LOCK")
private static String sCachedSpec;
@GuardedBy("CACHE_LOCK")
private static int sCachedDisplayWidth;
@GuardedBy("CACHE_LOCK")
private static int sCachedDisplayHeight;
@GuardedBy("CACHE_LOCK")
private static float sCachedDensity;
@GuardedBy("CACHE_LOCK")
private static Pair<Path, DisplayCutout> sCachedCutout = NULL_PAIR;
```

### 24.6.7 侧边覆盖（Side Overrides）

对于在多个侧边都有裁切区域的设备（例如顶部有摄像头刘海、底部有传感器壳体），`DisplayCutout` 支持侧边覆盖，可将裁切区域边界重新映射到不同侧边：

```java
@GuardedBy("CACHE_LOCK")
private static int[] sCachedSideOverrides;
```

侧边覆盖允许 OEM 在物理裁切区域位置与规格解析器假设的默认映射不匹配时更正裁切区域定位。

### 24.6.8 模拟覆盖（Emulation Overlays）

为了开发和测试，可以在没有物理裁切区域的设备上，使用类别为 `com.android.internal.display_cutout_emulation` 的运行时资源覆盖（RRO）来模拟裁切区域。AOSP 包含几个模拟覆盖（高裁切、宽裁切、角裁切、双裁切），可通过以下方式启用：

```shell
cmd overlay enable com.android.internal.display_cutout_emulation.tall
```

---
## 24.7 SurfaceFlinger 合成（Composition）

### 24.7.1 架构概述

SurfaceFlinger 是 Android 的原生显示合成器。它作为一个独立服务运行（`/system/bin/surfaceflinger`），负责收集来自所有应用程序的图形层（layer），并将其合成为最终的显示输出。

合成架构经历了一次重要的“前端重构”，将层状态管理与合成管线分离：

```mermaid
graph TD
    subgraph "Front-End (New)"
        TH["TransactionHandler<br/>(receives SurfaceControl.Transaction)"]
        LLM["LayerLifecycleManager<br/>(layer creation/destruction)"]
        LH["LayerHierarchy<br/>(parent-child tree)"]
        LSB["LayerSnapshotBuilder<br/>(immutable snapshots)"]
    end

    subgraph "Composition Engine"
        CE3["CompositionEngine::present()"]
        OUT["Output<br/>(per-display)"]
        OL["OutputLayer<br/>(per-layer-per-display)"]
        RS["RenderSurface<br/>(framebuffer)"]
    end

    subgraph "Hardware"
        HWC2["HWComposer"]
        RE["RenderEngine<br/>(GPU fallback)"]
    end

    TH --> LLM
    LLM --> LH
    LH --> LSB
    LSB -->|"LayerSnapshots"| CE3
    CE3 --> OUT
    OUT --> OL
    OUT --> RS
    OL --> HWC2
    OL --> RE
```

### 24.7.2 LayerLifecycleManager（层生命周期管理器）

`LayerLifecycleManager` 拥有 `RequestedLayerState` 对象的集合，并管理其生命周期：

```cpp
// frameworks/native/services/surfaceflinger/FrontEnd/LayerLifecycleManager.h
class LayerLifecycleManager {
public:
    void addLayers(std::vector<std::unique_ptr<RequestedLayerState>>);
    void applyTransactions(const std::vector<QueuedTransactionState>&,
                           bool ignoreUnknownLayers = false);
    void onHandlesDestroyed(
            const std::vector<std::pair<uint32_t, std::string>>&,
            bool ignoreUnknownHandles = false);
    void commitChanges();
    // ...
};
```

生命周期模型简单明了：

1. **addLayers** —— 添加新层及其初始 `RequestedLayerState`。
2. **applyTransactions** —— 排队的事务更新层属性（位置、大小、缓冲区、透明度等）。
3. **onHandlesDestroyed** —— 当客户端释放其层句柄时，管理器将该层标记为销毁。没有父层且没有句柄的层会在 `commitChanges()` 时被销毁。
4. **commitChanges** —— 调用 `ILifecycleListener` 回调（`onLayerAdded`、`onLayerDestroyed`）并清除变更标志。

管理器通过 `ftl::Flags<RequestedLayerState::Changes>` 跟踪变更，这些标志在提交之间累积，使快照构建器能够执行增量更新。

### 24.7.3 LayerSnapshotBuilder（层快照构建器）

`LayerSnapshotBuilder` 遍历 `LayerHierarchy` 树，生成一个适用于 `CompositionEngine` 的 `LayerSnapshot` 对象有序列表：

```cpp
// frameworks/native/services/surfaceflinger/FrontEnd/LayerSnapshotBuilder.h
class LayerSnapshotBuilder {
public:
    void update(const Args&);
    std::vector<std::unique_ptr<LayerSnapshot>>& getSnapshots();
    void forEachVisibleSnapshot(const ConstVisitor& visitor) const;
    // ...
};
```

构建器实现了两种更新路径：

- **快速路径**（`tryFastUpdate`）：当仅发生缓冲区更新（无层级或几何变化）时，构建器可以在原地更新快照，无需重新遍历树。
- **完整更新**（`updateSnapshots`）：重新遍历层级，从父层向子层更新继承的属性（可见性、透明度、颜色变换、裁剪区域）。

快照一旦构建完成便不可变，为合成管线提供一致的层状态视图，且无需持有锁。

### 24.7.4 CompositionEngine（合成引擎）

`CompositionEngine` 协调实际的合成过程：

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/include/
//     compositionengine/CompositionEngine.h
class CompositionEngine {
public:
    virtual std::shared_ptr<Display> createDisplay(const DisplayCreationArgs&) = 0;
    virtual void present(CompositionRefreshArgs&) = 0;
    virtual void preComposition(CompositionRefreshArgs&) = 0;
    virtual void postComposition(CompositionRefreshArgs&) = 0;
    virtual HWComposer& getHwComposer() const = 0;
    virtual renderengine::RenderEngine& getRenderEngine() const = 0;
};
```

合成循环：

```mermaid
sequenceDiagram
    participant S as Scheduler
    participant SF2 as SurfaceFlinger
    participant CE4 as CompositionEngine
    participant OUT2 as Output (per display)
    participant HWC3 as HWComposer
    participant RE2 as RenderEngine

    S->>SF2: VSYNC callback
    SF2->>SF2: Collect transactions
    SF2->>SF2: Build LayerSnapshots
    SF2->>CE4: present(refreshArgs)
    CE4->>CE4: preComposition (release fences)
    CE4->>OUT2: prepare() - assign layers to HWC
    OUT2->>HWC3: validate()
    HWC3-->>OUT2: composition strategy
    alt Client composition needed
        OUT2->>RE2: drawLayers()
        RE2-->>OUT2: client target buffer
    end
    OUT2->>HWC3: presentDisplay()
    HWC3-->>OUT2: present fence
    CE4->>CE4: postComposition (resolve fences)
```

### 24.7.5 HWComposer 验证

硬件合成器（Hardware Composer, HWC）HAL 确定哪些层可以由专用叠加硬件（overlay hardware）处理，哪些层必须由 GPU 合成。验证循环如下：

1. **prepare/validate**：SurfaceFlinger 将所有层发送给 HWC。
2. **HWC 返回每层的合成类型**：
   - `DEVICE` —— HWC 直接处理该层（DMA 叠加平面）
   - `CLIENT` —— SurfaceFlinger 必须通过 GPU 渲染该层
   - `SIDEBAND` —— 边带流（例如硬件视频解码器）
   - `CURSOR` —— 光标叠加平面
3. **acceptChanges**：SurfaceFlinger 接受 HWC 的决策。
4. **客户端合成**：标记为 `CLIENT` 的层由 `RenderEngine` 绘制到客户端目标缓冲区中。
5. **presentDisplay**：HWC 合成所有平面并呈现。

这种两遍策略最大限度地减少了 GPU 的使用——在功能足够的硬件上，许多或全部层可由叠加平面处理，从而节省功耗并降低延迟。

### 24.7.6 RequestedLayerState（请求层状态）与变更跟踪

每个层的状态都捕获在 `RequestedLayerState` 中，该状态镜像了通过 `SurfaceControl.Transaction` 设置的属性：

```mermaid
classDiagram
    class RequestedLayerState {
        +layerId: uint32_t
        +name: string
        +parentId: uint32_t
        +relativeParentId: uint32_t
        +z: int32_t
        +position: vec2
        +bufferSize: Size
        +crop: Rect
        +alpha: float
        +color: half4
        +flags: uint32_t
        +transform: uint32_t
        +cornerRadius: float
        +backgroundBlurRadius: int
        +changes: Flags~Changes~
    }

    class Changes {
        <<flags>>
        Created
        Destroyed
        Hierarchy
        Geometry
        Content
        AffectsChildren
        FrameRate
        Visibility
        Buffer
    }

    RequestedLayerState --> Changes
```

`Changes` 标志对于快照构建器的增量更新路径至关重要。当只有 `Buffer` 发生变化（几何、层级或可见性未变）时，快速路径可以在现有快照中仅更新缓冲区引用，而无需重新遍历层级树。上面显示的标志是示意性的，并非详尽列表：完整的 `enum class Changes` 定义在 `frameworks/native/services/surfaceflinger/FrontEnd/RequestedLayerState.h` 中，还包括 `Input`、`Z`、`Mirror`、`Parent`、`RelativeParent`、`Metadata`、`SidebandStream`、`Animation`、`BufferSize`、`GameMode`，以及在 Android 17 周期中新增的 `PostProcess`（用于第 24.13 节描述的逐层 LUT 和图片配置文件处理）。

### 24.7.7 LayerHierarchy：父子树

`LayerHierarchy` 从 `RequestedLayerState` 对象构建一个有序树：

```mermaid
graph TD
    ROOT["Root"]
    ROOT --> D0["Display 0 Root"]
    D0 --> APP1["App Layer (z=0)"]
    D0 --> APP2["App Layer (z=1)"]
    D0 --> SYS["System Overlay (z=100)"]
    APP1 --> CHILD1["Child Surface (z=0)"]
    APP1 --> CHILD2["Child Surface (z=1)"]
    APP2 --> REL["Relative Layer<br/>(relativeParent=SYS)"]
```

层级处理以下内容：

- **Z 排序**：子层在其父层内按 Z 值排序
- **相对层**：相对于非父层定位的层（用于 PopupWindow、工具提示等）
- **镜像层**：引用另一层子树以实现显示镜像的层
- **循环检测**：在构建层级时，若检测到相对 Z 的循环，则调用 `LayerLifecycleManager::fixRelativeZLoop()` 打破循环（该方法位于 `LayerLifecycleManager` 中，从 `LayerHierarchy.cpp` 调用）。

### 24.7.8 LayerSnapshot 属性

构建器计算出的每个 `LayerSnapshot` 包含：

- 已解析的几何信息（来自所有祖先的组合变换、裁剪区域和位置）
- 已解析的可见性（考虑父层透明度、标志和裁剪区域）
- 已解析的颜色变换（来自所有祖先的组合）
- 缓冲区引用和获取栅栏（acquire fence）
- 阴影设置
- 逐层色彩空间
- 圆角半径（结合层自身的半径与父层的半径）
- 合成类型提示

快照按 Z 轴排序，并在传递给 `CompositionEngine` 之前过滤可见性。

### 24.7.9 Output（输出）与 OutputLayer（输出层）

对于每个显示器，`CompositionEngine` 创建一个 `Output`，用于管理：

- 该显示的 `RenderSurface`（帧缓冲区或虚拟显示表面）
- `DisplayColorProfile`（原生色域、HDR 能力）
- `OutputLayer` 对象列表（该显示上每个可见层对应一个）

`OutputLayer` 跟踪每显示合成状态：

- HWC 合成类型（`DEVICE`、`CLIENT`、`CURSOR`）
- 显示本地几何信息（显示投影后）
- 该输出的缓冲区句柄和栅栏
- 该层是否需要 sRGB 到显示色域的转换

### 24.7.10 性能：GPU 合成与 HWC 合成

GPU 合成与 HWC 合成之间的选择对功耗和延迟有显著影响：

| 方面 | HWC（叠加） | GPU（客户端） |
|------|-------------|---------------|
| 功耗 | 低（DMA 从缓冲区读取） | 高（着色器执行） |
| 延迟 | 1 个 VSYNC | 1-2 个 VSYNC（GPU + 呈现） |
| 容量 | 有限平面数（4-8） | 无限制 |
| 变换 | 有限（缩放、旋转、裁剪） | 任意 |
| 混合 | 有限模式 | 完整着色器支持 |
| 逐像素透明度 | 有时支持 | 始终支持 |

HWC 的验证决定了最佳拆分方案。现代 SoC 提供 4-8 个叠加平面，每个平面可从不同的缓冲区扫描输出。超出硬件容量或需要不支持的变换（例如复杂模糊）的层，将回退到 GPU 合成。

---
## 24.8 缓冲区队列（BufferQueue）与 BLAST 缓冲区队列（BLASTBufferQueue）

### 24.8.1 缓冲区队列（BufferQueue）：生产者-消费者模型

`BufferQueue` 是用于在生产者（应用、相机、视频解码器）与消费者（SurfaceFlinger、ImageReader、视频编码器）之间传递图形缓冲区的核心数据结构。它实现了一个基于槽位的缓冲池：

```mermaid
stateDiagram-v2
    [*] --> FREE : Allocated
    FREE --> DEQUEUED : dequeueBuffer
    DEQUEUED --> QUEUED : queueBuffer
    DEQUEUED --> FREE : cancelBuffer
    QUEUED --> ACQUIRED : acquireBuffer
    ACQUIRED --> FREE : releaseBuffer
```

每个 BufferQueue 拥有固定数量的槽位（典型为 3 个，用于三重缓冲）。状态如下：

| 状态 | 所有者 | 描述 |
|------|--------|------|
| `FREE` | BufferQueue | 可供生产者出列（dequeue） |
| `DEQUEUED` | 生产者 | 生产者正在向该缓冲区渲染 |
| `QUEUED` | BufferQueue | 等待消费者获取（acquire） |
| `ACQUIRED` | 消费者 | 消费者正在读取/合成该缓冲区 |

### 24.8.2 三重缓冲（Triple Buffering）

Android 默认使用三重缓冲：当显示器扫描输出缓冲区 A 而 SurfaceFlinger 正在合成缓冲区 B 时，应用可以渲染到缓冲区 C。这条流水线以增加一帧延迟为代价，最大化吞吐量：

```mermaid
gantt
    title Triple Buffering Pipeline
    dateFormat X
    axisFormat %s

    section Display
    Buffer A scanout    :a1, 0, 16
    Buffer B scanout    :b1, 16, 32
    Buffer C scanout    :c1, 32, 48

    section SurfaceFlinger
    Compose B           :sf1, 0, 16
    Compose C           :sf2, 16, 32
    Compose A           :sf3, 32, 48

    section App
    Render C            :app1, 0, 16
    Render A            :app2, 16, 32
    Render B            :app3, 32, 48
```

缓冲区数量可以调整。双重缓冲可减少延迟，但当渲染时间超过一个垂直同步（VSYNC）周期时，存在丢帧风险。

### 24.8.3 BLAST 缓冲区队列（BLASTBufferQueue）：基于事务的交付方式

`BLASTBufferQueue`（缓冲生命周期与同步传输，Buffer Lifecycle And Sync Transfer）取代了旧的 `BufferLayer` 方式——即 SurfaceFlinger 直接获取缓冲区。取而代之的是，客户端从 `BufferItemConsumer` 获取缓冲区，并通过 `SurfaceControl.Transaction` 将其交付给 SurfaceFlinger：

```mermaid
sequenceDiagram
    participant App as Application
    participant BBQ2 as BLASTBufferQueue
    participant BIC as BLASTBufferItemConsumer
    participant SC as SurfaceComposerClient
    participant SF3 as SurfaceFlinger

    App->>BBQ2: Surface.lockCanvas() / EGL swap
    BBQ2->>BBQ2: dequeueBuffer() from IGraphicBufferProducer
    App->>App: Render content
    App->>BBQ2: queueBuffer()
    BBQ2->>BIC: onFrameAvailable()
    BIC->>BBQ2: acquireBuffer()
    BBQ2->>SC: Transaction.setBuffer(surfaceControl, buffer)
    BBQ2->>SC: Transaction.setBufferCrop(...)
    BBQ2->>SC: Transaction.apply()
    SC->>SF3: Binder call with transaction
    SF3->>SF3: Apply in next composition cycle
    SF3-->>BBQ2: transactionCallback (latch time, present fence)
    BBQ2->>BIC: releaseBuffer (with release fence)
```

BLAST 的关键优势：

1. **原子更新**：缓冲区提交与几何变化（位置、裁剪、矩阵）捆绑在单个事务中，消除了缓冲区内容与窗口位置之间的撕裂。
2. **客户端控制**：客户端决定何时提交缓冲区，从而能够与其他操作（如 `SyncGroup`）同步。
3. **栅栏管理**：释放栅栏通过事务回调传回，`ReleaseBufferCallback` 确保正确的栅栏传播。

### 24.8.4 BLAST 缓冲区队列（BLASTBufferQueue）内部机制

`BLASTBufferQueue` 类管理多个映射：

```cpp
// frameworks/native/libs/gui/include/gui/BLASTBufferQueue.h
class BLASTBufferQueue : public ConsumerBase::FrameAvailableListener {
    sp<IGraphicBufferProducer> mProducer;
    sp<IGraphicBufferConsumer> mConsumer;
    sp<BLASTBufferItemConsumer> mBufferItemConsumer;
    // Submitted buffers awaiting release
    // Size hint: kSubmittedBuffersMapSizeHint = 8
    ftl::SmallMap<...> mSubmitted;
    // Dequeue timestamps for frame timing
    // Size hint: kDequeueTimestampsMapSizeHint = 32
    ftl::SmallMap<...> mDequeueTimestamps;
};
```

实际的 `BLASTBufferItemConsumer` 实例保存在 `mBufferItemConsumer` 中；`mConsumer` 是底层 BufferQueue 的纯 `IGraphicBufferConsumer` 端。

`syncNextTransaction()` 方法允许调用者在下一个事务生效之前拦截它，从而支持诸如 `ViewRootImpl` 在 `relayout` 期间同步提交缓冲区的操作。`mergeWithNextTransaction()` 允许将额外的事务操作（例如位置变化）与下一次缓冲区提交合并。

### 24.8.5 帧时间戳（Frame Timestamps）

`BLASTBufferItemConsumer` 扩展了 `BufferItemConsumer`，增加了帧事件历史跟踪功能。`updateFrameTimestamps()` 方法记录：

- 刷新开始时间
- GPU 合成完成栅栏
- 呈现栅栏
- 前一次释放栅栏
- 合成器时序
- 锁存时间
- 出列就绪时间

这些时间戳通过 `FrameEventHistoryDelta` 传回给应用，用于 `EGL_ANDROID_get_frame_timestamps` 和 `Choreographer.FrameInfo`。

### 24.8.6 栅栏同步（Fence Synchronization）

缓冲区流水线使用栅栏对象（基于 Linux 同步文件）在 CPU、GPU 和显示硬件之间同步访问：

```mermaid
sequenceDiagram
    participant App4 as Application (CPU)
    participant GPU as GPU
    participant BBQ3 as BLASTBufferQueue
    participant SF8 as SurfaceFlinger
    participant HWC4 as HWComposer

    App4->>GPU: Submit draw commands
    GPU-->>BBQ3: Acquire fence (GPU will signal when done)
    BBQ3->>SF8: Transaction with buffer + acquire fence
    SF8->>SF8: Wait for acquire fence before compositing
    SF8->>HWC4: presentDisplay()
    HWC4-->>SF8: Present fence (display will signal when scanout starts)
    SF8->>BBQ3: Release callback with release fence
    BBQ3->>App4: Buffer released, safe to draw again
    Note over App4: Wait for release fence before<br/>dequeuing same buffer
```

三种栅栏类型：

- **获取栅栏（Acquire fence）**：GPU 完成渲染时发出信号。SurfaceFlinger 在读取缓冲区之前必须等待它。
- **释放栅栏（Release fence）**：SurfaceFlinger/HWC 处理完缓冲区时发出信号。生产者在重用缓冲区之前必须等待它。
- **呈现栅栏（Present fence）**：合成后的帧开始在显示器上扫描输出时发出信号。用于帧时序测量。

### 24.8.7 图形分配器（Gralloc）缓冲区分配

缓冲区内存通过图形分配器硬件抽象层（Gralloc HAL）分配，返回由硬件特定内存（用于 HWC 扫描输出的连续 DRAM、用于 GPU 的平铺内存等）支持的 `GraphicBuffer` 对象。

`IGraphicBufferProducer` 和 `IGraphicBufferConsumer` 接口使用 Binder 在生产者与消费者进程之间共享 `GraphicBuffer` 句柄。实际的缓冲区内存通过文件描述符（dmabuf）共享，因此两个进程映射的是同一块物理内存。

### 24.8.8 BLAST 迁移历程

在 BLAST 之前，SurfaceFlinger 按照自己的时间线直接从 BufferQueue 获取缓冲区。这产生了同步问题：

1. **缓冲区与几何体不同步**：应用可能在将缓冲区排入队列（大小为 800x600）的同时请求将窗口大小调整为 1024x768。缓冲区和窗口几何体可能在不同的 SurfaceFlinger 帧中被应用，导致可见撕裂。

2. **无法原子更新**：多个相关更改（缓冲区 + 位置 + 裁剪 + 透明度）无法原子地应用。

3. **消费者端延迟**：SurfaceFlinger 必须轮询每个 BufferQueue 以获取新缓冲区，增加了延迟。

BLAST 通过将缓冲区获取移至客户端，并将缓冲区提交与几何变化捆绑在单个 `SurfaceControl.Transaction` 中，解决了上述所有问题。迁移是逐步进行的，受 `BLASTBufferQueue` 标志控制，现在是唯一受支持的路径。

### 24.8.9 同步组（SyncGroup）与跨表面同步

`BLASTBufferQueue.syncNextTransaction()` 支持跨表面同步。当 `ViewRootImpl` 需要将缓冲区提交与 `WindowContainerTransaction`（例如在 `relayout` 期间）同步时，它会注册一个同步回调：

```java
// In ViewRootImpl
mBlastBufferQueue.syncNextTransaction(transaction -> {
    // Merge buffer transaction with the relayout transaction
    mergedTransaction.merge(transaction);
    mergedTransaction.apply();
});
```

这确保了新缓冲区和新窗口边界出现在同一个 SurfaceFlinger 帧中，从而消除了调整大小时出现的闪烁。
## 24.9 虚拟显示与镜像（Virtual Display and Mirroring）

### 24.9.1 创建虚拟显示（Creating Virtual Displays）

虚拟显示（Virtual Display）支持渲染到屏幕外表面，用于屏幕录制、演示、Miracast 和虚拟设备框架（Virtual Device Framework）。它们通过 `DisplayManager.createVirtualDisplay()` 创建，该方法调用 `DisplayManagerService`：

```mermaid
sequenceDiagram
    participant App2 as Application
    participant DM2 as DisplayManager
    participant DMS4 as DisplayManagerService
    participant VDA as VirtualDisplayAdapter
    participant SF4 as SurfaceFlinger

    App2->>DM2: createVirtualDisplay(config)
    DM2->>DMS4: createVirtualDisplay(config, callback)
    DMS4->>DMS4: Permission checks
    DMS4->>VDA: createVirtualDisplayLocked(callback, config, ...)
    VDA->>SF4: SurfaceControl.createDisplay(name, secure)
    SF4-->>VDA: Display token
    VDA->>VDA: Create VirtualDisplayDevice
    VDA->>DMS4: sendDisplayDeviceEventLocked(ADDED)
    DMS4-->>App2: displayId
```

### 24.9.2 虚拟显示标志（Virtual Display Flags）

`VirtualDisplayConfig` 支持丰富的标志集来控制行为：

| 标志（Flag） | 描述（Description） |
|------|-------------|
| `VIRTUAL_DISPLAY_FLAG_PUBLIC` | 所有应用可见的显示 |
| `VIRTUAL_DISPLAY_FLAG_PRESENTATION` | 适用于演示 API（Presentation API） |
| `VIRTUAL_DISPLAY_FLAG_SECURE` | 保护内容；需要 `CAPTURE_SECURE_VIDEO_OUTPUT` 权限 |
| `VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY` | 永不镜像；仅显示自身内容 |
| `VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR` | 无内容时镜像默认显示 |
| `VIRTUAL_DISPLAY_FLAG_OWN_DISPLAY_GROUP` | 用于电源管理的独立 DisplayGroup（显示组） |
| `VIRTUAL_DISPLAY_FLAG_DEVICE_DISPLAY_GROUP` | 加入设备的主 DisplayGroup |
| `VIRTUAL_DISPLAY_FLAG_OWN_FOCUS` | 管理自身的焦点链（focus chain） |
| `VIRTUAL_DISPLAY_FLAG_SHOULD_SHOW_SYSTEM_DECORATIONS` | 在此显示上显示状态栏、导航栏 |
| `VIRTUAL_DISPLAY_FLAG_TRUSTED` | 系统信任的显示（需要 `INTERNAL_SYSTEM_WINDOW` 权限） |
| `VIRTUAL_DISPLAY_FLAG_ALWAYS_UNLOCKED` | 绕过此显示的锁屏（keyguard） |
| `VIRTUAL_DISPLAY_FLAG_STEAL_TOP_FOCUS_DISABLED` | 不从其他显示窃取焦点 |

### 24.9.3 VirtualDisplaySurface 与三路 BufferQueue 路由（Three-BQ Routing）

对于镜像或合成内容的虚拟显示，`VirtualDisplaySurface` 在 SurfaceFlinger 内管理一个三路 BufferQueue 路由系统：

```mermaid
graph LR
    subgraph "Producer Side"
        SF5["SurfaceFlinger<br/>(GPU composition output)"]
    end

    subgraph "VirtualDisplaySurface"
        SBQ["Source BQ<br/>(from GPU composition)"]
        SINK["Sink BQ<br/>(to consumer)"]
        VDS["Routing Logic"]
    end

    subgraph "Consumer Side"
        ENC["MediaCodec / Consumer"]
    end

    SF5 -->|"client composition target"| SBQ
    SBQ --> VDS
    VDS -->|"routed buffer"| SINK
    SINK --> ENC
```

路由逻辑处理三种情况：

1. **仅 GPU 合成（GPU composition only）**：GPU 合成后的输出直接从源 BufferQueue 到汇端 BufferQueue（sink BQ）。
2. **仅 HWC 合成（HWC composition only）**：HWC 直接写入汇端 BufferQueue。
3. **混合（Mixed）**：GPU 将客户端层合成到源 BufferQueue，然后 HWC 将所有内容（包括 GPU 输出）合成到汇端 BufferQueue。

`SinkSurfaceHelper` 管理汇端 BufferQueue，处理缓冲区分配、格式协商以及与消费者的栅栏同步（fence synchronization）。

### 24.9.4 使用镜像层（Mirror Layers）进行显示镜像

SurfaceFlinger 中的显示镜像通过镜像层实现。当虚拟显示镜像另一显示时，SurfaceFlinger 创建一个引用源显示层栈的镜像层：

```mermaid
graph TD
    subgraph "Source Display (ID=0)"
        LS0["LayerStack 0"]
        L1["App Layer"]
        L2["StatusBar Layer"]
        L3["NavBar Layer"]
    end

    subgraph "SurfaceFlinger"
        ML["Mirror Layer<br/>(references LayerStack 0)"]
    end

    subgraph "Virtual Display (ID=2)"
        LS2["LayerStack 2"]
        ML2["Mirror of LayerStack 0"]
    end

    LS0 --> L1
    LS0 --> L2
    LS0 --> L3
    L1 -.->|"mirrored"| ML
    L2 -.->|"mirrored"| ML
    L3 -.->|"mirrored"| ML
    ML --> ML2
    ML2 --> LS2
```

当层层级发生变化时，`LayerLifecycleManager` 管理镜像层引用。其公共入口点是 `updateDisplayMirrors()`，该方法委托给私有辅助方法 `updateDisplayMirrorLayers()`（位于 `frameworks/native/services/surfaceflinger/FrontEnd/LayerLifecycleManager.h`）。

### 24.9.5 MediaProjection 集成

`MediaProjection` 是用于屏幕捕获和录制的框架 API。它使用 `AUTO_MIRROR` 标志创建虚拟显示，并将输出路由到 `MediaCodec` 编码器或 `ImageReader`：

```mermaid
sequenceDiagram
    participant App3 as Screen Recorder
    participant MP as MediaProjectionManager
    participant DMS5 as DisplayManagerService
    participant CR as ContentRecorder
    participant VD as Virtual Display

    App3->>MP: getMediaProjection(resultCode, data)
    MP-->>App3: MediaProjection token
    App3->>DMS5: createVirtualDisplay(surface, AUTO_MIRROR)
    DMS5->>VD: Create virtual display
    DMS5->>CR: setContentRecordingSession(session)
    CR->>CR: Start mirroring source display
    Note over VD: Mirrors default display content<br/>to the virtual display surface
    App3->>App3: Read from Surface via MediaCodec
```

`WindowManagerService` 中的 `ContentRecorder` 管理正在进行的录制会话，处理显示变化、旋转和 `FLAG_SECURE` 排除（安全窗口在录制中显示为黑色）。

### 24.9.6 虚拟设备框架集成

虚拟设备框架（Virtual Device Framework，VDF）将虚拟显示扩展为完整的设备语义。`VirtualDeviceImpl` 管理：

- 一个或多个虚拟显示
- 虚拟输入设备（键盘、鼠标、触摸屏）
- 虚拟音频设备
- 窗口策略控制器（Window policy controllers）

`DisplayWindowPolicyController`（存储在 DMS 的 `mDisplayWindowPolicyControllers` 中）强制执行每显示窗口策略：哪些应用可以运行，是否显示锁屏，是否可以在虚拟显示上启动活动（activities）。

```java
// DisplayManagerService.java
final SparseArray<Pair<IVirtualDevice, DisplayWindowPolicyController>>
        mDisplayWindowPolicyControllers = new SparseArray<>();
```

### 24.9.7 WifiDisplayAdapter 与 Miracast

`WifiDisplayAdapter` 管理 Wi-Fi Display（Miracast）连接：

```mermaid
sequenceDiagram
    participant User as User
    participant DMS7 as DisplayManagerService
    participant WDA as WifiDisplayAdapter
    participant WDC as WifiDisplayController
    participant Sink as Miracast Sink

    User->>DMS7: Connect to WFD display
    DMS7->>WDA: requestConnectLocked(address)
    WDA->>WDC: requestConnect(address)
    WDC->>Sink: RTSP negotiation
    Sink-->>WDC: Connected
    WDC->>WDA: Create WifiDisplayDevice
    WDA->>DMS7: sendDisplayDeviceEventLocked(ADDED)
    DMS7->>DMS7: Create LogicalDisplay
    Note over DMS7: Virtual display mirrors<br/>default display to WFD sink
```

WFD 连接使用 RTSP 进行会话管理，使用 RTP 进行视频流传输。视频通过标准虚拟显示表面捕获并以 H.264 编码。

### 24.9.8 用于开发的 OverlayDisplayAdapter

`OverlayDisplayAdapter` 根据 `Settings.Global.OVERLAY_DISPLAY_DEVICES` 设置创建叠加显示（overlay displays）：

```shell
settings put global overlay_display_devices "1920x1080/320"
```

这会创建一个虚拟显示，以窗口形式显示在主显示器上。它在没有物理硬件的情况下对多显示开发非常有价值。格式支持多个显示，以分号分隔：

```shell
settings put global overlay_display_devices "1920x1080/320;1280x720/240"
```

### 24.9.9 外部显示策略（External Display Policy）

`ExternalDisplayPolicy` 管理外部显示连接（通过 HDMI、USB-C、DisplayPort）时的行为。它与 `DisplayManagerService` 协调以：

- 决定是镜像还是扩展
- 应用用户对显示的偏好
- 处理 `DEVELOPMENT_FORCE_DESKTOP_MODE_ON_EXTERNAL_DISPLAYS` 设置
- 管理 `ExternalDisplayStatsService` 以跟踪外部显示使用遥测数据

---
## 24.10 显示色彩管理

### 24.10.1 ColorDisplayService（色彩显示服务）

`ColorDisplayService` 通过一个由 `TintController` 实例组成的优先级排序管道来管理所有显示色彩变换：

```java
// frameworks/base/services/core/java/com/android/server/display/color/
//     ColorDisplayService.java
public final class ColorDisplayService extends SystemService {
    // ...
}
```

色彩模式常量本身在面向公众的 `android.hardware.display.ColorDisplayManager`（`frameworks/base/core/java/android/hardware/display/ColorDisplayManager.java`）中声明，并由服务导入：

```java
public static final int COLOR_MODE_NATURAL = 0;
public static final int COLOR_MODE_BOOSTED = 1;
public static final int COLOR_MODE_SATURATED = 2;
public static final int COLOR_MODE_AUTOMATIC = 3;
```

### 24.10.2 TintController（色调控制器）层级结构

每种色彩变换都实现为 `TintController` 的子类：

```mermaid
classDiagram
    class TintController {
        <<abstract>>
        +getMatrix(): float[]
        +setMatrix(int cct)
        +isActivated(): boolean
    }

    class ColorTemperatureTintController {
        -mMatrix: float[16]
        +Night Display (warm tint)
    }

    class DisplayWhiteBalanceTintController {
        -mCurrentColorTemperature
        +Ambient white balance
    }

    class GlobalSaturationTintController {
        -mMatrix: float[16]
        +Display saturation level
    }

    class ReduceBrightColorsTintController {
        -mMatrix: float[16]
        +Reduce bright colors (a11y)
    }

    class AppSaturationController {
        -mAppsMap: SparseArray
        +Per-app saturation (a11y)
    }

    TintController <|-- ColorTemperatureTintController
    TintController <|-- DisplayWhiteBalanceTintController
    TintController <|-- GlobalSaturationTintController
    TintController <|-- ReduceBrightColorsTintController
    TintController <|-- AppSaturationController
```

### 24.10.3 DisplayTransformManager（显示变换管理器）：优先级矩阵

`DisplayTransformManager` 维护一个按优先级排序的稀疏数组，包含多个 4x4 色彩矩阵，这些矩阵相乘后作为一个组合变换发送到 SurfaceFlinger：

```java
// frameworks/base/services/core/java/com/android/server/display/color/
//     DisplayTransformManager.java
public static final int LEVEL_COLOR_MATRIX_NIGHT_DISPLAY = 100;
public static final int LEVEL_COLOR_MATRIX_DISPLAY_WHITE_BALANCE = 125;
public static final int LEVEL_COLOR_MATRIX_SATURATION = 150;
public static final int LEVEL_COLOR_MATRIX_GRAYSCALE = 200;
public static final int LEVEL_COLOR_MATRIX_REDUCE_BRIGHT_COLORS = 250;
public static final int LEVEL_COLOR_MATRIX_INVERT_COLOR = 300;
```

层级定义了合成顺序。当多个变换同时激活（例如，夜间显示 + 灰度）时，矩阵按层级顺序相乘：

```mermaid
graph LR
    ND["Night Display<br/>(level 100)"] --> WB["White Balance<br/>(level 125)"]
    WB --> SAT["Saturation<br/>(level 150)"]
    SAT --> GRAY["Grayscale<br/>(level 200)"]
    GRAY --> RBC["Reduce Bright Colors<br/>(level 250)"]
    RBC --> INV["Invert Color<br/>(level 300)"]
    INV --> FINAL["Combined Matrix<br/>(sent to SurfaceFlinger)"]
```

组合后的矩阵通过 Binder 事务代码发送到 SurfaceFlinger：

```java
private static final int SURFACE_FLINGER_TRANSACTION_COLOR_MATRIX = 1015;
private static final int SURFACE_FLINGER_TRANSACTION_DALTONIZER = 1014;
private static final int SURFACE_FLINGER_TRANSACTION_SATURATION = 1022;
private static final int SURFACE_FLINGER_TRANSACTION_DISPLAY_COLOR = 1023;
```

### 24.10.4 夜间显示（Night Display）

夜间显示（蓝光过滤）使用 `ColorTemperatureTintController` 将显示色温向暖色偏移。它支持三种激活模式：

| 模式 | 常量 | 行为 |
|------|------|------|
| 已停用 | `AUTO_MODE_DISABLED` | 仅手动开启/关闭 |
| 自定义计划 | `AUTO_MODE_CUSTOM_TIME` | 用户定义的开始/结束时间 |
| 黄昏模式 | `AUTO_MODE_TWILIGHT` | 根据日出/日落自动调节 |

黄昏模式与 `TwilightManager` 集成，基于设备位置计算本地日出和日落时间。

色温通过 CCT（相关色温）到 RGB 的变换转换为 4x4 矩阵。`CctEvaluator` 类使用校准数据的样条（Spline）插值将 CCT 值映射到矩阵系数。

### 24.10.5 显示白平衡（Display White Balance）

`DisplayWhiteBalanceTintController` 使用环境光传感器数据在不同光照条件下保持一致的白色外观。`DisplayWhiteBalanceController` 从色温传感器（或从环境光传感器推导）读取数据，并计算一个校正矩阵，该矩阵会调整显示白点以补偿环境光照。

### 24.10.6 SurfaceFlinger 色彩管道（Color Pipeline）

在 SurfaceFlinger 端，色彩管理涉及以下方面：

1. **逐层色彩空间**：每个图层声明其色彩空间（sRGB、Display P3、BT.2020）。SurfaceFlinger 在合成过程中将其转换为输出色彩空间。

2. **显示色彩配置文件**：`DisplayColorProfile` 描述显示器的原生色彩色域和受支持的 HDR 类型。

3. **HDR 处理**：当显示器不原生支持 HDR 格式时，HDR 内容（HDR10、HLG、杜比视界）会通过 RenderEngine 进行色调映射。

4. **色彩模式**：HAL 支持多种色彩模式（例如 sRGB、Display P3、原生），SurfaceFlinger 可根据内容需求在这些模式间切换。

### 24.10.7 HDR 输出控制（HDR Output Control）

DMS 提供 HDR 输出控制，允许用户禁用特定的 HDR 类型：

```java
// DisplayManagerService.java
private int[] mUserDisabledHdrTypes = {};
private boolean mAreUserDisabledHdrTypesAllowed = true;
```

`HdrConversionMode` 控制系统范围的 HDR 格式转换：

- **直通**：HDR 内容原样发送到显示器
- **系统选择**：系统选择最佳输出格式
- **强制 SDR**：所有内容色调映射到 SDR

### 24.10.8 按应用色彩变换（Per-App Color Transforms）

`AppSaturationController` 为辅助功能提供按应用的去饱和处理。当辅助功能服务请求降低特定应用的饱和度时，该控制器会维护每个 UID 的饱和度等级：

```mermaid
graph LR
    A11Y["AccessibilityManager"] -->|"setAppSaturation(uid, level)"| ASC["AppSaturationController"]
    ASC -->|"per-layer colorTransform"| SF7["SurfaceFlinger<br/>(per-layer matrix)"]
```

与应用于所有内容的全局变换不同，按应用变换在 SurfaceFlinger 中作为逐层色彩矩阵应用，允许不同应用同时具有不同的饱和度等级。

### 24.10.9 色盲矫正（Daltonizer，色觉缺陷校正）

色盲矫正器为色觉缺陷用户应用色彩校正矩阵。它支持三种类型：

- **红色弱（Protanomaly）** —— 红色弱
- **绿色弱（Deuteranomaly）** —— 绿色弱
- **蓝色弱（Tritanomaly）** —— 蓝色弱

校正矩阵通过 `SURFACE_FLINGER_TRANSACTION_DALTONIZER`（1014）事务代码发送到 SurfaceFlinger。它独立于色彩矩阵管道运行——色盲矫正器在 SurfaceFlinger 的着色器中作为一个单独的变换应用。

### 24.10.10 超暗模式（Even Dimmer，更暗模式）

“超暗模式”是一项辅助功能（以前称为“额外暗”），它通过应用一个调暗色彩矩阵，将显示亮度降低到最低硬件亮度以下。`ReduceBrightColorsTintController` 生成一个缩放所有色彩通道的矩阵，而 `ColorDisplayService` 则限制调暗程度：

```java
// frameworks/base/services/core/java/com/android/server/display/color/
//     ColorDisplayService.java
private static final int EVEN_DIMMER_MAX_PERCENT_ALLOWED = 100;
```

百分比通过 `Settings.Secure.REDUCE_BRIGHT_COLORS_LEVEL` 设置，并转换为对角线值小于 1.0 的矩阵。此功能与硬件亮度控制协同工作（而非代替），使显示器看起来比背光最低值更暗。在 Android 17 中，该功能已毕业：`even_dimmer` aconfig 标志已被移除，实现（由 `DisplayDeviceConfig.isEvenDimmerAvailable()` 和 `LocalDisplayAdapter` 中的超暗尼特到亮度映射驱动）不再受标志门控。

### 24.10.11 色彩模式选择（Color Mode Selection）

面向用户的“显示”设置提供色彩模式选择：

| 模式 | 常量 | 描述 |
|------|------|------|
| 自然 | `COLOR_MODE_NATURAL`（0） | 校准后的 sRGB |
| 增强 | `COLOR_MODE_BOOSTED`（1） | 略微增强的饱和度 |
| 饱和 | `COLOR_MODE_SATURATED`（2） | 广色域、鲜艳色彩 |
| 自动 | `COLOR_MODE_AUTOMATIC`（3） | 根据内容自动切换 |

在“自动”模式下，系统会根据可见内容的色彩空间在 sRGB 和显示器的原生广色域之间切换。此信息通过 `SURFACE_FLINGER_TRANSACTION_DISPLAY_COLOR`（1023）事务代码传递给 SurfaceFlinger。

---
## 24.11 显示器电源

### 24.11.1 DisplayPowerController：状态机

`DisplayPowerController`（Android 17 中约 3,280 行）管理单个显示器的电源状态。它在自己的处理器上运行，并与 `PowerManagerService`（通过 `DisplayPowerCallbacks`）以及显示器硬件进行异步通信。

```java
// frameworks/base/services/core/java/com/android/server/display/
//     DisplayPowerController.java
final class DisplayPowerController implements
        AutomaticBrightnessController.Callbacks,
        DisplayWhiteBalanceController.Callbacks {
    // Message types
    private static final int MSG_UPDATE_POWER_STATE = 1;
    private static final int MSG_SCREEN_ON_UNBLOCKED = 2;
    private static final int MSG_SCREEN_OFF_UNBLOCKED = 3;
    // ...
}
```

### 24.11.2 显示器电源状态

显示器遵循严格的状态机：

```mermaid
stateDiagram-v2
    [*] --> OFF
    OFF --> ON : POLICY_BRIGHT or POLICY_DIM
    ON --> DOZE : POLICY_DOZE
    ON --> OFF : POLICY_OFF
    DOZE --> DOZE_SUSPEND : timeout
    DOZE --> ON : user interaction
    DOZE_SUSPEND --> DOZE : proximity wakeup
    DOZE_SUSPEND --> OFF : POLICY_OFF
    DOZE --> OFF : POLICY_OFF
    ON --> ON_SUSPEND : suspend request

    state ON {
        BRIGHT --> DIM : timeout
        DIM --> BRIGHT : user interaction
    }
```

来自 `PowerManagerService` 的 `DisplayPowerRequest` 指定了所需的策略：

| 策略 | 描述 |
|------|------|
| `POLICY_OFF` | 显示器完全关闭 |
| `POLICY_DOZE` | 低功耗常亮显示（AOD） |
| `POLICY_DIM` | 显示器变暗（接近休眠） |
| `POLICY_BRIGHT` | 正常亮度 |

### 24.11.3 亮度控制

`DisplayPowerController` 中的亮度管道涉及多种策略：

```mermaid
graph TD
    subgraph "Brightness Inputs"
        USER["User Setting<br/>(brightness slider)"]
        AUTO["AutomaticBrightnessController<br/>(light sensor)"]
        CLAMP["BrightnessClamperController<br/>(thermal, power, HBM)"]
        TEMP["DisplayWhiteBalanceController"]
    end

    subgraph "DisplayBrightnessController"
        DBC["Strategy Selection"]
        STRAT["DisplayBrightnessStrategy"]
    end

    subgraph "Output"
        ANIM["RampAnimator<br/>(smooth transitions)"]
        DPS["DisplayPowerState<br/>(screen brightness)"]
        SF6["SurfaceFlinger<br/>(setDisplayBrightness)"]
    end

    USER --> DBC
    AUTO --> DBC
    CLAMP --> DBC
    TEMP --> DBC
    DBC --> STRAT
    STRAT --> ANIM
    ANIM --> DPS
    DPS --> SF6
```

**自动亮度控制器（AutomaticBrightnessController）** 读取环境光传感器，并应用用户的亮度曲线配置（`BrightnessConfiguration`）来确定目标亮度。它支持多种模式：

| 模式 | 常量 | 描述 |
|------|------|------|
| 默认 | `AUTO_BRIGHTNESS_MODE_DEFAULT` | 标准自动亮度 |
| 空闲 | `AUTO_BRIGHTNESS_MODE_IDLE` | 空闲时降低亮度 |
| 微光（Doze） | `AUTO_BRIGHTNESS_MODE_DOZE` | AOD 亮度曲线 |
| 就寝穿戴 | `AUTO_BRIGHTNESS_MODE_BEDTIME_WEAR` | Wear OS 就寝模式 |

**亮度限制控制器（BrightnessClamperController）**
（`frameworks/base/services/core/java/com/android/server/display/brightness/clamper/BrightnessClamperController.java`）
通过同一包中的一组 `BrightnessModifier` 实现来施加亮度限制，每个修饰器贡献一个上限或下限：

- 热节流（`BrightnessThermalModifier`）：设备温度高时降低亮度
- 电源约束（`BrightnessPowerModifier`）和省电模式（`BrightnessLowPowerModeModifier`）
- HDR 亮度提升（`HdrBrightnessModifier`）
- 低/高环境照度限制（`BrightnessLowLuxModifier`、`BrightnessMaxLuxModifier`）以及穿戴就寝模式（`BrightnessWearBedtimeModeModifier`）

Android 17 添加了一个专用的 `MODIFIER_SUNLIGHT` 亮度原因（`BrightnessReason.MODIFIER_SUNLIGHT = 0x40`，位于 `frameworks/base/services/core/java/com/android/server/display/brightness/BrightnessReason.java`），以便将用于对抗直射阳光的亮度与普通自动亮度区分开来。17 版本还将原来的 `NormalBrightnessModeController` 合并到这个限制框架中（由 `refactor_normal_brightness_mode_controller` 标志控制）。

### 24.11.4 常亮显示（AOD）

AOD 支持需要 `DisplayPowerController`、`DreamManagerService` 和 SurfaceFlinger 之间的协调：

1. **DreamManagerService** 启动 AOD 梦境（一个带有 `ACTIVITY_TYPE_DREAM` 的 `DreamService`）。
2. **DisplayPowerController** 转换到 `POLICY_DOZE` 状态，将显示器设置为低功耗状态。
3. **SurfaceFlinger** 可能切换到特殊的显示模式，降低刷新率和颜色深度。
4. **DisplayPowerState** 将屏幕亮度管理到 AOD 水平。

`ColorFade` 动画（屏幕关闭效果）使用 OpenGL ES 渲染，实现平滑的渐黑或渐至 AOD 的过渡。

### 24.11.5 休眠令牌（Sleep Tokens）

休眠令牌是显示电源状态与 Activity 生命周期交互的机制。当显示器进入休眠时，`ActivityTaskManagerService` 获取休眠令牌，这会冻结 Activity 生命周期——屏幕关闭时任何 Activity 都不会恢复或暂停。

当 `DisplayPowerController` 发出屏幕关闭信号时，会触发：

1. `PowerManager.goToSleep()` —— 启动休眠序列
2. `ActivityTaskManagerInternal.acquireSleepToken()` —— 冻结该显示器的 Activity 生命周期
3. 处于 RESUMED 状态的 Activity 被暂停
4. 窗口管理器应用 `DISPLAY_STATE_OFF` 标志

当显示器唤醒时，休眠令牌被释放，前台 Activity 恢复。

### 24.11.6 接近传感器

`DisplayPowerProximityStateController` 管理在通话期间关闭显示器的接近传感器：

```mermaid
stateDiagram-v2
    [*] --> Unknown
    Unknown --> Near : sensor reports NEAR
    Unknown --> Far : sensor reports FAR
    Near --> Far : sensor reports FAR
    Far --> Near : sensor reports NEAR
    Near --> Unknown : timeout / call ended
```

当接近状态为 NEAR 且有电话通话时，显示器被强制关闭。防抖动机制防止传感器读数波动时屏幕闪烁。

### 24.11.7 updatePowerState() 管道

`DisplayPowerController` 的核心是 `updatePowerState()` 方法，由 `MSG_UPDATE_POWER_STATE` 触发。这是一个大型单次遍历方法，用于评估当前状态并计算所需的显示电源配置：

```mermaid
flowchart TD
    A["MSG_UPDATE_POWER_STATE"] --> B["Read pending power request"]
    B --> C["Compute desired screen state<br/>(ON, DOZE, OFF)"]
    C --> D["Initialize display power state<br/>if first time"]
    D --> E["Handle proximity sensor"]
    E --> F["Determine brightness source<br/>(user, auto, override)"]
    F --> G["Apply brightness clamping<br/>(thermal, HBM, RBC)"]
    G --> H["Compute brightness ramp<br/>(fast for user, slow for auto)"]
    H --> I["Apply color fade animation<br/>(screen on/off effect)"]
    I --> J["Set display brightness<br/>via DisplayBlanker"]
    J --> K["Report screen state<br/>to policy (TURNING_ON, ON, etc.)"]
    K --> L{"State settled?"}
    L -->|"No"| M["Re-post MSG_UPDATE_POWER_STATE"]
    L -->|"Yes"| N["Report ready to PowerManager"]
```

该方法使用状态机来跟踪屏幕开/关报告：

| 状态 | 常量 | 含义 |
|------|------|------|
| 未报告 | `REPORTED_TO_POLICY_UNREPORTED` (-1) | 初始状态 |
| 屏幕关闭 | `REPORTED_TO_POLICY_SCREEN_OFF` (0) | 显示器确认关闭 |
| 正在开启 | `REPORTED_TO_POLICY_SCREEN_TURNING_ON` (1) | 显示器正在上电 |
| 屏幕开启 | `REPORTED_TO_POLICY_SCREEN_ON` (2) | 显示器确认开启 |
| 正在关闭 | `REPORTED_TO_POLICY_SCREEN_TURNING_OFF` (3) | 显示器正在下电 |

### 24.11.8 亮度渐变动画

`DisplayPowerController` 使用 `DualRampAnimator`（`RampAnimator` 的扩展）来平滑过渡亮度。双渐变同时处理 HDR 亮度和 SDR 亮度：

- **上升渐变**：最大时间 `mBrightnessRampIncreaseMaxTimeMillis`（例如，室外时温和变亮，2000ms）
- **下降渐变**：最大时间 `mBrightnessRampDecreaseMaxTimeMillis`（例如，室内时温和变暗，5000ms）
- **空闲渐变**：单独的、通常更长的渐变时间，用于设备空闲时

渐变跳过逻辑（`RAMP_STATE_SKIP_INITIAL`、`RAMP_STATE_SKIP_AUTOBRIGHT`）允许屏幕开启时设置的初始亮度立即应用而无需动画，避免屏幕点亮时的可见亮度渐变。

### 24.11.9 高亮度模式（HBM）

`HighBrightnessModeController` 管理显示器的峰值亮度能力，该能力通常受热约束限制：

```mermaid
stateDiagram-v2
    [*] --> Normal
    Normal --> HBM_SV : Sunlight detected, lux > threshold
    HBM_SV --> Normal : Sunlight absent or thermal limit
    Normal --> HBM_HDR : HDR content displayed
    HBM_HDR --> Normal : No HDR content
    HBM_SV --> Throttled : Thermal warning
    Throttled --> Normal : Temperature drops
```

HBM 元数据（`HighBrightnessModeMetadata`）由 `HighBrightnessModeMetadataMapper` 按显示器维护，跟踪在 HBM 中的运行时间以实施状态持续时间限制，保护显示硬件。

### 24.11.10 亮度尼特范围

显示器管道记录详细的基于尼特的亮度范围用于遥测，从 0-1 尼特到 2750-3000 尼特共 37 个桶。在 Android 17 中，这部分位于抽取出的 `DisplayBrightnessReporter` 中，而不是直接在 `DisplayPowerController` 中：

```java
// frameworks/base/services/core/java/com/android/server/display/brightness/
//     DisplayBrightnessReporter.java
private static final float[] BRIGHTNESS_RANGE_BOUNDARIES = {
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 20, 30, 40, 50, 60, 70, 80,
    90, 100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1200,
    1400, 1600, 1800, 2000, 2250, 2500, 2750, 3000
};
```

类似地，环境光照水平被分桶为 14 个勒克斯范围，从 0-0.1 到 30000-100000 勒克斯，用于亮度事件跟踪。这些统计数据输入到 `BrightnessTracker` 以改进自适应亮度模型，并输入到 `FrameworkStatsLog` 以进行平台遥测。

### 24.11.11 主从亮度（Lead-Follower Brightness）

对于具有多个共享亮度的显示器的设备（例如，可折叠设备的内外屏应具有一致的亮度），`DisplayPowerController` 支持主从模型：

```java
private int mLeadDisplayId = Layout.NO_LEAD_DISPLAY;
```

当设置了 `mLeadDisplayId` 时，从显示器镜像主显示器的亮度决策，而不是运行自己的自动亮度算法。主从关系在 `DeviceStateToLayoutMap` 的 `Layout` 配置中定义。

### 24.11.12 显示卸载（Display Offload）

`DisplayOffloadSession` 支持将显示更新卸载到协处理器（例如，Wear OS 上的表盘）。当卸载激活时，主处理器可以进入深度睡眠，而协处理器处理简单的显示更新（时间、小组件）。会话通过 `DisplayManagerService` 中的 `DisplayOffloadSessionImpl` 管理。

当卸载处于活动状态且屏幕需要开启时（例如，抬腕唤醒），`MSG_OFFLOADING_SCREEN_ON_UNBLOCKED` 消息协调从协处理器到主显示管道的切换，通过 `SCREEN_ON_BLOCKED_BY_DISPLAYOFFLOAD_TRACE_NAME` 跟踪标记进行追踪。

---
## 24.12 连接显示器与显示拓扑 API

Android 的外部显示能力在 Android 17 中得到了显著增强。早期版本大多将内置面板镜像到 HDMI 或 USB-C 接收端，而 17 引入了业界一流的「显示拓扑（display topology）」——系统持久化并暴露给应用，同时增加了内容模式管理功能，使连接的显示器可以扩展工作空间，而不仅仅是镜像。

### 24.12.1 拓扑数据模型

拓扑以树形结构描述每个活动显示器的空间排列。
`DisplayTopology`
（`frameworks/base/core/java/android/hardware/display/DisplayTopology.java`）
将每个显示器存储为一个 `TreeNode`，该节点通过四个方向之一连接到其父节点：

```java
// frameworks/base/core/java/android/hardware/display/DisplayTopology.java
public static final int POSITION_LEFT = 0;
public static final int POSITION_TOP = 1;
public static final int POSITION_RIGHT = 2;
public static final int POSITION_BOTTOM = 3;
```

每个节点携带逻辑尺寸、密度、相对于父节点的连接侧，以及沿共享边缘的浮点偏移量（以密度无关像素为单位）。`DisplayTopology` 提供了 `addDisplay()`、`removeDisplay()`、`rearrange()` 以及一个 `normalize()` 步骤，用于限制偏移量并消除重叠，从而确保相邻显示器保持边缘连接。扁平化的 `DisplayTopologyGraph`
（`frameworks/base/core/java/android/hardware/display/DisplayTopologyGraph.java`）
邻接视图是输入系统用来在显示器之间的接缝处移动指针的数据。

### 24.12.2 公开的 DisplayManager API

应用和系统界面通过新的 `DisplayManager` 方法读取和调整布局，所有这些方法均由 `display_topology_api` 标志保护：

```java
// frameworks/base/core/java/android/hardware/display/DisplayManager.java
@FlaggedApi(Flags.FLAG_DISPLAY_TOPOLOGY_API)
public DisplayTopology getDisplayTopology();
public void setDisplayTopology(DisplayTopology topology);
public void registerTopologyListener(Executor executor,
        Consumer<DisplayTopology> listener);
public void unregisterTopologyListener(Consumer<DisplayTopology> listener);
```

`display_topology_api` 标志在 `frameworks/base/services/core/java/com/android/server/display/feature/display_flags.aconfig` 中被声明为 `is_fixed_read_only`，因此在给定的构建中，该 API 要么被编译包含，要么被排除。

### 24.12.3 协调器与按用户持久化

```mermaid
graph TD
    APP["App / System UI"] -->|"get/set/listen"| DM["DisplayManager"]
    DM --> DMS12["DisplayManagerService"]
    DMS12 --> COORD["DisplayTopologyCoordinator"]
    COORD -->|"onDisplayAdded/Changed/Removed"| TOPO["DisplayTopology<br/>(in-memory tree)"]
    COORD -->|"save/restore"| STORE["DisplayTopologyStore<br/>(interface)"]
    STORE --> XML["DisplayTopologyXmlStore<br/>(per-user XML)"]
    XML --> FILE["data/system_ce/&lt;userId&gt;/<br/>display_topology.xml"]
    COORD -->|"DisplayTopologyGraph"| INPUT["Input (cross-display pointer)"]
```

`DisplayTopologyCoordinator`
（`frameworks/base/services/core/java/com/android/server/display/DisplayTopologyCoordinator.java`）
维护实时拓扑，并对显示器添加、更改和移除事件做出响应。持久化逻辑抽象在 `DisplayTopologyStore` 接口之后，其在 Android 17 中的实现是 `DisplayTopologyXmlStore`。XML 存储将每个用户的 `display_topology.xml` 写入凭据加密的系统目录（`Environment.getDataSystemCeDirectory(userId)`），维护一个按最近使用顺序排列的已记住拓扑列表，并使用重排序阈值（`MIN_REORDER_WHICH_TRIGGERS_PERSISTENCE = 10`）进行批量写入，以避免小的重排序导致磁盘频繁写入。它还会读取设备 `etc display-config` 目录下的不可变供应商和产品拓扑文件。

### 24.12.4 内容模式：镜像与扩展

连接显示器工作的另一半是「内容模式管理（content-mode management）」，由 `enable_display_content_mode_management` 标志（命名空间 `lse_desktop_experience`）控制。启用后，连接的显示器可以在镜像模式或扩展模式下运行，并且对于支持的外部显示器，默认模式变为扩展模式。显示器通过 `DisplayDeviceInfo.FLAG_ALLOWS_CONTENT_MODE_SWITCH`
（`1 << 20`）声明其切换能力，而 `LogicalDisplay.canHostTasksLocked()` 使用该标志来决定显示器能否托管自己的任务栈，而不仅仅是反射默认显示器。用户偏好存储在 `Settings.Secure.MIRROR_BUILT_IN_DISPLAY` 中（1 = 镜像，0 = 扩展），`DisplayGroupAllocator` 选择每个显示器的内容模式和组。

两个策略类分工协作。`SecondaryDisplayPolicy`
（`frameworks/base/services/core/java/com/android/server/display/SecondaryDisplayPolicy.java`）
管理新连接显示器的处理方式，包括在桌面模式不可用时将桌面模式偏好降级为“询问”。`ExternalDisplayPolicy`
（`frameworks/base/services/core/java/com/android/server/display/ExternalDisplayPolicy.java`）
根据散热余量控制外部显示器：它注册一个 `SkinThermalStatusObserver`，当皮肤温度达到临界水平时调用 `disableExternalDisplays()`，然后发送 `EVENT_DISPLAY_CONNECTED` 通知系统其余部分。使用遥测（镜像、扩展、演示）通过 `ExternalDisplayStatsService` 流转。
## 24.13 自适应刷新率、HDR 与显示查找表（Display LUTs）

Android 17 在三个渲染质量领域取得进展，这些改进最终都体现在 SurfaceFlinger 和硬件合成器（Hardware Composer）中：自适应刷新率（Adaptive Refresh Rate）、连接显示器上的 HDR（HDR on Connected Displays）以及逐层颜色查找表（Per-Layer Colour Lookup Tables）。

### 24.13.1 自适应刷新率与帧率类别

可变刷新率（VRR）面板可运行连续范围的刷新率，而非仅限少数固定模式。SurfaceFlinger 通过 `DisplayMode.getVrrConfig()` 检测此能力，并在 `RefreshRateSelector`（路径：`frameworks/native/services/surfaceflinger/Scheduler/RefreshRateSelector.h`）中将其缓存为 `mIsVrrDisplay`。由于精确赫兹请求不适合连续范围，应用越来越倾向于以「帧率类别（Frame-Rate Category）」来表达意图：

```java
// frameworks/base/core/java/android/view/Surface.java
public static final int FRAME_RATE_CATEGORY_DEFAULT = 0;
public static final int FRAME_RATE_CATEGORY_NO_PREFERENCE = 1;
public static final int FRAME_RATE_CATEGORY_LOW = 2;
public static final int FRAME_RATE_CATEGORY_NORMAL = 3;
public static final int FRAME_RATE_CATEGORY_HIGH_HINT = 4;
public static final int FRAME_RATE_CATEGORY_HIGH = 5;
```

`RefreshRateSelector` 将这些类别映射到以 `kFrameRateCategoryRateNormal = 60_Hz` 和 `kFrameRateCategoryRateHigh = 90_Hz` 为锚点的赫兹范围（`kMinSupportedFrameRate = 20_Hz`）。类别投票以 `LayerVoteType::ExplicitCategory`（第 24.3.6 节）形式到达。

```mermaid
graph TD
    VRI13["ViewRootImpl<br/>setPreferredFrameRateCategory()"] -->|"Transaction.setFrameRateCategory()"| LFE["Layer (SurfaceFlinger)"]
    LFE --> LI["LayerInfo<br/>(isVoteValidForMrr)"]
    LI -->|"ExplicitCategory vote"| RRS13["RefreshRateSelector<br/>(VRR vs MRR)"]
    RRS13 --> RANGE["Hz range<br/>(Normal 60-120, High 90-120)"]
```

Android 17 围绕此功能的变动主要是对最初在 Android 16 中引入的 API 进行了改进。`Display.hasArrSupport()`（路径：`frameworks/base/core/java/android/view/Display.java`）允许调用者在多刷新率（MRR）面板上跳过 `setFrameRateCategory`，而 `LayerInfo::isVoteValidForMrr()` 则限制类别投票仅适用于 ARR/VRR 设备，除非设置了 `frame_rate_category_mrr` 标志。Android 17 还新增了 `Display.getFrameRateVelocityMapping()`（返回 `FrameRateVelocityPoint` 条目），以便滚动内容能将抛掷速度映射到目标帧率。MRR 专属标志 `frame_rate_category_mrr` 和 `mrr_full_frame_rate_list` 位于 `frameworks/native/services/surfaceflinger/surfaceflinger_flags_new.aconfig`。

### 24.13.2 连接显示器上的 HDR

HDR 输出不再仅限于内置面板。Android 17 在早期 `connected_display_hdr_v2` 之上新增了 `connected_display_hdr_v3` 标志（命名空间 `core_graphics`，位于 `surfaceflinger_flags_new.aconfig`），以支持在外接显示器上选择 HDR。系统范围的 HDR 转换仍通过 `HdrConversionMode` 表达：

```java
// frameworks/base/core/java/android/hardware/display/HdrConversionMode.java
public static final int HDR_CONVERSION_UNSUPPORTED = 0;
public static final int HDR_CONVERSION_PASSTHROUGH = 1;
public static final int HDR_CONVERSION_SYSTEM = 2;
public static final int HDR_CONVERSION_FORCE = 3;
```

关于刷新率策略，HDR 偏好现在通过 `HdrPreferenceVote`（路径：`frameworks/base/services/core/java/com/android/server/display/mode/HdrPreferenceVote.java`）参与到框架投票系统中。其 `updateSummary()` 方法对 `allowHdr` 标志执行 AND 操作，使得系统或电池驱动的投票即使在用户请求 HDR 时也能否决它。显示管理服务（DMS）继续通过 `mUserDisabledHdrTypes` 遵行按设备禁用的 HDR 类型。SurfaceFlinger 还通过 `true_hdr_screenshots` 和 `local_tonemap_screenshots` 标志获得了更高保真度的截图能力。

### 24.13.3 显示颜色查找表（Display Colour LUTs）

Android 17 提供了一个公共 API，用于将颜色查找表（LUT）附加到 surface 上，从而赋予应用和系统超出第 24.10 节全局矩阵管线的精细控制能力，以调整显示色彩变换。其原生表示为 `DisplayLuts`（路径：`frameworks/native/libs/gui/include/gui/DisplayLuts.h`），包含一个或多个 `Entry` 记录（每个记录带有维度、大小和采样键），以及一个持有 LUT 数据的共享内存文件描述符；HAL 能力由 `LutProperties`（路径：`frameworks/native/libs/gui/aidl/android/gui/LutProperties.aidl`）描述。

框架层的 surface 为 `frameworks/base/core/java/android/hardware/DisplayLuts.java` 和 `frameworks/base/core/java/android/hardware/LutProperties.java`：

```java
// frameworks/base/core/java/android/hardware/LutProperties.java
public static final int ONE_DIMENSION = 1;
public static final int THREE_DIMENSION = 3;
public static final int SAMPLING_KEY_RGB = 0;
public static final int SAMPLING_KEY_MAX_RGB = 1;
public static final int SAMPLING_KEY_CIE_Y = 2;
```

LUT 通过 `SurfaceControl.Transaction.setLuts()` 逐层附加（传递 `null` 可清除），应用可通过 `OverlayProperties.getLutProperties()` 发现设备支持情况，该方法对虚拟显示器返回 `null`。整个功能由 `luts_api` 标志控制。

### 24.13.4 图像配置文件（Picture Profiles）

一项相关的系统级功能允许连接电视类显示器逐层应用硬件图像处理（伽马、色温、色调、饱和度）。`PictureProfile`（路径：`frameworks/base/media/java/android/media/quality/PictureProfile.java`）通过不透明的 `PictureProfileHandle` 在 surface 层进行标识，并通过 `SurfaceControl.Transaction.setPictureProfileHandle()` 应用。由于硬件一次只能处理有限数量的层，活动集的数量受 `SurfaceControl.getMaxPictureProfiles()` 限制，并通过内容优先级进行仲裁。配置文件携带每个 HDR 流状态的变体（SDR、HDR10、杜比视界、HLG、HDR10+、HDR Vivid），并通过 `MediaQualityManager` 进行管理。该功能由 `apply_picture_profiles` 标志控制。
## 24.14 Android 17 中的 RenderEngine 与多显示模式设置

上述功能基于两个底层重构。

### 24.14.1 Skia Graphite RenderEngine 逐步推出

SurfaceFlinger 的 GPU 客户端合成路径（RenderEngine，第 24.7.10 节）正在从 Skia Ganesh 迁移到基于 Vulkan 的 Skia Graphite。Android 17 在 `frameworks/native/services/surfaceflinger/surfaceflinger_flags_new.aconfig` 中携带了一组分阶段推出的标志：`force_compile_graphite_renderengine`（编译但不启用 Graphite；也可通过 `debug.renderengine.graphite` 系统属性切换），以及每个设备选择加入的推出标志 `graphite_renderengine_preview_rollout`、`graphite_renderengine_preview2_rollout` 和 `graphite_renderengine_desktop_rollout`。所有这些标志默认均未启用；最终状态由每个设备的发布配置决定。

### 24.14.2 原子化多显示模式设置（Atomic Multi-Display Modeset）

已连接显示和拓扑功能依赖于 SurfaceFlinger 中重构的模式设置路径，该路径可以原子化地更改多个显示器的模式，而不是依次更改。Android 17 的工作增加了 `SurfaceControl` 原子模式设置 API、显示命令模式设置实现以及模式设置状态机（SurfaceFlinger aconfig 文件中的 `modeset_multi_display`、`display_command_modeset`、`modeset_state_machine` 和 `synced_resolution_switch` 标志）。节奏设置器（Pacesetter）选择（第 24.3.7 节）也进行了更新，以优先选择能够支持最高峰值帧率的显示器，并且从 SurfaceFlinger 中移除了传统的 HIDL 电源路径。跟随（辅助）显示器（Follower displays）获得了自己的刷新率选择和反压处理，这样慢速的外部面板就不会阻塞节奏设置器。
## 尝试使用

显示栈通过 `dumpsys` 和 `cmd` 接口暴露了其大部分内部状态，这是将本章中的类与运行设备连接起来的最快方式。以下命令均可在标准 Android 17 构建上通过 `adb shell` 使用：

| 命令 | 用途 |
|---------|---------|
| `dumpsys display` | DisplayManagerService 状态：逻辑显示屏（logical displays）、设备、分组、模式投票 |
| `dumpsys SurfaceFlinger` | SurfaceFlinger 层树和合成统计 |
| `dumpsys SurfaceFlinger --frametimeline` | 每帧时序（预期 vs 实际显示） |
| `dumpsys SurfaceFlinger --list` | 列出所有图层 |
| `dumpsys window displays` | WindowManagerService 显示信息 |
| `dumpsys window display-areas` | DisplayArea 层次结构（第 24.2 节） |
| `dumpsys color_display` | ColorDisplayService 状态（第 24.10 节） |
| `dumpsys device_state` | DeviceStateManagerService 物理姿态（第 24.5 节） |
| `cmd display set-brightness <0.0-1.0>` | 设置显示屏亮度 |
| `cmd display reset-brightness-configuration` | 重置自动亮度 |
| `wm size` / `wm density` | 显示屏逻辑尺寸和密度 |
| `settings put system accelerometer_rotation 0/1` | 锁定/解锁旋转（第 24.4 节） |

建议的探索：

1. **观察折叠/展开切换。** 在折叠设备（或折叠模拟器）上，在折叠前后分别运行 `dumpsys device_state` 和 `dumpsys display`，确认逻辑显示屏 0 的底层物理设备发生变化，而其显示 ID 保持不变（第 24.5.3 节）。在 DMS 转储中查找 `LOGICAL_DISPLAY_EVENT_SWAPPED` 转换。

2. **强制叠加显示屏。** 运行 `adb shell settings put global overlay_display_devices "1920x1080/320"`，通过 `OverlayDisplayAdapter`（第 24.9.8 节）观察 `dumpsys display` 中出现新的逻辑显示屏。此操作无需外部硬件。

3. **检查刷新率投票。** 滚动列表时，捕获 `dumpsys display` 并找到 `DisplayModeDirector` 投票摘要（第 24.1.9 节）；将解析后的 `DesiredDisplayModeSpecs` 与面板实际支持的模式进行比较。

4. **读取拓扑。** 在启用了连接显示屏标志的构建上，连接外部显示屏，检查每个用户系统目录下持久化的 `display_topology.xml`，然后更改排列方式并确认文件已更新（第 24.12.3 节）。

5. **追踪一帧。** 捕获 `perfetto` 跟踪，将 `FrameTimeline` 事件（第 24.3.11 节）与下面的端到端延迟分解关联起来。从触摸到光子的单帧遍历整个栈：

```mermaid
sequenceDiagram
    participant HW2 as Display Panel
    participant VP2 as VSyncPredictor
    participant VDT as VSyncDispatchTimerQueue
    participant ET2 as EventThread (app)
    participant CH2 as Choreographer
    participant VRI3 as ViewRootImpl
    participant APP2 as Application View
    participant BBQ4 as BLASTBufferQueue
    participant GPU2 as GPU (RenderThread)
    participant ET3 as EventThread (sf)
    participant SF9 as SurfaceFlinger
    participant CE5 as CompositionEngine
    participant HWC5 as HWComposer
    participant DRM2 as DRM/KMS

    HW2->>VP2: HW VSYNC timestamp
    VP2->>VP2: Update linear model
    VP2->>VDT: Predicted next VSYNC
    VDT->>ET2: Timer fires (app wakeup)
    ET2->>CH2: VSYNC event via BitTube
    CH2->>CH2: CALLBACK_INPUT (process touch)
    CH2->>CH2: CALLBACK_ANIMATION
    CH2->>VRI3: CALLBACK_TRAVERSAL
    VRI3->>APP2: onMeasure/onLayout/onDraw
    APP2->>VRI3: Canvas draw commands
    VRI3->>GPU2: Flush to RenderThread
    GPU2->>BBQ4: queueBuffer (with acquire fence)
    BBQ4->>SF9: Transaction.setBuffer(...)
    VDT->>ET3: Timer fires (sf wakeup)
    ET3->>SF9: VSYNC callback
    SF9->>SF9: Apply pending transactions
    SF9->>SF9: Build LayerSnapshots
    SF9->>CE5: present(refreshArgs)
    CE5->>HWC5: validate() + presentDisplay()
    HWC5->>DRM2: Atomic commit (page flip)
    DRM2->>HW2: Scanout new frame
    HW2->>HW2: Photons reach user's eye
```

在 120 Hz（周期 8.33ms）下的典型延迟分解：

| 阶段 | 持续时间 | 说明 |
|-------|----------|-------|
| VSYNC 到应用唤醒 | 0.5-1ms | 定时器调度开销 |
| 输入 + 动画 | 0.5-2ms | 取决于回调复杂度 |
| 测量/布局/绘制 | 1-4ms | 视图树复杂度 |
| GPU 渲染 | 1-3ms | 着色器复杂度、过度绘制 |
| SurfaceFlinger 合成 | 0.5-2ms | 取决于 GPU 还是 HWC |
| HWC 提交 | 0.2-0.5ms | DRM 原子提交 |
| **总计** | **3.7-12.5ms** | 必须在 8.33ms 内完成才能达到 120Hz |

当总计超过 VSYNC 周期时，该帧将错过最后期限并延迟一个周期显示（即“卡顿”帧），`FrameTimeline` 和 `dumpsys SurfaceFlinger --frametimeline` 会暴露这些信息供分析。
## 摘要

Android 显示系统是一个深度的垂直堆栈，始于硬件 VSYNC 中断，贯穿原生 C++ 合成、Java 框架服务以及应用层 API。定义该系统的关键架构决策如下：

1. **逻辑/物理分离**：`LogicalDisplay` 将系统可见的显示屏幕与底层硬件解耦，支持折叠屏显示切换、虚拟显示以及未来的多面板配置。
2. **DisplayArea 树**：`DisplayAreaPolicyBuilder` 创建了一个灵活的容器层级结构，强制 Z 轴排序的同时，允许功能（放大、单手模式、挖孔隐藏）针对特定窗口类型范围。
3. **VSYNC 驱动的流水线**：每一帧都始于 `VSyncPredictor` 预测的 VSYNC，流经 `VSyncDispatchTimerQueue` 到达 `EventThread`，通过 `Choreographer` 进入 Java 领域，最终在 `CompositionEngine::present()` 中完成。
4. **基于事务的缓冲区投递**：`BLASTBufferQueue` 将缓冲区提交与几何变化捆绑在原子性的 `SurfaceControl.Transaction` 操作中，消除了因缓冲区-几何不同步而产生的一类缺陷。
5. **前端/后端分离**：SurfaceFlinger 重构后的架构将图层状态管理（`LayerLifecycleManager`、`LayerSnapshotBuilder`）与合成（`CompositionEngine`、`HWComposer`）分离，实现了更好的测试、增量更新并减少了锁竞争。
6. **优先级排序的色彩变换**：`DisplayTransformManager` 按定义的优先级顺序组合多个 4x4 色彩矩阵（夜间显示、白平衡、饱和度、无障碍），为 SurfaceFlinger 产生单一的组合变换。
7. **状态驱动的折叠屏支持**：`DeviceStateManagerService` 为折叠屏姿态提供了清晰的状态机抽象，`LogicalDisplayMapper` 处理复杂的显示切换，使折叠/展开的过渡对应用而言显得无缝。
8. **连接显示成熟度（Android 17）**：持久化且应用可见的 `DisplayTopology`、内容模式管理（镜像与扩展）、基于帧率类别的自适应刷新率、外部显示上的 HDR、以及每层色彩 LUT 和图像配置文件，均构建于 SurfaceFlinger 中重新设计的原子多显示模式设置路径之上。

这些子系统在设备正常运行期间持续交互。单个帧会触及 VSYNC 预测器、Choreographer、ViewRootImpl、BLASTBufferQueue、SurfaceFlinger 前端、CompositionEngine、HWComposer 以及内核 DRM 驱动——该流水线在 60Hz 下需在 16 毫秒内完成，在 120Hz 下需在 8 毫秒内完成。

### 快速参考：关键源码路径

| 组件 | 路径 |
|-----------|------|
| DisplayManagerService | `frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java` |
| LogicalDisplay | `frameworks/base/services/core/java/com/android/server/display/LogicalDisplay.java` |
| LogicalDisplayMapper | `frameworks/base/services/core/java/com/android/server/display/LogicalDisplayMapper.java` |
| DisplayPowerController | `frameworks/base/services/core/java/com/android/server/display/DisplayPowerController.java` |
| ColorDisplayService | `frameworks/base/services/core/java/com/android/server/display/color/ColorDisplayService.java` |
| DisplayTransformManager | `frameworks/base/services/core/java/com/android/server/display/color/DisplayTransformManager.java` |
| VirtualDisplayAdapter | `frameworks/base/services/core/java/com/android/server/display/VirtualDisplayAdapter.java` |
| DeviceStateManagerService | `frameworks/base/services/core/java/com/android/server/devicestate/DeviceStateManagerService.java` |
| DisplayArea | `frameworks/base/services/core/java/com/android/server/wm/DisplayArea.java` |
| DisplayAreaPolicyBuilder | `frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java` |
| DisplayAreaPolicy | `frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicy.java` |
| DisplayRotation | `frameworks/base/services/core/java/com/android/server/wm/DisplayRotation.java` |
| SeamlessRotator | `frameworks/base/services/core/java/com/android/server/wm/SeamlessRotator.java` |
| AsyncRotationController | `frameworks/base/services/core/java/com/android/server/wm/AsyncRotationController.java` |
| DisplayCutout | `frameworks/base/core/java/android/view/DisplayCutout.java` |
| CutoutSpecification | `frameworks/base/core/java/android/view/CutoutSpecification.java` |
| Scheduler | `frameworks/native/services/surfaceflinger/Scheduler/Scheduler.h` |
| RefreshRateSelector | `frameworks/native/services/surfaceflinger/Scheduler/RefreshRateSelector.h` |
| VSyncPredictor | `frameworks/native/services/surfaceflinger/Scheduler/VSyncPredictor.h` |
| VSyncDispatchTimerQueue | `frameworks/native/services/surfaceflinger/Scheduler/VSyncDispatchTimerQueue.h` |
| EventThread | `frameworks/native/services/surfaceflinger/Scheduler/EventThread.h` |
| LayerLifecycleManager | `frameworks/native/services/surfaceflinger/FrontEnd/LayerLifecycleManager.h` |
| LayerSnapshotBuilder | `frameworks/native/services/surfaceflinger/FrontEnd/LayerSnapshotBuilder.h` |
| CompositionEngine | `frameworks/native/services/surfaceflinger/CompositionEngine/include/compositionengine/CompositionEngine.h` |
| BLASTBufferQueue | `frameworks/native/libs/gui/include/gui/BLASTBufferQueue.h` |
| DisplayTopologyCoordinator | `frameworks/base/services/core/java/com/android/server/display/DisplayTopologyCoordinator.java` |
| DisplayTopology (API) | `frameworks/base/core/java/android/hardware/display/DisplayTopology.java` |
| HdrConversionMode | `frameworks/base/core/java/android/hardware/display/HdrConversionMode.java` |
| DisplayLuts | `frameworks/native/libs/gui/include/gui/DisplayLuts.h` |
| BrightnessClamperController | `frameworks/base/services/core/java/com/android/server/display/brightness/clamper/BrightnessClamperController.java` |