# 第 39 章：USB、ADB 与 MTP

Android 中的 USB 连接同时服务于三个截然不同的受众：通过 ADB（Android Debug Bridge）调试应用的开发者、通过 MTP（Media Transfer Protocol）传输照片的最终用户，以及通过 USB 主机模式（USB host mode）连接游戏控制器的配件制造商。每个受众使用的都是同一协议栈的不同部分，该协议栈从用户空间的 Java 服务一直深入到 Linux 内核的 USB 设备（gadget）和主机控制器驱动。本章将追踪从 USB 线缆出发、经过 HAL（硬件抽象层）、进入框架服务、最终到达应用层的每一个字节，并在全文中引用真实的 AOSP 源码路径。

---
## 39.1 USB 框架概述

### 39.1.1 总体架构

Android 的 USB 子系统分为四个垂直层级：公开 SDK API（`UsbManager`）、系统服务（`UsbService` 及其子管理器）、硬件抽象层（IUsb 和 IUsbGadget AIDL HAL）以及 Linux 内核 USB 子系统（gadget 驱动程序、主机控制器驱动程序、configfs、functionfs）。

```mermaid
graph TD
    subgraph "Application Layer"
        APP["Application / Settings UI"]
        UM["UsbManager API"]
    end

    subgraph "System Server (USB Service)"
        US["UsbService"]
        UDM["UsbDeviceManager"]
        UHM["UsbHostManager"]
        UPM["UsbPortManager"]
        UPERM["UsbPermissionManager"]
    end

    subgraph "HAL Layer"
        IUSB["IUsb AIDL HAL"]
        IUSBG["IUsbGadget AIDL HAL"]
    end

    subgraph "Kernel Layer"
        GADGET["USB Gadget Driver"]
        HOST["USB Host Controller"]
        CONFIGFS["ConfigFS / FunctionFS"]
        TYPEC["USB Type-C Controller"]
    end

    APP --> UM
    UM -->|"Binder IPC"| US
    US --> UDM
    US --> UHM
    US --> UPM
    US --> UPERM
    UDM -->|"AIDL Binder"| IUSBG
    UPM -->|"AIDL Binder"| IUSB
    UHM -->|"JNI"| HOST
    IUSBG --> GADGET
    IUSBG --> CONFIGFS
    IUSB --> TYPEC
    HOST -->|"/dev/bus/usb"| APP
```

### 39.1.2 关键组件

| 组件 | 类型 | 源码路径 | 角色 |
|-----------|------|-------------|------|
| `UsbManager` | SDK API | `frameworks/base/core/java/android/hardware/usb/UsbManager.java` | 面向应用的公开 API |
| `UsbService` | 系统服务 | `frameworks/base/services/usb/.../UsbService.java` | 中央协调器 |
| `UsbDeviceManager` | 内部管理器 | `frameworks/base/services/usb/.../UsbDeviceManager.java` | Gadget 模式状态机 |
| `UsbHostManager` | 内部管理器 | `frameworks/base/services/usb/.../UsbHostManager.java` | 主机模式设备枚举 |
| `UsbPortManager` | 内部管理器 | `frameworks/base/services/usb/.../UsbPortManager.java` | Type-C 端口管理 |
| `UsbPermissionManager` | 内部管理器 | `frameworks/base/services/usb/.../UsbPermissionManager.java` | 按用户跟踪权限 |
| `IUsb` | AIDL HAL | `hardware/interfaces/usb/aidl/.../IUsb.aidl` | 端口状态、角色切换 |
| `IUsbGadget` | AIDL HAL | `hardware/interfaces/usb/gadget/aidl/.../IUsbGadget.aidl` | Gadget 功能配置 |
| `adbd` | 原生守护进程 | `packages/modules/adb/daemon/main.cpp` | ADB 守护进程 |
| MTP 原生层 | 原生库 | `frameworks/av/media/mtp/` | MTP 协议实现 |
| MTP 服务 | Java 服务 | `packages/services/Mtp/` | MTP 文档提供程序 |

### 39.1.3 双模式架构：Gadget 模式与主机模式

单个 USB Type-C 端口可运行于两种根本不同的模式，具体取决于通过 USB Power Delivery 协议协商的数据角色：

1. **设备/Gadget 模式（UFP，上行的端口）**：Android 设备作为主机（通常是 PC）的外设出现。此模式支持 MTP 文件传输、ADB 调试、PTP 照片传输、RNDIS 网络共享、MIDI 以及 USB 配件（AOA）。内核的 USB gadget 框架（`configfs`）公开复合 USB 功能。

2. **主机模式（DFP，下行的端口）**：Android 设备作为 USB 主机。连接的 USB 外设（键盘、鼠标、存储设备、音频设备）被枚举并通过 `UsbManager` API 提供给应用使用。

`UsbPortManager` 通过 `IUsb` HAL 监控端口状态变化，并协调这两种模式之间的切换。

### 39.1.4 UsbManager——公开 API

`UsbManager`（源码：`frameworks/base/core/java/android/hardware/usb/UsbManager.java`）是带有 `@SystemService` 注解的入口点，应用通过它与 USB 交互。它提供以下功能：

**设备（gadget）模式操作：**

- 查询和设置当前 USB 功能（MTP、PTP 等）
- 获取 USB 配件信息
- 打开 USB 配件连接

**主机模式操作：**

- 枚举已连接的 USB 设备（`getDeviceList()`）
- 请求与设备通信的权限
- 打开设备连接（`openDevice()`）

**功能常量**定义了可用的 gadget 配置：

```java
// From UsbManager.java -- function bitmask values
public static final long FUNCTION_NONE = 0;
public static final long FUNCTION_MTP = GadgetFunction.MTP;       // 1 << 2
public static final long FUNCTION_PTP = GadgetFunction.PTP;       // 1 << 4
public static final long FUNCTION_RNDIS = GadgetFunction.RNDIS;   // 1 << 5
public static final long FUNCTION_MIDI = GadgetFunction.MIDI;     // 1 << 3
public static final long FUNCTION_ACCESSORY = GadgetFunction.ACCESSORY; // 1 << 1
public static final long FUNCTION_AUDIO_SOURCE = GadgetFunction.AUDIO_SOURCE; // 1 << 6
public static final long FUNCTION_ADB = GadgetFunction.ADB;       // 1
public static final long FUNCTION_NCM = GadgetFunction.NCM;       // 1 << 10
public static final long FUNCTION_UVC = GadgetFunction.UVC;       // 1 << 7
```

这些常量直接映射到 `hardware/interfaces/usb/gadget/aidl/android/hardware/usb/gadget/GadgetFunction.aidl` 中定义的 `GadgetFunction` AIDL 可序列化对象。

### 39.1.5 UsbService——中央协调器

`UsbService`（源码：`frameworks/base/services/usb/java/com/android/server/usb/UsbService.java`）实现了 `IUsbManager`，运行于 `system_server` 之中。它是所有 USB 操作的 Binder 端点，并将工作委托给专门的子管理器：

```mermaid
graph LR
    subgraph "UsbService Delegation"
        US["UsbService<br/>(IUsbManager.Stub)"]
        UDM["UsbDeviceManager<br/>gadget mode"]
        UHM["UsbHostManager<br/>host mode"]
        UPM["UsbPortManager<br/>Type-C ports"]
        UPERM["UsbPermissionManager<br/>per-user permissions"]
        U4M["Usb4Manager<br/>USB4/Thunderbolt"]
        UALSA["UsbAlsaManager<br/>audio devices"]
        UAUTH["UsbAuthManager<br/>host device authorization"]
    end

    US --> UDM
    US --> UHM
    US --> UPM
    US --> UPERM
    US --> U4M
    US --> UALSA
    US --> UAUTH
```

`UsbAuthManager` 仅在设置了 `enableUsbHostAuthorization` 标志时才会被构造（参见 `frameworks/base/services/usb/java/com/android/server/usb/UsbService.java` 中 `mAuthManager = new UsbAuthManager(...)` 的调用位置）；它桥接到一个新的进程外 Rust 守护进程，详见第 39.10 节。

该服务的生命周期遵循标准的 `SystemService` 模式：

1. **构造**：在 `system_server` 启动期间，`UsbService` 被实例化。
2. **`systemReady()`**：触发所有子管理器的初始化。`UsbHostManager` 启动一个原生线程来监控 `/dev/bus/usb` 上的设备连接/断开事件。`UsbPortManager` 向 HAL 查询当前端口状态。
3. **运行时**：处理来自应用的 Binder 调用，广播 USB 状态变化，管理每个用户配置文件的权限和设置。

### 39.1.6 系统属性与 Sysfs 路径

`UsbDeviceManager` 通过多个内核接口和系统属性来监控和控制 USB 状态：

| 接口 | 路径 | 用途 |
|-----------|------|---------|
| USB 状态 sysfs | `/sys/class/android_usb/android0/state` | 旧式 gadget 状态 |
| USB 功能 sysfs | `/sys/class/android_usb/android0/functions` | 旧式功能配置 |
| UDC 控制器 | `sys.usb.controller` (sysprop) | ConfigFS UDC 名称 |
| USB 配置 | `persist.sys.usb.config` (sysprop) | 持久性 USB 配置 |
| RNDIS 地址 | `/sys/class/android_usb/android0/f_rndis/ethaddr` | 网络共享 MAC |
| MIDI ALSA | `/sys/class/android_usb/android0/f_midi/alsa` | MIDI 设备信息 |
| UEvent 匹配 | `DEVPATH=/devices/virtual/android_usb/android0` | 旧式状态变化 |
| UEvent 匹配 | `SUBSYSTEM=udc` | 现代 UDC 状态变化 |
| FunctionFS | `/dev/usb-ffs/adb/` | ADB FunctionFS 端点 |

---
## 39.2 UsbDeviceManager：小工具模式状态机

### 39.2.1 概述

`UsbDeviceManager`（源码路径：`frameworks/base/services/usb/java/com/android/server/usb/UsbDeviceManager.java`）是 USB 框架中最复杂的组件。它管理 Android 设备作为 USB 外设时的对外表现，处理功能切换（MTP、PTP、RNDIS、配件模式、MIDI、ADB）、由线缆事件触发的状态迁移，以及锁屏状态、用户偏好和内核级 USB 配置之间的精妙协调。

该类实现了 `ActivityTaskManagerInternal.ScreenObserver` 以响应锁屏状态变化——这是一个关键细节，因为 MTP 访问用户数据需要解锁屏幕。

### 39.2.2 架构

```mermaid
graph TD
    subgraph "UsbDeviceManager"
        UEVENT["UsbUEventObserver<br/>(kernel uevent listener)"]
        HANDLER["UsbHandler<br/>(abstract state machine)"]
        HAL_HANDLER["UsbHandlerHal<br/>(HAL-based)"]
        LEGACY_HANDLER["UsbHandlerLegacy<br/>(sysfs-based)"]
        GADGET_HAL["UsbGadgetHal<br/>(AIDL proxy)"]
    end

    subgraph "Kernel"
        UEVENT_K["Kernel UEvent"]
        CONFIGFS_K["ConfigFS Gadget"]
        FFS_K["FunctionFS"]
    end

    UEVENT_K -->|"USB_STATE change"| UEVENT
    UEVENT -->|"MSG_UPDATE_STATE"| HANDLER
    HANDLER --> HAL_HANDLER
    HANDLER --> LEGACY_HANDLER
    HAL_HANDLER -->|"setCurrentUsbFunctions()"| GADGET_HAL
    LEGACY_HANDLER -->|"sysfs write"| CONFIGFS_K
    GADGET_HAL -->|"AIDL Binder"| CONFIGFS_K
    CONFIGFS_K --> FFS_K
```

### 39.2.3 双 Handler 策略

`UsbDeviceManager` 在构造时从两个具体的 Handler 实现中选择：

```java
// From UsbDeviceManager constructor
if (mUsbGadgetHal == null) {
    // Initialize the legacy UsbHandler
    mHandler = new UsbHandlerLegacy(FgThread.get().getLooper(),
            mContext, this, alsaManager, permissionManager);
} else {
    // Initialize HAL based UsbHandler
    mHandler = new UsbHandlerHal(FgThread.get().getLooper(),
            mContext, this, alsaManager, permissionManager);
}
```

- **`UsbHandlerHal`**：用于支持 `IUsbGadget` AIDL HAL 的现代设备。通过调用 HAL 的 `setCurrentUsbFunctions()` 请求配置变更。HAL 实现负责处理内核层的 ConfigFS 操作。

- **`UsbHandlerLegacy`**：用于没有小工具 HAL 的旧设备的后备方案。直接写入 sysfs 文件和系统属性来切换 USB 功能。

### 39.2.4 基于消息的状态机

`UsbHandler` 通过 Android 的 `Handler` 消息队列处理 USB 状态迁移。这种方式将所有状态变更串行化到前台线程上，防止竞态条件：

| 消息 ID | 常量 | 触发条件 |
|------------|----------|---------|
| 0 | `MSG_UPDATE_STATE` | 内核报告连接/断开/已配置 |
| 1 | `MSG_ENABLE_ADB` | 开发者选项中 ADB 开关变更 |
| 2 | `MSG_SET_CURRENT_FUNCTIONS` | 应用请求功能变更 |
| 3 | `MSG_SYSTEM_READY` | 系统服务就绪 |
| 4 | `MSG_BOOT_COMPLETED` | 启动完成广播 |
| 5 | `MSG_USER_SWITCHED` | 当前用户切换 |
| 6 | `MSG_UPDATE_USER_RESTRICTIONS` | 用户策略变更 |
| 7 | `MSG_UPDATE_PORT_STATE` | Type-C 端口状态变更 |
| 8 | `MSG_ACCESSORY_MODE_ENTER_TIMEOUT` | 配件协商超时 10 秒 |
| 9 | `MSG_UPDATE_CHARGING_STATE` | 电池充电状态变更 |
| 10 | `MSG_UPDATE_HOST_STATE` | 主机模式设备连接/断开 |
| 11 | `MSG_LOCALE_CHANGED` | 语言变更（通知更新） |
| 12 | `MSG_SET_SCREEN_UNLOCKED_FUNCTIONS` | 解锁屏功能偏好 |
| 13 | `MSG_UPDATE_SCREEN_LOCK` | 锁屏显示/隐藏 |
| 14 | `MSG_SET_CHARGING_FUNCTIONS` | 切换至仅充电模式 |
| 15 | `MSG_SET_FUNCTIONS_TIMEOUT` | 功能切换超时 |
| 16 | `MSG_GET_CURRENT_USB_FUNCTIONS` | 查询当前小工具功能 |
| 17 | `MSG_FUNCTION_SWITCH_TIMEOUT` | 小工具重枚举超时 |
| 18 | `MSG_GADGET_HAL_REGISTERED` | HAL 服务可用 |
| 19 | `MSG_RESET_USB_GADGET` | 重置小工具硬件 |
| 20 | `MSG_ACCESSORY_HANDSHAKE_TIMEOUT` | AOA 握手超时 |
| 21 | `MSG_INCREASE_SENDSTRING_COUNT` | 接收到 AOA 字符串描述符 |
| 22 | `MSG_UPDATE_USB_SPEED` | USB 速率协商完成 |
| 23 | `MSG_UPDATE_HAL_VERSION` | HAL 版本信息更新 |
| 24 | `MSG_USER_UNLOCKED_AFTER_BOOT` | 启动后首次解锁 |

### 39.2.5 USB 状态迁移

内核通过 UEvent 消息报告 USB 状态变更。`UsbUEventObserver` 处理这些消息并将其转换为 Handler 消息：

```mermaid
stateDiagram-v2
    [*] --> DISCONNECTED: Cable unplugged
    DISCONNECTED --> CONNECTED: Cable plugged in
    CONNECTED --> CONFIGURED: Host completes enumeration
    CONFIGURED --> DISCONNECTED: Cable removed
    CONFIGURED --> CONNECTED: Re-enumeration on function switch

    state CONFIGURED {
        [*] --> CHARGING: No data function
        CHARGING --> MTP: User selects MTP
        CHARGING --> PTP: User selects PTP
        CHARGING --> RNDIS: USB tethering enabled
        CHARGING --> MIDI: User selects MIDI
        MTP --> CHARGING: Screen locked
        PTP --> CHARGING: Screen locked
    }
```

`UsbHandler` 中的 `updateState()` 方法将内核状态字符串映射为内部状态：

```java
// From UsbHandler.updateState()
if ("DISCONNECTED".equals(state)) {
    connected = 0; configured = 0;
} else if ("CONNECTED".equals(state)) {
    connected = 1; configured = 0;
} else if ("CONFIGURED".equals(state)) {
    connected = 1; configured = 1;
}
```

### 39.2.6 功能切换

当用户（或系统）请求更改 USB 功能时，状态机执行以下多步流程：

```mermaid
sequenceDiagram
    participant User as User / Settings
    participant UDM as UsbDeviceManager
    participant Handler as UsbHandlerHal
    participant HAL as IUsbGadget HAL
    participant Kernel as Kernel ConfigFS
    participant Host as USB Host (PC)

    User->>UDM: setCurrentFunctions(MTP | ADB)
    UDM->>Handler: MSG_SET_CURRENT_FUNCTIONS
    Handler->>HAL: setCurrentUsbFunctions(bitmap, callback, timeout)
    HAL->>Kernel: Tear down current gadget
    Kernel-->>Host: USB disconnect
    HAL->>Kernel: Configure new functions in ConfigFS
    HAL->>Kernel: Enable UDC
    Kernel-->>Host: USB connect (re-enumerate)
    Host->>Kernel: SET_CONFIGURATION
    Kernel-->>Handler: UEvent: CONFIGURED
    Handler->>Handler: MSG_UPDATE_STATE(connected=1, configured=1)
    Handler->>UDM: Broadcast USB_STATE intent
```

