# 第 30 章：后台任务调度

后台工作是移动操作系统中永恒的张力。用户希望邮件能同步、照片能备份、新闻推送能刷新、通知能及时送达。但每次后台操作都会消耗电池、占用网络带宽，并与前台应用争夺 CPU 和内存。将这一点乘以典型设备上安装的数百个应用，便会演变成一场公地悲剧：每个应用的后台工作单独来看都合情合理，但累积起来却会严重损害电池续航。

Android 对此的应对措施经过十多年愈发严格的限制而不断演进。本章将追溯整个后台执行基础设施：Android 8.0 引入的执行限制、以约束感知调度器取代临时后台任务的 JobScheduler、处理基于时间的唤醒的 AlarmManager、WorkManager 抽象层、前台服务及其不断变化的要求，以及限制隐式唤醒的广播限制。

---
## 30.1 后台执行限制

Android 8.0（Oreo，API 26）引入了平台历史上最严格的「后台执行（background execution）」限制。在 Oreo 之前，任何应用都可以在后台启动服务、注册广播接收器并执行工作，几乎不受限制。其结果是电池续航差、系统性能下降。

### 30.1.1 Oreo 之前的问题

在 Android 8.0 之前，后台滥用现象十分普遍：

- 应用启动了长期运行的服务，持久不停止
- 数十个应用注册了相同的隐式广播（例如 `CONNECTIVITY_CHANGED`），导致广播风暴，唤醒所有注册的应用
- 后台服务无协调地消耗 CPU、内存和网络
- 用户无法了解哪些应用在后台消耗资源

### 30.1.2 后台服务限制

从 Android 8.0 开始，目标 API 26+ 的应用受到以下限制：

1. **后台服务限制**：处于后台的应用不能自由调用 `startService()`。如果应用不在前台（没有可见的 Activity、未运行前台服务），调用 `startService()` 会抛出 `IllegalStateException`。

2. **允许的替代方案**：
   - `startForegroundService()` —— 启动一个必须在 5 秒内发布通知的服务
   - `JobScheduler.schedule()` —— 调度受约束的工作
   - `WorkManager.enqueue()` —— 调度可延迟的工作（AndroidX）

```mermaid
flowchart TD
    A["App wants to do<br/>background work"] --> B{"Is app in<br/>foreground?"}
    B -->|Yes| C["startService() OK"]
    B -->|No| D{"What kind<br/>of work?"}
    D -->|"Time-sensitive,<br/>user-visible"| E["startForegroundService()<br/>+ notification within 5s"]
    D -->|"Deferrable,<br/>constraint-dependent"| F["JobScheduler.schedule()"]
    D -->|"Deferrable,<br/>needs guarantees"| G["WorkManager.enqueue()"]
    D -->|"Exact time<br/>needed"| H["AlarmManager<br/>(with restrictions)"]
    D -->|"Event-driven"| I["BroadcastReceiver<br/>(limited implicit)"]

    style B fill:#fff3e0
    style E fill:#e8f5e9
    style F fill:#e8f5e9
    style G fill:#e8f5e9
```

### 30.1.3 前台状态定义

系统将满足以下任一条件的应用定义为「前台（in the foreground）」：

| 条件 | 示例 |
|------|------|
| 有可见的 Activity | 应用正在打开并显示在屏幕上 |
| 有前台 Service | 音乐播放器、导航、文件上传 |
| 通过前台应用连接 | 被前台应用使用的 ContentProvider |
| 处于临时允许列表 | 刚刚收到高优先级 FCM 消息 |

具体的前台/后台状态由 `ActivityManagerService` 及其为每个应用 UID 维护的 `UidRecord` 跟踪。

### 30.1.4 应用待机分组

Android 9.0（Pie，API 28）引入了「应用待机分组（App Standby Buckets）」，根据用户使用每个应用的频率和最近一次使用时间，进一步划分了后台限制级别：

| 分组 | 条件 | 任务延迟 | 闹钟延迟 |
|------|------|----------|----------|
| **Active** | 当前正在使用或最近刚使用 | 无限制 | 无限制 |
| **Working Set** | 定期使用，当前不活跃 | 最多延迟 2 小时 | 最多延迟 6 分钟 |
| **Frequent** | 经常使用但不是每天使用 | 最多延迟 8 小时 | 最多延迟 30 分钟 |
| **Rare** | 极少使用 | 最多延迟 24 小时 | 最多延迟 2 小时 |
| **Restricted** | 用户交互极少，耗电高 | 最多延迟 24 小时，每天 1 个任务 | 最多延迟 24 小时 |

分组分配由 `UsageStatsManagerInternal` 和 `AppStandbyInternal` 管理：

```java
// Bucket indices defined in JobSchedulerService
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     JobSchedulerService.java
public static final int ACTIVE_INDEX = 0;
public static final int WORKING_INDEX = 1;
public static final int FREQUENT_INDEX = 2;
public static final int RARE_INDEX = 3;
public static final int NEVER_INDEX = 4;
public static final int RESTRICTED_INDEX = 5;
public static final int EXEMPTED_INDEX = 6;
```

### 30.1.5 低耗电模式与应用待机

Android 6.0 引入了「低耗电模式（Doze mode）」，当设备静止、未插电且屏幕关闭较长时间时，限制后台活动。Android 7.0 增加了「边走边低耗电（Doze on the go）」，在屏幕关闭时（即使设备在移动）激活。

```mermaid
stateDiagram-v2
    [*] --> Active: Screen on
    Active --> Idle: Screen off +<br/>stationary +<br/>unplugged
    Idle --> IdleMaintenance: Maintenance window
    IdleMaintenance --> Idle: Window ends
    Idle --> Active: Screen on /<br/>motion / charging

    state Idle {
        [*] --> LightDoze: Screen off
        LightDoze --> DeepDoze: Extended idle
    }

    note right of Idle
        In Doze:
        - No network access
        - No JobScheduler
        - No syncs
        - Alarms deferred
        - No wakelocks
    end note
```

在低耗电期间，系统会：

- 延迟所有闹钟（`setAlarmClock()` 和白名单中的精确闹钟除外）
- 阻止网络访问
- 挂起任务和同步
- 忽略唤醒锁
- 定期打开「维护窗口（maintenance windows）」，期间可执行延迟的工作

### 30.1.6 省电模式

省电模式（用户手动开启或低电量时自动触发）会增加进一步限制：

- 减少后台网络访问
- 延迟任务和闹钟
- 降低定位精度
- 限制后台 CPU 使用
- 限制视觉特效（动画、动态壁纸）

### 30.1.7 后台限制的历史演进

| Android 版本 | API | 主要限制 |
|--------------|-----|----------|
| 6.0 (Marshmallow) | 23 | 低耗电模式、应用待机 |
| 7.0 (Nougat) | 24 | 边走边低耗电、有限隐式广播 |
| 8.0 (Oreo) | 26 | 后台服务限制、广播限制 |
| 9.0 (Pie) | 28 | 应用待机分组 |
| 10 (Q) | 29 | 后台启动 Activity 限制 |
| 11 (R) | 30 | 前台服务类型要求 |
| 12 (S) | 31 | 精确闹钟限制、从后台启动前台服务 |
| 12L | 32 | 进一步的前台服务限制 |
| 13 (T) | 33 | 按应用语言、精细化运行时权限 |
| 14 (U) | 34 | 强制执行前台服务类型、限制 `SCHEDULE_EXACT_ALARM` |
| 15 (V) | 35 | `dataSync` 前台服务 6 小时超时 |
| 16 | 36 | 用户发起的任务（UIJ）通知集中管理、限制 UIJ 通知关闭 |
| 17 | 37 | 新增 `getPendingJobReasons*()` 诊断、废弃任务检测、按网络连接批量处理、Perfetto 任务跟踪、alarm 之前启动用户 |
## 30.2 JobScheduler

JobScheduler 是 Android 用于调度可延迟后台工作的主要机制。它在 Android 5.0（API 21）中引入，允许应用声明需要完成的*工作*及*所需条件*，而由系统决定*何时*执行。这使得系统能够批量处理工作，将其推迟到最佳时机（例如充电且连接 Wi-Fi 时），并强制执行待机存储分区配额。

### 30.2.1 架构概览

```mermaid
graph TD
    subgraph "Application Process"
        APP["App Code"] --> JS_CLIENT["JobScheduler<br/>(client proxy)"]
        JOB_SERVICE["JobService<br/>(app-defined)"]
    end

    subgraph "System Server (JobScheduler APEX)"
        JS_CLIENT -->|"Binder IPC<br/>schedule(JobInfo)"| JSS["JobSchedulerService"]
        JSS --> JOB_STORE["JobStore<br/>(persistence)"]
        JSS --> CONTROLLERS["StateControllers"]
        JSS --> CONCURRENCY["JobConcurrencyManager"]
        JSS --> PENDING["PendingJobQueue"]

        CONTROLLERS --> CONN["ConnectivityController"]
        CONTROLLERS --> TIME["TimeController"]
        CONTROLLERS --> IDLE["IdleController"]
        CONTROLLERS --> BATT["BatteryController"]
        CONTROLLERS --> STORAGE["StorageController"]
        CONTROLLERS --> QUOTA["QuotaController"]
        CONTROLLERS --> FLEX["FlexibilityController"]
        CONTROLLERS --> BG["BackgroundJobsController"]
        CONTROLLERS --> DI["DeviceIdleJobsController"]
        CONTROLLERS --> CONTENT["ContentObserverController"]
        CONTROLLERS --> COMPONENT["ComponentController"]
        CONTROLLERS --> PREFETCH["PrefetchController"]

        CONCURRENCY -->|"Bind to service"| JOB_SERVICE
    end

    style JSS fill:#e1f5fe
    style CONTROLLERS fill:#fff3e0
```

关键组件均位于 JobScheduler APEX 模块内：

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/`

### 30.2.2 JobSchedulerService

`JobSchedulerService` 是中央协调器。它扩展了 `SystemService` 并实现了两个监听器接口：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     JobSchedulerService.java
public class JobSchedulerService extends com.android.server.SystemService
        implements StateChangedListener, JobCompletedListener {

    public static final String TAG = "JobScheduler";

    /** The default maximum number of jobs that we allow an app to schedule */
    private static final int DEFAULT_MAX_JOBS_PER_APP = 150;

    /** Master list of jobs. */
    final JobStore mJobs;

    /** List of controllers that will notify this service of updates to jobs. */
    final List<StateController> mControllers;

    /** Queue of pending jobs ready to execute. */
    private final PendingJobQueue mPendingJobQueue = new PendingJobQueue();

    /** Manages concurrent job execution slots. */
    final JobConcurrencyManager mConcurrencyManager;

    // ...
}
```

关键常量和限制：

- **DEFAULT_MAX_JOBS_PER_APP = 150**：默认情况下每个应用最多可调度 150 个作业。实际上限通过构造函数传入，因此是可配置的，而不是硬编码的 `MAX_JOBS_PER_APP` 常量。
- **NUM_COMPLETED_JOB_HISTORY = 20**：系统会记录最近完成的最多 20 个作业，用于调试。

构造函数中还连接了一个 `JobPerfettoTracer`（参见 §30.7），以便将每个作业的生命周期输出到 Perfetto 跟踪中：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     JobSchedulerService.java
this(context, DEFAULT_MAX_JOBS_PER_APP, null, JobPerfettoTracer.create());
```

### 30.2.3 JobInfo：声明工作与约束

应用使用 `JobInfo.Builder` 来描述作业：

```java
JobInfo jobInfo = new JobInfo.Builder(JOB_ID,
        new ComponentName(context, MyJobService.class))
    // Constraints
    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_UNMETERED)
    .setRequiresCharging(true)
    .setRequiresDeviceIdle(true)
    .setRequiresBatteryNotLow(true)
    .setRequiresStorageNotLow(true)

    // Timing
    .setMinimumLatency(15 * 60 * 1000)     // Don't run for at least 15 min
    .setOverrideDeadline(60 * 60 * 1000)    // Must run within 1 hour
    .setPeriodic(24 * 60 * 60 * 1000)       // Repeat every 24 hours

    // Persistence
    .setPersisted(true)  // Survive reboots

    // Content triggers
    .addTriggerContentUri(
        new JobInfo.TriggerContentUri(
            MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
            JobInfo.TriggerContentUri.FLAG_NOTIFY_FOR_DESCENDANTS))

    // Backoff policy
    .setBackoffCriteria(30_000, JobInfo.BACKOFF_POLICY_EXPONENTIAL)

    // Expedited job (API 31+)
    .setExpedited(true)

    // Estimated network usage
    .setEstimatedNetworkBytes(
        5 * 1024 * 1024,   // 5 MB download
        1024 * 1024)        // 1 MB upload

    .build();

