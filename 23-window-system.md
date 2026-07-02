# 第23章：窗口系统（Window System）

Android 窗口系统是一个多层架构，从原生合成层（SurfaceFlinger）开始，经由 Java 框架服务（WindowManagerService），最终到达负责编排动画与功能 UI 的表示库（WM Shell）。本章将对窗口管理层——即介于请求屏幕空间的应用程序与将像素绘制到显示器的合成器之间的策略引擎——进行全面分析。

第13章（图形与渲染管线）介绍了缓冲区如何从应用经由硬件加速 UI（HWUI）流向 SurfaceFlinger。本章涵盖其之上的层次：窗口如何被创建、跟踪、组织成层级结构，如何通过过渡动画呈现，以及如何跨多显示器和窗口模式进行管理。一份配套的三部分详细报告（在第23.11节中引用）提供了100个小节的深度剖析；本章则提供高效阅读该报告所需的基础架构知识。
## 23.1 窗口管理架构

### 23.1.1 架构概览

窗口管理系统划分为四个清晰的层次，各层职责明确分离：

```mermaid
graph TB
    subgraph "Application Layer"
        APP["App Process<br/>(ViewRootImpl + WindowManager)"]
    end

    subgraph "System Server — WM Core"
        WMS["WindowManagerService<br/>Policy Engine"]
        ATMS["ActivityTaskManagerService<br/>Task Lifecycle"]
        RWC["RootWindowContainer<br/>Hierarchy Root"]
        TC["TransitionController<br/>Transition Orchestration"]
        WOC["WindowOrganizerController<br/>Organizer Dispatch"]
    end

    subgraph "System Server — WM Shell"
        STO["ShellTaskOrganizer<br/>Task Surface Control"]
        TR["Transitions<br/>Animation Player"]
        SC["ShellController<br/>Feature Registry"]
    end

    subgraph "Native Layer"
        SF["SurfaceFlinger<br/>Compositor"]
        IF["InputFlinger<br/>Input Dispatch"]
    end

    APP -->|"IWindowSession<br/>(Binder)"| WMS
    WMS <-->|"Internal API"| ATMS
    ATMS --> RWC
    WMS --> TC
    TC -->|"TransitionInfo"| TR
    WOC -->|"TaskOrganizer<br/>callbacks"| STO

    WMS -->|"SurfaceControl.Transaction"| SF
    STO -->|"SurfaceControl.Transaction"| SF
    TR -->|"SurfaceControl.Transaction"| SF

    WMS -->|"InputWindowHandle"| IF
    IF -->|"InputChannel"| APP

    style WMS fill:#e1f5fe
    style TR fill:#f3e5f5
    style SF fill:#fff3e0
```

关键在于，所有三个Java层（App、WM核心、WM Shell）都可以直接向 SurfaceFlinger 发出 `SurfaceControl.Transaction` 命令。这并不是一条严格管道，而是一种协作模型：WM核心制定策略，Shell定义呈现形态，两者都将 surface 操作推送到合成器。

### 23.1.2 WindowManagerService

`WindowManagerService` (WMS) 是窗口系统的中央策略引擎。位于：

```
frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
```

在 Android 17 的代码树中，该类超过 11,500 行，是整个 Android 框架中最大的类之一。WMS 继承自 `IWindowManager.Stub`，并实现了 `Watchdog.Monitor` 和 `WindowManagerPolicy.WindowManagerFuncs`：

```java
public class WindowManagerService extends IWindowManager.Stub
        implements Watchdog.Monitor, WindowManagerPolicy.WindowManagerFuncs {
```

WMS 负责以下内容：

1. **窗口生命周期管理** -- 通过 `IWindowSession` 添加、移除以及重新布局窗口
2. **焦点管理** -- 确定哪个窗口获得输入焦点，有五种更新模式（`UPDATE_FOCUS_NORMAL`、`UPDATE_FOCUS_WILL_ASSIGN_LAYERS`、`UPDATE_FOCUS_PLACING_SURFACES`、`UPDATE_FOCUS_WILL_PLACE_SURFACES`、`UPDATE_FOCUS_REMOVING_FOCUS`）
3. **策略执行** -- 窗口类型权限、安全内容标志、叠加层限制
4. **Surface 同步** -- 保护所有窗口状态的全局锁（`mGlobalLock`），与 `ActivityTaskManagerService` 共享
5. **显示配置** -- DPI 覆盖、强制缩放模式、显示设置
6. **动画协调** -- 窗口动画缩放、过渡超时

关键常量定义了操作边界：

```java
static final int WINDOW_FREEZE_TIMEOUT_DURATION = 2000;        // 2 seconds
static final int LAST_ANR_LIFETIME_DURATION_MSECS = 2 * 60 * 60 * 1000; // 2 hours
```

（每次动画的时长上限是 `TransitionAnimation.MAX_ANIMATION_DURATION`，在 `WindowState.applyAnimationLocked()` 中通过 `restrictDuration()` 导入并应用，而非 WMS 字段。）

WMS 持有对关键子系统控制器的引用：

- `mDisplayAreaPolicyProvider` -- 控制每个显示 `DisplayArea` 层次结构的构建方式
- `mWindowTracing` / `mTransitionTracer` -- 调试基础设施
- `mConstants` -- 通过 `WindowManagerConstants` 在运行时配置的参数

### 23.1.3 WindowContainer 层次结构

窗口系统将所有与窗口相关的对象建模为一棵 `WindowContainer` 节点树。每个节点都维护一个父引用、按 z 轴顺序排列的子节点列表，以及到 SurfaceFlinger 图层树中 `SurfaceControl` 的一一映射。

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java` （超过 3,800 行）

```java
class WindowContainer<E extends WindowContainer> extends ConfigurationContainer<E>
        implements Comparable<WindowContainer>, Animatable {

    private WindowContainer<WindowContainer> mParent = null;
    protected final ArrayList<E> mChildren = new ArrayList<E>();
    protected SurfaceControl mSurfaceControl;
    protected final SurfaceAnimator mSurfaceAnimator;
    final TransitionController mTransitionController;
}
```

`WindowContainer` 的关键属性：

- **子节点按 z 轴排序**：`mChildren` 列表保持 z 轴顺序，最顶部的子节点位于末尾（索引最高）。`POSITION_TOP` 和 `POSITION_BOTTOM` 常量（ `Integer.MAX_VALUE` 和 `Integer.MIN_VALUE`）用于明确指定顺序。

- **Surface 一一映射**：`mSurfaceControl` 在 SurfaceFlinger 图层树中对应此节点。任何层次结构变化（重新设置父级、重新排序）都会产生相应的 `SurfaceControl.Transaction`。

- **通过牵引线实现动画**：`mSurfaceAnimator` 管理一个单独的 `SurfaceControl`（“牵引线（leash）”），在动画期间插入到此节点与其父节点之间。所有子节点都会重新挂到牵引线上，以便动画可以变换整个子树。

- **同步状态机**：`mSyncState` 跟踪此容器是否参与了 BLAST 同步组（`SYNC_STATE_NONE`、`SYNC_STATE_WAITING_FOR_DRAW`、`SYNC_STATE_READY`）。

- **配置传播**：继承自 `ConfigurationContainer`，因此配置变更（旋转、密度、窗口模式）会沿树向下传递。

### 23.1.4 完整的类层次结构

下图展示了从 `WindowContainer` 到具体叶节点类型的完整继承层次：

```mermaid
classDiagram
    class ConfigurationContainer {
        +Configuration mRequestedOverrideConfiguration
        +Configuration mResolvedOverrideConfiguration
        +Configuration mFullConfiguration
        +onConfigurationChanged()
    }

    class WindowContainer {
        -WindowContainer mParent
        #ArrayList~E~ mChildren
        #SurfaceControl mSurfaceControl
        #SurfaceAnimator mSurfaceAnimator
        +TransitionController mTransitionController
        +BLASTSyncEngine.SyncGroup mSyncGroup
        +int mSyncState
        +addChild()
        +removeChild()
        +prepareSurfaces()
    }

    class DisplayArea {
        +int mFeatureId
        +addWindow()
        +findAreaForWindowType()
    }

    class RootDisplayArea {
        +DisplayAreaPolicy mPolicy
        +placeWindowTokens()
    }

    class DisplayContent {
        +int mDisplayId
        +InputMonitor mInputMonitor
        +InsetsStateController mInsetsStateController
        +ImeContainer mImeWindowsContainer
        +DisplayFrames mDisplayFrames
    }

    class RootWindowContainer {
        +ArrayList~DisplayContent~ mChildren
        +performSurfacePlacement()
        +updateFocusedWindowLocked()
    }

    class TaskDisplayArea {
        +ArrayList~Task~ mChildren
        +createRootTask()
    }

    class WindowToken {
        +IBinder token
        +int windowType
    }

    class ActivityRecord {
        +ActivityInfo info
        +State mState
        +Task task
    }

    class TaskFragment {
        +int mTaskFragmentOrganizerUid
    }

    class Task {
        +int mTaskId
        +int mUserId
        +Intent mIntent
    }

    class WindowState {
        +Session mSession
        +WindowManager.LayoutParams mAttrs
        +int mViewVisibility
        +WindowFrames mWindowFrames
    }

    ConfigurationContainer <|-- WindowContainer
    WindowContainer <|-- DisplayArea
    DisplayArea <|-- RootDisplayArea
    RootDisplayArea <|-- DisplayContent
    WindowContainer <|-- RootWindowContainer
    DisplayArea <|-- TaskDisplayArea
    WindowContainer <|-- WindowToken
    WindowToken <|-- ActivityRecord
    WindowContainer <|-- TaskFragment
    TaskFragment <|-- Task
    WindowContainer <|-- WindowState
```

一个典型显示从根到叶的层次结构为：

```
RootWindowContainer
  └── DisplayContent (display 0)
        └── DisplayArea.Root
              ├── DisplayArea (HideDisplayCutout)
              │     ├── DisplayArea (OneHanded)
              │     │     ├── DisplayArea (Magnification)
              │     │     │     ├── TaskDisplayArea (DefaultTaskDisplayArea)
              │     │     │     │     ├── Task (root task)
              │     │     │     │     │     ├── Task (leaf task)
              │     │     │     │     │     │     ├── ActivityRecord
              │     │     │     │     │     │     │     └── WindowState (main window)
              │     │     │     │     │     │     │           └── WindowState (sub-window)
              │     │     │     │     │     │     └── ActivityRecord
              │     │     │     │     │     └── Task (leaf task)
              │     │     │     │     └── Task (root task - PiP)
              │     │     │     └── WindowToken (TYPE_WALLPAPER)
              │     │     │           └── WindowState (wallpaper)
              │     │     └── WindowToken (TYPE_STATUS_BAR)
              │     │           └── WindowState (status bar)
              │     └── DisplayArea (AppZoomOut)
              ├── ImeContainer
              │     └── WindowToken (TYPE_INPUT_METHOD)
              │           └── WindowState (IME)
              ├── WindowToken (TYPE_NAVIGATION_BAR)
              │     └── WindowState (nav bar)
              └── WindowToken (TYPE_NOTIFICATION_SHADE)
                    └── WindowState (shade)
```

### 23.1.5 WindowState

`WindowState` 是单个窗口在服务端的表示。它继承自 `WindowContainer<WindowState>`，这意味着其子节点即为子窗口（如 TYPE_APPLICATION_PANEL、TYPE_APPLICATION_MEDIA 等）。

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/WindowState.java` （超过 6,400 行）

```java
class WindowState extends WindowContainer<WindowState>
        implements WindowManagerPolicy.WindowState,
                   InputTarget,
                   InsetsControlTarget {
```

WindowState 实现了三个关键接口：

- `WindowManagerPolicy.WindowState` -- 关于窗口属性的策略查询
- `InputTarget` -- 输入分发目标
- `InsetsControlTarget` -- 插入物动画控制

关键字段：

| 字段 | 类型 | 用途 |
|-------|------|---------|
| `mSession` | `Session` | 与客户端进程的 Binder 连接 |
| `mAttrs` | `WindowManager.LayoutParams` | 窗口类型、标志、软输入模式 |
| `mViewVisibility` | `int` | 客户端请求的可见性（VISIBLE/INVISIBLE/GONE） |
| `mWindowFrames` | `WindowFrames` | 计算得到的框架、显示框架、内容框架 |
| `mRequestedWidth/Height` | `int` | 客户端请求的尺寸 |
| `mGlobalScale` | `float` | 兼容性缩放因子 |
| `mInsetsSourceProviders` | `SparseArray` | 此窗口提供给其他窗口的插入物 |
| `mWinAnimator` | `WindowStateAnimator` | 旧版动画状态 |

### 23.1.6 DisplayContent

`DisplayContent` 表示窗口层次结构中的一个逻辑显示。它继承自 `RootDisplayArea`，后者又继承自 `DisplayArea.Dimmable`，再向上继承了 `DisplayArea`，最终继承 `WindowContainer`。

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java` （超过 7,700 行）

```java
class DisplayContent extends RootDisplayArea
        implements WindowManagerPolicy.DisplayContentInfo {

    final int mDisplayId;
    @Nullable String mCurrentUniqueDisplayId;
    private SurfaceControl mOverlayLayer;
    private SurfaceControl mInputOverlayLayer;
    private final ImeContainer mImeWindowsContainer;
    int mMinSizeOfResizeableTaskDp;
}
```

DisplayContent 维护了几个特殊的 surface 图层：

- `mOverlayLayer` -- 始终置顶的 surface（严格模式闪烁、放大镜叠加层）
- `mInputOverlayLayer` -- 与输入相关的叠加层 surface
- `mPointerEventDispatcherOverlayLayer` -- 接收显示上的所有指针输入
- `mA11yOverlayLayer` -- 辅助功能叠加层 surface

每个 DisplayContent 创建自己的 `InsetsStateController` 来管理系统栏插入物、自己的 `InputMonitor` 用于输入分发，以及自己的 `DisplayFrames` 用于布局计算。

### 23.1.7 RootWindowContainer

`RootWindowContainer` 是窗口层次结构的绝对根节点。它是 `WindowManagerService` 的直接子节点，并包含所有 `DisplayContent` 实例。

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java`

其主要职责包括：

- `performSurfacePlacement()` -- 主要布局流程，计算窗口位置并推送 surface 事务
- `updateFocusedWindowLocked()` -- 在所有显示中确定全局获得焦点的窗口
- 管理显示的添加/移除，如连接/断开显示时
- 将 Intent 和 Activity 路由到合适的显示

### 23.1.8 Surface 布局循环

窗口布局遵循一个由 `RootWindowContainer.performSurfacePlacement()` 驱动的循环模式：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    participant WS as WindowState
    participant SF as SurfaceFlinger

    WMS->>RWC: performSurfacePlacement()
    RWC->>DC: performLayout()
    DC->>WS: computeFrames()
    WS-->>DC: WindowFrames updated

    RWC->>DC: prepareSurfaces()
    DC->>WS: prepareSurfaces()
    Note over WS: Set position, size, visibility<br/>on pending transaction

    RWC->>SF: SurfaceControl.Transaction.apply()
    Note over SF: Atomic commit of all<br/>surface changes
```

`LAYOUT_REPEAT_THRESHOLD`（值为 4）限制了在单个布局周期内布局流程可以重新运行的次数，以防止因布局变更触发进一步布局变更而导致无限循环。

### 23.1.9 WMS 内部数据结构

WindowManagerService 维护了几个关键的集合，以实现快速的窗口查找和生命周期管理：

```java
// Active client sessions (one per connected process)
final ArraySet<Session> mSessions = new ArraySet<>();

// Fast lookup: IWindow binder token → WindowState
final HashMap<IBinder, WindowState> mWindowMap = new HashMap<>();

// Fast lookup: InputWindowHandle token → WindowState
final HashMap<IBinder, WindowState> mInputToWindowMap = new HashMap<>();

// Windows currently being resized (need client notification after transaction)
final ArrayList<WindowState> mResizingWindows = new ArrayList<>();

// Windows with frame changes pending
final ArrayList<WindowState> mFrameChangingWindows = new ArrayList<>();

// Windows whose surfaces should be destroyed
final ArrayList<WindowState> mDestroySurface = new ArrayList<>();

// Emergency: force-remove windows when out of memory
final ArrayList<WindowState> mForceRemoves = new ArrayList<>();

// Callbacks for "all windows drawn" events
final ArrayMap<WindowContainer<?>, Message> mWaitingForDrawnCallbacks = new ArrayMap<>();

// Windows that hide non-system overlay windows (FLAG_HIDE_NON_SYSTEM_OVERLAY_WINDOWS)
private ArrayList<WindowState> mHidingNonSystemOverlayWindows = new ArrayList<>();

// Key interception info for each input token
final Map<IBinder, KeyInterceptionInfo> mKeyInterceptionInfoForToken =
        Collections.synchronizedMap(new ArrayMap<>());

// IME display policy cache (accessed without lock)
volatile Map<Integer, Integer> mDisplayImePolicyCache =
        Collections.unmodifiableMap(new ArrayMap<>());