### 39.2.7 消抖与超时

功能切换会导致短暂的 USB 断开连接。状态机采用消抖处理，防止虚假的断开事件干扰功能切换：

```java
// Debounce delays from UsbDeviceManager
private static final int DEVICE_STATE_UPDATE_DELAY_EXT = 3000;  // 3 seconds
private static final int DEVICE_STATE_UPDATE_DELAY = 1000;       // 1 second
private static final int HOST_STATE_UPDATE_DELAY = 1000;         // 1 second
private static final int ACCESSORY_REQUEST_TIMEOUT = 10 * 1000;  // 10 seconds
private static final int ACCESSORY_HANDSHAKE_TIMEOUT = 10 * 1000; // 10 seconds
```

调用 `resetUsbGadget()` 后，通过 `mResetUsbGadgetDisableDebounce` 标志临时禁用消抖，确保小工具重置后的第一次断开连接能立即被处理。

### 39.2.8 锁屏交互

MTP 需要访问用户存储空间，这在屏幕锁定时必须受到保护。`UsbDeviceManager` 与锁屏进行协调：

1. 当屏幕锁定（`onKeyguardStateChanged(true)`）时，Handler 收到 `MSG_UPDATE_SCREEN_LOCK`。
2. 如果 MTP 或 PTP 处于活动状态，Handler 切换到仅充电功能。
3. 用户偏好的功能存储在 `SharedPreferences` 中，键为 `usb-screen-unlocked-config-<userId>`。
4. 当屏幕解锁时，恢复之前存储的功能。

### 39.2.9 接口拒绝列表

出于安全考虑，当设备作为主机时，某些 USB 接口类别始终被禁止应用访问：

```java
// From UsbDeviceManager static initializer
sDenyInterfaces.add(UsbConstants.USB_CLASS_AUDIO);
sDenyInterfaces.add(UsbConstants.USB_CLASS_COMM);
sDenyInterfaces.add(UsbConstants.USB_CLASS_HID);
sDenyInterfaces.add(UsbConstants.USB_CLASS_PRINTER);
sDenyInterfaces.add(UsbConstants.USB_CLASS_MASS_STORAGE);
sDenyInterfaces.add(UsbConstants.USB_CLASS_HUB);
sDenyInterfaces.add(UsbConstants.USB_CLASS_CDC_DATA);
sDenyInterfaces.add(UsbConstants.USB_CLASS_CSCID);
sDenyInterfaces.add(UsbConstants.USB_CLASS_CONTENT_SEC);
sDenyInterfaces.add(UsbConstants.USB_CLASS_VIDEO);
sDenyInterfaces.add(UsbConstants.USB_CLASS_WIRELESS_CONTROLLER);
```

### 39.2.10 MTP 服务绑定

当 MTP 或 PTP 功能变为活动状态时，Handler 绑定到 MTP 服务：

```java
// Constants from UsbHandler
protected static final String MTP_PACKAGE_NAME = "com.android.mtp";
protected static final String MTP_SERVICE_CLASS_NAME = "com.android.mtp.MtpService";
```

`ServiceConnection` 在 MTP 会话期间保持，并在功能从 MTP/PTP 切换出去时解除绑定。此绑定有一个关键目的，而不仅仅是启动服务：它阻止 Activity Manager 冻结 MTP 进程。如果没有绑定，系统可能会冻结 MTP 服务的进程以回收资源，这会破坏正在进行的 USB 传输会话。

绑定生命周期遵循 MTP 功能状态：

```mermaid
stateDiagram-v2
    [*] --> Unbound: MTP not active
    Unbound --> Binding: MTP function enabled
    Binding --> Bound: onServiceConnected
    Bound --> Unbinding: MTP function disabled
    Unbinding --> Unbound: onServiceDisconnected
    Bound --> Bound: Transfer in progress
```

### 39.2.11 MIDI 功能发现

当 MIDI 小工具功能被激活时，`UsbDeviceManager` 必须发现合成的 MIDI 设备的 ALSA 声卡和设备编号。这涉及两种方法：

**现代方法**（基于 sysfs 的识别）：
```java
// Navigate the sysfs hierarchy under the UDC controller
File soundDir = new File("/sys/class/udc/" + controllerName + "/gadget/sound");
File[] cardDirs = FileUtils.listFilesOrEmpty(soundDir,
    (dir, file) -> file.startsWith("card"));
File[] midis = FileUtils.listFilesOrEmpty(cardDirs[0],
    (dir, file) -> file.startsWith("midi"));

// Parse card and device numbers from "midiC<card>D<device>"
Pattern pattern = Pattern.compile("midiC(\\d+)D(\\d+)");
Matcher matcher = pattern.matcher(midis[0].getName());
if (matcher.matches()) {
    mMidiCard = Integer.parseInt(matcher.group(1));
    mMidiDevice = Integer.parseInt(matcher.group(2));
}
```

**传统方法**（ALSA 文件）：
```java
// Read from the legacy sysfs path
Scanner scanner = new Scanner(new File(MIDI_ALSA_PATH));
mMidiCard = scanner.nextInt();
mMidiDevice = scanner.nextInt();
```

发现的声卡/设备对会传递给 `UsbAlsaManager`，用于向 Android MIDI 服务注册外设 MIDI 设备。

### 39.2.12 USB 状态广播

Handler 向所有感兴趣的接收者广播 USB 状态变更：

```java
protected void updateUsbStateBroadcastIfNeeded(long functions) {
    Intent intent = new Intent(UsbManager.ACTION_USB_STATE);
    intent.addFlags(Intent.FLAG_RECEIVER_REPLACE_PENDING
            | Intent.FLAG_RECEIVER_INCLUDE_BACKGROUND
            | Intent.FLAG_RECEIVER_FOREGROUND);
    intent.putExtra(UsbManager.USB_CONNECTED, mConnected);
    intent.putExtra(UsbManager.USB_HOST_CONNECTED, mHostConnected);
    intent.putExtra(UsbManager.USB_CONFIGURED, mConfigured);
    intent.putExtra(UsbManager.USB_DATA_UNLOCKED,
            isUsbTransferAllowed() && isUsbDataTransferActive(mCurrentFunctions));

    // Add active function flags
    long remainingFunctions = functions;
    while (remainingFunctions != 0) {
        intent.putExtra(UsbManager.usbFunctionsToString(
                Long.highestOneBit(remainingFunctions)), true);
        remainingFunctions -= Long.highestOneBit(remainingFunctions);
    }

    // Only broadcast if state actually changed
    if (!isUsbStateChanged(intent)) return;
    sendStickyBroadcast(intent);
}
```

`ACTION_USB_STATE` 广播是粘性的：晚注册的接收者会立即收到最后广播的状态。Intent 中包含每个活动功能的布尔附加信息，允许接收者检查特定的功能状态。

### 39.2.13 用户限制实施

企业管理的设备可以通过 `UserManager.DISALLOW_USB_FILE_TRANSFER` 限制 USB 文件传输：

```java
protected boolean isUsbTransferAllowed() {
    UserManager userManager = (UserManager) mContext.getSystemService(
            Context.USER_SERVICE);
    return !userManager.hasUserRestriction(
            UserManager.DISALLOW_USB_FILE_TRANSFER);
}
```

当此限制生效时：
- MTP 和 PTP 功能被抑制
- USB 通知显示“仅充电”
- 应用无法切换到数据传输功能

### 39.2.14 配件握手追踪

Handler 记录有关 AOA 握手过程的详细时序信息，用于调试和分析：

```java
private long mAccessoryConnectionStartTime = 0L;  // When GET_PROTOCOL received
private int mSendStringCount = 0;                   // Number of SEND_STRING uevents
private boolean mStartAccessory = false;             // Whether START received

// Broadcast handshake details for debugging
private void broadcastUsbAccessoryHandshake() {
    Intent intent = new Intent(UsbManager.ACTION_USB_ACCESSORY_HANDSHAKE)
        .putExtra(UsbManager.EXTRA_ACCESSORY_UEVENT_TIME,
                mAccessoryConnectionStartTime)
        .putExtra(UsbManager.EXTRA_ACCESSORY_STRING_COUNT,
                mSendStringCount)
        .putExtra(UsbManager.EXTRA_ACCESSORY_START,
                mStartAccessory)
        .putExtra(UsbManager.EXTRA_ACCESSORY_HANDSHAKE_END,
                SystemClock.elapsedRealtime());
    sendStickyBroadcast(intent);
}
```

### 39.2.15 RNDIS 网络共享集成

当 RNDIS（USB 网络共享）被激活时：
1. Handler 配置 `RNDIS` 小工具功能。
2. 从 `ro.serialno` 生成一个本地管理的 MAC 地址：

    ```java
    // First byte is 0x02 to signify a locally administered address
    address[0] = 0x02;
    String serial = SystemProperties.get("ro.serialno", "1234567890ABCDEF");
    // XOR the USB serial across the remaining 5 bytes
    for (int i = 0; i < serialLength; i++) {
        address[i % (ETH_ALEN - 1) + 1] ^= (int) serial.charAt(i);
    }
    ```

3. 该地址被写入 `/sys/class/android_usb/android0/f_rndis/ethaddr`。
4. 网络共享服务接管生成的 `rndis0` 网络接口的 IP 配置。

---
## 39.3 USB HAL：IUsb 与 IUsbGadget

### 39.3.1 HAL 架构概览

Android 的 USB HAL 分为两个独立的 AIDL 接口，分别管理 USB 硬件的不同方面：

```mermaid
graph TD
    subgraph "Framework (system_server)"
        UPM["UsbPortManager"]
        UDM2["UsbDeviceManager"]
    end

    subgraph "IUsb HAL"
        IUSB2["IUsb.aidl"]
        IUSB_CB["IUsbCallback.aidl"]
        PS["PortStatus.aidl"]
    end

    subgraph "IUsbGadget HAL"
        IUSBG2["IUsbGadget.aidl"]
        IUSBG_CB["IUsbGadgetCallback.aidl"]
        GF["GadgetFunction.aidl"]
        USPD["UsbSpeed.aidl"]
    end

    subgraph "Kernel"
        TYPEC2["Type-C Controller Driver"]
        GADGET2["USB Gadget ConfigFS"]
    end

    UPM -->|"Binder"| IUSB2
    IUSB2 -->|"callback"| IUSB_CB
    IUSB_CB --> UPM
    IUSB2 --> TYPEC2

    UDM2 -->|"Binder"| IUSBG2
    IUSBG2 -->|"callback"| IUSBG_CB
    IUSBG_CB --> UDM2
    IUSBG2 --> GADGET2
```

### 39.3.2 IUsb AIDL 接口

源码：`hardware/interfaces/usb/aidl/android/hardware/usb/IUsb.aidl`

`IUsb` 接口用于管理 USB Type-C 端口硬件。它被标记为 `@VintfStability`（VINTF 稳定）并声明为 `oneway`（异步）：

```
@VintfStability
oneway interface IUsb {
    void enableContaminantPresenceDetection(in String portName,
            in boolean enable, long transactionId);
    void enableUsbData(in String portName, boolean enable, long transactionId);
    void enableUsbDataWhileDocked(in String portName, long transactionId);
    void queryPortStatus(long transactionId);
    void setCallback(in IUsbCallback callback);
    void switchRole(in String portName, in PortRole role, long transactionId);
    void limitPowerTransfer(in String portName, boolean limit, long transactionId);
    void resetUsbPort(in String portName, long transactionId);
    void queryStaticPortInformation(long transactionId);
}
```

关键操作：

| 方法 | 用途 |
|------|------|
| `queryPortStatus()` | 获取所有 Type-C 端口的当前状态 |
| `queryStaticPortInformation()` | 获取运行时永不变化的每个端口固定能力 |
| `switchRole()` | 触发 DR_SWAP 或 PR_SWAP 进行角色切换 |
| `enableUsbData()` | 启用/禁用 USB 数据信号 |
| `enableContaminantPresenceDetection()` | 湿气/碎屑检测 |
| `setCallback()` | 注册异步通知 |
| `limitPowerTransfer()` | 控制功率传输 |
| `resetUsbPort()` | 复位行为异常的端口 |

### 39.3.3 PortStatus：全面的端口状态

源码：`hardware/interfaces/usb/aidl/android/hardware/usb/PortStatus.aidl`

`PortStatus` 可打包数据（parcelable）传达 USB Type-C 端口的完整状态：

```
@VintfStability
parcelable PortStatus {
    String portName;
    PortDataRole currentDataRole;      // HOST or DEVICE
    PortPowerRole currentPowerRole;    // SOURCE or SINK
    PortMode currentMode;              // UFP, DFP, AUDIO_ACCESSORY, DEBUG_ACCESSORY
    boolean canChangeMode;
    boolean canChangeDataRole;         // PD DR_SWAP supported
    boolean canChangePowerRole;        // PD PR_SWAP supported
    PortMode[] supportedModes;
    ContaminantProtectionMode[] supportedContaminantProtectionModes;
    boolean supportsEnableContaminantPresenceProtection;
    ContaminantProtectionStatus contaminantProtectionStatus;
    ContaminantDetectionStatus contaminantDetectionStatus;
    UsbDataStatus[] usbDataStatus;
    boolean powerTransferLimited;
    PowerBrickStatus powerBrickStatus;
    boolean supportsComplianceWarnings;
    ComplianceWarning[] complianceWarnings;
    PlugOrientation plugOrientation;   // Cable orientation (CC1 vs CC2)
    AltModeData[] supportedAltModes;   // DisplayPort Alt Mode, etc.
}
```

### 39.3.4 IUsbGadget AIDL 接口

源码：`hardware/interfaces/usb/gadget/aidl/android/hardware/usb/gadget/IUsbGadget.aidl`

`IUsbGadget` 接口用于控制 USB gadget（设备模式）的配置：

```
@VintfStability
oneway interface IUsbGadget {
    void setCurrentUsbFunctions(in long functions,
            in IUsbGadgetCallback callback,
            in long timeoutMs, long transactionId);
    void getCurrentUsbFunctions(in IUsbGadgetCallback callback,
            long transactionId);
    void getUsbSpeed(in IUsbGadgetCallback callback, long transactionId);
    void reset(in IUsbGadgetCallback callback, long transactionId);
}
```

### 39.3.5 GadgetFunction 位掩码

源码：`hardware/interfaces/usb/gadget/aidl/android/hardware/usb/gadget/GadgetFunction.aidl`

功能以位掩码形式组合：

| 常量 | 值 | 描述 |
|------|-----|------|
| `NONE` | `0` | 无功能（关闭 gadget） |
| `ADB` | `1` | Android 调试桥 |
| `ACCESSORY` | `1 << 1` | Android 开放配件 |
| `MTP` | `1 << 2` | 媒体传输协议 |
| `MIDI` | `1 << 3` | USB MIDI 设备 |
| `PTP` | `1 << 4` | 图片传输协议 |
| `RNDIS` | `1 << 5` | USB 网络共享（RNDIS） |
| `AUDIO_SOURCE` | `1 << 6` | AOAv2 音频源 |
| `UVC` | `1 << 7` | USB 视频类 |
| `NCM` | `1 << 10` | 网络控制模型 |

多个功能可复合。例如，`MTP | ADB` = `5`（二进制 `0b00000101`）同时配置 MTP 和 ADB。

### 39.3.6 HAL 版本演进

USB HAL 经历了多个 HIDL 和 AIDL 版本：

```mermaid
timeline
    title USB HAL Version History
    section HIDL Era
        1.0 : Basic port status and role switching
        1.1 : Extended port status
        1.2 : Contaminant detection, USB speed
        1.3 : Compliance warnings
    section AIDL Era
        AIDL v1 : Migration to AIDL, all HIDL features
        AIDL v2 : Power brick, DisplayPort Alt Mode
        AIDL v3 : Plug orientation, compliance enhancements
```

源码目录：

- HIDL：`hardware/interfaces/usb/1.0/`、`1.1/`、`1.2/`、`1.3/`
- AIDL：`hardware/interfaces/usb/aidl/`
- Gadget HIDL：`hardware/interfaces/usb/gadget/1.0/`、`1.1/`、`1.2/`
- Gadget AIDL：`hardware/interfaces/usb/gadget/aidl/`

### 39.3.7 默认 HAL 实现

源码：`hardware/interfaces/usb/aidl/default/`

默认 HAL 实现提供了一个参考实现，厂商可将其作为起点。它通常通过以下方式与内核交互：

1. **Sysfs 文件**位于 `/sys/class/typec/`，用于端口状态
2. **ConfigFS** 位于 `/config/usb_gadget/`，用于 gadget 功能配置
3. **内核 UEvent** 用于异步状态通知
4. **Debugfs** 用于测试和开发

### 39.3.8 UsbPortManager 与 HAL 的交互

`UsbPortManager`（源码：`frameworks/base/services/usb/java/com/android/server/usb/UsbPortManager.java`）是框架侧使用 `IUsb` HAL 的消费者：

