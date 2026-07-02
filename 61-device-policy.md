# 第61章：设备策略与Android企业版

Android Enterprise 是 API、基础设施组件和管理模式的统称，使组织能够大规模管理 Android 设备。其核心是「**设备策略框架（Device Policy Framework）**」——一个以 `DevicePolicyManagerService`（DPMS）为中心的系统服务器子系统，它将高层的企业意图（例如“要求六位数字 PIN”、“在工作资料中禁用相机”）转化为整个 Android 技术栈中具体、强制执行的变更。本章将追踪真实 AOSP 源代码中的每一条主要路径，从声明管理员组件的 XML 元数据开始，经过 25,000 行的 DPMS 实现，进入策略引擎解析层，再到各个子系统执行器，使每个策略生效。

---
## 61.1 企业架构

### 61.1.1 问题空间

企业移动管理（Enterprise Mobility Management，EMM）必须协调两个对立的需求：

1. **企业管控**——组织需要强制执行安全策略、部署应用、推送配置、在设备丢失时擦除数据以及审计活动。
2. **用户隐私**——员工不希望雇主看到个人照片、阅读个人消息，或在下班后追踪其位置。

Android Enterprise 通过用户空间隔离（工作资料）、权限层级（设备所有者 vs. 资料所有者）以及细粒度策略 API（现代 AOSP 中超过 250 个可独立控制的策略）的组合来解决这一矛盾。

### 61.1.2 管理模式

Android 定义了四种主要管理模式，每种模式在 IT 控制与用户自由之间提供了不同的权衡：

```
Management Mode       | Device Ownership | Profile Ownership | Typical Scenario
----------------------|------------------|-------------------|------------------
Fully Managed         | IT org           | N/A               | Company-issued device
Work Profile (BYOD)   | Employee         | IT org            | Personal device
COPE                  | IT org           | IT org            | Company device, personal use
Legacy Device Admin   | Employee         | N/A               | Pre-Android 5.0 compatibility
```

```mermaid
graph TB
    subgraph "Fully Managed Device"
        FMD_DO[Device Owner DPC]
        FMD_SYS[System Apps]
        FMD_WORK[Enterprise Apps]
        FMD_DO --> FMD_SYS
        FMD_DO --> FMD_WORK
    end

    subgraph "Work Profile (BYOD)"
        WP_PERSONAL["Personal Profile<br/>User 0"]
        WP_MANAGED["Work Profile<br/>User 10"]
        WP_PO[Profile Owner DPC]
        WP_PERSONAL -. "cross-profile<br/>intent filters" .-> WP_MANAGED
        WP_PO --> WP_MANAGED
    end

    subgraph "COPE"
        COPE_DO[Device Owner DPC]
        COPE_PERSONAL["Personal Profile<br/>User 0"]
        COPE_WORK["Work Profile<br/>User 10"]
        COPE_PO[Profile Owner DPC]
        COPE_DO --> COPE_PERSONAL
        COPE_PO --> COPE_WORK
        COPE_DO -. "org-owned<br/>restrictions" .-> COPE_PERSONAL
    end
```

### 61.1.3 设备所有者（Device Owner）

设备所有者（Device Owner，DO）是一种设备策略客户端（Device Policy Client，DPC）应用，拥有对整个设备的完全管理权限。它在初始设置向导期间（或通过 `adb` 用于开发）进行配置。在源码层面，设备所有者通过以下方式追踪：

```
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/Owners.java
class Owners {
    @GuardedBy("mData")
    private final OwnersData mData;
    // mData.mDeviceOwner holds the OwnerInfo for the Device Owner
    // mData.mDeviceOwnerUserId identifies which user the DO runs as
}
```

关键特征：

- **单例**：每台设备只能存在一个设备所有者。
- **配置**：在开箱即用体验（Out-of-Box Experience，OOBE）期间通过 NFC 碰触、二维码、零接触注册或 `adb shell dpm set-device-owner` 设置。
- **作用范围**：可以设置全局策略（Wi-Fi、时区、系统更新策略、出厂重置保护）以及每个用户的策略。
- **无法移除**：一旦设置，设备所有者只能通过出厂重置（或 DO 自身调用 `clearDeviceOwnerApp()`）来移除。

DPMS 通过统计记录常量追踪管理模式：

```
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   DevicePolicyManagerService.java (line ~244-250)
import static com.android.server.devicepolicy.DevicePolicyStatsLog
    .DEVICE_POLICY_MANAGEMENT_MODE__MANAGEMENT_MODE__DEVICE_OWNER;
import static com.android.server.devicepolicy.DevicePolicyStatsLog
    .DEVICE_POLICY_MANAGEMENT_MODE__MANAGEMENT_MODE__COPE;
import static com.android.server.devicepolicy.DevicePolicyStatsLog
    .DEVICE_POLICY_MANAGEMENT_MODE__MANAGEMENT_MODE__PROFILE_OWNER;
```

### 61.1.4 资料所有者（Profile Owner）

资料所有者（Profile Owner，PO）管理单个 Android 用户（通常是托管资料）。与设备所有者不同，一台设备上可以共存多个资料所有者（每个用户一个）。`Owners` 类将它们存储在 `SparseArray` 中：

```
// Owners.java (within OwnersData)
// mData.mProfileOwners is SparseArray<OwnerInfo> keyed by userId
```

当 `Owners` 类从磁盘加载配置时，会将所有者信息推送至多个子系统：

```java
// Owners.java, load()
void load() {
    synchronized (mData) {
        int[] usersIds =
            mUserManager.getAliveUsers().stream().mapToInt(u -> u.id).toArray();
        mData.load(usersIds);
        // ... push to DeviceStateCache, ActivityTaskManager, PackageManager
        notifyChangeLocked();
        pushDeviceOwnerUidToActivityTaskManagerLocked();
        pushProfileOwnerUidsToActivityTaskManagerLocked();
    }
}
```

### 61.1.5 COPE（企业自有、个人可用）

COPE 是 Android 11 引入的一种混合模式。设备为企业所有（存在设备所有者），但用户也有个人资料。资料所有者在工作资料中运行，设备所有者可以对个人侧施加某些限制。

COPE 关系通过配置参数进行编码：

```java
// frameworks/base/core/java/android/app/admin/ManagedProfileProvisioningParams.java
public final class ManagedProfileProvisioningParams implements Parcelable {
    private final boolean mOrganizationOwnedProvisioning;
    // When true, the profile owner gains elevated privileges over
    // the personal profile (e.g., suspending personal apps).
}
```

`UserManagerInternal` 中的所有者类型追踪区分了三种情况：

```java
// Referenced by DevicePolicyManagerService.java
import static com.android.server.pm.UserManagerInternal.OWNER_TYPE_DEVICE_OWNER;
import static com.android.server.pm.UserManagerInternal.OWNER_TYPE_PROFILE_OWNER;
import static com.android.server.pm.UserManagerInternal
    .OWNER_TYPE_PROFILE_OWNER_OF_ORGANIZATION_OWNED_DEVICE;
```

### 61.1.6 BYOD（自带设备）

在 BYOD 模式下，设备属于员工。仅创建工作资料，资料所有者仅管理该资料。IT 管理员对个人侧没有任何控制权。这是最尊重隐私的管理模式。

### 61.1.7 管理模式决策流程

```mermaid
flowchart TD
    START([Device Setup Begins])
    Q1{Who owns the device?}
    Q2{Personal use needed?}
    Q3{Work profile only?}

    START --> Q1
    Q1 -- "Organization" --> Q2
    Q1 -- "Employee" --> Q3

    Q2 -- "Yes" --> COPE["COPE Mode<br/>DO + PO in work profile"]
    Q2 -- "No" --> FULLY["Fully Managed<br/>Device Owner only"]

    Q3 -- "Yes" --> BYOD["Work Profile / BYOD<br/>PO in managed profile"]
    Q3 -- "No" --> LEGACY["Legacy Device Admin<br/>Deprecated"]

    style COPE fill:#f9f,stroke:#333,stroke-width:2px
    style FULLY fill:#bbf,stroke:#333,stroke-width:2px
    style BYOD fill:#bfb,stroke:#333,stroke-width:2px
    style LEGACY fill:#fbb,stroke:#333,stroke-width:2px
```

### 61.1.8 管理模式详解：策略作用范围矩阵

以下矩阵展示了每种管理模式下可用的 DPM API。理解这些作用范围对于构建 DPC 至关重要。

```
API Category             | DO   | PO (BYOD) | PO (COPE) | Legacy Admin
-------------------------|------|-----------|-----------|-------------
Password quality         | Yes  | Work only | Work+Dev  | Yes
Camera disable           | Yes  | Work only | Work+Dev  | Yes
Screen capture disable   | Yes  | Work only | Work only | No
Wi-Fi configuration      | Yes  | No        | No        | No
System update policy     | Yes  | No        | No        | No
Factory reset            | Yes  | Profile   | Profile   | Yes
Lock now                 | Yes  | Work lock | Both      | Yes
Install CA cert          | Yes  | Work only | Work only | No
Security logging         | Yes  | No        | Yes       | No
Network logging          | Yes  | No        | Yes       | No
Personal app suspension  | N/A  | No        | Yes       | No
Always-on VPN            | Yes  | Work only | Work only | No
Cross-profile policies   | N/A  | Yes       | Yes       | No
Lock task mode           | Yes  | Yes       | Yes       | No
App restrictions         | Yes  | Work only | Work only | No
USB data signaling       | Yes  | No        | No        | No
```

### 61.1.9 Android 企业功能演进

Android 企业的能力在平台版本间显著演进：

```
Android Version | Key Enterprise Features
----------------|------------------------
5.0 (Lollipop)  | Work profiles, Profile Owner, Device Owner
6.0 (M)         | COSU (Corporate-Owned Single-Use), always-on VPN
7.0 (Nougat)    | Network logging, security logging, DPC transfer
8.0 (Oreo)      | Ephemeral users, mandatory backup, companion DPC
9.0 (Pie)       | Compliance, QR provisioning improvements
10              | COPE (organization-owned managed profile)
11              | Personal app suspension, enhanced COPE
12              | Compliance acknowledgement, privacy dashboard
13              | Role-based management, fine-grained permissions
14              | DevicePolicyEngine, multi-admin resolution
15              | Enhanced MTE, audit logging, device theft API
16              | Content protection policy, system authority admins
17              | Advanced Protection coexistence, multi-user managed provisioning
```

Android 16 新增了三态内容保护策略（`setContentProtectionPolicy`）以及 `system:` 权限前缀，允许可信平台服务充当策略引擎管理员。Android 17 在此基础之上进一步构建：新增的高级保护模式（Advanced Protection Mode，AAPM）服务以「系统管理员（system admin）」身份驱动多项设备策略（MTE、USB、安装未知来源应用），并且为无头部署场景妥善落地了新的多用户托管设备配置流程。两者均在 61.8 节中详细讨论。

### 61.1.10 无头系统用户模式

现代 Android 支持无头系统用户模式，尤其适用于汽车和多用户场景。`DeviceAdminInfo` 类定义了三种无头模式：

```java
// frameworks/base/core/java/android/app/admin/DeviceAdminInfo.java
public static final int HEADLESS_DEVICE_OWNER_MODE_UNSUPPORTED = 0;
public static final int HEADLESS_DEVICE_OWNER_MODE_AFFILIATED = 1;
public static final int HEADLESS_DEVICE_OWNER_MODE_SINGLE_USER = 2;
```

在关联模式下，资料所有者会被自动添加到系统用户（设备所有者运行的用户）之外的所有用户中。在单用户模式下，设备所有者被配置到第一个次要用户中，并且阻止创建其他次要用户。

---
## 61.2 DevicePolicyManagerService

### 61.2.1 概览与类层次结构

`DevicePolicyManagerService` 是 AOSP 中最大的系统服务之一，在 Android 17 源码树中约有 24,000 行代码（位于 `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java`）。它实现了 `IDevicePolicyManager` AIDL 接口，并在 system server 进程中运行。

```mermaid
classDiagram
    class IDevicePolicyManager {
        <<interface>>
        +setPasswordQuality()
        +setCameraDisabled()
        +wipeData()
        +addCrossProfileIntentFilter()
        +setApplicationRestrictions()
        +createAndProvisionManagedProfile()
        ... 250+ methods ...
    }

    class DevicePolicyManagerService {
        -Owners mOwners
        -DevicePolicyEngine mDevicePolicyEngine
        -SparseArray~DevicePolicyData~ mUserData
        -SecurityLogMonitor mSecurityLogMonitor
        -NetworkLogger mNetworkLogger
        -CertificateMonitor mCertificateMonitor
        +systemReady()
        +onBootPhase()
    }

    class DevicePolicyManager {
        -IDevicePolicyManager mService
        +setPasswordQuality()
        +setCameraDisabled()
        +wipeData()
    }

    class DevicePolicyEngine {
        -Map localPolicies
        -Map globalPolicies
        +setLocalPolicy()
        +setGlobalPolicy()
        +resolvePolicy()
    }

    class Owners {
        -OwnersData mData
        +hasDeviceOwner()
        +hasProfileOwner()
        +load()
    }

    class ActiveAdmin {
        +DeviceAdminInfo info
        +PasswordPolicy passwordPolicy
        +boolean disableCamera
        +boolean disableScreenCapture
        +int disabledKeyguardFeatures
    }

    IDevicePolicyManager <|.. DevicePolicyManagerService
    DevicePolicyManager --> IDevicePolicyManager : Binder proxy
    DevicePolicyManagerService --> DevicePolicyEngine
    DevicePolicyManagerService --> Owners
    DevicePolicyManagerService --> ActiveAdmin
```

源文件位置：

| 组件 | 路径 |
|-----------|------|
| AIDL 接口 | `frameworks/base/core/java/android/app/admin/IDevicePolicyManager.aidl` |
| 客户端 API | `frameworks/base/core/java/android/app/admin/DevicePolicyManager.java` |
| 服务实现 | `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java` |
| 策略引擎 | `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyEngine.java` |
| 所有者追踪 | `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/Owners.java` |
| 管理员状态 | `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/ActiveAdmin.java` |
| 每用户数据 | `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyData.java` |

### 61.2.2 DPMS 内部架构

在深入启动流程之前，先了解 DPMS 的内部组件及其相互关系会有所帮助：

```mermaid
graph TB
    subgraph "DevicePolicyManagerService"
        CORE["Core DPMS Logic<br/>25,000+ lines"]

        subgraph "State Management"
            OWNERS["Owners<br/>DO/PO tracking"]
            DPD["DevicePolicyData<br/>per-user state"]
            AA["ActiveAdmin<br/>per-admin policies"]
        end

        subgraph "Policy Engine"
            ENGINE[DevicePolicyEngine]
            PDEF["PolicyDefinition<br/>250+ policies"]
            RESOLVE["Resolution Mechanisms<br/>MostRestrictive / TopPriority"]
            ENFORCE["PolicyEnforcerCallbacks<br/>subsystem enforcement"]
        end

        subgraph "Monitoring"
            SECLOG["SecurityLogMonitor<br/>security events"]
            NETLOG["NetworkLogger<br/>DNS/TCP events"]
            CERTMON["CertificateMonitor<br/>CA certs"]
        end

        subgraph "Caching"
            DPCACHE["DevicePolicyCacheImpl<br/>fast reads"]
            DSCACHE["DeviceStateCacheImpl<br/>ownership state"]
        end

        subgraph "Utilities"
            PSH["PersonalAppsSuspensionHelper<br/>COPE suspend logic"]
            ESID["EnterpriseSpecificIdCalc<br/>privacy-preserving ID"]
            BUG["RemoteBugreportManager<br/>remote diagnostics"]
            FACT["FactoryResetter<br/>wipe logic"]
        end
    end

    CORE --> OWNERS
    CORE --> DPD
    CORE --> AA
    CORE --> ENGINE
    ENGINE --> PDEF
    ENGINE --> RESOLVE
    ENGINE --> ENFORCE
    CORE --> SECLOG
    CORE --> NETLOG
    CORE --> CERTMON
    CORE --> DPCACHE
    CORE --> DSCACHE
```

组件分离是多年重构的结果。最初的 DPMS 是一个单体类；引擎、监视器和辅助模块被提取出来，以提高可维护性和可测试性。

### 61.2.3 服务注册与启动

DPMS 由 `SystemServer` 注册为系统服务。其启动生命周期遵循标准的 `SystemService` 阶段：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant DPMS as DevicePolicyManagerService
    participant Owners as Owners
    participant Engine as DevicePolicyEngine

    SS->>DPMS: new DevicePolicyManagerService(context)
    DPMS->>Owners: new Owners(...)
    DPMS->>Engine: new DevicePolicyEngine(...)

    SS->>DPMS: onBootPhase(PHASE_LOCK_SETTINGS_READY)
    DPMS->>DPMS: loadOwners()

    SS->>DPMS: onBootPhase(PHASE_ACTIVITY_MANAGER_READY)
    DPMS->>DPMS: systemReady()
    Note over DPMS: Register broadcast receivers, load policies for all users

    SS->>DPMS: onBootPhase(PHASE_BOOT_COMPLETED)
    DPMS->>DPMS: factoryResetIfDelayedEarlier()
    DPMS->>DPMS: ensureDeviceOwnerUserStarted()
```

在 `PHASE_BOOT_COMPLETED` 阶段，服务处理任何延迟的恢复出厂设置，并确保设备所有者用户已启动：

```java
// DevicePolicyManagerService.java, onBootPhase()
case SystemService.PHASE_BOOT_COMPLETED:
    // Ideally it should be done earlier, but currently it relies on
    // RecoverySystem, which would hang on earlier phases
    factoryResetIfDelayedEarlier();
    ensureDeviceOwnerUserStarted();
    break;
```

### 61.2.4 管理组件模型

管理组件是一个继承自 `DeviceAdminReceiver` 的 `BroadcastReceiver` 子类。系统通过清单声明发现它：

```xml
<!-- Example: DPC app's AndroidManifest.xml -->
<receiver
    android:name=".MyDeviceAdminReceiver"
    android:permission="android.permission.BIND_DEVICE_ADMIN">
    <meta-data
        android:name="android.app.device_admin"
        android:resource="@xml/device_admin" />
    <intent-filter>
        <action android:name="android.app.action.DEVICE_ADMIN_ENABLED" />
    </intent-filter>
