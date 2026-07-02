# 第 17 章：传感器

Android 配备了所有通用操作系统中最为完整的传感器框架之一。从旋转屏幕的加速度计（accelerometer）到在耳机中实现空间化音频的头戴追踪器（head tracker），相同的架构通过**三个定义明确的层次**来路由数据：一个 Java/Kotlin 应用 API（`SensorManager`）、一个原生系统服务（`SensorService`）以及一个供应商 HAL（`ISensors`）。本章将追踪每一个事件——从其在传感器硬件中的源头，穿过 HAL，进入服务，再一路到达应用——并标注出 AOSP 中实现每一步的精确源文件。
## 17.1 传感器架构概览

### 17.1.1 三层架构

传感器子系统采用了 AOSP 中普遍的分层设计。从上到下各层依次为：

1. **框架层（Framework，Java）** -- `android.hardware.SensorManager` 及其相关类。
   应用通过调用 `registerListener()` 在指定的 `Handler` 线程上接收周期性的 `SensorEvent` 对象。

2. **系统服务层（System Service，C++）** -- `SensorService` 是原生的 `BinderService`，运行在 `system_server` 的传感器服务线程中（而非 `system_server` JVM 内部）。
   它负责管理连接、虚拟传感器、融合算法、电源策略以及事件路由。

3. **HAL 层（硬件抽象层，AIDL / HIDL）** -- 由厂商提供的 `ISensors` 实现，与实际传感器硬件通信。
   现代设备使用 AIDL 接口；较旧设备使用 HIDL 1.0 / 2.0 / 2.1。

### 17.1.2 端到端数据路径

```mermaid
sequenceDiagram
    participant App as Application (Java)
    participant SM as SystemSensorManager (JNI)
    participant SS as SensorService (C++ Binder)
    participant SD as SensorDevice (C++ Singleton)
    participant HAL as ISensors HAL (AIDL)
    participant HW as Sensor Hardware

    App->>SM: registerListener(listener, sensor, rate)
    SM->>SS: ISensorServer.createSensorEventConnection()
    SM->>SS: enableDisable(handle, true, period, latency)
    SS->>SD: activate(ident, handle, 1)
    SD->>HAL: batch(handle, periodNs, latencyNs)
    SD->>HAL: activate(handle, true)
    HAL->>HW: Configure & enable sensor
    loop Continuous polling
        HW-->>HAL: Sensor interrupt / DMA
        HAL-->>SD: Event FMQ write + EventFlag wake
        SD-->>SS: poll() returns events
        SS-->>SS: Process virtual sensors (Fusion)
        SS-->>SM: sendEvents() via BitTube socket
        SM-->>App: onSensorChanged(SensorEvent)
    end
    App->>SM: unregisterListener(listener)
    SM->>SS: enableDisable(handle, false, ...)
    SS->>SD: activate(ident, handle, 0)
    SD->>HAL: activate(handle, false)
```

### 17.1.3 关键抽象概念

| 概念 | 类 | 文件 |
|---------|-------|------|
| 传感器元数据 | `Sensor` / `SensorInfo` | `sensor/Sensor.h`, `SensorInfo.aidl` |
| 硬件传感器封装 | `HardwareSensor` | `SensorInterface.h` |
| 虚拟（融合）传感器 | `VirtualSensor` | `SensorInterface.h` |
| 运行时传感器 | `RuntimeSensor` | `SensorInterface.h` |
| 每客户端连接 | `SensorEventConnection` | `SensorEventConnection.h` |
| 直接通道连接 | `SensorDirectConnection` | `SensorDirectConnection.h` |
| HAL 抽象 | `ISensorHalWrapper` | `ISensorHalWrapper.h` |
| AIDL HAL 封装 | `AidlSensorHalWrapper` | `AidlSensorHalWrapper.h` |
| 传感器融合 | `SensorFusion` / `Fusion` | `SensorFusion.h`, `Fusion.h` |
| HAL 设备单例 | `SensorDevice` | `SensorDevice.h` |

### 17.1.4 组件图

```mermaid
graph TB
    subgraph "Application Process"
        APP[SensorEventListener]
        SM[SystemSensorManager]
        JNI["JNI Bridge<br/>nativeCreate / nativeGetSensorAtIndex"]
    end

    subgraph "system_server (native thread)"
        ISS["ISensorServer<br/>Binder interface"]
        SS["SensorService<br/>extends BinderService + Thread"]
        SEC["SensorEventConnection<br/>per-client state"]
        SDC["SensorDirectConnection<br/>low-latency path"]
        SL[SensorList]
        SF["SensorFusion<br/>Singleton"]
        VS["Virtual Sensors<br/>RotationVector / Gravity / ..."]
    end

    subgraph "SensorDevice (Singleton)"
        SD[SensorDevice]
        AW[AidlSensorHalWrapper]
        HW[HidlSensorHalWrapper]
    end

    subgraph "Vendor HAL Process"
        HAL["ISensors AIDL<br/>implementation"]
        FMQ_E["Event FMQ<br/>(sensor data)"]
        FMQ_W["WakeLock FMQ<br/>(ack channel)"]
    end

    APP -->|registerListener| SM
    SM -->|Binder| ISS
    ISS --> SS
    SS --> SEC
    SS --> SDC
    SS --> SL
    SS --> SF
    SF --> VS
    SS --> SD
    SD --> AW
    SD --> HW
    AW -->|AIDL Binder| HAL
    HAL --> FMQ_E
    HAL --> FMQ_W
    AW -.->|pollFmq| FMQ_E
    AW -.->|writeWakeLockHandled| FMQ_W

    style SS fill:#f9f,stroke:#333
    style HAL fill:#bbf,stroke:#333
```

---
## 17.2 SensorService -- 原生系统服务

`SensorService` 是传感器子系统的核心。它既是一个
`BinderService`（因此将自己以 `"sensorservice"` 的名义注册到 `servicemanager`），
也是一个 `Thread`（因此拥有自己的轮询循环）。

```
Source file: frameworks/native/services/sensorservice/SensorService.cpp
Header:      frameworks/native/services/sensorservice/SensorService.h
Entry point: frameworks/native/services/sensorservice/main_sensorservice.cpp
```

### 17.2.1 启动过程: `onFirstRef()`

当 `SensorService` 被首次引用时（通常是在系统服务（system-server）启动时），
`onFirstRef()` 会执行完整的初始化序列：

```mermaid
flowchart TD
    A[onFirstRef called] --> B["SensorDevice::getInstance<br/>connects to HAL"]
    B --> C["initializeHmacKey<br/>load or generate HMAC key"]
    C --> D["dev.getSensorList<br/>enumerate all HW sensors"]
    D --> E{For each sensor}
    E -->|ACCELEROMETER| F[hasAccel = true]
    E -->|GYROSCOPE| G[hasGyro = true]
    E -->|MAGNETIC_FIELD| H[hasMag = true]
    E -->|PROXIMITY| I[registerSensor as ProximitySensor]
    E -->|GRAVITY / ROTATION_VECTOR etc.| J[Mark in virtualSensorsNeeds bitmask]
    E -->|Other| K[registerSensor as HardwareSensor]
    F --> L[SensorFusion::getInstance]
    G --> L
    H --> L
    L --> M{hasGyro && hasAccel && hasMag?}
    M -->|Yes| N["Register RotationVectorSensor<br/>OrientationSensor<br/>CorrectedGyroSensor<br/>GyroDriftSensor"]
    M -->|No| O{hasAccel && hasGyro?}
    O -->|Yes| P["Register GravitySensor<br/>LinearAccelerationSensor<br/>GameRotationVectorSensor"]
    O -->|No| Q{hasAccel && hasMag?}
    Q -->|Yes| R[Register GeoMagRotationVectorSensor]
    N --> S["Check batching support<br/>set mSocketBufferSize"]
    P --> S
    Q --> S
    R --> S
    S --> T[Create Looper, event buffers]
    T --> U[Start SensorEventAckReceiver thread]
    U --> V[Start SensorService thread loop]
    V --> W["enableSchedFifoMode<br/>priority 10"]
    W --> X[Register UidPolicy]
    X --> Y[Register SensorPrivacyPolicy]
    Y --> Z[Register MicrophonePrivacyPolicy]
```

源码中的关键实现细节：

**传感器注册。** 每个来自 HAL 的硬件传感器都会被包装进一个
`HardwareSensor` 对象中（接近传感器（proximity）除外，它会使用 `ProximitySensor`
来进行主动状态跟踪）。调用链如下：

```cpp
// SensorService.cpp onFirstRef(), line ~365
registerSensor(std::make_shared<HardwareSensor>(list[i]));
```

`registerSensor()` 将传感器添加到 `SensorList` 并创建一个
`RecentEventLogger`：

```cpp
// SensorService.cpp, line ~538
bool SensorService::registerSensor(std::shared_ptr<SensorInterface> s,
                                   bool isDebug, bool isVirtual, int deviceId) {
    const int handle = s->getSensor().getHandle();
    const int type = s->getSensor().getType();
    if (mSensors.add(handle, std::move(s), isDebug, isVirtual, deviceId)) {
        mRecentEvent.emplace(handle, new SensorServiceUtil::RecentEventLogger(type));
        return true;
    } else {
        LOG_FATAL("Failed to register sensor with handle %d", handle);
        return false;
    }
}
```

**虚拟传感器（Virtual Sensor）门控。** `virtualSensorsNeeds` 位掩码用来跟踪 HAL 已经提供了哪些复合传感器（composite sensor）类型。如果 HAL 原生提供了
`SENSOR_TYPE_GRAVITY`（例如通过传感器中枢（sensor hub）），`SensorService` 会跳过来自注册自己的 `GravitySensor`。编译期标志 `IGNORE_HARDWARE_FUSION`（默认为 `false`）可以强制对所有复合类型使用软件融合。

**套接字缓冲区大小调整。** 如果有传感器上报了非零的 `fifoMaxEventCount`，套接字缓冲区会被扩大到 `MAX_SOCKET_BUFFER_SIZE_BATCHED`（100 KB），从而支持每次写入约 1,000 个事件的批次。该值会被限制在内核的 `wmem_max` 以内。

### 17.2.2 主线程循环: `threadLoop()`

`SensorService` 继承自 `Thread`，其 `threadLoop()` 是关键的数据路径。它以 `SCHED_FIFO` 优先级 10 运行，以最小化抖动。

```
Source: SensorService.cpp, line ~1125
```

循环结构如下：

```mermaid
flowchart TD
    A["threadLoop() entry"] --> B["device.poll(mSensorEventBuffer, numEventMax)"]
    B -->|count < 0 && DEAD_OBJECT| C[handleDeviceReconnection]
    C --> B
    B -->|count < 0 other| D["ALOGE + break => abort"]
    B -->|count >= 0| E[Clear flags field for all events]
    E --> F[Acquire mLock via ConnectionSafeAutolock]
    F --> G{Any wake-up events?}
    G -->|Yes| H["Acquire wake lock<br/>device.writeWakeLockHandled"]
    G -->|No| I[Continue]
    H --> I
    I --> J[recordLastValueLocked]
    J --> K{Virtual sensors active?}
    K -->|Yes| L[SensorFusion::process each event]
    L --> M["For each event x each active virtual sensor:<br/>si->process(&out, event) -- append to buffer"]
    M --> N[sortEventBuffer by timestamp]
    K -->|No| O[Continue]
    N --> O
    O --> P[Map flush-complete events to connections]
    P --> Q[Handle DYNAMIC_SENSOR_META events]
    Q --> R[sendEventsToAllClients]
    R -->|Loop| B
```

**虚拟传感器处理。** 对于每一个原始硬件事件，所有活跃的虚拟传感器的 `process()` 方法都会被调用。如果它产生了一个输出事件，该事件会被追加到缓冲区中。缓冲区大小按 `MAX_RECEIVE_BUFFER_EVENT_COUNT / (1 + virtualSensorCount)` 计算，以保证在最坏情况下（每个输入事件都会触发每个虚拟传感器）依然有足够空间。

**唤醒锁（Wake Lock）协议。** 当 `poll()` 从唤醒传感器（wake-up sensor）返回事件时，
`SensorService` 会获取 `"SensorService_wakelock"` 部分唤醒锁。该锁会一直保持，直到所有 `SensorEventConnection` 实例都已确认收到（通过 `SensorEventAckReceiver` 线程）。`Looper` 上的 5 秒超时可以防止唤醒锁永久泄露。

### 17.2.3 事件分发: `sendEventsToAllClients()`

```cpp
// SensorService.cpp, line ~1063
void SensorService::sendEventsToAllClients(
    const std::vector<sp<SensorEventConnection>>& activeConnections,
    ssize_t count) {
   bool needsWakeLock = false;
   for (const sp<SensorEventConnection>& connection : activeConnections) {
       connection->sendEvents(mSensorEventBuffer, count, mSensorEventScratch,
                              mMapFlushEventsToConnections);
       needsWakeLock |= connection->needsWakeLock();
       if (connection->hasOneShotSensors()) {
           cleanupAutoDisabledSensorLocked(connection, mSensorEventBuffer, count);
       }
   }
   if (mWakeLockAcquired && !needsWakeLock) {
        setWakeLockAcquiredLocked(false);
   }
}
```

