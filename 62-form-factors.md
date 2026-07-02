# 第 62 章：设备形态（Device Form Factors）

Android 并非单设备操作系统。支撑手机的同一平台也驱动着汽车仪表盘、客厅电视、腕部可穿戴设备，以及日益兴起的头戴式 XR 设备。每种形态都施加了截然不同的约束——仪表集群绝不能崩溃，电视必须响应 D-pad，手表必须靠微小电池续航数天——然而它们都共享核心 Android 框架。本章剖析 AOSP 如何适配其最迥异的设备形态：Android Automotive OS (AAOS)、Android TV、Wear OS 以及新兴的 Android XR 表面。随后转向 Android 17 中引入的**软件定义车辆（Software Defined Vehicle, SDV）**平台——这是一个独立、跨车辆的技术栈，在 AAOS 之外运行一个无头的「Core」虚拟机，承载车辆服务包，拥有自己的中间件、SOME/IP 传输以及与 AAOS 映像的网关。我们将从 HAL 层开始，通过系统服务、窗口管理、专用 UI 外壳以及 SDV 服务结构追踪每个垂直领域，全程引用真实源代码并参考实际文件路径。

---
## 62.1 汽车（AAOS）

Android Automotive OS 是 AOSP 中架构层面最具野心的形态适配。与 Android Auto（一种手机投射协议）不同，AAOS 作为主要的车载单元操作系统运行。它控制暖通空调（HVAC）、读取车辆遥测数据、管理面向驾驶员和乘客的多个显示屏、处理与点火相关联的电源状态，并强制执行驾驶员分心限制。核心汽车代码位于：

```
packages/services/Car/           -- CarService and all car-specific system services
packages/apps/Car/               -- Car launcher, SystemUI, Settings, Cluster
hardware/interfaces/automotive/  -- Vehicle HAL, EVS, audio control, CAN
```

### 62.1.1 CarService：中央汽车守护进程

CarService 是一个持久的 Android 服务，负责引导所有汽车特定子系统。其生命周期始于 `CarServiceImpl`，它是实际的 `Service` 子类：

```java
// packages/services/Car/service/src/com/android/car/CarServiceImpl.java

@Keep
public class CarServiceImpl extends ProxiedService {
    public static final String CAR_SERVICE_INIT_TIMING_TAG = "CAR.InitTiming";
    public static final int CAR_SERVICE_INIT_TIMING_MIN_DURATION_MS = 5;

    private ICarImpl mICarImpl;
    private VehicleStub mVehicle;

    @Override
    public void onCreate() {
        // ...
        mVehicle = VehicleStub.newVehicleStub();
        mICarImpl = new ICarImpl.Builder()
                .setServiceContext(this)
                .setBuiltInContext(getBuiltinPackageContext())
                .setVehicle(mVehicle)
                .setSystemInterface(
                        SystemInterface.Builder.defaultSystemInterface(this).build())
                .setVehicleInterfaceName(mVehicleInterfaceName)
                .build();
        mICarImpl.init();
        ServiceManagerHelper.addService("car_service", mICarImpl);
        SystemPropertiesHelper.set("boot.car_service_created", "1");
    }
}
```

关键模式：`CarServiceImpl` 创建一个 `VehicleStub`（连接到车辆 HAL），然后构造 `ICarImpl`，这是客户端连接的 `ICar.Stub` Binder 服务。`car_service` 名称发布到 ServiceManager，使其全局可访问。

`ICarImpl` 是每个独立汽车子系统实例化的地方。构造函数使用 `CarServiceCreator` 辅助类来管理依赖注入和跟踪：

```java
// packages/services/Car/service/src/com/android/car/ICarImpl.java

public class ICarImpl extends ICar.Stub {
    private final VehicleHal mHal;
    private final CarPowerManagementService mCarPowerManagementService;
    private final CarOccupantZoneService mCarOccupantZoneService;
    private final FixedActivityService mFixedActivityService;
    private final CarAudioService mCarAudioService;
    private final CarPropertyService mCarPropertyService;
    private final CarDrivingStateService mCarDrivingStateService;
    private final CarUxRestrictionsManagerService mCarUXRestrictionsService;
    private final InstrumentClusterService mInstrumentClusterService;
    private final ClusterHomeService mClusterHomeService;
    private final CarEvsService mCarEvsService;
    private final GarageModeService mGarageModeService;
    private final CarBluetoothService mCarBluetoothService;
    private final CarUserService mCarUserService;
    private final CarWatchdogService mCarWatchdogService;
    private final CarTelemetryService mCarTelemetryService;
    private final CarActivityService mCarActivityService;
    private final CarOccupantConnectionService mCarOccupantConnectionService;
    private final CarRemoteDeviceService mCarRemoteDeviceService;
    private final CarRemoteAccessService mCarRemoteAccessService;
    // ... approximately 40 services total
}
```

初始化顺序至关重要。HAL 必须在属性服务之前启动，属性服务必须在驾驶状态服务之前启动，而驾驶状态服务则必须在 UX 限制之前启动。`CarServiceCreator.createService()` 方法确保每个服务按构造顺序添加到全局列表中：

```java
// packages/services/Car/service/src/com/android/car/ICarImpl.java

private ICarImpl(Builder builder) {
    // ...
    mHal = constructWithTrace(t, VehicleHal.class,
            () -> new VehicleHal(mContext, builder.mVehicle), allServices);
    mCarPropertyService = carServiceCreator.createService(
            CarPropertyService.class,
            () -> new CarPropertyService.Builder()
                    .setContext(mContext)
                    .setPropertyHalService(mHal.getPropertyHal())
                    .build());
    mCarDrivingStateService = carServiceCreator.createService(
            CarDrivingStateService.class,
            () -> new CarDrivingStateService(mContext, mCarPropertyService));
    mCarOccupantZoneService = carServiceCreator.createService(
            CarOccupantZoneService.class,
            () -> new CarOccupantZoneService(mContext));
    mCarUXRestrictionsService = carServiceCreator.createService(
            CarUxRestrictionsManagerService.class,
            () -> new CarUxRestrictionsManagerService(mContext, mCarDrivingStateService,
                    mCarPropertyService, mCarOccupantZoneService));
    // ...
}
```

下图展示了 CarService 的整体架构：

```mermaid
graph TB
    subgraph "CarService Process"
        CSI["CarServiceImpl<br/>extends ProxiedService"]
        ICI["ICarImpl<br/>extends ICar.Stub"]

        subgraph "Vehicle Abstraction"
            VS[VehicleStub]
            AVS[AidlVehicleStub]
            HVS[HidlVehicleStub]
            FVS[FakeVehicleStub]
        end

        subgraph "HAL Layer"
            VH[VehicleHal]
            PHal[PowerHalService]
            PropHal[PropertyHalService]
            IHal[InputHalService]
            UHal[UserHalService]
            CHal[ClusterHalService]
            EHal[EvsHalService]
        end

        subgraph "Car Services"
            CPS[CarPropertyService]
            CPMS[CarPowerManagementService]
            COZS[CarOccupantZoneService]
            CDSS[CarDrivingStateService]
            CUXS[CarUxRestrictionsService]
            CAS[CarAudioService]
            CBS[CarBluetoothService]
            CUS[CarUserService]
            FAS[FixedActivityService]
            GMS[GarageModeService]
            ICS[InstrumentClusterService]
            CHS[ClusterHomeService]
            CEVS[CarEvsService]
            CTS[CarTelemetryService]
            CWS[CarWatchdogService]
            CACS[CarActivityService]
        end
    end

    subgraph "Hardware"
        VHAL["Vehicle HAL<br/>hardware/interfaces/automotive/vehicle/"]
        EVS_HAL["EVS HAL<br/>Camera subsystem"]
        AC_HAL[AudioControl HAL]
    end

    CSI --> ICI
    ICI --> VS
    VS --> AVS
    VS --> HVS
    VS --> FVS
    ICI --> VH
    VH --> PHal
    VH --> PropHal
    VH --> IHal
    VH --> UHal
    VH --> CHal
    VH --> EHal
    VH --> VS

    CPS --> PropHal
    CPMS --> PHal
    ICS --> CHal
    CHS --> CHal
    CEVS --> EHal

    AVS --> VHAL
    HVS --> VHAL
    CEVS --> EVS_HAL
    CAS --> AC_HAL
```

### 62.1.2 车辆 HAL

车辆 HAL 是 Android 与车辆电子控制单元（ECU）之间的边界。它定义了一个基于属性的抽象：每一条车辆数据（速度、档位、HVAC 温度、门锁状态）都作为 `VehicleProperty` 公开，包含属性 ID、区域 ID、值类型和变更模式。

AIDL 接口定义在：
`hardware/interfaces/automotive/vehicle/aidl/android/hardware/automotive/vehicle/IVehicle.aidl`

```
@VintfStability
interface IVehicle {
    const long INVALID_MEMORY_ID = 0;
    const int MAX_SHARED_MEMORY_FILES_PER_CLIENT = 3;

    VehiclePropConfigs getAllPropConfigs();
    VehiclePropConfigs getPropConfigs(in int[] props);
    void getValues(IVehicleCallback callback, in GetValueRequests requests);
    void setValues(IVehicleCallback callback, in SetValueRequests requests);
    void subscribe(in IVehicleCallback callback, in SubscribeOptions[] options,
            int maxSharedMemoryFileCount);
    void unsubscribe(in IVehicleCallback callback, in int[] propIds);
    void returnSharedMemory(in IVehicleCallback callback, long sharedMemoryId);
    SupportedValuesListResults getSupportedValuesLists(in List<PropIdAreaId> propIdAreaIds);
    MinMaxSupportedValueResults getMinMaxSupportedValue(in List<PropIdAreaId> propIdAreaIds);
    void registerSupportedValueChangeCallback(
            in IVehicleCallback callback, in List<PropIdAreaId> propIdAreaIds);
    void unregisterSupportedValueChangeCallback(
            in IVehicleCallback callback, in List<PropIdAreaId> propIdAreaIds);
}
```

车辆 HAL 中的关键设计决策：

1. **异步操作**：`getValues()` 和 `setValues()` 使用回调而非阻塞返回。这防止了 CarService 因 ECU 通信缓慢而停滞。

2. **大负载的共享内存**：`returnSharedMemory` 机制允许高效传输批量传感器数据，无需重复的 Binder 打包（parceling）。

3. **属性变更模式**：属性可以是 `STATIC`（永不变化，如 VIN 号）、`ON_CHANGE`（事件驱动，如车门状态）或 `CONTINUOUS`（轮询，如车速）。

4. **区域 ID**：属性可以限定到车辆区域。HVAC 温度可能对驾驶员侧和乘客侧有不同的区域 ID。座椅相关属性使用 `VehicleAreaSeat` 位掩码。

在 Java 端，`VehicleHal` 将传入的属性事件分派给专门的 `HalServiceBase` 实现：

```java
// packages/services/Car/service/src/com/android/car/hal/VehicleHal.java

public class VehicleHal implements VehicleHalCallback, CarSystemService {
    private final PowerHalService mPowerHal;
    private final PropertyHalService mPropertyHal;
    private final InputHalService mInputHal;
    private final VmsHalService mVmsHal;
    private final UserHalService mUserHal;
    private final DiagnosticHalService mDiagnosticHal;
    private final ClusterHalService mClusterHalService;
    private final EvsHalService mEvsHal;
    private final TimeHalService mTimeHalService;
    // ...
}
```

每个 `HalServiceBase` 负责订阅它关心的 VHAL 属性，将原始的 `HalPropValue` 事件转换为更高级别的数据，并将该数据路由到相应的 `Car*Service`。

事件分派机制使用专门的 `DispatchList` 类，将事件路由到其专用执行器上的正确 `HalServiceBase`：

```java
// packages/services/Car/service/src/com/android/car/hal/VehicleHal.java

private final class HalEventsDispatchList extends
        DispatchList<HalServiceBase, HalPropValue> {
    @Override
    protected void dispatchToClient(HalServiceBase service,
            List<HalPropValue> events) {
        var eventsCopy = List.copyOf(events);
        var executor = getExecutorForService(service);
        if (executor == null) return;
        executor.execute(() -> {
            service.onHalEvents(eventsCopy);
        });
    }
}

private final class PropertySetErrorDispatchList extends
        DispatchList<HalServiceBase, VehiclePropError> {
    @Override
    protected void dispatchToClient(HalServiceBase service,
            List<VehiclePropError> events) {
        var eventsCopy = List.copyOf(events);
        var executor = getExecutorForService(service);
        if (executor == null) return;
        executor.execute(() -> {
            service.onPropertySetError(eventsCopy);
        });
    }
}
```

订阅系统跟踪每个属性-区域对的速率和可变更新速率（VUR）设置：

```java
// packages/services/Car/service/src/com/android/car/hal/VehicleHal.java

/* package */ static final class HalSubscribeOptions {
    private final int mHalPropId;
    private final int[] mAreaIds;
    private final float mUpdateRateHz;
    private final boolean mEnableVariableUpdateRate;
    private final float mResolution;

    HalSubscribeOptions(int halPropId, int[] areaIds, float updateRateHz,
            boolean enableVariableUpdateRate, float resolution) {
        mHalPropId = halPropId;
        mAreaIds = areaIds;
        mUpdateRateHz = updateRateHz;
        mEnableVariableUpdateRate = enableVariableUpdateRate;
        mResolution = resolution;
    }
}
```

可变更新速率（VUR）是一项重要优化：启用后，VHAL 仅在属性值实际变化超过指定分辨率时才传递事件，即使轮询频率本应触发更频繁的传递。这降低了车速等高频率属性的 CPU 和 Binder 开销。

`VehicleStub` 抽象同时支持 AIDL 和遗留的 HIDL 接口：

```java
// packages/services/Car/service/src/com/android/car/VehicleStub.java

public abstract class VehicleStub {
    public interface SubscriptionClient {
        void subscribe(SubscribeOptions[] options)
                throws RemoteException, ServiceSpecificException;
        void unsubscribe(int prop)
                throws RemoteException, ServiceSpecificException;
        void registerSupportedValuesChange(List<PropIdAreaId> propIdAreaIds);
        void unregisterSupportedValuesChange(List<PropIdAreaId> propIdAreaIds);
    }
    // ...
}
```

具体实现 `AidlVehicleStub` 和 `HidlVehicleStub` 处理协议特定的细节。存在用于测试的 `FakeVehicleStub`（`SimulationVehicleStub`），无需真实硬件。

```mermaid
graph LR
    subgraph "VehicleStub Hierarchy"
        VS["VehicleStub<br/>abstract"]
        AVS[AidlVehicleStub]
        HVS[HidlVehicleStub]
        FVS[FakeVehicleStub]
    end

    subgraph "VHAL Property Model"
        VP["VehicleProperty<br/>ID + AreaID"]
        VT["Value Types<br/>INT32, FLOAT, STRING,<br/>INT32_VEC, MIXED"]
        CM["Change Modes<br/>STATIC, ON_CHANGE,<br/>CONTINUOUS"]
        AT["Area Types<br/>GLOBAL, WINDOW,<br/>MIRROR, SEAT,<br/>DOOR, WHEEL"]
    end

    VS --> AVS
    VS --> HVS
    VS --> FVS
    VP --> VT
    VP --> CM
    VP --> AT
```

### 62.1.3 车辆属性系统

车辆属性系统是应用程序读取和写入车辆数据的主要接口。`CarPropertyService` 通过 `CarPropertyManager` 向应用公开属性：

```java
// packages/services/Car/service/src/com/android/car/CarPropertyService.java
// (Referenced via ICarImpl constructor)

mCarPropertyService = carServiceCreator.createService(
        CarPropertyService.class,
        () -> new CarPropertyService.Builder()
                .setContext(mContext)
                .setPropertyHalService(mHal.getPropertyHal())
                .build());
```

从应用到硬件的属性流程：

```mermaid
sequenceDiagram
    participant App as Application
    participant CPM as CarPropertyManager
    participant CPS as CarPropertyService
    participant PHS as PropertyHalService
    participant VH as VehicleHal
    participant VS as VehicleStub
    participant VHAL as Vehicle HAL (Native)
    participant ECU as Vehicle ECU

    App->>CPM: getProperty(PERF_VEHICLE_SPEED, GLOBAL_AREA)
    CPM->>CPS: getProperty() [Binder IPC]
    CPS->>PHS: getProperty()
    PHS->>VH: get(halPropValue)
    VH->>VS: getValues(callback, requests)
    VS->>VHAL: getValues() [AIDL/HIDL]
    VHAL->>ECU: CAN/LIN bus read
    ECU-->>VHAL: Raw value
    VHAL-->>VS: GetValueResult
    VS-->>VH: Callback with result
    VH-->>PHS: HalPropValue
    PHS-->>CPS: CarPropertyValue
    CPS-->>CPM: CarPropertyValue [Binder]
    CPM-->>App: CarPropertyValue<Float>
```

对于基于订阅的访问（事件驱动属性，如速度或档位），应用注册回调，当 HAL 推送新值时触发：

```mermaid
sequenceDiagram
    participant App as Application
    participant CPM as CarPropertyManager
    participant CPS as CarPropertyService
    participant PHS as PropertyHalService
    participant VH as VehicleHal
    participant VHAL as Vehicle HAL

    App->>CPM: registerCallback(PERF_VEHICLE_SPEED, rate)
    CPM->>CPS: registerListener()
    CPS->>PHS: subscribeProperty()
    PHS->>VH: subscribeProperty()
    VH->>VHAL: subscribe(options)

    Note over VHAL: Vehicle speed changes
    VHAL-->>VH: onPropertyEvent()
    VH-->>PHS: onHalEvents()
    PHS-->>CPS: onPropertyChange()
    CPS-->>CPM: onChangeEvent [Binder callback]
    CPM-->>App: onChangeEvent(CarPropertyValue)
```

### 62.1.4 乘员区域

多区域车辆具有针对不同座位位置的独立显示屏和用户会话。`CarOccupantZoneService` 管理物理座位位置、显示屏、Android 用户和输入设备之间的映射。

```java
// packages/services/Car/service/src/com/android/car/CarOccupantZoneService.java

public final class CarOccupantZoneService extends ICarOccupantZone.Stub
        implements CarServiceBase {

    public static final class DisplayConfig {
        public final int displayType;
        public final int occupantZoneId;
        public final int[] inputTypes;

        DisplayConfig(int displayType, int occupantZoneId, IntArray inputTypes) {
            this.displayType = displayType;
            this.occupantZoneId = occupantZoneId;
            this.inputTypes = inputTypes == null
                    ? EMPTY_INPUT_SUPPORT_TYPES : inputTypes.toArray();
        }
    }

    @VisibleForTesting
    static class OccupantConfig {
        public int userId = CarOccupantZoneManager.INVALID_USER_ID;
        public final ArrayList<DisplayInfo> displayInfos = new ArrayList<>();
        public int audioZoneId = CarAudioManager.INVALID_AUDIO_ZONE;
    }

    /** key : zoneId */
    @GuardedBy("mLock")
    private final SparseArray<OccupantConfig> mActiveOccupantConfigs = new SparseArray<>();

    @GuardedBy("mLock")
    private int mDriverZoneId = OccupantZoneInfo.INVALID_ZONE_ID;
}
```

乘员区域模型有几个关键概念：

- **OccupantZoneInfo**：表示物理座位位置（驾驶员、前排乘客、后排左侧、后排右侧等），每个位置由唯一的区域 ID 标识。

- **DisplayConfig**：将显示类型（主屏、仪表盘、HUD）映射到乘员区域，并指定该显示屏支持哪些输入类型。

- **OccupantConfig**：运行时状态，将区域与 Android 用户 ID、一组显示屏和音频区域关联起来。

```mermaid
graph TB
    subgraph "Occupant Zone Model"
        subgraph "Zone 0: Driver"
            Z0["OccupantZoneInfo<br/>zoneId=0, DRIVER"]
            D0["Display: Main<br/>displayType=MAIN"]
            D1["Display: Cluster<br/>displayType=INSTRUMENT_CLUSTER"]
            U0["User: owner (userId=0)"]
            A0[Audio Zone 0]
        end

        subgraph "Zone 1: Front Passenger"
            Z1["OccupantZoneInfo<br/>zoneId=1, FRONT_PASSENGER"]
            D2["Display: Passenger<br/>displayType=MAIN"]
            U1["User: passenger (userId=10)"]
            A1[Audio Zone 1]
        end

        subgraph "Zone 2: Rear Left"
            Z2["OccupantZoneInfo<br/>zoneId=2, REAR_LEFT"]
            D3["Display: Rear Left<br/>displayType=MAIN"]
            U2["User: child (userId=11)"]
            A2[Audio Zone 2]
        end
    end

    Z0 --> D0
    Z0 --> D1
    Z0 --> U0
    Z0 --> A0

    Z1 --> D2
    Z1 --> U1
    Z1 --> A1

    Z2 --> D3
    Z2 --> U2
    Z2 --> A2
```

该服务监听显示屏变化和用户生命周期事件，以动态重新配置区域：

```java
// packages/services/Car/service/src/com/android/car/CarOccupantZoneService.java

@VisibleForTesting
final UserLifecycleListener mUserLifecycleListener = event -> {
    if (DBG) Slogf.d(TAG, "onEvent(%s)", event);
    boolean isUserSwitching =
            (event.getEventType() == USER_LIFECYCLE_EVENT_TYPE_SWITCHING);
    handleUserChange(isUserSwitching);
};

@VisibleForTesting
final DisplayManager.DisplayListener mDisplayListener =
        new DisplayManager.DisplayListener() {
            @Override
            public void onDisplayAdded(int displayId) {
                handleDisplayChange(displayId);
            }
            @Override
            public void onDisplayRemoved(int displayId) {
                handleDisplayChange(displayId);
            }
            @Override
            public void onDisplayChanged(int displayId) {
                // nothing to do
            }
        };
```

当显示屏被热插拔（例如，连接了后排娱乐屏幕）时，服务重新评估区域到显示屏的映射，并通知所有注册的回调。

`init()` 方法展示了完整的初始化序列：

```java
// packages/services/Car/service/src/com/android/car/CarOccupantZoneService.java

@Override
public void init() {
    Car car = new Car(mContext, /* service= */null, /* handler= */ null);
    CarInfoManager infoManager = new CarInfoManager(car,
            CarLocalServices.getService(CarPropertyService.class));
    int driverSeat = infoManager.getDriverSeat();
    synchronized (mLock) {
        mDriverSeat = driverSeat;
        parseOccupantZoneConfigsLocked();   // Read zone config from RRO
        parseDisplayConfigsLocked();         // Map displays to zones
        handleActiveDisplaysLocked();        // Activate connected displays
        handleAudioZoneChangesLocked();      // Set up audio routing
        handleUserChangesLocked();           // Assign users to zones
    }
    mCarUserService = CarLocalServices.getService(CarUserService.class);
    UserLifecycleEventFilter userEventFilter =
            new UserLifecycleEventFilter.Builder()
                .addEventType(USER_LIFECYCLE_EVENT_TYPE_SWITCHING)
                .addEventType(USER_LIFECYCLE_EVENT_TYPE_STOPPING)
                .build();
    mCarUserService.addUserLifecycleListener(userEventFilter,
            mUserLifecycleListener);
    mDisplayManager.registerDisplayListener(mDisplayListener,
            new Handler(Looper.getMainLooper()));

    CarServiceHelperWrapper.getInstance().runOnConnection(
            () -> doSyncWithCarServiceHelper(
                    /* updateDisplay= */ true, /* updateUser= */ true));
}
```

乘员区域配置从 RRO 配置资源 `config_occupant_zones` 读取。如果此资源为空，服务会自动创建单个驾驶员区域。配置指定每个区域的座位位置、显示类型和输入支持。

配置文件用户分配功能（`mEnableProfileUserAssignmentForMultiDisplay`）允许将不同的 Android 用户配置文件分配给不同的区域。子配置文件可能分配给后排显示屏，而主要用户控制驾驶员显示屏。这需要 `enableProfileUserAssignmentForMultiDisplay` 配置布尔值和 `FEATURE_MANAGED_USERS` 系统功能。

### 62.1.5 仪表盘

仪表盘是方向盘后面的显示屏。AAOS 支持在此显示屏上渲染导航、电话和媒体信息。`InstrumentClusterService` 绑定到供应商提供的渲染服务：

```java
// packages/services/Car/service/src/com/android/car/cluster/InstrumentClusterService.java

@SystemApi
public class InstrumentClusterService implements CarServiceBase, KeyEventListener,
        ClusterNavigationService.ClusterNavigationServiceCallback {

    private static final long RENDERER_SERVICE_WAIT_TIMEOUT_MS = 5000;
    private static final long RENDERER_WAIT_MAX_RETRY = 2;

    private final Context mContext;
    private final CarInputService mCarInputService;
    private final ClusterNavigationService mClusterNavigationService;
    // ...
    @GuardedBy("mLock")
    private IInstrumentCluster mRendererService;
}
```

较新的 `ClusterHomeService` 提供了一种更现代的方法，其中仪表盘显示屏运行完整的 Android 活动（"Cluster Home" 应用），内容通过 `ClusterHalService` 渲染，通过 VHAL 属性传递集群状态。

示例集群应用位于：
`packages/apps/Car/Cluster/ClusterOsDouble/`

此 ClusterOsDouble 作为 Cluster2 框架的测试应用，处理集群 VHAL 属性并执行集群操作系统角色功能。它包括：

- `ClusterOsDoubleActivity` — 显示集群信息的主活动
- `NavStateController` — 处理导航状态显示
- `ClusterViewModel` — 集群数据的 ViewModel
- 用于车辆遥测可视化的传感器集成类

集群渲染流程：

```mermaid
sequenceDiagram
    participant NavApp as Navigation App
    participant CNS as ClusterNavigationService
    participant ICS as InstrumentClusterService
    participant CHS as ClusterHalService
    participant Renderer as Cluster Renderer (Vendor App)
    participant ClusterDisplay as Instrument Cluster Display

    NavApp->>CNS: sendNavigationState(bundle)
    CNS->>ICS: onNavigationStateChanged()
    ICS->>Renderer: IInstrumentClusterNavigation.onNavigationStateChanged() (via getNavigationService())
    Renderer->>ClusterDisplay: Render navigation turn card

    Note over CHS,Renderer: Cluster state changes via VHAL
    CHS-->>ICS: onClusterStateChanged()
    ICS->>Renderer: Update cluster mode
```

### 62.1.6 FixedActivityService

在汽车领域，某些显示屏必须始终显示特定活动。驾驶员的仪表盘必须始终显示集群 UI；后排娱乐屏幕可能始终显示媒体播放器。`FixedActivityService` 保证指定活动始终在给定显示屏的前台运行，如果崩溃或被覆盖，则重新启动。

该服务使用多种监控机制来检测固定活动何时不再可见并需要重新启动：

```java
// packages/services/Car/service/src/com/android/car/am/FixedActivityService.java

/**
 * Monitors top activity for a display and guarantee activity in fixed mode is
 * re-launched if it has crashed or gone to background for whatever reason.
 *
 * This component also monitors the update of the target package and re-launch
 * it once update is complete.
 */
public final class FixedActivityService implements CarServiceBase {

    private static final long RECHECK_INTERVAL_MS = 500;
    private static final int MAX_NUMBER_OF_CONSECUTIVE_CRASH_RETRY = 5;
    private static final long CRASH_FORGET_INTERVAL_MS = 2 * 60 * 1000; // 2 mins

    private static class RunningActivityInfo {
        @NonNull public final Intent intent;
        @NonNull public final Bundle activityOptions;
        @UserIdInt public final int userId;
        public boolean isVisible;
        public boolean isStarted;
        public long lastLaunchTimeMs;
        public int consecutiveRetries;
        public int taskId = INVALID_TASK_ID;
        public int previousTaskId = INVALID_TASK_ID;
        public boolean inBackground;
    }
}
```

该服务维护每个显示屏的 `RunningActivityInfo` 记录。每 500 毫秒重新检查预期活动是否位于顶层。如果活动连续崩溃超过 5 次，则退避。如果没有崩溃持续 2 分钟，则连续重试计数器重置。

监控基础设施非常全面。`FixedActivityService` 注册了四种不同的事件源来检测何时需要干预：

```java
// packages/services/Car/service/src/com/android/car/am/FixedActivityService.java

// 1. Process lifecycle monitoring
private final ProcessObserverCallback mProcessObserver = new ProcessObserverCallback() {
    @Override
    public void onForegroundActivitiesChanged(int pid, int uid,
            boolean foregroundActivities) {
        launchIfNecessary();
    }
    @Override
    public void onProcessDied(int pid, int uid) {
        launchIfNecessary();
    }
};

// 2. Package update monitoring
private final BroadcastReceiver mBroadcastReceiver = new BroadcastReceiver() {
    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent.getAction();
        if (Intent.ACTION_PACKAGE_CHANGED.equals(action)
                || Intent.ACTION_PACKAGE_REPLACED.equals(action)) {
            // Reset crash counter and relaunch
        }
    }
};

// 3. Display state monitoring
private final DisplayListener mDisplayListener = new DisplayListener() {
    @Override
    public void onDisplayChanged(int displayId) {
        launchForDisplay(displayId);
    }
};

// 4. Power state monitoring
private final CarPowerManager.CarPowerStateListener mCarPowerStateListener =
        (state) -> {
    if (state != CarPowerManager.STATE_ON) return;
    // Reset crash counters and relaunch on power on
    launchIfNecessary();
};
```

`mRunningActivities` `SparseArray` 将显示 ID 映射到其 `RunningActivityInfo`。默认容量为 1，针对单个仪表盘的常见情况进行了优化：

```java
// key: displayId
@GuardedBy("mLock")
private final SparseArray<RunningActivityInfo> mRunningActivities =
        new SparseArray<>(/* capacity= */ 1); // default to one cluster only case
```

当 `launchIfNecessary()` 触发时，它检查每个受监视的显示屏，将当前顶层活动与预期活动进行比较，如果不同则调用 `startActivity()`。`RunningActivityInfo` 中的 `activityOptions` Bundle 包含显示 ID 定位信息。

```mermaid
stateDiagram-v2
    [*] --> Monitoring: startFixedActivityModeForDisplay
    Monitoring --> ActivityVisible: Top activity matches
    ActivityVisible --> ActivityGone: Activity crashes/backgrounded
    ActivityGone --> Relaunching: recheck timer fires 500ms
    Relaunching --> ActivityVisible: startActivity succeeds
    Relaunching --> CrashBackoff: consecutiveRetries > 5
    CrashBackoff --> Relaunching: CRASH_FORGET_INTERVAL 2min
    Monitoring --> [*]: stopFixedActivityMode
```

### 62.1.7 CarActivityService

`CarActivityService` 管理跨多个显示屏的活动放置、处理按显示屏启动路由，并提供 `CarSystemUIProxy` 接口，使 Car SystemUI 能够控制任务组织：

```java
// packages/services/Car/service/src/com/android/car/am/CarActivityService.java

public class CarActivityService extends ICarActivityService.Stub
        implements CarServiceBase {
    // Manages per-display task placement, blocking activities for
    // distraction optimization, and SystemUI proxy registration
}
```

该服务与 `CarPackageManagerService` 紧密配合，根据驾驶状态和 UX 限制来强制哪些活动允许在哪些显示屏上运行。

`CarActivityService` 提供了几个关键能力：

1. **特定显示屏的活动启动**：当应用针对特定乘员区域时，服务使用 `ActivityOptions` 将活动路由到正确的显示屏：

    ```java
    // Usage pattern for launching on a specific display:
    ActivityOptions options = ActivityOptions.makeBasic();
    options.setLaunchDisplayId(targetDisplayId);
    context.startActivity(intent, options.toBundle());
    ```

2. **SystemUI 代理注册**：Car SystemUI 通过 `ICarSystemUIProxy` 注册自身为代理，允许服务控制任务展示：

    ```java
    // packages/services/Car/service/src/com/android/car/am/CarActivityService.java
    // (field declarations showing the proxy mechanism)
    // Uses ICarSystemUIProxy and ICarSystemUIProxyCallback
    ```

