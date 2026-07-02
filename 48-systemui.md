# 第 48 章：SystemUI

SystemUI 是负责当前聚焦应用之外屏幕上几乎所有可见内容的 Android 进程。它绘制状态栏、通知抽屉、快捷设置、锁屏、导航栏、音量对话框、电源菜单、截屏体验以及最近应用浮层。它位于一个独立的 APK 中，以持久性系统服务的形式运行在 UID `android.uid.systemui` 下，除非框架通过 `RescueParty` 自动重启，否则无法被杀死。

SystemUI 是 AOSP 中最大的单个包之一。其源代码目录位于 `frameworks/base/packages/SystemUI/src/com/android/systemui/`，包含 180 多个子包，覆盖从 `accessibility` 到 `wmshell` 的各个领域。该代码库正在经历一场持续多年的迁移：传统单类上帝对象正被分层架构（数据仓库 -> 领域交互器 -> UI 视图模型，大体呈 MVVM/MVI 形态）所取代，并采用 Dagger 依赖注入、Kotlin 协程和 Jetpack Compose。

Android 17 比之前的任何版本都更进一步推动了这一迁移。本章重点介绍两个结构性变化：

- **Scene 框架（"flexiglass"）** —— 一个 Compose `SceneTransitionLayout`，它用声明式 *scenes*（Lockscreen、Shade、QuickSettings、Gone）和 *overlays*（Bouncer、NotificationsShade、QuickSettingsShade）取代了手写的 `NotificationPanelViewController` / `CentralSurfacesImpl` 滑动与状态机制。该功能受 `SceneContainerFlag` 控制。
- **`pods/` 模块化** —— SystemUI 包内新增了一个顶级 `pods/` 目录，将独立的功能模块（scene、shade、qs、statusbar、notifications、brightness、user 等）提取为可独立构建的 Soong 模块。移入 `pods/` 的代码保留其 `com.android.systemui.*` 包名，因此像 `Scenes` 这样的类可以从 `src/` 移动到 `pods/scene/src/api/` 而无需更改其完全限定名。

本章将详细考察每个主要子系统，从进程启动到每个可见表面跟踪代码，并将 Android 17 的变化逐一融入各节。
## 48.1  SystemUI架构

### 48.1.1  进程启动

SystemUI在其清单文件中声明了`android:sharedUserId="android.uid.systemui"`和`coreApp="true"`：

```xml
<!-- frameworks/base/packages/SystemUI/AndroidManifest.xml -->
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.android.systemui"
    android:sharedUserId="android.uid.systemui"
    coreApp="true">
```

当`system_server`调用`IStatusBarService.registerStatusBar()`时进程启动。入口点是`SystemUIService`，一个普通的Android `Service`：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/SystemUIService.java
public class SystemUIService extends Service {
    @Inject
    public SystemUIService(
            @Main Handler mainHandler,
            DumpHandler dumpHandler,
            BroadcastDispatcher broadcastDispatcher,
            LogBufferEulogizer logBufferEulogizer,
            LogBufferFreezer logBufferFreezer,
            BatteryStateNotifier batteryStateNotifier,
            UncaughtExceptionPreHandlerManager uncaughtExceptionPreHandlerManager) {
        // ...
    }

    @Override
    public void onCreate() {
        super.onCreate();
        // Start all of SystemUI
        ((SystemUIApplication) getApplication()).startSystemUserServicesIfNeeded();
        // ...
    }
}
```

`Application`的子类是`SystemUIApplicationImpl`。其`onCreate`初始化Dagger图形并注册`BOOT_COMPLETED`广播：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/application/impl/
//   SystemUIApplicationImpl.java
public class SystemUIApplicationImpl extends SystemUIApplication
        implements ApplicationContextInitializer, HasWMComponent {

    @Override
    public void onCreate() {
        super.onCreate();
        TimingsTraceLog log = new TimingsTraceLog("SystemUIBootTiming",
                Trace.TRACE_TAG_APP);
        log.traceBegin("DependencyInjection");
        mInitializer = mContextAvailableCallback.onContextAvailable(this);
        mSysUIComponent = mInitializer.getSysUIComponent();
        mBootCompleteCache = mSysUIComponent.provideBootCacheImpl();
        log.traceEnd();
        // ...
    }
}
```

### 48.1.2  Dagger依赖注入

SystemUI使用三级Dagger组件层次结构：

```mermaid
graph TD
    A["GlobalRootComponent<br/>(process-scoped)"] --> B["SysUIComponent<br/>(@SysUISingleton)"]
    A --> C["WMComponent<br/>(Window Manager Shell)"]
    B --> D["KeyguardBouncerComponent"]
    B --> E["DozeComponent"]
    B --> F["ComplicationComponent"]
    B --> G["HomeStatusBarComponent"]
    B --> H["SystemUIDisplaySubcomponent"]
```

**GlobalRootComponent**是顶层组件。它绑定到应用的`Context`并暴露`SysUIComponent.Builder`：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/
//   GlobalRootComponent.java
public interface GlobalRootComponent {
    interface Builder {
        @BindsInstance Builder context(Context context);
        @BindsInstance Builder instrumentationTest(@InstrumentationTest boolean test);
        GlobalRootComponent build();
    }

    WMComponent.Builder getWMComponentBuilder();
    SysUIComponent.Builder getSysUIComponent();
    InitializationChecker getInitializationChecker();
    @Main Looper getMainLooper();
}
```

**SysUIComponent**是主要的子组件，大部分SystemUI单例存在于其中。它安装了大量Dagger模块：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/
//   SysUIComponent.java
@SysUISingleton
@Subcomponent(modules = {
        DefaultComponentBinder.class,
        DependencyProvider.class,
        MultiUserUtilsModule.class,
        NotificationInsetsModule.class,
        QsFrameTranslateModule.class,
        ReferenceSystemUIModule.class,
        StartControlsStartableModule.class,
        StartBinderLoggerModule.class,
        SystemUIModule.class,
        SystemUICoreStartableModule.class,
        WallpaperModule.class})
public interface SysUIComponent {
    // ...
    Map<Class<?>, Provider<CoreStartable>> getStartables();
    @PerUser Map<Class<?>, Provider<CoreStartable>> getPerUserStartables();
}
```

构建器接收来自WMComponent的shell接口，例如`Pip`、`SplitScreen`、`Bubbles`和`ShellTransitions`。SystemUI通过这种方式与窗口管理器shell进程集成。

**SystemUIInitializer**编排Dagger图形的构建：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/SystemUIInitializer.java
public abstract class SystemUIInitializer {
    public void init(boolean fromTest) throws ExecutionException, InterruptedException {
        mRootComponent = getGlobalRootComponentBuilder()
                .context(mContext)
                .instrumentationTest(fromTest)
                .build();

        // Stand up WMComponent
        setupWmComponent(mContext);

        // Build SysUI, injecting Shell interfaces
        SysUIComponent.Builder builder = mRootComponent.getSysUIComponent();
        builder = prepareSysUIComponentBuilder(builder, mWMComponent)
                .setShell(mWMComponent.getShell())
                .setPip(mWMComponent.getPip())
                .setSplitScreen(mWMComponent.getSplitScreen())
                // ... more shell bindings
                ;
        mSysUIComponent = builder.build();

        Dependency dependency = mSysUIComponent.createDependency();
        dependency.start();
    }
}
```

### 48.1.3  核心可启动组件（CoreStartable）——服务生命周期

每个主要的SystemUI功能都作为`CoreStartable`实现。该接口定义了应用驱动的生命周期：

```
CoreStartable
  +-- start()          // Called once, in topological order
  +-- onBootCompleted()
  +-- isDumpCritical() // Included in bugreport CRITICAL section?
  +-- dump()           // For `adb shell dumpsys`
```

CoreStartables通过多重绑定在Dagger模块中注册：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/
//   SystemUICoreStartableModule.kt
@Module
abstract class SystemUICoreStartableModule {
    @Binds @IntoMap @ClassKey(KeyguardViewMediator::class)
    abstract fun bindKeyguardViewMediator(sysui: KeyguardViewMediator): CoreStartable

    @Binds @IntoMap @ClassKey(GlobalActionsComponent::class)
    abstract fun bindGlobalActionsComponent(sysui: GlobalActionsComponent): CoreStartable

    @Binds @IntoMap @ClassKey(WMShell::class)
    abstract fun bindWMShell(sysui: WMShell): CoreStartable

    // ... 30+ more bindings
}
```

应用通过拓扑排序启动它们，并尊重声明的依赖关系：

```java
// SystemUIApplicationImpl.java -- topological start loop
boolean startedAny = false;
ArrayDeque<Map.Entry<Class<?>, Provider<CoreStartable>>> queue;
ArrayDeque<Map.Entry<Class<?>, Provider<CoreStartable>>> nextQueue =
        new ArrayDeque<>(startables.entrySet());

do {
    startedAny = false;
    queue = nextQueue;
    nextQueue = new ArrayDeque<>(startables.size());
    while (!queue.isEmpty()) {
        Map.Entry<Class<?>, Provider<CoreStartable>> entry = queue.removeFirst();
        Class<?> cls = entry.getKey();
        Set<Class<? extends CoreStartable>> deps =
                mSysUIComponent.getStartableDependencies().get(cls);
        if (deps == null || startedStartables.containsAll(deps)) {
            mServices[i] = startStartable(clsName, entry.getValue());
            startedStartables.add(cls);
            startedAny = true;
        } else {
            nextQueue.add(entry);
        }
    }
} while (startedAny && !nextQueue.isEmpty());
```

如果任何startable的依赖关系无法解析，进程会抛出`RuntimeException`并详细说明缺少哪些依赖关系。

### 48.1.4  插件系统

SystemUI通过插件架构支持运行时扩展。插件是实现了`plugin`源代码集中接口的APK：

```
frameworks/base/packages/SystemUI/plugin/src/com/android/systemui/plugins/
  qs/QSTile.java
  qs/QSFactory.java
  qs/QS.java
  GlobalActions.java
  VolumeDialogController.java
  ...
```

`ExtensionController`发现并加载插件，`GlobalActionsComponent`是一个典型示例：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/globalactions/
//   GlobalActionsComponent.java
@Override
public void start() {
    mExtension = mExtensionController.newExtension(GlobalActions.class)
            .withPlugin(GlobalActions.class)
            .withDefault(mGlobalActionsProvider::get)
            .withCallback(this::onExtensionCallback)
            .build();
    mPlugin = mExtension.get();
}
```

这种模式允许OEM通过交付使用平台密钥签名的插件APK来替换默认的电源菜单、音量对话框或QS磁贴。

### 48.1.5  功能标志

SystemUI使用Android的aconfig标志系统进行功能门控。标志定义在：

```
frameworks/base/packages/SystemUI/aconfig/
```

代码通过生成的访问器检查标志：

```java
import com.android.systemui.Flags;

if (Flags.predictiveBackAnimateShade()) {
    // new behavior
}
```

QS管道有自己的标志仓库：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/pipeline/shared/
//   QSPipelineFlagsRepository.kt
@SysUISingleton
class QSPipelineFlagsRepository @Inject constructor() {
    val tilesEnabled: Boolean
        get() = AconfigFlags.qsNewTiles()
}
```

### 48.1.6  目录结构

以下是`frameworks/base/packages/SystemUI/src/com/android/systemui/`下180多个子包的简要列表：

```
accessibility/    -- Magnification, floating menu
activity/         -- Activity lifecycle helpers
ambient/          -- Ambient display
authentication/   -- Device authentication domain layer
back/             -- Predictive back gesture
battery/          -- Battery state
biometrics/       -- Fingerprint, face, UDFPS
bluetooth/        -- Bluetooth QS tile data
bouncer/          -- Keyguard bouncer (MVI)
brightness/       -- Brightness slider
camera/           -- Camera access tracking
charging/         -- Charging animation
classifier/       -- Touch classifier (falsing)
clipboardoverlay/ -- Clipboard preview overlay
communal/         -- Communal (glanceable hub) mode
controls/         -- Device controls (home automation)
dagger/           -- DI components and modules
demomode/         -- Demo mode for screenshots
display/          -- Display management
doze/             -- Doze/AOD
dreams/           -- Screen saver (daydream)
flags/            -- Feature flag infrastructure
fragments/        -- Fragment host
globalactions/    -- Power menu
keyguard/         -- Lock screen
media/            -- Media controls, route picker
navigationbar/    -- Navigation bar and gesture nav
notifications/    -- Notification pipeline
plugins/          -- Plugin infrastructure
power/            -- Power domain layer
privacy/          -- Privacy indicators
qs/               -- Quick Settings
recents/          -- Recent apps
scene/            -- Scene container (next-gen UI)
screenshot/       -- Screenshot capture and editing
shade/            -- Notification shade
statusbar/        -- Status bar, icons, policies
volume/           -- Volume dialog
wallpapers/       -- Wallpaper management
wmshell/          -- WM Shell integration
```

除了这个`src/`目录，Android 17在SystemUI包顶层添加了一个同级的`pods/`目录（`frameworks/base/packages/SystemUI/pods/`）。每个*pod*是一个自包含的功能模块，拥有自己的Soong构建目标和自己的`src/`、`ui/`及测试源代码——例如`pods/scene/`、`pods/shade/`、`pods/qs/`、`pods/statusbar/`、`pods/notifications/`、`pods/brightness/`、`pods/user/`等。移入pod的代码保留其`com.android.systemui.*`包名，因此对调用方来说移动是不可见的。例如，规范的`Scenes`和场景键定义现在位于`frameworks/base/packages/SystemUI/pods/scene/src/api/shared/model/Scenes.kt`，包名为`com.android.systemui.scene.shared.model`，而场景框架的其余部分（交互器、startable、视图模型）仍然位于`src/com/android/systemui/scene/`下。当本章中的路径在`src/`下解析不到时，请检查对应的`pods/`模块。

```mermaid
graph LR
    subgraph "SystemUI Process"
        SysUIApp["SystemUIApplicationImpl"]
        SysUIApp --> DI["Dagger Graph"]
        DI --> CS["CoreStartable Map"]
        CS --> SB["CentralSurfacesImpl"]
        CS --> KVM["KeyguardViewMediator"]
        CS --> GAC["GlobalActionsComponent"]
        CS --> WMS["WMShell"]
        CS --> VOL["VolumeUI"]
        CS --> CLIP["ClipboardListener"]
        CS --> MAG["Magnification"]
        CS --> MORE["30+ more..."]
    end
```

---
## 48.2 状态栏（Status Bar）

状态栏是屏幕顶部的一个窄条，显示时钟、通知图标、电池电量、信号强度和系统状态图标。它是 SystemUI 启动期间最早创建的视觉元素之一。

### 48.2.1 CentralSurfaces——编排器（Orchestrator）

`CentralSurfaces` 是一个继承自 `Dumpable`、`LifecycleOwner` 和 `CoreStartable` 的接口。其实现 `CentralSurfacesImpl` 是一个约 2800 行的类（早期版本中超过 3200 行，随着逻辑不断被提取而减少），历史上充当状态栏、通知 shade、锁屏等的中央协调器：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/
//   CentralSurfaces.java
public interface CentralSurfaces extends Dumpable, LifecycleOwner, CoreStartable {
    String TAG = "CentralSurfaces";
    boolean SHOW_LOCKSCREEN_MEDIA_ARTWORK = true;
    long LAUNCH_TRANSITION_TIMEOUT_MS = 5000;
    // ...
}
```

`CentralSurfacesImpl` 通过一个巨大的构造函数被注入——它依赖于几乎所有其他 SystemUI 组件。它管理：

- 状态栏窗口的创建和定位
- 通知 shade 的展开
- 锁屏/安全挑战界面（bouncer）的过渡
- 亮条（Light bar，暗/亮图标着色）
- 生物识别解锁动画
- 锁屏上的媒体艺术作品
- 演示模式（Demo mode）

该类正在逐步分解。新代码应依赖更窄的接口（例如 `ShadeController`、`ShadeViewController`、`KeyguardStateController`），而不是直接依赖 `CentralSurfaces`。

### 48.2.2 StatusBarWindowController

状态栏占据一个窗口类型为 `WindowManager.LayoutParams.TYPE_STATUS_BAR` 的系统窗口。其窗口管理封装在 `StatusBarWindowControllerImpl` 中：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/window/
//   StatusBarWindowControllerImpl.java
public class StatusBarWindowControllerImpl implements StatusBarWindowController {
    // Window type, insets configuration, cutout handling
}
```

状态栏窗口的关键属性：

| 属性 | 值 |
|---|---|
| 窗口类型 | `TYPE_STATUS_BAR` |
| 像素格式 | `PixelFormat.TRANSLUCENT` |
| 挖孔模式 | `LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS` |
| 重力 | `Gravity.TOP` |
| 标志 | `FLAG_NOT_FOCUSABLE`、`FLAG_TOUCHABLE_WHEN_WAKING` |

控制器处理屏幕挖孔（刘海、打孔）并配置 `InsetsFrameProvider`，使状态栏参与插入系统（inset system）。应用程序收到与状态栏窗口高度相对应的 `statusBars()` 插入距离。

### 48.2.3 主页状态栏流水线（Home Status Bar Pipeline）

在早期版本中，折叠状态栏的可见内容由单个 `CollapsedStatusBarFragment` 驱动——这是一个 `Fragment`，它填充 `R.layout.status_bar` 并直接实现 `CommandQueue.Callbacks`、`StatusBarStateController.StateListener` 和 `SystemStatusAnimationCallback`。Android 17 已将该上帝片段分解为「主页状态栏」MVVM 流水线。不再有任何 `Fragment` 子类驱动状态栏；`R.layout.status_bar` 的根视图（`PhoneStatusBarView`）通过绑定器绑定到视图模型：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/pipeline/shared/ui/
  viewmodel/HomeStatusBarViewModel.kt   -- observable status bar state
  binder/HomeStatusBarViewBinder.kt     -- binds the view to the view-model
  domain/interactor/HomeStatusBarInteractor.kt
```

每个显示器的窗口作用域由 `HomeStatusBarComponent` 提供，这是一个 Dagger `@Subcomponent`，每次创建新的 `PhoneStatusBarView` 时重新创建（该组件以前称为 `StatusBarFragmentComponent`）：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/
//   fragment/dagger/HomeStatusBarComponent.java
@Subcomponent(modules = {HomeStatusBarModule.class})
public interface HomeStatusBarComponent {
    @Subcomponent.Factory
    interface Factory {
        HomeStatusBarComponent create(
                @BindsInstance @RootView PhoneStatusBarView phoneStatusBarView,
                @BindsInstance StatusBarWindowController statusBarWindowController);
    }
}
```

视图模型整合了旧片段订阅的相同信号，但现在以流（flow）而非回调的形式呈现：

- **禁用标志（disable flags）**来自 `system_server`（通过 `CommandQueue`），用于隐藏图标
- **状态栏状态**转换（SHADE、KEYGUARD、SHADE_LOCKED）
- **系统事件动画**——用于隐私指示器、进行中的通话、屏幕录制和媒体投影的动画芯片（`statusbar/chips/` 包）
- **shade 展开**——随着 shade 展开图标淡出

当 Scene 框架启用时（`SceneContainerFlag`，第 48.16 节），状态栏也可以由 Compose 根组件（`statusbar/pipeline/shared/ui/composable/StatusBarRoot.kt`）承载，而不是填充的视图层次结构。

### 48.2.4 PhoneStatusBarView

`PhoneStatusBarView` 是折叠状态栏的根 `View`：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/
//   PhoneStatusBarView.java
public class PhoneStatusBarView extends FrameLayout {
    // Touch handling, cutout/insets, system-event animation hooks
}
```

视图控制器（`PhoneStatusBarViewController`，现已改为 Kotlin）协调触摸处理并驱动 `HomeStatusBarViewBinder`（第 48.2.3 节）。暗/亮图标着色由 `LightBarController` 通过区域采样计算，以确定状态栏下方的壁纸或应用内容是亮色还是暗色。

### 48.2.5 状态栏图标流水线（Status Bar Icon Pipeline）

状态栏中的图标流经一个多级流水线：

```mermaid
graph LR
    A["StatusBarManager<br/>setIcon()"] --> B["CommandQueue"]
    B --> C["StatusBarIconController"]
    C --> D["DarkIconManager"]
    D --> E["StatusBarIconView"]
    E --> F["NotificationIconContainer"]
```

`StatusBarIconController` 维护图标列表及其可见性。`DarkIconManager` 应用着色：白色图标在深色背景上，深色图标在浅色背景上。着色边界由 `LightBarController` 使用状态栏后方窗口的 `Drawable` 内容计算。

### 48.2.6 状态栏状态（Status Bar States）

状态栏在多种逻辑状态下运行，由 `StatusBarStateControllerImpl` 管理：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/
//   StatusBarState.java
public class StatusBarState {
    public static final int SHADE = 0;          // Normal unlocked
    public static final int KEYGUARD = 1;       // Lock screen
    public static final int SHADE_LOCKED = 2;   // Shade pulled down over keyguard
}
```

状态之间的转换驱动整个 SystemUI 的动画。状态控制器将更改广播给所有已注册的 `StateListener` 实例。

```mermaid
stateDiagram-v2
    [*] --> SHADE : Device unlocked
    [*] --> KEYGUARD : Device locked
    KEYGUARD --> SHADE_LOCKED : Pull down shade
    SHADE_LOCKED --> KEYGUARD : Collapse shade
    KEYGUARD --> SHADE : Unlock
    SHADE --> KEYGUARD : Lock
```