每个 `SensorEventConnection` 会将全局缓冲区过滤到它注册的那些传感器上，然后写入其 `BitTube` 套接字。`mSensorEventScratch` 缓冲区在过滤过程中用作临时存储。

### 17.2.4 SensorEventConnection -- 每客户端状态

在 Java 层调用 `SensorManager.registerListener()` 的每个客户端，在 native 层都会得到一个对应的 `SensorEventConnection`。

```
Source: frameworks/native/services/sensorservice/SensorEventConnection.h
```

关键字段：

| 字段 | 用途 |
|-------|---------|
| `mChannel` (`BitTube`) | 用于事件传递的 Unix 套接字对 |
| `mSensorInfo` | 传感器句柄到 `FlushInfo` 的映射 |
| `mEventCache` | 当套接字满时用于缓存事件的缓冲区 |
| `mWakeLockRefCount` | 尚未确认的唤醒事件数量 |
| `mUid` | 所属应用的 UID |
| `mTargetSdk` | 用于速率上限策略 |

`sendEvents()` 方法是热点路径。它会：

1. 将全局事件缓冲区过滤到本连接已注册的那些传感器上。
2. 在所有事件前添加所有待处理的 flush 完成事件。
3. 在每个数据包中恰好标记一个唤醒事件为 `WAKE_UP_SENSOR_EVENT_NEEDS_ACK`。
4. 通过 `SOCK_SEQPACKET` 写入 `BitTube`。
5. 如果写入失败（套接字已满），则将事件缓存起来以便后续投递。

### 17.2.5 SensorDirectConnection -- 低延迟路径

对于延迟敏感型应用（游戏、VR），`SensorDirectConnection`
完全绕过了 `BitTube` 套接字。事件由 HAL 直接写入共享内存区域（ashmem 或 gralloc）。

```
Source: frameworks/native/services/sensorservice/SensorDirectConnection.h
```

```mermaid
sequenceDiagram
    participant App as Application
    participant SM as SensorManager
    participant SS as SensorService
    participant HAL as ISensors HAL
    participant SHM as Shared Memory

    App->>SM: createDirectChannel(memoryFile)
    SM->>SS: createSensorDirectConnection(mem)
    SS->>HAL: registerDirectChannel(mem)
    HAL-->>SS: channelHandle
    App->>SM: configureDirectChannel(sensor, RATE_FAST)
    SM->>SS: configureChannel(handle, rateLevel)
    SS->>HAL: configDirectReport(sensorHandle, channelHandle, FAST)
    loop Direct report
        HAL->>SHM: Write sensor_event to shared memory<br/>atomically update counter
        App->>SHM: Read events by polling atomic counter
    end
```

直连通道（Direct Channel）事件使用固定的 104 字节格式（`DIRECT_REPORT_SENSOR_EVENT_TOTAL_LENGTH`），并带有一个原子计数器，应用可轮询该计数器来检测新数据。一旦通道配置完成，这种方式可以完全避免系统调用开销。

### 17.2.6 工作模式

`SensorService` 支持五种工作模式，可通过 `dumpsys` 控制：

| 模式 | 值 | 用途 |
|------|-------|------|
| `NORMAL` | 0 | 标准运行模式 |
| `DATA_INJECTION` | 1 | 接收注入的数据以测试算法 |
| `RESTRICTED` | 2 | 仅白名单中的应用可以使用传感器（CTS 测试） |
| `REPLAY_DATA_INJECTION` | 3 | 注入的数据分发给所有应用 |
| `HAL_BYPASS_REPLAY_DATA_INJECTION` | 4 | 注入的数据缓冲在 SensorDevice 中 |

模式切换通过以下方式完成：
```shell
# Enter RESTRICTED mode (CTS testing)
adb shell dumpsys sensorservice restrict .cts.

# Enter DATA_INJECTION mode
adb shell dumpsys sensorservice data_injection .xts.

# Return to NORMAL
adb shell dumpsys sensorservice enable
```

### 17.2.7 传感器隐私和 UID 策略

`SensorService` 实施两种正交的访问控制机制：

**UID 策略** (`UidPolicy`)：通过 `IUidObserver` 跟踪每个 UID 是处于 `ACTIVE` 还是 `IDLE` 状态。空闲 UID（后台应用）不会收到传感器事件。当 UID 转为活跃状态时，事件投递会透明地恢复。

**传感器隐私** (`SensorPrivacyPolicy`)：一个系统级的开关，用于禁用所有应用的所有传感器。当启用时，所有直连通道（Direct Connection）都会被停止，所有传感器订阅都会被暂停，并且新的注册会被拒绝。单独的 `MicrophonePrivacyPolicy` 负责麦克风开关，该策略会将运动传感器的采样率上限定为 200 Hz（5 ms 周期），以防止声学侧信道攻击。

```mermaid
flowchart LR
    A[Sensor Event] --> B{"Sensor Privacy<br/>enabled?"}
    B -->|Yes| C[Drop event]
    B -->|No| D{UID active?}
    D -->|No| E[Drop event]
    D -->|Yes| F{Mic toggle on?}
    F -->|Yes| G{Rate > 200 Hz?}
    G -->|Yes| H[Cap to 200 Hz]
    G -->|No| I[Deliver event]
    F -->|No| I
    H --> I
```

### 17.2.8 隐私导致的速率上限

面向 Android S+ 且缺少 `HIGH_SAMPLING_RATE_SENSORS` 权限的应用，其采样率被限制在 200 Hz（`SENSOR_SERVICE_CAPPED_SAMPLING_PERIOD_NS` = 5,000,000 ns）。对于直连通道，该上限为 `SENSOR_DIRECT_RATE_NORMAL`（最高约 110 Hz）。

```
Source: SensorService.h, lines ~67-74
#define SENSOR_SERVICE_CAPPED_SAMPLING_PERIOD_NS (5 * 1000 * 1000)
#define SENSOR_SERVICE_CAPPED_SAMPLING_RATE_LEVEL SENSOR_DIRECT_RATE_NORMAL
```

---
## 17.3 传感器 HAL —— 厂商接口

### 17.3.1 ISensors AIDL 接口

现代设备实现了 AIDL 传感器 HAL，定义于：

``` 
hardware/interfaces/sensors/aidl/android/hardware/sensors/ISensors.aidl
```

该接口提供了以下核心操作：

| 方法 | 用途 |
|--------|---------|
| `getSensorsList()` | 枚举所有静态传感器 |
| `initialize(eventQueueDescriptor, wakeLockDescriptor, callback)` | 设置 FMQ 和回调 |
| `activate(sensorHandle, enabled)` | 启用/停用传感器 |
| `batch(sensorHandle, samplingPeriodNs, maxReportLatencyNs)` | 配置采样率和批量处理 |
| `flush(sensorHandle)` | 触发 FIFO 刷新 |
| `injectSensorData(event)` | 注入用于测试的数据 |
| `registerDirectChannel(mem)` | 注册共享内存通道 |
| `unregisterDirectChannel(channelHandle)` | 注销通道 |
| `configDirectReport(sensorHandle, channelHandle, rate)` | 配置直接报告 |
| `setOperationMode(mode)` | 切换 NORMAL / DATA_INJECTION 模式 |

### 17.3.2 快速消息队列（Fast Message Queues，FMQ）

AIDL HAL 使用了两个 FMQ（快速消息队列）来实现零拷贝、无锁的数据传输：

```mermaid
sequenceDiagram
    participant FW as Framework
    participant HAL as Sensor HAL
    participant EQ as Event FMQ
    participant WQ as WakeLock FMQ
    
    FW->>HAL: initialize(eqDesc, wqDesc, callback)
    HAL->>EQ: Write Event
    HAL->>FW: callback() or EventFlag::wake()
    FW->>EQ: Read Event
    FW->>WQ: Write ACK count
    HAL->>WQ: Read ACK count
    HAL->>HAL: Release wake lock if safe
```

**Event FMQ**：HAL 将 `Event` 对象（传感器数据）写入该队列。写入后，它通过 `EVENT_QUEUE_FLAG_BITS_READ_AND_PROCESS` 标志使用 `EventFlag::wake()` 唤醒框架。

**Wake Lock FMQ**：框架针对唤醒事件写入应答计数。HAL 读取这些计数以确定何时可以安全释放其 `"SensorsHAL_WAKEUP"` 唤醒锁。如果框架无响应，则会有一个 `WAKE_LOCK_TIMEOUT_SECONDS`（1 秒）的超时时间来防止唤醒锁泄漏。

### 17.3.3 SensorInfo —— 描述传感器

每个传感器都由一个 `SensorInfo` parcelable 描述：

``` 
@VintfStability
parcelable SensorInfo {
    int sensorHandle;
    String name;
    String vendor;
    int version;
    SensorType type;
    String typeAsString;
    float maxRange;
    float resolution;
    float power;
    int minDelayUs;
    int fifoReservedEventCount;
    int fifoMaxEventCount;
    String requiredPermission;
    int maxDelayUs;
    int flags;
}
```

| 字段 | 类型 | 描述 |
|-------|------|-------------|
| `sensorHandle` | `int` | 该传感器的唯一标识符 |
| `name` | `String` | 人类可读的名称 |
| `vendor` | `String` | 硬件厂商 |
| `version` | `int` | 驱动及硬件版本 |
| `type` | `SensorType` | 传感器类型枚举 |
| `typeAsString` | `String` | OEM 类型标识符（例如 `com.google.glass.onheaddetector`） |
| `maxRange` | `float` | 最大量程，国际单位制 |
| `resolution` | `float` | 最小可检测变化 |
| `power` | `float` | 功耗，毫安 |
| `minDelayUs` | `int` | 最小采样周期（连续模式）或 0/-1 |
| `fifoReservedEventCount` | `int` | 为此传感器保留的 FIFO 槽位数 |
| `fifoMaxEventCount` | `int` | 最大 FIFO 槽位数（可能共享） |
| `requiredPermission` | `String` | 访问所需的权限 |
| `maxDelayUs` | `int` | 最大采样周期 |
| `flags` | `int` | `SENSOR_FLAG_BITS_*` 的位掩码 |

`flags` 字段编码如下：

| 标志 | 位 | 含义 |
|------|--------|---------|
| `WAKE_UP` | 0 | 传感器能将 AP 从挂起状态唤醒 |
| `CONTINUOUS_MODE` | 1-3 = 0 | 以固定频率上报 |
| `ON_CHANGE_MODE` | 1-3 = 2 | 仅在数值变化时上报 |
| `ONE_SHOT_MODE` | 1-3 = 4 | 触发一次后自动停用 |
| `SPECIAL_REPORTING_MODE` | 1-3 = 6 | 自定义上报逻辑 |
| `DATA_INJECTION` | 4 | 支持数据注入模式 |
| `DYNAMIC_SENSOR` | 5 | 传感器是动态连接的 |
| `ADDITIONAL_INFO` | 6 | 支持附加信息帧 |
| `DIRECT_CHANNEL_ASHMEM` | 10 | 支持 ashmem 直接通道 |
| `DIRECT_CHANNEL_GRALLOC` | 11 | 支持 gralloc 直接通道 |
| `MASK_DIRECT_REPORT` / `SHIFT_DIRECT_REPORT` | 7-9 | 最大直接报告速率级别（掩码 `0x380`，移位 `7`） |

### 17.3.4 SensorDevice —— 框架侧的 HAL 代理

`SensorDevice` 是一个 `Singleton`，它封装了 HAL 连接并管理每个传感器的激活状态。

``` 
class SensorDevice : public Singleton<SensorDevice> {
    ...
    sp<ISensors> mSensors;
    ISensorsCallback::Stub* mCallback;
    EventQueueFlagBits mEventQueueFlag;
    std::unique_ptr<WakeLockQueue> mWakeLockQueue;
    
    struct Info {
        int32_t mTSample;
        int64_t mTBatch;
        bool mEnable;
    };
    std::unordered_map<int32_t, Info> mActivationCount;
    
    status_t selectBatchParams(int sensorHandle, int32_t* tSample, int64_t* tBatch);
    ...
};
```

它为每个传感器句柄维护一个 `Info` 结构：

``` 
struct Info {
    int32_t mTSample;   // 最小请求采样周期
    int64_t mTBatch;    // 最小请求批处理延迟
    bool mEnable;       // 激活状态
};
```

当多个客户端为同一传感器请求不同速率时，`selectBatchParams()` 会计算最优参数：

- **采样周期**：所有客户端请求中的最小值。
- **批处理延迟**：所有客户端批处理延迟的最小值，并考虑到表观批处理周期为 `max(mTBatch, mTSample)`。

