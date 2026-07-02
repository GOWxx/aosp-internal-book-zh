# 第44章：小部件（Widgets）、远程视图（RemoteViews）与远程组合（RemoteCompose）

Android 小部件（Widgets）是该平台最古老且架构上最具特色的功能之一。与普通应用 UI 不同，小部件的视图层级（view hierarchy）存在于一个并非由它创建的进程中——通常是启动器（launcher）。这种跨进程（cross-process）渲染需求驱动了 `RemoteViews`、`AppWidgetService` 以及新的 `RemoteCompose` 子系统的整个设计。本章追溯了每一层：从提供者端的 `AppWidgetProvider`，到协调更新的系统服务，再到 `RemoteViews` 的操作序列化（action serialization）和布局填充管道（inflation pipeline），最后介绍可能最终完全取代 XML 布局方式的远程组合（RemoteCompose）引擎。

---
**注**：行内代码（如 `RemoteViews`）严格保留原样，未做翻译。技术术语首次出现时以「中文（English）」格式标注，后续沿用中文。
## 44.1 AppWidget 框架（AppWidget Framework）

客户端侧的 AppWidget 框架定义在
`frameworks/base/core/java/android/appwidget/` 目录中。它由 9 个 Java 文件组成（并非全部公开——`AppWidgetManagerInternal` 是一个系统内部接口），这些文件共同定义了微件提供者（widget providers，提供微件内容的应用）与微件宿主（widget hosts，显示微件的应用）之间的契约。

### 44.1.1 核心类（Core Classes）

该框架围绕五个核心类构建：

| 类（Class） | 角色（Role） | 行数（Lines） |
|---|---|---|
| `AppWidgetProvider` | 为提供者提供的 BroadcastReceiver 便捷封装 | 220 |
| `AppWidgetHost` | 宿主侧到 AppWidgetService 的连接 | 751 |
| `AppWidgetHostView` | 实际渲染 RemoteViews 的 View 容器 | 1,241 |
| `AppWidgetManager` | 系统服务客户端代理（单例） | 1,876 |
| `AppWidgetProviderInfo` | 描述微件提供者的 Parcelable 元数据 | 647 |

以及较新的补充类：

| 类（Class） | 角色（Role） | 行数（Lines） |
|---|---|---|
| `AppWidgetEvent` | 微件交互的参与度指标 | 401 |
| `PendingHostUpdate` | 宿主重连期间排队的更新类型 | ~100 |
| `AppWidgetConfigActivityProxy` | 跨配置文件配置活动的代理 | ~100 |
| `AppWidgetManagerInternal` | 系统服务器内部 API 接口 | ~50 |

### 44.1.2 AppWidgetProvider——提供者入口点（The Provider Entry Point）

`AppWidgetProvider`（220 行）继承自 `BroadcastReceiver`。它纯粹是一个便捷类：其所有功能均可通过原始广播接收器实现。它的 `onReceive()` 方法根据收到的 Intent 动作分发到对应的钩子方法：

```java
// frameworks/base/core/java/android/appwidget/AppWidgetProvider.java
public void onReceive(Context context, Intent intent) {
    String action = intent.getAction();
    if (AppWidgetManager.ACTION_APPWIDGET_ENABLE_AND_UPDATE.equals(action)) {
        this.onReceive(context, new Intent(intent)
                .setAction(AppWidgetManager.ACTION_APPWIDGET_ENABLED));
        this.onReceive(context, new Intent(intent)
                .setAction(AppWidgetManager.ACTION_APPWIDGET_UPDATE));
    } else if (AppWidgetManager.ACTION_APPWIDGET_UPDATE.equals(action)) {
        Bundle extras = intent.getExtras();
        if (extras != null) {
            int[] appWidgetIds = extras.getIntArray(
                    AppWidgetManager.EXTRA_APPWIDGET_IDS);
            if (appWidgetIds != null && appWidgetIds.length > 0) {
                this.onUpdate(context,
                        AppWidgetManager.getInstance(context), appWidgetIds);
            }
        }
    } else if (AppWidgetManager.ACTION_APPWIDGET_DELETED.equals(action)) {
        // ...extract single ID, call onDeleted()
    } else if (AppWidgetManager.ACTION_APPWIDGET_OPTIONS_CHANGED.equals(action)) {
        // ...extract options bundle, call onAppWidgetOptionsChanged()
    } else if (AppWidgetManager.ACTION_APPWIDGET_ENABLED.equals(action)) {
        this.onEnabled(context);
    } else if (AppWidgetManager.ACTION_APPWIDGET_DISABLED.equals(action)) {
        this.onDisabled(context);
    } else if (AppWidgetManager.ACTION_APPWIDGET_RESTORED.equals(action)) {
        // ...call onRestored() then onUpdate()
    }
}
```

分发逻辑很直观，但请注意组合广播动作 `ACTION_APPWIDGET_ENABLE_AND_UPDATE`。这是一个较新的优化（由 `COMBINED_BROADCAST_ENABLED` DeviceConfig 标志控制），它将启用和初始更新合并为一次广播，从而减少微件启动延迟。

子类可覆盖的钩子方法：

| 回调（Callback） | 何时调用（When Called） |
|---|---|
| `onUpdate()` | 周期性更新定时器触发，或微件首次绑定 |
| `onEnabled()` | 该提供者的第一个实例被放置在任意宿主机上 |
| `onDisabled()` | 该提供者的最后一个实例从所有宿主机中移除 |
| `onDeleted()` | 特定的微件实例被移除 |
| `onAppWidgetOptionsChanged()` | 微件大小或选项发生变化 |
| `onRestored()` | 微件实例从备份中恢复（随后会调用 onUpdate） |

### 44.1.3 AppWidgetHost——宿主入口点（The Host Entry Point）

`AppWidgetHost`（751 行）是宿主应用访问微件系统的句柄。例如，Launcher3 会创建一个宿主 ID 固定为 1024 的 `AppWidgetHost`。

该类具有三个关键的架构元素：

**1. IPC 回调桩（IPC Callback Stub）：**

```java
// frameworks/base/core/java/android/appwidget/AppWidgetHost.java
static class Callbacks extends IAppWidgetHost.Stub {
    private final WeakReference<Handler> mWeakHandler;

    public void updateAppWidget(int appWidgetId, RemoteViews views) {
        if (isLocalBinder() && views != null) {
            views = views.clone();
        }
        Handler handler = mWeakHandler.get();
        if (handler == null) return;
        Message msg = handler.obtainMessage(HANDLE_UPDATE,
                appWidgetId, 0, views);
        msg.sendToTarget();
    }
    // ... providerChanged, appWidgetRemoved, viewDataChanged, etc.
}
```

注意 `isLocalBinder()` 检查——当调用来自同一进程（system_server 调用自身）时，必须克隆 `RemoteViews` 以防止共享可变状态的损坏。

**2. 基于 Handler 的消息分发：**

六种消息类型通过 Handler 从回调桩流向处理程序：

| 常量（Constant） | 值（Value） | 含义（Meaning） |
|---|---|---|
| `HANDLE_UPDATE` | 1 | 新的 RemoteViews 可用 |
| `HANDLE_PROVIDER_CHANGED` | 2 | 提供者 APK 已更新 |
| `HANDLE_PROVIDERS_CHANGED` | 3 | 可用微件列表已更改 |
| `HANDLE_VIEW_DATA_CHANGED` | 4 | 集合数据失效 |
| `HANDLE_APP_WIDGET_REMOVED` | 5 | 微件实例在服务器端被移除 |
| `HANDLE_VIEW_UPDATE_DEFERRED` | 6 | 延迟更新的惰性展平 |

**3. 监听器注册表（SparseArray）：**

```java
private final SparseArray<AppWidgetHostListener> mListeners = new SparseArray<>();
```

每个微件实例由一个整数 `appWidgetId` 标识。监听器接口（`AppWidgetHostListener`）定义了：

- `updateAppWidget(RemoteViews views)`——应用新内容
- `onUpdateProviderInfo(AppWidgetProviderInfo)`——提供者发生更改
- `onViewDataChanged(int viewId)`——集合数据发生变化
- `updateAppWidgetDeferred(String, int)`——惰性求值路径
- `collectWidgetEvent()`——参与度指标收集

**服务绑定**在首次构建时惰性执行：

```java
private static void bindService(Context context) {
    synchronized (sServiceLock) {
        if (sServiceInitialized) return;
        sServiceInitialized = true;
        // Check for FEATURE_APP_WIDGETS
        IBinder b = ServiceManager.getService(Context.APPWIDGET_SERVICE);
        sService = IAppWidgetService.Stub.asInterface(b);
    }
}
```

### 44.1.4 AppWidgetProviderInfo——微件元数据（Widget Metadata）

`AppWidgetProviderInfo`（647 行）是一个 `Parcelable`，描述微件的功能。它由提供者清单中的 `<appwidget-provider>` XML 元数据填充。

关键字段：

| 字段（Field） | 类型（Type） | 描述（Description） |
|---|---|---|
| `provider` | `ComponentName` | BroadcastReceiver 的身份标识 |
| `minWidth/minHeight` | `int` | 以像素为单位的最小尺寸 |
| `minResizeWidth/Height` | `int` | 最小可调整尺寸 |
| `maxResizeWidth/Height` | `int` | 最大可调整尺寸 |
| `targetCellWidth/Height` | `int` | 网格单元格中的默认大小 |
| `updatePeriodMillis` | `int` | 请求的更新间隔（最短 30 分钟） |
| `initialLayout` | `int` | 初始布局的资源 ID |
| `initialKeyguardLayout` | `int` | 用于锁屏显示的布局 |
| `configure` | `ComponentName` | 配置活动 |
| `resizeMode` | `int` | 位掩码：RESIZE_HORIZONTAL, RESIZE_VERTICAL |
| `widgetCategory` | `int` | HOME_SCREEN, KEYGUARD, SEARCHBOX, NOT_KEYGUARD |
| `widgetFeatures` | `int` | RECONFIGURABLE, HIDE_FROM_PICKER, CONFIGURATION_OPTIONAL |
| `generatedPreviewCategories` | `int` | 具有可用生成预览的类别 |

### 44.1.5 AppWidgetEvent——参与度指标（Engagement Metrics）

`AppWidgetEvent`（401 行）是一个较新的补充（仍在 `frameworks/base/core/java/android/appwidget/flags.aconfig` 中的 `engagement_metrics` 标志下），用于跟踪用户与微件的交互：

```java
// frameworks/base/core/java/android/appwidget/AppWidgetEvent.java
public final class AppWidgetEvent implements Parcelable {
    public static final int MAX_NUM_ITEMS = 10;

    private final int mAppWidgetId;
    private final Duration mVisibleDuration;
    private final Instant mStart;
    private final Instant mEnd;
    private final Rect mPosition;
    private final int[] mClickedIds;   // max 10 view IDs
    private final int[] mScrolledIds;  // max 10 view IDs
}
```

`Builder` 类跟踪可见性窗口：

```java
public Builder startVisibility() {
    long now = System.currentTimeMillis();
    if (now < mStart) mStart = now;
    mLastVisibilityChangeMillis = SystemClock.uptimeMillis();
    return this;
}

public Builder endVisibility() {
    long now = System.currentTimeMillis();
    if (now > mEnd) mEnd = now;
    mDurationMillis += SystemClock.uptimeMillis() - mLastVisibilityChangeMillis;
    return this;
}
```

事件被序列化为 `PersistableBundle`，并通过 `AppWidgetHost.reportAllWidgetEvents()`（`frameworks/base/core/java/android/appwidget/AppWidgetHost.java:693`）报告给 `UsageStatsManager`。提供者通过 `AppWidgetManager.queryAppWidgetEvents()`（见第 44.10.3 节）查询其自身微件的事件。

### 44.1.6 微件生命周期（Widget Lifecycle）

```mermaid
sequenceDiagram
    participant User
    participant Launcher as Launcher (AppWidgetHost)
    participant AWS as AppWidgetService
    participant Provider as Widget Provider App

    User->>Launcher: Long-press, pick widget
    Launcher->>AWS: allocateAppWidgetId()
    AWS-->>Launcher: appWidgetId = 42
    Launcher->>AWS: bindAppWidgetIdIfAllowed(42, provider)
    AWS->>Provider: ACTION_APPWIDGET_ENABLED (first instance)
    AWS->>Provider: ACTION_APPWIDGET_UPDATE [ids: 42]
    Provider->>Provider: onUpdate() -> build RemoteViews
    Provider->>AWS: updateAppWidget(42, remoteViews)
    AWS->>Launcher: Callbacks.updateAppWidget(42, views)
    Launcher->>Launcher: AppWidgetHostView.updateAppWidget(views)
    Note over Launcher: RemoteViews.apply() inflates layout

    loop Periodic Updates
        AWS->>Provider: ACTION_APPWIDGET_UPDATE
        Provider->>AWS: updateAppWidget(42, newViews)
        AWS->>Launcher: Callbacks.updateAppWidget(42, newViews)
        Launcher->>Launcher: RemoteViews.reapply()
    end

    User->>Launcher: Remove widget
    Launcher->>AWS: deleteAppWidgetId(42)
    AWS->>Provider: ACTION_APPWIDGET_DELETED [id: 42]
    AWS->>Provider: ACTION_APPWIDGET_DISABLED (last instance)
```

### 44.1.7 AppWidgetHostView——视图容器（View Container）