// Schedule the job
JobScheduler scheduler = context.getSystemService(JobScheduler.class);
int result = scheduler.schedule(jobInfo);
// result == JobScheduler.RESULT_SUCCESS or RESULT_FAILURE
```

### 30.2.4 约束类型

约束系统是 JobScheduler 核心价值所在。每个约束由一个专用的 `StateController` 管理：

| 约束 | 控制器 | 源文件 |
|-----------|-----------|------------|
| 网络类型/连接状态 | `ConnectivityController` | `controllers/ConnectivityController.java` |
| 时间（延迟、截止时间、周期性） | `TimeController` | `controllers/TimeController.java` |
| 设备空闲 | `IdleController` | `controllers/IdleController.java` |
| 充电/电量不低 | `BatteryController` | `controllers/BatteryController.java` |
| 存储空间不低 | `StorageController` | `controllers/StorageController.java` |
| 内容 URI 变化 | `ContentObserverController` | `controllers/ContentObserverController.java` |
| 配额强制执行 | `QuotaController` | `controllers/QuotaController.java` |
| 灵活性 | `FlexibilityController` | `controllers/FlexibilityController.java` |
| 后台限制 | `BackgroundJobsController` | `controllers/BackgroundJobsController.java` |
| 低电耗模式 | `DeviceIdleJobsController` | `controllers/DeviceIdleJobsController.java` |
| 应用组件启用 | `ComponentController` | `controllers/ComponentController.java` |
| 预取时机 | `PrefetchController` | `controllers/PrefetchController.java` |

所有控制器源文件位于：

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/`

部分控制器（`BatteryController`、`ConnectivityController`、`IdleController`）并未直接扩展 `StateController`，而是扩展了 `RestrictingController`。`RestrictingController` 增加了两个钩子——`startTrackingRestrictedJobLocked()` 和 `stopTrackingRestrictedJobLocked()`——以便这些控制器同时跟踪所属应用处于「受限（RESTRICTED）」待机存储分区中的作业，此类作业对约束的要求更为严格。`IdleController` 的空闲检测管道位于 `controllers/idle/` 子包中（`DeviceIdlenessTracker`、`CarIdlenessTracker` 以及 `IdlenessTracker`/`IdlenessListener` 接口），这使得同一控制器能够在手持设备和车载设备上使用不同的「空闲」定义。

### 30.2.5 StateController 架构

所有控制器都扩展了抽象的 `StateController` 基类：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     controllers/StateController.java
public abstract class StateController {
    protected final JobSchedulerService mService;
    protected final StateChangedListener mStateChangedListener;
    protected final Context mContext;
    protected final Object mLock;

    /**
     * Implement the logic here to decide whether a job should be
     * tracked by this controller.
     */
    public abstract void maybeStartTrackingJobLocked(
            JobStatus jobStatus, JobStatus lastJob);

    /**
     * Remove job from this controller's tracking.
     */
    public abstract void maybeStopTrackingJobLocked(
            JobStatus jobStatus, JobStatus lastJob);

    /**
     * Called when a controller's state changes to evaluate
     * which jobs are now ready.
     */
    public void evaluateStateLocked(JobStatus jobStatus) {}
}
```

每个控制器跟踪一组作业，并在 `JobStatus` 对象上维护满足状态位。当控制器的状态发生变化（例如设备连接到 Wi-Fi）时，它会通过 `StateChangedListener` 接口通知 `JobSchedulerService`，从而触发对待处理作业的重新评估。

### 30.2.6 JobStatus：内部作业表示

`JobStatus` 是调度作业的内部表示。它将原始的 `JobInfo` 与控制器跟踪的运行时状态聚合在一起：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     controllers/JobStatus.java

/**
 * Uniquely identifies a job internally.
 * Created from the public JobInfo object when it lands on the scheduler.
 * Contains current state of the requirements of the job, as well as a
 * function to evaluate whether it's ready to run.
 */
public final class JobStatus {
    // Explicit constraints share the JobInfo.CONSTRAINT_FLAG_* low bits
    public static final int CONSTRAINT_CHARGING = JobInfo.CONSTRAINT_FLAG_CHARGING;      // 1 << 0
    public static final int CONSTRAINT_BATTERY_NOT_LOW =
            JobInfo.CONSTRAINT_FLAG_BATTERY_NOT_LOW;                                     // 1 << 1
    public static final int CONSTRAINT_IDLE = JobInfo.CONSTRAINT_FLAG_DEVICE_IDLE;       // 1 << 2
    public static final int CONSTRAINT_STORAGE_NOT_LOW =
            JobInfo.CONSTRAINT_FLAG_STORAGE_NOT_LOW;                                     // 1 << 3

    // The remaining explicit constraints occupy the high bits
    public static final int CONSTRAINT_TIMING_DELAY = 1 << 31;
    public static final int CONSTRAINT_DEADLINE = 1 << 30;
    public static final int CONSTRAINT_CONNECTIVITY = 1 << 28;
    public static final int CONSTRAINT_CONTENT_TRIGGER = 1 << 26;

    // Implicit constraints the system adds on top of what the app requested
    public static final int CONSTRAINT_DEVICE_NOT_DOZING = 1 << 25;        // Implicit
    public static final int CONSTRAINT_WITHIN_QUOTA = 1 << 24;             // Implicit
    public static final int CONSTRAINT_PREFETCH = 1 << 23;
    public static final int CONSTRAINT_BACKGROUND_NOT_RESTRICTED = 1 << 22; // Implicit
    public static final int CONSTRAINT_FLEXIBLE = 1 << 21;                  // Implicit

    // The job is ready when all required constraints are satisfied
    public boolean isReady() {
        return isReady(mSatisfiedConstraintsOfInterest);
    }
}
```

低四位（`CONSTRAINT_CHARGING`、`CONSTRAINT_BATTERY_NOT_LOW`、`CONSTRAINT_IDLE`、`CONSTRAINT_STORAGE_NOT_LOW`）与应用直接设置的 `JobInfo.CONSTRAINT_FLAG_*` 值共享；高位则包含时机、连接状态和内容触发约束，以及系统无论应用请求与否都会叠加的*隐式*约束（`CONSTRAINT_DEVICE_NOT_DOZING`、`CONSTRAINT_WITHIN_QUOTA`、`CONSTRAINT_BACKGROUND_NOT_RESTRICTED`、`CONSTRAINT_FLEXIBLE`）。这就是为什么即使一个作业只设置了网络约束，它仍可能处于待处理状态：低电耗模式、配额和后台限制也是约束，由各自的控制器评估。

### 30.2.7 作业调度流程

```mermaid
sequenceDiagram
    participant App as Application
    participant JS as JobScheduler (client proxy)
    participant JSS as JobSchedulerService
    participant Store as JobStore
    participant Controllers as StateControllers
    participant Queue as PendingJobQueue
    participant CM as ConcurrencyManager
    participant Service as JobService (app process)

    App->>JS: schedule(JobInfo)
    JS->>JSS: schedule(JobInfo) [Binder IPC]
    JSS->>JSS: Validate JobInfo<br/>(permissions, limits)
    JSS->>Store: Add JobStatus
    Store->>Store: Persist to XML<br/>(/data/system/job/jobs.xml)

    JSS->>Controllers: maybeStartTrackingJobLocked()

    Note over Controllers: Time passes...<br/>Constraints become satisfied

    Controllers->>JSS: onControllerStateChanged()
    JSS->>JSS: Evaluate ready jobs
    JSS->>Queue: Add ready jobs
    Queue->>CM: assignJobsToContexts()
    CM->>Service: bindService() + onStartJob()

    Service-->>CM: jobFinished(needsReschedule)
    CM->>JSS: onJobCompleted()
    JSS->>Store: Remove or reschedule
```

### 30.2.8 JobStore：持久化

`JobStore` 将调度作业持久化到 XML 文件中，以便在重启后依然保留：

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobStore.java`

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     JobStore.java
package com.android.server.job;

// Jobs are stored at /data/system/job/jobs.xml
// The format is XML with each job's constraints, timing, and metadata
```

该文件使用 `AtomicFile` 原子写入，以防止意外关机期间发生损坏。在启动时，`JobStore` 会读取此文件，恢复所有持久化作业（即使用 `setPersisted(true)` 创建的作业）。

### 30.2.9 ConnectivityController：网络约束

`ConnectivityController` 跟踪网络状态并评估每个作业的网络约束是否满足：

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/ConnectivityController.java`

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     controllers/ConnectivityController.java
package com.android.server.job.controllers;

// Tracks network types: NONE, ANY, UNMETERED, NOT_ROAMING, CELLULAR
// Uses ConnectivityManager.NetworkCallback to monitor changes
// Evaluates NetworkCapabilities for each job's requirements
```

控制器向 `ConnectivityManager` 注册一个 `NetworkCallback`，并在网络状态变化时重新评估所有跟踪的作业。它还会考虑应用的数据节省程序状态和计量网络策略。

### 30.2.10 QuotaController：执行配额

`QuotaController` 根据待机存储分区分配强制执行每个应用的执行时间配额：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     controllers/QuotaController.java

// Legacy quota windows and limits per standby bucket:
// Active:     10 min / 10 min window  (effectively unlimited)
// Working:    10 min / 2 hour window
// Frequent:   10 min / 8 hour window
// Rare:       10 min / 24 hour window
// Restricted: 10 min / 24 hour window, max 10 jobs
```

配额系统在滚动时间窗口内跟踪作业的累计执行时间。当应用超出其配额时，其作业将被推迟，直到窗口向前滚动到新配额可用为止。

这些数字是*默认值*，而非常量。`QuotaController.QcConstants` 从 `DeviceConfig` 命名空间读取每个配额值，因此 Google 可以在不更改框架的情况下针对每个版本进行调整。源码中并排保留了三代默认值——`DEFAULT_LEGACY_*`、`DEFAULT_CURRENT_*` 和 `DEFAULT_LATEST_*`——在运行时选择激活的那一组。在 Android 17 源码树中，“当前”/“最新”默认值相比旧版值显著放宽了时间窗口：

| 存储分区 | 旧版允许量 / 时间窗口 | 当前/最新允许量 / 时间窗口 |
|--------|------------------------|---------------------------------|
| Active（活跃） | 10 分钟 / 10 分钟 | 20 分钟 / 60 分钟 |
| Working（工作） | 10 分钟 / 2 小时 | 10 分钟 / 4 小时 |
| Frequent（频繁） | 10 分钟 / 8 小时 | 10 分钟 / 12 小时 |
| Rare（稀有） | 10 分钟 / 24 小时 | 10 分钟 / 24 小时 |
| Restricted（受限） | 10 分钟 / 24 小时，10 个作业 | 10 分钟 / 24 小时，10 个作业 |

快速作业（Expedited Job, EJ）在同一个控制器中拥有单独的预算，其自身按存储分区限制在滚动 24 小时窗口内（例如，`ACTIVE` 为 30 分钟，`WORKING` 为 15 分钟，`FREQUENT`/`RARE` 为 10 分钟，`RESTRICTED` 为 5 分钟），这样快速作业的爆发不会消耗常规作业的配额。

```mermaid
graph TD
    subgraph "Quota Enforcement"
        A["Job requests execution"] --> B{"Check standby<br/>bucket"}
        B --> C["Active<br/>(largest window)"]
        B --> D["Working"]
        B --> E["Frequent"]
        B --> F["Rare / Restricted<br/>(smallest budget)"]

        C --> G{"Within bucket's<br/>allowed-time and<br/>job-count quota?"}
        D --> G
        E --> G
        F --> G

        G -->|Yes| H["Allow execution"]
        G -->|No| I["Defer until quota<br/>replenishes"]
    end
