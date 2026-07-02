# 第 37 章：蓝牙

蓝牙是 AOSP 中功能最丰富的子系统之一，涵盖经典蓝牙（BR/EDR）、低功耗蓝牙（BLE）、数十种配置文件（Profile）、完整的原生 HCI 协议栈，以及与音频和电话框架的深度集成。Android 的蓝牙实现主要位于 `packages/modules/Bluetooth/` 中，以可更新的 APEX 模块（`com.android.bt`）形式交付。本章将从 Java 框架 API 逐层向下，贯穿原生 Gabeldorsche/Fluoride 协议栈，直至与控制器固件通信的 AIDL HAL 层。
## 37.1 蓝牙架构

### 37.1.1 高层概述

Android 的蓝牙协议栈按垂直分层组织。顶层的应用使用公共 SDK 类；这些类通过 AIDL 绑定调用委托给特权系统服务；该服务驱动原生 C++/Rust 协议栈，该协议栈通过供应商 HAL 与硬件进行 HCI 通信。

```mermaid
graph TB
    subgraph "Application Layer"
        APP["Third-Party App"]
    end

    subgraph "Framework API Layer"
        BM["BluetoothManager"]
        BA["BluetoothAdapter"]
        BD["BluetoothDevice"]
        PROF["Profile Proxies<br/>(BluetoothA2dp, BluetoothHeadset,<br/>BluetoothGatt, ...)"]
    end

    subgraph "System Service Layer (Bluetooth APEX)"
        BMS["BluetoothManagerService<br/>(BluetoothService.kt)"]
        AS["AdapterService"]
        PS["Profile Services<br/>(A2dpService, HeadsetService,<br/>GattService, ...)"]
    end

    subgraph "Native Stack Layer"
        BTIF["BTIF (Bluetooth Interface)"]
        BTA["BTA (Bluetooth Application)"]
        STACK["Stack Core<br/>(L2CAP, SDP, SMP, GATT,<br/>AVDTP, AVRCP, RFCOMM)"]
        GD["Gabeldorsche (GD) Modules<br/>(HCI, ACL, Advertising,<br/>Scanning, Storage)"]
    end

    subgraph "HAL Layer"
        HAL["IBluetoothHci (AIDL HAL)"]
    end

    subgraph "Hardware"
        CTRL["Bluetooth Controller<br/>(Firmware)"]
    end

    APP --> BM
    BM --> BA
    BA --> BD
    BA --> PROF
    PROF --> BMS
    BMS --> AS
    AS --> PS
    PS --> BTIF
    BTIF --> BTA
    BTA --> STACK
    STACK --> GD
    GD --> HAL
    HAL --> CTRL
```

### 37.1.2 BluetoothManager

`BluetoothManager` 是供应用使用的系统服务入口点。它被注解为 `@SystemService(Context.BLUETOOTH_SERVICE)`，并通过 `Context.getSystemService()` 获取。

来源：`packages/modules/Bluetooth/framework/java/android/bluetooth/BluetoothManager.java`

```java
@SystemService(Context.BLUETOOTH_SERVICE)
@RequiresFeature(PackageManager.FEATURE_BLUETOOTH)
public final class BluetoothManager {
    private final BluetoothAdapter mAdapter;
    private final Context mContext;

    /** @hide */
    public BluetoothManager(Context context) {
        mContext = context.createDeviceContext(Context.DEVICE_ID_DEFAULT);
        mAdapter = BluetoothAdapter.createAdapter(mContext);
    }

    @RequiresNoPermission
    public BluetoothAdapter getAdapter() {
        return mAdapter;
    }
    // ...
}
```

`BluetoothManager` 提供三个主要能力：

1. **适配器访问** —— `getAdapter()` 返回本地蓝牙控制器的单例 `BluetoothAdapter`。
2. **GATT 连接状态** —— `getConnectionState()` 和 `getConnectedDevices()` 报告 BLE GATT 连接状态。
3. **GATT 服务器创建** —— `openGattServer()` 实例化一个 `BluetoothGattServer`，用于托管本地服务。

### 37.1.3 BluetoothAdapter

`BluetoothAdapter`（5500+ 行）是所有蓝牙操作的核心 API 类。它代表本地蓝牙无线电，是发现、配对、配置文件连接和 BLE 操作的起点。

来源：`packages/modules/Bluetooth/framework/java/android/bluetooth/BluetoothAdapter.java`

关键状态常量定义了适配器生命周期：

```java
public static final int STATE_OFF = 10;
public static final int STATE_TURNING_ON = 11;
public static final int STATE_ON = 12;
public static final int STATE_TURNING_OFF = 13;
public static final int STATE_BLE_TURNING_ON = 14;   // @hide
public static final int STATE_BLE_ON = 15;            // @SystemApi
public static final int STATE_BLE_TURNING_OFF = 16;   // @hide
```

适配器状态机有两个级别的「开启」：`STATE_BLE_ON` 仅启用 BLE 子系统（广播、扫描），而 `STATE_ON` 额外激活经典 BR/EDR 传输层和所有配置文件。

```mermaid
stateDiagram-v2
    [*] --> STATE_OFF
    STATE_OFF --> STATE_BLE_TURNING_ON : enable
    STATE_BLE_TURNING_ON --> STATE_BLE_ON : BLE ready
    STATE_BLE_ON --> STATE_TURNING_ON : profile startup
    STATE_TURNING_ON --> STATE_ON : all profiles ready
    STATE_ON --> STATE_TURNING_OFF : disable
    STATE_TURNING_OFF --> STATE_BLE_ON : profiles stopped
    STATE_BLE_ON --> STATE_BLE_TURNING_OFF : BLE shutdown
    STATE_BLE_TURNING_OFF --> STATE_OFF : complete
```

`BluetoothAdapter` 的关键方法：

| 方法 | 用途 |
|--------|---------|
| `enable()` / `disable()` | 开启/关闭蓝牙（需要 `BLUETOOTH_CONNECT` 权限） |
| `startDiscovery()` | 开始扫描附近的 BR/EDR 设备 |
| `getBondedDevices()` | 返回已配对设备的集合 |
| `getBluetoothLeScanner()` | 获取 BLE 扫描器 |
| `getBluetoothLeAdvertiser()` | 获取 BLE 广播器 |
| `listenUsingRfcommWithServiceRecord()` | 创建 RFCOMM 服务器套接字 |
| `listenUsingL2capChannel()` | 创建 L2CAP CoC 服务器套接字 |
| `getProfileProxy()` | 绑定到配置文件服务（A2DP、HFP 等） |
| `getRemoteDevice()` | 根据 MAC 地址创建 `BluetoothDevice` |
| `nameForState()` | 将状态整数值转换为人类可读的字符串 |

### 37.1.4 BluetoothManagerService 和 BluetoothService

在系统服务器端，`BluetoothService`（Kotlin）启动蓝牙子系统。它是一个 `SystemService`，创建处理线程、构造 `BluetoothSupervisor`，并发布绑定服务。

来源：`packages/modules/Bluetooth/service/src/BluetoothService.kt`

```kotlin
class BluetoothService(context: Context) : SystemService(context) {
    private val looper = HandlerThread("BluetoothSystemServer").apply { start() }.looper

    private var supervisor: BluetoothSupervisor

    init {
        val bluetoothComponent = BluetoothComponent(context)
        supervisor =
            if (Flags.systemServerMigrateBmsToKotlin()) {
                BluetoothSupervisorNew(context, looper, bluetoothComponent)
            } else {
                BluetoothSupervisorLegacy(context, looper, bluetoothComponent)
            }
        // ...
    }

    override fun onStart() {
        publishBinderService(SERVICE_NAME, ServerBinder(looper, supervisor.api, context))
    }
}
```

在 Kotlin 迁移落地期间，一个功能标记（`Flags.systemServerMigrateBmsToKotlin()`，aconfig `system_server_migrate_bms_to_kotlin`）在新建与旧版监督者实现之间进行选择。`BluetoothComponent` 持有解析后的蓝牙应用包/组件名称并验证设备配置；用户限制处理位于独立的 `BluetoothRestriction` 类中，与其一起初始化。

`BluetoothManagerService` 是处理繁重工作的 Java 类：绑定到 `AdapterService`、管理启用/禁用状态转换、崩溃恢复（最多 6 次重试）、飞行模式集成和用户切换。

来源：`packages/modules/Bluetooth/service/src/com/android/server/bluetooth/BluetoothManagerService.java`

`BluetoothManagerService` 的关键设计特性：

- **崩溃恢复**：在 `mCrashTimestamps` 中记录崩溃时间戳，最多重启服务 `MAX_ERROR_RESTART_RETRIES`（6）次，退避策略为 `SERVICE_RESTART_DELAY`（`Duration.ofMillis(400)`）乘以重试计数。
- **状态管理**：使用 `BluetoothAdapterState`（基于 Kotlin 流）跟踪并等待适配器状态转换，支持超时。
- **处理消息**：所有状态转换通过 `BluetoothHandler` 消息串行化，如 `MESSAGE_BLUETOOTH_SERVICE_CONNECTED`、`MESSAGE_BLUETOOTH_STATE_CHANGE`、`MESSAGE_TIMEOUT_BIND`。
- **飞行模式**：与 `AirplaneModeListener` 和 `SatelliteModeListener` 集成以管理无线电状态。

来源：`packages/modules/Bluetooth/service/src/AdapterState.kt`

```kotlin
class BluetoothAdapterState {
    private val _uiState = MutableSharedFlow<Int>(1)

    init { set(State.OFF) }

    fun set(s: Int) = runBlocking {
        _uiState.emit(s)
        if (!disableCacheForTesting) {
            IpcDataCache.invalidateCache(IPC_CACHE_MODULE_SYSTEM, GET_SYSTEM_STATE_API)
        }
    }

    fun get(): Int = _uiState.replayCache.get(0)

    suspend fun waitForState(timeout: Duration, vararg states: Int): Boolean =
        withTimeoutOrNull(timeout) {
            _uiState.filter { states.contains(it) }.first()
        } != null
}
```

### 37.1.5 AdapterService

`AdapterService` 是运行在蓝牙 APK（`com.android.bluetooth`）内部的 Android `Service`。它是 Java 世界与原生 C++ 协议栈之间的桥梁。每个配置文件服务都向它注册，它管理蓝牙协议栈的整体生命周期。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/btservice/AdapterService.java`

`AdapterService` 导入并协调所有配置文件服务：

```java
import com.android.bluetooth.a2dp.A2dpService;
import com.android.bluetooth.a2dpsink.A2dpSinkService;
import com.android.bluetooth.avrcp.AvrcpTargetService;
import com.android.bluetooth.avrcpcontroller.AvrcpControllerService;
import com.android.bluetooth.bas.BatteryService;
import com.android.bluetooth.bass_client.BassClientService;
import com.android.bluetooth.csip.CsipSetCoordinatorService;
import com.android.bluetooth.gatt.GattService;
import com.android.bluetooth.hap.HapClientService;
import com.android.bluetooth.hearingaid.HearingAidService;
import com.android.bluetooth.hfp.HeadsetService;
import com.android.bluetooth.hfpclient.HeadsetClientService;
import com.android.bluetooth.hid.HidDeviceService;
import com.android.bluetooth.hid.HidHostService;
// ... and more
```

### 37.1.6 蓝牙 APEX 模块

自 Android 12 起，蓝牙协议栈以 APEX 容器（`com.android.bt`）的形式作为可更新的主线模块发布。这使得 Google 能够通过 Google Play 系统更新推送蓝牙安全补丁和功能更新，而无需完整的 OTA 更新。

目录：`packages/modules/Bluetooth/apex/`

APEX 捆绑了以下内容：

- 框架 JAR（`android.bluetooth` 包）
- 蓝牙 APK（`com.android.bluetooth`）
- 原生共享库（C++/Rust 协议栈）
- 配置文件（`bt_did.conf` 等）
- 系统服务（`BluetoothService`）

### 37.1.7 权限模型

Android 12+ 引入了细粒度的蓝牙权限，以取代传统的 `BLUETOOTH` 和 `BLUETOOTH_ADMIN` 权限：

| 权限 | 用途 |
|------------|---------|
| `BLUETOOTH_CONNECT` | 连接已配对设备，访问设备信息 |
| `BLUETOOTH_SCAN` | 发现附近设备（可能推导出位置） |
| `BLUETOOTH_ADVERTISE` | 使设备对其他设备可见 |
| `BLUETOOTH_PRIVILEGED` | 仅系统可用的特权操作 |

框架 API 类使用自定义注解来强制执行这些权限：

```java
@RequiresBluetoothConnectPermission
@RequiresPermission(BLUETOOTH_CONNECT)
public Set<BluetoothDevice> getBondedDevices() { ... }
```

---
## 37.2 蓝牙栈（Bluetooth Stack）

### 37.2.1 栈的演进：从 Fluoride 到 Gabeldorsche

Android 的原生蓝牙栈（Bluetooth native stack）经历了重大的架构演进：

**Fluoride**（Android 13 之前）是原始的 C++ 蓝牙栈，由 Broadcom 的 BlueDroid 演化而来。它采用单体设计，各层紧密耦合，并依赖全局状态。

**Gabeldorsche**（GD）是现代的替代方案，采用模块化架构设计。GD 模块从底层向上逐步替换 Fluoride 组件（先替换 HCI 层，然后是 ACL 管理，最后是配置文件（profiles））。

```mermaid
graph LR
    subgraph "Modern Stack (Gabeldorsche)"
        GD_HAL["GD hal/"]
        GD_HCI["GD hci/"]
        GD_STORAGE["GD storage/"]
        GD_CRYPTO["GD crypto_toolbox/"]
        GD_OS["GD os/"]
        GD_METRICS["GD metrics/"]
    end

    subgraph "Legacy Stack (Fluoride)"
        F_BTA["bta/ (BT Application)"]
        F_STACK["stack/ (Core Protocols)"]
        F_BTIF["btif/ (BT Interface)"]
        F_MAIN["main/ (Shim Layer)"]
    end

    GD_HAL --> GD_HCI
    GD_HCI --> F_MAIN
    F_MAIN --> F_BTA
    F_BTA --> F_STACK
    F_BTIF --> F_BTA
```

位于 `main/shim/` 中的薄层（shim layer）提供了桥梁，使得 Fluoride 代码可以调用已迁移到 GD 模块的功能。

### 37.2.2 源码树布局

原生蓝牙栈位于 `packages/modules/Bluetooth/system/`：

```
system/
  gd/           # Gabeldorsche -- the modern modular stack
    hal/         # HAL abstraction (AIDL/HIDL backends)
    hci/         # HCI layer, controller, ACL manager
    storage/     # Persistent device database
    crypto_toolbox/  # Cryptographic primitives
    os/          # OS abstraction (handler, alarm, etc.)
    metrics/     # Bluetooth metrics collection
    packet/      # Packet serialization framework
  btif/          # Bluetooth Interface -- JNI bridge
    src/         # btif_core.cc, btif_dm.cc, btif_av.cc, ...
    avrcp/       # AVRCP target implementation
  bta/           # Bluetooth Application layer
    av/          # A2DP/AVRCP application layer
    dm/          # Device management
    gatt/        # GATT client/server application layer
    hf_client/   # HFP client
    hfp/         # HFP audio gateway
    hh/          # HID host
    hd/          # HID device
    le_audio/    # LE Audio
    pan/         # PAN profile
    sdp/         # Service Discovery Protocol
    sys/         # System manager
  stack/         # Core protocol implementations
    a2dp/        # A2DP codec handling
    acl/         # ACL connection management
    avct/        # AVCTP (AV Control Transport)
    avdt/        # AVDTP (AV Distribution Transport)
    avrc/        # AVRCP protocol
    bnep/        # Bluetooth Network Encapsulation Protocol
    btm/         # Bluetooth Manager (classic security)
    btu/         # Bluetooth Upper layer
    gatt/        # GATT protocol
    hid/         # HID protocol
    l2cap/       # L2CAP protocol
    pan/         # PAN protocol
    rfcomm/      # RFCOMM serial protocol
    sdp/         # SDP protocol
    smp/         # Security Manager Protocol (BLE)
    srvc/        # GATT-based services (DIS, etc.)
  audio_hal_interface/  # Audio HAL integration
    aidl/        # AIDL audio HAL client
  rust/          # Rust components
    src/         # bluetooth_rs crate: le_audio (ISO + periodic-advertising sync), pdl, types modules
    private_gatt/ # Rust GATT server (shares ATT channel with C++ via arbiter)
    macros/      # Procedural-macro support
  main/          # Stack initialization and shim layer
    shim/        # GD-to-Fluoride shim
  include/       # Public headers
  osi/           # OS Interface abstraction
  common/        # Common utilities