`AppWidgetHostView`（位于 `frameworks/base/core/java/android/appwidget/AppWidgetHostView.java`）继承自 `FrameLayout` 并实现 `AppWidgetHostListener`。它是实际放置在宿主布局层级中的 `View`。关键职责：

1. **当调用 `updateAppWidget()` 时展平或重新应用 RemoteViews**
2. **处理错误状态**——当提供者崩溃时显示错误布局
3. **通过 `AppWidgetEvent.Builder` 支持参与度指标**
4. **应用颜色资源以实现动态主题**
5. **基于 `OPTION_APPWIDGET_HOST_CATEGORY` 管理锁屏与主屏幕布局切换**

`updateAppWidget()` 方法在 `apply()`（首次）和 `reapply()`（后续兼容布局的更新）之间作出选择：

```java
public void updateAppWidget(RemoteViews remoteViews) {
    // ... null checks, error handling ...
    if (mView != null) {
        mView = remoteViews.reapply(/* ... */);
    } else {
        mView = remoteViews.apply(/* ... */);
    }
}
```

---
## 44.2 AppWidgetService

系统侧的 `AppWidgetService` 管理所有用户所有小组件的注册、绑定、更新和安全策略。其实现位于 `frameworks/base/services/appwidget/java/com/android/server/appwidget/`。

### 44.2.1 服务架构

该服务拆分为两个类：

| 类 | 角色 |
|---|---|
| `AppWidgetService.java` | 生命周期包装器，注册为 `APPWIDGET_SERVICE` |
| `AppWidgetServiceImpl.java` | 实际的 IPC 实现（约 7,500 行） |

`AppWidgetServiceImpl` 继承自 `IAppWidgetService.Stub`，并实现了 `WidgetBackupProvider` 和 `OnCrossProfileWidgetProvidersChangeListener`。

### 44.2.2 内部数据模型

该服务维护五个核心数据结构，全部由 `mLock` 保护：

```java
// frameworks/base/services/appwidget/java/.../AppWidgetServiceImpl.java
private final ArrayList<Widget> mWidgets = new ArrayList<>();
private final ArrayList<Host> mHosts = new ArrayList<>();
private final ArrayList<Provider> mProviders = new ArrayList<>();
private final ArraySet<Pair<Integer, String>> mPackagesWithBindWidgetPermission
        = new ArraySet<>();
private final SparseBooleanArray mLoadedUserIds = new SparseBooleanArray();
```

这些关系构成一个多对多图：

```mermaid
erDiagram
    PROVIDER ||--o{ WIDGET : "provides"
    HOST ||--o{ WIDGET : "displays"
    WIDGET {
        int appWidgetId
        RemoteViews views
        Bundle options
    }
    PROVIDER {
        ProviderId id
        AppWidgetProviderInfo info
        ArrayList widgets
        PendingIntent broadcast
    }
    HOST {
        int hostId
        String packageName
        IAppWidgetHost callbacks
    }
```

### 44.2.3 小组件分配与绑定

当宿主要求新小组件时：

1. **`allocateAppWidgetId()`** 分配一个单调递增的整数（按用户从 `mNextAppWidgetIds` 获取）。创建一个 `Widget` 对象并将其与调用方的 `Host` 关联。

2. **`bindAppWidgetIdIfAllowed()`** 或 **`bindAppWidgetId()`** 将小组件链接到特定的 `Provider`。这会触发：
   - 安全策略检查（调用方必须拥有 `BIND_APPWIDGET` 权限，或在 `mPackagesWithBindWidgetPermission` 的按包白名单中）
   - 通过 `DevicePolicyManagerInternal` 进行跨用户配置检查
   - 安排初始的 `ACTION_APPWIDGET_UPDATE` 广播

### 44.2.4 更新流水线

当提供者调用 `AppWidgetManager.updateAppWidget()` 时：

```mermaid
flowchart TD
    A[Provider calls updateAppWidget] --> B[AppWidgetManager.updateAppWidget]
    B --> C[IAppWidgetService.updateAppWidgetIds]
    C --> D[AppWidgetServiceImpl.updateAppWidgetIds]
    D --> E{For each widget ID}
    E --> F[Store RemoteViews in Widget.views]
    F --> G[Increment UPDATE_COUNTER]
    G --> H{Host currently listening?}
    H -->|Yes| I[host.callbacks.updateAppWidget]
    H -->|No| J[Queue as PendingHostUpdate]
    I --> K[Handler dispatches to AppWidgetHostView]
    J --> L[Delivered on next startListening]
```

`PendingHostUpdate` 机制处理宿主调用 `stopListening()`（例如 Activity 进入后台）的情况。当再次调用 `startListening()` 时，所有排队的更新将按顺序传递：

```java
public void startListening() {
    List<PendingHostUpdate> updates;
    updates = sService.startListening(mCallbacks, mContextOpPackageName,
            mHostId, idsToUpdate).getList();
    for (PendingHostUpdate update : updates) {
        switch (update.type) {
            case TYPE_VIEWS_UPDATE: updateAppWidgetView(/*...*/); break;
            case TYPE_PROVIDER_CHANGED: onProviderChanged(/*...*/); break;
            case TYPE_VIEW_DATA_CHANGED: viewDataChanged(/*...*/); break;
            case TYPE_APP_WIDGET_REMOVED: dispatchOnAppWidgetRemoved(/*...*/); break;
        }
    }
}
```

### 44.2.5 通过 AlarmManager 进行定期更新

该服务使用 `AlarmManager` 安排定期更新，最小周期为 30 分钟（由 `MIN_UPDATE_PERIOD` 强制）：

```java
// AppWidgetServiceImpl.java
private static final int MIN_UPDATE_PERIOD = DEBUG ? 0 : 30 * 60 * 1000;
```

### 44.2.6 位图内存限制

该服务基于显示尺寸计算最大位图内存预算：

```java
private void computeMaximumWidgetBitmapMemory() {
    Display display = mContext.getDisplayNoVerify();
    Point size = new Point();
    display.getRealSize(size);
    // 1.5 * 4 bytes/pixel * w * h ==> 6 * w * h
    mMaxWidgetBitmapMemory = 6 * size.x * size.y;
}
```

此限制在 `RemoteViews` 序列化期间强制执行。在 1080x2400 的显示屏上，预算约为 15.5 MB。

### 44.2.7 状态持久化

小组件状态持久化到 XML 文件，位置为 `/data/system/appwidgets.xml`（按用户的变体位于 `/data/system_ce/<user>/`）：

```java
private static final String STATE_FILENAME = "appwidgets.xml";
private static final int CURRENT_VERSION = 1;
```

`handleSaveMessage()` 方法在 `mLock` 下将状态转换为字节，然后在锁外写入磁盘，以最大限度地减少争用。

### 44.2.8 生成的预览

小组件提供者可以通过 `AppWidgetManager.setWidgetPreview()` 设置生成的预览（选择器中小组件内容的快照）。这些预览存储在 `/data/system_ce/<user>/appwidget/previews/` 中，并进行速率限制：

```java
private static final long DEFAULT_GENERATED_PREVIEW_RESET_INTERVAL_MS =
        Duration.ofHours(1).toMillis();
private static final int DEFAULT_GENERATED_PREVIEW_MAX_CALLS_PER_INTERVAL = 2;
private static final int DEFAULT_GENERATED_PREVIEW_MAX_PROVIDERS = 50;
```

### 44.2.9 参与度指标报告

`reportWidgetEvents()` 方法接受来自宿主的 `AppWidgetEvent[]`，并将其作为 `USER_INTERACTION` 事件转发给 `UsageStatsManager`。`ReportWidgetEventsJob` 定期触发收集：

```java
private static final long DEFAULT_WIDGET_EVENTS_REPORT_INTERVAL_MS =
        Duration.ofHours(1).toMillis();
```

### 44.2.10 安全策略与限制

硬限制可防止滥用：

| 限制 | 值 |
|---|---|
| 每个包的最大宿主数 | 20 |
| 每个宿主的最大小组件数 | 200 |
| 最小更新周期 | 30 分钟 |
| 每小时生成的预览 API 调用次数 | 2 |
| 具有预览的最大提供者数 | 50 |

---
## 44.3 RemoteViews

`RemoteViews` 是 Android 中跨进程 UI 的核心机制。定义在 `frameworks/base/core/java/android/widget/RemoteViews.java`（11236 行），它将视图修改的描述序列化为 `Parcelable` 动作（Action），这些动作可以通过 Binder 发送，然后在接收进程中应用（inflate）。

### 44.3.1 架构概览

```mermaid
flowchart LR
    subgraph PP["Provider Process"]
        A[Build RemoteViews] --> B[Add Actions]
        B --> C[Parcel via Binder]
    end
    subgraph system_server
        C --> D[Store in Widget.views]
    end
    subgraph HP["Host Process"]
        D --> E[Unparcel RemoteViews]
        E --> F{First time?}
        F -->|Yes| G["apply() -> inflate layout + run actions"]
        F -->|No| H["reapply() -> run actions on existing views"]
        G --> I[Live View Hierarchy]
        H --> I
    end
```

### 44.3.2 支持的视图

`RemoteViews` 限制了可使用的 `View` 类。视图必须使用 `@RemoteView` 注解：

**布局（ViewGroups）：**

- `AdapterViewFlipper`
- `FrameLayout`
- `GridLayout`
- `GridView`
- `LinearLayout`
- `ListView`
- `RelativeLayout`
- `StackView`
- `ViewFlipper`

**控件（Leaf Views）：**

- `AnalogClock`、`Button`、`Chronometer`、`ImageButton`、`ImageView`
- `ProgressBar`、`TextClock`、`TextView`

**API 31+ 新增：**

- `CheckBox`、`RadioButton`、`RadioGroup`、`Switch`

在 inflation 时执行过滤：

```java
// RemoteViews.java
private static final LayoutInflater.Filter INFLATER_FILTER =
        (clazz) -> clazz.isAnnotationPresent(RemoteViews.RemoteView.class);
```

### 44.3.3 动作系统

对 `RemoteViews` 对象的每次修改都会创建一个 `Action`，并追加到内部的 `ArrayList<Action>` 中：

```java
@UnsupportedAppUsage
private ArrayList<Action> mActions;
```

每个 `Action` 子类都有一个唯一的标签用于打包（parceling）。以下是已定义的标签：

| 标签常量 | 值 | 用途 |
|---|---|---|
| `SET_ON_CLICK_RESPONSE_TAG` | 1 | 点击处理 |
| `REFLECTION_ACTION_TAG` | 2 | 通过反射的通用设置方法 |
| `SET_DRAWABLE_TINT_TAG` | 3 | Drawable 着色 |
| `VIEW_GROUP_ACTION_ADD_TAG` | 4 | 添加子 RemoteViews |
| `VIEW_CONTENT_NAVIGATION_TAG` | 5 | 内容导航 |
| `SET_EMPTY_VIEW_ACTION_TAG` | 6 | 设置适配器的空视图 |
| `VIEW_GROUP_ACTION_REMOVE_TAG` | 7 | 移除子视图 |
| `SET_PENDING_INTENT_TEMPLATE_TAG` | 8 | 集合点击模板 |
| `SET_REMOTE_VIEW_ADAPTER_INTENT_TAG` | 10 | 遗留集合适配器 |
| `TEXT_VIEW_DRAWABLE_ACTION_TAG` | 11 | 复合 drawable |
| `BITMAP_REFLECTION_ACTION_TAG` | 12 | 通过反射的 Bitmap |
| `TEXT_VIEW_SIZE_ACTION_TAG` | 13 | 文本大小 |
| `VIEW_PADDING_ACTION_TAG` | 14 | 视图内边距 |
| `SET_REMOTE_INPUTS_ACTION_TAG` | 18 | 通知的远程输入 |
| `LAYOUT_PARAM_ACTION_TAG` | 19 | 布局参数 |
| `SET_RIPPLE_DRAWABLE_COLOR_TAG` | 21 | 涟漪效果颜色 |
| `SET_INT_TAG_TAG` | 22 | 视图上的整型标签 |
| `REMOVE_FROM_PARENT_ACTION_TAG` | 23 | 从父视图中移除 |
| `RESOURCE_REFLECTION_ACTION_TAG` | 24 | 基于资源的反射 |
| `COMPLEX_UNIT_DIMENSION_REFLECTION_ACTION_TAG` | 25 | 尺寸单位 |
| `SET_COMPOUND_BUTTON_CHECKED_TAG` | 26 | CheckBox/Switch 选中状态 |
| `SET_RADIO_GROUP_CHECKED` | 27 | RadioGroup 选择 |
| `SET_VIEW_OUTLINE_RADIUS_TAG` | 28 | 视图轮廓圆角半径 |
| `SET_ON_CHECKED_CHANGE_RESPONSE_TAG` | 29 | 选中变化处理 |
| `NIGHT_MODE_REFLECTION_ACTION_TAG` | 30 | 深色模式变体 |
| `SET_REMOTE_COLLECTION_ITEMS_ADAPTER_TAG` | 31 | 集合项 |
| `ATTRIBUTE_REFLECTION_ACTION_TAG` | 32 | 主题属性 |
| `SET_REMOTE_ADAPTER_TAG` | 33 | 新样式适配器 |
| `SET_ON_STYLUS_HANDWRITING_RESPONSE_TAG` | 34 | 手写笔输入 |
| `SET_DRAW_INSTRUCTION_TAG` | 35 | RemoteCompose 指令 |

