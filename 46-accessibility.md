# 第46章：无障碍（Accessibility）
## 46.1 无障碍架构

Android的无障碍框架是平台最复杂的子系统之一。它提供了一种机制，使具有视觉、运动、听觉和认知障碍的用户能够与设备上的每一个应用进行交互，即使是那些开发者从未预料到此类用途的应用。该架构围绕三大支柱设计：**事件观测**、**内容内省**和**动作注入**。

在最高层次上，无障碍框架连接了三类参与者：

1. **应用**（View 和 ViewGroup）：生成 `AccessibilityEvent` 并以其内容作为 `AccessibilityNodeInfo` 对象的树形结构暴露出来。
2. **AccessibilityManagerService**（AMS）：集中式的系统服务，负责路由事件、管理服务绑定并执行安全策略。
3. **无障碍服务**：消费事件、检查视图树并代表用户执行操作。TalkBack、Switch Access 和 Voice Access 是部署最广泛的示例。

### 46.1.1 高层数据流

下图展示了从 View 状态变更到无障碍服务响应的核心数据流：

```mermaid
sequenceDiagram
    participant View as View (App Process)
    participant VRI as ViewRootImpl
    participant AM as AccessibilityManager (Client Library)
    participant AMS as AccessibilityManagerService (system_server)
    participant SP as SecurityPolicy
    participant Svc as AccessibilityService (e.g. TalkBack)

    View->>VRI: requestSendAccessibilityEvent()
    VRI->>AM: sendAccessibilityEvent(event)
    AM->>AMS: sendAccessibilityEvent(event, userId)
    AMS->>SP: canDispatchAccessibilityEventLocked()
    SP-->>AMS: allowed / denied
    AMS->>AMS: dispatchAccessibilityEventLocked()
    AMS->>Svc: onAccessibilityEvent(event)
    Note over Svc: Service processes event
    Svc->>AMS: findAccessibilityNodeInfoByViewId()
    AMS->>VRI: IAccessibilityInteractionConnection
    VRI-->>AMS: AccessibilityNodeInfo tree
    AMS-->>Svc: AccessibilityNodeInfo tree
    Svc->>AMS: performAction(ACTION_CLICK)
    AMS->>VRI: performAccessibilityAction()
    VRI->>View: performClick()
```

### 46.1.2 三个核心类

无障碍框架围绕三个核心类展开，每个 AOSP 开发者都必须理解：

**AccessibilityManagerService** 是中央协调器。定义于：
```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    AccessibilityManagerService.java
```

它在 `system_server` 中运行并实现 `IAccessibilityManager` AIDL 接口。该类声明揭示了其多重角色：

```java
// AccessibilityManagerService.java, line 256
public class AccessibilityManagerService extends IAccessibilityManager.Stub
        implements AbstractAccessibilityServiceConnection.SystemSupport,
        AccessibilityUserState.ServiceInfoChangeListener,
        AccessibilityWindowManager.AccessibilityEventSender,
        AccessibilitySecurityPolicy.AccessibilityUserManager,
        SystemActionPerformer.SystemActionsChangedListener,
        SystemActionPerformer.DisplayUpdateCallBack, ProxyManager.SystemSupport {
```

在 Android 17 中，它约有 7600 行，是较大的系统服务之一。

**AccessibilityService** 是所有无障碍服务扩展的抽象基类。定义于：
```
frameworks/base/core/java/android/accessibilityservice/AccessibilityService.java
```

服务在自己的进程中运行，并通过 Binder 与 AMS 通信。每个服务在 XML 元数据文件中声明其能力，并接收与其配置的事件类型和包过滤器匹配的事件。

**AccessibilityNodeInfo** 表示无障碍树中的单个节点。定义于：
```
frameworks/base/core/java/android/view/accessibility/AccessibilityNodeInfo.java
```

在 Android 17 中，它约有 9200 行，是无障碍框架中最丰富的数据结构，携带文本内容、边界、动作、集合信息、范围信息和树关系。

### 46.1.3 组件架构图

```mermaid
graph TB
    subgraph "Application Process"
        View["View / ViewGroup"]
        VRI["ViewRootImpl"]
        AMClient["AccessibilityManager<br/>(client proxy)"]
    end

    subgraph "system_server Process"
        AMS["AccessibilityManagerService"]
        SecPol["AccessibilitySecurityPolicy"]
        WinMgr["AccessibilityWindowManager"]
        UserState["AccessibilityUserState"]
        InputFilter["AccessibilityInputFilter"]
        MagCtrl["MagnificationController"]
        SysAction["SystemActionPerformer"]
        KeyDisp["KeyEventDispatcher"]
        TraceM["AccessibilityTraceManager"]
    end

    subgraph "Service Process (e.g., TalkBack)"
        A11ySvc["AccessibilityService"]
        A11yCache["AccessibilityCache"]
    end

    View --> VRI
    VRI --> AMClient
    AMClient -->|"Binder IPC"| AMS
    AMS --> SecPol
    AMS --> WinMgr
    AMS --> UserState
    AMS --> InputFilter
    AMS --> MagCtrl
    AMS --> SysAction
    AMS --> KeyDisp
    AMS --> TraceM
    AMS -->|"Binder IPC"| A11ySvc
    A11ySvc --> A11yCache
    A11ySvc -->|"findNodeInfo /<br/>performAction"| AMS
    InputFilter --> MagCtrl
```

### 46.1.4 AccessibilityNodeInfo 详解

Android UI 层次结构中的每个 `View` 都能够生成自身的 `AccessibilityNodeInfo` 快照。当无障碍服务查询窗口内容时，它们看到的就是这个快照。该节点携带丰富的信息：

| 属性类别 | 示例 |
|-----------|------|
| 标识 | `viewIdResourceName`、`className`、`packageName` |
| 文本 | `text`、`contentDescription`、`hintText`、`tooltipText` |
| 状态 | `isChecked`、`isEnabled`、`isFocused`、`isSelected`、`isPassword` |
| 几何 | `boundsInScreen`、`boundsInParent`、`boundsInWindow` |
| 树结构 | `parentNodeId`、`childNodeIds`、`labeledBy`、`labelFor` |
| 动作 | `AccessibilityAction` 列表（点击、长按、滚动等） |
| 集合信息 | 列表/网格的 `CollectionInfo` 和 `CollectionItemInfo` |
| 范围信息 | 滑动条/进度条的 `RangeInfo` |
| 附加数据 | 用于自定义键值对的 `Bundle` 扩展 |

节点 ID 方案使用由两个 32 位 ID 组成的 64 位值：

```java
// AccessibilityNodeInfo.java
public static final long UNDEFINED_NODE_ID =
    makeNodeId(UNDEFINED_ITEM_ID, UNDEFINED_ITEM_ID);

public static final long ROOT_NODE_ID =
    makeNodeId(ROOT_ITEM_ID, AccessibilityNodeProvider.HOST_VIEW_ID);
```

`makeNodeId` 函数将视图 ID 和虚拟后代 ID 打包成一个 `long` 值。这支持了 `AccessibilityNodeProvider`，它允许单个 `View` 将自身报告为一个虚拟节点树——对于绘制多个交互元素的自定义视图至关重要。

### 46.1.5 AccessibilityNodeInfo 动作

`AccessibilityNodeInfo` 中的动作系统允许无障碍服务与 UI 交互。标准动作以位掩码常量（用于旧版兼容）和 `AccessibilityAction` 对象（用于较新 API）定义：

```java
// AccessibilityNodeInfo.java -- legacy action constants
public static final int ACTION_FOCUS       = 1;        // 1 << 0
public static final int ACTION_CLICK       = 1 << 4;   // 0x00000010
public static final int ACTION_LONG_CLICK  = 1 << 5;   // 0x00000020
public static final int ACTION_SELECT      = 1 << 2;   // 0x00000004
public static final int ACTION_SCROLL_FORWARD  = 1 << 12;
public static final int ACTION_SCROLL_BACKWARD = 1 << 13;
public static final int ACTION_SET_TEXT    = 1 << 21;
```

`AccessibilityAction` 类封装了动作 ID 和可选标签，允许自定义动作与标准动作一起暴露给服务。

### 46.1.6 预取策略

现代 Android 为无障碍节点遍历提供了复杂的预取策略。这些策略在 `AccessibilityNodeInfo` 上声明为标志：

```java
public static final int FLAG_PREFETCH_ANCESTORS = 1;
public static final int FLAG_PREFETCH_SIBLINGS = 1 << 1;
public static final int FLAG_PREFETCH_DESCENDANTS_HYBRID = 1 << 2;
public static final int FLAG_PREFETCH_DESCENDANTS_DEPTH_FIRST = 1 << 3;
public static final int FLAG_PREFETCH_DESCENDANTS_BREADTH_FIRST = 1 << 4;
```

混合策略在递归前预取根节点的子节点，这在延迟和完整性之间提供了良好的平衡。深度优先和广度优先策略彼此互斥，也与混合策略互斥；组合不兼容的策略会触发 `IllegalArgumentException`。

---
## 46.2 辅助功能管理器服务（AccessibilityManagerService）

`AccessibilityManagerService`（AMS）是 Android 辅助功能子系统的核心。它是一个在 `system_server` 进程中运行的系统服务，在系统启动时由 `SystemServer.startOtherServices()` 启动，并注册在名称 `Context.ACCESSIBILITY_SERVICE` 下。

源代码位置：
```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    AccessibilityManagerService.java
```

### 46.2.1 主要职责

AMS 有七项主要职责：

1. **事件分发** —— 接收来自应用的 `AccessibilityEvent`，并将其路由到已绑定的辅助功能服务。
2. **服务生命周期** —— 绑定、管理并解绑辅助功能服务。
3. **安全执行** —— 确保事件仅分发给授权的服务，且服务只能访问其被允许看到的内容。
4. **窗口管理** —— 维护辅助功能窗口树，该树与窗口管理器的窗口列表是并行的结构。
5. **输入过滤** —— 当触摸探索或放大等功能启用时，在输入管道中安装一个 `AccessibilityInputFilter`。
6. **放大协调** —— 管理 `MagnificationController`，它同时处理全屏和窗口内放大。
7. **用户状态管理** —— 维护每个用户的辅助功能偏好、已启用的服务以及快捷方式配置。

### 46.2.2 关键内部组件

AMS 委托给多个协作类：

```mermaid
graph LR
    AMS["AccessibilityManagerService"]

    AMS --> SecPol["AccessibilitySecurityPolicy"]
    AMS --> WinMgr["AccessibilityWindowManager"]
    AMS --> UserState["AccessibilityUserState"]
    AMS --> UiAuto["UiAutomationManager"]
    AMS --> ProxyMgr["ProxyManager"]
    AMS --> TraceM["AccessibilityTraceManager"]
    AMS --> MagCtrl["MagnificationController"]
    AMS --> MagProc["MagnificationProcessor"]
    AMS --> InputFilter["AccessibilityInputFilter"]
    AMS --> KeyDisp["KeyEventDispatcher"]
    AMS --> FPDisp["FingerprintGestureDispatcher"]
    AMS --> SysPerf["SystemActionPerformer"]
    AMS --> CapMgr["CaptioningManagerImpl"]

    style AMS fill:#e1f5fe
```

**AccessibilitySecurityPolicy**（约 800 行）是门卫。它决定：

- 事件是否可以分发给给定服务
- 服务是否可以检索窗口内容
- 跨配置文件事件应报告哪个包名
- 非辅助功能分类的服务是否应触发警告

安全策略维护一个事件类型的位掩码，这些事件的源 `AccessibilityNodeInfo` 应被保留：

```java
// AccessibilitySecurityPolicy.java, line 70
private static final int KEEP_SOURCE_EVENT_TYPES =
    AccessibilityEvent.TYPE_VIEW_CLICKED
    | AccessibilityEvent.TYPE_VIEW_FOCUSED
    | AccessibilityEvent.TYPE_VIEW_HOVER_ENTER
    | AccessibilityEvent.TYPE_VIEW_HOVER_EXIT
    | AccessibilityEvent.TYPE_VIEW_LONG_CLICKED
    | AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED
    | AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED
    | AccessibilityEvent.TYPE_WINDOWS_CHANGED
    | AccessibilityEvent.TYPE_VIEW_SELECTED
    | AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED
    | AccessibilityEvent.TYPE_VIEW_TEXT_SELECTION_CHANGED
    | AccessibilityEvent.TYPE_VIEW_SCROLLED
    | AccessibilityEvent.TYPE_VIEW_ACCESSIBILITY_FOCUSED
    | AccessibilityEvent.TYPE_VIEW_ACCESSIBILITY_FOCUS_CLEARED
    | AccessibilityEvent.TYPE_VIEW_TEXT_TRAVERSED_AT_MOVEMENT_GRANULARITY
    | AccessibilityEvent.TYPE_VIEW_TARGETED_BY_SCROLL;
```

不在此位掩码中的事件，在传递给服务之前会剥离其源节点，从而防止未授权的内容抓取。

**AccessibilityWindowManager** 维护辅助功能窗口树。它跟踪：

- 全局交互连接（跨用户窗口）
- 每个用户的交互连接
- 活动窗口和辅助功能聚焦窗口
- 画中画窗口

**AccessibilityUserState** 保存每个用户的配置：

- 已绑定和正在绑定的服务列表（`mBoundServices`）
- 已启用的服务组件名称
- 每种快捷方式类型的分配
- 放大模式偏好
- 软键盘显示模式

### 46.2.3 事件分发管道

事件分发管道是辅助功能框架中性能最关键的路径。让我们追踪一个事件从产生到传递的全过程。

**步骤 1：事件产生。** 一个 `View` 调用 `sendAccessibilityEvent()` 或 `sendAccessibilityEventUnchecked()`。事件通过父视图上的 `requestSendAccessibilityEvent()` 向上传播，允许父视图增强或阻止事件。

**步骤 2：跨进程传递。** 事件到达 `ViewRootImpl`，它通过客户端 `AccessibilityManager` 调用到服务端 AMS（通过 Binder）：

```java
// AccessibilityManagerService.java, line 1617
public void sendAccessibilityEvent(AccessibilityEvent event, int userId) {
```

**步骤 3：安全校验。** AMS 解析调用用户，验证报告的包名，并检查分发权限：

```java
// AccessibilityManagerService.java, lines 1647-1653
resolvedUserId = mSecurityPolicy
    .resolveCallingUserIdEnforcingPermissionsLocked(userId);
event.setPackageName(mSecurityPolicy.resolveValidReportedPackageLocked(
    event.getPackageName(), UserHandle.getCallingAppId(),
    resolvedUserId, getCallingPid()));
```

**步骤 4：窗口状态更新。** 对于影响窗口跟踪的事件（如 `TYPE_WINDOW_STATE_CHANGED`），AMS 要求 WindowManager 为辅助功能重新计算窗口：

```java
// AccessibilityManagerService.java, line 1698
wm.computeWindowsForAccessibility(displayId);
```

**步骤 5：分发给服务。** 实际分发调用 `notifyAccessibilityServicesDelayedLocked()` 两次 —— 一次用于同步请求该事件类型的服务（交互式），另一次用于异步请求的服务（观察式）：

```java
// AccessibilityManagerService.java, line 1716
private void dispatchAccessibilityEventLocked(AccessibilityEvent event) {
    if (mProxyManager.isProxyedDisplay(event.getDisplayId())) {
        mProxyManager.sendAccessibilityEventLocked(event);
    } else {
        notifyAccessibilityServicesDelayedLocked(event, false);
        notifyAccessibilityServicesDelayedLocked(event, true);
    }
    mUiAutomationManager.sendAccessibilityEventLocked(event);
}
```

**步骤 6：输入过滤器通知。** 如果安装了输入过滤器（用于触摸探索或放大），事件也会转发给它：

```java
// AccessibilityManagerService.java, line 1663
if (mHasInputFilter && mInputFilter != null) {
    mMainHandler.sendMessage(obtainMessage(
        AccessibilityManagerService::sendAccessibilityEventToInputFilter,
        this, AccessibilityEvent.obtain(event)));
}
```

下图描绘了这一管道：

```mermaid
flowchart TD
    A[View.sendAccessibilityEvent] --> B[ViewRootImpl]
    B --> C[AccessibilityManager.sendAccessibilityEvent]
    C -->|Binder IPC| D[AMS.sendAccessibilityEvent]
    D --> E{PiP window?}
    E -->|Yes| F[Remap windowId to PiP]
    E -->|No| G[Resolve userId]
    F --> G
    G --> H[Validate packageName]
    H --> I{canDispatchEvent?}
    I -->|No| Z[Event dropped]
    I -->|Yes| J[Update active/focused window]
    J --> K{TYPE_WINDOW_STATE_CHANGED?}
    K -->|Yes| L[computeWindowsForAccessibility]
    K -->|No| M[dispatchAccessibilityEventLocked]
    L --> N{Window available?}
    N -->|No| O["Postpone event<br/>500ms timeout"]
    N -->|Yes| M
    M --> P["notifyServicesDelayed<br/>non-interactive"]
    M --> Q["notifyServicesDelayed<br/>interactive"]
    M --> R[UiAutomation.sendEvent]
    D --> S{InputFilter installed?}
    S -->|Yes| T[Forward to InputFilter]
    S -->|No| U[Skip]

    style D fill:#e1f5fe
    style M fill:#c8e6c9
```

### 46.2.4 AMS 初始化

`AccessibilityManagerService` 的构造函数揭示了它创建的所有协作对象：

```java
// AccessibilityManagerService.java, line 642
public AccessibilityManagerService(Context context) {
    super(PermissionEnforcer.fromContext(context));
    mContext = context;
    mPowerManager = context.getSystemService(PowerManager.class);
    mWindowManagerService =
        LocalServices.getService(WindowManagerInternal.class);
    mTraceManager = AccessibilityTraceManager.getInstance(
        mWindowManagerService.getAccessibilityController(), this, mLock);
    mMainHandler = new MainHandler(mContext.getMainLooper());
    mActivityTaskManagerService =
        LocalServices.getService(ActivityTaskManagerInternal.class);
    mPackageManager = mContext.getPackageManager();
    // Security policy + window tracking
    mSecurityPolicy = new AccessibilitySecurityPolicy(
        policyWarningUIController, mContext, this,
        LocalServices.getService(PackageManagerInternal.class));
    mA11yWindowManager = new AccessibilityWindowManager(
        mLock, mMainHandler, mWindowManagerService,
        this, mSecurityPolicy, this, mTraceManager);
    mA11yDisplayListener = new AccessibilityDisplayListener(...);
    // Magnification
    mMagnificationController = new MagnificationController(
        this, mLock, mContext,
        new MagnificationScaleProvider(mContext),
        Executors.newSingleThreadExecutor(),
        mContext.getMainLooper());
    mMagnificationProcessor =
        new MagnificationProcessor(mMagnificationController);
    // Additional collaborators
    mCaptioningManagerImpl = new CaptioningManagerImpl(mContext);
    mProxyManager = new ProxyManager(mLock, mA11yWindowManager,
        mContext, mMainHandler, mUiAutomationManager, this);
    mFlashNotificationsController = new FlashNotificationsController(mContext);
    mUmi = LocalServices.getService(UserManagerInternal.class);
    mInputManager = context.getSystemService(InputManager.class);

    if (UserManager.isVisibleBackgroundUsersEnabled()) {
        mVisibleBgUserIds = new SparseBooleanArray();
        mUmi.addUserVisibilityListener((u, v) -> onUserVisibilityChanged(u, v));
    } else {
        mVisibleBgUserIds = null;
    }
    // Hearing-device call routing notification controller (flag-gated)
    if (com.android.settingslib.flags.Flags
            .hearingDevicesInputRoutingControl()) {
        mHearingDeviceNotificationController =
            new HearingDevicePhoneCallNotificationController(context);
    } else {
        mHearingDeviceNotificationController = null;
    }
    init();
}
```