### 48.2.7 隐私指示器和位置指示器（Privacy Indicators and the Location Indicator）

隐私指示器是当应用使用相机、麦克风或位置时出现在状态栏末端的芯片。代码位于 `frameworks/base/packages/SystemUI/src/com/android/systemui/privacy/`。`AppOpsPrivacyItemMonitor` 监视 AppOps 并将活跃的访问转换为 `PrivacyItem` 对象；`PrivacyItemController` 保存当前列表并馈送给 `OngoingPrivacyChip`。每个项目携带一个 `PrivacyType`（定义在 `PrivacyItem.kt` 中）：`TYPE_CAMERA`、`TYPE_MICROPHONE`、`TYPE_LOCATION` 和 `TYPE_MEDIA_PROJECTION`，各自拥有自己的图标和标签。

显示哪些来源由 `privacy` 命名空间中的两个 `DeviceConfig` 标志控制，由 `PrivacyConfig` 读取：`PROPERTY_MIC_CAMERA_ENABLED` 覆盖相机和麦克风，另一个路径控制位置。驱动每个来源的 AppOps 在 `AppOpsPrivacyItemMonitor` 中分开：`OPS_MIC_CAMERA` 覆盖相机和录音操作，而 `OPS_LOCATION` 是 `OP_FINE_LOCATION`。当 `locationAvailable` 关闭时，位置操作被过滤掉，永远不会成为 `PrivacyItem`。

Android 17 在 aconfig 标志 `android.location.flags.location_indicators_enabled`（`frameworks/base/location/java/android/location/flags/location.aconfig`）之后重新设计了位置指示器，并伴有辅助标志 `location_indicators_animation` 和 `location_indicators_outline`。`PrivacyConfig.locationAvailable` 从 `locationIndicatorsEnabled()` 初始化，因此该标志完全启用指示器。当标志开启时，位置访问会产生一个独特的芯片，而不是复用相机/麦克风样式：`PrivacyConfig.privacyItemsAreLocationOnly()` 报告每个活跃项目是否都是 `TYPE_LOCATION`，当成立时，`getPrivacyColor()` 返回 `R.color.privacy_chip_location_only_background`。如果 `location_indicators_outline` 也开启，`getPrivacyOutlineColor()` 和 `getPrivacyOutlineStroke()` 会给仅位置芯片一个 1 像素的轮廓，而不是用于相机和麦克风的填充背景。

该标志还会改变位置芯片持续显示的时间。`PrivacyItemController.processNewList()` 将仅位置集合保持 `TIME_TO_HOLD_INDICATORS_FOR_LOCATION`（10 秒），而不是其他访问使用的 `TIME_TO_HOLD_INDICATORS`（5 秒），这样短暂的位置读取也能保持可见足够长的时间让用户注意到。点击这些芯片中的任意一个都会打开隐私对话框（`PrivacyDialogControllerV2`），列出哪些应用使用了哪些来源。
## 48.3 通知面板（Notification Shade）

通知面板是从屏幕顶部向下滑出的面板，用于显示通知和快捷设置（Quick Settings）。它是 Android 中最复杂的 UI 组件之一。

### 48.3.1 窗口配置（Window Configuration）

通知面板占据一个与状态栏（status bar）独立的窗口。其窗口类型为 `TYPE_NOTIFICATION_SHADE`（一种特殊的类型，允许它接收其他系统窗口上方的输入）：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/shade/
//   NotificationShadeWindowControllerImpl.java
@SysUISingleton
public class NotificationShadeWindowControllerImpl
        implements NotificationShadeWindowController, Dumpable {
    // Manages the notification shade window parameters
    // Adjusts focus, touchability, and dimensions based on state
}
```

窗口控制器会根据当前状态动态调整窗口参数：

| 状态 | 窗口行为 |
|---|---|
| 面板折叠 | 不可聚焦，高度最小 |
| 面板展开中 | 高度逐渐增加，接收触摸事件 |
| 面板展开 | 全屏，可聚焦以接收远程输入 |
| 锁屏 | 全屏，弹窗（bouncer）可能可聚焦 |
| 休眠 / 屏幕常亮显示（AOD） | 最小化，低功耗 |

### 48.3.2 NotificationPanelViewController

`NotificationPanelViewController` 约有 4,300 行，是*旧版*（场景前）面板的主要控制器。它管理：

- 触摸跟踪及基于速度的展开/折叠
- 面板内的 QS 展开
- 锁屏特定行为（时钟、锁屏上的通知）
- 大屏上的分屏面板（左侧通知，右侧 QS）
- 展开时的模糊效果

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/shade/
//   NotificationPanelViewController.java
public class NotificationPanelViewController
        implements Dumpable, ShadeSurface {
    // Handles all shade panel touch events and state transitions
}
```

该控制器是场景（Scene）框架旨在替换的旧版机制中最大的组件之一。当 `SceneContainerFlag` 启用时（第 48.16 节），该类中的滑动展开和 QS 展开逻辑会被 `SceneTransitionLayout` 替代，而 `NotificationPanelViewController` 将绕过。

关键触摸处理流程：

```mermaid
sequenceDiagram
    participant User
    participant NSWV as NotificationShadeWindowView
    participant NPVC as NotificationPanelViewController
    participant FC as FalsingCollector
    participant SC as ShadeController

    User->>NSWV: ACTION_DOWN on status bar
    NSWV->>NPVC: onTouchEvent()
    NPVC->>FC: onTouchEvent() (classify gesture)
    NPVC->>NPVC: Track expansion fraction
    User->>NSWV: ACTION_MOVE (drag down)
    NSWV->>NPVC: onTouchEvent()
    NPVC->>NPVC: Update expansion (0.0 → 1.0)
    User->>NSWV: ACTION_UP
    NSWV->>NPVC: onTouchEvent()
    NPVC->>NPVC: Calculate fling velocity
    alt Velocity > threshold
        NPVC->>SC: animateExpandShade()
    else Velocity < threshold
        NPVC->>SC: animateCollapseShade()
    end
```

### 48.3.3 ShadeController

`ShadeController` 是抽象面板操作的接口。它继承自 `CoreStartable`：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/shade/
//   ShadeController.java
public interface ShadeController extends CoreStartable {
    boolean isShadeEnabled();
    void instantExpandShade();
    void instantCollapseShade();
    void animateCollapseShade(int flags, boolean force,
                              boolean delayed, float speedUpFactor);
    void animateExpandShade();
    void animateExpandQs();
    void cancelExpansionAndCollapseShade();
    boolean isShadeFullyOpen();
    boolean isExpandingOrCollapsing();
    void collapseShade();
    void collapseShadeForActivityStart();
    // ...
}
```

默认实现是 `ShadeControllerImpl`（`ShadeControllerImpl.java`，约 410 行），而 `ShadeControllerSceneImpl`（`ShadeControllerSceneImpl.kt`）是面向场景容器架构的下一代实现。`QuickSettingsController` 也遵循相同的拆分：`QuickSettingsControllerImpl.java` 用于旧版路径，`QuickSettingsControllerSceneImpl.kt` 用于场景路径。Dagger 根据 `SceneContainerFlag` 绑定其中之一。

### 48.3.4 NotificationStackScrollLayout

通知列表由 `NotificationStackScrollLayout` 渲染，这是一个自定义的 `ViewGroup`，实现：

- 可变高度的子视图（通知行）
- 过卷物理效果
- 手势消除（滑动消除）
- 分组与节标题
- 顶部通知（heads-up）的插入
- 溢出图标的面板（shelf）

每个通知行是一个 `ExpandableNotificationRow`，它本身包含展开的通知视图（收缩、展开、顶部通知变体）。

### 48.3.5 遮罩管理（Scrim Management）

面板背后的遮罩（变暗覆盖层）由 `ScrimController` 管理，它处理多个遮罩层：

```mermaid
graph TD
    A["ScrimController"] --> B["ScrimBehind<br/>(behind shade)"]
    A --> C["ScrimInFront<br/>(above shade, for bouncer)"]
    A --> D["NotificationsScrim<br/>(behind notifications)"]
    A --> E["ScrimState Machine"]
    E --> F["UNINITIALIZED"]
    E --> G["KEYGUARD"]
    E --> H["SHADE_LOCKED"]
    E --> I["BOUNCER"]
    E --> J["UNLOCKED"]
    E --> K["PULSING"]
```

每个 `ScrimState` 定义了遮罩的 alpha 值和色调颜色。状态之间的过渡会平滑地动画化这些属性。

### 48.3.6 锁屏到面板的过渡

`LockscreenShadeTransitionController` 管理从锁屏向下拖拽进入面板的手势。它协调：

- QS 展开比例
- 遮罩 alpha 过渡
- 锁屏可见性
- 通知位置插值

---
## 48.4 快速设置（Quick Settings）

快速设置（Quick Settings，QS）是指可通过下拉通知栏访问的磁贴网格。首次下拉显示包含少数磁贴的「快速 QS」条；第二次下拉展开为完整的 QS 面板。

### 48.4.1 架构概览

```mermaid
graph TD
    subgraph "Quick Settings"
        QSHost["QSHost<br/>(tile management)"]
        QSPanel["QSPanel<br/>(full tile grid)"]
        QuickQS["QuickQSPanel<br/>(collapsed strip)"]
        QSTileImpl["QSTileImpl<br/>(base tile class)"]
        CustomTile["CustomTile<br/>(third-party tiles)"]
    end
    QSHost --> QSTileImpl
    QSHost --> CustomTile
    QSTileImpl --> QSPanel
    QSTileImpl --> QuickQS
```

### 48.4.2 QSHost — 磁贴管理

`QSHost` 是管理活跃 QS 磁贴集合的接口：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/QSHost.java
public interface QSHost {
    String TILES_SETTING = Settings.Secure.QS_TILES;
    int POSITION_AT_END = -1;

    static List<String> getDefaultSpecs(Resources res) {
        final ArrayList<String> tiles = new ArrayList();
        int resource = QsSplitInternetTile.isEnabled()
                ? R.string.quick_settings_tiles_default_split
                : R.string.quick_settings_tiles_default;
        final String defaultTileList = res.getString(resource);
        tiles.addAll(Arrays.asList(defaultTileList.split(",")));
        return tiles;
    }

    Collection<QSTile> getTiles();
    void removeTile(String tileSpec);
    void removeTiles(Collection<String> specs);
    QSTile createTile(String tileSpec);
    void addCallback(Callback callback);
    List<String> getSpecs();
}
```

磁贴配置以逗号分隔的磁贴规格列表（例如 `"wifi,bt,flashlight,rotation"`）存储在 `Settings.Secure.QS_TILES` 中。默认集合在字符串资源中定义，OEM 通常会覆盖该资源。

### 48.4.3 QSTile 接口

每个 QS 磁贴都实现了 `QSTile` 插件接口：

```java
// frameworks/base/packages/SystemUI/plugin/src/com/android/systemui/plugins/qs/
//   QSTile.java
@ProvidesInterface(version = QSTile.VERSION)
public interface QSTile {
    int VERSION = 5;

    String getTileSpec();
    boolean isAvailable();
    void refreshState();
    void click(@Nullable Expandable expandable);
    void secondaryClick(@Nullable Expandable expandable);
    void longClick(@Nullable Expandable expandable);
    @NonNull State getState();
    CharSequence getTileLabel();
    void setListening(Object client, boolean listening);
    void destroy();
}
```

内部类 `State` 承载所有视觉状态：

| 字段 | 描述 |
|---|---|
| `state` | `Tile.STATE_ACTIVE`、`STATE_INACTIVE`、`STATE_UNAVAILABLE` |
| `icon` | 可绘制对象或资源 |
| `label` | 主文本 |
| `secondaryLabel` | 辅助文本（例如网络名称） |
| `contentDescription` | 无障碍描述 |
| `dualTarget` | 长按是否具有独立的操作 |

### 48.4.4 QSTileImpl — 基础实现

`QSTileImpl` 是内置磁贴的抽象基类：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tileimpl/
//   QSTileImpl.java
public abstract class QSTileImpl<TState extends State>
        implements QSTile, LifecycleOwner, Dumpable {

    protected final QSHost mHost;
    private static final long DEFAULT_STALE_TIMEOUT = 10 * DateUtils.MINUTE_IN_MILLIS;

    // Subclasses must implement:
    // - newTileState()
    // - handleClick()
    // - handleUpdateState(TState state, Object arg)
    // - getLongClickIntent()
    // - getTileLabel()
}
```

状态管理在后台 looper 上运行。流程如下：

```mermaid
sequenceDiagram
    participant System as System Event
    participant Tile as QSTileImpl
    participant Handler as Background Handler
    participant View as QSTileView

    System->>Tile: Callback (e.g., WiFi state changed)
    Tile->>Tile: refreshState()
    Tile->>Handler: H.REFRESH_STATE message
    Handler->>Tile: handleRefreshState()
    Tile->>Tile: handleUpdateState(state, arg)
    Tile->>View: handleStateChanged(state)
    View->>View: Update icon, label, colours
```

### 48.4.5 内置磁贴

AOSP 提供了大约 30 个内置 QS 磁贴。Android 17 中的集合有所变化：新增了 `ModesTile.kt` 和 `ModesDndTile.kt`（「模式」/勿扰重新设计）、`RecordIssueTile.kt`（开发者问题录制）、`FlashlightTileWithLevel.kt`（亮度可调手电筒）以及 `SensorPrivacyToggleTile.java`，同时移除了旧的 `DreamTile.java`：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tiles/
  AirplaneModeTile.java        ModesDndTile.kt
  AlarmTile.kt                 ModesTile.kt
  BatterySaverTile.java        NfcTile.java
  BluetoothTile.java           NightDisplayTile.java
  CameraToggleTile.java        NotesTile.kt
  CastTile.java                OneHandedModeTile.java
  ColorCorrectionTile.java     QRCodeScannerTile.java
  ColorInversionTile.java      QuickAccessWalletTile.java
  DataSaverTile.java           RecordIssueTile.kt
  DeviceControlsTile.kt        ReduceBrightColorsTile.java
  FlashlightTile.java          RotationLockTile.java
  FlashlightTileWithLevel.kt   ScreenRecordTile.java
  FontScalingTile.kt           SensorPrivacyToggleTile.java
  HearingDevicesTile.java      UiModeNightTile.java
  HotspotTile.java             WifiTile.kt
  InternetTileNewImpl.kt       WorkModeTile.java
  LocationTile.java            MicrophoneToggleTile.java
  MobileDataTile.kt
```

每个磁贴都遵循相同的模式。以下以 `FlashlightTile` 作为代表性示例：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tiles/
//   FlashlightTile.java
public class FlashlightTile extends QSTileImpl<BooleanState>
        implements FlashlightController.FlashlightListener {

    public static final String TILE_SPEC = "flashlight";
    private final FlashlightController mFlashlightController;

    @Inject
    public FlashlightTile(
            QSHost host,
            QsEventLogger uiEventLogger,
            @Background Looper backgroundLooper,
            @Main Handler mainHandler,
            FalsingManager falsingManager,
            MetricsLogger metricsLogger,
            StatusBarStateController statusBarStateController,
            ActivityStarter activityStarter,
            QSLogger qsLogger,
            FlashlightController flashlightController) {
        super(host, uiEventLogger, backgroundLooper, mainHandler,
                falsingManager, metricsLogger, statusBarStateController,
                activityStarter, qsLogger);
        mFlashlightController = flashlightController;
        mFlashlightController.observe(getLifecycle(), this);
    }
}
```

像 `WifiTile` 这样的现代磁贴使用了带有领域交互器（domain interactors）的分层架构：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tiles/
//   WifiTile.kt
class WifiTile @Inject constructor(
    private val host: QSHost,
    // ...
    private val dataInteractor: WifiTileDataInteractor,
    private val tileMapper: WifiTileMapper,
    private val userActionInteractor: WifiTileUserActionInteractor,
) : QSTileImpl<QSTile.State?>(/* ... */) {
    // Data flows through interactor -> mapper -> view
}
```

### 48.4.6 自定义磁贴（第三方）

第三方应用可以通过实现 `android.service.quicksettings.TileService` 来添加 QS 磁贴。SystemUI 通过 `CustomTile` 管理这些磁贴：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/external/
//   CustomTile.java
public class CustomTile extends QSTileImpl<State>
        implements TileChangeListener, CustomTileInterface {
    public static final String PREFIX = "custom(";
    // Tile spec format: "custom(com.example.app/.MyTileService)"
}
```

自定义磁贴的生命周期由 `TileLifecycleManager` 管理，它会绑定到第三方的 `TileService` 并管理 `IQSTileService` 接口。`TileServiceManager` 会限制绑定频率以防止资源耗尽。

```mermaid
graph LR
    subgraph "SystemUI Process"
        CT["CustomTile"]
        TLM["TileLifecycleManager"]
        TSM["TileServiceManager"]
        TS["TileServices"]
    end
    subgraph "App Process"
        TService["TileService"]
    end
    CT --> TLM
    TLM --> TSM
    TSM --> TS
    TLM -.->|bindService| TService
    TService -.->|IQSTileService| TLM
```

### 48.4.7 自动添加磁贴

某些磁贴会在满足特定条件时自动添加（例如，当创建了受管理配置文件时会出现工作资料磁贴）。此逻辑在 QS 管道的数据层中实现：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/qs/pipeline/
  data/    -- Repositories for tile data and auto-add rules
  domain/  -- Interactors for tile lifecycle
  shared/  -- Shared flags and models
```

### 48.4.8 QSPanel 布局

传统的完整 QS 面板使用带有 `TileLayout`（或用于分页的 `PagedTileLayout`）的 `QSPanel`。快速 QS 条使用带有 `QuickTileLayout` 的 `QuickQSPanel`。两者都由各自对应的控制器（`QSPanelController`、`QuickQSPanelController`）管理。

Android 17 已将旧的 `QSFragment`（及其 `QSImpl` 宿主）替换为单个基于 Compose 的入口点 `QSFragmentCompose`（`qs/composefragment/QSFragmentCompose.kt`），由 `QSFragmentComposeViewModel` 驱动。Compose 磁贴网格位于 `qs/panels/ui/compose/` 和 `compose/features/.../qs/ui/composable/` 下，面板组合函数进一步提取到 `pods/qs/` 模块中。当 Compose QS 标志关闭时，旧的 View 层次结构仍然作为回退方案。

```mermaid
graph TD
    QSFragment["QSFragmentCompose<br/>(Compose entry)"]
    QSFragment --> QSVM["QSFragmentComposeViewModel"]
    QSVM --> QSContent["QuickSettingsContent<br/>(Compose)"]
    QSContent --> QQS["Quick QS strip"]
    QSContent --> QSGrid["QS tile grid"]
    QSGrid --> Tile1["TileUiState (tile view-model)"]
    QSGrid --> Tile2["TileUiState (tile view-model)"]
    QSGrid --> TileN["..."]
```

旧版回退路径（Compose QS 标志关闭）：

```mermaid
graph TD
    QSContainerImpl["QSContainerImpl"]
    QSContainerImpl --> QuickStatusBarHeader["QuickStatusBarHeader"]
    QSContainerImpl --> QSPanel["QSPanel"]
    QuickStatusBarHeader --> QuickQSPanel["QuickQSPanel"]
    QSPanel --> TileLayout["TileLayout / PagedTileLayout"]
    TileLayout --> TileView1["QSTileView"]
    TileLayout --> TileView2["QSTileView"]
    TileLayout --> TileViewN["..."]
```

---
## 48.5  锁屏（Lock Screen）

锁屏（keyguard）是一个关键的安全界面。它必须在任何用户内容可见之前显示，并且必须正确管理身份验证（PIN码、图案、密码、生物识别）。

### 48.5.1  KeyguardViewMediator

`KeyguardViewMediator` 是 SystemUI 中最大的 CoreStartable，约有 4700 行代码。它在 `KeyguardService`（接收来自框架的锁定/解锁命令）与锁屏 UI 之间进行协调：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/
//   KeyguardViewMediator.java
public class KeyguardViewMediator
        implements CoreStartable, StatusBarStateController.StateListener {
    // Manages keyguard lifecycle: show, hide, dismiss, lock
}
```

关键职责：

| 职责 | 描述 |
|---|---|
| 锁定超时 | 在屏幕关闭超时后调度锁定 |
| 锁屏音效 | 锁定/解锁音效 |
| SIM PIN 处理 | 提示输入 SIM 解锁码 |
| 信任代理（Trust agents） | 与 Smart Lock 集成 |
| 遮挡（Occlusion） | 处理显示在锁屏上方的 Activity |
| 解锁动画 | 协调解锁过渡动画 |

协调器通过 `ViewMediatorCallback` 接收来自 `system_server` 的回调：

```mermaid
sequenceDiagram
    participant SS as system_server
    participant KS as KeyguardService
    participant KVM as KeyguardViewMediator
    participant SBKVM as StatusBarKeyguardViewManager
    participant UI as Keyguard UI

    SS->>KS: setShowingLocked(true)
    KS->>KVM: onStartedGoingToSleep()
    KVM->>KVM: doKeyguardLocked()
    KVM->>SBKVM: show(options)
    SBKVM->>UI: Inflate/show bouncer or lockscreen
```

### 48.5.2  StatusBarKeyguardViewManager

`StatusBarKeyguardViewManager` 桥接了协调器与实际的锁屏视图。它管理主验证界面（Primary bouncer，PIN/图案/密码输入）、备用验证界面（Alternate bouncer，生物识别提示）以及锁屏到通知面板的过渡：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/
//   StatusBarKeyguardViewManager.java
@SysUISingleton
public class StatusBarKeyguardViewManager implements Dumpable {
    // Manages bouncer visibility, predictive back animation,
    // alternate bouncer, global actions visibility
}
```

