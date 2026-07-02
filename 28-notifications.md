# 第 28 章：通知系统

Android 通知系统是平台中最复杂的子系统之一。应用中的一次 `notify()` 调用会触发一连串操作：权限检查、频道查找、信号提取、排序、「勿扰模式」过滤、监听器分发，最后在 SystemUI 中进行 UI 渲染。在 Android 17 中，核心服务 `NotificationManagerService.java` 单独就超过 16,500 行代码，并与 70 多个辅助类协调工作。本章将从公开 API 出发，追踪通知从「服务器端管道（server-side pipeline）」、「排序引擎（ranking engine）」、「注意力效果（attention effects）」到「SystemUI 阴影（SystemUI shade）」的完整生命周期，最后介绍 Android 17 新增的通知表面：「丰富持续通知（rich ongoing notifications）」、「系统管理通知规则与情境模式（system-managed notification rules and contextual modes）」、「礼貌通知（polite notifications）」以及「AI 摘要（AI summarization）」。

---
## 28.1 通知架构

### 28.1.1 高层概述

Android 的通知子系统跨越四个不同层级：

```
Applications
    |
    v
NotificationManager (android.app.NotificationManager)      <-- public SDK API
    |  (Binder IPC)
    v
NotificationManagerService (system_server)                  <-- policy engine
    |
    +---> RankingHelper           (signal extraction & sort)
    +---> PreferencesHelper       (channels, groups, per-app prefs)
    +---> ZenModeHelper           (Do Not Disturb)
    +---> NotificationAttentionHelper  (sound, vibration, LED)
    +---> GroupHelper             (auto-grouping)
    +---> SnoozeHelper            (timed snooze)
    +---> ShortcutHelper          (conversation shortcuts)
    +---> NotificationListeners   (listener dispatch)
    +---> NotificationAssistants  (NAS adjustments)
    |
    v
SystemUI (notification shade, heads-up, bubbles, status bar icons)
```

连接应用与服务的 Binder 接口定义为 `INotificationManager.aidl`。从 `NotificationManager` 发出的每一次 `notify()` 和 `cancel()` 调用都通过 Binder 进入 `system_server`，并在其中运行 `NotificationManagerService`。

源文件：

| 组件 | 路径 |
|-----------|------|
| `NotificationManager` | `frameworks/base/core/java/android/app/NotificationManager.java` |
| `INotificationManager` | `frameworks/base/core/java/android/app/INotificationManager.aidl` |
| `NotificationManagerService` | `frameworks/base/services/core/java/com/android/server/notification/NotificationManagerService.java` |
| `Notification` | `frameworks/base/core/java/android/app/Notification.java` |
| `NotificationChannel` | `frameworks/base/core/java/android/app/NotificationChannel.java` |
| `StatusBarNotification` | `frameworks/base/core/java/android/service/notification/StatusBarNotification.java` |

### 28.1.2 Notification 对象

`Notification` 对象是核心数据结构。它包含：

- **小图标**（必需）—— 显示在状态栏和通知栏头中。
- **内容标题和文本**—— 主要的文本内容。
- **通道 ID**（自 API 26 起必需）—— 控制行为的通道。
- **PendingIntent**—— 点击操作（`contentIntent`）以及可选的 `deleteIntent`。
- **操作（Actions）**—— 最多三个按钮（包括内联回复）。
- **样式（Style）**—— 可以是 `BigTextStyle`、`BigPictureStyle`、`InboxStyle`、`MessagingStyle`、`MediaStyle`、`CallStyle`、`DecoratedCustomViewStyle` 或 `DecoratedMediaCustomViewStyle` 之一。
- **附加数据（Extras）**—— 一个 `Bundle`，用于存放任意键值对。
- **BubbleMetadata**—— 气泡展示的可选元数据。
- **标志（Flags）**—— 位标志，如 `FLAG_FOREGROUND_SERVICE`、`FLAG_AUTO_CANCEL`、`FLAG_GROUP_SUMMARY`、`FLAG_BUBBLE`、`FLAG_ONGOING_EVENT`、`FLAG_NO_CLEAR`。

### 28.1.3 关键常量与限制

来自 `NotificationManagerService`：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   NotificationManagerService.java (lines 493-494)
static final int MAX_PACKAGE_NOTIFICATIONS = 50;
static final float DEFAULT_MAX_NOTIFICATION_ENQUEUE_RATE = 5f;
```

单个包最多可拥有 50 条活跃通知。入队速率限制为每秒 5 条通知，以防止泛滥。

`PreferencesHelper` 实施的其他限制：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   PreferencesHelper.java (lines 133-135)
static final int NOTIFICATION_CHANNEL_COUNT_LIMIT = 5000;
static final int NOTIFICATION_CHANNEL_GROUP_COUNT_LIMIT = 6000;
```

### 28.1.4 架构图

```mermaid
graph TB
    subgraph "Application Process"
        APP[App Code]
        NM[NotificationManager]
    end

    subgraph "system_server"
        NMS[NotificationManagerService]
        RH[RankingHelper]
        PH[PreferencesHelper]
        ZMH[ZenModeHelper]
        NAH[NotificationAttentionHelper]
        GH[GroupHelper]
        SH[SnoozeHelper]
        NL[NotificationListeners]
        NA[NotificationAssistants]
    end

    subgraph "SystemUI Process"
        SHADE[Notification Shade]
        HU[Heads-Up Display]
        BUBBLES[Bubble Controller]
        SBI[Status Bar Icons]
    end

    APP -->|"notify()"| NM
    NM -->|"Binder IPC"| NMS
    NMS --> RH
    NMS --> PH
    NMS --> ZMH
    NMS --> NAH
    NMS --> GH
    NMS --> SH
    NMS --> NL
    NMS --> NA
    NL -->|"onNotificationPosted()"| SHADE
    NL -->|"onNotificationPosted()"| HU
    NL -->|"onNotificationPosted()"| BUBBLES
    NL -->|"onNotificationPosted()"| SBI
```

### 28.1.5 线程模型

`NotificationManagerService` 使用专用工作线程处理大多数操作。来自应用的 Binder 调用到达 Binder 线程池，但实际处理会被投递到处理程序线程：

```java
// NotificationManagerService.java (lines 500-506)
// message codes
static final int MESSAGE_DURATION_REACHED = 2;
static final int MESSAGE_SEND_RANKING_UPDATE = 4;
static final int MESSAGE_LISTENER_HINTS_CHANGED = 5;
static final int MESSAGE_LISTENER_NOTIFICATION_FILTER_CHANGED = 6;
static final int MESSAGE_FINISH_TOKEN_TIMEOUT = 7;
static final int MESSAGE_ON_PACKAGE_CHANGED = 8;
```

此外，还有一个独立的排序线程：

```java
// NotificationManagerService.java (lines 511-512)
// ranking thread messages
private static final int MESSAGE_RECONSIDER_RANKING = 1000;
private static final int MESSAGE_RANKING_SORT = 1001;
```

关键的同步原语是 `mNotificationLock`：

```java
// All reads/writes to mNotificationList, mNotificationsByKey, mSummaryByGroupKey,
// and mEnqueuedNotifications must hold mNotificationLock.
```

### 28.1.6 信号提取器管道

排序管道由一系列 `NotificationSignalExtractor` 实现驱动，这些实现通过 XML 配置并通过反射加载：

```xml
<!-- frameworks/base/core/res/res/values/config.xml (line 3845) -->
<string-array name="config_notificationSignalExtractors">
    <item>com.android.server.notification.NotificationChannelExtractor</item>
    <item>com.android.server.notification.NotificationAdjustmentExtractor</item>
    <item>com.android.server.notification.BubbleExtractor</item>
    <item>com.android.server.notification.ValidateNotificationPeople</item>
    <item>com.android.server.notification.PriorityExtractor</item>
    <item>com.android.server.notification.ZenModeExtractor</item>
    <item>com.android.server.notification.ImportanceExtractor</item>
    <item>com.android.server.notification.VisibilityExtractor</item>
    <item>com.android.server.notification.BadgeExtractor</item>
    <item>com.android.server.notification.CriticalNotificationExtractor</item>
</string-array>
```

接口非常精简：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   NotificationSignalExtractor.java
public interface NotificationSignalExtractor {
    public void initialize(Context context, NotificationUsageStats usageStats);
    public RankingReconsideration process(NotificationRecord notification);
    void setConfig(RankingConfig config);
    void setZenHelper(ZenModeHelper helper);
}
```

每个提取器按顺序对每条通知执行。如果提取器返回非空的 `RankingReconsideration`，则会被投递到排序线程进行延迟重新评估（由 `ValidateNotificationPeople` 用于异步联系人查询）。

```mermaid
graph LR
    NR[NotificationRecord] --> E1[ChannelExtractor]
    E1 --> E2[AdjustmentExtractor]
    E2 --> E3[BubbleExtractor]
    E3 --> E4[ValidateNotificationPeople]
    E4 --> E5[PriorityExtractor]
    E5 --> E6[ZenModeExtractor]
    E6 --> E7[ImportanceExtractor]
    E7 --> E8[VisibilityExtractor]
    E8 --> E9[BadgeExtractor]
    E9 --> E10[CriticalNotificationExtractor]
    E10 --> SORTED[Sorted NotificationList]
```

### 28.1.7 NotificationRecord

`NotificationRecord` 是 `StatusBarNotification` 的服务端包装器。它保存了信号提取器产生的所有中间状态：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   NotificationRecord.java (lines 108-248, summarized)
public final class NotificationRecord {
    private final StatusBarNotification sbn;
    private float mContactAffinity;
    private boolean mIntercept;          // suppressed by DND
    private long mRankingTimeMs;
    private int mImportance;
    private int mSystemImportance;
    private int mAssistantImportance;
    private float mRankingScore;
    private int mCriticality;
    private NotificationChannel mChannel;
    private ShortcutInfo mShortcutInfo;
    private boolean mAllowBubble;
    private boolean mShowBadge;
    private int mSuppressedVisualEffects;
    private ArrayList<Notification.Action> mSystemGeneratedSmartActions;
    private ArrayList<CharSequence> mSmartReplies;
    private int mUserSentiment;
    private boolean mIsInterruptive;
    // ... many more fields
}
```

该类的 Javadoc 说明了关键的线程规则：

> 除非代码在 `NotificationManagerService.mNotificationLock` 上同步，否则不应修改这些对象；任何修改之后都应立即对该列表进行排序。

---
## 28.2 NotificationManagerService：入队（Enqueue）、发布（Post）、取消（Cancel）

### 28.2.1 通知生命周期概述

通知在服务端经历三个截然不同的阶段：

1. **入队（Enqueue）** ——验证、渠道查找、速率限制、创建 `NotificationRecord`。
2. **发布（Post）** ——信号提取、排序、注意效果、监听器分发。
3. **取消（Cancel）** ——从列表中移除、通知监听器、历史归档。

```mermaid
sequenceDiagram
    participant App
    participant NM as NotificationManager
    participant NMS as NotificationManagerService
    participant ENQ as EnqueueNotificationRunnable
    participant POST as PostNotificationRunnable
    participant Listeners as NotificationListeners
    participant SysUI as SystemUI

    App->>NM: notify(id, notification)
    NM->>NMS: enqueueNotificationWithTag() [Binder]
    NMS->>NMS: enqueueNotificationInternal()
    Note over NMS: Permission check, channel lookup,<br/>rate limit, fix notification
    NMS->>NMS: Create NotificationRecord
    NMS->>ENQ: post to handler thread
    ENQ->>ENQ: Check snooze state
    ENQ->>ENQ: Handle grouped notifications
    ENQ->>ENQ: Add to mEnqueuedNotifications
    ENQ->>POST: post to handler (or delay 200ms for NAS)
    POST->>POST: Check if app banned or blocked
    POST->>POST: Add to mNotificationList
    POST->>POST: extractSignals() + sort()
    POST->>POST: buzzBeepBlink() for attention
    POST->>Listeners: notifyListenersPostedAndLogLocked()
    Listeners->>SysUI: onNotificationPosted()
```

### 28.2.2 阶段 1：入队

Binder 调用的入口是内部的 `INotificationManager.Stub`：

```java
// NotificationManagerService.java (line 4616)
public void enqueueNotificationWithTag(String pkg, String opPkg, String tag,
        int id, Notification notification, int userId) throws RemoteException {
    enqueueNotificationInternal(pkg, opPkg, Binder.getCallingUid(),
            Binder.getCallingPid(), tag, id, notification, userId,
            /* byForegroundService= */ false, /* isAppProvided= */ true);
}
```

私有方法 `enqueueNotificationInternal()`（起始行 9346）执行以下步骤：

**步骤 1 ——验证：**
```java
if (pkg == null || notification == null) {
    throw new IllegalArgumentException("null not allowed: pkg=" + pkg
            + " id=" + id + " notification=" + notification);
}
```

**步骤 2 ——用户解析：**
```java
final int userId = ActivityManager.handleIncomingUser(callingPid,
        callingUid, incomingUserId, true, false, "enqueueNotification", pkg);
```

**步骤 3 ——UID 解析与安全检查：**
```java
notificationUid = resolveNotificationUid(opPkg, pkg, callingUid, userId);
if (notificationUid == INVALID_UID) {
    throw new SecurityException("Caller " + opPkg + ":" + callingUid
            + " trying to post for invalid pkg " + pkg);
}
```

**步骤 4 ——前台服务策略检查：**
```java
final ServiceNotificationPolicy policy = mAmi.applyForegroundServiceNotification(
        notification, tag, id, pkg, userId);
```

**步骤 5 ——修正通知：**
`fixNotification()` 方法通过以下方式清理通知：

- 移除无效操作。
- 强制最大文本长度。
- 为前台服务通知设置 `FLAG_NO_CLEAR` 标志。
- 确保通知具有有效的渠道 ID。

**步骤 6 ——渠道查找：**
```java
// getNotificationChannelRestoreDeleted() is defined at line 9571; it is
// called from enqueueNotificationInternal() around line 9447.
final NotificationChannel channel = getNotificationChannelRestoreDeleted(
        pkg, callingUid, notificationUid, channelId, shortcutId);
if (channel == null) {
    // ... toast warning, return false
}
```

**步骤 7 ——创建 NotificationRecord：**
```java
final NotificationRecord r = new NotificationRecord(getContext(), n, channel);
r.setIsAppImportanceLocked(mPermissionHelper.isPermissionUserSet(pkg, userId));
r.setPostSilently(postSilently);
r.setFlagBubbleRemoved(false);
r.setPkgAllowedAsConvo(mMsgPkgsAllowedAsConvos.contains(pkg));
```

**步骤 8 ——前台服务重要度下限：**
如果通知属于前台服务或用户启动的任务，且渠道重要度为 MIN 或 NONE，则提升至 LOW：

```java
if (notification.isFgsOrUij()) {
    if (r.getImportance() == IMPORTANCE_MIN || r.getImportance() == IMPORTANCE_NONE) {
        channel.setImportance(IMPORTANCE_LOW);
        r.setSystemImportance(IMPORTANCE_LOW);
    }
}
```

**步骤 9 ——获取唤醒锁并调度 EnqueueNotificationRunnable：**
```java
PostNotificationTracker tracker = acquireWakeLockForPost(pkg, callingUid);
```

唤醒锁超时时间为 30 秒（`POST_WAKE_LOCK_TIMEOUT`），确保设备保持唤醒足够长的时间以完成发布。

### 28.2.3 EnqueueNotificationRunnable

来源：`NotificationManagerService.java`，第 10715 行。

此 runnable 在 handler 线程中执行，持有 `mNotificationLock`：

```java
protected class EnqueueNotificationRunnable implements Runnable {
    private final NotificationRecord r;
    private final int userId;
    // ...
```

关键操作：

1. **贪睡检查** ——如果通知键之前已被贪睡且贪睡定时器尚未到期，则立即重新贪睡：
   ```java
   final long snoozeAt = mSnoozeHelper.getSnoozeTimeForUnpostedNotification(
           r.getUser().getIdentifier(), r.getSbn().getPackageName(), r.getSbn().getKey());
   if (snoozeAt > currentTime) {
       (new SnoozeNotificationRunnable(r.getSbn().getKey(),
               snoozeAt - currentTime, null)).snoozeLocked(r);
       return false;
   }
   ```

2. **从现有记录复制排序信息** ——如果是现有通知的更新，则保留排序信息：
   ```java
   NotificationRecord old = mNotificationsByKey.get(n.getKey());
   if (old != null) {
       r.copyRankingInformation(old);
   }
   ```

3. **添加到入队列表：**
   ```java
   mEnqueuedNotifications.add(r);
   mTtlHelper.scheduleTimeoutLocked(r, SystemClock.elapsedRealtime());
   ```

4. **气泡标志更新：**
   ```java
   updateNotificationBubbleFlags(r, isAppForeground);
   ```

5. **分组处理：**
   ```java
   handleGroupedNotificationLocked(r, old, callingUid, callingPid);
   ```

6. **分发至 PostNotificationRunnable**，如果通知助手服务（NAS）已启用，则立即分发或延迟 200 毫秒：
   ```java
   if (mAssistants.isEnabled()) {
       mAssistants.onNotificationEnqueuedLocked(r);
       mHandler.postDelayed(
               new PostNotificationRunnable(r.getKey(), ...),
               DELAY_FOR_ASSISTANT_TIME);   // 200ms
   } else {
       mHandler.post(new PostNotificationRunnable(r.getKey(), ...));
   }
   ```

