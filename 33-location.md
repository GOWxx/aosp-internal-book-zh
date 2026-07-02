# 第33章：位置服务

位置服务构成了 Android 中最具隐私敏感性却又不可或缺的子系统之一。它将卫星接收器、基站数据库、Wi-Fi 指纹引擎和传感器融合算法统一到单个框架 API —— `LocationManager` —— 背后，同时强制执行一个多层权限模型，区分精细、粗略、前台和后台访问。本章追踪该栈的每一层，从公开 SDK 表面，经过 `LocationManagerService`、GNSS HAL AIDL 契约、融合和网络位置提供者、地理围栏、地理编码，以及将位置转换为时区标识符的 GeoTZ 模块。它涵盖了 Android 17 中该子系统的状态：GNSS HAL 已达到 AIDL 版本 7；结构化 GNSS 辅助接口已取代了新硬件的不透明 PSDS 数据块；一系列功能标志的移除将若干曾经实验性的行为（人口密度粗化、GNSS 辅助注入）转变为默认代码路径。

除非另有说明，所有源代码路径均相对于 AOSP 根目录。

---
## 33.1  位置架构

### 33.1.1  三大支柱

Android 的位置子系统构建在三个概念性支柱之上：

| 支柱 | 用途 | 关键构件 |
|--------|---------|--------------|
| **提供者抽象层** | 通过统一接口屏蔽定位引擎的多样性 | `AbstractLocationProvider` |
| **请求复用** | 将数百个应用请求合并为每个提供者的一个最优请求 | `LocationProviderManager` |
| **权限强制执行** | 通过精细/粗略/后台检查管控每个数据流 | `LocationPermissions` |

### 33.1.2  层次图

```mermaid
graph TB
    subgraph "Application Process"
        A[LocationManager SDK API]
    end

    subgraph "system_server"
        B[ILocationManager.Stub]
        C[LocationManagerService]
        D["LocationProviderManager<br>per provider"]
        E[GeofenceManager]
        F[GnssManagerService]
    end

    subgraph "Providers bind/in-proc"
        G["GnssLocationProvider<br>in-process"]
        H["FusedLocationProvider<br>GMS / bound service"]
        I["NetworkLocationProvider<br>GMS / bound service"]
        J[PassiveLocationProvider]
    end

    subgraph "HAL / Hardware"
        K[GnssNative JNI]
        L[IGnss AIDL HAL]
        M[GNSS Chipset]
    end

    A -- "Binder IPC" --> B
    B --> C
    C --> D
    C --> E
    C --> F
    D --> G
    D --> H
    D --> I
    D --> J
    G --> K
    K --> L
    L --> M
```

**来源:** `frameworks/base/location/java/android/location/LocationManager.java` ——
标注为 `@SystemService(Context.LOCATION_SERVICE)` 的公共 SDK 类。

### 33.1.3  提供者名称

`LocationManagerService` 定义了用于标识每个提供者的众所周知字符串常量。它们与 `LocationManager` 中的常量对应：

| 常量 | 值 | 描述 |
|----------|-------|-------------|
| `GPS_PROVIDER` | `"gps"` | 基于卫星（GNSS） |
| `NETWORK_PROVIDER` | `"network"` | 基于蜂窝/Wi-Fi |
| `FUSED_PROVIDER` | `"fused"` | 传感器融合最佳估算 |
| `PASSIVE_PROVIDER` | `"passive"` | 监听所有更新，不主动定位 |
| `GPS_HARDWARE_PROVIDER` | `"gps_hardware"` | 原始GNSS硬件抽象层，要求 `LOCATION_HARDWARE` |

### 33.1.4  启动顺序

`LocationManagerService.Lifecycle` 继承自 `SystemService`。其启动阶段的回调揭示了精确的顺序：

```
onStart()
    publishBinderService(Context.LOCATION_SERVICE, mService)

onBootPhase(PHASE_SYSTEM_SERVICES_READY)
    SystemInjector.onSystemReady()
    LocationManagerService.onSystemReady()

onBootPhase(PHASE_THIRD_PARTY_APPS_CAN_START)
    LocationManagerService.onSystemThirdPartyAppsCanStart()
        1. create NetworkProvider    (ProxyLocationProvider)
        2. create FusedProvider      (ProxyLocationProvider, direct-boot aware)
        3. create GnssNative + GnssManagerService (also registers the
           GNSS assistance proxy in GnssManagerService.onSystemReady())
        4. create GnssLocationProvider, or a ProxyLocationProvider GNSS
           overlay (ACTION_GNSS_PROVIDER); optionally also expose the raw
           HAL as the "gps_hardware" provider
        5. bind GeocodeProvider      (ProxyGeocodeProvider)
        6. bind PopulationDensityProvider (ProxyPopulationDensityProvider)
        7. bind HardwareActivityRecognitionProxy (unless Flags.disableHardwareAr())
        8. bind GeofenceProxy -> GeofenceHardwareService
```

**来源:** `frameworks/base/services/core/java/com/android/server/location/LocationManagerService.java`，
第 495-638 行的 `onSystemThirdPartyAppsCanStart()` 方法。

网络提供者会在 GNSS 提供者**之前**创建，正如源代码中的注释所述：

> "网络提供者应始终在GPS提供者之前初始化，因为GPS提供者对网络提供者存在不幸的硬依赖"

这里需要指出 Android 17 引入的三项细节变化：

- **GNSS 提供者可以是一个代理覆盖层。** 当 `config_useGnssHardwareProvider` 为 false 时，LMS 首先尝试通过 `ProxyLocationProvider.create(..., ACTION_GNSS_PROVIDER, config_enableGnssLocationOverlay, ...)` 绑定外部 GNSS 提供者，仅当未安装覆盖层时才回退到进程内的 `GnssLocationProvider`。如果**确实**存在覆盖层，原始 HAL 仍会作为单独的 `GPS_HARDWARE_PROVIDER` 暴露（受 `LOCATION_HARDWARE` 保护），因为 GNSS HAL 仅支持单个客户端。
- **人口密度不再受标志位控制。** `ProxyPopulationDensityProvider` 无条件注册；之前用于控制它的 `population_density_provider` 和 `density_based_coarse_locations` 标志位已被清理，因此唯一条件是设备上是否存在提供者服务（§33.5.8）。
- **GNSS 辅助代理已移入 GNSS 子系统。** `ProxyGnssAssistanceProvider` 不再从 `onSystemThirdPartyAppsCanStart()` 中绑定，而是现在在 `GnssManagerService.onSystemReady()` 内部注册（§33.10.5）。

### 33.1.5  源文件映射

位置子系统跨越多个目录。以下是完整的源文件树映射：

```
frameworks/base/
    location/java/android/location/
        LocationManager.java          -- Public SDK API
        Geocoder.java                 -- Forward/reverse geocoding API
        Geofence.java                 -- Geofence definition
        Location.java                 -- Position data object
        LocationRequest.java          -- Request parameters
        GnssStatus.java              -- Satellite status
        GnssMeasurement.java          -- Raw measurement (framework side)
        GnssClock.java               -- GNSS clock state
        GnssCapabilities.java        -- HAL capability wrapper
        GnssAntennaInfo.java         -- Antenna phase center data
        Criteria.java                -- Legacy provider selection criteria
        Address.java                 -- Geocoded address

    services/core/java/com/android/server/location/
        LocationManagerService.java   -- Core system service
        LocationPermissions.java      -- Permission enforcement
        LocationShellCommand.java     -- adb shell cmd location
        HardwareActivityRecognitionProxy.java
        geofence/
            GeofenceManager.java      -- Software geofence engine
            GeofenceProxy.java        -- Hardware geofence bridge
        gnss/
            GnssManagerService.java   -- GNSS subsystem manager
            GnssLocationProvider.java -- GNSS positioning provider
            GnssConfiguration.java    -- GNSS config management
            GnssMetrics.java          -- Performance metrics
            GnssListenerMultiplexer.java
            GnssMeasurementsProvider.java
            GnssNavigationMessageProvider.java
            GnssStatusProvider.java
            GnssNmeaProvider.java
            GnssAntennaInfoProvider.java
            GnssGeofenceProxy.java
            GnssPositionMode.java
            GnssPowerStats.java
            GnssPsdsDownloader.java
            GnssSatelliteBlocklistHelper.java
            GnssVisibilityControl.java
            GnssNetworkConnectivityHandler.java
            ExponentialBackOff.java
            NetworkTimeHelper.java        -- abstract NTP-time strategy
            NtpNetworkTimeHelper.java
            TimeDetectorNetworkTimeHelper.java
            hal/
                GnssNative.java       -- JNI bridge to HAL
        provider/
            AbstractLocationProvider.java
            LocationProviderController.java  -- provider control interface
            LocationProviderManager.java
            PassiveLocationProvider.java
            PassiveLocationProviderManager.java
            MockLocationProvider.java
            MockableLocationProvider.java
            StationaryThrottlingLocationProvider.java
            DelegateLocationProvider.java
            proxy/
                ProxyLocationProvider.java
                ProxyGeocodeProvider.java
                ProxyPopulationDensityProvider.java
                ProxyGnssAssistanceProvider.java
        injector/
            Injector.java             -- DI interface
            (UserInfoHelper, SettingsHelper, AlarmHelper, ... and their
             System* concrete implementations)
        listeners/
            ListenerMultiplexer.java, ListenerRegistration.java,
            BinderListenerRegistration.java, PendingIntentListenerRegistration.java
        settings/
            LocationSettings.java
            LocationUserSettings.java
        fudger/
            LocationFudger.java
            LocationFudgerCache.java
        altitude/
            AltitudeService.java
        countrydetector/
            ComprehensiveCountryDetector.java, LocationBasedCountryDetector.java
        contexthub/
            ContextHubService.java and the Context Hub / endpoint brokers
        eventlog/
            LocationEventLog.java

hardware/interfaces/gnss/
    aidl/android/hardware/gnss/
        IGnss.aidl                   -- Root GNSS HAL interface (V7)
        IGnssCallback.aidl           -- Framework callbacks + capability bits
        GnssConstellationType.aidl   -- Constellation enum
        GnssMeasurement.aidl         -- Raw measurement
        GnssSignalType.aidl          -- Signal type descriptor
        IGnssGeofence.aidl           -- Hardware geofence
        IGnssMeasurementInterface.aidl
        IGnssBatching.aidl
        IGnssPsds.aidl
        IGnssConfiguration.aidl
        IGnssPowerIndication.aidl
        IGnssDebug.aidl
        IGnssAntennaInfo.aidl
        IAGnss.aidl
        IAGnssRil.aidl
        gnss_assistance/             -- structured assistance HAL (V5+)
            IGnssAssistanceInterface.aidl, GnssAssistance.aidl, and the
            per-constellation ephemeris/almanac/ionospheric model parcelables
        measurement_corrections/
        visibility_control/

packages/modules/GeoTZ/
    locationtzprovider/              -- TimeZoneProviderService
    geotz_lookup/                    -- S2-based TZ lookup
    s2storage/                       -- S2 geometry storage
    output_data/                     -- tzs2.dat binary
```

### 33.1.6  类层次结构

```mermaid
classDiagram
    class AbstractLocationProvider {
        +State getState()
        +onStart()
        +onStop()
        +onSetRequest(ProviderRequest)
        +onFlush(Runnable)
        +reportLocation(LocationResult)
        #setAllowed(boolean)
        #setProperties(ProviderProperties)
    }

    class GnssLocationProvider {
        -GnssNative mGnssNative
        -GnssMetrics mGnssMetrics
        +onSetRequest(ProviderRequest)
        +onReportLocation(boolean, Location)
    }

    class PassiveLocationProvider {
        +reportLocationToPassive(LocationResult)
    }

    class DelegateLocationProvider {
        #AbstractLocationProvider mDelegate
    }

    class StationaryThrottlingLocationProvider {
        -AbstractLocationProvider mDelegate
    }

    class MockableLocationProvider {
        +setMockProvider(MockLocationProvider)
    }

    class MockLocationProvider {
        +setLocation(Location)
    }

    AbstractLocationProvider <|-- GnssLocationProvider
    AbstractLocationProvider <|-- PassiveLocationProvider
    AbstractLocationProvider <|-- MockLocationProvider
    AbstractLocationProvider <|-- MockableLocationProvider
    AbstractLocationProvider <|-- DelegateLocationProvider
    DelegateLocationProvider <|-- StationaryThrottlingLocationProvider
```

任何提供者的控制接口是包私有的 `LocationProviderController` 接口（`setRequest`、`start`、`stop`、`flush`、`sendExtraCommand`）；`AbstractLocationProvider` 通过内部实现该接口的 `Controller` 将其状态暴露给 `LocationProviderManager`。

**来源:** `frameworks/base/services/core/java/com/android/server/location/provider/`
（`AbstractLocationProvider.java`、`DelegateLocationProvider.java`、
`StationaryThrottlingLocationProvider.java`、`MockableLocationProvider.java`、
`LocationProviderController.java`）。

---
## 33.2  LocationManagerService

`LocationManagerService` (LMS) 是每个 `LocationManager` 调用背后的单一系统服务。它实现了 `ILocationManager.Stub`——应用通过 `Context.getSystemService(Context.LOCATION_SERVICE)` 调用的 Binder 接口。

**源码：** `frameworks/base/services/core/java/com/android/server/location/LocationManagerService.java`
（在 Android 17 中为 2073 行）。

### 33.2.1  字段与数据结构

```java
public class LocationManagerService extends ILocationManager.Stub
        implements LocationProviderManager.StateChangedListener {

    final Object mLock = new Object();
    private final Context mContext;
    private final Injector mInjector;
    private final GeofenceManager mGeofenceManager;
    private volatile @Nullable GnssManagerService mGnssManagerService;
    private ProxyGeocodeProvider mGeocodeProvider;

    private final PassiveLocationProviderManager mPassiveManager;

    // CopyOnWriteArrayList: hold lock for writes, no lock for reads
    final CopyOnWriteArrayList<LocationProviderManager> mProviderManagers;
}
```

`mProviderManagers` 列表包含每个已注册提供者的一个 `LocationProviderManager`。`CopyOnWriteArrayList` 模式允许在频繁的 `getLocationProviderManager(name)` 查找中实现无锁读取。

### 33.2.2  Injector 模式

LMS 使用一个 `Injector` 接口来解耦自身与 Android 系统服务。这使得它可以在没有完整系统服务环境的情况下进行测试。

```mermaid
graph LR
    subgraph Injector
        A[UserInfoHelper]
        B[SettingsHelper]
        C[AlarmHelper]
        D[AppForegroundHelper]
        E[LocationPermissionsHelper]
        F[DeviceIdleHelper]
        G[DeviceStationaryHelper]
        H[ScreenInteractiveHelper]
        I[EmergencyHelper]
        J[LocationUsageLogger]
        K[AppOpsHelper]
        L[PackageResetHelper]
        M[LocationPowerSaveModeHelper]
    end

    LMS[LocationManagerService] --> Injector
```

每个辅助类都有一个包装了实际系统 API 的 `System*` 具体实现（例如 `SystemSettingsHelper`、`SystemEmergencyHelper`）。

**源码：** `frameworks/base/services/core/java/com/android/server/location/injector/`
（20+ 个文件）。

### 33.2.3  提供者管理

#### 添加提供者

```java
void addLocationProviderManager(
        LocationProviderManager manager,
        @Nullable AbstractLocationProvider realProvider) {
    synchronized (mProviderManagers) {
        manager.startManager(this);

        if (realProvider != null) {
            int defaultStationaryThrottlingSetting =
                    mContext.getPackageManager().hasSystemFeature(
                        PackageManager.FEATURE_WATCH) ? 0 : 1;
            boolean enableStationaryThrottling = Settings.Global.getInt(
                    mContext.getContentResolver(),
                    Settings.Global.LOCATION_ENABLE_STATIONARY_THROTTLE,
                    defaultStationaryThrottlingSetting) != 0;
            // In Android 17 throttling is only ever applied to the GPS provider,
            // and only when the keep_gnss_stationary_throttling flag is on.
            if (!(Flags.keepGnssStationaryThrottling() && enableStationaryThrottling
                    && GPS_PROVIDER.equals(manager.getName()))) {
                enableStationaryThrottling = false;
            }
            if (enableStationaryThrottling) {
                realProvider = new StationaryThrottlingLocationProvider(
                    manager.getName(), mInjector, realProvider);
            }
        }
        manager.setRealProvider(realProvider);
        mProviderManagers.add(manager);
    }
}
```

当设备处于休眠状态且加速度计表明设备静止时，`StationaryThrottlingLocationProvider` 装饰器会降低修复频率，以长间隔重放最后已知位置，而不是向硬件请求新修复。

在 Android 17 中，门控逻辑得到了简化。旧的 `Flags.disableStationaryThrottling()` 标志已被移除，节流装饰器现在仅应用于 **仅** GPS 提供者，并且仅在同时启用 `Flags.keepGnssStationaryThrottling()` 且 `Settings.Global.LOCATION_ENABLE_STATIONARY_THROTTLE` 设置为开启时生效。该设置在手机上默认为 1（开启），但在 Wear OS 设备（`FEATURE_WATCH`）上默认为 0（关闭），因为小尺寸外观使得静止检测可靠性较低。换句话说，网络和融合提供者不再被包装，这是与早期版本的行为变化。