```java
// From UsbPortManager constructor
public UsbPortManager(Context context) {
    mContext = context;
    mUsbPortHal = UsbPortHalInstance.getInstance(this, null);
}

public void systemReady() {
    mSystemReady = true;
    if (mUsbPortHal != null) {
        mUsbPortHal.systemReady();
        mUsbPortHal.queryPortStatus(++mTransactionId);
    }
}
```

端口角色组合以位掩码形式跟踪：

```java
// Role combinations from UsbPortManager
private static final int COMBO_SOURCE_HOST =
        UsbPort.combineRolesAsBit(POWER_ROLE_SOURCE, DATA_ROLE_HOST);
private static final int COMBO_SOURCE_DEVICE =
        UsbPort.combineRolesAsBit(POWER_ROLE_SOURCE, DATA_ROLE_DEVICE);
private static final int COMBO_SINK_HOST =
        UsbPort.combineRolesAsBit(POWER_ROLE_SINK, DATA_ROLE_HOST);
private static final int COMBO_SINK_DEVICE =
        UsbPort.combineRolesAsBit(POWER_ROLE_SINK, DATA_ROLE_DEVICE);
```

### 39.3.9 命令行 USB 诊断工具：usb_info_tools

`system/usb_info_tools/` 项目提供了两个小巧的 Rust 诊断二进制文件。
`typec_connector_class`（`system/usb_info_tools/typec_connector_class_helper/`）遍历内核中 `/sys/class/typec` 下的 USB Type-C 连接器类，并打印每个端口的数据/电源角色及 PD 状态，这在将 `UsbPortManager` 报告的内容与 HAL 读取的原始 sysfs 进行关联时非常有用。
`dumpsys_to_lsusb`（`system/usb_info_tools/dumpsys_to_lsusb/`）解析 `dumpsys usb` 输出，并以 `lsusb` 风格的详细视图和树视图呈现。关于这些工具在更广泛的设备端调试工作流中的位置，请参见第 58 章。

---
## 39.4 ADB 架构

### 39.4.1 概述

Android 调试桥（Android Debug Bridge，ADB）是与 Android 设备通信的主要开发者工具。它支持 shell 访问、文件传输、应用安装、日志收集、端口转发以及数十种其他调试和开发操作。ADB 是一个 Mainline 模块，这意味着它可以通过 Google Play 系统更新独立于完整的平台 OTA 进行更新。

ADB 采用客户端-服务器架构，包含三个组件：

```mermaid
graph LR
    subgraph "Developer Machine"
        CLIENT["adb client<br/>(CLI tool)"]
        SERVER["adb server<br/>(background daemon)"]
    end

    subgraph "Android Device"
        ADBD["adbd<br/>(device daemon)"]
    end

    CLIENT -->|"TCP localhost:5037"| SERVER
    SERVER -->|"USB or TCP/WiFi"| ADBD
```

源代码：`packages/modules/adb/`

### 39.4.2 三组件架构

**1. ADB 客户端 (`adb`)**：开发者调用的命令行工具。它通过 TCP（默认端口 5037）连接到本地 ADB 服务器。如果没有服务器在运行，客户端会启动一个。

源代码：`packages/modules/adb/client/main.cpp`

**2. ADB 服务器**：开发者机器上的后台进程，管理到所有设备的连接。它负责：

- 通过 USB 扫描和 mDNS 发现设备
- 复用来自多个 `adb` 客户端的连接
- 处理设备身份验证
- 将命令路由到相应设备

**3. ADB 守护进程 (`adbd`)**：在 Android 设备上运行。它负责：

- 监听 USB（FunctionFS）和/或 TCP 连接
- 使用 RSA 密钥对进行连接认证
- 生成 shell 进程、处理文件传输、管理端口转发
- 在正式版本中以降低的权限（UID `shell`）运行

源代码：`packages/modules/adb/daemon/main.cpp`

### 39.4.3 ADB 协议

ADB 协议是一种基于消息的简单协议，包含六种核心消息类型，定义在 `packages/modules/adb/adb.h` 中：

```c
#define A_SYNC 0x434e5953  // 'SYNC' - synchronization
#define A_CNXN 0x4e584e43  // 'CNXN' - connection
#define A_OPEN 0x4e45504f  // 'OPEN' - open stream
#define A_OKAY 0x59414b4f  // 'OKAY' - stream ready
#define A_CLSE 0x45534c43  // 'CLSE' - close stream
#define A_WRTE 0x45545257  // 'WRTE' - write data
#define A_AUTH 0x48545541  // 'AUTH' - authentication
#define A_STLS 0x534C5453  // 'STLS' - start TLS
```

每条消息有一个固定的 24 字节头部：

```c
// From types.h
struct amessage {
    uint32_t command;     // command identifier constant
    uint32_t arg0;        // first argument
    uint32_t arg1;        // second argument
    uint32_t data_length; // length of payload (0 is allowed)
    uint32_t data_check;  // checksum of data payload
    uint32_t magic;       // command ^ 0xffffffff
};
```

### 39.4.4 连接建立

```mermaid
sequenceDiagram
    participant Server as ADB Server
    participant Daemon as adbd (device)

    Note over Server,Daemon: USB or TCP connection established

    Server->>Daemon: A_CNXN (version, max_payload, "host::features=...")

    alt Authentication Required
        Daemon->>Server: A_AUTH (TOKEN, random_token)
        Server->>Daemon: A_AUTH (SIGNATURE, signed_token)
        alt Signature Valid
            Daemon->>Server: A_CNXN (version, max_payload, "device::features=...")
        else Key Not Known
            Daemon->>Server: A_AUTH (TOKEN, new_random_token)
            Server->>Daemon: A_AUTH (RSAPUBLICKEY, public_key)
            Note over Daemon: User prompt: "Allow USB debugging?"
            Daemon->>Server: A_CNXN (version, max_payload, "device::features=...")
        end
    else Authentication Not Required (eng build)
        Daemon->>Server: A_CNXN (version, max_payload, "device::features=...")
    end
```

协议版本经历了演进：
```c
#define A_VERSION_MIN 0x01000000       // original
#define A_VERSION_SKIP_CHECKSUM 0x01000001  // skip checksum (Dec 2017)
#define A_VERSION 0x01000001           // current
```

### 39.4.5 传输类型

ADB 支持多种传输类型，定义在 `packages/modules/adb/adb.h` 中：

```c
enum TransportType {
    kTransportUsb,    // Physical USB connection
    kTransportLocal,  // TCP/IP connection (emulator or network)
    kTransportAny,    // Any available transport
    kTransportHost,   // Service in the ADB server itself
};
```

**连接状态** 跟踪每个传输的生命周期：

```c
enum ConnectionState {
    kCsConnecting = 0,  // Haven't received a response yet
    kCsAuthorizing,     // Authorizing with keys from ADB_VENDOR_KEYS
    kCsUnauthorized,    // Fell back to user prompt
    kCsNoPerm,          // Insufficient permissions
    kCsDetached,        // USB device detached from server
    kCsOffline,         // Peer detected but no comm started
    kCsBootloader,      // fastboot OS
    kCsDevice,          // Android OS (adbd)
    kCsHost,            // What device sees from its end
    kCsRecovery,        // Recovery mode (adbd)
    kCsSideload,        // Sideload mode (minadbd)
    kCsRescue,          // Rescue mode (minadbd)
};
```

### 39.4.6 `atransport` 类

源代码：`packages/modules/adb/transport.h`

`atransport` 类是与远程设备连接的核心抽象：

```mermaid
classDiagram
    class atransport {
        +TransportId id
        +TransportType type
        +string serial
        +string product
        +string model
        +string device
        +bool use_tls
        +FeatureSet features
        +ConnectionState GetConnectionState()
        +void SetConnection(Connection)
        +int Write(apacket*)
        +void Reset()
        +void Kick()
    }

    class Connection {
        <<abstract>>
        +bool Write(unique_ptr~apacket~)
        +bool Start()
        +void Stop()
        +bool DoTlsHandshake(RSA*)
        +void Reset()
    }

    class BlockingConnection {
        <<abstract>>
        +bool Read(apacket*)
        +bool Write(apacket*)
        +void Close()
        +void Reset()
    }

    class FdConnection {
        -unique_fd fd_
        -TlsConnection tls_
    }

    class BlockingConnectionAdapter {
        -BlockingConnection underlying_
        -thread read_thread_
        -thread write_thread_
        -deque write_queue_
    }

    atransport --> Connection
    Connection <|-- BlockingConnectionAdapter
    BlockingConnectionAdapter --> BlockingConnection
    BlockingConnection <|-- FdConnection
```

### 39.4.7 USB 传输（设备端）

源代码：`packages/modules/adb/daemon/usb.cpp`

在设备上，`adbd` 通过 Linux FunctionFS 使用 USB 进行通信：

```c
// USB FunctionFS endpoints
#define USB_FFS_ADB_PATH "/dev/usb-ffs/adb/"
#define USB_FFS_ADB_EP0  USB_FFS_ADB_PATH "ep0"   // Control endpoint
#define USB_FFS_ADB_OUT  USB_FFS_ADB_PATH "ep1"    // OUT (host to device)
#define USB_FFS_ADB_IN   USB_FFS_ADB_PATH "ep2"    // IN (device to host)
```

USB 传输使用异步 I/O（Linux AIO）以提升性能：

```c
static constexpr size_t kUsbReadQueueDepth = 8;
static constexpr size_t kUsbReadSize = 16384;     // 16KB per read
static constexpr size_t kUsbWriteQueueDepth = 8;
static constexpr size_t kUsbWriteSize = 16384;    // 16KB per write
```

存在 16KB 的限制是因为并非所有 USB 控制器都支持更大的操作。每次提交的操作都会分配该大小的内核缓冲区，因此队列深度保持较浅（8 个条目），以在保持足够深度以饱和 USB 栈的同时最小化内存使用。

FunctionFS 事件驱动 USB 传输状态机：

```c
// FunctionFS event types handled by adbd
FUNCTIONFS_BIND      // Function bound to UDC
FUNCTIONFS_UNBIND    // Function unbound from UDC
FUNCTIONFS_ENABLE    // Host configured the gadget
FUNCTIONFS_DISABLE   // Host deconfigured the gadget
FUNCTIONFS_SETUP     // Control request from host
FUNCTIONFS_SUSPEND   // USB suspend signaled
FUNCTIONFS_RESUME    // USB resume signaled
```

I/O 子系统使用模板化的 `IoBlock` 结构来管理异步操作：

```cpp
template <class Payload>
struct IoBlock {
    bool pending = false;
    struct iocb control = {};
    Payload payload;
    TransferId id() const { return TransferId::from_value(control.aio_data); }
};

using IoReadBlock = IoBlock<Block>;
using IoWriteBlock = IoBlock<std::shared_ptr<Block>>;
```

ADB 在 USB 总线上使用特定的类/子类代码标识自己，主机端的 ADB 服务器通过这些代码发现支持 ADB 的设备：
```c
#define ADB_CLASS     0xff   // Vendor-specific class
#define ADB_SUBCLASS  0x42   // ADB subclass
#define ADB_PROTOCOL  0x1    // ADB protocol

// USB Debug Bridge Class (USB 3.x)
#define ADB_DBC_CLASS     0xDC  // Debug Device Class
#define ADB_DBC_SUBCLASS  0x2   // Debug subclass
```

### 39.4.7.1 USB 传输（主机端）

源代码：`packages/modules/adb/client/usb_linux.cpp`、`packages/modules/adb/client/usb_libusb.cpp`

在主机上，ADB 服务器通过以下两种方式之一发现并与设备通信：

1. **直接 USB I/O** (`usb_linux.cpp`)：扫描 `/dev/bus/usb/` 并使用 `usbdevfs` ioctl 进行直接设备通信。这是传统方法。
2. **libusb** (`usb_libusb.cpp`)：使用 libusb 库实现可移植的 USB 访问。提供热插拔通知支持。

主机 USB 传输会扫描与 ADB 类/子类/协议标识符匹配的 USB 接口，然后声明该接口并打开批量端点进行数据传输。

```mermaid
graph TD
    subgraph "ADB Server USB Discovery"
        SCAN["Scan /dev/bus/usb/ or libusb hotplug"]
        PARSE["Parse USB descriptors"]
        MATCH["Match ADB class/subclass/protocol"]
        CLAIM["Claim USB interface"]
        OPEN["Open bulk endpoints"]
        TRANSPORT["Create atransport"]
    end

    SCAN --> PARSE
    PARSE --> MATCH
    MATCH --> CLAIM
    CLAIM --> OPEN
    OPEN --> TRANSPORT
```

### 39.4.8 认证

源代码：`packages/modules/adb/daemon/auth.cpp`

ADB 认证使用 RSA-2048 密钥对：

1. 服务器生成一个 20 字节的随机令牌。
2. 守护进程将令牌发送给服务器。
3. 服务器使用其私钥对令牌进行签名。
4. 守护进程根据已知的公钥验证签名。
5. 如果验证失败，守护进程会提示用户接受该密钥。

```mermaid
sequenceDiagram
    participant Server as ADB Server
    participant Daemon as adbd
    participant UI as Framework (Settings)

    Daemon->>Server: A_AUTH(TOKEN, 20-byte random)
    Server->>Daemon: A_AUTH(SIGNATURE, RSA-signed token)

    alt Key in authorized_keys
        Daemon->>Server: A_CNXN (success)
    else Unknown key
        Daemon->>Server: A_AUTH(TOKEN, new random)
        Server->>Daemon: A_AUTH(RSAPUBLICKEY, public key)
        Daemon->>UI: Show authorization dialog
        UI-->>Daemon: User approves
        Note over Daemon: Save key to /data/misc/adb/adb_keys
        Daemon->>Server: A_CNXN (success)
    end
```

认证上下文通过 `adbd_auth` 进行管理：
```c
static AdbdAuthContext* auth_ctx;
static RSA* rsa_pkey = nullptr;
bool auth_required = true;  // Set to false on eng builds
```

### 39.4.9 adbd 权限管理

源代码：`packages/modules/adb/daemon/main.cpp`

在正式版本中，`adbd` 使用 `minijail` 降低权限：

```c
// Groups added for various functionality
gid_t groups[] = {
    AID_ADB,          // USB driver access
    AID_LOG,          // System logs (logcat)
    AID_INPUT,        // Input diagnostics (getevent)
    AID_INET,         // Network diagnostics (ping)
    AID_NET_BT,       // Bluetooth diagnostics
    AID_NET_BT_ADMIN, // Bluetooth admin
    AID_SDCARD_R,     // SD card read
    AID_SDCARD_RW,    // SD card write
    AID_NET_BW_STATS, // Network bandwidth stats
    AID_READPROC,     // /proc cross-UID reading
    AID_UHID,         // HID command support
    AID_EXT_DATA_RW,  // External data access
    AID_EXT_OBB_RW,   // OBB file access
    AID_READTRACEFS,  // Trace filesystem
};
```

是否降低权限取决于构建类型：
```c
// ro.debuggable: 1 on eng and userdebug builds
// ro.secure: 1 on userdebug and user builds
// service.adb.root: set by "adb root" command
bool drop = ro_secure;
if (ro_debuggable && adb_root) drop = false;
if (adb_unroot) drop = true;
```

### 39.4.10 功能协商

ADB 对等端在连接握手期间通过连接横幅交换功能集。`transport.h` 中定义的关键功能：

| 功能 | 描述 |
|------|------|
| `shell_v2` | Shell 协议版本 2（多路复用 stdin/stdout/stderr） |
| `cmd` | `cmd` 命令可用 |
| `stat_v2` | 扩展 stat 信息 |
| `ls_v2` | 扩展目录列表 |
| `push_sync` | `push --sync` 支持 |
| `apex` | APK/APEX 安装 |
| `abb` | Android Binder Bridge（交互式） |
| `abb_exec` | Android Binder Bridge（原始管道） |
| `sendrecv_v2` | 文件同步 v2 协议 |
| `sendrecv_v2_brotli` | 同步 v2 的 Brotli 压缩 |
| `sendrecv_v2_lz4` | 同步 v2 的 LZ4 压缩 |
| `sendrecv_v2_zstd` | 同步 v2 的 Zstd 压缩 |
| `sendrecv_v2_dry_run_send` | 试运行发送模式 |
| `delayed_ack` | 延迟确认以提高吞吐量 |
| `dev-raw` | 原始设备访问服务 |

### 39.4.11 WiFi ADB

从 Android 11 开始，ADB 支持通过 Wi-Fi 进行无线连接。`adbd` 守护进程监听 TCP 端口 5555（或配置的端口），并使用 mDNS 进行服务发现：

```c
// From daemon/main.cpp
if (access(USB_FFS_ADB_EP0, F_OK) == 0) {
    usb_init();  // Listen on USB
    is_usb = true;
}

// Also listen on TCP if configured
std::string prop_port = android::base::GetProperty("service.adb.tcp.port", "");
if (sscanf(prop_port.c_str(), "%d", &port) == 1 && port > 0) {
    addrs.push_back(android::base::StringPrintf("tcp:%d", port));
    addrs.push_back(android::base::StringPrintf("vsock:%d", port));
    setup_adb(addrs);
}
```

WiFi ADB 使用 TLS 进行加密通信，配对通过二维码或 6 位配对码处理。

---
## 39.5 ADB 命令深度解析

### 39.5.1 命令架构