```

### 30.2.11 FlexibilityController

`FlexibilityController` 管理作业时效性与系统效率之间的权衡。它定义了一组 `FLEXIBLE_CONSTRAINTS`——系统范围内的约束包括充电、电量不低和设备空闲，以及作业特定的连接约束——并在作业生命周期的早期将其视为*软性*偏好。新调度的作业最初被要求满足所有这些约束（以便在最高效的时刻执行，例如在空闲状态下充电并连接 Wi-Fi），但随着作业接近截止时间，控制器会逐步放弃这些灵活约束，直到最后备用截止时间时，任何约束都不再需要，作业可以忽略设备状态随时运行。没有显式截止时间的作业会回退到 `FcConfig.DEFAULT_FALLBACK_FLEXIBILITY_DEADLINE_MS`。这就是 JobScheduler 能够在合适时机暂缓低优先级作业，同时又不让它们永远无法执行的原因。

### 30.2.12 JobConcurrencyManager

`JobConcurrencyManager` 控制同时运行的作业数量：

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobConcurrencyManager.java`

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     JobConcurrencyManager.java
package com.android.server.job;

// Manages a pool of JobServiceContext objects (execution slots)
// Balances reserved slots across the WORK_TYPE_* categories
// Total concurrent slots depend on device memory and CPU
```

管理器将正在运行的作业分类到 `WORK_TYPE_*` 位集，并为每种类型预留多个并发执行槽位，确保低优先级工作不会饿死高优先级工作：

| 工作类型常量 | 含义 |
|-------------------|---------|
| `WORK_TYPE_TOP` | 属于处于 `TOP` 进程状态（活跃用户）的应用的作业 |
| `WORK_TYPE_FGS` | 属于处于前台服务状态或更高状态的应用的作业 |
| `WORK_TYPE_UI` | 允许作为用户发起作业（UIJ）运行的作业 |
| `WORK_TYPE_EJ` | 允许作为快速作业运行的作业 |
| `WORK_TYPE_BG` | 活跃用户的普通后台作业 |
| `WORK_TYPE_BGUSER_IMPORTANT` | 属于完全后台用户的 FGS/EJ/UIJ 作业 |
| `WORK_TYPE_BGUSER` | 属于完全后台用户的普通后台作业 |

两种 `BGUSER` 类型用于在多用户设备上拆分当前活跃用户与其他（后台）用户之间的并发性，从而确保后台用户的作业不会挤占前台用户的作业。

### 30.2.13 JobService：应用端实现

应用通过实现 `JobService` 来接收并执行调度的作业：

```java
public class MyJobService extends JobService {

    @Override
    public boolean onStartJob(JobParameters params) {
        // Called on the main thread when the job should start
        // Return true if work is ongoing (async)
        // Return false if work is already complete

        new Thread(() -> {
            try {
                doWork(params);
            } finally {
                // MUST call jobFinished when async work completes
                jobFinished(params, false /* needsReschedule */);
            }
        }).start();

        return true; // Work is asynchronous
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        // Called when the system wants to stop the job
        // (constraint no longer satisfied, or preempted)
        // Return true to reschedule, false to drop

        cancelOngoingWork();
        return true; // Reschedule this job
    }
}
```

该服务必须在清单文件中使用 `BIND_JOB_SERVICE` 权限进行声明：

```xml
<service
    android:name=".MyJobService"
    android:permission="android.permission.BIND_JOB_SERVICE"
    android:exported="false" />
```

### 30.2.14 限制与热节流

`JobRestriction` 类允许系统在常规约束之外，基于设备状况阻止作业执行。当前的限制是热状态：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     restrictions/ThermalStatusRestriction.java
// Blocks jobs when device is in thermal throttling state
```

`ThermalStatusRestriction` 扩展了抽象的 `JobRestriction`。当设备越过热阈值时，它会以 `INTERNAL_STOP_REASON_DEVICE_THERMAL` 停止受影响的作业。在 Android 17 源码树中，它会报告一个*特定*的待处理原因——`PENDING_JOB_REASON_DEVICE_STATE_THERMAL`——而不是旧的通用 `PENDING_JOB_REASON_DEVICE_STATE`，这样查询作业为何卡住的应用现在可以区分热节流与其他设备状态阻塞（参见 §30.7 关于新的待处理原因 API）。

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/restrictions/`

### 30.2.15 调试 JobScheduler

```bash
# Dump all scheduled jobs
adb shell dumpsys jobscheduler

# Dump jobs for a specific package
adb shell dumpsys jobscheduler | grep -A 20 "com.example.myapp"

# Force-run a specific job
adb shell cmd jobscheduler run -f com.example.myapp 42

# View job execution history
adb shell dumpsys jobscheduler | grep "completed"

# Check standby bucket for an app
adb shell am get-standby-bucket com.example.myapp

# Set standby bucket for testing
adb shell am set-standby-bucket com.example.myapp rare
```

---
## 30.3 闹钟管理器（AlarmManager）

`AlarmManager` 是 Android 中最古老的后台调度机制，比 `JobScheduler` 早推出数年。它能在指定时间或延迟后，向应用传递基于时间的回调。与 `JobScheduler` 不同，`AlarmManager` 针对的是*时间准确性*而非*约束满足*。

### 30.3.1 架构（Architecture）

```mermaid
graph TD
    subgraph "Application Process"
        APP["App Code"] --> AM_CLIENT["AlarmManager<br/>(client proxy)"]
        RECEIVER["BroadcastReceiver<br/>or AlarmListener"]
    end

    subgraph "System Server"
        AM_CLIENT -->|"Binder IPC<br/>set(type, time, PI)"| AMS["AlarmManagerService"]
        AMS --> ALARM_STORE["Alarm Store<br/>(in-memory)"]
        AMS --> BATCHING["Alarm Batching<br/>Engine"]
        AMS --> KERNEL["Kernel Timer<br/>(timerfd / RTC)"]

        BATCHING --> POLICIES["Delivery Policies"]
        POLICIES --> APP_STANDBY["App Standby Policy"]
        POLICIES --> BATT_SAVER["Battery Saver Policy"]
        POLICIES --> DOZE["Device Idle Policy"]
    end

    KERNEL -->|"Timer fires"| AMS
    AMS -->|"Deliver alarm"| RECEIVER

    style AMS fill:#e1f5fe
    style BATCHING fill:#fff3e0
```

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/alarm/AlarmManagerService.java`

`AlarmManagerService` 是一个庞大而复杂的服务（超过 5600 行），在 Android 的发展历程中经历过多次重大演变。关键导入（import）揭示了其职责：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/alarm/
//     AlarmManagerService.java
package com.android.server.alarm;

// Key constants from the imports:
import static android.app.AlarmManager.ELAPSED_REALTIME;
import static android.app.AlarmManager.ELAPSED_REALTIME_WAKEUP;
import static android.app.AlarmManager.RTC;
import static android.app.AlarmManager.RTC_WAKEUP;
import static android.app.AlarmManager.FLAG_ALLOW_WHILE_IDLE;
import static android.app.AlarmManager.FLAG_IDLE_UNTIL;
import static android.app.AlarmManager.FLAG_WAKE_FROM_IDLE;
import static android.app.AlarmManager.FLAG_PRIORITIZE;
```

### 30.3.2 闹钟类型（Alarm Types）

Android 支持四种闹钟类型，基于两个维度：时间基准和唤醒行为：

| 类型（Type） | 时间基准（Time Base） | 唤醒设备（Wakes Device） | 用例（Use Case） |
|------|-----------|-------------|----------|
| `RTC_WAKEUP` | 挂钟时间（UTC） | 是 | 日历事件、定时通知 |
| `RTC` | 挂钟时间（UTC） | 否 | 非紧急的定时更新 |
| `ELAPSED_REALTIME_WAKEUP` | 系统启动后经过的时间 | 是 | 周期性检查、心跳 |
| `ELAPSED_REALTIME` | 系统启动后经过的时间 | 否 | 界面计时器、非关键的周期性工作 |

带有 `_WAKEUP` 后缀的变体会将设备从休眠（Doze）中唤醒以传递闹钟。非唤醒闹钟会延迟到设备已经处于唤醒状态时才传递。

### 30.3.3 精确闹钟与不精确闹钟（Exact vs. Inexact Alarms）

这是闹钟调度中最重要的一类区别：

**精确闹钟（Exact alarms）** 在请求的时间精确触发。它们用于面向用户的承诺，例如日历事件通知和用药提醒。

```java
AlarmManager am = context.getSystemService(AlarmManager.class);

// Exact alarm -- fires at the precise time
am.setExact(AlarmManager.RTC_WAKEUP,
    triggerTimeMillis,
    pendingIntent);

// Exact alarm that can fire during Doze
am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP,
    triggerTimeMillis,
    pendingIntent);

// Alarm clock (shown to user, always fires on time)
am.setAlarmClock(
    new AlarmManager.AlarmClockInfo(triggerTimeMillis, showIntent),
    pendingIntent);
```

**不精确闹钟（Inexact alarms）** 允许系统将闹钟与附近的闹钟分批处理，从而减少设备唤醒次数：

```java
// Inexact alarm -- system may batch with nearby alarms
am.set(AlarmManager.ELAPSED_REALTIME_WAKEUP,
    SystemClock.elapsedRealtime() + 30 * 60 * 1000,
    pendingIntent);

// Inexact repeating alarm
am.setInexactRepeating(AlarmManager.ELAPSED_REALTIME_WAKEUP,
    SystemClock.elapsedRealtime() + 60 * 1000,
    AlarmManager.INTERVAL_HALF_HOUR,
    pendingIntent);

// Window alarm -- fires within a time window
am.setWindow(AlarmManager.ELAPSED_REALTIME_WAKEUP,
    triggerTime,
    windowLength,
    pendingIntent);
```

### 30.3.4 精确闹钟限制（Exact Alarm Restrictions，API 31+）

从 Android 12（API 31）开始，精确闹钟需要 `SCHEDULE_EXACT_ALARM` 权限，这是一个用户可撤销的特殊权限：

```xml
<uses-permission android:name="android.permission.SCHEDULE_EXACT_ALARM" />
```

从 Android 14（API 34）开始，对于新安装的应用，该权限**默认不会被授予**。应用必须引导用户进入特殊应用访问页面：

```java
// Check if exact alarms are allowed
if (!alarmManager.canScheduleExactAlarms()) {
    // Direct user to settings
    Intent intent = new Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM);
    startActivity(intent);
}
```

豁免权限的情形：

- 闹钟应用（持有 `SET_ALARM` 权限 + 闹钟角色）
- 系统应用
- 使用 `setAlarmClock()` 的应用（始终豁免，因为它们对用户可见）

`AlarmManagerService` 会跟踪精确闹钟权限状态：

```java
// From AlarmManagerService.java imports
import static com.android.server.alarm.Alarm.EXACT_ALLOW_REASON_ALLOW_LIST;
import static com.android.server.alarm.Alarm.EXACT_ALLOW_REASON_COMPAT;
import static com.android.server.alarm.Alarm.EXACT_ALLOW_REASON_LISTENER;
import static com.android.server.alarm.Alarm.EXACT_ALLOW_REASON_NOT_APPLICABLE;
import static com.android.server.alarm.Alarm.EXACT_ALLOW_REASON_PERMISSION;
import static com.android.server.alarm.Alarm.EXACT_ALLOW_REASON_POLICY_PERMISSION;
import static com.android.server.alarm.Alarm.EXACT_ALLOW_REASON_PRIORITIZED;
```

### 30.3.5 闹钟分批处理（Alarm Batching）

对于不精确闹钟，系统会将附近的闹钟分批处理，以最小化唤醒次数：

```mermaid
gantt
    title Alarm Batching
    dateFormat HH:mm
    axisFormat %H:%M

    section Without Batching
    App A alarm    :a1, 09:00, 1m
    App B alarm    :a2, 09:05, 1m
    App C alarm    :a3, 09:12, 1m
    App D alarm    :a4, 09:18, 1m
    App E alarm    :a5, 09:22, 1m

    section With Batching
    Batch 1 (A+B+C)  :b1, 09:12, 3m
    Batch 2 (D+E)    :b2, 09:22, 2m
