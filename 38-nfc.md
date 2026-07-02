# 第 38 章 NFC：近场通信

近场通信（NFC）是一种运行在 13.56 MHz 频率上的短距离无线技术，典型作用范围仅为几厘米。它基于非接触式智能卡所使用的相同 ISO/IEC 14443 和 FeliCa 标准构建，但额外增加了点对点维度。自 API level 9（Android 2.3，Gingerbread）以来，Android 就已支持 NFC，其协议栈经历了多个架构世代的演进。

NFC 的核心特征在于其极短的作用距离——通常为 0-4 厘米。这使得物理接近成为天然的身份验证因素：你必须主动触碰才能完成支付、分享或验证。无线电链路本身在某种程度上是被动的：一台设备（读取器/发起方）生成射频（RF）场，而另一台设备（标签/卡片/目标）则通过调制该场来进行通信。

---
## 38.1 NFC 架构

### 38.1.1 NFC 标准与工作模式

NFC 涵盖多项 ISO 和行业标准，每一标准在 AOSP 源码中都映射为一种 "技术"：

| 标准 | AOSP 技术 | 常见用途 |
|------|-----------|---------|
| ISO 14443-3A | NfcA | MIFARE、大多数标签 |
| ISO 14443-3B | NfcB | 电子护照、部分交通 |
| ISO 14443-4 | IsoDep | 智能卡、HCE |
| JIS X 6319-4 | NfcF | FeliCa（日本交通、支付） |
| ISO 15693 | NfcV | 图书馆标签、仓库标签 |
| ISO 14443-3A 变体 | MifareClassic | 老旧门禁卡 |
| ISO 14443-3A 变体 | MifareUltralight | 活动门票 |
| NFC-DEP (ISO 18092) | （已弃用） | 以前的 Android Beam |

Android 以三种基本模式运行 NFC：

1. **读/写器模式（Reader/Writer Mode）**——手机产生射频场，与无源标签或智能卡通信。
2. **卡模拟模式（Card Emulation Mode）**——手机模拟非接触智能卡，响应外部读卡器的射频场。可以是主机卡模拟（HCE，由应用处理器处理）或离主机模式（由安全元件处理）。
3. **点对点模式（Peer-to-Peer Mode）**——两台 NFC 设备双向交换数据。该模式曾用于 Android Beam（已在 Android 10 中弃用）。

### 38.1.2 AOSP NFC 协议栈：分层结构

Android NFC 实现形成了一个分层协议栈，从应用 Java 代码一直延伸到厂商特定硬件：

```mermaid
graph TB
    subgraph "Application Layer"
        A1["App using NfcAdapter"]
        A2["HostApduService\n(HCE)"]
        A3["HostNfcFService\n(HCE-F)"]
    end

    subgraph "Framework Layer"
        F1["android.nfc.NfcAdapter"]
        F2["android.nfc.NdefMessage\nandroid.nfc.NdefRecord"]
        F3["android.nfc.tech.*\n(NfcA, NfcB, NfcF,\nNfcV, IsoDep, Ndef, ...)"]
        F4["android.nfc.cardemulation.*\n(CardEmulation,\nHostApduService, ...)"]
    end

    subgraph "NfcService (System)"
        S1["NfcService\n(com.android.nfc)"]
        S2["NfcDispatcher"]
        S3["CardEmulationManager"]
        S4["HostEmulationManager"]
        S5["AidRoutingManager"]
    end

    subgraph "NCI / JNI Layer"
        N1["NativeNfcManager\n(dhimpl)"]
        N2["libnfc-nci\n(C library)"]
        N3["JNI Bridge\n(nfc_nci_jni)"]
    end

    subgraph "HAL Layer"
        H1["INfc (AIDL HAL)\n@VintfStability"]
        H2["INfcClientCallback"]
    end

    subgraph "Hardware"
        HW1["NFC Controller\n(NFCC)"]
        HW2["Secure Element\n(eSE / UICC)"]
    end

    A1 --> F1
    A2 --> F4
    A3 --> F4
    F1 --> S1
    F2 --> S1
    F3 --> S1
    F4 --> S3
    S1 --> S2
    S1 --> S3
    S3 --> S4
    S3 --> S5
    S1 --> N1
    N1 --> N3
    N3 --> N2
    N2 --> H1
    H1 --> H2
    H1 --> HW1
    HW1 --> HW2
```

### 38.1.3 关键源码目录

NFC 实现横跨 AOSP 源码树中的多个目录：

| 目录 | 用途 |
|------|------|
| `packages/modules/Nfc/framework/` | 公共 API：`NfcAdapter`、`NdefMessage`、`NdefRecord`、技术类 |
| `packages/modules/Nfc/NfcNci/src/com/android/nfc/` | NfcService、NfcDispatcher 及核心系统逻辑 |
| `packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/` | HCE 与卡模拟子系统 |
| `packages/modules/Nfc/NfcNci/nci/src/com/android/nfc/dhimpl/` | 原生接口（NativeNfcManager） |
| `packages/modules/Nfc/NfcNci/nci/jni/` | 连接 Java 与 libnfc-nci 的 JNI C++ 代码 |
| `packages/modules/Nfc/libnfc-nci/` | NCI 协议栈（C 库） |
| `hardware/interfaces/nfc/aidl/` | AIDL HAL 接口定义 |
| `hardware/interfaces/nfc/1.0/` 至 `1.2/` | 旧版 HIDL HAL 接口 |
| `packages/modules/Nfc/apex/` | Mainline APEX 打包 |

### 38.1.4 NfcAdapter：应用入口点

`NfcAdapter` 是面向应用的全局单例，控制所有 NFC 操作。应用通过一次静态调用来获取它：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/NfcAdapter.java
public final class NfcAdapter {
    // The three tag dispatch intents, in priority order:
    public static final String ACTION_NDEF_DISCOVERED =
            "android.nfc.action.NDEF_DISCOVERED";
    public static final String ACTION_TECH_DISCOVERED =
            "android.nfc.action.TECH_DISCOVERED";
    public static final String ACTION_TAG_DISCOVERED =
            "android.nfc.action.TAG_DISCOVERED";

    // Reader mode flags
    public static final int FLAG_READER_NFC_A = 0x1;
    public static final int FLAG_READER_NFC_B = 0x2;
    public static final int FLAG_READER_NFC_F = 0x4;
    public static final int FLAG_READER_NFC_V = 0x8;
    public static final int FLAG_READER_NFC_BARCODE = 0x10;
    public static final int FLAG_READER_SKIP_NDEF_CHECK = 0x80;
    public static final int FLAG_READER_NO_PLATFORM_SOUNDS = 0x100;
    ...
}
```

该适配器通过 Binder 接口（`INfcAdapter.aidl`）与 `NfcService` 通信。关键方法包括：

- `enableReaderMode()` / `disableReaderMode()`——独占式标签读取
- `enableForegroundDispatch()` / `disableForegroundDispatch()`——将标签路由优先发送到前台 Activity
- `isEnabled()`——检查 NFC 硬件状态
- `ignore()`——防抖忽略特定标签

### 38.1.5 NfcService：系统服务组件

`NfcService` 是核心守护进程。它有 6666 多行代码，是较大的系统服务之一。它运行在 `com.android.nfc` 进程中，具有共享 UID `android.uid.nfc`（参见 `NfcNci/AndroidManifest.xml`）。它**不是** `system_server` 的一部分——它运行在自己的进程中：

```
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
public class NfcService implements DeviceHostListener, ForegroundUtils.Callback {
    static final String TAG = "NfcService";
    public static final String SERVICE_NAME = "nfc";
    ...
}
```

NfcService 的职责：

- 通过 NCI 协议栈初始化并管理 NFC 硬件
- 处理屏幕状态变化（屏幕关闭时禁用轮询）
- 将发现的标签路由到正确的应用
- 管理 HCE 卡模拟子系统
- 维护 NFCC 路由表
- 暴露 NfcAdapter 消费的 Binder API

### 38.1.6 NFC HAL：硬件抽象层

HAL 在 NCI 协议栈与厂商的 NFC 控制器驱动之间起中介作用。当前接口基于 AIDL（`android.hardware.nfc.INfc`），带有 `@VintfStability` 注解以兼容 Mainline。HAL 提供 NCI 主机所需的精确操作：

```
// Source: hardware/interfaces/nfc/aidl/aidl_api/android.hardware.nfc/current/
//         android/hardware/nfc/INfc.aidl
@VintfStability
interface INfc {
    void open(in INfcClientCallback clientCallback);
    void close(in NfcCloseType type);
    void coreInitialized();
    void factoryReset();
    NfcConfig getConfig();
    void powerCycle();
    void preDiscover();
    int write(in byte[] data);
    void setEnableVerboseLogging(in boolean enable);
    boolean isVerboseLoggingEnabled();
    NfcStatus controlGranted();
}
```

### 38.1.7 NCI：NFC 控制器接口

NFC 控制器接口（NFC Controller Interface，NCI）是主机（应用处理器）与 NFC 控制器（NFCC）之间的标准化协议。AOSP 实现在 `libnfc-nci` 中，这是一个实现 NCI 1.0 和 2.0 规范的 C 库。

NCI 协议采用命令/响应/通知模型：

```mermaid
sequenceDiagram
    participant Host as Host (libnfc-nci)
    participant NFCC as NFC Controller

    Host->>NFCC: NCI Command (via HAL write())
    NFCC-->>Host: NCI Response (via HAL callback sendData())
    Note over Host,NFCC: Asynchronous notifications
    NFCC-->>Host: NCI Notification (via HAL callback sendData())
```

NCI 消息按组 ID（GID）和操作码 ID（OID）分类：

| GID | 用途 |
|-----|------|
| 0x00 | NCI 核心（RESET、INIT、SET_CONFIG） |
| 0x01 | 射频管理（DISCOVER、ACTIVATE） |
| 0x02 | NFCEE 管理（安全元件） |
| 0x0F | 厂商私有 |

### 38.1.8 作为 Mainline 模块（APEX）的 NFC

从最近的 Android 版本开始，NFC 协议栈被打包为 Mainline 模块（`com.android.nfcservices`），允许 Google 在不进行完整系统更新的情况下独立更新 NFC。APEX 包包含：

- `NfcNci` APK（NfcService、卡模拟、分发逻辑）
- NFC 框架类
- `libnfc-nci` 原生库
- JNI 桥接

APEX 清单位于：

```
packages/modules/Nfc/apex/manifest.json
```

### 38.1.9 端到端：从射频场到 Intent

当用户将手机靠近 NFC 标签时，完整的数据通路如下：

```mermaid
sequenceDiagram
    participant Tag as NFC Tag
    participant NFCC as NFC Controller
    participant HAL as NFC HAL
    participant NCI as libnfc-nci
    participant JNI as JNI Bridge
    participant NNM as NativeNfcManager
    participant SVC as NfcService
    participant DSP as NfcDispatcher
    participant APP as Application

    Tag->>NFCC: RF field modulation
    NFCC->>HAL: NCI notification (tag discovered)
    HAL->>NCI: sendData() callback
    NCI->>JNI: nfaConnectionCallback()
    JNI->>NNM: notifyNdefMessageListeners()
    NNM->>SVC: onRemoteEndpointDiscovered(TagEndpoint)
    SVC->>SVC: sendMessage(MSG_NDEF_TAG, tag)
    SVC->>SVC: Read NDEF data from tag
    SVC->>DSP: dispatchTag(tag, ndefMessage)
    DSP->>DSP: Build Intent with TAG, ID, NDEF extras
    DSP->>DSP: Try ACTION_NDEF_DISCOVERED
    DSP->>DSP: Try ACTION_TECH_DISCOVERED
    DSP->>DSP: Try ACTION_TAG_DISCOVERED
    DSP->>APP: startActivity(matchingIntent)
```

---
## 38.2 NfcService

### 38.2.1 服务生命周期（Service Lifecycle）

NfcService 并非传统的 Android Service 子类。它由 `NfcApplication` 在 `onCreate()` 期间创建，并以名称 `"nfc"` 注册为系统服务。该服务在整个 NFC 进程的整个生命周期内持续存在。

生命周期遵循以下阶段：

```mermaid
stateDiagram-v2
    [*] --> ProcessStart: NfcApplication.onCreate
    ProcessStart --> NfcServiceCreated: new NfcService
    NfcServiceCreated --> BootTask: TASK_BOOT
    BootTask --> NfcOn: NFC enabled in Settings
    BootTask --> NfcOff: NFC disabled in Settings
    NfcOn --> NfcTurningOff: TASK_DISABLE
    NfcTurningOff --> NfcOff: Shutdown complete
    NfcOff --> NfcTurningOn: TASK_ENABLE
    NfcTurningOn --> NfcOn: Init complete
    NfcOn --> HwError: onHwErrorReported
    HwError --> NfcTurningOff: restartStack
```

NfcService 的状态通过标准的 NfcAdapter 状态常量（NfcAdapter state constants）进行追踪：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
int mState;  // NfcAdapter.STATE_ON, STATE_TURNING_ON,
             // STATE_OFF, STATE_TURNING_OFF
```

### 38.2.2 NfcApplication：引导过程（Bootstrap）

NFC 进程通过 `NfcApplication` 启动，这是在清单中声明的 `Application` 子类：

```xml
<!-- Source: packages/modules/Nfc/NfcNci/AndroidManifest.xml -->
<application android:name=".NfcApplication"
             android:icon="@drawable/icon"
             android:label="@string/app_name"
             android:theme="@android:style/Theme.Material.Light"
```

该进程以 UID `android.uid.nfc`（`sharedUserId`）运行，从而获得对 NFC 硬件的特权访问。在启动时，`NfcApplication.onCreate()` 构造 `NfcService` 单例并注册它。

### 38.2.3 EnableDisableTask 状态机（State Machine）

NFC 硬件初始化由一个名为 `EnableDisableTask` 的 `AsyncTask` 子类处理。这可以避免在可能较慢的固件下载和 NFC 控制器初始化期间阻塞主线程：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final int TASK_ENABLE = 1;
static final int TASK_DISABLE = 2;
static final int TASK_BOOT = 3;
static final int TASK_ENABLE_ALWAYS_ON = 4;
static final int TASK_DISABLE_ALWAYS_ON = 5;
```

启用序列：

1. 检查固件（`mDeviceHost.checkFirmware()`）——可能触发固件下载
2. 初始化 NFC 控制器（`mDeviceHost.initialize()`）
3. 应用路由表（routing table）
4. 开始轮询标签（tag）

一个看门狗定时器（`INIT_WATCHDOG_MS = 90000` —— 90 秒）防止固件下载挂起。如此长的超时时间是因为在某些硬件上 NFC 固件下载可能很耗时。

### 38.2.4 屏幕状态管理（Screen State Management）

NFC 轮询行为与屏幕状态紧密相关。系统通过在屏幕关闭时减少或停止 NFC 轮询来节省电量：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
// minimum screen state that enables NFC polling
static final int NFC_POLLING_MODE = ScreenStateHelper.SCREEN_STATE_OFF_UNLOCKED;
```

`ScreenStateHelper` 将显示状态映射到五个级别，其值是位掩码（bitmask），而非序列（`packages/modules/Nfc/NfcNci/src/com/android/nfc/ScreenStateHelper.java`）：

| 屏幕状态（Screen State） | 值（Value） | 轮询行为（Polling Behavior） |
|-------------|-------|-----------------|
| `SCREEN_STATE_UNKNOWN` | `0x00` | 视为关闭 |
| `SCREEN_STATE_OFF_UNLOCKED` | `0x01` | 屏幕关闭但设备已解锁（轮询阈值） |
| `SCREEN_STATE_OFF_LOCKED` | `0x02` | 屏幕关闭且锁定 |
| `SCREEN_STATE_ON_LOCKED` | `0x04` | 有限轮询（锁屏支付） |
| `SCREEN_STATE_ON_UNLOCKED` | `0x08` | 完全轮询 |

这些值很重要，因为 `NfcService` 通过数值比较 `screenState >= NFC_POLLING_MODE` 来启用读取器轮询。当 `NFC_POLLING_MODE` 设置为 `SCREEN_STATE_OFF_UNLOCKED`（`0x01`）时，每个值大于等于 `0x01` 的状态都被允许，因此只有 `SCREEN_STATE_UNKNOWN`（`0x00`）低于阈值。由于这些常量是位掩码而非严格排序，因此决定轮询的是这个 `>=` 测试，而非字面上的“屏幕是否开启”检查。

屏幕状态变化会触发 `MSG_APPLY_SCREEN_STATE`，该消息会重新计算发现参数（discovery parameters）并相应地更新 NFCC。

### 38.2.5 消息处理器（Message Handler）

NfcService 通过一个 Handler 消息循环处理事件。所有关键操作都通过消息常量汇聚：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final int MSG_NDEF_TAG = 0;
static final int MSG_MOCK_NDEF = 3;
static final int MSG_ROUTE_AID = 5;
static final int MSG_UNROUTE_AID = 6;
static final int MSG_COMMIT_ROUTING = 7;
static final int MSG_RF_FIELD_ACTIVATED = 9;
static final int MSG_RF_FIELD_DEACTIVATED = 10;
static final int MSG_RESUME_POLLING = 11;
static final int MSG_REGISTER_T3T_IDENTIFIER = 12;
static final int MSG_DEREGISTER_T3T_IDENTIFIER = 13;
static final int MSG_TAG_DEBOUNCE = 14;
static final int MSG_APPLY_SCREEN_STATE = 16;
static final int MSG_TRANSACTION_EVENT = 17;
static final int MSG_PREFERRED_PAYMENT_CHANGED = 18;
static final int MSG_TOAST_DEBOUNCE_EVENT = 19;
static final int MSG_DELAY_POLLING = 20;
static final int MSG_CLEAR_ROUTING_TABLE = 21;
static final int MSG_UPDATE_ISODEP_PROTOCOL_ROUTE = 22;
static final int MSG_UPDATE_TECHNOLOGY_ABF_ROUTE = 23;
```

该处理器序列化原本可能产生竞争条件的 NFC 操作——尤其是标签分发（tag dispatch）、路由表提交（routing table commits）和屏幕状态变化。

### 38.2.6 标签发现：onRemoteEndpointDiscovered

当 NFC 控制器发现一个标签时，原生层通过 `DeviceHostListener` 回调传递它：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
@Override
public void onRemoteEndpointDiscovered(TagEndpoint tag) {
    Log.d(TAG, "onRemoteEndpointDiscovered");
    sendMessage(MSG_NDEF_TAG, tag);
}
```

`MSG_NDEF_TAG` 处理器随后：

1. 读取标签的技术列表和 UID
2. 尝试从标签读取 NDEF 数据
3. 使用发现的信息构建一个 `Tag` 可序列化对象（parcelable）
4. 将标签和 NDEF 消息传递给 `NfcDispatcher`
5. 播放 NFC“标签已发现”音效
6. 启动存在性检测（presence checking）以检测标签移除

### 38.2.7 DeviceHost 和 DeviceHostListener