3. **阻止活动管理**：当非免分心优化的活动在驾驶时尝试显示，服务会拦截并用显示安全消息的阻止活动替换它。显示 ID 通过以下方式传递：

    ```java
    // From the import:
    // import static android.car.content.pm.CarPackageManager.BLOCKING_INTENT_EXTRA_DISPLAY_ID;
    ```

4. **任务镜像和移动**：任务可以在显示屏之间移动（例如，将乘客的导航会话移动到驾驶员的显示屏）。

```mermaid
sequenceDiagram
    participant App as Application
    participant AMS as ActivityManagerService
    participant CAS as CarActivityService
    participant CPMS2 as CarPackageManagerService
    participant CUXS2 as CarUxRestrictionsService
    participant Display as Target Display

    App->>AMS: startActivity(intent, displayId)
    AMS->>CAS: Check display routing
    CAS->>CPMS2: isActivityAllowed(activity, displayId)?
    CPMS2->>CUXS2: getCurrentRestrictions(displayId)

    alt Activity is distraction-optimized
        CUXS2-->>CPMS2: Restrictions OK
        CPMS2-->>CAS: Allowed
        CAS-->>AMS: Proceed
        AMS->>Display: Launch activity
    else Activity is NOT distraction-optimized AND driving
        CUXS2-->>CPMS2: Restrictions ACTIVE
        CPMS2-->>CAS: Blocked
        CAS->>AMS: Launch blocking activity instead
        AMS->>Display: Show blocking UI
    end
```

### 62.1.8 车辆电源管理

汽车电源管理与手机完全不同。汽车的电源状态由车辆的点火系统驱动，而不是用户按下电源按钮。`CarPowerManagementService` 管理电源状态之间的转换：

```java
// packages/services/Car/service/src/com/android/car/power/CarPowerManagementService.java

public class CarPowerManagementService extends ICarPower.Stub implements
        CarServiceBase, PowerHalService.PowerEventListener {

    // Power state constants
    private static final int ACTION_ON_FINISH_SHUTDOWN = 0;
    private static final int ACTION_ON_FINISH_DEEP_SLEEP = 1;
    private static final int ACTION_ON_FINISH_HIBERNATION = 2;

    // Suspend retry with exponential backoff
    private static final long INITIAL_SUSPEND_RETRY_INTERVAL_MS = 10;
    private static final long MAX_RETRY_INTERVAL_MS = 100;

    // Garage mode constraints
    private static final int MIN_GARAGE_MODE_DURATION_MS = 15 * 60 * 1000; // 15 min
}
```

汽车电源状态机：

```mermaid
stateDiagram-v2
    [*] --> WaitForVhal: Boot
    WaitForVhal --> On: VHAL ready
    On --> ShutdownPrepare: AP_POWER_STATE_REQ = SHUTDOWN_PREPARE
    On --> PreShutdownPrepare: PRE_SHUTDOWN_PREPARE
    PreShutdownPrepare --> ShutdownPrepare: Listeners complete
    ShutdownPrepare --> GarageMode: canPostpone=true
    ShutdownPrepare --> Shutdown: canPostpone=false
    GarageMode --> DeepSleep: Garage tasks complete + DEEP_SLEEP requested
    GarageMode --> Hibernation: HIBERNATION requested
    GarageMode --> Shutdown: SHUTDOWN requested
    DeepSleep --> WaitForVhal: Resume from suspend
    Hibernation --> WaitForVhal: Resume from hibernate
    Shutdown --> [*]: Power off

    note right of GarageMode
        Runs deferred tasks:
        App updates,
        Data sync,
        Optimization jobs
    end note
```

电源策略系统控制每种状态下哪些硬件组件通电。例如，在深度睡眠期间，显示屏和音频可能关闭，但蜂窝调制解调器保持开启以进行远程访问：

```java
// packages/services/Car/service/src/com/android/car/power/CarPowerManagementService.java

private static final String WIFI_STATE_FILENAME = "wifi_state";
private static final String TETHERING_STATE_FILENAME = "tethering_state";
private static final String COMPONENT_STATE_MODIFIED = "forcibly_disabled";
private static final String COMPONENT_STATE_ORIGINAL = "original";
```

电源策略定义与原生电源策略守护进程交互，位置为：
`android.frameworks.automotive.powerpolicy.internal.ICarPowerPolicySystemNotification`

### 62.1.9 车库模式

车库模式是驾驶员关闭点火开关后但车辆完全关闭之前的时间段。在此窗口期间，AAOS 执行维护任务：

```java
// packages/services/Car/service/src/com/android/car/garagemode/GarageModeService.java

/**
 * Main service container for car Garage Mode.
 * Garage Mode enables idle time in cars.
 */
public class GarageModeService implements CarServiceBase {
    private final GarageModeController mController;
    // ...
}
```

`GarageModeController` 是车库模式的大脑，实现 `ICarPowerStateListener` 以响应电源状态转换：

```java
// packages/services/Car/service/src/com/android/car/garagemode/GarageModeController.java

public class GarageModeController extends ICarPowerStateListener.Stub {
    private final GarageMode mGarageMode;
    private CarPowerManagementService mCarPowerService;

    public void init() {
        mCarPowerService = CarLocalServices.getService(
                CarPowerManagementService.class);
        mCarPowerService.registerInternalListener(GarageModeController.this);
        mGarageMode.init();
    }

    @Override
    public void onStateChanged(int state, long expirationTimeMs) {
        switch (state) {
            case CarPowerManager.STATE_SHUTDOWN_CANCELLED:
                resetGarageMode(null);
                break;
            case CarPowerManager.STATE_SHUTDOWN_ENTER:
            case CarPowerManager.STATE_SUSPEND_ENTER:
            case CarPowerManager.STATE_HIBERNATION_ENTER:
                resetGarageMode(() -> {
                    mCarPowerService.completeHandlingPowerStateChange(state,
                            GarageModeController.this);
                });
                break;
            case CarPowerManager.STATE_SHUTDOWN_PREPARE:
                initiateGarageMode(
                        () -> mCarPowerService.completeHandlingPowerStateChange(
                                state, GarageModeController.this));
                break;
            default:
                break;
        }
    }
}
```

关键状态转换是 `STATE_SHUTDOWN_PREPARE`，它触发 `initiateGarageMode()`。当车库模式完成（所有作业完成或超时到期）时，它调用 `completeHandlingPowerStateChange()` 以通知电源服务可以继续实际关闭或挂起。

控制器与 `JobScheduler` 协调，以运行具有 `REQUIRE_DEVICE_IDLE` 约束的延迟作业。OEM 通过系统属性 `android.car.garagemodeduration` 配置最大车库模式持续时间。强制执行的最小持续时间为 15 分钟，以确保为关键更新留出足够时间。

车库模式还处理边缘情况：

- `STATE_SHUTDOWN_CANCELLED`：如果驾驶员在关闭准备期间重新打开点火开关，车库模式会立即取消。

- `STATE_SUSPEND_ENTER` / `STATE_HIBERNATION_ENTER`：深度睡眠与休眠的不同路径，两者都需要在继续之前进行车库模式清理。

- 完成回调模式确保电源状态机在车库模式正确清理之前不会继续。

```mermaid
sequenceDiagram
    participant Ignition as Vehicle Ignition
    participant VHAL as Vehicle HAL
    participant CPMS as CarPowerManagementService
    participant GMS as GarageModeService
    participant GMC as GarageModeController
    participant JS as JobScheduler

    Ignition->>VHAL: Ignition OFF
    VHAL->>CPMS: AP_POWER_STATE_REQ = SHUTDOWN_PREPARE
    CPMS->>GMS: enterGarageMode()
    GMS->>GMC: enterGarageMode()
    GMC->>JS: Schedule deferred jobs

    Note over GMC,JS: Jobs run: app updates, data sync, optimization

    GMC-->>GMS: All jobs complete / timeout
    GMS-->>CPMS: Garage mode finished
    CPMS->>VHAL: AP_POWER_STATE_REPORT = DEEP_SLEEP_ENTRY
    Note over VHAL: System enters deep sleep
```

### 62.1.10 汽车音频多区域架构

汽车音频本质上比手机音频更复杂。一辆车可能拥有独立的扬声器区域，供驾驶员、乘客和后座使用，每个区域播放不同的媒体。`CarAudioService` 通过音频区域抽象来管理这一点：

```mermaid
graph TB
    subgraph "Car Audio Architecture"
        subgraph "Apps"
            NavAudio["Navigation Audio<br/>Turn-by-turn"]
            MediaD["Media Player<br/>Driver zone"]
            MediaP["Media Player<br/>Passenger zone"]
            Phone["Phone Audio<br/>Driver zone"]
        end

        subgraph "CarAudioService"
            ZM["Zone Manager<br/>Route audio by zone"]
            FG["Focus Group<br/>Per-zone focus"]
            DG["Duck Group<br/>Cross-zone ducking"]
        end

        subgraph "AudioControl HAL"
            AC["AudioControl<br/>hardware/interfaces/<br/>automotive/audiocontrol/"]
        end

        subgraph "Speaker Zones"
            SZ0["Driver Speakers<br/>Audio Zone 0"]
            SZ1["Passenger Speakers<br/>Audio Zone 1"]
            SZ2["Rear Speakers<br/>Audio Zone 2"]
        end
    end

    NavAudio --> ZM
    MediaD --> ZM
    MediaP --> ZM
    Phone --> ZM
    ZM --> FG
    ZM --> DG
    ZM --> AC
    AC --> SZ0
    AC --> SZ1
    AC --> SZ2
```

音频区域映射到乘员区域，因此每位乘客都能获得独立的音量控制和音频焦点。驾驶员区域中的导航音频可以降低驾驶员音乐的音量，而不会影响乘客的音频。

### 62.1.11 驾驶员分心与 UX 限制

AAOS 通过限制驾驶时的 UI 复杂性来强制执行安全。`CarDrivingStateService` 监控车辆速度和档位以确定汽车是停放、怠速还是行驶中。`CarUxRestrictionsManagerService` 将驾驶状态转换为应用必须遵守的具体 UX 限制：

```mermaid
graph LR
    CPS["CarPropertyService<br/>PERF_VEHICLE_SPEED<br/>GEAR_SELECTION"] --> CDSS["CarDrivingStateService<br/>PARKED / IDLING / MOVING"]
    CDSS --> CUXRS[CarUxRestrictionsService]
    CUXRS --> UXR["UX Restrictions<br/>NO_TEXT_INPUT<br/>NO_FILTERING<br/>LIMIT_STRING_LENGTH<br/>NO_VIDEO<br/>LIMIT_CONTENT"]
    UXR --> Apps["Applications<br/>must check restrictions"]
    UXR --> CPMS2["CarPackageManagerService<br/>blocks non-compliant activities"]
```

当驾驶状态为 `MOVING` 时，未标记为免分心优化的活动会被阻止，并替换为告知用户的阻止活动。

### 62.1.12 汽车专属 SystemUI

AAOS 将手机 SystemUI 替换为汽车特定变体，位于：
`packages/apps/Car/SystemUI/`

该变体将状态栏替换为汽车特定的系统栏，添加 HVAC 控制、为多区域音频定制的音量控制以及用于多用户车辆的用户选择器。

```java
// packages/apps/Car/SystemUI/src/com/android/systemui/car/systembar/CarSystemBar.java

@SysUISingleton
public class CarSystemBar implements CoreStartable {
    private final CarSystemBarController mCarSystemBarController;

    @Inject
    public CarSystemBar(CarSystemBarController carSystemBarController) {
        mCarSystemBarController = carSystemBarController;
    }

    @Override
    public void start() {
        mCarSystemBarController.init();
    }
}
```

Car SystemUI 通过 `CarServiceProvider` 连接到 CarService：

```java
// packages/apps/Car/SystemUI/src/com/android/systemui/car/CarServiceProvider.java

@Singleton
public class CarServiceProvider {
    @Inject
    public CarServiceProvider(@CarSysUIDumpable Context context) {
        mCar = Car.createCar(mContext, null, Car.CAR_WAIT_TIMEOUT_DO_NOT_WAIT,
                (car, ready) -> {
                    synchronized (mCarLock) {
                        synchronized (mListeners) {
                            mIsCarReady = ready;
                            mCar = car;
                            if (ready) {
                                for (CarServiceOnConnectedListener listener : mListeners) {
                                    listener.onConnected(mCar);
                                }
                            }
                        }
                    }
                });
    }
}
```

关键 Car SystemUI 组件：

| 组件 | 目录 | 用途 |
|-----------|-----------|---------|
| 系统栏 | `car/systembar/` | 带有汽车特定按钮的导航栏替换 |
| HVAC 面板 | `car/hvac/` | 气候控制覆盖层 |
| 音量 UI | `car/volume/` | 多区域音频音量控制 |
| 用户选择器 | `car/userpicker/` | 切换车辆乘员用户 |
| 锁屏 | `car/keyguard/` | 汽车特定锁屏 |
| 通知 | `car/notification/` | 汽车通知处理 |
| 状态图标 | `car/statusicon/` | 车辆状态指示器 |

HVAC 模块演示了 Car SystemUI 如何与车辆属性集成：

```
packages/apps/Car/SystemUI/src/com/android/systemui/car/hvac/
  HvacButtonController.java       -- Handles HVAC button interactions
  HvacPanelOverlayViewMediator.java -- Manages HVAC panel visibility
  HvacView.java                    -- Base HVAC view
  HvacPanelView.java               -- Full HVAC panel layout
  TemperatureControlView.java      -- Temperature adjustment widget
  referenceui/
    FanSpeedBar.java               -- Fan speed control
    FanDirectionButtons.java       -- Air direction buttons
```

### 62.1.13 汽车启动器

汽车启动器与手机启动器显著不同。它提供了一个专为大尺寸触摸屏设计且尽量减少分心的主屏幕：

```
packages/apps/Car/Launcher/
  libs/
    appgrid/lib/src/com/android/car/carlauncher/
      AppLauncherUtils.java            -- App listing and filtering
      AppItem.java                     -- Data model for launcher items
      LauncherItemDiffCallback.java    -- Efficient list updates
      recyclerview/
        AppGridAdapter.java            -- Grid display adapter
        AppGridLayoutManager.java      -- Car-specific grid layout
  docklib/src/com/android/car/docklib/
    events/DockEventsReceiver.java     -- Dock state handling
    task/DockTaskStackChangeListener.java -- Task stack monitoring
```

Car Launcher 与手机 Launcher3 有以下几个根本不同点：

1. **无主屏幕小部件**：汽车主屏幕强调快速应用访问和基本信息（地图、媒体），而不是可定制的小部件网格。

2. **基于底座的导航**：底部的底座提供对导航、电话、媒体和应用网格的持久访问。

3. **任务栈感知**：`DockTaskStackChangeListener` 监控任务栈，使底座状态与实际运行的内容保持同步。

4. **包过滤**：`AppLauncherUtils` 在驾驶限制激活时过滤应用列表，仅显示免分心优化的应用。

5. **多显示屏感知**：启动器必须考虑活动在不同显示屏（驾驶员与乘客）上启动的情况，并相应调整其行为。

```mermaid
graph TB
    subgraph "Car Launcher Components"
        subgraph HomeScreen["Home Screen"]
            Maps["Maps Card<br/>Always visible"]
            Media["Media Card<br/>Now playing"]
            AppGrid["App Grid<br/>Filtered by UX state"]
        end

        subgraph DockGroup["Dock"]
            NavBtn[Navigation]
            PhoneBtn[Phone]
            MediaBtn[Media]
            GridBtn[All Apps]
        end

        subgraph Infra["Infrastructure"]
            ALU["AppLauncherUtils<br/>App filtering"]
            DER["DockEventsReceiver<br/>Dock state"]
            TSL["DockTaskStackChangeListener<br/>Task monitoring"]
        end
    end

    DockGroup --> HomeScreen
    Infra --> HomeScreen
    Infra --> DockGroup
```

启动器列出的许多应用都是针对 Android-for-Cars 应用库编写的“模板化”汽车应用，它们运行在独立的宿主进程中，而不是绘制自己的 UI。Android 17 将该宿主捆绑为预构建：`packages/apps/Car/TemplatesPrebuilt/Android.bp` 声明了一个名为 `CarAppHost` 的 `android_app_import`，用于 `CarAppHost.apk`，它使用平台签名安装（`certificate: "platform"`）并且是特权应用。AOSP 中没有宿主的源代码；该项目只提供导入二进制 APK 的构建胶水，因此 AAOS 构建会拉入该宿主而不构建它。

### 62.1.14 外部视图系统（EVS）

外部视图系统提供基于摄像头的功能，如后视、环视和泊车辅助。EVS HAL 定义在：
`hardware/interfaces/automotive/evs/`

它同时支持 AIDL（当前）和 HIDL（遗留 1.1）接口。CarService 中的 `CarEvsService` 管理摄像头生命周期、显示路由，并与乘员区域系统集成以确定应显示摄像头画面的显示屏。

### 62.1.15 汽车 HAL 目录结构

完整的汽车 HAL 接口集：

```
hardware/interfaces/automotive/
  vehicle/       -- Vehicle property abstraction (AIDL + HIDL 2.0)
  evs/           -- Exterior View System cameras
  audiocontrol/  -- Multi-zone audio routing
  can/           -- CAN bus interface
  ivn_android_device/  -- In-Vehicle Networking
  occupant_awareness/  -- Occupant detection (presence, attention)
  remoteaccess/        -- Remote wake and task execution
```

### 62.1.16 产品配置

汽车产品构建通过以下位置的 makefile 配置：
`packages/services/Car/car_product/build/`

```makefile
# packages/services/Car/car_product/build/car.mk

PRODUCT_PACKAGES += \
    Bluetooth \
    CarActivityResolver \
    CarDeveloperOptions \
    CarSettingsIntelligence \
    CarManagedProvisioning \
    StatementService \
    SystemUpdater

PRODUCT_PROPERTY_OVERRIDES += \
    ro.carrier=unknown \
    ro.hardware.type=automotive
```

属性 `ro.hardware.type=automotive` 是告诉框架这是汽车构建的基本标志。整个系统的功能标志、SEPolicy 和覆盖配置都基于此属性进行分支。

运行时资源覆盖（RROs）自定义外观和感觉：

```
packages/services/Car/car_product/rro/
  CarSystemUIRRO/         -- SystemUI visual overrides
  DriveModeSportRRO/      -- Sport driving mode theme
  DriveModeEcoRRO/        -- Eco driving mode theme
  overlay-config/
    androidRRO/           -- Framework resource overrides
    SettingsProviderRRO/  -- Default settings values
    TelecommRRO/          -- Telecom UI adjustments
  oem-design-tokens/
    OEMDesignTokenRRO/    -- OEM visual design tokens
```

---
## 62.2 Android TV

Android TV 将 Android 转化为 10 英尺用户界面（10-foot UI）体验。框架的扩展集中在三个方面：用于管理广播和 HDMI 信源的「TV 输入框架（TV Input Framework，TIF）」、用于设备协调的 HDMI-CEC 控制，以及专为 D-pad 导航和画中画（Picture-in-Picture，PIP）设计的特殊窗口系统。

### 62.2.1 TV 输入框架（TIF）架构

TV 输入框架是 Android TV 的基石。它将 TV 输入信源——内置调谐器、HDMI 端口、IP 流和第三方输入——抽象为统一的模型。关键系统服务是 `TvInputManagerService`：

```java
// frameworks/base/services/core/java/com/android/server/tv/TvInputManagerService.java

public final class TvInputManagerService extends SystemService {
    private static final String TAG = "TvInputManagerService";
    private static final String DVB_DIRECTORY = "/dev/dvb";
    // ...
}
```

TIF 包含四个层次：

```mermaid
graph TB
    subgraph "Application Layer"
        TVApp[TV App / Live TV]
        TVView["TvView<br/>android.media.tv.TvView"]
        TIM["TvInputManager<br/>Client API"]
    end

    subgraph "Framework Layer"
        TIMS["TvInputManagerService<br/>System Service"]
        TIHM["TvInputHardwareManager<br/>Hardware input routing"]
        TIH["TvInputHal<br/>Native HAL bridge"]
        TRMS["TunerResourceManagerService<br/>Tuner resource arbitration"]
    end

    subgraph "Provider Layer"
        TIS1["TvInputService<br/>Built-in Tuner"]
        TIS2["TvInputService<br/>HDMI Input"]
        TIS3["TvInputService<br/>IP TV Provider"]
        TIS4["TvInputService<br/>Third-party"]
    end

    subgraph "HAL Layer"
        TVHAL["tv_input HAL<br/>hardware/interfaces/tv/input/"]
        TunerHAL["Tuner HAL<br/>hardware/interfaces/tv/tuner/"]
        CECHAL["CEC HAL<br/>hardware/interfaces/tv/cec/"]
    end

    TVApp --> TVView
    TVView --> TIM
    TIM --> TIMS
    TIMS --> TIHM
    TIHM --> TIH
    TIMS --> TIS1
    TIMS --> TIS2
    TIMS --> TIS3
    TIMS --> TIS4
    TIH --> TVHAL
    TIS1 --> TunerHAL
    TIHM --> CECHAL
    TIMS --> TRMS
```

### 62.2.2 TvInputService

`TvInputService` 是所有 TV 输入提供者必须扩展的抽象基类。它遵循与 `InputMethodService` 类似的模式——每个提供者作为绑定服务（bound service）运行，按需创建会话（session）：

```java
// frameworks/base/media/java/android/media/tv/TvInputService.java

public abstract class TvInputService extends Service {
    public static final String SERVICE_INTERFACE = "android.media.tv.TvInputService";
    public static final String SERVICE_META_DATA = "android.media.tv.input";

    // Priority hint use case types for tuner resource management
    @IntDef(prefix = "PRIORITY_HINT_USE_CASE_TYPE_",
            value = {PRIORITY_HINT_USE_CASE_TYPE_BACKGROUND,
                     PRIORITY_HINT_USE_CASE_TYPE_SCAN,
                     PRIORITY_HINT_USE_CASE_TYPE_PLAYBACK,
                     PRIORITY_HINT_USE_CASE_TYPE_LIVE,
                     PRIORITY_HINT_USE_CASE_TYPE_RECORD})
    public @interface PriorityHintUseCaseType {}
}
```

每个 `TvInputService` 创建处理单个调谐请求的 `Session` 对象。会话生命周期如下：

```mermaid
sequenceDiagram
    participant User as User
    participant TVApp as TV Application
    participant TvView as TvView
    participant TIMS as TvInputManagerService
    participant TIS as TvInputService
    participant Session as TvInputService.Session

    User->>TVApp: Select channel
    TVApp->>TvView: tune(inputId, channelUri)
    TvView->>TIMS: createSession(inputId)
    TIMS->>TIS: Bind to service
    TIS->>Session: onCreateSession()
    Session-->>TIMS: Session created
    TIMS->>Session: onSetSurface(surface)
    TIMS->>Session: onTune(channelUri)
    Session->>Session: Start decoding/rendering
    Session-->>TvView: Video frames on surface

    Note over Session: Channel change
    User->>TVApp: Next channel
    TVApp->>TvView: tune(inputId, newChannelUri)
    TvView->>TIMS: tune(sessionToken, newChannelUri)
    TIMS->>Session: onTune(newChannelUri)
```

`TvInputService` 在清单文件中使用 `BIND_TV_INPUT` 权限声明自身：

```xml
<service android:name=".MyTvInputService"
    android:permission="android.permission.BIND_TV_INPUT">
    <intent-filter>
        <action android:name="android.media.tv.TvInputService" />
    </intent-filter>
    <meta-data android:name="android.media.tv.input"
        android:resource="@xml/tv_input" />
</service>
```

### 62.2.3 TvInputManagerService 内部机制

深入分析 `TvInputManagerService`，该服务管理每个用户的状态并处理 DVB 设备发现：

```java
// frameworks/base/services/core/java/com/android/server/tv/TvInputManagerService.java

public final class TvInputManagerService extends SystemService {
    private static final String DVB_DIRECTORY = "/dev/dvb";

    // DVB frontend device patterns:
    // Format 1: /dev/dvb%d.frontend%d
    // Format 2: /dev/dvb/adapter%d/frontend%d
    private static final Pattern sFrontEndDevicePattern =
            Pattern.compile("^dvb([0-9]+)\\.frontend([0-9]+)$");
    private static final Pattern sAdapterDirPattern =
            Pattern.compile("^adapter([0-9]+)$");
    private static final Pattern sFrontEndInAdapterDirPattern =
            Pattern.compile("^frontend([0-9]+)$");

    private final TvInputHardwareManager mTvInputHardwareManager;
    private final UserManager mUserManager;

    @GuardedBy("mLock")
    private int mCurrentUserId = UserHandle.USER_SYSTEM;
    @GuardedBy("mLock")
    private String mOnScreenInputId = null;
    @GuardedBy("mLock")
    private SessionState mOnScreenSessionState = null;

    // Per-user state management
    @GuardedBy("mLock")
    private final SparseArray<UserState> mUserStates = new SparseArray<>();
    @GuardedBy("mLock")
    private final Map<String, SessionState> mSessionIdToSessionStateMap =
            new HashMap<>();

    private HdmiControlManager mHdmiControlManager = null;
    private HdmiTvClient mHdmiTvClient = null;
    private MediaQualityManager mMediaQualityManager = null;
}
```

服务构造函数初始化 HDMI-CEC 集成：

```java
// frameworks/base/services/core/java/com/android/server/tv/TvInputManagerService.java

public TvInputManagerService(Context context) {
    super(context);
    mTvInputHardwareManager = new TvInputHardwareManager(context,
            new HardwareListener());
    mHdmiControlManager = mContext.getSystemService(HdmiControlManager.class);
    if (mHdmiControlManager != null) {
        mHdmiTvClient = mHdmiControlManager.getTvClient();
    }
    // ...
}

@Override
public void onStart() {
    publishBinderService(Context.TV_INPUT_SERVICE, new BinderService());
    // Register for CEC active source management:
    // Monitors SCREEN_ON/SCREEN_OFF to claim active source status
}
```

当 TV 唤醒时，服务发送延迟消息以声明 CEC 活动源（active source）状态。如果 TV 切换输入或重新进入睡眠状态，该消息会被取消，从而避免不必要的 CEC 流量。

### 62.2.4 TvInputHardwareManager

`TvInputHardwareManager` 桥接框架与物理 TV 输入硬件。它管理 HDMI 端口连接、路由音频/视频，并跟踪基于硬件的 TV 输入：

```java
// frameworks/base/services/core/java/com/android/server/tv/TvInputHardwareManager.java

class TvInputHardwareManager implements TvInputHal.Callback {
    private final TvInputHal mHal = new TvInputHal(this);

    @GuardedBy("mLock")
    private final SparseArray<Connection> mConnections = new SparseArray<>();
    @GuardedBy("mLock")
    private final List<TvInputHardwareInfo> mHardwareList = new ArrayList<>();
    @GuardedBy("mLock")
    private final List<HdmiDeviceInfo> mHdmiDeviceList = new ArrayList<>();
    /* A map from a device ID to the matching TV input ID. */
    @GuardedBy("mLock")
    private final SparseArray<String> mHardwareInputIdMap = new SparseArray<>();
    /* A map from a HDMI logical address to the matching TV input ID. */
    @GuardedBy("mLock")
    private final SparseArray<String> mHdmiInputIdMap = new SparseArray<>();
}
```

当 HDMI 设备连接或断开时，硬件管理器从 HDMI-CEC 服务接收回调并相应更新输入列表。这实现了自动输入信源发现——当用户插入蓝光播放器时，它会作为 TV 输入出现，无需手动配置。

### 62.2.5 调谐器资源管理器

`TunerResourceManagerService` 在竞争客户端之间仲裁对有限硬件调谐器资源（前端、解复用器、LNB、CAS 会话）的访问：

```java
// frameworks/base/services/core/java/com/android/server/tv/
//   tunerresourcemanager/TunerResourceManagerService.java

public class TunerResourceManagerService extends SystemService
        implements IBinder.DeathRecipient {
    public static final int INVALID_CLIENT_ID = -1;
    private static final int MAX_CLIENT_PRIORITY = 1000;
}
```

资源管理器使用优先级系统。直播电视观看的优先级高于后台录制。当高优先级客户端需要已在使用中的调谐器时，资源管理器可以从低优先级客户端回收该资源：

```mermaid
graph TB
    subgraph "Tuner Resources"
        FE["Frontend Resources<br/>DVB-T, DVB-S, ATSC, etc."]
        DMX["Demux Resources<br/>TS demultiplexing"]
        LNB["LNB Resources<br/>Satellite dish control"]
        CAS["CAS Sessions<br/>Conditional access / DRM"]
        CICAM["CI-CAM Resources<br/>Common Interface modules"]
    end

    subgraph "Clients by Priority"
        LIVE["Live TV Playback<br/>Priority: HIGH"]
        REC["Recording<br/>Priority: MEDIUM"]
        SCAN["Channel Scan<br/>Priority: MEDIUM"]
        BG["Background Tasks<br/>Priority: LOW"]
    end

    subgraph "Tuner Resource Manager"
        TRM[TunerResourceManagerService]
        PRI["Priority Arbitration<br/>foreground > background<br/>use-case hints"]
        RCL["Resource Reclaim<br/>IResourcesReclaimListener"]
    end

    LIVE --> TRM
    REC --> TRM
    SCAN --> TRM
    BG --> TRM
    TRM --> PRI
    PRI --> RCL
    TRM --> FE
    TRM --> DMX
    TRM --> LNB
    TRM --> CAS
    TRM --> CICAM
```

该服务管理的资源类型：

```
frameworks/base/services/core/java/com/android/server/tv/tunerresourcemanager/
  FrontendResource.java    -- Tuner frontend (demodulator) resources
  DemuxResource.java       -- Demultiplexer resources
  LnbResource.java         -- Low-noise block (satellite) resources
  CasResource.java         -- Conditional Access System resources
  CiCamResource.java       -- Common Interface CAM resources
  ClientProfile.java       -- Client registration and priority
  UseCasePriorityHints.java -- Use-case to priority mapping
  TunerResourceBasic.java  -- Base resource class
```

### 62.2.6 HDMI-CEC

消费电子控制（Consumer Electronics Control，CEC）允许 HDMI 连接的设备相互控制。当你打开电视时，CEC 可以自动打开已连接的条形音箱并切换输入。CEC HAL 定义在：
`hardware/interfaces/tv/cec/1.0/IHdmiCec.hal`

```
interface IHdmiCec {
    addLogicalAddress(CecLogicalAddress addr) generates (Result result);
    clearLogicalAddress();
    getPhysicalAddress() generates (Result result, uint16_t addr);
    sendMessage(CecMessage message) generates (SendMessageResult result);
    setCallback(IHdmiCecCallback callback);
    getCecVersion() generates (int32_t version);
    getVendorId() generates (uint32_t vendorId);
    getPortInfo() generates (vec<HdmiPortInfo> infos);
    setOption(OptionKey key, bool value);
    setLanguage(string language);
    enableAudioReturnChannel(int32_t portId, bool enable);
    isConnected(int32_t portId) generates (bool status);
};
```

Java 侧的 CEC 实现位于 HDMI 控制服务中：

```
frameworks/base/services/core/java/com/android/server/hdmi/
  HdmiCecLocalDeviceTv.java      -- TV-type CEC device implementation
  HdmiCecLocalDevice.java        -- Base CEC device
  HdmiCecMessage.java            -- CEC message representation
  HdmiCecMessageBuilder.java     -- Message construction helpers
  HdmiControlService.java        -- Main HDMI control service
  HdmiCecStandbyModeHandler.java -- Standby mode CEC handling
  ActiveSourceHandler.java       -- Active source switching
  DeviceSelectActionFromTv.java  -- Device selection flow
  RoutingControlAction.java      -- Input routing
  ArcInitiationActionFromAvr.java -- Audio Return Channel setup
  NewDeviceAction.java           -- New device discovery
```