```

不再需要唤醒设备 5 次，分批处理可将唤醒次数减少到 2 次。系统会创建时间窗口，并将不精确闹钟对齐到同一窗口边界。`setWindow()` 让开发者对可接受的窗口大小有一定的控制。

### 30.3.6 空闲调度（Idle Dispatch）

`AlarmManagerService` 支持空闲调度闹钟（idle dispatch alarms），这类闹钟仅在 Doze 维护窗口期间触发：

```java
// Flags from AlarmManagerService.java
FLAG_ALLOW_WHILE_IDLE          // Can fire during Doze (with quotas)
FLAG_ALLOW_WHILE_IDLE_COMPAT   // Compat mode for older targeting
FLAG_IDLE_UNTIL                // Schedules the next Doze state transition
FLAG_WAKE_FROM_IDLE            // Can wake device from Doze
FLAG_PRIORITIZE                // Gets priority delivery
```

需要在 Doze 期间触发闹钟的应用可以使用 `setAndAllowWhileIdle()` 或 `setExactAndAllowWhileIdle()`，但这些方法会受到每个应用配额的限制，而不是固定的最小间隔。在 Android 17 的代码树中，`AlarmManagerService.Constants` 的默认值为：针对目标现代 API 级别的应用，允许在 `DEFAULT_ALLOW_WHILE_IDLE_WINDOW`（一小时）内最多传递 `DEFAULT_ALLOW_WHILE_IDLE_QUOTA = 72` 个空闲闹钟；而对于仍使用旧版“兼容”行为的应用，每个窗口内仅允许 `DEFAULT_ALLOW_WHILE_IDLE_COMPAT_QUOTA = 7` 个。所有这些值都可以通过 `DeviceConfig` 调整，因此具体上限可能因版本而异。

### 30.3.7 闹钟传递策略（Alarm Delivery Policies）

多层策略可能延迟闹钟传递：

```mermaid
flowchart TD
    A["Alarm fires at<br/>requested time"] --> B{"Device Idle<br/>(Doze) Policy"}
    B -->|In Doze, not exempt| C["Defer to next<br/>maintenance window"]
    B -->|Not in Doze, or exempt| D{"Battery Saver<br/>Policy"}
    D -->|"Battery Saver on,<br/>not exempt"| E["Defer alarm"]
    D -->|OK| F{"App Standby<br/>Policy"}
    F -->|Bucket limit exceeded| G["Defer alarm"]
    F -->|Within quota| H{"Requester<br/>Policy"}
    H -->|App-specific block| I["Defer alarm"]
    H -->|OK| J["Deliver alarm<br/>to app"]
```

### 30.3.8 基于监听器的闹钟（Listener-Based Alarms）

Android 7.0 引入了 `AlarmManager.OnAlarmListener`，作为在同一进程内传递闹钟时 `PendingIntent` 的替代方案：

```java
AlarmManager am = getSystemService(AlarmManager.class);

// Listener-based alarm (no PendingIntent needed)
am.set(AlarmManager.ELAPSED_REALTIME,
    SystemClock.elapsedRealtime() + 5000,
    "my-alarm-tag",
    () -> {
        // This runs on the specified handler's thread
        Log.d("Alarm", "Alarm fired!");
    },
    handler);
```

基于监听器的闹钟比基于 `PendingIntent` 的闹钟更高效，因为它们避免了构造和传递 `PendingIntent` 所产生的 IPC 开销。不过，它们仅在应用的进程存活时才能正常工作。

### 30.3.9 闹钟管理器与作业调度器（AlarmManager vs. JobScheduler）

| 特性（Feature） | 闹钟管理器（AlarmManager） | 作业调度器（JobScheduler） |
|---------|-------------|-------------|
| 时间精度 | 高（精确/窗口） | 低（延迟到最佳时间） |
| 约束支持 | 无（仅时间） | 丰富（网络、充电、空闲……） |
| 分批处理 | 系统管理（仅针对不精确闹钟） | 系统始终管理 |
| 持久性 | 重启后不保留（除 `setAlarmClock` 外） | `setPersisted(true)` |
| 能效 | 较低（有唤醒） | 较高（批量、延迟） |
| 用例 | 日历事件、闹钟 | 同步、上传、维护 |
| API 级别 | 1+ | 21+ |

**经验法则**：仅在需要在特定时间触发时使用 `AlarmManager`。对于所有其他后台工作，请使用 `JobScheduler` 或 `WorkManager`。

### 30.3.10 调试闹钟管理器（Debugging AlarmManager）

```bash
# Dump all pending alarms
adb shell dumpsys alarm

# Dump alarms for a specific package
adb shell dumpsys alarm | grep -A 5 "com.example.myapp"

# Check exact alarm permission
adb shell appops get com.example.myapp SCHEDULE_EXACT_ALARM

# View alarm statistics
adb shell dumpsys alarm | grep -A 20 "Alarm Stats"

# Force all pending alarms to fire (testing only)
adb shell cmd alarm set-time <epoch_millis>
```

---
## 30.4 WorkManager

WorkManager 是一个 AndroidX 库（不属于 AOSP 核心组件），它为可延迟、有保证的后台工作提供了高级 API。在现代化 Android 应用中，它是**推荐使用的 API**，用于处理大多数后台任务。它抽象了 `JobScheduler`、`AlarmManager` 及其他机制，提供了一个统一且向后兼容的解决方案。

### 30.4.1 为什么需要 WorkManager

后台执行 API 的碎片化给应用开发者带来了问题：

| API 级别 | 可用机制 | 局限性 |
|-----------|-------------------|------------|
| 1-13 | 仅 `AlarmManager` | 无约束条件，无批量处理 |
| 14-20 | `AlarmManager` + 自定义服务 | 无约束 API |
| 21-22 | 引入 `JobScheduler` | 约束条件有限 |
| 23+ | `JobScheduler` + 低电耗模式 | 复杂的交互 |
| 26+ | 后台服务限制 | 旧代码失效 |

WorkManager 抽象了所有这些内容：

```mermaid
flowchart TD
    A["App: WorkManager.enqueue(WorkRequest)"] --> B{API Level?}
    B -->|"API 23+"| C["Use JobScheduler"]
    B -->|"API 14-22"| D["Use AlarmManager +<br/>BroadcastReceiver"]

    C --> E["Work executes when<br/>constraints are met"]
    D --> E

    E --> F{Work succeeded?}
    F -->|Yes| G["Mark complete"]
    F -->|No, retryable| H["Reschedule with<br/>backoff policy"]
    F -->|No, failed| I["Mark failed,<br/>notify observers"]
```

### 30.4.2 核心概念

WorkManager 引入了几个关键抽象：

**WorkRequest**：定义了一个工作单元，包含可选的约束条件和调度：

```java
// One-time work
OneTimeWorkRequest uploadWork = new OneTimeWorkRequest.Builder(UploadWorker.class)
    .setConstraints(new Constraints.Builder()
        .setRequiredNetworkType(NetworkType.UNMETERED)
        .setRequiresCharging(true)
        .build())
    .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
    .addTag("upload")
    .setInputData(new Data.Builder()
        .putString("file_path", "/sdcard/photo.jpg")
        .build())
    .build();

// Periodic work
PeriodicWorkRequest syncWork = new PeriodicWorkRequest.Builder(
        SyncWorker.class, 1, TimeUnit.HOURS)
    .setConstraints(new Constraints.Builder()
        .setRequiredNetworkType(NetworkType.CONNECTED)
        .build())
    .build();
```

**Worker**：实际的工作实现：

```java
public class UploadWorker extends Worker {
    public UploadWorker(Context context, WorkerParameters params) {
        super(context, params);
    }

    @Override
    public Result doWork() {
        String filePath = getInputData().getString("file_path");
        try {
            uploadFile(filePath);
            return Result.success();
        } catch (IOException e) {
            return Result.retry(); // Will be retried with backoff
        }
    }
}
```

**工作链**：组合复杂的工作图：

```java
WorkManager.getInstance(context)
    // First: download data (can run in parallel)
    .beginWith(Arrays.asList(downloadWork1, downloadWork2))
    // Then: process the downloaded data
    .then(processWork)
    // Finally: upload the result
    .then(uploadWork)
    .enqueue();
```

### 30.4.3 架构

```mermaid
graph TD
    subgraph "Application Code"
        APP["App"] --> WM["WorkManager.getInstance()"]
    end

    subgraph "WorkManager Library"
        WM --> IMPL["WorkManagerImpl"]
        IMPL --> PROCESSOR["Processor<br/>(runs Workers)"]
        IMPL --> SCHEDULER["Schedulers"]
        IMPL --> DB["WorkDatabase<br/>(Room / SQLite)"]

        SCHEDULER --> GREEDY["GreedyScheduler<br/>(immediate work)"]
        SCHEDULER --> SYSTEM["SystemJobScheduler<br/>(deferred work)"]
        SCHEDULER --> ALARM["SystemAlarmScheduler<br/>(legacy fallback)"]

        SYSTEM --> JS["JobScheduler<br/>(system service)"]
        ALARM --> AM["AlarmManager<br/>(system service)"]
    end

    subgraph "System Services"
        JS --> JSS["JobSchedulerService"]
        AM --> AMS["AlarmManagerService"]
    end

    style IMPL fill:#e8f5e9
    style DB fill:#fff3e0
```

关键的架构决策：

1. **使用 Room 数据库实现持久化**：WorkManager 将所有工作请求存储在一个 Room（SQLite）数据库中。这确保了工作能够在进程终止或设备重启后继续存在。

2. **调度器委托**：在 API 23+ 上，WorkManager 会为每个延迟的 `WorkRequest` 创建一个 `JobInfo`，并将调度委托给 `JobScheduler`。在更老的 API 上，它使用 `AlarmManager` 配合 `BroadcastReceiver`。

3. **贪心调度器**：对于没有约束条件的工作，WorkManager 的 `GreedyScheduler` 会立即运行工作，无需涉及 `JobScheduler`。

4. **可观察的工作**：WorkManager 返回 `LiveData<WorkInfo>` 或 `Flow<WorkInfo>`，应用程序可以观察这些数据以跟踪工作进度和完成状态。

### 30.4.4 WorkManager 与 JobScheduler 的集成

当 WorkManager 委托给 JobScheduler 时，它会创建一个 `JobInfo`，将 `WorkRequest` 的约束条件映射到对应的属性：

| WorkManager 约束条件 | JobInfo 等价项 |
|----------------------|-------------------|
| `NetworkType.CONNECTED` | `setRequiredNetworkType(NETWORK_TYPE_ANY)` |
| `NetworkType.UNMETERED` | `setRequiredNetworkType(NETWORK_TYPE_UNMETERED)` |
| `requiresCharging()` | `setRequiresCharging(true)` |
| `requiresDeviceIdle()` | `setRequiresDeviceIdle(true)` |
| `requiresBatteryNotLow()` | `setRequiresBatteryNotLow(true)` |
| `requiresStorageNotLow()` | `setRequiresStorageNotLow(true)` |

WorkManager 的 `SystemJobService`（继承自 `JobService`）从 `JobSchedulerService` 接收回调，并将其分派给相应的 `Worker`。

### 30.4.5 工作状态

```mermaid
stateDiagram-v2
    [*] --> ENQUEUED: enqueue
    ENQUEUED --> RUNNING: Constraints met
    RUNNING --> SUCCEEDED: Result.success
    RUNNING --> FAILED: Result.failure
    RUNNING --> ENQUEUED: Result.retry
    ENQUEUED --> BLOCKED: depends on<br/>unfinished work
    BLOCKED --> ENQUEUED: dependencies<br/>complete
    ENQUEUED --> CANCELLED: cancel
    RUNNING --> CANCELLED: cancel
    BLOCKED --> CANCELLED: cancel
    SUCCEEDED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

### 30.4.6 唯一工作

