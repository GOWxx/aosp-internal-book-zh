# 第29章：电源管理（Power Management）

电源管理是 Android 中最关键的子系统之一。当手机必须维持一整天的使用时，每一毫安都至关重要。Android 通过一个深度分层的架构来实现其电池续航能力，这一架构贯穿从 Linux 内核的挂起（suspend）机制、用于电源和热控制的硬件抽象层（Hardware Abstraction Layer），一直到跟踪唤醒锁（wake lock）、强制执行待机模式（Doze）和应用待机（App Standby）策略、并将能耗归因到单个 UID 的框架服务。本章以实际 AOSP 源码为主要参考，剖析其中的每一层。

---
## 29.1 电源管理架构

### 29.1.1 高层概览

Android 的电源管理是 Linux 内核、供应商特定的硬件抽象层（HAL）以及 Android 框架三方协作的成果。最高层次上，架构如下所示：

```
Applications
    |
    v
PowerManager (android.os.PowerManager)     <-- public API
    |
    v
PowerManagerService  (system_server)       <-- policy engine
    |
    +---> Notifier  (broadcasts, battery stats)
    +---> PowerGroup (per-display-group state)
    +---> SuspendBlocker (prevent kernel suspend)
    |
    v
Power HAL (IPower)                         <-- vendor plugin
    |
    v
Linux kernel (cpufreq, suspend, wakeup_sources)
```

框架服务 `PowerManagerService` 位于中心位置。它接收来自应用层的请求（唤醒锁、用户活动事件），与策略模块（Doze、省电模式、显示控制器）进行协商，并通过 Power HAL 和对内核的原生 JNI 调用来驱动硬件。

源文件：
`frameworks/base/services/core/java/com/android/server/power/PowerManagerService.java`

### 29.1.2 关键组件

| 组件 | 位置 | 作用 |
|-----------|----------|------|
| `PowerManagerService` | `frameworks/base/services/core/java/com/android/server/power/PowerManagerService.java` | 核心策略引擎 |
| `PowerGroup` | `frameworks/base/services/core/java/com/android/server/power/PowerGroup.java` | 每显示组唤醒状态 |
| `Notifier` | `frameworks/base/services/core/java/com/android/server/power/Notifier.java` | 电源事件的广播发送器 |
| `SuspendBlocker` | `frameworks/base/services/core/java/com/android/server/power/SuspendBlocker.java` | 底层 CPU 保活机制 |
| `WakeLockLog` | `frameworks/base/services/core/java/com/android/server/power/WakeLockLog.java` | 压缩环形缓冲区日志 |
| `DeviceIdleController` | `frameworks/base/apex/jobscheduler/service/java/com/android/server/DeviceIdleController.java` | Doze（浅层 + 深层）状态机 |
| `AppStandbyController` | `frameworks/base/apex/jobscheduler/service/java/com/android/server/usage/AppStandbyController.java` | 应用待机桶 |
| `ThermalManagerService` | `frameworks/base/services/core/java/com/android/server/power/thermal/ThermalManagerService.java` | 热事件分发 |
| `BatteryStatsImpl` | `frameworks/base/services/core/java/com/android/server/power/stats/BatteryStatsImpl.java` | 电量统计 |
| `IPower` HAL | `hardware/interfaces/power/aidl/android/hardware/power/IPower.aidl` | 供应商电源提示 |
| `IThermal` HAL | `hardware/interfaces/thermal/aidl/android/hardware/thermal/IThermal.aidl` | 温度监控 |

### 29.1.3 唤醒状态

Android 将设备唤醒状态建模为一个四状态机。相关常量定义在 `PowerManagerInternal` 中：

```java
// frameworks/base/services/core/java/com/android/server/power/PowerManagerService.java
import static android.os.PowerManagerInternal.WAKEFULNESS_ASLEEP;
import static android.os.PowerManagerInternal.WAKEFULNESS_AWAKE;
import static android.os.PowerManagerInternal.WAKEFULNESS_DOZING;
import static android.os.PowerManagerInternal.WAKEFULNESS_DREAMING;
```

四种状态如下：

| 状态 | 值 | 描述 |
|-------|-------|-------------|
| `WAKEFULNESS_AWAKE` | 1 | 屏幕亮起，用户正在交互 |
| `WAKEFULNESS_DREAMING` | 2 | 屏幕保护程序（Dream）激活 |
| `WAKEFULNESS_DOZING` | 3 | 低功耗环境显示（AOD） |
| `WAKEFULNESS_ASLEEP` | 0 | 屏幕关闭，CPU 可能挂起 |

状态图：

```mermaid
stateDiagram-v2
    [*] --> AWAKE : Boot /<br/>Power button
    AWAKE --> DREAMING : inactivity,<br/>dreams on
    AWAKE --> DOZING : sleep,<br/>doze on
    AWAKE --> ASLEEP : sleep,<br/>no dream/doze
    DREAMING --> DOZING : dream ends,<br/>doze starts
    DREAMING --> AWAKE : touch /<br/>power button
    DOZING --> ASLEEP : doze ends
    DOZING --> AWAKE : power /<br/>wake event
    ASLEEP --> AWAKE : power / alarm /<br/>wake lock
    ASLEEP --> DOZING : alarm / notif,<br/>ambient display
```

### 29.1.4 脏位机制

`PowerManagerService` 使用一个名为 `mDirty` 的位域来跟踪电源状态中哪些方面发生了变化并需要重新计算。这是一种核心优化：无需在每次微小事件中都重新评估电源策略的每个方面，而仅重新计算脏位对应的部分。

```java
// PowerManagerService.java, lines 201-232
// Dirty bit: mWakeLocks changed
private static final int DIRTY_WAKE_LOCKS = 1 << 0;
// Dirty bit: mWakefulness changed
private static final int DIRTY_WAKEFULNESS = 1 << 1;
// Dirty bit: user activity was poked or may have timed out
private static final int DIRTY_USER_ACTIVITY = 1 << 2;
// Dirty bit: actual display power state was updated asynchronously
private static final int DIRTY_ACTUAL_DISPLAY_POWER_STATE_UPDATED = 1 << 3;
// Dirty bit: mBootCompleted changed
private static final int DIRTY_BOOT_COMPLETED = 1 << 4;
// Dirty bit: settings changed
private static final int DIRTY_SETTINGS = 1 << 5;
// Dirty bit: mIsPowered changed
private static final int DIRTY_IS_POWERED = 1 << 6;
// Dirty bit: mStayOn changed
private static final int DIRTY_STAY_ON = 1 << 7;
// Dirty bit: battery state changed
private static final int DIRTY_BATTERY_STATE = 1 << 8;
// Dirty bit: proximity state changed
private static final int DIRTY_PROXIMITY_POSITIVE = 1 << 9;
// Dirty bit: dock state changed
private static final int DIRTY_DOCK_STATE = 1 << 10;
// Dirty bit: brightness boost changed
private static final int DIRTY_SCREEN_BRIGHTNESS_BOOST = 1 << 11;
// Dirty bit: sQuiescent changed
private static final int DIRTY_QUIESCENT = 1 << 12;
// Dirty bit: attentive timer may have timed out
private static final int DIRTY_ATTENTIVE = 1 << 14;
// Dirty bit: display group wakefulness has changed
private static final int DIRTY_DISPLAY_GROUP_WAKEFULNESS = 1 << 16;
// Dirty bit: device postured state has changed
private static final int DIRTY_POSTURED_STATE = 1 << 17;
```

当任何属性改变时，通过 OR 操作设置对应的脏位，并调用 `updatePowerStateLocked()` 来重新评估所有脏位部分。

### 29.1.5 电源状态更新循环

`PowerManagerService` 的核心是 `updatePowerStateLocked()` 方法。每次任何电源相关状态发生变化时，该方法都会以多阶段循环方式运行：

```java
// PowerManagerService.java, line 2689
private void updatePowerStateLocked() {
    if (!mSystemReady || mDirty == 0 || mUpdatePowerStateInProgress) {
        return;
    }

    Trace.traceBegin(Trace.TRACE_TAG_POWER, "updatePowerState");
    mUpdatePowerStateInProgress = true;
    try {
        // Phase 0: Basic state updates.
        updateIsPoweredLocked(mDirty);
        updateStayOnLocked(mDirty);
        updateScreenBrightnessBoostLocked(mDirty);

        // Phase 1: Update wakefulness.
        // Loop because the wake lock and user activity computations are
        // influenced by changes in wakefulness.
        final long now = mClock.uptimeMillis();
        int dirtyPhase2 = 0;
        for (;;) {
            int dirtyPhase1 = mDirty;
            dirtyPhase2 |= dirtyPhase1;
            mDirty = 0;

            updateWakeLockSummaryLocked(dirtyPhase1);
            updateUserActivitySummaryLocked(now, dirtyPhase1);
            updateAttentiveStateLocked(now, dirtyPhase1);
            if (!updateWakefulnessLocked(dirtyPhase1)) {
                break;
            }
        }

        // Phase 2: Lock profiles that became inactive/not kept awake.
        updateProfilesLocked(now);

        // Phase 3: Update power state of all PowerGroups.
        final boolean powerGroupsBecameReady = updatePowerGroupsLocked(dirtyPhase2);

        // Phase 4: Update dream state (depends on power group ready signal).
        updateDreamLocked(dirtyPhase2, powerGroupsBecameReady);

        // Phase 5: Send notifications, if needed.
        finishWakefulnessChangeIfNeededLocked();

        // Phase 6: Notify screen timeout policy changes if needed.
        notifyScreenTimeoutPolicyChangesLocked();

        // Phase 7: Update suspend blocker.
        // Because we might release the last suspend blocker here, we need
        // to make sure we finished everything else first!
        updateSuspendBlockerLocked();
    } finally {
        Trace.traceEnd(Trace.TRACE_TAG_POWER);
        mUpdatePowerStateInProgress = false;
    }
}
```

这七个阶段构成了 Android 电源管理的心跳。阶段 1 会在内部循环，因为唤醒状态的变化可能会使唤醒锁或用户活动摘要失效，从而需要再次迭代。

```mermaid
flowchart TD
    A["Phase 0: Basic state\n(power, stay-on, brightness boost)"] --> B["Phase 1: Wakefulness loop"]
    B --> B1["updateWakeLockSummaryLocked()"]
    B1 --> B2["updateUserActivitySummaryLocked()"]
    B2 --> B3["updateAttentiveStateLocked()"]
    B3 --> B4{"updateWakefulnessLocked()\nchanged?"}
    B4 -- Yes --> B1
    B4 -- No --> C["Phase 2: Profile timeouts"]
    C --> D["Phase 3: PowerGroup states"]
    D --> E["Phase 4: Dream state"]
    E --> F["Phase 5: Notifications"]
    F --> F2["Phase 6: Screen timeout policy"]
    F2 --> G["Phase 7: Suspend blockers"]
```

### 29.1.6 完整更新流程详解

为了展示各阶段如何协同工作，我们来追踪一个具体场景：用户按下电源键关闭屏幕。

```mermaid
sequenceDiagram
    participant HW as Power Button
    participant WMP as WindowManagerPolicy
    participant PMS as PowerManagerService
    participant PG as PowerGroup
    participant DM as DisplayManagerInternal
    participant HAL as Power HAL
    participant N as Notifier
    participant K as Kernel

    HW->>WMP: KEY_POWER (intercepted)
    WMP->>PMS: goToSleep(GO_TO_SLEEP_REASON_POWER_BUTTON)
    PMS->>PMS: goToSleepInternal()
    PMS->>PG: dozePowerGroupLocked()
    PG->>PG: setWakefulnessLocked(DOZING)
    PG->>N: onGroupWakefulnessChangeStarted()
    Note over PMS: mDirty |= DIRTY_WAKEFULNESS

    PMS->>PMS: updatePowerStateLocked()
    Note over PMS: Phase 0: updateIsPoweredLocked
    Note over PMS: Phase 1: loop
    PMS->>PMS: updateWakeLockSummaryLocked()
    PMS->>PMS: updateUserActivitySummaryLocked()
    PMS->>PMS: updateWakefulnessLocked()
    Note over PMS: Phase 3: updatePowerGroupsLocked
    PMS->>DM: requestPowerState(OFF)
    Note over PMS: Phase 4: updateDreamLocked
    Note over PMS: Phase 7: updateSuspendBlockerLocked
    PMS->>HAL: setMode(INTERACTIVE, false)
    PMS->>K: nativeReleaseSuspendBlocker("Display")
    Note over K: System may now suspend
```

`goToSleepInternal()` 方法会以逆序遍历所有电源组（PowerGroup），从而确保非默认组先于默认组完成状态转换：

```java
// PowerManagerService.java, line 7561
private void goToSleepInternal(IntArray groupIds, long eventTime,
        int reason, int flags) {
    // ...
    synchronized (mLock) {
        // Iterate from the end so that the wakefulness of all non-default
        // power groups is updated before default group.
        for (int i = groupIds.size() - 1; i >= 0; i--) {
            int groupId = groupIds.get(i);
            PowerGroup powerGroup = mPowerGroups.get(groupId);
            if ((flags & PowerManager.GO_TO_SLEEP_FLAG_SOFT_SLEEP) != 0) {
                if (!powerGroup.hasWakeLockKeepingScreenOnLocked()) {
                    mNotifier.showDismissibleKeyguard();
                }
                continue;
            }
            if (isNoDoze) {
                sleepPowerGroupLocked(powerGroup, eventTime, reason, uid);
            } else {
                dozePowerGroupLocked(powerGroup, eventTime, reason, uid,
                        false);
            }
        }
    }
}
```

注意 `GO_TO_SLEEP_FLAG_SOFT_SLEEP` 路径——它用于显示一个可消除的锁屏界面，而不是真正关闭屏幕，某些无障碍流程会用到此路径。

### 29.1.7 PowerGroup 唤醒状态转换

每个 `PowerGroup` 实现实际的唤醒状态转换。`wakePowerGroupLocked()` 方法处理唤醒操作：

```java
// PowerManagerService.java, line 2315
private void wakePowerGroupLocked(final PowerGroup powerGroup, long eventTime,
        @WakeReason int reason, String details, int uid,
        String opPackageName, int opUid) {
    if (mForceSuspendActive || !mSystemReady || (powerGroup == null)
            || hasWakeLockKeepingGroupAsleep(
                    powerGroup.getWakeLockSummaryLocked())) {
        return;
    }
    powerGroup.wakeUpLocked(eventTime, reason, details, uid,
            opPackageName, opUid, LatencyTracker.getInstance(mContext));
}
```

Doze 转换包含针对多显示场景的特殊逻辑。如果默认组有相邻的显示组仍处于交互状态，则默认组会进入睡眠状态而非 Doze 状态：

```java
// PowerManagerService.java, line 2363
private boolean dozePowerGroupLocked(final PowerGroup powerGroup,
        long eventTime, @GoToSleepReason int reason, int uid,
        boolean allowSleepToDozeTransition) {
    if (powerGroup.getGroupId() != Display.DEFAULT_DISPLAY_GROUP) {
        return sleepPowerGroupLocked(powerGroup, eventTime, reason, uid);
    }
    // For foldable/multi-display: if adjacent groups still interactive,
    // the default group sleeps instead of dozing
    if (com.android.server.display.feature.flags.Flags.separateTimeouts()) {
        boolean shouldSleep =
            (isDefaultAdjacentGroupInteractiveLocked())
            || (powerGroup.getWakefulnessLocked() == WAKEFULNESS_ASLEEP
                && !doAnyAdjacentGroupsExistLocked());
        if (shouldSleep && powerGroup.isDefaultOrAdjacentGroup()) {
            return sleepPowerGroupLocked(powerGroup, eventTime, reason, uid);
        }
    }
    return powerGroup.dozeLocked(eventTime, uid, reason,
            allowSleepToDozeTransition);
}
```

### 29.1.8 PowerManagerService 初始化

`PowerManagerService` 在系统服务器启动期间创建并注册。其构造函数会创建处理线程、挂起阻断器以及原生封装：

```java
// PowerManagerService.java, line 1216
public PowerManagerService(Context context) {
    this(context, new Injector());
}
```

`Injector` 模式允许在测试时用模拟实现替换真实实现。关键初始化步骤：

1. 创建优先级为 `THREAD_PRIORITY_DISPLAY` 的**处理线程**
2. 创建三个**挂起阻断器**：Booting、WakeLocks 和 Display
3. 通过 JNI 调用 `nativeInit()` 进行**原生初始化**，该调用会连接 Power HAL
4. 默认启动时禁用自动挂起并启用交互模式
5. 从系统属性 `ro.boot.quiescent` 读取 `sQuiescent` 标志

```java
// PowerManagerService.java, line 1304
synchronized (mLock) {
    mBootingSuspendBlocker =
            mInjector.createSuspendBlocker(this, "PowerManagerService.Booting");
    mWakeLockSuspendBlocker =
            mInjector.createSuspendBlocker(this, "PowerManagerService.WakeLocks");
    mDisplaySuspendBlocker =
            mInjector.createSuspendBlocker(this, "PowerManagerService.Display");
    // ...
    mNativeWrapper.nativeInit(this);
    mNativeWrapper.nativeSetAutoSuspend(false);
    mNativeWrapper.nativeSetPowerMode(Mode.INTERACTIVE, true);
    mNativeWrapper.nativeSetPowerMode(Mode.DOUBLE_TAP_TO_WAKE, false);
}
```

在 `systemReady()` 期间，服务会连接到 `DisplayManagerInternal`、`DreamManagerInternal`、`WindowManagerPolicy` 和 `BatteryManagerInternal`。它还会为默认显示组创建默认的 `PowerGroup`，并注册一个 `DisplayGroupListener` 来跟踪动态显示设备的添加。

---
## 29.2 PowerManagerService

### 29.2.1 服务架构

`PowerManagerService` 继承自 `SystemService` 并实现 `Watchdog.Monitor`。它对外发布两个服务接口：

1. **Binder 服务** (`Context.POWER_SERVICE`) —— `IPowerManager` AIDL 接口，可供应用程序访问
2. **本地服务** (`PowerManagerInternal`) —— 供其他系统服务使用的进程内 API

```java
// PowerManagerService.java, line 1361
@Override
public void onStart() {
    publishBinderService(Context.POWER_SERVICE, mBinderService,
            /* allowIsolated= */ false, DUMP_FLAG_PRIORITY_CRITICAL);
    publishLocalService(PowerManagerInternal.class, mLocalService);
    Watchdog.getInstance().addMonitor(this);
    Watchdog.getInstance().addThread(mHandler);
}
```

Watchdog 注册至关重要：如果 `PowerManagerService` 发生死锁，Watchdog 将杀死并重启 `system_server`。

### 29.2.2 唤醒锁汇总位

在内部，`PowerManagerService` 将所有活跃唤醒锁的摘要信息维护为一个位域。这避免了每次决策时遍历完整的唤醒锁列表：

```java
// PowerManagerService.java, lines 234-244
// Summarizes the state of all active wakelocks.
static final int WAKE_LOCK_CPU = 1 << 0;
static final int WAKE_LOCK_SCREEN_BRIGHT = 1 << 1;
static final int WAKE_LOCK_SCREEN_DIM = 1 << 2;
static final int WAKE_LOCK_BUTTON_BRIGHT = 1 << 3;
static final int WAKE_LOCK_PROXIMITY_SCREEN_OFF = 1 << 4;
static final int WAKE_LOCK_STAY_AWAKE = 1 << 5;
static final int WAKE_LOCK_DOZE = 1 << 6;
static final int WAKE_LOCK_DRAW = 1 << 7;
static final int WAKE_LOCK_SCREEN_TIMEOUT_OVERRIDE = 1 << 8;
static final int WAKE_LOCK_PARTIAL_SLEEP = 1 << 9;
```

类似地，用户活动也被汇总：

```java
// Summarizes the user activity state.
static final int USER_ACTIVITY_SCREEN_BRIGHT = 1 << 0;
static final int USER_ACTIVITY_SCREEN_DIM = 1 << 1;
static final int USER_ACTIVITY_SCREEN_DREAM = 1 << 2;
```

### 29.2.3 用户活动与超时

用户活动是保持屏幕亮起的机制。触摸事件、按键按下和其他交互会调用 `userActivity()`，从而重置非活动计时器。屏幕超时时间由 `Settings.System.SCREEN_OFF_TIMEOUT` 设置决定。

用户活动流程：

```mermaid
sequenceDiagram
    participant App as Application
    participant PM as PowerManager
    participant PMS as PowerManagerService
    participant PG as PowerGroup

    App->>PM: userActivity(eventTime, event)
    PM->>PMS: userActivityInternal()
    PMS->>PMS: userActivityNoUpdateLocked()
    Note over PMS: Record lastUserActivityTime
    PMS->>PMS: mDirty |= DIRTY_USER_ACTIVITY
    PMS->>PMS: updatePowerStateLocked()
    PMS->>PMS: updateUserActivitySummaryLocked()
    Note over PMS: Calculate timeout based on<br/>screen_off_timeout setting
    PMS->>PG: Update display power request
```

### 29.2.4 休眠与唤醒

`goToSleep()` 和 `wakeUp()` 方法驱动设备在唤醒状态之间切换。这些方法可由电源按钮、超时或编程方式触发。

**休眠原因**（来自 `PowerManager`）：

- `GO_TO_SLEEP_REASON_APPLICATION` —— 应用程序请求休眠
- `GO_TO_SLEEP_REASON_DEVICE_ADMIN` —— 设备管理员强制休眠
- `GO_TO_SLEEP_REASON_TIMEOUT` —— 用户非活动超时
- `GO_TO_SLEEP_REASON_LID_SWITCH` —— 笔记本盖合上
- `GO_TO_SLEEP_REASON_POWER_BUTTON` —— 用户按下电源按钮
- `GO_TO_SLEEP_REASON_HDMI` —— HDMI 已移除
- `GO_TO_SLEEP_REASON_SLEEP_BUTTON` —— 专用休眠按钮
- `GO_TO_SLEEP_REASON_ACCESSIBILITY` —— 无障碍操作
- `GO_TO_SLEEP_REASON_FORCE_SUSPEND` —— 强制挂起
- `GO_TO_SLEEP_REASON_DISPLAY_GROUPS_TURNED_OFF` —— 所有显示组已关闭
- `GO_TO_SLEEP_REASON_DISPLAY_GROUP_REMOVED` —— 显示组已移除
- `GO_TO_SLEEP_REASON_QUIESCENT` —— 静默启动模式

**唤醒原因**（来自 `PowerManager`）：

- `WAKE_REASON_POWER_BUTTON` —— 电源按钮按下
- `WAKE_REASON_APPLICATION` —— 应用程序请求
- `WAKE_REASON_PLUGGED_IN` —— 充电器连接
- `WAKE_REASON_GESTURE` —— 手势检测
- `WAKE_REASON_WAKE_KEY` —— 唤醒键按下
- `WAKE_REASON_WAKE_MOTION` —— 运动检测
- `WAKE_REASON_DREAM_FINISHED` —— 屏保结束
- `WAKE_REASON_DISPLAY_GROUP_ADDED` —— 新显示设备连接
- `WAKE_REASON_DISPLAY_GROUP_TURNED_ON` —— 显示设备开启

### 29.2.5 电源组

从 Android 12 开始，`PowerManagerService` 通过 `PowerGroup` 对象按每显示组管理电源状态。每个 `DisplayGroup`（一组共享电源状态的显示设备）都有一个对应的 `PowerGroup`。

```java
// PowerGroup.java, line 61
public class PowerGroup {
    private final int mGroupId;
    private int mWakefulness;
    private int mWakeLockSummary;
    private int mUserActivitySummary;
    private long mLastWakeTime;
    private long mLastSleepTime;
    final DisplayPowerRequest mDisplayPowerRequest = new DisplayPowerRequest();
    // ...
}
```