`HdmiCecLocalDeviceTv` 表示 CEC 通信中的 TV 端点：

```java
// frameworks/base/services/core/java/com/android/server/hdmi/HdmiCecLocalDeviceTv.java

public class HdmiCecLocalDeviceTv extends HdmiCecLocalDevice {
    // Whether ARC is available. "true" means ARC is established between
    // TV and AVR as audio receiver.
    @ServiceThreadOnly
    private boolean mArcEstablished = false;

    // Stores whether ARC feature is enabled per port.
    private final SparseBooleanArray mArcFeatureEnabled = new SparseBooleanArray();
}
```

用于“一键播放”（用户按下蓝光遥控器上的播放键）的 CEC 消息流程：

```mermaid
sequenceDiagram
    participant BluRay as Blu-ray Player
    participant CEC_BUS as CEC Bus
    participant TV_HAL as TV CEC HAL
    participant HDMI_SVC as HdmiControlService
    participant TV_DEV as HdmiCecLocalDeviceTv
    participant TIMS as TvInputManagerService
    participant TVApp as TV Application

    BluRay->>CEC_BUS: <Active Source> (physical addr)
    BluRay->>CEC_BUS: <Image View On>
    CEC_BUS->>TV_HAL: CEC message received
    TV_HAL->>HDMI_SVC: onCecMessageReceived()
    HDMI_SVC->>TV_DEV: handleActiveSource()
    TV_DEV->>TIMS: Switch to HDMI input
    TIMS->>TVApp: Input state changed
    TVApp->>TVApp: Switch to Blu-ray input

    Note over TV_DEV: If TV was in standby
    TV_DEV->>TV_DEV: handleImageViewOn()
    TV_DEV->>TV_DEV: Wake up display
```

### 62.2.7 TV HAL 接口

完整的 TV HAL 接口：

```
hardware/interfaces/tv/
  input/          -- TV input hardware abstraction
  cec/
    1.0/          -- CEC HAL v1.0 (HIDL)
      IHdmiCec.hal
      IHdmiCecCallback.hal
      types.hal
    1.1/          -- CEC HAL v1.1 (HIDL, adds CEC 2.0)
      IHdmiCec.hal
      IHdmiCecCallback.hal
      types.hal
  hdmi/           -- HDMI connection management
  tuner/          -- Digital TV tuner HAL (AIDL)
    aidl/         -- Frontends, demuxes, filters, DVRs
  mediaquality/   -- Media quality processing HAL
```

调谐器 HAL（基于 AIDL）提供了全面的数字电视栈：

```mermaid
graph TB
    subgraph "Tuner HAL Components"
        FE["Frontend<br/>Demodulation<br/>DVB-T/S/C, ATSC,<br/>ISDB, DTMB"]
        DMX["Demux<br/>TS Demultiplexing<br/>PID filtering"]
        FILT["Filters<br/>Section, PES,<br/>Audio, Video,<br/>Record, Download"]
        DVR["DVR<br/>Playback from<br/>file/Record to file"]
        DESC["Descrambler<br/>CA decryption"]
        LNB2["LNB<br/>Satellite dish<br/>control"]
    end

    FE --> DMX
    DMX --> FILT
    FILT --> DVR
    DESC --> DMX
    LNB2 --> FE
```

### 62.2.8 TV 画中画（PIP）

Android TV 拥有自己专为大屏幕体验量身定制的 PIP 实现。与手机 PIP（显示一个小的浮动窗口）不同，TV PIP 将次要内容放置在适合慵懒体验的固定位置：

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/tv/TvPipController.java

public class TvPipController implements PipTransitionController.PipTransitionCallback,
        TvPipBoundsController.PipBoundsListener, TvPipMenuController.Delegate,
        DisplayController.OnDisplaysChangedListener, ConfigurationChangeListener,
        UserChangeListener {
    private static final String TAG = "TvPipController";
}
```

TV PIP 实现包括：

```
frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/tv/
  TvPipController.java            -- Main PIP controller for TV
  TvPipBoundsState.java           -- PIP window position/size state
  TvPipBoundsAlgorithm.java       -- Position calculation for TV layout
  TvPipBoundsController.java      -- Coordinates bounds changes
  TvPipMenuController.java        -- PIP overlay menu (play/close/etc.)
  TvPipMenuView.java              -- Menu visual layout
  TvPipNotificationController.java -- Notification when PIP is active
  TvPipTransition.java            -- Animations for PIP enter/exit
  TvPipAction.java                -- PIP action definitions
  TvPipCustomAction.java          -- App-provided custom actions
  TvPipActionsProvider.java       -- Action list management
  TvPipSystemAction.java          -- System-level PIP actions
  TvPipBackgroundView.java        -- Dimmed background behind PIP
  TvPipInterpolators.java         -- Animation curves
  TvPipMenuEduTextDrawer.java     -- Educational tooltip rendering
```

`TvPipController` 维护了一个清晰的状态机用于 PIP 生命周期：

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/tv/TvPipController.java

@Retention(RetentionPolicy.SOURCE)
@IntDef(prefix = {"STATE_"}, value = {
        STATE_NO_PIP,
        STATE_PIP,
        STATE_PIP_MENU,
})
public @interface State {}

private static final int STATE_NO_PIP = 0;   // No PIP window
private static final int STATE_PIP = 1;       // PIP at normal position
private static final int STATE_PIP_MENU = 2;  // PIP menu open, window centered

static final String ACTION_SHOW_PIP_MENU =
        "com.android.wm.shell.pip.tv.notification.action.SHOW_PIP_MENU";
static final String ACTION_CLOSE_PIP =
        "com.android.wm.shell.pip.tv.notification.action.CLOSE_PIP";
static final String ACTION_MOVE_PIP =
        "com.android.wm.shell.pip.tv.notification.action.MOVE_PIP";
static final String ACTION_TOGGLE_EXPANDED_PIP =
        "com.android.wm.shell.pip.tv.notification.action.TOGGLE_EXPANDED_PIP";
static final String ACTION_TO_FULLSCREEN =
        "com.android.wm.shell.pip.tv.notification.action.FULLSCREEN";
```

TV PIP 状态机：

```mermaid
stateDiagram-v2
    [*] --> STATE_NO_PIP
    STATE_NO_PIP --> STATE_PIP: App enters PIP mode
    STATE_PIP --> STATE_PIP_MENU: User presses select on PIP
    STATE_PIP_MENU --> STATE_PIP: Menu dismissed
    STATE_PIP_MENU --> STATE_NO_PIP: User closes PIP
    STATE_PIP --> STATE_NO_PIP: App exits PIP
    STATE_PIP_MENU --> [*]: ACTION_TO_FULLSCREEN returns to full screen

    note right of STATE_PIP
        Window at corner position,
        D-pad left/right to select PIP,
        Background content visible
    end note

    note right of STATE_PIP_MENU
        Window moves to center,
        Scaled up slightly,
        Action buttons visible,
        Background dimmed
    end note
```

控制器与大量组件协作。构造函数接受超过 20 个依赖项，展示了 TV PIP 管理的复杂性：

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/tv/TvPipController.java

private TvPipController(
        Context context,
        ShellInit shellInit,
        ShellController shellController,
        TvPipBoundsState tvPipBoundsState,
        PipDisplayLayoutState pipDisplayLayoutState,
        TvPipBoundsAlgorithm tvPipBoundsAlgorithm,
        TvPipBoundsController tvPipBoundsController,
        PipTransitionState pipTransitionState,
        PipAppOpsListener pipAppOpsListener,
        PipTaskOrganizer pipTaskOrganizer,
        PipTransitionController pipTransitionController,
        TvPipMenuController tvPipMenuController,
        PipMediaController pipMediaController,
        TvPipNotificationController pipNotificationController,
        TaskStackListenerImpl taskStackListener,
        PipParamsChangedForwarder pipParamsChangedForwarder,
        DisplayController displayController,
        WindowManagerShellWrapper wmShellWrapper,
        Handler mainHandler,
        ShellExecutor mainExecutor) {
    // ... initialization of all components
}
```

TV PIP 与手机 PIP 的主要区别：

- 位置通常是固定的角落，不可由用户拖动
- 菜单通过 D-pad 访问，而非触摸手势
- 后台内容变暗以避免视觉竞争
- 操作包括菜单中显著显示的媒体控制（播放/暂停）
- 基于广播的操作（`ACTION_SHOW_PIP_MENU`、`ACTION_CLOSE_PIP`）允许通知系统远程控制 PIP

`TvPipModule` 提供 Dagger 依赖注入：

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/pip/TvPipModule.java

@Module(includes = {
        WMShellBaseModule.class,
        Pip1SharedModule.class})
public abstract class TvPipModule {
    @WMSingleton
    @Provides
    static Optional<Pip> providePip(
            Context context,
            ShellInit shellInit,
            ShellController shellController,
            TvPipBoundsState tvPipBoundsState,
            // ... many dependencies
    ) { /* ... */ }
}
```

### 62.2.9 D-pad 导航

Android TV 使用 D-pad（方向键）导航而非触摸。这从根本上改变了框架中的焦点管理方式。关键基础设施包括：

1. **焦点搜索算法**：`View.focusSearch()` 使用 `FocusFinder` 确定用户按下上/下/左/右时哪个视图应获得焦点。
2. **触摸模式**：TV 设备始终处于“非触摸”模式。视图必须显式处理焦点状态绘制（焦点环、高亮）。
3. **BrowseFragment / Leanback 库**：`androidx.leanback` 库提供预构建的、针对 D-pad 导航优化的 UI 组件：`BrowseFragment`、`DetailsFragment`、`SearchFragment`、`PlaybackFragment`。
4. **声音反馈**：D-pad 按键会触发可听的点击声以提供空间反馈。

```mermaid
graph LR
    subgraph "D-pad Input Flow"
        Remote["TV Remote<br/>D-pad"]
        InputReader["InputReader<br/>KeyEvent"]
        WMS["WindowManagerService<br/>Key dispatch"]
        FocusedWindow["Focused Window<br/>ViewRootImpl"]
        FocusFinder["FocusFinder<br/>Next focus calculation"]
        NewFocus["New Focused View<br/>Highlight drawn"]
    end

    Remote --> InputReader
    InputReader --> WMS
    WMS --> FocusedWindow
    FocusedWindow --> FocusFinder
    FocusFinder --> NewFocus
```

### 62.2.10 TvSettings

Android TV 使用专门的设置应用，而非标准的手机设置应用。TV 设置应用（`packages/apps/TvSettings/`——通常为厂商定制）提供了适合 D-pad 控制的侧边栏导航模式，具有大字体和高对比度的视觉设计。

TV 特有设置包括：

- **输入管理**：HDMI 输入命名和排序
- **显示与声音**：分辨率、HDR、音频输出（HDMI ARC、蓝牙等）
- **CEC 控制**：启用/禁用 HDMI-CEC、一键播放、系统音频
- **屏幕保护（Daydream）**：环境模式显示（照片、时钟等）
- **无障碍**：大字体、高对比度、TalkBack 导航

为了让 OEM TV 应用（如 TvSettings 和调谐器应用）在不持有完整平台签名权限的情况下访问平台能力，TV 形态设备附带了一个精简的系统 API 桥接库 `java_sdk_library com.android.libraries.tv.tvsystem`（`frameworks/opt/tv/tvsystem/`），该库通过隐藏的系统 API（如 `TvUserManager`、`TvAudioManager`、`TvWifiManager` 和 `TvPackageInstaller`）暴露了 TV 风格的 shim。

### 62.2.11 TV 互动应用框架

TV 互动应用框架扩展了 TIF，以支持混合广播/宽带（HBB-TV）、互动广告和双屏体验：

```
frameworks/base/services/core/java/com/android/server/tv/interactive/
  TvInteractiveAppManagerService.java
```

该服务管理 `TvInteractiveAppService` 实例，这些实例可以在 TV 视频流之上叠加互动内容，并响应广播信号和互联网数据。

### 62.2.12 媒体质量 HAL

媒体质量 HAL（`hardware/interfaces/tv/mediaquality/`）支持 TV 特定的视频处理功能：

- 画面模式预设（标准、影院、鲜艳、游戏）
- 动态背光控制
- 内容自适应处理
- 环境光背光调节

```java
// frameworks/base/media/java/android/media/quality/AmbientBacklightSettings.java
// -- TV ambient backlight configuration
// frameworks/base/media/java/android/media/quality/AmbientBacklightEvent.java
// -- Ambient backlight event notifications
```

---
## 62.3 Wear OS

Wear OS 针对手腕佩戴设备对 Android 进行了适配，这些设备具有微小的圆形显示屏、极端的电池限制，以及以 glanceable 信息为中心的用户界面范式。虽然 Wear OS 的大部分专有实现位于 AOSP 之外（在 Google Play Services for Wear 中），但框架层面的适配在基础平台中可见。

### 62.3.1 圆形显示屏支持

最显眼的 Wear 适配是支持圆形显示屏。框架提供了几种机制：

**圆形屏幕的窗口 Inset**

`WindowInsets` 系统通过 `WindowInsets.isRound()` 报告显示屏是否为圆形。应用使用它来调整内边距，以确保内容不会被弧形边缘裁剪：

```mermaid
graph TB
    subgraph "Round Display Handling"
        Display["Round Display<br/>diameter: 390px"]
        Insets["WindowInsets<br/>isRound()=true"]
        WIC["WatchViewStub /<br/>BoxInsetLayout"]
        SafeArea["Safe Content Area<br/>Inscribed square"]
    end

    Display --> Insets
    Insets --> WIC
    WIC --> SafeArea
```

`BoxInsetLayout`（来自 Wear 支持库）自动对子视图应用 inset，确保内容保持在圆形显示屏的内接矩形内。如果没有此功能，边缘的内容将被裁剪或无法阅读。

**配置报告**

框架为 Wear 设备报告 `Configuration.UI_MODE_TYPE_WATCH`。这使得应用和系统可以分支行为：

```java
int uiMode = context.getResources().getConfiguration().uiMode;
boolean isWatch = (uiMode & Configuration.UI_MODE_TYPE_MASK)
        == Configuration.UI_MODE_TYPE_WATCH;
```

资源限定符（`-watch`、`-round`、`-notround`）支持按显示形状覆盖尺寸、布局和可绘制对象。

### 62.3.2 Ambient Mode（环境模式）与 Always-On Display（常亮显示）

Wear 设备支持环境模式，在该模式下表盘持续可见但处于低功耗状态。这涉及：

1. **降低刷新率**：显示屏降至 1 Hz 或更低的更新率。
2. **有限调色板**：屏幕切换至灰度或有限颜色模式，以减少 OLED 像素功耗。
3. **简化渲染**：表盘从全彩交互模式切换为简化的环境渲染。

`AmbientModeSupport` 类（来自 Wear 支持库）提供了生命周期回调：

```mermaid
stateDiagram-v2
    [*] --> Interactive: Wrist raise / tap
    Interactive --> Ambient: Timeout / wrist down
    Ambient --> Interactive: Wrist raise / tap
    Ambient --> Off: Extended inactivity
    Off --> Interactive: Button press / wrist raise

    note right of Interactive
        Full color rendering,
        Full frame rate,
        Touch input active,
        Sensor sampling active
    end note

    note right of Ambient
        Simplified rendering,
        1 Hz refresh,
        Grayscale / low color,
        No touch input,
        Reduced sensor sampling
    end note
```

### 62.3.3 烧屏保护

手表上的 OLED 显示屏如果静态像素持续点亮，容易产生烧屏。框架通过以下方式实现烧屏保护：

1. **像素偏移**：在环境模式下，整个显示内容会周期性地（大约每分钟）偏移几个像素。这在 WindowManager 层面处理。
2. **仅轮廓渲染**：环境模式下的表盘使用轮廓数字而非填充形状，减少点亮的像素数量。
3. **低位环境**：某些显示屏支持真正的低位模式，每个像素要么全开要么全关（无抗锯齿），进一步降低烧屏风险。

表盘框架通过 `WatchFaceService` 暴露烧屏保护信息：

```mermaid
graph LR
    subgraph "Burn-in Protection Strategies"
        PS["Pixel Shift<br/>Content moves<br/>periodically"]
        OL["Outline Rendering<br/>No solid fills<br/>in ambient"]
        LB["Low-bit Mode<br/>1-bit per pixel<br/>no anti-aliasing"]
        TC["Time Limiting<br/>Screen off after<br/>extended ambient"]
    end

    subgraph "Implementation Points"
        WM["WindowManager<br/>Applies pixel offset"]
        WFS["WatchFaceService<br/>Ambient drawing mode"]
        DP["Display Policy<br/>Screen timeout"]
    end

    PS --> WM
    OL --> WFS
    LB --> WFS
    TC --> DP
```

### 62.3.4 表盘框架

表盘是最具特色的 Wear UI 元素。框架定义了一个 `WatchFaceService`，它扩展了 `WallpaperService`，以提供始终可见、持续更新的表盘渲染：

表盘生命周期：

```mermaid
sequenceDiagram
    participant WFS as WatchFaceService
    participant Engine as Engine (WallpaperService.Engine)
    participant Canvas as Canvas / GL Surface
    participant WM as WindowManager
    participant AMS as AmbientModeSupport

    Note over WFS: Service starts
    WFS->>Engine: onCreateEngine()
    Engine->>Canvas: onSurfaceCreated()
    Engine->>Engine: onDraw() [interactive mode]

    Note over AMS: User lowers wrist
    AMS->>Engine: onEnterAmbient(burnInProtection)
    Engine->>Canvas: Draw simplified face
    Engine->>Engine: Reduce update frequency to 1/min

    Note over AMS: User raises wrist
    AMS->>Engine: onExitAmbient()
    Engine->>Canvas: Draw full interactive face
    Engine->>Engine: Resume normal update frequency

    Note over WM: Burn-in protection active
    WM->>WM: Apply pixel shift offset
```

表盘的 complications（显示天气、步数、电量等的小数据展示）通过 Complication API 提供：

```mermaid
graph TB
    subgraph "Watch Face Complications"
        WF["Watch Face<br/>WatchFaceService"]
        CP1["Complication Provider 1<br/>Weather"]
        CP2["Complication Provider 2<br/>Step Count"]
        CP3["Complication Provider 3<br/>Battery"]
        CP4["Complication Provider 4<br/>Next Calendar Event"]
    end

    subgraph "Complication Types"
        SHORT["SHORT_TEXT<br/>72F"]
        LONG["LONG_TEXT<br/>Meeting at 2:00 PM"]
        ICON["ICON<br/>Small icon"]
        RANGE["RANGED_VALUE<br/>Progress arc"]
        IMG["SMALL_IMAGE<br/>Photo or icon"]
    end

    WF --> CP1
    WF --> CP2
    WF --> CP3
    WF --> CP4

    CP1 --> SHORT
    CP2 --> SHORT
    CP3 --> RANGE
    CP4 --> LONG
```

### 62.3.5 Tiles API

Wear OS 的 Tiles 提供可一览的信息面，用户可从表盘滑动切换。与完整活动不同，Tiles 使用布局 DSL 声明式定义，并由 `TileService` 更新：

```mermaid
graph LR
    subgraph "Tiles Architecture"
        TS["TileService<br/>Provider app"]
        TR["TileRenderer<br/>Layout rendering"]
        TH["Tile Host<br/>System UI"]
    end

    subgraph "Tile Lifecycle"
        REQ["onTileRequest()"]
        RES["onResourcesRequest()"]
        UPD["Update interval<br/>or user swipe"]
    end

    TH --> REQ
    REQ --> TS
    TS --> RES
    RES --> TR
    TR --> TH
    UPD --> REQ
```

Tiles 使用基于 protobuf 的布局模式构建：

- **LayoutElement**：Row、Column、Box、Spacer、Image、Text、Arc
- **TimelineEntry**：Tiles 可以定义基于时间的布局，自动切换
- **Clickable**：元素可以触发动作（启动活动、发送消息）

### 62.3.6 简化的窗口管理

与手机相比，Wear OS 显著简化了窗口系统：

1. **单任务模型**：一次只显示一个活动。不支持分屏、自由形式或画中画。
2. **无导航栏**：系统返回手势由物理按钮或滑动手势处理，而非屏幕按钮。
3. **简化的最近应用**：最近应用列表要么不存在，要么是一个简单的垂直滚动，而非手机风格的全览。
4. **减少显示区域**：没有传统意义上的状态栏。通知以从底部滑入的卡片形式出现。

```mermaid
graph TB
    subgraph "Phone Windowing"
        PStatusBar[Status Bar]
        PContent[App Content Area]
        PNavBar[Navigation Bar]
        PSplit[Split Screen Support]
        PPip[PIP Support]
        PFreeform[Freeform Windows]
    end

    subgraph "Wear Windowing"
        WFace["Watch Face<br/>always behind"]
        WContent["Single App<br/>full screen"]
        WNotif["Notification Cards<br/>swipe up"]
        WTiles["Tiles<br/>swipe left/right"]
    end

    subgraph "Simplifications"
        NoSplit[No split screen]
        NoPip[No PIP]
        NoFreeform[No freeform]
        NoNavBar[No navigation bar]
    end
```

### 62.3.7 可穿戴设备的电池优化

Wear OS 采用了超越标准 Android 的激进电池优化措施：

1. **手腕放下时进入休眠**：当加速度计检测到手臂放下时，设备进入休眠状态的速度比手机快得多。
2. **网络效率**：可穿戴设备优先通过连接的手机（蓝牙代理）路由网络请求，而非使用自身的 Wi-Fi 或蜂窝无线电，从而大幅节省电量。
3. **传感器批处理**：传感器批量读取数据并突发传递，而非持续传递，使处理器在批次之间可以休眠。
4. **减少后台活动**：Wear 上的 `JobScheduler` 约束更严格，允许的并发后台服务更少。
5. **就寝模式**：一种特殊模式，在睡眠时间段禁用常亮显示、通知和抬腕唤醒。

```mermaid
graph TB
    subgraph "Wear Battery Optimization Stack"
        subgraph "Hardware Level"
            OLED["OLED Display<br/>Per-pixel power control"]
            ULP["Ultra-Low-Power<br/>Co-processor"]
            BLE["Bluetooth LE<br/>Low-energy comms"]
        end

        subgraph "Framework Level"
            AOD["Always-On Display<br/>1Hz update, grayscale"]
            BIP["Burn-in Protection<br/>Pixel shifting"]
            DOZE["Aggressive Doze<br/>Wrist-down trigger"]
            BATCH["Sensor Batching<br/>Periodic bulk delivery"]
            PROXY["BT Network Proxy<br/>Route through phone"]
        end

        subgraph "App Level"
            COMP["Complications<br/>Push updates, not poll"]
            TILES["Tiles<br/>Declarative, no Activity"]
            AMBI["Ambient Mode<br/>Simplified rendering"]
        end
    end

    OLED --> AOD
    ULP --> DOZE
    BLE --> PROXY
    AOD --> AMBI
    DOZE --> BATCH
```

### 62.3.8 Wear 特定的资源限定符与配置

Wear 设备使用一套全面的资源限定符来适配布局：

| 限定符 | 值 | 用途 |
|--------|------|-------|
| `-watch` | N/A | 应用于手表设备 |
| `-round` | N/A | 圆形显示形状 |
| `-notround` | N/A | 方形或矩形显示 |
| `UI_MODE_TYPE_WATCH` | 6 | 配置 UI 模式 |
| `smallestScreenWidthDp` | ~180-220dp | 典型手表屏幕尺寸 |

框架报告几个特定于手表的配置值：

```java
// Configuration checks in framework code:
boolean isWatch = (config.uiMode & Configuration.UI_MODE_TYPE_MASK)
        == Configuration.UI_MODE_TYPE_WATCH;

// Screen shape check:
boolean isRound = config.isScreenRound();

// Typical watch display metrics:
// 390x390 pixels at ~300+ dpi for round
// 320x320 pixels at ~280 dpi for smaller models
```

针对圆形显示屏的布局适配遵循特定模式：

```mermaid
graph TB
    subgraph "Round Display Layout Strategy"
        subgraph "Full Circle"
            FC["Total display area<br/>pi * r^2"]
        end
        subgraph "Safe Rectangle"
            SR["Inscribed square<br/>side = diameter / sqrt(2)<br/>~70.7% of diameter"]
        end
        subgraph "Content Zones"
            CZ1["Center: primary content<br/>Full readable area"]
            CZ2["Edges: decorative only<br/>Arc progress, bezels"]
        end
    end

    FC --> SR
    SR --> CZ1
    FC --> CZ2
```

针对 Wear 的应用必须考虑到圆形显示屏边缘附近约 30% 的屏幕区域会被部分裁剪。`BoxInsetLayout` 和弧形文本 API 有助于自动管理这一约束。

### 62.3.9 可穿戴传感框架

AOSP 包含一个针对可穿戴设备的特定传感能力框架：

```
frameworks/base/services/core/java/com/android/server/wearable/
  WearableSensingManagerService.java      -- System service
  WearableSensingManagerPerUserService.java -- Per-user management
  RemoteWearableSensingService.java       -- Remote service connection
  WearableSensingSecureChannel.java       -- Secure data channel
  WearableSensingShellCommand.java        -- Debug shell commands
```

```java
// frameworks/base/core/java/android/app/wearable/WearableSensingManager.java
// -- Client API for wearable sensing

// frameworks/base/core/java/android/service/wearable/WearableSensingService.java
// -- Service that processes wearable sensor data
```

可穿戴传感框架提供了一个安全通道，用于处理来自可穿戴传感器的敏感健康和活动数据。它支持：

- 加速度计和陀螺仪数据用于活动识别
- 心率和 SpO2 监测
- 跌倒检测算法
- 上下文感知的泛在计算

```mermaid
graph TB
    subgraph "Wearable Sensing Architecture"
        Sensors["Wearable Sensors<br/>Accel, Gyro, HR, SpO2"]
        WSS["WearableSensingService<br/>On-device processing"]
        SC["Secure Channel<br/>WearableSensingSecureChannel"]
        WSMS["WearableSensingManagerService<br/>System service"]
        WSM["WearableSensingManager<br/>Client API"]
        App[Health/Fitness App]
    end

    Sensors --> WSS
    WSS --> SC
    SC --> WSMS
    WSMS --> WSM
    WSM --> App
```

---
## 62.4 形态因素定制点

在三种形态因素中，核心架构设计思路是：AOSP 不使用编译时的 `#ifdef` 分支。相反，定制通过运行时覆盖层（runtime overlays）、Dagger 模块替换、产品配置和抽象层来实现。本节详细列出了具体的定制点。

### 62.4.1 SystemUI 变体

SystemUI 是外观上定制程度最高的组件。AOSP 提供了三种变体：

```
frameworks/base/packages/SystemUI/       -- Phone/tablet SystemUI (default)
packages/apps/Car/SystemUI/              -- Automotive SystemUI
(vendor-specific)/TvSystemUI/            -- TV SystemUI (vendor-provided)
```

电话形态的 SystemUI 是默认版本，功能最为丰富。汽车形态的 SystemUI 被完全替换为汽车专用的 UI 组件。电视形态的 SystemUI 通常更简单，专注于最小化的通知系统和设置访问。

选择在构建时通过产品配置来决定：

```makefile
# For automotive builds:
PRODUCT_PACKAGES += CarSystemUI
# Instead of the default:
# PRODUCT_PACKAGES += SystemUI
```

### 62.4.2 WMShell 模块变体

窗口管理器 Shell（Window Manager Shell）为不同形态因素提供了 Dagger 模块变体。基础模块是共享的，形态因素特定的模块堆叠在其之上：

```
frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/
  WMShellBaseModule.java       -- Shared dependencies (all form factors)
  WMShellModule.java           -- Phone/tablet specific
  TvWMShellModule.java         -- TV specific
  WMShellConcurrencyModule.java -- Thread pool configuration
```

`TvWMShellModule` 替换了电视特定的实现：

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/
//   TvWMShellModule.java

@Module(includes = {TvPipModule.class})
public class TvWMShellModule {

    @WMSingleton
    @Provides
    @DynamicOverride
    static StartingWindowTypeAlgorithm provideStartingWindowTypeAlgorithm() {
        return new TvStartingWindowTypeAlgorithm();
    }

    @WMSingleton
    @Provides
    @DynamicOverride
    static SplitScreenController provideSplitScreenController(/* ... */) {
        return new TvSplitScreenController(/* ... */);
    }
}
```

`TvWMShellModule` 所做的关键替换：

| 组件 | 电话 | 电视 |
|-----------|-------|----|
| StartingWindowTypeAlgorithm | Default（默认） | TvStartingWindowTypeAlgorithm |
| SplitScreenController（分屏控制器） | SplitScreenController | TvSplitScreenController |
| PIP（画中画） | Pip1Module / Pip2Module | TvPipModule |
| PIP Controller（画中画控制器） | PipController | TvPipController |
| PIP Bounds（画中画边界） | PipBoundsAlgorithm | TvPipBoundsAlgorithm |

```mermaid
graph TB
    subgraph "WMShell Module Architecture"
        BASE["WMShellBaseModule<br/>Shared infrastructure"]

        subgraph "Form Factor Modules"
            PHONE["WMShellModule<br/>Phone/Tablet"]
            TV["TvWMShellModule<br/>TV"]
            AUTO["Car uses separate<br/>SystemUI entirely"]
        end

        subgraph "PIP Modules"
            PIP1["Pip1Module<br/>Phone PIP v1"]
            PIP2["Pip2Module<br/>Phone PIP v2"]
            TVPIP["TvPipModule<br/>TV PIP"]
        end
    end

    BASE --> PHONE
    BASE --> TV
    PHONE --> PIP1
    PHONE --> PIP2
    TV --> TVPIP
```

### 62.4.3 设备覆盖层（运行时资源覆盖）

运行时资源覆盖（Runtime Resource Overlay, RRO）是在不修改源代码的情况下实现视觉和行为定制的主要机制。每种形态因素都广泛使用 RRO：

**汽车形态 RRO：**
```
packages/services/Car/car_product/rro/
  CarSystemUIRRO/             -- SystemUI visual overrides
  DriveModeSportRRO/          -- Sport mode visuals
  DriveModeEcoRRO/            -- Eco mode visuals
  overlay-config/
    androidRRO/               -- Framework defaults
    SettingsProviderRRO/      -- Settings provider defaults
    CertInstallerRRO/         -- Certificate installer
    TelecommRRO/              -- Telecom UI
  oem-design-tokens/
    OEMDesignTokenRRO/        -- OEM design system tokens
    OEMDesignTokenFrameworkResRRO/  -- Framework token overlays
    OEMDesignTokenCarUiPluginRRO/   -- Car UI plugin tokens
```

**远端显示 RRO**（用于副屏幕）：
```
packages/services/Car/car_product/distant_display/rro/
  distant_display_rro.mk
  MediashellRRO/
  CarServiceRRO/
  DriverUiRRO/
```

RRO 的工作原理是在运行时覆盖资源值，而无需修改目标 APK。一个覆盖包声明了它覆盖的目标包和资源：

```xml
<!-- Example: CarSystemUIRRO/AndroidManifest.xml -->
<manifest>
    <overlay android:targetPackage="com.android.systemui"
             android:isStatic="true"
             android:priority="10" />
</manifest>
```

然后覆盖层可以替换目标包中的任何资源——颜色、尺寸、布局、字符串、布尔值等。这就是 OEM 如何在不派生 SystemUI 源代码的情况下定制汽车 UI 外观和感觉的方式。

### 62.4.4 产品配置

产品配置是形态因素选择的起点。构建系统读取 Makefile 变量以决定包含哪些包、覆盖层和属性。

**汽车形态产品配置：**

```makefile
# packages/services/Car/car_product/build/car_base.mk
# packages/services/Car/car_product/build/car.mk

# Key automotive properties:
PRODUCT_PROPERTY_OVERRIDES += \
    ro.hardware.type=automotive

# Key automotive packages:
PRODUCT_PACKAGES += \
    CarService \
    CarSystemUI \
    CarLauncher \
    CarSettings