```

### 37.2.3 Gabeldorsche (GD) 模块详情

位于 `system/gd/` 中的 GD 模块采用一致的设计模式：每个模块定义抽象接口，并为 Android（生产环境）和主机（测试环境）提供独立的实现。

#### GD HAL 模块

HAL 模块抽象了栈与控制器之间的传输层。它支持两种后端：AIDL（现代）和 HIDL（旧式）。

源文件：`packages/modules/Bluetooth/system/gd/hal/hci_backend.h`

```cpp
namespace bluetooth::hal {

class HciBackend {
public:
  static std::shared_ptr<HciBackend> CreateAidl();
  static std::shared_ptr<HciBackend> CreateAidl(const std::string& hci_instance_name);
  static std::shared_ptr<HciBackend> CreateHidl(::bluetooth::os::Handler*);

  virtual ~HciBackend() = default;
  virtual void initialize(std::shared_ptr<HciBackendCallbacks>) = 0;
  virtual void sendHciCommand(const std::vector<uint8_t>&) = 0;
  virtual void sendAclData(const std::vector<uint8_t>&) = 0;
  virtual void sendScoData(const std::vector<uint8_t>&) = 0;
  virtual void sendIsoData(const std::vector<uint8_t>&) = 0;
};

}  // namespace bluetooth::hal
```

`HciHal` 类（定义于 `hci_hal.h`）封装了后端，并提供了栈其余部分所使用的接口：

源文件：`packages/modules/Bluetooth/system/gd/hal/hci_hal.h`

```cpp
class HciHal {
public:
  virtual void registerIncomingPacketCallback(HciHalCallbacks* callback) = 0;
  virtual void unregisterIncomingPacketCallback() = 0;
  virtual void sendHciCommand(HciPacket command) = 0;
  virtual void sendAclData(HciPacket data) = 0;
  virtual void sendScoData(HciPacket data) = 0;
  virtual void sendIsoData(HciPacket data) = 0;
};
```

回调接口与 HAL 镜像对应：

```cpp
class HciHalCallbacks {
public:
  virtual void hciEventReceived(HciPacket event) = 0;
  virtual void aclDataReceived(HciPacket data) = 0;
  virtual void scoDataReceived(HciPacket data) = 0;
  virtual void isoDataReceived(HciPacket data) = 0;
  virtual void controllerNeedsReset() {}
};
```

#### GD HCI 模块

HCI 模块负责控制器初始化、特性发现，并为各种 HCI 子系统提供管理器。

源文件：`packages/modules/Bluetooth/system/gd/hci/controller_impl.h`

`ControllerImpl` 通过 HCI 命令查询控制器的能力，并将其以布尔特性标志（boolean feature flags）的形式暴露：

```cpp
class ControllerImpl : public Controller {
public:
  // Classic capabilities
  virtual bool SupportsSimplePairing() const override;
  virtual bool SupportsSecureConnections() const override;
  virtual bool SupportsRoleSwitch() const override;
  virtual bool SupportsSco() const override;

  // BLE capabilities
  virtual bool SupportsBle() const override;
  virtual bool SupportsBleExtendedAdvertising() const override;
  virtual bool SupportsBlePeriodicAdvertising() const override;
  virtual bool SupportsBle2mPhy() const override;
  virtual bool SupportsBleCodedPhy() const override;
  virtual bool SupportsBlePrivacy() const override;
  virtual bool SupportsBleConnectedIsochronousStreamCentral() const override;
  virtual bool SupportsBleIsochronousBroadcaster() const override;
  virtual bool SupportsBleChannelSounding() const override;

  // Buffer information
  virtual uint16_t GetAclPacketLength() const override;
  virtual uint16_t GetNumAclPacketBuffers() const override;
  virtual LeBufferSize GetLeBufferSize() const override;
  virtual LeBufferSize GetControllerIsoBufferSize() const override;
};
```

低功耗事件掩码（LE event masks）按版本控制，以避免设置不支持的位：

```cpp
static constexpr uint64_t kLeEventMask53 = 0x00000007ffffffff;  // BT 5.3
static constexpr uint64_t kLeEventMask52 = 0x00000003ffffffff;  // BT 5.2
static constexpr uint64_t kLeEventMask51 = 0x0000000000ffffff;  // BT 5.1
static constexpr uint64_t kLeEventMask50 = 0x00000000000fffff;  // BT 5.0
```

GD HCI 模块还提供了专门的管理器：

| 管理器 | 源文件 | 用途 |
|--------|--------|------|
| `LeAdvertisingManagerImpl` | `hci/le_advertising_manager_impl.h` | BLE 广播集管理 |
| `LeScanningManagerImpl` | `hci/le_scanning_manager_impl.h` | 带滤波器的 BLE 扫描管理 |
| `AclManagerClassicImpl` | `hci/acl_manager/acl_manager_classic_impl.h` | 经典 ACL 连接 |
| `AclManagerLeImpl` | `hci/acl_manager/acl_manager_le_impl.h` | BLE ACL 连接 |
| `LeAddressManager` | `hci/le_address_manager.h` | RPA 轮换和地址管理 |
| `DistanceMeasurementManagerImpl` | `hci/distance_measurement_manager_impl.h` | 信道探测/测距 |

#### GD 存储模块

存储模块持久化绑定信息、设备属性和适配器配置。它使用存储在磁盘上的配置文件格式（INI 风格）。

源文件：`packages/modules/Bluetooth/system/gd/storage/storage_module.h`

存储键被定义为预处理器宏：

源文件：`packages/modules/Bluetooth/system/gd/storage/config_keys.h`

```cpp
#define BTIF_STORAGE_SECTION_ADAPTER "Adapter"
#define BTIF_STORAGE_KEY_ADDR_TYPE "AddrType"
#define BTIF_STORAGE_KEY_ADDRESS "Address"
#define BTIF_STORAGE_KEY_ALIAS "Aliase"
#define BTIF_STORAGE_KEY_DEV_CLASS "DevClass"
#define BTIF_STORAGE_KEY_DEV_TYPE "DevType"
#define BTIF_STORAGE_KEY_HFP_VERSION "HfpVersion"
#define BTIF_STORAGE_KEY_GATT_CLIENT_DB_HASH "GattClientDatabaseHash"
// ... many more
```

### 37.2.4 Rust 组件

Android 正逐渐将 Rust 引入蓝牙栈以提高内存安全性，Android 17 重新组织了这些组件。位于 `packages/modules/Bluetooth/system/rust/` 下的 Rust 源码树现在包含三个部分：

```
rust/
  src/          # bluetooth_rs crate: le_audio (ISO manager + periodic-advertising sync), pdl, types modules
  private_gatt/ # the Rust GATT server (moved out of src/ in 17)
  macros/       # procedural-macro support
```

#### Rust GATT 服务器（private_gatt）

Rust GATT 服务器与现有的 C++ GATT 客户端共享 ATT 承载层（ATT bearer）。在 Android 17 中，它从 `system/rust/src/` 移入了自己的 crate `system/rust/private_gatt/`，并移除了全局状态，因此不再依赖静态单例（static singletons）。

源文件：`packages/modules/Bluetooth/system/rust/private_gatt/src/gatt.rs`

```rust
//! This module is a simple GATT server that shares the ATT channel with the
//! existing C++ GATT client. See go/private-gatt-in-platform for the design.

mod arbiter;
mod callbacks;
mod channel;
mod ffi;
mod ids;
#[cfg(test)]
mod mocks;
mod mtu;
mod opcode_types;
mod server;
```

`arbiter` 通过检查每个传入 ATT PDU 的句柄范围来决定由哪一侧（C++ 或 Rust）处理；`mtu` 模块实现了 ATT MTU 交换；`ffi` 提供了 C++ 互操作绑定（C++ 侧为 `stack/arbiter/acl_arbiter.h`）。

#### Rust LE Audio 模块

Android 17 中更大的新增功能是 `bluetooth_rs` crate（位于 `system/rust/`，与 `pdl` 和 `types` 模块并列）中的 `le_audio` 模块，从 `lib.rs` 中声明：

源文件：`packages/modules/Bluetooth/system/rust/src/lib.rs`

```rust
pub mod le_audio;
pub mod pdl;
pub mod types;
```

`le_audio` 包含两个等时传输管理器（isochronous-transport managers），LE Audio 配置文件（profiles）基于它们构建。每个管理器分为 `traits.rs`（接口）、`manager.rs`（实现）和 `ffi.rs`（`#[cxx::bridge]` 连接到 C++ 薄层）：

| 模块 | 源文件 | 用途 |
|------|--------|------|
| ISO 管理器 | `system/rust/src/le_audio/iso_manager/` | 管理 CIG/CIS（连接式）和 BIG/BIS（广播式）等时组和流 |
| 周期性广播同步 | `system/rust/src/le_audio/periodic_advertising_sync/` | 同步到周期性广播序列（PAST/PA sync）并传递 BIGInfo 报告 |

两个管理器都基于 Tokio 异步原语：`oneshot`/`mpsc`/`broadcast` 通道协调命令完成和事件流，废弃资源上的 `Drop` 实现触发异步清理（RAII）。句柄类型（`CigId`、`CisId`、`BigHandle`、`SyncHandle`、`IsoConnectionHandle`）是封装控制器保留位的新类型包装器（newtype wrappers），时间值（如周期性广播间隔）被建模为 `std::time::Duration` 而不是原始 HCI 1.25 毫秒单位。这种双语言方法体现了 Android 渐进式内存安全策略：新的传输管理器用 Rust 编写，并通过 `cxx` 薄层桥接到 C++ 栈，而不是一次性重写整个栈。

### 37.2.5 BTIF：JNI 桥接层

Bluetooth 接口层（`btif/`）通过 JNI 桥接 Java 层的 `AdapterService` 和原生 C++ 栈。每个配置文件（profile）都有一个对应的 `btif_*.cc` 文件。

源文件：`packages/modules/Bluetooth/system/btif/src/`

关键的 BTIF 文件：

| 文件 | 用途 |
|------|------|
| `btif_core.cc` | 核心初始化、启用/禁用 |
| `btif_dm.cc` | 设备管理：发现、绑定 |
| `btif_av.cc` | A2DP 音频/视频 |
| `btif_hf.cc` | 免提配置文件（音频网关） |
| `btif_hh.cc` | HID 主机 |
| `btif_hd.cc` | HID 设备 |
| `btif_gatt.cc` | GATT 操作 |
| `btif_gatt_client.cc` | GATT 客户端操作 |
| `btif_gatt_server.cc` | GATT 服务器操作 |
| `btif_ble_scanner.cc` | BLE 扫描 |
| `btif_pan.cc` | 个人区域网络 |
| `btif_rc.cc` | AVRCP 远程控制 |
| `btif_storage.cc` | 持久化存储（绑定数据） |
| `btif_sock.cc` | RFCOMM/L2CAP 套接字管理 |
| `btif_le_audio.cc` | LE Audio |
| `btif_config.cc` | 配置文件管理 |
| `stack_manager.cc` | 栈初始化序列 |

`btif_core.cc` 从 APEX 读取其配置：

```cpp
#if defined(__ANDROID__)
#define BTE_DID_CONF_FILE "/apex/com.android.bt/etc/bluetooth/bt_did.conf"
#endif
```

### 37.2.6 栈初始化序列

当 `BluetoothManagerService` 请求启用时，执行以下序列：

```mermaid
sequenceDiagram
    participant App as Application
    participant BMS as BluetoothManagerService
    participant AS as AdapterService
    participant SM as StackManager
    participant BTIF as btif_core
    participant GD as GD Modules
    participant HAL as IBluetoothHci

    App->>BMS: enable()
    BMS->>AS: bind to AdapterService
    AS->>SM: start_up_stack_async()
    SM->>BTIF: btif_init_bluetooth()
    BTIF->>GD: Initialize GD modules
    GD->>HAL: initialize(callback)
    HAL-->>GD: initializationComplete(SUCCESS)
    GD-->>BTIF: Stack ready
    BTIF->>SM: Initialize L2CAP, SDP, SMP, GATT
    SM->>SM: Initialize BTA subsystem
    SM-->>AS: Stack started
    AS->>AS: Start profile services
    AS-->>BMS: STATE_ON
    BMS-->>App: ACTION_STATE_CHANGED(STATE_ON)
```

`stack_manager.cc` 中的栈初始化遵循特定顺序：

源文件：`packages/modules/Bluetooth/system/btif/src/stack_manager.cc`

```cpp
// Stack components are initialized in dependency order:
// 1. OSI (OS Interface) module
// 2. GD modules (HAL, HCI, Controller)
// 3. BTM (Bluetooth Manager)
// 4. L2CAP
// 5. SDP
// 6. SMP
// 7. GATT
// 8. GAP
// 9. PAN/BNEP (if enabled)
// 10. HID (if enabled)
// 11. BTA system manager
```

### 37.2.7 薄层（Shim Layer）

薄层（`main/shim/`）是一个关键的架构组件，它允许旧的 Fluoride 代码逐步采用 GD 模块。这种设计不是一次性重写，而是每个 GD 模块提供一个薄层，该薄层呈现 Fluoride 代码所期望的相同接口，同时在内部委托给新的实现。

源文件：`packages/modules/Bluetooth/system/main/shim/`

这种设计支持渐进式迁移：

1. 使用现代设计编写一个新的 GD 模块
2. 创建一个薄层，将 GD API 适配为旧接口
3. 通过薄层重定向旧代码路径
4. 当所有消费者都迁移后，最终移除薄层

BTIF 层用于访问 GD 模块的入口点是集中化的：

源文件：`packages/modules/Bluetooth/system/main/shim/entry.h`

### 37.2.8 Floss：Linux 蓝牙栈

AOSP 还包含 **Floss**（`packages/modules/Bluetooth/floss/`），这是一个面向 Linux 的蓝牙栈，它重用相同的原生代码，但目标是桌面 Linux 环境而非 Android。Floss 为 ChromeOS 和其他 Google 平台替代了 BlueZ，共享相同的代码库，但使用 D-Bus 代替 Binder 进行进程间通信（IPC）。

---
## 37.3 蓝牙规范（Bluetooth Profiles）

蓝牙规范定义了特定使用场景下的流程和数据格式。AOSP 在三个层次上实现规范：Java 服务类（位于蓝牙 APK 中）、C++ 的 BTA（蓝牙应用）处理程序，以及协议栈中的协议层代码。

### 37.3.1 规范架构（Profile Architecture）

每个规范都遵循一致的模式：

```mermaid
graph TB
    subgraph "Java Layer"
        PROXY["BluetoothXxx<br/>(Framework Proxy)"]
        SERVICE["XxxService<br/>(Bluetooth APK)"]
        NATIVE["XxxNativeInterface<br/>(JNI Bridge)"]
    end

    subgraph "Native Layer"
        BTIF_X["btif_xxx.cc"]
        BTA_X["bta/xxx/"]
        STACK_X["stack/xxx/"]
    end

    PROXY -->|"AIDL Binder"| SERVICE
    SERVICE --> NATIVE
    NATIVE -->|"JNI"| BTIF_X
    BTIF_X --> BTA_X
    BTA_X --> STACK_X
```

蓝牙 APK 中的规范服务：

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/`

```
a2dp/          -- A2dpService, A2dpStateMachine
a2dpsink/      -- A2dpSinkService (receiver role)
avrcp/         -- AvrcpTargetService
avrcpcontroller/ -- AvrcpControllerService
bas/           -- BatteryService
bass_client/   -- BassClientService (broadcast audio)
btservice/     -- AdapterService, ProfileService base
csip/          -- CsipSetCoordinatorService
gatt/          -- GattService
hap/           -- HapClientService (Hearing Access)
hearingaid/    -- HearingAidService
hfp/           -- HeadsetService (HFP Audio Gateway)
hfpclient/     -- HeadsetClientService
hid/           -- HidHostService, HidDeviceService
le_audio/      -- LeAudioService (Unicast Client), LeAudioPeripheralService (acceptor)
le_scan/       -- Scanning
map/           -- BluetoothMapService
mapclient/     -- MapClientService
mcp/           -- Media Control Profile
opp/           -- OPP (Object Push)
pan/           -- PanService
pbap/          -- PBAP server
pbapclient/    -- PbapClientService
sap/           -- SIM Access Profile
sdp/           -- SDP service
tbs/           -- Telephone Bearer Service
vc/            -- Volume Control
```

### 37.3.2 A2DP —— 高级音频分发规范（Advanced Audio Distribution Profile）

A2DP 支持从源设备（通常是手机）向接收设备（耳机、扬声器）传输高质量音频。它使用 AVDTP（音频/视频分发传输协议）进行流管理。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/a2dp/A2dpService.java`

