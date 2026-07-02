# 第49章：Launcher3（启动器3）——Android主屏幕

Launcher3是AOSP中的默认主屏幕应用，负责用户在解锁设备后首先看到的体验。它管理工作空间上的应用图标、应用抽屉（all-apps drawer）、小部件（widgets）、文件夹（folders）、拖放（drag-and-drop）、大屏幕上的任务栏（taskbar），以及通过Quickstep集成实现最近应用概览（recent-apps overview）。该代码库位于`packages/apps/Launcher3/`，分布在约十五个顶层的Java和Kotlin源代码目录中，外加一个用于手势导航和最近功能（recents features）的`quickstep/`模块。

本章将全面介绍Launcher3的架构，从在后台线程加载工作空间数据的模型层（model layer），到渲染图标和小部件的视图层级（view hierarchy），再到将这些组件整合在一起的拖放引擎（drag-and-drop engine）。每节都会引用真实的AOSP源文件并摘录关键代码结构。

---
## 49.1 Launcher3 架构

### 49.1.1 项目布局

Launcher3 的顶级目录结构如下：

```
packages/apps/Launcher3/
  src/                     # Core launcher source
  quickstep/               # Gesture nav, recents, taskbar
  src_no_quickstep/        # Stubs for builds without quickstep
  src_plugins/             # Plugin interfaces
  shared/                  # Code shared across variants (e.g. TestProtocol)
  res/                     # Resources (layouts, XML configs)
  protos/                  # Protocol buffer definitions
  protos_overrides/        # Per-build proto overrides
  modules/                 # Compose modules (e.g. modules/widgetpicker)
  aconfig/                 # aconfig feature-flag definitions
  dagger/                  # Dagger dependency injection modules
  go/                      # Android Go variant overrides
  checks/                  # Lint and error-prone checks
  tests/                   # Unit and integration tests
  tools/                   # Build tooling
  AndroidManifest.xml      # Application manifest
  Android.bp               # Soong build file
```

不再有独立的 `compose/` 目录；基于 Compose 的代码现在位于 `modules/` 下（主要是 `modules/widgetpicker/`）。

主源码树位于 `src/com/android/launcher3/`，包含以下关键子目录：

| 子目录 | 用途 |
|---|---|
| `allapps/` | 所有应用抽屉、字母排序列表、标签页 |
| `dragndrop/` | 拖拽控制器、拖拽层、拖拽视图 |
| `folder/` | 文件夹图标、文件夹分页视图、网格整理器 |
| `widget/` | 小组件宿主视图、小组件选择器 |
| `model/` | 数据模型、加载任务、数据库 |
| `icons/` | 图标缓存、图标提供器 |
| `graphics/` | 主题管理器、遮罩层、形状委托 |
| `statemanager/` | 启动器状态的状态机 |
| `celllayout/` | 单元格布局参数、重排算法 |
| `search/` | 搜索算法接口 |
| `responsive/` | 响应式网格规范 |
| `touch/` | 触摸控制器、点击处理器 |
| `anim/` | 动画工具 |
| `config/` | 功能开关 |
| `deviceprofile/` | 设备特定布局配置 |
| `views/` | 通用视图工具 |
| `popup/` | 长按弹出菜单 |
| `shortcuts/` | 深度快捷方式 |
| `logging/` | 统计与事件日志 |

### 49.1.2 主 Activity：Launcher

入口是 `Launcher.java`，一个约 2900 行的类，继承自 `StatefulActivity<LauncherState>`：

```java
// src/com/android/launcher3/Launcher.java
public class Launcher extends StatefulActivity<LauncherState>
        implements Callbacks, InvariantDeviceProfile.OnIDPChangeListener,
        PluginListener<LauncherOverlayPlugin> {
```

`StatefulActivity` 是一个通用基类，与 `StateManager` 集成以处理启动器状态之间的过渡（NORMAL、ALL_APPS、SPRING_LOADED、EDIT_MODE 等）。`Callbacks` 接口定义在 `BgDataModel` 中，提供模型层将加载的数据传递给 UI 的契约。

`Launcher` 的关键成员变量建立了视图层级：

```java
// src/com/android/launcher3/Launcher.java
Workspace<?> mWorkspace;
DragLayer mDragLayer;
Hotseat mHotseat;
ActivityAllAppsContainerView<Launcher> mAppsView;
AllAppsTransitionController mAllAppsController;
ScrimView mScrimView;
LauncherDragController mDragController;
```

### 49.1.3 Launcher 生命周期：onCreate

`onCreate` 方法是核心初始化路径。以下是执行序列：

```java
// src/com/android/launcher3/Launcher.java, onCreate()
protected void onCreate(Bundle savedInstanceState) {
    // 1. Startup tracing
    TraceHelper.INSTANCE.beginSection(ON_CREATE_EVT);

    super.onCreate(savedInstanceState);
    mWallpaperThemeManager = new WallpaperThemeManager(this);

    // 2. Obtain the application-wide state
    LauncherAppState app = LauncherAppState.getInstance(this);
    mModel = app.getModel();

    // 3. Initialize device profile and rotation
    mRotationHelper = new RotationHelper(this);
    InvariantDeviceProfile idp = app.getInvariantDeviceProfile();
    initDeviceProfile(idp);

    // 4. Set up drag controller and state manager
    initDragController();
    mAllAppsController = new AllAppsTransitionController(this);
    mStateManager = new StateManager<>(this, NORMAL);

    // 5. Widget infrastructure
    mAppWidgetManager = new WidgetManagerHelper(this);
    mAppWidgetHolder = LauncherWidgetHolder.newInstance(this);

    // 6. Inflate views
    setupViews();

    // 7. Start widget listening
    mAppWidgetHolder.startListening();

    // 8. Start model loading
    mModel.addCallbacksAndLoad(this);
}
```

流程可可视化如下：

```mermaid
sequenceDiagram
    participant System
    participant Launcher
    participant LauncherAppState
    participant LauncherModel
    participant LoaderTask
    participant DB as LauncherProvider

    System->>Launcher: onCreate()
    Launcher->>LauncherAppState: getInstance()
    LauncherAppState-->>Launcher: model, IDP, iconCache
    Launcher->>Launcher: initDeviceProfile()
    Launcher->>Launcher: setupViews()
    Launcher->>LauncherModel: addCallbacksAndLoad()
    LauncherModel->>LoaderTask: run() [MODEL_EXECUTOR]
    LoaderTask->>DB: loadWorkspace()
    LoaderTask->>DB: loadAllApps()
    LoaderTask-->>LauncherModel: data ready
    LauncherModel-->>Launcher: bindWorkspace()
    LauncherModel-->>Launcher: bindAllApps()
    LauncherModel-->>Launcher: bindWidgets()
```

### 49.1.4 LauncherAppState：单例中心

`LauncherAppState`（现在是一个 Kotlin `data class`）聚合了核心单例：

```kotlin
// src/com/android/launcher3/LauncherAppState.kt
@Deprecated("Inject the specific targets directly instead of using LauncherAppState")
data class LauncherAppState
@Inject
constructor(
    @ApplicationContext val context: Context,
    val iconProvider: LauncherIconProvider,
    val iconCache: IconCache,
    val model: LauncherModel,
    val invariantDeviceProfile: InvariantDeviceProfile,
    @Named("SAFE_MODE") val isSafeModeEnabled: Boolean,
)
```

注意 `@Deprecated` 注解——代码库正迁移到使用 Dagger 注入独立组件，而不再通过这个单例。`companion object` 仍为了兼容性暴露了遗留的 `INSTANCE` 和 `getInstance()` 访问器。

### 49.1.5 LauncherModel：数据骨干

`LauncherModel` 被注解为 `@LauncherAppSingleton`，管理所有内存中的启动器数据。它通过 Dagger 注入构建：

```kotlin
// src/com/android/launcher3/LauncherModel.kt
@LauncherAppSingleton
class LauncherModel
@Inject
constructor(
    @ApplicationContext private val context: Context,
    private val taskControllerProvider: Provider<ModelTaskController>,
    private val iconCache: IconCache,
    private val prefs: LauncherPrefs,
    private val installQueue: ItemInstallQueue,
    @Named("ICONS_DB") dbFileName: String?,
    initializer: ModelInitializer,
    lifecycle: DaggerSingletonTracker,
    val modelDelegate: ModelDelegate,
    private val mBgAllAppsList: AllAppsList,
    private val mBgDataModel: BgDataModel,
    private val loaderFactory: LoaderTaskFactory,
    private val binderFactory: BaseLauncherBinderFactory,
    val modelDbController: ModelDbController,
    dumpManager: DumpManager,
) : LauncherDumpable {
```

该模型维护两个关键数据结构：

- **`BgDataModel`** — 保存工作区项、文件夹、应用小组件和屏幕顺序
- **`AllAppsList`** — 保存所有可启动活动的完整列表

加载在 `MODEL_EXECUTOR`（专用后台线程）上运行。模型通过 `mModelLoaded`、`mLoaderTask` 和 `lastLoadId` 跟踪加载状态：

```kotlin
// src/com/android/launcher3/LauncherModel.kt
fun isModelLoaded() =
    synchronized(mLock) { mModelLoaded && mLoaderTask == null && !mModelDestroyed }
```

### 49.1.6 模型-视图分离

架构遵循严格的模型-视图分离：

```mermaid
graph TD
    subgraph "Background Thread (MODEL_EXECUTOR)"
        LT[LoaderTask]
        BDM[BgDataModel]
        AAL[AllAppsList]
        DB[LauncherProvider / SQLite]
    end

    subgraph "Main Thread"
        L[Launcher Activity]
        WS[Workspace]
        HA[Hotseat]
        AA[AllAppsContainerView]
        WP[WidgetPicker]
    end

    LT -->|reads| DB
    LT -->|populates| BDM
    LT -->|populates| AAL
    BDM -->|bindWorkspace| L
    AAL -->|bindAllApps| L
    L -->|displays| WS
    L -->|displays| HA
    L -->|displays| AA
    L -->|displays| WP
```

`Callbacks` 接口（由 `Launcher` 实现）定义了绑定契约：

- `bindItems()` — 传递工作区项（图标、快捷方式）
- `bindAppWidgets()` — 传递小组件实例
- `bindAllApplications()` — 传递完整应用列表
- `bindWidgetsModel()` — 传递用于选择器的小组件目录

模型写入通过 `ModelWriter` 进行，通过 `LauncherModel.getWriter()` 获取。所有数据库变更都在模型线程上执行，确保一致性。

### 49.1.7 状态机

`StateManager` 是一个通用状态机，驱动启动器状态之间的动画过渡。每个状态是 `LauncherState` 的子类：

```java
// src/com/android/launcher3/LauncherState.java
public abstract class LauncherState implements BaseState<LauncherState> {
    public static final int HOTSEAT_ICONS = 1 << 0;
    public static final int ALL_APPS_CONTENT = 1 << 1;
    public static final int WORKSPACE_PAGE_INDICATOR = 1 << 5;
    public static final int FLOATING_SEARCH_BAR = 1 << 7;
    // ...
    public static final int FLAG_MULTI_PAGE = BaseState.getFlag(0);
    public static final int FLAG_WORKSPACE_ICONS_CAN_BE_DRAGGED = BaseState.getFlag(2);
    public static final int FLAG_RECENTS_VIEW_VISIBLE = BaseState.getFlag(6);
```

每个状态携带一个 `ordinal` 字段，该字段从 `TestProtocol`（`shared/src/com/android/launcher3/testing/shared/TestProtocol.java`）中对应的 `*_STATE_ORDINAL` 常量设置，并在 `LauncherState.java` 的状态定义中传递给其构造函数。这些值不是连续的“UI 层”顺序；它们是用于与测试框架共享的稳定标识符：

| 状态 | 序数 | 描述 |
|---|---|---|
| `NORMAL` | 0 | 默认工作区视图 |
| `SPRING_LOADED` | 1 | 拖拽时工作区缩小 |
| `OVERVIEW` | 2 | 最近任务视图（Quickstep） |
| `OVERVIEW_MODAL_TASK` | 3 | 任务菜单打开 |
| `QUICK_SWITCH` | 4 | 快速切换手势 |
| `ALL_APPS` | 5 | 所有应用抽屉打开 |
| `BACKGROUND_APP` | 6 | 应用在前台 |
| `HINT_STATE` | 7 | 上滑提示指示器 |
| `HINT_STATE_TWO_BUTTON` | 8 | 双按钮导航提示指示器 |
| `OVERVIEW_SPLIT_SELECT` | 9 | 分屏选择 |
| `EDIT_MODE` | 10 | 工作区定制模式 |
| `DESKTOP_DRAG_MODE` | 11 | 拖入桌面窗口 |

`StateManager` 使用动画驱动过渡：

```java
// src/com/android/launcher3/statemanager/StateManager.java
public class StateManager<S extends BaseState<S>, T extends StatefulContainer<S>> {
    private final AnimationState<S> mConfig = new AnimationState<>();
    private final T mContainer;
    private final ArrayList<StateListener<S>> mListeners = new ArrayList<>();
    private S mState;
    private S mLastStableState;
    private S mCurrentStableState;
```