#### 移除提供者

```java
private void removeLocationProviderManager(LocationProviderManager manager) {
    synchronized (mProviderManagers) {
        mProviderManagers.remove(manager);
        manager.setMockProvider(null);
        manager.setRealProvider(null);
        manager.stopManager();
    }
}
```

### 33.2.4  请求处理

当应用调用 `LocationManager.requestLocationUpdates()` 时，Binder 调用到达 `registerLocationListener()`：

```mermaid
sequenceDiagram
    participant App
    participant LM as LocationManager
    participant LMS as LocationManagerService
    participant LPM as LocationProviderManager
    participant Provider as AbstractLocationProvider

    App->>LM: requestLocationUpdates(provider, request, listener)
    LM->>LMS: registerLocationListener(provider, request, listener, pkg, ...)
    LMS->>LMS: CallerIdentity.fromBinder(...)
    LMS->>LMS: getPermissionLevel() -- FINE or COARSE
    LMS->>LMS: validateLocationRequest(provider, request, identity)
    LMS->>LPM: registerLocationRequest(request, identity, permLevel, listener)
    LPM->>LPM: merge all active registrations
    LPM->>Provider: onSetRequest(mergedProviderRequest)
    Provider-->>LPM: reportLocation(LocationResult)
    LPM-->>LMS: onStateChanged / deliver to registrations
    LMS-->>App: ILocationListener.onLocationChanged(Location)
```

`validateLocationRequest()` 方法会对每个字段进行清理和检查：

1. **WorkSource** —— 需要 `UPDATE_DEVICE_STATS` 权限。
2. **低功耗模式** —— 需要 `LOCATION_HARDWARE` 权限。
3. **对 AppOps 隐藏** —— 需要 `UPDATE_APP_OPS_STATS`。
4. **ADAS GNSS 旁路** —— 仅限汽车领域，仅限 GPS 提供者。
5. **忽略位置设置** —— 需要旁路权限。

### 33.2.5  当前位置请求

`getCurrentLocation()` 方法是一种一次性变体。LMS 委托给 `LocationProviderManager.getCurrentLocation()`，后者返回一个 `ICancellationSignal`，应用可以使用它来取消待处理的请求。

### 33.2.6  最后已知位置

`getLastLocation()` 返回指定提供者最近的缓存 `Location`。它经过 `LocationProviderManager.getLastLocation()`，该函数应用相同的权限检查和粗略位置模糊处理。

### 33.2.7  位置设置

每个用户的位置启用/禁用状态通过 `Settings.Secure.LOCATION_MODE` 管理。LMS 监听变化：

```java
mInjector.getSettingsHelper().addOnLocationEnabledChangedListener(
    this::onLocationModeChanged);
```

当模式改变时，LMS：

1. 使 `LocationManager` 本地缓存失效。
2. 记录事件。
3. 广播 `LocationManager.MODE_CHANGED_ACTION`。
4. 刷新受影响用户的 AppOps 限制。

### 33.2.8  LocationProviderManager

`LocationProviderManager` (LPM) 是请求复用逻辑的核心。它包含 3123 行，是位置包中最大的单个类。每个实例管理一个指定名称的提供者。

关键职责：

| 职责 | 机制 |
|------|------|
| 将 N 个应用请求合并为 1 个提供者请求 | `mergeRegistrations()` |
| 跟踪每个注册的状态（活跃、权限） | `Registration` 内部类 |
| 向匹配的注册分发位置信息 | `deliverToListeners()` |
| 为 COARSE 客户端应用粗略位置模糊处理 | `LocationFudger` |
| 处理用于测试的模拟提供者 | `setMockProvider()` |
| 支持用于诊断的提供者请求监听器 | `addProviderRequestListener()` |

**源码：** `frameworks/base/services/core/java/com/android/server/location/provider/LocationProviderManager.java`

### 33.2.9  LocationProviderManager 常量与阈值

LPM 定义了多个控制其行为的常量。理解这些常量对于诊断位置分发问题至关重要：

```java
// Fastest interval for coarse-location clients (10 minutes)
private static final long MIN_COARSE_INTERVAL_MS = 10 * 60 * 1000;

// Max interval to be considered "high power" (5 minutes)
private static final long MAX_HIGH_POWER_INTERVAL_MS = 5 * 60 * 1000;

// Max age of a location before it is no longer "current" (30 seconds)
private static final long MAX_CURRENT_LOCATION_AGE_MS = 30 * 1000;

// Max timeout for getCurrentLocation (30 seconds)
private static final long MAX_GET_CURRENT_LOCATION_TIMEOUT_MS = 30 * 1000;

// Jitter tolerance for min update interval (10%)
private static final float FASTEST_INTERVAL_JITTER_PERCENTAGE = .10f;

// Max absolute jitter for min update interval (30 seconds)
private static final int MAX_FASTEST_INTERVAL_JITTER_MS = 30 * 1000;

// Minimum delay before honoring a delayed request (30 seconds)
private static final long MIN_REQUEST_DELAY_MS = 30 * 1000;

// Wakelock timeout for location delivery (30 seconds)
private static final long WAKELOCK_TIMEOUT_MS = 30 * 1000;

// Duration PendingIntent clients are allowlisted for FGS start (10 seconds)
private static final long TEMPORARY_APP_ALLOWLIST_DURATION_MS = 10 * 1000;
```

`MIN_COARSE_INTERVAL_MS` 为 10 分钟，是粗略客户端的硬性下限。即使一个应用仅使用 `ACCESS_COARSE_LOCATION` 请求每秒更新一次，LPM 也会将有效间隔限制为 10 分钟。这是一项隐私措施，防止粗略位置应用通过快速位置增量推断出精细位置。

这些常量在 Android 17 中未改变，并已根据 `LocationProviderManager.java` 第 155-180 行重新验证。

### 33.2.10  LPM 省电模式

`LocationProviderManager` 通过 `LocationPowerSaveModeHelper` 与 Android 的省电模式集成。定义了四种模式：

| 模式 | 常量 | 行为 |
|------|------|------|
| 无变化 | `LOCATION_MODE_NO_CHANGE` | 正常运行 |
| 屏幕关闭时禁用 GPS | `LOCATION_MODE_GPS_DISABLED_WHEN_SCREEN_OFF` | 屏幕关闭时 GPS 停止 |
| 屏幕关闭时禁用所有 | `LOCATION_MODE_ALL_DISABLED_WHEN_SCREEN_OFF` | 屏幕关闭时所有提供者停止 |
| 仅前台 | `LOCATION_MODE_FOREGROUND_ONLY` | 只有前台应用获得更新 |
| 屏幕关闭时节流 | `LOCATION_MODE_THROTTLE_REQUESTS_WHEN_SCREEN_OFF` | 屏幕关闭时降低频率 |

LPM 监听屏幕交互状态变化：

```java
mScreenInteractiveHelper.addListener(mScreenInteractiveChangedListener);
```

当屏幕在 `LOCATION_MODE_GPS_DISABLED_WHEN_SCREEN_OFF` 模式下关闭且此提供者为 GPS 提供者时，合并请求被抑制。

### 33.2.11  LPM 注册类型

LPM 支持三种注册类型：

1. **监听器注册**：`ILocationListener` Binder 回调，用于持续更新。
2. **PendingIntent 注册**：触发包含 `Location` 额外数据的 `PendingIntent`。
3. **当前位置请求**：一次性请求，带 `ICancellationSignal`，由 `getCurrentLocation()` 处理。

每个注册跟踪：

- `LocationRequest`（间隔、质量、持续时间等）
- `CallerIdentity`（uid、pid、包名、归属标签）
- `@PermissionLevel`（FINE、COARSE 或 NONE）
- 调用进程是否在前台
- 注册是否活跃（所有前置条件满足）

### 33.2.12  LPM 位置分发管道

当提供者报告新的 `LocationResult` 时，LPM 通过一个多阶段管道处理它：

```mermaid
graph TB
    subgraph "Provider"
        A[AbstractLocationProvider.reportLocation]
    end

    subgraph "LocationProviderManager"
        B[onReportLocation callback]
        C{"Altitude conversion<br>AltitudeConverter"}
        D[Store as last location]
        E[Iterate over registrations]
        F{Registration active?}
        G{Permission level?}
        H["Apply LocationFudger<br>for COARSE"]
        I{"Min interval<br>elapsed?"}
        J{"Max updates<br>exceeded?"}
        K[Deliver via LocationTransport]
    end

    A --> B --> C --> D --> E --> F
    F -->|No| Skip[Skip]
    F -->|Yes| G
    G -->|FINE| I
    G -->|COARSE| H --> I
    I -->|No| Skip
    I -->|Yes| J
    J -->|Yes| Remove[Remove registration]
    J -->|No| K
```

`AltitudeConverter`（可用时）将 WGS84 椭球高度转换为平均海平面高度，从而改善显示海拔的应用的用户体验。

**源码：** `frameworks/base/services/core/java/com/android/server/location/altitude/AltitudeService.java`

### 33.2.13  位置模糊处理细节

当向具有粗略权限的客户端分发时，`LocationFudger` 会混淆真实位置。算法如下：

1. 将真实坐标捕捉到一个网格中，网格的单元格宽度为 `mAccuracyM`。该宽度来自 `Settings.Secure`，通过 `SettingsHelper.getCoarseLocationAccuracyM()` 获取，默认值为 `DEFAULT_COURSE_LOCATION_ACCURACY_M = 2000.0f`（2 公里），下限为 `MIN_ACCURACY_M = 200.0f`。
2. 添加一个缓慢漂移的随机偏移。该偏移在构造时由 `SecureRandom` 播种（实际上每次启动），并且每 `OFFSET_UPDATE_INTERVAL_MS`（1 小时）按 `CHANGE_PER_INTERVAL`（3%）进行调整，使模糊后的位置并非完全静止，但也无法揭示快于网格分辨率的移动。
3. 报告的位置是网格捕捉位置加上偏移量，报告精度设置为 `mAccuracyM`。

**源码：** `frameworks/base/services/core/java/com/android/server/location/fudger/LocationFudger.java`
和 `injector/SystemSettingsHelper.java`。

自 Android 14 起，`LocationFudger` 可以改用 S2 单元密度路径，其中 `LocationFudgerCache` 咨询 `ProxyPopulationDensityProvider` 为每个 S2 单元选择粗化级别。在密集的城市区域，单元格较小（精度更高）；在农村区域，单元格较大（隐私保护更强）。在 Android 17 中，该路径不再受标志控制：`density_based_coarse_locations` 和 `population_density_provider` 标志已被清理，因此当缓存已从非空的种群密度提供者中填充时，密度算法会运行，否则回退到传统的网格算法。

### 33.2.14  事件日志

LPM 将重要事件记录到 `LocationEventLog`：

```java
EVENT_LOG.logLocationEnabled(userId, enabled);
EVENT_LOG.logAdasLocationEnabled(userId, enabled);
```

这些日志可通过以下方式查看：

```bash
adb shell dumpsys location
```

dump 输出包括：

- 每个提供者的状态（允许、属性、标识）
- 所有活跃的注册及其参数
- 最近的位置分发
- 请求合并结果

### 33.2.15  被动提供者

`PassiveLocationProvider` 接收其他任何提供者产生的每个位置的副本。它从不主动请求修复。应用在使用 `LocationManager.PASSIVE_PROVIDER` 时，希望获得机会性更新（例如，一个天气应用无需支付 GPS 的电量成本即可从任何移动检测中受益）。

`PassiveLocationProviderManager` 重写基础 `LocationProviderManager`，以传播来自所有其他管理器的位置。

**源码：** `frameworks/base/services/core/java/com/android/server/location/provider/PassiveLocationProvider.java`

### 33.2.16  模拟位置提供者

`LocationManagerService` 暴露了 `addTestProvider()` 和 `setTestProviderLocation()` 方法，用于插桩和开发。在内部，它们安装一个 `MockLocationProvider`，替换真实的提供者，直到调用 `removeTestProvider()` 为止。模拟提供者需要 `android.permission.ACCESS_MOCK_LOCATION` 权限，该权限仅可在调试版本或开发者设置中选定的模拟位置应用上授予。

---
## 33.3  GNSS HAL

全球导航卫星系统（Global Navigation Satellite System, GNSS）HAL 是基于卫星定位的主要硬件抽象层。自 Android 12 起，它使用 AIDL HAL 接口；位于 `hardware/interfaces/gnss/1.0` 到 `2.1` 的旧版 HIDL 接口已弃用。

AIDL 接口按版本发布并冻结。截至 Android 17，当前冻结版本为 **V7**（`android.hardware.gnss-V7`）；框架通过 `hardware/interfaces/gnss/aidl/Android.bp` 中的 `gnss_use_latest_hal` 默认值，针对最新版本生成其桩代码。Android 17 兼容性矩阵接受 GNSS HAL 版本 2 至 7。V7 新增了 `CAPABILITY_ENGINE_RESTART_AFTER_POWER_MODE_CHANGE` 能力（§33.3.9）以及结构化辅助数据包（structured assistance parcelables）的附加字段；结构化 GNSS 辅助接口本身（§33.10.5）首次出现在 V5 中。

**源目录：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/`

### 33.3.1  IGnss 根接口

`IGnss.aidl` 是 VINTF 稳定的根接口，每个 GNSS HAL 实现都必须暴露该接口。

```mermaid
graph TB
    IGnss --> IGnssCallback
    IGnss --> IGnssPsds
    IGnss --> IGnssConfiguration
    IGnss --> IGnssMeasurementInterface
    IGnss --> IGnssPowerIndication
    IGnss --> IGnssBatching
    IGnss --> IGnssGeofence
    IGnss --> IGnssNavigationMessageInterface
    IGnss --> IAGnss
    IGnss --> IAGnssRil
    IGnss --> IGnssDebug
    IGnss --> IGnssVisibilityControl
    IGnss --> IGnssAntennaInfo
    IGnss --> IMeasurementCorrectionsInterface
    IGnss --> IGnssAssistanceInterface
```

图中的每个子接口通过 `IGnss` 上的 `getExtension*` 访问器访问（例如 `getExtensionGnssMeasurement()`、`getExtensionGnssConfiguration()`、`getExtensionGnssAssistanceInterface()`）；可空接口（`getExtensionPsds()`、`getExtensionGnssBatching()`、`getExtensionGnssGeofence()`、`getExtensionGnssNavigationMessage()`、`getExtensionMeasurementCorrections()`）在未实现的硬件上返回 null。

**源：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnss.aidl`

`IGnss` 上的关键方法：

| 方法 | 用途 |
|--------|---------|
| `setCallback(IGnssCallback)` | 注册框架回调 |
| `close()` | 拆除会话 |
| `start()` / `stop()` | 开始/停止位置输出 |
| `startSvStatus()` / `stopSvStatus()` | 开始/停止卫星状态报告 |
| `startNmea()` / `stopNmea()` | 开始/停止 NMEA 输出 |
| `setPositionMode(PositionModeOptions)` | 配置重复方式、间隔、精度、模式 |
| `injectTime(long timeMs, long timeReferenceMs, int uncertaintyMs)` | 注入 NTP 时间 |
| `injectLocation(GnssLocation)` | 注入网络位置 |
| `injectBestLocation(GnssLocation)` | 注入最佳可用位置 |
| `deleteAidingData(GnssAidingData)` | 清除星历/历书以实现冷启动 |

`setPositionMode` 接收一个 `PositionModeOptions` 数据包，而不是松散的原始类型；该数据包包含了 `mode`、`recurrence`、`minIntervalMs`、`preferredAccuracyMeters`、`preferredTimeMs` 和 `lowPowerMode`。

### 33.3.2  定位模式

```java
@Backing(type="int")
enum GnssPositionMode {
    STANDALONE = 0,   // No assistance
    MS_BASED   = 1,   // Mobile-Station-Based AGNSS
    MS_ASSISTED = 2,  // Platform recommends falling back to MS_BASED
}
```

在 MS_BASED 模式下，GNSS 芯片组从辅助服务器下载卫星轨道数据（星历、历书），以加快首次定位时间（Time-To-First-Fix, TTFF）。HAL 文档指出，`setPositionMode` 应仅传入 `MS_BASED` 或 `STANDALONE`，并建议在请求 `MS_ASSISTED` 且支持 `MS_BASED` 时，实现回退到 `MS_BASED`。

**源：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnss.aidl`（`GnssPositionMode` 枚举）。

### 33.3.3  卫星星座

Android 通过 `GnssConstellationType` 枚举支持所有主要的 GNSS 星座：

```java
enum GnssConstellationType {
    UNKNOWN  = 0,
    GPS      = 1,  // US Global Positioning System
    SBAS     = 2,  // Satellite-Based Augmentation System
    GLONASS  = 3,  // Russian GLONASS
    QZSS     = 4,  // Japanese Quasi-Zenith
    BEIDOU   = 5,  // Chinese BeiDou
    GALILEO  = 6,  // European Galileo
    IRNSS    = 7,  // Indian NavIC
}
```

**源：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/GnssConstellationType.aidl`

