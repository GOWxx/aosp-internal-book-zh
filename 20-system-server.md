# 第 20 章：system_server

`system_server` 进程是 Android 框架跳动的心脏。它在早期启动期间由 Zygote 孵化而生，承载着一百多个 Java 系统服务，这些服务共同管理设备的方方面面：活动（Activity）、窗口（Window）、包（Package）、电源（Power）、网络（Networking）、通知（Notification）、输入（Input）、显示（Display）、音频（Audio）、安全（Security）等等。每个 Android 应用每秒钟通过 Binder IPC 与 `system_server` 交互数十次，即使开发者从未写过一行提及它的代码也是如此。

本章追溯 `system_server` 从 Zygote 创建开始，经历其多阶段启动序列的过程，编录它承载的服务，解释其线程模型，检查防止死锁的 Watchdog，并提供检查运行中系统的动手练习。

---
## 20.1 system_server 进程

### 20.1.1 从 Zygote 诞生

当 Android 运行时（Android runtime）启动时，`init` 会启动 `app_process`，后者创建出 Zygote 进程。Zygote 预加载通用类和资源，然后将 `system_server` 作为其第一个子进程 fork 出来。这种基于 fork 的创建方式让 `system_server` 获得了巨大的先发优势：所有预加载的框架类、通用库和共享资源都已经通过写时复制内存（copy-on-write memory）映射到其地址空间中。

`SystemServer.java` 中的入口点非常简洁。位于第 710 行：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 710
public static void main(String[] args) {
    new SystemServer().run();
}
```

构造函数记录了基本的启动信息（第 714-727 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 714
public SystemServer() {
    // Check for factory test mode.
    mFactoryTestMode = FactoryTest.getMode();

    // Record process start information.
    mStartCount = SystemProperties.getInt(SYSPROP_START_COUNT, 0) + 1;
    mRuntimeStartElapsedTime = SystemClock.elapsedRealtime();
    mRuntimeStartUptime = SystemClock.uptimeMillis();
    Process.setStartTimes(mRuntimeStartElapsedTime, mRuntimeStartUptime,
            mRuntimeStartElapsedTime, mRuntimeStartUptime);

    // Remember if it's runtime restart or reboot.
    mRuntimeRestart = mStartCount > 1;
}
```

`mStartCount` 字段记录了 `system_server` 已启动的次数。值大于 1 表示这是一次运行时重启（runtime restart），而非全新启动（fresh boot）——这个区分很重要，因为运行时重启会跳过某些一次性的初始化步骤。

### 20.1.2 `run()` 方法——初始化一切

`run()` 方法（第 852 行）是所有初始化的发生地。它遵循精心排定的顺序：

```
run()
  |
  +-- InitBeforeStartServices
  |     +-- Record start info in system properties
  |     +-- Initialize time zone
  |     +-- Set Binder to warn on blocking calls
  |     +-- Configure SQLite defaults
  |     +-- Prepare main looper
  |     +-- Start SystemServerInitThreadPool
  |     +-- Enqueue SystemConfig loading
  |     +-- Load libandroid_servers.so
  |     +-- Spawn fd leak check thread (debug builds)
  |     +-- Check for pending shutdown
  |     +-- Create system context
  |     +-- Create SystemServiceManager
  |
  +-- Start services
  |     +-- startBootstrapServices()
  |     +-- startCoreServices()
  |     +-- startOtherServices()
  |     +-- startApexServices()
  |     +-- updateWatchdogTimeout()
  |
  +-- Enter Looper.loop() -- runs forever
```

几个关键的前期步骤值得关注。

**Binder 线程池（Binder thread pool）配置：**

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 510
private static final int sMaxBinderThreads = 31;
// ...
// line 948
BinderInternal.setMaxThreads(sMaxBinderThreads);
```

system_server 将其 Binder 线程池提高到 31 个线程，远高于普通应用默认的 15 个。这是必要的，因为 `system_server` 同时服务于数百个客户端进程。

**主 Looper（Main looper）准备：**

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 954
android.os.Process.setThreadPriority(
        android.os.Process.THREAD_PRIORITY_FOREGROUND);
Looper.prepareMainLooper();
Looper.getMainLooper().setSlowLogThresholdMs(
        SLOW_DISPATCH_THRESHOLD_MS, SLOW_DELIVERY_THRESHOLD_MS);
```

主线程获得前台优先级（foreground priority），其 Looper 被配置为对耗时超过 100ms 的分发或 200ms 的传递记录警告。这些阈值有助于识别性能问题。

**系统上下文（System context）创建：**

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1176
private void createSystemContext() {
    ActivityThread activityThread = ActivityThread.systemMain();
    mSystemContext = activityThread.getSystemContext();
    mSystemContext.setTheme(DEFAULT_SYSTEM_THEME);

    final Context systemUiContext = activityThread.getSystemUiContext();
    systemUiContext.setTheme(DEFAULT_SYSTEM_THEME);
    Trace.registerWithPerfetto();
}
```

虽然 `system_server` 并非典型的 Android 应用，但它需要一个 `ActivityThread` 和 `Context` 来访问资源、数据库、内容提供器以及框架 API 的其他部分。

**系统服务管理器（SystemServiceManager）创建：**

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1001
mSystemServiceManager = new SystemServiceManager(mSystemContext);
mSystemServiceManager.setStartInfo(mRuntimeRestart,
        mRuntimeStartElapsedTime, mRuntimeStartUptime);
mDumper.addDumpable(mSystemServiceManager);

LocalServices.addService(SystemServiceManager.class, mSystemServiceManager);
```

`SystemServiceManager` 是核心协调器。它维护所有已启动的 `SystemService` 实例列表，驱动引导阶段（boot phase）转换，并分发用户生命周期事件。它作为本地服务（local service）发布，因此 `system_server` 内的任何代码都可以在无需 Binder 的情况下访问它。

### 20.1.3 服务模块组织

`frameworks/base/services/` 目录按功能区域组织服务。主要模块是 `services/java/`，其中包含 `SystemServer.java` 自身；核心模块 `services/core/` 在 `com.android.server` 直接下托管了大部分服务。围绕它的有大约四十八个功能特定的模块（具体集合随发行版而略有变化）：

```
frameworks/base/services/
  +-- java/              # SystemServer.java entry point
  +-- core/              # Core services (many sub-packages)
  +-- accessibility/     # AccessibilityManagerService
  +-- appfunctions/      # AppFunctionManagerService
  +-- appprediction/     # AppPredictionManagerService
  +-- appwidget/         # AppWidgetService
  +-- autofill/          # AutofillManagerService
  +-- backup/            # BackupManagerService
  +-- companion/         # CompanionDeviceManagerService
  +-- contentcapture/    # ContentCaptureManagerService
  +-- contentrestriction/ # ContentRestrictionService (Android 17)
  +-- contentsuggestions/ # ContentSuggestionsManagerService
  +-- contextualsearch/  # ContextualSearchManagerService
  +-- coverage/          # CoverageService
  +-- credentials/       # CredentialManagerService
  +-- devicepolicy/      # DevicePolicyManagerService
  +-- flags/             # FeatureFlagsService
  +-- midi/              # MidiService
  +-- musicrecognition/  # MusicRecognitionManagerService
  +-- net/               # NetworkManagementService
  +-- people/            # PeopleService
  +-- permission/        # AccessCheckingService
  +-- print/             # PrintManagerService
  +-- profcollect/       # ProfcollectForwardingService
  +-- restrictions/      # RestrictionsManagerService
  +-- searchui/          # SearchUiManagerService
  +-- selectiontoolbar/  # SelectionToolbarManagerService
  +-- serial/            # SerialManagerService (Android 17 wired serial API)
  +-- smartspace/        # SmartspaceManagerService
  +-- supervision/       # SupervisionService
  +-- systemcaptions/    # SystemCaptionsManagerService
  +-- texttospeech/      # TextToSpeechManagerService
  +-- translation/       # TranslationManagerService
  +-- usage/             # UsageStatsService, StorageStatsService
  +-- usb/               # UsbService
  +-- voiceinteraction/  # VoiceInteractionManagerService
  +-- wifi/              # (managed via APEX jar)
  +-- ...                # plus more feature modules
```

`serial/` 模块是 Android 17 的新增内容：它托管 `SerialManagerService`，即 20.29 节介绍的有线串口 API（Serial API）在 system_server 中的那一半。

### 20.1.4 四个启动阶段

初始化完成后，`SystemServer.run()` 会严格按顺序调用四个方法（第 1047-1050 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1043
// Start services.
try {
    t.traceBegin("StartServices");
    // ...
    startBootstrapServices(t);
    startCoreServices(t);
    startOtherServices(t);
    startApexServices(t);
    // ...
}
```

所有服务启动后，主线程在第 1097 行进入 `Looper.loop()`，且永远不会返回：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1097
// Loop forever.
Looper.loop();
throw new RuntimeException("Main thread loop unexpectedly exited");
```

下面的 Mermaid 图展示了完整的生命周期：

```mermaid
graph TD
    A["Zygote forks system_server"] --> B["SystemServer.main()"]
    B --> C["SystemServer.run()"]
    C --> D["InitBeforeStartServices"]
    D --> D1["Prepare main Looper"]
    D --> D2["Load libandroid_servers.so"]
    D --> D3["Create system Context"]
    D --> D4["Create SystemServiceManager"]
    D4 --> E["startBootstrapServices()"]
    E --> F["startCoreServices()"]
    F --> G["startOtherServices()"]
    G --> H["startApexServices()"]
    H --> I["updateWatchdogTimeout()"]
    I --> J["Looper.loop() -- runs forever"]

    style A fill:#f9f,stroke:#333
    style J fill:#9f9,stroke:#333
```
## 20.2 服务生命周期（Service Lifecycle）

### 20.2.1 SystemService 基类

每个运行在 `system_server` 中的服务都扩展了抽象类 `SystemService`，定义在：

```
frameworks/base/services/core/java/com/android/server/SystemService.java
```

该类使用 `@SystemApi(client = Client.SYSTEM_SERVER)` 注解，使其成为系统服务器模块的稳定 API 表面。其核心结构很直接（第 72, 337-360 行）：

```java
// frameworks/base/services/core/java/com/android/server/SystemService.java, line 72
@SystemApi(client = Client.SYSTEM_SERVER)
public abstract class SystemService {

    private final Context mContext;
    private final List<Class<?>> mDependencies;

    // line 337
    public SystemService(@NonNull Context context) {
        this(context, Collections.emptyList());
    }

    // line 357
    public SystemService(@NonNull Context context,
                         @NonNull List<Class<?>> dependencies) {
        mContext = context;
        mDependencies = Objects.requireNonNull(dependencies);
    }
```

`dependencies` 列表由 Ravenwood 无设备测试环境使用，用于了解支持特定测试所需的传递依赖。在生产环境中，大多数服务传递一个空列表。

### 20.2.2 生命周期回调

`SystemService` 定义了以下生命周期回调：

| 回调 | 调用时机 | 目的 |
|----------|-------------|---------|
| `onStart()` | 服务创建 | 通过 `publishBinderService()` 发布 Binder 接口 |
| `onBootPhase(int)` | 每个启动阶段 | 响应系统就绪里程碑 |
| `onUserStarting(TargetUser)` | 用户启动 | 初始化每个用户的状态 |
| `onUserUnlocking(TargetUser)` | 用户解锁中 | 访问凭据加密存储（CE storage） |
| `onUserUnlocked(TargetUser)` | 用户已解锁 | 解锁后的初始化 |
| `onUserSwitching(from, to)` | 用户切换 | 转移前台用户状态 |
| `onUserStopping(TargetUser)` | 用户停止中 | 访问 CE 存储的最后机会 |
| `onUserStopped(TargetUser)` | 用户已停止 | 进程销毁后的最终清理 |
| `onUserCompletedEvent(TargetUser, type)` | 用户事件完成后 | 延迟的非紧急处理 |

`onStart()` 方法是唯一抽象方法（第 412 行）：

```java
// frameworks/base/services/core/java/com/android/server/SystemService.java, line 412
public abstract void onStart();
```

所有其他回调都有空的默认实现，允许服务只覆盖需要的方法。

**源码中的重要注释：**

> 注意：所有生命周期方法都在系统服务器的主 looper 线程上调用。

这意味着生命周期回调不能阻塞。长时间运行的初始化必须分派到后台线程。

### 20.2.3 发布服务

`SystemService` 提供了三种发布接口的机制：

**1. Binder 服务** -- 其他进程可通过 `ServiceManager` 访问（第 578-608 行）：

```java
// frameworks/base/services/core/java/com/android/server/SystemService.java, line 578
protected final void publishBinderService(@NonNull String name,
        @NonNull IBinder service) {
    publishBinderService(name, service, false);
}

// line 606
protected final void publishBinderService(String name, IBinder service,
        boolean allowIsolated, int dumpPriority) {
    ServiceManager.addService(name, service, allowIsolated, dumpPriority);
}
```

**2. 本地服务** -- 仅可在 `system_server` 内通过 `LocalServices` 访问（第 625-627 行）：

```java
// frameworks/base/services/core/java/com/android/server/SystemService.java, line 625
protected final <T> void publishLocalService(Class<T> type, T service) {
    LocalServices.addService(type, service);
}
```

本地服务避免了进程内通信的 Binder IPC 开销。许多服务同时发布 Binder 接口（供应用使用）和本地接口（供其他系统服务使用）。

**3. 直接注册** -- 某些服务绕过 `SystemService`，直接通过 `ServiceManager.addService()` 注册。这种较旧的模式仍被那些早于 `SystemService` 框架的服务使用。

### 20.2.4 启动阶段（Boot Phases）

启动阶段允许服务将其初始化与整个系统的就绪状态同步。每个阶段是一个数字常量，服务按升序接收它们。`SystemService.java` 中定义的阶段（第 80-124 行）：

| 阶段 | 值 | 常量 | 含义 |
|-------|-------|----------|---------|
| 等待默认显示 | 100 | `PHASE_WAIT_FOR_DEFAULT_DISPLAY` | 显示管理器已提供默认显示 |
| 等待传感器服务 | 200 | `PHASE_WAIT_FOR_SENSOR_SERVICE` | SensorService 可用（隐藏，内部） |
| 锁定设置就绪 | 480 | `PHASE_LOCK_SETTINGS_READY` | 锁定设置数据可获取 |
| 系统服务就绪 | 500 | `PHASE_SYSTEM_SERVICES_READY` | PowerManager、PackageManager 等核心服务可安全调用 |
| 设备特定服务就绪 | 520 | `PHASE_DEVICE_SPECIFIC_SERVICES_READY` | OEM/设备特定服务可用 |
| Activity 管理器就绪 | 550 | `PHASE_ACTIVITY_MANAGER_READY` | 服务可以广播 Intent |
| 第三方应用可启动 | 600 | `PHASE_THIRD_PARTY_APPS_CAN_START` | 应用可以对服务进行 Binder 调用 |
| 启动完成 | 1000 | `PHASE_BOOT_COMPLETED` | 启动完成，主屏幕应用已启动 |

`SystemServiceManager` 将阶段分派给所有已注册的服务：

```java
// SystemServiceManager iterates all services:
// for each service: service.onBootPhase(phase)
```

```mermaid
graph LR
    A["PHASE_WAIT_FOR_DEFAULT_DISPLAY<br/>100"] --> B["PHASE_WAIT_FOR_SENSOR_SERVICE<br/>200"]
    B --> C["PHASE_LOCK_SETTINGS_READY<br/>480"]
    C --> D["PHASE_SYSTEM_SERVICES_READY<br/>500"]
    D --> E["PHASE_DEVICE_SPECIFIC_SERVICES_READY<br/>520"]
    E --> F["PHASE_ACTIVITY_MANAGER_READY<br/>550"]
    F --> G["PHASE_THIRD_PARTY_APPS_CAN_START<br/>600"]
    G --> H["PHASE_BOOT_COMPLETED<br/>1000"]

    style A fill:#fdd,stroke:#333
    style D fill:#ffd,stroke:#333
    style H fill:#dfd,stroke:#333
```

启动阶段形成了一种约定：需要调用 `PowerManager` 的服务应等待直到 `PHASE_SYSTEM_SERVICES_READY` (500)，而需要启动第三方应用组件的服务应等待直到 `PHASE_THIRD_PARTY_APPS_CAN_START` (600)。

### 20.2.5 TargetUser 与用户生命周期

`TargetUser` 内部类（第 147-246 行）包装了用于生命周期回调的用户信息：

```java
// frameworks/base/services/core/java/com/android/server/SystemService.java, line 147
public static final class TargetUser {
    private final @UserIdInt int mUserId;
    private final boolean mFull;
    private final boolean mProfile;
    private final String mUserType;
    private final boolean mPreCreated;
    // ...
}
```

服务可以覆盖 `isUserSupported(TargetUser)`（第 428 行），以选择退出针对特定用户类型的生命周期回调。例如，一个仅适用于完整用户（而非配置文件）的服务可以对配置文件用户返回 `false`，从而避免不必要的逐用户初始化。

`UserCompletedEventType`（第 254-326 行）允许批量通知已完成的用户事件。这是一种性能优化——需要响应多个用户事件的服务可以在 `onUserCompletedEvent()` 中一起处理它们，而不是逐个处理。

### 20.2.6 SystemServiceManager

`SystemServiceManager`（定义在 `SystemServiceManager.java` 中，第 75-138 行）是协调器：

```java
// frameworks/base/services/core/java/com/android/server/SystemServiceManager.java, line 75
public final class SystemServiceManager implements Dumpable {
    private List<SystemService> mServices;
    private Set<String> mServiceClassnames;
    private int mCurrentPhase = -1;
    // ...
}
```

它提供了几个 `startService()` 变体：

1. **按类** -- `startService(Class<T>)` -- 用于 `services.jar` 中的服务
2. **按类名** -- `startService(String)` -- 用于系统服务器类路径上但不在 `services.jar` 中的服务
3. **从 JAR** -- `startServiceFromJar(String, String)` -- 用于独立 APEX JAR 中的服务（如 WiFi、蓝牙、Connectivity）

基于 JAR 的加载（第 167-173 行）使用 `PathClassLoader`：

```java
// frameworks/base/services/core/java/com/android/server/SystemServiceManager.java, line 167
public SystemService startServiceFromJar(String className, String path) {
    PathClassLoader pathClassLoader =
            SystemServerClassLoaderFactory.getOrCreateClassLoader(
                    path, this.getClass().getClassLoader(), isJarInTestApex(path));
    final Class<SystemService> serviceClass =
            loadClassFromLoader(className, pathClassLoader);
    return startService(serviceClass);
}
```

这种模块化加载允许主线模块（WiFi、蓝牙、Connectivity、UWB）通过 APEX 交付其系统服务，而不是编译到平台单体中。
## 20.3 关键服务目录

### 20.3.1 引导服务（Bootstrap Services）

引导服务构成了关键的依赖链。它们之间存在循环依赖，无法实现简单的顺序初始化，因此它们在特殊的 `startBootstrapServices()` 方法中启动。按 `SystemServer.java` 中的启动顺序列出：

| # | 服务 | 类 | 用途 |
|---|---------|-------|---------|
| 1 | Watchdog | `Watchdog` | 死锁检测（最先启动） |
| 2 | PlatformCompat | `PlatformCompat` | 应用兼容性框架 |
| 3 | FileIntegrityService | `FileIntegrityService` | 文件系统完整性验证（fs-verity）支持 |
| 4 | Installer | `Installer` | 软件包安装守护进程接口 |
| 5 | DeviceIdentifiersPolicyService | `DeviceIdentifiersPolicyService` | 设备标识符访问策略 |
| 6 | FeatureFlagsService | `FeatureFlagsService` | 运行时功能标志覆盖 |
| 7 | UriGrantsManagerService | `UriGrantsManagerService.Lifecycle` | 内容URI权限授予 |
| 8 | PowerStatsService | `PowerStatsService` | 电源轨功率数据追踪 |
| 9 | AccessCheckingService | `AccessCheckingService` | 权限与应用操作（app-ops）管理 |
| 10 | **ActivityTaskManagerService** | `ActivityTaskManagerService.Lifecycle` | Activity/任务管理 |
| 11 | **ActivityManagerService** | `ActivityManagerService.Lifecycle` | 进程生命周期管理 |
| 12 | DataLoaderManagerService | `DataLoaderManagerService` | 增量数据加载 |
| 13 | **PowerManagerService** | `PowerManagerService` | 电源状态管理 |
| 14 | ThermalManagerService | `ThermalManagerService` | 温控限频 |
| 15 | RecoverySystemService | `RecoverySystemService.Lifecycle` | OTA更新与恢复 |
| 16 | LightsService | `LightsService` | LED与背光控制 |
| 17 | **DisplayManagerService** | `DisplayManagerService` | 显示设备管理 |
| 18 | DomainVerificationService | `DomainVerificationService` | 应用链接验证 |
| 19 | **PackageManagerService** | `PackageManagerService` | 软件包/APK管理 |
| 20 | UserManagerService | `UserManagerService.LifeCycle` | 多用户管理 |
| 21 | OverlayManagerService | `OverlayManagerService` | 运行时资源叠加层（RRO） |
| 22 | ResourcesManagerService | `ResourcesManagerService` | 资源包管理 |
| 23 | SensorPrivacyService | `SensorPrivacyService` | 摄像头/麦克风隐私开关 |
| 24 | SensorService | `SensorService` | 传感器硬件抽象层（HAL）接口 |

### 20.3.2 核心服务（Core Services）

核心服务不纠缠在引导依赖网中，但仍然至关重要。来自 `startCoreServices()`：

| # | 服务 | 类 | 用途 |
|---|---------|-------|---------|
| 1 | SystemConfigService | `SystemConfigService` | 系统配置 |
| 2 | BatteryService | `BatteryService` | 电池电量追踪 |
| 3 | UsageStatsService | `UsageStatsService` | 应用使用统计 |
| 4 | WebViewUpdateService | `WebViewUpdateService` | WebView提供方管理 |
| 5 | CachedDeviceStateService | `CachedDeviceStateService` | 设备状态缓存 |
| 6 | BinderCallsStatsService | `BinderCallsStatsService.LifeCycle` | Binder调用指标 |
| 7 | LooperStatsService | `LooperStatsService.Lifecycle` | Handler消息耗时统计 |
| 8 | RollbackManagerService | `RollbackManagerService` | APK回滚管理 |
| 9 | NativeTombstoneManagerService | `NativeTombstoneManagerService` | 原生层崩溃追踪 |
| 10 | BugreportManagerService | `BugreportManagerService` | 错误报告捕获 |
| 11 | GpuService | `GpuService` | GPU驱动程序管理 |
| 12 | RemoteProvisioningService | `RemoteProvisioningService` | 远程密钥配置 |

### 20.3.3 其他服务（主要子集）

`startOtherServices()` 方法是最大的——它启动了大部分系统服务。以下是按功能领域组织的综合目录：

#### 安全与凭据

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| KeyChainSystemService | `KeyChainSystemService` | `security/` | 证书管理 |
| KeyAttestationApplicationIdProvider | 直接注册 | `security/` | 密钥认证标识符 |
| LockSettingsService | `LockSettingsService.Lifecycle` | `locksettings/` | 屏幕锁定与加密 |
| PersistentDataBlockService | `PersistentDataBlockService` | `pdb/` | 恢复出厂设置保护 |
| OemLockService | `OemLockService` | `oemlock/` | 引导加载程序锁定状态 |
| TrustManagerService | `TrustManagerService` | `trust/` | 信任代理（Smart Lock） |
| BiometricService | `BiometricService` | `biometrics/` | 生物识别协调 |
| AuthService | `AuthService` | `biometrics/` | 认证路由 |
| FaceService | `FaceService` | `biometrics/sensors/face/` | 面部解锁 |
| FingerprintService | `FingerprintService` | `biometrics/sensors/fingerprint/` | 指纹解锁 |
| AttestationVerificationService | `AttestationVerificationManagerService` | `security/` | 认证验证 |
| AdvancedProtectionService | `AdvancedProtectionService.Lifecycle` | `security/advancedprotection/` | 高级保护模式 |
| CredentialManagerService | `CredentialManagerService` | `credentials/` | 凭据管理 |

#### 窗口、显示与输入

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| **WindowManagerService** | `WindowManagerService` | `wm/` | 窗口管理与合成 |
| **InputManagerService** | `InputManagerService.Lifecycle` | `input/` | 输入事件路由 |
| InputMethodManagerService | `InputMethodManagerService.Lifecycle` | `inputmethod/` | 软键盘管理 |
| AccessibilityManagerService | `AccessibilityManagerService.Lifecycle` | `accessibility/` | 无障碍功能 |
| DeviceStateManagerService | `DeviceStateManagerService` | `devicestate/` | 可折叠/姿态状态 |
| ColorDisplayService | `ColorDisplayService` | `display/color/` | 护眼模式、色彩校正 |
| UiModeManagerService | `UiModeManagerService` | core | 车载/电视/手表模式检测 |