状态处理器（`StateHandler<S>[]`）负责应用特定状态的属性更改。例如，`AllAppsTransitionController` 在过渡期间调整所有应用面板的垂直位置和透明度。

### 49.1.8 使用 Dagger 进行依赖注入

Launcher3 代码库使用 Dagger 进行依赖注入，关键注解包括：

- `@LauncherAppSingleton` — 作用域为应用生命周期
- `@ApplicationContext` — 应用 `Context`
- `@Inject` — 构造函数注入
- `@Named` — 用于特定实例的限定符（例如 `"ICONS_DB"`）

DI 图根植于 `LauncherAppComponent`，它提供诸如 `InvariantDeviceProfile`、`LauncherModel`、`IconCache` 和 `ThemeManager` 等单例。

```mermaid
graph TD
    LAC[LauncherAppComponent] --> IDP[InvariantDeviceProfile]
    LAC --> LM[LauncherModel]
    LAC --> IC[IconCache]
    LAC --> TM[ThemeManager]
    LAC --> LP[LauncherPrefs]
    LM --> MTC[ModelTaskController]
    LM --> BDM[BgDataModel]
    LM --> AAL[AllAppsList]
    LM --> MDC[ModelDbController]
```

---
## 49.2 应用图标与网格

### 49.2.1 ItemInfo 层级结构

启动器主屏幕上的每个元素——应用图标、快捷方式、微件、文件夹——都由 `ItemInfo` 的子类表示：

```java
// src/com/android/launcher3/model/data/ItemInfo.java
public class ItemInfo {
    public int id = NO_ID;
    public int itemType;
    public int container = NO_ID;
    public int screenId = -1;
    public int cellX = -1;
    public int cellY = -1;
    public int spanX = 1;
    public int spanY = 1;
    public int minSpanX = 1;
    public int minSpanY = 1;
    public int rank = 0;
    public CharSequence title;
```

`itemType` 字段决定了具体类型：

| 常量 | 值 | 含义 |
|---|---|---|
| `ITEM_TYPE_APPLICATION` | 0 | 应用快捷方式 |
| `ITEM_TYPE_FOLDER` | 2 | 文件夹容器 |
| `ITEM_TYPE_APPWIDGET` | 4 | 应用微件 |
| `ITEM_TYPE_DEEP_SHORTCUT` | 6 | 固定的深层快捷方式 |
| `ITEM_TYPE_TASK` | 7 | 任务（最近应用） |
| `ITEM_TYPE_QSB` | 8 | 快速搜索栏槽位 |
| `ITEM_TYPE_APP_GROUP` | 10 | 用于分屏的应用对（其 `toString` 标签仍为 `"APP_PAIR"`） |
| `ITEM_TYPE_FILE_SYSTEM_FILE` | 12 | 主屏幕文件 |

继承树：

```mermaid
classDiagram
    class ItemInfo {
        +int id
        +int itemType
        +int container
        +int screenId
        +int cellX, cellY
        +int spanX, spanY
        +CharSequence title
    }

    class ItemInfoWithIcon {
        +BitmapInfo bitmap
        +int runtimeStatusFlags
    }

    class WorkspaceItemInfo {
        +Intent intent
        +int status
        +ShortcutInfo shortcutInfo
    }

    class AppInfo {
        +ComponentName componentName
        +Intent intent
    }

    class CollectionInfo {
        +add(ItemInfo)* void
        +getContents()* List~ItemInfo~
        +getAppContents()* List~WorkspaceItemInfo~
    }

    class FolderInfo {
        -ArrayList~ItemInfo~ contents
        +FolderNameInfos suggestedFolderNames
    }

    class LauncherAppWidgetInfo {
        +int appWidgetId
        +ComponentName providerName
    }

    class AppPairInfo {
        -List~WorkspaceItemInfo~ contents
    }

    class PackageItemInfo {
        +String packageName
    }

    ItemInfo <|-- ItemInfoWithIcon
    ItemInfoWithIcon <|-- WorkspaceItemInfo
    ItemInfoWithIcon <|-- AppInfo
    ItemInfo <|-- CollectionInfo
    CollectionInfo <|-- FolderInfo
    ItemInfo <|-- LauncherAppWidgetInfo
    CollectionInfo <|-- AppPairInfo
    ItemInfoWithIcon <|-- PackageItemInfo
```

`container` 字段指定了元素所在的位置：

```java
// src/com/android/launcher3/LauncherSettings.java
public static final int CONTAINER_DESKTOP = -100;
public static final int CONTAINER_HOTSEAT = -101;
public static final int CONTAINER_ALL_APPS = -104;
```

### 49.2.2 CellLayout：网格容器

`CellLayout` 是基本的网格容器。每个工作区页面和热座（hotseat）都是 `CellLayout` 实例。它管理着一个可放置元素的单元格网格：

```java
// src/com/android/launcher3/CellLayout.java
public class CellLayout extends ViewGroup {
    @Thunk int mCellWidth;
    @Thunk int mCellHeight;
    protected Point mBorderSpace;
    protected int mCountX;
    protected int mCountY;
```

每个 `CellLayout` 维护一个 `GridOccupancy`，用于跟踪哪些单元格已被占用：

```java
// src/com/android/launcher3/util/GridOccupancy.java
public class GridOccupancy {
    boolean[][] cells;
    int countX;
    int countY;
```

元素通过 `CellLayoutLayoutParams` 进行定位：

```java
// src/com/android/launcher3/celllayout/CellLayoutLayoutParams.java
public class CellLayoutLayoutParams extends MarginLayoutParams {
    public int cellX;
    public int cellY;
    public int cellHSpan;
    public int cellVSpan;
    public int tmpCellX;
    public int tmpCellY;
```

`CellLayout` 使用一个名为 `ShortcutAndWidgetContainer` 的子容器来实际执行子元素的布局。这种分离使得 `CellLayout` 能够管理网格逻辑，而容器则负责处理 `ViewGroup` 的布局机制。

### 49.2.3 工作区（Workspace）：分页容器

`Workspace` 继承自 `PagedView`，包含多个 `CellLayout` 页面：

```java
// src/com/android/launcher3/Workspace.java
public class Workspace<T extends View & PageIndicator> extends PagedView<T>
        implements DropTarget, DragSource, View.OnTouchListener,
        LauncherOverlayCallbacks, Insettable {
```

工作区支持：
- 主屏幕页面之间的**水平翻页**
- 页面间元素的**拖放**
- 基于内容的**页面创建与删除**
- 通过 `WallpaperOffsetInterpolator` 实现的**壁纸滚动**
- **弹簧加载模式**（拖拽操作时页面缩小）

### 49.2.4 BubbleTextView：图标视图

`BubbleTextView` 是用于渲染应用图标的自定义 `TextView` 子类：

```java
// src/com/android/launcher3/BubbleTextView.java
public class BubbleTextView extends TextView
        implements ItemInfoUpdateReceiver, DraggableView, Poppable {
```

它同时渲染上方的图标（作为复合可绘制对象）和下方的标签文本。主要特性包括：
- **通知圆点**——当应用有通知时通过 `DotRenderer` 渲染
- **下载进度**——安装期间显示的覆盖进度环
- **主题化图标**——当 Material You 主题激活时渲染单色图标
- **正在运行的应用状态**——任务栏图标上显示正在运行的应用的视觉指示

视图通过常量支持多种显示上下文：

```java
// src/com/android/launcher3/BubbleTextView.java
public static final int DISPLAY_WORKSPACE = 0;
public static final int DISPLAY_ALL_APPS = 1;
public static final int DISPLAY_FOLDER = 2;
public static final int DISPLAY_TASKBAR = 5;
public static final int DISPLAY_SEARCH_RESULT = 6;
public static final int DISPLAY_SEARCH_RESULT_SMALL = 7;
```

### 49.2.5 热座（Hotseat）：底部行

`Hotseat` 是一个专用的 `CellLayout`，表示持久性的底部行：

```java
// src/com/android/launcher3/Hotseat.java
public class Hotseat extends CellLayout implements Insettable {
```

它与工作区的 `CellLayout` 实例不同之处在于：
- 使用单行网格（`mCountY = 1`）
- 元素不与特定屏幕 ID 关联
- 参与预测（建议的应用会出现在此处）

### 49.2.6 DeviceProfile 与网格配置

Launcher3 通过两层系统来适应不同的屏幕尺寸：

**InvariantDeviceProfile（IDP）** 是从 `res/xml/device_profiles.xml` 加载的设备无关规格：

```xml
<!-- res/xml/device_profiles.xml -->
<grid-option
    launcher:name="4_by_4"
    launcher:numRows="4"
    launcher:numColumns="4"
    launcher:numFolderRows="3"
    launcher:numFolderColumns="4"
    launcher:numHotseatIcons="4"
    launcher:numExtendedHotseatIcons="6"
    launcher:dbFile="launcher_4_by_4.db"
    launcher:defaultLayoutId="@xml/default_workspace_4x4"
    launcher:deviceCategory="phone" >
```

IDP 支持多种网格尺寸（`3_by_3`、`4_by_4`、`5_by_5`、`6_by_5`），外加一个 `fixed_landscape_mode` 配置文件。每个网格定义包含显示选项，这些选项针对不同屏幕尺寸指定了图标大小、文本大小和边框间距。

**DeviceProfile** 是针对当前显示配置计算出的运行时配置文件。它整合了响应式规格：

```java
// src/com/android/launcher3/DeviceProfile.java
public class DeviceProfile {
    public final InvariantDeviceProfile inv;
    public final boolean isQsbInline;
    public final boolean isLeftRightSplit;
    private final boolean mIsScalableGrid;
    private final boolean mIsResponsiveGrid;
```

设备配置文件将布局计算委托给子配置文件：

```mermaid
graph TD
    DP[DeviceProfile] --> WSP[WorkspaceProfile]
    DP --> HSP[HotseatProfile]
    DP --> FP[FolderProfile]
    DP --> AAP[AllAppsProfile]
    DP --> OP[OverviewProfile]
    DP --> TBP[TaskbarProfile]
    DP --> DTP[DropTargetProfile]
    DP --> BSP[BottomSheetProfile]
```

设备类型分类决定了布局行为：

```java
// src/com/android/launcher3/InvariantDeviceProfile.java
public static final int TYPE_PHONE = 0;
public static final int TYPE_MULTI_DISPLAY = 1;
public static final int TYPE_TABLET = 2;
public static final int TYPE_DESKTOP = 3;
```

### 49.2.7 图标加载与缓存

`IconCache` 负责加载和缓存应用图标。图标在后台线程异步加载，并默认缓存在 SQLite 数据库（`app_icons.db`）中。

图标加载管线：

```mermaid
sequenceDiagram
    participant UI as UI Thread
    participant IC as IconCache
    participant PM as PackageManager
    participant DB as Icons DB

    UI->>IC: getTitleAndIcon(info)
    IC->>DB: lookup(componentName, user)
    alt Cache hit
        DB-->>IC: cached BitmapInfo
        IC-->>UI: return cached icon
    else Cache miss
        IC->>PM: getActivityIcon()
        PM-->>IC: raw Drawable
        IC->>IC: normalize + theme icon
        IC->>DB: addOrUpdate(entry)
        IC-->>UI: return new icon
    end
```

`LauncherIconProvider` 负责处理带主题支持的图标加载。当主题化图标启用时，它会尝试加载单色图标变体，并应用基于用户壁纸的调色板。

### 49.2.8 响应式网格系统

`src/com/android/launcher3/responsive/` 中的响应式网格系统会根据可用屏幕空间动态调整单元格大小和间距：

```
responsive/
  ResponsiveSpec.kt              # Core spec definition
  ResponsiveSpecsProvider.kt     # Provider for workspace specs
  ResponsiveCellSpecsProvider.kt # Provider for cell specs
  HotseatSpecsProvider.kt        # Provider for hotseat specs
  SizeSpec.kt                    # Individual size specification
  ResponsiveSpecGroup.kt         # Grouping of specs
  ResponsiveSpecsParser.kt       # XML parser for spec files
```

响应式规格定义在 XML 资源文件中（例如 `spec_col_count_3_row.xml`、`spec_handheld_all_apps_3_row.xml`），系统会根据运行时可用维度选择合适的规格。
## 49.3 小部件系统

### 49.3.1 小部件架构概述

Launcher3 的小部件系统将 Android 的 `AppWidgetManager` 框架与启动器自身的视图层次结构（view hierarchy）桥接起来。关键类形成了分层架构：

```mermaid
graph TD
    subgraph "Android Framework"
        AWM[AppWidgetManager]
        AWH_FW[AppWidgetHost]
        AWHV_FW[AppWidgetHostView]
    end

    subgraph "Launcher3 Widget Layer"
        LWH[LauncherWidgetHolder]
        LAWH[LauncherAppWidgetHost]
        LAWHV[LauncherAppWidgetHostView]
        LAWI[LauncherAppWidgetInfo]
        WMH[WidgetManagerHelper]
    end

    subgraph "Widget Picker (Compose)"
        WPA[WidgetPickerActivity]
        WPCW[WidgetPickerComposeWrapper]
        VM["Catalog ViewModels<br/>(modules/widgetpicker)"]
        WPDP[WidgetPickerDataProvider]
        WPD[WidgetPickerData]
    end

    AWM --> WMH
    AWH_FW --> LAWH
    AWHV_FW --> LAWHV
    LWH --> LAWH
    WPA --> WPCW
    WPCW --> VM
    VM --> WPDP
    WPDP --> WPD
    LAWI -->|data| LAWHV
```