每个卫星定位报告通过 `GnssSvInfo` 提供每颗卫星的信息：

| 字段 | 类型 | 描述 |
|-------|------|-------------|
| `svid` | `int` | 卫星车辆 ID（取决于星座，1-63） |
| `constellation` | `GnssConstellationType` | 属于哪个 GNSS 系统 |
| `cN0Dbhz` | `float` | 天线端口的载波噪声比（0-63 dB-Hz） |
| `basebandCN0DbHz` | `float` | 基带处的 C/N0 |
| `elevationDegrees` | `float` | 相对于地平线的仰角 |
| `azimuthDegrees` | `float` | 从北向起的方位角 |
| `carrierFrequencyHz` | `long` | 载波频率（例如 L1=1575.45 MHz） |
| `svFlag` | `int` | 位掩码：是否有星历、历书、用于定位、是否有载波频率 |

### 33.3.4  GNSS 测量值

`GnssMeasurement` 数据包为执行自身位置计算（例如 PPP 或 RTK 解决方案）的应用程序提供原始 GNSS 观测值。

```mermaid
graph LR
    subgraph GnssData
        GnssClock
        GnssMeasurement1[GnssMeasurement SV1]
        GnssMeasurement2[GnssMeasurement SV2]
        GnssMeasurementN[GnssMeasurement SVn]
    end

    GnssMeasurement1 --> Fields1["svid<br>signalType<br>receivedSvTimeInNs<br>pseudorangeRateMps<br>accumulatedDeltaRangeM<br>antennaCN0DbHz<br>state"]
```

**源：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/GnssMeasurement.aidl`

关键的测量字段：

| 字段 | 描述 |
|-------|-------------|
| `svid` | 卫星车辆 ID |
| `signalType` | `GnssSignalType`（星座 + 频率 + 码类型） |
| `receivedSvTimeInNs` | 接收到的卫星帧内时间（纳秒） |
| `pseudorangeRateMps` | 伪距率（多普勒），单位 m/s |
| `accumulatedDeltaRangeM` | 载波相位累积，单位米 |
| `antennaCN0DbHz` | 天线端口的 C/N0 |
| `state` | 指示同步状态的位字段（CODE_LOCK、BIT_SYNC 等） |

测量状态是一个递进的位字段。随着接收机捕获信号，更多位被设置：

```
STATE_UNKNOWN         -> 0
STATE_CODE_LOCK       -> 1 ms ambiguity
STATE_BIT_SYNC        -> 20 ms ambiguity
STATE_SUBFRAME_SYNC   -> 6 s ambiguity
STATE_TOW_DECODED     -> full time-of-week
STATE_TOW_KNOWN       -> TOW from any source
```

### 33.3.5  辅助 GNSS (A-GNSS)

A-GNSS 通过向接收机提供轨道预测、参考时间和近似位置来缩短 TTFF。无辅助时，冷启动可能需要 30-60 秒；使用 A-GNSS，TTFF 可缩短至 5 秒以下。

AIDL 接口定义了若干辅助机制：

#### PSDS（预测卫星数据服务）

以前称为 XTRA（高通专有名称），PSDS 提供多天轨道预测文件，允许接收机无需解码广播星历即可预测卫星位置。

`IGnssPsds` 接口：

```java
interface IGnssPsds {
    void setCallback(in IGnssPsdsCallback callback);
    void injectPsdsData(in PsdsType psdsType, in byte[] psdsData);
}
```

注意参数顺序：`psdsType` 在 `psdsData` 之前。`PsdsType` 枚举基于 1 而非 0：

| 类型 | 值 | 描述 | 有效期 |
|------|-------|-------------|----------|
| `LONG_TERM` | 1 | 扩展轨道预测 | 1-14 天 |
| `NORMAL` | 2 | 标准轨道预测 | 1-3 天 |
| `REALTIME` | 3 | 实时修正 | 分钟 |

**源：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnssPsds.aidl` 和 `PsdsType.aidl`。

框架从 `gps_debug.conf` 中配置的服务器下载 PSDS 数据，并通过 `GnssNative.injectPsdsData()` 注入。

#### 通过 RIL 的 AGNSS

`IAGnss` 和 `IAGnssRil` 接口提供使用蜂窝无线电的数据平面和控制平面 A-GNSS。这用于：

1. **SUPL（安全用户平面定位）**：通过数据平面（TCP/IP）传送的定位辅助数据。
2. **控制平面**：通过蜂窝信令信道传送的辅助数据（用于 E911）。

`IAGnssRil` 接口向 HAL 提供蜂窝身份信息（小区 ID、LAC/TAC、MCC/MNC），HAL 利用这些信息从网络获取辅助数据。

#### 时间和位置注入

两种更简单的辅助形式：

1. **时间注入**：`injectTime(timeMs, timeReferenceMs, uncertaintyMs)` 提供 NTP 同步的时间，以减少搜索空间。
2. **位置注入**：`injectLocation(GnssLocation)` 或 `injectBestLocation(GnssLocation)` 提供来自小区/Wi-Fi 定位的近似位置。

```mermaid
graph TB
    subgraph "Assistance Sources"
        NTP[NTP Server]
        PSDS[PSDS Server]
        SUPL[SUPL Server]
        NLP[Network Location Provider]
    end

    subgraph "Framework"
        NTH[NetworkTimeHelper]
        PSD[GnssPsdsDownloader]
        ARIL[AGnss/AGnssRil handlers]
        GLP[GnssLocationProvider]
    end

    subgraph "GNSS HAL"
        HAL[IGnss]
    end

    NTP --> NTH --> GLP
    PSDS --> PSD --> GLP
    SUPL --> ARIL --> GLP
    NLP --> GLP
    GLP -->|injectTime| HAL
    GLP -->|injectPsdsData| HAL
    GLP -->|injectLocation| HAL
    GLP -->|injectBestLocation| HAL
```

### 33.3.6  GnssNative JNI 桥接层

框架侧 GNSS HAL 交互的入口点是 `GnssNative`，这是一个通过 JNI 绑定本地方法的 Java 类。

```mermaid
graph LR
    GnssLocationProvider -->|calls| GnssNative
    GnssManagerService -->|calls| GnssNative
    GnssNative -->|JNI| libgnss_jni.so
    libgnss_jni.so -->|Binder| IGnss_HAL[IGnss HAL Process]
```

**源：** `frameworks/base/services/core/java/com/android/server/location/gnss/hal/GnssNative.java`
（Android 17 中为 1762 行）。

`GnssNative` 定义了回调接口，组件通过注册这些接口来接收 HAL 事件：

| 回调接口 | 事件 |
|-------------------|--------|
| `BaseCallbacks` | `onHalStarted`、`onHalRestarted`、`onCapabilitiesChanged` |
| `StatusCallbacks` | `onReportStatus`、`onReportFirstFix` |
| `SvStatusCallbacks` | `onReportSvStatus(GnssStatus)` |
| `LocationCallbacks` | `onReportLocation`、`onReportLocations` |
| `NmeaCallbacks` | `onReportNmea(timestamp)` |
| `MeasurementCallbacks` | `onReportMeasurements(GnssMeasurementsEvent)` |
| `NavigationMessageCallbacks` | `onReportNavigationMessage(GnssNavigationMessage)` |
| `AntennaInfoCallbacks` | `onReportAntennaInfo(List<GnssAntennaInfo>)` |
| `GeofenceCallbacks` | 转换、状态、添加/移除/暂停/继续 |
| `AGpsCallbacks` | 数据连接请求 |
| `PsdsCallbacks` | PSDS 下载请求 |
| `TimeCallbacks` | NTP 时间注入请求 |
| `LocationRequestCallbacks` | 来自 HAL 的位置注入请求 |
| `NotificationCallbacks` | 非框架 (NFW) 位置通知 |
| `PowerStatsCallback` | 异步 `GnssPowerStats` 交付 |
| `GnssAssistanceCallbacks` | 结构化 GNSS 辅助注入请求 |

`GnssAssistanceCallbacks` 接口是框架用于 V5+ 结构化辅助 HAL 的钩子：`GnssManagerService` 实现该接口并通过 `GnssNative.setGnssAssistanceCallbacks()` 注册（§33.10.5）。

`GnssNative` 中定义的定位模式常量：

```java
public static final int GNSS_POSITION_MODE_STANDALONE  = 0;
public static final int GNSS_POSITION_MODE_MS_BASED    = 1;
public static final int GNSS_POSITION_MODE_MS_ASSISTED = 2;
```

用于 `deleteAidingData()` 的辅助数据标志：

```java
public static final int GNSS_AIDING_TYPE_EPHEMERIS    = 0x0001;
public static final int GNSS_AIDING_TYPE_ALMANAC      = 0x0002;
public static final int GNSS_AIDING_TYPE_POSITION     = 0x0004;
public static final int GNSS_AIDING_TYPE_TIME         = 0x0008;
public static final int GNSS_AIDING_TYPE_ALL          = 0xFFFF;
```

### 33.3.7  GnssLocationProvider

`GnssLocationProvider` 继承自 `AbstractLocationProvider` 并实现了来自 `GnssNative` 的十几个回调接口。它是 LMS 在 `GPS_PROVIDER` 下注册的具体提供者。

**源：** `frameworks/base/services/core/java/com/android/server/location/gnss/GnssLocationProvider.java`
（Android 17 中为 1883 行）。

#### 提供者属性

GNSS 提供者声明自身如下：

```java
private static final ProviderProperties PROPERTIES = new ProviderProperties.Builder()
    .setHasSatelliteRequirement(true)
    .setHasAltitudeSupport(true)
    .setHasSpeedSupport(true)
    .setHasBearingSupport(true)
    .setPowerUsage(POWER_USAGE_HIGH)
    .setAccuracy(ACCURACY_FINE)
    .build();
```

这告诉框架该提供者需要卫星可见性（户外使用），提供高度/速度/方向，消耗高功率，并提供精细精度。

#### 关键时序常量

```java
// Location update minimum interval
private static final long LOCATION_UPDATE_MIN_TIME_INTERVAL_MILLIS = 1000;  // 1 Hz

// Default location request duration for injected location assistance
private static final long LOCATION_UPDATE_DURATION_MILLIS = 10 * 1000;     // 10 seconds

// Emergency mode extends this by 3x
private static final int EMERGENCY_LOCATION_UPDATE_DURATION_MULTIPLIER = 3;

// No-fix timeout: stop trying after 60 seconds without a fix
private static final int NO_FIX_TIMEOUT = 60 * 1000;

// GPS polling threshold: below this interval, leave GPS on continuously;
// above it, duty-cycle the hardware.  10s is typical for hot TTFF (~5s).
private static final int GPS_POLLING_THRESHOLD_INTERVAL = 10 * 1000;

// PSDS retry with exponential backoff: 5 min initial, 4 hours maximum
private static final long RETRY_INTERVAL = 5 * 60 * 1000;
private static final long MAX_RETRY_INTERVAL = 4 * 60 * 60 * 1000;

// Maximum batching length: 1 day
private static final long MAX_BATCH_LENGTH_MS = DateUtils.DAY_IN_MILLIS;
```

#### GPS 占空循环

当请求的定位间隔超过 `GPS_POLLING_THRESHOLD_INTERVAL`（10 秒）时，`GnssLocationProvider` 进入占空循环模式：

1. **导航阶段**：GPS 硬件通电，获取定位。
2. **休眠阶段**：GPS 硬件断电（或处于低功耗模式）。
3. **唤醒闹钟**：`AlarmManager` 闹钟触发以开始下一个导航阶段。

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Navigating : setRequest active
    Navigating --> FixObtained : onReportLocation
    FixObtained --> Hibernate : fixInterval > POLLING_THRESHOLD
    FixObtained --> Navigating : fixInterval <= POLLING_THRESHOLD
    Hibernate --> Navigating : AlarmManager wakeup
    Navigating --> Idle : setRequest inactive
    Navigating --> TimedOut : NO_FIX_TIMEOUT 60s
    TimedOut --> Hibernate : retry
```

唤醒锁管理使用 `mWakeLock`（一个标记为 `*location*:GnssLocationProvider` 的 `PARTIAL_WAKE_LOCK`），以防止设备在主动导航和定位交付期间挂起。

#### 位置附加信息

每个 GNSS 定位在 `Bundle` 中都包含附加信息：

```java
class LocationExtras {
    private int mSvCount;    // Number of satellites used
    private int mMeanCn0;    // Mean C/N0 of used satellites
    private int mMaxCn0;     // Max C/N0 across all satellites
}
```

可通过 `location.getExtras().getInt("satellites")` 等访问这些信息。

关键行为：

1. **定位模式选择**：优先使用 `MS_BASED` 以获得更快的 TTFF；如果 HAL 不支持，则回退到 `STANDALONE`。
2. **PSDS 下载**：当 HAL 通过 `GnssNative.PsdsCallbacks` 请求辅助数据时，提供者使用 `GnssPsdsDownloader` 通过 HTTP 下载文件并注入。
3. **NTP 时间注入**：`NetworkTimeHelper` 获取 NTP 时间并通过 `GnssNative.injectTime()` 注入。
4. **卫星黑名单**：`GnssSatelliteBlocklistHelper` 允许运营商按星座阻止特定的 SVID。
5. **汽车挂起**：`setAutomotiveGnssSuspended()` 完全停止 GNSS 以节省停车车辆的功耗。
6. **批处理**：如果 HAL 支持，位置在芯片上分批缓存并定期刷新，避免频繁唤醒应用处理器。

#### PSDS 下载流程

```mermaid
sequenceDiagram
    participant HAL as GNSS HAL
    participant GNat as GnssNative
    participant GLP as GnssLocationProvider
    participant DL as GnssPsdsDownloader
    participant Server as PSDS Server

    HAL->>GNat: onRequestPsdsDownload(type)
    GNat->>GLP: PsdsCallbacks.onRequestPsdsDownload(type)
    GLP->>GLP: Acquire mDownloadPsdsWakeLock
    GLP->>DL: downloadPsdsData(type)
    DL->>Server: HTTP GET psds_server_url
    Server-->>DL: PSDS binary data
    DL-->>GLP: byte[] psdsData
    GLP->>GNat: injectPsdsData(psdsData, type)
    GNat->>HAL: inject PSDS
    GLP->>GLP: Release mDownloadPsdsWakeLock
```

PSDS 服务器 URL 在 `gps_debug.conf` 中配置：

```
LONGTERM_PSDS_SERVER_1=https://...
LONGTERM_PSDS_SERVER_2=https://...
NORMAL_PSDS_SERVER=https://...
REALTIME_PSDS_SERVER=https://...
```

**源：** `frameworks/base/services/core/java/com/android/server/location/gnss/gps_debug.conf`

#### 运营商配置集成

`GnssConfiguration` 按优先级顺序从多个来源加载属性：

1. `/vendor/etc/gps_debug.conf` -- 供应商特定的 GNSS 配置。
2. `/etc/gps_debug.conf` -- 系统默认值。
3. 通过 `CarrierConfigManager` 的运营商配置。

关键配置属性：

| 属性 | 描述 |
|----------|-------------|
| `SUPL_HOST` | SUPL（安全用户平面定位）服务器主机名 |
| `SUPL_PORT` | SUPL 服务器端口 |
| `SUPL_MODE` | SUPL 模式（MSA=0x02, MSB=0x01） |
| `SUPL_VER` | SUPL 协议版本 |
| `LPP_PROFILE` | LTE 定位协议配置文件 |
| `GPS_LOCK` | GPS 锁定位掩码 |
| `ES_EXTENSION_SEC` | 紧急会话扩展（最长 300 秒） |
| `NFW_PROXY_APPS` | 用于可见性控制的非框架代理应用 |
| `ENABLE_PSDS_PERIODIC_DOWNLOAD` | 定期 PSDS 更新 |

**源：** `frameworks/base/services/core/java/com/android/server/location/gnss/GnssConfiguration.java`

当 SIM 卡发生变化（订阅或运营商配置更改）时，`GnssLocationProvider` 重新加载配置以应用运营商特定的 SUPL 和 LPP 设置：

```java
private void subscriptionOrCarrierConfigChanged() {
    TelephonyManager phone = mContext.getSystemService(TelephonyManager.class);
    String mccMnc = phone.getSimOperator();
    // ... reload properties for the carrier
    mGnssConfiguration.reloadGpsProperties();
    setSuplHostPort();
    mC2KServerHost = mGnssConfiguration.getC2KHost();
    mC2KServerPort = mGnssConfiguration.getC2KPort(TCP_MIN_PORT);
}
```

#### 网络发起的位置请求

`GpsNetInitiatedHandler` 处理来自蜂窝网络的网络发起（Network-Initiated, NI）位置请求（例如用于 E911 定位）。NI 会话可以在紧急通话期间覆盖用户位置设置。

### 33.3.8  GnssManagerService

`GnssManagerService` 位于 `LocationManagerService` 和 `GnssNative` 之间。它管理所有 GNSS 特定的监听器 API：

```java
public class GnssManagerService implements GnssNative.GnssAssistanceCallbacks {
    private final GnssLocationProvider mGnssLocationProvider;
    private final GnssStatusProvider mGnssStatusProvider;
    private final GnssNmeaProvider mGnssNmeaProvider;
    private final GnssMeasurementsProvider mGnssMeasurementsProvider;
    private final GnssNavigationMessageProvider mGnssNavigationMessageProvider;
    private final GnssAntennaInfoProvider mGnssAntennaInfoProvider;
    private final IGpsGeofenceHardware mGnssGeofenceProxy;
    private final GnssMetrics mGnssMetrics;