`DeviceHost` 是抽象原生 NFC 栈的接口。`NativeNfcManager` 实现了它，而 `NfcService` 实现了其监听器：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/DeviceHost.java
public interface DeviceHost {
    public interface DeviceHostListener {
        public void onRemoteEndpointDiscovered(TagEndpoint tag);
        public void onHostCardEmulationActivated(int technology);
        public void onHostCardEmulationData(int technology, byte[] data);
        public void onHostCardEmulationDeactivated(int technology);
        public void onRemoteFieldActivated();
        public void onRemoteFieldDeactivated();
        public void onNfcTransactionEvent(byte[] aid, byte[] data, String seName);
        public void onEeUpdated();
        public void onHwErrorReported();
        public void onPollingLoopDetected(List<PollingFrame> pollingFrames);
        public void onVendorSpecificEvent(int gid, int oid, byte[] payload);
        ...
    }

    public interface TagEndpoint {
        boolean connect(int technology);
        boolean reconnect();
        boolean disconnect();
        boolean presenceCheck();
        int[] getTechList();
        byte[] getUid();
        byte[] transceive(byte[] data, boolean raw, int[] returnCode);
        boolean checkNdef(int[] out);
        byte[] readNdef();
        boolean writeNdef(byte[] data);
        NdefMessage findAndReadNdef();
        boolean formatNdef(byte[] key);
        boolean isNdefFormatable();
        boolean makeReadOnly();
        ...
    }
}
```

值得注意的是，`TagEndpoint` 接口非常丰富——它封装了对已发现标签的所有操作，从原始收发（raw transceive）到 NDEF 读取/写入/格式化。

### 38.2.8 NativeNfcManager：JNI 桥接（Bridge）

`NativeNfcManager` 是 `DeviceHost` 的实现，它通过 JNI 桥接 Java 和原生 `libnfc-nci`：

```java
// Source: packages/modules/Nfc/NfcNci/nci/src/com/android/nfc/dhimpl/NativeNfcManager.java
public class NativeNfcManager implements DeviceHost {
    static final String DRIVER_NAME = "android-nci";

    private long mNative;  // pointer to native structure

    private void loadLibrary() {
        System.loadLibrary("nfc_nci_jni");
    }

    public native boolean initializeNativeStructure();
    private native boolean doInitialize();
    private native boolean doDownload();
    ...
}
```

JNI C++ 实现位于 `NfcNci/nci/jni/`，包含以下文件：

- `NativeNfcManager.cpp` —— 控制器初始化和管理
- `NativeNfcTag.cpp` —— 标签操作（读、写、收发）
- `RoutingManager.cpp` —— AID 和技术路由（AID and technology routing）
- `NfcTag.cpp` —— 标签状态跟踪
- `HciEventManager.cpp` —— 来自安全元件（Secure Elements）的 HCI 事件

### 38.2.9 读取器模式内部机制（Reader Mode Internals）

当应用激活读取器模式时，NfcService 重新配置 NFC 控制器，禁用卡模拟（card emulation）和对等模式（peer-to-peer），专注于标签轮询：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
ReaderModeParams mReaderModeParams;

// Stored when enableReaderMode is called:
static class ReaderModeParams {
    int flags;
    IAppCallback callback;
    int presenceCheckDelay;
}
```

`ReaderModeDeathRecipient` 监控调用进程。如果该进程死亡，读取器模式会自动禁用，以防止 NFC 控制器被锁定在非标准配置中：

```mermaid
sequenceDiagram
    participant App as Application
    participant SVC as NfcService
    participant NFCC as NFC Controller

    App->>SVC: enableReaderMode(flags, callback)
    SVC->>SVC: Store ReaderModeParams
    SVC->>SVC: Link death recipient
    SVC->>NFCC: Update discovery parameters
    Note over NFCC: Card emulation disabled,<br/>polling only for specified techs

    Note over App: App dies or calls disableReaderMode
    SVC->>SVC: Death recipient fires OR explicit disable
    SVC->>NFCC: Restore normal discovery
```

### 38.2.10 路由表管理（Routing Table Management）

NFCC 维护一个路由表，决定传入的 ISO-DEP、NFC-F 和其他帧如何路由——到主机（应用处理器）、eSE 或 UICC。NfcService 通过一个延迟调度器（delayed scheduler）协调路由表更新，以合并多个快速变化：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
private final ScheduledExecutorService mRtUpdateScheduler =
        Executors.newScheduledThreadPool(1);

// On NFCEE update:
mRtUpdateScheduledTask = mRtUpdateScheduler.schedule(
    () -> {
        if (mIsHceCapable) {
            mCardEmulationManager.onTriggerRoutingTableUpdate();
        }
    },
    50,
    TimeUnit.MILLISECONDS);
```

路由由三个维度控制：

1. **AID 路由** —— 特定 AID 到特定目的地
2. **协议路由（Protocol routing）** —— ISO-DEP 帧到默认目的地
3. **技术路由（Technology routing）** —— NFC-A/B/F 帧到默认目的地

### 38.2.11 看门狗与恢复（Watchdog and Recovery）

NfcService 包含一个看门狗机制，用于检测硬件挂起并从中恢复：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final int INIT_WATCHDOG_MS = 90000;   // 90s for init (firmware download)
static final int ROUTING_WATCHDOG_MS = 6000;  // 6s for routing commits
```

当 `onHwErrorReported()` 触发时，该服务执行完整的栈重启：

```java
@Override
public void onHwErrorReported() {
    if (android.nfc.Flags.nfcEventListener() && mCardEmulationManager != null) {
        mCardEmulationManager.onInternalErrorReported(
                CardEmulation.NFC_INTERNAL_ERROR_NFC_HARDWARE_ERROR);
    }
    restartStack();
}

private void restartStack() {
    // ...
    new EnableDisableTask().execute(TASK_DISABLE);
    new EnableDisableTask().execute(TASK_ENABLE);
}
```

### 38.2.12 安全 NFC（Secure NFC）

安全 NFC 将 NFC 操作限制在解锁屏幕状态下。启用此功能后，NFCC 被配置为仅在设备解锁时响应：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final String PREF_SECURE_NFC_ON = "secure_nfc_on";
boolean mIsSecureNfcEnabled;
```

此功能针对用户希望 NFC 支付需要设备解锁的场景，防止手机放在口袋中时的非接触式欺诈（contactless fraud）。
## 38.3 NFC 硬件抽象层（HAL）

### 38.3.1 HAL 演进：从 HIDL 到 AIDL

NFC HAL 经历了三代演进：

| 版本 | 路径 | 传输方式 |
|---------|------|-----------|
| 1.0 | `hardware/interfaces/nfc/1.0/` | HIDL |
| 1.1 | `hardware/interfaces/nfc/1.1/` | HIDL |
| 1.2 | `hardware/interfaces/nfc/1.2/` | HIDL |
| AIDL v1 | `hardware/interfaces/nfc/aidl/` (版本 1) | AIDL |
| AIDL v2 | `hardware/interfaces/nfc/aidl/` (版本 2) | AIDL |

AIDL HAL 是当前标准，借助 `@VintfStability` 可在独立更新的系统分区之间正常工作。所有新设备都应实现 AIDL 版本。

### 38.3.2 INfc AIDL 接口

主 HAL 接口定义了 NCI 主机栈可在 NFC 控制器上执行的操作：

```
// Source: hardware/interfaces/nfc/aidl/aidl_api/android.hardware.nfc/current/
//         android/hardware/nfc/INfc.aidl
@VintfStability
interface INfc {
    void open(in INfcClientCallback clientCallback);
    void close(in NfcCloseType type);
    void coreInitialized();
    void factoryReset();
    NfcConfig getConfig();
    void powerCycle();
    void preDiscover();
    int write(in byte[] data);
    void setEnableVerboseLogging(in boolean enable);
    boolean isVerboseLoggingEnabled();
    NfcStatus controlGranted();
}
```

方法语义说明：

| 方法 | 用途 |
|--------|---------|
| `open()` | 给 NFC 控制器（NFCC）上电，注册数据/事件回调 |
| `close()` | 下电或置于待机状态（`DISABLE` 与 `HOST_SWITCHED_OFF` 的区别） |
| `coreInitialized()` | 通知 NCI CORE_INIT 已完成 |
| `write()` | 向 NFCC 发送 NCI 命令/数据 |
| `getConfig()` | 获取静态硬件配置 |
| `powerCycle()` | 硬重置 NFCC |
| `preDiscover()` | 发现开始前的厂商钩子 |
| `factoryReset()` | 将 NFCC 配置恢复为默认值 |
| `controlGranted()` | 授予 HAL 独占控制权 |

### 38.3.3 INfcClientCallback

回调接口用于 HAL 向 NCI 主机发送数据和事件：

```
// Source: hardware/interfaces/nfc/aidl/aidl_api/android.hardware.nfc/current/
//         android/hardware/nfc/INfcClientCallback.aidl
@VintfStability
interface INfcClientCallback {
    void sendData(in byte[] data);
    void sendEvent(in NfcEvent event, in NfcStatus status);
}
```

`sendData()` 传递来自 NFCC 的 NCI 响应和通知。`sendEvent()` 传递生命周期事件，如 `OPEN_CPLT`、`CLOSE_CPLT` 和 `ERROR`。

### 38.3.4 NfcConfig：硬件配置

`NfcConfig` 可打包（parcelable）对象包含 NCI 栈正常运行所需的静态硬件配置：

```
// Source: hardware/interfaces/nfc/aidl/aidl_api/android.hardware.nfc/current/
//         android/hardware/nfc/NfcConfig.aidl
@VintfStability
parcelable NfcConfig {
    boolean nfaPollBailOutMode;
    PresenceCheckAlgorithm presenceCheckAlgorithm;
    ProtocolDiscoveryConfig nfaProprietaryCfg;
    byte defaultOffHostRoute;
    byte defaultOffHostRouteFelica;
    byte defaultSystemCodeRoute;
    byte defaultSystemCodePowerState;
    byte defaultRoute;
    byte offHostESEPipeId;
    byte offHostSIMPipeId;
    int maxIsoDepTransceiveLength;
    byte[] hostAllowlist;
    byte[] offHostRouteUicc;
    byte[] offHostRouteEse;
    byte defaultIsoDepRoute;
    byte[] offHostSimPipeIds;
    boolean t4tNfceeEnable;
}
```

关键字段：

| 字段 | 用途 |
|-------|---------|
| `defaultRoute` | 默认 AID 路由（主机=0x00，或安全元件 SE ID） |
| `defaultOffHostRoute` | 默认非主机路由（嵌入式 SE ID） |
| `defaultOffHostRouteFelica` | 默认 FeliCa 路由（嵌入式 SE ID） |
| `offHostRouteUicc` | UICC SE 路由 ID |
| `offHostRouteEse` | 嵌入式 SE 路由 ID |
| `maxIsoDepTransceiveLength` | ISO-DEP 最大帧长度 |
| `presenceCheckAlgorithm` | 检查标签是否仍在场内的算法 |
| `t4tNfceeEnable` | 启用 Type-4 标签 NFCEE 模拟 |

### 38.3.5 NfcEvent 和 NfcStatus 枚举

HAL 对生命周期事件和状态码使用强类型枚举：

```
// Source: hardware/interfaces/nfc/aidl/.../NfcEvent.aidl
@Backing(type="int") @VintfStability
enum NfcEvent {
    OPEN_CPLT = 0,
    CLOSE_CPLT = 1,
    POST_INIT_CPLT = 2,
    PRE_DISCOVER_CPLT = 3,
    HCI_NETWORK_RESET = 4,
    ERROR = 5,
    REQUEST_CONTROL = 6,
    RELEASE_CONTROL = 7,
}

// Source: hardware/interfaces/nfc/aidl/.../NfcStatus.aidl
@Backing(type="int") @VintfStability
enum NfcStatus {
    OK = 0,
    FAILED = 1,
    ERR_TRANSPORT = 2,
    ERR_CMD_TIMEOUT = 3,
    REFUSED = 4,
}
```

`ERR_CMD_TIMEOUT` 状态尤为重要——它表示 NFCC 已停止响应，通常会触发 `onHwErrorReported()` 并重启栈。

### 38.3.6 NfcCloseType 和 PresenceCheckAlgorithm

`NfcCloseType` 控制 NFCC 的关闭方式：

```
@Backing(type="int") @VintfStability
enum NfcCloseType {
    DISABLE = 0,           // User explicitly disabled NFC
    HOST_SWITCHED_OFF = 1, // Device is shutting down
}
```

`PresenceCheckAlgorithm` 控制 NCI 栈如何验证标签仍处于场内：

```
@Backing(type="byte") @VintfStability
enum PresenceCheckAlgorithm {
    DEFAULT = 0,      // Let the stack choose
    I_BLOCK = 1,      // Send ISO-DEP I-Block
    ISO_DEP_NAK = 2,  // Send ISO-DEP NAK
}
```

### 38.3.7 ProtocolDiscoveryConfig

`ProtocolDiscoveryConfig` 可打包对象控制在轮询期间发现哪些 NFC 协议。它映射到 NCI 栈在 NFCC 中配置的 NCI RF 发现参数。

### 38.3.8 HAL 的打开-写入-关闭生命周期

HAL 遵循严格的生命周期：

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Opening: open callback
    Opening --> Opened: OPEN_CPLT event
    Opened --> CoreInit: coreInitialized
    CoreInit --> Ready: POST_INIT_CPLT event
    Ready --> PreDiscover: preDiscover
    PreDiscover --> Discovering: PRE_DISCOVER_CPLT event
    Ready --> Writing: write nciCommand
    Writing --> Ready: Command acknowledged
    Ready --> Closing: close type
    Closing --> Closed: CLOSE_CPLT event
    Ready --> PowerCycle: powerCycle
    PowerCycle --> Closed: Cycle complete
```

关键不变性在于：`write()` 只能在 `open()` 完成（通过 `OPEN_CPLT` 信号指示）之后调用。`coreInitialized()` 调用表明主机已完成其 NCI CORE_INIT 序列，HAL 可执行任何初始化后的厂商特定操作。

### 38.3.9 通过 HAL 的 NCI 数据流

所有 NCI 协议数据通过两条路径流动：

```mermaid
graph LR
    subgraph "Host to NFCC"
        H2N1["libnfc-nci"] -->|"NCI Command bytes"| H2N2["INfc.write()"]
        H2N2 --> H2N3["NFCC Hardware"]
    end

    subgraph "NFCC to Host"
        N2H1["NFCC Hardware"] -->|"NCI Response/Notification"| N2H2["INfcClientCallback.sendData()"]
        N2H2 --> N2H3["libnfc-nci"]
    end
```

HAL 实现负责组帧。某些控制器使用 SPI、I2C 或 UART 作为物理传输，但这隐藏于 HAL 抽象层之后。

### 38.3.10 libnfc-nci：NCI 栈

`libnfc-nci` 库（`packages/modules/Nfc/libnfc-nci/`）用 C 语言实现 NCI 协议。它管理：

- NCI 命令组装与响应解析
- RF 发现状态机
- 标签激活与数据交换
- NFCEE（安全元件）管理
- 监听模式（卡模拟）协议处理

库结构：

```
libnfc-nci/
  src/
    nfc/          # Core NFC logic
    nfa/          # NFA (NFC Adaptation) layer
    gki/          # Generic Kernel Interface (threading)
    hal/          # HAL adaptation layer
    include/      # Headers
  conf/           # Configuration files
```

### 38.3.11 NFC HAL 的 VTS 测试

NFC HAL 的 VTS（供应商测试套件）测试用于确保合规性：

```
hardware/interfaces/nfc/aidl/vts/
```

这些测试验证：

- `open()` / `close()` 生命周期
- `write()` 返回正确的字节计数
- `getConfig()` 返回有效的配置
- 事件和数据的回调传递
- `powerCycle()` 正确重置控制器

---
## 38.4 NDEF：NFC 数据交换格式

### 38.4.1 什么是 NDEF

NDEF (NFC Data Exchange Format) 是一种轻量级二进制格式，由 NFC 论坛标准化，用于编码结构化载荷。它与传输无关——尽管为 NFC 设计，但该格式本身可经由任何通道使用。

NDEF 有两个主要概念：

- **NdefMessage**——一个包含一条或多条记录的容器
- **NdefRecord**——单个类型化的载荷（URI、文本、MIME 数据等）

Android 将这些表示为 `android.nfc.NdefMessage` 和 `android.nfc.NdefRecord`。

### 38.4.2 NdefMessage：容器

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/NdefMessage.java
public final class NdefMessage implements Parcelable {
    private final NdefRecord[] mRecords;

    // Construct from raw bytes (e.g., read from tag)
    public NdefMessage(byte[] data) throws FormatException { ... }

    // Construct from records
    public NdefMessage(NdefRecord[] records) { ... }
    public NdefMessage(NdefRecord record, NdefRecord... records) { ... }

    // Get all records
    public NdefRecord[] getRecords() { return mRecords; }

    // Serialize to bytes (e.g., for writing to tag)
    public byte[] toByteArray() { ... }
}
```

消息中的第一条记录具有特殊重要性——标签分发系统使用它来决定启动哪个应用程序。

### 38.4.3 NdefRecord：载荷单元

每个 `NdefRecord` 携带一个类型化的载荷：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/NdefRecord.java
public final class NdefRecord implements Parcelable {
    // Constructor
    public NdefRecord(short tnf, byte[] type, byte[] id, byte[] payload) { ... }

    // Factory methods
    public static NdefRecord createUri(Uri uri) { ... }
    public static NdefRecord createUri(String uriString) { ... }
    public static NdefRecord createMime(String mimeType, byte[] mimeData) { ... }
    public static NdefRecord createExternal(
            String domain, String type, byte[] data) { ... }
    public static NdefRecord createTextRecord(
            String languageCode, String text) { ... }
    public static NdefRecord createApplicationRecord(
            String packageName) { ... }

    // Accessors
    public short getTnf() { ... }
    public byte[] getType() { ... }
    public byte[] getId() { ... }
    public byte[] getPayload() { ... }

    // Convenience converters
    public Uri toUri() { ... }
    public String toMimeType() { ... }
}
```

### 38.4.4 TNF：类型名称格式

3 位的 TNF 字段对类型字段应如何解释进行分类：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/NdefRecord.java
public static final short TNF_EMPTY = 0x00;
public static final short TNF_WELL_KNOWN = 0x01;
public static final short TNF_MIME_MEDIA = 0x02;
public static final short TNF_ABSOLUTE_URI = 0x03;
public static final short TNF_EXTERNAL_TYPE = 0x04;
public static final short TNF_UNKNOWN = 0x05;
public static final short TNF_UNCHANGED = 0x06;
```

| TNF | 名称 | 类型字段含义 |
|-----|------|-------------|
| 0x00 | 空 | 无类型，无载荷 |
| 0x01 | 已知 | NFC 论坛 RTD 类型（URI、文本、智能海报） |
| 0x02 | MIME 媒体 | RFC 2046 MIME 类型字符串 |
| 0x03 | 绝对 URI | RFC 3986 绝对 URI |
| 0x04 | 外部类型 | 反向域名自定义类型 |
| 0x05 | 未知 | 未知类型（例如 application/octet-stream） |
| 0x06 | 未更改 | 延续块（不暴露给应用） |

### 38.4.5 已知 RTD 类型

NFC 论坛为常见的已知类型定义了记录类型定义（Record Type Definition，RTD）常量：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/NdefRecord.java
public static final byte[] RTD_TEXT = {0x54};              // "T"
public static final byte[] RTD_URI = {0x55};               // "U"
public static final byte[] RTD_SMART_POSTER = {0x53, 0x70}; // "Sp"
public static final byte[] RTD_ALTERNATIVE_CARRIER = {0x61, 0x63}; // "ac"
public static final byte[] RTD_HANDOVER_CARRIER = {0x48, 0x63};    // "Hc"
public static final byte[] RTD_HANDOVER_REQUEST = {0x48, 0x72};    // "Hr"
public static final byte[] RTD_HANDOVER_SELECT = {0x48, 0x73};     // "Hs"
```