### 49.3.2 LauncherWidgetHolder

`LauncherWidgetHolder` 封装了 `AppWidgetHost`，以便从后台线程执行小部件操作：

```java
// src/com/android/launcher3/widget/LauncherWidgetHolder.java
public class LauncherWidgetHolder {
    public static final int APPWIDGET_HOST_ID = 1024;

    protected static final int FLAG_LISTENING = 1;
    protected static final int FLAG_STATE_IS_NORMAL = 1 << 1;
    protected static final int FLAG_ACTIVITY_STARTED = 1 << 2;
    protected static final int FLAG_ACTIVITY_RESUMED = 1 << 3;

    @NonNull protected final Context mContext;
    @NonNull protected final ListenableAppWidgetHost mWidgetHost;
    @NonNull protected final SparseArray<LauncherAppWidgetHostView> mViews;
```

该 holder 跟踪 Activity 生命周期标志，以决定何时监听更新。仅当所有 `FLAGS_SHOULD_LISTEN` 都被设置（即 Activity 处于 NORMAL 状态、已启动且已恢复）时，小部件视图才会接收远程视图更新。

### 49.3.3 LauncherAppWidgetHost

`LauncherAppWidgetHost` 继承自 `ListenableAppWidgetHost`，并创建 `LauncherAppWidgetHostView` 实例：

```java
// src/com/android/launcher3/widget/LauncherAppWidgetHost.java
class LauncherAppWidgetHost extends ListenableAppWidgetHost {
    @Override
    @NonNull
    public LauncherAppWidgetHostView onCreateView(Context context, int appWidgetId,
            AppWidgetProviderInfo appWidget) {
        ListenableHostView result =
                mViewToRecycle != null ? mViewToRecycle : new ListenableHostView(context);
        mViewToRecycle = null;
        return result;
    }
```

注意视图复用机制：当小部件被重新配置时，现有视图被传递给 `recycleViewForNextCreation()`，以避免重新创建宿主视图。

### 49.3.4 小部件数据：LauncherAppWidgetInfo

小部件在模型中由 `LauncherAppWidgetInfo` 表示：

```java
// src/com/android/launcher3/model/data/LauncherAppWidgetInfo.java
public class LauncherAppWidgetInfo extends ItemInfo {
    public int appWidgetId;
    public ComponentName providerName;
    public int restoreStatus;
    public int installProgress;
```

`restoreStatus` 字段跟踪恢复生命周期：

- `FLAG_ID_NOT_VALID` —— 需要分配小部件 ID
- `FLAG_PROVIDER_NOT_READY` —— 提供程序尚未安装
- `FLAG_UI_NOT_READY` —— 视图尚未膨胀
- `RESTORE_COMPLETED` —— 完全恢复

### 49.3.5 小部件固定流程

当用户从小部件选择器中添加小部件时，会执行以下流程：

```mermaid
sequenceDiagram
    participant User
    participant WP as WidgetPreview (Compose)
    participant DIL as WidgetPickerDragItemListener
    participant PDH as PendingItemDragHelper
    participant L as Launcher
    participant WMH as WidgetManagerHelper
    participant AWM as AppWidgetManager
    participant WS as Workspace

    User->>WP: Opens picker, long-press widget
    WP->>DIL: onWidgetInteraction(WidgetDragInfo)
    DIL->>PDH: startDrag() with PendingAddWidgetInfo
    PDH->>L: beginDrag once launcher resumes
    User->>WS: Drop on workspace
    WS->>L: onDropCompleted()
    L->>AWM: bindAppWidgetIdIfAllowed()
    alt Bind allowed
        AWM-->>L: success
        L->>L: completeAddAppWidget()
    else Needs permission
        AWM-->>L: false
        L->>AWM: createBindConfirmation()
        AWM-->>User: Permission dialog
    end
    L->>WMH: Configure if needed
    L->>WS: Add LauncherAppWidgetHostView
```

### 49.3.6 小部件选择器：WidgetPickerActivity（Compose）

小部件选择器不再是基于 `RecyclerView` 的底部弹窗。`WidgetsFullSheet` / `WidgetsListAdapter` / `WidgetCell` 这三位一体的组合已被移除，取而代之的是一个独立的 Jetpack Compose Activity。其宿主是 `WidgetPickerActivity`：

```kotlin
// src/com/android/launcher3/widgetpicker/WidgetPickerActivity.kt
open class WidgetPickerActivity :
    BaseActivity(), OnBackPressedDispatcherOwner, OnBackAnimationCallback, LifecycleOwner {
```

`WidgetPickerActivity` 膨胀一个 `SimpleDragLayer` 来承载拖拽，然后将实际内容交给 `WidgetPickerComposeWrapper`。该包装器是一个接口，其实现为 `WidgetPickerComposeWrapperImpl`：

```kotlin
// src/com/android/launcher3/widgetpicker/WidgetPickerComposeWrapper.kt
interface WidgetPickerComposeWrapper {
    fun showAllWidgets(activity: BaseActivity, widgetPickerConfig: WidgetPickerConfig)
    fun showWidgetsFor(packageName: String, user: UserHandle, /* ... */)
    fun showWidgetsForPinRequest(/* ... */)
}
```

该实现添加了一个 `ComposeView`，调用 `setContent { }`，构建一个 `WidgetPickerComponent` Dagger 子图，并连接提供目录数据的仓库（`WidgetsRepository`、`WidgetUsersRepository`、`WidgetAppIconsRepository`）。在 Quickstep 侧，`QuickstepWidgetPickerActivity`（`quickstep/src/com/android/launcher3/QuickstepWidgetPickerActivity.kt`）继承自 `WidgetPickerActivity`，用于在其他界面（例如锁屏小部件选择器）上托管选择器，并在相同的 Compose 内容之上添加壁纸模糊、缩放和手势拦截功能。

可组合的目录位于 `modules/widgetpicker/` 模块中，每个目录由一个 ViewModel 驱动：

| 界面 | Composable | ViewModel |
|---|---|---|
| 所有小部件（首页 + 搜索） | `FullWidgetsCatalog` | `FullWidgetsCatalogViewModel` |
| 单个应用的小部件 | `SingleAppWidgetsCatalog` | `SingleAppWidgetsCatalogViewModel` |
| 固定小部件请求 | `PinAppWidgetCatalog` | `PinAppWidgetCatalogViewModel` |

完整目录进一步划分为 `LandingScreen`（推荐小部件，针对大屏幕有单窗格和双窗格变体）和 `SearchScreen`，每个屏幕都有自己的 ViewModel，位于 `modules/widgetpicker/src/com/android/launcher3/widgetpicker/ui/fullcatalog/screens/` 下。

### 49.3.7 小部件预览渲染与拖出

选择器 UI 中不再有 `WidgetCell` 视图和 `DatabaseWidgetPreviewLoader`。小部件图块现在是 `WidgetPreview` 可组合项（`modules/widgetpicker/src/com/android/launcher3/widgetpicker/ui/components/WidgetPreview.kt`），由 `WidgetsGrid.kt` 布局；预览位图通过仓库提供，而非由专门的加载器类获取。网格渲染的数据来自 `WidgetPickerData`，由 `WidgetPickerDataProvider` 暴露：

```kotlin
// src/com/android/launcher3/widget/picker/model/WidgetPickerDataProvider.kt
// holds a WidgetPickerData, whose allWidgets is a List<WidgetsListBaseEntry>
```

拖出操作最终仍然使用与之前相同的模型侧机制。在 Compose 中，长按由 `detectDragGesturesAfterLongPress` 检测，其 `onDragStart` 通过 `WidgetPickerEventListeners` 接口（`modules/widgetpicker/src/com/android/launcher3/widgetpicker/ui/WidgetPickerEventListeners.kt`）报告一个 `WidgetInteractionInfo.WidgetDragInfo`。`WidgetPickerComposeWrapperImpl` 将该信息转换为 `WidgetPickerDragItemListener`（`src/com/android/launcher3/widgetpicker/listeners/WidgetPickerDragItemListener.kt`），这是一个 `BaseItemDragListener`，它将选中的小部件转换为 `PendingAddWidgetInfo`，并在启动器恢复后通过未更改的 `PendingItemDragHelper` 启动拖拽。

### 49.3.8 小部件调整大小

放置后的小部件可以通过 `AppWidgetResizeFrame`（现在是 Kotlin 文件）调整大小：

```
src/com/android/launcher3/AppWidgetResizeFrame.kt
```

调整大小的框架会在小部件边缘绘制手柄，并在用户拖拽时更新单元格跨度。强制实施最小跨度约束（`minSpanX`、`minSpanY`）和最大跨度约束（来自 `AppWidgetProviderInfo.minResizeWidth/Height`）。

### 49.3.9 小部件可见性跟踪

`WidgetVisibilityTracker` 监控当前屏幕上可见的小部件，并相应通知 `AppWidgetHost`，从而使系统能够优化屏幕外小部件的资源使用：

```java
// src/com/android/launcher3/widget/WidgetVisibilityTracker.kt
// Initialized in Launcher.onCreate():
mWidgetVisibilityTracker = new WidgetVisibilityTracker(
    this, mAppWidgetHolder, mWorkspace, mStateManager);
```
## 49.4 拖放（Drag and Drop）

### 49.4.1 拖放架构（Drag-and-Drop Architecture）

拖放系统是 Launcher3 中最复杂的子系统之一，涉及多个协调类：

```mermaid
graph TD
    subgraph "Controllers"
        DC[DragController]
        LDC[LauncherDragController]
        SDC[SystemDragController]
        SLDC[SpringLoadedDragController]
    end

    subgraph "Visual Layer"
        DL[DragLayer]
        DV[DragView]
        LDV[LauncherDragView]
    end

    subgraph "Drop Targets"
        WS[Workspace]
        FL[Folder]
        HS[Hotseat]
        DTB[DropTargetBar]
        DD[DeleteDropTarget]
        SD[SecondaryDropTarget]
    end

    subgraph "Data"
        DO[DragObject]
        DI[DragOptions]
    end

    LDC --> DC
    SDC -.->|system drag| DC
    DC --> DL
    DC --> DV
    DV --> LDV
    DC -->|dispatches to| WS
    DC -->|dispatches to| FL
    DC -->|dispatches to| HS
    DC -->|dispatches to| DTB
    DTB --> DD
    DTB --> SD
    DC --> DO
    DC --> DI
    SLDC -->|timer| WS
```

### 49.4.2 拖放控制器（DragController）

`DragController` 是管理拖放生命周期的抽象基类：

```java
// src/com/android/launcher3/dragndrop/DragController.java
public abstract class DragController<T extends ActivityContext>
        implements DragDriver.EventListener, TouchController {

    private static final int DEEP_PRESS_DISTANCE_FACTOR = 3;

    protected final T mActivity;
    protected DragDriver mDragDriver = null;
    public DragOptions mOptions;
    protected final Point mMotionDown = new Point();
    protected final Point mLastTouch = new Point();

    public DropTarget.DragObject mDragObject;

    private final ArrayList<DropTarget> mDropTargets = new ArrayList<>();
    private final ArrayList<DragListener> mListeners = new ArrayList<>();
    protected DropTarget mLastDropTarget;
```

拖放生命周期：

1. **预拖放（Pre-drag）** —— 检测到长按；控制器进入预拖放模式
2. **拖放开始（Drag start）** —— 如果用户移动超过阈值，则创建 `DragView`
3. **拖放移动（Drag move）** —— 触摸事件更新 `DragView` 位置并查找放置目标（drop targets）
4. **释放（Drop）** —— 项目被释放；由相应的 `DropTarget` 接收

### 49.4.3 拖放层（DragLayer）

`DragLayer` 是一个自定义的 `ViewGroup`，位于启动器（launcher）视图层次结构的根节点，在拖放期间拦截所有触摸事件：

```java
// src/com/android/launcher3/dragndrop/DragLayer.java
public class DragLayer extends BaseDragLayer<Launcher>
        implements LauncherOverlayCallbacks {

    public static final int ALPHA_INDEX_OVERLAY = 0;
    public static final int ALPHA_INDEX_LOADER = 1;
```

它协调以下功能：

- 在所有其他内容之上渲染 `DragView`
- 将触摸事件转发给 `DragController`
- 播放释放动画（drop animations）
- 管理文件夹打开/关闭覆盖动画

### 49.4.4 拖放视图（DragView）

`DragView` 是在拖放期间跟随用户手指的浮动视图：

```java
// src/com/android/launcher3/dragndrop/DragView.java
public abstract class DragView<T extends Context & ActivityContext>
        extends FrameLayout {

    public static final int VIEW_ZOOM_DURATION = 150;

    private final View mContent;
    private final int mWidth;
    private final int mHeight;
    private final int mBlurSizeOutline;
    protected final int mRegistrationX;
    protected final int mRegistrationY;
    private final float mInitialScale;
    private final float mEndScale;
    protected final float mScaleOnDrop;
```

`DragView` 使用弹簧动画（spring animations）实现自然手感：