    // Registered in onSystemReady() to serve structured-assistance requests
    private @Nullable ProxyGnssAssistanceProvider mProxyGnssAssistanceProvider = null;
}
```

`GnssManagerService` 实现了 `GnssNative.GnssAssistanceCallbacks`。在其 `onSystemReady()` 中，它绑定 `ProxyGnssAssistanceProvider`，如果存在的话，通过 `mGnssNative.setGnssAssistanceCallbacks(this)` 注册自身，以便 HAL 可以请求结构化辅助数据（§33.10.5）。

**源：** `frameworks/base/services/core/java/com/android/server/location/gnss/GnssManagerService.java`
（465 行）。

通过 `GnssManagerService` 的 GNSS 特定 API：

| API | 所需权限 |
|-----|-------------------|
| `registerGnssStatusCallback` | `ACCESS_FINE_LOCATION` |
| `registerGnssNmeaCallback` | `ACCESS_FINE_LOCATION` |
| `addGnssMeasurementsListener` | `ACCESS_FINE_LOCATION`（+ 对于相关向量需要 `LOCATION_HARDWARE`） |
| `addGnssNavigationMessageListener` | `ACCESS_FINE_LOCATION` |
| `addGnssAntennaInfoListener` | 无（天线信息不是 PII） |
| `injectGnssMeasurementCorrections` | `LOCATION_HARDWARE` + `ACCESS_FINE_LOCATION` |

### 33.3.9  GNSS 能力

HAL 通过位掩码报告其能力。框架将其封装在 `GnssCapabilities` 中：

| 能力位 | 值 | 含义 |
|---------------|-------|---------|
| `CAPABILITY_SCHEDULING` | 1 << 0 | HAL 可以调度定期定位 |
| `CAPABILITY_MSB` | 1 << 1 | 支持基于 MS 的 AGNSS |
| `CAPABILITY_MSA` | 1 << 2 | 支持 MS 辅助的 AGNSS |
| `CAPABILITY_SINGLE_SHOT` | 1 << 3 | 支持单次定位 |
| `CAPABILITY_ON_DEMAND_TIME` | 1 << 4 | 请求定期时间注入 |
| `CAPABILITY_GEOFENCING` | 1 << 5 | 硬件地理围栏 |
| `CAPABILITY_MEASUREMENTS` | 1 << 6 | 原始测量值 |
| `CAPABILITY_NAV_MESSAGES` | 1 << 7 | 导航消息 |
| `CAPABILITY_LOW_POWER_MODE` | 1 << 8 | 低功耗模式 |
| `CAPABILITY_SATELLITE_BLOCKLIST` | 1 << 9 | 卫星黑名单 |
| `CAPABILITY_MEASUREMENT_CORRECTIONS` | 1 << 10 | 测量值修正 |
| `CAPABILITY_ANTENNA_INFO` | 1 << 11 | 天线信息 |
| `CAPABILITY_CORRELATION_VECTOR` | 1 << 12 | 相关向量 |
| `CAPABILITY_SATELLITE_PVT` | 1 << 13 | 卫星 PVT 数据 |
| `CAPABILITY_MEASUREMENT_CORRECTIONS_FOR_DRIVING` | 1 << 14 | 驾驶修正 |
| `CAPABILITY_ACCUMULATED_DELTA_RANGE` | 1 << 15 | ADR（载波相位） |
| `CAPABILITY_ENGINE_RESTART_AFTER_POWER_MODE_CHANGE` | 1 << 16 | 电源模式更改后引擎重启（V7 新增） |

**源：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnssCallback.aidl`

位 16，`CAPABILITY_ENGINE_RESTART_AFTER_POWER_MODE_CHANGE`，是 Android 17 GNSS HAL（V7）新增的能力。它告知框架引擎在其电源模式更改时会重启，框架通过 `GnssCapabilities.hasGnssEngineRestartAfterPowerModeChange()` 暴露此信息（受 `gnss_capability_restart_engine_after_power_mode_change` 标志控制）。

当能力发生变化时，`GnssManagerService` 向所有已注册的接收者广播 `ACTION_GNSS_CAPABILITIES_CHANGED`。

### 33.3.10  GNSS 信号类型

`GnssSignalType` 数据包将星座、载波频率和码类型组合成一个结构。HAL 在初始化时通过 `gnssSetSignalTypeCapabilitiesCb()` 报告其支持的信号类型，使框架能够了解接收机的多频能力（例如 L1 + L5 双频 GPS）。

常见的信号类型：

| 星座 | 信号 | 频率 | 码 | 用途 |
|--------------|--------|-----------|------|-----|
| GPS | L1 C/A | 1575.42 MHz | C | 传统民用 |
| GPS | L1C | 1575.42 MHz | L1C | 现代化民用 |
| GPS | L5 | 1176.45 MHz | L5Q | 高精度 |
| Galileo | E1 | 1575.42 MHz | E1B/E1C | 主要民用 |
| Galileo | E5a | 1176.45 MHz | E5aQ | 高精度 |
| GLONASS | L1 OF | ~1602 MHz | L1OF | 传统民用 |
| BeiDou | B1I | 1561.098 MHz | B1I | 民用 |
| BeiDou | B1C | 1575.42 MHz | B1C | 现代化 |
| QZSS | L1 C/A | 1575.42 MHz | C | 日本区域 |
| IRNSS | L5 | 1176.45 MHz | L5C | 印度区域 |

多频接收机（L1 + L5 或类似）通过电离层延迟修正提供显著的精度提升，因为电离层对不同频率的影响不同。双频组合可以完全消除电离层误差项。

`GnssSignalType.codeType` 是一个单字母字符串，来自 HAL 的 `CODE_TYPE_*` 常量（`"A"`、`"B"`、`"C"`、... `"Z"`，加上 `CODE_TYPE_UNKNOWN`）。其中几个码类型字符串记录了 NavIC L1 的使用（数据、导频以及数据+导频），反映了 Android 17 通过新 `gnss_api_navic_l1` 标志在 SDK 层面暴露的 NavIC（IRNSS）L1 信号支持（它在现有的 `TYPE_IRN_L5` 旁边添加了 `GnssNavigationMessage.TYPE_IRN_L1 = 0x0703`）。

### 33.3.11  GNSS 功耗统计

`IGnssPowerIndication` 接口报告功耗指标：

```java
interface IGnssPowerIndication {
    void setCallback(IGnssPowerIndicationCallback callback);
    void requestGnssPowerStats();
}
```

`GnssPowerStats` 包括：

| 指标 | 描述 |
|--------|-------------|
| `elapsedRealtime` | 报告的时间戳 |
| `totalEnergyMilliJoule` | 自启动以来消耗的总能量 |
| `singlebandTrackingModeEnergyMilliJoule` | 单频跟踪模式下的能量 |
| `multibandTrackingModeEnergyMilliJoule` | 多频跟踪模式下的能量 |
| `singlebandAcquisitionModeEnergyMilliJoule` | 单频捕获模式下的能量 |
| `multibandAcquisitionModeEnergyMilliJoule` | 多频捕获模式下的能量 |
| `otherModesEnergyMilliJoule` | 其他模式（按信号类型）下的能量 |

这些统计数据被 `GnssMetrics` 用于系统健康监控，并可通过以下方式访问：

```bash
adb shell dumpsys location
```

### 33.3.12  GNSS 调试接口

`IGnssDebug` 接口提供关于 GNSS 引擎内部状态的调试信息。这包括：

- 当前卫星星历数据
- 时间模型信息
- 位置估计
- 卫星健康信息

该接口主要用于通过 VTS（供应商测试套件）测试进行 GNSS HAL 一致性测试。

---
## 33.4  融合位置提供器（Fused Location Provider）

### 33.4.1  概述

融合位置提供器（Fused Location Provider，FLP）将来自全球导航卫星系统（GNSS）、无线网络（Wi-Fi）、蜂窝基站、气压传感器和惯性测量单元（IMU）的信号整合为单一、优化后的位置估算。在通过 Google 认证的设备上，此功能由 Google 移动服务（Google Play Services，GMS）实现；在 AOSP 中，它是一个可插拔的绑定服务（pluggable bound service）。

### 33.4.2  LMS 如何绑定 FLP

```java
ProxyLocationProvider fusedProvider = ProxyLocationProvider.create(
        mContext,
        FUSED_PROVIDER,
        ACTION_FUSED_PROVIDER,
        com.android.internal.R.bool.config_enableFusedLocationOverlay,
        com.android.internal.R.string.config_fusedLocationProviderPackageName,
        com.android.internal.R.bool.config_fusedLocationOverlayUnstableFallback);
```

`ProxyLocationProvider` 通过意图动作（intent action）`com.android.location.service.FusedProvider` 发现该服务。框架要求存在一个支持直接启动（direct-boot-aware）的融合提供器：

```java
Preconditions.checkState(!mContext.getPackageManager()
    .queryIntentServicesAsUser(
        new Intent(ACTION_FUSED_PROVIDER),
        MATCH_DIRECT_BOOT_AWARE | MATCH_SYSTEM_ONLY,
        UserHandle.USER_SYSTEM).isEmpty(),
    "Unable to find a direct boot aware fused location provider");
```

### 33.4.3  ProxyLocationProvider 绑定过程

`ProxyLocationProvider` 类处理绑定到外部位置提供器服务的复杂性。它使用 `ServiceWatcher` 来：

1. 发现最佳匹配的服务（仅系统服务、最高版本）。
2. 使用适当的标志绑定到该服务。
3. 如果服务崩溃或更新，自动重新绑定。
4. 通过 Binder 接口编组 `ProviderRequest` 对象。

绑定顺序：

```mermaid
sequenceDiagram
    participant LMS as LocationManagerService
    participant PLP as ProxyLocationProvider
    participant SW as ServiceWatcher
    participant FLP_Svc as FLP Service

    LMS->>PLP: create(context, FUSED_PROVIDER, ACTION_FUSED_PROVIDER, ...)
    PLP->>SW: ServiceWatcher.create(...)
    SW->>SW: queryIntentServices(ACTION_FUSED_PROVIDER)
    SW->>FLP_Svc: bindService()
    FLP_Svc-->>SW: onServiceConnected(binder)
    SW-->>PLP: onBind(binder)
    PLP->>PLP: setAllowed(true)
    Note over PLP: Provider is now operational
    LMS->>PLP: onSetRequest(ProviderRequest)
    PLP->>FLP_Svc: IPC setRequest(...)
    FLP_Svc-->>PLP: reportLocation(LocationResult)
```

当服务意外断开时，`ServiceWatcher` 会自动尝试重新绑定。在断开期间，该提供器报告自身为不允许状态（not-allowed），并且 `LocationProviderManager` 停止向已注册的客户端分发更新。

### 33.4.4  FLP 架构

```mermaid
graph TB
    subgraph "FLP Service Process"
        FLP[FusedLocationProvider]
        SF[Sensor Fusion Engine]
        WF[Wi-Fi Scanner]
        CL[Cell-ID Locator]
        BA[Barometer/Altimeter]
        IMU[IMU Dead Reckoning]
    end

    subgraph "system_server"
        LPM_F[LocationProviderManager fused]
    end

    subgraph "HAL"
        GNSS[GNSS Provider]
        WIFI[Wi-Fi HAL]
        CELL[Telephony]
        SENSORS[Sensor HAL]
    end

    LPM_F -->|ProviderRequest| FLP
    FLP --> SF
    SF --> WF --> WIFI
    SF --> CL --> CELL
    SF --> BA --> SENSORS
    SF --> IMU --> SENSORS
    GNSS -.->|passive| SF

    FLP -->|LocationResult| LPM_F
```

### 33.4.5  功耗效率

FLP 会动态选择满足合并请求要求的最便宜的定位源。对于低精度、长间隔的请求（例如，天气应用每 30 分钟请求一次更新），FLP 可能完全依赖蜂窝基站定位，而不激活 GNSS 或 Wi-Fi 扫描。对于导航应用请求每秒更新一次的情况，它会启用包括 GNSS 在内的完整传感器套件。

### 33.4.6  FLP 请求优先级

`LocationRequest` API 暴露了一个 `quality` 参数，FLP 会使用该参数：

| 质量等级 | 常量 | 行为 |
|---------|----------|----------|
| 高精度 | `QUALITY_HIGH_ACCURACY` | GNSS + Wi-Fi + 蜂窝 |
| 平衡 | `QUALITY_BALANCED_POWER_ACCURACY` | Wi-Fi + 蜂窝 |
| 低功耗 | `QUALITY_LOW_POWER` | 仅蜂窝 |
| 被动 | `QUALITY_LOW_POWER` + 被动 | 无主动扫描 |

### 33.4.7  静止节流（Stationary Throttling）

当设备静止时（通过加速度计检测），`StationaryThrottlingLocationProvider` 封装器会降低有效定位更新率。这是一种功耗优化措施，FLP 配合其工作。

**源代码：** `frameworks/base/services/core/java/com/android/server/location/provider/StationaryThrottlingLocationProvider.java`

静止检测使用 `DeviceStationaryHelper`，该助手通过加速度计监测持续静止状态。当设备静止时：

1. 合并请求的间隔增大。
2. 向底层提供器请求的定位更新减少。
3. 电池消耗显著下降。

该特性由以下配置控制：

```java
Settings.Global.LOCATION_ENABLE_STATIONARY_THROTTLE
```

在手机上默认启用（1），但在 Wear OS 设备上默认禁用（0），因为其较小的外形使静止检测不可靠。

如第 33.2.3 节所述，在 Android 17 中，门控逻辑已简化：旧的 `Flags.disableStationaryThrottling()` 标志已移除，并且 `StationaryThrottlingLocationProvider` 封装器现在仅应用于 **GPS 提供器**，且仅在 `Flags.keepGnssStationaryThrottling()` 开启且上述设置启用时生效。因此，融合提供器不再被节流装饰器包裹；希望实现静止节流的 FLP 实现现在在其内部完成。

### 33.4.8  海拔转换

Android 提供了一个 `AltitudeConverter`（位于 `android.location.altitude`），该转换器使用大地水准面模型（geoid model）将 GPS 椭球高（WGS84）转换为平均海平面（MSL）海拔。大地水准面高度来自打包的 S2 单元地图（`MapParamsProto`，由 `S2CellIdUtils` 索引），而非来自硬件抽象层（HAL）。同一转换器已集成到 `LocationProviderManager` 中的位置分发管道中，因此读取 `Location.getMslAltitudeMeters()` 的应用会获得填充后的值。

该转换很重要，因为 GPS 接收器原生报告的是相对于 WGS84 椭球的高度，在某些地点可能与实际海平面高程相差高达 100 米。向用户显示高程的应用需要 MSL 海拔才能获得有意义的结果。

`AltitudeService` 是系统服务端对应组件。它是一个 `IAltitudeService.Stub`（由 `SystemServer` 中的 `AltitudeService.Lifecycle` 发布），暴露了 `addMslAltitudeToLocation()` 和 `getGeoidHeight()` 方法，以便 **供应商 HAL 客户端** 可以请求相同框架端的大地水准面转换；这两个方法都委托给 `AltitudeConverter`。方向是框架 *向供应商提供* 转换服务，而非框架从 HAL 读取大地水准面高度。在 Android 17 中定义了一个 `geoid_heights_via_altitude_hal` 标志，用于通过海拔 HAL 提供大地水准面高度，但该标志尚未连接到服务中。

**源代码：** `frameworks/base/services/core/java/com/android/server/location/altitude/AltitudeService.java`
## 33.5  网络位置提供者（Network Location Provider）

### 33.5.1  概述

网络位置提供者（Network Location Provider，NLP）利用基站和 Wi-Fi 接入点数据库来确定位置。与 FLP 类似，它是一个通过 Intent 动作发现并绑定的服务：

```java
ProxyLocationProvider networkProvider = ProxyLocationProvider.create(
    mContext,
    NETWORK_PROVIDER,
    ACTION_NETWORK_PROVIDER,
    com.android.internal.R.bool.config_enableNetworkLocationOverlay,
    com.android.internal.R.string.config_networkLocationProviderPackageName);
```

**来源：**`frameworks/base/services/core/java/com/android/server/location/LocationManagerService.java`，
`onSystemThirdPartyAppsCanStart()` 第 498–510 行。

### 33.5.2  NLP 与 FLP 对比

| 方面           | 网络提供者（Network Provider） | 融合提供者（Fused Provider） |
|----------------|-------------------------------|------------------------------|
| Intent 动作    | `ACTION_NETWORK_PROVIDER`     | `ACTION_FUSED_PROVIDER`      |
| 使用 GNSS      | 否                           | 是                           |
| 典型精度       | 20–200 米                    | 3–50 米                      |
| 功耗           | 低                           | 可变                         |
| 主要使用场景   | 为 COARSE 权限应用提供粗略位置 | 提供最佳可用位置             |

### 33.5.3  基站定位