`Action` 基类定义了契约：

```java
// RemoteViews.java
private abstract static class Action {
    @IdRes int mViewId;

    public abstract void apply(View root, ViewGroup rootParent,
            ActionApplyParams params) throws ActionException;

    public static final int MERGE_REPLACE = 0;
    public static final int MERGE_APPEND = 1;
    public static final int MERGE_IGNORE = 2;

    public int mergeBehavior() { return MERGE_REPLACE; }
    public abstract int getActionTag();
    public String getUniqueKey() {
        return (getActionTag() + "_" + mViewId);
    }

    // Async variant for background preparation
    public Action initActionAsync(ViewTree root, ViewGroup rootParent,
            ActionApplyParams params) {
        return this;
    }
}
```

### 44.3.4 反射动作

最通用的 `Action` 类型是 `ReflectionAction`，它调用视图上的任意 setter 方法。当调用 `RemoteViews.setTextViewText()` 时，会创建一个调用 `setText()` 的 `ReflectionAction`：

```java
public void setTextViewText(@IdRes int viewId, CharSequence text) {
    setCharSequence(viewId, "setText", text);
}
```

反射查找结果缓存在 `sMethods`（一个 `ArrayMap<MethodKey, MethodArgs>`）中，使用 `MethodHandle` 进行高效调用。

### 44.3.5 布局模式

`RemoteViews` 支持三种响应式布局模式：

| 模式 | 常量 | 描述 |
|---|---|---|
| 普通 | `MODE_NORMAL` | 单一布局 |
| 横屏/竖屏 | `MODE_HAS_LANDSCAPE_AND_PORTRAIT` | 两种布局按方向 |
| 尺寸 | `MODE_HAS_SIZED_REMOTEVIEWS` | 多种布局按尺寸（最多 16 种） |

尺寸模式（API 31+）允许提供方在不同断点处提供多个 `RemoteViews`：

```java
public RemoteViews(Map<SizeF, RemoteViews> remoteViews) {
    // Creates a sized RemoteViews with up to MAX_INIT_VIEW_COUNT (16) variants
}
```

### 44.3.6 Bitmap 缓存

Bitmap 通过 `BitmapCache` 进行去重：

```java
@UnsupportedAppUsage
private BitmapCache mBitmapCache = new BitmapCache();
```

只有视图层级中的根 `RemoteViews` 才存储缓存。嵌套的 `RemoteViews`（来自 `addView` 或横屏/竖屏模式）通过索引引用父级缓存。`reduceImageSizes()` 方法强制限制最大尺寸：

```java
public void reduceImageSizes(int maxWidth, int maxHeight) {
    ArrayList<Bitmap> cache = mBitmapCache.mBitmaps;
    for (int i = 0; i < cache.size(); i++) {
        Bitmap bitmap = cache.get(i);
        cache.set(i, Icon.scaleDownIfNecessary(bitmap, maxWidth, maxHeight));
    }
}
```

### 44.3.7 应用（Apply）与重新应用（Reapply）

两个核心操作：

**`apply()`** —— 完全 inflate：

1. 使用 `LayoutInflater` 和 `INFLATER_FILTER` inflate XML 布局资源
2. 遍历动作列表，将每个动作应用到 inflate 后的视图树
3. 返回 inflate 后的根 `View`

**`reapply()`** —— 增量更新：

1. 重用现有视图层级
2. 仅应用新动作，使用合并语义
3. 使用 `MERGE_REPLACE` 的动作会覆盖相同视图/类型的先前动作
4. 使用 `MERGE_APPEND` 的动作会累积（例如添加子视图）

`mergeRemoteViews()` 中的合并逻辑：

```java
public void mergeRemoteViews(RemoteViews newRv) {
    HashMap<String, Action> map = new HashMap<>();
    for (Action a : mActions) {
        map.put(a.getUniqueKey(), a);
    }
    for (Action a : copy.mActions) {
        String key = a.getUniqueKey();
        int mergeBehavior = a.mergeBehavior();
        if (map.containsKey(key) && mergeBehavior == Action.MERGE_REPLACE) {
            mActions.remove(map.get(key));
        }
        if (mergeBehavior == MERGE_REPLACE || mergeBehavior == MERGE_APPEND) {
            mActions.add(a);
        }
    }
    reconstructCaches();
}
```

### 44.3.8 异步应用

为获得更流畅的 UI，`RemoteViews` 支持异步 inflation：

```java
public CancellationSignal applyAsync(Context context, ViewGroup parent,
        Executor executor, OnViewAppliedListener listener) {
    // Inflate and apply on executor thread, callback on UI thread
}
```

动作可以重写 `initActionAsync()` 以在 UI 线程外执行耗时工作（如解析 RemoteCompose 文档），然后返回一个轻量级的 `RuntimeAction` 在 UI 线程上运行。

### 44.3.9 序列化管道

```mermaid
flowchart TD
    subgraph "Provider Process"
        A["new RemoteViews(pkg, layoutId)"] --> B["setTextViewText(id, text)"]
        B --> C["setOnClickPendingIntent(id, pi)"]
        C --> D["setImageViewResource(id, resId)"]
        D --> E["Parcel.writeParcelable(rv)"]
    end

    E -->|"Binder Transaction"| F

    subgraph "system_server"
        F["IAppWidgetService.updateAppWidget"] --> G["Store in Widget.views"]
    end

    G -->|"Binder Callback"| H

    subgraph "Host Process (Launcher)"
        H["Callbacks.updateAppWidget(id, views)"] --> I["Unparcel RemoteViews"]
        I --> J["LayoutInflater.inflate(layoutId)"]
        J --> K["forEach action: action.apply(root)"]
        K --> L["View hierarchy updated"]
    end
```

打包（parceling）过程写入：

1. 模式字节（普通、横屏/竖屏或尺寸）
2. `BitmapCache`（仅根视图）
3. `RemoteCollectionCache`（仅根视图）
4. `ApplicationInfo`
5. 布局 ID、视图 ID、浅色背景布局 ID
6. 动作数量，然后每个动作（标签 + 数据）
7. 应用标志（apply flags）、提供方实例 ID、hasDrawInstructions 标志

### 44.3.10 RemoteViewsAdapter 与 RemoteViewsService

对于集合类控件（ListView、GridView、StackView），需要不同的机制，因为适配器数据可能很大且动态。

**`RemoteViewsService`**（321 行）是一个抽象的 `Service`，托管 `RemoteViewsFactory` 实例：

```java
// frameworks/base/core/java/android/widget/RemoteViewsService.java
public interface RemoteViewsFactory {
    void onCreate();
    void onDataSetChanged();  // Heavy work allowed synchronously
    void onDestroy();
    int getCount();
    RemoteViews getViewAt(int position);
    RemoteViews getLoadingView();
    int getViewTypeCount();
    long getItemId(int position);
    boolean hasStableIds();
}
```

**`RemoteViewsAdapter`**（1305 行）是宿主端适配器，通过 `IRemoteViewsFactory`（AIDL）连接到 `RemoteViewsService`。它管理：

- 服务连接生命周期
- 视图缓存与回收
- 异步获取视图
- 通过 `notifyDataSetChanged()` 发送数据变更通知

较新的 `RemoteCollectionItems` API（API 31+）允许内联集合数据，无需服务，从而减少 IPC 开销：

```java
new RemoteViews.RemoteCollectionItems.Builder()
    .addItem(id, remoteViewsForItem)
    .setHasStableIds(true)
    .build();
```

### 44.3.11 DrawInstructions —— 连接 RemoteCompose

`SET_DRAW_INSTRUCTION_TAG`（35）动作将 `RemoteViews` 连接到新的 `RemoteCompose` 系统：

```java
// RemoteViews.java
@FlaggedApi(FLAG_DRAW_DATA_PARCEL)
public RemoteViews(@NonNull final DrawInstructions drawInstructions) {
    Objects.requireNonNull(drawInstructions);
    mHasDrawInstructions = true;
    addAction(new SetDrawInstructionAction(drawInstructions));
}
```

`SetDrawInstructionAction` 将绘制指令应用到 `RemoteComposePlayer`：

```java
private class SetDrawInstructionAction extends Action {
    private final DrawInstructions mInstructions;

    @Override
    public void apply(View root, ViewGroup rootParent, ActionApplyParams params) {
        applyAction(root, (player, doc) -> {
            player.setDocument(doc);
            applyActionListener(player, params);
            return ACTION_NOOP;
        });
    }

    @Override
    public final Action initActionAsync(ViewTree root, ViewGroup rootParent,
            ActionApplyParams params) {
        return applyAction(root.mRoot, (player, doc) -> {
            PreparedDocument preparedDoc = player.prepareDocument(doc);
            return preparedDoc == null ? ACTION_NOOP
                : new RunnableAction(() -> {
                    player.setPreparedDocument(preparedDoc);
                    applyActionListener(player, params);
                });
        });
    }
}
```

`initActionAsync` 变体支持后台文档解析，使 UI 线程保持响应。

---
## 44.4 通知中的 RemoteViews（远程视图）

通知是 `RemoteViews` 的另一个主要消费者。尽管大多数通知使用平台的标准模板，但自定义通知直接使用 `RemoteViews`。

### 44.4.1 通知模板系统

`Notification.Builder` 在内部为标准模板创建 `RemoteViews`：

```java
Notification.Builder builder = new Notification.Builder(context, channelId)
    .setContentTitle("Title")
    .setContentText("Content");
```

在内部，`Notification.Builder.createContentView()` 从系统布局资源构造一个 `RemoteViews`，并用标题、文本、图标等操作填充它。

自定义通知则提供自己的 RemoteViews：

```java
RemoteViews customView = new RemoteViews(getPackageName(),
        R.layout.notification_custom);
customView.setTextViewText(R.id.title, "Custom Title");
builder.setCustomContentView(customView);
```

### 44.4.2 SystemUI 的 NotifRemoteViewsFactory

SystemUI 使用 `NotifRemoteViewsFactory`（位于 `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/row/NotifRemoteViewsFactory.kt`）来拦截通知 RemoteViews 中的视图填充：

```kotlin
// NotifRemoteViewsFactory.kt
interface NotifRemoteViewsFactory {
    fun instantiate(
        row: ExpandableNotificationRow,
        @InflationFlag layoutType: Int,
        parent: View?,
        name: String,
        context: Context,
        attrs: AttributeSet
    ): View?
}
```

这种工厂模式允许 SystemUI 在通知中为标准视图替换自定义实现。例如，当通知使用 `DrawInstructions` 时，可以注入 `RemoteComposePlayer` 视图。

### 44.4.3 NotifRemoteViewCache

`NotifRemoteViewCacheImpl` 缓存已填充的通知视图，以避免在重新绑定通知时重复填充：

```java
// NotifRemoteViewCacheImpl.java
public interface NotifRemoteViewCache {
    boolean hasCachedView(NotificationEntry entry, @InflationFlag int flag);
    View getCachedView(NotificationEntry entry, @InflationFlag int flag);
    void putCachedView(NotificationEntry entry, @InflationFlag int flag, View v);
    void removeCachedView(NotificationEntry entry, @InflationFlag int flag);
}
```

### 44.4.4 安全考量

通知 RemoteViews 在 SystemUI 的进程中运行，具有提升的权限。以下安全措施即被应用：

1. **视图过滤**：`INFLATER_FILTER` 确保只有带有 `@RemoteView` 注解的类才能被实例化
2. **嵌套限制**：`MAX_NESTED_VIEWS = 10` 防止堆栈溢出
3. **位图限制**：在显示前调用 `reduceImageSizes()`
4. **URI 授权**：`visitUris()` 收集所有引用的 URI，以便颁发适当的权限授权
5. **PendingIntent 验证**：带有 PendingIntent 的操作会根据调用包进行验证

---
## 44.5 RemoteCompose 架构

RemoteCompose 是 AOSP 中的一种新型渲染系统，为跨进程渲染提供了 XML 布局的程序化替代方案。它位于 `frameworks/base/core/java/com/android/internal/widget/remotecompose/`，包含 299 个 Java 文件，总代码约 77,000 行。

### 44.5.1 设计目标

RemoteCompose 解决了基于 XML 的 `RemoteViews` 的根本局限性：

1. **静态布局（Static layout）**：XML 布局无法表达动画、数据驱动值或条件渲染，而无需完全重新序列化
2. **有限的视图集合（Limited view set）**：只有标注了 `@RemoteView` 的视图可用
3. **性能（Performance）**：每次更新都需要通过 Binder 进行完整的 Parcel 序列化
4. **表现力（Expressiveness）**：复杂的视觉设计需要大量操作

RemoteCompose 用二进制字节码格式（`WireBuffer`）替代了这一切，该格式将绘制操作、布局指令、变量、表达式和动画编码为一个紧凑的文档，可由播放器（player）渲染。

### 44.5.2 架构划分：core/ 和 player/

```mermaid
flowchart TB
    subgraph "core/ (Platform-independent)"
        A[CoreDocument] --> B[Operations]
        A --> C[WireBuffer]
        A --> D[RemoteComposeState]
        A --> E[TimeVariables]
        B --> F["operations/ (100+ classes)"]
        B --> G["operations/layout/"]
        B --> H["operations/layout/modifiers/"]
    end

    subgraph "player/ (Android-specific)"
        I[RemoteComposePlayer] --> J[RemoteComposeDocument]
        I --> K[RemoteComposeView]
        K --> L[AndroidPaintContext]
        K --> M[AndroidRemoteContext]
        I --> N["accessibility/"]
        I --> O["platform/"]
    end

    A -.->|"document instance"| J
    L -.->|"implements"| P[PaintContext]
```

