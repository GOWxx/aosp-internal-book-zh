# 第 22 章：Activity 与窗口管理概述

Activity 与窗口管理子系统是 Android 用户体验的核心。每一次启动应用的点按，每一次切换任务的滑动，每一次分屏布局，以及每一个悬浮的画中画窗口，都会经过 `ActivityManagerService`（AMS）、`ActivityTaskManagerService`（ATMS）和 `WindowManagerService`（WMS）组成的精密系统。这三个服务全部运行在 `system_server` 进程中，它们共同管理着 Activity 的完整生命周期、任务与窗口的层次结构、进程优先级的调度，以及呈现在用户屏幕上的视觉转场编排。

本章提供全面的架构概览。我们将沿着 AOSP 源代码中的真实代码路径进行追踪，使用 Mermaid 图来审视类层次结构，并剖析支撑 Android 上每一次可见交互的数据结构。第 23 章和第 24 章将分别深入探讨「窗口系统（Window System）」内部和「显示与合成器（Display/Compositor）」管线；本章则先奠定基础。

---
## 22.1 AMS 与 ATMS 架构

### 22.1.1 历史背景："大拆分"

在 Android 10（API 29）之前，`ActivityManagerService` 是一个单一的庞大类，负责*所有*事务：进程管理、Activity 生命周期、任务管理、广播分发、服务绑定、内容提供器跟踪以及 OOM 调整。该文件超过 30,000 行，是 AOSP 中最复杂的类之一。

从 Android 10 开始，AOSP 团队将与 Activity 和任务相关的逻辑提取到一个新的服务中：`ActivityTaskManagerService`。这种分离反映了一个根本的架构区别：

- **AMS**（`com.android.server.am.ActivityManagerService`）—— 管理*进程*：生命周期、优先级（OOM adj）、广播、服务、内容提供器、测试桩（Instrumentation）以及 LRU 进程列表。

- **ATMS**（`com.android.server.wm.ActivityTaskManagerService`）—— 管理*Activity 和任务*：startActivity 流水线、任务栈（Task Stack）、Activity 生命周期转换、最近任务（Recents）、锁定任务模式（Lock Task Mode）以及多窗口配置。

注意包名的不同：AMS 位于 `com.android.server.am`，而 ATMS 位于 `com.android.server.wm`（窗口管理器）。这反映了 Activity 和窗口之间的紧密耦合——ATMS 被移入 WM 包中，以共享相同的锁并减少跨锁竞争。