ADB 命令遵循一致的模式：客户端向服务器发送一条服务请求字符串，服务器要么在本地处理该请求，要么将其转发给设备守护进程。守护进程将服务字符串映射到对应的处理程序。

```mermaid
graph TD
    subgraph "adb client"
        CLI["adb shell ls"]
    end

    subgraph "adb server (host)"
        PARSE["Parse command"]
        ROUTE["Route to transport"]
    end

    subgraph "adbd (device)"
        SVC["Service dispatcher"]
        SHELL["shell service"]
        SYNC["sync service"]
        JDWP["jdwp service"]
        ABB["abb service"]
        FWD["forward service"]
    end

    CLI -->|"host:transport:serial"| PARSE
    PARSE -->|"shell:ls"| ROUTE
    ROUTE -->|"A_OPEN shell:ls"| SVC
    SVC --> SHELL
    SVC --> SYNC
    SVC --> JDWP
    SVC --> ABB
    SVC --> FWD
```

### 39.5.2 Shell 命令（`adb shell`）

来源：`packages/modules/adb/daemon/shell_service.cpp`

Shell 服务采用 Shell 协议 v2，该协议将标准输入（stdin）、标准输出（stdout）、标准错误（stderr）以及退出状态复用在单一数据流上：

```c
// From shell_protocol.h
enum Id : uint8_t {
    kIdStdin = 0,           // Input to shell
    kIdStdout = 1,          // Standard output
    kIdStderr = 2,          // Standard error
    kIdExit = 3,            // Exit status
    kIdCloseStdin = 4,      // Close stdin
    kIdWindowSizeChange = 5, // Terminal resize
    kIdInvalid = 255,
};
```

每个 Shell 协议数据包都有一个 5 字节的头部（1 字节 ID + 4 字节长度）：

```
+--------+--------+--------+--------+--------+--------...--------+
|   ID   |       Length (32-bit LE)          |     Payload       |
+--------+--------+--------+--------+--------+--------...--------+
```

Shell v2 支持：

- 独立的 stdout/stderr 流
- 正确的退出码传播
- 用于交互式 shell 的 PTY 分配
- 窗口大小变化通知

**交互式 Shell 与命令执行：**

运行 `adb shell`（不带参数）时，会生成一个基于 PTY 的交互式 shell。在生产构建中，shell 进程以 `shell` 用户（UID 2000）身份运行；在可调试构建中，如果已执行 `adb root`，则以 `root` 身份运行。

运行 `adb shell <command>` 时，命令在子进程中执行，并捕获其 stdin/stdout/stderr。Shell 协议确保输出流的干净分离：

```mermaid
graph LR
    subgraph "Host Side"
        STDIN["stdin (terminal)"]
        STDOUT["stdout"]
        STDERR["stderr"]
    end

    subgraph "Shell Protocol"
        MUX["Multiplexer"]
    end

    subgraph "Device Side"
        SH_IN["stdin"]
        SH_OUT["stdout"]
        SH_ERR["stderr"]
        EXIT["exit code"]
    end

    STDIN -->|"kIdStdin"| MUX
    MUX -->|"kIdStdout"| STDOUT
    MUX -->|"kIdStderr"| STDERR
    MUX -->|"kIdExit"| STDOUT

    MUX <--> SH_IN
    MUX <--> SH_OUT
    MUX <--> SH_ERR
    MUX <--> EXIT
```

**窗口大小传播：**

在交互式 shell 会话期间，当终端窗口大小发生变化时，客户端会发送一个 `kIdWindowSizeChange` 数据包，其中包含以 ASCII 字符串表示的新尺寸。守护进程会更新 PTY 的 `winsize` 结构，导致 shell 进程收到 `SIGWINCH` 信号。

### 39.5.3 文件传输（`adb push` / `adb pull`）

来源：`packages/modules/adb/client/file_sync_client.cpp`、`packages/modules/adb/daemon/file_sync_service.cpp`

文件传输使用同步协议，该协议定义在 `packages/modules/adb/file_sync_protocol.h` 中：

```c
// Sync protocol message IDs
#define ID_LSTAT_V1 MKID('S', 'T', 'A', 'T')
#define ID_STAT_V2  MKID('S', 'T', 'A', '2')
#define ID_LIST_V1  MKID('L', 'I', 'S', 'T')
#define ID_LIST_V2  MKID('L', 'I', 'S', '2')
#define ID_SEND_V1  MKID('S', 'E', 'N', 'D')
#define ID_SEND_V2  MKID('S', 'N', 'D', '2')
#define ID_RECV_V1  MKID('R', 'E', 'C', 'V')
#define ID_RECV_V2  MKID('R', 'C', 'V', '2')
#define ID_DONE     MKID('D', 'O', 'N', 'E')
#define ID_DATA     MKID('D', 'A', 'T', 'A')
#define ID_OKAY     MKID('O', 'K', 'A', 'Y')
#define ID_FAIL     MKID('F', 'A', 'I', 'L')
#define ID_QUIT     MKID('Q', 'U', 'I', 'T')
```

**推送操作流程：**

```mermaid
sequenceDiagram
    participant Client as adb push
    participant Daemon as adbd sync service

    Client->>Daemon: OPEN "sync:"
    Daemon->>Client: OKAY
    Client->>Daemon: SEND_V2 (path, mode, flags)
    loop For each chunk
        Client->>Daemon: DATA (up to 64KB)
    end
    Client->>Daemon: DONE (mtime)
    Daemon->>Client: OKAY
    Client->>Daemon: QUIT
```

**Sync v2 特性：**

- **压缩**：支持 Brotli、LZ4 和 Zstd 压缩
- **试运行模式**：测试推送而不实际写入文件
- **扩展 stat**：完整的 `struct stat` 信息（设备、inode、uid、gid、atime、mtime、ctime）

`sync_data` 结构将数据块限制在 64KB：
```c
#define SYNC_DATA_MAX (64 * 1024)

struct __attribute__((packed)) sync_data {
    uint32_t id;
    uint32_t size;
};  // followed by `size` bytes of data.
```

### 39.5.4 包安装（`adb install`）

来源：`packages/modules/adb/client/adb_install.cpp`

`adb install` 执行以下步骤：

1. 将 APK 推送到设备上的临时位置
2. 调用 `pm install` 或使用流式安装协议
3. 清理临时文件

对于**流式安装**（现代设备默认）：

1. 打开一个 `exec:cmd package` 服务
2. 将 APK 直接流式传输到包管理器
3. 设备存储上不需要中间文件

**增量安装**（`adb install --incremental`）采用更为复杂的方法，仅按需传输 APK 的所需块，大幅减少大型应用的安装时间。

### 39.5.5 日志收集（`adb logcat`）

`adb logcat` 在设备上打开一个 `shell:logcat` 服务。输出通过 Shell 协议实时流式传回。设备上的 logcat 二进制程序通过 `/dev/log/` 或 logd 套接字从内核日志缓冲区读取数据。

### 39.5.6 端口转发（`adb forward` / `adb reverse`）

来源：`packages/modules/adb/adb.h`、`packages/modules/adb/adb_listeners.cpp`

**正向转发**（`adb forward tcp:8080 tcp:8080`）：在主机上创建一个监听器，将连接隧道到设备。

**反向转发**（`adb reverse tcp:8080 tcp:8080`）：在设备上创建一个监听器，将连接隧道到主机。

```mermaid
graph LR
    subgraph "Host"
        HA["Host App<br/>localhost:8080"]
        HS["ADB Server"]
    end

    subgraph "Device"
        DA["Device App<br/>localhost:8080"]
        DD["adbd"]
    end

    HA -->|"adb forward"| HS
    HS -->|"USB/TCP"| DD
    DD --> DA

    DA -->|"adb reverse"| DD
    DD -->|"USB/TCP"| HS
    HS --> HA
```

正向和反向转发配置在每个传输（transport）的 `atransport` 结构中的 `reverse_forwards_` 映射中跟踪：
```cpp
// Track remote addresses against local addresses
std::unordered_map<std::string, std::string> reverse_forwards_;
```

### 39.5.7 ABB：Android Binder 桥

来源：`packages/modules/adb/daemon/abb.cpp`、`packages/modules/adb/daemon/abb_service.cpp`

ABB 提供了一条从 `adb` 命令到系统服务的直接 Binder IPC 路径，绕过了 Shell。当该功能受支持时，像 `adb shell cmd package list packages` 这样的命令内部会使用 ABB：

```
adb shell cmd <service> <arguments>
     |
     v
  abb_exec:<service> <arguments>
     |
     v
  ServiceManager.getService(<service>)
     |
     v
  Direct Binder call
```

这比启动一个 shell 进程并调用 `cmd` 二进制程序快得多。

### 39.5.8 JDWP 服务

来源：`packages/modules/adb/daemon/jdwp_service.cpp`

JDWP（Java 调试线协议）服务支持 Java 调试器的连接。当一个可调试的应用启动时，其运行时会在 `adbd` 的 JDWP 服务中注册。`adb jdwp` 命令列出所有具有活跃 JDWP 连接的 PID，而 `adb forward tcp:PORT jdwp:PID` 则为调试器连接创建一个隧道。

---
## 39.6 MTP：媒体传输协议（Media Transfer Protocol）

### 39.6.1 概述

MTP（Media Transfer Protocol，媒体传输协议）是在 Android 设备和计算机之间传输媒体文件的标准协议。与 USB 大容量存储（USB Mass Storage，它暴露原始块设备）不同，MTP 提供对象级文件访问，使设备能够保持文件系统控制权，并同时向主机和本地应用程序提供文件服务。

```mermaid
graph TD
    subgraph "Host Computer"
        MTP_HOST["MTP Initiator<br/>(Windows Explorer, Android File Transfer)"]
    end

    subgraph "Android Device"
        subgraph "Java Layer"
            MTP_SVC["MtpService<br/>(packages/services/Mtp/)"]
            MTP_DB["MtpDatabase<br/>(MediaStore bridge)"]
        end

        subgraph "Native Layer"
            MTP_SERVER["MtpServer<br/>(frameworks/av/media/mtp/)"]
            MTP_FFS["MtpFfsHandle<br/>(FunctionFS I/O)"]
        end

        subgraph "Kernel"
            FFS["FunctionFS<br/>(MTP gadget function)"]
            USB_GADGET["USB Gadget Composite"]
        end
    end

    MTP_HOST <-->|"USB bulk transfers"| USB_GADGET
    USB_GADGET <--> FFS
    FFS <--> MTP_FFS
    MTP_FFS <--> MTP_SERVER
    MTP_SERVER <-->|"JNI"| MTP_DB
    MTP_DB <--> MTP_SVC
```

### 39.6.2 MTP 架构

MTP 的实现跨越三层：

**原生 MTP 库**（`frameworks/av/media/mtp/`）：

- `MtpServer.cpp/h`：MTP 协议主引擎
- `MtpFfsHandle.cpp/h`：FunctionFS 传输（现代）
- `MtpFfsCompatHandle.cpp/h`：兼容性 FunctionFS 传输
- `MtpDevHandle.cpp/h`：遗留的 `/dev/mtp_usb` 传输
- `MtpDataPacket.cpp/h`：数据容器序列化
- `MtpRequestPacket.cpp/h`：命令容器解析
- `MtpResponsePacket.cpp/h`：响应容器构建
- `MtpEventPacket.cpp/h`：事件通知数据包
- `MtpStorage.cpp/h`：存储抽象（映射到文件系统路径）
- `MtpObjectInfo.cpp/h`：对象元数据
- `MtpProperty.cpp/h`：MTP 属性描述符

**MTP 服务**（`packages/services/Mtp/`）：

- `MtpService.java`：管理 MTP 服务器生命周期的 Android 服务
- `MtpDatabase.java`：连接 MTP 操作和 MediaStore 的桥梁
- `MtpDocumentsProvider.java`：存储访问框架（Storage Access Framework）集成
- `MtpReceiver.java`：用于 USB 状态变化的广播接收器
- `MtpManager.java`：主机端 MTP 设备管理

**框架集成**（`frameworks/base/`）：

- `UsbDeviceManager` 在 MTP 功能激活时绑定到 `MtpService`
- `MediaProvider` 向 `MtpDatabase` 提供文件元数据

### 39.6.3 MTP 服务器初始化与运行循环

来源：`frameworks/av/media/mtp/MtpServer.cpp`

`MtpServer` 构造函数根据 FunctionFS 的可用性选择合适的 USB 传输：

```cpp
// Transport selection in MtpServer constructor
bool ffs_ok = access(FFS_MTP_EP0, W_OK) == 0;
if (ffs_ok) {
    bool aio_compat = android::base::GetBoolProperty(
            "sys.usb.ffs.aio_compat", false);
    mHandle = aio_compat
            ? new MtpFfsCompatHandle(controlFd)
            : new MtpFfsHandle(controlFd);
} else {
    mHandle = new MtpDevHandle();  // Legacy /dev/mtp_usb
}
```

存在三种传输实现：

1. **`MtpFfsHandle`**：现代 FunctionFS，采用异步 I/O——性能最高
2. **`MtpFfsCompatHandle`**：FunctionFS 的兼容模式，适用于原生 AIO 有问题的设备
3. **`MtpDevHandle`**：遗留的内核 MTP 设备节点（`/dev/mtp_usb`）

主服务器循环（`MtpServer::run()`）处理 MTP 事务：

```mermaid
graph TD
    START["start(mPtp)"] --> READ_REQ["Read request packet"]
    READ_REQ -->|"Error (ECANCELED)"| READ_REQ
    READ_REQ -->|"Error (other)"| CLEANUP
    READ_REQ -->|"Success"| CHECK_DATA["Check if data-in operation"]
    CHECK_DATA -->|"Data expected"| READ_DATA["Read data packet"]
    CHECK_DATA -->|"No data"| HANDLE["handleRequest()"]
    READ_DATA --> HANDLE
    HANDLE -->|"Has response data"| WRITE_DATA["Write data packet"]
    HANDLE -->|"No response data"| WRITE_RESP["Write response packet"]
    WRITE_DATA --> WRITE_RESP
    WRITE_RESP -->|"Error (ECANCELED)"| READ_REQ
    WRITE_RESP -->|"Error (other)"| CLEANUP
    WRITE_RESP -->|"Success"| READ_REQ
    CLEANUP["Commit open edits<br/>Close handle"]
```

运行循环识别数据输入操作（主机向设备发送数据）：
```cpp
bool dataIn = (operation == MTP_OPERATION_SEND_OBJECT_INFO
            || operation == MTP_OPERATION_SET_OBJECT_REFERENCES
            || operation == MTP_OPERATION_SET_OBJECT_PROP_VALUE
            || operation == MTP_OPERATION_SET_DEVICE_PROP_VALUE);
```

当服务器退出时（由于 USB 断开或功能变化），它会提交所有未决的编辑以防止数据丢失：
```cpp
int count = mObjectEditList.size();
for (int i = 0; i < count; i++) {
    ObjectEdit* edit = mObjectEditList[i];
    commitEdit(edit);
    delete edit;
}
mObjectEditList.clear();
mHandle->close();
```

### 39.6.4 存储管理

`MtpServer` 管理多个存储位置。在典型的 Android 设备上：

- **内部存储**（存储 ID `0x00010001`）：`/storage/emulated/<user>/`
- **SD 卡**（存储 ID `0x00020001`）：`/storage/<sdcard-uuid>/`

存储的添加/移除操作会触发 MTP 事件通知主机：

```cpp
void MtpServer::addStorage(MtpStorage* storage) {
    std::lock_guard<std::mutex> lg(mMutex);
    mStorages.push_back(storage);
    sendStoreAdded(storage->getStorageID());
}

void MtpServer::removeStorage(MtpStorage* storage) {
    std::lock_guard<std::mutex> lg(mMutex);
    auto iter = std::find(mStorages.begin(), mStorages.end(), storage);
    if (iter != mStorages.end()) {
        sendStoreRemoved(storage->getStorageID());
        mStorages.erase(iter);
    }
}
```

当使用 ID `0`（通配符）查询存储时，返回第一个存储。使用 `0xFFFFFFFF` 查询时，可匹配任意存储。这遵循 MTP 规范中跨所有存储的聚合操作要求。

### 39.6.5 MTP 协议细节

MTP 是一种基于会话的协议，最初由微软作为 PTP（Picture Transfer Protocol，图片传输协议，也称 ISO 15740）的扩展而开发。通信通过三个 USB 端点进行：

1. **Bulk OUT（主机到设备）**：来自发起者的命令和数据
2. **Bulk IN（设备到主机）**：返回给发起者的响应和数据
3. **Interrupt IN（设备到主机）**：异步事件通知

每个 MTP 事务都使用容器数据包：

```
Container Format (12-byte header):
+--------+--------+--------+--------+
|   Container Length (32-bit LE)    |
+--------+--------+--------+--------+
|Container|  Operation/Response     |
|  Type   |      Code              |
+--------+--------+--------+--------+
|   Transaction ID (32-bit LE)      |
+--------+--------+--------+--------+
|   Parameters / Data (variable)    |
+--------+--------+--------+--------+
```

来自 `frameworks/av/media/mtp/mtp.h` 的容器类型：
```c
#define MTP_CONTAINER_TYPE_COMMAND      1
#define MTP_CONTAINER_TYPE_DATA         2
#define MTP_CONTAINER_TYPE_RESPONSE     3
#define MTP_CONTAINER_TYPE_EVENT        4
```