`core/` 包设计为平台无关——理论上可以在非 Android JVM 上运行。`player/` 包则绑定到 Android API（`Canvas`、`Paint`、`View` 系统、无障碍功能）。

### 44.5.3 CoreDocument

`CoreDocument`（位于 `core/CoreDocument.java`）是核心数据结构。它包含：

```java
// frameworks/base/.../remotecompose/core/CoreDocument.java
public class CoreDocument implements Serializable {
    public static final int MAJOR_VERSION = 1;
    public static final int MINOR_VERSION = 3;
    public static final int PATCH_VERSION = 0;
    public static final int DOCUMENT_API_LEVEL = 9;

    ArrayList<Operation> mOperations = new ArrayList<>();
    RootLayoutComponent mRootLayoutComponent = null;
    RemoteComposeState mRemoteComposeState = new RemoteComposeState();
    TimeVariables mTimeVariables = new TimeVariables();
    Version mVersion;
    String mContentDescription;
    long mRequiredCapabilities = 0L;
    int mWidth = 0;
    int mHeight = 0;
    int mContentScroll, mContentSizing, mContentMode;
    int mContentAlignment = RootContentBehavior.ALIGNMENT_CENTER;
    RemoteComposeBuffer mBuffer = new RemoteComposeBuffer();
    // ... expression maps, clock, touch operations ...
}
```

文档生命周期：

1. **构造（Construction）**：在提供方侧创建，操作被追加
2. **序列化（Serialization）**：写入 `RemoteComposeBuffer`（字节流）
3. **传输（Transport）**：作为 `DrawInstructions` 嵌入到 `RemoteViews` 中
4. **反序列化（Deserialization）**：`initFromBuffer()` 重建操作
5. **初始化（Initialization）**：`initializeContext()` 加载资源、缓存位图
6. **绘制（Painting）**：`paint()` 通过 `PaintContext` 执行操作

### 44.5.4 WireBuffer

`WireBuffer`（位于 `core/WireBuffer.java`）是二进制编码层：

```java
// frameworks/base/.../remotecompose/core/WireBuffer.java
public class WireBuffer {
    int mMaxSize;
    byte[] mBuffer;
    int mIndex = 0;
    int mSize = 0;
    boolean[] mValidOperations = new boolean[256];

    // Default ctor allocates Limits.BUFFER_SIZE (1 MB) into mBuffer.
    public WireBuffer() {
        this(Limits.BUFFER_SIZE);
    }

    public void start(int type) {
        if (!mValidOperations[type]) {
            throw new RuntimeException(
                    "Operation " + type + " is not supported for this version");
        }
        mStartingIndex = mIndex;
        writeByte(type);
    }
}
```

缓冲区支持：

- 基本类型：`writeByte`、`writeInt`、`writeFloat`、`writeLong`
- 通过长度前缀编码的字符串
- 超出容量时自动调整大小
- 通过 `mValidOperations` 数组进行版本控制的操作

### 44.5.5 PaintContext

`PaintContext`（位于 `core/PaintContext.java`）是抽象渲染接口：

```java
// frameworks/base/.../remotecompose/core/PaintContext.java
public abstract class PaintContext {
    public static final int TEXT_MEASURE_MONOSPACE_WIDTH = 0x01;
    public static final int TEXT_MEASURE_FONT_HEIGHT = 0x02;
    public static final int TEXT_MEASURE_SPACES = 0x04;
    public static final int TEXT_COMPLEX = 0x08;

    protected RemoteContext mContext;

    public abstract void drawBitmap(int imageId,
            int srcLeft, int srcTop, int srcRight, int srcBottom,
            int dstLeft, int dstTop, int dstRight, int dstBottom, int cdId);
    public abstract void scale(float scaleX, float scaleY);
    public abstract void translate(float translateX, float translateY);
    public abstract void drawArc(float left, float top, float right,
            float bottom, float startAngle, float sweepAngle);
    public abstract void drawSector(/*...*/);
    public abstract void drawCircle(float x, float y, float radius);
    public abstract void drawLine(float x1, float y1, float x2, float y2);
    public abstract void drawRect(float l, float t, float r, float b);
    public abstract void drawRoundRect(/*...*/);
    public abstract void drawOval(/*...*/);
    public abstract void drawText(/*...*/);
    public abstract void drawTextOnPath(/*...*/);
    public abstract void drawPath(/*...*/);
    // ... matrix operations, clipping, paint state ...
}
```

此抽象层使核心层能够表达渲染，而无需直接依赖 Android 的 `Canvas` API。

### 44.5.6 RemoteComposeState

`RemoteComposeState`（位于 `core/RemoteComposeState.java`）管理文档的运行时状态：

```java
// frameworks/base/.../remotecompose/core/RemoteComposeState.java
public class RemoteComposeState implements CollectionsAccess {
    public static final int START_ID = 42;
    public static final int BITMAP_TEXTURE_ID_OFFSET = 2000;

    private final IntMap<Object> mIntDataMap = new IntMap<>();
    private final HashMap<Object, Integer> mDataIntMap = new HashMap<>();
    private final IntFloatMap mFloatMap = new IntFloatMap();
    private final IntIntMap mIntegerMap = new IntIntMap();
    private final IntIntMap mColorMap = new IntIntMap();
    private final IntMap<DataMap> mDataMapMap = new IntMap<>();
    private final IntMap<Object> mPathMap = new IntMap<>();
}
```

此状态包含：

- **命名数据（Named data）**：位图、文本字符串、路径、着色器——全部通过整数 ID 索引
- **变量（Variables）**：浮点数、整数、颜色——带有用于宿主侧值的覆盖标志
- **集合（Collections）**：用于数据驱动内容的列表和映射
- **路径数据（Path data）**：预计算的路径坐标和环绕规则

---
## 44.6 RemoteCompose 操作（Operations）

`core/` 下的 `operations/` 目录包含 100 多个操作类。每个操作在 `Operations.java` 中都有一个唯一的操作码。

### 44.6.1 操作注册表（Operation Registry）

`Operations.java` 定义了所有操作码并注册了它们的伴生工厂对象。操作码涵盖以下几个类别：

**协议操作（Protocol operations）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `HEADER` | 0 | `Header` |
| `THEME` | 63 | `Theme` |
| `CLICK_AREA` | 64 | `ClickArea` |
| `ROOT_CONTENT_BEHAVIOR` | 65 | `RootContentBehavior` |
| `ROOT_CONTENT_DESCRIPTION` | 103 | `RootContentDescription` |
| `ACCESSIBILITY_SEMANTICS` | 250 | `CoreSemantics` |

**绘制操作（Draw operations）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `DRAW_RECT` | 42 | `DrawRect` |
| `DRAW_TEXT_RUN` | 43 | `DrawText` |
| `DRAW_BITMAP` | 44 | `DrawBitmap` |
| `DRAW_CIRCLE` | 46 | `DrawCircle` |
| `DRAW_LINE` | 47 | `DrawLine` |
| `DRAW_ROUND_RECT` | 51 | `DrawRoundRect` |
| `DRAW_SECTOR` | 52 | `DrawSector` |
| `DRAW_TEXT_ON_PATH` | 53 | `DrawTextOnPath` |
| `DRAW_OVAL` | 56 | `DrawOval` |
| `DRAW_ARC` | 152 | `DrawArc` |
| `DRAW_PATH` | 124 | `DrawPath` |
| `DRAW_TWEEN_PATH` | 125 | `DrawTweenPath` |
| `DRAW_TEXT_ANCHOR` | 133 | `DrawTextAnchored` |
| `DRAW_BITMAP_SCALED` | 149 | `DrawBitmapScaled` |
| `DRAW_BITMAP_INT` | 66 | `DrawBitmapInt` |
| `DRAW_CONTENT` | 139 | `DrawContent` |
| `DRAW_TO_BITMAP` | 190 | `DrawToBitmap` |
| `DRAW_BITMAP_TEXT_ANCHORED` | 184 | `DrawBitmapTextAnchored` |

**数据操作（Data operations）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `DATA_TEXT` | 102 | `TextData` |
| `DATA_BITMAP` | 101 | `BitmapData` |
| `DATA_SHADER` | 45 | `ShaderData` |
| `DATA_PATH` | 123 | `PathData` |
| `DATA_FLOAT` | 80 | `FloatConstant` |
| `DATA_INT` | 140 | `IntegerConstant` |
| `DATA_LONG` | 148 | `LongConstant` |
| `DATA_BOOLEAN` | 143 | `BooleanConstant` |
| `DATA_FONT` | 189 | `FontData` |
| `DATA_BITMAP_FONT` | 167 | `BitmapFontData` |

**矩阵操作（Matrix operations）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `MATRIX_SCALE` | 126 | `MatrixScale` |
| `MATRIX_TRANSLATE` | 127 | `MatrixTranslate` |
| `MATRIX_SKEW` | 128 | `MatrixSkew` |
| `MATRIX_ROTATE` | 129 | `MatrixRotate` |
| `MATRIX_SAVE` | 130 | `MatrixSave` |
| `MATRIX_RESTORE` | 131 | `MatrixRestore` |
| `MATRIX_SET` | 132 | `MatrixConstant` |
| `MATRIX_FROM_PATH` | 181 | `MatrixFromPath` |
| `MATRIX_EXPRESSION` | 187 | `MatrixExpression` |
| `MATRIX_VECTOR_MATH` | 188 | `MatrixVectorMath` |

**裁剪操作（Clipping operations）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `CLIP_PATH` | 38 | `ClipPath` |
| `CLIP_RECT` | 39 | `ClipRect` |

**画笔操作（Paint operations）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `PAINT_VALUES` | 40 | `PaintData` |

### 44.6.2 绘制操作详解：DrawText

`DrawText` 展示了整个系统中使用的变量绑定模式：

```java
// frameworks/base/.../remotecompose/core/operations/DrawText.java
public class DrawText extends PaintOperation implements VariableSupport {
    int mTextID;
    float mX, mY;       // Source coordinates (may be NaN for variables)
    float mOutX, mOutY; // Resolved coordinates
    boolean mRtl;

    @Override
    public void updateVariables(RemoteContext context) {
        mOutX = Float.isNaN(mX) ? context.getFloat(Utils.idFromNan(mX)) : mX;
        mOutY = Float.isNaN(mY) ? context.getFloat(Utils.idFromNan(mY)) : mY;
    }

    @Override
    public void registerListening(RemoteContext context) {
        if (Float.isNaN(mX)) context.listensTo(Utils.idFromNan(mX), this);
        if (Float.isNaN(mY)) context.listensTo(Utils.idFromNan(mY), this);
    }
}
```

NaN 编码技巧非常巧妙：坐标值为 `Float.NaN` 并带有特定比特模式时，可以编码变量 ID。`Utils.idFromNan()` 方法从 NaN 有效载荷中提取 ID。这使得同一序列化格式既能保存字面量值，又能保存变量引用。

### 44.6.3 位图操作（Bitmap Operations）

`BitmapData`（操作码 101）将位图加载到文档状态中：

```java
public class BitmapData extends Operation {
    int mImageId;
    int mWidth, mHeight;
    byte[] mBitmapData; // Compressed bitmap bytes
}
```

存在多种绘制变体：

- `DrawBitmap`：源/目标矩形映射
- `DrawBitmapInt`：用于像素完美渲染的整数坐标
- `DrawBitmapScaled`：带自动适配的缩放渲染
- `DrawBitmapTextAnchored`：从位图字体字形渲染的文本

### 44.6.4 路径操作（Path Operations）

路径在 RemoteCompose 中是第一类对象：

| 操作（Operation） | 描述（Description） |
|---|---|
| `PathData` | 原始路径坐标数据 |
| `PathCreate` | 从基元构造路径 |
| `PathAppend` | 向现有路径追加线段 |
| `PathCombine` | 路径的布尔运算 |
| `PathTween` | 在两个路径之间插值 |
| `PathExpression` | 基于表达式的动态路径 |
| `DrawPath` | 渲染存储的路径 |
| `DrawTweenPath` | 渲染动画路径过渡 |

### 44.6.5 表达式与动画操作（Expression and Animation Operations）

RemoteCompose 通过表达式操作支持数据驱动渲染：

| 操作码（Opcode） | 值（Value） | 描述（Description） |
|---|---|---|
| `ANIMATED_FLOAT` | 81 | 动画浮点值 |
| `COLOR_EXPRESSIONS` | 134 | 由表达式计算的颜色 |
| `FLOAT_LIST` | 147 | 浮点值列表 |
| `INTEGER_EXPRESSION` | 144 | 由表达式计算的整数 |
| `TEXT_FROM_FLOAT` | 135 | 根据浮点值生成的文本 |
| `TEXT_MERGE` | 136 | 拼接文本值 |
| `TEXT_LOOKUP` | 151 | 按键查找文本 |
| `TEXT_LOOKUP_INT` | 153 | 按整数键查找文本 |
| `DATA_MAP_LOOKUP` | 154 | 在数据映射中查找值 |
| `TOUCH_EXPRESSION` | 157 | 由触摸输入驱动的表达式 |

### 44.6.6 触觉反馈（Haptic Feedback）