它与新 MVI 架构中的多个领域交互器（domain interactors）进行交互：

- `PrimaryBouncerInteractor` —— 显示/隐藏 PIN/图案/密码验证界面
- `AlternateBouncerInteractor` —— 管理生物识别（UDFPS）验证界面
- `KeyguardDismissActionInteractor` —— 处理解锁后的关闭操作
- `KeyguardTransitionInteractor` —— 跟踪锁屏状态转换

### 48.5.3  验证界面（Bouncer）

验证界面是安全挑战（PIN、图案或密码）。其实现位于：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/
  data/repository/BouncerRepositoryModule.kt
  domain/interactor/BouncerInteractor.kt
  domain/interactor/PrimaryBouncerInteractor.kt
  domain/interactor/AlternateBouncerInteractor.kt
  domain/startable/BouncerStartable.kt
  ui/BouncerView.kt
```

该验证界面遵循 MVI 模式：

```mermaid
graph LR
    A["BouncerRepository<br/>(data)"] --> B["BouncerInteractor<br/>(domain)"]
    B --> C["BouncerViewModel<br/>(presentation)"]
    C --> D["BouncerView<br/>(UI)"]
    D -->|"User input"| B
```

### 48.5.4  常亮显示（AOD）集成

当设备处于休眠（dozing）状态时，锁屏会过渡到常亮显示模式。这由以下组件协调：

- **DozeServiceHost** —— 桥接基于 `DreamService` 的休眠状态与 SystemUI
- **DozeScrimController** —— 管理休眠期间的遮罩层透明度
- **DozeParameters** —— 配置（收到通知时脉冲、点击查看）

锁屏状态机包含特定于 AOD 的转换：

```mermaid
stateDiagram-v2
    [*] --> OFF
    OFF --> AOD : Screen off, doze enabled
    AOD --> LOCKSCREEN : Wake by lift, tap, notification
    LOCKSCREEN --> AOD : Screen off timeout
    LOCKSCREEN --> BOUNCER : Security challenge
    BOUNCER --> GONE : Correct credentials
    AOD --> PULSING : Notification arrives
    PULSING --> AOD : Pulse timeout
    GONE --> OFF : Screen off
```

### 48.5.5  锁屏定制

锁屏支持：

- **时钟定制** —— 通过 `ClockRegistryModule` 实现可插拔的时钟界面
- **快捷操作（Quick affordances）** —— 锁屏边角的快捷方式（相机、钱包）
- **复杂组件（Complication）** —— AOD 上的天气、日期、电池
- **壁纸** —— 独特的锁屏壁纸
- **公共区域（Communal / Glanceable Hub）** —— 可从锁屏访问的小部件界面

---
## 48.6  最近应用

SystemUI 并不直接实现最近应用界面，而是通过 `OverviewProxy` 模式委托给 Launcher3（或基于 Launcher 的快速步骤实现）。

### 48.6.1  最近应用架构

```mermaid
graph LR
    subgraph "SystemUI"
        RC["Recents<br/>(CoreStartable)"]
        RI["RecentsImplementation<br/>(interface)"]
        OPRI["OverviewProxyRecentsImpl"]
        LPS["LauncherProxyService"]
    end
    subgraph "Launcher3 / Quickstep"
        LP["ILauncherProxy"]
        OA["OverviewActivity"]
    end
    RC --> RI
    RI --> OPRI
    OPRI --> LPS
    LPS -.->|Binder| LP
    LP --> OA
```

### 48.6.2  OverviewProxyRecentsImpl

默认的 `RecentsImplementation` 将所有调用代理给 Launcher：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/recents/
//   OverviewProxyRecentsImpl.java
@SysUISingleton
public class OverviewProxyRecentsImpl implements RecentsImplementation {

    @Override
    public void showRecentApps(boolean triggeredFromAltTab) {
        ILauncherProxy launcherProxy = mLauncherProxyService.getProxy();
        if (launcherProxy != null) {
            try {
                launcherProxy.onOverviewShown(triggeredFromAltTab);
            } catch (RemoteException e) {
                Log.e(TAG, "Failed to send overview show event to launcher.", e);
            }
        }
    }

    @Override
    public void toggleRecentApps() {
        ILauncherProxy launcherProxy = mLauncherProxyService.getProxy();
        if (launcherProxy != null) {
            final Runnable toggleRecents = () -> {
                try {
                    mLauncherProxyService.getProxy().onOverviewToggle();
                    mLauncherProxyService.notifyToggleRecentApps();
                } catch (RemoteException e) {
                    Log.e(TAG, "Cannot send toggle recents through proxy service.", e);
                }
            };
            if (mKeyguardStateController.isShowing()) {
                mActivityStarter.executeRunnableDismissingKeyguard(
                        () -> mHandler.post(toggleRecents), null, true, false, true);
            } else {
                toggleRecents.run();
            }
        }
    }
}
```

### 48.6.3  LauncherProxyService

`LauncherProxyService` 维护与 Launcher 概览实现之间的绑定连接。当用户从导航栏向上滑动时，SystemUI 将手势路由到 Launcher，由 Launcher 渲染任务缩略图并处理任务切换。

### 48.6.4  RecentsModule

Dagger 模块绑定实现：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/recents/
//   RecentsModule.java
@Module
public abstract class RecentsModule {
    @Binds
    abstract RecentsImplementation bindRecentsImplementation(
            OverviewProxyRecentsImpl impl);
}
```

---
## 48.7 音量对话框（Volume Dialog）

当用户按下硬件音量键或系统音量以编程方式变化时，音量对话框会出现。

### 48.7.1 音量对话框控制器实现（VolumeDialogControllerImpl）

控制器是音量状态的真实来源。它在专用的后台线程上运行：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/volume/
//   VolumeDialogControllerImpl.java
@SysUISingleton
public class VolumeDialogControllerImpl implements VolumeDialogController, Dumpable {
    // All work done on a dedicated background worker thread
    // Methods ending in "W" must be called on the worker thread
}
```

该控制器：

- 向 `AudioManager` 注册一个 `IVolumeController` 回调
- 跟踪多个音频流（MUSIC、RING、ALARM、VOICE_CALL、ACCESSIBILITY）的状态
- 监控响铃模式（正常、振动、静音）
- 跟踪勿扰（DND）状态
- 管理用于按应用音量的媒体会话

### 48.7.2 音量对话框（VolumeDialog）（MVI 重写）

早期版本将对话框实现为一个 2800 行的单一 `VolumeDialogImpl` 类。Android 17 已将其替换为 `frameworks/base/packages/SystemUI/src/com/android/systemui/volume/dialog/` 下的完整分层包，遵循与现代 SystemUI 其它部分相同的数据/领域/UI 分层：

```
volume/dialog/
  VolumeDialog.kt              -- the dialog shell (replaces VolumeDialogImpl)
  VolumeDialogPlugin.kt        -- plugin entry that shows/hides the dialog
  data/repository/             -- VolumeDialogVisibilityRepository, stream state
  domain/interactor/           -- visibility, stream, ringer interactors
  ringer/                      -- ringer-mode toggle (ring/vibrate/silent)
  sliders/                     -- one slider component per active stream
  captions/                    -- captions toggle
  settings/                    -- settings gear affordance
  ui/binder, ui/viewmodel      -- view-model + binder layer
  dagger/                      -- per-dialog Dagger scope and modules
```

`VolumeDialog.kt` 是对话框外壳；`VolumeDialogPlugin.kt` 是入口点，它观察 `VolumeDialogVisibilityRepository` 并显示或隐藏对话框。每个音频流都有自己独立的 `VolumeDialogSliderComponent`（Dagger 作用域），而不是内联管理行。对话框仍使用垂直布局，每个活跃流对应一个滑块：

```mermaid
graph TD
    subgraph "Volume Dialog"
        RS["Ringer Toggle<br/>(ring/vibrate/silent)"]
        MS["Media Stream<br/>SeekBar"]
        RS2["Ring Stream<br/>SeekBar"]
        AS["Alarm Stream<br/>SeekBar"]
        VC["Voice Call Stream<br/>SeekBar"]
        SET["Settings Gear<br/>(link to Sound settings)"]
    end
```

关键特性：

| 特性 | 实现 |
|---|---|
| 自动关闭 | 超时处理器（默认 3 秒） |
| 实时反馈 | 随系统音量变化更新 |
| CSD 警告 | `CsdWarningDialog`（听力安全） |
| 安全警告 | `SafetyWarningDialog`（媒体音量） |
| 字幕开关 | `CaptionsToggleImageButton` |
| 姿势感知 | 在折叠设备姿势变化时关闭 |

### 48.7.3 音量对话框组件（VolumeDialogComponent）

`VolumeDialogComponent` 将控制器和对话框作为 `CoreStartable` 连接起来：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/volume/
//   VolumeDialogComponent.java
public class VolumeDialogComponent
        implements VolumeComponent, TunerService.Tunable, /* ... */ {
    // Integrates VolumeDialogControllerImpl with the VolumeDialog
    // (volume/dialog/) and the volume panel (volume/panel/)
}
```

`Events.java` 遥测类（第 48.7.4 节）保持不变，并被对话框和更新的**音量面板**（`volume/panel/`）共用，后者是适用于大屏幕的设置风格面板，包含媒体输出、空间音频和按应用音量控制。

### 48.7.4 音量事件（Volume Events）

`Events` 类定义所有与音量相关的遥测事件：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/volume/Events.java
public class Events {
    public static final int EVENT_SHOW_DIALOG = 0;
    public static final int EVENT_DISMISS_DIALOG = 1;
    public static final int EVENT_ACTIVE_STREAM_CHANGED = 2;
    public static final int EVENT_LEVEL_CHANGED = 3;
    public static final int EVENT_RINGER_TOGGLE = 4;
    // ...
    public static final int DISMISS_REASON_SETTINGS_CLICKED = 7;
    public static final int DISMISS_REASON_POSTURE_CHANGED = 12;
}
```

---
## 48.8  电源菜单

当用户长按电源按钮时，电源菜单（全局操作）会出现。它提供关机、重启、紧急呼叫以及可选的锁定选项。

### 48.8.1  GlobalActionsComponent

`GlobalActionsComponent` 是 CoreStartable 入口点。它使用插件扩展模式，允许 OEM 替换：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/globalactions/
//   GlobalActionsComponent.java
@SysUISingleton
public class GlobalActionsComponent
        implements CoreStartable, Callbacks, GlobalActionsManager {

    @Override
    public void start() {
        mBarService = IStatusBarService.Stub.asInterface(
                ServiceManager.getService(Context.STATUS_BAR_SERVICE));
        mExtension = mExtensionController.newExtension(GlobalActions.class)
                .withPlugin(GlobalActions.class)
                .withDefault(mGlobalActionsProvider::get)
                .withCallback(this::onExtensionCallback)
                .build();
        mPlugin = mExtension.get();
        mCommandQueue.addCallback(this);
    }

    @Override
    public void handleShowGlobalActionsMenu() {
        mStatusBarKeyguardViewManager.setGlobalActionsVisible(true);
        mExtension.get().showGlobalActions(this);
    }

    @Override
    public void shutdown() {
        mBarService.shutdown();
    }

    @Override
    public void reboot(boolean safeMode) {
        mBarService.reboot(safeMode);
    }
}
```

### 48.8.2  GlobalActionsImpl

默认插件实现：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/globalactions/
//   GlobalActionsImpl.java
public class GlobalActionsImpl implements GlobalActions, CommandQueue.Callbacks {

    @Override
    public void showGlobalActions(GlobalActionsManager manager) {
        if (mDisabled) return;
        mGlobalActionsDialog.showOrHideDialog(
                mKeyguardStateController.isShowing(),
                mDeviceProvisionedController.isDeviceProvisioned(),
                null /* view */,
                mContext.getDisplayId());
    }

    @Override
    public void showShutdownUi(boolean isReboot, String reason) {
        mShutdownUi.showShutdownUi(isReboot, reason);
        mShadeController.instantCollapseShade();
    }

    @Override
    public void disable(int displayId, int state1, int state2, boolean animate) {
        final boolean disabled = (state2 & DISABLE2_GLOBAL_ACTIONS) != 0;
        if (displayId != mContext.getDisplayId() || disabled == mDisabled) return;
        mDisabled = disabled;
        if (disabled) {
            mGlobalActionsDialog.dismissDialog();
        }
    }
}
```

### 48.8.3  GlobalActionsDialogLite

`GlobalActionsDialogLite` 大约有 3,150 行，实现了实际的电源菜单对话框：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/globalactions/
//   GlobalActionsDialogLite.java
// Window type: TYPE_STATUS_BAR_SUB_PANEL
// Layout mode: LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
```

该对话框根据设备能力动态构建操作列表：

```mermaid
graph TD
    subgraph "Power Menu Actions"
        PA["PowerAction<br/>(Power off)"]
        RA["RestartAction<br/>(Restart)"]
        EA["EmergencyAction<br/>(Emergency)"]
        LA["LockDownAction<br/>(Lockdown)"]
        BA["BugReportAction<br/>(Debug builds)"]
        SA["ScreenshotAction"]
    end
```

操作可用性取决于：

| 条件 | 效果 |
|---|---|
| 设备已配置 | 所有操作可用 |
| 锁屏显示 | 可能限制某些操作 |
| 用户锁定 | 更改锁定按钮文本 |
| 飞行模式 | 影响紧急拨号器 |
| 电话可用 | 控制紧急操作 |
| 调试构建 | 启用错误报告操作 |

### 48.8.4  ShutdownUi

当启动关机或重启时，`ShutdownUi` 会在系统关闭期间显示全屏进度动画。遮罩会立即收起，以防止在关机序列中进行交互。

### 48.8.5  电源菜单布局

多个布局类支持不同的屏幕配置：

```
GlobalActionsColumnLayout.java   -- Vertical column (phones, portrait)
GlobalActionsFlatLayout.java     -- Horizontal row
GlobalActionsGridLayout.java     -- Grid (tablets)
GlobalActionsLayoutLite.java     -- Base layout logic
GlobalActionsPowerDialog.java    -- Power-specific dialog variant
```

---
## 48.9  截图（Screenshots）

截图系统捕获屏幕内容，显示预览，并提供编辑/分享操作。

### 48.9.1  TakeScreenshotService（截图服务）

截图请求通过 `TakeScreenshotService`（绑定服务）从 `system_server` 到达：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/screenshot/
//   TakeScreenshotService.java
public class TakeScreenshotService extends Service {
    // Receives screenshot requests from PhoneWindowManager
    // Routes to appropriate handler (headless or interactive)
}
```

### 48.9.2  ScreenshotController（截图控制器）