### 39.6.6 支持的 MTP 操作

AOSP 中的 `MtpServer` 支持以下操作码（来自 `frameworks/av/media/mtp/MtpServer.cpp`）：

| 操作码 | 名称 | 描述 |
|-------|------|------|
| `0x1001` | `GET_DEVICE_INFO` | 查询设备能力 |
| `0x1002` | `OPEN_SESSION` | 启动 MTP 会话 |
| `0x1003` | `CLOSE_SESSION` | 结束 MTP 会话 |
| `0x1004` | `GET_STORAGE_IDS` | 列出可用的存储 |
| `0x1005` | `GET_STORAGE_INFO` | 查询存储容量/剩余空间 |
| `0x1006` | `GET_NUM_OBJECTS` | 计数存储中的对象 |
| `0x1007` | `GET_OBJECT_HANDLES` | 列出对象句柄 |
| `0x1008` | `GET_OBJECT_INFO` | 查询对象元数据 |
| `0x1009` | `GET_OBJECT` | 下载对象数据 |
| `0x100A` | `GET_THUMB` | 下载缩略图 |
| `0x100B` | `DELETE_OBJECT` | 删除对象 |
| `0x100C` | `SEND_OBJECT_INFO` | 创建新对象（元数据） |
| `0x100D` | `SEND_OBJECT` | 上传对象数据 |
| `0x1010` | `RESET_DEVICE` | 重置 MTP 状态 |
| `0x1014` | `GET_DEVICE_PROP_DESC` | 设备属性描述符 |
| `0x1015` | `GET_DEVICE_PROP_VALUE` | 读取设备属性 |
| `0x1016` | `SET_DEVICE_PROP_VALUE` | 写入设备属性 |
| `0x1019` | `MOVE_OBJECT` | 移动对象到新父目录 |
| `0x101A` | `COPY_OBJECT` | 复制对象 |
| `0x101B` | `GET_PARTIAL_OBJECT` | 范围读取 |
| `0x9801` | `GET_OBJECT_PROPS_SUPPORTED` | 列出支持的属性 |
| `0x9802` | `GET_OBJECT_PROP_DESC` | 属性描述符 |
| `0x9803` | `GET_OBJECT_PROP_VALUE` | 读取对象属性 |
| `0x9804` | `SET_OBJECT_PROP_VALUE` | 写入对象属性 |
| `0x9805` | `GET_OBJECT_PROP_LIST` | 批量属性读取 |

### 39.6.7 用于直接文件 I/O 的 Android 扩展

Android 通过自定义操作扩展了标准 MTP 协议，以实现高效的直接文件编辑：

```c
// From mtp.h -- Android extensions
#define MTP_OPERATION_GET_PARTIAL_OBJECT_64  0x95C1  // 64-bit offset read
#define MTP_OPERATION_SEND_PARTIAL_OBJECT    0x95C2  // Host-to-device write
#define MTP_OPERATION_TRUNCATE_OBJECT        0x95C3  // Truncate to 64-bit length
#define MTP_OPERATION_BEGIN_EDIT_OBJECT       0x95C4  // Begin edit session
#define MTP_OPERATION_END_EDIT_OBJECT         0x95C5  // Commit edit changes
```

这些扩展使文档编辑器等应用能够原地修改文件，无需完整的下载-修改-上传周期：

```mermaid
sequenceDiagram
    participant Host as MTP Host
    participant Server as MtpServer

    Host->>Server: BEGIN_EDIT_OBJECT(handle)
    Server->>Server: Open file, create ObjectEdit
    Server-->>Host: OK

    Host->>Server: GET_PARTIAL_OBJECT_64(handle, offset, size)
    Server-->>Host: DATA (file region)

    Host->>Server: SEND_PARTIAL_OBJECT(handle, offset, size)
    Host->>Server: DATA (modified region)
    Server-->>Host: OK

    Host->>Server: TRUNCATE_OBJECT(handle, new_size)
    Server-->>Host: OK

    Host->>Server: END_EDIT_OBJECT(handle)
    Server->>Server: Commit changes, close ObjectEdit
    Server-->>Host: OK
```

### 39.6.8 FunctionFS 传输

来源：`frameworks/av/media/mtp/MtpFfsHandle.h`

`MtpFfsHandle` 类使用 Linux FunctionFS 实现 USB 传输，提供高性能的异步 I/O：

```cpp
class MtpFfsHandle : public IMtpHandle {
protected:
    android::base::unique_fd mControl;   // Control endpoint (ep0)
    android::base::unique_fd mBulkIn;    // Bulk IN (device to host)
    android::base::unique_fd mBulkOut;   // Bulk OUT (host to device)
    android::base::unique_fd mIntr;      // Interrupt IN (events)

    aio_context_t mCtx;                  // Linux AIO context

    struct io_buffer mIobuf[NUM_IO_BUFS]; // Double-buffered I/O
    // ...
};
```

MTP 数据传输前附加的数据头部：
```c
struct mtp_data_header {
    __le32 length;           // Packet length including header
    __le16 type;             // Container type (2 = data)
    __le16 command;          // MTP command code
    __le32 transaction_id;   // Transaction ID
};
```

### 39.6.9 MTP 事件通知

MTP 服务器通过中断端点向主机发送异步事件：

```c
// Supported events from MtpServer.cpp
static const MtpEventCode kSupportedEventCodes[] = {
    MTP_EVENT_OBJECT_ADDED,       // 0x4002 - New file created
    MTP_EVENT_OBJECT_REMOVED,     // 0x4003 - File deleted
    MTP_EVENT_STORE_ADDED,        // 0x4004 - Storage mounted
    MTP_EVENT_STORE_REMOVED,      // 0x4005 - Storage unmounted
    MTP_EVENT_DEVICE_PROP_CHANGED,// 0x4006 - Device property changed
    MTP_EVENT_OBJECT_INFO_CHANGED,// 0x4007 - Object metadata changed
};
```

当设备上添加或删除文件时（例如由相机应用操作），`MtpDatabase` 通知 `MtpServer`，后者向主机发送相应事件。主机随后可以刷新其目录列表。

### 39.6.10 PTP 模式

PTP（Picture Transfer Protocol，图片传输协议）是 MTP 的子集，专注于图像传输。当选择 PTP 模式而非 MTP 时，`MtpServer` 会以 `ptp` 标志设置为 `true` 进行初始化：

```cpp
MtpServer::MtpServer(IMtpDatabase* database, int controlFd, bool ptp, ...)
    :   mDatabase(database),
        mPtp(ptp),  // true for PTP mode
        // ...
```

在 PTP 模式下，服务器限制：

- 对象格式为图像类型（JPEG、TIFF、PNG 等）
- 操作仅限于标准 PTP 子集
- 属性仅限于与照片相关的元数据

PTP 模式适用于连接相片冲印亭以及不支持完整 MTP 扩展集的旧版软件。

### 39.6.11 MTP 文档提供者

来源：`packages/services/Mtp/src/com/android/mtp/MtpDocumentsProvider.java`

当 Android 设备作为 MTP **主机**（访问其他 MTP 设备上的文件）时，`MtpDocumentsProvider` 将 MTP 设备集成到存储访问框架中，使任何兼容 SAF 的应用都能浏览已连接 MTP 设备上的文件。

主机端 MTP 栈中的关键类：

- `MtpDocumentsProvider`：SAF 提供者实现
- `MtpManager`：管理 MTP 设备连接
- `MtpDatabase`：在本地缓存 MTP 对象元数据
- `DocumentLoader`：处理目录内容的后台加载
- `PipeManager`：管理大文件的传输管道

---
## 39.7 USB配件模式（AOA）

### 39.7.1 Android开放配件协议概述

Android开放配件（Android Open Accessory, AOA）协议允许外部USB设备（配件）与Android应用程序通信。与标准的USB主机模式（其中Android是主机）不同，在配件模式下，外部设备是USB主机，而Android设备是外围设备。

该协议特别适用于：

- 车载主机（Android Auto）
- 扩展坞
- 游戏控制器
- 工业设备
- 乐器

### 39.7.2 AOA握手协议

```mermaid
sequenceDiagram
    participant ACC as USB Accessory (Host)
    participant DEV as Android Device (Peripheral)

    Note over ACC,DEV: Device initially in normal USB mode

    ACC->>DEV: GET_PROTOCOL (vendor request 51)
    DEV->>ACC: Protocol version (1 or 2)

    ACC->>DEV: SEND_STRING(0, manufacturer)
    ACC->>DEV: SEND_STRING(1, model)
    ACC->>DEV: SEND_STRING(2, description)
    ACC->>DEV: SEND_STRING(3, version)
    ACC->>DEV: SEND_STRING(4, URI)
    ACC->>DEV: SEND_STRING(5, serial)

    ACC->>DEV: START_ACCESSORY (vendor request 53)

    Note over DEV: Device disconnects, re-enumerates<br/>with accessory VID/PID

    DEV-->>ACC: Re-enumerate as accessory<br/>(VID=0x18D1, PID=0x2D00/0x2D01)

    ACC->>DEV: Open bulk endpoints
    ACC->>DEV: Application data exchange
```

### 39.7.3 UsbDeviceManager中的配件检测

源码：`frameworks/base/services/usb/java/com/android/server/usb/UsbDeviceManager.java`

`UsbUEventObserver` 监视内核UEvents以了解配件握手进度：

```java
// UEvent patterns for accessory protocol
private static final String ACCESSORY_START_MATCH =
        "DEVPATH=/devices/virtual/misc/usb_accessory";

// In UsbUEventObserver.onUEvent():
String accessory = event.get("ACCESSORY");
if ("GETPROTOCOL".equals(accessory)) {
    // Accessory sent GET_PROTOCOL control request
    mHandler.setAccessoryUEventTime(SystemClock.elapsedRealtime());
    resetAccessoryHandshakeTimeoutHandler();
} else if ("SENDSTRING".equals(accessory)) {
    // Accessory sent string descriptor
    mHandler.sendEmptyMessage(MSG_INCREASE_SENDSTRING_COUNT);
    resetAccessoryHandshakeTimeoutHandler();
} else if ("START".equals(accessory)) {
    // Accessory sent START_ACCESSORY
    startAccessoryMode();
}
```

### 39.7.4 配件模式激活

当收到 `START_ACCESSORY` 时，`UsbDeviceManager` 将gadget切换到配件功能：

```java
private void startAccessoryMode() {
    if (!mHasUsbAccessory) return;

    mAccessoryStrings = nativeGetAccessoryStrings();

    // Mandatory strings must be set
    boolean enableAccessory = (mAccessoryStrings != null &&
            mAccessoryStrings[UsbAccessory.MANUFACTURER_STRING] != null &&
            mAccessoryStrings[UsbAccessory.MODEL_STRING] != null);

    long functions = UsbManager.FUNCTION_NONE;
    if (enableAccessory) {
        functions |= UsbManager.FUNCTION_ACCESSORY;
    }

    if (functions != UsbManager.FUNCTION_NONE) {
        // Set timeout for host to complete configuration
        mHandler.sendMessageDelayed(
                mHandler.obtainMessage(MSG_ACCESSORY_MODE_ENTER_TIMEOUT),
                ACCESSORY_REQUEST_TIMEOUT);
        setCurrentFunctions(functions, operationId);
    }
}
```

### 39.7.5 用户空间AOA实现

Android 17 包含一个用户空间AOA实现，作为内核 `f_accessory` gadget驱动的替代方案。其门控（Gating）由构建标志和设备属性的乘积决定，在 `UsbDeviceManager` 构造函数（`frameworks/base/services/usb/java/com/android/server/usb/UsbDeviceManager.java`）中评估：

```java
boolean deviceEnabledUserspaceAoa =
        SystemProperties.getBoolean(DEVICE_UAOA_ENABLED_PROPERTY, false);
boolean featureEnabledUserspaceAoa =
        android.hardware.usb.flags.Flags.enableAoaUserspaceImplementation();

mEnableAoaUserspaceImplementation =
        featureEnabledUserspaceAoa && deviceEnabledUserspaceAoa;
```

`DEVICE_UAOA_ENABLED_PROPERTY` 为 `ro.usb.userspace.aoa.enabled` —— 与启动 `aoad` 守护进程（第39.11节）相同的属性。当标志和属性都设置时，`UsbDeviceManager` 连接到 `aoad` 并查询其 `AoaInitializationStatus`；如果守护进程无法打开配件控制端点，则禁用用户空间AOA并使用内核驱动。在成功交接时，`UsbDeviceManager` 还会通过写入 `0` 到内核的 `android_kernel_aoa_enabled` 切换开关来禁用较旧内核（低于6.6）上的内核内AOA驱动。

此代码的早期开发版本通过本地助手直接从 `system_server` 中的FunctionFS读取配件字符串描述符；该助手已被移除，协议工作现在完全由 `aoad` 守护进程处理，因此 `UsbDeviceManager` 仅保留旧内核驱动路径（`nativeGetAccessoryStrings()`），其他情况通过 `aoad` 路由。完整的守护进程架构在第39.11节中介绍。

### 39.7.6 AOA版本2（音频）

AOAv2 增加了音频流支持。当配件请求音频时，`AUDIO_SOURCE` gadget功能与 `ACCESSORY` 一起启用：

```java
// GadgetFunction bitmask values
ACCESSORY    = 1 << 1;   // AOA data
AUDIO_SOURCE = 1 << 6;   // AOAv2 audio
```

音频以标准USB音频类设备的形式呈现给主机，允许配件无需特殊驱动即可接收来自Android设备的音频输出。

### 39.7.7 应用集成

应用程序通过清单注册以接收USB配件意图：

```xml
<activity android:name=".MyAccessoryActivity">
    <intent-filter>
        <action android:name="android.hardware.usb.action.USB_ACCESSORY_ATTACHED"/>
    </intent-filter>
    <meta-data
        android:name="android.hardware.usb.action.USB_ACCESSORY_ATTACHED"
        android:resource="@xml/accessory_filter"/>
</activity>
```

过滤器XML指定要匹配的配件：
```xml
<resources>
    <usb-accessory manufacturer="Example Corp"
                   model="GamePad"
                   version="1.0"/>
</resources>
```

在运行时，应用程序使用 `UsbManager` 打开配件连接：
```java
UsbManager usbManager = getSystemService(UsbManager.class);
UsbAccessory[] accessories = usbManager.getAccessoryList();
if (accessories != null) {
    ParcelFileDescriptor fd = usbManager.openAccessory(accessories[0]);
    FileInputStream input = new FileInputStream(fd.getFileDescriptor());
    FileOutputStream output = new FileOutputStream(fd.getFileDescriptor());
    // Read/write accessory data
}
```

---
## 39.8 USB 主机模式（USB Host Mode）

### 39.8.1 概述

在 USB 主机模式下，Android 设备充当 USB 主机，提供电源并枚举连接的 USB 外设。这使得以下设备得以使用：

- USB 键盘和鼠标
- USB 存储设备（U 盘）
- USB 音频设备（DAC、耳机）
- USB 摄像头
- USB 以太网适配器
- USB MIDI 控制器
- 自定义 USB 设备（通过应用管理的协议）

### 39.8.2 UsbHostManager

源代码：`frameworks/base/services/usb/java/com/android/server/usb/UsbHostManager.java`

`UsbHostManager` 管理以主机模式连接到 Android 设备的 USB 设备。它运行一个本机线程来监控 USB 总线：

```java
public void systemReady() {
    synchronized (mLock) {
        Runnable runnable = this::monitorUsbHostBus;
        new Thread(null, runnable, "UsbService host thread").start();
    }
}

// Native methods
private native void monitorUsbHostBus();
private native ParcelFileDescriptor nativeOpenDevice(String deviceAddress);
```

### 39.8.3 设备枚举（Device Enumeration）

```mermaid
sequenceDiagram
    participant Kernel as Linux USB Core
    participant JNI as UsbHostManager JNI
    participant UHM as UsbHostManager
    participant Settings as UsbProfileGroupSettingsManager
    participant App as Application

    Kernel->>JNI: USB device connected
    JNI->>UHM: usbDeviceAdded(address, class, subclass, descriptors)
    UHM->>UHM: Parse USB descriptors
    UHM->>UHM: Check deny lists

    alt Device allowed
        UHM->>UHM: Build UsbDevice object
        UHM->>Settings: deviceAttached(newDevice)
        Settings->>App: ACTION_USB_DEVICE_ATTACHED broadcast
    else Device denied
        UHM->>UHM: Log and ignore
    end

    Note over Kernel,App: Later, device removed
    Kernel->>JNI: USB device disconnected
    JNI->>UHM: usbDeviceRemoved(address)
    UHM->>Settings: usbDeviceRemoved(device)
    Settings->>App: ACTION_USB_DEVICE_DETACHED broadcast
```

### 39.8.4 描述符解析（Descriptor Parsing）

当 USB 设备连接时，原始描述符由 `UsbDescriptorParser` 解析，以构建一个 `android.hardware.usb.UsbDevice` 对象：

```java
// From UsbHostManager.usbDeviceAdded()
UsbDescriptorParser parser = new UsbDescriptorParser(deviceAddress, descriptors);
logUsbDevice(parser);  // Log VID:PID, manufacturer, product, serial

UsbDevice.Builder newDeviceBuilder = parser.toAndroidUsbDeviceBuilder();
UsbDevice newDevice = newDeviceBuilder.build(serialNumberReader);
mDevices.put(deviceAddress, newDevice);
```