```mermaid
graph TD
    WK["TNF_WELL_KNOWN (0x01)"]
    WK --> URI["RTD_URI 'U'\nURLs with prefix compression"]
    WK --> TEXT["RTD_TEXT 'T'\nHuman-readable text"]
    WK --> SP["RTD_SMART_POSTER 'Sp'\nURI + metadata"]
    WK --> AC["RTD_ALTERNATIVE_CARRIER 'ac'\nHandover negotiation"]
    WK --> HC["RTD_HANDOVER_CARRIER 'Hc'\nCarrier description"]
    WK --> HR["RTD_HANDOVER_REQUEST 'Hr'\nHandover request"]
    WK --> HS["RTD_HANDOVER_SELECT 'Hs'\nHandover select"]
```

### 38.4.6 URI 记录编码与前缀压缩

URI 记录使用高效的前缀压缩方案。载荷的第一个字节是前缀索引：

| 索引 | 前缀 | 索引 | 前缀 |
|------|------|------|------|
| 0x00 | (none) | 0x01 | `http://www.` |
| 0x02 | `https://www.` | 0x03 | `http://` |
| 0x04 | `https://` | 0x05 | `tel:` |
| 0x06 | `mailto:` | 0x07 | `ftp://anonymous:anonymous@` |
| 0x08 | `ftp://ftp.` | 0x09 | `ftps://` |
| 0x0A | `sftp://` | 0x0B | `smb://` |
| 0x0C | `nfs://` | 0x0D | `ftp://` |
| 0x0E | `dav://` | 0x0F | `news:` |
| 0x10 | `telnet://` | 0x11 | `imap:` |
| 0x12 | `rtsp://` | 0x13 | `urn:` |
| 0x14 | `pop:` | 0x15 | `sip:` |
| 0x16 | `sips:` | 0x17 | `tftp:` |
| 0x18 | `btspp://` | 0x19 | `btl2cap://` |
| 0x1A | `btgoep://` | 0x1B | `tcpobex://` |
| 0x1C | `irdaobex://` | 0x1D | `file://` |
| 0x1E | `urn:epc:id:` | 0x1F | `urn:epc:tag:` |
| 0x20 | `urn:epc:pat:` | 0x21 | `urn:epc:raw:` |
| 0x22 | `urn:epc:` | 0x23 | `urn:nfc:` |

例如，`https://android.com` 被编码为 `0x04` + `android.com`（9 字节而非 22 字节）。`createUri()` 工厂方法会自动处理此操作。

### 38.4.7 文本记录编码

文本记录（`RTD_TEXT`）编码：

- 状态字节：位 7 = 编码（0=UTF-8，1=UTF-16），位 5-0 = 语言代码长度
- 语言代码（IANA 格式，例如 "en"、"ja"）
- 文本载荷

```
Byte layout:
[Status] [Language Code] [Text]
  1 byte   N bytes        M bytes

Status byte:
  Bit 7: 0 = UTF-8, 1 = UTF-16
  Bit 6: Reserved
  Bits 5-0: Language code length
```

### 38.4.8 智能海报记录

智能海报（`RTD_SMART_POSTER`）是一条嵌套的 NDEF 消息，包含多条共同描述"海报"的记录：

```mermaid
graph TD
    SP["Smart Poster Record\nTNF=0x01, Type='Sp'"]
    SP --> URI["URI Record\n(mandatory)"]
    SP --> TITLE["Title Record\nRTD_TEXT (optional)"]
    SP --> ACTION["Action Record\n(optional: open/save/edit)"]
    SP --> ICON["Icon Record\nMIME image (optional)"]
    SP --> SIZE["Size Record\n(optional)"]
    SP --> TYPE["Type Record\nMIME type (optional)"]
```

智能海报记录的载荷本身是一条有效的 NDEF 消息。Android 标签分发系统会解包智能海报，并根据嵌入的 URI 进行分发。

### 38.4.9 MIME 类型记录

MIME 记录（`TNF_MIME_MEDIA`）携带带有标准 MIME 类型的任意二进制数据：

```java
// Create a MIME record
NdefRecord mimeRecord = NdefRecord.createMime(
    "application/vnd.example.myapp",
    myPayloadBytes
);
```

标签分发系统使用 MIME 类型进行 Intent 匹配，允许应用在其清单中注册特定的 MIME 类型。

### 38.4.10 外部类型记录与 Android 应用记录

外部类型记录（`TNF_EXTERNAL_TYPE`）使用反向域名命名自定义类型：

```java
NdefRecord extRecord = NdefRecord.createExternal(
    "example.com",        // domain
    "mytype",             // type
    myPayloadBytes        // data
);
// Results in type: "example.com:mytype"
```

**Android 应用记录（Android Application Record，AAR）** 是一种特殊的外部类型，强制分发到特定的软件包：

```java
NdefRecord aar = NdefRecord.createApplicationRecord("com.example.myapp");
// TNF = TNF_EXTERNAL_TYPE
// Type = "android.com:pkg"
// Payload = "com.example.myapp"
```

当 NDEF 消息中存在 AAR 时，Android 保证指定的应用将处理该标签。如果应用未安装，Play 商店将打开以安装它。

### 38.4.11 NDEF 二进制格式（传输时）

NDEF 记录头的二进制格式：

```
Byte 0 (flags):
  Bit 7 (MB): Message Begin -- first record in message
  Bit 6 (ME): Message End -- last record in message
  Bit 5 (CF): Chunk Flag -- record is a chunk
  Bit 4 (SR): Short Record -- payload length is 1 byte
  Bit 3 (IL): ID Length present
  Bits 2-0: TNF (Type Name Format)

Byte 1: TYPE_LENGTH
Byte 2: PAYLOAD_LENGTH (1 byte if SR=1, 4 bytes if SR=0)
Byte 3: ID_LENGTH (only if IL=1)
Bytes N: TYPE
Bytes N: ID (only if IL=1)
Bytes N: PAYLOAD
```

```mermaid
graph LR
    subgraph "NDEF Message"
        R1["Record 1\nMB=1, ME=0"]
        R2["Record 2\nMB=0, ME=0"]
        R3["Record 3\nMB=0, ME=1"]
    end
    R1 --> R2 --> R3

    subgraph "Record Structure"
        F["Flags\n(1 byte)"]
        TL["Type Length\n(1 byte)"]
        PL["Payload Length\n(1 or 4 bytes)"]
        IL["ID Length\n(0 or 1 byte)"]
        T["Type\n(N bytes)"]
        I["ID\n(N bytes)"]
        P["Payload\n(N bytes)"]
    end
    F --> TL --> PL --> IL --> T --> I --> P
```

### 38.4.12 在代码中创建 NDEF 记录

常见的 NDEF 构造模式：

```java
// URI record
NdefRecord uriRecord = NdefRecord.createUri("https://android.com");

// Text record
NdefRecord textRecord = NdefRecord.createTextRecord("en", "Hello NFC");

// MIME record
NdefRecord mimeRecord = NdefRecord.createMime(
    "application/json",
    "{\"key\":\"value\"}".getBytes(StandardCharsets.UTF_8)
);

// Android Application Record (AAR)
NdefRecord aarRecord = NdefRecord.createApplicationRecord("com.example.app");

// Compose a message with URI + AAR
NdefMessage message = new NdefMessage(uriRecord, aarRecord);

// Serialize for writing to tag
byte[] rawBytes = message.toByteArray();
```

---
## 38.5 标签分发系统

### 38.5.1 分发优先级链

Android 的标签分发系统遵循严格的优先级链，以确定哪个应用处理发现的标签：

```mermaid
graph TD
    TAG["Tag Discovered"]
    FD{"Foreground\nDispatch\nActive?"}
    NDEF{"Has NDEF\nMessage?"}
    NDEF_MATCH{"App matches\nACTION_NDEF_\nDISCOVERED?"}
    TECH_MATCH{"App matches\nACTION_TECH_\nDISCOVERED?"}
    TAG_MATCH{"App matches\nACTION_TAG_\nDISCOVERED?"}
    FD_DELIVER["Deliver to\nforeground activity"]
    NDEF_DELIVER["Launch NDEF\nmatching activity"]
    TECH_DELIVER["Launch TECH\nmatching activity"]
    TAG_DELIVER["Launch TAG\nmatching activity"]
    DROP["No handler found\n(tag ignored)"]

    TAG --> FD
    FD -->|Yes| FD_DELIVER
    FD -->|No| NDEF
    NDEF -->|Yes| NDEF_MATCH
    NDEF -->|No| TECH_MATCH
    NDEF_MATCH -->|Yes| NDEF_DELIVER
    NDEF_MATCH -->|No| TECH_MATCH
    TECH_MATCH -->|Yes| TECH_DELIVER
    TECH_MATCH -->|No| TAG_MATCH
    TAG_MATCH -->|Yes| TAG_DELIVER
    TAG_MATCH -->|No| DROP
```

### 38.5.2 ACTION_NDEF_DISCOVERED：最高优先级

`ACTION_NDEF_DISCOVERED` 是最具体的意图（Intent）。系统会检查第一个 `NdefMessage` 中的第一个 `NdefRecord`，并构建一个包含以下内容的意图：

- **URI 数据**：如果记录是 URI 或 Smart Poster
- **MIME 类型**：如果记录是 MIME 类型记录

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
public Intent setNdefIntent() {
    intent.setAction(NfcAdapter.ACTION_NDEF_DISCOVERED);
    if (ndefUri != null) {
        intent.setData(ndefUri);
        return intent;
    } else if (ndefMimeType != null) {
        intent.setType(ndefMimeType);
        return intent;
    }
    return null;
}
```

活动通过意图过滤器（Intent Filter）注册以捕获特定的 URI 或 MIME 类型：

```xml
<activity android:name=".NfcHandler">
    <intent-filter>
        <action android:name="android.nfc.action.NDEF_DISCOVERED" />
        <category android:name="android.intent.category.DEFAULT" />
        <data android:scheme="https" android:host="example.com" />
    </intent-filter>
</activity>
```

### 38.5.3 ACTION_TECH_DISCOVERED：技术匹配

如果没有活动处理 `ACTION_NDEF_DISCOVERED`，系统会回退到 `ACTION_TECH_DISCOVERED`。该意图基于标签支持的技术进行匹配，而不是负载内容。

活动通过指向 XML 资源的 `meta-data` 元素声明兴趣：

```xml
<!-- AndroidManifest.xml -->
<activity android:name=".TechHandler">
    <intent-filter>
        <action android:name="android.nfc.action.TECH_DISCOVERED" />
    </intent-filter>
    <meta-data android:name="android.nfc.action.TECH_DISCOVERED"
               android:resource="@xml/nfc_tech_filter" />
</activity>
```

过滤器 XML 在 `tech-list` 内部使用 AND 关系，在 `tech-list` 组之间使用 OR 关系：

```xml
<!-- res/xml/nfc_tech_filter.xml -->
<resources>
    <!-- Match any tag with NfcA AND Ndef -->
    <tech-list>
        <tech>android.nfc.tech.NfcA</tech>
        <tech>android.nfc.tech.Ndef</tech>
    </tech-list>

    <!-- OR match any tag with NfcF -->
    <tech-list>
        <tech>android.nfc.tech.NfcF</tech>
    </tech-list>
</resources>
```

匹配逻辑：如果任意一个 `tech-list` 是标签技术列表的**子集**，则标签匹配。

### 38.5.4 ACTION_TAG_DISCOVERED：通用回退

`ACTION_TAG_DISCOVERED` 是优先级最低的回退。它匹配任何 NFC 标签，无论内容或技术如何。这被设计为最后的手段——设计良好的应用应使用更具体的意图：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
public Intent setTagIntent() {
    intent.setData(null);
    intent.setType(null);
    intent.setAction(NfcAdapter.ACTION_TAG_DISCOVERED);
    return intent;
}
```

### 38.5.5 NfcDispatcher：分发引擎

`NfcDispatcher` 协调整个分发链：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
class NfcDispatcher {
    static final int DISPATCH_SUCCESS = 1;
    static final int DISPATCH_FAIL = 2;
    static final int DISPATCH_UNLOCK = 3;

    private PendingIntent mOverrideIntent;         // foreground dispatch
    private IntentFilter[] mOverrideFilters;        // foreground dispatch filters
    private String[][] mOverrideTechLists;          // foreground dispatch techs
    private final RegisteredComponentCache mTechListFilters; // tech discovery cache
    ...
}
```

分发流程：

1. 检查前台分发覆盖（`mOverrideIntent`）
2. 尝试 `ACTION_NDEF_DISCOVERED`（带 URI 或 MIME 类型）
3. 尝试 `ACTION_VIEW`（带 URI，用于网页 URL）
4. 尝试 `ACTION_TECH_DISCOVERED`（技术匹配）
5. 尝试 `ACTION_TAG_DISCOVERED` 作为最终回退
6. 如果无匹配，返回 `DISPATCH_FAIL`

### 38.5.6 DispatchInfo：构建意图

`DispatchInfo` 是一个辅助类，用于构建包含所有必要附加数据（Extras）的分发意图：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
static class DispatchInfo {
    public final Intent intent;
    public final Tag tag;
    final Uri ndefUri;
    final String ndefMimeType;

    DispatchInfo(Context context, NfcInjector nfcInjector,
            Tag tag, NdefMessage message) {
        intent = new Intent();
        intent.putExtra(NfcAdapter.EXTRA_TAG, tag);
        intent.putExtra(NfcAdapter.EXTRA_ID, tag.getId());
        if (message != null) {
            intent.putExtra(NfcAdapter.EXTRA_NDEF_MESSAGES,
                    new NdefMessage[] {message});
            ndefUri = message.getRecords()[0].toUri();
            ndefMimeType = message.getRecords()[0].toMimeType();
        } else {
            ndefUri = null;
            ndefMimeType = null;
        }
        ...
    }
}
```

提供给接收活动的意图附加数据：

| 附加数据 | 类型 | 目的 |
|---------|------|------|
| `EXTRA_TAG` | `Tag` | 发现的标签对象 |
| `EXTRA_ID` | `byte[]` | 标签 UID |
| `EXTRA_NDEF_MESSAGES` | `NdefMessage[]` | NDEF 消息（如果有） |

### 38.5.7 前台分发覆盖

前台分发使当前可见的活动对标签事件具有最高优先级，绕过正常的分发链：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
public synchronized void setForegroundDispatch(PendingIntent intent,
        IntentFilter[] filters, String[][] techLists) {
    mOverrideIntent = intent;
    mOverrideFilters = filters;
    mOverrideTechLists = techLists;
    ...
}
```

当前台分发处于活动状态且发现标签时：

1. 如果 `mOverrideFilters` 为 null 或标签与某个过滤器匹配，则交付给 `mOverrideIntent`
2. 该标签**不会**通过正常链分发

如果活动进入后台，分发将通过 `ForegroundUtils.Callback` 自动清除：

```java
class ForegroundCallbackImpl implements ForegroundUtils.Callback {
    @Override
    public void onUidToBackground(int uid) {
        synchronized (NfcDispatcher.this) {
            if (mForegroundUid == uid) {
                setForegroundDispatch(null, null, null);
            }
        }
    }
}
```

### 38.5.8 Tech-List XML 过滤器格式

Tech-list XML 文件由 `RegisteredComponentCache` 解析，该缓存维护所有具有 `ACTION_TECH_DISCOVERED` 过滤器的活动缓存：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
private final RegisteredComponentCache mTechListFilters;

// Initialized with:
mTechListFilters = new RegisteredComponentCache(mContext,
        NfcAdapter.ACTION_TECH_DISCOVERED,
        NfcAdapter.ACTION_TECH_DISCOVERED);
```

可用的过滤器技术类：

| 类 | ISO 标准 |
|------|-------------|
| `android.nfc.tech.NfcA` | ISO 14443-3A |
| `android.nfc.tech.NfcB` | ISO 14443-3B |
| `android.nfc.tech.NfcF` | JIS X 6319-4 (FeliCa) |
| `android.nfc.tech.NfcV` | ISO 15693 |
| `android.nfc.tech.IsoDep` | ISO 14443-4 |
| `android.nfc.tech.Ndef` | NDEF 格式化 |
| `android.nfc.tech.NdefFormatable` | 可进行 NDEF 格式化 |
| `android.nfc.tech.MifareClassic` | NXP MIFARE Classic |
| `android.nfc.tech.MifareUltralight` | NXP MIFARE Ultralight |
| `android.nfc.tech.NfcBarcode` | Kovio/Thinfilm 条码 |

### 38.5.9 标签应用偏好列表

Android 支持每个用户的偏好列表，用于控制哪些应用接收标签事件。用户可以静音特定应用，使其不接收 NFC 标签分发：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
HashMap<Integer, HashMap<String, Boolean>> mTagAppPrefList =
        new HashMap<Integer, HashMap<String, Boolean>>();
```

分发引擎在交付意图前检查此列表：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
List<ResolveInfo> checkPrefList(List<ResolveInfo> activities, int userId) {
    // ...
    Map<String, Boolean> preflist =
            mNfcAdapter.getTagIntentAppPreferenceForUser(userId);
    if (preflist.containsKey(pkgName)) {
        if (!preflist.get(pkgName)) {
            // Muted -- remove from candidate list
            filtered.remove(resolveInfo);
        }
    }
    // ...
}
```

### 38.5.10 多用户分发

标签分发尊重 Android 的多用户模型。分发器首先尝试当前前台用户，然后回退到其他活跃用户配置文件：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java
boolean tryStartActivity() {
    // Try current user
    List<ResolveInfo> activities = queryNfcIntentActivitiesAsUser(
            packageManager, intent,
            UserHandle.of(ActivityManager.getCurrentUser()));
    // ...
    if (activities.size() > 0) {
        context.startActivityAsUser(rootIntent, UserHandle.CURRENT);
        return true;
    }
    // Try other active users
    List<UserHandle> userHandles = getCurrentActiveUserHandles();
    // ...
}
```

### 38.5.11 标签意图的清单注册

处理 NFC 标签的完整清单注册：

```xml
<manifest ...>
    <uses-permission android:name="android.permission.NFC" />
    <uses-feature android:name="android.hardware.nfc"
                  android:required="true" />

    <application ...>
        <!-- Handle NDEF URI tags -->
        <activity android:name=".NdefUriActivity"
                  android:exported="true">
            <intent-filter>
                <action android:name="android.nfc.action.NDEF_DISCOVERED" />
                <category android:name="android.intent.category.DEFAULT" />
                <data android:scheme="https"
                      android:host="example.com"
                      android:pathPrefix="/nfc/" />
            </intent-filter>
        </activity>

        <!-- Handle NDEF MIME tags -->
        <activity android:name=".NdefMimeActivity"
                  android:exported="true">
            <intent-filter>
                <action android:name="android.nfc.action.NDEF_DISCOVERED" />
                <category android:name="android.intent.category.DEFAULT" />
                <data android:mimeType="application/vnd.example.mydata" />
            </intent-filter>
        </activity>

        <!-- Handle specific tech tags -->
        <activity android:name=".TechActivity"
                  android:exported="true">
            <intent-filter>
                <action android:name="android.nfc.action.TECH_DISCOVERED" />
            </intent-filter>
            <meta-data android:name="android.nfc.action.TECH_DISCOVERED"
                       android:resource="@xml/tech_filter" />
        </activity>

        <!-- Catch-all for any tag -->
        <activity android:name=".TagCatchAllActivity"
                  android:exported="true">
            <intent-filter>
                <action android:name="android.nfc.action.TAG_DISCOVERED" />
                <category android:name="android.intent.category.DEFAULT" />
            </intent-filter>
        </activity>
    </application>