### 28.2.4 PostNotificationRunnable

来源：`NotificationManagerService.java`，第 10885 行。

此处使通知变为可见。在 `mNotificationLock` 下：

**步骤 1 ——查找入队记录：**
```java
NotificationRecord r = findNotificationByListLocked(mEnqueuedNotifications, key);
if (r == null) {
    Slog.i(TAG, "Cannot find enqueued record for key: " + key);
    return false;
}
```

**步骤 2 ——阻止检查：**
```java
if (!(notification.isMediaNotification() || isCallNotificationAndCorrectStyle)
        && (appBanned || isRecordBlockedLocked(r))) {
    mUsageStats.registerBlocked(r);
    return false;
}
```
媒体和通话样式的通知绕过阻止检查。如果应用的通知被禁用或渠道被阻止，则所有其他通知都会被抑制。

**步骤 3 ——添加到主通知列表：**
```java
int index = indexOfNotificationLocked(n.getKey());
if (index < 0) {
    mNotificationList.add(r);           // new notification
    mUsageStats.registerPostedByApp(r);
} else {
    old = mNotificationList.get(index);  // update existing
    mNotificationList.set(index, r);
    mUsageStats.registerUpdatedByApp(r, old);
}
mNotificationsByKey.put(n.getKey(), r);
```

**步骤 4 ——自动分组：**
`GroupHelper.onNotificationPosted()` 方法决定是否自动分组：
```java
boolean willBeAutogrouped = mGroupHelper.onNotificationPosted(
        r, hasAutoGroupSummaryLocked(r));
if (willBeAutogrouped) {
    addAutogroupKeyLocked(key, autogroupName, /*requestSort=*/false);
}
```

**步骤 5 ——信号提取与排序：**
```java
mRankingHelper.extractSignals(r);
mRankingHelper.sort(mNotificationList);
```

**步骤 6 ——注意效果（嗡嗡声-哔哔声-闪烁）：**
```java
buzzBeepBlinkLoggingCode = mAttentionHelper.buzzBeepBlinkLocked(r,
        new NotificationAttentionHelper.Signals(
                mUserProfiles.isCurrentProfile(r.getUserId()),
                mListenerHints));
```

**步骤 7 ——监听器分发：**
```java
if (notification.getSmallIcon() != null) {
    notifyListenersPostedAndLogLocked(r, old, mTracker, maybeReport);
    posted = true;
} else {
    Slog.e(TAG, "Not posting notification without small icon: " + notification);
}
```

通知*必须*有一个小图标才能发布。如果没有，则在此阶段被拒绝。

**步骤 8 ——清理入队列表：**
```java
for (int i = 0; i < N; i++) {
    final NotificationRecord enqueued = mEnqueuedNotifications.get(i);
    if (Objects.equals(key, enqueued.getKey())) {
        mEnqueuedNotifications.remove(i);
        break;
    }
}
```

### 28.2.5 阶段 3：取消

取消可能来自多种来源：

| 取消原因 | 常量 | 触发条件 |
|----------|------|----------|
| `REASON_CLICK` | 1 | 用户点击通知 |
| `REASON_CANCEL` | 2 | 用户滑动关闭 |
| `REASON_CANCEL_ALL` | 3 | 用户点击“清除所有” |
| `REASON_APP_CANCEL` | 8 | 应用调用 `cancel()` |
| `REASON_APP_CANCEL_ALL` | 9 | 应用调用 `cancelAll()` |
| `REASON_LISTENER_CANCEL` | 10 | `NotificationListenerService.cancelNotification()` |
| `REASON_PACKAGE_BANNED` | 7 | 包的通知被禁用 |
| `REASON_CHANNEL_BANNED` | 17 | 渠道重要度设置为 NONE |
| `REASON_SNOOZED` | 18 | 用户贪睡通知 |
| `REASON_TIMEOUT` | 19 | TTL 到期（默认 3 天） |
| `REASON_GROUP_OPTIMIZATION` | 13 | 通知重新分组 |

（取消原因常量定义在 `frameworks/base/core/java/android/service/notification/NotificationListenerService.java` 的第 234-291 行。完整表格见第 28.17 节。）

取消路径在 handler 线程内 `CancelNotificationRunnable`（第 10530 行）中运行，由各个 `cancelNotification()` 入口点调度。一个有代表性的入口是公共 Binder 方法：

```java
// NotificationManagerService.java (line 8890)
public void cancelNotification(String pkg, String opPkg, int callingUid,
        int callingPid, String tag, int id, int userId) {
    // ... cancelNotificationLocked(...) under mNotificationLock
}
```

私有方法 `cancelNotificationLocked()`（第 12037 行）执行：

1. **发送删除 Intent**，如果通知具有 `deleteIntent`：
   ```java
   if (sendDelete) {
       sendDeleteIntent(r.getNotification().deleteIntent, r.getSbn().getPackageName());
   }
   ```

2. **通知监听器**移除通知：
   ```java
   mListeners.notifyRemovedLocked(r, reason, r.getStats());
   ```

3. **通知 GroupHelper**可能取消分组：
   ```java
   mGroupHelper.onNotificationRemoved(r, mNotificationList, sendDelete);
   ```

4. **清除注意效果：**
   ```java
   mAttentionHelper.clearEffectsLocked(canceledKey);
   ```

5. **更新组摘要跟踪：**
   ```java
   if (groupSummary != null && groupSummary.getKey().equals(canceledKey)) {
       mSummaryByGroupKey.remove(groupKey);
   }
   ```

6. **归档历史：**
   ```java
   if (reason != REASON_CHANNEL_REMOVED) {
       mArchive.record(getSbnForArchive(r, reason), reason);
   }
   ```

### 28.2.6 TTL 与通知超时

通知默认具有 3 天的生存时间：

```java
// NotificationManagerService.java (line 682)
static final long NOTIFICATION_TTL = Duration.ofDays(3).toMillis();
```

在发布时超过 14 天的通知将被拒绝：

```java
// NotificationManagerService.java (line 684)
static final long NOTIFICATION_MAX_AGE_AT_POST = Duration.ofDays(14).toMillis();
```

`TimeToLiveHelper` 类调度一个闹钟，以便在每条通知的 TTL 到期后将其取消。这可以防止僵尸通知无限期地残留。

### 28.2.7 速率限制

该服务对每个包强制执行速率限制，以防止通知风暴：

```java
static final float DEFAULT_MAX_NOTIFICATION_ENQUEUE_RATE = 5f;
```

Toast 发布的速率限制更为严格：

```java
// NotificationManagerService.java (lines 559-563)
private static final MultiRateLimiter.RateLimit[] TOAST_RATE_LIMITS = {
    MultiRateLimiter.RateLimit.create(3, Duration.ofSeconds(20)),
    MultiRateLimiter.RateLimit.create(5, Duration.ofSeconds(42)),
    MultiRateLimiter.RateLimit.create(6, Duration.ofSeconds(68)),
};
```

### 28.2.8 完整发布流程示意图

```mermaid
flowchart TD
    A[App calls notify] --> B[enqueueNotificationInternal]
    B --> C{pkg == null?}
    C -->|Yes| D[throw IllegalArgumentException]
    C -->|No| E[Resolve userId and UID]
    E --> F[Apply FGS notification policy]
    F --> G[fixNotification]
    G --> H[Look up NotificationChannel]
    H --> I{Channel found?}
    I -->|No| J[Show developer warning toast, return]
    I -->|Yes| K[Create NotificationRecord]
    K --> L[Acquire wake lock]
    L --> M[Post EnqueueNotificationRunnable]
    M --> N{Snoozed?}
    N -->|Yes| O[Re-snooze, return]
    N -->|No| P[Copy ranking from old record]
    P --> Q[Add to mEnqueuedNotifications]
    Q --> R[Handle grouped notifications]
    R --> S{NAS enabled?}
    S -->|Yes| T[Notify NAS, delay 200ms]
    S -->|No| U[Post immediately]
    T --> V[PostNotificationRunnable]
    U --> V
    V --> W{App banned or channel blocked?}
    W -->|Yes| X[Register blocked, return]
    W -->|No| Y[Add/update in mNotificationList]
    Y --> Z[extractSignals + sort]
    Z --> AA[buzzBeepBlink attention effects]
    AA --> AB{Has small icon?}
    AB -->|No| AC[Log error, return]
    AB -->|Yes| AD[notifyListenersPosted]
    AD --> AE[Remove from mEnqueuedNotifications]
    AE --> AF[Release wake lock]
```

---
## 28.3 通知渠道与分组

### 28.3.1 渠道简介

从 Android 8.0（API 26）开始，每条通知都必须归属到一个 `NotificationChannel`。渠道让用户可以精细控制通知的行为——每项渠道均可独立配置重要性、声音、振动、指示灯以及角标可见性。渠道一旦创建，其行为设置就归用户所有：应用无法通过编程方式修改这些设置。

来源：
`frameworks/base/core/java/android/app/NotificationChannel.java`

### 28.3.2 渠道属性

`NotificationChannel` 具有以下关键属性：

| 属性 | 方法 | 描述 |
|------|------|------|
| ID | `getId()` | 不可变的字符串标识符 |
| 名称 | `getName()` | 用户可见的名称 |
| 描述 | `getDescription()` | 用户可见的描述 |
| 重要性 | `getImportance()` | 控制中断级别 |
| 声音 | `getSound()` | 自定义通知声音 URI |
| 振动模式 | `getVibrationPattern()` | 自定义振动 |
| 指示灯颜色 | `getLightColor()` | LED 灯颜色 |
| 显示角标 | `canShowBadge()` | 应用图标角标 |
| 绕过免打扰 | `canBypassDnd()` | 覆盖「勿扰」模式 |
| 锁屏可见性 | `getLockscreenVisibility()` | 公开/私密/秘密 |
| 会话 ID | `getConversationId()` | 链接到父渠道以支持会话 |
| 气泡偏好 | `getAllowBubbles()` | 是否允许气泡 |

### 28.3.3 重要性级别

重要性是最关键的属性：

| 级别 | 常量 | 值 | 行为 |
|------|------|----|------|
| 无 | `IMPORTANCE_NONE` | 0 | 阻止——不显示在任何位置 |
| 最低 | `IMPORTANCE_MIN` | 1 | 静默，无状态栏图标 |
| 低 | `IMPORTANCE_LOW` | 2 | 静默，在通知抽屉中显示 |
| 默认 | `IMPORTANCE_DEFAULT` | 3 | 发出声音 |
| 高 | `IMPORTANCE_HIGH` | 4 | 发出声音，横幅显示 |
| 最高 | `IMPORTANCE_MAX` | 5 | 紧急，允许全屏 intent |

### 28.3.4 渠道分组

`NotificationChannelGroup` 让应用可以将相关渠道组织在一起。用户可以独立阻止每个分组，从而阻止分组内的所有渠道。

```java
// App code
NotificationChannelGroup group = new NotificationChannelGroup(
        "social", "Social Notifications");
notificationManager.createNotificationChannelGroup(group);

NotificationChannel channel = new NotificationChannel(
        "chat", "Chat Messages", NotificationManager.IMPORTANCE_HIGH);
channel.setGroup("social");
notificationManager.createNotificationChannel(channel);
```

### 28.3.5 系统保留渠道

`NotificationChannel.SYSTEM_RESERVED_IDS` 列表阻止应用创建系统为其自动分类包所保留的 ID 的渠道。尝试使用保留 ID 创建渠道会被静默忽略。

```java
// frameworks/base/core/java/android/app/NotificationChannel.java (lines 93-115)
public static final String PROMOTIONS_ID = "android.app.promotions";
public static final String SOCIAL_MEDIA_ID = "android.app.social";
public static final String NEWS_ID = "android.app.news";
public static final String RECS_ID = "android.app.recs";

public static final ArrayList<String> SYSTEM_RESERVED_IDS = new ArrayList<>(
        List.of(NEWS_ID, SOCIAL_MEDIA_ID, PROMOTIONS_ID, RECS_ID));
```

### 28.3.6 渠道存储：PreferencesHelper

服务端渠道管理位于 `PreferencesHelper` 中：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   PreferencesHelper.java (line 128)
public class PreferencesHelper implements RankingConfig {
    private static final String TAG = "NotificationPrefHelper";
    private final int XML_VERSION;
    static final int NOTIFICATION_CHANNEL_COUNT_LIMIT = 5000;
    static final int NOTIFICATION_CHANNEL_GROUP_COUNT_LIMIT = 6000;
    private static final int NOTIFICATION_CHANNEL_DELETION_RETENTION_DAYS = 30;
    // ...
}
```

渠道偏好被序列化为 XML 并按用户存储。当渠道被删除时，会保留（软删除）30 天，以便在应用重新创建该渠道时保留用户设置。

### 28.3.7 NotificationChannelExtractor

流水线中的第一个提取器是 `NotificationChannelExtractor`。它从 `PreferencesHelper` 中查找渠道并将其附加到 `NotificationRecord` 上：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   NotificationChannelExtractor.java
public class NotificationChannelExtractor implements NotificationSignalExtractor {
    // Sets r.mChannel from PreferencesHelper lookup
}
```

此提取器必须最先运行，因为后续所有提取器都依赖渠道属性（重要性、DND 绕过、可见性等）。

### 28.3.8 分类渠道

Android 16 引入了自动分类渠道，用于按类型对通知进行分组，Android 17 则保持了第 28.3.5 节中列出的四个保留渠道 ID：

```java
// frameworks/base/core/java/android/app/NotificationChannel.java (lines 93-111)
public static final String PROMOTIONS_ID = "android.app.promotions";
public static final String SOCIAL_MEDIA_ID = "android.app.social";
public static final String NEWS_ID = "android.app.news";
public static final String RECS_ID = "android.app.recs";
```

当通知助手服务通过 `Adjustment.KEY_TYPE` 调整（例如将通知分类为新闻或促销）时，系统会将该类型映射到这些保留渠道之一（参见 `NotificationChannel.java` 中 `getClassificationType()` 方法，大约在第 1614-1618 行），以实现更一致的用户控制。应用无法使用这些 ID 创建渠道，因此分类包始终属于系统。Android 17 还增加了反向的 `Adjustment.KEY_UNCLASSIFY` 键，以便助手在判断分类错误时可以将通知从分类包中拉出。

### 28.3.9 渠道生命周期图

```mermaid
stateDiagram-v2
    [*] --> Created: App calls createNotificationChannel
    Created --> Active: Notification posted on this channel
    Active --> UserModified: User changes settings in System Settings
    UserModified --> Active: New notification uses modified settings
    Active --> Deleted: App calls deleteNotificationChannel
    Deleted --> SoftDeleted: Retained for 30 days
    SoftDeleted --> Restored: App recreates with same ID
    SoftDeleted --> Purged: 30 days elapsed
    Restored --> Active
    Active --> Blocked: User sets importance to NONE
    Blocked --> Active: User re-enables
    UserModified --> Blocked: User sets importance to NONE
```

---
## 28.4 通知排序（Notification Ranking）

### 28.4.1 概述

通知排序决定了通知在通知栏中的显示顺序以及哪些通知可以打扰用户。排序管道（pipeline）包含两个阶段：

1. **信号提取（Signal extraction）**——每个 `NotificationSignalExtractor` 将信号写入 `NotificationRecord`。
2. **排序（Sorting）**——比较器（comparator）利用这些信号生成最终排序。

源代码：`frameworks/base/services/core/java/com/android/server/notification/RankingHelper.java`

### 28.4.2 RankingHelper：编排器（Orchestrator）

```java
// RankingHelper.java (line 37)
public class RankingHelper {
    private final NotificationSignalExtractor[] mSignalExtractors;
    private final Comparator mPreliminaryComparator;
    private final GlobalSortKeyComparator mFinalComparator = new GlobalSortKeyComparator();
```

`extractSignals()` 方法按顺序运行每个提取器（extractor）：

```java
// RankingHelper.java (line 100)
public void extractSignals(NotificationRecord r) {
    final int N = mSignalExtractors.length;
    for (int i = 0; i < N; i++) {
        NotificationSignalExtractor extractor = mSignalExtractors[i];
        try {
            RankingReconsideration recon = extractor.process(r);
            if (recon != null) {
                mRankingHandler.requestReconsideration(recon);
            }
        } catch (Throwable t) {
            Slog.w(TAG, "NotificationSignalExtractor failed.", t);
        }
    }
}
```

`sort()` 方法执行两次排序：

```java
// RankingHelper.java (line 115)
public void sort(ArrayList<NotificationRecord> notificationList) {
    // Pass 1: Preliminary sort by ranking time
    notificationList.sort(mPreliminaryComparator);

    // Pass 2: Assign global sort keys with group awareness
    for (int i = 0; i < N; i++) {
        record.setAuthoritativeRank(i);
        // Nominate group proxies (prefer children over summaries)
    }

    // Global sort key format:
    //   is_recently_intrusive:group_rank:is_group_summary:group_sort_key:rank
}
```

### 28.4.3 NotificationTimeComparator