#### 网络

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| NetworkManagementService | `NetworkManagementService` | `net/` | 网络接口管理 |
| NetworkPolicyManagerService | `NetworkPolicyManagerService` | `net/` | 数据使用策略 |
| ConnectivityService | 从APEX JAR加载 | connectivity模块 | 网络连接管理 |
| VpnManagerService | `VpnManagerService` | core | VPN管理 |
| WiFiService | 从APEX JAR加载 | WiFi模块 | Wi-Fi管理 |
| WiFiScanningService | 从APEX JAR加载 | WiFi模块 | Wi-Fi扫描 |
| WiFiAwareService | 从APEX JAR加载 | WiFi模块 | Wi-Fi Aware（NAN） |
| WiFiP2pService | 从APEX JAR加载 | WiFi模块 | Wi-Fi Direct |
| BluetoothService | 从APEX JAR加载 | 蓝牙模块 | 蓝牙管理 |
| NetworkStatsService | 从APEX JAR加载 | connectivity模块 | 网络流量统计 |

#### 存储与软件包管理

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| StorageManagerService | `StorageManagerService.Lifecycle` | core | 卷与存储管理 |
| StorageStatsService | `StorageStatsService.Lifecycle` | `usage/` | 存储使用统计 |
| DeviceStorageMonitorService | `DeviceStorageMonitorService` | `storage/` | 低存储空间警告 |
| BackupManagerService | `BackupManagerService.Lifecycle` | `backup/` | 应用备份与恢复 |
| BlobStoreManagerService | `BlobStoreManagerService` | `blob/` | 共享二进制大对象 |

#### 电源与温控

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| HintManagerService | `HintManagerService` | `power/hint/` | 向HAL发送性能提示 |
| DeviceIdleController | `DeviceIdleController` | core | 打盹（Doze）模式管理 |
| DreamManagerService | `DreamManagerService` | `dreams/` | 屏幕保护与打盹界面 |
| TwilightService | `TwilightService` | `twilight/` | 日出/日落时间追踪 |

#### 音频、媒体与相机

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| **AudioService** | `AudioService.Lifecycle` | `audio/` | 音频路由与音量 |
| SoundTriggerMiddlewareService | `SoundTriggerMiddlewareService.Lifecycle` | `soundtrigger_middleware/` | “Hey Google”检测 |
| SoundTriggerService | `SoundTriggerService` | `soundtrigger/` | 声音触发器管理 |
| MediaSessionService | `MediaSessionService` | `media/` | 媒体播放控制 |
| MediaRouterService | `MediaRouterService` | `media/` | 媒体输出路由 |
| MediaProjectionManagerService | `MediaProjectionManagerService` | `media/projection/` | 屏幕录制/投屏 |
| MediaResourceMonitorService | `MediaResourceMonitorService` | `media/` | 媒体资源追踪 |
| MediaMetricsManagerService | `MediaMetricsManagerService` | `media/metrics/` | 媒体性能指标 |
| CameraServiceProxy | `CameraServiceProxy` | `camera/` | 相机服务协调 |
| BroadcastRadioService | `BroadcastRadioService` | `broadcastradio/` | 调幅/调频广播 |

#### 通知与状态栏

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| **NotificationManagerService** | `NotificationManagerService` | `notification/` | 通知管理 |
| StatusBarManagerService | `StatusBarManagerService` | `statusbar/` | 状态栏控制 |

#### 位置、时间与传感器

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| LocationManagerService | `LocationManagerService.Lifecycle` | `location/` | 定位提供方 |
| TimeDetectorService | `TimeDetectorService.Lifecycle` | `timedetector/` | 自动时间设置 |
| TimeZoneDetectorService | `TimeZoneDetectorService.Lifecycle` | `timezonedetector/` | 时区检测 |
| LocationTimeZoneManagerService | `LocationTimeZoneManagerService.Lifecycle` | `timezonedetector/location/` | 基于位置的时区 |
| NetworkTimeUpdateService | `NetworkTimeUpdateService` | `timedetector/` | NTP时间同步 |
| GnssTimeUpdateService | `GnssTimeUpdateService.Lifecycle` | `timedetector/` | GPS时间同步 |
| CountryDetectorService | `CountryDetectorService` | core | 国家检测 |
| AltitudeService | `AltitudeService.Lifecycle` | `location/altitude/` | 海拔数据 |
| SensorNotificationService | `SensorNotificationService` | core | 传感器事件通知 |

#### 应用管理

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| DevicePolicyManagerService | `DevicePolicyManagerService.Lifecycle` | `devicepolicy/` | 企业设备管理 |
| ShortcutService | `ShortcutService.Lifecycle` | `pm/` | 应用快捷方式 |
| LauncherAppsService | `LauncherAppsService` | `pm/` | 启动器-应用交互 |
| CrossProfileAppsService | `CrossProfileAppsService` | `pm/` | 跨配置文件应用启动 |
| AppHibernationService | `AppHibernationService` | `apphibernation/` | 未使用应用休眠 |
| AppBindingService | `AppBindingService.Lifecycle` | `appbinding/` | 系统应用绑定 |
| BackgroundInstallControlService | `BackgroundInstallControlService` | `pm/` | 后台安装控制 |
| GameManagerService | `GameManagerService.Lifecycle` | `app/` | 游戏模式管理 |

#### 通信

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| TelecomLoaderService | `TelecomLoaderService` | `telecom/` | 通讯服务加载 |
| TelephonyRegistry | `TelephonyRegistry` | core | 电话事件广播 |
| MmsServiceBroker | `MmsServiceBroker` | core | 彩信服务协调 |
| ClipboardService | `ClipboardService` | `clipboard/` | 系统剪贴板 |

#### 作业与调度

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| **AlarmManagerService** | `AlarmManagerService` | `alarm/` | 闹钟调度 |
| **JobSchedulerService** | `JobSchedulerService` | `job/` | 延迟作业调度 |

#### 内容与搜索

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| AccountManagerService | `AccountManagerService.Lifecycle` | `accounts/` | 账户管理 |
| ContentService | `ContentService.Lifecycle` | `content/` | 内容提供方同步 |
| SearchManagerService | `SearchManagerService.Lifecycle` | `search/` | 系统搜索 |
| ContentCaptureManagerService | `ContentCaptureManagerService` | `contentcapture/` | 智能内容捕获 |
| AppSearchModule | 从APEX加载 | AppSearch模块 | 设备端搜索索引 |

#### 电视与HDMI

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| HdmiControlService | `HdmiControlService` | `hdmi/` | HDMI-CEC控制 |
| TvInputManagerService | `TvInputManagerService` | `tv/` | 电视输入框架 |
| TvInteractiveAppManagerService | `TvInteractiveAppManagerService` | `tv/interactive/` | 交互式电视应用 |
| TunerResourceManagerService | `TunerResourceManagerService` | `tv/tunerresourcemanager/` | 电视调谐器资源 |

#### 文本与本地化

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| TextServicesManagerService | `TextServicesManagerService.Lifecycle` | `textservices/` | 拼写检查器 |
| TextClassificationManagerService | `TextClassificationManagerService.Lifecycle` | `textclassifier/` | 智能文本选择 |
| FontManagerService | `FontManagerService.Lifecycle` | `graphics/fonts/` | 系统字体管理 |
| LocaleManagerService | `LocaleManagerService` | `locales/` | 按应用设置语言区域 |
| GrammaticalInflectionService | `GrammaticalInflectionService` | `grammaticalinflection/` | 语法性别 |

#### 硬件与外设

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| UsbService | `UsbService.Lifecycle` | `usb/` | USB主机/设备管理 |
| SerialManagerService | `SerialManagerService.Lifecycle` | `serial/` | Android 17有线串口API（由 `enable_wired_serial_api` 控制）；参见20.29节 |
| HardwarePropertiesManagerService | `HardwarePropertiesManagerService` | core | CPU/GPU温度 |
| ConsumerIrService | `ConsumerIrService` | core | 红外发射器 |
| VibratorManagerService | `VibratorManagerService.Lifecycle` | `vibrator/` | 触觉反馈 |
| MultisensoryService | `MultisensoryService.Lifecycle` | `multisensory/` | 多感官设计系统的音频-触觉反馈（由 `enable_multisensory_feedback` 控制，非电视） |
| DockObserver | `DockObserver` | core | 底座状态检测 |
| WiredAccessoryManager | `WiredAccessoryManager` | core | 有线耳机检测 |
| MidiService | `MidiService.Lifecycle` | `midi/` | MIDI设备管理 |

#### AI与智能

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| VoiceInteractionManagerService | `VoiceInteractionManagerService` | `voiceinteraction/` | 语音助手 |
| SpeechRecognitionManagerService | `SpeechRecognitionManagerService` | `speech/` | 语音识别 |
| AppPredictionManagerService | `AppPredictionManagerService` | `appprediction/` | 应用使用预测 |
| SmartspaceManagerService | `SmartspaceManagerService` | `smartspace/` | 简要信息小部件 |
| AttentionManagerService | `AttentionManagerService` | `attention/` | 用户注意力检测 |
| RotationResolverManagerService | `RotationResolverManagerService` | `rotationresolver/` | 基于人脸的方向解析 |
| AmbientContextManagerService | `AmbientContextManagerService` | `ambientcontext/` | 环境上下文检测 |
| WearableSensingManagerService | `WearableSensingManagerService` | `wearable/` | 可穿戴设备传感器处理 |
| OnDeviceIntelligenceManagerService | 从APEX加载 | On-device intelligence | 设备端AI服务 |
| PccSandboxManagerService | `PccSandboxManagerService` | `privatecompute/` | 隐私计算核心沙盒管理（由 `enable_pcc_framework_support` 控制） |
| ContentRestrictionService | `ContentRestrictionService.Lifecycle` | `contentrestriction/` | 内容分类/限制API（由 `content_restriction_api` 控制） |

#### 系统基础设施

| 服务 | 类 | 源码包 | 用途 |
|---------|-------|---------------|---------|
| DropBoxManagerService | `DropBoxManagerService` | core | 错误/诊断日志存储 |
| IncidentCompanionService | `IncidentCompanionService` | `incident/` | 异常事件报告 |
| StatsCompanion | 从APEX加载 | statsd模块 | 指标收集辅助 |
| StatsPullAtomService | `StatsPullAtomService` | `stats/` | 拉取式指标原子 |
| BinaryTransparencyService | `BinaryTransparencyService` | core | 二进制完整性验证 |
| PinnerService | `PinnerService` | `pinner/` | 将关键文件固定到RAM中 |
| TracingServiceProxy | `TracingServiceProxy` | `tracing/` | Perfetto跟踪协调 |
| LogcatManagerService | `LogcatManagerService` | `logcat/` | Logcat访问管理 |
| CoverageService | `CoverageService` | `coverage/` | 代码覆盖率（调试版本） |
| GraphicsStatsService | `GraphicsStatsService` | graphics | 帧耗时统计 |

### 20.3.4 主线模块服务（通过APEX交付）

有几项服务通过主线模块APEX交付，并从独立的JAR文件加载：

| 模块 | JAR路径 | 服务类 |
|--------|----------|-----------------|
| WiFi | `/apex/com.android.wifi/javalib/service-wifi.jar` | WifiService, WifiScanningService, WifiRttService, WifiAwareService, WifiP2pService |
| 蓝牙 | `/apex/com.android.bt/javalib/service-bluetooth.jar` | BluetoothService |
| 网络连接 | `/apex/com.android.tethering/javalib/service-connectivity.jar` | ConnectivityServiceInitializer, NetworkStatsServiceInitializer |
| UWB | `/apex/com.android.uwb/javalib/service-uwb.jar` | UwbService |
| Statsd | `/apex/com.android.os.statsd/javalib/service-statsd.jar` | StatsCompanion.Lifecycle |
| 调度 | `/apex/com.android.scheduling/javalib/service-scheduling.jar` | RebootReadinessManagerService |
| 性能分析 | `/apex/com.android.profiling/javalib/service-profiling.jar` | ProfilingService.Lifecycle |
| 设备锁定 | `/apex/com.android.devicelock/javalib/service-devicelock.jar` | DeviceLockService |

### 20.3.5 核心服务器包结构

`frameworks/base/services/core/java/com/android/server/` 目录包含102个子包和74个顶级Java文件。以下是按功能域组织的完整子包列表：

#### 进程与活动管理
- `am/` -- ActivityManagerService，进程管理，广播分发
- `wm/` -- WindowManagerService，ActivityTaskManagerService，窗口策略
- `app/` -- GameManagerService
- `appbinding/` -- AppBindingService
- `apphibernation/` -- AppHibernationService
- `appop/` -- AppOpsService（应用操作权限）
- `appwindowlayout/` -- AppWindowLayoutSettingsService

#### 软件包管理
- `pm/` -- PackageManagerService，UserManagerService，Installer
- `integrity/` -- AppIntegrityManagerService
- `rollback/` -- RollbackManagerService

#### 安全
- `biometrics/` -- BiometricService，FaceService，FingerprintService
- `locksettings/` -- LockSettingsService
- `permission/` -- AccessCheckingService，权限授予
- `security/` -- KeyChain，认证，高级保护
- `trust/` -- TrustManagerService
- `sensorprivacy/` -- SensorPrivacyService
- `selinux/` -- SELinux审计日志

#### 显示与图形
- `display/` -- DisplayManagerService，ColorDisplayService
- `graphics/` -- FontManagerService
- `dreams/` -- DreamManagerService

#### 输入与无障碍
- `input/` -- InputManagerService
- `inputmethod/` -- InputMethodManagerService
- `accessibility/` -- AccessibilityManagerService

#### 网络
- `connectivity/` -- PacProxyService，IpConnectivityMetrics
- `net/` -- NetworkManagementService，NetworkPolicyManagerService
- `vcn/` -- VcnManagementService

#### 电源与温控
- `power/` -- PowerManagerService，ShutdownThread，HintManagerService
- `powerstats/` -- PowerStatsService

#### 音频与媒体
- `audio/` -- AudioService
- `media/` -- MediaSessionService，MediaRouterService，MediaProjection
- `soundtrigger/` -- SoundTriggerService
- `soundtrigger_middleware/` -- SoundTriggerMiddlewareService
- `broadcastradio/` -- BroadcastRadioService
- `camera/` -- CameraServiceProxy

#### 通信
- `telecom/` -- TelecomLoaderService
- `companion/` -- CompanionDeviceManagerService

#### 存储
- `storage/` -- DeviceStorageMonitorService
- `blob/` -- BlobStoreManagerService
- `pdb/` -- PersistentDataBlockService

#### 时间与位置
- `timedetector/` -- TimeDetectorService，NetworkTimeUpdateService
- `timezonedetector/` -- TimeZoneDetectorService
- `timezone/` -- 时区数据管理
- `location/` -- LocationManagerService
- `twilight/` -- TwilightService

#### 内容
- `content/` -- ContentService
- `contentcapture/` -- ContentCaptureManagerService
- `search/` -- SearchManagerService
- `accounts/` -- AccountManagerService

#### 通知与状态栏
- `notification/` -- NotificationManagerService
- `statusbar/` -- StatusBarManagerService
- `slice/` -- SliceManagerService

#### 设备管理
- `devicepolicy/` -- DevicePolicyManagerService
- `devicestate/` -- DeviceStateManagerService

#### 系统服务
- `flags/` -- FeatureFlagsService
- `compat/` -- PlatformCompat
- `crashrecovery/` -- CrashRecoveryHelper（引擎现在位于 `packages/modules/CrashRecovery/` 模块中）
- `criticalevents/` -- CriticalEventLog
- `cpu/` -- CpuMonitorService
- `gpu/` -- GpuService
- `incident/` -- IncidentCompanionService
- `stats/` -- StatsCompanion
- `tracing/` -- TracingServiceProxy
- `logcat/` -- LogcatManagerService
- `os/` -- BugreportManagerService，SchedulingPolicyService
- `recoverysystem/` -- RecoverySystemService
- `resources/` -- ResourcesManagerService
- `uri/` -- UriGrantsManagerService
- `utils/` -- 实用类

#### 专用
- `tv/` -- TvInputManagerService，TvRemoteService
- `hdmi/` -- HdmiControlService
- `vibrator/` -- VibratorManagerService
- `lights/` -- LightsService
- `usb/` -- （模块级，不在核心中）
- `vr/` -- VR模式支持
- `om/` -- OverlayManagerService
- `wallpaper/` -- WallpaperManagerService
- `theming/` -- ThemeManagerService
- `webkit/` -- WebViewUpdateService
- `sensors/` -- SensorService
- `pinner/` -- PinnerService
- `clipboard/` -- ClipboardService
- `emergency/` -- EmergencyAffordanceService

#### 智能与机器学习
- `attention/` -- AttentionManagerService
- `ambientcontext/` -- AmbientContextManagerService
- `rotationresolver/` -- RotationResolverManagerService
- `speech/` -- SpeechRecognitionManagerService
- `textclassifier/` -- TextClassificationManagerService
- `textservices/` -- TextServicesManagerService

#### 杂项
- `infra/` -- 基础设施基类
- `feature/` -- Feature detection
- `firewall/` -- Intent防火墙
- `health/` -- Health HAL集成
- `locales/` -- LocaleManagerService
- `grammaticalinflection/` -- GrammaticalInflectionService
- `memory/` -- 内存管理
- `privatecompute/` -- 隐私计算服务
- `role/` -- 角色管理助手
- `signedconfig/` -- 签名配置
- `testharness/` -- 测试工具模式
- `updates/` -- 系统更新处理
- `wearable/` -- WearableSensingManagerService

---
## 20.4 服务启动顺序

### 20.4.1 startBootstrapServices()

引导阶段（`SystemServer.java` 第1192-1462行）启动构成关键依赖链的服务。由于存在相互依赖，确切的顺序至关重要：

```mermaid
graph TD
    subgraph "startBootstrapServices()"
        A1["ArtModuleServiceInitializer"] --> A2["Watchdog.start()"]
        A2 --> A3["ProtoLog init"]
        A3 --> A4["PlatformCompat"]
        A4 --> A5["FileIntegrityService"]
        A5 --> A6["Installer"]
        A6 --> A7["DeviceIdentifiersPolicyService"]
        A7 --> A8["FeatureFlagsService"]
        A8 --> A9["UriGrantsManagerService"]
        A9 --> A10["PowerStatsService"]
        A10 --> A11["IStatsService (native)"]
        A11 --> A12["MemtrackProxyService (native)"]
        A12 --> A13["AccessCheckingService"]
        A13 --> A14["ActivityTaskManagerService"]
        A14 --> A15["ActivityManagerService"]
        A15 --> A16["DataLoaderManagerService"]
        A16 --> A17["IncrementalService (native)"]
        A17 --> A18["PowerManagerService"]
        A18 --> A19["ThermalManagerService"]
        A19 --> A20["AMS.initPowerManagement()"]
        A20 --> A21["RecoverySystemService"]
        A21 --> A22["LightsService"]
        A22 --> A23["DisplayManagerService"]
        A23 --> A24["PHASE_WAIT_FOR_DEFAULT_DISPLAY (100)"]
        A24 --> A25["DomainVerificationService"]
        A25 --> A26["PackageManagerService"]
        A26 --> A27["UserManagerService"]
        A27 --> A28["AMS.setSystemProcess()"]
        A28 --> A29["Watchdog.init()"]
        A29 --> A30["OverlayManagerService"]
        A30 --> A31["ResourcesManagerService"]
        A31 --> A32["SensorPrivacyService"]
        A32 --> A33["SensorService"]
    end

    style A14 fill:#fdd,stroke:#333
    style A15 fill:#fdd,stroke:#333
    style A18 fill:#ffd,stroke:#333
    style A23 fill:#ffd,stroke:#333
    style A26 fill:#fdd,stroke:#333
    style A24 fill:#ddf,stroke:#333
```

引导阶段的关键依赖关系：

1. **Watchdog 最先启动**（第1208-1210行）：它必须在任何可能死锁的服务之前运行。
2. **Installer 先于 PackageManager**（第1244行）：`installd` 必须在 PMS 扫描软件包之前创建关键目录。
3. **AMS 和 ATMS 一起启动**（第1290-1303行）：这两者紧密耦合——ATMS 管理 Activity/任务，而 AMS 管理进程。
4. **PowerManager 尽早启动**（第1316行）：许多服务需要电源管理。
5. **DisplayManager 先于 PMS**（第1349行）：包管理器需要显示指标以进行基于密度的资源选择。
6. **PHASE_WAIT_FOR_DEFAULT_DISPLAY**（第1355行）：所有需要显示信息的服务都在此等待。
7. **PackageManager 暂停 Watchdog**（第1372-1374行）：PMS 的初始化非常慢，因此明确暂停了 Watchdog。

### 20.4.2 startCoreServices()

核心服务（第1467-1549行）更简单——没有循环依赖：

```
startCoreServices()
  +-- SystemConfigService
  +-- BatteryService
  +-- UsageStatsService
  +-- WebViewUpdateService (if FEATURE_WEBVIEW)
  +-- CachedDeviceStateService
  +-- BinderCallsStatsService
  +-- LooperStatsService
  +-- RollbackManagerService
  +-- NativeTombstoneManagerService
  +-- BugreportManagerService
  +-- GpuService
  +-- RemoteProvisioningService
  +-- CpuMonitorService (debug builds only)
```

### 20.4.3 startOtherServices()

`startOtherServices()` 方法（第1550-3677行）是目前最长的方法。它根据设备功能、外形规格（手机/手表/电视/汽车）和功能标志条件性地启动服务。大致流程：

```
startOtherServices()
  |
  +-- Pre-WMS services
  |     +-- KeyChainSystemService
  |     +-- BinaryTransparencyService
  |     +-- SchedulingPolicyService
  |     +-- TelecomLoaderService
  |     +-- TelephonyRegistry
  |     +-- AccountManagerService
  |     +-- ContentService
  |     +-- System providers installation
  |     +-- DropBoxManagerService
  |     +-- HintManagerService
  |     +-- RoleManagerService
  |     +-- VibratorManagerService
  |     +-- AlarmManagerService
  |     +-- InputManagerService
  |     +-- DeviceStateManagerService
  |     +-- CameraServiceProxy
  |
  +-- WindowManagerService startup
  |     +-- PHASE_WAIT_FOR_SENSOR_SERVICE (200)
  |     +-- WindowManagerService.main()
  |     +-- AMS.setWindowManager()
  |     +-- WMS.onInitReady()
  |     +-- BluetoothService
  |
  +-- Post-WMS services
  |     +-- InputMethodManagerService
  |     +-- AccessibilityManagerService
  |     +-- StorageManagerService
  |     +-- UiModeManagerService
  |     +-- LockSettingsService
  |     +-- DevicePolicyManagerService
  |     +-- StatusBarManagerService
  |     +-- NetworkManagementService
  |     +-- NetworkPolicyManagerService
  |     +-- WiFi services (from APEX)
  |     +-- ConnectivityService (from APEX)
  |     +-- NotificationManagerService
  |     +-- LocationManagerService
  |     +-- AudioService
  |     +-- JobSchedulerService
  |     +-- BackupManagerService
  |     +-- Biometric services
  |     +-- ShortcutService
  |     +-- LauncherAppsService
  |     +-- MediaProjectionManagerService
  |     +-- SliceManagerService
  |     +-- StatsCompanion (from APEX)
  |     +-- AutofillManagerService
  |     +-- ClipboardService
  |     +-- TracingServiceProxy
  |
  +-- Boot phase transitions
  |     +-- PHASE_LOCK_SETTINGS_READY (480)
  |     +-- PHASE_SYSTEM_SERVICES_READY (500)
  |     +-- Device-specific services
  |     +-- PHASE_DEVICE_SPECIFIC_SERVICES_READY (520)
  |     +-- SafetyCenterService
  |     +-- AppSearchModule
  |     +-- HealthConnectManagerService
  |
  +-- AMS.systemReady() callback
        +-- PHASE_ACTIVITY_MANAGER_READY (550)
        +-- CarServiceHelperService (automotive)
        +-- Networking systemReady calls
        +-- PHASE_THIRD_PARTY_APPS_CAN_START (600)
        +-- Start SystemUI
        +-- PHASE_BOOT_COMPLETED (1000)
```

### 20.4.4 上下文中的启动阶段序列