```java
// Uses SpringAnimation from AndroidX dynamic animation
private SpringAnimation mSpring;
```

`mRegistrationX/Y` 值表示触摸点到拖放视图原点的偏移量，确保视图自然地跟随手指。

### 49.4.5 放置目标（Drop Targets）

`DropTarget` 接口定义了视图如何接收释放（drop）操作：

```java
// src/com/android/launcher3/DropTarget.java
public interface DropTarget {
    boolean acceptDrop(DragObject dragObject);
    void onDrop(DragObject dragObject, DragOptions options);
    void onDragEnter(DragObject dragObject);
    void onDragOver(DragObject dragObject);
    void onDragExit(DragObject dragObject);
```

主要的放置目标包括：

- **`Workspace`** —— 接受工作区页面上的图标、快捷方式、小部件
- **`Hotseat`** —— 接受底部 dock 中的图标
- **`Folder`** —— 当图标拖放至文件夹上时接受
- **`DeleteDropTarget`** —— 从主屏幕移除项目
- **`SecondaryDropTarget`** —— 提供「卸载」或「应用信息」操作

### 49.4.6 弹簧加载拖放控制器（SpringLoadedDragController）

当用户拖放一个项目并悬停在工作区页面上时，`SpringLoadedDragController` 通过延迟管理页面切换：

```kotlin
// src/com/android/launcher3/dragndrop/SpringLoadedDragController.kt
class SpringLoadedDragController(private val launcher: Launcher) : OnAlarmListener {
    internal val alarm = Alarm().also { it.setOnAlarmListener(this) }
    private var screen: CellLayout? = null

    fun setAlarm(cl: CellLayout?) {
        cancel()
        alarm.setAlarm(
            when {
                cl == null -> ENTER_SPRING_LOAD_CANCEL_HOVER_TIME
                Utilities.isRunningInTestHarness() -> ENTER_SPRING_LOAD_HOVER_TIME_IN_TEST
                else -> ENTER_SPRING_LOAD_HOVER_TIME
            }
        )
        screen = cl
    }

    override fun onAlarm(alarm: Alarm) {
        if (screen != null) {
            with(launcher.workspace) {
                if (!isVisible(screen) && launcher.dragController.mDistanceSinceScroll != 0) {
                    snapToPage(indexOfChild(screen))
                }
            }
        } else {
            launcher.dragController.cancelDrag()
        }
    }

    companion object {
        private const val ENTER_SPRING_LOAD_HOVER_TIME: Long = 500
        private const val ENTER_SPRING_LOAD_HOVER_TIME_IN_TEST: Long = 3000
        private const val ENTER_SPRING_LOAD_CANCEL_HOVER_TIME: Long = 950
    }
}
```

页面切换前 500ms 的悬停延迟是经过精心设计的用户体验（UX）决策，目的是防止在拖放操作期间意外切换页面。

### 49.4.7 系统拖放支持（System Drag Support）

Launcher3 还支持 Android 的系统拖放 API，用于跨应用拖放：

```kotlin
// src/com/android/launcher3/dragndrop/SystemDragController.kt
```

`SystemDragController` 处理从启动器外部发起的拖放事件（例如，将另一个应用中的文件拖放到主屏幕）。它会创建 `SystemDragItemInfo` 来表示拖放的内容，并将其路由到标准的放置目标机制。

### 49.4.8 完整的拖放流程

```mermaid
sequenceDiagram
    participant User
    participant BTV as BubbleTextView
    participant LDC as LauncherDragController
    participant DV as DragView
    participant DL as DragLayer
    participant WS as Workspace
    participant SLDC as SpringLoadedDragController
    participant SM as StateManager

    User->>BTV: Long press
    BTV->>LDC: beginDrag()
    LDC->>DV: create DragView
    LDC->>SM: goToState(SPRING_LOADED)
    SM->>WS: shrink workspace

    loop Drag movement
        User->>DL: touchMove(x, y)
        DL->>LDC: onDriverDragMove()
        LDC->>WS: onDragOver(dragObject)
        WS->>WS: showReorderHint()
        WS->>SLDC: setAlarm(targetPage)
    end

    User->>DL: touchUp(x, y)
    DL->>LDC: onDriverDragEnd()
    LDC->>WS: onDrop(dragObject)
    WS->>WS: addItemToCell()
    LDC->>SM: goToState(NORMAL)
    SM->>WS: unshrink workspace
    LDC->>DV: animateDrop()
```

### 49.4.9 重排预览动画（Reorder Preview Animation）

在拖放过程中，当需要移动项目腾出空间时，`CellLayout` 会显示重排预览动画：

```java
// src/com/android/launcher3/celllayout/ReorderPreviewAnimation.java
// src/com/android/launcher3/celllayout/ReorderAlgorithm.java
```

重排算法计算项目配置，在容纳拖放项目的同时最小化位移，而 `ReorderPreviewAnimation` 则平滑地将项目移动到新位置。

---
## 49.5 最近任务（Recents）集成

### 49.5.1 启动器作为最近任务提供者（Launcher as Recents Provider）

在现代化 Android（自 Android 10 起），当包含 Quickstep 模块时，Launcher3 既充当主屏幕，也充当最近应用提供者（Recents Provider）。类 `QuickstepLauncher` 扩展了 `Launcher` 以添加最近任务功能：

```java
// quickstep/src/com/android/launcher3/uioverrides/QuickstepLauncher.java
public class QuickstepLauncher extends Launcher {
```

此集成由系统属性和 Quickstep 的 `TouchInteractionService` 控制，该服务拦截手势导航事件，并将其路由到启动器（用于返回主页或显示最近任务）或前台应用。

### 49.5.2 架构概览（Architecture Overview）

```mermaid
graph TD
    subgraph "System UI"
        TIS[TouchInteractionService]
        SUI[SystemUI]
    end

    subgraph "Quickstep"
        OCH[OverviewCommandHelper]
        OCO[OverviewComponentObserver]
        ASH[AbsSwipeUpHandler]
        TAM[TaskAnimationManager]
    end

    subgraph "Launcher3 Views"
        QL[QuickstepLauncher]
        RV[RecentsView]
        TV[TaskView]
        OAV[OverviewActionsView]
    end

    SUI -->|gestures| TIS
    TIS -->|commands| OCH
    TIS -->|swipe up| ASH
    OCH -->|toggle/show| RV
    OCO -->|component info| OCH
    ASH -->|animate| TAM
    TAM -->|transition| QL
    QL --> RV
    RV --> TV
    RV --> OAV
```

### 49.5.3 OverviewCommandHelper

`OverviewCommandHelper` 管理用于显示/隐藏最近任务视图的原子命令：

```kotlin
// quickstep/src/com/android/quickstep/OverviewCommandHelper.kt
class OverviewCommandHelper
@Inject
constructor(
    private val touchInteractionHandler: Provider<TouchInteractionHandler>,
    private val overviewComponentObserver: OverviewComponentObserver,
    private val dispatcherProvider: DispatcherProvider,
    private val displayRepository: DisplayRepository,
    private val taskbarManager: TaskbarManager,
    private val taskAnimationManagerRepository: PerDisplayRepository<TaskAnimationManager>,
    @ElapsedRealtimeLong private val elapsedRealtime: () -> Long,
    private val systemUiProxy: SystemUiProxy,
    private val latencyTracker: LatencyTracker,
) {
    private val coroutineScope =
        CoroutineScope(SupervisorJob() + dispatcherProvider.lightweightBackground)
    private val commandQueue = ConcurrentLinkedDeque<CommandInfo>()
```

在 Android 17 中，该助手是一个普通的 `@Inject` Dagger 类型，而不是早期版本中的辅助注入类型：它不再直接接收 `TouchInteractionService` 和 `SystemUiProxy`，而是获取一个 `Provider<TouchInteractionHandler>`、一个 `PerDisplayRepository<TaskAnimationManager>` 和一个 `DisplayRepository`，所有这些都支持按显示区分，因此单个助手可以驱动手势发生的任意显示器上的概览。命令类型包括：

```kotlin
enum class CommandType {
    SHOW_ALT_TAB,
    HIDE_ALT_TAB,
    /** Toggle between overview and the next task */
    TOGGLE, // Navigate to Overview
    HOME, // Navigate to Home
    /**
     * Toggle between Overview and the previous screen before launching Overview, which can
     * either be a task or the home screen.
     */
    TOGGLE_OVERVIEW_PREVIOUS,
    /** Toggle between Overview and the keyboard-focused Overview task. */
    TOGGLE_WITH_FOCUS,
}
```

独立的 `SHOW_WITH_FOCUS` 命令在 17 中被移除；现在通过 `TOGGLE_WITH_FOCUS` 进入键盘聚焦概览。

### 49.5.4 RecentsView

`RecentsView` 是一个用于显示最近任务缩略图的水平滚动容器：

```java
// quickstep/src/com/android/quickstep/views/RecentsView.java
public abstract class RecentsView<ACTIVITY_TYPE extends StatefulActivity<STATE_TYPE>,
        STATE_TYPE extends BaseState<STATE_TYPE>>
        extends PagedView<PageIndicator> {
```

`RecentsView` 的主要特性：

- **任务卡片**是 `TaskView` 实例，显示应用缩略图
- **清除所有**按钮，用于关闭所有最近任务
- **分屏**功能，通过将任务拖到分屏占位区域启动
- **桌面任务视图**，用于窗口化/桌面模式的任务
- **仅网格概览**模式，任务以网格布局显示

在 Android 17 中，`RecentsView` 还持有一个 `DesktopRecentsTransitionController`（`quickstep/src/com/android/launcher3/desktop/DesktopRecentsTransitionController.kt`），通过其 `init` 路径注入。当任务卡片被移动到桌面窗口时，`RecentsView` 委托给该控制器的 `moveToDesktop`，当显示器是外部连接显示器时，它调用 `moveToExternalDisplay`；两者都运行一个名为 `"RecentsToDesktop"` 的 `RemoteTransition`，以便任务从概览网格动画化为自由形式的桌面窗口。

### 49.5.5 TaskView

`TaskView` 表示单个最近任务：

```kotlin
// quickstep/src/com/android/quickstep/views/TaskView.kt
open class TaskView
@JvmOverloads
constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
    defStyleRes: Int = 0,
    // ... border animators, type, and fullscreen draw params
) : FrameLayout(context, attrs), ViewPool.Reusable {
```

每个 `TaskView` 包含：

- 任务缩略图（从最近的屏幕截图渲染）
- 显示应用图标的图标芯片
- 用于运行状态指示器的叠加层
- 用于启动、关闭和分屏手势的触摸处理

`GroupedTaskView` 扩展了 `TaskView`，用于分屏任务对，并排显示两个缩略图。

### 49.5.6 用于最近任务的启动器状态转换

Quickstep 模块添加了 `OVERVIEW` 状态：

```java
// quickstep/src/com/android/launcher3/uioverrides/states/OverviewState.java
public class OverviewState extends LauncherState {
```

`RecentsViewStateController` 处理状态之间的动画：

```kotlin
// quickstep/src/com/android/launcher3/uioverrides/RecentsViewStateController.kt
```

`NORMAL` 和 `OVERVIEW` 之间的转换包括：

1. 缩放工作区
2. 淡入最近任务视图
3. 显示/隐藏概览操作按钮
4. 调整任务栏状态

### 49.5.7 手势导航流程（Gesture Navigation Flow）

```mermaid
sequenceDiagram
    participant User
    participant NavBar as Navigation Bar
    participant TIS as TouchInteractionService
    participant ASH as AbsSwipeUpHandler
    participant QL as QuickstepLauncher
    participant RV as RecentsView

    User->>NavBar: Swipe up from bottom
    NavBar->>TIS: Gesture detected
    TIS->>ASH: create handler
    ASH->>ASH: Track finger movement

    alt Quick swipe (go home)
        ASH->>QL: goToState(NORMAL)
        QL->>QL: Show home screen
    else Slow swipe (show recents)
        ASH->>QL: goToState(OVERVIEW)
        QL->>RV: Show recents view
        RV->>RV: Layout task cards
    else Hold (app switch)
        ASH->>QL: goToState(QUICK_SWITCH)
        QL->>RV: Show task switcher
    end
```

### 49.5.8 窗口化最近任务：RecentsWindowManager

历史上，概览由一个 `Activity` 承载（回退情况下为 `RecentsActivity`，启动器情况下为 `QuickstepLauncher` 本身）。随着桌面窗口化和连接显示器的发展，Android 17 引入了一种在独立*窗口*中托管概览的方法，而不是在 Activity 中，因此最近任务可以位于辅助显示器上或浮动在桌面上方，而无需拥有自己的任务。宿主是 `RecentsWindowManager`：

```kotlin
// quickstep/src/com/android/quickstep/window/RecentsWindowManager.kt
class RecentsWindowManager
@Inject
constructor(
    @WindowContext private val windowContext: Context,
    private val fallbackWindowInterface: FallbackWindowInterface,
    private val recentsWindowTracker: RecentsWindowTracker,
    wallpaperColorHints: WallpaperColorHints,
    private val systemUiProxy: SystemUiProxy,
    recentsModel: RecentsModel,
    private val screenOnTracker: ScreenOnTracker,
    desktopState: DesktopState,
    displayController: DisplayController,
    @Ui private val uiExecutor: LooperExecutor,
    invariantDeviceProfile: InvariantDeviceProfile,
    lifeCycle: PerDisplayCleanupTask,
    @Named(WINDOW_BLUR_STATE) private val blurState: ListenableRef<Boolean>,
) :
    RecentsWindowContext(windowContext, wallpaperColorHints.hints, invariantDeviceProfile),
    RecentsViewContainer,
    StatefulContainer<RecentsState>,
    ComponentCallbacks {
```