```

`car_product/build/` 目录层级：

| 文件 | 用途 |
|------|---------|
| `car.mk` | 所有汽车构建的公共包 |
| `car_base.mk` | 基础产品定义 |
| `car_product.mk` | 完整产品包 |
| `car_system.mk` | 系统分区包 |
| `car_system_ext.mk` | 系统扩展包 |
| `car_vendor.mk` | 供应商分区包 |
| `car_generic_system.mk` | 通用系统映像 |

**电视形态产品配置**通常包括：

```makefile
# (vendor-specific or device-specific makefile)
PRODUCT_PROPERTY_OVERRIDES += \
    ro.hardware.type=tv

PRODUCT_PACKAGES += \
    TvSettings \
    TvSystemUI \
    TvProvider \
    TvLauncher
```

**穿戴形态产品配置**通常包括：

```makefile
# (vendor-specific)
PRODUCT_PROPERTY_OVERRIDES += \
    config.override_forced_orient=true \
    config.override_forced_orient_value=0

# Watch-specific features
PRODUCT_PACKAGES += \
    WearSettings \
    ClockworkHome \
    WearSystemUI
```

### 62.4.5 功能标志和配置

除了属性和覆盖层之外，形态因素的行为还通过以下方式控制：

1. **PackageManager 功能标志**：每种形态因素在 `system/etc/permissions/` 中声明功能：

```xml
<!-- Automotive -->
<feature name="android.hardware.type.automotive" />

<!-- TV -->
<feature name="android.software.leanback" />
<feature name="android.hardware.type.television" />

<!-- Wear -->
<feature name="android.hardware.type.watch" />
```

2. **配置资源**：`frameworks/base/core/res/res/values/config.xml` 包含数百个可配置的值。形态因素覆盖层会更改这些值：

```xml
<!-- Example: config_supportsPictureInPicture -->
<!-- Phone: true, Watch: false -->
<!-- config_hasAutomotiveDock: true for automotive -->
```

3. **SELinux 策略**：每种形态因素都有特定的 SELinux 策略：

```
packages/services/Car/car_product/sepolicy/  -- Automotive SEPolicy
```

### 62.4.6 OEM 如何按形态因素进行定制

任何形态因素的 OEM 定制堆栈都遵循分层模式：

```mermaid
graph TB
    subgraph "Customization Stack (Bottom to Top)"
        AOSP["AOSP Base<br/>frameworks/base, packages/"]
        FF["Form Factor Layer<br/>packages/services/Car/<br/>TV/Wear framework additions"]
        PROD["Product Configuration<br/>device/vendor/product.mk<br/>Package selection, properties"]
        RRO["Runtime Resource Overlays<br/>Visual customization<br/>Default value overrides"]
        OEM_APK["OEM Replacement APKs<br/>Custom Launcher, SystemUI<br/>Custom Settings"]
        VENDOR["Vendor Partition<br/>HAL implementations<br/>Proprietary services"]
    end

    AOSP --> FF
    FF --> PROD
    PROD --> RRO
    RRO --> OEM_APK
    OEM_APK --> VENDOR
```

按形态因素划分的具体 OEM 定制模式：

**汽车形态 OEM 定制：**

- 自定义 `IVehicle` HAL 实现，映射到其特定的 ECU 协议
- 由 `InstrumentClusterService` 绑定的自定义仪表盘渲染器
- 通过 Car SystemUI 上的 RRO 实现自定义 HVAC 控制面板
- 带有品牌特定小部件的自定义车载启动器
- 用于品牌一致视觉标识的 OEM 设计令牌（design tokens）
- 通过 AudioControl HAL 实现自定义音频路由

**电视形态 OEM 定制：**

- 针对专有调谐器硬件的自定义 `TvInputService` 实现
- 带有品牌特定内容推荐的自定义电视启动器
- 针对其特定设备生态系统的自定义 CEC 行为
- 通过 Media Quality HAL 实现画质处理
- 自定义遥控器集成

**穿戴形态 OEM 定制：**

- 自定义表盘包
- 用于健康功能的自定义传感器实现
- 用于设备特定功能的自定义磁贴
- 针对特定硬件的电池优化调优
- 用于设备传感器的自定义复杂功能提供程序

### 62.4.7 跨形态因素的多显示架构

多显示支持在不同形态因素之间差异很大：

```mermaid
graph TB
    subgraph "Phone"
        PD1[Primary Display]
        PD2[Optional: Cast / External]
    end

    subgraph "Automotive"
        AD1[Driver Main Display]
        AD2[Instrument Cluster]
        AD3[Passenger Display]
        AD4[Rear Seat Left]
        AD5[Rear Seat Right]
        AD6[HUD Display]
    end

    subgraph "TV"
        TD1["Main TV Output<br/>HDMI"]
        TD2["Optional PIP<br/>Same display, separate task"]
    end

    subgraph "Wear"
        WD1["Single Round Display<br/>Always-on capable"]
    end
```

汽车形态具有最复杂的多显示需求，这就是为什么乘员分区系统（occupant zone system）仅存在于 Car 框架中。电视形态通过单个显示器上的画中画（PIP）处理多内容。穿戴形态拥有最简单的模型，只有一个小的单显示器。

### 62.4.8 服务注册差异

每种形态因素在 `SystemServer` 启动期间注册不同的系统服务：

```mermaid
graph TB
    subgraph "Common Services (All Form Factors)"
        AMS[ActivityManagerService]
        WMS[WindowManagerService]
        PMS[PackageManagerService]
        IPMS[InputMethodManagerService]
        NMS[NotificationManagerService]
    end

    subgraph "Automotive Additional Services"
        CS["CarService<br/>~40 internal services"]
        OAS[OccupantAwarenessService]
        VHAL_S[Vehicle HAL Service]
    end

    subgraph "TV Additional Services"
        TIMS2[TvInputManagerService]
        TRMS2[TunerResourceManagerService]
        HDMI[HdmiControlService]
    end

    subgraph "TV Optional Library Services<br/>(com.android.libraries.tv.tvsystem)"
        TVWS["TvWatchdogService<br/>(not started by SystemServer)"]
    end

    subgraph "Wear Additional Services"
        WSMS2[WearableSensingManagerService]
        ACM[AmbientContextManagerService]
    end
```

这些服务根据设备功能有条件地启动：

```java
// Automotive: started when ro.hardware.type == automotive
// CarService is started as a persistent service

// TV: started when this is a TV device (isTv = leanback feature) OR
// the FEATURE_LIVE_TV feature is present -- NOT gated on FEATURE_LEANBACK alone
// (frameworks/base/services/java/com/android/server/SystemServer.java)
if (isTv || pm.hasSystemFeature(PackageManager.FEATURE_LIVE_TV)) {
    mSystemServiceManager.startService(TvInputManagerService.class);
}

// HDMI-CEC: started on TV devices
if (pm.hasSystemFeature(PackageManager.FEATURE_HDMI_CEC)) {
    // HdmiControlService starts
}

// TunerResourceManagerService: gated on FEATURE_TUNER
if (pm.hasSystemFeature(PackageManager.FEATURE_TUNER)) {
    // TunerResourceManagerService starts
}
```

### 62.4.9 输入模型差异

每种形态因素都有根本不同的输入模型：

```mermaid
graph TB
    subgraph "Phone Input"
        Touch[Multi-touch Screen]
        Gesture["System Gestures<br/>Back, Home, Recents"]
        VoiceP[Voice Assistant]
    end

    subgraph "Automotive Input"
        TouchA["Touchscreen<br/>Driver + Passenger"]
        Rotary["Rotary Controller<br/>Knob input"]
        Steering[Steering Wheel Buttons]
        VoiceA["Voice Assistant<br/>Primary while driving"]
    end

    subgraph "TV Input"
        DPad["D-pad Remote<br/>Up/Down/Left/Right/Select"]
        VoiceT[Voice Remote]
        GamePad[Game Controller]
        Mouse["Air Mouse / Pointer<br/>Optional"]
    end

    subgraph "Wear Input"
        TouchW["Touch Screen<br/>Limited due to size"]
        Crown["Rotary Side Button<br/>Scroll/Navigation"]
        Buttons["Physical Buttons<br/>Back, Home"]
        WristG[Wrist Gestures]
    end
```

对于汽车形态，`RotaryController` 应用（`packages/apps/Car/RotaryController/`）处理旋钮输入，将其转换为类似于电视上方向键的焦点导航。CarService 中的 `CarInputService` 管理跨乘员分区的输入路由：

```java
// Referenced in ICarImpl field declarations:
private final CarInputService mCarInputService;
```

---
## 62.5 Android 17：汽车窗口管理、可见性屏障与 SDV 之路

Android 17 在汽车形态上投入了大量精力。此版本中 `packages/services/Car/` 下的大部分新代码并非关于新的车辆属性或新的 HAL，而是关于*窗口管理（windowing）*。AAOS 车载主机越来越多地在单个大屏幕上并排运行多个应用（地图、媒体播放器、空调面板相邻），为多个乘客驱动多个物理显示屏，并通过 OEM 编写且完全可配置的布局来呈现每个显示屏。手机端的 WindowManager Shell 从未为此设计，因此 17 提供了一个专用的汽车 shell 库以及一个构建在其之上的声明式面板框架。本节将介绍为 17 落地的三个组件——`Car-WindowManager-Shell` 库、自动可见性屏障（auto visibility barrier）和可扩展 UI 面板框架——然后指出更宏大的软件定义汽车（Software Defined Vehicle, SDV）故事的讲述位置。

### 62.5.1 Car WindowManager Shell 库

手机和平板的窗口管理基于 `frameworks/base/libs/WindowManager/Shell/`（`WMShellModule`、`WMShellBaseModule`）构建，如 62.4.2 节所述。汽车需要不同的模型：每个容器都是一个*多窗口根任务（multi-window root task）*（不存在拥有显示器的单个全屏任务），容器必须由系统 UI 显式分层和界定边界，并且容器必须能够在不绘制不透明 Activity 覆盖其上的情况下隐藏。Android 17 将其分解为一个独立的库 `Car-WindowManager-Shell`，声明在 `packages/services/Car/libs/car-wm-shell-lib/Android.bp` 中。其公共接口很小，位于 `packages/services/Car/libs/car-wm-shell-lib/src/com/android/wm/shell/automotive/` 下。

核心抽象是 `AutoTaskStack`——一个*始终*处于多窗口模式的任务栈——及其具体形式 `RootTaskStack`：

```kotlin
// packages/services/Car/libs/car-wm-shell-lib/src/com/android/wm/shell/automotive/
//   AutoTaskStack.kt

/**
 * Represents an auto task stack, which is always in multi-window mode.
 */
interface AutoTaskStack {
    val id: Int
    val displayId: Int
    var leash: SurfaceControl
    val name: String
}

data class AutoTaskStackState(
    val bounds: Rect = Rect(),
    val isAboveBarrier: Boolean,
    val layer: Int
)

data class RootTaskStack(
    override val id: Int,
    override val displayId: Int,
    override var leash: SurfaceControl,
    override val name: String,
    var rootTaskInfo: ActivityManager.RunningTaskInfo
) : AutoTaskStack
```

`AutoTaskStackState` 中的两个字段是新模型的核心。`layer` 为系统 UI 提供了对容器的显式 Z 轴顺序控制（手机 shell 主要依赖 Activity 顺序）。`isAboveBarrier` 将容器与 62.5.2 节描述的可见性屏障相关联：屏障下方的栈会被 WindowManager 隐藏，无需任何遮挡表面。`bounds` 字段使系统 UI 能够确定性地放置和调整每个容器的大小，这正是实现固定多面板汽车布局的关键。

客户端通过 `AutoTaskStackController` 接口驱动 shell：

```kotlin
// packages/services/Car/libs/car-wm-shell-lib/src/com/android/wm/shell/automotive/
//   AutoTaskStackController.kt

interface AutoTaskStackController {
    var autoTransitionHandlerDelegate: AutoTaskStackTransitionHandlerDelegate?

    val taskStackStateMap: Map<Int, AutoTaskStackState>

    fun createRootTaskStack(
        displayId: Int,
        name: String,
        listener: RootTaskStackListener
    ): RootTaskStack?

    fun destroyTaskStack(taskStackId: Int)

    fun setDefaultRootTaskStackOnDisplay(displayId: Int, rootTaskStackId: Int?)

    @ShellMainThread
    fun startTransition(transaction: AutoTaskStackTransaction): IBinder?
}
```

该控制器遵循事务与转换（transaction-and-transition）规范，而非命令式窗口移动。调用方组合一个 `AutoTaskStackTransaction`（将任务重新父级到栈中、更改栈的 `AutoTaskStackState`、向栈发送 `PendingIntent`）并调用 `startTransition`；然后 WindowManager 通过正常的 Shell 转换驱动更改，回调调用方的 `AutoTaskStackTransitionHandlerDelegate`（`handleRequest`、`startAnimation`、`onTransitionConsumed`、`mergeAnimation`），使动画与底层窗口操作保持同步。`setDefaultRootTaskStackOnDisplay` 将一个栈注册为显示器的启动根，因此新启动的 Activity 会被路由到受控的容器中，而不是全屏显示。

容器生命周期通过 `RootTaskStackListener` 报告，该接口适配了 `ShellTaskOrganizer.TaskListener`，因此回调可以清晰地在根容器及其子任务之间分离：

```kotlin
// packages/services/Car/libs/car-wm-shell-lib/src/com/android/wm/shell/automotive/
//   RootTaskStackListener.kt

interface RootTaskStackListener : ShellTaskOrganizer.TaskListener {
    fun onRootTaskStackAppeared(rootTaskStack: RootTaskStack) {}
    fun onRootTaskStackInfoChanged(rootTaskStack: RootTaskStack) {}
    fun onRootTaskStackDestroyed(rootTaskStack: RootTaskStack) {}
}
```

在 CarService 侧，`CarActivityService` 发展了自己的轻量级 `RootTaskListener` 接口，以及 `registerRootTaskListener`/`unregisterRootTaskListener`，以便汽车系统服务能够直接观察根任务的显隐事件，而无需直接依赖 shell 库：

```java
// packages/services/Car/service/src/com/android/car/am/CarActivityService.java

/** Listener for root task callbacks. */
public interface RootTaskListener {
    void onRootTaskVanished(String name);
    void onRootTaskAppeared(String name);
}
```

库与 shell 架构：

```mermaid
graph TB
    subgraph "System UI Process"
        DELEG["AutoTaskStackTransitionHandlerDelegate<br/>(implemented by Car SystemUI)"]
        CTRL["AutoTaskStackController<br/>car-wm-shell-lib"]
        REPO["AutoTaskRepository<br/>tracks stacks + barrier tokens"]
        BAR["AutoVisibilityBarrierController"]
    end

    subgraph "WindowManager / Shell Core"
        STO["ShellTaskOrganizer"]
        TR["Transitions"]
        WM["WindowManagerService"]
    end

    subgraph "Containers on a Display"
        RTS1["RootTaskStack A<br/>isAboveBarrier=true, layer=2"]
        RTS2["RootTaskStack B<br/>isAboveBarrier=true, layer=1"]
        BARRIER["Visibility Barrier Task<br/>(empty, Shell-organized)"]
        RTS3["RootTaskStack C<br/>isAboveBarrier=false (hidden)"]
    end

    DELEG --> CTRL
    CTRL --> STO
    CTRL --> TR
    BAR --> STO
    BAR --> REPO
    CTRL --> REPO
    STO --> WM
    TR --> WM
    CTRL --> RTS1
    CTRL --> RTS2
    BAR --> BARRIER
    CTRL --> RTS3
```

### 62.5.2 自动可见性屏障（Auto Visibility Barrier）

一个反复出现的汽车问题是可靠地隐藏容器。在手机上，任务因不透明物体覆盖而被隐藏；在多面板汽车布局中，可能没有不透明物体来覆盖你想关闭的面板，将其留在下方可见既影响用户体验又分散驾驶员注意力。Android 17 通过*可见性屏障（visibility barrier）*解决此问题，该屏障由 `AutoVisibilityBarrierController` 实现，位于 `packages/services/Car/libs/car-wm-shell-lib/src/com/android/wm/shell/automotive/visibilitybarrier/` 下。

该机制故意保持简单。控制器为每个显示器创建一个由 Shell 组织的空任务——即屏障——并依赖一条 WindowManager 规则：排序在*屏障下方*的兄弟任务将被设为不可见。因此，任何容器都可以通过将其排序到屏障下方来隐藏（其 `AutoTaskStackState.isAboveBarrier` 变为 `false`），无需遮挡的 Activity。类文档直接说明了此契约：

```kotlin
// packages/services/Car/libs/car-wm-shell-lib/src/com/android/wm/shell/automotive/
//   visibilitybarrier/AutoVisibilityBarrierController.kt

/**
 * Controller to manage the visibility barrier for each display.
 *
 * The visibility barrier is an empty Shell-organized task. Siblings below the visibility barrier
 * are made invisible by the WindowManager. This provides a reliable mechanism to hide tasks
 * without needing to occlude them with a fullscreen visible activity.
 *
 * Note: A home activity can co-exist with the visibility barrier and either will not affect the
 * other.
 */
@WMSingleton
class AutoVisibilityBarrierController @Inject constructor(/* ... */) :
    DisplayController.OnDisplaysChangedListener, AutoShellInitializable {

    override fun initialize() {
        if (!Flags.enableAutoVisibilityBarrier()) {
            return
        }
        // ...register for display add/remove and create a barrier per display
    }
}
```

控制器通过 `DisplayController.OnDisplaysChangedListener` 监听显示器，并为每个显示器维护一个屏障，将每个屏障的令牌记录在 `AutoTaskRepository` 中，并在 `onTaskVanished` 时丢弃。与 17 中几乎所有新的窗口行为一样，它由一个 aconfig 标志控制，以便 OEM 和平台可以分阶段推出：

```
# packages/services/Car/libs/car-wm-shell-lib/aconfig/flags.aconfig
package: "com.android.wm.shell.automotive"
container: "system_ext"

flag {
    name: "enable_mumd_car_wm_shell"
    namespace: "car_framework"
    description: "Enables proxy and host implementation in MUMD car-wm-shell for automotive"
}

flag {
    name: "enable_auto_visibility_barrier"
    namespace: "car_framework"
    description: "Enables the dedicated auto visibility barrier controller on all displays"
}
```

`enable_mumd_car_wm_shell` 标志是故事的后半部分：在多用户多显示器（Multi-User Multi-Display, MUMD）车辆中，shell 运行一个代理与主机的分离，使得每个乘客的系统 UI 进程能够通过相同的 `AutoTaskStackController` API 驱动各自显示器的容器。

### 62.5.3 可扩展 UI（Scalable UI）：声明式汽车面板（Declarative Car Panels）

Shell 库为 Car SystemUI 提供了原语，但 OEM 不想编写转换代码。Android 17 在 Shell 之上层叠了一个声明式的*可扩展 UI（Scalable UI）*框架，因此车载主机的布局被描述为一组带有状态、变体和动画的可配置**面板（panels）**，而非命令式的窗口调用。该框架分布于两个位置：可复用的模型和面板库位于 `packages/apps/Car/systemlibs/car-scalable-ui-lib/`（包 `com.android.car.scalableui`，提供 `Event`、`PanelTransaction`、`Panel` 以及变体/关键帧模型），SystemUI 的连接代码位于 `packages/apps/Car/SystemUI/src/com/android/systemui/car/wm/scalableui/`。

桥梁类是 `PanelAutoTaskStackTransitionHandlerDelegate`——它实现了 Shell 的 `AutoTaskStackTransitionHandlerDelegate`，并将 WindowManager 的转换转换为面板事件。其配套组件在 `packages/apps/Car/SystemUI/src/com/android/systemui/car/wm/scalableui/README.md` 中有文档说明，如下表所示：

| 组件 | 角色 |
|------|------|
| `PanelAutoTaskStackTransitionHandlerDelegate` | Shell 转换与可扩展 UI 之间的桥梁 |
| `PanelTransitionCoordinator` | 协调面板动画和状态变化 |
| `EventDispatcher` | 将系统事件映射到 `PanelTransaction` |
| `PanelConfigReader` / `ActionConfigReader` | 读取声明式面板和动作配置 |
| `TaskPanel` / `DecorPanel` / `SysUIPanel` | 面板容器类型 |

README 中指出了使框架高效的区分：*窗口状态*（可见性、大小、位置、Z 轴顺序）是重量级的，通过 `AutoTaskStackTransaction` 经由 WindowManager 处理；而*表面*属性（透明度、缩放、平移、裁剪）则通过 `AutoSurfaceTransaction` 在 SurfaceFlinger 上廉价地进行动画处理。纯表面的变化（例如淡入淡出面板）无需经过 WindowManager 的往返。

```mermaid
sequenceDiagram
    participant Src as App launch / button event
    participant WM as WindowManager / Shell
    participant Delegate as PanelAutoTaskStackTransitionHandlerDelegate
    participant Dispatch as EventDispatcher
    participant Coord as PanelTransitionCoordinator
    participant Surf as SurfaceFlinger

    Src->>WM: Window change initiates transition
    WM->>Delegate: handleRequest(transition, request)
    Delegate->>Dispatch: Event from TransitionRequestInfo
    Dispatch-->>Delegate: PanelTransaction
    Delegate->>Coord: Build AutoTaskStackTransaction
    Coord-->>Delegate: Transaction
    Delegate-->>WM: Return transaction
    WM->>Delegate: startAnimation(...)
    Delegate->>Coord: Reconcile state + animate
    Coord->>Surf: AutoSurfaceTransaction (alpha/scale/crop)
```

可扩展 UI 也是辅助显示器相关工作的落脚点。远端显示器（distant-display）和驾驶员/远端显示器（driver/distant-display, "dewd"）系统 UI 显式地接入该框架——例如 `packages/services/Car/car_product/distant_display/apps/CarDistantDisplaySystemUI/` 通过 `setScalableUIWMInitializer(...)` 和 `setScalableUIEventDispatcher(...)` 构建其初始化器，而 `packages/services/Car/car_product/dewd/` 产品则带有自己的可扩展 UI 示例 RRO。与 Shell 组件一样，可扩展 UI 也通过标志进行分阶段部署，因此特定产品可以按显示器选择启用（而 MUMD 产品在其成熟期间会故意在每乘客路径上禁用它）。

### 62.5.4 交叉参考：软件定义汽车（Software Defined Vehicle）

上述窗口工作属于 17 汽车故事的一部分，位于 CarService 和 Car SystemUI 内部。此版本中更大的架构转变是**软件定义汽车（Software Defined Vehicle, SDV）**平台——一个独立的、跨车辆的技术栈（位于诸如 `system/software_defined_vehicle/`、`hardware/sdv/` 和 `device/google/sdv*` 等树目录下），它将车辆功能与固定 ECU 解耦，在虚拟化域中运行服务，并在 Android 与车辆其他部分之间添加网关和中间件层。SDV 本身就是一个子系统，而非 CarService 的功能，因此在本章的独立章节中介绍：第 62.7 节介绍 SDV 平台架构（无头核心虚拟机、服务包模型以及监督它的控制平面代理），第 62.8 节介绍 SDV 中间件和车辆通信结构（VSIDL、三个中间件代理、SOME/IP 和网关）。

对于本章而言，关键结论是界限：CarService、Vehicle HAL、乘客区域以及新的 `Car-WindowManager-Shell`/可扩展 UI 窗口栈仍然是 Android 侧的汽车平台；SDV 章节（第 62.7 节和第 62.8 节）则从车辆抽象结束的地方开始继续讲述。

---
## 62.6 Android XR

当前，AOSP 作为完整垂直技术栈发布和支持的产品形态包括汽车（Automotive）、电视（TV）和手表（Wear）。Android 17 为第四种形态——**Android XR** 添加了首个平台级基础工作，这种形态是建立在 Khronos **OpenXR** 标准上的头戴式耳机和眼镜产品形态。值得精确理解基础工作的内容，因为很容易夸大其词。简而言之（本节其余部分会逐个文件支持这一点）：**Android XR 并未合并到 AOSP 中。** Android 17 上游仅包含 *XR 应用编译时依赖的 API 使用层*——功能字符串、清单属性、追踪权限和 AppOps、供应商提供的 OpenXR 头文件以及一些遥测原子定义——**而非一个可正常运行的 XR 栈。** 在 AOSP 17 树中，没有 XR 运行时、没有 OpenXR 加载器、没有合成器（compositor）、没有场景/空间 SDK、没有 XR HAL，也没有 XR 设备或模拟器目标。这些部分位于树外：设备上的供应商运行时实现 OpenXR ABI，而单独分发的 Jetpack XR SDK 则向应用提供高层场景 API。以下各节详细说明 AOSP 17 实际包含的内容——并持续强调区别，因为上游的印记很小，容易误以为这就是全部。

### 62.6.1 AOSP 17 中的“Android XR”是什么——以及它不是什么

树内几乎整个 XR 表面都隐藏在一个 aconfig 标志后面。该标志在 `frameworks/base/core/java/android/content/pm/xr.aconfig` 中声明：

```
flag {
    namespace: "xr"
    name: "xr_manifest_entries"
    description: "Adds manifest entries used by Android XR"
    bug: "364416355"
    is_exported: true
}
```

该标志是 `is_exported`，因此 `@FlaggedApi("android.xr.xr_manifest_entries")` 注解可以应用于 `frameworks/base` 中的公共 API。其默认值为 **disabled**：在 `build/release` 下没有任何地方对 `xr_manifest_entries` 存在发布覆盖，因此在标准的 AOSP 17 构建中，该标志处于关闭状态，它所控制的 XR API 表面、权限和清单属性均无效。实际发货的 XR 设备通过其发布配置打开该标志。

树内**未包含**的内容是让头显启动所需的一切：

- **无 XR HAL。** 没有 `hardware/interfaces/xr/`，也没有 XR HAL AIDL/HIDL 包。
- **无 XR 运行时或 OpenXR 加载器。** 合成器以及将 OpenXR ABI 解析为运行时的加载器位于设备上，由供应商提供（参见第 62.6.2 节）。
- **无 XR 系统服务。** 在 `frameworks/base/services` 下没有 XR 对应的 `CarService` 或 `TvInputManagerService`；不存在实现 `android.xr.*` 运行时服务的组件。
- **无 XR 设备、lunch 目标或模拟器。** AOSP 17 没有 XR 参考设备，也没有 XR 模拟器镜像。（不要将 `emu64xr` 误认为是其中之一——那是一个 RISC-V 二进制转译模拟器目标，与 XR 无关；同样，`IDvr` 是电视调谐器，`VrrConfig` 是可变刷新率，`RtcpXr` 是 VoIP 统计，`uxr` 是汽车 UX 限制的缩写。这些都与 Android XR 无关。）

此基础工作的头显上下文仅在遥测中显现：statsd 原子文件 `frameworks/proto_logging/stats/atoms/xr/recorder/xr_recorder_extension_atoms.proto` 记录了 XR 录像机状态变化，并在其日志来源注释中引用了首个 Android XR 设备所基于的“Moohan”头显。该原子是一个日志定义，而非运行时——这是平台在设备到来前预留术语的又一个实例。

分工方式与其他产品形态处理硬件特定栈的方式类似：平台定义了*契约*（通过供应商提供的头文件定义 OpenXR ABI、应用声明所需的功能字符串、框架执行的追踪权限），*供应商*运行时在设备上实现 OpenXR ABI，而树外的 Jetpack XR SDK 则在其上向应用提供高层场景 API。只有契约存在于 AOSP 17 中。直白地说：Android 17 上游包含了 XR 应用编译时依赖的 API 使用层，而非一个可运行的 XR 栈。

这个印记到底有多小，从 16 到 17 的变更集中可以看出。在此期间，AOSP 恰好增加了**一个**新的 XR 项目：`external/openxr-sdk`（OpenXR SDK，固定到 `release-1.1.50`，在第 62.6.2 节中介绍）。在同一时期，平台提交中提及“spatial”、“head-tracking”或“passthrough”的几乎全部是关于空间*音频*——音频 `Spatializer`（`frameworks/av/services/audiopolicy`）和 `frameworks/av/media/libheadtracking`（第 62.6.8 节）——而不是关于 XR。换句话说，17 中新增的 XR *平台代码* 印记是刻意最小化的：一个供应商提供的头文件包和一个受标志控制的契约，运行时完全留给供应商。

### 62.6.2 树中的 OpenXR SDK

供应商到 AOSP 17 中的 XR *代码* 之一就是位于 `external/openxr-sdk/` 的 Khronos OpenXR SDK。其 `METADATA` 将版本固定为 `release-1.1.50`，`external/openxr-sdk/include/openxr/openxr.h` 定义了匹配的 API 版本：

```c
#define XR_MAKE_VERSION(major, minor, patch) \
    ((((major) & 0xffffULL) << 48) | (((minor) & 0xffffULL) << 32) | ((patch) & 0xffffffffULL))