初级比较器按排序时间（最新优先）排序：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   NotificationTimeComparator.java
public class NotificationTimeComparator implements Comparator<NotificationRecord> {
    @Override
    public int compare(NotificationRecord left, NotificationRecord right) {
        return -1 * Long.compare(left.getRankingTimeMs(), right.getRankingTimeMs());
    }
}
```

### 28.4.4 全局排序键（Global Sort Key）

在初级排序之后，`RankingHelper.sort()` 为每个通知分配一个全局排序键。该键编码了多个维度：

```
is_recently_intrusive : group_rank : is_group_summary : group_sort_key : rank
```

这种多层键确保：

- 最近被打扰的通知显示在顶部。
- 被分组（grouped）的通知保持在一起。
- 在组内，摘要（summary）显示在子通知之前。
- 在子通知内，遵循开发者提供的排序键。

### 28.4.5 提取器详解

#### NotificationChannelExtractor
从 `PreferencesHelper` 解析出 `NotificationChannel` 并设置到记录中。所有下游提取器都依赖于此。

#### NotificationAdjustmentExtractor
应用来自通知助手服务（Notification Assistant Service，NAS）的调整。调整可以修改重要性、人员引用、智能操作、智能回复和分类类型。

```java
// Adjustment keys allowed by default (NotificationManagerService.java, line 530)
static final String[] DEFAULT_ALLOWED_ADJUSTMENTS = new String[] {
    Adjustment.KEY_PEOPLE,
    Adjustment.KEY_SNOOZE_CRITERIA,
    Adjustment.KEY_USER_SENTIMENT,
    Adjustment.KEY_CONTEXTUAL_ACTIONS,
    Adjustment.KEY_TEXT_REPLIES,
    Adjustment.KEY_IMPORTANCE,
    Adjustment.KEY_IMPORTANCE_PROPOSAL,
    Adjustment.KEY_SENSITIVE_CONTENT,
    Adjustment.KEY_RANKING_SCORE,
    Adjustment.KEY_NOT_CONVERSATION,
    Adjustment.KEY_TYPE,
    Adjustment.KEY_SUMMARIZATION,
    KEY_NOTIFICATION_RULES   // new in Android 17
};
```

助手可能发出的完整调整键集合声明在 `frameworks/base/core/java/android/service/notification/Adjustment.java` 中。Android 17 在此基础上扩展了许多：`KEY_GROUP_KEY`（重新分配通知的组）、`KEY_UNCLASSIFY`（撤销分类）、`KEY_DYNAMIC_BUNDLE`（将通知放入动态捆绑包），以及上下文模式键 `KEY_NOTIFICATION_RULES`、`KEY_SOUND`、`KEY_LIGHT`、`KEY_HIGHLIGHT`、`KEY_MODE_BREAKTHROUGH_LIST` 和 `KEY_BREAKTHROUGH_ALL_MODES`。上下文键受 `nm_contextual_display_launch` 标志保护，在第 28.21 节中介绍。

#### BubbleExtractor
判断通知是否可以气泡（bubble）形式展示。要求：

- 设备支持气泡（`config_supportsBubble`）。
- 非低 RAM 设备。
- 通知为会话（conversation）类型。
- 具有有效的 `ShortcutInfo`。
- 非前台服务或用户发起的作业通知。
- 用户在全局和每个应用中均启用了气泡。

```java
// BubbleExtractor.java (line 86)
boolean notifCanPresentAsBubble = canPresentAsBubble(record)
        && !mActivityManager.isLowRamDevice()
        && record.isConversation()
        && record.getShortcutInfo() != null
        && !record.getNotification().isFgsOrUij();
```

#### ValidateNotificationPeople
根据联系人数据库解析人员引用（URI、电话号码、电子邮件地址）。在记录上设置 `contactAffinity`：

```java
// ValidateNotificationPeople.java (lines 83-95)
static final float NONE = 0f;
static final float VALID_CONTACT = 0.5f;
static final float STARRED_CONTACT = 1f;
```

该提取器可以返回一个 `RankingReconsideration` 用于异步联系人解析，查找完成后会重新排序通知。

#### PriorityExtractor
根据频道配置设置包优先级。

#### ZenModeExtractor
咨询 `ZenModeHelper.shouldIntercept()` 以确定通知是否应被 DND 抑制。在记录上设置 `mIntercept` 和 `mSuppressedVisualEffects`。

#### ImportanceExtractor
调用 `record.calculateImportance()`，该方法从频道重要性、系统重要性覆盖值和助手重要性中解析出最终重要性：

```java
// ImportanceExtractor.java (line 44)
record.calculateImportance();
```

#### VisibilityExtractor
根据频道设置和系统范围的敏感内容策略设置锁屏可见性。

#### BadgeExtractor
根据频道的 `canShowBadge()` 设置和 DND 抑制，确定通知是否应产生应用图标徽章。

#### CriticalNotificationExtractor
将汽车和关键系统通知标记为优先级，置于所有其他通知之上。

### 28.4.6 排序重新考虑（Ranking Reconsideration）

某些提取器无法同步完成。`RankingReconsideration` 机制允许延迟重新评估：

```java
// RankingHelper.java, inside extractSignals() (around line 106)
if (recon != null) {
    mRankingHandler.requestReconsideration(recon);
}
```

重新考虑在排序线程上运行（`MESSAGE_RECONSIDER_RANKING = 1000`）。完成后，触发排序更新（`MESSAGE_RANKING_SORT = 1001`），并通知监听器排序变化。

### 28.4.7 排序管道图

```mermaid
flowchart LR
    subgraph Extractors
        CE[ChannelExtractor] --> AE[AdjustmentExtractor]
        AE --> BE[BubbleExtractor]
        BE --> VNP[ValidateNotificationPeople]
        VNP --> PE[PriorityExtractor]
        PE --> ZME[ZenModeExtractor]
        ZME --> IE[ImportanceExtractor]
        IE --> VE[VisibilityExtractor]
        VE --> BADGE[BadgeExtractor]
        BADGE --> CRIT[CriticalNotificationExtractor]
    end

    subgraph Sorting
        CRIT --> PRELIM["Preliminary Sort<br/>by RankingTime"]
        PRELIM --> GSK["Assign Global Sort Keys<br/>with group proxy"]
        GSK --> FINAL["Final Sort<br/>by GlobalSortKey"]
    end

    subgraph Output
        FINAL --> RANKING["Ranking Update<br/>sent to Listeners"]
    end

    VNP -.->|async| RECON["RankingReconsideration<br/>on ranking thread"]
    RECON -.->|re-sort| GSK
```

### 28.4.8 打扰性（Interruptiveness）

如果通知是新的或其内容发生了重大变化，则被视为「视觉上具有打扰性」（visually interruptive）。`isVisuallyInterruptive()` 方法（第 11165 行）比较新旧附加数据在标题、文本、进度和大图标方面的变化。具有打扰性的通知会重置其排序时间，从而推送到通知栏顶部。
## 28.5 勿扰模式（ZenModeHelper 和 ZenPolicy）

### 28.5.1 概述

Android 中的「勿扰模式（Do Not Disturb，DND）」由 `ZenModeHelper` 管理，它维护 DND 状态机、评估规则并告知通知管道哪些通知需要拦截。DND 并非简单的开/关切换——它支持多个并发规则，每个规则都有自己的策略。

源文件：

| 文件 | 作用 |
|------|------|
| `ZenModeHelper.java` | 中央 DND 状态管理 |
| `ZenModeFiltering.java` | 通知拦截逻辑 |
| `ZenModeConditions.java` | 规则条件评估 |
| `ZenModeExtractor.java` | 信号提取器集成 |
| `ZenModeConfig.java` | 配置数据模型 |
| `ZenPolicy.java` | 单规则策略说明 |
| `ConditionProviders.java` | 管理条件提供者服务 |

### 28.5.2 勿扰模式

```java
// Settings.Global
ZEN_MODE_OFF = 0;                    // DND off
ZEN_MODE_IMPORTANT_INTERRUPTIONS = 1; // Priority only
ZEN_MODE_NO_INTERRUPTIONS = 2;       // Total silence
ZEN_MODE_ALARMS = 3;                 // Alarms only
```

### 28.5.3 ZenModeHelper 架构

```java
// ZenModeHelper.java (lines 175-211, summarized)
public class ZenModeHelper {
    private final ZenModeFiltering mFiltering;
    private final ZenModeConditions mConditions;
    private final SparseArray<ZenModeConfig> mConfigs;  // per-user
    protected int mZenMode;
    protected NotificationManager.Policy mConsolidatedPolicy;
    private ZenDeviceEffects mConsolidatedDeviceEffects;
    private DeviceEffectsApplier mDeviceEffectsApplier;
}
```

`mConsolidatedPolicy` 将所有活跃规则合并为一个有效的策略。`ZenModeFiltering` 使用此合并策略做出拦截决策。

### 28.5.4 ZenModeConfig 和规则

`ZenModeConfig` 包含：

- 手动规则（用户激活的 DND）。
- 一个以规则 ID 为键的 `AutomaticZenRule` 对象映射表。
- 各规则的条件（基于时间、基于事件、驾驶模式等）。

每个 `AutomaticZenRule` 包含：

- 所有者应用包名。
- 一个 `ConditionProvider` 组件。
- 一个描述该规则允许内容的 `ZenPolicy`。
- 一个触发条件描述。

每个应用包的规则数量限制：
```java
// ZenModeHelper.java (line 156)
static final int RULE_LIMIT_PER_PACKAGE = 100;
```

### 28.5.5 自动勿扰规则和条件

自动规则由 `ConditionProvider` 服务激活。内置提供者：

| 提供者 | 类 | 触发条件 |
|--------|-------|---------|
| 排程 | `ScheduleConditionProvider` | 每日时间排程 |
| 事件 | `EventConditionProvider` | 日历事件 |
| 倒计时 | `CountdownConditionProvider` | 定时 DND（例如“1 小时”） |

应用可以注册自己的 `ConditionProviderService` 以创建自定义规则（例如“驾驶时启用 DND”）。

### 28.5.6 ZenPolicy

`ZenPolicy`（API 29+）为每个规则提供细粒度控制：

```java
// android.service.notification.ZenPolicy
public final class ZenPolicy {
    // People categories
    int mPriorityCategories;     // calls, messages, conversations, etc.
    int mPriorityCallSenders;    // anyone, contacts, starred, none
    int mPriorityMessageSenders;
    int mConversationSenders;

    // Visual effects
    int mVisualEffects;          // full-screen intents, lights, peek,
                                 // status bar, badge, ambient, notification list
}
```

### 28.5.7 过滤决策

`ZenModeFiltering.shouldIntercept()` 是核心决策函数。在信号提取阶段，它从 `ZenModeExtractor.process()` 中被调用：

```mermaid
flowchart TD
    A[ZenModeExtractor.process] --> B{DND active?}
    B -->|No| C[mIntercept = false]
    B -->|Yes| D[ZenModeFiltering.shouldIntercept]
    D --> E{Total silence?}
    E -->|Yes| F[Intercept everything]
    D --> G{Alarms only?}
    G -->|Yes| H{Is alarm/media?}
    H -->|Yes| I[Allow]
    H -->|No| J[Intercept]
    D --> K{Priority only?}
    K -->|Yes| L{Is call?}
    L -->|Yes| M[Check call policy]
    K -->|Yes| N{Is message?}
    N -->|Yes| O[Check message policy]
    K -->|Yes| P{Is conversation?}
    P -->|Yes| Q[Check conversation policy]
    K -->|Yes| R{Can bypass DND?}
    R -->|Yes| S[Allow]
    R -->|No| T[Intercept]
    M --> U{Repeat caller?}
    U -->|Yes| V[Allow]
    M --> W{Matches sender filter?}
    W -->|Yes| X[Allow]
    W -->|No| Y[Intercept]
```

### 28.5.8 重复来电者检测

当 DND 允许重复来电者时，系统会跟踪最近的来电：

```java
// ZenModeFiltering.java (line 48)
static final RepeatCallers REPEAT_CALLERS = new RepeatCallers();
```

如果同一来电者在阈值时间内（默认 15 分钟）再次来电，则第二个来电会被放行，即使该来电者不匹配优先级过滤器。

### 28.5.9 设备效果

自 Android 15 起，DND 规则可以指定 `ZenDeviceEffects`：

```java
// ZenModeHelper.java (line 198)
private ZenDeviceEffects mConsolidatedDeviceEffects = new ZenDeviceEffects.Builder().build();
```

设备效果包括：

- 灰度显示。
- 抑制环境显示。
- 壁纸变暗。
- 夜间模式覆盖。

这些效果通过 `DeviceEffectsApplier` 应用，该应用由 SystemUI 设置：

```java
// ZenModeHelper.java (line 347)
void setDeviceEffectsApplier(@NonNull DeviceEffectsApplier deviceEffectsApplier) {
    mDeviceEffectsApplier = deviceEffectsApplier;
    applyConsolidatedDeviceEffects(ORIGIN_INIT);
}
```

### 28.5.10 隐式规则（Android 15+）

从 Android V（API 35）开始，应用调用 `setInterruptionFilter()` 和 `setNotificationPolicy()` 时会创建隐式的 `AutomaticZenRule` 对象，而非直接修改全局 DND 状态：

```java
// NotificationManagerService.java (line 678)
@ChangeId
@EnabledSince(targetSdkVersion = Build.VERSION_CODES.VANILLA_ICE_CREAM)
static final long MANAGE_GLOBAL_ZEN_VIA_IMPLICIT_RULES = 308670109L;
```

此变更允许系统正确追踪是哪个应用激活了 DND，并防止应用意外覆盖彼此的 DND 设置。该行为受应用目标 SDK（`VANILLA_ICE_CREAM`，API 35）控制，因此应用在将目标 SDK 升级至 Android 15 或更新版本之前，仍保留传统的全局 DND 行为；Android 17 会继续强制实施此行为。Android 17 还加强了这些变更的记账逻辑：修正了 `setInterruptionFilter()` 和 `setZenMode()` 记录的 "zenOrigin"，使得审计追踪能够将每次 DND 变更正确归因于调用方（参见 `ZenModeHelper.java` 中的 `zenOrigin` 处理）。

### 28.5.11 抑制的视觉效果

DND 可以在允许通知存在的同时抑制特定的视觉效果。抑制效果位图：

| 效果 | 常量 | 描述 |
|--------|----------|-------------|
| 屏幕关闭效果 | `SUPPRESSED_EFFECT_SCREEN_OFF` | 屏幕关闭时抑制 |
| 屏幕开启效果 | `SUPPRESSED_EFFECT_SCREEN_ON` | 屏幕开启时抑制 |
| 全屏意图 | `SUPPRESSED_EFFECT_FULL_SCREEN_INTENT` | 阻止全屏意图 |
| 顶部弹出提示 | `SUPPRESSED_EFFECT_PEEK` | 无顶部弹出 |
| 状态栏 | `SUPPRESSED_EFFECT_STATUS_BAR` | 无状态栏图标 |
| 应用角标 | `SUPPRESSED_EFFECT_BADGE` | 无应用角标 |
| 环境显示 | `SUPPRESSED_EFFECT_AMBIENT` | 无环境显示 |
| 通知列表 | `SUPPRESSED_EFFECT_NOTIFICATION_LIST` | 从通知栏隐藏 |
| 指示灯 | `SUPPRESSED_EFFECT_LIGHTS` | 无 LED 提示 |

---
## 28.6 通知监听服务（Notification Listeners，NotificationListenerService）

### 28.6.1 概述

`NotificationListenerService` 是应用（包括 SystemUI）接收通知事件的机制。它是一个由 `ManagedServices` 框架管理的绑定服务。当监听器（listener）启用时，NMS 会绑定到该服务，并分发通知发布、移除以及排名更新事件。

源文件：

| 文件 | 作用 |
|------|------|
| `NotificationListenerService.java` | SDK API（应用侧） |
| `ManagedServices.java` | 服务生命周期管理 |
| `NotificationListeners`（NMS 内部类） | 服务端分发 |

### 28.6.2 ManagedServices 框架

`NotificationListeners` 继承自 `ManagedServices`，后者负责处理：

- 通过 `PackageManager` 查询进行服务发现。
- 绑定和解绑。
- 用户配置文件感知（监听器服务于哪些用户）。
- 持久化配置（存储在 Secure 设置中）。

```java
// NotificationManagerService.java (line 14607)
public class NotificationListeners extends ManagedServices {
    static final String TAG_ENABLED_NOTIFICATION_LISTENERS = "enabled_listeners";
    // ...
}
```

监听器的配置：

```java
// NotificationListeners (line 14736)
protected Config getConfig() {
    Config c = new Config();
    c.caption = "notification listener";
    c.serviceInterface = NotificationListenerService.SERVICE_INTERFACE;
    c.secureSettingName = Secure.ENABLED_NOTIFICATION_LISTENERS;
    c.bindPermission =
            android.Manifest.permission.BIND_NOTIFICATION_LISTENER_SERVICE;
    c.settingsAction = Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS;
    return c;
}
```

### 28.6.3 绑定标志

通知监听器使用特定的绑定标志来管理内存压力：

```java
// NotificationListeners (line 14722)
protected long getBindFlags() {
    return BIND_AUTO_CREATE
         | BIND_FOREGROUND_SERVICE
         | BIND_NOT_PERCEPTIBLE       // reduce memory pressure
         | BIND_ALLOW_WHITELIST_MANAGEMENT
         | freezeFlags;               // BIND_ALLOW_FREEZE for idle NLS
}
```

`BIND_NOT_PERCEPTIBLE` 标志值得关注：它通知系统，过多的第三方监听器可能导致内存压力，因此在 OOM 调整时应将其视为较低优先级。

### 28.6.4 监听器回调

监听器接收以下关键回调：

```java
// NotificationListenerService.java (SDK API)
public void onNotificationPosted(StatusBarNotification sbn, RankingMap rankingMap);
public void onNotificationRemoved(StatusBarNotification sbn, RankingMap rankingMap,
        int reason);
