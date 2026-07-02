# 第 52 章：CompanionDeviceManager 与虚拟设备

Android 的 CompanionDeviceManager（CDM）与 VirtualDeviceManager（VDM）构成了一种分层基础设施，使手机能够与外部硬件（智能手表、平板电脑、车载头部单元、PC，甚至 AR 眼镜）配对，并将这些设备作为一级计算界面呈现。CDM 管理设备关联的生命周期、存在检测、安全传输通道以及跨设备数据同步。VDM 构建在 CDM 关联之上，允许远程伴侣设备托管虚拟显示屏、虚拟输入设备、虚拟传感器、虚拟摄像头和虚拟音频管线——实际上是将整个 Android 体验投射到外部硬件上。

本章从最初的 BLE/蓝牙发现握手开始，一直到运行中的虚拟显示屏（支持触摸事件注入和音频流重路由），详细讲解两个系统的完整服务端实现。

所有源路径均相对于 AOSP 源代码树的根目录。

---
## 52.1 CompanionDeviceManager 架构

### 52.1.1 服务概述

服务端入口点为 `CompanionDeviceManagerService`，位于：

```
frameworks/base/services/companion/java/com/android/server/companion/
    CompanionDeviceManagerService.java
```

此文件（Android 17 中约 1,154 行）充当协调者。它并非自行实现所有功能，而是将工作委托给一组专门的处理器和管理器，每个都位于自己的子包中：

| 子包                    | 核心类                              | 职责                                     |
|------------------------|-----------------------------------|------------------------------------------|
| `association/`         | `AssociationRequestsProcessor`    | 处理传入的关联请求                           |
| `association/`         | `AssociationStore`                | 关联记录的增删改查                           |
| `association/`         | `DisassociationProcessor`         | 解除关联及角色清理                           |
| `devicepresence/`      | `DevicePresenceProcessor`         | 蓝牙低功耗（BLE）/蓝牙（BT）存在监控          |
| `transport/`           | `CompanionTransportManager`       | 附加/分离数据传输通道                        |
| `securechannel/`       | `SecureChannel`                   | 基于 UKEY2 的加密通道                       |
| `datatransfer/`        | `SystemDataTransferProcessor`     | 跨设备权限同步                              |
| `datatransfer/contextsync/` | `CrossDeviceSyncController`  | 通话元数据同步                              |
| `datatransfer/continuity/`  | `TaskContinuityManagerService` | 设备间任务接续                              |
| `datasync/`            | `DataSyncProcessor`               | 通用元数据同步                              |
| `actionrequest/`       | `ActionRequestProcessor`           | 应用驱动的操作请求                          |
| `devicetrust/`         | `TrustedDeviceProcessor`           | 可信设备密钥交换（Android 17）              |
| `powerexemption/`      | `CompanionExemptionProcessor`      | 电源和自动撤销豁免（Android 17）            |
| `virtual/`             | `VirtualDeviceManagerService`      | 虚拟设备创建与管理                          |

`devicetrust/` 和 `powerexemption/` 包是 Android 17 新增的，详见第 52.7 节；`actionrequest/` 包已在 Android 16 中提供，并在 17 中增加了更多结果常量。`CompanionDeviceManagerService` 还持有一个顶层 `BackupRestoreProcessor`，用于在设备迁移时备份和恢复关联。

下面的类图展示了 `CompanionDeviceManagerService` 如何协调其委托组件：

```mermaid
classDiagram
    class CompanionDeviceManagerService {
        -AssociationStore mAssociationStore
        -AssociationRequestsProcessor mAssociationRequestsProcessor
        -DisassociationProcessor mDisassociationProcessor
        -DevicePresenceProcessor mDevicePresenceProcessor
        -CompanionTransportManager mTransportManager
        -SystemDataTransferProcessor mSystemDataTransferProcessor
        -DataSyncProcessor mDataSyncProcessor
        -ActionRequestProcessor mActionRequestProcessor
        -TrustedDeviceProcessor mTrustedDeviceProcessor
        -CompanionExemptionProcessor mCompanionExemptionProcessor
        -BackupRestoreProcessor mBackupRestoreProcessor
        +associate()
        +disassociate()
        +attachSystemDataTransport()
        +detachSystemDataTransport()
        +sendMessage()
        +enableSystemDataSync()
        +requestAction()
    }

    class AssociationStore {
        -Map~Integer,AssociationInfo~ mIdToAssociationMap
        -AssociationDiskStore mDiskStore
        +addAssociation()
        +updateAssociation()
        +removeAssociation()
        +getAssociations()
    }

    class CompanionTransportManager {
        -SparseArray~Transport~ mTransports
        +attachSystemDataTransport()
        +detachSystemDataTransport()
        +sendMessage()
    }

    class DevicePresenceProcessor {
        +onBleCompanionDeviceFound()
        +onBtCompanionDeviceConnected()
        +onSelfManagedDeviceConnected()
    }

    CompanionDeviceManagerService --> AssociationStore
    CompanionDeviceManagerService --> CompanionTransportManager
    CompanionDeviceManagerService --> DevicePresenceProcessor
    CompanionDeviceManagerService --> AssociationRequestsProcessor
    CompanionDeviceManagerService --> DisassociationProcessor
    AssociationRequestsProcessor --> AssociationStore
    DisassociationProcessor --> AssociationStore
    DisassociationProcessor --> CompanionTransportManager
```

处理器字段在 `CompanionDeviceManagerService` 中一起声明（参见 `frameworks/base/services/companion/java/com/android/server/companion/CompanionDeviceManagerService.java` 第 154-170 行），并在构造函数（第 200-236 行）中建立连接。每个处理器接收共享的 `AssociationStore` 和 `CompanionTransportManager`，以便所有处理器观察同一组关联和相同的传输通道。

### 52.1.2 权限模型

伴侣设备管理器（CDM）实施严格的权限模型。关键权限在 `CompanionDeviceManagerService.java` 顶部以静态导入方式声明：

```java
import static android.Manifest.permission.ACCESS_COMPANION_INFO;
import static android.Manifest.permission.ACCESS_COMPANION_MESSAGE_PCC;
import static android.Manifest.permission.ASSOCIATE_COMPANION_DEVICES;
import static android.Manifest.permission.BLUETOOTH_CONNECT;
import static android.Manifest.permission.DELIVER_COMPANION_MESSAGES;
import static android.Manifest.permission.MANAGE_COMPANION_DEVICES;
import static android.Manifest.permission.REQUEST_COMPANION_SELF_MANAGED;
import static android.Manifest.permission.REQUEST_OBSERVE_COMPANION_DEVICE_PRESENCE;
import static android.Manifest.permission.USE_COMPANION_TRANSPORTS;
```

来源：
`frameworks/base/services/companion/java/com/android/server/companion/CompanionDeviceManagerService.java`，第 20-28 行。

这些权限对应不同的能力：

- **ASSOCIATE_COMPANION_DEVICES**——创建任何新关联所需。
- **REQUEST_COMPANION_SELF_MANAGED**——自管理关联（应用管理传输而非依赖基于 MAC 地址的存在性）所需。
- **REQUEST_OBSERVE_COMPANION_DEVICE_PRESENCE**——注册存在性回调（伴侣设备出现或消失时的 BLE/BT 通知）所需。
- **USE_COMPANION_TRANSPORTS**——附加系统数据传输通道（文件描述符）以进行跨设备消息传递所需。
- **DELIVER_COMPANION_MESSAGES**——通过 CDM 传输发送消息所需。
- **MANAGE_COMPANION_DEVICES**——用于 shell 命令和管理操作的系统级权限。
- **ACCESS_COMPANION_INFO**——查询其他用户的伴侣信息所需。
- **ACCESS_COMPANION_MESSAGE_PCC**——Android 17 新增；限制对用于可信设备和 AI 代理流的私有计算核心（Private Compute Core）消息路径的访问。

### 52.1.3 启动顺序

`CompanionDeviceManagerService` 是一个 `SystemService`，参与标准的服务器启动生命周期。在 `onBootPhase()` 期间，该服务：

1. 通过 `AssociationStore.refreshCache()` 从磁盘读取持久化的关联数据。
2. 初始化 `DevicePresenceProcessor` 以开始监控 BLE/BT 连接。
3. 向 `CompanionTransportManager` 注册以获取传输生命周期事件。
4. 设置 `CrossDeviceSyncController` 用于通话元数据同步。
5. 初始化 `SystemDataTransferProcessor` 用于权限同步。

关联数据存储在设备加密（Device Encrypted，DE）存储中，因此在用户解锁设备之前即可使用。这在 `AssociationStore.refreshCache()` 实现中有明确说明：

```java
// The data is stored in DE directories, so we can read the data for all users now
// (which would not be possible if the data was stored to CE directories).
Map<Integer, Associations> userToAssociationsMap =
        mDiskStore.readAssociationsByUsers(userIds);
```

来源：
`frameworks/base/services/companion/java/com/android/server/companion/association/AssociationStore.java`，第 177-180 行（位于第 164 行的 `refreshCache()` 方法内）。

### 52.1.4 内部 Binder 存根

实际的 IPC 端点是 `CompanionDeviceManagerService` 的内部类 `CompanionDeviceManagerImpl`。此类扩展 `ICompanionDeviceManager.Stub`，并将每个 Binder 调用路由到相应的处理器。例如，`associate()` 调用：

1. 验证调用者的身份和权限。
2. 委托给 `AssociationRequestsProcessor.processNewAssociationRequest()`。

类似地，`disassociate()` 路由到 `DisassociationProcessor.disassociate()`。

该服务还通过 `CompanionDeviceManagerServiceInternal` 发布内部 API，其他系统服务可通过 `LocalServices` 访问：

```
frameworks/base/services/companion/java/com/android/server/companion/
    CompanionDeviceManagerServiceInternal.java
```

### 52.1.5 Shell 命令接口

为便于调试和测试，CDM 通过以下方式暴露 shell 命令：

```
frameworks/base/services/companion/java/com/android/server/companion/
    CompanionDeviceShellCommand.java
```

这支持如下操作：

```bash
adb shell cmd companiondevice list 0
adb shell cmd companiondevice associate --userId 0 --package com.example.app \
    --mac AA:BB:CC:DD:EE:FF
adb shell cmd companiondevice disassociate 0 com.example.app AA:BB:CC:DD:EE:FF
```

---
## 52.2 设备关联与发现

### 52.2.1 关联数据模型

每个 companion 设备关系由一个 `AssociationInfo` 对象表示。
`AssociationInfo.Builder` 通过 `AssociationRequestsProcessor.createAssociation()` 暴露其字段：

```java
final AssociationInfo association =
        new AssociationInfo.Builder(id, userId, packageName)
                .setDeviceMacAddress(macAddress)
                .setDisplayName(displayName)
                .setDeviceProfile(deviceProfile)
                .setAssociatedDevice(associatedDevice)
                .setSelfManaged(selfManaged)
                .setNotifyOnDeviceNearby(false)
                .setRevoked(false)
                .setPending(false)
                .setTimeApproved(timestamp)
                .setLastTimeConnected(Long.MAX_VALUE)
                .setSystemDataSyncFlags(0)
                .setTransportFlags(transportFlags)
                .setDeviceIcon(deviceIcon)
                .setDeviceId(null)
                .setPackagesToNotify(null)
                .setMetadata(new PersistableBundle())
                .setExtraPermissions(extraPermissions)
                .setRemoteAiAgentSupported(isRemoteAiAgentSupported)
                .build();
```

来源：
`frameworks/base/services/companion/java/com/android/server/companion/association/AssociationRequestsProcessor.java`，第 335-355 行。

后两个 setter 是 Android 17 新增的：`setExtraPermissions()` 携带一个与关联绑定的可选权限集，`setRemoteAiAgentSupported()` 记录 companion 设备是否能够托管远程 AI 代理（用于第 52.8 节中的计算机控制流程）。该值从 `AssociationRequest.isRemoteAiAgentSupported()` 流入。

关键字段：

| 字段                      | 用途                                                         |
|---------------------------|--------------------------------------------------------------|
| `id`                      | 唯一整数标识符，单调递增                                      |
| `userId`                  | 拥有此关联的 Android 用户                                    |
| `packageName`             | companion 应用的包名                                          |
| `deviceMacAddress`        | 用于基于硬件存在检测的 MAC 地址                              |
| `displayName`             | companion 设备的人类可读名称                                  |
| `deviceProfile`           | 基于角色的配置文件（手表、眼镜、应用流式传输等）            |
| `selfManaged`             | 若为 true，应用管理传输；不进行基于 MAC 的监控               |
| `revoked`                 | 若为 true，关联正在等待最终清理                               |
| `systemDataSyncFlags`     | 控制同步哪些系统数据的位掩码                                   |
| `transportFlags`          | 控制传输行为的标志位                                           |
| `deviceId`                | 可选的 `DeviceId`，包含自定义 ID 和 MAC 地址                 |
| `extraPermissions`        | Android 17：与设备关联的额外权限                              |
| `remoteAiAgentSupported`  | Android 17：companion 设备是否能够托管远程 AI 代理            |

### 52.2.2 设备配置文件

设备配置文件决定授予 companion 应用的权限和角色。需要用户确认的配置文件定义在 `AssociationRequestsProcessor` 中：

```java
private static final Set<String> DEVICE_PROFILES_WITH_REQUIRED_CONFIRMATION = new ArraySet<>(
        Arrays.asList(
                AssociationRequest.DEVICE_PROFILE_APP_STREAMING,
                AssociationRequest.DEVICE_PROFILE_NEARBY_DEVICE_STREAMING));
```

来源：
`frameworks/base/services/companion/java/com/android/server/companion/association/AssociationRequestsProcessor.java`，第 144-147 行。

完整的设备配置文件集包括：

- **DEVICE_PROFILE_WATCH** —— 智能手表 companion
- **DEVICE_PROFILE_GLASSES** —— 增强现实/虚拟现实眼镜
- **DEVICE_PROFILE_APP_STREAMING** —— 远程显示/应用流式传输
- **DEVICE_PROFILE_NEARBY_DEVICE_STREAMING** —— 附近设备投影
- **DEVICE_PROFILE_AUTOMOTIVE_PROJECTION** —— 汽车中控投影
- **DEVICE_PROFILE_COMPUTER** —— 台式机/笔记本 companion
- **DEVICE_PROFILE_WEARABLE_SENSING** —— 可穿戴健康/传感器设备
- **DEVICE_PROFILE_VIRTUAL_DEVICE** —— 受限的虚拟设备角色（`android.app.role.COMPANION_DEVICE_VIRTUAL_DEVICE`）
- **DEVICE_PROFILE_FITNESS_TRACKER** —— 健身手环/追踪器 companion（标志 `FLAG_BAND_DEVICE_PROFILE`）
- **DEVICE_PROFILE_MEDICAL** —— 医疗设备 companion（标志 `FLAG_ENABLE_MEDICAL_PROFILE`）

最后两个是在 Android 16 和 17 中都存在的标志门控配置文件；它们保留在各自的 aconfig 标志之后，而不是作为 17 版的新增内容。两者均在 `frameworks/base/core/java/android/companion/AssociationRequest.java` 中声明，每个都通过指向 `frameworks/base/core/java/android/companion/flags.aconfig` 中 aconfig 标志的 `@FlaggedApi` 注解进行保护：`DEVICE_PROFILE_FITNESS_TRACKER` 映射到角色字符串 `android.app.role.COMPANION_DEVICE_FITNESS_TRACKER`，而 `DEVICE_PROFILE_MEDICAL` 映射到 `android.app.role.COMPANION_DEVICE_MEDICAL`。

每个配置文件映射到一个 Android 角色。创建关联时，companion 应用会自动获得相应的角色（如果尚未拥有）：

```java
addRoleHolderForAssociation(mContext, association, success -> {
    if (success) {
        Slog.i(TAG, "Added " + deviceProfile + " role to userId="
                + association.getUserId() + ", packageName="
                + association.getPackageName());
        mAssociationStore.addAssociation(association);
        sendCallbackAndFinish(association, callback, resultReceiver);
    } else {
        Slog.e(TAG, "Failed to add u" + association.getUserId()
                + "\\" + association.getPackageName()
                + " to the list of " + deviceProfile + " holders.");
        sendCallbackAndFinish(null, callback, resultReceiver);
    }
});
```

来源：
`AssociationRequestsProcessor.java`，第 390-403 行。

每个配置文件的角色到权限的映射位于 `frameworks/base/services/companion/java/com/android/server/companion/utils/RolesUtils.java` 中。Android 17 的两个配置文件在那里以不同方式处理。
`DEVICE_PROFILE_FITNESS_TRACKER` 是一个*角色别名*：一个 `ROLE_ALIASES` 映射将其指向 `DEVICE_PROFILE_WATCH`，因此健身追踪器重用手表角色及其权限集（通知、电话、通话记录、短信、联系人、日历、附近设备、媒体输出），而不是定义单独的角色。
`DEVICE_PROFILE_MEDICAL` 是它自己的角色，在 `PROFILE_PERMISSION_SETS` 中拥有更窄的权限集：发布通知、附近设备、安排精确闹钟以及绕过免打扰模式，这反映了医疗 companion 需要传递关键警报，但不需要手表获得的那种广泛消息访问权限。

### 52.2.3 关联流程

关联过程有两种变体：**完整流程**（带有 UI）和**无 UI 流程**（用于自管理关联）。`AssociationRequestsProcessor` 的 Javadoc 解释了这两者：