这确保了轮询最快的客户端能获得其请求的速率，同时批处理模式下的客户端仍能收到数据。

### 17.3.5 AIDL 与 HIDL 包装器

`SensorDevice` 采用 `ISensorHalWrapper` 抽象来同时支持 AIDL 和 HIDL HAL：

``` 
class ISensorHalWrapper : public virtual RefBase {
public:
    virtual status_t activate(int32_t handle, bool enabled) = 0;
    virtual ssize_t poll(sensors_event_t* buffer, size_t count) = 0;
    ...
};

class AidlSensorHalWrapper : public ISensorHalWrapper { ... };
class HidlSensorHalWrapper : public ISensorHalWrapper { ... };
```

AIDL 包装器（`AidlSensorHalWrapper`）使用 FMQ 进行事件传输。其 `pollFmq()` 方法会在 `EventFlag` 上阻塞，直到 HAL 发出新数据信号，然后将 FMQ 中的事件复制到调用方的缓冲区。

HIDL 包装器则使用来自 HAL 调用的传统阻塞式 `poll()` 机制。

``` 
ssize_t AidlSensorHalWrapper::pollFmq(sensors_event_t* buffer, size_t maxEvents) {
    uint32_t drainCount = mReadQueue->availableToRead();
    if (drainCount > maxEvents) drainCount = maxEvents;
    for (uint32_t i = 0; i < drainCount; i++) {
        Event event;
        mReadQueue->read(&event);
        convertEvent(event, &buffer[i]);
    }
    return drainCount;
}
```

### 17.3.6 动态传感器

动态传感器是指可以在运行时连接和断开的传感器——例如，蓝牙心率监测器或 USB 传感器模块。

``` 
/**
 * A dynamic sensor is a sensor that is not physically a part of the device
 * but is connected at runtime via bus like USB, Bluetooth, etc.
 */
#define SENSOR_TYPE_DYNAMIC_SENSOR_META  (32)
```

HAL 通过 `ISensorsCallback` 接口通知框架动态传感器的变化：

``` 
interface ISensorsCallback {
    oneway void onDynamicSensorsConnected(in SensorInfo[] sensors);
    oneway void onDynamicSensorsDisconnected(in int[] sensorHandles);
};
```

在框架侧，`SensorService::threadLoop()` 会监视轮询缓冲区中的 `SENSOR_TYPE_DYNAMIC_SENSOR_META` 事件：

``` 
if (sensors_event.type == SENSOR_TYPE_DYNAMIC_SENSOR_META) {
    if (sensors_event.u.data[0] == DYNAMIC_SENSOR_META_CONNECTED) {
        // Add new sensors
    } else if (sensors_event.u.data[0] == DYNAMIC_SENSOR_META_DISCONNECTED) {
        // Remove disconnected sensors
    }
}
```

动态传感器句柄从一个专用的范围内生成，且绝对不能与静态传感器句柄冲突：

``` 
// Reserved handle range for dynamic sensors
constexpr int32_t DYNAMIC_SENSOR_HANDLE_MIN = 0x70000000;
constexpr int32_t DYNAMIC_SENSOR_HANDLE_MAX = 0x7FFFFFFF;
```

### 17.3.7 直接通道

直接通道为传感器数据提供了最低延迟的传输路径，完全绕过了 `SensorService` 的事件循环。

```mermaid
graph LR
    S[Sensor Hub] -->|FMQ| D[Direct Channel<br/>Shared Memory]
    D -->|mmap| A[App Process]
    S -->|HAL poll| SS[SensorService]
    SS -->|Socket| A
    style D fill:#f96,stroke:#333,stroke-width:2px
```

每个直接通道事件具有以下 104 字节布局：

| 偏移量 | 类型 | 字段 |
|--------|------|-------|
| 0x00 | `int32_t` | 大小（始终为 104） |
| 0x04 | `int32_t` | 传感器报告令牌 |
| 0x08 | `int32_t` | 传感器类型 |
| 0x0C | `uint32_t` | 原子计数器 |
| 0x10 | `int64_t` | 时间戳 |
| 0x18 | `float[16]` | 传感器数据 |
| 0x58 | `int32_t[4]` | 保留（置零） |

直接通道的速率级别：

| 级别 | 枚举 | 标称速率 | 允许的范围 |
|-------|------|-------------|---------------|
| `STOP` | 0 | 0 Hz | -- |
| `NORMAL` | 1 | ~50 Hz | 28--110 Hz |
| `FAST` | 2 | ~200 Hz | 110--440 Hz |
| `VERY_FAST` | 3 | ~800 Hz | 440--1760 Hz |

### 17.3.8 传感器 Multi-HAL

对于拥有来自多个厂商的传感器的设备（例如，主传感器中枢加上单独的气压计芯片），AOSP 提供了 **传感器 Multi-HAL** 框架：

``` 
const char* SENSOR_MULTI_HAL_CONFIG_FILE = "/vendor/etc/sensors/hals.conf";
/*
 * Each line in hals.conf specifies a sub-HAL:
 *   hw/<subhal_name>.so
 */
```

Multi-HAL 充当一个代理，在单一 `ISensors` 接口后聚合多个子 HAL。它：

1. 发现并加载子 HAL 共享库。
2. 合并传感器列表，确保句柄唯一。
3. 将 `activate`/`batch`/`flush` 调用路由到相应的子 HAL。
4. 将所有子 HAL 的事件多路复用到单一 FMQ 上。

```mermaid
graph TD
    F[Framework<br/>SensorService] -->|ISensors| M[Multi-HAL<br/>sensors.multihal.so]
    M -->|dlopen| H1[Sub-HAL 1<br/>sensor.primary.so]
    M -->|dlopen| H2[Sub-HAL 2<br/>sensor.secondary.so]
    H1 -->|FMQ| M
    H2 -->|FMQ| M
    M -->|Single FMQ| F
```

---
## 17.4 传感器融合（Sensor Fusion）

传感器融合将来自多个物理传感器的原始数据相结合，以生成更高质量的复合测量值。AOSP 在软件层面实现传感器融合，作为那些未原生提供复合传感器类型的 HAL 的回退方案。

### 17.4.1 SensorFusion 单例

```
Source: frameworks/native/services/sensorservice/SensorFusion.h
        frameworks/native/services/sensorservice/SensorFusion.cpp
```

`SensorFusion` 是一个进程级的 `Singleton`，拥有三个 `Fusion` 实例：

| 模式 | 枚举值 | 输入 | 输出 |
|------|------|--------|--------|
| 9 轴 | `FUSION_9AXIS` | 加速度计 + 陀螺仪 + 磁力计 | 完整旋转矢量 |
| 无磁力计 | `FUSION_NOMAG` | 加速度计 + 陀螺仪 | 游戏旋转矢量（无航向） |
| 无陀螺仪 | `FUSION_NOGYRO` | 加速度计 + 磁力计 | 地磁旋转矢量 |

构造函数选择硬件传感器：

```cpp
// SensorFusion.cpp, constructor
// Only use non-wakeup sensors, and always pick the first one
if (list[i].type == SENSOR_TYPE_ACCELEROMETER) mAcc = Sensor(list + i);
if (list[i].type == SENSOR_TYPE_MAGNETIC_FIELD) mMag = Sensor(list + i);
if (list[i].type == SENSOR_TYPE_GYROSCOPE) mGyro = Sensor(list + i);
if (list[i].type == SENSOR_TYPE_GYROSCOPE_UNCALIBRATED)
    uncalibratedGyro = Sensor(list + i);

// Prefer uncalibrated gyroscope for fusion
if (uncalibratedGyro.getType() == SENSOR_TYPE_GYROSCOPE_UNCALIBRATED)
    mGyro = uncalibratedGyro;
```

融合速率默认为 200 Hz，可通过系统属性 `sensors.aosp_low_power_sensor_fusion.maximum_rate` 进行配置（穿戴设备通常使用 100 Hz 以节省功耗）。

### 17.4.2 融合算法（扩展卡尔曼滤波器）

核心算法位于 `Fusion.cpp`：

```
Source: frameworks/native/services/sensorservice/Fusion.h
        frameworks/native/services/sensorservice/Fusion.cpp
```

它实现了一个**扩展卡尔曼滤波器（Extended Kalman Filter，EKF）**，包含：

- **状态向量**：修正的罗德里格斯参数（Modified Rodrigues parameters），即姿态四元数（orientation quaternion）`x0` 和估计的陀螺仪偏差（`x1`）。
- **预测步骤**（`handleGyro`）：对陀螺仪数据进行积分，以预测下一个姿态。
- **校正步骤**（`handleAcc`、`handleMag`）：利用加速度计和磁力计的测量值来校正漂移。

```mermaid
flowchart LR
    subgraph "Prediction (Gyro)"
        G["Gyroscope Data<br/>angular velocity"] --> P["predict(w, dT)<br/>Integrate rotation"]
        P --> S1["Updated State<br/>x0, x1, P"]
    end

    subgraph "Correction (Accel)"
        A["Accelerometer Data<br/>gravity vector"] --> UA["handleAcc(a, dT)<br/>update() step"]
        UA --> S2["Corrected State<br/>gravity direction"]
    end

    subgraph "Correction (Mag)"
        M["Magnetometer Data<br/>field vector"] --> UM["handleMag(m)<br/>update() step"]
        UM --> S3["Corrected State<br/>heading reference"]
    end

    S1 --> UA
    S2 --> UM
    S3 --> OUT["getAttitude()<br/>Quaternion output"]
```

滤波器参数为：

```cpp
// Fusion.cpp
static const float DEFAULT_GYRO_VAR = 1e-7;       // (rad/s)^2 / Hz
static const float DEFAULT_GYRO_BIAS_VAR = 1e-12;  // (rad/s)^2 / s
static const float DEFAULT_ACC_STDEV  = 0.015f;    // m/s^2
static const float DEFAULT_MAG_STDEV  = 0.1f;      // uT

// Geomagnetic (no-gyro) mode uses relaxed parameters
static const float GEOMAG_GYRO_VAR = 1e-4;
static const float GEOMAG_ACC_STDEV  = 0.05f;
```

安全保护机制：

- **自由落体检测**：当 `|a| < 0.1 * NOMINAL_GRAVITY` 时，跳过加速度计更新，以避免除零错误。
- **磁场验证**：当场强大小超出 [10, 100] uT 范围时，拒绝更新，表明存在局部磁干扰。
- **陀螺仪速率估计**：采用低通滤波器（`alpha = 1 / (1 + dT)`）跟踪实际的陀螺仪采样率，用于诊断。

### 17.4.3 虚拟传感器实现

每个虚拟传感器都包装 `SensorFusion`，并将四元数输出转换为相应传感器类型所需的格式。

**RotationVectorSensor**（9 轴融合）：

```
Source: frameworks/native/services/sensorservice/RotationVectorSensor.h
```

生成一个四元数 `[x, y, z, w]`，并附带估计的航向精度。使用 `FUSION_9AXIS` 模式（加速度计 + 陀螺仪 + 磁力计）。

**GameRotationVectorSensor**（无磁力计融合）：

与 `RotationVectorSensor` 相同，但使用 `FUSION_NOMAG` 模式。结果没有绝对航向参考，但不受磁干扰影响，因此非常适合游戏场景。

**GeoMagRotationVectorSensor**（无陀螺仪融合）：

使用 `FUSION_NOGYRO` 模式。精度较低，但功耗更低，适用于没有陀螺仪的设备。

**GravitySensor**：

```
Source: frameworks/native/services/sensorservice/GravitySensor.h
```

从融合输出中提取重力分量。利用旋转矩阵确定设备坐标系中的重力方向。

**LinearAccelerationSensor**：

```
Source: frameworks/native/services/sensorservice/LinearAccelerationSensor.h
```

通过内部委托 `GravitySensor`，计算 `线性加速度 = 原始加速度 - 重力`。

**CorrectedGyroSensor**：

应用融合估计的陀螺仪偏差，生成漂移校正后的陀螺仪输出（注册为调试传感器）。

**OrientationSensor**：

将旋转矢量转换为欧拉角（Euler angles）（方位角、俯仰角、横滚角）。

```mermaid
graph TB
    subgraph "Physical Sensors"
        ACC[Accelerometer]
        GYRO[Gyroscope]
        MAG[Magnetometer]
    end

    subgraph "SensorFusion"
        F9["FUSION_9AXIS<br/>Accel+Gyro+Mag"]
        FNM["FUSION_NOMAG<br/>Accel+Gyro"]
        FNG["FUSION_NOGYRO<br/>Accel+Mag"]
    end

    subgraph "Virtual Sensors"
        RV[RotationVectorSensor]
        GRV[GameRotationVectorSensor]
        GMRV[GeoMagRotationVectorSensor]
        GS[GravitySensor]
        LA[LinearAccelerationSensor]
        OS[OrientationSensor]
        CG[CorrectedGyroSensor]
    end

    ACC --> F9
    GYRO --> F9
    MAG --> F9

    ACC --> FNM
    GYRO --> FNM

    ACC --> FNG
    MAG --> FNG

    F9 --> RV
    F9 --> OS
    F9 --> CG
    FNM --> GRV
    FNM --> GS
    GS --> LA
    FNG --> GMRV
```