解析器检查 USB 描述符以对设备进行分类：

- `parser.hasAudioInterface()` —— USB 音频设备
- `parser.hasHIDInterface()` —— HID 设备（键盘、鼠标）
- `parser.hasStorageInterface()` —— 大容量存储设备
- `parser.isInputHeadset()` / `parser.isOutputHeadset()` —— 音频耳机
- `parser.isDock()` —— 扩展坞

### 39.8.5 拒绝列表（Deny Lists）

`UsbHostManager` 维护两个级别的拒绝列表：

**1. 总线级拒绝列表**：通过设备的资源叠加层（resource overlay）配置：
```java
mHostDenyList = context.getResources().getStringArray(
        com.android.internal.R.array.config_usbHostDenylist);
```

**2. 类级拒绝列表**：阻止某些 USB 类被应用访问：
```java
private boolean isDenyListed(int clazz, int subClass) {
    if (clazz == UsbConstants.USB_CLASS_HUB) return true;
    return clazz == UsbConstants.USB_CLASS_HID
            && subClass == UsbConstants.USB_INTERFACE_SUBCLASS_BOOT;
}
```

### 39.8.6 USB 权限（USB Permissions）

源代码：`frameworks/base/services/usb/java/com/android/server/usb/UsbPermissionManager.java`

访问 USB 设备需要显式权限。（在启用了 USB 主机设备授权的构建中，设备必须先在内核级别被*授权*，然后才能被枚举为框架可以授予权限的 `UsbDevice` —— 参见第 39.10 节。此处描述的权限是较旧的、按应用/按设备的门控，即使设备已授权，它仍然适用。）权限模型的工作方式如下：

```mermaid
graph TD
    subgraph "Permission Granting"
        MANIFEST["Manifest filter match<br/>(auto-grant)"]
        DIALOG["User permission dialog<br/>(manual grant)"]
        PRIV["Privileged system app<br/>(pre-granted)"]
    end

    subgraph "UsbPermissionManager"
        UPERM2["UsbPermissionManager"]
        UUPM["UsbUserPermissionManager<br/>(per-user)"]
    end

    MANIFEST --> UPERM2
    DIALOG --> UPERM2
    PRIV --> UPERM2
    UPERM2 --> UUPM
```

应用可以通过两种方式请求权限：

**1. Intent 过滤器匹配（自动）**：
```xml
<activity android:name=".UsbDeviceActivity">
    <intent-filter>
        <action android:name="android.hardware.usb.action.USB_DEVICE_ATTACHED"/>
    </intent-filter>
    <meta-data
        android:name="android.hardware.usb.action.USB_DEVICE_ATTACHED"
        android:resource="@xml/device_filter"/>
</activity>
```

附带设备过滤器：
```xml
<resources>
    <usb-device vendor-id="1234" product-id="5678"/>
</resources>
```

**2. 运行时权限请求（编程方式）**：
```java
UsbManager usbManager = getSystemService(UsbManager.class);
UsbDevice device = ...;
if (!usbManager.hasPermission(device)) {
    PendingIntent permissionIntent = PendingIntent.getBroadcast(
            this, 0, new Intent(ACTION_USB_PERMISSION), 0);
    usbManager.requestPermission(device, permissionIntent);
}
```

### 39.8.7 打开 USB 设备

一旦获得权限，应用程序通过文件描述符与 USB 设备通信：

```java
UsbDeviceConnection connection = usbManager.openDevice(device);
// Claim an interface
connection.claimInterface(usbInterface, true);

// Bulk transfer
byte[] buffer = new byte[64];
int bytesRead = connection.bulkTransfer(endpoint, buffer, buffer.length, TIMEOUT);

// Control transfer
connection.controlTransfer(
    UsbConstants.USB_DIR_IN | UsbConstants.USB_TYPE_VENDOR,
    REQUEST_CODE, VALUE, INDEX, buffer, buffer.length, TIMEOUT);
```

在底层，`UsbHostManager.openDevice()` 调用 `nativeOpenDevice()`，它返回一个指向 USB 设备节点（例如 `/dev/bus/usb/001/003`）的 `ParcelFileDescriptor`。

### 39.8.7.1 USB 传输类型（USB Transfer Types）

`UsbDeviceConnection` 类支持所有四种 USB 传输类型：

| 传输类型（Transfer Type） | 方法（Method） | 最大大小（Max Size） | 使用场景（Use Case） |
|--------------|--------|----------|----------|
| 控制（Control） | `controlTransfer()` | 每个设置包 4KB | 设备配置、厂商命令 |
| 批量（Bulk） | `bulkTransfer()` | 可变 | 数据密集传输（存储、打印机） |
| 中断（Interrupt） | 在中断端点上使用 `bulkTransfer()` | 64B（全速）/ 1024B（高速） | HID 事件、状态轮询 |
| 等时（Isochronous） | `UsbRequest`（异步） | 1023B（全速）/ 1024B（高速） | 音频/视频流传输 |

对于异步传输，应用程序使用 `UsbRequest`：

```java
UsbRequest request = new UsbRequest();
request.initialize(connection, endpoint);
ByteBuffer buffer = ByteBuffer.allocate(64);
request.queue(buffer, 64);

// Wait for completion
UsbRequest completed = connection.requestWait();
if (completed == request) {
    // Process data in buffer
    buffer.flip();
    int bytesReceived = buffer.remaining();
}
```

### 39.8.7.2 USB 设备类模型（USB Device Class Model）

`UsbDevice` 对象提供 USB 设备的层次视图：

```mermaid
graph TD
    DEV["UsbDevice<br/>VID:PID, class, serial"]
    CFG1["UsbConfiguration 0<br/>attributes, maxPower"]
    CFG2["UsbConfiguration 1"]
    IF1["UsbInterface 0<br/>class, subclass, protocol"]
    IF2["UsbInterface 1"]
    EP1["UsbEndpoint 0<br/>IN, BULK, 512B"]
    EP2["UsbEndpoint 1<br/>OUT, BULK, 512B"]
    EP3["UsbEndpoint 2<br/>IN, INTERRUPT, 8B"]

    DEV --> CFG1
    DEV --> CFG2
    CFG1 --> IF1
    CFG1 --> IF2
    IF1 --> EP1
    IF1 --> EP2
    IF2 --> EP3
```

应用程序遍历此层次结构以找到所需的接口和端点：

```java
for (int i = 0; i < device.getConfigurationCount(); i++) {
    UsbConfiguration config = device.getConfiguration(i);
    for (int j = 0; j < config.getInterfaceCount(); j++) {
        UsbInterface iface = config.getInterface(j);
        if (iface.getInterfaceClass() == UsbConstants.USB_CLASS_VENDOR_SPEC) {
            for (int k = 0; k < iface.getEndpointCount(); k++) {
                UsbEndpoint ep = iface.getEndpoint(k);
                if (ep.getDirection() == UsbConstants.USB_DIR_IN) {
                    inEndpoint = ep;
                } else {
                    outEndpoint = ep;
                }
            }
        }
    }
}
```

### 39.8.8 USB 音频集成（USB Audio Integration）

`UsbAlsaManager`（源代码：`frameworks/base/services/usb/java/com/android/server/usb/UsbAlsaManager.java`）处理 USB 音频设备：

```mermaid
graph LR
    USB_AUDIO["USB Audio Device"] --> UHM2["UsbHostManager"]
    UHM2 --> UALSA2["UsbAlsaManager"]
    UALSA2 --> ALSA["ALSA Subsystem"]
    UALSA2 --> MIDI2["UsbDirectMidiDevice"]
    ALSA --> AUDIO_HAL["Audio HAL"]
    AUDIO_HAL --> AUDIOFLINGER["AudioFlinger"]
```

当 USB 音频设备连接时：

1. `UsbHostManager` 调用 `mUsbAlsaManager.usbDeviceAdded()`
2. `UsbAlsaManager` 创建一个表示 ALSA 声卡的 `UsbAlsaDevice`
3. 音频 HAL 被通知有新的输出/输入设备
4. AudioFlinger 将音频路由到/从 USB 设备

### 39.8.9 USB MIDI

对于 USB MIDI 设备，`UsbHostManager` 创建 `UsbDirectMidiDevice` 实例：

```java
if (parser.containsUniversalMidiDeviceEndpoint()) {
    UsbDirectMidiDevice midiDevice = UsbDirectMidiDevice.create(
            mContext, newDevice, parser, true, uniqueUsbDeviceIdentifier);
    midiDevices.add(midiDevice);

    // If also MIDI 1.0 compatible, create legacy device
    if (parser.containsLegacyMidiDeviceEndpoint()) {
        midiDevice = UsbDirectMidiDevice.create(
                mContext, newDevice, parser, false, uniqueUsbDeviceIdentifier);
        midiDevices.add(midiDevice);
    }
}
```

生成一个唯一的 3 位数字代码来关联相关的 MIDI 设备：
```java
private String generateNewUsbDeviceIdentifier() {
    String code;
    do {
        code = "";
        for (int i = 0; i < 3; i++) {
            code += mRandom.nextInt(10);
        }
    } while (mMidiUniqueCodes.contains(code));
    mMidiUniqueCodes.add(code);
    return code;
}
```

### 39.8.10 连接跟踪（Connection Tracking）

`UsbHostManager` 维护一个滚动日志，记录连接/断开事件，用于调试：

```java
static final int MAX_CONNECT_RECORDS = 32;

class ConnectionRecord {
    long mTimestamp;
    String mDeviceAddress;
    final int mMode;  // CONNECT, CONNECT_BADPARSE, CONNECT_BADDEVICE, DISCONNECT
    final byte[] mDescriptors;
}
```

这些记录可通过 `dumpsys usb` 访问，并包含用于详细分析的原始 USB 描述符。

---
## 39.9 内部细节：ConfigFS 与 Linux USB 复合设备框架

### 39.9.1 ConfigFS 复合设备架构

现代 Android 设备使用基于 Linux ConfigFS 的 USB 复合设备框架（USB gadget framework）来管理复合 USB 设备配置。该框架取代了旧的 `android_usb` 驱动程序，提供了一种更灵活、可在用户空间配置的方式。

```mermaid
graph TD
    subgraph "User Space"
        HAL["IUsbGadget HAL"]
        INIT["init (property triggers)"]
    end

    subgraph "ConfigFS (/config/usb_gadget/)"
        G1["g1/ (gadget instance)"]
        STRINGS["strings/0x409/<br/>manufacturer, product, serial"]
        CONFIGS["configs/b.1/<br/>configuration"]
        FUNCS["functions/<br/>ffs.adb, ffs.mtp, ...]"]
        UDC["UDC (controller binding)"]
    end

    subgraph "FunctionFS"
        FFS_ADB["/dev/usb-ffs/adb/"]
        FFS_MTP["/dev/usb-ffs/mtp/"]
    end

    subgraph "Kernel USB Stack"
        COMPOSITE["USB Composite Driver"]
        UDC_DRIVER["UDC Hardware Driver"]
    end

    HAL --> G1
    INIT --> G1
    G1 --> STRINGS
    G1 --> CONFIGS
    G1 --> FUNCS
    G1 --> UDC
    FUNCS --> FFS_ADB
    FUNCS --> FFS_MTP
    UDC --> COMPOSITE
    COMPOSITE --> UDC_DRIVER
```

### 39.9.2 复合设备配置流程

当 HAL 收到 `setCurrentUsbFunctions()` 调用时，典型的 ConfigFS 操作序列如下：

```
1. Write "" to UDC                    # Unbind from controller
2. Unlink functions from configs/b.1/ # Remove current functions
3. Create/configure new functions     # e.g., mkdir functions/ffs.mtp
4. Link functions to configs/b.1/     # symlink functions/ffs.mtp -> configs/b.1/f1
5. Write controller name to UDC       # Bind to controller, trigger enumeration
```

该序列会导致 USB 断开/重新连接周期，主机端可见。

### 39.9.3 FunctionFS 端点架构

每个 FunctionFS 实例都会创建一个文件系统，供用户空间守护进程用于实现 USB 功能：

```
/dev/usb-ffs/adb/
    ep0       # Control endpoint (descriptors, events)
    ep1       # Bulk OUT (host to device)
    ep2       # Bulk IN (device to host)

/dev/usb-ffs/mtp/
    ep0       # Control endpoint
    ep1       # Bulk OUT
    ep2       # Bulk IN
    ep3       # Interrupt IN (events)
```

用户空间守护进程（例如 `adbd` 或 MTP 服务器）执行以下操作：

1. 打开 `ep0` 并写入 USB 描述符（设备、配置、接口、端点描述符）
2. 从 `ep0` 读取控制事件（BIND、UNBIND、ENABLE、DISABLE、SETUP）
3. 打开 `ep1`、`ep2` 等进行数据传输
4. 在数据端点上执行读写操作

### 39.9.4 复合设备描述符

当多个功能同时激活时（例如 MTP + ADB），复合设备会以一个 USB 复合设备（USB composite device）的形式呈现：

```
USB Device Descriptor:
    idVendor:   0x18D1 (Google Inc.)
    idProduct:  0x4EE2 (MTP + ADB)

USB Configuration Descriptor:
    bNumInterfaces: 3

    Interface 0: MTP
        bInterfaceClass:    0xFF (Vendor Specific)
        bInterfaceSubClass: 0xFF
        bInterfaceProtocol: 0x00
        Endpoint: Bulk IN
        Endpoint: Bulk OUT
        Endpoint: Interrupt IN

    Interface 1: ADB
        bInterfaceClass:    0xFF (Vendor Specific)
        bInterfaceSubClass: 0x42
        bInterfaceProtocol: 0x01
        Endpoint: Bulk IN
        Endpoint: Bulk OUT
```

VID:PID 对会根据激活的功能组合发生变化：

| 功能组合 | PID | 描述 |
|----------|-----|------|
| MTP | `0x4EE1` | 仅 MTP |
| MTP + ADB | `0x4EE2` | MTP 带调试 |
| PTP | `0x4EE5` | 仅 PTP |
| PTP + ADB | `0x4EE6` | PTP 带调试 |
| RNDIS | `0x4EE3` | USB 网络共享 |
| RNDIS + ADB | `0x4EE4` | 网络共享带调试 |
| Accessory | `0x2D00` | AOA 附件模式 |
| Accessory + ADB | `0x2D01` | AOA 带调试 |
| MIDI | `0x4EE8` | 仅 MIDI |
| MIDI + ADB | `0x4EE9` | MIDI 带调试 |
| 充电 | `0x4EE0` | 无数据功能 |

### 39.9.5 USB 速度协商

USB 连接速度在物理层协商期间确定，并通过 `IUsbGadget` HAL 上报：

```
@VintfStability
parcelable UsbSpeed {
    const int UNKNOWN = -1;
    const int USB20 = 0;      // 480 Mbps
    const int USB30 = 1;      // 5 Gbps
    const int USB31 = 2;      // 10 Gbps
    const int USB32 = 3;      // 20 Gbps
    const int USB40 = 4;      // 40 Gbps
}
```

协商后的速度会影响最大传输大小和吞吐量。ADB 文件传输性能通常如下：

- USB 2.0 高速（High Speed）：有效速率 30-40 MB/s
- USB 3.0 超高速（SuperSpeed）：有效速率 100-200 MB/s
- USB 3.1/3.2：受限于设备存储速度

### 39.9.6 异物检测

现代 USB-C 端口具备异物（水分/碎屑）检测功能。当检测到异物时：

1. HAL 报告 `ContaminantDetectionStatus.DETECTED`
2. `UsbPortManager` 会发送通知警告用户
3. 可能会禁用 USB 数据传输以防止电气损坏
4. 端口以降低的功率继续充电
5. 当异物清除后，恢复正常操作

```mermaid
stateDiagram-v2
    [*] --> Clean: No contaminant
    Clean --> Detected: Moisture/debris sensed
    Detected --> Clean: Contaminant cleared
    Detected --> Disabled: USB data disabled

    state Clean {
        [*] --> Normal: Full USB operation
    }

    state Detected {
        [*] --> Warning: Notification shown
        Warning --> PowerOnly: Data disabled, charging reduced
    }

    Disabled --> Clean: User action / dry out
```

---
## 39.10 USB 主机设备授权协议（Android 17）

### 39.10.1 为何需要新的授权层

第 39.8 节中描述的主机模式权限模型回答了「*此应用*能否与*此设备*通信」的问题。但它并未回答在桌面和大屏形态下变得迫切的一个更基本的问题：「鉴于当前谁已登录以及屏幕是否锁定，*本机器*应该允许*任何* USB 设备在当前时刻连接吗？」一台处于登录屏幕的笔记本电脑式 Android 设备不应静默枚举攻击者的 USB 键盘以注入按键（"juice jacking" / BadUSB），而一台对接的桌面电脑应该能够信任其扩展坞的内部集线器，同时仍然对刚插入的存储棒进行挑战。

Android 17 引入了 **USB 主机设备授权（USB host device authorization）**，在内核原本会授权新连接设备的时刻执行上述策略。决定——允许、拒绝、延迟或询问用户——由一个由声明式策略驱动的、新的进程外 Rust 守护进程做出，框架提供当前的「系统状态」（已启动、已登录、屏幕锁定、已设置），并将任何交互式提示转交给用户。