默认显示组始终存在。当外接显示设备或虚拟显示设备连接时，会动态创建其他组。非默认组可以标记为"与默认组相邻"，这意味着它们与默认组共享电源按钮和锁定行为：

```java
// PowerManagerService.java, line 872
private boolean isDefaultGroupAdjacent(int groupId) {
    long flags = mDisplayManagerInternal.getDisplayGroupFlags(groupId);
    return (flags & DisplayGroup.FLAG_DEFAULT_GROUP_ADJACENT) != 0;
}
```

`PowerGroupWakefulnessChangeListener` 负责处理唤醒状态转换：

```java
// PowerManagerService.java, line 729
private final class PowerGroupWakefulnessChangeListener implements
        PowerGroup.PowerGroupListener {
    @Override
    public void onWakefulnessChangedLocked(int groupId, int wakefulness,
            long eventTime, int reason, int uid, int opUid,
            String opPackageName, String details) {
        mWakefulnessChanging = true;
        mDirty |= DIRTY_WAKEFULNESS;
        // ...
        mDirty |= DIRTY_DISPLAY_GROUP_WAKEFULNESS;
        mNotifier.onGroupWakefulnessChangeStarted(groupId, wakefulness,
                reason, eventTime);
        updateGlobalWakefulnessLocked(eventTime, reason, uid, opUid,
                opPackageName, details);
        updatePowerStateLocked();
    }
}
```

### 29.2.6 显示电源集成

`PowerManagerService` 通过 `DisplayManagerInternal` 驱动显示电源状态。每个 `PowerGroup` 维护一个 `DisplayPowerRequest`，其中指定了所需的显示状态（ON、OFF、DOZE 等）和亮度级别。

显示电源请求在 `updatePowerGroupsLocked()`（电源状态更新的第三阶段）中计算，并通过以下方式应用：

```
mDisplayManagerInternal.requestPowerState(groupId, mDisplayPowerRequest)
```

显示电源控制器异步应用该状态，并通过 `mDisplayPowerCallbacks` 进行回通知，该回调设置 `DIRTY_ACTUAL_DISPLAY_POWER_STATE_UPDATED` 以触发新一轮电源状态评估。

### 29.2.7 通知器

`Notifier` 类负责向系统其余部分广播电源状态变化。它发送如下广播：

- `ACTION_SCREEN_ON` / `ACTION_SCREEN_OFF`
- `ACTION_DREAMING_STARTED` / `ACTION_DREAMING_STOPPED`
- `ACTION_DEVICE_IDLE_MODE_CHANGED`

通知器在主循环器（而非电源管理器处理线程）上运行，以避免干扰关键电源管理时序：

```java
// PowerManagerService.java, line 1420
mNotifier = mInjector.createNotifier(Looper.getMainLooper(), mContext,
        mBatteryStats,
        mInjector.createSuspendBlocker(this,
                "PowerManagerService.Broadcasts"),
        mPolicy, mFaceDownDetector, mScreenUndimDetector,
        BackgroundThread.getExecutor(), mFeatureFlags);
```

### 29.2.8 消息处理

`PowerManagerService` 使用基于消息的处理来执行延迟操作：

```java
// PowerManagerService.java, lines 182-199
private static final int MSG_USER_ACTIVITY_TIMEOUT = 1;
private static final int MSG_SANDMAN = 2;
private static final int MSG_SCREEN_BRIGHTNESS_BOOST_TIMEOUT = 3;
private static final int MSG_CHECK_FOR_LONG_WAKELOCKS = 4;
private static final int MSG_ATTENTIVE_TIMEOUT = 5;
private static final int MSG_RELEASE_ALL_OVERRIDE_WAKE_LOCKS = 6;
private static final int MSG_PROCESS_FROZEN_STATE_CHANGED = 7;
private static final int MSG_FORCE_DISABLE_WAKELOCKS = 8;
```

`MSG_SANDMAN` 消息特别值得关注——它是触发屏保和微光模式转换的机制。当用户活动计时器到期时，系统会调度 `MSG_SANDMAN`，最终调用 `DreamManagerService` 来启动或停止屏幕保护 / 环境显示。

### 29.2.9 设置观察者

`PowerManagerService` 为许多影响电源行为的系统设置注册了内容观察者：

- `SCREENSAVER_ENABLED` —— 是否启用屏保
- `SCREENSAVER_ACTIVATE_ON_SLEEP` —— 休眠时是否启动屏保
- `SCREENSAVER_ACTIVATE_ON_DOCK` —— 连接底座时是否启动屏保
- `SCREEN_OFF_TIMEOUT` —— 屏幕超时时间
- `SLEEP_TIMEOUT` —— 附加休眠超时时间
- `ATTENTIVE_TIMEOUT` —— 关注（非关注休眠警告）超时时间
- `STAY_ON_WHILE_PLUGGED_IN` —— 充电时保持屏幕亮起
- `DOZE_ALWAYS_ON` —— 始终开启微光显示
- `DOUBLE_TAP_TO_WAKE` —— 双击唤醒手势
- `THEATER_MODE_ON` —— 影院模式

### 29.2.10 省电模式集成

省电模式通过省电子系统与 `PowerManagerService` 紧密集成：

```
frameworks/base/services/core/java/com/android/server/power/batterysaver/
    BatterySaverController.java
    BatterySaverPolicy.java
    BatterySaverStateMachine.java
    BatterySavingStats.java
```

`BatterySaverStateMachine` 根据设备支持情况有条件地创建：

```java
// PowerManagerService.java, line 1247
mBatterySaverSupported = mContext.getResources().getBoolean(
        com.android.internal.R.bool.config_batterySaverSupported);
mBatterySaverStateMachine =
        mBatterySaverSupported
            ? mInjector.createBatterySaverStateMachine(mLock, mContext)
            : null;
```

`BatterySaverPolicy` 定义了省电模式激活时应用的限制条件：

```java
// BatterySaverPolicy.java
static final String KEY_LOCATION_MODE = "location_mode";
static final String KEY_DISABLE_VIBRATION = "disable_vibration";
static final String KEY_DISABLE_ANIMATION = "disable_animation";
static final String KEY_SOUNDTRIGGER_MODE = "soundtrigger_mode";
static final String KEY_ENABLE_FIREWALL = "enable_firewall";
static final String KEY_ENABLE_BRIGHTNESS_ADJUSTMENT =
        "enable_brightness_adjustment";
static final String KEY_ENABLE_DATASAVER = "enable_datasaver";
```

当省电模式激活时，`PowerManagerService` 会通知 Power HAL：

```java
nativeSetPowerMode(Mode.LOW_POWER, true);
```

这样，供应商 HAL 可以降低 CPU 频率、禁用大核、降低 GPU 时钟并采取其他省电操作。

```mermaid
flowchart TD
    A["Battery drops below threshold"] --> B["BatterySaverStateMachine\nactivates saver"]
    B --> C["BatterySaverController\napplies restrictions"]
    C --> D["Location: GPS disabled"]
    C --> E["Vibration: disabled"]
    C --> F["Animation: disabled"]
    C --> G["Network firewall: enabled"]
    C --> H["Screen brightness: reduced"]
    C --> I["Data Saver: enabled"]
    B --> J["PowerManagerService\nnativeSetPowerMode(LOW_POWER, true)"]
    J --> K["Power HAL reduces\nCPU/GPU frequencies"]
```

### 29.2.11 静默模式

静默模式是一种特殊启动模式，在此模式下设备启动后屏幕保持关闭。这用于无头设备或工厂测试：

```java
// PowerManagerService.java, line 263
private static final String SYSTEM_PROPERTY_QUIESCENT = "ro.boot.quiescent";

// Constructor:
sQuiescent = mSystemProperties.get(SYSTEM_PROPERTY_QUIESCENT, "0").equals("1");

// After boot completes:
if (sQuiescent) {
    sleepPowerGroupLocked(
            mPowerGroups.get(Display.DEFAULT_DISPLAY_GROUP),
            mClock.uptimeMillis(),
            PowerManager.GO_TO_SLEEP_REASON_QUIESCENT,
            Process.SYSTEM_UID);
}
```

### 29.2.12 正面朝下检测

`PowerManagerService` 包含一个 `FaceDownDetector`，它使用加速度计检测设备是否正面朝下放置。检测到时，屏幕超时时间会缩短：

```java
// PowerManagerService.java, line 1333
private void onFlip(boolean isFaceDown) {
    synchronized (mLock) {
        mIsFaceDown = isFaceDown;
        if (isFaceDown) {
            final long currentTime = mClock.uptimeMillis();
            mLastFlipTime = currentTime;
            // Trigger user activity to start the shorter timeout
            userActivityInternal(Display.DEFAULT_DISPLAY, currentTime,
                    PowerManager.USER_ACTIVITY_EVENT_FACE_DOWN,
                    PowerManager.USER_ACTIVITY_FLAG_NO_CHANGE_LIGHTS,
                    Process.SYSTEM_UID);
        }
    }
    if (isFaceDown) {
        mFaceDownDetector.setMillisSaved(millisUntilNormalTimeout);
    }
}
```

### 29.2.13 注意力检测

`AttentionDetector` 使用设备的注意力检测服务（通常基于摄像头）来确定用户是否正在注视屏幕。如果用户处于专注状态，屏幕超时时间会延长：

```java
// PowerManagerService.java, line 1243
mAttentionDetector = new AttentionDetector(this::onUserAttention, mLock);
```

这可以防止用户在没有触摸屏幕的情况下阅读时屏幕提前关闭的烦人情况。

### 29.2.14 屏幕去暗检测

`ScreenUndimDetector` 跟踪在屏幕关闭前的调暗期间，用户交互导致屏幕去暗（取消调暗）的情况。如果用户频繁触发去暗，系统可以学习并延长超时时间。

### 29.2.15 无线充电器检测

`WirelessChargerDetector` 使用传感器确认无线充电底座放置。这可以防止设备从充电器上移开时的误唤醒，并在底座上时实现正确的唤醒行为：

```java
// PowerManagerService.java, line 1439
mWirelessChargerDetector = mInjector.createWirelessChargerDetector(
        sensorManager,
        mInjector.createSuspendBlocker(this,
                "PowerManagerService.WirelessChargerDetector"),
        mHandler);
```

---
## 29.3 唤醒锁（WakeLocks）

### 29.3.1 唤醒锁级别（Wake Lock Levels）

唤醒锁是应用程序用来防止设备（或其部分）进入睡眠状态的基本机制。每个唤醒锁都有一个级别和可选标志。

唤醒锁级别定义在 `android.os.PowerManager` 中：

```java
// frameworks/base/core/java/android/os/PowerManager.java
public static final int PARTIAL_WAKE_LOCK = 0x00000001;
public static final int SCREEN_DIM_WAKE_LOCK = 0x00000006;      // @Deprecated
public static final int SCREEN_BRIGHT_WAKE_LOCK = 0x0000000a;   // @Deprecated
public static final int FULL_WAKE_LOCK = 0x0000001a;            // @Deprecated
public static final int PROXIMITY_SCREEN_OFF_WAKE_LOCK = 0x00000020;
public static final int DOZE_WAKE_LOCK = 0x00000040;            // @SystemApi
public static final int DRAW_WAKE_LOCK = 0x00000080;            // @SystemApi
```

| 级别 | CPU | 屏幕 | 键盘 | 说明 |
|-------|-----|--------|----------|-------|
| `PARTIAL_WAKE_LOCK` | 开启 | -- | -- | 最常用。CPU 保持开启，屏幕可关闭。 |
| `SCREEN_DIM_WAKE_LOCK` | 开启 | 变暗 | -- | 已弃用。改用 `FLAG_KEEP_SCREEN_ON`。 |
| `SCREEN_BRIGHT_WAKE_LOCK` | 开启 | 亮屏 | -- | 已弃用。 |
| `FULL_WAKE_LOCK` | 开启 | 亮屏 | 亮屏 | 已弃用。 |
| `PROXIMITY_SCREEN_OFF_WAKE_LOCK` | 开启 | 关闭/开启 | -- | 当面部靠近传感器时关闭屏幕。 |
| `DOZE_WAKE_LOCK` | 开启 | -- | -- | 仅系统可用。保持低电耗模式（doze）运行。 |
| `DRAW_WAKE_LOCK` | 开启 | -- | -- | 仅系统可用。允许在低电耗模式期间进行绘制。 |

### 29.3.2 唤醒锁标志（Wake Lock Flags）

可选标志可修改唤醒锁行为：

```java
// PowerManager.java
public static final int ACQUIRE_CAUSES_WAKEUP = 0x10000000;
public static final int ON_AFTER_RELEASE = 0x20000000;
```

- **`ACQUIRE_CAUSES_WAKEUP`** —— 获取唤醒锁时也会点亮屏幕。目标为 Android V 及以上版本的应用必须持有 `TURN_SCREEN_ON` 权限。
- **`ON_AFTER_RELEASE`** —— 释放唤醒锁时，通过触发用户活动（user activity）使屏幕保持更长时间开启。

### 29.3.3 唤醒锁内部类（WakeLock Inner Class）

在 `PowerManagerService` 内部，每个已获取的唤醒锁都由一个 `WakeLock` 对象跟踪：

```java
// PowerManagerService.java, line 5704
/* package */ final class WakeLock implements IBinder.DeathRecipient,
        IBinder.FrozenStateChangeCallback {
    public final IBinder mLock;
    public final int mDisplayId;
    public int mFlags;
    public String mTag;
    public final String mPackageName;
    public WorkSource mWorkSource;
    public String mHistoryTag;
    public final int mOwnerUid;
    public final int mOwnerPid;
    public final UidState mUidState;
    public long mAcquireTime;
    public boolean mNotifiedAcquired;
    public boolean mNotifiedLong;
    public boolean mDisabled;
    private boolean mIsFrozen;
    public IWakeLockCallback mCallback;
    // ...
}
```

`WakeLock` 实现了 `IBinder.DeathRecipient` —— 如果持有进程死亡，唤醒锁会通过 `binderDied()` 自动释放：

```java
@Override
public void binderDied() {
    unlinkToDeath();
    PowerManagerService.this.handleWakeLockDeath(this);
}
```

它还实现了 `IBinder.FrozenStateChangeCallback`。当进程被系统冻结（缓存）时，其唤醒锁可被自动禁用：

```java
@Override
public void onFrozenStateChanged(IBinder who, int state) {
    if (mFeatureFlags.isDisableFrozenProcessWakelocksEnabled()) {
        Message msg = mHandler.obtainMessage(MSG_PROCESS_FROZEN_STATE_CHANGED,
                state, /* arg2= */ 0, mLock);
        mHandler.sendMessageAtTime(msg, mClock.uptimeMillis());
    }
}
```

### 29.3.4 获取唤醒锁（Acquiring Wake Locks）

获取流程：

```mermaid
sequenceDiagram
    participant App as Application
    participant PM as PowerManager.WakeLock
    participant BS as BinderService
    participant PMS as PowerManagerService
    participant BStats as BatteryStats

    App->>PM: acquire()
    PM->>BS: acquireWakeLock(lock, flags, tag, ...)
    BS->>PMS: acquireWakeLockInternal()
    Note over PMS: Find or create WakeLock object
    PMS->>PMS: applyWakeLockFlagsOnAcquireLocked()
    Note over PMS: Handle ACQUIRE_CAUSES_WAKEUP
    PMS->>PMS: mDirty |= DIRTY_WAKE_LOCKS
    PMS->>PMS: updatePowerStateLocked()
    PMS->>BStats: notifyWakeLockAcquiredLocked()
    Note over BStats: Track per-UID energy cost
```

`PowerManagerService` 中的内部获取逻辑：

```java
// PowerManagerService.java, line 1676
private void acquireWakeLockInternal(IBinder lock, int displayId, int flags,
        String tag, String packageName, WorkSource ws, String historyTag,
        int uid, int pid, @Nullable IWakeLockCallback callback) {
    synchronized (mLock) {
        // ...
        WakeLock wakeLock;
        int index = findWakeLockIndexLocked(lock);
        boolean notifyAcquire;
        if (index >= 0) {
            wakeLock = mWakeLocks.get(index);
            if (!wakeLock.hasSameProperties(flags, tag, ws, uid, pid, callback)) {
                notifyWakeLockChangingLocked(wakeLock, flags, tag, packageName,
                        uid, pid, ws, historyTag, callback);
                wakeLock.updateProperties(flags, tag, packageName, ws,
                        historyTag, uid, pid, callback);
            }
            notifyAcquire = false;
        } else {
            UidState state = mUidState.get(uid);
            if (state == null) {
                state = new UidState(uid);
                state.mProcState = ActivityManager.PROCESS_STATE_NONEXISTENT;
                mUidState.put(uid, state);
            }
            state.mNumWakeLocks++;
            wakeLock = new WakeLock(lock, displayId, flags, tag, packageName,
                    ws, historyTag, uid, pid, state, callback);
            mWakeLocks.add(wakeLock);
            setWakeLockDisabledStateLocked(wakeLock);
            notifyAcquire = true;
        }

        applyWakeLockFlagsOnAcquireLocked(wakeLock);
        addFrozenStateChangeCallbacksLocked(wakeLock);
        mDirty |= DIRTY_WAKE_LOCKS;
        updatePowerStateLocked();
        if (notifyAcquire) {
            notifyWakeLockAcquiredLocked(wakeLock);
        }
    }
}
```

关键点：

- 唤醒锁通过其 `IBinder` 令牌（token）标识，而非标签（tag）
- 如果具有相同令牌的唤醒锁已存在，则更新其属性
- `UidState` 跟踪每个 UID 的唤醒锁计数
- `setWakeLockDisabledStateLocked()` 可能会在 UID 处于设备空闲白名单（device idle whitelist）、低电耗待机（low power standby）或进程被缓存时禁用锁

### 29.3.5 唤醒锁禁用（Wake Lock Disabling）

`PowerManagerService` 可在以下几种情况下禁用唤醒锁：

1. **设备空闲模式（Device Idle Mode）**：当设备处于深度或浅度低电耗模式时，仅尊重来自白名单应用的唤醒锁：
   ```java
   int[] mDeviceIdleWhitelist = new int[0];
   int[] mDeviceIdleTempWhitelist = new int[0];
   ```

2. **低电耗待机（Low Power Standby）**：一个独立的允许列表控制哪些 UID 在低电耗待机期间可以持有唤醒锁：
   ```java
   int[] mLowPowerStandbyAllowlist = new int[0];
   ```

3. **缓存进程（Cached Processes）**：当 `NO_CACHED_WAKE_LOCKS` 为 true（默认）时，禁用来自缓存状态进程的唤醒锁。

4. **冻结进程（Frozen Processes）**：从 `isDisableFrozenProcessWakelocksEnabled` 特性标志开始，禁用来自冻结（cgroup-frozen）进程的唤醒锁。

### 29.3.6 长时间唤醒锁检测（Long Wake Lock Detection）

`PowerManagerService` 定期检查持有时间超过预期的唤醒锁：

```java
// PowerManagerService.java, line 257
static final long MIN_LONG_WAKE_CHECK_INTERVAL = 60*1000;
```

会调度一个 `MSG_CHECK_FOR_LONG_WAKELOCKS` 消息，当触发时，任何持有超过阈值的唤醒锁都会通过 `mNotifiedLong = true` 标记，并报告给电池统计（battery stats）。

### 29.3.7 唤醒锁日志（Wake Lock Log）

`WakeLockLog` 提供用于唤醒锁事件的压缩内存环状缓冲区。它使用多种优化来减少内存占用：

```java
// WakeLockLog.java, line 40
// The main log is basically just a sequence of the two wake lock events
// (ACQUIRE and RELEASE). Each entry in the log stores:
//   event type (RELEASE | ACQUIRE),
//   time (64-bit from System.currentTimeMillis()),
//   wake-lock ID {ownerUID (int) + tag (String)},
//   wake-lock flags
```

优化包括：

- **相对时间（Relative time）**：使用 8 位增量代替 64 位时间戳
- **标签数据库（Tag database）**：使用标签表中的 7 位索引代替完整字符串
- **TIME_RESET 事件**：当增量对于 8 位而言过大时使用

### 29.3.8 屏幕锁分类（Screen Lock Classification）

`PowerManagerService` 将唤醒锁分类为「屏幕锁」（screen locks），如果它们影响显示：

```java
// PowerManagerService.java, line 1748
public static boolean isScreenLock(int flags) {
    switch (flags & PowerManager.WAKE_LOCK_LEVEL_MASK) {
        case PowerManager.FULL_WAKE_LOCK:
        case PowerManager.SCREEN_BRIGHT_WAKE_LOCK:
        case PowerManager.SCREEN_DIM_WAKE_LOCK:
            return true;
    }
    return false;
}
```

屏幕锁阻止显示屏关闭，而 `PARTIAL_WAKE_LOCK` 仅阻止 CPU 休眠。

### 29.3.9 电池影响跟踪（Battery Impact Tracking）

每次唤醒锁获取和释放都会报告给 `BatteryStatsService`，该服务将保持 CPU 活跃的能耗归因于持有 UID。这些数据可在电池使用 UI 和通过 `dumpsys batterystats` 中看到。

```mermaid
flowchart LR
    A[App acquires\nPARTIAL_WAKE_LOCK] --> B[PowerManagerService\nrecords acquire]
    B --> C[BatteryStatsService\nnoteAcquireWakeLock]
    C --> D[BatteryStatsImpl\ntrack per-UID time]
    D --> E[Battery Usage UI\nshows app's drain]
```

### 29.3.10 WorkSource 归属（WorkSource Attribution）

唤醒锁支持 `WorkSource` 归属，允许系统服务将唤醒锁归因于与实际持有者不同的 UID。这对于准确的电池归属至关重要：

```java
// WakeLock inner class fields
public WorkSource mWorkSource;
```

例如，当 `SyncManager` 代表应用执行同步适配器时，它会使用该应用的 UID 作为 `WorkSource` 获取唤醒锁。这确保电池消耗计算到应用而非系统。

`WorkSource` 还支持 `WorkChain`，用于模拟工作归属的链式结构：

```java
// PowerManagerService.java
private static WorkChain getFirstNonEmptyWorkChain(WorkSource workSource) {
    if (workSource.getWorkChains() == null) {
        return null;
    }
    for (WorkChain workChain : workSource.getWorkChains()) {
        if (workChain.getSize() > 0) {
            return workChain;
        }
    }
    return null;
}
```

### 29.3.11 唤醒锁最佳实践（Wake Lock Best Practices）

从框架实现中，总结出以下最佳实践：

1. **始终使用 PARTIAL_WAKE_LOCK**：屏幕级别的唤醒锁已被弃用。请改用窗口上的 `FLAG_KEEP_SCREEN_ON`。

2. **始终在 finally 块中释放**：由于唤醒锁跟踪持有的绑定器（binder），泄漏的唤醒锁会在进程死亡时释放，但在此之前造成的电池消耗可能很大。

3. **使用超时**：`WakeLock.acquire(timeout)` 会在指定时间后自动释放，提供安全网。

4. **使用 WorkSource 进行归属**：如果您的系统服务代表某个应用执行工作，请将 WorkSource 设置为该应用的 UID。

5. **最小化持有时间**：晚获取，早释放。唤醒锁持有时间越长，消耗的电量越多。

### 29.3.12 调试唤醒锁（Debugging Wake Locks）

`dumpsys power` 命令提供全面的唤醒锁信息：