</manifest>
```

### 38.5.12 标签分发的常见陷阱

1. **仅注册 `ACTION_TAG_DISCOVERED`** —— 这仅在不存在更具体的处理程序时捕获标签。应优先使用 `ACTION_NDEF_DISCOVERED` 或 `ACTION_TECH_DISCOVERED`。

2. **忘记 `android:exported="true"`** —— 标签分发使用隐式意图（Implicit Intent），在 Android 12+ 上需要导出的活动。

3. **不处理多条记录的消息** —— 分发系统仅检查第一条记录。其他记录（如 AAR）必须显式处理。

4. **缺少 DEFAULT 类别** —— `ACTION_NDEF_DISCOVERED` 和 `ACTION_TAG_DISCOVERED` 要求意图过滤器中包含 `CATEGORY_DEFAULT`。

5. **不使用前台分发** —— 对于需要保证标签访问的应用（如标签写入器），前台分发可避免活动选择器。

### 38.5.13 捆绑的标签查看器应用

AOSP 在 `packages/apps/Tag/`（包名 `com.android.apps.tag`）中提供了一个用于分发链底部的小型参考处理程序。它是一个特权应用，具有一个活动 `TagViewer`，当没有更具体的处理程序声明时，显示扫描的 NDEF 标签内容。

其注册展示了 38.5.1 中的通用捕获模式。活动设置 `android:priority="-10"`，以便任何其他匹配的处理程序在选择器排序中获胜，并且它使用单一技术 `android.nfc.tech.Ndef` 的 tech-list 过滤 `TECH_DISCOVERED`（`packages/apps/Tag/res/xml/filter_nfc.xml`），再加上一个针对 `vnd.android.cursor.item/ndef_msg` MIME 类型的 `VIEW` 过滤器：

```xml
<!-- Source: packages/apps/Tag/AndroidManifest.xml -->
<activity android:name="TagViewer"
    android:priority="-10"
    android:permission="android.permission.DISPATCH_NFC_MESSAGE">
    <intent-filter>
        <action android:name="android.nfc.action.TECH_DISCOVERED"/>
    </intent-filter>
    <meta-data android:name="android.nfc.action.TECH_DISCOVERED"
        android:resource="@xml/filter_nfc"/>
</activity>
```

`TagViewer.resolveIntent()` 读取 `NfcDispatcher` 打包到意图中的 `EXTRA_NDEF_MESSAGES` 数组（38.5.6），并将第一条消息交给 `NdefMessageParser`（`packages/apps/Tag/src/com/android/apps/tag/message/`），该解析器将每条记录分类为类型化的渲染器：Smart Poster、URI、文本、图片、vCard、通用 MIME 或未知记录回退。每个渲染器会加载自己的视图，因此扫描的标签会显示为可读的行，而不是原始字节。该应用仅解析标签上的第一条 NDEF 消息，并涵盖这些记录类型，没有更多。它是一个用于手动检查标签的查看器，不包含自身的框架逻辑。将标签交付给它的分发在 38.4 和 38.5 的其余部分中介绍。

---
## 38.6 主机卡模拟（Host Card Emulation, HCE）

### 38.6.1 什么是 HCE

主机卡模拟允许 Android 设备模拟 ISO-DEP（ISO 14443-4）非接触式智能卡。应用处理器负责处理 APDU 交换，而非专用安全元件。这带来了以下能力：

- 非接触式支付（Google Wallet、银行应用）
- 会员卡
- 交通卡（在支持的情况下）
- 门禁徽章

HCE 于 Android 4.4（KitKat，API 19）引入。

```mermaid
graph LR
    subgraph "External Reader"
        R["POS Terminal\nor Reader"]
    end

    subgraph "Android Device"
        subgraph "NFC Controller"
            NFCC["NFCC\n(listen mode)"]
        end
        subgraph "Host (AP)"
            HEM["HostEmulationManager"]
            SVC["HostApduService\n(your app)"]
        end
        subgraph "Secure Element"
            SE["eSE / UICC"]
        end
    end

    R <-->|"RF (ISO-DEP)"| NFCC
    NFCC <-->|"NCI"| HEM
    HEM <-->|"APDU"| SVC
    NFCC <-->|"SWP"| SE

    style HEM fill:#f9f,stroke:#333
    style SVC fill:#bbf,stroke:#333
```

### 38.6.2 架构：HostApduService

应用通过扩展 `HostApduService` 来实现 HCE：

```java
public class MyPaymentService extends HostApduService {
    @Override
    public byte[] processCommandApdu(byte[] apdu, Bundle extras) {
        // Process the SELECT APDU or subsequent commands
        if (isSelectAid(apdu)) {
            return SELECT_OK_SW;
        }
        // Process transaction APDUs
        return processTransaction(apdu);
    }

    @Override
    public void onDeactivated(int reason) {
        // Clean up when the reader moves away
    }
}
```

服务在清单文件中通过 AID 分组声明：

```xml
<service android:name=".MyPaymentService"
         android:exported="true"
         android:permission="android.permission.BIND_NFC_SERVICE">
    <intent-filter>
        <action android:name="android.nfc.cardemulation.action.HOST_APDU_SERVICE" />
    </intent-filter>
    <meta-data android:name="android.nfc.cardemulation.host_apdu_service"
               android:resource="@xml/apdu_service" />
</service>
```

### 38.6.3 CardEmulationManager：编排者

`CardEmulationManager` 是所有卡模拟功能的中央协调器：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         CardEmulationManager.java
public class CardEmulationManager implements
        RegisteredServicesCache.Callback,
        RegisteredNfcFServicesCache.Callback,
        PreferredServices.Callback,
        EnabledNfcFServices.Callback,
        WalletRoleObserver.Callback {

    final RegisteredAidCache mAidCache;
    final RegisteredT3tIdentifiersCache mT3tIdentifiersCache;
    final RegisteredServicesCache mServiceCache;
    final RegisteredNfcFServicesCache mNfcFServicesCache;
    final HostEmulationManager mHostEmulationManager;
    final HostNfcFEmulationManager mHostNfcFEmulationManager;
    final PreferredServices mPreferredServices;
    final WalletRoleObserver mWalletRoleObserver;
    ...
}
```

它管理六个子系统：

```mermaid
graph TD
    CEM["CardEmulationManager"]
    CEM --> RSC["RegisteredServicesCache\n(HCE services)"]
    CEM --> RNFSC["RegisteredNfcFServicesCache\n(HCE-F services)"]
    CEM --> RAC["RegisteredAidCache\n(AID resolution)"]
    CEM --> RT3T["RegisteredT3tIdentifiersCache\n(T3T identifiers)"]
    CEM --> HEM["HostEmulationManager\n(APDU processing)"]
    CEM --> HNFEM["HostNfcFEmulationManager\n(NFC-F processing)"]
    CEM --> PS["PreferredServices\n(default payment)"]
    CEM --> WRO["WalletRoleObserver\n(wallet role)"]
    CEM --> ARM["AidRoutingManager\n(NFCC routing)"]
```

### 38.6.4 AID 注册与路由

AID（应用标识符，Application Identifier）路由决定由哪个服务处理哪个卡片应用。AID 遵循 ISO 7816-4 标准，采用十六进制编码：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         CardEmulationManager.java
static final int MINIMUM_AID_LENGTH = 5;
static final int SELECT_APDU_HDR_LENGTH = 5;

// NDEF Tag application AIDs
static final byte[] NDEF_AID_V1 =
        new byte[] {(byte)0xd2, 0x76, 0x00, 0x00, (byte)0x85, 0x01, 0x00};
static final byte[] NDEF_AID_V2 =
        new byte[] {(byte)0xd2, 0x76, 0x00, 0x00, (byte)0x85, 0x01, 0x01};

// Select APDU header: CLA INS P1 P2
static final byte[] SELECT_AID_HDR = new byte[] {0x00, (byte)0xa4, 0x04, 0x00};
```

NFCC 中的路由表将 AID 映射到目标：

| 路由 ID | 目标 |
|----------|-------------|
| 0x00 | 主机（应用处理器） |
| 0x01-0xFF | 非主机（eSE、UICC 等） |

### 38.6.5 AID 分组与类别

服务在 XML 中声明 AID 分组，每个分组属于一个类别：

```xml
<!-- res/xml/apdu_service.xml -->
<host-apdu-service xmlns:android="http://schemas.android.com/apk/res/android"
    android:description="@string/service_description"
    android:requireDeviceUnlock="false"
    android:apduServiceBanner="@drawable/banner">

    <!-- Payment AID group -->
    <aid-group android:description="@string/payment"
               android:category="payment">
        <aid-filter android:name="A0000000041010" />  <!-- Visa -->
        <aid-filter android:name="A0000000031010" />  <!-- Mastercard -->
    </aid-group>

    <!-- Other AID group -->
    <aid-group android:description="@string/loyalty"
               android:category="other">
        <aid-filter android:name="F0010203040506" />
    </aid-group>
</host-apdu-service>
```

两种 AID 类别：

- `payment` —— 仅允许一个支付服务处于活动状态（默认支付服务）
- `other` —— 多个服务可以为相同的 AID 注册；若发生冲突，系统会提示用户选择

### 38.6.6 HostEmulationManager：APDU 处理

`HostEmulationManager` 管理 NFC 控制器与已绑定的 `HostApduService` 之间的 APDU 交换：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         HostEmulationManager.java
public class HostEmulationManager {
    static final int STATE_IDLE = 0;
    static final int STATE_W4_SELECT = 1;
    static final int STATE_W4_SERVICE = 2;
    static final int STATE_W4_DEACTIVATE = 3;
    static final int STATE_XFER = 4;
    static final int STATE_POLLING_LOOP = 5;

    static final byte INSTR_SELECT = (byte)0xA4;

    // Standard responses
    static final byte[] AID_NOT_FOUND = {0x6A, (byte)0x82};
    static final byte[] UNKNOWN_ERROR = {0x6F, 0x00};

    // Android-specific HCE detection AID
    static final String ANDROID_HCE_AID = "A000000476416E64726F6964484345";
    static final byte[] ANDROID_HCE_RESPONSE =
            {0x14, (byte)0x81, 0x00, 0x00, (byte)0x90, 0x00};
    ...
}
```

### 38.6.7 HCE 状态机

HCE 状态机处理单次卡模拟交易的生命周期：

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> W4_SELECT: onHostCardEmulationActivated
    W4_SELECT --> W4_SERVICE: SELECT APDU received,<br/>resolve AID
    W4_SERVICE --> XFER: Service bound,<br/>forward APDU
    XFER --> XFER: Subsequent APDUs
    XFER --> W4_SELECT: New SELECT APDU,<br/>different AID
    XFER --> IDLE: onHostCardEmulationDeactivated
    W4_SELECT --> IDLE: onHostCardEmulationDeactivated
    W4_SERVICE --> IDLE: Service bind timeout
    IDLE --> POLLING_LOOP: Polling frames detected
    POLLING_LOOP --> W4_SELECT: Activated
    POLLING_LOOP --> IDLE: Deactivated
```

当收到 SELECT APDU 时：

1. 从 APDU 中提取 AID（`CLA=0x00, INS=0xA4, P1=0x04, P2=0x00`）
2. 在 `RegisteredAidCache` 中查找 AID
3. 如果解析出的服务与当前绑定的服务不同，则解绑旧服务并绑定新服务
4. 通过 `Messenger` 将 APDU 转发给服务
5. 通过 NCI 栈将服务的响应回传

### 38.6.8 RegisteredAidCache：AID 解析

`RegisteredAidCache` 维护一个 `TreeMap`，将 AID 映射到服务，支持三种匹配模式：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         RegisteredAidCache.java
static final int AID_ROUTE_QUAL_SUBSET = 0x20;
static final int AID_ROUTE_QUAL_PREFIX = 0x10;
```

AID 匹配模式：

| 模式 | 常量 | 行为 |
|------|----------|----------|
| 仅精确匹配 | `AID_MATCHING_EXACT_ONLY` | AID 必须完全匹配 |
| 精确或前缀 | `AID_MATCHING_EXACT_OR_PREFIX` | AID 完全匹配或前缀匹配 |
| 仅前缀 | `AID_MATCHING_PREFIX_ONLY` | 所有 AID 均按前缀匹配 |
| 精确、子集或前缀 | `AID_MATCHING_EXACT_OR_SUBSET_OR_PREFIX` | 最灵活 |

电源状态路由控制路由何时生效：

```java
static final int POWER_STATE_SWITCH_ON = 0x1;
static final int POWER_STATE_SWITCH_OFF = 0x2;
static final int POWER_STATE_BATTERY_OFF = 0x4;
static final int POWER_STATE_SCREEN_OFF_UNLOCKED = 0x8;
static final int POWER_STATE_SCREEN_ON_LOCKED = 0x10;
static final int POWER_STATE_SCREEN_OFF_LOCKED = 0x20;
```

### 38.6.9 AidRoutingManager：NFCC 路由表

`AidRoutingManager` 将解析后的 AID 映射转换为实际的 NFCC 路由表：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         AidRoutingManager.java
public class AidRoutingManager {
    static final int ROUTE_HOST = 0x00;

    int mDefaultRoute;
    int mDefaultIsoDepRoute;
    int mDefaultOffHostRoute;
    int mDefaultFelicaRoute;
    int mDefaultSysCodeRoute;

    // Routing table: route ID -> set of AIDs
    SparseArray<Set<String>> mAidRoutingTable;
    // Reverse lookup: AID -> route ID
    HashMap<String, Integer> mRouteForAid;
    // Power state per AID
    HashMap<String, Integer> mPowerForAid;
    ...
}
```

路由表受 NFCC 硬件大小限制（`mMaxAidRoutingTableSize`）。当表项超出限制时，管理器必须进行优先级排序或压缩表项。

### 38.6.10 首选支付服务与钱包角色

Android 指定一个「首选支付服务」默认处理支付 AID。这关联到**钱包角色**（`RoleManager.ROLE_WALLET`），它取代了旧的「默认支付应用」设置：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         CardEmulationManager.java
final WalletRoleObserver mWalletRoleObserver;
final PreferredServices mPreferredServices;
```

`WalletRoleObserver` 通过 `RoleManager` 监控角色变更，并解析每个用户的当前持有者：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         WalletRoleObserver.java
public PackageAndUser getDefaultWalletRoleHolder(int userId) {
    // ...
    List<String> roleHolders = mRoleManager.getRoleHoldersAsUser(
            RoleManager.ROLE_WALLET, roleUserHandle);
    // ...
}
```

当持有者变更时，`CardEmulationManager.onWalletRoleHolderChanged()` 将新的包名分发给 `PreferredServices` 和 `RegisteredAidCache`（`packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/CardEmulationManager.java`），使路由表跟随钱包角色更新。

钱包角色的持有者获得以下方面的优先级：

- 支付类别的 AID
- 碰触支付（Tap-to-pay）UI
- 默认非接触式支付选择

在 Android 17 中，钱包角色的覆盖范围被扩大。第 38.10 节描述了新的**关联包**（associated-package）机制，允许角色持有者将角色持有者路由优先级授予同级包，而无需该包自身拥有该角色。

### 38.6.11 观察模式与轮询循环过滤器

观察模式是一项高级功能，允许 HCE 服务接收轮询循环帧，而无需完全激活卡模拟交易。这使得：

- 在暴露卡片凭证前检测读卡器存在
- 实现自定义交易流程
- 支持隐私保护的支付协议

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
@Override
public void onPollingLoopDetected(List<PollingFrame> frames) {
    if (mCardEmulationManager != null) {
        mCardEmulationManager.onPollingLoopDetected(
                new ArrayList<>(frames));
    }
}
```

固件可以自主启用或禁用观察模式：

```java
@Override
public void onObserveModeDisabledInFirmware(PollingFrame exitFrame) {
    mCardEmulationManager.onObserveModeDisabledInFirmware(exitFrame);
    onObserveModeStateChanged(false);
}

@Override
public void onObserveModeEnabledInFirmware() {
    onObserveModeStateChanged(true);
}
```

应用通过 `NfcAdapter.setObserveModeEnabled(boolean)` 切换观察模式，该操作受 `isObserveModeSupported()` 保护。如果已有交易或标签操作正在进行，服务将拒绝切换，从而确保状态机不会在 APDU 处理中途翻转：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
private boolean setObserveModeInternal(boolean enable, int callingUid,
        String packageName, int triggerSource) {
    synchronized (NfcService.this) {
        if (mCardEmulationManager.isHostCardEmulationActivated()) {
            return false;   // cannot toggle during a transaction
        }
        if (mTagConnected) {
            return false;   // cannot toggle during tag operations
        }
        boolean result = mDeviceHost.setObserveMode(enable);
        // ... statsd + event log ...
    }
}
```

Android 17 新增了 `NfcAdapter.allowOneTransaction()`（受 `nfcstack_26q2_updates` 标志保护，位于 `packages/modules/Nfc/flags/flags.aconfig`），该函数暂时为**单次** HCE 交易禁用观察模式，并在交易完成或 RF 场丢失后自动重新启用。钱包利用此构件允许一次碰触支付通过，而无需永久关闭观察模式。它通过 `INfcAdapter.allowOneTransaction()` 到达服务（`packages/modules/Nfc/framework/java/android/nfc/INfcAdapter.aidl`）。

### 38.6.12 非主机卡模拟

非主机卡模拟将 APDU 直接路由到安全元件（eSE 或 UICC），无需应用处理器参与。这用于：

- 基于 SIM 卡的支付
- 电信应用
- 高安全凭证

路由通过 `NfcConfig` 配置：

```
// From NfcConfig:
byte defaultOffHostRoute;       // Default off-host destination
byte[] offHostRouteUicc;        // UICC route IDs
byte[] offHostRouteEse;         // eSE route IDs
```

应用使用 `OffHostApduService` 声明非主机服务：

```xml
<service android:name=".MyOffHostService"
         android:exported="true"
         android:permission="android.permission.BIND_NFC_SERVICE">
    <intent-filter>
        <action android:name=
            "android.nfc.cardemulation.action.OFF_HOST_APDU_SERVICE" />
    </intent-filter>
    <meta-data android:name=
            "android.nfc.cardemulation.off_host_apdu_service"
               android:resource="@xml/offhost_service" />