整个功能由 `usb_desktop` aconfig 命名空间中的 `enable_usb_host_authorization` 标志控制（`frameworks/base/services/usb/java/com/android/server/usb/flags/usb_flags.aconfig`），这表明它主要针对桌面/大屏的加固。在关闭该标志的手机构建中，此功能不会运行，主机设备的表现与早期版本相同。

### 39.10.2 组件

```mermaid
<!-- MERMAID_5581c094 将原样保留 -->
```

各部分：

| 组件 | 类型 | 源码路径 | 角色 |
|-----------|------|-------------|------|
| `usbauthservice` | Rust 守护进程 | `frameworks/native/services/usbauthservice/usbauthservice.rs` | 注册 Binder 服务 `usb_auth`；拥有策略和决策 |
| 策略引擎 | Rust | `frameworks/native/services/usbauthservice/rules.rs`, `authorization.rs`, `manager.rs` | 解析规则语言，根据活跃状态评估设备 |
| `IUsbAuthManager` | 内部 AIDL | `frameworks/base/core/java/android/hardware/usb/IUsbAuthManager.aidl` | 框架到守护进程的控制面 |
| `IUsbAuthEventsListener` | 内部 AIDL | `frameworks/base/core/java/android/hardware/usb/IUsbAuthEventsListener.aidl` | 守护进程到框架的回调（oneway） |
| `UsbAuthManager` | Java | `frameworks/base/services/usb/java/com/android/server/usb/UsbAuthManager.java` | 连接到 `usb_auth`，将 Android 事件映射到系统状态，驱动 UI |
| `UsbAuthorizationActivity` | SystemUI | `frameworks/base/packages/SystemUI/src/com/android/systemui/usb/UsbAuthorizationActivity.kt` | 面向用户的「是否允许此 USB 设备？」对话框 |

守护进程的 `usbauthservice.rc`（`frameworks/native/services/usbauthservice/usbauthservice.rc`）声明了 `usb_auth` 服务，以 `user system` / `group system` 身份运行，属于 `class late_start`。它是一个基于 Tokio 的 Rust 二进制程序，监听 ueventd USB 添加/移除事件，而非轮询。

### 39.10.3 AIDL 接口

该接口是一个框架内部的 AIDL 包（在 Soong 中命名为 `android.hardware.usb.auth`，在 `frameworks/base/core/java/Android.bp` 中声明为 `unstable` 并使用 Rust 后端），不是一个稳定的 VINTF HAL——每个文件都是 `@hide`。`IUsbAuthManager` 暴露：

```aidl
<!-- CODE_15082b7b 将原样保留 -->
```

oneway 回调接口传递守护进程的异步决策：

```aidl
<!-- CODE_bc025241 将原样保留 -->
```

`UsbAuthDeviceInfo`（`frameworks/base/core/java/android/hardware/usb/UsbAuthDeviceInfo.aidl`）携带策略匹配所需的标识属性：sysfs 路径、总线编号与设备编号、供应商/产品 ID、设备级 `bDeviceClass`/`bDeviceSubClass`/`bDeviceProtocol`、第一个接口的 `bInterfaceClass`/`SubClass`/`Protocol`、`bcdDevice`、序列号、制造商和产品字符串。

两个小型枚举完善了契约。`UsbAuthorizationStatus`（`UsbAuthorizationStatus.aidl`）为 `DENIED = 0`、`AUTHORIZED = 1` 和 `DENIED_AND_DEFERRED = 2`。`UsbAuthorizationSystemState`（`UsbAuthorizationSystemState.aidl`）为 `BOOTED = 0`、`LOGGED_IN = 1`、`SCREEN_LOCKED = 2` 和 `SET_UP = 3`。这四个状态必须与守护进程 `rules.rs` 中的 `ALL_SYSTEM_STATES` 常量保持同步——守护进程的 `README.md` 明确指出了这一点。

### 39.10.4 策略语言与决策流程

守护进程加载一个文本策略，其中的规则按顺序评估；第一个匹配的规则生效，若均不匹配则回退到默认规则。每条规则是一个**动作（action）**，可选地受**设备属性（device attributes）**和**系统条件（system condition）**约束：

```text
<!-- CODE_653a365f 将原样保留 -->
```

六个动作（`rules.rs` 中的 `Action`）为 `allow`、`allow-persisted`、`ask`、`deny`、`defer` 和 `remove`。设备匹配器（`rules.rs` 中解析，`authorization.rs` 中应用）包括 `with-id <vid:pid>`、`with-interface <class:subclass:protocol>`（其中 `*` 是通配符，与 `any-of`/`one-of`/`none-of`/`equals` 组合使用）、`with-bcd-device-range`、`via-port`、`name`、`serial` 和 `internal-device`。条件匹配系统状态，例如 `when LoggedIn` 或 `when one-of { Booted, ScreenLocked }`。

每个动作在设备匹配后的效果：

| 动作 | 效果 |
|--------|--------|
| `allow` | 向设备的 sysfs `authorized` 节点写入 `1`；设备开始枚举 |
| `deny` / `remove` | 向 sysfs 写入 `0`；设备不被枚举 |
| `defer` | 立即写入 `0`，但每次系统状态变更时重新评估该设备（状态为 `DENIED_AND_DEFERRED`） |
| `ask` | 不写入 sysfs；触发 `onDeviceAskForAuthorization`，以便框架提示用户 |
| `allow-persisted` | 不写入 sysfs；触发 `onDeviceCheckPersistedAuthorization`，以便框架查询已记住的决策（无 UI） |

```mermaid
<!-- MERMAID_4be6f498 将原样保留 -->
```

「交互式」部分被故意拆分：守护进程从不显示 UI 或自行处理 PIN。对于 `ask` 设备，它仅通知框架，由框架（在 `UsbAuthManager` 中）启动 SystemUI 的 `UsbAuthorizationActivity` 对话框；用户的选择通过 `UsbService.setAuthorizationResponse(...)` 流回 `UsbAuthManager.setAuthorizationResponse(...)`，最终到达 `IUsbAuthManager.setAuthorizationStatus(...)`，此时守护进程才写入 sysfs `authorized` 节点。因此，守护进程是一个纯策略/决策引擎，而框架负责面向人类的「交互式 PIN/提示」体验。

一个值得指出的安全细节：如果设备的启动磁盘正好位于 USB 上，守护进程会将其强制标记为 `internal-device`，这样限制性策略永远无法取消对系统运行所在存储的授权（`manager.rs`）。

### 39.10.5 静态策略与交互式策略

两个策略作为 `prebuilt_etc` 文件提供，安装在 `/etc/usb_auth/` 下：

- `frameworks/native/services/usbauthservice/config/desktop_auth_policy.conf` -> `usb_auth/policy.conf`：**静态**策略。代表性规则直接允许 HID 和集线器接口以及内部设备，在设置/启动期间通过 VID:PID 允许特定的以太网适配器，一旦 `LoggedIn` 就允许一切，并在 `ScreenLocked` 时 `defer`。

- `frameworks/native/services/usbauthservice/config/desktop_interactive_auth_policy.conf` -> `usb_auth/interactive_policy.conf`：**交互式**策略。它更加严格——例如，只有普通的集线器被无条件允许，登录屏幕上的 HID 变为 `ask`，以前受信任的设备使用 `allow-persisted`，其他任何设备的默认行为是 `defer`。它还可以 `import-allowlist` 供应商规则，可选的仅在 `when debuggable` 时生效。

守护进程仅在启用主机授权时选择交互式策略；否则加载静态策略，并且交互式策略加载失败时回退到静态策略（`manager.rs`）。文件命名为 `desktop_*`，因为如前所述，这是一项桌面连接功能。

### 39.10.6 框架集成

`UsbService` 仅在 `enableUsbHostAuthorization()` 返回 true 时构造一个 `UsbAuthManager`（并通过 `setAuthManager` 将其交给 `UsbHostManager`）。此后：

1. `UsbHostManager.usbDeviceAdded()` 为每个正在连接的设备调用 `mAuthManager.usbDeviceAdded(deviceAddress)`；当授权开启时，主机枚举的进行以设备先被授权为前提。
2. `UsbAuthManager` 注册一个 `IUsbAuthEventsListener`，并将 Android 生命周期事件转换为 `setSystemState(...)` 调用——屏幕锁定/解锁、用户登录状态以及特殊修复/工厂模式分别映射为 `SCREEN_LOCKED`、`LOGGED_IN`、`BOOTED` 和 `SET_UP`（`UsbAuthManager.java` 中的 `onUpdateScreenLockedState`、`onUpdateLoggedInState`、`pinAuthorizationMode`）。
3. 当守护进程要求时，`UsbAuthManager` 驱动 SystemUI 对话框，并在设备等待解锁时发布屏幕锁定提醒通知。

最终结果是一个单一的、由策略驱动的关卡，能够根据上下文自适应：在锁屏时被挑战的同一键盘，一旦所有者登录后就会被信任。
## 39.11 aoad 守护进程与 system/usb 分拆（Android 17）

### 39.11.1 新增顶级 USB 仓库

Android 17 从平台中切分出一个独立的 `system/usb` git 项目。其首个入住者是 **`aoad`**（用户态 Android Open Accessory 守护进程），它将 AOA 协议处理从内核的 `f_accessory` 驱动（以及框架原生代码 `system_server`）中迁移出来，放入一个与 FunctionFS 通信的独立进程中。仓库布局如下：

```
system/usb/
    aoa/
        aidl/   # android.hardware.usb.aoa interface
        daemon/ # aoad (C++)
    tests/      # host-side stability tests moved here from CTS
```

`aoad`（`system/usb/aoa/daemon/main.cpp`）是一个 C++ 二进制程序，它将自己注册为 `aoad` 的 Binder 服务。其 `aoad.rc`（`system/usb/aoa/daemon/aoad.rc`）将服务设为 `disabled`，以 `user system` / `group system usb uhid` 身份运行，seclabel 为 `u:r:aoad:s0`，通过属性触发器 `ro.usb.userspace.aoa.enabled=true` 启动——与 `UsbDeviceManager` 在决定是否使用用户态 AOA 时检查的属性相同（第 39.7.5 节）。

### 39.11.2 IUsbAoa 接口

该守护进程实现了 `android.hardware.usb.aoa.IUsbAoa`（`system/usb/aoa/aidl/android/hardware/usb/aoa/IUsbAoa.aidl`）：

```
interface IUsbAoa {
    void setCallback(in IUsbAoaCallback callback);
    AoaInitializationStatus getInitializationStatus();
    ParcelFileDescriptor openAccessory();
    ParcelFileDescriptor openAccessoryForInputStream();
    ParcelFileDescriptor openAccessoryForOutputStream();
    int getMaxPacketSize();
    AccessoryMetadata getAccessoryStrings();
    boolean isStartRequested();
}
```

单向接口 `IUsbAoaCallback` 通过 `onAccessoryStateChanged(in AccessoryHandshakeState state)` 报告握手进度。`AccessoryHandshakeState` 枚举与 AOA 控制请求对应：`UNKNOWN = 0`，`GET_PROTOCOL = 1`，`SEND_STRING = 2`，`START = 3`。`AccessoryMetadata` 携带六组 AOA 字符串（制造商、型号、描述、版本、URI、序列号），`AoaInitializationStatus` 报告 FunctionFS 目录是否存在，以及一个 `openControlResult` 代码，框架据此判断切换是否成功。

### 39.11.3 守护进程的功能

`aoad` 持有 AOA 小工具（gadget）的 FunctionFS 端点。启动时，`UsbAoaService::initialize()`（`system/usb/aoa/daemon/UsbAoaService.cpp`）检查 FunctionFS 目录，打开配件控制端点，成功后将启动一个监控线程。端点路径和 USB 描述符（厂商特定类/子类、全速/高速/超高速变体）位于 `system/usb/aoa/daemon/AoaDescriptors.h` 中。

```mermaid
graph TD
    subgraph "USB Host (Accessory)"
        ACC["Car dock / controller<br/>(USB host)"]
    end

    subgraph "aoad (system/usb)"
        VCRM["VendorControlRequestMonitor<br/>(epoll on ctrl ep0)"]
        SVC["UsbAoaService<br/>(IUsbAoa)"]
        BRIDGE["AccessoryLegacyBridgeThread<br/>(Linux AIO data pump)"]
    end

    subgraph "FunctionFS"
        EP0C["ctrl ep0<br/>(vendor control requests)"]
        EP12["aoa ep1/ep2<br/>(bulk IN/OUT)"]
    end

    subgraph "system_server"
        UDM3["UsbDeviceManager"]
        APP3["App socket FD"]
    end

    ACC -->|"GET_PROTOCOL / SEND_STRING / START"| EP0C
    EP0C --> VCRM
    VCRM -->|"notifyStateChange()"| SVC
    SVC -->|"IUsbAoaCallback"| UDM3
    UDM3 -->|"openAccessory()"| SVC
    SVC --> BRIDGE
    BRIDGE <--> EP12
    BRIDGE <-->|"socketpair FD"| APP3
```

两个工作组件负责实际任务：

- **`VendorControlRequestMonitor`**（`system/usb/aoa/daemon/VendorControlRequestMonitor.cpp`）通过 epoll 监听 FunctionFS 控制端点（`ep0`），并解码 AOA 厂商 `bRequest` 码——`ACCESSORY_GET_PROTOCOL`（51）、`ACCESSORY_SEND_STRING`（52）、`ACCESSORY_START`（53），以及 HID-over-AOA 指令集（54-57）和 `ACCESSORY_SET_AUDIO_MODE`（58）。随着握手推进，它会回调至服务，服务则触发 `onAccessoryStateChanged`。它还通过 `/dev/uhid` 注册 AOA HID 配件（因此 `.rc` 文件中包含 `uhid` 组）。

- **`AccessoryLegacyBridgeThread`**（`system/usb/aoa/daemon/AccessoryLegacyBridgeThread.cpp`）是数据泵。`openAccessory()` 创建一个 `socketpair` 并生成该线程，用于在 FunctionFS 批量端点（使用 Linux AIO）与应用端套接字之间搬运字节。socketpair 的应用端以 `ParcelFileDescriptor` 形式返回给框架，保留了旧内核 `/dev/usb_accessory` 节点所提供的单一文件描述符（single-FD）配件流契约——这也是被称为“legacy bridge”的原因。

### 39.11.4 框架如何驱动 aoad

`UsbDeviceManager` 是消费者。当用户态 AOA 启用（标志位和 `ro.usb.userspace.aoa.enabled` 均已设置）时，`UsbDeviceManager.getUsbAoaService()` 查找 `aoad` 的 Binder 服务，通过 `IUsbAoaCallback.Stub` 调用 `setCallback(...)`，并链接到守护进程的死亡通知，以便在 `aoad` 崩溃时回退（参见 `frameworks/base/services/usb/java/com/android/server/usb/UsbDeviceManager.java` 中的 `IUsbAoa`/`IUsbAoaCallback` 导入和 `getUsbAoaService()`）。随后它使用 `getInitializationStatus()` 确认控制端点已打开，`openAccessory()` 获取传递给配件应用的数据文件描述符（data FD），以及 `getAccessoryStrings()` / `getMaxPacketSize()` 获取原本从内核读取的元数据。

关键在于，当切换成功后，`UsbDeviceManager` 会在内核版本低于 6.6 时禁用内核态 AOA 驱动（更新的内核会协调清楚），从而确保两种实现不会同时驱动小工具。如果 `aoad` 报告 `openControlResult` 失败，框架会将 `mEnableAoaUserspaceImplementation` 恢复为 `false`，并启用经典的内核路径——用户态路径是一种安全的升级方案，可顺利降级。针对该路径的主机侧稳定性测试现位于 `system/usb/tests/hostside/`，作为分拆的一部分从 CTS 中移出。

---
**注意**：输出时，`__CODE_...__` 和 `__MERMAID_...__` 等占位符保持原样未翻译。代码块和 Mermaid 图表未出现在原文中（仅占位符），因此无需额外处理。行内代码和文件路径均已保留。
## 39.12 DeviceAsWebcam：UVC 网络摄像头小工具（UVC Webcam Gadget）

函数表（第 39.3.5 节）中的 `UVC` 小工具函数使 Android 设备能够以标准 USB 网络摄像头的形式呈现给主机。驱动该功能的用户空间组件位于 `packages/services/DeviceAsWebcam/`——这是一个将设备自身摄像头通过 USB 流式传输的服务。当用户选择网络摄像头角色时，`UsbDeviceManager` 通过 `IUsbGadget` HAL 启动 `UVC` 小工具函数（与其他函数完全相同），内核的 `g_uvc` 驱动会暴露一个 V4L2 输出节点（`/dev/video*`），服务将帧写入该节点。

原生端（`packages/services/DeviceAsWebcam/interface/jni/UVCProvider.cpp`）打开该节点，通过其控制端点协商 UVC 格式和帧间隔，并将摄像头帧传输给主机；它从平台 Camera2 管线中拉取这些帧，而非重新实现捕获逻辑。因此，本章的小工具机制（ConfigFS、FunctionFS、`IUsbGadget` 函数位掩码）提供了 USB 传输，而 DeviceAsWebcam 提供了视频内容。关于帧如何在该服务上游被捕获，请参见第 64 章。

---
## 39.13 动手实践：亲身体验实验

### 39.13.1 探索 USB 状态机

实时监控 USB 状态变化：