```
Wake Locks: size=3
  PARTIAL_WAKE_LOCK    'AlarmManager' pkg=android  uid=1000  pid=1234
    flags=0x0  acq=2024-01-15 10:30:00.000 (age=5s)
  PARTIAL_WAKE_LOCK    '*sync*/com.google...' pkg=com.google...  uid=10045
    flags=0x0  acq=2024-01-15 10:30:02.000 (age=3s)  ws=WorkSource{10045}
  PROXIMITY_SCREEN_OFF 'ProximityLock'  pkg=com.android.phone  uid=1001
    flags=0x0  acq=2024-01-15 10:29:57.000 (age=10s)
```

唤醒锁摘要显示当前的组合状态：

```
mWakeLockSummary=0x1  (WAKE_LOCK_CPU)
```

以及挂起阻断器（suspend blocker）状态：

```
Suspend Blockers: size=3
  PowerManagerService.Booting: ref count=0
  PowerManagerService.WakeLocks: ref count=1
  PowerManagerService.Display: ref count=0
```

### 29.3.13 UidState 跟踪（UidState Tracking）

`PowerManagerService` 为每个 UID 维护状态，以实现高效的唤醒锁管理：

```java
// PowerManagerService.java
private final SparseArray<UidState> mUidState = new SparseArray<>();
```

每个 `UidState` 跟踪：

- UID 持有的唤醒锁数量
- 进程状态（前台、后台、缓存）
- UID 是活跃还是空闲

当 UID 转换到缓存状态且 `NO_CACHED_WAKE_LOCKS` 启用（默认）时，其所有唤醒锁被禁用。这阻止了缓存的应用通过残留的唤醒锁消耗电池。

### 29.3.14 常量类（The Constants Class）

`PowerManagerService` 包含一个内部类 `Constants`，用于读取 `Settings.Global.POWER_MANAGER_CONSTANTS` 中的配置：

```java
// PowerManagerService.java, line 928
private final class Constants extends ContentObserver {
    private static final String KEY_NO_CACHED_WAKE_LOCKS = "no_cached_wake_locks";
    private static final boolean DEFAULT_NO_CACHED_WAKE_LOCKS = true;
    public boolean NO_CACHED_WAKE_LOCKS = DEFAULT_NO_CACHED_WAKE_LOCKS;
    // ...
}
```

这允许无需修改代码即可运行时调整电源管理行为。

---
## 29.4 低耗电模式（Doze Mode）

### 29.4.1 概述

低耗电模式（内部称为「设备空闲」）是 Android 针对空闲设备最激进的省电机制。它会限制网络访问、推迟任务（jobs）、闹钟（alarms）和同步（sync）操作，并禁用大多数唤醒锁（wake locks）。

`DeviceIdleController` 管理两个独立的状态机：

- **浅度低耗电（Light Doze）** —— 快速进入，限制较轻
- **深度低耗电（Deep Doze）** —— 在长时间无操作且检测到静止后进入

源文件：
`frameworks/base/apex/jobscheduler/service/java/com/android/server/DeviceIdleController.java`

### 29.4.2 深度低耗电状态机

深度低耗电状态机包含以下状态：

```java
// DeviceIdleController.java, lines 412-438
static final int STATE_ACTIVE = 0;
static final int STATE_INACTIVE = 1;
static final int STATE_IDLE_PENDING = 2;
static final int STATE_SENSING = 3;
static final int STATE_LOCATING = 4;
static final int STATE_IDLE = 5;
static final int STATE_IDLE_MAINTENANCE = 6;
static final int STATE_QUICK_DOZE_DELAY = 7;
```

```mermaid
stateDiagram-v2
    [*] --> STATE_ACTIVE
    STATE_ACTIVE --> STATE_INACTIVE : Screen off, not charging
    STATE_ACTIVE --> STATE_QUICK_DOZE_DELAY : Quick Doze enabled

    STATE_INACTIVE --> STATE_IDLE_PENDING : Timer expires
    STATE_INACTIVE --> STATE_ACTIVE : Screen on / charging
    STATE_INACTIVE --> STATE_QUICK_DOZE_DELAY : Quick Doze enabled

    STATE_IDLE_PENDING --> STATE_SENSING : Timer expires
    STATE_IDLE_PENDING --> STATE_ACTIVE : Motion detected

    STATE_SENSING --> STATE_LOCATING : No motion detected
    STATE_SENSING --> STATE_ACTIVE : Motion detected
    STATE_SENSING --> STATE_IDLE : No location providers

    STATE_LOCATING --> STATE_IDLE : Location obtained or timeout
    STATE_LOCATING --> STATE_ACTIVE : Motion detected

    STATE_QUICK_DOZE_DELAY --> STATE_IDLE : Timer expires
    STATE_QUICK_DOZE_DELAY --> STATE_ACTIVE : Motion detected

    STATE_IDLE --> STATE_IDLE_MAINTENANCE : Maintenance window
    STATE_IDLE --> STATE_ACTIVE : Motion detected

    STATE_IDLE_MAINTENANCE --> STATE_IDLE : Maintenance complete
    STATE_IDLE_MAINTENANCE --> STATE_ACTIVE : Motion detected
```

状态推进过程如下：

1. **运行态（ACTIVE）**：设备正在使用中（屏幕亮、充电或存在动作）
2. **非活动态（INACTIVE）**：屏幕熄灭且未充电。计时器启动。
3. **待空闲态（IDLE_PENDING）**：初始等待期结束。启用显著动作传感器。
4. **感知态（SENSING）**：主动监测任何动作。
5. **定位态（LOCATING）**：获取位置信息并持续监测动作。
6. **空闲态（IDLE）**：深度低耗电生效。施加限制。维护窗口定期出现。
7. **维护态（IDLE_MAINTENANCE）**：短暂的维护窗口，用于执行推迟的工作。

每次设备进入 `STATE_IDLE` 后，距下一次维护窗口的时长会加倍（指数退避 exponential backoff），直至达到配置的最大值。

### 29.4.3 浅度低耗电状态机

浅度低耗电更简单且进入更快：

```java
// DeviceIdleController.java, lines 468-485
static final int LIGHT_STATE_ACTIVE = 0;
static final int LIGHT_STATE_INACTIVE = 1;
static final int LIGHT_STATE_IDLE = 4;
static final int LIGHT_STATE_WAITING_FOR_NETWORK = 5;
static final int LIGHT_STATE_IDLE_MAINTENANCE = 6;
static final int LIGHT_STATE_OVERRIDE = 7;
```

```mermaid
stateDiagram-v2
    [*] --> LIGHT_ACTIVE
    LIGHT_ACTIVE --> LIGHT_INACTIVE : Screen off, not charging
    LIGHT_ACTIVE --> LIGHT_OVERRIDE : Deep doze enters IDLE

    LIGHT_INACTIVE --> LIGHT_IDLE : Timer expires
    LIGHT_INACTIVE --> LIGHT_ACTIVE : Screen on / charging
    LIGHT_INACTIVE --> LIGHT_OVERRIDE : Deep doze enters IDLE

    LIGHT_IDLE --> LIGHT_WAITING_FOR_NETWORK : No network
    LIGHT_IDLE --> LIGHT_IDLE_MAINTENANCE : Timer expires
    LIGHT_IDLE --> LIGHT_ACTIVE : Screen on / charging
    LIGHT_IDLE --> LIGHT_OVERRIDE : Deep doze enters IDLE

    LIGHT_WAITING_FOR_NETWORK --> LIGHT_IDLE_MAINTENANCE : Timer or network
    LIGHT_WAITING_FOR_NETWORK --> LIGHT_ACTIVE : Screen on
    LIGHT_WAITING_FOR_NETWORK --> LIGHT_OVERRIDE : Deep doze enters IDLE

    LIGHT_IDLE_MAINTENANCE --> LIGHT_IDLE : Maintenance complete
    LIGHT_IDLE_MAINTENANCE --> LIGHT_ACTIVE : Screen on
    LIGHT_IDLE_MAINTENANCE --> LIGHT_OVERRIDE : Deep doze enters IDLE

    LIGHT_OVERRIDE --> LIGHT_ACTIVE : Motion / screen on
```

当深度低耗电进入 `STATE_IDLE` 时，浅度低耗电会转换到 `LIGHT_STATE_OVERRIDE` 状态并停止管理自身状态——深度低耗电完全接管控制。

### 29.4.4 维护窗口（Maintenance Windows）

在 `STATE_IDLE` 状态下，设备会定期进入维护窗口（`STATE_IDLE_MAINTENANCE` 或 `LIGHT_STATE_IDLE_MAINTENANCE`），此时可以执行推迟的工作：

- 待处理的闹钟触发
- 推迟的同步适配器运行
- 推迟的 JobScheduler 任务执行
- 网络访问短暂恢复

维护窗口的预算被跟踪记录：

```java
// DeviceIdleController.java
@GuardedBy("this")
private long mCurLightIdleBudget;

@GuardedBy("this")
private long mMaintenanceStartTime;
```

两次维护窗口之间的时长随周期增加而增大，直至配置的最大值。这防止设备在空闲时间过长时过多地处于维护状态。

### 29.4.5 深度低耗电的步骤实现

`stepIdleStateLocked()` 方法是深度低耗电状态机的核心。它一次将状态向前推进一步：

```java
// DeviceIdleController.java, line 3894
void stepIdleStateLocked(String reason) {
    // Safety: abort if in emergency call
    if (mEmergencyCallListener.isEmergencyCallActive()) {
        becomeActiveLocked("emergency", Process.myUid());
        return;
    }

    // Don't go idle if an alarm is about to fire
    if (isUpcomingAlarmClock()) {
        mActiveReason = ACTIVE_REASON_ALARM;
        becomeActiveLocked("alarm", Process.myUid());
        becomeInactiveIfAppropriateLocked();
        return;
    }

    // Check for blocking constraints
    if (mNumBlockingConstraints != 0 && !mForceIdle) {
        return;
    }

    switch (mState) {
        case STATE_INACTIVE:
            startMonitoringMotionLocked();
            scheduleAlarmLocked(mConstants.IDLE_AFTER_INACTIVE_TIMEOUT);
            moveToStateLocked(STATE_IDLE_PENDING, reason);
            break;

        case STATE_IDLE_PENDING:
            cancelLocatingLocked();
            mLocated = false;
            moveToStateLocked(STATE_SENSING, reason);
            if (mUseMotionSensor && mAnyMotionDetector.hasSensor()) {
                scheduleSensingTimeoutAlarmLocked(mConstants.SENSING_TIMEOUT);
                mNotMoving = false;
                mAnyMotionDetector.checkForAnyMotion();
                break;
            }
            // Fall through if no motion sensor

        case STATE_SENSING:
            cancelSensingTimeoutAlarmLocked();
            moveToStateLocked(STATE_LOCATING, reason);
            if (mIsLocationPrefetchEnabled) {
                scheduleAlarmLocked(mConstants.LOCATING_TIMEOUT);
                // Request location from fused and GPS providers
                // ...
                if (mLocating) break;
            }
            // Fall through if no location providers

        case STATE_LOCATING:
            cancelAlarmLocked();
            cancelLocatingLocked();
            mAnyMotionDetector.stop();
            // Fall through

        case STATE_QUICK_DOZE_DELAY:
            mNextIdlePendingDelay = mConstants.IDLE_PENDING_TIMEOUT;
            mNextIdleDelay = mConstants.IDLE_TIMEOUT;
            // Fall through

        case STATE_IDLE_MAINTENANCE:
            moveToStateLocked(STATE_IDLE, reason);
            scheduleAlarmLocked(mNextIdleDelay);
            // Exponential backoff for next idle period
            mNextIdleDelay = (long)(mNextIdleDelay * mConstants.IDLE_FACTOR);
            mNextIdleDelay = Math.min(mNextIdleDelay,
                    mConstants.MAX_IDLE_TIMEOUT);
            // Override light doze
            if (mLightState != LIGHT_STATE_OVERRIDE) {
                moveToLightStateLocked(LIGHT_STATE_OVERRIDE, "deep");
                cancelLightAlarmLocked();
            }
            mGoingIdleWakeLock.acquire();
            mHandler.sendEmptyMessage(MSG_REPORT_IDLE_ON);
            break;

        case STATE_IDLE:
            // Maintenance window: allow deferred work
            mActiveIdleOpCount = 1;
            mActiveIdleWakeLock.acquire();
            moveToStateLocked(STATE_IDLE_MAINTENANCE, reason);
            scheduleAlarmLocked(mNextIdlePendingDelay);
            // ...
            break;
    }
}
```

指数退避是一个关键的设计选择。进入 `STATE_IDLE` 后，到下一次维护窗口的延迟会按照 `IDLE_FACTOR`（默认 2.0）增加，上限为 `MAX_IDLE_TIMEOUT`。这意味着第一个空闲周期可能为 60 分钟，下一个为 120 分钟，再下一个为 240 分钟，直到达到配置的最大值。

### 29.4.5.1 低耗电时序常量

`DeviceIdleController.Constants` 类定义了时序参数。可以通过 `DeviceConfig` 或 `Settings.Global` 覆盖：

| 常量 | 默认值 | 描述 |
|------|--------|------|
| `INACTIVE_TIMEOUT` | 30 分钟 | 从运行态到非活动态的时间 |
| `SENSING_TIMEOUT` | 4 分钟 | 感知态的最大停留时间 |
| `LOCATING_TIMEOUT` | 30 秒 | 获取位置信息的最长时间 |
| `IDLE_AFTER_INACTIVE_TIMEOUT` | 30 分钟 | 待空闲态的持续时间 |
| `IDLE_PENDING_TIMEOUT` | 5 分钟 | 维护窗口的持续时间 |
| `IDLE_TIMEOUT` | 60 分钟 | 第一个空闲周期的持续时间 |
| `MAX_IDLE_TIMEOUT` | 6 小时 | 空闲周期的最长持续时间 |
| `IDLE_FACTOR` | 2.0 | 指数退避的乘数 |
| `LIGHT_IDLE_TIMEOUT` | 5 分钟 | 第一个浅度空闲周期 |
| `LIGHT_MAX_IDLE_TIMEOUT` | 15 分钟 | 浅度空闲周期的最长持续时间 |
| `LIGHT_IDLE_MAINTENANCE_MIN_BUDGET` | 1 分钟 | 浅度维护窗口的最小预算 |
| `LIGHT_IDLE_MAINTENANCE_MAX_BUDGET` | 5 分钟 | 浅度维护窗口的最大预算 |

### 29.4.6 激活原因

设备会因特定原因回到 `STATE_ACTIVE` 状态：

```java
// DeviceIdleController.java, lines 440-450
private static final int ACTIVE_REASON_UNKNOWN = 0;
private static final int ACTIVE_REASON_MOTION = 1;
private static final int ACTIVE_REASON_SCREEN = 2;
private static final int ACTIVE_REASON_CHARGING = 3;
private static final int ACTIVE_REASON_UNLOCKED = 4;
private static final int ACTIVE_REASON_FROM_BINDER_CALL = 5;
private static final int ACTIVE_REASON_FORCED = 6;
private static final int ACTIVE_REASON_ALARM = 7;
private static final int ACTIVE_REASON_EMERGENCY_CALL = 8;
private static final int ACTIVE_REASON_MODE_MANAGER = 9;
private static final int ACTIVE_REASON_ONBODY = 10;
```

### 29.4.7 省电白名单 / 允许列表（Power Save Whitelist / Allowlist）

`DeviceIdleController` 维护多个等级的允许列表：

```java
// System allowlist: apps exempt from power save (except idle modes)
private final ArrayMap<String, Integer> mPowerSaveWhitelistAppsExceptIdle;

// System allowlist: apps exempt from ALL power save restrictions
private final ArrayMap<String, Integer> mPowerSaveWhitelistApps;

// User-configured allowlist
private final ArrayMap<String, Integer> mPowerSaveWhitelistUserApps;

// Temporary allowlist (e.g., high-priority FCM messages)
final SparseArray<Pair<MutableLong, String>> mTempWhitelistAppIdEndTimes;
```

允许列表被解析为应用 ID（app ID）数组，并共享给 `PowerManagerService`、`NetworkPolicyManager`、`AlarmManager` 和 `JobSchedulerService`：

```java
int[] mPowerSaveWhitelistAllAppIdArray = new int[0];
int[] mPowerSaveWhitelistExceptIdleAppIdArray = new int[0];
int[] mTempWhitelistAppIdArray = new int[0];
```

### 29.4.8 低耗电期间施加的限制

当深度低耗电激活（`STATE_IDLE`）时：

| 限制 | 效果 |
|------|------|
| 网络 | 非白名单应用被阻止 |
| 唤醒锁 | 非白名单应用被禁用 |
| 闹钟 | 推迟到维护窗口（白名单应用的精确闹钟除外） |
| 任务 | 推迟到维护窗口 |
| 同步适配器 | 推迟到维护窗口 |
| GPS | 阻止 |
| Wi-Fi 扫描 | 阻止 |

浅度低耗电施加这些限制的子集，主要影响网络和同步。

### 29.4.9 低耗电与 PowerManagerService 的集成

`DeviceIdleController` 通过内部的 `PowerManagerInternal` 接口将低耗电状态传递给 `PowerManagerService`。`PowerManagerService` 同时跟踪深度和浅度空闲模式：

```java
// PowerManagerService.java, lines 662-667
// True if we are currently in device idle mode.
@GuardedBy("mLock")
private boolean mDeviceIdleMode;

// True if we are currently in light device idle mode.
@GuardedBy("mLock")
private boolean mLightDeviceIdleMode;
```

当低耗电激活时，`PowerManagerService` 调用 `nativeSetPowerMode(Mode.DEVICE_IDLE, true)` 来通知电源 HAL（硬件抽象层），从而可以降低时钟频率并采取其他省电措施。

### 29.4.10 约束系统（Constraint System）

`DeviceIdleController` 支持一个约束系统，允许系统的其他部分阻止低耗电状态转换。这用于电视实现和其他形态设备：

```java
// DeviceIdleController.java
private final ArrayMap<IDeviceIdleConstraint, DeviceIdleConstraintTracker>
        mConstraints = new ArrayMap<>();
private ConstraintController mConstraintController;
private int mNumBlockingConstraints = 0;
```

当约束处于激活状态（`mNumBlockingConstraints > 0`）且 `mForceIdle` 为 false 时，`stepIdleStateLocked()` 直接返回而不推进状态机。

电视约束控制器（`TvConstraintController`）在电视输入会话期间保持设备唤醒：

```
frameworks/base/apex/jobscheduler/service/java/com/android/server/deviceidle/
    TvConstraintController.java
    ConstraintController.java
    DeviceIdleConstraintTracker.java
    IDeviceIdleConstraint.java
```

### 29.4.11 快速低耗电（Quick Doze）

快速低耗电是一条直接进入深度低耗电的快速路径，跳过动作检测和定位阶段。当省电模式（battery saver）激活时使用：

```java
// DeviceIdleController.java
@GuardedBy("this")
private boolean mQuickDozeActivated;
```

当快速低耗电激活时：

1. 设备从运行态直接进入 `STATE_QUICK_DOZE_DELAY`
2. 短暂延迟后，直接转换到 `STATE_IDLE`
3. 跳过动作和位置监测

这可以在用户明确启用省电模式时立即提供低耗电收益。

### 29.4.12 与网络策略（Network Policy）的交互

当低耗电激活时，`DeviceIdleController` 通知 `NetworkPolicyManager` 施加网络限制：

```java
// DeviceIdleController: MSG_REPORT_IDLE_ON handler
mNetworkPolicyManager.setDeviceIdleMode(true);
```

这会触发网络防火墙阻止非白名单应用的后台网络访问。在维护窗口期间，防火墙会暂时放宽。

### 29.4.13 与 AlarmManager 和 JobScheduler 的交互

`AlarmManager` 和 `JobScheduler` 都会监听低耗电状态变化：

```mermaid
flowchart TD
    DIC["DeviceIdleController\nenterStateIdleLocked()"] --> AM["AlarmManagerInternal\nsetDeviceIdleMode(true)"]
    DIC --> JS["JobSchedulerService\nDeviceIdleJobsController"]
    DIC --> NP["NetworkPolicyManager\nblock background network"]

    AM --> AQ["Pending alarms deferred\n(except whitelisted)"]
    JS --> JQ["Pending jobs deferred\n(except expedited for whitelisted)"]
    NP --> NQ["Background network blocked\n(except whitelisted)"]

    DIC --> MW["Maintenance window opens"]
    MW --> AM2["Deferred alarms fire"]
    MW --> JS2["Deferred jobs execute"]
    MW --> NP2["Network briefly unblocked"]
```

### 29.4.14 动作检测

深度低耗电使用动作传感器来判断设备是否静止：

```java
// DeviceIdleController.java
private SensorManager mSensorManager;
private final boolean mUseMotionSensor;
private Sensor mMotionSensor;
private AnyMotionDetector mAnyMotionDetector;
```

`AnyMotionDetector` 使用加速度计检测任何移动。如果检测到动作，设备返回 `STATE_ACTIVE`。在 `STATE_IDLE_PENDING` 状态下使用显著动作传感器以实现更低的功耗检测模式。
## 29.5 应用待机分组（App Standby Buckets）

### 29.5.1 概述

应用待机分组（App Standby Buckets，在 Android 9 中引入）根据使用模式将每个应用分配到多个优先级分组之一。分组决定了系统限制应用后台工作的严格程度。

源文件：
`frameworks/base/apex/jobscheduler/service/java/com/android/server/usage/AppStandbyController.java`

### 29.5.2 分组级别

```java
// UsageStatsManager.java (imported by AppStandbyController.java)
STANDBY_BUCKET_EXEMPTED   // System apps, carrier apps
STANDBY_BUCKET_ACTIVE     // Currently or very recently used
STANDBY_BUCKET_WORKING_SET // Used regularly but not currently active
STANDBY_BUCKET_FREQUENT   // Used often but not daily
STANDBY_BUCKET_RARE       // Rarely used
STANDBY_BUCKET_RESTRICTED // Very rarely used, manually restricted
STANDBY_BUCKET_NEVER      // Never used
```

```mermaid
flowchart TD
    E["EXEMPTED\n(System apps)"] --- A
    A["ACTIVE\n(Currently used)"] --> WS["WORKING_SET\n(Regular use)"]
    WS --> F["FREQUENT\n(Periodic use)"]
    F --> R["RARE\n(Infrequent use)"]
    R --> RES["RESTRICTED\n(Very rare / manual)"]

    style E fill:#4CAF50,color:#fff
    style A fill:#8BC34A,color:#000
    style WS fill:#CDDC39,color:#000
    style F fill:#FFC107,color:#000
    style R fill:#FF9800,color:#000
    style RES fill:#F44336,color:#fff
```

### 29.5.3 对系统资源的影响

| 分组               | 作业（Jobs）            | 闹钟（Alarms）         | 网络（Network）        | 高优先级 FCM（FCM high-priority） |
|--------------------|-------------------------|------------------------|------------------------|-----------------------------------|
| ACTIVE             | 无限制                  | 无限制                 | 无限制                 | 是                                |
| WORKING_SET        | 最多延迟 2 小时          | 最多延迟 6 分钟         | 无限制                 | 是                                |
| FREQUENT           | 最多延迟 8 小时          | 最多延迟 30 分钟        | 无限制                 | 是                                |
| RARE               | 最多延迟 24 小时         | 最多延迟 2 小时         | 无限制                 | 是                                |
| RESTRICTED         | 每天最多 1 次            | 每天最多 1 次           | 受限                   | 是                                |

### 29.5.4 分组分配原因

`AppStandbyController` 使用多种信号来确定分组归属：

```java
// AppStandbyController.java imports
REASON_MAIN_DEFAULT        // Initial bucket
REASON_MAIN_TIMEOUT        // Timeout-based demotion
REASON_MAIN_USAGE          // Usage-based promotion
REASON_MAIN_PREDICTED      // ML-based prediction
REASON_MAIN_FORCED_BY_USER // User forced restriction
REASON_MAIN_FORCED_BY_SYSTEM // System forced restriction
```