#define XR_CURRENT_API_VERSION XR_MAKE_VERSION(1, 1, 50)
```

对于 AOSP 来说重要的是构建暴露了什么。`external/openxr-sdk/Android.bp` 声明了恰好一个模块：

```
cc_library_headers {
    name: "openxr_headers",
    export_include_dirs: ["include"],
}
```

这就是整个构建表面——只有 OpenXR *头文件*，没有更多。SDK 在 `external/openxr-sdk/src/loader/` 下的加载器源代码存在于检出中，但**没有**被 `Android.bp` 构建：没有对应的 `cc_library`。而在整个 AOSP 17 树中搜索依赖于 `openxr_headers` 的模块，得到零个树内使用者——没有平台模块针对 OpenXR ABI 进行编译。

仅头文件是刻意的形态。OpenXR ABI 是应用（或高层 SDK）与*运行时*之间的契约：在真实头显上，运行时和查找它的加载器由供应商提供，就像 GPU 供应商提供 Vulkan ICD 而非 AOSP 自带一样。只提供头文件使标准 XR ABI 可供选择加入的原生代码使用，而无需 AOSP 承诺特定的运行时实现。

### 62.6.3 标志控制的 XR API 表面

在头文件之上，Android 17 添加了一个公共 Java API 表面，允许应用*声明*其所需的 XR 能力，并*描述*其呈现方式。所有这些都由 `@FlaggedApi("android.xr.xr_manifest_entries")` 控制，因此在标准构建中处于无效状态，但它们存在于 `frameworks/base/core/api/current.txt` 中，因此是公共 SDK 契约的一部分。

功能字符串位于 `frameworks/base/core/java/android/content/pm/PackageManager.java` 中。应用在 `<uses-feature>` 中引用它们以要求 XR 能力设备：

- `FEATURE_XR_API_OPENXR`（`"android.software.xr.api.openxr"`）——设备暴露 OpenXR 运行时。其声明的*版本*编码为 `major << 16 | minor`（major 在 bit 31-16，minor 在 bit 15-0），因此 OpenXR 1.1 为 `0x00010001`。第 62.6.5 节中的功能 XML 也使用相同的编码。
- `FEATURE_XR_API_SPATIAL`（`"android.software.xr.api.spatial"`）——设备支持空间（系统合成）呈现模型。
- `FEATURE_XR_INPUT_CONTROLLER`（`"android.hardware.xr.input.controller"`）、`FEATURE_XR_INPUT_HAND_TRACKING`（`"android.hardware.xr.input.hand_tracking"`）和 `FEATURE_XR_INPUT_EYE_TRACKING`（`"android.hardware.xr.input.eye_tracking"`）——可用的 XR 输入模态。
- `FEATURE_XR_PERIPHERAL`（`"android.hardware.type.xr_peripheral"`）——此标志由*单独*的标志控制：`@FlaggedApi(com.android.microxr.Flags.FLAG_XR_GLASSES_FEATURE)`（`"com.android.microxr.xr_glasses_feature"`），反映较轻量的眼镜外设形态，而非完整头显。

XR 活动如何呈现由 `frameworks/base/core/java/android/view/XrWindowProperties.java` 中的窗口属性描述。核心属性是 `PROPERTY_XR_ACTIVITY_START_MODE`（`"android.window.PROPERTY_XR_ACTIVITY_START_MODE"`），其值选择以下之一（每个都是完整的 `XR_ACTIVITY_START_MODE_*` 常量，此处用后缀缩写）：

- `FULL_SPACE_UNMANAGED`——活动渲染自己的场景图并“控制自己的场景图”，是记录为直接使用 OpenXR 绘制其世界的活动模式。
- `FULL_SPACE_MANAGED`——系统根据其合成的场景图渲染活动。
- `HOME_SPACE`——活动与其他窗口一起位于共享的家庭空间环境中。
- `UNDEFINED`——重置/默认值。

另外两个属性调整呈现：`PROPERTY_XR_BOUNDARY_TYPE_RECOMMENDED`（推荐的游玩区域边界类型）和 `PROPERTY_XR_USES_CUSTOM_FULL_SPACE_MANAGED_ANIMATION`（应用在托管全空间模式下绘制自己的进入/退出动画）。另外，`DisplayManager.DISPLAY_CATEGORY_XR_PROJECTED`（`"android.hardware.display.category.XR_PROJECTED"`，位于 `frameworks/base/core/java/android/hardware/display/DisplayManager.java`）允许调用者枚举投影的 XR 显示器。

这是纯粹的声明式 API。AOSP 17 中没有 `android.xr.*` 运行时服务或场景 SDK 来*执行*这些声明——读取启动模式并合成场景的运行时是树外的供应商栈，而应用编写时使用的高层场景 API 是树外的 Jetpack XR SDK。

下图显示了受标志控制的 XR 契约：应用声明了什么、控制它的标志、平台树内声明以及实际运行体验的树外部分（以虚线显示）。

```mermaid
graph TB
    subgraph App["XR Application (manifest)"]
        UF["&lt;uses-feature&gt;<br/>FEATURE_XR_API_OPENXR / SPATIAL<br/>FEATURE_XR_INPUT_* / XR_PERIPHERAL"]
        PROP["&lt;property&gt;<br/>PROPERTY_XR_ACTIVITY_START_MODE<br/>(FULL_SPACE_UNMANAGED / MANAGED / HOME_SPACE)"]
        PERM["&lt;uses-permission&gt;<br/>EYE/FACE/HAND/HEAD_TRACKING<br/>SCENE_UNDERSTANDING_*"]
    end

    FLAG["aconfig flag<br/>android.xr.xr_manifest_entries<br/>(disabled by default in AOSP)"]

    subgraph Platform["AOSP 17 in-tree (contract only)"]
        PM["PackageManager FEATURE_XR_* strings<br/>(core/api/current.txt)"]
        XWP["XrWindowProperties<br/>start mode / boundary / animation"]
        MAN["AndroidManifest.xml<br/>XR tracking permissions + groups"]
        HDR["external/openxr-sdk<br/>openxr_headers (headers only)"]
    end

    subgraph Vendor["Off-tree (NOT in AOSP)"]
        RT["Vendor OpenXR runtime + loader<br/>compositor"]
        SDK["Jetpack XR SDK<br/>(scene / spatial APIs)"]
    end

    UF --> FLAG
    PROP --> FLAG
    PERM --> FLAG
    FLAG --> PM
    FLAG --> XWP
    FLAG --> MAN
    HDR -.ABI.-> RT
    SDK -.app-facing.-> UF
    RT -.implements contract.-> Platform
```

### 62.6.4 XR 隐私：追踪权限和 AppOps

AOSP 17 中最具体、影响最大的 XR 表面是隐私机制。头显持续感知佩戴者的身体和周围环境——目光看向何处、面部几何形状、手部姿势、头部方向以及重构的房间网格。这是一类 Android 之前没有权限的数据，因此 17 在 `frameworks/base/core/res/AndroidManifest.xml` 中引入了专用的 XR 追踪权限系列，每个条目都带有 `android:featureFlag="android.xr.xr_manifest_entries"`。

运行时（危险）权限——应用必须请求且用户必须授予的权限——如下：

| 权限 | 暴露的内容 |
| --- | --- |
| `EYE_TRACKING_COARSE` / `EYE_TRACKING_FINE` | 两种精度的视线方向 |
| `FACE_TRACKING` | 面部几何/表情 |
| `HAND_TRACKING` | 手部和手指姿势 |
| `HEAD_TRACKING` | 头部姿势和方向 |
| `SCENE_UNDERSTANDING_COARSE` / `SCENE_UNDERSTANDING_FINE` | 重构的环境几何 |

此外，Android 17 定义了 XR 特定的权限组——`XR_TRACKING`，以及更敏感的 `XR_EYE_SENSITIVE` 和 `XR_TRACKING_SENSITIVE`——这些组专为眼睛和精细追踪数据设计，因为这些数据特别具有识别性，因此可以与粗略追踪分开暴露。（在清单中，各个权限仍位于 `UNDEFINED` 组中；XR 分组在运行时应用，而不是通过静态的 `permissionGroup` 属性。）第二层 `signature|privileged` 权限保留给系统和 OEM 组件：`EYE_CALIBRATION`、`FACE_TRACKING_CALIBRATION`、`IMPORT_XR_ANCHOR` 和 `XR_TRACKING_IN_BACKGROUND`（在非前台时保持追踪佩戴者的权利，这正是它被设为特权的原因）。

每个运行时追踪权限都与 `frameworks/base/core/java/android/app/AppOpsManager.java` 中的一个 AppOp 配对，以便框架可以在运行时按应用审计和撤销访问权限，方式与相机和位置权限相同：

| AppOp 常量 | Op 字符串 |
| --- | --- |
| `OP_EYE_TRACKING_COARSE` / `OP_EYE_TRACKING_FINE` | `android:eye_tracking_coarse` / `android:eye_tracking_fine` |
| `OP_FACE_TRACKING` | `android:face_tracking` |
| `OP_HAND_TRACKING` | `android:hand_tracking` |
| `OP_HEAD_TRACKING` | `android:head_tracking` |
| `OP_SCENE_UNDERSTANDING_COARSE` / `OP_SCENE_UNDERSTANDING_FINE` | `android:scene_understanding_coarse` / `android:scene_understanding_fine` |

XR 需要一个全新的权限*类别*，而不是重用相机或传感器权限，原因在于数据本质上是不同的。眼睛凝视是生物识别信息，揭示了注意力和意图；面部和手部追踪重构了身体；场景理解构建了用户家中的持久 3D 地图。这些都无法干净地映射到“拍照”或“读取加速度计”上，并且它们涉及不同的同意和保留要求，因此平台将每个权限建模为独立的权限及其自己的 AppOp。尽管树内还没有运行时产生这些数据，权限和 AppOps 还是在 17 中发货——隐私契约刻意在任何设备能够感知之前就已部署。

下图显示了身体和环境追踪的权限到 AppOp 模型，以及（树外）运行时相对于它的位置。

```mermaid
graph LR
    subgraph Sensing["What a headset senses"]
        EYE["Gaze"]
        FACE["Face geometry"]
        HAND["Hand pose"]
        HEAD["Head pose"]
        SCENE["Room mesh"]
    end

    subgraph Perms["Dangerous permissions (AndroidManifest.xml)"]
        PE["EYE_TRACKING_COARSE/FINE"]
        PF["FACE_TRACKING"]
        PH["HAND_TRACKING"]
        PHd["HEAD_TRACKING"]
        PS["SCENE_UNDERSTANDING_COARSE/FINE"]
    end

    subgraph Ops["AppOps (AppOpsManager.java)"]
        OE["OP_EYE_TRACKING_*"]
        OF["OP_FACE_TRACKING"]
        OH["OP_HAND_TRACKING"]
        OHd["OP_HEAD_TRACKING"]
        OS["OP_SCENE_UNDERSTANDING_*"]
    end

    RT["Off-tree vendor OpenXR runtime<br/>(produces the data; NOT in AOSP)"]

    EYE --> PE --> OE
    FACE --> PF --> OF
    HAND --> PH --> OH
    HEAD --> PHd --> OHd
    SCENE --> PS --> OS
    RT -.guarded by.-> Ops
```

### 62.6.5 功能声明与设备选择加入

要使第 62.6.3 节的 `<uses-feature>` 字符串有意义，设备必须*声明*匹配的系统功能。声明的 XML 位于 `frameworks/native/data/etc/`：

| 文件 | 声明的功能 | 版本 |
| --- | --- | --- |
| `android.software.xr.api.openxr-1_0.xml` | `android.software.xr.api.openxr` | `65536`（= `0x00010000`，OpenXR 1.0） |
| `android.software.xr.api.openxr-1_1.xml` | `android.software.xr.api.openxr` | `65537`（= `0x00010001`，OpenXR 1.1） |
| `android.software.xr.api.openxr-1_2.xml` | `android.software.xr.api.openxr` | `65538`（= `0x00010002`，OpenXR 1.2） |
| `android.software.xr.api.spatial-1.xml` | `android.software.xr.api.spatial` | `1` |
| `android.hardware.xr.input.controller.xml` | `android.hardware.xr.input.controller` | （无） |
| `android.hardware.xr.input.hand_tracking.xml` | `android.hardware.xr.input.hand_tracking` | （无） |
| `android.hardware.xr.input.eye_tracking.xml` | `android.hardware.xr.input.eye_tracking` | （无） |

OpenXR 版本属性与 `FEATURE_XR_API_OPENXR` 使用的 `major << 16 | minor` 整数编码相同——设备声明其运行时支持的最高 OpenXR 版本，而 `PackageManager` 允许应用要求至少该版本。

关键在于，AOSP **默认不安装**这些文件中的任何一个。它们未在基本产品和手持产品复制的权限 makefile 中列出；它们纯粹作为选择加入片段存在于 `frameworks/native/data/etc/` 中。XR 设备通过其设备 makefile 中的 `PRODUCT_COPY_FILES` 将自身支持的 XML 拉入系统镜像，这与每个可选硬件功能使用的机制相同。由于 AOSP 17 中没有 XR HAL、没有 XR 输入支持、也没有 lunch 目标，声明这些功能仅在同时提供运行时的供应商构建上才有意义；在标准构建上，没有任何东西可以声明这些功能。

### 62.6.6 MicroXR：XR 眼镜分离

第 62.6.1 节到第 62.6.5 节中的所有内容都是*头显*的故事，由 `android.xr` 标志 `xr_manifest_entries` 控制。Android 17 在标志级别划出了第二种较轻量级的产品形态：**XR 眼镜**，它使用独立的 aconfig 包 `com.android.microxr`。

分割始于标志本身。眼镜标志在其自己的文件中声明：`frameworks/base/core/java/android/content/pm/glasses.aconfig`：

```
package: "com.android.microxr"
container: "system"

flag {
    namespace: "xr"
    name: "xr_glasses_feature"
    description: "Adds features used by Android XR Glasses"
    bug: "430302860"
    is_exported: true
}
```

与 `xr_manifest_entries` 类似，`xr_glasses_feature` 是 `is_exported`（因此可以控制公共 API），且**默认禁用**——在 `build/release` 下没有发布覆盖，因此在标准 AOSP 17 构建中，眼镜表面无效。两个标志是独立的：完整 XR 头显基于 `android.xr` / `xr_manifest_entries`（第 62.6.3 节），而 XR 眼镜基于 `com.android.microxr` / `xr_glasses_feature`。构建连接位于 `frameworks/base/AconfigFlags.bp` 中 `// XR - Glasses` 注释下，该注释从 `core/java/android/content/pm/glasses.aconfig` 声明了 `com.android.microxr.flags-aconfig`，以及一个 `com.android.microxr.flags-aconfig-java` 库，其 `apex_available` 列出了平台和 `com.android.permission`——因此眼镜标志可以从权限模块访问，而不仅限于框架。

眼镜标志控制的一个公共 API 是 `frameworks/base/core/java/android/content/pm/PackageManager.java` 中的*设备类别*功能字符串（大约第 4596-4604 行）：

```java
/**
 * Feature for {@link #getSystemAvailableFeatures} and
 * {@link #hasSystemFeature}: An XR peripheral is defined as a full stack Android device with
 * or without a display, with or without inputs, and no user-installable apps. XR peripherals
 * are worn on the user's body and likely require a companion device for user interactions.
 */
@FlaggedApi(com.android.microxr.Flags.FLAG_XR_GLASSES_FEATURE)
@SdkConstant(SdkConstantType.FEATURE)
public static final String FEATURE_XR_PERIPHERAL = "android.hardware.type.xr_peripheral";
```

关于 `FEATURE_XR_PERIPHERAL` 有两件事很重要。首先，它由 `com.android.microxr.Flags.FLAG_XR_GLASSES_FEATURE`（`"com.android.microxr.xr_glasses_feature"`）控制，而不是头显标志。其次，容易忽略的是，它是一个 `android.hardware.type.*` 字符串——一个**设备类别标记**，是 `FEATURE_PC`（`android.hardware.type.pc`）、`FEATURE_WATCH` 和 `FEATURE_TELEVISION` 的对等体——*而不是*如第 62.6.3 节头显功能那样的 `android.software.xr.*` / `android.hardware.xr.*` *能力*。它表明“此设备是 XR 外设”，就像其他功能表明“此设备是 PC”或“手表”一样。与头显能力功能不同，它在 `frameworks/native/data/etc/` 中**没有**附带选择加入功能 XML：没有 `android.hardware.type.xr_peripheral.xml` 片段供设备复制，因此眼镜设备通过其自身的配置声明类别，而非通过拉取标准片段。

#### 树内代码实际对眼镜类别做出反应的地方

`FEATURE_XR_PERIPHERAL` 几乎完全是契约——但并不*只是*契约。与 AOSP 中无人读取的头显功能字符串不同，少数模块已经根据 XR 外设类别进行分支，每个模块都将眼镜视为与 WATCH、TV 和 AUTOMOTIVE 并列的受限设备：

- **Wi-Fi。** `WifiGlobals` 在构造时缓存类别：`mIsXrPeripheral = mContext.getPackageManager().hasSystemFeature(PackageManager.FEATURE_XR_PERIPHERAL)`（`packages/modules/Wifi/service/java/com/android/server/wifi/WifiGlobals.java:104`），然后查询标志以调整外设的 Wi-Fi 行为。
- **蓝牙。** `Util.isXrDevice()`（`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/Util.kt:266`）定义在 `isTv()` 和 `isWatch()` 旁边，解析为 `hasSystemFeature(FEATURE_XR_PERIPHERAL)`。其使用者 `media_audio/sink/MediaAudioServer.kt:605` 在决定媒体音频接收器行为时，将 XR 设备与 IoT 和 TV 设备归为一类（`if (context.isIotDevice() || context.isTv() || context.isXrDevice())`）。
- **MediaProvider。** `ProcessingUtils`（`packages/providers/MediaProvider/src/com/android/providers/media/localsearch/ProcessingUtils.java:112`）在 XR 外设上禁用设备端媒体处理，将 `FEATURE_XR_PERIPHERAL` 与 `FEATURE_WATCH`、`FEATURE_AUTOMOTIVE`、`FEATURE_TELEVISION` 和 `FEATURE_EMBEDDED` 并列列出，作为仅限手机、平板和 PC 上“可能支持搜索服务 UI”的设备类型。

以上就是全部内容：三个根据眼镜作为简化设备类别进行特殊处理的模块。该标志背后没有 MicroXR *运行时、服务、应用、HAL 或设备目标*——行为是“做更少”的控制，与现有的 WATCH/TV/AUTOMOTIVE 检查形态相同。

#### MicroXR 遥测：眼镜与头显录像机原子对应的部分

头显基础工作仅作为“Moohan”录像机原子出现（第 62.6.1 节），而眼镜基础工作则作为 `frameworks/proto_logging/stats/atoms/microxr/microxr_extension_atoms.proto` 中的并行 statsd 原子家族出现（共享枚举在 `frameworks/proto_logging/stats/enums/microxr/enums.proto`）。这些原子描绘了 Google 计划发货的眼镜硬件：

- **佩戴状态。** `MicroXrDonDoffStateChanged` 记录 `DonDoffState` 为 `DONNED`（已佩戴）、`DOFFED`（未佩戴）或 `DISABLED`——身体佩戴设备所需的佩戴/摘除检测。
- **捕获。** `MicroXrPhotoCaptured` / `MicroXrVideoCaptured` 记录由眼镜按钮按下或语音命令（`PhotoOrVideoTrigger` = `BUTTON` / `VOICE`）触发的捕获，包括通过 **"Darklight"** HDR 捕获管道的延迟，以及 HDR 与非 HDR 的 `CaptureMode`。
- **独立的 MCU 协处理器。** 一组原子报告眼镜的微控制器作为与应用处理器不同的芯片：`MicroXrMcuCrashOccurred`（崩溃转储或看门狗故障）、`MicroXrMcuPowerDeepSleepInfo`、`MicroXrMcuBootTimeReported` 和 `MicroXrMcuMemorySnapshotReported`。
- **电源和更新。** `MicroXrApWakeupReported`（MCU 唤醒应用处理器）和 `MicroXrOtaReported`（无线更新结果）完善了集合。

这是存于 `proto_logging` 中的 Google/供应商*眼镜遥测*——是 statsd 定义，而非应用可调用的公共框架 API——并且，与头显侧完全一样，AOSP 中**没有**任何 MicroXR 模块、服务、应用、HAL 或设备目标来产生或使用它。这些原子在硬件到来前预留了日志术语，与头显 XR 契约遵循的相同模式。

### 62.6.7 Android XR 取代的旧版 VR 框架

Android XR 并非平台首次尝试头戴式计算。之前的 **Daydream 时代 VR 框架**在 Android 17 中几乎完全消失。`android.hardware.vr@1.0` `IVr` HAL 已被移除——没有 `hardware/interfaces/vr/` 树（仅有一个过时名称残留在看门狗 HAL 监视器列表中）。编排性的 `VrManagerService` 已从 `frameworks/base/services` 中删除；仅保留 ActivityManager/WindowManager 使用的内部 `VrManagerInternal` 接口。

剩下的是为保持源代码兼容性而保留的一组惰性 API 残留：

- `android.app.VrManager`（`frameworks/base/core/java/android/app/VrManager.java`）——仍是 `@SystemApi`，但其调用到达一个已不存在的系统服务。
- `android.service.vr.VrListenerService`——应用曾继承的抽象服务。
- `Vr2dDisplay`（`frameworks/base/services/core/java/com/android/server/vr/Vr2dDisplay.java`）——在 VR 场景中托管 2D 应用的虚拟显示器。
- `PackageManager.FEATURE_VR_MODE`（`"android.software.vr.mode"`），现为 `@Deprecated`，加上仍声明的 `FEATURE_VR_MODE_HIGH_PERFORMANCE`（`"android.hardware.vr.high_performance"`）和 `FEATURE_VR_HEADTRACKING`（`"android.hardware.vr.headtracking"`），但没有 AOSP 设备填充。
- `Activity.setVrModeEnabled(...)`（`frameworks/base/core/java/android/app/Activity.java`）仍然存在，通过 `ActivityClient.setVrMode` 路由，并在请求的 `VrListenerService` 未安装或未启用时抛出 `PackageManager.NameNotFoundException`；由于 VR HAL 和服务已移除，该路径不再激活 VR 模式。

对比是重点。旧的 VR 框架是建立在薄 HAL 之上的 Android 侧模式切换；Android XR 在架构上是不同的——它建立在跨供应商 OpenXR ABI 之上，定义了身体和环境追踪隐私模型，并将运行时和合成器完全推到了供应商一侧。17 树反映了干净的拆分：Daydream 时代的代码正在退役为惰性残留，而基于 OpenXR 的契约则全新铺设。

### 62.6.8 交叉引用：头部追踪空间音频

XR 所依赖的一个子系统已经在 AOSP 中发货，并且早于 XR：音频 **Spatializer**。第 15 章（音频系统，第 15.2.17 节）涵盖了 `SpatializerThread`，即 AudioFlinger 中专门渲染空间音频并驱动 HAL 延迟模式以实现低延迟**头部追踪**音频的 `MixerThread`。头部追踪空间化正是 XR 运行时与之组合的那种平台能力——头显希望声音锚定在房间里，当佩戴者转头时保持固定——但它*并非* XR 专属：Spatializer 服务于普通手机、平板和电视，具备空间音频输出和头部追踪耳机。它是 Android XR 将依赖的一个相邻且已经实现的子系统示例，而不是 17 新增的 XR 基础工作的一部分。

### 62.6.9 下一步：预测 Android XR 进入 AOSP 的路径

以上都是 AOSP 17 *包含*的内容。本节则相反：这是一个**基于信息的预测**，关于剩余的栈可能如何进入上游，基于 17 已经搭建的内容以及明显缺失的部分。这是**前瞻性，而非已公布的路线图**——Google 在树中尚未承诺任何这些内容，因此请将每项视为“空缺所暗示的形态”，并附上 *likely* 和 *would* 作为缓冲，而非计划的陈述。

推理很直接：17 铺设了一个没有实现的契约，而没有实现的契约通常是实现的前奏。最可能的后续步骤，每一项都与已部分存在的内容相关：

- **标志被打开。** `xr_manifest_entries`（头显）和 `xr_glasses_feature`（眼镜）都是 `is_exported` 且默认关闭，没有发布覆盖（第 62.6.1、62.6.6 节）。设备发货后最便宜的改动是为 XR 产品添加发布覆盖以打开它们，从而激活已经合并的 API 表面。这完全不需要新代码。
- **从供应商提供的 SDK 构建加载器/运行时。** `external/openxr-sdk` 只提供了 OpenXR *头文件*——加载器源代码存在于检出中但未被 `Android.bp` 构建（第 62.6.2 节）。明显的下一步是添加一个 `cc_library`（或类似）从已供应商化的源代码实际编译 OpenXR 加载器，为 AOSP 提供一种在树内将 OpenXR ABI 解析为运行时的方式，而不是将两者都留给供应商。
- **`hardware/interfaces/` 下的 XR HAL。** 目前没有 `hardware/interfaces/xr/`（第 62.6.1 节）。设备追踪/合成器 HAL 契约是平台与供应商边界自然应该被指定的地方，就像其他每种产品形态都有一个那样；如果 XR 要超越供应商黑盒，则 `xr`（或 `microxr`）HAL 包很可能会出现在这里。
- **WindowManager/SurfaceFlinger 中的真实合成器支持。** `XrWindowProperties` 已经允许应用声明 `FULL_SPACE_UNMANAGED` / `FULL_SPACE_MANAGED` / `HOME_SPACE` 启动模式（第 62.6.3 节），但树内没有内容合成它们。尊重这些模式将意味着 WindowManager 和 SurfaceFlinger 在 `XrWindowProperties` 后面获得真正的全空间/家庭空间合成器路径，而不是声明无效。
- **场景/空间系统服务。** `android.xr.*` 运行时和场景类目前仅存在于树外的 Jetpack XR SDK 中；AOSP 没有 XR 系统服务（第 62.6.1 节）。如果场景模型要成为平台保证而不是应用捆绑库，该运行时的某些部分可能会移动或镜像到 `frameworks/base/services` 下的系统服务中，扮演 `CarService` 和 `TvInputManagerService` 为其产品形态所扮演的角色。
- **默认安装功能 XML。** `frameworks/native/data/etc/` 中的选择加入片段（第 62.6.5 节）目前没有被任何产品复制。XR 参考产品会将它们添加到其 `PRODUCT_COPY_FILES` 中，而眼镜类别——目前*没有*任何片段（第 62.6.6 节）——如果要通过标准方式声明，很可能会获得一个。
- **XR 设备/模拟器（lunch）目标。** 17 中没有 XR 参考设备或模拟器镜像，这意味着没有东西可以运行 XR CTS（第 62.6.1 节）。lunch 目标——参考设备或模拟器镜像——将允许上述契约在 CI 中测试，因此它是任何其他内容在上游得到锻炼的合理先决条件。

17 树未承诺上述任何内容。列举这些的目的是，缺失是具体的，已搭建的部分也是具体的，因此可以精确地命名缺失的层：已构建的加载器、HAL、合成器路径、系统服务、默认安装的功能 XML 和测试目标。如果有一天 Android XR 像 Automotive、TV 和 Wear 一样作为垂直栈进入 AOSP，这些就是它将填补的槽位。
## 62.7 软件定义车辆：架构

Android 17 的重大设备支持新增功能是**软件定义车辆（SDV）**平台：一个全新的顶级源代码树（`system/software_defined_vehicle/`）、一个旗舰参考设备（`device/google/sdv`）、一个新的 HAL/AIDL 契约包（`hardware/sdv/interfaces`）以及一个汽车显示安全服务（`packages/services/display_safety`）。SDV 并非像 Android Automotive OS（AAOS）那样是“仪表盘上的 Android”。它是一个*无头*车辆操作系统：一个“核心”虚拟机运行车辆的安全和电源相关服务，完全没有用户界面，而一个或多个 AAOS 车载信息娱乐（IVI）虚拟机——加上非 Android 汽车 ECU——通过一个服务结构与其通信。核心虚拟机没有显示屏、没有启动器，也没有 AAOS 意义上的应用；它托管*服务包*，这些包是以新的接口语言描述、生成 Rust 代码的车辆功能单元，由生命周期管理器和编排器监控，随着车辆改变电源和驾驶状态而启动或停止包。

本节是架构概述。它介绍了无头核心虚拟机、服务包模型和 VSIDL-to-Rust 工具链、监控包的四个控制平面代理（编排、生命周期管理、服务包注册表和健康监控器）、更新管理器、车辆电源状态管理器（vpm）、汽车显示安全运行时，以及 AAOS IVI 虚拟机如何通过 SDV 网关集成。底层传输——中间件通信栈、SOME/IP、VSIDL 语法和网关的网络管道——是第 62.8 节的主题；本节仅交叉引用而不重复。

### 62.7.1 这里“软件定义车辆”的含义

#### 无头核心虚拟机

SDV 的定义性架构决策是车辆的服务运行在无用户界面的虚拟机中。`device/google/sdv/sdv_core_base/sdv_core_base.mk` 在其头部注释中直接说明：“软件定义车辆（SDV）是一种无头车辆 Android 操作系统。”核心虚拟机就是 Android——它启动 `init`，运行 Binder，使用 APEX 模块——但它不包含 SystemUI、启动器和 AAOS 应用栈。它的工作是托管车辆*服务包*以及监控它们的代理。

Cuttlefish 目标具体体现了无头特性。SDV 设计为在同一主机上以多个协作虚拟机的方式运行：一个核心虚拟机和一个或多个 IVI 虚拟机。`device/google/sdv/cuttlefish_multi_tenancy/` 包含示例多虚拟机启动配置，可启动多个虚拟机实例，每个实例通过 bootconfig 获得不同的 `androidboot.sdv.instance_name`，并且由于没有要绘制的内容，每个实例在无 GPU 模式下运行（`gpu_mode: "none"`）。这些虚拟机通过虚拟网络相互通信，SDV-RPC 流量固定到由 `androidboot.sdv.rpc.interface` bootconfig 属性（默认 `sdv_rpc`）指定的专用 VLAN 上，并通过 `SDV_RPC_INTERFACE` 构建变量（`device/google/sdv/sdv_core_base/BoardConfig.mk`；`system/software_defined_vehicle/sdv_gateway/README.md`）进行配置。

#### 四个代码树

SDV 有意识地分布在代码树的四个位置，每个位置都有不同的角色：

- `system/software_defined_vehicle/`——平台本身：16 个子仓库，包含代理、中间件通信栈、VSIDL 工具链和共享库。这是运行时代码所在。
- `device/google/sdv`——参考设备。它将平台代码组合成 lunch 目标（`sdv_core_base`、`sdv_ivi_base` 等），并决定哪些代理和 APEX 放入哪个虚拟机。
- `hardware/sdv/interfaces`——稳定的契约包。每个需要版本稳定性的跨进程边界（网关、注册表、生命周期内部接口、vpm、遥测、RPC 代理）都在此下的 `aidl_api/` 中冻结了其 `@VintfStability` AIDL。
- `packages/services/display_safety`——汽车驾驶员 UI 运行时（“HARry”）及其安全监控器，运行在 IVI 侧。

本节介绍 `system/software_defined_vehicle/` 和设备/HAL 组合；第 62.8 节深入介绍中间件和 SOME/IP 子仓库。

#### 分层结构

高层图景是在 AAOS 之下和之旁的车辆服务结构。包在核心虚拟机中运行；通信栈承载它们的数据流；SOME/IP 桥接跨虚拟机和 ECU 的通信；AAOS IVI 虚拟机通过 SDV 网关访问该结构。

SDV 平台栈及与 AAOS 的接缝

```mermaid
graph TB
    subgraph CoreVM["SDV Core VM (headless, no UI)"]
        ORCH["Orchestration agent<br/>(orch_config.textproto)"]
        LCM["Lifecycle Manager<br/>+ bundle runner"]
        REG["Service Bundles Registry<br/>(IRegistry)"]
        HM["Health Monitor<br/>(heartbeats)"]
        UM["Update Manager"]
        VPM["Vehicle Power Manager<br/>(sdv_vpm_agent)"]
        BUNDLE["Service bundles<br/>(VSIDL-generated Rust)"]
    end

    subgraph Comm["SDV middleware comm stack (Section 62.8)"]
        SD["Service Discovery<br/>(sd_agent)"]
        DT["Data Tunnel<br/>(pub/sub)"]
        RPC["RPC agent<br/>(IRpcAgent)"]
    end

    subgraph Wire["Cross-VM / cross-ECU (Section 62.8)"]
        SOMEIP["SOME/IP stack<br/>+ broker (vsomeip)"]
        ECU["External ECUs<br/>(non-Android)"]
    end

    subgraph IVI["AAOS IVI VM"]
        GW["SDV Gateway<br/>(ISdvGateway + vhal_proxy)"]
        VHAL["Vehicle HAL<br/>(sdv-emulator-service)"]
        CAR["CarService<br/>(packages/services/Car)"]
        DS["Display Safety / HARry<br/>(packages/services/display_safety)"]
    end

    ORCH --> LCM
    LCM --> BUNDLE
    REG --- ORCH
    VPM --> ORCH
    BUNDLE --> SD
    BUNDLE --> DT
    BUNDLE --> RPC
    HM -.heartbeats.-> BUNDLE
    SD --> SOMEIP
    DT --> SOMEIP
    RPC --> SOMEIP
    SOMEIP <--> ECU
    GW --> RPC
    GW --> DT
    VHAL --> GW
    CAR --> VHAL
    DS --> GW
```

### 62.7.2 服务包模型

#### 服务包是什么

核心虚拟机中的部署单元是**服务包**，而非 Android 应用或独立守护进程。服务包是一个共享库——由 VSIDL 生成的 Rust 代码编译为 `.so`——生命周期管理器将其加载到宿主进程中，并通过固定的生命周期驱动它。包打包在 APEX 模块内；APEX 包含包的原生库以及描述所有内容位置的清单条目。

元数据契约是 `SdvServiceBundleManifest` 原型（`system/software_defined_vehicle/service_bundles_registry/proto/sdv_service_bundles_manifest.proto`）。每个条目包含包 `name`、`version_number` 和 `version_name`、`native_library_path`（相对于 APEX 根目录），以及一组可选的配置路径：`orchestration_config_path`、`scheduling_config_path`、`health_config_path`、`diagnostics_config_path`、`user_config_path`、`vsidl_schemas_path`、`external_protocol_mapping_path`（SOME/IP 映射）和 `authorization_policy_path`（取代已废弃的 `access_control_list_policy_path`）。该原型根据受众保留了三个字段编号范围——低编号用于包执行，中间范围用于 SDV 代理，高范围用于 OEM 自定义元数据——这样包的清单在不同层之间永远不会冲突。

#### VSIDL 生成 Rust