```

`mGlobalLock`（`WindowManagerGlobalLock`）是 WMS 与 `ActivityTaskManagerService` 之间共享的核心同步原语。所有窗口层次结构的修改都必须持有此锁。

### 23.1.10 窗口会话

每个创建窗口的应用程序进程都通过 `IWindowSession` 与 WMS 建立一个 `Session`。该会话是一个针对每个进程的 Binder 连接，提供的 API 用于：

- 添加窗口（`addToDisplayAsUser`）
- 移除窗口（`remove`）
- 重新布局（大小/位置变更）（`relayout`）
- 完成绘制（`finishDrawing`）
- 更新窗口位置
- 设置输入事件递送

```mermaid
sequenceDiagram
    participant App as Application Process
    participant VRI as ViewRootImpl
    participant WMS as WindowManagerService
    participant Sess as Session

    App->>VRI: WindowManager.addView()
    VRI->>WMS: openSession()
    WMS->>Sess: new Session(callerPid, callerUid)
    WMS-->>VRI: IWindowSession

    VRI->>Sess: addToDisplayAsUser(window, attrs, displayId)
    Sess->>WMS: addWindow(session, window, attrs)
    Note over WMS: Create WindowState<br/>Add to hierarchy<br/>Create SurfaceControl

    VRI->>Sess: relayout(window, attrs, requestedWidth, requestedHeight)
    Sess->>WMS: relayoutWindow(session, window, attrs, ...)
    Note over WMS: Compute new frames<br/>Create/resize Surface

    VRI->>Sess: finishDrawing(window,
    Sess->>WMS: finishDrawingWindow(session, window)
    Note over WMS: Mark window as drawn<br/>May trigger transition readiness
```

### 23.1.11 全局锁与线程安全

`WindowManagerGlobalLock`（`mGlobalLock`）是系统服务器中争用最激烈的锁之一。它保护以下内容：

- 所有 `WindowContainer` 层次结构操作
- 窗口状态变更（可见性、焦点、配置）
- Surface 事务准备
- 显示配置变更

该锁在 WMS 和 ATMS 之间共享，以避免操作跨越两个服务时出现死锁。在动画系统中，使用单独的 `SurfaceAnimationThread` 发布动画回调，以避免在帧回调期间持有 `mGlobalLock`。

WMS 还使用了多种专门机制来减少锁争用：

1. **易变缓存**：`mDisplayImePolicyCache` 是一个 `volatile` 的 `Map`，可以在没有锁的情况下读取
2. **Handler 投递**：需要锁但不是紧急的操作会被投递到 `WindowManagerService.H` handler 中
3. **只读快照**：`InsetsState`、`TransitionInfo` 和 `TaskInfo` 是快照对象，可以在不持有锁的情况下发送到其他线程/进程

### 23.1.12 BLASTSyncEngine

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/BLASTSyncEngine.java`

`BLASTSyncEngine` 是一种同步机制，用于确保所有参与过渡的窗口在过渡动画开始之前，都已经重新绘制了其内容。其名称源自“Buffer Layered Ahead of SurfaceFlinger Transaction (BLAST)”，这是一种缓冲区传送机制，取代了传统的 `BufferQueue` 消费侧模型。

如同源码中所述，同步引擎按以下五个步骤运行：

1. **开启同步集合**：`startSyncSet(TransactionReadyListener)` -- 返回一个 ID
2. **添加参与者**：`addToSyncSet(id, WindowContainer)` -- 注册容器
3. **应用变更**：配置变更、重新设置父级、可见性变更
4. **标记就绪**：`setReady(id)` -- 表示所有变更已完成
5. **等待绘制**：每个参与者进行重绘；当所有参与者都完成时，`transactionReady` 触发

同步方法：
```java
METHOD_UNDEFINED = -1; // No method specified
METHOD_NONE = 0;       // Apps draw internally, just report completion
METHOD_BLAST = 1;      // Apps send buffers to be applied in sync
```

并行同步系统可防止依赖循环：如果同步 B 依赖于同步 A，且添加到 A 的某个容器已经被 B 监视，那么该容器会从 B 移动到 A，从而避免产生循环。

### 23.1.13 DisplayContent 内部细节

`DisplayContent`（在 Android 17 的代码树中超过 7,700 行）为其显示维护了大量状态。除了已讨论的内容之外，关键的内部结构还包括：

```java
// Display metrics and configuration
int mInitialDisplayWidth, mInitialDisplayHeight;
int mInitialDisplayDensity;
float mInitialPhysicalXDpi, mInitialPhysicalYDpi;
DisplayCutout mInitialDisplayCutout;
RoundedCorners mInitialRoundedCorners;
DisplayShape mInitialDisplayShape;

// Overridable metrics (via adb shell wm size/density)
int mBaseDisplayWidth, mBaseDisplayHeight;
int mBaseDisplayDensity;
boolean mIsSizeForced, mIsDensityForced;

// Display policy and rotation
final DisplayPolicy mDisplayPolicy;
final DisplayRotation mDisplayRotation;
DisplayFrames mDisplayFrames;

// Token registry (IBinder → WindowToken)
private final HashMap<IBinder, WindowToken> mTokenMap = new HashMap();

// Gesture exclusion zones
private final Region mSystemGestureExclusion = new Region();
private int mSystemGestureExclusionLimit;

// Keep-clear areas (for PiP avoidance, etc.)
Set<Rect> mRestrictedKeepClearAreas = new ArraySet<>();
Set<Rect> mUnrestrictedKeepClearAreas = new ArraySet<>();

// Layout state
private boolean mLayoutNeeded;
int pendingLayoutChanges;
boolean mWaitingForConfig;

// PiP task controller
final PinnedTaskController mPinnedTaskController;

// Display area policy (controls DisplayArea hierarchy)
final DisplayAreaPolicy mDisplayAreaPolicy;

// Content recording (screen capture/mirror)
@Nullable ContentRecorder mContentRecorder;
```

`mDisplayAreaPolicy` 至关重要：它由 `DisplayAreaPolicy.Provider` 创建（在 WMS 中配置），并决定如何为此显示构造 `DisplayArea` 层次结构。不同的设备类型可以提供不同的策略。

该显示通过 `mDisplayRotation` 追踪旋转，并为以下内容维护依赖旋转的缓存：

- 显示切口几何形状（`mDisplayCutoutCache`）
- 圆角几何形状（`mRoundedCornerCache`）
- 隐私指示器边界（`mPrivacyIndicatorBoundsCache`）
- 显示形状（`mDisplayShapeCache`）

这些缓存利用 `RotationCache` 来避免在每次旋转变更时都重新计算几何形状，只在旋转方向确实发生变化时才重新计算。

---
## 23.2 WM Shell 库

### 23.2.1 Shell 与 Core 的架构分离

窗口系统被拆分为两半：

| 方面 | WM Core（核心） | WM Shell（外壳） |
|------|---------------|-----------------|
| **位置** | `frameworks/base/services/core/.../server/wm/` | `frameworks/base/libs/WindowManager/Shell/` |
| **进程** | System server（主 WM 线程） | System server（SystemUI / Shell 线程） |
| **角色** | 策略引擎——决定*何事*发生 | 呈现引擎——决定*如何*呈现 |
| **API 接口** | system server 内部使用 | 通过 AIDL 导出给 SystemUI 和 Launcher |
| **窗口访问** | 直接操作 WindowState/Task | TaskOrganizer 回调、SurfaceControl |
| **动画** | 触发转场，管理同步 | 接收 TransitionInfo，对 Surface 进行动画 |

这种分离是为了让 OEM 和系统组件（SystemUI、Launcher）能够在不修改 Core WM 策略的情况下自定义窗口行为。WM Core 发出意图信号（“此任务正在进入画中画”），而 Shell 决定呈现方式（“使用此动画曲线移至此角落”）。

### 23.2.2 Shell 目录结构

Shell 库按功能模块组织：

```
frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/
├── ShellTaskOrganizer.java          — Central task lifecycle listener
├── RootTaskDisplayAreaOrganizer.java — Display area management
├── RootDisplayAreaOrganizer.java     — Root display area control
├── WindowManagerShellWrapper.java    — WMS API wrapper
├── dagger/                           — Dependency injection modules
│   ├── WMShellModule.java           — Phone-specific providers
│   ├── WMShellBaseModule.java       — Shared providers
│   ├── WMShellConcurrencyModule.java — Threading configuration
│   ├── TvWMShellModule.java         — TV-specific providers
│   ├── WMComponent.java            — Dagger component definition
│   └── WMSingleton.java            — Scope annotation
├── transition/                       — Transition animation system
│   ├── Transitions.java             — Master transition player
│   ├── DefaultTransitionHandler.java — Default animations
│   ├── MixedTransitionHandler.java  — Cross-feature transitions
│   └── RemoteTransitionHandler.java — Launcher remote transitions
├── splitscreen/                      — Split-screen feature
│   ├── StageCoordinator.java        — Split layout management
│   ├── SplitScreenController.java   — API surface
│   └── SplitScreenTransitions.java  — Split-specific animations
├── pip/                              — Picture-in-Picture
│   ├── PipTaskOrganizer.java        — PiP task management
│   ├── PipTransition.java           — PiP transition handler
│   └── PipAnimationController.java  — PiP animation logic
├── bubbles/                          — Bubble notifications
│   ├── BubbleController.java        — Bubble lifecycle
│   ├── BubbleStackView.java         — Bubble UI
│   └── BubbleTransitions.java       — Bubble animations
├── desktopmode/                      — Desktop windowing
│   ├── DesktopTasksController.kt    — Desktop task management
│   ├── DesktopTasksLimiter.kt       — Task count limits
│   └── WindowDragTransitionHandler.kt — Drag-to-move
├── freeform/                         — Freeform windowing
│   ├── FreeformTaskListener.java    — Freeform task events
│   └── FreeformTaskTransitionHandler.java — Freeform animations
├── back/                             — Predictive back gestures
│   ├── BackAnimationController.java — Back gesture handling
│   └── CrossTaskBackAnimation.java  — Cross-task animations
├── windowdecor/                      — Window decorations (caption bars)
├── onehanded/                        — One-handed mode
├── unfold/                           — Foldable unfold animation
├── recents/                          — Recent apps integration
├── fullscreen/                       — Fullscreen task listener
├── keyguard/                         — Keyguard transition handler
├── common/                           — Shared utilities
├── sysui/                            — SystemUI integration
├── animation/                        — Animation utilities
└── protolog/                         — ProtoLog configuration
```

### 23.2.3 ShellTaskOrganizer

`ShellTaskOrganizer` 是 Shell 从 WM Core 接收任务生命周期事件的核心枢纽。它继承 `TaskOrganizer` 并根据窗口模式将事件分发给已注册的监听器。

**源文件：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/ShellTaskOrganizer.java`

监听器类型系统将任务路由到对应的功能模块：

```java
// Listener types registered with ShellTaskOrganizer
TASK_LISTENER_TYPE_FULLSCREEN  → FullscreenTaskListener
TASK_LISTENER_TYPE_MULTI_WINDOW → StageCoordinator (split-screen)
TASK_LISTENER_TYPE_PIP         → PipTaskOrganizer
TASK_LISTENER_TYPE_FREEFORM    → FreeformTaskListener
TASK_LISTENER_TYPE_DESKTOP_MODE → DesktopTasksController
```

当 WM Core 改变任务的窗口模式时，`ShellTaskOrganizer` 会自动将该任务重新路由给相应的监听器。正是通过这一机制，进入画中画模式时，任务管理就会从全屏监听器转移到 `PipTaskOrganizer`。

### 23.2.4 依赖注入架构

Shell 使用 Dagger 2 进行依赖注入，并组织为分层的模块架构：

```mermaid
graph TB
    subgraph "DI Module Hierarchy"
        BASE["WMShellBaseModule<br/>(shared across all device types)"]
        CONC["WMShellConcurrencyModule<br/>(threading configuration)"]
        PHONE["WMShellModule<br/>(phone-specific providers)"]
        TV["TvWMShellModule<br/>(TV-specific providers)"]
        COMP["WMComponent<br/>(Dagger component)"]
    end

    BASE --> COMP
    CONC --> COMP
    PHONE --> COMP
    TV -.-> COMP

    subgraph "Key Bindings"
        B1["ShellTaskOrganizer"]
        B2["Transitions"]
        B3["SplitScreenController"]
        B4["PipController"]
        B5["BubbleController"]
        B6["DesktopTasksController"]
        B7["BackAnimationController"]
    end

    COMP --> B1
    COMP --> B2
    COMP --> B3
    PHONE --> B4
    PHONE --> B5
    PHONE --> B6
    PHONE --> B7

    style BASE fill:#e8f5e9
    style PHONE fill:#e1f5fe
    style TV fill:#fff3e0
```

**源文件：**

- `WMShellBaseModule.java` —— 提供所有变体共享的组件（ShellTaskOrganizer、Transitions、DisplayController、SyncTransactionQueue）
- `WMShellModule.java` —— 手机/平板特定的组件（手机画中画实现、气泡通知、桌面模式、分屏）
- `TvWMShellModule.java` —— 电视特定的组件（电视画中画实现，无气泡通知）
- `WMShellConcurrencyModule.java` —— 多线程基础设施

`@WMSingleton` 作用域注解确保 `ShellTaskOrganizer` 和 `Transitions` 等组件在 Shell 组件中是单例：

```java
@WMSingleton
@Component(modules = {
    WMShellBaseModule.class,
    WMShellConcurrencyModule.class,
    WMShellModule.class,          // or TvWMShellModule for TV
    ShellBackAnimationModule.class,
    PipModule.class,
    PinnedLayerModule.class,
})
public interface WMComponent { ... }
```

通过替换设备特定模块即可实现不同变体的定制。例如，电视用 `TvWMShellModule` 替换 `WMShellModule`，从而提供电视专用的画中画实现，并完全省略气泡通知。

### 23.2.5 Shell 通信模型

Shell 通过多种通道与外部组件通信：

```mermaid
graph TB
    subgraph "System Server Process"
        subgraph "WM Core"
            WMS_["WindowManagerService"]
            TC_["TransitionController"]
            WOC_["WindowOrganizerController"]
        end

        subgraph "WM Shell"
            STO_["ShellTaskOrganizer"]
            TR_["Transitions"]
            SI_["ShellInterface"]
        end
    end

    subgraph "SystemUI Process"
        WMSh_["WMShell<br/>(Dagger in-process)"]
    end

    subgraph "Launcher Process"
        QS_["Quickstep<br/>(AIDL binder)"]
    end

    WOC_ -->|"TaskOrganizer callbacks<br/>(in-process)"| STO_
    TC_ -->|"ITransitionPlayer<br/>(in-process)"| TR_

    SI_ -->|"Dagger injection<br/>(in-process same classloader)"| WMSh_
    SI_ -->|"AIDL Binder IPC<br/>(cross-process)"| QS_

    style WMS_ fill:#e1f5fe
    style TR_ fill:#f3e5f5
```

**进程内通信（Shell 到 WM Core）**：

- Shell 直接调用 WM Core 的 API（例如 `TaskOrganizer.applyTransaction()`），因为它们共享 system server 进程。
- WM Core 通过组织器回调调用 Shell（`TaskOrganizer.onTaskAppeared()`、`ITransitionPlayer.onTransitionReady()`）。
- 这些调用通过 Handler 提交来跨越线程边界（从 WM 线程到 Shell 线程）。

**进程内通信（Shell 到 SystemUI）**：

- SystemUI 在其进程中将 Shell 作为 Dagger 组件加载。
- Shell 通过 Dagger 注入提供接口（例如 `Pip`、`SplitScreen`、`Bubbles`）。
- 通信是通过带有线程注解（`@ExternalThread`、`@ShellMainThread`）的直接 Java 方法调用进行的。

**跨进程通信（Shell 到 Launcher）**：

- Launcher 通过 AIDL binder 接口（`IShellTransitions`、`ISplitScreen`、`IBackAnimation` 等）通信。
- Shell 通过 `ExternalInterfaceBinder` 模式提供 binder 实现。
- 调用从 binder 线程被分发到 Shell 主线程。

### 23.2.6 多线程模型

Shell 使用多线程架构，并带有明确的线程注解和基于执行器的分发机制：

**源文件：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/WMShellConcurrencyModule.java`

```mermaid
graph LR
    subgraph "Thread Pool"
        SYSUI["SysUI Main Thread<br/>(@ExternalMainThread)<br/>Looper.getMainLooper()"]
        SHELL["Shell Main Thread<br/>(@ShellMainThread)<br/>'wmshell.main'<br/>THREAD_PRIORITY_DISPLAY"]
        ANIM["Shell Animation Thread<br/>(@ShellAnimationThread)<br/>'wmshell.anim'<br/>THREAD_PRIORITY_DISPLAY"]
        BG["Shell Background Thread<br/>(@ShellBackgroundThread)<br/>'wmshell.background'<br/>THREAD_PRIORITY_BACKGROUND"]
        SPLASH["Shell Splash Thread<br/>(@ShellSplashscreenThread)<br/>'wmshell.splashscreen'"]
        DESKTOP["Shell Desktop Thread<br/>(@ShellDesktopThread)<br/>'wmshell.desktop'<br/>THREAD_PRIORITY_FOREGROUND"]
    end

    SYSUI -->|"ExternalThread<br/>annotations"| SHELL
    SHELL -->|"Animation<br/>dispatch"| ANIM
    SHELL -->|"I/O, persistence"| BG
```

`@ShellMainThread` 是 Shell 组件的主要执行线程。它以 `THREAD_PRIORITY_DISPLAY` 优先级运行，与 SurfaceFlinger 和 RenderThread 相同，确保窗口管理操作不会被低优先级工作抢占。

多线程模型遵循严格的约定：

- Shell 组件在 `@ShellMainThread` 上执行
- SystemUI 通过将任务投递到 Shell 线程的 `@ExternalMainThread` 执行器来调用 Shell
- Launcher 通过 AIDL binder 调用 Shell，这些调用也会被分发到 Shell 线程
- 需要帧级精度的动画使用 `@ShellAnimationThread`
- 重量级操作（快照捕获、持久化）使用 `@ShellBackgroundThread`

`enableShellMainThread()` 配置检查决定是创建专用的 Shell 线程，还是让 Shell 复用 SysUI 的主线程：

```java
public static boolean enableShellMainThread(Context context) {
    return context.getResources().getBoolean(R.bool.config_enableShellMainThread);
}
```

消息队列的监控阈值设为交付和分发均为 30ms，以便在调试构建中检测线程争用：

```java
private static final int MSGQ_SLOW_DELIVERY_THRESHOLD_MS = 30;
private static final int MSGQ_SLOW_DISPATCH_THRESHOLD_MS = 30;
```

---
## 23.3 转场系统

### 23.3.1 概述：从旧版 AppTransition 到 Shell 转场

转场系统（Transition System）管理窗口变化（打开、关闭、调整大小、旋转）的动画方式。Android 已从旧版 `AppTransition`（应用转场）系统（其中窗口管理器核心（WM Core）既决定转场又执行动画）演进到“Shell 转场（Shell Transitions）”架构——WM Core 收集参与窗口，而 Shell 驱动动画。

Shell 转场系统（`ENABLE_SHELL_TRANSITIONS = true`）现在是主要路径。其关键优势在于 Shell 可以编排复杂的多窗口动画（例如同时进入分屏模式并含有两个任务），这是旧版系统无法处理的。

### 23.3.2 TransitionController（WM Core 侧）

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/TransitionController.java`（超过2200行）

`TransitionController`（转场控制器）在 WM Core 侧管理转场的收集与同步阶段。其 Javadoc 提供了关键的架构见解：

> *“当前，一次只能有一个转场作为主要的‘收集器’。然而，收集实际上可以拆分为两个阶段：（1）实际做出 WM 更改并记录参与容器。（2）等待参与容器准备就绪（例如重新绘制内容）。由于阶段（2）占用大部分时间且不改变 WM，我们实际上可以在阶段（1）进行收集的同时，让多个转场并行处于阶段（2）。我们将这种安排称为‘并行收集’。”*

关键设计点：

- **并行收集**：多个转场可以同时等待就绪，但同时只能有一个转场在主动收集参与者。
- **轨道分配**：当一个转场进入“播放”状态时，会检查它与所有其他正在播放的转场是否重叠。如果不重叠，它将获得一个新的“轨道”以进行并行动画播放。如果它与多个轨道中的转场重叠，则会被标记为 SYNC，并等待所有在此之前开始的动画完成。
- **超时管理**：涉及应用启动的转场使用 `DEFAULT_TIMEOUT_MS`（5000 毫秒）；配置更改使用 `CHANGE_TIMEOUT_MS`（2000 毫秒）。

```java
class TransitionController {
    private static final int DEFAULT_TIMEOUT_MS = 5000;
    private static final int CHANGE_TIMEOUT_MS = 2000;

    static final int SYNC_METHOD =
            SystemProperties.getBoolean("persist.wm.debug.shell_transit_blast", false)
                    ? BLASTSyncEngine.METHOD_BLAST : BLASTSyncEngine.METHOD_NONE;
}
```

### 23.3.3 Transition（WM Core 侧）

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/Transition.java`（近5000行）

每个 `Transition`（转场对象）实例代表一次转场，经历创建、收集、就绪、播放和完成的全过程。转场类型定义在 `WindowManager` 中：

| 常量 | 值 | 描述 |
|----------|-------|-------------|
| `TRANSIT_OPEN` | 1 | 窗口/任务出现 |
| `TRANSIT_CLOSE` | 2 | 窗口/任务消失 |
| `TRANSIT_TO_FRONT` | 3 | 现有任务移至前台 |
| `TRANSIT_TO_BACK` | 4 | 任务移至后台 |
| `TRANSIT_CHANGE` | 6 | 配置变化（旋转、边界） |
| `TRANSIT_PIP` | 8 | 进入画中画（Picture-in-Picture） |
| `TRANSIT_SLEEP` | 9 | 显示屏进入休眠 |
| `TRANSIT_WAKE` | 10 | 显示屏唤醒 |

`Transition` 类跟踪：

- **参与者**：哪些 `WindowContainer` 节点在参与
- **变化**：每个参与者发生了什么变化（打开、关闭、更改等）
- **动画选项**：每个 Activity 的动画覆盖、跨配置文件动画
- **同步状态**：是否所有参与者都已重新绘制其内容

### 23.3.4 Transitions（Shell 侧 —— 动画播放器）

**源文件：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/Transitions.java`

Shell 侧的 `Transitions` 类是主动画编排器。它实现了 `ITransitionPlayer`，并从 Shell 视角管理转场的生命周期：

```
--start--> PENDING --onTransitionReady--> READY --play--> ACTIVE --finish--> |
                                                --merge--> MERGED --^
```

```mermaid
stateDiagram-v2
    [*] --> PENDING: startTransition / requestTransition
    PENDING --> READY: onTransitionReady with TransitionInfo
    READY --> ACTIVE: play with handler
    READY --> MERGED: merge into active
    ACTIVE --> [*]: finish
    MERGED --> [*]: parent finishes
```

Shell 定义了超越核心类型的自定义转场类型，用于功能特定的转场：

```java
// Shell-specific custom transition types (TRANSIT_FIRST_CUSTOM + N)
TRANSIT_EXIT_PIP              = TRANSIT_FIRST_CUSTOM + 1;
TRANSIT_EXIT_PIP_TO_SPLIT     = TRANSIT_FIRST_CUSTOM + 2;
TRANSIT_REMOVE_PIP            = TRANSIT_FIRST_CUSTOM + 3;
TRANSIT_SPLIT_SCREEN_PAIR_OPEN = TRANSIT_FIRST_CUSTOM + 4;
TRANSIT_SPLIT_SCREEN_OPEN_TO_SIDE = TRANSIT_FIRST_CUSTOM + 5;
TRANSIT_SPLIT_DISMISS_SNAP    = TRANSIT_FIRST_CUSTOM + 6;
TRANSIT_SPLIT_DISMISS         = TRANSIT_FIRST_CUSTOM + 7;
TRANSIT_MAXIMIZE              = TRANSIT_FIRST_CUSTOM + 8;
TRANSIT_RESTORE_FROM_MAXIMIZE = TRANSIT_FIRST_CUSTOM + 9;
TRANSIT_PIP_BOUNDS_CHANGE     = TRANSIT_FIRST_CUSTOM + 16;
TRANSIT_MINIMIZE              = TRANSIT_FIRST_CUSTOM + 20;
```

### 23.3.5 转场处理器链

Shell 使用处理器链将转场分发至相应的功能模块：

```mermaid
graph TB
    subgraph "Transition Handler Chain"
        TI["TransitionInfo from WM Core"]
        TI --> MH["MixedTransitionHandler<br/>(cross-feature transitions)"]
        MH -->|"not handled"| KH["KeyguardTransitionHandler<br/>(keyguard occlude/unocclude)"]
        KH -->|"not handled"| SH["SleepHandler<br/>(sleep/wake transitions)"]
        SH -->|"not handled"| PT["PipTransition<br/>(PiP enter/exit)"]
        PT -->|"not handled"| SCT["SplitScreenTransitions<br/>(split enter/exit)"]
        SCT -->|"not handled"| FTH["FreeformTaskTransitionHandler<br/>(freeform bounds changes)"]
        FTH -->|"not handled"| RTH["RemoteTransitionHandler<br/>(Launcher remote transitions)"]
        RTH -->|"not handled"| DTH["DefaultTransitionHandler<br/>(standard open/close/change)"]
    end

    style TI fill:#e1f5fe
    style DTH fill:#e8f5e9
```

链中的每个处理器都实现 `TransitionHandler` 接口，可以：

1. **声明处理**：通过从 `startAnimation()` 返回 `true` 来处理该转场，并承担责任在完成时调用 `finishTransition()`
2. **拒绝处理**：返回 `false`，将其传递给下一个处理器
3. **请求合并**：如果转场兼容，可以与当前正在播放的转场合并

`MixedTransitionHandler` 很特殊：它处理同时涉及多个功能的转场（例如，在进入分屏模式的同时，另一个窗口进入 PiP）。

### 23.3.6 转场生命周期：端到端流程

```mermaid
sequenceDiagram
    participant App as Application
    participant WMS as WM Core
    participant TC as TransitionController
    participant T as Transition
    participant BSE as BLASTSyncEngine
    participant TR as Shell Transitions
    participant Handler as TransitionHandler
    participant SF as SurfaceFlinger

    App->>WMS: startActivity()
    WMS->>TC: requestStartTransition(TRANSIT_OPEN)
    TC->>T: new Transition()
    TC->>TR: onTransitionStartRequested()
    Note over T: COLLECTING phase

    WMS->>T: collect(openingTask)
    WMS->>T: collect(closingTask)
    T->>BSE: startSyncSet()
    Note over T: Wait for participants to redraw

    App-->>BSE: finishDrawing()
    BSE-->>TC: onSyncFinished()
    Note over T: READY phase

    TC->>TR: onTransitionReady(TransitionInfo)
    TR->>Handler: startAnimation(TransitionInfo, startTransaction, finishTransaction)
    Note over Handler: ACTIVE phase

    Handler->>SF: startTransaction.apply()
    Note over Handler: Animate surfaces...
    Handler->>SF: finishTransaction.apply()
    Handler->>TR: finishTransition()
    TR->>TC: onTransitionFinished()
    Note over T: FINISHED
```

两个 `SurfaceControl.Transaction` —— `startTransaction` 和 `finishTransaction` —— 至关重要：

- **startTransaction**：在动画开始时应用；设置初始动画状态（可能显示/隐藏 Surface、设置初始位置）
- **finishTransaction**：在动画结束时应用；设置最终状态（最终位置、最终可见性）。这是动画结束后持续存在的“真实状态”。

### 23.3.7 TransitionInfo：数据契约

`TransitionInfo`（转场信息）是从 WM Core 传递给 Shell 的数据对象，描述了 Shell 为转场制作动画所需的一切信息：

```mermaid
classDiagram
    class TransitionInfo {
        +int type
        +int flags
        +List~Change~ changes
        +SurfaceControl.Transaction startTransaction
        +SurfaceControl.Transaction finishTransaction
    }

    class Change {
        +WindowContainerToken container
        +SurfaceControl leash
        +int mode
        +int flags
        +Rect startAbsBounds
        +Rect endAbsBounds
        +Rect endRelOffset
        +int startRotation
        +int endRotation
        +ActivityManager.RunningTaskInfo taskInfo
        +AnimationOptions animationOptions
    }

    TransitionInfo --> Change : contains 1..*
```

`TransitionInfo` 中的每个 `Change` 代表一个参与容器，包含：

- 其 `mode`（OPEN、CLOSE、TO_FRONT、TO_BACK、CHANGE）
- 其 `flags`（IS_WALLPAPER、IS_INPUT_METHOD、IS_DISPLAY、FILLS_TASK、TRANSLUCENT 等）
- 用于插值的起始和结束边界
- 用于旋转动画的起始和结束旋转度
- 一个可供 Shell 制作动画的 `leash`（牵引 SurfaceControl）

各个 Change 上的标志为 Shell 提供了足够的上下文来决定动画：

```java
FLAG_IS_WALLPAPER            // This change is a wallpaper
FLAG_IS_INPUT_METHOD         // This change is the IME
FLAG_IS_DISPLAY              // This change represents a display-level transition
FLAG_FILLS_TASK              // Activity fills its task bounds
FLAG_TRANSLUCENT             // Activity has translucent windows
FLAG_SHOW_WALLPAPER          // Activity shows wallpaper behind
FLAG_NO_ANIMATION            // Suppress animation for this change
FLAG_IS_BEHIND_STARTING_WINDOW // Hidden behind splash screen
FLAG_MOVED_TO_TOP            // Container moved to top of z-order
FLAG_IN_TASK_WITH_EMBEDDED_ACTIVITY // Container in embedded activity task
FLAG_DISPLAY_HAS_ALERT_WINDOWS // Display has visible alert windows
FLAG_TASK_LAUNCHING_BEHIND   // Task launching behind current
FLAG_IS_VOICE_INTERACTION    // Voice interaction window
FLAG_IS_OCCLUDED             // Occluded by keyguard
FLAG_CONFIG_AT_END           // Configuration applies at animation end
FLAG_WILL_IME_SHOWN          // IME will be shown after transition
```

### 23.3.8 转场合并

当同一轨道中有多个转场同时准备就绪时，系统会尝试**合并**它们。合并会将一个新的转场合并到一个正在播放的转场中，使动画能够平滑地吸纳额外变化而无需重新开始。

合并流程：

```mermaid
sequenceDiagram
    participant TC as TransitionController
    participant TR as Shell Transitions
    participant H1 as Active Handler
    participant T_Active as Active Transition
    participant T_New as New Transition

    TR->>H1: Can you merge T_New into T_Active?
    alt Merge accepted
        H1->>TR: mergeAnimation(T_New, into T_Active)
        Note over H1: Adjust animation to<br/>incorporate new changes
        T_New-->>TR: Moved to MERGED state
    else Merge rejected
        TR->>TR: Queue T_New in READY state
        Note over TR: T_New waits for<br/>T_Active to finish
    end
```

常见合并场景：

- 快速连续打开多个 Activity（第二个合并到第一个）
- 在应用转场动画期间发生配置更改
- 在应用转场期间 IME（输入法）显示/隐藏

### 23.3.9 并行轨道

轨道系统实现了真正的并行动画。当 WM Core 确定一个新转场与任何正在播放的转场都不重叠时，会将该转场分配到一个新的轨道：

```
Track 0: [Transition A: Task 1 open] → [Transition C: Task 1 close]
Track 1: [Transition B: Task 2 change] → [Transition D: Task 2 PiP]
```

同一轨道内的转场串行播放。不同轨道间的转场则同时播放。

如果某个转场与多个轨道重叠（例如，它涉及来自轨道 0 和轨道 1 的容器），则会被标记为 SYNC。SYNC 转场会阻塞，直到所有活跃轨道完成其当前动画，然后才独占播放。

### 23.3.10 DefaultTransitionHandler

`DefaultTransitionHandler` 是提供标准 Android 窗口动画的兜底处理器。它处理：

- **打开/关闭**：淡入/淡出，可伴有缩放
- **移至前台/后台**：现有窗口在 z 轴顺序上的移动
- **更改**：边界变化、旋转变化
- **壁纸转场**：与壁纸的视差和交叉淡变

**源文件：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/DefaultTransitionHandler.java`

`DefaultTransitionHandler` 通过 `ValueAnimator` 创建 `SurfaceControl.Transaction` 帧回调，以在起始到结束状态之间平滑插值 Surface 属性（位置、大小、透明度、圆角半径）。

### 23.3.11 RemoteTransitionHandler

`RemoteTransitionHandler` 允许外部组件（主要是 Launcher/Quickstep）注册 `RemoteTransition` 对象来处理特定的转场。这就是 Launcher 提供自定义最近任务动画、应用返回主屏幕动画以及应用启动动画的方式。

**源文件：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/RemoteTransitionHandler.java`

远程转场使用 `TransitionFilter` 来匹配特定的转场模式（例如“关闭应用以显示主屏幕”）。当找到匹配时，远程处理器会通过 AIDL 将 `TransitionInfo` 转发给远程组件。

---
## 23.4 多窗口架构（Multi-Window Architecture）

### 23.4.1 窗口模式（Windowing Modes）

Android 在 `WindowConfiguration` 中定义了五种窗口模式：

**源文件：** `frameworks/base/core/java/android/app/WindowConfiguration.java`

```java
public static final int WINDOWING_MODE_UNDEFINED   = 0;
public static final int WINDOWING_MODE_FULLSCREEN  = 1;
public static final int WINDOWING_MODE_PINNED      = 2;  // Picture-in-Picture
public static final int WINDOWING_MODE_FREEFORM    = 5;  // Freely resizable
public static final int WINDOWING_MODE_MULTI_WINDOW = 6; // Split-screen
```

窗口模式决定了任务的布局行为：

| 模式 | 边界（Bounds） | 用户可调整大小（User Resizable） | Z 序（Z-Order） | 用例（Use Case） |
|------|--------|----------------|---------|----------|
| 全屏（FULLSCREEN） | 填满显示屏 | 否 | 正常堆叠 | 默认手机模式 |
| 固定（PINNED） | 小的固定矩形 | 有限 | 始终置顶 | 视频画中画（PiP） |
| 自由模式（FREEFORM） | 用户定义的矩形 | 是（拖动边缘） | 正常堆叠 | 桌面模式 |
| 多窗口（MULTI_WINDOW） | 显示屏的一半/一部分 | 通过分隔条 | 并排 | 分屏 |

`tasksAreFloating()` 辅助方法用于识别哪些模式产生浮动窗口。它委托给 `isFloating()`，后者仅将自由模式和画中画视为浮动；分屏（多窗口）是平铺的，而非浮动：

```java
// WindowConfiguration.java
public boolean tasksAreFloating() {
    return isFloating(mWindowingMode);
}

public static boolean isFloating(@WindowingMode int windowingMode) {
    return windowingMode == WINDOWING_MODE_FREEFORM
            || windowingMode == WINDOWING_MODE_PINNED;
}
```

### 23.4.2 分屏架构（Split Screen Architecture）

分屏将显示屏划分为两个阶段（stage），每个阶段承载一个或多个任务。该架构跨越 WM Core 和 Shell。

**关键源文件：**

- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/StageCoordinator.java`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/SplitScreenController.java`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/StageTaskListener.java`

```mermaid
graph TB
    subgraph "Split Screen Architecture"
        SSC["SplitScreenController<br/>(API surface)"]
        SC["StageCoordinator<br/>(layout orchestration)"]
        SL["SplitLayout<br/>(divider + bounds)"]
        STL_A["StageTaskListener A<br/>(top/left stage)"]
        STL_B["StageTaskListener B<br/>(bottom/right stage)"]
        SST["SplitScreenTransitions<br/>(enter/exit animations)"]
    end

    SSC --> SC
    SC --> SL
    SC --> STL_A
    SC --> STL_B
    SC --> SST

    subgraph "WM Core Tasks"
        RT_A["Root Task A"]
        RT_B["Root Task B"]
        T_A["App Task A"]
        T_B["App Task B"]
    end

    STL_A -.-> RT_A
    STL_B -.-> RT_B
    RT_A --> T_A
    RT_B --> T_B

    style SC fill:#e1f5fe
    style SST fill:#f3e5f5
```

`StageCoordinator` 管理阶段之间的空间关系。分割位置被定义为常量：

```java
SPLIT_POSITION_TOP_OR_LEFT     // First stage
SPLIT_POSITION_BOTTOM_OR_RIGHT // Second stage
SPLIT_POSITION_UNDEFINED       // Not in split
```

吸附位置定义了分隔条比例：

```java
SNAP_TO_2_50_50  // Equal split
SNAP_TO_2_10_90  // First stage small
SNAP_TO_2_90_10  // First stage large
```

分屏还可以在“灵活”模式（`enableFlexibleSplit` 标志）下运行，此时可以有两个以上的任务参与，并且分隔条位置更加灵活。

退出原因被枚举，以跟踪分屏被关闭的原因：

```java
EXIT_REASON_APP_DOES_NOT_SUPPORT_MULTIWINDOW
EXIT_REASON_APP_FINISHED
EXIT_REASON_CHILD_TASK_ENTER_PIP
EXIT_REASON_CHILD_TASK_ENTER_BUBBLE
EXIT_REASON_DESKTOP_MODE
EXIT_REASON_DEVICE_FOLDED
EXIT_REASON_DRAG_DIVIDER
EXIT_REASON_FULLSCREEN_REQUEST
EXIT_REASON_FULLSCREEN_SHORTCUT
EXIT_REASON_RETURN_HOME
EXIT_REASON_ROOT_TASK_VANISHED
EXIT_REASON_SCREEN_LOCKED_SHOW_ON_TOP
EXIT_REASON_UNKNOWN
```

### 23.4.3 画中画（PiP）

画中画（PiP）允许一个任务缩小为一个小型浮动覆盖窗口，同时用户与其他应用进行交互。

**关键源文件：**

- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/PipTaskOrganizer.java`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/PipTransition.java`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/PipAnimationController.java`

`PipTaskOrganizer` 扩展了任务组织者模式，以直接管理画中画任务的 Surface：

```java
// Registered as TASK_LISTENER_TYPE_PIP with ShellTaskOrganizer
```

画中画动画方向定义了过渡阶段：

```java
TRANSITION_DIRECTION_TO_PIP                  // Entering PiP
TRANSITION_DIRECTION_LEAVE_PIP               // Expanding back to fullscreen
TRANSITION_DIRECTION_LEAVE_PIP_TO_SPLIT_SCREEN // Expanding into split
TRANSITION_DIRECTION_EXPAND_OR_UNEXPAND      // User expand/collapse gesture
TRANSITION_DIRECTION_REMOVE_STACK            // Dismissing PiP entirely
TRANSITION_DIRECTION_SNAP_AFTER_RESIZE       // Snapping to edge after resize
TRANSITION_DIRECTION_USER_RESIZE             // User pinch-to-resize
TRANSITION_DIRECTION_SAME                    // No direction change
TRANSITION_DIRECTION_NONE                    // No transition
```

画中画动画可以有两种类型：

- `ANIM_TYPE_BOUNDS` —— 边界变化动画（移动、调整大小）
- `ANIM_TYPE_ALPHA` —— Alpha 淡入淡出动画（进入、退出）

### 23.4.4 自由模式（Freeform Mode）

自由模式（`WINDOWING_MODE_FREEFORM`）支持桌面风格的可自由调整大小的窗口。该模式是 Android 桌面窗口体验的基础。

**关键源文件：**

- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/freeform/FreeformTaskListener.java`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/freeform/FreeformTaskTransitionHandler.java`

`FreeformTaskListener` 处理任务出现/消失事件，并管理自由模式窗口的窗口装饰（标题栏）。`FreeformTaskTransitionHandler` 为涉及自由模式任务的过渡设置动画，例如从全屏进入自由模式或调整大小。

### 23.4.5 桌面模式（Desktop Mode）

桌面模式是自由模式的演进，它添加了完整的桌面窗口体验，包括任务管理、窗口限制和多桌面支持。

**关键源文件：**

- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/DesktopTasksController.kt`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/DesktopTasksLimiter.kt`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/WindowDragTransitionHandler.kt`

桌面模式目录包含大量组件（50 多个文件），反映了完整桌面窗口体验的复杂性：

```
desktopmode/
├── DesktopTasksController.kt              — Central controller
├── DesktopTasksLimiter.kt                — Enforces max open task count
├── WindowDragTransitionHandler.kt         — Drag-to-move transitions
├── DragToDesktopTransitionHandler.kt      — Drag from dock to desktop
├── DesktopImeHandler.kt                  — IME integration for freeform
├── DesktopImmersiveController.kt         — Immersive mode in desktop
├── DesktopDisplayEventHandler.kt         — Display connect/disconnect
├── DesktopModeMoveToDisplayTransitionHandler.kt — Move a desk task to another display
├── DisplayDisconnectTransitionHandler.kt  — Migrate desks off a removed display
├── DesktopPipTransitionController.kt     — PiP within desktop mode
├── DesktopTaskPosition.kt                — Window position management
├── DesktopWallpaperActivity.kt           — Desktop wallpaper surface
├── DesktopModeVisualIndicator.java       — Drag visual indicator
├── multidesks/                            — Multi-desk support (DesksController, DesksOrganizer)
├── homescreenpeeking/                     — Home-screen peek hot corners
├── desktoptaskshandlers/                  — Desk task transition handlers
├── minimize/                              — Task minimization
├── education/                             — User onboarding
├── animation/                             — Desktop-specific animations
├── data/                                  — Desktop state persistence
├── common/                                — Shared utilities
└── desktopfirst/                          — Desktop-first experience
```

桌面模式引入了特定于窗口操作的过渡类型：

```java
TRANSIT_MAXIMIZE              // Freeform → maximized
TRANSIT_RESTORE_FROM_MAXIMIZE // Maximized → freeform
TRANSIT_MINIMIZE              // Task minimization
```

### 23.4.6 多窗口任务流（Multi-Window Task Flow）

下图展示了任务如何在窗口模式之间转换：

```mermaid
stateDiagram-v2
    [*] --> FULLSCREEN: Launch app

    FULLSCREEN --> PINNED: Enter PiP
    FULLSCREEN --> MULTI_WINDOW: Enter split screen
    FULLSCREEN --> FREEFORM: Enter desktop mode

    PINNED --> FULLSCREEN: Expand from PiP
    PINNED --> MULTI_WINDOW: PiP to split

    MULTI_WINDOW --> FULLSCREEN: Exit split - drag divider or dismiss
    MULTI_WINDOW --> PINNED: Split task enters PiP

    FREEFORM --> FULLSCREEN: Maximize / exit desktop
    FREEFORM --> PINNED: Freeform task enters PiP

    FULLSCREEN --> [*]: Task finished
    PINNED --> [*]: Dismiss PiP
    MULTI_WINDOW --> [*]: Task finished in split
    FREEFORM --> [*]: Task finished in desktop
```

模式之间的每次转换包括：

1. WM Core 更新任务的 `WindowConfiguration.windowingMode`
2. `TransitionController` 创建并收集过渡
3. 旧的 Shell 监听器释放任务，新的监听器获取任务（通过 `ShellTaskOrganizer`）
4. Shell 通过相应的 `TransitionHandler` 为过渡设置动画

### 23.4.7 WindowContainerTransaction

`WindowContainerTransaction`（WCT）是 Shell 用来对窗口层次结构进行更改的原子操作机制。Shell 不会单独调用 WM Core，而是将更改批量处理到一个 WCT 中：

```java
WindowContainerTransaction wct = new WindowContainerTransaction();
wct.setBounds(taskToken, newBounds);           // Change bounds
wct.setWindowingMode(taskToken, FREEFORM);     // Change windowing mode
wct.reorder(taskToken, true /* onTop */);      // Reorder in z-stack
wct.reparent(taskToken, newParentToken, true); // Move to different parent

// Apply atomically via the organizer
shellTaskOrganizer.applyTransaction(wct);
```

WCT 操作包括：

- `setBounds()` —— 更改任务边界
- `setWindowingMode()` —— 更改窗口模式
- `reorder()` —— 在 z 序中移动
- `reparent()` —— 移动到不同的父容器
- `setFocusable()` —— 设置焦点策略
- `setHidden()` —— 隐藏/显示容器
- `startTask()` —— 在此事务的上下文中启动待处理的 Intent
- `sendPendingIntent()` —— 通过待处理的 Intent 启动

WCT 可以与关联的过渡一起提交，也可以不关联过渡。当与过渡一起提交时，WCT 更改将作为过渡的一部分进行收集，并由 Shell 进行动画处理。

### 23.4.8 任务与 TaskFragment 层次结构（Task and TaskFragment Hierarchy）

在多窗口系统中，任务层次结构如下：

```
TaskDisplayArea
  └── Task (root task, often windowing-mode-specific)
        ├── Task (leaf task, holds activities)
        │     ├── TaskFragment (optional, for activity embedding)
        │     │     └── ActivityRecord
        │     │           └── WindowState
        │     └── ActivityRecord
        │           └── WindowState
        └── Task (another leaf task)
```

`Task` 类（超过 7500 行）扩展了 `TaskFragment`：

```java
class Task extends TaskFragment { ... }
```

并且 `TaskFragment` 继承自 `WindowContainer`：

```java
class TaskFragment extends WindowContainer<WindowContainer> { ... }
```

这种层次结构支持：

- **根任务**用于窗口模式分组（例如，一个分屏根任务包含两个叶任务）
- **叶任务**用于单个 Activity
- **TaskFragment**用于 Activity 嵌入（在单个任务中并排展示 Activity，由 Jetpack WindowManager 使用）

### 23.4.9 ActivityRecord 与窗口-Activity 关系（Activity Record and the Window-Activity Relationship）

`ActivityRecord` 继承自 `WindowToken`，后者继承自 `WindowContainer<WindowState>`：

```java
final class ActivityRecord extends WindowToken { ... }
class WindowToken extends WindowContainer<WindowState> { ... }
```

这意味着 `ActivityRecord` 直接包含 `WindowState` 子级。一个 Activity 可能有多个窗口：

- 主应用窗口（`TYPE_BASE_APPLICATION`）
- 启动/闪屏窗口（`TYPE_APPLICATION_STARTING`）
- 子窗口（面板、媒体 Surface）
- 对话框窗口

`ActivityRecord` 管理 Activity 的生命周期状态（INITIALIZING、STARTED、RESUMED、PAUSED、STOPPED、FINISHING、DESTROYED），这些状态会影响窗口可见性和过渡行为。

### 23.4.10 边界计算（Bounds Computation）

多窗口边界通过级联方式计算：

```mermaid
graph TB
    DC["DisplayContent bounds<br/>(full display)"]
    TDA["TaskDisplayArea bounds<br/>(display minus system bars)"]
    ROOT["Root Task bounds<br/>(may be split portion)"]
    LEAF["Leaf Task bounds<br/>(may have margins)"]
    AR["ActivityRecord bounds<br/>(letterboxed if needed)"]
    WS["WindowState frame<br/>(final layout)"]

    DC --> TDA
    TDA --> ROOT
    ROOT --> LEAF
    LEAF --> AR
    AR --> WS

    style DC fill:#e8f5e9
    style WS fill:#e1f5fe
```

每一层都可以约束或转换边界：

- **DisplayContent**：全屏尺寸减去刘海/挖孔（如适用）
- **TaskDisplayArea**：减去常驻系统 UI 后的显示区域
- **根任务**：在分屏模式下，这是任务显示区域的一半（或一部分）
- **叶任务**：可能有额外的约束（最小尺寸、宽高比）
- **ActivityRecord**：如果 Activity 不支持可用边界，可能会被信箱化（letterboxed）
- **WindowState**：由布局计算的最终帧，考虑内边距和兼容性缩放
## 23.5 多显示

### 23.5.1 DisplayContent 与显示模型

每个连接的显示设备（物理或虚拟）在窗口层级中由一个 `DisplayContent` 实例表示。位于层级顶部的 `RootWindowContainer` 为每个显示设备包含一个 `DisplayContent` 子节点。

```mermaid
graph TB
    RWC["RootWindowContainer"]
    DC0["DisplayContent<br/>mDisplayId=0<br/>(Internal)"]
    DC1["DisplayContent<br/>mDisplayId=1<br/>(External HDMI)"]
    DC2["DisplayContent<br/>mDisplayId=2<br/>(Virtual - Cast)"]

    RWC --> DC0
    RWC --> DC1
    RWC --> DC2

    subgraph "Display 0 Hierarchy"
        DA0["DisplayArea.Root"]
        TDA0["TaskDisplayArea"]
        IME0["ImeContainer"]
    end

    subgraph "Display 1 Hierarchy"
        DA1["DisplayArea.Root"]
        TDA1["TaskDisplayArea"]
        IME1["ImeContainer"]
    end

    DC0 --> DA0
    DA0 --> TDA0
    DA0 --> IME0

    DC1 --> DA1
    DA1 --> TDA1
    DA1 --> IME1
```

每个 `DisplayContent` 是自包含的，拥有自己的：

- `DisplayArea` 层级（由 `DisplayAreaPolicy` 配置）
- `InsetsStateController`（系统栏 insets 按显示设备独立管理）
- `InputMonitor`（输入窗口列表按显示设备独立管理）
- `DisplayFrames`（屏幕边界、切口、insets）
- 焦点跟踪（每个显示设备的聚焦窗口）
- IME 容器（输入法可本地显示或回退到默认显示设备）

### 23.5.2 显示设备标识

显示设备使用两种标识方案：

| 标识符 | 类型 | 稳定性 | 来源 |
|-----------|------|-----------|--------|
| `mDisplayId` | `int` | 在本次启动中稳定 | 由 `DisplayManagerService` 分配 |
| `mCurrentUniqueDisplayId` | `String` | 运行时可能变化 | 物理显示设备 EDID 或虚拟显示令牌 |

`mCurrentUniqueDisplayId` 在下层物理显示硬件发生变化时（如热插拔不同显示器）可能改变，而 `mDisplayId` 在 `DisplayContent` 的整个生命周期内保持稳定。

### 23.5.3 虚拟显示

虚拟显示设备通过 `DisplayManagerService` 创建，并以 `Surface` 作为后端，而非物理硬件。其用途包括：

- **屏幕投射/镜像** -- 内容渲染到虚拟显示设备，被捕获后通过网络发送
- **Presentation API** -- `android.app.Presentation` 将内容渲染到虚拟显示设备，供副屏使用
- **伴侣设备** -- 虚拟设备框架为远程设备创建虚拟显示设备
- **测试** -- 插桩测试为多显示测试创建虚拟显示设备

虚拟显示标志控制行为：

| 标志 | 效果 |
|------|--------|
| `FLAG_PRIVATE` | 内容仅对创建进程可见 |
| `FLAG_SHOULD_SHOW_SYSTEM_DECORATIONS` | 显示设备获得状态栏/导航栏 |
| `FLAG_CAN_SHOW_WITH_INSECURE_KEYGUARD` | 在键盘锁激活时可显示内容 |
| `FLAG_ALLOWS_CONTENT_MODE_SWITCH` | 显示内容模式可以切换 |

### 23.5.4 跨显示窗口移动

任务可以通过多种机制在不同显示设备间移动：

1. **WindowContainerTransaction**：Shell 发出 `WindowContainerTransaction`，将任务重新挂载到另一显示设备的 `TaskDisplayArea` 下
2. **Activity 启动目标**：通过 `ActivityOptions.setLaunchDisplayId()` 可将 Activity 启动到指定显示设备
3. **显示设备断开连接**：当显示设备被移除时，其任务必须迁移到仍存在的显示设备

跨显示移动流程：

```mermaid
sequenceDiagram
    participant Shell as WM Shell
    participant WOC as WindowOrganizerController
    participant TC as TransitionController
    participant Task as Task
    participant DC_Old as DisplayContent (old)
    participant DC_New as DisplayContent (new)
    participant SF as SurfaceFlinger

    Shell->>WOC: applyTransaction(reparent task to new display)
    WOC->>TC: createTransition(TRANSIT_CHANGE)
    TC->>Task: collect()

    WOC->>Task: reparent(newParent)
    Task->>DC_Old: removeChild(task)
    Task->>DC_New: addChild(task)

    Note over Task: Configuration updated<br/>(new display metrics,<br/>density, rotation)

    Task-->>TC: ready (redrawn)
    TC->>Shell: onTransitionReady(TransitionInfo)
    Shell->>SF: Animate surface movement
```

`DisplayContent` 类跟踪影响跨显示行为的几个关键设置：

- `mMinSizeOfResizeableTaskDp` -- 本显示设备上任务的最小尺寸
- IME 策略（`DISPLAY_IME_POLICY_LOCAL` 对比 `DISPLAY_IME_POLICY_FALLBACK_DISPLAY`） -- 输入法是出现在本显示设备上还是默认显示设备上
- 显示内容模式管理（通过 `ENABLE_DISPLAY_CONTENT_MODE_MANAGEMENT` 标志启用）

### 23.5.5 按显示设备聚焦

窗口系统在两个级别上维护焦点：

1. **按显示设备聚焦** -- 每个 `DisplayContent` 跟踪自己的聚焦窗口
2. **全局焦点** -- `RootWindowContainer` 决定哪个显示设备的聚焦窗口是“顶层”焦点（接收按键事件）

这种双层体系对于多显示场景至关重要，例如用户可能同时与不同显示设备交互（打字在一个显示设备上，观看视频在另一个上）。

### 23.5.6 显示组与拓扑

显示设备可以组织成组以实现协同行为。显示组影响以下方面：

- **壁纸共享**：同一组内的显示设备可以共享壁纸
- **配置继承**：组级别的配置覆盖
- **焦点行为**：焦点策略可能对组有感知

显示拓扑系统管理显示设备之间的空间关系：

```mermaid
graph LR
    subgraph "Display Topology"
        D0["Display 0<br/>(Internal)<br/>1080x2400"]
        D1["Display 1<br/>(External HDMI)<br/>1920x1080"]
        D2["Display 2<br/>(Virtual - Cast)<br/>1280x720"]
    end

    D0 -->|"Right edge"| D1
    D0 -.->|"No spatial relation"| D2

    style D0 fill:#e8f5e9
    style D1 fill:#e1f5fe
    style D2 fill:#fff3e0
```

空间关系支持：

- 光标在相邻显示边缘间的移动
- 显示设备间的拖放
- 窗口拖动以在显示设备间移动

### 23.5.7 按显示设备的 IME 策略

每个显示设备都有一个 IME（Input Method Editor，输入法编辑器）策略，决定软件键盘出现的位置：

```java
DISPLAY_IME_POLICY_LOCAL           // IME shows on this display
DISPLAY_IME_POLICY_FALLBACK_DISPLAY // IME shows on default display
```

该策略缓存在 WMS 的易失性映射表 `mDisplayImePolicyCache` 中，以实现无锁访问。虚拟显示设备和某些辅助显示设备使用 `FALLBACK_DISPLAY` 策略，因为它们可能缺乏合适的系统装饰或触摸输入来与 IME 交互。

每个 `DisplayContent` 内的 `ImeContainer` 管理 IME 窗口的 z 序。IME 需要特殊的 z 序逻辑，因为它必须出现在：

- 目标窗口（请求输入的窗口）之上
- 系统覆盖层和导航栏之下
- 相对于 `DisplayArea` 层级的正确位置

### 23.5.8 显示配置与覆盖

每个 `DisplayContent` 跟踪初始的和被覆盖的显示指标。这些可以通过以下方式修改：

- **adb shell**：`wm size`、`wm density`、`wm scaling` 命令
- **设置**：用户可访问的显示尺寸/密度设置
- **系统服务**：程序化显示配置更改

覆盖系统维护一个比率（`mForcedDisplayDensityRatio`），即强制密度与初始密度之间的比值。当显示分辨率发生变化（例如在支持可变分辨率的设备上），该比率用于按比例缩放密度，从而保留用户选择的显示尺寸。

```java
// DisplayContent fields for override tracking
int mBaseDisplayWidth = 0;     // May differ from mInitialDisplayWidth
int mBaseDisplayHeight = 0;    // May differ from mInitialDisplayHeight
int mBaseDisplayDensity = 0;   // May differ from mInitialDisplayDensity
boolean mIsSizeForced = false;
boolean mIsDensityForced = false;
float mForcedDisplayDensityRatio = 0.0f;
```

### 23.5.9 跨显示拖放

拖动手势不局限于起始的显示设备。当多个连接的显示设备构成单一拓扑（第 23.5.6 节）时，用户可以按下一个显示设备上的内容，将拖拽阴影拖过接缝，然后放到另一显示设备的窗口上。该机制完全位于 WindowManager 的 `DragState` 和 `DragDropController`（位于 `frameworks/base/services/core/java/com/android/server/wm/`）中；唯一的拖拽表面跟随指针从一个显示设备的表面层级进入另一个。

拖拽始于 `DragDropController.performDrag()`（`DragDropController.java:162`），它构建拖拽 `SurfaceControl`，将其挂载到原始显示设备的覆盖层下（`reparentToOverlay`，第 301 行），并在 `DragState` 上记录原始显示设备和当前显示设备：

```java
// DragState.java
DisplayContent mStartDragDisplayContent;    // line 139 -- where the drag began
DisplayContent mCurrentDisplayContent;      // line 144 -- where the pointer is now
```

拖拽自身的输入窗口以 `DISPLAY_TOPOLOGY_AWARE` 创建（`DragState.java:445`），正是这使得指针——因此也是拖拽——能够完全离开原始显示设备：输入分发遵循显示拓扑，而非限制在一个显示设备的边界内。

*拖拽表面如何跟随指针进入另一显示设备*

```mermaid
flowchart TD
    EV["MotionEvent during drag<br/>getDisplayId() = D2"] --> RX["DragInputEventReceiver<br/>(DragInputEventReceiver.java:66)"]
    RX --> HM["DragDropController.handleMotionEvent(displayId=D2)<br/>(DragDropController.java:513)"]
    HM --> UP["DragState.updateDragSurfaceLocked()<br/>(DragState.java:725)"]
    UP --> Q{"current display != D2?"}
    Q -->|"no, same display"| MOVE["move shadow within display<br/>setPosition"]
    Q -->|"yes, crossed to D2"| CHK{"DisplayContent for D2 exists?"}
    CHK -->|"no"| ENDD["endDragLocked()"]
    CHK -->|"yes"| X["mCurrentDisplayContent = D2"]
    X --> RE["reparent shadow to D2.getSurfaceControl()<br/>(DragState.java:762)"]
    RE --> SC["rescale by density ratio<br/>D2 / D1 mBaseDisplayDensity"]
    SC --> IN["inputWindowHandle.displayId = D2<br/>(DragState.java:770)"]
    IN --> DROP["DRAG_LOCATION / DROP routed to<br/>windows on D2"]
    MOVE --> DROP
    style RE fill:#2196F3,color:#fff
    style IN fill:#4CAF50,color:#fff
```

每个拖拽移动事件都携带指针当前所在的显示设备 ID。`DragInputEventReceiver` 读取 `motionEvent.getDisplayId()`（`DragInputEventReceiver.java:66`），并转发给 `DragDropController.handleMotionEvent(keepHandling, displayId, x, y)`（`DragDropController.java:513`），后者调用 `DragState.updateDragSurfaceLocked()`（`DragState.java:725`）。正是在这个方法中处理显示跨越：

- **检测跨越。** 它将传入的 `displayId` 与当前比较（`if (mCurrentDisplayContent.mDisplayId != displayId)`，第 736 行）；如果目标 `DisplayContent` 不再存在，拖拽结束；否则将 `mCurrentDisplayContent` 更新为新显示设备（第 745 行）。
- **重新挂载拖拽表面。** 阴影被移动到新显示设备的表面树中——`mTransaction.reparent(mSurfaceControl, mCurrentDisplayContent.getSurfaceControl())`（第 762 行）。这就是表面在显示设备之间的实际交接。
- **根据密度重新缩放。** 因为两个显示设备的密度可能不同，动画缩放和缩略图偏移量乘以新显示设备的 `mBaseDisplayDensity` 与旧显示设备密度的比值（第 756-761 行），这样阴影在跨越时保持相同的物理尺寸（从 160-dpi 面板到 420-dpi 面板的 1.0 缩放会变成约 2.6）。
- **重定向输入。** 拖拽输入窗口的 `displayId` 被更新并重新应用（`inputWindowHandle.displayId = displayId`，第 770 行），以便后续分发以及 `ACTION_DRAG_LOCATION` / `ACTION_DROP` 事件路由到新显示设备上的窗口。

窗口通过 `broadcastDragStartedLocked()` 获知拖拽，该方法遍历*每个*显示设备上的*每个*窗口（`mService.mRoot.forAllWindows(...)`），而不仅仅是原始显示设备的窗口。一个需要注意的问题是坐标：`ACTION_DRAG_STARTED` 携带窗口相对*像素*坐标，但跨显示设备没有全局像素空间，只有全局 dp。因此对于不在拖拽原始显示设备上的窗口，`sendDragStartedLocked()` 刻意发送一个哨兵位置（`new PointF(-newWin.getBounds().left - 1, -newWin.getBounds().top - 1)`，`DragState.java:569`），表示“拖拽离开本显示设备”，而不暗示实际距离；与此相对，按显示设备的 `ACTION_DRAG_LOCATION` 事件则携带有效的显示设备局部坐标。

以下两个细节补全了跨显示设备的图景：

- **返回动画。** 如果拖拽在未被消费的情况下释放，并且指针最终位于与开始时不同的显示设备上（`mCurrentDisplayContent.getDisplayId() != mStartDragDisplayContent.getDisplayId()`，`DragState.java:825`），则收缩回弹动画会缩放到 `DIFFERENT_DISPLAY_RETURN_ANIMATION_SCALE = 0.75f`（第 85 行），而不是执行无意义的跨显示平移动画。
- **拖拽中拓扑变化。** 如果在拖拽过程中添加、移除或重新排列显示设备，`DragDropController.handleDisplayTopologyChange()`（`DragDropController.java:493`）会直接取消拖拽，因为缓存的 `DisplayContent` 可能已过时。

没有做限制的是目标显示设备。`isValidDropTarget()` 强制执行通常的窗口级规则——`DRAG_FLAG_GLOBAL`（跨窗口）、`DRAG_FLAG_GLOBAL_SAME_APPLICATION`（仅限相同 UID）、URI 权限授予，以及跨个人资料拷贝限制——但这些都不检查目标窗口是否与源窗口在*同一显示设备*上，因此可以放置到任何符合条件的窗口，无论它位于哪个显示设备。跨显示拖拽是长期的窗口系统行为，而非 Android 17 新增；Android 17 未更改该模型。
## 23.6 Input System Integration

### 23.6.1 InputFlinger to WMS Pipeline

The input system and window system are tightly coupled: InputFlinger needs to know the window layout to route touch events to the correct window, and WMS needs to track focus for keyboard input routing.

```mermaid
graph LR
    subgraph "Kernel"
        EV["evdev<br/>(touch, keyboard)"]
    end

    subgraph "Native Services"
        IR["InputReader<br/>(read events)"]
        ID["InputDispatcher<br/>(route events)"]
    end

    subgraph "System Server"
        IMS["InputManagerService"]
        WMS["WindowManagerService"]
        IM["InputMonitor<br/>(per display)"]
    end

    subgraph "Application"
        IC["InputChannel"]
        VRI["ViewRootImpl"]
    end

    EV --> IR
    IR --> ID
    ID <-->|"window layout sync"| IM
    IM --> WMS
    IMS --> ID

    ID -->|"InputChannel<br/>(socket pair)"| IC
    IC --> VRI
```

### 23.6.2 InputMonitor

**Source file:** `frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`

`InputMonitor` is instantiated per-display (`DisplayContent` creates one) and is responsible for updating InputFlinger with the current window layout. When windows change, `InputMonitor` walks the window hierarchy and builds an ordered list of `InputWindowHandle` structures that tell InputFlinger:

- The bounds of each window
- Whether it is touchable (`FLAG_NOT_TOUCHABLE`)
- Whether it is touch-modal (`FLAG_NOT_TOUCH_MODAL`)
- Whether it should receive input at all (`INPUT_FEATURE_NO_INPUT_CHANNEL`)
- The input channel to dispatch events through
- Trusted overlay status (`PRIVATE_FLAG_TRUSTED_OVERLAY`)
- SPY flag for input monitoring (`INPUT_FEATURE_SPY`)

Special input consumers are registered for system-level input interception:

```java
INPUT_CONSUMER_PIP              // PiP gesture handling
INPUT_CONSUMER_RECENTS_ANIMATION // Recents swipe gesture
INPUT_CONSUMER_WALLPAPER        // Wallpaper touch forwarding
```

### 23.6.3 Window Targeting

When a touch event arrives, InputDispatcher resolves the target window through these steps:

1. **Find the display**: Map the event coordinates to a display via display topology
2. **Walk the window list**: Top-to-bottom through the display's window list
3. **Hit test**: Check if the event coordinates fall within a window's touchable region
4. **Check flags**: Skip windows with `FLAG_NOT_TOUCHABLE`; pass through windows without `FLAG_NOT_TOUCH_MODAL`
5. **Trusted overlay check**: Special handling for trusted overlays that should intercept but not consume input
6. **Deliver**: Send the event through the window's `InputChannel`

For keyboard/key events, the dispatch is simpler: events go to the focused window (determined by `DisplayContent.mCurrentFocus`).

### 23.6.4 Focus Management

Focus management is a multi-step process triggered by `WindowManagerService.updateFocusedWindowLocked()`:

```java
static final int UPDATE_FOCUS_NORMAL = 0;
static final int UPDATE_FOCUS_WILL_ASSIGN_LAYERS = 1;
static final int UPDATE_FOCUS_PLACING_SURFACES = 2;
static final int UPDATE_FOCUS_WILL_PLACE_SURFACES = 3;
static final int UPDATE_FOCUS_REMOVING_FOCUS = 4;
```

The five modes control when during the surface placement cycle focus is updated:

| Mode | When Used | Behavior |
|------|-----------|----------|
| `UPDATE_FOCUS_NORMAL` | General focus update | Triggers layout redo if focus changed |
| `UPDATE_FOCUS_WILL_ASSIGN_LAYERS` | Before layer assignment | Layers assigned after focus update |
| `UPDATE_FOCUS_PLACING_SURFACES` | During surface placement | Layout already in progress |
| `UPDATE_FOCUS_WILL_PLACE_SURFACES` | Layout will follow | Defers layout to upcoming pass |
| `UPDATE_FOCUS_REMOVING_FOCUS` | Focus window being removed | Cleans up outgoing focus |

Focus is determined by walking the window hierarchy top-to-bottom and finding the first window that:

- Is visible (or becoming visible)
- Is focusable (not `FLAG_NOT_FOCUSABLE`)
- Is not behind the keyguard (unless `FLAG_SHOW_WHEN_LOCKED`)
- Has the `mIsFocusable` property set (not explicitly unfocusable)

### 23.6.5 Input and Display Topology

For multi-display scenarios, the input system must handle display topology -- knowing which displays are adjacent and how to route events that cross display boundaries. `DisplayContent` maintains:

```java
private SurfaceControl mInputOverlayLayer;
private SurfaceControl mPointerEventDispatcherOverlayLayer;
```

The `INPUT_FEATURE_DISPLAY_TOPOLOGY_AWARE` flag on a window's layout params indicates that it should receive input events with display topology awareness, enabling seamless cursor movement across displays.

### 23.6.6 InputChannel: The Event Delivery Mechanism

`InputChannel` is a pair of Unix domain sockets that connects InputDispatcher (native) to the application's `ViewRootImpl` (Java). Each `WindowState` that can receive input gets an `InputChannel`:

```mermaid
graph LR
    subgraph "Native (InputDispatcher)"
        ID["InputDispatcher"]
        SC_S["Server socket"]
    end

    subgraph "Application Process"
        SC_C["Client socket"]
        IER["InputEventReceiver"]
        VRI["ViewRootImpl"]
    end

    ID --> SC_S
    SC_S <-->|"Unix socket pair"| SC_C
    SC_C --> IER
    IER --> VRI
```

The socket pair is created during `addWindow()` and the server-side socket is registered with `InputDispatcher` via the `InputWindowHandle`. The client-side socket is returned to the application through the `IWindowSession`.

Events flow as serialized `InputMessage` structures through the socket. The application reads them in its `InputEventReceiver` (attached to the Looper), processes them through the `ViewRootImpl` InputStage chain, and sends a finished signal back through the socket.

### 23.6.7 Window Input Flags

Window input behavior is controlled by several flags:

| Flag | Effect |
|------|--------|
| `FLAG_NOT_FOCUSABLE` | Window cannot receive keyboard focus |
| `FLAG_NOT_TOUCHABLE` | Touch events pass through this window |
| `FLAG_NOT_TOUCH_MODAL` | Touch events outside window bounds pass to windows behind |
| `FLAG_SLIPPERY` | Touch can slip to adjacent windows |
| `INPUT_FEATURE_NO_INPUT_CHANNEL` | Window has no input channel (invisible to input) |
| `INPUT_FEATURE_SPY` | Window receives copies of all input events (monitoring) |
| `INPUT_FEATURE_SENSITIVE_FOR_PRIVACY` | Window content is privacy-sensitive |
| `INPUT_FEATURE_DISPLAY_TOPOLOGY_AWARE` | Handles cross-display pointer movement |
| `PRIVATE_FLAG_TRUSTED_OVERLAY` | Overlay is trusted (system-signed) |

The `FLAG_NOT_TOUCH_MODAL` flag is particularly important for multi-window scenarios: without it, a window would consume all touch events within the display bounds, even those outside the window's visible area.

### 23.6.8 Input Consumers

WMS can register special "input consumers" that intercept input before it reaches normal windows:

```java
INPUT_CONSUMER_PIP              // Intercepts gestures for PiP manipulation
INPUT_CONSUMER_RECENTS_ANIMATION // Intercepts swipe-up for recents gesture
INPUT_CONSUMER_WALLPAPER        // Forwards touch to wallpaper for parallax
```

Input consumers are implemented as `InputConsumerImpl` objects that have their own `InputChannel` and `SurfaceControl`. They are inserted into the input window list at specific z-order positions to intercept events before they reach app windows.

### 23.6.9 Spy Windows

The `INPUT_FEATURE_SPY` flag allows a window to receive copies of input events without consuming them. This is used by:

- System gestures (edge swipe detection)
- Accessibility overlays
- Input monitoring for analytics

Spy windows do not affect event dispatch to normal windows -- they only observe.

### 23.6.10 Cursor and Touch Sprites (libinputservice)

Sections 23.6.1–23.6.9 trace input events from kernel evdev all the way
into `ViewRootImpl`'s `InputStage` chain. None of those subsystems draw
anything — they route events. The visible artefacts that follow the
pointer around (the mouse cursor arrow, the white circles that appear
under fingertips when "Show touches" is enabled in developer options,
the stylus tip indicator) are drawn by a separate library at
`frameworks/base/libs/input/`, packaged as `libinputservice`. This
subsection covers what that library does, where it lives in the
process tree, and how it interacts with InputFlinger and SurfaceFlinger.

#### Why a Separate Library

InputFlinger lives in its own native daemon and is performance-critical;
it must not pull in `libhwui`, `libgui`, or any other heavy graphics
dependency. But the pointer policy (which cursor to show, whether to
fade, how to animate touch spots) has to *render*. The split is
intentional:

- InputFlinger defines an abstract
  `PointerControllerInterface` (in
  `frameworks/native/services/inputflinger/include/`).
- A separate library, `libinputservice`, provides the concrete
  implementation. The header that wires the two together explicitly
  documents the dependency story:

```cpp
// Source: frameworks/native/services/inputflinger/include/
//   PointerChoreographerPolicyInterface.h
// "library, libinputservice, that has the additional dependencies. The PointerController
//  will be mocked when testing PointerChoreographer."
virtual std::shared_ptr<PointerControllerInterface> createPointerController(
        PointerControllerInterface::ControllerType type) = 0;
```

- The factory call is made by `PointerChoreographerPolicyInterface`, an
  interface that *system_server* implements via its JNI native side.
  `frameworks/base/services/core/jni/Android.bp` (line 142) links
  `libinputservice` into the JNI bundle, so the concrete
  `PointerController` is constructed inside the `system_server`
  process, not inside InputFlinger.

Net effect: the heavy graphics dependencies stay out of the InputFlinger
binary; InputFlinger holds an opaque `PointerControllerInterface*` and
calls `move(...)`, `setPosition(...)`, `setSpots(...)`,
`updatePointerIcon(...)` on it without knowing those calls eventually
schedule SurfaceFlinger transactions.

#### What's in the Library

The shared library is ~10 files in `frameworks/base/libs/input/`:

| File | Purpose |
|------|---------|
| `PointerController.{h,cpp}` | Concrete `PointerControllerInterface` implementation; per-display sprite owner |
| `PointerControllerContext.{h,cpp}` | Per-pointer-controller shared state (policy, looper, sprite controller, message handler) |
| `MouseCursorController.{h,cpp}` | Manages the single mouse-cursor sprite per display: position, icon style, fade animation |
| `TouchSpotController.{h,cpp}` | Manages up to 12 "spot" sprites per display (one per active finger) |
| `SpriteController.{h,cpp}` | Generic Sprite/SpriteController abstraction over `SurfaceComposerClient` |
| `SpriteIcon.{h,cpp}` | Bitmap + hotspot pair drawn into a sprite surface |

The library compiles as `cc_library_shared` with the
`inputflinger_defaults` build flags, so InputFlinger code shape stays
consistent across the two binaries. Its dependency list is the give-away:

```blueprint
// Source: frameworks/base/libs/input/Android.bp:34
shared_libs: [
    "libandroid_runtime",
    "libbinder",
    "libcutils",
    "libhwui",       // graphics
    "liblog",
    "libutils",
    "libgui",        // SurfaceComposerClient
    "libinput",
],
header_libs: [
    "libinputflinger_headers",
],
```

`libhwui` and `libgui` are the dependencies InputFlinger cannot afford
to take.

#### The Three Sprite Roles

`PointerController` has three concrete subclasses, each of which
*disables* the operations that do not apply to its role by fatal-asserting:

```cpp
// Source: frameworks/base/libs/input/PointerController.h:143
class MousePointerController : public PointerController {
    // disables setPresentation(), setSpots(), clearSpots()
    // — mouse pointers never use spot rendering
};

class TouchPointerController : public PointerController {
    // disables move(), setPosition(), getPosition(), fade(), unfade(), ...
    // — touch spots are coordinate-driven, not delta-driven; no fade
};

class StylusPointerController : public PointerController {
    // disables setPresentation(), setSpots(), clearSpots()
    // — stylus is a single tip indicator
};
```

The fatal-assert pattern (`LOG_ALWAYS_FATAL("Should not be called")`) is
deliberate: misuse from upstream code crashes
loudly in CI rather than silently rendering the wrong thing on the
screen. Each role has exactly one valid call path, and the type system
ensures InputFlinger can't accidentally ask a touch controller to
`move(...)` a cursor.

The shared base class holds:

- A `MouseCursorController` (single cursor per pointer controller)
- A per-display map `unordered_map<LogicalDisplayId, TouchSpotController>`
  (lazy-created spot controllers, one per display that has active
  touches)
- A `DisplayInfoListener` registered with `WindowInfosListener` to
  receive cross-display topology changes

#### Sprite Lifecycle

`SpriteController` is the heart of the rendering. Each `Sprite` is
backed by a `SurfaceControl` parented under a "system sprite overlay
layer" provided by SurfaceFlinger. The overlay layer sits at a
z-order chosen by SurfaceFlinger to be on top of every window — that
is what makes the cursor always visible, even over `TYPE_SYSTEM_ALERT`
windows.

```mermaid
sequenceDiagram
    participant IF as InputFlinger<br/>(PointerChoreographer)
    participant SS as system_server<br/>(JNI policy)
    participant PC as PointerController<br/>(libinputservice)
    participant SC as SpriteController
    participant SF as SurfaceFlinger

    IF->>SS: createPointerController(MOUSE)
    SS->>PC: PointerController::create(policy, looper, spriteController, MOUSE)
    PC->>PC: build MouseCursorController, register WindowInfosListener
    Note over PC: cursor sprite created lazily on first setIcon()
    IF->>PC: move(dx, dy) on each mouse event
    PC->>PC: clamp to displayViewport, apply Transform
    PC->>SC: setPosition(sprite, x, y) — under controller's lock
    SC->>SC: invalidateSpriteLocked(sprite) + post MSG_UPDATE_SPRITES
    SC->>SC: doUpdateSprites() on looper thread
    SC->>SF: SurfaceComposerClient transaction (setPosition, setLayer)
    SF-->>SC: next vsync renders sprite at new position
```

Two layered design choices stand out:

- **All public setters acquire the controller's lock, but the surface
  work is asynchronous.** `Sprite::setPosition(...)` updates a local
  `SpriteState` field, marks a `DIRTY_POSITION` bit, and posts a
  message to the controller's `Handler`. The actual
  `SurfaceComposerClient` transaction runs on a separate looper
  thread, so the input hot path is never blocked on SurfaceFlinger
  Binder round-trips.
- **`SpriteState` is copy-able.** The looper-thread update path
  *copies* the locked state out, releases the lock, and then runs the
  transaction. Resizing or redrawing a sprite surface cannot stall an
  input thread, even briefly. The comment in `SpriteController.h:170`
  spells this out: "the surfaces can be resized and redrawn without
  blocking the client by holding a lock on the sprites for a long
  time".

#### Touch Spot Specifics

`TouchSpotController` owns up to `MAX_SPOTS = 12` `Spot` records, each
tied to a finger pointer ID. When "Show touches" is on (Developer
Options → `SHOW_TOUCHES`), `PointerController::setSpots(...)` receives
the current `PointerCoords` array plus a `BitSet32` of active IDs:

```cpp
// Source: frameworks/base/libs/input/PointerController.h:64
void setSpots(const PointerCoords* spotCoords, const uint32_t* spotIdToIndex,
              BitSet32 spotIdBits, ui::LogicalDisplayId displayId) override;
```

The implementation:

1. Looks up the per-display `TouchSpotController` (creating one on
   first use).
2. For each bit in `spotIdBits`, either updates an existing `Spot` or
   adopts one from a recycled pool (the controller caches up to 12
   sprite SurfaceControls to avoid Binder round-trips when the same
   finger ID reappears).
3. Calls `Spot::updateSprite(...)` which sets icon / position / alpha
   on the underlying `Sprite`.
4. Spots not present in the new bitmask fade out and are recycled.

The `skipScreenshot` flag passed alongside spots adds
`ISurfaceComposerClient::eSkipScreenshot` to the sprite's
SurfaceControl flags, so screenshots and screen mirroring don't
capture the touch indicators (privacy + cleanliness for screencasts).

#### Display Topology Awareness

`PointerController` registers a `DisplayInfoListener` (subclass of
`WindowInfosListener`). When the window infos snapshot changes (a
display rotates, a virtual display appears, an external monitor's
viewport shifts), the listener fires `onDisplayInfosChangedLocked(...)`,
which:

- Updates the per-display `Transform` used to convert pointer
  coordinates from physical to logical display space.
- Rebuilds the spot-controller map to drop entries for displays that
  no longer exist.
- Updates `displaysToSkipScreenshot` so spot sprites stay
  screenshot-skipped on the right displays after topology changes.

The lock used by the listener is the same lock the controller uses
internally — the constructor comment in `PointerController.h:102`
explains the choice: the listener can outlive the controller (because
the `WindowInfosListener` registration takes a strong reference), so
sharing the listener's lock with the controller avoids needing a
separate lock with the same ordering rules.

#### Skip-Screenshot Per Display

`setSkipScreenshotFlagForDisplay(LogicalDisplayId)` /
`clearSkipScreenshotFlags()` let the system request that the *cursor*
also be excluded from screenshots / mirror feeds on specific displays.
This is used for screenrecord and projection scenarios where the
cursor would otherwise appear as a stale artefact in the captured
output. The flag flows through `MouseCursorController` down to
`Sprite::setSkipScreenshot(bool)` and then into the sprite's
`SurfaceControl` flags via the same async transaction path.

#### Summary: Why This Library Exists at This Boundary

The sprite layer is one of the cleanest examples in AOSP of *splitting
a subsystem along its dependency profile*:

- InputFlinger gets to remain a tight, dependency-light daemon focused
  on event delivery.
- The pointer/spot rendering policy gets to live in
  `system_server`, where it can talk to SurfaceFlinger, load icon
  bitmaps via the framework's resource system, and respect window
  topology changes.
- The seam between them (`PointerControllerInterface` +
  `PointerChoreographerPolicyInterface`) is small enough that
  InputFlinger unit tests mock it trivially, while still giving
  `system_server` complete control over what actually appears on
  screen.

For most callers, `libinputservice` is invisible — its surface is
"the cursor follows my mouse and the touch dots appear when developer
options are on". For framework developers tracing why the cursor
flickers, fades, or appears on the wrong display, `PointerController`
and its `MouseCursorController` / `TouchSpotController` collaborators
are where the answer lives.

---
## 23.7 表面与牵引层（Surface and Leash）

### 23.7.1 SurfaceControl 层级结构

窗口管理器（WM）层级中的每一个 `WindowContainer` 在 SurfaceFlinger（图形合成服务）中都有一个对应的 `SurfaceControl`（表面控制），由此形成一棵平行树：

```mermaid
graph TB
    subgraph "WM Hierarchy (Java)"
        RWC_J["RootWindowContainer"]
        DC_J["DisplayContent"]
        DA_J["DisplayArea"]
        TDA_J["TaskDisplayArea"]
        T_J["Task"]
        AR_J["ActivityRecord"]
        WS_J["WindowState"]
    end

    subgraph "Surface Hierarchy (SurfaceFlinger)"
        RWC_S["SurfaceControl<br/>(root)"]
        DC_S["SurfaceControl<br/>(display)"]
        DA_S["SurfaceControl<br/>(display area)"]
        TDA_S["SurfaceControl<br/>(task display area)"]
        T_S["SurfaceControl<br/>(task)"]
        AR_S["SurfaceControl<br/>(activity)"]
        WS_S["SurfaceControl<br/>(window buffer layer)"]
    end

    RWC_J -.->|"1:1"| RWC_S
    DC_J -.->|"1:1"| DC_S
    DA_J -.->|"1:1"| DA_S
    TDA_J -.->|"1:1"| TDA_S
    T_J -.->|"1:1"| T_S
    AR_J -.->|"1:1"| AR_S
    WS_J -.->|"1:1"| WS_S

    RWC_S --> DC_S
    DC_S --> DA_S
    DA_S --> TDA_S
    TDA_S --> T_S
    T_S --> AR_S
    AR_S --> WS_S
```

这种 1:1 映射是系统的基本不变量。每当向 `WindowContainer` 添加或移除子项时，都会通过 `SurfaceControl.Transaction` 向 SurfaceFlinger 发出对应的 `SurfaceControl` 重设父节点操作。

在表面放置阶段调用的 `prepareSurfaces()` 方法，允许每个 `WindowContainer` 在事务提交之前更新其 `SurfaceControl` 的属性（位置、大小、透明度、可见性、层级顺序）。

### 23.7.2 动画牵引层机制（Animation Leash Mechanism）

动画牵引层是实现窗口容器平滑动画的关键机制，由 `SurfaceAnimator`（表面动画器）类管理：

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimator.java`（约 640 行）

源文件 Javadoc 中提到：

> *“我们通过将一个对象的所有子表面重新挂载到一个新表面上来实现这一点，这个新表面称为‘牵引层（Leash）’。牵引层会被附加到原本子表面所挂载的表面层级位置，然后我们将牵引层交给处理动画的组件。动画结束时，我们的动画完成回调会被调用，此时我们会将子表面重新挂载回原始父节点。”*

```mermaid
graph TB
    subgraph "Before Animation"
        P1["Parent SurfaceControl"]
        C1["Container SurfaceControl"]
        CH1["Child Surface A"]
        CH2["Child Surface B"]
        P1 --> C1
        C1 --> CH1
        C1 --> CH2
    end

    subgraph "During Animation"
        P2["Parent SurfaceControl"]
        L2["LEASH SurfaceControl<br/>(animation target)"]
        C2["Container SurfaceControl"]
        CH3["Child Surface A"]
        CH4["Child Surface B"]
        P2 --> L2
        L2 --> C2
        C2 --> CH3
        C2 --> CH4
    end

    subgraph "After Animation"
        P3["Parent SurfaceControl"]
        C3["Container SurfaceControl"]
        CH5["Child Surface A"]
        CH6["Child Surface B"]
        P3 --> C3
        C3 --> CH5
        C3 --> CH6
    end

    style L2 fill:#fff3e0
```

牵引层创建流程：

```java
void startAnimation(Transaction t, AnimationAdapter anim, boolean hidden,
        @AnimationType int type, ...) {
    cancelAnimation(t, true /* restarting */, true /* forwardCancel */);
    mAnimation = anim;
    mAnimationType = type;
    SurfaceControl surface = mAnimatable.getSurfaceControl();
    if (mLeash == null) {
        mLeash = createAnimationLeash(mAnimatable, surface, t, type,
                mAnimatable.getSurfaceWidth(), mAnimatable.getSurfaceHeight(),
                0, 0, hidden, mService.mTransactionFactory);
        mAnimatable.onAnimationLeashCreated(t, mLeash);
    }
    mAnimatable.onLeashAnimationStarting(t, mLeash);
    mAnimation.startAnimation(mLeash, t, type, mInnerAnimationFinishedCallback);
}
```

### 23.7.3 动画类型

`SurfaceAnimator` 定义了若干动画类型，用于对牵引层机制的不同使用场景进行分类：

```java
ANIMATION_TYPE_NONE           = 0;       // No animation
ANIMATION_TYPE_APP_TRANSITION = 1;       // App open/close/change
ANIMATION_TYPE_SCREEN_ROTATION = 1 << 1; // Screen rotation
ANIMATION_TYPE_DIMMER         = 1 << 2;  // Background dimming
ANIMATION_TYPE_RECENTS        = 1 << 3;  // Recents gesture
ANIMATION_TYPE_WINDOW_ANIMATION = 1 << 4; // Per-window animation
ANIMATION_TYPE_INSETS_CONTROL = 1 << 5;  // Insets show/hide
ANIMATION_TYPE_TOKEN_TRANSFORM = 1 << 6; // Fixed rotation
ANIMATION_TYPE_STARTING_REVEAL = 1 << 7; // Starting window reveal
ANIMATION_TYPE_PREDICT_BACK   = 1 << 8;  // Predictive back gesture
ANIMATION_TYPE_ALL            = -1;      // Match any type
```

这些是位标志（bit flags），可以支持诸如“此容器或其子容器上是否有 X 类型的动画正在运行？”这类查询。

### 23.7.4 层分配与牵引层的交互

当存在牵引层时，层相关操作必须作用于牵引层而非底层表面，`SurfaceAnimator` 对此进行了透明处理：

```java
void setLayer(Transaction t, int layer) {
    t.setLayer(mLeash != null ? mLeash : mAnimatable.getSurfaceControl(), layer);
}

void setRelativeLayer(Transaction t, SurfaceControl relativeTo, int layer) {
    t.setRelativeLayer(mLeash != null ? mLeash : mAnimatable.getSurfaceControl(),
            relativeTo, layer);
}
```

### 23.7.5 动画转移

动画可以在不同的 `SurfaceAnimator` 实例之间进行转移，而不会出现视觉中断。当窗口在动画进行期间被更改父节点时会用到这一功能：

```java
void transferAnimation(SurfaceAnimator from) {
    // Steal the leash, animation, and callbacks from the source
    mLeash = from.mLeash;
    mAnimation = from.mAnimation;
    mAnimationType = from.mAnimationType;
    mSurfaceAnimationFinishedCallback = from.mSurfaceAnimationFinishedCallback;

    // Cancel source without forwarding to the animation adapter
    from.cancelAnimation(t, false, false /* forwardCancel */);

    // Reparent our surface to the stolen leash
    t.reparent(surface, mLeash);
    t.reparent(mLeash, parent);

    // Register in the transfer map for callback routing
    mService.mAnimationTransferMap.put(mAnimation, this);
}
```

`WindowManagerService` 中的 `mAnimationTransferMap` 确保当动画适配器触发完成回调时，该回调会被路由到正确的（新的）`SurfaceAnimator`，而不是原始的那个。

### 23.7.6 Animatable 接口

`SurfaceAnimator.Animatable` 接口定义了任何可动画容器必须实现的契约：

```java
interface Animatable {
    // The transaction that will be used for pending surface operations
    Transaction getPendingTransaction();
    Transaction getSyncTransaction();
    void commitPendingTransaction();

    // Surface control management
    SurfaceControl getSurfaceControl();
    SurfaceControl getAnimationLeashParent();
    SurfaceControl getParentSurfaceControl();

    // Surface dimensions
    int getSurfaceWidth();
    int getSurfaceHeight();

    // Leash lifecycle callbacks
    void onAnimationLeashCreated(Transaction t, SurfaceControl leash);
    void onAnimationLeashLost(Transaction t);
    void onLeashAnimationStarting(Transaction t, SurfaceControl leash);

    // Builder for creating the leash surface
    Builder makeAnimationLeash();
}
```

`WindowContainer` 实现了 `Animatable`，这意味着层级中的每个节点都可以通过牵引层机制进行动画处理。这用于以下场景：

- 应用转场（打开、关闭、切换）
- 窗口动画（进入、退出）
- 屏幕旋转
- 内边距动画（状态栏显示/隐藏）
- 最近任务手势动画
- 预测性返回手势

### 23.7.7 牵引层创建细节

`SurfaceAnimator` 中的静态方法 `createAnimationLeash()` 用于构建牵引层表面：

```java
static SurfaceControl createAnimationLeash(Animatable animatable,
        SurfaceControl surface, Transaction t, @AnimationType int type,
        int width, int height, int x, int y, boolean hidden,
        Supplier<Transaction> transactionFactory) {

    SurfaceControl leash = animatable.makeAnimationLeash()
            .setName(surface + " - animation-leash of " + typeToString(type))
            .setHidden(hidden)
            .setEffectLayer()
            .setCallsite("SurfaceAnimator.createAnimationLeash")
            .build();

    // Reparent the leash to where the surface was
    t.reparent(leash, animatable.getAnimationLeashParent());
    // Reparent the surface under the leash
    t.reparent(surface, leash);
    // Position and size the leash
    t.setPosition(leash, x, y);
    t.setWindowCrop(leash, width, height);
    // Transfer layer assignment
    t.setAlpha(leash, hidden ? 0 : 1);

    return leash;
}
```

牵引层被创建为一个 `EffectLayer`（效果层，即仅包含容器、不含缓冲区的表面），这意味着它不会消耗 GPU 内存或影响合成性能——它仅仅在表面树中提供一个变换节点。

### 23.7.8 事务批处理与原子提交

一次放置周期中的所有表面更改都会累积到一个 `SurfaceControl.Transaction` 中，并以原子方式提交：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant WC as WindowContainers
    participant TX as SurfaceControl.Transaction
    participant SF as SurfaceFlinger

    WMS->>WC: performSurfacePlacement()
    loop For each container
        WC->>TX: setPosition(...)
        WC->>TX: setLayer(...)
        WC->>TX: setVisibility(...)
        WC->>TX: setCrop(...)
        WC->>TX: setAlpha(...)
        WC->>TX: setMatrix(...)
    end

    WMS->>TX: apply()
    TX->>SF: Atomic transaction commit
    Note over SF: All changes visible<br/>in a single frame
```

这种原子提交确保用户永远不会看到某些窗口已经移动而其他窗口尚未移动的中间状态。原子性由 SurfaceFlinger 的事务系统保证，该系统会在下一帧之前将一次提交中的所有操作一次性处理。

### 23.7.9 同步事务与待处理事务

`WindowContainer` 维护着两个具有不同语义的事务对象：

- **`mPendingTransaction`** (`getPendingTransaction()`)：累积的更改，将在下一次 `performSurfacePlacement()` 期间应用。这是布局更改的常规路径。

- **`mSyncTransaction`** (`getSyncTransaction()`)：在 BLAST 同步期间使用。当容器属于某个同步组时，其表面更改会被重定向到同步事务，该事务会一直保持，直到所有参与者准备就绪，然后与同步的缓冲区交付一起原子应用。

这一区别对于转场至关重要：在转场过程中，参与者将它们的表面更改重定向到同步事务，从而使得视觉更新（表面移动）与内容更新（表面显示新内容）保持同步。

---
## 23.8 窗口类型与 Z 序（Z-Order）

### 23.8.1 窗口类型范围

Android 将窗口类型划分为三个范围，定义在 `WindowManager.LayoutParams` 中：

**源文件：** `frameworks/base/core/java/android/view/WindowManager.java`

```java
// Application windows: 1-99
public static final int FIRST_APPLICATION_WINDOW = 1;
public static final int LAST_APPLICATION_WINDOW  = 99;

// Sub-windows (attached to an application window): 1000-1999
public static final int FIRST_SUB_WINDOW = 1000;
public static final int LAST_SUB_WINDOW  = 1999;

// System windows (special purpose): 2000-2999
public static final int FIRST_SYSTEM_WINDOW = 2000;
public static final int LAST_SYSTEM_WINDOW  = 2999;
```

### 23.8.2 应用窗口类型

| 常量 | 值 | 描述 |
|----------|-------|-------------|
| `TYPE_BASE_APPLICATION` | 1 | 活动（Activity）的基础窗口 |
| `TYPE_APPLICATION` | 2 | 普通应用窗口 |
| `TYPE_APPLICATION_STARTING` | 3 | 启动/闪屏窗口 |
| `TYPE_DRAWN_APPLICATION` | 4 | 等待首次绘制完成的变体窗口 |
| `TYPE_APPLICATION_OVERLAY` | 2038 | 应用浮层（需要 SYSTEM_ALERT_WINDOW 权限） |

应用窗口（1-99）是最常见的类型。`TYPE_BASE_APPLICATION` 会为每个 `ActivityRecord` 自动创建。

### 23.8.3 子窗口类型

| 常量 | 值 | 描述 |
|----------|-------|-------------|
| `TYPE_APPLICATION_PANEL` | 1000 | 位于应用上方面板 |
| `TYPE_APPLICATION_MEDIA` | 1001 | 媒体表面（例如视频） |
| `TYPE_APPLICATION_SUB_PANEL` | 1002 | 子面板 |
| `TYPE_APPLICATION_ATTACHED_DIALOG` | 1003 | 附加到应用的对话框 |
| `TYPE_APPLICATION_MEDIA_OVERLAY` | 1004 | 媒体浮层 |
| `TYPE_APPLICATION_ABOVE_SUB_PANEL` | 1005 | 位于子面板之上 |

子窗口在 `WindowState` 层级中是某个应用窗口的子级。它们相对于父窗口进行 Z 序排列。

### 23.8.4 系统窗口类型

系统窗口形成了最大的类别。它们按类型值排序，类型值映射到相对的 Z 序：

| 常量 | 偏移量 | 描述 |
|----------|--------|-------------|
| `TYPE_STATUS_BAR` | +0 | 状态栏 |
| `TYPE_SEARCH_BAR` | +1 | 搜索栏 |
| `TYPE_PHONE` | +2 | 通话窗口 |
| `TYPE_SYSTEM_ALERT` | +3 | 系统警告对话框 |
| `TYPE_KEYGUARD` | +4 | 密钥守护（Keyguard，已弃用） |
| `TYPE_TOAST` | +5 | 提示通知（Toast） |
| `TYPE_SYSTEM_OVERLAY` | +6 | 系统浮层 |
| `TYPE_PRIORITY_PHONE` | +7 | 高优先级通话 |
| `TYPE_SYSTEM_DIALOG` | +8 | 系统对话框 |
| `TYPE_KEYGUARD_DIALOG` | +9 | 密钥守护对话框 |
| `TYPE_SYSTEM_ERROR` | +10 | 系统错误 |
| `TYPE_INPUT_METHOD` | +11 | 输入法（键盘） |
| `TYPE_INPUT_METHOD_DIALOG` | +12 | 输入法候选选择器 |
| `TYPE_WALLPAPER` | +13 | 壁纸 |
| `TYPE_STATUS_BAR_PANEL` | +14 | 状态栏面板 |
| `TYPE_SECURE_SYSTEM_OVERLAY` | +15 | 安全系统浮层 |
| `TYPE_DRAG` | +16 | 拖拽表面 |
| `TYPE_STATUS_BAR_SUB_PANEL` | +17 | 状态栏子面板 |
| `TYPE_POINTER` | +18 | 指针 |
| `TYPE_NAVIGATION_BAR` | +19 | 导航栏 |
| `TYPE_VOLUME_OVERLAY` | +20 | 音量控制 |
| `TYPE_BOOT_PROGRESS` | +21 | 启动进度 |
| `TYPE_INPUT_CONSUMER` | +22 | 输入消费者 |
| `TYPE_NAVIGATION_BAR_PANEL` | +24 | 导航栏面板 |
| `TYPE_DISPLAY_OVERLAY` | +26 | 显示浮层 |
| `TYPE_MAGNIFICATION_OVERLAY` | +27 | 放大浮层 |
| `TYPE_PRIVATE_PRESENTATION` | +30 | 私有演示 |
| `TYPE_VOICE_INTERACTION` | +31 | 语音交互 |
| `TYPE_ACCESSIBILITY_OVERLAY` | +32 | 无障碍浮层 |
| `TYPE_VOICE_INTERACTION_STARTING` | +33 | 语音交互启动 |
| `TYPE_DOCK_DIVIDER` | +34 | 分屏分隔条 |
| `TYPE_QS_DIALOG` | +35 | 快捷设置对话框 |
| `TYPE_SCREENSHOT` | +36 | 截图窗口 |
| `TYPE_PRESENTATION` | +37 | 演示显示 |
| `TYPE_APPLICATION_OVERLAY` | +38 | 应用浮层 |
| `TYPE_ACCESSIBILITY_MAGNIFICATION_OVERLAY` | +39 | 无障碍放大镜 |
| `TYPE_NOTIFICATION_SHADE` | +40 | 通知栏 |
| `TYPE_STATUS_BAR_ADDITIONAL` | +41 | 附加状态栏 |

### 23.8.5 Z 序层级分配

`DisplayAreaPolicy` 框架根据窗口类型将窗口组织到 `DisplayArea` 区域中。在每个区域内，层级分配遵循 `TYPE_LAYER_MULTIPLIER` 系统：

**源文件：** `frameworks/base/core/java/android/view/WindowManagerPolicyConstants.java`

```java
int TYPE_LAYER_MULTIPLIER = 10000;  // Layer spacing between types
int TYPE_LAYER_OFFSET     = 1000;   // Sub-layer offset within a type

int WATERMARK_LAYER       = TYPE_LAYER_MULTIPLIER * 100;
int STRICT_MODE_LAYER     = TYPE_LAYER_MULTIPLIER * 101;
int WINDOW_FREEZE_LAYER   = TYPE_LAYER_MULTIPLIER * 200;
int SCREEN_FREEZE_LAYER_BASE = WINDOW_FREEZE_LAYER + TYPE_LAYER_MULTIPLIER;
```

每个窗口类型获得的基础层级为 `type * TYPE_LAYER_MULTIPLIER`，而 `TYPE_LAYER_OFFSET` 则为该类型内的子窗口提供了空间。这保证了系统窗口（类型 2000+）在 Z 序中始终位于应用窗口（类型 1-99）之上。

### 23.8.6 基于 DisplayArea 的 Z 序排序

现代 Z 序排序系统使用 `DisplayArea` 层级而非原始的层级数字。`DisplayAreaPolicy.DefaultProvider` 构建了一个按功能对窗口进行分组的层级结构：

```mermaid
graph TB
    ROOT["DisplayArea.Root<br/>(z-order root)"]

    subgraph "Below Apps"
        WALL["Wallpaper (TYPE_WALLPAPER)"]
    end

    subgraph "App Zone"
        HCT["HideDisplayCutout"]
        OH["OneHanded"]
        MAG["Magnification"]
        AZO["AppZoomOut"]
        TDA["DefaultTaskDisplayArea<br/>(all app tasks here)"]
    end

    subgraph "Above Apps"
        SBAR["StatusBar (TYPE_STATUS_BAR)"]
        NAV["NavigationBar (TYPE_NAVIGATION_BAR)"]
        IME["ImeContainer (TYPE_INPUT_METHOD)"]
        SHADE["NotificationShade (TYPE_NOTIFICATION_SHADE)"]
    end

    subgraph "Overlay Zone"
        ACC["AccessibilityOverlay"]
        MGOV["MagnificationOverlay"]
    end

    ROOT --> WALL
    ROOT --> HCT
    HCT --> OH
    OH --> MAG
    MAG --> TDA
    MAG --> AZO
    ROOT --> SBAR
    ROOT --> NAV
    ROOT --> IME
    ROOT --> SHADE
    ROOT --> ACC
    ROOT --> MGOV
```

诸如 `FEATURE_HIDE_DISPLAY_CUTOUT`、`FEATURE_ONE_HANDED` 和 `FEATURE_FULLSCREEN_MAGNIFICATION` 等功能被实现为 `DisplayArea` 节点，这些节点包裹着层级结构的相应部分。当功能处于激活状态时，它会对其子树中的所有表面进行变换（例如，`OneHanded` 会将整个应用区域向下平移）。

### 23.8.7 DisplayAreaPolicy 与 DisplayAreaPolicyBuilder

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicy.java`

`DisplayAreaPolicy` 是一个抽象类，定义了如何为显示器构建 `DisplayArea` 层级：

```java
public abstract class DisplayAreaPolicy {
    protected final WindowManagerService mWmService;
    protected final RootDisplayArea mRoot;

    // Attach a WindowToken to the appropriate DisplayArea
    public abstract void addWindow(WindowToken token);

    // Find the DisplayArea for a given window type
    public abstract DisplayArea.Tokens findAreaForWindowType(int type,
            Bundle options, boolean ownerCanManageAppTokens,
            boolean roundedCornerOverlay);

    // Get DisplayAreas for a given feature
    public abstract List<DisplayArea<? extends WindowContainer>>
            getDisplayAreas(int featureId);
}
```

`DisplayAreaPolicyBuilder` 使用基于功能的方法来构建层级：

```java
// Feature IDs from DisplayAreaOrganizer
FEATURE_DEFAULT_TASK_CONTAINER = 1;   // Where apps go
FEATURE_WINDOWED_MAGNIFICATION = 4;   // Windowed magnification
FEATURE_FULLSCREEN_MAGNIFICATION = 5; // Fullscreen magnification
FEATURE_ONE_HANDED = 6;               // One-handed mode
FEATURE_HIDE_DISPLAY_CUTOUT = 7;      // Display cutout hiding
FEATURE_IME_PLACEHOLDER = 8;          // IME positioning
FEATURE_APP_ZOOM_OUT = 9;             // App zoom out
```

策略中的功能通过指定其应用于哪些窗口类型来进行配置。然后构建器会生成一棵 `DisplayArea` 节点树，将窗口类型分组到合适的功能节点下。这是一个自动过程——构建器会确定满足所有功能需求所需的最少 `DisplayArea` 节点集合。

### 23.8.8 DisplayArea 变体

`DisplayArea` 针对不同用途有多个子类：

```mermaid
classDiagram
    class DisplayArea~T~ {
        +int mFeatureId
        +String mName
        +boolean mOrganized
    }

    class RootDisplayArea {
        +DisplayAreaPolicy mPolicy
    }

    class DisplayArea_Tokens {
        +addChild(WindowToken)
    }

    class DisplayArea_Dimmable {
        +Dimmer mDimmer
    }

    class TaskDisplayArea {
        +createRootTask()
        +getRootHomeTask()
        +getRootPinnedTask()
    }

    DisplayArea <|-- RootDisplayArea
    DisplayArea <|-- DisplayArea_Tokens
    DisplayArea <|-- DisplayArea_Dimmable
    DisplayArea_Dimmable <|-- TaskDisplayArea
```

- **`DisplayArea.Tokens`**：一个叶子 `DisplayArea`，直接持有 `WindowToken` 实例（例如用于壁纸、状态栏）
- **`DisplayArea.Dimmable`**：一个支持对其内容进行调暗的 `DisplayArea`（用作任务显示区域的基础）
- **`TaskDisplayArea`**：用于放置应用任务的主要区域
- **`RootDisplayArea`**：显示器层级的根节点（或用于显示区域组的子根节点）

### 23.8.9 DisplayAreaOrganizer

正如 `TaskOrganizer` 让 Shell 能够控制任务，`DisplayAreaOrganizer` 让 Shell 能够控制 `DisplayArea` 节点。这用于：

- `RootTaskDisplayAreaOrganizer` —— 控制根任务显示区域，用于实现单手模式等功能
- `RootDisplayAreaOrganizer` —— 控制根显示区域，用于实现显示级别的效果

当它们的 `DisplayArea` 被创建或移除时，组织器（Organizer）会收到回调，并且可以应用表面变换（缩放、位置、裁剪）来影响该区域内的所有内容。

### 23.8.10 窗口类型到 DisplayArea 的映射

当向系统添加新窗口时，会调用 `DisplayAreaPolicy.addWindow()` 来查找该窗口类型对应的正确 `DisplayArea`。策略会遍历功能树，并将窗口放置在能够覆盖其类型的最具体的 `DisplayArea.Tokens` 节点中。

例如：

- `TYPE_WALLPAPER`（2013）放入位于应用区域下方的壁纸 `DisplayArea.Tokens` 中
- `TYPE_STATUS_BAR`（2000）放入位于应用之上但浮层之下的状态栏 `DisplayArea.Tokens` 中
- `TYPE_BASE_APPLICATION`（1）通过其所在的 `Task` 放入 `TaskDisplayArea` 中
- `TYPE_NAVIGATION_BAR`（2019）放入导航栏 `DisplayArea.Tokens` 中
- `TYPE_NOTIFICATION_SHADE`（2040）放在导航栏之上

这种基于类型的路由机制正是 Z 序保证的由来：系统窗口在应用之上，浮层在系统窗口之上，等等。

---
## 23.9 Insets 系统

### 23.9.1 什么是 Insets（嵌入区域）？

Insets（嵌入区域）指的是被系统UI（状态栏、导航栏、输入法）或显示特性（挖孔屏、圆角）占用的屏幕区域。窗口在布局其内容时必须考虑这些区域。

Insets 系统从传统的 `fitSystemWindows()` 演进为带有 `InsetsController` 的现代 `WindowInsets` API。

### 23.9.2 InsetsStateController

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/InsetsStateController.java`

`InsetsStateController` 每个 `DisplayContent` 实例化一个，负责管理该显示器的全局 insets 状态：

```java
class InsetsStateController {
    private final InsetsState mState = new InsetsState();
    private final DisplayContent mDisplayContent;
    private final SparseArray<InsetsSourceProvider> mProviders = new SparseArray<>();
    private final ArrayMap<InsetsControlTarget, ArrayList<InsetsSourceProvider>>
            mControlTargetProvidersMap = new ArrayMap<>();
}
```

关键概念：

- **InsetsState**：显示器上所有 insets 源的一个快照。每个 `WindowState` 会根据其在 Z 轴顺序中的位置（通过 `mAboveInsetsState`）获得一个自定义的 `InsetsState`。
- **InsetsSourceProvider**：每个提供 insets 的窗口（状态栏、导航栏、输入法）都会向控制器注册一个 `InsetsSourceProvider`。
- **InsetsControlTarget**：控制 insets 可见性的窗口（通常是获得焦点的应用窗口）。该控制对象可以带动画地显示/隐藏系统栏。

### 23.9.3 InsetsSource 类型

`WindowInsets.Type` 类定义了如下的 insets 类别：

| 类型 | 位掩码 | 来源 |
|------|---------|--------|
| `statusBars()` | `1 << 0` | 状态栏窗口 |
| `navigationBars()` | `1 << 1` | 导航栏窗口 |
| `captionBar()` | `1 << 2` | 标题/字幕栏 |
| `ime()` | `1 << 3` | 输入法（键盘） |
| `systemGestures()` | `1 << 4` | 系统手势排除区域 |
| `mandatorySystemGestures()` | `1 << 5` | 强制手势区域 |
| `tappableElement()` | `1 << 6` | 可点击的系统UI元素 |
| `displayCutout()` | `1 << 7` | 显示器挖孔区域 |

### 23.9.4 Insets 流动：从提供者到消费者

```mermaid
sequenceDiagram
    participant SB as Status Bar Window (InsetsSourceProvider)
    participant ISC as InsetsStateController
    participant FW as Focused App Window (InsetsControlTarget)
    participant IC as InsetsController (client-side)

    Note over SB: Status bar visible,<br/>provides TOP insets

    SB->>ISC: Register InsetsSource(statusBars, frame)
    ISC->>ISC: Update InsetsState
    ISC->>FW: notifyInsetsChanged()
    FW->>IC: WindowInsets dispatched

    Note over IC: App receives insets,<br/>adjusts content area

    IC->>ISC: requestControl(statusBars)
    ISC->>FW: InsetsSourceControl granted

    Note over IC: User swipes to hide status bar

    IC->>ISC: hide(statusBars)
    ISC->>SB: Animate status bar out
```

### 23.9.5 局部 Insets 源

`WindowContainer` 支持局部 insets 源（`mLocalInsetsSources`），它们仅应用于层次结构的一个子树，而非整个显示器：

```java
// WindowContainer.java
@Nullable
SparseArray<InsetsSource> mLocalInsetsSources = null;
```

这些源用于在自由窗口/桌面模式下的标题栏等功能，此时 inset 应只应用于特定任务内的窗口。`addLocalInsetsFrameProvider()` 方法支持两种帧源：

- `SOURCE_ARBITRARY_RECTANGLE`：由一个固定矩形定义 insets
- `SOURCE_ATTACHED_CONTAINER_BOUNDS`：由容器自身的边界定义 insets

局部 insets 通过 `updateAboveInsetsState()` 向下传播，该方法在访问子容器时合并父容器和局部 insets 源。

### 23.9.6 排除的 Insets 类型

`WindowContainer` 还支持对 insets 类型的排除：

```java
protected @InsetsType int mMergedExcludeInsetsTypes = 0;
private @InsetsType int mExcludeInsetsTypes = 0;
```

这允许特定容器选择不接收某些类型的 insets，对于全面屏渲染和自定义系统UI配置非常有用。

### 23.9.7 IME Insets

IME（输入法编辑器）是一种特殊的 insets 源（`ID_IME`），具有独特的处理方式：

- **每个显示器的 IME 策略**：`DISPLAY_IME_POLICY_LOCAL` 表示 IME 出现在获得焦点的窗口所在的同一显示器上；`DISPLAY_IME_POLICY_FALLBACK_DISPLAY` 则将 IME 路由到默认显示器。
- **空的 IME 控制对象**：当没有窗口想要控制 IME 时，`mEmptyImeControlTarget` 会隐藏 IME：

```java
private final InsetsControlTarget mEmptyImeControlTarget = new InsetsControlTarget() {
    @Override
    public void notifyInsetsControlChanged(int displayId) {
        InsetsSourceControl[] controls = getControlsForDispatch(this);
        for (InsetsSourceControl control : controls) {
            if (control.getType() == WindowInsets.Type.ime()) {
                mDisplayContent.mWmService.mH.post(() ->
                        InputMethodManagerInternal.get().removeImeSurface(displayId));
            }
        }
    }
};
```

### 23.9.8 Insets 动画

Insets 系统支持系统栏的带动画显示和隐藏。当用户滑动隐藏导航栏，或当 IME 滑入时，动画由客户端的 `InsetsController` 驱动，并由服务端的 `InsetsStateController` 协调。

动画流程：

```mermaid
sequenceDiagram
    participant App as InsetsController (client)
    participant ISC as InsetsStateController (server)
    participant SB as System Bar Window
    participant SF as SurfaceFlinger

    App->>ISC: show(navigationBars())
    ISC->>ISC: Grant InsetsSourceControl to App
    ISC-->>App: InsetsSourceControl (leash + initial state)

    loop Animation frames
        App->>SF: setPosition(leash, interpolatedY)
        App->>SF: setAlpha(leash, interpolatedAlpha)
    end

    App->>ISC: insetsAnimationFinished()
    ISC->>SB: Update visible state
```

`InsetsSourceControl` 包含一个 `SurfaceControl` 类型的皮绳（leash），客户端可以直接对其进行动画处理，从而实现帧完美的动画，而无需往返系统服务。

### 23.9.9 全面屏与 Insets 消费

在 Android 15 强制执行全面屏（Edge-to-Edge）的情况下，Insets 系统变得更加重要。选择全面屏渲染（或被强制要求）的应用必须显式地处理 insets：

```java
// LayoutParams flags
PRIVATE_FLAG_OPT_OUT_EDGE_TO_EDGE  // App explicitly opts out
```

`InsetsSource` 上的 `FLAG_FORCE_CONSUMING` 会强制窗口框架消费某些 insets，即使应用本身没有处理它们，从而防止内容渲染到系统栏后面。

### 23.9.10 安全区域边界

`WindowContainer` 支持安全区域边界，用于约束内容可以出现的位置：

```java
@Nullable
private Rect mSafeRegionBounds;
```

这些边界由 `AppCompatSafeRegionPolicy` 使用，以确保在具有不寻常显示形状（可折叠、圆形屏幕）的设备上的内容保持在可用区域内。安全区域边界会向下传递给子层次结构——除非被覆盖，否则父容器的边界适用于所有后代。
## 23.10 Shell 功能

Shell 功能（Shell Features）是构建在 Shell 基础设施之上的用户界面窗口管理功能。每个功能都实现为一个模块，拥有自己的任务监听器、转场处理器，有时还包含专属的表面管理。

### 23.10.1 画中画（Picture-in-Picture，PiP）

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/`

画中画允许视频或通话类 Activity 在一个小型浮动窗口中继续运行。其实现包含手机专用和电视专用两种变体：

- `pip/phone/` —— 手机实现，支持拖拽关闭、双击调整大小
- `pip/tv/` —— 电视实现，支持遥控器导航

核心组件：

- `PipTaskOrganizer` —— 管理 PiP 任务表面（surface）、边界和窗口模式变更
- `PipTransition` —— 通过 Shell 转场处理进入/退出 PiP 的过渡
- `PipAnimationController` —— 控制动画曲线（边界、透明度、旋转）
- `PipTransitionState` —— 追踪 PiP 生命周期的状态机

PiP 转场通过自定义转场类型（`TRANSIT_EXIT_PIP`、`TRANSIT_REMOVE_PIP`、`TRANSIT_PIP_BOUNDS_CHANGE`）与更广泛的 Shell 转场系统协同工作。

PiP 进入分屏的流程（`TRANSIT_EXIT_PIP_TO_SPLIT`）展示了跨功能转场处理：将 PiP 窗口展开到分屏布局的一侧，需要协调 PiP 和分屏两个模块。

**交叉引用：** 详细的 PiP 分析见配套报告第二部分第 66 节。

### 23.10.2 气泡（Bubbles）

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/bubbles/`

气泡将通知内容展现为可拖动的浮动圆圈，并可展开为基于任务（task）的界面：

核心组件：

- `BubbleController`（30 余个支持类）—— 中央生命周期管理
- `BubbleStackView` —— 浮动气泡圆圈的堆叠视图
- `BubbleExpandedView` —— 展开后的内容面板
- `BubbleData` —— 气泡排序、溢出、持久化
- `BubbleTransitions` —— 进入/退出/展开/折叠动画
- `BubbleTaskView` —— 基于任务的内容渲染

气泡使用 `SurfaceControlViewHost` 进行嵌入式窗口渲染，这使得 Shell 无需传统窗口即可在其自身的表面层级结构中承载任务内容。

**交叉引用：** 详细的气泡分析见第二部分第 67 节。

### 23.10.3 分屏（Split Screen）

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/`

分屏将显示区域划分为两个（或更多）舞台（stage）：

核心组件：

- `SplitScreenController` —— 公共 API 接口，IPC 接口
- `StageCoordinator` —— 编排布局、边界、分割线位置
- `StageCoordinator2.kt` —— 新一代 Kotlin 协调器
- `StageTaskListener` —— 每个舞台的任务生命周期监听器
- `SplitScreenTransitions` —— 进入/退出/关闭动画
- `SplitLayout` —— 分割线几何、吸附点、视差效果

分屏支持多种触发方式：

- 从概览界面拖拽
- 相邻启动的 intent 标志
- 在概览界面长按以触发分屏快捷方式
- 桌面模式下拖拽至屏幕边缘

**交叉引用：** 详细的分屏分析见第二部分第 68 节。

### 23.10.4 桌面窗口模式（Desktop Windowing）

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/`

桌面窗口模式是最复杂的 Shell 功能，提供完整的桌面体验，包括：

- **自由窗口**（freeform windows），带有标题栏、调整大小手柄、最小化/最大化/关闭按钮
- **任务限制**（`DesktopTasksLimiter`）管理资源使用
- **窗口拖动**（`WindowDragTransitionHandler`）实现移动/调整大小操作
- **桌面壁纸**（`DesktopWallpaperActivity`）作为背景表面
- **多桌面支持**（`multidesks/`，包含 `DesksController` 和 `DesksOrganizer`）支持虚拟桌面切换
- **跨显示器移动**（`DesktopModeMoveToDisplayTransitionHandler`、`DisplayDisconnectTransitionHandler`）用于多显示器桌面
- **沉浸模式**（`DesktopImmersiveController`）用于桌面中全屏应用
- **输入法处理**（`DesktopImeHandler`）用于自由窗口中的键盘布局
- **最小化**（`minimize/`）用于任务栏集成

桌面模式目录本身包含 50 余个文件，反映出为将桌面级窗口体验引入 Android 所付出的巨大工程投入。

**多桌面。** 单个显示器可以承载多个*桌面*（虚拟桌面），每个桌面拥有自己的一组打开窗口，类似 Linux 桌面提供多个工作区。`multidesks/` 包在桌面窗口栈之上实现了这一机制。`DesksController`（`.../desktopmode/multidesks/DesksController.kt`）负责创建/激活/停用/移除逻辑，并驱动一个 `DesksOrganizer`（`RootTaskDesksOrganizer` 实现），为每个桌面在显示器的 `TaskDisplayArea` 下分配自己的根任务容器；激活某个桌面会将其容器重新排序到前景，`DeskSwitchTransitionHandler` 负责在同一个显示器上的两个桌面之间执行横向移动动画。每个桌面的状态——`activeTasks`、`visibleTasks`、`minimizedTasks` 以及 `leftTiledTaskId`/`rightTiledTaskId` 吸附位置——保存在 `Desk` 数据模型（`.../desktopmode/data/Desk.kt`）中，并被放置在按显示器划分的 `DesktopRepository` 内，该仓库由 `DesktopUserRepositories` 按用户实例化。因此，多桌面复用了现有的按显示器划分的任务层次结构和转场机制，而不是引入一套并行的机制：一个桌面就是一个由协调器显示或隐藏的根任务，桌面之间的切换是一次普通的 Shell 转场。

桌面模式还有一些子功能完善了表面呈现。`DesktopWallpaperActivity`（`.../desktopmode/DesktopWallpaperActivity.kt`）是一个透明 Activity，在自由窗口后方绘制壁纸，该功能由 `enable_desktop_windowing_wallpaper_activity` 标志控制。`DesktopImmersiveController`（`.../desktopmode/DesktopImmersiveController.kt`）通过 `moveTaskToImmersive()` 将自由任务移入或移出全沉浸状态，在此状态下任务填满整个显示器，状态栏临时隐藏。`DesktopHomeScreenPeekController`（`.../desktopmode/homescreenpeeking/DesktopHomeScreenPeekController.kt`）将桌面窗口向屏幕边缘移动，以瞥见后方的桌面主页，该功能由 `enable_home_screen_peeking` 标志控制。桌面手势的首次引导教程位于 `education/` 目录：`AppHandleEducationController` 介绍了将应用拖入自由窗口的应用手柄拖动（`enable_desktop_windowing_app_handle_education`）；`AppToWebEducationController` 介绍了应用到网页的转场（`enable_desktop_windowing_app_to_web_education`、`enable_enhanced_app_to_web_transition`）。

**交叉引用：** 第 22 章（Activity 和窗口管理）涵盖了桌面窗口的 *WM 核心* 层面——`Task` 窗口模式、桌面任务生命周期以及 `DesktopExperienceFlags` 的开关策略如何驱动行为。本章覆盖的是 *Shell 呈现* 层面：为桌面窗口添加动画的表面、转场处理器和标题栏装饰。详细的桌面模式分析也见配套报告第二部分第 69 节。

### 23.10.5 预测性返回（Predictive Back）

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/back/`

预测性返回实现了 Android 14+ 的返回手势系统，在提交返回前滑动即可预览目标界面：

核心组件：

- `BackAnimationController` —— 手势进度追踪、动画选择
- `CrossTaskBackAnimation` —— 不同任务之间的动画
- `CrossActivityBackAnimation.kt` —— 同一任务内 Activity 之间的动画
- `DefaultCrossActivityBackAnimation.kt` —— 默认的跨 Activity 动画
- `CustomCrossActivityBackAnimation.kt` —— 自定义动画（共享元素等）
- `ShellBackAnimationRegistry` —— 返回动画处理器的注册管理

预测性返回在 `SurfaceAnimator` 系统中使用 `ANIMATION_TYPE_PREDICT_BACK`，使其能与其他动画类型共存。

**交叉引用：** 详细的预测性返回分析见第二部分第 70 节。

### 23.10.6 其他 Shell 功能

| 功能 | 目录 | 用途 |
|---------|-----------|---------|
| 窗口装饰 | `windowdecor/` | 自由/桌面窗口的标题栏、调整大小手柄 |
| 单手模式 | `onehanded/` | 将显示内容下移以便单手操作 |
| 展开动画 | `unfold/` | 可折叠设备的展开转场 |
| 应用到网页 | `apptoweb/` | 应用与网页内容之间的跨上下文转场 |
| 应用缩小 | `appzoomout/` | 显示器级别的缩小效果 |
| Activity 嵌入 | `activityembedding/` | 在任务内嵌入 Activity |
| 兼容 UI | `compatui/` | 信箱模式、尺寸兼容性界面 |
| 启动画面 | `startingsurface/` | 闪屏管理 |
| 全屏 | `fullscreen/` | 默认全屏任务处理 |
| 锁屏 | `keyguard/` | 锁屏转场的集成 |
| 概览 | `recents/` | 最近任务集成 |
| 崩溃处理 | `crashhandling/` | 窗口模式下应用崩溃的用户体验 |
| 拖放 | `draganddrop/` | 跨窗口拖放 |
| 固定图层 | `pinnedlayer/` | 固定表面的管理 |

### 23.10.7 功能模块模式

所有 Shell 功能都遵循一致的架构模式：

```mermaid
graph TB
    subgraph "Feature Module Pattern"
        IFACE["Feature Interface<br/>(e.g., Pip.java, SplitScreen.java)<br/>Public API for external callers"]
        CTRL["Feature Controller<br/>(e.g., PipController, SplitScreenController)<br/>External API implementation"]
        TASK["Feature TaskListener<br/>(e.g., PipTaskOrganizer, StageTaskListener)<br/>Task lifecycle management"]
        TRANS["Feature TransitionHandler<br/>(e.g., PipTransition, SplitScreenTransitions)<br/>Animation logic"]
        STATE["Feature State<br/>(e.g., PipTransitionState, SplitState)<br/>State tracking"]
    end

    IFACE --> CTRL
    CTRL --> TASK
    CTRL --> TRANS
    CTRL --> STATE
    TASK --> STATE
    TRANS --> STATE

    subgraph "Shell Infrastructure"
        STO["ShellTaskOrganizer"]
        TR["Transitions"]
        SC["ShellController"]
    end

    TASK -->|"registerTaskListener"| STO
    TRANS -->|"registerHandler"| TR
    CTRL -->|"registerFeature"| SC
```

每个功能模块：

1. **注册**一个带有 `ShellTaskOrganizer` 的任务监听器，用于处理其窗口模式
2. **注册**一个带有 `Transitions` 的转场处理器，用于处理其自定义转场类型
3. **注册**到 `ShellController` 以进行生命周期管理
4. **暴露**一个公共接口（AIDL 或 Java），供外部调用者（SystemUI、Launcher）使用

### 23.10.8 MixedTransitionHandler：跨功能协调

`MixedTransitionHandler` 处理同时跨越多个功能的转场：

**源文件：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/MixedTransitionHandler.java`

混合转场出现在以下几种场景：

| 场景 | 涉及的功能 |
|----------|-------------------|
| PiP 正在运行时进入分屏 | 分屏 + PiP |
| 锁屏显示时 PiP 进入 | PiP + 锁屏 |
| 分屏激活时移动桌面任务 | 桌面 + 分屏 |
| PiP 可见时进行概览手势 | 概览 + PiP |

`MixedTransitionHandler` 通过检查 `TransitionInfo` 变更来检测这些场景，将子动画委托给相应的功能处理器，并协调它们的时间。

`DefaultMixedTransition` 和 `RecentsMixedTransition` 是针对常见混合场景的具体实现：

```
MixedTransitionHandler
├── DefaultMixedTransition    — General cross-feature handling
└── RecentsMixedTransition    — Recents + other feature handling
```

### 23.10.9 窗口装饰

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/windowdecor/`

窗口装饰为自由窗口和桌面模式窗口提供标题栏（标题栏）。其实现使用 `SurfaceControlViewHost` 在 Shell 的表面层级中渲染装饰视图，位于任务内容之上，但低于系统叠加层。

主要能力：

- **拖动移动**：标题栏作为窗口定位的拖拽手柄
- **调整大小手柄**：窗口边缘和角落的调整大小手柄
- **窗口控制**：最小化、最大化/还原、关闭按钮
- **标题显示**：显示 Activity 标签
- **主题适配**：适应浅色/深色模式和强调色
- **视图宿主池**：复用 `SurfaceControlViewHost` 实例以提高效率

标题栏系统已从基于 `DecorView` 的旧式方案（应用进程自行渲染标题栏）演进为基于 Shell 的方案（Shell 在外部渲染标题栏）。Shell 方案提供了统一的样式，消除了应用侧的渲染开销，并支持系统级的拖动/调整大小处理。

调整大小也涵盖了*吸附*功能。将自由窗口拖到屏幕边缘或切换最大化，会通过 `SnapController`（`frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/SnapController.kt`）将其吸附到显示区域的一半；其 `snapToHalfScreen()` 方法接收一个 `DesktopTasksController.SnapPosition`（左或右），并与窗口装饰的拖动定位器相连。当设置 `enable_cross_display_snap_support` 时，吸附功能支持跨显示器工作；`enable_freeform_box_shadows_v2` 控制自由窗口周围绘制的投影。

### 23.10.10 Shell 初始化和生命周期

Shell 功能通过 `ShellInit` 进行初始化，它提供了确定性的初始化顺序：

```mermaid
sequenceDiagram
    participant SI as ShellInit
    participant SC as ShellController
    participant STO as ShellTaskOrganizer
    participant TR as Transitions
    participant PIP as PipController
    participant SPLIT as SplitScreenController
    participant DESK as DesktopTasksController
    participant BACK as BackAnimationController

    SI->>SC: init()
    SI->>STO: init()
    SI->>TR: init()
    SI->>PIP: init()
    SI->>SPLIT: init()
    SI->>DESK: init()
    SI->>BACK: init()

    Note over STO: Register with WM Core<br/>TaskOrganizer
    Note over TR: Register as ITransitionPlayer<br/>with WM Core
    Note over PIP: Register PIP listener<br/>with ShellTaskOrganizer
    Note over SPLIT: Register split listener<br/>with ShellTaskOrganizer
```

初始化顺序很重要，因为功能模块依赖于基础组件。`ShellTaskOrganizer` 必须在功能模块注册其监听器之前向 WM 核心注册。`Transitions` 必须在功能模块注册其处理器之前注册为转场播放器。

### 23.10.11 Shell 错误处理

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/crashhandling/`

`ShellCrashHandler` 管理 Shell 组件遇到不可恢复错误时的处理方式。由于 Shell 运行在系统服务器进程中，未处理的异常可能导致整个系统崩溃。崩溃处理程序：

1. 捕获来自 Shell 组件的异常
2. 记录包含完整堆栈跟踪的错误
3. 尝试优雅降级（例如，退出分屏、退出 PiP）
4. 向遥测系统报告以进行分析

### 23.10.12 性能监控

**目录：** `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/performance/`

Shell 集成了 Android 的 `SystemPerformanceHinter`，在转场期间提供性能提示：

- 转场开始触发性能提升提示
- 高负载动画（分屏进入、桌面窗口拖动）请求持续性能提升
- 动画完成时释放性能提升

`InteractionJankMonitor` 集成追踪 Shell 驱动动画期间的掉帧，支持对转场、PiP 调整大小、分屏分割线拖动及其他交互操作进行卡顿检测和上报。

---
## 23.11 详细参考

### 23.11.1 三部分配套报告

本章提供窗口系统的架构基础。如需深入每个子系统，请参阅本书补充材料中的配套三部分报告：

| 部分 | 章节范围 | 涵盖内容 |
|------|----------|----------|
| **第一部分：基础** | 第1-45节 | 架构概述，Android 与 Linux 图形栈对比，Activity/Window/Task 关系，窗口管理器核心（WM Core）与 Shell，转场（transition），动画，显示系统，多窗口，多显示，渲染管线，输入系统 |
| **第二部分：功能** | 第46-75节 | SystemUI/Launcher 集成、测试、标题栏、拖放、缓冲区管理、虚拟显示、配套设备、显示刷新、旋转、折叠屏设备、Keyguard、启动窗口、应用兼容性、壁纸、色彩管理、窗口类型、无障碍、输入法（IME）、画中画（PiP）、气泡（Bubbles）、分屏、桌面模式、预测性返回、客户端架构、配置、多用户、任务快照、安全 |
| **第三部分：平台** | 第76-100节 | 系统 UI 窗口、功耗/性能、任务管理、无障碍功能、折叠屏 Shell、调试、内容保护、架构演进、显示挖孔、SurfaceFlinger 前端（FrontEnd）、系统按键、启动动画、原子操作、显示镜像、汽车（Automotive）、TaskFragment、屏保（dreams）、同步、TV WM、Wear OS WM、窗口装饰 |

### 23.11.2 快速查找章节索引

对于常见主题，使用此交叉引用表找到配套报告中对应的章节：

| 主题 | 报告章节 |
|-------|-------------------|
| Activity 如何映射到窗口 | 第一部分，第5节 |
| Task 和 TaskFragment 层级 | 第一部分，第6节、第三部分，第95节 |
| WM Core 内部机制 | 第一部分，第7节 |
| WM Shell 架构 | 第一部分，第8节 |
| Shell 依赖注入（DI）与线程 | 第一部分，第10-11节 |
| 转场动画框架 | 第一部分，第15-19节 |
| Surface 牵引（leash）机制 | 第一部分，第16节 |
| DisplayArea 层级 | 第一部分，第22节 |
| 镶嵌（Insets）系统 | 第一部分，第23节 |
| 多窗口模式 | 第一部分，第26-31节 |
| 多显示 | 第一部分，第32-35节 |
| InputFlinger 集成 | 第一部分，第44节 |
| 画中画（PiP）实现 | 第二部分，第66节 |
| 气泡（Bubbles）实现 | 第二部分，第67节 |
| 分屏实现 | 第二部分，第68节 |
| 桌面窗口化 | 第二部分，第69节 |
| 预测性返回 | 第二部分，第70节 |
| ViewRootImpl 客户端 | 第二部分，第71节 |
| 缓冲区管理 | 第二部分，第51-52节 |
| HWUI 与渲染 | 第一部分，第37节 |
| SurfaceFlinger 合成 | 第三部分，第89节 |
| 窗口装饰（DecorView） | 第三部分，第100节 |
| 调试与跟踪 | 第三部分，第84节 |

### 23.11.3 关键源文件参考

下表列出了本章各节最重要的源文件，并附上行数以指示复杂度：
行数为 Android 17（`android17-release`）代码树中的近似值。

| 文件 | 行数 | 对应章节 |
|------|-------|-----------------|
| `WindowManagerService.java` | ~11,600 | 23.1（架构） |
| `WindowContainer.java` | ~3,800 | 23.1（层级） |
| `WindowState.java` | ~6,400 | 23.1（窗口状态） |
| `DisplayContent.java` | ~7,700 | 23.1, 23.5（显示） |
| `RootWindowContainer.java` | ~3,950 | 23.1（层级根） |
| `Task.java` | ~7,560 | 23.1, 23.4（任务） |
| `ActivityRecord.java` | ~9,900 | 23.1（Activity） |
| `TaskFragment.java` | ~3,550 | 23.1（任务片段） |
| `DisplayArea.java` | ~880 | 23.8（Z 序） |
| `DisplayAreaPolicy.java` | -- | 23.8（Z 序策略） |
| `TransitionController.java` | ~2,240 | 23.3（核心转场） |
| `Transition.java` | ~4,970 | 23.3（转场状态） |
| `Transitions.java`（Shell） | -- | 23.3（Shell 动画） |
| `SurfaceAnimator.java` | ~640 | 23.7（牵引机制） |
| `InsetsStateController.java` | ~580 | 23.9（镶嵌） |
| `InputMonitor.java` | -- | 23.6（输入） |
| `StageCoordinator.java` | -- | 23.4（分屏） |
| `PipTaskOrganizer.java` | -- | 23.4（画中画） |
| `DesktopTasksController.kt` | -- | 23.4（桌面） |
| `BackAnimationController.java` | -- | 23.10（预测性返回） |
| `WMShellModule.java` | -- | 23.2（DI） |
| `WMShellConcurrencyModule.java` | -- | 23.2（线程） |

### 23.11.4 调试窗口系统

窗口系统提供了丰富的调试基础设施：

**dumpsys 命令：**

```bash
# Full WMS state dump
adb shell dumpsys window

# Windows only
adb shell dumpsys window windows

# Display state
adb shell dumpsys window displays

# Transitions
adb shell dumpsys window transitions

# Focused window
adb shell dumpsys window focus

# Window containers hierarchy
adb shell dumpsys window containers

# Display areas
adb shell dumpsys window display-areas

# Input dispatch state
adb shell dumpsys input
```

**Perfetto 跟踪：**

窗口系统与 Perfetto 集成，提供生产级跟踪。关键跟踪类别：

- `TRACE_TAG_WINDOW_MANAGER` -- 所有 WM 操作
- 窗口状态变更记录为 Perfetto 跟踪事件
- 转场生命周期从创建到完成全程跟踪
- `TransitionTracer` 提供专门的转场跟踪

**ProtoLog：**

WM Core 使用 ProtoLog 进行结构化日志记录，支持按组启/禁：

```java
// Log groups (can be enabled/disabled at runtime)
WM_DEBUG_ADD_REMOVE         // Window add/remove operations
WM_DEBUG_FOCUS              // Focus changes (verbose)
WM_DEBUG_FOCUS_LIGHT        // Focus changes (brief)
WM_DEBUG_ANIM               // Animation events
WM_DEBUG_ORIENTATION        // Orientation changes
WM_DEBUG_WINDOW_TRANSITIONS_MIN // Transition events (minimal)
WM_DEBUG_SYNC_ENGINE        // BLAST sync engine events
WM_DEBUG_BOOT               // Boot sequence
WM_DEBUG_SCREEN_ON          // Screen on/off
WM_DEBUG_STARTING_WINDOW    // Starting window lifecycle
WM_DEBUG_WINDOW_MOVEMENT    // Window position changes
WM_ERROR                    // Error conditions
WM_SHOW_TRANSACTIONS        // Surface transactions
WM_SHOW_SURFACE_ALLOC       // Surface allocation/deallocation
```

Shell 拥有自己的 ProtoLog 组（如 `WM_SHELL_TRANSITIONS`、`WM_SHELL_SPLIT_SCREEN`），用于特定功能的日志记录。

**窗口跟踪：**

`WindowTracing` 定期捕获整个窗口层级的快照，并存储为 Protocol Buffer 消息，可使用 Winscope 工具进行分析，用于调试布局、可见性和 Z 序问题。

### 23.11.5 架构速查表

作为快速参考，以下是核心架构模式：

1. **WindowContainer 树** -- 所有窗口实体构成一棵以 `RootWindowContainer` 为根的树。每个节点都有一个 1:1 的 `SurfaceControl`。

2. **组织者模式（Organizer pattern）** -- `TaskOrganizer`、`DisplayAreaOrganizer`、`TaskFragmentOrganizer` 允许 Shell 订阅并控制层级的子集，无需修改 Core。

3. **Shell 转场** -- WM Core 将参与的容器收集到一个 `Transition`，等待就绪后将 `TransitionInfo` 交给 Shell 进行动画。Shell 通过 `finishTransition()` 交还控制权。

4. **牵引（Leash）动画** -- 要对一个 Surface 子树进行动画，会在容器与其父级之间插入一个新的“牵引” surface。动画目标为这个牵引；子节点随其一起移动。

5. **镶嵌（Insets）契约** -- 提供镶嵌的窗口注册 `InsetsSourceProvider`。消费镶嵌的窗口接收 `InsetsState` 快照。获得焦点的窗口可通过 `InsetsSourceControl` 控制镶嵌的可见性。

6. **按显示隔离** -- 每个 `DisplayContent` 拥有自己的 `InsetsStateController`、`InputMonitor`、焦点跟踪和 `DisplayArea` 层级。跨显示操作需要显式的重设父级（reparenting）。

7. **用 Dagger 进行变体定制** -- Phone、TV 和 Auto 通过交换 Dagger 模块来提供特定于变体的 Shell 功能实现（例如 TV 画中画与 Phone 画中画）。
## 23.12 Android 17 窗口系统变更

Android 17 并未重构窗口系统，但确实在本章涉及的几个部分中引入了针对性的变更：内边距（Insets）传递、连接显示器（Connected-Display）展示以及标题栏（Caption-Bar）处理。桌面 *窗口模式策略与生命周期* 位于 WM 核心层，第 22 章已有阐述；本节以下内容是窗口、Surface、内边距以及显示器侧的对应变更。本节中的每个标志项都是 Android 17（`android17-release`）代码树中的真实条目，读者可直接在源码中以相同名称进行查找。

### 23.12.1 内边距传递与旋转

`windowing_frontend` 命名空间下的两个标志项优化了内边距到达客户端的方式。

**源文件：** `frameworks/base/core/java/android/window/flags/windowing_frontend.aconfig`

- `send_new_insets_state_with_rotation` —— *“当显示器旋转时，将新的 InsetsState 发送给 Shell。”* 在此之前，内边距快照和旋转事件可能不同步传递，客户端可能会短暂地按照旋转之前的内边距进行布局。现在，显示更新路径会将新的 `InsetsState` 与旋转事件打包发送。该标志在 `DisplayUpdater.java`、`DeferredDisplayUpdater.java` 以及 `DisplayRotation.java`（均位于 `frameworks/base/services/core/java/com/android/server/wm/` 下）中通过 `com.android.window.flags.Flags.sendNewInsetsStateWithRotation()` 进行读取。

- `synced_insets_animation` —— *“将应用到视图的内边距与正在进行的系统内边距动画同步。”* 这是一项客户端侧的变更，在 `frameworks/base/core/java/android/view/InsetsController.java` 和 `frameworks/base/core/java/android/view/ViewRootImpl.java` 中生效。它使视图所见的内边距与进行中的系统栏/输入法（IME）动画保持同步，这样内容就不会比它所响应的栏提前或滞后一帧。该标志是对第 23.9 节所述内边距约定的优化，而不是替代：服务端仍然授予带有牵引索（Leash）的 `InsetsSourceControl`，客户端仍然对其进行动画；这个标志只是收紧 *应用* 内边距值更新的时机。

旋转时的内边距传递（Android 17）：

```mermaid
sequenceDiagram
    participant DR as DisplayRotation
    participant DU as DisplayUpdater
    participant ISC as InsetsStateController
    participant Client as ViewRootImpl / InsetsController

    DR->>DU: rotation computed
    Note over DU: sendNewInsetsStateWithRotation()<br/>bundles fresh InsetsState
    DU->>ISC: snapshot InsetsState for new rotation
    ISC->>Client: rotation + matching InsetsState together
    Note over Client: syncedInsetsAnimation()<br/>keeps applied insets in step<br/>with ongoing bar/IME animation
```

### 23.12.2 连接显示器展示

连接显示器相关工作（外部显示器、大屏）在 `lse_desktop_experience` 命名空间中增加了显示器侧的功能开关。

**源文件：** `frameworks/base/core/java/android/window/flags/lse_desktop_experience.aconfig`

- `mask_presentation_flags_on_internal_displays` —— *“针对内建显示器上的某些应用屏蔽 Display.FLAG_PRESENTATION。”* 某些应用会将任何具有 `FLAG_PRESENTATION` 的显示器视为外部辅助屏；在连接显示器设备上，内建面板不应被这些应用当作演示目标，因此该标志会为它们屏蔽此标记位。
- `enable_connected_displays_wallpaper_presentations` —— 将壁纸演示扩展至已连接的外部显示器。
- `disable_display_force_freeform_on_pc` —— *“阻止显示器仅因为属于 PC 外形就被强制设为自由窗口（Freeform）模式。”* 连接 PC 外形的显示器不再被无条件地推入 Freeform 窗口模式；窗口模式改由策略决定。
- `enable_presentation_stops_top_task_bugfix` —— 修复了当在显示器上显示演示内容时顶层任务的处理逻辑。

显示器内容模式机制本身由 `DesktopExperienceFlags.ENABLE_DISPLAY_CONTENT_MODE_MANAGEMENT` 控制，并在 `DisplayContent.java` 中读取（例如在内容模式更新路径附近）。`DesktopExperienceFlags`（`frameworks/base/core/java/android/window/DesktopExperienceFlags.java`）是 Android 17 的门控机制，通过一个开发者选项覆写来封装这些窗口标志，以便整个连接显示器功能可以统一开关，便于测试。

在 Shell 侧，`frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/` 下的两个转场处理器负责显示器连接与断开时的 Surface 编排：

- `DesktopModeMoveToDisplayTransitionHandler.kt` —— 动画化将桌面任务移动到另一显示器的过程。
- `DisplayDisconnectTransitionHandler.kt` —— *“动画化断开显示器的转场过程，”* 将其内容从已移除的显示器上迁移走（其自身源码 TODO 指出，随着功能通用化，它可能会移出桌面包）。

这些是对第 23.5 节中按 `DisplayContent` 重新构建父节点模型的补充，而不是替代：WM 核心仍然在不同 `DisplayContent` 实例之间重新挂载 `Task` 容器，而这些处理器为上述挂载提供了 Shell 侧的动画。

### 23.12.3 标题栏内边距重构

标题栏（第 23.10.9 节所述自由窗口/桌面窗口中的标题栏）在 Android 17 中获得了更精细的内边距控制。

- `FLAG_FORCE_CONSUMING_OPAQUE_CAPTION_BAR`（位于 `frameworks/base/core/java/android/view/InsetsSource.java`）是一个与 `FLAG_FORCE_CONSUMING`（第 23.9.9 节）相对应的标题栏专用标志。当该标志被设置时，*即使标题栏被请求为可见*，`captionBar()` 内边距也会被消费——除非窗口选择了 `APPEARANCE_TRANSPARENT_CAPTION_BAR_BACKGROUND`。这使系统能够在阻止应用内容侵入不透明标题栏的同时，仍然允许那些绘制自己透明标题栏背景的应用使用该区域。
- `refactor_caption_sandboxing_to_core`（位于 `lse_desktop_experience`）—— *“将标题栏内边距与应用边界之间的沙箱逻辑从 Shell 重构到核心。”* 将标题栏内边距从应用报告边界中排除的逻辑正从 Shell 移入 WM 核心，以统一应用边界沙箱决策的位置。
- `exclude_caption_insets_opt_out_api`（已导出）—— *“允许应用开发者选择退出 OVERRIDE_EXCLUDE_CAPTION_INSETS_FROM_APP_BOUNDS”，* 为应用提供了公开 API，以便它们可以选择退出标题栏内边距的排除行为。

这些改动共同为桌面/标题栏场景强化了第 23.9 节的内边距模型：标题栏内边距成为一个由核心拥有的一级内边距源，具有明确的消费策略和应用退出选项，而不再仅仅是 Shell 层面对应用边界的一次性调整。

### 23.12.4 灵活分屏

第 23.4.2 节的双窗格分屏在 Android 17 中正向着灵活布局的方向演进，受 `frameworks/base/libs/WindowManager/Shell/aconfig/multitasking.aconfig` 中的 Shell 标志控制：

- `enable_flexible_split` —— 在 `StageCoordinator.java` 和 `DesktopTasksController.kt` 中以 `com.android.wm.shell.Flags.enableFlexibleSplit()` 的形式读取。
- `enable_flexible_two_app_split` —— 在 `SplitStatusBarHider.kt` 及相关分屏组件中以 `enableFlexibleTwoAppSplit()` 的形式读取，涵盖双应用灵活分屏布局（包括 10:90 / 90:10 比例）以及相应的状态栏处理。

新增的 `LayoutEngine.kt`（`.../splitscreen/LayoutEngine.kt`）会根据节点树计算灵活分屏边界（`calculateFlexibleSplit()`），这是超越单个固定分隔线的布局基础设施。这是对第 23.4.2 节中 `StageCoordinator` / `SplitLayout` 模型的演进，而非替代：Stage 与监听器结构保持不变。

### 23.12.5 SurfaceControlViewHost 与 Surface 镜像

Android 17 在跨进程视图嵌入路径上引入了一系列变更——涉及 `SurfaceControlViewHost`（SCVH）及其引擎 `WindowlessWindowManager`——并新增了一个公开的 Surface 镜像 API。SCVH 是一种允许一个进程在另一进程的 `SurfaceControl` 树中托管 `View` 层次结构的机制（在第 23.10.2 节的“气泡”和第 23.10.9 节的窗口装饰中均有使用）；这些变更是对该机制的优化，而非重构。

**全新的公开镜像 API。** `AttachedSurfaceControl.createMirror()`（`@FlaggedApi(mirror_surface_api)`，位于 `frameworks/base/core/java/android/view/AttachedSurfaceControl.java`；实际实现在 `ViewRootImpl.createMirror()` 的第 13104 行）会返回一个新的 `SurfaceControl`，它作为父节点承载窗口根 Surface 层次结构的一个 *镜像*。对返回的控制器施加的变换仅影响该副本，不会影响原始内容，因此应用可以在另一个 Surface 上显示其自身内容的实时副本，而无需重新渲染。该标志描述明确：“允许应用获取其自身窗口的镜像 Surface 控制。” 调用者拥有返回的控制句柄，并且必须调用 `release()` 进行释放。

createMirror() 构建窗口 Surface 树的独立副本：

```mermaid
graph TD
    subgraph REAL["Window root hierarchy"]
        A["A = root SurfaceControl"] --> B["B = child"]
    end
    subgraph MIR["createMirror() result"]
        SC["SC = returned parent"] --> Ap["A' = mirror of A"]
        Ap --> Bp["B' = mirror of B"]
    end
    A -. "mirrored" .-> Ap
    B -. "mirrored" .-> Bp
```

**可识别的嵌入式 Surface。** `SCVH.setView` 现在会用宿主包名命名底层 `SurfaceControl`——`setName("SurfaceControlViewHost[" + context.getPackageName() + "]")`；同时 SCVH 的 `Builder` 新增了 `setTitle()` / `getTitle()`（`@FlaggedApi(scvh_set_focusable_api)`），其标题会被透传到窗口的 `LayoutParams`（`wmLayoutParams.setTitle(mTitle)`）以及无窗口输入句柄的名称中。这两处改动使嵌入式 Surface 在 `dumpsys SurfaceFlinger` 和 Winscope 中能够被识别，而此前所有 SCVH Surface 都共用“SurfaceControlViewHost”这一通用名称。新增的 `@hide getViewRoot()` 可暴露内部持有的 `ViewRootImpl`。

**焦点与生命周期修复。** 控制 SCVH 焦点 API 的标志已从 `scvh_set_focusable` 重命名为 `scvh_set_focusable_api`，同时新增了一个配套的缺陷修复标志 `scvh_surface_control_lifetime_fix`（“修复由 SCVH 创建的 SurfaceControl 的生命周期问题”），该标志修复了 SCVH 所创建 Surface 中一个实际存在的生命周期缺陷（两者均位于 `frameworks/base/core/java/android/window/flags/window_surfaces.aconfig`）。

**无窗口输入管道重构。** `WindowlessWindowManager` 现在向 `grantInputChannel()` / `updateInputChannel()` 传递一个统一的 `WindowInputChannelParams` 结构体（`frameworks/base/core/java/android/view/WindowInputChannelParams.aidl`），而不是一长串位置参数；同时，它还开始在状态变化时调用 `dispatchStateToClients()`，以便嵌入式宿主能够获知宿主令牌和配置的更新（它通过 `onDispatchAttachedToWindow` 转发 `onConfigurationChanged` 以及宿主 `InputTransferToken`）。已废弃的 `addToDisplayWithoutInputChannel()` 重载也被移除。

这些与进程外渲染（OOPR，见第 13 章第 13.41 节）是不同的技术。SCVH 是通过共享 SurfaceControl 和输入通道来嵌入一个 *活动的 View 层次结构*，该层次结构仍在嵌入式进程中渲染；而 OOPR 则是将 *录制好的命令缓冲区* 发送给 SurfaceFlinger 进行重放。两者都通过 SurfaceControl 事务跨越进程边界，但它们解决的问题不同。
## 动手试试

使用一台运行 Android 17（`android17-release`）的设备或模拟器来观察本章描述的结构。窗口系统通过 `dumpsys window` 暴露了其绝大部分状态。

1.  **遍历窗口容器（WindowContainer）树。** 运行 `adb shell dumpsys window containers` 并跟踪从 `RootWindowContainer` 向下经过 `DisplayContent`、`DisplayArea` 节点、`TaskDisplayArea`、`Task`、`ActivityRecord` 直到 `WindowState` 的层次结构（第 23.1.4 节）。确认系统窗口（状态栏、导航栏、输入法）位于它们自己的 `DisplayArea.Tokens` 节点中，与应用 `TaskDisplayArea` 分开。

2.  **检查每个显示设备的边衬区（Insets）。** 在应用打开的情况下，运行 `adb shell dumpsys window displays` 并找到 `InsetsState` / `InsetsSourceProvider` 块（第 23.9 节）。显示或隐藏输入法（IME）并再次执行 dump，观察 `ime()` 源的消失与出现，以及获得焦点的窗口的 `InsetsControlTarget` 发生的变化。

3.  **观察转场动画（Transition）。** 运行 `adb shell dumpsys window transitions`，然后启动并关闭一个应用，并同时再次执行 dump。观察一个 `Transition` 如何依次进入收集（collecting）、就绪（ready）、播放（playing）状态，并注意轨道分配（第 23.3.9 节）。在应用启动期间抓取 Winscope 轨迹，可以让你逐帧回放牵引动画（leash animation）（第 23.7.2 节）。

4.  **演练 Android 17 的代码路径。** 如果设备支持外接显示器或桌面窗口模式，请启用桌面体验开发者开关（由 `DesktopExperienceFlags` 提供支持，详见第 23.12.2 节）并连接外部显示器。在两个显示器之间移动窗口，观察 `dumpsys window displays` 显示 `Task` 被重新挂载到第二个 `DisplayContent` 下。旋转设备并运行一个会对边衬区做出反应的应用，以观察捆绑发送的旋转事件和 `InsetsState` 传递（第 23.12.1 节）。

5.  **将窗口类型映射到它的图层。** 从 `dumpsys window windows` 的输出中选取一个窗口，记下它的类型以及它最终落入了哪个 `DisplayArea`，然后对照第 23.8.5 节和第 23.8.10 节中描述的窗口类型到 `DisplayArea` 的路由规则，进行核对一致。
## 总结

### 架构回顾

Android 窗口系统采用三层架构：

- **WM Core（窗口管理器核心）**（系统服务）管理 `WindowContainer` 层次结构，执行策略，协调过渡动画，并与 SurfaceFlinger 同步
- **WM Shell（窗口管理器 Shell）**（Shell 库）管理 Surface 呈现，驱动过渡动画，并实现功能 UI（画中画、分屏、气泡、桌面模式）
- **SurfaceFlinger**（原生合成器）将 Surface 树合成到物理和虚拟显示器上

### 关键设计模式

1. **WindowContainer 层次结构** -- 所有窗口实体形成一棵以 `RootWindowContainer` 为根的单一树。每个节点在 SurfaceFlinger 的图层树中维护一个 1:1 的 `SurfaceControl`。该树在 `mChildren` 列表中按从底到顶的顺序排列。

2. **Organizer（组织器）模式** -- `TaskOrganizer`、`DisplayAreaOrganizer` 和 `TaskFragmentOrganizer` 允许 Shell 通过回调订阅和控制层次结构的子集，而无需修改 Core 的策略代码。

3. **Shell 过渡（Shell transitions）** -- WM Core 将参与的容器收集到一个 `Transition` 中，通过 `BLASTSyncEngine` 等待就绪，然后将带有 Surface 牵引绳（leash）的 `TransitionInfo` 交给 Shell 进行动画处理。Shell 通过 `finishTransition()` 交还控制权。多轨道（track）支持并行动画。

4. **牵引绳动画（Leash animation）** -- 要对一个 Surface 子树做动画时，会在该容器与其父容器之间插入一个新的"牵引绳"`EffectLayer`。动画会变换这个牵引绳；子元素随之移动。动画结束后，子元素会被重新挂载回原来的父容器下。

5. **Insets 契约** -- 提供系统 UI 的窗口注册 `InsetsSourceProvider`。消费窗口接收 `InsetsState` 快照。获得焦点的窗口通过 `InsetsSourceControl` 和直接的牵引绳动画来控制 insets 的可见性。

6. **按显示器隔离** -- 每个 `DisplayContent` 都有其自己的 `InsetsStateController`、`InputMonitor`、焦点跟踪、`DisplayAreaPolicy` 和 `DisplayArea` 层次结构。跨显示器操作需要显式的重新挂载和配置更新。

7. **用于变体定制的 Dagger DI** -- 手机、电视和汽车通过替换 Dagger 模块（`WMShellModule`、`TvWMShellModule`）来提供特定于变体的 Shell 功能实现，同时共享 `WMShellBaseModule` 基础设施。

8. **Transaction（事务）原子性** -- 一个布局周期内的所有 Surface 更改会累积在单个 `SurfaceControl.Transaction` 中并原子性地应用，确保用户永远不会看到中间状态。

### 系统规模

窗口系统是 AOSP 中最大的子系统之一：

| 组件 | 大约行数 | 文件数 |
|-----------|-------------------|-------|
| WM Core (`server/wm/`) | 200,000+ | 250+ |
| WM Shell (`wm/shell/`) | 150,000+ | 400+ |
| Window API (`view/`) | 50,000+ | 50+ |
| 总计 | 400,000+ | 700+ |

Android 17 源代码树中最大的五个源文件——`WindowManagerService.java`（约 11,600 行）、`ActivityRecord.java`（约 9,900 行）、`DisplayContent.java`（约 7,700 行）、`Task.java`（约 7,560 行）和 `WindowState.java`（约 6,400 行）—— 合计超过 43,000 行 Java 代码，反映了窗口管理的深层复杂性。

### 演进方向

窗口系统正朝几个明确的方向演进：

1. **桌面优先**：`desktopmode/` 目录下的 50 多个文件，加上用于桌面窗口化、多桌面支持和显示焦点管理的功能标志，标志着向桌面级计算能力的战略推进。

2. **Kotlin 采用**：新的 Shell 组件（如 `StageCoordinator2.kt`、`DesktopTasksController.kt`、`WindowDragTransitionHandler.kt`）使用 Kotlin 编写，同时维持现有的 Java 组件。

3. **并行过渡**：基于轨道的并行过渡系统持续演进，通过诸如 `ENABLE_PARALLEL_CD_TRANSITIONS_DURING_RECENTS` 之类的标志来支持更多并行动画。

4. **多显示器成熟度**：Android 17 的标志，如 `enable_connected_displays_wallpaper_presentations` 和 `mask_presentation_flags_on_internal_displays`、`DesktopExperienceFlags.ENABLE_DISPLAY_CONTENT_MODE_MANAGEMENT` 开关，以及跨显示桌面处理程序（`DesktopModeMoveToDisplayTransitionHandler`、`DisplayDisconnectTransitionHandler`），表明多显示器支持正在深化，超越了镜像，走向真正的多显示器计算（参见第 23.12 节）。

5. **灵活分屏**：`enableFlexibleSplit` 和 `enableFlexibleTwoAppSplit` 标志暗示了将超越传统双窗格分屏，向更动态的多窗口布局发展。

关于每个子系统、实现细节和边缘情况的 100 节深度剖析，请参阅配套的三部分报告（第一部分：第 1-45 节，第二部分：第 46-75 节，第三部分：第 76-100 节）。