子原因提供了更细的粒度：

```java
REASON_SUB_USAGE_MOVE_TO_FOREGROUND    // App moved to foreground
REASON_SUB_USAGE_MOVE_TO_BACKGROUND    // App moved to background
REASON_SUB_USAGE_SYSTEM_INTERACTION    // System used the app
REASON_SUB_USAGE_USER_INTERACTION      // User interacted with app
REASON_SUB_USAGE_NOTIFICATION_SEEN     // User saw notification
REASON_SUB_USAGE_SLICE_PINNED          // Slice pinned
REASON_SUB_USAGE_SYNC_ADAPTER          // Sync adapter ran
REASON_SUB_USAGE_FOREGROUND_SERVICE_START // FGS started
REASON_SUB_USAGE_ACTIVE_TIMEOUT        // Active timeout reached
REASON_SUB_DEFAULT_APP_UPDATE          // App updated
REASON_SUB_DEFAULT_APP_RESTORED        // App restored
REASON_SUB_PREDICTED_RESTORED          // Prediction restored
REASON_SUB_FORCED_SYSTEM_FLAG_BUGGY    // System flagged as buggy
REASON_SUB_FORCED_USER_FLAG_INTERACTION // User flag interaction
```

### 29.5.5 分组的提升与降低

当以下情况发生时，应用会被**提升**（移动到更高优先级的分组）：

- 用户打开了该应用（→ ACTIVE）
- 用户查看了来自该应用的通知（→ WORKING_SET）
- 该应用有前台服务（→ ACTIVE）
- 同步适配器运行（→ WORKING_SET）
- 机器学习预测器建议更高的分组

当以下情况发生时，应用会被**降低**（移动到更低优先级的分组）：

- 使用计时器到期且无交互
- 机器学习预测器建议更低的分组
- 系统检测到滥用行为（→ RESTRICTED）

### 29.5.6 豁免的应用

某些应用不受待机分组限制：

- 活跃的设备管理应用（Device admin apps）
- 运营商特权应用（Carrier-privileged apps）
- 默认拨号器、短信处理程序和启动器
- 当前正在播放音频或拥有前台服务的应用
- 处于设备空闲白名单（device idle allowlist）中的应用
- 持久系统应用（Persistent system apps）

### 29.5.7 与 UsageStatsService 的集成

`AppStandbyController` 利用 `UsageStatsService` 来跟踪应用使用事件：

```mermaid
sequenceDiagram
    participant UE as UsageEvents
    participant USS as UsageStatsService
    participant ASC as AppStandbyController
    participant JS as JobScheduler
    participant AM as AlarmManager

    UE->>USS: reportEvent(MOVE_TO_FOREGROUND)
    USS->>ASC: reportEvent()
    ASC->>ASC: Evaluate bucket change
    ASC->>ASC: Move to ACTIVE bucket
    ASC->>JS: Notify bucket change
    ASC->>AM: Notify bucket change
    Note over JS,AM: Adjust scheduling<br/>based on new bucket
```

### 29.5.8 AppIdleHistory

`AppStandbyController` 使用 `AppIdleHistory` 将分组分配和使用历史持久化到磁盘。历史记录在重启后依然存在，并按用户存储在以下路径：

```
/data/system/users/<userId>/app_idle_stats.xml
```

### 29.5.9 受限分组（Restricted Bucket）

RESTRICTED 分组（在 Android 12 中引入）是最严格的待机级别。处于该分组的应用仅限于：

- 每天最多 1 个作业
- 每天最多 1 个闹钟
- 无加急作业（Expedited jobs）
- 无法从后台启动前台服务

应用可通过以下方式进入 RESTRICTED 状态：

- 系统检测到过度资源使用
- 用户在设置中手动限制该应用
- 长时间无任何用户交互

### 29.5.10 基于机器学习的预测

在搭载预测服务（通常来自应用智能模块）的设备上，可以基于机器学习对将来应用使用情况的预测来进行分组分配：

```java
// AppStandbyController.java imports
REASON_MAIN_PREDICTED  // ML-based prediction
REASON_SUB_PREDICTED_RESTORED  // Prediction restored after reboot
```

预测服务会提供分组建议，如果预测的分组与当前不同，`AppStandbyController` 会应用该建议。预测不能将应用提升至 ACTIVE 以上，也不能降低至基于超时的分组以下。

### 29.5.11 分组变更通知

当应用的分组变更时，`AppStandbyController` 会通知所有已注册的监听器。主要的消费者包括：

1. **JobScheduler**：根据新分组调整作业调度延迟
2. **AlarmManager**：调整闹钟投递窗口
3. **NetworkPolicyManager**：可能限制受限应用的网络访问
4. **SyncManager**：调整同步适配器调度

```mermaid
sequenceDiagram
    participant ASC as AppStandbyController
    participant L as StandbyBucketListeners
    participant JS as JobScheduler
    participant AM as AlarmManager
    participant SM as SyncManager

    ASC->>ASC: setAppStandbyBucket()
    ASC->>L: onAppIdleStateChanged(pkg, bucket)
    L->>JS: onAppIdleStateChanged()
    L->>AM: onAppIdleStateChanged()
    L->>SM: onAppIdleStateChanged()
    Note over JS: Recalculate job delays
    Note over AM: Recalculate alarm windows
    Note over SM: Recalculate sync schedule
```

### 29.5.12 基于超时的降级

当应用在可配置的时间段内未被使用，它会被降级到下一个更低的分组。典型的超时时间表：

| 来源分组   | 超时时间 | 降低至     |
|------------|----------|------------|
| ACTIVE     | 12 小时  | WORKING_SET |
| WORKING_SET | 2 天    | FREQUENT   |
| FREQUENT   | 8 天     | RARE       |
| RARE       | 30 天    | RESTRICTED |

这些超时时间可通过 `DeviceConfig` 配置，并可能因设备而异。

### 29.5.13 跨配置文件支持

`AppStandbyController` 处理跨配置文件场景。在工作和个人配置文件之间共享的应用会为每个配置文件维护独立的分组状态：

```java
// AppStandbyController.java
CrossProfileAppsInternal crossProfileAppsInternal = ...;
```

### 29.5.14 低功耗待机（Low Power Standby）

除了应用待机分组，Android 还有 `LowPowerStandbyController`，它提供了额外一层的待机限制：

```java
// PowerManagerService.java, line 1253
mLowPowerStandbyController = mInjector.createLowPowerStandbyController(
        mContext, Looper.getMainLooper());
```

低功耗待机通过以下方式管理：
```
frameworks/base/services/core/java/com/android/server/power/
    LowPowerStandbyController.java
    LowPowerStandbyControllerInternal.java
```

该控制器维护自己的白名单，其中包含在待机期间可以持有唤醒锁的 UID：

```java
// PowerManagerService.java
int[] mLowPowerStandbyAllowlist = new int[0];
private boolean mLowPowerStandbyActive;
```

---
## 29.6 电池统计（Battery Stats）

### 29.6.1 概述

`BatteryStatsService` 和 `BatteryStatsImpl` 构成了 Android 全面的电量统计系统。它们跟踪每一项耗电活动，并将其归因到负责的 UID（应用程序）。

源文件：

- `frameworks/base/services/core/java/com/android/server/power/stats/BatteryStatsImpl.java`
- `frameworks/base/services/core/java/com/android/server/am/BatteryStatsService.java`

### 29.6.2 跟踪内容

`BatteryStatsImpl` 跟踪数百个指标，按类别分组：

| 类别 | 指标 |
|------|------|
| **CPU** | 每个 UID 的 CPU 时间（用户态 + 内核态）、每个频率簇的时间 |
| **唤醒锁** | 每个 UID 的唤醒锁持有时间、次数 |
| **网络** | 每个 UID 的发送/接收字节数（Wi-Fi、移动网络）、数据包计数 |
| **屏幕** | 屏幕开启时间、亮度级别 |
| **射频（Radio）** | 信号强度、射频活动时间 |
| **传感器** | 每个 UID 的每种传感器使用时间 |
| **GPS** | 每个 UID 的 GPS 使用时间 |
| **音频/视频** | 每个 UID 的音频/视频播放时间 |
| **相机** | 每个 UID 的相机使用时间 |
| **蓝牙** | 每个 UID 的蓝牙扫描/连接时间 |
| **前台** | 每个 UID 的前台活动时间 |
| **作业（Jobs）** | 每个 UID 的作业执行时间 |

### 29.6.3 功耗模型

Android 使用电源配置文件（`power_profile.xml`）定义每个硬件组件在各个工作电平下的毫安电流消耗。电池统计系统将使用时间乘以电流消耗来估算能量消耗。

典型电源配置文件的示例条目：

```xml
<!-- power_profile.xml (device-specific) -->
<item name="screen.on">100</item>         <!-- mA when screen on at min brightness -->
<item name="screen.full">250</item>       <!-- mA at max brightness -->
<item name="wifi.on">2</item>             <!-- mA when Wi-Fi is on -->
<item name="wifi.active">120</item>       <!-- mA during Wi-Fi transfer -->
<item name="gps.on">50</item>             <!-- mA when GPS active -->
<item name="bluetooth.active">10</item>   <!-- mA during BT transfer -->
<item name="cpu.active">100</item>        <!-- mA when CPU active (base) -->
<array name="cpu.clusters.cores">
    <value>4</value>                      <!-- Little cores -->
    <value>4</value>                      <!-- Big cores -->
</array>
<array name="cpu.core_speeds.cluster0">
    <value>300000</value>
    <value>576000</value>
    <value>1017600</value>
</array>
<array name="cpu.core_power.cluster0">
    <value>10</value>
    <value>20</value>
    <value>50</value>
</array>
```

### 29.6.4 功耗统计收集器

`stats` 子目录包含专门的收集器：

```
frameworks/base/services/core/java/com/android/server/power/stats/
    BatteryStatsImpl.java
    BatteryExternalStatsWorker.java
    CpuPowerStatsCollector.java
    ScreenPowerStatsCollector.java
    WifiPowerStatsCollector.java
    BluetoothPowerStatsCollector.java
    MobileRadioPowerStatsCollector.java
    CameraPowerStatsCollector.java
    GnssPowerStatsCollector.java
    WakelockPowerStatsCollector.java
    EnergyConsumerPowerStatsCollector.java
    CustomEnergyConsumerPowerStatsCollector.java
    PowerStatsCollector.java
    PowerStatsStore.java
    PowerStatsScheduler.java
    PowerStatsSpan.java
    PowerStatsUidResolver.java
    PowerAttributor.java
    UsageBasedPowerEstimator.java
    KernelWakelockReader.java
```

每个收集器负责从特定子系统收集数据，并以可归因到 UID 的形式呈现。

### 29.6.5 电池统计数据流

```mermaid
flowchart TD
    subgraph "Data Sources"
        K[Kernel: /proc/uid_cputime]
        W[Kernel: wakelock stats]
        N[NetworkStats]
        S[SensorManager]
        BLE[BluetoothAdapter]
        GPS[LocationManager]
        HAL[EnergyConsumer HAL]
    end

    subgraph "Collectors"
        CC[CpuPowerStatsCollector]
        WC[WakelockPowerStatsCollector]
        NC[WifiPowerStatsCollector]
        MC[MobileRadioPowerStatsCollector]
        BC[BluetoothPowerStatsCollector]
        GC[GnssPowerStatsCollector]
        EC[EnergyConsumerPowerStatsCollector]
    end

    subgraph "Core"
        BSI[BatteryStatsImpl]
        PA[PowerAttributor]
        BSS[BatteryStatsService]
    end

    subgraph "Output"
        DUMP[dumpsys batterystats]
        HIST[Battery Historian]
        UI[Settings Battery UI]
        STATS[statsd / FrameworkStatsLog]
    end

    K --> CC --> BSI
    W --> WC --> BSI
    N --> NC --> BSI
    N --> MC --> BSI
    BLE --> BC --> BSI
    GPS --> GC --> BSI
    HAL --> EC --> BSI

    BSI --> PA
    BSI --> BSS
    BSS --> DUMP
    BSS --> HIST
    PA --> UI
    BSI --> STATS
```

### 29.6.6 能量消费者（Energy Consumers）

现代设备通过 `IEnergyConsumer` HAL 接口提供硬件级别的能量消耗数据。这提供了来自电量计硬件的真实毫焦耳测量值，而非基于电源配置文件的估算。

`EnergyConsumerPowerStatsCollector` 读取这些测量值，并使用活动数据（CPU 时间、传感器使用情况等）作为分配依据，将其归因到各个 UID。

### 29.6.7 Battery Historian

`BatteryStatsService` 生成一种"登记（checkin）"格式的输出，开源工具 Battery Historian 可以解析并可视化该输出。命令如下：

```bash
adb shell dumpsys batterystats --checkin > batterystats.txt
```

这会生成每个功耗事件的详细时间轴：唤醒锁获取、屏幕状态变化、网络传输、传感器激活等。

### 29.6.8 内核唤醒锁读取

`KernelWakelockReader` 从以下位置读取内核级唤醒锁统计信息：

- `/proc/wakelocks`（旧内核）
- `/d/wakeup_sources`（现代内核）

这些内核唤醒锁与 Android 框架唤醒锁不同，代表了防止休眠跟踪的最底层信息。

### 29.6.9 持久化统计

电池统计数据会定期持久化，并在重启后保留。数据存储在 `/data/system/batterystats.bin`（二进制格式）中，由 `BatteryStatsImpl` 管理。

`BatteryHistoryDirectory` 类管理磁盘存储格式，其中包含摘要数据和逐条历史记录。

### 29.6.10 电池使用统计提供器（Battery Usage Stats Provider）

`BatteryUsageStatsProvider` 计算每个应用的电池消耗估算值，为设置中的电池使用界面提供数据：

```
frameworks/base/services/core/java/com/android/server/power/stats/
    BatteryUsageStatsProvider.java
    BatteryUsageStatsSection.java
    AccumulatedBatteryUsageStatsSection.java
```

该提供器同时使用电源配置文件模型和硬件能量消费者数据（可用时）来计算使用统计信息。

### 29.6.11 功耗归因器（Power Attributor）

`PowerAttributor` 是一个较新的组件，它结合活动数据和能量测量值，将功耗归因到 UID：

```
frameworks/base/services/core/java/com/android/server/power/stats/
    PowerAttributor.java
```

它根据 UID 的活动量（例如 CPU 时间、屏幕时间、网络字节数）按比例分配实测能量。

### 29.6.12 唤醒统计

`wakeups` 子目录跟踪什么事件将设备从休眠中唤醒：

```
frameworks/base/services/core/java/com/android/server/power/stats/wakeups/
```

这有助于识别哪些子系统和 UID 最常阻止设备进入深度休眠。

### 29.6.13 电池统计转储格式

`dumpsys batterystats` 的输出分为多个部分：

```
  Estimated power use (mAh):
    Capacity: 4000, Computed drain: 450, actual drain: 480
    Screen: 120
    Uid 10045: 85.2 (cpu=46.0 wifi=20.0 wake=10.0 sensor=10.2)
    Uid 10089: 42.1 (cpu=30.0 mobile-radio=12.1)
    ...

  Per-app mobile data:
    Uid 10045: 15.2 MB sent, 142.5 MB received
    ...

  Wake lock stats:
    Uid 10045:
      Wake lock *job*/com.example.MyJobService: 15m 30s
      Wake lock *alarm*: 2m 15s
    ...
```

### 29.6.14 Statsd 集成

电池统计数据也会通过 `FrameworkStatsLog` 报告给 `statsd`，用于服务端分析。这使得 Google 能够跟踪整个设备群的聚合功耗模式。

关键原子（atoms）包括：

- `BatteryUsageStatsPerApp` —— 每个应用的能耗
- `WakelockStateChanged` —— 唤醒锁获取/释放事件
- `ScreenStateChanged` —— 屏幕开启/关闭转换
- `DeviceIdleModeStateChanged` —— 空闲模式（Doze）状态转换
- `BatterySaverModeStateChanged` —— 省电模式开启/关闭

---
## 29.7 热管理（Thermal Management）

### 29.7.1 概述（Overview）

Android 的热管理系统通过热 HAL（Thermal HAL）监控设备温度，在温度升高时触发降频节流（throttling）动作，并通知应用以便其减少负载。

框架服务 `ThermalManagerService` 位于 HAL 和应用之间：

```mermaid
flowchart TD
    subgraph "Hardware"
        SENS[Temperature Sensors\nCPU, GPU, Battery, Skin]
        COOL[Cooling Devices\nFan, CPU throttle, GPU throttle]
    end

    subgraph "HAL Layer"
        THAL["IThermal HAL\nhardware/interfaces/thermal/aidl/"]
    end

    subgraph "Framework"
        TMS["ThermalManagerService\nframeworks/base/.../thermal/"]
        APP[Applications]
        PM[PowerManager]
    end

    SENS --> THAL
    COOL --> THAL
    THAL --> TMS
    TMS --> APP
    TMS --> PM
```

### 29.7.2 热 HAL 接口（Thermal HAL Interface）

热 HAL（`IThermal.aidl`）提供了一个用于温度监控的全面接口：

```
hardware/interfaces/thermal/aidl/android/hardware/thermal/IThermal.aidl
```

关键方法（Key methods）：

```java
// IThermal.aidl
interface IThermal {
    // Query current temperatures
    Temperature[] getTemperatures();
    Temperature[] getTemperaturesWithType(in TemperatureType type);

    // Query static thresholds
    TemperatureThreshold[] getTemperatureThresholds();
    TemperatureThreshold[] getTemperatureThresholdsWithType(
            in TemperatureType type);

    // Query cooling devices
    CoolingDevice[] getCoolingDevices();
    CoolingDevice[] getCoolingDevicesWithType(in CoolingType type);

    // Register for thermal change callbacks
    void registerThermalChangedCallback(in IThermalChangedCallback callback);
    void unregisterThermalChangedCallback(in IThermalChangedCallback callback);

    // Register for cooling device change callbacks
    void registerCoolingDeviceChangedCallbackWithType(
            in ICoolingDeviceChangedCallback callback, in CoolingType type);

    // Forecast skin temperature
    float forecastSkinTemperature(in int forecastSeconds);
}
```

### 29.7.3 温度类型（Temperature Types）

HAL 报告多种组件类型的温度：

```java
// TemperatureType.aidl
enum TemperatureType {
    UNKNOWN = -1,
    CPU = 0,
    GPU = 1,
    BATTERY = 2,
    SKIN = 3,          // Most important for user-facing throttling
    USB_PORT = 4,
    POWER_AMPLIFIER = 5,
    BCL_VOLTAGE = 6,   // Battery Current Limit
    BCL_CURRENT = 7,
    BCL_PERCENTAGE = 8,
    NPU = 9,           // Neural Processing Unit
    TPU = 10,
    DISPLAY = 11,
    MODEM = 12,
    SOC = 13,
    WIFI = 14,
    CAMERA = 15,
    FLASHLIGHT = 16,
    SPEAKER = 17,
    AMBIENT = 18,
    POGO = 19,
}
```

`SKIN`（外壳）温度对用户体验最为关键。它代表用户能感受到的外部表面温度。热框架主要根据外壳温度做出降频节流决策。

### 29.7.4 降频节流严重程度等级（Throttling Severity Levels）

```java
// ThrottlingSeverity.aidl
enum ThrottlingSeverity {
    NONE = 0,       // Not under throttling
    LIGHT,          // Light throttling, UX not impacted
    MODERATE,       // Moderate throttling, UX not largely impacted
    SEVERE,         // Severe throttling, UX largely impacted
    CRITICAL,       // Platform has done everything to reduce power
    EMERGENCY,      // Key components shutting down
    SHUTDOWN,       // Need shutdown immediately
}
```

```mermaid
flowchart LR
    NONE["NONE\n(Normal)"] --> LIGHT["LIGHT\n(No UX impact)"]
    LIGHT --> MODERATE["MODERATE\n(Minor UX impact)"]
    MODERATE --> SEVERE["SEVERE\n(Major UX impact)"]
    SEVERE --> CRITICAL["CRITICAL\n(Max power reduction)"]
    CRITICAL --> EMERGENCY["EMERGENCY\n(Components shutting down)"]
    EMERGENCY --> SHUTDOWN["SHUTDOWN\n(Immediate shutdown)"]

    style NONE fill:#4CAF50,color:#fff
    style LIGHT fill:#8BC34A,color:#000
    style MODERATE fill:#FFC107,color:#000
    style SEVERE fill:#FF9800,color:#000
    style CRITICAL fill:#F44336,color:#fff
    style EMERGENCY fill:#B71C1C,color:#fff
    style SHUTDOWN fill:#000,color:#fff
```

### 29.7.5 温度数据结构（Temperature Data Structure）

每次温度读数包含：

```java
// Temperature.aidl
parcelable Temperature {
    TemperatureType type;          // Component type (CPU, GPU, SKIN, etc.)
    String name;                   // Unique name (e.g., "cpu0", "battery")
    float value;                   // Temperature in Celsius (or mV/mA/% for BCL)
    ThrottlingSeverity throttlingStatus;  // Current throttling level
}
```

### 29.7.6 冷却设备（Cooling Devices）

HAL 还会报告冷却设备的状态：

```java
// CoolingDevice.aidl
parcelable CoolingDevice {
    CoolingType type;      // CPU, GPU, BATTERY, FAN, etc.
    String name;           // Unique name
    long value;            // Current throttle state (0 = no throttling)
    long powerLimitMw;     // Power budget in milliwatts
    long powerMw;          // Actual average power
    long timeWindowMs;     // Averaging window for power measurement
}
```

冷却设备类型（Cooling device types）：

```java
// CoolingType.aidl
enum CoolingType {
    FAN, BATTERY, CPU, GPU, MODEM, NPU, COMPONENT,
    TPU, POWER_AMPLIFIER, DISPLAY, SPEAKER, WIFI,
    CAMERA, FLASHLIGHT, USB_PORT,
}
```

### 29.7.7 ThermalManagerService

框架服务将热事件分发给已注册的监听器：

```java
// ThermalManagerService.java, line 103
public class ThermalManagerService extends SystemService {
    // Registered observers of thermal events
    private final RemoteCallbackList<IThermalEventListener> mThermalEventListeners;

    // Registered observers of thermal status
    private final RemoteCallbackList<IThermalStatusListener> mThermalStatusListeners;

    // Registered observers of thermal headroom
    private final RemoteCallbackList<IThermalHeadroomListener> mThermalHeadroomListeners;
    // ...
}
```

应用可以通过以下方式监控热状态：

- `PowerManager.getThermalHeadroom(forecastSeconds)` —— 热余量（thermal margin）估算
- `PowerManager.addThermalStatusListener()` —— 降频节流变化时的回调
- `PowerManager.getCurrentThermalStatus()` —— 当前的降频节流严重程度

### 29.7.8 热余量 API（Thermal Headroom API）

`getThermalHeadroom(forecastSeconds)` API 允许应用在降频节流发生之前主动减少负载。返回值是一个非负浮点数，表示热容量被使用了多少，以 `SEVERE` 严重程度为锚点：

- **< 1.0**：在 `SEVERE` 降频节流点以下还有余量
- **= 1.0**：设备处于（或预计处于）`THERMAL_STATUS_SEVERE` 降频节流状态
- **> 1.0**：更严重的降频节流，但未隐含映射到 `SEVERE` 以外的具体状态

Android 17 的 `PowerManager` Javadoc 明确指出 1.0 对应 `THERMAL_STATUS_SEVERE` 而非通用未指定的阈值，并且负值在返回前会被限制为 0.0：

```java
// frameworks/base/core/java/android/os/PowerManager.java
public @FloatRange(from = 0f) float getThermalHeadroom(
        @IntRange(from = 0, to = 60) int forecastSeconds) {
    if (hasCustomDeviceThermalPolicy()) {
        return Float.NaN;
    }
    ...
}
```