`RecentsWindowManager` 不是使用 `Activity`，而是使用由 `WindowlessWindowManager` 驱动的 `SurfaceControlViewHost` 构建自己的视图树，拥有自己的 `StateManager<RecentsState, RecentsWindowManager>`（独立的 `HIDDEN`/可见状态机，与 `LauncherState` 无关），并实现了 `RecentsViewContainer`，以便第 49.5.4 节中相同的 `RecentsView`/`TaskView` 机制在其中渲染。由于它是一个 `ComponentCallbacks`，它可以针对每个显示器响应自己的配置更改（方向、屏幕尺寸）。

```mermaid
graph TD
    subgraph "Activity-hosted overview"
        QL2[QuickstepLauncher / RecentsActivity]
    end
    subgraph "Window-hosted overview (17)"
        RWM[RecentsWindowManager]
        SCVH["SurfaceControlViewHost (WindowlessWindowManager)"]
        RWRV[FallbackWindowRecentsView]
    end
    RVC[RecentsViewContainer interface]
    RV3[RecentsView / TaskView]

    QL2 -.implements.-> RVC
    RWM -.implements.-> RVC
    RWM --> SCVH
    SCVH --> RWRV
    RWRV --> RV3
    RVC --> RV3
```

使用哪个宿主由 `RecentsWindowFlags`（`quickstep/src/com/android/quickstep/window/RecentsWindowFlags.kt`）控制，其 `enableLauncherOverviewInWindow` 和 `enableFallbackOverviewInWindow` `DesktopExperienceFlag` 包装了 `enable_launcher_overview_in_window` 和 `enable_fallback_overview_in_window` aconfig 标志。每个显示器的 `RecentsWindowManager` 由 `RecentsWindowTracker`（`quickstep/src/com/android/quickstep/window/RecentsWindowTracker.kt`，一个 `ContextTracker`）与第 49.6 节中描述的 `DisplayModel`/`PerDisplayComponent` 机制协同创建和销毁，因此每个具有系统装饰的显示器都可以获得自己的概览窗口。匹配的手势处理程序是 `RecentsWindowSwipeHandler`（`quickstep/src/com/android/quickstep/window/RecentsWindowSwipeHandler.java`），它是 `AbsSwipeUpHandler` 的窗口托管对应项。

### 49.5.9 桌面应用启动转换（Desktop App-Launch Transitions）

当桌面窗口化处于活动状态时，从主屏幕或任务栏启动应用应动画化新窗口进入自由形式桌面位置，而不是全屏。Android 17 添加了一个专用的转换包 `com.android.launcher3.desktop`。`DesktopAppLaunchTransitionManager`（`quickstep/src/com/android/launcher3/desktop/DesktopAppLaunchTransitionManager.kt`）向 SystemUI 注册了一个 `RemoteTransition`，用于自由形式任务打开和窗口限制的"取消最小化"情况：

```kotlin
// quickstep/src/com/android/launcher3/desktop/DesktopAppLaunchTransitionManager.kt
fun registerTransitions() {
    if (!shouldRegisterTransitions()) return
    remoteWindowLimitUnminimizeTransition =
        RemoteTransition(/* ... unminimize runner ... */)
    systemUiProxy.registerRemoteTransition(remoteWindowLimitUnminimizeTransition)
}

private fun shouldRegisterTransitions(): Boolean =
    DesktopModeStatus.canEnterDesktopMode(context)
```

实际动画由 `DesktopAppLaunchTransition`（`quickstep/src/com/android/launcher3/desktop/DesktopAppLaunchTransition.kt`）描述，其 `AppLaunchType` 枚举区分了新的 `LAUNCH` 和 `UNMINIMIZE`，而 `DesktopAppLaunchAnimatorHelper`（`quickstep/src/com/android/launcher3/desktop/DesktopAppLaunchAnimatorHelper.kt`）构建每个窗口的动画器。`QuickstepTransitionManager` 将其接入：在其远程转换路径中，它检查 `isDesktopAppLaunch(...)`，如果为真，则返回 `createDesktopAppLaunchRemoteTransition(...)`，以便在桌面模式下点击主屏幕图标时播放桌面启动动画。整个路径由 `DesktopModeStatus.canEnterDesktopMode()` 和 `desktop_homescreen_icons_applaunch_transitions` 标志控制，因此在手机上，经典的全屏启动动画保持不变。
## 49.6 任务栏（Taskbar）

### 49.6.1 任务栏架构

任务栏（Taskbar）是大屏幕设备（平板电脑、折叠屏设备、桌面模式）上的持久化导航元素。它作为由 `TaskbarActivityContext` 管理的独立窗口存在：

```java
// quickstep/src/com/android/launcher3/taskbar/TaskbarActivityContext.java
public class TaskbarActivityContext extends BaseTaskbarContext {
```

在主显示屏上，任务栏窗口类型为 `TYPE_NAVIGATION_BAR`，使其与导航栏处于同一系统UI层级；在副显示屏（已连接的显示屏）上则使用 `TYPE_NAVIGATION_BAR_PANEL`（`createAllWindowParams()` 通过 `isPrimaryDisplay()` 选择类型）。窗口使用 `FLAG_NOT_FOCUSABLE` 避免从前台应用抢夺输入焦点。

每个显示屏对应一个 `TaskbarActivityContext`。在 Android 17 中，更高级的生命周期（随着显示屏的添加和移除而创建和销毁任务栏）由 `TaskbarManager` 接口及其基于 `DisplayModel` 的实现所拥有；第 49.6.7 节将介绍这种按显示屏管理的架构。

### 49.6.2 任务栏控制器架构

任务栏采用复杂的控制器架构，每个方面由专门的控制器管理：

```mermaid
graph TD
    TAC[TaskbarActivityContext] --> TC[TaskbarControllers]
    TC --> TSC[TaskbarStashController]
    TC --> SHVC[StashedHandleViewController]
    TC --> TDC[TaskbarDragController]
    TC --> TDLC[TaskbarDragLayerController]
    TC --> NBVC[NavbarButtonsViewController]
    TC --> TIC[TaskbarInsetsController]
    TC --> TASC[TaskbarAutohideSuspendController]
    TC --> LTUC[LauncherTaskbarUIController]
    TC --> TDMC[TaskbarDesktopModeController]
    TC --> THTTC[TaskbarHoverToolTipController]
```

关键控制器：

- **`TaskbarStashController`** —— 管理任务栏的隐藏/显示
- **`StashedHandleViewController`** —— 管理隐藏时显示的小把手
- **`NavbarButtonsViewController`** —— 管理返回/主页/最近应用按钮
- **`TaskbarDragController`** —— 处理从任务栏到工作区的拖拽操作
- **`TaskbarInsetsController`** —— 向系统报告边距（Insets）

### 49.6.3 StashedHandleViewController

当任务栏被隐藏（stashed）时，会显示一个小把手（handle），可以通过滑动它来显示任务栏：

```java
// quickstep/src/com/android/launcher3/taskbar/StashedHandleViewController.java
public class StashedHandleViewController
        implements TaskbarControllers.LoggableTaskbarController, NavHandle {

    public static final int ALPHA_INDEX_STASHED = 0;
    public static final int ALPHA_INDEX_HOME_DISABLED = 1;
    public static final int ALPHA_INDEX_ASSISTANT_INVOKED = 2;
    public static final int ALPHA_INDEX_HIDDEN_WHILE_DREAMING = 3;
    public static final int ALPHA_INDEX_NUDGED = 4;
    public static final int ALPHA_INDEX_ALL_SET_TRANSITION = 5;
    private static final int NUM_ALPHA_CHANNELS = 6;
```

隐藏状态下的把手具有多个透明度通道，在不同场景下控制其可见性。把手使用区域采样（region sampling）来使其颜色适应底层内容。

### 49.6.4 不同形态设备上的任务栏

任务栏会根据设备类型进行调整：

| 形态 | 行为 |
|---|---|
| **手机** | 无任务栏；使用手势导航栏 |
| **平板电脑** | 带有应用图标的持久化任务栏 |
| **折叠屏设备** | 展开状态下显示任务栏 |
| **桌面模式** | 功能完整的任务栏，支持溢出（overflow） |
| **已连接显示屏** | 每个显示屏独立的任务栏 |

`TaskbarDesktopModeController`
（`quickstep/src/com/android/launcher3/taskbar/TaskbarDesktopModeController.kt`）
处理桌面特有的行为。它将自己注册为 `DesktopVisibilityController.DesktopVisibilityListener`，并暴露任务栏其他部分读取的按显示屏查询方法：

- `isInDesktopMode(displayId)` 和 `isInDesktopModeAndNotInOverview(displayId)`，
  委托给应用单例 `DesktopVisibilityController`
  （`quickstep/src/com/android/launcher3/statehandlers/DesktopVisibilityController.kt`）
- `shouldShowDesktopTasksInTaskbar(displayId)`，决定是否在任务栏中显示正在运行的桌面任务（在桌面模式或自由形态显示屏上返回 true）
- `onTaskbarCornerRoundingUpdate(...)`，当相邻桌面窗口需要圆角时，对任务栏的圆角半径进行动画处理
- 作为一个 `DisplayController` 监听器，以便在显示配置发生变化时重新评估状态

注意，该控制器是每个 `TaskbarActivityContext` 构造的，因此每个显示屏的任务栏都拥有自己的、作用域限定于该显示屏的桌面模式控制器。

### 49.6.5 任务栏与启动器（Launcher）通信

任务栏通过 `LauncherTaskbarUIController` 与启动器通信：

```java
// quickstep/src/com/android/launcher3/taskbar/LauncherTaskbarUIController.java
```

该控制器同步以下内容：

- 任务栏与启动器之间的图标状态
- 基于启动器状态变化的隐藏/显示状态
- 任务栏与工作区之间的拖拽操作
- 所有应用（All-apps）页面的进度，以实现平滑过渡

### 49.6.6 任务栏图标填充

任务栏图标从与热键（Hotseat）相同的模型中加载。`TaskbarInteractor` 管理数据流：

```kotlin
// quickstep/src/com/android/launcher3/taskbar/TaskbarInteractor.kt
```

正在运行的应用状态会被追踪，并在运行中的应用图标下方以圆点指示器显示，使用 `BubbleTextView.RunningAppState`：

```java
// src/com/android/launcher3/BubbleTextView.java
public enum RunningAppState {
    NOT_RUNNING,
    RUNNING,
    MINIMIZED,
}
```

### 49.6.7 按显示屏管理的任务栏

在手机上，只有一个任务栏（或没有），但桌面窗口化和已连接显示屏意味着设备可以同时显示多个带有系统装饰的显示屏，每个都需要自己的任务栏。Android 17 将任务栏改为按显示屏管理，方法是将管理器拆分为一个接口加一个实现，并赋予实现一个 `DisplayModel`。`TaskbarManager`
（`quickstep/src/com/android/launcher3/taskbar/TaskbarManager.kt`）现在是一个接口，其方法接受一个 `displayId`，例如：

```kotlin
// quickstep/src/com/android/launcher3/taskbar/TaskbarManager.kt
interface TaskbarManager {
    fun getTaskbarForDisplay(displayId: Int): TaskbarActivityContext?
    fun setWallpaperVisible(displayId: Int, isVisible: Boolean)
    fun onSystemUiFlagsChanged(@SystemUiStateFlags systemUiStateFlags: Long, displayId: Int)
    fun getTaskbarInteractor(displayId: Int): TaskbarInteractor?
    // ...
}
```

具体逻辑位于 `TaskbarManagerImpl`
（`quickstep/src/com/android/launcher3/taskbar/TaskbarManagerImpl.java`，通过 `TaskbarManagerImplWrapper` 访问），它持有一个 `DisplayModel<PerDisplayTaskbarResource>`：

```java
// quickstep/src/com/android/launcher3/taskbar/TaskbarManagerImpl.java
private final DisplayModel<PerDisplayTaskbarResource> mResources;
```

每个 `PerDisplayTaskbarResource`
（`quickstep/src/com/android/launcher3/taskbar/PerDisplayTaskbarResource.kt`）
实现 `DisplayModel.DisplayResource`，并拥有一个显示屏的 `TaskbarActivityContext`、其根布局、窗口管理器视图以及一个 `isExternalDisplay` 标志。`DisplayModel`
（`quickstep/src/com/android/quickstep/DisplayModel.kt`）是通用注册表，在显示屏获得系统装饰时创建资源（`onDisplayAddSystemDecorations`），并在 `onDisplayRemoved`/`onDisplayRemoveSystemDecorations` 时销毁资源：