WorkManager 支持唯一工作，以防止重复调度：

```java
// Unique one-time work
WorkManager.getInstance(context).enqueueUniqueWork(
    "sync-data",                              // Unique name
    ExistingWorkPolicy.REPLACE,               // KEEP, REPLACE, or APPEND
    oneTimeWorkRequest);

// Unique periodic work
WorkManager.getInstance(context).enqueueUniquePeriodicWork(
    "periodic-sync",
    ExistingPeriodicWorkPolicy.KEEP,          // KEEP or UPDATE
    periodicWorkRequest);
```

这可以防止一个常见错误：每次应用启动时重复调度周期性的工作。

### 30.4.7 紧急工作

对于 API 31+ 上对时间敏感的工作，WorkManager 支持紧急工作，该工作映射到 JobScheduler 的紧急任务：

```java
OneTimeWorkRequest urgentWork = new OneTimeWorkRequest.Builder(UrgentWorker.class)
    .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
    .build();

WorkManager.getInstance(context).enqueue(urgentWork);
```

在 API 31+ 上，这使用 `JobInfo.Builder.setExpedited(true)`。在更老的 API 上，WorkManager 会回退到前台服务。

### 30.4.8 长时间运行的工作

对于可能超过标准 10 分钟执行限制的工作：

```java
public class LongUploadWorker extends CoroutineWorker {
    @Override
    public ForegroundInfo getForegroundInfo() {
        return new ForegroundInfo(
            NOTIFICATION_ID,
            createNotification("Uploading..."),
            ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
    }

    @Override
    public Result doWork() {
        setForeground(getForegroundInfo());
        // This work can now run for an extended time
        performLongUpload();
        return Result.success();
    }
}
```

通过调用 `setForeground()`，Worker 会被提升为前台服务，从而不受标准执行时间限制的约束。

---
## 30.5 前台服务

前台服务（Foreground Service）是指用户能主动感知其运行的服务，通常通过通知栏中的持久通知来体现。它们不受后台执行限制，可以无限期运行，但在现代版本的 Android 中受到的约束越来越多。

### 30.5.1 创建前台服务

```java
public class MusicService extends Service {
    private static final int NOTIFICATION_ID = 1;
    private static final String CHANNEL_ID = "music_playback";

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        Notification notification = new NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("Playing Music")
            .setContentText("Artist - Song Title")
            .setSmallIcon(R.drawable.ic_music_note)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build();

        // Must call within 5 seconds of startForegroundService()
        startForeground(NOTIFICATION_ID, notification,
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK);

        return START_STICKY;
    }
}
```

启动前台服务：

```java
// From Android 8.0+, use startForegroundService()
Intent serviceIntent = new Intent(context, MusicService.class);

if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
    context.startForegroundService(serviceIntent);
} else {
    context.startService(serviceIntent);
}
```

### 30.5.2 前台服务类型（API 29+）

Android 10 引入了强制的前台服务类型。Android 14（API 34）要求在清单文件中必须声明 `foregroundServiceType` 属性。

| 类型 | 常量 | 用例 | 所需权限 |
|------|----------|----------|-------------------|
| 相机 | `camera` | 相机预览、视频录制 | `FOREGROUND_SERVICE_CAMERA` |
| 已连接设备 | `connectedDevice` | 蓝牙、USB、配套设备 | `FOREGROUND_SERVICE_CONNECTED_DEVICE` |
| 数据同步 | `dataSync` | 云同步、备份 | `FOREGROUND_SERVICE_DATA_SYNC` |
| 健康 | `health` | 健身追踪、心率监测 | `FOREGROUND_SERVICE_HEALTH` |
| 位置 | `location` | 导航、位置追踪 | `FOREGROUND_SERVICE_LOCATION` + `ACCESS_*_LOCATION` |
| 媒体播放 | `mediaPlayback` | 音乐、播客、有声书 | `FOREGROUND_SERVICE_MEDIA_PLAYBACK` |
| 媒体处理 | `mediaProcessing` | 视频/照片编辑和处理（6 小时限制） | `FOREGROUND_SERVICE_MEDIA_PROCESSING` |
| 媒体投影 | `mediaProjection` | 屏幕录制、投屏 | `FOREGROUND_SERVICE_MEDIA_PROJECTION` |
| 麦克风 | `microphone` | 语音录制、VoIP | `FOREGROUND_SERVICE_MICROPHONE` |
| 电话 | `phoneCall` | VoIP、通话应用 | `FOREGROUND_SERVICE_PHONE_CALL` |
| 远程消息 | `remoteMessaging` | 配套设备上的消息传递 | `FOREGROUND_SERVICE_REMOTE_MESSAGING` |
| 短服务 | `shortService` | 用户发起的短暂操作（< 3 分钟） | 无 |
| 特殊用途 | `specialUse` | 上述未涵盖的情况 | `FOREGROUND_SERVICE_SPECIAL_USE` |
| 系统豁免 | `systemExempted` | 仅系统应用 | （系统专用） |

```xml
<!-- In AndroidManifest.xml -->
<service
    android:name=".MusicService"
    android:foregroundServiceType="mediaPlayback"
    android:exported="false">
</service>

<!-- Required permission -->
<uses-permission android:name="android.permission.FOREGROUND_SERVICE" />
<uses-permission android:name="android.permission.FOREGROUND_SERVICE_MEDIA_PLAYBACK" />
```

### 30.5.3 前台服务生命周期

```mermaid
sequenceDiagram
    participant App as Application
    participant AMS as ActivityManagerService
    participant NMS as NotificationManagerService
    participant FGS as Foreground Service

    App->>AMS: startForegroundService(intent)
    AMS->>AMS: Create/start service
    AMS->>AMS: Start 5-second timeout
    AMS->>FGS: onStartCommand()

    FGS->>AMS: startForeground(id, notification, type)
    AMS->>AMS: Cancel 5-second timeout
    AMS->>NMS: Post foreground notification
    NMS->>NMS: Show persistent notification

    Note over FGS: Service runs indefinitely<br/>with notification visible

    FGS->>AMS: stopForeground(STOP_FOREGROUND_REMOVE)
    AMS->>NMS: Remove notification
    FGS->>AMS: stopSelf()
    AMS->>FGS: onDestroy()
```

### 30.5.4 后台启动限制（API 31+）

Android 12 引入了从后台启动前台服务的限制。应用在后台时不能调用 `startForegroundService()`，除非具有有效的豁免条件：

| 豁免条件 | 描述 |
|-----------|-------------|
| 高优先级 FCM | 应用收到了高优先级的推送消息 |
| Alarm/AlarmClock | 应用的闹钟刚触发 |
| 地理围栏/活动转换 | 与位置相关的触发 |
| 系统广播 | 某些系统广播（开机、区域设置变更） |
| `SYSTEM_ALERT_WINDOW` | 应用有悬浮窗权限 |
| 配套设备 | 应用管理着一个配套设备 |
| `START_ACTIVITIES_FROM_BACKGROUND` | 特权权限 |

没有豁免条件的应用应改用 `WorkManager` 的 `setExpedited()` 或 `setForeground()`。

### 30.5.5 短服务（API 34+）

Android 14 引入了 `shortService` 前台服务类型，用于用户发起的、需要在前台运行但时间较短（3 分钟以内）的快速操作：

```java
// Start a short foreground service
startForeground(NOTIFICATION_ID, notification,
    ServiceInfo.FOREGROUND_SERVICE_TYPE_SHORT_SERVICE);

// System will call onTimeout() after approximately 3 minutes
@Override
public void onTimeout(int startId, int fgsType) {
    // Must stop the service or upgrade to a longer type
    stopSelf();
}
```

短服务相比其他类型权限要求更少，适用于一次性操作，如发送消息或处理支付。

### 30.5.6 数据同步前台服务超时（API 35+）

从 Android 15 开始，`dataSync` 前台服务的超时时间约为 6 小时。超时后，系统会调用 `onTimeout()`，服务必须停止或转换为其他类型。这可以防止因错误代码导致的数据同步服务无限期运行。

同一版本还新增了 `mediaProcessing` 类型（`ServiceInfo.java` 值为 `1 << 13`），用于视频和照片编辑，同样有 6 小时限制和 `onTimeout()` 回调。在 `ActiveServices` 中，主动超时由 `mDataSyncFgsTimeoutDuration` 和对应的媒体处理常量驱动，因此这两种长时间运行的类型共享相同的强制执行路径：

```java
// frameworks/base/services/core/java/com/android/server/am/ActiveServices.java
if ((foregroundServiceType & ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROCESSING)
        == ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROCESSING) {
    fgsType = ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROCESSING;
    // ... timeout = mAm.mConstants.mMediaProcessingFgsTimeoutDuration
}
```

`shortService` 的超时通过独立的 `SERVICE_SHORT_FGS_TIMEOUT_MSG` 处理程序消息强制执行，并使用自己的 `OOM_ADJ_REASON_SHORT_FGS_TIMEOUT` 调整，这反映出短服务应在分钟级别而非小时级别衡量。

### 30.5.7 前台服务 ANR

如果前台服务在调用 `startForegroundService()` 后 5 秒内未调用 `startForeground()`，系统会抛出 `ForegroundServiceDidNotStartInTimeException` 导致崩溃。在 API 31+ 上，如果应用尝试从后台启动但没有豁免条件，则会抛出 `ForegroundServiceStartNotAllowedException`。

```mermaid
flowchart TD
    A["startForegroundService()"] --> B["5-second timer starts"]
    B --> C{"startForeground()<br/>called in time?"}
    C -->|Yes| D["Service runs normally"]
    C -->|No| E["ANR / crash:<br/>ForegroundServiceDidNotStartInTimeException"]
```

### 30.5.8 通知要求

每个前台服务都必须有一个可见的通知：

```java
// Create notification channel (required API 26+)
NotificationChannel channel = new NotificationChannel(
    CHANNEL_ID,
    "Background Service",
    NotificationManager.IMPORTANCE_LOW);  // LOW = no sound
channel.setDescription("Shows when the service is active");
notificationManager.createNotificationChannel(channel);

// Build the notification
Notification notification = new NotificationCompat.Builder(this, CHANNEL_ID)
    .setContentTitle("Syncing Data")
    .setContentText("Uploading 42 files...")
    .setSmallIcon(R.drawable.ic_sync)
    .setOngoing(true)                    // Cannot be swiped away
    .setProgress(100, 42, false)         // Show progress bar
    .addAction(R.drawable.ic_cancel, "Cancel",
        cancelPendingIntent)             // User can cancel
    .build();
```

通知有两个目的：告知用户正在进行的操作，以及提供问责机制——如果用户看到意外的通知，他们可以知道是哪个应用在消耗资源并停止它。

### 30.5.9 用户可见的前台服务通知

从 Android 13（API 33）开始，用户可以长按前台服务通知直接停止该服务。这让用户无需进入设置即可控制行为不端的应用。
## 30.6 广播限制

广播是 Android 的事件系统：它们向应用通知系统事件（网络变化、电池状态、屏幕开/关），并支持应用间通信。然而，隐式广播——即发送给任意已注册接收器而非特定组件的广播——是后台唤醒的主要来源。

### 30.6.1 隐式广播问题

以 `ACTION_CONNECTIVITY_CHANGE` 为例。在 Android 7.0 之前，每次网络变化时，所有为这个广播注册了清单接收器的应用都会被唤醒。如果安装了几百个应用，仅一次 Wi-Fi 切换就可能同时启动 50 多个应用进程。

```mermaid
graph TD
    EVENT["Wi-Fi Connected"] --> SYSTEM["System sends<br/>ACTION_CONNECTIVITY_CHANGE"]
    SYSTEM --> APP1["App 1 wakes up"]
    SYSTEM --> APP2["App 2 wakes up"]
    SYSTEM --> APP3["App 3 wakes up"]
    SYSTEM --> APP4["App 4 wakes up"]
    SYSTEM --> DOTS["... 46 more apps ..."]
    SYSTEM --> APP50["App 50 wakes up"]

    style EVENT fill:#ffcdd2
    style SYSTEM fill:#ffcdd2
```

### 30.6.2 广播限制时间线