</service>
```

### 38.6.13 HCE 安全考虑

1. **无硬件隔离** —— 与基于 SE 的模拟不同，HCE 在应用处理器上处理 APDU。如果操作系统被攻破，交易数据可能被截获。

2. **令牌化** —— 支付网络通过使用令牌化主账号（tokenized PAN）来降低风险，即使被截获也毫无价值。

3. **设备解锁要求** —— 服务可以要求设备处于解锁状态（`android:requireDeviceUnlock="true"`）。

4. **BIND_NFC_SERVICE 权限** —— 只允许 NFC 系统服务绑定到 HCE 服务，防止恶意应用截获 APDU。

5. **AID 冲突解决** —— 当多个应用注册相同的 AID 时，系统对「other」类别弹出选择器，对「payment」类别则使用默认支付服务。

---
## 38.7 安全元件（Secure Element）

### 38.7.1 什么是安全元件

安全元件（Secure Element，SE）是一种防篡改硬件组件，可运行 Java Card 小程序。它为支付凭证存储等敏感操作提供硬件隔离的执行环境。

Android 设备中存在三种类型的 SE：

```mermaid
graph TD
    NFC["NFC Controller"]
    NFC -->|"SWP\n(Single Wire Protocol)"| UICC["UICC SE\n(in SIM card)"]
    NFC -->|"SPI/I2C"| ESE["Embedded SE\n(soldered to board)"]
    NFC -->|"Internal"| DHSE["Device Host SE\n(software SE, rare)"]

    AP["Application Processor"]
    AP -->|"OMAPI"| UICC
    AP -->|"OMAPI"| ESE
```

### 38.7.2 eSE：嵌入式安全元件

eSE 是焊接在设备主板上的专用芯片。它与 NFC 控制器永久连接，并可选择性地供应用处理器访问。主要特性：

- 用户不可移除
- 由设备制造商控制
- 即使设备关机（电池关闭模式）也能执行非接触式交易
- 通过 SPI、I2C 或专有接口连接到 NFCC

在 `NfcConfig` 中，eSE 通过以下方式标识：

```
byte[] offHostRouteEse;     // Route IDs for eSE
byte offHostESEPipeId;      // HCI pipe ID for eSE
```

### 38.7.3 基于 UICC 的安全元件

UICC（通用集成电路卡，即 SIM 卡）包含一个集成的 SE。它通过单线协议（Single Wire Protocol，SWP）连接到 NFC 控制器：

- 可移除，由移动网络运营商控制
- 包含电信小程序（SIM 工具包）
- 可托管由运营商提供的支付小程序
- SIM 卡移除时连接中断

在 `NfcConfig` 中：

```
byte[] offHostRouteUicc;    // Route IDs for UICC
byte offHostSIMPipeId;      // HCI pipe ID for SIM
byte[] offHostSimPipeIds;   // Multiple SIM pipe IDs
```

### 38.7.4 OMAPI：开放移动应用程序接口

OMAPI（开放移动应用程序接口，Open Mobile API）允许应用程序通过 `android.se.omapi` 包直接与安全元件通信。NfcService 通过以下方式与 OMAPI 集成：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
private ISecureElementService mSEService;
```

OMAPI 提供：

- `SEService` —— SE 访问的入口点
- `Reader` —— 代表特定 SE（eSE 或 UICC 插槽）
- `Session` —— 与 SE 的通信会话
- `Channel` —— 用于 APDU 交换的逻辑通道

访问 OMAPI 需要具备 `android.permission.SECURE_ELEMENT_PRIVILEGED_OPERATION` 权限（用于特权操作），或存储在 SE 内部的按 AID 访问控制规则。

### 38.7.5 NFC 控制器中的 SE 路由

NFCC 维护路由条目，将非接触式交易导向合适的 SE：

```mermaid
graph TD
    READER["External Reader"]
    READER -->|"RF (ISO-DEP)"| NFCC["NFC Controller"]

    NFCC -->|"AID A0000000041010"| HOST["Host\n(HCE payment app)"]
    NFCC -->|"AID A0000000031010"| ESE["eSE\n(Mastercard applet)"]
    NFCC -->|"AID A000000003101001"| UICC["UICC\n(SIM payment)"]
    NFCC -->|"Default ISO-DEP"| HOST
    NFCC -->|"NFC-F"| ESE
```

路由维度：

| 路由类型 | 解析方式 | NCI 配置 |
|---------|----------|----------|
| 基于 AID | 特定 AID 到特定目标 | RF_SET_LISTEN_MODE_ROUTING |
| 基于协议 | ISO-DEP/NFC-DEP 到默认目标 | 技术路由（Technology routing） |
| 基于技术 | NFC-A/B/F 到默认目标 | 技术路由（Technology routing） |

### 38.7.6 来自 SE 的交易事件

当非主机（off-host）SE 处理一笔交易时，NfcService 会收到通知并将其广播给感兴趣的应用程序：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
@Override
public void onNfcTransactionEvent(byte[] aid, byte[] data, String seName) {
    byte[][] dataObj = {aid, data, seName.getBytes()};
    sendMessage(MSG_TRANSACTION_EVENT, dataObj);
}
```

`MSG_TRANSACTION_EVENT` 处理器广播 `ACTION_TRANSACTION_DETECTED`：

```java
// NfcAdapter constant:
public static final String ACTION_TRANSACTION_DETECTED =
        "android.nfc.action.TRANSACTION_DETECTED";
```

应用程序必须持有 `NFC_TRANSACTION_EVENT` 权限才能接收这些广播。

### 38.7.7 NfcConfig 中的 SE 参数

HAL 的 `NfcConfig` 包含若干与 SE 相关的参数：

| 参数 | 用途 |
|------|------|
| `defaultOffHostRoute` | 非主机路由的默认 NFCEE ID |
| `defaultOffHostRouteFelica` | FeliCa 非主机路由的 NFCEE ID |
| `offHostESEPipeId` | eSE 访问的 HCI 管道 ID |
| `offHostSIMPipeId` | SIM 访问的 HCI 管道 ID |
| `offHostRouteUicc` | UICC NFCEE ID 数组 |
| `offHostRouteEse` | eSE NFCEE ID 数组 |
| `offHostSimPipeIds` | SIM 管道 ID 数组 |
| `hostAllowlist` | 可访问 NFC 的主机列表 |

### 38.7.8 非主机路由配置

`RoutingOptionManager` 集中管理非主机路由配置：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         AidRoutingManager.java
int mDefaultOffHostRoute;  // from RoutingOptionManager
int mDefaultFelicaRoute;   // from RoutingOptionManager
int mDefaultSysCodeRoute;  // from RoutingOptionManager
byte[] mOffHostRouteUicc;  // from RoutingOptionManager
byte[] mOffHostRouteEse;   // from RoutingOptionManager
```

### 38.7.9 HCI 网络与管道

主机控制器接口（Host Controller Interface，HCI）网络将 NFC 控制器与安全元件连接起来。HCI 事件在 JNI 层进行管理：

```
// Source: packages/modules/Nfc/NfcNci/nci/jni/HciEventManager.cpp
```

HCI 网络在必要时会重置：

```
// NfcEvent enum:
HCI_NETWORK_RESET = 4,
```

HCI 网络重置会清除所有管道连接，并需要重新初始化 SE 通信通道。

### 38.7.10 SE 访问控制

对安全元件的访问通过以下方式控制：

1. **访问规则应用程序主控（ARC-M，Access Rules Application Master）** —— SE 上的一个小程序，存储将证书哈希映射到允许 AID 的访问控制规则
2. **访问控制执行器（Access Control Enforcer）** —— OMAPI 内置的执行器，在允许通道操作之前查询 ARA-M
3. **Android 权限** —— `SECURE_ELEMENT_PRIVILEGED_OPERATION`（用于特权访问）
4. **SELinux** —— 对 SE 设备节点的进程级访问控制

---
## 38.8 读取器模式（Reader Mode）

### 38.8.1 读取器模式的功能

读取器模式为单个前台 Activity 提供对 NFC 标签操作的独占访问。启用时，它：

- 禁用卡模拟（手机将不会作为卡响应）
- 禁用点对点模式
- 将轮询聚焦于指定的 NFC 技术
- 将发现的标签直接传递给注册的回调
- 绕过正常的标签分发系统

这对于需要可靠、不间断标签通信的应用程序至关重要——例如交通卡读卡器、标签写入器和库存管理工具。

### 38.8.2 enableReaderMode API

主要 API：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/NfcAdapter.java
public void enableReaderMode(Activity activity, ReaderCallback callback,
        int flags, Bundle extras) {
    mNfcActivityManager.enableReaderMode(activity, callback, flags, extras);
}
```

用法：

```java
@Override
protected void onResume() {
    super.onResume();
    NfcAdapter nfc = NfcAdapter.getDefaultAdapter(this);
    if (nfc != null) {
        nfc.enableReaderMode(this,
            new NfcAdapter.ReaderCallback() {
                @Override
                public void onTagDiscovered(Tag tag) {
                    // Handle the tag on a background thread
                    processTag(tag);
                }
            },
            NfcAdapter.FLAG_READER_NFC_A |
            NfcAdapter.FLAG_READER_NFC_B |
            NfcAdapter.FLAG_READER_SKIP_NDEF_CHECK,
            null  // extras Bundle
        );
    }
}

@Override
protected void onPause() {
    super.onPause();
    NfcAdapter nfc = NfcAdapter.getDefaultAdapter(this);
    if (nfc != null) {
        nfc.disableReaderMode(this);
    }
}
```

### 38.8.3 前台调度系统

前台调度是一种较旧的机制，它为前台 Activity 提供优先标签路由，但不会禁用卡模拟：

```java
@Override
protected void onResume() {
    super.onResume();
    NfcAdapter nfc = NfcAdapter.getDefaultAdapter(this);

    PendingIntent pendingIntent = PendingIntent.getActivity(this, 0,
            new Intent(this, getClass())
                    .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_MUTABLE);

    IntentFilter[] filters = new IntentFilter[] {
        new IntentFilter(NfcAdapter.ACTION_NDEF_DISCOVERED)
    };

    String[][] techLists = new String[][] {
        new String[] { NfcA.class.getName() }
    };

    nfc.enableForegroundDispatch(this, pendingIntent, filters, techLists);
}

@Override
protected void onNewIntent(Intent intent) {
    if (NfcAdapter.ACTION_NDEF_DISCOVERED.equals(intent.getAction())) {
        Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
        // Process the tag
    }
}

@Override
protected void onPause() {
    super.onPause();
    NfcAdapter.getDefaultAdapter(this).disableForegroundDispatch(this);
}
```

**对比：读取器模式 vs 前台调度**

| 特性 | 读取器模式 | 前台调度 |
|------|-----------|---------|
| 卡模拟 | 禁用 | 启用 |
| 点对点模式 | 禁用 | 启用 |
| 交付方式 | 回调 | Intent |
| NDEF 自动读取 | 可配置 | 始终尝试 |
| 线程 | 回调线程 | 主线程 |
| API 级别 | 19+ | 10+ |

### 38.8.4 读取器模式标志与技术掩码

读取器模式标志控制轮询哪些技术：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/NfcAdapter.java
public static final int FLAG_READER_NFC_A = 0x1;          // ISO 14443-3A
public static final int FLAG_READER_NFC_B = 0x2;          // ISO 14443-3B
public static final int FLAG_READER_NFC_F = 0x4;          // JIS X 6319-4
public static final int FLAG_READER_NFC_V = 0x8;          // ISO 15693
public static final int FLAG_READER_NFC_BARCODE = 0x10;   // Kovio barcode
public static final int FLAG_READER_SKIP_NDEF_CHECK = 0x80;     // Don't auto-read NDEF
public static final int FLAG_READER_NO_PLATFORM_SOUNDS = 0x100; // Suppress tap sound
```

这些映射到 NfcService 的内部轮询掩码：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final int NFC_POLL_A = 0x01;
static final int NFC_POLL_B = 0x02;
static final int NFC_POLL_F = 0x04;
static final int NFC_POLL_V = 0x08;
static final int NFC_POLL_B_PRIME = 0x10;
static final int NFC_POLL_KOVIO = 0x20;
```

### 38.8.5 存在性检测机制

存在性检测用于确定标签是否仍在范围内。有三种可用算法：

```
// Source: hardware/interfaces/nfc/aidl/.../PresenceCheckAlgorithm.aidl
enum PresenceCheckAlgorithm {
    DEFAULT = 0,      // Stack decides
    I_BLOCK = 1,      // Send ISO-DEP I-Block
    ISO_DEP_NAK = 2,  // Send ISO-DEP NAK
}
```

NfcService 配置默认的存在性检测延迟：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final int DEFAULT_PRESENCE_CHECK_DELAY = 125;  // milliseconds
```

应用程序可以通过传递给 `enableReaderMode()` 的 extras Bundle 自定义延迟：

```java
Bundle extras = new Bundle();
extras.putInt(NfcAdapter.EXTRA_READER_PRESENCE_CHECK_DELAY, 500);
nfc.enableReaderMode(this, callback, flags, extras);
```

### 38.8.6 NFC 发现参数

`NfcDiscoveryParameters` 封装了 NFC 控制器的发现配置：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDiscoveryParameters.java
NfcDiscoveryParameters mCurrentDiscoveryParameters =
        NfcDiscoveryParameters.getNfcOffParameters();
```

参数包括：

- 技术掩码（要轮询哪些技术）
- 监听模式配置（卡模拟）
- 轮询间隔
- 屏幕状态相关行为

### 38.8.7 轮询技术掩码

默认轮询技术掩码启用了大多数常见技术：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final int DEFAULT_POLL_TECH = 0x2f;
// Binary: 0010 1111
// Enabled: NFC_POLL_A | NFC_POLL_B | NFC_POLL_F | NFC_POLL_V | NFC_POLL_KOVIO

static final int DEFAULT_LISTEN_TECH = 0xf;
// Binary: 0000 1111
// Enabled: NFC_LISTEN_A | NFC_LISTEN_B | NFC_LISTEN_F | NFC_LISTEN_V
```

用户可以通过设置自定义轮询和监听技术掩码：

```java
static final String PREF_POLL_TECH = "polling_tech_dfl";
static final String PREF_LISTEN_TECH = "listen_tech_dfl";
```

### 38.8.8 标签防抖

标签防抖防止同一标签在短时间内被多次分发：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
byte mDebounceTagUid[];
int mDebounceTagDebounceMs;
int mDebounceTagNativeHandle = INVALID_NATIVE_HANDLE;
ITagRemovedCallback mDebounceTagRemovedCallback;
```

当对标签调用 `ignore()` 时，其 UID 会存储在 `mDebounceTagUid` 中。在指定的防抖期间，任何具有相同 UID 的标签都会被静默忽略。

### 38.8.9 读取器模式 vs 正常发现

```mermaid
graph LR
    subgraph "Normal Discovery Mode"
        N_POLL["Poll: A, B, F, V"]
        N_LISTEN["Listen: A, B, F\n(card emulation)"]
        N_BOTH["Both active\nsimultaneously"]
    end

    subgraph "Reader Mode"
        R_POLL["Poll: selected techs only"]
        R_LISTEN["Listen: DISABLED"]
        R_ONLY["Only polling active"]
    end

    N_POLL --> N_BOTH
    N_LISTEN --> N_BOTH
    R_POLL --> R_ONLY
```

NFC 控制器行为的关键差异：

| 方面 | 正常模式 | 读取器模式 |
|------|---------|------------|
| 轮询 | 所有默认技术 | 仅指定的标志 |
| 监听 | 启用（HCE） | 禁用 |
| NDEF 自动读取 | 始终 | 可配置 |
| 点对点 | 可用 | 禁用 |
| 分发 | 基于 Intent | 基于回调 |
| 声音 | 平台声音 | 可配置 |

---
## 38.9 NFC-F（FeliCa）与 NFC-V

### 38.9.1 NFC-F：FeliCa 概览

NFC-F（JIS X 6319-4）是索尼 FeliCa 系统使用的非接触式技术，在日本广泛应用于以下场景：

- 交通卡（Suica、PASMO、ICOCA）
- 电子货币（Edy、nanaco、WAON）
- 身份识别卡

FeliCa 使用专属通信方案，速率为 212 kbps 或 424 kbps，工作于标准的 13.56 MHz NFC 频段。主要特性包括：

- **系统代码（System Code）**——标识卡片应用（相当于 ISO-DEP 中的 AID）
- **IDm（制造商 ID）**——制造时分配的 8 字节标识符
- **PMm**——制造参数存储器

### 38.9.2 NfcF 标签技术类

`NfcF` 类提供对 NFC-F 标签属性和原始通信的访问：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/tech/NfcF.java
public final class NfcF extends BasicTagTechnology {
    public static final String EXTRA_SC = "systemcode";
    public static final String EXTRA_PMM = "pmm";

    private byte[] mSystemCode = null;
    private byte[] mManufacturer = null;

    public static NfcF get(Tag tag) {
        if (!tag.hasTech(TagTechnology.NFC_F)) return null;
        try { return new NfcF(tag); }
        catch (RemoteException e) { return null; }
    }

    // Get the system code (2 bytes)
    public byte[] getSystemCode() { return mSystemCode; }

    // Get the manufacturer bytes (IDm, 8 bytes)
    public byte[] getManufacturer() { return mManufacturer; }

    // Send raw NFC-F commands and receive response
    public byte[] transceive(byte[] data) throws IOException { ... }

    // Maximum transceive length
    public int getMaxTransceiveLength() { ... }
}
```

使用方式：

```java
Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
NfcF nfcF = NfcF.get(tag);
if (nfcF != null) {
    nfcF.connect();
    byte[] systemCode = nfcF.getSystemCode();
    byte[] manufacturer = nfcF.getManufacturer();

    // FeliCa Read Without Encryption command
    byte[] readCmd = buildFeliCaReadCommand(manufacturer, serviceCode, blockList);
    byte[] response = nfcF.transceive(readCmd);

    nfcF.close();
}
```

### 38.9.3 基于主机的 NFC-F 模拟（HCE-F）

HCE-F 允许 Android 模拟 FeliCa 卡，可实现：

- 基于软件的交通卡模拟
- 使用 FeliCa 协议的移动支付
- 基于 FeliCa 的自定义服务

```mermaid
graph LR
    READER["FeliCa Reader"]
    READER <-->|"NFC-F protocol"| NFCC["NFC Controller"]
    NFCC <-->|"NCI"| HNFEM["HostNfcFEmulationManager"]
    HNFEM <-->|"Messenger"| SERVICE["HostNfcFService\n(your app)"]
```

### 38.9.4 HostNfcFService 与 HostNfcFEmulationManager

应用通过继承 `HostNfcFService` 实现 NFC-F 模拟：

```java
public class MyFeliCaService extends HostNfcFService {
    @Override
    public byte[] processNfcFPacket(byte[] packet, Bundle extras) {
        // Process incoming NFC-F command
        // Return response packet
        return buildResponse(packet);
    }

    @Override
    public void onDeactivated(int reason) {
        // Clean up
    }
}
```

`HostNfcFEmulationManager` 管理 NFC-F 模拟的生命周期：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         HostNfcFEmulationManager.java
public class HostNfcFEmulationManager {
    static final int STATE_IDLE = 0;
    static final int STATE_W4_SERVICE = 1;
    static final int STATE_XFER = 2;

    static final int NFCID2_LENGTH = 8;
    static final int MINIMUM_NFCF_PACKET_LENGTH = 10;
    ...
}
```

### 38.9.5 T3T 标识符与系统代码

NFC-F 卡片模拟使用 T3T（Type 3 Tag，类型 3 标签）标识符而非 AID 进行路由：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
static final int MSG_REGISTER_T3T_IDENTIFIER = 12;
static final int MSG_DEREGISTER_T3T_IDENTIFIER = 13;
```