```bash
# Watch USB state changes via logcat
adb logcat -s UsbDeviceManager:* UsbService:*

# Check current USB configuration
adb shell getprop sys.usb.config
adb shell getprop sys.usb.state
adb shell getprop sys.usb.controller

# Check persistent USB config
adb shell getprop persist.sys.usb.config
```

### 39.13.2 切换 USB 功能

```bash
# Switch to MTP mode
adb shell svc usb setFunctions mtp

# Switch to PTP mode
adb shell svc usb setFunctions ptp

# Switch to RNDIS (tethering)
adb shell svc usb setFunctions rndis

# Switch to MIDI mode
adb shell svc usb setFunctions midi

# Check current functions
adb shell svc usb getFunctions

# Reset USB gadget
adb shell svc usb resetUsbGadget
```

### 39.13.3 检查 USB HAL 状态

```bash
# Dump USB service state
adb shell dumpsys usb

# Check USB port status
adb shell dumpsys usb | grep -A 20 "USB Port State"

# Check HAL version
adb shell dumpsys usb | grep "hal version"

# List USB gadget HAL
adb shell service list | grep usb
```

### 39.13.4 ADB 协议探索

```bash
# Check ADB version and protocol
adb version

# List connected devices with details
adb devices -l

# Check device features
adb shell getprop ro.adb.secure
adb shell getprop service.adb.root
adb shell getprop ro.debuggable

# View ADB authentication keys
adb shell ls -la /data/misc/adb/

# Enable wireless ADB
adb tcpip 5555
adb connect <device-ip>:5555

# Check ADB transport speed
adb shell cat /config/usb_gadget/g1/UDC
```

### 39.13.5 测试文件传输性能

```bash
# Create a test file
dd if=/dev/urandom of=/tmp/testfile bs=1M count=100

# Push with timing
time adb push /tmp/testfile /data/local/tmp/

# Pull with timing
time adb pull /data/local/tmp/testfile /tmp/pulled_file

# Compare transfer speeds
# USB 2.0 HS: ~35-40 MB/s
# USB 3.x: ~100+ MB/s (device dependent)
```

### 39.13.6 从设备端探索 MTP

```bash
# Check MTP server status
adb shell dumpsys usb | grep -i mtp

# Monitor MTP operations
adb logcat -s MtpServer:* MtpService:*

# List MTP storage IDs
adb shell dumpsys media.mtp

# Check FunctionFS endpoints for MTP
adb shell ls -la /dev/usb-ffs/mtp/
```

### 39.13.7 USB 主机模式探索

```bash
# List connected USB devices (host mode)
adb shell cat /proc/bus/usb/devices 2>/dev/null || \
adb shell lsusb 2>/dev/null || \
adb shell "for f in /sys/bus/usb/devices/*/product; do \
    echo $(dirname $f): $(cat $f 2>/dev/null); done"

# Check USB host deny list
adb shell dumpsys usb | grep -A 5 "deny"

# Monitor USB host events
adb logcat -s UsbHostManager:*

# Examine USB descriptors of connected device
adb shell "dumpsys usb -dump-raw"
```

### 39.13.8 构建并测试 USB HAL 更改

```bash
# Build the default USB HAL
cd $AOSP_ROOT  # Navigate to the AOSP source tree
source build/envsetup.sh
lunch <target>

# Build USB HAL
m android.hardware.usb-service

# Build USB Gadget HAL
m android.hardware.usb.gadget-service

# Run USB VTS tests
atest VtsHalUsbV1_0TargetTest
atest VtsHalUsbGadgetV1_0TargetTest
```

### 39.13.9 通过 WiFi 配对进行 ADB

```bash
# On the device: Enable wireless debugging in Developer Options

# On the host: Pair with the device
adb pair <device-ip>:<pairing-port>
# Enter the 6-digit pairing code shown on device

# Connect after pairing
adb connect <device-ip>:<connection-port>

# Verify connection
adb devices -l
```

### 39.13.10 端口转发实验

```bash
# Forward local port to device port
adb forward tcp:8080 tcp:8080

# Reverse: forward device port to host port
adb reverse tcp:3000 tcp:3000

# List all forwards
adb forward --list
adb reverse --list

# Remove forwards
adb forward --remove tcp:8080
adb reverse --remove-all
```

### 39.13.11 调查 USB 配件模式

```bash
# Check accessory support
adb shell getprop ro.usb.ffs.ready
adb shell ls -la /dev/usb_accessory 2>/dev/null

# Monitor accessory events
adb logcat -s UsbDeviceManager:* | grep -i accessory

# Check AOA userspace implementation status
adb shell getprop ro.usb.userspace.aoa.enabled
```

### 39.13.12 使用 ftrace 追踪 USB 栈

```bash
# Enable USB tracing (requires root)
adb root
adb shell "echo 1 > /sys/kernel/debug/tracing/events/gadget/enable"
adb shell "echo 1 > /sys/kernel/debug/tracing/events/usb/enable"

# Plug/unplug USB cable, then read trace
adb shell cat /sys/kernel/debug/tracing/trace

# Disable tracing
adb shell "echo 0 > /sys/kernel/debug/tracing/events/gadget/enable"
adb shell "echo 0 > /sys/kernel/debug/tracing/events/usb/enable"
```

### 39.13.13 转储 ADB 协议流量

```bash
# Set ADB trace categories
export ADB_TRACE=all  # or: usb, transport, adb, packets

# Run adb with tracing enabled
ADB_TRACE=packets adb shell echo hello

# On device, enable adbd tracing
adb shell setprop persist.adb.trace_mask 0xffff
adb shell stop adbd && adb shell start adbd
```

### 39.13.14 探索 ConfigFS 配件配置

在支持 configfs 配件的设备上，可以直接检查 USB 配件配置：

```bash
# View the gadget configuration tree
adb shell ls -la /config/usb_gadget/

# Examine the primary gadget
adb shell ls -la /config/usb_gadget/g1/

# View gadget strings (manufacturer, product, serial)
adb shell cat /config/usb_gadget/g1/strings/0x409/manufacturer
adb shell cat /config/usb_gadget/g1/strings/0x409/product
adb shell cat /config/usb_gadget/g1/strings/0x409/serialnumber

# View VID/PID
adb shell cat /config/usb_gadget/g1/idVendor
adb shell cat /config/usb_gadget/g1/idProduct

# View active configuration
adb shell ls /config/usb_gadget/g1/configs/b.1/
adb shell cat /config/usb_gadget/g1/configs/b.1/strings/0x409/configuration

# View active functions (symlinks)
adb shell ls -la /config/usb_gadget/g1/configs/b.1/ | grep "^l"

# View available functions
adb shell ls /config/usb_gadget/g1/functions/

# View the UDC (USB Device Controller)
adb shell cat /config/usb_gadget/g1/UDC
```

### 39.13.15 监控 USB Type-C 端口状态

```bash
# View Type-C port information
adb shell dumpsys usb | grep -A 30 "USB Port State"

# Monitor Type-C sysfs
adb shell ls /sys/class/typec/
adb shell cat /sys/class/typec/port0/data_role 2>/dev/null
adb shell cat /sys/class/typec/port0/power_role 2>/dev/null
adb shell cat /sys/class/typec/port0/port_type 2>/dev/null

# Check USB Power Delivery status
adb shell cat /sys/class/typec/port0/power_operation_mode 2>/dev/null

# Watch for UEvents (requires root)
adb root
adb shell udevadm monitor --kernel --subsystem-match=typec 2>/dev/null || \
    adb shell "cat /dev/uevent_monitor 2>/dev/null" || \
    echo "Use logcat to monitor UEvents"
```

### 39.13.16 基准测试 USB 数据吞吐量

```bash
# Test raw ADB transfer speed
dd if=/dev/zero bs=1M count=256 > /tmp/zero_256m

# Push benchmark
echo "Push benchmark:"
time adb push /tmp/zero_256m /data/local/tmp/benchmark

# Pull benchmark
echo "Pull benchmark:"
time adb pull /data/local/tmp/benchmark /tmp/benchmark_pull

# Clean up
adb shell rm /data/local/tmp/benchmark
rm /tmp/zero_256m /tmp/benchmark_pull

# Check USB speed from device perspective
adb shell dumpsys usb | grep -i speed
adb shell cat /sys/class/udc/*/current_speed 2>/dev/null
```

### 39.13.17 探索 ADB 密钥管理

```bash
# View authorized keys on device
adb shell cat /data/misc/adb/adb_keys

# View your ADB public key on host
cat ~/.android/adbkey.pub

# View the RSA key fingerprint
openssl rsa -in ~/.android/adbkey -pubout 2>/dev/null | \
    openssl md5 -c

# Revoke all USB debugging authorizations (on device)
adb shell settings put global development_settings_enabled 0
# Or via Settings > Developer Options > Revoke USB debugging authorizations
```

### 39.13.18 编写简单的 USB 主机应用程序

创建一个能枚举 USB 设备的最小化应用程序：

```java
// USB enumeration activity
public class UsbEnumerator extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        UsbManager usbManager = getSystemService(UsbManager.class);
        HashMap<String, UsbDevice> deviceList = usbManager.getDeviceList();

        for (UsbDevice device : deviceList.values()) {
            Log.i("USB", String.format("Device: %s", device.getDeviceName()));
            Log.i("USB", String.format("  VID:PID = %04x:%04x",
                    device.getVendorId(), device.getProductId()));
            Log.i("USB", String.format("  Manufacturer: %s",
                    device.getManufacturerName()));
            Log.i("USB", String.format("  Product: %s",
                    device.getProductName()));
            Log.i("USB", String.format("  Class: 0x%02x Subclass: 0x%02x",
                    device.getDeviceClass(), device.getDeviceSubclass()));

            for (int i = 0; i < device.getConfigurationCount(); i++) {
                UsbConfiguration config = device.getConfiguration(i);
                Log.i("USB", String.format("  Config %d: %d interfaces",
                        i, config.getInterfaceCount()));

                for (int j = 0; j < config.getInterfaceCount(); j++) {
                    UsbInterface iface = config.getInterface(j);
                    Log.i("USB", String.format(
                            "    Interface %d: class=0x%02x endpoints=%d",
                            j, iface.getInterfaceClass(),
                            iface.getEndpointCount()));
                }
            }
        }
    }
}
```

### 39.13.19 调试 USB 连接问题

常见的 USB 调试技术：

```bash
# Check if USB is properly initialized
adb shell getprop sys.usb.state
adb shell getprop sys.usb.config
adb shell getprop init.svc.adbd

# Verify FunctionFS is available
adb shell ls -la /dev/usb-ffs/

# Check kernel USB messages
adb shell dmesg | grep -i usb | tail -30

# View USB controller information
adb shell cat /sys/class/udc/*/state 2>/dev/null
adb shell cat /sys/class/udc/*/device/uevent 2>/dev/null

# Reset USB gadget (if functions are stuck)
adb shell svc usb resetUsbGadget

# Force ADB restart
adb kill-server
adb start-server
adb devices
```

### 39.13.20 检查 MTP 对象树

```bash
# Use Android's mtp-send/receive tools (if available)
# Or monitor MTP operations via logcat:
adb logcat -s MtpServer:V MtpDatabase:V MtpService:V

# In another terminal, connect the device as MTP to a computer
# and browse files -- watch the MTP operations in logcat

# Common MTP operation codes to watch for:
# 0x1001 = GET_DEVICE_INFO
# 0x1002 = OPEN_SESSION
# 0x1007 = GET_OBJECT_HANDLES
# 0x1008 = GET_OBJECT_INFO
# 0x1009 = GET_OBJECT (file download)
# 0x100D = SEND_OBJECT (file upload)
# 0x100B = DELETE_OBJECT
```

### 39.13.21 检查 USB 主机设备授权

在启用了 `enable_usb_host_authorization` 的构建（桌面/大屏形态）上，检查新的守护进程和策略：

```bash
# Is the usb_auth daemon running?
adb shell service list | grep usb_auth
adb shell ps -A | grep usbauthservice

# View the deployed authorization policies
adb shell cat /etc/usb_auth/policy.conf
adb shell cat /etc/usb_auth/interactive_policy.conf

# Watch authorization decisions as the system state changes
adb logcat -s UsbAuthManager:* usbauthservice:*

# A device's kernel authorization gate (1 = authorized, 0 = blocked/deferred)
adb shell cat /sys/bus/usb/devices/1-1/authorized 2>/dev/null
```

### 39.13.22 检查用户空间 AOA 守护进程

```bash
# Is userspace AOA selected on this device?
adb shell getprop ro.usb.userspace.aoa.enabled

# Is the aoad daemon registered?
adb shell service list | grep aoad

# Watch the AOA handshake driven by aoad
adb logcat -s UsbDeviceManager:* aoad:*

# FunctionFS endpoints aoad uses for the accessory control + bulk paths
adb shell ls -la /dev/usb-ffs/ctrl/ 2>/dev/null
adb shell ls -la /dev/usb-ffs/aoa/ 2>/dev/null
```

---
## 摘要

本章完整追溯了 AOSP 中的 USB、ADB 和 MTP 协议栈：

**USB 框架（第 39.1 节）**：`UsbService` 通过专门的子管理器协调 USB 操作。`UsbManager` 提供公共 API，而服务则将任务委托给 `UsbDeviceManager`（设备（gadget）模式）、`UsbHostManager`（主机模式）和 `UsbPortManager`（Type-C 端口）。

**UsbDeviceManager（第 39.2 节）**：一个复杂的状态机基于消息机制管理 USB 设备（gadget）功能切换。它协调屏幕锁定状态、用户偏好、内核 UEvent 事件以及 gadget HAL，并采用精心设计的防抖动逻辑处理功能切换过程中瞬时的断开/重连事件。

**USB HAL（第 39.3 节）**：两个 AIDL 接口——`IUsb`（端口管理）和 `IUsbGadget`（gadget 配置）——抽象了供应商特定的 USB 硬件。HAL 报告全面的端口状态，包括 Type-C 角色、污染物检测、合规性警告和 DisplayPort 备选模式。

**ADB 架构（第 39.4 节）**：三组件 ADB 架构（客户端、服务器、守护进程）通过 USB 或 TCP 上的简单消息协议进行通信。基于 RSA 的身份验证确保连接安全，功能协商使协议能够演进。

**ADB 命令（第 39.5 节）**：Shell v2 协议复用 stdin/stdout/stderr。文件同步 v2 支持压缩（Brotli、LZ4、Zstd）。ABB 提供基于 Binder 的快速服务访问。端口转发实现双向隧道。

**MTP 服务（第 39.6 节）**：MTP 协议栈横跨原生代码（`frameworks/av/media/mtp/`）和 Java 服务（`packages/services/Mtp/`）。Android 通过直接文件 I/O 操作扩展标准 MTP，并使用 FunctionFS 实现高性能 USB 传输。

**USB 配件模式（第 39.7 节）**：AOA 协议允许外部 USB 主机通过定义的握手序列与 Android 应用通信。AOAv2 增加了音频流。一个新的用户空间 AOA 实现提供了超出内核驱动程序的灵活性。

**USB 主机模式（第 39.8 节）**：`UsbHostManager` 通过 JNI 原生代码监控 USB 总线，解析设备描述符并维护拒绝列表。权限模型要求用户明确同意应用访问 USB 设备。

**USB 主机设备授权（第 39.10 节）**：Android 17 增加了桌面/大屏幕安全加固层。一个新的 Rust 守护进程（`usbauthservice`，服务名 `usb_auth`）根据系统状态（已启动、已登录、屏幕锁定、已设置）评估每个连接的主机设备，并针对声明性策略进行匹配，然后写入内核的 sysfs `authorized` 节点以允许、拒绝或延迟设备，或请求框架（`UsbAuthManager` + SystemUI 对话框）提示用户。

**aoad 守护进程（第 39.11 节）**：AOA 协议处理从内核和 `system_server` 中移出，进入新的 `system/usb` 仓库中的一个独立 C++ 守护进程 `aoad`，暴露 `android.hardware.usb.aoa.IUsbAoa`。它监控 FunctionFS 控制端点以进行 AOA 握手，并将批量端点桥接到面向应用的文件描述符，`UsbDeviceManager` 通过一个标志和 `ro.usb.userspace.aoa.enabled` 属性控制切换。

### 关键源码路径参考

| 组件 | 路径 |
|------|------|
| USB 公共 API | `frameworks/base/core/java/android/hardware/usb/` |
| USB 系统服务 | `frameworks/base/services/usb/java/com/android/server/usb/` |
| USB HAL (AIDL) | `hardware/interfaces/usb/aidl/` |
| USB Gadget HAL | `hardware/interfaces/usb/gadget/aidl/` |
| ADB 模块 | `packages/modules/adb/` |
| ADB 守护进程 | `packages/modules/adb/daemon/` |
| ADB 客户端 | `packages/modules/adb/client/` |
| MTP 原生库 | `frameworks/av/media/mtp/` |
| MTP 服务 | `packages/services/Mtp/` |
| USB 主机认证守护进程 | `frameworks/native/services/usbauthservice/` |
| USB 认证 AIDL | `frameworks/base/core/java/android/hardware/usb/IUsbAuthManager.aidl` |
| USB 认证框架桥接 | `frameworks/base/services/usb/java/com/android/server/usb/UsbAuthManager.java` |
| 用户空间 AOA 守护进程 (aoad) | `system/usb/aoa/daemon/` |
| AOA AIDL | `system/usb/aoa/aidl/android/hardware/usb/aoa/` |