`HapticFeedback` 操作（操作码 177）从文档触发设备触觉：

```java
// frameworks/base/.../remotecompose/core/operations/HapticFeedback.java
public class HapticFeedback extends Operation {
    private int mHapticFeedbackType;

    @Override
    public void write(WireBuffer buffer) {
        apply(buffer, mHapticFeedbackType);
    }
}
```

播放器端的 `HapticSupport` 类将反馈类型常量转换为 Android 的 `HapticFeedbackConstants`。

### 44.6.7 粒子系统（Particle System）

RemoteCompose 包含用于动画效果的粒子系统：

| 操作码（Opcode） | 值（Value） | 描述（Description） |
|---|---|---|
| `PARTICLE_DEFINE` | 161 | 定义粒子发射器参数 |
| `PARTICLE_PROCESS` | 162 | 处理粒子模拟步骤 |
| `PARTICLE_LOOP` | 163 | 循环粒子渲染 |
| `IMPULSE_START` | 164 | 触发脉冲动画 |
| `IMPULSE_PROCESS` | 165 | 处理脉冲状态 |

### 44.6.8 条件与流程控制（Conditional and Control Flow）

| 操作码（Opcode） | 值（Value） | 描述（Description） |
|---|---|---|
| `CONDITIONAL_OPERATIONS` | 178 | 根据条件执行操作 |
| `FUNCTION_DEFINE` | 168 | 定义可复用函数 |
| `FUNCTION_CALL` | 166 | 调用已定义函数 |
| `DEBUG_MESSAGE` | 179 | 发出调试输出 |
| `WAKE_IN` | 191 | 在延迟后安排重绘 |

---
## 44.7 RemoteCompose 布局与状态（Layout and State）

### 44.7.1 布局系统（Layout System）

RemoteCompose 包含一个完整的布局系统，其操作码（opcode）范围在 200 以上：

**布局容器（Layout containers）：**

| 操作码（Opcode） | 值（Value） | 类（Class） | 描述（Description） |
|---|---|---|---|
| `LAYOUT_ROOT` | 200 | `RootLayoutComponent` | 文档根节点（Document root） |
| `LAYOUT_CONTENT` | 201 | `LayoutComponentContent` | 内容占位符（Content placeholder） |
| `LAYOUT_BOX` | 202 | `BoxLayout` | 层叠布局（Overlay layout，类似 FrameLayout） |
| `LAYOUT_FIT_BOX` | 176 | `FitBoxLayout` | 自适应缩放布局（Scale-to-fit layout） |
| `LAYOUT_ROW` | 203 | `RowLayout` | 水平布局（Horizontal layout） |
| `LAYOUT_COLUMN` | 204 | `ColumnLayout` | 垂直布局（Vertical layout） |
| `LAYOUT_CANVAS` | 205 | `CanvasLayout` | 自由画布（Free-form canvas） |
| `LAYOUT_CANVAS_CONTENT` | 207 | `CanvasContent` | 画布子元素（Canvas child） |
| `LAYOUT_TEXT` | 208 | `TextLayout` | 文本组件（Text component） |
| `LAYOUT_STATE` | 217 | `StateLayout` | 状态驱动布局（State-driven layout） |
| `LAYOUT_IMAGE` | 234 | `ImageLayout` | 图像组件（Image component） |
| `LAYOUT_COLLAPSIBLE_ROW` | 230 | `CollapsibleRowLayout` | 可折叠水平布局（Collapsible horizontal） |
| `LAYOUT_COLLAPSIBLE_COLUMN` | 233 | `CollapsibleColumnLayout` | 可折叠垂直布局（Collapsible vertical） |

**结构操作（Structural operations）：**

| 操作码（Opcode） | 值（Value） | 描述（Description） |
|---|---|---|
| `COMPONENT_START` | 2 | 开始组件定义（Begin component definition） |
| `CONTAINER_END` | 214 | 结束容器作用域（End container scope） |
| `LOOP_START` | 215 | 开始循环迭代（Begin loop iteration） |

布局管理器（在 `operations/layout/managers/` 中）实现了一个测量-布局-绘制（measure-layout-draw）循环，类似于 Android 的 `View` 系统，但完全在 RemoteCompose 内部运行。

### 44.7.2 布局管理器（Layout Managers）

每种布局类型都有一个对应的管理器类：

```
core/operations/layout/managers/
    BoxLayout.java
    CanvasLayout.java
    ColumnLayout.java
    CollapsibleColumnLayout.java
    CollapsibleRowLayout.java
    FitBoxLayout.java
    ImageLayout.java
    LayoutManager.java
    RowLayout.java
    StateLayout.java
    TextLayout.java
```

`LayoutManager` 是基类。每个管理器实现以下功能：

- **测量（Measurement）**：计算固有尺寸和约束尺寸
- **布局（Layout）**：在分配的空间内定位子元素
- **绘制（Drawing）**：委托给绘制操作

### 44.7.3 修饰符系统（Modifier System）

修饰符（Modifiers）在不改变布局类型的前提下调整组件行为。它们以链式方式应用，类似于 Jetpack Compose 的修饰符模式：

**尺寸修饰符（Dimension modifiers）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `MODIFIER_WIDTH` | 16 | `WidthModifierOperation` |
| `MODIFIER_HEIGHT` | 67 | `HeightModifierOperation` |
| `MODIFIER_WIDTH_IN` | 231 | `WidthInModifierOperation` |
| `MODIFIER_HEIGHT_IN` | 232 | `HeightInModifierOperation` |

**视觉修饰符（Visual modifiers）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `MODIFIER_BACKGROUND` | 55 | `BackgroundModifierOperation` |
| `MODIFIER_BORDER` | 107 | `BorderModifierOperation` |
| `MODIFIER_PADDING` | 58 | `PaddingModifierOperation` |
| `MODIFIER_CLIP_RECT` | 108 | `ClipRectModifierOperation` |
| `MODIFIER_ROUNDED_CLIP_RECT` | 54 | `RoundedClipRectModifierOperation` |
| `MODIFIER_GRAPHICS_LAYER` | 224 | `GraphicsLayerModifierOperation` |
| `MODIFIER_RIPPLE` | 229 | `RippleModifierOperation` |
| `MODIFIER_MARQUEE` | 228 | `MarqueeModifierOperation` |

**布局修饰符（Layout modifiers）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `MODIFIER_OFFSET` | 221 | `OffsetModifierOperation` |
| `MODIFIER_ZINDEX` | 223 | `ZIndexModifierOperation` |
| `MODIFIER_SCROLL` | 226 | `ScrollModifierOperation` |
| `MODIFIER_VISIBILITY` | 211 | `ComponentVisibilityOperation` |
| `MODIFIER_COLLAPSIBLE_PRIORITY` | 235 | `CollapsiblePriorityModifierOperation` |

**交互修饰符（Interaction modifiers）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `MODIFIER_CLICK` | 59 | `ClickModifierOperation` |
| `MODIFIER_TOUCH_DOWN` | 219 | `TouchDownModifierOperation` |
| `MODIFIER_TOUCH_UP` | 220 | `TouchUpModifierOperation` |
| `MODIFIER_TOUCH_CANCEL` | 225 | `TouchCancelModifierOperation` |
| `MODIFIER_DRAW_CONTENT` | 174 | `DrawContentOperation` |

**动作修饰符（Action modifiers）：**

| 操作码（Opcode） | 值（Value） | 类（Class） |
|---|---|---|
| `HOST_ACTION` | 209 | `HostActionOperation` |
| `HOST_METADATA_ACTION` | 216 | `HostActionMetadataOperation` |
| `HOST_NAMED_ACTION` | 210 | `HostNamedActionOperation` |
| `RUN_ACTION` | 236 | `RunActionOperation` |
| `VALUE_INTEGER_CHANGE_ACTION` | 212 | `ValueIntegerChangeActionOperation` |
| `VALUE_STRING_CHANGE_ACTION` | 213 | `ValueStringChangeActionOperation` |
| `VALUE_FLOAT_CHANGE_ACTION` | 222 | `ValueFloatChangeActionOperation` |

`ComponentModifiers` 类将修饰符聚合为一个链：

```
core/operations/layout/modifiers/ComponentModifiers.java
```

### 44.7.4 状态与变量（State and Variables）

**VariableSupport 接口：**

```java
// frameworks/base/.../remotecompose/core/VariableSupport.java
public interface VariableSupport {
    void registerListening(RemoteContext context);
    void updateVariables(RemoteContext context);
    void markDirty();
}
```

依赖于运行时值的操作需要实现 `VariableSupport`。它们通过 `context.listensTo(id, this)` 注册对特定变量 ID 的关注。当变量发生变化时，会调用 `updateVariables()`，操作会重新计算其输出值。

**TimeVariables：**

```java
// frameworks/base/.../remotecompose/core/TimeVariables.java
public class TimeVariables {
    public void updateTime(RemoteContext context, ZoneId zoneId,
            LocalDateTime dateTime) {
        context.loadFloat(RemoteContext.ID_CONTINUOUS_SEC, sec);
        context.loadFloat(RemoteContext.ID_TIME_IN_SEC, currentSeconds);
        context.loadFloat(RemoteContext.ID_TIME_IN_MIN, currentMinute);
        context.loadFloat(RemoteContext.ID_TIME_IN_HR, hour);
        context.loadFloat(RemoteContext.ID_CALENDAR_MONTH, month);
        context.loadFloat(RemoteContext.ID_DAY_OF_MONTH, day_of_month);
        context.loadFloat(RemoteContext.ID_WEEK_DAY, day_week);
        context.loadFloat(RemoteContext.ID_DAY_OF_YEAR, day_of_year);
        context.loadFloat(RemoteContext.ID_YEAR, year);
        context.loadFloat(RemoteContext.ID_OFFSET_TO_UTC,
                offset.getTotalSeconds());
        context.loadInteger(RemoteContext.ID_EPOCH_SECOND, (int) epochSec);
        context.loadFloat(RemoteContext.ID_API_LEVEL,
                CoreDocument.getDocumentApiLevel() + CoreDocument.BUILD);
    }
}
```

这使得表盘控件和随时间变化的动画能够在没有任何 Binder 往返的情况下运行——播放器会在本地更新时间变量并重新绘制。

**命名变量（Named Variables）：**

`NamedVariable` 操作（操作码 137）将人类可读的名称与变量 ID 和类型关联。类型包括：

- `COLOR_TYPE`
- `STRING_TYPE`
- `FLOAT_TYPE`
- `INTEGER_TYPE`

这使得宿主能够通过名称发现和设置文档变量。

**RemoteComposeState 数据映射：**

状态使用高效的特化映射：

```java
private final IntFloatMap mFloatMap = new IntFloatMap();
private final IntIntMap mIntegerMap = new IntIntMap();
private final IntIntMap mColorMap = new IntIntMap();
private final IntMap<DataMap> mDataMapMap = new IntMap<>();
```

覆盖标志（`mColorOverride[]`、`mFloatOverride[]` 等）用于跟踪哪些值是由宿主设置的，哪些是由文档自身设置的。

### 44.7.5 序列化（Serialization）

**WireBuffer 编码：**

每个操作都将其自身写入 `WireBuffer`：

1. `buffer.start(opcode)` — 写入 1 字节的操作码
2. 特定于操作的数据（原始类型、字符串、字节数组）
3. 没有显式的结束标记——读取器知道每个操作的确切格式

**Serializable 接口：**

```java
// frameworks/base/.../remotecompose/core/serialize/Serializable.java
public interface Serializable {
    // serialize to a MapSerializer for JSON/debug output
}
```

**SerializeTags：**

```java
// frameworks/base/.../remotecompose/core/serialize/SerializeTags.java
// Tag constants for map-based serialization format
```

**MapSerializer：**

```java
// frameworks/base/.../remotecompose/core/serialize/MapSerializer.java
public interface MapSerializer {
    MapSerializer addType(String type);
    MapSerializer addFloatExpressionSrc(String key, float[] value);
    MapSerializer addIntExpressionSrc(String key, int[] value, int mask);
    MapSerializer addPath(String key, float[] path);
    // ... other typed add methods
}
```

`MapSerializer` 提供了一种结构化的序列化格式，用于调试、测试以及文档的潜在 JSON 导出。

### 44.7.6 文档流程（Document Flow）

```mermaid
flowchart TD
    A[RemoteComposeBuffer] -->|"Provider builds"| B[Write operations to WireBuffer]
    B --> C[Serialize to byte array]
    C --> D[Embed in DrawInstructions]
    D --> E[Transport via RemoteViews/Binder]
    E --> F[RemoteComposeDocument.new]
    F --> G[CoreDocument.initFromBuffer]
    G --> H[Parse operations from WireBuffer]
    H --> I[Build operation list]
    I --> J[initializeContext loads resources]
    J --> K[paint executes operations]
    K --> L[PaintContext renders to Canvas]
```

---
## 44.8 RemoteCompose Player

`player/` 目录提供了 Android 特定的渲染实现。

### 44.8.1 RemoteComposePlayer

`RemoteComposePlayer`（位于 `player/RemoteComposePlayer.java`）继承自 `FrameLayout`，是渲染 RemoteCompose 文档的主要 widget（控件）：