---
## 17.5 传感器类型目录

完整的 `SensorType` 值集合定义在：

```
Source: hardware/interfaces/sensors/aidl/android/hardware/sensors/SensorType.aidl
```

### 17.5.1 运动传感器

| 类型 | ID | 报告模式 | 单位 | 描述 |
|------|----|---------------|-------|-------------|
| `ACCELEROMETER` | 1 | 连续 | m/s^2 | 测量 X、Y、Z 轴上扣除重力的加速度 |
| `ACCELEROMETER_UNCALIBRATED` | 35 | 连续 | m/s^2 | 原始加速度，偏差单独报告 |
| `GYROSCOPE` | 4 | 连续 | rad/s | 绕 X、Y、Z 轴的角速度 |
| `GYROSCOPE_UNCALIBRATED` | 16 | 连续 | rad/s | 原始角速度，漂移单独报告 |
| `ACCELEROMETER_LIMITED_AXES` | 38 | 连续 | m/s^2 | 支持少于 3 轴的加速度计（汽车） |
| `GYROSCOPE_LIMITED_AXES` | 39 | 连续 | rad/s | 支持少于 3 轴的陀螺仪（汽车） |
| `ACCELEROMETER_LIMITED_AXES_UNCALIBRATED` | 40 | 连续 | m/s^2 | 未校准的有限轴加速度计 |
| `GYROSCOPE_LIMITED_AXES_UNCALIBRATED` | 41 | 连续 | rad/s | 未校准的有限轴陀螺仪 |
| `SIGNIFICANT_MOTION` | 17 | 单次 | 1.0 | 检测到显著运动时触发一次，随后自动禁用 |
| `STEP_DETECTOR` | 18 | 特殊 | 1.0 | 每走一步触发一次 |
| `STEP_COUNTER` | 19 | 变化时 | count | 自上次重启以来的累计步数 |
| `MOTION_DETECT` | 30 | 单次 | 1.0 | 设备处于运动状态时触发 |
| `STATIONARY_DETECT` | 29 | 单次 | 1.0 | 设备处于静止状态时触发 |

### 17.5.2 位置/方向传感器

| 类型 | ID | 报告模式 | 单位 | 描述 |
|------|----|---------------|-------|-------------|
| `MAGNETIC_FIELD` | 2 | 连续 | uT | X、Y、Z 轴上的地磁场 |
| `MAGNETIC_FIELD_UNCALIBRATED` | 14 | 连续 | uT | 原始磁场，含硬铁偏差 |
| `ORIENTATION` | 3 | 连续 | degrees | 方位角、俯仰角、横滚角（已弃用，请使用旋转矢量） |
| `ROTATION_VECTOR` | 11 | 连续 | quaternion | 设备相对于东-北-上坐标系的朝向 |
| `GAME_ROTATION_VECTOR` | 15 | 连续 | quaternion | 类似旋转矢量，但不使用磁力计 |
| `GEOMAGNETIC_ROTATION_VECTOR` | 20 | 连续 | quaternion | 类似旋转矢量，但不使用陀螺仪 |
| `GRAVITY` | 9 | 连续 | m/s^2 | 重力的方向和大小 |
| `LINEAR_ACCELERATION` | 10 | 连续 | m/s^2 | 扣除重力分量的加速度 |
| `POSE_6DOF` | 28 | 连续 | matrix | 完整的 6 自由度位姿（位置 + 朝向） |
| `DEVICE_ORIENTATION` | 27 | 变化时 | 0-3 | 设备朝向，以 90 度为增量 |
| `HINGE_ANGLE` | 36 | 变化时 | degrees | 可折叠设备上的铰链开合角度 |
| `HEADING` | 42 | 连续 | degrees | 相对于正北的方向（汽车） |

### 17.5.3 环境传感器

| 类型 | ID | 报告模式 | 单位 | 描述 |
|------|----|---------------|-------|-------------|
| `LIGHT` | 5 | 变化时 | lux | 环境光水平 |
| `PRESSURE` | 6 | 连续 | hPa | 大气压强（气压计） |
| `PROXIMITY` | 8 | 变化时 | cm | 到最近物体的距离 |
| `RELATIVE_HUMIDITY` | 12 | 变化时 | % | 环境相对湿度 |
| `AMBIENT_TEMPERATURE` | 13 | 变化时 | degC | 环境室温 |
| `MOISTURE_INTRUSION` | 43 | 变化时 | 0/1 | 底盘持久受潮检测 |

### 17.5.4 身体传感器

| 类型 | ID | 报告模式 | 单位 | 描述 |
|------|----|---------------|-------|-------------|
| `HEART_RATE` | 21 | 变化时 | bpm | 当前心率（需要权限） |
| `HEART_BEAT` | 31 | 连续 | confidence | QRS 波群峰值检测 |
| `LOW_LATENCY_OFFBODY_DETECT` | 34 | 变化时 | 0/1 | 可穿戴设备的佩戴/脱落检测 |

### 17.5.5 手势/交互传感器

| 类型 | ID | 报告模式 | 描述 |
|------|----|---------------|-------------|
| `TILT_DETECTOR` | 22 | 特殊 | 检测到 35 度重力方向变化时触发 |
| `WAKE_GESTURE` | 23 | 单次 | 通过厂商定义的手势唤醒设备 |
| `GLANCE_GESTURE` | 24 | 单次 | 短暂点亮屏幕以显示通知 |
| `PICK_UP_GESTURE` | 25 | 单次 | 设备被从表面拿起 |
| `WRIST_TILT_GESTURE` | 26 | 特殊 | 适用于可穿戴设备的手腕倾斜（始终唤醒） |

### 17.5.6 元/系统传感器

| 类型 | ID | 描述 |
|------|----|-------------|
| `META_DATA` | 0 | 内部刷新完成信号 |
| `DYNAMIC_SENSOR_META` | 32 | 动态传感器连接/断开通知 |
| `ADDITIONAL_INFO` | 33 | 带外校准和诊断数据 |

### 17.5.7 头部追踪传感器

| 类型 | ID | 报告模式 | 描述 |
|------|----|---------------|-------------|
| `HEAD_TRACKER` | 37 | 连续 | 用于空间音频的头部朝向 |

该类型将在 17.8 节详细讨论。

### 17.5.8 报告模式

```mermaid
graph TB
    subgraph "Continuous"
        C["Events at fixed rate<br/>e.g. Accelerometer at 200 Hz"]
    end

    subgraph "On-Change"
        OC["Events only when value changes<br/>e.g. Light sensor, Proximity"]
    end

    subgraph "One-Shot"
        OS["Single event then auto-disable<br/>e.g. Significant Motion"]
    end

    subgraph "Special"
        SP["Custom reporting logic<br/>e.g. Step Detector, Tilt"]
    end
```

---
## 17.6 SensorManager Java API

### 17.6.1 Class Hierarchy

```
Source: frameworks/base/core/java/android/hardware/SensorManager.java
        frameworks/base/core/java/android/hardware/SystemSensorManager.java
        frameworks/base/core/java/android/hardware/Sensor.java
        frameworks/base/core/java/android/hardware/SensorEvent.java
        frameworks/base/core/java/android/hardware/SensorEventListener.java
```

```mermaid
classDiagram
    class SensorManager {
        <<abstract>>
        +getSensorList(type) List~Sensor~
        +getDefaultSensor(type) Sensor
        +registerListener(listener, sensor, rate) boolean
        +registerListener(listener, sensor, rate, handler) boolean
        +registerListener(listener, sensor, rate, maxLatency) boolean
        +unregisterListener(listener) void
        +unregisterListener(listener, sensor) void
        +requestTriggerSensor(listener, sensor) boolean
        +cancelTriggerSensor(listener, sensor) boolean
        +createDirectChannel(MemoryFile) SensorDirectChannel
        +flush(listener) boolean
    }

    class SystemSensorManager {
        -mNativeInstance: long
        -mSensorListeners: HashMap
        -mTriggerListeners: HashMap
        -mDynamicSensorCallbacks: HashMap
        +registerListenerImpl(...) boolean
        +unregisterListenerImpl(...) void
    }

    class Sensor {
        +TYPE_ACCELEROMETER: int
        +TYPE_GYROSCOPE: int
        +TYPE_MAGNETIC_FIELD: int
        +getName() String
        +getType() int
        +getMaximumRange() float
        +getResolution() float
        +getPower() float
        +getMinDelay() int
        +getFifoMaxEventCount() int
        +isWakeUpSensor() boolean
    }

    class SensorEvent {
        +values: float[]
        +sensor: Sensor
        +accuracy: int
        +timestamp: long
    }

    class SensorEventListener {
        <<interface>>
        +onSensorChanged(event) void
        +onAccuracyChanged(sensor, accuracy) void
    }

    SensorManager <|-- SystemSensorManager
    SensorManager --> Sensor
    SensorManager --> SensorEventListener
    SensorEventListener --> SensorEvent
```

### 17.6.2 Registering a Listener

The standard usage pattern:

```java
SensorManager sensorManager = (SensorManager) getSystemService(SENSOR_SERVICE);
Sensor accelerometer = sensorManager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER);

// Register with a specific rate
sensorManager.registerListener(this, accelerometer,
        SensorManager.SENSOR_DELAY_GAME);  // ~20ms period
```

The `samplingPeriodUs` parameter accepts predefined constants or a custom microsecond value:

| Constant | Value | Approximate Rate |
|----------|-------|-----------------|
| `SENSOR_DELAY_FASTEST` | 0 | Maximum HW rate |
| `SENSOR_DELAY_GAME` | 20,000 us | 50 Hz |
| `SENSOR_DELAY_UI` | 60,000 us | 16 Hz |
| `SENSOR_DELAY_NORMAL` | 200,000 us | 5 Hz |

`samplingPeriodUs` 参数接受预定义常量或自定义的微秒值：

| 常量 | 值 | 近似速率 |
|------|-----|-----------|
| `SENSOR_DELAY_FASTEST` | 0 | 硬件最大速率 |
| `SENSOR_DELAY_GAME` | 20,000 us | 50 Hz |
| `SENSOR_DELAY_UI` | 60,000 us | 16 Hz |
| `SENSOR_DELAY_NORMAL` | 200,000 us | 5 Hz |

The overload with `maxReportLatencyUs` enables batching:

```java
// Register with batching: 50 Hz sampling, up to 5s of batching
sensorManager.registerListener(this, accelerometer,
        20_000,      // samplingPeriodUs = 20ms
        5_000_000);  // maxReportLatencyUs = 5 seconds
```

带 `maxReportLatencyUs` 参数的重载方法支持批处理（batching）：

```java
// Register with batching: 50 Hz sampling, up to 5s of batching
sensorManager.registerListener(this, accelerometer,
        20_000,      // samplingPeriodUs = 20ms
        5_000_000);  // maxReportLatencyUs = 5 seconds
```

### 17.6.3 Event Delivery Pipeline

事件传递管道

```mermaid
sequenceDiagram
    participant HAL as Sensor HAL
    participant SS as SensorService
    participant SEC as SensorEventConnection
    participant BT as BitTube Socket
    participant JNI as JNI (native_handle)
    participant MQ as MessageQueue
    participant APP as onSensorChanged

    HAL->>SS: Events via FMQ
    SS->>SEC: sendEvents() filters per-connection
    SEC->>BT: write() filtered events
    BT-->>JNI: fd becomes readable
    JNI->>MQ: Looper wakes up
    MQ->>APP: onSensorChanged(SensorEvent)
```

On the Java side, `SystemSensorManager` creates a `SensorEventQueue`
(not to be confused with the HAL-side FMQ) for each registered listener.
This queue is backed by a `BitTube` file descriptor that is registered
with the app's `Looper` via `MessageQueue.addOnFileDescriptorEventListener`.
When events arrive, the Looper wakes the thread and delivers them.

在 Java 侧，`SystemSensorManager` 为每个注册的监听器创建一个「传感器事件队列（SensorEventQueue）」（注意不要与 HAL 侧的 FMQ 混淆）。该队列底层由一个「比特管道（BitTube）」文件描述符支持，并通过 `MessageQueue.addOnFileDescriptorEventListener` 注册到应用的「循环器（Looper）」中。当事件到来时，Looper 唤醒线程并将其投递出去。

### 17.6.4 Batching and FIFO

批处理与 FIFO

Batching allows sensors to buffer events in hardware and deliver them
in bursts, dramatically reducing power consumption:

批处理允许传感器在硬件中缓存事件并以突发方式将其投递，从而大幅降低功耗：