服务接口不是用 AIDL 编写的。它们用 `.vsidl` 服务包定义加上 `.proto` 消息模式来描述，`vsidlc` 编译器（`system/software_defined_vehicle/vsidl/vsidlc`）遍历目录并发出 Rust 中间件绑定到 `generated_rs/` 目录中。配套的 `someip_translation_generator` 发出 SOME/IP 到原型的转换代码，而 `vsidl_rc_generator`（“运行时配置生成器”）发出运行时配置输出，包通过 VSIDL 提供程序库（`libsdv_config_provider`）使用这些输出。这三个都是核心目标安装的主机工具（`device/google/sdv/sdv_core_base/sdv_packages_core_services.mk` 在 `SDV_CORE_SERVICES_HOST_PACKAGES` 下列出 `vsidlc`、`vsidl_rc_generator` 和 `someip_translation_generator`）。在设备上，`sdv_vsidl_provider_agent`（APEX `com.android.sdv.vsidl_provider`）在运行时提供包 VSIDL 模式。这相当于 SDV 的 AIDL 桩生成，完整的语法和传输映射属于第 62.8 节。

一个具体的 `.vsidl` 文件使形状清晰。车辆电源管理器的包定义（`system/software_defined_vehicle/vpm/stable/vsidl/vpm.vsidl`）声明了一个名为 `VpmSystemServiceBundle` 的 `service_bundle`，具有三个接口插槽：一个 `server` 导出 RPC 服务 `com.android.sdv.vpm.VpmSystemService`，一个 `client` 使用 `com.android.sdv.vpm.client.PowerNotificationService`，以及一个数据隧道 `publisher` 发送 `com.android.sdv.vpm.vehicle.VehicleStateChange`。因此，一个包在一个地方声明了它通过 RPC 提供什么、消费什么以及在发布/订阅结构上发布什么。

#### 完全限定实例名

包可以运行多个实例，因此 SDV 通过**完全限定实例名（FQIN）**来标识正在运行的单元。在编排器的公共 crate（`system/software_defined_vehicle/orchestration/common/src/fqin.rs`）中，FQIN 由三个字段组成——`package_name`、`service_bundle_name` 和 `instance_name`——格式为 `package/bundle/instance`。编排器的 FQIN 转换为生命周期管理器的 `ServiceFqin` 表示，后者还包含一个 VM 名称（当前 VM 的 `local-vm`）。FQIN 是控制平面代理随处使用的键：生命周期管理器用它来索引进程表，编排器用它来索引期望状态映射，健康监控器用它来索引心跳跟踪。

服务包模型，从 APEX 到运行实例

```mermaid
flowchart TD
    subgraph Author["Authoring (host)"]
        VSIDL[".vsidl + .proto catalog"]
        VSIDLC["vsidlc / someip_translation_generator"]
        RS["generated_rs/<br/>(Rust bindings)"]
        VSIDL --> VSIDLC --> RS
    end

    subgraph Pkg["Packaging"]
        SO["bundle .so<br/>(native_library_path)"]
        MAN["SdvServiceBundleManifest<br/>(name, version, config paths)"]
        APEX["APEX module"]
        RS --> SO
        SO --> APEX
        MAN --> APEX
    end

    subgraph Run["Core VM runtime"]
        REG2["Service Bundles Registry<br/>scans APEXes -> caches metadata"]
        ORCH2["Orchestrator<br/>desired state per FQIN"]
        LCM2["Lifecycle Manager<br/>launch / start / stop / shutdown"]
        RUNNER["lifecycle_service_bundle_runner<br/>(one process per instance)"]
        APEX --> REG2
        REG2 --> ORCH2
        REG2 --> LCM2
        ORCH2 --> LCM2
        LCM2 --> RUNNER
        RUNNER --> INST["Loaded bundle instance<br/>(FQIN package/bundle/instance)"]
    end
```

### 62.7.3 服务包注册表

启动顺序中的第一个控制平面代理是**服务包注册表**。其 README（`system/software_defined_vehicle/service_bundles_registry/README.md`）给出了三项工作：扫描、检测和缓存本地可用的 SDV 服务包的元数据；验证它们的安全限制；并将该缓存的元数据提供给有限的 SDV 代理和汽车服务集。它是其余控制平面读取的目录——编排器和生命周期管理器在能做任何事情之前都会询问注册表“存在哪些包以及它们的配置文件在哪里”。

注册表的公共接口是稳定的、`@VintfStability` 的 `IRegistry.aidl`（`hardware/sdv/interfaces/service_bundles_registry/google/sdv/service_bundles_registry/IRegistry.aidl`）。冻结的契约很小：一个单一方法 `getAvailableServiceBundlesMetadata()` 返回 `List<ServiceBundleMetadata>`。该接口当前冻结在 API 版本 3（版本化快照位于 `hardware/sdv/interfaces/service_bundles_registry/aidl_api/google.sdv.service_bundles_registry/`，`3/` 是当前冻结版本）。`ServiceBundleMetadata` 可序列化对象镜像了清单原型：它包含 `name`、`versionNumber`、`versionName`、`packageName`、`nativeLibraryPath` 以及可空配置路径字段（`orchestrationConfigPath`、`healthConfigPath`、`authorizationPolicyPath`、`vsidlSchemasPath` 等），再加上一个 `customMetadata` 数组（`KeyValuePair`）。

代理二进制文件是 `sdv_service_bundles_registry_agent`，由核心目标安装并注册为系统服务，而非打包在自己的 APEX 中。当注册表完成扫描并准备好服务时，它会注册 binder 服务描述符 `google.sdv.service_bundles_registry.IRegistry/default` 并将系统属性 `ro.sdv.sbr.state.ready` 设置为 `true`——这是其他代理等待的就绪信号（`system/software_defined_vehicle/service_bundles_registry/src/registry/binder.rs`）。

### 62.7.4 生命周期管理

#### 生命周期管理器的工作

**生命周期管理器**（`system/software_defined_vehicle/lifecycle_management/`）是实际启动、停止和杀死包进程的代理。其 README 将其描述为中央调度器，通过它 SDV 代理控制服务包生命周期。其他代理——主要是编排器——通过 `ILifecycleManager` AIDL（`system/software_defined_vehicle/lifecycle_management/aidl/google/sdv/lifecycle/ILifecycleManager.aidl`）驱动它：

- `launchService(ServiceFqin)`——将包带到 CREATED 状态（已加载、已构造，但尚未运行）。
- `startService(ServiceFqin)`——将 CREATED 转换为 STARTED（运行中）。
- `stopService(ServiceFqin)`——将 STARTED 转换回 CREATED（已停止但仍加载）。
- `shutdownService(ServiceFqin)`——优雅地将包带到 DESTROYED。
- `killService(ServiceFqin)`——强制停止包。
- `getServiceBundleState(ServiceFqin)`——返回当前 `IServiceBundleState`。

加载的包可以保持的两个持久状态在 `IServiceBundleState.aidl` 中定义为基于整数的枚举：`CREATED = 1`（在 `onCreate` 或 `onStop` 之后达到）和 `STARTED = 2`（在 `onStart` 之后达到）。错误返回使用 `ResponseCode` 枚举（`SERVICE_NOT_FOUND`、`PERMISSION_DENIED`、`OPERATION_FAILED`、`VALUE_CORRUPTED`、`INVALID_ARGUMENT`、`INTERNAL_ERROR`）。

#### 包生命周期和运行器

包自身的代码通过 `IService` 接口看到生命周期，该接口冻结在稳定的 HAL 包中（`hardware/sdv/interfaces/lifecycle_management/aidl/google/sdv/lifecycle/internal/IService.aidl`）。它是四个回调，围绕一对启动/停止镜像了一对原生构造/析构函数：`onCreate()`、`onStart()`、`onStop()`、`onDestroy()`。`onCreate` 和 `onDestroy` 保证只调用一次；`onStart`/`onStop` 可以循环。匹配的 `IServiceManager`（同一包）是包进程向管理器注册自身的方式：`registerService(ServiceFqin, IService)`、`unregisterService(ServiceFqin)` 和 `getPid()`。

将包库转换为运行进程的机制是 `lifecycle_service_bundle_runner`。生命周期代理不会将包代码加载到自己的地址空间；相反，对于每个实例，它都会生成一个全新的 `lifecycle_service_bundle_runner` 进程，传递包的原生库路径和 FQIN 作为参数（`system/software_defined_vehicle/lifecycle_management/service_bundle_runner/src/main.rs`）。运行器动态加载其 APEX 中的包 `.so`，启动一个 binder 线程池，通过 `IServiceManager` 向管理器注册一个 `IService`，然后在主线程上运行包的执行器。当代理启动一个实例时，它会分配一个每包用户 ID，创建包的数据目录，应用 SELinux 域，生成运行器，并等待（带有注册超时）运行器注册后才认为启动成功（`system/software_defined_vehicle/lifecycle_management/src/lifecycle_manager/agent.rs`）。因此隔离是按实例进行的：每个运行的包一个进程、一个 UID、一个 SELinux 上下文。代理二进制文件 `sdv_lifecycle_agent` 和 `lifecycle_service_bundle_runner` 都是核心目标安装的系统二进制文件。

服务包生命周期状态机

```mermaid
stateDiagram-v2
    [*] --> Destroyed
    Destroyed --> Created : launchService -> onCreate
    Created --> Started : startService -> onStart
    Started --> Created : stopService -> onStop
    Created --> Destroyed : shutdownService -> onDestroy
    Started --> Destroyed : shutdownService -> onStop then onDestroy
    Created --> Destroyed : killService forced
    Started --> Destroyed : killService forced
    Destroyed --> [*]
```

### 62.7.5 编排

#### 期望状态，而非命令式控制

**编排器**是核心虚拟机控制平面的大脑。生命周期管理器是命令式的（“启动这个，开始那个”），而编排器是声明式的：它持有每个包实例的*期望*生命周期状态，每当车辆改变模式时重新计算该期望状态，并驱动生命周期管理器直到现实匹配。其 README（`system/software_defined_vehicle/orchestration/README.md`）称其为“负责根据编排器配置管理服务包生命周期的 SDV 代理”。二进制文件是 `sdv_orchestration_agent`，打包在 APEX `com.android.sdv.orchestrator` 中。

启动时，编排器的 `Agent::new()`（`system/software_defined_vehicle/orchestration/engine/src/agent.rs`）从系统属性 `persist.sdv.orchestrator_config_path` 读取 VM 级别的配置路径，从注册表获取每包编排配置，从组合配置构建一个 `Evaluator`，从备份恢复先前持久化的模式，并构造 `OrchestratorEngine`。引擎一旦启动，就设置 `ro.sdv.orchestrator.state.ready`。

#### 模式、条件和评估器

编排配置是文本原型。模式定义在 `system/software_defined_vehicle/orchestration/distributed_config/src/protos/` 中，作为 `vm_config.proto`、`service_bundle_config.proto` 和共享的 `common.proto`。一个 `ServiceBundleConfig` 列出了包的实例和一组 `InstancesStateConfiguration` 条目；每个条目将一个可选的 `condition` 与所需实例状态（`created`、`started`、`destroyed`）配对。条件是一个关于系统当前模式的布尔表达式——`common.proto` 将 `Condition` 定义为 `power_state`、`vehicle_state`、`custom_state` 以及逻辑运算符 `not`/`and`/`or` 的 oneof。Rust 侧用 `Condition` 枚举（`distributed_config/src/condition.rs`）镜像了这一点，包含 `State { mode, state }`、`And`、`Or`、`Not` 和 `Empty`（始终为真），使用三值逻辑进行评估，以便部分未定义的条件能合理处理。

**模式**是编排器跟踪的内容（`orchestration/common/src/mode.rs`）：`Power`、`Vehicle` 和 OEM 定义的 `Custom(String)`。当模式改变时，`Evaluator` 更新其编排状态（带有时间戳验证，因此丢弃过时更新）并评估每个包的条件，以生成每个实例应处于状态的新的 `HashMap<Fqin, InstanceState>`。当多个条件应用于同一实例时，状态按优先级合并：`Destroyed` 优先于 `Started`，`Started` 优先于 `Created`（`orchestration/common/src/instance_state.rs`）。“配置可以存在于 VM 级别或每包”的设计就是为什么此子树名为*分布式*配置（`orchestration/distributed_config/README.md`）：一个包在其 APEX 中携带自己的编排策略片段，编排器在启动时将片段拼接在一起。

#### 实施、崩溃和重试

引擎的 `enforce_instances_states()`（`orchestration/engine/src/engine.rs`）将期望状态与现实进行调和，并发调用生命周期管理器（线程上限默认为 12）。每个实例由一个 `InstanceManager`（`orchestration/engine/src/instance_manager.rs`）管理，它跟踪最后已知状态并将失败分类为临时（重试）、持久（杀死然后重试）或永久（放弃）。它受 `RetryConfiguration`（`orchestration/common/src/retry_configuration.rs`）的约束，携带 `max_retries`。

编排器通过 `IOrchestrationAgent.aidl` 向外发布实例状态：订阅者注册一个 `IServiceBundleInstanceStateChangeListener`，编排器回调 `onServiceBundleInstanceStateChanged(fqin, newRecoveryState, expectedLifecycleState)`。两个枚举携带该状态。`ServiceBundleInstanceLifecycleState` 是*意图*——`STARTED`、`CREATED` 或 `DESTROYED`。`ServiceBundleInstanceRecoveryState` 是*健康*——`OPERATIONAL`（已达到所需状态）、`RETRYING`（正在从崩溃或失败转换中恢复）或 `RETRY_FAILED`（编排器已放弃）。由于生命周期管理器本身可能崩溃，编排器通过 `PersistentBinderConnection`（`orchestration/persistent_binder/lib.rs`）持有其连接，该连接重新链接死亡通知并透明地重新连接；在生命周期管理器崩溃后，引擎处理一个 `Recovery` 事件（`orchestration/common/src/mode.rs`）以重新强制每个实例。

编排器如何在模式更改时调和期望状态

```mermaid
sequenceDiagram
    participant VPM as Vehicle Power Manager
    participant ORCH as Orchestrator engine
    participant EVAL as Evaluator
    participant LCM as Lifecycle Manager
    participant RUN as Bundle instance

    VPM->>ORCH: power / vehicle mode update
    ORCH->>EVAL: update_orchestration_state(mode)
    EVAL-->>ORCH: HashMap FQIN to desired InstanceState
    ORCH->>ORCH: enforce_instances_states (concurrent)
    ORCH->>LCM: launchService / startService / stopService / shutdownService
    LCM->>RUN: onCreate / onStart / onStop / onDestroy
    RUN-->>LCM: state reached
    LCM-->>ORCH: ServiceBundleState
    ORCH-->>ORCH: notify listeners (lifecycle + recovery state)
```

### 62.7.6 健康监控

**健康监控器**（`system/software_defined_vehicle/health_monitor/`）根据其 README 是“一个 VM 内部服务，负责监控关键服务的心跳并生成 VM 健康报告。”它是编排器之下的看门狗层级：编排器决定什么*应该*运行，健康监控器则注意到正在运行的东西何时变得沉默。二进制文件是 `sdv_health_monitor`，打包在 APEX `com.android.sdv.health` 中。

包通过注册心跳配置来选择性加入监控，而不是被隐式监控。监控器的注册路径（`system/software_defined_vehicle/health_monitor/src/hb_explicit_registration.rs`）接受一个以 FQIN 为键的 `RegisterConfiguration`，配置本身（`hb_config.rs`）是四个数字：`initial_delay_ms`（启动和第一个预期心跳之间的宽限期）、`period_ms`（包应该心跳的频率）、`num_periods`（在包被认为不健康之前可能错过的次数）和 `task_duration_ms`（包工作的预期长度）。当在 `period_ms * num_periods + task_duration_ms` 内没有心跳到来时，包被标记为不健康。监控器通过一个小状态机（`sb_recovery_monitor.rs`）跟踪每个包：健康时为 `Normal`，一旦触发恢复则为 `Recovering`，如果恢复未成功则为 `FailedRecovery`。健康 verdict 反馈到编排器的恢复/重试处理中，因此停止心跳的包由与重新启动崩溃包相同的机制重新启动。

### 62.7.7 车辆电源状态管理器（vpm）

#### 电源和车辆状态

**车辆电源状态管理器（vpm）**是拥有虚拟机与车辆电源和驾驶状态关系的代理，也是驱动编排器 `Power` 和 `Vehicle` 模式的上游。代理二进制文件是 `sdv_vpm_agent`（`system/software_defined_vehicle/vpm/android/sdv/vpm/Android.bp`），打包在 APEX `com.android.sdv.vpm` 中。

vpm 的状态词汇表定义为 VSIDL 原型。电源侧（`system/software_defined_vehicle/vpm/stable/vsidl/power.proto`）定义了 `PowerStateReport`，具有完整的挂起/恢复生命周期：`POWER_OFF_EXIT`（冷启动）、`SUSPEND_TO_RAM_EXIT` / `SUSPEND_TO_DISK_EXIT`（恢复）、`ON`（正常运行）、开始关机或挂起的 `_ENTER` 状态、`WAIT_FOR_FINISH`（虚拟机已完成初步清理，等待 OEM 的继续/取消信号）、`SHUTDOWN_CANCELLED`，以及 SDV 代理在平台关机或挂起之前进行最终清理的 `_POST_FINISH` 状态。注释精确说明了在每个阶段谁可以依赖谁——例如，在 `POWER_OFF_ENTER` 期间，代理必须保持运行，因为 OEM 应用可能仍然需要它们，但在 `POWER_OFF_POST_FINISH` 期间，每个人都进行清理。

车辆侧（`system/software_defined_vehicle/vpm/stable/vsidl/vehicle.proto`）将 `VpmVehicleState` 定义为车辆活动阶梯：`LOW_POWER`（从用户视角来看车已关闭，但电源控制单元仍然可见）、`SOFTWARE_UPDATE`、`PARK`（少数 ECU 为特定活动供电）、`LIFE_ON_BOARD`（舒适性 ECU，客户在场）、`VEHICLE_ON`（发动机 ECU 已供电，尚不能驾驶）和 `TRACTION_ON`（可驾驶）。这些是编排 `condition` 在通过 `vehicle_state` 门控包时匹配的值。

#### OEM 面向和客户端面向的接口

vpm 暴露两个面。OEM 面向 RPC 服务 `VpmSystemService` 允许 OEM 的平台集成设置车辆状态并请求电源转换（请求为 `TURN_ON`、`PREPARE_SHUTDOWN`、`CANCEL_SHUTDOWN`、`FINISH_SHUTDOWN`，带有 `ShutdownType` 为 `POWER_OFF`、`SUSPEND_TO_RAM` 或 `SUSPEND_TO_DISK`）。在车辆状态更改成功后，vpm 在数据隧道主题 `com.android.sdv.vpm.vehicle.VehicleStateChange` 上发布新状态，以便任何包都可以做出反应。包面向的客户端侧是稳定的 HAL AIDL：`IPowerStateClientApi.aidl`（`hardware/sdv/interfaces/vehicle_power_manager/aidl/google/sdv/vpm/IPowerStateClientApi.aidl`）允许客户端 `subscribeToPowerStateReport(IPowerStateReportListener)` 并接收 `PowerStateReport` 回调。这是编排器（以及任何意识到电源的包）了解电源转换并重新计算期望状态的路径。

### 62.7.8 更新管理器

**更新管理器**（`system/software_defined_vehicle/update_manager/`）处理虚拟机的系统（分区）更新和服务包（APEX）更新。代理二进制文件是 `sdv_update_manager_agent`，打包在 APEX `com.android.sdv.update_manager` 中。其接口是 VSIDL 服务定义（`update_manager/catalog/update_manager_agent.vsidl` 和 `update_manager_client.vsidl`），暴露一个 `UpdateManagerService` 和一个客户端侧 `UpdateManagerListenerService` 用于状态回调。

更新模型是一个基于 payload 的小状态机。Payload 原型（`update_manager/catalog/payload.proto`）区分了 `SystemUpdatePayload`（OTA 映像的路径，带有可选的 offset/size）和 `ServiceBundleUpdatePayload`（一个或多个 APEX 路径加上用于重试的 `boot_attempts` 计数）。服务原型（`update_manager/catalog/update_manager_service.proto`）通过 `Prepare`、`Activate`、`Commit` 和 `Rollback` 驱动它们，系统更新可使用 `Suspend`/`Resume`，`UninstallApex` 用于移除包。关键的是，更新路径是电源感知的：服务原型记录，如果更新管理器处于 `PREPARE` 状态且 vpm 信号表明虚拟机正在挂起或关机，则更新被挂起——同样的电源模式既门控包生命周期，也门控更新流程。

### 62.7.9 平台层和共享公共代码

#### platform

`system/software_defined_vehicle/platform/` 代码树是代理和包构建的基础原生层。其 README 描述为“原生库和包装器……日志和跟踪、时间同步等”，该子树以 C、C++ 和 Rust 版本携带这些包装器。最负载的是 `platform/status/`，它定义了 SDV 错误/状态 API：`libsdv_status`（C ABI 稳定核心）、`libsdv_status_cpp`（C++ `SdvStatus`/`SdvStatusOr` 包装器）和 `libsdv_status_rs`（Rust `SdvStatus`/`SdvResult` 类型）——每个代理返回的结果类型。在旁边，平台树携带了日志和跟踪库、一个 `power` 库、open-DICE 初始化和 `adbd_auth` 粘合代码，为每个 SDV 组件提供了相同的可观测性、错误处理和认证原语，无论其使用哪种语言编写。

#### common

`system/software_defined_vehicle/common/` 代码树持有共享基础设施。值得命名的部分是 `common/lib_dump/`，它是围绕 `libbinder_rust` 的薄层，暴露 `ISdvAgent.aidl` 接口（`common/lib_dump/aidl/google/sdv/agent/ISdvAgent.aidl`），以便每个代理获得统一的 `dumpsys` 支持——注册表、编排器、生命周期管理器等实现的一个单一、简单的接口，这样操作员可以以相同方式转储任何代理。该树还携带了共享原型、第三方代码的 vendored 副本，以及用于构建 SDV“性能”映像变体（`sdv_core_perf_cf`）的 `performance_image_generator`。

### 62.7.10 显示安全：HARry 驾驶员 UI 运行时

#### 显示安全是什么

在 IVI 侧，`packages/services/display_safety` 实现了汽车驾驶员 UI 运行时及其安全执法。它是一个大型 Rust 工作空间（根目录 `packages/services/display_safety/Cargo.toml` 列举了数十个 crate），分为三层：一个 `framework/`，包含可复用的渲染、音频、布局和监控 crate；一个 `reference/` 实现（`harry-app`、`safety-monitor` 和 ADAS 可视化）；以及一个 `service/` 层，将 UI 桥接到 SDV 结构。动机是监管：驾驶员面向的显示屏在车辆行驶中不得显示分散注意力或不合规的内容，并且仪表盘/驾驶员 UI 必须确定性渲染。框架的图形路径包装了 Impeller 引擎（`framework/graphics/impeller`），通过基于 Taffy 的引擎（`framework/har-layout`）驱动布局，并使用性能监控 crate（`framework/har-monitoring`）进行自检测。

#### 安全监控器

分散注意力和合规执法位于 `packages/services/display_safety/reference/safety-monitor`，它构建了 `har_safety_monitor` 二进制文件。它捕获渲染的屏幕，通过 gRPC 获取车辆数据，并在结果上运行一组可插拔算法——静态像素检查、用于基于 ML 分类的 TFLite 推理路径以及相关性/计算机视觉过滤器——以决定屏幕上显示的内容对于当前车辆状态是否安全，并通过 gRPC 控制接口发出 verdict。它本质上是一个独立裁判，监视驾驶员 UI 的输出。

#### SDV 服务包桥接

此 IVI 侧 Rust 运行时与 SDV 结构之间的接缝是 `packages/services/display_safety/service/har-sdv-service`，它构建了 `libhar_sdv_service_bundle`——一个 SDV 服务包。其 `Android.bp` 一方面依赖于包生成的 SDV 中间件/通信绑定（`libsdv_mw_rs_com_sdv_google_display_safety_har_sdv_service_bundle`，加上核心 SDV 库 `libsdv_rs` 和 `libsdv_log_rust`），另一方面依赖于 gRPC 服务（`libhar_grpc_services`，从 `vehicledata.proto` 和 `driverui.proto` 生成），因此它通过 SDV 中间件发布车辆数据并服务于通过 gRPC 的驾驶员 UI。车辆数据从发布者服务包（`service/vehicledata/`）流入，经过 SDV 结构，进入 HARry 应用和安全监控器。

整个运行时作为仅针对 SDV/显示安全产品构建的 APEX 打包：`com.google.display_safety.har` 包含 `harry_app`、`har_safety_monitor` 和渲染资源，而 `com.sdv.google.display_safety.services_bundle.apex` 包含服务包 `.so` 及其编排/ACL 配置。产品接线位于 `device/google/sdv_display_safety`，其 makefile（`sdv_harry_common.mk`、`sdv_ivi_cf_ds.mk`、`sdv_ivi_arm64_ds.mk`、`sdv_media_har_cf.mk`）将显示安全栈叠加到 IVI 和媒体产品上，并从 `packages/services/Car` 引入 AAOS DriverUI 应用。

### 62.7.11 通过 SDV 网关集成 AAOS

#### 网关作为 IVI 通向结构的大门

AAOS IVI 虚拟机是一个完整的 Android Automotive 映像；它并非从头到尾由 SDV 感知代码构建。那么，CarService 或 Vehicle HAL 服务如何到达物理上位于另一个虚拟机中的车辆数据？通过 **SDV 网关**。网关（`system/software_defined_vehicle/sdv_gateway/`，契约在 `hardware/sdv/interfaces/sdv_gateway/`）是一个 `@VintfStability` AIDL 服务，在 IVI 虚拟机上运行，为不了解 SDV 的原生和 Java 客户端提供进入通信栈的受控入口点。

入口接口 `ISdvGateway.aidl` 故意很小——`getVersion()` 和 `createSession()`——所有工作都在返回的 `ISdvGatewaySession` 上进行。会话是按进程隔离的；通过它，客户端调用 `initComms(InitCommsParams)` 建立与远程 SDV 服务的双向通信，然后 `registerRpcServer(...)` / `findRpcServerByName(...)` 在服务发现中暴露或定位 RPC 服务器，以及 `createPublication(...)` / `subscribeToPublicationByName(...)` 使用数据隧道发布/订阅。会话还暴露调用应用的 `ServiceIdentity`、一个授权服务，以及底层服务发现和数据隧道代理的句柄。换句话说，网关是 IVI 侧的适配器，将“我是一个普通的 Android 服务”转换为“我是 SDV 结构的参与者”——而不需要 IVI 客户端链接完整的 SDV 中间件。

#### 门控：网关配置

由于网关将普通 Android 进程的钥匙交给车辆结构，访问是允许列表式的。网关需要一个安装到 `/vendor/etc/sdv_gateway_config.json` 的配置文件，该文件声明每个进程 UID 允许使用的 SDV 包名称（FQIN 的第二个元素），当该 UID 的原生服务调用 `initComms` 时（`system/software_defined_vehicle/sdv_gateway/README.md`）。格式将 UID 映射到允许包名称的数组——例如，UID `2942` 允许使用 `com.oemspecific.vhal`；UID 为 `-1` 将包名称授予所有 UID。README 建议为网关的原生客户端定义唯一的 AID，并将每个客户端限制为仅其需要的包名称。空的配置文件阻止每个原生应用使用网关。参考配置文件（`device/google/sdv/sdv_ivi_base/sdv_gateway_config.json`）仅随传播标志一起提供（`propagate_rpc_network_changes_to_data_tunnel`、`propagate_rpc_network_changes_to_service_discovery`，均为 `false`），这意味着参考映像中用于 RPC、服务发现和数据隧道的单独 VLAN 保持独立。

#### VHAL 代理：跨虚拟机的车辆属性

具体的 CarService 集成是 Vehicle HAL。在 IVI 虚拟机上，SDV 产品连接一个 SDV 特定的 VHAL——`device/google/sdv/sdv_ivi_cf/sdv_ivi_cf.mk` 设置 `LOCAL_VHAL_PRODUCT_PACKAGE := android.hardware.automotive.vehicle@V1-sdv-emulator-service`。该 VHAL 使用网关的 **vhal_proxy** 库（`system/software_defined_vehicle/sdv_gateway/vhal_proxy/libvhal_proxy`）。`VhalProxy` 类通过将 Android `VehiclePropValue` 与 SDV 原型消息相互转换，并通过网关路由它们来读写：`ReadMessages`/`WriteMessages` 移动属性，`Subscribe`/`Unsubscribe` 注册传入更新，代理的配置（一个包含 protobuf 描述符和属性到服务单元映射的 JSON）决定哪个属性映射到哪个 SDV 发布以及每个是 `ACTION_SUBSCRIBE` 还是 `ACTION_PUBLISH`。位于 VHAL 之上的 CarService，与在普通汽车构建中完全相同，因此不知道它读取的车辆属性源自核心虚拟机中的服务包：网关和 vhal_proxy 使得跨虚拟机跳跃不可见。

IVI 的 SDV 面向服务由 `device/google/sdv/sdv_ivi_base/sdv_packages_ivi_services.mk`（网关、`libvhal_proxy`、网关网络服务和 SDV IVI 运行时）安装，并由 `device/google/sdv/sdv_ivi_base/sdv.agents.rc` 启动，该脚本在 SDV 网络就绪后按顺序启动网关、服务发现和 RPC 代理。它们底层的传输——RPC、数据隧道、跨虚拟机和到外部 ECU 的 SOME/IP——是第 62.8 节的主题。

CarService VHAL 读取如何到达核心虚拟机服务包

```mermaid
flowchart LR
    CAR["CarService<br/>(packages/services/Car)"] --> VHAL["sdv-emulator-service<br/>(Vehicle HAL)"]
    VHAL --> PROXY["libvhal_proxy<br/>(VehiclePropValue to proto)"]
    PROXY --> SESS["ISdvGatewaySession<br/>(initComms / subscribe)"]
    SESS --> GWCFG["sdv_gateway_config.json<br/>(UID to package allowlist)"]
    SESS --> COMM["RPC / Data Tunnel agents"]
    COMM --> XVM["SOME/IP across VMs<br/>(Section 62.8)"]
    XVM --> BUNDLE["Vehicle service bundle<br/>in SDV Core VM"]
```

### 62.7.12 组合一切：参考设备

`device/google/sdv` 将平台连接到可构建的产品中。OEM 产品打算继承一个 SDV“基础”目标加上一个供应商目标（`device/google/sdv/README.md`）。基础目标是 `sdv_base`（仅通信栈）、`sdv_core_base`（完整的核心服务集）、`sdv_media_base`（核心加媒体 API）和 `sdv_ivi_base`（能够与另一个虚拟机上的 SDV 服务通信的 AAOS IVI）。规范性的“核心虚拟机中运行什么”列表是 `device/google/sdv/sdv_core_base/sdv_packages_core_services.mk`：生命周期客户端库、`orch_config.textproto`、`sdv_lifecycle_agent`、`sdv_orchestration_agent`、`sdv_service_bundles_registry_agent`、`lifecycle_service_bundle_runner`、`sdv_someip_broker_agent_comms`、`sdv_update_manager_agent`、`sdv_health_monitor`、`sdv_vsidl_provider_agent`、通信栈代理（`dt_agent`、`rpcagent`、`sdv_sd_agent`）以及匹配的 APEX（`com.android.sdv.health`、`com.android.sdv.orchestrator`、`com.android.sdv.update_manager`、`com.android.sdv.vsidl_provider`、`com.android.sdv.dt`）。同一文件要求一个 SOME/IP 代理配置，并警告如果未安装 SOME/IP 代理，因为未配置传输代理的核心虚拟机无法与任何东西通信。