NLP 使用 `TelephonyManager` 获取当前的 `CellInfo` 列表，其中包含小区标识（MCC、MNC、LAC/TAC、CID）。这些信息会与数据库（本地或服务器端）进行匹配，从而获得近似位置。

### 33.5.4  Wi-Fi 定位

NLP 触发 Wi-Fi 扫描并收集 BSSID/RSSI 对。将这些数据与 Wi-Fi 指纹数据库进行匹配，以三角测量出位置。在城市环境中，通常可实现 10–50 米的精度。

### 33.5.5  ProxyLocationProvider

`ProxyLocationProvider` 继承自 `AbstractLocationProvider`，并使用 `ServiceWatcher` 绑定到外部服务。它负责将 `ProviderRequest` 对象封送（marshal）给绑定的服务，并接收 `LocationResult` 回调。

**来源：**`frameworks/base/services/core/java/com/android/server/location/provider/proxy/ProxyLocationProvider.java`

### 33.5.6  ServiceWatcher 架构

NLP 和 FLP 都使用相同的 `ServiceWatcher` 基础设施进行服务发现与绑定。`ServiceWatcher` 提供以下功能：

1. **基于 Intent 的发现**：查找匹配特定动作的服务。
2. **覆盖（Overlay）支持**：配置资源 `config_enableNetworkLocationOverlay` 和 `config_networkLocationProviderPackageName` 允许 OEM 覆盖默认提供者包。
3. **版本选择**：当有多个服务匹配时，选择版本最高的。
4. **当前用户绑定**：服务在当前用户的上下文中绑定。
5. **自动重连**：如果服务异常终止，`ServiceWatcher` 会自动重新绑定。

### 33.5.7  MockableLocationProvider

每个真实的提供者都被包装在一个 `MockableLocationProvider` 中，该包装允许无缝注入模拟位置用于测试。当调用 `setMockProvider()` 时，`MockableLocationProvider` 会将所有请求重定向到 `MockLocationProvider` 而非真实提供者。

```mermaid
graph LR
    LPM[LocationProviderManager] --> MLP[MockableLocationProvider]
    MLP -->|normal| RP["RealProvider<br>ProxyLocationProvider"]
    MLP -->|mock mode| MP[MockLocationProvider]
```

这种架构意味着模拟位置会经过与真实位置完全相同的数据传递管道——同样的权限检查、同样的小数位调整（fudging）、同样的间隔强制。

### 33.5.8  人口密度提供者（Population Density Provider）

Android 14 引入了 `ProxyPopulationDensityProvider`，通过以下方式绑定：

```java
setProxyPopulationDensityProvider(
        ProxyPopulationDensityProvider.createAndRegister(mContext));
```

该提供者提供人口密度数据，供 `LocationFudgerCache` 使用，以实现基于密度（density-based）的粗略位置小数位调整。在人口密度高的区域（城市），调整单元格较小，使得粗略位置应用仍具有合理的实用性。在农村地区，单元格较大，以提供更强的隐私保障。

在 Android 17 中，绑定是无条件的。曾经用于控制该功能的 `population_density_provider` 和 `density_based_coarse_locations` 标记已被清理，因此唯一的检查是设备是否提供了人口密度提供者服务：如果 `createAndRegister()` 返回非空，则 LMS 在其上安装 `LocationFudgerCache` 并运行密度算法；否则回退到传统的网格（§33.2.13）。LMS 还会记录 `POPULATION_DENSITY_PROVIDER_LOADING_REPORTED` 及其加载时间。

**来源：**`frameworks/base/services/core/java/com/android/server/location/provider/proxy/ProxyPopulationDensityProvider.java`

---
## 33.6  地理围栏（Geofencing）

地理围栏（Geofencing）允许应用程序定义地理区域，并在设备进入或离开这些区域时接收通知。Android 支持两层地理围栏：基于软件（位于 `GeofenceManager` 中）和硬件加速（通过 GNSS HAL）。

### 33.6.1  软件地理围栏——GeofenceManager

**源代码：** `frameworks/base/services/core/java/com/android/server/location/geofence/GeofenceManager.java`

`GeofenceManager` 继承自 `ListenerMultiplexer` 并实现了 `LocationListener`。它使用融合提供程序（fused provider）监控地理围栏：

```java
@Override
protected boolean registerWithService(LocationRequest locationRequest,
        Collection<GeofenceRegistration> registrations) {
    getLocationManager().requestLocationUpdates(
        FUSED_PROVIDER, locationRequest, FgThread.getExecutor(), this);
    return true;
}
```

#### 关键常量

```java
private static final int MAX_SPEED_M_S = 100;          // 360 km/hr
private static final long MAX_LOCATION_AGE_MS = 5 * 60 * 1000L;  // 5 minutes
private static final long MAX_LOCATION_INTERVAL_MS = 2 * 60 * 60 * 1000;  // 2 hours
```

#### 自适应轮询间隔

轮询间隔是根据设备与最近地理围栏边界的距离动态计算的：

```java
intervalMs = Math.min(MAX_LOCATION_INTERVAL_MS,
    Math.max(
        settingsHelper.getBackgroundThrottleProximityAlertIntervalMs(),
        minFenceDistanceM * 1000 / MAX_SPEED_M_S));
```

当设备远离任何地理围栏时，间隔较长（最多 2 小时）。当设备接近边界时，间隔减小以确保及时检测。

#### 地理围栏状态机

```mermaid
stateDiagram-v2
    [*] --> UNKNOWN : registered
    UNKNOWN --> INSIDE : distance <= radius
    UNKNOWN --> OUTSIDE : distance > radius
    INSIDE --> OUTSIDE : distance > radius
    OUTSIDE --> INSIDE : distance <= radius
    INSIDE --> [*] : expired/removed
    OUTSIDE --> [*] : expired/removed
```

当从 UNKNOWN/OUTSIDE 转换到 INSIDE 时，会触发一个 `PendingIntent`，其 `KEY_PROXIMITY_ENTERING = true`。当从 INSIDE 转换到 OUTSIDE 时，该 intent 触发时 `KEY_PROXIMITY_ENTERING = false`。

### 33.6.2  GeofenceRegistration（地理围栏注册）

每个地理围栏注册跟踪：

```java
class GeofenceRegistration extends PendingIntentListenerRegistration {
    private final Geofence mGeofence;
    private final CallerIdentity mIdentity;
    private final Location mCenter;
    private final PowerManager.WakeLock mWakeLock;
    private int mGeofenceState;  // UNKNOWN, INSIDE, OUTSIDE
    private boolean mPermitted;
}
```

`mWakeLock` 确保设备保持唤醒足够长的时间以传递转换通知。它会在 `WAKELOCK_TIMEOUT_MS`（30 秒）后自动释放。

### 33.6.3  硬件地理围栏——GeofenceProxy

**源代码：** `frameworks/base/services/core/java/com/android/server/location/geofence/GeofenceProxy.java`

`GeofenceProxy` 是框架与硬件地理围栏服务之间的桥梁。它绑定到：

1. 一个 `GeofenceProvider` 服务（`com.android.location.service.GeofenceProvider` 动作）。
2. `GeofenceHardwareService` 系统服务。

```mermaid
graph TB
    LMS[LocationManagerService] --> GP[GeofenceProxy]
    GP --> GFP[GeofenceProvider Service]
    GP --> GHS[GeofenceHardwareService]
    GHS --> GHI[GeofenceHardwareImpl]
    GHI --> GGP["GnssGeofenceProxy<br>IGpsGeofenceHardware"]
    GGP --> GnssNative
    GnssNative --> IGnssGeofence[IGnssGeofence HAL]
```

### 33.6.4  IGnssGeofence HAL 接口

**源代码：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnssGeofence.aidl`

硬件地理围栏 HAL 支持直接在 GNSS 芯片组上定义圆形地理围栏：

```java
interface IGnssGeofence {
    void setCallback(in IGnssGeofenceCallback callback);
    void addGeofence(int geofenceId, double lat, double lng,
                     double radiusM, int lastTransition,
                     int monitorTransitions,
                     int notificationResponsivenessMs,
                     int unknownTimerMs);
    void pauseGeofence(int geofenceId);
    void resumeGeofence(int geofenceId, int monitorTransitions);
    void removeGeofence(int geofenceId);
}
```

硬件地理围栏的能效显著高于软件地理围栏，因为应用处理器可以在 GNSS 芯片组自主监控边界时保持深度睡眠。

### 33.6.5  GnssGeofenceHalModule

`GnssManagerService` 中的内部类 `GnssGeofenceHalModule` 接收 HAL 地理围栏回调，并将其转换为对 `GeofenceHardwareImpl` 的调用：

```java
@Override
public void onReportGeofenceTransition(int geofenceId, Location location,
        @GeofenceTransition int transition, long timestamp) {
    FgThread.getHandler().post(() ->
        getGeofenceHardware().reportGeofenceTransition(
            geofenceId, location, transition, timestamp,
            GeofenceHardware.MONITORING_TYPE_GPS_HARDWARE,
            FusedBatchOptions.SourceTechnologies.GNSS));
}
```

地理围栏状态转换：

| HAL 状态 | 框架状态 |
|-----------|-----------------|
| `GEOFENCE_STATUS_OPERATION_SUCCESS` | `GEOFENCE_SUCCESS` |
| `GEOFENCE_STATUS_ERROR_GENERIC` | `GEOFENCE_FAILURE` |
| `GEOFENCE_STATUS_ERROR_ID_EXISTS` | `GEOFENCE_ERROR_ID_EXISTS` |
| `GEOFENCE_STATUS_ERROR_TOO_MANY_GEOFENCES` | `GEOFENCE_ERROR_TOO_MANY_GEOFENCES` |
| `GEOFENCE_STATUS_ERROR_ID_UNKNOWN` | `GEOFENCE_ERROR_ID_UNKNOWN` |

---
## 33.7 地理编码（Geocoding）

地理编码在人类可读的地址和地理坐标之间进行转换。Android 通过 `Geocoder` 类提供正向地理编码（地址转经纬度）和反向地理编码（经纬度转地址）两种功能。

### 33.7.1 客户端 API（Client API）

```java
Geocoder geocoder = new Geocoder(context, Locale.getDefault());

// Reverse geocode (non-blocking; preferred form)
geocoder.getFromLocation(lat, lng, maxResults, addresses -> { /* ... */ });

// Forward geocode (non-blocking; preferred form)
geocoder.getFromLocationName("1600 Amphitheatre Pkwy", 1,
        addresses -> { /* ... */ });
```

阻塞式的 `getFromLocation(lat, lng, maxResults)` 和 `getFromLocationName(name, maxResults)` 重载仍然存在，但已弃用，推荐使用采用 `GeocodeListener` 回调形式的重载，这些回调可避免在请求通过 Binder 到达地理编码提供者期间阻塞调用线程。在内部，已弃用的重载会调用监听器变体，并在 `SynchronousGeocoder` 上等待。

**来源：** `frameworks/base/location/java/android/location/Geocoder.java`

### 33.7.2 服务端实现（Server-Side Implementation）

`Geocoder` 类将请求委托给 `ILocationManager.reverseGeocode()` 和 `ILocationManager.forwardGeocode()`，这些方法再传递至 `ProxyGeocodeProvider`：

```mermaid
sequenceDiagram
    participant App
    participant Geocoder
    participant LMS as LocationManagerService
    participant PGP as ProxyGeocodeProvider
    participant GMS as Geocode Service

    App->>Geocoder: getFromLocation(lat, lng, max)
    Geocoder->>LMS: reverseGeocode(ReverseGeocodeRequest, IGeocodeCallback)
    LMS->>PGP: reverseGeocode(request, callback)
    PGP->>GMS: IPC to bound service
    GMS-->>PGP: List<Address>
    PGP-->>LMS: IGeocodeCallback.onResult()
    LMS-->>Geocoder: results
    Geocoder-->>App: List<Address>
```

**来源：** `frameworks/base/services/core/java/com/android/server/location/provider/proxy/ProxyGeocodeProvider.java`

`ProxyGeocodeProvider` 通过 `ServiceWatcher` 在动作 `GeocodeProviderBase.ACTION_GEOCODE_PROVIDER` 上发现其后台服务。`ForwardGeocodeRequest` / `ReverseGeocodeRequest` 的可打包类以及 `GeocodeProviderBase` 基类（位于 `android.location.provider` 中）是由 Android 17 的 `new_geocoder` 标志控制的现代、结构化的地理编码提供者 SDK 接口。请注意，此标志控制的是提供者端类；客户端 `Geocoder` 的 `GeocodeListener` 重载（第 33.7.1 节）不依赖于此标志即可使用。

### 33.7.3 可用性（Availability）

`Geocoder.isPresent()` 仅在地理编码提供者服务已绑定时返回 `true`。在不带 GMS 的 AOSP 上，此方法可能返回 `false`，此时地理编码调用将优雅地失败。

LMS（位置管理服务）检查可用性：

```java
@Override
public boolean isGeocodeAvailable() {
    return mGeocodeProvider != null;
}
```

### 33.7.4 正向地理编码流程（Forward Geocode Flow）

正向地理编码（地址转坐标）遵循类似的路径：

```java
@Override
public void forwardGeocode(ForwardGeocodeRequest request, IGeocodeCallback callback) {
    CallerIdentity identity = CallerIdentity.fromBinder(
        mContext, request.getCallingPackage(), request.getCallingAttributionTag());
    Preconditions.checkArgument(identity.getUid() == request.getCallingUid());

    if (mGeocodeProvider != null) {
        mGeocodeProvider.forwardGeocode(request, callback);
    } else {
        try {
            callback.onError(null);
        } catch (RemoteException e) {
            // ignore
        }
    }
}
```

`ForwardGeocodeRequest` 包含以下字段：

| 字段 | 描述 |
|-------|-------------|
| `locationName` | 要进行地理编码的地址字符串 |
| `maxResults` | 返回的最大结果数 |
| `lowerLeftLatitude/Longitude` | 可选的边界框左下角 |
| `upperRightLatitude/Longitude` | 可选的边界框右上角 |
| `locale` | 响应使用的区域设置 |
| `callingPackage` | 请求地理编码的软件包 |
| `callingUid` | 请求者的 UID |

边界框允许应用程序将结果偏向某个地理区域，从而提高模糊地址查询的相关性。

### 33.7.5 地理编码错误处理（Geocode Error Handling）

`IGeocodeCallback` 接口报告结果或错误：

```java
interface IGeocodeCallback {
    void onResults(String errorMessage, in List<Address> addresses);
    void onError(String errorMessage);
}
```

当地理编码提供者不可用（`mGeocodeProvider == null`）时，会调用 `onError(null)`。客户端 `Geocoder` 类将此转换为 `IOException` 抛给应用程序。

常见的失败场景：

- 未绑定地理编码提供者（不带 GMS 的 AOSP）
- 网络不可用（服务端地理编码）
- 无效的地址查询
- 提供者服务崩溃

### 33.7.6 地址对象（The Address Object）

`Address` 类包含以下字段：

| 字段 | 描述 |
|-------|-------------|
| `latitude`, `longitude` | 地理坐标 |
| `featureName` | 地点名称 |
| `thoroughfare` | 街道名称 |
| `subThoroughfare` | 街道号码 |
| `locality` | 城市名称 |
| `adminArea` | 州/省 |
| `postalCode` | 邮政编码 |
| `countryCode` | ISO 国家代码 |
| `countryName` | 完整国家名称 |
| `locale` | 响应的区域设置 |

---
## 33.8  位置权限（Location Permissions）

Android 的位置权限模型是平台中最精细的之一。它区分了四个维度：精度（精细 vs 粗略）、时效性（前台 vs 后台）、紧急性（正常 vs 紧急）以及绕过（覆盖设置的系统组件）。

### 33.8.1  权限层次结构（Permission Hierarchy）

```mermaid
graph TB
    NONE[No Permission]
    COARSE[ACCESS_COARSE_LOCATION]
    FINE[ACCESS_FINE_LOCATION]
    BG[ACCESS_BACKGROUND_LOCATION]
    HW[LOCATION_HARDWARE]
    BYPASS[LOCATION_BYPASS]

    NONE -->|grants| COARSE
    COARSE -->|grants| FINE
    FINE -->|adds| BG
    FINE -->|adds| HW
    HW -->|adds| BYPASS