在 Android 17 中，构造函数连接了两个旧版本中此时未包含的协作对象：`ProxyManager`（用于代理拥有的虚拟显示器上的辅助功能，详见 46.2.16 节）和一个 `UserManagerInternal`（`mUmi`）句柄，该句柄既用于可见后台用户监听器，也用于后续检查高级保护模式用户限制（46.12 节）。请注意，`FullScreenMagnificationController` 不再在这里创建——它由 `MagnificationController` 拥有并延迟构造。

在 `init()` 过程中，AMS 注册广播接收器、设置内容观察者以监听辅助功能相关设置变更，并注册它所能处理的键盘按键手势集合：

```java
// AccessibilityManagerService.java, line 693
private void init() {
    mSecurityPolicy.setAccessibilityWindowManager(mA11yWindowManager);
    registerBroadcastReceivers();
    mAccessibilityContentObserver =
        new AccessibilityContentObserver(mMainHandler);
    mAccessibilityContentObserver.register(mContext.getContentResolver());

    List<Integer> supportedGestures = new ArrayList<>();
    if (enableColorInversionKeyGestures()) {
        supportedGestures.add(
            KeyGestureEvent.KEY_GESTURE_TYPE_TOGGLE_DISPLAY_COLOR_INVERSION);
    }
    if (enableSelectToSpeakKeyGestures()) {
        supportedGestures.add(
            KeyGestureEvent.KEY_GESTURE_TYPE_ACTIVATE_SELECT_TO_SPEAK);
    }
    supportedGestures.add(KeyGestureEvent.KEY_GESTURE_TYPE_TOGGLE_MAGNIFICATION);
    if (enableTalkbackKeyGestures()) {
        supportedGestures.add(
            KeyGestureEvent.KEY_GESTURE_TYPE_TOGGLE_SCREEN_READER);
    }
    supportedGestures.add(KeyGestureEvent.KEY_GESTURE_TYPE_TOGGLE_VOICE_ACCESS);
    if (enableA11yTopRowShortcut()) {
        supportedGestures.add(
            KeyGestureEvent.KEY_GESTURE_TYPE_TOGGLE_TOP_ROW_ACCESSIBILITY_KEY);
    }
    if (!supportedGestures.isEmpty()) {
        mInputManager.registerKeyGestureEventHandler(
            supportedGestures, mKeyGestureEventHandler);
    }
    disableAccessibilityMenuToMigrateIfNeeded();
}
```

这个初始化序列展示了 AMS 在启动时如何连接到输入系统、设置数据库和窗口管理器。与 Android 16 相比，其中两个关键手势——切换放大和切换语音访问——现在是无条件注册的，而不是受功能标志控制，这反映了这些功能的键盘快捷键已经发布。之前用于控制它们的标志 `enableTalkbackAndMagnifierKeyGestures` 和 `enableVoiceAccessKeyGestures` 已被移除。剩余的标志（`enableColorInversionKeyGestures`、`enableSelectToSpeakKeyGestures`、`enableTalkbackKeyGestures`、`enableA11yTopRowShortcut`）继续控制较新的添加项，包括 46.10 节中描述的顶行辅助功能键。

### 46.2.5 LocalService 接口

AMS 通过 `AccessibilityManagerInternal` 暴露出一个内部接口，供 `system_server` 内的其他系统服务使用：

```java
// AccessibilityManagerService.java, line 479
private static final class LocalServiceImpl
    extends AccessibilityManagerInternal {

    @Override
    public void setImeSessionEnabled(
        SparseArray<IAccessibilityInputMethodSession> sessions,
        boolean enabled) { ... }

    @Override
    public void unbindInput() { ... }

    @Override
    public void bindInput() { ... }

    @Override
    public void createImeSession(ArraySet<Integer> ignoreSet) { ... }

    @Override
    public void startInput(
        IRemoteAccessibilityInputConnection connection,
        EditorInfo editorInfo, boolean restarting) { ... }

    @Override
    public void performSystemAction(int actionId) { ... }
}
```

该接口允许 `InputMethodManagerService` 与辅助功能服务协调输入法会话管理，并允许其他系统服务通过辅助功能框架触发系统动作。

### 46.2.6 窗口状态变更事件的推迟

事件分发管道中的一个值得注意的细节是 `TYPE_WINDOW_STATE_CHANGED` 事件的推迟逻辑。当某个应用报告窗口状态变更，但相应的窗口尚未在辅助功能窗口列表中注册时（应用进程与 WindowManagerService 之间的竞争条件），AMS 会将事件推迟最多 500 毫秒：

```java
// AccessibilityManagerService.java, line 281
private static final int
    POSTPONE_WINDOW_STATE_CHANGED_EVENT_TIMEOUT_MILLIS = 500;
```

当 `WINDOWS_CHANGE_ADDED` 事件到达时，AMS 检查是否有挂起的推迟事件与新窗口匹配，并将它们分发：

```java
// AccessibilityManagerService.java, line 5249
public void sendAccessibilityEventForCurrentUserLocked(AccessibilityEvent event) {
    if (event.getWindowChanges() == AccessibilityEvent.WINDOWS_CHANGE_ADDED) {
        sendPendingWindowStateChangedEventsForAvailableWindowLocked(
            event.getRealWindowId());
    }
    sendAccessibilityEventLocked(event, mCurrentUserId);
}
```

注意，在 Android 17 中，此查找基于 `event.getRealWindowId()` 而非逻辑窗口 ID，这对于画中画窗口很重要，因为其可见窗口 ID 被重新映射。

### 46.2.7 服务绑定

辅助功能服务使用标准的 Android `bindService()` 机制进行绑定，并有一个关键的安全约束：只有声明了 `android.permission.BIND_ACCESSIBILITY_SERVICE` 权限的服务才能被绑定。

绑定生命周期由 `AccessibilityServiceConnection` 管理：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    AccessibilityServiceConnection.java
```

这个类扩展了 `AbstractAccessibilityServiceConnection`，后者提供了辅助功能服务和 UiAutomation 连接的公共行为。抽象基类实现了 `IAccessibilityServiceConnection.Stub`，意味着它是服务调用的服务端 Binder 端点。

```mermaid
classDiagram
    class IAccessibilityServiceConnection {
        <<AIDL Stub>>
    }

    class AbstractAccessibilityServiceConnection {
        <<abstract>>
        +Context mContext
        +SystemSupport mSystemSupport
        +WindowManagerInternal mWindowManagerService
        +AccessibilityWindowManager mA11yWindowManager
        +findAccessibilityNodeInfoByViewId()
        +findAccessibilityNodeInfosByText()
        +performAccessibilityAction()
        +takeScreenshot()
    }

    class AccessibilityServiceConnection {
        +WeakReference~AccessibilityUserState~ mUserStateWeakReference
        +int mUserId
        +Intent mIntent
        +bindLocked()
        +unbindLocked()
    }

    class ProxyAccessibilityServiceConnection {
        +registerServiceOnDeviceLocked()
    }

    class UiAutomationManager {
        +sendAccessibilityEventLocked()
    }

    IAccessibilityServiceConnection <|-- AbstractAccessibilityServiceConnection
    AbstractAccessibilityServiceConnection <|-- AccessibilityServiceConnection
    AbstractAccessibilityServiceConnection <|-- ProxyAccessibilityServiceConnection
```

连接持有一个对 `AccessibilityUserState` 的弱引用，以避免循环引用，因为用户状态维护了绑定服务的列表：

```java
// AccessibilityServiceConnection.java, line 98
final WeakReference<AccessibilityUserState> mUserStateWeakReference;
```

### 46.2.8 安全模型

辅助功能框架拥有广泛的安全模型，因为辅助功能服务被赋予了非凡的能力——它们可以读取屏幕内容、观察用户输入并注入操作。安全控制措施包括：

1. **权限要求**：服务必须在其清单中声明 `android.permission.BIND_ACCESSIBILITY_SERVICE`。
2. **明确的用户同意**：用户必须在设置中明确启用每个服务。一个确认对话框会警告所授予的能力。
3. **事件过滤**：`AccessibilitySecurityPolicy.canDispatchAccessibilityEventLocked()` 检查事件是否应分发给当前用户的服务。
4. **包名验证**：报告的应用包名会被验证，以防止恶意应用模拟来自其他包的事件：
   ```java
   mSecurityPolicy.resolveValidReportedPackageLocked(
       event.getPackageName(), UserHandle.getCallingAppId(),
       resolvedUserId, getCallingPid());
   ```
5. **源节点剥离**：对于不在 `KEEP_SOURCE_EVENT_TYPES` 中的事件类型，在分发前会移除源 `AccessibilityNodeInfo`，阻止服务查询其不应访问的内容。
6. **非辅助功能工具通知**：未被归类为辅助功能工具（通过其元数据中的 `accessibilityTool="true"`）的服务会触发一个持久化通知警告用户。这由 `PolicyWarningUIController` 控制：
   ```
   frameworks/base/services/accessibility/java/com/android/server/accessibility/
       PolicyWarningUIController.java
   ```
7. **增强确认模式（ECM）**：`EnhancedConfirmationManager` 为辅助功能服务的激活提供额外的验证层，特别是针对侧载应用。AMS 在启用服务前会咨询它（`AccessibilityManagerService.java`，第 5634 行）。
8. **按用户隔离**：每个用户拥有独立的辅助功能状态，通过 `AccessibilityUserState` 管理。配置文件父级与其托管配置文件共享辅助功能状态。
9. **高级保护模式（AAPM）**：Android 17 新增，当设备所有者启用高级保护模式时，可以指示 AMS 完全禁非工具类辅助功能服务。此集成在 46.12 节中详细描述。

### 46.2.9 锁与线程模型

AMS 使用单个锁（`mLock`）进行所有状态同步。在执行期间不能持有锁的操作（例如对服务进程的 Binder 调用）使用一种重新同步模式——它们在加锁状态下复制所需状态，释放锁，然后进行对外调用。

AMS 在主处理器上处理事件以确保串行化：

```java
// AccessibilityManagerService.java, line 5258
private void sendAccessibilityEventLocked(AccessibilityEvent event, int userId) {
    // Resync to avoid calling out with the lock held
    event.setEventTime(SystemClock.uptimeMillis());
    mMainHandler.sendMessage(obtainMessage(
        AccessibilityManagerService::sendAccessibilityEvent,
        this, event, userId));
}
```

这确保了事件分发、窗口状态更新和服务通知在主线程上以确定顺序发生。

### 46.2.10 AMS Shell 命令

AMS 通过 `AccessibilityShellCommand` 暴露一个 Shell 命令接口，用于调试和测试：

```bash
# List enabled accessibility services
adb shell cmd accessibility get-enabled-services

# Enable an accessibility service
adb shell settings put secure enabled_accessibility_services \
    com.google.android.marvin.talkback/\
    com.google.android.marvin.talkback.TalkBackService

# Check if touch exploration is enabled
adb shell settings get secure touch_exploration_enabled

# Dump accessibility state
adb shell dumpsys accessibility
```

`dumpsys accessibility` 命令对于调试尤其有价值。它打印当前用户状态、所有绑定服务及其能力、辅助功能窗口列表、放大状态和输入过滤器状态。

### 46.2.11 闪光通知

`FlashNotificationsController` 为聋哑或听力障碍用户提供视觉通知提醒：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    FlashNotificationsController.java
```

启用后，当有通知、闹钟或其他提醒事件发生时，它会闪烁摄像头 LED 或屏幕。该控制器监控音频播放配置，并将闹钟/通知声音映射为闪光模式。闪光原因分类如下：

```java
AccessibilityManager.FLASH_REASON_ALARM
AccessibilityManager.FLASH_REASON_PREVIEW
```

此功能通过 `Settings.System.CAMERA_FLASH_NOTIFICATION` 和 `Settings.System.SCREEN_FLASH_NOTIFICATION` 配置。

### 46.2.12 指纹手势调度器（FingerprintGestureDispatcher）