```kotlin
// quickstep/src/com/android/quickstep/DisplayModel.kt
class DisplayModel<RESOURCE_TYPE : DisplayResource>
@AssistedInject
constructor(/* ... */) : DisplayDecorationListener, SafeCloseable {
    override fun onDisplayAddSystemDecorations(displayId: Int) { storeDisplayResource(displayId) }
    override fun onDisplayRemoved(displayId: Int) { deleteDisplayResource(displayId) }
    fun getDisplayResource(displayId: Int): RESOURCE_TYPE? { /* ... */ }
    fun forEach(callback: Consumer<RESOURCE_TYPE>) { /* ... */ }
    interface DisplayResource { fun cleanup(); fun dump(prefix: String, writer: PrintWriter) }
}
```

这种按显示屏管理的模型是共享基础设施。任务栏用它来管理 `PerDisplayTaskbarResource`，正如第 49.5.8 节所示，相同类型的显示屏追踪也支配了按显示屏管理的 `RecentsWindowManager`。Dagger 通过 `PerDisplayComponent`/`PerDisplaySingleton` 作用域
（`quickstep/src/com/android/launcher3/dagger/PerDisplayComponent.kt`）支持它，使得每个显示屏的控制器被注入到作用域于该显示屏的子图中，并在显示屏消失时通过 `PerDisplayCleanupTask` 清理。

```mermaid
graph TD
    TM[TaskbarManager interface] --> TMW[TaskbarManagerImplWrapper]
    TMW --> TMI[TaskbarManagerImpl]
    TMI --> DM["DisplayModel&lt;PerDisplayTaskbarResource&gt;"]
    DM --> R0["PerDisplayTaskbarResource (display 0)"]
    DM --> R1["PerDisplayTaskbarResource (external display)"]
    R0 --> TAC0[TaskbarActivityContext]
    R1 --> TAC1[TaskbarActivityContext]
    TAC0 --> C0[TaskbarControllers]
    TAC1 --> C1[TaskbarControllers]
```

已连接显示屏是否获得自己的任务栏，由 `enable_taskbar_connected_displays`
（`frameworks/base/core/java/android/window/flags/lse_desktop_experience.aconfig`，命名空间 `lse_desktop_experience`）控制；当该标志关闭时，上述按显示屏的路径仍会运行，但只会创建主显示屏的任务栏。

另外两个桌面级任务栏功能完善了整体。当打开的最近应用数量超过任务栏显示容量时，`TaskbarOverflowView`
（`quickstep/src/com/android/launcher3/taskbar/TaskbarOverflowView.java`）会绘制一个溢出项，将多余的图标折叠为一个“芯片”（chip），点击后展开显示。此功能由 `enable_taskbar_overflow`（同一 `lse_desktop_experience` 命名空间）控制。键盘任务切换器是 `KeyboardQuickSwitchController`
（`quickstep/src/com/android/launcher3/taskbar/KeyboardQuickSwitchController.java`，含其 `KeyboardQuickSwitchView` 和 `KeyboardQuickSwitchViewController`），即 Alt+Tab 切换器，用于在最近任务之间循环。其标志 `enable_alt_tab_kqs_flatenning`（通过 `TaskbarDesktopExperienceFlags` 读取）会将切换器扁平化，使应用显示在单个非分组列表中。
## 49.7 搜索集成

### 49.7.1 搜索架构

All Apps 抽屉包含一个具有可插拔架构的集成搜索系统：

```mermaid
graph TD
    subgraph "UI Layer"
        ACL[AppsSearchContainerLayout]
        SRV[SearchRecyclerView]
    end

    subgraph "Controller"
        AASBC[AllAppsSearchBarController]
        STC[SearchTransitionController]
    end

    subgraph "Algorithm"
        SA[SearchAlgorithm Interface]
        DASA[DefaultAppSearchAlgorithm]
        ExtSearch[External Search Provider]
    end

    subgraph "Adapter"
        SAP[SearchAdapterProvider]
        DSAP[DefaultSearchAdapterProvider]
    end

    ACL --> AASBC
    AASBC --> SA
    SA --> DASA
    SA -.-> ExtSearch
    SRV --> SAP
    SAP --> DSAP
```

### 49.7.2 AllAppsSearchBarController

搜索栏控制器管理文本输入和搜索分发：

```java
// src/com/android/launcher3/allapps/search/AllAppsSearchBarController.java
public class AllAppsSearchBarController
        implements TextWatcher, OnEditorActionListener,
        ExtendedEditText.OnBackKeyListener {

    protected SearchAlgorithm<AdapterItem> mSearchAlgorithm;
    protected SearchCallback<AdapterItem> mCallback;
    protected ExtendedEditText mInput;
    protected String mQuery;
```

初始化将控制器连接到搜索算法和用户界面：

```java
public final void initialize(
        SearchAlgorithm<AdapterItem> searchAlgorithm,
        ExtendedEditText input,
        ActivityContext launcher,
        SearchCallback<AdapterItem> callback) {
    mCallback = callback;
    mLauncher = launcher;
    mInput = input;
    mInput.addTextChangedListener(this);
    mInput.setOnEditorActionListener(this);
    mInput.setOnBackKeyListener(this);
    mSearchAlgorithm = searchAlgorithm;
}
```

### 49.7.3 SearchAlgorithm 接口

`SearchAlgorithm` 接口允许不同的搜索实现：

```java
// src/com/android/launcher3/search/SearchAlgorithm.java
public interface SearchAlgorithm<T> {
    void doSearch(String query, SearchCallback<T> callback);
    void cancel(boolean interruptActiveRequests);
}
```

### 49.7.4 DefaultAppSearchAlgorithm

内置搜索执行不区分大小写的标题匹配：

```java
// src/com/android/launcher3/allapps/search/DefaultAppSearchAlgorithm.java
public class DefaultAppSearchAlgorithm implements SearchAlgorithm<AdapterItem> {

    private static final int MAX_RESULTS_COUNT = 5;

    @Override
    public void doSearch(String query, SearchCallback<AdapterItem> callback) {
        mAppState.getModel().enqueueModelUpdateTask(
            (taskController, dataModel, apps) -> {
                ArrayList<AdapterItem> result = getTitleMatchResult(apps.data, query);
                if (mAddNoResultsMessage && result.isEmpty()) {
                    result.add(getEmptyMessageAdapterItem(query));
                }
                mResultHandler.post(() -> callback.onSearchResult(query, result));
            });
    }
```

搜索在模型线程上运行，以安全地访问 `AllAppsList.data`，然后将结果传回主线程。`StringMatcherUtility` 提供匹配逻辑，支持具有词边界感知的子字符串匹配。

### 49.7.5 搜索过渡

当用户输入搜索查询时，`SearchTransitionController` 将 All Apps 视图从字母列表动画过渡到搜索结果：

```java
// src/com/android/launcher3/allapps/SearchTransitionController.java
```

该过渡涉及：

1. 隐藏字母快速滚动条
2. 将 RecyclerView 适配器切换到搜索适配器
3. 将标签指示器动画移出屏幕
4. 调整标题高度

### 49.7.6 外部搜索提供程序

Launcher3 通过 `SearchUiManager` 支持外部搜索：

```java
// src/com/android/launcher3/allapps/SearchUiManager.java
```

OEM 和 Google 搜索可以通过实现 `AllAppsSearchUiDelegate` 接口来提供自定义搜索体验，该接口控制：

- 搜索输入布局
- 搜索结果适配器
- 搜索算法实现

`qsb/` 包提供了工作区上的快速搜索栏集成，这是一个独立的搜索入口点，通常会启动 Google 搜索。

### 49.7.7 应用预测与 AppPredictionService

填充 All Apps 顶部预测行的推荐应用以及 Hotseat 中的预测槽位并非来自 Launcher3。Launcher3 是系统 `AppPredictionService` 的客户端；由单独的应用程序提供预测。

在 Launcher 端，`QuickstepModelDelegate` 通过框架 `AppPredictor` API 为每个界面打开预测会话，并使用 UI 界面字符串进行标记：

**源文件**：`quickstep/src/com/android/launcher3/model/QuickstepModelDelegate.java`

```java
// QuickstepModelDelegate.recreatePredictors()
mAllPredictionAppsState.registerPredictor(mContext,
        new AppPredictionContext.Builder(mContext)
            .setUiSurface("home")          // All Apps prediction row
            .setPredictedTargetCount(mIDP.numDatabaseAllAppsColumns)
            .build(),
        mModel, PredictionUpdateTask::new);
// ... and a second session with setUiSurface("hotseat")
```

每次启动都会作为 `AppTargetEvent` 报告回服务，服务推送最新的 `AppTarget` 列表，Launcher3 通过 `appprediction/PredictionRowView.java`（All Apps）和 hotseat 预测器进行渲染。

这些会话背后的服务可由设备选择。AOSP 在 `packages/apps/OnDeviceAppPrediction` 中附带了一个最小的参考实现，包名为 `com.android.apppredictionservice`。其单个类 `PredictionService` 扩展了 `android.service.appprediction.AppPredictionService`，并注册了 `android.service.appprediction.AppPredictionService` 动作：

**源文件**：`packages/apps/OnDeviceAppPrediction/src/com/android/apppredictionservice/PredictionService.java`

```java
public class PredictionService extends AppPredictionService {
    @Override
    public void onCreatePredictionSession(
            AppPredictionContext context, AppPredictionSessionId sessionId) {
        if (context.getUiSurface().equals("home")
                || context.getUiSurface().equals("overview")) {
            activeLauncherSessions.add(sessionId);
            postPredictionUpdate(sessionId);
        }
    }
}
```

其逻辑故意简单：它保留最近启动的五个应用，首次启动时从默认的日历、图库、地图、电子邮件和浏览器处理程序填充，并在每次 `onAppTargetEvent` 时将应用移至列表顶部。没有设备端模型。生产版本会用 Google 或 OEM 的预测器替换它，该预测器根据使用历史和上下文进行排名。参考应用的存在是为了让预测行在纯 AOSP 镜像中有内容显示；其 `README` 指出该项目不受支持，并计划从清单中移除。

---
## 49.8 文件夹系统（Folder System）

### 49.8.1 文件夹架构（Folder Architecture）

文件夹允许将多个应用图标分组管理。系统涉及三个关键组件：

```mermaid
graph TD
    subgraph "Workspace Representation"
        FI[FolderIcon]
        PB[PreviewBackground]
        PIM[PreviewItemManager]
    end

    subgraph "Open Folder View"
        F[Folder]
        FPV[FolderPagedView]
        FNE[FolderNameEditText]
    end

    subgraph "Data"
        FInfo[FolderInfo]
        FGO[FolderGridOrganizer]
        FNP[FolderNameProvider]
    end

    FI -->|on tap| F
    FI --> PB
    FI --> PIM
    F --> FPV
    F --> FNE
    FI --> FInfo
    FPV --> FGO
    FNP -->|suggests names| FNE
```

### 49.8.2 FolderIcon

`FolderIcon` 是工作区（Workspace）上代表文件夹的视图：

```java
// src/com/android/launcher3/folder/FolderIcon.java
public class FolderIcon extends FrameLayout implements FloatingIconViewCompanion,
        DraggableView, Reorderable, Poppable {

    @Thunk ActivityContext mActivity;
    @Thunk Folder mFolder;
    public FolderInfo mInfo;
    static final int DROP_IN_ANIMATION_DURATION = 400;
    public static final boolean SPRING_LOADING_ENABLED = true;
    private static final int ON_OPEN_DELAY = 800;
```

该图标最多显示 4 个项目的预览（由 `MAX_NUM_ITEMS_IN_PREVIEW` 控制），布局通过 `ClippedFolderIconLayoutRule` 进行裁剪管理：

```java
// src/com/android/launcher3/folder/ClippedFolderIconLayoutRule.java
public static final int MAX_NUM_ITEMS_IN_PREVIEW = 4;
private static final float MAX_RADIUS_DILATION = 0.25f;
public static final float ICON_OVERLAP_FACTOR = 1 + (MAX_RADIUS_DILATION / 2f); // 1.125
```

当某个项目被拖拽到 `FolderIcon` 上时，弹簧加载（spring loading）会使文件夹在 800ms 延迟（`ON_OPEN_DELAY`）后打开。

### 49.8.3 FolderInfo：数据模型（Data Model）

`FolderInfo` 保存文件夹的内容：

```java
// src/com/android/launcher3/model/data/FolderInfo.java
public class FolderInfo extends CollectionInfo {
    public FolderNameInfos suggestedFolderNames;
    private final ArrayList<ItemInfo> contents = new ArrayList<>();
    // ... accessed through getContents()
```

`contents` 列表是私有的，通过 `getContents()` 访问；`suggestedFolderNames` 是一个 `FolderNameInfos`（可包含多个排序后的标签候选项），而非单纯的 `CharSequence`。`willAcceptItemType` 静态方法决定哪些项目类型可以放入文件夹：

```java
public static boolean willAcceptItemType(int itemType) {
    return itemType == ITEM_TYPE_APPLICATION
            || itemType == ITEM_TYPE_DEEP_SHORTCUT
            || itemType == ITEM_TYPE_APP_GROUP;
}
```

### 49.8.4 Folder：打开的视图（Open View）

`Folder` 是一个 `AbstractFloatingView`，当点击文件夹图标时显示：