```

### 33.8.2  LocationPermissions 工具类（Utility）

**源代码：**`frameworks/base/services/core/java/com/android/server/location/LocationPermissions.java`

`LocationPermissions` 类定义了三个权限级别：

```java
public static final int PERMISSION_NONE   = 0;
public static final int PERMISSION_COARSE = 1;
public static final int PERMISSION_FINE   = 2;
```

`getPermissionLevel()` 方法按递减顺序检查权限：

```java
public static int getPermissionLevel(Context context, int uid, int pid) {
    if (context.checkPermission(ACCESS_FINE_LOCATION, pid, uid) == GRANTED) {
        return PERMISSION_FINE;
    }
    if (context.checkPermission(ACCESS_COARSE_LOCATION, pid, uid) == GRANTED) {
        return PERMISSION_COARSE;
    }
    return PERMISSION_NONE;
}
```

### 33.8.3  精细位置（Fine） vs. 粗略位置（Coarse）

| 方面        | 精细（Fine）                         | 粗略（Coarse）                       |
|-----------|-----------------------------------|-----------------------------------|
| 权限        | `ACCESS_FINE_LOCATION`            | `ACCESS_COARSE_LOCATION`          |
| 精度        | 精确的 GPS 坐标                     | 模糊化到约 2 公里网格（默认）            |
| 提供方访问    | 所有提供方                          | 所有提供方（结果被模糊化）               |
| GNSS 原始数据 | 是                                | 否                                |

当应用仅持有 `ACCESS_COARSE_LOCATION` 时，`LocationProviderManager` 会应用 `LocationFudger` 来混淆精确位置。模糊化过程将坐标捕获到一个网格中，单元格宽度默认为 2 公里（`DEFAULT_COARSE_LOCATION_ACCURACY_M`，下限为 200 米），并添加一个缓慢漂移的随机偏移量，使得模糊后的位置在小范围移动时保持稳定（§33.2.13）。

自 Android 14 起，提供了基于人口密度的模糊化模式。`ProxyPopulationDensityProvider` 提供密度数据，`LocationFudgerCache` 根据密度选择 S2 单元格的粗化级别——在农村区域使用较大的单元格，在密集城市区域使用较小的单元格。截至 Android 17，该模式不再受标志控制（`density_based_coarse_locations` 和 `population_density_provider` 已被清理）；只要存在人口密度提供方，就会运行。

### 33.8.4  后台位置（Background Location）

从 Android 10（API 29）开始，`ACCESS_BACKGROUND_LOCATION` 是一个单独的权限。应用必须持有该权限才能在前台之外接收位置更新。此权限在运行时权限对话框中作为单独步骤授予。

后台节流机制通过 `SettingsHelper` 实现：

```java
mInjector.getSettingsHelper().getBackgroundThrottlePackageWhitelist()
```

系统豁免包（白名单）不受后台节流限制。

### 33.8.5  位置绕过（Location Bypass）

系统组件（例如紧急拨号器、汽车位置服务）即使当用户禁用了位置设置，也可能需要位置信息。`LOCATION_BYPASS` 权限授予了此能力：

```java
public static void enforceBypassPermission(Context context, int uid, int pid) {
    if (context.checkPermission(LOCATION_BYPASS, pid, uid) == GRANTED) {
        return;
    }
    throw new SecurityException(...);
}
```

在 Android 17 中，此强制执行是一个单纯的权限检查，没有标志门控；`location_bypass` 标志（仍在 `location.aconfig` 中定义）在运行时不再被查阅，旧的 `enable_location_bypass` 标志已被移除。一个单独的 `READ_LOCATION_BYPASS_ALLOWLIST` 权限现在保护对绕过白名单的读取（`LocationPermissions.enforceReadLocationBypassAllowlist*`）。

**源代码：**`frameworks/base/services/core/java/com/android/server/location/LocationPermissions.java`

绕过机制还扩展到汽车设备上的 ADAS（高级驾驶辅助系统），即使位置被禁用，也能访问 GPS：

```java
if (request.isAdasGnssBypass()) {
    if (!mContext.getPackageManager().hasSystemFeature(FEATURE_AUTOMOTIVE)) {
        throw new IllegalArgumentException(
            "adas gnss bypass requests are only allowed on automotive devices");
    }
}
```

### 33.8.6  AppOps 集成（AppOps Integration）

除了运行时权限之外，位置访问还受到 AppOps 的进一步门控。`AppOpsHelper` 跟踪 `OP_FINE_LOCATION` 和 `OP_COARSE_LOCATION` 操作，允许用户通过设置撤销特定应用的位置访问权限，而无需完全移除权限。

### 33.8.7  紧急位置（Emergency Location）

在紧急呼叫（例如 E911）期间，Android 会放宽位置限制。`EmergencyHelper` 跟踪紧急状态，LMS 通过以下方式检查它：

```java
mInjector.getEmergencyHelper().isInEmergency(Long.MIN_VALUE)
```

GNSS HAL 回调以框架的 `LocationRequestCallbacks` 上的 `onRequestLocation(independentFromGnss, isUserEmergency)` 形式呈现，将紧急标志从硬件层向下传播。

Android 17 通过几个标志加强了紧急状态与 AppOps 限制的交互方式：`fix_app_ops_restriction_for_emergency_mode` 在紧急状态转换时刷新 AppOps 限制（因此仅在紧急模式下排除忽略设置的白名单），`cache_emergency_callback_mode` 缓存紧急回调模式的广播值以避免在热路径上查询 `TelephonyManager`，`check_bypass_permission_before_emergency_mode` 优先检查绕过权限以跳过不必要的 IPC。

### 33.8.8  权限执行流程（Permission Enforcement Flow）

```mermaid
graph TB
    App[App calls requestLocationUpdates]
    PI[CallerIdentity.fromBinder]
    PL[getPermissionLevel uid pid]
    CHECK{permLevel >= COARSE?}
    DENY[SecurityException]
    VALIDATE[validateLocationRequest]
    LPM[LocationProviderManager]
    FUDGE{permLevel == COARSE?}
    EXACT[Deliver exact location]
    COARSE_LOC[Apply LocationFudger]

    App --> PI --> PL --> CHECK
    CHECK -->|No| DENY
    CHECK -->|Yes| VALIDATE --> LPM
    LPM --> FUDGE
    FUDGE -->|No| EXACT
    FUDGE -->|Yes| COARSE_LOC
```

### 33.8.9  前台服务要求（Foreground Service Requirement）

从 Android 12 开始，需要持续后台位置的应用必须使用类型为 `location` 的前台服务。LMS 跟踪前台服务 API 的使用：

```java
ActivityManagerInternal managerInternal =
    LocalServices.getService(ActivityManagerInternal.class);
if (managerInternal != null) {
    managerInternal.logFgsApiBegin(
        ActivityManager.FOREGROUND_SERVICE_API_TYPE_LOCATION,
        Binder.getCallingUid(), Binder.getCallingPid());
}
```

当监听器被注销时，会调用相应的 `logFgsApiEnd()`。此跟踪使系统能够向用户显示哪些应用正在后台积极使用位置。

### 33.8.10  PendingIntent 安全性（PendingIntent Security）

基于 PendingIntent 的位置请求受到额外限制。由于注册 PendingIntent 后无法跟踪应用权限变化（进程可能已死亡），系统 API 被阻止：

```java
if (isChangeEnabled(BLOCK_PENDING_INTENT_SYSTEM_API_USAGE, identity.getUid())) {
    boolean usesSystemApi = request.isLowPower()
            || request.isHiddenFromAppOps()
            || request.isLocationSettingsIgnored()
            || !request.getWorkSource().isEmpty();
    if (usesSystemApi) {
        throw new SecurityException(
            "PendingIntent location requests may not use system APIs: " + request);
    }
}
```

### 33.8.11  位置指示器（Location Indicators）

Android 12 引入了持续指示器，显示应用何时访问位置。`AppOpsManager` 跟踪位置操作，当任何应用持有活跃的位置注释时，SystemUI 会显示一个绿点或状态栏图标。

位置服务中的 `AppOpsHelper` 与 `AppOpsManager` 协调：

```java
// Track OP_FINE_LOCATION and OP_COARSE_LOCATION
appOps.startWatchingNoted(
    new int[]{AppOpsManager.OP_FINE_LOCATION, AppOpsManager.OP_COARSE_LOCATION},
    (code, uid, packageName, attributionTag, flags, result) -> {
        if (!isLocationEnabledForUser(UserHandle.getUserId(uid))) {
            Log.w(TAG, "location noteOp with location off - " + identity);
        }
    });
```

此看门狗仅安装在调试版本上，用于检测在位置禁用时发生位置操作的潜在框架错误。

### 33.8.12  归因标签（Attribution Tags）

Android 11 引入了归因标签，用于细粒度跟踪单个包内的位置使用情况。整个位置服务中使用的 `CallerIdentity` 包含归因标签：

```java
CallerIdentity identity = CallerIdentity.fromBinder(
    mContext, packageName, attributionTag, listenerId);
```

归因标签出现在权限仪表板中，帮助用户了解多模块应用的哪个组件正在访问位置。

### 33.8.13  按用户设置的位置（Location Setting Per User）

位置可以按用户启用/禁用：

```java
@Override
public void setLocationEnabledForUser(boolean enabled, int userId) {
    mContext.enforceCallingOrSelfPermission(WRITE_SECURE_SETTINGS, null);
    LocationManager.invalidateLocalLocationEnabledCaches();
    mInjector.getSettingsHelper().setLocationEnabled(enabled, userId);
}
```

`frameworks/base/services/core/java/com/android/server/location/settings/` 中的 `LocationSettings` 类持久化每个用户的设置，包括汽车设备的 ADAS GNSS 位置启用状态。

---
## 33.9  GeoTZ —— 基于位置的时区（Timezone from Location）

GeoTZ 模块是 Android 对基于位置的时区检测（location-based time-zone detection）的参考实现。它通过离线边界数据库将地理坐标映射为时区标识符（time-zone identifiers），无需网络查询。

### 33.9.1  模块结构（Module Structure）

**源码：** `packages/modules/GeoTZ/`

```
packages/modules/GeoTZ/
    apex/              - Mainline module APEX configuration
    common/            - Shared utility code
    data_pipeline/     - Host-side data generation tools
    geotz_lookup/      - Time-zone lookup API using tzs2.dat
    locationtzprovider/ - The actual TimeZoneProviderService
    output_data/       - Generated tzs2.dat file
    s2storage/         - S2 geometry storage library
    tzs2storage/       - TZ-specific S2 storage
    tzbb_data/         - Source data from timezone-boundary-builder
    validation/        - Validation tooling
```

### 33.9.2  数据流水线（Data Pipeline）

```mermaid
graph LR
    TZBB["timezone-boundary-builder<br>GeoJSON boundaries"] --> DP["data_pipeline<br>run-data-pipeline.sh"]
    DP --> S2[S2 Cell Indexing]
    S2 --> TZS2["tzs2.dat<br>Binary lookup file"]
    TZS2 --> DEV["Packaged on device<br>in APEX"]
```

数据流水线：

1. 从 [timezone-boundary-builder](https://github.com/evansiroky/timezone-boundary-builder) 项目下载边界数据（存储在 `tzbb_data/` 目录）。
2. 使用 Google 的 S2 Geometry 库处理 GeoJSON 多边形。
3. 生成 `tzs2.dat`，一个将 S2 细胞（S2 cells）映射为时区 ID（time-zone IDs）的紧凑二进制文件。

### 33.9.3  GeoTimeZonesFinder

`geotz_lookup` 库提供高层 API：

```java
try (GeoTimeZonesFinder finder = GeoTimeZonesFinder.create(...)) {
    LocationToken token = finder.createLocationTokenForLatLng(lat, lng);
    List<String> tzIds = finder.findTimeZonesForLocationToken(token);
    // tzIds might be ["America/Los_Angeles"] or ["Europe/Berlin"]
}
```

`LocationToken` 是一个轻量级句柄，可实现高效缓存——如果设备未移动足够远以致跨越 S2 细胞边界，则可重用之前的查找结果。

### 33.9.4  OfflineLocationTimeZoneDelegate

**源码：** `packages/modules/GeoTZ/locationtzprovider/src/main/java/com/android/timezone/location/provider/core/OfflineLocationTimeZoneDelegate.java`

这是 GeoTZ 提供者的核心逻辑。它围绕两个正交维度构建。粗粒度生命周期是一个四值`Mode`枚举（`MODE_STOPPED=1`、`MODE_STARTED=2`、`MODE_DESTROYED=3`、`MODE_FAILED=4`，定义在 `.../provider/core/Mode.java`）。仅当处于 `MODE_STARTED` 状态时，第二个字段 `mListenMode` 才在 `LOCATION_LISTEN_MODE_ACTIVE` 和 `LOCATION_LISTEN_MODE_PASSIVE` 之间选择：

```mermaid
stateDiagram-v2
    [*] --> MODE_STOPPED
    MODE_STOPPED --> MODE_STARTED : onStartUpdates
    state MODE_STARTED {
        [*] --> ACTIVE
        ACTIVE --> PASSIVE : location received / active budget spent
        PASSIVE --> ACTIVE : passive timeout, no location
        PASSIVE --> PASSIVE : location received, stay passive
    }
    MODE_STARTED --> MODE_STOPPED : onStopUpdates
    MODE_STARTED --> MODE_FAILED : IOException
    MODE_STOPPED --> MODE_DESTROYED : onDestroy
```

**主动监听模式（ACTIVE listen mode）**（`LOCATION_LISTEN_MODE_ACTIVE`）：

- 短时、高功耗监听。
- 可能激活 GNSS。
- 返回恰好一个位置或“位置未知”结果。

**被动监听模式（PASSIVE listen mode）**（`LOCATION_LISTEN_MODE_PASSIVE`）：

- 长时、低功耗监听。
- 仅接收机会式位置更新（opportunistic location updates）。
- 不保证能接收到位置。

`LocationListeningAccountant` 管理一个预算系统：

1. 被动监听累积主动监听预算。
2. 主动监听消耗预算。
3. 这确保提供者不会滥用 GNSS 功耗，因为大部分时间处于被动模式。

### 33.9.5  OfflineLocationTimeZoneProviderService

**源码：** `packages/modules/GeoTZ/locationtzprovider/src/main/java/com/android/timezone/location/provider/OfflineLocationTimeZoneProviderService.java`

这是 `TimeZoneProviderService` 的入口点：

```java
public final class OfflineLocationTimeZoneProviderService
        extends TimeZoneProviderService {

    @Override
    public void onCreate() {
        Environment environment = new EnvironmentImpl(
            attributionContext, this::reportTimeZoneProviderEvent);
        mDelegate = OfflineLocationTimeZoneDelegate.create(environment);
    }

    @Override
    public void onStartUpdates(long initializationTimeoutMillis) {
        mDelegate.onStartUpdates(Duration.ofMillis(initializationTimeoutMillis));
    }

    @Override
    public void onStopUpdates() {
        mDelegate.onStopUpdates();
    }
}
```

该服务报告三种类型的结果：

| 结果类型（Result Type） | 含义（Meaning） |
|-------------|---------|
| `RESULT_TYPE_SUGGESTION` | 从位置确定的时区 ID（Time zone IDs determined from location） |
| `RESULT_TYPE_UNCERTAIN` | 无法确定时区（Unable to determine time zone） |
| `RESULT_TYPE_PERMANENT_FAILURE` | 不可恢复的错误（例如数据文件损坏） |

### 33.9.6  位置到时区流程（Location-to-Timezone Flow）

```mermaid
sequenceDiagram
    participant LTZP as OfflineLocationTimeZoneDelegate
    participant ENV as Environment
    participant LOC as LocationManager
    participant GTZF as GeoTimeZonesFinder
    participant Platform as time_zone_detector

    Note over LTZP: onStartUpdates() called
    LTZP->>ENV: startActiveGetCurrentLocation()
    ENV->>LOC: getCurrentLocation(fused)
    LOC-->>ENV: Location(lat, lng)
    ENV-->>LTZP: onActiveListeningResult(location)
    LTZP->>GTZF: createLocationTokenForLatLng(lat, lng)
    GTZF-->>LTZP: LocationToken
    LTZP->>GTZF: findTimeZonesForLocationToken(token)
    GTZF-->>LTZP: ["America/New_York"]
    LTZP->>Platform: reportSuggestion(tzIds, elapsedRealtime)
```

### 33.9.7  S2 几何存储（S2 Geometry Storage）

`s2storage` 和 `tzs2storage` 库基于 Google 的 S2 Geometry 库实现了高效的空间索引。S2 细胞将地球表面划分为一个层级网格。每个给定级别的细胞覆盖一个固定区域，二进制文件将细胞 ID 映射到时区标识符集合。

这种方法有几个优点：

- **紧凑（Compact）**：`tzs2.dat` 文件仅有几 MB。
- **快速查找（Fast lookups）**：对细胞 ID 进行 O(log n) 二分查找。
- **离线（Offline）**：无需网络访问。
- **可更新（Updateable）**：可通过 APEX 模块更新机制更新该文件。

### 33.9.8  GeoDataFileManager

`GeoDataFileManager` 负责在设备上加载和缓存 `tzs2.dat` 文件。该文件打包在 GeoTZ APEX 模块内部：

```
/apex/com.android.geotz/etc/tzs2.dat
```

当通过 Mainline 更新 APEX 时，数据文件会自动刷新，无需完整 OTA 更新。这至关重要，因为时区边界会定期变化（国家偶尔会重新组织其时区或调整夏令时规则）。

### 33.9.9  错误处理和弹性（Error Handling and Resilience）

委托（delegate）处理若干故障场景：

1. **初始化超时（Initialization timeout）**：如果在初始化周期内没有可用位置，则报告不确定结果。`time_zone_detector` 会回退到其他来源。

2. **查找期间发生 IOException**：如果 `tzs2.dat` 文件损坏或缺失，委托进入 `MODE_FAILED` 状态并报告永久失败。

3. **被动模式下位置不可用（Location unavailable in passive mode）**：当被动监听超时且未接收到位置时，委托可能切换到主动监听（消耗预算）以获取定位。

4. **用户切换（User change）**：当当前用户发生变化时，会调用 `onStopUpdates()`。委托清除所有位置状态，以防止跨用户位置泄露。

### 33.9.10  功耗预算管理（Power Budget Management）

`LocationListeningAccountant` 强制执行严格的功耗预算：

```mermaid
graph LR
    subgraph "Budget System"
        PL["Passive Listening<br>Accrues Budget"]
        AL["Active Listening<br>Consumes Budget"]
    end

    PL -->|time-based accrual| Budget[Active Budget Pool]
    Budget -->|withdrawal| AL
    AL -->|unused time returned| Budget