```mermaid
sequenceDiagram
    participant App as Companion App
    participant CDM as CompanionDeviceManagerService
    participant ARP as AssociationRequestsProcessor
    participant UI as CompanionAssociationActivity
    participant Store as AssociationStore

    App->>CDM: associate(AssociationRequest, callback)
    CDM->>ARP: processNewAssociationRequest()
    ARP->>ARP: enforcePermissions()

    alt Self-managed, no confirmation needed
        ARP->>Store: addAssociation()
        ARP->>App: callback.onAssociationCreated()
    else Requires user confirmation
        ARP->>App: callback.onAssociationPending(PendingIntent)
        App->>UI: Launch PendingIntent
        UI->>UI: BLE/WiFi/BT Discovery
        UI->>UI: User selects device
        UI->>ARP: ResultReceiver(APPROVED, macAddress)
        ARP->>ARP: enforcePermissions() again
        ARP->>Store: addAssociation()
        ARP->>App: callback.onAssociationCreated()
    end
```

`processNewAssociationRequest()` 中的完整流程实现：

```java
public void processNewAssociationRequest(@NonNull AssociationRequest request,
        @NonNull String packageName, @UserIdInt int userId,
        @NonNull IAssociationRequestCallback callback) {
    // 1. Enforce permissions and other requirements.
    enforcePermissionForCreatingAssociation(mContext, request, packageUid);
    enforceUsesCompanionDeviceFeature(mContext, userId, packageName);

    // 2a. Check if association can be created without launching UI
    if (request.isSelfManaged() && !request.isForceConfirmation()
            && !DEVICE_PROFILES_WITH_REQUIRED_CONFIRMATION.contains(request.getDeviceProfile())
            && !willAddRoleHolder(request, packageName, userId)) {
        createAssociationAndNotifyApplication(request, packageName, userId,
                /* macAddress */ null, callback, /* resultReceiver */ null);
        return;
    }
    // ...
    // 2b. Build a PendingIntent for launching the confirmation UI
    request.setSkipPrompt(mayAssociateWithoutPrompt(packageName, userId));
    // ...
}
```

来源：
`AssociationRequestsProcessor.java`，第 171-249 行（权限辅助方法 `enforcePermissionForCreatingAssociation` 和 `enforceUsesCompanionDeviceFeature` 是从 `com.android.server.companion.utils.PermissionsUtils` 和 `PackageUtils` 静态导入的，这是 Android 17 引入的代码重构）。

### 52.2.4 速率限制

无 UI 关联路径内置了速率限制以防止滥用：

```java
private static final int ASSOCIATE_WITHOUT_PROMPT_MAX_PER_TIME_WINDOW = 5;
private static final long ASSOCIATE_WITHOUT_PROMPT_WINDOW_MS = 60 * 60 * 1000; // 60 min
```

`mayAssociateWithoutPrompt()` 方法检查该包在过去 60 分钟内创建了多少个关联。如果计数超过 5，则强制执行提示：

```java
if (++recent >= ASSOCIATE_WITHOUT_PROMPT_MAX_PER_TIME_WINDOW) {
    Slog.w(TAG, "Too many associations: " + packageName + " already "
            + "associated " + recent + " devices within the last "
            + ASSOCIATE_WITHOUT_PROMPT_WINDOW_MS + "ms");
    return false;
}
```

来源：
`AssociationRequestsProcessor.java`，第 534-555 行（常量在第 140-141 行声明）。

### 52.2.5 AssociationStore——持久化与变更通知

`AssociationStore` 是关联记录的中央 CRUD 接口。它维护一个内存缓存（`mIdToAssociationMap`），并通过 `AssociationDiskStore` 以磁盘存储为支持。

```
frameworks/base/services/companion/java/com/android/server/companion/association/
    AssociationStore.java
    AssociationDiskStore.java
    Associations.java
```

该存储支持两种类型的变更监听器：

1. **本地监听器（`OnChangeListener`）**——由其他服务端组件使用（DevicePresenceProcessor、TransportManager 等）。

2. **远程监听器（`IOnAssociationsChangedListener`）**——由应用通过 Binder 使用。

变更类型已枚举：

```java
public static final int CHANGE_TYPE_ADDED = 0;
public static final int CHANGE_TYPE_REMOVED = 1;
public static final int CHANGE_TYPE_UPDATED_ADDRESS_CHANGED = 2;
public static final int CHANGE_TYPE_UPDATED_ADDRESS_UNCHANGED = 3;
public static final int CHANGE_TYPE_UPDATED_DATA_SYNC_TYPES = 4;
```

来源：
`AssociationStore.java`，第 77-81 行。Android 17 添加了 `CHANGE_TYPE_UPDATED_DATA_SYNC_TYPES`，当每个关联的系统数据同步标志变更时触发（参见第 52.3.6 节的 DataSyncProcessor）。

通知逻辑区分地址变化和非地址变化更新。远程监听器仅被通知重大变更（添加、移除、地址变更），而不是次要的配置调整：

```java
// Do NOT notify when UPDATED_ADDRESS_UNCHANGED, which means a minor tweak in
// association's configs, which "listeners" won't (and shouldn't) be able to see.
if (changeType != CHANGE_TYPE_UPDATED_ADDRESS_UNCHANGED) {
    mRemoteListeners.broadcast((listener, callbackUserId) -> { ... });
}
```

来源：
`AssociationStore.java`，第 601-608 行。

写操作被分派到一个单线程执行器，以避免阻塞调用方：

```java
private void writeCacheToDisk(@UserIdInt int userId) {
    mExecutor.execute(() -> {
        Associations associations = new Associations();
        synchronized (mLock) {
            associations.setMaxId(mMaxId);
            associations.setAssociations(
                    CollectionUtils.filter(mIdToAssociationMap.values().stream().toList(),
                            a -> a.getUserId() == userId));
        }
        mDiskStore.writeAssociationsForUser(userId, associations);
    });
}
```

来源：
`AssociationStore.java`，第 325-336 行。

### 52.2.6 解除关联

`DisassociationProcessor` 处理用户发起的解除关联（通过 API）以及空闲自管理关联的自动清理。

```
frameworks/base/services/companion/java/com/android/server/companion/association/
    DisassociationProcessor.java
```

解除关联的原因会被记录以用于调试：

```java
public static final String REASON_REVOKED = "revoked";
public static final String REASON_SELF_IDLE = "self-idle";
public static final String REASON_SHELL = "shell";
public static final String REASON_LEGACY = "legacy";
public static final String REASON_API = "api";
public static final String REASON_PKG_DATA_CLEARED = "pkg-data-cleared";
```

来源：
`DisassociationProcessor.java`，第 71-76 行。

一个关键设计方面：如果触发解除关联时 companion 应用进程在前台，实际的移除会被延迟。关联被标记为“已吊销”（revoked），并注册一个 `OnUidImportanceListener`。当进程移至后台时，清理完成：

```java
if (packageProcessImportance <= IMPORTANCE_FOREGROUND && deviceProfile != null
        && !isRoleInUseByOtherAssociations) {
    AssociationInfo revokedAssociation = (new AssociationInfo.Builder(
            association)).setRevoked(true).build();
    mAssociationStore.updateAssociation(revokedAssociation);
    startListening();
    return;
}
```

来源：
`DisassociationProcessor.java`，第 160-174 行。

自管理关联在 90 天不活动后会自动移除：

```java
private static final long ASSOCIATION_REMOVAL_TIME_WINDOW_DEFAULT = DAYS.toMillis(90);
```

来源：
`DisassociationProcessor.java`，第 82 行。

`InactiveAssociationsRemovalService`（一个 `JobService`）会定期调用 `removeIdleSelfManagedAssociations()` 来清理过期条目。

### 52.2.7 设备存在监控

`DevicePresenceProcessor` 跟踪 companion 设备是否在附近或已连接：

```
frameworks/base/services/companion/java/com/android/server/companion/devicepresence/
    DevicePresenceProcessor.java
    BleDeviceProcessor.java
    BluetoothDeviceProcessor.java
    CompanionAppBinder.java
    CompanionServiceConnector.java
    ObservableUuid.java
    ObservableUuidStore.java
```

该处理器处理多种存在事件类型：

```java
EVENT_BLE_APPEARED
EVENT_BLE_DISAPPEARED
EVENT_BT_CONNECTED
EVENT_BT_DISCONNECTED
EVENT_SELF_MANAGED_APPEARED
EVENT_SELF_MANAGED_DISAPPEARED
EVENT_SELF_MANAGED_NEARBY
EVENT_SELF_MANAGED_NOT_NEARBY
EVENT_ASSOCIATION_REMOVED
```

当 companion 设备出现时（通过 BLE 扫描或蓝牙连接），`DevicePresenceProcessor` 可以绑定到 companion 应用的 `CompanionDeviceService`。此绑定由 `CompanionAppBinder` 和 `CompanionServiceConnector` 管理，它们处理跨设备存在变化的服务连接生命周期。

```mermaid
stateDiagram-v2
    [*] --> Disconnected
    Disconnected --> BLE_Appeared : BLE scan match
    Disconnected --> BT_Connected : Bluetooth connected
    BLE_Appeared --> Present : onDevicePresent
    BT_Connected --> Present : onDevicePresent
    Present --> AppBound : bindCompanionApp
    AppBound --> Present : App process dies
    Present --> Disconnected : BLE/BT disappeared
    AppBound --> Disconnected : BLE/BT disappeared
    Disconnected --> SelfManaged_Appeared : reportSelfManagedAppeared
    SelfManaged_Appeared --> Present : onDevicePresent
```

---
## 52.3 数据传输与上下文同步（Data Transfer and Context Sync）

### 52.3.1 传输架构（Transport Architecture）

传输子系统在本地 Android 设备与其配套设备之间提供双向消息通道。架构分层如下：

```
frameworks/base/services/companion/java/com/android/server/companion/transport/
    Transport.java              -- abstract base class
    RawTransport.java           -- unencrypted transport
    SecureTransport.java        -- UKEY2-encrypted transport
    CompanionTransportManager.java  -- lifecycle manager
    CryptoManager.java          -- cryptographic utilities
```

```mermaid
classDiagram
    class Transport {
        <<abstract>>
        #int mAssociationId
        #ParcelFileDescriptor mFd
        #InputStream mRemoteIn
        #OutputStream mRemoteOut
        +start()*
        +stop()*
        +sendMessage(int, byte[]) Future
        #handleMessage(int, int, byte[])
    }

    class RawTransport {
        +start()
        +stop()
        #sendMessage(int, int, byte[])
    }

    class SecureTransport {
        -SecureChannel mSecureChannel
        +start()
        +stop()
        #sendMessage(int, int, byte[])
    }

    class CompanionTransportManager {
        -SparseArray~Transport~ mTransports
        +attachSystemDataTransport()
        +detachSystemDataTransport()
        +sendMessage()
    }

    Transport <|-- RawTransport
    Transport <|-- SecureTransport
    CompanionTransportManager o-- Transport
```

### 52.3.2 传输协议（Transport Protocol）

`Transport` 基类定义了一个消息协议，包含 12 字节的消息头：

```java
protected static final int HEADER_LENGTH = 12;
```

消息按其最高字节进行分类：

```java
private static boolean isRequest(int message) {
    return (message & 0xFF000000) == 0x63000000;
}

private static boolean isResponse(int message) {
    return (message & 0xFF000000) == 0x33000000;
}

private static boolean isOneway(int message) {
    return (message & 0xFF000000) == 0x43000000;
}
```

来源：
`Transport.java`，第 133-143 行（`HEADER_LENGTH = 12` 在第 77 行声明）。

此分类决定了消息的处理方式：

- **请求消息（Request messages）** (`0x63xxxxxx`) —— 等待来自远端的响应。发送方会得到一个 `CompletableFuture<byte[]>`，当响应到达时该 Future 会解析完成。

- **单向消息（Oneway messages）** (`0x43xxxxxx`) —— 即发即忘；发送后 Future 立即解析完成。

- **响应消息（Response messages）** (`0x33xxxxxx`) —— 完成一个待处理请求的 Future。

标准消息类型包括：

```java
static final int MESSAGE_RESPONSE_SUCCESS = 0x33838567; // !SUC
static final int MESSAGE_RESPONSE_FAILURE = 0x33706573; // !FAI
```

以及来自 `CompanionDeviceManager` 的消息类型：

| 常量（Constant）                         | 类型（Type）   | 目的（Purpose）                              |
|-----------------------------------------|---------------|--------------------------------------------|
| `MESSAGE_REQUEST_PING`                  | 请求（Request）  | 连接检查（Connectivity check）               |
| `MESSAGE_REQUEST_PERMISSION_RESTORE`    | 请求（Request）  | 权限同步负载（Permission sync payload）       |
| `MESSAGE_REQUEST_CONTEXT_SYNC`          | 请求（Request）  | 通话元数据同步（Call metadata sync）          |
| `MESSAGE_REQUEST_REMOTE_AUTHENTICATION` | 请求（Request）  | 远端身份验证交换（Remote authentication exchange） |
| `MESSAGE_REQUEST_METADATA_UPDATE`       | 请求（Request）  | 元数据更新（Metadata update）                |
| `MESSAGE_ONEWAY_PING`                   | 单向（Oneway）   | 轻量级 Ping（Lightweight ping）              |
| `MESSAGE_ONEWAY_FROM_WEARABLE`          | 单向（Oneway）   | 来自可穿戴设备的数据（Wearable-originated data） |
| `MESSAGE_ONEWAY_TO_WEARABLE`            | 单向（Oneway）   | 发往可穿戴设备的数据（Data destined for wearable） |
| `MESSAGE_ONEWAY_TASK_CONTINUITY`        | 单向（Oneway）   | 任务切换数据（Task handoff data）            |

`Transport.handleMessage()` 中的消息处理流水线：

```java
protected final void handleMessage(int message, int sequence, @NonNull byte[] data)
        throws IOException {
    if (isOneway(message)) {
        processOneway(message, data);
    } else if (isRequest(message)) {
        try {
            processRequest(message, sequence, data);
        } catch (IOException e) {
            Slog.w(TAG, "Failed to respond to 0x" + Integer.toHexString(message), e);
        }
    } else if (isResponse(message)) {
        processResponse(message, sequence, data);
    } else {
        Slog.w(TAG, "Unknown message 0x" + Integer.toHexString(message));
    }
}
```

来源：
`Transport.java`，第 335-356 行。

### 52.3.3 传输生命周期（Transport Lifecycle）

`CompanionTransportManager` 管理每个关联的传输生命周期：

```java
/** Association id -> Transport */
@GuardedBy("mTransports")
private final SparseArray<Transport> mTransports = new SparseArray<>();
```

当配套应用调用 `attachSystemDataTransport()` 时，管理器会根据构建类型和配置创建适当的传输类型：

```java
private Transport createTransport(AssociationInfo association,
        ParcelFileDescriptor fd, byte[] preSharedKey, int flags) {
    // If device is debug build, use hardcoded test key for authentication
    if (Build.isDebuggable()) {
        final byte[] testKey = "CDM".getBytes(StandardCharsets.UTF_8);
        return new SecureTransport(associationId, fd, mContext, testKey, null, 0);
    }

    // If either device is not Android, then use app-specific pre-shared key
    if (preSharedKey != null) {
        return new SecureTransport(associationId, fd, mContext, preSharedKey, null, 0);
    }

    // If none of the above applies, then use secure channel with attestation verification
    return new SecureTransport(associationId, fd, mContext, flags);
}
```

来源：
`CompanionTransportManager.java`，第 322-356 行。

传输类型的选择遵循以下优先级：

```mermaid
flowchart TD
    A[attachSystemDataTransport] --> B{Override set?}
    B -->|type=2| C[SecureTransport forced]
    B -->|type=1| D[RawTransport forced]
    B -->|No| E{Debug build?}
    E -->|Yes| F[SecureTransport with test key 'CDM']
    E -->|No| G{PSK provided?}
    G -->|Yes| H[SecureTransport with PSK]
    G -->|No| I[SecureTransport with attestation]
```

管理器还支持三类监听器：

1. **消息监听器（Message listeners）** (`IOnMessageReceivedListener`) —— 按消息类型使用。
2. **事件监听器（Event listeners）** (`IOnTransportEventListener`) —— 按关联使用。
3. **传输变化监听器（Transports-changed listeners）** (`IOnTransportsChangedListener`) —— 用于任何传输的附加/分离。

### 52.3.4 安全通道（Secure Channel, UKEY2）

`SecureChannel` 类使用 Google 的 UKEY2 协议实现加密通信层：

```
frameworks/base/services/companion/java/com/android/server/companion/securechannel/
    SecureChannel.java
    AttestationVerifier.java
    AttestationVerificationException.java
    KeyStoreUtils.java
    SecureChannelException.java
```

该通道通过三个阶段建立安全性：

```mermaid
sequenceDiagram
    participant I as Initiator
    participant R as Responder

    Note over I,R: Phase 1: UKEY2 Handshake
    I->>R: HANDSHAKE_INIT (Client Init)
    R->>I: HANDSHAKE_INIT (Server Init)
    I->>R: HANDSHAKE_FINISH (Client Finish)
    Note over I,R: D2DConnectionContextV1 established

    Note over I,R: Phase 2: Authentication
    alt Pre-Shared Key
        I->>R: PRE_SHARED_KEY (hashed token)
        R->>I: PRE_SHARED_KEY (hashed token)
        Note over I,R: Verify hashes match
    else Attestation
        I->>R: ATTESTATION (certificate chain)
        R->>I: ATTESTATION (certificate chain)
        I->>R: AVF_RESULT (verification result)
        R->>I: AVF_RESULT (verification result)
    end

    Note over I,R: Phase 3: Secure Messaging
    I->>R: SECURE_MESSAGE (encrypted)
    R->>I: SECURE_MESSAGE (encrypted)
```