`@IntRange(from = 0, to = 60)` 注解将支持的预测窗口限定在 0 到 60 秒。系统需要多个温度样本才能外推，因此在累积足够数据之前，无论 `forecastSeconds` 如何，它都会返回当前余量，并且调用频率超过大约每秒一次可能会返回 `NaN`。HAL 通过 `forecastSkinTemperature()` 支持预测：

```
// hardware/interfaces/thermal/aidl/android/hardware/thermal/IThermal.aidl
float forecastSkinTemperature(in int forecastSeconds);
```

### 29.7.9 热余量监听器（Thermal Headroom Listener）

为了实现更高效的监控，应用可以注册热余量监听器而不是轮询：

```java
// ThermalManagerService.java
public static final int HEADROOM_CALLBACK_MIN_INTERVAL_MILLIS = 5000;
public static final float HEADROOM_CALLBACK_MIN_DIFFERENCE = 0.03f;
```

回调最多每 5 秒触发一次，并且仅当余量变化至少 0.03（相当于约 0.9 摄氏度温差）时才会触发。

### 29.7.10 热关机（Thermal Shutdown）

在 `SHUTDOWN` 严重程度等级，`PowerManagerService` 会发起有序的设备关机。关机原因会被记录：

```java
// PowerManagerService.java, line 276
private static final String REASON_THERMAL_SHUTDOWN = "shutdown,thermal";
private static final String REASON_BATTERY_THERMAL_STATE = "shutdown,thermal,battery";
```

### 29.7.11 框架热动作（Framework Thermal Actions）

当热降频节流达到某些严重程度时，框架会自动采取以下动作：

| 严重程度 | 框架动作 |
|----------|---------|
| LIGHT | 记录事件，通知监听器 |
| MODERATE | 减少后台工作，记录警告 |
| SEVERE | 降低屏幕亮度，限制 CPU 密集型操作 |
| CRITICAL | 激进降频节流，杀死后台进程 |
| EMERGENCY | 强制停止非必要服务 |
| SHUTDOWN | 发起设备关机 |

这些动作由 `ThermalManagerService`、`PowerManagerService` 和 `ActivityManagerService` 协同执行。

### 29.7.12 热 HAL 版本（Thermal HAL Versions）

热 HAL 经历了多个版本的演进：

| 版本 | 接口 | 关键特性 |
|------|------|---------|
| 1.0 (HIDL) | `IThermal` | 基本温度查询 |
| 1.1 (HIDL) | `IThermalCallback` | 异步回调 |
| 2.0 (HIDL) | `IThermal` | 降频节流严重程度、冷却设备 |
| AIDL | `IThermal` | 外壳温度预测、冷却设备回调 |

当前的 AIDL 版本增加了关键特性，如用于主动热管理的 `forecastSkinTemperature()` 以及用于监控冷却设备状态变化的 `registerCoolingDeviceChangedCallbackWithType()`。

### 29.7.13 温度阈值结构（Temperature Threshold Structure）

HAL 为每个严重程度等级提供静态温度阈值：

```java
// TemperatureThreshold.aidl
parcelable TemperatureThreshold {
    TemperatureType type;
    String name;
    float[] hotThrottlingThresholds;  // One per ThrottlingSeverity level
    float[] coldThrottlingThresholds; // One per ThrottlingSeverity level
}
```

这些阈值通过 `PowerManager.getThermalHeadroomThresholds()` 报告给应用，使应用能够就减少负载做出主动决策。

### 29.7.14 热服务 Shell 命令（Thermal Service Shell Commands）

`ThermalManagerService` 支持用于测试的 shell 命令：

```bash
# Override thermal status for testing
adb shell cmd thermalservice override-status <level>

# Where <level> is: 0=NONE, 1=LIGHT, 2=MODERATE, 3=SEVERE,
#                    4=CRITICAL, 5=EMERGENCY, 6=SHUTDOWN

# Reset to real thermal status
adb shell cmd thermalservice reset
```

### 29.7.15 热缓解策略（Thermal Mitigation Policy）

实际的热缓解策略（决定在每种严重程度下哪些组件应被降频节流以及降频幅度）由供应商的热 HAL 实现，而非框架实现。框架提供监控和通知基础设施，而供应商控制硬件级别的响应。

典型的供应商热缓解策略可能包括：

- **LIGHT**：将后台 CPU 频率降低 20%
- **MODERATE**：将 GPU 频率上限设为 70%，降低大核最大频率
- **SEVERE**：完全禁用大核，将 GPU 降至 50%
- **CRITICAL**：所有核心运行在最低频率，GPU 运行在最低频率
- **EMERGENCY**：关闭调制解调器、摄像头，降低屏幕亮度
- **SHUTDOWN**：有序设备关机

---
## 29.8 电源 HAL（Power HAL）

### 29.8.1 概述

电源 HAL（`IPower`）是 Android 框架（framework）与供应商特定电源管理硬件之间的主要接口。它允许框架向底层硬件传达电源提示（power hints）、模式（modes）和性能需求（performance requirements）。

源文件：
`hardware/interfaces/power/aidl/android/hardware/power/IPower.aidl`

### 29.8.2 HAL 接口

```java
// IPower.aidl
@VintfStability
interface IPower {
    // Mode control
    oneway void setMode(in Mode type, in boolean enabled);
    boolean isModeSupported(in Mode type);

    // Boost control
    oneway void setBoost(in Boost type, in int durationMs);
    boolean isBoostSupported(in Boost type);

    // Hint sessions (ADPF)
    IPowerHintSession createHintSession(
            in int tgid, in int uid, in int[] threadIds,
            in long durationNanos);
    long getHintSessionPreferredRate();
    IPowerHintSession createHintSessionWithConfig(in int tgid, in int uid,
            in int[] threadIds, in long durationNanos,
            in SessionTag tag, out SessionConfig config);

    // FMQ channel for efficient updates
    ChannelConfig getSessionChannel(in int tgid, in int uid);
    oneway void closeSessionChannel(in int tgid, in int uid);

    // Support information
    SupportInfo getSupportInfo();

    // Headroom APIs
    CpuHeadroomResult getCpuHeadroom(in CpuHeadroomParams params);
    GpuHeadroomResult getGpuHeadroom(in GpuHeadroomParams params);

    // Composition data for surface-attached sessions
    oneway void sendCompositionData(in CompositionData[] data);
    oneway void sendCompositionUpdate(in CompositionUpdate update);
}
```

### 29.8.3 电源模式（Power Modes）

电源模式向 HAL 传达长期状态变化：

```java
// Mode.aidl
enum Mode {
    DOUBLE_TAP_TO_WAKE,      // Enable double-tap gesture
    LOW_POWER,               // Battery saver active
    SUSTAINED_PERFORMANCE,   // Consistent perf for extended period
    FIXED_PERFORMANCE,       // Fixed clocks for benchmarking
    VR,                      // Virtual Reality mode
    LAUNCH,                  // App being launched
    EXPENSIVE_RENDERING,     // Heavy rendering upcoming
    INTERACTIVE,             // Screen on/off state
    DEVICE_IDLE,             // Doze mode active
    DISPLAY_INACTIVE,        // Display off or low-power
    AUDIO_STREAMING_LOW_LATENCY,  // Low-latency audio active
    CAMERA_STREAMING_SECURE, // Secure camera stream
    CAMERA_STREAMING_LOW,    // Low-res camera stream
    CAMERA_STREAMING_MID,    // Mid-res camera stream
    CAMERA_STREAMING_HIGH,   // High-res camera stream
    GAME,                    // User playing a game
    GAME_LOADING,            // Game loading screen
    DISPLAY_CHANGE,          // Rotation or fold/unfold
    AUTOMOTIVE_PROJECTION,   // Android Auto projection
}
```

关键模式行为：

| 模式（Mode） | 典型 HAL 响应 |
|------|---------------------|
| `INTERACTIVE` | 启用/禁用交互式调速器（interactive governor），调整唤醒延迟（wake latency） |
| `LOW_POWER` | 降低最大 CPU 频率，禁用大核，降低 GPU 频率 |
| `SUSTAINED_PERFORMANCE` | 将频率限制在热可持续（thermally sustainable）水平 |
| `LAUNCH` | 提升 CPU/GPU 以实现快速应用启动 |
| `DEVICE_IDLE` | 最小化功耗，降低轮询率（polling rates） |
| `GAME` | 针对游戏优化（更高 GPU 优先级） |

### 29.8.4 电源升压（Power Boosts）

升压用于传达短期性能需求：

```java
// Boost.aidl
enum Boost {
    INTERACTION,             // Touch event -- brief CPU boost
    DISPLAY_UPDATE_IMMINENT, // New frame coming -- wake display path
    ML_ACC,                  // ML accelerator needed
    AUDIO_LAUNCH,            // Audio stream starting
    CAMERA_LAUNCH,           // Camera app launching
    CAMERA_SHOT,             // Photo capture in progress
}
```

`INTERACTION` 升压是最常发送的。每次触摸事件都会触发它，让供应商 HAL 有机会短暂提升 CPU 频率以实现响应式触摸处理。

### 29.8.5 框架到 HAL 流程

```mermaid
sequenceDiagram
    participant App as Application
    participant PM as PowerManager
    participant PMS as PowerManagerService
    participant JNI as JNI Layer
    participant HAL as IPower HAL
    participant HW as Hardware

    Note over App,HW: Mode change example: interactive -> non-interactive
    PMS->>PMS: updatePowerStateLocked()
    PMS->>JNI: nativeSetPowerMode(INTERACTIVE, false)
    JNI->>HAL: setMode(INTERACTIVE, false)
    HAL->>HW: Configure governors for sleep

    Note over App,HW: Boost example: touch event
    App->>PM: userActivity()
    PM->>PMS: userActivityInternal()
    PMS->>JNI: nativeSetPowerBoost(INTERACTION, 0)
    JNI->>HAL: setBoost(INTERACTION, 0)
    HAL->>HW: Temporarily raise CPU frequency
```

### 29.8.6 ADPF（Android 动态性能框架，Android Dynamic Performance Framework）

ADPF 在 Android 12 中引入，并在此后显著扩展，提供了一种性能提示会话（hint session）机制，允许应用（尤其是游戏和媒体应用）直接向电源 HAL 传达其性能需求。

#### 提示会话模型（Hint Session Model）

```java
// IPowerHintSession.aidl
interface IPowerHintSession {
    oneway void updateTargetWorkDuration(long targetDurationNanos);
    oneway void reportActualWorkDuration(in WorkDuration[] durations);
    oneway void pause();
    oneway void resume();
    oneway void close();
    oneway void sendHint(SessionHint hint);
    void setThreads(in int[] threadIds);
    oneway void setMode(SessionMode type, boolean enabled);
    SessionConfig getSessionConfig();
}
```

会话生命周期：

```mermaid
sequenceDiagram
    participant App as Game/Media App
    participant PM as PerformanceHintManager
    participant PMS as PowerManagerService
    participant HAL as IPower HAL
    participant SCHED as CPU Scheduler

    App->>PM: createHintSession(threadIds, targetDuration)
    PM->>PMS: Forward to HAL
    PMS->>HAL: createHintSession(tgid, uid, threadIds, duration)
    HAL-->>App: IPowerHintSession

    loop Every frame
        App->>App: Do work
        App->>PM: reportActualWorkDuration(duration)
        PM->>HAL: reportActualWorkDuration(durations[])
        HAL->>SCHED: Adjust frequency/placement
        Note over HAL,SCHED: If actual > target: boost<br/>If actual < target: reduce
    end

    App->>PM: close()
    PM->>HAL: close()
```

#### 会话提示（Session Hints）

`SessionHint` 值提供了超出工作持续时间（work duration）之外的额外上下文：

```java
// SessionHint.aidl
enum SessionHint {
    CPU_LOAD_UP = 0,        // Workload increasing
    CPU_LOAD_DOWN = 1,      // Workload decreasing
    CPU_LOAD_RESET = 2,     // Unknown new workload
    CPU_LOAD_RESUME = 3,    // Resuming after idle
    POWER_EFFICIENCY = 4,   // Prefer efficiency over perf
    GPU_LOAD_UP = 5,        // GPU workload increasing
    GPU_LOAD_DOWN = 6,      // GPU workload decreasing
    GPU_LOAD_RESET = 7,     // Unknown new GPU workload
    CPU_LOAD_SPIKE = 8,     // Abnormal CPU spike (ignore)
    GPU_LOAD_SPIKE = 9,     // Abnormal GPU spike (ignore)
}
```

#### FMQ 通道

对于高频更新，ADPF 支持快速消息队列（Fast Message Queue，FMQ）通道，以避免 Binder 调用的开销：

```java
// IPower.aidl
ChannelConfig getSessionChannel(in int tgid, in int uid);
```

该通道是每个进程（per-process）的，并在多个提示会话之间复用。

### 29.8.7 CPU 和 GPU 余量（Headroom）

电源 HAL 可以报告可用的 CPU 和 GPU 余量，允许应用自适应地调整其工作负载：

```java
// IPower.aidl
CpuHeadroomResult getCpuHeadroom(in CpuHeadroomParams params);
GpuHeadroomResult getGpuHeadroom(in GpuHeadroomParams params);
```

这些 API 通过提供性能域（而非热域）的余量估计，对热余量 API 进行了补充。

### 29.8.8 合成数据（Composition Data）

最新的电源 HAL 版本支持合成数据报告，其中 SurfaceFlinger 将帧时序信息发送给 HAL：

```java
// IPower.aidl
oneway void sendCompositionData(in CompositionData[] data);
oneway void sendCompositionUpdate(in CompositionUpdate update);
```

这允许 HAL 将功耗/性能决策与实际显示输出关联起来，从而实现更精确的电源管理。

### 29.8.9 会话标签（Session Tags）和模式（Modes）

ADPF 提示会话可以被标记以指示其用途：

```java
// SessionTag.aidl
enum SessionTag {
    OTHER,
    SURFACEFLINGER,
    HWUI,
    GAME,
    APP,
}
```

会话还可以设置模式来修改其行为：

```java
// SessionMode.aidl
enum SessionMode {
    POWER_EFFICIENCY,  // Prefer efficiency over performance
}
```

`POWER_EFFICIENCY` 模式告诉 HAL 为该会话的线程选择能效调度。这用于需要完成但对延迟不敏感的后台任务。

### 29.8.10 工作持续时间（WorkDuration）报告

`WorkDuration` 结构体向 HAL 提供详细的时序信息：

```java
// WorkDuration.aidl
parcelable WorkDuration {
    long timeStampNanos;       // When the work completed
    long durationNanos;        // Total work duration
    long workPeriodStartTimestampNanos;  // When the work period started
    long cpuDurationNanos;     // CPU time consumed
    long gpuDurationNanos;     // GPU time consumed
}
```

独立的 CPU 和 GPU 持续时间字段允许 HAL 独立调整 CPU 和 GPU 频率，以实现最佳的功耗/性能平衡。

### 29.8.11 支持信息（SupportInfo）

`getSupportInfo()` 方法提供关于 HAL 支持内容的详细信息：

```java
// IPower.aidl
SupportInfo getSupportInfo();
```

这允许框架根据 HAL 能力调整其行为，避免在较简单的实现上调用只会是空操作（no-op）的函数。

### 29.8.12 合成数据集成

最新的电源 HAL 版本与 SurfaceFlinger 集成，以接收每帧（per-frame）的合成时序数据：

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HAL as Power HAL

    SF->>HAL: sendCompositionData(frameData[])
    Note over HAL: Correlate with<br/>hint session data
    HAL->>HAL: Adjust frequencies<br/>for next frame

    SF->>HAL: sendCompositionUpdate(lifecycleEvent)
    Note over HAL: Track display/producer<br/>lifecycle changes
```

这使得 HAL 能够看到显示工作负载的完整图景，而不仅仅是单个会话的工作持续时间。

### 29.8.13 CPU 和 GPU 余量 API

余量 API 允许框架和应用查询可用的性能容量：

```java
// IPower.aidl
CpuHeadroomResult getCpuHeadroom(in CpuHeadroomParams params);
GpuHeadroomResult getGpuHeadroom(in GpuHeadroomParams params);
```

余量表示为以下值的数值：

- **1.0** 表示硬件处于满容量（无余量）
- **< 1.0** 表示还有空间处理更多工作
- **> 1.0** 表示硬件过载

应用可以使用这些值动态调整其质量设置：

- 渲染分辨率
- 特效复杂度
- 帧率目标

### 29.8.14 HAL 演进

电源 HAL 经历了显著的演进：

| 版本 | 关键特性 |
|---------|-------------|
| `1.0` (HIDL) | 基本的 `setInteractive()` 和 `powerHint()` |
| `1.1` (HIDL) | 新增 `getSubsystemLowPowerStats()` |
| `1.2` (HIDL) | 新增 `powerHintAsync_1_2()` |
| `1.3` (HIDL) | 新增 `setMode()` 和 `setBoost()` |
| AIDL v1 | 迁移至 AIDL，新增 `createHintSession()` |
| AIDL v2 | 新增 `SessionHint`、`SessionMode` |
| AIDL v3 | 新增 FMQ 通道、`createHintSessionWithConfig()` |
| AIDL v4 | 新增余量 API、合成数据 |

```
hardware/interfaces/power/
    1.0/     (HIDL)
    1.1/     (HIDL)
    1.2/     (HIDL)
    1.3/     (HIDL)
    aidl/    (Current)
```

---
## 29.9 CPU频率与调度

### 29.9.1 能效感知调度（EAS）

现代Android设备使用能效感知调度（Energy-Aware Scheduling, EAS），该调度机制属于主线Linux内核的一部分。EAS扩展了完全公平调度器（Completely Fair Scheduler, CFS），在任务放置决策中考虑能耗成本。

EAS需要一个能源模型来描述每个CPU集群的频率、性能与功耗之间的关系。该模型通常通过设备树提供：

```
// Example Device Tree energy model
cpu0 {
    capacity-dmips-mhz = <1024>;
    dynamic-power-coefficient = <100>;
};
```

### 29.9.2 schedutil调控器

`schedutil` CPU频率调控器与调度器紧密集成，是Android设备的默认调控器。与周期性采样利用率的传统调控器（如`ondemand`）不同，`schedutil`使用调度器自身的利用率追踪机制（PELT——每实体负载追踪）来做出频率决策。

```mermaid
flowchart TD
    subgraph "Scheduler"
        CFS["CFS (Completely Fair Scheduler)"]
        PELT["PELT\n(Per-Entity Load Tracking)"]
    end

    subgraph "cpufreq"
        SU["schedutil governor"]
        DRV["CPU freq driver\n(vendor-specific)"]
    end

    subgraph "Energy Model"
        EM["Per-cluster energy data\n(freq, power, capacity)"]
    end

    CFS --> PELT
    PELT --> SU
    EM --> SU
    SU --> DRV
    DRV --> |"Set frequency"| CPU[CPU Hardware]
```

流程如下：

1. **PELT**持续追踪每个任务和每个CPU的利用率
2. **schedutil**在调度事件（任务唤醒、迁移）时读取PELT数据
3. 调控器在考虑能源模型的情况下，选择能够满足利用率需求的最低频率
4. cpufreq驱动应用新的频率

### 29.9.3 容量感知调度

在异构（big.LITTLE / big.mid.LITTLE）处理器上，调度器在放置任务时必须考虑CPU容量：

- **小核**：低功耗、低性能。适合后台任务。
- **中核**：中等功耗和性能。适合典型工作负载。
- **大核**：高功耗、高性能。适合延迟敏感的工作。

调度器使用`capacity`指标（0-1024，其中1024表示最大频率下能力最强的核心）来将任务匹配到合适的核心。

任务放置启发式策略：

1. 如果任务的利用率适合小核，则放置在小核（节省能耗）
2. 如果任务需要更多容量，则迁移到大核
3. 考虑热压力：在热节流下降低有效容量
4. 考虑ADPF提示：如果Power HAL请求特定的线程放置，则优先遵循这些偏好

### 29.9.4 Uclamp（利用率钳制）

Uclamp允许系统为任务设置最小和最大利用率值，从而覆盖PELT追踪：

- `uclamp_min`：最小利用率下限。强制调度器将任务放置在具有足够容量的核心上，并使用足够高的频率。
- `uclamp_max`：最大利用率上限。限制分配给任务的性能。

Android广泛使用uclamp：

- Power HAL利用它实现升频和省电模式
- `PerformanceHintSession`根据目标与实际耗时设置uclamp值
- 省电模式可以在后台任务上设置`uclamp_max`以限制CPU使用率

```mermaid
flowchart LR
    A["ADPF Session:\nactual > target"] --> B["Increase uclamp_min\nfor session threads"]
    B --> C["schedutil selects\nhigher frequency"]
    C --> D["Task meets\ntarget duration"]

    E["Battery Saver:\nLOW_POWER mode"] --> F["Set uclamp_max\non background tasks"]
    F --> G["schedutil caps\nfrequency"]
    G --> H["Reduced power\nconsumption"]
```

### 29.9.5 CPU空闲状态

Linux内核使用`cpuidle`管理核心未使用时的CPU掉电状态：

| 状态 | 延迟 | 功耗 | 描述 |
|-------|---------|-------|-------------|
| WFI (C0) | ~1 us | 最低节省 | 等待中断 |
| Clock gating (C1) | ~10 us | 低节省 | 核心时钟停止 |
| Power collapse (C2) | ~100 us | 中节省 | 核心断电 |
| Cluster off (C3) | ~1 ms | 高节省 | 集群断电 |
| SoC深度睡眠 | ~10 ms | 最大节省 | 大多数子系统关闭 |

权衡点始终在于功耗节省与唤醒延迟。内核的`cpuidle`调控器（通常是`menu`或`teo`）预测空闲持续时间，并选择系统能够承受的最深状态。

### 29.9.6 SchedTune/CGroup集成

Android通过cgroups配置任务组以设置调度优先级：

```
/dev/cpuctl/
    foreground/       -- Interactive apps
    background/       -- Background apps
    top-app/          -- Currently visible app
    rt/               -- Real-time tasks
    system-background/ -- System background tasks
```

每个组可以有不同的uclamp设置、CPU亲和性偏好和调度优先级。`ActivityManagerService`根据进程生命周期状态在组之间移动进程。

### 29.9.7 进程优先级组

Android维护多个cgroup层级以实现进程电源管理。进程生命周期状态与cgroup之间的映射关系：

```mermaid
flowchart LR
    subgraph "Process States"
        TA["Top App\n(visible)"]
        FG["Foreground\n(services)"]
        BG["Background\n(cached)"]
        SBG["System Background"]
        RT["Real-Time\n(audio)"]
    end

    subgraph "CGroup Settings"
        TA --> TA_CG["cpuctl/top-app\nuclamp_min=varies\nuclamp_max=1024"]
        FG --> FG_CG["cpuctl/foreground\nuclamp_min=0\nuclamp_max=1024"]
        BG --> BG_CG["cpuctl/background\nuclamp_min=0\nuclamp_max=varies"]
        SBG --> SBG_CG["cpuctl/system-background\nuclamp_min=0\nuclamp_max=512"]
        RT --> RT_CG["cpuctl/rt\nSCHED_FIFO"]
    end