```java
public class A2dpService extends ConnectableProfile {
    private final A2dpNativeInterface mNativeInterface;
    private final A2dpCodecConfig mA2dpCodecConfig;
    private final AudioManager mAudioManager;
    private final int mMaxConnectedAudioDevices;

    private BluetoothDevice mActiveDevice;
    private final ConcurrentMap<BluetoothDevice, A2dpStateMachine> mStateMachines =
            new ConcurrentHashMap<>();

    private static final int MAX_A2DP_STATE_MACHINES = 50;
    private final boolean mA2dpOffloadEnabled;
}
```

A2DP 架构的要点：

- **状态机**：每个已连接设备拥有自己的 `A2dpStateMachine` 实例（最多 `MAX_A2DP_STATE_MACHINES = 50`）。
- **活动设备**：同一时间只有一个设备是活动音频接收端（`mActiveDevice`），由 `mActiveSwitchingGuard` 保护。
- **编解码器协商**：`A2dpCodecConfig` 管理编解码器的选择与配置（见第 37.7 节）。
- **卸载支持**：`mA2dpOffloadEnabled` 指示 SoC 是否在硬件中处理编码。

#### A2DP 状态机

每个远程 A2DP 设备由 `A2dpStateMachine` 实例管理。源文件顶部的注释记录了完整的状态图：

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/a2dp/A2dpStateMachine.java`

```java
// Bluetooth A2DP StateMachine. There is one instance per remote device.
//  - "Disconnected" and "Connected" are steady states.
//  - "Connecting" and "Disconnecting" are transient states until the
//     connection / disconnection is completed.
//
//                        (Disconnected)
//                           |       ^
//                   CONNECT |       | DISCONNECTED
//                           V       |
//                 (Connecting)<--->(Disconnecting)
//                           |       ^
//                 CONNECTED |       | DISCONNECT
//                           V       |
//                          (Connected)
// NOTES:
//  - If state machine is in "Connecting" state and the remote device sends
//    DISCONNECT request, the state machine transitions to "Disconnecting" state.
//  - Similarly, if the state machine is in "Disconnecting" state and the remote
//    device sends CONNECT request, the state machine transitions to "Connecting"
//    state.
```

```java
final class A2dpStateMachine extends StateMachine {
    static final int MESSAGE_CONNECT = 1;
    static final int MESSAGE_DISCONNECT = 2;
    static final int MESSAGE_STACK_EVENT = 101;
    private static final int MESSAGE_CONNECT_TIMEOUT = 201;

    @VisibleForTesting static final Duration CONNECT_TIMEOUT = Duration.ofSeconds(30);

    private final Disconnected mDisconnected;
    private final Connecting mConnecting;
    private final Disconnecting mDisconnecting;
    private final Connected mConnected;
    private final boolean mA2dpOffloadEnabled;
}
```

```mermaid
stateDiagram-v2
    [*] --> Disconnected
    Disconnected --> Connecting : CONNECT
    Connecting --> Connected : CONNECTED
    Connecting --> Disconnected : TIMEOUT/REJECT
    Connecting --> Disconnecting : DISCONNECT from remote
    Connected --> Disconnecting : DISCONNECT
    Disconnecting --> Disconnected : DISCONNECTED
    Disconnecting --> Connecting : CONNECT from remote
```

#### A2DP 协议栈

A2DP 使用 AVDTP（音频/视频分发传输协议）进行信令和媒体传输，而 AVDTP 本身运行于 L2CAP 之上：

```mermaid
graph TB
    subgraph "A2DP Protocol Stack"
        A2DP_APP["A2DP Application"]
        AVDTP_SIG["AVDTP Signaling"]
        AVDTP_MEDIA["AVDTP Media Transport"]
        L2CAP_SIG["L2CAP (Signaling Channel)"]
        L2CAP_MEDIA["L2CAP (Media Channel)"]
        ACL["ACL"]
    end

    A2DP_APP --> AVDTP_SIG
    A2DP_APP --> AVDTP_MEDIA
    AVDTP_SIG --> L2CAP_SIG
    AVDTP_MEDIA --> L2CAP_MEDIA
    L2CAP_SIG --> ACL
    L2CAP_MEDIA --> ACL
```

原生 A2DP 和 AVDTP 实现：

* 来源：`packages/modules/Bluetooth/system/stack/a2dp/`（编解码器处理）
* 来源：`packages/modules/Bluetooth/system/stack/avdt/`（AVDTP 协议）
* 来源：`packages/modules/Bluetooth/system/bta/av/`（A2DP 应用层）

### 37.3.3 HFP —— 免提规范（Hands-Free Profile）

HFP 支持通过蓝牙进行免提通话，通常用于车载套件和耳机。Android 实现音频网关（AG）角色。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/hfp/HeadsetService.java`

`HeadsetStateMachine` 管理每个设备的连接状态。与 A2DP 不同，HFP 有额外的状态用于 SCO 音频连接管理：

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/hfp/HeadsetStateMachine.java`

```java
class HeadsetStateMachine extends StateMachine {
    static final int CONNECT = 1;
    static final int DISCONNECT = 2;
    static final int CONNECT_AUDIO = 3;
    static final int DISCONNECT_AUDIO = 4;
    static final int VOICE_RECOGNITION_START = 5;
    static final int VOICE_RECOGNITION_STOP = 6;
    static final int INTENT_SCO_VOLUME_CHANGED = 7;
    static final int CALL_STATE_CHANGED = 9;
    static final int DEVICE_STATE_CHANGED = 10;
    static final int SEND_CLCC_RESPONSE = 11;

    private static final int MAX_RETRY_DISCONNECT_AUDIO = 3;

    // State machine states (7 states vs A2DP's 4)
    private final Disconnected mDisconnected = new Disconnected();
    private final Connecting mConnecting = new Connecting();
    private final Disconnecting mDisconnecting = new Disconnecting();
    private final Connected mConnected = new Connected();
    private final AudioOn mAudioOn = new AudioOn();
    private final AudioConnecting mAudioConnecting = new AudioConnecting();
    private final AudioDisconnecting mAudioDisconnecting = new AudioDisconnecting();
}
```

HFP 状态机有 7 个状态，反映了 HFP 连接的双重性质（服务级连接 + 音频连接）：

```mermaid
stateDiagram-v2
    [*] --> Disconnected
    Disconnected --> Connecting : CONNECT
    Connecting --> Connected : CONNECTED
    Connecting --> Disconnected : TIMEOUT
    Connected --> Disconnecting : DISCONNECT
    Connected --> AudioConnecting : CONNECT_AUDIO
    AudioConnecting --> AudioOn : AUDIO_CONNECTED
    AudioConnecting --> Connected : AUDIO_TIMEOUT
    AudioOn --> AudioDisconnecting : DISCONNECT_AUDIO
    AudioDisconnecting --> Connected : AUDIO_DISCONNECTED
    Disconnecting --> Disconnected : DISCONNECTED
```

HFP 的主要功能：

- **AT 命令处理**：电话状态、呼叫控制、DTMF、来电显示
- **SCO 音频连接管理**：与服务级的 ACL 连接相分离
- **宽带语音**：支持 mSBC（16 kHz）和 LC3（32 kHz）编解码器
- **电话状态同步**：呼叫状态、信号强度、电池电量、漫游状态
- **带内振铃**：通过耳机播放振铃音频
- **语音识别激活**：通过耳机按键触发语音助手
- **CLCC 响应**：当前呼叫列表，通过 AT+CLCC 上报

HFP 原生接口位于 `btif_hf.cc`，其中实现了 AG 角色回调。HFP 使用 RFCOMM 进行 AT 命令通道通信，使用 SCO 进行音频通道通信。

#### HFP 音频编解码器

| 编解码器 | 采样率 | 带宽 | 质量 |
|---------|--------|------|------|
| CVSD | 8 kHz | 64 kbps | 窄带（强制） |
| mSBC | 16 kHz | 64 kbps | 宽带（HFP 1.6+） |
| LC3 | 32 kHz | 可变 | 超宽带（HFP 1.9+） |

### 37.3.4 AVRCP —— 音频/视频远程控制规范（Audio/Video Remote Control Profile）

AVRCP 允许远程控制媒体播放。Android 同时实现目标（TG）和控制器（CT）角色。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/avrcp/AvrcpTargetService.java`

```java
public class AvrcpTargetService extends ProfileService {
    // Integrates with Android's MediaSession framework
    // to relay now-playing info, play status, and media
    // player list to connected controllers (car head units)
}
```

AVRCP 目标功能：

- 当前播放元数据（标题、艺术家、专辑、时长）
- 播放状态（播放中、暂停、进度）
- 播放器应用设置（重复、随机播放）
- 媒体播放器浏览
- 封面艺术（BIP —— 基本图像规范）
- 音量同步（绝对音量）

控制器端（`AvrcpControllerService`）连接远程目标，并将媒体信息转发回 Android 媒体框架。

### 37.3.5 规范标识符（Profile Identifiers）

`BluetoothProfile` 接口为每个支持的规范定义了数字标识符：

来源：`packages/modules/Bluetooth/framework/java/android/bluetooth/BluetoothProfile.java`

```java
public interface BluetoothProfile {
    int STATE_DISCONNECTED = 0;
    int STATE_CONNECTING = 1;
    int STATE_CONNECTED = 2;
    int STATE_DISCONNECTING = 3;

    int HEADSET = 1;                    // HFP
    int A2DP = 2;                       // A2DP Source
    @Deprecated int HEALTH = 3;         // HDP (removed)
    @SystemApi int HID_HOST = 4;        // HID Host
    @SystemApi int PAN = 5;             // PAN
    // ... PBAP, GATT, GATT_SERVER, MAP, SAP, A2DP_SINK,
    // AVRCP_CONTROLLER, AVRCP, HID_DEVICE, OPP, HEADSET_CLIENT,
    // HEARING_AID, LE_AUDIO (22), LE_AUDIO_BROADCAST (26), VOLUME_CONTROL,
    // CSIP_SET_COORDINATOR, LE_CALL_CONTROL, HAP_CLIENT, BATTERY, etc.
    int LE_AUDIO_PERIPHERAL = 33;       // LE Audio acceptor (Android 17)
}
```

所有规范状态转换均通过带有 `EXTRA_STATE`（新状态）和 `EXTRA_PREVIOUS_STATE`（旧状态）附加信息的 `Intent` 广播，使应用程序能够监控规范连接变化。

### 37.3.6 HID —— 人机接口设备（Human Interface Device）

HID 支持蓝牙键盘、鼠标、游戏手柄及其他输入设备。AOSP 实现两种角色：

- **HID 主机**（`HidHostService`）：接收来自远程 HID 设备的输入
- **HID 设备**（`HidDeviceService`）：使 Android 设备充当 HID 外设（如虚拟键盘）

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/hid/HidHostService.java`

HID 使用 L2CAP 协议，包含两个通道：

- **控制通道**（PSM 0x0011）：用于 HID 控制命令
- **中断通道**（PSM 0x0013）：用于输入报告

`stack/hid/` 中的原生实现处理 HID 描述符解析、报告模式管理和底层 L2CAP 连接。

### 37.3.7 PAN —— 个人区域网络（Personal Area Networking）

PAN 支持通过蓝牙进行 IP 网络连接。Android 支持 PANU（个人区域网络用户）和 NAP（网络接入点）两种角色。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/pan/PanService.java`

```java
public class PanService extends ConnectableProfile {
    private static final int BLUETOOTH_MAX_PAN_CONNECTIONS = 5;

    final ConcurrentHashMap<BluetoothDevice, BluetoothPanDevice> mPanDevices =
            new ConcurrentHashMap<>();
    private final PanNativeInterface mNativeInterface;
    private final TetheringManager mTetheringManager;
}
```

PAN 使用 BNEP（蓝牙网络封装协议）运行于 L2CAP 之上，传输以太网帧。`BluetoothTetheringNetworkFactory` 与 Android 的连接框架集成，提供蓝牙网络共享。

PAN 架构要点：

- 最多 5 个并发 PAN 连接（`BLUETOOTH_MAX_PAN_CONNECTIONS`）
- 与 `TetheringManager` 集成用于 Android 网络共享
- `PanNativeInterface` 通过 JNI 桥接到 `btif_pan.cc`
- BNEP 协议将以太网帧封装于 L2CAP 之上

协议栈在编译时强制 PAN 支持：

来源：`packages/modules/Bluetooth/system/btif/src/stack_manager.cc`

```cpp
static_assert(BTA_PAN_INCLUDED,
    "Pan profile is always included in the bluetooth stack");
static_assert(PAN_SUPPORTS_ROLE_NAP,
    "Pan profile always supports network access point");
static_assert(PAN_SUPPORTS_ROLE_PANU,
    "Pan profile always supports user as a client");
```

#### PAN 协议栈

```mermaid
graph TB
    subgraph "PAN Protocol Stack"
        IP["IP / TCP / UDP"]
        BNEP["BNEP<br/>(Bluetooth Network Encapsulation)"]
        L2CAP_PAN["L2CAP"]
        ACL_PAN["ACL"]
    end

    IP --> BNEP
    BNEP --> L2CAP_PAN
    L2CAP_PAN --> ACL_PAN
```

### 37.3.8 核心协议栈（Core Protocol Stack）

在深入了解其余规范之前，理解所有规范共享的核心协议层非常有用。

#### L2CAP（逻辑链路控制和适配协议）

L2CAP 是蓝牙的基础复用层。所有高层协议和规范都运行在由协议/服务复用器（PSM）值标识的 L2CAP 通道上。

来源：`packages/modules/Bluetooth/system/stack/l2cap/`

```
l2c_main.cc          -- L2CAP initialization and main loop
l2c_api.cc           -- L2CAP API (connect, disconnect, write)
l2c_csm.cc           -- Channel State Machine
l2c_link.cc          -- ACL link management
l2c_ble.cc           -- BLE-specific L2CAP
l2c_ble_conn_params.cc -- BLE connection parameter management
l2c_fcr.cc           -- Flow Control and Retransmission modes
l2c_int.h            -- Internal definitions
```

关键 L2CAP PSM 分配：

| PSM    | 协议               |
|--------|--------------------|
| 0x0001 | SDP                |
| 0x0003 | RFCOMM             |
| 0x000F | BNEP               |
| 0x0011 | HID 控制           |
| 0x0013 | HID 中断           |
| 0x0017 | AVCTP (AVRCP)      |
| 0x0019 | AVDTP (A2DP)       |
| 0x001B | AVCTP 浏览         |
| 0x001F | ATT (GATT/BLE)     |
| 0x0025 | LE L2CAP CoC       |

#### RFCOMM

RFCOMM 在 L2CAP 之上模拟串行端口连接。它提供简单的流式接口，被 HFP、SPP 和 OPP 等规范使用。

来源：`packages/modules/Bluetooth/system/stack/rfcomm/`

#### SDP（服务发现协议）

SDP 使设备能够发现远程设备上可用的服务。每个规范都会注册一个 SDP 记录，描述其能力。

来源：`packages/modules/Bluetooth/system/stack/sdp/`

### 37.3.9 GATT —— 通用属性规范（Generic Attribute Profile）

GATT 是 BLE 通信的基础。它定义了一个客户端/服务器模型，其中设备公开包含特征（数据值）和描述符（元数据）的服务。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/gatt/GattService.java`

```java
public class GattService extends ProfileService {
    // Manages GATT client connections
    // Handles GATT server registrations
    // Coordinates BLE scanning and advertising
    // Provides distance measurement
}
```

GATT 在第 37.4 节（BLE）中有详细说明。

### 37.3.10 MAP —— 消息访问规范（Message Access Profile）

MAP 允许访问远程设备上的消息（SMS、MMS、电子邮件）。这通常由车载信息娱乐系统用于显示手机消息。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/map/`

MAP 使用 OBEX（对象交换）通过 RFCOMM 或 L2CAP 进行消息传输，并具有消息通知服务（MNS）用于在新消息到达时推送更新。

### 37.3.11 PBAP —— 电话簿访问规范（Phone Book Access Profile）

PBAP 允许远程设备访问电话簿。车载信息娱乐系统使用它同步联系人以便免提通话和来电显示。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/pbapclient/PbapClientService.java`

PBAP 通过 OBEX 传输 vCard 格式的联系人数据，支持照片传输和搜索等功能。

### 37.3.12 OPP —— 对象推送规范（Object Push Profile）

OPP 提供简单的文件传输能力（「蓝牙共享」）。它是最简单的基于 OBEX 的规范，支持文件的推送和拉取。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/opp/`

### 37.3.13 LE 音频规范（LE Audio Profiles）