public void onNotificationRankingUpdate(RankingMap rankingMap);
public void onListenerConnected();
public void onListenerDisconnected();
public void onNotificationChannelModified(String pkg, UserHandle user,
        NotificationChannel channel, int modificationType);
```

### 28.6.5 过滤类型

监听器可以请求仅接收特定类别的通知：

```java
// NotificationListenerService.java
static final int FLAG_FILTER_TYPE_CONVERSATIONS = 1;
static final int FLAG_FILTER_TYPE_ALERTING = 2;
static final int FLAG_FILTER_TYPE_SILENT = 4;
static final int FLAG_FILTER_TYPE_ONGOING = 8;
```

### 28.6.6 修剪级别

为减少 IPC 开销，监听器可以请求修剪后的通知数据：

```java
static final int TRIM_FULL = 0;   // all data
static final int TRIM_LIGHT = 1;  // no extras, no large icon
```

SystemUI 使用 `TRIM_FULL`，因为它需要完整的通知内容进行渲染。第三方监听器通常使用 `TRIM_LIGHT`。

### 28.6.7 受信任与不受信任的监听器

在较新版本的 AOSP 中，引入了“受信任”监听器的概念，用于敏感内容的编辑：

```java
// NotificationListeners (line 14638)
@GuardedBy("mTrustedListenerUids")
private final ArraySet<Integer> mTrustedListenerUids = new ArraySet<>();
```

当 `redactSensitiveNotificationsFromUntrustedListeners` 标志启用时，不在受信任集合中的监听器会收到编辑过的通知内容。SystemUI 由于其 `STATUS_BAR_SERVICE` 权限始终是受信任的。

### 28.6.8 通知辅助服务（Notification Assistant Service，NAS）

`NotificationAssistantService` 是一种特殊类型的监听器，可以在通知发布前对其进行修改。同一时刻只能有一个 NAS 处于活动状态（通常是由系统提供的智能服务）。

NAS 流程：

```mermaid
sequenceDiagram
    participant NMS
    participant NAS as NotificationAssistantService
    participant Listeners

    NMS->>NAS: onNotificationEnqueued(sbn)
    NAS->>NMS: adjustNotification(adjustment)
    Note over NMS: Apply adjustment to NotificationRecord<br/>(importance, smart replies, classification)
    NMS->>NMS: PostNotificationRunnable (after 200ms delay)
    NMS->>Listeners: onNotificationPosted(sbn, ranking)
```

支持的调整键：

| 键 | 效果 |
|-----|--------|
| `KEY_IMPORTANCE` | 覆盖重要性 |
| `KEY_IMPORTANCE_PROPOSAL` | 建议重要性（用户可覆盖） |
| `KEY_PEOPLE` | 附加人员引用 |
| `KEY_SNOOZE_CRITERIA` | 建议延迟选项 |
| `KEY_USER_SENTIMENT` | 设置用户情绪（正面/中性/负面） |
| `KEY_CONTEXTUAL_ACTIONS` | 添加智能操作 |
| `KEY_TEXT_REPLIES` | 添加智能回复 |
| `KEY_RANKING_SCORE` | 设置排名分数 |
| `KEY_SENSITIVE_CONTENT` | 标记为敏感 |
| `KEY_NOT_CONVERSATION` | 覆盖对话检测 |
| `KEY_TYPE` | 分类（新闻、促销、推荐） |
| `KEY_SUMMARIZATION` | AI 生成的摘要 |
| `KEY_GROUP_KEY` | 重新分配通知组（Android 17） |
| `KEY_UNCLASSIFY` | 撤销先前的分类（Android 17） |
| `KEY_NOTIFICATION_RULES` | 通知匹配的规则 ID（Android 17） |
| `KEY_DYNAMIC_BUNDLE` | 放入动态捆绑包（Android 17） |

Android 17 的上下文键（`KEY_NOTIFICATION_RULES`、`KEY_SOUND`、`KEY_LIGHT`、`KEY_HIGHLIGHT`、`KEY_MODE_BREAKTHROUGH_LIST`、`KEY_BREAKTHROUGH_ALL_MODES`）在第 28.21 节中描述。系统还会在调整所依赖的键不再受支持时自动“撤销”该调整，因此过时的助手建议不会在功能开关关闭后继续影响通知。

### 28.6.9 监听器生命周期图

```mermaid
stateDiagram-v2
    [*] --> Discovered: PackageManager scan
    Discovered --> Enabled: User grants permission
    Enabled --> Binding: ManagedServices.bindService
    Binding --> Connected: onServiceConnected
    Connected --> Active: onListenerConnected + ranking update
    Active --> Active: onNotificationPosted/Removed/RankingUpdate
    Active --> Rebinding: Process died
    Rebinding --> Connected: Auto-reconnect
    Active --> Disabled: User revokes permission
    Disabled --> [*]
```

---
## 28.7 对话通知（Conversation Notifications）

### 28.7.1 概述

对话通知代表真实人物发送的消息。它们在通知栏中享有特殊待遇：一个专属分区、能够成为气泡（bubbles）、以及更丰富的呈现方式（包括发送者的头像）。

以下条件满足时，通知可被视为对话：

1. 使用了 `MessagingStyle`。
2. 通过 `setShortcutId()` 引用了一个有效的分享快捷方式（sharing shortcut）。
3. 该快捷方式附带有 `Person` 数据。

### 28.7.2 ShortcutInfo 集成

`ShortcutHelper` 类管理被通知引用的快捷方式的生命周期：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   ShortcutHelper.java (class at line 48; fields at lines 73, 78)
public class ShortcutHelper {
    private final HashMap<String, HashMap<String, String>> mActiveShortcutBubbles;
    private final LauncherApps.ShortcutChangeCallback mShortcutChangeCallback;
}
```

当一条通知被发布时，`ShortcutHelper` 会向快捷方式服务查询：

```java
// ShortcutHelper uses these query flags:
FLAG_GET_PERSONS_DATA     // include Person objects
FLAG_MATCH_CACHED         // match cached shortcuts
FLAG_MATCH_DYNAMIC        // match dynamic shortcuts
FLAG_MATCH_PINNED_BY_ANY_LAUNCHER  // match pinned shortcuts
```

该辅助类还会监听快捷方式移除事件，以便清理关联的气泡。

### 28.7.3 ValidateNotificationPeople

`ValidateNotificationPeople` 解析器将人物引用与联系人数据库进行比对。它使用 LRU 缓存来提升性能：

```java
// ValidateNotificationPeople.java (lines 73-74)
private static final int MAX_PEOPLE = 10;
private static final int PEOPLE_CACHE_SIZE = 200;
```

联系人亲密度（Contact affinity）级别：

- `NONE (0f)`——无有效联系人引用。
- `VALID_CONTACT (0.5f)`——引用了真实联系人。
- `STARRED_CONTACT (1f)`——引用了星标/收藏联系人。

这些亲密度值会输入到「请勿打扰（DND）」过滤决策（星标联系人可绕过 DND）和排序逻辑中。

### 28.7.4 NotificationRecord 中的对话检测

```java
// NotificationRecord.java (relevant fields)
private ShortcutInfo mShortcutInfo;
private boolean mIsNotConversationOverride;
private boolean mPkgAllowedAsConvo;
private boolean mHasSentValidMsg;
private boolean mAppDemotedFromConvo;
```

以下条件满足时，通知被视为对话：

- 使用了 `MessagingStyle`。
- 具有有效的快捷方式。
- NAS（通知辅助服务）未通过 `KEY_NOT_CONVERSATION` 将其覆盖。
- 应用未被从对话状态降级。

### 28.7.5 对话渠道（Conversation Channels）

每个对话都可以拥有自己派生的渠道。当用户自定义某个对话的通知设置时，系统会创建一个子渠道，并通过 `conversationId` 与父渠道关联：

```java
// frameworks/base/core/java/android/app/NotificationChannel.java
//   (getParentChannelId at line 1092, getConversationId at line 1100)
public @Nullable String getParentChannelId();   // the parent channel's ID
public @Nullable String getConversationId();     // the conversation shortcut ID
```

两个访问器均以字符串形式返回 **ID**，而非渠道对象：对话渠道是一个真实的 `NotificationChannel`，其 `parentChannelId` 指向应用的原始渠道，`conversationId` 则为该对话的快捷方式 ID。这使得在不影响父渠道的前提下，能够对每个对话进行独立自定义（例如为不同联系人设置不同的提示音）。

### 28.7.6 MessagingStyle 要求

为了获得最佳的对话显示效果，`MessagingStyle` 应包含以下内容：

```java
Notification.MessagingStyle style = new Notification.MessagingStyle(sender)
    .setConversationTitle("Group Chat Name")
    .addMessage("Hello!", timestamp, sender)
    .setGroupConversation(true);  // for group chats
```

`Person` 对象必须包含：

- 名称。
- 可选：图标（头像）。
- 可选：指向联系人的 URI。
- 用于身份追踪的唯一键（key）。

### 28.7.7 对话优先级分区

在 SystemUI 中，通知栏将通知划分为多个分区：

```mermaid
graph TD
    A[Notification Shade] --> B[Incoming / Heads-Up]
    A --> C[Priority Conversations]
    A --> D[Alerting Notifications]
    A --> E[Silent Notifications]
    A --> F[Minimized / Ambient]
```

优先级对话（即用户在设置中标记为“优先级”的对话）出现在所有其他通知之上。此行为由 SystemUI 中的 `NotificationSectionsManager` 控制。

---
## 28.8 气泡通知（Bubble Notifications）

### 28.8.1 概述（Overview）

气泡通知允许对话通知以圆形图标的形式浮现在屏幕上，点击后展开为一个小窗口。气泡系统横跨三个层级：

1. **NMS** —— `BubbleExtractor` 判断资格。
2. **SystemUI** —— 将通知事件桥接到 Shell 气泡控制器。
3. **WM Shell** —— `BubbleController` 管理气泡 UI 与任务生命周期。

### 28.8.2 气泡资格（Bubble Eligibility，BubbleExtractor）

`BubbleExtractor`（一个 `NotificationSignalExtractor`）评估如下内容：

```java
// BubbleExtractor.java (line 86)
boolean notifCanPresentAsBubble = canPresentAsBubble(record)
        && !mActivityManager.isLowRamDevice()
        && record.isConversation()
        && record.getShortcutInfo() != null
        && !record.getNotification().isFgsOrUij();
```

额外检查：

- `userEnabledBubbles` —— 全局设置。
- `appPreference` —— 每个应用的气泡偏好（NONE、SELECTED、ALL）。
- 频道级别的 `getAllowBubbles()` 设置。

决策矩阵：

| 应用偏好 | 频道偏好 | 结果 |
|----------|-------------|--------|
| ALL | ON 或默认 | 允许 |
| ALL | OFF | 拒绝 |
| SELECTED | ON | 允许 |
| SELECTED | OFF 或默认 | 拒绝 |
| NONE | 任意 | 拒绝 |

### 28.8.3 BubbleMetadata

应用通过 `Notification.BubbleMetadata` 指定气泡行为：

```java
Notification.BubbleMetadata metadata = new Notification.BubbleMetadata.Builder(
        pendingIntent, icon)
    .setDesiredHeight(600)
    .setAutoExpandBubble(true)
    .setSuppressNotification(true)
    .build();
```

关键属性：

- `PendingIntent` —— 在气泡内启动的 Activity。
- `Icon` —— 气泡图标。
- `desiredHeight` —— 展开后的首选高度。
- `autoExpandBubble` —— 创建时立即展开。
- `suppressNotification` —— 隐藏在通知面板中（仅以气泡形式显示）。

### 28.8.4 WM Shell 中的 BubbleController

实际的气泡 UI 位于 WindowManager Shell 模块中：

```
frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/bubbles/
```

关键类：

| 类 | 角色 |
|-------|------|
| `BubbleController.java` | 主协调器 |
| `BubbleData.java` | 活跃气泡的数据模型 |
| `Bubble.java` | 单个气泡状态 |
| `BubbleExpandedView.java` | 包含嵌入任务的展开视图 |
| `BubbleTaskView.kt` | 嵌入 Activity 的任务视图 |
| `BubblePositioner.java` | 位置计算 |
| `BubbleDataRepository.kt` | 持久化 |
| `BubbleStackViewManager.kt` | 堆栈 UI 管理 |
| `BubbleBarLayerView.java` | 用于启动器集成的气泡栏 |

### 28.8.5 气泡生命周期（Bubble Lifecycle）

```mermaid
stateDiagram-v2
    [*] --> NotificationPosted: NMS posts<br/>with BubbleMetadata
    NotificationPosted --> BubbleCreated: BubbleExtractor allows
    BubbleCreated --> Collapsed: addBubble
    Collapsed --> Expanded: tap bubble
    Expanded --> Collapsed: tap outside
    Collapsed --> Dismissed: drag to dismiss
    Expanded --> Dismissed: drag to dismiss
    Collapsed --> Overflow: max reached
    Overflow --> Collapsed: select from overflow
    Dismissed --> [*]
    NotificationPosted --> Denied: BubbleExtractor denies
    Denied --> ShadeOnly: shade only
```

### 28.8.6 气泡到任务的映射（Bubble-to-Task Mapping）

每个展开的气泡在一个任务中托管一个嵌入的 `Activity`。`BubbleTaskView` 创建一个虚拟显示屏或使用任务嵌入，在气泡的展开视图中渲染 Activity：

```java
// BubbleExpandedView.java
// Creates a TaskView that hosts the bubble's activity
// The activity is launched with ActivityOptions specifying the
// bubble display.
```

气泡 Activity 必须：

- 声明 `resizeableActivity="true"`。
- 允许嵌入。
- 拥有一个能解析到 Activity 的有效 `PendingIntent`。

### 28.8.7 气泡持久化（Bubble Persistence）

`BubbleDataRepository` 会跨重启持久化持续对话的气泡状态。这使得设备重启后气泡能够重新出现，而无需应用重新发送通知。

### 28.8.8 气泡集成流程（Bubble Integration Flow）

```mermaid
sequenceDiagram
    participant App
    participant NMS
    participant BubbleExtractor
    participant SystemUI
    participant BubbleController as WM Shell BubbleController

    App->>NMS: notify() with BubbleMetadata
    NMS->>BubbleExtractor: process(record)
    BubbleExtractor->>BubbleExtractor: Check eligibility
    BubbleExtractor->>NMS: setAllowBubble(true/false)
    NMS->>SystemUI: onNotificationPosted()
    SystemUI->>BubbleController: onEntryAdded(entry)
    BubbleController->>BubbleController: Create Bubble object
    BubbleController->>BubbleController: Add to BubbleData
    BubbleController->>BubbleController: Update stack UI

    Note over BubbleController: User taps bubble
    BubbleController->>BubbleController: Expand bubble
    BubbleController->>BubbleController: Launch activity in TaskView
```

---
## 28.9 SystemUI 中的通知界面（Notification UI）

### 28.9.1 概览（Overview）

SystemUI 是通知事件的主要消费者。它实现了一个「通知监听服务（NotificationListenerService）」，接收所有通知的发布、移除和排名更新回调。通知面板、顶部弹出（heads-up）显示、状态栏图标和锁屏通知均由 SystemUI 渲染。

关键目录：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/
frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/stack/
frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/row/
frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/collection/
```

### 28.9.2 SystemUI 中的通知管道（Notification Pipeline）

SystemUI 使用现代化的通知管道（有时称为“新管道”或“notif pipeline”）来处理通知。管道阶段如下：

```mermaid
graph TD
    A[NotificationListener] -->|StatusBarNotification| B[Collection]
    B --> C[Coordinators & Promoters]
    C --> D[GroupManager]
    D --> E[SectionsManager]
    E --> F[Filtering]
    F --> G[Sorting]
    G --> H[ShadeListBuilder]
    H --> I[NotificationStackScrollLayout]
```

### 28.9.3 NotificationStackScrollLayout

`NotificationStackScrollLayout` 是通知面板中主要的可滚动容器：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/
//   notification/stack/NotificationStackScrollLayout.java
public class NotificationStackScrollLayout extends ViewGroup {
    // Custom scrollable ViewGroup that handles:
    // - Notification expansion/collapse animation
    // - Swipe-to-dismiss gestures
    // - Overscroll effects
    // - Shade expansion tracking
    // - Section headers
    // - Grouped notification rendering
}
```

它的控制器：

```java
// NotificationStackScrollLayoutController.java
// Bridges the view with the notification pipeline data
```

### 28.9.4 堆叠滚动算法（StackScrollAlgorithm）