`RegisteredT3tIdentifiersCache` 维护系统代码和 NFCID2 值到服务的映射：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         CardEmulationManager.java
final RegisteredT3tIdentifiersCache mT3tIdentifiersCache;
```

系统代码路由在 NFCC 中配置：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         AidRoutingManager.java
int mDefaultSysCodeRoute;
```

### 38.9.6 NFC-V：ISO 15693（邻近卡）

NFC-V（ISO 15693）的工作距离比其他 NFC 技术更远（在某些配置下可达约 1 米）。它常用于：

- 图书馆图书标签
- 仓库库存标签
- 工业资产追踪
- 药品追踪

主要属性：

- **DSF ID（数据存储格式标识符）**——标识数据结构
- **响应标志（Response Flags）**——标签返回的状态标志
- UID 为 8 字节（由制造商分配）

### 38.9.7 NfcV 标签技术类

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/tech/NfcV.java
public final class NfcV extends BasicTagTechnology {
    public static final String EXTRA_RESP_FLAGS = "respflags";
    public static final String EXTRA_DSFID = "dsfid";

    private byte mRespFlags;
    private byte mDsfId;

    public static NfcV get(Tag tag) {
        if (!tag.hasTech(TagTechnology.NFC_V)) return null;
        try { return new NfcV(tag); }
        catch (RemoteException e) { return null; }
    }

    public byte getResponseFlags() { return mRespFlags; }
    public byte getDsfId() { return mDsfId; }

    // Send raw NFC-V commands (FLAGS, CMD, PARAMETER bytes)
    // CRC is automatically appended
    public byte[] transceive(byte[] data) throws IOException { ... }
}
```

使用方式：

```java
Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
NfcV nfcV = NfcV.get(tag);
if (nfcV != null) {
    nfcV.connect();

    byte dsfId = nfcV.getDsfId();
    byte respFlags = nfcV.getResponseFlags();

    // Read Single Block (ISO 15693 command 0x20)
    byte[] readCmd = new byte[] {
        0x02,  // FLAGS: high data rate
        0x20,  // READ_SINGLE_BLOCK command
        0x00   // Block number
    };
    byte[] response = nfcV.transceive(readCmd);

    nfcV.close();
}
```

### 38.9.8 其他标签技术：NfcA、NfcB、IsoDep、MifareClassic、MifareUltralight

`android.nfc.tech` 中完整的标签技术类集合：

| 类 | 描述 | 关键方法 |
|-------|-------------|-------------|
| `NfcA` | ISO 14443-3A | `getAtqa()`、`getSak()`、`transceive()` |
| `NfcB` | ISO 14443-3B | `getApplicationData()`、`getProtocolInfo()`、`transceive()` |
| `IsoDep` | ISO 14443-4 | `getHistoricalBytes()`、`getHiLayerResponse()`、`transceive()` |
| `Ndef` | NDEF 格式化 | `getNdefMessage()`、`writeNdefMessage()`、`makeReadOnly()` |
| `NdefFormatable` | 可格式化 | `format()`、`formatReadOnly()` |
| `MifareClassic` | NXP MIFARE Classic | `authenticate()`、`readBlock()`、`writeBlock()` |
| `MifareUltralight` | NXP MIFARE Ultralight | `readPages()`、`writePage()` |
| `NfcBarcode` | Kovio 条形码 | `getType()`、`getBarcode()` |

所有技术类均继承自 `BasicTagTechnology`，它提供以下方法：

- `connect()` —— 建立通信
- `close()` —— 释放通信
- `isConnected()` —— 检查连接状态
- `getTag()` —— 获取底层的 Tag 对象

```mermaid
classDiagram
    class TagTechnology {
        <<interface>>
        +getTag() Tag
        +connect()
        +close()
        +isConnected() boolean
    }

    class BasicTagTechnology {
        #Tag mTag
        #int mSelectedTechnology
        +transceive(byte[]) byte[]
    }

    class NfcA {
        +getAtqa() byte[]
        +getSak() short
        +transceive() byte[]
    }

    class NfcB {
        +getApplicationData() byte[]
        +getProtocolInfo() byte[]
    }

    class NfcF {
        +getSystemCode() byte[]
        +getManufacturer() byte[]
    }

    class NfcV {
        +getResponseFlags() byte
        +getDsfId() byte
    }

    class IsoDep {
        +getHistoricalBytes() byte[]
        +getHiLayerResponse() byte[]
        +setTimeout(int)
    }

    class Ndef {
        +getNdefMessage() NdefMessage
        +writeNdefMessage(NdefMessage)
        +makeReadOnly() boolean
        +getType() String
        +getMaxSize() int
    }

    class MifareClassic {
        +authenticateSectorWithKeyA()
        +authenticateSectorWithKeyB()
        +readBlock(int) byte[]
        +writeBlock(int, byte[])
    }

    class MifareUltralight {
        +readPages(int) byte[]
        +writePage(int, byte[])
        +getType() int
    }

    TagTechnology <|-- BasicTagTechnology
    BasicTagTechnology <|-- NfcA
    BasicTagTechnology <|-- NfcB
    BasicTagTechnology <|-- NfcF
    BasicTagTechnology <|-- NfcV
    BasicTagTechnology <|-- IsoDep
    BasicTagTechnology <|-- Ndef
    BasicTagTechnology <|-- MifareClassic
    BasicTagTechnology <|-- MifareUltralight
```

---
## 38.10 Tap to X 与手势交换 API

Android 17 引入了一个名为 **Tap to X** 的新系统 API 接口，它将非接触式轻触转变为应用定义的「交换」手势，而不仅仅是 NDEF 读取或支付。典型用途是 **Tap to Share（轻触分享）**：两部手机，或手机与配件，短暂地将它们的 NFC 天线靠近，平台将向前台应用提供一个可进行收发操作的 `Tag`，不触发通常的 NDEF 分发、声音或振动。整个接口由 `tap_to_x` aconfig 标志控制。

#### Mermaid: Tap to X 手势交换流程

```mermaid
flowchart TD
    APP["Privileged app<br/>(holds PERFORM_GESTURE_EXCHANGE)"]
    LISTENER["NfcGestureExchangeCallbackListener<br/>(IReaderCallback.Stub)"]
    ADAPTER["NfcAdapter.registerGestureExchangeReaderCallback()"]
    SVC["NfcService.registerGestureExchangeCallback()"]
    POLL["Polling loop<br/>onRemoteEndpointDiscovered()"]
    SELECT["SELECT GESTURE_EXCHAGE_AID<br/>(A00000047609)"]
    CB["callback.onTagDiscovered(gestureTag)"]

    APP --> ADAPTER
    ADAPTER --> LISTENER
    LISTENER -->|"registerGestureExchangeCallback (binder)"| SVC
    POLL -->|"ISO-DEP endpoint"| SELECT
    SELECT -->|"90 00 success"| CB
    CB --> LISTENER
    LISTENER -->|"executor.execute"| APP
```

### 38.10.1 PERFORM_GESTURE_EXCHANGE 权限

Tap to X 并非普通应用能力。注册手势交换需要新的签名级权限 `PERFORM_GESTURE_EXCHANGE`，该权限在服务内部实施：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcPermissions.java
static final String GESTURE_EXCHANGE_PERMISSION =
        android.Manifest.permission.PERFORM_GESTURE_EXCHANGE;

public static void enforceGestureExchangePermissions(Context context) {
    context.enforceCallingOrSelfPermission(GESTURE_EXCHANGE_PERMISSION,
            GESTURE_EXCHANGE_PERM_ERROR);
}
```

`NfcService` 中的每个手势交换入口点在接触状态之前都会调用 `enforceGestureExchangePermissions()`，因此只有受信任的持有者（例如系统的 Tap-to-Share 组件）才能拦截该手势。

### 38.10.2 NfcGestureExchangeCallbackListener

应用不直接与服务交互。`NfcAdapter` 维护一个单一的 `NfcGestureExchangeCallbackListener`，它本身是一个 `IReaderCallback.Stub` 绑定器对象，用于复用多个应用的 `ReaderCallback`：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/
//         NfcGestureExchangeCallbackListener.java
public final class NfcGestureExchangeCallbackListener extends IReaderCallback.Stub {
    private final Map<ReaderCallback, Executor> mCallbackMap = new HashMap<>();

    public void register(@NonNull Executor executor, @NonNull ReaderCallback callback) {
        // first registration links to NFC service death and calls
        // NfcAdapter.getService().registerGestureExchangeCallback(this);
    }

    @Override
    public void onTagDiscovered(Tag tag) {
        // fan the tag out to each registered ReaderCallback on its executor
    }
}
```

面向应用的方法包括 `NfcAdapter` 上的 `registerGestureExchangeReaderCallback()` 和 `unregisterGestureExchangeReaderCallback()`，两者均为 `@FlaggedApi(FLAG_TAP_TO_X)` 且要求 `PERFORM_GESTURE_EXCHANGE`（`packages/modules/Nfc/framework/java/android/nfc/NfcAdapter.java`）。该监听器还安装了一个 `DeathRecipient`：如果 NFC 服务进程死亡，它会在服务恢复后重新注册回调，从而确保长期运行的 Tap-to-Share 组件不会静默停止接收手势。

注册手势回调会隐式抑制平台反馈。文档指出其行为类似于传递 `FLAG_READER_NO_PLATFORM_SOUNDS`，因此手势轻触不会播放通常的标签提示音或振动。

### 38.10.3 手势交换 AID 与轮询循环拦截

手势轻触是通过选择一个固定的应用标识符来检测的，而不是读取 NDEF。主 AID 是 `NfcService` 中的一个常量，通过 `NfcAdapter.getGestureExchangeAid()` 返回给调用者：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
public static final String GESTURE_EXCHAGE_AID = "A00000047609";
public static final String GESTURE_EXCHAGE_SECONDARY_AID_SETTINGS_KEY =
        "nfc.gesture_exchange_secondary_aid";
public static final String GESTURE_EXCHANGE_COMPONENT_SETTINGS_KEY =
        "nfc.gesture_exchange_component";
```

当配置了手势轮询帧时，设置 `mGestureExchangeEnabled`，发现处理器在回退到普通 NDEF 读取之前，先检查端点的手势 AID。在没有读取器模式激活的 ISO-DEP 端点上，`NfcService` 收发一个针对（可选）次要 AID 的 `SELECT`，然后是主 `GESTURE_EXCHAGE_AID`；`90 00` 状态字表示远端是手势目标：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java
byte[] gestureAidCheckCmd = buildSelectAidCommand(GESTURE_EXCHAGE_AID);
respData = tag.transceive(gestureAidCheckCmd, false, retCode);
if (respData != null && respData.length >= 2
        && respData[respData.length - 2] == (byte) 0x90
        && respData[respData.length - 1] == 0x00) {
    // Gesture Exchange AID exists, skip NDEF read
    if (SdkLevel.isAtLeastC() && mNfcGestureExchangeCallback != null) {
        Tag gestureTag = buildGestureTag(tag, gestureComponent, GESTURE_EXCHAGE_AID);
        mNfcGestureExchangeCallback.onTagDiscovered(gestureTag);
    } else {
        // fall back to dispatching a synthetic gesture intent
    }
}
```

`buildGestureTag()` 将实时的 ISO-DEP 端点包装成一个 `Tag`，该 `Tag` 还携带一个合成 Android 应用记录（配置的手势组件）和一个 `EXTRA_AID`，因此即使在旧的意图路径上，手势目标也会被分派到正确的组件。`mGestureExchangeEnabled` 标志本身由 `ContentObserver` 在 `NfcService` 中监视的 `Settings.Secure` 轮询帧值驱动（`updateGesturePollFrame()`），该值还通过 `mDeviceHost.setDefaultFrame()` 将默认轮询帧向下推送到控制器。

### 38.10.4 Tap-to-X 路由：手势 vs. NDEF vs. 支付

手势路径故意分层在现有分发链（第 38.5 节）之上，而不是替换它。在 `onRemoteEndpointDiscovered()` 内部，ISO-DEP 端点的优先级如下：

1. 前台应用的显式 **读取器模式** 请求直接获胜。
2. 否则，如果启用了 **手势交换**，服务会依次选择次要和主要手势 AID；匹配则短路到手势回调（或合成的手势分派），并开始存在性检查。
3. 否则，端点回退到普通的 **NDEF 读取** 和三级标签分派意图。

```mermaid
flowchart TD
    EP["ISO-DEP endpoint discovered"]
    RM{"Reader mode<br/>requested?"}
    GE{"Gesture exchange<br/>enabled?"}
    SECOND{"Secondary AID<br/>selects 90 00?"}
    PRIMARY{"Primary gesture<br/>AID selects 90 00?"}
    READER["Deliver to reader-mode callback"]
    GCB["Deliver gestureTag to callback"]
    NDEF["NDEF read then tag dispatch"]

    EP --> RM
    RM -->|"yes"| READER
    RM -->|"no"| GE
    GE -->|"no"| NDEF
    GE -->|"yes"| SECOND
    SECOND -->|"yes"| GCB
    SECOND -->|"no"| PRIMARY
    PRIMARY -->|"yes"| GCB
    PRIMARY -->|"no"| NDEF
```

这使得 Tap to X 对普通标签和支付轻触不可见：一个普通的 NDEF 海报或非接触式卡片永远不会响应手势 `SELECT`，因此会直接流向本章前面描述的 NDEF/HCE 路径。
## 38.11 钱包角色关联包

Android 17 放宽了钱包角色（Wallet Role）（第 38.6.10 节）中固有的单包假设。以前只有单个 `ROLE_WALLET` 持有者包获得角色持有者路由优先级。在 17 中，持有者可以**声明一个关联包**来共享其优先级，当钱包将其 NFC/观察模式逻辑放在兄弟应用中或使用不同证书签名的应用中时，这一点很重要。

选择加入是通过清单应用属性 `PROPERTY_ALLOW_SHARED_ROLE_PRIORITY`：

```java
// Source: packages/modules/Nfc/framework/java/android/nfc/cardemulation/
//         CardEmulation.java
public static final String PROPERTY_ALLOW_SHARED_ROLE_PRIORITY =
        "android.nfc.cardemulation.PROPERTY_ALLOW_SHARED_ROLE_PRIORITY";
```

根据其文档，角色持有者可以将属性的 `android:value` 设置为 `true`（与同一证书签名的任何包共享优先级）或设置为特定包名（仅与该包共享，即使签名不同）。`RegisteredAidCache` 从钱包持有者（如果没有，则从首选支付服务）读取此属性，并记录关联包，即使该包根本不拥有卡模拟服务：

```java
// Source: packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/
//         RegisteredAidCache.java
PackageManager.Property prop = pm.getProperty(
        CardEmulation.PROPERTY_ALLOW_SHARED_ROLE_PRIORITY,
        mDefaultWalletHolderPackageName);
// Associated wallet role package may not have any CE service (only for ability
// to toggle observe mode), so add these packages directly here.
if (prop.getString() != null) {
    mAssociatedRolePackageNames.add(prop.getString());
}
```

解析（Resolution）然后将持有者及其关联包统一对待。`isDefaultOrAssociatedWalletService()` 和 `isDefaultOrAssociatedWalletPackage()` 对持有者 *或* 任何关联服务/包返回 `true`（由 `nfc_associated_role_services` 标志控制），因此关联应用可以以角色持有者优先级注册 AID 并切换观察模式（第 38.6.11 节），就像它是钱包本身一样。正如上面的源代码注释所述，关联的一个常见原因就是让辅助包代表钱包调用 `setObserveModeEnabled()` / `allowOneTransaction()`，而无需它拥有任何 HCE 服务。
## 38.12 Android 17 中的 NFC Mainline 标志

由于 NFC 以 `com.android.nfcservices` Mainline APEX（第 38.1.8 节）形式提供，几乎每个 Android 17 的行为变更都通过 aconfig 标志来控制，因此平台可以发布代码并根据每个发布版本启用这些特性。大多数标志位于模块标志集 `packages/modules/Nfc/flags/flags.aconfig`（容器 `com.android.nfcservices`，访问器 `com.android.nfc.module.flags.Flags`）中：

| 模块标志 | 控制的内容 |
|------|-------|
| `tap_to_x` | Tap to X / 手势交换 API（第 38.10 节）及其依赖的观察模式常开功能 |
| `nfcstack_26q2_updates` | NCI 协议栈更新，包括 `NfcAdapter.allowOneTransaction()`（第 38.6.11 节）和 V2 标签应用偏好存储 |
| `screen_state_attribute_toggle` | 在 HCE 服务上运行时切换 `requireDeviceUnlock` / `requireDeviceScreenOn` |
| `get_polling_loop_filters` | 获取服务注册的轮询循环过滤器的 API |
| `nfc_power_saving_mode` | 获取/设置控制器的省电模式 |
| `oem_extension_25q4` | 针对 25Q4 版本的 OEM 扩展钩子（`NfcOemExtension`） |

少数框架侧标志位于 `android.nfc` 命名空间中，并控制 `framework/` 树中的公共 API 接口。其中最重要的是 `android.nfc.nfc_associated_role_services`，它控制钱包角色关联包功能（第 38.11 节）：它既保护 `PROPERTY_ALLOW_SHARED_ROLE_PRIORITY` 字段（参见 `packages/modules/Nfc/framework/api/current.txt`），也保护 `packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/RegisteredAidCache.java` 中的 `Flags.nfcAssociatedRoleServices()` 分支。

模块标志通过生成的 `com.android.nfc.module.flags.Flags` 访问器读取（例如 `NfcAdapter` 方法上的 `@FlaggedApi(FLAG_TAP_TO_X)`）。读取相关标志是在运行时判断给定的 Android 17 NFC 行为是否实际在设备上生效的最可靠方式，因为 Mainline 版本独立于平台甜品版本启用它们。
## 38.13 SecureElement 服务与 OMAPI 实现

第 38.7.4 节介绍了 OMAPI（Open Mobile API），这个概念允许普通应用与运行在安全元件上的小程序进行通信。本节将深入探讨该概念背后的实现：位于 `packages/apps/SecureElement/` 的 `SecureElement` 系统应用，它提供了支持 `android.se.omapi` 客户端类的 `ISecureElementService` 绑定器。这是一个独立的应用（约 9.5K 行 Java 代码），运行在独立的 `android.uid.se` 进程中，并非 NfcService 的一部分——不过，正如 38.13.7 节所示，它与 NFC 卡模拟将非接触式交易路由到的离主机 SE 共用。

### 38.13.1 谁实现了 OMAPI

OMAPI 分为三层，分布在树的不同位置：

| 层 | 位置 | 角色 |
|-------|----------|------|
| 客户端 API | `frameworks/base/omapi/java/android/se/omapi/` | `SEService`、`Reader`、`Session`、`Channel`——供应用调用 |
| 服务端 | `packages/apps/SecureElement/` | `SecureElementService` + `Terminal`——绑定器实现 |
| HAL | `hardware/interfaces/secure_element/aidl/` | `ISecureElement`——每个物理 SE 的供应商驱动 |

客户端 `SEService` 是一个轻量包装。当应用构造一个 `SEService` 时，它会绑定到 `SecureElement` 应用的导出服务并缓存绑定器：

```java
// Source: frameworks/base/omapi/java/android/se/omapi/SEService.java
private static final String SERVICE_NAME = "android.se.omapi.ISecureElementService/default";
...
Intent intent = new Intent(ISecureElementService.class.getName());
mContext.bindService(intent, mConnection, Context.BIND_AUTO_CREATE);
...
mSecureElementService = ISecureElementService.Stub.asInterface(service);
```

绑定目标是由 SecureElement 应用声明的 `<service>`，它过滤 `android.se.omapi.ISecureElementService` 动作：

```xml
<!-- Source: packages/apps/SecureElement/AndroidManifest.xml -->
<service android:name=".SecureElementService"
     android:visibleToInstantApps="true"
     android:exported="true">
    <intent-filter>
        <action android:name="android.se.omapi.ISecureElementService"/>
    </intent-filter>