LE 音频是随蓝牙 5.2 引入的一系列规范。历史上 AOSP 仅实现单播客户端（中心/发起方）侧，即手机驱动耳塞和助听器。Android 17 新增了外设（接收方）侧，使手机本身能够充当 LE 音频接收端和发送端用于对等主机；该角色在第 37.3.14 节中说明。

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/le_audio/LeAudioService.java`

LE 音频包括：

- **BAP**（基本音频规范）：基于 LE 的核心音频流
- **LC3** 编解码器：强制性的高质量低复杂度编解码器
- **CIS**（连接等时流）：点对点音频
- **BIS**（广播等时流）：一对多音频
- **CSIP**（协调集合）：用于多设备设置（如左右耳塞）的组管理
- **VCP**（音量控制）：分布式音量管理
- **MCP**（媒体控制）：用于 LE 音频设备的媒体控制
- **TBS**（电话承载服务）：用于 LE 音频的呼叫控制
- **HAP**（助听访问规范）：助听器支持
- **BASS**（广播音频扫描服务）：广播音频发现

```mermaid
graph TB
    subgraph "LE Audio Profile Stack"
        BAP["BAP<br/>(Basic Audio Profile)"]
        CIS["CIS<br/>(Connected Isochronous)"]
        BIS["BIS<br/>(Broadcast Isochronous)"]
        CSIP["CSIP<br/>(Coordinated Sets)"]
        VCP["VCP<br/>(Volume Control)"]
        MCP["MCP<br/>(Media Control)"]
        TBS["TBS<br/>(Telephone Bearer)"]
        HAP["HAP<br/>(Hearing Access)"]
        BASS["BASS<br/>(Broadcast Audio Scan)"]
        LC3["LC3 Codec"]
    end

    BAP --> CIS
    BAP --> BIS
    BAP --> LC3
    CSIP --> BAP
    VCP --> BAP
    MCP --> BAP
    TBS --> BAP
    HAP --> BAP
    BASS --> BIS
```

### 37.3.14 LE 音频外设（BAP 接收方）角色

截至 Android 16，AOSP 的 LE 音频实现是单播客户端：手机充当 BAP 发起方和音频源/接收端客户端，驱动耳塞和助听器。Android 17 新增了互补的外设角色，其中手机是 BAP 接收方（服务器）。对等主机（例如 PC、车载信息娱乐系统或智能显示器）连接到手机，发现其公布的音频能力，并向它流式传输音频或从中接收音频。手机成为 LE 音频扬声器、麦克风或两者。

外设协议栈是一个独立的、自包含的实现，位于 `packages/modules/Bluetooth/system/bta/le_audio/server/`，拥有自己的框架规范（`BluetoothProfile.LE_AUDIO_PERIPHERAL = 33`）。

#### 原生服务器：LeAudioServer

原生入口点是 `LeAudioServer` 接口，其静态方法由 JNI 层调用。实现类 `LeAudioServerImpl` 组合了 GATT 级别的音频服务和 ASE 机制。

来源：`packages/modules/Bluetooth/system/bta/include/bta_le_audio_server_api.h`

```cpp
class LeAudioServer {
public:
  static void Initialize(le_audio::LeAudioServerCallbacks* callbacks,
                         std::unique_ptr<LeAudioServerDependencies> dependencies);
  static void Cleanup(void);
  static LeAudioServer* Get(void);
  static void DebugDump(int fd);
  static void ConfirmStreamStartRequest(const RawAddress& peer_address, bool allowed);
  static void StopStream(const RawAddress& peer_address, uint8_t stream_id);
};
```

服务器由可注入工厂 (`LeAudioServerDependencies`) 组装而成，使组件可独立测试：

```cpp
struct LeAudioServerDependencies {
  std::function<std::shared_ptr<LeAudioServerConfigManager>()> config_manager_factory;
  std::function<std::shared_ptr<Pacs>()> pacs_factory;
  std::function<std::shared_ptr<Ascs>()> ascs_factory;
  std::function<std::shared_ptr<AseManager>(std::shared_ptr<Ascs>)> ase_manager_factory;
  std::function<audio::le_audio::IPeripheralAudioSessionFactory*()>
          peripheral_audio_session_factory;
  std::function<audio::le_audio::IPeripheralAudioProviderFactory*()>
          peripheral_audio_provider_factory;
};
```

`LeAudioServerImpl` 同时实现了 `Pacs::Callbacks` 和 `AseManager::Callbacks`：

来源：`packages/modules/Bluetooth/system/bta/le_audio/server/server.cc`

```cpp
class LeAudioServerImpl : public LeAudioServer,
                          public Pacs::Callbacks,
                          public AseManager::Callbacks {
  // Initialize() registers the PACS and ASCS GATT services, builds the
  // ASE manager, starts the peripheral audio sessions, and begins
  // advertising the LE Audio services via the GD advertising-manager shim.
};
```

#### GATT 服务和 ASE 机制

接收方角色由 BAP 服务器端 GATT 服务和一组每个端点的状态机构建而成：

| 组件 | 来源 | 角色 |
|------|------|------|
| PACS | `system/bta/le_audio/pacs/pacs.h` | 公布音频能力服务：向客户端暴露接收端/发送端编解码器能力、音频位置以及支持/可用的音频上下文 |
| ASCS | `system/bta/le_audio/ascs/ascs.h` | 音频流控制服务：接收客户端的 ASE 控制点写入（配置编解码器、配置 QoS、启用、释放、更新元数据） |
| ASE 管理器 | `system/bta/le_audio/ascs/ase_manager.h` | 为每个音频流端点拥有一个 ASE 状态机，并驱动编解码器/QoS 协商 |
| ASE 状态机 | `system/bta/le_audio/ascs/ase_state_machine.h` | 每个 ASE 的 BAP 状态机（空闲、编解码器已配置、QoS 已配置、正在启用、流式传输、正在禁用、正在释放） |
| 配置管理器 | `system/bta/le_audio/server/le_audio_server_config_manager.h` | 将音频 HAL 能力转换为 PAC 记录，并决定 ISO 数据路径（软件 vs. 卸载） |
| 外设音频 HAL 客户端 | `system/bta/le_audio/audio_hal_client/peripheral_audio_hal_client.h` | `PeripheralAudioHalDecoder`（ISO 到扬声器）和 `PeripheralAudioHalEncoder`（麦克风到 ISO） |

每个 ASE 状态机遵循 BAP/ASCS 音频流端点生命周期：

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> CodecConfigured : CONFIG_CODEC
    CodecConfigured --> QosConfigured : CONFIG_QOS
    QosConfigured --> Enabling : ENABLE
    Enabling --> Streaming : RECEIVER_START_READY
    Streaming --> Disabling : DISABLE
    Disabling --> QosConfigured : RECEIVER_STOP_READY
    QosConfigured --> Releasing : RELEASE
    Streaming --> Releasing : RELEASE
    Releasing --> Idle : released
    CodecConfigured --> Idle : RELEASE
```

#### 框架规范

在 Java/Kotlin 侧，该角色被暴露为一个规范服务。与重量级的单播 `LeAudioService` 不同，外设服务是一个轻量级编排器，将策略委托给一个专用管理器。

| 类 | 来源 | 角色 |
|-----|------|------|
| `BluetoothLeAudioPeripheral` | `framework/java/android/bluetooth/BluetoothLeAudioPeripheral.java` | `@SystemApi` 规范代理（受 `Flags.FLAG_LEAUDIO_PERIPHERAL_FEATURE` 保护） |
| `LeAudioPeripheralService` | `android/app/src/com/android/bluetooth/le_audio/LeAudioPeripheralService.kt` | `LE_AUDIO_PERIPHERAL` 的 `ProfileService`；拥有策略管理器和原生接口 |
| `PeripheralPolicyManager` | `android/app/src/com/android/bluetooth/le_audio/PeripheralPolicyManager.kt` | 仲裁流请求，跟踪活动接收端/发送端设备和每个对等设备的流状态 |
| `LeAudioPeripheralNativeInterface` | `android/app/src/com/android/bluetooth/le_audio/LeAudioPeripheralNativeInterface.kt` | 到原生 `LeAudioServer` 的 JNI 桥接 |
| `LeAudioPeripheralServiceBinder` | `android/app/src/com/android/bluetooth/le_audio/LeAudioPeripheralServiceBinder.kt` | 经过权限检查的 Binder（`BLUETOOTH_CONNECT`、`BLUETOOTH_PRIVILEGED`） |

`AdapterService` 通过标准的活动设备管道报告外设设备：Android 17 扩展了 `getActiveDevices()` 以处理 `LE_AUDIO_PERIPHERAL` 规范。

#### 流启动请求流程

流由远程主机（客户端）发起，而非手机，因此接收方的工作是允许或拒绝请求。该决策从原生 ASCS 跨越到策略管理器再返回：

```mermaid
sequenceDiagram
    participant Peer as Remote Host (Client)
    participant Ascs as ASCS / ASE Manager
    participant Server as LeAudioServerImpl
    participant Policy as PeripheralPolicyManager
    participant Native as LeAudioServer (native)

    Peer->>Ascs: ASE Control Point: Enable
    Ascs->>Server: OnAseEnableRequest()
    Server->>Policy: OnStreamStartRequest(address, requests)
    Policy->>Policy: Arbitrate vs. active device
    Policy->>Native: confirmStreamStartRequest(device, allowed)
    Native->>Ascs: ConfirmAseEnableRequest()
    Ascs->>Ascs: ASE: Enabling to Streaming
    Ascs-->>Server: OnStreamStarted()
    Server-->>Policy: OnStreamStarted (JNI callback)
```

这些流的等时传输通过原生 ISO 管理器运行（如果使用 Rust 路径，则通过第 37.2.4 节描述的 Rust ISO/周期性同步管理器运行）。外设的呼叫控制和媒体控制由 `system/bta/ccp/` 和 `system/bta/mcp/` 下的专用 CCP 和 MCP 客户端处理。
## 37.4 低功耗蓝牙（BLE）

### 37.4.1 AOSP 中的 BLE 架构

低功耗蓝牙（Bluetooth Low Energy，简称 BLE）在其独立的一组信道上运行（广播信道：37、38、39；数据信道：0-36），其连接模型与经典蓝牙（classic Bluetooth）有着根本性的不同。在 AOSP 中，BLE 功能涵盖三大领域：广播（advertising）、扫描（scanning）以及 GATT 客户端/服务器操作。

```mermaid
graph TB
    subgraph "Application"
        APP_ADV["Advertiser App"]
        APP_SCAN["Scanner App"]
        APP_GATT_C["GATT Client App"]
        APP_GATT_S["GATT Server App"]
    end

    subgraph "Framework"
        BLE_ADV["BluetoothLeAdvertiser"]
        BLE_SCAN["BluetoothLeScanner"]
        GATT_C["BluetoothGatt"]
        GATT_S["BluetoothGattServer"]
    end

    subgraph "Bluetooth Service"
        GATT_SVC["GattService"]
        ADV_MGR["AdvertiseManager"]
    end

    subgraph "Native Stack"
        BTIF_GATT["btif_gatt*.cc<br/>btif_ble_scanner.cc"]
        GD_ADV["LeAdvertisingManagerImpl"]
        GD_SCAN["LeScanningManagerImpl"]
        GD_ACL["AclManagerLeImpl"]
        STACK_GATT["stack/gatt/"]
        RUST_GATT["rust/private_gatt/<br/>(Rust GATT server)"]
    end

    APP_ADV --> BLE_ADV --> GATT_SVC
    APP_SCAN --> BLE_SCAN --> GATT_SVC
    APP_GATT_C --> GATT_C --> GATT_SVC
    APP_GATT_S --> GATT_S --> GATT_SVC
    GATT_SVC --> ADV_MGR
    GATT_SVC --> BTIF_GATT
    ADV_MGR --> BTIF_GATT
    BTIF_GATT --> GD_ADV
    BTIF_GATT --> GD_SCAN
    BTIF_GATT --> STACK_GATT
    STACK_GATT --> RUST_GATT
    GD_ADV --> GD_ACL
    GD_SCAN --> GD_ACL
```

### 37.4.2 BLE 广播

BLE 广播使设备能被附近的扫描仪发现。AOSP 支持传统广播（legacy advertising，31 字节 PDU）和扩展广播（extended advertising，每个片段最多 255 字节，支持多个广播集）。

来源：`packages/modules/Bluetooth/system/gd/hci/le_advertising_manager_impl.h`

```cpp
class LeAdvertisingManagerImpl : public LeAdvertisingManager {
public:
  static constexpr AdvertiserId kInvalidId = 0xFF;
  static constexpr uint16_t kLeMaximumLegacyAdvertisingDataLength = 31;
  static constexpr uint16_t kLeMaximumFragmentLength = 251;
  static constexpr uint16_t kLeMaximumGapDataLength = 255;

  void ExtendedCreateAdvertiser(
      uint8_t client_id, int reg_id, const AdvertisingConfig config,
      common::Callback<void(Address, AddressType)> scan_callback,
      common::Callback<void(ErrorCode, uint8_t, uint8_t)> set_terminated_callback,
      uint16_t duration, uint8_t max_extended_advertising_events,
      os::Handler* handler) override;

  void RegisterAdvertiser(
      common::ContextualOnceCallback<void(uint8_t, AdvertisingStatus)>
          callback) override;
  // ...
};
```

广播生命周期如下：

```mermaid
sequenceDiagram
    participant App
    participant Framework as BluetoothLeAdvertiser
    participant GattSvc as GattService
    participant AdvMgr as LeAdvertisingManagerImpl
    participant HCI as HCI Layer

    App->>Framework: startAdvertising(settings, data, callback)
    Framework->>GattSvc: startAdvertisingSet(params, data, ...)
    GattSvc->>AdvMgr: RegisterAdvertiser()
    AdvMgr-->>GattSvc: advertiser_id
    GattSvc->>AdvMgr: ExtendedCreateAdvertiser(config)
    AdvMgr->>HCI: LE Set Advertising Parameters
    AdvMgr->>HCI: LE Set Advertising Data
    AdvMgr->>HCI: LE Set Scan Response Data
    AdvMgr->>HCI: LE Set Advertising Enable
    HCI-->>AdvMgr: Command Complete
    AdvMgr-->>GattSvc: Advertising started
    GattSvc-->>App: onStartSuccess(settingsInEffect)
```

广播参数包括：

| 参数 | 描述 |
|-----------|-------------|
| 广播间隔 | 广播之间的最小/最大时间（20 毫秒 - 10.24 秒） |
| 广播类型 | 可连接、可扫描、不可连接、定向 |
| 发射功率级别 | 发射功率（-127 至 +20 dBm） |
| 主 PHY | 1M、Coded（用于扩展距离） |
| 次 PHY | 1M、2M、Coded |
| 广播 SID | 扩展广播的集标识符 |
| 自身地址类型 | 公共、随机、可解析私有地址（RPA） |

### 37.4.3 BLE 扫描

BLE 扫描用于发现附近正在广播的设备。AOSP 提供了精密的过滤能力，以降低功耗。

来源：`packages/modules/Bluetooth/system/gd/hci/le_scanning_manager_impl.h`

```cpp
class LeScanningManagerImpl : public LeScanningManager {
public:
  static constexpr uint8_t kMaxAppNum = 32;

  void RegisterScanner(const Uuid app_uuid) override;
  void Scan(bool start) override;
  void SetScanParameters(LeScanType scan_type, ...) override;
  void SetScanFilterPolicy(LeScanningFilterPolicy filter_policy) override;

  // Hardware-accelerated scan filtering
  void ScanFilterEnable(bool enable) override;
  void ScanFilterParameterSetup(ApcfAction action, uint8_t filter_index,
      AdvertisingFilterParameter advertising_filter_parameter) override;
  void ScanFilterAdd(uint8_t filter_index,
      std::vector<AdvertisingPacketContentFilterCommand> filters) override;

  // Batch scanning for power efficiency
  void BatchScanConfigStorage(uint8_t batch_scan_full_max,
      uint8_t batch_scan_truncated_max,
      uint8_t batch_scan_notify_threshold, ScannerId scanner_id) override;
  void BatchScanEnable(BatchScanMode scan_mode, ...) override;
};
```

AOSP 的扫描模式在延迟与功耗之间进行权衡：

| 扫描模式 | 行为 |
|-----------|----------|
| `SCAN_MODE_LOW_POWER` | 扫描窗口约 512 毫秒，每约 5120 毫秒一次 |
| `SCAN_MODE_BALANCED` | 扫描窗口约 1024 毫秒，每约 4096 毫秒一次 |
| `SCAN_MODE_LOW_LATENCY` | 持续扫描 |
| `SCAN_MODE_OPPORTUNISTIC` | 不发起自身扫描，复用其他扫描结果 |

扫描过滤器类型（APCF——Android 平台内容过滤方法）：

```mermaid
graph TB
    SF["Scan Filters"]
    SF --> NAME["Device Name"]
    SF --> ADDR["Device Address"]
    SF --> UUID["Service UUID"]
    SF --> SOLICIT["Solicitation UUID"]
    SF --> SD["Service Data"]
    SF --> MD["Manufacturer Data"]
    SF --> TRANSPORT["Transport Block"]
```