</receiver>
```

引用的 XML 资源声明了管理员所需的策略：

```xml
<!-- res/xml/device_admin.xml -->
<device-admin xmlns:android="http://schemas.android.com/apk/res/android">
    <uses-policies>
        <limit-password />
        <watch-login />
        <reset-password />
        <force-lock />
        <wipe-data />
        <encrypted-storage />
        <disable-camera />
        <disable-keyguard-features />
    </uses-policies>
</device-admin>
```

这些策略标签直接映射到 `DeviceAdminInfo` 中的常量：

```java
// frameworks/base/core/java/android/app/admin/DeviceAdminInfo.java
public static final int USES_POLICY_LIMIT_PASSWORD = 0;
public static final int USES_POLICY_WATCH_LOGIN = 1;
public static final int USES_POLICY_RESET_PASSWORD = 2;
public static final int USES_POLICY_FORCE_LOCK = 3;
public static final int USES_POLICY_WIPE_DATA = 4;
public static final int USES_POLICY_SETS_GLOBAL_PROXY = 5;
public static final int USES_POLICY_EXPIRE_PASSWORD = 6;
public static final int USES_ENCRYPTED_STORAGE = 7;
public static final int USES_POLICY_DISABLE_CAMERA = 8;
public static final int USES_POLICY_DISABLE_KEYGUARD_FEATURES = 9;
```

### 61.2.5 ActiveAdmin：每管理员状态

当管理组件被激活（作为设备管理员、配置文件所有者或设备所有者）时，DPMS 会创建一个 `ActiveAdmin` 对象，用于存储该管理员的完整策略状态：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/ActiveAdmin.java
class ActiveAdmin {
    DeviceAdminInfo info;
    PasswordPolicy passwordPolicy;
    boolean disableCamera;
    boolean disableScreenCapture;
    boolean disableCallerIdAccess;
    boolean disableContactsSearch;
    boolean disableBluetoothContactSharing;
    int disabledKeyguardFeatures;
    long maximumTimeToUnlock;
    int maximumFailedPasswordsForWipe;
    boolean encryptionRequested;
    boolean testOnlyAdmin;
    // ... dozens more policy fields
}
```

`ActiveAdmin` 类包含序列化标签，用于将每个策略字段持久化到 XML：

```java
// ActiveAdmin.java
private static final String TAG_DISABLE_KEYGUARD_FEATURES = "disable-keyguard-features";
private static final String TAG_DISABLE_CAMERA = "disable-camera";
private static final String TAG_DISABLE_CALLER_ID = "disable-caller-id";
private static final String TAG_DISABLE_CONTACTS_SEARCH = "disable-contacts-search";
private static final String TAG_DISABLE_BLUETOOTH_CONTACT_SHARING =
    "disable-bt-contacts-sharing";
private static final String TAG_DISABLE_SCREEN_CAPTURE = "disable-screen-capture";
private static final String TAG_DISABLE_ACCOUNT_MANAGEMENT = "disable-account-management";
private static final String TAG_ENCRYPTION_REQUESTED = "encryption-requested";
private static final String TAG_MAX_FAILED_PASSWORD_WIPE = "max-failed-password-wipe";
private static final String TAG_MAX_TIME_TO_UNLOCK = "max-time-to-unlock";
private static final String TAG_PASSWORD_QUALITY = "password-quality";
private static final String TAG_MIN_PASSWORD_LENGTH = "min-password-length";
// ... many more
```

### 61.2.6 DevicePolicyData：每用户状态

除了单个管理员状态之外，DPMS 还在 `DevicePolicyData` 中维护每用户数据：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   DevicePolicyData.java
class DevicePolicyData {
    private static final String TAG_ACCEPTED_CA_CERTIFICATES = "accepted-ca-certificate";
    private static final String TAG_LOCK_TASK_COMPONENTS = "lock-task-component";
    private static final String TAG_LOCK_TASK_FEATURES = "lock-task-features";
    private static final String TAG_STATUS_BAR = "statusbar";
    private static final String TAG_APPS_SUSPENDED = "apps-suspended";
    private static final String TAG_SECONDARY_LOCK_SCREEN = "secondary-lock-screen";
    private static final String TAG_AFFILIATION_ID = "affiliation-id";
    private static final String TAG_LAST_SECURITY_LOG_RETRIEVAL = "last-security-log-retrieval";
    private static final String TAG_LAST_BUG_REPORT_REQUEST = "last-bug-report-request";
    private static final String TAG_LAST_NETWORK_LOG_RETRIEVAL = "last-network-log-retrieval";
    // ...
}
```

每用户数据包括：

- **锁定任务模式配置**（允许的包、功能）。
- **管理员安装的受信任 CA 证书**。
- **关联 ID**，用于判断用户是否关联。
- **恢复出厂设置跟踪**（待处理标志、原因）。
- **密码令牌句柄**，用于托管令牌。

数据持久化到每个用户系统目录下的 XML 文件中：

```
/data/system/users/<userId>/device_policies.xml
/data/system/device_owner_2.xml
```

### 61.2.7 DevicePolicyEngine：多管理员策略解析

从 Android 14 开始，AOSP 引入了 `DevicePolicyEngine` 来处理多个管理管理员设置冲突策略的场景。这对于设备所有者、配置文件所有者和基于角色的管理员的共存至关重要。

```mermaid
graph LR
    subgraph "Multiple Admins"
        A1["DPC Admin<br/>Camera Disabled: true"]
        A2["Role Admin<br/>Camera Disabled: false"]
        A3["Device Admin<br/>Camera Disabled: true"]
    end

    subgraph "DevicePolicyEngine"
        RESOLVE["Resolution Mechanism<br/>MostRestrictive / TopPriority"]
    end

    subgraph "Resolved Policy"
        RESULT["Camera Disabled: true<br/>Most restrictive wins"]
    end

    A1 --> RESOLVE
    A2 --> RESOLVE
    A3 --> RESOLVE
    RESOLVE --> RESULT
```

引擎在两个作用域中存储策略：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   DevicePolicyEngine.java
final class DevicePolicyEngine {
    // Map of <userId, Map<policyKey, policyState>>
    @GuardedBy("mLock")
    private final Map<Integer, Map<PolicyKey, PolicyState<?>>> mLocalPolicies;

    // Map of <policyKey, policyState>
    @GuardedBy("mLock")
    private final Map<PolicyKey, PolicyState<?>> mGlobalPolicies;
}
```

### 61.2.8 解析机制

每个策略定义声明了一个解析机制，用于确定来自多个管理员的冲突值如何协调：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   PolicyDefinition.java
private static final MostRestrictive<Boolean> FALSE_MORE_RESTRICTIVE =
    new MostRestrictive<>(
        List.of(new BooleanPolicyValue(false), new BooleanPolicyValue(true)));

private static final MostRestrictive<Boolean> TRUE_MORE_RESTRICTIVE =
    new MostRestrictive<>(
        List.of(new BooleanPolicyValue(true), new BooleanPolicyValue(false)));
```

每个解析机制都继承自抽象类 `ResolutionMechanism<V>`。Android 17 源码树提供了七种具体机制（全部位于 `com.android.server.devicepolicy` 包中），其中 `LeastRecent` 和 `ListUnion` 是此版本新增的：

| 机制 | 源文件 | 描述 | 示例策略 |
|-----------|-------------|-------------|----------------|
| `MostRestrictive<V>` | `MostRestrictive.java` | 根据声明的顺序，最严格的策略值生效 | 禁止使用相机、禁止截屏 |
| `TopPriority<V>` | `TopPriority.java` | 最高优先级的管理员（根据权限优先级列表）生效 | 锁定任务、持久首选 Activity |
| `MostRecent<V>` | `MostRecent.java` | 最近设置的值生效 | 没有严格顺序的每管理员设置 |
| `LeastRecent<V>` | `LeastRecent.java` | 最早设置的值生效（17 版新增） | 先写者胜出的策略 |
| `PackageSetUnion` | `PackageSetUnion.java` | 所有管理员包集合的并集 | 用户控制禁用的包 |
| `ListUnion<T>` | `ListUnion.java` | 所有管理员列表值的并集（17 版新增） | 允许的输入法样式列表 |
| `FlagUnion` | `FlagUnion.java` | 所有管理员整型标志的按位或 | 锁屏功能禁用标志 |

示例：安全日志记录使用 `TRUE_MORE_RESTRICTIVE` 解析，即如果任何管理员启用了安全日志记录，则保持启用状态：

```java
// PolicyDefinition.java
static PolicyDefinition<Boolean> SECURITY_LOGGING = new PolicyDefinition<>(
    new NoArgsPolicyKey(DevicePolicyIdentifiers.SECURITY_LOGGING_POLICY),
    TRUE_MORE_RESTRICTIVE,
    POLICY_FLAG_GLOBAL_ONLY_POLICY,
    PolicyEnforcerCallbacks::enforceSecurityLogging,
    new BooleanPolicySerializer());
```

### 61.2.9 策略标志

每个 `PolicyDefinition` 都带有控制其作用域和行为的标志：

```java
// PolicyDefinition.java
private static final int POLICY_FLAG_NONE = 0;
private static final int POLICY_FLAG_GLOBAL_ONLY_POLICY = 1;
private static final int POLICY_FLAG_LOCAL_ONLY_POLICY = 1 << 1;
private static final int POLICY_FLAG_INHERITABLE = 1 << 2;
private static final int POLICY_FLAG_NON_COEXISTABLE_POLICY = 1 << 3;
static final int POLICY_FLAG_USER_RESTRICTION_POLICY = 1 << 4;
static final int POLICY_FLAG_SKIP_ENFORCEMENT_IF_UNCHANGED = 1 << 5;
private static final int POLICY_FLAG_PACKAGE_POLICY = 1 << 6;
```

- **GLOBAL_ONLY**：策略适用于整个设备（例如自动时区）。
- **LOCAL_ONLY**：策略适用于每个用户（例如权限授予）。
- **INHERITABLE**：子配置文件从父配置文件继承策略。
- **NON_COEXISTABLE**：管理员的值保持独立（例如应用限制）。
- **USER_RESTRICTION**：标记用户限制策略以进行特殊处理。
- **SKIP_ENFORCEMENT_IF_UNCHANGED**：当解析后的值未发生变化时，跳过强制执行回调，避免冗余的下游工作。
- **PACKAGE_POLICY**：标记以包标识符为键的策略，以便在删除包时引擎可以清理它们。

### 61.2.10 EnforcingAdmin：策略引擎中的管理员身份

`EnforcingAdmin` 类在策略引擎中建模管理员的身份。在 Android 17 源码树中，它识别四种权限类型，编码为常量字符串（或字符串前缀）：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   EnforcingAdmin.java
public final class EnforcingAdmin {
    public static final String ROLE_AUTHORITY_PREFIX = "role:";
    public static final String SYSTEM_AUTHORITY_PREFIX = "system:";
    public static final String DPC_AUTHORITY = "enterprise";
    public static final String DEVICE_ADMIN_AUTHORITY = "device_admin";

    private final ComponentName mComponentName;
    private final AdminKey mAdminKey;
    private Set<String> mAuthorities;
    private final boolean mIsRoleAuthority;
}
```

早期的 `DevicePolicyEngine` 设计使用 `<packageName, userId>` 作为管理员的键；Android 16/17 将其重构为密封的 `AdminKey` 层次结构（`AdminKey.Package`、`AdminKey.Legacy`、`AdminKey.System`），这样企业/角色管理员、旧版设备管理员和系统管理员即使共享包名也不会冲突。静态工厂方法为每种权限构建适当的身份：

```java
static EnforcingAdmin createEnterpriseEnforcingAdmin(
        ComponentName componentName, int userId) {
    return new EnforcingAdmin(
        new AdminKey.Package(userId, componentName.getPackageName()),
        componentName, /* isRoleAuthority */ false,
        new HashSet<>(Set.of(DPC_AUTHORITY)));
}

static EnforcingAdmin createDeviceAdminEnforcingAdmin(
        ComponentName componentName, int userId) {
    return new EnforcingAdmin(
        new AdminKey.Legacy(userId, componentName),
        componentName, /* isRoleAuthority */ false,
        new HashSet<>(Set.of(DEVICE_ADMIN_AUTHORITY)));
}

static EnforcingAdmin createSystemEnforcingAdmin(String systemEntity) {
    return new EnforcingAdmin(
        new AdminKey.System(systemEntity),
        /* componentName */ null, /* isRoleAuthority */ false,
        getSystemAuthority(systemEntity));
}
```

第四个工厂方法 `createRoleEnforcingAdmin` 只接受包名和用户（无 `ComponentName`），并将包持有的角色解析为一组 `role:<roleName>` 权限。`SYSTEM_AUTHORITY_PREFIX`（`"system:"`）和 `createSystemEnforcingAdmin` 路径是关键的补充，允许受信任的平台服务——最著名的是「高级保护模式」（第 61.8.28 节）——通过 DPC 使用的同一引擎设置设备策略，而无需成为 DPC。将持久化的权限字符串解析回 `android.app.admin.Authority` 实例的逻辑位于 `getParcelableAuthority` 中，它将 `"enterprise"` 映射到 `DpcAuthority`，`"device_admin"` 映射到 `DeviceAdminAuthority`，`role:` 前缀映射到 `RoleAuthority`，`system:` 前缀映射到 `SystemAuthority`。

### 61.2.11 策略 API 的权限模型

从 Android 13 开始，许多 DPM API 从要求特定的管理员 `ComponentName` 过渡到使用细粒度权限。DPMS 导入了几十个 `MANAGE_DEVICE_POLICY_*` 权限：

```java
// DevicePolicyManagerService.java (lines 19-49)
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_ACCOUNT_MANAGEMENT;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_APPS_CONTROL;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_APP_RESTRICTIONS;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_CAMERA;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_CERTIFICATES;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_FACTORY_RESET;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_INPUT_METHODS;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_KEYGUARD;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_LOCK;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_LOCK_CREDENTIALS;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_LOCK_TASK;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_SCREEN_CAPTURE;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_SECURITY_LOGGING;
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_WIPE_DATA;
// ... and many more
```

这使得非 DPC 应用（例如角色持有者）可以管理特定策略，而无需成为完全意义上的设备所有者或配置文件所有者。

### 61.2.12 委托：共享管理能力

设备所有者或配置文件所有者可以将特定的管理能力委托给其他应用，而无需授予它们完整的管理员状态：

```java
// DevicePolicyManager.java
public static final String DELEGATION_APP_RESTRICTIONS = "delegation-app-restrictions";
public static final String DELEGATION_BLOCK_UNINSTALL = "delegation-block-uninstall";
public static final String DELEGATION_CERT_INSTALL = "delegation-cert-install";
public static final String DELEGATION_CERT_SELECTION = "delegation-cert-selection";
public static final String DELEGATION_ENABLE_SYSTEM_APP = "delegation-enable-system-app";
public static final String DELEGATION_INSTALL_EXISTING_PACKAGE =
    "delegation-install-existing-package";
public static final String DELEGATION_KEEP_UNINSTALLED_PACKAGES =
    "delegation-keep-uninstalled-packages";
public static final String DELEGATION_NETWORK_LOGGING = "delegation-network-logging";
public static final String DELEGATION_PACKAGE_ACCESS = "delegation-package-access";
public static final String DELEGATION_PERMISSION_GRANT = "delegation-permission-grant";
public static final String DELEGATION_SECURITY_LOGGING = "delegation-security-logging";
```

被委托的应用会收到 `DelegatedAdminReceiver` 回调：

```java
// frameworks/base/core/java/android/app/admin/DelegatedAdminReceiver.java
public class DelegatedAdminReceiver extends BroadcastReceiver {
    // Receives callbacks for delegated operations like
    // network logging, security logging, certificate selection
}
```

### 61.2.13 策略持久化与 XML 格式

DPMS 将所有策略状态持久化到 XML 文件中。理解 XML 格式对于调试和阅读 `dumpsys device_policy` 输出至关重要。

**设备所有者文件**（`/data/system/device_owner_2.xml`）：

```xml
<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<root>
    <device-owner
        package="com.example.dpc"
        name="Enterprise DPC"
        component="com.example.dpc/.MyDeviceAdminReceiver"
        userRestrictionsMigrated="true" />
    <device-owner-context userId="0" />
</root>
```

**每用户策略文件**（`/data/system/users/<userId>/device_policies.xml`）：

```xml
<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<policies setup-complete="true" provisioning-state="3"
    permission-policy="0" device-paired="true"
    new-user-disclaimer="not_needed">
    <admin name="com.example.dpc/.MyDeviceAdminReceiver">
        <policies flags="255" />
        <password-quality value="327680" />
        <min-password-length value="6" />
        <password-history-length value="3" />
        <max-time-to-unlock value="300000" />
        <max-failed-password-wipe value="10" />
        <disable-camera value="true" />
        <disable-keyguard-features value="56" />
        <disable-screen-capture value="true" />
        <encryption-requested value="true" />
    </admin>
    <lock-task-component value="com.example.kiosk" />
    <lock-task-features value="16" />
    <affiliation-id id="enterprise-corp-123" />
</policies>
```

策略 XML 中的关键属性：

| XML 标签 | 描述 |
|---------|-------------|
| `password-quality` | 密码质量级别（十六进制编码的常量） |
| `min-password-length` | 最小密码长度 |
| `max-time-to-unlock` | 锁定前最长空闲时间（毫秒） |
| `max-failed-password-wipe` | 失败尝试 N 次后擦除 |
| `disable-camera` | 相机禁用的标志 |
| `disable-keyguard-features` | 禁用的锁屏功能位掩码 |
| `lock-task-component` | 允许的锁定任务包 |
| `affiliation-id` | 企业关联标识符 |

### 61.2.14 调用者身份与权限检查