| 版本 | API | 限制 |
|------|-----|------|
| 7.0 | 24 | `CONNECTIVITY_ACTION` 不再发送给清单接收器 |
| 7.0 | 24 | 限制 `ACTION_NEW_PICTURE`、`ACTION_NEW_VIDEO` |
| 8.0 | 26 | 大多数隐式广播对清单接收器被阻止 |
| 8.0 | 26 | 对必要广播的显式例外列表 |

### 30.6.3 显式广播与隐式广播

**隐式广播** 指向任意匹配意图过滤器的接收器：

```xml
<!-- This manifest receiver NO LONGER WORKS for most broadcasts (API 26+) -->
<receiver android:name=".NetworkChangeReceiver">
    <intent-filter>
        <action android:name="android.net.conn.CONNECTIVITY_CHANGE" />
    </intent-filter>
</receiver>
```

**显式广播** 指向特定组件：

```java
// This still works -- explicit broadcast to a specific receiver
Intent intent = new Intent(context, MyReceiver.class);
intent.setAction("com.example.MY_ACTION");
context.sendBroadcast(intent);
```

### 30.6.4 豁免广播

某些系统广播不受隐式广播限制，因为它们对应用的正确行为至关重要。豁免列表包括：

| 广播 | 豁免原因 |
|------|----------|
| `ACTION_BOOT_COMPLETED` | 应用需要在启动后恢复闹钟/状态 |
| `ACTION_LOCALE_CHANGED` | 应用需要刷新依赖语言环境的缓存 |
| `ACTION_MY_PACKAGE_REPLACED` | 应用需要知道自身何时被更新 |
| `ACTION_PACKAGE_ADDED/REMOVED` | 包管理 |
| `ACTION_TIMEZONE_CHANGED` | 对时间敏感的应用需要立即通知 |
| `ACTION_TIME_SET` | 类似于时区变化 |
| `USB_DEVICE_ATTACHED` | USB 配件应用 |
| `ACTION_HEADSET_PLUG` | 音频应用需要了解音频路由 |
| `ACTION_CONNECTION_STATE_CHANGED`（蓝牙） | 配套设备应用 |

### 30.6.5 隐式广播的替代方案

对于每个受限制的隐式广播，Android 提供了推荐的替代方案：

| 受限制的广播 | 替代方案 |
|--------------|----------|
| `CONNECTIVITY_CHANGE` | 使用 `setRequiredNetworkType()` 的 `JobScheduler` 或 `ConnectivityManager.registerNetworkCallback()` |
| `ACTION_POWER_CONNECTED/DISCONNECTED` | 使用 `setRequiresCharging()` 的 `JobScheduler` |
| `ACTION_NEW_PICTURE/VIDEO` | 使用 `addTriggerContentUri()` for `MediaStore` 的 `JobScheduler` |
| 自定义周期性唤醒 | 使用 `PeriodicWorkRequest` 的 `WorkManager` |

### 30.6.6 上下文注册的接收器

虽然清单注册的接收器受限于隐式广播，但**上下文注册的接收器**（通过 `registerReceiver()` 注册）则不受限制：

```java
// Context-registered receivers still work for all broadcasts
// But only while the app process is alive
BroadcastReceiver receiver = new BroadcastReceiver() {
    @Override
    public void onReceive(Context context, Intent intent) {
        // Handle connectivity change
    }
};

IntentFilter filter = new IntentFilter(ConnectivityManager.CONNECTIVITY_ACTION);
registerReceiver(receiver, filter);

// Must unregister to avoid leaks
unregisterReceiver(receiver);
```

关键区别：上下文注册的接收器仅在应用已在运行时工作。它们不会导致应用从停止状态启动。这正是限制有效性的核心——防止广播风暴启动数十个休眠应用。

### 30.6.7 有序广播和粘性广播

Android 还支持有序广播（接收器按优先级顺序处理广播并可以中止它）和粘性广播（已弃用）。限制规则同样适用于所有广播类型——限制是关于**接收器注册机制**（清单 vs 上下文），而不是广播类型。

### 30.6.8 受保护的广播

系统服务可以将广播声明为“受保护”，意味着只能由系统发送：

```xml
<!-- In the framework's AndroidManifest.xml -->
<protected-broadcast android:name="android.intent.action.BOOT_COMPLETED" />
<protected-broadcast android:name="android.intent.action.LOCALE_CHANGED" />
```

如果非系统应用尝试发送受保护的广播，系统会记录警告并可能拒绝该广播。

---
## 30.7 Android 17 后台执行变更

Android 17 源码树对后台调度进行了优化而非重构：JobScheduler 控制器架构、AlarmManager 服务以及前台服务规则与前述章节描述的形状相同。主要变化在于 **诊断**、**多用户正确性** 以及一组用于微调批处理和配额的 feature flag。这些行为大多由一个 `aconfig` 标志控制，该标志是 AOSP 用于在运行时开关下推送变更的机制。部分行为不依赖此标志：例如 §30.7.8 中的「闹钟触发前启动用户」功能，它由配置资源布尔值加上多用户检查保护，而非 aconfig 标志。

### 30.7.1 调度器背后的 aconfig 标志

后台调度在 JobScheduler APEX 内的四个 `aconfig` 文件中暴露其标志。框架侧标志（位于 `backstage_power` 命名空间）控制新的公开 API；服务侧标志则控制内部行为。

| aconfig 文件 | 作用域 |
|--------------|--------|
| `framework/aconfig/job.aconfig` | 新的 `JobScheduler`/`JobInfo` API |
| `framework/aconfig/alarm.aconfig` | `AlarmManager` 监听器/配额行为 |
| `service/aconfig/job.aconfig` | 内部作业批处理与限制 |
| `service/aconfig/device_idle.aconfig` | Doze（`DeviceIdleController`）调优 |

**源路径**：`frameworks/base/apex/jobscheduler/framework/aconfig/` 和 `frameworks/base/apex/jobscheduler/service/aconfig/`

### 30.7.2 新的待处理原因诊断 API

过去查询作业未执行原因的唯一方法是 `JobScheduler.getPendingJobReason(int jobId)`，该 API 在多个约束条件未满足时只返回单一原因。Android 17 已将其废弃，并新增三个更丰富的 API，声明于 `frameworks/base/apex/jobscheduler/framework/java/android/app/job/JobScheduler.java`：

```java
// Returns ALL the reasons a job is currently pending, not just one.
@NonNull @PendingJobReason
public int[] getPendingJobReasons(int jobId);

// A truncated time-stamped history of why the job was pending.
// Not persisted across reboots.
@NonNull
public List<PendingJobReasonsInfo> getPendingJobReasonsHistory(int jobId);

// An aggregated view: each PENDING_JOB_REASON_* mapped to the total
// time the job spent pending for that reason over its lifetime.
@NonNull
public Map<Integer, Duration> getPendingJobReasonStats(int jobId);
```

这些 API 对应于 `get_pending_job_reasons_api`、`get_pending_job_reasons_history_api` 和 `get_pending_job_reason_stats_api` 标志。配套的 `enhanced_pending_and_stop_reasons_api` 标志增加了更具体的原因代码：例如，热（thermal）相关的 `JobRestriction` 现在报告 `PENDING_JOB_REASON_DEVICE_STATE_THERMAL`，而非通用的 `PENDING_JOB_REASON_DEVICE_STATE`（参见 §30.2.14），因此应用可以区分热节流（thermal throttling）、Doze 或其他设备状态阻塞。由于这些历史记录不会在重启后持久化，它们仅用于实时调试，而非长期遥测。

```mermaid
flowchart TD
    A["App: my job won't run"] --> B["getPendingJobReasons(jobId)"]
    B --> C["int array of every<br/>unmet constraint right now"]
    A --> D["getPendingJobReasonsHistory(jobId)"]
    D --> E["timestamped snapshots<br/>(truncated, not persisted)"]
    A --> F["getPendingJobReasonStats(jobId)"]
    F --> G["reason to total-time-pending map<br/>(which constraint hurt most)"]

    style C fill:#e8f5e9
    style E fill:#e8f5e9
    style G fill:#e8f5e9
```

### 30.7.3 作业的调试标签与跟踪标签

`job_debug_info_apis` 标志允许开发者向作业附加元数据。`JobInfo.Builder.addDebugTag(String)` 可附加自由格式的调试标签（每个作业最多 32 个，每个标签 127 个字符，不含 PII），`setTraceTag(String)` 可附加一个会出现在系统跟踪记录中的标签。这些标签会在 `dumpsys jobscheduler` 以及 Perfetto 作业跟踪事件（§30.7.4）中显示，从而在诊断调度问题时，更容易区分一个应用的多个已调度作业：

```java
// frameworks/base/apex/jobscheduler/framework/java/android/app/job/JobInfo.java
new JobInfo.Builder(JOB_ID, component)
    .addDebugTag("nightly-photo-sync")
    .setTraceTag("photo-sync")
    .build();
```

### 30.7.4 Perfetto 作业跟踪

Android 17 将 JobScheduler 的跟踪功能路由到外部 Perfetto SDK。新的 `JobPerfettoTracer`（`JobPerfettoTracer.java`，2022 版权）在 `JobSchedulerService` 构造函数中创建，并为每个作业的生命周期发出即时跟踪事件，事件带有作业组件以及任何跟踪标签。这取代了旧的临时 `Trace` 调用，使得作业执行能作为一等跟踪事件出现在 Perfetto 捕获中，与系统跟踪的其他部分并列。

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobPerfettoTracer.java`

### 30.7.5 已放弃作业检测

一个长期存在的失败模式是：应用从 `onStartJob()` 返回 `true`（承诺异步工作）却从未调用 `jobFinished()`——作业的执行上下文会一直保持直到超时，从而浪费并发槽位。`handle_abandoned_jobs` 标志增加了对此的检测。当 `JobServiceContext` 使作业超时时，它会检查作业是否已被放弃，若是，则报告一个不同的停止原因，而非简单的超时：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/job/
//     JobServiceContext.java
if (android.app.job.Flags.handleAbandonedJobs()
        && executing != null
        && executing.isAbandoned()) {
    stopReason = JobParameters.STOP_REASON_TIMEOUT_ABANDONED;
    internalStopReason = JobParameters.INTERNAL_STOP_REASON_TIMEOUT_ABANDONED;
    // " and maybe abandoned" appended to the stop message
}
```

新的 `STOP_REASON_TIMEOUT_ABANDONED` 允许系统统计重复的放弃失败次数（`JobStatus.getNumAbandonedFailures()`），并将长期表现不当的作业与仅运行时间过长的作业区别对待。`CompatChanges` 门控（`OVERRIDE_HANDLE_ABANDONED_JOBS`）允许在过渡期内按 UID 选择退出更严格的行为。

### 30.7.6 更智能的作业批处理

三个服务侧标志用于调整 **就绪** 作业实际启动的时机，以少量延迟换取更少的唤醒和无线激活：

- `batch_active_bucket_jobs`：`ACTIVE` 桶中的作业现在也会被纳入批处理，而非允许在就绪后立即运行。
- `batch_connectivity_jobs_per_network`：受网络约束的作业会一直等待，直到多个作业就绪（或网络已激活），这样一次无线唤醒就能同时处理多个作业。
- `do_not_force_rush_execution_at_boot`：调度器不再在启动后立即强制推进作业执行，从而平滑启动后的 CPU 和 I/O 峰值。

还有两个标志限制了应用对调度器的需求：`enforce_proxied_jobs_limit` 限制了间接调度的作业（例如通过 `SyncManager`），`limit_per_uid_cumulative_workitem_size` 限制了应用 `JobWorkItem` 在系统中占用的总内存。`include_job_name_in_anr_message` 是一个虽小但实用的调试改进：现在在慢响应 ANR 消息中会显示违规作业的组件名称。

### 30.7.7 用户发起作业通知