以下是启动阶段如何与服务启动交织的。每个垂直位置代表一个时间点：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant Services as All Services

    Note over SS: startBootstrapServices()
    SS->>SSM: Start Watchdog, AMS, PMS, etc.
    SSM->>Services: PHASE_WAIT_FOR_DEFAULT_DISPLAY (100)

    Note over SS: startCoreServices()
    SS->>SSM: Start Battery, Usage, WebView, etc.

    Note over SS: startOtherServices()
    SSM->>Services: PHASE_WAIT_FOR_SENSOR_SERVICE (200)
    SS->>SSM: Start WMS, Bluetooth, Audio, etc.
    SS->>SSM: LockSettings.systemReady()
    SSM->>Services: PHASE_LOCK_SETTINGS_READY (480)
    SSM->>Services: PHASE_SYSTEM_SERVICES_READY (500)
    SS->>SSM: Start device-specific services
    SSM->>Services: PHASE_DEVICE_SPECIFIC_SERVICES_READY (520)

    Note over SS: AMS.systemReady() callback
    SSM->>Services: PHASE_ACTIVITY_MANAGER_READY (550)
    SS->>SSM: Start network stack, tethering
    SSM->>Services: PHASE_THIRD_PARTY_APPS_CAN_START (600)
    SS->>SS: Start SystemUI
    SSM->>Services: PHASE_BOOT_COMPLETED (1000)

    Note over SS: Looper.loop() -- forever
```

### 20.4.5 有条件的服务启动

许多服务仅在特定硬件功能存在时才启动。`SystemServer` 在启动前检查 `PackageManager.hasSystemFeature()`：

| 功能标志 | 受控服务 |
|-------------|----------------|
| `FEATURE_BLUETOOTH` | BluetoothService |
| `FEATURE_WIFI` | WiFi*、WifiScanning |
| `FEATURE_WIFI_RTT` | WifiRttService |
| `FEATURE_WIFI_AWARE` | WifiAwareService |
| `FEATURE_WIFI_DIRECT` | WifiP2pService |
| `FEATURE_USB_HOST` 或 `FEATURE_USB_ACCESSORY` | UsbService |
| `FEATURE_FINGERPRINT` | FingerprintService |
| `FEATURE_FACE` | FaceService |
| `FEATURE_IRIS` | IrisService |
| `FEATURE_COMPANION_DEVICE_SETUP` | CompanionDeviceManagerService |
| `FEATURE_HDMI_CEC` | HdmiControlService |
| `FEATURE_LIVE_TV` | TvInputManagerService、TvInteractiveAppManagerService |
| `FEATURE_PRINTING` | PrintManagerService |
| `FEATURE_BACKUP` | BackupManagerService |
| `FEATURE_APP_WIDGETS` | AppWidgetService |
| `FEATURE_MIDI` | MidiService |
| `FEATURE_TELEPHONY` | TelecomLoaderService、MmsServiceBroker |
| `FEATURE_AUTOFILL` | AutofillManagerService |
| `FEATURE_CREDENTIALS` | CredentialManagerService |
| `FEATURE_CONTEXT_HUB` | ContextHubSystemService |
| `FEATURE_UWB` | UwbService |
| `FEATURE_CONSUMER_IR` | ConsumerIrService |
| `FEATURE_BROADCAST_RADIO` | BroadcastRadioService |
| `FEATURE_PICTURE_IN_PICTURE` | MediaResourceMonitorService |
| `FEATURE_TUNER` | TunerResourceManagerService |

外形规格检查也会控制服务：

| 外形规格 | 布尔变量 | 受影响的示例服务 |
|-------------|-----------------|--------------------------|
| Watch | `isWatch` | 跳过许多服务（Search、Twilight 等） |
| TV | `isTv` | 启用 TvRemoteService；跳过 VibratorManager |
| Automotive | `isAutomotive` | 启用 CarServiceHelperService |
| ARC (ChromeOS) | `isArc` | ArcSystemHealthService，特殊的 AudioService |

---
## 20.5 看门狗（Watchdog）

### 20.5.1 目的与架构

看门狗（定义于 `Watchdog.java`）是一项关键安全机制，用于检测 `system_server` 线程何时失去响应。若受监控线程在超时时间（默认：60 秒）内未能回应，看门狗会杀死 `system_server`，触发运行时重启。这比让设备一直处于无响应状态更可取。

类文档（第 84‐86 行）中写道：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 84
/**
 * This class calls its monitor every minute. Killing this process if they
 * don't return.
 **/
public class Watchdog implements Dumpable {
```

看门狗是一个单例（第 484‐490 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 484
public static Watchdog getInstance() {
    if (sWatchdog == null) {
        sWatchdog = new Watchdog();
    }
    return sWatchdog;
}
```

### 20.5.2 默认超时时间

正式构建中的默认超时为 60 秒，调试构建中为 10 秒（第 101 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 101
private static final long DEFAULT_TIMEOUT = DB ? 10 * 1000 : 60 * 1000;
```

预看门狗超时比例（pre‑watchdog timeout ratio）将完整超时划分为多个检查间隔（第 107 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 107
private static final int PRE_WATCHDOG_TIMEOUT_RATIO = 4;
```

这意味着在 60 秒超时的情况下，看门狗每 15 秒检查一次。在 15 秒标记处，系统进入 `WAITED_UNTIL_PRE_WATCHDOG` 状态并生成一次非致命线程转储。到 60 秒时，状态变为 `OVERDUE`，并杀死进程。

### 20.5.3 完成状态（Completion States）

看门狗定义了四种状态（第 114‐117 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 114
static final int COMPLETED = 0;
static final int WAITING = 1;
static final int WAITED_UNTIL_PRE_WATCHDOG = 2;
static final int OVERDUE = 3;
```

```mermaid
stateDiagram-v2
    [*] --> COMPLETED : Check posted
    COMPLETED --> WAITING : Thread busy
    WAITING --> WAITED_UNTIL_PRE_WATCHDOG : > timeout/4 elapsed
    WAITED_UNTIL_PRE_WATCHDOG --> OVERDUE : > timeout elapsed
    OVERDUE --> [*] : Kill system_server
    WAITING --> COMPLETED : Check completed
    WAITED_UNTIL_PRE_WATCHDOG --> COMPLETED : Check completed
```

### 20.5.4 HandlerChecker