消息类型编码为 2 字节值：

```java
private enum MessageType {
    HANDSHAKE_INIT(0x4849),   // HI
    HANDSHAKE_FINISH(0x4846), // HF
    PRE_SHARED_KEY(0x504b),   // PK
    ATTESTATION(0x4154),      // AT
    AVF_RESULT(0x5652),       // VR
    SECURE_MESSAGE(0x534d),   // SM
    UNKNOWN(0);               // X
}
```

来源：
`SecureChannel.java`，第 652-659 行。

该通道处理双方同时发起连接时可能发生的冲突。解析方式是对客户端初始消息（Client Init）进行字节级比较：

```java
// if received message is "larger" than the sent message, then reset the handshake context.
if (compareByteArray(mClientInit, handshakeMessage) < 0) {
    Slog.d(TAG, "Assigned: Responder");
    mHandshakeContext = null;
    return handshakeMessage;
} else {
    Slog.d(TAG, "Assigned: Initiator; Discarding received Client Init");
    // ...
}
```

来源：
`SecureChannel.java`，第 416-437 行。

预共享密钥（Pre-shared key）认证通过将角色名称与密钥拼接后哈希来构造角色特定的令牌：

```java
private byte[] constructToken(D2DHandshakeContext.Role role, byte[] authValue)
        throws GeneralSecurityException {
    MessageDigest hash = MessageDigest.getInstance("SHA-256");
    String roleName = role == Role.INITIATOR ? "Initiator" : "Responder";
    byte[] roleUtf8 = roleName.getBytes(StandardCharsets.UTF_8);
    int tokenLength = roleUtf8.length + authValue.length;
    return hash.digest(ByteBuffer.allocate(tokenLength)
            .put(roleUtf8)
            .put(authValue)
            .array());
}
```

来源：
`SecureChannel.java`，第 616-626 行。

### 52.3.5 权限同步（Permission Sync）

`SystemDataTransferProcessor` 管理已配对设备之间运行时权限的同步：

```
frameworks/base/services/companion/java/com/android/server/companion/datatransfer/
    SystemDataTransferProcessor.java
    SystemDataTransferRequestStore.java
```

权限同步流程：

```mermaid
sequenceDiagram
    participant App as Companion App
    participant CDM as CDM Service
    participant SDTP as SystemDataTransferProcessor
    participant PC as PermissionControllerManager
    participant Transport as CompanionTransportManager
    participant Remote as Remote Device

    App->>CDM: buildPermissionTransferUserConsentIntent()
    CDM->>SDTP: buildPermissionTransferUserConsentIntent()
    SDTP-->>App: PendingIntent for consent UI

    App->>App: Launch consent UI
    App->>CDM: User consents
    CDM->>SDTP: startSystemDataTransfer()

    SDTP->>SDTP: Verify user consent
    SDTP->>PC: getRuntimePermissionBackup()
    PC-->>SDTP: backup bytes
    SDTP->>Transport: requestPermissionRestore(associationId, backup)
    Transport->>Remote: MESSAGE_REQUEST_PERMISSION_RESTORE
    Remote-->>Transport: MESSAGE_RESPONSE_SUCCESS
    Transport-->>SDTP: Future completes
```

处理器为传入的权限恢复请求注册消息监听器：

```java
mTransportManager.addListener(MESSAGE_REQUEST_PERMISSION_RESTORE, messageListener);
```

当接收设备收到权限恢复消息时，会应用这些权限：

```java
private void onReceivePermissionRestore(byte[] message) {
    if (!Build.isDebuggable() && !mContext.getPackageManager().hasSystemFeature(
            FEATURE_WATCH)) {
        Slog.e(LOG_TAG, "Permissions restore is only available on watch.");
        return;
    }
    mPermissionControllerManager.stageAndApplyRuntimePermissionsBackup(
            message, user);
}
```

来源：
`SystemDataTransferProcessor.java`，第 273-290 行。

注意当前限制：权限恢复功能仅在正式版（production builds）的穿戴设备上可用。这是一项安全措施，防止未经授权的权限提升。

### 52.3.6 元数据同步（Metadata Synchronization, DataSync）

`DataSyncProcessor`（版权 2025）支持配对设备之间的设备元数据同步。与权限同步（传输运行时权限）不同，元数据同步交换的是任意特征键控的 `PersistableBundle` 数据：

```
frameworks/base/services/companion/java/com/android/server/companion/datasync/
    DataSyncProcessor.java
    LocalMetadataStore.java
```

处理器在构造时注册两个监听器：

```java
public DataSyncProcessor(
        AssociationStore associationStore,
        LocalMetadataStore localMetadataStore,
        CompanionTransportManager transportManager) {
    // ...
    mTransportManager.addListener(MESSAGE_REQUEST_METADATA_UPDATE,
            new IOnMessageReceivedListener.Stub() {
                @Override
                public void onMessageReceived(int associationId, byte[] data) {
                    onReceiveMetadataUpdate(associationId, data);
                }
            });
    mTransportManager.addListener(
            new IOnTransportsChangedListener.Stub() {
                @Override
                public void onTransportsChanged(List<AssociationInfo> associations) {
                    broadcastMetadata(associations);
                }
            });
}
```

来源：
`DataSyncProcessor.java`，第 62-86 行。

当传输连接时，处理器会自动将本地设备的元数据广播给所有新连接的关联。元数据按用户 ID 分组以确保隐私：

```java
private void broadcastMetadata(List<AssociationInfo> associations) {
    SparseArray<List<AssociationInfo>> newAssociations = new SparseArray<>();
    synchronized (mAssociationsWithTransport) {
        // Isolate newly attached associations and group by user.
        for (AssociationInfo association : associations) {
            if (!mAssociationsWithTransport.contains(association.getId())) {
                int userId = association.getUserId();
                // ... add association to newAssociations.get(userId) ...
            }
        }
        // Update the set of associations with transport.
        mAssociationsWithTransport.clear();
        for (AssociationInfo association : associations) {
            mAssociationsWithTransport.add(association.getId());
        }
    }
    for (int i = 0; i < newAssociations.size(); i++) {
        sendMetadataUpdate(newAssociations.keyAt(i), newAssociations.valueAt(i));
    }
}
```

来源：
`DataSyncProcessor.java`，第 183-209 行。（Android 17 重写了此方法，使用明确的 `SparseArray` 分组，而非旧版的流式收集器。）

当从远端设备接收到元数据时，负载被解析并交给 `setRemoteMetadata()`，该方法会添加时间戳并更新关联记录：

```java
private void onReceiveMetadataUpdate(int associationId, byte[] data) {
    PersistableBundle metadata;
    try {
        metadata = PersistableBundle.readFromStream(new ByteArrayInputStream(data));
    } catch (IOException e) {
        throw new RuntimeException("Failed to parse received metadata", e);
    }
    setRemoteMetadata(associationId, metadata);
}
```

来源：
`DataSyncProcessor.java`，第 211-222 行。`setRemoteMetadata()` 在调用 `mAssociationStore.updateAssociation()` 之前，会为 Bundle 打上 `AssociationInfo.METADATA_TIMESTAMP` 时间戳（第 149 行）。

在 Android 17 中，`LocalMetadataStore` 被缩减为共享 `PersistableBundleStore` 助手类（位于 `utils/` 包中）的薄子类。它仅提供日志标签和磁盘上的文件名：

```java
public class LocalMetadataStore extends PersistableBundleStore {

    private static final String TAG = "CDM_LocalMetadataStore";
    // A binary file w/o file extension
    private static final String FILE_NAME = "cdm_local_metadata";

    public String getTag() { return TAG; }
    public String getFileName() { return FILE_NAME; }
}
```

来源：
`LocalMetadataStore.java`（整个文件共 46 行）。现在，缓存优先读取、磁盘超时以及基于用户的 `SparseArray` 缓存逻辑都位于 `frameworks/base/services/companion/java/com/android/server/companion/utils/PersistableBundleStore.java` 中，该助手类由 `LocalMetadataStore` 和其他 CDM 存储共用。

元数据同步架构：

```mermaid
sequenceDiagram
    participant App as Local App
    participant DSP as DataSyncProcessor
    participant LMS as LocalMetadataStore
    participant TM as TransportManager
    participant Remote as Remote Device

    Note over App,Remote: Setting local metadata
    App->>DSP: setLocalMetadata(userId, feature, bundle)
    DSP->>LMS: Update cache and write to disk
    DSP->>TM: sendMessage(METADATA_UPDATE, data, associationIds)
    TM->>Remote: MESSAGE_REQUEST_METADATA_UPDATE

    Note over App,Remote: Receiving remote metadata
    Remote->>TM: MESSAGE_REQUEST_METADATA_UPDATE
    TM->>DSP: onReceiveMetadataUpdate(associationId, data)
    DSP->>DSP: Add timestamp to metadata
    DSP->>DSP: Update AssociationInfo.metadata
```

### 52.3.7 跨设备通话同步（Cross-Device Call Sync）

`CrossDeviceSyncController` 支持配对设备之间的通话元数据同步。这样，智能手表可以显示手机上的来电，或者手机可以显示可穿戴设备的通话信息：

```
frameworks/base/services/companion/java/com/android/server/companion/datatransfer/contextsync/
    CrossDeviceSyncController.java
    CallMetadataSyncData.java
    CallMetadataSyncConnectionService.java
    CallMetadataSyncInCallService.java
    CrossDeviceCall.java
    CrossDeviceSyncControllerCallback.java
```

控制器管理以下内容：

- **电话账户注册（Phone account registration）** —— 为远端设备创建虚拟电话账户。

- **通话元数据交换（Call metadata exchange）** —— 通过 `MESSAGE_REQUEST_CONTEXT_SYNC` 同步通话状态、主叫信息和客服数据。

- **双向通话控制（Bidirectional call control）** —— 允许任一设备接听、拒接或结束通话。

### 52.3.8 任务连续性（Task Continuity）

`TaskContinuityManagerService` 支持配对设备之间的无缝任务切换。Android 17 中，该服务围绕每个用户的 `HandoffController` 进行了重构：

```
frameworks/base/services/companion/java/com/android/server/companion/datatransfer/continuity/
    TaskContinuityManagerService.java
    FeatureController.java
    MultiUserResourceCache.java
    connectivity/
    handoff/      -- HandoffController, In/OutboundHandoffRequestHandler
    messages/     -- HandoffRequestMessage, HandoffRequestResultMessage, etc.
    settings/     -- HandoffPreferenceStore, HandoffSettingsManager
    tasks/        -- TaskBroadcaster, RemoteTaskFactory, RemoteTaskListenerHolder
```

该服务是一个普通的 `SystemService`。其切换状态保存在 `MultiUserResourceCache<HandoffController>` 中，每个用户的启用偏好存储在 `HandoffPreferenceStore` / `HandoffSettingsManager` 中：

```java
public final class TaskContinuityManagerService extends SystemService {

    private final MultiUserResourceCache<HandoffController> mHandoffControllerCache;
    private HandoffPreferenceStore mHandoffPreferenceStore;
    private HandoffSettingsManager mHandoffSettingsManager;
    private TaskContinuityManagerServiceImpl mTaskContinuityManagerService;
    // ...
}
```

来源：
`TaskContinuityManagerService.java`，第 45-60 行。（Android 17 将旧版单实例的 `InboundHandoffRequestController` / `OutboundHandoffRequestController` 字段替换为每个 `HandoffController` 拥有的基于关联的处理器，并且从该包中移除了 `UniversalClipboardService`。）

在 `onStart()` 中，该服务在 `Context.TASK_CONTINUITY_SERVICE` 下发布一个 binder 服务，并提供以下 API：

- **注册远端任务监听器（Registering remote task listeners）**（需要 `READ_REMOTE_TASKS` 权限，通过内部存根上的 `@EnforcePermission(READ_REMOTE_TASKS)` 强制执行）。

- **请求任务切换（Requesting task handoff）**（需要 `REQUEST_TASK_HANDOFF` 权限）。

任务连续性消息通过 CDM 传输，使用 `MESSAGE_ONEWAY_TASK_CONTINUITY`。具体的消息类型位于 `messages/` 包下，包括 `HandoffRequestMessage` / `HandoffRequestResultMessage`（任务传输的请求/响应）、`HandoffActivityDataMessage`（用于恢复的活动负载）、`TaskStackBroadcastMessage`（远端任务栈同步）以及 `RemoteTaskInfo`（单个远端任务描述符）。基于关联的请求流程由 `InboundHandoffRequestHandler` 和 `OutboundHandoffRequestHandler`（位于 `handoff/` 包中）驱动。

### 52.3.9 Handoff 活动 API（Handoff Activity API）

第 52.3.8 节介绍了在设备间移动任务的服务；本节介绍应用实际需要实现的接口。*Handoff*（任务连续性的面向用户名称，Android 17 新增）是基于**每个活动**选择加入的。活动通过 `Activity.setHandoffEnabled()` 声明其状态可以传输到其他设备，并在系统通过 `onHandoffActivityDataRequested()` 请求时提供该状态：

```java
// frameworks/base/core/java/android/app/Activity.java
@FlaggedApi(android.companion.Flags.FLAG_TASK_CONTINUITY)        // line 7770
public final boolean isHandoffEnabled() { ... }                 // line 7771

@FlaggedApi(android.companion.Flags.FLAG_TASK_CONTINUITY)        // line 7788
public final void setHandoffEnabled(                            // line 7789
        boolean handoffEnabled, @Nullable HandoffActivityParams params) { ... }

// Called by the system (never the app directly) to capture resumable state.
public HandoffActivityData onHandoffActivityDataRequested(      // line 10240
        @NonNull HandoffActivityDataRequestInfo requestInfo) { ... }
```

整个 API 受 `task_continuity` 配置标志（`frameworks/base/core/java/android/companion/flags.aconfig:69`，命名空间 `companion`，导出为 `android.companion.Flags.FLAG_TASK_CONTINUITY`）以及匹配的 `CompanionDeviceManager.FLAG_TASK_CONTINUITY = 1 << 1`（`CompanionDeviceManager.java:233`）数据同步能力限制。该数据同步能力授权传输在两个关联设备之间携带切换负载。没有 CDM 关联就没有切换：该功能依赖于第 52.3.1 至 52.3.4 节描述的同一个安全 CDM 通道。

两个端点都是*真实用户拥有的设备*——手机和平板，或手机和 Chromebook——这些设备已通过 `CompanionDeviceManager`（第 52.2 节）配对。这与第 52.4 至 52.6 节的虚拟显示（其中单个设备驱动投影表面）无关：在切换中，每个设备运行自己的应用副本，只有紧凑的描述符跨链接传输，告诉接收方如何重新创建活动（第 52.3.11 节）。

`HandoffActivityDataRequestInfo.isActiveRequest()` 告知活动*为何*被请求。系统会发出两种请求（详见第 52.3.10 节）：

- **缓存请求（cached request）**（`isActiveRequest() == false`），在活动停止时预取，以便在附近设备请求时手头已有快照；
- **活跃请求（active request）**（`isActiveRequest() == true`），在实际切换时发出，以捕获最新状态。

### 52.3.10 端到端切换流程（End-to-End Handoff Flow）

底层管道跨越应用的 `ActivityThread`、WindowManager 的 `ActivityTaskManagerService`、`TaskContinuityManagerService` 以及两个设备上的 CDM 传输。

*两个配对设备间的切换数据流*

```mermaid
sequenceDiagram
    participant APP as Sender activity
    participant AT as ActivityThread
    participant ATMS as ActivityTaskManagerService
    participant SND as TaskContinuity sender
    participant CDM as CDM secure transport
    participant RCV as TaskContinuity receiver
    participant UI as Launcher / taskbar

    Note over APP: opted in via setHandoffEnabled
    SND->>ATMS: requestHandoffTaskData
    ATMS->>AT: REQUEST_HANDOFF_ACTIVITY_DATA
    AT->>APP: onHandoffActivityDataRequested
    Note over APP: cached on performStop, active on this request
    APP-->>AT: HandoffActivityData
    AT-->>ATMS: reportHandoffActivityData
    ATMS-->>SND: IHandoffTaskDataReceiver callback
    SND->>CDM: MESSAGE_ONEWAY_TASK_CONTINUITY
    CDM->>RCV: HandoffActivityDataMessage
    RCV->>UI: RemoteTask via listener
    UI->>RCV: requestHandoff
    RCV->>CDM: HandoffRequestMessage
    CDM->>SND: deliver request
    SND-->>RCV: latest HandoffActivityData
    RCV->>UI: launch ComponentName or fallbackUri
```

在**发送端**，`ActivityThread` 在两个位置回调活动：

- 在 `performStop()` 中，受 `android.companion.Flags.taskContinuity() && r.activity.isHandoffEnabled()` 保护，预缓存快照：
  `r.handoffActivityData = r.activity.onHandoffActivityDataRequested(requestInfo)`，其中 `isActiveRequest=false`（`ActivityThread.java:6986-6989`）。