用户发起作业（User-Initiated Job, UIJ）在运行时必须显示一条通知，类似于前台服务。这在 Android 17 中并非新特性。集中式的 `JobNotificationCoordinator`（`JobNotificationCoordinator.java`，2022 版权）与 UIJ 本身一同在 Android 14（API 34）中引入：它将每个正在运行的 UIJ 映射到其附加的应用通知，通过 `NotificationManagerInternal` 为用户发起作业标记通知，并限制应用在作业运行时静默关闭 UIJ 的通知，从而确保用户始终能看到一个可见、可操作的指示器（以及停止工作的方式）。当所属用户停止时，通知会被清理。Android 17 继承此协调器未做更改；此处介绍是因为它支撑了本章其余部分所依赖的 UIJ 行为。

**源路径**：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobNotificationCoordinator.java`

### 30.7.8 在闹钟触发前启动用户

在多用户和私人空间设备上，由 **已停止** 用户的某个应用设置的闹钟可能会被错过，因为闹钟触发时该用户（以及该应用）并未运行。Android 17 通过 `UserWakeupStore`（`UserWakeupStore.java`，2024 版权）填补了这一缺口。此功能不在 aconfig 标志之后：`AlarmManagerService` 仅在 `UserManager.supportsMultipleUsers()` 为 true **且** 配置资源布尔值 `config_allowAlarmsOnStoppedUsers` 已设置（AlarmManagerService.java:1873-1875）时，才设置 `mStartUserBeforeScheduledAlarms`。启用后，`AlarmManagerService` 会按用户记录该用户最早闹钟到期的时间，并将带有待处理闹钟的用户 ID 集合持久化到系统数据目录下的一个 XML 文件中：

```java
// frameworks/base/apex/jobscheduler/service/java/com/android/server/alarm/
//     AlarmManagerService.java
mUserWakeupStore.addUserWakeup(userId, convertToElapsed(...));
// ... at delivery time, the affected users are started first:
final int[] userIds = mUserWakeupStore.getUserIdsToWakeup(nowELAPSED);
```

由于该列表是持久化的，即使在设备重启后，也能启动带有已调度闹钟的用户；并且存储机制会故意错开连续的用户启动（在它们之间添加固定延迟），以防止系统同时启动多个已停止的用户。这主要使得私人空间和次要配置文件应用中的已调度闹钟变得可靠。

```mermaid
sequenceDiagram
    participant App as App (stopped user)
    participant AMS as AlarmManagerService
    participant Store as UserWakeupStore
    participant UM as User lifecycle

    App->>AMS: setExact(...) before user stops
    AMS->>Store: addUserWakeup(userId, triggerElapsed)
    Store->>Store: persist user IDs to XML
    Note over AMS,Store: device reboots or user stops
    AMS->>Store: getUserIdsToWakeup(now)
    Store-->>AMS: userIds due now
    AMS->>UM: start those users (staggered)
    UM-->>AMS: user running
    AMS->>App: deliver alarm
```

### 30.7.9 AlarmManager 监听器与配额标志

`alarm.aconfig` 标志细化了空闲（while-idle）行为：

- `allow_listeners_while_idle`：基于 `OnAlarmListener` 的闹钟（§30.3.8 中的进程内变体）现在可以在 Doze 期间根据空闲配额被允许触发，其配额定为 `DEFAULT_ALLOW_WHILE_IDLE_LISTENER_QUOTA`（每个窗口 72 次），与 `PendingIntent` 空闲闹钟已有的配额一致。
- `allow_alarms_with_relaxed_quota`：某些允许空闲启动的监听器闹钟会被授予宽松的配额路径，在传递时通过 `Flags.allowAlarmsWithRelaxedQuota()` 在 `AlarmManagerService` 中进行检查。

### 30.7.10 Doze 调优标志

`device_idle.aconfig` 标志用于调整 Doze 的行为，而不改变其状态机（§30.1.5）：

- `disable_wakelocks_in_light_idle`：在 **轻** 空闲（light idle）期间也忽略唤醒锁，而不仅仅是深度空闲，从而关闭一条电量消耗路径。
- `quick_doze_on_lid_close`：当可折叠设备或笔记本式设备的盖子关闭时，快速进入 Doze 状态，而非等待正常的静止计时器。
- `allow_non_wake_up_deep_alarms`（Wear）：允许在 Wear 设备的深度空闲期间评估非唤醒类闹钟。
- `support_allow_while_idle_quota_zero`：支持将空闲配额配置为零，从而在需要时完全阻止空闲闹钟。

这些标志均不改变公开的闹钟或作业 API；它们是平台（以及 OEM，针对 Wear 和可折叠设备）用于调优 Doze/待机电量权衡的旋钮。

---
## 30.8 动手实践

本节提供动手练习，以探索 Android 的后台任务调度基础设施。

### 30.8.1 练习：检查 JobScheduler 状态

```bash
# Dump all scheduled jobs
adb shell dumpsys jobscheduler

# The output includes:
# - Registered jobs (per-app, with constraints)
# - Currently running jobs
# - Pending job queue
# - Controller states
# - Quota usage per standby bucket
# - Recent execution history

# Look at registered jobs for a specific package
adb shell dumpsys jobscheduler | grep -B 2 -A 20 "com.google.android.gms"

# Check standby buckets for all apps
adb shell dumpsys usagestats | grep -A 2 "bucket"

# View job execution timeline
adb shell dumpsys jobscheduler | grep "Job history"
```

### 30.8.2 练习：调度并监控一个任务

创建一个简单的任务：

```java
public class DemoJobService extends JobService {
    private static final String TAG = "DemoJob";

    @Override
    public boolean onStartJob(JobParameters params) {
        Log.d(TAG, "Job started: id=" + params.getJobId()
            + " network=" + params.getNetwork());

        // Simulate async work
        new Thread(() -> {
            try {
                Thread.sleep(5000); // 5 seconds of work
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            Log.d(TAG, "Job completed: id=" + params.getJobId());
            jobFinished(params, false);
        }).start();

        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        Log.d(TAG, "Job stopped: id=" + params.getJobId()
            + " reason=" + params.getStopReason());
        return true; // Reschedule
    }
}
```

调度它：

```java
ComponentName service = new ComponentName(this, DemoJobService.class);

JobInfo.Builder builder = new JobInfo.Builder(1001, service)
    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
    .setRequiresCharging(false)
    .setMinimumLatency(5000)      // 5 seconds minimum delay
    .setOverrideDeadline(30000);  // 30 seconds maximum delay

JobScheduler scheduler = getSystemService(JobScheduler.class);
int result = scheduler.schedule(builder.build());
Log.d("Schedule", "Result: " + (result == JobScheduler.RESULT_SUCCESS
    ? "SUCCESS" : "FAILURE"));
```

通过 adb 强制运行：

```bash
# Force run the job immediately (bypass constraints)
adb shell cmd jobscheduler run -f com.example.myapp 1001

# Watch logcat for the job output
adb logcat -s DemoJob:D

# Check the job's current state
adb shell dumpsys jobscheduler | grep -A 15 "com.example.myapp"
```

### 30.8.3 练习：测试闹钟调度

```java
public class AlarmDemoActivity extends Activity {

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        AlarmManager am = getSystemService(AlarmManager.class);

        // 1. Inexact alarm (batched by system)
        PendingIntent inexactPi = PendingIntent.getBroadcast(this, 0,
            new Intent(this, AlarmReceiver.class).setAction("INEXACT"),
            PendingIntent.FLAG_IMMUTABLE);
        am.set(AlarmManager.ELAPSED_REALTIME_WAKEUP,
            SystemClock.elapsedRealtime() + 60_000, inexactPi);

        // 2. Exact alarm (requires SCHEDULE_EXACT_ALARM on API 31+)
        if (am.canScheduleExactAlarms()) {
            PendingIntent exactPi = PendingIntent.getBroadcast(this, 1,
                new Intent(this, AlarmReceiver.class).setAction("EXACT"),
                PendingIntent.FLAG_IMMUTABLE);
            am.setExact(AlarmManager.RTC_WAKEUP,
                System.currentTimeMillis() + 30_000, exactPi);
        }

        // 3. Alarm clock (always fires on time, shows in status bar)
        PendingIntent clockPi = PendingIntent.getActivity(this, 2,
            new Intent(this, AlarmDemoActivity.class),
            PendingIntent.FLAG_IMMUTABLE);
        PendingIntent alarmPi = PendingIntent.getBroadcast(this, 3,
            new Intent(this, AlarmReceiver.class).setAction("ALARM_CLOCK"),
            PendingIntent.FLAG_IMMUTABLE);
        am.setAlarmClock(
            new AlarmManager.AlarmClockInfo(
                System.currentTimeMillis() + 120_000, clockPi),
            alarmPi);

        Log.d("AlarmDemo", "Alarms scheduled");
    }
}
```

从 adb 监控：

```bash
# View all pending alarms
adb shell dumpsys alarm | head -100

# View alarms for your package
adb shell dumpsys alarm | grep -A 5 "com.example.myapp"

# View alarm statistics
adb shell dumpsys alarm | grep -A 30 "Alarm Stats"

# View alarm clock (shown to user)
adb shell dumpsys alarm | grep "AlarmClock"
```

### 30.8.4 练习：WorkManager 链式任务

```java
// Step 1: Create workers
public class DownloadWorker extends Worker {
    @Override public Result doWork() {
        String url = getInputData().getString("url");
        Log.d("WM", "Downloading: " + url);
        // Simulate download
        try { Thread.sleep(2000); } catch (Exception e) {}
        return Result.success(new Data.Builder()
            .putString("local_path", "/data/downloaded_file")
            .build());
    }
}

public class ProcessWorker extends Worker {
    @Override public Result doWork() {
        String path = getInputData().getString("local_path");
        Log.d("WM", "Processing: " + path);
        try { Thread.sleep(3000); } catch (Exception e) {}
        return Result.success(new Data.Builder()
            .putString("processed_path", "/data/processed_file")
            .build());
    }
}

public class UploadWorker extends Worker {
    @Override public Result doWork() {
        String path = getInputData().getString("processed_path");
        Log.d("WM", "Uploading: " + path);
        try { Thread.sleep(2000); } catch (Exception e) {}
        return Result.success();
    }
}

// Step 2: Build and enqueue the chain
OneTimeWorkRequest download = new OneTimeWorkRequest.Builder(DownloadWorker.class)
    .setInputData(new Data.Builder().putString("url", "https://example.com/data").build())
    .addTag("pipeline")
    .build();

OneTimeWorkRequest process = new OneTimeWorkRequest.Builder(ProcessWorker.class)
    .addTag("pipeline")
    .build();

OneTimeWorkRequest upload = new OneTimeWorkRequest.Builder(UploadWorker.class)
    .setConstraints(new Constraints.Builder()
        .setRequiredNetworkType(NetworkType.CONNECTED)
        .build())
    .addTag("pipeline")
    .build();

WorkManager.getInstance(context)
    .beginWith(download)
    .then(process)
    .then(upload)
    .enqueue();

// Step 3: Observe the chain
WorkManager.getInstance(context)
    .getWorkInfosByTagLiveData("pipeline")
    .observe(this, workInfos -> {
        for (WorkInfo info : workInfos) {
            Log.d("WM", "Work " + info.getId()
                + " state=" + info.getState()
                + " progress=" + info.getProgress());
        }
    });
```

### 30.8.5 练习：测试低功耗模式（Doze Mode）

```bash
# Put device into Doze mode (screen must be off)
adb shell dumpsys deviceidle enable

# Force device into light Doze
adb shell dumpsys deviceidle force-idle light

# Force device into deep Doze
adb shell dumpsys deviceidle force-idle deep

# Check Doze state
adb shell dumpsys deviceidle get deep
adb shell dumpsys deviceidle get light

# Step through Doze states
adb shell dumpsys deviceidle step light
adb shell dumpsys deviceidle step deep

# Observe: your scheduled jobs and alarms will be deferred

# Exit Doze
adb shell dumpsys deviceidle unforce
adb shell dumpsys deviceidle disable

# Check which apps are whitelisted from Doze
adb shell dumpsys deviceidle whitelist
```

### 30.8.6 练习：测试应用待机分组（App Standby Buckets）

```bash
# Check current bucket for an app
adb shell am get-standby-bucket com.example.myapp