每个 DPM API 调用都经过严格的调用者身份验证。`CallerIdentity` 类捕获调用上下文：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   CallerIdentity.java
// Captures: calling UID, PID, package name, user ID
// Used to verify the caller is an active admin, DO, PO, or has
// the required MANAGE_DEVICE_POLICY_* permission
```

典型的权限检查流程：

```mermaid
flowchart TD
    API[DPM API Called]
    CHECK1{"Is caller the<br/>admin component?"}
    CHECK2{Is caller DO?}
    CHECK3{Is caller PO?}
    CHECK4{"Has MANAGE_DEVICE_POLICY_*<br/>permission?"}
    CHECK5{"Is delegated<br/>admin?"}
    ALLOW[Allow]
    DENY[SecurityException]

    API --> CHECK1
    CHECK1 -- Yes --> ALLOW
    CHECK1 -- No --> CHECK2
    CHECK2 -- Yes --> ALLOW
    CHECK2 -- No --> CHECK3
    CHECK3 -- Yes --> ALLOW
    CHECK3 -- No --> CHECK4
    CHECK4 -- Yes --> ALLOW
    CHECK4 -- No --> CHECK5
    CHECK5 -- Yes --> ALLOW
    CHECK5 -- No --> DENY
```

### 61.2.15 线程安全与锁定

DPMS 使用全局锁对象进行同步：

```java
// DevicePolicyManagerService.java
// getLockObject() returns the main synchronization lock
// Many methods are synchronized on this lock to ensure consistency
```

`Owners` 类使用自己的锁（`mData`）保护所有者数据。`DevicePolicyEngine` 使用 `mLock` 保护策略状态。在获取多个锁时必须注意避免死锁。

### 61.2.16 策略强制执行流程

当管理员调用 DPM API 时，请求会经过多个层次：

```mermaid
sequenceDiagram
    participant DPC as DPC App
    participant DPM as DevicePolicyManager (client)
    participant Binder as Binder IPC
    participant DPMS as DevicePolicyManagerService
    participant Engine as DevicePolicyEngine
    participant CB as PolicyEnforcerCallbacks
    participant SYS as Target Subsystem

    DPC->>DPM: setCameraDisabled(admin, true)
    DPM->>Binder: transact(SET_CAMERA_DISABLED)
    Binder->>DPMS: setCameraDisabled(admin, true)

    DPMS->>DPMS: checkCallerPermission()
    DPMS->>DPMS: validateAdminComponent()

    DPMS->>Engine: setLocalPolicy(CAMERA_DISABLED, admin, true)
    Engine->>Engine: resolve(MostRestrictive)
    Engine->>CB: enforcePolicy(resolvedValue)
    CB->>SYS: Apply to DevicePolicyCache

    DPMS->>DPMS: saveSettingsLocked()
    DPMS-->>DPC: return
```

### 61.2.17 Binder 缓存

DPMS 使用 `IpcDataCache` 来避免对频繁查询的策略状态进行重复的 Binder 调用。`DevicePolicyCacheImpl` 类为常见查询提供进程内缓存：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   DevicePolicyCacheImpl.java
// Caches: screen capture disabled, camera disabled, password complexity, etc.
```

当所有权发生变化时，缓存会被显式失效：

```java
// Owners.java
private void pushToDevicePolicyManager() {
    DevicePolicyManagerService.invalidateBinderCaches();
}
```

---
## 61.3 工作配置文件

### 61.3.1 概念模型

工作配置文件是一种 Android 托管配置文件——一个与个人配置文件在同一设备上运行的独立用户空间。它拥有自己的：

- 应用实例（应用的独立副本）
- 数据目录（`/data/user/<profileUserId>/`）
- 联系人数据库
- 日历存储
- 通知栏区域
- 独立的加密密钥（使用基于文件的加密）

工作配置文件在用户的视角中显示为启动器中的“工作”标签，以及工作应用图标上的公文包徽章。

```mermaid
graph TB
    subgraph "Android Device"
        subgraph "User 0 - Personal"
            PA1[Personal Gmail]
            PA2[Personal Photos]
            PA3[Personal Browser]
            PD["/data/user/0/"]
        end

        subgraph "User 10 - Work Profile"
            WA1[Work Gmail]
            WA2[Work Drive]
            WA3[Work Slack]
            WD["/data/user/10/"]
            PO[Profile Owner DPC]
        end

        CROSS["Cross-Profile<br/>Intent Filters"]
        PA1 -. "View work contact" .-> CROSS
        CROSS -. "Resolve in work" .-> WA1
    end
```

### 61.3.2 托管配置文件创建

工作配置文件通过 `DevicePolicyManager` API 创建。主要入口点是 `createAndProvisionManagedProfile()`：

```java
// DevicePolicyManager.java
// @SystemApi
public UserHandle createAndProvisionManagedProfile(
    @NonNull ManagedProfileProvisioningParams provisioningParams)
    throws ProvisioningException { ... }
```

配置参数控制配置文件的设置：

```java
// ManagedProfileProvisioningParams.java
public final class ManagedProfileProvisioningParams implements Parcelable {
    @NonNull private final ComponentName mProfileAdminComponentName;
    @NonNull private final String mOwnerName;
    @Nullable private final String mProfileName;
    @Nullable private final Account mAccountToMigrate;
    private final boolean mLeaveAllSystemAppsEnabled;
    private final boolean mOrganizationOwnedProvisioning;
    private final boolean mKeepAccountOnMigration;
    @NonNull private final PersistableBundle mAdminExtras;
}
```

在服务端，DPMS 协调创建过程：

```mermaid
sequenceDiagram
    participant DPC as DPC App
    participant DPMS as DPMS
    participant UM as UserManager
    participant PM as PackageManager
    participant PO as ProfileOwner

    DPC->>DPMS: createAndProvisionManagedProfile(params)

    DPMS->>DPMS: checkCanExecuteOrThrowUnsafe()<br/>Verify preconditions

    DPMS->>DPMS: onCreateAndProvisionManagedProfileStarted()

    DPMS->>UM: createProfileForUser()<br/>Create managed profile user

    DPMS->>PM: installExistingPackageAsUser()<br/>Install DPC in profile

    DPMS->>DPMS: setProfileOwnerOnOrganizationOwnedDevice()<br/>or setActiveAdmin()

    DPMS->>DPMS: enableNonRequiredApps()

    DPMS->>DPMS: setUserProvisioningState(FINALIZED)

    DPMS->>DPMS: onCreateAndProvisionManagedProfileCompleted()

    DPMS-->>DPC: return UserHandle of new profile
```

DPMS 实现验证许多前置条件，然后才创建配置文件：

```java
// DevicePolicyManagerService.java, createAndProvisionManagedProfile()
@Override
public UserHandle createAndProvisionManagedProfile(
        @NonNull ManagedProfileProvisioningParams provisioningParams,
        @NonNull String callerPackage) {
    Objects.requireNonNull(provisioningParams, "provisioningParams is null");
    Objects.requireNonNull(callerPackage, "callerPackage is null");
    // ... permission checks, precondition validation, profile creation
}
```

### 61.3.3 配置文件配置前置条件

DPMS 在允许创建配置文件之前检查广泛的前置条件。状态码揭示了可能出现的问题：

```java
// DevicePolicyManager.java
public static final int STATUS_OK = 0;
public static final int STATUS_ACCOUNTS_NOT_EMPTY = 3;
public static final int STATUS_CANNOT_ADD_MANAGED_PROFILE = 7;
public static final int STATUS_HAS_DEVICE_OWNER = 1;
public static final int STATUS_USER_HAS_PROFILE_OWNER = 2;
public static final int STATUS_USER_SETUP_COMPLETED = 4;
public static final int STATUS_MANAGED_USERS_NOT_SUPPORTED = 8;
public static final int STATUS_NOT_SYSTEM_USER = 9;
// ... and more
```

### 61.3.4 跨配置文件 Intent 过滤器

跨配置文件 Intent 过滤器控制哪些 Intent 可以在工作/个人边界之间解析。DPC 通过以下方式配置它们：

```java
// DevicePolicyManager.java
public static final int FLAG_PARENT_CAN_ACCESS_MANAGED = 0x0001;
public static final int FLAG_MANAGED_CAN_ACCESS_PARENT = 0x0002;

@RequiresPermission(value = MANAGE_DEVICE_POLICY_PROFILE_INTERACTION,
                     conditional = true)
public void addCrossProfileIntentFilter(
    @Nullable ComponentName admin, IntentFilter filter, int flags) { ... }
```

当个人应用触发一个匹配跨配置文件过滤器的 Intent 时，系统会在工作配置文件中进行解析（或者反之，取决于标志位）。

常见的跨配置文件 Intent 过滤器场景：

```mermaid
graph LR
    subgraph "Personal Profile"
        PHONE[Phone Dialer]
        CONTACTS[Contacts App]
        BROWSER[Browser]
    end

    subgraph "Cross-Profile Filter"
        F1["ACTION_DIAL<br/>FLAG_PARENT_CAN_ACCESS_MANAGED"]
        F2["ACTION_VIEW (http)<br/>FLAG_MANAGED_CAN_ACCESS_PARENT"]
    end

    subgraph "Work Profile"
        W_CONTACTS[Work Contacts]
        W_BROWSER[Work Browser]
    end

    PHONE --> F1 --> W_CONTACTS
    W_BROWSER --> F2 --> BROWSER
```

跨配置文件小部件的 `PolicyDefinition` 说明了引擎集成：

```java
// PolicyDefinition.java (referenced via ActiveAdmin)
private static final String TAG_CROSS_PROFILE_WIDGET_PROVIDERS =
    "cross-profile-widget-providers";
```

### 61.3.5 工作模式切换

用户可以打开和关闭工作配置文件。当工作配置文件暂停时，所有工作应用被挂起，通知被隐藏，工作数据不可访问。

当配置文件状态改变时，系统广播特定的 Intent：

```java
// DevicePolicyManagerService.java
import static android.content.Intent.ACTION_MANAGED_PROFILE_AVAILABLE;
import static android.content.Intent.ACTION_MANAGED_PROFILE_UNAVAILABLE;
```

DPMS 跟踪配置文件状态，并且如果工作配置文件关闭时间过长，可以暂停个人应用（COPE 模式）：

```java
// ActiveAdmin.java
private static final String TAG_SUSPEND_PERSONAL_APPS = "suspend-personal-apps";
private static final String TAG_PROFILE_MAXIMUM_TIME_OFF = "profile-max-time-off";
private static final String TAG_PROFILE_OFF_DEADLINE = "profile-off-deadline";
```

### 61.3.6 个人应用暂停（COPE）

在组织拥有的场景中，如果工作配置文件关闭超过配置的截止时间，配置文件所有者可以暂停个人应用。`PersonalAppsSuspensionHelper` 决定哪些个人应用需要暂停：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   PersonalAppsSuspensionHelper.java
public final class PersonalAppsSuspensionHelper {
    // Determines which personal apps to suspend, excluding:
    // - IME apps
    // - Accessibility services
    // - Default SMS app
    // - Required system apps
}
```

暂停状态在 `DevicePolicyManager` 中跟踪：

```java
// DevicePolicyManager.java
public static final int PERSONAL_APPS_NOT_SUSPENDED = 0;
public static final int PERSONAL_APPS_SUSPENDED_EXPLICITLY = 1;
public static final int PERSONAL_APPS_SUSPENDED_PROFILE_TIMEOUT = 2;
```

### 61.3.7 工作配置文件数据隔离

工作配置文件通过多种机制实现数据隔离：

```mermaid
graph TB
    subgraph "Isolation Layers"
        subgraph "File System"
            FS_P["/data/user/0/<br/>Personal data"]
            FS_W["/data/user/10/<br/>Work data"]
            FBE["File-Based Encryption<br/>Separate CE/DE keys"]
        end

        subgraph "Content Providers"
            CP_P["Personal Contacts<br/>content://contacts (user 0)"]
            CP_W["Work Contacts<br/>content://contacts (user 10)"]
        end

        subgraph "Account Manager"
            AM_P["Personal Accounts"]
            AM_W["Work Accounts"]
        end

        subgraph "Notification Shade"
            NS_P["Personal Notifications"]
            NS_W["Work Notifications<br/>(badged with briefcase)"]
        end
    end

    FBE --> FS_P
    FBE --> FS_W
```

每个隔离边界独立实施：

1. **文件系统**：每个用户在 `/data/user/` 下都有自己的目录。使用基于文件的加密（FBE）时，每个用户的凭据加密（CE）存储都有自己的密钥。当工作配置文件被锁定时，CE 密钥被驱逐，使工作数据不可访问。

2. **内容提供者**：框架将查询路由到正确用户的内容提供者实例。个人应用查询 `content://contacts` 时只能看到个人联系人，除非明确授予跨配置文件访问权限。

3. **包可见性**：默认情况下，一个配置文件中的应用不能看到另一个配置文件中的应用。`PackageManager` 根据调用用户过滤结果。

4. **网络**：工作配置文件可以拥有自己的 VPN、代理和网络偏好。DPMS 通过 `ConnectivityManager` 配置它们：

```java
// DevicePolicyManagerService.java
import static android.net.ConnectivityManager.PROFILE_NETWORK_PREFERENCE_DEFAULT;
import static android.net.ConnectivityManager.PROFILE_NETWORK_PREFERENCE_ENTERPRISE;
import static android.net.ConnectivityManager
    .PROFILE_NETWORK_PREFERENCE_ENTERPRISE_BLOCKING;
import static android.net.ConnectivityManager
    .PROFILE_NETWORK_PREFERENCE_ENTERPRISE_NO_FALLBACK;
```

### 61.3.8 工作配置文件托管订阅

在支持 eSIM 的设备上，工作配置文件可以拥有自己的托管订阅：

```java
// frameworks/base/core/java/android/app/admin/ManagedSubscriptionsPolicy.java
public final class ManagedSubscriptionsPolicy implements Parcelable {
    // Controls how managed subscriptions are handled in the work profile
}
```

### 61.3.9 保持配置文件运行

一项相对较新的功能允许配置文件即使在“安静”状态下也保持运行：

```java
// DevicePolicyData.java
private static final String TAG_KEEP_PROFILES_RUNNING = "keep-profiles-running";
```

这对于工作应用需要在用户将工作配置文件“暂停”时仍能接收推送通知或同步数据的场景非常重要。

### 61.3.10 工作配置文件电话功能

工作配置文件对电话功能有影响。当工作配置文件暂停时，DPMS 可以显示关于错过的未接工作电话的通知：

```java
// DevicePolicyManagerService.java (referenced string resources)
import static android.app.admin.DevicePolicyResources.Strings.Core
    .WORK_PROFILE_TELEPHONY_PAUSED_BODY;
import static android.app.admin.DevicePolicyResources.Strings.Core
    .WORK_PROFILE_TELEPHONY_PAUSED_TITLE;
import static android.app.admin.DevicePolicyResources.Strings.Core
    .WORK_PROFILE_TELEPHONY_PAUSED_TURN_ON_BUTTON;
```

### 61.3.11 工作配置文件删除

当工作配置文件被删除（由用户、管理员或因策略违规）时，DPMS 发送适当的通知：

```java
// Referenced string resources
import static android.app.admin.DevicePolicyResources.Strings.Core
    .WORK_PROFILE_DELETED_FAILED_PASSWORD_ATTEMPTS_MESSAGE;
import static android.app.admin.DevicePolicyResources.Strings.Core
    .WORK_PROFILE_DELETED_GENERIC_MESSAGE;
import static android.app.admin.DevicePolicyResources.Strings.Core
    .WORK_PROFILE_DELETED_ORG_OWNED_MESSAGE;
import static android.app.admin.DevicePolicyResources.Strings.Core
    .WORK_PROFILE_DELETED_TITLE;
```

---
## 61.4 设备管理（Device Administration）

### 61.4.1 设备管理接收器（DeviceAdminReceiver）：管理回调接口

`DeviceAdminReceiver` 是所有设备管理组件（Device Admin Component）的基类。它继承了 `BroadcastReceiver`，并为策略事件（Policy Event）提供回调方法：

```java
// frameworks/base/core/java/android/app/admin/DeviceAdminReceiver.java
public class DeviceAdminReceiver extends BroadcastReceiver {
    // Lifecycle callbacks
    public static final String ACTION_DEVICE_ADMIN_ENABLED
        = "android.app.action.DEVICE_ADMIN_ENABLED";
    public static final String ACTION_DEVICE_ADMIN_DISABLE_REQUESTED
        = "android.app.action.DEVICE_ADMIN_DISABLE_REQUESTED";
    public static final String ACTION_DEVICE_ADMIN_DISABLED
        = "android.app.action.DEVICE_ADMIN_DISABLED";

    // Password callbacks
    public static final String ACTION_PASSWORD_CHANGED
        = "android.app.action.ACTION_PASSWORD_CHANGED";
    public static final String ACTION_PASSWORD_FAILED
        = "android.app.action.ACTION_PASSWORD_FAILED";
    public static final String ACTION_PASSWORD_SUCCEEDED
        = "android.app.action.ACTION_PASSWORD_SUCCEEDED";
    public static final String ACTION_PASSWORD_EXPIRING
        = "android.app.action.ACTION_PASSWORD_EXPIRING";
}
```

```mermaid
classDiagram
    class BroadcastReceiver {
        +onReceive(Context, Intent)
    }

    class DeviceAdminReceiver {
        +onEnabled(Context, Intent)
        +onDisabled(Context, Intent)
        +onDisableRequested(Context, Intent)
        +onPasswordChanged(Context, Intent, UserHandle)
        +onPasswordFailed(Context, Intent, UserHandle)
        +onPasswordSucceeded(Context, Intent, UserHandle)
        +onPasswordExpiring(Context, Intent, UserHandle)
        +onProfileProvisioningComplete(Context, Intent)
        +onLockTaskModeEntering(Context, Intent, String)
        +onLockTaskModeExiting(Context, Intent)
        +onTransferOwnership(Context, ComponentName, ComponentName, PersistableBundle)
        +onComplianceAcknowledgementRequired(Context, Intent)
    }

    BroadcastReceiver <|-- DeviceAdminReceiver
```

### 61.4.2 管理生命周期（Admin Lifecycle）

管理的生命周期遵循特定的顺序：

```mermaid
stateDiagram-v2
    [*] --> Inactive : App installed
    Inactive --> Requested : User or system activates
    Requested --> Active : ACTION_DEVICE_ADMIN_ENABLED
    Active --> DisableRequested : User requests disable
    DisableRequested --> Active : User cancels
    DisableRequested --> Disabled : ACTION_DEVICE_ADMIN_DISABLED
    Disabled --> [*]

    Active --> DeviceOwner : Set as DO
    Active --> ProfileOwner : Set as PO

    DeviceOwner --> Active : clearDeviceOwnerApp
    ProfileOwner --> Active : clearProfileOwner
```