```java
// frameworks/base/.../remotecompose/player/RemoteComposePlayer.java
public class RemoteComposePlayer extends FrameLayout
        implements RemoteContextActions {

    private RemoteComposeView mInner;
    private StateUpdater mStateUpdater;
    private final ThemeSupport mThemeSupport = new ThemeSupport();
    private final SensorSupport mSensorsSupport = new SensorSupport();
    private final HapticSupport mHapticSupport = new HapticSupport();

    // Version compatibility check
    private static final int MAX_SUPPORTED_MAJOR_VERSION = MAJOR_VERSION;
    private static final int MAX_SUPPORTED_MINOR_VERSION = MINOR_VERSION;

    // Theme constants
    public static final int THEME_UNSPECIFIED = Theme.UNSPECIFIED;
    public static final int THEME_LIGHT = Theme.LIGHT;
    public static final int THEME_DARK = Theme.DARK;
}
```

关键能力：

- **文档加载**：`setDocument()` 或 `setPreparedDocument()`（用于异步加载）
- **主题支持**：亮色/暗色主题切换
- **传感器集成**：将加速度计、陀螺仪值作为变量使用
- **触觉反馈**：将文档中的触觉请求转换为设备振动
- **触摸处理**：将触摸事件传递到文档组件
- **滚动支持**：`showOnScreen()`、`scrollByOffset()`、`scrollDirection()`
- **点击处理**：`performClick()` 路由到文档的点击区域

### 44.8.2 RemoteComposeDocument

`RemoteComposeDocument`（位于 `player/RemoteComposeDocument.java`）是加载文档的公开 API（应用程序编程接口）：

```java
// frameworks/base/.../remotecompose/player/RemoteComposeDocument.java
public class RemoteComposeDocument {
    private CoreDocument mDocument;

    public RemoteComposeDocument(byte[] inputStream) {
        this(new ByteArrayInputStream(inputStream), new SystemClock());
    }

    public RemoteComposeDocument(InputStream inputStream, Clock clock) {
        mDocument = new CoreDocument(clock);
        RemoteComposeBuffer buffer = RemoteComposeBuffer.fromInputStream(inputStream);
        mDocument.initFromBuffer(buffer);
    }

    public void paint(RemoteContext context, int theme) {
        mDocument.paint(context, theme);
    }

    public int needsRepaint() {
        return mDocument.needsRepaint(); // -1 = no, 0 = ASAP, >0 = delay ms
    }

    public boolean canBeDisplayed(int majorVersion, int minorVersion,
            long capabilities) {
        return mDocument.canBeDisplayed(majorVersion, minorVersion, capabilities);
    }
}
```

### 44.8.3 PreparedDocument 与异步加载

为获得流畅的 UI，可在后台线程上准备文档：

```java
public class RemoteComposePlayer extends FrameLayout {
    public PreparedDocument prepareDocument(RemoteComposeDocument doc) {
        // Parse and initialize on background thread
        // Returns PreparedDocument that can be set on UI thread
    }

    public void setPreparedDocument(PreparedDocument doc) {
        // Apply pre-initialized document on UI thread (fast)
    }
}
```

这对应 RemoteViews 中的 `SetDrawInstructionAction.initActionAsync()` 路径。

### 44.8.4 AndroidPaintContext

`AndroidPaintContext`（位于 `player/platform/AndroidPaintContext.java`）是 Android 平台的具体 `PaintContext` 实现：

```java
// frameworks/base/.../player/platform/AndroidPaintContext.java
public class AndroidPaintContext extends PaintContext {
    Paint mPaint = new Paint();
    // Maps to android.graphics.Canvas operations:
    // - drawBitmap -> canvas.drawBitmap()
    // - drawRect -> canvas.drawRect()
    // - drawText -> canvas.drawTextRun()
    // - drawPath -> canvas.drawPath()
    // - clipRect -> canvas.clipRect()
    // - save/restore -> canvas.save()/restore()
    // Supports:
    // - LinearGradient, RadialGradient, SweepGradient, BitmapShader
    // - RuntimeShader (AGSL/SkSL)
    // - Custom fonts via FontFamily/FontVariationAxis
    // - RenderEffect, BlendMode, PorterDuff
}
```

### 44.8.5 平台支持类

`player/platform/` 目录包含 Android 集成类：

| 类名 | 角色 |
|---|---|
| `RemoteComposeView` | 绘制 CoreDocument 的自定义 View（视图） |
| `AndroidRemoteContext` | RemoteContext 的 Android 实现 |
| `AndroidPaintContext` | 基于 Canvas 的 PaintContext 实现 |
| `ThemeSupport` | 将 Android 主题属性解析为 RemoteCompose 值 |
| `SensorSupport` | 将设备传感器数据输入到文档变量中 |
| `HapticSupport` | 转换触觉反馈请求 |
| `FloatsToPath` | 将浮点数组转换为 `android.graphics.Path` |
| `ClickAreaView` | 用于点击检测的透明视图叠加层 |
| `RemotePreparedDocument` | 异步准备的文档持有者 |
| `AndroidRcPlatformServices` | 平台服务解析 |
| `AndroidComputedTextLayout` | 使用 Android API 进行文本测量 |
| `SettingsRetriever` | 系统设置获取 |

### 44.8.6 无障碍

`player/accessibility/` 目录实现了无障碍支持：

| 类名 | 角色 |
|---|---|
| `RemoteComposeTouchHelper` | `ExploreByTouchHelper` 的实现 |
| `PlatformRemoteComposeTouchHelper` | 平台特定的触摸无障碍 |
| `CoreDocumentAccessibility` | 从 CoreDocument 提取语义树 |
| `RemoteComposeDocumentAccessibility` | 公开的无障碍 API |
| `RemoteComposeAccessibilityRegistrar` | 向无障碍框架注册 |
| `SemanticNodeApplier` | 将语义应用到无障碍节点 |
| `AndroidPlatformSemanticNodeApplier` | Android 特定的节点填充 |

无障碍层遍历文档的组件树，并通过 Android 的 `AccessibilityNodeInfo` 框架暴露语义信息（内容描述、点击操作、滚动状态）。

### 44.8.7 状态管理

`player/state/` 目录包含：

| 类名 | 角色 |
|---|---|
| `StateUpdater` | 外部状态注入的接口 |
| `StateUpdaterImpl` | 默认实现 |

状态更新允许宿主将值（如天气数据、通知计数）注入到文档变量中，而无需重建文档。

### 44.8.8 渲染管线

```mermaid
sequenceDiagram
    participant Host as Host (Launcher)
    participant Player as RemoteComposePlayer
    participant View as RemoteComposeView
    participant Doc as CoreDocument
    participant PC as AndroidPaintContext

    Host->>Player: setDocument(remoteComposeDoc)
    Player->>View: setDocument(coreDoc)
    View->>Doc: initializeContext(remoteContext)
    Doc->>Doc: Load bitmaps, fonts, paths

    Note over View: onDraw() triggered

    View->>Doc: paint(remoteContext, theme)
    Doc->>Doc: updateTime(timeVariables)
    Doc->>Doc: evaluateExpressions()

    loop For each Operation
        Doc->>PC: operation.paint(paintContext)
        PC->>PC: canvas.draw*(...)
    end

    alt Has Layout Components
        Doc->>Doc: measure(width, height)
        Doc->>Doc: layout(0, 0, width, height)
        Doc->>Doc: drawComponents(paintContext)
    end

    PC-->>View: Canvas rendered
    View-->>Host: Display updated

    alt needsRepaint() >= 0
        View->>View: postInvalidateDelayed(delay)
    end
```

---
## 44.9 Launcher3 微件集成

Launcher3 应用（位于 `packages/apps/Launcher3/`）是大多数 Android 设备上主要的微件宿主。其微件集成层负责发现、固定、调整大小和生命周期管理。

### 44.9.1 关键微件类

| 类 | 路径 | 作用 |
|---|---|---|
| `LauncherWidgetHolder` | `widget/LauncherWidgetHolder.java` | 用于后台执行的 AppWidgetHost 包装器 |
| `LauncherAppWidgetHostView` | `widget/LauncherAppWidgetHostView.java` | 自定义宿主视图，支持长按、自动前进 |
| `WidgetManagerHelper` | `widget/WidgetManagerHelper.java` | AppWidgetManager 包装器 |
| `PendingAddWidgetInfo` | `widget/PendingAddWidgetInfo.java` | 正在添加（尚未绑定）的微件 |
| `PendingAppWidgetHostView` | `widget/PendingAppWidgetHostView.java` | 微件加载期间的占位符 |
| `WidgetHostViewLoader` | `widget/WidgetHostViewLoader.java` | 异步加载微件 |
| `WidgetAddFlowHandler` | `widget/WidgetAddFlowHandler.java` | 微件添加/配置流程 |
| `LauncherAppWidgetProviderInfo` | `widget/LauncherAppWidgetProviderInfo.java` | 扩展的提供者信息 |
| `DatabaseWidgetPreviewLoader` | `widget/DatabaseWidgetPreviewLoader.java` | 预览图像加载 |
| `LocalColorExtractor` | `widget/LocalColorExtractor.java` | 动态主题颜色提取 |

### 44.9.2 LauncherWidgetHolder

`LauncherWidgetHolder` 封装了 `AppWidgetHost`，以便在后台线程上执行微件操作：

```java
// packages/apps/Launcher3/src/com/android/launcher3/widget/LauncherWidgetHolder.java
public class LauncherWidgetHolder {
    public static final int APPWIDGET_HOST_ID = 1024;

    protected static final int FLAG_LISTENING = 1;
    protected static final int FLAG_STATE_IS_NORMAL = 1 << 1;
    protected static final int FLAG_ACTIVITY_STARTED = 1 << 2;
    protected static final int FLAG_ACTIVITY_RESUMED = 1 << 3;

    private static final int FLAGS_SHOULD_LISTEN =
        FLAG_STATE_IS_NORMAL | FLAG_ACTIVITY_STARTED | FLAG_ACTIVITY_RESUMED;

    protected final ListenableAppWidgetHost mWidgetHost;
    protected final SparseArray<LauncherAppWidgetHostView> mViews = new SparseArray<>();
}
```

标志系统确保仅在 Launcher 完全可见且处于正常状态（不在概览模式或暂停中）时才进行监听。

### 44.9.3 LauncherAppWidgetHostView

`LauncherAppWidgetHostView` 扩展了框架的 `AppWidgetHostView`，增加了 Launcher 特有的功能：

```java
// packages/apps/Launcher3/.../widget/LauncherAppWidgetHostView.java
public class LauncherAppWidgetHostView extends BaseLauncherAppWidgetHostView
        implements TouchCompleteListener, View.OnLongClickListener,
                   UpdateDeferrableView, Poppable {

    private static final long ADVANCE_INTERVAL = 20000;   // 20 seconds
    private static final long ADVANCE_STAGGER = 250;      // 250ms stagger
    private static final long UPDATE_LOCK_TIMEOUT_MILLIS = 1000;

    private final CheckLongPressHelper mLongPressHelper;
    private boolean mIsScrollable;
    private long mDeferUpdatesUntilMillis = 0;
    private RemoteViews mLastRemoteViews;
}
```

关键特性：

- **长按处理**：`CheckLongPressHelper` 检测长按以进行微件调整大小或移除
- **自动前进**：像 `StackView` 这样的微件每 20 秒自动前进一次，微件之间间隔 250 毫秒
- **更新延迟**：在动画或过渡期间，更新最多延迟 1 秒，以防止视觉闪烁
- **颜色资源**：`setColorResources()` 应用动态主题颜色
- **可滚动检测**：追踪微件是否包含可滚动内容

### 44.9.4 微件选择器

选择器（位于 `widget/picker/`）向用户展示可用的微件：

| 类 | 作用 |
|---|---|
| `WidgetsListAdapter` | 微件列表的 RecyclerView 适配器 |
| `WidgetPagedView` | 分页微件轮播 |
| `WidgetRecommendationsView` | 基于 AI/推荐的微件建议 |
| `WidgetsListHeaderViewHolderBinder` | 绑定头部条目（应用名称） |
| `WidgetsListTableViewHolderBinder` | 绑定微件预览表格 |
| `SimpleWidgetsSearchAlgorithm` | 搜索过滤 |

### 44.9.5 微件固定流程

当用户添加微件时：

```mermaid
sequenceDiagram
    participant User
    participant Picker as Widget Picker
    participant Holder as LauncherWidgetHolder
    participant AWS as AppWidgetService
    participant ConfigAct as Config Activity

    User->>Picker: Select widget
    Picker->>Holder: allocateAppWidgetId()
    Holder->>AWS: allocateAppWidgetId()
    AWS-->>Holder: appWidgetId
    Holder->>AWS: bindAppWidgetIdIfAllowed(id, provider)

    alt Has Configuration Activity
        Holder->>ConfigAct: startActivityForResult
        ConfigAct-->>Holder: RESULT_OK + configured
    end

    Holder->>Holder: createView(context, id, info)
    Note over Holder: Creates LauncherAppWidgetHostView
    Holder->>Holder: Add to workspace CellLayout
    Holder->>AWS: Provider sends initial RemoteViews
    AWS->>Holder: updateAppWidget(id, views)
    Holder->>Holder: Apply RemoteViews to host view
```

### 44.9.6 微件调整大小

微件调整大小涉及：