硬件扫描过滤（APCF）将过滤匹配工作卸载到蓝牙控制器（Bluetooth controller），当控制器监测匹配的广播时，主机处理器可以休眠。

### 37.4.4 GATT 客户端

GATT 客户端用于发现并操作远程 BLE 设备上的服务。

关键操作：

1. **服务发现**：`discoverServices()` 枚举远程设备上的所有服务、特征（characteristic）和描述符（descriptor）
2. **读/写**：读取或写入特征与描述符的值
3. **通知/指示**：订阅值变更通知
4. **MTU 协商**：请求更大的 ATT MTU 以提高效率

原生代码中的 GATT 协议栈：

来源：`packages/modules/Bluetooth/system/stack/gatt/`

```
gatt_main.cc   -- GATT module initialization
gatt_api.cc    -- Public API (GATTS_*, GATTC_* functions)
gatt_cl.cc     -- GATT client procedures
gatt_sr.cc     -- GATT server procedures
gatt_db.cc     -- Service database management
gatt_auth.cc   -- Authentication handling
gatt_utils.cc  -- Utility functions
gatt_attr.cc   -- Attribute handling
att_protocol.cc -- ATT protocol PDU handling
```

```mermaid
sequenceDiagram
    participant App
    participant BG as BluetoothGatt
    participant GS as GattService
    participant Stack as stack/gatt

    App->>BG: connectGatt(device, autoConnect, callback)
    BG->>GS: clientConnect(address, ...)
    GS->>Stack: GATTC_Open()
    Stack-->>GS: onConnected(conn_id)
    GS-->>App: onConnectionStateChange(CONNECTED)

    App->>BG: discoverServices()
    BG->>GS: discoverServices(conn_id)
    GS->>Stack: GATTC_Discover(conn_id)
    Stack-->>GS: onSearchComplete(services)
    GS-->>App: onServicesDiscovered(status)

    App->>BG: readCharacteristic(char)
    BG->>GS: readCharacteristic(conn_id, handle)
    GS->>Stack: GATTC_Read(conn_id, handle)
    Stack-->>GS: onReadComplete(value)
    GS-->>App: onCharacteristicRead(char, value)
```

### 37.4.5 GATT 服务器

GATT 服务器托管本地服务，供远程设备发现和交互。应用程序使用 `BluetoothManager.openGattServer()` 创建服务器实例。

来源：`packages/modules/Bluetooth/framework/java/android/bluetooth/BluetoothManager.java`

```java
public BluetoothGattServer openGattServer(
        Context context, BluetoothGattServerCallback callback,
        int transport, boolean eattSupport) {
    IBluetoothGatt iGatt = mAdapter.getBluetoothGatt();
    if (iGatt == null) return null;
    BluetoothGattServer mGattServer = new BluetoothGattServer(iGatt, transport, mAdapter);
    Boolean regStatus = mGattServer.registerCallback(callback, eattSupport);
    return regStatus ? mGattServer : null;
}
```

GATT 服务器操作：

- 添加包含特征和描述符的服务
- 处理来自远程客户端的读/写请求
- 向已订阅的客户端发送通知/指示
- 管理多个并发的客户端连接

Rust 实现的 GATT 服务器（`system/rust/private_gatt/src/gatt.rs`）使用仲裁器（arbiter）与 C++ 实现共享 ATT 承载（bearer），使两者能在同一连接上共存。Android 17 将该服务器移到了独立的 `private_gatt` crate 中，并移除了其静态全局状态。

### 37.4.6 BLE 连接管理

BLE 连接使用 GD 栈中的 LE ACL 管理器：

来源：`packages/modules/Bluetooth/system/gd/hci/acl_manager/`

```
acl_manager_le.h              -- LE ACL manager interface
acl_manager_le_impl.cc        -- LE ACL connection implementation
acl_connection.cc              -- ACL connection base class
acl_scheduler.cc               -- Connection scheduling
```

由栈管理的连接参数：

- **连接间隔**：设备通信的频率（7.5 毫秒 - 4 秒）
- **从设备延迟**：从设备可以跳过多少个连接事件
- **监控超时**：在丢失连接之前等待的时间
- **连接 PHY**：1M、2M（更快）或 Coded（更长距离）

### 37.4.7 LE 地址隐私

BLE 使用可解析私有地址（Resolvable Private Addresses，RPA）来防止追踪。GD 中的 `LeAddressManager` 负责 RPA 的轮换：

来源：`packages/modules/Bluetooth/system/gd/hci/le_address_manager.h`

RPA 由身份解析密钥（Identity Resolving Key，IRK）和一个随机数生成，然后定期轮换（通常每 15 分钟）。只有拥有 IRK 的设备才能将 RPA 解析回设备的身份。

```mermaid
graph TB
    subgraph "RPA Generation"
        IRK["Identity Resolving Key<br/>(128-bit, shared during bonding)"]
        RAND["Random Number<br/>(24-bit prand)"]
        HASH["hash = AES-128(IRK, prand)"]
        RPA["RPA = prand || hash[0:23]"]
    end

    IRK --> HASH
    RAND --> HASH
    HASH --> RPA

    subgraph "RPA Resolution"
        RPA2["Received RPA"]
        EXTRACT["Extract prand from RPA"]
        HASH2["computed_hash = AES-128(IRK, prand)"]
        COMPARE["Compare hash portions"]
        RESULT["Identity Confirmed"]
    end

    RPA2 --> EXTRACT
    EXTRACT --> HASH2
    HASH2 --> COMPARE
    COMPARE --> RESULT
```

BLE 中的地址类型：

| 类型 | 描述 |
|------|-------------|
| 公共地址（Public） | 固定的 IEEE 802 地址（类似经典蓝牙） |
| 随机静态地址（Random Static） | 随机地址，在电源周期内固定 |
| 随机私有可解析地址（Random Private Resolvable） | 定期轮换，可用 IRK 解析 |
| 随机私有不可解析地址（Random Private Non-Resolvable） | 定期轮换，无法解析 |

`stack/btm/btm_ble_int.h` 中的原生代码提供了底层的 BLE 管理函数：

来源：`packages/modules/Bluetooth/system/stack/btm/btm_ble_int.h`

```cpp
void btm_ble_init(void);
void btm_ble_free();
void btm_ble_connected(const RawAddress& bda, uint16_t handle,
                       uint8_t enc_mode, uint8_t role,
                       tBLE_ADDR_TYPE addr_type, bool addr_matched,
                       bool can_read_discoverable_characteristics);
tBTM_SEC_DEV_REC* btm_ble_resolve_random_addr(const RawAddress& random_bda);
void btm_ble_scanner_init(void);
void btm_ble_scanner_cleanup(void);
```

### 37.4.8 BLE 框架 API 类

BLE 框架 API 位于 `android.bluetooth.le` 包中：

来源：`packages/modules/Bluetooth/framework/java/android/bluetooth/le/`

| 类 | 用途 |
|-------|---------|
| `BluetoothLeScanner` | 开始/停止 BLE 扫描 |
| `BluetoothLeAdvertiser` | 开始/停止 BLE 广播 |
| `ScanSettings` | 配置扫描参数（模式、回调类型） |
| `ScanFilter` | 过滤扫描结果（名称、UUID、地址等） |
| `ScanResult` | 表示发现的 BLE 设备 |
| `ScanRecord` | 解析后的广播数据 |
| `ScanCallback` | 扫描事件的回调 |
| `AdvertiseSettings` | 配置传统广播参数 |
| `AdvertisingSetParameters` | 配置扩展广播参数 |
| `AdvertiseData` | 广播有效载荷数据 |
| `AdvertiseCallback` | 广播事件的回调 |
| `PeriodicAdvertisingManager` | 周期性广播同步 |
| `DistanceMeasurementManager` | 信道探测/测距 |
| `ChannelSoundingParams` | 测距参数 |

### 37.4.9 增强型 ATT（EATT）

蓝牙 5.2 引入了增强型 ATT（Enhanced ATT，简称 EATT），允许在单个 LE 连接上使用多个 ATT 承载。这实现了并行 GATT 操作，避免了行首阻塞（head-of-line blocking）。

来源：`packages/modules/Bluetooth/system/stack/eatt/`

EATT 使用 L2CAP 基于信用的流控（Credit-Based Flow Control，CoC）信道，每个信道作为独立的 ATT 承载。`BluetoothManager.openGattServer()` 中的 `eattSupport` 参数控制服务器是否在通知中使用 EATT。

### 37.4.10 信道探测与距离测量

蓝牙 6.0 引入了**信道探测**（Channel Sounding，简称 CS），这是一种测量两个 LE 设备之间距离的测距技术，它使用基于相位和往返时间的测量，跨越多个无线电信道。AOSP 通过**距离测量**（distance measurement）API 来暴露该功能，当控制器不支持 CS 时，可回退到基于 RSSI 的估计。Android 17 大幅完善了此功能：加强了安全模型，在结果中添加了功率/RSSI 报告，并将服务端胶水代码迁移到了 Kotlin。

主机能力受控制器功能位控制：

来源：`packages/modules/Bluetooth/system/gd/hci/controller.h`

```cpp
virtual bool SupportsBleChannelSounding() const = 0;
```

#### 原生距离测量管理器

原生引擎是 GD HCI 层的 `DistanceMeasurementManager`。它支持三种方法，并驱动 CS HCI 命令序列。

来源：`packages/modules/Bluetooth/system/gd/hci/distance_measurement_manager.h`

```cpp
enum DistanceMeasurementMethod {
  METHOD_AUTO,   // pick the best available method
  METHOD_RSSI,   // RSSI + TX power estimation
  METHOD_CS,     // Channel Sounding
};

void StartDistanceMeasurement(int32_t app_uid, const Address& address,
                              uint16_t connection_handle, hci::Role local_hci_role,
                              uint16_t interval, DistanceMeasurementMethod method,
                              DistanceMeasurementSightType sight_type,
                              DistanceMeasurementLocationType location_type);
void StopDistanceMeasurement(const Address& address, uint16_t connection_handle,
                             DistanceMeasurementMethod method);
```

对于一个 CS 会话，其实现（`distance_measurement_manager_impl.cc`）会驱动一个按连接维护的状态机，按顺序发出 LE 信道探测 HCI 命令：

```mermaid
sequenceDiagram
    participant App
    participant DMM as DistanceMeasurementManager
    participant HCI as HCI / Controller

    App->>DMM: StartDistanceMeasurement(METHOD_CS)
    DMM->>HCI: LE CS Read Remote Supported Capabilities
    DMM->>HCI: LE CS Set Default Settings
    DMM->>HCI: LE CS Create Config
    Note over DMM,HCI: WAIT_FOR_SECURITY_ENABLED
    DMM->>HCI: LE CS Security Enable
    HCI-->>DMM: LE CS Security Enable Complete
    DMM->>HCI: LE CS Set Procedure Parameters
    DMM->>HCI: LE CS Procedure Enable
    HCI-->>DMM: CS subevent results
    DMM-->>App: OnDistanceMeasurementResult(...)
```

结果携带的信息远不止原始距离。回调报告的距离和误差以厘米为单位，还包括方位/仰角、延迟扩展、置信度、归一化攻击检测度量（NADM）攻击级别、相对速度，以及（Android 17 新增的）远程发射功率和反射器 RSSI。

#### 测距的安全性强制

信道探测可能泄露邻近信息，因此 Android 17 添加了 `enforce_security_for_ranging` 标志，要求会话开始前必须建立**加密的 LE 安全连接**（LE Secure Connections）链路。该标志与功率/RSSI 结果标志一同定义在测距 aconfig 中：

来源：`packages/modules/Bluetooth/flags/ranging.aconfig`

当该标志被设置时，服务端管理器的 `checkLinkRequirements()` 会拒绝会话，除非设备已使用安全连接配对算法进行绑定，并且 LE 链路当前已使用 AES 和 16 字节密钥加密：

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/gatt/DistanceMeasurementManager.java`

在原生栈中，空中接口也强制执行同样的保证：状态机会先发送 `LE CS Security Enable`，待其完成后才发出 `LE CS Procedure Enable`，因此测距永远不会在未加密的链路上运行。

#### 框架与服务端接口

公共 API 位于 `android.bluetooth.le` 中：

| 类 | 来源 | 用途 |
|-------|--------|---------|
| `DistanceMeasurementManager` | `framework/java/android/bluetooth/le/DistanceMeasurementManager.java` | 启动会话，查询支持的方法 |
| `DistanceMeasurementParams` | `.../le/DistanceMeasurementParams.java` | 设备、持续时间、频率、方法 ID、CS 参数 |
| `ChannelSoundingParams` | `.../le/ChannelSoundingParams.java` | 视线类型、位置类型、CS 安全级别（1-4） |
| `DistanceMeasurementResult` | `.../le/DistanceMeasurementResult.java` | 距离、角度、NADM、速度、发射功率、RSSI |
| `DistanceMeasurementSession` | `.../le/DistanceMeasurementSession.java` | 会话句柄，包含 `Callback`（onStarted/onResult/onStopped） |
| `DistanceMeasurementMethod` | `.../le/DistanceMeasurementMethod.java` | 描述一种方法（AUTO/RSSI/CHANNEL_SOUNDING） |

服务端位于 `GattService` 内部。Android 17 将其原生胶水代码转换为 Kotlin：`DistanceMeasurementNativeInterface.kt`（JNI 调用）、`DistanceMeasurementNativeCallback.kt`（原生到框架的回调）和 `DistanceMeasurementBinder.kt`（IPC 入口点），均位于 `packages/modules/Bluetooth/android/app/src/com/android/bluetooth/gatt/` 下。

---
## 37.5 蓝牙硬件抽象层（Bluetooth HAL）

### 37.5.1 HAL 接口设计

蓝牙硬件抽象层（Bluetooth HAL）在供应商特定的控制器固件与通用 AOSP 蓝牙协议栈之间提供了一个清晰的边界。该接口在主机控制器接口（HCI）层级运作，仅处理 HCI 数据包。

源文件：`hardware/interfaces/bluetooth/aidl/android/hardware/bluetooth/IBluetoothHci.aidl`

```java
@VintfStability
interface IBluetoothHci {
    void close();
    void initialize(in IBluetoothHciCallbacks callback);
    void sendAclData(in byte[] data);
    void sendHciCommand(in byte[] command);
    void sendIsoData(in byte[] data);
    void sendScoData(in byte[] data);
}
```

该接口设计得极为精简——仅包含覆盖完整 HCI 传输的六个方法：

| 方法 | HCI 数据包类型 | 方向 |
|--------|----------------|-----------|
| `sendHciCommand()` | 命令（0x01） | 主机 → 控制器 |
| `sendAclData()` | ACL 数据（0x02） | 主机 → 控制器 |
| `sendScoData()` | SCO 数据（0x03） | 主机 → 控制器 |
| `sendIsoData()` | ISO 数据（0x05） | 主机 → 控制器 |
| `initialize()` | 设置 | 主机 → 控制器 |
| `close()` | 拆除 | 主机 → 控制器 |

### 37.5.2 HAL 回调

回调接口负责处理从控制器到主机的数据包：

源文件：`hardware/interfaces/bluetooth/aidl/android/hardware/bluetooth/IBluetoothHciCallbacks.aidl`

```java
@VintfStability
interface IBluetoothHciCallbacks {
    void aclDataReceived(in byte[] data);
    void hciEventReceived(in byte[] event);
    void initializationComplete(in Status status);
    void isoDataReceived(in byte[] data);
    void scoDataReceived(in byte[] data);
}
```

### 37.5.3 HAL 状态码

源文件：`hardware/interfaces/bluetooth/aidl/android/hardware/bluetooth/Status.aidl`

```java
@VintfStability
@Backing(type="int")
enum Status {
    SUCCESS,
    ALREADY_INITIALIZED,
    UNABLE_TO_OPEN_INTERFACE,
    HARDWARE_INITIALIZATION_ERROR,
    UNKNOWN,
}
```

### 37.5.4 AIDL 后端实现

GD 协议栈通过 AIDL 后端与 HAL 连接：

源文件：`packages/modules/Bluetooth/system/gd/hal/hci_backend_aidl.cc`

```cpp
class AidlHci : public HciBackend {
public:
  AidlHci(const char* service_name) {
    ::ndk::SpAIBinder binder(AServiceManager_waitForService(service_name));
    hci_ = aidl::android::hardware::bluetooth::IBluetoothHci::fromBinder(binder);

    // Set up death recipient to detect HAL crashes
    death_recipient_ = ::ndk::ScopedAIBinder_DeathRecipient(
        AIBinder_DeathRecipient_new([](void*) {
          log::error("The Bluetooth HAL service died.");
          log::fatal("The Bluetooth HAL died.");
        }));
    AIBinder_linkToDeath(hci_->asBinder().get(), death_recipient_.get(), this);
  }
  // ...
};
```

用于连接到 HAL 的 AIDL 服务名称：

```cpp
static constexpr char kBluetoothAidlHalInterfaceName[] =
    "android.hardware.bluetooth.IBluetoothHci";