</service>
```

因此，客户端的 `Reader`、`Session` 和 `Channel` 只是服务返回的 `ISecureElementReader`、`ISecureElementSession` 和 `ISecureElementChannel` 绑定器的代理。

### 38.13.2 SecureElementService 和 Terminals

`SecureElementService` 是一个 `persistent`、`directBootAware` 的 `Service`。在 `onCreate()` 中，它通过尝试为每个 HAL 实例构造一个 `Terminal` 来枚举可用的 SE，然后以两个名称发布自己：

```java
// Source: packages/apps/SecureElement/src/com/android/se/SecureElementService.java
public static final String UICC_TERMINAL = "SIM";
public static final String ESE_TERMINAL = "eSE";
...
private void createTerminals() {
    // Check for all SE HAL implementations
    addTerminals(ESE_TERMINAL);
    addTerminals(UICC_TERMINAL);
}
```

`addTerminals()` 循环构造 `eSE1`、`eSE2`... 和 `SIM1`、`SIM2`...，直到 HAL 的 `getService()` 查找抛出 `NoSuchElementException`（没有更多该类型的实例）。每个成功的 `Terminal` 被放入一个有序的 `LinkedHashMap<String, Terminal>`；映射键正是客户端从 `SEService.getReaders()` 看到的读取器名称。UICC 终端也会动态刷新：一个针对 `ACTION_MULTI_SIM_CONFIG_CHANGED` 的 `BroadcastReceiver` 会调用 `refreshUiccTerminals()` 来在活动 SIM 数量变化时添加或关闭 `SIM<n>` 终端。

该服务注册两个服务名称，反映 AIDL VINTF 稳定性：

```java
// Source: packages/apps/SecureElement/src/com/android/se/SecureElementService.java
public static final String VSTABLE_SECURE_ELEMENT_SERVICE =
        "android.se.omapi.ISecureElementService/default";
...
if (getResources().getBoolean(R.bool.secure_element_vintf_enabled)) {
    ServiceManager.addService(VSTABLE_SECURE_ELEMENT_SERVICE,
            mSecureElementServiceBinderVntf);
}
...
mSecureElementServiceBinder.forceDowngradeToSystemStability();
ServiceManager.addService(Context.SECURE_ELEMENT_SERVICE, mSecureElementServiceBinder);
```

VINTF 稳定的名称（`/default`）供供应商进程查找；降级为系统稳定的绑定器（位于 `Context.SECURE_ELEMENT_SERVICE` 下）供系统内客户端 `SEService` 通过上述绑定访问。

### 38.13.3 Terminal：每个安全元件一个对象

`Terminal` 通过 SE HAL 包装与一个物理 SE 的连接。它持有当前存在的任何 HAL 版本的引用以及一个 `AccessControlEnforcer`：

```java
// Source: packages/apps/SecureElement/src/com/android/se/Terminal.java
private ISecureElement mSEHal;                                          // HIDL 1.0/1.1
private android.hardware.secure_element.V1_2.ISecureElement mSEHal12;   // HIDL 1.2
private android.hardware.secure_element.ISecureElement mAidlHal;        // AIDL

/** For each Terminal there will be one AccessController object. */
private AccessControlEnforcer mAccessControlEnforcer;
```

`Terminal` 驱动的 AIDL 接口小巧且以 APDU 为中心：

```java
// Source: hardware/interfaces/secure_element/aidl/android/hardware/secure_element/ISecureElement.aidl
byte[] getAtr();
boolean isCardPresent();
byte[] openBasicChannel(in byte[] aid, in byte p2);
LogicalChannelResponse openLogicalChannel(in byte[] aid, in byte p2);
void reset();
byte[] transmit(in byte[] data);
```

HAL 还通过 `ISecureElementHalCallback` 的 `onStateChange(boolean)` 回调到 `Terminal`；在连接转换时，终端会重新运行访问控制初始化，而在断开连接时，它会重置强制器。

### 38.13.4 会话与通道

应用在 `Reader` 上打开一个 `Session`，然后在会话上打开一个或多个通道。通道是与单个小程序通信的单位，通过其 AID 选择：

- **基本通道（通道 0）**：每个 SE 只有一个，并且可能已经选择了默认小程序。`openBasicChannel()` 会在通道 0 被占用时拒绝第二个打开。
- **逻辑通道（通道 1-19）**：使用 `MANAGE CHANNEL` 打开，每个通道携带独立的小程序选择。这是应用的常规路径。

`SecureElementSession`（`SecureElementService` 的内部类）实现两个入口点。两者都会验证会话已打开、监听器非空、`p2` 是允许的 `SELECT` 值之一，然后解析调用者身份并委托给 `Terminal`：

```java
// Source: packages/apps/SecureElement/src/com/android/se/SecureElementService.java
channel = mReader.getTerminal().openLogicalChannel(this, aid, p2, listener,
        packageName, uuid, Binder.getCallingPid());
```

调用者身份来自 `getPackageNameFromCallingUid(Binder.getCallingUid())`。如果 UID 没有包（本机供应商进程），代码会回退到供应商提供的 UUID 映射，但**仅限 eSE 终端**——基于 UUID 的访问在 UICC 上被拒绝。在 `Terminal.openLogicalChannel()` 内部，终端首先计算 `ChannelAccess` 判定（38.13.5），然后针对检测到的 HAL 版本发出 HAL 调用：

```java
// Source: packages/apps/SecureElement/src/com/android/se/Terminal.java
channelAccess = setUpChannelAccess(aid, packageName, uuid, pid, false);
...
responseList.add(mAidlHal.openLogicalChannel(aid == null ? new byte[0] : aid, p2));
```

成功后创建一个 `Channel` 对象，将计算的 `ChannelAccess` 附加到其上，并向客户端返回一个 `SecureElementChannel` 绑定器。会话跟踪所有打开的通道，并在 `closeChannels()` / `close()` 时强制关闭它们。

### 38.13.5 访问控制执行

这是 OMAPI 的安全关键部分：任意应用不能仅仅因为知道 AID 就能与支付或电信小程序通信。SecureElement 服务强制执行 Global Platform 访问控制模型，在两个地方进行检查——一次是在通道打开时，另一次是在每个 APDU 上。

`Terminal.setUpChannelAccess()` 按以下顺序决定通道打开的判定：

1. 如果调用者持有 `android.permission.SECURE_ELEMENT_PRIVILEGED_OPERATION`，则获得 `ChannelAccess.getPrivilegeAccess()`——完全访问，无需规则查找。
2. 在 UICC 终端上，如果调用者具有**运营商权限**（由 SIM 授权的密钥签名）且 AID 不是 ISD-R，则获得运营商权限访问。普通应用的 `openBasicChannel` 在 UICC 上会被拒绝。
3. 否则，会咨询 `AccessControlEnforcer` 以获得每个 AID 的规则：

```java
// Source: packages/apps/SecureElement/src/com/android/se/Terminal.java
if (packageName != null && isPrivilegedApplication(packageName)) {
    return ChannelAccess.getPrivilegeAccess(packageName, pid);
}
...
ChannelAccess channelAccess =
        mAccessControlEnforcer.setUpChannelAccess(aid, packageName, uuid, checkRefreshTag);
```

`AccessControlEnforcer` 从 SE 本身获取规则，首选 ARA，回退到 ARF：

- **ARA（Access Rule Application）**——一个专用小程序（ARA-M，AID `A00000015141434C00`），存储 Global Platform `REF-AR-DO` 规则，将调用者的证书哈希（和可选包名）映射到其可以使用的 AID。`AraController` 打开一个到 ARA-M 的逻辑通道，并使用 `GET DATA` 读取规则。
- **ARF（Access Rule File）**——（通常位于 UICC）SE 上的 PKCS#15 文件结构，由 `ArfController` / `PKCS15Handler` 解析，当不存在 ARA 小程序时使用。

```java
// Source: packages/apps/SecureElement/src/com/android/se/security/AccessControlEnforcer.java
// 1 - Let's try to use ARA
if (mUseAra && mAraController != null) {
    ...
    mAraController.initialize();
    // disable other access methods
    mUseArf = false;
    mFullAccess = false;
}
// 2 - Let's try to use ARF since ARA cannot be used
if (mUseArf && mArfController != null) {
    mArfController.initialize();
    ...
}
/* 4 - Let's block everything since neither ARA, ARF or fullaccess can be used */
if (!mUseArf && !mUseAra && !mFullAccess) {
    mInitialChannelAccess.setApduAccess(ChannelAccess.ACCESS.DENIED);
    ...
}
```

默认姿态是失败关闭：如果 SE 既没有 ARA 小程序也没有 ARF 文件，并且未明确授予完全访问权限，则每个通道打开都被拒绝。匹配的规则缓存在 `AccessRuleCache` 中，并根据 SE 的刷新标签重新验证，以便新配置的规则生效。

第二个执行点在每个 APDU 上。`Channel.transmit()` 重新检查调用者 PID，阻止 `MANAGE CHANNEL` 和（对于非特权调用者）`SELECT by DF name`，然后在 APDU 到达 HAL 之前回调到强制器：

```java
// Source: packages/apps/SecureElement/src/com/android/se/Channel.java
checkCommand(command);
synchronized (mLock) {
    command[0] = setChannelToClassByte(command[0], mChannelNumber);
    return mTerminal.transmit(command);
}
```

`checkCommand()` 咨询 `AccessControlEnforcer.checkCommand()`，该函数遵守附加到通道的规则中的任何 APDU 过滤器（`APDU-AR-DO`），因此规则可以允许小程序但限制哪些命令 APDU 被允许。

### 38.13.6 通道打开路径端到端

下图跟踪了一个非特权应用打开到小程序的逻辑通道，显示了在任何 APDU 到达 SE 之前访问控制在哪里执行。

```mermaid
sequenceDiagram
    participant App as "App (android.se.omapi.Session)"
    participant SES as "SecureElementService (android.uid.se)"
    participant Term as "Terminal (per SE)"
    participant ACE as "AccessControlEnforcer"
    participant HAL as "SE HAL (ISecureElement)"
    participant SE as "Secure Element / Applet"

    App->>SES: "openLogicalChannel(aid, p2)"
    SES->>SES: "resolve package from calling UID"
    SES->>Term: "openLogicalChannel(session, aid, p2, pkg, pid)"
    Term->>ACE: "setUpChannelAccess(aid, pkg)"
    ACE->>HAL: "open channel to ARA-M, GET DATA (rules)"
    HAL->>SE: "read ARA / ARF access rules"
    SE-->>ACE: "REF-AR-DO rules"
    ACE-->>Term: "ChannelAccess (ALLOWED or DENIED)"
    alt access allowed
        Term->>HAL: "openLogicalChannel(aid, p2)"
        HAL->>SE: "MANAGE CHANNEL + SELECT aid"
        SE-->>HAL: "channel number + SELECT response"
        HAL-->>Term: "LogicalChannelResponse"
        Term-->>SES: "Channel (access attached)"
        SES-->>App: "ISecureElementChannel"
    else access denied
        Term-->>SES: "SecurityException / null"
        SES-->>App: "open fails"
    end
```

### 38.13.7 OMAPI 与 NFC 卡模拟的关系

OMAPI（通过 SPI/I2C/SWP 从应用处理器访问小程序）和 NFC 离主机卡模拟（38.6、38.7）都到达同一个物理 eSE / UICC，但通过不同的路径：OMAPI 走应用 → `SecureElementService` → SE HAL，而非接触式交易则走外部读取器 → NFCC → SE（通过 RF/HCI 链路），应用处理器不参与其中。

两者在 `NFC_AR_DO` 访问规则处交汇。当 NfcService 即将广播一个离主机交易事件（38.7.6）时，它会询问 SecureElement 服务某个包是否被允许接收该 AID 的事件：

```java
// Source: packages/apps/SecureElement/src/com/android/se/SecureElementService.java
public synchronized boolean[] isNfcEventAllowed(String reader, byte[] aid,
        String[] packageNames, int userId) throws RemoteException {
    ...
    Terminal terminal = getTerminal(reader);
    ...
    return terminal.isNfcEventAllowed(context.getPackageManager(), aid, packageNames);
}
```

`Terminal.isNfcEventAllowed()` 通过强制器运行相同的 ARA/ARF 规则集，但评估的是 `NFC-AR-DO`（NFC 事件访问）字段，而非 APDU 访问字段。因此，SE 上配置的访问规则既决定了谁可以通过 OMAPI 打开到小程序的通道，也决定了谁可以在该小程序处理非接触式交易时被通知——一个规则存储，两个执行面。

### 38.13.8 eUICC 和 ISD-R AID

同一个 SecureElement 服务也为 eSIM 配置文件管理提供了 eUICC（嵌入式 SIM）的前端。`Terminal` 通过固定的 AID 识别 ISD-R（Issuer Security Domain Root）小程序，并在访问控制中特殊处理：

```java
// Source: packages/apps/SecureElement/src/com/android/se/Terminal.java
public static final byte[] ISD_R_AID =
        new byte[]{ (byte) 0xA0, 0x00, 0x00, 0x05, 0x59, 0x10, 0x10, ... };
...
// Check carrier privilege when AID is not ISD-R
if (packageName != null && getName().startsWith(SecureElementService.UICC_TERMINAL)
        && !Arrays.equals(aid, ISD_R_AID)) {
    ... checkCarrierPrivilege ...
}
```

LPA（Local Profile Assistant）组件负责下载和安装 eSIM 配置文件，它使用 OMAPI 逻辑通道访问 ISD-R；对 ISD-R 跳过运营商权限检查，正是因为 eSIM 管理由特权权限控制。
## 38.14 动手尝试：NFC 开发练习

### 38.14.1 练习 1：读取 NDEF 标签

**目标**：构建一个 Activity，能够读取标签中的 NDEF 消息。

```java
public class ReadNdefActivity extends Activity {

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_read_ndef);
        handleIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        handleIntent(intent);
    }

    private void handleIntent(Intent intent) {
        String action = intent.getAction();
        if (NfcAdapter.ACTION_NDEF_DISCOVERED.equals(action)
                || NfcAdapter.ACTION_TECH_DISCOVERED.equals(action)
                || NfcAdapter.ACTION_TAG_DISCOVERED.equals(action)) {

            Parcelable[] rawMessages = intent.getParcelableArrayExtra(
                    NfcAdapter.EXTRA_NDEF_MESSAGES);

            if (rawMessages != null) {
                NdefMessage[] messages = new NdefMessage[rawMessages.length];
                for (int i = 0; i < rawMessages.length; i++) {
                    messages[i] = (NdefMessage) rawMessages[i];
                }
                processNdefMessages(messages);
            }

            Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
            byte[] tagId = intent.getByteArrayExtra(NfcAdapter.EXTRA_ID);
            Log.d("NFC", "Tag ID: " + bytesToHex(tagId));
            Log.d("NFC", "Tag techs: " +
                    Arrays.toString(tag.getTechList()));
        }
    }

    private void processNdefMessages(NdefMessage[] messages) {
        for (NdefMessage msg : messages) {
            for (NdefRecord record : msg.getRecords()) {
                short tnf = record.getTnf();
                byte[] type = record.getType();
                byte[] payload = record.getPayload();

                Log.d("NFC", "TNF: " + tnf);
                Log.d("NFC", "Type: " + new String(type));

                Uri uri = record.toUri();
                if (uri != null) {
                    Log.d("NFC", "URI: " + uri.toString());
                }

                String mime = record.toMimeType();
                if (mime != null) {
                    Log.d("NFC", "MIME: " + mime);
                    Log.d("NFC", "Data: " + new String(payload));
                }
            }
        }
    }

    private static String bytesToHex(byte[] bytes) {
        if (bytes == null) return "null";
        StringBuilder sb = new StringBuilder();
        for (byte b : bytes) {
            sb.append(String.format("%02X", b));
        }
        return sb.toString();
    }
}
```

**清单注册**：

```xml
<activity android:name=".ReadNdefActivity"
          android:exported="true"
          android:launchMode="singleTop">
    <intent-filter>
        <action android:name="android.nfc.action.NDEF_DISCOVERED" />
        <category android:name="android.intent.category.DEFAULT" />
        <data android:mimeType="text/plain" />
    </intent-filter>
    <intent-filter>
        <action android:name="android.nfc.action.NDEF_DISCOVERED" />
        <category android:name="android.intent.category.DEFAULT" />
        <data android:scheme="https" />
    </intent-filter>
</activity>
```

**验证**：使用 NFC TagWriter 等工具写入 NDEF URI 标签，然后轻触手机。该 Activity 应启动并显示标签内容。

### 38.14.2 练习 2：写入 NDEF 标签

**目标**：将 NDEF 内容写入空白或可重写标签。

```java
public class WriteNdefActivity extends Activity {
    private NfcAdapter mNfcAdapter;
    private PendingIntent mPendingIntent;
    private boolean mWriteMode = false;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_write_ndef);

        mNfcAdapter = NfcAdapter.getDefaultAdapter(this);
        mPendingIntent = PendingIntent.getActivity(this, 0,
                new Intent(this, getClass())
                        .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
                PendingIntent.FLAG_MUTABLE);
    }

    @Override
    protected void onResume() {
        super.onResume();
        // Enable foreground dispatch to catch any tag
        mNfcAdapter.enableForegroundDispatch(this, mPendingIntent,
                null, null);
    }

    @Override
    protected void onPause() {
        super.onPause();
        mNfcAdapter.disableForegroundDispatch(this);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (mWriteMode) {
            Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
            writeTag(tag);
        }
    }

    private void writeTag(Tag tag) {
        // Build the NDEF message
        NdefRecord uriRecord = NdefRecord.createUri("https://android.com");
        NdefRecord textRecord = NdefRecord.createTextRecord("en",
                "Hello from AOSP Internals!");
        NdefRecord aarRecord = NdefRecord.createApplicationRecord(
                "com.example.nfcdemo");

        NdefMessage message = new NdefMessage(uriRecord, textRecord,
                aarRecord);

        try {
            Ndef ndef = Ndef.get(tag);
            if (ndef != null) {
                ndef.connect();
                if (!ndef.isWritable()) {
                    Log.e("NFC", "Tag is read-only");
                    return;
                }
                if (ndef.getMaxSize() < message.toByteArray().length) {
                    Log.e("NFC", "Tag capacity too small");
                    return;
                }
                ndef.writeNdefMessage(message);
                Log.d("NFC", "Write successful!");
                ndef.close();
            } else {
                // Try to format the tag
                NdefFormatable formatable = NdefFormatable.get(tag);
                if (formatable != null) {
                    formatable.connect();
                    formatable.format(message);
                    formatable.close();
                    Log.d("NFC", "Format and write successful!");
                } else {
                    Log.e("NFC", "Tag does not support NDEF");
                }
            }
        } catch (Exception e) {
            Log.e("NFC", "Write failed", e);
        }
    }

    public void enableWriteMode() {
        mWriteMode = true;
        // Show UI indicating "tap a tag to write"
    }
}
```

**验证**：轻触空白 NTAG213/215/216 标签，然后使用练习 1 或其他 NFC 读取应用读取该标签。

### 38.14.3 练习 3：实现支付 HCE 服务

**目标**：构建一个最小 HCE（Host Card Emulation）服务，响应支付 SELECT 命令。

**服务实现**：

```java
public class DemoPaymentService extends HostApduService {
    private static final String TAG = "DemoPaymentService";