1. 用户进入调整大小模式（长按，然后点击调整大小手柄）
2. `AppWidgetResizeFrame` 绘制调整大小手柄
3. 用户拖动到新大小
4. Launcher 计算新的单元格尺寸
5. 调用 `AppWidgetManager.updateAppWidgetOptions()` 并传入新大小包
6. 服务向提供者发送 `ACTION_APPWIDGET_OPTIONS_CHANGED` 广播
7. 提供者为新大小重建 RemoteViews（或使用已分大小的 RemoteViews）

### 44.9.7 微件工具类

| 类 | 用途 |
|---|---|
| `WidgetSizes` | 从网格单元格计算微件大小 |
| `WidgetsTableUtils` | 在预览表格网格中排列微件 |
| `WidgetDragScaleUtils` | 拖动期间的缩放计算 |

---
## 44.10 Android 17 Widget 变更

Android 17 中的 Widget 栈经历了几项虽小但影响深远的变更。它们由 `frameworks/base/core/java/android/appwidget/flags.aconfig` 中的标志位控制，该文件是平台正在进行中的变更的权威列表。本节涵盖那些改变开发者可见契约或渲染管线的变更。

### 44.10.1 连接显示感知

随着更多设备驱动外部和连接显示屏，Widget 现在需要知道它渲染在*哪个*显示屏上，以便正确调整自身大小并读取正确的 `DisplayMetrics`。Android 17 在 `widget_display_changes` 标志（`FLAG_WIDGET_DISPLAY_CHANGES`）下添加了此功能。

框架在 Widget 选项包上公开了一个新的选项键 `AppWidgetManager.OPTION_APPWIDGET_DISPLAY_ID`（`frameworks/base/core/java/android/appwidget/AppWidgetManager.java:270`）：

```java
// frameworks/base/core/java/android/appwidget/AppWidgetManager.java
@FlaggedApi(Flags.FLAG_WIDGET_DISPLAY_CHANGES)
public static final String OPTION_APPWIDGET_DISPLAY_ID = "appWidgetDisplayId";
```

`AppWidgetHostView` 在推送新的大小选项给服务时，会填充此键，读取其自身附加的显示屏（`frameworks/base/core/java/android/appwidget/AppWidgetHostView.java:450`）：

```java
// frameworks/base/core/java/android/appwidget/AppWidgetHostView.java
if (widgetDisplayChanges() && getDisplay() != null) {
    options.putInt(AppWidgetManager.OPTION_APPWIDGET_DISPLAY_ID,
            getDisplay().getDisplayId());
}
```

从选项包中读取 `OPTION_APPWIDGET_DISPLAY_ID` 的提供程序可以将该 ID 交给 `DisplayManager.getDisplay(int)` 来恢复 `Display` 及其密度，然后构建适当缩放的 `RemoteViews`。在此变更之前，移动到次级显示屏的 Widget 只能通过最小/最大宽度和高度附加信息推断大小。

同一标志还控制了公共复杂单位填充的重载方法 `setViewPadding(int, float, float, float, float, int)`（`frameworks/base/core/java/android/widget/RemoteViews.java:7624`），它允许提供程序以任意 `TypedValue.COMPLEX_UNIT_*`（例如 `COMPLEX_UNIT_DIP`）表示填充，而不限于像素的 `ViewPaddingAction`。这一点之所以重要，正是因为在不同密度的显示屏之间移动时，像素值无法保持不变。

### 44.10.2 将 RemoteViews 预览持久化为 Protobuf

生成的预览（Section 44.2.8）是 Widget 内容的 `RemoteViews` 快照，在选取器中显示。将实时的 `RemoteViews` Parcel 持久化到重启之间是脆弱的，因为 `Parcel` 不是稳定的磁盘格式。Android 17 在 `remote_views_proto` 标志（`FLAG_REMOTE_VIEWS_PROTO`）下添加了稳定的 protobuf 表示。

线缆格式定义在 `frameworks/base/core/proto/android/widget/remoteviews.proto` 中，作为 `RemoteViewsProto` 消息，编码/解码逻辑位于一个专用的 1,597 行伴侣文件 `frameworks/base/core/java/android/widget/RemoteViewsSerializers.java`。`RemoteViews` 自身增加了两个受标志控制的方法（`frameworks/base/core/java/android/widget/RemoteViews.java:10681` 和 `:10752`）：

```java
// frameworks/base/core/java/android/widget/RemoteViews.java
@FlaggedApi(FLAG_REMOTE_VIEWS_PROTO)
public void writePreviewToProto(@NonNull Context context, ProtoOutputStream out) { ... }

@FlaggedApi(FLAG_REMOTE_VIEWS_PROTO)
public static RemoteViews createPreviewFromProto(Context context, ProtoInputStream in)
        throws Exception { ... }
```

与 `Parcel` 不同，proto 编码的是资源*名称*而非原始整数资源 ID（例如 `out.write(RemoteViewsProto.LAYOUT_ID, ...)` 写入的是资源名称），因此预览在 APK 更新重新分配资源 ID 后仍能存活。`.proto` 文件带有显式的 `Next tag` 标记，并注明已删除的字段必须被 `reserved`，表明这被设计为一种持久且向前兼容的格式。`RemoteViewsSerializers` 知道如何通过相同的 proto 模式对 `CharSequence` 跨度、`ColorStateList`、`Icon` 和 `BlendMode` 进行往返序列化。

### 44.10.3 查询互动事件

Section 44.1.5 引入了 `AppWidgetEvent`。Android 17 通过一个面向提供程序的读取 API 闭环了该功能：`AppWidgetManager.queryAppWidgetEvents()`（`frameworks/base/core/java/android/appwidget/AppWidgetManager.java:1688`），该 API 仍受 `engagement_metrics` 标志控制：

```java
// frameworks/base/core/java/android/appwidget/AppWidgetManager.java
@FlaggedApi(Flags.FLAG_ENGAGEMENT_METRICS)
@NonNull
public List<AppWidgetEvent> queryAppWidgetEvents(long beginTime, long endTime) {
    ParceledListSlice<AppWidgetEvent> events = mService.queryAppWidgetEvents(
            mPackageName, beginTime, endTime);
    return events != null ? events.getList() : Collections.emptyList();
}
```

该方法仅返回由调用包提供的 Widget 的事件，且不需要额外权限。系统仅保留事件几天。宿主端通过以下方式提供输入：`AppWidgetHost.reportAllWidgetEvents()`（`frameworks/base/core/java/android/appwidget/AppWidgetHost.java:693`）将收集到的 `AppWidgetEvent` 刷新到服务，服务将其转发给 `UsageStatsManager`，并通过 `ReportWidgetEventsJob`（`frameworks/base/services/appwidget/java/com/android/server/appwidget/ReportWidgetEventsJob.java`）触发定期收集。

### 44.10.4 列表设置器和更小的系统圆角半径

两项较小的改进完善了本版本：

- **`setCharSequenceList()`** — 一个新的通用设置器（`frameworks/base/core/java/android/widget/RemoteViews.java:8262`），它调用一个接受单个 `List<CharSequence>` 参数的视图方法。该操作使用 `Parcel.writeCharSequenceList()` 序列化列表，并在 `remote_views_proto` 下通过 `writeCharSequenceListToProto()` 进行往返。这填补了一个长期存在的空白：之前只有标量 `CharSequence` 设置器可以通过反射访问。

- **更小的默认 Widget 圆角半径** — `use_smaller_app_widget_system_radius` 标志（固定为只读）将系统提供的背景半径从 28dp 减小为 24dp。这两个值共存于 `frameworks/base/core/res/res/values/dimens.xml:1115` 中，每个值都带有功能标志标签，以便资源在运行时解析为正确的值：

```xml
<!-- frameworks/base/core/res/res/values/dimens.xml -->
<dimen name="system_app_widget_background_radius"
    android:featureFlag="!android.appwidget.flags.use_smaller_app_widget_system_radius">28dp</dimen>
<dimen name="system_app_widget_background_radius"
    android:featureFlag="android.appwidget.flags.use_smaller_app_widget_system_radius">24dp</dimen>
```

### 44.10.5 新的 Widget 类别和移除应用锁

`AppWidgetProviderInfo` 新增了 `WIDGET_CATEGORY_NOT_KEYGUARD`（值为 8，`frameworks/base/core/java/android/appwidget/AppWidgetProviderInfo.java:108`），由 `not_keyguard_category` 标志控制。提供程序通过此类别标记 Widget，声明它应在除锁屏之外的任何地方提供，这比之前全有或全无的 `WIDGET_CATEGORY_KEYGUARD` 契约更清晰。

在服务端，`app_lock_widget_removal` 标志连接了 `AppWidgetServiceImpl`（`frameworks/base/services/appwidget/java/com/android/server/appwidget/AppWidgetServiceImpl.java`），以移除属于应用锁下包的 Widget，从而防止锁定应用的内容在主屏幕上暴露。
## 44.11 Android 17 RemoteCompose 变更

RemoteCompose 仍然是该子系统中变化最快的部分。从 Android 16 到 Android 17，树内包增长至 299 个 Java 文件（约 77,000 行），文档格式版本也已升级。

### 44.11.1 文档版本提升

`CoreDocument`
（`frameworks/base/core/java/com/android/internal/widget/remotecompose/core/CoreDocument.java`）
现在声明了 `MINOR_VERSION = 3` 和 `DOCUMENT_API_LEVEL = 9`（Android 16 发布的是
`MINOR_VERSION = 2` / `DOCUMENT_API_LEVEL = 8`）：

```java
// frameworks/base/.../remotecompose/core/CoreDocument.java
public static final int MAJOR_VERSION = 1;
public static final int MINOR_VERSION = 3;
public static final int PATCH_VERSION = 0;
public static final int DOCUMENT_API_LEVEL = 9;
```

API 级别是播放器（player）声明且文档要求的契约。播放器通过 `ID_API_LEVEL` 时间变量（`TimeVariables.updateTime()` 加载 `DOCUMENT_API_LEVEL + BUILD`）暴露其支持的级别，文档则通过 `WireBuffer.mValidOperations[]`（第 44.5.4 节）控制操作。当主机的播放器声明级别 9 时，针对级别 8 构建的文档仍可加载，因为 `canBeDisplayed()` 检查（`frameworks/base/core/java/com/android/internal/widget/remotecompose/player/RemoteComposeDocument.java`）会在播放器尝试绘制前同时比较主/次版本号和所需能力位掩码。这种向前/向后兼容握手机制使得针对不同平台级别编译的微件宿主和提供者仍能互通。

### 44.11.2 操作集的持续增长

`frameworks/base/core/java/com/android/internal/widget/remotecompose/core/Operations.java` 中的操作注册表保持操作码（opcode）分配跨版本稳定（第 44.6 和 44.7 节中记录的绘制、数据、矩阵、修饰符和布局操作码均未更改），这正是版本门控机制所要求的：操作码的数值绝不能重用，以便较旧的播放器能够可靠地拒绝其无法理解的操作，而不是误解它。新能力通过追加新操作码并提升 `MINOR_VERSION` 来添加，而不是重新利用现有操作码。`flags.aconfig` 中的 `remote_document_features_2025q4` 标志跟踪了融入这一增长的最新一轮添加。
## 44.12 动手实践：构建自定义微件（Widget）

本节提供一个实操练习，演示本章涵盖的概念。

### 44.12.1 基于 XML 的微件（传统方式）

**步骤 1：创建 AppWidgetProvider**

```java
// src/com/example/widget/MyWidgetProvider.java
public class MyWidgetProvider extends AppWidgetProvider {

    @Override
    public void onUpdate(Context context, AppWidgetManager appWidgetManager,
            int[] appWidgetIds) {
        for (int appWidgetId : appWidgetIds) {
            RemoteViews views = new RemoteViews(
                    context.getPackageName(), R.layout.widget_layout);

            // Set text
            views.setTextViewText(R.id.widget_title, "My Widget");
            views.setTextViewText(R.id.widget_subtitle,
                    new SimpleDateFormat("HH:mm").format(new Date()));

            // Set click handler
            Intent intent = new Intent(context, MainActivity.class);
            PendingIntent pendingIntent = PendingIntent.getActivity(
                    context, 0, intent, PendingIntent.FLAG_IMMUTABLE);
            views.setOnClickPendingIntent(R.id.widget_root, pendingIntent);

            appWidgetManager.updateAppWidget(appWidgetId, views);
        }
    }

    @Override
    public void onEnabled(Context context) {
        // First widget instance placed -- start any background work
    }

    @Override
    public void onDisabled(Context context) {
        // Last widget instance removed -- clean up
    }
}
```

**步骤 2：定义微件布局**

```xml
<!-- res/layout/widget_layout.xml -->
<LinearLayout xmlns:android="http://schemas.android.com/apk/res/android"
    android:id="@+id/widget_root"
    android:layout_width="match_parent"
    android:layout_height="match_parent"
    android:orientation="vertical"
    android:padding="16dp"
    android:background="@drawable/widget_background">

    <TextView
        android:id="@+id/widget_title"
        android:layout_width="wrap_content"
        android:layout_height="wrap_content"
        android:textSize="18sp"
        android:textColor="?android:attr/textColorPrimary" />

    <TextView
        android:id="@+id/widget_subtitle"
        android:layout_width="wrap_content"
        android:layout_height="wrap_content"
        android:textSize="14sp"
        android:textColor="?android:attr/textColorSecondary" />
</LinearLayout>
```

**步骤 3：定义微件元数据**