```

每被动监听一小时，就会累积少量主动监听预算。这确保主动（高功耗）监听仅限于总运行时间的一小部分。

该会计师还考虑：

- 最后已知位置的时间戳。
- 是否有待处理的初始化超时。
- 配置的最小和最大监听持续时间。

### 33.9.11  与时区检测的集成（Integration with Time Zone Detection）

GeoTZ 提供者是 Android 的 `time_zone_detector` 服务消费的若干信号之一。检测器权衡以下来源的建议：

1. 电话（基于 MCC）。
2. 位置（GeoTZ）。
3. 手动用户选择。

在蜂窝基站覆盖多个时区的区域（例如边界附近），基于位置的提供者优先级高于电话。

检测优先级链：

```mermaid
graph TB
    subgraph "Time Zone Detection Sources"
        Manual["Manual User Selection<br>Highest Priority"]
        Location["Location-based<br>GeoTZ Provider"]
        Telephony["Telephony-based<br>MCC/NITZ"]
    end

    Manual --> TZD[time_zone_detector]
    Location --> TZD
    Telephony --> TZD
    TZD --> SystemClock[System Time Zone Setting]
```

`time_zone_detector` 服务管理这些来源之间的优先级。当在设置中启用位置检测时，GeoTZ 提供者的建议优先于基于电话的检测。这在国际边界附近尤为重要，因为单个基站的 MCC 可能无法反映用户的实际时区。

GeoTZ 在以下区域尤其有价值：

- **印度/尼泊尔边境**：印度使用单个时区（IST，UTC+5:30），而尼泊尔使用 UTC+5:45。
- **中国/中亚边境**：中国使用单个时区，而邻国使用不同的偏移量。
- **美国州界**：亚利桑那州不实行夏令时，而邻近的州实行。

### 33.9.12  APEX 模块更新（APEX Module Update）

GeoTZ 模块作为 Mainline APEX（`com.android.geotz`）分发，可通过 Google Play 系统更新独立于完整 OS OTA 进行更新。

APEX 包含：

| 组件（Component） | 路径（Path） | 用途（Purpose） |
|-----------|------|---------|
| `tzs2.dat` | `etc/tzs2.dat` | 时区边界数据 |
| 提供者 APK | `app/` | `OfflineLocationTimeZoneProviderService` |
| 库 | `lib/` | `geotz_lookup` 和 `s2storage` 共享库 |
| 许可证文件 | `etc/` | timezone-boundary-builder 数据的署名 |

当时区边界发生变化（例如某个国家更改时区）时，Google 可以推送包含新 `tzs2.dat` 文件的更新版 APEX。提供者会在下一次查找时自动获取新数据，无需重新启动任何服务。
## 33.10  高级主题

### 33.10.1  GNSS 测量修正

对于汽车和高精度应用，Android 通过 `GnssMeasurementCorrections` 支持 GNSS 测量修正。这允许 3D 地图修正服务注入建筑物反射信息，帮助 GNSS 芯片组补偿城市峡谷中的多径效应。

流程如下：

```mermaid
sequenceDiagram
    participant Map as 3D Mapping Service
    participant App as Correction App
    participant LMS as LocationManagerService
    participant GMS as GnssManagerService
    participant GNat as GnssNative
    participant HAL as GNSS HAL

    Map->>App: 3D building model + satellite positions
    App->>App: Compute per-satellite corrections
    App->>LMS: injectGnssMeasurementCorrections(corrections)
    LMS->>GMS: injectGnssMeasurementCorrections(corrections)
    GMS->>GNat: injectMeasurementCorrections(corrections)
    GNat->>HAL: IMeasurementCorrectionsInterface.setCorrections()
    HAL->>HAL: Apply corrections to position solution
```

这需要 `LOCATION_HARDWARE` + `ACCESS_FINE_LOCATION` 权限。

HAL 能力 `CAPABILITY_MEASUREMENT_CORRECTIONS` 表示支持，而 `CAPABILITY_MEASUREMENT_CORRECTIONS_FOR_DRIVING` 表示汽车变体。

### 33.10.2  GNSS 可见性控制

`IGnssVisibilityControl` HAL 接口管理哪些应用被授权接收非框架发起（NFW）的位置数据。NFW 位置是指由 GNSS 芯片组响应网络发起请求（例如，来自蜂窝运营商用于 E911）而生成的位置数据。

`GnssVisibilityControl` 类管理一个代理应用列表（通过 `gps_debug.conf` 中的 `NFW_PROXY_APPS` 配置），这些应用被授权接收 NFW 位置数据。

### 33.10.3  GNSS 导航消息

`IGnssNavigationMessageInterface` 提供对卫星广播的原始导航消息（星历数据）的访问。这用于需要解码完整卫星导航消息的研究和专业定位应用。

导航消息类型包括：

| 类型 | 描述 |
|------|------|
| GPS L1 C/A | 标准 GPS 民用导航消息 |
| GPS L2 CNAV | GPS 现代化民用导航 |
| GPS L5 CNAV | GPS L5 信号导航 |
| GLONASS | GLONASS 导航帧 |
| BeiDou D1/D2 | 北斗导航数据 |
| Galileo I/NAV/F/NAV | Galileo 导航消息 |

### 33.10.4  GNSS 天线信息

`IGnssAntennaInfo` 接口提供关于 GNSS 天线相位中心偏移和变化的信息。这些数据对于毫米级精度应用（例如，测量）至关重要。

框架通过 `GnssAntennaInfo` 暴露这些信息：

| 字段 | 描述 |
|------|------|
| `carrierFrequencyMHz` | 该天线数据的载波频率 |
| `phaseCenterOffset` | 相位中心相对于天线参考点的 3D 偏移 |
| `phaseCenterVariationCorrections` | 相位中心变化的修正 |
| `signalGainCorrections` | 天线增益方向图 |

### 33.10.5  GNSS 辅助（结构化接口）

结构化 GNSS 辅助机制通过 `IGnssAssistanceInterface` HAL 暴露（通过 `IGnss.getExtensionGnssAssistanceInterface()` 访问），该接口首次出现在 GNSS HAL V5 中，是 Android 17（V7）面的一部分。它用丰富类型化的辅助模型补充了传统的 opaque-PSDS 方法。

在 Android 17 中，注册是**无条件的**。之前用于控制 JNI 路径的 `gnss_assistance_interface_jni` 标志已被移除，因此 `GnssManagerService.onSystemReady()` 简单地绑定代理提供程序，如果存在，则注册其辅助回调：

```java
public void onSystemReady() {
    mGnssLocationProvider.onSystemReady();
    mProxyGnssAssistanceProvider =
            ProxyGnssAssistanceProvider.createAndRegister(mContext);
    if (mProxyGnssAssistanceProvider == null) {
        Log.e(TAG, "no gnss assistance provider found");
    } else {
        mGnssNative.setGnssAssistanceCallbacks(this);
    }
}
```

**来源：** `frameworks/base/services/core/java/com/android/server/location/gnss/GnssManagerService.java`，`onSystemReady()` 第 106-115 行。

当 HAL 触发 `GnssAssistanceCallbacks.onRequestGnssAssistanceInject()` 时，`GnssManagerService` 向代理提供程序查询一个 `GnssAssistance` 对象。HAL 的 `GnssAssistance` 可打包对象嵌套了每个星座的辅助信息（`GpsAssistance`、`GalileoAssistance`、`GlonassAssistance`、`QzssAssistance`、`BeidouAssistance`）以及一个可选的 `IonexAssistance`。每个星座的记录引用其自己的星历可打包对象（`GpsSatelliteEphemeris`、`GalileoSatelliteEphemeris`、`BeidouSatelliteEphemeris`、`GlonassSatelliteEphemeris`、`QzssSatelliteEphemeris`）、历书（`GnssAlmanac`/`GlonassAlmanac`）、电离层模型（`KlobucharIonosphericModel`、`GalileoIonosphericModel`），以及 `LeapSecondsModel`、`UtcModel`、`TimeModel`、`RealTimeIntegrityModel` 和 `AuxiliaryInformation`。这种结构化格式允许比不透明的 PSDS 二进制 blob 更精细、更高效的辅助传递。Android 17 还添加了 `support_ionex_assistance` 和 `support_toa_in_gnss_satellite_almanac` SDK 标志，用于相应的 `IonexAssistance` 和历书适用时间字段。

**来源：** `hardware/interfaces/gnss/aidl/android/hardware/gnss/gnss_assistance/`。

### 33.10.6  GNSS 批处理

对于需要连续位置跟踪但不需要保持应用处理器唤醒的应用（例如，健身跟踪），GNSS HAL 通过 `IGnssBatching` 支持片上批处理。

批处理的工作方式如下：

1. 框架向 HAL 请求一个批处理大小。
2. 位置数据累积在 GNSS 芯片组的内存中。
3. 当批处理满时（或请求刷新时），所有位置数据一次性传递。
4. 应用处理器可以在批处理之间保持深度睡眠。

LMS 暴露了已弃用的批处理 API（`startGnssBatch`、`flushGnssBatch`、`stopGnssBatch`），这些 API 内部映射为带有 `setMaxUpdateDelayMillis()` 的常规 `registerLocationListener` 调用：

```java
registerLocationListener(
    GPS_PROVIDER,
    new LocationRequest.Builder(intervalMs)
        .setMaxUpdateDelayMillis(
            intervalMs * mGnssManagerService.getGnssBatchSize())
        .setHiddenFromAppOps(true)
        .build(),
    listener, packageName, attributionTag, listenerId);
```

### 33.10.7  国家检测

Android 包含一个 `CountryDetector` 服务，它使用位置和其他信号确定当前国家。虽然严格来说不属于位置服务的一部分，但它会消费位置数据：

```
frameworks/base/services/core/java/com/android/server/location/countrydetector/
```

检测器使用多种策略：

1. 基于位置：使用当前的 GPS/网络位置查找国家。
2. 基于 SIM 卡：使用 SIM 卡的 MCC（移动国家码）。
3. 基于区域设置：回退到设备的区域设置。

### 33.10.8  位置事件日志

`LocationEventLog` 类维护一个重要的位置事件循环缓冲区，用于调试：

```
frameworks/base/services/core/java/com/android/server/location/eventlog/LocationEventLog.java
```

记录的事件包括：

- 按用户启用/禁用位置
- 提供程序状态更改
- 位置传递
- 权限更改
- 紧急状态转换
- ADAS GNSS 启用/禁用

该日志可通过 `adb shell dumpsys location` 访问，对于事后调试位置相关问题非常宝贵。

### 33.10.9  Context Hub 集成

`HardwareActivityRecognitionProxy`（在 `onSystemThirdPartyAppsCanStart` 期间启动，除非设置了 `Flags.disableHardwareAr()`）在位置服务和 Context Hub 之间搭建桥梁，用于硬件加速的活动识别。Android 17 添加了 §33.11.1 中描述的 `disable_hardware_ar` 标志，以关闭此遗留代码路径。

活动识别（步行、跑步、驾驶等）使用与位置服务相同的传感器数据，其结果可以影响位置提供程序的行为（例如，FLP 可能根据检测到的活动对不同来源进行不同加权）。

Context Hub 本身托管在此包中（`com.android.server.location.contexthub`），在 Android 17 中，它获得了数据流/端点模型，具有每个连接的权限 `PccAccessList`，详见第 17 章（传感器和 Context Hub）。

---
## 33.11  Android 17 位置子系统变更

本节汇总了Android 17对位置（location）子系统带来的变更。每一项均对照Android 17源代码树进行了验证；相关标志（flag）及源代码引用已内联给出。

### 33.11.1  特性标志清理（行为现为默认）

16到17版本间位置子系统的多数改动为标志移除：早期版本中通过`android.location.flags`标志控制的行为现已成为默认代码路径，而失效的标志已被删除。以下标志在运行时不再控制任何行为：

| 已移除/清理的标志 | 移除后的效果 |
|-------------------|--------------|
| `disable_stationary_throttling` | 静止节流（stationary throttling）仅由`keep_gnss_stationary_throttling` + `LOCATION_ENABLE_STATIONARY_THROTTLE`设置控制，且仅适用于GPS提供程序（§33.2.3） |
| `density_based_coarse_locations` | 密度粗粒度位置（density-based coarse fudging）在存在人口密度提供程序时始终运行（§33.2.13，§33.8.3） |
| `population_density_provider` | `ProxyPopulationDensityProvider`无条件绑定（§33.5.8） |
| `gnss_assistance_interface_jni` | 结构化GNSS辅助代理在`GnssManagerService.onSystemReady()`中无条件注册（§33.10.5） |
| `enable_location_bypass` | `LOCATION_BYPASS`执行改为普通权限检查（§33.8.5） |

仍活跃的`disable_hardware_ar`标志作用相反：设置后，它会**关闭**旧版硬件活动识别代理（§33.10.9）。

### 33.11.2  新GNSS HAL接口（AIDL V7）

GNSS HAL在Android 17中达到**V7**（`android.hardware.gnss-V7`；兼容性矩阵接受版本2至7）。可见新增项如下：

- **`CAPABILITY_ENGINE_RESTART_AFTER_POWER_MODE_CHANGE`（第16位）** 定义于`IGnssCallback.aidl`（§33.3.3），通过`GnssCapabilities.hasGnssEngineRestartAfterPowerModeChange()`暴露，SDK侧由`gnss_capability_restart_engine_after_power_mode_change`标志控制。
- 位于`hardware/interfaces/gnss/aidl/android/hardware/gnss/gnss_assistance/`下的结构化辅助数据包（parcelables）新增字段，对应SDK标志`support_ionex_assistance`和`support_toa_in_gnss_satellite_almanac`（§33.10.5）。

### 33.11.3  新GNSS SDK API

Android 17暴露了多个新的GNSS SDK接口，每个接口均在`frameworks/base/location/java/android/location/flags/location.aconfig`中由对应标志控制：

| 标志 | 新增API |
|------|---------|
| `gnss_api_navic_l1` | `GnssNavigationMessage.TYPE_IRN_L1 = 0x0703`（NavIC L1导航电文），与`TYPE_IRN_L5`互补 |
| `support_codetype_in_gnss_status` | `GnssStatus.hasCodeType()/getCodeType()` 以及 `hasElapsedRealtimeNanos()/getElapsedRealtimeNanos()` |
| `gnss_qzss_svid_range_extension` | `GnssStatus.getSvid()` 的QZSS范围从183-206扩展至183-212 |
| `gnss_capability_restart_engine_after_power_mode_change` | `GnssCapabilities.hasGnssEngineRestartAfterPowerModeChange()` |
| `gnss_api_measurement_request_work_source` | `GnssMeasurementRequest.getWorkSource()` |
| `gnss_assistance_interface` | `GnssAssistance`、`GnssAlmanac`和`IonexAssistance` SDK类 |

请注意：不同接口间的QZSS SVID范围不一致。传统`GnssSvInfo` HAL文档与`GnssStatus`使用183-212，而较新的`gnss_assistance`数据包和`android.location.GnssAssistance`使用183-206。

**来源：** `frameworks/base/location/java/android/location/GnssStatus.java`、`GnssNavigationMessage.java`、`GnssCapabilities.java`、`GnssMeasurementRequest.java`。

### 33.11.4  现代化地理编码器提供程序接口

`new_geocoder`标志引入了结构化的提供程序端地理编码API（`android.location.provider.GeocodeProviderBase`以及`ForwardGeocodeRequest` / `ReverseGeocodeRequest`数据包），`ProxyGeocodeProvider`将绑定至此API（§33.7.2）。在客户端，异步`Geocoder.getFromLocation(..., GeocodeListener)` / `getFromLocationName(..., GeocodeListener)`重载现为首选形式，阻塞式重载已被弃用（§33.7.1）。

### 33.11.5  紧急模式AppOps改进

Android 17重新设计了紧急状态如何与AppOps限制及位置绕过（bypass）路径交互（§33.8.5、§33.8.7）：

- `fix_app_ops_restriction_for_emergency_mode`：在紧急状态转换时刷新AppOps限制，使忽略设置的允许列表仅在紧急模式下被排除。
- `cache_emergency_callback_mode`：缓存紧急回调模式的广播附加信息，而非在热路径上查询`TelephonyManager`。
- `check_bypass_permission_before_emergency_mode`：在紧急模式检查之前先检查绕过权限，以跳过不必要的IPC。
- 新增`READ_LOCATION_BYPASS_ALLOWLIST`权限，用于保护绕过白名单的读取，同时`change_get_adas_allowlist_from_hidden_to_system`标志将`getAdasAllowlist`从隐藏API提升为系统API。

**来源：** `frameworks/base/services/core/java/com/android/server/location/LocationManagerService.java` 和 `LocationPermissions.java`。
## 33.12  动手实践——练习

### 33.12.1  练习1：查询所有位置提供程序

编写一个简单的应用，列出所有可用的提供程序及其属性：

```java
LocationManager lm = (LocationManager) getSystemService(LOCATION_SERVICE);
for (String provider : lm.getAllProviders()) {
    ProviderProperties props = lm.getProviderProperties(provider);
    boolean enabled = lm.isProviderEnabled(provider);
    Log.i("LocTest", "Provider: " + provider
        + " enabled=" + enabled
        + " accuracy=" + (props != null ? props.getAccuracy() : "N/A")
        + " power=" + (props != null ? props.getPowerUsage() : "N/A"));
}
```

使用 `adb shell dumpsys location` 将你的结果与系统的内部状态进行比较。

### 33.12.2  练习2：观察 GNSS 卫星状态

注册一个 `GnssStatus.Callback` 并显示卫星信息：

```java
LocationManager lm = (LocationManager) getSystemService(LOCATION_SERVICE);
lm.registerGnssStatusCallback(getMainExecutor(), new GnssStatus.Callback() {
    @Override
    public void onSatelliteStatusChanged(GnssStatus status) {
        for (int i = 0; i < status.getSatelliteCount(); i++) {
            Log.i("GNSS", String.format(
                "SV%d constellation=%d cn0=%.1f used=%b",
                status.getSvid(i),
                status.getConstellationType(i),
                status.getCn0DbHz(i),
                status.usedInFix(i)));
        }
    }
});
```

在户外运行此应用，观察现代多星座接收器报告的星座多样性（GPS、GLONASS、Galileo、BeiDou）。

### 33.12.3  练习3：导出 GNSS 指标

使用 shell 命令检查 GNSS 性能：

```bash
# Dump full location service state
adb shell dumpsys location