```

当省电模式激活时，后台组的`uclamp_max`会降低，从而限制后台任务可用的CPU频率上限。

### 29.9.8 PELT（每实体负载追踪）

PELT是调度器中用于追踪任务利用率的机制。它维护任务运行时间的指数加权移动平均值：

```
utilization(t) = utilization(t-1) * decay + running(t) * scale
```

衰减因子经过调整，使得信号中约50%来自最近32ms的历史。这提供了响应性（对负载变化的反应）与稳定性（在突发负载下不振荡）之间的平衡。

在`/proc/<pid>/sched`中可见的关键PELT指标：

```
se.avg.util_avg       -- Task utilization (0-1024)
se.avg.runnable_avg   -- Runnable but not running time
se.avg.load_avg       -- Load contribution
```

这些指标直接输入到schedutil的频率选择和EAS的任务放置决策中。

### 29.9.9 电源管理QoS

Linux内核的PM QoS（服务质量）框架允许组件指定延迟和吞吐量约束，即使在电源管理状态转换期间也必须满足这些约束：

```
/dev/cpu_dma_latency    -- Maximum acceptable DMA latency
/sys/devices/system/cpu/cpu*/power/pm_qos_resume_latency_us
```

例如，Android的音频系统使用PM QoS来确保音频播放即使在系统其他部分处于省电模式时也能满足其实时截止时间。

### 29.9.10 GPU电源管理

GPU有其自身的电源管理，通常通过GPU驱动内部的频率调控器（类似于CPU的cpufreq）进行控制。Power HAL可以通过以下方式影响GPU频率：

- `setMode(GAME, true)`——针对游戏优化GPU
- `setMode(EXPENSIVE_RENDERING, true)`——预期存在高GPU负载
- 带有GPU相关提示（`GPU_LOAD_UP`、`GPU_LOAD_DOWN`）的ADPF提示会话

### 29.9.11 内存子系统功耗

内存子系统（DRAM）消耗大量功率。现代SoC支持多种内存频率等级：

| 状态 | 频率 | 带宽 | 功耗 |
|-------|-----------|-----------|-------|
| 高频活跃 | 3200 MHz | 全速 | 高 |
| 低频活跃 | 1600 MHz | 半速 | 中 |
| 自刷新 | 无 | 无 | 低 |
| 深度自刷新 | 无 | 无 | 极低 |

内存频率通常由SoC的电源控制器根据CPU和GPU负载协同管理。

### 29.9.12 热压力与CPU容量

当CPU集群被热节流时，内核会降低其有效容量。调度器感知到容量降低后，会避免将繁重工作负载放置在受节流的核心上：

```
Effective capacity = base capacity * (1 - thermal_pressure)
```

这一反馈循环防止调度器持续过载已发热的核心，从而避免进一步节流和性能恶化。

### 29.9.13 CGroup v2与冻结器

Android使用cgroup v2进行进程管理，其中包括冻洁控制器，可以冻结整个进程组：

```
/sys/fs/cgroup/uid_<uid>/cgroup.freeze
```

当进程被冻结时：

1. 所有线程在内核层面停止运行
2. 来自冻结进程的唤醒锁可自动禁用
3. 进程消耗零CPU时间
4. 内存页保持驻留但可被回收

这比旧的“缓存进程”方法更高效，因为冻结的进程即使有未决的定时器或唤醒锁也无法运行。

`PowerManagerService`通过冻结状态回调与这一机制集成：

```java
// PowerManagerService.java
private static final int MSG_PROCESS_FROZEN_STATE_CHANGED = 7;
```

---
## 29.10 挂起与恢复

### 29.10.1 Linux 挂起机制

Android 的挂起机制建立在 Linux 内核的挂起框架之上。
当没有持有任何挂起阻止器（suspend blocker）时，Android 会进入系统挂起路径。

内核支持两种与 Android 相关的挂起状态：

| 状态 | sysfs 值 | 描述 |
|-------|------------|-------------|
| 冻结（Freeze） | `freeze` | 所有用户进程冻结，CPU 保持开启 |
| 内存（S2RAM） | `mem` | CPU 状态保存到 RAM，大部分电源轨关闭 |

现代 SoC 通常使用深度空闲挂起（suspend-to-idle，s2idle），该模式与冻结类似，但还会启用平台特定的低功耗状态。

### 29.10.2 挂起阻止器

挂起阻止器是阻止系统进入挂起状态的最底层机制。它们直接映射到内核的 wakelock 文件。

```java
// SuspendBlocker.java
interface SuspendBlocker {
    void acquire();
    void acquire(String id);
    void release();
    void release(String id);
}
```

`PowerManagerService` 使用三个挂起阻止器：

```java
// PowerManagerService.java, lines 1305-1310
mBootingSuspendBlocker =
        mInjector.createSuspendBlocker(this, "PowerManagerService.Booting");
mWakeLockSuspendBlocker =
        mInjector.createSuspendBlocker(this, "PowerManagerService.WakeLocks");
mDisplaySuspendBlocker =
        mInjector.createSuspendBlocker(this, "PowerManagerService.Display");
```

| 阻止器 | 持有时机 |
|---------|-----------|
| `Booting` | 从启动到 `PHASE_BOOT_COMPLETED` 阶段 |
| `WakeLocks` | 任意 CPU 级别的唤醒锁（wake lock）处于活动状态 |
| `Display` | 屏幕开启、正在切换，或近期有用户活动 |

### 29.10.3 原生挂起阻止器实现

`SuspendBlockerImpl` 内部类将 Java 挂起阻止器操作转换为原生调用：

```java
// PowerManagerService.NativeWrapper
public void nativeAcquireSuspendBlocker(String name) {
    PowerManagerService.nativeAcquireSuspendBlocker(name);
}

public void nativeReleaseSuspendBlocker(String name) {
    PowerManagerService.nativeReleaseSuspendBlocker(name);
}
```

这些 JNI 方法会写入内核的 `/sys/power/wake_lock` 和 `/sys/power/wake_unlock` 文件，或在现代内核中使用 `wakeup_count` 机制。

### 29.10.4 挂起决策

挂起决策在 `updateSuspendBlockerLocked()`（电源状态更新的第 7 阶段）中做出。其逻辑为：

```
Need WakeLock suspend blocker if:
    - Any PARTIAL_WAKE_LOCK is active AND not disabled
    - OR mForceDisableWakelocks is false and any CPU wake lock is held

Need Display suspend blocker if:
    - Any display group is powered on
    - OR display state is transitioning
    - OR there are pending brightness changes
```

如果两个挂起阻止器都不需要，则释放两者，内核可自由进入挂起状态。

### 29.10.5 自动挂起

当 `config_useAutoSuspend` 为 true（大多数设备默认开启）时，系统使用 Linux 的自动挂起机制。在此模式下：

1. 框架释放所有挂起阻止器
2. 内核自动挂起写入 `/sys/power/state`
3. 设备进入可用的最深睡眠状态
4. 唤醒源（闹钟、调制解调器等）触发唤醒
5. 内核恢复运行
6. 框架重新获取所需的挂起阻止器

```java
// PowerManagerService.java, line 1264
mUseAutoSuspend = mContext.getResources().getBoolean(
        com.android.internal.R.bool.config_useAutoSuspend);
```

### 29.10.6 强制挂起

`PowerManagerService` 支持一种绕过常规唤醒锁检查的强制挂起机制：

```java
// PowerManagerService.NativeWrapper
public boolean nativeForceSuspend() {
    return PowerManagerService.nativeForceSuspend();
}
```

该方法在极少数情况下使用，例如来自设备管理策略的强制休眠或特定硬件需求。

### 29.10.7 唤醒源

Linux 内核唤醒源由能够将设备从挂起状态唤醒的驱动程序注册。Android 中常见的唤醒源：

| 源 | 描述 |
|--------|-------------|
| `alarm` | RTC 闹钟定时器 |
| `modem` | 来电或短信 |
| `wifi` | Wi-Fi 局域网络唤醒 |
| `power_key` | 电源按键按下 |
| `usb` | USB 线缆插入 |
| `sensor` | 显著动作或倾斜传感器 |
| `bt_host_wake` | 蓝牙唤醒事件 |
| `proximity` | 接近传感器事件 |

每个唤醒源维护的统计信息可在以下位置查看：
```bash
adb shell cat /d/wakeup_sources
```

### 29.10.8 挂起与恢复时间线

```mermaid
sequenceDiagram
    participant APP as Applications
    participant PMS as PowerManagerService
    participant KER as Kernel

    Note over APP,KER: Going to sleep
    APP->>PMS: All wake locks released
    PMS->>PMS: updateSuspendBlockerLocked()
    PMS->>KER: nativeReleaseSuspendBlocker("WakeLocks")
    PMS->>KER: nativeReleaseSuspendBlocker("Display")
    PMS->>KER: nativeSetAutoSuspend(true)
    Note over KER: Freeze userspace processes
    Note over KER: Suspend devices (late_suspend)
    Note over KER: Enter low-power state

    Note over APP,KER: Wakeup event (e.g., alarm)
    KER->>KER: Wakeup source triggers IRQ
    Note over KER: Resume devices (early_resume)
    Note over KER: Thaw userspace processes
    KER->>PMS: Wakeup complete
    PMS->>PMS: nativeAcquireSuspendBlocker()
    PMS->>PMS: updatePowerStateLocked()
    PMS->>APP: Screen on / alarm delivery
```

### 29.10.9 早期挂起（旧版）

早期挂起是 Android Marshmallow 之前的机制，在系统完全挂起之前，屏幕和其他面向用户的子系统会先关闭电源。该机制已被标准的 Linux 运行时电源管理（Runtime PM）框架和 `DisplayManagerService` 中的显示电源控制器所取代。

现代的等效机制是显示电源状态机，它可以在 CPU 保持活动（用于后台工作）时关闭屏幕，也可以与系统挂起同时进行。

### 29.10.10 唤醒计数机制

现代内核使用唤醒计数（wakeup_count）机制来避免检查待处理唤醒与进入挂起之间的竞态条件：

1. 读取 `/sys/power/wakeup_count` —— 获取当前计数
2. 将相同的计数写回 —— 内核验证没有新的唤醒事件到达
3. 将 `mem` 写入 `/sys/power/state` —— 进入挂起

如果在步骤 1 和步骤 2 之间到达了一个唤醒事件，步骤 2 的写入会失败，从而防止系统在待处理的唤醒事件发生时进入睡眠。

### 29.10.11 挂起统计信息

内核维护着对调试电源问题有用的挂起统计信息：

```bash
# View suspend statistics
adb shell cat /sys/kernel/debug/suspend_stats

# Key fields:
# success: number of successful suspends
# fail: number of failed suspend attempts
# failed_freeze: failures during process freezing
# failed_prepare: failures during device prepare
# failed_suspend: failures during device suspend
# failed_suspend_late: failures during late suspend
# last_failed_dev: name of last device that failed suspend
# last_failed_errno: error code of last failure
# last_failed_step: step at which last failure occurred
```

### 29.10.12 显示状态与系统挂起

Android 电源管理中一个重要的区别是显示状态与系统挂起状态的区别。它们是相互独立的：

| 显示 | CPU | 场景 |
|---------|-----|----------|
| 开启 | 活动 | 正常使用 |
| 关闭 | 活动 | 音乐播放、下载 |
| 关闭 | 挂起 | 真正空闲（最深节能） |
| 微亮（Doze） | 活动 | 带通知的息屏显示（AOD） |
| 微亮（Doze） | 挂起 | 息屏显示空闲（doze-suspend 状态） |

显示状态由 `DisplayManagerInternal` 控制，而系统挂起由挂起阻止器控制。设备可以在屏幕关闭但 CPU 活动（例如后台下载期间），或屏幕处于微亮模式且 CPU 挂起（doze-suspend 状态下的 AOD）。

### 29.10.13 运行时电源管理

除了系统级挂起外，单个设备（外设）还可以通过 Linux 运行时电源管理（Runtime PM）独立进入低功耗状态：

```
/sys/devices/.../power/
    runtime_status      -- active, suspended, suspending, error
    runtime_enabled     -- enabled, disabled, forbidden
    autosuspend_delay_ms -- delay before auto-suspend
```

运行时电源管理允许未使用的外设（相机、NFC、蓝牙）在 CPU 保持活动时关闭电源。

### 29.10.14 平台特定的挂起

不同 SoC 厂商实现挂起的方式不同：

**高通（Qualcomm，RPM/AOSS）**：

- 使用协处理器（RPM 或 AOSS）管理电源轨
- 支持多种低功耗模式（XO 关闭、VDDMIN、VDDCX）
- 资源电源管理器（Resource Power Manager）仲裁处理器电源状态

**三星（Samsung，Exynos）**：

- 使用 ACPM（Active Clock Power Management）固件
- 支持集群掉电、L2 保持、全 SoC 掉电

**联发科（MediaTek）**：

- 使用 SPM（System Power Manager）进行挂起管理
- 支持多个挂起级别，具有不同的延迟/功耗权衡

**谷歌 Tensor**：

- 使用 Mali GPU 电源管理
- 集成 Pixel 特定的热管理
- 为 Pixel 设备定制电源配置文件

### 29.10.15 调试挂起问题

常见的挂起调试技术：

```bash
# Check why suspend failed
adb shell dmesg | grep -i "suspend\|wakeup\|PM:"

# See which wakeup sources are active
adb shell cat /sys/kernel/debug/wakeup_sources | sort -k7 -n -r | head -20

# Check for active wake locks preventing suspend
adb shell dumpsys power | grep "mHoldingWakeLockSuspendBlocker"
adb shell dumpsys power | grep "mHoldingDisplaySuspendBlocker"

# Monitor suspend/resume events
adb shell dmesg -w | grep "PM: suspend\|PM: resume"
```

---
## 29.11 使用统计与屏幕时间（UsageStats and Screen Time）

`UsageStatsService` 是 Android 全方位的应用使用追踪系统。它记录每一次前台切换、配置变更、通知交互、待机桶变更和用户交互事件。这些数据为「应用待机桶（App Standby Buckets）」（详见第 29.5 节）、「数字健康（Digital Wellbeing）」应用时间限制以及系统预测用户接下来会启动哪个应用的能力提供支撑。

> **源码根目录：**
> `frameworks/base/services/usage/java/com/android/server/usage/`

### 29.11.1 架构总览

```mermaid
graph TD
    AMS["ActivityManagerService"] -->|"reportUsageEvent()"| USS["UsageStatsService"]
    NMS["NotificationManagerService"] -->|"NOTIFICATION_INTERRUPTION"| USS
    WMS["WindowManagerService"] -->|"CONFIGURATION_CHANGE"| USS

    USS --> UUSS["UserUsageStatsService<br/>(per-user)"]
    USS --> ASI["AppStandbyInternal<br/>(standby buckets)"]
    USS --> ATLC["AppTimeLimitController<br/>(screen time limits)"]
    USS --> BRST["BroadcastResponseStatsTracker"]

    UUSS --> USDB["UsageStatsDatabase<br/>(protobuf persistence)"]
    USDB --> Disk["usagestats/<br/>daily/ weekly/ monthly/ yearly/"]

    Apps["Digital Wellbeing /<br/>Settings App"] -->|"IUsageStatsManager"| USS

    style USS fill:#f9f,stroke:#333
    style ATLC fill:#bbf,stroke:#333
```

### 29.11.2 服务初始化

`UsageStatsService` 继承自 `SystemService`，在启动时初始化丰富的子组件：

```java
// UsageStatsService.java, line 357-423
@Override
public void onStart() {
    mAppOps = getContext().getSystemService(Context.APP_OPS_SERVICE);
    mUserManager = getContext().getSystemService(Context.USER_SERVICE);
    mHandler = getUsageEventProcessingHandler();
    mIoHandler = new Handler(IoThread.get().getLooper(), mIoHandlerCallback);

    mAppStandby = mInjector.getAppStandbyController(getContext());
    mResponseStatsTracker = new BroadcastResponseStatsTracker(mAppStandby, getContext());

    mAppTimeLimit = new AppTimeLimitController(getContext(),
            new AppTimeLimitController.TimeLimitCallbackListener() {
                @Override
                public void onLimitReached(int observerId, int userId,
                        long timeLimit, long timeElapsed, PendingIntent callbackIntent) {
                    // Deliver callback to Digital Wellbeing app
                    Intent intent = new Intent();
                    intent.putExtra(UsageStatsManager.EXTRA_OBSERVER_ID, observerId);
                    intent.putExtra(UsageStatsManager.EXTRA_TIME_LIMIT, timeLimit);
                    intent.putExtra(UsageStatsManager.EXTRA_TIME_USED, timeElapsed);
                    callbackIntent.send(getContext(), 0, intent);
                }
                // ...
            }, mHandler.getLooper());

    mAppStandby.addListener(mStandbyChangeListener);
    publishLocalService(UsageStatsManagerInternal.class, new LocalService());
    publishLocalService(AppStandbyInternal.class, mAppStandby);
    publishBinderService(Context.USAGE_STATS_SERVICE, new BinderService());
}
```

该服务发布三个接口：

- `IUsageStatsManager`（Binder）——供外部应用查询使用数据
- `UsageStatsManagerInternal`（本地）——供系统服务上报事件
- `AppStandbyInternal`（本地）——供 App Standby Bucket 管理

### 29.11.3 使用事件类型

每次与系统的交互都会生成一个带特定事件类型的 `UsageEvents.Event`：

| 事件类型 | 常量 | 触发条件 |
|---------|------|---------|
| Activity 移至前台 | `ACTIVITY_RESUMED` | AMS 报告 Activity 生命周期 |
| Activity 移至后台 | `ACTIVITY_PAUSED` | AMS 报告 Activity 生命周期 |
| Activity 停止 | `ACTIVITY_STOPPED` | AMS 报告 Activity 生命周期 |
| 配置变更 | `CONFIGURATION_CHANGE` | 屏幕旋转、区域设置更改 |
| 用户交互 | `USER_INTERACTION` | 用户直接与应用的交互 |
| 待机桶变更 | `STANDBY_BUCKET_CHANGED` | 应用在待机桶之间移动 |
| 通知中断 | `NOTIFICATION_INTERRUPTION` | 通知被发布 |
| 快捷方式调用 | `SHORTCUT_INVOCATION` | 使用启动器快捷方式 |
| Choice 操作 | `CHOOSER_ACTION` | 分享/意图选择器选择 |
| 轨迹 ID 设置 | `LOCUS_ID_SET` | 深度链接/内容 ID 关联 |
| 设备关机 | `DEVICE_SHUTDOWN` | 正常关机 |
| 刷新到磁盘 | `FLUSH_TO_DISK` | 定期持久化 |

事件在一个专用的处理线程上处理：

```java
// Handler message types
static final int MSG_REPORT_EVENT = 0;
static final int MSG_FLUSH_TO_DISK = 1;
static final int MSG_REMOVE_USER = 2;
static final int MSG_UID_STATE_CHANGED = 3;
static final int MSG_REPORT_EVENT_TO_ALL_USERID = 4;
static final int MSG_UNLOCKED_USER = 5;
static final int MSG_PACKAGE_REMOVED = 6;
```

### 29.11.4 使用来源配置

该服务支持两种前台使用归属策略：

```java
// UsageStatsService.java, line 30-31
import static android.app.usage.UsageStatsManager.USAGE_SOURCE_CURRENT_ACTIVITY;
import static android.app.usage.UsageStatsManager.USAGE_SOURCE_TASK_ROOT_ACTIVITY;
```

- `USAGE_SOURCE_CURRENT_ACTIVITY`：使用归属于当前可见 Activity 的包。如果应用 A 启动了应用 B 中的 Activity，则在 B 的 Activity 处于前台时，使用归属于 B。
- `USAGE_SOURCE_TASK_ROOT_ACTIVITY`：使用归属于启动该任务的应用。如果应用 A 启动了应用 B 的 Activity，使用仍归属于 A，因为 A 是任务根。

默认为 `USAGE_SOURCE_CURRENT_ACTIVITY`。该选择会影响哪些应用在「数字健康（Digital Wellbeing）」中累积屏幕时间。

### 29.11.5 每用户使用数据存储

每个用户都有一个 `UserUsageStatsService` 来管理实际的统计数据：

```java
// UsageStatsService.java, line 232-233
private final SparseArray<UserUsageStatsService> mUserState = new SparseArray<>();
private final CopyOnWriteArraySet<Integer> mUserUnlockedStates = new CopyOnWriteArraySet<>();
```

数据以 protobuf 格式存储在 `/data/system_ce/<userId>/usagestats/` 下，分为四个时间区间桶：

| 区间 | 目录 | 最大文件数 | 保留时间 |
|------|------|-----------|---------|
| 每日 | `daily/` | 100 | 约 100 天 |
| 每周 | `weekly/` | 50 | 约 350 天 |
| 每月 | `monthly/` | 12 | 约 12 个月 |
| 每年 | `yearly/` | 10 | 约 10 年 |

`UsageStatsDatabase` 使用 protobuf 格式管理持久化（第 5 版，从第 4 版的 XML 升级而来）：

```java
// UsageStatsDatabase.java, line 92-102
public class UsageStatsDatabase {
    private static final int DEFAULT_CURRENT_VERSION = 5;
    public static final int BACKUP_VERSION = 4;

    static final int[] MAX_FILES_PER_INTERVAL_TYPE = new int[]{100, 50, 12, 10};
}
```

数据每 20 分钟刷新到磁盘：

```java
// UsageStatsService.java, line 164
private static final long FLUSH_INTERVAL = COMPRESS_TIME ? TEN_SECONDS : TWENTY_MINUTES;
```

### 29.11.6 AppTimeLimitController

`AppTimeLimitController` 是实现「数字健康」应用计时器功能的核心组件。它监视前台应用使用情况，并在配置的时间限制超时时触发回调。

```java
// AppTimeLimitController.java, line 49-85
public class AppTimeLimitController {
    private static final long MAX_OBSERVER_PER_UID = 1000;
    private static final long ONE_MINUTE = 60_000L;

    @GuardedBy("mLock")
    private final SparseArray<UserData> mUsers = new SparseArray<>();
    @GuardedBy("mLock")
    private final SparseArray<ObserverAppData> mObserverApps = new SparseArray<>();
}
```

该控制器管理两种数据结构：

- **`UserData`**——按用户跟踪当前活跃实体（前台应用）及其关联的观察者组
- **`ObserverAppData`**——按观察应用存储数据（数字健康应用注册为观察者）

时间限制到达时的流程：

```mermaid
sequenceDiagram
    participant DW as Digital Wellbeing
    participant USS as UsageStatsService
    participant ATLC as AppTimeLimitController
    participant AM as AlarmManager

    DW->>USS: registerAppUsageObserver(observerId, packages, timeLimit, callback)
    USS->>ATLC: addAppUsageObserver(uid, observerId, packages, timeLimit, callback)
    ATLC->>AM: setExact(triggerTime = now + remainingTime)

    Note over ATLC: User opens observed app
    USS->>ATLC: noteUsageStart(packageName)
    ATLC->>ATLC: Track elapsed time

    AM-->>ATLC: Alarm fires (time limit reached)
    ATLC->>USS: onLimitReached(observerId, timeLimit, timeElapsed)
    USS->>DW: PendingIntent callback
    DW->>DW: Show "Time's up" dialog