```xml
<!-- res/xml/widget_info.xml -->
<appwidget-provider xmlns:android="http://schemas.android.com/apk/res/android"
    android:minWidth="180dp"
    android:minHeight="60dp"
    android:targetCellWidth="3"
    android:targetCellHeight="1"
    android:updatePeriodMillis="1800000"
    android:initialLayout="@layout/widget_layout"
    android:resizeMode="horizontal|vertical"
    android:widgetCategory="home_screen"
    android:widgetFeatures="reconfigurable|configuration_optional"
    android:previewLayout="@layout/widget_layout"
    android:description="@string/widget_description" />
```

**步骤 4：在 AndroidManifest.xml 中注册**

```xml
<receiver android:name=".widget.MyWidgetProvider"
    android:exported="true">
    <intent-filter>
        <action android:name="android.appwidget.action.APPWIDGET_UPDATE" />
    </intent-filter>
    <meta-data
        android:name="android.appwidget.provider"
        android:resource="@xml/widget_info" />
</receiver>
```

### 44.12.2 带 RemoteViewsService 的集合微件（Collection Widget）

**步骤 1：实现工厂（Factory）**

```java
// src/com/example/widget/MyRemoteViewsFactory.java
public class MyWidgetService extends RemoteViewsService {
    @Override
    public RemoteViewsFactory onGetViewFactory(Intent intent) {
        return new MyRemoteViewsFactory(this, intent);
    }
}

class MyRemoteViewsFactory implements RemoteViewsService.RemoteViewsFactory {
    private List<String> mItems = new ArrayList<>();

    @Override
    public void onDataSetChanged() {
        // Fetch fresh data -- this runs on a binder thread,
        // heavy work is safe here
        mItems.clear();
        mItems.addAll(fetchItems());
    }

    @Override
    public RemoteViews getViewAt(int position) {
        RemoteViews rv = new RemoteViews(mPackageName,
                R.layout.widget_list_item);
        rv.setTextViewText(R.id.item_text, mItems.get(position));

        // Fill-in intent for individual item clicks
        Intent fillInIntent = new Intent();
        fillInIntent.putExtra("item_position", position);
        rv.setOnClickFillInIntent(R.id.item_root, fillInIntent);

        return rv;
    }

    @Override
    public int getCount() { return mItems.size(); }

    @Override
    public RemoteViews getLoadingView() { return null; } // Use default

    @Override
    public int getViewTypeCount() { return 1; }

    @Override
    public long getItemId(int position) { return position; }

    @Override
    public boolean hasStableIds() { return true; }

    @Override
    public void onCreate() { }

    @Override
    public void onDestroy() { mItems.clear(); }
}
```

**步骤 2：在提供者（Provider）中设置适配器（Adapter）**

```java
@Override
public void onUpdate(Context context, AppWidgetManager manager,
        int[] appWidgetIds) {
    for (int id : appWidgetIds) {
        RemoteViews views = new RemoteViews(context.getPackageName(),
                R.layout.widget_collection);

        // Set up the collection adapter
        Intent serviceIntent = new Intent(context, MyWidgetService.class);
        views.setRemoteAdapter(R.id.widget_list, serviceIntent);
        views.setEmptyView(R.id.widget_list, R.id.widget_empty);

        // Set up click template
        Intent clickIntent = new Intent(context, DetailActivity.class);
        PendingIntent clickPending = PendingIntent.getActivity(
                context, 0, clickIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_MUTABLE);
        views.setPendingIntentTemplate(R.id.widget_list, clickPending);

        manager.updateAppWidget(id, views);
    }
}
```

### 44.12.3 用于响应式布局的尺寸自适应 RemoteViews（Sized RemoteViews）

```java
@Override
public void onUpdate(Context context, AppWidgetManager manager,
        int[] appWidgetIds) {
    for (int id : appWidgetIds) {
        Map<SizeF, RemoteViews> viewMapping = new ArrayMap<>();

        // Small: 2x1 cells -- show only title
        RemoteViews small = new RemoteViews(context.getPackageName(),
                R.layout.widget_small);
        small.setTextViewText(R.id.title, "Title");
        viewMapping.put(new SizeF(120f, 40f), small);

        // Medium: 3x2 cells -- show title and image
        RemoteViews medium = new RemoteViews(context.getPackageName(),
                R.layout.widget_medium);
        medium.setTextViewText(R.id.title, "Title");
        medium.setImageViewResource(R.id.image, R.drawable.preview);
        viewMapping.put(new SizeF(200f, 100f), medium);

        // Large: 4x3 cells -- show title, image, and description
        RemoteViews large = new RemoteViews(context.getPackageName(),
                R.layout.widget_large);
        large.setTextViewText(R.id.title, "Title");
        large.setImageViewResource(R.id.image, R.drawable.preview);
        large.setTextViewText(R.id.description, "Full description");
        viewMapping.put(new SizeF(300f, 200f), large);

        manager.updateAppWidget(id, new RemoteViews(viewMapping));
    }
}
```

### 44.12.4 RemoteCompose 微件（DrawInstructions）

```java
@Override
public void onUpdate(Context context, AppWidgetManager manager,
        int[] appWidgetIds) {
    for (int id : appWidgetIds) {
        // Build a RemoteCompose document
        RemoteComposeBuffer buffer = new RemoteComposeBuffer();
        // ... add Header, theme, draw operations to buffer ...

        byte[] documentBytes = buffer.toByteArray();
        List<byte[]> instructions = new ArrayList<>();
        instructions.add(documentBytes);

        DrawInstructions drawInstructions =
                new DrawInstructions.Builder(instructions).build();

        // Create RemoteViews from DrawInstructions
        RemoteViews views = new RemoteViews(drawInstructions);

        manager.updateAppWidget(id, views);
    }
}
```

当宿主（Host）的 `AppWidgetHostView` 接收到这些 RemoteViews 时，它会检测到 `mHasDrawInstructions == true`，并使用 `RemoteComposePlayer` 而非解析 XML 布局。

### 44.12.5 互动指标（Engagement Metrics）

```java
// In your widget's AppWidgetHostView setup
RemoteViews views = new RemoteViews(packageName, R.layout.widget);

// Tag views for event tracking
views.setAppWidgetEventTag(R.id.button_1, 1001);
views.setAppWidgetEventTag(R.id.scroll_list, 2001);

// Later, query the calling package's events over a time window
List<AppWidgetEvent> events =
        AppWidgetManager.getInstance(context)
                .queryAppWidgetEvents(beginTimeMillis, endTimeMillis);
for (AppWidgetEvent event : events) {
    Duration visible = event.getVisibleDuration();
    int[] clicked = event.getClickedIds();
    int[] scrolled = event.getScrolledIds();
    // Analyze engagement...
}
```

### 44.12.6 构建与测试

在 AOSP 源码树内构建微件：

```bash
# Build the widget app
m MyWidgetApp

# Install on device
adb install -r $OUT/system/app/MyWidgetApp/MyWidgetApp.apk

# Force a widget update (useful for testing)
adb shell am broadcast -a android.appwidget.action.APPWIDGET_UPDATE \
    --ei appWidgetIds 42 \
    -n com.example.widget/.MyWidgetProvider

# Dump widget service state
adb shell dumpsys appwidget

# Check widget memory usage
adb shell dumpsys meminfo com.example.widget
```

### 44.12.7 调试提示

1. **微件在选取器中不显示**：确认清单（Manifest）中的 `<receiver>` 包含正确的 intent-filter 和 `<meta-data>`。通过 `adb shell dumpsys appwidget` 检查注册的提供者。

2. **更新未到达**：检查 `updatePeriodMillis`（生产环境中最低 30 分钟）。如需更频繁的更新，请使用 `AlarmManager` 或 `WorkManager`。

3. **RemoteViews 崩溃**：`ActionException` 消息通常包含失败的方法名和参数类型。常见原因：
   - 使用了非 `@RemoteView` 的视图类
   - 嵌套深度超过 `MAX_NESTED_VIEWS`（10 层）
   - Bitmap 大小超过 `mMaxWidgetBitmapMemory`

4. **RemoteCompose 不渲染**：确保宿主的 `AppWidgetHostView` 在 `mHasDrawInstructions` 为 true 时创建了 `RemoteComposePlayer`。通过 `canBeDisplayed()` 检查文档版本兼容性。

5. **互动指标未收集**：确认 `FLAG_ENGAGEMENT_METRICS` 功能标志已启用。检查在视图应用前是否调用了 `setAppWidgetEventTag()`。

---
## 摘要

Android 小部件系统是一个多层架构，通过系统服务代理将应用提供者与宿主进程连接起来：

```mermaid
flowchart TB
    subgraph "Provider App Process"
        P1[AppWidgetProvider]
        P2[RemoteViews Builder]
        P3["RemoteCompose Buffer (new)"]
    end

    subgraph "system_server"
        S1[AppWidgetServiceImpl]
        S2["Widget / Host / Provider models"]
        S3["State persistence (XML)"]
        S4["Engagement metrics pipeline"]
    end

    subgraph "Host App Process (Launcher)"
        H1[AppWidgetHost]
        H2[AppWidgetHostView]
        H3["RemoteViews.apply() / reapply()"]
        H4["RemoteComposePlayer (new)"]
    end

    P1 -->|"Broadcast"| S1
    P2 -->|"updateAppWidget()"| S1
    P3 -->|"DrawInstructions"| P2
    S1 -->|"IAppWidgetHost callback"| H1
    H1 -->|"Handler dispatch"| H2
    H2 -->|"XML layout path"| H3
    H2 -->|"DrawInstructions path"| H4
```

关键要点：

1. **RemoteViews** 将视图变更序列化为按类型排序的 `Action` 对象列表（共 35 种操作类型），这些操作会应用于一个已解析的 XML 布局。

2. **AppWidgetService** 作为提供者与宿主之间的中间人，强制执行安全策略、管理状态持久化，并通过 `AlarmManager` 处理定期更新。

3. **RemoteCompose** 是一个重要的新增功能（涉及 299 个文件，约 77,000 行代码），它提供了一种用于渲染的二进制字节码格式。该格式支持绘制操作、布局容器、修饰符、变量、表达式、动画、触觉反馈以及无障碍功能——其表达能力远超 `RemoteViews`。

4. **新旧之间的桥梁** 是 `DrawInstructions` 类和 `SET_DRAW_INSTRUCTION_TAG`（编号 35），它将 RemoteCompose 文档嵌入到传统的 `RemoteViews` 数据包中。

5. **Launcher3** 在框架之上增加了大量小部件相关的专属逻辑：后台线程的宿主操作、动画期间的更新延迟、集合小部件的自动推进，以及完整的小部件选择器界面。

### 关键源码路径

| 路径 | 说明 |
|---|---|
| `frameworks/base/core/java/android/appwidget/AppWidgetProvider.java` | AppWidget 提供者基类（220 行） |
| `frameworks/base/core/java/android/appwidget/AppWidgetHost.java` | AppWidget 宿主抽象（751 行） |
| `frameworks/base/core/java/android/appwidget/AppWidgetEvent.java` | 小部件事件模型（401 行） |
| `frameworks/base/core/java/android/appwidget/AppWidgetHostView.java` | 渲染小部件的宿主视图 |
| `frameworks/base/core/java/android/appwidget/AppWidgetManager.java` | 公开 API 入口点 |
| `frameworks/base/core/java/android/appwidget/AppWidgetProviderInfo.java` | 小部件元数据（647 行） |
| `frameworks/base/services/appwidget/java/com/android/server/appwidget/AppWidgetServiceImpl.java` | system_server 实现 |
| `frameworks/base/core/java/android/widget/RemoteViews.java` | RemoteViews 操作序列化（11,236 行） |
| `frameworks/base/core/java/android/widget/RemoteViewsSerializers.java` | RemoteViews protobuf 预览序列化（1,597 行） |
| `frameworks/base/core/proto/android/widget/remoteviews.proto` | `RemoteViewsProto` 预览线格式 |
| `frameworks/base/core/java/android/widget/RemoteViewsService.java` | 集合小部件服务（321 行） |
| `frameworks/base/core/java/android/widget/RemoteViewsAdapter.java` | 集合小部件适配器（1,305 行） |
| `frameworks/base/core/java/com/android/internal/widget/remotecompose/core/CoreDocument.java` | RemoteCompose 文档模型 |
| `frameworks/base/core/java/com/android/internal/widget/remotecompose/core/Operations.java` | RemoteCompose 操作注册表 |
| `frameworks/base/core/java/com/android/internal/widget/remotecompose/core/WireBuffer.java` | RemoteCompose 线格式 |
| `frameworks/base/core/java/com/android/internal/widget/remotecompose/core/PaintContext.java` | RemoteCompose 绘制上下文 |
| `frameworks/base/core/java/com/android/internal/widget/remotecompose/player/RemoteComposePlayer.java` | RemoteCompose 播放器 |
| `frameworks/base/core/java/com/android/internal/widget/remotecompose/player/RemoteComposeDocument.java` | RemoteCompose 文档加载器 |
| `frameworks/base/core/java/com/android/internal/widget/remotecompose/player/platform/AndroidPaintContext.java` | Android 专用绘制上下文 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/row/NotifRemoteViewsFactory.kt` | 通知 RemoteViews 工厂 |
| `packages/apps/Launcher3/src/com/android/launcher3/widget/LauncherWidgetHolder.java` | Launcher3 小部件宿主持有者 |
| `packages/apps/Launcher3/src/com/android/launcher3/widget/LauncherAppWidgetHostView.java` | Launcher3 宿主视图 |