```java
// src/com/android/launcher3/folder/Folder.java
public class Folder extends AbstractFloatingView implements
        ClipPathView, DragSource, DragListener {
```

`Folder` 视图通过 `@IntDef` 跟踪自身的打开/关闭生命周期，共有三种状态（此处没有区分“文件夹类型”的概念）：

```java
// src/com/android/launcher3/folder/Folder.java
public static final int STATE_CLOSED = 0;
public static final int STATE_ANIMATING = 1;
public static final int STATE_OPEN = 2;

@IntDef({STATE_CLOSED, STATE_ANIMATING, STATE_OPEN})
public @interface FolderState {}
```

文件夹视图包含：
- `FolderPagedView`：用于翻页显示项目
- `FolderNameEditText`：用于编辑文件夹名称
- 多页文件夹的页码指示器
- 支持拖拽在文件夹内重新排序项目

### 49.8.5 FolderPagedView

`FolderPagedView` 继承自 `PagedView`，以网格形式显示文件夹内容：

```java
// src/com/android/launcher3/folder/FolderPagedView.java
public class FolderPagedView extends PagedView<PageIndicatorDots>
        implements ClipPathView {

    private static final int REORDER_ANIMATION_DURATION = 230;
    private static final int START_VIEW_REORDER_DELAY = 30;
    private static final float VIEW_REORDER_DELAY_FACTOR = 0.9f;

    private final FolderGridOrganizer mOrganizer;
    private int mGridCountX;
    private int mGridCountY;
```

文件夹中的每一页都是一个 `CellLayout`，其网格尺寸由文件夹决定（通常为 3x4 或 4x4，取决于设备配置）。

### 49.8.6 FolderGridOrganizer

`FolderGridOrganizer` 根据排名（rank）管理项目位置：

```java
// src/com/android/launcher3/folder/FolderGridOrganizer.java
public class FolderGridOrganizer {
    private final int mMaxCountX;
    private final int mMaxCountY;
    private final int mMaxItemsPerPage;
    private int mNumItemsInFolder;
    private int mCountX;
    private int mCountY;

    public static FolderGridOrganizer createFolderGridOrganizer(DeviceProfile profile) {
        return new FolderGridOrganizer(
                profile.getFolderProfile().getNumColumns(),
                profile.getFolderProfile().getNumRows()
        );
    }
```

该管理器根据内容数量动态调整网格大小：
- 1 个项目：1×1 网格
- 2-3 个项目：2×2 网格
- 4 个及以上项目：完整网格尺寸

### 49.8.7 自动整理与文件夹命名（Auto-Organize and Folder Naming）

当项目被拖拽到一起创建文件夹时，系统会使用 `FolderNameProvider` 自动建议文件夹名称：

```java
// src/com/android/launcher3/folder/FolderNameProvider.java
public class FolderNameProvider {
    public static final int SUGGEST_MAX = 4;

    @Inject
    public FolderNameProvider() {
        Preconditions.assertWorkerThread();
    }
```

命名算法检查文件夹中的应用，尝试找到共同类别。它使用模型中的信息，最多可提供 4 个名称建议。`FolderNameSuggestionLoader` 负责异步协调加载建议：

```kotlin
// src/com/android/launcher3/folder/FolderNameSuggestionLoader.kt
```

### 49.8.8 文件夹打开/关闭动画

文件夹打开动画由 `FolderAnimationManager` 管理：

```java
// src/com/android/launcher3/folder/FolderAnimationManager.java
```

动画包括：
1. **预览到文件夹（Preview-to-folder）**——小型预览图标放大至完整文件夹
2. **背景展开（Background reveal）**——文件夹背景圆形逐渐扩大
3. **内容淡入（Content fade-in）**——文件夹项目以错开方式淡入
4. **遮罩变暗（Scrim darkening）**——文件夹背后的背景变暗

弹簧动画（`FolderSpringAnimatorSet`）提供弹力、自然的感受：

```kotlin
// src/com/android/launcher3/folder/FolderSpringAnimatorSet.kt
```

关闭动画逆向执行这些步骤。`FolderOpenCloseAnimationListener` 处理动画生命周期事件的回调。

### 49.8.9 通过拖拽创建文件夹

当用户将某个图标拖拽到工作区上的另一个图标上时，即创建文件夹：

```mermaid
sequenceDiagram
    participant User
    participant WS as Workspace
    participant CL as CellLayout
    participant L as Launcher
    participant MW as ModelWriter
    participant FI as FolderIcon

    User->>WS: Drag icon A over icon B
    WS->>CL: Detect overlap
    CL->>WS: Report merge candidate
    WS->>L: createFolder(itemA, itemB, cell)
    L->>MW: addToFolder(folderInfo)
    MW->>MW: Write to database
    L->>FI: Create FolderIcon
    FI->>FI: Animate preview
    WS->>WS: Replace icons with FolderIcon
```

---
## 49.9 主题化（Theming）

### 49.9.1 ThemeManager

`ThemeManager` 是一个 Dagger 单例，负责集中管理图标主题化：

```kotlin
// src/com/android/launcher3/graphics/ThemeManager.kt
@LauncherAppSingleton
class ThemeManager
@Inject
constructor(
    @ApplicationContext private val context: Context,
    @Ui private val uiExecutor: LooperExecutor,
    private val prefs: LauncherPrefs,
    private val themePreference: ThemePreference,
    @Named(ICON_FACTORY_DAGGER_KEY)
    private val iconThemeFactories: Map<String, IconThemeFactory>,
    @Ui mainExecutor: LooperExecutor,
    lifecycle: DaggerSingletonTracker,
) {
    private val _iconShapeData = MutableListenableRef(IconShape.EMPTY)
    val iconShapeData: ListenableRef<IconShape> = _iconShapeData.asListenable()
    var iconState = parseIconState(null)
```

`ThemeManager` 管理以下内容：

- **图标形状（Icon shape）**——自适应图标遮罩形状（圆形、圆角方形等）
- **图标主题（Icon theme）**——单色/主题化图标渲染
- **文件夹形状（Folder shape）**——文件夹背景使用的形状
- **主题控制器（Theme controller）**——协调图标重新着色

### 49.9.2 动态颜色（Material You）

Launcher3 集成了 Android 的 Material You 动态颜色系统。颜色流水线从壁纸中提取颜色，并将其应用于整个界面。

`WallpaperThemeManager` 在 `Launcher.onCreate()` 中初始化：

```java
// src/com/android/launcher3/Launcher.java
mWallpaperThemeManager = new WallpaperThemeManager(this);
```

壁纸颜色在系统中流动：

```mermaid
graph LR
    WP[Wallpaper] -->|color extraction| WCE[WallpaperColors]
    WCE -->|to system| DCS[Dynamic Color Scheme]
    DCS -->|themed attrs| LA[Launcher Activity]
    LA -->|apply| WS[Workspace Scrim]
    LA -->|apply| AA[AllApps Background]
    LA -->|apply| TB[Taskbar Background]
    DCS -->|icon tinting| IC[Icon Cache]
    IC -->|mono icons| BTV[BubbleTextView]
```

### 49.9.3 主题化图标

当启用主题化图标时，`ThemeManager` 应用单色图标渲染：

```kotlin
// src/com/android/launcher3/graphics/ThemeManager.kt
@Deprecated("Use [ThemePreference] instead")
var isMonoThemeEnabled
    set(value) = themePreference.setValue(if (value) MONO_THEME_VALUE else null)
    get() = MONO_THEME_VALUE == themePreference.value
```

主题化图标流水线：

1. 检查应用是否在其 `AdaptiveIconDrawable` 中提供了单色图标
2. 如果存在，提取单色层
3. 使用壁纸派生的调色板颜色进行着色
4. 将主题化版本缓存到图标数据库中

未提供单色层的应用将获得回退处理（全彩图标可能会被去饱和度或叠加处理）。

### 49.9.4 图标形状

图标形状通过 `ShapeDelegate` 定义，并从系统叠加层加载：

```kotlin
// src/com/android/launcher3/graphics/ShapeDelegate.kt
```

`ShapesProvider` 加载可用的形状：

```kotlin
// src/com/android/launcher3/shapes/ShapesProvider.kt
```

支持的形状包括圆形、圆角方形、圆角矩形、水滴形以及基于 SVG 的自定义路径。图标形状影响：

- 应用图标裁剪
- 文件夹图标背景
- 小组件圆角半径
- 通知点定位

### 49.9.5 遮罩与背景处理

遮罩视图（Scrim views）提供视觉背景处理：

```java
// src/com/android/launcher3/graphics/Scrim.java
// src/com/android/launcher3/graphics/SysUiScrim.java
```

`SysUiScrim` 管理系统栏上的渐变遮罩，而全应用遮罩则在抽屉打开时提供深色覆盖层。

`PillColorProvider` 为胶囊形 UI 元素生成颜色：

```kotlin
// src/com/android/launcher3/PillColorProvider.kt
```

### 49.9.6 基于壁纸的颜色

`LocalColorExtractor` 从每个小组件背后的壁纸中提取颜色：

```java
// src/com/android/launcher3/widget/LocalColorExtractor.java
```

这使得小组件能够根据其覆盖的壁纸区域调整外观，在主屏幕上提供一致的视觉体验。

### 49.9.7 暗模式支持

Launcher3 通过 `CONFIG_UI_MODE` 响应系统暗模式变化：

```java
// src/com/android/launcher3/Launcher.java (imports)
import static android.content.pm.ActivityInfo.CONFIG_UI_MODE;
```

暗模式影响：

- 工作区页面指示器
- 全应用抽屉背景和文字颜色
- 文件夹背景
- 小组件背景色调
- 遮罩颜色和透明度
- 任务栏外观

`Themes` 工具类提供了读取主题化属性的辅助方法：

```java
// src/com/android/launcher3/util/Themes.java
```

---
## 49.10 动手实践：自定义启动器网格

本节将引导您修改 Launcher3 的网格配置，以创建自定义布局。我们将把默认的手机网格从 4x5 改为 6x5，并相应调整图标尺寸。

### 49.10.1 理解网格系统

网格在两个文件中定义：

1. **`res/xml/device_profiles.xml`** —— 声明包含行/列数的网格选项
2. **`InvariantDeviceProfile.java`** —— 解析并选择合适的网格

XML 定义的网格选项如下所示：

```xml
<!-- res/xml/device_profiles.xml -->
<grid-option
    launcher:name="4_by_4"
    launcher:numRows="4"
    launcher:numColumns="4"
    launcher:numFolderRows="3"
    launcher:numFolderColumns="4"
    launcher:numHotseatIcons="4"
    launcher:dbFile="launcher_4_by_4.db"
    launcher:defaultLayoutId="@xml/default_workspace_4x4"
    launcher:deviceCategory="phone" >

    <display-option
        launcher:name="Super Short Stubby"
        launcher:minWidthDps="255"
        launcher:minHeightDps="300"
        launcher:iconImageSize="48"
        launcher:iconTextSize="13.0"
        launcher:allAppsBorderSpace="16"
        launcher:allAppsCellHeight="104"
        launcher:canBeDefault="true" />
```

### 49.10.2 第 1 步：添加新的网格选项

在 `res/xml/device_profiles.xml` 中添加一个新的 `grid-option` 条目：

```xml
<grid-option
    launcher:name="6_by_5_custom"
    launcher:numRows="5"
    launcher:numColumns="6"
    launcher:numFolderRows="3"
    launcher:numFolderColumns="4"
    launcher:numHotseatIcons="6"
    launcher:dbFile="launcher_6_by_5_custom.db"
    launcher:defaultLayoutId="@xml/default_workspace_6x5"
    launcher:deviceCategory="phone" >

    <display-option
        launcher:name="Custom Dense Grid"
        launcher:minWidthDps="300"
        launcher:minHeightDps="500"
        launcher:iconImageSize="40"
        launcher:iconTextSize="11.0"
        launcher:allAppsBorderSpace="12"
        launcher:allAppsCellHeight="88"
        launcher:canBeDefault="true" />
</grid-option>
```

关键参数：

- `numRows="5"` 和 `numColumns="6"` —— 定义 6x5 网格
- `iconImageSize="40"` —— 更小的图标（默认是 48dp）
- `iconTextSize="11.0"` —— 更小的文字以容纳更多列
- `numHotseatIcons="6"` —— 与列数一致
- `allAppsCellHeight="88"` —— 紧凑的应用抽屉单元格

### 49.10.3 第 2 步：创建默认布局

创建 `res/xml/default_workspace_6x5.xml`，包含主屏幕的初始内容：

```xml
<?xml version="1.0" encoding="utf-8"?>
<favorites
    xmlns:launcher="http://schemas.android.com/apk/res-auto"
    xmlns:android="http://schemas.android.com/apk/res/android">

    <!-- First row: favorite apps -->
    <favorite
        launcher:packageName="com.android.dialer"
        launcher:className="com.android.dialer.main.impl.MainActivity"
        launcher:container="-101"
        launcher:screen="0"
        launcher:x="0"
        launcher:y="0" />

    <favorite
        launcher:packageName="com.android.contacts"
        launcher:className="com.android.contacts.activities.PeopleActivity"
        launcher:container="-101"
        launcher:screen="0"
        launcher:x="1"
        launcher:y="0" />

    <!-- Hotseat items -->
    <favorite
        launcher:packageName="com.android.messaging"
        launcher:className="com.android.messaging.ui.conversationlist.ConversationListActivity"
        launcher:container="-101"
        launcher:screen="0"
        launcher:x="2"
        launcher:y="0" />
</favorites>
```