`StackScrollAlgorithm` 根据当前滚动位置和面板展开程度计算每个通知行的位置、缩放比例和透明度：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/
//   notification/stack/StackScrollAlgorithm.java
```

该算法处理：

- 堆叠效果：部分隐藏的通知从后方露出。
- 面板展开时的平滑过渡。
- 各部分之间的间距计算。
- 顶部和底部项目的圆角管理。

### 28.9.5 通知分区（Notification Sections）

通知被划分为多个区域（优先级桶）：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/
//   notification/stack/NotificationPriorityBucket.kt
```

从上到下的区域依次为：

1. **顶部弹出（Heads-Up）/ 传入（Incoming）** —— 当前正在提醒的通知。
2. **联系人（优先会话）** —— 标记为优先的会话。
3. **提醒（Alerting）** —— 重要性为 HIGH 和 DEFAULT 的通知。
4. **静默（Silent）** —— 重要性为 LOW 和 MIN 的通知。
5. **最小化（Minimized）** —— 极少显示。

### 28.9.6 通知行视图（Notification Row Views）

每条通知渲染为一个 `ExpandableNotificationRow`：

```
ExpandableNotificationRow
    |
    +-- NotificationContentView (collapsed)
    |       +-- RemoteViews rendered content
    |
    +-- NotificationContentView (expanded)
    |       +-- RemoteViews rendered content
    |
    +-- NotificationContentView (heads-up)
    |       +-- RemoteViews rendered content
    |
    +-- NotificationGuts (settings panel)
    |
    +-- NotificationChildrenContainer (for grouped notifications)
            +-- child ExpandableNotificationRows
```

### 28.9.7 通知样式与模板（Notification Styles and Templates）

`Notification.Style` 的子类生成不同的「远程视图（RemoteViews）」布局：

| 样式（Style） | 折叠（Collapsed） | 展开（Expanded） | 顶部弹出（Heads-Up） |
|-------|-----------|----------|----------|
| 默认（Default） | 标题 + 文本 | 相同 | 标题 + 文本 |
| BigTextStyle | 标题 + 文本 | 完整文本 | 标题 + 文本 |
| BigPictureStyle | 标题 + 文本 | 大图 | 标题 + 文本 |
| InboxStyle | 标题 + 文本 | 多行列表 | 标题 + 文本 |
| MessagingStyle | 最后一条消息 | 会话历史 | 最后一条消息 |
| MediaStyle | 标题 + 文本 | 最多 5 个操作 | 标题 + 文本 |
| CallStyle | 呼叫方信息 | 呼叫控制 | 呼叫方信息 |
| DecoratedCustomViewStyle | 自定义视图 | 自定义视图 | 自定义视图 |

### 28.9.8 顶部弹出通知（Heads-Up Notifications）

重要性为 HIGH 或以上的通知会触发顶部弹出显示。顶部弹出管理器处理：

- 显示持续时间（通常为 5 秒）。
- 多个顶部弹出排队。
- 触摸交互（展开、忽略）。
- 用户与设备交互后自动忽略。

在以下情况下会抑制顶部弹出显示：

- 通知面板已展开。
- 「请勿打扰（DND）」抑制了 `SUPPRESSED_EFFECT_PEEK` 效果。
- 应用在前台（可配置）。
- 设备处于“请勿打扰”模式。

### 28.9.9 锁屏通知（Lock Screen Notifications）

在锁屏上，通知可见性由以下因素控制：

1. **全局设置**：显示全部、隐藏敏感内容或不显示。
2. **每个通知渠道的可见性**：PUBLIC、PRIVATE 或 SECRET。
3. **工作资料策略**：管理员可强制隐藏工作通知。

当内容隐藏时，通知会显示通用的“内容已隐藏”消息。SystemUI 中的 `DynamicPrivacyController` 在用户解锁时管理公开与私有内容之间的过渡。

### 28.9.10 通知视图填充（Notification Inflation）

通知的「远程视图（RemoteViews）」采用异步填充，以避免阻塞 UI 线程。填充过程：

1. 从通知中提取 `RemoteViews`。
2. 异步任务在主线程之外填充视图。
3. 将填充后的视图应用到 `NotificationContentView`。
4. 如果填充失败（例如自定义视图过大），则显示回退的最小布局。

对自定义视图强制执行内存限制，以防止应用导致 SystemUI 出现 OOM：

```kotlin
// CustomViewMemorySizeExceededException.kt
// Thrown when a custom RemoteViews exceeds the memory limit
```

`NotificationCustomContentMemoryVerifier`
（`frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/row/NotificationCustomContentMemoryVerifier.kt`）实现了检查。在自定义视图填充后，`satisfiesMemoryLimits()` 会遍历视图层次结构，汇总每个 `ImageView` 的可绘制对象的字节大小（`computeViewHierarchyImageViewSize()`）；位图计算其 `allocationByteCount`，其他可绘制对象估算为 `width * height * 4`。两个阈值均从 `config.xml` 读取，决定结果：

| 阈值 | 配置整数 | 默认值 | 效果 |
|-----------|----------------|---------|--------|
| 警告（Warn） | `config_notificationWarnRemoteViewSizeBytes` | 2,000,000 (~2 MB) | 记录警告；通知仍然发布 |
| 截断（Strip） | `config_notificationStripRemoteViewSizeBytes` | 5,000,000 (~5 MB) | 对于目标 SDK 为 37 的应用，通知被丢弃（否则仅给出警告；参见下方的 SDK 门控） |

Android 17（SDK 37）使截断阈值可执行。对于目标 SDK 为 37（`Build.VERSION_CODES.CINNAMON_BUN`）的应用，自定义视图超过截断限制会导致通知被丢弃；目标 SDK 更早的应用仅会在 logcat 中收到一条警告，提示该通知“在 targetSdk 设置为 SDK 37 时将被丢弃”。门控是兼容性变更 `CHECK_SIZE_OF_INFLATED_CUSTOM_VIEWS`（`@EnabledAfter(targetSdkVersion = Build.VERSION_CODES.BAKLAVA)`，`frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/row/NotificationCustomContentCompat.java`），按 UID 通过 `CompatChanges.isChangeEnabled(...)` 检查。整个检查还受 `notification_custom_view_uri_restriction` aconfig 标志控制，因此只有当该标志和应用目标 SDK 门控同时满足时才生效。

### 28.9.11 滑动忽略（Swipe to Dismiss）

`NotificationSwipeHelper` 处理滑动手势：

- 水平滑动忽略通知。
- 忽略操作向「通知管理器服务（NMS）」发送 `REASON_CANCEL`。
- 分组通知可以单独或整体忽略。
- 持续通知和前台服务通知抵制忽略操作。

### 28.9.12 通知面板架构图（Notification Shade Architecture Diagram）

```mermaid
graph TB
    subgraph "SystemUI Process"
        NLS["NotificationListenerService<br/>Implementation"]
        PIPELINE[Notification Pipeline]
        SLB[ShadeListBuilder]
        NSSL[NotificationStackScrollLayout]
        SSA[StackScrollAlgorithm]
        SM[SectionsManager]
        ENR[ExpandableNotificationRow]
        NCV[NotificationContentView]
        HU[HeadsUpManager]
        BM[BubbleManager]
    end

    subgraph "system_server"
        NMS[NotificationManagerService]
    end

    NMS -->|Binder: onNotificationPosted| NLS
    NLS --> PIPELINE
    PIPELINE --> SLB
    SLB --> SM
    SM --> NSSL
    NSSL --> SSA
    NSSL --> ENR
    ENR --> NCV
    NSSL --> HU
    NLS --> BM
```

---
## 28.10 通知注意效果

### 28.10.1 概述

当发布一条通知时，系统会决定是否播放声音、振动设备或闪烁 LED。该逻辑位于 `NotificationAttentionHelper` 中：

源文件：`frameworks/base/services/core/java/com/android/server/notification/NotificationAttentionHelper.java`

### 28.10.2 buzzBeepBlink 决策

`buzzBeepBlinkLocked()` 方法是核心决策点，它会评估多项条件：

1. **通知是否被「勿扰（DND）」拦截？** 若被拦截，大多数效果会被抑制。
2. **通知是否已经提醒过？** `FLAG_ONLY_ALERT_ONCE` 标志可防止在更新时再次提醒。
3. **通知是否属于群组？** 群组提醒行为可将提醒委托给摘要或子通知。
4. **监听器提示是什么？** SystemUI 可通过 `HINT_HOST_DISABLE_EFFECTS` 禁用效果。
5. **手机是否处于通话中？** 通话通知可能会抑制其他提醒。
6. **重要性如何？** 仅「高（HIGH）」及以上触发「抬头通知（heads-up）」；仅「默认（DEFAULT）」及以上触发声音。

### 28.10.3 声音

声音播放使用 `IRingtonePlayer` 服务：

```java
// NotificationAttentionHelper uses:
// - Channel's sound URI
// - Channel's audio attributes
// - System default notification sound as fallback
```

在以下情况下声音会被抑制：

- 重要性低于 DEFAULT。
- 通知带有 `FLAG_ONLY_ALERT_ONCE` 且已提醒过。
- DND 抑制了该通知。
- 屏幕关闭且 `SUPPRESSED_EFFECT_SCREEN_OFF` 处于激活状态。
- 正在通话且监听器提示禁用了通知效果。

### 28.10.4 振动

振动遵循类似的决策树。振动模式来自 `NotificationRecord`，后者从渠道解析得到：

```java
// NotificationRecord.java (line 392)
private VibrationEffect getVibrationForChannel(
        NotificationChannel channel, VibratorHelper helper, boolean insistent) {
    if (!channel.shouldVibrate()) return null;

    // Priority: channel vibration effect > channel pattern > sound URI vibration > default
    final VibrationEffect vibration = channel.getVibrationEffect();
    if (vibration != null) return vibration;

    final long[] vibrationPattern = channel.getVibrationPattern();
    if (vibrationPattern != null)
        return helper.createWaveformVibration(vibrationPattern, insistent);

    return helper.createDefaultVibration(insistent);
}
```

`FLAG_INSISTENT` 标志会使振动无限重复，直到用户确认通知为止。

### 28.10.5 LED

LED 通知灯通过 `LightsManager` 服务控制：

```java
// NotificationRecord.java (line 359)
private Light calculateLights() {
    int channelLightColor = getChannel().getLightColor() != 0
            ? getChannel().getLightColor() : defaultLightColor;
    Light light = getChannel().shouldShowLights()
            ? new Light(channelLightColor, defaultLightOn, defaultLightOff) : null;
    // ... pre-channel legacy handling
}
```

许多现代设备已不再配备 LED 指示灯，但该 API 仍保留给支持 LED 的设备（以及自定义 ROM 开发者使用）。

### 28.10.6 全屏 intent

重要性为 HIGH 或 MAX 的通知可以包含一个「全屏 intent（full-screen intent）」：

```java
notification.setFullScreenIntent(pendingIntent, true /* highPriority */);
```

全屏 intent 会在锁屏上方启动一个 Activity（例如用于来电或闹钟）。如果用户正在活跃使用设备，系统可能会抑制全屏 intent，转而显示一条抬头通知。

从 Android 14 开始，需要 `USE_FULL_SCREEN_INTENT` 权限，并且用户可撤销该权限。

### 28.10.7 注意效果流程

```mermaid
flowchart TD
    A[NotificationRecord posted] --> B{Intercepted by DND?}
    B -->|Yes| C[Check suppressed visual effects]
    B -->|No| D{Importance >= DEFAULT?}
    C --> E{SUPPRESSED_EFFECT_PEEK?}
    E -->|Yes| F[No heads-up]
    E -->|No| G[Allow heads-up]
    D -->|No| H[No sound/vibration]
    D -->|Yes| I{"FLAG_ONLY_ALERT_ONCE<br/>and already alerted?"}
    I -->|Yes| J[Skip sound/vibration]
    I -->|No| K{"Listener hints<br/>disable effects?"}
    K -->|Yes| L[Skip effects]
    K -->|No| M{Importance >= HIGH?}
    M -->|Yes| N[Heads-up + Sound + Vibrate]
    M -->|No| O[Sound + Vibrate only]
    N --> P{Channel has sound?}
    O --> P
    P -->|Yes| Q[Play sound via IRingtonePlayer]
    P -->|No| R[Skip sound]
    N --> S{Channel has vibration?}
    O --> S
    S -->|Yes| T[Vibrate via VibratorHelper]
    S -->|No| U[Skip vibration]
    A --> V{Channel has lights?}
    V -->|Yes| W[Flash LED via LightsManager]
    V -->|No| X[Skip LED]
```

---
## 28.11 通知历史与持久化

### 28.11.1 通知历史

Android 维护了已消除和取消的通知的历史记录：

```java
// NotificationManagerService.java (line 822)
private Archive mArchive;
```

`Archive` 类维护了一个有界环形缓冲区：

```java
// NotificationManagerService.java (line 904)
static class Archive {
    final SparseArray<Boolean> mEnabled;
    final int mBufferSize;
    final LinkedList<Pair<StatusBarNotification, Integer>> mBuffer;
}
```

当通知被取消时，它会被记录到存档中：

```java
// cancelNotificationLocked (line 12037)
if (reason != REASON_CHANNEL_REMOVED) {
    mArchive.record(getSbnForArchive(r, reason), reason);
}
```

### 28.11.2 NotificationHistoryManager

除了内存中的存档，「通知历史管理器（NotificationHistoryManager）」还通过 SQLite 数据库提供了持久化历史记录：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   NotificationHistoryManager.java
//   NotificationHistoryDatabase.java
```

历史数据库存储以下内容：

- 包名
- 频道 ID
- 通知标题和文本
- 图标（以位图形式存储，并附带清理任务）
- 发布时间
- 对话快捷方式 ID

`NotificationHistoryJobService` 会定期运行清理任务，以移除旧条目并回收存储空间。

### 28.11.3 策略文件持久化

NMS 将其配置持久化到一个 XML 策略文件中：

```java
// NotificationManagerService.java (line 825)
private AtomicFile mPolicyFile;
```

策略文件包含：

- 禅定模式（Zen mode）配置（勿扰（DND）规则、策略）。
- 频道和组偏好（通过 `PreferencesHelper`）。
- 已启用的通知监听器。
- 已启用的通知助理。
- 已启用的条件提供者。
- 已暂闭（snoozed）的通知状态。
- 锁屏安全通知偏好。

该文件在启动期间加载：

```java
// NotificationManagerService.java (line 1420)
protected void loadPolicyFile() {
    synchronized (mPolicyFile) {
        InputStream infile = mPolicyFile.openRead();
        readPolicyXml(infile, false /*forRestore*/, USER_ALL, null);
    }
}
```

### 28.11.4 备份与恢复

通知设置参与了 Android 的备份/恢复框架。当用户通过备份设置新设备时：

1. 策略 XML 被恢复。
2. 每个应用的频道偏好被恢复。
3. 勿扰规则被恢复。
4. 监听器和助理权限被恢复。
5. 托管服务被重新启用。

`NotificationBackupHelper` 负责协调此过程，而 `BackupRestoreEventLogger` 跟踪成功/失败指标。

---
## 28.12 通知延迟（Notification Snooze）

### 28.12.1 概述

延迟功能会暂时移除一条通知，并在一定延迟后重新发布它。
`SnoozeHelper` 负责管理这一流程：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   SnoozeHelper.java (class at line 63; constants at lines 66, 69)
public final class SnoozeHelper {
    static final int CONCURRENT_SNOOZE_LIMIT = 500;
    static final int MAX_STRING_LENGTH = 1000;
}
```

### 28.12.2 延迟机制

有两种类型的延迟：

1. **基于时长**：通知在指定时间后重新出现。
2. **基于条件**：当某个条件满足时（例如到达某个位置），通知重新出现。

```java
// SnoozeHelper manages:
// - AlarmManager alarms for timed snooze
// - SnoozeContext for criterion-based snooze
// - Persistence across reboots via XML
```

### 28.12.3 入队期间的延迟

当一条通知被入队时，系统会检查它之前是否曾被延迟：

```java
// EnqueueNotificationRunnable (line 10093)
final long snoozeAt = mSnoozeHelper.getSnoozeTimeForUnpostedNotification(
        r.getUser().getIdentifier(),
        r.getSbn().getPackageName(), r.getSbn().getKey());
if (snoozeAt > currentTime) {
    (new SnoozeNotificationRunnable(r.getSbn().getKey(),
            snoozeAt - currentTime, null)).snoozeLocked(r);
    return false;
}
```

这可以防止通知在短暂出现后又被重新延迟的情况。

### 28.12.4 延迟持久化

被延迟的通知在重启后依然存在。`SnoozeHelper` 将状态持久化到 XML 中：

```java
protected static final String XML_TAG_NAME = "snoozed-notifications";
```

在启动时，从策略文件中读取被延迟的通知数据，并为任何仍处于待处理的延迟重新安排闹钟。

---
## 28.13 自动分组（Auto-Grouping）和强制分组（Force Grouping）

### 28.13.1 传统自动分组

当应用发布多条通知而未明确分组时，
NMS 会将它们自动分组在合成的组摘要（synthetic group summary）下。`GroupHelper` 决定：

```java
// GroupHelper.java (line 75)
protected static final String AUTOGROUP_KEY = "ranker_group";
```