```mermaid
flowchart LR
    subgraph "Without Batching"
        S1[Sensor sample] -->|immediate| W1[Wake AP]
        S2[Sensor sample] -->|immediate| W2[Wake AP]
        S3[Sensor sample] -->|immediate| W3[Wake AP]
    end

    subgraph "With Batching"
        S4[Sample 1] --> FIFO[Hardware FIFO]
        S5[Sample 2] --> FIFO
        S6[Sample N] --> FIFO
        FIFO -->|"batch latency expired"| W4[Wake AP once]
    end
```

Key fields in `SensorInfo` that control batching:

- `fifoReservedEventCount`: Guaranteed events for this sensor in the
  shared FIFO.
- `fifoMaxEventCount`: Total FIFO capacity (may be shared with other
  sensors).
- `maxReportLatencyNs` in `batch()`: Maximum time events can be held
  before delivery.

`SensorInfo` 中控制批处理的关键字段：

- `fifoReservedEventCount`：共享 FIFO 中为该传感器保证的事件数量。
- `fifoMaxEventCount`：FIFO 总容量（可能与其他传感器共享）。
- `batch()` 中的 `maxReportLatencyNs`：事件在投递前可被持有的最长时间。

When `maxReportLatencyNs = 0`, events are delivered in real time
(continuous mode).  When `maxReportLatencyNs > 0`, the HAL buffers
events up to this duration.

当 `maxReportLatencyNs = 0` 时，事件实时投递（连续模式）。当 `maxReportLatencyNs > 0` 时，HAL 会将事件缓存至多该时长。

The `flush()` operation forces immediate delivery of all buffered events,
followed by a `FLUSH_COMPLETE` meta-event.

`flush()` 操作会强制立即投递所有已缓存的事件，随后发出一个 `FLUSH_COMPLETE` 元事件。

### 17.6.5 Trigger Sensors

触发传感器

One-shot sensors like `SIGNIFICANT_MOTION` use a different API:

一次性传感器（如 `SIGNIFICANT_MOTION`）使用不同的 API：

```java
TriggerEventListener triggerListener = new TriggerEventListener() {
    @Override
    public void onTrigger(TriggerEvent event) {
        // Sensor auto-disables after triggering
        // Must re-request if you want another trigger
    }
};

sensorManager.requestTriggerSensor(triggerListener,
    sensorManager.getDefaultSensor(Sensor.TYPE_SIGNIFICANT_MOTION));
```

### 17.6.6 Dynamic Sensor Discovery

动态传感器发现

Applications can discover sensors that connect at runtime:

应用可以在运行时发现新连接的传感器：

```java
sensorManager.registerDynamicSensorCallback(new DynamicSensorCallback() {
    @Override
    public void onDynamicSensorConnected(Sensor sensor) {
        // New sensor available -- register listener
    }

    @Override
    public void onDynamicSensorDisconnected(Sensor sensor) {
        // Sensor removed
    }
});
```

### 17.6.7 Rate Capping and Permissions

速率上限与权限

Since Android 12 (S), apps must declare `HIGH_SAMPLING_RATE_SENSORS` to
access sensors at rates above 200 Hz:

自 Android 12（S）起，应用必须声明 `HIGH_SAMPLING_RATE_SENSORS` 权限才能以高于 200 Hz 的速率访问传感器：

```xml
<uses-permission android:name="android.permission.HIGH_SAMPLING_RATE_SENSORS" />
```

Without this permission, `SensorService` silently caps the sampling period
to 5 ms (200 Hz).  For direct channels, the rate is capped to
`RATE_NORMAL` (~50 Hz).

如果没有该权限，`SensorService` 会静默地将采样周期上限设定为 5 ms（200 Hz）。对于直接通道，速率上限为 `RATE_NORMAL`（约 50 Hz）。

The capping check in `SystemSensorManager`:

`SystemSensorManager` 中的上限检查：

```java
private static final int CAPPED_SAMPLING_PERIOD_US = 5000;
private static final int CAPPED_SAMPLING_RATE_LEVEL = SensorDirectChannel.RATE_NORMAL;
```

---
## 17.7 传感器电源管理

### 17.7.1 唤醒传感器与非唤醒传感器

每种传感器类型都可以存在两种变体：

| 变体 | `SENSOR_FLAG_BITS_WAKE_UP` | 行为 |
|------|---------------------------|------|
| **唤醒传感器** | 置位 | 事件会阻止应用处理器（AP）进入挂起状态 |
| **非唤醒传感器** | 清除 | 在 AP 挂起期间事件可能会丢失 |

距离传感器是最常见的唤醒传感器——当用户在通话中将手机靠近耳边时，它会唤醒设备。

### 17.7.2 唤醒锁协议

```mermaid
sequenceDiagram
    participant HAL as Sensor HAL
    participant SS as SensorService
    participant APP as Application

    Note over HAL: Wake-up event occurs
    HAL->>HAL: Acquire "SensorsHAL_WAKEUP" wake lock
    HAL->>SS: Write event to Event FMQ
    SS->>SS: Detect wake-up event in poll()
    SS->>SS: Acquire "SensorService_wakelock"
    SS->>HAL: Write ack count to Wake Lock FMQ
    HAL->>HAL: Decrement counter, release HAL wake lock

    SS->>APP: Deliver event via BitTube
    APP->>SS: Read event (implicit ack)
    SS->>SS: SensorEventAckReceiver processes ack
    SS->>SS: Decrement mWakeLockRefCount
    Note over SS: All acks received?
    SS->>SS: Release "SensorService_wakelock"
```

唤醒锁链确保从唤醒传感器触发事件到应用读取事件这段时间内，设备保持唤醒状态：

1. **硬件抽象层（HAL）** 在向事件快速消息队列（Event FMQ）写入之前获取 `"SensorsHAL_WAKEUP"` 锁。
2. **SensorService** 在从 `poll()` 读取到一个唤醒事件时获取 `"SensorService_wakelock"` 锁。
3. **SensorService** 将唤醒事件计数写入唤醒锁快速消息队列（Wake Lock FMQ），从而允许 HAL 释放其锁。
4. **SensorEventConnection** 在 `mWakeLockRefCount` 中跟踪未确认的事件。
5. 当应用读取事件时，`SensorEventAckReceiver` 检测到确认，并递减引用计数。
6. 当所有连接的引用计数都归零时，`SensorService` 释放其唤醒锁。

如果应用未能读取事件，一个 5 秒的超时机制可以防止唤醒锁泄露：

```cpp
// SensorService.h
void setWakeLockAcquiredLocked(bool acquire);
// Sets a 5-second timeout on the Looper
```

HAL 自身也有一个 1 秒的超时机制：

```aidl
// ISensors.aidl
const int WAKE_LOCK_TIMEOUT_SECONDS = 1;
```

### 17.7.3 批处理以实现省电

主要的省电机制是批处理。当 `maxBatchReportLatency` 不为零时，传感器硬件可以缓冲事件，仅在先进先出（FIFO）缓冲区已满或延迟时间到期时才唤醒 AP。

省电效果源于允许 AP 在两次批处理传递之间进入挂起模式：

```mermaid
graph LR
    subgraph "No Batching (100 Hz)"
        A["10 ms: wake"] --> B["Process"] --> C["10 ms: wake"] --> D["..."]
    end

    subgraph "5-second Batching (100 Hz)"
        E["5 s: sleep"] --> F["Wake: process 500 events"] --> G["5 s: sleep"]
    end
```

对于一个频率为 100 Hz 且批处理时长为 5 秒的传感器：

- **未启用批处理**：AP 每秒唤醒 100 次。
- **启用批处理**：AP 每 5 秒唤醒一次。

### 17.7.4 FIFO 共享与批处理参数合并

当多个应用为同一传感器请求不同的批处理参数时，`SensorDevice::Info::selectBatchParams()` 会计算出最优设置：

```cpp
// SensorDevice.h
void merge(const BatchParams& other) {
    mTSample = std::min(mTSample, other.mTSample);
    mTBatch = std::min(mTBatch, std::max(other.mTBatch, other.mTSample));
}
```

这确保了：

- 采样周期为所有请求中的最小值（最快的客户端胜出）。
- 批处理延迟为所有客户端有效延迟中的最小值。

### 17.7.5 后台传感器限制

当一个应用的用户 ID（UID）转变为 `IDLE` 状态（即进入后台）时，`SensorDevice` 会通过 `DisabledReason::DISABLED_REASON_UID_IDLE` 禁用其传感器订阅。这可以防止后台应用保持传感器活跃而消耗电池电量。

```mermaid
stateDiagram-v2
    [*] --> Active: App in foreground
    Active --> Idle: App goes to background
    Idle --> Active: App returns to foreground

    state Active {
        SensorsEnabled: Sensors deliver events normally
    }

    state Idle {
        SensorsDisabled: Sensors disabled for this UID
        EventsDropped: Events not delivered
    }
```

### 17.7.6 传感器隐私开关

系统级别的传感器隐私开关（`SensorPrivacyPolicy`）会全局禁用所有传感器。激活时：

1. 所有活跃的传感器均被停用。
2. 所有直接连接均被停止。
3. 所有待处理的刷新连接均被清除。
4. 新的注册请求会被拒绝。

取消激活时，之前活跃的传感器会重新启用。
## 17.8 头部追踪传感器（Head Tracker Sensor）与空间音频（Spatial Audio）

### 17.8.1 头部追踪传感器（HEAD_TRACKER）类型

`HEAD_TRACKER` 传感器类型（ID 37）是为耳机中的空间音频而引入的。
它测量用户头部相对于一个任意（缓慢漂移）参考坐标系的朝向。

```
Source: hardware/interfaces/sensors/aidl/android/hardware/sensors/SensorType.aidl
        (SensorType::HEAD_TRACKER = 37)
```

头部追踪器使用**以头部为中心的坐标系**，该坐标系与标准 Android 传感器坐标系统不同：

| 轴 | 方向 | 描述 |
|------|-----------|-------------|
| X | 右耳 | 正方向 = 右 |
| Y | 鼻子 | 正方向 = 向前 |
| Z | 头顶 | 正方向 = 向上 |
| X/Y 平面 | 当直立时名义上与地面平行 |

```mermaid
graph TB
    subgraph "Head-Centric Coordinate Frame"
        direction LR
        X["+X: Right ear"]
        Y["+Y: Nose (forward)"]
        Z["+Z: Top of head"]
    end
```

### 17.8.2 事件负载（Event Payload）

`HeadTracker` 负载包含六个浮点数和一个不连续计数器：

| 字段 | 类型 | 描述 |
|-------|------|-------------|
| `rx`, `ry`, `rz` | float | 欧拉旋转向量（方向），单位弧度 |
| `vx`, `vy`, `vz` | float | 角速度，单位 rad/s（若不支持则为 0） |
| `discontinuityCount` | int | 滤波器状态重置时递增 |

旋转向量的格式是**欧拉向量（Euler vector）**（轴角形式），而不是像 `ROTATION_VECTOR` 那样的四元数。其大小表示以弧度为单位的旋转角度（范围 [0, pi]），方向为旋转轴。

### 17.8.3 与空间音频的集成

头部追踪的数据汇入**第 15 章（音频系统）**中描述的空间音频管线。数据流如下：

```mermaid
sequenceDiagram
    participant HT as HEAD_TRACKER Sensor (Bluetooth HID)
    participant SS as SensorService
    participant AS as AudioService
    participant SP as Spatializer
    participant OUT as Audio Output (headphones)

    HT->>SS: Head orientation events
    SS->>AS: SensorEventConnection
    AS->>SP: HeadTrackingProcessor<br/>update pose
    SP->>SP: Apply rotation to audio scene
    SP->>OUT: Spatialised audio stream
```

当头部追踪传感器通过蓝牙 HID 作为**动态传感器（dynamic sensor）**暴露时，`DynamicSensorInfo::uuid` 字段会被设置为 HID 持久唯一 ID（Persistent Unique ID），这使得音频框架能够将传感器与正确的音频设备关联起来。

### 17.8.4 访问限制

头部追踪数据被视为隐私敏感的，因为它可能泄露用户的身体动作。`SensorService` 限制其访问：

- 默认情况下，`mHtRestricted = true` 将头部追踪访问限制为系统进程（UID 为 system 或 audioserver）。
- 出于测试目的，可以通过 shell 命令解除此限制：

```shell
adb shell dumpsys sensorservice unrestrict-ht
# To re-restrict:
adb shell dumpsys sensorservice restrict-ht
```

### 17.8.5 运行时传感器（Runtime Sensors）

头部追踪器通常以**运行时传感器**的形式实现——这种传感器是通过编程方式注册的，而非在启动时从 HAL（硬件抽象层）发现。运行时传感器使用的句柄值在专用范围内：

```aidl
// ISensors.aidl
const int RUNTIME_SENSORS_HANDLE_BASE = 0x5F000000;
const int RUNTIME_SENSORS_HANDLE_END  = 0x5FFFFFFF;
```

`RuntimeSensor` 类将 `activate()` 和 `batch()` 调用转发给 `RuntimeSensorCallback`，该回调通常由蓝牙协议栈或输入子系统实现：