### 61.4.3 密码策略（Password Policies）

密码策略是设备管理（Device Administration）最常用的能力之一。Android 支持两种方法：

**传统的基于品质的方法（已弃用但仍支持）：**

```java
// DevicePolicyManager.java
public static final int PASSWORD_QUALITY_UNSPECIFIED = 0;
public static final int PASSWORD_QUALITY_BIOMETRIC_WEAK = 0x8000;
public static final int PASSWORD_QUALITY_SOMETHING = 0x10000;
public static final int PASSWORD_QUALITY_NUMERIC = 0x20000;
public static final int PASSWORD_QUALITY_NUMERIC_COMPLEX = 0x30000;
public static final int PASSWORD_QUALITY_ALPHABETIC = 0x40000;
public static final int PASSWORD_QUALITY_ALPHANUMERIC = 0x50000;
public static final int PASSWORD_QUALITY_COMPLEX = 0x60000;
```

**现代的基于复杂度的方法（推荐）：**

```java
// DevicePolicyManager.java
public static final int PASSWORD_COMPLEXITY_NONE = 0;
public static final int PASSWORD_COMPLEXITY_LOW = 0x10000;
public static final int PASSWORD_COMPLEXITY_MEDIUM = 0x30000;
public static final int PASSWORD_COMPLEXITY_HIGH = 0x50000;
```

复杂度等级（Complexity Band）映射到具体的要求：

| 复杂度 | PIN | 图案 | 密码 |
|--------|-----|------|------|
| 低（LOW） | 4位及以上数字 | 任意 | 4个及以上字符 |
| 中（MEDIUM） | 4位及以上数字，无重复/有序 | 任意 | 4个及以上字符 |
| 高（HIGH） | 8位及以上数字，无重复/有序 | 不适用 | 6个及以上字符，包含字母+数字 |

`ActiveAdmin` 类将密码策略存储在一个专用对象中：

```java
// ActiveAdmin.java
PasswordPolicy passwordPolicy = new PasswordPolicy();
// Fields include: quality, length, uppercase, lowercase,
// letters, numeric, symbols, nonletter, history length
```

### 61.4.4 密码过期（Password Expiration）

管理员可以强制要求定期更改密码：

```java
// ActiveAdmin.java
private static final String TAG_PASSWORD_EXPIRATION_DATE = "password-expiration-date";
private static final String TAG_PASSWORD_EXPIRATION_TIMEOUT = "password-expiration-timeout";
```

当密码过期时，会向管理员发送 `ACTION_PASSWORD_EXPIRING` 广播。管理员随后可以提示用户更改密码。

### 61.4.5 最大失败密码尝试次数（Maximum Failed Password Attempts）

管理员可以配置在多次解锁尝试失败后自动擦除数据：

```java
// ActiveAdmin.java
private static final String TAG_MAX_FAILED_PASSWORD_WIPE = "max-failed-password-wipe";
```

当超过阈值时，DPMS 会擦除工作资料（对于 Profile Owner）或恢复出厂设置（对于 Device Owner）。

### 61.4.6 设备锁定（Device Lock）

`USES_POLICY_FORCE_LOCK` 策略允许管理员立即锁定设备，或设置在自动锁定前的最大空闲时间：

```java
// DeviceAdminInfo.java
public static final int USES_POLICY_FORCE_LOCK = 3;
```

```java
// ActiveAdmin.java
private static final String TAG_MAX_TIME_TO_UNLOCK = "max-time-to-unlock";
private static final String TAG_STRONG_AUTH_UNLOCK_TIMEOUT = "strong-auth-unlock-timeout";
```

当调用 `lockNow()` 时，DPMS 会触发强身份验证（Strong Authentication）：

```java
// DevicePolicyManagerService.java (referenced constants)
import static com.android.internal.widget.LockPatternUtils.StrongAuthTracker
    .STRONG_AUTH_REQUIRED_AFTER_DPM_LOCK_NOW;
```

### 61.4.7 加密策略（Encryption Policy）

管理员可以要求存储加密：

```java
// DeviceAdminInfo.java
public static final int USES_ENCRYPTED_STORAGE = 7;

// ActiveAdmin.java
private static final String TAG_ENCRYPTION_REQUESTED = "encryption-requested";
```

DPMS 通过 `DevicePolicyManager` 常量查询加密状态：

```java
// DevicePolicyManager.java
public static final int ENCRYPTION_STATUS_ACTIVE_PER_USER = 5;
// Indicates file-based encryption is active
```

### 61.4.8 摄像头禁用策略（Camera Disable Policy）

摄像头禁用策略是一个布尔策略，可以按用户或全局设置：

```java
// DeviceAdminInfo.java
public static final int USES_POLICY_DISABLE_CAMERA = 8;

// ActiveAdmin.java
private static final String TAG_DISABLE_CAMERA = "disable-camera";
```

在策略引擎中，摄像头禁用使用 `TRUE_MORE_RESTRICTIVE` 解析规则——如果任何管理员禁用了摄像头，则保持禁用状态：

```mermaid
graph TD
    A1[Admin A: camera=disabled] --> ENGINE["Policy Engine<br/>MostRestrictive"]
    A2[Admin B: camera=enabled] --> ENGINE
    ENGINE --> RESULT[Resolved: camera=DISABLED]
    RESULT --> CACHE[DevicePolicyCache]
    CACHE --> CAMERA[CameraService checks cache]
```

### 61.4.9 屏幕截取禁用（Screen Capture Disable）

与摄像头禁用类似，屏幕截取可以按用户禁用：

```java
// ActiveAdmin.java
private static final String TAG_DISABLE_SCREEN_CAPTURE = "disable-screen-capture";
```

### 61.4.10 锁屏功能禁用（Keyguard Feature Disable）

管理员可以有选择地禁用锁屏功能：

```java
// DeviceAdminInfo.java
public static final int USES_POLICY_DISABLE_KEYGUARD_FEATURES = 9;

// DevicePolicyManager.java (lock task features, related)
public static final int LOCK_TASK_FEATURE_KEYGUARD = ...;
public static final int LOCK_TASK_FEATURE_NOTIFICATIONS = ...;
public static final int LOCK_TASK_FEATURE_OVERVIEW = ...;
public static final int LOCK_TASK_FEATURE_GLOBAL_ACTIONS = ...;
public static final int LOCK_TASK_FEATURE_HOME = ...;
```

`KEYGUARD_DISABLED_FEATURES` 策略在引擎中有特殊处理：

```java
// PolicyDefinition.java (referenced)
static final PolicyDefinition<Integer> KEYGUARD_DISABLED_FEATURES = ...;
```

### 61.4.11 恢复出厂设置（Factory Reset / Wipe）

最极端的管理操作是擦除设备：

```java
// DeviceAdminInfo.java
public static final int USES_POLICY_WIPE_DATA = 4;

// DevicePolicyManager.java (wipe flags)
public static final int WIPE_EXTERNAL_STORAGE = 0x0001;
public static final int WIPE_RESET_PROTECTION_DATA = 0x0002;
public static final int WIPE_EUICC = 0x0004;
public static final int WIPE_SILENTLY = 0x0008;
```

DPMS 的实现委托给了 `FactoryResetter`：

```java
// DevicePolicyManagerService.java (Injector inner class)
.build().factoryReset();
```

如果系统未完全启动，恢复出厂设置可以延迟执行：

```java
// DevicePolicyData.java
public static final int FACTORY_RESET_FLAG_ON_BOOT = 1;
public static final int FACTORY_RESET_FLAG_WIPE_EXTERNAL_STORAGE = 2;
public static final int FACTORY_RESET_FLAG_WIPE_EUICC = 4;
public static final int FACTORY_RESET_FLAG_WIPE_FACTORY_RESET_PROTECTION = 8;
```

### 61.4.12 恢复出厂设置保护（Factory Reset Protection, FRP）

FRP 防止未经授权的恢复出厂设置。管理员可以配置哪些账户被允许在恢复出厂设置后解锁：

```java
// frameworks/base/core/java/android/app/admin/FactoryResetProtectionPolicy.java
public final class FactoryResetProtectionPolicy implements Parcelable {
    // Contains list of allowed accounts and whether FRP is enabled
}
```

### 61.4.13 账户管理（Account Management）

管理员可以控制哪些账户类型可以被添加或移除：

```java
// ActiveAdmin.java
private static final String TAG_DISABLE_ACCOUNT_MANAGEMENT = "disable-account-management";
private static final String TAG_ACCOUNT_TYPE = "account-type";
```

### 61.4.14 VPN 策略（VPN Policy）

管理员可以强制启用始终开启的 VPN（Always-on VPN），并支持封闭模式（Lockdown Mode）：

```mermaid
graph LR
    subgraph "VPN Policy"
        CONF["Admin configures<br/>always-on VPN"]
        VPN_APP[VPN App]
        LOCKDOWN[Lockdown Mode]
    end

    subgraph "Network Stack"
        CONN[ConnectivityManager]
        FW[Firewall Rules]
    end

    CONF --> VPN_APP
    CONF --> LOCKDOWN
    LOCKDOWN --> FW
    VPN_APP --> CONN
    FW --> |"Block non-VPN<br/>traffic"| CONN
```

当封闭模式启用时：

- 所有网络流量会被阻止，直到 VPN 连接成功。
- 如果 VPN 断开连接，流量会再次被阻止。
- 某些系统级流量（如 Captive Portal 检测）可能被豁免。

### 61.4.15 允许的服务控制（Permitted Services Control）

管理员可以限制允许的辅助功能服务（Accessibility Service）和输入法（Input Method）：

```java
// ActiveAdmin.java
private static final String TAG_PERMITTED_ACCESSIBILITY_SERVICES =
    "permitted-accessiblity-services";  // Note: typo preserved from source
private static final String TAG_PERMITTED_IMES = "permitted-imes";
private static final String TAG_PERMITTED_NOTIFICATION_LISTENERS =
    "permitted-notification-listeners";
```

这可确保在受管环境中仅使用经过批准的辅助功能服务和键盘，防止通过恶意输入法或辅助功能服务造成数据泄露。

### 61.4.16 按流量计费的数据控制（Metered Data Control）

管理员可以阻止特定应用使用按流量计费的数据（蜂窝数据）：

```java
// ActiveAdmin.java
private static final String TAG_METERED_DATA_DISABLED_PACKAGES =
    "metered_data_disabled_packages";
```

### 61.4.17 信任代理管理（Trust Agent Management）

管理员可以控制信任代理（Smart Lock 功能）：

```java
// ActiveAdmin.java
private static final String TAG_MANAGE_TRUST_AGENT_FEATURES =
    "manage-trust-agent-features";
private static final String TAG_TRUST_AGENT_COMPONENT_OPTIONS =
    "trust-agent-component-options";
private static final String TAG_TRUST_AGENT_COMPONENT = "component";
```

### 61.4.18 附近流式传输策略（Nearby Streaming Policies）

管理员可以控制附近的通知和应用流式传输：

```java
// ActiveAdmin.java
private static final String TAG_NEARBY_NOTIFICATION_STREAMING_POLICY =
    "nearby-notification-streaming-policy";
private static final String TAG_NEARBY_APP_STREAMING_POLICY =
    "nearby-app-streaming-policy";
```

### 61.4.19 组织标识（Organization Identity）

管理员可以设置组织名称和颜色用于品牌显示：

```java
// ActiveAdmin.java
private static final String TAG_ORGANIZATION_COLOR = "organization-color";
private static final String TAG_ORGANIZATION_NAME = "organization-name";
```

组织名称会显示在“设置”以及与管理资料相关的通知中。

### 61.4.20 支持消息（Support Messages）

管理员可以设置向用户显示的短消息和长消息：

```java
// ActiveAdmin.java
private static final String TAG_SHORT_SUPPORT_MESSAGE = "short-support-message";
private static final String TAG_LONG_SUPPORT_MESSAGE = "long-support-message";
```

短消息会显示在“设置”应用中管理条目旁边。长消息提供有关管理策略的详细信息。

### 61.4.21 会话消息（Session Messages，多用户）

对于多用户设备（例如共享平板），管理员可以设置会话开始/结束消息：

```java
// ActiveAdmin.java
private static final String TAG_START_USER_SESSION_MESSAGE = "start_user_session_message";
private static final String TAG_END_USER_SESSION_MESSAGE = "end_user_session_message";
```

### 61.4.22 用户限制（User Restrictions）

除了特定的策略 API 之外，设备所有者（Device Owner）和资料所有者（Profile Owner）可以设置限制设备功能的用户限制：

```java
// ActiveAdmin.java
private static final String TAG_USER_RESTRICTIONS = "user-restrictions";
private static final String TAG_DEFAULT_ENABLED_USER_RESTRICTIONS =
    "default-enabled-user-restrictions";
private static final String TAG_RESTRICTION = "restriction";
```

常见的用户限制包括：

```
UserManager.DISALLOW_INSTALL_APPS
UserManager.DISALLOW_UNINSTALL_APPS
UserManager.DISALLOW_CONFIG_WIFI
UserManager.DISALLOW_SHARE_LOCATION
UserManager.DISALLOW_MODIFY_ACCOUNTS
UserManager.DISALLOW_CONFIG_BLUETOOTH
UserManager.DISALLOW_USB_FILE_TRANSFER
UserManager.DISALLOW_DEBUGGING_FEATURES
UserManager.DISALLOW_CONFIG_VPN
UserManager.DISALLOW_FACTORY_RESET
UserManager.DISALLOW_REMOVE_MANAGED_PROFILE
UserManager.DISALLOW_ADD_USER
UserManager.DISALLOW_MOUNT_PHYSICAL_MEDIA
UserManager.DISALLOW_OUTGOING_CALLS
UserManager.DISALLOW_SMS
UserManager.DISALLOW_CELLULAR_2G
```

策略引擎会特殊处理用户限制：

```java
// PolicyDefinition.java
private static final int POLICY_FLAG_USER_RESTRICTION_POLICY = 1 << 4;
// "Add this flag to any policy that is a user restriction, the reason for
//  this is that there are some special APIs to handle user restriction
//  policies and this is the way we can identify them."
```

### 61.4.23 锁定任务模式（Lock Task Mode）

锁定任务模式将设备固定到特定应用，适用于信息亭（Kiosk）和单一用途设备：

```java
// DevicePolicyManager.java
public static final int LOCK_TASK_FEATURE_BLOCK_ACTIVITY_START_IN_TASK = ...;
public static final int LOCK_TASK_FEATURE_GLOBAL_ACTIONS = ...;
public static final int LOCK_TASK_FEATURE_HOME = ...;
public static final int LOCK_TASK_FEATURE_KEYGUARD = ...;
public static final int LOCK_TASK_FEATURE_NOTIFICATIONS = ...;
public static final int LOCK_TASK_FEATURE_OVERVIEW = ...;
public static final int LOCK_TASK_FEATURE_QUICK_SETTINGS = ...;
public static final int LOCK_TASK_FEATURE_SYSTEM_INFO = ...;
```

策略定义使用 `TopPriority` 解析规则：

```java
// PolicyDefinition.java
static PolicyDefinition<LockTaskPolicy> LOCK_TASK = new PolicyDefinition<>(
    new NoArgsPolicyKey(DevicePolicyIdentifiers.LOCK_TASK_POLICY),
    new TopPriority<>(List.of(
        EnforcingAdmin.getRoleAuthorityOf(ROLE_SYSTEM_FINANCED_DEVICE_CONTROLLER),
        EnforcingAdmin.DPC_AUTHORITY)),
    POLICY_FLAG_LOCAL_ONLY_POLICY,
    (LockTaskPolicy value, Context context, Integer userId, PolicyKey policyKey) ->
        PolicyEnforcerCallbacks.setLockTask(value, context, userId),
    new LockTaskPolicySerializer());
```

---
## 61.5 受管配置（Managed Configurations）

### 61.5.1 应用限制框架（App Restrictions Framework）

受管配置（Managed Configurations，也称为应用限制）允许管理员将键值配置推送到受管应用。这是无需用户交互即可配置工作应用的主要机制。

```mermaid
sequenceDiagram
    participant EMM as EMM Console
    participant DPC as DPC App
    participant DPM as DevicePolicyManager
    participant DPMS as DPMS
    participant APP as Managed App

    EMM->>DPC: Push config for com.example.mail
    DPC->>DPM: setApplicationRestrictions(admin,<br/>"com.example.mail", bundle)
    DPM->>DPMS: setApplicationRestrictions(...)
    DPMS->>DPMS: Persist to XML
    DPMS->>APP: Broadcast ACTION_APPLICATION_RESTRICTIONS_CHANGED

    APP->>DPM: getApplicationRestrictions(packageName)
    DPM->>DPMS: getApplicationRestrictions(...)
    DPMS-->>APP: Bundle with restrictions
```

### 61.5.2 限制类型（Restriction Types）

限制通过包含类型化键值对的 `Bundle` 进行传递。应用在 XML 资源中声明其支持的限制：

```xml
<!-- res/xml/app_restrictions.xml -->
<restrictions xmlns:android="http://schemas.android.com/apk/res/android">
    <restriction
        android:key="server_url"
        android:restrictionType="string"
        android:title="@string/server_url_title"
        android:description="@string/server_url_description"
        android:defaultValue="https://mail.example.com" />
    <restriction
        android:key="allow_personal_use"
        android:restrictionType="bool"
        android:title="@string/personal_use_title"
        android:defaultValue="false" />
    <restriction
        android:key="max_attachment_size"
        android:restrictionType="integer"
        android:title="@string/max_attachment_title"
        android:defaultValue="10" />
</restrictions>
```

支持的限制类型：

| 类型（Type） | XML 值（XML Value） | Java 类型（Java Type） |
|--------------|-------------------|-------------------|
| 布尔（Boolean） | `bool` | `boolean` |
| 字符串（String） | `string` | `String` |
| 整数（Integer） | `integer` | `int` |
| 多选（Multi-select） | `multi-select` | `String[]` |
| 选择（Choice） | `choice` | `String` |
| Bundle（Bundle） | `bundle` | `Bundle`（嵌套） |
| Bundle 数组（Bundle array） | `bundle_array` | `Parcelable[]` |