当某个包有超过 `AUTOGROUP_AT_COUNT_DEFAULT`（2）条未分组的通知时，会触发自动分组。

### 28.13.2 强制分组（Android 16+）

强制分组是一种较新的机制（位于 `notificationForceGrouping` 标志之后），
它会激进地捆绑通知：

```java
// GroupHelper.java (line 87)
protected static final String AGGREGATE_GROUP_KEY = "Aggregate_";
```

强制分组：

- 将稀疏组（包含许多小分组的包）聚合为更大的组。
- 当某个包有超过
  `AUTOGROUP_SPARSE_GROUPS_AT_COUNT`（6）个稀疏组时触发。
- 在发布/移除通知后使用 3 秒延迟，以便应用在重新分组之前完成其分组结构。

```java
// NotificationManagerService.java (line 587)
private static final long DELAY_FORCE_REGROUP_TIME = 3000;
```

### 28.13.3 自动分组摘要的属性

自动分组摘要从其子项继承属性：

```java
// GroupHelper.java (lines 80-85)
// Flags that all autogroup summaries have
protected static final int BASE_FLAGS =
        FLAG_AUTOGROUP_SUMMARY | FLAG_GROUP_SUMMARY | FLAG_LOCAL_ONLY;
// Flags the autogroup summary inherits only if all children have them
private static final int ALL_CHILDREN_FLAGS = FLAG_AUTO_CANCEL | FLAG_SILENT;
// Flags the autogroup summary inherits if any child has them
private static final int ANY_CHILDREN_FLAGS = FLAG_ONGOING_EVENT | FLAG_NO_CLEAR;
```

（Android 17 将 `FLAG_SILENT` 添加到了 `ALL_CHILDREN_FLAGS` 中，因此只有当每个子通知都是静默时，自动分组摘要才是静默的。）

### 28.13.4 基于分类的重新分组

当 NAS 对通知进行分类（如新闻、促销等）时，系统
可能将它们重新分组为特定分类的捆绑包。这由
`notificationRegroupOnClassification` 标志控制。

### 28.13.5 分组决策图

```mermaid
flowchart TD
    A[Notification posted] --> B{Has explicit group?}
    B -->|Yes| C[Use app's group]
    B -->|No| D{Force grouping enabled?}
    D -->|Yes| E{Package has >= 6 sparse groups?}
    E -->|Yes| F[Aggregate into force group]
    E -->|No| G{Package has >= 2 ungrouped notifs?}
    D -->|No| G
    G -->|Yes| H[Auto-group with ranker_group]
    G -->|No| I[Leave ungrouped]
    C --> J{App provides group summary?}
    J -->|Yes| K[Use app's summary]
    J -->|No| L{Auto-generate summary?}
    L -->|Yes| M[Create synthetic summary]
    L -->|No| N[Use first child as proxy]
```

---
## 28.14 关键数据结构（Key Data Structures）

### 28.14.1 NMS 核心集合（Core Collections in NMS）

```java
// NotificationManagerService.java (lines 731-746)

// The definitive list of all active notifications, sorted by rank
final ArrayList<NotificationRecord> mNotificationList;

// Fast lookup by key (pkg|uid|id|tag)
final ArrayMap<String, NotificationRecord> mNotificationsByKey;

// Notifications in the enqueue phase (not yet posted)
final ArrayList<NotificationRecord> mEnqueuedNotifications;

// Auto-bundled summary keys per userId per package/groupKey
final ArrayMap<Integer, ArrayMap<String, String>> mAutobundledSummaries;

// Group summary records by groupKey
final ArrayMap<String, NotificationRecord> mSummaryByGroupKey;
```

### 28.14.2 通知键格式（Notification Key Format）

通知键唯一标识一条通知：

```
<userId>|<packageName>|<id>|<tag>|<uid>
```

例如：`0|com.example.app|1|null|10088`

### 28.14.3 组键格式（Group Key Format）

组键唯一标识一个通知分组：

```
<userId>|<packageName>|<groupId>
```

如果通知通过 `setGroup()` 设置了显式分组，则 `groupId` 即为该字符串。否则，`groupId` 为通知键本身（每条通知自成一个分组）。

### 28.14.4 NotificationRecord 字段映射（The NotificationRecord Field Map）

| 字段（Field） | 来源（Source） | 提取器（Extractor） | 用途（Used By） |
|-------|--------|-----------|---------|
| `mChannel` | `PreferencesHelper` | `NotificationChannelExtractor` | 重要性、声音、振动（Importance, sound, vibration） |
| `mContactAffinity` | 联系人数据库（Contacts DB） | `ValidateNotificationPeople` | 免打扰过滤、排名（DND filtering, ranking） |
| `mIntercept` | 免打扰策略（DND policy） | `ZenModeExtractor` | 监听器分发（Listener dispatch） |
| `mImportance` | 渠道 + 系统 + 助手（Channel + system + assistant） | `ImportanceExtractor` | 排名、提醒（Ranking, attention） |
| `mPackagePriority` | 渠道（Channel） | `PriorityExtractor` | 免打扰绕过（DND bypass） |
| `mAllowBubble` | 用户 + 应用 + 渠道偏好（User + app + channel prefs） | `BubbleExtractor` | 气泡展示（Bubble presentation） |
| `mShowBadge` | 渠道（Channel） | `BadgeExtractor` | 应用图标角标（App icon badge） |
| `mPackageVisibility` | 渠道（Channel） | `VisibilityExtractor` | 锁屏（Lockscreen） |
| `mCriticality` | 系统策略（System policy） | `CriticalNotificationExtractor` | 遮罩层顶部放置（Top-of-shade placement） |
| `mRankingScore` | `NAS` | `NotificationAdjustmentExtractor` | 排名（Ranking） |
| `mUserSentiment` | `NAS` | `NotificationAdjustmentExtractor` | 智能操作（Smart actions） |
| `mShortcutInfo` | `ShortcutHelper` | 后处理（Post processing） | 对话、气泡（Conversations, bubbles） |
| `mSuppressedVisualEffects` | 免打扰策略（DND policy） | `ZenModeExtractor` | 提醒效果（Attention effects） |

---
## 28.15 完整提取器管道参考

下表记录了每个信号提取器（Extractor）、其依赖项以及它在 `NotificationRecord` 上修改的字段：

| # | 提取器 | 依赖项 | 修改的字段 | 可能延迟 |
|---|--------|--------|------------|----------|
| 1 | `NotificationChannelExtractor` | 无 | `mChannel` | 否 |
| 2 | `NotificationAdjustmentExtractor` | 渠道（Channel） | `mImportance`, `mRankingScore`, `mUserSentiment`, 智能操作/回复, 分类 | 否 |
| 3 | `BubbleExtractor` | 渠道, 调整（Adjustment） | `mAllowBubble` | 否 |
| 4 | `ValidateNotificationPeople` | 调整（用于人员覆盖） | `mContactAffinity`, `mPeopleOverride`, 电话号码 | 是（异步联系人查询） |
| 5 | `PriorityExtractor` | 渠道 | `mPackagePriority` | 否 |
| 6 | `ZenModeExtractor` | 优先级（Priority） | `mIntercept`, `mSuppressedVisualEffects` | 否 |
| 7 | `ImportanceExtractor` | 渠道, 系统, 助手（Assistant） | `mImportance`（最终） | 否 |
| 8 | `VisibilityExtractor` | 重要性（Importance） | `mPackageVisibility` | 否 |
| 9 | `BadgeExtractor` | 禅模式（ZenMode） | `mShowBadge` | 否 |
| 10 | `CriticalNotificationExtractor` | 无 | `mCriticality` | 否 |

---
## 28.16 通知标志参考（Notification Flags Reference）

取值来自 `frameworks/base/core/java/android/app/Notification.java`
（Android 17 中的第 636-799 行）。

| 标志（Flag） | 值（Value） | 描述（Description） |
|------|-------|-------------|
| `FLAG_SHOW_LIGHTS` | 0x00000001 | 旧版：请求LED |
| `FLAG_ONGOING_EVENT` | 0x00000002 | 用户无法清除 |
| `FLAG_INSISTENT` | 0x00000004 | 重复声音/振动直至确认 |
| `FLAG_ONLY_ALERT_ONCE` | 0x00000008 | 仅在首次发布时提醒，更新时不提醒 |
| `FLAG_AUTO_CANCEL` | 0x00000010 | 点击后自动取消 |
| `FLAG_NO_CLEAR` | 0x00000020 | 无法通过「全部清除」清除 |
| `FLAG_FOREGROUND_SERVICE` | 0x00000040 | 与前台服务关联 |
| `FLAG_HIGH_PRIORITY` | 0x00000080 | 旧版：高优先级（请改用重要性） |
| `FLAG_LOCAL_ONLY` | 0x00000100 | 不桥接到远程设备 |
| `FLAG_GROUP_SUMMARY` | 0x00000200 | 这是一个群组摘要 |
| `FLAG_AUTOGROUP_SUMMARY` | 0x00000400 | 系统生成的群组摘要 |
| `FLAG_CAN_COLORIZE` | 0x00000800 | 可对其背景上色（例如媒体） |
| `FLAG_BUBBLE` | 0x00001000 | 适合气泡展示 |
| `FLAG_NO_DISMISS` | 0x00002000 | 完全不可取消 |
| `FLAG_FSI_REQUESTED_BUT_DENIED` | 0x00004000 | 请求了全屏 Intent 但被拒绝 |
| `FLAG_USER_INITIATED_JOB` | 0x00008000 | 与用户发起的工作（user-initiated job）关联 |
| `FLAG_LIFETIME_EXTENDED_BY_DIRECT_REPLY` | 0x00010000 | 在用户回复后保持活跃 |
| `FLAG_SILENT` | 0x00020000 | 强制静音（无声/无振动）；`1 << 17` |
| `FLAG_PROMOTED_ONGOING` | 0x00040000 | 提升的持续通知（rich ongoing）；由系统设置 |
| `FLAG_COMPUTER_CONTROL` | 0x00080000 | 与计算机控制（Computer Control）会话关联；仅系统可设置（Android 17） |

其中两个值在最近的版本中发生了移位，因此容易弄错：
`FLAG_LIFETIME_EXTENDED_BY_DIRECT_REPLY` 是 `0x00010000`，`FLAG_SILENT` 是
`0x00020000`（`1 << 17`），`FLAG_PROMOTED_ONGOING` 是 `0x00040000`。最后两个
标志仅由系统设置：`FLAG_PROMOTED_ONGOING` 标记一个丰富的持续通知（第 28.20 节），
`FLAG_COMPUTER_CONTROL`（Android 17 新增）标记一个与计算机控制会话绑定的通知。
应用程序无法直接设置这两个标志。

---
## 28.17 取消原因常量

| 常量 | 值 | 描述 |
|----------|-------|-------------|
| `REASON_CLICK` | 1 | 用户点击了通知 |
| `REASON_CANCEL` | 2 | 用户滑动清除通知 |
| `REASON_CANCEL_ALL` | 3 | 用户点击了「全部清除」 |
| `REASON_ERROR` | 4 | 通知无效 |
| `REASON_PACKAGE_CHANGED` | 5 | 软件包已更新 |
| `REASON_USER_STOPPED` | 6 | 用户已停止 |
| `REASON_PACKAGE_BANNED` | 7 | 软件包通知已禁用 |
| `REASON_APP_CANCEL` | 8 | 应用调用了 `cancel()` |
| `REASON_APP_CANCEL_ALL` | 9 | 应用调用了 `cancelAll()` |
| `REASON_LISTENER_CANCEL` | 10 | 监听器取消了该通知 |
| `REASON_LISTENER_CANCEL_ALL` | 11 | 监听器取消了所有通知 |
| `REASON_GROUP_SUMMARY_CANCELED` | 12 | 群组摘要被移除 |
| `REASON_GROUP_OPTIMIZATION` | 13 | 重新分组优化 |
| `REASON_PACKAGE_SUSPENDED` | 14 | 软件包被挂起 |
| `REASON_PROFILE_TURNED_OFF` | 15 | 用户配置文件已关闭 |
| `REASON_UNAUTOBUNDLED` | 16 | 从自动捆绑中移除 |
| `REASON_CHANNEL_BANNED` | 17 | 频道重要性设为「无」 |
| `REASON_SNOOZED` | 18 | 用户将通知延后 |
| `REASON_TIMEOUT` | 19 | TTL 已过期 |
| `REASON_CHANNEL_REMOVED` | 20 | 频道已被删除 |
| `REASON_CLEAR_DATA` | 21 | 应用数据已被清除 |
| `REASON_ASSISTANT_CANCEL` | 22 | NAS 取消了该通知 |
| `REASON_LOCKDOWN` | 23 | 设备进入锁定模式 |
| `REASON_BUNDLE_DISMISSED` | 24 | 捆绑通知被解散 |

---
## 28.18 重要性等级行为矩阵

| 重要性 | 声音 | 震动 | 悬浮通知 | 状态栏图标 | 通知栏 | 角标 | 全屏意图 |
|--------|------|------|----------|------------|--------|------|----------|
| 无（0） | 否 | 否 | 否 | 否 | 否 | 否 | 否 |
| 最低（1） | 否 | 否 | 否 | 否 | 是（折叠） | 否 | 否 |
| 低（2） | 否 | 否 | 否 | 是 | 是 | 是 | 否 |
| 默认（3） | 是 | 是 | 否 | 是 | 是 | 是 | 否 |
| 高（4） | 是 | 是 | 是 | 是 | 是 | 是 | 如果已授予 |
| 最高（5） | 是 | 是 | 是 | 是 | 是 | 是 | 是 |

注意：

- 震动行为遵循系统震动设置和渠道配置。
- 悬浮通知可能被「请勿打扰」模式、监听器提示或通知栏展开状态所抑制。
- 全屏意图在 Android 14+ 上需要 `USE_FULL_SCREEN_INTENT` 权限。
- 角标的可见性还取决于启动器的实现。

---
## 28.19 通知系统的演变

| Android 版本 | 主要变更 |
|-------------|---------|
| 1.0 (API 1) | 基本通知，包含图标、标题、文本 |
| 3.0 (API 11) | 引入 `Notification.Builder` |
| 4.1 (API 16) | 可展开通知，`BigTextStyle`，`InboxStyle` |
| 4.3 (API 18) | `NotificationListenerService` API |
| 5.0 (API 21) | 横幅通知（Heads-up notifications）、锁屏通知、`CATEGORY_*`、可见性（visibility） |
| 7.0 (API 24) | 内联回复（Inline reply）、通知分组（bundled notifications）、`MessagingStyle` |
| 8.0 (API 26) | **通知渠道（Notification Channels）**（强制要求）、通知圆点（notification dots）、稍后提醒（snooze） |
| 9.0 (API 28) | `MessagingStyle` 改进、`Person` 类 |
| 10 (API 29) | 气泡通知（Bubble notifications）、`ZenPolicy`、对话快捷方式（conversation shortcuts） |
| 11 (API 30) | 通知栏中的对话分区（Conversation section in shade）、对话渠道（conversation channels）、通知历史 |
| 12 (API 31) | 限制自定义通知样式、禁止通知弹射（notification trampoline） |
| 13 (API 33) | `POST_NOTIFICATIONS` 运行时权限 |
| 14 (API 34) | `USE_FULL_SCREEN_INTENT` 权限、前台服务类型要求 |
| 15 (API 35) | 隐式免打扰规则（Implicit zen rules）、`ZenDeviceEffects`、敏感内容遮蔽（sensitive content redaction） |
| 16 (API 36) | 强制分组（Force grouping）、通知分类（notification classification）、AI 摘要 |
| 17 (API 37) | 丰富的持续通知（`ProgressStyle`、`FLAG_PROMOTED_ONGOING`）、礼貌通知（polite notifications）、上下文模式 + 系统通知规则、扩展的 `Adjustment` 键、电脑控制通知标志 |
## 28.20 富持续通知（Android 17）

### 28.20.1 概述

Android 17 将「富持续通知（Rich Ongoing Notifications，RONs）」从带标记的实验性功能提升为一等交互界面。RON 是一种持续通知，系统可将其从常规通知面板*提升*至更显眼的界面上：状态栏芯片、始终显示（Always-on Display，AOD）和锁屏。该功能由 `api_rich_ongoing` 标记保护：

```
// frameworks/base/core/java/android/app/notification.aconfig (lines 224-229)
flag {
  name: "api_rich_ongoing"
  namespace: "systemui"
  description: "[RONs] Guards new RON-related APIs, including Notification.ProgressStyle"
}
```

### 28.20.2 ProgressStyle

最引人注目的新 API 是 `Notification.ProgressStyle`，一种用于可追踪进度（如拼车接送或外卖订单）的样式。与旧的 `Builder.setProgress(max, progress, indeterminate)` 调用不同，`ProgressStyle` 将进度条建模为一组带颜色的*分段*，并可沿轨道标记*点*：

```java
// frameworks/base/core/java/android/app/Notification.java
//   (ProgressStyle class at line 13936)
Notification.ProgressStyle style = new Notification.ProgressStyle()
        .addProgressSegment(new Notification.ProgressStyle.Segment(560)
                .setColor(Color.GREEN))
        .addProgressSegment(new Notification.ProgressStyle.Segment(440)
                .setColor(Color.LTGRAY))
        .addProgressPoint(new Notification.ProgressStyle.Point(560)
                .setColor(Color.YELLOW))
        .setProgress(300)
        .setProgressTrackerIcon(Icon.createWithResource(ctx, R.drawable.ic_car));
```