# Dump GNSS-specific metrics as proto
adb shell dumpsys location --gnssmetrics
```

输出包括：

- 能力位图
- 硬件型号名称
- 状态/测量/导航消息提供程序状态
- 电量统计

### 33.12.4  练习4：软件地理围栏

在当前位置周围创建一个地理围栏，并观察过渡事件：

```java
LocationManager lm = (LocationManager) getSystemService(LOCATION_SERVICE);

Geofence fence = Geofence.createCircle(lat, lng, 100f); // 100m radius

Intent intent = new Intent("com.example.GEOFENCE_TRANSITION");
PendingIntent pi = PendingIntent.getBroadcast(
    this, 0, intent, PendingIntent.FLAG_MUTABLE);

lm.addGeofence(fence, pi);
```

注册一个检查 `KEY_PROXIMITY_ENTERING` 的 `BroadcastReceiver`：

```java
boolean entering = intent.getBooleanExtra(
    LocationManager.KEY_PROXIMITY_ENTERING, false);
```

### 33.12.5  练习5：检查 GeoTZ 数据

在安装了 GeoTZ 模块的设备上：

```bash
# Dump the GeoTZ provider state
adb shell dumpsys time_zone_detector

# Check the installed tzs2.dat file
adb shell ls -la /apex/com.android.geotz/etc/
```

### 33.12.6  练习6：模拟位置提供程序

使用 shell 注入模拟位置：

```bash
# Enable mock location in developer settings first

# Use adb to set mock location via the LocationManagerService shell command
adb shell cmd location providers
adb shell cmd location set-location-enabled true

# Alternatively, use the setTestProviderLocation API from a test app
```

编写一个测试应用，完成以下步骤：

1. 调用 `LocationManager.addTestProvider("test", ...)`。
2. 使用 `setTestProviderEnabled("test", true)` 启用它。
3. 使用 `setTestProviderLocation("test", location)` 注入位置。
4. 验证另一个组件接收到了注入的位置。

### 33.12.7  练习7：探索 GNSS 原始测量值

注册一个 `GnssMeasurementsEvent.Callback` 并记录伪距数据：

```java
GnssMeasurementRequest request = new GnssMeasurementRequest.Builder()
    .setFullTracking(true)
    .build();

lm.registerGnssMeasurementsCallback(request, getMainExecutor(),
    new GnssMeasurementsEvent.Callback() {
        @Override
        public void onGnssMeasurementsReceived(GnssMeasurementsEvent event) {
            GnssClock clock = event.getClock();
            for (GnssMeasurement m : event.getMeasurements()) {
                Log.i("GNSS", String.format(
                    "SV%d state=0x%04x prRate=%.3f m/s cn0=%.1f",
                    m.getSvid(),
                    m.getState(),
                    m.getPseudorangeRateMetersPerSecond(),
                    m.getCn0DbHz()));
            }
        }
    });
```

这些数据可以与开源 GNSS 处理软件一起使用，独立于 HAL 内置的定位引擎计算位置修正。

### 33.12.8  练习8：权限行为比较

构建两个变体的位置应用：

1. **变体 A**：仅请求 `ACCESS_COARSE_LOCATION`。
2. **变体 B**：请求 `ACCESS_FINE_LOCATION`。

比较每个变体接收到的位置。变体 A 应接收被模糊到网格上的位置，默认网格单元宽度约为 2 公里（在人口密度路径启用的密集区域可能更细）。通过记录原始坐标并计算两个变体报告位置之间的距离来进行验证。

### 33.12.9  练习9：跟踪提供程序初始化

启用详细日志记录并追踪完整的启动序列：

```bash
adb shell setprop log.tag.LocationManagerService VERBOSE
adb shell setprop log.tag.GnssManager VERBOSE
adb shell setprop log.tag.GnssLocationProvider VERBOSE

# Reboot and capture logs
adb logcat -b all | grep -E "(LocationManagerService|GnssManager|GnssLocationProvider)"
```

识别以下事件的确切时间戳：

- 被动提供程序注册
- 网络提供程序绑定
- 融合提供程序绑定
- GNSS HAL 初始化
- GeofenceProxy 绑定

### 33.12.10  练习10：监控地理围栏轮询

观察 `GeofenceManager` 如何调整其轮询间隔：

```bash
# Add a geofence via your app, then monitor the location requests
adb shell dumpsys location

# Look for the "GeofencingService" attribution tag
# The interval should decrease as you approach the geofence boundary
```

研究输出以识别：

- 当前轮询间隔。
- 到最近地理围栏边界的距离。
- 显示哪些应用的地理围栏正在被服务的 `WorkSource`。

### 33.12.11  练习11：比较 GNSS 星座

编写一个按星座分类卫星的应用：

```java
lm.registerGnssStatusCallback(getMainExecutor(), new GnssStatus.Callback() {
    @Override
    public void onSatelliteStatusChanged(GnssStatus status) {
        Map<Integer, Integer> counts = new HashMap<>();
        Map<Integer, Integer> usedCounts = new HashMap<>();

        for (int i = 0; i < status.getSatelliteCount(); i++) {
            int type = status.getConstellationType(i);
            counts.merge(type, 1, Integer::sum);
            if (status.usedInFix(i)) {
                usedCounts.merge(type, 1, Integer::sum);
            }
        }

        for (var entry : counts.entrySet()) {
            String name = constellationName(entry.getKey());
            int total = entry.getValue();
            int used = usedCounts.getOrDefault(entry.getKey(), 0);
            Log.i("GNSS", name + ": " + used + "/" + total + " used in fix");
        }
    }

    String constellationName(int type) {
        switch (type) {
            case GnssStatus.CONSTELLATION_GPS: return "GPS";
            case GnssStatus.CONSTELLATION_GLONASS: return "GLONASS";
            case GnssStatus.CONSTELLATION_BEIDOU: return "BeiDou";
            case GnssStatus.CONSTELLATION_GALILEO: return "Galileo";
            case GnssStatus.CONSTELLATION_QZSS: return "QZSS";
            case GnssStatus.CONSTELLATION_IRNSS: return "IRNSS";
            case GnssStatus.CONSTELLATION_SBAS: return "SBAS";
            default: return "Unknown(" + type + ")";
        }
    }
});
```

### 33.12.12  练习12：分析位置电量使用情况

使用 Battery Historian 分析位置对电量的影响：

```bash
# Reset battery stats
adb shell dumpsys batterystats --reset

# Use location-intensive app for 10 minutes

# Collect bug report
adb bugreport bugreport.zip
```

在 Battery Historian 中打开 bug 报告，查找：

- GPS 开启/关闭时间段。
- 标记有 `*location*` 的唤醒锁持续时间。
- 归属于应用的定位使用情况。

比较不同位置请求配置的功耗概况：

| 配置 | 预期影响 |
|---------------|----------------|
| GPS 1 秒间隔 | 最高：连续 GNSS |
| 融合平衡 30 秒 | 中等：占空比 GNSS + Wi-Fi |
| 仅网络 5 分钟 | 低：仅蜂窝基站 |
| 仅被动模式 | 最小：无主动请求 |

### 33.12.13  练习13：检查 GNSS 配置

检查设备上的 GNSS 配置：

```bash
# View the GNSS configuration file
adb shell cat /vendor/etc/gps_debug.conf

# Check system properties
adb shell getprop | grep -i gnss
adb shell getprop | grep -i gps
adb shell getprop persist.sys.gps.lpp
```

识别：

- SUPL 服务器配置。
- PSDS 服务器 URL。
- LPP 配置文件设置。
- 紧急扩展持续时间。

### 33.12.14  练习14：位置 Shell 命令

`LocationManagerService` 注册了一个 shell 命令处理器，提供有用的调试工具：

```bash
# List all providers and their states
adb shell cmd location providers

# Check if location is enabled
adb shell cmd location is-location-enabled

# Enable/disable location (requires root or special permissions)
adb shell cmd location set-location-enabled true
adb shell cmd location set-location-enabled false

# Send an extra command to a provider
adb shell cmd location send-extra-command gps delete_aiding_data
```

`delete_aiding_data` 额外命令会触发 GNSS 接收器的冷启动，适用于 TTFF 基准测试。

### 33.12.15  练习15：构建自定义位置提供程序

创建一个最小化的 `LocationProviderBase` 实现：

```java
public class MyProvider extends LocationProviderBase {
    public MyProvider(Context context, String tag, ProviderProperties props) {
        super(context, tag, props);
    }

    @Override
    public void onSetRequest(ProviderRequest request) {
        if (request.isActive()) {
            // Start generating locations
            Location loc = new Location("my_provider");
            loc.setLatitude(37.4220);
            loc.setLongitude(-122.0841);
            loc.setAccuracy(10.0f);
            loc.setTime(System.currentTimeMillis());
            loc.setElapsedRealtimeNanos(SystemClock.elapsedRealtimeNanos());
            reportLocation(loc);
        }
    }
}
```

在清单文件中使用适当的 intent 过滤器声明它，并将其作为系统应用安装。使用 `adb shell dumpsys location` 验证它是否出现在提供程序列表中。

### 33.12.16  练习16：地理编码可用性

在有和没有 GMS 的设备上测试地理编码：

```java
Geocoder geocoder = new Geocoder(context, Locale.getDefault());
Log.i("Geocode", "Geocoder available: " + Geocoder.isPresent());

if (Geocoder.isPresent()) {
    try {
        List<Address> results = geocoder.getFromLocation(37.4220, -122.0841, 1);
        for (Address addr : results) {
            Log.i("Geocode", "Address: " + addr.getAddressLine(0));
        }
    } catch (IOException e) {
        Log.e("Geocode", "Geocoding failed", e);
    }
}
```

在没有 GMS 的 AOSP 上，`Geocoder.isPresent()` 返回 `false`。此练习演示了基于提供程序的架构：地理编码是一个可插拔的服务，而非内置于框架中。

### 33.12.17  练习17：位置事件日志分析

捕获并分析位置事件日志：

```bash
# Full dump includes event log
adb shell dumpsys location

# Look for sections:
# - "Event Log:" showing recent events
# - Provider registration/unregistration events
# - Location delivery events
# - Permission changes
```

编写一个脚本解析转储输出，并提取：

- 每个提供程序平均位置递送间隔。
- 每个提供程序的活跃注册数。
- 已注册客户端的权限级别分布。

---
## 总结

本章深入探讨了 Android 的定位服务，从公开的 `LocationManager` API 向下深入到系统服务实现 `LocationManagerService`、GNSS HAL AIDL 合同，以及地理围栏、地理编码和时区检测等辅助子系统。

关键架构见解如下：

1. **请求复用（Request multiplexing）**：`LocationProviderManager` 将数百个应用请求合并为一个最优的硬件请求，直接在电池续航与定位精度之间进行权衡。
2. **提供者抽象（Provider abstraction）**：`AbstractLocationProvider` 清晰地将框架与多种定位技术分离——卫星接收器、Wi-Fi 扫描器、蜂窝数据库和传感器融合引擎都可互换地使用同一接口。
3. **GNSS HAL**：`IGnss` AIDL 提供了一个丰富的、能力驱动的接口，支持从基本位置定位到适用于厘米级定位的原始载波相位测量等所有功能。
4. **权限模型（Permission model）**：实现了纵深防御——运行时权限、AppOps、前台/后台分离、按用户设置、紧急覆盖以及 ADAS 旁路，构成了位置数据流的多个独立关口。
5. **地理围栏（Geofencing）**：在两层上运行：软件 `GeofenceManager` 根据与围栏边界的接近程度动态调整轮询间隔，以及硬件 `IGnssGeofence` HAL 将边界监控卸载到 GNSS 芯片组，以实现最小功耗。
6. **GeoTZ**：展示了 Android 的模块化架构——一个通过 APEX 交付的模块，使用离线 S2 几何数据库将位置转换为时区标识符，无需依赖网络服务。其双模式监听策略（主动/被动，带有功耗预算）体现了贯穿定位子系统的能效模式。
7. **地理编码（Geocoding）**：完全基于提供者——框架定义了 API 合同，但将所有实际地址解析委托给一个绑定服务，使其可替换且可选。
8. **运营商集成（Carrier integration）**：`GnssConfiguration` 展示了 GNSS 行为如何适应蜂窝环境——SUPL 服务器地址、LPP 配置文件和紧急 PDN 设置均可由运营商配置。
9. **Android 17**：主要通过将实验性功能变为默认设置来推进该子系统：GNSS HAL 达到 AIDL V7（增加了引擎重启能力和结构化辅助字段），结构化 GNSS 辅助接口和基于人口密度的粗略模糊处理因门控标志移除而变为无条件，静止节流缩小到 GPS 提供者，新的 GNSS SDK 功能（NavIC L1、GNSS 状态码类型、QZSS SVID 扩展）在标志后面落地（§33.11）。

本章涉及的源文件：

| 路径 | 描述 |
|------|------|
| `frameworks/base/location/java/android/location/LocationManager.java` | 公共 SDK API |
| `frameworks/base/services/core/java/com/android/server/location/LocationManagerService.java` | 核心系统服务 |
| `frameworks/base/services/core/java/com/android/server/location/provider/LocationProviderManager.java` | 请求复用器 |
| `frameworks/base/services/core/java/com/android/server/location/provider/AbstractLocationProvider.java` | 提供者基类 |
| `frameworks/base/services/core/java/com/android/server/location/gnss/GnssManagerService.java` | GNSS 管理 |
| `frameworks/base/services/core/java/com/android/server/location/gnss/GnssLocationProvider.java` | GNSS 提供者 |
| `frameworks/base/services/core/java/com/android/server/location/gnss/hal/GnssNative.java` | 到 GNSS HAL 的 JNI 桥接 |
| `frameworks/base/services/core/java/com/android/server/location/geofence/GeofenceManager.java` | 软件地理围栏 |
| `frameworks/base/services/core/java/com/android/server/location/geofence/GeofenceProxy.java` | 硬件地理围栏桥接 |
| `frameworks/base/services/core/java/com/android/server/location/LocationPermissions.java` | 权限工具类 |
| `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnss.aidl` | GNSS HAL 根接口 |
| `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnssCallback.aidl` | GNSS HAL 回调 |
| `hardware/interfaces/gnss/aidl/android/hardware/gnss/GnssConstellationType.aidl` | 星座定义 |
| `hardware/interfaces/gnss/aidl/android/hardware/gnss/GnssMeasurement.aidl` | 原始测量结构 |
| `hardware/interfaces/gnss/aidl/android/hardware/gnss/IGnssGeofence.aidl` | 硬件地理围栏 HAL |
| `hardware/interfaces/gnss/aidl/android/hardware/gnss/gnss_assistance/IGnssAssistanceInterface.aidl` | 结构化 GNSS 辅助 HAL（V5+） |
| `frameworks/base/services/core/java/com/android/server/location/fudger/LocationFudger.java` | 粗略位置模糊处理 |
| `frameworks/base/services/core/java/com/android/server/location/altitude/AltitudeService.java` | 平均海平面（MSL）海拔转换服务 |
| `frameworks/base/location/java/android/location/flags/location.aconfig` | 位置功能标志 |
| `packages/modules/GeoTZ/locationtzprovider/` | GeoTZ 提供者服务 |
| `packages/modules/GeoTZ/geotz_lookup/` | 时区查找库 |