```

`AidlHciCallbacks` 类将 HAL 回调桥接到 GD 协议栈中：

```cpp
class AidlHciCallbacks : public BnBluetoothHciCallbacks {
public:
  AidlHciCallbacks(std::shared_ptr<HciBackendCallbacks> callbacks)
      : callbacks_(callbacks) {}

  ::ndk::ScopedAStatus initializationComplete(AidlStatus status) override {
    log::assert_that(status == AidlStatus::SUCCESS, "...");
    callbacks_->initializationComplete();
    return ::ndk::ScopedAStatus::ok();
  }

  ::ndk::ScopedAStatus hciEventReceived(const std::vector<uint8_t>& packet) override {
    callbacks_->hciEventReceived(packet);
    return ::ndk::ScopedAStatus::ok();
  }
  // ... aclDataReceived, scoDataReceived, isoDataReceived
};
```

### 37.5.5 HCI 数据包流

完整的协议栈数据包流向：

```mermaid
graph LR
    subgraph "Host (Android)"
        APP["Profile Code"]
        L2CAP["L2CAP"]
        HCI_LAYER["HCI Layer (GD)"]
        HAL_IMPL["HciHal Implementation"]
        AIDL["AIDL Backend"]
    end

    subgraph "Controller"
        FW["Bluetooth Firmware"]
    end

    APP -->|"L2CAP SDU"| L2CAP
    L2CAP -->|"ACL Fragment"| HCI_LAYER
    HCI_LAYER -->|"HCI Packet"| HAL_IMPL
    HAL_IMPL -->|"sendAclData()"| AIDL
    AIDL -->|"Binder IPC"| FW

    FW -->|"Binder IPC"| AIDL
    AIDL -->|"aclDataReceived()"| HAL_IMPL
    HAL_IMPL -->|"HCI Event/Data"| HCI_LAYER
    HCI_LAYER -->|"ACL Fragment"| L2CAP
    L2CAP -->|"L2CAP SDU"| APP
```

### 37.5.6 蓝牙音频 HAL（Bluetooth Audio HAL）

除 HCI HAL 之外，蓝牙音频还使用独立的音频 HAL 接口来传输音频数据。这对于 A2DP 和低功耗音频（LE Audio）尤为重要。

源文件：`hardware/interfaces/bluetooth/audio/aidl/`

蓝牙音频 HAL 支持多种会话类型：

- A2DP 软件编码/解码
- A2DP 硬件卸载编码/解码
- 低功耗音频（LE Audio）软件编码/解码
- 低功耗音频（LE Audio）硬件卸载
- 低功耗音频（LE Audio）广播
- 免提协议（HFP）软件编码/解码

音频数据通过蓝牙协议栈与音频 HAL 之间共享的快速消息队列（FMQ）传输，避免了批量音频数据传输时的 Binder IPC 开销。

### 37.5.7 嗅探日志（Snoop Logger）

HAL 层包含一个嗅探日志器，用于捕获所有 HCI 流量以进行调试：

源文件：`packages/modules/Bluetooth/system/gd/hal/snoop_logger.h`

嗅探日志模式（通过开发者选项配置）：

| 模式 | 常量 | 描述 |
|------|----------|-------------|
| 已禁用 | `BT_SNOOP_LOG_MODE_DISABLED` | 不记录日志 |
| 已过滤 | `BT_SNOOP_LOG_MODE_FILTERED` | 仅记录头部，剥离数据 |
| 完整 | `BT_SNOOP_LOG_MODE_FULL` | 完整数据包捕获 |

嗅探日志以 BTSnoop 格式写入，兼容 Wireshark 进行分析。

---
## 37.6 配对与绑定

### 37.6.1 配对 vs 绑定

**配对（Pairing）** 是在两个设备之间建立临时安全关系的过程，涉及身份验证和密钥生成。

**绑定（Bonding）** 通过持久化存储已生成的密钥来扩展配对，使设备无需重新配对即可安全地重新连接。

### 37.6.2 安全管理器协议（SMP）

SMP 负责处理 BLE 连接的配对过程，其实现位于 `stack/smp/` 目录下。

来源：`packages/modules/Bluetooth/system/stack/smp/smp_int.h`

#### 关联模型（Association Models）

SMP 根据每个设备的 I/O 能力定义了多种配对方式：

```cpp
typedef enum : uint8_t {
  /* Legacy mode */
  SMP_MODEL_ENCRYPTION_ONLY = 0,        /* Just Works */
  SMP_MODEL_PASSKEY = 1,                /* Passkey Entry (input) */
  SMP_MODEL_OOB = 2,                    /* Out of Band */
  SMP_MODEL_KEY_NOTIF = 3,              /* Passkey Entry (display) */
  /* Secure Connections mode */
  SMP_MODEL_SEC_CONN_JUSTWORKS = 4,     /* Just Works (SC) */
  SMP_MODEL_SEC_CONN_NUM_COMP = 5,      /* Numeric Comparison */
  SMP_MODEL_SEC_CONN_PASSKEY_ENT = 6,   /* Passkey Entry (SC) */
  SMP_MODEL_SEC_CONN_PASSKEY_DISP = 7,  /* Passkey Display (SC) */
  SMP_MODEL_SEC_CONN_OOB = 8,           /* OOB (SC) */
} tSMP_ASSO_MODEL;
```

关联模型基于 I/O 能力交换来选择：

```mermaid
graph TB
    START["I/O Capability Exchange"]
    START --> SC{"Secure Connections<br/>supported?"}
    SC -->|"No"| LEGACY["Legacy Pairing"]
    SC -->|"Yes"| SECURE["Secure Connections"]

    LEGACY --> L_OOB{"OOB data<br/>available?"}
    L_OOB -->|"Yes"| L_OOB_MODEL["OOB"]
    L_OOB -->|"No"| L_IO{"I/O Capabilities"}
    L_IO -->|"NoInput/NoOutput"| L_JW["Just Works<br/>(No MITM protection)"]
    L_IO -->|"Display + Keyboard"| L_PK["Passkey Entry"]
    L_IO -->|"Display only"| L_DISP["Passkey Display"]
    L_IO -->|"Keyboard only"| L_KB["Passkey Input"]

    SECURE --> S_OOB{"OOB data<br/>available?"}
    S_OOB -->|"Yes"| S_OOB_MODEL["OOB (SC)"]
    S_OOB -->|"No"| S_IO{"I/O Capabilities"}
    S_IO -->|"NoInput/NoOutput"| S_JW["Just Works (SC)<br/>(No MITM protection)"]
    S_IO -->|"Both have Display+Keyboard"| S_NC["Numeric Comparison<br/>(6-digit number)"]
    S_IO -->|"One has Display, other Keyboard"| S_PK["Passkey Entry (SC)"]
```

#### SMP 状态机

来源：`packages/modules/Bluetooth/system/stack/smp/smp_main.cc`

SMP 状态机包含 17 个状态：

```cpp
const char* const smp_state_name[] = {
    "SMP_STATE_IDLE",
    "SMP_STATE_WAIT_APP_RSP",
    "SMP_STATE_SEC_REQ_PENDING",
    "SMP_STATE_PAIR_REQ_RSP",
    "SMP_STATE_WAIT_CONFIRM",
    "SMP_STATE_CONFIRM",
    "SMP_STATE_RAND",
    "SMP_STATE_PUBLIC_KEY_EXCH",
    "SMP_STATE_SEC_CONN_PHS1_START",
    "SMP_STATE_WAIT_COMMITMENT",
    "SMP_STATE_WAIT_NONCE",
    "SMP_STATE_SEC_CONN_PHS2_START",
    "SMP_STATE_WAIT_DHK_CHECK",
    "SMP_STATE_DHK_CHECK",
    "SMP_STATE_ENCRYPTION_PENDING",
    "SMP_STATE_BOND_PENDING",
    "SMP_STATE_CREATE_LOCAL_SEC_CONN_OOB_DATA",
    "SMP_STATE_MAX"
};
```

以及驱动状态转换的 41 个事件：

```cpp
const char* const smp_event_name[] = {
    "PAIRING_REQ_EVT",
    "PAIRING_RSP_EVT",
    "CONFIRM_EVT",
    "RAND_EVT",
    "PAIRING_FAILED_EVT",
    "ENC_INFO_EVT",
    "CENTRAL_ID_EVT",
    "ID_INFO_EVT",
    "ID_ADDR_EVT",
    "SIGN_INFO_EVT",
    "SECURITY_REQ_EVT",
    "PAIR_PUBLIC_KEY_EVT",
    "PAIR_DHKEY_CHECK_EVT",
    "PAIR_KEYPRESS_NOTIFICATION_EVT",
    "PAIR_COMMITMENT_EVT",
    // ... and more
};
```

#### SMP 命令（OTA 操作码）

```cpp
typedef enum : uint8_t {
  SMP_OPCODE_PAIRING_REQ      = 0x01,
  SMP_OPCODE_PAIRING_RSP      = 0x02,
  SMP_OPCODE_CONFIRM           = 0x03,
  SMP_OPCODE_RAND              = 0x04,
  SMP_OPCODE_PAIRING_FAILED    = 0x05,
  SMP_OPCODE_ENCRYPT_INFO      = 0x06,
  SMP_OPCODE_CENTRAL_ID        = 0x07,
  SMP_OPCODE_IDENTITY_INFO     = 0x08,
  SMP_OPCODE_ID_ADDR           = 0x09,
  // ...
} tSMP_OPCODE;
```

### 37.6.3 安全连接配对流程

安全连接（Secure Connections，蓝牙 4.2 引入）使用 ECDH（椭圆曲线 Diffie-Hellman）进行密钥交换，提供针对被动窃听的保护。

```mermaid
sequenceDiagram
    participant I as Initiator
    participant R as Responder

    Note over I,R: Phase 1: Feature Exchange
    I->>R: Pairing Request (IO Cap, Auth Req, Key Size)
    R->>I: Pairing Response (IO Cap, Auth Req, Key Size)

    Note over I,R: Phase 2: Authentication (SC)
    I->>R: Public Key (PKa)
    R->>I: Public Key (PKb)
    Note over I,R: Both compute DHKey = P256(SKx, PKy)

    alt Numeric Comparison
        I->>R: Commitment (Ca = f4(PKax, PKbx, Na, 0))
        R->>I: Commitment (Cb = f4(PKbx, PKax, Nb, 0))
        I->>R: Nonce (Na)
        R->>I: Nonce (Nb)
        Note over I,R: Both display 6-digit number<br/>Va = Vb = g2(PKax, PKbx, Na, Nb)
        Note over I,R: User confirms match
    else Passkey Entry
        Note over I,R: 20 rounds of commitment exchange<br/>using passkey bits
    else Just Works
        Note over I,R: Same as Numeric Comparison<br/>but no user verification
    end

    Note over I,R: Phase 2: Key Confirmation
    I->>R: DHKey Check (Ea)
    R->>I: DHKey Check (Eb)

    Note over I,R: Phase 3: Key Distribution
    I->>R: Encryption Info (LTK)
    I->>R: Central ID (EDIV, Rand)
    I->>R: Identity Info (IRK)
    I->>R: Identity Address
    R->>I: Identity Info (IRK)
    R->>I: Identity Address
```

### 37.6.4 密钥分发

SMP 在绑定过程中分发以下几种密钥：

| 密钥 | 用途 |
|-----|------|
| **LTK**（Long Term Key，长期密钥） | 加密后续连接 |
| **IRK**（Identity Resolving Key，身份解析密钥） | 解析可解析的私有地址 |
| **CSRK**（Connection Signature Resolving Key，连接签名解析密钥） | 对未加密数据进行签名 |
| **Link Key**（链路密钥，BR/EDR） | 跨传输密钥衍生 |

来源：`packages/modules/Bluetooth/system/stack/smp/smp_act.cc`

```cpp
const tSMP_ACT smp_distribute_act[] = {
    smp_generate_ltk,        /* SMP_SEC_KEY_TYPE_ENC  */
    smp_send_id_info,        /* SMP_SEC_KEY_TYPE_ID   */
    smp_generate_csrk,       /* SMP_SEC_KEY_TYPE_CSRK */
    smp_set_derive_link_key  /* SMP_SEC_KEY_TYPE_LK   */
};
```

### 37.6.5 经典蓝牙配对

经典蓝牙使用不同的配对机制，由 `stack/btm/` 中的蓝牙管理器（BTM）层管理。安全简单配对（SSP）协议支持：

1. **数字比较（Numeric Comparison）**：两台设备显示 6 位数字，用户确认匹配
2. **口令输入（Passkey Entry）**：用户将一台设备上显示的口令输入到另一台设备
3. **只需工作（Just Works）**：自动配对，无需用户交互（无 MITM 保护）
4. **带外（OOB）**：通过替代通道（NFC、二维码）进行密钥交换

### 37.6.6 绑定状态管理

设备管理器（`btif_dm.cc`）协调 Java 层与原生栈之间的配对过程：

来源：`packages/modules/Bluetooth/system/btif/src/btif_dm.cc`

绑定状态转换广播给应用程序：

```mermaid
stateDiagram-v2
    [*] --> BOND_NONE
    BOND_NONE --> BOND_BONDING : createBond
    BOND_BONDING --> BOND_BONDED : pairing success
    BOND_BONDING --> BOND_NONE : pairing failed/cancelled
    BOND_BONDED --> BOND_NONE : removeBond
```

### 37.6.7 密钥存储

绑定密钥持久存储在蓝牙配置文件中（`/data/misc/bluedroid/bt_config.conf` 或通过 GD 存储模块）。

来源：`packages/modules/Bluetooth/system/gd/storage/`

存储模块管理：
- 按蓝牙地址区分的每个设备分区
- 密钥材料（LTK、IRK、CSRK、Link Key）
- 设备属性（名称、类别、类型、特性）
- 配置文件特定数据（GATT 缓存、HFP 版本、AVRCP 特性）

密钥存储使用 `BluetoothKeystoreService` 进行安全密钥管理：

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/btservice/bluetoothkeystore/BluetoothKeystoreService.java`

存储键在集中式头文件中定义：

来源：`packages/modules/Bluetooth/system/gd/storage/config_keys.h`

```cpp
#define BTIF_STORAGE_SECTION_ADAPTER "Adapter"
#define BTIF_STORAGE_KEY_ADDR_TYPE "AddrType"
#define BTIF_STORAGE_KEY_ADDRESS "Address"
#define BTIF_STORAGE_KEY_ALIAS "Aliase"
#define BTIF_STORAGE_KEY_DEV_CLASS "DevClass"
#define BTIF_STORAGE_KEY_DEV_TYPE "DevType"
#define BTIF_STORAGE_KEY_HFP_VERSION "HfpVersion"
#define BTIF_STORAGE_KEY_GATT_CLIENT_DB_HASH "GattClientDatabaseHash"
#define BTIF_STORAGE_KEY_GATT_CLIENT_SUPPORTED "GattClientSupportedFeatures"
#define BTIF_STORAGE_KEY_HID_DESCRIPTOR "HidDescriptor"
// ... many more per-profile keys
```

配置文件使用简单的 INI 风格格式，每个绑定的设备都有自己的分区：

```ini
[Adapter]
Address = AA:BB:CC:DD:EE:FF
DiscoveryTimeout = 120

[11:22:33:44:55:66]
Name = MyHeadphones
DevClass = 240404
DevType = 1
AddrType = 0
Aliase = User-Friendly Name
LinkKey = 0123456789abcdef0123456789abcdef
LinkKeyType = 4
PinLength = 0
HfpVersion = 263
AvrcpControllerVersion = 259
GattClientSupportedFeatures = 03
```

### 37.6.8 跨传输密钥衍生

蓝牙 4.2 引入了跨传输密钥衍生（CTKD），允许通过一种传输（LE 或 BR/EDR）绑定的设备自动为另一种传输衍生密钥。这意味着一次配对操作即可同时保护经典和 BLE 连接。

SMP 状态机通过 `SMP_SEC_KEY_TYPE_LK` 密钥类型处理 CTKD，使用 `smp_set_derive_link_key` 动作从 LE LTK 生成 BR/EDR 链路密钥。

### 37.6.9 安全级别

蓝牙定义了多种安全级别：

| 级别 | 名称 | 身份验证 | 加密 | 要求 |
|------|------|---------|------|------|
| 1 | 无安全 | 否 | 否 | 无 |
| 2 | 未验证 | 否 | 是 | 仅加密 |
| 3 | 已验证 | 是 | 是 | MITM 保护 |
| 4 | 已验证（SC） | 是 | 是 | 安全连接 + MITM |

服务可以指定所需的安全级别。例如，支付服务需要级别 4，而一般数据服务可能接受级别 2。