```cpp
// SensorInterface.h
class RuntimeSensor : public BaseSensor {
    // ...
    sp<SensorCallback> mCallback;  // Notified on enable/disable/rate change
};
```

注册通过 `SensorService::registerRuntimeSensor()` 完成，该函数从运行时范围分配一个句柄并创建 `RuntimeSensor` 包装器。
## 17.9 汽车与可穿戴设备传感器扩展

### 17.9.1 有限轴 IMU （惯性测量单元）传感器 （汽车）

汽车设备可能将 IMU 传感器安装在并非所有三轴都能提供有意义数据的位置。AOSP 为此场景定义了四种有限轴传感器类型：

| 类型 | ID | 基于 |
|------|----|----------|
| `ACCELEROMETER_LIMITED_AXES_ACCELEROMETER` | 38 | `ACCELEROMETER` |
| `GYROSCOPE_LIMITED_AXES_GYROSCOPE` | 39 | `GYROSCOPE` |
| `ACCELEROMETER_LIMITED_AXES_UNCALIBRATED_ACCELEROMETER_UNCALIBRATED` | 40 | `ACCELEROMETER_UNCALIBRATED` |
| `GYROSCOPE_LIMITED_AXES_UNCALIBRATED_GYROSCOPE_UNCALIBRATED` | 41 | `GYROSCOPE_UNCALIBRATED` |

每个事件包含测量值以及一组“支持”标志，用于指示哪些轴有效：

```aidl
// Event.aidl -> LimitedAxesImu
parcelable LimitedAxesImu {
    float x;            // Value (0 if unsupported)
    float y;
    float z;
    float xSupported;   // 1.0 = supported, 0.0 = not
    float ySupported;
    float zSupported;
}
```

在汽车设备上， `SensorService` 会自动创建 `LimitedAxesImuSensor` 虚拟传感器：

```cpp
// SensorService.cpp onFirstRef()
if (isAutomotive()) {
    if (hasAccel) {
        registerVirtualSensor(
            std::make_shared<LimitedAxesImuSensor>(
                list, count, SENSOR_TYPE_ACCELEROMETER));
    }
    // ... similar for gyroscope, uncalibrated variants
}
```

`isAutomotive()` 检查会向 `PackageManagerNative` 查询 `android.hardware.type.automotive` 系统特性。

```
Source: frameworks/native/services/sensorservice/LimitedAxesImuSensor.h
        frameworks/native/services/sensorservice/LimitedAxesImuSensor.cpp
```

### 17.9.2 航向传感器（汽车）

`HEADING` 传感器类型（ID 42）提供车辆相对于正北方向的指向：

```aidl
parcelable Heading {
    float heading;    // degrees [0, 360)
    float accuracy;   // 68% confidence interval in degrees
}
```

这对于汽车显示屏上的导航应用尤其有用，因为其外形尺寸使得传统的旋转矢量传感器意义不大。

### 17.9.3 可穿戴设备专用传感器

以下几种传感器类型主要针对可穿戴设备设计：

**手腕倾斜手势**（ `WRIST_TILT_GESTURE`，ID 26）：当用户抬腕查看手表时触发。必须作为唤醒传感器实现。

**低延迟离体检测**（ `LOW_LATENCY_OFFBODY_DETECT`，ID 34）：检测可穿戴设备是否在用户身上。须在 1 秒内检测到从佩戴到摘下的转换，并在 3 秒内检测到从摘下到佩戴的转换。

**心率**（ `HEART_RATE`，ID 21）：返回每分钟心跳次数。需要 `SENSOR_PERMISSION_BODY_SENSORS` 权限。框架会根据平台 SDK 版本自动设置所需权限。

### 17.9.4 可穿戴设备融合速率调优

可穿戴设备可通过降低传感器融合速率来降低融合功耗：

```shell
# In device.mk for a wearable:
PRODUCT_PROPERTY_OVERRIDES += \
    sensors.aosp_low_power_sensor_fusion.maximum_rate=100
```

这将融合过程中的陀螺仪采样从 200 Hz 降至 100 Hz，使 IMU 功耗大约减半。

---
## 17.10 传感器坐标系

### 17.10.1 标准 Android 传感器坐标系

对于大多数传感器类型，Android 使用一个相对于设备默认方向（手机通常为竖屏，平板为横屏）的右手坐标系（right-handed coordinate system）：

```mermaid
graph TB
    subgraph "Device Default Orientation (Portrait)"
        Y["+Y: Up (toward top edge)"]
        X["+X: Right (toward right edge)"]
        Z["+Z: Out of screen (toward user)"]
    end
```

| 轴 | 方向 |
|------|-----------|
| X | 正方向指向屏幕右边缘 |
| Y | 正方向指向屏幕顶部边缘 |
| Z | 正方向垂直于屏幕向外（指向用户） |

此坐标系**固定在设备上**，而不随显示旋转变化。屏幕旋转时，传感器各轴方向不会改变。

### 17.10.2 东-北-上坐标系

旋转矢量（rotation vector）和地磁旋转矢量（geomagnetic rotation vector）相对于**东-北-上（East-North-Up，ENU）**坐标系表达方向：

| 轴 | 方向 |
|------|-----------|
| X | 东 |
| Y | 北（磁北或真北） |
| Z | 上（与重力方向相反） |

### 17.10.3 以头部为中心的坐标系

`HEAD_TRACKER` 传感器使用一个不同的、以用户头部为中心的坐标系（参见第 17.8.1 节）。该坐标系对于空间音频处理而言很自然，因为音频场景是相对于听者头部来定义的。

### 17.10.4 四元数约定

AOSP 旋转矢量采用**哈密顿四元数约定（Hamilton quaternion convention）**，其中四元数 `q = [x, y, z, w]` 表示围绕单位轴 `[ax, ay, az]` 旋转角度 `theta`，用公式表示为：

```
x = ax * sin(theta/2)
y = ay * sin(theta/2)
z = az * sin(theta/2)
w = cos(theta/2)
```

`RotationVectorSensor` 直接从融合滤波器输出此四元数：

```cpp
// RotationVectorSensor.cpp, line ~50
const vec4_t q(mSensorFusion.getAttitude(mMode));
outEvent->data[0] = q.x;
outEvent->data[1] = q.y;
outEvent->data[2] = q.z;
outEvent->data[3] = q.w;
```

---
## 17.11 传感器校准与附加信息（Sensor Calibration and Additional Info）

### 17.11.1 已校准与未校准传感器（Calibrated vs. Uncalibrated Sensors）

三类传感器兼具已校准（calibrated）和未校准（uncalibrated）变体：

| 已校准 | 未校准 | 去除的校准量 |
|-----------|-------------|-------------------|
| `ACCELEROMETER` | `ACCELEROMETER_UNCALIBRATED` | 工厂偏差（Factory bias） |
| `GYROSCOPE` | `GYROSCOPE_UNCALIBRATED` | 漂移补偿（Drift compensation） |
| `MAGNETIC_FIELD` | `MAGNETIC_FIELD_UNCALIBRATED` | 硬铁偏移（Hard-iron offset） |

未校准传感器在输出原始测量值的同时，附带估计的偏差（bias）值。关系如下：

```
calibrated_value = uncalibrated_value - bias
```

`Uncal` 载荷同时携带：

```aidl
parcelable Uncal {
    float x, y, z;           // Uncalibrated measurement
    float xBias, yBias, zBias;  // Estimated bias
}
```

自行实现传感器融合（如 AR 框架）的应用通常更偏好未校准数据，以避免双重校正引起的伪影（artifacts）。

### 17.11.2 ADDITIONAL_INFO 事件

传感器可以通过 `ADDITIONAL_INFO` 事件上报带外元数据。这些帧携带的信息包括：

- 内部温度
- 采样率精度
- 传感器位置（相对于设备坐标系的旋转与平移）
- 自定义厂商数据

附加信息以帧序列的形式递送：

1. `AINFO_BEGIN` 帧（报告开始）
2. 一帧或多帧数据
3. `AINFO_END` 帧（报告结束）

报告由 `activate()` 或 `flush()` 调用触发，并且对于时变参数也可能周期性更新（推荐频率：低于传感器事件速率的 1/1000）。

### 17.11.3 基于 HMAC 的传感器 ID

动态传感器（dynamic sensors）需要唯一且稳定的标识符。`SensorService` 利用持久密钥配合 HMAC-SHA256 生成此类标识：

```cpp
// SensorService.cpp
#define SENSOR_SERVICE_HMAC_KEY_FILE  "/data/system/sensor_service/hmac_key"
```

HMAC 密钥在首次启动时生成并持久保存。每个动态传感器的 UUID 经过 HMAC 处理，产出一个稳定且保护隐私的 ID。该 ID 在进程重启后仍然有效，但并非原始 UUID。

---
## 17.12 传感器测试与调试

### 17.12.1 CTS 传感器测试

兼容性测试套件（Compatibility Test Suite, CTS）包含广泛的传感器测试：

```
Source: cts/tests/sensor/src/android/hardware/cts/
```

这些测试验证以下方面：

- 传感器存在性与属性
- 事件传递速率与抖动
- 批处理行为与刷写正确性
- 唤醒传感器唤醒锁协议
- 直接通道操作
- 速率上限强制
- 数据注入模式

### 17.12.2 VTS 传感器测试

供应商测试套件（Vendor Test Suite, VTS）测试用于验证 HAL 实现：

```
Source: hardware/interfaces/sensors/aidl/vts/
```

这些测试直接操作 AIDL ISensors 接口，验证 FMQ 操作、事件格式、动态传感器回调以及直接通道支持。

### 17.12.3 Dumpsys 输出格式

`dumpsys sensorservice` 的输出结构如下：

```
Captured at: HH:MM:SS.mmm
Sensor Device:
  <HAL device information>
Sensor List:
  <for each sensor: name, vendor, version, handle, type, range, resolution, power, minDelay, fifo, flags>
Fusion States:
  9-axis fusion enabled/disabled (N clients), gyro-rate=XXX Hz, q=<x,y,z,w>, b=<bx,by,bz>
  game fusion(no mag) ...
  geomag fusion (no gyro) ...
Recent Sensor events:
  <sensor name>: <last N events with timestamps>
Active sensors:
  <name> (handle=0xNN, connections=N)
Socket Buffer size = NNN events
WakeLock Status: acquired / not held
Mode: NORMAL / RESTRICTED / DATA_INJECTION
Sensor Privacy: enabled / disabled
N open event connections
N open direct connections
Previous Registrations:
  <chronological list of register/unregister operations>
```

### 17.12.4 基于 Proto 的转储

对于程序化分析，`SensorService` 支持以 protobuf 格式输出：

```shell
adb shell dumpsys sensorservice --proto > sensor_dump.pb
```

Proto 模式定义位于：
```
Source: frameworks/base/core/proto/android/service/sensor_service.proto
```

### 17.12.5 常见调试场景

**问题：传感器事件未传递。**
检查：

1. 传感器是否在 dumpsys 传感器列表中？
2. 是否在“活动传感器”部分？
3. 传感器隐私是否已启用？
4. 应用 UID 是否处于活跃状态（非空闲）？
5. 应用的速率上限是否低于其预期速率？

**问题：传感器导致高电池消耗。**
检查：

1. 在 dumpsys 中查找有活跃传感器连接的后台应用。
2. 检查唤醒锁状态——持续的唤醒锁表明唤醒传感器事件未被确认。
3. 确认在适当位置使用了批处理。

**问题：传感器融合质量差。**
检查：

1. 在 dumpsys 中查看融合状态——陀螺仪速率是否合理？
2. 检查四元数模长是否接近 1.0（应精确为 1.0）。
3. 查看陀螺仪偏置向量——较大的值表明校准存在问题。
4. 确认磁力计未受干扰（靠近强磁体或金属）。

---
## 17.13 传感器事件（Sensor Event）数据结构

### 17.13.1 原生（Native）sensors_event_t

传感器事件的核心 C 结构体是 `sensors_event_t`，定义在硬件头文件中：

```c
typedef struct sensors_event_t {
    int32_t version;     // sizeof(sensors_event_t)
    int32_t sensor;      // sensor handle
    int32_t type;        // sensor type
    int32_t reserved0;
    int64_t timestamp;   // nanoseconds (elapsedRealtimeNano)
    union {
        float data[16];
        sensors_vec_t acceleration;  // TYPE_ACCELEROMETER
        sensors_vec_t magnetic;      // TYPE_MAGNETIC_FIELD
        sensors_vec_t orientation;   // TYPE_ORIENTATION
        sensors_vec_t gyro;          // TYPE_GYROSCOPE
        float temperature;           // TYPE_TEMPERATURE (deprecated)
        float distance;              // TYPE_PROXIMITY
        float light;                 // TYPE_LIGHT
        float pressure;              // TYPE_PRESSURE
        float relative_humidity;     // TYPE_RELATIVE_HUMIDITY
        sensors_meta_data_event_t meta_data;
        dynamic_sensor_meta_event_t dynamic_sensor_meta;
        additional_info_event_t additional_info;
        heart_rate_event_t heart_rate;
        head_tracker_event_t head_tracker;
    };
    uint32_t flags;      // internal flags
    uint32_t reserved1[3];
} sensors_event_t;
```