```

控制器使用 `AlarmManager` 实现精确定时。当被观察的应用进入前台时，控制器计算剩余时间预算并设置闹钟；当应用进入后台时，累计已用时间并取消闹钟。

### 29.11.7 内核集成

为了实现进程状态跟踪，该服务会更新一个内核计数器文件：

```java
// UsageStatsService.java, line 173-174
private static final boolean ENABLE_KERNEL_UPDATES = true;
private static final File KERNEL_COUNTER_FILE = new File("/proc/uid_procstat/set");
```

当某个 UID 的进程状态发生变化时，I/O 处理器会写入此文件：

```java
// UsageStatsService.java, line 300-316
case MSG_UID_STATE_CHANGED: {
    final int uid = msg.arg1;
    final int procState = msg.arg2;
    final int newCounter = (procState <= ActivityManager.PROCESS_STATE_TOP) ? 0 : 1;
    synchronized (mUidToKernelCounter) {
        final int oldCounter = mUidToKernelCounter.get(uid, 0);
        if (newCounter != oldCounter) {
            mUidToKernelCounter.put(uid, newCounter);
            FileUtils.stringToFile(KERNEL_COUNTER_FILE, uid + " " + newCounter);
        }
    }
}
```

这使内核能够根据进程处于前台（计数器 0）还是后台（计数器 1）来区分 CPU 时间，从而为第 29.6 节所述的电池统计归属系统提供数据。

### 29.11.8 待机桶变更监听器

该服务监听待机桶变更并将其记录为使用事件：

```java
// UsageStatsService.java, line 279-290
private AppIdleStateChangeListener mStandbyChangeListener =
        new AppIdleStateChangeListener() {
            @Override
            public void onAppIdleStateChanged(String packageName, int userId,
                    boolean idle, int bucket, int reason) {
                Event event = new Event(Event.STANDBY_BUCKET_CHANGED,
                        SystemClock.elapsedRealtime());
                event.mBucketAndReason = (bucket << 16) | (reason & 0xFFFF);
                event.mPackage = packageName;
                reportEventOrAddToQueue(userId, event);
            }
        };
```

桶和原因被打包成一个 32 位整数：高 16 位存放桶（ACTIVE、WORKING_SET、FREQUENT、RARE、RESTRICTED），低 16 位存放原因代码。

### 29.11.9 应用启动预测

`UsageStatsService` 维护一个组件使用映射，用于预测应用下一次启动的时间：

```java
// UsageStatsService.java, line 240
private final Map<String, Long> mLastTimeComponentUsedGlobal = new ArrayMap<>();
```

`LaunchTimeAlarmQueue` 根据预测的启动时间调度闹钟。当用户解锁时，该服务会计算所有最近使用过的包的预计启动时间，并通知相关的监听器（`EstimatedLaunchTimeChangedListener`）。最近未使用的应用会得到一个默认的 365 天后的预测值：

```java
// UsageStatsService.java, line 170
private static final long UNKNOWN_LAUNCH_TIME_DELAY_MS = 365 * ONE_DAY;
```

这些预测数据被 `AppStandbyController` 用于优化待机桶分配，也被系统用于预热可能被使用的应用。

### 29.11.10 查询使用数据

`BinderService` 公开了 `IUsageStatsManager` AIDL 接口。调用者需要满足以下条件之一：

- 拥有 `android.permission.PACKAGE_USAGE_STATS` 权限（签名级别，可在设置中通过 AppOps 授予）
- 应用必须是设备或资料所有者（DevicePolicyManager）
- 调用方的 UID 必须与被查询用户（User）的 UID 一致

可用的查询方法：

| 方法 | 返回类型 | 使用场景 |
|------|---------|---------|
| `queryUsageStats()` | `List<UsageStats>` | 按应用统计一段时间内的使用摘要 |
| `queryEvents()` | `UsageEvents` | 一段时间内的原始事件流 |
| `queryEventsForSelf()` | `UsageEvents` | 仅调用方包的事件（无需权限） |
| `queryConfigurationStats()` | `List<ConfigurationStats>` | 配置变更历史 |
| `queryEventStats()` | `List<EventStats>` | 事件类型聚合 |
| `getAppStandbyBucket()` | `int` | 调用方应用当前的待机桶 |
| `getAppStandbyBuckets()` | `List<AppStandbyInfo>` | 所有应用的待机桶 |
| `isAppStandbyEnabled()` | `boolean` | 应用待机功能是否启用 |

### 29.11.11 数字健康集成

Google 的数字健康应用（包名 `com.google.android.apps.wellbeing`）是 UsageStats API 的主要消费者。它：

1. **通过 `registerAppUsageObserver()` 注册使用观察者**，用于用户设定的应用计时器
2. **通过 `queryUsageStats()` 查询每日统计数据**，显示包含每应用屏幕时间的仪表盘
3. **使用通知使用事件追踪通知数量**
4. **通过跟踪 `USER_INTERACTION` 事件显示解锁次数**

框架服务（`UsageStatsService`）与应用（数字健康）的分离意味着框架负责数据收集和强制执行，而应用负责面向用户的 UI 和策略配置。

```mermaid
graph LR
    USS["UsageStatsService<br/>(data collection)"] -->|"queryUsageStats()"| DW["Digital Wellbeing<br/>(UI + policy)"]
    DW -->|"registerAppUsageObserver()"| USS
    USS -->|"onLimitReached()"| DW
    DW -->|"shows"| UI["Screen time dashboard<br/>App timers<br/>Focus mode"]
```

### 29.11.12 时间变更修正

该服务处理可能导致使用数据损坏的系统时间变更：

```java
// UsageStatsService.java, line 153-154
public static final boolean ENABLE_TIME_CHANGE_CORRECTION
        = SystemProperties.getBoolean("persist.debug.time_correction", true);

static final long TIME_CHANGE_THRESHOLD_MILLIS = 2 * 1000; // Two seconds
```

当系统时钟变化超过 2 秒时，服务会记录 `SystemClock.elapsedRealtime()`（单调递增，不受时间变化影响）与 `System.currentTimeMillis()` 之间的差值。使用事件时间戳会被调整，以在时间变更边界保持一致性。

---
## 29.12 Android 17 唤醒锁与唤醒状态变更

Android 17 重构了前文所述的唤醒锁（wakelock）与唤醒状态（wakefulness）机制中的多个组成部分。策略引擎（`PowerManagerService`）保持了原有形态，但周围的簿记类被拆分出来，并新增了一个基于 Perfetto 原生的唤醒锁跟踪路径。这些变更完全位于 `frameworks/base/services/core/java/com/android/server/power/` 中。

### 29.12.1 Perfetto 应用唤醒锁跟踪

历史上，设备上唯一记录唤醒锁活动的方式是压缩的 `WakeLockLog` 环形缓冲区（见第 29.3.7 节）以及 `dumpsys batterystats`。Android 17 新增了一个一等 Perfetto 数据源 `WakelockTracer`，它使用 Perfetto SDK 直接将获取（acquire）与释放（release）事件发射到跟踪数据中：

```java
// frameworks/base/services/core/java/com/android/server/power/WakelockTracer.java
/** Records wakelock events using the Perfetto SDK. */
final class WakelockTracer
        extends DataSource<WakelockTracer.Instance, Void, WakelockTracer.IncrementalState> {
    WakelockTracer(Looper looper, DataSourceParams params) {
        super("android.app_wakelocks");
        ...
    }
}
```

数据源名称 `android.app_wakelocks` 是跟踪工具所针对的跟踪配置键。该跟踪器从 `AppWakelocksConfig` 协议缓冲区中读取其行为，其中携带了诸如 `FILTER_DURATION_BELOW_MS`（丢弃极短锁）、`WRITE_DELAY_MS`（批量写入）和 `DROP_OWNER_PID`（隐私保护归因）等调节参数。事件被驻留化处理：每个不同的唤醒锁标识（所有者 UID、工作 UID、标记、标志）都分配一个 `INTERN_ID`，后续在 `AppWakelockBundle` 数据包中通过该 ID 引用，从而在频繁变更的工作负载下保持跟踪数据紧凑。由于事件通过 Perfetto SDK 而不是专用缓冲区流动，因此应用唤醒锁时间线现在与调度器、帧以及 `android.kernel_wakelocks` 轨道的时基保持一致。

### 29.12.2 UID 到唤醒锁的映射

第 29.3.13 节所述的按 UID 的统计被提取为一个专门的 `WakelockMapper`。它持有所属 UID 与归因于这些 UID 的唤醒锁之间的关系，并使用自己的锁进行保护：

```java
// frameworks/base/services/core/java/com/android/server/power/WakelockMapper.java
/**
 * A mapper class to track the relationship between UIDs and the wakelocks they are associated
 * with.
 */
public class WakelockMapper {
    private final Object mLock = new Object();
    ...
}
```

将其从 `PowerManagerService` 中拆分出来后，当某个 UID 的进程状态发生变化时，该服务可以查询该映射器。来自 `frameworks/base/services/core/java/com/android/server/power/feature/power_flags.aconfig` 的两个 Android 17 标志用于调节该映射器对缓存和冻结应用的处理：

| 标志 | 效果 |
|------|--------|
| `remove_cached_uids_from_wakelock` | 从唤醒锁的归因集合中移除缓存的 UID，因此代表已进入缓存状态的应用所持有的唤醒锁将不再计入该应用的账 |
| `disable_frozen_process_wakelocks` | 禁用其拥有进程已被缓存应用冻结器冻结的唤醒锁 |

这些标志建立在旧的 `NO_CACHED_WAKE_LOCKS` 行为之上：Android 17 不仅会在某个 UID 缓存时禁用该 UID 自身的唤醒锁，还会在其中一个被归因的 UID 缓存时，修正共享和通过 `WorkSource` 归因的唤醒锁的*归因*。

### 29.12.3 批量 UID 变更投递

`PowerManagerService` 从 `ActivityManagerService` 接收一系列 UID 生命周期回调（活跃、空闲、消失、进程状态变更）。Android 17 将这些回调通过 `PowerManagerBatchProxy` 路由，该代理实现了 `PowerManagerInternal.UidChangesBatch`，并在将其刷新到处理线程之前暂存操作：

```java
// frameworks/base/services/core/java/com/android/server/power/PowerManagerBatchProxy.java
final class PowerManagerBatchProxy implements PowerManagerInternal.UidChangesBatch {
    private static final int OP_START_UID_CHANGES = -1;
    private static final int OP_FINISH_UID_CHANGES = -2;
    private static final int OP_UID_ACTIVE = -3;
    private static final int OP_UID_IDLE = -4;
    private static final int OP_UID_GONE = -5;
    private static final int OP_UPDATE_UID_PROC_STATE = -6;
    ...
}
```

操作被打包成一个 `IntArray` 暂存队列（负数操作码避免与每个操作后面的 UID 和进程状态整数冲突）。将变更批量处理并在电源处理线程上重放，可以降低当许多 UID 同时发生状态转换时（例如发生大规模应用切换或进入休眠模式时）活动管理器和电源服务之间的锁竞争。

### 29.12.4 唤醒会话观察与屏幕超时策略

另外两个类完善了唤醒状态重构：

- `WakefulnessSessionObserver` 跟踪完整的屏幕开启会话（从唤醒到下一次睡眠），以便平台能够归因屏幕为何保持开启以及最终如何关闭的原因。它区分了诸如 `RELEASE_REASON_NON_INTERACTIVE`、`RELEASE_REASON_SCREEN_LOCK` 以及 `ScreenTimeoutOverridePolicy` 中定义的几种用户活动原因等释放原因。
- `ScreenTimeoutConstants` 和 `ScreenTimeoutOverridePolicy` 集中管理屏幕关闭超时默认值以及临时覆盖它们的规则（例如，辅助功能服务或注意力检查延长超时）。

```mermaid
flowchart TD
    PMS["PowerManagerService<br/>(policy engine)"]
    BATCH["PowerManagerBatchProxy<br/>(batched UID changes)"]
    MAP["WakelockMapper<br/>(UID to wakelock)"]
    TRACE["WakelockTracer<br/>(Perfetto 'android.app_wakelocks')"]
    OBS["WakefulnessSessionObserver<br/>(screen-on sessions)"]
    POL["ScreenTimeoutOverridePolicy<br/>+ ScreenTimeoutConstants"]
    AMS["ActivityManagerService"]

    AMS -->|"UID active/idle/gone/proc-state"| BATCH
    BATCH -->|"flush on handler"| PMS
    PMS --> MAP
    PMS --> TRACE
    PMS --> OBS
    OBS --> POL
```

这些类是对第 29.1 节中相同唤醒状态状态机的外围接线；它们均未改变 `WAKEFULNESS_AWAKE` / `DOZING` / `ASLEEP` 状态本身。
## 29.13 Android 17 的 Doze 与热管理改进

### 29.13.1 交互式 Doze 与非唤醒深度闹钟

两个 Android 17 的标志位调整了 Doze（第 29.4 节）的行为，两者均面向可穿戴设备和常亮形态设备：

```
// frameworks/base/services/core/java/com/android/server/power/feature/power_flags.aconfig
flag {
    namespace: "wear_frameworks"
    name: "interactive_doze_experience"
    description: "Enable active user interaction in doze power state."
    ...
}
```

```
// frameworks/base/apex/jobscheduler/service/aconfig/device_idle.aconfig
flag {
    name: "allow_non_wake_up_deep_alarms"
    namespace: "wear_frameworks"
    description: "Allows using non-wakeup alarms to transition between deep alarm states."
    ...
}
```

`interactive_doze_experience` 允许设备在仍处于 Doze 电源状态时接受用户交互，而无需先强制进行完整的唤醒转换。
`allow_non_wake_up_deep_alarms` 允许 `DeviceIdleController` 使用非唤醒闹钟推进其深度 Doze 状态机（第 29.4.2 节和第 29.4.5 节），这样，更深入地进入空闲状态不再需要通过唤醒闹钟将 SoC 从挂起状态中拉出。第三个设备空闲标志位 `remove_notification_seen_elevation` 阻止了 `AppStandbyController` 仅仅因为某个通知被查看就将应用提升到更活跃的待机存储桶中，从而收紧了第 29.5 节中描述的存储桶提升逻辑。

### 29.13.2 设备感知热状态

第 29.7 节描述了单个、设备全局的热状态。Android 17 增加了一种*设备感知*变体，使得虚拟设备（例如，流式传输或伴侣显示表面）可以报告与物理主机不同的自身热状态。`PowerManager.getCurrentThermalStatus()` 现在会根据是否应用了自定义的按设备策略进行分支：

```java
// frameworks/base/core/java/android/os/PowerManager.java
public @ThermalStatus int getCurrentThermalStatus() {
    try {
        if (hasCustomDeviceThermalPolicy()) {
            return mThermalService.getCurrentThermalStatusForDevice(mContext.getDeviceId());
        } else {
            return mThermalService.getCurrentThermalStatus();
        }
    } catch (RemoteException e) {
        throw e.rethrowFromSystemServer();
    }
}
```

该分支由 `device_aware_thermal_status` 标志位（`frameworks/base/core/java/android/companion/virtual/flags/flags.aconfig`）控制：`hasCustomDeviceThermalPolicy()` 对于默认设备以及当标志位关闭时返回 false，因此现有调用者保持全局行为。在服务端，`ThermalManagerService` 维护一个按设备的状态映射，并拒绝默认设备 ID 和无效设备 ID：

```java
// frameworks/base/services/core/java/com/android/server/power/thermal/ThermalManagerService.java
public int getCurrentThermalStatusForDevice(int deviceId) {
    if (!android.companion.virtualdevice.flags.Flags.deviceAwareThermalStatus()) {
        throw new UnsupportedOperationException("Required flag not enabled");
    }
    if (deviceId == Context.DEVICE_ID_DEFAULT || deviceId == Context.DEVICE_ID_INVALID) {
        throw new IllegalArgumentException(
                "Not a valid virtual device with custom thermal status: " + deviceId);
    }
    synchronized (mLock) {
        return mThermalStatusPerDevice.get(deviceId, PowerManager.THERMAL_STATUS_NONE);
    }
}
```

热服务中的另一个伴生标志位 `thermal_listener_lock_removal`（`frameworks/base/services/core/java/com/android/server/power/thermal/flags.aconfig`）移除了监听器分发时的全局锁，以减少许多客户端注册热状态回调时的争用。
## 29.14 进程内存守护程序（pmgd）

Android 17 引入了一个全新的原生守护进程，即**进程内存守护程序（Process Memory Guardian Daemon，pmgd）**，它位于自己的仓库 `system/memory/guardian/` 中。pmgd 用 Rust 编写，弥补了系统中其他内存管理器留下的一个缺口：`lmkd` 和 `mmd`（内存管理章节介绍的现代内存管理器）在全局内存压力下做出*系统级*决策，而 pmgd 使用 cgroup v2 的 `memory.high` 来强制*每个进程*的内存上限，并对每个进程的压力事件做出响应。它不是取代 `mmd`，而是对其进行补充：`mmd` 管理设备的整体内存预算，而 pmgd 监控特定的命名进程（通常是 `system_server`），并在某个进程超出其配置的限制时进行干预。

### 29.14.1 为何需要按进程的守护程序

单个行为不当的进程，尤其是像 `system_server` 这样的长时间运行进程，可能会缓慢泄漏或膨胀其内存，而不会使*整个设备*陷入会触发 `lmkd` 的全局压力。等到全局压力来临时，泄漏可能已经导致系统不稳定。pmgd 为这样的进程分配一个特定的 `memory.high` 上限，并监控其 cgroup，以便在问题进程拖垮其他一切之前，孤立地处理它。`system/memory/guardian/README.md` 将此描述为防止“行为不当的进程破坏系统的稳定性”。

### 29.14.2 进程模型与启动

pmgd 以 `pmgd` 二进制文件形式发布（Soong 模块名为 `pmg_daemon`，`stem: "pmgd"`），由 init 启动。其 `pmgd.rc` 将服务声明为 `core` 类，以非特权用户 `nobody` 身份运行，并在启动完成后才启用：

```
# system/memory/guardian/pmgd.rc
service pmgd /system/bin/pmgd
    class core
    user nobody
    group system readproc misc
    disabled

on property:sys.boot_completed=1
    # The pmgd service always starts but it will suspend forever if the feature
    # flag is disabled.
    enable pmgd

on post-fs-data
    mkdir /data/misc/pmgd 0770 system system
    write /data/misc/pmgd/history.json "{}"
```

该守护进程受特性标志控制。启动时，它检查 `pmgd_flags::memory_guardian_enabled()`，如果该标志关闭，则通过 `nix::unistd::pause()` 永久挂起自己，而不是退出（init 会重启退出的进程）：

```rust
// system/memory/guardian/src/main.rs
if !pmgd_flags::memory_guardian_enabled() {
    warn!("pmgd is disabled");
    nix::unistd::pause();
}
```

标志在 `system/memory/guardian/flags.aconfig` 中声明，位于 `android.memory.guardian.flags` 包下：`memory_guardian_enabled`（总开关）、`memory_guardian_uses_vendor_config`（是否读取供应商 JSON）、`process_kill_enabled`（允许在 `memory.high` 事件时杀死进程）和 `heap_dump_enabled`（在杀死前捕获 Perfetto 堆转储）。

### 29.14.3 配置

pmgd 由供应商驱动。它读取 `/vendor/etc/pmgd/config.json`，其中列出了要监控的进程及其限制。每个目标被解析为一个 `Specification`：

```rust
// system/memory/guardian/src/config.rs
pub struct Specification {
    pub target_cmd: String,
    pub uid: Option<u32>,
    #[serde(default = "default_reclaim_wait_time")]
    pub reclaim_wait_time_secs: u32,
    #[serde(flatten)]
    pub profile_info: ProfileConfig,
}
```

字段直接映射到文档中的配置：

| 字段 | 含义 |
|-------|---------|
| `target_cmd` | 要监控的进程命令名称（例如 `system_server`） |
| `uid` | 可选的 UID；如果省略，规则适用于任何匹配 `target_cmd` 的进程 |
| `reclaim_wait_time_secs` | 在重新检查之前等待回收的宽限时间（默认 5 秒） |
| `mem_limit_profile` | cgroup 任务配置文件，用于设置进程的 `memory.high`（例如 `SystemServerMemoryHighLimit`） |
| `anon_limit_in_mb` | 匿名内存硬上限；超过则立即杀死 |
| `additional_task_profiles` | 监控启动时应用的额外任务配置文件 |

实际的 `memory.high` 值并非由 pmgd 直接设置；它通过一个 cgroup **任务配置文件**（在 `vendor/etc/task_profiles.json` 中）来表示，该配置文件通过 `SetAttribute` 操作写入 `memory.high`，pmgd 在开始监控时将该配置文件应用到进程。如果缺少供应商配置且 `memory_guardian_uses_vendor_config` 关闭，pmgd 会回退到内置默认配置，该配置使用 `SystemServerMemoryHighLimitP99` 配置文件监控 `system_server`（UID 1000）。

### 29.14.4 监控循环

配置完成后，pmgd 会监控 cgroup v2 层次结构以找到其目标。它使用 `inotify` 加上 `epoll`：监控 `/sys/fs/cgroup/system` 以发现进程出现，对于每个找到的目标，它监控该进程的 `memory.events` 文件以获取 `MODIFY` 事件，当内核记录一个新的 `high` 事件（进程触及了其 `memory.high` 上限）时会触发该事件：

```rust
// system/memory/guardian/src/watcher.rs
// Watch the cgroup hierarchies for processes starting.  /proc is not suitable
// because that file system does not play nice with inotify.
let flags = WatchMask::CREATE;
let _cs_wd = inotify.watches().add("/sys/fs/cgroup/system", flags);
```

每个进程的内存从 `/sys/fs/cgroup/system/uid_<uid>/pid_<pid>/` 下的 cgroup v2 文件中读取：`memory.current`、`memory.high`、`memory.swap.current` 和 `memory.stat`（用于获取 `anon` 和 `file` 项）：

```rust
// system/memory/guardian/src/memcg_proc_memory_util.rs
fn read_cgroup_base_path(uid: u32, pid: u32) -> PathBuf {
    let cgroup_base = format!("/sys/fs/cgroup/system/uid_{}/pid_{}/", uid, pid);
    PathBuf::from(&cgroup_base)
}
```

### 29.14.5 内存高事件决策

当 `memory.high` 事件触发且高事件计数器确实增加时，`handle_memory_high_event()` 会执行一个两阶段决策（定义在 `system/memory/guardian/src/main.rs` 中）：

1. **无条件记录一个 statsd 原子事件。** `log_threshold_exceeded()` 发出一个 `MemcgMemoryExceedThresholdEvent` 原子事件，包含进程的匿名、文件以及交换内存的千字节数。每次违规都会触发此操作，即使杀死功能被禁用。
2. **匿名内存检查。** 如果匿名内存超过 `anon_limit_in_mb`，则立即杀死进程（杀死原因：`AnonMemoryBreach`）。
3. **回收等待。** 否则，pmgd 休眠 `reclaim_wait_time_secs` 秒，给内核回收的机会，然后重新读取 `memory.current` 和 `memory.high`。如果宽限时间过后 `memory.current >= memory.high`（并且在第二次等待后仍然如此），则以 `TotalMemcgMemoryBreach` 原因杀死进程。如果回收使其回落到上限以下，pmgd 返回 `ReclaimSuccessful` 并自限速五分钟（`HOLD_BACK_AFTER_SUCCESSFUL_RECLAIM_IN_SECONDS = 300`），然后重新启用监控。

```mermaid
flowchart TD
    EV["memory.high event<br/>(memory.events MODIFY)"] --> LOG["Log MemcgMemoryExceedThresholdEvent atom"]
    LOG --> KILLEN{"process_kill_enabled?"}
    KILLEN -->|no| NOOP["No-op (logged only)"]
    KILLEN -->|yes| ANON{"anon &gt; anon_limit_in_mb?"}
    ANON -->|yes| KILLA["Kill: AnonMemoryBreach"]
    ANON -->|no| WAIT["Sleep reclaim_wait_time_secs"]
    WAIT --> CMP{"memory.current &gt;= memory.high?"}
    CMP -->|no| OK["ReclaimSuccessful<br/>(throttle 300s)"]
    CMP -->|yes| KILLT["Kill: TotalMemcgMemoryBreach"]