### 61.5.3 应用限制的委托（Delegation of App Restrictions）

应用限制能力可以被委托：

```java
// DevicePolicyManager.java
public static final String DELEGATION_APP_RESTRICTIONS = "delegation-app-restrictions";
```

这使得 EMM 代理可以将配置管理委托给专门构建的配置应用。

### 61.5.4 RestrictionsManager

应用通过 `RestrictionsManager` 检索其受管配置：

```java
// android.content.RestrictionsManager
public Bundle getApplicationRestrictions() { ... }
public List<RestrictionEntry> getManifestRestrictions(String packageName) { ... }
```

`RestrictionsReceiver` 允许应用接收异步限制更新：

```java
// frameworks/base/core/java/android/service/restrictions/RestrictionsReceiver.java
// Referenced in DevicePolicyManager.java imports:
import android.service.restrictions.RestrictionsReceiver;
```

### 61.5.5 策略引擎处理（Policy Engine Treatment）

应用限制使用 `NON_COEXISTABLE_POLICY` 标志，这意味着每个管理员的限制会独立存储，而非合并：

```java
// PolicyDefinition.java
// POLICY_FLAG_NON_COEXISTABLE_POLICY = 1 << 3
// "admin policies should be treated independently of each other and should not
//  have any resolution logic applied... e.g. application restrictions set by
//  different admins for a single package should not be merged, but saved and
//  queried independent of each other."
```

### 61.5.6 受管配置架构（Managed Configurations Architecture）

```mermaid
graph TB
    subgraph "EMM Server"
        CONSOLE[Admin Console]
    end

    subgraph "DPC on Device"
        DPC[Device Policy Controller]
        DPC_STORE[Restriction Cache]
    end

    subgraph "Android Framework"
        DPM[DevicePolicyManager]
        DPMS_R[DPMS: Restrictions Storage]
        RM[RestrictionsManager]
    end

    subgraph "Managed App"
        APP[App Code]
        APP_XML[app_restrictions.xml]
    end

    CONSOLE --> |"Push config"| DPC
    DPC --> |"setApplicationRestrictions()"| DPM
    DPM --> |"Binder"| DPMS_R
    DPMS_R --> |"ACTION_APPLICATION_<br/>RESTRICTIONS_CHANGED"| APP
    APP --> |"getApplicationRestrictions()"| RM
    RM --> |"Query"| DPMS_R

    APP_XML --> |"Declare supported<br/>restrictions"| CONSOLE
```

### 61.5.7 常见用例的受管应用配置（Managed App Config for Common Use Cases）

常见的受管配置模式：

**VPN 配置**：
```xml
<restriction android:key="vpn_server" android:restrictionType="string" />
<restriction android:key="vpn_protocol" android:restrictionType="choice"
    android:entries="@array/vpn_protocols"
    android:entryValues="@array/vpn_protocol_values" />
```

**电子邮件配置**：
```xml
<restriction android:key="email_server" android:restrictionType="string" />
<restriction android:key="email_port" android:restrictionType="integer" />
<restriction android:key="use_ssl" android:restrictionType="bool" />
```

**Wi-Fi 配置**（通过 DPC）：
```xml
<restriction android:key="wifi_ssid" android:restrictionType="string" />
<restriction android:key="wifi_security_type" android:restrictionType="choice" />
```

---
## 61.6  COPE 与完全托管设备

### 61.6.1  完全托管设备配置

完全托管设备在初始设置期间通过 `provisionFullyManagedDevice()` 进行配置：

```java
// frameworks/base/core/java/android/app/admin/FullyManagedDeviceProvisioningParams.java
public final class FullyManagedDeviceProvisioningParams implements Parcelable {
    @NonNull private final ComponentName mDeviceAdminComponentName;
    @NonNull private final String mOwnerName;
    private final boolean mLeaveAllSystemAppsEnabled;
    @Nullable private final String mTimeZone;
    private final long mLocalTime;
    @Nullable private final Locale mLocale;
    private final boolean mDeviceOwnerCanGrantSensorsPermissions;
    @NonNull private final PersistableBundle mAdminExtras;
    private final boolean mDemoDevice;
}
```

### 61.6.2  配置方法

Android 支持多种配置入口：

```mermaid
graph TB
    subgraph "Provisioning Methods"
        QR[QR Code Scan]
        NFC[NFC Bump]
        ZTE["Zero-Touch<br/>Enrollment"]
        ADB["adb shell dpm<br/>set-device-owner"]
        CLOUD["Cloud Enrollment<br/>Knox/ZTE portal"]
    end

    subgraph "ManagedProvisioning App"
        MP["Managed Provisioning<br/>System App"]
    end

    subgraph "DevicePolicyManagerService"
        DPMS_PROV["provisionFullyManagedDevice()"]
    end

    QR --> MP
    NFC --> MP
    ZTE --> MP
    ADB --> DPMS_PROV
    CLOUD --> MP
    MP --> DPMS_PROV
```

配置意图（intents）：

```java
// DevicePolicyManager.java
public static final String ACTION_PROVISION_MANAGED_DEVICE
    = "android.app.action.PROVISION_MANAGED_DEVICE";
public static final String ACTION_PROVISION_MANAGED_PROFILE
    = "android.app.action.PROVISION_MANAGED_PROFILE";
public static final String ACTION_PROVISION_MANAGED_USER
    = "android.app.action.PROVISION_MANAGED_USER";
```

### 61.6.3  设备所有者能力

设备所有者（Device Owner）拥有最广泛的能力集：

| 类别 | 能力 |
|------|------|
| **网络** | 设置全局代理、配置 Wi-Fi、设置 VPN、配置私有 DNS |
| **安全** | 启用安全日志记录、启用网络日志记录、生成认证密钥 |
| **应用** | 静默安装/卸载应用、隐藏应用、暂停应用、阻止卸载 |
| **系统** | 设置系统更新策略、重启设备、设置时间/时区 |
| **用户** | 创建/删除用户、切换用户、设置关联 ID |
| **硬件** | 禁用摄像头、禁用屏幕截图、禁用 USB 数据 |
| **电话** | 配置 APN、管理订阅 |
| **身份** | 设置组织名称、设置设备所有者锁屏信息 |

### 61.6.4  COPE 架构

COPE 将个人侧的设备所有者（Device Owner）权限与工作资料中的配置文件所有者（Profile Owner）权限相结合。关键区别在于 `mOrganizationOwnedProvisioning` 标志：

```java
// ManagedProfileProvisioningParams.java
private final boolean mOrganizationOwnedProvisioning;
```

当此标志为 true 时，配置文件所有者获得对个人资料的额外能力：

1. **暂停个人应用**：当工作资料关闭时间过长时。
2. **强制密码策略**：在设备级锁屏上。
3. **控制网络日志记录**：针对整个设备。
4. **查询设备标识符**（IMEI、序列号）。

```mermaid
graph TB
    subgraph "COPE Device"
        subgraph "Personal Profile (User 0)"
            PP_APPS[Personal Apps]
            PP_SETTINGS[Personal Settings]
            PP_RESTRICT["IT-restricted:<br/>- Password complexity<br/>- Camera policy<br/>- App suspension"]
        end

        subgraph "Work Profile (User 10)"
            WP_APPS[Work Apps]
            WP_DPC[Profile Owner DPC]
            WP_CONFIG[Managed Configs]
            WP_FULL["Full IT control:<br/>- App install/remove<br/>- App restrictions<br/>- VPN<br/>- Certificates"]
        end

        WP_DPC --> |"org-owned<br/>privileges"| PP_RESTRICT
        WP_DPC --> WP_FULL
    end
```

### 61.6.5  COPE 与完全托管对比

```
Feature                  | Fully Managed | COPE
-------------------------|---------------|------
Device Owner present     | Yes           | No (profile owner with elevated rights)
Personal apps allowed    | IT decision   | Yes (primary purpose)
Personal app visibility  | IT can see    | IT cannot see
Work profile exists      | Optional      | Yes
User can remove work     | No            | No (org-owned)
Factory reset control    | Full          | Via FRP
Personal app suspension  | N/A           | Yes (if work off too long)
```

### 61.6.6  分期设备

Android 还支持分期协议下的「分期设备（financed device）」模式：

```java
// DevicePolicyManager.java
public static final int DEVICE_OWNER_TYPE_DEFAULT = 0;
public static final int DEVICE_OWNER_TYPE_FINANCED = 1;
```

分期设备控制器使用 `ROLE_SYSTEM_FINANCED_DEVICE_CONTROLLER` 角色，并在策略解析中具有特定优先级：

```java
// PolicyDefinition.java (example: Lock task)
new TopPriority<>(List.of(
    EnforcingAdmin.getRoleAuthorityOf(ROLE_SYSTEM_FINANCED_DEVICE_CONTROLLER),
    EnforcingAdmin.DPC_AUTHORITY))
```

### 61.6.7  系统更新策略

设备所有者可以控制系统更新的应用方式：

```java
// Referenced in Owners.java
import android.app.admin.SystemUpdatePolicy;
import android.app.admin.SystemUpdateInfo;
```

四种更新策略：

- **自动**：一旦可用立即安装更新。
- **窗口化**：在配置的维护窗口期间安装。
- **推迟**：最多推迟 30 天。
- **冻结期**：在指定日期范围内完全阻止更新。

```java
// DevicePolicyManager.java
// FreezePeriod allows blocking updates (e.g., during holiday sales)
import android.app.admin.FreezePeriod;
```

### 61.6.8  始终开启的 VPN

设备和配置文件所有者可以强制始终开启的 VPN：

```java
// ActiveAdmin.java
private static final String TAG_ALWAYS_ON_VPN_PACKAGE = "vpn-package";
```

配置始终开启的 VPN 后，网络流量将被阻止，直到 VPN 连接（锁定模式）。
## 61.7  跨配置文件通信（Cross-Profile Communication）

### 61.7.1  跨配置文件边界（The Cross-Profile Boundary）

工作/个人边界是 Android Enterprise 最重要的安全特性之一。默认情况下，一个配置文件中的应用无法查看或与另一个配置文件中的应用或数据进行交互。跨配置文件通信必须通过多种机制显式启用。

```mermaid
graph TB
    subgraph "Personal Profile"
        P_APP[Personal App]
        P_CONTACTS[Personal Contacts]
        P_CALENDAR[Personal Calendar]
    end

    subgraph "Cross-Profile Mechanisms"
        CPI["Cross-Profile<br/>Intent Filters"]
        CPA["CrossProfileApps<br/>API"]
        CPP["Cross-Profile<br/>Providers"]
        CPCP["Cross-Profile<br/>Calendar/Contacts"]
    end

    subgraph "Work Profile"
        W_APP[Work App]
        W_CONTACTS[Work Contacts]
        W_CALENDAR[Work Calendar]
    end

    P_APP --> CPI --> W_APP
    P_APP --> CPA --> W_APP
    P_CONTACTS <--> CPP <--> W_CONTACTS
    P_CALENDAR <--> CPCP <--> W_CALENDAR
```

### 61.7.2  跨配置文件 Intent 过滤器（Cross-Profile Intent Filters）

DPC（设备策略控制器）控制哪些 Intent 可以跨配置文件边界：

```java
// DevicePolicyManager.java
public void addCrossProfileIntentFilter(
    @Nullable ComponentName admin,
    IntentFilter filter,
    int flags) { ... }

public void clearCrossProfileIntentFilters(
    @Nullable ComponentName admin) { ... }
```

这些标志控制方向：

```java
// DevicePolicyManager.java
public static final int FLAG_PARENT_CAN_ACCESS_MANAGED = 0x0001;
// Personal apps can resolve intents to work apps

public static final int FLAG_MANAGED_CAN_ACCESS_PARENT = 0x0002;
// Work apps can resolve intents to personal apps
```

### 61.7.3  默认跨配置文件 Intent 过滤器（Default Cross-Profile Intent Filters）

即使 DPC 未进行任何配置，系统也会为基本功能提供默认的跨配置文件 Intent 过滤器。这些通常包括：

- **电话呼叫（Phone calls）**：允许个人拨号器显示工作联系人。
- **网页 URL（Web URLs）**：允许跨配置文件进行链接导航。
- **设置（Settings）**：允许从任一配置文件访问设备设置。

### 61.7.4  CrossProfileApps API

`CrossProfileApps` 类为跨配置文件交互提供了更高级别的 API：

```java
// frameworks/base/core/java/android/content/pm/CrossProfileApps.java
public class CrossProfileApps {

    public static final String ACTION_CAN_INTERACT_ACROSS_PROFILES_CHANGED =
        "android.content.pm.action.CAN_INTERACT_ACROSS_PROFILES_CHANGED";

    // Start an activity in another profile
    public void startMainActivity(
        ComponentName component, UserHandle targetUser) { ... }

    // Get profiles available for cross-profile interaction
    public List<UserHandle> getTargetUserProfiles() { ... }

    // Check if cross-profile interaction is allowed
    public boolean canInteractAcrossProfiles() { ... }
    public boolean canRequestInteractAcrossProfiles() { ... }
}
```

### 61.7.5  跨配置文件应用清单声明（Cross-Profile App Manifest Declaration）

希望跨配置文件交互的应用在其清单文件中进行声明：

```xml
<manifest>
    <application android:crossProfile="true">
        <!-- App can receive CAN_INTERACT_ACROSS_PROFILES_CHANGED
             in manifest receivers -->
    </application>
</manifest>
```

### 61.7.6  个人应用中的工作联系人（Work Contacts in Personal Apps）

最明显的跨配置文件特性之一是在个人电话应用中显示工作联系人。这由多个策略控制：

```java
// ActiveAdmin.java
private static final String TAG_DISABLE_CALLER_ID = "disable-caller-id";
private static final String TAG_DISABLE_CONTACTS_SEARCH = "disable-contacts-search";
private static final String TAG_DISABLE_BLUETOOTH_CONTACT_SHARING =
    "disable-bt-contacts-sharing";
```

管理员可以独立控制：

1. **跨配置文件的来电显示（Caller ID）**（显示来电的工作联系人名称）。
2. **跨配置文件的联系人搜索（Contact search）**（从个人应用查找工作联系人）。
3. **蓝牙联系人共享（Bluetooth contact sharing）**（通过蓝牙与车载套件共享工作联系人）。

```mermaid
graph LR
    subgraph "Personal Side"
        DIALER[Phone Dialer]
        BT["Bluetooth<br/>Car Kit"]
    end

    subgraph "Policy Controls"
        CID["disableCallerIdAccess<br/>(per admin)"]
        CS["disableContactsSearch<br/>(per admin)"]
        BCS["disableBluetoothContactSharing<br/>(per admin)"]
    end

    subgraph "Work Contacts"
        WC[Work Contacts DB]
    end

    DIALER -->|"Caller ID lookup"| CID
    DIALER -->|"Contact search"| CS
    BT -->|"Contact sync"| BCS
    CID -->|"if allowed"| WC
    CS -->|"if allowed"| WC
    BCS -->|"if allowed"| WC
```

### 61.7.7  跨配置文件日历（Cross-Profile Calendar）

管理员可以允许个人日历应用查看工作日历事件：

```java
// ActiveAdmin.java
private static final String TAG_CROSS_PROFILE_CALENDAR_PACKAGES =
    "cross-profile-calendar-packages";
private static final String TAG_CROSS_PROFILE_CALENDAR_PACKAGES_NULL =
    "cross-profile-calendar-packages-null";
```

### 61.7.8  跨配置文件微件提供程序（Cross-Profile Widget Providers）

可以允许微件提供程序在个人启动器上显示工作微件：

```java
// ActiveAdmin.java
private static final String TAG_CROSS_PROFILE_WIDGET_PROVIDERS =
    "cross-profile-widget-providers";
private static final String TAG_PROVIDER = "provider";
```

策略引擎将其定义为特定策略：

```java
// PolicyDefinition.java (referenced)
static final PolicyDefinition<...> CROSS_PROFILE_WIDGET_PROVIDER = ...;
```

### 61.7.9  跨配置文件软件包（Cross-Profile Packages）

管理员可以配置一组允许用于跨配置文件通信的软件包：

```java
// ActiveAdmin.java
private static final String TAG_CROSS_PROFILE_PACKAGES = "cross-profile-packages";
```

### 61.7.10  连接的工作与个人应用（Connected Work and Personal Apps）

`crossProfile` 清单属性启用跨两个配置文件工作的“连接”应用：

```xml
<!-- App manifest -->
<application android:crossProfile="true">
    <activity android:name=".MainActivity">
        <intent-filter>
            <action android:name="android.intent.action.MAIN" />
            <category android:name="android.intent.category.LAUNCHER" />
        </intent-filter>
    </activity>
</application>
```

当应用声明 `crossProfile="true"` 时，它将获得若干能力：

1. 它可以在清单接收器中接收 `CAN_INTERACT_ACROSS_PROFILES_CHANGED` 广播（而不仅仅是动态注册的）。
2. 系统可能会提示用户授予应用跨配置文件交互权限。
3. 该应用可以使用 `CrossProfileApps.canInteractAcrossProfiles()` 检查当前是否拥有权限。

### 61.7.11  跨配置文件数据共享模式（Cross-Profile Data Sharing Patterns）

存在几种跨配置文件共享数据的模式：

```mermaid
graph TB
    subgraph "Pattern 1: Intent-Based"
        P1_SRC[Personal App] -->|"startActivity()"| P1_FILTER["Cross-Profile<br/>Intent Filter"]
        P1_FILTER -->|"Resolved"| P1_DST[Work App]
    end

    subgraph "Pattern 2: Provider-Based"
        P2_SRC[Personal App] -->|"ContentResolver.query()"| P2_PROV["Cross-Profile<br/>Content Provider"]
        P2_PROV -->|"Filtered results"| P2_DATA[Work Data]
    end

    subgraph "Pattern 3: Direct Start"
        P3_SRC[Personal App] -->|"CrossProfileApps<br/>.startMainActivity()"| P3_DST[Work App Instance]
    end

    subgraph "Pattern 4: Clipboard"
        P4_SRC["Work App<br/>(copy)"] -->|"Clipboard<br/>(if allowed)"| P4_DST["Personal App<br/>(paste)"]
    end
```

每种模式具有不同的安全含义：