# Set bucket for testing
adb shell am set-standby-bucket com.example.myapp active
adb shell am set-standby-bucket com.example.myapp working_set
adb shell am set-standby-bucket com.example.myapp frequent
adb shell am set-standby-bucket com.example.myapp rare
adb shell am set-standby-bucket com.example.myapp restricted

# Observe the effect on your scheduled jobs
adb shell dumpsys jobscheduler | grep -A 10 "com.example.myapp"

# Reset to automatic bucket assignment
adb shell am reset-standby-bucket com.example.myapp
```

### 30.8.7 练习：测试后台限制

```bash
# Restrict background for an app (simulates Battery Saver per-app restriction)
adb shell cmd appops set com.example.myapp RUN_IN_BACKGROUND deny
adb shell cmd appops set com.example.myapp RUN_ANY_IN_BACKGROUND deny

# Observe: background services will be stopped, jobs deferred

# Reset
adb shell cmd appops set com.example.myapp RUN_IN_BACKGROUND allow
adb shell cmd appops set com.example.myapp RUN_ANY_IN_BACKGROUND allow

# Simulate Battery Saver mode
adb shell settings put global low_power 1

# Observe the effect on pending jobs
adb shell dumpsys jobscheduler | grep "Ready"

# Disable Battery Saver
adb shell settings put global low_power 0
```

### 30.8.8 练习：带类型的前台服务

```java
public class LocationTrackingService extends Service {
    private static final int NOTIFICATION_ID = 100;
    private LocationManager locationManager;
    private LocationListener locationListener;

    @Override
    public void onCreate() {
        super.onCreate();
        locationManager = getSystemService(LocationManager.class);
        locationListener = location -> {
            Log.d("LocationFGS", "Location: " + location.getLatitude()
                + ", " + location.getLongitude());
        };
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        Notification notification = new NotificationCompat.Builder(
                this, "location_channel")
            .setContentTitle("Tracking Location")
            .setContentText("Your location is being tracked")
            .setSmallIcon(R.drawable.ic_location)
            .setOngoing(true)
            .build();

        // Specify the foreground service type
        startForeground(NOTIFICATION_ID, notification,
            ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION);

        // Now we can request location updates in the background
        locationManager.requestLocationUpdates(
            LocationManager.GPS_PROVIDER, 5000, 10, locationListener);

        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        locationManager.removeUpdates(locationListener);
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
```

必需的清单条目：

```xml
<uses-permission android:name="android.permission.FOREGROUND_SERVICE" />
<uses-permission android:name="android.permission.FOREGROUND_SERVICE_LOCATION" />
<uses-permission android:name="android.permission.ACCESS_FINE_LOCATION" />

<service
    android:name=".LocationTrackingService"
    android:foregroundServiceType="location"
    android:exported="false" />
```

监控前台服务：

```bash
# List running foreground services
adb shell dumpsys activity services | grep "isForeground=true"

# Detailed service info
adb shell dumpsys activity services com.example.myapp

# Check foreground service types in use
adb shell dumpsys activity services | grep "foregroundServiceType"
```

### 30.8.9 练习：观察广播限制

```java
// This manifest receiver will NOT work on API 26+ for most implicit broadcasts
// <receiver android:name=".ConnectivityReceiver">
//     <intent-filter>
//         <action android:name="android.net.conn.CONNECTIVITY_CHANGE" />
//     </intent-filter>
// </receiver>

// Instead, register at runtime:
public class MainActivity extends Activity {
    private BroadcastReceiver connectivityReceiver;

    @Override
    protected void onResume() {
        super.onResume();
        connectivityReceiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                Log.d("Broadcast", "Network changed: " + intent.getAction());
            }
        };
        registerReceiver(connectivityReceiver,
            new IntentFilter(ConnectivityManager.CONNECTIVITY_ACTION));
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (connectivityReceiver != null) {
            unregisterReceiver(connectivityReceiver);
            connectivityReceiver = null;
        }
    }
}

// Or better yet, use the modern approach:
ConnectivityManager cm = getSystemService(ConnectivityManager.class);
cm.registerDefaultNetworkCallback(new ConnectivityManager.NetworkCallback() {
    @Override
    public void onAvailable(Network network) {
        Log.d("Network", "Connected: " + network);
    }

    @Override
    public void onLost(Network network) {
        Log.d("Network", "Disconnected: " + network);
    }
});
```

### 30.8.10 练习：构建一个完整的后台任务解决方案

将所有概念整合到一个健壮的后台同步解决方案中：

```java
// 1. Define the worker
public class DataSyncWorker extends CoroutineWorker {

    @Override
    public ForegroundInfo getForegroundInfo() {
        return createForegroundInfo("Syncing data...");
    }

    @Override
    public Result doWork() {
        // Report progress
        setProgress(new Data.Builder()
            .putInt("progress", 0)
            .build());

        try {
            // Step 1: Download updates
            List<Update> updates = downloadUpdates();
            setProgress(new Data.Builder().putInt("progress", 33).build());

            // Step 2: Apply updates locally
            applyUpdates(updates);
            setProgress(new Data.Builder().putInt("progress", 66).build());

            // Step 3: Upload local changes
            uploadChanges();
            setProgress(new Data.Builder().putInt("progress", 100).build());

            return Result.success();
        } catch (IOException e) {
            Log.e("Sync", "Sync failed", e);
            if (getRunAttemptCount() < 3) {
                return Result.retry();
            } else {
                return Result.failure(new Data.Builder()
                    .putString("error", e.getMessage())
                    .build());
            }
        }
    }
}

// 2. Schedule periodic sync
public class SyncScheduler {
    public static void schedulePeriodicSync(Context context) {
        Constraints constraints = new Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .setRequiresBatteryNotLow(true)
            .build();

        PeriodicWorkRequest syncRequest =
            new PeriodicWorkRequest.Builder(
                DataSyncWorker.class,
                1, TimeUnit.HOURS,          // Repeat every hour
                15, TimeUnit.MINUTES)       // Flex window: 15 min
            .setConstraints(constraints)
            .setBackoffCriteria(
                BackoffPolicy.EXPONENTIAL,
                WorkRequest.MIN_BACKOFF_MILLIS,
                TimeUnit.MILLISECONDS)
            .addTag("periodic-sync")
            .build();

        WorkManager.getInstance(context).enqueueUniquePeriodicWork(
            "data-sync",
            ExistingPeriodicWorkPolicy.KEEP,
            syncRequest);
    }

    // One-time immediate sync (user-initiated)
    public static void syncNow(Context context) {
        OneTimeWorkRequest syncRequest =
            new OneTimeWorkRequest.Builder(DataSyncWorker.class)
            .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
            .setConstraints(new Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build())
            .addTag("immediate-sync")
            .build();

        WorkManager.getInstance(context).enqueueUniqueWork(
            "immediate-sync",
            ExistingWorkPolicy.REPLACE,
            syncRequest);
    }
}

// 3. Observe sync status in UI
public class SyncStatusFragment extends Fragment {
    @Override
    public void onViewCreated(View view, Bundle savedInstanceState) {
        WorkManager.getInstance(requireContext())
            .getWorkInfosForUniqueWorkLiveData("data-sync")
            .observe(getViewLifecycleOwner(), workInfos -> {
                if (workInfos == null || workInfos.isEmpty()) return;
                WorkInfo info = workInfos.get(0);

                switch (info.getState()) {
                    case RUNNING:
                        int progress = info.getProgress().getInt("progress", 0);
                        showProgress(progress);
                        break;
                    case SUCCEEDED:
                        showSuccess();
                        break;
                    case FAILED:
                        String error = info.getOutputData().getString("error");
                        showError(error);
                        break;
                    case ENQUEUED:
                        showWaiting();
                        break;
                }
            });
    }
}
```

### 30.8.11 总结：如何选择合适的 API

```mermaid
flowchart TD
    A["I need to do<br/>background work"] --> B{"Is it time-critical<br/>and user-facing?"}
    B -->|"Yes (alarm clock,<br/>calendar reminder)"| C["AlarmManager<br/>setAlarmClock()"]

    B -->|No| D{"Must it run at<br/>a specific time?"}
    D -->|Yes| E["AlarmManager<br/>setExact()"]

    D -->|No| F{"Is it deferrable<br/>and constraint-dependent?"}
    F -->|Yes| G{Using AndroidX?}
    G -->|Yes| H["WorkManager<br/>(recommended)"]
    G -->|No| I["JobScheduler<br/>(direct)"]

    F -->|No| J{"Is the user<br/>actively aware?"}
    J -->|"Yes (music, nav,<br/>call, upload)"| K["Foreground Service<br/>with notification"]

    J -->|No| L{"Is it brief<br/>(< 10 min)?"}
    L -->|Yes| H
    L -->|No| M["Foreground Service<br/>or split into<br/>shorter work units"]

    style H fill:#c8e6c9
    style C fill:#fff9c4
    style K fill:#bbdefb
```

### 30.8.12 关键源码路径汇总

| 组件 | 源码路径 |
|-----------|------------|
| JobSchedulerService | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobSchedulerService.java` |
| JobStore | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobStore.java` |
| JobConcurrencyManager | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobConcurrencyManager.java` |
| JobServiceContext | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobServiceContext.java` |
| StateController (基类) | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/StateController.java` |
| JobStatus | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/JobStatus.java` |
| ConnectivityController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/ConnectivityController.java` |
| TimeController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/TimeController.java` |
| QuotaController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/QuotaController.java` |
| FlexibilityController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/FlexibilityController.java` |
| BatteryController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/BatteryController.java` |
| IdleController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/IdleController.java` |
| BackgroundJobsController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/BackgroundJobsController.java` |
| DeviceIdleJobsController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/DeviceIdleJobsController.java` |
| ContentObserverController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/ContentObserverController.java` |
| ThermalStatusRestriction | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/restrictions/ThermalStatusRestriction.java` |
| PrefetchController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/PrefetchController.java` |
| RestrictingController | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/controllers/RestrictingController.java` |
| JobNotificationCoordinator | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobNotificationCoordinator.java` |
| JobPerfettoTracer | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobPerfettoTracer.java` |
| AlarmManagerService | `frameworks/base/apex/jobscheduler/service/java/com/android/server/alarm/AlarmManagerService.java` |
| UserWakeupStore | `frameworks/base/apex/jobscheduler/service/java/com/android/server/alarm/UserWakeupStore.java` |
| JobScheduler (公开 API) | `frameworks/base/apex/jobscheduler/framework/java/android/app/job/JobScheduler.java` |
| Scheduler aconfig 标记 | `frameworks/base/apex/jobscheduler/framework/aconfig/`, `frameworks/base/apex/jobscheduler/service/aconfig/` |
| JobSchedulerInternal | `frameworks/base/apex/jobscheduler/framework/java/com/android/server/job/JobSchedulerInternal.java` |

---

**本章要点：**

1. **后台限制无处不在**：自 Android 8.0 开始，应用不能再随意运行后台服务。此后每个版本都进一步增加了限制。应用必须从一开始就围绕这些限制进行设计。

2. **JobScheduler 是平台基础组件**：所有基于约束的后台工作都应通过 JobScheduler（直接或通过 WorkManager）进行。控制器架构包含 12 个以上的 StateController，提供了一个灵活、可扩展的约束评估系统。

3. **AlarmManager 仅用于特定时间的工作**：将其用于闹钟、日历提醒等用户可见的定时事件。精确闹钟权限限制访问以防止滥用。

4. **WorkManager 是推荐的抽象层**：对于 AndroidX 应用，WorkManager 在 JobScheduler 和 AlarmManager 之上提供了持久性、链式调度、可观察性和向后兼容性。

5. **前台服务需要类型和通知**：现代 Android 强制执行带类型的前台服务和相应权限。通知既用于告知用户，也用于问责。

6. **广播限制防止唤醒风暴**：清单注册的隐式广播接收器大多被屏蔽。应用必须使用上下文注册的接收器、JobScheduler 内容触发器或 ConnectivityManager 回调等替代方案。

7. **待机分组对所有任务分等级**：应用的后台执行预算取决于其待机分组，该分组反映了用户参与度。活跃应用获得更多预算，不常用的应用则受到严格限制。