    // Visa AID
    private static final String VISA_AID = "A0000000041010";

    // Status words
    private static final byte[] SW_OK = {(byte) 0x90, 0x00};
    private static final byte[] SW_UNKNOWN = {0x6F, 0x00};
    private static final byte[] SW_CLA_NOT_SUPPORTED = {0x6E, 0x00};
    private static final byte[] SW_INS_NOT_SUPPORTED = {0x6D, 0x00};

    // SELECT response: FCI template
    private static final byte[] SELECT_RESPONSE = buildSelectResponse();

    @Override
    public byte[] processCommandApdu(byte[] apdu, Bundle extras) {
        Log.d(TAG, "Received APDU: " + bytesToHex(apdu));

        if (apdu.length < 4) {
            return SW_UNKNOWN;
        }

        byte cla = apdu[0];
        byte ins = apdu[1];

        // Handle SELECT command (INS = 0xA4)
        if (ins == (byte) 0xA4) {
            return handleSelect(apdu);
        }

        // Handle GET PROCESSING OPTIONS (INS = 0xA8)
        if (ins == (byte) 0xA8) {
            return handleGpo(apdu);
        }

        return SW_INS_NOT_SUPPORTED;
    }

    @Override
    public void onDeactivated(int reason) {
        Log.d(TAG, "Deactivated: " +
                (reason == DEACTIVATION_LINK_LOSS ?
                        "link loss" : "deselected"));
    }

    private byte[] handleSelect(byte[] apdu) {
        // Extract AID from SELECT APDU
        if (apdu.length >= 5) {
            int aidLength = apdu[4] & 0xFF;
            if (apdu.length >= 5 + aidLength) {
                byte[] aid = new byte[aidLength];
                System.arraycopy(apdu, 5, aid, 0, aidLength);
                Log.d(TAG, "SELECT AID: " + bytesToHex(aid));

                // Return FCI with SW 9000
                return concat(SELECT_RESPONSE, SW_OK);
            }
        }
        return SW_UNKNOWN;
    }

    private byte[] handleGpo(byte[] apdu) {
        // Return minimal GPO response
        // In production, this would contain real EMV data
        byte[] gpoResponse = {
            (byte) 0x80, 0x06,  // Response Format 1
            0x00, 0x00,         // AIP
            0x08, 0x01, 0x01, 0x00  // AFL
        };
        return concat(gpoResponse, SW_OK);
    }

    private static byte[] buildSelectResponse() {
        // Minimal FCI template
        return new byte[] {
            0x6F, 0x0A,                 // FCI Template
            (byte) 0x84, 0x07,          // DF Name (AID)
            (byte) 0xA0, 0x00, 0x00,    // Visa AID
            0x00, 0x04, 0x10, 0x10,
            (byte) 0xA5, 0x00           // FCI Proprietary Template (empty)
        };
    }

    // ... utility methods
}
```

**服务声明**（`res/xml/payment_service.xml`）：

```xml
<host-apdu-service xmlns:android="http://schemas.android.com/apk/res/android"
    android:description="@string/demo_payment_description"
    android:requireDeviceUnlock="false">

    <aid-group android:description="@string/payment_aids"
               android:category="payment">
        <aid-filter android:name="A0000000041010" />
    </aid-group>
</host-apdu-service>
```

**清单文件**：

```xml
<service android:name=".DemoPaymentService"
         android:exported="true"
         android:permission="android.permission.BIND_NFC_SERVICE">
    <intent-filter>
        <action android:name=
            "android.nfc.cardemulation.action.HOST_APDU_SERVICE" />
    </intent-filter>
    <meta-data android:name=
            "android.nfc.cardemulation.host_apdu_service"
               android:resource="@xml/payment_service" />
</service>
```

**验证**：使用另一部手机上的 NFC 读取应用发送 SELECT APDU（Visa AID）。

### 38.14.4 练习 4：使用读卡器模式

**目标**：使用读卡器（Reader）模式实现可靠的标签读取，避免卡片模拟干扰。

```java
public class ReaderModeActivity extends Activity
        implements NfcAdapter.ReaderCallback {
    private NfcAdapter mNfcAdapter;
    private TextView mStatusText;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_reader_mode);
        mStatusText = findViewById(R.id.status_text);
        mNfcAdapter = NfcAdapter.getDefaultAdapter(this);
    }

    @Override
    protected void onResume() {
        super.onResume();
        Bundle options = new Bundle();
        options.putInt(NfcAdapter.EXTRA_READER_PRESENCE_CHECK_DELAY, 250);

        mNfcAdapter.enableReaderMode(this, this,
                NfcAdapter.FLAG_READER_NFC_A |
                NfcAdapter.FLAG_READER_NFC_B |
                NfcAdapter.FLAG_READER_NFC_F |
                NfcAdapter.FLAG_READER_NFC_V,
                options);
    }

    @Override
    protected void onPause() {
        super.onPause();
        mNfcAdapter.disableReaderMode(this);
    }

    @Override
    public void onTagDiscovered(Tag tag) {
        // This runs on a binder thread -- not the main thread
        StringBuilder info = new StringBuilder();
        info.append("Tag UID: ").append(bytesToHex(tag.getId())).append("\n");
        info.append("Technologies:\n");
        for (String tech : tag.getTechList()) {
            info.append("  - ").append(tech).append("\n");
        }

        // Try to read NDEF
        Ndef ndef = Ndef.get(tag);
        if (ndef != null) {
            try {
                ndef.connect();
                NdefMessage msg = ndef.getNdefMessage();
                if (msg != null) {
                    info.append("NDEF message: ")
                        .append(msg.getRecords().length)
                        .append(" records\n");
                    for (NdefRecord record : msg.getRecords()) {
                        Uri uri = record.toUri();
                        if (uri != null) {
                            info.append("  URI: ").append(uri).append("\n");
                        }
                    }
                }
                ndef.close();
            } catch (Exception e) {
                info.append("Error: ").append(e.getMessage()).append("\n");
            }
        }

        // Try IsoDep for smart cards
        IsoDep isoDep = IsoDep.get(tag);
        if (isoDep != null) {
            try {
                isoDep.connect();
                isoDep.setTimeout(5000);

                // Send SELECT PPSE
                byte[] selectPpse = {
                    0x00, (byte) 0xA4, 0x04, 0x00,
                    0x0E,  // Lc = 14 bytes
                    0x32, 0x50, 0x41, 0x59, 0x2E, 0x53, 0x59, 0x53,
                    0x2E, 0x44, 0x44, 0x46, 0x30, 0x31,  // "2PAY.SYS.DDF01"
                    0x00   // Le
                };
                byte[] response = isoDep.transceive(selectPpse);
                info.append("PPSE response: ")
                    .append(bytesToHex(response)).append("\n");

                isoDep.close();
            } catch (Exception e) {
                info.append("IsoDep error: ")
                    .append(e.getMessage()).append("\n");
            }
        }

        final String result = info.toString();
        runOnUiThread(() -> mStatusText.setText(result));
    }
}
```

**验证**：轻触各种 NFC 标签和卡片，Activity 应显示它们的技术详情和内容。

### 38.14.5 练习 5：前台调度

**目标**：使用前台（Foreground）调度截获原本发往其他应用的标签。

```java
public class ForegroundDispatchActivity extends Activity {
    private NfcAdapter mNfcAdapter;
    private PendingIntent mPendingIntent;
    private IntentFilter[] mIntentFilters;
    private String[][] mTechLists;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_foreground);

        mNfcAdapter = NfcAdapter.getDefaultAdapter(this);

        mPendingIntent = PendingIntent.getActivity(this, 0,
                new Intent(this, getClass())
                        .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
                PendingIntent.FLAG_MUTABLE);

        // Match all NDEF messages
        IntentFilter ndefFilter = new IntentFilter(
                NfcAdapter.ACTION_NDEF_DISCOVERED);
        try {
            ndefFilter.addDataType("*/*");
        } catch (IntentFilter.MalformedMimeTypeException e) {
            throw new RuntimeException(e);
        }

        // Match all tech tags
        IntentFilter techFilter = new IntentFilter(
                NfcAdapter.ACTION_TECH_DISCOVERED);

        mIntentFilters = new IntentFilter[] { ndefFilter, techFilter };

        // Match any NFC technology
        mTechLists = new String[][] {
            { NfcA.class.getName() },
            { NfcB.class.getName() },
            { NfcF.class.getName() },
            { NfcV.class.getName() },
            { IsoDep.class.getName() },
        };
    }

    @Override
    protected void onResume() {
        super.onResume();
        mNfcAdapter.enableForegroundDispatch(this,
                mPendingIntent, mIntentFilters, mTechLists);
    }

    @Override
    protected void onPause() {
        super.onPause();
        mNfcAdapter.disableForegroundDispatch(this);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        Log.d("NFC", "Foreground dispatch received: " + intent.getAction());
        Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
        if (tag != null) {
            Log.d("NFC", "Tag: " + Arrays.toString(tag.getTechList()));
        }
    }
}
```

### 38.14.6 练习 6：转储 NFC 路由表

**目标**：使用 `dumpsys` 检查 NFC 服务状态和路由表。

```bash
# Dump the full NFC service state
adb shell dumpsys nfc

# Key sections to examine:
# - "mState" -- NFC enabled/disabled
# - "Routing Table" -- AID routing entries
# - "HCE Services" -- registered HostApduService components
# - "Discovery Parameters" -- current polling configuration

# Example output analysis:
# Look for lines like:
#   mState=ON
#   mScreenState=ON_UNLOCKED
#   AID Routing Table:
#     A0000000041010 -> Route: 0x00 (Host)
#     A0000000031010 -> Route: 0x02 (eSE)
```

检查 NFC HAL：

```bash
# Check if NFC HAL is running
adb shell service list | grep nfc

# Check VINTF for NFC HAL declaration
adb shell cat /vendor/etc/vintf/manifest.xml | grep -A5 nfc

# Inspect NFC system properties
adb shell getprop | grep nfc
```

检查 NFC 控制器状态：

```bash
# Enable NFC debug logging
adb shell setprop persist.nfc.debug_enabled true

# View NFC logs
adb logcat -s NfcService:V NfcDispatcher:V NfcCardEmulationManager:V

# Enable NCI protocol snoop log
adb shell setprop persist.nfc.snoop_log_mode full
```

### 38.14.7 练习 7：通过 AIDL 查看 NFC HAL

**目标**：通过检查 AIDL 定义来理解 HAL 接口。

```bash
# Browse the AIDL HAL interface
find $ANDROID_BUILD_TOP/hardware/interfaces/nfc/aidl \
    -name "*.aidl" -not -path "*/aidl_api/*" | sort

# View the current frozen API
cat $ANDROID_BUILD_TOP/hardware/interfaces/nfc/aidl/\
    aidl_api/android.hardware.nfc/current/android/hardware/nfc/INfc.aidl

# Compare versions to see API evolution
diff $ANDROID_BUILD_TOP/hardware/interfaces/nfc/aidl/\
    aidl_api/android.hardware.nfc/1/android/hardware/nfc/INfc.aidl \
     $ANDROID_BUILD_TOP/hardware/interfaces/nfc/aidl/\
    aidl_api/android.hardware.nfc/2/android/hardware/nfc/INfc.aidl

# Run VTS tests against the HAL
atest VtsHalNfcTargetTest
```

**探索问题**：

1. AIDL v1 和 v2 之间新增了哪些方法？
2. `NfcConfig` 包含哪些字段？这些字段如何影响路由？
3. `INfcClientCallback` 传递哪些事件？
4. HAL 如何处理电源管理（`NfcCloseType`）？

### 38.14.8 练习 8：NFC-F FeliCa 模拟

**目标**：构建一个最小 NFC-F（FeliCa）卡模拟服务。

**服务实现**：

```java
public class DemoFeliCaService extends HostNfcFService {
    private static final String TAG = "DemoFeliCaService";

    // FeliCa command codes
    private static final byte CMD_POLLING = 0x04;
    private static final byte CMD_READ_WITHOUT_ENCRYPTION = 0x06;
    private static final byte RESP_READ_WITHOUT_ENCRYPTION = 0x07;

    @Override
    public byte[] processNfcFPacket(byte[] packet, Bundle extras) {
        Log.d(TAG, "Received NFC-F packet: " + bytesToHex(packet));

        if (packet.length < 10) {
            return null;  // Too short
        }

        byte length = packet[0];
        byte commandCode = packet[1];
        // NFCID2 is bytes 2-9

        switch (commandCode) {
            case CMD_READ_WITHOUT_ENCRYPTION:
                return handleReadWithoutEncryption(packet);
            default:
                Log.d(TAG, "Unknown command: " +
                        String.format("0x%02X", commandCode));
                return null;
        }
    }

    @Override
    public void onDeactivated(int reason) {
        Log.d(TAG, "FeliCa deactivated: reason=" + reason);
    }

    private byte[] handleReadWithoutEncryption(byte[] packet) {
        // Build a minimal Read Without Encryption response
        byte[] nfcid2 = new byte[8];
        System.arraycopy(packet, 2, nfcid2, 0, 8);

        // Response: Length + RespCode + NFCID2 + StatusFlag1 +
        //           StatusFlag2 + NumBlocks + BlockData
        byte[] blockData = "HelloFeliCa!1234".getBytes();  // 16 bytes
        byte[] response = new byte[1 + 1 + 8 + 1 + 1 + 1 + 16];
        response[0] = (byte) response.length;  // Length
        response[1] = RESP_READ_WITHOUT_ENCRYPTION;
        System.arraycopy(nfcid2, 0, response, 2, 8);
        response[10] = 0x00;  // Status Flag 1: success
        response[11] = 0x00;  // Status Flag 2: success
        response[12] = 0x01;  // Number of blocks
        System.arraycopy(blockData, 0, response, 13, 16);

        return response;
    }
}
```

**服务声明**（`res/xml/felica_service.xml`）：

```xml
<host-nfcf-service xmlns:android="http://schemas.android.com/apk/res/android"
    android:description="@string/demo_felica_description">
    <system-code-filter android:name="4000"
                        android:nfcid2="02FE010203040506" />
</host-nfcf-service>
```

**清单文件**：

```xml
<service android:name=".DemoFeliCaService"
         android:exported="true"
         android:permission="android.permission.BIND_NFC_SERVICE">
    <intent-filter>
        <action android:name=
            "android.nfc.cardemulation.action.HOST_NFCF_SERVICE" />
    </intent-filter>
    <meta-data android:name=
            "android.nfc.cardemulation.host_nfcf_service"
               android:resource="@xml/felica_service" />
</service>
```

---
## 总结

本章从 13.56 MHz 无线射频到面向应用的 API 层面，深入探讨了 Android 的 NFC 协议栈：

**架构**——NFC 协议栈是一个分层系统，涵盖 AIDL HAL（`INfc`）、libnfc-nci NCI 协议库、JNI 桥接层（`NativeNfcManager`）、核心守护进程 `NfcService` 以及公开 API `NfcAdapter`。整个协议栈以 Mainline APEX 模块（`com.android.nfcservices`）的形式发布。

**NfcService**——这个超过 6666 行的中央协调器负责管理 NFC 硬件生命周期、基于屏幕状态的轮询、消息处理循环、标签发现、卡模拟以及路由表更新。

**NFC HAL**——AIDL HAL（`android.hardware.nfc.INfc`）为 NCI 主机操作提供了包含 11 个方法的接口。`NfcConfig` 携带硬件相关的路由和配置。回调接口（`INfcClientCallback`）传递 NCI 数据和生命周期事件。

**NDEF**——NDEF（NFC 数据交换格式）将带有类型的载荷（URI、文本、MIME、自定义）编码为 `NdefMessage`/`NdefRecord` 结构。3 位的 TNF 字段加上类型字节用于标识载荷格式。URI 前缀压缩可节省标签上的字节。

**标签分发**——Android 通过三级 Intent 链分发标签：`ACTION_NDEF_DISCOVERED`（最具体）、`ACTION_TECH_DISCOVERED`（技术匹配）和 `ACTION_TAG_DISCOVERED`（兜底）。前台分发和读卡器模式为前台 Activity 提供独占的标签访问权限。

**HCE**——HCE（主机卡模拟）允许应用模拟 ISO-DEP 智能卡。`HostApduService` 处理 APDU 命令，`CardEmulationManager` 协调 AID 路由，`AidRoutingManager` 对 NFCC 路由表进行编程。观察者模式可在卡激活前实现轮询检测。

**安全元件**——eSE（嵌入式安全元件）和 UICC（通用集成电路卡）安全元件提供硬件隔离的执行环境，用于高安全凭证。OMAPI（开放移动 API）提供应用层访问。离卡卡模拟直接将交易路由至安全元件。

**NFC-F 和 NFC-V**——FeliCa（NFC-F）支持通过 `NfcF` 实现的读卡器模式，以及通过 `HostNfcFService` 实现的主机模拟。NFC-V（ISO 15693）为库存和工业标签提供更远距离的通信。

**Android 17**——NFC Mainline 模块新增了 **Tap to X**（通过 `PERFORM_GESTURE_EXCHANGE` 门控的 `NfcGestureExchangeCallbackListener` / 手势交换 API，位于 `tap_to_x` 标志后）、`allowOneTransaction()` 单次触控的观察者模式逃生出口，以及**钱包角色关联包**（`PROPERTY_ALLOW_SHARED_ROLE_PRIORITY`），允许 `ROLE_WALLET` 持有者与兄弟包共享路由优先级。几乎所有变更都由 `packages/modules/Nfc/flags/flags.aconfig` 中的 aconfig 标志控制。

需要研究的关键源文件：

| 文件 | 路径 |
|------|------|
| NfcService | `packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcService.java` |
| NfcDispatcher | `packages/modules/Nfc/NfcNci/src/com/android/nfc/NfcDispatcher.java` |
| DeviceHost | `packages/modules/Nfc/NfcNci/src/com/android/nfc/DeviceHost.java` |
| NfcAdapter | `packages/modules/Nfc/framework/java/android/nfc/NfcAdapter.java` |
| NdefRecord | `packages/modules/Nfc/framework/java/android/nfc/NdefRecord.java` |
| CardEmulationManager | `packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/CardEmulationManager.java` |
| HostEmulationManager | `packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/HostEmulationManager.java` |
| AidRoutingManager | `packages/modules/Nfc/NfcNci/src/com/android/nfc/cardemulation/AidRoutingManager.java` |
| NativeNfcManager | `packages/modules/Nfc/NfcNci/nci/src/com/android/nfc/dhimpl/NativeNfcManager.java` |
| INfc.aidl | `hardware/interfaces/nfc/aidl/aidl_api/android.hardware.nfc/current/android/hardware/nfc/INfc.aidl` |
| NfcConfig.aidl | `hardware/interfaces/nfc/aidl/aidl_api/android.hardware.nfc/current/android/hardware/nfc/NfcConfig.aidl` |