| 模式（Pattern） | 控制级别（Control Level） | 用例（Use Case） |
|---------|--------------|----------|
| 基于 Intent（Intent-based） | 管理员配置过滤器 | 打开链接、共享内容 |
| 基于 Provider（Provider-based） | 管理员 + 系统控制 | 联系人、日历查找 |
| 直接启动（Direct start） | 应用 + 用户 + 管理员同意 | 在个人实例和工作实例间切换 |
| 剪贴板（Clipboard） | 管理员控制 | 跨配置文件复制粘贴 |

### 61.7.12  跨配置文件内容提供程序访问（Cross-Profile Content Provider Access）

系统为跨配置文件提供程序访问提供了特殊 URI。对于联系人，`ContactsContract.Directory` 类提供：

```java
// DevicePolicyManager.java imports
import android.provider.ContactsContract.Directory;
```

带有 `ENTERPRISE` 标志的目录表示可供个人配置文件使用的工作联系人。系统根据管理员的来电显示和联系人搜索策略实施访问控制。

### 61.7.13  配置文件交互流程（Profile Interaction Flow）

个人应用尝试与工作应用交互时的完整流程：

```mermaid
sequenceDiagram
    participant PA as Personal App
    participant AMS as ActivityManagerService
    participant PMS as PackageManagerService
    participant DPMS as DevicePolicyManagerService
    participant WA as Work App

    PA->>AMS: startActivity(intent)
    AMS->>PMS: resolveActivity(intent, userId=0)

    PMS->>PMS: Check local resolvers<br/>(personal profile)

    PMS->>DPMS: getCrossProfileIntentFilters()
    DPMS-->>PMS: List of IntentFilters

    PMS->>PMS: Match intent against<br/>cross-profile filters

    alt Match found with FLAG_MANAGED_CAN_ACCESS_PARENT
        PMS->>PMS: Resolve in work profile (userId=10)
        PMS-->>AMS: ResolveInfo (work app)
        AMS->>WA: Start activity in work profile
    else No match
        PMS-->>AMS: No cross-profile match
        AMS-->>PA: ActivityNotFoundException
    end
```

---
## 61.8 合规性与安全性（Compliance and Security）

### 61.8.1 安全日志（Security Logging）

安全日志用于捕获设备上的安全相关事件。`SecurityLogMonitor` 类管理日志缓冲区：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   SecurityLogMonitor.java
class SecurityLogMonitor implements Runnable {
    // "A class managing access to the security logs. It maintains an internal
    //  buffer of pending logs to be retrieved by the device owner. The logs are
    //  retrieved from the logd daemon via JNI binding, and kept until device
    //  owner has retrieved to prevent loss of logs. Access to the logs from
    //  the device owner is rate-limited, and device owner is notified when the
    //  logs are ready to be retrieved. This happens every two hours, or when
    //  our internal buffer is larger than a certain threshold."
}
```

```mermaid
graph LR
    subgraph "Kernel/System"
        LOGD[logd daemon]
    end

    subgraph "SecurityLogMonitor"
        JNI[JNI Bridge]
        BUFFER[Internal Buffer]
        TIMER[2-hour Timer]
        THRESHOLD["1024 Entry<br/>Threshold"]
    end

    subgraph "Device Owner"
        DPC_SEC[DPC App]
        DPC_CB["onSecurityLogsAvailable()"]
    end

    LOGD -->|"Security events"| JNI
    JNI --> BUFFER

    TIMER -->|"Notify"| DPC_CB
    THRESHOLD -->|"Notify"| DPC_CB
    DPC_SEC -->|"retrieveSecurityLogs()"| BUFFER
```

安全事件包括：

- ADB 连接/断开连接
- 应用进程启动
- 锁屏解除/锁定
- 媒体挂载/卸载
- 操作系统启动/关闭
- 密码更改/失败
- 证书安装
- 密钥生成事件

### 61.8.2 审计日志（Audit Logging）

除安全日志外，Android 还支持审计日志：

```java
// PolicyDefinition.java
static PolicyDefinition<Boolean> AUDIT_LOGGING = new PolicyDefinition<>(
    new NoArgsPolicyKey(DevicePolicyIdentifiers.AUDIT_LOGGING_POLICY),
    TRUE_MORE_RESTRICTIVE,
    POLICY_FLAG_GLOBAL_ONLY_POLICY,
    PolicyEnforcerCallbacks::enforceAuditLogging,
    new BooleanPolicySerializer());
```

在客户端，`DevicePolicyManager` 通过 `setAuditLogEnabled(boolean)` / `isAuditLogEnabled()` 以及通过 `setAuditLogEventCallback(...)` 注册的流式回调来暴露审计日志。该回调通过 `IAuditLogEventsCallback` AIDL 接口传递：

```java
// frameworks/base/core/java/android/app/admin/DevicePolicyManager.java
public void setAuditLogEnabled(boolean enabled) { ... }
public boolean isAuditLogEnabled() { ... }
public void setAuditLogEventCallback(Executor executor,
        Consumer<List<SecurityEvent>> callback) {
    // wraps the consumer in an IAuditLogEventsCallback.Stub
}
```

与传统的安全日志（批处理事件并在缓冲区满时通知管理员）不同，审计日志在 `SecurityEvent` 生成时立即将其流式传输到已注册的回调，这使得它可用于近实时合规性监控。相应的服务器方法是 `IDevicePolicyManager` 上的 `setAuditLogEnabled(String callerPackage, boolean enabled)` 和 `isAuditLogEnabled(String callerPackage)`。

### 61.8.3 网络日志（Network Logging）

网络日志用于捕获 DNS 查询和 TCP 连接：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   NetworkLogger.java
final class NetworkLogger {
    private final DevicePolicyManagerService mDpm;
    private final PackageManagerInternal mPm;
    private final AtomicBoolean mIsLoggingEnabled = new AtomicBoolean(false);
    private final int mTargetUserId;
}
```

`NetworkLogger` 注册一个 `INetdEventCallback` 来拦截网络事件：

```java
// NetworkLogger.java
private final INetdEventCallback mNetdEventCallback = new BaseNetdEventCallback() {
    @Override
    public void onDnsEvent(int netId, int eventType, int returnCode,
            String hostname, String[] ipAddresses, int ipAddressesCount,
            long timestamp, int uid) {
        if (!mIsLoggingEnabled.get()) return;
        if (!shouldLogNetworkEvent(uid)) return;
        DnsEvent dnsEvent = new DnsEvent(hostname, ipAddresses,
            ipAddressesCount, mPm.getNameForUid(uid), timestamp);
        sendNetworkEvent(dnsEvent);
    }

    @Override
    public void onConnectEvent(String ipAddr, int port,
            long timestamp, int uid) {
        if (!mIsLoggingEnabled.get()) return;
        // ... similar filtering and event creation
    }
};
```

网络日志处理程序将事件进行批处理：

```java
// NetworkLoggingHandler.java
// (companion to NetworkLogger, handles batching and delivery)
```

```mermaid
sequenceDiagram
    participant NET as Network Stack
    participant NL as NetworkLogger
    participant NLH as NetworkLoggingHandler
    participant DPMS as DPMS
    participant DPC as DPC App

    NET->>NL: onDnsEvent(hostname, ips, uid)
    NL->>NL: shouldLogNetworkEvent(uid)?
    NL->>NLH: sendNetworkEvent(DnsEvent)

    NLH->>NLH: Buffer events<br/>(batch by time/count)

    NLH->>DPMS: Notify batch ready
    DPMS->>DPC: ACTION_NETWORK_LOGS_AVAILABLE

    DPC->>DPMS: retrieveNetworkLogs(batchToken)
    DPMS-->>DPC: List<NetworkEvent>
```

### 61.8.4 设备认证（Device Attestation）

设备认证允许设备策略控制器（DPC）使用基于硬件的密钥向远程服务器证明设备身份：

```java
// DevicePolicyManager.java
public static final int ID_TYPE_BASE_INFO = 1;   // Manufacturer info
public static final int ID_TYPE_SERIAL = 2;       // Serial number
public static final int ID_TYPE_IMEI = 4;         // IMEI
public static final int ID_TYPE_MEID = 8;         // MEID
public static final int ID_TYPE_INDIVIDUAL_ATTESTATION = 16; // Device-unique key
```

认证流程：

```mermaid
sequenceDiagram
    participant DPC as DPC App
    participant DPM as DevicePolicyManager
    participant KS as KeyStore
    participant TEE as TEE/StrongBox
    participant SRV as Remote Server

    DPC->>DPM: generateKeyPair("RSA", keySpec,<br/>ID_TYPE_SERIAL | ID_TYPE_IMEI)
    DPM->>KS: Generate key with attestation
    KS->>TEE: Create key in secure hardware
    TEE-->>KS: Attestation certificate chain

    KS-->>DPM: AttestedKeyPair
    DPM-->>DPC: AttestedKeyPair

    DPC->>DPC: Extract attestation certs
    DPC->>SRV: Send attestation chain

    SRV->>SRV: Verify chain against<br/>Google root certificate
    SRV->>SRV: Extract device properties<br/>from attestation extension
    SRV-->>DPC: Device verified
```

生成的密钥对包含一个可以对照 Google 根证书颁发机构（root CA）验证的认证证书链。认证扩展包含设备属性（操作系统版本、补丁级别、启动状态、设备 ID）。

### 61.8.5 认证证书链结构（Attestation Certificate Chain Structure）

认证证书链具有特定的结构，远程服务器会验证该结构：

```mermaid
graph TB
    subgraph "Attestation Chain"
        ROOT["Google Hardware<br/>Attestation Root CA"]
        INTER["Intermediate CA<br/>Batch Certificate"]
        DEVICE["Device Attestation<br/>Certificate"]
        KEY["Key Attestation<br/>Certificate"]
    end

    ROOT --> INTER
    INTER --> DEVICE
    DEVICE --> KEY

    subgraph "Attestation Extension"
        EXT_OS["OS Version: 15"]
        EXT_PATCH["Patch Level: 2025-03-01"]
        EXT_BOOT["Boot State: verified"]
        EXT_ID["Device ID: serial/IMEI"]
        EXT_VB["Verified Boot State: green"]
        EXT_APP["App ID: SHA-256 of signing cert"]
    end

    KEY --> EXT_OS
    KEY --> EXT_PATCH
    KEY --> EXT_BOOT
    KEY --> EXT_ID
    KEY --> EXT_VB
    KEY --> EXT_APP
```

认证扩展（OID 1.3.6.1.4.1.11129.2.1.17）包含：

| 字段 | 说明 |
|-------|-------------|
| `attestationVersion` | 认证格式版本 |
| `attestationSecurityLevel` | 可信执行环境（TEE）或 StrongBox |
| `keymasterVersion` | KeyMaster/KeyMint 版本 |
| `keymasterSecurityLevel` | 执行环境 |
| `attestationChallenge` | 服务器提供的挑战（一次性随机数 nonce） |
| `uniqueId` | 设备唯一标识（如果请求） |
| `softwareEnforced` | 软件强制密钥属性 |
| `teeEnforced` | 硬件强制密钥属性 |

在 `teeEnforced` 中，服务器可以验证：

- `osVersion` —— 确切的 Android 版本
- `osPatchLevel` —— 安全补丁级别
- `rootOfTrust` —— 已验证的启动状态、公钥、设备锁定状态
- `attestationApplicationId` —— 请求应用的签名证书

### 61.8.6 证书管理（Certificate Management）

设备策略控制器（DPC）可以安装证书颁发机构（CA）证书和客户端证书：

```java
// DevicePolicyManager.java (delegation)
public static final String DELEGATION_CERT_INSTALL = "delegation-cert-install";
public static final String DELEGATION_CERT_SELECTION = "delegation-cert-selection";
```

`CertificateMonitor` 跟踪管理员安装的证书：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   CertificateMonitor.java
// Monitors CA certificates installed by the admin
```

### 61.8.7 密码合规性检查（Password Compliance Checking）

设备策略控制器（DPC）可以检查当前密码是否符合要求：

```java
// DevicePolicyManager.java
// isActivePasswordSufficient() - checks against admin's password policy
// getPasswordComplexity() - returns current complexity level

@RequiresPermission(REQUEST_PASSWORD_COMPLEXITY)
public static final String EXTRA_PASSWORD_COMPLEXITY =
    "android.app.extra.PASSWORD_COMPLEXITY";
```

合规性操作：

```java
// DevicePolicyManager.java
public static final String ACTION_CHECK_POLICY_COMPLIANCE
    = "android.app.action.CHECK_POLICY_COMPLIANCE";
```

### 61.8.8 合规性确认（Compliance Acknowledgement）

从 Android 12 开始，系统要求设备策略控制器（DPC）确认合规状态：

```java
// DeviceAdminReceiver.java
public static final String ACTION_COMPLIANCE_ACKNOWLEDGEMENT_REQUIRED
    = "android.app.action.COMPLIANCE_ACKNOWLEDGEMENT_REQUIRED";
```

### 61.8.9 安全补丁验证（Security Patching Verification）

设备策略控制器（DPC）可以查询设备的安全补丁级别并强制执行最低级别。设备策略管理器服务（DPMS）导入系统更新查询权限：

```java
// DevicePolicyManagerService.java
import static android.Manifest.permission
    .MANAGE_DEVICE_POLICY_QUERY_SYSTEM_UPDATES;
```

### 61.8.10 USB 数据信号控制（USB Data Signaling Control）

对于高安全环境，可以禁用 USB 数据：

```java
// DevicePolicyManagerService.java
import static android.Manifest.permission
    .MANAGE_DEVICE_POLICY_USB_DATA_SIGNALLING;
```

### 61.8.11 内存标记扩展（Memory Tagging Extension，MTE）

在支持的硬件上，设备策略控制器（DPC）可以启用 MTE 以增强内存安全性：

```java
// DevicePolicyManagerService.java
import static android.Manifest.permission.MANAGE_DEVICE_POLICY_MTE;

// PolicyDefinition.java
import static android.app.admin.DevicePolicyIdentifiers.MEMORY_TAGGING_POLICY;
```

### 61.8.12 内容保护（Content Protection）

设备策略控制器（DPC）可以通过三态策略控制内容保护。`DevicePolicyManager` 常量如下：

```java
// frameworks/base/core/java/android/app/admin/DevicePolicyManager.java
public static final int CONTENT_PROTECTION_NOT_CONTROLLED_BY_POLICY = 0;
public static final int CONTENT_PROTECTION_DISABLED = 1;
public static final int CONTENT_PROTECTION_ENABLED = 2;
```

`setContentProtectionPolicy`/`getContentProtectionPolicy` 通过策略引擎路由，策略标识符为 `DevicePolicyIdentifiers.CONTENT_PROTECTION_POLICY`（`"contentProtection"`），客户端 API 受 `MANAGE_DEVICE_POLICY_CONTENT_PROTECTION` 权限控制。默认状态 `CONTENT_PROTECTION_NOT_CONTROLLED_BY_POLICY` 保持设备自身的内容保护设置不变，将"无意见"与显式禁用区分开。

### 61.8.13 设备被盗状态（Stolen Device State）

Android 支持设备防盗 API：

```java
// DevicePolicyManager.java (flags)
import static android.app.admin.flags.Flags.FLAG_DEVICE_THEFT_API_ENABLED;

// DevicePolicyManagerService.java
import static android.Manifest.permission.QUERY_DEVICE_STOLEN_STATE;
```

### 61.8.14 设备策略状态（Device Policy State）

设备策略控制器（DPC）可以查询完整的设备策略状态：

```java
// frameworks/base/core/java/android/app/admin/DevicePolicyState.java
public final class DevicePolicyState implements Parcelable {
    // Complete snapshot of all active policies on the device
}
```

### 61.8.15 企业专用标识符（Enterprise-Specific ID）

为了保护隐私的设备标识，Android 生成企业专用标识符：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   EnterpriseSpecificIdCalculator.java
// Generates a stable per-enterprise device ID without exposing
// hardware identifiers
```

### 61.8.16 远程 Bug 报告（Remote Bugreport）

设备策略控制器（DPC）可以请求从设备获取 Bug 报告：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   RemoteBugreportManager.java
// Manages remote bug report requests from the admin

// DevicePolicyData.java
private static final String TAG_LAST_BUG_REPORT_REQUEST = "last-bug-report-request";
```

### 61.8.17 Wi-Fi 服务集标识（SSID）策略

管理员可以控制设备可以连接哪些 Wi-Fi 网络：

```java
// ActiveAdmin.java references WifiSsidPolicy
import android.app.admin.WifiSsidPolicy;

// Two modes:
import static android.app.admin.WifiSsidPolicy.WIFI_SSID_POLICY_TYPE_ALLOWLIST;
import static android.app.admin.WifiSsidPolicy.WIFI_SSID_POLICY_TYPE_DENYLIST;
```

在允许列表模式下，只能连接指定的 SSID。在拒绝列表模式下，指定的 SSID 被阻止。

### 61.8.18 私有域名系统（DNS）策略

管理员可以配置私有 DNS（基于 TLS 的 DNS，DNS-over-TLS）设置：

```java
// DevicePolicyManager.java
public static final int PRIVATE_DNS_MODE_OFF = 1;
public static final int PRIVATE_DNS_MODE_OPPORTUNISTIC = 2;
public static final int PRIVATE_DNS_MODE_PROVIDER_HOSTNAME = 3;
public static final int PRIVATE_DNS_MODE_UNKNOWN = 0;