`ScreenshotController`（Kotlin，使用 `@AssistedInject`）管理整个截图流程：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/screenshot/
//   ScreenshotController.kt
class ScreenshotController @AssistedInject internal constructor(
    appContext: Context,
    screenshotWindowFactory: ScreenshotWindow.Factory,
    viewProxyFactory: ScreenshotShelfViewProxy.Factory,
    screenshotNotificationsControllerFactory:
        ScreenshotNotificationsController.Factory,
    screenshotActionsControllerFactory:
        ScreenshotActionsController.Factory,
    actionExecutorFactory: ActionExecutor.Factory,
    private val screenshotSoundController: ScreenshotSoundController,
    private val uiEventLogger: UiEventLogger,
    private val imageExporter: ImageExporter,
    private val imageCapture: ImageCapture,
    private val scrollCaptureExecutor: ScrollCaptureExecutor,
    // ...
    @Assisted private val display: Display,
) : InteractiveScreenshotHandler {
```

### 48.9.3  截图流程（Screenshot Flow）

```mermaid
sequenceDiagram
    participant User
    participant PWM as PhoneWindowManager
    participant TSS as TakeScreenshotService
    participant SC as ScreenshotController
    participant IC as ImageCapture
    participant SW as ScreenshotWindow
    participant IE as ImageExporter
    participant NC as NotificationsController

    User->>PWM: Power + Volume Down
    PWM->>TSS: takeScreenshot()
    TSS->>SC: handleScreenshot()
    SC->>IC: captureDisplay()
    IC-->>SC: Bitmap
    SC->>SW: Show preview window
    SC->>SC: Play shutter sound
    SW->>User: Screenshot preview + actions
    alt User taps Share
        User->>SC: Share action
        SC->>IE: exportToMediaStore()
        IE-->>SC: URI
        SC->>NC: showShareNotification()
    else User taps Edit
        User->>SC: Edit action
        SC->>SC: Launch edit activity
    else Timeout
        SC->>IE: exportToMediaStore()
        IE-->>SC: URI
        SC->>NC: showSavedNotification()
    end
```

### 48.9.4  截图组件（Screenshot Components）

| 组件 | 作用 |
|---|---|
| `ImageCapture` / `ImageCaptureImpl` | 将屏幕内容捕获为 `Bitmap` |
| `ScreenshotWindow` | 管理预览覆盖窗口 |
| `ScreenshotShelfViewProxy` | 预览支架界面（缩略图 + 操作） |
| `ImageExporter` | 保存到 `MediaStore` |
| `ScreenshotNotificationsController` | 显示保存/分享通知 |
| `ScreenshotSoundController` | 播放相机快门声 |
| `ScrollCaptureExecutor` | 长/滚动截图捕获 |
| `ScreenshotDetectionController` | 通知应用已进行截图 |
| `MessageContainerController` | 显示工作资料消息 |
| `TimeoutHandler` | 超时后自动关闭 |
| `ScreenshotActionsController` | 管理操作按钮（分享、编辑） |
| `ActionIntentCreator` | 创建分享/编辑的 Intent |

### 48.9.5  长截图（Long Screenshots）

滚动捕获系统能够捕获超出可见视口的内容。`ScrollCaptureExecutor` 与应用的 `ScrollCaptureCallback` 通信，逐步捕获内容碎片，然后将它们拼接成一张图片。

### 48.9.6  跨资料截图（Cross-Profile Screenshots）

`ScreenshotCrossProfileService` 处理涉及托管资料内容的截图，使用 `ICrossProfileService` 跨用户边界代理操作。

---
## 48.10 多屏 SystemUI

现代 Android 支持多个显示屏幕（外部显示器、带双屏幕的折叠设备、汽车辅助屏幕）。SystemUI 必须在每个屏幕上渲染适当的用户界面。

### 48.10.1 PerDisplayRepository 模式

`PerDisplayRepository<T>` 模式（来自 `com.android.app.displaylib`）维护每个屏幕的组件实例：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/
//   PerDisplayRepositoriesModule.kt
@Module(
    includes = [PerDisplayCoroutineScopeRepositoryModule::class,
        DisplayComponentRepository::class]
)
interface PerDisplayRepositoriesModule {
    companion object {
        @SysUISingleton
        @Provides
        fun provideSysUiStateRepository(
            repositoryFactory: PerDisplayInstanceRepositoryImpl.Factory<SysUiState>,
            instanceProvider: SysUIStateInstanceProvider,
        ): PerDisplayRepository<SysUiState> {
            val debugName = "SysUiStatePerDisplayRepo"
            return repositoryFactory.create(debugName, instanceProvider)
        }
    }
}
```

`PerDisplayRepository<T>` 机制来自共享库 `com.android.app.displaylib`（`frameworks/libs/systemui/displaylib`）。像 `SysUiState` 这样的组件通过 `PerDisplayInstanceRepositoryImpl` 按屏幕进行跟踪，因此每个连接的屏幕都拥有自己的实例。在 Android 17 中，每个屏幕的 `SysUiState` 仓库由 `PerDisplayRepositoriesModule.provideSysUiStateRepository`（`frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/PerDisplayRepositoriesModule.kt`）无条件提供，不依赖于任何特性标志。

### 48.10.2 每屏状态栏

状态栏窗口控制器使用 `StatusBarWindowControllerStore` 来管理每个屏幕的实例：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/window/
  StatusBarWindowControllerStore.kt    -- Store for per-display controllers
  StatusBarWindowControllerImpl.java   -- Per-display window management
  StatusBarWindowStateController.kt    -- Per-display window state tracking
```

每个屏幕都拥有自己的状态栏窗口，并具有适当的边距（insets）和挖孔（cutout）处理。

### 48.10.3 每屏导航栏

`NavigationBarControllerImpl` 管理所有屏幕上的导航栏：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/
//   NavigationBarControllerImpl.java
@SysUISingleton
public class NavigationBarControllerImpl implements
        ConfigurationController.ConfigurationListener,
        NavigationModeController.ModeChangedListener,
        Dumpable, NavigationBarController {

    private final SparseArray<NavigationBar> mNavigationBars = new SparseArray<>();
    // SparseArray keyed by display ID
}
```

当添加新屏幕时，会调用 `createNavigationBar()`。当移除屏幕时，`removeNavigationBar()` 会进行清理。

### 48.10.4 屏幕子组件

`SystemUIDisplaySubcomponent`（Kotlin）通过自定义的 `@PerDisplaySingleton` 作用域提供屏幕范围内的依赖；参考构建通过 `ReferenceSysUIDisplaySubcomponent` 提供该组件：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/display/
  dagger/SystemUIDisplaySubcomponent.kt
  dagger/ReferenceSysUIDisplaySubcomponent.kt
  data/repository/DisplayComponentRepository.kt
```

每个屏幕都拥有自己的协程作用域、配置控制器以及一组屏幕感知的 UI 组件。

```mermaid
graph TD
    subgraph "SysUIComponent (process-wide)"
        DCS["DisplayComponentRepository"]
    end
    subgraph "Display 0 (primary)"
        SB0["StatusBarWindow"]
        NB0["NavigationBar"]
        SS0["SysUiState"]
    end
    subgraph "Display 1 (external)"
        SB1["StatusBarWindow"]
        NB1["NavigationBar"]
        SS1["SysUiState"]
    end
    DCS --> SB0
    DCS --> NB0
    DCS --> SS0
    DCS --> SB1
    DCS --> NB1
    DCS --> SS1
```

### 48.10.5 连接屏幕

`StatusBarConnectedDisplays` 标志控制状态栏功能是否扩展到已连接屏幕。启用后，会为每个屏幕创建一个 `HomeStatusBarComponent`（及其绑定的 `PhoneStatusBarView` 和 `HomeStatusBarViewModel`，参见第 48.2.3 节），每个都有自己的图标管道和可见性管理。该标志在 `PhoneStatusBarViewController` 中读取。

围绕这一功能的是一个较小的连接屏幕 UI 栈。`ConnectedDisplayInteractor`（`src/com/android/systemui/display/domain/interactor/ConnectedDisplayInteractor.kt`）公开一个 `connectedDisplayState` 数据流，当外部屏幕连接时报告 `CONNECTED`，当该屏幕还带有 `FLAG_SECURE` 时报告 `CONNECTED_SECURE`。`ConnectedDisplayIconViewModel`（`src/com/android/systemui/statusbar/systemstatusicons/connecteddisplay/ui/viewmodel/ConnectedDisplayIconViewModel.kt`）将该状态映射到状态栏的连接屏幕图标，而气泡本身则由 `status_bar_is_connected_display_chip_controlled_by_config` 控制。当首次插入屏幕时，`ExternalDisplayConnectionDialog`（`src/com/android/systemui/display/ui/view/ExternalDisplayConnectionDialog.kt`，启用 `enable_compose_external_display_dialog` 后使用 Compose 路径）询问用户是镜像还是扩展。每个屏幕的类由 `SystemUIDisplaySubcomponent` 和 `PerDisplaySystemUIModule`（`src/com/android/systemui/display/dagger/`）构建：该子组件是一个 `@PerDisplaySingleton` 作用域，在屏幕出现时创建，并在屏幕移除时取消其协程作用域，因此屏幕作用域的控制器会随屏幕一起销毁。
## 48.11 导航栏（Navigation Bar）

导航栏在屏幕底部（或侧面）提供系统导航控件。它支持三种模式：三按键模式、双按键模式以及全手势模式。

### 48.11.1 导航模式控制器（Navigation Mode Controller）

`NavigationModeController` 跟踪当前的导航模式，该模式由叠加包（overlay package）决定：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/
//   NavigationModeController.java
@SysUISingleton
public class NavigationModeController implements Dumpable {
    public interface ModeChangedListener {
        void onNavigationModeChanged(int mode);
    }
    // Reads navigation mode from overlay applied to
    // com.android.internal.R.integer.config_navBarInteractionMode
}
```

这三种模式在 `WindowManagerPolicyConstants` 中定义：

| 模式 | 常量 | 描述 |
|---|---|---|
| 三按键 | `NAV_BAR_MODE_3BUTTON` | 返回键、主页键、最近任务键 |
| 双按键 | `NAV_BAR_MODE_2BUTTON` | 返回手势 + 主页横条 |
| 全手势 | `NAV_BAR_MODE_GESTURAL` | 全手势导航 |

### 48.11.2 导航栏视图（NavigationBarView）

`NavigationBarView` 是导航栏的根视图：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/views/
//   NavigationBarView.java
public class NavigationBarView extends FrameLayout {
    // Contains ButtonDispatchers for Home, Back, Recents
    // Manages rotation, layout direction, and button visibility
}
```

该视图使用 `ButtonDispatcher` 来抽象不同按钮实现（物理按钮、软件按钮或手势目标）的按钮行为：

```mermaid
graph TD
    NBV["NavigationBarView"]
    NBV --> NBIV["NavigationBarInflaterView<br/>(inflates button layout)"]
    NBIV --> BD_Back["ButtonDispatcher<br/>(Back)"]
    NBIV --> BD_Home["ButtonDispatcher<br/>(Home)"]
    NBIV --> BD_Recents["ButtonDispatcher<br/>(Recents)"]
    NBIV --> BD_IME["ContextualButton<br/>(IME Switcher)"]
    NBIV --> BD_Rotate["ContextualButton<br/>(Rotation Suggestion)"]
    NBIV --> BD_A11y["ContextualButton<br/>(Accessibility)"]
```

### 48.11.3 导航栏布局解析器（NavigationBarInflaterView）

按钮布局由 `NavigationBarInflaterView` 解析的字符串规范定义：

```
// Default 3-button layout spec:
"back[1.0];home;recent[1.0]"

// 2-button layout spec:
"back[1.0];home;contextual[1.0]"

// Gestural layout (minimal):
"home_handle"
```

这使得 OEM 可以通过叠加包自定义按钮顺序和尺寸。

### 48.11.4 手势导航（Gesture Navigation）

在手势模式下，导航栏被替换为一条细小的主页指示条。导航手势由 `EdgeBackGestureHandler` 处理：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/
//   gestural/EdgeBackGestureHandler.java
public class EdgeBackGestureHandler implements DisplayManager.DisplayListener,
        NavigationModeController.ModeChangedListener {
    // Handles edge swipe gestures for back navigation
    // Manages gesture exclusion zones
    // Integrates with predictive back animation
}
```

手势系统：

```mermaid
graph TD
    subgraph "Gesture Navigation"
        EBG["EdgeBackGestureHandler"]
        EBG --> ML["ML Classifier<br/>(BackGestureTfClassifierProvider)"]
        EBG --> BP["BackPanelController<br/>(visual feedback)"]
        EBG --> WM["WindowManager<br/>(gesture exclusion)"]
        EBG --> FC["FalsingCollector<br/>(prevent false triggers)"]
    end
```

边缘返回手势检测：

1. 处理程序为显示边缘注册一个输入监视器
2. 当触摸在边缘区域（通常为 24dp）内开始时，开始跟踪
3. TensorFlow Lite 分类器评估该手势是返回滑动还是应用手势（例如抽屉打开）
4. 如果分类为返回，`BackPanelController` 显示视觉箭头
5. 手势作为 `BackEvent` 分发给焦点窗口
6. 如果启用了预测性返回，应用可以做出动画响应

### 48.11.5 显示返回手势处理器（DisplayBackGestureHandler）

为了支持多屏幕显示，`DisplayBackGestureHandler` 封装了每个显示的手势处理：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/
//   gestural/DisplayBackGestureHandler.kt
// Per-display back gesture handling
```

### 48.11.6 导航栏过渡（NavigationBarTransitions）

`NavigationBarTransitions` 管理导航栏在模式之间的视觉过渡：

```
// Transition modes:
MODE_OPAQUE         -- Solid background (default)
MODE_SEMI_TRANSPARENT  -- Partially transparent
MODE_TRANSLUCENT    -- Fully transparent with scrim
MODE_LIGHTS_OUT     -- Dimmed (immersive mode)
MODE_TRANSPARENT    -- Fully transparent
```

### 48.11.7 任务栏集成（Taskbar Integration）

在大屏幕（平板、折叠屏）上，传统的导航栏可能被启动器（Launcher）提供的任务栏取代。SystemUI 中的 `TaskbarDelegate` 与启动器提供的任务栏进行协调：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/
//   TaskbarDelegate.java
public class TaskbarDelegate implements // ...
    // Routes navigation bar callbacks to the Launcher taskbar
    // Falls back to traditional nav bar when Launcher is unavailable
```

`enableTaskbarOnPhones` 特性标志控制任务栏是否也可在手机形态上使用。
## 48.12 Monet / 动态色彩 / Material You

Android 12引入了 **Material You**，这是一种设计语言，整个系统 UI 的色彩调色板源自用户的壁纸。其背后的引擎称为 **Monet** —— 这是一个色彩科学管线，从 `WallpaperColors` 提取种子颜色，通过 Material Color Utilities 库生成色调调色板，并将生成的色彩作为构造的资源叠加层应用于每个软件包。

### 48.12.1 端到端管线

```mermaid
graph TB
    subgraph "Wallpaper Stack"
        WP[WallpaperManager]
        WC["WallpaperColors<br/>Primary / Secondary / Tertiary<br/>+ allColors population map"]
    end

    subgraph "SystemUI -- ThemeOverlayController"
        TOC["ThemeOverlayController<br/>CoreStartable"]
        SEED["getSeedColor()<br/>ColorScheme.getSeedColors()"]
        CS_DARK["ColorScheme<br/>(dark)"]
        CS_LIGHT["ColorScheme<br/>(light)"]
        FAB["FabricatedOverlay x3<br/>accent / neutral / dynamic"]
    end

    subgraph "Monet Library"
        HCT["Hct.fromInt(seed)"]
        SCHEME["DynamicScheme<br/>TonalSpot / Vibrant /<br/>Expressive / Neutral / ..."]
        TP["TonalPalette<br/>13 shade stops<br/>0..1000"]
    end

    subgraph "OverlayManager"
        OM["OverlayManagerService"]
        RES["android.R.color.system_*"]
    end

    subgraph "All Apps"
        APPS["Apps read<br/>system_accent1_500,<br/>system_neutral1_100, ..."]
    end

    WP -->|"onColorsChanged"| TOC
    TOC --> SEED
    SEED --> HCT
    HCT --> SCHEME
    SCHEME --> TP
    TP --> CS_DARK
    TP --> CS_LIGHT
    CS_DARK --> FAB
    CS_LIGHT --> FAB
    TOC -->|"applyCurrentUserOverlays()"| OM
    FAB --> OM
    OM -->|"registerFabricatedOverlay"| RES
    RES --> APPS
```

### 48.12.2 色彩提取 —— 种子选择

`ColorScheme.getSeedColors()` 实现了 Monet 种子选择算法。给定 `WallpaperColors`（包含所有量化的颜色及其数量数据），它会：

1. **构建色相直方图** —— 360 个槽位，每个槽位累积该色相颜色的比例。
2. **对每种颜色评分**，依据色相比例（70%）与距 49.0 目标的色度距离（30%）的加权组合。
3. **过滤低色度颜色**（色度 < 5），这些颜色会产生灰色主题。
4. **选择色相相异的种子** —— 迭代地将最小色相距离从 90 度降低到 15 度，最多选取 4 个种子。
5. **若不存在合适的颜色，则回退到 `GOOGLE_BLUE`（0xFF1b6ef3）**。

```java
// frameworks/libs/systemui/monet/src/com/android/systemui/monet/ColorScheme.java
public static List<Integer> getSeedColors(WallpaperColors wallpaperColors, boolean filter) {
    // ...
    // Score: 0.7 * hueProportion + 0.3 * (chroma - 48)
    // Iterative hue-distance selection from 90° down to 15°
    // Fallback: GOOGLE_BLUE
}
```

对于量化数量为零的动态壁纸，该方法直接信任三个主要颜色的顺序，仅按最小色度进行过滤。

### 48.12.3 ColorScheme 类

`ColorScheme` 包装了 Material Color Utilities 的 `DynamicScheme`，并公开了六个 `TonalPalette` 实例：

```java
// frameworks/libs/systemui/monet/src/com/android/systemui/monet/ColorScheme.java
@Deprecated  // migrating to MaterialDynamicColors
public class ColorScheme {
    private final TonalPalette mAccent1;   // primaryPalette
    private final TonalPalette mAccent2;   // secondaryPalette
    private final TonalPalette mAccent3;   // tertiaryPalette
    private final TonalPalette mNeutral1;  // neutralPalette
    private final TonalPalette mNeutral2;  // neutralVariantPalette
    private final TonalPalette mError;     // errorPalette
}
```

每个调色板通过 Material 库的 `TonalPalette` 从 `Hct`（色相-色度-色调）色彩空间构建。该类根据 `ThemeStyle` 将工作委托给特定样式的 `DynamicScheme`：

| ThemeStyle | DynamicScheme | 特征 |
|---|---|---|
| `TONAL_SPOT` | `SchemeTonalSpot` | 默认 —— 平衡，适中色度 |
| `VIBRANT` | `SchemeVibrant` | 较高色度，获得更鲜明的颜色 |
| `EXPRESSIVE` | `SchemeExpressive` | 最大色度变化 |
| `SPRITZ` | `SchemeNeutral` | 低饱和度，柔和 |
| `RAINBOW` | `SchemeRainbow` | 全色相旋转 |
| `FRUIT_SALAD` | `SchemeFruitSalad` | 有趣的多色相 |
| `CONTENT` | `SchemeContent` | 忠实于源图像 |
| `MONOCHROMATIC` | `SchemeMonochrome` | 单色相灰度 |
| `CMF` | `SchemeCmf` | Android 17 新增 —— 色彩-材质-表面处理方案 |
| `CLOCK` | `SchemeClock` | 锁屏时钟的自定义 SystemUI 方案 |
| `CLOCK_VIBRANT` | `SchemeClockVibrant` | 高色度的时钟变体 |

Android 17 还推进了 Material 库：`ColorScheme` 现在从 *列表* 的种子 `Hct` 值（多种子支持）和一个 `SpecVersion`（当前默认值为 `SPEC_2026`）构建每个 `DynamicScheme`，而不是在旧规范下使用单个种子。

### 48.12.4 TonalPalette 和色调停止点

每个 `TonalPalette` 包含 13 个色调停止点：

```java
// frameworks/libs/systemui/monet/src/com/android/systemui/monet/TonalPalette.java
public static final List<Integer> SHADE_KEYS =
    Arrays.asList(0, 10, 50, 100, 200, 300, 400, 500, 600, 700, 800, 900, 1000);
```

色调 0 为白色，色调 1000 为黑色。`getAtTone(shade)` 方法通过 `(1000 - shade) / 10` 将 0-1000 范围映射到 Material 库的 0-100 色调刻度。这会产生 Android 的 `system_accent1_0` 到 `system_accent1_1000` 资源颜色。

### 48.12.5 ThemeOverlayController —— 编排器

`ThemeOverlayController` 是一个 `CoreStartable`，它将壁纸更改检测、色彩方案生成和叠加层应用连接起来：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/theme/
//   ThemeOverlayController.java
@SysUISingleton
public class ThemeOverlayController implements CoreStartable, Dumpable {
    // Key fields:
    protected ColorScheme mColorScheme;
    protected int mMainWallpaperColor = Color.TRANSPARENT;
    private int mThemeStyle = ThemeStyle.TONAL_SPOT;
    private double mContrast = 0.0;
    private FabricatedOverlay mAccentOverlay;
    private FabricatedOverlay mNeutralOverlay;
    private FabricatedOverlay mDynamicOverlay;
}
```

**在 `start()` 上注册的监听器：**

| 监听器 | 目的 |
|---|---|
| `WallpaperManager.OnColorsChangedListener` | 检测所有用户的壁纸颜色更改 |
| `SecureSettings` ContentObserver | 检测 `THEME_CUSTOMIZATION_OVERLAY_PACKAGES` 更改 |
| `UserTracker.Callback` | 在用户切换时重新评估 |
| `UiModeManager.ContrastChangeListener` | 对比度级别更改时重新评估 |
| `ACTION_PROFILE_ADDED` 的 `BroadcastReceiver` | 将叠加层应用于新的托管配置文件 |
| `ACTION_WALLPAPER_CHANGED` 的 `BroadcastReceiver` | 重新启用颜色事件接受 |
| `KeyguardTransitionInteractor`（睡眠状态） | 延迟处理直到屏幕关闭 |

### 48.12.6 颜色事件延迟

控制器使用复杂的延迟机制来避免在用户使用过程中发生突兀的颜色更改。当用户正在查看屏幕时，颜色事件将被抑制，直到显示器关闭：

```mermaid
sequenceDiagram
    participant WM as WallpaperManager
    participant TOC as ThemeOverlayController
    participant KTI as KeyguardTransitionInteractor
    participant OMS as OverlayManagerService

    WM->>TOC: onColorsChanged(colors, userId)
    alt Screen is ON and acceptColorEvents=false
        TOC->>TOC: mDeferredWallpaperColors.put(userId, colors)
        Note over TOC: "Deferred until screen off"
    else acceptColorEvents=true
        TOC->>TOC: mAcceptColorEvents = false
        TOC->>TOC: handleWallpaperColors()
        TOC->>TOC: reevaluateSystemTheme()
    end

    KTI-->>TOC: isFinishedIn(DOZING) = true
    TOC->>TOC: Process deferred colours
    TOC->>TOC: createOverlays(seedColor)
    TOC->>OMS: applyCurrentUserOverlays()
```

壁纸选择器在 `ACTION_WALLPAPER_CHANGED` 广播上设置 `EXTRA_FROM_FOREGROUND_APP=true`，这会将 `mAcceptColorEvents` 重置为 `true` —— 因此用户发起的更改会立即生效。

### 48.12.7 叠加层的创建与应用

`createOverlays()` 方法生成三个构造的叠加层：

```java
private void createOverlays(int color) {
    mDarkColorScheme = new ColorScheme(color, true, mThemeStyle, mContrast);
    mLightColorScheme = new ColorScheme(color, false, mThemeStyle, mContrast);

    mAccentOverlay = newFabricatedOverlay("accent");
    assignColorsToOverlay(mAccentOverlay, DynamicColors.getAllAccentPalette(), false);

    mNeutralOverlay = newFabricatedOverlay("neutral");
    assignColorsToOverlay(mNeutralOverlay, DynamicColors.getAllNeutralPalette(), false);

    mDynamicOverlay = newFabricatedOverlay("dynamic");
    assignColorsToOverlay(mDynamicOverlay, DynamicColors.getAllDynamicColorsMapped(), false);
    assignColorsToOverlay(mDynamicOverlay, DynamicColors.getFixedColorsMapped(), true);
    assignColorsToOverlay(mDynamicOverlay, DynamicColors.getCustomColorsMapped(), false);
}
```

对于主题（非固定）颜色，每个资源都有 `_light` 和 `_dark` 变体：

```java
overlay.setResourceValue(prefix + "_light", TYPE_INT_COLOR_ARGB8,
    p.second.getArgb(mLightColorScheme.getMaterialScheme()), null);
overlay.setResourceValue(prefix + "_dark", TYPE_INT_COLOR_ARGB8,
    p.second.getArgb(mDarkColorScheme.getMaterialScheme()), null);
```

固定颜色（例如 `primaryFixed`）没有深/亮变体，仅使用亮色方案。

### 48.12.8 DynamicColors 令牌映射

`DynamicColors` 类生成完整的颜色令牌集：

```java
// frameworks/libs/systemui/monet/src/com/android/systemui/monet/DynamicColors.java
public class DynamicColors {
    // Palette colours: accent1_0..1000, accent2_*, accent3_*, neutral1_*, neutral2_*
    public static List<Pair<String, DynamicColor>> getAllAccentPalette();
    public static List<Pair<String, DynamicColor>> getAllNeutralPalette();

    // Material Dynamic Colors: primary, onPrimary, primaryContainer, ...
    public static List<Pair<String, DynamicColor>> getAllDynamicColorsMapped();

    // Fixed colours: primaryFixed, secondaryFixed, ...
    public static List<Pair<String, DynamicColor>> getFixedColorsMapped();

    // Custom SystemUI-specific colours
    public static List<Pair<String, DynamicColor>> getCustomColorsMapped();
}
```

令牌名称以前缀 `android:color/system_` 映射到 Android 资源名称。例如，`accent1_500` 变为 `android:color/system_accent1_500`。

### 48.12.9 ThemeOverlayApplier —— 事务

`ThemeOverlayApplier` 接收构造的叠加层，并通过 `OverlayManager` 在单个原子事务中应用它们：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/theme/
//   ThemeOverlayApplier.java
@SysUISingleton
public class ThemeOverlayApplier implements Dumpable {
    // Overlay categories applied in order:
    static final List<String> THEME_CATEGORIES = Lists.newArrayList(
        OVERLAY_CATEGORY_SYSTEM_PALETTE,    // Tonal palette
        OVERLAY_CATEGORY_ICON_LAUNCHER,     // Launcher icons
        OVERLAY_CATEGORY_SHAPE,             // Adaptive icon shape
        OVERLAY_CATEGORY_FONT,              // System font
        OVERLAY_CATEGORY_ACCENT_COLOR,      // Accent colour
        OVERLAY_CATEGORY_DYNAMIC_COLOR,     // Dynamic Material colours
        OVERLAY_CATEGORY_ICON_ANDROID,      // Framework icons
        OVERLAY_CATEGORY_ICON_SYSUI,        // SystemUI icons
        OVERLAY_CATEGORY_ICON_SETTINGS,     // Settings icons
        OVERLAY_CATEGORY_ICON_THEME_PICKER  // Theme picker icons
    );
}
```

应用器首先禁用受影响类别中所有当前启用的叠加层，然后注册新的构造叠加层，并启用它们 —— 所有这些都在单个 `OverlayManagerTransaction` 中完成，以最小化配置更改。

`SYSTEM_USER_CATEGORIES` 中的类别同时应用于当前用户和用户 0（系统用户），确保 SystemUI 和框架进程看到正确的颜色。

### 48.12.10 设置集成

主题自定义存储在 `Settings.Secure.THEME_CUSTOMIZATION_OVERLAY_PACKAGES` 中，作为 JSON 对象：

```json
{
  "android.theme.customization.system_palette": "1b6ef3",
  "android.theme.customization.accent_color": "1b6ef3",
  "android.theme.customization.color_source": "home_wallpaper",
  "android.theme.customization.theme_style": "TONAL_SPOT",
  "android.theme.customization.color_both": "1",
  "_applied_timestamp": 1234567890
}
```

`ThemeOverlayController` 监视此设置，并在每次更改时重新评估。当壁纸更改且未选择预设颜色时，它会自动更新此设置，记录颜色源和时间戳。

### 48.12.11 硬件默认颜色

从 Android 15 开始，`hardwareColorStyles` 标志允许 OEM 在设置向导期间提供设备特定的默认颜色调色板。在设备配置之前，控制器会读取硬件默认值（种子颜色 + 样式 + 源）并将其持久化作为初始主题设置。

### 48.12.12 对比度支持

`ThemeOverlayController` 与 `UiModeManager.getContrast()` 集成，以应用 Material Design 对比度级别。当用户在辅助功能设置中更改显示对比度时，控制器会收到回调，将新的对比度值传递给 `ColorScheme`，并重新生成叠加层：

```java
// In ColorScheme constructor:
new ColorScheme(seed, isDark, mThemeStyle, mContrast)
// mContrast flows through to DynamicScheme's contrastLevel parameter
```

这会调整色调映射，使前景/背景颜色对保持所选的对比度比率。

### 48.12.13 关键源代码路径（Monet）

| 路径 | 描述 |
|---|---|
| `frameworks/libs/systemui/monet/src/com/android/systemui/monet/ColorScheme.java` | 种子选择，调色板生成 |
| `frameworks/libs/systemui/monet/src/com/android/systemui/monet/TonalPalette.java` | 13 步色调调色板包装器 |
| `frameworks/libs/systemui/monet/src/com/android/systemui/monet/DynamicColors.java` | 令牌到 DynamicColor 的映射 |
| `frameworks/libs/systemui/monet/src/com/android/systemui/monet/CustomDynamicColors.java` | SystemUI 特定的自定义令牌 |
| `frameworks/libs/systemui/monet/src/com/android/systemui/monet/Shades.java` | 旧版色调生成 |
| `frameworks/libs/systemui/monet/src/com/android/systemui/monet/SchemeClock.java` | 表盘颜色方案 |
| `frameworks/libs/systemui/monet/src/com/android/systemui/monet/SchemeClockVibrant.java` | 鲜艳的时钟变体 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/theme/ThemeOverlayController.java` | 编排器（CoreStartable） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/theme/ThemeOverlayApplier.java` | OverlayManager 事务 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/theme/ThemeModule.java` | Dagger 模块 |

---
## 48.13 窗口管理器 Shell 深度剖析（Window Manager Shell Deep Dive）

第 48.1.2 节提到 SystemUI 从名为 `WMComponent` 的独立 Dagger 子组件接收“Shell 接口（shell interfaces）”——`Pip`、`SplitScreen`、`Bubbles`、`ShellTransitions`。该子组件以及这些接口背后的代码位于自己的 AOSP 库 `frameworks/base/libs/WindowManager/Shell` 中，在整个代码库中被称为 *WM Shell*（Java 包 `com.android.wm.shell`）。本节将介绍 WM Shell 是什么、它如何与 SystemUI 集成，以及它的每个功能子包如何映射到用户在屏幕上看到的多窗口体验。

### 48.13.1 Shell 是一个库，而非一个进程（Shell Is a Library, Not a Process）

“Shell”这个名称可能会产生误导。WM Shell **不**作为独立进程运行——`ps` 中没有 `wm_shell` 条目。它是一个 Java 库（`frameworks/base/libs/WindowManager/Shell/Android.bp` 中的 `wm_shell-sources` 文件组），SystemUI APK 静态链接并将其加载到自己的进程中。“Shell”这个名称反映了其概念角色：作为 `WindowManagerService` 核心的“外壳（shell）”，为窗口功能提供策略和 UI，而不给 `system_server` 增加负担。

这种划分有其具体原因。多窗口用户体验（PIP 窗口、分屏分割线、自由形式窗口装饰、气泡徽章）需要渲染视图（Views）、监听手势并响应配置变化——这些工作自然属于前台 UI 进程而非系统服务器。SystemUI 已经是一个长生命周期的前台进程，具备渲染、输入和 IPC 基础设施，因此 Shell 库依托于它。在 Wear、TV 或 Auto 上，不同的 SystemUI 变体链接了不同形态的 Shell 模块（见 48.13.7），但加载机制相同。

```mermaid
flowchart LR
    subgraph SystemServer["system_server process"]
        WMS["WindowManagerService<br/>(window tree, layout)"]
        ATM["ActivityTaskManagerService"]
        ITaskOrg["ITaskOrganizerController<br/>(Binder)"]
        WMS --> ITaskOrg
        ATM --> WMS
    end
    subgraph SystemUI["systemui process"]
        WMComponent["WMComponent<br/>(Dagger subcomponent)"]
        ShellInterface["ShellInterface<br/>(lifecycle facade)"]
        ShellTaskOrg["ShellTaskOrganizer<br/>(extends TaskOrganizer)"]
        Features["pip/<br/>splitscreen/<br/>bubbles/<br/>freeform/<br/>desktopmode/<br/>onehanded/<br/>recents/<br/>transition/<br/>startingsurface"]
        SysUI["SysUI components<br/>(WMShell adapter, QS, NotifShade, ...)"]
        WMComponent --> ShellInterface
        WMComponent --> ShellTaskOrg
        WMComponent --> Features
        ShellInterface --> SysUI
        Features --> SysUI
    end
    ShellTaskOrg <-.Binder.-> ITaskOrg
```

右侧进程加载整个 Shell 库；左侧进程拥有窗口存在状态的权威数据源。它们通过一个 Binder 接口（`ITaskOrganizerController`）外加少量事件监听器进行通信。

### 48.13.2 WMComponent：Shell 的 Dagger 边界（WMComponent: Shell's Dagger Boundary）

WM Shell 通过 `WMComponent` Dagger 子组件向 SystemUI 暴露一个严格定义的表面：

```java
// Source: frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/
//   dagger/WMComponent.java:56
@WMSingleton
@Subcomponent(modules = {WMShellModule.class})
public interface WMComponent {

    default void init() {
        getShell().onInit();
    }

    // Interfaces provided to SysUI
    @WMSingleton ShellInterface getShell();
    @WMSingleton Optional<OneHanded> getOneHanded();
    @WMSingleton Optional<Pip> getPip();
    @WMSingleton Optional<SplitScreen> getSplitScreen();
    @WMSingleton Optional<Bubbles> getBubbles();
    @WMSingleton Optional<TaskViewFactory> getTaskViewFactory();
    @WMSingleton ShellTransitions getShellTransitions();
    @WMSingleton KeyguardTransitions getKeyguardTransitions();
    @WMSingleton Optional<StartingSurface> getStartingSurface();
    @WMSingleton Optional<DisplayAreaHelper> getDisplayAreaHelper();
    @WMSingleton Optional<RecentTasks> getRecentTasks();
    @WMSingleton Optional<BackAnimation> getBackAnimation();
    @WMSingleton Optional<DesktopMode> getDesktopMode();
    @WMSingleton Optional<AppZoomOut> getAppZoomOut();
    @WMSingleton Optional<AppHandles> getAppHandles();
    // ... plus a few injector methods for field injection
}
```

该签名体现了两个设计规则：

- **几乎所有内容都是 `Optional<>`**。PIP 仅存在于允许其存在的形态因子上。分屏在手表上不存在。`RecentTasks` 在手机上存在，但由 Launcher 消费，而非 SystemUI 直接使用。将每个功能包装在 `Optional` 中，使得同一套 SystemUI 代码库可以在手机、平板、电视、Wear 和 Auto 上构建。
- **该组件列出的是 Dagger 模块（modules），而非类（classes）**。`WMComponent` 安装了 `WMShellModule`。电视变体 `TvWMComponent` 则安装了 `TvWMShellModule`，后者为相同的 `Pip`/`Bubbles` 等接口绑定了不同的实现。与 SystemUI 的接口约定相同；实现则因形态因子而异。

`@WMSingleton` 作用域确保每个功能在 Shell 中只有一个实例。`WMSingleton` 是 `WMSingleton.java` 中定义的自定义 Dagger 作用域——它*不是* `@Singleton`，因为 SysUI 侧有自己的 `@SysUISingleton`，两个作用域需要在同一进程中共存而不冲突。

### 48.13.3 ShellInterface：生命周期外观（ShellInterface: The Lifecycle Facade）

大多数功能位于各自类型背后，但整个 Shell 通过一个名为 `ShellInterface` 的单一外观暴露：

```java
// Source: frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/
//   sysui/ShellInterface.java:34
public interface ShellInterface {
    default void onInit() {}
    default void onConfigurationChanged(Configuration newConfiguration) {}
    default void onKeyguardVisibilityChanged(boolean visible, boolean occluded,
            boolean animatingDismiss) {}
    default void onKeyguardDismissAnimationFinished() {}
    default void onUserChanged(int newUserId, @NonNull Context userContext) {}
    default void onUserProfilesChanged(@NonNull List<UserInfo> profiles) {}
    default void addDisplayImeChangeListener(DisplayImeChangeListener listener,
            Executor executor) {}
    default void removeDisplayImeChangeListener(DisplayImeChangeListener listener) {}
    // ... handles shell commands, dumps, etc.
}
```

该接口镜像了 SystemUI 已经跟踪的生命周期事件（锁屏可见性、用户变更、配置变更、输入法（IME）位置）。其实现是 `ShellController`，它将这些事件分发到每个已注册的 Shell 功能。

这种结构意味着 Shell 不会轮询 SystemUI；而是 SystemUI *推送*状态变化。SysUI 侧的适配器是 `com.android.systemui.wmshell.WMShell`，一个 `@SysUISingleton CoreStartable`，其 `start()` 方法将 SystemUI 发出的每个 SystemUI 信号——`KeyguardStateController`、`WakefulnessLifecycle`、`ConfigurationController`、`UserTracker`、`CommandQueue`——连接到对应的 `ShellInterface` 方法。

### 48.13.4 ShellInit：有序初始化（ShellInit: Ordered Initialization）

由 Dagger 注入的库具有已知的*构造*顺序（由依赖图驱动），但 Dagger 不保证已知的*初始化*顺序。`ShellInit` 增加了这种保证：

```java
// Source: frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/
//   sysui/ShellInit.java:62
public <T extends Object> void addInitCallback(Runnable r, T instance) {
    if (mHasInitialized) {
        if (Build.isDebuggable()) {
            // All callbacks must be added prior to the Shell being initialized
            throw new IllegalArgumentException("Can not add callback after init");
        }
        return;
    }
    final String className = instance.getClass().getSimpleName();
    mInitCallbacks.add(new Pair<>(className, r));
    ProtoLog.v(WM_SHELL_INIT, "Adding init callback for %s", className);
}

@VisibleForTesting
public void init() {
    ProtoLog.v(WM_SHELL_INIT, "Initializing Shell Components: %d", mInitCallbacks.size());
    SurfaceControl.setDebugUsageAfterRelease(true);
    // Init in order of registration
    for (int i = 0; i < mInitCallbacks.size(); i++) {
        final Pair<String, Runnable> info = mInitCallbacks.get(i);
        final long t1 = SystemClock.uptimeMillis();
        info.second.run();
        final long t2 = SystemClock.uptimeMillis();
        ProtoLog.v(WM_SHELL_INIT, "\t%s init took %dms", info.first, (t2 - t1));
    }
    mInitCallbacks.clear();
    mHasInitialized = true;
}
```

每个 Shell 组件在其构造函数中注入 `ShellInit` 并调用 `addInitCallback(this::onInit, this)`。由于 Dagger 按叶子优先的方式构造图，回调会自动按依赖顺序排列。当 `WMComponent.init()` 稍后触发 `getShell().onInit()` 时，`ShellController` 会调用 `ShellInit.init()`，后者按注册顺序清空队列。每个组件的初始化时间会通过 ProtoLog（见 48.13.10）记录，以便在跟踪中看到 Shell 启动成本的回归。

在调试版本中，如果在 `init()` 之后添加回调会抛出异常。这是一种有意的保护：延迟初始化通常意味着某个功能是通过主线程上的懒注入构造的，而不是在组件构建时，这会破坏依赖顺序启动。

### 48.13.5 ShellTaskOrganizer：通往窗口管理器的桥梁（ShellTaskOrganizer: The Bridge to WindowManager）

Shell 功能需要*观察*和*操作*系统的任务树：PIP 需要知道任务何时进入画中画模式，分屏需要在其分割线下重新父级化任务，过渡需要检查刚刚出现的内容。`system_server` 的 `ActivityTaskManagerService` 通过 `TaskOrganizer` API 暴露了该观察表面，而 `ShellTaskOrganizer` 是 Shell 对该 API 的单一实现：

```java
// Source: frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/
//   ShellTaskOrganizer.java:90
public class ShellTaskOrganizer extends TaskOrganizer {
    // ...
    public ShellTaskOrganizer(ShellInit shellInit, /* ... */) {
        super(/* ... */);
        // wait to register until Transitions is initialized
        shellInit.addInitCallback(this::onInit, this);
    }

    @Override
    public List<TaskAppearedInfo> registerOrganizer() {
        synchronized (mLock) {
            final List<TaskAppearedInfo> taskInfos = super.registerOrganizer();
            // ... rebroadcast current tasks to Shell listeners
            return taskInfos;
        }
    }
}
```

`TaskOrganizer` 是一个 AOSP 内部的 Binder 接口。当 Shell 调用 `registerOrganizer()` 时，`system_server` 开始将 `onTaskAppeared`/`onTaskInfoChanged`/`onTaskVanished` 回调推送到 Shell 进程。Shell 维护单一注册——PIP 和分屏等功能不会各自注册自己的 `TaskOrganizer`；它们通过功能特定的监听器接口订阅 `ShellTaskOrganizer`。这样保持了 IPC 通道的狭窄性，并避免了同一窗口事件的重复通知。

### 48.13.6 功能子包（Per-Feature Subpackages）

Shell 将每个多窗口体验组织到自己的包中。下表将可见功能映射到其源码位置：

| `com.android.wm.shell.` 下的包 | 用户看到的内容 |
|-------------------------------|---------------|
| `pip/`, `pip2/` | 画中画视频窗口。`pip2` 是旧版 `pip` 包的分阶段重写。 |
| `splitscreen/` | 并排或上下分屏，带有中央拖动分割线。 |
| `bubbles/` | 浮动会话气泡 + 气泡栏。 |
| `freeform/` | 大屏幕上的自由浮动、可调整大小的窗口。 |
| `desktopmode/` | 连接外显的桌面模式，带有多个可见的应用窗口。 |
| `onehanded/` | 单手模式，将屏幕内容向下拖动。 |
| `back/` | 预测性返回动画（系统级与跨 Activity）。 |
| `transition/` | 由 Shell 驱动的跨 Activity/跨任务过渡。 |
| `startingsurface/` | 应用闪屏和快照起始窗口。 |
| `recents/` | 提供给 Launcher 的最近任务数据源。 |
| `windowdecor/` | 自由形式和桌面窗口的标题栏/手柄。 |
| `compatui/` | 因调整大小而重启和宽高比不匹配时的按钮。 |
| `taskview/` | 可复用的 `TaskView` 视图，用于在另一个窗口内托管一个任务。 |
| `unfold/` | 折叠屏展开/合拢动画管道。 |
| `activityembedding/` | Jetpack ActivityEmbedding 宿主办端支持。 |
| `keyguard/` | `KeyguardTransitions`——Shell 涉及锁屏显示/隐藏动画的部分。 |
| `apptoweb/` | 嵌入式浏览的网页链接启动辅助工具。 |
| `appzoomout/` | 用于 Recents 的缩小版应用概览。 |
| `hidedisplaycutout/` | 允许应用将屏幕挖孔隐藏为黑条。 |
| `crashhandling/` | AppCrash 期间覆盖在表面的崩溃层。 |

每个子包拥有自己的模型、UI（通常是渲染在 Shell 拥有的窗口内的 Compose 或 View 树）以及 `WMComponent` 中的公开接口。跨包交互通过 Shell 内部的契约（`Transitions`、`ShellTaskOrganizer` 监听器、`ShellController` 回调）进行，而非直接调用——同样的隔离纪律使得 `WMComponent` 的表面最小化，在库内部也得以贯彻。

### 48.13.7 形态因子变体：WMShellModule vs TvWMShellModule（Form-Factor Variants: WMShellModule vs TvWMShellModule）

相同的 `WMComponent` 接口由不同的 Dagger 模块满足，具体取决于构建目标。最大的模块是 `WMShellModule`（~手机/平板/折叠屏行为）；电视版本使用 `TvWMShellModule`，它绑定了电视特定的 PIP、电视风格的过渡，并禁用了不适用的功能（分屏、自由形式）。电视变体通过 `TvWMComponent` 选择：

```blueprint
// Conceptually:
//   WMComponent       includes WMShellModule
//   TvWMComponent     includes TvWMShellModule
```

SystemUI 构建根据其产品风格选择其中一个。Wear 和 Auto 以相同方式接入自己的变体。发布自定义形态因子的 OEM（Chromebook、AR 头显等）通常会添加另一个子组件，而不是分叉 Shell 库，因为每个变体仍然受益于基础 `WMShellModule` 中的上游功能工作。

基础模块 `WMShellBaseModule` 在所有变体之间共享，大约 1200 行：它绑定了传输层（`ShellExecutor`、`HandlerThread`、`Choreographer`）、横切服务（`ShellInit`、`ShellController`、`ShellCommandHandler`、`ProtoLogController`、`ShellTaskOrganizer`、`Transitions`、`DisplayController`）以及每个形态因子都需要的一长串提供者（返回动画、拖放、闪屏、IME 位置跟踪）。

### 48.13.8 过渡：从 Shell 驱动动画（Transitions: Driving Animations from Shell）

在 Android 12 之前，跨 Activity 动画由 `system_server` 驱动，其中硬编码的动画内置在 `WindowManagerService` 中。现代模型将*动画实现*移入 Shell，而 `system_server` 仍拥有*启动动画的决策权*。相关基础设施位于 `com.android.wm.shell.transition.Transitions` 中：

- `system_server` 通过 Binder 调用 `IShellTransitions#onTransitionReady(...)`，向 Shell 传递一个 `TransitionInfo`，其中列出了正在出现/消失/变化的窗口。
- `Transitions` 按优先级顺序将信息与已注册的 `TransitionHandler` 进行匹配。第一个接受该信息的处理器成为该过渡的动画器。
- 处理器操作 `SurfaceControl` 对象，并在 Shell 主线程上运行动画器。动画完成后，Shell 调用 `finishTransition(...)` 返回给 `system_server`，后者随后应用排队的 `WindowContainerTransaction`。

每个希望拥有自定义运动效果的功能（PIP 进入/退出、分屏分割线拖拽、桌面窗口动画、预测性返回）都会注册自己的 `TransitionHandler`。当没有其他处理器处理过渡时，Shell 的中央 `DefaultTransitionHandler` 作为后备。

`ShellTransitions` 是 SystemUI 通过 `WMComponent`（`getShellTransitions()`）接收的小接口；它仅暴露 SystemUI 需要的钩子（例如注册自己的阴影和锁屏动画处理器），并隐藏内部细节。

### 48.13.9 TaskView：在视图内嵌入任务（TaskView: Embedding a Task in a View）

`taskview/` 提供了 Shell 最常用的原语之一：一个 `TaskView`，可以在常规的 `View` 内部托管一个真实任务。气泡用它来在展开的气泡窗口内渲染会话应用。设置面板用它来嵌入偏好设置。拥有适当权限的应用用它进行可信覆盖。

内部机制上，`TaskViewFactory` 是通过 `WMComponent` 暴露的 `@WMSingleton` 工厂。它创建 `TaskViewTaskController` 和一个由 `SurfaceControl` 支持的 `TaskView` 视图，使用 `ShellTaskOrganizer` 注册任务，并在任务出现时将其表面重新父级化到视图下方。调整大小和边界更新通过 `WindowContainerTransaction` 流回 `system_server`。可见结果是，单个子视图显示另一个应用的 UI，而宿主进程仍拥有表面之上的输入分发权。

### 48.13.10 ProtoLog：构建时日志变换（ProtoLog: Build-Time Log Transformation）

Shell 的日志记录方式不同寻常：它不直接调用 `Log.d(TAG, ...)`。相反，每个日志调用都经过 `ProtoLog`，一个构建时工具（`protologtool`，在 `Android.bp` 中定义）将调用重写为紧凑的二进制形式。重写由 `ShellProtoLogGroup` 和 `wm_shell_protolog-groups` Java 库驱动。

```blueprint
// Source: frameworks/base/libs/WindowManager/Shell/Android.bp:65
java_genrule {
    name: "wm_shell_protolog_src",
    srcs: [
        ":protolog-impl",
        ":wm_shell-sources",
        ":wm_shell_protolog-groups",
    ],
    tools: ["protologtool"],
    cmd: "$(location protologtool) transform-protolog-calls " +
        "--protolog-class com.android.internal.protolog.ProtoLog " +
        "--loggroups-class com.android.wm.shell.protolog.ShellProtoLogGroup " +
        "--loggroups-jar $(location :wm_shell_protolog-groups) " +
        "--viewer-config-file-path /system_ext/etc/wmshell.protolog.pb " +
        "--output-srcjar $(out) " +
        "$(locations :wm_shell-sources)",
    out: ["wm_shell_protolog.srcjar"],
}
```

构建会生成两个产物：

- 一个*重写后*的 Shell 源码 `.srcjar`，其中每个 `ProtoLog.v(GROUP, "format", args)` 都变成了一个数字 ID 及其参数值，从运行时二进制文件中删除了格式字符串。
- `wmshell.protolog.pb`（安装到 `/system_ext/etc/`），一个 protobuf 编码的映射，从日志 ID 回到格式字符串。

这种分离使得 Shell 日志语句开销很低（一个 ID + 参数，热路径中没有字符串处理），同时仍然让 `dumpsys` 和跟踪工具能够按需重建人类可读的行。第 58 章的跟踪部分详细介绍了 ProtoLog；对于 Shell 而言，关键点是：搜索 Shell 源码中的人类可读日志文本会得到*变换前*的代码，这正是开发者阅读和审查的内容。

### 48.13.11 Jetpack 那一半（libs/WindowManager/Jetpack）（The Jetpack Half (libs/WindowManager/Jetpack)）

其兄弟目录 `frameworks/base/libs/WindowManager/Jetpack/` 不*属于* Shell 库。它实现了 `androidx.window.extensions.*`——AndroidX `WindowManager` Jetpack 库的平台侧——并作为 `androidx.window.extensions` 安装在设备上。依赖 `androidx.window`（折叠屏姿态 API、ActivityEmbedding、区域扩展）的应用与此扩展 APK 通信，该 APK 再与平台通信。

源码位置：`frameworks/base/libs/WindowManager/Jetpack/src/androidx/window/extensions/`（`WindowExtensionsImpl.java`、`WindowExtensionsProvider.java`，以及 `area/`、`bubble/`、`embedding/`、`layout/`、`util/` 子包）。

两个库共享一个父目录，因为它们共享一个领域（WindowManager 相邻的客户端代码），并且在历史上共享贡献者，但除此之外它们是独立的：Shell 在 SystemUI 内部运行；Jetpack 扩展库通过扩展发现 API 加载到每个应用的进程中。

### 48.13.12 SystemUI 如何与 Shell 对话：`WMShell` `CoreStartable`（How SystemUI Talks Back to Shell: The WMShell CoreStartable）

SystemUI 侧有一个单一的适配器，将 SystemUI 的状态连接到 Shell 的监听器中：

```java
// Source: frameworks/base/packages/SystemUI/src/com/android/systemui/wmshell/
//   WMShell.java:99
@SysUISingleton
public final class WMShell implements CoreStartable, CommandQueue.Callbacks {
    // Injected: ShellInterface, Optional<Pip>, Optional<SplitScreen>,
    //           Optional<Bubbles>, Optional<OneHanded>, Optional<RecentTasks>,
    //           Optional<DesktopMode>, KeyguardStateController,
    //           WakefulnessLifecycle, ConfigurationController, ...
}
```

该类的 JavaDoc 说明了明确的排序规则：

> SysUI 应用程序启动
>  → SystemUIFactory 被初始化
>    → 创建 WMComponent
>    → 创建 SysUIComponent（并注入 WMComponents）
>  → 启动 SysUI 服务
>    → WMShell 启动，并通过导出的 Shell 接口将 SysUI 与 Shell 组件绑定

换句话说：整个 Shell 图在*所有* SysUI `CoreStartable` 运行之前就已经构建完毕并初始化。当 `WMShell.start()` 触发时，每个 Shell 功能都已准备好接收回调。然后 `WMShell` 订阅 SystemUI 生命周期控制器，并将每个变化转发到相应的 `ShellInterface`/按功能划分的方法（例如 `KeyguardStateController` → `mShellInterface.onKeyguardVisibilityChanged(...)`，`UserTracker` → `mShellInterface.onUserChanged(...)`）。

### 48.13.13 关键源文件参考（WM Shell）（Key Source Files Reference (WM Shell)）

| 文件 | 用途 |
|------|------|
| `frameworks/base/libs/WindowManager/Shell/Android.bp` | 模块定义、ProtoLog 生成规则、形态因子变体 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/WMComponent.java` | Dagger 子组件——Shell 的公开表面 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/WMShellBaseModule.java` | 跨形态因子基础绑定（约 1200 行） |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/WMShellModule.java` | 手机/平板形态因子绑定 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/TvWMShellModule.java` | 电视形态因子绑定 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/sysui/ShellInterface.java` | SysUI 调用的生命周期外观 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/sysui/ShellController.java` | `ShellInterface` 的实现——事件分发 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/sysui/ShellInit.java` | 有序初始化回调注册表 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/ShellTaskOrganizer.java` | 单一 `TaskOrganizer` 注册；按功能划分的监听器 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/Transitions.java` | 过渡处理器注册与分发 |
| `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/protolog/ShellProtoLogGroup.java` | ProtoLog 组枚举，在构建时变换 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/wmshell/WMShell.java` | SysUI 侧的适配器 `CoreStartable` |
| `frameworks/base/libs/WindowManager/Jetpack/src/androidx/window/extensions/` | Jetpack 窗口扩展 APK（独立于 Shell） |
## 48.14  低光梦境库（Low-Light Dream Library）

第 48.5 节及后续第 48.15 节提到了 `DREAMING` 锁屏状态——即当 `DreamService`（Android 的屏幕保护机制，通常称为 *daydream*）显示在锁屏之上的时段。系统梦境由 `DreamManagerService` 选择，但在那些希望在低环境光下切换到 *不同* 梦境的外形设备上——通常是智能显示屏、平板或 Hub 上的暗色、仅时钟屏保——这一选择由一个位于 `frameworks/base/libs/dream/lowlight/` 的小型库中介，打包为 `LowLightDreamLib`，并链接到需要它的 SystemUI 变体中。

本节将介绍该库的接口、其实现的状态机，以及 SystemUI 如何从其 `lowlight/` 包中消费它。

### 48.14.1  库拥有什么，不拥有什么

`LowLightDreamLib` 刻意保持狭窄。它拥有：

- 三值环境光枚举（`AMBIENT_LIGHT_MODE_UNKNOWN`、`AMBIENT_LIGHT_MODE_REGULAR`、`AMBIENT_LIGHT_MODE_LOW_LIGHT`）。
- “过渡协调器”（transition coordinator），允许其他 SystemUI 组件在梦境切换*之前*运行动画。
- Dagger 管道，允许宿主 SystemUI 变体注入一个 `ComponentName?`，用于“黑暗时显示的梦境”。

它**不**拥有：

- 环境光感应。宿主提供传感器读数。
- 梦境 UI 本身。宿主（或 OEM 提供的 APK）实现 `DreamService`，其 `ComponentName` 通过 Dagger 连接。
- 基础的“常规”梦境。`DreamManagerService` 从每个用户的 `Settings.Secure.SCREENSAVER_COMPONENTS` 列表中选择该梦境——库仅通过 `setSystemDreamComponent` 覆盖。

源代码布局（约 5 个源文件，约 250 行）：

```
frameworks/base/libs/dream/lowlight/
  src/com/android/dream/lowlight/
    LowLightDreamManager.kt          -- core 3-mode state machine
    LowLightTransitionCoordinator.kt -- enter/exit animation hooks
    util/{KotlinUtils.kt, TruncatedInterpolator.kt}
    dagger/
      LowLightDreamModule.kt          -- @Provides for timeout, scope, dispatcher
      LowLightDreamComponent.kt       -- Subcomponent + Factory (host wires DreamManager + dream ComponentName)
      qualifiers/{Application.kt, Main.kt}
  res/values/config.xml               -- config_lowLightTransitionTimeoutMs (default 2000ms)
```

### 48.14.2  LowLightDreamManager：3 模式状态机

`LowLightDreamManager` 是唯一具有副作用（side effects）的公共类。它的状态是一个单独的 `@AmbientLightMode` 整数加上一个正在进行的过渡 `Job`：

```kotlin
// Source: frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/
//   LowLightDreamManager.kt:42
class LowLightDreamManager @Inject constructor(
    @Application private val coroutineScope: CoroutineScope,
    private val dreamManager: DreamManager,
    private val lowLightTransitionCoordinator: LowLightTransitionCoordinator,
    @param:Named(LowLightDreamModule.LOW_LIGHT_DREAM_COMPONENT)
    private val lowLightDreamComponent: ComponentName?,
    @param:Named(LowLightDreamModule.LOW_LIGHT_TRANSITION_TIMEOUT_MS)
    private val lowLightTransitionTimeoutMs: Long
) {
    @RequiresPermission(Manifest.permission.WRITE_DREAM_STATE)
    fun setAmbientLightMode(@AmbientLightMode ambientLightMode: Int) {
        if (lowLightDreamComponent == null) {
            // ... log + bail. Host opted out of low-light dreams.
            return
        }
        if (mAmbientLightMode == ambientLightMode) return
        mAmbientLightMode = ambientLightMode
        val shouldEnterLowLight = mAmbientLightMode == AMBIENT_LIGHT_MODE_LOW_LIGHT

        mTransitionJob?.cancel()
        mTransitionJob = coroutineScope.launch {
            try {
                lowLightTransitionCoordinator.waitForLowLightTransitionAnimation(
                    timeout = mLowLightTransitionTimeout,
                    entering = shouldEnterLowLight
                )
            } catch (ex: TimeoutCancellationException) {
                Log.e(TAG, "timed out while waiting for low light animation", ex)
            } catch (ex: CancellationException) {
                Log.w(TAG, "low light transition animation cancelled")
                // Catch the cancellation so that we still set the system dream component if the
                // animation is cancelled, such as by a user tapping to wake as the transition to
                // low light happens.
            }
            dreamManager.setSystemDreamComponent(
                if (shouldEnterLowLight) lowLightDreamComponent else null
            )
        }
    }
}
```

三个值得注意的细节：

- **`lowLightDreamComponent == null` 即表示选择退出。** 不希望此功能的宿主将限定的 `ComponentName?` 绑定为 `null`。管理器随后会使每次调用短路，从不触及 `DreamManager`。这就是同一 SystemUI Dagger 图能够在具有低光梦境和不具有低光梦境的产品上编译的方式。
- **一次只能有一个进行中的过渡。** 每次调用都会取消之前的 `mTransitionJob`。如果环境传感器在阈值附近振荡，则在稳定间隔内*最多*执行一次动画+`setSystemDreamComponent`。
- **动画是等待而不是竞速。** `coroutineScope.launch` 在交换梦境之前阻塞在协调器的 `waitForLowLightTransitionAnimation` 上。交换发生在宿主的进入/退出动画完成*之后*——因此 SystemUI Compose 动画先运行，然后梦境切换。`CancellationException` 分支故意穿透到仍然调用 `setSystemDreamComponent`，因此“在过渡期间唤醒”仍然使系统处于一致状态，而不是一半过渡状态。

`WRITE_DREAM_STATE` 注解反映了底层 `DreamManagerService` 的权限：只有系统 UID 和持有 `android.permission.WRITE_DREAM_STATE`（签名或系统权限）的应用可以调用此方法，这与 SystemUI 进程配置匹配。

### 48.14.3  LowLightTransitionCoordinator：让宿主先运行动画

裸露的梦境交换看起来很突兀——屏幕会从常规梦境（或锁屏壁纸）直接切换到低光梦境，没有任何淡入淡出。`LowLightTransitionCoordinator` 允许宿主注册一个*进入*监听器和一个*退出*监听器，每个监听器返回一个 `Animator?`：

```kotlin
// Source: frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/
//   LowLightTransitionCoordinator.kt:30
@Singleton
class LowLightTransitionCoordinator @Inject constructor() {
    interface LowLightEnterListener {
        fun onBeforeEnterLowLight(): Animator?
    }
    interface LowLightExitListener {
        fun onBeforeExitLowLight(): Animator?
    }
    // ... setLowLightEnterListener(...) / setLowLightExitListener(...)

    suspend fun waitForLowLightTransitionAnimation(timeout: Duration, entering: Boolean) =
        suspendCoroutineWithTimeout(timeout) { continuation ->
            // ... call listener, listen on Animator.onAnimationEnd, resume continuation
        }
}
```

两个设计选择很突出：

- **每个方向一个监听器。** 协调器故意*不*支持订阅者列表。在多个子系统之间叠加动画会在梦境交换无法恢复的方式下竞速。宿主选择一个编排器（通常是拥有低光界面的 SystemUI 变体中的 `lowlightclock` UI 控制器），该编排器负责内部展开。
- **返回 `null` 意味着“无动画，立即交换”。** 当监听器返回 null 时，辅助函数会同步恢复延续，因此无操作宿主仍然能得到梦境切换，而无需额外的事件循环跳跃。

2000ms 的默认超时（`config_lowLightTransitionTimeoutMs`）是一个底线：卡住的动画不能永远阻塞梦境，`setAmbientLightMode` 会记录超时并继续交换。

### 48.14.4  宿主侧的 Dagger 连接

希望使用该库的 SystemUI 变体从其顶层组件注入 `LowLightDreamComponent.Factory`，并提供库无法知道的两个值：系统 `DreamManager` 和梦境 `ComponentName?`。

```kotlin
// Source: frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/
//   dagger/LowLightDreamComponent.kt:25
@Subcomponent(modules = [LowLightDreamModule::class])
interface LowLightDreamComponent {
    @Subcomponent.Factory
    interface Factory {
        fun create(
            @BindsInstance dreamManager: DreamManager,
            @Named(LowLightDreamModule.LOW_LIGHT_DREAM_COMPONENT)
            @BindsInstance lowLightDreamComponent: ComponentName?
        ): LowLightDreamComponent
    }
}
```

随后 `LowLightDreamModule` 从 `Context` 资源提供其余部分：

```kotlin
// Source: frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/
//   dagger/LowLightDreamModule.kt:35
@Module
object LowLightDreamModule {
    @Provides @Named(LOW_LIGHT_TRANSITION_TIMEOUT_MS)
    fun providesLowLightTransitionTimeout(context: Context): Long =
        context.resources.getInteger(R.integer.config_lowLightTransitionTimeoutMs).toLong()

    @Provides @Main
    fun providesMainDispatcher(): CoroutineDispatcher = Dispatchers.Main.immediate

    @Provides @Application
    fun providesApplicationScope(@Main dispatcher: CoroutineDispatcher): CoroutineScope =
        CoroutineScope(dispatcher)
}
```

`@Named(LOW_LIGHT_DREAM_COMPONENT)` 是关键接缝。定义低光梦境的产品将绑定指向例如 `com.example.systemui/.LowLightDream`；不希望的产品绑定 `null`，此时 `LowLightDreamManager.setAmbientLightMode` 成为无操作。库无论如何都编译到每个 SystemUI 风格中。

### 48.14.5  消费路径：SystemUI 的 lowlight 包

上游 AOSP 中该库的消费者位于 SystemUI 的 `com.android.systemui.lowlight` 包中。`AmbientLightModeMonitor` 订阅设备光传感器并经过防抖动算法将环境光分类为 `AMBIENT_LIGHT_MODE_LIGHT`、`AMBIENT_LIGHT_MODE_DARK` 或 `AMBIENT_LIGHT_MODE_UNDECIDED`。`LowLightBehaviorCoreStartable` 是 `CoreStartable`，它将该信号与锁屏、底座和电源状态关联起来；当低光行为要求低光梦境时，`LowLightClockDreamAction`（位于 `lowlightclock/`）调用 `lowLightDreamManager.setAmbientLightMode(mode)`。库处理其余部分：

```mermaid
flowchart LR
    Sensor["Light sensor<br/>(AmbientLightModeMonitor)"]
    Monitor["LowLightBehaviorCoreStartable<br/>(SystemUI lowlight/)"]
    Mgr["LowLightDreamManager<br/>(LowLightDreamLib)"]
    Coord["LowLightTransitionCoordinator"]
    HostUI["Host enter/exit listener<br/>(lowlightclock UI)"]
    DM["DreamManager<br/>(DreamManagerService)"]
    Dream["Low-light DreamService<br/>(per-product APK)"]

    Sensor --> Monitor
    Monitor --> Mgr
    Mgr --> Coord
    Coord --> HostUI
    HostUI --> Coord
    Mgr --> DM
    DM --> Dream
```

注意宿主 UI 位于*协调器之后*——库调用宿主，而不是相反。这使 SystemUI 监听器保持纯粹反应性（它从不询问“是不是变暗了？”），并将状态集中在管理器中。

### 48.14.6  这在更广泛的梦境故事中的位置

该库有意不关心低光梦境*显示什么*。实际上，这些是极简、暗色、大多静态的界面——常见模式是低亮度时钟、专辑封面屏保或日期/天气面板。在 `DreamService` 级别而不是在一个梦境内部进行交换的关键在于组合：常规梦境可以是用户选择的第三方屏保，而低光梦境是系统控制的、高对比度、低功耗的界面。该库是一座桥梁，允许 SystemUI 变体在两者之间切换，而无需强迫每个梦境实现自己的暗色模式。

关于更广泛的屏保/`DreamService` 架构（DreamManagerService、`DreamOverlayService`、doze + AOD 交互），请参见第 48 章 §48.5（锁屏）和 §48.15（锁屏深入探索），它们通过锁屏状态机追溯 `DREAMING` 状态。

### 48.14.7  关键源文件参考（LowLightDreamLib）

| 文件 | 用途 |
|------|---------|
| `frameworks/base/libs/dream/lowlight/Android.bp` | `LowLightDreamLib` `android_library` 模块，声明 Dagger 编译器插件 |
| `frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/LowLightDreamManager.kt` | 3 模式状态机，调用 `DreamManager.setSystemDreamComponent` |
| `frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/LowLightTransitionCoordinator.kt` | 进入/退出 `Animator?` 监听器对，协程 `await` 辅助函数 |
| `frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/dagger/LowLightDreamModule.kt` | 为超时、主调度器、应用协程作用域提供 `@Provides` |
| `frameworks/base/libs/dream/lowlight/src/com/android/dream/lowlight/dagger/LowLightDreamComponent.kt` | Dagger `@Subcomponent`，宿主将 `DreamManager` + `ComponentName?` 接入其中 |
| `frameworks/base/libs/dream/lowlight/res/values/config.xml` | `config_lowLightTransitionTimeoutMs`（默认 2000ms） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/lowlight/AmbientLightModeMonitor.kt` | SystemUI 光传感器监视器，将环境光分类为亮/暗/未决定模式 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/lowlight/LowLightBehaviorCoreStartable.kt` | 驱动低光行为的 `CoreStartable`；`lowlightclock/LowLightClockDreamAction.kt` 调用 `setAmbientLightMode` |
## 48.15  Keyguard 深度剖析

第 48.5 节介绍了锁屏（lock screen）架构。本节将基于完整的 keyguard 源代码树，更深入地探讨其内部状态机（state machine）、生物识别解锁模式（biometric unlock modes）、蹦床界面（bouncer flow）、息屏显示（AOD）过渡动画以及 MVI 现代化改造。

### 48.15.1  Keyguard 状态机

Keyguard 子系统本质上是一个状态机。`KeyguardState` 枚举定义了所有可能的状态：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/
//   KeyguardState.kt
enum class KeyguardState {
    OFF,              // Display completely off, sensors disabled
    DOZING,           // Low-power mode, some sensors active
    DREAMING,         // Third-party dream (screensaver) showing
    AOD,              // Always-On Display showing minimal UI
    ALTERNATE_BOUNCER,// Biometric credential prompt (e.g. UDFPS)
    PRIMARY_BOUNCER,  // PIN / Pattern / Password prompt
    LOCKSCREEN,       // Full lock screen UI, device awake
    GLANCEABLE_HUB,   // Widget surface accessible from lock screen
    GONE,             // Keyguard dismissed, user in launcher/app
    UNDEFINED,        // Scene framework: any non-lockscreen scene
    OCCLUDED,         // Activity showing over keyguard
}
```

完整的状态转换图如下：

```mermaid
stateDiagram-v2
    [*] --> OFF

    OFF --> DOZING : Screen off,<br/>sensors enabled
    OFF --> AOD : Screen off,<br/>AOD enabled

    DOZING --> AOD : AOD trigger
    DOZING --> LOCKSCREEN : Wake gesture<br/>lift/tap/power
    DOZING --> GONE : Fingerprint<br/>WAKE_AND_UNLOCK

    AOD --> LOCKSCREEN : Wake gesture
    AOD --> DOZING : AOD disabled
    AOD --> GONE : Fingerprint<br/>WAKE_AND_UNLOCK

    LOCKSCREEN --> PRIMARY_BOUNCER : Security challenge
    LOCKSCREEN --> ALTERNATE_BOUNCER : UDFPS prompt
    LOCKSCREEN --> AOD : Screen off timeout
    LOCKSCREEN --> DOZING : Screen off, no AOD
    LOCKSCREEN --> GONE : Swipe unlock<br/>no security
    LOCKSCREEN --> GLANCEABLE_HUB : Right edge swipe
    LOCKSCREEN --> OCCLUDED : showWhenLocked<br/>Activity
    LOCKSCREEN --> DREAMING : Dream starts

    PRIMARY_BOUNCER --> GONE : Correct credentials
    PRIMARY_BOUNCER --> LOCKSCREEN : Back / cancel

    ALTERNATE_BOUNCER --> GONE : Biometric match
    ALTERNATE_BOUNCER --> PRIMARY_BOUNCER : Fallback to PIN

    GLANCEABLE_HUB --> LOCKSCREEN : Left edge swipe
    GLANCEABLE_HUB --> PRIMARY_BOUNCER : Swipe up

    OCCLUDED --> LOCKSCREEN : Activity finishes
    OCCLUDED --> GONE : Unlock while occluded

    DREAMING --> LOCKSCREEN : Wake from dream
    DREAMING --> DOZING : Dream to doze

    GONE --> OFF : Screen off
    GONE --> DOZING : Screen off,<br/>sensors enabled
    GONE --> LOCKSCREEN : Lock timeout
```

标记为 `@Deprecated` 的状态（`DREAMING`、`PRIMARY_BOUNCER`、`GLANCEABLE_HUB`、`GONE`、`OCCLUDED`）正被场景容器（Scene Container）框架取代，该框架将它们映射为场景（scene）和叠加层（overlay），并通过 `SceneTransitionLayout`（第 48.16 节）管理转换。

### 48.15.2  唤醒（Awake）与休眠（Asleep）状态分类

`KeyguardState` 伴生对象为电源管理将每个状态分类：

| 状态 | 唤醒 | 休眠 |
|---|:---:|:---:|
| OFF | | X |
| DOZING | | X |
| DREAMING | | X |
| AOD | | X |
| ALTERNATE_BOUNCER | X | |
| PRIMARY_BOUNCER | X | |
| LOCKSCREEN | X | |
| GLANCEABLE_HUB | X | |
| GONE | X | |
| OCCLUDED | X | |
| UNDEFINED | X | |

该分类驱动了 `ThemeOverlayController` 的延迟颜色逻辑（第 48.12.6 节）以及各种依赖电源的行为。

### 48.15.3  KeyguardTransitionInteractor

`KeyguardTransitionInteractor` 是观察和驱动 keyguard 状态间转换的主要 API：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/
//   KeyguardTransitionInteractor.kt
@SysUISingleton
class KeyguardTransitionInteractor @Inject constructor(
    @Application val scope: CoroutineScope,
    private val repository: KeyguardTransitionRepository,
    private val sceneInteractor: SceneInteractor,
    private val powerInteractor: PowerInteractor,
) {
    // Core observable:
    val transitionState: StateFlow<TransitionStep>

    // Per-state transition value (0.0 to 1.0):
    // Caches a MutableSharedFlow per KeyguardState for efficiency
    private val transitionValueCache = mutableMapOf<KeyguardState, MutableSharedFlow<Float>>()
}
```

每个 `TransitionStep` 包含：

- `from: KeyguardState` —— 源状态
- `to: KeyguardState` —— 目标状态
- `value: Float` —— 进度，从 0.0（开始）到 1.0（完成）
- `transitionState: TransitionState` —— STARTED（已开始）、RUNNING（进行中）、CANCELED（已取消）、FINISHED（已完成）

特定边界的 Flow 允许具体的交互器（interactor）只观察它们关心的转换：

```kotlin
// Observe only LOCKSCREEN -> AOD transitions
keyguardTransitionInteractor.transition(Edge.create(from = LOCKSCREEN, to = AOD))
    .collect { step -> /* animate based on step.value */ }
```

### 48.15.4  转换交互器层次结构

每个状态到状态的转换都有一个专用的交互器：

```
FromAodTransitionInteractor
FromAlternateBouncerTransitionInteractor
FromDozingTransitionInteractor
FromDreamingTransitionInteractor
FromGlanceableHubTransitionInteractor
FromGoneTransitionInteractor
FromLockscreenTransitionInteractor
FromOccludedTransitionInteractor
FromPrimaryBouncerTransitionInteractor
```

这些交互器监听信号（电源状态变化、生物识别事件、用户手势），并在仓库（repository）上调用 `startTransition()` 来推动状态机前进。`StartKeyguardTransitionModule` 将它们全部接入 Dagger。

### 48.15.5  KeyguardViewMediator 内部机制

`KeyguardViewMediator`（约 4700 行）仍然是 `system_server` 与 SystemUI 的 keyguard 之间的桥梁。关键的内部机制包括：

**锁定时延调度：**

当屏幕关闭时，`onStartedGoingToSleep()` 通过 `doKeyguardLocked()` 调度一个超时。锁定延迟取决于：

- `Settings.Secure.LOCK_SCREEN_LOCK_AFTER_TIMEOUT` —— 用户配置的延迟
- 信任代理（Trust agent）状态（Smart Lock 可能推迟锁定）
- 设备是否被手动锁定（按下电源键可即时锁定）

**SIM PIN 管理：**

当 SIM 卡需要 PIN 时，`KeyguardViewMediator` 进入一个特殊流程：

1. `onSimStateChanged()` 检测到 `SIM_LOCKED` 状态
2. `doKeyguardLocked()` 强制显示 keyguard，忽略其他设置
3. 蹦床界面显示一个 SIM PIN 输入（与设备 PIN 不同）
4. 验证成功后，如果设备安全仍待验证，keyguard 可能解除或继续保持

**遮挡（Occlusion）处理：**

声明了 `showWhenLocked=true` 的 Activity 可以显示在 keyguard 之上。中介器通过 `setOccluded(boolean)` 跟踪遮挡，并与 `StatusBarKeyguardViewManager` 协调隐藏/显示底层的 keyguard 视图。

### 48.15.6  生物识别解锁模式

`BiometricUnlockInteractor` 将 `BiometricUnlockController` 中的整数模式常量转换为类型化的 `BiometricUnlockMode` 枚举：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/
//   BiometricUnlockModel.kt
enum class BiometricUnlockMode {
    NONE,                       // No auth occurred, no wake needed
    NONE_UNLOCKED,              // Auth succeeded, no wake needed
    WAKE_AND_DISMISS,           // Fingerprint while screen off -> wake + dismiss
    WAKE_AND_DISMISS_PULSING,   // Fingerprint during AOD pulse -> fade out + dismiss
    SHOW_BOUNCER,               // Wake but play normal dismiss / show bouncer
    ONLY_WAKE,                  // Wake device, keyguard was not showing, no auth
    ONLY_WAKE_UNLOCKED,         // Wake device, auth succeeded
    DISMISS,                    // Unlock while keyguard occluded or showing
    DISMISS_BOUNCER,            // Biometric while bouncer visible -> dismiss
    WAKE_AND_DISMISS_FROM_DREAM // Fingerprint while dreaming -> wake + dismiss
}
```

Android 17 将旧的 `WAKE_AND_UNLOCK*` / `UNLOCK_COLLAPSING` 常量重命名为 `WAKE_AND_DISMISS*` / `DISMISS` 系列，并将无需身份验证的情况拆分为 `*_UNLOCKED` 变体，因此该枚举现在有十个值而不是之前的八个。模式决定了 keyguard 的状态转换：

```mermaid
graph TD
    FP["Fingerprint<br/>Acquired"]
    FACE["Face<br/>Acquired"]

    FP --> |"Screen OFF"| WAU["WAKE_AND_DISMISS<br/>OFF/DOZING -> GONE"]
    FP --> |"AOD Pulsing"| WAUP["WAKE_AND_DISMISS_PULSING<br/>AOD -> GONE"]
    FP --> |"Screen ON,<br/>Keyguard visible"| UC["DISMISS<br/>LOCKSCREEN -> GONE"]
    FP --> |"Dreaming"| WAUD["WAKE_AND_DISMISS_FROM_DREAM<br/>DREAMING -> GONE"]
    FP --> |"Bouncer visible"| DB["DISMISS_BOUNCER<br/>PRIMARY_BOUNCER -> GONE"]

    FACE --> |"Bypass enabled"| UC
    FACE --> |"Bypass disabled,<br/>on lockscreen"| OW["ONLY_WAKE<br/>Stay on LOCKSCREEN"]
    FACE --> |"Bouncer visible"| DB
    FACE --> |"Failed"| SB["SHOW_BOUNCER<br/>LOCKSCREEN -> PRIMARY_BOUNCER"]
```

`BiometricUnlockModel` 将模式与 `BiometricUnlockSource`（FINGERPRINT_SENSOR、FACE_SENSOR 等）配对，用于审计和动画目的。

### 48.15.7  蹦床界面（Bouncer）流程详解

蹦床界面子系统采用 MVI 模式，具有清晰的数据/领域/UI 分离：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/
  data/repository/
    BouncerRepositoryModule.kt        -- Dagger bindings
    KeyguardBouncerRepository.kt      -- State repository
  domain/interactor/
    BouncerInteractor.kt              -- Main interactor
    PrimaryBouncerInteractor.kt       -- PIN/pattern/password
    AlternateBouncerInteractor.kt     -- UDFPS/biometric
  domain/startable/
    BouncerStartable.kt               -- CoreStartable wiring
  ui/
    BouncerView.kt                    -- Compose UI
```

**主蹦床界面生命周期：**

```mermaid
sequenceDiagram
    participant User
    participant KTI as KeyguardTransitionInteractor
    participant PBI as PrimaryBouncerInteractor
    participant KBR as KeyguardBouncerRepository
    participant BV as BouncerView
    participant LPU as LockPatternUtils

    User->>KTI: Swipe up on lockscreen
    KTI->>KTI: startTransition(LOCKSCREEN -> PRIMARY_BOUNCER)
    KTI->>PBI: Transition triggers bouncer show
    PBI->>KBR: setPrimaryShow(true)
    KBR-->>BV: primaryBouncerShow flow emits true
    BV->>BV: Inflate PIN/Pattern/Password input

    User->>BV: Enter PIN "1234"
    BV->>PBI: onAuthenticate(pin)
    PBI->>LPU: checkCredential(pin, userId)

    alt Correct
        LPU-->>PBI: Success
        PBI->>KBR: setPrimaryShow(false)
        PBI->>KTI: startTransition(PRIMARY_BOUNCER -> GONE)
    else Wrong
        LPU-->>PBI: Failure
        PBI->>BV: showError("Wrong PIN")
        Note over BV: Lockout after N failures
    end
```

**备选蹦床界面（UDFPS）：**

当设备具有屏下指纹传感器时，备选蹦床界面会显示一个指纹图标叠加层：

1. `AlternateBouncerInteractor` 检测设备是否支持 UDFPS
2. 在锁屏唤醒时，触发 `LOCKSCREEN -> ALTERNATE_BOUNCER`
3. UDFPS 叠加层在传感器位置显示一个指纹图标
4. 如果用户触摸传感器且指纹匹配 -> `GONE`
5. 如果用户想用 PIN -> `ALTERNATE_BOUNCER -> PRIMARY_BOUNCER`

### 48.15.8  息屏显示（AOD）过渡流水线

始终显示开启（Always-On Display）过渡涉及多个协调子系统：

```mermaid
sequenceDiagram
    participant PM as PowerManager
    participant KVM as KeyguardViewMediator
    participant DSH as DozeServiceHost
    participant DSC as DozeScrimController
    participant KTI as KeyguardTransitionInteractor
    participant FADE as FromAodTransitionInteractor

    PM->>KVM: onStartedGoingToSleep()
    KVM->>KTI: startTransition(LOCKSCREEN -> AOD)
    KTI-->>DSC: transitionValue(AOD): 0.0 -> 1.0
    DSC->>DSC: Animate scrim alpha

    Note over DSH: Doze service starts
    DSH->>DSH: Set pulse parameters

    PM->>KVM: onFinishedGoingToSleep()
    Note over DSC: AOD UI fully visible

    Note over DSH: Notification arrives
    DSH->>KTI: startTransition(AOD -> LOCKSCREEN)
    KTI-->>FADE: FromAodTransitionInteractor triggers
    FADE->>DSC: Animate scrim to transparent
    FADE->>DSC: Wake screen
```

Doze 参数控制 AOD 行为：

- **DozeParameters.getAlwaysOn()** —— 是否启用 AOD
- **DozeParameters.shouldControlScreenOff()** —— 启用动画还是立即关闭
- **DozeParameters.getPulseVisibleDuration()** —— 通知脉冲显示多长时间

### 48.15.9  KeyguardRepository —— 数据层

`KeyguardRepository` 接口集中管理所有 keyguard 状态：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/data/repository/
  KeyguardRepository.kt               -- Core keyguard state
  BiometricSettingsRepository.kt       -- Biometric configuration
  DevicePostureRepository.kt           -- Fold state
  KeyguardBypassRepository.kt          -- Face bypass settings
  KeyguardClockRepository.kt           -- Clock face selection
  KeyguardOcclusionRepository.kt       -- Activity occlusion
  KeyguardQuickAffordanceRepository.kt -- Bottom shortcuts
  KeyguardSmartspaceRepository.kt      -- Smart suggestions
  KeyguardSurfaceBehindRepository.kt   -- Behind-keyguard surface
  InWindowLauncherUnlockAnimationRepository.kt -- Unlock animation
```

`KeyguardRepository` 暴露的关键 Flow：

- `isKeyguardShowing: StateFlow<Boolean>`
- `isKeyguardOccluded: StateFlow<Boolean>`
- `biometricUnlockState: StateFlow<BiometricUnlockModel>`
- `isDozing: StateFlow<Boolean>`
- `isDreaming: StateFlow<Boolean>`
- `wakefulness: StateFlow<WakefulnessModel>`

### 48.15.10  场景容器迁移

Keyguard 正在进行一项重大迁移，以采用场景容器架构。在该模型下：

```mermaid
graph TB
    subgraph "Legacy (being replaced)"
        KVM_L["KeyguardViewMediator<br/>manages show/hide"]
        SBKVM_L["StatusBarKeyguardViewManager<br/>bridges to views"]
        CS_L["CentralSurfacesImpl<br/>owns the window"]
    end

    subgraph "Scene Container (new)"
        STL["SceneTransitionLayout<br/>Compose-based scene manager"]
        LS["Lockscreen Scene"]
        BS["Bouncer Overlay"]
        GS["Gone Scene"]
        OS["Occluded Scene"]
        CHS["Communal Scene"]
    end

    KVM_L -.->|"migrating to"| STL
    SBKVM_L -.->|"migrating to"| LS
    CS_L -.->|"migrating to"| STL
```

`KeyguardState.mapToSceneContainerContent()` 将旧状态映射到场景/叠加层键（返回一个 `ContentKey?`）：

- `LOCKSCREEN`、`AOD`、`DOZING`、`OFF`、`ALTERNATE_BOUNCER` 都映射到 `Scenes.Lockscreen`
- `PRIMARY_BOUNCER` 映射到 `Overlays.Bouncer`
- `GONE` 映射到 `Scenes.Gone`
- `OCCLUDED` 映射到 `Scenes.Occluded`
- `GLANCEABLE_HUB` 映射到 `Scenes.Communal`
- `DREAMING` 映射到 `Scenes.Dream`
- `UNDEFINED` 映射到 `null`（无场景框架内容）

`SceneContainerFlag` 控制新路径是否激活，在迁移后不存在的状态上标记有 `@Deprecated` 注解。第 48.16 节将全面介绍 Scene 框架。

### 48.15.11  关键源文件路径（Keyguard）

| 路径 | 描述 |
|---|---|
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/KeyguardViewMediator.java` | 约 4700 行的中介器 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/KeyguardService.java` | system_server 桥接 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/KeyguardLifecyclesDispatcher.java` | 生命周期事件 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/KeyguardUnlockAnimationController.kt` | 解锁动画 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/KeyguardState.kt` | 状态枚举（11 个状态） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/BiometricUnlockModel.kt` | 解锁模式枚举（10 种模式） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/TransitionStep.kt` | 转换进度 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/TransitionState.kt` | 转换状态（STARTED/RUNNING/CANCELED/FINISHED） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/DozeStateModel.kt` | Doze 状态 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/shared/model/DozeTransitionModel.kt` | Doze 转换 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/data/repository/KeyguardRepository.kt` | 核心状态仓库 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/data/repository/KeyguardTransitionRepository.kt` | 转换状态仓库 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/data/repository/BiometricSettingsRepository.kt` | 生物识别配置仓库 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/data/repository/KeyguardOcclusionRepository.kt` | 遮挡跟踪仓库 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/KeyguardInteractor.kt` | 通用 keyguard 交互器 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/KeyguardTransitionInteractor.kt` | 转换观察 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/BiometricUnlockInteractor.kt` | 生物识别模式映射 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/KeyguardDismissInteractor.kt` | 解除处理 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/KeyguardEnabledInteractor.kt` | 启用/禁用 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/From*TransitionInteractor.kt` | 按状态转换驱动 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/TrustInteractor.kt` | Smart Lock 交互器 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/domain/interactor/DozeInteractor.kt` | Doze 管理 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/ui/KeyguardViewConfigurator.kt` | 视图设置 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/data/repository/KeyguardBouncerRepository.kt` | 蹦床界面仓库 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/domain/interactor/PrimaryBouncerInteractor.kt` | 主蹦床界面交互器 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/domain/interactor/AlternateBouncerInteractor.kt` | 备选蹦床界面交互器 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/ui/BouncerView.kt` | 蹦床界面视图 |

---
## 48.16 场景框架（Flexiglass）

前几节多次提到了取代传统控制器的「场景容器（Scene Container）」或「场景（scene）」路径。本节将这些线索整合起来。场景框架（Scene framework）在内部以其代号 **flexiglass** 闻名，是 Android 17 SystemUI 中规模最大的架构变更。它用声明式的 Compose 模型取代了 `NotificationPanelViewController`、`CentralSurfacesImpl` 和 `StatusBarKeyguardViewManager` 中手写的滑动、展开和状态机代码：锁屏、通知栏、快捷设置和 Bouncer 都变成了由 `SceneTransitionLayout` 布局的 **场景（scenes）** 和 **叠加层（overlays）**。

### 48.16.1 场景、叠加层和场景族

框架区分两种内容。**场景（scene）** 填充容器，并且与其他场景互斥；**叠加层（overlay）** 则显示在当前场景**之上**。两者均由场景 pod 中定义的字符串键（string keys）标识：

```kotlin
// frameworks/base/packages/SystemUI/pods/scene/src/api/shared/model/Scenes.kt
object Scenes {
    val Communal: SceneKey       // Glanceable hub (locked + docked)
    val Dream: SceneKey          // A dream (screensaver) is showing
    val Gone: SceneKey           // No scene content (unlocked, in an app)
    val Lockscreen: SceneKey     // The lock screen
    val Occluded: SceneKey       // showWhenLocked activity over keyguard
    val QuickSettings: SceneKey  // Full QS (accordion second pull)
    val Shade: SceneKey          // Notifications + QQS (single/split shade)
}
```

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/scene/shared/model/
//   Overlays.kt
object Overlays {
    val Bouncer: OverlayKey             // PIN / pattern / password challenge
    val NotificationsShade: OverlayKey  // Dual-shade notifications panel
    val QuickActions: OverlayKey        // Anchored QuickActionPanels (large screen)
    val QuickSettingsShade: OverlayKey  // Dual-shade quick settings panel
}
```

`Shade`/`QuickSettings` **场景** 与 `NotificationsShade`/`QuickSettingsShade` **叠加层** 的划分，对应了三种通知栏布局：

| 通知栏布局 | 使用场景 | 场景/叠加层模型 |
|---|---|---|
| 单栏（手风琴式） | 手机 | 先 `Shade` 场景（QQS），后 `QuickSettings` 场景（全量 QS） |
| 分栏 | 大屏幕 / 展开后的折叠屏 | `Shade` 场景（通知与 QS 并排显示） |
| 双栏 | 大屏幕（双栏标志） | `NotificationsShade` 和 `QuickSettingsShade` 叠加层，可独立显示 |

`Scenes.Gone` 尽管名称如此，但并非可见场景：它表示没有任何场景框架内容（设备已解锁且应用拥有屏幕）。场景**族（families）**（例如 `SceneFamilies.Home`）是解析器根据设备状态映射到具体场景的别名。

### 48.16.2 场景容器配置

`SceneContainerConfig` 声明了容器支持哪些场景和叠加层、其初始场景以及用于滑动手势的导航距离：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/scene/shared/model/
//   SceneContainerConfig.kt
data class SceneContainerConfig(
    val sceneKeys: List<SceneKey>,
    val initialSceneKey: SceneKey,
    val overlayKeys: List<OverlayKey> = emptyList(),
    val navigationDistances: Map<SceneKey, Int>,
)
```

`SceneContainerFrameworkModule` 提供了具体的配置。场景集合为 `Gone`、`Communal`、`Dream`、`Occluded`、`Lockscreen` 以及（非双栏模式下的）`QuickSettings` 和 `Shade`；叠加层集合为 `NotificationsShade`、`QuickSettingsShade`、`Bouncer` 以及（当 `StatusBarPopupChips` 标志开启时的）`QuickActions`。

### 48.16.3 SceneTransitionLayout：Compose 引擎

渲染引擎位于一个独立的 Compose 库中，路径为 `frameworks/base/packages/SystemUI/compose/scene/`（Java 包 `com.android.compose.animation.scene`）。其公开入口是 `SceneTransitionLayout` 可组合项：

```kotlin
// frameworks/base/packages/SystemUI/compose/scene/src/com/android/compose/
//   animation/scene/SceneTransitionLayout.kt
@Composable
fun SceneTransitionLayout(
    state: SceneTransitionLayoutState,
    modifier: Modifier = Modifier,
    // ...
    builder: SceneTransitionLayoutScope.() -> Unit,
)
```

该库独立于 SystemUI；它负责滑动手势检测（`SwipeToScene`、`DraggableHandler`、`SwipeAnimation`）、预测性返回处理（`PredictiveBackHandler`）、跨场景的共享元素动画（`SharedElement`、`MovableElement`）以及描述场景间过渡动画的过渡 DSL（`TransitionDsl`）。SystemUI 自身的场景可组合项（`SceneContainer`、`GoneScene`、`Overlay`、`SceneContainerTransitions`）位于 `compose/features/src/com/android/systemui/scene/ui/composable/`。

```mermaid
graph TD
    subgraph "compose/scene library (com.android.compose.animation.scene)"
        STL["SceneTransitionLayout"]
        STLS["SceneTransitionLayoutState"]
        SWIPE["SwipeToScene / DraggableHandler"]
        BACK["PredictiveBackHandler"]
        SHARED["SharedElement / MovableElement"]
    end
    subgraph "SystemUI scene domain"
        SI["SceneInteractor"]
        SCS["SceneContainerStartable"]
        CFG["SceneContainerConfig"]
    end
    subgraph "SystemUI scene composables (compose/features)"
        SC["SceneContainer"]
        SCVM["SceneContainerViewModel"]
    end
    SI --> STLS
    STLS --> STL
    STL --> SWIPE
    STL --> BACK
    STL --> SHARED
    CFG --> SI
    SCVM --> SC
    SC --> STL
    SCS --> SI
```

### 48.16.4 SceneInteractor：状态所有者

`SceneInteractor` 是 `@SysUISingleton` 的单例，作为当前场景和实时过渡状态的真实来源：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/scene/domain/interactor/
//   SceneInteractor.kt
@SysUISingleton
class SceneInteractor @Inject constructor(/* ... */) {
    val currentScene: StateFlow<SceneKey>
    val transitionState: StateFlow<ObservableTransitionState>

    fun changeScene(toScene: SceneKey, loggingReason: String, /* ... */)
    fun snapToScene(toScene: SceneKey, loggingReason: String)
    fun showOverlay(overlay: OverlayKey, loggingReason: String, /* ... */)
    fun hideOverlay(overlay: OverlayKey, loggingReason: String, /* ... */)
}
```

`changeScene` 请求一个*带动画的*过渡；`snapToScene` 则立即跳转。`transitionState` 流暴露了一个 `ObservableTransitionState`，其状态为 `Idle(scene)` 或 `Transition(fromScene, toScene, progress)`——与 `compose/scene` 库用于驱动动画的形状相同。将当前场景读取为 Compose `State`（`currentSceneAsState`）可以让可组合项随场景变化而重组。

### 48.16.5 SceneContainerStartable：桥接遗留状态

场景框架无法一次性取代所有内容。`SceneContainerStartable` 是一个 `CoreStartable`，在迁移进行过程中保持遗留世界和场景世界同步：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/scene/domain/startable/
//   SceneContainerStartable.kt
@SysUISingleton
class SceneContainerStartable @Inject constructor(/* ... */) : CoreStartable {
    override fun start() {
        if (SceneContainerFlag.isEnabled) {
            hydrateVisibility()
            automaticallySwitchScenes()
            hydrateSystemUiState()
            hydrateWindowController()
            hydrateInteractionState()
            hydrateBackStack()
            // ...
        }
    }
}
```

每个 `hydrate*` 方法负责连接一部分状态：

- **`automaticallySwitchScenes`** 根据设备信号驱动场景变化——例如，成功解锁切换到 `Scenes.Gone`，锁定返回 `Scenes.Lockscreen`，启动梦境时进入 `Scenes.Dream`。
- **`hydrateVisibility`** 控制场景窗口根元素是否可见。
- **`hydrateSystemUiState`** 将活动场景镜像到遗留的 `SysUiState` 标志中，供启动器（Launcher）等其他消费者仍然读取。
- **`hydrateWindowController`** 保持 `NotificationShadeWindowController` 的窗口参数（可聚焦性、可触摸性）与活动场景一致。
- **`hydrateBackStack`** 将场景回退栈送入预测性返回处理器，使系统返回手势能在场景之间正确移动。

这正是 `KeyguardState.mapToSceneContainerContent()`（第 48.15.10 节）能够将遗留的锁屏状态机转换为场景/叠加层键的方式：锁屏过渡交互程序仍在运行，而 `SceneContainerStartable` 将其输出投射到场景容器上。

### 48.16.6 SceneContainerFlag 门控

整个框架由 `SceneContainerFlag` 控制，该标志由 `scene_container` aconfig 标志（`aconfig/systemui.aconfig`）支持：

```kotlin
// frameworks/base/packages/SystemUI/src/com/android/systemui/scene/shared/flag/
//   SceneContainerFlag.kt
object SceneContainerFlag {
    @JvmField var isEnabledOnVariant: Boolean = true

    @JvmStatic
    inline val isEnabled
        get() = sceneContainer() && isEnabledOnVariant
}
```

`isEnabledOnVariant` 允许 SystemUI 变体（例如车载系统）无论 aconfig 标志如何都强制关闭框架，这会在 `Application` 构造函数中尽早设置。在整个代码库中，经过重构的调用点使用 `SceneContainerFlag.isUnexpectedlyInLegacyMode()` / `assertInLegacyMode()` 保护，确保遗留路径和新路径不会同时静默运行。由于该标志在手机上尚未默认启用，本章前面记载的传统控制器仍然是 Android 17 中的发布代码路径，而场景框架则在标志后面超前运行。

### 48.16.7 关键源代码路径（场景框架）

| 路径 | 描述 |
|---|---|
| `frameworks/base/packages/SystemUI/pods/scene/src/api/shared/model/Scenes.kt` | 场景键定义（已移入场景 pod） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/scene/shared/model/Overlays.kt` | 叠加层键定义 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/scene/shared/model/SceneContainerConfig.kt` | 容器配置 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/scene/shared/flag/SceneContainerFlag.kt` | 功能门控 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/scene/domain/interactor/SceneInteractor.kt` | 场景/过渡状态所有者 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/scene/domain/startable/SceneContainerStartable.kt` | 遗留/场景状态桥接 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/scene/SceneContainerFrameworkModule.kt` | 提供 `SceneContainerConfig` 的 Dagger 模块 |
| `frameworks/base/packages/SystemUI/compose/scene/src/com/android/compose/animation/scene/SceneTransitionLayout.kt` | Compose 场景引擎 |
| `frameworks/base/packages/SystemUI/compose/features/src/com/android/systemui/scene/ui/composable/SceneContainer.kt` | SystemUI 场景容器可组合项 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/shade/shared/flag/DualShadeFlag.kt` | 双栏通知栏功能门控 |
## 48.17 动手实践：添加自定义 QS 磁贴

这个动手练习演示了如何向 SystemUI 添加一个新的内置「快速设置（Quick Settings）磁贴」。我们将创建一个「Caffeine（咖啡因）」磁贴，用于保持屏幕常亮。

### 48.17.1 步骤 1：创建磁贴类

在 `tiles` 目录下创建一个新文件：

```
frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tiles/
  CaffeineTile.java
```

```java
package com.android.systemui.qs.tiles;

import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.service.quicksettings.Tile;

import androidx.annotation.Nullable;

import com.android.internal.logging.MetricsLogger;
import com.android.systemui.animation.Expandable;
import com.android.systemui.dagger.qualifiers.Background;
import com.android.systemui.dagger.qualifiers.Main;
import com.android.systemui.plugins.ActivityStarter;
import com.android.systemui.plugins.FalsingManager;
import com.android.systemui.plugins.qs.QSTile.BooleanState;
import com.android.systemui.plugins.statusbar.StatusBarStateController;
import com.android.systemui.qs.QSHost;
import com.android.systemui.qs.QsEventLogger;
import com.android.systemui.qs.logging.QSLogger;
import com.android.systemui.qs.tileimpl.QSTileImpl;
import com.android.systemui.res.R;

import javax.inject.Inject;

/**
 * Quick settings tile: Caffeine (keep screen awake).
 *
 * This tile acquires a partial wake lock to prevent the screen from
 * turning off.  The wake lock is released when the tile is toggled
 * off or when SystemUI is destroyed.
 */
public class CaffeineTile extends QSTileImpl<BooleanState> {

    public static final String TILE_SPEC = "caffeine";

    private final PowerManager.WakeLock mWakeLock;
    private boolean mIsActive = false;

    @Inject
    public CaffeineTile(
            QSHost host,
            QsEventLogger uiEventLogger,
            @Background Looper backgroundLooper,
            @Main Handler mainHandler,
            FalsingManager falsingManager,
            MetricsLogger metricsLogger,
            StatusBarStateController statusBarStateController,
            ActivityStarter activityStarter,
            QSLogger qsLogger,
            PowerManager powerManager) {
        super(host, uiEventLogger, backgroundLooper, mainHandler,
                falsingManager, metricsLogger, statusBarStateController,
                activityStarter, qsLogger);
        mWakeLock = powerManager.newWakeLock(
                PowerManager.FULL_WAKE_LOCK, "SystemUI:CaffeineTile");
    }

    @Override
    public BooleanState newTileState() {
        BooleanState state = new BooleanState();
        state.handlesLongClick = false;
        return state;
    }

    @Override
    protected void handleClick(@Nullable Expandable expandable) {
        mIsActive = !mIsActive;
        if (mIsActive) {
            mWakeLock.acquire();
        } else {
            if (mWakeLock.isHeld()) {
                mWakeLock.release();
            }
        }
        refreshState();
    }

    @Override
    protected void handleUpdateState(BooleanState state, Object arg) {
        state.value = mIsActive;
        state.state = mIsActive ? Tile.STATE_ACTIVE : Tile.STATE_INACTIVE;
        state.label = "Caffeine";
        state.contentDescription = "Keep screen awake";
        // Use an appropriate icon resource. Modern tiles call the
        // QSTileImpl.maybeLoadResourceIcon(int) helper:
        state.icon = maybeLoadResourceIcon(mIsActive
                ? R.drawable.ic_caffeine_on   // You must add these drawables
                : R.drawable.ic_caffeine_off);
    }

    @Override
    public int getMetricsCategory() {
        return 0; // Custom category or use MetricsEvent.QS_CUSTOM
    }

    @Override
    public Intent getLongClickIntent() {
        return new Intent(android.provider.Settings.ACTION_DISPLAY_SETTINGS);
    }

    @Override
    public CharSequence getTileLabel() {
        return "Caffeine";
    }

    @Override
    protected void handleDestroy() {
        super.handleDestroy();
        if (mWakeLock.isHeld()) {
            mWakeLock.release();
        }
    }
}
```

### 48.17.2 步骤 2：在 QS 工厂中注册磁贴

`QSFactoryImpl` 不再使用 `switch` 语句处理磁贴规格。而是持有一个 `Map<String, Provider<QSTileImpl<?>>> mTileMap`，并根据规格进行查找：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tileimpl/
//   QSFactoryImpl.java
protected QSTileImpl createTileInternal(String tileSpec) {
    if (mTileMap.containsKey(tileSpec)) {
        return mTileMap.get(tileSpec).get();
    }
    // ... custom-tile handling
}
```

要注册你的磁贴，只需通过 Dagger 多绑定将其添加到该映射中。在相关的磁贴 Dagger 模块（例如 `QSModule` / `QSHostModule`）中：

```java
@Binds
@IntoMap
@StringKey(CaffeineTile.TILE_SPEC)
abstract QSTileImpl<?> bindCaffeineTile(CaffeineTile tile);
```

无需编辑工厂；该映射由每个 `@IntoMap` 绑定组装而成。

### 48.17.3 步骤 3：添加 Drawable 资源

将图标资源添加到 SystemUI 的 `res/` 目录：

```
frameworks/base/packages/SystemUI/res/drawable/
  ic_caffeine_on.xml    -- Filled coffee cup icon (active state)
  ic_caffeine_off.xml   -- Outlined coffee cup icon (inactive state)
```

对于矢量可绘制对象，使用 24x24dp 并配合适当的着色。

### 48.17.4 步骤 4：添加到默认磁贴列表（可选）

要将磁贴包含在默认 QS 面板中，请修改字符串资源：

```xml
<!-- frameworks/base/packages/SystemUI/res/values/config.xml -->
<string name="quick_settings_tiles_default" translatable="false">
    wifi,cell,battery,flashlight,rotation,caffeine
</string>
```

### 48.17.5 步骤 5：构建和测试

```bash
# Build SystemUI
m SystemUI

# Push to device
adb root
adb remount
adb sync system
adb shell stop
adb shell start

# Or for faster iteration, restart just SystemUI:
adb shell killall com.android.systemui
```

验证磁贴是否出现在 QS 编辑器中。如果不在默认列表中，打开 QS 编辑模式（铅笔图标），将「Caffeine」磁贴拖到激活区域。

### 48.17.6 步骤 6：验证功能

```bash
# Check wake lock state
adb shell dumpsys power | grep -i "wake lock"

# Toggle the tile and verify the wake lock appears/disappears
# Look for: "SystemUI:CaffeineTile" in the output
```

### 48.17.7 QS 磁贴架构总结

```mermaid
graph TD
    subgraph "Your Tile"
        CT["CaffeineTile"]
        CT -->|"extends"| QTI["QSTileImpl<BooleanState>"]
        QTI -->|"implements"| QST["QSTile (plugin interface)"]
    end
    subgraph "QS Framework"
        QSH["QSHost"]
        QSF["QSFactory"]
        QSP["QSPanel"]
        QTV["QSTileView"]
    end
    subgraph "Dagger"
        MOD["Dagger Module<br/>@IntoMap @StringKey"]
    end
    MOD -->|"provides"| CT
    QSH -->|"creates via"| QSF
    QSF -->|"instantiates"| CT
    CT -->|"state updates"| QTV
    QTV -->|"displayed in"| QSP
```

### 48.17.8 测试磁贴

对于单元测试，请遵循 SystemUI 测试目录中的现有模式：

```
frameworks/base/packages/SystemUI/multivalentTests/
```

创建一个测试类，实现以下功能：

1. 模拟 `PowerManager` 和 `PowerManager.WakeLock`
2. 调用 `handleClick()` 并验证唤醒锁的获取
3. 再次调用 `handleClick()` 并验证唤醒锁的释放
4. 调用 `handleDestroy()` 并验证清理操作

```java
@SmallTest
@RunWith(AndroidTestingRunner.class)
public class CaffeineTileTest extends SysuiTestCase {
    private CaffeineTile mTile;
    @Mock private PowerManager mPowerManager;
    @Mock private PowerManager.WakeLock mWakeLock;

    @Before
    public void setUp() {
        MockitoAnnotations.initMocks(this);
        when(mPowerManager.newWakeLock(anyInt(), anyString()))
                .thenReturn(mWakeLock);
        // Create tile with mocked dependencies
    }

    @Test
    public void testClick_acquiresWakeLock() {
        mTile.handleClick(null);
        verify(mWakeLock).acquire();
    }

    @Test
    public void testDoubleClick_releasesWakeLock() {
        when(mWakeLock.isHeld()).thenReturn(true);
        mTile.handleClick(null);  // ON
        mTile.handleClick(null);  // OFF
        verify(mWakeLock).release();
    }

    @Test
    public void testDestroy_releasesWakeLock() {
        when(mWakeLock.isHeld()).thenReturn(true);
        mTile.handleClick(null);  // ON
        mTile.handleDestroy();
        verify(mWakeLock).release();
    }
}
```

---
## 总结

SystemUI 是一个庞大且持续演进的代码库，几乎实现了 Android 上所有的系统级 UI 界面。本章涵盖以下内容：

| 章节 | 关键类 | 代码行数（约） |
|---|---|---|
| 架构 | `SystemUIApplicationImpl`、`GlobalRootComponent`、`SysUIComponent`、`CoreStartable` | ~500 |
| 状态栏 | `CentralSurfacesImpl`、`StatusBarWindowControllerImpl`、`HomeStatusBarViewModel` | ~2,800 |
| 通知面板 | `NotificationPanelViewController`、`ShadeController`、`NotificationStackScrollLayout` | ~4,300 |
| 快捷设置 | `QSHost`、`QSTileImpl`、`QSPanel`、`CustomTile` | ~2,000 |
| 锁屏 | `KeyguardViewMediator`、`StatusBarKeyguardViewManager`、Bouncer（安全挑战界面） | ~4,600 |
| 最近应用 | `OverviewProxyRecentsImpl`、`LauncherProxyService` | ~110 |
| 音量对话框 | `VolumeDialogControllerImpl`、`VolumeDialog`（位于 `volume/dialog/`） | ~2,900 |
| 电源菜单 | `GlobalActionsComponent`、`GlobalActionsDialogLite` | ~3,100 |
| 截图 | `ScreenshotController`、`ImageCapture`、`ImageExporter` | ~1,200 |
| 多屏展示 | `PerDisplayRepository`、`StatusBarWindowControllerStore` | ~300 |
| 导航栏 | `NavigationBarView`、`EdgeBackGestureHandler`、`NavigationModeController` | ~2,500 |
| Monet / 动态色彩 | `ThemeOverlayController`、`ColorScheme`、`TonalPalette`、`DynamicColors` | ~1,600 |
| 锁屏深度解析 | `KeyguardState`、`KeyguardTransitionInteractor`、`BiometricUnlockInteractor` | ~4,600 |

该代码库正从单一控制器架构转向分层的数据/领域/UI 架构，配合 Dagger 依赖注入（DI）、Kotlin 协程和 Jetpack Compose。Android 17 中的关键现代化工作包括：

- **场景框架（"flexiglass"）**——使用 Compose 的 `SceneTransitionLayout` 替换 `CentralSurfacesImpl` 和 `NotificationPanelViewController`，通过场景和叠加层实现（`SceneContainerFlag`，第 48.16 节）
- **`pods/` 模块化**——将功能模块（场景、面板、快捷设置、状态栏、通知等）提取为独立可构建的 Soong 模块
- **首页状态栏流水线**——使用 MVVM 架构的 `HomeStatusBarViewModel` / `HomeStatusBarViewBinder` 替换 `CollapsedStatusBarFragment`
- **快捷设置 Compose**——`QSFragmentCompose` 替换旧版 `QSFragment` / `QSImpl`
- **音量 MVI 重写**——`volume/dialog/` 替换 `VolumeDialogImpl`
- **双面板**——分别展示通知和快捷设置的面板（`NotificationsShade` / `QuickSettingsShade` 叠加层，`DualShadeFlag`）
- **预测性返回（Predictive Back）**——带动画预览的后退手势
- **StatusBarConnectedDisplays**——外部显示屏上的状态栏

### 关键源码路径

| 路径 | 描述 |
|---|---|
| `frameworks/base/packages/SystemUI/AndroidManifest.xml` | 进程声明 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/application/impl/SystemUIApplicationImpl.java` | 应用启动 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/SystemUIService.java` | 入口服务 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/SystemUIInitializer.java` | Dagger 初始化 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/GlobalRootComponent.java` | 根依赖注入组件 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/SysUIComponent.java` | 主依赖注入子组件 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/SystemUICoreStartableModule.kt` | 可启动组件绑定 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/SystemUIModule.java` | 模块聚合器 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/dagger/PerDisplayRepositoriesModule.kt` | 多屏依赖注入 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/CentralSurfaces.java` | 状态栏接口 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/CentralSurfacesImpl.java` | 状态栏实现 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/StatusBarKeyguardViewManager.java` | 锁屏桥接 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/window/StatusBarWindowControllerImpl.java` | 状态栏窗口 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/pipeline/shared/ui/viewmodel/HomeStatusBarViewModel.kt` | 状态栏内容（视图模型） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/phone/fragment/dagger/HomeStatusBarComponent.java` | 每屏状态栏子组件 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/shade/NotificationPanelViewController.java` | 通知面板 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/shade/ShadeController.java` | 面板抽象 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/shade/NotificationShadeWindowControllerImpl.java` | 面板窗口 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/qs/QSHost.java` | 快捷设置磁贴管理 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/qs/QSPanel.java` | 快捷设置磁贴网格 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tileimpl/QSTileImpl.java` | 磁贴基类 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/qs/tiles/` | 内置磁贴 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/qs/external/CustomTile.java` | 第三方磁贴 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/qs/pipeline/` | 新磁贴流水线 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/keyguard/KeyguardViewMediator.java` | 锁屏逻辑 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/bouncer/` | Bouncer（安全挑战，MVI 架构） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/NavigationBarControllerImpl.java` | 导航栏控制器 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/NavigationModeController.java` | 导航栏模式追踪 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/views/NavigationBarView.java` | 导航栏视图 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/navigationbar/gestural/EdgeBackGestureHandler.java` | 手势导航 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/volume/VolumeDialogControllerImpl.java` | 音量状态 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/volume/dialog/VolumeDialog.kt` | 音量对话框 UI（MVI） |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/globalactions/GlobalActionsComponent.java` | 电源菜单入口 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/globalactions/GlobalActionsImpl.java` | 电源菜单默认实现 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/globalactions/GlobalActionsDialogLite.java` | 电源菜单对话框 UI |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/screenshot/ScreenshotController.kt` | 截图流程 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/screenshot/TakeScreenshotService.java` | 截图服务 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/recents/OverviewProxyRecentsImpl.java` | 最近应用代理 |
| `frameworks/base/packages/SystemUI/src/com/android/systemui/display/dagger/SystemUIDisplaySubcomponent.kt` | 显示范围依赖注入 |
| `frameworks/base/packages/SystemUI/plugin/src/com/android/systemui/plugins/qs/QSTile.java` | 磁贴插件接口 |
| `frameworks/base/packages/SystemUI/plugin/src/com/android/systemui/plugins/GlobalActions.java` | 电源菜单插件 |
| `frameworks/base/packages/SystemUI/plugin/src/com/android/systemui/plugins/VolumeDialogController.java` | 音量插件 |