### 49.10.4 第 3 步：更新网格选择逻辑

在 `InvariantDeviceProfile.java` 中，网格选择使用了 `GRID_NAME` 偏好设置。要在开发过程中强制使用自定义网格，可临时修改初始化代码：

相关文件为：
```
src/com/android/launcher3/InvariantDeviceProfile.java
```

IDP 通过以下代码读取网格偏好：

```java
// InvariantDeviceProfile initialization
LauncherPrefs prefs = ...;
String gridName = prefs.get(GRID_NAME);
```

您可以通过启动器设置 UI 将网格名称设置为 `"6_by_5_custom"`，或在调试版本中直接写入偏好：

```java
// In a test or debug setup:
LauncherPrefs.getPrefs(context)
    .edit()
    .putString("idp_grid_name", "6_by_5_custom")
    .apply();
```

### 49.10.5 第 4 步：调整响应式规格

对于更密集的网格，创建或修改响应式规格 XML 文件。工作区单元格规格控制每个单元格占用的空间：

创建 `res/xml/spec_workspace_6_by_5_custom.xml`：

```xml
<?xml version="1.0" encoding="utf-8"?>
<responsive-specs>
    <workspace-spec>
        <cell-size
            launcher:maxAvailableSize="600"
            launcher:iconSize="40dp"
            launcher:iconTextSize="11sp"
            launcher:iconDrawablePadding="4dp" />
        <cell-size
            launcher:maxAvailableSize="1200"
            launcher:iconSize="44dp"
            launcher:iconTextSize="12sp"
            launcher:iconDrawablePadding="5dp" />
    </workspace-spec>
</responsive-specs>
```

### 49.10.6 第 5 步：构建并测试

构建修改后的启动器：

```bash
# From AOSP root
source build/envsetup.sh
lunch <target>
m Launcher3
```

要在模拟器上测试，推送 APK：

```bash
adb install -r out/target/product/<device>/system/priv-app/Launcher3/Launcher3.apk
adb shell am force-stop com.android.launcher3
```

### 49.10.7 第 6 步：验证网格指标

在设备上启动设置应用，导航到启动器设置，然后选择自定义网格。或者使用自定义界面：

1. 长按主屏幕进入编辑模式
2. 工作区应显示 6 列网格
3. 确认图标变小但仍可读
4. 检查热座是否显示 6 个插槽
5. 打开文件夹并验证 4x3 的文件夹网格

### 49.10.8 理解网格计算

当选择某个网格选项时，`InvariantDeviceProfile` 通过在定义的显示选项之间进行插值来计算设备配置文件：

```java
// InvariantDeviceProfile.java
private static final float KNEARESTNEIGHBOR = 3;
private static final float WEIGHT_POWER = 5;
private static final float WEIGHT_EFFICIENT = 100000f;
```

算法：

1. 找到 `K` 个最近的显示选项（按屏幕尺寸距离）
2. 对每个选项赋予权重，与距离的 `WEIGHT_POWER` 次方成反比
3. 在选项之间插值图标大小、文字大小和间距

这确保了同一个网格选项在不同屏幕尺寸之间平滑缩放。

### 49.10.9 进阶：添加双面板网格

对于可折叠设备，您可以定义一个双面板网格选项，分别为竖屏和横屏配置。有四个尺寸索引，定义在 `DeviceTypedMap` 中（`InvariantDeviceProfile.java` 仅导入它们）：

```kotlin
// src/com/android/launcher3/deviceprofile/parser/DeviceTypedMap.kt
const val INDEX_DEFAULT: Int = 0             // Portrait
const val INDEX_LANDSCAPE: Int = 1           // Landscape
const val INDEX_TWO_PANEL_PORTRAIT: Int = 2  // Two-panel portrait
const val INDEX_TWO_PANEL_LANDSCAPE: Int = 3 // Two-panel landscape
```

边界间距、单元格高度和其他维度可以针对每个索引独立指定，从而对每种配置下的布局进行精细控制。

### 49.10.10 关键文件参考

对于网格自定义练习，以下是关键文件：

| 文件 | 用途 |
|---|---|
| `res/xml/device_profiles.xml` | 网格选项定义 |
| `src/.../InvariantDeviceProfile.java` | 网格选择与插值 |
| `src/.../DeviceProfile.java` | 运行时布局计算 |
| `src/.../CellLayout.java` | 网格单元格渲染 |
| `src/.../Workspace.java` | 页面级网格管理 |
| `src/.../Hotseat.java` | 底部行网格 |
| `res/xml/default_workspace_*.xml` | 默认工作区布局 |
| `src/.../responsive/*.kt` | 响应式规格系统 |

---
## 总结

本章探讨了 AOSP 中的 Launcher3 代码库，涵盖以下内容：

- **架构**（第 49.1 节）：`LauncherModel`（在 `MODEL_EXECUTOR` 上加载数据）与以 `Launcher` 为根节点的视图层级之间的模型-视图分离。`StateManager` 驱动 NORMAL、ALL_APPS、SPRING_LOADED 和 OVERVIEW 等状态之间的动画切换。Dagger 依赖注入管理单例图。

- **应用图标与网格**（第 49.2 节）：`ItemInfo` 层级结构表示所有启动器项目。`CellLayout` 提供网格容器，`BubbleTextView` 渲染图标，`DeviceProfile`/`InvariantDeviceProfile` 系统通过 XML 定义的网格选项和响应式规格适应不同屏幕尺寸。

- **小组件系统**（第 49.3 节）：`LauncherWidgetHolder` 封装 `AppWidgetHost` 以实现生命周期感知的小组件管理。小组件选择器现在是一个独立的 Jetpack Compose Activity（`WidgetPickerActivity` + `modules/widgetpicker/` 目录），由 `WidgetPickerDataProvider`/`WidgetPickerData` 支持，取代了旧的 `WidgetsFullSheet`/`WidgetsListAdapter`/`WidgetCell` 视图。固定流程仍通过 `PendingItemDragHelper`、绑定、配置和调整大小来运行选取的小组件。

- **拖放**（第 49.4 节）：`DragController` 管理拖放生命周期，`DragView` 提供视觉反馈，`DragLayer` 作为拦截层。`SpringLoadedDragController` 处理延迟页面切换。拖放目标包括 `Workspace`、`Folder`、`Hotseat` 和 `DeleteDropTarget`。

- **最近任务集成**（第 49.5 节）：`QuickstepLauncher` 扩展 `Launcher` 作为最近任务提供者。`OverviewCommandHelper` 处理命令，`RecentsView` 显示任务卡片，`TaskView` 渲染单个任务。手势导航通过 `TouchInteractionService` 流转。

- **任务栏**（第 49.6 节）：`TaskbarActivityContext` 管理大屏上任务栏的独立窗口。多个控制器处理收起、拖放、桌面模式和外观。`StashedHandleViewController` 在任务栏隐藏时显示手柄。

- **搜索集成**（第 49.7 节）：`AllAppsSearchBarController` 将查询分发到 `SearchAlgorithm` 实现。`DefaultAppSearchAlgorithm` 在模型线程上执行标题匹配。外部提供者可以替换搜索实现。

- **文件夹系统**（第 49.8 节）：`FolderIcon` 以 4 项预览形式表示工作区上的文件夹。`Folder` 是展开视图，包含 `FolderPagedView` 以支持分页内容。`FolderNameProvider` 根据应用类别建议名称。弹簧动画提供自然的文件夹打开/关闭过渡。

- **主题**（第 49.9 节）：`ThemeManager` 集中管理图标形状和主题。Material You 集成提取壁纸颜色以实现动态主题。主题图标使用调色板着色的单色图层。`LocalColorExtractor` 使小组件背景适应壁纸。

- **网格自定义**（第 49.10 节）：一个动手练习，通过修改 `device_profiles.xml`、创建默认布局以及调整响应式规格来添加自定义 6x5 网格。

### 关键源路径

所有路径均相对于 `packages/apps/Launcher3/`：

| 组件 | 路径 |
|---|---|
| Launcher activity | `src/com/android/launcher3/Launcher.java` |
| Workspace | `src/com/android/launcher3/Workspace.java` |
| CellLayout | `src/com/android/launcher3/CellLayout.java` |
| BubbleTextView | `src/com/android/launcher3/BubbleTextView.java` |
| Hotseat | `src/com/android/launcher3/Hotseat.java` |
| LauncherModel | `src/com/android/launcher3/LauncherModel.kt` |
| LauncherAppState | `src/com/android/launcher3/LauncherAppState.kt` |
| InvariantDeviceProfile | `src/com/android/launcher3/InvariantDeviceProfile.java` |
| DeviceProfile | `src/com/android/launcher3/DeviceProfile.java` |
| LauncherState | `src/com/android/launcher3/LauncherState.java` |
| StateManager | `src/com/android/launcher3/statemanager/StateManager.java` |
| DragController | `src/com/android/launcher3/dragndrop/DragController.java` |
| DragLayer | `src/com/android/launcher3/dragndrop/DragLayer.java` |
| DragView | `src/com/android/launcher3/dragndrop/DragView.java` |
| SpringLoadedDragController | `src/com/android/launcher3/dragndrop/SpringLoadedDragController.kt` |
| FolderIcon | `src/com/android/launcher3/folder/FolderIcon.java` |
| Folder | `src/com/android/launcher3/folder/Folder.java` |
| FolderPagedView | `src/com/android/launcher3/folder/FolderPagedView.java` |
| FolderGridOrganizer | `src/com/android/launcher3/folder/FolderGridOrganizer.java` |
| FolderNameProvider | `src/com/android/launcher3/folder/FolderNameProvider.java` |
| LauncherWidgetHolder | `src/com/android/launcher3/widget/LauncherWidgetHolder.java` |
| LauncherAppWidgetHost | `src/com/android/launcher3/widget/LauncherAppWidgetHost.java` |
| WidgetPickerActivity | `src/com/android/launcher3/widgetpicker/WidgetPickerActivity.kt` |
| WidgetPickerComposeWrapper | `src/com/android/launcher3/widgetpicker/WidgetPickerComposeWrapper.kt` |
| QuickstepWidgetPickerActivity | `quickstep/src/com/android/launcher3/QuickstepWidgetPickerActivity.kt` |
| Widget catalogs (Compose) | `modules/widgetpicker/src/com/android/launcher3/widgetpicker/ui/` |
| WidgetPickerDataProvider | `src/com/android/launcher3/widget/picker/model/WidgetPickerDataProvider.kt` |
| ThemeManager | `src/com/android/launcher3/graphics/ThemeManager.kt` |
| AllAppsContainer | `src/com/android/launcher3/allapps/ActivityAllAppsContainerView.java` |
| AlphabeticalAppsList | `src/com/android/launcher3/allapps/AlphabeticalAppsList.java` |
| SearchBarController | `src/com/android/launcher3/allapps/search/AllAppsSearchBarController.java` |
| DefaultSearch | `src/com/android/launcher3/allapps/search/DefaultAppSearchAlgorithm.java` |
| ItemInfo | `src/com/android/launcher3/model/data/ItemInfo.java` |
| WorkspaceItemInfo | `src/com/android/launcher3/model/data/WorkspaceItemInfo.java` |
| Grid profiles | `res/xml/device_profiles.xml` |
| QuickstepLauncher | `quickstep/src/com/android/launcher3/uioverrides/QuickstepLauncher.java` |
| RecentsView | `quickstep/src/com/android/quickstep/views/RecentsView.java` |
| TaskView | `quickstep/src/com/android/quickstep/views/TaskView.kt` |
| OverviewCommandHelper | `quickstep/src/com/android/quickstep/OverviewCommandHelper.kt` |
| TaskbarActivityContext | `quickstep/src/com/android/launcher3/taskbar/TaskbarActivityContext.java` |
| StashedHandleVC | `quickstep/src/com/android/launcher3/taskbar/StashedHandleViewController.java` |
| TaskbarManager (interface) | `quickstep/src/com/android/launcher3/taskbar/TaskbarManager.kt` |
| TaskbarManagerImpl | `quickstep/src/com/android/launcher3/taskbar/TaskbarManagerImpl.java` |
| PerDisplayTaskbarResource | `quickstep/src/com/android/launcher3/taskbar/PerDisplayTaskbarResource.kt` |
| TaskbarDesktopModeController | `quickstep/src/com/android/launcher3/taskbar/TaskbarDesktopModeController.kt` |
| DisplayModel | `quickstep/src/com/android/quickstep/DisplayModel.kt` |
| RecentsWindowManager | `quickstep/src/com/android/quickstep/window/RecentsWindowManager.kt` |
| RecentsWindowFlags | `quickstep/src/com/android/quickstep/window/RecentsWindowFlags.kt` |
| DesktopAppLaunchTransitionManager | `quickstep/src/com/android/launcher3/desktop/DesktopAppLaunchTransitionManager.kt` |
| DesktopRecentsTransitionController | `quickstep/src/com/android/launcher3/desktop/DesktopRecentsTransitionController.kt` |