---
## 37.7 蓝牙音频（Bluetooth Audio）

### 37.7.1 音频架构概述（Audio Architecture Overview）

AOSP 中的蓝牙音频涉及三个主要子系统：蓝牙协议栈（Bluetooth stack，负责编解码器协商、流管理）、音频 HAL（Audio HAL，负责音频数据路径），以及 AudioFlinger（Android 音频服务器）。

```mermaid
graph TB
    subgraph "Audio Framework"
        AF["AudioFlinger"]
        AP["AudioPolicyService"]
    end

    subgraph "Bluetooth Audio HAL"
        BT_AHAL["BluetoothAudioProvider<br/>(AIDL Audio HAL)"]
        FMQ["Fast Message Queue<br/>(Shared Memory)"]
    end

    subgraph "Bluetooth Stack"
        A2DP_ENC["A2DP Encoding<br/>(a2dp_encoding.h)"]
        CODEC["Codec Selection<br/>(a2dp_codec_config.cc)"]
        AVDTP_L["AVDTP Layer"]
        L2CAP_A["L2CAP"]
    end

    subgraph "Offload Path (Optional)"
        DSP["Audio DSP"]
    end

    AF -->|"PCM Audio"| BT_AHAL
    BT_AHAL -->|"PCM via FMQ"| A2DP_ENC
    BT_AHAL -.->|"Offload"| DSP
    A2DP_ENC -->|"Encoded Audio"| AVDTP_L
    AVDTP_L --> L2CAP_A
    CODEC --> A2DP_ENC
    AP --> AF
    DSP -.->|"Encoded Audio"| L2CAP_A
```

### 37.7.2 A2DP 编解码器协商（A2DP Codec Negotiation）

A2DP（Advanced Audio Distribution Profile）编解码器的选择是一个多步骤过程，涉及能力交换、用户偏好和硬件支持。

来源：`packages/modules/Bluetooth/system/stack/a2dp/a2dp_codec_config.cc`

编解码器框架支持标准编解码器和供应商自定义编解码器：

```cpp
#include "a2dp_aac.h"
#include "a2dp_sbc.h"
#include "a2dp_vendor.h"
#include "a2dp_vendor_aptx_constants.h"
#include "a2dp_vendor_aptx_hd_constants.h"
#include "a2dp_vendor_ldac_constants.h"

#if !defined(EXCLUDE_NONSTANDARD_CODECS)
#include "a2dp_vendor_aptx.h"
#include "a2dp_vendor_aptx_hd.h"
#include "a2dp_vendor_ldac.h"
#include "a2dp_vendor_opus.h"
#endif
```

从 OTA 能力中识别编解码器：

```cpp
std::optional<CodecId> ParseCodecId(uint8_t const media_codec_capabilities[]) {
  tA2DP_CODEC_TYPE codec_type = A2DP_GetCodecType(media_codec_capabilities);
  switch (codec_type) {
    case A2DP_MEDIA_CT_SBC:
      return CodecId::SBC;
    case A2DP_MEDIA_CT_AAC:
      return CodecId::AAC;
    case A2DP_MEDIA_CT_NON_A2DP: {
      uint32_t vendor_id = A2DP_VendorCodecGetVendorId(media_codec_capabilities);
      uint16_t codec_id = A2DP_VendorCodecGetCodecId(media_codec_capabilities);
      return static_cast<CodecId>(
          VendorCodecId(static_cast<uint16_t>(vendor_id), codec_id));
    }
    default: return std::nullopt;
  }
}
```

### 37.7.3 支持的 A2DP 编解码器

| 编解码器 | 类型 | 比特率 | 特性 |
|----------|------|--------|------|
| **SBC** | 强制 | 198–345 kbps | 通用兼容性 |
| **AAC** | 标准 | 最高 320 kbps | 相同码率下质量优于 SBC |
| **aptX** | 供应商（Qualcomm） | 352 kbps | 低延迟，质量更佳 |
| **aptX HD** | 供应商（Qualcomm） | 576 kbps | 24 位高分辨率音频 |
| **LDAC** | 供应商（Sony） | 330/660/990 kbps | 最高质量，自适应码率 |
| **Opus** | 供应商 | 可变 | 开源，通用 |
| **LC3** | 标准（LE Audio） | 可变 | LE Audio 新标准 |

每种编解码器有其对应的源文件：

来源：`packages/modules/Bluetooth/system/stack/a2dp/`

```
a2dp_sbc.cc                  -- SBC codec handling
a2dp_sbc_encoder.cc          -- SBC encoding
a2dp_aac.cc                  -- AAC codec handling
a2dp_aac_encoder.cc          -- AAC encoding
a2dp_vendor_aptx.cc          -- aptX codec handling
a2dp_vendor_aptx_encoder.cc  -- aptX encoding
a2dp_vendor_aptx_hd.cc       -- aptX HD codec handling
a2dp_vendor_aptx_hd_encoder.cc -- aptX HD encoding
a2dp_vendor_ldac.cc          -- LDAC codec handling
a2dp_vendor_ldac_encoder.cc  -- LDAC encoding
a2dp_vendor_opus.cc          -- Opus codec handling
a2dp_vendor_opus_encoder.cc  -- Opus encoding
```

### 37.7.4 编解码器协商流程（Codec Negotiation Flow）

```mermaid
sequenceDiagram
    participant SRC as Source (Phone)
    participant SNK as Sink (Headphones)
    participant HAL as Audio HAL

    Note over SRC,SNK: AVDTP Signaling
    SRC->>SNK: Discover (get SEPs)
    SNK-->>SRC: SEP list with capabilities

    SRC->>HAL: get_a2dp_configuration(remote_seps, user_prefs)
    HAL-->>SRC: Best codec configuration

    SRC->>SNK: Set Configuration (selected codec)
    SNK-->>SRC: Accept

    SRC->>SNK: Open Stream
    SNK-->>SRC: Accept

    SRC->>SNK: Start Stream
    SNK-->>SRC: Accept

    Note over SRC,SNK: Audio Streaming
    SRC->>SNK: Media Packets (encoded audio)
```

音频 HAL 通过提供者接口参与编解码器选择：

来源：`packages/modules/Bluetooth/system/audio_hal_interface/a2dp_encoding.h`

```cpp
namespace bluetooth::audio::a2dp::provider {

// Query the codec selection from the audio HAL.
// The HAL picks the best audio configuration based on remote SEPs.
std::optional<a2dp_configuration> get_a2dp_configuration(
    RawAddress peer_address,
    std::vector<a2dp_remote_capabilities> const& remote_seps,
    btav_a2dp_codec_config_t const& user_preferences,
    ::bluetooth::a2dp::CodecId user_preferred_codec_id);

// Query the codec parameters from the audio HAL.
tA2DP_STATUS parse_a2dp_configuration(
    ::bluetooth::a2dp::CodecId codec_id,
    const uint8_t* codec_info,
    btav_a2dp_codec_config_t* codec_parameters,
    std::vector<uint8_t>* vendor_specific_parameters);

}  // namespace provider
```

### 37.7.5 软件编码与硬件卸载编码（Software vs. Hardware Offload Encoding）

AOSP 支持两种音频数据路径：

**软件编码**：PCM 音频从 AudioFlinger 经过蓝牙音频 HAL 的 FMQ 流向蓝牙协议栈，协议栈使用软件编解码器（SBC、AAC、LDAC 等）进行编码，并通过 L2CAP 发送编码后的数据。

**硬件卸载编码**：PCM 音频直接从音频 DSP 路由至蓝牙控制器的硬件编码器，绕过主机 CPU。这降低了功耗和延迟。

来源：`packages/modules/Bluetooth/system/audio_hal_interface/a2dp_encoding.h`

```cpp
// Check if new bluetooth_audio is running with offloading encoders
bool is_hal_offloading();

// Initialize BluetoothAudio HAL: openProvider
bool init(bluetooth::common::MessageLoopThread* message_loop,
          StreamCallbacks const* stream_callbacks, bool offload_enabled);
```

`StreamCallbacks` 接口管理音频生命周期：

```cpp
class StreamCallbacks {
public:
  virtual Status StartStream(bool low_latency) const { return Status::FAILURE; }
  virtual Status SuspendStream() const { return Status::FAILURE; }
  virtual Status StopStream() const { return SuspendStream(); }
  virtual Status SetLatencyMode(bool low_latency) const { return Status::FAILURE; }
};
```

### 37.7.6 音频 HAL AIDL 接口（Audio HAL AIDL Interface）

蓝牙音频 HAL 使用 AIDL 接口进行通信：

来源：`packages/modules/Bluetooth/system/audio_hal_interface/aidl/`

```
client_interface_aidl.h          -- Client interface to Audio HAL
client_interface_aidl.cc         -- Implementation
bluetooth_audio_port_impl.h     -- Audio port implementation
bluetooth_audio_port_impl.cc    -- Port callbacks
a2dp/                            -- A2DP-specific audio handling
le_audio_software_aidl.h        -- LE Audio software encoding
le_audio_software_aidl.cc       -- Implementation
hfp_client_interface_aidl.h     -- HFP audio interface
hfp_client_interface_aidl.cc    -- Implementation
hearing_aid_software_encoding_aidl.h -- Hearing aid audio
```

### 37.7.7 音频路由集成（Audio Routing Integration）

当蓝牙音频设备连接时，音频策略服务会将音频路由到该设备。`A2dpService` 向 `AudioManager` 注册以接收设备回调：

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/a2dp/A2dpService.java`

```java
public class A2dpService extends ConnectableProfile {
    private final AudioManager mAudioManager;
    private final AudioManagerAudioDeviceCallback mAudioManagerAudioDeviceCallback =
            new AudioManagerAudioDeviceCallback();

    // The active device is the one currently receiving audio
    @GuardedBy("mStateMachines")
    private BluetoothDevice mActiveDevice;
}
```

完整的音频路由链：

```mermaid
graph LR
    subgraph "Audio Source"
        MEDIA["Media Player"]
    end

    subgraph "Audio Framework"
        AT["AudioTrack"]
        AF["AudioFlinger"]
        APS["AudioPolicyService"]
    end

    subgraph "Bluetooth Audio HAL"
        PROVIDER["IBluetoothAudioProvider"]
        PORT["IBluetoothAudioPort"]
    end

    subgraph "Bluetooth Stack"
        A2DP["A2DP Encoder"]
        AVDTP["AVDTP"]
    end

    subgraph "Transport"
        L2CAP["L2CAP"]
        HCI["HCI ACL"]
    end

    MEDIA --> AT
    AT --> AF
    APS -->|"Route to BT"| AF
    AF --> PROVIDER
    PROVIDER -->|"FMQ (PCM)"| PORT
    PORT --> A2DP
    A2DP -->|"Encoded frames"| AVDTP
    AVDTP --> L2CAP
    L2CAP --> HCI
```

### 37.7.8 LE Audio（Low Energy Audio）

LE Audio 代表了蓝牙音频的代际飞跃，引入了：

- **LC3 编解码器**：强制使用的编解码器，在码率减半的情况下仍能提供优于 SBC 的质量
- **多流音频**：独立传输至左右耳塞的音频流
- **广播音频**：Auracast——一个源，多个听众
- **等时信道**：保证音频传输的时序

来源：`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/le_audio/LeAudioService.java`

LE Audio 使用连接等时流（CIS，Connected Isochronous Streams）进行点对点音频传输，使用广播等时流（BIS，Broadcast Isochronous Streams）进行一对多广播。

LE Audio 的本地音频接口：

来源：`packages/modules/Bluetooth/system/audio_hal_interface/`

```
le_audio_software.h          -- LE Audio software encoding interface
le_audio_software.cc         -- Implementation
le_audio_software_aidl.h     -- AIDL-based implementation
le_audio_software_aidl.cc    -- Implementation
```

### 37.7.9 免提配置文件音频（HFP Audio）

HFP（Hands-Free Profile）音频使用面向同步连接（SCO，Synchronous Connection-Oriented）链路进行语音通话。HFP 客户端接口管理音频连接：

来源：`packages/modules/Bluetooth/system/audio_hal_interface/hfp_client_interface.h`

HFP 音频支持：

- **CVSD**：窄带编解码器（8 kHz，强制）
- **mSBC**：宽带编解码器（16 kHz，可选但广泛支持）
- **LC3**：超宽带编解码器（32 kHz，蓝牙 5.3 新增）

#### 用于语音的 SCO 与 ISO 对比

经典 HFP 使用 SCO 链路进行双向语音音频。SCO 提供：

- 固定 64 kbps 带宽
- 保证的周期性时隙
- 低延迟（约 10 ms）

LE Audio 改用 ISO（Isochronous，等时）信道，提供：

- 可变带宽
- 更好的错误恢复能力
- 支持多流
- 广播能力

在 Android 17 中，由音频框架（而非蓝牙协议栈）决定 HFP SCO 链路何时建立。HFP 配置文件（`HeadsetService` 和 `HeadsetStateMachine`）会查询 `HeadsetSystemInterface.isScoManagedByAudioEnabled()`，当返回 true 时，将 SCO 音频启动推迟到音频框架的通信设备路由，而非由配置文件驱动。该移交的框架端（已废弃的 `startBluetoothSco()` 路径、`setCommunicationDevice()` 以及音频 HAL `IBluetooth.setScoConfig()` 调用）在第 15 章第 15.12 节中介绍。

### 37.7.10 音频延迟与质量（Audio Latency and Quality）

蓝牙音频在编码、缓冲和无线传输过程中存在固有延迟。AOSP 提供了最小化延迟的机制：

来源：`packages/modules/Bluetooth/system/audio_hal_interface/a2dp_encoding.h`

```cpp
// Set low latency buffer mode allowed or disallowed
void set_audio_low_latency_mode_allowed(bool allowed);
```

典型延迟范围：

| 传输方式 | 编解码器 | 典型延迟 |
|----------|----------|----------|
| A2DP | SBC | 150–250 ms |
| A2DP | aptX 低延迟 | 40–80 ms |
| A2DP | AAC | 100–200 ms |
| LE Audio | LC3 | 20–40 ms |
| HFP | mSBC | 30–50 ms |

动态音频缓冲区（DAB，Dynamic Audio Buffer）功能允许运行时调整缓冲区大小：

```cpp
virtual uint32_t GetDabSupportedCodecs() const override;
virtual const std::array<DynamicAudioBufferCodecCapability, 32>&
    GetDabCodecCapabilities() const override;
virtual void SetDabAudioBufferTime(uint16_t buffer_time_ms) override;
```

### 37.7.11 编解码器可扩展性（Codec Extensibility）

AOSP 通过音频 HAL 提供者支持硬件定义的编解码器扩展：

来源：`packages/modules/Bluetooth/system/audio_hal_interface/aidl/provider_info.h`

这使得 SoC 供应商无需修改蓝牙协议栈即可添加专有编解码器。提供者报告其支持的编解码器，协议栈在编解码器协商期间查询提供者，以确定已连接设备是否有硬件加速编解码器可用。

---
## 37.8 动手实践

本节提供探索蓝牙协议栈的实用练习。

### 37.8.1 通过 ADB 检查蓝牙状态

查看当前蓝牙适配器状态：

```bash
# Check if Bluetooth is enabled
adb shell settings get global bluetooth_on

# Get the Bluetooth adapter address
adb shell settings get secure bluetooth_address

# Dump Bluetooth service state
adb shell dumpsys bluetooth_manager

# Dump detailed adapter service information
adb shell dumpsys bluetooth_manager AdapterService
```

### 37.8.2 捕获 HCI 日志

启用完整的 HCI 探听日志以便分析：

```bash
# Enable HCI snoop log via developer options
adb shell setprop persist.bluetooth.btsnooplogmode full

# Restart Bluetooth to apply
adb shell svc bluetooth disable
adb shell svc bluetooth enable

# Pull the snoop log
adb pull /data/misc/bluetooth/logs/btsnoop_hci.log

# Open in Wireshark
wireshark btsnoop_hci.log
```

### 37.8.3 列出已配对设备

使用 `bt_config.conf` 文件查看存储的配对信息：

```bash
# View the Bluetooth config file (requires root)
adb root
adb shell cat /data/misc/bluedroid/bt_config.conf
```

该配置文件使用 INI 格式，每个设备有独立段落：

```ini
[Adapter]
Address = AA:BB:CC:DD:EE:FF
DiscoveryTimeout = 120

[11:22:33:44:55:66]
Name = MyHeadphones
DevClass = 240404
DevType = 1
AddrType = 0
LinkKey = 0123456789abcdef0123456789abcdef
LinkKeyType = 4
```

### 37.8.4 探索 Profile 连接

查询活跃的蓝牙 Profile 连接：

```bash
# List connected A2DP devices
adb shell dumpsys bluetooth_manager A2dpService