`ProgressStyle` 的公开接口包括 `setProgressSegments()` / `addProgressSegment()`、`setProgressPoints()` / `addProgressPoint()`、`setProgress()`、`setProgressIndeterminate()`、`setStyledByProgress()`，以及追踪器/开始/结束图标的设置方法。内部限制将模型上限设为 `MAX_PROGRESS_SEGMENT_LIMIT = 10` 个分段和 `MAX_PROGRESS_POINT_LIMIT = 4` 个点。注意 javadoc 警告：`Builder.setProgress()` 设置的附加信息会被样式*覆盖*，因此两种进度 API 不能合并使用。

### 28.20.3 请求提升

应用通过调用 `Builder.setRequestPromotedOngoing(true)` 来请求提升，该调用会存储 `EXTRA_REQUEST_PROMOTED_ONGOING` 附加信息：

```java
// frameworks/base/core/java/android/app/Notification.java (lines 1838, 6044)
public static final String EXTRA_REQUEST_PROMOTED_ONGOING = "android.requestPromotedOngoing";

public Builder setRequestPromotedOngoing(boolean requestPromotedOngoing) {
    getExtras().putBoolean(EXTRA_REQUEST_PROMOTED_ONGOING, requestPromotedOngoing);
    // ...
}
```

该请求仅为请求。系统使用 `hasPromotableCharacteristics()` 决定是否实际设置 `FLAG_PROMOTED_ONGOING`（值 `0x00040000`；见第 28.16 节）：

```java
// frameworks/base/core/java/android/app/Notification.java (line 3738)
public boolean hasPromotableCharacteristics() {
    return isRequestPromotedOngoing()
            && isOngoingEvent()
            && hasTitle()
            && hasPromotableStyle()
            && !isGroupSummary()
            && !containsCustomViews()
            && !isColorizedRequested();
}
```

因此，只有当通知满足以下条件时才有资格被提升：已请求提升、是持续事件、包含标题、使用可提升样式（`BigTextStyle`、`CallStyle`、`ProgressStyle` 或 `MetricStyle`）、不是群组摘要、没有自定义 `RemoteViews`，且未着色。即使满足这些条件，用户和频道偏好仍可能拒绝提升，这就是 `hasPromotableCharacteristics()` 被文档描述为“必要但不充分”的原因。

### 28.20.4 提升通知规则

系统界面通过一个保留的通知规则（而非临时检查）来驱动提升。`NotificationRule.RESERVED_ID_PROMOTED`（ID 201）是操作系统拥有的规则，用于“突出显示提升的通知”；`RESERVED_ID_PRIORITY_CONVERSATIONS`（ID 202）涵盖优先对话。这些保留 ID 定义在 `frameworks/base/core/java/android/app/NotificationRule.java`（第 69-82 行）中，并将富持续功能连接到下节所述的上下文规则引擎。

### 28.20.5 语义颜色标注

实时更新（Live Updates）可以用*含义*（而非原始颜色）标记通知文本的跨度，由系统选择一套能适应主题化和无障碍转换的配色方案。`Notification.createSemanticStyleAnnotation(int)`（`frameworks/base/core/java/android/app/Notification.java:1039`，由 `api_notification_semantic_style` 标记控制）返回一个携带五种语义角色之一的文本 `Annotation`：

| 常量 | 值 | 含义 |
|------|-----|------|
| `SEMANTIC_STYLE_UNSPECIFIED` | 0 | 无语义角色 |
| `SEMANTIC_STYLE_INFO` | 1 | 中性信息（蓝色） |
| `SEMANTIC_STYLE_SAFE` | 2 | 安全/成功（绿色） |
| `SEMANTIC_STYLE_CAUTION` | 3 | 警告/物理危险（橙色） |
| `SEMANTIC_STYLE_DANGER` | 4 | 危险/停止（红色） |

（常量位于 `Notification.java` 第 967-1009 行。）应用在 `SpannableStringBuilder` 中包裹带有这些标注的文本；由于应用命名的是*角色*而非 RGB 值，平台会将每个角色映射到在 Material You 主题、深色模式和高对比度无障碍设置下仍清晰可读的配色方案。该功能与 `ProgressStyle` 富持续模板（第 28.20.2 节）自然搭配：导航或安全类的实时更新可以在每个设备界面上一致地将“DANGER”渲染为红色，将“SAFE”渲染为绿色。
## 28.21 通知规则与情境模式（Android 17）

### 28.21.1 概述

Android 17 引入了一个系统管理的「通知规则（NotificationRule）」框架，允许用户（以及保留的系统/通知助手所有者）根据情境条件更改通知的呈现方式。该框架由 `nm_contextual_display_launch` 标志保护，描述为“根据用户创建的规则更改通知外观”：

```
// frameworks/base/core/java/android/app/notification.aconfig (lines 299-304)
flag {
  name: "nm_contextual_display_launch"
  namespace: "notifications"
  description: "Changes notification appearance based on user created rules"
}
```

### 28.21.2 NotificationRule

`NotificationRule` 是一个在标志下公开的可序列化规则对象：

```java
// frameworks/base/core/java/android/app/NotificationRule.java (line 62)
@FlaggedApi(Flags.FLAG_NM_CONTEXTUAL_DISPLAY_LAUNCH)
public final class NotificationRule implements Parcelable {
    public static final int RESERVED_ID_PROMOTED = 201;
    public static final int RESERVED_ID_PRIORITY_CONVERSATIONS = 202;
    public static final int RESERVED_ID_STATIC_BUNDLES = 203;
    public static final int RESERVED_ID_IMPORTANT_NOTIFICATIONS = 204;
    // ...
}
```

每条规则包含：

- **过滤器**（`getFilters()`）：一组 `Filter` 对象。如果通知匹配*任何一个*过滤器（逻辑 OR），则匹配该规则；在一个过滤器内，所有条件必须同时成立（逻辑 AND）。过滤器可以匹配包含/排除的包、联系人和会话级别、类别、快捷方式 ID 以及关键字。
- **条件**（`getConditions()`）：控制规则何时激活的时段和位置条件。
- **操作**（`getAction()`）：对匹配的通知执行的操作——覆盖声音、设置灯光颜色、允许通知突破情境模式，或将其路由到动态分组中。
- **身份标识**：一个整数 ID（用户拥有的规则使用 ID 100-200；ID 201-204 为操作系统和通知助手保留），外加一个 `editIntentAction`，以便设置可以深层链接到规则的编辑器。

规则完全持久化，并参与备份与恢复，因此用户的自定义规则能够在重启和设备迁移后保持不变。

### 28.21.3 ContextualMode

这部分在「勿扰（DND）」方面的体现是 `ContextualMode`，它是一个公开类，表示一个情境激活的模式：

```java
// frameworks/base/core/java/android/app/modes/ContextualMode.java (line 44)
@FlaggedApi(Flags.FLAG_ENABLE_DND_SYNC)
public final class ContextualMode implements Parcelable {
    public String getId();
    public int getType();
    public int getState();
}
```

情境模式是旧版 `AutomaticZenRule` 的抽象化：每个模式都有一个 ID、一个类型和一个激活状态，并且通知可以被授予“突破”特定模式的权限。

### 28.21.4 突破机制与新的调整键

通知助手通过 Android 17 新增的「调整（Adjustment）」键（见第 28.4.5 节）来影响规则和模式。与情境显示相关的关键键如下：

| 键 | 类型 | 说明 |
|-----|------|--------|
| `KEY_NOTIFICATION_RULES` | 规则 ID 列表 | 此通知当前匹配的规则 |
| `KEY_MODE_BREAKTHROUGH_LIST` | 模式 ID 列表 | 此通知可跳过的模式 |
| `KEY_BREAKTHROUGH_ALL_MODES` | 布尔值 | 跳过所有激活的模式 |
| `KEY_SOUND` | Uri | 在通知提醒前播放的声音/振动 |
| `KEY_LIGHT` | ColorInt | 闪烁的通知灯光颜色 |
| `KEY_HIGHLIGHT` | 布尔值 | 通知是否应高亮显示 |
| `KEY_DYNAMIC_BUNDLE` | DynamicBundle | 将通知添加到的动态分组 |

这些键在 `frameworks/base/core/java/android/service/notification/Adjustment.java`（第 246-300 行）中声明，并且都带有 `@FlaggedApi(FLAG_NM_CONTEXTUAL_DISPLAY_LAUNCH)` 注解。当某个情境键不再受支持（例如其功能标志被关闭）时，NMS 会撤消该调整，以防止过时的建议持续影响通知。

### 28.21.5 规则管道图

```mermaid
flowchart TD
    A["Notification enqueued"] --> B["NAS evaluates rules<br/>+ contextual modes"]
    B --> C{"Matches a NotificationRule?"}
    C -->|"No"| D["Normal ranking + display"]
    C -->|"Yes"| E["Emit Adjustment<br/>(KEY_NOTIFICATION_RULES, etc.)"]
    E --> F{"Action type?"}
    F -->|"Sound / Light / Highlight"| G["Override attention effects"]
    F -->|"Mode breakthrough"| H["Allow bypass of contextual modes"]
    F -->|"Dynamic bundle"| I["Route into dynamic bundle"]
    G --> D
    H --> D
    I --> D
```

---
## 28.22 礼貌通知（Polite Notifications）（Android 17）

### 28.22.1 概述

礼貌通知使通知流逐渐变安静，以便突发的提醒不会反复以便最大音量打扰用户。该逻辑在 `NotificationAttentionHelper` 中实现为一个「礼貌策略（PolitenessStrategy）」：

```java
// frameworks/base/services/core/java/com/android/server/notification/
//   NotificationAttentionHelper.java (line 1365)
abstract static class PolitenessStrategy {
    static final int POLITE_STATE_DEFAULT = 0;  // full attention
    static final int POLITE_STATE_POLITE = 1;   // reduced volume
    static final int POLITE_STATE_MUTED = 2;    // no sound/vibration
    // ...
}
```

状态为 `POLITE_STATE_POLITE` 的通知会以降低的音量发出提醒，而 `POLITE_STATE_MUTED` 则完全抑制声音和振动。注意力辅助工具在决定是否振动、发出声音或闪烁（第28.10节）时会调用 `getPolitenessState(record)`。

### 28.22.2 策略

`NotificationAttentionHelper` 在 `createPolitenessStrategy()`（第286行）中构建其策略。存在两种具体策略：

- **`StrategyPerApp`**（第1550行）：按应用（以及按渠道）跟踪礼貌状态，因此某个健谈的应用会被独立于其他应用而静音。
- **`StrategyAvalanche`**（第1611行）：包装了按应用策略，并增加了跨应用的「雪崩（Avalanche）」处理。当设备检测到通知雪崩（例如从飞行模式重新连接后），它会应用一个共享的 `cross_app_common_key`，以便整个突发的通知被共同平息，而不是每个应用独立处理。

雪崩超时以及礼貌/静音的音量级别是可配置的；在构造时根据设备配置选择策略。

### 28.22.3 在 Android 17 中的正式化

礼貌通知在多个标志下推出，Android 17 移除了这些标志，将该功能正式化为始终开启。16 到 17 的变更集移除了 `polite_notifications_attn_update` 和 `cross_app_polite_notifications`，并去掉了仅用于测试的 `FLAG_POLITE_NOTIFICATIONS` 禁用，确认该功能现在是默认行为而非实验性功能。
## 28.23 AI 摘要（Android 17）

### 28.23.1 概述

Android 17 允许「通知助理服务（Notification Assistant Service）」对通知进行摘要——将冗长的对话或繁复的提醒折叠为一段由 AI 生成的简短摘要。该功能受 `nm_summarization` 标志（「允许 NAS 对通知进行摘要」）保护，并通过 `KEY_SUMMARIZATION` 调整键传递：

```
// frameworks/base/core/java/android/app/notification.aconfig (lines 166-171)
flag {
  name: "nm_summarization"
  namespace: "systemui"
  description: "Allows the NAS to summarize notifications"
}
```

### 28.23.2 摘要调整

助理通过发出一个包含 `Adjustment.KEY_SUMMARIZATION` 的 `Adjustment` 来附加摘要：

```java
// frameworks/base/core/java/android/service/notification/Adjustment.java (line 239)
public static final String KEY_SUMMARIZATION = "key_summarization";
```

`KEY_SUMMARIZATION` 是默认允许的键之一（`DEFAULT_ALLOWED_ADJUSTMENTS`，第 28.4.5 节），因此有特权的 NAS 无需额外选择加入即可使用它。在 SystemUI 端，`SummarizationDecorator` 负责渲染摘要；变更集注明了摘要最多可显示五行，并在首次使用时包含该功能的引导教程。配套的 `nm_summarization_all` 标志将摘要功能扩展至更广泛的通知集。

### 28.23.3 计算机控制通知

Android 17 还在 `Notification` 上新增了 `FLAG_COMPUTER_CONTROL`（值 `0x00080000`），当通知与计算机控制（Computer Control）会话关联时由系统设置：

```java
// frameworks/base/core/java/android/app/Notification.java (line 799)
/** @hide */
public static final int FLAG_COMPUTER_CONTROL = 0x00080000;
```

该标志是内部使用的——应用无法直接设置——它让通知栏及下游界面能够识别代表计算机控制会话生成的通知，从而可以一致地展示和审计这些通知。
## 28.24 动手实践

### 28.24.1 通过 ADB 查看活跃通知

转储当前通知状态：

```bash
adb shell dumpsys notification
```

该命令会输出大量信息，包括：

- 所有活跃通知及其键、频道和重要性。
- 排名信息。
- 监听器状态。
- 请勿打扰（Do Not Disturb，DND）配置。
- 贪睡（Snooze）状态。

若仅查看通知列表：

```bash
adb shell dumpsys notification --noredact | grep -A 5 "NotificationRecord"
```

### 28.24.2 转储通知频道

```bash
adb shell dumpsys notification channels
```

或针对特定软件包：

```bash
adb shell dumpsys notification channels com.example.myapp
```

### 28.24.3 查看请勿打扰（DND）状态

```bash
adb shell dumpsys notification zen
```

或通过设置命令：

```bash
adb shell settings get global zen_mode
# 0 = off, 1 = priority, 2 = total silence, 3 = alarms
```

### 28.24.4 使用通知 Shell 命令

通知管理器服务（NotificationManagerService，NMS）包含一个 shell 命令接口：

```bash
# List all notification channels for a package
adb shell cmd notification list_channels com.example.myapp 0

# Post a test notification
adb shell cmd notification post -t "Test" "tag" "Hello from shell"

# Snooze a notification
adb shell cmd notification snooze --for 60000 <key>

# Unsnooze a notification
adb shell cmd notification unsnooze <key>
```

源码：`frameworks/base/services/core/java/com/android/server/notification/NotificationShellCmd.java`

### 28.24.5 从代码发送通知

```java
// Minimal notification with a channel
NotificationChannel channel = new NotificationChannel(
        "demo_channel",
        "Demo Channel",
        NotificationManager.IMPORTANCE_DEFAULT);
NotificationManager nm = getSystemService(NotificationManager.class);
nm.createNotificationChannel(channel);

Notification notification = new Notification.Builder(this, "demo_channel")
        .setSmallIcon(R.drawable.ic_notification)
        .setContentTitle("Hello")
        .setContentText("This is a test notification")
        .setAutoCancel(true)
        .build();
nm.notify(1, notification);
```

### 28.24.6 发送会话通知

```java
// 1. Create a sharing shortcut
ShortcutInfo shortcut = new ShortcutInfo.Builder(context, "contact_jane")
        .setLongLived(true)
        .setShortLabel("Jane")
        .setPerson(new Person.Builder()
                .setName("Jane")
                .setKey("jane_key")
                .build())
        .setIntent(new Intent(Intent.ACTION_DEFAULT))
        .build();
ShortcutManager sm = getSystemService(ShortcutManager.class);
sm.addDynamicShortcuts(List.of(shortcut));

// 2. Create channel
NotificationChannel channel = new NotificationChannel(
        "messages", "Messages", NotificationManager.IMPORTANCE_HIGH);
nm.createNotificationChannel(channel);

// 3. Build conversation notification
Person sender = new Person.Builder()
        .setName("Jane")
        .setKey("jane_key")
        .setIcon(Icon.createWithResource(context, R.drawable.avatar_jane))
        .build();

Notification.MessagingStyle style = new Notification.MessagingStyle(me)
        .addMessage("Hey, are you free tonight?", System.currentTimeMillis(), sender);

Notification notification = new Notification.Builder(this, "messages")
        .setSmallIcon(R.drawable.ic_message)
        .setShortcutId("contact_jane")
        .setStyle(style)
        .setCategory(Notification.CATEGORY_MESSAGE)
        .build();
nm.notify(100, notification);
```

### 28.24.7 创建气泡通知