对于带有后置指纹传感器的设备，辅助功能服务可以捕获传感器上的滑动手势：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    FingerprintGestureDispatcher.java
```

调度器向指纹 HAL 注册，并将手势事件路由到声明了 `flagRequestFingerprintGestures` 的服务：

```java
// FingerprintGestureDispatcher.java, line 36
public class FingerprintGestureDispatcher
    extends IFingerprintClientActiveCallback.Stub
    implements Handler.Callback {
```

这使得 TalkBack 可以使用指纹滑动进行导航（在传感器上向上/向下滑动以滚动浏览项目），而无需用户触摸屏幕。

### 46.2.13 系统动作执行器（SystemActionPerformer）

`SystemActionPerformer` 使辅助功能服务能够触发系统级操作，如返回、主页、打开通知栏和截图：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    SystemActionPerformer.java
```

它同时支持旧的全局动作 ID（由较老的服务使用）和更新的基于 `RemoteAction` 的系统动作注册 API（由 SystemUI 使用）：

```java
// SystemActionPerformer.java -- supported use cases:
// 1. Legacy: service calls performGlobalAction(GLOBAL_ACTION_BACK)
// 2. Modern: SystemUI registers actions, service discovers and triggers them
// 3. Hybrid: Service uses new API to find actions, falls back to legacy IDs
```

可用的系统动作包括：

| 动作 | 描述 |
|--------|-------------|
| `GLOBAL_ACTION_BACK` | 模拟返回键 |
| `GLOBAL_ACTION_HOME` | 模拟主页键 |
| `GLOBAL_ACTION_RECENTS` | 打开最近应用屏幕 |
| `GLOBAL_ACTION_NOTIFICATIONS` | 打开通知栏 |
| `GLOBAL_ACTION_QUICK_SETTINGS` | 打开快速设置 |
| `GLOBAL_ACTION_POWER_DIALOG` | 显示电源菜单 |
| `GLOBAL_ACTION_TOGGLE_SPLIT_SCREEN` | 切换分屏 |
| `GLOBAL_ACTION_LOCK_SCREEN` | 锁定屏幕 |
| `GLOBAL_ACTION_TAKE_SCREENSHOT` | 截取屏幕截图 |

### 46.2.14 辅助功能跟踪管理器（AccessibilityTraceManager）

`AccessibilityTraceManager` 提供全面的跟踪功能，用于调试辅助功能交互：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    AccessibilityTraceManager.java
```

跟踪类别定义为标志：

```java
// AccessibilityTrace.java
FLAGS_ACCESSIBILITY_MANAGER           // AMS-side operations
FLAGS_ACCESSIBILITY_MANAGER_CLIENT    // Client-side calls
FLAGS_ACCESSIBILITY_SERVICE_CLIENT    // Service-side calls
FLAGS_ACCESSIBILITY_SERVICE_CONNECTION // Service connection events
FLAGS_ACCESSIBILITY_INTERACTION_CONNECTION // Window queries
FLAGS_WINDOW_MANAGER_INTERNAL         // WM interactions
FLAGS_FINGERPRINT                     // Fingerprint gesture events
FLAGS_INPUT_FILTER                    // Input filter operations
FLAGS_MAGNIFICATION_CONNECTION        // Magnification events
FLAGS_PACKAGE_BROADCAST_RECEIVER      // Package change events
FLAGS_USER_BROADCAST_RECEIVER         // User change events
```

当跟踪启用时，每次 Binder 调用、事件分发和状态转换都会记录完整的参数值。这对于诊断服务、AMS 和应用之间复杂的交互错误非常宝贵。

可以在每个日志点检查跟踪状态：

```java
if (mTraceManager.isA11yTracingEnabledForTypes(FLAGS_ACCESSIBILITY_MANAGER)) {
    mTraceManager.logTrace(LOG_TAG + ".sendAccessibilityEvent",
        FLAGS_ACCESSIBILITY_MANAGER,
        "event=" + event + ";userId=" + userId);
}
```

### 46.2.15 多用户与可见后台用户

AMS 通过 `mUserStates` 稀疏数组维护每个用户的辅助功能状态。当当前用户更改时，AMS 会切换辅助功能状态：

```java
// AccessibilityManagerService.java
@GuardedBy("mLock")
@VisibleForTesting
final SparseArray<AccessibilityUserState> mUserStates = new SparseArray<>();
```

最近的 Android 版本支持可见后台用户（例如，在汽车多显示器设备上）。AMS 通过以下方式跟踪这些用户：

```java
@GuardedBy("mLock")
@Nullable // only set when device supports visible background users
private final SparseBooleanArray mVisibleBgUserIds;
```

当后台用户变为可见时，他们的辅助功能服务需要激活。`mVisibleBgUserIds` 跟踪确保来自可见后台用户窗口的事件被分发给正确的服务集合。

### 46.2.16 代理管理器（ProxyManager）

`ProxyManager` 支持由代理连接（例如远程桌面或投屏场景）拥有的虚拟显示器上的辅助功能：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    ProxyManager.java
```

代理显示器有自己的辅助功能服务连接（`ProxyAccessibilityServiceConnection`），它们独立于主显示器的服务运行。来自代理显示器的事件通过代理管理器而不是正常的事件管道进行分发。

### 46.2.17 输入法集成

AMS 与输入法管理器集成以支持辅助功能输入法。辅助功能服务可以通过 `IAccessibilityInputMethodSession` 提供自己的输入法会话，支持：

- 盲文键盘输入
- 摩斯电码输入
- 基于开关的文本输入

集成通过 `LocalServiceImpl` 接口管理：

```java
// AccessibilityManagerService inner class
@Override
public void setImeSessionEnabled(
    SparseArray<IAccessibilityInputMethodSession> sessions,
    boolean enabled) { ... }

@Override
public void startInput(
    IRemoteAccessibilityInputConnection connection,
    EditorInfo editorInfo, boolean restarting) { ... }
```

---
## 46.3 TalkBack 与屏幕阅读器

TalkBack 是 Android 内置的屏幕阅读器，也是该平台上最重要的无障碍服务。尽管 TalkBack 本身以 Google 应用（不在 AOSP 核心中）的形式发布，但它所依赖的框架完全位于 AOSP 中。理解 TalkBack 的交互模型有助于阐明 `AccessibilityService` API 的能力和限制。

### 46.3.1 屏幕阅读器在 Android 上的工作原理

Android 上的屏幕阅读器通过以下循环运行：

```mermaid
stateDiagram-v2
    [*] --> Listening
    Listening --> EventReceived: onAccessibilityEvent
    EventReceived --> TreeQuery: getSource / getRootInActiveWindow
    TreeQuery --> NodeAnalysis: Traverse AccessibilityNodeInfo tree
    NodeAnalysis --> SpeechOutput: Speak content description / text
    SpeechOutput --> UserInput: Wait for gesture
    UserInput --> ActionInjection: performAction on target node
    ActionInjection --> Listening: Action complete

    state EventReceived {
        TYPE_VIEW_FOCUSED --> ProcessFocus
        TYPE_WINDOW_STATE_CHANGED --> ProcessWindow
        TYPE_VIEW_TEXT_CHANGED --> ProcessText
        TYPE_VIEW_SCROLLED --> ProcessScroll
    }
```

1. **事件接收**：TalkBack 从 AMS 接收 `AccessibilityEvent`。它会配置其 `AccessibilityServiceInfo`，请求所有事件类型并检索窗口内容。

2. **树查询**：当事件指示有意义的状态变化（焦点移动、窗口改变、文本更新）时，TalkBack 从事件源或活动窗口的根节点开始查询无障碍树。

3. **内容处理**：TalkBack 分析 `AccessibilityNodeInfo` 树以决定要朗读的内容。它考虑以下因素：
   - `contentDescription`（自定义视图始终优先使用）
   - `text`（适用于 `TextView` 派生的小部件）
   - `hintText`（适用于空输入字段）
   - `roleDescription`（用于自定义语义）
   - 集合和范围信息
   - 状态描述（`stateDescription`）

4. **语音合成**：内容通过 Android 的 `TextToSpeech` API 合成，并通过音频系统朗读。

5. **触觉和音频反馈**：导航事件产生耳标（短音频提示）和触觉反馈，以提供非视觉上下文。

6. **手势导航**：在触摸浏览模式下，用户通过滑动（左/右在元素之间移动，上/下更改导航粒度）和双击来激活元素。

### 46.3.2 AccessibilityService 生命周期

`AccessibilityService` 扩展了 `android.app.Service`，当用户启用时由系统绑定。生命周期回调如下：

```java
// AccessibilityService.java (simplified)
public abstract class AccessibilityService extends Service {

    // Called when the system connects to the service
    protected void onServiceConnected() { }

    // Called for each accessibility event matching the service's filters
    public abstract void onAccessibilityEvent(AccessibilityEvent event);

    // Called when the system wants to interrupt the service's feedback
    public abstract void onInterrupt();

    // Called when a gesture is detected (if service requests gestures)
    protected boolean onGesture(AccessibilityGestureEvent gestureEvent) {
        return false;
    }

    // Called for key events (if service requests key event filtering)
    protected boolean onKeyEvent(KeyEvent event) { return false; }
}
```

### 46.3.3 通过 XML 元数据进行服务配置

每个无障碍服务在其清单条目引用的 XML 文件中声明其配置：

```xml
<service
    android:name=".MyAccessibilityService"
    android:permission="android.permission.BIND_ACCESSIBILITY_SERVICE">
    <intent-filter>
        <action android:name=
            "android.accessibilityservice.AccessibilityService" />
    </intent-filter>
    <meta-data
        android:name="android.accessibilityservice"
        android:resource="@xml/accessibility_service_config" />
</service>
```

XML 配置文件指定：

```xml
<accessibility-service
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:accessibilityEventTypes="typeAllMask"
    android:accessibilityFeedbackType="feedbackSpoken"
    android:accessibilityFlags="flagReportViewIds
        |flagRetrieveInteractiveWindows
        |flagRequestTouchExplorationMode
        |flagRequestFilterKeyEvents
        |flagRequestMultiFingerGestures"
    android:canRetrieveWindowContent="true"
    android:canRequestTouchExplorationMode="true"
    android:canRequestFilterKeyEvents="true"
    android:canPerformGestures="true"
    android:canTakeScreenshot="true"
    android:notificationTimeout="100"
    android:settingsActivity=".SettingsActivity"
    android:isAccessibilityTool="true" />
```

关键标志包括：

| 标志 | 目的 |
|------|---------|
| `flagReportViewIds` | 在 `AccessibilityNodeInfo` 中包含资源 ID |
| `flagRetrieveInteractiveWindows` | 查询多个窗口 |
| `flagRequestTouchExplorationMode` | 启用触摸浏览模式 |
| `flagRequestFilterKeyEvents` | 在分发前接收按键事件 |
| `flagRequestMultiFingerGestures` | 接收多指手势 |
| `flagRequestAccessibilityButton` | 显示无障碍按钮 |
| `flagServiceHandlesDoubleTap` | 在浏览期间拦截双击 |
| `flagSendMotionEvents` | 接收原始运动事件 |
| `isAccessibilityTool` | 抑制非无障碍工具警告 |

### 46.3.4 窗口内容遍历

当屏幕阅读器需要完整理解当前屏幕时，它从根节点开始遍历无障碍树：

```java
AccessibilityNodeInfo root = getRootInActiveWindow();
if (root != null) {
    traverseTree(root);
    root.recycle();
}

void traverseTree(AccessibilityNodeInfo node) {
    // Process this node
    processNode(node);

    // Recurse into children
    for (int i = 0; i < node.getChildCount(); i++) {
        AccessibilityNodeInfo child = node.getChild(i);
        if (child != null) {
            traverseTree(child);
            child.recycle();
        }
    }
}
```

每次 `getChild()` 调用都是一次到应用进程的 Binder IPC（除非节点被缓存）。为了减轻这种开销，预取系统（在第 46.1.6 节中描述）会主动获取相关节点。

### 46.3.5 AccessibilityCache

服务维护一个 `AccessibilityCache` 以减少 Binder 往返：

```
frameworks/base/core/java/android/view/accessibility/AccessibilityCache.java
```

缓存存储 `AccessibilityNodeInfo` 和 `AccessibilityWindowInfo` 对象，当事件指示缓存数据可能过时时，缓存会失效。缓存失效事件包括 `TYPE_WINDOW_CONTENT_CHANGED`、`TYPE_WINDOW_STATE_CHANGED` 和 `TYPE_WINDOWS_CHANGED`。

```mermaid
flowchart LR
    A[Service requests node] --> B{In cache?}
    B -->|Yes| C[Return cached node]
    B -->|No| D[Binder IPC to app]
    D --> E[App creates AccessibilityNodeInfo]
    E --> F[Return to service]
    F --> G[Store in cache]
    G --> C

    H[AccessibilityEvent arrives] --> I{Invalidation event?}
    I -->|Yes| J[Invalidate affected cache entries]
    I -->|No| K[No cache action]
```

### 46.3.6 盲文显示器支持

新版 Android 包含 `BrailleDisplayConnection`，它允许无障碍服务与可刷新的盲文显示器通信：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    BrailleDisplayConnection.java
```

这使得 TalkBack 能够将内容输出到盲文硬件并接收盲文键盘输入，从而支持聋盲用户。

---
## 46.4 开关控制（Switch Access）

开关控制是 Android 基于扫描的无障碍服务，能让严重运动障碍的用户通过一个或多个实体开关（按钮、键盘按键或蓝牙设备）与设备交互。

### 46.4.1 工作原理

与依赖触摸浏览的 TalkBack 不同，开关控制以扫描模式逐个（或成组）高亮显示界面元素。用户激活开关以选择当前高亮的元素。

扫描模式包括：

| 模式 | 说明 |
|------|------|
| **自动扫描（Auto-scan）** | 元素按可配置的时间间隔自动高亮 |
| **逐项扫描（Step scanning）** | 一个开关前进到下一个元素，另一个开关进行选择 |
| **分组选择（Group selection）** | 元素分为多个组；用户通过选择组来逐步缩小范围 |

```mermaid
stateDiagram-v2
    [*] --> Scanning
    Scanning --> Highlighting: Timer tick / Switch press
    Highlighting --> Selected: Select switch pressed
    Selected --> ActionMenu: Show action menu
    ActionMenu --> PerformAction: User picks action
    PerformAction --> Scanning: Action executed

    state Scanning {
        GroupScan --> ItemScan: Group selected
        ItemScan --> GroupScan: All items scanned
    }
```

### 46.4.2 实现架构

开关控制作为一个 `AccessibilityService` 运行，并使用与 TalkBack 相同的 API。其独特行为集中在以下方面：

1. **按键事件拦截（Key Event Interception）**：开关控制请求 `flagRequestFilterKeyEvents` 来捕获开关按下事件（这些事件来自外部输入设备，表现为按键事件）。

2. **叠加层绘制（Overlay Drawing）**：使用 `TYPE_ACCESSIBILITY_OVERLAY` 窗口在可扫描元素周围绘制高亮矩形。该窗口类型仅适用于无障碍服务。

3. **节点扫描（Node Scanning）**：遍历无障碍树，构建可操作节点的平面列表，然后按配置的扫描顺序遍历这些节点。

4. **操作菜单（Action Menus）**：当元素被选中时，开关控制显示一个菜单，列出从节点的 `AccessibilityAction` 列表中派生出的可用操作（点击、长按、滚动等）。

### 46.4.3 按键事件过滤（KeyEvent Filtering）

按键事件过滤机制是开关控制的核心。当服务请求按键事件过滤时，AMS 通过 `KeyEventDispatcher` 路由按键事件：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    KeyEventDispatcher.java
```

调度器将每个按键事件发送给所有请求过滤的服务。服务有 500 毫秒的时间响应：

```java
// KeyEventDispatcher.java, line 52
private static final long ON_KEY_EVENT_TIMEOUT_MILLIS = 500;
```

如果服务报告事件已处理，则该事件被消费，不会传递给输入管线的其余部分。如果服务未在超时时间内响应，则事件会继续传递。

```mermaid
sequenceDiagram
    participant IP as Input Pipeline
    participant KED as KeyEventDispatcher
    participant Svc1 as Switch Access
    participant Svc2 as TalkBack

    IP->>KED: KeyEvent (ACTION_DOWN)
    KED->>Svc1: onKeyEvent()
    KED->>Svc2: onKeyEvent()
    Svc1-->>KED: handled = true
    Svc2-->>KED: handled = false
    Note over KED: Event consumed by Svc1
    KED-->>IP: Event consumed
```

### 46.4.4 无障碍叠加层（Accessibility Overlays）

无障碍服务可以使用 `TYPE_ACCESSIBILITY_OVERLAY` 创建叠加窗口。这些窗口：

- 绘制在所有其他窗口之上（系统警报窗口除外）
- 通过服务的 `WindowManager` 创建
- 当服务断开连接时自动移除
- 对其他无障碍服务不可见（以防止无限循环）

开关控制使用叠加层绘制高亮边框、操作菜单和扫描光标。这是一项特权能力——只有拥有 `BIND_ACCESSIBILITY_SERVICE` 权限的服务才能创建这些叠加层。

### 46.4.5 自动点击控制器（AutoclickController）

自动点击功能虽然与开关控制不同，但服务于同样存在运动障碍的用户群体。当鼠标光标停止移动时，该功能会自动执行点击：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    autoclick/AutoclickController.java
```

控制器支持多种点击类型：

| 类型 | 说明 |
|------|------|
| `AUTOCLICK_TYPE_LEFT_CLICK` | 标准左键点击（默认） |
| `AUTOCLICK_TYPE_RIGHT_CLICK` | 右键点击 |
| `AUTOCLICK_TYPE_DOUBLE_CLICK` | 双击 |
| `AUTOCLICK_TYPE_LONG_PRESS` | 长按 |
| `AUTOCLICK_TYPE_DRAG` | 拖动（按住并移动） |
| `AUTOCLICK_TYPE_SCROLL` | 滚动 |

自动点击延迟是可配置的，默认值在响应性与意外激活之间取得平衡：

```java
// AutoclickController imports
AccessibilityManager.AUTOCLICK_DELAY_DEFAULT
AccessibilityManager.AUTOCLICK_DELAY_WITH_INDICATOR_DEFAULT
```

移动检测包含抖动容限，以处理因运动控制不佳导致的无意识光标移动。这可以防止以下两种情况：

- 在没有有意鼠标移动时产生非预期点击
- 因微小颤抖被检测为移动而导致自动点击从未触发

`AutoclickController` 实现了 `EventStreamTransformation`，使其与触摸浏览和放大功能处于同一输入管线中。它观察鼠标移动事件，当光标在配置的延迟时间内保持静止时，注入点击事件序列。

### 46.4.6 鼠标键拦截器（MouseKeysInterceptor）

`MouseKeysInterceptor` 实现了基于键盘的光标控制，允许无法使用鼠标的用户通过键盘按键控制鼠标指针：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    MouseKeysInterceptor.java
```

它是一个 `BaseEventStreamTransformation`，同时监听输入设备变化：

```java
// MouseKeysInterceptor.java, line 73
public class MouseKeysInterceptor extends BaseEventStreamTransformation
        implements Handler.Callback, InputManager.InputDeviceListener {
```

在 Android 17 中，拦截器不会直接将指针移动合成到输入管线中。相反，它拥有一个 `VirtualMouse`（与虚拟显示器使用的虚拟输入抽象相同），并通过它驱动光标：

```java
// MouseKeysInterceptor.java
import android.hardware.input.VirtualMouse;
import android.hardware.input.VirtualMouseButtonEvent;
import android.hardware.input.VirtualMouseRelativeEvent;
import android.hardware.input.VirtualMouseScrollEvent;
// A new VirtualMouse is created whenever mouse keys is turned on in Settings.
private VirtualMouse mVirtualMouse = null;
```

通过 `VirtualMouse` 路由（而不是较旧的特有 `MouseEventHandler`（已在 17 中被删除））意味着鼠标键的移动经过标准的虚拟设备路径，并获得唯一的设备名称，因此能与真实指针设备干净地共存。

启用后，指定的按键可以移动光标并模拟点击。拦截器支持主按键布局和数字键盘，但数字键盘映射仅在 Num Lock 开启时生效：

```java
// MouseKeysInterceptor.java, lines 716-718
// If we are using numpad keys, they only work if Num Lock is on.
boolean isNumLockOn = (event.getMetaState() & KeyEvent.META_NUM_LOCK_ON) != 0;
if (keyCode == mouseKeyEvent.getNumpadKeyCode(inputDevice) && !isNumLockOn) {
    // ignore numpad mouse key when Num Lock is off
}
```

一个按设备的能力缓存（`mDeviceNumpadCapabilityCache`）记录每个连接的键盘是否实际拥有所需的数字键盘按键，因此该功能在没有数字键盘的键盘上能优雅降级。鼠标键通过以下方式注册为快捷键目标：

```java
// AccessibilityShortcutController.java, line 98
public static final ComponentName MOUSE_KEYS_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "MouseKeys");
```

---
## 46.5 放大功能（Magnification）

Android 为低视力用户提供了两种互补的放大模式：**全屏放大（full-screen magnification）** 和**窗口放大（window magnification）**。其实现横跨无障碍服务基础设施和窗口管理器（window manager）。

### 46.5.1 放大架构（Magnification Architecture）

```mermaid
graph TB
    subgraph "Magnification Controller Layer"
        MC["MagnificationController"]
        MC --> FSMC["FullScreenMagnificationController"]
        MC --> MCM["MagnificationConnectionManager"]
    end

    subgraph "Gesture Detection Layer"
        AIF["AccessibilityInputFilter"]
        AIF --> FSMGH["FullScreenMagnification<br/>GestureHandler"]
        AIF --> WMGH["WindowMagnification<br/>GestureHandler"]
        AIF --> MKH["MagnificationKeyHandler"]
    end

    subgraph "Window Manager Integration"
        WMI["WindowManagerInternal"]
        MS["MagnificationSpec"]
        WMI --> MS
    end

    subgraph "Scale & Animation"
        MSP["MagnificationScaleProvider"]
        MAnim["Animation<br/>(ValueAnimator)"]
    end

    MC --> AIF
    FSMC --> WMI
    MCM --> WMI
    MC --> MSP
    FSMC --> MAnim

    style MC fill:#e1f5fe
```

放大子系统位于：
```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    magnification/
```

关键源文件：

| 文件 | 行数 | 作用 |
|------|-------|------|
| `MagnificationController.java` | ~1500 | 协调模式切换和用户界面 |
| `FullScreenMagnificationController.java` | ~2600 | 通过 MagnificationSpec 实现全屏缩放 |
| `MagnificationConnectionManager.java` | ~1400 | 通过 SystemUI 实现窗口放大 |
| `FullScreenMagnificationGestureHandler.java` | ~2100 | 三击和捏合手势检测 |
| `WindowMagnificationGestureHandler.java` | ~600 | 窗口放大手势处理 |
| `MagnificationKeyHandler.java` | ~170 | 键盘快捷键处理 |
| `MagnificationScaleProvider.java` | ~140 | 缩放范围持久化 |
| `MagnificationGestureHandler.java` | ~250 | 手势处理基类 |

### 46.5.2 全屏放大（Full-Screen Magnification）

全屏放大围绕一个中心点缩放整个显示内容。它通过修改 WindowManagerService 应用于显示的 `MagnificationSpec` 来运作：

```java
// FullScreenMagnificationController.java, line 90
public class FullScreenMagnificationController implements
    WindowManagerInternal.AccessibilityControllerInternal
        .UiChangesForAccessibilityCallbacks {
```

`MagnificationSpec` 包含一个缩放因子和 x/y 偏移量：

```java
// frameworks/base/core/java/android/view/MagnificationSpec.java
public class MagnificationSpec implements Parcelable {
    public float scale = 1.0f;
    public float offsetX = 0.0f;
    public float offsetY = 0.0f;
}
```

当放大激活时，显示上的每个窗口都会根据该 spec 进行变换，从而有效地放大屏幕的某个区域。

控制器维护每个显示的状态：

```java
// FullScreenMagnificationController.java, line 116
private final SparseArray<DisplayMagnification> mDisplays = new SparseArray<>(0);
```

### 46.5.3 全屏放大手势（Full-Screen Magnification Gestures）

`FullScreenMagnificationGestureHandler` 实现了一个复杂的状态机来检测放大手势。主要的交互模型：

1. **三击** 在点击位置切换放大开启/关闭。
2. **三击并长按** 临时放大并进入视口拖动模式——放大的区域跟随手指移动。松开手指返回之前的状态。
3. **双指捏合** 在放大状态下调整缩放级别。
4. **双指滑动** 在放大状态下平移视口。

```mermaid
stateDiagram-v2
    [*] --> IDLE: Not magnified
    IDLE --> DETECTING: First tap detected
    DETECTING --> IDLE: Timeout / wrong gesture
    DETECTING --> MAGNIFIED: Triple tap confirmed
    MAGNIFIED --> PANNING: Two-finger drag
    MAGNIFIED --> SCALING: Two-finger pinch
    MAGNIFIED --> VIEWPORT_DRAGGING: Triple tap and hold
    PANNING --> MAGNIFIED: Fingers lifted
    SCALING --> MAGNIFIED: Fingers lifted
    VIEWPORT_DRAGGING --> IDLE: Finger lifted<br/>if was not magnified
    VIEWPORT_DRAGGING --> MAGNIFIED: Finger lifted<br/>if was magnified
    MAGNIFIED --> IDLE: Triple tap to exit

    state DETECTING {
        TAP1 --> TAP2: Second tap
        TAP2 --> TAP3: Third tap
    }
```

该手势处理器作为 `EventStreamTransformation` 管道的一部分安装在 `AccessibilityInputFilter` 中：

```java
// AccessibilityInputFilter.java, line 96
static final int FLAG_FEATURE_MAGNIFICATION_SINGLE_FINGER_TRIPLE_TAP
    = 0x00000001;
```

### 46.5.4 窗口放大（Window Magnification）

窗口放大在内容上方显示一个可移动、可调整大小的放大镜窗口。与全屏放大不同，只有部分屏幕被放大，允许用户同时看到放大和未放大的内容。

窗口放大通过无障碍服务和 SystemUI 之间的协作实现。`MagnificationConnectionManager` 管理与 SystemUI 侧组件的连接：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    magnification/MagnificationConnectionManager.java
```

`WindowMagnificationGestureHandler` 处理特定于窗口放大的手势：

```java
// WindowMagnificationGestureHandler.java, line 68
public class WindowMagnificationGestureHandler
    extends MagnificationGestureHandler {
```

其手势包括：

- 三击切换放大窗口
- 捏合（至少一根手指在窗口内）调整缩放比例
- 双指拖动移动放大窗口

### 46.5.5 MagnificationController：模式协调

顶层 `MagnificationController` 协调全屏放大和窗口放大模式，并管理放大切换用户界面：

```java
// MagnificationController.java, line 93 (Android 17)
public class MagnificationController implements
    MagnificationConnectionManager.Callback,
    MagnificationGestureHandler.Callback,
    MagnificationKeyHandler.Callback,
    FullScreenMagnificationController.MagnificationInfoChangedCallback,
    WindowManagerInternal.AccessibilityControllerInternal
        .UiChangesForAccessibilityCallbacks {
```

放大能力设置决定了可用模式：

| 设置值 | 可用模式 |
|---------------|-----------------|
| `ACCESSIBILITY_MAGNIFICATION_MODE_FULLSCREEN` | 仅全屏 |
| `ACCESSIBILITY_MAGNIFICATION_MODE_WINDOW` | 仅窗口 |
| `ACCESSIBILITY_MAGNIFICATION_MODE_ALL` | 两者（用户可切换） |

当两种模式均可用时，会出现一个浮动切换按钮，允许用户在全屏放大和窗口放大之间切换。

### 46.5.6 缩放约束（Scale Constraints）

`MagnificationScaleProvider` 强制执行缩放范围。在 Android 17 中，这些范围不再是硬编码的字面量；它们从 `MagnificationConstants` 中获取，并且最大值是一个系统属性，以便 OEM 可以提高上限：

```java
// MagnificationScaleProvider.java
public static final float MIN_SCALE = SCALE_MIN_VALUE; // 1.0f
public static final float MAX_SCALE = SCALE_MAX_VALUE; // ro.config.max_magnification_scale, default 8.0

// MagnificationConstants.java
public static final float SCALE_MIN_VALUE = 1.0f;
public static final float SCALE_MAX_VALUE = Float.parseFloat(
    SystemProperties.get("ro.config.max_magnification_scale", "8.0"));
public static final float PERSISTED_SCALE_MIN_VALUE = 1.3f;
```

`PERSISTED_SCALE_MIN_VALUE`（1.3x）是在会话之间被记住的最小缩放比例，这样重新启用放大时不会跳到几乎无用的 1.0x。该提供程序还通过 `Settings.Secure` 处理按用户的缩放持久化：

```java
Settings.Secure.ACCESSIBILITY_DISPLAY_MAGNIFICATION_SCALE
```

### 46.5.7 键盘放大控制（Keyboard Magnification Control）

`MagnificationKeyHandler` 允许通过键盘快捷键控制放大，支持使用外接键盘的用户：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    magnification/MagnificationKeyHandler.java
```

关键手势包括 Ctrl+= 放大、Ctrl+- 缩小，以及在放大状态下使用方向键平移。该处理器实现了可重复按键行为，具有可配置的初始延迟和 60ms 的重复间隔：

```java
// MagnificationController.java, line 140
public static final int KEYBOARD_REPEAT_INTERVAL_MS = 60;
```

到目前为止，Android 17 的桌面和连接显示工作仅在标志级别触及放大。`desktop_magnification_settings_polish` 标志（`packages/apps/Settings/aconfig/accessibility/accessibility_flags.aconfig`，命名空间 `accessibility`，标记为 `PURPOSE_BUGFIX`）优化了针对触摸和键盘输入形式的放大设置用户界面，而不是添加新的放大模式；`enable_autoclick_for_connected_displays`（`frameworks/base/services/accessibility/accessibility.aconfig`，也是一个 bugfix 标志）修复了外部显示器上的自动点击。没有独立的桌面放大引擎；同一个 `FullScreenMagnificationController`（它已经在 `mDisplays` 数组中跟踪每个显示的状态）驱动连接显示上的放大。

### 46.5.8 常开放大（Always-On Magnification）

`AlwaysOnMagnificationFeatureFlag` 控制一项功能，该功能让放大保持在 1.0x 缩放比例下激活，准备好放大而无需激活手势。这减少了频繁使用放大用户的交互延迟：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    magnification/AlwaysOnMagnificationFeatureFlag.java
```

当启用时，`FullScreenMagnificationController` 保持应用 1.0x 的放大 spec，无需三击激活手势即可立即调整。

### 46.5.9 放大与窗口管理器集成（Magnification and Window Manager Integration）

放大系统与 WindowManager 的交互对于理解视觉效果如何实现至关重要。

**全屏放大** 通过让 WindowManager 将 `MagnificationSpec` 变换应用于整个显示来实现。该变换在 SurfaceFlinger 合成级别应用，因此它会统一影响显示上的所有窗口。流程如下：

```mermaid
sequenceDiagram
    participant FSMGH as FullScreenMagnificationGestureHandler
    participant FSMC as FullScreenMagnificationController
    participant WMI as WindowManagerInternal
    participant SF as SurfaceFlinger

    FSMGH->>FSMC: setScaleAndCenter(scale, x, y)
    FSMC->>FSMC: Calculate MagnificationSpec
    FSMC->>WMI: setMagnificationSpec(displayId, spec)
    WMI->>SF: Apply transform to display layer
    Note over SF: All windows scaled<br/>and offset
```

**窗口放大** 采用根本不同的方法。它不是变换整个显示，而是渲染一个辅助视口，该视口捕获并放大了屏幕的某个区域。这是通过 SystemUI 的放大窗口实现的，该窗口：

1. 从放大区域捕获屏幕内容
2. 在可移动的叠加窗口中缩放渲染
3. 允许在窗口内进行捏合缩放和拖动平移

AMS 和 SystemUI 之间用于窗口放大的协调通过 `IMagnificationConnection` AIDL 接口进行：

```
frameworks/base/core/java/android/view/accessibility/
    IMagnificationConnection.aidl
    IMagnificationConnectionCallback.aidl
    IRemoteMagnificationAnimationCallback.aidl
```

### 46.5.10 光标跟随与输入焦点跟踪（Cursor Following and Input Focus Tracking）

放大系统可以跟随文本光标移动和键盘焦点变化。两个功能设置控制这一点：

```java
// FullScreenMagnificationController.java, lines 120-122
private boolean mMagnificationFollowTypingEnabled = true;
private boolean mMagnificationFollowKeyboardEnabled = false;
```

当 `mMagnificationFollowTypingEnabled` 为 true 且用户在文本字段中打字时，放大视口会自动平移以保持光标可见。配套的 `mMagnificationFollowKeyboardEnabled` 标志控制视口是否也跟随键盘焦点变化；在 Android 17 中，此模式在设置中持久化的默认值已切换为开启，因此在全新设备上，放大现在默认跟随键盘焦点。光标跟随模式通过以下方式配置：

```java
Settings.Secure.ACCESSIBILITY_MAGNIFICATION_CURSOR_FOLLOWING_MODE
```

这对于在打字时使用放大的低视力用户至关重要——如果不跟随光标，文本插入点将很快离开放大的视口。Android 17 将其从简单的开/关扩展为三路模式，用于控制放大的视口如何跟踪移动的鼠标指针：

```java
// android.provider.Settings.Secure
ACCESSIBILITY_MAGNIFICATION_CURSOR_FOLLOWING_MODE_CONTINUOUS = 0;
ACCESSIBILITY_MAGNIFICATION_CURSOR_FOLLOWING_MODE_CENTER     = 1;
ACCESSIBILITY_MAGNIFICATION_CURSOR_FOLLOWING_MODE_EDGE       = 2;
```

`AccessibilityInputFilter` 读取此模式（`getMagnificationCursorFollowingMode()`）并通过 `FullScreenMagnificationPointerMotionEventFilter` 应用它，该过滤器决定视口是随着指针连续平移、重新居中于指针，还是仅在指针到达视口边缘时轻微移动。

### 46.5.11 放大缩略图（Magnification Thumbnail）

`MagnificationThumbnail` 提供了一个小地图风格的概览，显示当前放大了屏幕的哪个部分：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    magnification/MagnificationThumbnail.java
```

这为用户提供了关于放大视口相对于全屏位置的空间感知，在可见部分仅占屏幕总面积一小部分的高缩放级别下特别有用。

### 46.5.12 指针运动事件过滤（Pointer Motion Event Filtering）

`FullScreenMagnificationPointerMotionEventFilter` 调整指针事件以考虑放大变换：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    magnification/FullScreenMagnificationPointerMotionEventFilter.java
```

当屏幕放大时，原始触摸坐标必须转换为屏幕坐标。此过滤器确保指针事件正确映射到放大的坐标空间，以便点击放大的按钮能够击中正确的目标。

### 46.5.13 振动反馈（Vibration Feedback）

`FullScreenMagnificationVibrationHelper` 在放大交互期间提供触觉反馈：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    magnification/FullScreenMagnificationVibrationHelper.java
```

当放大激活、停用或达到缩放边界时触发振动。这为可能无法清晰感知视觉缩放动画的用户提供了非视觉的放大状态变化确认。
## 46.6 无障碍事件（Accessibility Events）

无障碍事件是应用与无障碍服务之间的主要通信机制。每一次有意义的界面变化都可以产生一个供服务观察的事件。

### 46.6.1 事件类型（Event Types）

`AccessibilityEvent` 定义了一套完整的事件类型。每个类型都是一个 2 的幂次常量，支持高效的位掩码过滤：

```java
// AccessibilityEvent.java
public static final int TYPE_VIEW_CLICKED                          = 1;
public static final int TYPE_VIEW_LONG_CLICKED                     = 1 << 1;
public static final int TYPE_VIEW_SELECTED                         = 1 << 2;
public static final int TYPE_VIEW_FOCUSED                          = 1 << 3;
public static final int TYPE_VIEW_TEXT_CHANGED                     = 1 << 4;
public static final int TYPE_WINDOW_STATE_CHANGED                  = 1 << 5;
public static final int TYPE_NOTIFICATION_STATE_CHANGED            = 1 << 6;
public static final int TYPE_VIEW_HOVER_ENTER                      = 1 << 7;
public static final int TYPE_VIEW_HOVER_EXIT                       = 1 << 8;
public static final int TYPE_TOUCH_EXPLORATION_GESTURE_START       = 1 << 9;
public static final int TYPE_TOUCH_EXPLORATION_GESTURE_END         = 1 << 10;
public static final int TYPE_WINDOW_CONTENT_CHANGED                = 1 << 11;
public static final int TYPE_VIEW_SCROLLED                         = 1 << 12;
public static final int TYPE_VIEW_TEXT_SELECTION_CHANGED            = 1 << 13;
public static final int TYPE_ANNOUNCEMENT                          = 1 << 14;
public static final int TYPE_VIEW_ACCESSIBILITY_FOCUSED            = 1 << 15;
public static final int TYPE_VIEW_ACCESSIBILITY_FOCUS_CLEARED      = 1 << 16;
public static final int TYPE_VIEW_TEXT_TRAVERSED_AT_MOVEMENT_GRANULARITY
                                                                    = 1 << 17;
public static final int TYPE_GESTURE_DETECTION_START               = 1 << 18;
public static final int TYPE_GESTURE_DETECTION_END                 = 1 << 19;
public static final int TYPE_TOUCH_INTERACTION_START               = 1 << 20;
public static final int TYPE_TOUCH_INTERACTION_END                 = 1 << 21;
public static final int TYPE_WINDOWS_CHANGED                       = 1 << 22;
public static final int TYPE_VIEW_CONTEXT_CLICKED                  = 1 << 23;
public static final int TYPE_ASSIST_READING_CONTEXT                = 1 << 24;
public static final int TYPE_SPEECH_STATE_CHANGE                   = 1 << 25;
public static final int TYPE_VIEW_TARGETED_BY_SCROLL               = 1 << 26;
```

### 46.6.2 按类型划分的事件属性（Event Properties by Type）

每种事件类型携带不同的属性集。下表总结了常见事件的关键属性：

| 事件类型 | 关键属性 |
|------------|---------------|
| `TYPE_VIEW_CLICKED` | source, className, packageName, eventTime |
| `TYPE_VIEW_FOCUSED` | source, className, packageName, eventTime |
| `TYPE_VIEW_TEXT_CHANGED` | text, beforeText, fromIndex, addedCount, removedCount |
| `TYPE_WINDOW_STATE_CHANGED` | className, windowChanges, contentChangeTypes |
| `TYPE_VIEW_SCROLLED` | scrollDeltaX, scrollDeltaY, maxScrollX, maxScrollY |
| `TYPE_NOTIFICATION_STATE_CHANGED` | text, parcelableData (Notification) |
| `TYPE_WINDOWS_CHANGED` | windowChanges bitmask |
| `TYPE_VIEW_TEXT_SELECTION_CHANGED` | fromIndex, toIndex, itemCount |
| `TYPE_VIEW_TEXT_TRAVERSED_AT_MOVEMENT_GRANULARITY` | movementGranularity, fromIndex, toIndex, action |

### 46.6.3 View 系统中的事件起源（Event Origination in the View System）

事件在 View 系统中通过两种路径产生：

**路径 1：自动事件（Automatic events）**——框架为标准的状态变化自动触发事件。例如，当 `View` 获得焦点时：

```java
// View.java (simplified)
protected void onFocusChanged(boolean gainFocus, int direction,
        Rect previouslyFocusedRect) {
    if (gainFocus) {
        sendAccessibilityEvent(AccessibilityEvent.TYPE_VIEW_FOCUSED);
    }
}
```

**路径 2：自定义事件（Custom events）**——自定义视图或应用代码可以手动触发事件：

```java
view.sendAccessibilityEvent(AccessibilityEvent.TYPE_ANNOUNCEMENT);
// or with more control:
AccessibilityEvent event = AccessibilityEvent.obtain(
    AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED);
event.setContentDescription("Loading complete");
view.sendAccessibilityEventUnchecked(event);
```

### 46.6.4 事件在视图层次结构中的传播（Event Propagation Through the View Hierarchy）

当 View 触发无障碍事件时，该事件会在发送到 AMS 之前沿视图层次结构向上传播：

```mermaid
flowchart BT
    A[Button.sendAccessibilityEvent] --> B[LinearLayout.requestSendAccessibilityEvent]
    B --> C[FrameLayout.requestSendAccessibilityEvent]
    C --> D[DecorView.requestSendAccessibilityEvent]
    D --> E[ViewRootImpl.requestSendAccessibilityEvent]
    E --> F[AccessibilityManager.sendAccessibilityEvent]
    F -->|Binder| G[AccessibilityManagerService]

    style A fill:#c8e6c9
    style G fill:#e1f5fe
```

链条中的每个父节点都有机会通过 `onRequestSendAccessibilityEvent()` 修改事件。例如，`RecyclerView` 就是通过这种方式将滚动位置信息添加到其子节点的事件中。

### 46.6.5 窗口状态变化的子类型（Window State Changed Sub-Types）

`TYPE_WINDOW_STATE_CHANGED` 通过 `contentChangeTypes` 携带额外的信息：

```java
// AccessibilityEvent.java
// Change type for TYPE_WINDOW_STATE_CHANGED:
public static final int WINDOWS_CHANGE_ADDED    = 1;       // Window appeared
public static final int WINDOWS_CHANGE_REMOVED  = 1 << 1;  // Window disappeared
public static final int WINDOWS_CHANGE_TITLE    = 1 << 2;  // Title changed
public static final int WINDOWS_CHANGE_FOCUSED  = 1 << 6;  // Focus changed
```

这些子类型允许服务对窗口添加、标题更改、焦点转移等不同情况做出不同响应。

### 46.6.6 事件节流与合并（Event Throttling and Coalescing）

AMS 应用事件节流机制，防止服务被高频事件（如惯性滚动期间的 `TYPE_VIEW_SCROLLED`）淹没。每个服务在其元数据中配置了 `notificationTimeout`：

```xml
android:notificationTimeout="100"
```

在此超时窗口内，来自同一源的相同类型事件会被合并——仅交付最新的一个。

### 46.6.7 敏感事件数据（Sensitive Event Data）

视图可以通过以下方式标记为包含敏感无障碍数据：

```java
view.setAccessibilityDataSensitive(
    View.ACCESSIBILITY_DATA_SENSITIVE_YES);
```

当视图被标记为敏感时，从视图层次结构中更高层级触发的事件将不会填充所有属性（如果事件源是该敏感视图）。这可以保护敏感数据（例如密码字段内容）不被从祖先视图观察事件的无障碍服务泄露。

### 46.6.8 AccessibilityRecord 基类（The AccessibilityRecord Base Class）

`AccessibilityEvent` 继承自 `AccessibilityRecord`，后者提供了所有事件类型共有的基本数据字段：

```java
// AccessibilityRecord.java (simplified fields)
private int mBooleanProperties;       // Bit-packed boolean states
private int mCurrentItemIndex;        // Current index in scrollable
private int mItemCount;               // Total items in scrollable
private int mScrollX;                 // Horizontal scroll position
private int mScrollY;                 // Vertical scroll position
private int mScrollDeltaX;            // Horizontal scroll delta
private int mScrollDeltaY;            // Vertical scroll delta
private int mMaxScrollX;              // Max horizontal scroll
private int mMaxScrollY;              // Max vertical scroll
private int mAddedCount;              // Chars added (text change)
private int mRemovedCount;            // Chars removed (text change)
private int mFromIndex;               // Start index
private int mToIndex;                 // End index
private CharSequence mClassName;      // Source class name
private CharSequence mContentDescription;
private CharSequence mBeforeText;     // Text before change
private Parcelable mParcelableData;   // Extra parcelable data
private List<CharSequence> mText;     // Text list
private int mSourceWindowId;          // Source window ID
private long mSourceNodeId;           // Source node ID
private int mSourceDisplayId;         // Source display ID
private int mConnectionId;            // Connection for queries
```

一个事件也可以包含多个记录。例如，一个包含多个子节点变化的窗口可能会产生一个包含多个 `AccessibilityRecord` 条目的事件，每个条目描述一个不同的变化。

### 46.6.9 事件回收与池化（Event Recycling and Pooling）

`AccessibilityEvent` 对象被池化以减轻垃圾回收压力。通过 `AccessibilityEvent.obtain()` 获取的事件来自一个池，使用后必须被回收：

```java
// In application code
AccessibilityEvent event = AccessibilityEvent.obtain(eventType);
// ... populate event ...
parent.requestSendAccessibilityEvent(child, event);
// Framework recycles the event after dispatch

// In AMS (after Binder delivery)
if (OWN_PROCESS_ID != Binder.getCallingPid()) {
    event.recycle();  // Recycle cross-process events
}
```

这种池化模式对于高频事件（如惯性滚动手势期间每秒触发数十次的 `TYPE_VIEW_SCROLLED`）尤其重要。

### 46.6.10 事件分发时序（Event Dispatch Timing）

无障碍事件系统的时序保证如下：

1. **进程内**：从 `View.sendAccessibilityEvent()` 到 `AccessibilityManager.sendAccessibilityEvent()` 的事件是同步的。

2. **Binder 跨进程**：从 `AccessibilityManager` 到 AMS 的调用是一次「单向（one-way）」Binder 事务，意味着调用方无需阻塞等待 AMS 处理事件。

3. **AMS 处理**：AMS 在其主处理器上按顺序处理事件，保证了顺序性。来自同一源的事件按顺序被处理。

4. **服务交付**：事件通过单向 Binder 调用交付给服务。每个服务独立接收事件，慢服务不会阻塞其他服务的事件交付。

5. **端到端延迟**：在现代硬件上，从 View 事件到服务回调的典型端到端延迟为 5-15ms。服务配置的 `notificationTimeout` 可能对合并事件增加额外延迟。

### 46.6.11 事件类型的字符串表示（Event Type String Representation）

为了调试，每种事件类型都有对应的字符串表示：

```java
// AccessibilityEvent.java, line 1881
case TYPE_VIEW_CLICKED:    return "TYPE_VIEW_CLICKED";
case TYPE_VIEW_FOCUSED:    return "TYPE_VIEW_FOCUSED";
case TYPE_VIEW_TEXT_CHANGED: return "TYPE_VIEW_TEXT_CHANGED";
case TYPE_WINDOW_STATE_CHANGED: return "TYPE_WINDOW_STATE_CHANGED";
case TYPE_NOTIFICATION_STATE_CHANGED:
                           return "TYPE_NOTIFICATION_STATE_CHANGED";
case TYPE_TOUCH_EXPLORATION_GESTURE_START:
                           return "TYPE_TOUCH_EXPLORATION_GESTURE_START";
case TYPE_TOUCH_EXPLORATION_GESTURE_END:
                           return "TYPE_TOUCH_EXPLORATION_GESTURE_END";
```

这些字符串广泛用于 `dumpsys` 输出和跟踪日志中。
## 46.7 内容描述与语义

内容描述是 Android 中最基础的无障碍机制。它们为没有固有文本内容的 UI 元素提供文字标签，使屏幕阅读器能够向用户描述该元素。

### 46.7.1 contentDescription vs. text vs. labeledBy

为无障碍服务提供语义文本主要有三种机制：

**contentDescription**：在任何 `View` 上设置，用于提供简短、易于理解的目的描述。这是非文本视图的主要无障碍标签：

```java
imageButton.setContentDescription("Send message");
```

**text**：由 `TextView` 子类自动暴露。屏幕阅读器优先读取包含文本的视图的 `text` 属性。

**labeledBy / labelFor**：在两个视图之间建立标签关系。常用于表单字段：

```xml
<TextView
    android:id="@+id/username_label"
    android:text="Username"
    android:labelFor="@id/username_input" />
<EditText
    android:id="@+id/username_input" />
```

在无障碍树中，`EditText` 节点的 `labeledBy` 属性指向 `TextView` 节点，因此当该字段获得焦点时，屏幕阅读器可以播报「用户名，编辑文本」。

### 46.7.2 AccessibilityNodeInfo 中的语义属性

`AccessibilityNodeInfo` 暴露了丰富的语义属性集：

```mermaid
graph TB
    Node["AccessibilityNodeInfo"]

    Node --> Text["Text Properties"]
    Text --> T1["text"]
    Text --> T2["contentDescription"]
    Text --> T3["hintText"]
    Text --> T4["tooltipText"]
    Text --> T5["stateDescription"]
    Text --> T6["roleDescription"]
    Text --> T7["error"]

    Node --> State["State Properties"]
    State --> S1["isChecked"]
    State --> S2["isEnabled"]
    State --> S3["isSelected"]
    State --> S4["isPassword"]
    State --> S5["isFocusable"]
    State --> S6["isFocused"]
    State --> S7["isClickable"]
    State --> S8["isScrollable"]
    State --> S9["isEditable"]
    State --> S10["isVisibleToUser"]
    State --> S11["isImportantForAccessibility"]

    Node --> Structure["Structural Properties"]
    Structure --> R1["className"]
    Structure --> R2["packageName"]
    Structure --> R3["viewIdResourceName"]
    Structure --> R4["uniqueId"]

    Node --> Collection["Collection Properties"]
    Collection --> C1["CollectionInfo"]
    Collection --> C2["CollectionItemInfo"]
    Collection --> C3["RangeInfo"]
```

### 46.7.3 stateDescription

`stateDescription`（在 Android 11 中引入）提供节点当前状态的文字描述，与其标签分离。例如，一个切换开关可能具有：

```java
node.setContentDescription("Wi-Fi");
node.setStateDescription("On");
```

屏幕阅读器会播报：「Wi-Fi，开关，开」。这优于将 `contentDescription` 改为「Wi-Fi 已启用」，因为它将身份与状态分离开来。

### 46.7.4 roleDescription

`roleDescription` 覆盖屏幕阅读器播报的默认角色。一个按钮可能有 `className = "android.widget.Button"`，TalkBack 会播报为「按钮」。将 `roleDescription` 设置为「link」会将其更改为：

```java
node.setRoleDescription("link");
```

请谨慎使用——过度使用会使用户感到困惑，因为他们期望标准的角色名称。

### 46.7.5 集合与范围语义

对于列表、网格和表格数据，`AccessibilityNodeInfo` 提供了集合语义：

容器节点上的 **CollectionInfo**：
```java
AccessibilityNodeInfo.CollectionInfo.obtain(
    rowCount,    // number of rows
    columnCount, // number of columns
    hierarchical // whether the collection is hierarchical
);
```

每个项目节点上的 **CollectionItemInfo**：
```java
AccessibilityNodeInfo.CollectionItemInfo.obtain(
    rowIndex, rowSpan,
    columnIndex, columnSpan,
    heading // whether this item is a heading
);
```

连续值控件上的 **RangeInfo**：
__CODE_5d587b05__

这些语义使屏幕阅读器能够播报「第 3 项，共 15 项」或「音量，50%，滑块」——提供空间和数量上下文。

### 46.7.6 自定义操作

视图可以通过 `AccessibilityNodeInfo` 暴露自定义操作：

```java
@Override
public void onInitializeAccessibilityNodeInfo(AccessibilityNodeInfo info) {
    super.onInitializeAccessibilityNodeInfo(info);
    info.addAction(new AccessibilityNodeInfo.AccessibilityAction(
        R.id.action_archive,
        "Archive"
    ));
}
```

当屏幕阅读器用户激活该节点的操作菜单时，「归档」会作为选项出现在标准操作旁边。

### 46.7.7 用于虚拟视图的 AccessibilityNodeProvider

绘制多个交互元素的自定义视图（例如日历控件、图表）应实现 `AccessibilityNodeProvider`：

```java
public class CalendarView extends View {
    @Override
    public AccessibilityNodeProvider getAccessibilityNodeProvider() {
        return new AccessibilityNodeProvider() {
            @Override
            public AccessibilityNodeInfo createAccessibilityNodeInfo(
                    int virtualViewId) {
                if (virtualViewId == HOST_VIEW_ID) {
                    return createNodeForHost();
                }
                return createNodeForDay(virtualViewId);
            }

            @Override
            public boolean performAction(int virtualViewId, int action,
                    Bundle arguments) {
                // Handle actions on virtual nodes
            }

            @Override
            public List<AccessibilityNodeInfo> findAccessibilityNodeInfosByText(
                    String searched, int virtualViewId) {
                // Text search within virtual tree
            }
        };
    }
}
```

每个虚拟节点在视图中获得一个唯一 ID，系统使用 `makeNodeId(viewId, virtualDescendantId)` 方案创建全局唯一的 64 位节点 ID。

### 46.7.8 遍历顺序

默认情况下，无障碍遍历遵循视图树顺序。应用程序可以使用以下方法自定义此顺序：

```java
// Set explicit traversal order
viewA.setAccessibilityTraversalBefore(R.id.viewB);
viewB.setAccessibilityTraversalAfter(R.id.viewA);
```

或者通过布局 XML 中的 `android:accessibilityTraversalBefore` 和 `android:accessibilityTraversalAfter` 属性。

### 46.7.9 importantForAccessibility

并非每个视图都应被无障碍服务单独聚焦。`importantForAccessibility` 属性控制视图是否出现在无障碍树中：

```java
// Values for importantForAccessibility
View.IMPORTANT_FOR_ACCESSIBILITY_AUTO             // System decides
View.IMPORTANT_FOR_ACCESSIBILITY_YES              // Always included
View.IMPORTANT_FOR_ACCESSIBILITY_NO               // Excluded
View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS // Excluded with children
```

`AUTO` 模式（默认）使用启发式规则：如果视图是可聚焦、可点击、可长按或具有内容描述，则认为该视图是重要的。`NO_HIDE_DESCENDANTS` 选项适用于应被视为单个可访问单元的容器视图——例如，整个卡片可点击且不应允许单独聚焦其各个子视图的卡片视图。

### 46.7.10 实时区域

实时区域无需焦点即可播报内容变化。它们对于动态内容至关重要，例如计时器、通知徽章和加载指示器：

```java
// Set a view as a live region
view.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
```

| 实时区域模式 | 行为 |
|-------------|------|
| `NONE` | 不播报变化（默认） |
| `POLITE` | 在屏幕阅读器空闲时播报变化 |
| `ASSERTIVE` | 中断当前语音以立即播报变化 |

当实时区域的内容发生变化时，会触发 `TYPE_WINDOW_CONTENT_CHANGED` 事件。屏幕阅读器检查实时区域模式，并要么将播报放入队列（礼貌模式），要么中断当前语音（强硬模式）。

### 46.7.11 标题导航

视图可以标记为标题，以启用标题级别导航，类似于网络屏幕阅读器中的标题导航：

```java
node.setHeading(true);
```

当 TalkBack 中启用标题导航时，用户可以向上/向下滑动在标题之间跳转，从而实现对长结构化内容的快速导航。

### 46.7.12 窗格标题

窗格标题为主要 UI 区域提供标签，当焦点进入新窗格时播报：

```java
view.setAccessibilityPaneTitle("Search results");
```

当窗格内容发生变化时，屏幕阅读器播报窗格标题以提供上下文。这对于片段、标签页和其他容器级别的导航模式尤其有用。

### 46.7.13 ExtraRenderingInfo API

对于渲染文本的视图，`AccessibilityNodeInfo.ExtraRenderingInfo` 提供了额外的渲染细节：

```java
ExtraRenderingInfo info = node.getExtraRenderingInfo();
if (info != null) {
    Size textSize = info.getTextSizeInPx();
    int textSizeUnit = info.getTextSizeUnit();
    Size layoutSize = info.getLayoutSize();
}
```

这使得无障碍服务能够检测小文本、低对比度以及其他超出缺失标签范围的视觉无障碍问题。

`AccessibilityNodeInfo` 通过 `traversalBefore` 和 `traversalAfter` 属性携带这些关系，使屏幕阅读器能够按应用程序的预期顺序导航，而不是默认的树遍历顺序。

---
## 46.8 触摸探索（Touch Exploration）

触摸探索是盲人和低视力用户通过触摸导航屏幕的机制。启用触摸探索后，触摸屏幕不会激活控件，而是描述控件。用户会收到关于手指下方元素的语音反馈，并通过双击激活元素。

### 46.8.1 TouchExplorer 类

触摸探索由以下类实现：
```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    gestures/TouchExplorer.java
```

该类的 JavaDoc 描述了交互模型：
```
1. One finger moving slow around performs touch exploration.
2. One finger moving fast around performs gestures.
3. Two close fingers moving in the same direction perform a drag.
4. Multi-finger gestures are delivered to view hierarchy.
5. Two fingers moving in different directions are considered a
   multi-finger gesture.
6. Double tapping performs a click action on the accessibility
   focused rectangle.
7. Tapping and holding for a while performs a long press in a
   similar fashion as the click above.
```

### 46.8.2 触摸状态机（Touch State Machine）

`TouchExplorer` 实现了一个 `EventStreamTransformation`，它拦截所有触摸事件并重新解释它们。它与 `TouchState` 紧密协作，后者跟踪当前状态：
```java
// TouchState.java
public static final int STATE_CLEAR = 0;
public static final int STATE_TOUCH_INTERACTING = 1;
public static final int STATE_TOUCH_EXPLORING = 2;
public static final int STATE_DRAGGING = 3;
public static final int STATE_DELEGATING = 4;
public static final int STATE_GESTURE_DETECTING = 5;
```

```mermaid
stateDiagram-v2
    [*] --> STATE_CLEAR: No touch
    STATE_CLEAR --> STATE_TOUCH_INTERACTING: ACTION_DOWN
    STATE_TOUCH_INTERACTING --> STATE_TOUCH_EXPLORING: Single finger,<br/>slow movement
    STATE_TOUCH_INTERACTING --> STATE_GESTURE_DETECTING: Single finger,<br/>fast movement
    STATE_TOUCH_INTERACTING --> STATE_DRAGGING: Two fingers,<br/>same direction
    STATE_TOUCH_INTERACTING --> STATE_DELEGATING: Two fingers,<br/>different direction<br/>multi-touch
    STATE_TOUCH_EXPLORING --> STATE_CLEAR: ACTION_UP
    STATE_GESTURE_DETECTING --> STATE_CLEAR: Gesture recognized<br/>or timeout
    STATE_DRAGGING --> STATE_CLEAR: All fingers up
    STATE_DELEGATING --> STATE_CLEAR: All fingers up
    STATE_TOUCH_EXPLORING --> STATE_DRAGGING: Second finger down
    STATE_TOUCH_EXPLORING --> STATE_GESTURE_DETECTING: Fast movement detected
```

### 46.8.3 触摸探索如何转换事件

当触摸探索处于活动状态时，`TouchExplorer` 会按如下方式转换事件流：

| 用户操作 | 原始事件 | 转换后事件 |
|------------|-----------|-------------------|
| 手指按下 | `ACTION_DOWN` | `ACTION_HOVER_ENTER` |
| 手指缓慢移动 | `ACTION_MOVE` | `ACTION_HOVER_MOVE` |
| 手指抬起 | `ACTION_UP` | `ACTION_HOVER_EXIT` |
| 双击 | 两次 `ACTION_DOWN`/`ACTION_UP` 对 | `ACTION_CLICK` 发送到焦点节点 |
| 双击并长按 | `ACTION_DOWN`/长按 | `ACTION_LONG_CLICK` 发送到焦点节点 |
| 双指拖拽 | 双指针 `ACTION_MOVE` | `ACTION_SCROLL` 发送到可滚动的父节点 |
| 滑动手势 | 快速 `ACTION_MOVE` | 发送到服务的手势事件 |

这种转换是关键：触摸事件被转换为悬停事件，以便无障碍服务可以宣布手指下方的内容，而无需激活它。

### 46.8.4 悬停事件与无障碍焦点（Accessibility Focus）

当系统向视图发送 `ACTION_HOVER_ENTER` 时，该视图会获得**无障碍焦点**（区别于输入焦点）。当前获得无障碍焦点的视图默认会高亮显示为绿色矩形，其内容由屏幕阅读器朗读。

```mermaid
sequenceDiagram
    participant User as User's Finger
    participant TE as TouchExplorer
    participant WM as WindowManager
    participant View as Target View
    participant TB as TalkBack

    User->>TE: ACTION_DOWN (touch)
    TE->>WM: ACTION_HOVER_ENTER
    WM->>View: onHoverEvent(ENTER)
    View->>View: requestAccessibilityFocus()
    View-->>TB: TYPE_VIEW_ACCESSIBILITY_FOCUSED
    TB->>TB: Speak content description
    Note over User: User hears description
    User->>TE: ACTION_UP
    TE->>WM: ACTION_HOVER_EXIT
```

### 46.8.5 EventStreamTransformation 管道

`TouchExplorer` 是安装在 `AccessibilityInputFilter` 中的 `EventStreamTransformation` 对象链的一部分：

```mermaid
flowchart LR
    Input["Input Events"] --> AIF["AccessibilityInputFilter"]

    subgraph Motion["Per-display motion chain (head to tail)"]
        MEI["MotionEventInjector"] --> MagGH["MagnificationGestureHandler"]
        MagGH --> TE["TouchExplorer"]
        TE --> AC["AutoclickController"]
    end

    subgraph Keys["Default-display key-event handlers"]
        MK["MouseKeysInterceptor<br/>(new in 17)"]
        KI["KeyboardInterceptor"]
        MKH["MagnificationKeyHandler"]
    end

    AIF --> MEI
    AIF --> MK
    AC --> Output["Input Pipeline"]
```

链中的每个转换都可以消费、修改或传递事件。`AccessibilityInputFilter` 通过 `addFirstEventHandler`（`enableFeaturesForDisplay`）构建每个显示器的运动链，该方法会在每个已启用功能之前进行前置添加。因此 `addFirstEventHandler` 的调用顺序——自动点击、触摸探索、通用运动、放大、然后是运动事件注入——反过来形成了从运动事件注入、放大手势检测、触摸探索、到自动点击的头到尾顺序。顺序很重要：放大手势在触摸探索之前被检测到，因此用于放大的三击不会被误认为是触摸探索手势。按键事件处理程序由 `enableDisplayIndependentFeatures` 单独安装在默认显示器上：`MouseKeysInterceptor`（在 Android 17 中新增）、`KeyboardInterceptor` 和 `MagnificationKeyHandler` 各自处理按键事件，不进入运动链。

该链基于特性标志进行配置：
```java
// AccessibilityInputFilter.java
static final int FLAG_FEATURE_MAGNIFICATION_SINGLE_FINGER_TRIPLE_TAP
    = 0x00000001;
static final int FLAG_FEATURE_TOUCH_EXPLORATION    = 0x00000002;
static final int FLAG_FEATURE_FILTER_KEY_EVENTS    = 0x00000004;
static final int FLAG_FEATURE_AUTOCLICK            = 0x00000008;
static final int FLAG_FEATURE_INJECT_MOTION_EVENTS = 0x00000010;
static final int FLAG_FEATURE_CONTROL_SCREEN_MAGNIFIER = 0x00000020;
static final int FLAG_FEATURE_TRIGGERED_SCREEN_MAGNIFIER = 0x00000040;
static final int FLAG_SERVICE_HANDLES_DOUBLE_TAP   = 0x00000080;
// ...
static final int FLAG_FEATURE_MOUSE_KEYS           = 0x00002000;
```

`FLAG_FEATURE_MOUSE_KEYS` 位驱动 `MouseKeysInterceptor`（第 46.4.6 节）。当设置该标志时，`AccessibilityInputFilter` 会将该转换安装在与触摸探索和自动点击相同的链中。

### 46.8.6 手势检测

`TouchExplorer` 将手势检测委托给 `GestureManifold`：
```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    gestures/GestureManifold.java
```

`GestureManifold` 注册了一组丰富的手势匹配器，涵盖：

- **单指滑动**：上、下、左、右以及 L 形组合（例如，先上后左，先右后下）
- **多指点击**：2指单击/双击/三击、3指单击/双击/三击、4指点击
- **多指滑动**：所有方向的 2/3/4指滑动
- **点击并长按**：单指双击并长按、多指变体

手势常量揭示了完整的词汇表：
```java
// GestureManifold imports from AccessibilityService
GESTURE_SWIPE_UP, GESTURE_SWIPE_DOWN,
GESTURE_SWIPE_LEFT, GESTURE_SWIPE_RIGHT,
GESTURE_SWIPE_UP_AND_DOWN, GESTURE_SWIPE_DOWN_AND_UP,
GESTURE_SWIPE_LEFT_AND_RIGHT, GESTURE_SWIPE_RIGHT_AND_LEFT,
GESTURE_SWIPE_UP_AND_LEFT, GESTURE_SWIPE_UP_AND_RIGHT,
GESTURE_SWIPE_DOWN_AND_LEFT, GESTURE_SWIPE_DOWN_AND_RIGHT,
GESTURE_SWIPE_LEFT_AND_UP, GESTURE_SWIPE_LEFT_AND_DOWN,
GESTURE_SWIPE_RIGHT_AND_UP, GESTURE_SWIPE_RIGHT_AND_DOWN,
GESTURE_DOUBLE_TAP, GESTURE_DOUBLE_TAP_AND_HOLD,
GESTURE_2_FINGER_SINGLE_TAP, GESTURE_2_FINGER_DOUBLE_TAP,
GESTURE_2_FINGER_TRIPLE_TAP, ...
GESTURE_3_FINGER_SINGLE_TAP, GESTURE_3_FINGER_DOUBLE_TAP,
GESTURE_3_FINGER_TRIPLE_TAP, ...
GESTURE_4_FINGER_SINGLE_TAP, GESTURE_4_FINGER_DOUBLE_TAP,
GESTURE_4_FINGER_TRIPLE_TAP, ...
```

每个手势匹配器都扩展了 `GestureMatcher`，并实现了一个用于检测其特定手势模式的状态机。

### 46.8.7 边缘滑动

`TouchExplorer` 在屏幕的顶部和底部定义了一个边缘区域：
```java
// TouchExplorer.java, line 101
private static final float EDGE_SWIPE_HEIGHT_CM = 0.25f;
```

从底部边缘开始的三指滑动会被区别对待，即使在触摸探索期间也能启用系统导航手势。

### 46.8.8 拖拽

当触摸探索期间两个靠近的手指朝相同方向移动时，`TouchExplorer` 会进入 `STATE_DRAGGING` 状态。这允许对列表和其他可滚动内容进行双指滚动。方向相似性由余弦阈值确定：
```java
// TouchExplorer.java, line 94
private static final float MAX_DRAGGING_ANGLE_COS = 0.525321989f; // cos(pi/4)
```

如果两个指针的向量之间的夹角大于 45 度，则不会被视为拖拽，状态会转为 `STATE_DELEGATING`。

### 46.8.9 SendHoverEnterAndMoveDelayed 模式

`TouchExplorer` 使用延迟处理消息来区分触摸探索和手势。当手指按下时，它不会立即发送悬停事件，而是启动一条延迟消息：
```java
// TouchExplorer.java (fields, line 124 onward)
private final SendHoverEnterAndMoveDelayed mSendHoverEnterAndMoveDelayed;
private final SendHoverExitDelayed mSendHoverExitDelayed;
private final SendAccessibilityEventDelayed mSendTouchExplorationEndDelayed;
private final SendAccessibilityEventDelayed mSendTouchInteractionEndDelayed;
private final ExitGestureDetectionModeDelayed mExitGestureDetectionModeDelayed;
```

延迟时间（`mDetermineUserIntentTimeout`）让系统能够区分：

- 用于探索的手指（缓慢、有意的放置）
- 用于手势的手指（快速、定向移动）
- 用于双击的手指（快速的点击-点击模式）

如果在超时前手指快速移动，系统会切换到手势检测模式。如果手指保持不动或缓慢移动，则会发送悬停事件并开始触摸探索。

### 46.8.10 触摸探索期间的无障碍事件

触摸探索会生成一系列特定的无障碍事件：
```mermaid
sequenceDiagram
    participant TE as TouchExplorer
    participant AMS as AccessibilityManagerService
    participant TB as TalkBack

    Note over TE: User touches screen
    TE->>AMS: TYPE_TOUCH_INTERACTION_START
    TE->>AMS: TYPE_TOUCH_EXPLORATION_GESTURE_START
    Note over TE: User explores (finger moves)
    TE->>AMS: TYPE_VIEW_HOVER_ENTER (for each view)
    TE->>AMS: TYPE_VIEW_HOVER_EXIT (leaving previous)
    Note over TE: User lifts finger
    TE->>AMS: TYPE_TOUCH_EXPLORATION_GESTURE_END
    TE->>AMS: TYPE_TOUCH_INTERACTION_END
```

这些事件标定了探索会话的范围，允许服务跟踪探索开始和结束的时间。例如，屏幕阅读器可能会在开始新的探索会话时清空其语音队列。

### 46.8.11 手势检测超时

如果在 2 秒内未检测到手势，手势检测状态会自动退出：
```java
// TouchExplorer.java, line 97
private static final int EXIT_GESTURE_DETECTION_TIMEOUT = 2000;
```

这可以防止系统在用户的移动不匹配任何识别的手势模式时无限期地停留在手势检测模式。

### 46.8.12 ReceivedPointerTracker

`ReceivedPointerTracker`（`TouchState` 的内部类）跟踪所有已接收指针的状态：
```java
// TouchState.java, line 44
public static final int MAX_POINTER_COUNT = 32;
public static final int ALL_POINTER_ID_BITS = 0xFFFFFFFF;
```

它维护一个活动指针 ID 的位掩码、每个指针的最后接收事件以及用于手势检测的时间信息。32 指针限制覆盖了指针 ID 0 到 `MAX_POINTER_ID`（31，在原生输入系统 `frameworks/native/include/input/Input.h` 中定义），即 `MAX_POINTER_ID + 1` 个不同的 ID。

### 46.8.13 触摸探索与多屏显示

触摸探索支持多屏显示设备。每个显示器可以拥有自己的触摸探索状态，`AccessibilityInputFilter` 会维护每个显示器的 `TouchExplorer` 实例。这意味着在具有多个屏幕的设备上（例如，带有中控台和后座显示屏的汽车设备），触摸探索在每个显示器上独立运行。
## 46.9 无障碍快捷方式（Accessibility Shortcuts）

Android 提供了多种快捷方式机制，用于快速启动无障碍功能。这些快捷方式由 `AccessibilityShortcutController`（无障碍快捷方式控制器）管理：

```
frameworks/base/core/java/com/android/internal/accessibility/
    AccessibilityShortcutController.java
```

### 46.9.1 快捷方式类型

快捷方式类型以位掩码 `@IntDef` 的形式定义，名为 `UserShortcutType`。在 Android 17 中，该集合扩展为八种活跃类型，数值不再连续（某些位位置因设计演进而被弃用）：

```java
// ShortcutConstants.java -- UserShortcutType
int DEFAULT        = 0;
int SOFTWARE       = 1 << 0; // Floating button / nav bar
int HARDWARE       = 1 << 1; // Volume keys shortcut
int TRIPLETAP      = 1 << 2; // Triple-tap on screen
int QUICK_SETTINGS = 1 << 4; // Quick Settings tile
int GESTURE        = 1 << 5; // Two-finger swipe / triple-tap
int KEY_GESTURE    = 1 << 6; // Keyboard key gesture
int TOP_ROW_KEY    = 1 << 7; // Dedicated top-row accessibility key (new in 17)
int QUICK_ACCESS   = 1 << 8; // Quick-access target (new in 17)
int ALL = SOFTWARE | HARDWARE | TRIPLETAP | QUICK_SETTINGS | GESTURE
        | KEY_GESTURE | TOP_ROW_KEY | QUICK_ACCESS;
```

其中两种类型 `TOP_ROW_KEY` 和 `QUICK_ACCESS` 是 Android 17 新增的。早期草案中出现的旧版 `TWOFINGER_DOUBLETAP` 位已移除；双指手势激活现已合并到 `GESTURE` 中。顶行键对应键盘功能行上的专用无障碍键（参见第 46.10 节）。

```mermaid
graph TB
    Shortcuts["Accessibility Shortcuts (UserShortcutType)"]

    Shortcuts --> HW["Hardware Shortcut<br/>(Volume Up + Down)"]
    Shortcuts --> SW["Software Shortcut<br/>(Navigation Bar / FAB)"]
    Shortcuts --> TT["Triple-Tap Shortcut"]
    Shortcuts --> G["Gesture Shortcut<br/>(Two-finger swipe)"]
    Shortcuts --> QS["Quick Settings Tile"]
    Shortcuts --> KG["Keyboard Key Gesture"]
    Shortcuts --> TRK["Top-Row Accessibility Key"]
    Shortcuts --> QA["Quick Access Target"]

    HW --> Target1["TalkBack"]
    SW --> Target2["Magnification"]
    TT --> Target3["Magnification"]
    G --> Target4["TalkBack"]
    QS --> Target5["Color Inversion"]
    KG --> Target6["Select to Speak"]
```

### 46.9.2 硬件快捷方式（音量键）

硬件快捷方式通过同时按住音量增大键和音量减小键约 3 秒来触发。其配置方式如下：

```
Settings.Secure.ACCESSIBILITY_SHORTCUT_TARGET_SERVICE
```

该快捷方式在输入管道中由 `AccessibilityShortcutController` 处理，该控制器在设置值上注册一个 `ContentObserver`，以跟踪指定的目标服务。

### 46.9.3 软件快捷方式（无障碍按钮）

无障碍按钮以两种形式出现：在导航栏中作为图标（三按钮导航模式），或作为浮动操作按钮（手势导航模式）。其模式由以下设置控制：

```java
// Settings.Secure
ACCESSIBILITY_BUTTON_MODE_NAVIGATION_BAR  // In nav bar
ACCESSIBILITY_BUTTON_MODE_FLOATING_MENU   // Floating button
ACCESSIBILITY_BUTTON_MODE_GESTURE         // Two-finger swipe up
```

点击该按钮会激活指定的无障碍功能。如果指定了多个功能，则会显示一个选择器对话框：

```
com.android.internal.accessibility.dialog.AccessibilityButtonChooserActivity
```

### 46.9.4 框架功能快捷方式

一些框架功能可以分配给快捷方式，而无需无障碍服务：

```java
// AccessibilityShortcutController.java
public static final ComponentName COLOR_INVERSION_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "ColorInversion");
public static final ComponentName DALTONIZER_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "Daltonizer");
public static final ComponentName MAGNIFICATION_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "Magnification");
public static final ComponentName ONE_HANDED_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "OneHandedMode");
public static final ComponentName REDUCE_BRIGHT_COLORS_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "ReduceBrightColors");
public static final ComponentName FONT_SIZE_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "FontSize");
public static final ComponentName AUTOCLICK_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "Autoclick");
public static final ComponentName MOUSE_KEYS_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "MouseKeys");
```

这些是伪组件名称，AMS 会识别并内部处理它们，而不是绑定到外部服务。

### 46.9.5 快捷设置磁贴

无障碍功能可以公开快捷设置磁贴，允许从通知面板一键激活。磁贴组件名称遵循并行命名约定：

```java
public static final ComponentName COLOR_INVERSION_TILE_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "ColorInversionTile");
public static final ComponentName DALTONIZER_TILE_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "ColorCorrectionTile");
public static final ComponentName HEARING_AIDS_TILE_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "HearingDevicesTile");
```

### 46.9.6 键盘手势快捷方式

现代 Android 通过键盘手势事件支持基于键盘的无障碍激活，这些事件在 AMS 的 `init()` 方法中通过 `InputManager` 注册（第 46.2.4 节）。到 Android 17 为止，其中一些已经发布，不再受标志控制。剩余的标志用于控制较新的添加：

```java
// AccessibilityManagerService.java imports
import static com.android.hardware.input.Flags.enableSelectToSpeakKeyGestures;
import static com.android.hardware.input.Flags.enableTalkbackKeyGestures;
// enableColorInversionKeyGestures() and enableA11yTopRowShortcut()
// gate the color-inversion key gesture and the top-row accessibility key.
```

之前版本中使用的 `enableTalkbackAndMagnifierKeyGestures` 和 `enableVoiceAccessKeyGestures` 标志已移除，因为通过键盘切换放大和语音访问功能已成为无条件操作。这些手势允许使用物理键盘（包括连接到平板的外接键盘）的用户在不触摸屏幕的情况下切换 TalkBack、放大、选择朗读、语音访问和色彩反转功能。

### 46.9.7 快捷方式的配置与持久化

每种快捷方式类型在 `Settings.Secure` 中维护其目标分配。`ShortcutConstants` 中的 `GENERAL_SHORTCUT_SETTINGS` 列表列举了这些设置，Android 17 新增了三个键（`ACCESSIBILITY_TOP_ROW_KEY_TARGETS`、`ACCESSIBILITY_QUICK_ACCESS_TARGETS` 和 `ACCESSIBILITY_KEY_GESTURE_TARGETS`），以匹配新的快捷方式类型：

```
Settings.Secure.ACCESSIBILITY_BUTTON_TARGETS          // Software shortcut
Settings.Secure.ACCESSIBILITY_SHORTCUT_TARGET_SERVICE // Hardware shortcut
Settings.Secure.ACCESSIBILITY_DISPLAY_MAGNIFICATION_ENABLED // Triple-tap
Settings.Secure.ACCESSIBILITY_QS_TARGETS              // Quick Settings
Settings.Secure.ACCESSIBILITY_GESTURE_TARGETS         // Gesture
Settings.Secure.ACCESSIBILITY_TOP_ROW_KEY_TARGETS     // Top-row key (new in 17)
Settings.Secure.ACCESSIBILITY_QUICK_ACCESS_TARGETS    // Quick access (new in 17)
Settings.Secure.ACCESSIBILITY_KEY_GESTURE_TARGETS     // Key gesture (new in 17)
```

`AccessibilityUserState` 类跟踪每个用户的快捷方式类型到目标服务的完整映射，`ShortcutUtils` 提供了读取和写入这些分配的辅助方法。

### 46.9.8 快捷方式激活流程

当快捷方式被激活时，执行以下流程：

```mermaid
flowchart TD
    A[Shortcut Triggered] --> B{Which type?}
    B -->|Hardware| C[Volume keys held 3s]
    B -->|Software| D[Nav bar / FAB tapped]
    B -->|Triple-tap| E["Triple-tap detected<br/>by MagnificationGestureHandler"]
    B -->|Gesture| F["Two-finger triple-tap<br/>by TouchExplorer"]
    B -->|Quick Settings| G[QS tile tapped]
    B -->|Keyboard| H["Key gesture detected<br/>by InputManager"]

    C --> I[AccessibilityShortcutController]
    D --> J{Multiple targets?}
    E --> K[Toggle magnification]
    F --> I
    G --> L[Toggle feature directly]
    H --> I

    J -->|One| M[Activate service directly]
    J -->|Multiple| N[Show chooser dialog]
    I --> O{Target is service?}
    O -->|Yes| P[Enable/disable service]
    O -->|No| Q{Framework feature?}
    Q -->|Yes| R[Toggle Setting]
    Q -->|No| S[Launch activity]
```

### 46.9.9 无障碍按钮选择器

当多个服务分配给软件快捷方式时，点击无障碍按钮会显示一个选择器：

```
com.android.internal.accessibility.dialog.AccessibilityButtonChooserActivity
com.android.internal.accessibility.dialog.AccessibilityShortcutChooserActivity
```

选择器显示所有已分配的目标及其图标和标签。它还提供了一个“编辑快捷方式”选项，可直接链接到无障碍快捷方式设置。该对话框以 `TYPE_KEYGUARD_DIALOG` 窗口类型显示，确保显示在其他内容之上但位于系统对话框之下。

### 46.9.10 快捷方式状态记录

快捷方式的激活通过日志指标进行跟踪，用于使用情况分析：

```java
// AccessibilityManagerService.java
static final String METRIC_ID_QS_SHORTCUT_ADD =
    "accessibility.value_qs_shortcut_add";
static final String METRIC_ID_QS_SHORTCUT_REMOVE =
    "accessibility.value_qs_shortcut_remove";
```

`AccessibilityStatsLogUtils.logAccessibilityShortcutActivated()` 方法记录每次快捷方式激活，包括快捷方式类型、目标服务和时间戳。这些数据有助于 Android 团队了解哪些快捷方式使用最多，并指导未来的用户体验改进。

### 46.9.11 助听设备集成

无障碍快捷方式系统包含对助听设备的特殊处理：

```java
public static final ComponentName ACCESSIBILITY_HEARING_AIDS_COMPONENT_NAME =
    new ComponentName("com.android.server.accessibility", "HearingAids");
```

当助听设备快捷方式被激活时，会启动一个专用的助听设备对话框：

```java
static final String ACTION_LAUNCH_HEARING_DEVICES_DIALOG =
    "com.android.systemui.action.LAUNCH_HEARING_DEVICES_DIALOG";
```

这允许使用助听设备的用户快速访问其设备设置、音量调整和路径偏好，而无需浏览完整的设置层级。

在 Android 17 中，助听设备相关功能增加了一个虽小但有用的粘合剂：当 `hearingDevicesInputRoutingControl` 设置库标志启用时，AMS 会构造一个 `HearingDevicePhoneCallNotificationController`，并在 `init()` 中开始监听通话状态：

```
frameworks/base/services/accessibility/java/com/android/server/accessibility/
    HearingDevicePhoneCallNotificationController.java
```

它在通话期间显示一个通知，以便助听设备用户无需在通话过程中翻阅设置，即可将通话音频路由到助听设备（或从助听设备移除）。
## 46.10 键盘按键手势与顶行无障碍键

Android 17 显著完善了从早期版本开始发展的键盘驱动无障碍功能。两个变化发生了：许多以前由功能标记控制的按键手势现在变为始终开启，并且引入了一种新的专用**顶行无障碍键**快捷键类型，用于在功能行上配备物理无障碍键的键盘。

### 46.10.1 AMS 注册的按键手势

如第 46.2.4 节所示，AMS 在 `init()` 中构建了一个 `KeyGestureEvent` 类型列表，并将其注册到 `InputManager` 中。在 Android 17 中，注册的集合为：

| 按键手势 | 控制条件 |
|-------------|----------|
| `KEY_GESTURE_TYPE_TOGGLE_DISPLAY_COLOR_INVERSION` | `enableColorInversionKeyGestures()` |
| `KEY_GESTURE_TYPE_ACTIVATE_SELECT_TO_SPEAK` | `enableSelectToSpeakKeyGestures()` |
| `KEY_GESTURE_TYPE_TOGGLE_MAGNIFICATION` | 始终注册 |
| `KEY_GESTURE_TYPE_TOGGLE_SCREEN_READER` | `enableTalkbackKeyGestures()` |
| `KEY_GESTURE_TYPE_TOGGLE_VOICE_ACCESS` | 始终注册 |
| `KEY_GESTURE_TYPE_TOGGLE_TOP_ROW_ACCESSIBILITY_KEY` | `enableA11yTopRowShortcut()` |

常量位于：

```
frameworks/base/core/java/android/hardware/input/KeyGestureEvent.java
```

其中 `KEY_GESTURE_TYPE_TOGGLE_TOP_ROW_ACCESSIBILITY_KEY` 的值为 88。当输入子系统检测到这些手势之一时，它会回调 AMS 的 `mKeyGestureEventHandler`，该处理器将事件分派到匹配的功能。

### 46.10.2 顶行无障碍键

某些键盘在功能（顶）行上提供了一个专用的无障碍键。Android 17 将其建模为独立的快捷键类型 `UserShortcutType.TOP_ROW_KEY`（值 `1 << 7`，第 46.9.1 节），并在 `Settings.Secure.ACCESSIBILITY_TOP_ROW_KEY_TARGETS` 中拥有其持久的目标列表。当按下该键时，输入管道会触发 `KEY_GESTURE_TYPE_TOGGLE_TOP_ROW_ACCESSIBILITY_KEY`，AMS 将其路由到通用的快捷键激活路径：

```java
// AccessibilityManagerService.java, line 822
if (gestureType
        == KeyGestureEvent.KEY_GESTURE_TYPE_TOGGLE_TOP_ROW_ACCESSIBILITY_KEY) {
    performAccessibilityShortcutInternal(displayId, TOP_ROW_KEY,
            /* targetName= */ null);
    ...
}
```

整个功能由 `android.view.accessibility.Flags` 的 `enableA11yTopRowShortcut()` 控制。当该标志关闭时，AMS 会跳过手势注册以及针对每个用户的顶行目标列表读写（`AccessibilityManagerService.java`，第 711、3786 和 4065 行），因此未配备该键的设备不会看到任何行为变化。

```mermaid
flowchart TD
    A["Top-row accessibility key pressed"] --> B["InputManager raises<br/>KEY_GESTURE_TYPE_TOGGLE_TOP_ROW_ACCESSIBILITY_KEY"]
    B --> C["AMS mKeyGestureEventHandler"]
    C --> D["performAccessibilityShortcutInternal(TOP_ROW_KEY)"]
    D --> E{"Targets for<br/>TOP_ROW_KEY?"}
    E -->|"One"| F["Toggle that feature/service"]
    E -->|"Multiple"| G["Show shortcut chooser"]
    E -->|"None"| H["No-op"]
```

### 46.10.3 快速访问快捷键类型

与顶行键一起，Android 17 添加了 `UserShortcutType.QUICK_ACCESS`（值 `1 << 8`），持久化存储在 `Settings.Secure.ACCESSIBILITY_QUICK_ACCESS_TARGETS` 中。AMS 通过与其他快捷键类型相同的 `readAccessibilityShortcutTargetsLocked` / `updateAccessibilityShortcutTargetsLocked` 机制读写其目标（`AccessibilityManagerService.java`，第 3790 和 3923 行），从而在添加新入口点时保持快捷键模型的一致性。
## 46.11 鼠标键与虚拟指针控制

第 46.4.6 节介绍了 `MouseKeysInterceptor`。Android 17 以两种重要方式对其进行了重写，这两种方式都值得特别说明，因为它们改变了该功能与平台其余部分的集成方式。

### 46.11.1 通过 VirtualMouse 驱动光标

在早期版本中，鼠标键的移动由自定义处理器（bespoke handler）产生。在 Android 17 中，该处理器（`MouseEventHandler`）已被删除，取而代之的是拦截器拥有一个 `android.hardware.input.VirtualMouse` —— 与虚拟显示（virtual displays）使用的虚拟输入设备抽象相同：

```java
// MouseKeysInterceptor.java
import android.hardware.input.VirtualMouse;
import android.hardware.input.VirtualMouseButtonEvent;
import android.hardware.input.VirtualMouseRelativeEvent;
import android.hardware.input.VirtualMouseScrollEvent;
```

每当在「设置（Settings）」中启用鼠标键功能时，就会创建一个新的 `VirtualMouse`，并为其赋予唯一的设备名称。通过它发送相对移动、按键和滚动事件，意味着合成的指针流经标准输入路径，在下游与真实的鼠标无异——这修复了一类因自定义路径偏离真实鼠标行为而引发的 bug。

### 46.11.2 数字小键盘按键需要 Num Lock

拦截器接受主键布局（primary key layout）和数字小键盘。数字小键盘的映射取决于是否启用了 Num Lock，这样当 Num Lock 关闭时，数字小键盘按键保持正常的数字输入行为：

```java
// MouseKeysInterceptor.java, lines 716-718
// If we are using numpad keys, they only work if Num Lock is on.
boolean isNumLockOn = (event.getMetaState() & KeyEvent.META_NUM_LOCK_ON) != 0;
if (keyCode == mouseKeyEvent.getNumpadKeyCode(inputDevice) && !isNumLockOn) {
    // skip: treat as a normal numpad key
}
```

一个按设备区分的功能缓存（`mDeviceNumpadCapabilityCache`）记录了每个已连接键盘是否拥有完整的数字小键盘按键集，因此数字小键盘映射仅在那些实际拥有数字小键盘的键盘上提供。
## 46.12 无障碍服务的高级保护模式

Android 17 中最具安全性的无障碍变化，是无障碍框架与 **高级保护模式（Advanced Protection Mode, APM，在源代码中也写作 AAPM）** 的集成。高级保护模式是一种设备级的高安全态势；当用户开启它时，一组已注册的“特性（features）”会收紧各个子系统。其中一个特性 `FEATURE_ID_RESTRICT_NON_TOOL_A11Y_SERVICES` 会限制哪些无障碍服务可以运行。

### 46.12.1 为何要限制无障碍服务

无障碍服务是用户在 Android 上可授予的最强大的权限之一：它们可以读取屏幕内容、观察输入并注入操作。正是这种能力被恶意软件所滥用。高级保护模式通过只允许那些真正声明自己是无障碍工具（在其元数据中设置 `isAccessibilityTool="true"`）的服务运行，并关闭所有其他服务，来应对这一问题。

### 46.12.2 特性注册

一个小的提供者（provider）向高级保护服务暴露无障碍特性：

```
frameworks/base/services/core/java/com/android/server/accessibility/
    AccessibilityServiceAdvancedProtectionProvider.java
```

```java
public class AccessibilityServiceAdvancedProtectionProvider
        extends AdvancedProtectionProvider {
    @Override
    public @NonNull List<Integer> getFeatureIds(@NonNull Context context) {
        return List.of(FEATURE_ID_RESTRICT_NON_TOOL_A11Y_SERVICES);
    }
}
```

`FEATURE_ID_RESTRICT_NON_TOOL_A11Y_SERVICES` 在 `frameworks/base/core/java/android/security/advancedprotection/AdvancedProtectionManager.java` 中定义为 id `6`。

### 46.12.3 AMS 如何接入自身

AMS 在启动时注册以监听 APM 状态变化，但仅在 `PHASE_BOOT_COMPLETED` 之后（这样设备政策和高级保护服务才可用）且 `extendAapmToA11yServices()` 标志被设置时才进行：

```java
// AccessibilityManagerService.java, line 1021
if (phase == SystemService.PHASE_BOOT_COMPLETED) {
    mDevicePolicyManager = mContext.getSystemService(DevicePolicyManager.class);
    if (android.security.Flags.extendAapmToA11yServices()) {
        mAdvancedProtectionManager =
            mContext.getSystemService(AdvancedProtectionManager.class);
        if (mAdvancedProtectionManager != null) {
            mAdvancedProtectionManager.registerAdvancedProtectionFeatureCallback(
                new int[]{FEATURE_ID_RESTRICT_NON_TOOL_A11Y_SERVICES},
                new HandlerExecutor(BackgroundThread.getHandler()),
                this::handleAdvancedProtectionModeStateChanged);
        }
    }
}
```

### 46.12.4 通过全局用户限制强制执行

当 APM 状态切换时，`handleAdvancedProtectionModeStateChanged()` 将特性状态转换为设备策略全局用户限制 `UserManager.DISALLOW_NON_TOOL_ACCESSIBILITY_SERVICE`（字符串值为 `"no_non_tool_accessibility_service"`）：

```java
// AccessibilityManagerService.java, line 1415
void handleAdvancedProtectionModeStateChanged(
        List<AdvancedProtectionFeature> features) {
    ...
    if (apmOn) {
        mDevicePolicyManager.addUserRestrictionGlobally(
            ADVANCED_PROTECTION_SYSTEM_ENTITY,
            UserManager.DISALLOW_NON_TOOL_ACCESSIBILITY_SERVICE);
    } else {
        mDevicePolicyManager.clearUserRestrictionGlobally(
            ADVANCED_PROTECTION_SYSTEM_ENTITY,
            UserManager.DISALLOW_NON_TOOL_ACCESSIBILITY_SERVICE);
    }
    ...
}
```

通过设备策略限制（而非自定义检查）来路由，使得框架的其余部分能够像对待企业管理的无障碍许可名单一样，处理 APM 驱动的阻止。

### 46.12.5 计算允许运行的集合

决定哪些服务可以运行的实际决策位于 `getPermittedAccessibilityServicePackages()` 中。其优先级规则十分精确：

```java
// AccessibilityManagerService.java, line 7486
Set<String> getPermittedAccessibilityServicePackages(
        @Nullable List<String> adminPermittedServices, int userId) {
    if (!android.security.Flags.extendAapmToA11yServices()) {
        return getPermittedServicesLegacy(adminPermittedServices, userId);
    }
    // If an Enterprise Admin explicitly set an allowlist, Admin intent overrides AAPM.
    if (adminPermittedServices != null) {
        return getPermittedServicesLegacy(adminPermittedServices, userId);
    }
    final boolean apmOn = mUmi.hasUserRestriction(
            UserManager.DISALLOW_NON_TOOL_ACCESSIBILITY_SERVICE, userId);
    if (!apmOn) {
        return getPermittedServicesLegacy(adminPermittedServices, userId);
    }
    return getPermittedServicesStrictApm(userId);
}
```

```mermaid
flowchart TD
    A["getPermittedAccessibilityServicePackages"] --> B{"extendAapmToA11yServices flag on?"}
    B -->|No| L["Legacy: admin allowlist + system services"]
    B -->|Yes| C{"Enterprise admin allowlist set?"}
    C -->|Yes| L
    C -->|No| D{"APM user restriction active?"}
    D -->|No| L
    D -->|Yes| S["Strict APM: only packages with a tool service"]
```

关键优先级：**显式的企业管理员许可名单优先于 APM**。只有当没有管理员许可名单且 APM 处于活动状态时，AMS 才会切换到 `getPermittedServicesStrictApm()`，该方法扫描已安装的服务，只允许包含至少一个标记为无障碍工具的服务包，过滤掉所有声明为非工具的服务。

### 46.12.6 强制执行前的日志记录

`AdvancedProtectionService` 会记录在 APM 实际开启之前 *将会* 被禁用的服务和快捷方式数量，以便平台了解影响范围。AMS 通过以下方式暴露计数：

```java
// AccessibilityManagerService.java, line 1365
AccessibilityManagerInternal.AccessibilityFeatureRestrictedCounts
        getA11yFeatureRestrictedCounts(int userId) { ... }
```

该方法返回当前已启用但其包不在最终允许集合中的服务数量和已分配的快捷方式数量，使用的计算逻辑与强制执行路径中的旧版-严格逻辑相同。
## 46.13 取色器（EyeDropper）应用

取色器（EyeDropper）（`packages/apps/EyeDropper/`，包名 `com.android.eyedropper`）是一个小型系统应用，允许用户选取屏幕上的单个像素，并将该像素的颜色返回给调用方。它是一个通用颜色选择器：任何应用都可以通过公开的 `OPEN_EYE_DROPPER` 意图（intent）调用它，并获取所选像素的 ARGB 值。其屏幕上的瞄准镜（reticle）具有无障碍（accessibility）渊源：尺寸和绘制方式改编自「无障碍扫描」（Accessibility Scanner）的颜色选择器（`res/values/dimens.xml` 注明了瞄准镜“复制自无障碍扫描颜色选择器”，而 `ui/touchscreen/TouchscreenReticle.kt` 引用了无障碍审核工具的选择器 UI）。这正是本章将其归入此范畴的缘由，但该意图本身是为任意调用方设计的，并非局限于某种低视力（low-vision）或色觉（color-vision）功能。

### 46.13.1 功能与调用方式

该应用暴露了一个活动（Activity）`MainActivity`，其意图过滤器（intent filter）为 `android.intent.action.OPEN_EYE_DROPPER`。该动作及其结果附加信息（result extra）在框架（framework）中声明，因此调用方无需直接依赖应用包：

```java
// frameworks/base/core/java/android/content/Intent.java:4754
// Activity Action: Launch an eye dropper. It allows the user to pick a pixel
// on the display. The color of the selected pixel is returned to the
// requesting activity as an activity result. Pixels from secure windows and
// protected buffers are blacked out.
// Output: EXTRA_COLOR is the color of the selected pixel in ARGB (0xFFRRGGBB).
public static final String ACTION_OPEN_EYE_DROPPER =
        "android.intent.action.OPEN_EYE_DROPPER";
```

调用方以启动活动并获取结果（startActivityForResult）的方式发起调用；选定颜色后，活动设置 `RESULT_OK`，并将 ARGB 整数值放入 `Intent.EXTRA_COLOR` 中；取消时则设置 `RESULT_CANCELED`（详见 `MainActivity.sendColor`/`onAbort`）。该动作受 `enable_eye_dropper_api` aconfig 标志（`packages/apps/EyeDropper/flags/`）控制，且活动主题为透明，因此可以覆盖在屏幕当前内容之上。

### 46.13.2 颜色选取机制

`MainActivity` 本身不绘制选择器。在首次窗口获得焦点时，它会截取每个已连接显示屏的屏幕截图，并绑定到 `EyeDropperControllerService`，通过本地 Binder（`EyeDropperServiceConnection`）将每个显示屏的截图传递给它。屏幕截图通过 `IWindowManager.screenCapture` 获取，其中安全内容（secure-content）和受保护内容（protected-content）策略均设为 `REDACT`，因此受保护的界面区域会以黑色遮盖而非可读形式返回（`util/ScreenCaptureHelper.kt`）。捕获到的硬件位图（hardware bitmap）会复制到软件 `ARGB_8888` 位图中，以便通过 `getPixel()` 读取单个像素。

该服务为每个显示屏渲染一个透明覆盖层（overlay），并运行两种输入模式之一：针对桌面窗口系统的指针/瞄准镜模式（基于光标驱动）和触屏瞄准镜模式（`ui/touchscreen/`）。当用户确认选取一个像素时，覆盖层报告坐标，服务从对应显示屏的屏幕截图中读取颜色，移除所有覆盖层，然后活动将颜色返回给调用方。输入设备或显示变化、配置变更或按下 Escape 键都会触发相同的取消路径，因此请求始终以结果或取消状态结束。

```mermaid
sequenceDiagram
    participant Caller as "Caller activity"
    participant MA as "MainActivity"
    participant WM as "IWindowManager"
    participant Svc as "EyeDropperControllerService"
    participant User as "User"
    Caller->>MA: "startActivityForResult(OPEN_EYE_DROPPER)"
    MA->>WM: "screenCapture(REDACT secure/protected)"
    WM-->>MA: "per-display screenshots"
    MA->>Svc: "bind + showUiOverlay()"
    Svc->>User: "transparent reticle overlay"
    User->>Svc: "pick pixel (or abort)"
    Svc->>MA: "onSelectColor(argb) / onAbort()"
    MA-->>Caller: "RESULT_OK + EXTRA_COLOR (or RESULT_CANCELED)"
```

该应用拥有三个特权权限（privileged permission）来完成这项工作：`INTERNAL_SYSTEM_WINDOW`（用于添加覆盖层）、`READ_FRAME_BUFFER`（用于屏幕截图）和 `INJECT_EVENTS`（用于读取光标位置）（`AndroidManifest.xml`）。
## 46.14 动手实践

本节提供动手练习，用于探索无障碍框架。

### 46.14.1 练习：检查无障碍树

使用 `uiautomator` 转储无障碍树，并与视图层级进行比较：

```bash
# Dump the accessibility tree
adb shell uiautomator dump /sdcard/a11y-tree.xml
adb pull /sdcard/a11y-tree.xml

# Alternatively, use the accessibility dump command
adb shell dumpsys accessibility
```

打开 `a11y-tree.xml`，并识别：

1. 哪些视图具有 `content-desc` 属性？
2. 哪些视图标记为 `clickable="true"`，但没有 `content-desc`？
3. 是否有任何 `ImageView` 元素缺少内容描述？

### 46.14.2 练习：编写一个最小化的无障碍服务

创建一个最小化的无障碍服务，将所有事件记录到 logcat：

**步骤 1：创建服务类。**

```java
package com.example.a11ydemo;

import android.accessibilityservice.AccessibilityService;
import android.util.Log;
import android.view.accessibility.AccessibilityEvent;

public class LoggingAccessibilityService extends AccessibilityService {
    private static final String TAG = "A11yDemo";

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        Log.d(TAG, "Event: " + event.getEventType()
            + " pkg=" + event.getPackageName()
            + " cls=" + event.getClassName()
            + " text=" + event.getText());
    }

    @Override
    public void onInterrupt() {
        Log.d(TAG, "Service interrupted");
    }

    @Override
    protected void onServiceConnected() {
        Log.d(TAG, "Service connected");
    }
}
```

**步骤 2：创建配置 XML（`res/xml/a11y_config.xml`）。**

```xml
<?xml version="1.0" encoding="utf-8"?>
<accessibility-service
    xmlns:android="http://schemas.android.com/apk/res/android"
    android:accessibilityEventTypes="typeAllMask"
    android:accessibilityFeedbackType="feedbackGeneric"
    android:accessibilityFlags="flagReportViewIds"
    android:canRetrieveWindowContent="true"
    android:notificationTimeout="100"
    android:isAccessibilityTool="true"
    android:description="@string/a11y_service_description" />
```

**步骤 3：在 AndroidManifest.xml 中声明。**

```xml
<service
    android:name=".LoggingAccessibilityService"
    android:exported="true"
    android:permission="android.permission.BIND_ACCESSIBILITY_SERVICE">
    <intent-filter>
        <action android:name=
            "android.accessibilityservice.AccessibilityService" />
    </intent-filter>
    <meta-data
        android:name="android.accessibilityservice"
        android:resource="@xml/a11y_config" />
</service>
```

**步骤 4：启用服务**，通过 设置 > 无障碍 > 已下载的服务，然后观察 logcat：

```bash
adb logcat -s A11yDemo
```

浏览任意应用并观察事件流。注意事件频率以及每个事件携带的信息。

### 46.14.3 练习：探索触摸探索状态转换

启用 TalkBack，然后通过启用调试日志来观察触摸探索状态：

```bash
# Enable TouchExplorer debug logging
adb shell setprop log.tag.TouchExplorer DEBUG
```

执行以下交互操作，并在 logcat 中观察状态转换：

1. **单指慢速拖动**：触摸并缓慢在屏幕上移动。观察悬停事件和无障碍焦点变化。

2. **双击**：触摸一个元素，然后双击。观察无障碍焦点节点上的点击动作。

3. **双指拖动**：放置两根手指并滚动。观察向 `STATE_DRAGGING` 的转换。

4. **滑动手势**：向右滑动移动到下一个元素，然后向左滑动移动到上一个元素。

5. **双指三击**：观察快捷方式激活。

### 46.14.4 练习：测试放大手势

通过 设置 > 无障碍 > 放大 启用放大功能。

1. **三击**屏幕任意位置。观察缩放动画和放大状态。

2. **在放大状态下**，使用两根手指平移视口。观察放大中心如何移动。

3. **在放大状态下**，使用捏合手势调整缩放级别。

4. **三击并按住**以临时放大。按住时移动手指。松开并观察恢复到原始状态。

5. **转储放大状态**：
   ```bash
   adb shell dumpsys accessibility | grep -A 20 "Magnification"
   ```

### 46.14.5 练习：审计内容描述

使用无障碍扫描器应用（可从 Google Play 获取）或编写脚本审计缺失的内容描述：

```bash
# Dump the accessibility tree and find elements without descriptions
adb shell uiautomator dump /sdcard/a11y.xml
adb pull /sdcard/a11y.xml
```

然后搜索没有内容描述的可点击或可聚焦元素：

```python
import xml.etree.ElementTree as ET

tree = ET.parse('a11y.xml')
root = tree.getroot()

for node in root.iter('node'):
    clickable = node.get('clickable') == 'true'
    content_desc = node.get('content-desc', '')
    text = node.get('text', '')
    class_name = node.get('class', '')

    if clickable and not content_desc and not text:
        bounds = node.get('bounds', '')
        print(f"MISSING: {class_name} at {bounds}")
```

### 46.14.6 练习：监控无障碍管理器服务事件分发

使用无障碍跟踪工具详细观察事件分发：

```bash
# Enable accessibility tracing
adb shell cmd accessibility
# (lists available commands)

# Dump full accessibility state
adb shell dumpsys accessibility
```

转储输出包括：

- 当前用户无障碍状态
- 已启用的服务及其配置
- 绑定的服务及其能力
- 带有无障碍窗口 ID 的窗口列表
- 放大状态
- 输入过滤器配置

### 46.14.7 练习：实现一个类似 Switch Access 的扫描器

构建一个简化版的 Switch Access，每次高亮一个元素：

```java
public class SimpleScannerService extends AccessibilityService {
    private List<AccessibilityNodeInfo> mScanTargets = new ArrayList<>();
    private int mCurrentIndex = 0;

    @Override
    protected void onServiceConnected() {
        // Collect all actionable nodes
        refreshScanTargets();
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        if (event.getEventType() ==
                AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) {
            refreshScanTargets();
        }
    }

    @Override
    protected boolean onKeyEvent(KeyEvent event) {
        if (event.getKeyCode() == KeyEvent.KEYCODE_SPACE
                && event.getAction() == KeyEvent.ACTION_UP) {
            // Space = advance to next element
            advanceScan();
            return true;
        }
        if (event.getKeyCode() == KeyEvent.KEYCODE_ENTER
                && event.getAction() == KeyEvent.ACTION_UP) {
            // Enter = activate current element
            activateCurrent();
            return true;
        }
        return false;
    }

    private void refreshScanTargets() {
        mScanTargets.clear();
        mCurrentIndex = 0;
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root != null) {
            collectActionableNodes(root, mScanTargets);
            root.recycle();
        }
    }

    private void collectActionableNodes(
            AccessibilityNodeInfo node,
            List<AccessibilityNodeInfo> targets) {
        if (node.isClickable() && node.isVisibleToUser()) {
            targets.add(AccessibilityNodeInfo.obtain(node));
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                collectActionableNodes(child, targets);
                child.recycle();
            }
        }
    }

    private void advanceScan() {
        if (mScanTargets.isEmpty()) return;
        // Clear previous focus
        if (mCurrentIndex < mScanTargets.size()) {
            mScanTargets.get(mCurrentIndex).performAction(
                AccessibilityNodeInfo.ACTION_CLEAR_ACCESSIBILITY_FOCUS);
        }
        // Advance
        mCurrentIndex = (mCurrentIndex + 1) % mScanTargets.size();
        // Set new focus
        mScanTargets.get(mCurrentIndex).performAction(
            AccessibilityNodeInfo.ACTION_ACCESSIBILITY_FOCUS);
    }

    private void activateCurrent() {
        if (mCurrentIndex < mScanTargets.size()) {
            mScanTargets.get(mCurrentIndex).performAction(
                AccessibilityNodeInfo.ACTION_CLICK);
        }
    }

    @Override
    public void onInterrupt() { }
}
```

此练习演示了 Switch Access 的核心原理：树遍历、节点过滤、无障碍焦点管理和动作执行。

### 46.14.8 练习：端到端追踪无障碍事件

在事件管道的每个阶段设置断点或添加日志记录，并在任意应用中点击一个按钮。追踪事件经过：

1. 应用进程中的 `View.sendAccessibilityEvent()`
2. 应用进程中的 `ViewRootImpl.requestSendAccessibilityEvent()`
3. 穿越 Binder 的 `AccessibilityManager.sendAccessibilityEvent()`
4. system_server 中的 `AccessibilityManagerService.sendAccessibilityEvent()`
5. `AccessibilitySecurityPolicy.canDispatchAccessibilityEventLocked()` 检查
6. `dispatchAccessibilityEventLocked()` 到绑定的服务
7. 穿越 Binder 的 `AccessibilityServiceConnection.notifyAccessibilityEvent()`
8. 服务进程中的 `AccessibilityService.onAccessibilityEvent()`

记录每个阶段的时序。在典型设备上，从视图事件到服务回调的端到端延迟为 5-15 毫秒。

### 46.14.9 练习：检查放大内部实现

通过 WindowManager 检查显示放大状态，探索放大实现：

```bash
# Check current magnification spec
adb shell dumpsys window displays | grep -A 5 "MagnificationSpec"

# Enable magnification via settings
adb shell settings put secure accessibility_display_magnification_enabled 1

# Set magnification scale
adb shell settings put secure accessibility_display_magnification_scale 3.0

# Check magnification mode
adb shell settings get secure accessibility_magnification_mode
```

启用放大并三击缩放后：

```bash
# Observe the magnification spec change
adb shell dumpsys accessibility | grep -i magnif
```

注意当您平移和缩放时，`MagnificationSpec` 值如何变化。

### 46.14.10 练习：构建无障碍审计工具

结合本章知识构建一个全面的无障碍审计工具：

```java
public class AuditService extends AccessibilityService {
    private static final String TAG = "A11yAudit";

    @Override
    protected void onServiceConnected() {
        auditCurrentScreen();
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        if (event.getEventType() ==
                AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) {
            auditCurrentScreen();
        }
    }

    private void auditCurrentScreen() {
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return;

        int totalNodes = 0;
        int clickableWithoutLabel = 0;
        int imagesWithoutDescription = 0;
        int smallTouchTargets = 0;

        List<AccessibilityNodeInfo> queue = new ArrayList<>();
        queue.add(root);

        while (!queue.isEmpty()) {
            AccessibilityNodeInfo node = queue.remove(0);
            totalNodes++;

            // Check: clickable without label
            if (node.isClickable() && TextUtils.isEmpty(
                    node.getContentDescription())
                    && TextUtils.isEmpty(node.getText())) {
                clickableWithoutLabel++;
                Log.w(TAG, "Unlabeled clickable: "
                    + node.getClassName() + " "
                    + node.getViewIdResourceName());
            }

            // Check: ImageView without description
            if ("android.widget.ImageView".equals(
                    node.getClassName().toString())
                    && TextUtils.isEmpty(
                        node.getContentDescription())) {
                imagesWithoutDescription++;
            }

            // Check: touch target size (48dp minimum)
            Rect bounds = new Rect();
            node.getBoundsInScreen(bounds);
            float density = getResources()
                .getDisplayMetrics().density;
            float widthDp = bounds.width() / density;
            float heightDp = bounds.height() / density;
            if (node.isClickable()
                    && (widthDp < 48 || heightDp < 48)) {
                smallTouchTargets++;
            }

            // Recurse into children
            for (int i = 0; i < node.getChildCount(); i++) {
                AccessibilityNodeInfo child = node.getChild(i);
                if (child != null) {
                    queue.add(child);
                }
            }
        }

        Log.i(TAG, "=== Accessibility Audit ===");
        Log.i(TAG, "Total nodes: " + totalNodes);
        Log.i(TAG, "Clickable without label: "
            + clickableWithoutLabel);
        Log.i(TAG, "Images without description: "
            + imagesWithoutDescription);
        Log.i(TAG, "Small touch targets (<48dp): "
            + smallTouchTargets);
    }

    @Override
    public void onInterrupt() { }
}
```

针对多个应用运行此工具并比较结果。常见问题包括：

- 没有 `contentDescription` 的 `ImageButton` 元素
- 未实现 `onInitializeAccessibilityNodeInfo()` 的自定义视图
- 小于推荐最小 48dp 的触摸目标
- 未提供 `CollectionInfo` / `CollectionItemInfo` 的列表
- 应标记为对无障碍不重要的装饰性图片

### 46.14.11 练习：探索无障碍设置数据库

无障碍框架将其配置存储在 `Settings.Secure` 中。探索这些设置以了解系统如何持久化状态：

```bash
# List all accessibility-related settings
adb shell settings list secure | grep -i access

# Key settings and their meanings
adb shell settings get secure enabled_accessibility_services
# Returns: colon-separated list of ComponentName strings

adb shell settings get secure touch_exploration_enabled
# Returns: 0 or 1

adb shell settings get secure accessibility_display_magnification_enabled
# Returns: 0 or 1

adb shell settings get secure accessibility_display_magnification_scale
# Returns: float (e.g., 2.0)

adb shell settings get secure accessibility_magnification_mode
# Returns: 1 (fullscreen), 2 (window), or 3 (all)

adb shell settings get secure accessibility_button_targets
# Returns: colon-separated list of ComponentName strings

adb shell settings get secure accessibility_shortcut_target_service
# Returns: ComponentName of hardware shortcut target

adb shell settings get secure accessibility_button_mode
# Returns: 0 (nav bar), 1 (floating menu), 2 (gesture)

adb shell settings get secure high_text_contrast_enabled
# Returns: 0 or 1

adb shell settings get secure accessibility_captioning_enabled
# Returns: 0 or 1
```

直接修改这些设置以切换无障碍功能，而无需使用设置界面。对于自动化测试特别有用。

### 46.14.12 练习：用于测试的 UiAutomation

`UiAutomation` 框架提供了程序化的无障碍服务访问用于测试。它使用与常规无障碍服务相同的基础设施，但由 `UiAutomationManager` 管理：

```java
// In an instrumentation test
UiAutomation uiAutomation = getInstrumentation().getUiAutomation();

// Get the root accessibility node
AccessibilityNodeInfo root =
    uiAutomation.getRootInActiveWindow();

// Perform a click on a button found by text
List<AccessibilityNodeInfo> nodes =
    root.findAccessibilityNodeInfosByText("Submit");
if (!nodes.isEmpty()) {
    nodes.get(0).performAction(AccessibilityNodeInfo.ACTION_CLICK);
}

// Wait for and check events
AccessibilityEvent event = uiAutomation.executeAndWaitForEvent(
    () -> {
        // Perform some action
        device.pressBack();
    },
    (e) -> e.getEventType() ==
        AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED,
    5000 // timeout ms
);
```

`UiAutomation` 通过特殊的 `UiAutomationManager.sendAccessibilityEventLocked()` 路径连接到 AMS，该路径确保测试事件无论正常的过滤规则如何都会被分发。

### 46.14.13 练习：观察事件流转换管道

通过观察不同功能启用时的行为，构建输入转换管道的心理模型：

```bash
# Scenario 1: Touch exploration only
adb shell settings put secure touch_exploration_enabled 1
# Pipeline: InputFilter -> TouchExplorer -> (output)

# Scenario 2: Magnification only
adb shell settings put secure \
    accessibility_display_magnification_enabled 1
# Pipeline: InputFilter -> MagnificationGestureHandler -> (output)

# Scenario 3: Both enabled
# Pipeline: InputFilter -> MagnificationGestureHandler
#           -> TouchExplorer -> (output)

# Scenario 4: With autoclick
# Pipeline: InputFilter -> MagnificationGestureHandler
#           -> TouchExplorer -> AutoclickController -> (output)
```

转换的顺序很重要。放大手势检测在触摸探索之前运行，因此用于放大的三击在 TouchExplorer 将其解释为双击加单击之前就被拦截。

### 46.14.14 练习：性能分析

测量无障碍服务对应用程序性能的影响：

```bash
# Enable method tracing while using accessibility
adb shell am profile start <package> /sdcard/a11y-trace.trace
# Interact with the app using TalkBack
adb shell am profile stop <package>
adb pull /sdcard/a11y-trace.trace
```

在 Android Studio 的分析器中打开跟踪，并查找：

- 在 `onInitializeAccessibilityNodeInfo()` 中花费的时间——对于服务查询的每个节点都会调用该方法
- 在 `sendAccessibilityEvent()` 中花费的时间——每个事件的开销
- 节点查询的 Binder 事务时间
- 视图层级遍历开销

常见的性能陷阱：

- 在频繁调用的代码路径中创建昂贵的 `AccessibilityNodeInfo` 对象
- 在 `onPopulateAccessibilityEvent()` 中执行繁重的计算
- 未回收 `AccessibilityNodeInfo` 对象，导致 GC 压力
- 产生深层次无障碍树的大型视图层级

---
## 总结

本章从系统服务的最底层到面向用户的功能，全面探讨了 Android 的辅助功能框架，这些功能使平台能够为残障人士所用。

关键的架构洞察如下：

1. **集中式协调**：「辅助功能管理器服务（AccessibilityManagerService）」是所有辅助功能协调的唯一中心节点。在 Android 17 中，它约有 7,600 行代码，负责任务事件分发、服务绑定、安全执行、窗口追踪、输入过滤和放大功能，并且现在还对辅助功能服务强制执行高级保护模式限制。

2. **事件驱动观察**：辅助功能事件系统允许服务被动观察 UI 变化，而无需修改应用行为。事件类型位掩码系统实现了高效过滤。

3. **内容自省**：「辅助功能节点信息（AccessibilityNodeInfo）」树提供了 UI 状态的完整、可序列化快照，可在进程边界间查询。预取系统和「辅助功能缓存（AccessibilityCache）」减轻了 Binder IPC 的性能开销。

4. **动作注入**：服务可以通过 `performAction()` API 代表用户执行操作，支持点击、滚动、文本输入和自定义动作。

5. **输入转换**：「事件流转换（EventStreamTransformation）」管道实现了触摸探索、放大手势和开关访问，在不修改输入驱动层的情况下重新解释输入事件流。

6. **分层安全**：框架的安全模型通过在权限要求、明确同意、事件过滤、源信息剥离和非工具警告之间取得平衡，既满足强大能力的需求，又保护用户安全。

辅助功能框架展示了 AOSP 最优雅的设计模式之一：一个通过丰富的事件和节点协议，在生产方（应用）和消费方（辅助功能服务）之间进行中介的集中式服务，同时维护强大的安全边界。理解这一架构对于任何构建自定义辅助功能服务、审核应用辅助功能合规性，或开发与辅助功能子系统交互的 AOSP 平台功能的人来说都至关重要。
## 关键源文件参考

| 文件 | 用途 |
|------|---------|
| `frameworks/base/services/accessibility/.../AccessibilityManagerService.java` | 中央系统服务（约 7,600 行） |
| `frameworks/base/core/.../accessibility/AccessibilityEvent.java` | 事件定义（约 2,000 行） |
| `frameworks/base/core/.../accessibility/AccessibilityNodeInfo.java` | 节点信息（约 9,200 行） |
| `frameworks/base/core/.../accessibility/AccessibilityManager.java` | 客户端管理器 |
| `frameworks/base/core/.../accessibilityservice/AccessibilityService.java` | 服务基类 |
| `frameworks/base/services/accessibility/.../AccessibilitySecurityPolicy.java` | 安全策略执行 |
| `frameworks/base/services/accessibility/.../AccessibilityServiceConnection.java` | 服务绑定 |
| `frameworks/base/services/accessibility/.../AbstractAccessibilityServiceConnection.java` | 服务连接基类 |
| `frameworks/base/services/accessibility/.../AccessibilityWindowManager.java` | 窗口追踪 |
| `frameworks/base/services/accessibility/.../AccessibilityUserState.java` | 每个用户的状态 |
| `frameworks/base/services/accessibility/.../AccessibilityInputFilter.java` | 输入管道集成 |
| `frameworks/base/services/accessibility/.../KeyEventDispatcher.java` | 按键事件路由 |
| `frameworks/base/services/accessibility/.../gestures/TouchExplorer.java` | 触摸探索 |
| `frameworks/base/services/accessibility/.../gestures/TouchState.java` | 触摸状态追踪 |
| `frameworks/base/services/accessibility/.../gestures/GestureManifold.java` | 手势识别 |
| `frameworks/base/services/accessibility/.../magnification/MagnificationController.java` | 放大协调 |
| `frameworks/base/services/accessibility/.../magnification/FullScreenMagnificationController.java` | 全屏缩放 |
| `frameworks/base/services/accessibility/.../magnification/FullScreenMagnificationGestureHandler.java` | 放大手势 |
| `frameworks/base/services/accessibility/.../magnification/WindowMagnificationGestureHandler.java` | 窗口放大 |
| `frameworks/base/services/accessibility/.../magnification/MagnificationKeyHandler.java` | 键盘放大 |
| `frameworks/base/services/accessibility/.../magnification/MagnificationScaleProvider.java` | 缩放约束 |
| `frameworks/base/services/accessibility/.../autoclick/AutoclickController.java` | 自动点击功能 |
| `frameworks/base/core/.../internal/accessibility/AccessibilityShortcutController.java` | 快捷键管理 |
| `frameworks/base/services/accessibility/.../EventStreamTransformation.java` | 输入管道接口 |
| `frameworks/base/services/accessibility/.../SystemActionPerformer.java` | 系统动作执行 |
| `frameworks/base/services/accessibility/.../BrailleDisplayConnection.java` | 盲文显示器支持 |
| `frameworks/base/services/accessibility/.../MouseKeysInterceptor.java` | 键盘驱动的鼠标指针（VirtualMouse、Num Lock） |
| `frameworks/base/services/accessibility/.../HearingDevicePhoneCallNotificationController.java` | 助听设备通话路由通知 |
| `frameworks/base/services/accessibility/.../magnification/FullScreenMagnificationPointerMotionEventFilter.java` | 光标跟随指针变换 |
| `frameworks/base/services/core/.../accessibility/AccessibilityServiceAdvancedProtectionProvider.java` | 高级保护模式功能提供程序 |
| `frameworks/base/core/.../security/advancedprotection/AdvancedProtectionManager.java` | APM 功能标识和实体 |
| `frameworks/base/core/.../internal/accessibility/common/ShortcutConstants.java` | 快捷键类型位掩码（UserShortcutType） |