public static final int PRIVATE_DNS_SET_NO_ERROR = 0;
public static final int PRIVATE_DNS_SET_ERROR_FAILURE_SETTING = 1;
```

### 61.8.19 优先网络服务（Preferential Network Service）

对于需要专用网络路径的企业场景：

```java
// Referenced in ActiveAdmin
import android.app.admin.PreferentialNetworkServiceConfig;
```

这允许管理员配置企业网络偏好，确保工作流量使用特定的网络切片或企业接入点名称（APN）。

### 61.8.20 APN 配置（Telephony）

设备所有者可以管理接入点名称（APN）设置：

```java
// DevicePolicyManagerService.java
import static android.provider.Telephony.Carriers.DPC_URI;
import static android.provider.Telephony.Carriers.ENFORCE_KEY;
import static android.provider.Telephony.Carriers.ENFORCE_MANAGED_URI;
import static android.provider.Telephony.Carriers.INVALID_APN_ID;
```

### 61.8.21 包策略（Package Policy）

管理员可以控制哪些包允许用于特定目的：

```java
// Referenced in DevicePolicyManager
import android.app.admin.PackagePolicy;
// PackagePolicy allows allowlist/denylist of packages for specific
// capabilities (e.g., cross-profile intent handling)
```

### 61.8.22 临时用户（Ephemeral Users）

设备所有者可以强制创建临时用户，确保用户注销时所有用户数据被删除：

```java
// ActiveAdmin.java
private static final String TAG_FORCE_EPHEMERAL_USERS = "force_ephemeral_users";
```

这在教育或零售环境中的共享设备上特别有用。

### 61.8.23 受保护包（Protected Packages）

管理员可以保护特定包免受用户干扰：

```java
// DevicePolicyData.java
private static final String TAG_PROTECTED_PACKAGES = "protected-packages";
```

### 61.8.24 绕过角色资格（Bypass Role Qualifications）

在某些企业场景中，管理员需要将角色授予不符合正常资格标准的包：

```java
// DevicePolicyData.java
private static final String TAG_BYPASS_ROLE_QUALIFICATIONS =
    "bypass-role-qualifications";
```

### 61.8.25 二次锁屏（Secondary Lock Screen）

管理员可以启用二次锁屏：

```java
// DevicePolicyData.java
private static final String TAG_SECONDARY_LOCK_SCREEN = "secondary-lock-screen";
```

这允许设备策略控制器（DPC）实现一个额外的锁屏（例如用于合规性验证），该锁屏出现在标准锁屏之前或之后。

### 61.8.26 应用豁免（App Exemptions）

管理员可以豁免特定应用免受各种系统限制：

```java
// DevicePolicyManager.java
public static final int EXEMPT_FROM_ACTIVITY_BG_START_RESTRICTION = ...;
public static final int EXEMPT_FROM_DISMISSIBLE_NOTIFICATIONS = ...;
public static final int EXEMPT_FROM_HIBERNATION = ...;
public static final int EXEMPT_FROM_POWER_RESTRICTIONS = ...;
public static final int EXEMPT_FROM_SUSPENSION = ...;
```

这些豁免确保关键的企业应用（如 VPN 客户端或管理代理）即使在电量优化或挂起策略下也能继续运行。

### 61.8.27 完整合规性架构（Complete Compliance Architecture）

```mermaid
graph TB
    subgraph "EMM Server"
        SRV_POLICY[Policy Configuration]
        SRV_COMPLIANCE[Compliance Engine]
        SRV_ATTEST[Attestation Verifier]
    end

    subgraph "Device"
        subgraph "DPC App"
            DPC_AGENT[Management Agent]
            DPC_COMPLIANCE[Compliance Checker]
        end

        subgraph "DPMS"
            SEC_LOG[Security Log Monitor]
            NET_LOG[Network Logger]
            CERT_MON[Certificate Monitor]
            ATTEST[Key Attestation]
        end

        subgraph "Hardware"
            TEE_HW[TEE / StrongBox]
            KS_HW[Hardware Keystore]
        end
    end

    SRV_POLICY --> |"Push policies"| DPC_AGENT
    DPC_AGENT --> |"Set policies"| SEC_LOG
    DPC_AGENT --> |"Set policies"| NET_LOG
    DPC_AGENT --> |"Install certs"| CERT_MON

    SEC_LOG --> |"Security events"| DPC_COMPLIANCE
    NET_LOG --> |"Network events"| DPC_COMPLIANCE
    DPC_COMPLIANCE --> |"Report status"| SRV_COMPLIANCE

    DPC_AGENT --> |"Request attestation"| ATTEST
    ATTEST --> |"Generate key"| TEE_HW
    TEE_HW --> |"Cert chain"| ATTEST
    ATTEST --> |"Attestation result"| SRV_ATTEST
```

### 61.8.28 作为系统管理员的高级保护模式（Advanced Protection Mode as a System Admin）

Android 16 引入了，Android 17 扩展了**高级保护模式（Advanced Protection Mode，AAPM）** —— 一个面向用户的单一开关（设置），可以同时开启一组强化的安全功能。从架构上看，有趣的部分是它*如何*执行这些功能：AAPM **不是**设备策略管理器服务（DPMS）的一部分，也**不是**设备策略控制器（DPC）。它是一个独立的系统服务，通过第 61.2 节描述的策略引擎，以*系统管理员*的身份驱动一些现有的设备策略。

该服务及其客户端 API 位于 devicepolicy 包之外：

```java
// frameworks/base/services/core/java/com/android/server/security/advancedprotection/
//   AdvancedProtectionService.java                (the system service)
// frameworks/base/core/java/android/security/advancedprotection/
//   AdvancedProtectionManager.java                (the @SystemService client)
public static final String ADVANCED_PROTECTION_SYSTEM_ENTITY =
        "android.security.advancedprotection";
```

每个强化能力都是一个位于 `services/core/java/com/android/server/security/advancedprotection/features/` 下的“功能钩子”（feature hook），由 `AdvancedProtectionManager` 中的稳定功能标识符（feature id）键控：

```java
// AdvancedProtectionManager.java
public static final int FEATURE_ID_DISALLOW_CELLULAR_2G = 0;
public static final int FEATURE_ID_DISALLOW_INSTALL_UNKNOWN_SOURCES = 1;
public static final int FEATURE_ID_DISALLOW_USB = 2;
public static final int FEATURE_ID_DISALLOW_WEP = 3;
public static final int FEATURE_ID_ENABLE_MTE = 4;
public static final int FEATURE_ID_DISALLOW_INSECURE_WIFI_AUTOJOIN = 5;
public static final int FEATURE_ID_RESTRICT_NON_TOOL_A11Y_SERVICES = 6;
```

连接到设备策略的桥梁将本章联系在一起。例如，`MemoryTaggingExtensionHook` 调用的是 `setMtePolicy` 的*系统*重载，而不是公共的 `ComponentName` 重载：

```java
// services/core/java/com/android/server/security/advancedprotection/features/
//   MemoryTaggingExtensionHook.java
mDevicePolicyManager.setMtePolicy(ADVANCED_PROTECTION_SYSTEM_ENTITY, mtePolicy);
```

该重载（`DevicePolicyManager.setMtePolicy(String systemEntity, int policy)`）调用 `IDevicePolicyManager.setMtePolicyBySystem(systemEntity, policy)`，设备策略管理器服务（DPMS）将该值记录在针对 `createSystemEnforcingAdmin(ADVANCED_PROTECTION_SYSTEM_ENTITY)` 身份（即第 61.2.10 节的 `system:` 权限）下。因为 AAPM 的 MTE 偏好以另一个管理员的值的形式进入引擎，所以它能够与任何设备策略控制器（DPC）的 MTE 策略共存，遵循正常的解析规则，而不是与之冲突。

四个具体的钩子（每个都 `extends AdvancedProtectionHook`）在 Android 17 树中提供：`MemoryTaggingExtensionHook`、`DisallowInstallUnknownSourcesAdvancedProtectionHook`、`DisallowCellular2GAdvancedProtectionHook` 和 `UsbDataAdvancedProtectionHook`。其中三个通过设备策略管理器服务（DPMS）以 `system:` 管理员身份路由，但通过两个不同的设备策略管理器（DPM）调用。MTE 使用如上所示的 `setMtePolicy(ADVANCED_PROTECTION_SYSTEM_ENTITY, ...)`；而禁止安装未知来源和 2G 钩子则将系统实体的*全局*用户限制（user restriction）固定下来，例如：

```java
// DisallowInstallUnknownSourcesAdvancedProtectionHook.java
mDevicePolicyManager.addUserRestrictionGlobally(ADVANCED_PROTECTION_SYSTEM_ENTITY,
        UserManager.DISALLOW_INSTALL_UNKNOWN_SOURCES_GLOBALLY);
// DisallowCellular2GAdvancedProtectionHook.java -> ...DISALLOW_CELLULAR_2G
```

`addUserRestrictionGlobally(systemEntity, ...)` 仍然落在设备策略管理器服务（DPMS）中（它针对同一个系统 `EnforcingAdmin` 记录该限制），因此该用户限制与任何设备策略控制器（DPC）的值一起放置在策略引擎中，而不是直接写入 `UserManager`。USB 钩子则是一个特例：它**不**设置用户限制。启用时，它通过 `setUsbDataSignalIfPossible(...)` 切换 USB *数据信号*，受锁屏状态门控（仅在设备锁定时禁用数据线，并在解锁时重新启用，通过 `IUsbManagerInternal.enableUsbDataSignal` 实现）。不存在 `DISALLOW_USB` 的 `UserManager` 常量；`FEATURE_ID_DISALLOW_USB` 仅仅是该钩子的功能标识符。

```mermaid
graph LR
    subgraph "AdvancedProtectionService"
        TOGGLE["AAPM toggle<br/>(Settings)"]
        MTE_HOOK["MemoryTaggingExtensionHook"]
        UIS_HOOK["DisallowInstallUnknownSources<br/>AdvancedProtectionHook"]
        G2_HOOK["DisallowCellular2G<br/>AdvancedProtectionHook"]
        USB_HOOK["UsbDataAdvancedProtectionHook"]
    end

    TOGGLE --> MTE_HOOK
    TOGGLE --> UIS_HOOK
    TOGGLE --> G2_HOOK
    TOGGLE --> USB_HOOK

    MTE_HOOK -- "setMtePolicy (system:)" --> DPMS["DevicePolicyManagerService<br/>(system EnforcingAdmin)"]
    UIS_HOOK -- "addUserRestrictionGlobally<br/>(system:, DISALLOW_INSTALL_UNKNOWN_SOURCES_GLOBALLY)" --> DPMS
    G2_HOOK -- "addUserRestrictionGlobally<br/>(system:, DISALLOW_CELLULAR_2G)" --> DPMS
    USB_HOOK -- "enableUsbDataSignal<br/>(keyguard-gated)" --> USB["IUsbManagerInternal<br/>USB data signaling"]

    DPMS --> ENGINE["DevicePolicyEngine<br/>(MostRestrictive resolve)"]
```

一个微妙但重要的规则：设备策略控制器（DPC）不能悄悄地撤销 AAPM。因为用户选择了高级保护，这些功能中的几个将使用系统管理员固定的限制值进行解析，因此企业管理员的“允许”无法放松用户明确启用的保护。

### 61.8.29 多用户受管设备预配置（Multi-User Managed Device Provisioning）

无头系统用户模式（第 61.1.10 节）需要一个不假定设备所有者（Device Owner）以面向用户身份运行的预配置流程。Android 17 针对这种情况实现了**多用户受管设备**预配置路径。`DevicePolicyManager` 中新的客户端接口如下：

```java
// frameworks/base/core/java/android/app/admin/DevicePolicyManager.java
public static final String ACTION_PROVISION_MULTIUSER_MANAGED_DEVICE =
        "android.app.admin.action.PROVISION_MULTIUSER_MANAGED_DEVICE";
public static final String ACTION_PROVISION_MULTIUSER_MANAGED_USER =
        "android.app.admin.action.PROVISION_MULTIUSER_MANAGED_USER";

// New provisioning result code
public static final int RESULT_MULTIUSER_MANAGED_DEVICE_PROVISIONED = 124;

// Kicks off the provisioning state machine (system API)
public void startMultiuserManagedDeviceProvisioning();
```

支持该流程的参数对象是 `frameworks/base/core/java/android/app/admin/` 中的 `Multiuser*ProvisioningParams` 系列（`MultiuserManagedDeviceProvisioningParams.java`、`MultiuserManagedUserProvisioningParams.java` 及其 `*Transport.aidl` 可序列化形式），完成状态通过 `MultiuserDeviceProvisioningCompletion.java` 报告。旧的 `MultiUserDeviceProvisioningParams` 正在被弃用，转而使用这些新参数。

从概念上讲，这将“预配置设备”与“在该设备上预配置受管用户”分离开来：设备所有者（Device Owner）针对无头系统用户建立，然后受管用户使用其自己的所有者状态进行预配置。这是对 `DeviceAdminInfo` 中 `HEADLESS_DEVICE_OWNER_MODE_SINGLE_USER` 和 `HEADLESS_DEVICE_OWNER_MODE_AFFILIATED` 的预配置对应部分。

### 61.8.30 策略模式版本控制与迁移（Policy Schema Versioning and Migration）

由于策略引擎将已解析的状态持久化到磁盘（第 61.2.13 节），磁盘上的模式是有版本号的，以便 OTA（空中升级）能够将旧的 XML 向前迁移。设备策略管理器服务（DPMS）固定了当前模式版本：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   DevicePolicyManagerService.java
static final int DPMS_VERSION = 6;
// ... during boot:
upgrader.upgradePolicy(DPMS_VERSION);
```

`PolicyVersionUpgrader.upgradePolicy(int)` 从持久化版本到 `DPMS_VERSION` 遍历一系列 `if (currentVersion == N)` 步骤，重写策略并在每一步递增存储的版本（例如，版本 5 到 6 的步骤翻转了一个布尔策略的默认值，因此加载版本 5 文件时会先以旧默认值初始化该字段，然后再以版本 6 重新持久化）。一个单独的 `PolicyMigrator.migrateV1PoliciesToDevicePolicyEngineLocked()` 处理从引擎前（Android 13 及更早）策略——允许的输入法、已禁用的账户管理等——到 `DevicePolicyEngine` 表示的一次性迁移。两者都在启动期间在设备策略管理器服务（DPMS）锁内运行，这就是为什么在重大升级后的首次启动会在管理 API 完全可用之前执行少量策略簿记工作的原因。

### 61.8.31 企业 RCS 归档（Enterprise RCS Archival）

Android 17 的一个较小补充是企业控制哪个应用接收归档的富通信服务（RCS）消息。`RcsArchivalAppTracker` 跟踪每个用户唯一获得授权的归档包：

```java
// frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
//   RcsArchivalAppTracker.java
// "Tracks the enterprise RCS archival application."
// KEY_ARCHIVAL_PACKAGE = "messages_archival"
// Mapping: userId -> currently granted archival package name
```

它的存在是为了使在受管设备上，消息归档能力可以委托给一个指定的应用（用于合规性保留），并在该应用更改时干净地撤销，而不是自由授予。
## 61.9 试试看

本节提供动手练习，帮助您使用 AOSP 源码和 Android 开发工具探索设备策略框架（Device Policy framework）。

### 61.9.1 练习 1：检查 DPMS 源码

检查设备策略管理器服务（Device Policy Manager Service）的规模：

```bash
# Count lines in the main service file
wc -l frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java
# Expected: ~24,000 lines on the Android 17 tree

# Count all Java files in the devicepolicy package
find frameworks/base/services/devicepolicy/ -name "*.java" | wc -l

# List all policy definition constants
grep -n "static PolicyDefinition" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/PolicyDefinition.java

# Count the MANAGE_DEVICE_POLICY_* permissions imported by DPMS
grep "MANAGE_DEVICE_POLICY_" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java \
    | wc -l
```

### 61.9.2 练习 2：探索 DPM 客户端 API

```bash
# Count public API methods in DevicePolicyManager
grep -c "public.*(" \
    frameworks/base/core/java/android/app/admin/DevicePolicyManager.java

# List all delegation scopes
grep "DELEGATION_" \
    frameworks/base/core/java/android/app/admin/DevicePolicyManager.java \
    | grep "public static final"

# Find all PASSWORD_COMPLEXITY constants
grep "PASSWORD_COMPLEXITY_" \
    frameworks/base/core/java/android/app/admin/DevicePolicyManager.java

# List all provisioning-related actions
grep "ACTION_PROVISION" \
    frameworks/base/core/java/android/app/admin/DevicePolicyManager.java
```

### 61.9.3 练习 3：构建最小化设备管理应用

创建一个最小化设备管理应用，以理解管理组件生命周期。

**步骤 1：创建管理接收器**

```java
// MyDeviceAdminReceiver.java
package com.example.myadmin;

import android.app.admin.DeviceAdminReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.UserHandle;
import android.util.Log;

public class MyDeviceAdminReceiver extends DeviceAdminReceiver {
    private static final String TAG = "MyDeviceAdmin";

    @Override
    public void onEnabled(Context context, Intent intent) {
        Log.i(TAG, "Device admin enabled");
    }

    @Override
    public void onDisabled(Context context, Intent intent) {
        Log.i(TAG, "Device admin disabled");
    }

    @Override
    public void onPasswordChanged(Context context, Intent intent,
            UserHandle user) {
        Log.i(TAG, "Password changed for user: " + user);
    }

    @Override
    public void onPasswordFailed(Context context, Intent intent,
            UserHandle user) {
        Log.i(TAG, "Password failed for user: " + user);
    }

    @Override
    public void onPasswordSucceeded(Context context, Intent intent,
            UserHandle user) {
        Log.i(TAG, "Password succeeded for user: " + user);
    }
}
```

**步骤 2：创建管理策略 XML**

```xml
<!-- res/xml/device_admin.xml -->
<device-admin xmlns:android="http://schemas.android.com/apk/res/android">
    <uses-policies>
        <limit-password />
        <watch-login />
        <force-lock />
        <wipe-data />
        <disable-camera />
    </uses-policies>
</device-admin>
```

**步骤 3：在清单文件中声明**

```xml
<receiver
    android:name=".MyDeviceAdminReceiver"
    android:exported="true"
    android:permission="android.permission.BIND_DEVICE_ADMIN">
    <meta-data
        android:name="android.app.device_admin"
        android:resource="@xml/device_admin" />
    <intent-filter>
        <action android:name="android.app.action.DEVICE_ADMIN_ENABLED" />
    </intent-filter>
</receiver>
```

**步骤 4：创建管理活动**