### 17.13.2 Java SensorEvent

在 Java 端，`SensorEvent` 是一个简单的容器：

```java
public class SensorEvent {
    public float[] values;     // Sensor-specific data
    public Sensor sensor;      // Source sensor
    public int accuracy;       // SensorManager.SENSOR_STATUS_*
    public long timestamp;     // nanoseconds (elapsedRealtimeNano)
}
```

`values` 数组的大小和含义因传感器类型而异。例如，加速度计事件的 `values[0..2]` = (x, y, z) 以 m/s^2 为单位，而旋转矢量事件的 `values[0..4]` = (x, y, z, w, accuracy)。

### 17.13.3 AIDL 事件 Parcelable

HAL 端事件使用带类型的联合体（typed union）以实现类型安全：

```aidl
parcelable Event {
    long timestamp;
    int sensorHandle;
    SensorType sensorType;
    EventPayload payload;
}
```

`EventPayload` 联合体根据 `sensorType` 进行区分，以提供对传感器数据的强类型访问——`Vec3` 用于加速度计，`Vec4` 用于游戏旋转矢量，`Uncal` 用于未校准传感器，`HeadTracker` 用于头部追踪，等等。
## 17.14 传感器 HAL（Sensor HAL）实现指南

### 17.14.1 默认参考实现

AOSP 在以下位置提供了一个参考 HAL 实现：

```
Source: hardware/interfaces/sensors/aidl/default/Sensors.cpp
        hardware/interfaces/sensors/aidl/default/include/sensors-impl/Sensors.h
```

该实现展示了核心模式：

1. **`getSensorsList()`**：返回所有支持传感器的 `SensorInfo`（传感器信息）向量。
2. **`initialize()`**：设置事件（Event）和唤醒锁（Wake Lock）FMQ（快速消息队列），保存回调引用，并启动唤醒锁监控线程。
3. **`activate()`**：启用/禁用各个传感器。
4. **`batch()`**：配置采样率。
5. **`flush()`**：触发 `FLUSH_COMPLETE` 事件。

### 17.14.2 事件写入模式

典型的 HAL 如下向 FMQ 写入事件：

```cpp
// After collecting sensor data:
Event event;
event.sensorHandle = handle;
event.sensorType = SensorType::ACCELEROMETER;
event.timestamp = android::elapsedRealtimeNano();
event.payload.set<EventPayload::Tag::vec3>({x, y, z, status});

// Write to FMQ
if (mEventQueue->write(&event, 1)) {
    mEventQueueFlag->wake(
        ISensors::EVENT_QUEUE_FLAG_BITS_READ_AND_PROCESS);
}
```

### 17.14.3 多 HAL 集成

对于搭载多个供应商芯片组传感器的设备，多 HAL 框架（`HalProxyAidl`）将子 HAL 聚合在一起：

```
Source: hardware/interfaces/sensors/aidl/default/multihal/HalProxyAidl.cpp
```

每个子 HAL 实现一个简化接口，并作为共享库加载。代理负责处理：

- 句柄重映射（确保跨子 HAL 的唯一性）
- 来自多个源的事件合并
- 生命周期管理（子 HAL 的连接/断开）
## 17.15 Android 17 传感器（Android 17 Sensor）变更

Android 17 在上述架构上叠加了两项显著变更：一项 `SensorService` 侧机制，用于停止向*冻结*（frozen）进程投递事件，以及一套上下文枢纽运行时环境（Context Hub Runtime Environment，CHRE）**数据流**（data-flow）设施，允许纳应用（nanoapp）通过共享内存而非离散事件消息推送高吞吐量数据流。这两项变更均受功能标志（feature flag）控制，因此前文描述的旧有路径仍作为后备存在。

### 17.15.1 为冻结客户端挂起事件（Suspending Events for Frozen Clients）

处于后台缓存状态的应用可被框架*冻结*：内核冷冻器（`cgroup freezer`）完全停止调度其线程。已被冻结的应用无法排空其传感器套接字（socket），因此在 Android 17 之前，`SensorService` 会持续填充每个连接的 `BitTube`，直至其发生阻塞，这既浪费了缓冲内存，对于唤醒型传感器，还会一直持有服务的唤醒锁（wake lock）以等待永远无法到达的确认。

Android 17 增加了一条受 `suspend_sensor_event_delivery_on_frozen_pid` 标志控制的显式冻结状态路径：

```cpp
// frameworks/native/services/sensorservice/SensorService.h
// Feature flag: suspend_sensor_event_delivery_on_frozen_pid
// When enabled, SensorService stops writing events into the BitTube of a
// frozen PID and resumes when the PID thaws.
```

当此标志开启时，每个 `SystemSensorManager` 在首次构造时便会向服务注册一个轻量级监听器 Binder 对象：

```java
// frameworks/base/core/java/android/hardware/SystemSensorManager.java
// ... in the constructor
if (mNativeInstance != 0 && nativeRegisterClientListener(mNativeInstance, new ClientListener())) {
    mClientListener = new ClientListener();
}
// ...
static class ClientListener extends ISensorClientListener.Stub { /* empty */ }
```

`ISensorClientListener` 被刻意设计为一个**空接口**（empty interface）——它不定义任何方法。其唯一目的是为 `SensorService` 提供一个代表客户端进程的 Binder 对象，以便服务能够观察该进程的生命周期：

```java
// frameworks/base/core/java/android/hardware/ISensorClientListener.aidl
package android.hardware;

/** Empty interface representing a client that wants to receive
 *  frozen-state change notifications. */
oneway interface ISensorClientListener {
}
```

Java 侧通过 `nativeRegisterClientListener()` 进行对接，该调用会进入 `libsensor` 中的 `SensorManager::registerClientListener()`，并最终抵达 `SensorService::registerClientListener()`：

```cpp
// frameworks/native/libs/sensor/SensorManager.cpp
status_t SensorManager::registerClientListener(
        const sp<ISensorClientListener>& listener) {
    return mSensorManager->registerClientListener(listener);
}

// frameworks/native/services/sensorservice/SensorService.h
status_t registerClientListener(const sp<ISensorClientListener>& listener);
```

对于每个已注册的监听器，`SensorService` 会创建一个 `ClientStateRecipient` 对象，该对象同时是一个 `IBinder::DeathRecipient` 和一个 `IBinder::FrozenStateChangeCallback`，然后通过 `linkToDeath()` 和 `addFrozenStateChangeCallback()` 将其附加：

```cpp
// frameworks/native/services/sensorservice/SensorService.cpp
class ClientStateRecipient : public IBinder::DeathRecipient,
                             public IBinder::FrozenStateChangeCallback {
    // ...
    void binderDied(const wp<IBinder>& who) override;
    void onStateChanged(const wp<IBinder>& who, bool frozen) override;
};
```

当客户端的冻结状态发生变化时，Binder 会调用 `ClientStateRecipient::onStateChanged()`。该接收器在 `mFrozenStateLock` 保护下对状态转换进行防抖（debounce）（否则两个 Binder 线程可能同时观察到未变的值并投递重复消息），然后通过一个 `FrozenStateChangeHandler` 将变化转发至服务的 `Looper`（消息循环）：

```cpp
// frameworks/native/services/sensorservice/SensorService.cpp
void ClientStateRecipient::onStateChanged(...) {
    Mutex::Autolock _l(mFrozenStateLock);
    // debounce: only post if the value actually changed from what we last saw
    if (frozen != mLastKnownFrozen) {
        mLastKnownFrozen = frozen;
        // Post a message to the service's looper
        mHandler->postFrozenStateChange(mUid, mPid, frozen);
    }
}
```

该处理器运行 `onClientFrozenStateChange()`，它会遍历所有活跃连接，并为属于受影响 PID 的每一个 `SensorEventConnection` 切换冻结标志：

```cpp
// frameworks/native/services/sensorservice/SensorService.cpp
void SensorService::onClientFrozenStateChange(uid_t uid, pid_t pid, bool frozen) {
    for (auto& conn : mActiveConnections) {
        if (conn->getPid() == pid) {
            mSensorDevice->setFrozenStateForConnection(conn, frozen);
        }
    }
}
```

`SensorDevice::setFrozenStateForConnection()` 记录此状态，以便设备层在连接冻结期间停止将事件投递至该连接的标识，并在其解冻时恢复：

```cpp
// frameworks/native/services/sensorservice/SensorDevice.cpp
void SensorDevice::setFrozenStateForConnection(
        const sp<SensorEventConnection>& connection, bool frozen) {
    Mutex::Autolock _l(mLock);
    mFrozenConnectionMask.setTo(connection->getConnectionId(), frozen);
    // The HAL will check this mask before delivering events.
}
```

```mermaid
sequenceDiagram
    participant App as Frozen App
    participant SM as SystemSensorManager
    participant SS as SensorService
    participant CS as ClientStateRecipient
    participant HAL as SensorDevice

    Note over App,SM: App registered listener via registerClientListener()
    App->>SM: (frozen by cgroup freezer)
    Binder->>CS: onStateChanged(frozen=true)
    CS->>CS: debounce under mFrozenStateLock
    CS->>SS: post FrozenStateChangeHandler
    SS->>HAL: setFrozenStateForConnection(conn, true)
    Note over HAL: stops delivering events for that connection
    App->>SM: (thawed)
    Binder->>CS: onStateChanged(frozen=false)
    CS->>SS: post FrozenStateChangeHandler
    SS->>HAL: setFrozenStateForConnection(conn, false)
    Note over HAL: resumes event delivery
```

若客户端在注册期间死亡，`binderDied()`（以及 `onClientDied()`）会调用 `unregisterClientListener()`，该方法将移除接收器并解除死亡和冻结状态回调。当标志处于关闭状态时，此路径上的所有入口点均为空操作（这些函数会返回 `INVALID_OPERATION` / `UNKNOWN_TRANSACTION`），因此尚未启用此标志的设备将保持 Android 17 之前的行为。

### 17.15.2 CHRE 数据流：端点间的高吞吐量流式传输（CHRE Data Flows: High-Throughput Streaming Between Endpoints）

上下文枢纽运行时环境（CHRE）在低功耗协处理器（传感器中枢）上运行传感器处理*纳应用*（nanoapp），从而使应用处理器可以保持休眠。一直以来，CHRE 端点通过向对等方发送离散*消息*来移动数据。Android 17 引入了**数据流**：一种专为单一源以最少拷贝向多个接收器（sink）供给数据而构建的共享内存流式传输原语。

```cpp
// system/chre/chre_api/include/chre_api/chre/data_flow.h
struct chreDataFlowDesc {
    uint32_t sourceMessageHubId;
    uint32_t dataFlowId;
};
```

一个数据流由其源的消息中枢 ID 加上一个数据流 ID 唯一标识。源纳应用创建数据流并将数据元素压入其中；接收器纳应用（或其他中枢上的端点，或应用处理器上的端点）建立连接，从同一块后备内存中读出元素，并将其释放。由于数据负载存在于共享内存区域，因此数据不会在每一跳（hop）之间被拷贝——只有小量的索引和元数据更新会越过边界。

```mermaid
graph LR
    subgraph Source Nanoapp
        S[Source Endpoint]
    end
    subgraph Shared Data Region
        B[Ring Buffer<br/>metadata + payloads]
    end
    subgraph Sink 1
        A1[Sink Endpoint<br/>policy: OPPORTUNISTIC]
    end
    subgraph Sink 2
        A2[Sink Endpoint<br/>policy: STREAMING]
    end
    S -- pushes elements --> B
    B -- read & release --> A1
    B -- read & release --> A2
```

每个接收器都配置一个**策略**，该策略控制其何时被唤醒，这对功耗敏感的批处理传感器流至关重要。`chreDataFlowSinkPolicy` 将一个*新数据告警策略*与一个*覆盖策略*相结合：

```c
struct chreDataFlowSinkPolicy {
    enum AlertPolicy {
        NEVER = 0,
        OPPORTUNISTIC = 1,
        HIGH_WATER_MARK = 2,
        PERIODIC = 3,
        STREAMING = 4,
    } alertPolicy;
    uint32_t alertParam;  // watermark level or period (ms)
    bool allowOverwrite;  // true if source may overwrite unread data
};
```

| 告警策略（Alert policy） | 值（Value） | 接收器收到告警的条件（When the sink is alerted） |
|--------------|-------|--------------------------|
| `NEVER` | 0 | 从不；接收器自行轮询数据流 |
| `OPPORTUNISTIC` | 1 | 当系统认为唤醒代价较低时（使用低位水位线） |
| `HIGH_WATER_MARK` | 2 | 当数据流达到配置的高位水位线时 |
| `PERIODIC` | 3 | 按照配置的周期（单位毫秒） |
| `STREAMING` | 4 | 每次写入时（平台可能会合并或节流） |