```

杀死操作受 `process_kill_enabled` 标志控制；当该标志关闭时，`handle_memory_high_event()` 在记录日志后返回 `NoOpDueToDisabledKill`，因此守护进程可以在仅观察模式下运行，通过 statsd 上报违规情况而不会终止任何进程。

### 29.14.6 遥测与堆转储

pmgd 的日志记录发出两种 statsd 原子事件（定义在 `system/memory/guardian/src/logging.rs` 中）：

- 每次违规时发出 `MemcgMemoryExceedThresholdEvent`，以及
- 当进程被杀死时发出 `MemcgMemoryProcessKillEvent`，携带 `KillReason`（`AnonMemoryBreach` 或 `TotalMemcgMemoryBreach`）以及匿名、文件和交换千字节数。

当 `heap_dump_enabled` 设置时，pmgd 在杀死前使用堆转储跟踪配置（`system/memory/guardian/heap_dump.cfg`）调用 `/system/bin/perfetto`，以便捕获问题进程的堆用于离线分析。然后它等待十秒（`WAIT_FOR_PERFETTO_INVOCATION_IN_SECONDS`）让跟踪刷新，然后才发出杀死信号。

### 29.14.7 重启速率限制

为了避免将泄漏的关键进程变成启动循环，pmgd 将其执行的每次杀死操作记录在 `/data/misc/pmgd/history.json` 中，并拒绝在每次设备重启期间杀死同一进程多次：

```rust
// system/memory/guardian/src/on_disk_utils.rs
pub fn was_killed_since_reboot(&mut self, process_name: &str) -> bool {
    self.last_process_kill_time.contains_key(process_name)
}
```

启动时，`filter_valid_config_targets()` 会丢弃历史记录中已经存在的任何目标，因此 pmgd 在之前运行期间杀死的进程在下次重启之前将不再被监控（直到 `pmgd.rc` 在其 `on post-fs-data` 块中将 `history.json` 重新初始化为 `{}`）。这使得每次启动时守护进程最多只能发起一次杀死操作，以激进执行换取系统稳定性。
## 29.15 Android 17 中的电池统计重构

第 29.6 节中的能耗计算流水线在 Android 17 中保持了对外行为，但被拆解成更小、更易测试的独立模块。之前庞大的 `BatteryStatsImpl` 将多项职责剥离到 `frameworks/base/services/core/java/com/android/server/power/stats/` 下的专用文件中：

| 剥离的模块 | 新位置 |
|------------|--------|
| 统计配置 | `BatteryStatsConfig.java`（原为内部类） |
| 每次采集的会话状态 | `BatteryStatsSession.java` |
| `TimeBase` / `TimeBaseObs` 时钟记账 | `counters/` 子目录 |
| Dump 辅助工具 | `BatteryStatsDumpHelperImpl.java` |

上述均为机械性拆分：计算算法、`PowerAttributor`（第 29.6.11 节）以及每个采集器的设计（第 29.6.4 节）均未改变。拆分使得历史上极为庞大的 `BatteryStatsImpl` 更容易进行独立单元测试。

有两个归因方面的改进值得注意：

- **PCC（每组件）UID 归因。** 现在，`BatteryStatsImpl` 和 `WakelockPowerStatsCollector` 都将"每客户端组件"的使用量归属于定义该组件的应用 UID，而非代理 UID，从而使电池成本归于拥有该工作的应用。
- **充电策略。** `BatteryManager` 暴露了一个 `BatteryChargingPolicyEnum`（用于自适应充电和长寿充电模式），并且 Android 17 修复了 `getChargingPolicy()`，使调用者能读取正确的当前策略。

这些改动都不会改变 Battery Historian（第 29.6.7 和第 29.6.13 节）所使用的 `dumpsys batterystats` 检入格式；它们只是内部结构和归因正确性的改进。

---
## 29.16 试试看

### 实验 1：观察唤醒锁

列出当前所有持有的唤醒锁：

```bash
# On device (via adb shell)
dumpsys power | grep -A 100 "Wake Locks:"
```

这将显示每个唤醒锁的级别、标签、所属包和持续时间。

若要查看唤醒锁日志（最近的获取/释放事件）：

```bash
dumpsys power | grep -A 200 "Wake Lock Log"
```

### 实验 2：监控电源状态转换

实时观察电源状态变化：

```bash
# In one terminal
adb logcat -s PowerManagerService

# In another terminal, press the power button to see transitions
```

查找类似以下日志条目：

- `Going to sleep`（带有原因）
- `Waking up`（带有原因）
- `Sandman`（梦境/微屏休眠转换）

### 实验 3：强制设备空闲（休眠）

手动触发「休眠（Doze）」模式，无需等待自然空闲检测：

```bash
# Ensure screen is off and device is not charging
adb shell dumpsys deviceidle enable

# Step through doze states
adb shell dumpsys deviceidle step

# Check current state
adb shell dumpsys deviceidle get deep
adb shell dumpsys deviceidle get light

# Return to normal
adb shell dumpsys deviceidle disable
```

每次 `step` 命令会使状态机前进一步：
ACTIVE -> INACTIVE -> IDLE_PENDING -> SENSING -> LOCATING -> IDLE

### 实验 4：检查应用待机桶

查看每个应用所处的待机桶：

```bash
# List all apps and their buckets
adb shell am get-standby-bucket

# Check a specific package
adb shell am get-standby-bucket com.example.myapp

# Force an app to a specific bucket
adb shell am set-standby-bucket com.example.myapp rare
```

### 实验 5：检查电池统计信息

生成电池统计报告：

```bash
# Reset stats
adb shell dumpsys batterystats --reset

# Use the device normally for a while, then dump
adb shell dumpsys batterystats > batterystats.txt

# Generate checkin format for Battery Historian
adb shell dumpsys batterystats --checkin > checkin.txt
```

转储中需关注的关键部分：

- **每 UID 唤醒锁时间**：显示哪些应用持有唤醒锁最久
- **每 UID CPU 时间**：显示每个应用的 CPU 使用情况
- **屏幕开启时间**：屏幕亮起的总时长
- **信号强度**：各信号等级下的时间

### 实验 6：监控热状态

检查当前热状态：

```bash
# Dump thermal service state
adb shell dumpsys thermalservice

# Check current temperatures
adb shell dumpsys thermalservice | grep -A 5 "Temperature"

# Monitor thermal status changes
adb logcat -s ThermalManagerService
```

在应用中，可以注册热回调：

```java
PowerManager pm = getSystemService(PowerManager.class);

// Get current status
int status = pm.getCurrentThermalStatus();

// Get headroom (0.0 = max throttling, 1.0 = no margin)
float headroom = pm.getThermalHeadroom(10); // 10-second forecast

// Register listener
pm.addThermalStatusListener(executor, status -> {
    Log.d(TAG, "Thermal status changed to: " + status);
    if (status >= PowerManager.THERMAL_STATUS_SEVERE) {
        reduceWorkload();
    }
});
```

### 实验 7：电源硬件抽象层交互

检查硬件抽象层（HAL）支持哪些电源模式和加速：

```bash
# Dump the power HAL service
adb shell dumpsys android.hardware.power.IPower/default
```

通过 shell 强制指定模式：

```bash
# Check current interactive state
adb shell dumpsys power | grep "mHalInteractiveModeEnabled"

# The power button toggles INTERACTIVE mode in the HAL
```

### 实验 8：检查挂起阻塞器

查看当前持有的挂起阻塞器：

```bash
adb shell dumpsys power | grep -A 20 "Suspend Blockers"
```

检查内核唤醒源：

```bash
adb shell cat /sys/kernel/debug/wakeup_sources
```

或者在新版内核上使用：

```bash
adb shell cat /sys/power/wakeup_count
```

### 实验 9：ADPF 提示会话

在应用中创建性能提示会话：

```java
PerformanceHintManager hintManager =
        getSystemService(PerformanceHintManager.class);

int[] threadIds = { android.os.Process.myTid() };
long targetDurationNs = 16_666_666; // 16.6ms for 60fps

PerformanceHintManager.Session session =
        hintManager.createHintSession(threadIds, targetDurationNs);

// In your render loop:
long startTime = System.nanoTime();
doRenderWork();
long actualDuration = System.nanoTime() - startTime;

session.reportActualWorkDuration(actualDuration);

// If workload is about to increase:
session.sendHint(PerformanceHintManager.Session.CPU_LOAD_UP);

// When done:
session.close();
```

### 实验 10：CPU 频率观察

实时监控 CPU 频率：

```bash
# Show current frequency for all CPUs
for cpu in /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq; do
    echo "$cpu: $(cat $cpu)";
done

# Watch frequency changes
watch -n 0.5 "cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq"

# Check available governors
cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors

# Check current governor
cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor
```

### 实验 11：跟踪电源事件

使用 `atrace` 捕获电源管理跟踪：

```bash
# Capture power traces
adb shell atrace --async_start -c -b 65536 power

# Wait for events, then stop
adb shell atrace --async_stop -c -b 65536 power > power_trace.txt
```

或使用 Perfetto 进行更全面的跟踪：

```bash
# Create trace config
cat > /tmp/power_trace.cfg << 'EOF'
buffers: {
    size_kb: 65536
    fill_policy: RING_BUFFER
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "power/cpu_frequency"
            ftrace_events: "power/cpu_idle"
            ftrace_events: "power/suspend_resume"
            ftrace_events: "power/wakeup_source_activate"
            ftrace_events: "power/wakeup_source_deactivate"
        }
    }
}
duration_ms: 10000
EOF

adb push /tmp/power_trace.cfg /data/local/tmp/
adb shell perfetto -c /data/local/tmp/power_trace.cfg -o /data/local/tmp/power.pb
adb pull /data/local/tmp/power.pb
```

在 [Perfetto UI](https://ui.perfetto.dev/) 中打开生成的跟踪文件，以可视化 CPU 频率转换、空闲状态和挂起/恢复事件。

### 实验 12：模拟电池条件

测试应用在不同电池条件下的行为：

```bash
# Unplug (simulate battery)
adb shell dumpsys battery unplug

# Set battery level
adb shell dumpsys battery set level 15

# Set charging state
adb shell dumpsys battery set status 2  # BATTERY_STATUS_CHARGING

# Reset to real values
adb shell dumpsys battery reset
```

这会触发所有电源管理响应，如同电池实际处于指定水平，包括省电模式激活和低电量警告。

### 实验 13：省电模式测试

通过编程方式控制省电模式（Battery Saver）：

```bash
# Enable battery saver
adb shell settings put global low_power 1

# Disable battery saver
adb shell settings put global low_power 0

# Set battery saver trigger level (percentage)
adb shell settings put global low_power_trigger_level 20

# Check battery saver state
adb shell dumpsys power | grep -i "battery saver"
```

观察效果：

```bash
# Before enabling: note CPU frequencies
adb shell cat /sys/devices/system/cpu/cpu7/cpufreq/scaling_cur_freq

# Enable battery saver
adb shell settings put global low_power 1

# After enabling: CPU frequencies should drop
adb shell cat /sys/devices/system/cpu/cpu7/cpufreq/scaling_cur_freq
```

### 实验 14：内核唤醒锁分析

比较框架层与内核层的唤醒锁：

```bash
# Framework wake locks
adb shell dumpsys power | grep "Wake Locks:" -A 50

# Kernel wake locks (two possible paths)
adb shell cat /sys/kernel/debug/wakeup_sources 2>/dev/null || \
adb shell cat /proc/wakelocks

# The kernel output shows:
# name, active_count, event_count, wakeup_count, expire_count,
# active_since, total_time, max_time, last_change, prevent_suspend_time
```

### 实验 15：显示电源状态

检查显示电源状态转换：

```bash
# Show display power state
adb shell dumpsys display | grep -A 5 "mDisplayPowerRequest"

# Watch display state changes
adb logcat -s DisplayPowerController

# Force display brightness
adb shell settings put system screen_brightness 128

# Check display timeout
adb shell settings get system screen_off_timeout
```

### 实验 16：电源组（多屏显示）

在具有多屏或虚拟屏的设备上：

```bash
# List all power groups
adb shell dumpsys power | grep "Power Group" -A 10

# Each group shows:
# - Group ID
# - Wakefulness state
# - Last wake/sleep time
# - Wake lock summary
# - User activity summary
```

### 实验 17：探索 DeviceIdleController 内部机制

深入休眠状态：

```bash
# Full DeviceIdleController dump
adb shell dumpsys deviceidle

# Key sections:
# mState -- current deep doze state
# mLightState -- current light doze state
# mNextAlarmTime -- when next maintenance window opens
# mNextIdleDelay -- duration of next idle period
# mPowerSaveWhitelistApps -- system allowlist
# mPowerSaveWhitelistUserApps -- user allowlist
# mTempWhitelistAppIdEndTimes -- temporary allowlist

# Force a specific deep state
adb shell dumpsys deviceidle force-idle

# Exit forced idle
adb shell dumpsys deviceidle unforce

# Add/remove app from allowlist
adb shell dumpsys deviceidle whitelist +com.example.myapp
adb shell dumpsys deviceidle whitelist -com.example.myapp

# Show allowlist
adb shell dumpsys deviceidle whitelist
```

### 实验 18：监控电源硬件抽象层交互

跟踪电源硬件抽象层（Power HAL）调用：

```bash
# Enable power HAL tracing (if supported)
adb shell atrace --async_start power hal

# Perform actions (touch screen, launch app, etc.)

# Stop and read trace
adb shell atrace --async_stop power hal

# Alternative: check Power HAL service dump
adb shell dumpsys android.hardware.power.IPower/default 2>/dev/null
```

### 实验 19：ADPF 会话监控

监控活跃的提示会话：

```bash
# Check for active ADPF sessions (if exposed in dump)
adb shell dumpsys power | grep -i "hint"

# Monitor session-related logs
adb logcat -s PowerHAL PerformanceHintManager

# Check preferred update rate
adb shell dumpsys power | grep "preferred rate"
```

### 实验 20：综合电源审计

对运行中的设备执行完整的电源审计：

```bash
#!/bin/bash
# power_audit.sh -- Run via: bash power_audit.sh

echo "=== Power State ==="
adb shell dumpsys power | head -50

echo -e "\n=== Wake Locks ==="
adb shell dumpsys power | sed -n '/Wake Locks:/,/^$/p'

echo -e "\n=== Suspend Blockers ==="
adb shell dumpsys power | sed -n '/Suspend Blockers:/,/^$/p'

echo -e "\n=== Doze State ==="
adb shell dumpsys deviceidle get deep
adb shell dumpsys deviceidle get light

echo -e "\n=== Thermal Status ==="
adb shell dumpsys thermalservice | head -30

echo -e "\n=== Battery Stats Summary ==="
adb shell dumpsys batterystats | head -30

echo -e "\n=== CPU Frequencies ==="
for cpu in /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq; do
    echo "$cpu: $(adb shell cat $cpu 2>/dev/null)"
done

echo -e "\n=== Battery Level ==="
adb shell dumpsys battery | grep level

echo -e "\n=== Top Wake Lock Holders ==="
adb shell dumpsys batterystats | grep "Wake lock" | head -20
```

该审计脚本会提供设备整个电源管理状态的快照。
## 概述

Android 的电源管理是一个多层系统，旨在平衡用户体验与电池续航：

| 层 | 关键组件 | 职责 |
|-------|---------------|----------------|
| **应用层** | `PowerManager`, `PerformanceHintManager` | 唤醒锁、ADPF 会话 |
| **框架层** | `PowerManagerService`, `DeviceIdleController`, `AppStandbyController` | 策略执行 |
| **系统服务** | `ThermalManagerService`, `BatteryStatsService` | 监控与记录 |
| **硬件抽象层（HAL）** | `IPower`, `IThermal` | 供应商硬件抽象 |
| **内核层** | suspend、cpufreq、cpuidle、EAS | 硬件控制 |

实现上述功能的关键架构决策：

1. **脏位更新循环（Dirty-bit update loop）**：仅重新计算发生变化的部分
2. **多级挂起阻止（Multi-level suspend prevention）**：挂起阻止器 → 唤醒锁 → 用户活动
3. **激进空闲策略（Aggressive idle policies）**：低电耗模式（Doze）与应用待机（App Standby）限制后台工作
4. **每 UID 归属（Per-UID attribution）**：每一毫安电量都归因到负责的应用
5. **协作提示系统（Cooperative hint system）**：ADPF 允许应用和 HAL 在性能方面协作
6. **热反馈回路（Thermal feedback loop）**：在用户感受到发热之前主动进行降频

理解这些机制对于构建节能应用以及任何修改 Android 平台的人来说都至关重要。

### 关键源文件参考

为快速查阅，以下是本章涵盖的最重要源文件：

**框架服务：**

- `frameworks/base/services/core/java/com/android/server/power/PowerManagerService.java`
  -- 中央电源管理策略引擎
- `frameworks/base/services/core/java/com/android/server/power/PowerGroup.java`
  -- 每显示组的唤醒状态管理
- `frameworks/base/services/core/java/com/android/server/power/Notifier.java`
  -- 电源状态广播调度器
- `frameworks/base/services/core/java/com/android/server/power/SuspendBlocker.java`
  -- 低级挂起阻止接口
- `frameworks/base/services/core/java/com/android/server/power/WakeLockLog.java`
  -- 压缩的唤醒锁事件日志
- `frameworks/base/services/core/java/com/android/server/power/ShutdownThread.java`
  -- 设备关机/重启实现
- `frameworks/base/services/core/java/com/android/server/power/WakelockTracer.java`
  -- Android 17 Perfetto 应用唤醒锁数据源（`android.app_wakelocks`）
- `frameworks/base/services/core/java/com/android/server/power/WakelockMapper.java`
  -- Android 17 UID 到唤醒锁归属映射器
- `frameworks/base/services/core/java/com/android/server/power/PowerManagerBatchProxy.java`
  -- Android 17 批量 UID 变更交付至电源服务
- `frameworks/base/services/core/java/com/android/server/power/WakefulnessSessionObserver.java`
  -- 亮屏会话与超时覆盖归属
- `frameworks/base/services/core/java/com/android/server/power/feature/power_flags.aconfig`
  -- 电源服务功能标志（唤醒锁、低电耗、超时）

**低电耗与待机：**

- `frameworks/base/apex/jobscheduler/service/java/com/android/server/DeviceIdleController.java`
  -- 低电耗模式状态机（浅 + 深）
- `frameworks/base/apex/jobscheduler/service/java/com/android/server/usage/AppStandbyController.java`
  -- 应用待机存储桶管理

**省电模式：**

- `frameworks/base/services/core/java/com/android/server/power/batterysaver/BatterySaverController.java`
  -- 省电模式限制执行
- `frameworks/base/services/core/java/com/android/server/power/batterysaver/BatterySaverPolicy.java`
  -- 省电模式策略配置
- `frameworks/base/services/core/java/com/android/server/power/batterysaver/BatterySaverStateMachine.java`
  -- 省电模式激活状态机

**电池统计：**

- `frameworks/base/services/core/java/com/android/server/power/stats/BatteryStatsImpl.java`
  -- 全面的电量归因
- `frameworks/base/services/core/java/com/android/server/power/stats/CpuPowerStatsCollector.java`
  -- 每 UID CPU 功耗跟踪
- `frameworks/base/services/core/java/com/android/server/power/stats/PowerAttributor.java`
  -- 能量归因到 UID

**热管理：**

- `frameworks/base/services/core/java/com/android/server/power/thermal/ThermalManagerService.java`
  -- 框架级热事件调度器

**电源 HAL：**

- `hardware/interfaces/power/aidl/android/hardware/power/IPower.aidl`
  -- 电源 HAL AIDL 接口
- `hardware/interfaces/power/aidl/android/hardware/power/Mode.aidl`
  -- 电源模式枚举
- `hardware/interfaces/power/aidl/android/hardware/power/Boost.aidl`
  -- 电源增强枚举
- `hardware/interfaces/power/aidl/android/hardware/power/IPowerHintSession.aidl`
  -- ADPF 提示会话接口
- `hardware/interfaces/power/aidl/android/hardware/power/SessionHint.aidl`
  -- 提示会话提示类型

**热 HAL：**

- `hardware/interfaces/thermal/aidl/android/hardware/thermal/IThermal.aidl`
  -- 热 HAL AIDL 接口
- `hardware/interfaces/thermal/aidl/android/hardware/thermal/ThrottlingSeverity.aidl`
  -- 降频严重级别
- `hardware/interfaces/thermal/aidl/android/hardware/thermal/TemperatureType.aidl`
  -- 温度传感器类型
- `hardware/interfaces/thermal/aidl/android/hardware/thermal/Temperature.aidl`
  -- 温度数据结构
- `hardware/interfaces/thermal/aidl/android/hardware/thermal/CoolingDevice.aidl`
  -- 冷却设备数据结构
- `hardware/interfaces/thermal/aidl/android/hardware/thermal/CoolingType.aidl`
  -- 冷却设备类型

**公共 API：**

- `frameworks/base/core/java/android/os/PowerManager.java`
  -- 应用面向的电源管理 API

**进程内存守护进程（pmgd，Android 17）：**

- `system/memory/guardian/src/main.rs`
  -- 守护进程入口点及高内存事件决策逻辑
- `system/memory/guardian/src/config.rs`
  -- 供应商 JSON 配置解析（`/vendor/etc/pmgd/config.json`）
- `system/memory/guardian/src/memcg_proc_memory_util.rs`
  -- cgroup v2 `memory.current`/`memory.high`/`memory.stat` 读取器
- `system/memory/guardian/src/watcher.rs`
  -- 基于 inotify + epoll 的 `/sys/fs/cgroup/system` 监控器
- `system/memory/guardian/src/logging.rs`
  -- statsd 原子事件（`MemcgMemoryExceedThresholdEvent`、`MemcgMemoryProcessKillEvent`）
- `system/memory/guardian/src/on_disk_utils.rs`
  -- 每次重启的杀死历史（`/data/misc/pmgd/history.json`）
- `system/memory/guardian/flags.aconfig`
  -- pmgd 功能标志（`memory_guardian_enabled`、`process_kill_enabled`...）
- `system/memory/guardian/pmgd.rc`
  -- init 服务定义

### 架构决策记录

Android 电源管理中有几个值得注意的架构决策：

**ADR-1：为什么使用脏位而不是事件驱动更新？**
脏位机制避免了在多个属性同时变化时执行冗余工作。例如，当插入充电器时，`DIRTY_IS_POWERED`、`DIRTY_BATTERY_STATE`以及可能的`DIRTY_STAY_ON`都会改变。脏位将这些变化合并到一次`updatePowerStateLocked()`调用中，而不是运行三个独立的更新周期。

**ADR-2：为什么将显示唤醒锁和普通唤醒锁的挂起阻止器分开？**
显示和唤醒锁的挂起阻止器服务于不同的目的。即使没有应用持有唤醒锁，显示阻止器也会在屏幕转换或用户活动进行时阻止挂起。而唤醒锁阻止器仅在应用明确请求时阻止挂起。将它们分开可以实现精细控制及调试。

**ADR-3：为什么采用每显示组的电源状态？**
对于可折叠设备和外部显示器，不同显示器可能需要不同的电源状态。折叠设备的内屏可能关闭而外屏处于活动状态。每组的电源状态无需特殊处理即可实现这一点。

**ADR-4：为什么低电耗模式有两个状态机？**
浅度低电耗（Light Doze）无需运动检测即可快速节省电量，适用于短暂的空闲期（例如放入口袋）。深度低电耗（Deep Doze）需要长时间静止空闲，并提供更激进的节能效果。两个独立的状态机允许系统逐步节能：先激活浅度低电耗，当设备真正空闲后才触发深度低电耗。

**ADR-5：为什么使用 ADPF 而不是简单的电源提示？**
简单的电源提示（增强/模式）是粗粒度的。ADPF 的提示会话提供了细粒度、每线程、每帧的性能管理。通过报告目标工作时间和实际工作时间，HAL 可以做出精确的频率调整，而不是全面提升，从而在相同性能水平下实现更好的能效。

---