- 当实时切换请求到来时，处理 `REQUEST_HANDOFF_ACTIVITY_DATA` 消息（H 消息 ID 173，`ActivityThread.java:2683`），调用 `onHandoffActivityDataRequested(...)`，其中 `isActiveRequest=true`（`ActivityThread.java:4846`），并通过 `ActivityTaskManager.reportHandoffActivityData(requestToken, data)` 返回结果（`ActivityThread.java:4859`）。

请求源于 WindowManager：
`ActivityTaskManagerService.requestHandoffTaskData(int taskId, IHandoffTaskDataReceiver receiver)`（`ActivityTaskManagerService.java:3973`）将请求广播给任务顶部的活动，并等待——有超时，参见第 489 行的常量——活动通过 `IHandoffTaskDataReceiver` 单向回调报告结果。每个活动的启用位通过 `ActivityClientController.setHandoffEnabled()`（`ActivityClientController.java:366`）设置并存储在 `ActivityRecord` 上。

从那里，`TaskContinuityManagerService` 将 `HandoffActivityData` 序列化为 `HandoffActivityDataMessage`，并通过 CDM 传输作为 `MESSAGE_ONEWAY_TASK_CONTINUITY`（`0x43678884`，`CompanionDeviceManager.java:361`）发送。在**接收端**，服务重建远端任务并通知已注册的监听器；设备的启动器/任务栏将其呈现为来自附近设备的可用任务。当用户点击它时，接收端调用 `requestHandoff(...)`，发送端返回其最新的 `HandoffActivityData`，接收端要么深度链接到同一应用，要么打开 Web 回退（第 52.3.11 节）。

AOSP 提供了框架和系统服务，但未提供列出附近设备任务的启动器磁贴；该界面属于系统启动器/外壳，通过 `TaskContinuityManager` 的监听器 API 消费远端任务。

### 52.3.11 应用到应用、应用到 Web 以及公共管理器 API（App-to-App, App-to-Web, and the Public Manager API）

`HandoffActivityData`（`frameworks/base/core/java/android/app/HandoffActivityData.java:48`）携带接收端所需的所有信息，并支持两种传输模式：

- **应用到应用（App-to-app）**：由 `ComponentName`（`getComponentName()`，第 112 行）加上 `PersistableBundle` 的附加信息构建。接收端在安装了相同原生应用时直接深度链接进去。
- **应用到 Web（App-to-web）**：`HandoffActivityData.createWebHandoff(Uri)`（第 61 行）生成解析为 URL 的数据对象。任何应用到应用的负载也可以携带备用 URI（`setFallbackUri()`），当组件无法在接收端启动时使用。

缺少应用是否会阻止切换由 `HandoffActivityParams.isAllowHandoffWithoutPackageInstalled()`（`HandoffActivityParams.java:98`）控制：设置后，即使目标应用在另一设备上缺失，切换也会继续使用 Web 回退。

**切换可以携带哪些数据。** `HandoffActivityData` 是一个小型、完全可序列化的描述符，不是批量状态传输。其整个负载包含三个字段（`HandoffActivityData.java:50-52`）：可选的 `ComponentName`（要重新启动的活动）、可选的备用 `Uri`，以及 `PersistableBundle` 的附加信息（`getExtras()`，默认为空）。附加信息特意选用 `PersistableBundle` 而不是完整的 `Bundle`，因此只有 `PersistableBundle` 可序列化的类型能跨链接传输：`boolean`、`int`、`long`、`double`、`String`、它们的数组以及嵌套的 `PersistableBundle`。不可放置 `Parcelable`、`Binder` 句柄、位图或文件描述符。框架还要求附加信息可跨设备移植——Builder 的 `setExtras()` 文档（`HandoffActivityData.java:214`）警告它们“必须安全地传递到另一设备，因此不应引用任何设备特定的信息，如文件路径。” 任何比基本状态更重的数据——半编辑的文档、解码的媒体缓冲区、经过身份验证的会话——都不会封装在切换内；接收活动应期望从组件加附加信息重建状态，例如从用户账户或云重新获取。在链路上，描述符被包装在 `HandoffActivityDataMessage` 中，该消息还携带发送应用的 `packageSignatureDigests`，以便接收端确认正在启动的是同一应用，而非冒名顶替者。

想要**观察和触发**切换的应用和启动器使用 `TaskContinuityManager` 系统服务（`@SystemService(Context.TASK_CONTINUITY_SERVICE)`，`TaskContinuityManager.java:46`）：

- `registerRemoteTaskListener(...)` / `unregisterRemoteTaskListener(...)` 来接收配对设备广播的 `RemoteTask` 描述符集合。每个 `RemoteTask` 暴露 `getTaskId()`、`getCompanionDeviceAssociationId()`、`getLabel()`、`getIcon()` 和 `isHandoffEnabled()`。
- `requestHandoff(...)` 将一个任务拉取到本地设备。

这些操作受 AIDL 存根（`ITaskContinuityManager.aidl`）上强制执行的特有权限保护：`READ_REMOTE_TASKS`（列出远端任务，第 29 行）、`REQUEST_TASK_HANDOFF`（拉取任务，第 35 行）、`MODIFY_HANDOFF_SETTINGS`（`setHandoffForDeviceEnabled`，第 39 行）和 `READ_HANDOFF_SETTINGS`（第 42 行）。结果和可用性通过 `TaskContinuityManager` 上的 `HANDOFF_REQUEST_RESULT_*` 和 `HANDOFF_AVAILABILITY_STATUS_*` 常量返回（`TaskContinuityManager.java:59-103`）——例如，当设备缺少无线电时返回 `HANDOFF_AVAILABILITY_STATUS_UNSUPPORTED_HARDWARE`，或者发送端从未报告数据时返回 `HANDOFF_REQUEST_RESULT_FAILURE_TIMEOUT`。

---
## 52.4 VirtualDeviceManager（虚拟设备管理器）

### 52.4.1 服务架构

`VirtualDeviceManagerService` 是管理虚拟设备的系统服务。它与 CDM 共存但用途不同：CDM 管理的是与配套硬件的**关联**，而 VDM 管理的是该硬件在 Android 框架内的**虚拟表示**。

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/
    VirtualDeviceManagerService.java   (~1334 lines)
    VirtualDeviceImpl.java             (~2087 lines)
    VirtualDeviceShellCommand.java
    GenericWindowPolicyController.java (~587 lines)
    InputController.java               (~272 lines)
    SensorController.java              (~392 lines)
    CameraAccessController.java        (~345 lines)
    VirtualDeviceLog.java
    PermissionUtils.java
    ViewConfigurationController.java
    audio/
    camera/
    computercontrol/   -- Computer Control sessions (covered in section 52.8)
```

服务架构：

```mermaid
classDiagram
    class VirtualDeviceManagerService {
        -SparseArray~VirtualDeviceImpl~ mVirtualDevices
        -CameraAccessController mCameraAccessController
        -VirtualDeviceLog mVirtualDeviceLog
        +createVirtualDevice()
        +getVirtualDeviceIds()
        +isValidVirtualDeviceId()
        +getDevicePolicy()
    }

    class VirtualDeviceImpl {
        -InputController mInputController
        -SensorController mSensorController
        -CameraAccessController mCameraAccessController
        -VirtualAudioController mVirtualAudioController
        -VirtualCameraController mVirtualCameraController
        -SparseArray~VirtualDisplayWrapper~ mVirtualDisplays
        -VirtualDeviceParams mParams
        +createVirtualDisplay()
        +createVirtualKeyboard()
        +createVirtualTouchscreen()
        +createVirtualMouse()
        +sendSensorEvent()
    }

    class GenericWindowPolicyController {
        -ArraySet~ComponentName~ mActivityPolicyExemptions
        -boolean mActivityLaunchAllowedByDefault
        +canActivityBeLaunched()
        +canContainActivity()
        +onTopActivityChanged()
        +onRunningAppsChanged()
    }

    VirtualDeviceManagerService "1" *-- "*" VirtualDeviceImpl
    VirtualDeviceImpl *-- InputController
    VirtualDeviceImpl *-- SensorController
    VirtualDeviceImpl *-- CameraAccessController
    VirtualDeviceImpl *-- VirtualAudioController
    VirtualDeviceImpl *-- GenericWindowPolicyController
```

### 52.4.2 虚拟设备创建

创建虚拟设备需要存在一个现有的 CDM 关联。`VirtualDeviceManagerService` 在创建时验证这一关系。

该服务通过内部的 `LocalService` 类和一个公共的 Binder 桩暴露其 Binder 接口。创建流程如下：

```mermaid
sequenceDiagram
    participant App as Streaming App
    participant VDM as VirtualDeviceManagerService
    participant CDM as CompanionDeviceManager
    participant Store as AssociationStore
    participant Impl as VirtualDeviceImpl

    App->>VDM: createVirtualDevice(associationId, params)
    VDM->>CDM: Validate association
    CDM->>Store: getAssociationById(associationId)
    Store-->>CDM: AssociationInfo
    CDM-->>VDM: Association valid

    VDM->>VDM: Allocate deviceId
    VDM->>Impl: new VirtualDeviceImpl(...)
    Impl->>Impl: Initialize InputController
    Impl->>Impl: Initialize SensorController
    Impl->>Impl: Initialize CameraAccessController
    Impl->>Impl: linkToDeath(appToken)

    VDM->>VDM: mVirtualDevices.put(deviceId, impl)
    VDM-->>App: IVirtualDevice binder