```java
// Build upon the conversation notification above
Intent bubbleIntent = new Intent(context, ChatActivity.class)
        .putExtra("contact", "jane");
PendingIntent bubblePendingIntent = PendingIntent.getActivity(
        context, 0, bubbleIntent,
        PendingIntent.FLAG_MUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);

Notification.BubbleMetadata bubble = new Notification.BubbleMetadata.Builder(
        bubblePendingIntent,
        Icon.createWithResource(context, R.drawable.avatar_jane))
    .setDesiredHeight(600)
    .setAutoExpandBubble(false)
    .setSuppressNotification(false)
    .build();

Notification notification = new Notification.Builder(this, "messages")
        .setSmallIcon(R.drawable.ic_message)
        .setShortcutId("contact_jane")
        .setStyle(style)
        .setBubbleMetadata(bubble)
        .build();
nm.notify(100, notification);
```

### 28.24.8 实现 NotificationListenerService

```java
public class MyNotificationListener extends NotificationListenerService {

    @Override
    public void onNotificationPosted(StatusBarNotification sbn) {
        Log.d("NLS", "Posted: " + sbn.getKey()
                + " pkg=" + sbn.getPackageName()
                + " title=" + sbn.getNotification().extras
                        .getString(Notification.EXTRA_TITLE));
    }

    @Override
    public void onNotificationRemoved(StatusBarNotification sbn,
            RankingMap rankingMap, int reason) {
        Log.d("NLS", "Removed: " + sbn.getKey() + " reason=" + reason);
    }

    @Override
    public void onNotificationRankingUpdate(RankingMap rankingMap) {
        Log.d("NLS", "Ranking update received");
    }
}
```

AndroidManifest.xml：
```xml
<service
    android:name=".MyNotificationListener"
    android:permission="android.permission.BIND_NOTIFICATION_LISTENER_SERVICE"
    android:exported="true">
    <intent-filter>
        <action android:name=
            "android.service.notification.NotificationListenerService" />
    </intent-filter>
</service>
```

用户必须在 **设置 > 通知 > 通知访问权限** 中手动启用该监听器。

### 28.24.9 通过编程管理 DND

```java
NotificationManager nm = getSystemService(NotificationManager.class);

// Check if the app has DND access
if (nm.isNotificationPolicyAccessGranted()) {
    // Set DND to priority-only
    nm.setInterruptionFilter(
            NotificationManager.INTERRUPTION_FILTER_PRIORITY);

    // Configure DND policy
    NotificationManager.Policy policy = new NotificationManager.Policy(
            NotificationManager.Policy.PRIORITY_CATEGORY_CALLS
                | NotificationManager.Policy.PRIORITY_CATEGORY_MESSAGES,
            NotificationManager.Policy.PRIORITY_SENDERS_CONTACTS,
            NotificationManager.Policy.PRIORITY_SENDERS_CONTACTS);
    nm.setNotificationPolicy(policy);
}
```

### 28.24.10 追踪通知管道

为通知服务启用详细日志：

```bash
adb shell setprop log.tag.NotificationService VERBOSE
adb shell setprop log.tag.NotificationRecord DEBUG
adb shell setprop log.tag.ZenModeHelper DEBUG
adb shell setprop log.tag.NotifAttentionHelper DEBUG
adb shell setprop log.tag.RankingHelper DEBUG
```

然后通过以下命令监控：

```bash
adb logcat -s NotificationService NotificationRecord ZenModeHelper \
    NotifAttentionHelper RankingHelper
```

### 28.24.11 查看通知历史记录

Android 11+ 存储了通知历史：

```bash
adb shell dumpsys notification history
```

或通过设置界面：**设置 > 通知 > 通知历史记录**。

### 28.24.12 测试贪睡行为

```bash
# Snooze a notification for 60 seconds
adb shell cmd notification snooze --for 60000 "0|com.example.app|1|null|10088"

# List snoozed notifications
adb shell dumpsys notification snoozed
```

### 28.24.13 调试气泡问题

```bash
# Check if bubbles are enabled globally
adb shell settings get global notification_bubbles

# Check per-app bubble preference
adb shell dumpsys notification | grep -A 3 "bubble"

# Enable bubble logging
adb shell setprop log.tag.BubbleExtractor DEBUG
adb shell setprop log.tag.Bubbles DEBUG
```

### 28.24.14 观察通知效果

调试通知为何发出声音/振动或未发出：

```bash
adb shell setprop log.tag.NotifAttentionHelper VERBOSE
adb logcat -s NotifAttentionHelper
```

通知注意力辅助程序（Attention Helper）会详细记录其嗡嗡-哔哔-闪烁决策的原因，包括 DND 抑制、监听器提示和“仅提醒一次”标志。

### 28.24.15 通知架构探索脚本

```bash
#!/bin/bash
# Explore the notification subsystem source structure
NOTIF_DIR="frameworks/base/services/core/java/com/android/server/notification"

echo "=== Core Service Files ==="
wc -l $NOTIF_DIR/NotificationManagerService.java
wc -l $NOTIF_DIR/NotificationRecord.java
wc -l $NOTIF_DIR/PreferencesHelper.java
wc -l $NOTIF_DIR/ZenModeHelper.java
wc -l $NOTIF_DIR/RankingHelper.java

echo ""
echo "=== Signal Extractors ==="
grep -l "implements NotificationSignalExtractor" $NOTIF_DIR/*.java

echo ""
echo "=== All Files ==="
ls $NOTIF_DIR/*.java | wc -l
echo "files in the notification server package"
```

### 28.24.16 关键源文件汇总

| 文件 | 行数 | 角色 |
|------|-------|------|
| `NotificationManagerService.java` | ~16,500 | 核心服务 |
| `NotificationRecord.java` | ~2,200 | 服务端通知封装 |
| `PreferencesHelper.java` | ~3,300 | 频道与群组存储 |
| `ZenModeHelper.java` | ~3,000 | DND 状态机 |
| `ZenModeFiltering.java` | ~570 | DND 拦截决策 |
| `RankingHelper.java` | ~200 | 信号提取编排器 |
| `NotificationAttentionHelper.java` | ~2,000 | 声音、振动、指示灯、礼貌策略 |
| `GroupHelper.java` | ~2,100 | 自动分组/强制分组逻辑 |
| `SnoozeHelper.java` | ~630 | 贪睡状态管理 |
| `ShortcutHelper.java` | ~350 | 会话快捷方式查询 |
| `ManagedServices.java` | ~2,500 | 监听器/辅助服务生命周期 |
| `ValidateNotificationPeople.java` | ~720 | 联系人解析 |
| `BubbleExtractor.java` | ~230 | 气泡资格判定 |
| `ImportanceExtractor.java` | ~58 | 重要性计算 |
| `ZenModeExtractor.java` | ~67 | DND 拦截信号 |
| `NotificationShellCmd.java` | ~800 | ADB shell 接口 |
| `NotificationStackScrollLayout.java` | ~5,000+ | SystemUI 通知面板容器 |
| `BubbleController.java` | ~2,000+ | WM Shell 气泡管理 |

---

### 28.24.17 监控自动分组

当单个软件包中的独立群组过多时，自动分组会将同一软件包的通知合并为一个组。观察此行为：

```bash
adb shell setprop log.tag.GroupHelper DEBUG
adb logcat -s GroupHelper
```

当某个软件包的稀疏群组数量超过 `AUTOGROUP_SPARSE_GROUPS_AT_COUNT`（值为6），且每个群组的子项少于3个时，会自动触发分组。自动分组摘要使用键 `"ranker_group"`（或当强制分组激活时，使用前缀为 `"Aggregate_"` 的聚合群组键）。

### 28.24.18 验证频道配置

要验证应用的通知频道是否正确配置，请使用设置 shell 命令：

```bash
# List all channels for a package and user
adb shell cmd notification list_channels <package_name> <user_id>

# Example
adb shell cmd notification list_channels com.google.android.gm 0
```

你也可以直接检查频道重要性：

```bash
adb shell dumpsys notification | grep -A 10 "com.your.package"
```

### 28.24.19 使用自定义提取器测试完整管道

虽然第三方应用无法扩展信号提取器管道，但你可以在 eng 构建版本上为测试目的修改配置：

```xml
<!-- Modify frameworks/base/core/res/res/values/config.xml -->
<string-array name="config_notificationSignalExtractors">
    <!-- Add your custom extractor here -->
    <item>com.android.server.notification.NotificationChannelExtractor</item>
    <!-- ... existing extractors ... -->
    <item>com.example.MyCustomExtractor</item>
</string-array>
```

自定义提取器必须实现 `NotificationSignalExtractor`，并位于 `system_server` 类路径中。

### 28.24.20 前台服务通知约束

前台服务（Foreground Service, FGS）通知具有特殊约束：

```bash
# Check FGS notification flags
adb shell dumpsys notification | grep "FLAG_FOREGROUND_SERVICE"
```

关键行为：

- 用户无法关闭 FGS 通知（它们带有 `FLAG_NO_CLEAR` 标志）。
- 如果频道重要性为 MIN 或 NONE，则提升至 LOW。
- 在服务运行期间，应用无法取消 FGS 通知。
- 从 Android 14 开始，系统强制要求 FGS 通知必须可见（重要性 > NONE），否则会拒绝启动 FGS。

### 28.24.21 通知权限（Android 13+）

从 Android 13（API 33）开始，发布通知需要 `POST_NOTIFICATIONS` 运行时权限。`PermissionHelper` 负责跟踪该权限：

```bash
# Check if a package has notification permission
adb shell dumpsys notification permissions | grep "com.your.package"
```

目标 API 33+ 的应用必须在运行时请求此权限。已存在（从旧 API 级别升级）的应用如果已有通知频道，则会自动获得权限授予。
## 总结

Android 通知系统是一个深度分层的管道，它将简单的 `notify()` 调用转化为经过精心排序、策略过滤、注意力管理的用户体验。本章的关键架构见解如下：

1. **通知管理器服务（NotificationManagerService）** 是核心枢纽。它超过 16500 行代码，协调权限检查、频道（channel）查找、信号提取、排序、免打扰（Do Not Disturb, DND）过滤、注意力效果以及监听器分发。

2. **信号提取器（signal extractor）管道** 提供了模块化、可扩展的架构。每个提取器将特定信号写入 `NotificationRecord`，并且系统可以通过向 XML 配置中添加新的提取器来扩展。

3. **通知频道（Notification channels）** 将控制权转移到用户手中。一旦创建，频道设置归用户所有，应用程序无法以编程方式覆盖它们。

4. **免打扰（Do Not Disturb）** 并非单个开关，而是一个规则引擎。多个 `AutomaticZenRule` 对象可以同时激活，每个对象都有自己的 `ZenPolicy`。`ZenModeHelper` 将它们合并为一个单一的有效策略。

5. **对话通知（Conversation notifications）** 通过 `MessagingStyle` + 共享快捷方式（sharing shortcuts）+ `Person` 数据获得一流待遇，从而支持优先级区域和气泡（bubbles）等功能。

6. **气泡（Bubbles）** 桥接了通知系统和窗口管理器。资格判定在 NMS 中完成，但 UI 生命周期由 WM Shell 的 `BubbleController` 管理。

7. **系统 UI（SystemUI）的通知管道** 通过一系列协调器、过滤器、排序器和 `NotificationStackScrollLayout`，将原始的 `StatusBarNotification` 对象转换为渲染后的通知面板（shade）。

8. **线程模型** 经过精心设计：Binder 调用到达 Binder 池，处理在 `mNotificationLock` 下的处理程序线程（handler thread）上进行，重新排序考虑在单独线程上运行。这防止了通知系统阻塞主线程或导致死锁。

9. **自动分组（Auto-grouping）** 和 **强制分组（force grouping）** 确保即使应用程序未正确分组其通知，通知面板也能保持整洁。`GroupHelper` 处理传统的自动分组（2 条以上未分组通知）和激进的强制分组（6 个以上稀疏组）。

10. **注意力效果（Attention effects）**（声音、振动、LED、横幅通知）由 `NotificationAttentionHelper` 中的复杂决策树确定，该树考虑了重要性、DND 状态、监听器提示、组提醒行为以及 `FLAG_ONLY_ALERT_ONCE` 标志。

11. **通知历史（Notification history）** 在两个层级维护：用于 `getHistoricalNotifications()` 的内存环形缓冲区存档，以及用于设置通知历史 UI 的持久化 SQLite 数据库。

12. **Android 17 新增了四个层面。** 丰富的持续通知（`Notification.ProgressStyle` 和系统设置的 `FLAG_PROMOTED_ONGOING`）将可追踪的持续通知提升到状态栏、AOD 和锁屏。礼貌通知（`NotificationAttentionHelper` 中的 `PolitenessStrategy`）逐步静默爆发式提醒。通知规则和上下文模式框架（`NotificationRule`、`ContextualMode` 以及扩展的 `Adjustment` 键）允许用户和助手根据上下文更改呈现方式。AI 摘要（`KEY_SUMMARIZATION`）折叠冗长的通知，而 `FLAG_COMPUTER_CONTROL` 标记由计算机控制会话产生的通知。
## 源文件索引

为方便查阅，本章讨论的完整源文件集合如下：

**服务端（system_server）：**
```
frameworks/base/services/core/java/com/android/server/notification/
    NotificationManagerService.java        -- Central service (16,500+ lines)
    NotificationRecord.java               -- Server-side notification wrapper
    PreferencesHelper.java                -- Channel and group storage
    RankingHelper.java                    -- Signal extraction orchestrator
    RankingConfig.java                    -- Ranking configuration interface
    RankingHandler.java                   -- Ranking thread handler
    ZenModeHelper.java                    -- DND state machine
    ZenModeFiltering.java                 -- DND intercept logic
    ZenModeConditions.java                -- DND rule conditions
    ZenModeExtractor.java                 -- DND signal extractor
    ZenModeEventLogger.java               -- DND metrics
    NotificationAttentionHelper.java      -- Sound, vibration, LED
    GroupHelper.java                       -- Auto-grouping
    SnoozeHelper.java                     -- Snooze management
    ShortcutHelper.java                   -- Conversation shortcuts
    ManagedServices.java                  -- Listener/assistant lifecycle
    ConditionProviders.java               -- DND condition providers
    ValidateNotificationPeople.java       -- Contact resolution
    NotificationSignalExtractor.java      -- Extractor interface
    NotificationChannelExtractor.java     -- Channel resolution
    NotificationAdjustmentExtractor.java  -- NAS adjustments
    BubbleExtractor.java                  -- Bubble eligibility
    ImportanceExtractor.java              -- Importance calculation
    PriorityExtractor.java               -- Priority extraction
    VisibilityExtractor.java              -- Lockscreen visibility
    BadgeExtractor.java                   -- App badge control
    CriticalNotificationExtractor.java    -- Critical notification detection
    NotificationTimeComparator.java       -- Time-based sorting
    GlobalSortKeyComparator.java          -- Final sort by global key
    NotificationShellCmd.java             -- ADB shell interface
    NotificationHistoryManager.java       -- Persistent history
    NotificationHistoryDatabase.java      -- SQLite history storage
    NotificationUsageStats.java           -- Usage statistics
    NotificationBackupHelper.java         -- Backup/restore
    PermissionHelper.java                 -- POST_NOTIFICATIONS permission
    AlertRateLimiter.java                 -- Rate limiting
    TimeToLiveHelper.java                 -- TTL management
    VibratorHelper.java                   -- Vibration effect creation
```

**SDK API（应用端）：**
```
frameworks/base/core/java/android/app/
    Notification.java                     -- Notification data model (ProgressStyle, RON flags)
    NotificationManager.java              -- Public API
    NotificationChannel.java              -- Channel configuration
    NotificationChannelGroup.java         -- Channel grouping
    NotificationRule.java                 -- System notification rules (Android 17)
    INotificationManager.aidl             -- Binder interface
    notification.aconfig                  -- Notification feature flags
    modes/ContextualMode.java             -- Contextual DND mode (Android 17)

frameworks/base/core/java/android/service/notification/
    NotificationListenerService.java      -- Listener API
    NotificationAssistantService.java     -- Assistant API
    ConditionProviderService.java         -- DND condition API
    StatusBarNotification.java            -- Parcelable wrapper
    ZenPolicy.java                        -- Per-rule DND policy
    ZenModeConfig.java                    -- DND configuration
    Adjustment.java                       -- NAS adjustment data (expanded keys in Android 17)
```

**SystemUI：**
```
frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/
    stack/NotificationStackScrollLayout.java   -- Main shade container
    stack/StackScrollAlgorithm.java            -- Position calculation
    stack/NotificationSectionsManager.kt       -- Section management
    stack/NotificationPriorityBucket.kt        -- Priority buckets
    stack/NotificationSwipeHelper.java         -- Swipe-to-dismiss
    ConversationNotifications.kt               -- Conversation handling
    DynamicPrivacyController.java              -- Lockscreen privacy
```

**WM Shell 气泡：**
```
frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/bubbles/
    BubbleController.java                      -- Main bubble coordinator
    BubbleData.java                            -- Bubble data model
    Bubble.java                                -- Single bubble state
    BubbleExpandedView.java                    -- Expanded bubble view
    BubbleTaskView.kt                          -- Embedded activity
    BubblePositioner.java                      -- Position calculations
    BubbleDataRepository.kt                    -- Persistence
```

**配置：**
```
frameworks/base/core/res/res/values/config.xml
    config_notificationSignalExtractors     -- Extractor pipeline order
```