核心监控机制是内部类 `HandlerChecker`（第 263‐436 行）。每个 `HandlerChecker` 关联到一个 Handler（也就是关联到特定线程的 Looper）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 263
public static class HandlerChecker implements Runnable {
    private final Handler mHandler;
    private final String mName;
    private final ArrayList<Monitor> mMonitors = new ArrayList<Monitor>();
    private long mWaitMaxMillis;
    private boolean mCompleted;
    private Monitor mCurrentMonitor;
    private long mStartTimeMillis;
    private int mPauseCount;
```

检查机制如下：

1. 看门狗线程调用 `scheduleCheckLocked()`，将 `HandlerChecker`（作为 `Runnable`）投递到被监控线程消息队列的前端。
2. 当被监控线程处理该消息时，`run()` 执行所有已注册的监控器（monitor），并将 `mCompleted` 设为 `true`。
3. 如果被监控线程处于阻塞状态（死锁，或正在处理非常慢的消息），该 `Runnable` 永远不会执行，`mCompleted` 保持为 `false`。

`run()` 方法（第 373‐390 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 373
@Override
public void run() {
    final int size = mMonitors.size();
    for (int i = 0 ; i < size ; i++) {
        synchronized (mLock) {
            mCurrentMonitor = mMonitors.get(i);
        }
        mCurrentMonitor.monitor();
    }

    synchronized (mLock) {
        mCompleted = true;
        mCurrentMonitor = null;
    }
}
```

有一个重要的优化（第 311‐321 行）：如果目标 Looper 当前正在轮询（空闲状态），`HandlerChecker` 会跳过投递。空闲的 Looper 意味着线程未被阻塞——无需浪费上下文切换时间。

### 20.5.5 受监控的线程

看门狗构造函数（第 492‐549 行）为所有关键的 `system_server` 线程注册检查器：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 492
private Watchdog() {
    mThread = new Thread(this::run, "watchdog");

    // Custom monitor checker thread
    ServiceThread t = new ServiceThread("watchdog.monitor",
            android.os.Process.THREAD_PRIORITY_DEFAULT, true);
    t.start();
    mMonitorChecker = new HandlerChecker(
            new Handler(t.getLooper()), "monitor thread", mLock);
    mHandlerCheckers.add(withDefaultTimeout(mMonitorChecker));

    // Foreground thread
    mHandlerCheckers.add(withDefaultTimeout(
        new HandlerChecker(FgThread.getHandler(),
                           "foreground thread", mLock)));
    // Main thread
    mHandlerCheckers.add(withDefaultTimeout(
        new HandlerChecker(new Handler(Looper.getMainLooper()),
                           "main thread", mLock)));
    // UI thread
    mHandlerCheckers.add(withDefaultTimeout(
        new HandlerChecker(UiThread.getHandler(),
                           "ui thread", mLock)));
    // I/O thread
    mHandlerCheckers.add(withDefaultTimeout(
        new HandlerChecker(IoThread.getHandler(),
                           "i/o thread", mLock)));
    // Display thread
    mHandlerCheckers.add(withDefaultTimeout(
        new HandlerChecker(DisplayThread.getHandler(),
                           "display thread", mLock)));
    // Animation thread
    mHandlerCheckers.add(withDefaultTimeout(
        new HandlerChecker(AnimationThread.getHandler(),
                           "animation thread", mLock)));
    // Surface animation thread
    mHandlerCheckers.add(withDefaultTimeout(
        new HandlerChecker(SurfaceAnimationThread.getHandler(),
                           "surface animation thread", mLock)));

    // Binder thread monitor
    addMonitor(new BinderThreadMonitor());
    mInterestingJavaPids.add(Process.myPid());
}
```

七个受监控的工作线程加上监控线程，一共八个检查器。

### 20.5.6 Monitor 接口

持有关键锁的服务应该实现 `Watchdog.Monitor`（第 460‐462 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 460
public interface Monitor {
    void monitor();
}
```

`monitor()` 方法应尝试获取服务的锁并立即返回。如果锁被死锁的线程持有，`monitor()` 将会阻塞，看门狗便会检测到死锁。

`BinderThreadMonitor`（第 453‐458 行）检查是否至少有一个 Binder 线程可用：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 453
private static final class BinderThreadMonitor implements Watchdog.Monitor {
    @Override
    public void monitor() {
        Binder.blockUntilThreadAvailable();
    }
}
```

如果所有 31 个 Binder 线程都被阻塞（例如处于死锁链中），该监控器将触发看门狗。

### 20.5.7 看门狗运行循环

主看门狗循环（第 858‐900+ 行）持续运行：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 858
private void run() {
    boolean preWatchdogTriggered = false;
    // ...
    while (true) {
        // ...
        final long watchdogTimeoutMillis = mWatchdogTimeoutMillis;
        final long checkIntervalMillis =
                watchdogTimeoutMillis / PRE_WATCHDOG_TIMEOUT_RATIO;

        synchronized (mLock) {
            // Schedule checks on all handler checkers
            for (int i=0; i<mHandlerCheckers.size(); i++) {
                HandlerCheckerAndTimeout hc = mHandlerCheckers.get(i);
                hc.checker().scheduleCheckLocked(
                    hc.customTimeoutMillis()
                        .orElse(watchdogTimeoutMillis
                                * Build.HW_TIMEOUT_MULTIPLIER));
            }

            // Wait for check interval
            long start = SystemClock.uptimeMillis();
            while (timeout > 0) {
                // ...
                mLock.wait(timeout);
                // ...
            }

            // Evaluate results
            final int waitState = evaluateCheckerCompletionLocked();
            if (waitState == COMPLETED) {
                // everything is fine
                continue;
            } else if (waitState == WAITING) {
                continue;
            } else if (waitState == WAITED_UNTIL_PRE_WATCHDOG) {
                // pre-watchdog: dump but don't kill
            }
        }
        // If OVERDUE: collect stacks and kill
    }
}
```

### 20.5.8 看门狗触发时会发生什么

当看门狗检测到 `OVERDUE` 状态时：

1. **堆栈轨迹收集**：转储以下进程的堆栈轨迹：
   - system_server（Java 线程）
   - “感兴趣”的 Java 进程（StorageManager、电话进程）
   - 感兴趣的 native 进程（surfaceflinger、audioserver、cameraserver、mediaserver 等）
   - 匹配 HIDL 和 AIDL 兴趣接口的 HAL 服务

2. **Dropbox 条目**：将收集到的数据写入 DropBoxManager。

3. **进程杀死**：调用 `Process.killProcess(Process.myPid())` 终止 system_server。

4. **运行时重启**：init 进程检测到 system_server 已死亡，并触发完整的运行时重启（所有 Java 进程被杀死，再从 Zygote 重生）。

感兴趣的 native 进程（第 126‐149 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 126
public static final String[] NATIVE_STACKS_OF_INTEREST = new String[] {
    "/system/bin/audioserver",
    "/system/bin/cameraserver",
    "/system/bin/drmserver",
    "/system/bin/keystore2",
    "/system/bin/mediaserver",
    "/system/bin/netd",
    "/system/bin/servicemanager",
    "/system/bin/surfaceflinger",
    "/system/bin/vold",
    "media.extractor",
    "media.metrics",
    "media.codec",
    "media.swcodec",
    "media.transcoding",
    "com.android.bluetooth",
    "/apex/com.android.art/bin/artd",
    "/apex/com.android.os.statsd/bin/statsd",
    "/apex/com.android.virt/bin/virtualizationservice",
    // ...
};
```

### 20.5.9 看门狗暂停机制

对于已知的长时间运行操作，看门狗提供暂停/恢复 API。例如，PackageManagerService 初始化（SystemServer.java 第 1364‐1370 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1364
try {
    Watchdog.getInstance().pauseWatchingCurrentThread("packagemanagermain");
    mPackageManagerService = PackageManagerService.main(
            mSystemContext, installer, domainVerificationService,
            mFactoryTestMode != FactoryTest.FACTORY_TEST_OFF);
} finally {
    Watchdog.getInstance().resumeWatchingCurrentThread("packagemanagermain");
}
```

类似地，DEX 优化也会暂停看门狗（第 1972‐1978 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1972
try {
    Watchdog.getInstance().pauseWatchingCurrentThread("dexopt");
    mPackageManagerService.updatePackagesIfNeeded();
} catch (Throwable e) {
    reportWtf("update packages", e);
} finally {
    Watchdog.getInstance().resumeWatchingCurrentThread("dexopt");
}
```

暂停机制支持嵌套——每次 `pauseLocked()` 调用会使计数器加一，每次 `resumeLocked()` 调用使其减一。只有当计数器归零时，监控才会恢复。

### 20.5.10 超时历史与循环打断

看门狗会跟踪超时历史，以检测崩溃循环（第 120‐123 行）：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 120
private static final String TIMEOUT_HISTORY_FILE =
        "/data/system/watchdog-timeout-history.txt";
private static final String PROP_FATAL_LOOP_COUNT =
        "framework_watchdog.fatal_count";
private static final String PROP_FATAL_LOOP_WINDOWS_SECS =
        "framework_watchdog.fatal_window.second";
```

如果 `system_server` 在配置的时间窗口内因看门狗超时反复崩溃，系统可以采取更激烈的恢复行动（例如进入恢复模式）。

---
## 20.6 线程模型

### 20.6.1 概述

`system_server` 进程采用精心设计的线程模型，为不同优先级级别共享单例线程。大多数服务并非各自创建自己的线程，而是共享少量几个熟知线程。这减少了上下文切换，简化了锁定顺序，并使系统更易于理解。

```mermaid
graph TB
    subgraph "system_server Threads"
        ML["Main Looper<br/>android.main<br/>PRIORITY_FOREGROUND"]
        DT["DisplayThread<br/>android.display<br/>PRIORITY_DISPLAY+1"]
        AT["AnimationThread<br/>android.anim<br/>PRIORITY_DISPLAY"]
        SAT["SurfaceAnimationThread<br/>android.anim.lf<br/>PRIORITY_DISPLAY"]
        UT["UiThread<br/>android.ui<br/>PRIORITY_FOREGROUND"]
        FT["FgThread<br/>android.fg<br/>PRIORITY_DEFAULT"]
        IT["IoThread<br/>android.io<br/>PRIORITY_DEFAULT"]
        BT["BackgroundThread<br/>android.bg<br/>PRIORITY_BACKGROUND"]
        PT["PermissionThread<br/>android.perm<br/>PRIORITY_DEFAULT"]
        BT2["Binder Threads<br/>Binder:PID_N<br/>(up to 31)"]
        WD["Watchdog Thread<br/>watchdog"]
    end

    ML -.->|"Lifecycle callbacks"| DT
    DT -.->|"Display updates"| AT
    AT -.->|"Animation"| SAT
    UT -.->|"System dialogs"| FT
    FT -.->|"Foreground ops"| IT
    IT -.->|"Disk/Network IO"| BT

    style ML fill:#f99,stroke:#333
    style DT fill:#f9f,stroke:#333
    style AT fill:#f9f,stroke:#333
    style BT fill:#9cf,stroke:#333
```

### 20.6.2 ServiceThread 基类

所有系统服务器线程均扩展 `ServiceThread`（定义于
`frameworks/base/core/java/com/android/server/ServiceThread.java`），
而该類本身扩展自 `HandlerThread`：

```java
// frameworks/base/core/java/com/android/server/ServiceThread.java, line 30
public class ServiceThread extends HandlerThread {
    private final boolean mAllowIo;

    public ServiceThread(String name, int priority, boolean allowIo) {
        super(name, priority);
        mAllowIo = allowIo;
    }

    @Override
    public void run() {
        if (!mAllowIo) {
            StrictMode.initThreadDefaults(null);
        }
        super.run();
    }

    protected static Handler makeSharedHandler(Looper looper) {
        return new Handler(looper, null, false, /* shared= */ true);
    }
}
```

`allowIo` 参数控制 StrictMode 的执行。不应执行磁盘或网络 I/O 的线程（如显示线程和动画线程）将其设为 `false`，若发生 I/O 将导致 StrictMode 违规。

`makeSharedHandler()` 工厂方法以 `shared=true` 创建处理器，允许多个组件安全地向同一处理器投递消息，而无需持有其内部锁。

### 20.6.3 线程目录

#### 主循环线程（Main Looper Thread）

- **名称**： `system_server` 的主线程
- **优先级**： `THREAD_PRIORITY_FOREGROUND` （-2）
- **用途**： 运行主消息循环；接收所有 `SystemService` 生命周期回调
- **初始化位置**： `SystemServer.run()` 第 937 行

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 937
Looper.prepareMainLooper();
```

主循环线程设置了较慢的 dispatch/delivery 阈值：

- 慢调度（Slow dispatch）：100ms
- 慢投递（Slow delivery）：200ms

#### DisplayThread

- **文件**： `frameworks/base/services/core/java/com/android/server/DisplayThread.java`
- **线程名**： `android.display`
- **优先级**： `THREAD_PRIORITY_DISPLAY + 1` （-3）
- **允许 I/O**： `false`
- **跟踪标签**： `TRACE_TAG_SYSTEM_SERVER`
- **用途**： 影响显示内容的操作。被 WindowManager、DisplayManager 和 InputManager 用于快速实时操作。

源码注释（第 26-29 行）：

> 系统的共享单例前台线程。此线程用于影响显示内容且需要最小延迟的操作。该线程几乎只应由 WindowManager、DisplayManager 和 InputManager 使用，以实时执行快速操作。

#### AnimationThread

- **文件**： `frameworks/base/services/core/java/com/android/server/AnimationThread.java`
- **线程名**： `android.anim`
- **优先级**： `THREAD_PRIORITY_DISPLAY` （-4）
- **允许 I/O**： `false`
- **跟踪标签**： `TRACE_TAG_WINDOW_MANAGER`
- **用途**： 所有传统窗口动画、启动窗口和遍历。优先级略高于 DisplayThread。

#### SurfaceAnimationThread

- **文件**： `frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimationThread.java`
- **线程名**： `android.anim.lf`
- **优先级**： `THREAD_PRIORITY_DISPLAY` （-4）
- **允许 I/O**： `false`
- **跟踪标签**： `TRACE_TAG_WINDOW_MANAGER`
- **用途**： 运行 `SurfaceAnimationRunner`，该运行器不持有窗口管理器锁。这种分离避免了在 WM 锁竞争时导致动画卡顿。

#### UiThread

- **文件**： `frameworks/base/services/core/java/com/android/server/UiThread.java`
- **线程名**： `android.ui`
- **优先级**： `THREAD_PRIORITY_FOREGROUND` （-2）
- **允许 I/O**： `false`
- **线程组**： `THREAD_GROUP_TOP_APP` （在 `run()` 中设置）
- **用途**： 系统 UI 操作。不得包含耗时超过几毫秒的操作，以避免 UI 卡顿。

特殊行为（第 42-46 行）：

```java
// frameworks/base/services/core/java/com/android/server/UiThread.java, line 42
@Override
public void run() {
    // Make sure UiThread is in the fg stune boost group
    Process.setThreadGroup(Process.myTid(), Process.THREAD_GROUP_TOP_APP);
    super.run();
}
```

UiThread 明确将自身置于 `THREAD_GROUP_TOP_APP` 调度组，以获得最高的 CPU 优先级。

#### FgThread（前台线程）

- **文件**： `frameworks/base/core/java/com/android/server/FgThread.java`
- **线程名**： `android.fg`
- **优先级**： `THREAD_PRIORITY_DEFAULT` （0）
- **允许 I/O**： `true`
- **用途**： 不应被后台工作阻塞的前台服务操作。许多服务将其主要工作调度到此线程。

源码注释（第 27-35 行）：

> 系统的共享单例前台线程。用于常规前台服务操作，这些操作不应被任何后台运行的任务阻塞。特别是，共享后台线程可能执行相当长时间的操作，如将状态保存到磁盘（除了本身就处于后台优先级外），这可能导致调度在其上的操作被延迟到用户可察觉的程度。

#### IoThread

- **文件**： `frameworks/base/services/core/java/com/android/server/IoThread.java`
- **线程名**： `android.io`
- **优先级**： `THREAD_PRIORITY_DEFAULT` （0）
- **允许 I/O**： `true`
- **用途**： 可能短暂阻塞于网络 I/O 的非后台操作（非等待数据，而是与网络守护进程通信）。

#### BackgroundThread

- **文件**： `frameworks/base/core/java/com/android/internal/os/BackgroundThread.java`
- **线程名**： `android.bg`
- **优先级**： `THREAD_PRIORITY_BACKGROUND` （10）
- **用途**： 全系统的后台操作。在整个进程中共享单例。具有非常宽松的慢阈值：
  - 慢调度：10,000ms（10 秒！）
  - 慢投递：30,000ms（30 秒！）

宽松的阈值反映了后台操作预期较慢，且不在用户体验的关键路径上。

#### PermissionThread

- **文件**： `frameworks/base/services/core/java/com/android/server/PermissionThread.java`
- **线程名**： `android.perm`
- **优先级**： `THREAD_PRIORITY_DEFAULT` （0）
- **允许 I/O**： `true`
- **用途**： 处理与 PermissionController 之间的调用，以及权限与应用操作状态之间的同步。

### 20.6.4 线程优先级汇总

| 线程 | 名称 | 优先级 | 数值 | 允许 I/O | StrictMode |
|------|------|--------|------|----------|------------|
| AnimationThread | `android.anim` | DISPLAY | -4 | 否 | 已执行 |
| SurfaceAnimationThread | `android.anim.lf` | DISPLAY | -4 | 否 | 已执行 |
| DisplayThread | `android.display` | DISPLAY+1 | -3 | 否 | 已执行 |
| UiThread | `android.ui` | FOREGROUND | -2 | 否 | 已执行 |
| 主循环 | `main` | FOREGROUND | -2 | N/A | N/A |
| FgThread | `android.fg` | DEFAULT | 0 | 是 | 未执行 |
| IoThread | `android.io` | DEFAULT | 0 | 是 | 未执行 |
| PermissionThread | `android.perm` | DEFAULT | 0 | 是 | 未执行 |
| BackgroundThread | `android.bg` | BACKGROUND | 10 | 是 | 未执行 |

### 20.6.5 Handler、Looper 与 MessageQueue

每个共享线程都有一个运行着 `MessageQueue` 的 `Looper`。服务通过 `Handler` 实例投递 `Message` 对象或 `Runnable` 回调来与线程交互：

```mermaid
graph LR
    subgraph "Thread Architecture"
        direction TB
        S1["Service A"] -->|"handler.post()"| H["Handler"]
        S2["Service B"] -->|"handler.sendMessage()"| H
        H --> MQ["MessageQueue"]
        MQ --> L["Looper.loop()"]
        L -->|"dispatch"| Target["Handler.handleMessage()"]
    end
```

system_server 中使用的关键模式：

1. **共享处理器（Shared handlers）**： 以 `shared=true` 创建，允许从任意线程投递消息，无需外部同步。
2. **Handler 执行器（Handler executors）**： `HandlerExecutor` 将 Handler 包装为 Java `Executor`，可与现代异步 API 一起使用。
3. **消息优先级**： `Message.setAsynchronous(true)` 绕过同步屏障，用于时间敏感的操作。

`android.os.MessageQueue` 是各处使用的核心操作系统原语，并非 system_server 特有，因此其完整论述属于核心线程层。此处相关的部分是：Android 17 添加了一种无锁重新实现，在构建时由 `release_package_messagequeue_implementation` Soong 配置来选择。默认的 `CombinedMessageQueue` 变体在运行时选取实现，回退到受 `synchronized` 保护的遗留队列，并对符合条件的进程切换到并发的“DeliQueue”（基于 Treiber 栈和每个 looper 的最小堆，使用 `VarHandle` CAS 协调，而非监视器锁）。资格由兼容性变更 `USE_NEW_MESSAGEQUEUE`（`@EnabledAfter(targetSdkVersion = BAKLAVA)`，即目标 SDK 37+ 的应用）和 `use_concurrent_message_queue_in_apps` aconfig 标志控制，而并发路径允许用于系统（core-UID）进程，如 system_server。源码位于
`frameworks/base/core/java/android/os/CombinedDeliMessageQueue/MessageQueue.java`
和 `frameworks/base/core/java/android/os/MessageStack.java`，遗留变体位于 `frameworks/base/core/java/android/os/LegacyMessageQueue/`。

### 20.6.6 Binder 线程

除了上述命名线程外，`system_server` 还维护一个最多 31 个 Binder 线程的线程池（SystemServer.java 第 493 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 493
private static final int sMaxBinderThreads = 31;
```

Binder 线程的名称为 `Binder:PID_N`，其中 PID 是进程 ID，N 是线程号。这些线程处理所有来自应用进程的传入 IPC。当 31 个线程全部繁忙时，新的传入 Binder 调用将排队，若拥塞持续，看门狗（Watchdog）的 `BinderThreadMonitor` 最终会触发。

### 20.6.7 线程选择指南

实现系统服务时，选择正确的线程至关重要：

| 场景 | 推荐线程 | 理由 |
|------|----------|------|
| 显示合成、窗口布局 | DisplayThread | 显示需要最小延迟 |
| 窗口动画 | AnimationThread | 最高优先级以确保动画流畅 |
| 表面动画（无锁） | SurfaceAnimationThread | 避免 WM 锁竞争 |
| 系统对话框、叠加层 | UiThread | 前台优先级，TOP_APP 组 |
| 服务业务逻辑 | FgThread | 默认优先级，不被后台阻塞 |
| 磁盘 I/O、数据库写入 | IoThread | 允许 I/O，默认优先级 |
| 非紧急后台工作 | BackgroundThread | 低优先级，宽松的超时 |
| 权限检查 | PermissionThread | 专用线程，避免阻塞其他线程 |

### 20.6.8 SystemServerInitThreadPool

在启动期间，`system_server` 使用一个临时线程池进行并行初始化（第 944 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 944
SystemServerInitThreadPool.start();
```

该线程池允许多个独立的初始化任务并发运行，降低启动时间。示例包括：

- `SystemConfig.getInstance()` （第 1156 行）
- 辅助 Zygote 预加载 （第 1581 行）
- 传感器管理服务启动 （第 1743 行）
- HIDL 服务启动 （第 1750 行）
- WebView 准备 （第 3363 行）

初始化完成后线程池关闭，在正常操作中不再使用。

---
## 20.7 深入探索：关键服务内部机制

### 20.7.1 ActivityManagerService 与 ActivityTaskManagerService

活动管理器服务（ActivityManagerService，AMS）和活动任务管理器服务（ActivityTaskManagerService，ATMS）是 `system_server` 中最重要的服务。它们最初是一个单一的整体服务，后来被拆分开来，以便将进程管理（由 AMS 负责）与 Activity /任务管理（由 ATMS 负责）分离。

**源文件：**

- `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`
- `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java`

在 `startBootstrapServices()` 中的启动序列（第 1274–1283 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1274
t.traceBegin("StartActivityManager");
ActivityTaskManagerService atm = mSystemServiceManager.startService(
        ActivityTaskManagerService.Lifecycle.class).getService();
mActivityManagerService = ActivityManagerService.Lifecycle.startService(
        mSystemServiceManager, atm);
mActivityManagerService.setSystemServiceManager(mSystemServiceManager);
mActivityManagerService.setInstaller(installer);
mWindowManagerGlobalLock = atm.getGlobalLock();
```

关键观察点：

1. ATMS 先启动并返回其服务引用。
2. AMS 后启动，并接收 ATMS 的引用。
3. AMS 获取对 SystemServiceManager 和 Installer 的引用。
4. 从 ATMS 获取 WindowManagerGlobalLock。

**AMS 职责：**

- 进程生命周期管理（启动、停止、终止）
- OOM 调整值计算
- 广播派发
- 内容提供者管理
- 崩溃与 ANR 处理
- 运行时的应用权限强制执行

**ATMS 职责：**

- Activity 栈与任务管理
- Activity 生命周期（创建、恢复、暂停、停止、销毁）
- 最近任务
- 多窗口管理
- Activity 转场动画

稍后在 `startBootstrapServices()` 中，建立了关键的交叉引用（第 1406–1418 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1406
t.traceBegin("SetSystemProcess");
mActivityManagerService.setSystemProcess();
t.traceEnd();

// ...

t.traceBegin("InitWatchdog");
watchdog.init(mSystemContext, mActivityManagerService);
t.traceEnd();
```

`AMS.setSystemProcess()` 将 Activity 服务注册为 Binder 服务并设置系统进程的 ApplicationInfo。Watchdog 的初始化需要 AMS，用于注册重启广播接收器。

### 20.7.2 WindowManagerService

窗口管理器服务（WindowManagerService，WMS）管理设备上的所有窗口——应用窗口、状态栏、导航栏、对话框、Toast 等。它是 Android 中最复杂的服务之一。

**源文件：** `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`

WMS 在 `startOtherServices()` 中启动（第 1722–1730 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1722
t.traceBegin("StartWindowManagerService");
mSystemServiceManager.startBootPhase(t,
        SystemService.PHASE_WAIT_FOR_SENSOR_SERVICE);
wm = WindowManagerService.main(context, inputManager, !mFirstBoot,
        new PhoneWindowManager(), mActivityManagerService.mActivityTaskManager);
ServiceManager.addService(Context.WINDOW_SERVICE, wm, false,
        DUMP_FLAG_PRIORITY_CRITICAL | DUMP_FLAG_PRIORITY_HIGH
                | DUMP_FLAG_PROTO);
```

WMS 依赖以下组件：

- InputManagerService（用于输入事件分发）
- PhoneWindowManager（用于按键处理等策略决策）
- ActivityTaskManagerService（用于 Activity 窗口管理）
- SensorService（必须等待 `PHASE_WAIT_FOR_SENSOR_SERVICE` 阶段）

WMS 注册时使用了 `DUMP_FLAG_PRIORITY_CRITICAL | DUMP_FLAG_PRIORITY_HIGH`，因为其转储输出对于调试显示问题至关重要。

WMS 启动后，会触发若干关键回调：

```java
// line 1733
mActivityManagerService.setWindowManager(wm);

// line 1737
wm.onInitReady();

// line 1758
inputManager.setWindowManagerCallbacks(wm.getInputManagerCallback());
inputManager.start();

// line 1763
mDisplayManagerService.windowManagerAndInputReady();
```

这种交叉引用的交互过程正是 WMS、AMS、InputManager 和 DisplayManager 都被安排在 bootstrap/early-other 阶段启动的原因——它们无法独立运行。

### 20.7.3 PackageManagerService

包管理器服务（PackageManagerService，PMS）管理所有已安装的包（APK）、它们的权限、组件和元数据。该服务体量庞大且复杂，其初始化是启动过程中耗时最长的操作之一。

**源文件：** `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java`

PMS 在 `startBootstrapServices()` 中启动（第 1362–1374 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1362
t.traceBegin("StartPackageManagerService");
try {
    Watchdog.getInstance().pauseWatchingCurrentThread("packagemanagermain");
    mPackageManagerService = PackageManagerService.main(
            mSystemContext, installer, domainVerificationService,
            mFactoryTestMode != FactoryTest.FACTORY_TEST_OFF);
} finally {
    Watchdog.getInstance().resumeWatchingCurrentThread("packagemanagermain");
}
mFirstBoot = mPackageManagerService.isFirstBoot();
mPackageManager = mSystemContext.getPackageManager();
```

PMS 依赖以下组件：

- Installer（`installd` 守护进程接口）
- DomainVerificationService（应用链接验证）
- DisplayManager（必须拥有显示指标才能进行资源选择）

在 PMS 初始化期间会显式暂停 Watchdog，因为包扫描可能需要数秒甚至数分钟（首次启动且有大量预装应用时）。如果不暂停，Watchdog 会在一个耗时的合法操作过程中将 `system_server` 杀死。

### 20.7.4 PowerManagerService

电源管理器服务（PowerManagerService）管理设备的电源状态——唤醒锁、屏幕电源、Doze 模式、省电模式和关机。

**源文件：** `frameworks/base/services/core/java/com/android/server/power/PowerManagerService.java`

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1300
t.traceBegin("StartPowerManager");
mPowerManagerService = mSystemServiceManager.startService(
        PowerManagerService.class);
t.traceEnd();
```

PowerManagerService 很早就启动，因为许多其他服务在初始化期间需要获取唤醒锁。在 AMS 启动后，电源管理会被完全初始化：

```java
// line 1310
t.traceBegin("InitPowerManagement");
mActivityManagerService.initPowerManagement();
t.traceEnd();
```

### 20.7.5 NotificationManagerService

通知管理器服务（NotificationManagerService，NMS）管理所有通知、通知渠道、通知策略以及与状态栏的交互。

**源文件：** `frameworks/base/services/core/java/com/android/server/notification/NotificationManagerService.java`

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 2341
t.traceBegin("StartNotificationManager");
mSystemServiceManager.startService(NotificationManagerService.class);
SystemNotificationChannels.removeDeprecated(context);
SystemNotificationChannels.createAll(context);
notification = INotificationManager.Stub.asInterface(
        ServiceManager.getService(Context.NOTIFICATION_SERVICE));
```

NMS 依赖 StorageManagerService（用于处理媒体/USB 通知），这就是为什么当文件系统可用时 StorageManagerService 会先启动。

### 20.7.6 DisplayManagerService

显示管理器服务（DisplayManagerService）管理物理和虚拟显示器、显示器电源状态以及显示适配器。

**源文件：** `frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java`

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1339
t.traceBegin("StartDisplayManager");
mDisplayManagerService = mSystemServiceManager.startService(
        DisplayManagerService.class);
```

紧接着会进入关键的 `PHASE_WAIT_FOR_DEFAULT_DISPLAY`（100）启动阶段：

```java
// line 1344
t.traceBegin("WaitForDisplay");
mSystemServiceManager.startBootPhase(t,
        SystemService.PHASE_WAIT_FOR_DEFAULT_DISPLAY);
```

在默认显示器可用之前，无法开始任何包扫描，因为 PackageManagerService 需要显示指标来为设备密度选择正确的资源。
## 20.8 服务通信模式

### 20.8.1 Binder 服务与本地服务

`system_server` 中的服务通过两种不同的模式进行通信：

**Binder 服务（Binder services）** 注册到 `ServiceManager`，可供设备上的任何进程访问。它们提供了应用使用的公共 API 界面：

```mermaid
graph LR
    subgraph "App Process"
        A["Activity"] -->|"getSystemService()"| SM["ServiceManager<br/>Proxy"]
    end
    subgraph "system_server"
        SM -->|"Binder IPC"| SVC["SystemService<br/>Binder Stub"]
    end
```

**本地服务（Local services）** 注册到 `LocalServices`，仅供 `system_server` 进程内部访问。它们提供了其他系统服务使用的特权内部 API：

```mermaid
graph LR
    subgraph "system_server"
        SVC1["Service A"] -->|"LocalServices.getService()"| SVC2["Service B<br/>Internal API"]
    end
```

双接口模式极为常见。例如，PowerManager：

- **Binder**: `IPowerManager` —— 供应用获取唤醒锁
- **本地**: `PowerManagerInternal` —— 供系统服务强制开关屏幕、覆盖唤醒锁行为等

### 20.8.2 生命周期内部类模式

许多服务使用一个继承自 `SystemService` 的内部 `Lifecycle` 类：

```java
public class ExampleManagerService extends IExampleManager.Stub {

    public static final class Lifecycle extends SystemService {
        private ExampleManagerService mService;

        public Lifecycle(Context context) {
            super(context);
        }

        @Override
        public void onStart() {
            mService = new ExampleManagerService(getContext());
            publishBinderService(Context.EXAMPLE_SERVICE, mService);
            publishLocalService(ExampleManagerInternal.class,
                    mService.new LocalService());
        }

        @Override
        public void onBootPhase(int phase) {
            mService.onBootPhase(phase);
        }
    }
}
```

这种模式将 Binder 存根实现（外部类）与生命周期管理（内部类）分离开来。`Lifecycle` 类正是由 `SystemServiceManager` 实例化并管理的。

### 20.8.3 服务依赖

`system_server` 中的服务依赖并没有正式声明（与依赖注入框架不同），而是隐含在启动顺序中。需要使用 `PowerManager` 的服务只需在 `PowerManagerService` 之后启动即可。这是因为 `SystemServer.java` 显式地控制着顺序。

曾经有过多次尝试，希望将依赖正式化：

- `SystemServer.java`（第 1762 行）中出现了 `TODO: Use service dependencies instead` 注释
- `SystemService` 构造函数中添加了 `dependencies` 参数，供 Ravenwood 测试环境使用
- 启动阶段（Boot phases）提供了粗粒度的同步

然而，在大多数情况下，`SystemServer.java` 中的启动顺序仍然是主要的依赖机制。

### 20.8.4 通过 Handler 进行跨服务通信

当一个服务需要异步通知另一个服务时，它会向目标服务的 Handler 发送消息。例如，当 `DisplayManagerService` 检测到显示变化时，它可能通过向 `DisplayThread` Handler 发送消息来通知 `WindowManagerService`。

常见模式：

1. **直接 Handler 投递**：`displayThread.getHandler().post(callback)`
2. **Message 对象**：`handler.obtainMessage(MSG_TYPE).sendToTarget()`
3. **本地服务回调**：通过 `LocalServices.getService()` 注册一个监听接口并直接调用它

### 20.8.5 SystemServer 转储器

SystemServer 注册了一个特殊的 `system_server_dumper` Binder 服务（第 974 行），该服务充当集中转储协调器：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 974
ServiceManager.addService("system_server_dumper", mDumper);
mDumper.addDumpable(this);
```

`SystemServerDumper`（第 759–834 行）接受可转储对象（Dumpable），并提供一个统一的接口来转储其状态：

```bash
# List all dumpables
adb shell dumpsys system_server_dumper --list

# Dump a specific dumpable
adb shell dumpsys system_server_dumper --name SystemServiceManager
```

这与按服务的 `dumpsys` 机制不同，因为它转储的是不与任何特定 Binder 服务关联的 `system_server` 内部状态。
## 20.9 错误处理与恢复

### 20.9.1 reportWtf 模式

在 `SystemServer.java` 中，服务启动失败时会被统一的模式捕获（第 1095-1098 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1095
private void reportWtf(String msg, Throwable e) {
    Slog.w(TAG, "***********************************************");
    Slog.wtf(TAG, "BOOT FAILURE " + msg, e);
}
```

`Slog.wtf()`（What a Terrible Failure，意为“糟糕透顶的失败”）会记录错误，并且在 userdebug 构建下可触发额外的诊断操作。大多数服务启动失败通过 `reportWtf()` 捕获并上报，而不会令 `system_server` 崩溃，因为部分可用的系统总比完全没有系统要好。

### 20.9.2 早期的 WTF 处理

在 AMS（ActivityManagerService）完全初始化之前，WTF 无法立即得到处理（此时尚无可用的 dropbox）。`SystemServer` 会将其暂存起来（第 1015-1016 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1016
RuntimeInit.setDefaultApplicationWtfHandler(SystemServer::handleEarlySystemWtf);
```

稍后，待 AMS 准备就绪，挂起的 WTF 会被刷新处理（第 3174-3179 行）：

```java
// line 3174
synchronized (SystemService.class) {
    if (sPendingWtfs != null) {
        mActivityManagerService.schedulePendingSystemServerWtfs(sPendingWtfs);
        sPendingWtfs = null;
    }
}
```

### 20.9.3 挂起关机检查

在启动服务之前，`SystemServer` 会检查上一次会话是否遗留了挂起的关机请求（第 1100-1150 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1100
private void performPendingShutdown() {
    final String shutdownAction = SystemProperties.get(
            ShutdownThread.SHUTDOWN_ACTION_PROPERTY, "");
    if (shutdownAction != null && shutdownAction.length() > 0) {
        boolean reboot = (shutdownAction.charAt(0) == '1');
        // ...
        ShutdownThread.rebootOrShutdown(null, reboot, reason);
    }
}
```

这用于处理设备在崩溃时正处于重启过程（例如为了 OTA 更新）中的情况。挂起的重启任务会在正常启动流程继续之前完成。

### 20.9.4 安全模式（Safe Mode）

安全模式在 WindowManagerService 启动后被检测（第 1851 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1851
final boolean safeMode = wm.detectSafeMode();
if (safeMode) {
    Settings.Global.putInt(context.getContentResolver(),
            Settings.Global.AIRPLANE_MODE_ON, 1);
}
```

在安全模式下：

- 飞行模式会被立即开启
- AMS 进入安全模式（`mActivityManagerService.enterSafeMode()`）
- 第三方服务可能被限制
- 系统会显示安全模式的叠加层

### 20.9.5 文件描述符（FD）泄漏检测

在调试（debug）构建版本上，`SystemServer` 会启动一个线程来监控文件描述符的使用情况（第 642-695 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 642
private static void spawnFdLeakCheckThread() {
    final int enableThreshold = SystemProperties.getInt(
            SYSPROP_FDTRACK_ENABLE_THRESHOLD, 1600);
    final int abortThreshold = SystemProperties.getInt(
            SYSPROP_FDTRACK_ABORT_THRESHOLD, 3000);
```

该线程会周期性检查当前进程的最大文件描述符编号：

- 超过 1600：启用 `libfdtrack` 进行详细追踪
- 超过 3000：导出 hprof 堆转储并中止进程

这可以防止缓慢的 FD 泄漏在进程耗尽文件描述符时最终引发难以定位的故障。

### 20.9.6 关键事件日志（CriticalEventLog）

当所有服务启动完毕后，会记录一条关键事件（第 1038 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1038
CriticalEventLog.getInstance().logSystemServerStarted();
```

`CriticalEventLog` 维护着关键系统事件（启动、崩溃、Watchdog 杀死）的持久记录，这些记录可以在重启后保留。这些数据被抢救机制（rescue party）逻辑用于检测崩溃循环并采取纠正措施（例如进入恢复模式或停用问题应用）。

---
## 20.10 性能考量

### 20.10.1 启动时间优化

`SystemServer` 采用多种策略来缩短启动时间：

**1. 并行初始化**：`SystemServerInitThreadPool` 并发运行独立的初始化任务：

```java
// line 944
SystemServerInitThreadPool.start();

// line 1156 - SystemConfig loading
SystemServerInitThreadPool.submit(SystemConfig::getInstance, ...);

// line 1581 - Secondary Zygote preload
mZygotePreload = SystemServerInitThreadPool.submit(() -> { ... });

// line 1743 - Sensor manager
SystemServerInitThreadPool.submit(() -> {
    startISensorManagerService();
});

// line 1750 - HIDL services
SystemServerInitThreadPool.submit(() -> {
    startHidlServices();
});
```

**2. 延迟初始化**：许多服务在 `onStart()` 中只做最少的工作，并将繁重的初始化推迟到后续的启动阶段。

**3. 懒加载**：像 `FgThread`、`IoThread` 和 `BackgroundThread` 等服务使用持有者模式或 `NoPreloadHolder` 模式进行懒加载。

**4. 启动时间追踪**：追踪并报告时间信息：

```java
// line 1049
if (!mRuntimeRestart && !isFirstBootOrUpgrade()) {
    final long uptimeMillis = SystemClock.elapsedRealtime();
    // ...
    final long maxUptimeMillis = 60 * 1000;
    if (uptimeMillis > maxUptimeMillis) {
        Slog.wtf(SYSTEM_SERVER_TIMING_TAG,
                "SystemServer init took too long. uptimeMillis=" + uptimeMillis);
    }
}
```

如果启动时间超过 60 秒，则会记录一个 WTF（What a Terrible Failure）。

### 20.10.2 内存优化

在 `run()` 早期，`system_server` 清除其增长限制（第 911 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 911
VMRuntime.getRuntime().clearGrowthLimit();
```

普通应用有一个堆增长限制（通常为 256MB 或 512MB），但 `system_server` 移除了此限制，因为它需要管理整个系统的状态，这可能需要大量内存。

### 20.10.3 Binder 性能

多项优化确保 Binder IPC 性能：

**禁用后台调度：**

```java
// line 929
BinderInternal.disableBackgroundScheduling(true);
```

这确保所有传入 `system_server` 的 Binder 调用以前台优先级运行，防止饥饿。

**阻塞调用警告：**

```java
// line 880
Binder.setWarnOnBlocking(true);
```

在 `system_server` 内部，不鼓励向其他进程发起阻塞（同步） Binder 调用，因为这可能导致死锁。此设置会在发生此类调用时记录警告。

**事务回调：**

```java
// line 1062
Binder.setTransactionCallback(new IBinderCallback() {
    @Override
    public void onTransactionError(int pid, int code, int flags, int err) {
        mActivityManagerService.frozenBinderTransactionDetected(
                pid, code, flags, err);
    }
});
```

这用于检测冻结（缓存）的进程在收到 Binder 事务并失败的情况，这对于管理进程生命周期很重要。

### 20.10.4 慢日志阈值

每个线程都有可配置的慢派发和交付阈值：

| 线程 | 派发阈值 | 交付阈值 |
|--------|-------------------|-------------------|
| Main Looper | 100ms | 200ms |
| UiThread | 100ms | 200ms |
| FgThread | 100ms | 200ms |
| PermissionThread | 100ms | 200ms |
| BackgroundThread | 10,000ms | 30,000ms |
| DisplayThread | 默认 | 默认 |
| AnimationThread | 默认 | 默认 |
| IoThread | 默认 | 默认 |

当消息超过这些阈值时，会记录一条警告，包含消息详情和时间信息。这对于识别导致卡顿的操作非常宝贵。

定义：

- **派发阈值**：消息出队后开始处理所需的时间
- **交付阈值**：从消息被投递到开始处理之间的时间（包括在队列中等待的时间）

---
## 20.11 从 APEX 模块加载服务（APEX Module Service Loading）

### 20.11.1 模块化带来的挑战（The Modularization Challenge）

随着 Android 通过 Project Mainline 推进模块化，原先编译到 `services.jar` 中的服务需要改为从由模块分发的 APEX 包中加载。这带来了一个难题：如何从一个不在默认类路径（classpath）中的 JAR 文件加载 `SystemService` 的子类。

### 20.11.2 SystemServerClassLoaderFactory

`SystemServiceManager.startServiceFromJar()` 方法会为每个独立的 JAR 创建一个 `PathClassLoader`：

```java
// frameworks/base/services/core/java/com/android/server/SystemServiceManager.java, line 167
public SystemService startServiceFromJar(String className, String path) {
    PathClassLoader pathClassLoader =
            SystemServerClassLoaderFactory.getOrCreateClassLoader(
                    path, this.getClass().getClassLoader(),
                    isJarInTestApex(path));
    final Class<SystemService> serviceClass =
            loadClassFromLoader(className, pathClassLoader);
    return startService(serviceClass);
}
```

类加载器的层次结构如下：

1. APEX JAR 的 `PathClassLoader` 以系统服务（system server）的默认类加载器作为父加载器。
2. 这使得 APEX 服务可以访问所有框架类，同时又能从 APEX JAR 中加载自身的类。
3. `SystemServerClassLoaderFactory` 会对类加载器进行缓存，避免多次加载同一个 APEX JAR。

### 20.11.3 模块化服务的生命周期（Service Lifecycle with Modules）

由 APEX 分发的服务参与的生命周期与内置服务完全相同。它们会收到启动阶段回调、用户生命周期事件，并受到 Watchdog 的监控。唯一的区别在于加载机制。

以 WiFi 服务为例：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 2205
t.traceBegin("StartWifi");
mSystemServiceManager.startServiceFromJar(
        WIFI_SERVICE_CLASS, WIFI_APEX_SERVICE_JAR_PATH);
```

其中：
```java
// line 434
private static final String WIFI_APEX_SERVICE_JAR_PATH =
        "/apex/com.android.wifi/javalib/service-wifi.jar";
private static final String WIFI_SERVICE_CLASS =
        "com.android.server.wifi.WifiService";
```

### 20.11.4 完整的 APEX JAR 路径

以下是 `SystemServer.java` 中使用的 APEX 路径的完整映射：

| 常量（Constant） | 路径（Path） |
|----------|------|
| `WIFI_APEX_SERVICE_JAR_PATH` | `/apex/com.android.wifi/javalib/service-wifi.jar` |
| `BLUETOOTH_APEX_SERVICE_JAR_PATH` | `/apex/com.android.bt/javalib/service-bluetooth.jar` |
| `CONNECTIVITY_SERVICE_APEX_PATH` | `/apex/com.android.tethering/javalib/service-connectivity.jar` |
| `UWB_APEX_SERVICE_JAR_PATH` | `/apex/com.android.uwb/javalib/service-uwb.jar` |
| `RANGING_APEX_SERVICE_JAR_PATH` | `/apex/com.android.uwb/javalib/service-ranging.jar` |
| `STATS_COMPANION_APEX_PATH` | `/apex/com.android.os.statsd/javalib/service-statsd.jar` |
| `SCHEDULING_APEX_PATH` | `/apex/com.android.scheduling/javalib/service-scheduling.jar` |
| `DEVICE_LOCK_APEX_PATH` | `/apex/com.android.devicelock/javalib/service-devicelock.jar` |
| `PROFILING_SERVICE_JAR_PATH` | `/apex/com.android.profiling/javalib/service-profiling.jar` |
| `UPROBESTATS_BRIDGE_SERVICE_JAR_PATH` | `/apex/com.android.uprobestats/javalib/service-uprobestats-bridge.jar` |

---
## 20.12 设备特定及形态因子服务

### 20.12.1 设备特定服务

标准服务启动后，`SystemServer` 会从一个资源数组中加载 OEM 特定服务（第3232-3244行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 3232
t.traceBegin("StartDeviceSpecificServices");
final String[] classes = mSystemContext.getResources().getStringArray(
        R.array.config_deviceSpecificSystemServices);
for (final String className : classes) {
    t.traceBegin("StartDeviceSpecificServices " + className);
    try {
        mSystemServiceManager.startService(className);
    } catch (Throwable e) {
        reportWtf("starting " + className, e);
    }
    t.traceEnd();
}
```

OEM 厂商在其设备叠加包（device overlay）中填充 `config_deviceSpecificSystemServices`，从而无需修改 `SystemServer.java` 即可添加自定义系统服务。

### 20.12.2 手表特定服务

Wear OS 设备会启动若干额外的服务：

| 服务 | 类引用 |
|---------|----------------|
| WearPowerService | `WEAR_POWER_SERVICE_CLASS` |
| HealthService | `HEALTH_SERVICE_CLASS` |
| SystemStateDisplayService | `SYSTEM_STATE_DISPLAY_SERVICE_CLASS` |
| WearConnectivityService | `WEAR_CONNECTIVITY_SERVICE_CLASS` |
| WearDisplayService | `WEAR_DISPLAY_SERVICE_CLASS` |
| WearDebugService | `WEAR_DEBUG_SERVICE_CLASS`（调试构建） |
| WearTimeService | `WEAR_TIME_SERVICE_CLASS` |
| WearSettingsService | `WEAR_SETTINGS_SERVICE_CLASS` |
| WearModeService | `WEAR_MODE_SERVICE_CLASS` |
| WristOrientationService | `WRIST_ORIENTATION_SERVICE_CLASS`（条件启动） |
| WearGestureService | `WEAR_GESTURE_SERVICE_CLASS`（条件启动） |
| WearInputService | `WEAR_INPUT_SERVICE_CLASS`（条件启动） |
| DisplayOffloadService | `WEAR_DISPLAYOFFLOAD_SERVICE_CLASS` |

这些服务定义在 `com.android.clockwork` 包中，并从 `PRODUCT_SYSTEM_SERVER_JARS` 类路径加载。

### 20.12.3 汽车特定服务

汽车（Android Automotive OS）设备会启动：

```java
// line 3374
t.traceBegin("StartCarServiceHelperService");
final SystemService cshs = mSystemServiceManager
        .startService(CAR_SERVICE_HELPER_SERVICE_CLASS);
```

`CarServiceHelperService` 将系统服务器（system server）桥接到汽车服务（Car Service），后者运行在一个独立进程中，负责管理车辆 HAL、座舱控制和驾驶安全等汽车特有功能。

### 20.12.4 电视特定服务

电视设备会获得额外的媒体服务：

| 特性检查 | 服务 |
|--------------|---------|
| `FEATURE_LIVE_TV` 或 `isTv` | TvInteractiveAppManagerService |
| `FEATURE_LIVE_TV` 或 `isTv` | TvInputManagerService |
| `FEATURE_TUNER` | TunerResourceManagerService |
| `isTv` | TvRemoteService |
| `isTv` 且 `mediaQualityFw()` | MediaQualityService |

### 20.12.5 IoT 服务

运行 Android Things 的嵌入式/IoT 设备：

```java
// line 2941
if (RoSystemFeatures.hasFeatureEmbedded(context)) {
    t.traceBegin("StartIoTSystemService");
    mSystemServiceManager.startService(IOT_SERVICE_CLASS);
    t.traceEnd();
}
```

---
## 20.13 SystemUI 启动

### 20.13.1 最终步骤

所有服务运行且所有启动阶段完成后，进入主循环前的最后一步是启动 SystemUI（第 3594-3599 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 3594
t.traceBegin("StartSystemUI");
try {
    startSystemUi(context, windowManagerF);
} catch (Throwable e) {
    reportWtf("starting System UI", e);
}
```

SystemUI 是一个独立的应用程序进程（而非 `system_server` 内的服务），但它由 `system_server` 启动，因为它提供状态栏、导航栏、通知栏、快速设置和其他关键 UI 元素。

### 20.13.2 启动完成阶段

SystemUI 启动后，最终启动阶段被分发：

```java
mSystemServiceManager.startBootPhase(t, SystemService.PHASE_BOOT_COMPLETED);
```

这向所有服务发出启动完成信号。服务现在可以：

- 允许完整的用户交互
- 开始后台维护任务
- 开始收集统计数据
- 启用依赖完整系统的功能

### 20.13.3 无限循环

最后，主线程进入事件循环（第 1081 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1081
Looper.loop();
throw new RuntimeException("Main thread loop unexpectedly exited");
```

第 1082 行的 `RuntimeException` 是一个安全网——`Looper.loop()` 绝不应该返回。如果它返回了，说明出现了灾难性的错误。

从此刻起，`system_server` 中的所有工作都通过以下方式发生：

1. 主循环器（Looper）和共享线程上的 Handler 消息
2. 来自应用进程的 Binder 线程回调
3. 来自 HAL 服务的原生回调
4. 定时器和闹钟回调

```mermaid
graph TB
    subgraph "system_server steady state"
        ML["Main Looper<br/>Lifecycle callbacks<br/>Handler messages"]
        BT["Binder Threads (x31)<br/>App IPC requests"]
        ST["Shared Threads<br/>Display, Anim, UI, Fg, Io, Bg"]
        WD["Watchdog<br/>Health monitoring"]
        NC["Native Callbacks<br/>HAL, Sensor, Input"]

        ML --> |"dispatch to"| ST
        BT --> |"enqueue to"| ML
        BT --> |"enqueue to"| ST
        NC --> |"notify"| ST
        WD --> |"monitor all"| ML
        WD --> |"monitor all"| ST
        WD --> |"monitor"| BT
    end
```

---
## 20.14 调试系统服务进程（system_server）

### 20.14.1 常见故障模式

| 症状 | 可能原因 | 诊断方法 |
|------|----------|----------|
| 设备卡在启动动画 | 服务初始化死锁或崩溃循环 | 检查 logcat 中的 BOOT FAILURE、看门狗（Watchdog）日志 |
| 运行时重启循环 | 持续的看门狗超时 | 检查 `/data/system/watchdog-timeout-history.txt` |
| 服务无响应（类似 ANR） | 锁竞争或线程阻塞 | 使用 `kill -3` 获取线程转储 |
| Binder 事务失败 | 线程池耗尽 | 检查 `dumpsys binder_calls_stats` |
| 内存压力 | 堆过大或泄漏 | 检查 `dumpsys meminfo system_server` |
| 系统界面崩溃 | SystemUI 进程终止 | 检查 logcat 中的 SystemUI 崩溃信息 |

### 20.14.2 获取线程转储

Java 线程转储是诊断 system_server 问题最有用的工具：

```bash
# Method 1: SIGQUIT (generates ANR trace)
adb shell kill -3 $(adb shell pidof system_server)
sleep 2
adb pull /data/anr/traces.txt

# Method 2: debuggerd (native + Java stacks)
adb shell debuggerd $(adb shell pidof system_server)
```

该跟踪文件包含：

- 每个 Java 线程的堆栈跟踪
- 锁持有信息
- 线程状态（RUNNABLE、BLOCKED、WAITING 等）
- 监视器信息（哪个线程持有哪个锁）

### 20.14.3 识别死锁

典型的 system_server 死锁涉及两个服务持有锁并相互等待。线程转储将显示：

```
"android.display" prio=5 tid=12 BLOCKED
  - waiting to lock <0x12345678> (a WindowManagerGlobalLock)
    held by thread 15
  at WindowManagerService.doSomething()

"Binder:1234_5" prio=5 tid=15 BLOCKED
  - waiting to lock <0x87654321> (a ActivityManagerService)
    held by thread 12
  at ActivityManagerService.doSomethingElse()
```

这显示线程 12 正在等待线程 15 持有的锁，而线程 15 正在等待线程 12 持有的锁——典型的死锁。

### 20.14.4 分析启动时序

要确定哪个服务拖慢了启动速度：

```bash
# Get timing for each service start
adb logcat -s SystemServerTiming | sort -t= -k2 -n -r | head -20
```

### 20.14.5 阅读看门狗转储

当看门狗触发时，它会将详细信息写入 logcat 和 DropBox：

```bash
# Check DropBox for Watchdog entries
adb shell dumpsys dropbox --print | grep -A 100 "SYSTEM_SERVER_WATCHDOG"

# Check kernel log for the kill
adb shell dmesg | grep system_server
```

看门狗转储包含：

- 哪些检查器被阻塞
- 是在处理程序中阻塞还是在特定监视器中阻塞
- 所有相关进程的堆栈跟踪
- 原生进程的内核堆栈跟踪

### 20.14.6 性能分析 system_server

用于性能分析：

```bash
# CPU profiling with simpleperf
adb shell simpleperf record -p $(adb shell pidof system_server) \
    --duration 10 -o /data/local/tmp/perf.data
adb pull /data/local/tmp/perf.data
simpleperf report -i perf.data

# Java method tracing (debug builds)
adb shell am profile start system $(adb shell pidof system_server) \
    /data/local/tmp/system_server.trace
sleep 5
adb shell am profile stop system
adb pull /data/local/tmp/system_server.trace
```

### 20.14.7 有用的系统属性

| 属性 | 用途 | 默认值 |
|------|------|--------|
| `sys.system_server.start_count` | 自启动以来 system_server 的启动次数 | 1 |
| `sys.system_server.start_elapsed` | 启动时间（已用实时毫秒） | 视情况而定 |
| `sys.system_server.start_uptime` | 启动时间（正常运行时间毫秒） | 视情况而定 |
| `persist.sys.debug.fdtrack_enable_threshold` | 启用文件描述符跟踪（fdtrack）的 FD 数量阈值 | 1600 |
| `persist.sys.debug.fdtrack_abort_threshold` | 触发中止的 FD 数量阈值 | 3000 |
| `persist.sys.debug.fdtrack_interval` | FD 检查间隔（秒） | 120 |
| `framework_watchdog.fatal_count` | 用于循环检测的看门狗崩溃计数 | 视情况而定 |
| `framework_watchdog.fatal_window.second` | 崩溃循环检测的时间窗口（秒） | 视情况而定 |

---
## 20.15 编写自定义系统服务（System Service）

### 20.15.1 服务结构模板

一个结构良好的系统服务（System Service）遵循以下模式：

```java
// IMyService.aidl -- define the Binder interface

// MyManagerService.java
package com.android.server.myservice;

public class MyManagerService extends IMyService.Stub {

    // Internal interface for other system services
    final class LocalService extends MyManagerInternal {
        // Privileged operations
    }

    // Lifecycle class for SystemServiceManager
    public static final class Lifecycle extends SystemService {
        private MyManagerService mService;

        public Lifecycle(Context context) {
            super(context);
        }

        @Override
        public void onStart() {
            mService = new MyManagerService(getContext());
            publishBinderService(Context.MY_SERVICE, mService);
            publishLocalService(MyManagerInternal.class,
                    mService.new LocalService());
        }

        @Override
        public void onBootPhase(int phase) {
            if (phase == PHASE_SYSTEM_SERVICES_READY) {
                mService.systemReady();
            }
        }

        @Override
        public void onUserStarting(@NonNull TargetUser user) {
            mService.onUserStarting(user.getUserIdentifier());
        }
    }
}
```

### 20.15.2 在 SystemServer 中注册

将服务启动添加到 `SystemServer.java` 的相应方法中：

```java
// In startOtherServices() or startCoreServices()
t.traceBegin("StartMyService");
mSystemServiceManager.startService(MyManagerService.Lifecycle.class);
t.traceEnd();
```

### 20.15.3 线程安全注意事项

编写系统服务时，线程安全至关重要：

1. **Binder 调用来自 Binder 线程** — Binder 存根中的任何公共方法都可能被多个线程并发调用。
2. **生命周期回调来自主线程** — 但其他调用可能同时在不同 Binder 线程上到达。
3. **使用适当的共享线程** — 不要为每个操作都创建新线程。
4. **如果你持有可能与其他系统服务发生死锁（Deadlock）的锁，请实现 Watchdog.Monitor** — 这样做有助于检测死锁。
5. **避免在向其他服务发起 Binder 调用期间持有锁** — 这是导致死锁的主要原因。

### 20.15.4 使用 Ravenwood 进行测试

Ravenwood 框架（无设备测试框架）支持对系统服务进行无设备测试。`SystemService` 构造函数中的 `dependencies`（依赖项）参数可帮助 Ravenwood 了解需要提供哪些其他服务：

```java
public MyManagerService(Context context) {
    super(context, List.of(PowerManager.class, PackageManager.class));
}
```

这告诉 Ravenwood，`MyManagerService` 需要 `PowerManager` 和 `PackageManager` 才能正常运行，因此它们必须在测试环境中被预先设置好。
## 20.16 startApexServices() 阶段

### 20.16.1 APEX 服务发现

在 `startOtherServices()` 完成后，`SystemServer` 进入第四个也是最后一个启动方法：`startApexServices()`。此阶段处理定义在 APEX 模块中并通过 `SystemServiceRegistry` 注册的服务，而不是硬编码在 `SystemServer.java` 中。

与 `startOtherServices()` 中的 `startServiceFromJar()` 调用相比，关键区别在于这里发现的 APEX 服务由 APEX 清单声明并动态注册。这使得 APEX 模块可以在完全不修改 `SystemServer.java` 的情况下添加系统服务。

### 20.16.2 更新 Watchdog 超时

在所有服务启动后，Watchdog 超时将从系统设置中更新（第 1053 行）：

```
```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1053
updateWatchdogTimeout(t);
```
```

此调用注册了一个 `SettingsObserver`，用于监测 `Settings.Global.WATCHDOG_TIMEOUT_MILLIS` 的变化，从而允许由服务器端配置系统动态调整超时值：

```
```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java, line 615
void updateWatchdogTimeout(long timeoutMillis) {
    if (!DB && !Build.IS_USERDEBUG
            && timeoutMillis
                <= ZygoteConnectionConstants.WRAPPED_PID_TIMEOUT_MILLIS) {
        timeoutMillis =
                ZygoteConnectionConstants.WRAPPED_PID_TIMEOUT_MILLIS + 1;
    }
    mWatchdogTimeoutMillis = timeoutMillis;
    Slog.i(TAG, "Watchdog timeout updated to "
            + mWatchdogTimeoutMillis + " millis");
}
```
```

在非调试版本中，超时值不能设置为低于 Zygote 包装的 PID 超时，以防止在调试包装应用时出现误报。
## 20.17 锁排序与死锁预防

### 20.17.1 锁层级

在 `system_server` 内部，多个服务持有多个锁。为防止死锁，框架采用了一套非正式的锁排序约定：

1. **WindowManagerGlobalLock** —— WMS 与 ATMS 之间共享的“大锁”。这是系统中争用最激烈的锁。
2. **ActivityManagerService 锁** —— 保护 AMS 内部状态。
3. **PowerManagerService.mLock** —— 保护电源状态。
4. **各个服务的锁** —— 每个服务自身的内部状态。

总体规则：始终按照一致的顺序获取锁。在调用另一个可能尝试获取更高级别锁的服务时，绝不持有服务特定的锁。

### 20.17.2 LockGuard（锁守卫）

`LockGuard` 类（位于 `frameworks/base/services/core/java/com/android/server/LockGuard.java`）提供了运行时的锁顺序验证：

```java
public class LockGuard {
    public static final int INDEX_WINDOW_MANAGER = 0;
    public static final int INDEX_ACTIVITY_MANAGER = 1;
    public static final int INDEX_POWER_MANAGER = 2;
    // ... 更多索引

    private static final ThreadLocal<int[]> sLockOrder = ...;

    public static void guard(int lockIndex) {
        int[] heldLocks = sLockOrder.get();
        int maxHeld = 0;
        for (int held : heldLocks) {
            if (held > maxHeld) maxHeld = held;
        }
        if (lockIndex < maxHeld) {
            // 警告：检测到锁顺序违规（out-of-order locking）
            Log.w(TAG, "Lock ordering violation detected...");
        }
        heldLocks[lockIndex]++;
    }
}
```

当某个线程未按顺序获取锁时，LockGuard 会记录一条警告，帮助开发者在实际生产环境中出现死锁之前识别出潜在的死锁场景。

### 20.17.3 ThreadPriorityBooster（线程优先级提升器）

`ThreadPriorityBooster` 类（位于 `frameworks/base/services/core/java/com/android/server/ThreadPriorityBooster.java`）会在持有关键锁期间临时提升线程优先级。这样可以防止优先级反转（priority inversion），即低优先级线程持有了高优先级线程所需的锁。

使用模式：

```java
void criticalSection() {
    ThreadPriorityBooster booster = new ThreadPriorityBooster();
    synchronized (mLock) {
        booster.boost();  // 临时提升优先级
        // ... 关键操作，持有锁
    } // 自动还原优先级
}
```

### 20.17.4 常见死锁模式

`system_server` 中最常见的死锁模式：

**模式1：持有锁时服务A调用服务B**

```java
// 服务A
synchronized (mLockA) {
    mData = computeData();
    mServiceB.callMethod(mData);  // 问题：ServiceB 可能需要 mLockB
}
```

预防：绝不在持有自身锁的情况下调用其他服务。相反，应在持锁时复制所需数据，释放锁，然后进行外部调用。

**模式2：持有锁时进行 Binder 调用**

```java
synchronized (mLock) {
    mBinderProxy.doTransaction();  // 可能阻塞，等待其他进程
}
```

预防：这就是 `system_server` 中设置 `Binder.setWarnOnBlocking(true)` 的原因。避免在持有锁时进行外向的 Binder 调用。

**模式3：锁与 Handler（处理器）**

```java
synchronized (mLock) {
    mHandler.post(() -> {
        synchronized (mLock) {  // 等待同一个锁
            ...
        }
    });
}
```

预防：避免使用 `runWithScissors()`（投递并等待）模式。改用异步消息传递。
## 20.18 内存架构

### 20.18.1 堆配置

与常规应用相比，`system_server` 拥有特殊的堆配置：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 911
VMRuntime.getRuntime().clearGrowthLimit();
```

常规应用通常具有：

- 默认堆大小：256MB（因设备而异）
- 增长限制（growth limit）：与默认值相同（强制实施）

`system_server` 则不同：

- 增长限制：已移除（无限制增长）
- 实际使用量：通常为 200-500MB，具体取决于已安装应用的数量及设备配置

### 20.18.2 共享内存优化

在 `run()` 早期，`system_server` 会初始化一块共享内存区域（第 1021-1022 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1021
ApplicationSharedMemory instance = ApplicationSharedMemory.create();
ApplicationSharedMemory.setInstance(instance);
```

该共享内存区域允许在 `system_server` 与应用进程之间高效共享数据，而无需 Binder IPC 开销。它用于高频、小数据量的通信路径。

### 20.18.3 Zygote 内存继承

由于 `system_server` 是从 Zygote 进程 fork 出来的，它会继承：

- 所有预加载的框架类（已存在于类表中）
- 通用资源和资产
- ICU 和时区数据
- OpenGL/Vulkan 驱动状态

通过 Linux 的写时复制（copy-on-write）页面实现的共享内存，意味着 `system_server` 实际的私有内存占用要比其虚拟内存大小所暗示的小得多。

### 20.18.4 垃圾回收（GC）考量

`system_server` 的垃圾回收行为具有特殊影响：

1. **大堆**：需要扫描的对象更多，GC 暂停时间更长
2. **并发 GC**：ART 运行时采用并发 GC 以最小化暂停时间，但 `system_server` 在启动期间分配非常迅速
3. **PMS 初始化期间的 GC**：PackageManagerService 在扫描包时会大量分配内存。ArtModuleServiceInitializer 被提前加载（在 PMS 之前），正是为了避免类链接器与 GC 竞争（如第 1182-1186 行代码注释所述）：

```java
// line 1180
// This needs to happen before DexUseManagerLocal init. We do it
// here to avoid colliding with a GC. ArtModuleServiceInitializer
// is a class from a separate dex file "service-art.jar", so
// referencing it involves the class linker. The class linker and
// the GC are mutually exclusive (b/263486535).
```

---
## 20.19 SystemServerInitThreadPool（系统服务初始化线程池）

### 20.19.1 用途

`SystemServerInitThreadPool` 提供一个临时线程池，专门用于在启动过程中并行化初始化工作。它会在早期（第 944 行）启动，并在初始化完成后关闭。

**源文件：** `frameworks/base/services/core/java/com/android/server/SystemServerInitThreadPool.java`

### 20.19.2 使用模式

任务以带描述性名称的 lambda 表达式形式提交：

```java
// SystemConfig loading - line 1156
SystemServerInitThreadPool.submit(
        SystemConfig::getInstance, "ReadingSystemConfig");

// Secondary Zygote preload - line 1581
mZygotePreload = SystemServerInitThreadPool.submit(() -> {
    String[] abis32 = Build.SUPPORTED_32_BIT_ABIS;
    if (abis32.length > 0
            && !Process.ZYGOTE_PROCESS.preloadDefault(abis32[0])) {
        Slog.e(TAG, "Unable to preload default resources");
    }
}, "SecondaryZygotePreload");

// Native sensor manager - line 1743
SystemServerInitThreadPool.submit(() -> {
    startISensorManagerService();
}, "StartISensorManagerService");

// HIDL services - line 1750
SystemServerInitThreadPool.submit(() -> {
    startHidlServices();
}, "StartHidlServices");

// WebView preparation - line 3363
webviewPrep = SystemServerInitThreadPool.submit(() -> {
    ConcurrentUtils.waitForFutureNoInterrupt(
            mZygotePreload, "Zygote preload");
    mZygotePreload = null;
    mWebViewUpdateService.prepareWebViewInSystemServer();
}, "WebViewFactoryPreparation");
```

### 20.19.3 同步机制

某些任务依赖于之前已完成的任务。`submit()` 返回的 `Future<?>` 允许后续代码等待其完成：

```java
// Wait for Zygote preload before WebView prep
ConcurrentUtils.waitForFutureNoInterrupt(mZygotePreload, "Zygote preload");

// Wait for WebView prep before starting third-party apps
if (webviewPrep != null) {
    ConcurrentUtils.waitForFutureNoInterrupt(
            webviewPrep, WEBVIEW_PREPARATION);
}
```

### 20.19.4 转储状态

该线程池被注册为可转储对象（第 945 行）：

```java
mDumper.addDumpable(SystemServerInitThreadPool.getInstance());
```

这使得在启动过程中可以监控哪些初始化任务仍在等待或已经完成。
## 20.20 Binder 事务监控

### 20.20.1 事务回调

所有服务启动后，`system_server` 会安装一个 Binder 事务回调（第 1062-1067 行）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 1062
Binder.setTransactionCallback(new IBinderCallback() {
    @Override
    public void onTransactionError(int pid, int code, int flags, int err) {
        mActivityManagerService.frozenBinderTransactionDetected(
                pid, code, flags, err);
    }
});
```

该回调用于检测发往冻结（缓存）进程的 Binder 事务失败。当进程被冻结（移入 cgroup 冻结器）后，向它发起的 Binder 事务会立即失败。此回调会通知 AMS，AMS 随后可以处理该情况（例如，终止冻结的进程或重新排队事务）。

### 20.20.2 GC 后的内存指标

`system_server` 还会注册一个用于内存监控的「垃圾回收（GC）后」回调（第 1071-1078 行）：

```java
// line 1071
if (android.app.Flags.reportPostgcMemoryMetrics()
        && com.android.libcore.readonly.Flags.postCleanupApis()) {
    VMRuntime.addPostCleanupCallback(new Runnable() {
        @Override public void run() {
            MetricsLoggerWrapper.logPostGcMemorySnapshot();
        }
    });
}
```

该回调会在每次 GC 周期后收集内存指标，从而提供对 `system_server` 长期内存行为的洞察。

---
## 20.21 system_server 中的特性标志（Feature Flags）

### 20.21.1 由特性标志控制的服务启动

在现代 AOSP 中，许多服务的启动都受特性标志（Feature Flags）控制。这使得无需更改代码即可开关服务：

```java
// Example: IntrusionDetectionService (line 1842)
if (!isWatch && !isTv && !isAutomotive
        && android.security.Flags.aflApi()) {
    t.traceBegin("StartIntrusionDetectionService");
    mSystemServiceManager.startService(IntrusionDetectionService.class);
    t.traceEnd();
}

// Example: TradeInModeService (line 1873)
if (!isWatch && !isTv && !isAutomotive && enableTradeInMode()) {
    t.traceBegin("StartTradeInModeService");
    mSystemServiceManager.startService(TradeInModeService.class);
    t.traceEnd();
}

// Example: the Android 17 wired Serial API (line 2551), gated by
// the android.hardware.serial.flags.enable_wired_serial_api flag
if (android.hardware.serial.flags.Flags.enableWiredSerialApi()) {
    t.traceBegin("StartSerialManagerService");
    mSystemServiceManager.startService(SerialManagerService.Lifecycle.class);
    t.traceEnd();
}

// Example: ContentRestrictionService (line 3142)
if (android.app.contentrestriction.flags.Flags.contentRestrictionApi()) {
    t.traceBegin("StartContentRestrictionService");
    mSystemServiceManager.startService(ContentRestrictionService.Lifecycle.class);
    t.traceEnd();
}
```

早期版本中某些受标志控制的服务现已完成过渡：在 Android 17 中，`AdvancedProtectionService`（第 1867 行）仅由外形规格（`!isWatch && !isTv && !isAutomotive`）控制，而不再需要其在 API 稳定化过程中曾携带的 `android.security.Flags.aapmApi()` 检查。

### 20.21.2 FeatureFlagsService

`FeatureFlagsService` 在引导阶段（bootstrap phase）启动（第 1256 行）：

```java
// line 1256
t.traceBegin("StartFeatureFlagsService");
mSystemServiceManager.startService(FeatureFlagsService.class);
t.traceEnd();
```

该服务启动较早，因为其他服务在初始化过程中需要读取标志值。它提供了运行时标志覆写（runtime flag overrides）的分发机制，并负责保持各进程与最新标志值同步。

### 20.21.3 作为模块的崩溃恢复

在早期版本中，崩溃恢复逻辑受 `refactorCrashrecovery()` 标志控制，当标志关闭时，通过 `CrashRecoveryAdaptor` 适配层访问平台内的 `RescueParty` 和 `PackageWatchdog`。该迁移现已完成：在 Android 17 中，崩溃恢复无条件地以模块形式运行。`SystemServer` 仅通过一个字符串类名引用该实现，因此代码可以驻留在主线式模块（mainline-style module）中，而非平台 JAR 内：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 406
private static final String CRASHRECOVERY_MODULE_LIFECYCLE_CLASS =
        "com.android.server.crashrecovery.CrashRecoveryModule$Lifecycle";
```

在 `PackageManagerService.systemReady()` 之后，模块按名称启动——这里既没有标志检查，也没有回退到旧适配层的 `else` 分支：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 3259
t.traceBegin("StartCrashRecoveryModule");
mSystemServiceManager.startService(CRASHRECOVERY_MODULE_LIFECYCLE_CLASS);
t.traceEnd();
```

第 20.26 节将介绍 `CrashRecoveryModule`、`PackageWatchdog` 和 `RescueParty` 的内部机制，它们都由这一行启动代码引入。
## 20.22 架构图

### 20.22.1 完整的 system_server 架构

```mermaid
graph TB
    ZYG["Zygote"] -->|"fork()"| MT
    APPS["App Processes"] -->|"Binder IPC"| BTP