```

### 52.4.3 VirtualDeviceImpl——设备实例

`VirtualDeviceImpl`（在 Android 17 中约有 2,087 行）是单个虚拟设备的具体实现。它继承自 `IVirtualDevice.Stub`，并实现了 `IBinder.DeathRecipient`，以便在拥有该设备的应用死亡时自动清理。

构造函数初始化所有子系统控制器：

```java
VirtualDeviceImpl(
        @NonNull Context context,
        @Nullable AssociationInfo associationInfo,
        @NonNull VirtualDeviceManagerService service,
        @NonNull VirtualDeviceLog virtualDeviceLog,
        @NonNull IBinder token,
        @NonNull AttributionSource attributionSource,
        int deviceId,
        @DeviceProfile int deviceProfile,
        @Nullable CameraAccessController cameraAccessController,
        @NonNull PendingTrampolineCallback pendingTrampolineCallback,
        @NonNull IVirtualDeviceActivityListener activityListener,
        @Nullable IVirtualDeviceSoundEffectListener soundEffectListener,
        @NonNull VirtualDeviceParams params) {
```

来源：
`VirtualDeviceImpl.java`，第 489-502 行。在 Android 17 中，`associationInfo` 现在为 `@Nullable`（拥有适当权限时，可无需 CDM 关联即可创建虚拟设备），并新增了一个 `@DeviceProfile int deviceProfile` 参数。

关键的初始化细节：

1. **默认显示标志**，适用于该设备上的所有虚拟显示屏：

    ```java
    private static final int DEFAULT_VIRTUAL_DISPLAY_FLAGS =
            DisplayManager.VIRTUAL_DISPLAY_FLAG_TOUCH_FEEDBACK_DISABLED
                    | DisplayManager.VIRTUAL_DISPLAY_FLAG_DESTROY_CONTENT_ON_REMOVAL
                    | DisplayManager.VIRTUAL_DISPLAY_FLAG_SUPPORTS_TOUCH
                    | DisplayManager.VIRTUAL_DISPLAY_FLAG_OWN_FOCUS;
    ```

    来源：
    `VirtualDeviceImpl.java`，第 176-180 行。

2. **持久化设备 ID** 从 CDM 关联中派生：

    ```java
    static String createPersistentDeviceId(int associationId) {
        return PERSISTENT_ID_PREFIX_CDM_ASSOCIATION + associationId;
    }
    ```

    来源：
    `VirtualDeviceImpl.java`，第 680-682 行。

3. **设备策略**从 `VirtualDeviceParams` 中复制：

    ```java
    mDevicePolicies = params.getDevicePolicies();
    ```

    这些策略控制多个维度的行为：

    - `POLICY_TYPE_ACTIVITY`——哪些 Activity 可以启动
    - `POLICY_TYPE_AUDIO`——音频路由行为
    - `POLICY_TYPE_CAMERA`——相机访问策略
    - `POLICY_TYPE_CLIPBOARD`——剪贴板隔离
    - `POLICY_TYPE_RECENTS`——任务是否显示在最近任务中
    - `POLICY_TYPE_BLOCKED_ACTIVITY`——显式禁止的 Activity

### 52.4.4 设备策略引擎

`VirtualDeviceParams` 定义了两种策略模式：

- `DEVICE_POLICY_DEFAULT`——应用框架默认行为。
- `DEVICE_POLICY_CUSTOM`——应用指定允许列表或阻止列表。

对于 Activity 启动，策略由 `GenericWindowPolicyController` 强制执行。VDM 拥有者可以动态更新策略：

```java
void setActivityLaunchDefaultAllowed(boolean activityLaunchDefaultAllowed) {
    synchronized (mGenericWindowPolicyControllerLock) {
        if (mActivityLaunchAllowedByDefault != activityLaunchDefaultAllowed) {
            mActivityPolicyExemptions.clear();
            mActivityPolicyPackageExemptions.clear();
        }
        mActivityLaunchAllowedByDefault = activityLaunchDefaultAllowed;
    }
}
```

### 52.4.5 Activity 监听与 Intent 拦截

`VirtualDeviceImpl` 设置了一个 `GwpcActivityListener`，用于桥接 `GenericWindowPolicyController` 的回调和客户端应用：

```java
private class GwpcActivityListener implements GenericWindowPolicyController.ActivityListener {

    @Override
    public void onTopActivityChanged(int displayId, @NonNull ComponentName topActivity,
            @UserIdInt int userId) {
        try {
            mActivityListener.onTopActivityChanged(displayId, topActivity, userId);
        } catch (RemoteException e) {
            Slog.w(TAG, "Unable to call mActivityListener for display: " + displayId, e);
        }
    }

    @Override
    public void onDisplayEmpty(int displayId) {
        try {
            mActivityListener.onDisplayEmpty(displayId);
        } catch (RemoteException e) {
            Slog.w(TAG, "Unable to call mActivityListener for display: " + displayId, e);
        }
    }
    // ...
}
```

来源：
`VirtualDeviceImpl.java`，第 310-330 行。

Intent 拦截机制允许 VDM 拥有者拦截在虚拟显示屏上启动的特定 Intent：

```java
@GuardedBy("mIntentInterceptors")
private final Map<IBinder, IntentFilter> mIntentInterceptors = new ArrayMap<>();
```

当 Activity 启动匹配到已注册的过滤器时，该启动会被中止，并且 `IVirtualDeviceIntentInterceptor` 回调会触发，同时传入一个经过清理的 Intent（仅包含 action 和 data，以保护隐私）：

```java
IVirtualDeviceIntentInterceptor.Stub.asInterface(interceptor.getKey())
        .onIntentIntercepted(
                new Intent(intent.getAction(), intent.getData()));
```

来源：
`VirtualDeviceImpl.java`，第 423-425 行。

### 52.4.6 运行中应用追踪

`GwpcActivityListener.onRunningAppsChanged()` 回调会维护每个显示屏以及聚合的运行中 UID/包名对：

```java
@GuardedBy("mVirtualDeviceLock")
private final SparseArray<ArraySet<Pair<Integer, String>>> mRunningUidPackagePairsPerDisplay =
        new SparseArray<>();
@GuardedBy("mVirtualDeviceLock")
private ArraySet<Pair<Integer, String>> mAllRunningUidPackagePairs = new ArraySet<>();
```

来源：
`VirtualDeviceImpl.java`，第 281-284 行。

当集合发生变化时，它会通知多个子系统：

```java
mService.onRunningAppsChanged(
        mDeviceId, mOwnerPackageName, runningUids, newAllRunningUidPackagePairs);
if (mVirtualAudioController != null) {
    mVirtualAudioController.onRunningAppsChanged(runningUids);
}
if (mCameraAccessController != null) {
    mCameraAccessController.blockCameraAccessIfNeeded(runningUids);
}
```

来源：
`VirtualDeviceImpl.java`，第 467-474 行。

### 52.4.7 电源管理

虚拟设备拥有独立于物理设备的电源状态。该实现处理了锁定状态（当物理设备被锁定时）以及显式的唤醒/休眠请求：

```java
void onLockdownChanged(boolean lockdownActive) {
    synchronized (mPowerLock) {
        if (lockdownActive != mLockdownActive) {
            mLockdownActive = lockdownActive;
            if (mLockdownActive) {
                goToSleepInternal(PowerManager.GO_TO_SLEEP_REASON_DISPLAY_GROUPS_TURNED_OFF);
            } else if (mRequestedToBeAwake) {
                wakeUpInternal(PowerManager.WAKE_REASON_DISPLAY_GROUP_TURNED_ON,
                        "android.server.companion.virtual:LOCKDOWN_ENDED");
            }
        }
    }
}
```

来源：
`VirtualDeviceImpl.java`，第 647-659 行。

`LOCK_STATE_ALWAYS_UNLOCKED` 选项需要 `ADD_ALWAYS_UNLOCKED_DISPLAY` 权限，并会在所有显示屏上设置 `VIRTUAL_DISPLAY_FLAG_ALWAYS_UNLOCKED` 标志。

### 52.4.8 镜像显示屏

VDM 支持用于屏幕共享场景的镜像显示屏。创建镜像显示屏需要特定的设备配置文件和权限：

```java
private static final List<Integer> DEVICE_PROFILES_ALLOWING_MIRROR_DISPLAYS = List.of(
        VirtualDevice.DEVICE_PROFILE_APP_STREAMING);
```

来源：
`VirtualDeviceImpl.java`，第 184-185 行。（在 Android 17 中，列表键值是整数常量 `VirtualDevice.DEVICE_PROFILE_*`，而不是字符串常量 `AssociationRequest.DEVICE_PROFILE_*`。）

在 Android Baklava 之后，需要 `ADD_MIRROR_DISPLAY` 权限，而不是依赖于应用流式传输角色：

```java
@ChangeId
@EnabledAfter(targetSdkVersion = Build.VERSION_CODES.BAKLAVA)
public static final long CHECK_ADD_MIRROR_DISPLAY_PERMISSION = 378605160L;
```

来源：
`VirtualDeviceImpl.java`，第 172-174 行。

### 52.4.9 死亡处理与清理

由于 `VirtualDeviceImpl` 实现了 `IBinder.DeathRecipient`，当拥有该设备的应用进程死亡时，它会收到通知：

```java
try {
    token.linkToDeath(this, 0);
} catch (RemoteException e) {
    throw e.rethrowFromSystemServer();
}
```

来源：
`VirtualDeviceImpl.java`，第 615-619 行。

当死亡回调触发时，设备会执行全面的清理：关闭所有虚拟显示屏，释放所有输入设备，停止音频控制器，移除传感器，关闭相机注入会话，并从服务的设备映射表中注销。
## 52.5 虚拟设备子系统

### 52.5.1 InputController（输入控制器）

`InputController` 管理虚拟设备上虚拟输入设备的生命周期：

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/
    InputController.java
```

它通过 `InputManagerInternal` 创建并跟踪虚拟输入设备：

```java
final class InputController {
    @GuardedBy("mLock")
    private final ArrayMap<IBinder, VirtualInputDevice> mInputDevices = new ArrayMap<>();

    private final InputManagerInternal mInputManagerInternal;
    private final InputManager mInputManager;
    private final WindowManager mWindowManager;
```

来源：
`InputController.java`, 第55-65行。

控制器支持七种虚拟输入设备类型：

| 方法                         | 设备类型                   | 指标计数器键                                                |
|------------------------------|----------------------------|-------------------------------------------------------------|
| `createDpad()`               | 虚拟方向键（Virtual D-pad）| `virtual_devices.value_virtual_dpad_created_count`          |
| `createKeyboard()`           | 虚拟键盘（Virtual Keyboard）| `virtual_devices.value_virtual_keyboard_created_count`      |
| `createMouse()`              | 虚拟鼠标（Virtual Mouse）  | `virtual_devices.value_virtual_mouse_created_count`         |
| `createTouchscreen()`        | 虚拟触摸屏（Virtual Touchscreen）| `virtual_devices.value_virtual_touchscreen_created_count`   |
| `createNavigationTouchpad()` | 导航触摸板（Navigation Touchpad）| `virtual_devices.value_virtual_navigationtouchpad_created_count` |
| `createStylus()`             | 虚拟触控笔（Virtual Stylus）| `virtual_devices.value_virtual_stylus_created_count`        |
| `createRotaryEncoder()`      | 旋转编码器（Rotary Encoder）| `virtual_devices.value_virtual_rotary_created_count`        |

每次创建都遵循相同的模式：

```java
IVirtualKeyboard createKeyboard(@NonNull IBinder token, @NonNull VirtualKeyboardConfig config)
        throws RemoteException {
    IVirtualKeyboard device = mInputManagerInternal.createVirtualKeyboard(token, config);
    Counter.logIncrementWithUid("virtual_devices.value_virtual_keyboard_created_count",
            mAttributionSource.getUid());
    addDevice(token, device.getInputDeviceId(), config);
    return device;
}
```

来源：
`InputController.java`, 第102-109行。

`close()` 方法遍历所有已跟踪的设备并通过 `InputManagerInternal` 关闭它们：

```java
void close() {
    mInputManager.unregisterInputDeviceListener(mInputDeviceListener);
    synchronized (mLock) {
        final Iterator<Map.Entry<IBinder, VirtualInputDevice>> iterator =
                mInputDevices.entrySet().iterator();
        while (iterator.hasNext()) {
            final Map.Entry<IBinder, VirtualInputDevice> entry = iterator.next();
            final IBinder token = entry.getKey();
            iterator.remove();
            mInputManagerInternal.closeVirtualInputDevice(token);
        }
    }
}
```

来源：
`InputController.java`, 第79-91行。

额外的显示级设置通过控制器管理：

```java
void setShowPointerIcon(boolean visible, int displayId);
void setMouseScalingEnabled(boolean enabled, int displayId);
void setDisplayEligibilityForPointerCapture(boolean isEligible, int displayId);
void setDisplayImePolicy(int displayId, @WindowManager.DisplayImePolicy int policy);
```

Android 17 附带了一个具体的虚拟输入机制消费者——一个平台应用。`packages/apps/VirtualGamepad/` 是一个平台签名的 Jetpack Compose 应用，它绘制屏幕上的游戏手柄，并为在同一显示屏上运行的游戏合成游戏手柄输入。它不通过 `VirtualDevice`，而是通过公共的 `InputManager.createVirtualGamepad(VirtualGamepadConfig)` 入口点（声明在 `frameworks/base/core/java/android/hardware/input/InputManager.java` 中）直接与输入栈通信，该入口点依赖于本节描述的同一个 `createVirtual*` 设备系列。其 `LocalGamepadBackend` 使用 activity 的 `displayId` 作为 `associatedDisplayId` 构建 `VirtualGamepadConfig`，然后通过返回的 `VirtualGamepad` 句柄推送 `VirtualGamepadMotionEvent` 和 `VirtualKeyEvent` 对象（参见 `packages/apps/VirtualGamepad/java/com/android/virtualgamepad/backend/LocalGamepadBackend.kt`）。该应用持有 `INJECT_EVENTS` 和 `ASSOCIATE_INPUT_DEVICE_TO_DISPLAY` 权限，并在物理手柄连接时自行结束。它是此处介绍的虚拟输入 API 的一个精简客户端，而非独立的子系统。

### 52.5.2 SensorController（传感器控制器）

`SensorController` 管理虚拟传感器，这些传感器可以将来自配套设备的传感器数据馈送到 Android 传感器框架中：

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/
    SensorController.java
```

控制器通过 `SensorManagerInternal` 创建“运行时传感器”：

```java
final int handle = mSensorManagerInternal.createRuntimeSensor(mVirtualDeviceId,
        config.getType(), config.getName(),
        config.getVendor() == null ? "" : config.getVendor(), config.getMaximumRange(),
        config.getResolution(), config.getPower(), config.getMinDelay(),
        config.getMaxDelay(), config.getFlags(), mRuntimeSensorCallback);
```

来源：
`SensorController.java`, 第132-136行。

每个传感器由两个数据结构跟踪：

```java
@GuardedBy("mLock")
private final ArrayMap<IBinder, SensorDescriptor> mSensorDescriptors = new ArrayMap<>();

@GuardedBy("mLock")
private SparseArray<VirtualSensor> mVirtualSensors = new SparseArray<>();
```

`SensorDescriptor` 是一个简单的值类：

```java
static final class SensorDescriptor {
    private final int mHandle;
    private final int mType;
    private final String mName;
}
```

来源：
`SensorController.java`, 第356-365行。

发送传感器事件通过原生传感器基础设施进行：

```java
boolean sendSensorEvent(@NonNull IBinder token, @NonNull VirtualSensorEvent event) {
    synchronized (mLock) {
        final SensorDescriptor sensorDescriptor = mSensorDescriptors.get(token);
        return mSensorManagerInternal.sendSensorEvent(
                sensorDescriptor.getHandle(), sensorDescriptor.getType(),
                event.getTimestampNanos(), event.getValues());
    }
}
```

来源：
`SensorController.java`, 第157-169行。

控制器还支持传感器附加信息（例如校准数据）：

```java
boolean sendSensorAdditionalInfo(@NonNull IBinder token,
        @NonNull VirtualSensorAdditionalInfo info) {
    // Wraps additional info in FRAME_BEGIN / data / FRAME_END
    mSensorManagerInternal.sendSensorAdditionalInfo(
            sensorDescriptor.getHandle(), SensorAdditionalInfo.TYPE_FRAME_BEGIN, ...);
    for (int i = 0; i < info.getValues().size(); ++i) {
        mSensorManagerInternal.sendSensorAdditionalInfo(
                sensorDescriptor.getHandle(), info.getType(), /* serial= */ i, ...);
    }
    mSensorManagerInternal.sendSensorAdditionalInfo(
            sensorDescriptor.getHandle(), SensorAdditionalInfo.TYPE_FRAME_END, ...);
}
```

来源：
`SensorController.java`, 第171-200行。

`RuntimeSensorCallbackWrapper` 将框架的传感器配置请求桥接回 VDM 客户端：

```java
private final class RuntimeSensorCallbackWrapper
        implements SensorManagerInternal.RuntimeSensorCallback {

    @Override
    public int onConfigurationChanged(int handle, boolean enabled,
            int samplingPeriodMicros, int batchReportLatencyMicros) {
        VirtualSensor sensor = mVdmInternal.getVirtualSensor(mVirtualDeviceId, handle);
        mCallback.onConfigurationChanged(sensor, enabled, samplingPeriodMicros,
                batchReportLatencyMicros);
        return OK;
    }
}
```

来源：
`SensorController.java`, 第247-281行。

还支持直接传感器通道，允许通过共享内存共享高频率传感器数据：

```java
@Override
public int onDirectChannelCreated(ParcelFileDescriptor fd) {
    SharedMemory sharedMemory = SharedMemory.fromFileDescriptor(fd);
    final int channelHandle = sNextDirectChannelHandle.getAndIncrement();
    mCallback.onDirectChannelCreated(channelHandle, sharedMemory);
    return channelHandle;
}
```

来源：
`SensorController.java`, 第284-307行。

```mermaid
flowchart LR
    subgraph "Companion Device"
        HW[Physical Sensor]
        App[Companion App]
    end

    subgraph "Android Framework"
        VDM[VirtualDeviceImpl]
        SC[SensorController]
        SMI[SensorManagerInternal]
        SF[SensorFramework Native]
        ClientApp[Client App on Virtual Display]
    end

    HW --> App
    App -->|sendSensorEvent| VDM
    VDM --> SC
    SC -->|createRuntimeSensor| SMI
    SC -->|sendSensorEvent| SMI
    SMI --> SF
    SF --> ClientApp
```

### 52.5.3 CameraAccessController（摄像头访问控制器）

`CameraAccessController` 强制对在虚拟显示器上运行的应用的摄像头访问策略。它使用摄像头注入框架阻止摄像头访问：

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/
    CameraAccessController.java
```

控制器继承 `CameraManager.AvailabilityCallback`：

```java
final class CameraAccessController extends CameraManager.AvailabilityCallback
        implements AutoCloseable {
```

来源：
`CameraAccessController.java`, 第45-46行。

它对观察者使用引用计数机制：

```java
public void startObservingIfNeeded() {
    synchronized (mObserverLock) {
        if (mObserverCount == 0) {
            mCameraManager.registerAvailabilityCallback(mContext.getMainExecutor(), this);
        }
        mObserverCount++;
    }
}
```

来源：
`CameraAccessController.java`, 第129-136行。

当摄像头被打开（`onCameraOpened`）时，控制器检查打开摄像头应用是否运行在任意虚拟设备上：

```java
@Override
public void onCameraOpened(@NonNull String cameraId, @NonNull String packageName) {
    synchronized (mLock) {
        // ...
        if (mVirtualDeviceManagerInternal != null
                && mVirtualDeviceManagerInternal.isAppRunningOnAnyVirtualDevice(appUid)) {
            startBlocking(packageName, cameraId);
            return;
        }
        // Track for future blocking if app moves to virtual display
        OpenCameraInfo openCameraInfo = new OpenCameraInfo();
        openCameraInfo.packageName = packageName;
        openCameraInfo.packageUids = packageUids;
        mAppsToBlockOnVirtualDevice.put(cameraId, openCameraInfo);
    }
}
```

来源：
`CameraAccessController.java`, 第204-246行。

通过摄像头注入实现阻止——注入一个不存在的摄像头外部 ID，这实际上会断开应用与真实摄像头的连接：

```java
private void startBlocking(String packageName, String cameraId) {
    mCameraManager.injectCamera(packageName, cameraId, /* externalCamId */ "",
            mContext.getMainExecutor(),
            new CameraInjectionSession.InjectionStatusCallback() {
                @Override
                public void onInjectionSucceeded(@NonNull CameraInjectionSession session) {
                    CameraAccessController.this.onInjectionSucceeded(cameraId, packageName,
                            session);
                }
                @Override
                public void onInjectionError(@NonNull int errorCode) {
                    CameraAccessController.this.onInjectionError(cameraId, packageName,
                            errorCode);
                }
            });
}
```

来源：
`CameraAccessController.java`, 第270-296行。

`ERROR_INJECTION_UNSUPPORTED` 错误是预期的，表示摄像头已成功被阻止（没有外部摄像头可映射）。一个回调通知 VDM 所有者：

```java
if (errorCode != ERROR_INJECTION_UNSUPPORTED) {
    Slog.e(TAG, "Unexpected injection error code:" + errorCode);
    return;
}
synchronized (mLock) {
    InjectionSessionData data = mPackageToSessionData.get(packageName);
    if (data != null) {
        mBlockedCallback.onCameraAccessBlocked(data.appUid);
    }
}
```

来源：
`CameraAccessController.java`, 第318-332行。

```mermaid
flowchart TD
    A[App opens camera] --> B{"Running on<br/>virtual device?"}
    B -->|Yes| C[injectCamera with empty externalCamId]
    B -->|No| D[Track in mAppsToBlockOnVirtualDevice]
    D --> E{"App moves to<br/>virtual display?"}
    E -->|Yes| C
    E -->|No| F[Normal camera access]
    C --> G[ERROR_INJECTION_UNSUPPORTED]
    G --> H[onCameraAccessBlocked callback]
    C --> I[onInjectionSucceeded]
    I --> J[Store CameraInjectionSession]
```

### 52.5.4 VirtualAudioController（虚拟音频控制器）

`VirtualAudioController` 管理在虚拟显示器上运行的应用的音频路由：

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/audio/
    VirtualAudioController.java
    AudioPlaybackDetector.java
    AudioRecordingDetector.java
```

控制器同时实现音频播放和录制回调：

```java
public final class VirtualAudioController
        implements AudioPlaybackCallback, AudioRecordingCallback {
```

来源：
`VirtualAudioController.java`, 第52行。

关键挑战是避免过渡期间的音频泄露。当应用移入或移出虚拟显示器时，必须重新路由其音频，而没有任何声音通过物理扬声器泄露。控制器使用延迟机制：

```java
private static final int UPDATE_REROUTING_APPS_DELAY_MS = 2000;

public void onRunningAppsChanged(@NonNull ArraySet<Integer> runningUids) {
    synchronized (mLock) {
        // ...
        // Do not change rerouted applications while any application is playing
        if (!mPlayingAppUids.isEmpty()) {
            Slog.i(TAG, "Audio is playing, do not change rerouted apps");
            return;
        }

        // An application previously playing audio was removed from the display.
        if (!oldPlayingAppUids.isEmpty()) {
            Slog.i(TAG, "The last playing app removed, delay change rerouted apps");
            mHandler.postDelayed(mUpdateAudioRoutingRunnable, UPDATE_REROUTING_APPS_DELAY_MS);
            return;
        }
    }

    notifyAppsNeedingAudioRoutingChanged();
}
```

来源：
`VirtualAudioController.java`, 第131-177行（`UPDATE_REROUTING_APPS_DELAY_MS` 在第54行声明）。

路由通知通过 `IAudioRoutingCallback` 向客户端发送需要重新进行音频路由的 UID 列表：

```java
private void notifyAppsNeedingAudioRoutingChanged() {
    int[] runningUids;
    synchronized (mLock) {
        runningUids = new int[mRunningAppUids.size()];
        for (int i = 0; i < mRunningAppUids.size(); i++) {
            runningUids[i] = mRunningAppUids.valueAt(i);
        }
    }
    synchronized (mCallbackLock) {
        if (mRoutingCallback != null) {
            mRoutingCallback.onAppsNeedingAudioRoutingChanged(runningUids);
        }
    }
}
```

来源：
`VirtualAudioController.java`, 第233-255行。

控制器还通过 `IAudioConfigChangedCallback` 将播放和录制配置更改转发给客户端：

```java
@Override
public void onPlaybackConfigChanged(List<AudioPlaybackConfiguration> configs) {
    updatePlayingApplications(configs);
    List<AudioPlaybackConfiguration> audioPlaybackConfigurations;
    synchronized (mLock) {
        audioPlaybackConfigurations = findPlaybackConfigurations(configs, mRunningAppUids);
    }
    synchronized (mCallbackLock) {
        if (mConfigChangedCallback != null) {
            mConfigChangedCallback.onPlaybackConfigChanged(audioPlaybackConfigurations);
        }
    }
}
```

来源：
`VirtualAudioController.java`, 第180-197行。

```mermaid
sequenceDiagram
    participant FW as Audio Framework
    participant VAC as VirtualAudioController
    participant App as VDM Owner App
    participant Remote as Companion Device

    FW->>VAC: onRunningAppsChanged(uids)
    VAC->>VAC: Update mRunningAppUids
    alt Audio playing
        VAC->>VAC: Delay rerouting by 2s
    else No audio playing
        VAC->>App: onAppsNeedingAudioRoutingChanged(uids)
        App->>App: Configure AudioMix
        App->>Remote: Stream audio data
    end

    FW->>VAC: onPlaybackConfigChanged(configs)
    VAC->>VAC: Filter by mRunningAppUids
    VAC->>App: onPlaybackConfigChanged(filtered)

    FW->>VAC: onRecordingConfigChanged(configs)
    VAC->>VAC: Filter by mRunningAppUids
    VAC->>App: onRecordingConfigChanged(filtered)
```

---
## 52.6 虚拟设备和显示集成

### 52.6.1 虚拟显示创建

虚拟显示（virtual display）通过 `VirtualDeviceImpl` 创建，并包装在追踪关联的 `GenericWindowPolicyController` 的 `VirtualDisplayWrapper` 中：

```java
@GuardedBy("mVirtualDeviceLock")
private final SparseArray<VirtualDisplayWrapper> mVirtualDisplays = new SparseArray<>();
```

显示创建过程：

1. VDM 所有者调用其 `IVirtualDevice` 上的 `createVirtualDisplay()`。
2. `VirtualDeviceImpl` 使用基础标志以及请求中的任何附加标志构造一个 `VirtualDisplayConfig`。
3. 为此显示创建一个新的 `GenericWindowPolicyController`。
4. 通过 `DisplayManagerGlobal` 创建显示。
5. 通过 `setDisplayId()` 将策略控制器注册到显示。

默认标志确保虚拟显示：

- **不**提供触摸反馈（触觉）。
- 在显示被移除时销毁内容。
- 支持触摸输入。
- 拥有自己的焦点（独立于默认显示）。

### 52.6.2 GenericWindowPolicyController——活动策略执行

`GenericWindowPolicyController` 是决定哪些活动可以在虚拟显示上启动的守门人。它扩展了 `DisplayWindowPolicyController`，并且每次活动启动时 WindowManager 都会咨询它：

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/
    GenericWindowPolicyController.java
```

`canContainActivity()` 的策略执行链：

```mermaid
flowchart TD
    A[canContainActivity called] --> C{"Secure or local-only display?"}
    C -->|No| D{Has FLAG_CAN_DISPLAY_ON_REMOTE_DEVICES?}
    D -->|No| BLOCK2[Block: Requires canDisplayOnRemoteDevices=true]
    D -->|Yes| E{User allowed?}
    C -->|Yes| E
    E -->|No| BLOCK3[Block: User not allowed]
    E -->|Yes| F{Is BlockedAppStreamingActivity?}
    F -->|Yes| ALLOW1[Allow: Error dialog always allowed]
    F -->|No| G{Matches display category?}
    G -->|No| BLOCK4[Block: Category mismatch]
    G -->|Yes| H{Allowed by activity policy?}
    H -->|No| BLOCK5[Block: Activity policy violation]
    H -->|Yes| I{Is cross-task navigation?}
    I -->|No| ALLOW2[Allow]
    I -->|Yes| J{Cross-task nav allowed?}
    J -->|No| BLOCK6[Block: Cross-task navigation blocked]
    J -->|Yes| ALLOW2
```

实现：

```java
@Override
public boolean canContainActivity(@NonNull ActivityInfo activityInfo,
        @WindowConfiguration.WindowingMode int windowingMode, int launchingFromDisplayId,
        boolean isNewTask) {
    if (!mIsSecureDisplay && (activityInfo.flags & FLAG_CAN_DISPLAY_ON_REMOTE_DEVICES) == 0
            && !mLocalDeviceOnly) {
        logActivityLaunchBlocked("Display requires android:canDisplayOnRemoteDevices=true");
        return false;
    }
    final UserHandle activityUser =
            UserHandle.getUserHandleForUid(activityInfo.applicationInfo.uid);
    if (!activityUser.isSystem() && !mAllowedUsers.contains(activityUser)) {
        return false;
    }
    // ...
    if (!isAllowedByPolicy(activityComponent)) {
        return false;
    }
    if (isNewTask && launchingFromDisplayId != DEFAULT_DISPLAY
            && !isAllowedByPolicy(mCrossTaskNavigationAllowedByDefault,
                    mCrossTaskNavigationExemptions, activityComponent)) {
        return false;
    }
    return true;
}
```

来源：`GenericWindowPolicyController.java`，第 316-356 行。在 Android 17 中，对于使用新的 `mLocalDeviceOnly` 标志（从不离开主机的本地虚拟显示）创建的显示，会跳过 `FLAG_CAN_DISPLAY_ON_REMOTE_DEVICES` 门控，并且从该方法中移除了独立的镜像显示短路逻辑。

策略逻辑是一种异或（XOR）模式：

```java
private boolean isAllowedByPolicy(ComponentName component) {
    synchronized (mGenericWindowPolicyControllerLock) {
        if (mActivityPolicyExemptions.contains(component)
                || mActivityPolicyPackageExemptions.contains(component.getPackageName())) {
            return !mActivityLaunchAllowedByDefault;
        }
        return mActivityLaunchAllowedByDefault;
    }
}
```

来源：`GenericWindowPolicyController.java`，第 493-501 行。

当 `mActivityLaunchAllowedByDefault` 为 `true` 时，豁免列表充当**黑名单**。当为 `false` 时，豁免充当**白名单**。

### 52.6.3 安全窗口处理

当带有 `FLAG_SECURE` 的窗口出现在虚拟显示上时，策略控制器通知 VDM 所有者，并可选地阻止该窗口：

```java
@Override
public boolean keepActivityOnWindowFlagsChanged(ActivityInfo activityInfo, int windowFlags,
        int systemWindowFlags) {
    final int displayId = waitAndGetDisplayId();
    if (displayId != INVALID_DISPLAY) {
        final ComponentName componentName = activityInfo.getComponentName();
        // ... track per-component window flags via mWindowFlagsTracker ...
        if (Objects.equals(componentName, topComponentName)) {
            detectSecureWindowStatusChange(windowFlags, currentWindowFlags, componentName,
                    activityInfo.applicationInfo.uid, displayId);
        }
    }

    if (!CompatChanges.isChangeEnabled(ALLOW_SECURE_ACTIVITY_DISPLAY_ON_REMOTE_DEVICE,
            activityInfo.packageName,
            UserHandle.getUserHandleForUid(activityInfo.applicationInfo.uid))) {
        if (isSecureContent(windowFlags)
                || (systemWindowFlags & SYSTEM_FLAG_HIDE_NON_SYSTEM_OVERLAY_WINDOWS) != 0) {
            notifyActivityBlocked(activityInfo, /* intentSender= */ null);
            return false;
        }
    }
    return true;
}
```

来源：`GenericWindowPolicyController.java`，第 365-399 行。Android 17 将安全窗口记账重构为每个组件的 `mWindowFlagsTracker` 和 `detectSecureWindowStatusChange()` 辅助方法，正是此方法触发 `onSecureWindowShown`/`onSecureWindowHidden` 活动监听器回调；`ALLOW_SECURE_ACTIVITY_DISPLAY_ON_REMOTE_DEVICE` 兼容性更改在第 126 行声明。

对于以 Tiramisu 或更高版本为目标的应用，可以通过 `ALLOW_SECURE_ACTIVITY_DISPLAY_ON_REMOTE_DEVICE` 兼容性更改（ID `201712607`）选择启用 `FLAG_SECURE` 检查。

### 52.6.4 显示类别

虚拟显示可以标记类别，活动可以声明所需的显示类别。匹配逻辑：

```java
private boolean activityMatchesDisplayCategory(ActivityInfo activityInfo) {
    if (mDisplayCategories.isEmpty()) {
        return activityInfo.requiredDisplayCategory == null;
    }
    return activityInfo.requiredDisplayCategory != null
                && mDisplayCategories.contains(activityInfo.requiredDisplayCategory);
}
```

来源：`GenericWindowPolicyController.java`，第 473-479 行。

这实现了专门的显示（例如，仅显示带有汽车标志的活动的“AUTOMOTIVE”类别显示）。

### 52.6.5 最近任务集成

`showTasksInHostDeviceRecents` 参数控制是否在主机设备的最近应用列表中显示虚拟显示上运行的活动：

```java
@Override
public boolean canShowTasksInHostDeviceRecents() {
    synchronized (mGenericWindowPolicyControllerLock) {
        return mShowTasksInHostDeviceRecents;
    }
}
```

来源：`GenericWindowPolicyController.java`，第 447-451 行。

这可以动态更新：

```java
public void setShowInHostDeviceRecents(boolean showInHostDeviceRecents) {
    synchronized (mGenericWindowPolicyControllerLock) {
        mShowTasksInHostDeviceRecents = showInHostDeviceRecents;
    }
}
```

### 52.6.6 自定义主页活动

虚拟显示可以指定自定义的主页活动组件：

```java
@Override
public @Nullable ComponentName getCustomHomeComponent() {
    return mCustomHomeComponent;
}
```

来源：`GenericWindowPolicyController.java`，第 454-456 行。

这仅适用于支持主页活动的显示（使用相关的虚拟显示标志创建）。如果为 null，则使用系统默认的次要主页活动。

### 52.6.7 应用流架构

综上所述，从手机到配套设备的应用流（app streaming）遵循以下架构：

```mermaid
flowchart TB
    subgraph Phone[Phone - Source Device]
        CDM_S[CompanionDeviceManagerService]
        VDM_S[VirtualDeviceManagerService]
        VDI[VirtualDeviceImpl]
        GWPC[GenericWindowPolicyController]
        IC[InputController]
        AC[VirtualAudioController]
        CAC[CameraAccessController]
        SC[SensorController]
        DM[DisplayManager]
        WM[WindowManager]
        SF[SurfaceFlinger]

        CDM_S -->|Association| VDM_S
        VDM_S -->|Creates| VDI
        VDI -->|Creates| IC
        VDI -->|Creates| AC
        VDI -->|Creates| CAC
        VDI -->|Creates| SC
        VDI -->|Creates Display| DM
        DM -->|Policy| GWPC
        WM -->|Checks| GWPC
        DM --> SF
    end

    subgraph Companion[Companion Device]
        StreamApp[Streaming App Client]
        Input[Input Events]
        Audio[Audio Output]
        Display[Display Surface]
        Sensors[Physical Sensors]
    end

    StreamApp -->|attachTransport| CDM_S
    SF -->|Frame buffer| StreamApp
    StreamApp -->|Encoded frames| Display
    Input -->|Touch/Key events| StreamApp
    StreamApp -->|injectInputEvent| IC
    AC -->|Audio data| StreamApp
    StreamApp -->|Audio| Audio
    Sensors -->|Sensor data| StreamApp
    StreamApp -->|sendSensorEvent| SC
```

### 52.6.8 完整生命周期

虚拟设备会话的完整生命周期：

```mermaid
sequenceDiagram
    participant App as Streaming App
    participant CDM as CompanionDeviceManager
    participant VDM as VirtualDeviceManager
    participant VDI as VirtualDeviceImpl
    participant DM as DisplayManager
    participant WM as WindowManager

    Note over App,WM: Phase 1: Association
    App->>CDM: associate(APP_STREAMING profile)
    CDM-->>App: AssociationInfo

    Note over App,WM: Phase 2: Transport
    App->>CDM: attachSystemDataTransport(fd)
    CDM->>CDM: Create SecureTransport

    Note over App,WM: Phase 3: Virtual Device
    App->>VDM: createVirtualDevice(associationId, params)
    VDM->>VDI: new VirtualDeviceImpl(...)
    VDI->>VDI: Init InputController, SensorController, etc.
    VDM-->>App: IVirtualDevice

    Note over App,WM: Phase 4: Virtual Display
    App->>VDI: createVirtualDisplay(config)
    VDI->>VDI: Create GenericWindowPolicyController
    VDI->>DM: createVirtualDisplay()
    DM->>WM: Register display with policy controller
    DM-->>App: VirtualDisplay

    Note over App,WM: Phase 5: Input Devices
    App->>VDI: createVirtualTouchscreen(config)
    VDI->>VDI: InputController.createTouchscreen()

    Note over App,WM: Phase 6: Audio
    App->>VDI: createVirtualAudioDevice(routingCallback)
    VDI->>VDI: VirtualAudioController.startListening()

    Note over App,WM: Phase 7: Runtime
    App->>VDI: Inject touch events, sensor events
    WM->>VDI: Activity lifecycle callbacks
    VDI->>App: onTopActivityChanged, onRunningAppsChanged

    Note over App,WM: Phase 8: Cleanup
    App->>VDI: close()
    VDI->>VDI: Release all resources
    VDI->>DM: Remove virtual displays
    VDI->>VDM: Unregister device
```

---
## 52.7 Android 17 中的新 CDM 子系统

本节介绍 `frameworks/base/services/companion/java/com/android/server/companion/` 下的三个同级软件包，它们都连接到 `CompanionDeviceManagerService` 中，与现有的处理器相邻。`devicetrust/` 和 `powerexemption/` 软件包是 Android 17 新增的；`actionrequest/` 软件包已在 Android 16 中发布，此处归为一组以提供背景信息（它在 17 中增加了额外的结果常量）。它们与其他组件共享相同的 `AssociationStore` 和 `CompanionTransportManager`，因此它们观察相同的关联集和相同的传输通道。

### 52.7.1 操作请求（Action Requests）

`actionrequest/` 软件包允许配套应用请求其配对设备激活或停用有状态功能，并报告结果。`ActionRequestProcessor` 实现了 `requestAction -> notifyActionRequestResult` 循环，并跟踪每个关联的当前活动操作：

```
frameworks/base/services/companion/java/com/android/server/companion/actionrequest/
    ActionRequestProcessor.java
```

支持的操作是一个较小的固定集合，声明为 `STATEFUL_ACTIONS`：

```java
import static android.companion.ActionRequest.REQUEST_NEARBY_ADVERTISING;
import static android.companion.ActionRequest.REQUEST_NEARBY_SCANNING;
import static android.companion.ActionRequest.REQUEST_TRANSPORT;
// ...
private static final Set<Integer> STATEFUL_ACTIONS = Set.of(
        REQUEST_NEARBY_SCANNING,
        REQUEST_NEARBY_ADVERTISING,
        REQUEST_TRANSPORT);
```

来源：`ActionRequestProcessor.java`，第 82-86 行。

`requestAction()` 根据 `STATEFUL_ACTIONS` 验证操作，然后分派给每个命名的关联（跳过不再存在的关联）。配套应用稍后通过 `processActionResult()` 报告 `RESULT_ACTIVATED`、`RESULT_DEACTIVATED` 或 `RESULT_FAILED_TO_ACTIVATE`，这将更新处理器的每个关联状态并将结果广播给已注册的 `IOnActionResultListener` 回调：

```java
public void requestAction(@NonNull ActionRequest request,
        @NonNull String serviceName, int[] associationIds) {
    // ...
    if (!STATEFUL_ACTIONS.contains(action)) {
        Slog.w(TAG, "Action " + action + " is not a supported action.");
        return;
    }
    Binder.withCleanCallingIdentity(() -> {
        for (int id : associationIds) {
            final AssociationInfo association = mAssociationStore.getAssociationById(id);
            if (association == null) { continue; }
            handleActionRequest(association, request, serviceName);
        }
    });
}
```

来源：`ActionRequestProcessor.java`，第 151-184 行。`CompanionDeviceManagerService` 通过 Binder 接口将其公开为 `requestAction()` 和 `setRequestActionAllowList()`（参见 `CompanionDeviceManagerService.java`，第 799 和 807 行）。

### 52.7.2 可信设备（Trusted Devices）

`devicetrust/` 软件包建立并存储每个关联的会话密钥，以便两个配对设备能够相互识别为可信设备，而无需每次都重新运行完整的 UKEY2 证明握手。`TrustedDeviceProcessor` 在传输管理器上注册 `MESSAGE_REQUEST_TRUSTED_DEVICE`，并在传输连接时运行密钥交换：

```
frameworks/base/services/companion/java/com/android/server/companion/devicetrust/
    TrustedDeviceProcessor.java
    PskProvider.java               -- pre-shared-key provider interface
    BluetoothPasskeyProvider.java  -- "BT_PASSKEY" provider
    RandomKeyProvider.java         -- "RANDOM_KEY" provider
    TrustedDeviceStore.java        -- persisted session keys
```

```java
public class TrustedDeviceProcessor {
    private final SparseArray<Transport> mCurrentSessions = new SparseArray<>();
    private final Set<PskProvider> mPskProviders = new HashSet<>();
    // ...
    mTransportManager.addListener(MESSAGE_REQUEST_TRUSTED_DEVICE, mOnMessageReceivedListener);
    mTransportManager.addListener(mOnTransportChangedListener);
}
```

来源：`TrustedDeviceProcessor.java`，第 59-87 行。

密钥使用 HKDF（来自新的 `utils/` `CryptoUtils` 的 `hkdfExtract`/`hkdfExpand`）派生。可用的密钥集由可插拔的 `PskProvider` 实现提供，每个实现由 `NAME` 标识：`BluetoothPasskeyProvider`（`"BT_PASSKEY"`）和 `RandomKeyProvider`（`"RANDOM_KEY"`）。`CompanionDeviceManagerService` 动态注册和移除提供程序：

```java
mTrustedDeviceProcessor.addPskProvider(new RandomKeyProvider());
// ...
mTrustedDeviceProcessor.removePskProvider(RandomKeyProvider.NAME);
```

来源：`CompanionDeviceManagerService.java`，第 718-720 行。`PskProvider` 接口公开了一个单一的 `byte[] getKey(int userId, int associationId)` 方法（`PskProvider.java`，第 27-43 行），`loadKeysForUser()` 在用户解锁时快照可用的密钥（`TrustedDeviceProcessor.java`，第 111 行）。

### 52.7.3 省电豁免（Power Exemptions）

`powerexemption/` 软件包整合了设备关联时配套应用获得的省电和后台执行豁免。此前分散各处，现在由 `CompanionExemptionProcessor` 管理：

```
frameworks/base/services/companion/java/com/android/server/companion/powerexemption/
    CompanionExemptionProcessor.java
    CompanionExemptionStore.java
```

该处理器监听关联变更，当配套设备存在时，通过 `PowerExemptionManager` 将应用列入省电永久允许列表。当设备断开连接或关联被移除时，撤回豁免：

```java
public void exemptPackage(int userId, String packageName, boolean hasPresentDevices) {
    // ... resolve PackageInfo, then run as system ...
}
```

来源：`CompanionExemptionProcessor.java`，第 127 行。该处理器还使配套应用免于权限自动撤销（`updateAutoRevokeExemptions()`，第 212 行），并更新 `ActivityTaskManagerInternal` 的关联视图（`updateAtm()`，第 107 行）。`CompanionDeviceManagerService` 在用户解锁和软件包事件时驱动这些操作（参见 `CompanionDeviceManagerService.java`，第 209-211、303、327 和 335 行）。

### 52.7.4 关联的备份与恢复

顶层的 `BackupRestoreProcessor` 让关联能够在设备迁移或备份恢复周期中得以保留。它将关联磁盘存储和系统数据传输请求存储序列化为带有版本号的有效载荷，并在恢复时重新构建它们，将「待处理」的关联保留，直到拥有该关联的应用被重新安装：

```java
class BackupRestoreProcessor {
    private static final int BACKUP_AND_RESTORE_VERSION = 0;

    byte[] getBackupPayload(int userId) { /* ... */ }
    void applyRestoredPayload(byte[] payload, int userId) { /* ... */ }
    public void restorePendingAssociations(int userId, String packageName) { /* ... */ }
}
```

来源：`BackupRestoreProcessor.java`，第 48-209 行。当添加软件包时，`CompanionDeviceManagerService` 调用 `mBackupRestoreProcessor.restorePendingAssociations(userId, packageName)` 来完成绑定所有等待该应用的关联（`CompanionDeviceManagerService.java`，第 340 行）。

### 52.7.5 Health Connect 数据类型

Android 17 还增加了新的 Health Connect 记录类型，例如 `MenstrualCyclePhaseRecord`。这些不属于 CompanionDeviceManager 或 VirtualDeviceManager：它们完全位于 Health Connect（HealthFitness）主线上模块中，路径为 `packages/modules/HealthFitness/framework/java/android/health/connect/datatypes/MenstrualCyclePhaseRecord.java`，对应服务端辅助类位于 `packages/modules/HealthFitness/service/java/com/android/server/healthconnect/fitness/recordhelpers/MenstrualCyclePhaseRecordHelper.java`。配套应用（例如可穿戴设备）通过正常的 Health Connect 权限和 API 表面访问这些数据，而非通过 CDM 传输，因此这部分内容由 Health Connect 资料涵盖，而非本章范围。

---
## 52.8 计算机控制会话（Computer Control Sessions）

`virtual/computercontrol/` 软件包是 Android 17 中 VDM（虚拟设备管理器）新增的最大内容。它实现了**计算机控制（Computer Control）**：一种受控的、设备本机的自动化界面，其中经批准的代理程序（例如通过关联的 `remoteAiAgentSupported` 标志（见章节 52.2.1）公布的远程 AI 代理）可以在明确的用户同意和每个代理的白名单控制下，驱动虚拟显示器、注入输入事件并读取界面状态。

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/computercontrol/
    ComputerControlSessionProcessor.java   -- session lifecycle orchestrator
    ComputerControlSessionImpl.java        -- a single active session
    ComputerControlSessionRequest.java
    ComputerControlAllowlistController.java -- per-agent app allowlist + consent
    AutomatedPackagesRepository.java       -- which packages an agent may automate
    ComputerControlAudioCapture.java
    ComputerControlAudioInjector.java
    ComputerControlDataStore.java
    ComputerControlStatsController.java
    InteractiveMirrorImpl.java
    SessionLifecycle.java
    PausableTimer.java
```

### 52.8.1 服务集成（Service Integration）

`VirtualDeviceManagerService` 持有一个单独的 `ComputerControlSessionProcessor` 实例和一个 `IComputerControlConsentManager` 实例，两者都在构造时创建：

```java
private final ComputerControlSessionProcessor mComputerControlSessionProcessor;
private final IComputerControlConsentManager mComputerControlConsentManager;
// ...
mComputerControlSessionProcessor =
        new ComputerControlSessionProcessor(context, mLocalService, /* factory */ ...);
```

来源：`VirtualDeviceManagerService.java`，第 166-167 行和第 218-219 行。该处理器在服务的启动阶段被初始化（`initialize()`）并注册用于监控（第 284 行和第 319 行）。

### 52.8.2 请求会话（Requesting a Session）

客户端通过 VDM 的 Binder 接口请求自动化，该接口将请求转发给 `processNewSessionRequest()`。处理器首先检查可用性以及调用者的 `ACCESS_COMPUTER_CONTROL` 权限，然后将会话创建任务发布到其处理程序上：

```java
public void processNewSessionRequest(@NonNull ComputerControlSessionRequest request) {
    // ... validate ...
    mHandler.post(() -> createSession(request));
}
```

来源：`ComputerControlSessionProcessor.java`，第 177 行。可用性由 `isComputerControlAvailable()`（第 290 行）控制，该函数从 `VirtualDeviceManagerService.java` 第 757 行被调用。

VDM 服务、会话处理器、白名单控制器和活跃会话之间的关系：

```mermaid
flowchart TD
    Client["Agent app<br/>(ACCESS_COMPUTER_CONTROL)"] -->|requestSession| VDMS[VirtualDeviceManagerService]
    VDMS -->|processNewSessionRequest| CCP[ComputerControlSessionProcessor]
    CCP -->|"isComputerControlAvailable()"| ALC[ComputerControlAllowlistController]
    ALC -->|consent + per-agent allowlist| Consent[IComputerControlConsentManager]
    CCP -->|createSession| Session[ComputerControlSessionImpl]
    Session -->|hosts| VD[VirtualDeviceImpl]
    VD -->|virtual display + input| Target["Automated app<br/>on virtual display"]
    Session -->|"audio capture/inject"| Audio["ComputerControlAudioCapture<br/>ComputerControlAudioInjector"]
```

### 52.8.3 每个代理的白名单与同意（The Per-Agent Allowlist and Consent）

`ComputerControlAllowlistController` 强制执行某个代理程序允许自动化哪些软件包。处理器公开了每个代理的白名单管理功能，供代理程序声明其目标：

```java
public void addAppToAutomatableAppListForAgent(int agentUid, String agentPackageName, ...);
public void removeAppFromAutomatableAppListForAgent(int agentUid, ...);
public void clearAutomatableAppListForAgent(int agentUid, String agentPackageName);
public String[] getAutomatableAppListForAgent(int agentUid, String agentPackageName);
```

来源：`ComputerControlSessionProcessor.java`，第 346-392 行。在目标可以被自动化之前，控制器会检查代理程序是否已获批准（`isPackageApprovedToRunAutomation()`，第 399 行）以及该目标是否可自动化（`isPackageTargetableForAutomation()`，第 407 行）。`ACCESS_COMPUTER_CONTROL` 权限本身在 `ComputerControlAllowlistController` 内部强制执行（参见 `ComputerControlAllowlistController.java`，第 234 行）。

### 52.8.4 会话生命周期（Session Lifecycle）

计算机控制会话在虚拟显示器上运行。`createSession()` 通过注入的工厂构建一个 `VirtualDeviceImpl` 实例，连接代理程序的输入和音频路径，并跟踪该会话，以便 VDM 服务能够回答 `isComputerControlSession(deviceId)` 和 `isComputerControlDisplay(displayId)`。会话可以通过用户意图关闭（`closeSessionByUserIntent()`，第 473 行），并支持从一个镜像显示器接管到另一个的切换。配套的音频路径（`ComputerControlAudioCapture` / `ComputerControlAudioInjector`）让代理程序能够通过该会话收听和说话，而 `InteractiveMirrorImpl` 提供了代理程序驱动的交互式镜像界面。

来源：`ComputerControlSessionProcessor.java`，第 424-473 行；`VirtualDeviceManagerService.java`，第 395 行和第 599 行。

---
## 52.9 跨设备同步（CrossDeviceSync）服务

到目前为止，本章介绍的所有内容都位于 `system_server` 中：第 52.3.7 节的 `CrossDeviceSyncController` 是一个框架组件，负责通过 CDM 传输中介电话（call）元数据。Android 17 还附带了一个独立的、更大的应用层服务，它是 CDM 关联/传输机制在通用数据同步方面的主要生产消费者。它位于框架之外，作为一个独立的平台应用存在：

```
packages/services/CrossDeviceSync/
```

尽管名称相似，但这并非框架端的控制器。它是一个有权限的、平台签名的应用（`com.android.crossdevicesync`），其职责是保持任意功能状态——飞行模式、上下文「模式（modes）」以及类似的设备设置——在手机与可穿戴设备之间同步，完全基于第 52.2 节和第 52.3 节构建的 CDM 安全传输。它的代码都不在 `system_server` 中运行；它像任何其他伴侣应用一样，通过公开的 `CompanionDeviceManager` SDK 与 CDM 通信，只是拥有更高的权限。

### 52.9.1 它是什么以及如何打包

`CrossDeviceSync` 被声明为一个有权限的、平台证书签名的 `android_app`，而不是一个 `system_server` jar：

```
android_app {
    name: "CrossDeviceSync",
    defaults: ["platform_app_defaults"],
    certificate: "platform",
    privileged: true,
    // ...
}
```

源码位置：
`packages/services/CrossDeviceSync/Android.bp`（`android_app` 块；整个项目带有 2025 版权声明和 `default_team: trendy_team_wear_wear_frameworks`，标志着它是 Android 17 中新增的可穿戴组件）。

其清单文件将应用声明为 `persistent`（持久）、`directBootAware`（直接启动感知），并受功能标志保护，而且——关键的是——它请求了本章从框架端描述的那些相同的伴侣（companion）权限：

```xml
<uses-permission android:name="android.permission.MANAGE_COMPANION_DEVICES" />
<uses-permission android:name="android.permission.USE_COMPANION_TRANSPORTS" />
<uses-permission android:name="android.permission.INTERACT_ACROSS_USERS" />
<uses-permission android:name="android.permission.NETWORK_AIRPLANE_MODE" />
```

源码位置：
`packages/services/CrossDeviceSync/AndroidManifest.xml`。`USE_COMPANION_TRANSPORTS` 正是第 52.1.2 节列出的、作为附加系统数据传输门的权限，而 `MANAGE_COMPANION_DEVICES` 是用于跨用户查询关联的管理权限。清单还注册了两个组件：`SyncService` 和 `BootReceiver`。

`BootReceiver` 监听 `LOCKED_BOOT_COMPLETED`（这样它可以在用户解锁前启动，因为关联数据存储在设备加密存储中，如第 52.1.3 节所述），并且仅为系统用户启动此服务，在其他所有用户上禁用自身：

```java
if (context.getUser().equals(UserHandle.SYSTEM)) {
    context.startService(new Intent(context, SyncService.class));
} else {
    // disable the boot receiver for non-system users
}
```

源码位置：
`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/BootReceiver.java`，第 42-61 行。

### 52.9.2 SyncService 和组件图

`SyncService` 是一个普通的 `android.app.Service`——它在生产环境中不可绑定（在插桩测试之外，`onBind()` 返回 `null`）。它的所有工作都在 `onCreate()` 中完成，该方法通过一个 `SyncServiceInjector` 构建一组固定的协作对象，并依次初始化每一个：

```java
mNetworkManager.init();
mMetadataPublisher.init();
mNotificationHelper.init();
for (var entry : mFeatureManagerSuppliers.entrySet()) {
    FeatureManager featureManager = entry.getValue().get();
    featureManager.init();
    mFeatureManagers.add(featureManager);
}
```

源码位置：
`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/services/SyncService.java`，第 79-97 行（销毁过程是 `onDestroy()` 中的镜像，第 100-114 行）。

`SyncServiceInjectorImpl` 连接了整个组件图。各个组件及其与本章已涵盖内容的映射关系如下：

| 组件 | 作用 | CDM 挂钩（已在章节中介绍） |
|-----------|------|------------------------|
| `NetworkManager` | 追踪关联/传输/存在，拥有每个功能的「网络（networks）」 | 关联 + 传输 + 存在（第 52.2 节、第 52.3 节） |
| `Messenger` | 通过传输进行可靠的批量消息投递 | `CompanionDeviceManager.sendMessage`（第 52.3.2 节） |
| `CompanionActionController` | 要求伴侣应用扫描/广播/附加传输 | 动作请求（第 52.7.1 节） |
| `Advertiser` / `Scanner` | 驱动 `REQUEST_NEARBY_ADVERTISING` / `REQUEST_NEARBY_SCANNING` | 动作请求（第 52.7.1 节） |
| `MetadataPublisher` | 写入每个用户的 CDM 元数据以便发现 | DataSync 元数据（第 52.3.6 节） |
| `FeatureManager`（x2） | 基于网络的每个功能同步逻辑 | 不适用（应用层） |
| `SharedDataStore` | 基于 Submerge 的、最终一致的每个功能存储 | 不适用（应用层） |

源码位置：
`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/services/SyncServiceInjectorImpl.java`，第 110-204 行。

### 52.9.3 基于 CDM 传输运行

该服务从不打开自己的套接字。每个接触远程设备的协作对象都通过一个单一的 `CompanionDeviceManagerProxy` 来工作，这是一个围绕公开的 `android.companion.CompanionDeviceManager` 的薄测试封装。它的方法列表就像是本章所介绍的 CDM 表面的索引：`getAllAssociations`、`addOnAssociationsChangedListener`、`addOnTransportsChangedListener`、`setOnDevicePresenceEventListener`、`sendMessage` / `addOnMessageReceivedListener`、`requestAction` / `setOnActionResultListener`，以及 `setLocalMetadata` / `getLocalMetadata`。

源码位置：
`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/common/CompanionDeviceManagerProxy.java`，第 33-110 行。

`NetworkManager.init()` 是它挂接到框架的地方：它用当前的关联初始化自身，然后订阅关联变化、传输变化，并注册信使（messenger）的消息监听器：

```java
processAssociationsAndMessagesLocked(
        mCompanionDeviceManager.getAllAssociations(UserHandle.USER_ALL));
mCompanionDeviceManager.addOnAssociationsChangedListener(
        mMainExecutor, mOnAssociationsChanged, UserHandle.USER_ALL);
mCompanionDeviceManager.addOnTransportsChangedListener(
        mMainExecutor, mOnTransportChanged);
mMessenger.init();
mMessenger.registerMessageListener(mMainExecutor, mOnMessage);
mCompanionActionController.init();
```

源码位置：
`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/network/NetworkManagerImpl.java`，第 137-152 行。

实际的字节流通过单一的 CDM 消息类型传输。`MessengerImpl` 注册并使用 `CompanionDeviceManager.MESSAGE_ONEWAY_CROSS_DEVICE_SYNC` 来发送和接收：

```java
mCompanionDeviceManager.addOnMessageReceivedListener(
        mMainExecutor,
        CompanionDeviceManager.MESSAGE_ONEWAY_CROSS_DEVICE_SYNC,
        mMessageListener);
// ... and on the send path:
mCompanionDeviceManager.sendMessage(
        CompanionDeviceManager.MESSAGE_ONEWAY_CROSS_DEVICE_SYNC,
        encodedMessage,
        new int[] {associationId});
```

源码位置：
`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/network/messenger/MessengerImpl.java`，第 109-112 行和第 658-661 行。该常量在框架中定义为 `MESSAGE_ONEWAY_CROSS_DEVICE_SYNC = 0x43676883`（`+CDS` 标签），位于 `frameworks/base/core/java/android/companion/CompanionDeviceManager.java` 的第 405 行。其高字节 `0x43` 使其成为第 52.3.2 节分类下的单向消息，因此 CDM 通过安全传输发送它而不期望得到响应。

由于底层 CDM 消息是「发后不理（fire-and-forget）」的，信使层在其之上构建了自己的可靠性机制：它将出站消息和确认（ACK）批量打包成一个 `BatchedMessage`，通过定时器进行重试，并使用远程实例 ID 在重新连接后去重。相关的超时时间（`RETRY_DELAY_MS`、`WAITING_FOR_TRANSPORT_TIMEOUT`、`WAITING_FOR_ACK_TIMEOUT`）在 `MessengerImpl.java` 的第 59-61 行声明。

在任何传输存在之前，服务必须促使伴侣端启动。`CompanionActionController` 使用第 52.7.1 节中的 Android 17 动作请求机制——它向其关联发出 `REQUEST_TRANSPORT`、`REQUEST_NEARBY_SCANNING` 和 `REQUEST_NEARBY_ADVERTISING` 动作请求，并观察结果：

```java
mCompanionDeviceManager.requestAction(
        new ActionRequest.Builder(
                        ActionRequest.REQUEST_TRANSPORT, ActionRequest.OP_DEACTIVATE)
                .build(),
        mPackageName,
        associationIds);
```

源码位置：
`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/network/companion/CompanionActionControllerImpl.java`，第 112-130 行。因此，该服务也是新的 `actionrequest/` 处理器的规范客户端：第 52.7.1 节描述了框架端（`ActionRequestProcessor` 验证 `STATEFUL_ACTIONS`），而这是驱动它的应用端。

从本地功能变化到 CDM 传输并返回的端到端数据流：

```mermaid
flowchart TD
    subgraph App["CrossDeviceSync app (com.android.crossdevicesync)"]
        FM["FeatureManager<br/>(airplane mode / contextual mode)"]
        SDS["SharedDataStore<br/>(Submerge, SQLite)"]
        NM[NetworkManager]
        MSG[Messenger]
        CAC[CompanionActionController]
        PROXY[CompanionDeviceManagerProxy]
    end

    subgraph FW["system_server (CDM, sections 52.1-52.3)"]
        CDMS[CompanionDeviceManagerService]
        TM[CompanionTransportManager]
        ST["SecureTransport<br/>(UKEY2)"]
    end

    Remote["Paired device<br/>(e.g. wearable)"]

    FM -->|"local state change"| SDS
    SDS -->|"sendMessage(networkId, assoc, bytes)"| MSG
    CAC -->|"requestAction(REQUEST_TRANSPORT)"| PROXY
    MSG -->|"MESSAGE_ONEWAY_CROSS_DEVICE_SYNC"| PROXY
    NM -->|"association / transport / presence listeners"| PROXY
    PROXY -->|"public CompanionDeviceManager SDK"| CDMS
    CDMS --> TM
    TM --> ST
    ST <-->|"encrypted bytes"| Remote
    PROXY -.->|"onMessageReceived (inbound)"| MSG
    MSG -.->|"deliver to network"| SDS
```

### 52.9.4 功能管理器（Feature Managers）和共享数据存储（Shared Data Store）

同步逻辑被拆分为独立的 `FeatureManager` 插件。Android 17 提供了两个，在注入器中按名称注册：

- `AirplaneModeSyncManager`（"ApmSyncManager"）——在手机和手表之间同步飞行模式。
- `ContextualModeSyncManager`（"CtxModeSyncManager"）——同步上下文「模式（modes）」（一个用户特定的设置状态）。

源码位置：
`SyncServiceInjectorImpl.java`，第 183-204 行。每个功能在 `NetworkManager` 上创建一个命名的 `Network`（例如飞行模式功能使用 `NETWORK_ID = "apm_sync_network"`），并将其状态存储在一个 `SharedDataStore` 中，它被描述为「一个与远程设备同步的数据存储……最终在其他授权设备之间同步」（`SharedDataStore.java`，第 30-37 行）。具体实现 `SubmergeSharedDataStore` 将 Google 的 Submerge 最终一致性同步库层叠在特定功能的 SQLite 数据库之上；全局数据库为 `cross_device_sync_global_db`（`SyncServiceInjectorImpl.java`，第 77 行）。

飞行模式功能还回连到第 52.2.1 节中的每个关联的 `systemDataSyncFlags`：它根据 `CompanionDeviceManager.FEATURE_CROSS_DEVICE_SYNC` 和 `CompanionDeviceManager.FLAG_AIRPLANE_MODE` 来决定对于给定关联是否启用同步（`AirplaneModeSyncManager.java`，第 19-23 行的导入）。这正是框架端 `DataSyncProcessor`（第 52.3.6 节）和 `CHANGE_TYPE_UPDATED_DATA_SYNC_TYPES`（第 52.2.5 节）管理的相同标志位掩码——应用和框架通过它就能达成哪些功能处于活动状态的共识。

最后，`MetadataPublisher` 写入每个用户的 CDM 元数据（`putBooleanMetaData` / `putIntMetaData` / `putStringMetaData`），以便远程设备可以发现本设备支持什么。这些元数据通过第 52.3.6 节的 DataSync 路径传输，经由代理的 `setLocalMetadata` / `getLocalMetadata`（`MetadataPublisher.java`，第 20-37 行）。

### 52.9.5 调试接口

在可调试构建中，`SyncService.dump()` 同时充当 shell 命令入口点。`SyncServiceShellCommand` 支持一个维护命令 `reset notifications`，用于清除限速的同步通知：

```bash
adb shell dumpsys activity service com.android.crossdevicesync/.services.SyncService \
    reset notifications
```

在不可调试构建中，同样的 `dump()` 会回退到打印 `NetworkManager`、`MetadataPublisher` 以及每个功能的状态。源码位置：`SyncService.java`，第 125-140 行；`packages/services/CrossDeviceSync/src/com/android/crossdevicesync/services/SyncServiceShellCommand.java`，第 33-67 行。

简而言之，`CrossDeviceSync` 是对应于第 52.3.6 节和第 52.3.7 节中进程内控制器的产品化应用层版本：一个具有权限的可穿戴伴侣应用，它将原始的 CDM 关联、传输、存在、动作和元数据原语转化为一个最终一致的多功能同步架构，而无需在 `system_server` 中添加任何内容。
## 52.10 尝试一下（Try It）

### 52.10.1 检查配套设备关联（Inspect Companion Device Associations）

列出用户 0 的所有关联：

```bash
adb shell cmd companiondevice list 0
```

示例输出：

```
Association{id=1,
  userId=0,
  packageName=com.google.android.gms,
  deviceMacAddress=AA:BB:CC:DD:EE:FF,
  displayName=Pixel Watch,
  deviceProfile=android.app.role.COMPANION_DEVICE_WATCH,
  selfManaged=false,
  notifyOnDeviceNearby=true,
  revoked=false,
  pending=false,
  timeApproved=1710000000000,
  lastTimeConnected=1710100000000}
```

### 52.10.2 通过 Shell 创建测试关联（Create a Test Association via Shell）

创建用于测试的自管理关联：

```bash
adb shell cmd companiondevice associate \
    --userId 0 \
    --package com.example.myapp \
    --self-managed \
    --display-name "Test Device"
```

### 52.10.3 检查虚拟设备（Inspect Virtual Devices）

转储所有虚拟设备的状态：

```bash
adb shell dumpsys companion_device_manager
```

这会输出完整状态，包括：

- 活跃关联（Active associations）
- 活跃传输（Active transports）
- 虚拟设备及其显示
- 每个虚拟设备的输入设备
- 传感器控制器（Sensor controllers）

针对特定虚拟设备的信息：

```bash
adb shell dumpsys companion_device_manager virtual_devices
```

### 52.10.4 使用 VirtualDeviceManager API（Using the VirtualDeviceManager API）

要以编程方式创建虚拟设备，应用需要：

1. 一个具有合适设备配置文件的 CDM 关联。
2. `CREATE_VIRTUAL_DEVICE` 权限（普通权限）。
3. 对于某些功能，需要额外权限：
   - `ADD_TRUSTED_DISPLAY`：用于剪贴板策略自定义。
   - `ADD_ALWAYS_UNLOCKED_DISPLAY`：用于始终解锁的显示。
   - `ADD_MIRROR_DISPLAY`：用于镜像显示。
   - `ACCESS_COMPUTER_CONTROL`：用于计算机控制功能。

示例代码流程：

```java
// Step 1: Create a CompanionDeviceManager association
CompanionDeviceManager cdm = getSystemService(CompanionDeviceManager.class);
AssociationRequest request = new AssociationRequest.Builder()
        .setDeviceProfile(AssociationRequest.DEVICE_PROFILE_APP_STREAMING)
        .setDisplayName("My Companion")
        .setSelfManaged(true)
        .build();
cdm.associate(request, callback, handler);

// Step 2: In the callback, create a virtual device
VirtualDeviceManager vdm = getSystemService(VirtualDeviceManager.class);
VirtualDeviceParams params = new VirtualDeviceParams.Builder()
        .setDevicePolicy(VirtualDeviceParams.POLICY_TYPE_AUDIO,
                VirtualDeviceParams.DEVICE_POLICY_CUSTOM)
        .setName("Streaming Device")
        .build();
VirtualDevice device = vdm.createVirtualDevice(associationInfo.getId(), params);

// Step 3: Create a virtual display
VirtualDisplay display = device.createVirtualDisplay(
        new VirtualDisplayConfig.Builder("MyDisplay", 1920, 1080, 240)
                .build(),
        callback, handler);

// Step 4: Create input devices
VirtualTouchscreenConfig touchConfig = new VirtualTouchscreenConfig.Builder(1920, 1080)
        .setAssociatedDisplayId(display.getDisplay().getDisplayId())
        .build();
device.createVirtualTouchscreen(touchConfig);
```

### 52.10.5 调试传输问题（Debugging Transport Issues）

检查活跃传输：

```bash
adb shell dumpsys companion_device_manager transports
```

为测试覆盖传输类型：

```bash
# Force raw (unencrypted) transport
adb shell cmd companiondevice override-transport-type 1

# Force secure transport
adb shell cmd companiondevice override-transport-type 2

# Reset to default
adb shell cmd companiondevice override-transport-type 0
```

### 52.10.6 检查窗口策略（Inspecting Window Policy）

查看哪些 Activity 在虚拟显示上被阻止：

```bash
adb logcat -s GenericWindowPolicyController
```

寻找如下日志消息：

```
D GenericWindowPolicyController: Virtual device activity launch disallowed
    on display 2, reason: Activity launch disallowed by policy: com.example/.SecretActivity
```

### 52.10.7 测试传感器注入（Testing Sensor Injection）

虚拟传感器出现在标准传感器列表中。验证方法：

```bash
adb shell dumpsys sensorservice
```

通过 VDM 创建的虚拟传感器将显示在 `VirtualSensorConfig` 中指定的设备 ID 和名称。

### 52.10.8 监控音频路由（Monitoring Audio Routing）

监控虚拟设备的音频路由变化：

```bash
adb logcat -s VirtualAudioController
```

需要关注的关键消息：

```
I VirtualAudioController: Audio is playing, do not change rerouted apps
I VirtualAudioController: The last playing app removed, delay change rerouted apps
```

### 52.10.9 摄像头访问阻止（Camera Access Blocking）

监控虚拟设备上的摄像头阻止：

```bash
adb logcat -s CameraAccessController
```

寻找：

```
D CameraAccessController: startBlocking() cameraId: 0 packageName: com.example.camera
```

### 52.10.10 关键源文件参考（Key Source Files Reference）

为快速参考，以下列出了本章讨论的所有关键源文件，按子系统分类：

**CompanionDeviceManager 核心（CompanionDeviceManager Core）：**

| 文件（File） | 路径（Path） |
|------|------|
| 服务入口点 | `frameworks/base/services/companion/java/com/android/server/companion/CompanionDeviceManagerService.java` |
| 内部 API | `frameworks/base/services/companion/java/com/android/server/companion/CompanionDeviceManagerServiceInternal.java` |
| Shell 命令 | `frameworks/base/services/companion/java/com/android/server/companion/CompanionDeviceShellCommand.java` |
| 配置 | `frameworks/base/services/companion/java/com/android/server/companion/CompanionDeviceConfig.java` |

**关联（Association）：**

| 文件 | 路径 |
|------|------|
| 请求处理 | `frameworks/base/services/companion/java/com/android/server/companion/association/AssociationRequestsProcessor.java` |
| CRUD 存储 | `frameworks/base/services/companion/java/com/android/server/companion/association/AssociationStore.java` |
| 磁盘持久化 | `frameworks/base/services/companion/java/com/android/server/companion/association/AssociationDiskStore.java` |
| 解除关联 | `frameworks/base/services/companion/java/com/android/server/companion/association/DisassociationProcessor.java` |
| 闲置清理 | `frameworks/base/services/companion/java/com/android/server/companion/association/InactiveAssociationsRemovalService.java` |

**传输与安全（Transport and Security）：**

| 文件 | 路径 |
|------|------|
| 传输基类 | `frameworks/base/services/companion/java/com/android/server/companion/transport/Transport.java` |
| 原始传输 | `frameworks/base/services/companion/java/com/android/server/companion/transport/RawTransport.java` |
| 安全传输 | `frameworks/base/services/companion/java/com/android/server/companion/transport/SecureTransport.java` |
| 传输管理器 | `frameworks/base/services/companion/java/com/android/server/companion/transport/CompanionTransportManager.java` |
| 安全通道 | `frameworks/base/services/companion/java/com/android/server/companion/securechannel/SecureChannel.java` |
| 认证验证器 | `frameworks/base/services/companion/java/com/android/server/companion/securechannel/AttestationVerifier.java` |

**设备存在（Device Presence）：**

| 文件 | 路径 |
|------|------|
| 存在处理 | `frameworks/base/services/companion/java/com/android/server/companion/devicepresence/DevicePresenceProcessor.java` |
| BLE 处理 | `frameworks/base/services/companion/java/com/android/server/companion/devicepresence/BleDeviceProcessor.java` |
| 蓝牙处理 | `frameworks/base/services/companion/java/com/android/server/companion/devicepresence/BluetoothDeviceProcessor.java` |
| 应用绑定 | `frameworks/base/services/companion/java/com/android/server/companion/devicepresence/CompanionAppBinder.java` |

**数据传输（Data Transfer）：**

| 文件 | 路径 |
|------|------|
| 权限同步 | `frameworks/base/services/companion/java/com/android/server/companion/datatransfer/SystemDataTransferProcessor.java` |
| 上下文同步 | `frameworks/base/services/companion/java/com/android/server/companion/datatransfer/contextsync/CrossDeviceSyncController.java` |
| 任务连续性 | `frameworks/base/services/companion/java/com/android/server/companion/datatransfer/continuity/TaskContinuityManagerService.java` |

**Android 17 CDM 子系统（Android 17 CDM Subsystems）：**

| 文件 | 路径 |
|------|------|
| 操作请求 | `frameworks/base/services/companion/java/com/android/server/companion/actionrequest/ActionRequestProcessor.java` |
| 受信设备 | `frameworks/base/services/companion/java/com/android/server/companion/devicetrust/TrustedDeviceProcessor.java` |
| 电源豁免 | `frameworks/base/services/companion/java/com/android/server/companion/powerexemption/CompanionExemptionProcessor.java` |
| 备份/恢复 | `frameworks/base/services/companion/java/com/android/server/companion/BackupRestoreProcessor.java` |
| 共享包存储 | `frameworks/base/services/companion/java/com/android/server/companion/utils/PersistableBundleStore.java` |

**VirtualDeviceManager：**

| 文件 | 路径 |
|------|------|
| VDM 服务 | `frameworks/base/services/companion/java/com/android/server/companion/virtual/VirtualDeviceManagerService.java` |
| 设备实现 | `frameworks/base/services/companion/java/com/android/server/companion/virtual/VirtualDeviceImpl.java` |
| 窗口策略 | `frameworks/base/services/companion/java/com/android/server/companion/virtual/GenericWindowPolicyController.java` |
| 输入控制器 | `frameworks/base/services/companion/java/com/android/server/companion/virtual/InputController.java` |
| 传感器控制器 | `frameworks/base/services/companion/java/com/android/server/companion/virtual/SensorController.java` |
| 摄像头控制器 | `frameworks/base/services/companion/java/com/android/server/companion/virtual/CameraAccessController.java` |
| 音频控制器 | `frameworks/base/services/companion/java/com/android/server/companion/virtual/audio/VirtualAudioController.java` |
| 计算机控制（Android 17） | `frameworks/base/services/companion/java/com/android/server/companion/virtual/computercontrol/ComputerControlSessionProcessor.java` |

---
## 概述

CompanionDeviceManager（CDM）和 VirtualDeviceManager（VDM）共同构成了一个用于多设备 Android 体验的完整框架：

- **CDM** 处理信任关系：发现、用户同意、关联持久化、存在检测、安全传输和数据同步。其模块化的处理器架构保持各个关注点隔离，而 `AssociationStore` 提供了带有变更通知的统一数据层。
- **VDM** 处理虚拟表示：创建具有细粒度活动策略的虚拟显示屏、注入来自远程硬件的输入、路由伴生设备之间的音频、提供虚拟传感器以及控制相机访问。`GenericWindowPolicyController` 在 WindowManager 级别强制实施安全策略，确保只有经过授权的活动才能出现在虚拟表面上。
- **传输层**将它们连接在一起：使用带有认证验证的 UKEY2 加密通道，在配对设备之间传输权限同步数据、通话元数据、任务切换消息和自定义应用程序数据。
- **安全模型**是分层的：CDM 权限把关关联创建、设备配置文件控制角色授权、传输加密保护传输中的数据、相机注入阻止未经授权的硬件访问，以及窗口策略防止敏感活动泄露到远程显示屏。
- **Android 17 新增功能**扩展了框架：CDM 获得了持久化的信任设备密钥（`devicetrust/`）和统一的电源豁免（`powerexemption/`），以新的结果常量扩展了现有的操作请求路径（`actionrequest/`，从 Android 16 延续而来），并保留了关联备份/恢复；而 VDM 获得了计算机控制会话（`virtual/computercontrol/`），允许经过批准的代理在明确的每个代理同意下，在虚拟显示屏上自动化应用。

这种架构支持从智能手表配对到完整桌面级应用流等多种用例，所有这些都构建在相同的基础设施之上。