# List connected HFP devices
adb shell dumpsys bluetooth_manager HeadsetService

# List GATT connections
adb shell dumpsys bluetooth_manager GattService
```

### 37.8.5 从命令行进行 BLE 扫描

使用 `btmgmt` 或 `bluetoothctl` 工具（在 AOSP eng 编译版本中可用）执行底层 BLE 操作：

```bash
# Using Android's internal BLE scanning (requires root)
adb root
adb shell cmd bluetooth_manager le-scan start
# Observe logcat for scan results:
adb logcat -s BtGatt.ScanManager
```

### 37.8.6 监控蓝牙事件

实时查看蓝牙状态变化和 Profile 事件：

```bash
# Filter logcat for Bluetooth events
adb logcat -s BluetoothAdapter BluetoothManagerService \
    BluetoothService AdapterService bt_btif_core

# Monitor SMP pairing
adb logcat -s smp bt_btif_dm

# Monitor A2DP codec selection
adb logcat -s bluetooth-a2dp bt_btif_av

# Monitor GATT operations
adb logcat -s BtGatt
```

### 37.8.7 构建与测试蓝牙修改

仅构建蓝牙模块：

```bash
# Build the Bluetooth APEX
m com.android.bt

# Build only the native stack
m libbt-stack

# Build and run Bluetooth unit tests
atest --host bluetooth_test_gd
atest BluetoothInstrumentationTests
```

### 37.8.8 使用蓝牙 Shell 命令

蓝牙服务提供用于测试的 Shell 接口：

```bash
# Access the Bluetooth shell
adb shell cmd bluetooth_manager

# Example commands:
adb shell cmd bluetooth_manager enable
adb shell cmd bluetooth_manager disable
adb shell cmd bluetooth_manager get-state
```

### 37.8.9 分析 A2DP 编解码器配置

查看当前 A2DP 编解码器配置：

```bash
# Dump A2DP codec status
adb shell dumpsys bluetooth_manager A2dpService | grep -i codec

# Check codec offload support
adb shell getprop persist.bluetooth.a2dp_offload.disabled
adb shell getprop ro.bluetooth.a2dp_offload.supported
```

### 37.8.10 编写简单的 BLE 扫描器

一个极简的 BLE 扫描应用：

```java
public class BleScanActivity extends Activity {
    private BluetoothLeScanner scanner;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        BluetoothManager btManager =
            (BluetoothManager) getSystemService(Context.BLUETOOTH_SERVICE);
        BluetoothAdapter adapter = btManager.getAdapter();
        scanner = adapter.getBluetoothLeScanner();

        ScanSettings settings = new ScanSettings.Builder()
            .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
            .build();

        // Filter for a specific service UUID
        ScanFilter filter = new ScanFilter.Builder()
            .setServiceUuid(ParcelUuid.fromString(
                "0000180d-0000-1000-8000-00805f9b34fb")) // Heart Rate
            .build();

        scanner.startScan(
            List.of(filter), settings, new ScanCallback() {
                @Override
                public void onScanResult(int callbackType, ScanResult result) {
                    BluetoothDevice device = result.getDevice();
                    int rssi = result.getRssi();
                    Log.d("BLE", "Found: " + device + " RSSI: " + rssi);
                }
            });
    }
}
```

### 37.8.11 编写 GATT 服务器

一个暴露自定义服务的极简 GATT 服务器：

```java
public class GattServerActivity extends Activity {
    private BluetoothGattServer gattServer;

    // Custom service and characteristic UUIDs
    private static final UUID SERVICE_UUID =
        UUID.fromString("12345678-1234-1234-1234-123456789abc");
    private static final UUID CHAR_UUID =
        UUID.fromString("12345678-1234-1234-1234-123456789abd");

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        BluetoothManager btManager =
            (BluetoothManager) getSystemService(Context.BLUETOOTH_SERVICE);

        gattServer = btManager.openGattServer(this,
            new BluetoothGattServerCallback() {
                @Override
                public void onConnectionStateChange(
                        BluetoothDevice device, int status, int newState) {
                    Log.d("GATT", "Connection state: " + newState);
                }

                @Override
                public void onCharacteristicReadRequest(
                        BluetoothDevice device, int requestId, int offset,
                        BluetoothGattCharacteristic characteristic) {
                    gattServer.sendResponse(device, requestId,
                        BluetoothGatt.GATT_SUCCESS, 0,
                        "Hello BLE".getBytes());
                }
            });

        // Create service
        BluetoothGattService service = new BluetoothGattService(
            SERVICE_UUID, BluetoothGattService.SERVICE_TYPE_PRIMARY);

        // Create characteristic
        BluetoothGattCharacteristic characteristic =
            new BluetoothGattCharacteristic(CHAR_UUID,
                BluetoothGattCharacteristic.PROPERTY_READ,
                BluetoothGattCharacteristic.PERMISSION_READ);
        service.addCharacteristic(characteristic);

        gattServer.addService(service);
    }
}
```

### 37.8.12 体验 Pandora

AOSP 包含 Pandora 蓝牙测试框架，它提供基于 gRPC 的接口用于自动化蓝牙测试：

目录：`packages/modules/Bluetooth/pandora/`

Pandora 允许对蓝牙操作进行程序化控制，用于一致性测试，包括配对、Profile 连接和数据传输。

### 37.8.13 追踪完整协议栈

要追踪从 Java 到 HCI 的蓝牙操作，可在每一层启用日志记录：

```bash
# Framework layer
adb shell setprop log.tag.BluetoothAdapter VERBOSE

# Service layer
adb shell setprop log.tag.BluetoothManagerService VERBOSE
adb shell setprop log.tag.AdapterService VERBOSE

# Profile layer
adb shell setprop log.tag.A2dpService VERBOSE
adb shell setprop log.tag.HeadsetService VERBOSE

# Native layer
adb shell setprop persist.bluetooth.btsnooplogmode full

# Collect all logs
adb logcat -b all > bluetooth_trace.log
```

### 37.8.14 理解蓝牙配置文件

查看并理解持久化的蓝牙配置：

```bash
# Location of the config file
adb root
adb shell ls -la /data/misc/bluedroid/bt_config.conf

# Count the number of bonded devices
adb shell grep -c '^\[' /data/misc/bluedroid/bt_config.conf

# List bonded device addresses
adb shell grep '^\[.*:.*:.*\]' /data/misc/bluedroid/bt_config.conf
```

### 37.8.15 调试配对问题

当蓝牙配对失败时，使用以下调试技巧：

```bash
# Watch SMP events in real-time
adb logcat -s smp bt_btif_dm bt_smp | grep -E "SMP_STATE|smp_sm_event|pairing"

# Check the HCI snoop log for pairing packets:
# 1. Enable full snoop logging
adb shell setprop persist.bluetooth.btsnooplogmode full
# 2. Reproduce the pairing
# 3. Pull and analyze the log
adb pull /data/misc/bluetooth/logs/btsnoop_hci.log
# 4. Open in Wireshark, filter: "btsmp"
```

常见配对失败原因：

- **超时**（30 秒）：一个设备未及时响应
- **认证失败**：密钥不匹配或用户拒绝
- **加密失败**：密钥生成或交换错误
- **重复尝试**：失败尝试过多，设备被临时阻止

### 37.8.16 监控 LE Audio

LE Audio 引入了可通过特定过滤器调试的新概念：

```bash
# Monitor LE Audio service
adb logcat -s LeAudioService LeAudioStateMachine

# Monitor broadcast audio
adb logcat -s LeAudioBroadcast BassClientService

# Monitor volume control
adb logcat -s VolumeControlService

# Monitor coordinated sets
adb logcat -s CsipSetCoordinatorService

# Monitor the LE Audio Peripheral (acceptor) role (Android 17)
adb logcat -s LeAudioPeripheralService PeripheralPolicyManager

# Monitor Channel Sounding / distance measurement (Android 17)
adb logcat -s DistanceMeasurementManager DistanceMeasurementNativeCallback
```

### 37.8.17 蓝牙系统属性

控制蓝牙行为的关键系统属性：

```bash
# Check all Bluetooth-related properties
adb shell getprop | grep -i bluetooth

# Important properties:
adb shell getprop persist.bluetooth.btsnooplogmode     # Snoop log mode
adb shell getprop persist.bluetooth.a2dp_offload.disabled  # A2DP offload
adb shell getprop ro.bluetooth.a2dp_offload.supported  # Offload support
adb shell getprop bluetooth.profile.a2dp.source.enabled # A2DP source
adb shell getprop bluetooth.profile.hfp.ag.enabled     # HFP AG
adb shell getprop bluetooth.profile.gatt.enabled       # GATT
```

### 37.8.18 自定义 Profile 开发

要在应用中实现自定义蓝牙 Profile：

1. **对于经典蓝牙**：使用 RFCOMM 服务器套接字：

```java
BluetoothAdapter adapter = BluetoothAdapter.getDefaultAdapter();
UUID MY_UUID = UUID.fromString("fa87c0d0-afac-11de-8a39-0800200c9a66");
BluetoothServerSocket serverSocket =
    adapter.listenUsingRfcommWithServiceRecord("MyService", MY_UUID);

// Accept connections in a background thread
BluetoothSocket socket = serverSocket.accept();
InputStream in = socket.getInputStream();
OutputStream out = socket.getOutputStream();
// ... handle data
```

2. **对于 BLE**：使用 GATT 服务器/客户端（参见第 37.8.10 节和第 37.8.11 节）

3. **对于 L2CAP CoC**（面向连接信道）：

```java
// Server side
BluetoothServerSocket l2capServer =
    adapter.listenUsingL2capChannel();
int psm = l2capServer.getPsm(); // Dynamic PSM assigned

// Client side
BluetoothSocket l2capClient =
    device.createL2capChannel(psm);
l2capClient.connect();
```

### 37.8.19 Rootcanal：虚拟蓝牙控制器

AOSP 包含 Rootcanal，一个用于在模拟器上测试的虚拟蓝牙控制器。Rootcanal 模拟蓝牙控制器，无需真实硬件，允许开发者在 Android 模拟器上测试蓝牙功能。

GD HAL 有一个特定的 Rootcanal 后端：

源代码：`packages/modules/Bluetooth/system/gd/hal/hci_hal_impl_host_rootcanal.cc`

```bash
# Run tests with Rootcanal
atest --host bluetooth_test_gd -- --rootcanal
```

---
## 概述

Android 的蓝牙子系统是一个多层、多语言的堆栈，从框架 SDK（`BluetoothManager`、`BluetoothAdapter`）向下经过系统服务（`BluetoothManagerService`、`AdapterService`），再通过原生的 Gabeldorsche/Fluoride C++/Rust 堆栈，直到与蓝牙控制器固件交互的 AIDL HAL。

关键架构亮点：

- **可更新的 APEX 模块**：整个蓝牙堆栈以 `com.android.bt` 的形式提供，可通过 Google Play 系统更新独立于完整的 OTA 更新进行升级。
- **Gabeldorsche 迁移**：原生堆栈正逐步从传统的 Fluoride（源自 Broadcom）架构现代化为模块化的 Gabeldorsche 设计，从最底层（HCI、ACL）开始向上推进。
- **Rust 集成**：通过 `cxx` FFI 桥接，内存安全组件与 C++ 共存。Rust GATT 服务器（现在位于独立的 `private_gatt` crate 中）使用仲裁器与 C++ 客户端共享 ATT 承载器，Android 17 新增了一个 Rust LE Audio crate，其中包含等时（CIG/CIS、BIG/BIS）和周期性广播同步管理器。
- **AIDL HAL**：蓝牙 HAL 在 HCI 级别运行，仅提供六个方法（`initialize`、`close`，以及四个用于 HCI 命令、ACL、SCO 和 ISO 数据包的发送方法），实现了清晰的供应商抽象。
- **丰富的 Profile 支持**：实现了超过 25 个蓝牙 Profile，从经典的 A2DP/HFP 到现代 LE Audio（包含 BAP、CSIP、VCP、MCP 和 TBS）。Android 17 新增了 LE Audio 外设（BAP 接受者）角色，使手机自身可以充当面向对等主机的 LE Audio 扬声器/麦克风。
- **测距**：Android 17 内置了信道探测（Channel Sounding）距离测量功能，采用强制性的 LE 安全连接（LE Secure Connections）安全模型，并提供更丰富的结果（NADM 攻击级别、远端 TX 功率、RSSI）。
- **硬件卸载**：音频编码可卸载到 SoC 的 DSP 以提升能效，音频 HAL 通过快速消息队列（Fast Message Queues）提供独立的数据通路。
- **全面安全**：SMP 实现所有蓝牙配对模型，包含 17 个状态的状态机，支持传统配对和安全连接配对、跨传输密钥派生（Cross-Transport Key Derivation）以及基于 RPA 的隐私保护。

蓝牙代码库展示了诸多 AOSP 模式：框架与服务之间的 binder IPC、连接原生代码的 JNI 桥接、用于协议管理的状态机（A2DP 有 4 个状态；HFP 有 7 个；SMP 有 17 个），以及用于硬件可移植性的 HAL 抽象。理解此堆栈有助于深入了解 Android 如何在其安全与权限框架内管理复杂的实时无线协议。

### 关键源码路径

| 组件 | 路径 |
|-----------|------|
| 框架 API | `packages/modules/Bluetooth/framework/java/android/bluetooth/` |
| BLE API | `packages/modules/Bluetooth/framework/java/android/bluetooth/le/` |
| 系统服务 | `packages/modules/Bluetooth/service/src/` |
| 蓝牙 APK | `packages/modules/Bluetooth/android/app/src/com/android/bluetooth/` |
| AdapterService | `packages/modules/Bluetooth/android/app/src/com/android/bluetooth/btservice/` |
| Profile 服务 | `packages/modules/Bluetooth/android/app/src/com/android/bluetooth/{a2dp,hfp,gatt,...}/` |
| Gabeldorsche (GD) | `packages/modules/Bluetooth/system/gd/` |
| GD HAL | `packages/modules/Bluetooth/system/gd/hal/` |
| GD HCI | `packages/modules/Bluetooth/system/gd/hci/` |
| GD 存储 | `packages/modules/Bluetooth/system/gd/storage/` |
| BTIF（JNI 桥接） | `packages/modules/Bluetooth/system/btif/` |
| BTA（应用层） | `packages/modules/Bluetooth/system/bta/` |
| 堆栈核心 | `packages/modules/Bluetooth/system/stack/` |
| L2CAP | `packages/modules/Bluetooth/system/stack/l2cap/` |
| SMP | `packages/modules/Bluetooth/system/stack/smp/` |
| GATT | `packages/modules/Bluetooth/system/stack/gatt/` |
| A2DP 编解码器 | `packages/modules/Bluetooth/system/stack/a2dp/` |
| Rust GATT 服务器 | `packages/modules/Bluetooth/system/rust/private_gatt/` |
| Rust LE Audio（ISO、PA 同步） | `packages/modules/Bluetooth/system/rust/src/le_audio/` |
| LE Audio 外设（原生） | `packages/modules/Bluetooth/system/bta/le_audio/server/` |
| 距离测量（CS） | `packages/modules/Bluetooth/system/gd/hci/distance_measurement_manager.h` |
| 音频 HAL 接口 | `packages/modules/Bluetooth/system/audio_hal_interface/` |
| 蓝牙 AIDL HAL | `hardware/interfaces/bluetooth/aidl/` |
| 蓝牙音频 HAL | `hardware/interfaces/bluetooth/audio/aidl/` |
| APEX 配置 | `packages/modules/Bluetooth/apex/` |
| Floss（Linux） | `packages/modules/Bluetooth/floss/` |
| Pandora 测试 | `packages/modules/Bluetooth/pandora/` |

### 延伸阅读

蓝牙规范本身可从蓝牙 SIG 官网 https://www.bluetooth.com/specifications/specs/ 免费获取。与 AOSP 相关的关键规范文档包括：

- **核心规范 6.0**：基础蓝牙规范，定义了射频、基带、L2CAP、SDP、GAP 和 GATT 协议，以及 AOSP 距离测量 API 所基于的信道探测功能。
- **A2DP 1.4**：高级音频分发 Profile 规范，定义了音频流过程和 SBC 编解码器要求。
- **HFP 1.9**：免提 Profile 规范，支持 LC3 超宽带音频。
- **AVRCP 1.6.2**：音视频遥控 Profile，支持浏览和封面艺术。
- **LE Audio（BAP、CSIP、VCP 等）**：针对 LE 传输的下一代蓝牙音频的系列规范。

在 AOSP 内部，蓝牙团队在以下位置维护文档：

- `packages/modules/Bluetooth/system/doc/` —— 原生堆栈设计文档
- `packages/modules/Bluetooth/system/gd/docs/` —— Gabeldorsche 设计文档
- `packages/modules/Bluetooth/system/gd/README.md` —— GD 概述