    subgraph SS["system_server process"]
        MT["Main Thread"] --> SSM
        BTP["Binder Thread Pool"] --> SSM
        WDT["Watchdog Thread"] -->|"monitors"| MT
        SSM["SystemServiceManager (orchestrator)"] --> BS
        SSM --> CS

        subgraph BS["Bootstrap Services"]
            AMS["ActivityManagerService"]
            PMS["PackageManagerService"]
        end

        subgraph CS["Core + Other Services"]
            WMS["WindowManagerService"]
            NMS["NotificationManagerService"]
            MORE["+ 100 more..."]
        end
    end

    style SSM fill:#ffd,stroke:#333
    style WDT fill:#f99,stroke:#333
    style AMS fill:#9df,stroke:#333
    style WMS fill:#9df,stroke:#333
    style PMS fill:#9df,stroke:#333
```

### 20.22.2 服务注册流程

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant SVC as MyService.Lifecycle
    participant SM as ServiceManager
    participant LS as LocalServices

    SS->>SSM: startService(MyService.Lifecycle.class)
    SSM->>SVC: new Lifecycle(context)
    SSM->>SVC: onStart()
    SVC->>SM: publishBinderService("my_service", binderStub)
    SVC->>LS: publishLocalService(MyInternal.class, localImpl)
    SSM->>SSM: mServices.add(lifecycle)

    Note over SSM: Later, during boot phase...
    SSM->>SVC: onBootPhase(500)

    Note over SSM: Later, when user starts...
    SSM->>SVC: onUserStarting(user)
```

---
## 20.23 历史背景

### 20.23.1 system_server 的演进

系统服务进程（`system_server`）的架构经历了显著演变：

**早期 Android（1.x‑2.x）**：

- 单体 `SystemServer.java`，采用内联的服务构建方式
- 没有 `SystemService` 基类
- 没有启动阶段的概念
- 线程模型十分有限

**Android 4.x‑5.x**：

- 引入 `SystemService` 基类
- 增加启动阶段以实现有序初始化
- `SystemServiceManager` 负责生命周期管理
- 引入共享线程（Display、Animation、UI、Fg、Io、Bg）

**Android 8.x‑9.x（Project Treble）**：

- HAL 接口迁移到 HIDL
- 框架代码与厂商代码实现更强分离
- 增加 Watchdog AIDL 接口监控

**Android 10+（Project Mainline）**：

- 服务迁移到 APEX 模块中
- 新增 `startServiceFromJar()` 机制
- `SystemServerClassLoaderFactory` 用于 APEX 类加载
- 连接性、Wi‑Fi、蓝牙服务实现模块化

**Android 12+**：

- `ActivityTaskManagerService` 从 `ActivityManagerService` 中拆分
- 新增 PermissionThread
- 增强的 Watchdog 加入预看门狗超时（pre‑watchdog timeout）
- 使用特性开关控制服务启动

**Android 14+**：

- 集成 Ravenwood 测试框架
- 为测试提供服务依赖
- 增强崩溃恢复模块
- 将 CrashRecovery 重构为独立模块

### 20.23.2 单体模式

`system_server` 遵循“单体进程、模块化服务”的模式。所有服务都运行在同一个进程内，主要出于以下几个原因：

1. **性能**：通过 `LocalServices` 进行的进程内调用避免了 Binder IPC 的开销。考虑到服务之间每秒调用成千上万次，这一点意义重大。
2. **原子性**：所有服务处于同一进程意味着，任一服务崩溃都会导致全部重启，从而保持一致性。
3. **锁共享**：关键锁（如 `WindowManagerGlobalLock`）可以在服务之间共享，无需通过 IPC。
4. **内存效率**：共享的堆内存降低了整体内存用量。

弊端则是：一个实现欠妥的服务可能拖垮整个系统，这正是 Watchdog 如此重要的原因。

### 20.23.3 为什么不采用微服务？

Android 曾考虑将系统服务拆分到多个独立进程中（类微服务架构），但最终否决了该方案，原因在于：

1. **IPC 成本**：每次跨服务调用都需要 Binder IPC（最低约 10 微秒），这对于 AMS、WMS 与 InputManager 之间紧密的交互模式而言是不可接受的。
2. **一致性**：局部故障需要复杂的恢复逻辑。而单体进程采用“全有或全无”的方式。
3. **内存开销**：每个进程都有自己独立的堆、类加载和虚拟机开销。数百个小进程占用的总内存将远大于一个大进程。

APEX 模块方式是一种折中：代码是模块化且可更新的，但仍然全部运行在同一进程中。
## 20.24 快速参考（Quick Reference）

### 20.24.1 源文件索引（Source File Index）

| 文件路径 | 行数 | 用途 |
|-----------|-------|---------|
| `frameworks/base/services/java/com/android/server/SystemServer.java` | ~3860 | 入口点，启动编排 |
| `frameworks/base/services/core/java/com/android/server/SystemService.java` | ~700 | 服务基类，启动阶段常量 |
| `frameworks/base/services/core/java/com/android/server/SystemServiceManager.java` | ~500 | 服务生命周期管理 |
| `frameworks/base/services/core/java/com/android/server/Watchdog.java` | ~1100 | 死锁检测，线程监控 |
| `frameworks/base/core/java/com/android/server/ServiceThread.java` | 52 | Handler 线程基类 |
| `frameworks/base/services/core/java/com/android/server/DisplayThread.java` | 79 | 显示操作线程 |
| `frameworks/base/services/core/java/com/android/server/AnimationThread.java` | 76 | 窗口动画线程 |
| `frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimationThread.java` | 76 | 无锁 surface 动画 |
| `frameworks/base/services/core/java/com/android/server/UiThread.java` | 89 | 系统 UI 线程 |
| `frameworks/base/core/java/com/android/server/FgThread.java` | 69 | 前台操作线程 |
| `frameworks/base/services/core/java/com/android/server/IoThread.java` | 59 | I/O 操作线程 |
| `frameworks/base/core/java/com/android/internal/os/BackgroundThread.java` | 104 | 后台操作线程 |
| `frameworks/base/services/core/java/com/android/server/PermissionThread.java` | 72 | 权限操作线程 |
| `frameworks/base/services/core/java/com/android/server/SystemServerInitThreadPool.java` | ~100 | 启动时并行初始化线程池 |

### 20.24.2 启动阶段（Boot Phase）快速参考

| 值 | 常量 | 关卡 |
|-------|----------|------|
| 100 | `PHASE_WAIT_FOR_DEFAULT_DISPLAY` | 默认显示器可用 |
| 200 | `PHASE_WAIT_FOR_SENSOR_SERVICE` | 传感器 HAL 就绪 |
| 480 | `PHASE_LOCK_SETTINGS_READY` | 锁定设置可读 |
| 500 | `PHASE_SYSTEM_SERVICES_READY` | 核心服务可调用 |
| 520 | `PHASE_DEVICE_SPECIFIC_SERVICES_READY` | OEM 服务可调用 |
| 550 | `PHASE_ACTIVITY_MANAGER_READY` | 可广播 Intent |
| 600 | `PHASE_THIRD_PARTY_APPS_CAN_START` | 应用可发起 Binder 调用 |
| 1000 | `PHASE_BOOT_COMPLETED` | 桌面应用已启动 |

### 20.24.3 线程（Thread）快速参考

| 线程名称 | Java 类 | 优先级 | I/O | 受看门狗监控 |
|-------------|-----------|----------|-----|----------------------|
| `main` | Main Looper | FOREGROUND (-2) | 是 | 是 |
| `android.display` | `DisplayThread` | DISPLAY+1 (-3) | 否 | 是 |
| `android.anim` | `AnimationThread` | DISPLAY (-4) | 否 | 是 |
| `android.anim.lf` | `SurfaceAnimationThread` | DISPLAY (-4) | 否 | 是 |
| `android.ui` | `UiThread` | FOREGROUND (-2) | 否 | 是 |
| `android.fg` | `FgThread` | DEFAULT (0) | 是 | 是 |
| `android.io` | `IoThread` | DEFAULT (0) | 是 | 是 |
| `android.bg` | `BackgroundThread` | BACKGROUND (10) | 是 | 否 |
| `android.perm` | `PermissionThread` | DEFAULT (0) | 是 | 否 |
| `watchdog` | `Watchdog` | DEFAULT (0) | 不适用 | 不适用 |
| `watchdog.monitor` | `ServiceThread` | DEFAULT (0) | 是 | 不适用 |
| `Binder:PID_N` | Binder 线程池 | FOREGROUND (-2) | 是 | 是（通过 BinderThreadMonitor） |

### 20.24.4 关键常量（Key Constants）

| 常量 | 值 | 位置 |
|----------|-------|----------|
| `sMaxBinderThreads` | 31 | `SystemServer.java:493` |
| `DEFAULT_TIMEOUT` | 60,000ms | `Watchdog.java:101` |
| `PRE_WATCHDOG_TIMEOUT_RATIO` | 4 | `Watchdog.java:107` |
| `SLOW_DISPATCH_THRESHOLD_MS` | 100ms | `SystemServer.java:346` |
| `SLOW_DELIVERY_THRESHOLD_MS` | 200ms | `SystemServer.java:347` |
| `DEFAULT_SYSTEM_THEME` | `Theme_DeviceDefault_System` | `SystemServer.java:499` |
| `SERVICE_CALL_WARN_TIME_MS` | 50ms | `SystemServiceManager.java:78` |
| `DEFAULT_MAX_USER_POOL_THREADS` | 3 | `SystemServiceManager.java:92` |
| `USER_POOL_SHUTDOWN_TIMEOUT_SECONDS` | 30s | `SystemServiceManager.java:97` |

### 20.24.5 常用 dumpsys 命令

| 命令 | 显示信息 |
|---------|-------------------|
| `dumpsys activity` | AMS 状态：进程、Activity、广播 |
| `dumpsys activity processes` | 运行中的进程及 OOM adj 值 |
| `dumpsys window` | WMS 状态：窗口、显示器、输入 |
| `dumpsys package <pkg>` | 包详情、权限、组件 |
| `dumpsys power` | 电源状态、唤醒锁、电池统计 |
| `dumpsys notification` | 活跃通知及通知渠道 |
| `dumpsys audio` | 音频路由、音量、设备 |
| `dumpsys connectivity` | 网络状态、连接 |
| `dumpsys display` | 显示配置、亮度 |
| `dumpsys input` | 输入设备、事件调度 |
| `dumpsys alarm` | 已调度的闹钟 |
| `dumpsys jobscheduler` | 待处理及运行中的作业 |
| `dumpsys battery` | 电池状态与历史 |
| `dumpsys usagestats` | 应用使用统计 |
| `dumpsys meminfo system_server` | 内存细分 |
| `dumpsys binder_calls_stats` | Binder 调用统计 |
| `dumpsys looper_stats` | Handler 消息耗时 |
| `dumpsys system_server_dumper` | system_server 内部状态 |
| `service list` | 所有已注册的 Binder 服务 |

---
## 20.25 备份管理服务（BackupManagerService）

Android 备份框架允许应用将自身数据备份到云端或本地存储，并在设备重置、迁移或应用重新安装后进行恢复。`BackupManagerService`（BMS）是协调整个流程的系统服务——管理备份传输通道（transport）、调度键值对和全量数据备份，并协调恢复操作。

**关键源文件：**

| 文件 | 描述 |
|------|------|
| `frameworks/base/services/backup/java/com/android/server/backup/BackupManagerService.java` | 顶层委托服务 |
| `frameworks/base/services/backup/java/com/android/server/backup/UserBackupManagerService.java` | 各用户独立备份逻辑 |
| `frameworks/base/services/backup/java/com/android/server/backup/TransportManager.java` | 传输通道生命周期管理 |
| `frameworks/base/services/backup/java/com/android/server/backup/FullBackupJob.java` | 全量备份的 JobScheduler 集成 |
| `frameworks/base/services/backup/java/com/android/server/backup/keyvalue/KeyValueBackupTask.java` | 键值对备份执行 |
| `frameworks/base/services/backup/java/com/android/server/backup/fullbackup/PerformFullTransportBackupTask.java` | 全量备份执行 |
| `frameworks/base/services/backup/java/com/android/server/backup/restore/PerformUnifiedRestoreTask.java` | 恢复执行 |
| `frameworks/base/services/backup/java/com/android/server/backup/transport/TransportConnection.java` | 传输通道绑定逻辑 |

### 20.25.1 架构概览

BMS 采用两层架构：一个系统级委托服务（delegator）和各个用户独立的管理器。这种设计反映了 Android 的多用户模型。

```mermaid
graph TB
    subgraph "System Level"
        BMS["BackupManagerService<br/>IBackupManager.Stub"]
        HANDLER["Handler Thread<br/>(backup)"]
    end

    subgraph "Per-User State"
        UBMS0["UserBackupManagerService<br/>(User 0)"]
        UBMS10["UserBackupManagerService<br/>(User 10)"]
    end

    subgraph "Transport Layer"
        TM["TransportManager"]
        CLOUD["Cloud Transport<br/>(Google backup)"]
        LOCAL["Local Transport<br/>(adb backup)"]
    end

    subgraph "Scheduling"
        KVJOB["KeyValueBackupJob<br/>(JobScheduler)"]
        FBJOB["FullBackupJob<br/>(JobScheduler)"]
    end

    subgraph "Execution"
        KVTASK["KeyValueBackupTask"]
        FBTASK["PerformFullTransportBackupTask"]
        RESTORE["PerformUnifiedRestoreTask"]
    end

    BMS --> HANDLER
    BMS -->|"routes by userId"| UBMS0
    BMS -->|"routes by userId"| UBMS10
    UBMS0 --> TM
    TM --> CLOUD
    TM --> LOCAL
    KVJOB --> UBMS0
    FBJOB --> UBMS0
    UBMS0 --> KVTASK
    UBMS0 --> FBTASK
    UBMS0 --> RESTORE
```

`BackupManagerService` 类文档说明了其角色：

```java
// frameworks/base/services/backup/java/com/android/server/backup/BackupManagerService.java
/**
 * This class is responsible for handling user-aware operations and acts as
 * a delegator, routing incoming calls to the appropriate per-user
 * {@link UserBackupManagerService} to handle the corresponding
 * backup/restore operation.
 */
public class BackupManagerService extends IBackupManager.Stub
        implements BackupManagerInternal {
```

每个 `UserBackupManagerService` 实例维护自己的：

- **传输通道管理器（TransportManager）**——跟踪该用户注册的传输通道
- **备份处理器（BackupHandler）**——基于消息的任务调度
- **已处理包日志（ProcessedPackagesJournal）**——已备份包的持久化日志
- **数据变更日志（DataChangedJournal）**——有待处理键值变化的包列表
- **全量备份队列（FullBackupQueue）**——全量备份的轮询调度

### 20.25.2 激活与禁用

BMS 可以在两个层面被禁用：

1. **永久禁用**——将系统属性 `ro.backup.disable` 设置为 `true`
2. **临时禁用**——由 `DevicePolicyManager` 为受管设备调用的 `setBackupServiceActive(userId, boolean)` API

激活状态通过标记文件（sentinel files）跟踪：

```java
// frameworks/base/services/backup/java/com/android/server/backup/BackupManagerService.java
private static final String BACKUP_SUPPRESS_FILENAME = "backup-suppress";
private static final String BACKUP_ACTIVATED_FILENAME = "backup-activated";
private static final String REMEMBER_ACTIVATED_FILENAME = "backup-remember-activated";
```

激活状态检查遵循四级优先级：

1. **全局抑制**——`USER_SYSTEM` 的抑制文件会禁用所有用户
2. **特定用户抑制**——针对特定用户的抑制文件
3. **默认激活状态**——该用户的备份是否默认激活
4. **显式激活文件**——该用户的激活文件是否存在

### 20.25.3 备份传输通道

备份传输通道（backup transport）是一个可插拔组件，定义了备份数据的去向。传输通道通过 `PackageManager` 扫描带有 `android.backup.TRANSPORT_HOST` 操作（action）的服务来发现：

```java
// frameworks/base/services/backup/java/com/android/server/backup/TransportManager.java
public static final String SERVICE_ACTION_TRANSPORT_HOST =
        "android.backup.TRANSPORT_HOST";
```

`TransportManager` 维护一个允许的传输通道白名单，来自 `SystemConfig.getBackupTransportWhitelist()`。只有列入白名单的传输通道才能注册。每个传输通道都被包装在一个 `TransportConnection` 中，由它处理 Binder 绑定生命周期：

```mermaid
sequenceDiagram
    participant UBMS as UserBackupManagerService
    participant TM as TransportManager
    participant TC as TransportConnection
    participant BT as BackupTransport (remote service)

    UBMS->>TM: getCurrentTransport()
    TM->>TC: connect("backup-task")
    TC->>BT: bindService()
    BT-->>TC: onServiceConnected()
    TC-->>TM: BackupTransportClient
    TM-->>UBMS: transport ready

    Note over UBMS,BT: Backup operations proceed

    UBMS->>TC: done
    TC->>BT: unbindService()
```

Google 的云端备份传输通道（`com.google.android.gms/.backup.BackupTransportService`）实现了 `IBackupTransport` 接口，但该架构是开放的——OEM 厂商可以提供自己的传输通道实现。

### 20.25.4 键值备份与全量备份

Android 支持两种根本不同的备份策略：

**键值备份（Key-Value Backup）：**

- 应用扩展 `BackupAgent` 并实现 `onBackup()`/`onRestore()`
- 数据以键值对形式通过 `BackupDataOutput` 存储
- 增量式传输——仅传输已更改的键
- 通过 `KeyValueBackupJob` 经由 `JobScheduler` 调度
- 通过 `DataChangedJournal` 跟踪——当应用调用 `BackupManager.dataChanged()` 时，其包名将被写入日志

**全量备份（Full Backup）：**

- 自动备份整个应用目录（内部存储、数据库等）
- 不需要修改应用代码（除非 `BackupAgent` 重写了 `onFullBackup()`）
- 通过清单文件中的 `android:fullBackupContent` 配置
- 通过 `FullBackupJob` 以轮询队列方式调度
- 要求设备处于空闲和充电状态（Wear 设备除外）

```java
// frameworks/base/services/backup/java/com/android/server/backup/FullBackupJob.java
builder.setRequiredNetworkType(constants.getFullBackupRequiredNetworkType())
        .setRequiresCharging(constants.getFullBackupRequireCharging());
if (!ctx.getPackageManager().hasSystemFeature(PackageManager.FEATURE_WATCH)) {
    builder.setRequiresDeviceIdle(true);
}
```

两种类型的备份生命周期：

```mermaid
flowchart TB
    subgraph "Key-Value Backup"
        KV1["App calls<br/>BackupManager.dataChanged()"]
        KV2["Package added to<br/>DataChangedJournal"]
        KV3["KeyValueBackupJob fires"]
        KV4["KeyValueBackupTask<br/>binds to app's BackupAgent"]
        KV5["Agent.onBackup() called<br/>(incremental state delta)"]
        KV6["Delta sent to transport<br/>via performBackup()"]

        KV1 --> KV2 --> KV3 --> KV4 --> KV5 --> KV6
    end

    subgraph "Full Backup"
        FB1["FullBackupJob fires<br/>(idle + charging)"]
        FB2["Next app in<br/>round-robin queue"]
        FB3["Bind to app's<br/>BackupAgent"]
        FB4["Agent.onFullBackup() called<br/>(or default file walker)"]
        FB5["Tar-format stream sent<br/>to transport"]

        FB1 --> FB2 --> FB3 --> FB4 --> FB5
    end
```

### 20.25.5 BackupHandler 消息协议

`UserBackupManagerService` 使用定义在 `BackupHandler` 中基于处理器（handler）的消息协议：

| 消息 | 作用 |
|---------|---------|
| `MSG_RUN_BACKUP` | 执行待处理的键值备份流程 |
| `MSG_RUN_ADB_BACKUP` | 执行 adb 备份（用户发起） |
| `MSG_RUN_ADB_RESTORE` | 执行 adb 恢复 |
| `MSG_RUN_RESTORE` | 执行云端恢复 |
| `MSG_RUN_CLEAR` | 清除某个包的备份数据 |
| `MSG_RETRY_CLEAR` | 在传输通道不可用后重试清除 |
| `MSG_REQUEST_BACKUP` | 请求备份特定包 |
| `MSG_SCHEDULE_BACKUP_PACKAGE` | 将某个包加入备份调度 |
| `MSG_BACKUP_OPERATION_TIMEOUT` | 备份代理操作超时 |
| `MSG_RESTORE_OPERATION_TIMEOUT` | 恢复操作超时 |
| `MSG_RESTORE_SESSION_TIMEOUT` | 恢复会话超时 |
| `MSG_FULL_CONFIRMATION_TIMEOUT` | 全量备份的用户确认超时 |
| `MSG_OP_COMPLETE` | 操作完成通知 |

### 20.25.6 备份资格

并非所有包都具备备份资格。`BackupEligibilityRules` 类根据以下条件确定资格：

- `android:allowBackup` 清单属性（默认为 `true`）
- 应用标志：不得为 `STOPPED`，必须是真实的包
- 目标 SDK 及备份相关的兼容性变更
- 对于键值备份：必须声明了 `BackupAgent`
- 对于全量备份：如果未指定自定义代理，可以使用默认代理
- 签名验证：来自不同签名密钥的恢复数据将被拒绝

### 20.25.7 恢复操作

恢复操作由 `PerformUnifiedRestoreTask` 协调，它通过一个状态机同时处理键值恢复和全量数据恢复：

```mermaid
stateDiagram-v2
    [*] --> INITIAL: Restore requested
    INITIAL --> RUNNING_QUEUE: Start processing packages
    RUNNING_QUEUE --> RESTORE_KEYVALUE: Key-value package
    RUNNING_QUEUE --> RESTORE_FULL: Full-data package
    RESTORE_KEYVALUE --> RUNNING_QUEUE: Next package
    RESTORE_FULL --> RUNNING_QUEUE: Next package
    RUNNING_QUEUE --> FINAL: All packages done
    FINAL --> [*]: Cleanup & report
```

恢复任务在 `mPendingRestores` 中排队并按顺序处理——每个用户一次只能运行一个恢复任务：

```java
// frameworks/base/services/backup/java/com/android/server/backup/UserBackupManagerService.java
@GuardedBy("mPendingRestores")
private boolean mIsRestoreInProgress;

@GuardedBy("mPendingRestores")
private final Queue<PerformUnifiedRestoreTask> mPendingRestores = new ArrayDeque<>();
```

### 20.25.8 云端备份与本地备份

传输通道架构允许在备份目的地之间无缝切换：

| 方面 | 云端备份（Google） | 本地备份（adb） |
|--------|----------------------|-------------------|
| 传输通道 | `com.google.android.gms` | `com.android.internal.backup.LocalTransport` |
| 触发方式 | JobScheduler（自动） | `adb backup` 命令（手动） |
| 加密 | TLS + 服务端加密 | 可选的用户设置密码 |
| 格式 | 传输通道特定格式（protobuf） | Tar 归档，可选加密 |
| 配额 | 受限（键值 25MB，全量可配置） | 不受限 |
| 需要网络 | 是 | 否 |
| 文件版本头 | 不适用 | `ANDROID BACKUP\n` + 版本 5 |

ADB 备份的文件格式为：

```java
// frameworks/base/services/backup/java/com/android/server/backup/UserBackupManagerService.java
public static final int BACKUP_FILE_VERSION = 5;
public static final String BACKUP_FILE_HEADER_MAGIC = "ANDROID BACKUP\n";
public static final String BACKUP_METADATA_FILENAME = "_meta";
public static final int BACKUP_METADATA_VERSION = 1;
public static final int BACKUP_WIDGET_METADATA_TOKEN = 0x01FFED01;
```

### 20.25.9 多用户注意事项

BMS 处理多用户设备上的边界情况：

- 主用户可能在启动时尚未存在（首次启动），由 `mDidMainUserExistAtBoot` 跟踪
- 非系统用户的备份状态同时存储在用户目录和系统目录中——当用户被移除时，BMS 通过 `onRemovedNonSystemUser()` 清理系统目录中的相关部分
- 每个用户都拥有一个独立的 `UserBackupManagerService`，带有自己的传输通道、调度和状态

---
## 20.26 CrashRecoveryModule 与 RescueParty

当 Android 检测到持续性崩溃——无论是来自应用、系统服务，还是启动循环——崩溃恢复（crash recovery）子系统会通过逐步升级、越来越激进的缓解措施（mitigation），将设备恢复到可用状态。该系统基于三个协同工作的组件构建：`PackageWatchdog`、`RescueParty` 和 `CrashRecoveryModule`。

**关键源文件：**

在 Android 17 中，崩溃恢复代码已从 `frameworks/base` 移出，成为一个位于 `packages/modules/CrashRecovery/` 下的独立主线模块（mainline module），因此之前的平台路径已不存在：

| File | Description |
|------|-------------|
| `packages/modules/CrashRecovery/service/java/com/android/server/crashrecovery/CrashRecoveryModule.java` | 模块生命周期 |
| `packages/modules/CrashRecovery/service/java/com/android/server/PackageWatchdog.java` | 故障监控引擎 |
| `packages/modules/CrashRecovery/service/java/com/android/server/RescueParty.java` | 升级缓解逻辑 |
| `frameworks/base/services/core/java/com/android/server/crashrecovery/CrashRecoveryHelper.java` | 连接模块健康状态监听器 |

### 20.26.1 CrashRecoveryModule 生命周期

`CrashRecoveryModule` 作为主线模块交付，遵循 `SystemService` 的生命周期：

```java
public final class CrashRecoveryModule extends SystemService {
    @Override
    public void onStart() { ... }
    @Override
    public void onBootPhase(int phase) { ... }
}
```

在 `onStart()` 中，会执行三个关键操作：

1. RescueParty 以健康状态观察者（health observer）的身份向 PackageWatchdog 注册
2. PackageWatchdog 注册以监听关机广播
3. PackageWatchdog 记录启动事件（用于启动循环检测）

在启动阶段 600（`PHASE_THIRD_PARTY_APPS_CAN_START`），PackageWatchdog 会初始化其健康检查控制器并开始监控。

### 20.26.2 PackageWatchdog

PackageWatchdog 是中央故障监控引擎。它通过多种故障信号追踪包（package）的健康状态，并将缓解措施委托给已注册的观察者。

```mermaid
flowchart TD
    A[Package crashes] --> B[notifyPackageFailure]
    C[Boot events] --> D[BootThreshold]
    B --> E[Failure counter]
    E --> F{Threshold exceeded?}
    F --> |yes| G[Select observer<br/>with lowest impact]
    G --> H[Execute mitigation]
    H --> I[Persist state]
```

**故障原因：**

```java
public static final int FAILURE_REASON_UNKNOWN = 0;
public static final int FAILURE_REASON_APP_CRASH = 1;
public static final int FAILURE_REASON_SYSTEM_SERVICE_CRASH = 2;
public static final int FAILURE_REASON_EXPLICIT_HEALTH_CHECK = 3;
public static final int FAILURE_REASON_NATIVE_CRASH = 4;
public static final int FAILURE_REASON_BOOT_LOOP = 5;
```

**触发阈值：**

| 参数 | 默认值 | 描述 |
|-----------|---------|-------------|
| `DEFAULT_TRIGGER_FAILURE_COUNT` | 5 | 触发缓解措施所需的故障次数 |
| `DEFAULT_TRIGGER_FAILURE_DURATION_MS` | 60,000毫秒（1分钟） | 统计故障的时间窗口 |
| `DEFAULT_OBSERVING_DURATION_MS` | 2天 | 对包进行监控的时长 |
| `DEFAULT_DEESCALATION_WINDOW_MS` | 1小时 | 缓解措施计数的滑动窗口 |
| `DEFAULT_BOOT_LOOP_TRIGGER_COUNT` | 5 | 检测启动循环所需的启动次数 |
| `DEFAULT_BOOT_LOOP_TRIGGER_WINDOW_MS` | 10分钟 | 启动循环检测的时间窗口 |

当调用 `notifyPackageFailure()` 时，看门狗会：

1. 记录该包的故障时间戳
2. 统计触发窗口内的故障次数
3. 如果超出阈值，选择已注册观察者中**用户影响最低**的那个（使用 `PackageHealthObserverImpact` 级别）
4. 调用该观察者的缓解方法
5. 记录本次缓解措施，用于降级（de-escalation）跟踪

**观察者注册与选择：**

```java
void registerHealthObserver(PackageHealthObserver observer);
PackageHealthObserver getObserverForPackage(String packageName);
```

当注册了多个观察者时（例如 RescueParty 和 RollbackManager），看门狗会选择其缓解措施对用户影响最小的那一个。这确保了包回滚（package rollback）优于恢复出厂设置（factory reset）。

**状态持久化：**

PackageWatchdog 使用 `AtomicFile` 机制将其观察者状态持久化到 `/data/system/package-watchdog.xml`。启动循环的缓解次数则单独存储在 `/metadata/watchdog/mitigation_count.txt` 中，以在文件系统检查点（checkpoint）中止时留存。

### 20.26.3 RescueParty 升级级别

RescueParty 注册为一个 `PackageHealthObserver`，并实现了一套渐进式升级策略。每一次后续的缓解尝试都会升级到更具侵略性的级别：

```mermaid
flowchart LR
    Level1[LEVEL_NONE<br/>scoped DeviceConfig reset] -->
    Level2[LEVEL_RESET_SETTINGS_UNTRUSTED_DEFAULTS<br/>global settings reset] -->
    Level3[LEVEL_RESET_SETTINGS_UNTRUSTED_CHANGES<br/>reset all changes] -->
    Level4[LEVEL_RESET_SETTINGS_TRUSTED_DEFAULTS<br/>hard reset] -->
    Level5[LEVEL_FACTORY_RESET<br/>factory reset]
```

升级常量：

```java
static final int LEVEL_NONE = 0;
static final int LEVEL_RESET_SETTINGS_UNTRUSTED_DEFAULTS = 1;
static final int LEVEL_RESET_SETTINGS_UNTRUSTED_CHANGES = 2;
static final int LEVEL_RESET_SETTINGS_TRUSTED_DEFAULTS = 3;
static final int LEVEL_FACTORY_RESET = 4;
```

### 20.26.4 RescueParty 禁用条件

为了不干扰开发和测试，在以下几种场景下，RescueParty 会被有意禁用：

- **工程构建**（`Build.TYPE.equals("eng")`）——始终禁用
- **USB 已连接的用户调试版**——当用户调试版（userdebug）构建上 USB 处于活动状态时禁用，表明正在进行调试
- **DeviceConfig 标记**——`persist.device_config.configuration.disable_rescue_party`
- **手动属性**——`persist.sys.disable_rescue`，用于紧急情况下的覆盖
- **显式启用**——`persist.sys.enable_rescue` 会覆盖所有禁用检查

```java
static boolean isDisabled() {
    if (Build.TYPE.equals("eng")) return true;
    if ("userdebug".equals(Build.TYPE) && isUsbActive()) return true;
    if (DeviceConfig.getBoolean(...)) return true;
    if (SystemProperties.getBoolean("persist.sys.disable_rescue", false)) return true;
    if (SystemProperties.getBoolean("persist.sys.enable_rescue", false)) return false;
    // ...
}
```

### 20.26.5 启动循环检测

启动循环由 `PackageWatchdog.BootThreshold` 检测：

```java
class BootThreshold {
    void incrementAndTest();
    boolean isBootLoopDetected();
    void reset();
    int getMitigationCount();
}
```

当检测到启动循环但没有特定的故障包时，缓解次数计数的偏移量会加1，因为缺少目标包的情况下，作用域限定的 DeviceConfig 重置（scoped DeviceConfig reset）没有意义。

### 20.26.6 恢复出厂设置限流

为了避免快速循环触发恢复出厂设置，RescueParty 实现了限流机制：

```java
boolean isFactoryResetAllowed() {
    long timeSinceLastReset = System.currentTimeMillis()
        - CrashRecoveryProperties.getLastFactoryResetTimeMs();
    return timeSinceLastReset > MIN_FACTORY_RESET_INTERVAL_MS;
}
```

`CrashRecoveryProperties` 系统存储以下信息：

- `attemptingFactoryReset`——是否正在进行恢复出厂设置
- `attemptingReboot`——是否正在进行重启
- `lastFactoryResetTimeMs`——上次恢复出厂设置的时间戳
- `maxRescueLevelAttempted`——历史上达到过的最高级别

### 20.26.7 CrashRecoveryHelper

`CrashRecoveryHelper` 类在 PackageWatchdog 与连接模块健康状态监控之间架起桥梁：

```java
public class CrashRecoveryHelper {
    public void onSystemServerReady(Context context) {
        ConnectivityModuleHealthMonitor.register(
            new PackageFailureListener() { ... }
        );
    }
}
```

这确保了网络栈（network stack）的崩溃能与其他故障一样，通过同一个 PackageWatchdog 管道处理，从而实现一致的缓解（包括对 Tethering APEX 的潜在回滚）。

### 20.26.8 与 RollbackManager 的集成

PackageWatchdog 与 `RollbackManager` 协同工作，用于主线模块的崩溃恢复：

```mermaid
flowchart TD
    A[Mainline module crash] --> B[PackageWatchdog]
    B --> C{Mitigation options}
    C --> |Lowest impact| D[RollbackManager<br/>rollback module]
    C --> |Fallback| E[RescueParty<br/>reset/settings]
    D --> F[Previous version restored]
    E --> G[System state cleared]
```

核心原则是**用户影响最低**：回滚（恢复到上一个版本）总是优先于重置设置或恢复出厂设置，因为它的破坏性更小。

---
## 20.27 ClipboardService

`ClipboardService`（剪贴板服务）管理系统剪贴板 —— 这一支持跨应用复制粘贴的功能。看似简单的特性背后却涉及深刻的安全考量：跨应用数据泄露、内容 URI 权限授予、多用户隔离、虚拟设备剪贴板隔离、自动清空剪贴板，以及访问通知 toast。

> **Source:**
> `frameworks/base/services/core/java/com/android/server/clipboard/ClipboardService.java`

### 20.27.1 架构概览

ClipboardService 继承 `SystemService`，并在启动时发布两个接口：

```java
// ClipboardService.java, line 251-254
@Override
public void onStart() {
    publishBinderService(Context.CLIPBOARD_SERVICE, new ClipboardImpl());
    LocalServices.addService(ClipboardManagerInternal.class, new ClipboardInternalImpl());
}
```

双接口遵循标准的 `system_server` 模式：`ClipboardImpl`（Binder）用于面向应用的 IPC，`ClipboardInternalImpl`（本地）用于其他系统服务在进程内调用。

```mermaid
graph TD
    App["Application"] -->|"IClipboard (Binder)"| CI["ClipboardImpl"]
    CI --> CS["ClipboardService"]
    SS["Other System Services"] -->|"ClipboardManagerInternal (local)"| IL["ClipboardInternalImpl"]
    IL --> CS
    CS --> CB["Clipboard objects<br/>(per userId + deviceId)"]
    CS --> UGM["UriGrantsManager<br/>(permission grants)"]
    CS --> AO["AppOpsManager<br/>(access control)"]
    CS --> TC["TextClassifier<br/>(content classification)"]
```

### 20.27.2 剪贴板数据模型

剪贴板数据存储在 `Clipboard` 对象中，以 `(userId, deviceId)` 复合键索引：

```java
// ClipboardService.java, line 182
@GuardedBy("mLock")
private final SparseArrayMap<Integer, Clipboard> mClipboards = new SparseArrayMap<>();
```

每个 `Clipboard` 实例包含以下字段：

| 字段 | 类型 | 用途 |
|-------|------|---------|
| `primaryClip` | `ClipData` | 实际的剪贴板内容 |
| `primaryClipUid` | `int` | 设置剪贴内容的应用程序 UID |
| `mPrimaryClipPackage` | `String` | 设置剪贴内容的包名 |
| `primaryClipListeners` | `RemoteCallbackList` | 注册的变更监听器 |
| `mNotifiedUids` | `SparseBooleanArray` | 已显示访问 toast 的 UID |
| `mNotifiedTextClassifierUids` | `SparseBooleanArray` | 已发送给分类器的 UID |
| `mTextClassifier` | `TextClassifier` | 用于内容标注的会话 |

`ClipData` 本身是框架对剪贴板内容的表示。它包装了一个 `ClipDescription`（MIME 类型）以及一个或多个 `ClipData.Item` 对象。每个 item 可以携带纯文本、HTML 文本、`Intent` 或内容 `Uri`。支持的 MIME 类型包括：

- `MIMETYPE_TEXT_PLAIN` -- 简单文本
- `MIMETYPE_TEXT_HTML` -- HTML 标记
- `MIMETYPE_TEXT_INTENT` -- 一个 Intent
- `MIMETYPE_TEXT_URILIST` -- 内容 URI 列表
- `MIMETYPE_APPLICATION_SHORTCUT` -- 启动器快捷方式
- `MIMETYPE_APPLICATION_ACTIVITY` -- Activity 引用
- `MIMETYPE_APPLICATION_TASK` -- 任务引用

### 20.27.3 跨应用安全限制

剪贴板是高价值的攻击向量，因为任何应用都可以读取其他应用放置的数据。Android 执行了多层保护：

**AppOps 把关。** 每次读写都通过 `AppOpsManager` 进行：

```java
// clipboardAccessAllowed checks both OP_READ_CLIPBOARD and OP_WRITE_CLIPBOARD
if (!clipboardAccessAllowed(
        AppOpsManager.OP_READ_CLIPBOARD, pkg, attributionTag,
        intendingUid, intendingUserId, intendingDeviceId)) {
    return null;
}
```

**内容 URI 权限授予。** 当 `ClipData` 包含内容 URI 时，剪贴板服务会通过 `UriGrantsManager` 向读取应用授予临时读取权限。这是在调用 `getPrimaryClip()` 时运行的 `addActiveOwnerLocked()` 调用。

**用户隔离。** 每个 Android 用户拥有独立的剪贴板命名空间。`getIntendingUserId()` 方法通过 `ActivityManagerInternal.handleIncomingUser()` 验证跨用户访问，要求拥有 `INTERACT_ACROSS_USERS_FULL` 或 `INTERACT_ACROSS_USERS` 权限。

**设备锁检查。** 如果用户配置文件处于锁定状态（设备已锁定，FBE 凭据加密存储尚不可用），剪贴板读取将返回 null：

```java
if (isDeviceLocked(intendingUserId, deviceId)) {
    return null;
}
```

### 20.27.4 剪贴板访问通知

从 Android 12 开始，每当应用读取剪贴板时，系统都会显示一个 toast 通知。这就是用户看到的“已粘贴自 <应用>”消息：

```java
// ClipboardService.java, line 161
private static final long ACCESS_NOTIFICATION_SUPPRESSION_TIMEOUT_MILLIS = 1000L;
```

为避免同一 UID 快速多次读取剪贴板导致 toast 泛滥，在前一个通知后的 1 秒内将抑制再次通知。该功能由每用户设置 (`CLIPBOARD_SHOW_ACCESS_NOTIFICATIONS`) 和服务器端 `DeviceConfig` 标志控制。

`showAccessNotificationLocked()` 方法还会通过 `notifyTextClassifierLocked()` 将剪贴板内容发送给 `TextClassifier`，以进行内容类型日志记录，该操作最多分类 `mMaxClassificationLength`（默认 400）个字符。

### 20.27.5 自动清空剪贴板

为缩短敏感数据（如密码、信用卡）停留在剪贴板上的时间窗口，服务实现了自动清空机制：

```java
// ClipboardService.java, line 139
public static final long DEFAULT_CLIPBOARD_TIMEOUT_MILLIS = 3600000; // 1 hour
```

在调用 `setPrimaryClip()` 时，服务会安排一个延迟的 `ClipboardClearHandler.MSG_CLEAR` 消息。超时时间（默认 1 小时）和功能开关均由 `DeviceConfig` 控制：

```java
if (DeviceConfig.getBoolean(DeviceConfig.NAMESPACE_CLIPBOARD,
        PROPERTY_AUTO_CLEAR_ENABLED, true)) {
    mClipboardClearHandler.sendMessageDelayed(clearMessage,
            getTimeoutForAutoClear());
}
```

如果在超时前用户粘贴了内容，则会从粘贴时刻重新安排一个新定时器，为用户再提供一段完整的超时窗口。

### 20.27.6 虚拟设备剪贴板隔离

随着虚拟设备（CDM —— Companion Device Manager）的引入，剪贴板隔离变得愈发复杂。运行在虚拟设备上的应用可以拥有独立于默认设备的剪贴板：

```java
// getIntendingDeviceId() determines which clipboard an app should access
private int getIntendingDeviceId(int requestedDeviceId, int uid) {
    if (mVdmInternal == null) {
        return DEVICE_ID_DEFAULT;
    }
    ArraySet<Integer> virtualDeviceIds = mVdmInternal.getDeviceIdsForUid(uid);
    // ...
}
```

策略通过 `VirtualDeviceManager.getDevicePolicy(deviceId, POLICY_TYPE_CLIPBOARD)` 为每个虚拟设备控制。当设置 `DEVICE_POLICY_CUSTOM` 时，虚拟设备共享默认剪贴板。否则，将拥有自己独立的剪贴板。当虚拟设备关闭时，`VirtualDeviceListener` 回调会移除其剪贴板。

```mermaid
graph LR
    subgraph "Default Device"
        DC["Clipboard<br/>(userId=0, deviceId=DEFAULT)"]
    end
    subgraph "Virtual Device 1"
        VC1["Clipboard<br/>(userId=0, deviceId=1)"]
    end
    subgraph "Virtual Device 2 (shared)"
        VC2["Uses Default Clipboard<br/>(DEVICE_POLICY_CUSTOM)"]
    end
    VC2 -.->|"shares"| DC
```

### 20.27.7 模拟器和 ARC 集成

ClipboardService 在构造时检测执行环境，并安装合适的剪贴板监视器：

```java
// ClipboardService.java, line 223-238
if (Build.IS_EMULATOR) {
    mClipboardMonitor = new EmulatorClipboardMonitor(/* callback */);
} else if (Build.IS_ARC) {
    mClipboardMonitor = new ArcClipboardMonitor(/* callback */);
} else {
    mClipboardMonitor = (clip) -> {};
}
```

`EmulatorClipboardMonitor` 在 Android 模拟器和宿主机之间同步剪贴板。`ArcClipboardMonitor` 实现 ChromeOS 宿主机与 ARC（Android Runtime for Chrome）中 Android 容器之间的剪贴板共享。

---
## 20.28 下载管理器（DownloadManager）与下载提供者（DownloadProvider）

下载子系统提供了一个系统级下载服务，可处理后台 HTTP 下载，并集成了通知、重试逻辑、网络约束感知和媒体库（MediaStore）集成。与大多数系统服务不同，下载基础设施被拆分为系统 API（`DownloadManager`）和独立的 ContentProvider 进程（`DownloadProvider`）。

> **源代码根目录：**
> `packages/providers/DownloadProvider/src/com/android/providers/downloads/`

### 20.28.1 架构

```mermaid
graph TD
    App["Application"] -->|"DownloadManager API"| DM["DownloadManager"]
    DM -->|"ContentResolver.insert()"| DP["DownloadProvider<br/>(ContentProvider)"]
    DP -->|"schedules"| JS["DownloadJobService<br/>(JobScheduler)"]
    JS -->|"spawns"| DT["DownloadThread"]
    DT -->|"HTTP request"| Net["Network"]
    DT -->|"progress updates"| DP
    DT -->|"notifications"| DN["DownloadNotifier"]
    DT -->|"media scanning"| DS["DownloadScanner"]
    DP -->|"SQLite"| DB["downloads.db"]

    style DP fill:#f9f,stroke:#333
    style DT fill:#bbf,stroke:#333
```

关键组件如下：

| 组件 | 文件 | 作用 |
|-----------|------|------|
| `DownloadProvider` | `DownloadProvider.java` | 管理下载数据库的内容提供者（ContentProvider） |
| `DownloadJobService` | `DownloadJobService.java` | 承载下载执行线程的 JobService |
| `DownloadThread` | `DownloadThread.java` | 在后台线程上执行实际的 HTTP 下载 |
| `DownloadNotifier` | `DownloadNotifier.java` | 管理下载进度/完成通知 |
| `DownloadInfo` | `DownloadInfo.java` | 下载状态的内存表示 |
| `DownloadScanner` | `DownloadScanner.java` | 为已完成的下载触发媒体库扫描 |
| `Constants` | `Constants.java` | 重试限制、超时值及其他常量 |

### 20.28.2 下载数据库

下载提供者使用 SQLite 数据库（`downloads.db`，版本 114），其中包含一个 `downloads` 表。该数据库会跟踪每个下载的 URI、文件路径、状态、已下载字节数、MIME 类型、通知可见性、重试次数、ETag 等信息。

```java
// DownloadProvider.java, line 97-101
private static final String DB_NAME = "downloads.db";
private static final int DB_VERSION = 114;
private static final String DB_TABLE = "downloads";
private static final int IDLE_CONNECTION_TIMEOUT_MS = 30000;
```

URI 匹配通过标准的 `UriMatcher` 进行路由：

| URI 模式 | 常量 | 描述 |
|-------------|----------|-------------|
| `downloads/my_downloads` | `MY_DOWNLOADS` | 属于调用方 UID 的下载 |
| `downloads/my_downloads/#` | `MY_DOWNLOADS_ID` | 按调用方 UID 区分的单个下载 |
| `downloads/all_downloads` | `ALL_DOWNLOADS` | 所有下载（需要权限） |
| `downloads/all_downloads/#` | `ALL_DOWNLOADS_ID` | 单个下载（任意 UID） |

### 20.28.3 使用 JobScheduler 执行下载

每个下载都作为 `DownloadJobService` 中的一个任务（Job）来执行。当一个新的下载被插入到提供者中时，就会安排一个任务。该服务维护着一个活动线程的 `SparseArray<DownloadThread>`：

```java
// DownloadJobService.java, line 57-76
@Override
public boolean onStartJob(JobParameters params) {
    final int id = params.getJobId();
    final DownloadInfo info = DownloadInfo.queryDownloadInfo(this, id);
    if (info == null) {
        return false;
    }
    final DownloadThread thread;
    synchronized (mActiveThreads) {
        if (mActiveThreads.indexOfKey(id) >= 0) {
            return false; // Already running
        }
        thread = new DownloadThread(this, params, info);
        mActiveThreads.put(id, thread);
    }
    thread.start();
    return true;
}
```

任务超时时间为 10 分钟（标准 JobScheduler 限制）。如果下载未完成，任务会被重新调度，下载会利用 HTTP Range 头信息和已存储的 ETag 进行续传。

### 20.28.4 重试逻辑

`DownloadThread` 实现了一种带有指数退避的重试机制：

```java
// Constants.java, line 143-155
public static final int MAX_RETRIES = 5;
public static final int MIN_RETRY_AFTER = 30;      // 30 seconds
public static final int MAX_RETRY_AFTER = 24 * 60 * 60; // 24 hours
```

当发生错误时，该线程会区分可重试的故障和永久性故障：

```mermaid
flowchart TD
    E["Error occurs"] --> R{"Is status retryable?"}
    R -->|"Yes"| P{"Made progress?"}
    P -->|"Yes"| Reset["Reset fail count to 1"]
    P -->|"No"| Inc["Increment fail count"]
    Reset --> C{"numFailed < MAX_RETRIES (5)?"}
    Inc --> C
    C -->|"Yes"| Net{"Network available?"}
    Net -->|"Yes"| Retry["STATUS_WAITING_TO_RETRY<br/>(backoff delay)"]
    Net -->|"No"| Wait["STATUS_WAITING_FOR_NETWORK"]
    C -->|"No"| Fail["Permanent failure"]
    R -->|"No"| Fail
```

“已取得进展”检查是关键：如果在当前尝试中已经传输了任何数据，则故障计数器将重置为 1。这可以防止因为间歇性连接问题而导致大文件下载永久失败。

### 20.28.5 通知集成

`DownloadNotifier` 管理着三条通知渠道：

| 渠道 | 重要性级别 | 用途 |
|---------|-----------|-------|
| `active` | `IMPORTANCE_MIN` | 正在进行的下载 |
| `waiting` | `IMPORTANCE_DEFAULT` | 等待网络的下载 |
| `complete` | `IMPORTANCE_DEFAULT` | 已完成或失败的下载 |

下载的可见性由 `DownloadManager.Request` 中设置的 `VISIBILITY_*` 常量控制：

- `VISIBILITY_VISIBLE` -- 运行时显示通知
- `VISIBILITY_VISIBLE_NOTIFY_COMPLETED` -- 运行时和完成后都显示
- `VISIBILITY_VISIBLE_NOTIFY_ONLY_COMPLETION` -- 仅在完成后显示
- `VISIBILITY_HIDDEN` -- 不显示通知（需要 `DOWNLOAD_WITHOUT_NOTIFICATION` 权限）

通知管理器跟踪活动下载速度，并使用 `LongSparseLongArray` 来计算并显示预估剩余时间。

### 20.28.6 网络感知

`DownloadThread` 使用调用方的默认网络，而不是系统默认网络，从而遵守每个 UID 的网络限制：

```java
// DownloadThread.java, line 300-304
mNetwork = mSystemFacade.getNetwork(mParams);
if (mNetwork == null) {
    throw new StopRequestException(STATUS_WAITING_FOR_NETWORK,
            "No network associated with requesting UID");
}
```

该线程会注册一个 `NetworkPolicyListener` 以便在下载过程中对策略变化（按流量计费的网络限制、省流量模式）做出响应。流量会使用请求方 UID 进行标记，以便正确进行数据用量核算：

```java
TrafficStats.setThreadStatsTagDownload();
TrafficStats.setThreadStatsUid(mInfo.mUid);
```

---
## 20.29 Android 17 有线串口 API

Android 17 将串口支持重构为一个正式的、面向应用的 API。早期版本在 `system_server` 内部暴露了一个小型 `SerialService`，它只能打开 OEM 在 `config_serialPorts` 中列出的少数几个 UART 路径，并且仅能由持有 `SERIAL_PORT` 权限的特权应用调用。新的有线串行（Serial）API 会枚举真实的 USB 串口适配器，针对每个端口征求用户同意，然后将一个可读写的文件描述符（file descriptor）交给应用——这便是 Android 上 Web Serial API 背后的平台部分。整个特性由 `android.hardware.serial.flags.enable_wired_serial_api` 标志控制。

### 20.29.1 三层架构

该特性横跨三个进程：应用的 `SerialManager` 客户端、`system_server` 中的 `SerialManagerService` 门面（facade），以及一个独立的、用 Rust 编写的守护进程（`serialservice`），后者负责实际的设备枚举和文件描述符操作。`SerialManagerService` 管理用户同意和策略；它自身从不直接接触 `/dev`，而是通过名为 `native_serial` 的 Binder 接口将打开请求代理给原生守护进程。

下图展示了应用如何访问物理串口。

```mermaid
graph TD
    subgraph App["App process"]
        SM["SerialManager<br/>(android.hardware.serial)"]
    end
    subgraph SysServer["system_server"]
        SMS["SerialManagerService<br/>(ISerialManager.Stub)"]
        UAM["SerialUserAccessManager<br/>(per-user consent)"]
        SDF["SerialDeviceFilter<br/>(available ports)"]
        SMS --> UAM
        SMS --> SDF
    end
    subgraph Native["serialservice (Rust daemon)"]
        NSM["ISerialManager impl<br/>binder: native_serial"]
        DEV["/dev/tty* serial nodes"]
        NSM --> DEV
    end

    SM -->|"android.hardware.serial.ISerialManager (Binder)"| SMS
    SDF -->|"android.hardware.serialservice.ISerialManager (Binder)"| NSM
    SMS -->|"requestOpen() returns ParcelFileDescriptor"| NSM

    style SMS fill:#fdd,stroke:#333
    style NSM fill:#ddf,stroke:#333
```

### 20.29.2 system_server 中的 SerialManagerService

`SerialManagerService`（`frameworks/base/services/serial/java/com/android/server/serial/SerialManagerService.java`）继承自 `ISerialManager.Stub`，在 `startOtherServices()` 中启动。启动受标志控制，当有线串行功能关闭时，会转而启动旧的 `SerialService`（且仅在非手表设备上）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java, line 2551
if (android.hardware.serial.flags.Flags.enableWiredSerialApi()) {
    t.traceBegin("StartSerialManagerService");
    mSystemServiceManager.startService(SerialManagerService.Lifecycle.class);
    t.traceEnd();
} else {
    if (!isWatch) {
        t.traceBegin("StartSerialService");
        mSystemServiceManager.startService(SerialService.Lifecycle.class);
        t.traceEnd();
    }
}
```

该服务通过其内部 `Lifecycle` 类成为一个 `SystemService`，在 `onStart()` 中将 binder 发布到 `Context.SERIAL_SERVICE` 下，并转发 `onUserUnlocking()` / `onUserStopping()` 以便加载和拆除每个用户的访问状态（仅在 `persistent_access` 标志开启时使用）：

```java
// frameworks/base/services/serial/java/com/android/server/serial/SerialManagerService.java, line 573
public static class Lifecycle extends SystemService {
    @Override
    public void onStart() {
        if (enableWiredSerialApi()) {
            mService = new SerialManagerService(mContext);
            publishBinderService(Context.SERIAL_SERVICE, mService);
        }
    }
    // onUserUnlocking() / onUserStopping() ...
}
```

`SerialManagerService` 惰性连接原生守护进程。第一个需要设备的调用（`getSerialPorts()`、`requestOpen()`、监听器注册或 shell 命令）会执行 `connectToNativeService()`，该方法调用 `ServiceManager.waitForService("native_serial")`，在该 binder 上构建一个 `SerialDeviceFilter`，并开始监听连接/断开事件。守护进程名称常量和惰性连接逻辑放在一起：

```java
// frameworks/base/services/serial/java/com/android/server/serial/SerialManagerService.java, line 91
private static final String NATIVE_SERIAL_SERVICE_NAME = "native_serial";
```

### 20.29.3 用户同意与端口过滤

两个辅助类将策略保留在 `system_server` 而非守护进程中：

- `SerialUserAccessManager`（`frameworks/base/services/serial/java/com/android/server/serial/SerialUserAccessManager.java`）按用户创建。当应用调用 `requestOpen()` 时，服务通过 `requestAccess()` 路由，显示由 `config_portAccessDialogComponent` 指定的同意对话框，仅当用户授予访问权限后才继续打开操作。`grantSerialPortAccess()` / `revokeSerialPortAccess()`（受 `MANAGE_SERIAL_PORTS` 权限保护）允许管理类应用预先授权或撤销访问，而 `persistent` 标志决定授权是否在重启后仍然有效。
- `SerialDeviceFilter`（`frameworks/base/services/serial/java/com/android/server/serial/SerialDeviceFilter.java`）维护一组当前可用的 `SerialPortInfo` 条目，丢弃所有列在 `config_blockedUsbSerialIds` 中的 USB ID，并将端口添加/移除事件分发给已注册的 `ISerialPortListener` 客户端。

`requestOpen()` 还会在征求同意或执行打开之前，通过 `PackageManagerInternal.isSameApp()` 验证提供的包名确实属于调用 UID，从而防止应用冒充他人。公开标志（`SerialPort.OPEN_FLAG_*`）在 `toOsConstants()` 中被转换为 `open(2)` 的标志，并始终加入 `O_NOCTTY`，以确保端口永远不会成为进程的控制终端。

### 20.29.4 native_serial Rust 守护进程

面向设备的工作在 `system_server` 之外的一个小型 Rust 二进制文件中进行，位于 `frameworks/native/services/serialservice/`。它注册了一个惰性 binder 服务，因此仅在首次需要时启动：

```rust
// frameworks/native/services/serialservice/rust/service.rs, line 53
binder::register_lazy_service(
    "native_serial",
    BnSerialManager::new_async_binder(
        SerialManager::new().await,
        TokioRuntime(Handle::current()),
        BinderFeatures::default(),
    )
    .as_binder(),
)?;
```

该守护进程在 `serialservice.rc` 中被声明为一个 `late_start`、`oneshot`、`disabled` 的服务，以 `system` 用户身份从 `/system_ext/bin/serialservice` 运行；`disabled` 加上惰性服务注册意味着 init 仅按需启动它。其 `android.hardware.serialservice.ISerialManager` AIDL 有意保持精简——`getSerialPorts()`、监听器注册/注销，以及返回 `ParcelFileDescriptor` 的 `requestOpen()`。Rust 实现（`rust/serial_manager.rs`）监视 `ueventd` 设备节点以保持端口列表最新，并应用 `TIOCEXCL` 实现独占打开。将枚举和文件 I/O 拆分到一个独立的、沙盒化的 Rust 进程中，可以将那些由 USB 驱动且易出现内存不安全问题的代码排除在 `system_server` 之外，同时将需要特权的同意和策略逻辑保留在框架中。

### 20.29.5 客户端 API 与向后兼容性

应用通过 `SerialManager`（`frameworks/base/core/java/android/hardware/serial/SerialManager.java`）与该功能通信，此类通过 `Context.getSystemService(Context.SERIAL_SERVICE)` 获得。新类继承自旧的 `android.hardware.SerialManager`，因此现有调用者可以继续编译：`getPorts()` 返回新流程中丰富的 `SerialPort` 对象，而旧的 `getSerialPorts()` 和 `openSerialPort(path, speed)` 方法被重写，将旧的配置端口行为通过新服务进行路由。`SystemServiceRegistry` 根据相同的标志选择注册哪个管理器：

```java
// frameworks/base/core/java/android/app/SystemServiceRegistry.java, line 913
if (enableWiredSerialApi()) {
    registerService(Context.SERIAL_SERVICE, android.hardware.serial.SerialManager.class,
            ...);
    // Redirect requests for the old SerialManager class to the new one.
    SYSTEM_SERVICE_NAMES.put(android.hardware.SerialManager.class, Context.SERIAL_SERVICE);
} else {
    registerService(Context.SERIAL_SERVICE, android.hardware.SerialManager.class, ...);
}
```

因此，当标志关闭时，平台行为与之前完全一致；当标志开启时，无论是现代的 `SerialManager` 类名还是旧的，都会解析到新的、受同意控制并由 `native_serial` 守护进程支持的后端实现。

---
## 20.30 三个由标志门控的 Android 17 服务

Android 17 向 `system_server` 中新增了三个管理器（manager），每个仅在相应的 aconfig 标志（flag）开启时才会启动。它们已出现在本章前面的服务表中；下文将描述各自的功能及其门控方式。

`MultisensoryService`
（`frameworks/base/services/core/java/com/android/server/multisensory/MultisensoryService.java`）
为多感官设计系统（Multisensory Design System）提供协调的音画触觉反馈，将振动与音频播放配对。它注册在
`Context.MULTISENSORY_MANAGER_SERVICE` 下。`SystemServer` 仅在非 TV 设备且标志已设置时才会启动它：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java
if (!isTv && android.os.multisensory.Flags.enableMultisensoryFeedback()) {
    mSystemServiceManager.startService(MultisensoryService.Lifecycle.class);
}
```

`ContentRestrictionService`
（`frameworks/base/services/contentrestriction/java/com/android/server/contentrestriction/ContentRestrictionService.java`）
处理每个用户的内容限制，通过具有基于角色的访问权限的委托应用服务来分类并强制执行内容限制。它注册在
`Context.CONTENT_RESTRICTION_SERVICE` 下，并在
`android.app.contentrestriction.flags.Flags.contentRestrictionApi()` 开启时启动。

`PccSandboxManagerService`
（`frameworks/base/services/core/java/com/android/server/privatecompute/PccSandboxManagerService.java`）
管理在私有计算核心沙箱（Private Compute Core sandbox）中运行的组件（关于 PCC 本身请参见第 51 章），同时发布一个 Binder 接口（Binder interface）和一个原生服务接口（native service interface）用于沙箱通信。它注册在
`Context.PCC_SANDBOX_SERVICE` 下，由
`android.app.privatecompute.flags.Flags.enablePccFrameworkSupport()` 进行门控；该服务在发布前会在 `onStart()` 中再次检查同一个标志。

这三个服务都不是桩（stub）：它们各自都有可运行的实现，但在原厂构建（stock build）中，除非对应的标志被开启，否则这三个服务都不会启动。
## 20.31 动手实践

### 20.31.1 列出所有系统服务

使用`service list`查看所有已注册的Binder服务：

```bash
adb shell service list
```

输出类似：

```
Found 290 services:
0	DockObserver: [android.os.IBinder]
1	SurfaceFlinger: [android.ui.ISurfaceComposer]
2	accessibility: [android.view.accessibility.IAccessibilityManager]
3	account: [android.accounts.IAccountManager]
4	activity: [android.app.IActivityManager]
5	activity_task: [android.app.IActivityTaskManager]
...
```

统计总数：

```bash
adb shell service list | head -1
```

### 20.31.2 检查system_server进程

查看基本进程信息：

```bash
# Process ID
adb shell pidof system_server

# Thread count
adb shell ls /proc/$(adb shell pidof system_server)/task | wc -l

# Process status
adb shell cat /proc/$(adb shell pidof system_server)/status | head -20

# Memory usage
adb shell dumpsys meminfo system_server
```

### 20.31.3 Dumpsys命令

`dumpsys`是检查服务状态的主要工具。每个服务都实现了`dump()`方法：

```bash
# Dump all services (very long!)
adb shell dumpsys

# Dump a specific service
adb shell dumpsys activity
adb shell dumpsys window
adb shell dumpsys package
adb shell dumpsys power
adb shell dumpsys notification
adb shell dumpsys audio
adb shell dumpsys connectivity
adb shell dumpsys display
adb shell dumpsys input
adb shell dumpsys alarm
adb shell dumpsys jobscheduler
adb shell dumpsys battery
adb shell dumpsys usagestats
adb shell dumpsys deviceidle

# Dump the SystemServer dumper for internal state
adb shell dumpsys system_server_dumper
adb shell dumpsys system_server_dumper --list
adb shell dumpsys system_server_dumper --name SystemServer
adb shell dumpsys system_server_dumper --name Watchdog
```

### 20.31.4 检查启动阶段

启动阶段的转换会被记录下来，可以追踪：

```bash
# View boot timing events
adb shell logcat -b events | grep boot_progress

# View SystemServer timing tags
adb shell logcat -s SystemServerTiming

# Full boot tracing with Perfetto
adb shell perfetto -o /data/misc/perfetto-traces/boot.pb \
    -c - <<EOF
buffers: { size_kb: 65536 }
data_sources: {
    config {
        name: "android.log"
        android_log_config {
            log_ids: LID_EVENTS
        }
    }
}
duration_ms: 60000
EOF
```

### 20.31.5 观察服务启动顺序

SystemServer会记录每个服务的启动，并附带时间信息：

```bash
# Filter for service start messages
adb shell logcat -s SystemServer SystemServiceManager

# Look for specific boot phase transitions
adb shell logcat | grep -E "PHASE_|startBootPhase"
```

### 20.31.6 看门狗（Watchdog）诊断

```bash
# Dump Watchdog state
adb shell dumpsys system_server_dumper --name Watchdog

# View Watchdog-related logs
adb shell logcat -s Watchdog

# Check for past Watchdog kills
adb shell logcat -b crash | grep -i watchdog

# View timeout history
adb shell cat /data/system/watchdog-timeout-history.txt
```

### 20.31.7 线程检查

```bash
# List all system_server threads with names
adb shell ps -T -p $(adb shell pidof system_server)

# View specific named threads
adb shell ps -T -p $(adb shell pidof system_server) | grep -E \
    "android\.(display|anim|ui|fg|io|bg|perm)|Binder:|watchdog"

# Get Java thread dump (sends SIGQUIT)
adb shell kill -3 $(adb shell pidof system_server)
# Then check /data/anr/ for the trace file
adb shell ls -la /data/anr/
```

### 20.31.8 服务依赖与启动计时

```bash
# View how long each service took to start
adb shell logcat -s SystemServerTimingAsync SystemServerTiming | \
    grep -E "traceBegin|traceEnd"

# Check if a specific service is running
adb shell service check activity
adb shell service check window
adb shell service check package

# Call a service directly
adb shell service call activity 1  # IBinder.FIRST_CALL_TRANSACTION
```

### 20.31.9 检查SystemServiceManager状态

```bash
# Dump all registered system services
adb shell dumpsys system_server_dumper --name SystemServiceManager
```

这将显示：

- 所有已注册的服务及其类
- 当前启动阶段
- 服务启动时间
- 活跃用户ID

### 20.31.10 监控Binder线程池

```bash
# Check Binder thread usage
adb shell cat /proc/$(adb shell pidof system_server)/status | \
    grep Threads

# View Binder calls stats
adb shell dumpsys binder_calls_stats

# View specific Binder transaction information
adb shell cat /sys/kernel/debug/binder/proc/$(adb shell pidof system_server) \
    2>/dev/null | head -50
```

### 20.31.11 强制触发看门狗超时（仅开发环境）

在 userdebug/eng 构建中，你可以通过制造死锁来测试看门狗。
**警告：这会导致 system_server 崩溃并重启运行时环境。**

```bash
# Reduce watchdog timeout (settings must be available)
adb shell settings put global watchdog_timeout_millis 10000

# Or use the debug property
adb shell setprop persist.sys.debug.watchdog_timeout 10
```

### 20.31.12 使用 Perfetto 追踪服务启动

```bash
# Record a boot trace
adb shell setprop persist.debug.atrace.boottrace 1
adb shell setprop persist.traced.enable 1

# After reboot, pull the trace
adb pull /data/misc/perfetto-traces/boottrace.perfetto-trace

# Open in ui.perfetto.dev
```

追踪结果将显示 SystemServer 中的所有 `TimingsTraceAndSlog` 跨度，包括每次服务启动和启动阶段转换，并带有精确的时间戳。

### 20.31.13 模拟启动阶段

你可以在重启期间实时观察启动阶段的进展：

```bash
# Reboot and immediately start capturing
adb reboot && sleep 5 && adb wait-for-device && \
    adb logcat -s SystemServiceManager | grep -i phase
```

预期输出序列：

```
SystemServiceManager: Starting phase 100
SystemServiceManager: Starting phase 200
SystemServiceManager: Starting phase 480
SystemServiceManager: Starting phase 500
SystemServiceManager: Starting phase 520
SystemServiceManager: Starting phase 550
SystemServiceManager: Starting phase 600
SystemServiceManager: Starting phase 1000
```

### 20.31.14 检查服务注册

要查看特定服务的注册方式：

```bash
# Check if a service exists and get its interface descriptor
adb shell service check activity
adb shell service check window
adb shell service check package

# Get service debug info (PID, interface)
adb shell dumpsys -l
```

### 20.31.15 监控 Looper 统计信息

```bash
# Dump looper statistics to see message processing times
adb shell dumpsys looper_stats

# This shows for each looper:
# - Message count
# - Total time
# - Max time
# - Exception count
```

这些数据来自在 `startCoreServices()` 中启动的 `LooperStatsService`，对于识别哪些消息在哪些线程上速度缓慢非常有用。
## 概要

`system_server`（系统服务器）进程是 Android 中最大且最复杂的进程。它从 Zygote 分叉（fork）而来，并通过精心排序的四阶段启动序列初始化超过 100 个 Java 系统服务（System Service）：引导（bootstrap）、核心（core）、其他（other）和 APEX 服务。每个服务都扩展了 `SystemService` 基类，并在系统经历从 `PHASE_WAIT_FOR_DEFAULT_DISPLAY` (100) 到 `PHASE_BOOT_COMPLETED` (1000) 的八个启动阶段（Boot Phase）时接收生命周期回调。

线程模型使用八个共享单例线程（外加主循环（main looper）和一个由 31 个 Binder 线程组成的池），每个线程都具有特定的优先级和用途。看门狗（Watchdog）每 15 秒监控所有关键线程，如果任何线程在 60 秒内保持无响应，则会终止 `system_server`，从而触发运行时重启而不是让设备冻结。

服务通信使用双接口模式：面向应用的跨进程访问使用 Binder 服务，面向其他系统服务的高效进程内访问使用本地服务（Local Service）。锁排序规范、ThreadPriorityBooster 和 LockGuard 机制可防止数百个交互服务之间发生死锁。

通过 `SystemServerInitThreadPool` 实现并行初始化、通过延迟创建单例线程、利用 Zygote 内存继承以及谨慎的启动阶段排序来优化性能。APEX 模块加载机制允许服务通过主线模块进行交付和更新，而无需修改 `SystemServer.java`。

理解 `system_server` 对于 AOSP 开发至关重要，因为几乎每一个框架 API 都会经过它。无论您是添加新的系统服务、调试启动挂起、优化启动时间，还是调查看门狗（Watchdog）超时问题，本章中的概念——服务生命周期、启动阶段、线程模型、看门狗监控、锁排序以及双接口通信模式——都为高效使用 Android 框架提供了基础。