```java
// AdminActivity.java
package com.example.myadmin;

import android.app.Activity;
import android.app.admin.DevicePolicyManager;
import android.content.ComponentName;
import android.content.Context;
import android.os.Bundle;
import android.util.Log;

public class AdminActivity extends Activity {
    private static final String TAG = "MyDeviceAdmin";
    private DevicePolicyManager mDPM;
    private ComponentName mAdminComponent;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        mDPM = (DevicePolicyManager)
            getSystemService(Context.DEVICE_POLICY_SERVICE);
        mAdminComponent = new ComponentName(this,
            MyDeviceAdminReceiver.class);

        if (mDPM.isAdminActive(mAdminComponent)) {
            Log.i(TAG, "Admin is active");
            logPolicyState();
        } else {
            Log.i(TAG, "Admin is NOT active");
        }
    }

    private void logPolicyState() {
        Log.i(TAG, "Password sufficient: "
            + mDPM.isActivePasswordSufficient());
        Log.i(TAG, "Encryption status: "
            + mDPM.getStorageEncryptionStatus());
        Log.i(TAG, "Camera disabled: "
            + mDPM.getCameraDisabled(mAdminComponent));
    }
}
```

### 61.9.4 练习 4：设置测试设备所有者

使用 ADB 在模拟器上探索设备所有者功能：

```bash
# Start a fresh emulator (factory reset state)
emulator -avd Pixel_8_API_35 -wipe-data

# After initial setup, set a device owner
# (must be done before the user completes setup)
adb shell dpm set-device-owner com.example.myadmin/.MyDeviceAdminReceiver

# Verify the device owner is set
adb shell dumpsys device_policy

# Examine the device policy XML
adb shell cat /data/system/device_owner_2.xml

# Inspect per-user policy data
adb shell cat /data/system/users/0/device_policies.xml
```

### 61.9.5 练习 5：创建并检查工作资料

```bash
# On an emulator with the DPC test app installed:

# List current users
adb shell pm list users

# Create a managed profile (using TestDPC or similar)
# After creation, list users again
adb shell pm list users
# Expected: UserInfo{10:Work profile:...}

# Inspect the work profile's policy data
adb shell cat /data/system/users/10/device_policies.xml

# List packages in the work profile
adb shell pm list packages --user 10

# Check cross-profile intent filters
adb shell dumpsys package intent-filter-verifications

# Toggle work mode
adb shell am broadcast -a android.intent.action.MANAGED_PROFILE_UNAVAILABLE \
    --user 0
```

### 61.9.6 练习 6：探索受管理配置

```bash
# Set app restrictions for a package in the work profile
adb shell content call \
    --uri content://com.android.providers.settings \
    --method GET_system \
    --arg device_provisioned

# Dump the device policy state
adb shell dumpsys device_policy | grep -A 20 "Active Admins"

# Look for app restrictions in the policy dump
adb shell dumpsys device_policy | grep -A 10 "application-restrictions"
```

### 61.9.7 练习 7：检查策略引擎解析

研究策略引擎如何解析冲突策略：

```bash
# Find all resolution mechanisms in the source
grep -r "class.*Resolution\|MostRestrictive\|TopPriority\|PackageSetUnion\|MostRecent" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/ \
    --include="*.java" -l

# List all policy definitions
grep "static.*PolicyDefinition" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/PolicyDefinition.java

# Find the policy enforcer callbacks
grep "static.*CompletableFuture" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/PolicyEnforcerCallbacks.java \
    | head -20
```

### 61.9.8 练习 8：安全与网络日志

```bash
# Enable security logging (requires device owner)
adb shell dpm set-device-owner com.example.myadmin/.MyDeviceAdminReceiver
# Then programmatically:
# dpm.setSecurityLoggingEnabled(admin, true);

# Check security log state
adb shell dumpsys device_policy | grep -A 5 "Security Log"

# Check network logging state
adb shell dumpsys device_policy | grep -A 5 "Network Log"

# Examine the SecurityLogMonitor implementation
wc -l frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/SecurityLogMonitor.java

# Examine the NetworkLogger implementation
wc -l frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/NetworkLogger.java
```

### 61.9.9 练习 9：追踪策略调用栈

追踪 `setCameraDisabled()` 从客户端 API 到实施的调用过程：

```bash
# 1. Find the client-side method
grep -n "setCameraDisabled" \
    frameworks/base/core/java/android/app/admin/DevicePolicyManager.java | head -5

# 2. Find the AIDL interface method
grep -n "setCameraDisabled" \
    frameworks/base/core/java/android/app/admin/IDevicePolicyManager.aidl

# 3. Find the server-side implementation
grep -n "setCameraDisabled" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java | head -5

# 4. Find how the policy is resolved
grep -n "CAMERA\|camera.*disable" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/PolicyDefinition.java

# 5. Find the enforcer callback
grep -n "camera\|Camera" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/PolicyEnforcerCallbacks.java | head -5

# 6. Find how CameraService checks the policy
grep -rn "DevicePolicyCache\|isCameraDisabled\|CAMERA_DISABLED" \
    frameworks/base/services/core/ --include="*.java" | head -10
```

### 61.9.10 练习 10：构建具备受管理配置的完整 DPC

创建一个演示受管理配置的 DPC：

**步骤 1：创建受管理应用的限制模式**

```xml
<!-- managed-app/res/xml/app_restrictions.xml -->
<restrictions xmlns:android="http://schemas.android.com/apk/res/android">
    <restriction
        android:key="server_url"
        android:restrictionType="string"
        android:title="Server URL"
        android:description="The server URL for syncing data"
        android:defaultValue="https://default.example.com" />
    <restriction
        android:key="auto_sync"
        android:restrictionType="bool"
        android:title="Auto Sync"
        android:description="Enable automatic data synchronization"
        android:defaultValue="true" />
    <restriction
        android:key="sync_interval_minutes"
        android:restrictionType="integer"
        android:title="Sync Interval"
        android:description="Minutes between automatic syncs"
        android:defaultValue="30" />
    <restriction
        android:key="allowed_file_types"
        android:restrictionType="multi-select"
        android:title="Allowed File Types"
        android:entries="@array/file_types"
        android:entryValues="@array/file_type_values" />
</restrictions>
```

**步骤 2：创建推送配置的 DPC**

```java
// DPC: pushing restrictions to a managed app
public void configureApp(ComponentName admin) {
    DevicePolicyManager dpm = getSystemService(DevicePolicyManager.class);

    Bundle restrictions = new Bundle();
    restrictions.putString("server_url", "https://corp.example.com");
    restrictions.putBoolean("auto_sync", true);
    restrictions.putInt("sync_interval_minutes", 15);
    restrictions.putStringArray("allowed_file_types",
        new String[]{"pdf", "docx", "xlsx"});

    dpm.setApplicationRestrictions(admin,
        "com.example.managedapp", restrictions);
}
```

**步骤 3：受管理应用读取限制**

```java
// Managed app: reading restrictions
public void loadConfig() {
    RestrictionsManager rm = getSystemService(RestrictionsManager.class);
    Bundle restrictions = rm.getApplicationRestrictions();

    String serverUrl = restrictions.getString("server_url",
        "https://default.example.com");
    boolean autoSync = restrictions.getBoolean("auto_sync", true);
    int syncInterval = restrictions.getInt("sync_interval_minutes", 30);

    Log.i(TAG, "Server: " + serverUrl);
    Log.i(TAG, "Auto sync: " + autoSync);
    Log.i(TAG, "Interval: " + syncInterval + " min");
}

// Register for restriction changes
private void registerForChanges() {
    IntentFilter filter = new IntentFilter(
        Intent.ACTION_APPLICATION_RESTRICTIONS_CHANGED);
    registerReceiver(new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            loadConfig(); // Reload restrictions
        }
    }, filter);
}
```

### 61.9.11 练习 11：探索所有权转移 API

设备和资料所有权可以在 DPC 应用之间转移：

```java
// DevicePolicyManager API
public void transferOwnership(ComponentName admin,
    ComponentName target, PersistableBundle bundle) { ... }
```

```bash
# Find the transfer ownership implementation
grep -n "transferOwnership" \
    frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java \
    | head -5

# Find the transfer metadata manager
cat frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/TransferOwnershipMetadataManager.java \
    | head -30
```

`TransferOwnershipMetadataManager` 在转移过程中追踪管理类型：

```java
// TransferOwnershipMetadataManager.java
static final String ADMIN_TYPE_DEVICE_OWNER = "device-owner";
static final String ADMIN_TYPE_PROFILE_OWNER = "profile-owner";
```

### 61.9.12 练习 12：ADB 设备策略命令

DPMS 提供 shell 命令接口：

```bash
# List all available dpm commands
adb shell dpm help

# Key commands:
adb shell dpm set-device-owner <component>
adb shell dpm set-profile-owner <component>
adb shell dpm remove-active-admin <component>
adb shell dpm set-active-admin <component>

# DevicePolicyManagerService also supports dumpsys
adb shell dumpsys device_policy

# Key sections in dumpsys output:
# - Device Owner
# - Profile Owner (per user)
# - Active Admins (per user)
# - Policy states
# - Affiliation IDs
# - Security/Network logging status
```

shell 命令处理程序实现于：

```
frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/
    DevicePolicyManagerServiceShellCommand.java
```

### 61.9.13 练习 13：跨资料通信

测试跨资料 Intent 解析：

```bash
# Verify the work profile exists
adb shell pm list users

# Check current cross-profile intent filters
adb shell dumpsys device_policy | grep -A 30 "cross-profile"

# Test intent resolution across profiles
# From personal profile, try to open a web URL
adb shell am start -a android.intent.action.VIEW \
    -d "https://example.com" --user 0

# Check if it resolves in the work profile
adb shell dumpsys activity activities | grep -B 2 -A 5 "example.com"
```

通过编程方式配置跨资料 Intent 过滤器：

```java
// In the DPC, add a cross-profile filter for web browsing
DevicePolicyManager dpm = getSystemService(DevicePolicyManager.class);
ComponentName admin = new ComponentName(this,
    MyDeviceAdminReceiver.class);

IntentFilter filter = new IntentFilter();
filter.addAction(Intent.ACTION_VIEW);
filter.addCategory(Intent.CATEGORY_BROWSABLE);
filter.addDataScheme("https");

// Allow personal apps to open links in work browser
dpm.addCrossProfileIntentFilter(admin, filter,
    DevicePolicyManager.FLAG_PARENT_CAN_ACCESS_MANAGED);

// Allow work apps to open links in personal browser
dpm.addCrossProfileIntentFilter(admin, filter,
    DevicePolicyManager.FLAG_MANAGED_CAN_ACCESS_PARENT);
```

### 61.9.14 练习 14：实现密码复杂度强制

```java
// DPC: enforcing password complexity
public void enforcePasswordPolicy(ComponentName admin) {
    DevicePolicyManager dpm = getSystemService(DevicePolicyManager.class);

    // Modern approach: use password complexity
    // (requires targetSdk >= 31)
    dpm.setRequiredPasswordComplexity(PASSWORD_COMPLEXITY_HIGH);

    // Check if current password meets requirements
    boolean sufficient = dpm.isActivePasswordSufficient();
    Log.i(TAG, "Password sufficient: " + sufficient);

    if (!sufficient) {
        // Launch password change screen
        Intent intent = new Intent(
            DevicePolicyManager.ACTION_SET_NEW_PASSWORD);
        intent.putExtra(DevicePolicyManager.EXTRA_PASSWORD_COMPLEXITY,
            PASSWORD_COMPLEXITY_HIGH);
        startActivity(intent);
    }

    // Set maximum failed password attempts before wipe
    dpm.setMaximumFailedPasswordsForWipe(admin, 10);

    // Set maximum idle time before lock (5 minutes)
    dpm.setMaximumTimeToLock(admin, 5 * 60 * 1000);
}
```

### 61.9.15 练习 15：设备证明验证

```java
// DPC: generate an attested key pair
public void performDeviceAttestation(ComponentName admin) {
    DevicePolicyManager dpm = getSystemService(DevicePolicyManager.class);

    try {
        KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                "attestation-key",
                KeyProperties.PURPOSE_SIGN | KeyProperties.PURPOSE_VERIFY)
            .setDigests(KeyProperties.DIGEST_SHA256)
            .setAttestationChallenge(
                generateServerChallenge()) // nonce from server
            .build();

        AttestedKeyPair keyPair = dpm.generateKeyPair(admin, "EC", spec,
            DevicePolicyManager.ID_TYPE_SERIAL
                | DevicePolicyManager.ID_TYPE_IMEI);

        if (keyPair != null) {
            List<Certificate> chain = keyPair.getAttestationRecord();
            Log.i(TAG, "Attestation chain length: " + chain.size());

            // Send chain to server for verification
            sendAttestationToServer(chain);
        }
    } catch (Exception e) {
        Log.e(TAG, "Attestation failed", e);
    }
}

private byte[] generateServerChallenge() {
    // In production, this comes from the EMM server
    byte[] challenge = new byte[32];
    new java.security.SecureRandom().nextBytes(challenge);
    return challenge;
}
```

### 61.9.16 练习 16：具备受管理配置的工作资料端到端流程

本练习将资料创建、应用安装和受管理配置整合到一个完整流程中：

```java
// Step 1: Create work profile
public void setupWorkProfile() {
    DevicePolicyManager dpm = getSystemService(DevicePolicyManager.class);

    ManagedProfileProvisioningParams params =
        new ManagedProfileProvisioningParams.Builder(
            new ComponentName("com.example.dpc",
                "com.example.dpc.MyDeviceAdminReceiver"),
            "Corporate IT")
        .setProfileName("Work")
        .setOrganizationOwnedProvisioning(false) // BYOD mode
        .build();

    try {
        UserHandle workProfile =
            dpm.createAndProvisionManagedProfile(params);
        Log.i(TAG, "Work profile created: " + workProfile);
        configureWorkProfile(workProfile);
    } catch (ProvisioningException e) {
        Log.e(TAG, "Provisioning failed", e);
    }
}

// Step 2: Configure the work profile
private void configureWorkProfile(UserHandle workProfile) {
    DevicePolicyManager dpm = getSystemService(DevicePolicyManager.class);
    ComponentName admin = new ComponentName("com.example.dpc",
        "com.example.dpc.MyDeviceAdminReceiver");

    // Set password policy for work profile
    dpm.setRequiredPasswordComplexity(PASSWORD_COMPLEXITY_MEDIUM);

    // Configure cross-profile contacts
    // (allow personal phone app to see work contacts)
    // dpm.setCrossProfileContactsSearchDisabled(admin, false);

    // Push managed configuration to work email app
    Bundle emailConfig = new Bundle();
    emailConfig.putString("server", "mail.corp.example.com");
    emailConfig.putInt("port", 993);
    emailConfig.putBoolean("use_ssl", true);
    dpm.setApplicationRestrictions(admin,
        "com.example.workmail", emailConfig);

    // Set organization name
    dpm.setOrganizationName(admin, "Example Corp");
}
```

### 61.9.17 关键源文件参考

为便于进一步探索，以下是关键源文件：

| 文件 | 用途 |
|------|------|
| `frameworks/base/core/java/android/app/admin/DevicePolicyManager.java` | 客户端 API（18,700+ 行） |
| `frameworks/base/core/java/android/app/admin/DeviceAdminReceiver.java` | 管理回调接口 |
| `frameworks/base/core/java/android/app/admin/DeviceAdminInfo.java` | 管理元数据解析 |
| `frameworks/base/core/java/android/app/admin/IDevicePolicyManager.aidl` | Binder 接口 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java` | 服务实现（25,000+ 行） |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyEngine.java` | 多管理员策略解析 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/PolicyDefinition.java` | 策略定义与解析机制 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/ActiveAdmin.java` | 每个管理员的策略状态 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/Owners.java` | DO/PO 追踪 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyData.java` | 每个用户的策略数据 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/EnforcingAdmin.java` | 策略引擎中的管理员身份 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/SecurityLogMonitor.java` | 安全事件日志 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/NetworkLogger.java` | 网络事件日志 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/CertificateMonitor.java` | CA 证书监控 |
| `frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/PersonalAppsSuspensionHelper.java` | COPE 个人应用暂停 |
| `frameworks/base/core/java/android/app/admin/ManagedProfileProvisioningParams.java` | 工作资料预配参数 |
| `frameworks/base/core/java/android/app/admin/FullyManagedDeviceProvisioningParams.java` | 完全管理设备预配参数 |
| `frameworks/base/core/java/android/content/pm/CrossProfileApps.java` | 跨资料交互 API |
| `frameworks/base/core/java/android/app/admin/FactoryResetProtectionPolicy.java` | FRP 配置 |
## 总结

Android Enterprise 框架是 AOSP 中最复杂的子系统之一，仅核心服务与客户端 API 就横跨超过 40,000 行代码。以下是关键架构洞察：

1. **管理模式**（「完全托管（Fully Managed）」、「工作资料/BYOD（Work Profile/BYOD）」、「企业自有设备（COPE）」）提供了从完全 IT 控制到最大用户隐私的广泛选择。管理模式在预配时确定，从根本上决定了哪些策略可以实施。

2. **DevicePolicyManagerService** 是核心策略代理。它约有 24,000 行代码，是 AOSP 中规模最大的系统服务之一。该服务验证调用者权限，委派给策略引擎进行决策，将带版本号的状态持久化至 XML（在 Android 17 中 `DPMS_VERSION = 6`），并通知各子系统策略变更。

3. **DevicePolicyEngine**（于 Android 14 引入）带来了正式的多管理员策略决议。Android 17 提供了七种决议策略——`MostRestrictive`、`TopPriority`、`MostRecent`、`LeastRecent`、`PackageSetUnion`、`ListUnion` 和 `FlagUnion`——以及四类管理员权限类型（`enterprise`、`device_admin`、`role:` 和新引入的 `system:`）。这使得 DPC 管理员、基于角色的管理员、旧版设备管理员以及可信系统服务（如高级保护模式）能够在同一策略上共存。

4. **工作资料**利用了 Android 的多用户基础设施，为工作数据创建一个加密隔离的容器。通过意图过滤器、提供方访问策略以及 `CrossProfileApps` API，跨资料通信受到严格管控。

5. **安全基础设施**包括安全日志记录（通过 logd 的事件）、网络日志记录（通过 netd 的 DNS 和 TCP 事件）、硬件支持的设备认证、证书管理以及合规性检查——所有这些旨在为企业提供关于设备状态的可验证保证。

6. **权限模型**已从要求特定的管理员 `ComponentName` 演变为细粒度的 `MANAGE_DEVICE_POLICY_*` 权限，使非 DPC 应用能够通过角色和委托参与设备管理。