覆盖策略可以是 `ALLOWED`（允许源覆盖接收器尚未读取的数据）或 `DISALLOWED`（源将阻塞，而非丢弃未读数据）。二者结合使得一个高速率的加速度计数据源可以，例如，从一个缓冲区同时供给一个以伺机方式（opportunistically）唤醒的手势接收器和一个流式（streaming）日志接收器，各自按自己的节拍消费数据。

在框架侧，上下文中枢 HAL（Context Hub HAL）在其 AIDL 版本 5 中获得了共享内存的基础设施。一个 `SharedDataRegion` 可打包片段描述了一块共享内存（一个可映射的文件描述符、大小以及所需的 Android 权限），该内存区域为一条或多条数据流提供后备；要求厂商使用 `/system/chre/data_flow:contexthub_data_flow` 库，而不是手动编写对该布局的访问逻辑：

```cpp
// hardware/interfaces/contexthub/aidl/android/hardware/contexthub/SharedDataRegion.aidl
@JavaDerive(equals=true, toString=true) @VintfStability
parcelable SharedDataRegion {
    /** Shared memory region: a file descriptor that can be mapped. */
    ParcelFileDescriptor fd;
    /** Size of the region in bytes. */
    long size;
    /** Permission flags (READ/WRITE/NONE) required to map the region. */
    int androidPermissions;
}
```

该共享区域被布局为一组 `@FixedSize` 结构体，以便 32 位和 64 位核心——以及基于不同库版本构建的端点——都能够解释同样的字节内容。所有引用都是相对于区域基地址的字节偏移量，而绝不用裸指针：

```mermaid
classDiagram
    direction LR
    class DataFlowRegionHeader {
        +uint32_t magic
        +uint32_t version
        +uint32_t totalSize
        +uint32_t sourceCount
        +uint32_t sinkCount
    }
    class DataFlowSourceMetadata {
        +uint32_t writeIndex
        +uint32_t sourceFlags
        +uint32_t sourceFlagsCount
        +uint32_t padding
    }
    class DataFlowSinkMetadata {
        +uint32_t readIndex
        +uint32_t sinkFlags
        +uint32_t sinkFlagsCount
        +uint32_t padding
    }
    class DataFlowPayloadRing {
        +uint8_t data[]
    }
    DataFlowRegionHeader --> DataFlowSourceMetadata : offsetSourceMeta[]
    DataFlowRegionHeader --> DataFlowSinkMetadata : offsetSinkMeta[]
    DataFlowSourceMetadata --> DataFlowPayloadRing
    DataFlowSinkMetadata --> DataFlowPayloadRing
```

数据源在 `DataFlowSourceMetadata` 中推进一个原子（atomic） `writeIndex`；每个接收器在各自的 `DataFlowSinkMetadata` 中推进其原子 `readIndex`，两者之间的差值即表示接收器的滞后程度。一对分离的 `sourceFlags`/`sinkFlags`（各自为一个 16 位值加上一个计数器）模拟了一个由数据源设置的单一标志，接收器能够以原子方式将其“清除”，即使在真正的读取-修改-写入操作无法保证一致性的跨核心场景下也是如此；数据源使用该标志来指示异常状态，如 `BLOCKING`、`OVERWRITE`、`FINISHED` 和 `DISCONNECTED`。当数据源覆盖了一个缓慢的接收器时，一个 `DataFlowAlertFds` 记录将携带用于通知受影响端点的唤醒和非唤醒文件描述符。

CHRE 的 `DataFlowManager`（仅在定义了 `CHRE_DATA_FLOW_SUPPORT_ENABLED` 时构建）在协处理器上掌管这些状态：它按需分配内存块、构建消费者策略，并通过消息路由器路由告警。数据流是为向纳应用及主机以比按消息传输路径少得多的唤醒次数和拷贝量流式传输传感器批次数据的基础组件，它们与 `SensorService` 用于标准应用传感器 API 的 `ISensors` FMQ 路径并存，而非替代后者。

---
## 17.16 动手实践——传感器实战练习

### 17.16.1 列出设备上的所有传感器

```shell
adb shell dumpsys sensorservice
```

这会转储以下信息：

- 完整传感器列表（名称、句柄、类型、量程、分辨率、功耗、FIFO）
- 融合状态（9 轴、无磁力计模式、无陀螺仪模式）
- 每个传感器最近的事件
- 活跃传感器及其连接
- 运行模式与隐私状态
- 最近的注册历史

### 17.16.2 实时监控传感器事件

直接使用 `sensorservice`：

```shell
# List all sensors
adb shell dumpsys sensorservice

# Watch accelerometer events (requires root or debug build)
adb shell sensorservice_test -s accelerometer
```

或使用一个简易应用：

```java
// Minimal sensor monitor
SensorManager sm = (SensorManager) getSystemService(SENSOR_SERVICE);
for (Sensor s : sm.getSensorList(Sensor.TYPE_ALL)) {
    Log.i("Sensors", String.format("%-40s type=%2d range=%.1f power=%.2f mA",
            s.getName(), s.getType(), s.getMaximumRange(), s.getPower()));
}

Sensor accel = sm.getDefaultSensor(Sensor.TYPE_ACCELEROMETER);
sm.registerListener(new SensorEventListener() {
    @Override
    public void onSensorChanged(SensorEvent event) {
        Log.i("Accel", String.format("x=%.3f y=%.3f z=%.3f",
                event.values[0], event.values[1], event.values[2]));
    }
    @Override
    public void onAccuracyChanged(Sensor sensor, int accuracy) {}
}, accel, SensorManager.SENSOR_DELAY_GAME);
```

### 17.16.3 检查批处理（Batching）行为

```java
// Request 100 Hz with 10-second batching
Sensor accel = sm.getDefaultSensor(Sensor.TYPE_ACCELEROMETER);
sm.registerListener(listener, accel,
        10_000,       // 10 ms = 100 Hz
        10_000_000);  // 10 second max latency

// Force flush of batched events
sm.flush(listener);
// onFlushCompleted() will be called after all batched events are delivered
```

### 17.16.4 使用直接通道（Direct Channel）

```java
// Create shared memory
MemoryFile memFile = new MemoryFile("sensor_direct", 4096);
SensorDirectChannel channel = sm.createDirectChannel(memFile);

// Configure accelerometer at RATE_FAST (~200 Hz)
Sensor accel = sm.getDefaultSensor(Sensor.TYPE_ACCELEROMETER);
int reportToken = channel.configure(accel, SensorDirectChannel.RATE_FAST);

// Read events from shared memory (poll atomic counter at offset 0x0C)
// Each event is 104 bytes
ByteBuffer buffer = memFile.getInputStream()...;
// Parse events using the direct report format

// Stop and close
channel.configure(accel, SensorDirectChannel.RATE_STOP);
channel.close();
```

### 17.16.5 注入测试数据

```shell
# Enable data injection mode
adb shell dumpsys sensorservice data_injection com.example.test

# From a test app with matching package name:
# Use SensorManager.injectSensorData() to inject events
```

```java
// In test code (requires DATA_INJECTION permission)
sm.registerListener(listener, accel, SensorManager.SENSOR_DELAY_FASTEST);

SensorEvent fakeEvent = ... ; // construct with desired values
sm.injectSensorData(accel, fakeEvent.values, fakeEvent.accuracy,
        fakeEvent.timestamp);
```

### 17.16.6 追踪传感器性能

```shell
# Enable sensor atrace category
adb shell atrace --async_start -c sensors

# ... exercise sensors ...

adb shell atrace --async_stop -o /data/local/tmp/sensors.trace
adb pull /data/local/tmp/sensors.trace
# Open in Perfetto UI: ui.perfetto.dev
```

### 17.16.7 监控功耗影响

```shell
# Battery historian can show wake lock durations
adb shell dumpsys batterystats --reset
# Exercise sensors for a period
adb bugreport > bugreport.zip
# Upload to Battery Historian: bathist.cs.android.com
```

查看哪些传感器处于活跃状态及其功耗：

```shell
adb shell dumpsys sensorservice | grep "Active sensors"
```

### 17.16.8 检查传感器融合（Fusion）状态

```shell
adb shell dumpsys sensorservice | grep -A5 "Fusion States"
```

对于每种融合模式，该命令会显示：

- 是否已启用
- 活跃客户端数量
- 估算的陀螺仪速率
- 当前姿态四元数（x, y, z, w）及其模长
- 估算的陀螺仪偏置向量

### 17.16.9 测试动态传感器

如果你有一个蓝牙传感器（例如，支持头部追踪的耳机）：

```java
sm.registerDynamicSensorCallback(new DynamicSensorCallback() {
    @Override
    public void onDynamicSensorConnected(Sensor sensor) {
        Log.i("Dynamic", "Connected: " + sensor.getName() +
                " type=" + sensor.getType());
        if (sensor.getType() == Sensor.TYPE_HEAD_TRACKER) {
            sm.registerListener(htListener, sensor,
                    SensorManager.SENSOR_DELAY_FASTEST);
        }
    }
});
```

### 17.16.10 深入源码探索

以下是在 AOSP 源码树中进一步阅读的路线图：

| 领域 | 路径 |
|------|------|
| SensorService 主体 | `frameworks/native/services/sensorservice/SensorService.cpp` |
| 传感器融合核心 | `frameworks/native/services/sensorservice/Fusion.cpp` |
| 虚拟传感器 | `frameworks/native/services/sensorservice/RotationVectorSensor.cpp`、`GravitySensor.cpp` 等 |
| 传感器 HAL AIDL | `hardware/interfaces/sensors/aidl/android/hardware/sensors/` |
| 默认 HAL 实现 | `hardware/interfaces/sensors/aidl/default/Sensors.cpp` |
| 多 HAL | `hardware/interfaces/sensors/aidl/default/multihal/` |
| Java SensorManager | `frameworks/base/core/java/android/hardware/SensorManager.java` |
| SystemSensorManager | `frameworks/base/core/java/android/hardware/SystemSensorManager.java` |
| 传感器 JNI | `frameworks/base/core/jni/android_hardware_SensorManager.cpp` |
| CTS 测试 | `cts/tests/sensor/src/android/hardware/cts/` |
| VTS 测试 | `hardware/interfaces/sensors/aidl/vts/` |

---
## 概述

Android 传感器框架（Android sensor framework）是一个分层的流水线，旨在同时确保正确性和效率：

1. **硬件抽象层（HAL）**（`ISensors` AIDL 接口）是供应商提供的与硬件交互的接口。它利用快速消息队列（Fast Message Queues）实现零拷贝事件传输，并支持批处理（batching）、直接通道（direct channels）、动态传感器（dynamic sensors）和数据注入（data injection）等功能。

2. **`SensorService`** 是负责管理所有传感器连接生命周期的原生系统服务。它专用的 `SCHED_FIFO` 轮询线程从 HAL 读取事件，将其送入传感器融合（sensor fusion）处理，再分发到每个客户端的 `BitTube` 套接字。该服务会强制执行频率上限（rate capping）、传感器隐私、基于 UID 的访问控制以及唤醒锁（wake lock）管理。

3. **传感器融合（SensorFusion）** 实现了三种模式（9轴、无磁、无陀螺）的扩展卡尔曼滤波器（Extended Kalman Filter），以便从原始的加速度计、陀螺仪（gyroscope）和磁力计（magnetometer）数据生成虚拟传感器，如旋转向量（rotation vector）、重力（gravity）和线性加速度（linear acceleration）。

4. **Java API**（`SensorManager`）为应用层提供了传感器发现、注册、批处理配置、触发传感器（trigger sensors）、直接通道以及动态传感器回调（dynamic sensor callbacks）的接口。

5. **电源管理（power management）** 贯穿整个技术栈：批处理可减少应用处理器（AP）的唤醒次数，唤醒锁协议（wake-lock protocols）确保在挂起期间不丢失事件，而 UID 策略则会对后台应用进行限制。

6. **头部追踪（head tracking）**（`HEAD_TRACKER`）通过蓝牙动态传感器实现耳机的空间音频（spatial audio），为音频空间化器（Spatializer）提供数据。

7. **Android 17** 新增了冻结客户端路径（frozen-client path），使得 `SensorService` 能够停止向框架已冻结的进程发送事件流（这些进程通过空的 `ISensorClientListener` Binder 及 Binder 冻结状态回调注册），同时引入了 CHRE（Context Hub Runtime Environment）**数据流（data flows）**——一种共享内存流式原语，能以最少的拷贝次数和按接收端（per-sink）制定的唤醒策略，在纳应用（nanoapps）与主机之间传输高吞吐量的传感器数据。

贯穿始终的关键设计原则是，传感器数据沿着一条经过良好审计的单一路径流动——从硬件到 HAL，经 `SensorService`，最终到达应用——并在服务层强制执行电源策略和访问控制。