示例 lunch 目标（`device/google/sdv/AndroidProducts.mk`）是这些基础的 Cuttlefish 和 ARM64 实例：`sdv_core_cf`、`sdv_core_perf_cf`、`sdv_core_tiny_cf`、`sdv_ivi_cf`、`sdv_media_cf`、`sdv_media_har_arm64` 及其 `*_arm64`/`*_cf` 对等体。（显示安全媒体-HAR Cuttlefish 目标 `sdv_media_har_cf` 位于单独的设备树 `device/google/sdv_display_safety/` 中，而非 `device/google/sdv/`。）将核心虚拟机和 IVI 虚拟机一起启动——如 `device/google/sdv/cuttlefish_multi_tenancy/` 所配置——是最小的端到端 SDV 系统：一个托管包的无头核心，一个通过网关访问它们的 AAOS IVI，以及它们之间的通信结构。
## 62.8 SDV 中间件与车辆通信

第 62.7 节介绍了 Android 17 中引入的软件定义车辆（Software Defined Vehicle，SDV）平台：一个无头（headless）车辆 Android 操作系统，其中 *Core* VM 运行无界面的车辆服务，同时运行一个或多个 Android Automotive OS（AAOS）车载信息娱乐（In-Vehicle Infotainment，IVI）VM 以及非 Android 汽车 ECU。该节涵盖了架构概览、Core VM 以及驱动捆绑包（bundle）生命周期的编排。本节将进一步深入到将所有这些组件连接在一起的 *通信结构（communication fabric）*：VSIDL 接口定义语言及其 Rust 代码生成器、包含安全网格的三代理中间件（服务发现、数据隧道、RPC）、承载跨 VM 和跨 ECU 流量的 SOME/IP 协议栈、允许普通 AAOS 应用和 VHAL 接入该结构的 SDV 网关，以及构建在此之上的汽车域服务目录（诊断、配置、校准、车辆模式、用户配置文件）。源代码几乎全部位于 `system/software_defined_vehicle/` 下，稳定的契约位于 `hardware/sdv/interfaces/`。

### 62.8.1 结构的形态

如果说 Binder 是进程在 *单个* Android VM *内部* 通信的方式（第 9 章），那么 SDV 中间件就是服务捆绑包 *跨* VM 以及与物理上独立的 ECU *之间* 通信的方式。其设计借鉴了 Android 的惯用风格——AIDL 契约、注册表、身份感知调用——但将其扩展到单个车辆内互不信任的计算节点网络中。

本节中反复出现三个概念：

- **Service Bundle（服务捆绑包）**——SDV 的部署单元，相当于 Android 中的服务。一个捆绑包发布主题、订阅主题，并提供或消费 RPC 服务。其接口使用 VSIDL 描述（§62.8.2）。
- **FQIN（完全限定实例名称，Fully Qualified Instance Name）**——捆绑包实例在车辆范围内的身份标识。`ServiceFqin`（`hardware/sdv/interfaces/middleware/service_discovery/google/sdv/identity/ServiceFqin.aidl`）由四个字符串组成：`sdvVmName`、`sdvPackageName`、`serviceBundleName` 和 `serviceInstanceName`（最后一个由编排器在加载时分配）。FQIN 会被嵌入 TLS 证书中，以便网格可以对等体验证。
- **SID（服务 ID，Service ID）**——一个 64 位数字标识，运行时用于快速查找。`ServiceIdentity`（`.../identity/ServiceIdentity.aidl`）将 `long sid` 与一个 EC 公钥以及人类可读的 FQIN 配对。

#### 三个中间件代理

在任何 VM 内部，服务捆绑包通过三个代理访问结构，每个代理都是在 `hardware/sdv/interfaces/middleware/` 中定义的 Binder 服务：

- **服务发现（Service Discovery）**（`service_discovery/`）负责注册、查找和监视服务单元和主题。
- **数据隧道（Data Tunnel）**（`data_tunnel/`）通过 Android 快速消息队列（FastMessageQueue，FMQ）传输命名主题的发布/订阅流量。
- **RPC**（`rpc/`）通过套接字（socket）传输请求/响应调用。

捆绑包不需要逐一连接这些代理。生命周期管理器（§62.7.4）会向每个捆绑包提供一个一次性的 `ContextInitializationToken`（`hardware/sdv/interfaces/middleware/ctx/aidl/google/sdv/comms/ContextInitializationToken.aidl`），该令牌包含了它所需的所有四个 Binder 连接：

```java
// Source: hardware/sdv/interfaces/middleware/ctx/aidl/google/sdv/comms/ContextInitializationToken.aidl:31
parcelable ContextInitializationToken {
    ServiceIdentity identity;
    IServiceRegistrationAgent sr_agent;
    IServiceDiscoveryAgent sd_agent;
    IAgentService dt_agent;          // Data Tunnel
    IRpcAgent rpc_agent;
}
```

令牌的注释明确说明了其生命周期：它是“由 LifecycleManager 向服务捆绑包签发的一次性 Context 初始化值，使它们能够创建 SDV SDK Context 对象。”捆绑包从该令牌构建其 SDK `Context`，其余一切都是在此基础上进行的。

从捆绑包到线路的整体分层如下所示。

服务捆绑包如何访问结构，以及结构如何访问其他 VM 和 ECU

```mermaid
graph TB
    subgraph App["Service Bundle (Rust, VSIDL generated_rs)"]
        SDK["SDV SDK Context<br/>(from ContextInitializationToken)"]
    end

    subgraph Agents["Per-VM middleware agents (Binder)"]
        SD["Service Discovery<br/>(sd_agent, Rust)"]
        DT["Data Tunnel<br/>(dt_agent, C++, FMQ)"]
        RPC["RPC agent<br/>(IRpcAgent, sockets)"]
    end

    subgraph Sec["Identity and security"]
        ID["Identity Agent<br/>(SID + FQIN)"]
        CA["Certificate Authority<br/>(per-VM, mTLS)"]
        AZ["Authz service<br/>(ACL / permission)"]
    end

    subgraph Wire["Cross-VM and cross-ECU"]
        BROK["SOME/IP broker<br/>(Rust)"]
        STACK["SOME/IP stack agent<br/>(C++, vsomeip)"]
        ECU["External ECUs<br/>(non-Android)"]
    end

    SDK --> SD
    SDK --> DT
    SDK --> RPC
    SD --> ID
    SD --> CA
    SD --> AZ
    SD --> BROK
    DT --> BROK
    RPC --> BROK
    BROK --> STACK
    STACK <--> ECU
```

### 62.8.2 VSIDL：描述服务并生成 Rust 代码

SDV 不会手动编写在捆绑包之间移动消息的编组（marshalling）代码。它使用 *车辆服务接口定义语言（Vehicle Service Interface Definition Language，VSIDL）* 描述服务，并生成中间件绑定，就像 AIDL 生成 Binder 桩代码一样。该工具链位于 `system/software_defined_vehicle/vsidl/` 下，使用 Rust 编写。

#### .vsidl 和 .proto 目录

一个 *目录（catalog）* 是包含两类文件的目录：定义消息类型的 `.proto` 文件，以及定义服务捆绑包的 `.vsidl` 文件。编译器 README 说明了这种划分：“从 `.proto` 文件中读取消息名称、RPC 接口和类型定义。从 `.vsidl` 文件中读取服务捆绑包定义”（`system/software_defined_vehicle/vsidl/vsidlc/README.md`）。

`.vsidl` 文件本身是 textproto 格式，符合 `system/software_defined_vehicle/vsidl/language/src/protos/sdv/vsidl/v1/syntax.proto` 中的语法。一个捆绑包声明它发布和订阅的主题，以及它提供或调用的 RPC 服务：

```protobuf
// Source: system/software_defined_vehicle/samples/vsidl/complex/catalog/complex_message_publisher.vsidl:18
package: "com.android.sdv.sample.complex"

service_bundle {
    name: "ComplexMessagePublisher"

    publisher {
        message: "ComplexMessage"
        topic: "complex-message"
        capacity: 50
    }

    server {
        service: "ComplexMessageRPC"
        channel: "complex-message-rpc"
    }
}
```

订阅者/客户端捆绑包是镜像结构：一个 `subscriber` 块命名相同的主题，一个 `client` 块命名相同的 RPC 通道。主题是 *命名的*——这里为 `complex-message`——并且该名称是两端的汇合点，在编写时无需知道对方的 FQIN。

#### vsidlc 和 generated_rs

编译器 `vsidlc`（`system/software_defined_vehicle/vsidl/vsidlc/`）递归遍历目录，并将 Rust 中间件绑定输出到 `output/generated_rs` 目录（根据其 README）。它内部运行一个小型的生成步骤流水线——服务捆绑包绑定、RPC 绑定、诊断绑定以及生成的 `Android.bp`——位于 `system/software_defined_vehicle/vsidl/vsidlc/src/rust/steps/` 下。输出是 SDV 版的 AIDL 桩代码：捆绑包代码链接的带类型发布者/订阅者/服务器/客户端句柄，因此应用逻辑永远不会直接接触线路格式。

一个配套工具 `vsidl_rc_generator`（`system/software_defined_vehicle/vsidl/vsidl_rc_generator/`）生成代理加载的 *运行时* 配置，而不是捆绑包链接的代码。其 README 列出了输出：“目录中使用的 Protobuf 消息的模式、SOME/IP 映射文件、诊断声明”，序列化为 `vsidl-config.binpb`、`someip-config.binpb` 和 `diagnostics-config.binpb`。

#### SOME/IP 转换模式

由于主题可能需要跨越 SOME/IP 总线才能到达非 Android ECU，消息类型会携带一个 *转换模式（translation mode）*，用于决定 SOME/IP 层如何处理其字节。解析器识别三种模式（`system/software_defined_vehicle/vsidl/language/src/parser/converter.rs`）：`INTERPRET_AS_BYTES`、`DYNAMIC_LIBRARY` 和默认的 `REFLECTION`。`someip_translation_generator`（`system/software_defined_vehicle/some_ip/someip_translation_generator/`）读取这些标签并生成转换代码：其 README 记录了处理标记为 `INTERPRET_AS_BYTES` 的消息的 `static-lib` 模式（字节按原样发送到线上），以及用于标记为 `DYNAMIC_LIBRARY` 的消息的 `dyn-lib` 模式（转换代码编译成共享库）。这是 SDV 的 protobuf 格式消息与 SOME/IP 固定线路布局之间的接缝。

#### VSIDL 提供者代理

目录元数据还必须在运行时是可查询的——有时是从不同的 VM。`sdv_vsidl_provider_agent`（`system/software_defined_vehicle/vsidl/provider/agent/sdv/`）是一个 RPC 服务，用于回答描述符查询：发布描述符、RPC 方法描述符、消息描述符和诊断声明。其客户端库（`system/software_defined_vehicle/vsidl/provider/clientlib/`）可以通过三种方式获取这些元数据——从本地配置文件、从设备上的 APEX 文件，或通过委托给另一个 VM 的提供者代理——因此工具或捆绑包可以内省（introspect）位于对等 VM 上的服务捆绑包。也存在一个用于 IVI 侧的 `ivi/` 变体代理。

### 62.8.3 中间件：发现、数据隧道、RPC 和安全网格

VSIDL 涵盖了契约，而运行时结构则是三个代理及其下层的身份和安全层。实现位于 `system/software_defined_vehicle/middleware/` 下；契约位于 `hardware/sdv/interfaces/middleware/`。

#### 服务发现

`IServiceRegistrationAgent` 注册服务单元并返回一次性的 `RegistrationToken`；`IServiceDiscoveryAgent` 查找和监视单元。注册调用携带单元名称、其 `UnitType`、ACL 和应用元数据（`.../service_discovery/discovery/IServiceRegistrationAgent.aidl`），而发现提供基于类型和名称的查找以及主题枚举：

```java
// Source: hardware/sdv/interfaces/middleware/service_discovery/google/sdv/service_discovery/discovery/IServiceDiscoveryAgent.aidl
ServiceUnitDefinition getServiceUnit(in ServiceFqin fqin, in String unitName);
// ... plus listServiceUnitsByType/ByName, fetchPublishersByTopicName, listTopics
```

第三个接口 `ITransportSupportAgent` 允许传输层（例如 SOME/IP 代理）将 `RegistrationToken` 兑换成完整的 `ServiceUnitDefinition`，并附加传输特定的元数据。这种间接方式使得线路层能够了解对于逻辑上注册的服务，实际上应该将字节发送到哪里。服务发现代理本身 `sdv_sd_agent` 使用 Rust 编写（`system/software_defined_vehicle/middleware/service_discovery/sdv_sd_agent/srcs/main.rs`）。

#### 数据隧道

数据隧道是命名主题的发布/订阅（pub/sub）。`IAgentService`（`hardware/sdv/interfaces/middleware/data_tunnel/aidl/google/sdv/data_tunnel/IAgentService.aidl`）允许发布者注册一个发布——交出它将写入的快速消息队列的 `MQDescriptor`——并且订阅者通过单元标识符或主题名称进行连接：

- `Connect(long sid, out ClientDescriptor)` 建立每个客户端的通道。
- `RegisterPublication(RegistrationToken, MQDescriptor<byte,...>, out PublicationDescriptor)` 注册一个由发布者分配的 FMQ 支持的主题。
- `SubscribeToPublicationExtended(SubscriptionParams, out SubscriptionResult)` 订阅并带有就绪监听器。
- `GetLastMessageByTopic(UnitType, String topicName, out byte[])` 读取主题的最新值。

使用 FMQ 意味着同一 VM 内的发布/订阅实际上是通过共享内存的零拷贝；跨 VM 的主题则通过 SOME/IP 代理传输。数据隧道代理使用 C++ 编写，并附带一个配套的 APEX `com.android.sdv.dt`，该 APEX 包含控制跨 VM 数据隧道通信的 ACL（`system/software_defined_vehicle/middleware/data_tunnel/apex/Android.bp`）。

#### RPC

RPC 是基于套接字的请求/响应。`IRpcAgent`（`hardware/sdv/interfaces/middleware/rpc/google/sdv/rpc/IRpcAgent.aidl`）小而精确：服务器兑换 `RegistrationToken` 以获取要监听的套接字，客户端请求连接到命名服务器：

```java
// Source: hardware/sdv/interfaces/middleware/rpc/google/sdv/rpc/IRpcAgent.aidl:26
interface IRpcAgent {
    ParcelFileDescriptor registerServer(in RegistrationToken token);
    void registerServerPort(in RegistrationToken token, int port);
    ParcelFileDescriptor getFdConnection(in long sid, @utf8InCpp String unitName);
    @utf8InCpp String getAddressConnection(in long sid, @utf8InCpp String unitName);
    @utf8InCpp String getNetworkInterfaceName();
}
```

`getNetworkInterfaceName()` 返回代理绑定的网络接口——默认是 §62.8.4 中讨论的专用 SDV-RPC VLAN。

#### 身份、证书网格和授权

上述代理之所以安全，是因为其下层有一个安全层。它包含三个部分，全部位于 `hardware/sdv/interfaces/middleware/service_discovery/google/sdv/` 下：

- **身份（Identity）**（`identity/IIdentityAgent.aidl`）创建和验证 `ServiceIdentity` 记录：`createIdentity(EcPublicKey, ServiceFqin, ...)`、`verifyIdentity(...)` 以及按 SID、FQIN 或操作系统进程标识符进行查找。
- **证书颁发机构（Certificate Authority，CA）**（`ca/ICertificateAuthority.aidl`）为 FQIN 颁发 X.509 证书。`requestCertification(String request)` 接受一个 PEM PKCS#10 请求，其主题备用 DNS 名称编码了 FQIN；`addAuthoritiesListener(...)` 允许对等方在 VM 加入或离开时获知。CA 受启动状态限制——在 UNLOCKED 启动模式下 `isEnabled()` 返回 false，在 LOCKED 模式下返回 true。
- **授权（Authorization）**（`authz/IAuthzService.aidl`）回答 `isAuthorized(subject_fqin, object_fqin, object_service_unit_name)` 问题，以便中间件可以拒绝策略不允许的捆绑包之间的调用。

证书材料为 EC（P-256）；构建自签名每 VM 根证书的辅助代码将 BASE32 FQIN 编码到证书主题和主题备用名称中（`system/software_defined_vehicle/middleware/crypto_rpc/src/cert.rs`）。`crypto_rpc` 库的 README 直接说明了耦合关系：它“为 RPC 启用 TLS”，并且“服务发现和 SDV RPC 库在 X509 证书签名和使用方面相互依赖。”

结果是 **安全网格（secure mesh）**：每个 SDV VM 运行自己的 CA，并且 CA 集合在 VM 之间共享，以便任何节点都可以验证任何对等方的证书。`IMeshStatus`（`.../mesh/IMeshStatus.aidl`）报告此 VM 是否已连接到车辆的 `vvmconfig` 中声明的所有其他 VM（`isComplete()`）以及每个对等方的 `PeerConnectionStatus`。网格配置通过 `IUdsPubsProvisioner`（`.../mesh/provisioning/IUdsPubsProvisioner.aidl`）写入信任存储文件 `/vvmtruststore/uds_pubs`，并且该步骤仅在 UNLOCKED 启动模式下可用——设备先配置，然后锁定。

三个代理之下的安全和身份层

```mermaid
graph LR
    BUNDLE["Service Bundle"] -->|register| SR["IServiceRegistrationAgent"]
    SR -->|"createIdentity()"| ID["IIdentityAgent<br/>(SID + FQIN)"]
    SR -->|"requestCertification()"| CA["ICertificateAuthority<br/>(per-VM root, P-256)"]
    BUNDLE -->|"call peer"| AZ["IAuthzService<br/>(isAuthorized)"]
    CA -->|"share roots"| MESH["Secure mesh<br/>(IMeshStatus, uds_pubs)"]
    MESH -->|"mTLS peers"| PEER["Other SDV VMs"]
    AZ -->|"allow / deny"| RPC["RPC / Data Tunnel<br/>over mTLS"]
```

### 62.8.4 SOME/IP：跨越 VM 和 ECU 边界

同一 VM 内的流量保持在 Binder 和 FMQ 内。一旦主题或 RPC 需要到达另一个 VM 或非 Android ECU，它就会通过两个协作的进程进入 **SOME/IP**——AUTOSAR 汽车服务协议——这两个进程位于 `system/software_defined_vehicle/some_ip/` 下。

#### 协议栈代理与 vsomeip

`sdv_someip_stack_agent` 使用 C++ 编写。它封装了开源的 `vsomeip` 库：`StackImpl` 构造 `vsomeip::runtime::get()` 并创建一个 vsomeip 应用程序（`system/software_defined_vehicle/some_ip/vsomeip_stack/src/stack.cpp`），然后暴露一个 Binder 接口 `ISomeIpStack`。线路配置——此节点提供的 SOME/IP 服务 ID 和实例 ID、它们的 TCP/UDP 端口以及服务发现多播组——位于 `system/software_defined_vehicle/some_ip/vsomeip_stack/vsomeip_config.json` 中，这是标准的 vsomeip 配置文件格式。

`ISomeIpStack`（`hardware/sdv/interfaces/some_ip/stack_agent/aidl/google/sdv/someip/ISomeIpStack.aidl`）是 SDV 世界与 SOME/IP 线路之间的边界，并且在两侧都使用原始的 `byte[]` 负载进行通信：

```java
// Source: hardware/sdv/interfaces/some_ip/stack_agent/aidl/google/sdv/someip/ISomeIpStack.aidl
byte[] rpc_transact(in SomeIpService service, char method_id, in byte[] payload);   // sync RPC
void   rpc_oneway  (in SomeIpService service, char method_id, in byte[] payload);   // fire-and-forget
oneway void monitor_service(in SomeIpService service);                              // track availability
oneway void publish(in SomeIpService service, char event_id, in byte[] payload);    // emit event
void subscribe_eventgroup(in SomeIpService service, char eventgroup, in char[] event_ids);
```

`SomeIpService` 是 SOME/IP 三元组——一个 16 位 `service_id`、一个 16 位 `instance_id` 和一个 `SomeIpServiceVersion`（`byte major`、`int minor`）——定义在相同目录下的 `SomeIpService.aidl` 和 `SomeIpServiceVersion.aidl` 中。

#### 代理

协议栈代理只知道 SOME/IP。将 SDV 的主题、RPC 通道和 protobuf 消息映射到 SOME/IP 服务、事件和方法 ID 是 `sdv_someip_broker_agent_comms` 的职责，该代理使用 Rust 编写。其模块标头说明了其用途：“此代理负责启用 SOME/IP 通信与 SDV 之间的通信”（`system/software_defined_vehicle/some_ip/broker_agent_comms/src/main.rs`）。代理具有用于服务发现、发布/订阅和 RPC 的子模块，以及一个 `translator`，它使用 `vsidl_rc_generator`（§62.8.2）生成的映射在 SOME/IP 字节和 SDV 类型之间进行转换。它通过 Binder（`google.sdv.someip.ISomeIpStack/default`）连接到协议栈代理，并注册回调，以便 SOME/IP 事件、可用性更改和入站 RPC 请求被路由回 SDV 代理。

#### 回调：双向流量流动方式

`ISomeIpStack` 与代理注册的三个回调接口配对，以实现双向流量：

- `ISomeIpServiceAvailabilityCallback`——协议栈告诉代理 SOME/IP 服务何时出现或消失（SOME/IP 服务发现）。
- `IEventNotificationCallback`——协议栈将订阅的 SOME/IP 事件传递给代理，代理将其分发给数据隧道订阅者。
- `IRpcRequestCallback`——`byte[] onRpcRequest(SomeIpService, char method_id, byte[] payload)`：协议栈将入站 SOME/IP RPC 请求传递给代理，并将返回的字节作为响应发送回去。

另一个小型接口 `ISomeIpLoadIndicators`（`hardware/sdv/interfaces/some_ip/load_indicators/aidl/.../ISomeIpLoadIndicators.aidl`）报告一个单一的 `int pendingSomeIpEventCounter`：零表示空闲，正值表示未处理 SOME/IP 事件队列的深度，负值表示错误——协议栈代理定期采样的廉价实时背压信号。

出站 RPC 和入站事件的完整往返流程

```mermaid
sequenceDiagram
    participant B as Service Bundle
    participant RA as RPC agent / Data Tunnel
    participant BR as SOME/IP broker (Rust)
    participant ST as SOME/IP stack agent (C++)
    participant E as External ECU

    Note over B,E: Outbound RPC (SDV bundle calls an ECU)
    B->>RA: call remote service
    RA->>BR: route by FQIN
    BR->>ST: rpc_transact(service, method_id, bytes)
    ST->>E: SOME/IP request over vsomeip
    E-->>ST: SOME/IP response
    ST-->>BR: response bytes
    BR-->>RA: translated reply
    RA-->>B: result

    Note over B,E: Inbound event (ECU notifies the vehicle)
    E->>ST: SOME/IP event
    ST->>BR: onEvent(service, event_id, bytes)
    BR->>RA: publish to Data Tunnel topic
    RA->>B: deliver to subscriber
```

#### SDV-RPC VLAN

SDV-RPC 流量在一个专用的 VLAN 上传输，以便与普通网络隔离和单独管制。接口名称可以设置为引导配置变量 `androidboot.sdv.rpc.interface=sdv_rpc`，或通过 `SDV_RPC_INTERFACE` 构建变量设置，参考 Cuttlefish 目标（`sdv_core_cf`、`sdv_ivi_cf`）默认使用 `sdv_rpc`（`system/software_defined_vehicle/sdv_gateway/README.md`）。运行时，网关和网络服务从 `ro.boot.sdv.rpc.interface` 系统属性中读取它（`system/software_defined_vehicle/sdv_gateway/service/cpp/SdvGatewayService.cpp`）。

### 62.8.5 SDV 网关：将 IVI 和 VHAL 引入结构

到目前为止，中间件假设的是基于 VSIDL 构建的、感知 SDV 的 Rust 捆绑包。但 AAOS IVI VM 中充满了普通的 Java 应用和一个 Vehicle HAL，它们对 FQIN、注册令牌或安全网格一无所知。**SDV 网关（SDV Gateway）**（`system/software_defined_vehicle/sdv_gateway/`）是允许这些非 SDV 感知客户端访问结构的适配器。它主要使用 C++ 实现（`service/`、`libsdvgateway` 和 `vhal_proxy` 部分），并使用 Java 实现网络服务和客户端 SDK。第 62.7.11 节从 AAOS 方面介绍了网关；本节详细说明其接口。

#### 会话模型

客户端首先获取网关，然后打开一个会话。`ISdvGateway`（`hardware/sdv/interfaces/sdv_gateway/google/sdv/gateway/ISdvGateway.aidl`）故意保持最小——只有 `getVersion()` 和 `createSession()`——并且一个进程一次只能持有一个会话。`ISdvGatewaySession`（`.../ISdvGatewaySession.aidl`）是重要的接口；它镜像了三个中间件代理，但面向不受信任的调用者：

- `initComms(InitCommsParams)`——建立会话的通信。`InitCommsParams`（`.../InitCommsParams.aidl`）携带调用者的 `PublicKey` 以及它请求使用的三个 FQIN 字符串：`sdvPackageName`、`serviceBundleName`、`serviceInstanceName`。
- `registerRpcServer(RegisterRpcServerParams)` / `findRpcServerByName(FindRpcServerByNameParams)`——RPC 的网关端；查找结果返回一个 `SocketAddress`、一个主题备用名称和对等 VM 名称。
- `createPublication(CreatePublicationParams)` 返回 `IDataTunnelPublication`，以及 `subscribeToPublicationByName(...)`——数据隧道的网关端。
- `rpcCredentialsConfig()` 返回 `RpcCredentialsConfigResult`（一个 `useInsecureRpc` 标志加上主题备用名称），`requestCertificateChain(...)` 和 `setAuthoritiesListener(...)`——证书网格的网关端。

状态以 `SdvGatewayStatusCode`（`.../SdvGatewayStatusCode.aidl`）形式返回，这是一个 gRPC 风格的枚举（`OK`、`CANCELLED`、… `UNAUTHENTICATED`）。

#### 特权接口

在公共会话之后，网关还暴露了一组 *特权* 接口，位于 `hardware/sdv/interfaces/sdv_gateway/google/sdv/privileged/` 下，保留给受信任的系统服务而非任意应用使用：

- `IPrivilegedGatewayNetworking`（`privileged/gatewaynetworking/`）——仅由 Java 的 `sdv_gatewaynetworking_service` 使用。它提供 `getRpcNetworkInterfaceName()`、`setRpcNetworkHandle(long)`、`onCarPowerStateChanged(CarPowerState)` 和监听器注册。`CarPowerState` 枚举了 AAOS 电源状态（`WAIT_FOR_VHAL`、`ON`、`SHUTDOWN_PREPARE`、`SUSPEND_ENTER`、`HIBERNATION_ENTER`、…），以便结构能够响应车辆电源转换。
- `IPrivilegedIdentityAgent`、`IPrivilegedServiceRegistrationAgent`、`IPrivilegedServiceDiscoveryAgent`——与 §62.8.3 中相同的身份/注册/发现操作，但带有一个显式的 *进程标识符* 参数，以便网关可以代表特定客户端进程而不是自身行事。

网关 AIDL 是版本化的并冻结在 `hardware/sdv/interfaces/sdv_gateway/aidl_api/` 下：公共 `google.sdv.gateway` 包为 API v3（保留了 v1/v2 快照），特权包为混合版本——`gatewaynetworking` 为 v3，`identity` 和 `service_discovery` 为 v2——与任何稳定的 AIDL HAL 相同的向后兼容性规则（第 10 章）。

#### VHAL 代理

网关的旗舰客户端是 **VHAL 代理（VHAL proxy）**（`system/software_defined_vehicle/sdv_gateway/vhal_proxy/libvhal_proxy/`）。它允许 Vehicle HAL 服务将车辆属性作为数据隧道主题对外提供，反之亦然。根据其 README，`VhalProxy`“处理解析 VHAL 代理配置文件、订阅通过数据隧道发布者定义的服务，以及从这些服务读取 protobuf 消息。对于每条消息，此库处理将每个属性 ID 和区域 ID 对的 protobuf 值转换为对应的 `VehiclePropValue`。”其 API 表面包含四个调用：`ReadMessages`、`WriteMessages`、`Subscribe` 和 `Unsubscribe`。配置文件将 protobuf 消息类型映射到 VHAL 属性/区域对以及数据隧道操作（订阅或发布）——示例位于 `system/software_defined_vehicle/samples/vhal_proxy/sdv_emulated_vhal/VhalProxySampleConfig.json`。

这就是使标准的 AAOS CarService（§62.1）能够在 SDV 上工作的原因：CarService 从 VHAL 读取车辆属性，就像在单 VM 设备上一样，而 VHAL 代理静默地从 Core VM 中运行的车辆服务获取这些属性，通过网关，经过结构。

#### UID 白名单

由于网关允许不受信任的进程声明 SDV 包名称（FQIN 的第二个元素），它必须监管哪个进程可以声明哪个名称。这就是 `sdv_gateway_config.json` 的职责，安装于 `/vendor/etc/sdv_gateway_config.json`。README 明确指出：该文件包含“本机服务（例如 VHAL）在调用 `initComms` 时允许使用的 SDV 包名称（FQIN 的第二个元素）”，并且“空的配置将阻止所有本机应用使用 SDV 网关。”

白名单以进程 UID 为键（与 §62.7.11 使用的键相同）：

```json
// Source: system/software_defined_vehicle/sdv_gateway/README.md (config example)
{
  "allowed_native_packagename": {
     "2942": [ "com.oemspecific.vhal" ]
  },
  "propagate_rpc_network_changes_to_data_tunnel": false,
  "propagate_rpc_network_changes_to_service_discovery": false
}
```

这里的 UID `2942` 只能注册 `com.oemspecific.vhal` SDV 包名称；UID 为 `-1` 表示将所有名称授予所有 UID。README 建议为每个本机网关客户端分配一个唯一的 AID，并且只白名单化它真正需要的名称，“以增加一层安全性，防止服务发现身份被危及或滥用。”两个 `propagate_rpc_network_changes_*` 标志在参考配置文件 `device/google/sdv/sdv_ivi_base/sdv_gateway_config.json` 中均为 `false`，它们控制 SDV-RPC VLAN 更改是否推送到数据隧道和服务发现代理（仅当这些代理共享 RPC 接口而不是运行在单独的 VLAN 上时才相关）。

### 62.8.6 汽车服务：域目录

到目前为止的结构是与域无关的基础管道。在此基础上，`system/software_defined_vehicle/automotive_services/` 提供了 *汽车特定* 的目录服务。该仓库的 README 列出了五个服务：“诊断、配置、校准、车辆模式、用户配置文件。”这些服务使用 VSIDL/proto 定义，并使用 Rust 实现为普通服务捆绑包，运行在数据隧道和 RPC 代理之上。

#### 诊断（ISO 14229-1 / AUTOSAR）

诊断是五个服务中最为完善的，也是最清晰地展示了 SDV 采纳汽车标准而非自行发明。其 README 直接说明了血统：“API 基于 ISO 14229-1:2020 和 AUTOSAR 诊断事件管理器标准”（`system/software_defined_vehicle/automotive_services/diagnostics/README.md`），并链接了 ISO 14229-1:2020（UDS）和 AUTOSAR DEM 规范作为外部参考。

位于 `system/software_defined_vehicle/automotive_services/diagnostics/vsidl/v1/` 下的接口集直接映射到 UDS：

- `diagnostics_manager_service.proto`——服务用于从诊断管理器查询连接参数的 RPC API。
- `connection.proto`——`SessionType`（根据 UDS，包括默认、编程、扩展诊断、安全系统诊断会话）和 `ConnectionParameters`（源/目标地址、会话类型）。
- `event.proto`——故障事件，其 `Status` 枚举（PASS、FAIL、PRE_PASS、PRE_FAIL）遵循 AUTOSAR 诊断事件管理器，并包含一个 `OperationCycle`（START/STOP/RESTART）和一个通过数据隧道发布的 `EnableCondition`。
- `response_code.proto`——ISO 14229-1 否定响应码。
- 标准 UDS 例程的每个服务接口：`routine_control_service.proto`、`io_control_service.proto`、`ecu_reset_service.proto`、`security_access_service.proto`、`authentication_service.proto`、`file_transfer_service.proto` 和 `fault_listener_service.proto`。