### 22.1.2 类声明与继承

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java, line 602
public class ActivityManagerService extends IActivityManager.Stub
        implements Watchdog.Monitor, BatteryStatsImpl.BatteryCallback,
                   ActivityManagerGlobalLock {
```

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java, line 339
public class ActivityTaskManagerService extends IActivityTaskManager.Stub {
```

两者都继承自各自的 AIDL Stub 类，这意味着它们处理来自客户端应用的 Binder IPC 调用。AMS 另外还实现了 `Watchdog.Monitor`（用于检测系统挂起）和 `BatteryStatsImpl.BatteryCallback`（用于电源跟踪）。

### 22.1.3 双锁架构

AMS 和 ATMS 使用不同的全局锁，这是并发设计中的关键决策：

```java
// In AMS (line 782):
final ActivityManagerGlobalLock mGlobalLock = ActivityManagerService.this;

// The process-specific lock (line 820):
final ActivityManagerGlobalLock mProcLock = ENABLE_PROC_LOCK
        ? new ActivityManagerProcLock() : mGlobalLock;
```

```java
// In ATMS:
final WindowManagerGlobalLock mGlobalLock = new WindowManagerGlobalLock();
```

ATMS 与 WMS 共享其 `WindowManagerGlobalLock`。这意味着 Activity 操作和窗口操作在同一个锁下进行串行化——这是一个特意为之的设计选择，因为 Activity 和窗口耦合如此紧密，通常需要一起修改。

另一方面，AMS 有自己的 `ActivityManagerGlobalLock` 外加一个用于进程特定操作的 `mProcLock`。源代码中记录的锁顺序规范如下：

1. `mGlobalLock`（AMS）—— 首先获取
2. `mProcLock` —— 如果需要则第二个获取
3. 其他内部锁

对应的方法命名约定如下：

- `-LOSP` —— 持有全局 AM 服务锁 **或** 进程锁中的任意一个
- `-LSP` —— 同时持有服务锁 **和** 进程锁
- `-Locked` —— 仅持有全局 AM 服务锁
- `-LPr` —— 仅持有进程锁

### 22.1.4 AMS 中的关键字段

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java
private CachedAppOptimizer mCachedAppOptimizer;  // line 740 - freezer/compaction
OomAdjuster mOomAdjuster;                          // line 741 - OOM adjustment engine
ProcessStateController mProcessStateController;    // line 743 - owns the OomAdjuster
private BroadcastQueue mBroadcastQueue;            // line 835 - broadcast dispatch
BroadcastController mBroadcastController;           // line 839 - broadcast management
public final IntentFirewall mIntentFirewall;       // line 774 - intent filtering
```

在 Android 17 中，OOM 调整机制被移出 `am` 包，进入一个新的 `com.android.server.am.psc`（进程状态控制器）子包。AMS 不再直接构造 `OomAdjuster`；取而代之的是构建一个 `ProcessStateController` 并从中获取调整器（`ActivityManagerService.java`，第 2600-2605 行）。第 22.7 节将详细介绍这个新包。

AMS 中定义的重要时间常量：

```java
// line 648: How long before a started process must attach
static final int PROC_START_TIMEOUT = 10 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;

// line 651: How long for bindApplication to complete before ANR
static final int BIND_APPLICATION_TIMEOUT = 15 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;

// line 655: Delay before killing an unused app zygote
static final int KILL_APP_ZYGOTE_DELAY_MS = 5 * 1000;

// line 664-665: Broadcast timeouts
static final int BROADCAST_FG_TIMEOUT = 10 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;
static final int BROADCAST_BG_TIMEOUT = 60 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;
```

### 22.1.5 ATMS 中的关键字段

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java
ActivityTaskSupervisor mTaskSupervisor;              // line 426
ActivityClientController mActivityClientController;  // line 427
RootWindowContainer mRootWindowContainer;            // line 429
WindowManagerService mWindowManager;                 // line 430

// Process tracking
final ProcessMap<WindowProcessController> mProcessNames = new ProcessMap<>();
final WindowProcessControllerMap mProcessMap = new WindowProcessControllerMap<>();
volatile WindowProcessController mHomeProcess;
volatile WindowProcessController mTopApp;
```

ATMS 还管理应用切换策略：

```java
private volatile int mAppSwitchesState = APP_SWITCH_ALLOW;
static final int APP_SWITCH_DISALLOW = 0;
static final int APP_SWITCH_FG_ONLY = 1;
static final int APP_SWITCH_ALLOW = 2;
```

### 22.1.6 AMS-ATMS 关系图

```mermaid
graph TB
    subgraph "system_server Process"
        subgraph "ActivityManagerService (am package)"
            AMS["AMS<br/>IActivityManager.Stub"]
            ProcList["ProcessList"]
            ProcRecord["ProcessRecord"]
            OomAdj["OomAdjuster"]
            BroadcastQ["BroadcastQueue"]
            ActiveSvc["ActiveServices"]
            AMS --> ProcList
            AMS --> OomAdj
            AMS --> BroadcastQ
            AMS --> ActiveSvc
            ProcList --> ProcRecord
        end

        subgraph "ActivityTaskManagerService (wm package)"
            ATMS["ATMS<br/>IActivityTaskManager.Stub"]
            Supervisor["ActivityTaskSupervisor"]
            StartController["ActivityStartController"]
            Starter["ActivityStarter"]
            RWC["RootWindowContainer"]
            RecentT["RecentTasks"]
            ATMS --> Supervisor
            ATMS --> StartController
            StartController --> Starter
            ATMS --> RWC
            ATMS --> RecentT
        end

        subgraph "WindowManagerService (wm package)"
            WMS["WMS<br/>IWindowManager.Stub"]
            SurfacePlacer["WindowSurfacePlacer"]
            TransCtrl["TransitionController"]
            WMS --> SurfacePlacer
            WMS --> TransCtrl
        end

        AMS -.->|"mActivityTaskManager"| ATMS
        ATMS -.->|"mWindowManager"| WMS
        ATMS ---|"shares mGlobalLock"| WMS
    end

    App["App Process"] -->|"Binder IPC"| AMS
    App -->|"Binder IPC"| ATMS
    App -->|"Binder IPC"| WMS

    style AMS fill:#e1f5fe
    style ATMS fill:#fff3e0
    style WMS fill:#e8f5e9
```

### 22.1.7 职责矩阵

| 职责 | AMS | ATMS | WMS |
|------|:---:|:----:|:---:|
| 进程启动/停止 | X | | |
| OOM adj 计算 | X | | |
| 广播分发 | X | | |
| 服务绑定 | X | | |
| 内容提供器跟踪 | X | | |
| Activity 启动流水线 | | X | |
| 任务管理 | | X | |
| 最近任务列表 | | X | |
| Activity 生命周期回调 | | X | |
| 锁定任务模式 | | X | |
| 窗口添加/移除 | | | X |
| 窗口布局/定位 | | | X |
| Surface 管理 | | | X |
| 输入分发配置 | | | X |
| 显示管理 | | | X |
| Activity 可见性 | | X | X |
| 配置变更 | | X | X |

### 22.1.8 WindowManagerGlobalLock

ATMS 与 WMS 之间的共享锁值得特别关注。在创建 ATMS 时，工程师们选择让它共享 WM 锁，而不是维护单独的锁。这种设计意味着：

1. **Activity 状态更改和窗口状态更改是原子的** —— 当一个 Activity 转换到 RESUMED 状态时，相应的窗口可见性更新在同一个锁获取内完成。

2. **ATMS 与 WMS 之间不存在锁顺序死锁** —— 由于它们共享同一个锁，不会出现 A 持有锁 1 等待锁 2，而 B 持有锁 2 等待锁 1 的情况。

3. **并发性降低** —— 缺点是 Activity 操作和窗口操作不能并行进行。通过保持临界区短小并在锁外执行繁重工作（如 Surface 事务）来缓解这一问题。

`WindowManagerThreadPriorityBooster` 确保持有 WM 锁的线程获得临时的优先级提升，以减少优先级反转。
## 22.2 从框架角度看活动生命周期

### 22.2.1 ActivityRecord 状态机

每个运行的活动（Activity）在服务端都由一个 `ActivityRecord` 实例表示。生命周期状态定义为一个枚举：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java, line 553
enum State {
    INITIALIZING,
    STARTED,
    RESUMED,
    PAUSING,
    PAUSED,
    STOPPING,
    STOPPED,
    FINISHING,
    DESTROYING,
    DESTROYED,
    RESTARTING_PROCESS
}
```

这些状态映射到（但并不等同于）客户端 Activity 生命周期回调。服务端通过 `ClientLifecycleManager` 和 `ClientTransaction` 机制驱动客户端在这些状态之间转换。

```mermaid
stateDiagram-v2
    [*] --> INITIALIZING: ActivityRecord created
    INITIALIZING --> STARTED: onCreate + onStart
    STARTED --> RESUMED: onResume
    RESUMED --> PAUSING: pause requested
    PAUSING --> PAUSED: onPause complete
    PAUSED --> STOPPING: stop requested
    PAUSED --> RESUMED: resume again
    STOPPING --> STOPPED: onStop complete
    STOPPED --> STARTED: restart - onRestart + onStart
    STOPPED --> FINISHING: finish called
    PAUSED --> FINISHING: finish while paused
    RESUMED --> FINISHING: finish while resumed
    FINISHING --> DESTROYING: cleanup begins
    DESTROYING --> DESTROYED: onDestroy complete
    DESTROYED --> [*]: ActivityRecord removed
    STOPPED --> RESTARTING_PROCESS: process died
    PAUSED --> RESTARTING_PROCESS: process died
    RESTARTING_PROCESS --> INITIALIZING: process restarted
```

### 22.2.2 ActivityRecord 关键字段

`ActivityRecord` 类（声明于第372行）继承自 `WindowToken`，使其同时作为活动表示和窗口容器：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java, line 372
final class ActivityRecord extends WindowToken {
```

关键字段包括：

```java
// Identity and configuration
final ActivityTaskManagerService mAtmService;
final ActivityInfo info;                       // from AndroidManifest
final int mUserId;
final String packageName;
final ComponentName mActivityComponent;
final Intent intent;
final String processName;
final String taskAffinity;

// State tracking
WindowProcessController app;                   // hosting process
private State mState;                          // current lifecycle state
private Task task;                             // containing task

// Result handling
ActivityRecord resultTo;
final String resultWho;
final int requestCode;

// Lifecycle flags
boolean finishing;
int launchMode;
```

防止应用无响应的超时常量：

```java
// line 409: Pause must complete within 500ms
private static final int PAUSE_TIMEOUT = 500;

// line 418: Stop must complete within 11s
static final int STOP_TIMEOUT = 11 * 1000;

// line 422: Destroy must complete within 10s
private static final int DESTROY_TIMEOUT = 10 * 1000;
```

### 22.2.3 startActivity() 流程

当应用调用 `startActivity()` 时，请求在活动实际显示在屏幕上之前会经过多个层次。以下是完整流程：

```mermaid
sequenceDiagram
    participant App as App Process
    participant Inst as Instrumentation
    participant ATMS as ActivityTaskManagerService
    participant ASC as ActivityStartController
    participant AS as ActivityStarter
    participant RWC as RootWindowContainer
    participant ATS as ActivityTaskSupervisor
    participant WMS as WindowManagerService

    App->>Inst: startActivity(intent)
    Inst->>ATMS: startActivity() [Binder IPC]
    Note over ATMS: startActivity() delegates to<br/>startActivityAsUser()
    ATMS->>ATMS: startActivityAsUser()<br/>validate caller, resolve user
    ATMS->>ASC: getActivityStartController()<br/>.obtainStarter()
    ASC->>AS: obtain() from pool
    Note over AS: Configure via builder:<br/>setCaller, setIntent,<br/>setResultTo, etc.
    AS->>AS: execute()
    Note over AS: Acquire mGlobalLock
    AS->>AS: executeRequest()
    Note over AS: Validate caller<br/>Check permissions<br/>Resolve activity info<br/>Check interceptors
    AS->>AS: startActivityInner()
    Note over AS: computeLaunchingTaskFlags()<br/>computeTargetTask()<br/>computeLaunchParams()
    AS->>AS: isAllowedToStart()
    alt New Task
        AS->>AS: setNewTask()
    else Existing Task
        AS->>AS: recycleTask() or<br/>addOrReparentStartingActivity()
    end
    AS->>RWC: resumeFocusedTasksTopActivities()
    RWC->>ATS: resumeTopActivityUncheckedLocked()
    ATS->>ATS: Pause current activity
    ATS->>App: schedulePauseActivity() [via ClientTransaction]
    App-->>ATS: activityPaused()
    ATS->>ATS: resumeTopActivityInnerLocked()
    alt Process exists
        ATS->>App: scheduleTransaction(LaunchActivityItem)
    else Process not started
        ATS->>ATMS: startProcessAsync()
        Note over ATMS: Fork via Zygote<br/>(see Section 22.7)
    end
    App->>App: handleLaunchActivity()
    App->>App: onCreate(), onStart(), onResume()
    App->>WMS: addWindow() [via Session]
    WMS->>WMS: Create WindowState<br/>Assign layer<br/>Create Surface
    App-->>ATMS: activityResumed()
```

### 22.2.4 execute() 内部

`ActivityStarter.execute()` 方法（第837行）是主入口点。我们来追踪其逻辑：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java, line 837
int execute() {
    // ...
    try {
        onExecutionStarted();

        // Validate intent
        if (mRequest.intent != null) {
            if (mRequest.intent.hasFileDescriptors()) {
                throw new IllegalArgumentException("File descriptors passed in Intent");
            }
        }

        // Notify metrics logger of impending launch
        final LaunchingState launchingState;
        synchronized (mService.mGlobalLock) {
            final ActivityRecord caller = ActivityRecord.forTokenLocked(mRequest.resultTo);
            launchingState = mSupervisor.getActivityMetricsLogger()
                    .notifyActivityLaunching(mRequest.intent, caller, callingUid);
        }

        // Resolve activity if not already done
        if (mRequest.activityInfo == null) {
            mRequest.resolveActivity(mSupervisor);
        }

        int res = START_CANCELED;
        synchronized (mService.mGlobalLock) {
            // Check for global config changes
            // ...

            res = resolveToHeavyWeightSwitcherIfNeeded();
            if (res != START_SUCCESS) {
                return res;
            }

            res = executeRequest(mRequest);  // the real work
        }
        // ...
    }
}
```

### 22.2.5 executeRequest() 内部

`executeRequest()` 方法（第1087行）执行大量验证：

1. **调用者验证**：解析调用方的 `WindowProcessController` 并提取 PID/UID。

2. **Intent 解析**：检查目标组件是否存在。若不存在，则检查是否属于存档应用。

3. **权限检查**：委托给 `ActivityTaskSupervisor.checkStartAnyActivityPermission()`。

4. **活动拦截器（多处）**：一系列 `ActivityInterceptorCallback` 实例可以重定向或阻止启动。包括权限审查拦截器、已暂停软件包拦截器等。

5. **后台活动启动（BAL）检查**：判断是否允许后台应用启动活动。`BalVerdict` 对象封装该决策。

6. **ActivityRecord 创建**：使用所有已解析信息构造一个新的 `ActivityRecord`。

7. **委托给 `startActivityUnchecked()`**，后者会调用 `startActivityInner()`。

### 22.2.6 startActivityInner() 内部

这是核心方法（第2015行），实际的任务目标定位在此发生：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java, line 2015
int startActivityInner(final ActivityRecord r, ActivityRecord sourceRecord,
        IVoiceInteractionSession voiceSession, IVoiceInteractor voiceInteractor,
        int startFlags, ActivityOptions options, Task inTask,
        TaskFragment inTaskFragment, BalVerdict balVerdict,
        NeededUriGrants intentGrants, int realCallingUid) {

    setInitialState(r, options, inTask, inTaskFragment, startFlags,
            sourceRecord, voiceSession, voiceInteractor, balVerdict, realCallingUid);

    computeLaunchingTaskFlags();   // resolve FLAG_ACTIVITY_NEW_TASK, etc.
    mIntent.setFlags(mLaunchFlags);

    final Task reusedTask = resolveReusableTask(includeLaunchedFromBubble);
    final Task targetTask = reusedTask != null ? reusedTask : computeTargetTask();
    final boolean newTask = targetTask == null;
    // ...
```

然后该方法遵循以下决策树：

```mermaid
flowchart TD
    Start["startActivityInner()"] --> SetInit["setInitialState()"]
    SetInit --> CompFlags["computeLaunchingTaskFlags()"]
    CompFlags --> Resolve["resolveReusableTask()"]
    Resolve --> CompTarget["computeTargetTask()"]
    CompTarget --> CheckNew{New Task?}

    CheckNew -->|Yes| SetNewTask["setNewTask()<br/>Create Task"]
    CheckNew -->|No| CheckTop{"targetTaskTop<br/>exists?"}

    CheckTop -->|Yes| Recycle["recycleTask()<br/>Reuse existing task"]
    CheckTop -->|No| AddToTask["mAddingToTask = true"]

    SetNewTask --> CheckResume{mDoResume?}
    Recycle --> CheckResume
    AddToTask --> CheckResume

    CheckResume -->|Yes| MoveFront["moveToFront()<br/>if allowed"]
    CheckResume -->|No| Done["Return result"]

    MoveFront --> ResumeTop["resumeFocusedTasksTopActivities()"]
    ResumeTop --> Done
```

### 22.2.7 生命周期回调机制

Android 采用事务模型向客户端应用传递生命周期回调。ATMS 中的 `ClientLifecycleManager` 创建 `ClientTransaction` 对象，这些对象捆绑了生命周期状态请求：

```mermaid
sequenceDiagram
    participant ATMS
    participant CLM as ClientLifecycleManager
    participant CT as ClientTransaction
    participant AT as ApplicationThread (in App)
    participant AH as ActivityThread.H (Handler)

    ATMS->>CLM: scheduleTransaction()
    CLM->>CT: new ClientTransaction(client, activityToken)
    CLM->>CT: addCallback(LaunchActivityItem)
    CLM->>CT: setLifecycleStateRequest(ResumeActivityItem)
    CT->>AT: schedule() [Binder oneway]
    AT->>AH: sendMessage(EXECUTE_TRANSACTION)
    AH->>AH: handleMessage()
    Note over AH: TransactionExecutor.execute()
    AH->>AH: executeCallbacks()
    AH->>AH: executeLifecycleState()
    Note over AH: calls Activity.onCreate,<br/>onStart, onResume
```

事务执行器计算生命周期状态机中的最短路径。例如，如果当前状态为 STOPPED，请求的状态为 RESUMED，它会自动依次执行 onRestart -> onStart -> onResume。

---
## 22.3 任务和 ActivityRecord 层次结构

### 22.3.1 WindowContainer 层次结构

Android 中的整个窗口/活动层次结构建立在一个单一的基类之上：`WindowContainer`。理解这个层次结构对于理解系统如何管理窗口、任务和显示至关重要。

```java
public class WindowContainer<E extends WindowContainer>
        implements Comparable<WindowContainer>, Animatable, SurfaceFreezer.Freezable {
    // WindowContainer defines a tree hierarchy of container objects.
    private WindowContainer mParent = null;
    protected WindowList<E> mChildren;

    // The actual surface control.
    protected SurfaceControl mSurfaceControl;
    ...
}
```

`WindowContainer` 提供：

- 父子树结构（`mParent`、`mChildren`）
- 配置传播（屏幕尺寸、方向等）
- 动画支持
- 通过 `Comparable<WindowContainer>` 实现的 Z 轴排序
- 表面管理（每个容器可以拥有一个 SurfaceControl）

### 22.3.2 完整层次结构

```mermaid
classDiagram
    class WindowContainer {
        +WindowContainer mParent
        +WindowList~WindowContainer~ mChildren
        +SurfaceControl mSurfaceControl
    }
    class DisplayContent {
        +Display mDisplay
        +int mDisplayId
        +DisplayPolicy mDisplayPolicy
    }
    class TaskDisplayArea {
        +DisplayContent mDisplayContent
        +Task getFocusedRootTask()
    }
    class Task {
        +int mTaskId
        +String affinity
        +Intent baseIntent
    }
    class TaskFragment {
        +ActivityRecord mActivityRecord
        +WindowProcessController mProcessController
    }
    class ActivityRecord {
        +ActivityRecord mParentActivity
        +WindowState[] mChildren
    }
    class WindowToken {
        +WindowContainer mChildren
    }
    class WindowState {
        +WindowToken mToken
        +IWindow mClient
        +WindowManager.LayoutParams mAttrs
    }
    class RootWindowContainer {
        +DisplayContent[] mChildren
    }
    RootWindowContainer --|> WindowContainer
    DisplayContent --|> WindowContainer
    TaskDisplayArea --|> WindowContainer
    Task --|> TaskFragment
    TaskFragment --|> WindowContainer
    ActivityRecord --|> WindowToken
    WindowToken --|> WindowContainer
    WindowState --|> WindowContainer
    RootWindowContainer *-- DisplayContent
    DisplayContent *-- TaskDisplayArea
    TaskDisplayArea *-- Task
    Task *-- TaskFragment
    TaskFragment *-- ActivityRecord
    ActivityRecord *-- WindowState
```

### 22.3.3 实践中的层次结构

在实际运行的系统中，层次结构通常如下所示：

```mermaid
graph TD
    RWC[RootWindowContainer]
    DC0[DisplayContent 0<br/>Default Display]
    DC1[DisplayContent 1<br/>External Display]
    TDA0[TaskDisplayArea<br/>Default]
    TOG[ImeContainer]
    T1[Task 1<br/>App A]
    T2[Task 2<br/>App B]
    TF1[TaskFragment]
    TF2[TaskFragment]
    AR1[ActivityRecord<br/>Activity A]
    AR2[ActivityRecord<br/>Activity B]
    AR3[ActivityRecord<br/>Activity C]
    WS1[WindowState 1]
    WS2[WindowState 2]
    WS3[WindowState 3]
    RWC --> DC0
    RWC --> DC1
    DC0 --> TDA0
    DC0 --> TOG
    TDA0 --> T1
    TDA0 --> T2
    T1 --> TF1
    T2 --> TF2
    TF1 --> AR1
    TF1 --> AR2
    TF2 --> AR3
    AR1 --> WS1
    AR2 --> WS2
    AR3 --> WS3
```

### 22.3.4 任务（返回栈）内部结构

`Task` 类（第 207 行）继承自 `TaskFragment`：

```java
class Task extends TaskFragment {
    // Final identity
    final int mTaskId;
    // Affinity
    private String affinity;
    private String rootAffinity;
    private Intent baseIntent;
    // Creator info
    int mCallingUid;
    // Configuration
    int mResizeMode;
    private boolean mConfigWillChange;
    ...
}
```

而 `TaskFragment` 继承自 `WindowContainer`：

```java
class TaskFragment extends WindowContainer<WindowContainer> {
    ActivityRecord mActivityRecord;
    ...
}
```

关键的任务属性：

| 字段 | 用途 |
|-------|---------|
| `mTaskId` | 任务的唯一标识符 |
| `affinity` | 来自 AndroidManifest 的任务亲和性（Task affinity） |
| `rootAffinity` | 创建时根活动的亲和性 |
| `baseIntent` | 启动根活动的意图（Intent） |
| `mCallingUid` | 创建此任务的 UID |
| `mResizeMode` | 此任务可调整大小的模式 |
| `mConfigWillChange` | 当配置更新待处理时设置 |

任务还有一个具有三种模式的重设父级（reparenting）系统：

```java
// Task.java
static final int REPARENT_MOVE_ROOT_TASK_TO_FRONT = 0;
static final int REPARENT_MOVE_CHILDREN = 1;
static final int REPARENT_KEEP_STACK_AT_FRONT = 2;
```

### 22.3.5 ActivityRecord 作为 WindowToken

一个关键的架构见解是 `ActivityRecord` 继承自 `WindowToken`：

```java
final class ActivityRecord extends WindowToken {
    ActivityRecord mParentActivity; // non-null for embedded activities
    ...
}
```

这意味着 `ActivityRecord` *就是*一个 `WindowToken`，并直接包含 `WindowState` 子项。当应用创建窗口（通过 `WindowManager.addView()`）时，这些窗口会成为活动 `WindowToken` 的子项。

这种设计优雅地统一了活动和窗口层次结构。当活动被移除时，其所有窗口会自动清理，因为它们是容器树中的子项。

### 22.3.6 WindowState 核心字段

```java
class WindowState extends WindowContainer<WindowState>
        implements InsetsControlTarget, InputTarget {
    final IWindow mClient;
    WindowManager.LayoutParams mAttrs;
    WindowToken mToken;
    ActivityRecord mActivityRecord;
    final Session mSession;
    WindowSurfaceController mSurfaceController;
    Rect mFrame;
    WindowStateAnimator mWinAnimator;
    ...
}
```

`WindowState` 继承自 `WindowContainer<WindowState>`，这意味着窗口可以有子窗口（如弹出菜单或对话框叠加层）。

`WindowState` 的关键字段：

- `mClient` —— 返回客户端进程的 `IWindow` Binder 代理
- `mAttrs` —— 定义类型、标志、尺寸的 `WindowManager.LayoutParams`
- `mToken` —— 此窗口所属的 `WindowToken`
- `mActivityRecord` —— 此窗口所属的活动（对于系统窗口可能为 null）
- `mSurfaceControl` —— 用于渲染的 SurfaceFlinger 表面
- `mFrame` —— 计算得出的屏幕坐标矩形
- `mSession` —— `Session`（与 WMS 的每个进程连接）
- `mWinAnimator` —— 此窗口的动画控制器

### 22.3.7 DisplayContent 和显示区域

```java
class DisplayContent extends WindowContainer<DisplayChildWindowContainer> {
    Display mDisplay;
    private final int mDisplayId;
    DisplayPolicy mDisplayPolicy;
    ...
}
```

每个物理或虚拟显示都由一个 `DisplayContent` 表示。它包含一个 `DisplayArea` 对象的层次结构，将窗口组织为层：

```mermaid
graph TD
    DC[DisplayContent]
    DA1[DisplayArea.Root]
    DA2[DisplayArea.Tokens]
    TDA[TaskDisplayArea]
    IME[ImeContainer]
    DA1 --> DA2
    DA1 --> TDA
    DA1 --> IME
    TDA --> Task1[Task]
    TDA --> Task2[Task]
    DA2 --> WindowToken1[WindowToken]
    DA2 --> WindowToken2[WindowToken]
    WindowToken1 --> WS1[WindowState]
    WindowToken1 --> WS2[WindowState]
```

`TaskDisplayArea`（第 73 行）尤其重要：

```java
class TaskDisplayArea extends DisplayArea.Tokens {
    private DisplayContent mDisplayContent;
    // Get the focused root task
    Task getFocusedRootTask() { ... }
    // Get the root task above a given task
    Task getRootTaskAbove(Task task) { ... }
    ...
}
```

它管理显示器上的一组根任务，并提供如 `getFocusedRootTask()` 和 `getRootTaskAbove()` 等方法，这些方法对于确定当前聚焦的活动至关重要。

### 22.3.8 RootWindowContainer

`RootWindowContainer`（第 167 行）是整个层次结构的顶点：

```java
class RootWindowContainer extends WindowContainer<DisplayContent>
        implements DisplayManager.DisplayListener {
    // All displays
    boolean mIsInputMethodTarget;
    ...
}
```

它包含所有 `DisplayContent` 对象，并提供系统级操作：

- `resumeFocusedTasksTopActivities()` —— 恢复所有显示器上的顶层活动
- `ensureActivitiesVisible()` —— 重新计算所有活动的可见性
- `findActivity()` —— 在所有显示器的所有任务中搜索活动
- `getDefaultTaskDisplayArea()` —— 返回默认显示器的任务区域
- `getTopDisplayFocusedRootTask()` —— 返回聚焦的任务栈

---
## 22.4 窗口添加流程

### 22.4.1 客户端侧：从 View 到 Session

当应用调用 `WindowManager.addView()` 时，请求从客户端侧的 `WindowManagerGlobal`（窗口管理器全局）开始：

```mermaid
sequenceDiagram
    participant App as Application Code
    participant WM as WindowManager (WindowManagerImpl)
    participant WMG as WindowManagerGlobal
    participant VRI as ViewRootImpl
    participant Session as IWindowSession (Binder proxy)
    participant WMS as WindowManagerService

    App->>WM: addView(view, params)
    WM->>WMG: addView(view, params, display, parentWindow, userId)
    Note over WMG: Create ViewRootImpl<br/>Store in mViews, mRoots, mParams
    WMG->>VRI: new ViewRootImpl(context, display)
    WMG->>VRI: setView(view, params, panelParentView)
    Note over VRI: Measure and layout view tree
    VRI->>Session: addToDisplay("window, attrs,<br/>viewVisibility, displayId, ...")
    Note over Session: This is a Binder IPC call<br/>to system_server
    Session->>WMS: addWindow(session, client, attrs, ...)
    Note over WMS: Validate, create WindowState,<br/>assign to token, set up surface
    WMS-->>Session: result code
    Session-->>VRI: result code
    Note over VRI: If success, begin drawing loop:<br/>performTraversals() -> draw()
```

### 22.4.2 服务端侧：WMS.addWindow()

WMS 中的 `addWindow()` 方法（第 1672 行）是整个窗口管理系统最重要的方法之一。它执行大量的验证与初始化工作：

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java, line 1672
public int addWindow(Session session, IWindow client, LayoutParams attrs,
        int viewVisibility, int displayId, int requestUserId,
        @InsetsType int requestedVisibleTypes,
        InputChannel outInputChannel, WindowRelayoutResult result) {
```

### 22.4.3 分步执行的 addWindow() 流程

```mermaid
flowchart TD
    Entry["addWindow() called"] --> PermCheck["mPolicy.checkAddPermission()<br/>Check window type permission"]
    PermCheck --> AcquireLock["synchronized(mGlobalLock)"]
    AcquireLock --> DisplayReady{"Display ready?"}
    DisplayReady -->|No| ErrDisplay["Throw IllegalStateException"]
    DisplayReady -->|Yes| ClientAlive{"Client alive?"}
    ClientAlive -->|No| ErrDead["Return ADD_APP_EXITING"]
    ClientAlive -->|Yes| SubWindow{"Sub-window?<br/>(type FIRST_SUB..LAST_SUB)"}

    SubWindow -->|Yes| FindParent["Find parent window"]
    SubWindow -->|No| Continue1["Continue"]
    FindParent --> ParentExists{"Parent found?"}
    ParentExists -->|No| ErrBadToken["Return ADD_BAD_SUBWINDOW_TOKEN"]
    ParentExists -->|Yes| Continue1

    Continue1 --> GetDisplay["Get DisplayContent"]
    GetDisplay --> DupCheck{"Window already<br/>in mWindowMap?"}
    DupCheck -->|Yes| ErrDup["Return ADD_DUPLICATE_ADD"]
    DupCheck -->|No| GetToken["Get/Create WindowToken"]

    GetToken --> ValidateToken{"Valid token for<br/>window type?"}
    ValidateToken -->|No| ErrBadApp["Return ADD_BAD_APP_TOKEN<br/>or ADD_NOT_APP_TOKEN"]
    ValidateToken -->|Yes| CreateWS["Create WindowState"]

    CreateWS --> AdjustParams["displayPolicy.adjustWindowParamsLw()"]
    AdjustParams --> Validate["displayPolicy.validateAddingWindowLw()"]
    Validate --> InputChannel["Open InputChannel<br/>if needed"]
    InputChannel --> RegisterWin["Register in mWindowMap"]
    RegisterWin --> AddToToken["token.addWindow(win)"]
    AddToToken --> PolicyAdd["displayPolicy.addWindowLw()"]
    PolicyAdd --> UpdateInput["Update input windows"]
    UpdateInput --> FocusUpdate["Update focus if needed"]
    FocusUpdate --> RequestLayout["Request layout traversal"]
    RequestLayout --> Return["Return ADD_OKAY + flags"]
```

### 22.4.4 Token 验证逻辑

`addWindow()` 中的 token（令牌）验证是关键的安全关口。系统会校验窗口类型与 token 是否匹配：

```java
// around line 1817 (simplified)
if (rootType >= FIRST_APPLICATION_WINDOW && rootType <= LAST_APPLICATION_WINDOW) {
    activity = token.asActivityRecord();
    if (activity == null) {
        // Not an app token - reject
        return WindowManagerGlobal.ADD_NOT_APP_TOKEN;
    } else if (activity.getParent() == null) {
        // Activity is exiting - reject
        return WindowManagerGlobal.ADD_APP_EXITING;
    }
} else if (rootType == TYPE_INPUT_METHOD) {
    if (token.windowType != TYPE_INPUT_METHOD) {
        return WindowManagerGlobal.ADD_BAD_APP_TOKEN;
    }
} else if (rootType == TYPE_WALLPAPER) {
    if (token.windowType != TYPE_WALLPAPER) {
        return WindowManagerGlobal.ADD_BAD_APP_TOKEN;
    }
}
// ... similar checks for VOICE_INTERACTION, ACCESSIBILITY_OVERLAY, TOAST, etc.
```

这确保了：

- 应用窗口只能通过有效的 `ActivityRecord`（活动记录）token 创建  
- 系统窗口必须持有正确的 token 类型  
- 任何进程都不可创建其无权创建的窗口类型

### 22.4.5 WindowState 的创建

当验证通过后，一个新的 `WindowState`（窗口状态）即被创建：

```java
// around line 1892
final WindowState win = new WindowState(this, session, client, token, parentWindow,
        appOp[0], attrs, viewVisibility, session.mUid, userId,
        session.mCanAddInternalSystemWindow);
```

创建之后，窗口会经历以下几个步骤：

1. **参数调整** —— `displayPolicy.adjustWindowParamsLw()` 可能会修改标志和属性。

2. **输入通道建立** —— 如果窗口接收输入，则会创建一对 `InputChannel`（输入通道）。其中一端留在 WMS 中（供输入分发器使用），另一端返回给客户端。

3. **注册** —— 窗口被加入 `mWindowMap`（以 Binder token 为键）以及其 `WindowToken`（窗口令牌）中。

4. **显示策略** —— `displayPolicy.addWindowLw()` 负责处理特殊窗口类型（状态栏、导航栏）。

5. **布局请求** —— 会安排一次布局遍历，以便窗口能够被定位和确定尺寸。

### 22.4.6 addWindowInner() 方法

在主体验证之后，`addWindowInner()`（第 2044 行）处理与窗口类型相关的设置：

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java, line 2044
private int addWindowInner(@NonNull WindowState win, @NonNull DisplayPolicy displayPolicy,
        @NonNull ActivityRecord activity, @NonNull DisplayContent displayContent,
        @NonNull IWindow client, @NonNull LayoutParams attrs, int uid,
        @NonNull WindowRelayoutResult result) {
    // ...
    win.mToken.addWindow(win);                          // add to token
    displayPolicy.addWindowLw(win, attrs);
    displayPolicy.setDropInputModePolicy(win, win.mAttrs);

    if (type == TYPE_APPLICATION_STARTING && activity != null) {
        activity.attachStartingWindow(win);             // Starting/splash window
    } else if (type == TYPE_INPUT_METHOD
            && (win.mAttrs.flags & FLAG_NOT_TOUCHABLE) == 0) {
        // In Android 17 the IME window is attached via the ImeWindowToken,
        // which is the source of truth across user-profile switches.
        final ImeWindowToken imeToken = win.mToken.asImeToken();
        if (/* token agrees with the display's current IME token */) {
            displayContent.setImeWindow(win);
        }
    } else if (type == TYPE_WALLPAPER) {
        displayContent.mWallpaperController.clearLastWallpaperTimeoutTime();
    }
    // ...
}
```

输入法（IME）附加路径在 Android 17 中发生了变化。早期的版本直接将输入法窗口存储在 `DisplayContent`（显示内容）上；而当前代码则解析出一个 `ImeWindowToken`（IME 窗口令牌），只有当该令牌与显示器的 `ImeContainer`（IME 容器）令牌匹配时，才会附加窗口。这样可以防止一种竞态条件：在某个工作资料切换将 IME 移走后，一个过期的 `InputMethodService`（输入法服务）仍然尝试添加其窗口。

### 22.4.7 Session Binder 对象

每个创建窗口的应用进程都会与 WMS 建立一个 `Session`（会话）：

```java
// frameworks/base/services/core/java/com/android/server/wm/Session.java, line 104
class Session extends IWindowSession.Stub implements IBinder.DeathRecipient {
    final WindowManagerService mService;
    final IWindowSessionCallback mCallback;
    final int mUid;
    final int mPid;
```

Session 充当每个进程的代理。两个窗口添加入口点（均转发到 `WMS.addWindow()`）是：

```java
// line 264
public int addToDisplay(IWindow window, WindowManager.LayoutParams attrs,
        int viewVisibility, int displayId, @InsetsType int requestedVisibleTypes,
        InputChannel outInputChannel, WindowRelayoutResult result) {
    return mService.addWindow(this, window, attrs, viewVisibility, displayId,
            UserHandle.getUserId(mUid), requestedVisibleTypes, outInputChannel, result);
}

// line 272
public int addToDisplayAsUser(IWindow window, WindowManager.LayoutParams attrs,
        int viewVisibility, int displayId, int userId,
        @InsetsType int requestedVisibleTypes,
        InputChannel outInputChannel, WindowRelayoutResult result) {
    return mService.addWindow(this, window, attrs, viewVisibility, displayId, userId,
            requestedVisibleTypes, outInputChannel, result);
}
```

`Session` 还实现了 `IBinder.DeathRecipient`，因此当客户端进程死亡时，其所有窗口都会被自动清理。

---
## 22.5 窗口管理器服务（WindowManagerService）架构

### 22.5.1 类概览

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java, line 412
public class WindowManagerService extends IWindowManager.Stub
        implements Watchdog.Monitor, WindowManagerPolicy.WindowManagerFuncs {
```

WMS 实现了三个接口：

- `IWindowManager.Stub` —— 供远程客户端使用的 Binder 服务
- `Watchdog.Monitor` —— 系统健康监测
- `WindowManagerPolicy.WindowManagerFuncs` —— 策略回调

### 22.5.2 核心数据结构

```java
// Active sessions (one per client process)
final ArraySet<Session> mSessions = new ArraySet<>();      // line 637

// Master window map: IWindow Binder -> WindowState
final HashMap<IBinder, WindowState> mWindowMap = new HashMap<>(); // line 640

// Input token -> WindowState mapping
final HashMap<IBinder, WindowState> mInputToWindowMap = new HashMap<>(); // line 643

// The global lock (shared with ATMS)
final WindowManagerGlobalLock mGlobalLock;                 // line 647

// Windows currently being resized
final ArrayList<WindowState> mResizingWindows = new ArrayList<>(); // line 654

// Windows with changing frames
final ArrayList<WindowState> mFrameChangingWindows = new ArrayList<>(); // line 660
```

### 22.5.3 关键组件引用

```java
// Policy and layout
WindowManagerPolicy mPolicy;                          // line 614
final WindowManagerFlags mFlags;
final WindowSurfacePlacer mWindowPlacerLocked;        // line 549
final StartingSurfaceController mStartingSurfaceController; // line 526

// External services
final IActivityManager mActivityManager;              // line 616
final ActivityManagerInternal mAmInternal;            // line 617
ActivityTaskManagerService mAtmService;               // (set during init)

// Display settings
final DisplayWindowSettings mDisplayWindowSettings;   // line 629
final DisplayAreaPolicy.Provider mDisplayAreaPolicyProvider;

// Tracing and debugging
final WindowTracing mWindowTracing;                   // line 483
final TransitionTracer mTransitionTracer;
```

### 22.5.4 常量与配置

```java
// Focus update modes (line 438 onward)
static final int UPDATE_FOCUS_NORMAL = 0;
static final int UPDATE_FOCUS_WILL_ASSIGN_LAYERS = 1;
static final int UPDATE_FOCUS_PLACING_SURFACES = 2;
static final int UPDATE_FOCUS_WILL_PLACE_SURFACES = 3;
static final int UPDATE_FOCUS_REMOVING_FOCUS = 4;

// Timing constants
static final int MAX_ANIMATION_DURATION = 10 * 1000;
static final int WINDOW_FREEZE_TIMEOUT_DURATION = 2000;       // line 420
static final int LAST_ANR_LIFETIME_DURATION_MSECS = 2 * 60 * 60 * 1000;

// Animation scales (line 474 onward)
static final int WINDOW_ANIMATION_SCALE = 0;
static final int TRANSITION_ANIMATION_SCALE = 1;
private static final int ANIMATION_DURATION_SCALE = 2;
```

### 22.5.5 WMS 线程模型

WMS 操作运行在 `android.display` 线程（也称为 WM 线程）上。该线程独立于主线程（main thread），以避免窗口管理工作阻塞界面（UI）操作。

```mermaid
graph LR
    subgraph "system_server threads"
        Main["main thread<br/>(Looper.getMainLooper)"]
        Display["android.display thread<br/>(WMS Handler H)"]
        Anim["android.anim thread<br/>(animation)"]
        AnimThread2["android.anim.lf thread<br/>(low-fidelity anim)"]
        UI["android.ui thread"]
    end

    subgraph "Binder threads"
        B1["Binder thread 1"]
        B2["Binder thread 2"]
        BN["Binder thread N"]
    end

    B1 -->|"acquire mGlobalLock"| Display
    B2 -->|"acquire mGlobalLock"| Display

    Display -->|"post to"| Anim
    Display -->|"post to"| UI

    style Display fill:#e8f5e9
```

关键线程模型规则：

1. **所有 WMS 状态修改**均在持有 `mGlobalLock` 时发生
2. **Binder 调用**到达 binder 线程，但会获取 `mGlobalLock`
3. **Handler H** 在显示线程上处理延迟操作
4. **动画工作**被分发到动画线程
5. **SurfaceFlinger 事务**可以从任意线程提交（它们是无锁的）

### 22.5.6 窗口表面放置器（Window Surface Placer）

`WindowSurfacePlacer` 负责触发布局传递：

```mermaid
flowchart TD
    Trigger["State change triggers<br/>requestTraversal()"] --> Schedule["Schedule traversal<br/>via Handler"]
    Schedule --> Perform["performSurfacePlacement()"]
    Perform --> Layout["Layout all windows<br/>(compute frames)"]
    Layout --> Place["Place surfaces<br/>(set position, size, Z-order)"]
    Place --> Animate["Start animations<br/>if needed"]
    Animate --> Apply["Apply SurfaceFlinger<br/>transaction"]
    Apply --> Notify["Notify clients of<br/>new frames/configuration"]
```

### 22.5.7 焦点管理

WMS 维护“焦点窗口（focused window）”的概念——即接收键盘输入的窗口。焦点更新通过 `updateFocusedWindowLocked()` 进行：

```mermaid
flowchart TD
    Change["Window added/removed/<br/>visibility changed"] --> UpdateFocus["updateFocusedWindowLocked()"]
    UpdateFocus --> Compute["computeFocusedWindow()<br/>Walk hierarchy top-down"]
    Compute --> Changed{"Focus changed?"}
    Changed -->|No| Done["No-op"]
    Changed -->|Yes| NotifyOld["Notify old focus:<br/>window losing focus"]
    NotifyOld --> SetNew["Set new mCurrentFocus"]
    SetNew --> NotifyNew["Notify new focus:<br/>window gaining focus"]
    NotifyNew --> UpdateInput["Update InputDispatcher<br/>focus window"]
    UpdateInput --> UpdateAMS["Notify AMS of<br/>app focus change"]
    UpdateAMS --> Done2["Done"]
```

焦点计算从上到下遍历窗口层次结构，寻找满足以下条件的第一个窗口：

1. 能够接收焦点（未设置 `FLAG_NOT_FOCUSABLE`）
2. 可见
3. 属于当前用户（或者是系统窗口）

### 22.5.8 优先级转储器（PriorityDumper）

WMS 在三个优先级级别上提供诊断转储：

```java
// line 551
private final PriorityDump.PriorityDumper mPriorityDumper = new PriorityDump.PriorityDumper() {
    @Override
    public void dumpCritical(...) {
        doDump(fd, pw, new String[] {"-a"}, asProto);
    }

    @Override
    public void dumpHigh(...) {
        // Dump visible activities and window clients
        mAtmService.dumpActivity(fd, pw, "all", ...);
        dumpVisibleWindowClients(fd, pw, timeoutMs);
    }

    @Override
    public void dump(...) {
        doDump(fd, pw, args, asProto);
    }
};
```

这种三层方法确保可以快速收集关键诊断数据（用于 ANR 转储），同时完整的转储可用于更深入的调试。

---
## 22.6 Intent 解析与 Activity 启动

### 22.6.1 显式 Intent 与隐式 Intent

当调用 `startActivity()` 时，系统必须确定哪一个 activity 应处理该 intent。这一过程通过 `ResolveInfo` 查找来完成。

**显式 intent** 指定了确切的组件：
```java
// Component is set -- resolution is direct
Intent intent = new Intent(context, DetailActivity.class);
```

**隐式 intent** 描述一项操作，并让系统寻找匹配：
```java
// No component -- PackageManager resolves
Intent intent = new Intent(Intent.ACTION_VIEW, uri);
```

### 22.6.2 解析流水线（Resolution Pipeline）

```mermaid
sequenceDiagram
    participant AS as ActivityStarter
    participant Req as Request
    participant ATS as ActivityTaskSupervisor
    participant PMS as PackageManagerService
    participant Resolver as IntentResolver

    AS->>Req: resolveActivity(mSupervisor)
    Req->>ATS: resolveIntent(intent, resolvedType, userId, flags)
    ATS->>PMS: PackageManagerInternal.resolveIntent()
    PMS->>Resolver: queryIntentActivities()

    alt Explicit Intent
        Resolver->>PMS: Look up component directly
        PMS-->>ATS: ResolveInfo (single match)
    else Implicit Intent
        Resolver->>Resolver: Match action, categories, data
        Resolver->>PMS: Return matching list
        alt Single match
            PMS-->>ATS: ResolveInfo (best match)
        else Multiple matches
            PMS-->>ATS: ResolverActivity (chooser)
        else No matches
            PMS-->>ATS: null (ActivityNotFoundException)
        end
    end

    ATS-->>Req: ResolveInfo
    Req->>AS: Set mRequest.activityInfo, mRequest.resolveInfo
```

### 22.6.3 ActivityStarter 流水线阶段

`ActivityStarter`（第 175 行）通过一条定义清晰的流水线处理每一个启动请求：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java, line 175
class ActivityStarter {
    private final ActivityTaskManagerService mService;          // line 194
    private final RootWindowContainer mRootWindowContainer;     // line 195
    private final ActivityTaskSupervisor mSupervisor;           // line 196
    private final ActivityStartInterceptor mInterceptor;        // line 197
    private final ActivityStartController mController;           // line 198
```

`ActivityStarter` 采用**对象池**（pool）模式来避免内存分配：

```java
// line 332
static class DefaultFactory implements Factory {
    private final int MAX_STARTER_COUNT = 3;
    private SynchronizedPool<ActivityStarter> mStarterPool =
            new SynchronizedPool<>(MAX_STARTER_COUNT);

    @Override
    public ActivityStarter obtain() {
        ActivityStarter starter = mStarterPool.acquire();
        if (starter == null) {
            starter = new ActivityStarter(mController, mService, mSupervisor, mInterceptor);
        }
        return starter;
    }
}
```

该对象池最多持有 3 个实例，因为最多同时只能有 3 个处于活跃状态：最近完成的 starter（用于日志记录）、当前的 starter 以及从当前 starter 中产生的重入式 starter。

### 22.6.4 computeLaunchingTaskFlags()

该方法（第 3026 行）通过调整 intent 标志来决定 activity 会落入哪个任务（task）：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java, line 3026
private void computeLaunchingTaskFlags() {
```

实现的关键规则：

1. **无来源 + 无显式任务** —— 强制设置 `FLAG_ACTIVITY_NEW_TASK`：
   ```java
   if (mSourceRecord == null) {
       if ((mLaunchFlags & FLAG_ACTIVITY_NEW_TASK) == 0 && mInTask == null) {
           Slog.w(TAG, "startActivity called from non-Activity context; forcing "
                   + "Intent.FLAG_ACTIVITY_NEW_TASK for: " + mIntent);
           mLaunchFlags |= FLAG_ACTIVITY_NEW_TASK;
       }
   }
   ```

2. **来源为 singleInstance** —— 新的 activity 必须放入自己的任务中：
   ```java
   } else if (mSourceRecord.launchMode == LAUNCH_SINGLE_INSTANCE) {
       mLaunchFlags |= FLAG_ACTIVITY_NEW_TASK;
   }
   ```

3. **目标为 singleInstance/singleTask** —— 始终获得自己的任务：
   ```java
   } else if (isLaunchModeOneOf(LAUNCH_SINGLE_INSTANCE, LAUNCH_SINGLE_TASK)) {
       mLaunchFlags |= FLAG_ACTIVITY_NEW_TASK;
   }
   ```

4. **LAUNCH_ADJACENT** —— 需要同时设置 `NEW_TASK` 和来源记录（source record）。在 Android 17 中，这一分支还遵循一项按任务关闭的规则：即使已设置这些标志，如果来源任务（或其任何祖先任务）设置了 `isLaunchAdjacentDisabled()`，该请求也会被降级：
   ```java
   if ((mLaunchFlags & FLAG_ACTIVITY_LAUNCH_ADJACENT) != 0) {
       final boolean hasNewTaskFlag = (mLaunchFlags & FLAG_ACTIVITY_NEW_TASK) != 0;
       if (!hasNewTaskFlag || mSourceRecord == null) {
           mLaunchFlags &= ~FLAG_ACTIVITY_LAUNCH_ADJACENT;
       }
       if (mSourceRecord != null && mSourceRecord.getTask() != null
               && mSourceRecord.getTask().isLaunchAdjacentDisabled()) {
           mLaunchFlags &= ~FLAG_ACTIVITY_LAUNCH_ADJACENT;
       }
   }
   ```

### 22.6.5 computeTargetTask()

该方法（第 2306 行）确定要复用的现有任务（如果返回 null 则表示创建新任务）：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java, line 2306
private Task computeTargetTask() {
    if (mStartActivity.resultTo == null && mInTask == null && !mAddingToTask
            && (mLaunchFlags & FLAG_ACTIVITY_NEW_TASK) != 0) {
        // A new task should be created instead of using existing one.
        return null;
    } else if (mSourceRecord != null) {
        return mSourceRecord.getTask();        // Same task as caller
    } else if (mInTask != null) {
        // Explicit task specified (from AppTaskImpl)
        if (!mInTask.isAttached()) {
            getOrCreateRootTask(mStartActivity, mLaunchFlags, mInTask, mOptions);
        }
        return mInTask;
    } else {
        // Fallback: use the top task of a new/existing root task
        final Task rootTask = getOrCreateRootTask(mStartActivity, mLaunchFlags,
                null, mOptions);
        final ActivityRecord top = rootTask.getTopNonFinishingActivity();
        if (top != null) {
            return top.getTask();
        } else {
            rootTask.removeIfPossible("computeTargetTask");
        }
    }
    return null;
}
```

决策树：

```mermaid
flowchart TD
    Start["computeTargetTask()"] --> CheckNewTask{"FLAG_ACTIVITY_NEW_TASK<br/>and no resultTo,<br/>no inTask?"}
    CheckNewTask -->|Yes| ReturnNull["return null<br/>(create new task)"]
    CheckNewTask -->|No| CheckSource{"mSourceRecord<br/>!= null?"}
    CheckSource -->|Yes| ReturnSourceTask["return sourceRecord.getTask()<br/>(same task as caller)"]
    CheckSource -->|No| CheckInTask{"mInTask != null?"}
    CheckInTask -->|Yes| ReturnInTask["return mInTask<br/>(explicitly specified task)"]
    CheckInTask -->|No| Fallback["Get or create root task,<br/>use its top activity's task"]
    Fallback --> HasTop{"Top activity<br/>exists?"}
    HasTop -->|Yes| ReturnTop["return top.getTask()"]
    HasTop -->|No| RemoveEmpty["Remove empty root task<br/>return null"]
```

### 22.6.6 启动模式（Launch Modes）详解

启动模式（来自 `AndroidManifest.xml`）从根本上决定了 activity 如何被放置到任务中：

| 启动模式 | 标志 | 行为 |
|-------------|------|----------|
| `standard` | 默认 | 在调用者的任务中创建新实例 |
| `singleTop` | `LAUNCH_SINGLE_TOP` | 如果已位于任务栈顶则复用（调用 `onNewIntent()`） |
| `singleTask` | `LAUNCH_SINGLE_TASK` | 每个任务一个实例；将任务带到前台 |
| `singleInstance` | `LAUNCH_SINGLE_INSTANCE` | 在自己独占的任务中只有一个实例 |
| `singleInstancePerTask` | `LAUNCH_SINGLE_INSTANCE_PER_TASK` | 每个任务允许一个实例，但可以有多个任务 |

```mermaid
graph TB
    subgraph "standard"
        S_T1["Task"]
        S_A["Activity A"]
        S_B["Activity B"]
        S_A2["Activity A (new)"]
        S_T1 --> S_A
        S_A --> S_B
        S_B --> S_A2
    end

    subgraph "singleTop"
        ST_T1["Task"]
        ST_A["Activity A"]
        ST_B["Activity B &#9888;"]
        ST_T1 --> ST_A
        ST_A --> ST_B
        ST_B -.->|"if B at top:<br/>onNewIntent()"| ST_B
    end

    subgraph "singleTask"
        STK_T1["Task"]
        STK_A["Activity A &#9888;"]
        STK_B["Activity B"]
        STK_T1 --> STK_A
        STK_A --> STK_B
        STK_A -.->|"clear above,<br/>onNewIntent()"| STK_A
    end

    subgraph "singleInstance"
        SI_T1["Task 1"]
        SI_A["Activity A"]
        SI_T2["Task 2 (exclusive)"]
        SI_B["Activity B"]
        SI_T1 --> SI_A
        SI_T2 --> SI_B
    end
```

### 22.6.7 后台 Activity 启动（Background Activity Launch，BAL）限制

从 Android 10 开始，应用不能从后台启动 activity，除非满足特定的条件。`BackgroundActivityStartController` 评估 `BalVerdict`：

```java
// ActivityStarter.java, line 213
@VisibleForTesting(visibility = VisibleForTesting.Visibility.PRIVATE)
BalVerdict mBalVerdict;
```

BAL 检查发生在 `isAllowedToStart()` 中（第 2359 行）：

```java
boolean blockBalInTask = (newTask
        || !targetTask.isUidPresent(mCallingUid)
        || (LAUNCH_SINGLE_INSTANCE == mLaunchMode
            && targetTask.inPinnedWindowingMode()));

if (mBalVerdict.blocks() && blockBalInTask
        && handleBackgroundActivityAbort(r)) {
    Slog.e(TAG, "Abort background activity starts from " + mCallingUid);
    return START_ABORTED;
}
```

在以下情况中允许 BAL：

- 调用应用拥有可见窗口
- 调用应用有待处理的 activity 结果
- 调用应用最近曾拥有可见的 activity
- 调用应用被系统服务以 `BIND_ALLOW_BACKGROUND_ACTIVITY_STARTS` 绑定
- 调用方是设备所有者（device owner）或个人资料所有者（profile owner）
- 调用方持有 `START_ACTIVITIES_FROM_BACKGROUND` 权限

### 22.6.8 Activity 拦截器链（Activity Interceptor Chain）

在 activity 实际启动之前，一系列拦截器可以修改或阻止此次启动：

```java
// ATMS fields (line 528)
private SparseArray<ActivityInterceptorCallback> mActivityInterceptorCallbacks =
        new SparseArray<>();
```

拦截器的顺序通过范围值来定义：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityInterceptorCallback.java
// SYSTEM_FIRST_ORDERED_ID (0) through SYSTEM_LAST_ORDERED_ID for system
// MAINLINE_FIRST_ORDERED_ID (1000) through MAINLINE_LAST_ORDERED_ID for mainline
```

常见的拦截器包括：

1. **权限审查（Permissions Review）** —— 如果需要，显示运行时权限对话框
2. **已挂起应用（Suspended App）** —— 阻止已挂起应用的启动
3. **确认凭据（Confirm Credentials）** —— 处理工作资料解锁
4. **梦境（Dream）** —— 处理在屏保/梦境状态下启动
5. **有害应用警告（Harmful App Warning）** —— 对侧载应用显示警告

### 22.6.9 任务权重限制（Task Weight Limit）

一项重要的安全机制阻止应用在单个任务中创建过多 activity：

```java
// ActivityStarter.java, line 188
private static final long MAX_TASK_WEIGHT_FOR_ADDING_ACTIVITY = 300;

// in startActivityInner() (around line 2059)
if (targetTask != null) {
    if (targetTask.getTreeWeight() > MAX_TASK_WEIGHT_FOR_ADDING_ACTIVITY) {
        Slog.e(TAG, "Remove " + targetTask + " because it has contained too many"
                + " activities or windows (abort starting " + r
                + " from uid=" + mCallingUid);
        targetTask.removeImmediately("bulky-task");
        return START_ABORTED;
    }
}
```

“树权重”计算任务层级结构中所有 activity 和窗口的总数。如果超过 300，整个任务将被强制移除。这可以防止恶意或存在缺陷的应用耗尽系统资源（特别是 SurfaceFlinger 的图层资源）。

---
## 22.7 进程管理（Process Management）

### 22.7.1 进程状态控制器（Android 17）

Android 17 将 OOM 调整机制从 `am` 包中剥离，放入了一个新的子包 `com.android.server.am.psc`（进程状态控制器）。这是自 AMS/ATMS 拆分以来进程管理最大的一次结构性变化。该包的 README 明确阐述了其目标：隔离 OOM 调整器逻辑，提供清晰的 `ProcessStateController` 接口，并集中管理所有影响 OOM 调整的进程状态。

```
frameworks/base/services/core/java/com/android/server/am/psc/
    ProcessStateController.java   -- public entry point (builder + sessions)
    OomAdjuster.java              -- abstract OOM adjuster (line 190)
    OomAdjusterImpl.java          -- graph-based implementation (line 125)
    Constants.java                -- OOM adj + scheduling-group constants
    ProcessNode.java              -- a process in the importance graph
    ProcessEdge.java / GraphEdge  -- service/provider binding edges
    CapabilityController.java     -- propagates capabilities across edges
    ProcessRecordInternal.java    -- per-process state owned by psc
    ...
```

AMS 不再直接构建 `OomAdjuster`，而是构建一个 `ProcessStateController` 并从中获取调整器：

```java
// ActivityManagerService.java, lines 2600-2605
mProcessStateController = new ProcessStateController
        .Builder(mProcessList, activeUids, oomConstants, new OomAdjusterCallback())
        .setHandlerThread(handlerThread)
        .setHostingTypeProvider(this)
        .build();
mOomAdjuster = mProcessStateController.getOomAdjuster();
```

`ProcessStateController` 提供了一个 *会话* API 用于批量更新（`startBatchSession()`、`startServiceBatchSession()`）以及更新入口点（`runUpdate()`、`runPendingUpdate()`、`runFullUpdate()`、`runFollowUpUpdate()`）。此前直接调用 `OomAdjuster` 的调用方现在都通过控制器进行操作，控制器负责保持进程状态的簿记一致。该包仍在逐步落地过程中（由 AOSP 团队内部跟踪），因此部分逻辑仍然存在于传统的 `am` 类中，但常量、调整器以及新的图模型已明确归属到 `psc` 包内。

### 22.7.2 OOM 调整值

OOM 调整（oom_adj）值决定了低内存终止守护进程（Low Memory Killer Daemon，LMKD）终止进程的激进程度。值越低优先级越高。在 Android 17 中，这些常量从 `ProcessList` 迁移到了 `com.android.server.am.psc.Constants`：

```java
// frameworks/base/services/core/java/com/android/server/am/psc/Constants.java
public static final int SYSTEM_ADJ = -900;                       // line 173 - System process
public static final int PERSISTENT_PROC_ADJ = -800;              // line 170 - Persistent services
public static final int PERSISTENT_SERVICE_ADJ = -700;           // line 166 - Persistent bindings
public static final int FOREGROUND_APP_ADJ = 0;                  // line 162 - Current foreground app
public static final int PERCEPTIBLE_RECENT_FOREGROUND_APP_ADJ = 50;  // line 158 - Recently top, now FGS
public static final int VISIBLE_APP_ADJ = 100;                   // line 147 - Visible but not foreground
public static final int PERCEPTIBLE_APP_ADJ = 200;               // line 139 - Perceptible (e.g. BG music)
public static final int PERCEPTIBLE_MEDIUM_APP_ADJ = 225;        // line 134 - Perceptible medium
public static final int PERCEPTIBLE_LOW_APP_ADJ = 250;           // line 129 - Perceptible low
public static final int BACKUP_APP_ADJ = 300;                    // line 125 - Backup in progress
public static final int HEAVY_WEIGHT_APP_ADJ = 400;              // line 121 - Heavy-weight app
public static final int SERVICE_ADJ = 500;                       // line 116 - Background service
public static final int HOME_APP_ADJ = 600;                      // line 112 - Home app
public static final int PREVIOUS_APP_ADJ = 700;                  // line 102 - Previous app (quick switch)
public static final int SERVICE_B_ADJ = 800;                     // line 90  - Old service (B list)
public static final int CACHED_APP_MIN_ADJ = 900;                // line 77  - Cached app (invisible)
public static final int CACHED_APP_MAX_ADJ = 999;                // line 76
```

`ProcessList` 仍然导入这些常量（例如 `import static com.android.server.am.psc.Constants.CACHED_APP_MAX_ADJ;`）并在 `dumpsys activity oom` 中打印它们，但事实标准现在位于 `psc` 包中。

这形成了一个优先级阶梯：

```mermaid
graph LR
    subgraph "Process Priority (OOM adj)"
        direction TB
        SYS["-900: SYSTEM<br/>Never killed"]
        PERS["-800: PERSISTENT<br/>Telephony, etc."]
        PERSVC["-700: PERSISTENT_SERVICE"]
        FG["0: FOREGROUND<br/>Current top app"]
        PERC_R["50: RECENT FG"]
        VIS["100: VISIBLE<br/>Behind dialog"]
        PERC["200: PERCEPTIBLE<br/>BG music"]
        PERC_M["225: PERCEPTIBLE_MED"]
        PERC_L["250: PERCEPTIBLE_LOW"]
        BACKUP["300: BACKUP"]
        HEAVY["400: HEAVY_WEIGHT"]
        SVC["500: SERVICE"]
        HOME["600: HOME"]
        PREV["700: PREVIOUS"]
        SVC_B["800: SERVICE_B"]
        CACHED["900-999: CACHED<br/>First to be killed"]

        SYS ~~~ PERS
        PERS ~~~ PERSVC
        PERSVC ~~~ FG
        FG ~~~ PERC_R
        PERC_R ~~~ VIS
        VIS ~~~ PERC
        PERC ~~~ PERC_M
        PERC_M ~~~ PERC_L
        PERC_L ~~~ BACKUP
        BACKUP ~~~ HEAVY
        HEAVY ~~~ SVC
        SVC ~~~ HOME
        HOME ~~~ PREV
        PREV ~~~ SVC_B
        SVC_B ~~~ CACHED
    end

    style SYS fill:#c8e6c9
    style PERS fill:#c8e6c9
    style FG fill:#e8f5e9
    style VIS fill:#fff9c4
    style CACHED fill:#ffcdd2
```

### 22.7.3 调度组

除了 OOM adj 之外，进程还会被分配影响 CPU 分配的调度组。这些常量与 OOM adj 值一起迁移到了 `psc/Constants.java`：

```java
// frameworks/base/services/core/java/com/android/server/am/psc/Constants.java, lines 192-206
public static final int SCHED_GROUP_UNDEFINED = Integer.MIN_VALUE;
public static final int SCHED_GROUP_BACKGROUND = 0;
static final int SCHED_GROUP_RESTRICTED = 1;
public static final int SCHED_GROUP_DEFAULT = 2;
public static final int SCHED_GROUP_TOP_APP = 3;
public static final int SCHED_GROUP_TOP_APP_BOUND = 4;
public static final int SCHED_GROUP_FOREGROUND_WINDOW = 5;
```

调度组直接映射到 Linux cgroup 设置：

- `SCHED_GROUP_BACKGROUND` -> `background` cgroup（受限 CPU）
- `SCHED_GROUP_DEFAULT` -> `foreground` cgroup（正常 CPU）
- `SCHED_GROUP_TOP_APP` -> `top-app` cgroup（优先 CPU，可能采用 FIFO 调度）

### 22.7.4 ProcessRecord 结构

每个正在运行的进程都由一个 `ProcessRecord` 进行跟踪：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessRecord.java, line 91
class ProcessRecord extends ProcessRecordInternal implements WindowProcessListener,
        ... {
    final ActivityManagerService mService;       // where we came from
    volatile ApplicationInfo info;               // first app in the process
    final ProcessInfo processInfo;               // process-specific manifest info
    final boolean appZygote;                     // forked from the app zygote

    private UidRecord mUidRecord;
    private final PackageList mPkgList;
```

请注意，`ProcessRecordInternal` 本身就是 Android 17 `psc` 重构的一部分——它位于 `com.android.server.am.psc` 中，并被导入到 `ProcessRecord` 中（`import com.android.server.am.psc.ProcessRecordInternal;`）。它持有 OOM 调整器在遍历重要性图时读取的进程状态。

ProcessRecord 的字段跟踪以下内容：

- **标识**：UID、PID、进程名、应用信息
- **状态**：当前进程状态、OOM adj、调度组
- **组件**：正在运行的 Activity、Service、Provider、Receiver
- **资源使用**：CPU 时间、内存、电量消耗
- **生命周期**：启动时间、死亡回调、崩溃历史

### 22.7.5 通过 Zygote 启动进程

当需要在尚不存在的进程中启动新的 Activity 时，系统会从 Zygote fork 该进程。流程经过 `ProcessList.startProcess()`：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java, line 2505
private Process.ProcessStartResult startProcess(HostingRecord hostingRecord,
        String entryPoint, ProcessRecord app, int uid, int[] gids,
        int runtimeFlags, int zygotePolicyFlags, int mountExternal,
        String seInfo, String requiredAbi, String instructionSet,
        String invokeWith, long startTime) {
```

```mermaid
sequenceDiagram
    participant ATMS
    participant AMS
    participant PL as ProcessList
    participant Zygote as Zygote Process
    participant New as New App Process

    ATMS->>AMS: startProcessAsync(processName, info, ...)
    AMS->>PL: startProcessLocked(app, hostingRecord, ...)
    Note over PL: Prepare process parameters<br/>GIDs, runtime flags,<br/>SE Linux info

    PL->>PL: startProcessLocked()<br/>(second overload)
    Note over PL: Choose Zygote type:<br/>- Regular Zygote<br/>- WebView Zygote<br/>- App Zygote

    PL->>PL: startProcess()
    Note over PL: Trace.traceBegin("Start proc")

    alt Regular Zygote
        PL->>Zygote: Process.start()<br/>via ZygoteProcess.start()
        Note over Zygote: fork() + specialize
    else App Zygote
        PL->>Zygote: appZygote.startProcess()
        Note over Zygote: fork() from app zygote
    else WebView Zygote
        PL->>Zygote: Process.startWebView()
    end

    Zygote->>New: Fork child process
    New->>New: ActivityThread.main()
    New->>AMS: attachApplication(IApplicationThread)
    AMS->>AMS: bindApplication()
    AMS->>ATMS: attachApplication(app)
    ATMS->>ATMS: Schedule pending activities<br/>for this process
    ATMS->>New: scheduleTransaction(LaunchActivityItem)
```

### 22.7.6 Zygote 策略标志

`startProcessLocked()` 方法使用策略标志向 Zygote 提示进程的优先级：

```java
// Referenced from ActivityManagerService.java imports
static final int ZYGOTE_POLICY_FLAG_EMPTY = 0;
static final int ZYGOTE_POLICY_FLAG_LATENCY_SENSITIVE = 1;   // Top app
static final int ZYGOTE_POLICY_FLAG_SYSTEM_PROCESS = 2;      // System server
static final int ZYGOTE_POLICY_FLAG_BATCH_LAUNCH = 4;        // Boot-time batch
```

在启动前台应用进程时，会使用 `ZYGOTE_POLICY_FLAG_LATENCY_SENSITIVE` 标志来指示该 fork 操作应被优先处理。

### 22.7.7 ProcessList 与 LMKD 通信

ProcessList 通过本地套接字使用二进制协议与低内存终止守护进程进行通信：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java, lines 297-308
static final byte LMK_TARGET = 0;          // Set kill thresholds
static final byte LMK_PROCPRIO = 1;        // Set process priority
static final byte LMK_PROCREMOVE = 2;      // Process removed
static final byte LMK_PROCPURGE = 3;       // Purge all entries
static final byte LMK_GETKILLCNT = 4;      // Get kill count
static final byte LMK_SUBSCRIBE = 5;       // Subscribe to events
static final byte LMK_PROCKILL = 6;        // Kill notification (unsolicited)
static final byte LMK_UPDATE_PROPS = 7;    // Update properties
static final byte LMK_KILL_OCCURRED = 8;   // Kill event to subscribers
static final byte LMK_START_MONITORING = 9; // Start delayed monitoring
static final byte LMK_BOOT_COMPLETED = 10; // Boot completion signal
static final byte LMK_PROCS_PRIO = 11;     // Batch priority update
```

当 OOM adj 发生变化时，ProcessList 会向 LMKD 发送 `LMK_PROCPRIO` 命令，LMKD 将这些值写入 `/proc/<pid>/oom_score_adj`。当内存不足时，LMKD 会首先终止 `oom_score_adj` 值最高的进程。

### 22.7.8 OomAdjuster 与重要性图

在 Android 17 中，`OomAdjuster` 是 `psc` 包中的一个抽象类，具体逻辑位于 `OomAdjusterImpl` 中：

```java
// frameworks/base/services/core/java/com/android/server/am/psc/OomAdjuster.java, line 190
public abstract class OomAdjuster {

// frameworks/base/services/core/java/com/android/server/am/psc/OomAdjusterImpl.java, line 125
public class OomAdjusterImpl extends OomAdjuster {
```

该实现将系统建模为一个 **重要性图**：每个进程都是一个 `ProcessNode`（嵌入在其 `ProcessRecordInternal` 中），服务或 Provider 绑定是连接客户端节点与服务器节点的 `ProcessEdge` 对象。`CapabilityController` 遍历这些边，将能力和重要性从客户端传播到它们所绑定的进程。核心的逐进程计算是 `OomAdjusterImpl.computeOomAdjLSP()`，从 `performUpdateOomAdjLSP()` 调用。

计算过程考虑以下因素：

1. **顶部 Activity** -- 运行最上层可见 Activity 的进程获得 `FOREGROUND_APP_ADJ`。
2. **可见 Activity** -- 具有可见但非顶部 Activity 的进程获得 `VISIBLE_APP_ADJ`。
3. **服务绑定** -- 客户端重要性会传播到服务进程。
4. **前台服务** -- 获得 `PERCEPTIBLE_APP_ADJ` 或类似的值。
5. **最近使用** -- 上一个应用获得 `PREVIOUS_APP_ADJ`。
6. **Home 应用** -- 获得 `HOME_APP_ADJ`（特殊保护）。
7. **缓存** -- 其余全部落入缓存范围（900-999）。

```mermaid
flowchart TD
    Start["computeOomAdjLSP()"] --> IsTop{"Running top<br/>activity?"}
    IsTop -->|Yes| TopAdj["adj = FOREGROUND_APP_ADJ (0)"]
    IsTop -->|No| IsVisible{"Has visible<br/>activity?"}
    IsVisible -->|Yes| VisAdj["adj = VISIBLE_APP_ADJ (100)"]
    IsVisible -->|No| HasFGS{"Has foreground<br/>service?"}
    HasFGS -->|Yes| FGSAdj["adj = PERCEPTIBLE_APP_ADJ (200)"]
    HasFGS -->|No| IsPrev{"Is previous<br/>app?"}
    IsPrev -->|Yes| PrevAdj["adj = PREVIOUS_APP_ADJ (700)"]
    IsPrev -->|No| IsHome{"Is home<br/>app?"}
    IsHome -->|Yes| HomeAdj["adj = HOME_APP_ADJ (600)"]
    IsHome -->|No| HasService{"Has running<br/>service?"}
    HasService -->|Yes| SvcAdj["adj = SERVICE_ADJ (500)"]
    HasService -->|No| CachedAdj["adj = CACHED_APP_MIN_ADJ (900)<br/>to CACHED_APP_MAX_ADJ (999)"]

    TopAdj --> PropBindings["Propagate through<br/>service bindings"]
    VisAdj --> PropBindings
    FGSAdj --> PropBindings
    PrevAdj --> PropBindings
    HomeAdj --> PropBindings
    SvcAdj --> PropBindings
    CachedAdj --> PropBindings

    PropBindings --> SetSchedGroup["Assign scheduling group"]
    SetSchedGroup --> NotifyLMKD["Notify LMKD<br/>(if adj changed)"]
```

### 22.7.9 进程状态

除了 OOM adj 以外，每个进程还有一个“进程状态”，通过 `ActivityManager.RunningAppProcessInfo` 报告给应用：

```java
// From ActivityManager.java (not in our files, but referenced)
PROCESS_STATE_TOP = 2;                    // Running the foreground activity
PROCESS_STATE_BOUND_TOP = 3;              // Bound to a top app
PROCESS_STATE_FOREGROUND_SERVICE = 4;     // Running a foreground service
PROCESS_STATE_BOUND_FOREGROUND_SERVICE = 5;
PROCESS_STATE_IMPORTANT_FOREGROUND = 6;   // Important foreground work
PROCESS_STATE_IMPORTANT_BACKGROUND = 7;   // Important background work
PROCESS_STATE_TRANSIENT_BACKGROUND = 8;   // Transient background
PROCESS_STATE_BACKUP = 9;                 // Backup operation
PROCESS_STATE_SERVICE = 10;               // Running a service
PROCESS_STATE_RECEIVER = 11;              // Executing a broadcast receiver
PROCESS_STATE_TOP_SLEEPING = 12;          // Top app while screen off
PROCESS_STATE_HEAVY_WEIGHT = 13;          // Heavy-weight process
PROCESS_STATE_HOME = 14;                  // Home process
PROCESS_STATE_LAST_ACTIVITY = 15;         // Has a recently-used activity
PROCESS_STATE_CACHED_ACTIVITY = 16;       // Cached with activity
PROCESS_STATE_CACHED_ACTIVITY_CLIENT = 17;
PROCESS_STATE_CACHED_RECENT = 18;         // Cached, in recents
PROCESS_STATE_CACHED_EMPTY = 19;          // Cached, no content
```

### 22.7.10 CachedAppOptimizer（冻结器）

现代 Android（11 及以上版本）使用 CachedAppOptimizer 来冻结已缓存的进程：

```java
// ActivityManagerService.java, line 740
private CachedAppOptimizer mCachedAppOptimizer;
```

当进程变为缓存状态时，优化器可以：

1. **压缩** 其内存（使用 `process_madvise` 进行 RSS 压缩）。
2. **冻结** 进程（使用 cgroup freezer v2，停止所有线程）。
3. **解冻** 进程（例如在收到广播、服务绑定等需要时）。

这通过阻止缓存应用消耗 CPU 周期，显著降低了功耗。

### 22.7.11 进程 LRU 列表

AMS 维护一个包含所有进程的最近最少使用（Least Recently Used，LRU）列表。当系统需要决定终止哪些进程时会使用该列表。

LRU 列表分为以下几个部分：

1. **Activity** -- 具有 Activity 的进程（列表前端 = 最近使用）。
2. **Service** -- 正在运行服务的进程。
3. **其他** -- 其余所有进程（列表后端 = 最早使用）。

```mermaid
graph LR
    subgraph "LRU List (most recent -> least recent)"
        direction LR
        A1["Process A<br/>(top activity)"]
        A2["Process B<br/>(visible activity)"]
        S1["Process C<br/>(running service)"]
        S2["Process D<br/>(bound service)"]
        O1["Process E<br/>(cached)"]
        O2["Process F<br/>(empty)"]

        A1 --> A2 --> S1 --> S2 --> O1 --> O2
    end

    style A1 fill:#c8e6c9
    style A2 fill:#e8f5e9
    style S1 fill:#fff9c4
    style S2 fill:#fff9c4
    style O1 fill:#ffcdd2
    style O2 fill:#ffcdd2
```

---
## 22.8 深入探究：`setState()` 方法与状态转换

理解 `ActivityRecord.setState()` 的工作原理至关重要，因为每一次生命周期转换都经过它。

### 22.8.1 `setState()` 的实现

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java, line 5732
void setState(State state, String reason) {
    ProtoLog.v(WM_DEBUG_STATES, "State movement: %s from:%s to:%s reason:%s",
            this, mState, state, reason);

    if (state == mState) {
        ProtoLog.v(WM_DEBUG_STATES, "State unchanged from:%s", state);
        return;
    }

    final State prevState = mState;
    mState = state;

    final TaskFragment taskFragment = getTaskFragment();
    if (taskFragment != null) {
        taskFragment.onActivityStateChanged(this, state, reason);
    }
    // ...
```

在更新状态后，该方法会执行以下关键操作：

1. **通知 TaskFragment（任务片段）** —— 包含该记录的任务片段需要了解状态变化，以管理自身的可见性和生命周期。

2. **更新服务连接可见性** —— 通过 `updateVisibleForServiceConnection()` 实现。

3. **触发进程状态重新计算** —— 通过 `mTaskSupervisor.onProcessActivityStateChanged(app, false)` 实现。

4. **与状态相关的副作用**（`switch (state)` 代码块）：

```java
switch (state) {
    case RESUMED:
        mAtmService.updateBatteryStats(this, true);
        mAtmService.updateActivityUsageStats(this, Event.ACTIVITY_RESUMED);
        // Fall through to STARTED
    case STARTED:
        // Update process info to foreground
        if (app != null) {
            app.updateProcessInfo(false, true, true, true);
        }
        mAtmService.mH.post(this::notifyActivityStartedToContentCaptureService);
        break;
    case PAUSED:
        mAtmService.updateBatteryStats(this, false);
        mAtmService.updateActivityUsageStats(this, Event.ACTIVITY_PAUSED);
        break;
    case STOPPING:
        // An activity can be STOPPED directly from RESUMED; record the PAUSED
        // usage in that case since it is conceptually cycled through PAUSED.
        if (prevState == RESUMED) {
            mAtmService.updateBatteryStats(this, false);
            mAtmService.updateActivityUsageStats(this, Event.ACTIVITY_PAUSED);
        }
        break;
    case STOPPED:
        mAtmService.updateActivityUsageStats(this, Event.ACTIVITY_STOPPED);
        // Remove from unknown app visibility controller
        break;
    case DESTROYED:
        if (app != null && (mVisible || mVisibleRequested)) {
            mAtmService.updateBatteryStats(this, false);
        }
        mAtmService.updateActivityUsageStats(this, Event.ACTIVITY_DESTROYED);
        break;
}
```

### 22.8.2 状态转换的触发条件

每次状态转换都由特定事件触发：

```mermaid
graph TD
    subgraph "Transition Triggers"
        T1["INITIALIZING -> STARTED<br/>Trigger: realStartActivityLocked()"]
        T2["STARTED -> RESUMED<br/>Trigger: completeResumeLocked()"]
        T3["RESUMED -> PAUSING<br/>Trigger: startPausingLocked()"]
        T4["PAUSING -> PAUSED<br/>Trigger: completePauseLocked()"]
        T5["PAUSED -> STOPPING<br/>Trigger: stopIfPossible()"]
        T6["STOPPING -> STOPPED<br/>Trigger: activityStopped()"]
        T7["* -> FINISHING<br/>Trigger: finishActivityLocked()"]
        T8["FINISHING -> DESTROYING<br/>Trigger: destroyIfPossible()"]
        T9["DESTROYING -> DESTROYED<br/>Trigger: destroyed()"]
    end
```

### 22.8.3 电池与使用统计数据集成

注意 `setState()` 如何在每一次 `RESUMED` / `PAUSED` 转换时更新电池统计数据。这就是 Android 为每个活动追踪应用功耗的方式。在 `RESUMED` 时调用 `updateBatteryStats(this, true)` 标记前台使用的开始，而在 `PAUSED` 时调用 `updateBatteryStats(this, false)` 则标记结束。

类似地，`updateActivityUsageStats()` 向 `UsageStatsManager` 提供数据，应用可以查询这些数据来了解使用模式。
## 22.9 高级：resumeTopActivity 流水线

### 22.9.1 递归恢复模式

恢复 Activity 是框架中最复杂的操作之一。入口点是 `Task.resumeTopActivityUncheckedLocked()`：

```java
@GuardedBy("mLock")
boolean resumeTopActivityUncheckedLocked(ActivityRecord prev, ActivityOptions opts,
        boolean deferPause) {
    if (mInResumeTopActivity) {
        // Don't even start recursing.
        return false;
    }
    // 记录是否已处于恢复流程中，防止递归重入
    mInResumeTopActivity = true;
    try {
        return resumeTopActivityInnerLocked(prev, opts, deferPause);
    } finally {
        mInResumeTopActivity = false;
    }
}
```

该方法具有重入保护：

```java
if (mInResumeTopActivity) {
    return false;
}
```

流程沿着任务层次向下：

```mermaid
sequenceDiagram
    participant Task
    participant ChildTask
    participant Activity

    Task->>Task: resumeTopActivityUncheckedLocked()
    Task->>Task: resumeTopActivityInnerLocked()
    alt 当前是任务容器
        Task->>ChildTask: resumeTopActivityUncheckedLocked()
        ChildTask-->>Task: 恢复完成
    else 当前是叶子 Activity
        Task->>Activity: ActivityStackSupervisor.resumeFocusedStackTopActivities()
    end
```

### 22.9.2 先暂停后恢复协议

在新的 Activity 可以恢复之前，当前已恢复的 Activity 必须暂停。这就是“先暂停后恢复（pause-before-resume）”协议：

```mermaid
sequenceDiagram
    participant ATM as ActivityTaskManagerService
    participant Current as 当前 Activity
    participant New as 新 Activity

    Note over ATM: 启动恢复流程
    ATM->>Current: schedulePauseActivity()
    Current-->>ATM: activityPaused() (binder)
    Note over ATM: 暂停确认 >= START_RESUME
    ATM->>New: startSpecificActivity()
    New->>New: onCreate() + onResume()
    New-->>ATM: 空闲（idle）
```

暂停超时至关重要：如果旧 Activity 在 `PAUSE_TIMEOUT`（500ms）内未响应 `activityPaused()`，框架会强制完成暂停并继续。这可以防止卡住的应用阻塞所有任务切换。

### 22.9.3 空闲超时

Activity 启动后，框架会等待其报告空闲。`ActivityTaskSupervisor` 管理此过程：

```java
static final int IDLE_TIMEOUT = 10 * 1000; // 10 秒

void scheduleIdleTimeoutLocked(ActivityRecord next) {
    Message msg = mHandler.obtainMessage(IDLE_TIMEOUT_MSG);
    msg.obj = next;
    mHandler.sendMessageDelayed(msg, IDLE_TIMEOUT);
}
```

如果 Activity 在 10 秒内未报告空闲，框架会继续执行，不再等待。这个空闲超时（idle timeout）是一个安全网，防止行为异常的应用永久阻塞 Activity 生命周期。
## 22.10 高级：recycleTask() 与 Intent 标志处理

### 22.10.1 recycleTask() 逻辑

当 `startActivityInner()` 找到一个已存在的任务进行重用（通过 `resolveReusableTask()` 或 `computeTargetTask()`）时，它会调用 `recycleTask()`：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java, line 2511
int recycleTask(Task targetTask, ActivityRecord targetTaskTop, Task reusedTask,
        NeededUriGrants intentGrants) {
    // Should not recycle task from a different user
    if (targetTask.mUserId != mStartActivity.mUserId) {
        mTargetRootTask = targetTask.getRootTask();
        mAddingToTask = true;
        return START_SUCCESS;
    }

    if (reusedTask != null) {
        if (targetTask.intent == null) {
            // Assign base intent from affinity-based movement
            targetTask.setIntent(mStartActivity);
        }
        // Handle FLAG_ACTIVITY_TASK_ON_HOME
    }
```

`recycleTask()` 中的关键操作：

1. **用户检查** -- 拒绝跨用户任务重用
2. **Intent 赋值** -- 如果任务因相似性（affinity）被移动，设置任务的基 Intent
3. **电源模式** -- 为本次启动开启电源模式
4. **目标根任务** -- 在层次结构中定位该任务
5. **`START_FLAG_ONLY_IF_NEEDED`** -- 如果 Activity 已在顶部则短路
6. **标志遵从** -- 处理 `CLEAR_TOP`、`SINGLE_TOP` 等标志
7. **启动窗口** -- 如果任务移到前台则显示闪屏
8. **屏保消失** -- 如果启动时屏幕处于屏保状态则唤醒屏幕

返回值表示发生的情况：

```java
return mMovedToFront ? START_TASK_TO_FRONT : START_DELIVERED_TO_TOP;
```

### 22.10.2 标志处理：CLEAR_TOP 和 SINGLE_TOP

`complyActivityFlags()` 方法处理丰富的 Intent 标志集合。最常见的组合：

| 标志 | 效果 |
|-------|--------|
| `NEW_TASK` | 创建或查找具有匹配相似性（affinity）的任务 |
| `NEW_TASK + CLEAR_TASK` | 清空任务并全新启动 |
| `NEW_TASK + CLEAR_TOP` | 移除目标 Activity 之上所有内容 |
| `SINGLE_TOP` | 如果已在顶部则重用，调用 onNewIntent() |
| `REORDER_TO_FRONT` | 将现有 Activity 移动到任务顶部 |
| `NEW_DOCUMENT` | 创建一个新的文档任务（多实例） |
| `MULTIPLE_TASK` | 总是创建一个新任务（与 NEW_TASK 配合） |
| `LAUNCH_ADJACENT` | 在相邻的分屏窗口中启动 |
| `NO_ANIMATION` | 禁止转场动画 |

### 22.10.3 deliverNewIntent 机制

当现有 Activity 收到一个新 Intent（例如 singleTop 或 singleTask 的重新传递）时，框架使用 `deliverNewIntentLocked()`（`ActivityRecord.java`，第 5082 行）：

```mermaid
sequenceDiagram
    participant AS as ActivityStarter
    participant AR as ActivityRecord
    participant CLM as ClientLifecycleManager
    participant App as App Process

    AS->>AR: deliverNewIntentLocked(callingUid, intent, intentGrants, ...)
    AR->>AR: Grant URI permissions from intent
    alt RESUMED, PAUSED, or top while sleeping (and attached)
        AR->>CLM: scheduleTransactionItem(NewIntentItem)
        CLM->>App: schedule(ClientTransaction)
        App->>App: Activity.onNewIntent(intent)
    else Not currently visible
        AR->>AR: addNewIntentLocked(intent) -- queued for next resume
    end
```

在 Android 17 中，仅当 Activity 处于 `RESUMED`、`PAUSED` 状态，或者是锁屏背后的顶部 Activity，且已附加到进程时，该方法才会立即传递 Intent（将其包装在 `NewIntentItem` 事务中）。否则，Intent 会通过 `addNewIntentLocked()` 排队，并在 Activity 下次恢复时传递。`NewIntentItem` 携带一个 `resume` 标志，以便客户端仅在之前已恢复的情况下才返回到 `RESUMED` 状态，从而避免产生多余的异常生命周期回调。

---
## 22.11 高级主题：多窗口与 TaskFragment 架构

### 22.11.1 TaskFragment：嵌入容器

现代 Android 支持 activity 嵌入（activity embedding），允许在单个任务（task）中并排显示多个 activity。这一机制由 `TaskFragment` 管理：

```java
// frameworks/base/services/core/java/com/android/server/wm/TaskFragment.java, line 123
class TaskFragment extends WindowContainer<WindowContainer> {
```

`TaskFragment` 在层次结构中位于 `Task` 和 `ActivityRecord` 之间。一个 `Task` 可包含多个 `TaskFragment` 对象，每个承载一个或多个 activity：

```mermaid
graph TB
    Task["Task"]
    TF1["TaskFragment (Left)"]
    TF2["TaskFragment (Right)"]
    Task --> TF1
    Task --> TF2
    AR1["ActivityRecord A"]
    AR2["ActivityRecord B"]
    TF1 --> AR1
    TF2 --> AR2
```

### 22.11.2 TaskFragmentOrganizer

第三方库（如 AndroidX Activity Embedding 库）通过 `TaskFragmentOrganizer` API 与框架交互。这使应用能够：

1. 在其任务中创建 `TaskFragment` 容器
2. 指定如何将 activity 分配到各个 fragment
3. 定义分割比例与布局规则
4. 处理嵌入布局中的配置变更

```mermaid
sequenceDiagram
    participant App as App (Jetpack Library)
    participant TFO as TaskFragmentOrganizer
    participant WME as WindowOrganizerController
    participant Task as Task

    App->>TFO: registerOrganizer()
    TFO->>WME: Register via Binder
    App->>TFO: createTaskFragment(token, ...)
    TFO->>WME: applyTransaction(WindowContainerTransaction)
    WME->>Task: Create TaskFragment as child
    App->>TFO: startActivityInTaskFragment(tf, intent)
    TFO->>WME: OP_TYPE_START_ACTIVITY_IN_TASK_FRAGMENT
    WME->>Task: Start activity in specified TaskFragment
```

### 22.11.3 嵌入检查结果

在某个 TaskFragment 中启动 activity 时，系统会检查兼容性：

```java
// TaskFragment.java, lines 155-175
static final int EMBEDDING_ALLOWED = 0;
static final int EMBEDDING_DISALLOWED_UNTRUSTED_HOST = 1;
static final int EMBEDDING_DISALLOWED_MIN_DIMENSION_VIOLATION = 2;
static final int EMBEDDING_DISALLOWED_NEW_TASK = 3;
```

这些检查可防止：

- 不受信任的应用嵌入明确禁止不受信任嵌入的 activity
- 将 activity 嵌入尺寸小于其最小维度要求的容器
- 需要在新任务中启动的 activity 被错误嵌入

### 22.11.4 分屏与自由窗口

分屏模式（Split‑Screen）通过窗口模式系统实现：

```java
// WindowConfiguration windowing modes
WINDOWING_MODE_UNDEFINED = 0;
WINDOWING_MODE_FULLSCREEN = 1;
WINDOWING_MODE_PINNED = 2;         // Picture-in-Picture
WINDOWING_MODE_FREEFORM = 5;       // Desktop-like floating
WINDOWING_MODE_MULTI_WINDOW = 6;   // Generic multi-window
```

每个任务都有一个窗口模式（windowing mode），决定其在屏幕上的布局方式。系统通过 `TaskDisplayArea` 协调这些模式：

```mermaid
graph TB
    TDA["TaskDisplayArea"]

    subgraph "Fullscreen Tasks"
        T1["Task 1 (FULLSCREEN)"]
    end

    subgraph "Split Tasks"
        T2["Task 2 (MULTI_WINDOW)"]
        T3["Task 3 (MULTI_WINDOW)"]
    end

    subgraph "Floating"
        T4["Task 4 (FREEFORM)"]
        T5["Task 5 (PINNED/PiP)"]
    end

    TDA --> T1
    TDA --> T2
    TDA --> T3
    TDA --> T4
    TDA --> T5
```

---
## 22.12 进阶：启动窗口（启动画面）

### 22.12.1 目的与类型

当一个 activity 正在启动但尚未绘制第一帧时，系统可以显示一个“启动窗口”（启动画面），以提供即时的视觉反馈。共有两种类型：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java, lines 400-402
static final int STARTING_WINDOW_TYPE_NONE = 0;
static final int STARTING_WINDOW_TYPE_SNAPSHOT = 1;
static final int STARTING_WINDOW_TYPE_SPLASH_SCREEN = 2;
```

- **SNAPSHOT** -- 使用该 activity 上一次运行时的缓存屏幕截图。这种方式能为任务切换提供最无缝的体验。
- **SPLASH_SCREEN** -- 根据 activity 的主题色和图标显示一个带主题的启动画面。

### 22.12.2 启动窗口流程

```mermaid
sequenceDiagram
    participant AS as ActivityStarter
    participant AR as ActivityRecord
    participant SSC as StartingSurfaceController
    participant Shell as SystemUI/Shell
    participant WMS as WMS

    AS->>AR: showStartingWindow(taskSwitch)
    AR->>AR: Decide: snapshot or splash?
    AR->>SSC: createStartingSurface(activityRecord)

    alt Snapshot available
        SSC->>Shell: Request snapshot window
        Shell->>WMS: addWindow(TYPE_APPLICATION_STARTING)
        WMS->>WMS: activity.attachStartingWindow(win)
    else Splash screen
        SSC->>Shell: Request splash screen
        Shell->>Shell: Inflate themed splash layout
        Shell->>WMS: addWindow(TYPE_APPLICATION_STARTING)
    end

    Note over AR: App process starts, draws first frame
    AR->>AR: onFirstWindowDrawn()
    AR->>SSC: removeStartingWindow()
    SSC->>WMS: Remove starting window
```

### 22.12.3 addWindowInner() 中的启动窗口

当启动窗口被添加到 WMS 时，它会得到特殊处理：

```java
// WindowManagerService.java, in addWindowInner() (around line 2056)
if (type == TYPE_APPLICATION_STARTING && activity != null) {
    activity.attachStartingWindow(win);
    ProtoLog.v(WM_DEBUG_STARTING_WINDOW, "addWindow: %s startingWindow=%s",
            activity, win);
}
```

`attachStartingWindow()` 方法将引用存储在 `ActivityRecord` 上的 `mStartingWindow` 中，一旦真实内容窗口绘制完成，该启动窗口就会被移除。
## 22.13 高级：窗口布局引擎

### 22.13.1 WindowSurfacePlacer

`WindowSurfacePlacer` 是驱动窗口布局的引擎：

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowSurfacePlacer.java, line 112
final void performSurfacePlacement() {
    performSurfacePlacement(false /* force */);
}
```

布局循环：

```mermaid
flowchart TD
    Request["requestTraversal()"] --> Schedule["Post to Handler"]
    Schedule --> Check["performSurfacePlacementIfScheduled()"]
    Check --> Loop["performSurfacePlacementLoop()"]
    Loop --> BeginTrace["Trace: performSurfacePlacement"]

    BeginTrace --> RootPerform["mService.mRoot.performSurfacePlacement()"]
    RootPerform --> LayoutAll["Layout all DisplayContent"]
    LayoutAll --> ApplyChanges["Apply surface transactions"]
    ApplyChanges --> CheckPending{"Pending changes?"}
    CheckPending -->|Yes| Loop
    CheckPending -->|No| Done["Layout complete"]

    Done --> EndTrace["End trace"]
```

该循环最多重复 `LAYOUT_REPEAT_THRESHOLD`（4）次，以处理级联布局变化：更新一个窗口的布局会触发另一个窗口发生变化。

### 22.13.2 显示策略

每个 `DisplayContent`（显示内容）都有一个 `DisplayPolicy`（显示策略），它强制执行平台特定的布局规则：

- 状态栏的位置和大小
- 导航栏的位置和大小
- 系统手势区域
- 凹口/刘海避开区域
- IME（输入法编辑器）的放置

在 `addWindow()` 期间会咨询 `DisplayPolicy`：

```java
// WMS.addWindow(), around line 1896
displayPolicy.adjustWindowParamsLw(win, win.mAttrs);
// ...
res = displayPolicy.validateAddingWindowLw(attrs, callingPid, callingUid);
```

在布局期间也是如此：

```java
// in addWindowInner()
displayPolicy.addWindowLw(win, attrs);
```

---
## 22.14 高级内容：配置变更传播

### 22.14.1 配置层级

配置变更（屏幕旋转、字体缩放、区域设置、密度等）通过 `WindowContainer` 层级传播，依赖 `ConfigurationContainer` 基类：

```mermaid
graph TB
    Global["Global Configuration<br/>(device-level)"]
    Display["Display Override Config<br/>(per-display density, etc.)"]
    Task["Task Config<br/>(windowing bounds)"]
    Activity["Activity Config<br/>(theme, local overrides)"]

    Global --> Display
    Display --> Task
    Task --> Activity

    Note1["Each level can override<br/>specific config fields"]
```

当全局配置发生变化（例如屏幕旋转）时，变更将自顶向下在层级中传播：

```mermaid
sequenceDiagram
    participant WMS
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    participant Task
    participant AR as ActivityRecord
    participant App as App Process

    WMS->>RWC: updateConfiguration(newConfig)
    RWC->>DC: onConfigurationChanged()
    DC->>Task: onConfigurationChanged()
    Task->>AR: onConfigurationChanged()
    AR->>AR: shouldRelaunchLocked()?

    alt Activity handles config change
        AR->>App: scheduleTransaction(ActivityConfigurationChangeItem)
        App->>App: onConfigurationChanged(newConfig)
    else Activity needs relaunch
        AR->>App: scheduleTransaction(DestroyActivityItem)
        Note over App: onDestroy()
        AR->>App: scheduleTransaction(LaunchActivityItem)
        Note over App: onCreate() with saved state
    end
```

### 22.14.2 合并配置（Merged Configuration）

每个 `WindowContainer` 都会计算一个“合并配置”，将父容器的配置与自身的覆写合并：

```java
// ConfigurationContainer.java
Configuration getMergedOverrideConfiguration() {
    // Returns the combination of all ancestor overrides + this container's overrides
}
```

这使得每一层都可以定制特定字段：

- **Display**：可能为外接显示器覆写密度
- **Task**：为自由形式/分屏窗口覆写边界
- **Activity**：可能覆写方向、最小屏幕宽度

### 22.14.3 Activity 重新启动决策

`shouldRelaunchLocked()` 检查会比较新旧配置，以确定 Activity 是否可以处理该变更：

```java
// Simplified logic
int changes = oldConfig.diff(newConfig);
int handledChanges = activityInfo.getRealConfigChanged();
boolean needsRelaunch = (changes & ~handledChanges) != 0;
```

如果 Activity 在清单文件中针对发生变更的配置字段声明了 `android:configChanges`，它将收到 `onConfigurationChanged()` 回调，而不是被销毁并重新创建。

**Android 17：更少的默认重新创建。** 对于以 SDK 37（`Build.VERSION_CODES.CINNAMON_BUN`）为目标的应用，系统默认停止因一系列低影响配置变更而重新创建 Activity：
`CONFIG_KEYBOARD`、`CONFIG_KEYBOARD_HIDDEN`、`CONFIG_NAVIGATION`、`CONFIG_TOUCHSCREEN` 和 `CONFIG_COLOR_MODE`。在此变更之前，应用必须在 `android:configChanges` 中列出每一项才可避免重新启动；现在，不重新启动的行为已是默认行为，应用需要通过在清单中添加新的 `android:recreateOnConfigChanges` 属性来**选择重新创建**。该属性与 `configChanges` 一同解析：在解析时，有效的已处理配置掩码为 `configChanges | ((~recreateOnConfigChanges) & RECREATE_ON_CONFIG_CHANGES_MASK)`，因此应用在 `recreateOnConfigChanges` 中**未列出的**任何位都将被视为已处理（不重新启动）。

```java
// frameworks/base/core/java/com/android/internal/pm/pkg/component/ParsedActivityUtils.java
public static final int RECREATE_ON_CONFIG_CHANGES_MASK =
        ActivityInfo.CONFIG_MCC | ActivityInfo.CONFIG_MNC
                | (shouldSkipActivityRecreationOnConfigChange() ? (ActivityInfo.CONFIG_KEYBOARD
                | ActivityInfo.CONFIG_KEYBOARD_HIDDEN | ActivityInfo.CONFIG_NAVIGATION
                | ActivityInfo.CONFIG_TOUCHSCREEN | ActivityInfo.CONFIG_COLOR_MODE)
                : 0);
```

`shouldSkipActivityRecreationOnConfigChange()` 通过以下两个条件来开启新位的跳过功能：窗口标志 `enable_less_activity_recreation_on_config_change` 以及兼容性变更 `ActivityInfo.SKIP_ACTIVITY_RECREATION_ON_CONFIG_CHANGE`（标识为 `454795633L`，声明为 `@Overridable`）。`CONFIG_MCC`/`CONFIG_MNC` 的默认值早于此变更，且始终适用。

`CONFIG_UI_MODE` **有意**未被包含在此掩码中。桌面坞站由客户端单独的运行时路径处理。当配置变更到达时，`ActivityThread.handleActivityConfigurationChanged()` 会调用 `shouldSkipActivityRelaunchWhenDocking()` 和 `onlyDeskInUiModeChanged()`；如果唯一的 `uiMode` 变更是进入或退出桌面模式（`UI_MODE_TYPE_DESK`），它会将 `CONFIG_UI_MODE` 按位或（OR）操作进该 Activity 的 `handledConfigChanges` 中，仅针对那一次决策，这样该 Activity 就会收到 `onConfigurationChanged()` 而不是重新启动。这是客户端进程中针对每次事件的运行时抑制，并非解析时的掩码位，因此它独立于 `recreateOnConfigChanges`。

服务端存在一项正确性保护措施。`AppCompatRecreateOnConfigChangePolicy`（位于 `wm` 包中）会检查包资源，并在应用确实提供了由该配置限定的替代资源时，将某个配置位重新添加到重新创建掩码中。它仅会重新添加跳过集合覆盖的五个配置位，因此它会查找匹配的限定符：例如键盘隐藏情况下的目录 `-keyshidden`，或色彩模式情况下的目录 `-widecg`。（`-night` 是一个 `uiMode` 限定符，而不是 `colorMode`，因此不会触发此策略。）其原因是，加载了键盘或色彩模式特定资源的 Activity 仍需要一个全新的 `onCreate()` 来加载正确的资源，因此只有当没有特定于配置的资源需要重新加载时，跳过重新创建才会发生。

**源码：** `frameworks/base/core/res/res/values/attrs_manifest.xml`（`recreateOnConfigChanges` 属性），`frameworks/base/core/java/android/content/pm/ActivityInfo.java`，`frameworks/base/services/core/java/com/android/server/wm/AppCompatRecreateOnConfigChangePolicy.java`，`frameworks/base/core/java/android/app/ActivityThread.java`（桌面坞站运行时抑制，`shouldSkipActivityRelaunchWhenDocking()` / `onlyDeskInUiModeChanged()`）。
## 22.15 进阶：Activity 系统中的 ANR（Application Not Responding）检测

### 22.15.1 ANR 触发点

Activity 系统中的 ANR 检测发生在以下几个环节：

1. **输入分发超时** -- 焦点窗口默认为 5 秒
2. **广播超时** -- 前台 10 秒，后台 60 秒
3. **服务超时** -- 前台 20 秒，后台 200 秒
4. **内容提供器超时** -- 进程启动后 10 秒内未发布

针对 Activity 而言，关键的 ANR 超时常量如下：

```java
// ActivityRecord.java
private static final int PAUSE_TIMEOUT = 500;      // ms
private static final int STOP_TIMEOUT = 11 * 1000;  // ms
private static final int DESTROY_TIMEOUT = 10 * 1000; // ms

// ActivityManagerService.java
static final int PROC_START_TIMEOUT = 10 * 1000;    // ms
static final int BIND_APPLICATION_TIMEOUT = 15 * 1000; // ms

// ActivityTaskManagerService.java
static final long INSTRUMENTATION_KEY_DISPATCHING_TIMEOUT_MILLIS = 60 * 1000;

// ActivityTaskSupervisor.java
private static final int IDLE_TIMEOUT = 10 * 1000;  // ms
```

### 22.15.2 输入事件 ANR 流程

```mermaid
sequenceDiagram
    participant Input as InputDispatcher (native)
    participant WMS
    participant AMS
    participant App

    Input->>App: Dispatch input event
    Note over Input: Start 5s timer
    Input->>Input: Wait for finish signal

    alt App responds in time
        App->>Input: finishInputEvent()
        Note over Input: Cancel timer
    else Timeout (5s)
        Input->>WMS: notifyANR(windowToken)
        WMS->>AMS: inputDispatchingTimedOut()
        AMS->>AMS: Collect stack traces
        AMS->>AMS: Show ANR dialog
        Note over AMS: User can: Wait / Close / Report
    end
```

### 22.15.3 AnrController 控制器

ATMS 使用 `AnrController` 对象来管理 ANR 处理过程：

```java
// ActivityTaskManagerService.java, line 587
@GuardedBy("itself")
private final List<AnrController> mAnrController = new ArrayList<>();
```

系统允许注册多个控制器，以便不同子系统可以定制 ANR 行为（例如，测试框架会在运行期间延长超时时间）。

---
## 22.16 高级：锁定任务模式

### 22.16.1 概述

锁定任务模式（Lock Task Mode）将设备限制为一组允许列表（whitelist）中的任务。这用于信息亭模式（kiosk-mode）应用、企业设备管理和教育部署。

```xml
<!-- Device policy: Lock task mode -->
<feature name="android.software.managed_users" />
<feature name="android.software.device_admin" />
```

### 22.16.2 锁定任务级别

```java
// LockTaskController.java
public static final int LOCK_TASK_MODE_NONE = 0;
public static final int LOCK_TASK_MODE_LOCKED = 1;
public static final int LOCK_TASK_MODE_PINNED = 2;

// LOCK_TASK_MODE_LOCKED: Only whitelisted packages can run
// LOCK_TASK_MODE_PINNED: Only one specific task can run
```

### 22.16.3 锁定任务强制执行

`LockTaskController` 在多个环节强制执行限制：

1. **Activity 启动** -- `isAllowedToStart()` 检查 `isLockTaskModeViolation()`：
   ```java
   boolean isLockTaskModeViolation(Task task, Intent intent, int userId) {
       if (mLockTaskModeState == LOCK_TASK_MODE_LOCKED) {
           return !isWhitelisted(intent.getComponent(), userId);
       } else if (mLockTaskModeState == LOCK_TASK_MODE_PINNED) {
           return !task.isSameAs(mLockTaskModeTask);
       }
       return false;
   }
   ```

2. **任务移除** -- 防止从最近任务中移除锁定任务
3. **导航** -- 禁用主页和最近任务按钮
4. **状态栏** -- 禁用通知栏和快速设置

---
## 22.17 进阶：最近任务系统

### 22.17.1 RecentTasks 管理器

```java
// ActivityTaskManagerService.java, line 481
private RecentTasks mRecentTasks;
```

`RecentTasks` 类维护着在最近任务（Recents/概览）屏幕中显示的任务有序列表。它处理以下操作：

- 当任务移到后台时添加任务
- 当用户关闭任务时移除任务
- 跨重启持久化任务（用于冷启动的最近任务）
- 执行每个用户的任务数量限制
- 管理任务缩略图（截图）

### 22.17.2 任务持久化

带有 `FLAG_ACTIVITY_RETAIN_IN_RECENTS` 标志的任务会以 XML 格式持久化到磁盘的 `/data/system_ce/<userId>/recent_tasks/` 目录中。持久化格式包括：

```xml
<task
    task_id="42"
    real_activity="com.example.app/.MainActivity"
    affinity="com.example.app"
    user_id="0"
    effective_uid="10094"
    last_time_moved="1679012345678">
    <intent .../>
    <activity id="0" ...>
        <intent .../>
    </activity>
</task>
```

### 22.17.3 任务快照

系统在任务移到后台时捕获其屏幕截图。这些快照用于：

1. 最近任务轮播缩略图
2. 启动窗口快照（用于快速任务切换）
3. 启动画面替代方案
## 22.18 高级：可见性计算

### 22.18.1 ensureActivitiesVisible()

系统中最重要的操作之一是确定哪些「活动（Activity）」应该可见。这项工作由 `RootWindowContainer.ensureActivitiesVisible()` 驱动：

```mermaid
flowchart TD
    Trigger["Activity state changed"] --> EAV["ensureActivitiesVisible()"]
    EAV --> ForEachDisplay["For each DisplayContent"]
    ForEachDisplay --> ForEachTask["For each root Task"]
    ForEachTask --> Walk["Walk task from top to bottom"]
    Walk --> CheckOcclusion{"Activity occludes<br/>below?"}
    CheckOcclusion -->|Yes| HideBelow["Make activities below invisible"]
    CheckOcclusion -->|No| ShowBelow["Activities below remain visible"]
    HideBelow --> UpdateVis["Update visibility state"]
    ShowBelow --> UpdateVis
    UpdateVis --> NotifyApps["Notify affected apps"]
```

一个活动会遮挡其下方的活动，如果：

- 它是全屏的（非半透明）
- 它不在结束（finishing）过程中
- 它填满整个任务边界

半透明的活动（对话框、浮动窗口）会使它们背后的「活动」保持可见。

### 22.18.2 occludesParent() 检查

```java
// ActivityRecord.java, line 662
private boolean mOccludesParent;
```

该字段的设置依据：

- 活动的主题（透明 vs. 不透明）
- 是否填满父容器边界
- 是否具有 `windowIsFloating` 样式属性

在 Android 17 中，可见性与遮挡逻辑被提取到一个专门的 `WindowContainerVisibilityHelper` 接口中（`frameworks/base/services/core/java/com/android/server/wm/WindowContainerVisibilityHelper.java`）。它集中了三个之前分散的计算：`TaskFragment` 的可见状态（`getTaskFragmentVisibility()`）、`ActivityRecord` 是否应该可见（`shouldActivityBeVisible()`）以及某个容器是否包含填满自身的内容。现在 `ActivityRecord.shouldBeVisible()` 和 `TaskFragment.getVisibility()` 都委托给这个辅助类，而不再各自保留一套规则副本。

### 22.18.3 TaskFragment 的可见性状态

```java
// TaskFragment.java
static final int TASK_FRAGMENT_VISIBILITY_VISIBLE = 0;
static final int TASK_FRAGMENT_VISIBILITY_VISIBLE_BEHIND_TRANSLUCENT = 1;
static final int TASK_FRAGMENT_VISIBILITY_INVISIBLE = 2;
```

---
## 22.19 性能考量（Performance Considerations）

### 22.19.1 锁竞争（Lock Contention）

`WindowManagerGlobalLock`（WindowManager 全局锁）是系统中竞争最激烈的锁之一。WMS 和 ATMS 的每个 Binder 调用都必须持有该锁。降低竞争的优化策略包括：

1. **保持临界区短小** -- 在锁外执行繁重计算
2. **批量执行 Surface 事务** -- 在单个 `SurfaceControl.Transaction` 中提交多项变更
3. **延迟布局** -- `WindowSurfacePlacer`（窗口表面放置器）会批量处理布局请求
4. **无锁读取** -- 部分字段（如 `mCurrentFocus`）使用 volatile 关键字以便在常见场景下无锁读取

### 22.19.2 进程启动优化（Process Start Optimization）

Android 采用多种技术加快进程创建：

1. **Zygote 预分支** -- Zygote 预加载常用类和资源
2. **USAP（Unspecialized App Process）** -- 预先 fork、等待特化的进程
3. **App Zygote** -- 针对特定应用、缓存应用相关资源的 zygote
4. **WebView Zygote** -- 专为 WebView 进程特化的 zygote
5. **进程池（Process Pools）** -- 缓存的 app 进程可被复用

---
## 22.20 关键接口与AIDL合约

### 22.20.1 IActivityManager

「活动管理器（IActivityManager）」是应用用来与AMS通信的AIDL接口：

| 方法 | 用途 |
|--------|---------|
| startService() | 启动后台服务 |
| bindService() | 绑定到服务 |
| broadcastIntent() | 发送广播 |
| getRunningAppProcesses() | 查询正在运行的进程 |
| getMemoryInfo() | 查询系统内存 |
| setProcessImportant() | 标记进程重要性 |
| killBackgroundProcesses() | 终止缓存进程 |

### 22.20.2 IActivityTaskManager

「活动任务管理器（IActivityTaskManager）」是用于Activity和任务操作的AIDL接口：

| 方法 | 用途 |
|--------|---------|
| startActivity() | 启动一个Activity |
| startActivities() | 启动多个Activity |
| finishActivity() | 结束一个Activity |
| moveTaskToFront() | 将任务移至前台 |
| removeTask() | 移除任务 |
| getRecentTasks() | 获取最近任务列表 |
| setLockTaskMode() | 启用锁定任务模式 |
| enterPictureInPictureMode() | 进入画中画（PiP）模式 |
| requestStartTransition() | 启动窗口过渡 |

### 22.20.3 IWindowManager

「窗口管理器（IWindowManager）」是用于窗口管理的AIDL接口：

| 方法 | 用途 |
|--------|---------|
| openSession() | 创建新的「会话（Session）」 |
| addWindow() | （通过 Session）添加窗口 |
| removeWindow() | （通过 Session）移除窗口 |
| relayoutWindow() | （通过 Session）更新窗口布局 |
| setFocusedApp() | 设置焦点应用 |
| screenshotDisplay() | 截取屏幕截图 |
| freezeRotation() | 锁定屏幕旋转 |
| setScreenCaptureDisabled() | 禁止屏幕截图 |

### 22.20.4 IApplicationThread

「应用线程（IApplicationThread）」是系统用来驱动应用进程的回调接口：

| 方法 | 用途 |
|--------|---------|
| scheduleTransaction() | 执行生命周期事务 |
| scheduleTrimMemory() | 请求内存裁剪 |
| scheduleBindService() | 绑定到服务 |
| scheduleReceiver() | 投递广播 |
| dumpActivity() | 导出Activity状态 |
| scheduleSuicide() | 强制进程退出 |
| scheduleCreateService() | 创建服务 |

---
## 22.21 常见调试模式

### 22.21.1 诊断 Activity 启动缓慢

1. **检查 Perfetto 轨迹（Perfetto trace）**，确定哪个阶段缓慢：
   ```
   adb shell am start -W -S <component>
   ```
   `-S` 标志会先强制停止应用，以确保一致的冷启动。

2. **检查轨迹中的锁争用**：
   查找 system_server 中持续时间很长的 `monitor contention` 切片。

3. **检查进程启动时间**：
   ```bash
   adb logcat -s ActivityManager | grep "Start proc"
   ```
   如果 fork 时间很高，请检查 USAP 池（USAP pool）是否已配置。

4. **检查 Application.onCreate()**：
   许多应用在此处进行繁重的初始化。查看 `bindApplication` 的持续时间。

### 22.21.2 诊断窗口添加失败

`addWindow()` 的返回码指示了失败原因：

| 返回码 | 常量 | 含义 |
|--------|------|------|
| 0 | `ADD_OKAY` | 成功 |
| -1 | `ADD_BAD_APP_TOKEN` | 窗口类型的令牌无效 |
| -2 | `ADD_BAD_SUBWINDOW_TOKEN` | 父窗口令牌错误 |
| -3 | `ADD_NOT_APP_TOKEN` | 为应用窗口使用了非 Activity 令牌 |
| -4 | `ADD_APP_EXITING` | Activity 正在被移除 |
| -5 | `ADD_DUPLICATE_ADD` | 窗口已注册 |
| -6 | `ADD_STARTING_NOT_NEEDED` | 不需要启动窗口 |
| -7 | `ADD_MULTIPLE_SINGLETON` | 存在多个单例窗口 |
| -8 | `ADD_PERMISSION_DENIED` | 权限不足 |
| -9 | `ADD_INVALID_DISPLAY` | 显示设备不存在 |
| -10 | `ADD_INVALID_TYPE` | 无效的窗口类型 |
| -11 | `ADD_INVALID_USER` | 无效的用户 ID |

### 22.21.3 诊断 Activity 状态问题

```bash
# Check current activity state
adb shell dumpsys activity activities | grep -E "state=|State="

# Look for stuck transitions
adb shell dumpsys activity transitions

# Check for pending operations
adb shell dumpsys activity starter
```

### 22.21.4 诊断 OOM 终止（OOM Kills）

```bash
# Check recent kills
adb logcat -b events | grep "am_kill"

# Check current process priorities
adb shell dumpsys activity oom

# Check LMKD statistics
adb shell dumpsys activity lmk
```
## 交叉引用（Cross-References）

本章提供了架构概览。后续章节将以此为基础展开：

- **第 23 章：窗口系统深入剖析（The Window System Deep Dive）** —— 涵盖窗口布局计算、Surface 管理、ViewRootImpl 渲染管线、Insets（窗口内嵌区域）处理，以及 Android 13 及以上版本引入的 Shell 转场系统。

- **第 24 章：显示与合成器管线（Display and Compositor Pipeline）** —— 涵盖 SurfaceFlinger 内部机制、硬件合成、多显示屏支持、虚拟显示屏，以及 HWC（硬件合成器，Hardware Composer）HAL 接口。

这三个章节之间的关系：

```mermaid
graph TB
    Ch22["Chapter 22<br/>Activity & Window Overview<br/>(This chapter)"]
    Ch23["Chapter 23<br/>Window System Deep Dive"]
    Ch24["Chapter 24<br/>Display & Compositor"]

    Ch22 -->|"Window hierarchy,<br/>addWindow flow"| Ch23
    Ch22 -->|"DisplayContent,<br/>surface basics"| Ch24
    Ch23 -->|"Surface transactions"| Ch24

    subgraph "Coverage"
        Ch15a["AMS/ATMS architecture<br/>Activity lifecycle<br/>Task hierarchy<br/>Process management<br/>startActivity pipeline"]
        Ch16a["Window layout engine<br/>ViewRootImpl<br/>Insets<br/>Shell transitions<br/>Input dispatch"]
        Ch17a["SurfaceFlinger<br/>HWC HAL<br/>VSync<br/>Buffer management<br/>Multi-display"]
    end

    Ch22 --- Ch15a
    Ch23 --- Ch16a
    Ch24 --- Ch17a

    style Ch22 fill:#e1f5fe
    style Ch23 fill:#fff3e0
    style Ch24 fill:#e8f5e9
```

---
## 22.22 高级：转场系统（Transition System）

### 22.22.1 Shell 转场（Shell Transitions）（Android 13+）

现代 Android 使用“Shell 转场（Shell Transitions）”来协调 Activity、任务与窗口之间的视觉过渡，取代了传统的 `AppTransition` 系统。

```mermaid
sequenceDiagram
    participant WMCore as WM Core
    participant TC as TransitionController
    participant Shell as SystemUI Shell
    participant SF as SurfaceFlinger

    WMCore->>TC: requestStartTransition(transition)
    TC->>TC: Collect participants<br/>(opening, closing, changing)
    TC->>TC: setReady() when all collected
    TC->>Shell: onTransitionReady(TransitionInfo)
    Note over Shell: Shell decides animation type:<br/>- open/close<br/>- task switch<br/>- PiP<br/>- split-screen
    Shell->>Shell: Create and run animation
    Shell->>SF: Apply surface changes via Transaction
    Shell->>TC: finishTransition(token)
    TC->>WMCore: Clean up transition state
```

### 22.22.2 TransitionInfo

传递给 Shell 的 `TransitionInfo` 对象包含：

- **类型（Type）**：OPEN、CLOSE、TO_FRONT、TO_BACK、CHANGE、PIP
- **标志位（Flags）**：KEYGUARD_GOING_AWAY、IS_RECENTS 等
- **变更（Changes）**：一组 `TransitionInfo.Change` 对象，每个对象描述一个发生变化的容器（并包含其前后状态）

每个 `Change` 包含：

- `WindowContainerToken`
- 起始与结束边界
- 起始与结束旋转
- 窗口配置
- 动画绳索（Leash，即用于动画的 `SurfaceControl`）

### 22.22.3 转场类型（Transition Types）

```java
// WindowManager.java transit types
TRANSIT_OPEN = 1;          // Activity/task opening
TRANSIT_CLOSE = 2;         // Activity/task closing
TRANSIT_TO_FRONT = 3;      // Existing task coming to front
TRANSIT_TO_BACK = 4;       // Task going to back
TRANSIT_CHANGE = 6;        // Config change (rotation, bounds)
TRANSIT_PIP = 8;           // PiP transition
TRANSIT_START_LOCK_TASK_MODE = 14; // Entering lock task mode
```

### 22.22.4 动画控制器（Animation Controllers）

Shell 针对不同场景提供不同的动画控制器：

```mermaid
graph TB
    Trans["Transition Ready"]
    Trans --> Type{"Transition Type?"}

    Type -->|"Open/Close"| Default["DefaultTransitionHandler<br/>Fade + scale animations"]
    Type -->|"Task Switch"| Recents["RecentsTransitionHandler<br/>Recents animation"]
    Type -->|"PiP"| PiP["PipTransitionHandler<br/>Shrink/grow to PiP window"]
    Type -->|"Split"| Split["SplitTransitionHandler<br/>Split-screen animations"]
    Type -->|"Keyguard"| KG["KeyguardTransitionHandler<br/>Lock/unlock animations"]
    Type -->|"Unfold"| Unfold["UnfoldTransitionHandler<br/>Foldable unfold animation"]
```

---
## 22.23 进阶：Activity 客户端控制器

### 22.23.1 IActivityClientController 接口

`ActivityClientController` 是服务端端点，用于处理客户端进程发起的 Activity 级别操作：

```java
// ActivityTaskManagerService.java, line 427
ActivityClientController mActivityClientController;
```

该控制器处理的操作包括：

- `activityPaused()` —— 客户端报告暂停完成
- `activityStopped()` —— 客户端报告停止完成
- `activityDestroyed()` —— 客户端报告销毁完成
- `activityResumed()` —— 客户端报告恢复完成
- `reportSizeConfigurations()` —— 客户端报告支持的尺寸范围
- `setRequestedOrientation()` —— 客户端请求锁定屏幕方向
- `convertToTranslucent()` —— 客户端转为半透明
- `convertFromTranslucent()` —— 客户端转为不透明
- `enterPictureInPictureMode()` —— 客户端进入画中画（Picture-in-Picture, PiP）模式

### 22.23.2 回调流程

```mermaid
sequenceDiagram
    participant App as App Process
    participant ACC as ActivityClientController (system_server)
    participant AR as ActivityRecord
    participant ATMS

    Note over App: Activity.onPause() completes
    App->>ACC: activityPaused(token)
    ACC->>AR: activityPaused(false /* timeout */)
    AR->>AR: setState(PAUSED, "activityPaused")
    AR->>ATMS: completePauseLocked(...)
    ATMS->>ATMS: resumeTopActivity(...)
```

此图展示了客户端驱动的生命周期回调如何反馈到服务端状态机，从而触发下一次状态转换。

---
## 22.24 进阶：ActivityTaskSupervisor

### 22.24.1 角色与职责

`ActivityTaskSupervisor`（第184行）充当 ATMS 与容器层次结构之间的协调层：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityTaskSupervisor.java, line 184
public class ActivityTaskSupervisor implements RecentTasks.Callbacks {
```

主要职责：

- 管理 Activity 空闲队列
- 在进程中启动特定 Activity
- 处理等待中的 Activity（等待进程启动）
- 管理 Activity 的睡眠/唤醒状态
- 协调 RecentTasks 回调

### 22.24.2 空闲队列

Activity 启动后，必须在 `IDLE_TIMEOUT`（10秒）内报告空闲：

```java
// line 194
private static final int IDLE_TIMEOUT = 10 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;
```

空闲队列管理已启动但尚未完成初始化的 Activity。当所有 Activity 报告空闲时，系统可以：

- 移除在启动过程中被停止的 Activity
- 完成待处理的转场
- 修剪后台进程的内存

### 22.24.3 Handler

`ActivityTaskSupervisor` 拥有自己的 Handler 用于延迟操作：

```java
// line 2813
private final class ActivityTaskSupervisorHandler extends Handler {
    @Override
    public void handleMessage(Message msg) {
        synchronized (mService.mGlobalLock) {
            if (handleMessageInner(msg)) {
                return;
            }
        }
    }
}
```

消息类型包括：

- `IDLE_TIMEOUT_MSG` -- Activity 未能报告空闲
- `IDLE_NOW_MSG` -- 强制空闲处理
- `SLEEP_TIMEOUT_MSG` -- Activity 的睡眠超时
- `LAUNCH_TIMEOUT_MSG` -- Activity 启动失败
## 22.25 进阶：ActivityStartController（活动启动控制器）

### 22.25.1 工厂与对象池模式

`ActivityStartController` 管理 `ActivityStarter` 实例的创建和回收：

```java
// ActivityTaskManagerService.java, line 527
private ActivityStartController mActivityStartController;
```

它提供 `obtainStarter()` 方法，应用通过构建器模式与之交互：

```mermaid
graph LR
    ATMS["ATMS.startActivityAsUser()"]
    ASC["ActivityStartController"]
    Factory["ActivityStarter.DefaultFactory"]
    Pool["SynchronizedPool (max 3)"]
    Starter["ActivityStarter instance"]

    ATMS -->|"getActivityStartController()"| ASC
    ASC -->|"obtainStarter()"| Factory
    Factory -->|"acquire()"| Pool
    Pool -->|"existing or new"| Starter
    Starter -->|"after execute()"| Pool
```

### 22.25.2 构建器模式的使用

`ActivityStarter` 使用流式构建器模式进行配置：

```java
// Typical usage in ATMS (simplified)
getActivityStartController().obtainStarter(intent, "startActivityAsUser")
    .setCaller(caller)
    .setCallingUid(callingUid)
    .setCallingPid(callingPid)
    .setCallingPackage(callingPackage)
    .setRealCallingUid(realCallingUid)
    .setRealCallingPid(realCallingPid)
    .setResultTo(resultTo)
    .setResultWho(resultWho)
    .setRequestCode(requestCode)
    .setStartFlags(startFlags)
    .setActivityOptions(options)
    .setUserId(userId)
    .execute();
```

每个设置器返回 `ActivityStarter` 实例，支持链式调用。末尾的 `execute()` 调用会触发完整的启动流程。
## 22.26 进阶：显示内容（DisplayContent）内部原理

### 22.26.1 显示内容结构

每个 `DisplayContent` 管理一个完整的显示设备，拥有自身：

- 窗口层次结构（组织为显示区域（DisplayArea））
- 输入分发器（InputDispatcher）配置
- 焦点跟踪
- 壁纸控制器
- 输入法（IME）控制器
- 旋转控制器

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java, line 299
class DisplayContent extends RootDisplayArea
        implements WindowManagerPolicy.DisplayContentInfo {
```

### 22.26.2 关键 DisplayContent 字段

| 字段 | 用途 |
|-------|---------|
| `mDisplayInfo` | 物理显示属性（尺寸、密度、刷新率） |
| `mDefaultTaskDisplayArea` | 应用任务的主区域 |
| `mDisplayPolicy` | 平台特定的布局策略 |
| `mInputMonitor` | 为 InputDispatcher 管理输入窗口列表 |
| `mCurrentFocus` | 当前获得焦点的 WindowState |
| `mWallpaperController` | 壁纸定位与动画 |
| `mImeWindowsContainer` | IME（键盘）窗口管理 |
| `mPinnedTaskController` | 画中画（PiP）窗口管理 |
| `mWinAddedSinceNullFocus` | 在没有焦点时新增的窗口 |

### 22.26.3 多显示设备支持

Android 通过多个 `DisplayContent` 对象支持多显示设备：

```mermaid
graph TB
    RWC["RootWindowContainer"]
    DC0["DisplayContent 0<br/>(Built-in screen)"]
    DC1["DisplayContent 1<br/>(HDMI output)"]
    DC2["DisplayContent 2<br/>(Virtual display)"]

    RWC --> DC0
    RWC --> DC1
    RWC --> DC2

    subgraph "Display 0 (Phone)"
        TDA0["TaskDisplayArea"]
        TDA0 --> T0["Home Task"]
        TDA0 --> T1["App Task"]
    end

    subgraph "Display 1 (External)"
        TDA1["TaskDisplayArea"]
        TDA1 --> T2["Presentation Task"]
    end

    subgraph "Display 2 (Virtual)"
        TDA2["TaskDisplayArea"]
        TDA2 --> T3["Cast Task"]
    end

    DC0 --> TDA0
    DC1 --> TDA1
    DC2 --> TDA2
```

虚拟显示设备用于：

- 屏幕投射（Miracast、Chromecast）
- 媒体投影（屏幕录制）
- 虚拟设备测试
- 演示模式

---
## 22.27 进阶：输入分发连接

### 22.27.1 输入通道（InputChannel）

当通过 `addWindow()` 添加窗口时，如果该窗口接受输入，便会创建一个「输入通道（InputChannel）」：

```java
// WMS.addWindow(), around line 1907
final boolean openInputChannels = (outInputChannel != null
        && (attrs.inputFeatures & INPUT_FEATURE_NO_INPUT_CHANNEL) == 0);
if (openInputChannels) {
    win.openInputChannel(outInputChannel);
}
```

`InputChannel` 是一对 Unix 域套接字端点（Unix domain socket endpoints）：

- **服务端（Server side）** —— 由 system_server 中的「输入分发器（InputDispatcher）」持有
- **客户端（Client side）** —— 通过 Binder 调用返回给应用进程

```mermaid
graph LR
    subgraph "App Process"
        VRI["ViewRootImpl"]
        IC_C["InputChannel<br/>(client end)"]
        IER["InputEventReceiver"]
        VRI --> IC_C --> IER
    end

    subgraph "system_server"
        ID["InputDispatcher"]
        IC_S["InputChannel<br/>(server end)"]
        ID --> IC_S
    end

    IC_S <-.->|"Unix domain socket"| IC_C

    subgraph "InputFlinger (native)"
        IR["InputReader"]
        IR --> ID
    end
```

### 22.27.2 输入焦点与窗口排序

InputDispatcher 需要知道屏幕上有哪些窗口以及它们的顺序，这通过「输入监视器（InputMonitor）」传递：

```java
// Called after window changes
displayContent.getInputMonitor().setUpdateInputWindowsNeededLw();
```

`InputMonitor` 收集所有可见窗口及其边界，然后通过 `InputManagerService` 发送给 native 层的 `InputDispatcher`。

### 22.27.3 间谍窗口（Spy Windows）与输入特性

窗口可以拥有特殊的输入特性：

```java
// WindowManager.LayoutParams (frameworks/base/core/java/android/view/WindowManager.java)
INPUT_FEATURE_NO_INPUT_CHANNEL = 1 << 0;       // No input
INPUT_FEATURE_SPY = 1 << 2;                    // Spy on input (see events but don't consume)
INPUT_FEATURE_SENSITIVE_FOR_PRIVACY = 1 << 3;  // Mark as sensitive
INPUT_FEATURE_DISPLAY_TOPOLOGY_AWARE = 1 << 4; // Cross-display topology
```

间谍窗口（Spy windows）由 SystemUI 用于手势检测（边缘滑动、通知栏下拉）—— 它们能看到所有输入事件，但不会消费它们。
## 22.28 Activity/Window 系统中的设计模式

### 22.28.1 容器树模式（Container Tree Pattern）

整个窗口层次结构采用树形模式，其中每个节点：

- 恰好有一个父节点（根节点除外）
- 可以有多个子节点
- 配置变更自上而下传播
- 状态自下而上聚合（例如可见性）
- 拥有一个用于合成（Compositing）的 SurfaceControl

### 22.28.2 对象池/回收模式（Pool/Recycler Pattern）

`ActivityStarter` 使用对象池来避免分配开销：
```java
private SynchronizedPool<ActivityStarter> mStarterPool =
        new SynchronizedPool<>(MAX_STARTER_COUNT);
```

类似地，`ClientTransaction` 对象以及各种其他框架对象也使用了回收机制。

### 22.28.3 两阶段提交模式（Two-Phase Commit Pattern）

Activity 启动采用两阶段方法：

1. **准备阶段（Prepare phase）**：验证、解析、检查权限（可能会失败）
2. **提交阶段（Commit phase）**：创建任务、添加 Activity、调度恢复（不应失败）

`addWindow()` 方法中第 1977 行的注释“从现在开始，不允许出现异常或错误！（From now on, no exceptions or errors allowed!）”标记了这两个阶段之间的边界。

### 22.28.4 延迟执行模式（Deferred Execution Pattern）

WMS 中的许多操作并非立即执行，而是延迟处理：

- 布局（Layout）通过 `WindowSurfacePlacer.requestTraversal()` 进行延迟和批处理
- 焦点更新在曲面放置期间被延迟
- 曲面事务（Surface transactions）被批量处理并以原子方式提交

当多次变更在短时间内接连发生时，这种批处理机制通过避免冗余工作来提高性能。

### 22.28.5 令牌模式（Token Pattern）

Android 广泛使用令牌来保证安全性：

- **Activity 令牌（Activity tokens）**——证明某个 Activity 存在的 IBinder 引用
- **窗口令牌（Window tokens）**——证明某个进程已被授权创建窗口
- **会话令牌（Session tokens）**——每个进程的连接身份标识
- **过渡令牌（Transition tokens）**——跟踪正在进行的窗口过渡

令牌是不可伪造的 Binder 对象——进程无法自行创建一个有效的令牌，除非系统已先行创建。
## 22.29 关键术语表

| 术语 | 定义 |
|------|-----------|
| **AMS** | ActivityManagerService —— 管理进程、广播、服务 |
| **ATMS** | ActivityTaskManagerService —— 管理 Activity、任务、最近任务 |
| **WMS** | WindowManagerService —— 管理窗口、Surface、布局 |
| **ActivityRecord** | 服务端对运行中 Activity 的表示 |
| **Task** | 一系列 Activity 组成的栈（即“回退栈”） |
| **TaskFragment** | 任务内用于实现 Activity 嵌入的子容器 |
| **WindowState** | 服务端对窗口的表示 |
| **WindowToken** | 属于同一逻辑实体的窗口组合 |
| **DisplayContent** | 物理或虚拟显示屏的表示 |
| **DisplayArea** | 显示器内用于组织窗口的区域 |
| **TaskDisplayArea** | 应用任务所在的显示区域 |
| **RootWindowContainer** | 整个窗口/显示器层级的根节点 |
| **Session** | 与 WMS 的进程级连接 |
| **OOM adj** | 内存不足调整值（Out-Of-Memory adjustment）—— 针对 LMKD 的进程优先级 |
| **LMKD** | 低内存终止守护进程（Low Memory Killer Daemon） |
| **BAL** | 后台 Activity 启动（Background Activity Launch）—— 对后台启动的限制 |
| **ProcessRecord** | AMS 中针对每个进程的簿记结构 |
| **WindowProcessController** | ATMS 中针对每个进程的跟踪结构 |
| **ClientTransaction** | 发送给应用进程的生命周期回调组合 |
| **Shell Transitions** | 用于窗口转场的现代动画系统 |
| **PiP** | 画中画模式（Picture-in-Picture） |
| **Lock Task Mode** | 将设备限制为仅允许运行白名单任务的自助服务终端模式 |
| **SurfaceControl** | 指向 SurfaceFlinger 中合成 Surface 的句柄 |
| **InputChannel** | 用于传递输入事件的套接字对 |
| **ViewRootImpl** | 视图/窗口系统在客户端的根节点 |
| **Zygote** | 所有应用进程均由它 fork 出来的父进程 |
| **USAP** | 非专用应用进程（Unspecialized App Process）—— 预先 fork 的进程池 |

---
## 22.30 源码导航指南

对于想要自行探索源代码的读者，这里提供一份关键目录及其内容的导览地图。

### 22.30.1 `am` 包

```
frameworks/base/services/core/java/com/android/server/am/
    ActivityManagerService.java    -- Main AMS class (~19,921 lines)
    ProcessList.java               -- Process management + OOM adj values
    ProcessRecord.java             -- Per-process bookkeeping
    OomAdjuster.java               -- OOM adjustment computation (abstract)
    CachedAppOptimizer.java        -- Freezer + compaction
    ActiveServices.java            -- Service lifecycle management
    BroadcastQueue.java            -- Broadcast dispatch
    BroadcastController.java       -- Broadcast coordination
    ContentProviderHelper.java     -- Content provider tracking
    ActivityManagerDebugConfig.java -- Debug flag configuration
    ActivityManagerConstants.java  -- Tunable constants
    UidRecord.java                 -- Per-UID state tracking
    PendingIntentRecord.java       -- Pending intent storage
    HostingRecord.java             -- Process hosting information
```

### 22.30.2 `wm` 包（活动/窗口相关）

```
frameworks/base/services/core/java/com/android/server/wm/
    ActivityTaskManagerService.java  -- Main ATMS class (~8,130 lines)
    WindowManagerService.java        -- Main WMS class (~10,983 lines)
    ActivityStarter.java             -- Activity launch pipeline
    ActivityRecord.java              -- Per-activity state
    Task.java                        -- Task (back stack)
    TaskFragment.java                -- Activity embedding container
    WindowState.java                 -- Per-window state
    WindowContainer.java             -- Base hierarchy class
    WindowToken.java                 -- Window grouping token
    RootWindowContainer.java         -- Hierarchy root
    DisplayContent.java              -- Per-display state
    DisplayArea.java                 -- Display area abstraction
    TaskDisplayArea.java             -- App task area
    ActivityTaskSupervisor.java      -- Activity coordination
    ActivityStartController.java     -- Starter factory
    ActivityStartInterceptor.java    -- Launch interception
    BackgroundActivityStartController.java -- BAL enforcement
    RecentTasks.java                 -- Recent tasks list
    LockTaskController.java          -- Lock task mode
    KeyguardController.java          -- Lock screen interaction
    Session.java                     -- Per-process WMS connection
    DisplayPolicy.java               -- Display layout policy
    WindowSurfacePlacer.java         -- Layout engine
    InputMonitor.java                -- Input dispatch configuration
    TransitionController.java        -- Shell transitions
    BackNavigationController.java    -- Predictive back gesture
    ClientLifecycleManager.java      -- Lifecycle callback dispatch
    WindowManagerConstants.java      -- Tunable WM constants
    SensitiveContentPackages.java    -- Privacy-sensitive content tracking
    StartingSurfaceController.java   -- Splash screen management
    AppCompatController.java         -- App compatibility
    LaunchParamsController.java      -- Launch positioning
    WindowProcessController.java     -- ATMS's per-process state
```

### 22.30.3 客户端代码

```
frameworks/base/core/java/android/app/
    Activity.java                    -- The Activity base class
    ActivityThread.java              -- Main thread of app process
    Instrumentation.java             -- Activity instrumentation
    ClientTransactionHandler.java    -- Handles lifecycle transactions
    servertransaction/
        ClientTransaction.java       -- Transaction container
        LaunchActivityItem.java      -- Launch callback
        ResumeActivityItem.java      -- Resume request
        PauseActivityItem.java       -- Pause request
        StopActivityItem.java        -- Stop request
        DestroyActivityItem.java     -- Destroy request
        NewIntentItem.java           -- New intent delivery
        TransactionExecutor.java     -- Executes transactions

frameworks/base/core/java/android/view/
    WindowManager.java               -- Window management API
    WindowManagerGlobal.java         -- Global window tracking (client)
    WindowManagerImpl.java           -- Per-context implementation
    ViewRootImpl.java                -- Root of client view hierarchy
    IWindowManager.aidl              -- WMS Binder interface
    IWindowSession.aidl              -- Session Binder interface
    IWindow.aidl                     -- Client window callback
    SurfaceControl.java              -- Surface management API
```

### 22.30.4 关键 AIDL 文件

```
frameworks/base/core/java/android/app/
    IActivityManager.aidl            -- AMS interface
    IActivityTaskManager.aidl        -- ATMS interface
    IApplicationThread.aidl          -- Callback to app process

frameworks/base/core/java/android/view/
    IWindowManager.aidl              -- WMS interface
    IWindowSession.aidl              -- Per-process session
    IWindow.aidl                     -- Per-window callback
```

### 22.30.5 新贡献者建议阅读顺序

如果你刚接触这个代码库，我们建议按以下顺序阅读文件：

1. **从层次结构入手**：`WindowContainer.java`（基类（base class）） ->
   `WindowToken.java` -> `ActivityRecord.java`（关键实体（key entity））

2. **理解容器树**：`RootWindowContainer.java` ->
   `DisplayContent.java` -> `TaskDisplayArea.java` -> `Task.java`

3. **追踪一次 startActivity 调用**：`ActivityTaskManagerService.java`
   （`startActivityAsUser`） -> `ActivityStarter.java`（`execute()` ->
   `executeRequest()` -> `startActivityInner()`）

4. **追踪一次窗口添加**：`Session.java`（`addToDisplay()`） ->
   `WindowManagerService.java`（`addWindow()`）

5. **理解进程管理**：`ProcessList.java`（OOM adj 值，
   `startProcessLocked()`） -> `ProcessRecord.java`

---
## 22.31 常见问题解答

### 问：为什么 AMS 和 ATMS 是两个独立服务，而不是一个？

**答**：这种拆分既服务于软件工程目标，也服务于运行时目标。原先的 AMS（ActivityManagerService）是一个单体类，超过 30,000 行代码，将进程生命周期管理（CPU、内存、OOM）与以界面为中心的活动管理（任务、堆栈、转场动画）混在一起。将它们分开可以：

- 降低每个独立类的复杂度
- 让 ATMS（ActivityTaskManagerService）与 WM（WindowManager）共享同一把锁（从而消除跨锁死锁）
- 在包结构中显式地体现活动与窗口的耦合关系
- 支持独立测试进程管理与活动管理

### 问：为什么 ATMS 位于 `wm` 包中，而不是 `am` 包中？

**答**：ATMS 必须持有与 WMS 相同的锁，因为活动与窗口操作紧密耦合。将 ATMS 放在 `wm` 包中可以显式体现这种耦合，并避免不必要的跨包依赖。

### 问：系统如何决定是创建新任务还是复用一个现有任务？

**答**：`ActivityStarter.startActivityInner()` 中的决策树会考虑以下因素：

1. `FLAG_ACTIVITY_NEW_TASK` 标志位
2. 活动的 `launchMode`（standard、singleTop、singleTask、singleInstance）
3. 源活动的启动模式
4. 是否明确指定了 `inTask`
5. 任务亲和性匹配（通过 `resolveReusableTask()`）
6. `FLAG_ACTIVITY_CLEAR_TOP` 和 `FLAG_ACTIVITY_CLEAR_TASK` 标志位

### 问：如果某个活动对 `onPause()` 没有响应，会发生什么？

**答**：`PAUSE_TIMEOUT`（500 毫秒）会触发。框架会调用 `completePauseLocked()` 并传入 `resumeNext=true`，此时会强制认为暂停已完成，并继续恢复下一个活动。如果这个响应慢的应用同时对输入事件也没有响应，后续可能会收到 ANR。

### 问：系统如何在内存压力下决定终止哪个进程？

**答**：`OomAdjuster` 会根据每个进程当前正在做什么（运行前台活动、运行可见活动、运行服务、空闲）为其计算一个 `oom_score_adj` 值。该值会被写入 `/proc/<pid>/oom_score_adj` 文件。当内存不足时，Linux 内核的 OOM killer（或 LMKD）会优先终止 `oom_score_adj` 值最高的进程。取值范围为 -1000（永不终止）到 1000（最先被终止），应用进程的值通常在 0（前台）到 999（已缓存）之间。

### 问：两个来自不同应用的活动能否位于同一个任务中？

**答**：可以。如果应用 A 启动应用 B 中的某个活动时没有设置 `FLAG_ACTIVITY_NEW_TASK`，并且应用 B 的该活动具有匹配的 `taskAffinity`（任务亲和性），那么新活动就会加入应用 A 的任务。这是显式意图的默认行为。分享菜单、浏览器以及许多其他跨应用流程都是这样工作的。

### 问：一个任务中最多能容纳多少个活动？

**答**：没有严格的数量上限，但 `ActivityStarter` 会强制施加一个 300（`MAX_TASK_WEIGHT_FOR_ADDING_ACTIVITY`）的“树权重”限制。该权重会计算任务中的所有活动和窗口。如果超出限制，整个任务会被移除，以防止资源耗尽。

### 问：ActivityRecord 与 WindowState 之间是什么关系？

**答**：`ActivityRecord` 继承自 `WindowToken`，而 `WindowToken` 又继承自 `WindowContainer<WindowState>`。这意味着一个 ActivityRecord 本身就是一个 WindowToken，并且直接包含 WindowState 子节点。当某个活动创建窗口（其主窗口、对话框、弹窗）时，这些窗口就成了该 ActivityRecord 在容器树中的子节点。这让系统能够自动清理：移除一个 ActivityRecord 时，其所有窗口也会一起被移除。

---
## 22.32 Android 17：WM 核心中的桌面窗口化

桌面窗口化（Desktop Windowing）——自由格式、可移动、可调整大小并带有标题栏的应用窗口，配合任务栏，以及（逐渐增加的）跨外接显示器的多个桌面——在历次发布中不断成熟。在 Android 17 中，大量相关工作已经落地到 WM 核心（WM Core）本身，而不仅仅是外壳（Shell）层面。本节涵盖 `frameworks/base/services/core/java/com/android/server/wm` 中的相关部分。

### 22.32.1 桌面模式门控

设备以及给定的启动能否使用桌面窗口化，由 `DesktopModeHelper` 决定：

```java
// frameworks/base/services/core/java/com/android/server/wm/DesktopModeHelper.java, line 100
public static boolean canEnterDesktopMode(@NonNull Context context) {
    return (isDeviceEligibleForDesktopMode(context)
            && DesktopModeFlags.ENABLE_DESKTOP_WINDOWING_MODE.isTrue())
            || isDesktopModeEnabledByDevOption(context);
}
```

设备适用性综合了多项配置资源和开发者选项：

| 辅助方法 | 检查项 |
|---------------|----------------|
| `isDesktopModeSupported()` | `R.bool.config_isDesktopModeSupported` |
| `canInternalDisplayHostDesktops()` | `R.bool.config_canInternalDisplayHostDesktops` |
| `isDesktopModeSupportedOnInternalDisplay()` | 限制已关闭，或内部显示器可承载桌面 |
| `isDeviceEligibleForDesktopMode()` | 系统支持，或通过开发者选项启用 |
| `shouldEnforceDeviceRestrictions()` | `ENFORCE_DEVICE_RESTRICTIONS` 构建标志 |

特性标志本身被建模为枚举，而非原始布尔值：

- `DesktopModeFlags`（位于 `frameworks/base/core/java/android/window/DesktopModeFlags.java`）封装了主干稳定的标志，如 `ENABLE_DESKTOP_WINDOWING_MODE`，并暴露一个 `isTrue()` 访问器，该访问器同时支持开发者选项覆盖。
- `DesktopExperienceFlags`（位于 `frameworks/base/core/java/android/window/DesktopExperienceFlags.java`）承载更广泛的“桌面体验”标志，包括面向桌面优先的显示器的多桌面激活标志。

Shell 端的门控也进行了重构。旧的静态辅助类 `DesktopModeStatus`（位于 `frameworks/base/libs/WindowManager/Shell/shared/src/com/android/wm/shell/shared/desktopmode/DesktopModeStatus.java`）现在已标记为 `@Deprecated(forRemoval = true)`，并引导调用者使用同一包中的两个较新的共享接口：`DesktopState`（描述设备和给定显示器上哪些特性可用，例如 `canEnterDesktopMode`）和 `DesktopConfig`（针对每项特性的调优，如窗口装饰视图宿主池的大小）。两者在 WM Shell、SystemUI 和启动器（Launcher）之间共享，确保三者对启用的桌面窗口化达成一致。

### 22.32.2 桌面窗口着陆点：启动参数

当 Activity 启动到自由格式/桌面上下文中时，其初始边界在服务端进行计算。`LaunchParamsController` 为此注册了一个专用的修改器，位于默认修改器之后：

```java
// frameworks/base/services/core/java/com/android/server/wm/LaunchParamsController.java
void registerDefaultModifiers(ActivityTaskSupervisor supervisor) {
    final Context context = mService.mContext;
    registerModifier(new TaskLaunchParamsModifier(supervisor, context));
    registerModifier(new DesktopModeLaunchParamsModifier(context, supervisor,
            new DesktopModeCompatPolicy(context)));
}
```

`DesktopModeLaunchParamsModifier`（位于 `frameworks/base/services/core/java/com/android/server/wm/DesktopModeLaunchParamsModifier.java`）扩展了 `DefaultLaunchParamsModifier` 并覆写了 `onCalculate()` 方法，以确定桌面窗口的大小和位置。实际的几何信息来自 `DesktopModeBoundsCalculator`（位于 `frameworks/base/services/core/java/com/android/server/wm/DesktopModeBoundsCalculator.java`），其 `calculateInitialBounds()` 方法根据稳定的显示边界，乘以 `DESKTOP_MODE_INITIAL_BOUNDS_SCALE` 推导出“理想”尺寸，并为横屏应用保留 `DESKTOP_MODE_LANDSCAPE_APP_PADDING`。

```mermaid
flowchart TD
    Start["startActivityInner() -> computeLaunchParams()"] --> LPC["LaunchParamsController.calculate()"]
    LPC --> M1["TaskLaunchParamsModifier<br/>(window layout prefs)"]
    M1 --> M2["DesktopModeLaunchParamsModifier.onCalculate()"]
    M2 --> Gate{"canEnterDesktopMode()<br/>and freeform context?"}
    Gate -->|No| Continue["RESULT_CONTINUE<br/>(use default bounds)"]
    Gate -->|Yes| Calc["DesktopModeBoundsCalculator<br/>.calculateInitialBounds()"]
    Calc --> Ideal["calculateIdealSize(stableBounds, scale)"]
    Ideal --> OutBounds["outParams.mBounds set"]
```

### 22.32.3 自由格式下的应用兼容性

由于桌面窗口可以采用任意尺寸，应用兼容（App-Compat）机制具有桌面感知策略。`AppCompatConfiguration` 在构造时缓存设备的桌面能力：

```java
// frameworks/base/services/core/java/com/android/server/wm/AppCompatConfiguration.java, line 409
mCanEnterDesktopMode = DesktopModeHelper.canEnterDesktopMode(mContext);
```

当窗口的父窗口模式为 `WINDOWING_MODE_FREEFORM`，并且设备可以进入桌面模式时，`AppCompatUtils.isInDesktopMode()` 将其视为处于桌面模式。而 `DesktopAppCompatAspectRatioPolicy` 则限制经过兼容宽高比（Letterboxed）或具有固定宽高比的应用程序在桌面窗口内的尺寸。这使得旧版应用在被拖拽到自由格式窗口后仍然能够正常使用。

### 22.32.4 已连接显示器和多桌面

Android 17 大量投入于*已连接显示器*（Connected Displays）（在外接显示器上驱动桌面会话）和*多桌面*（Multiple Desktops）（每个显示器支持多个虚拟桌面）。其中大部分功能由 `DesktopExperienceFlags` 进行特性控制，其服务端管道依托于第 22.26 节所述的现有多显示器层次结构：每个外接显示器都是 `RootWindowContainer` 下的另一个 `DisplayContent`，拥有自己的 `TaskDisplayArea`。Activity 通过相同的启动参数管道被定位到正确显示器的任务区域，跨显示器的移动通过转场系统（Transition System，见第 22.22 节）进行协调。对 WM 核心的实际影响在于，“哪个显示器、哪个桌面、什么边界”的决策现在已成为 Activity 启动的一等公民，而非完全由 Shell 后来处理的补充。

显示器也可以默认*桌面优先*而非手机优先。该决策的 Shell 端位于 `DesktopDisplayModeController`（位于 `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/desktopfirst/DesktopDisplayModeController.kt`），它将显示器的根窗口模式设置为自由格式，使应用默认启动到桌面会话中，`DesktopFirstListenerManager` 则跟踪对该模式感兴趣的监听器。此行为由 `enable_desktop_first_*` 标志系列控制，对于在此类显示器上的多桌面激活，则由 `enable_multiple_desktops_default_activation_in_desktop_first_displays` 控制。每个显示器的桌面布局通过 `DesktopPersistentRepository`（位于 `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/data/persistence/DesktopPersistentRepository.kt`）跨会话持久化，它将内存中的 `DesktopRepository` 状态序列化为 DataStore 支持的 protobuf，以便重新连接显示器时恢复其桌面和窗口边界。

### 22.32.5 SDK 37：大屏幕上不允许退出方向调整或可调整大小选项

大屏设备默认已经忽略应用的方向请求。`DisplayContent` 的最小宽度至少为 `WindowManager.LARGE_SCREEN_SMALLEST_SCREEN_WIDTH_DP` (600dp) 时，默认从 `getIgnoreOrientationRequest()` 返回 `true`，除非该行为被关闭：

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java, line 7195
boolean getIgnoreOrientationRequest() {
    if (mHasSetIgnoreOrientationRequest) {
        return super.getIgnoreOrientationRequest();
    }
    // Large screen (sw >= 600dp) ignores orientation request by default.
    return isLargeScreen() && !mWmService.isIgnoreOrientationRequestDisabled();
}
```

当显示器忽略方向请求时，应用通过清单文件中的 `screenOrientation` 和运行时调用 `setRequestedOrientation()` 设置的值不会改变窗口的方向。在 Android 17 之前，应用还能做的是通过包属性 `android.window.PROPERTY_COMPAT_ALLOW_RESTRICTED_RESIZABILITY` 退出对应的*可调整大小限制*，这允许不可调整大小的 Activity（`resizeableActivity="false"`，或固定的 `minAspectRatio`/`maxAspectRatio`）保留其兼容尺寸，而不是被当作普遍可调整大小来处理。

对于面向 SDK 37（`Build.VERSION_CODES.CINNAMON_BUN`）的应用，这一退出机制已被禁用。`AppCompatResizeOverrides` 承载此兼容性变更：

```java
// frameworks/base/services/core/java/com/android/server/wm/AppCompatResizeOverrides.java, line 53
@ChangeId
@EnabledAfter(targetSdkVersion = Build.VERSION_CODES.BAKLAVA)
static final long DISABLE_OPT_OUT_UNIVERSAL_RESIZABLE_BY_DEFAULT = 447301631L;
```

`@EnabledAfter(BAKLAVA)`（SDK 36）表示该变更对面向 SDK 37 及更高版本的应用生效。启用后，`allowRestrictedResizability()` 在读取包属性之前就会返回 `false`，因此 `PROPERTY_COMPAT_ALLOW_RESTRICTED_RESIZABILITY` 无效。该 Activity 在大屏幕上被视为普遍可调整大小，其 `resizeableActivity`、`minAspectRatio` 和 `maxAspectRatio` 声明不再像在旧目标 SDK 上那样约束窗口。结合上述默认的 `getIgnoreOrientationRequest()`，一个面向 SDK 37 且运行在 >600dp 显示器上的应用，将无法再像以前那样通过清单和运行时控制其方向或可调整大小属性。

这是第 62 章中涵盖的外形规格工作（Form-Factor Work）在 WM 核心端的内容；决定窗口最终如何调整大小的宽高比和兼容宽高比策略，则存在于同一 `wm` 包中的兄弟类 `AppCompat*`（`AppCompatAspectRatioPolicy`、`AppCompatAspectRatioOverrides`、`AppCompatOrientationPolicy`）中。

### 22.32.6 可通过 RRO 调优的应用兼容开关：相机兼容与自尽恢复

某些应用兼容行为留给 OEM 通过叠加层（Overlay）或运行时资源叠加层（RRO）针对每台设备进行调优，而非在编译时决定。`AppCompatConfiguration` 在构造时从 `frameworks/base/core/res/res/values/config.xml` 读取多个布尔资源，因此重新定义这些布尔值的叠加层可以在不修改框架代码的情况下改变行为。其中三项控制着对大屏和可折叠设备重要的处理方式。

前两项控制着*模拟请求方向*的相机兼容处理。当固定方向的 Activity 在忽略方向请求的显示器上打开相机时，相机传感器缓冲区与应用窗口可能在“哪个方向是上”的问题上不一致，表现为取景器侧向或拉伸。`AppCompatCameraSimReqOrientationPolicy` 将 Activity 适配为其预期的方向，并调整相机和显示器的旋转信号，使其与应用在竖屏手机上看到的一致。两个资源为其设置门控：

```xml
<!-- frameworks/base/core/res/res/values/config.xml, line 6781, 6789 -->
<bool name="config_isCameraCompatSimulateRequestedOrientationTreatmentEnabled">true</bool>
<bool name="config_isCameraCompatSimReqOrientationLandscapeTreatmentEnabled">false</bool>
```

`AppCompatConfiguration` 在第 394 行读取这两项，分别存入 `mIsCameraCompatSimReqOrientationTreatmentEnabled` 和 `mIsCameraCompatLandscapeTreatmentEnabled`。第一个是该处理的主开关，通过 `isCameraCompatSimReqOrientationTreatmentEnabled()` 查询，并汇总到 `isAnyCameraCompatTreatmentEnabled()` 中。第二个将处理扩展到横屏相机（即硬编码竖屏传感器的应用）：根据 `isCameraCompatLandscapeTreatmentEnabled()` 的文档注释，只有当第一个资源也为 true 时才生效，因为两者应用相同的策略。相机 HAL 已返回正确方向缓冲区的 OEM 可以在叠加层中关闭此处理；具有横屏传感器的设备可以选择加入横屏变体。

第三个资源控制着显示器移动期间的*自尽恢复*。`AppCompatDisplayCompatPolicy` 检测到应用在显示器间移动时收到配置更改而自行结束的情况，并在新显示器上重新启动它以保持会话存活。两个内部显示器之间的移动（例如可折叠设备的展开/折叠转换）通常被豁免，因为两个物理面板通常共享大部分配置。当两个面板差异足够大（例如在密度上）导致豁免引起问题时，OEM 可以移除该豁免：

```xml
<!-- frameworks/base/core/res/res/values/config.xml, line 3553 -->
<bool name="config_enableSelfKillRecoveryBetweenInternalDisplays">false</bool>
```

当上一个和新显示器都是 `TYPE_INTERNAL` 时，`onMovedToDisplay()` 会短路返回，除非 `AppCompatConfiguration.isSelfKillRecoveryBetweenInternalDisplaysEnabled()`（由该资源支持）返回 `true`，在这种情况下，折叠转换也将经历与移动到外接显示器相同的 `SelfKillStateMachine` 流程。同一个策略类还针对进出虚拟计算机控制显示器的移动，在用于游戏的显示器兼容模式之上，命名了一种计算机控制兼容模式（Computer Control Compat Mode）。

---
## 22.33 动手实践：跟踪与调试

本节提供了观察 Activity（活动）与窗口管理系统实际运行情况的动手练习。

### 22.33.1 练习 1：使用 dumpsys 检查窗口层次结构

**目标**：检查实时的窗口层次结构，理解容器树。

**步骤 1：导出窗口层次结构**

```bash
# Full window dump
adb shell dumpsys window windows

# More concise -- just the hierarchy
adb shell dumpsys window containers
```

**步骤 2：理解输出**

`dumpsys window containers` 的输出会以缩进深度显示 WindowContainer（窗口容器）树。下面是一个带注释的示例：

```
ROOT type=undefined mode=fullscreen override-mode=undefined
  #0 Display 0 name="Built-in Screen"
    #2 Leaf:36:36 type=undefined
      #0 WindowToken{...} type=2024        <-- Navigation bar
    #1 DefaultTaskDisplayArea type=undefined
      #2 Task=1 type=home mode=fullscreen   <-- Home task
        #0 Task=7 type=home
          #0 ActivityRecord{... com.android.launcher3/.Launcher}
            #1 Window{... com.android.launcher3/...Launcher}
      #1 Task=42 type=standard             <-- App task
        #0 ActivityRecord{... com.android.settings/.Settings}
          #0 Window{... com.android.settings/.Settings}
      #0 Task=2 type=recents                <-- Recents
    #0 Leaf:0:1 type=undefined
      #0 WindowToken{...} type=2013        <-- Wallpaper
```

**步骤 3：转储 Activity 堆栈**

```bash
# Activity-focused dump
adb shell dumpsys activity activities
```

这会显示：

- 所有显示区域及其任务栈
- 每个任务包含的 Activity
- Activity 状态（RESUMED、PAUSED、STOPPED 等）
- Activity 的标志位和启动模式

**步骤 4：检查特定 Activity**

```bash
# Dump details for a specific package
adb shell dumpsys activity activities | grep -A 20 "com.android.settings"
```

### 22.33.2 练习 2：监控 Activity 生命周期事件

**目标**：实时观察生命周期转换。

```bash
# Monitor ActivityManager events
adb logcat -s ActivityManager:I ActivityTaskManager:I

# Or use the more detailed WM tags
adb logcat -s "WindowManager:V" "ActivityTaskManager:V"
```

启动一个 Activity 并观察日志输出：

```
I ActivityTaskManager: START u0 {cmp=com.android.settings/.Settings} from uid 2000
I ActivityTaskManager: Displayed com.android.settings/.Settings: +412ms
```

### 22.33.3 练习 3：检查进程优先级

**目标**：观察运行中进程的 OOM adj（内存调整值）。

```bash
# View all processes and their OOM adj
adb shell dumpsys activity oom

# Or get the raw values from procfs
adb shell cat /proc/<pid>/oom_score_adj
```

`dumpsys activity oom` 的输出会按 OOM adj 桶对进程进行分组：

```
  FOREGROUND (0):
    proc #0: fore  T/A/T  trm: 0 12345:com.android.launcher3/u0a54 (top-activity)

  VISIBLE (100):
    proc #1: vis   A/S/-  trm: 0 12346:com.android.systemui/u0a38 (vis-activity)

  PERCEPTIBLE (200):
    proc #2: prcp  S/-/-  trm: 0 12347:com.android.music/u0a67 (fg-service)

  CACHED (900+):
    proc #5: cch+5 B/-/-  trm: 0 12350:com.example.app/u0a94 (cch-activity)
```

### 22.33.4 练习 4：强制触发配置变更

**目标**：观察框架如何处理配置变更。

```bash
# Rotate the screen
adb shell settings put system accelerometer_rotation 0
adb shell settings put system user_rotation 1  # landscape

# Watch the logs
adb logcat -s ActivityManager:I | grep -i config
```

你将看到：

1. 检测到配置变更
2. Activity 被销毁并重新创建（除非它们自己处理了该变更）
3. 窗口布局重新计算

### 22.33.5 练习 5：使用 am 命令检查任务状态

```bash
# List all tasks
adb shell am stack list

# Get task details
adb shell dumpsys activity recents

# Start an activity in a specific task
adb shell am start --task <taskId> -n com.android.settings/.Settings

# Move a task to front
adb shell am task focus <taskId>

# Remove a task
adb shell am task remove <taskId>
```

### 22.33.6 练习 6：使用 wm 命令检查窗口（Window Inspector）

```bash
# Get display info
adb shell wm size
adb shell wm density

# Override display size (useful for testing)
adb shell wm size 1080x1920
adb shell wm density 480

# Reset overrides
adb shell wm size reset
adb shell wm density reset

# Get surface flinger state
adb shell dumpsys SurfaceFlinger --list
```

### 22.33.7 给框架开发者的调试技巧

1. **启用详细的 WM 日志**：
   ```bash
   adb shell wm logging enable-text WM_DEBUG_ADD_REMOVE
   adb shell wm logging enable-text WM_DEBUG_FOCUS
   adb shell wm logging enable-text WM_DEBUG_STARTING_WINDOW
   ```

2. **抓取包含所有状态的 bug 报告**：
   ```bash
   adb bugreport > bugreport.zip
   ```
   bug 报告包含所有相关服务的完整 `dumpsys` 输出。

3. **使用 `am monitor` 监控生命周期事件**：
   ```bash
   adb shell am monitor
   ```
   这会打开一个交互式监控器，显示 Activity 生命周期事件，并允许阻止 Activity（在测试 ANR 处理时很有用）。

4. **跟踪特定的 Binder 调用**：
   ```bash
   adb shell atrace -t 5 am wm view > trace.txt
   ```

5. **检查 Surface 层次结构**：
   ```bash
   adb shell dumpsys SurfaceFlinger
   ```
   这会显示所有 Surface 层、它们的 Z 序以及缓冲区状态。

### 22.33.8 练习 7：检查桌面窗口化与 OOM 状态

**目标**：观察 Android 17 的桌面窗口化和进程状态机制。

```bash
# Is desktop windowing available on this build?
adb shell dumpsys window | grep -i desktop

# List tasks and their windowing modes (look for freeform mode)
adb shell dumpsys activity activities | grep -E "mode=|windowingMode"

# Force a task into freeform (on a device that supports desktop mode)
adb shell am stack list
adb shell wm set-multi-window-config   # inspect current multi-window config

# Process priorities now reported via the Process State Controller
adb shell dumpsys activity oom

# Check connected/external displays
adb shell dumpsys display | grep -E "Display id|mType|flags"
```

`dumpsys activity oom` 的输出仍然会打印 OOM adj 桶（`FOREGROUND`、`VISIBLE`、`PERCEPTIBLE`、`CACHED` 等），但在 Android 17 中，这些值由 `com.android.server.am.psc` 包内的 `OomAdjusterImpl` 计算，常量则来自 `psc/Constants.java`。

---
## 概述

在本章中，我们深入探讨了 Android 的 Activity 与窗口管理的三大支柱：

1. **AMS 与 ATMS 架构**：历史上，服务被拆分为进程管理（`com.android.server.am` 中的 AMS，约 21,200 行）与 Activity/任务管理（`com.android.server.wm` 中的 ATMS，约 8,450 行）。AMS 使用自己的 `ActivityManagerGlobalLock` 以及 `mProcLock`，而 ATMS 与 WMS 共享 `WindowManagerGlobalLock`。这把共享锁消除了 Activity 与窗口操作之间的死锁，同时确保了耦合状态变更的原子性。

2. **Activity 生命周期**：`ActivityRecord.State` 枚举定义了从 `INITIALIZING` 到 `DESTROYED` 的 11 种状态，外加 `RESTARTING_PROCESS`。`ClientLifecycleManager` 通过 `ClientTransaction` 对象驱动客户端进程中的状态转换。框架侧的各类超时时间可防范应用程序无响应：500ms 暂停、11s 停止、10s 销毁、10s 空闲。

3. **容器层级**：构建于 `WindowContainer`（第 117 行）之上，这棵统一的树从 `RootWindowContainer` 开始，依次经过 `DisplayContent`（继承自 `RootDisplayArea`）、`DisplayArea`、`TaskDisplayArea`、`Task`（继承 `TaskFragment`）、`TaskFragment`（继承 `WindowContainer`）、`ActivityRecord`（继承 `WindowToken`），直到 `WindowState`。这一优雅的设计意味着 Activity 本身就是窗口令牌，移除一个容器会自动移除其所有子孙节点。

4. **窗口添加流程**：从 `WindowManager.addView()` 开始，经由 `ViewRootImpl.setView()`、`Session.addToDisplay()`（Binder IPC），最终到达 `WMS.addWindow()`（第 1672 行），并在此内进行充分的验证（每种窗口类型的令牌检查、权限校验、显示访问控制、重复检测）和设置（`WindowState` 创建、`InputChannel` 对、Surface 分配、策略配置）。在 Android 17 中，IME-窗口附着路径会解析一个 `ImeWindowToken`，以在工作资料切换场景下存活。

5. **WMS 架构**：这项约 11,600 行的服务，拥有 `mWindowMap`（全局窗口注册表）、`mSessions`（每进程连接）、显示线程模型、五种焦点更新模式、`WindowSurfacePlacer` 布局引擎，以及按 critical/high/normal 优先级收集诊断数据的 `PriorityDumper`。

6. **Intent 解析与启动管线**：从 `ATMS.startActivityAsUser()`（第 1302 行）进入 `ActivityStarter` 管线：`execute()`（第 837 行，指标统计 + HeavyWeight 检查） -> `executeRequest()`（第 1087 行，验证 + 权限 + 拦截器 + BAL 检查 + ActivityRecord 创建） -> `startActivityInner()`（第 2015 行，`computeLaunchingTaskFlags()` + `computeTargetTask()` + 任务复用/创建 + resume）。五种启动模式、300 权重的任务限制、拦截器链，以及移至前台的决策逻辑。

7. **进程管理（psc 重构）**：在 Android 17 中，OOM 调整机制移入了新的 `com.android.server.am.psc` 包。OOM adj 阶梯从 `SYSTEM_ADJ`（-900）到 `FOREGROUND_APP_ADJ`（0）再到 `CACHED_APP_MAX_ADJ`（999），以及六个调度组，现在均位于 `psc/Constants.java` 中。AMS 构建一个 `ProcessStateController`，并从中获取 `OomAdjuster`（现已成为抽象类，由 `OomAdjusterImpl` 实现基于图的重要性模型）。进程启动通过 `ProcessList.startProcess()`（第 2505 行）从 Zygote（常规、应用或 WebView）Fork。通过本地套接字，使用 12 种二进制协议命令与 LMKD 通信。`CachedAppOptimizer` 冻结器用于缓存进程的功耗优化。

8. **高级主题**：`setState()` 的副作用以及与电量/使用统计的集成。递归的 `resumeTopActivity` 管线以及“先暂停后恢复”协议。`recycleTask()` 机制与 Intent 标志处理。多窗口 / TaskFragment 架构。启动窗口（闪屏）系统。`WindowSurfacePlacer` 布局循环。配置变更的传播。ANR 检测超时。锁定任务模式强制。最近任务持久化系统。通过 `ensureActivitiesVisible()`（现已重构至 `WindowContainerVisibilityHelper`）进行可见性计算。Shell 转场（Android 13+）及其动画控制器。经由 `InputChannel` Socket 对的输入分发连接。以及贯穿整个系统的设计模式：容器树、对象池、两阶段提交、延迟执行，以及不可伪造的 Binder 令牌。

9. **桌面窗口化（Android 17）**：不断成熟的桌面窗口化路径，受 `DesktopModeFlags`/`DesktopExperienceFlags` 和 `DesktopModeHelper.canEnterDesktopMode()` 的开关控制，并通过 `DesktopModeLaunchParamsModifier` 和 `DesktopModeBoundsCalculator` 实现服务端启动定位，外加通过专用标志枚举跟踪的连接显示器与多桌面相关工作。

下一章将深入剖析窗口系统的机制——帧如何计算、Surface 如何管理，以及新的 Shell 转场系统如何在 Activity 与任务之间编排流畅的动画。