一个参考实现 `sdv_diagnostics_agent`（`system/software_defined_vehicle/automotive_services/diagnostics/tests/agent/src/main.rs`）将这些连接在一起，并监听 DoIP（基于 IP 的诊断，ISO 13400）流量——外部诊断测试仪到达车辆的路径。

#### 配置、校准、车辆模式、用户配置文件

其余四个服务遵循相同的模式——proto 定义的 VSIDL 服务，Rust 实现：

- **配置 / 校准（ConCal）**（`automotive_services/concal/`）允许服务在运行时重新配置和校准。`ConCalCalibrationService`（`concal/catalog/concal_calibration_service.proto`）暴露 `GetCalibrationConfigIds`、`StartCalibration`、`UpdateConfigForCalibration` 和 `FinishCalibration`，并带有配套的注册、更新和通知服务。
- **用户配置文件（User Profile）**（`automotive_services/user_preferences/`）管理每个用户的设置。`UserPreferencesManagementService`（`user_preferences/vsidl/v1/user_preferences_management_service.proto`）提供 `RequestSettingsChange`、`SubscribeToSettingsChangeAndGetSettings` 和 `UnsubscribeFromSettingsChange`，以及管理、注册和更改通知服务。
- **车辆模式（Vehicle Mode）**在目录 README 中被列为五个汽车服务之一；车辆电源状态处理本身位于 Vehicle Power Manager（`system/software_defined_vehicle/vpm/`）中，与编排一起在第 62.7.7 节中介绍。

### 62.8.7 示例和工具

SDV 附带了异常大量的可运行示例和主机工具，因为一个分布式的多 VM 结构很难仅从契约中学习。

#### 示例

`system/software_defined_vehicle/samples/` 包含参考捆绑包，每个都有其自己的 README：

- **quickstart**（`samples/quickstart/`）将两个捆绑包（一个 `Manager` 和一个 `Monitor`）打包到一个 APEX 中，使用 `vsidlc` 生成的 Rust 中间件，演示从 `.vsidl` 到可部署、生命周期启动的捆绑包的端到端流程。
- **qos_scheduling**（`samples/qos_scheduling/`）展示影响 CPU 密集型捆绑包的调度配置文件。
- **tracing** 对 C++（Perfetto SDK）和 Rust（`tracing` crate 加 `libatrace_rust`）捆绑包进行插桩，并显示 AIDL 调用自动发出 ATrace 事件。
- **sdv_gateway**（`samples/sdv_gateway/`）是一个通过网关客户端库访问 SDV 服务的 IVI 应用，结合 TLS 执行服务发现、数据隧道和 RPC。
- **oem_partition_update_client** 演示 OEM A/B 分区更新流程（准备、激活、提交、回滚），通过一个 `OemUpdater` crate 实现。
- **cujs**（`samples/cujs/`）是一大组关键用户旅程（Critical User Journeys）——发布/订阅、RPC、带电源休眠的发布/订阅、多发布者和鲁棒性场景——同时也作为跨 VM 的集成测试。

#### 主机工具

`system/software_defined_vehicle/tools/` 包含主机端、主要用 Rust 编写的工具，支持构建和配置流程：

- **regenerator**（`tools/regenerator/`）重新运行 `vsidlc` 以刷新生成的中间件目录，由记录输出路径、依赖目录和生成器标志的 `CATALOG_UPDATE` textproto 文件驱动。
- **vvmconfig_generator**（`tools/vvmconfig_generator/`）将人类可读的 JSON 车辆-VM 拓扑转换为服务发现代理使用的 CBOR `vvmconfig` 二进制大对象——JSON 保存在 git 中，构建时生成二进制 CBOR。
- **sdv_provisioning_tool**（`tools/sdv_provisioning_tool/`）驱动安全网格配置：它等待网格完成，写入 `/vvmtruststore/uds_pubs`，并返回其 SHA-256 作为工厂信任锚。
- **vhal_json_generator**（`tools/vhal_json_generator/`）是一个 Rust 主机二进制文件，读取 VSIDL VHAL 映射并生成 VHAL 代理（§62.8.5）加载的 JSON 配置。
- **test_uds_certs_generator**（`tools/test_uds_certs_generator/`）生成用于开发和测试网格的 `uds_certs` 文件。
## 62.9 动手实践

### 练习 62.1：探索 CarService 服务

列出由 `ICarImpl` 注册的所有服务：

```bash
# On an automotive emulator or device:
adb shell dumpsys car_service --services

# List all VHAL properties:
adb shell dumpsys car_service --hal

# Check occupant zone configuration:
adb shell dumpsys car_service --occ-zone
```

检查 CarService 的初始化时机：

```bash
# View initialization trace:
adb shell dumpsys car_service --print-timing

# Or look at the system property:
adb shell getprop boot.car_service_created
```

### 练习 62.2：检查车辆 HAL 属性

使用汽车服务 shell 查询车辆属性：

```bash
# Get vehicle speed:
adb shell cmd car_service get-property-value PERF_VEHICLE_SPEED

# Get gear selection:
adb shell cmd car_service get-property-value GEAR_SELECTION

# List all property configs (or one config by name/id):
adb shell cmd car_service get-carpropertyconfig

# Set HVAC temperature (on emulator):
# set-property-value <PROPERTY> <areaId> <data>
adb shell cmd car_service set-property-value HVAC_TEMPERATURE_SET 49 22.5
```

### 练习 62.3：追踪 VHAL 属性事件

使用 `atrace` 跟踪整个软件栈中的属性变化：

```bash
# Start tracing with car_service tag:
adb shell atrace --async_start -c -b 8192 car_service

# Trigger a property change (e.g., change gear on emulator)
# ... interact with the emulator's vehicle controls ...

# Stop tracing:
adb shell atrace --async_stop > car_trace.html

# Look for spans:
# VehicleHal.onPropertyEvent
# PropertyHalService.onHalEvents
# CarPropertyService.onPropertyChange
```

### 练习 62.4：检查 TV 输入框架

在 TV 模拟器或设备上执行：

```bash
# List registered TV inputs:
adb shell dumpsys tv_input

# List tuner resources:
adb shell dumpsys tv_tuner_resource_mgr

# Check HDMI-CEC state:
adb shell dumpsys hdmi_control

# Send a CEC message (requires root):
adb shell cmd hdmi_control cec_setting set hdmi_cec_enabled 1
```

### 练习 62.5：调查 TV 画中画（PIP）行为

在 TV 模拟器上执行：

```bash
# Check PIP state:
adb shell dumpsys activity service SystemUIService | grep -A 20 "PipController"

# Enter PIP mode for current activity:
adb shell input keyevent KEYCODE_WINDOW

# D-pad navigation while in PIP:
adb shell input keyevent KEYCODE_DPAD_LEFT
adb shell input keyevent KEYCODE_DPAD_RIGHT
```

### 练习 62.6：检查设备外形规格

通过编程方式确定外形规格：

```bash
# Check hardware type:
adb shell getprop ro.hardware.type
# Returns: "automotive", "tv", "watch", or empty (phone)

# Check UI mode:
adb shell dumpsys uimode | grep "mCurUiMode"

# Check features:
adb shell pm list features | grep -E "automotive|leanback|watch"
# android.hardware.type.automotive
# android.software.leanback
# android.hardware.type.watch
```

### 练习 62.7：检查汽车电源状态

在汽车模拟器上执行：

```bash
# Check current power state:
adb shell dumpsys car_service --power

# Simulate garage mode:
adb shell cmd car_service garage-mode on

# Check garage mode status:
adb shell cmd car_service garage-mode query

# Simulate shutdown prepare:
adb shell cmd car_service power-off --skip-garagemode
```

### 练习 62.8：探索 Car SystemUI 组件

```bash
# List Car SystemUI services:
adb shell dumpsys activity services com.android.systemui | grep car

# Check system bar state:
adb shell dumpsys car_service --act

# Inspect HVAC properties used by SystemUI:
adb shell cmd car_service get-property-value HVAC_TEMPERATURE_SET
adb shell cmd car_service get-property-value HVAC_FAN_SPEED
```

### 练习 62.9：检查乘客区域（Occupant Zones）

```bash
# Dump occupant zone configuration:
adb shell dumpsys car_service --occ-zone

# Output shows:
# - Zone definitions (driver, passenger, rear)
# - Display assignments per zone
# - User assignments per zone
# - Audio zone mappings
# - Input type support per display
```

### 练习 62.10：构建汽车模拟器镜像

```bash
# Set up the build environment:
source build/envsetup.sh

# Choose an automotive target:
lunch sdk_car_x86_64-userdebug

# Build the image:
m -j$(nproc)

# Launch the automotive emulator:
emulator -no-snapshot
```

### 练习 62.11：追踪 CEC 消息处理

```bash
# Enable CEC debug logging:
adb shell setprop log.tag.HdmiCecLocalDeviceTv DEBUG
adb shell setprop log.tag.HdmiControlService DEBUG

# Watch CEC messages:
adb logcat -s HdmiControlService:D HdmiCecLocalDeviceTv:D

# Simulate a CEC device connection (if supported):
adb shell cmd hdmi_control onetouchplay
```

### 练习 62.12：调查 WMShell 模块选择

检查哪个 WMShell 模块处于活动状态：

```bash
# On phone:
adb shell dumpsys activity service SystemUIService | grep "WMShell"

# On TV:
adb shell dumpsys activity service SystemUIService | grep "TvPip"

# Inspect the PIP implementation class:
adb shell dumpsys activity service SystemUIService | grep -A 5 "Pip"
```

通过检查以下内容来比较 `TvWMShellModule` 的依赖关系与默认的 `WMShellModule`：

```
frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/WMShellModule.java
frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/TvWMShellModule.java
```

### 练习 62.13：测量 AOD（始终显示）对 Wear 电池的影响

在 Wear 模拟器或设备上执行：

```bash
# Check display state:
adb shell dumpsys display | grep -A 5 "mScreenState"

# Monitor battery drain:
adb shell dumpsys battery

# Toggle ambient mode:
adb shell input keyevent KEYCODE_SLEEP
adb shell input keyevent KEYCODE_WAKEUP

# Check power stats:
adb shell dumpsys batterystats --checkin
```

### 练习 62.14：比较 RRO 分层

检查 RRO 如何在汽车产品中叠加：

```bash
# List all overlays:
adb shell cmd overlay list

# Check overlay state for SystemUI:
adb shell cmd overlay list com.android.systemui

# Dump overlay priority ordering:
adb shell dumpsys overlay | grep -A 3 "car"
```

### 练习 62.15：源代码探索任务

学习以下文件以理解外形规格抽象（form-factor abstractions）：

1. **CarService 引导链**：
   - `packages/services/Car/service/src/com/android/car/CarServiceImpl.java`
   - `packages/services/Car/service/src/com/android/car/ICarImpl.java`
   - `packages/services/Car/service/src/com/android/car/VehicleStub.java`

2. **车辆 HAL 接口**：
   - `hardware/interfaces/automotive/vehicle/aidl/android/hardware/automotive/vehicle/IVehicle.aidl`

3. **TV 输入框架**：
   - `frameworks/base/media/java/android/media/tv/TvInputService.java`
   - `frameworks/base/services/core/java/com/android/server/tv/TvInputManagerService.java`
   - `frameworks/base/services/core/java/com/android/server/tv/TvInputHardwareManager.java`

4. **HDMI-CEC**：
   - `hardware/interfaces/tv/cec/1.0/IHdmiCec.hal`
   - `frameworks/base/services/core/java/com/android/server/hdmi/HdmiCecLocalDeviceTv.java`

5. **WMShell TV 变体**：
   - `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/TvWMShellModule.java`
   - `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/dagger/pip/TvPipModule.java`
   - `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/pip/tv/TvPipController.java`

6. **Car SystemUI**：
   - `packages/apps/Car/SystemUI/src/com/android/systemui/car/CarServiceProvider.java`
   - `packages/apps/Car/SystemUI/src/com/android/systemui/car/systembar/CarSystemBar.java`

7. **乘客区域（Occupant Zones）**：
   - `packages/services/Car/service/src/com/android/car/CarOccupantZoneService.java`

8. **固定活动（Fixed Activity）**：
   - `packages/services/Car/service/src/com/android/car/am/FixedActivityService.java`

9. **汽车电源管理**：
   - `packages/services/Car/service/src/com/android/car/power/CarPowerManagementService.java`
   - `packages/services/Car/service/src/com/android/car/garagemode/GarageModeService.java`

10. **可穿戴感知**：
    - `frameworks/base/services/core/java/com/android/server/wearable/WearableSensingManagerService.java`
    - `frameworks/base/core/java/android/app/wearable/WearableSensingManager.java`

### 练习 62.16：探索 SDV 平台（架构）

这些练习使用 AOSP 17 源码树；无需构建车辆。从已同步的 `android17-release` 签出的根目录运行它们。

1. **列出 Core VM 的 Agent**。打开 `device/google/sdv/sdv_core_base/sdv_packages_core_services.mk`，并将每个 `SDV_CORE_SERVICES_PACKAGES` 条目映射到 §62.7 的某个小节。哪些条目是 agent，哪些是 APEX，哪些是主机构建工具？

2. **阅读一个真实的服务捆绑定义**。打开 `system/software_defined_vehicle/vpm/stable/vsidl/vpm.vsidl`。标识捆绑包的 `server`、`client` 和 `publisher` 槽位。然后打开 `system/software_defined_vehicle/vpm/stable/vsidl/power.proto` 和 `vehicle.proto`，列出 `PowerStateReport` 和 `VpmVehicleState` 枚举值。其中哪些值会被编排（orchestration）中的 `condition` 匹配？

3. **追踪生命周期契约**。阅读 `system/software_defined_vehicle/lifecycle_management/aidl/google/sdv/lifecycle/ILifecycleManager.aidl` 和 `hardware/sdv/interfaces/lifecycle_management/aidl/google/sdv/lifecycle/internal/IService.aidl`。将每个 `ILifecycleManager` 方法（`launchService`、`startService`、`stopService`、`shutdownService`）与它触发的 `IService` 回调（`onCreate`、`onStart`、`onStop`、`onDestroy`）对应起来。

4. **检查编排配置模式**。打开 `system/software_defined_vehicle/orchestration/distributed_config/src/protos/service_bundle_config.proto` 和 `common.proto`。`InstancesStateConfiguration` 如何将 `condition` 与期望的实例状态配对？`Condition` 可以使用的三种逻辑运算符是什么？

5. **找到冻结的注册表 API**。列出 `hardware/sdv/interfaces/service_bundles_registry/aidl_api/google.sdv.service_bundles_registry/` 并确认当前冻结的版本。打开版本 3 的 `IRegistry.aidl`，确认它只暴露了 `getAvailableServiceBundlesMetadata()`。

6. **读取网关许可列表**。打开 `system/software_defined_vehicle/sdv_gateway/README.md` 和 `device/google/sdv/sdv_ivi_base/sdv_gateway_config.json`。解释 `allowed_native_packagename` 限制了什么，以及为什么 UID 为 `-1` 是一种值得避免的安全风险。

7. **找到显示安全（Display Safety）捆绑包**。在 `packages/services/display_safety/service/har-sdv-service/Android.bp` 中，找到 `libhar_sdv_service_bundle` 模块并列出其依赖项。哪个依赖项是 SDV 中间件，哪个是 gRPC 服务层？

### 练习 62.17：探索 SDV 通信框架（中间件）

这些命令假设拥有一个 SDV Core VM 或 Cuttlefish SDV 目标（`sdv_core_cf`、`sdv_ivi_cf`），且已经在 `system/software_defined_vehicle/` 下签出源码树。

1. **读取服务捆绑包的契约**。打开 `system/software_defined_vehicle/samples/vsidl/complex/catalog/complex_message_publisher.vsidl` 及其对等的订阅者。标识共享的 `topic` 名称和共享的 RPC `channel`——这是两个部分在编写时唯一达成一致的内容。

2. **查看 `vsidlc` 会生成什么**。阅读 `system/software_defined_vehicle/vsidl/vsidlc/README.md`，然后查看 `system/software_defined_vehicle/vsidl/vsidlc/src/rust/steps/` 下的生成步骤。注意输出进入 `output/generated_rs`，这是 AIDL 桩（stubs）的 SDV 对应物。

3. **追踪 SOME/IP 边界**。阅读 `hardware/sdv/interfaces/some_ip/stack_agent/aidl/google/sdv/someip/ISomeIpStack.aidl`。找到 `rpc_transact`、`publish` 和 `subscribe_eventgroup`，并确认通过此接口传递的每个负载都是原始的 `byte[]`——转换发生在 broker 中，而不是栈中。

4. **检查网关许可列表**。阅读 `device/google/sdv/sdv_ivi_base/sdv_gateway_config.json` 和 `system/software_defined_vehicle/sdv_gateway/README.md` 中的“Service config”部分。推算出哪个 UID 被允许声明哪个 SDV 包名，以及空的配置将导致什么。

5. **将 UDS 例程映射到 proto**。打开 `system/software_defined_vehicle/automotive_services/diagnostics/vsidl/v1/connection.proto`，找到 `SessionType` 枚举。将每个值与 ISO 14229-1 的诊断会话类型（默认、编程、扩展、安全系统）对应起来。

6. **在运行中的目标上检查网络（mesh）**。在 Core VM 上，执行 `adb shell` 并使用 `service list | grep sdv`（或 `dumpsys`）列出 SDV agent 服务，然后查找数据隧道 APEX `com.android.sdv.dt`。检查 `/vvmtruststore/` 以查看配置工具写入的网络信任存储。
## 摘要

### 形态因子对比矩阵

| 方面 | 手机 (Phone) | 汽车 (Automotive) | 电视 (TV) | 手表 (Wear) |
|--------|-------|------------|----|----|
| **主要输入方式** | 触摸 (Touch) | 触摸 + 旋钮 (Rotary) + 语音 (Voice) | 方向键 (D-pad) 遥控器 | 触摸 + 表冠按钮 (Crown button) |
| **显示屏数量** | 1-2 | 2-6+ | 1 | 1 |
| **显示屏形状** | 矩形 (Rectangle) | 矩形 | 矩形 | 圆形或方形 |
| **SystemUI** | 默认 SystemUI | 汽车 SystemUI | 电视 SystemUI | 手表 SystemUI |
| **启动器 (Launcher)** | Launcher3 | 汽车启动器 | 电视启动器 | 时钟/磁贴 (Clock/Tiles) |
| **WMShell 模块** | WMShellModule | 不适用 (自含 SystemUI) | TvWMShellModule | 简化版 |
| **画中画 (PIP) 支持** | 完整 (触摸、拖动) | 无 (安全考虑) | 电视 PIP (方向键) | 无 |
| **分屏** | 支持 | 按显示屏 | 电视分屏 | 不支持 |
| **导航** | 手势/三按钮 | 系统栏按钮 | 方向键聚焦 | 滑动 + 按钮 |
| **电源模式** | 电池 + 充电器 | 车辆点火 | 外接电源 | 小型电池 |
| **特殊电源状态** | 休眠 (Doze) | 车库模式 (Garage Mode) | 屏幕保护 | 环境/常亮显示 (Ambient/AOD) |
| **多用户** | 单活跃用户 | 按区域用户 (Per-zone users) | 单用户 | 单用户 |
| **安全限制** | 无 | 驾驶时 UX 限制 | 无 | 无 |
| **关键硬件抽象层 (HAL) 接口** | 标准 | Vehicle, EVS, AudioControl | TvInput, CEC, Tuner | 传感器 (Sensors) |
| **特性标志 (Feature flag)** | (默认) | android.hardware.type.automotive | android.software.leanback | android.hardware.type.watch |
| **hardware.type** | (无) | automotive | tv | watch |

### 按形态因子划分的关键源码树

| 形态因子 | 服务代码 | 应用 | 硬件抽象层 (HAL) 接口 | 产品配置 |
|-------------|-------------|------|----------------|---------------|
| 汽车 (Automotive) | `packages/services/Car/service/` | `packages/apps/Car/` | `hardware/interfaces/automotive/` | `packages/services/Car/car_product/` |
| 电视 (TV) | `frameworks/base/services/core/.../tv/` | (厂商特定) | `hardware/interfaces/tv/` | (厂商特定) |
| 手表 (Wear) | `frameworks/base/services/core/.../wearable/` | (厂商特定) | 标准 + 传感器 | (厂商特定) |

Android 的形态因子可扩展性是其最令人印象深刻的架构特性之一。该平台并非维护独立的代码库，而是采用分层定制方法：

1. **硬件抽象层 (HAL) 抽象**将硬件特定细节（车辆硬件抽象层 Vehicle HAL、电视调谐器硬件抽象层 TV tuner HAL、消费电子控制硬件抽象层 CEC HAL）与框架逻辑分离。

2. **系统服务 (System services)**通过形态因子特定功能扩展基本框架（CarService 包含约 40 个子系统，TvInputManagerService，TunerResourceManagerService）。

3. **Dagger 模块替换 (Dagger module substitution)**（WMShellModule vs. TvWMShellModule）在构建时无需分支基础代码即可交换整个子系统实现。

4. **SystemUI 替换**（汽车 SystemUI、电视 SystemUI）在共享底层窗口管理基础设施的同时提供完全不同的用户外壳。

5. **运行时资源覆盖 (Runtime Resource Overlays)**支持无需修改源代码即可实现可视化和行为定制，组织在特定产品的覆盖树中。

6. **产品配置**（makefile、属性、特性标志）将所有内容串联起来，选择哪些包、覆盖和策略构成完整的形态因子产品。

汽车栈是目前最复杂的，具有多区域显示屏、车辆电源管理、驾驶员分心强制执行以及完整的车辆硬件抽象层 (Vehicle HAL) 抽象。电视增加了电视输入框架 (TIF)、消费电子控制 (CEC) 和专门的画中画 (PIP)。手表则剥离了复杂性，简化了窗口管理并增加了圆形显示屏和电池优化支持。三者都证明了 Android 的架构——尽管复杂——确实足够模块化，能够从单一代码库服务于截然不同的设备类别。

### 软件定义汽车 (Software Defined Vehicle)

软件定义汽车 (SDV) 平台（§62.7 和 §62.8）是 Android 汽车操作系统 (AAOS) 的下一步演进：它不是在一个 Android 镜像中运行整个车辆栈，而是将车辆拆分为一个无界面的核心虚拟机 (Core VM)（包含服务包）和一个或多个通过服务织物 (service fabric) 连接这些服务包的 AAOS 车载信息娱乐系统 (IVI) 虚拟机。

- **软件定义汽车 (SDV) 是一个无界面的车辆操作系统。** 核心虚拟机运行不带用户界面的 Android（`device/google/sdv/sdv_core_base/sdv_core_base.mk`），托管*服务包 (service bundles)* 及其管理代理，而 AAOS 车载信息娱乐系统 (IVI) 虚拟机和外部电子控制单元 (ECU) 通过服务织物与之通信。
- **部署单元是服务包**，它是一个由车辆系统接口定义语言 (VSIDL) 生成的 Rust `.so` 文件，打包在 Android 可扩展包 (APEX) 中，带有 `SdvServiceBundleManifest` 条目，在运行时通过完全限定实例名称 (Fully Qualified Instance Name)（`package/bundle/instance`）进行标识。
- **车辆系统接口定义语言 (VSIDL) 取代了 Android 接口定义语言 (AIDL) 用于包接口。** `vsidlc` 及其同伴从 `.vsidl` + `.proto` 目录生成 Rust 中间件绑定 (`generated_rs`) 和面向服务的可扩展中间件接口 (SOME/IP) 转换；每条消息的转换模式（`INTERPRET_AS_BYTES`、`DYNAMIC_LIBRARY`）决定类型如何跨越到面向服务的可扩展中间件接口 (SOME/IP)。
- **四个控制平面代理监督服务包。** 服务包注册表 (`IRegistry`，冻结于 v3) 对它们进行编目；生命周期管理器 (`ILifecycleManager` + `IService` 回调，通过 `lifecycle_service_bundle_runner` 进程) 负责启动/开始/停止它们；编排器 (Orchestrator) 为每个完全限定实例名称 (FQIN) 持有*期望*状态，并在每次模式更改时通过重试/恢复语义进行协调；健康监视器 (Health Monitor) 监控每个包的心跳并将故障反馈到恢复过程中。
- **车辆电源管理器 (vpm) 驱动模式。** 车辆电源状态管理器 (`sdv_vpm_agent`) 定义了 `PowerStateReport` 和 `VpmVehicleState` 阶梯并发布转换，这恰好是编排条件匹配的对象；更新管理器以相同方式感知电源状态。
- **通信织物 (Communication fabric) 是 Android 进程间通信 (IPC) 习语的网络范围版本。** 三个活页夹 (Binder) 代理——服务发现 (Rust)、数据隧道 (C++，基于快速消息队列 (FMQ) 的命名主题发布/订阅) 和远程过程调用 (RPC) (基于套接字)——作为一个 `ContextInitializationToken` 提供给包。在它们之下，每个虚拟机的证书颁发机构、身份代理和授权服务形成一个**安全网格 (secure mesh)**，通过基于传输层安全协议 (mTLS) 的相互认证，使用编码了完全限定实例名称 (FQIN) 的 P-256 证书。
- **面向服务的可扩展中间件接口 (SOME/IP) 承载跨虚拟机和跨电子控制单元 (ECU) 的流量。** 一个 C++ `vsomeip` 栈代理呈现 `ISomeIpStack`（原始 `byte[]` 负载），而一个 Rust 代理将软件定义汽车 (SDV) 主题/远程过程调用 (RPC)/消息映射到面向服务的可扩展中间件接口 (SOME/IP) 服务、事件和方法上。
- **Android 汽车操作系统 (AAOS) 通过软件定义汽车 (SDV) 网关集成。** `ISdvGateway`/`ISdvGatewaySession`，加上特权接口，为普通的车载信息娱乐系统 (IVI) 原生/Java 客户端和车辆硬件抽象层 (VHAL) 代理提供一个基于用户标识符 (UID) 白名单的入口进入织物（`/vendor/etc/sdv_gateway_config.json`）；`libvhal_proxy` 使核心虚拟机 (Core VM) 的车辆属性看起来像 CarService 的普通车辆硬件抽象层 (VHAL) 属性，并在专用虚拟局域网 (VLAN) 上使用软件定义汽车 (SDV)-远程过程调用 (RPC) 流量。
- **领域目录和工具链完善了整个系统。** `automotive_services/` 在顶层添加了诊断（ISO 14229-1 / AUTOSAR 诊断事件管理器 (DEM)，基于 IP 的诊断 (DoIP)）、配置、校准、车辆模式和用户配置文件，而 `samples/` 和 `tools/` 提供了可运行的参考和主机端代码生成/配置工具链。显示安全 (HARry) 是一个车载信息娱乐系统 (IVI) 端的 Rust 运行时，其 `libhar_sdv_service_bundle` 加入软件定义汽车 (SDV) 织物，`har_safety_monitor` 强制执行分心/合规约束，作为仅限软件定义汽车 (SDV) 的 Android 可扩展包 (APEX) 发布。

### 关键源文件参考

软件定义汽车 (SDV) 平台（§62.7）和中间件（§62.8）：

| 文件 | 用途 |
|------|---------|
| `device/google/sdv/sdv_core_base/sdv_packages_core_services.mk` | 核心虚拟机中安装的代理/Android 可扩展包 (APEX) 的规范列表 |
| `device/google/sdv/AndroidProducts.mk` | 软件定义汽车 (SDV) lunch 目标（核心/车载信息娱乐系统/多媒体，cf 和 arm64） |
| `device/google/sdv/sdv_core_base/sdv_core_base.mk` | 声明软件定义汽车 (SDV) 为无界面车辆 Android 操作系统 |
| `system/software_defined_vehicle/service_bundles_registry/proto/sdv_service_bundles_manifest.proto` | 服务包清单模式 |
| `hardware/sdv/interfaces/service_bundles_registry/google/sdv/service_bundles_registry/IRegistry.aidl` | 注册表稳定 Android 接口定义语言 (AIDL)（冻结 v3） |
| `system/software_defined_vehicle/lifecycle_management/aidl/google/sdv/lifecycle/ILifecycleManager.aidl` | 生命周期控制接口 |
| `hardware/sdv/interfaces/lifecycle_management/aidl/google/sdv/lifecycle/internal/IService.aidl` | 包生命周期回调（onCreate/onStart/onStop/onDestroy） |
| `system/software_defined_vehicle/lifecycle_management/service_bundle_runner/src/main.rs` | 每个实例的包运行进程 |
| `system/software_defined_vehicle/orchestration/engine/src/engine.rs` | 编排器协调引擎 |
| `system/software_defined_vehicle/health_monitor/src/hb_config.rs` | 心跳监控配置 |
| `system/software_defined_vehicle/vpm/stable/vsidl/power.proto` | `PowerStateReport` 枚举 |
| `system/software_defined_vehicle/vpm/stable/vsidl/vehicle.proto` | `VpmVehicleState` 枚举 |
| `hardware/sdv/interfaces/vehicle_power_manager/aidl/google/sdv/vpm/IPowerStateClientApi.aidl` | 客户端电源状态订阅 Android 接口定义语言 (AIDL) |
| `system/software_defined_vehicle/update_manager/catalog/update_manager_service.proto` | 更新管理器状态机 |
| `hardware/sdv/interfaces/middleware/ctx/aidl/google/sdv/comms/ContextInitializationToken.aidl` | 一次性令牌，绑定一个服务包的四个代理连接 |
| `hardware/sdv/interfaces/middleware/service_discovery/google/sdv/identity/ServiceFqin.aidl` | 车辆范围的包身份（完全限定实例名称 (FQIN)） |
| `hardware/sdv/interfaces/middleware/rpc/google/sdv/rpc/IRpcAgent.aidl` | 基于套接字的远程过程调用 (RPC) 代理合同 |
| `hardware/sdv/interfaces/middleware/data_tunnel/aidl/google/sdv/data_tunnel/IAgentService.aidl` | 基于快速消息队列 (FMQ) 的命名主题发布/订阅 |
| `hardware/sdv/interfaces/middleware/service_discovery/google/sdv/ca/ICertificateAuthority.aidl` | 安全网格的每虚拟机证书颁发机构 (CA) |
| `system/software_defined_vehicle/vsidl/vsidlc/README.md` | 车辆系统接口定义语言 (VSIDL) 编译器：目录到 `generated_rs` |
| `system/software_defined_vehicle/vsidl/language/src/protos/sdv/vsidl/v1/syntax.proto` | 车辆系统接口定义语言 (VSIDL) textproto 语法 |
| `hardware/sdv/interfaces/some_ip/stack_agent/aidl/google/sdv/someip/ISomeIpStack.aidl` | 面向服务的可扩展中间件接口 (SOME/IP) 栈边界（原始字节） |
| `system/software_defined_vehicle/some_ip/broker_agent_comms/src/main.rs` | 面向服务的可扩展中间件接口 (SOME/IP) 到软件定义汽车 (SDV) 代理 (Rust) |
| `hardware/sdv/interfaces/sdv_gateway/google/sdv/gateway/ISdvGatewaySession.aidl` | 网关会话，用于非软件定义汽车 (SDV) 感知客户端 |
| `system/software_defined_vehicle/sdv_gateway/README.md` | 网关配置、用户标识符 (UID) 白名单、软件定义汽车 (SDV)-远程过程调用 (RPC) 虚拟局域网 (VLAN) |
| `system/software_defined_vehicle/sdv_gateway/vhal_proxy/libvhal_proxy/README.md` | 车辆硬件抽象层 (VHAL) 代理：属性到数据隧道主题 |
| `system/software_defined_vehicle/automotive_services/diagnostics/README.md` | 诊断：ISO 14229-1 / AUTOSAR 诊断事件管理器 (DEM) |
| `packages/services/display_safety/service/har-sdv-service/Android.bp` | 显示安全软件定义汽车 (SDV) 服务包 |