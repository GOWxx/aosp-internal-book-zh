# 第31章：多用户与用户配置文件（Multi-User and Profiles）

Android 是一个多用户（multi-user）操作系统。从设备启动那一刻起，一个用户身份（user 0，即系统用户）便处于活跃状态，整个框架的设计都是在用户边界上隔离数据、进程和权限。这种多用户能力不仅驱动了「设置」中的「用户」界面，还支持工作配置文件（work profiles）、隐私空间（private spaces）、访客账户（guest accounts）、受限配置文件（restricted profiles）以及克隆配置文件（clone profiles）。

本章通过真实的 AOSP 源码，从 `system_server` 中的 `UserManagerService` 入手，逐步剖析多用户架构，涵盖用户类型定义、生命周期管理、存储布局、配置文件隔离以及用户切换机制。

---
## 31.1 多用户架构

### 31.1.1 设计基础

Android 的多用户模型建立在 Linux 基于 UID（用户标识符）的进程隔离之上：

| 概念 | Linux 基础 | Android 扩展 |
|---|---|---|
| 用户隔离 | UID 范围 | 每个 Android 用户获得 100,000 的 UID 范围 |
| 进程分离 | 进程命名空间 | 每个应用以 `uid = userId * 100000 + appId` 运行 |
| 文件隔离 | 文件所有权 | 各用户数据目录位于 `/data/user/<userId>/` |
| 存储加密 | dm-crypt | 每用户 CE/DE（凭据/设备加密）存储 |

对于用户 ID 为 0 和 10 的设备，appId 为 10045 的应用运行方式如下：

- 用户 0：UID 10045
- 用户 10：UID 1010045

该计算方式编码在 `UserHandle` 中：
```java
public static final int PER_USER_RANGE = 100000;

public static int getUid(int userId, int appId) {
    return userId * PER_USER_RANGE + (appId % PER_USER_RANGE);
}
```

### 31.1.2 核心类

```mermaid
classDiagram
    class UserManagerService {
        -mUsers : SparseArray~UserData~
        -mUserTypes : ArrayMap~String, UserTypeDetails~
        -mUsersLock : Object
        -mPackagesLock : Object
        -mUserDataPreparer : UserDataPreparer
        -mSystemPackageInstaller : UserSystemPackageInstaller
        -mUserVisibilityMediator : UserVisibilityMediator
        +createUserInternalUnchecked()
        +removeUser()
        +getUserInfo()
        +getUsers()
        +isUserRunning()
        +isUserVisible()
    }
    class UserData {
        +info : UserInfo
        +account : String
        +userProperties : UserProperties
        +startRealtime : long
        +unlockRealtime : long
    }
    class UserInfo {
        +id : int
        +name : String
        +userType : String
        +flags : int
        +serialNumber : int
        +profileGroupId : int
        +creationTime : long
    }
    class UserTypeDetails {
        -mName : String
        -mBaseType : int
        -mMaxAllowed : int
        -mMaxAllowedPerParent : int
        -mDefaultRestrictions : Bundle
        -mDefaultUserProperties : UserProperties
    }
    class UserTypeFactory {
        +getUserTypes()$ ArrayMap
    }
    class UserDataPreparer {
        +prepareUserData()
        +destroyUserData()
    }
    class UserVisibilityMediator {
        +isUserVisible()
        +getVisibleUsers()
    }

    UserManagerService --> "*" UserData
    UserManagerService --> UserTypeFactory
    UserManagerService --> UserDataPreparer
    UserManagerService --> UserVisibilityMediator
    UserData --> UserInfo
    UserData --> UserProperties
    UserTypeFactory --> "*" UserTypeDetails
```

**源文件位置：**

| 类 | 路径 |
|---|---|
| `UserManagerService` | `frameworks/base/services/core/java/com/android/server/pm/UserManagerService.java` |
| `UserTypeFactory` | `frameworks/base/services/core/java/com/android/server/pm/UserTypeFactory.java` |
| `UserTypeDetails` | `frameworks/base/services/core/java/com/android/server/pm/UserTypeDetails.java` |
| `UserDataPreparer` | `frameworks/base/services/core/java/com/android/server/pm/UserDataPreparer.java` |
| `UserVisibilityMediator` | `frameworks/base/services/core/java/com/android/server/pm/UserVisibilityMediator.java` |
| `UserSystemPackageInstaller` | `frameworks/base/services/core/java/com/android/server/pm/UserSystemPackageInstaller.java` |

### 31.1.3 UserManagerService 初始化

`UserManagerService` 是所有用户操作的中央权威。它实现了 `IUserManager.Stub`，并在多个锁下维护关键状态：

```java
// From UserManagerService.java
public class UserManagerService extends IUserManager.Stub {

    // Lock ordering: mPackagesLock first, then mUsersLock
    private final Object mPackagesLock;
    private final Object mUsersLock = LockGuard.installNewLock(LockGuard.INDEX_USER);
    private final Object mRestrictionsLock = NamedLock.create("mRestrictionsLock");
    private final Object mAppRestrictionsLock = NamedLock.create("mAppRestrictionsLock");

    @GuardedBy("mUsersLock")
    private final SparseArray<UserData> mUsers;

    private final ArrayMap<String, UserTypeDetails> mUserTypes;
}
```

锁的排序约定在类中记录如下：

```
Method naming convention:
- Methods suffixed with "LAr" should be called within the `mAppRestrictionsLock` lock.
- Methods suffixed with "LP" should be called within the `mPackagesLock` lock.
- Methods suffixed with "LR" should be called within the `mRestrictionsLock` lock.
- Methods suffixed with "LU" should be called within the `mUsersLock` lock.
```

### 31.1.4 持久化存储

用户元数据存储在磁盘的 `/data/system/users/` 目录下：

```
/data/system/users/
    userlist.xml          # List of all users and next serial number
    user.list             # Performance-optimized user list
    0/                    # System user (user 0)
        0.xml             # UserInfo for user 0
        photo.png         # User avatar
        res_*.xml         # User restrictions
    10/                   # Secondary user (user 10)
        10.xml
    11/                   # Work profile (user 11)
        11.xml
```

`userlist.xml` 的格式：

```xml
<users nextSerialNumber="15" version="11">
    <user id="0" />
    <user id="10" />
    <user id="11" />
</users>
```

每个用户的 XML 文件（`<id>.xml`）包含：

```xml
<user
    id="10"
    serialNumber="12"
    flags="0x00000810"
    type="android.os.usertype.full.SECONDARY"
    created="1700000000000"
    lastLoggedIn="1700100000000"
    lastEnteredForeground="1700100000000"
    lastLoggedInFingerprint="google/pixel/..." >
    <name>John</name>
    <restrictions />
    <userProperties />
</user>
```

文件属性直接对应 `UserManagerService` 的常量：

```java
// From UserManagerService.java
private static final String ATTR_FLAGS = "flags";
private static final String ATTR_TYPE = "type";
private static final String ATTR_ID = "id";
private static final String ATTR_CREATION_TIME = "created";
private static final String ATTR_LAST_LOGGED_IN_TIME = "lastLoggedIn";
private static final String ATTR_LAST_ENTERED_FOREGROUND_TIME = "lastEnteredForeground";
private static final String ATTR_SERIAL_NO = "serialNumber";
private static final String ATTR_NEXT_SERIAL_NO = "nextSerialNumber";
private static final String ATTR_PROFILE_GROUP_ID = "profileGroupId";
private static final String ATTR_RESTRICTED_PROFILE_PARENT_ID = "restrictedProfileParentId";
```

### 31.1.5 用户 ID 分配

用户 ID 从 `MIN_USER_ID`（10）开始顺序分配：

```java
// From UserManagerService.java
@VisibleForTesting
static final int MIN_USER_ID = UserHandle.MIN_SECONDARY_USER_ID;  // 10

@VisibleForTesting
static final int MAX_USER_ID = UserHandle.MAX_SECONDARY_USER_ID;  // Integer.MAX_VALUE / 100000
```

用户 0 始终是系统用户。ID 1-9 保留。新创建的用户获得下一个可用 ID。序列号单调递增，即使在删除用户后也从不重用，以维护数据溯源：

```java
// Serial numbers are separate from user IDs:
// UserID = 10 might have serialNumber = 12
// If user 10 is deleted, a new user might get ID 10 but serial 15
```

系统会跟踪最近删除的用户 ID，以防止过早重用：

```java
@VisibleForTesting
static final int MAX_RECENTLY_REMOVED_IDS_SIZE = 100;
```

### 31.1.6 用户限制

用户限制从多个来源分层而来：

```mermaid
graph TB
    subgraph "Restriction Sources"
        BASE["Base User Restrictions<br/>UserManager.setUserRestriction"]
        DPL["Device Policy Local<br/>per-user DPM restrictions"]
        DPG["Device Policy Global<br/>device-wide DPM restrictions"]
    end

    BASE --> MERGE["Merge Logic<br/>in updateUserRestrictionsInternalLR"]
    DPL --> MERGE
    DPG --> MERGE
    MERGE --> EFF["Effective User Restrictions<br/>mCachedEffectiveUserRestrictions"]

    EFF --> ENFORCE[Enforced by system services]
```

该服务将有效限制与基础限制分别缓存：

```java
// From UserManagerService.java
@GuardedBy("mRestrictionsLock")
private final RestrictionsSet mBaseUserRestrictions = new RestrictionsSet();

@GuardedBy("mRestrictionsLock")
private final RestrictionsSet mCachedEffectiveUserRestrictions = new RestrictionsSet();
```

重要提示：更改限制时，始终创建新的 `Bundle`，而不是修改现有 Bundle，因为基础集合和缓存集合之间可能共享 Bundle。

---
## 31.2 用户类型（User Types）

### 31.2.1 UserTypeDetails 系统

Android 采用基于类型的系统来定义用户类别。每种类型由 `UserTypeDetails` 定义，并通过 `UserTypeFactory` 注册。

**来源：** `frameworks/base/services/core/java/com/android/server/pm/UserTypeFactory.java`

```java
// From UserTypeFactory.java
public static ArrayMap<String, UserTypeDetails> getUserTypes() {
    final ArrayMap<String, UserTypeDetails.Builder> builders = getDefaultBuilders();
    // Allow OEM customization via config_user_types XML
    try (XmlResourceParser parser =
             Resources.getSystem().getXml(R.xml.config_user_types)) {
        customizeBuilders(builders, parser);
    }
    // Build all types
    final ArrayMap<String, UserTypeDetails> types = new ArrayMap<>(builders.size());
    for (int i = 0; i < builders.size(); i++) {
        types.put(builders.keyAt(i), builders.valueAt(i).createUserTypeDetails());
    }
    return types;
}
```

OEM 厂商可通过提供 `res/xml/config_user_types.xml` 来定制用户类型，覆盖默认值（最大允许数量、限制、属性等）。

### 31.2.2 AOSP 用户类型目录

工厂注册了以下默认类型：

```mermaid
graph TB
    subgraph "Full Users (Switchable)"
        SYS["USER_TYPE_FULL_SYSTEM<br/>Flags: SYSTEM, FULL, PRIMARY, ADMIN, MAIN<br/>Max: 1"]
        SEC["USER_TYPE_FULL_SECONDARY<br/>Flags: FULL<br/>Max: config-dependent"]
        GUEST["USER_TYPE_FULL_GUEST<br/>Flags: FULL, GUEST, maybe EPHEMERAL<br/>Max: 1"]
        DEMO["USER_TYPE_FULL_DEMO<br/>Flags: FULL, DEMO"]
        REST["USER_TYPE_FULL_RESTRICTED<br/>Flags: FULL, RESTRICTED"]
    end

    subgraph "Profiles (Run within parent)"
        MANAGED["USER_TYPE_PROFILE_MANAGED<br/>Work Profile<br/>Flags: PROFILE, MANAGED_PROFILE"]
        CLONE["USER_TYPE_PROFILE_CLONE<br/>App Cloning<br/>Flags: PROFILE"]
        PRIVATE["USER_TYPE_PROFILE_PRIVATE<br/>Private Space<br/>Flags: PROFILE"]
        COMMUNAL["USER_TYPE_PROFILE_COMMUNAL<br/>Communal Profile<br/>Flags: PROFILE"]
        SUPERV["USER_TYPE_PROFILE_SUPERVISING<br/>Supervised<br/>Flags: PROFILE"]
    end

    subgraph "System Types"
        HEADLESS["USER_TYPE_SYSTEM_HEADLESS<br/>Headless System User<br/>Flags: SYSTEM"]
    end

    style SYS fill:#e3f2fd
    style MANAGED fill:#e8f5e9
    style PRIVATE fill:#fce4ec
    style GUEST fill:#fff3e0
```

**来自源码的详细类型规格：**

| 类型常量 | 基础类型 | 最大值 | 需要父用户 | 关键属性 |
|---|---|---|---|---|
| `USER_TYPE_FULL_SYSTEM` | `FLAG_SYSTEM \| FLAG_FULL` | 1 | 否 | 主用户、管理员、主要用户 |
| `USER_TYPE_FULL_SECONDARY` | `FLAG_FULL` | 可配置 | 否 | 标准次要用户 |
| `USER_TYPE_FULL_GUEST` | `FLAG_FULL` | 1 | 否 | 可能为临时用户 |
| `USER_TYPE_FULL_DEMO` | `FLAG_FULL` | 3 | 否 | 演示/自助终端模式 |
| `USER_TYPE_FULL_RESTRICTED` | `FLAG_FULL` | 可配置 | 否 | 受限个人资料 |
| `USER_TYPE_PROFILE_MANAGED` | `FLAG_PROFILE` | 可配置 | 是 | 工作资料 |
| `USER_TYPE_PROFILE_CLONE` | `FLAG_PROFILE` | 1/父用户 | 是 | 应用克隆 |
| `USER_TYPE_PROFILE_PRIVATE` | `FLAG_PROFILE` | 1 | 是 | 私密空间 |
| `USER_TYPE_PROFILE_COMMUNAL` | `FLAG_PROFILE` | 1 | 否 | 共享公共空间 |
| `USER_TYPE_PROFILE_SUPERVISING` | `FLAG_PROFILE` | 1 | 否 | 受监督的用户 |
| `USER_TYPE_PROFILE_TEST` | `FLAG_PROFILE` | 4（每父用户2个） | 是 | 仅调试用途的资料 |
| `USER_TYPE_SYSTEM_HEADLESS` | `FLAG_SYSTEM` | 1 | 否 | 无头系统用户模式 |

`USER_TYPE_PROFILE_TEST` 仅在 `Build.IS_DEBUGGABLE` 构建上注册（参见 `UserTypeFactory.java` 中的 `getDefaultBuilders()`）；它借用托管资料的图标，纯粹用于仪表测试。上表反映的是 `getDefaultBuilders()` 中注册的默认构建器。

### 31.2.3 完整系统用户（Full System User）

系统用户（user 0）是特殊的。在传统（非无头）模式下：

```java
// From UserTypeFactory.java
private static UserTypeDetails.Builder getDefaultTypeFullSystem() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_FULL_SYSTEM)
            .setBaseType(FLAG_SYSTEM | FLAG_FULL)
            .setDefaultUserInfoPropertyFlags(FLAG_PRIMARY | FLAG_ADMIN | FLAG_MAIN)
            .setMaxAllowed(1)
            .setDefaultRestrictions(getDefaultSystemUserRestrictions());
}
```

它始终是用户 ID 0，始终存在，无法删除，并且是启动时第一个启动的用户。在无头系统用户模式（HSUM，用于汽车领域）下，user 0 运行但不对人类操作员可见；实际人类用户会在其之上启动。

### 31.2.4 次要用户（Secondary Users）

标准次要用户是可以切换到的完整用户：

```java
private static UserTypeDetails.Builder getDefaultTypeFullSecondary() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_FULL_SECONDARY)
            .setBaseType(FLAG_FULL)
            .setMaxAllowed(getDefaultMaxAllowedForSwitchableTypes())
            .setDefaultRestrictions(getDefaultSecondaryUserRestrictions());
}
```

`getDefaultMaxAllowedForSwitchableTypes()` 返回 `getMaxSwitchableUsers() - 1`（它将每个类型的上限与设备范围的可切换用户预算绑定）。同一个辅助函数为克隆资料和受限资料提供上限。

次要用户的默认限制：

- `DISALLOW_OUTGOING_CALLS` = true
- `DISALLOW_SMS` = true

管理员用户可以解除这些限制。

### 31.2.5 访客用户（Guest User）

访客用户专为临时设备共享而设计：

```java
private static UserTypeDetails.Builder getDefaultTypeFullGuest() {
    final boolean ephemeralGuests = Resources.getSystem()
            .getBoolean(com.android.internal.R.bool.config_guestUserEphemeral);
    final int flags = FLAG_GUEST | (ephemeralGuests ? FLAG_EPHEMERAL : 0);

    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_FULL_GUEST)
            .setBaseType(FLAG_FULL)
            .setDefaultUserInfoPropertyFlags(flags)
            .setEnabled(getMaxSwitchableUsers() > 1 ? 1 : 0)
            .setMaxAllowed(1)
            .setDefaultRestrictions(getDefaultGuestUserRestrictions());
}
```

关键访客属性：

- 一次只允许一个访客
- 可以是临时用户（退出时清除数据，由 `config_guestUserEphemeral` 控制）
- 继承次要用户的限制，并附加更多限制。`getDefaultGuestUserRestrictions()` 添加了 `DISALLOW_INSTALL_UNKNOWN_SOURCES` 和 `DISALLOW_CONFIG_CREDENTIALS`，并根据 `android.multiuser.Flags.userRestrictionConfigWifiSharedPrivate()` 标志添加 `DISALLOW_CONFIG_WIFI_SHARED` 或 `DISALLOW_CONFIG_WIFI`
- 在单用户设备上禁用（`setEnabled(getMaxSwitchableUsers() > 1 ? 1 : 0)`）

### 31.2.6 托管资料（Managed Profile，工作资料）

工作资料是使用最广泛的资料类型，由设备策略控制器（DPC）管理：

```java
private static UserTypeDetails.Builder getDefaultTypeProfileManaged() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_PROFILE_MANAGED)
            .setBaseType(FLAG_PROFILE)
            .setDefaultUserInfoPropertyFlags(FLAG_MANAGED_PROFILE)
            .setMaxAllowed(getMaxManagedProfiles())
            .setMaxAllowedPerParent(getMaxManagedProfiles())
            .setProfileParentRequired(true)
            // ... badges, labels, colors
            .setDefaultUserProperties(new UserProperties.Builder()
                    .setStartWithParent(true)
                    .setShowInLauncher(UserProperties.SHOW_IN_LAUNCHER_SEPARATE)
                    .setShowInSettings(UserProperties.SHOW_IN_SETTINGS_SEPARATE)
                    .setShowInQuietMode(UserProperties.SHOW_IN_QUIET_MODE_PAUSED)
                    .setShowInSharingSurfaces(
                            UserProperties.SHOW_IN_SHARING_SURFACES_SEPARATE)
                    .setCredentialShareableWithParent(true));
}
```

属性解释：

- `startWithParent=true`：父用户启动时，资料自动启动
- `SHOW_IN_LAUNCHER_SEPARATE`：工作应用在启动器中带有徽章显示
- `SHOW_IN_QUIET_MODE_PAUSED`：启用安静模式时，应用显示为已暂停
- `credentialShareableWithParent=true`：可与父用户共享屏幕锁定

### 31.2.7 克隆资料（Clone Profile）

克隆资料允许运行应用的第二个实例（通常是即时通讯应用）：

```java
private static UserTypeDetails.Builder getDefaultTypeProfileClone() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_PROFILE_CLONE)
            .setBaseType(FLAG_PROFILE)
            .setMaxAllowedPerParent(1)
            .setProfileParentRequired(true)
            .setDefaultUserProperties(new UserProperties.Builder()
                    .setStartWithParent(true)
                    .setShowInLauncher(UserProperties.SHOW_IN_LAUNCHER_WITH_PARENT)
                    .setShowInSettings(UserProperties.SHOW_IN_SETTINGS_WITH_PARENT)
                    .setInheritDevicePolicy(
                            UserProperties.INHERIT_DEVICE_POLICY_FROM_PARENT)
                    .setUseParentsContacts(true)
                    .setMediaSharedWithParent(true)
                    .setCredentialShareableWithParent(true)
                    .setDeleteAppWithParent(true));
}
```

值得注意的克隆特定属性：

- `SHOW_IN_LAUNCHER_WITH_PARENT`：与父用户应用一起显示（不在单独标签页中）
- `useParentsContacts=true`：使用父用户的通讯录数据库
- `mediaSharedWithParent=true`：与父用户共享媒体存储
- `deleteAppWithParent=true`：当父用户删除克隆应用时，克隆应用也被删除

### 31.2.8 受限资料（Restricted Profiles）

受限资料（主要用于平板电脑）在父用户的共享数据集上运行，但访问受限：

```java
private static UserTypeDetails.Builder getDefaultTypeFullRestricted() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_FULL_RESTRICTED)
            .setBaseType(FLAG_FULL)
            .setDefaultUserInfoPropertyFlags(FLAG_RESTRICTED)
            .setMaxAllowed(getDefaultMaxAllowedForSwitchableTypes())
            .setProfileParentRequired(false) // a "parent", but not a profile parent
            .setDefaultRestrictions(null);
}
```

与资料不同，受限用户是完整用户（可单独切换），但它们有一个“受限资料父用户”，用于控制它们可以访问哪些应用和内容。

### 31.2.9 用户类型属性（UserProperties）

`UserProperties` 封装了每种用户类型的显示和行为属性：

| 属性 | 值 | 用途 |
|---|---|---|
| `startWithParent` | boolean | 父用户启动时自动启动 |
| `showInLauncher` | `NO`、`WITH_PARENT`、`SEPARATE` | 应用在启动器中的显示方式 |
| `showInSettings` | `NO`、`WITH_PARENT`、`SEPARATE` | 资料在设置中的显示方式 |
| `showInQuietMode` | `DEFAULT`、`PAUSED`、`HIDDEN` | 资料处于安静模式时应用的外观 |
| `showInSharingSurfaces` | `NO`、`WITH_PARENT`、`SEPARATE` | 在分享栏中的可见性 |
| `credentialShareableWithParent` | boolean | 可与父用户共享屏幕锁定 |
| `mediaSharedWithParent` | boolean | 共享媒体存储 |
| `inheritDevicePolicy` | `NO`、`FROM_PARENT` | 是否继承设备策略管理器（DPM）策略 |
| `crossProfileIntentFilterAccessControl` | 级别 | 谁可以修改跨资料的 Intent 过滤器 |
| `crossProfileContentSharingStrategy` | 策略 | 内容共享规则 |
| `profileApiVisibility` | `VISIBLE`、`HIDDEN` | 是否对资料查询 API 可见 |
| `authAlwaysRequiredToDisableQuietMode` | boolean | 解除安静模式是否需要身份验证 |
| `deleteAppWithParent` | boolean | 父用户删除应用时是否同时删除 |
| `itemsRestrictedOnHomeScreen` | boolean | 是否限制主屏幕项目 |

---
## 31.3 用户生命周期（User Lifecycle）

### 31.3.1 用户创建

用户创建通过 `createUserInternalUnchecked()` 完成，这是一个处理所有用户类型的核心方法：

```mermaid
sequenceDiagram
    participant Caller as Caller (Settings, DPM, shell)
    participant UMS as UserManagerService
    participant UDP as UserDataPreparer
    participant PM as PackageManagerService
    participant SM as StorageManager
    participant LL as Lifecycle Listeners

    Caller->>UMS: createUser(name, userType, flags)
    UMS->>UMS: Validate type, check limits
    UMS->>UMS: Allocate user ID, serial number
    UMS->>UMS: Create UserInfo, write to disk
    UMS->>UDP: prepareUserData(userInfo, flags)
    UDP->>SM: Create CE/DE directories
    UMS->>PM: installPackagesForNewUser(userId)
    UMS->>LL: onUserCreated(userInfo)
    UMS-->>Caller: UserInfo
```

创建方法执行广泛的验证：

```java
// From UserManagerService.java (simplified)
@NonNull UserInfo createUserInternalUnchecked(
        @Nullable String name, @NonNull String userType,
        @UserInfoFlag int flags, @UserIdInt int parentId,
        boolean preCreate, @Nullable String[] disallowedPackages,
        @Nullable Object token) throws UserManager.CheckedUserOperationException {

    // 1. Validate user type exists and is enabled
    final UserTypeDetails userTypeDetails = mUserTypes.get(userType);

    // 2. Check max users limit
    // 3. Check max profiles per parent limit
    // 4. Check device storage capacity

    // 5. Allocate new user ID
    userId = getNextAvailableId();

    // 6. Create UserInfo
    UserInfo userInfo = new UserInfo(userId, name, null, flags, userType);
    userInfo.serialNumber = mNextSerialNumber++;
    userInfo.creationTime = getCreationTime();
    userInfo.profileGroupId = parentId;

    // 7. Create UserData wrapper
    final UserData userData = new UserData();
    userData.info = userInfo;
    userData.userProperties = new UserProperties(
            userTypeDetails.getDefaultUserProperties());

    // 8. Store in memory and write to disk
    synchronized (mUsersLock) {
        mUsers.put(userId, userData);
    }
    writeUserLP(userData);
    writeUserListLP();

    // 9. Prepare storage
    mUserDataPreparer.prepareUserData(userInfo, storageFlags);

    // 10. Install system packages
    mPm.installPackagesFromSystemImageForUser(userId, ...);

    // 11. Notify listeners
    for (UserLifecycleListener listener : mUserLifecycleListeners) {
        listener.onUserCreated(userInfo, token);
    }

    return userInfo;
}
```

### 31.3.2 用户 ID 分配

新用户 ID 通过查找下一个未使用的 ID 来分配：

```java
private int getNextAvailableId() {
    synchronized (mUsersLock) {
        // Find the smallest ID >= MIN_USER_ID that is not currently in use
        // and not in the recently-removed list
        int nextId = MIN_USER_ID;  // 10
        while (mUsers.get(nextId) != null
                || mRecentlyRemovedIds.contains(nextId)) {
            nextId++;
            if (nextId > MAX_USER_ID) {
                throw new IllegalStateException("Cannot add user. Maximum reached.");
            }
        }
        return nextId;
    }
}
```

### 31.3.3 预创建用户

为了加快用户创建速度（例如快速设置访客用户），Android 支持预先创建用户：

```java
// From UserInfo
private static final String ATTR_PRE_CREATED = "preCreated";
private static final String ATTR_CONVERTED_FROM_PRE_CREATED = "convertedFromPreCreated";
```

预创建的用户已准备好存储，但尚未与真实用户关联。当需要新用户时，系统会转换一个预创建的用户，而不是从头创建一个。这避免了存储准备和包安装的延迟。

### 31.3.4 用户启动与运行状态

用户在创建后会经历多个状态：

```mermaid
stateDiagram-v2
    [*] --> CREATED : createUser
    CREATED --> BOOTING : startUser
    BOOTING --> RUNNING_LOCKED : User process started<br/>DE storage unlocked
    RUNNING_LOCKED --> RUNNING_UNLOCKED : Credential entered<br/>CE storage unlocked

    RUNNING_UNLOCKED --> STOPPING : stopUser
    STOPPING --> SHUTDOWN : All activities stopped
    SHUTDOWN --> [*]

    RUNNING_UNLOCKED --> RUNNING_UNLOCKED : Switch away, stays running

    note right of RUNNING_LOCKED
        Apps can access DE storage only.
        CE-encrypted data is inaccessible.
    end note

    note right of RUNNING_UNLOCKED
        Full access to CE and DE storage.
        All apps functional.
    end note
```

这些状态通过 `UserState` 跟踪：

```java
// From UserState.java (frameworks/base/services/core/java/com/android/server/am/)
public class UserState {
    public final static int STATE_BOOTING = 0;
    public final static int STATE_RUNNING_LOCKED = 1;
    public final static int STATE_RUNNING_UNLOCKING = 2;
    public final static int STATE_RUNNING_UNLOCKED = 3;
    public final static int STATE_STOPPING = 4;
    public final static int STATE_SHUTDOWN = 5;
}
```

### 31.3.5 用户移除

用户移除是一个多步骤的过程：

```mermaid
sequenceDiagram
    participant Admin as Admin / Settings
    participant UMS as UserManagerService
    participant AM as ActivityManager
    participant PM as PackageManager
    participant SM as StorageManager
    participant LL as Lifecycle Listeners

    Admin->>UMS: removeUser(userId)
    UMS->>UMS: Verify not system user, not current user

    Note over UMS: Mark user as partial (being removed)
    UMS->>UMS: Set FLAG_DISABLED, mark partial

    UMS->>AM: stopUser(userId)
    Note over AM: Stop all processes for user

    UMS->>PM: cleanUpUser(userId)
    Note over PM: Remove per-user package data

    UMS->>SM: destroyUserStorage(userId)
    Note over SM: Delete /data/user/userId, /data/user_de/userId

    UMS->>UMS: removeUserInfo(userId)
    Note over UMS: Remove from mUsers, delete XML

    UMS->>LL: Broadcast ACTION_USER_REMOVED
```

关键安全检查：

- 无法移除用户 0（系统用户）
- 无法移除当前前台用户（必须先切换）
- 当父用户被移除时，其关联的用户配置文件也会被移除
- `partial` 标志可防止部分移除的用户被使用

```java
// From UserManagerService.java
public boolean removeUser(@UserIdInt int userId) {
    Slog.i(LOG_TAG, "removeUser u" + userId);
    // ... permission checks
    return removeUserWithProfilesUnchecked(userId);
}

private boolean removeUserWithProfilesUnchecked(@UserIdInt int userId) {
    // Remove all profiles of this user first
    synchronized (mUsersLock) {
        for (int i = mUsers.size() - 1; i >= 0; i--) {
            UserInfo profile = mUsers.valueAt(i).info;
            if (profile.profileGroupId == userId && profile.id != userId) {
                removeUserUnchecked(profile.id);
            }
        }
    }
    return removeUserUnchecked(userId);
}
```

### 31.3.6 生命周期监听器

系统服务会注册为用户生命周期监听器，以响应用户事件：

```java
// From UserManagerInternal.java
public interface UserLifecycleListener {
    default void onUserCreated(UserInfo user, Object token) {}
    default void onUserRemoved(UserInfo user) {}
}
```

监听器在用户创建期间同步接收通知：

```java
// From UserManagerService.java
synchronized (mUserLifecycleListeners) {
    for (int i = 0; i < mUserLifecycleListeners.size(); i++) {
        mUserLifecycleListeners.get(i).onUserCreated(userInfo, token);
    }
}
```

---
## 31.4 工作资料（Work Profiles）

### 31.4.1 工作资料架构

工作资料是 Android 企业功能的核心。它们在个人用户内部为企业和公司应用及数据创建了一个隔离环境：

```mermaid
graph TB
    subgraph "User 0 (Personal)"
        PA[Personal Apps]
        PD["Personal Data<br/>/data/user/0/"]
    end

    subgraph "User 11 (Work Profile, parent=0)"
        WA["Work Apps<br/>with badge icon"]
        WD["Work Data<br/>/data/user/11/"]
        DPC[Device Policy Controller]
    end

    PA -.->|"Cross-profile intents<br/>filtered"| WA
    WA -.->|"Cross-profile intents<br/>filtered"| PA

    style PA fill:#e3f2fd
    style WA fill:#e8f5e9
    style DPC fill:#fff9c4
```

### 31.4.2 资料组（Profile Group）

同一资料组中的用户共享一个等于父用户 ID 的资料组 ID（profile group ID）。该 ID 存储在 `UserInfo.profileGroupId` 中：

```java
// User 0: profileGroupId = 0 (or NO_PROFILE_GROUP_ID)
// Work profile (user 11): profileGroupId = 0
// Private profile (user 12): profileGroupId = 0
```

`UserManagerService.isSameProfileGroup()` 方法检查这一关系：

```java
public boolean isSameProfileGroup(int userId, int otherUserId) {
    synchronized (mUsersLock) {
        UserInfo user = getUserInfoLU(userId);
        UserInfo other = getUserInfoLU(otherUserId);
        return user != null && other != null
                && user.profileGroupId != UserInfo.NO_PROFILE_GROUP_ID
                && user.profileGroupId == other.profileGroupId;
    }
}
```

### 31.4.3 跨资料 Intent 过滤器（Cross-Profile Intent Filters）

个人资料与工作资料之间的通信通过跨资料 intent 过滤器进行控制。这些过滤器是按用户类型预配置的：

```java
// From UserTypeFactory.java
.setDefaultCrossProfileIntentFilters(getDefaultManagedCrossProfileIntentFilter())
```

默认托管资料（managed profile）的跨资料 intent 过滤器允许：

- 在工作资料中打开 Web URL，并使用个人浏览器
- 在资料之间共享内容（当策略允许时）
- 打开系统设置
- 处理电话和联系人

访问控制级别决定了谁可以修改这些过滤器：

```java
.setCrossProfileIntentFilterAccessControl(
        UserProperties.CROSS_PROFILE_INTENT_FILTER_ACCESS_LEVEL_SYSTEM)
```

级别包括：

- `SYSTEM`：仅系统可以修改跨资料过滤器
- `SYSTEM_ADD_ONLY`：系统可以添加，但任何人都不能移除
- 标准：拥有适当权限的应用可以修改

### 31.4.4 跨资料数据共享（Cross-Profile Data Sharing）

个人资料与工作资料之间的数据共享由多种机制控制：

```mermaid
graph LR
    subgraph "Sharing Controls"
        INTENTS["Intent Filters<br/>DefaultCrossProfileIntentFilter"]
        CONTACTS["Contact Sharing<br/>CrossProfileCallerIdProvider"]
        CLIPBOARD["Clipboard<br/>crossProfileContentSharingStrategy"]
        CALENDAR["Calendar Sharing<br/>CrossProfileCalendarProvider"]
    end

    DPM[DevicePolicyManager] -->|Sets policies| INTENTS
    DPM -->|Controls| CONTACTS
    DPM -->|Controls| CLIPBOARD
    DPM -->|Controls| CALENDAR
```

### 31.4.5 安静模式（Quiet Mode）

工作资料支持“安静模式”——一种暂停状态，工作应用被挂起：

```java
// From UserManagerService.java
public boolean requestQuietModeEnabled(
        @NonNull String callingPackage,
        boolean enableQuietMode,
        @UserIdInt int userId,
        @Nullable IntentSender target,
        @QuietModeFlag int flags) {
    // ...
    if (enableQuietMode) {
        // Set profile as disabled, stop running apps
        setUserInfoFlags(userInfo, UserInfo.FLAG_DISABLED);
        // Apps will show as "paused" in launcher
    } else {
        // May require authentication to re-enable
        if (profile.isManagedProfile()) {
            // Check if work challenge is needed
        }
        removeUserInfoFlags(info, UserInfo.FLAG_DISABLED);
    }
}
```

`showInQuietMode` 属性控制视觉行为：

- `SHOW_IN_QUIET_MODE_PAUSED`：应用可见但显示为灰色（工作资料）
- `SHOW_IN_QUIET_MODE_HIDDEN`：应用完全隐藏（私人空间）
- `SHOW_IN_QUIET_MODE_DEFAULT`：系统默认行为

### 31.4.6 工作资料徽章（Work Profile Badges）

工作应用通过徽章在视觉上加以区分。徽章配置来自 `UserTypeDetails`：

```java
// Managed profile badge configuration (from UserTypeFactory.java)
.setIconBadge(R.drawable.ic_corp_icon_badge_case)          // Briefcase overlay
.setBadgePlain(R.drawable.ic_corp_badge_case)               // Simple badge
.setBadgeNoBackground(R.drawable.ic_corp_badge_no_background)
.setStatusBarIcon(R.drawable.stat_sys_managed_profile_status)
.setBadgeLabels(
        R.string.managed_profile_label_badge,     // "Work"
        R.string.managed_profile_label_badge_2,   // "Work 2"
        R.string.managed_profile_label_badge_3)   // "Work 3"
.setBadgeColors(
        R.color.profile_badge_1,
        R.color.profile_badge_2,
        R.color.profile_badge_3)
```

徽章索引存储在 `UserInfo.profileBadge` 中，在调试构建中最多支持 3 个托管资料。

### 31.4.7 通过 DevicePolicyManager 创建工作资料

虽然 `UserManagerService.createProfileForUser()` 是底层机制，但工作资料通常通过**设备策略管理器（Device Policy Manager）** 的配置流程创建。企业 MDM 解决方案和设置向导（Setup Wizard）会调用该流程：

#### 配置流程（Provisioning Flow）

```mermaid
sequenceDiagram
    participant MDM as MDM / Setup Wizard
    participant DPM as DevicePolicyManagerService
    participant UMS as UserManagerService
    participant PM as PackageManagerService
    participant AM as ActivityManagerService

    MDM->>DPM: createManagedProfile(admin, name)
    DPM->>DPM: Log ACTION_PROVISION_MANAGED_PROFILE
    DPM->>UMS: createProfileForUserWithThrow(name, type, parentId)
    UMS->>UMS: Allocate user ID via getNextAvailableId()
    UMS->>UMS: Create UserInfo with profileGroupId = parentId
    UMS->>UMS: Write /data/system/users/N.xml
    UMS->>PM: installPackagesFromSystemImageForUser(userId)
    PM-->>UMS: Packages installed
    UMS-->>DPM: Return UserHandle
    DPM->>DPM: Set admin DPC as profile owner
    DPM->>AM: startUserInBackground(userId)
    AM-->>MDM: Profile ready
```

```java
// Source: frameworks/base/services/devicepolicy/java/com/android/server/devicepolicy/DevicePolicyManagerService.java:21426
public UserHandle createManagedProfile(
        ComponentName admin, String name, boolean useManagedProfilePlaceholder) {
    // Delegates to createManagedProfileInternal()
}

// Line 21440
private UserHandle createManagedProfileInternal(
        ProvisioningParams provisioningParams, Caller caller) {
    // 1. Log provisioning action
    // 2. Call UserManager.createProfileForUserWithThrow()
    // 3. Set up admin DPC as profile owner
    // 4. Store seed account if provided
}
```

`createAndManageUser()` 方法（第 12166 行）提供了一个组合操作，可以在一次调用中创建资料并安装设备策略控制器（DPC）应用，用于编程式企业注册。

### 31.4.8 工作资料生命周期管理（Work Profile Lifecycle Management）

#### 资料状态

工作资料在其生命周期中会经历多种状态：

```mermaid
stateDiagram-v2
    [*] --> Creating: createManagedProfile
    Creating --> Running: startUserInBackground
    Running --> Paused: requestQuietMode<br/>Enabled(true)
    Paused --> Running: requestQuietMode<br/>Enabled(false)
    Running --> Removing: removeUser
    Paused --> Removing: removeUser
    Removing --> [*]: cleanup complete
```

#### 安静模式（暂停/恢复）

安静模式 API 允许用户暂停其工作资料，而无需移除它。在“设置”中显示为“暂停工作应用”，在启动器中显示为工作标签页切换开关：

```java
// Source: frameworks/base/core/java/android/os/UserManager.java:6008
public boolean requestQuietModeEnabled(
        boolean enableQuietMode,
        @NonNull UserHandle userHandle,
        IntentSender target,
        int flags)
```

当**启用**安静模式时：

1. `UserManagerService.setQuietModeEnabled()` 在 `UserInfo` 上设置 `FLAG_QUIET_MODE`
2. `stopUserForQuietMode()` 停止资料中的所有进程
3. `killForegroundAppsForUser()` 终止可见的应用
4. `broadcastProfileAvailabilityChanges()` 通知系统
5. 启动器将工作应用显示为灰色，并显示“工作应用已暂停”横幅

当**禁用**安静模式时：

1. 如果资料有单独的锁屏，可能会显示凭据对话框
2. `startProfileWithListener()` 启动资料用户
3. 所有工作应用再次可用
4. 通知恢复传递

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/UserManagerService.java:2307
private void setQuietModeEnabled(int userId, boolean enableQuietMode,
        IntentSender target, String callingPackage) {
    // Toggle FLAG_QUIET_MODE
    // Stop or start the profile
    // Broadcast availability changes
}
```

公开入口点 `requestQuietModeEnabled()`（第 2149 行）接受一个 `@QuietModeFlag int flags` 参数，并在**启用**安静模式时拒绝非空的 `target`（`target` 仅在禁用安静模式并等待解锁时有意义）。

#### 安静模式标志

两个标志控制安静模式的特殊行为（定义在 `frameworks/base/core/java/android/os/UserManager.java` 中，由 `@QuietModeFlag` IntDef 接受）：

| 标志 | 值 | 目的 |
|---|---|---|
| `QUIET_MODE_DISABLE_ONLY_IF_CREDENTIAL_NOT_REQUIRED` | 0x1 | 仅当无需锁屏挑战时才恢复 |
| `QUIET_MODE_DISABLE_DONT_ASK_CREDENTIAL` | 0x2 | 恢复时不提示输入资料凭据 |

#### 资料移除级联

当父用户被移除时，首先移除所有关联的资料：

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/UserManagerService.java:7075
private boolean removeUserWithProfilesUnchecked(int userId) {
    // 1. Find all profiles where profileGroupId == userId
    // 2. removeUserUnchecked() for each profile
    // 3. removeUserUnchecked() for the user itself
}
```

每次资料移除会触发：

- 在 `UserInfo` 上设置 `FLAG_DISABLED`，标记为部分移除
- `ActivityManager.stopUser()` 停止所有进程
- `PackageManager.cleanUpUser()` 移除每个用户的包数据
- `StorageManager.destroyUserStorage()` 清除 CE 和 DE 目录
- `removeUserInfo()` 删除用户元数据
- 发送 `ACTION_USER_REMOVED` 广播

### 31.4.9 跨资料应用 API（Cross-Profile Apps API）

Android 为需要在资料边界之间通信的应用提供了公开 API。`CrossProfileApps` 系统服务管理此功能：

```java
// Source: frameworks/base/core/java/android/content/pm/CrossProfileApps.java
public class CrossProfileApps {
    // Get profiles this app can interact with
    List<UserHandle> getTargetUserProfiles();

    // Check if cross-profile interaction is permitted
    boolean canInteractAcrossProfiles();

    // Launch an activity in the target profile
    void startActivity(Intent intent, UserHandle targetUser);

    // Launch the main activity in the target profile
    void startMainActivity(ComponentName component, UserHandle targetUser);
}
```

#### 跨资料 Intent 过滤器机制

`CrossProfileIntentFilter` 类控制哪些 intent 可以跨越资料边界：

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/CrossProfileIntentFilter.java:42
class CrossProfileIntentFilter extends WatchedIntentFilter {
    int mTargetUserId;          // Which user can receive
    int mFlags;                 // Behavior flags
    AccessControlLevel mAccessControlLevel;  // Who can modify
}
```

访问控制级别限制了哪些人可以添加或修改过滤器：

| 级别 | 值 | 描述 |
|---|---|---|
| `ACCESS_LEVEL_ALL` | 0 | 任何调用者都可以修改 |
| `ACCESS_LEVEL_SYSTEM` | 10 | 仅系统可以修改 |
| `ACCESS_LEVEL_SYSTEM_ADD_ONLY` | 20 | 系统可以添加但不能移除 |

`FLAG_ALLOW_CHAINED_RESOLUTION` 标志（值 `0x00000010`）允许 intent 在三个或更多链接的资料之间进行解析——例如个人→工作→克隆资料链。

#### 默认跨资料 Intent

系统在资料创建期间预配置了多个跨资料 intent 过滤器。这些过滤器允许基本功能跨资料工作：

- **网页浏览**——带有 `http/https` 方案的 `ACTION_VIEW`
- **电话**——`ACTION_DIAL`、`ACTION_CALL`
- **设置**——`ACTION_SETTINGS`
- **相机拍摄**——`ACTION_IMAGE_CAPTURE`、`ACTION_VIDEO_CAPTURE`
- **文件选取**——`ACTION_GET_CONTENT`、`ACTION_OPEN_DOCUMENT`

工作资料中的应用可以在个人浏览器中打开网页链接，个人应用可以发起通过工作拨号器路由的电话呼叫，所有这些都由这些跨资料 intent 过滤器控制。

### 31.4.10 企业策略集成（Enterprise Policy Integration）

作为资料所有者安装的设备策略控制器（DPC）可以强制实施仅在工作资料内生效的限制：

#### 资料范围限制

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/UserManagerService.java:2251
// Restrictions are merged from three sources:
// BASE    → mBaseUserRestrictions (per-user defaults)
// DPL     → Device Policy Local (profile-owner restrictions)
// DPG     → Device Policy Global (device-wide restrictions)
// Merged  → mCachedEffectiveUserRestrictions
```

常见的资料所有者限制包括：

| 限制 | 效果 |
|---|---|
| `DISALLOW_CAMERA` | 禁用工作应用中的相机 |
| `DISALLOW_SHARE_INTO_MANAGED_PROFILE` | 阻止从个人向工作资料共享 |
| `DISALLOW_UNIFIED_PASSWORD` | 要求单独的工作锁屏 |
| `DISALLOW_INSTALL_APPS` | 阻止在工作资料中安装应用 |
| `DISALLOW_BLUETOOTH_SHARING` | 阻止工作蓝牙连接 |

#### 凭据共享

工作资料支持与父用户共享凭据，由 `UserProperties` 中的 `credentialShareableWithParent` 属性控制：

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/UserTypeFactory.java
.setDefaultUserProperties(new UserProperties.Builder()
        .setCredentialShareableWithParent(true))  // Unified lock screen
```

当凭据共享启用时，解锁设备也会解锁工作资料。当禁用时（通过 `DISALLOW_UNIFIED_PASSWORD`），工作资料需要自己的 PIN/密码/生物识别。

### 31.4.11 工作资料 UI 集成（Work Profile UI Integration）

#### 启动器工作标签页

在支持的启动器中，工作资料会出现在专用的**工作**标签页中。这由 `UserProperties.showInLauncher` 设置控制：

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/UserTypeFactory.java
.setShowInLauncher(SHOW_IN_LAUNCHER_SEPARATE)  // Separate "Work" tab
```

`LauncherApps` 系统服务提供了启动器查询和显示工作资料应用的 API：

- `getActivityList(packageName, userHandle)`——列出可启动的活动
- `isPackageEnabled(packageName, userHandle)`——检查工作应用是否已启用
- `startMainActivity(componentName, userHandle)`——启动工作应用

#### SystemUI 集成

SystemUI 通过多个组件显示工作资料状态：

- **状态栏图标**——工作资料激活时显示公文包图标（`stat_sys_managed_profile_status`）
- **快捷设置磁贴**——控制安静模式的“工作模式”开关
- **通知面板**——工作通知带有公文包徽章分组显示

```kotlin
// Source: frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/policy/profile/data/repository/impl/ManagedProfileRepositoryImpl.kt
// Monitors managed profile availability and quiet mode state
// Feeds data to the Quick Settings work mode tile
```

#### 联系人集成

跨资料联系人查找由以下代码控制：

```
Settings.Secure.MANAGED_PROFILE_CONTACT_REMOTE_SEARCH
```

当启用时，个人联系人应用可以搜索工作联系人（例如用于来电显示），但实际联系人数据仍保留在工作资料的 ContactsProvider 存储中。

---
## 31.5 私密空间（Private Space）

### 31.5.1 概述

私密空间（Private Space）（在 Android 15 中引入）为敏感应用提供了一个隐藏且经过身份验证的区域。与工作资料（Work Profile）（由企业 DPC 管理）不同，私密空间由用户自己管理。

```java
// From UserTypeFactory.java
private static UserTypeDetails.Builder getDefaultTypeProfilePrivate() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_PROFILE_PRIVATE)
            .setBaseType(FLAG_PROFILE)
            .setProfileParentRequired(true)
            .setMaxAllowed(1)
            .setMaxAllowedPerParent(1)
            .setEnabled(!android.multiuser.Flags.blockPrivateSpaceCreation()
                    || !ActivityManager.isLowRamDeviceStatic() ? 1 : 0)
            // ... badges, labels, restrictions
            .setDefaultRestrictions(getDefaultPrivateProfileRestrictions())
            .setDefaultUserProperties(new UserProperties.Builder()
                    .setStartWithParent(true)
                    .setCredentialShareableWithParent(true)
                    .setAuthAlwaysRequiredToDisableQuietMode(true)
                    .setAllowStoppingUserWithDelayedLocking(true)
                    .setMediaSharedWithParent(false)
                    .setShowInLauncher(UserProperties.SHOW_IN_LAUNCHER_SEPARATE)
                    .setShowInSettings(UserProperties.SHOW_IN_SETTINGS_SEPARATE)
                    .setShowInQuietMode(
                            UserProperties.SHOW_IN_QUIET_MODE_HIDDEN)
                    .setShowInSharingSurfaces(
                            UserProperties.SHOW_IN_SHARING_SURFACES_SEPARATE)
                    .setCrossProfileIntentFilterAccessControl(
                            UserProperties.CROSS_PROFILE_INTENT_FILTER_ACCESS_LEVEL_SYSTEM)
                    .setInheritDevicePolicy(
                            UserProperties.INHERIT_DEVICE_POLICY_FROM_PARENT)
                    .setCrossProfileContentSharingStrategy(
                            UserProperties.CROSS_PROFILE_CONTENT_SHARING_DELEGATE_FROM_PARENT)
                    .setProfileApiVisibility(
                            UserProperties.PROFILE_API_VISIBILITY_HIDDEN)
                    .setItemsRestrictedOnHomeScreen(true)
                    .setUpdateCrossProfileIntentFiltersOnOTA(true));
}
```

该启用判断条件替代了旧有的 `isPrivateProfileEnabled()` 辅助方法（该方法已在 Android 17 开发周期中被移除）。私密空间现在受 `android.multiuser.Flags.blockPrivateSpaceCreation()` 标志以及低内存设备检查共同控制：在设置了阻止标志的低内存设备上，该类型被禁用。默认限制（`getDefaultPrivateProfileRestrictions()`）在公共限制 `DISALLOW_WALLPAPER` 之上添加了 `DISALLOW_BLUETOOTH_SHARING`。

### 31.5.2 与工作资料的关键区别

| 特性 | 工作资料（Work Profile） | 私密空间（Private Space） |
|---|---|---|
| 管理方 | 企业 DPC | 用户自己 |
| 静默模式下的可见性 | 暂停（灰色显示） | 完全隐藏 |
| 媒体共享 | 可配置 | 不共享（`mediaSharedWithParent=false`） |
| 资料 API 可见性 | 可见 | 隐藏（`PROFILE_API_VISIBILITY_HIDDEN`） |
| 解锁身份验证 | 可选 | 始终需要（`authAlwaysRequiredToDisableQuietMode=true`） |
| 主屏幕项目 | 正常 | 受限（`itemsRestrictedOnHomeScreen=true`） |
| 跨资料过滤器 | DPC 控制 | 仅系统 |
| 共享界面 | 独立 | 独立 |

### 31.5.3 自动锁定机制

私密空间在设备无活动后实现自动锁定：

```java
// From UserManagerService.java
private static final long PRIVATE_SPACE_AUTO_LOCK_INACTIVITY_TIMEOUT_MS =
        5 * 60 * 1000;  // 5 minutes

private static final long PRIVATE_SPACE_AUTO_LOCK_INACTIVITY_ALARM_WINDOW_MS =
        TimeUnit.SECONDS.toMillis(55);
```

自动锁定系统通过屏幕关闭/开启广播工作：

```mermaid
sequenceDiagram
    participant Screen as Screen Events
    participant UMS as UserManagerService
    participant AM as AlarmManager
    participant PS as Private Space Profile

    Screen->>UMS: ACTION_SCREEN_OFF
    UMS->>AM: Set alarm for 5 minutes
    Note over AM: Timer running...

    alt Screen turns on before timeout
        Screen->>UMS: ACTION_SCREEN_ON
        UMS->>AM: Cancel alarm
    else Timeout expires
        AM->>UMS: Alarm fires
        UMS->>PS: Enable quiet mode (lock)
        Note over PS: All private apps suspended<br/>Private space hidden
    end
```

自动锁定行为的偏好设置存储在 Settings 中：

```java
// From UserManagerService.java
int privateProfileUserId = getPrivateProfileUserId();
// Auto-lock on screen off, after timeout, or never
```

### 31.5.4 入口点隐藏

私密空间可以隐藏其在启动器中的入口点：

```java
// From UserManagerService.java imports
import static android.content.pm.LauncherUserInfo.PRIVATE_SPACE_ENTRYPOINT_HIDDEN;
import static android.provider.Settings.Secure.HIDE_PRIVATESPACE_ENTRY_POINT;
```

当隐藏时，私密空间在启动器中完全不可见——用户必须使用特定手势或通过设置导航才能访问它。

### 31.5.5 私密空间生物识别集成

私密空间的身份验证利用带有自定义品牌标识的生物识别提示（biometric prompt）：

```java
// From UserManagerService.java
if (getUserInfo(userId).isPrivateProfile()) {
    // Custom biometric prompt with Private Space branding
    mContext.getString(R.string.private_space_biometric_prompt_title);
}
```

---
## 31.6 每用户存储（Per-User Storage）

### 31.6.1 存储布局

Android 为每个用户维护独立的存储区域：

```
/data/
    system/users/          # System-level user metadata
        userlist.xml
        0/                 # User 0 metadata
        10/                # User 10 metadata

    user/                  # Symlink to user/0 for user 0
    user/0/                # CE storage for user 0
        com.example.app/   # App data
    user/10/               # CE storage for user 10
        com.example.app/   # Separate app data instance

    user_de/               # Device-encrypted storage
    user_de/0/             # DE storage for user 0
        com.example.app/
    user_de/10/            # DE storage for user 10
        com.example.app/

    misc/                  # Shared misc data
    misc_de/               # Device-encrypted misc
    misc_ce/               # Credential-encrypted misc
```

### 31.6.2 CE 与 DE 存储

Android 实现了基于文件的加密（File-Based Encryption, FBE），包含两种加密类别：

```mermaid
graph TB
    subgraph "Device Encrypted (DE)"
        DE_DESC["Available immediately after boot<br/>Before user unlocks device"]
        DE_DATA[/data/user_de/userId/]
        DE_USE["Used for: alarm data, phone app,<br/>direct boot aware apps"]
    end

    subgraph "Credential Encrypted (CE)"
        CE_DESC["Available only after user<br/>enters credential/biometric"]
        CE_DATA[/data/user/userId/]
        CE_USE["Used for: all regular app data,<br/>photos, messages, etc."]
    end

    BOOT[Device Boot] --> DE_DESC
    UNLOCK[User Unlock] --> CE_DESC

    style DE_DESC fill:#fff3e0
    style CE_DESC fill:#e3f2fd
```

| 属性 | CE（凭据加密） | DE（设备加密） |
|---|---|---|
| 路径 | `/data/user/<userId>/` | `/data/user_de/<userId>/` |
| 可用时间 | 用户输入凭据后 | 设备启动后 |
| 加密密钥 | 从用户凭据派生 | 从设备密钥派生 |
| 典型数据 | 应用数据、照片、消息 | 闹钟、通话记录、直接启动数据 |
| 访问 API | `Context.getDataDir()` | `Context.createDeviceProtectedStorageContext()` |

### 31.6.3 存储准备

`UserDataPreparer` 负责为新用户创建存储目录：

```java
// From UserDataPreparer.java
void prepareUserData(UserInfo userInfo, int flags) {
    try (PackageManagerTracedLock installLock = mInstallLock.acquireLock()) {
        final StorageManager storage = mContext.getSystemService(StorageManager.class);
        /*
         * Internal storage must be prepared before adoptable storage,
         * since the user's volume keys are stored in their internal storage.
         */
        prepareUserDataLI(null /* internal storage */, userInfo, flags, true);
        for (VolumeInfo vol : storage.getWritablePrivateVolumes()) {
            final String volumeUuid = vol.getFsUuid();
            if (volumeUuid != null) {
                prepareUserDataLI(volumeUuid, userInfo, flags, true);
            }
        }
    }
}
```

内部存储总是优先准备，因为可采用的存储卷（adoptable storage volume）的密钥存储在用户的内部存储中。

### 31.6.4 每用户应用安装

并非所有系统应用都会为每个用户安装。`UserSystemPackageInstaller` 控制每个用户类型可用的应用：

```java
// From UserSystemPackageInstaller.java
// Packages can be configured via:
// 1. config_systemUserAllowlistedPackages (for system user)
// 2. config_userTypePackageWhitelist (per user type)
// 3. Package manifest install-in/exclude-from declarations
```

该安装程序从设备覆盖（overlay）配置中读取允许列表和阻止列表，确保（例如）企业管理应用仅安装在工作资料中，而消费者应用不安装在受限资料中。

### 31.6.5 每用户外部存储

每个用户拥有自己隔离的外部存储：

```
/storage/emulated/0/    # User 0's external storage
/storage/emulated/10/   # User 10's external storage
```

FUSE 守护进程负责中介访问，确保每个用户只能看到自己的文件。基于 `sdcardfs` 或 FUSE 的文件系统会应用基于 UID 的访问控制，与用户的 UID 范围相匹配。
## 31.7 用户切换（User Switching）

### 31.7.1 用户切换概览

用户切换将前台从一个完整用户（full user）切换到另一个用户。这是一个复杂的操作，涉及 `ActivityManagerService`、`WindowManagerService`、`UserManagerService` 以及所有系统服务。

```mermaid
sequenceDiagram
    participant UI as Settings / SystemUI
    participant AM as ActivityManagerService
    participant UMS as UserManagerService
    participant WM as WindowManagerService
    participant PKG as PackageManagerService
    participant APPS as User Apps

    UI->>AM: switchUser(targetUserId)
    AM->>UMS: Check switchability
    UMS-->>AM: SWITCHABILITY_STATUS_OK

    AM->>WM: freezeDisplay()
    Note over WM: Show transition animation

    AM->>AM: Stop foreground user's activities
    AM->>APPS: Send USER_BACKGROUND broadcast

    AM->>AM: Start target user
    AM->>UMS: onUserStarting(targetUser)

    Note over AM: Wait for target user to be unlocked

    AM->>APPS: Send USER_FOREGROUND broadcast
    AM->>APPS: Send USER_SWITCHED broadcast
    AM->>WM: unfreezeDisplay()
    Note over WM: Show new user's desktop
```

### 31.7.2 切换性检查

在切换之前，系统会验证是否允许切换：

```java
// From UserManagerService.java
public @UserManager.UserSwitchabilityResult int getUserSwitchability(
        @UserIdInt int userId) {
    int flags = UserManager.SWITCHABILITY_STATUS_OK;

    // Check 1: User in phone call?
    if (telecomManager != null && telecomManager.isInCall()) {
        flags |= UserManager.SWITCHABILITY_STATUS_USER_IN_CALL;
    }

    // Check 2: User switch disallowed by policy?
    if (mLocalService.hasUserRestriction(DISALLOW_USER_SWITCH, userId)) {
        flags |= UserManager.SWITCHABILITY_STATUS_USER_SWITCH_DISALLOWED;
    }

    // Check 3: System user locked? (non-HSUM only)
    if (!isHeadlessSystemUserMode()) {
        if (!allowUserSwitchingWhenSystemUserLocked && !systemUserUnlocked) {
            flags |= UserManager.SWITCHABILITY_STATUS_SYSTEM_USER_LOCKED;
        }
    }

    return flags;
}
```

切换性结果标志：

| 标志 | 含义 |
|---|---|
| `SWITCHABILITY_STATUS_OK` | 允许切换 |
| `SWITCHABILITY_STATUS_USER_IN_CALL` | 有活跃通话 |
| `SWITCHABILITY_STATUS_USER_SWITCH_DISALLOWED` | DPM 限制生效 |
| `SWITCHABILITY_STATUS_SYSTEM_USER_LOCKED` | 系统用户尚未解锁 |

### 31.7.3 用户可见性中介（UserVisibilityMediator）

`UserVisibilityMediator` 决定哪些用户是「可见的」——即这些用户的应用程序应处于运行状态并可访问：

```java
// From UserVisibilityMediator.java (class doc)
// Three modes:
// 1. SUSD (Single User Single Display) - phones, tablets
//    Only current foreground user + profiles are visible
// 2. MUMD (Multiple Users Multiple Displays) - automotive
//    Background users can be visible on secondary displays
// 3. MUPAND (Multiple Passengers, No Driver) - automotive
//    All human users in background, system user in foreground
```

对于标准手机模式（SUSD）：

- 前台用户可见
- 前台用户的所有配置文件（profiles）可见
- 所有其他用户不可见

对于车载模式（MUMD）：

- 前台用户在主显示屏上可见
- 其他用户可在乘客显示屏上可见
- 每个用户与显示屏的映射关系都会被跟踪

```mermaid
graph TB
    subgraph "SUSD Mode (Phones)"
        FG[Foreground User 0] --> V1[Visible]
        WP["Work Profile 11<br/>parent=0"] --> V2[Visible]
        BG[Background User 10] --> INV1[Invisible]
    end

    subgraph "MUMD Mode (Automotive)"
        DRIVER["Driver User 0<br/>Main Display"] --> VD[Visible]
        PASS1["Passenger User 10<br/>Rear Display 1"] --> VP1[Visible]
        PASS2["Passenger User 12<br/>Rear Display 2"] --> VP2[Visible]
    end
```

### 31.7.4 切换期间的进程管理

切换用户时，系统会谨慎管理进程：

1. **冻屏（Freeze）：** 显示屏被冻结，以显示切换动画
2. **后台化当前用户：** 当前用户的活动（activities）被暂停/停止
3. **启动目标用户：** 目标用户的系统服务及关键应用程序启动
4. **必要时解锁：** 如果用户有锁屏，则等待解锁
5. **前台化目标用户：** 启动目标用户的启动器（launcher）并恢复活动
6. **解冻（Unfreeze）：** 显示屏解冻，显示新用户的界面

上一个用户的配置文件会被停止（除非它们设置了 `allowStoppingUserWithDelayedLocking`）。新用户的配置文件会被启动（如果 `startWithParent=true`）。

### 31.7.5 启动用户选择

在无头系统用户模式（Headless System User Mode, HSUM）下，系统必须在启动后决定前台化哪个人类用户（human user）：

```java
// From UserManagerService.java
static final int BOOT_STRATEGY_DO_NOT_OVERRIDE = -1;
static final int HSUM_BOOT_STRATEGY_TO_PREVIOUS_FOREGROUND_USER = 0;
static final int HSUM_BOOT_STRATEGY_TO_HSU_FOR_PROVISIONED_DEVICE = 1;

private static final String BOOT_STRATEGY_PROPERTY = "persist.user.hsum_boot_strategy";
```

| 策略 | 值 | 行为 |
|---|---|---|
| `BOOT_STRATEGY_DO_NOT_OVERRIDE` | -1 | 不覆盖；使用默认的启动用户选择 |
| `HSUM_BOOT_STRATEGY_TO_PREVIOUS_FOREGROUND_USER` | 0 | 启动到上一个前台（最后活跃）用户 |
| `HSUM_BOOT_STRATEGY_TO_HSU_FOR_PROVISIONED_DEVICE` | 1 | 在已配置的设备上启动到无头系统用户 |

使用 `CountDownLatch` 等待启动用户确定：

```java
private final CountDownLatch mBootUserLatch = new CountDownLatch(1);
private static final long BOOT_USER_SET_TIMEOUT_MS = 300_000;  // 5 minutes
```

### 31.7.6 用户切换界面（User Switcher UI）

用户切换器出现在多个位置：

1. **快速设置（Quick Settings）** —— 通知栏中的下拉用户头像
2. **锁屏（Lock Screen）** —— 解锁前的用户选择
3. **设置 > 用户（Settings > Users）** —— 完整的用户管理界面

`SystemUI` 从 `UserManagerService` 读取用户列表，并提供切换控件。SystemUI 中的 `UserSwitcherController` 订阅用户变更广播，以保持界面同步。

### 31.7.7 用户生命周期中的广播

```mermaid
graph LR
    subgraph "User Start"
        A1["ACTION_USER_STARTING<br/>System only"]
        A2["ACTION_LOCKED_BOOT_COMPLETED<br/>Direct boot apps"]
        A3["ACTION_USER_UNLOCKED<br/>System only"]
        A4["ACTION_BOOT_COMPLETED<br/>All apps"]
    end

    subgraph "User Switch"
        B1["ACTION_USER_BACKGROUND<br/>Old user going background"]
        B2["ACTION_USER_FOREGROUND<br/>New user coming foreground"]
        B3["ACTION_USER_SWITCHED<br/>System only"]
    end

    subgraph "User Stop"
        C1["ACTION_USER_STOPPING<br/>System only"]
        C2["ACTION_USER_STOPPED<br/>System only"]
    end

    subgraph "User Removal"
        D1["ACTION_USER_REMOVED<br/>All users"]
    end

    A1 --> A2 --> A3 --> A4
    B1 --> B2 --> B3
    C1 --> C2
```

| 广播 | 接收者 | 时机 |
|---|---|---|
| `ACTION_USER_STARTING` | 系统服务 | 用户进程开始启动 |
| `ACTION_LOCKED_BOOT_COMPLETED` | 支持直接启动（Direct-boot aware）的应用 | DE 存储可用 |
| `ACTION_USER_UNLOCKED` | 系统服务 | CE 存储可用 |
| `ACTION_BOOT_COMPLETED` | 该用户的所有应用 | 全部存储可用 |
| `ACTION_USER_BACKGROUND` | 系统服务 | 用户即将切换到后台 |
| `ACTION_USER_FOREGROUND` | 系统服务 | 用户即将切换到前台 |
| `ACTION_USER_SWITCHED` | 系统服务 | 用户切换完成 |
| `ACTION_USER_STOPPING` | 系统服务 | 用户正在被停止 |
| `ACTION_USER_STOPPED` | 系统服务 | 用户已完全停止 |
| `ACTION_USER_REMOVED` | 所有用户 | 用户已从设备中删除 |

---
## 31.8 深入内部机制

### 31.8.1 UserInfo 标志

`UserInfo.flags` 字段是一个位掩码，编码了用户的属性。这些标志在 `UserInfo.java` 中定义：

```java
// Base type flags (mutually exclusive categories)
public static final int FLAG_PRIMARY   = 0x00000001;
public static final int FLAG_ADMIN     = 0x00000002;
public static final int FLAG_GUEST     = 0x00000004;
public static final int FLAG_RESTRICTED = 0x00000008;

// State flags
public static final int FLAG_INITIALIZED = 0x00000010;
public static final int FLAG_MANAGED_PROFILE = 0x00000020;
public static final int FLAG_DISABLED   = 0x00000040;
public static final int FLAG_QUIET_MODE = 0x00000080;

// Type flags
public static final int FLAG_EPHEMERAL = 0x00000100;
public static final int FLAG_DEMO      = 0x00000200;
public static final int FLAG_FULL      = 0x00000400;
public static final int FLAG_SYSTEM    = 0x00000800;
public static final int FLAG_PROFILE   = 0x00001000;
public static final int FLAG_EPHEMERAL_ON_CREATE = 0x00002000;
public static final int FLAG_MAIN      = 0x00004000;
public static final int FLAG_FOR_TESTING = 0x00008000;

// Convenience checks
public boolean isGuest()   { return (flags & FLAG_GUEST) != 0; }
public boolean isAdmin()   { return (flags & FLAG_ADMIN) != 0; }
public boolean isProfile() { return (flags & FLAG_PROFILE) != 0; }
public boolean isFull()    { return (flags & FLAG_FULL) != 0; }
public boolean isMain()    { return (flags & FLAG_MAIN) != 0; }
public boolean isManagedProfile() { return (flags & FLAG_MANAGED_PROFILE) != 0; }
public boolean isCommunalProfile() { ... }   // checks userType, not flags
public boolean isPrivateProfile()  { ... }   // checks userType, not flags
```

`FLAG_EPHEMERAL_ON_CREATE`（`0x00002000`）与 `FLAG_EPHEMERAL` 不同：它标记一个在创建时*请求*为临时的用户，即使该用户最终变成持久用户。`isPrivateProfile()` 和 `isCommunalProfile()` 根据存储的 `userType` 字符串而非位来解析，因为这些配置文件类型没有携带专用的 `UserInfo` 标志。

常见的标志组合：

| 用户类型 | 标志 | 十六进制 |
|---|---|---|
| 系统用户（非 HSUM） | SYSTEM, FULL, PRIMARY, ADMIN, MAIN | `0x00004C13` |
| 次要用户 | FULL | `0x00000400` |
| 访客（临时） | FULL, GUEST, EPHEMERAL | `0x00000504` |
| 工作资料 | PROFILE, MANAGED_PROFILE | `0x00001020` |
| 私密资料 | PROFILE | `0x00001000` |

### 31.8.2 用户限制深入解析

用户限制是存储在 `Bundle` 对象中的字符串键值布尔值。完整的限制集定义在 `UserManager` 中：

**通信限制：**

| 限制 | 效果 |
|---|---|
| `DISALLOW_OUTGOING_CALLS` | 阻止拨出电话 |
| `DISALLOW_SMS` | 阻止发送短信 |
| `DISALLOW_OUTGOING_BEAM` | 阻止 NFC 波束共享 |

**应用管理限制：**

| 限制 | 效果 |
|---|---|
| `DISALLOW_INSTALL_APPS` | 无法安装任何应用 |
| `DISALLOW_INSTALL_UNKNOWN_SOURCES` | 无法侧载应用 |
| `DISALLOW_UNINSTALL_APPS` | 无法卸载应用 |

**配置限制：**

| 限制 | 效果 |
|---|---|
| `DISALLOW_CONFIG_WIFI` | 无法配置 Wi-Fi |
| `DISALLOW_CONFIG_WIFI_SHARED` | 无法配置共享 Wi-Fi |
| `DISALLOW_CONFIG_BLUETOOTH` | 无法配置蓝牙 |
| `DISALLOW_CONFIG_LOCATION` | 无法更改位置设置 |
| `DISALLOW_CONFIG_TETHERING` | 无法配置网络共享 |
| `DISALLOW_CONFIG_VPN` | 无法配置 VPN |

**安全限制：**

| 限制 | 效果 |
|---|---|
| `DISALLOW_DEBUGGING_FEATURES` | 无 USB 调试 |
| `DISALLOW_FACTORY_RESET` | 无法恢复出厂设置 |
| `DISALLOW_ADD_USER` | 无法添加用户 |
| `DISALLOW_REMOVE_USER` | 无法移除用户 |
| `DISALLOW_USER_SWITCH` | 无法切换用户 |

限制的执行是分布式的——每个系统服务检查调用用户的相关限制。例如，`TelephonyManager` 在允许通话之前检查 `DISALLOW_OUTGOING_CALLS`。

### 31.8.3 UserSystemPackageInstaller 详情

系统包安装程序确定每种用户类型可用哪些预装包。它使用来自设备覆盖层的允许列表和阻止列表：

```mermaid
graph TB
    subgraph "Package Installation Decision"
        PKG[System Package]
        TYPE[User Type]

        PKG --> CHECK{"In allowlist<br/>for this type?"}
        TYPE --> CHECK

        CHECK -->|Yes| INSTALL[Install for user]
        CHECK -->|No| SKIP[Skip installation]

        CHECK -->|In blocklist| SKIP
        CHECK -->|No list entry| DEFAULT{"Default behavior<br/>install or skip"}
    end
```

OEM 在以下位置配置按类型的允许列表：

- `config_userTypePackageWhitelist`（XML 覆盖层）
- 包清单中的 `install-in` 和 `exclude-from` 指令

这确保了：

- 企业管理应用在工作资料中可用
- 消费类娱乐应用跳过受限资料
- 系统工具在所有地方可用
- 运营商特定应用与设备配置匹配

### 31.8.4 UserFilter 系统

`UserManagerService` 使用 `UserFilter` 高效查询用户子集：

```java
// From UserFilter.java (conceptual)
// Filters can include:
// - excludePartial: Skip users being created/removed
// - excludeDying: Skip users being removed
// - excludePreCreated: Skip pre-created users
// - matchType: Only specific user types
// - matchParent: Only profiles of a specific parent
```

过滤器系统通过在 `mUsers` SparseArray 上迭代时直接应用谓词，避免了创建中间列表。

### 31.8.5 跨资料 Intent 过滤机制

跨资料 Intent 过滤器使用 `DefaultCrossProfileIntentFilter` 实现：

```mermaid
sequenceDiagram
    participant PA as Personal App
    participant AM as ActivityManager
    participant PM as PackageManager
    participant CPIF as CrossProfileIntentFilter
    participant WA as Work App

    PA->>AM: startActivity(intent)
    AM->>PM: resolveActivity(intent, userId=0)
    PM->>CPIF: Check cross-profile filters
    CPIF-->>PM: Filter matches:<br/>Forward to profile 11
    PM-->>AM: Target in profile 11
    AM->>WA: Start activity in profile 11
```

每个 `DefaultCrossProfileIntentFilter` 指定：

- 要匹配的 `IntentFilter` 模式
- 源用户类型（Intent 来自哪个资料）
- 目标用户类型（转发到哪个资料）
- 是否跳过当前资料的解析

解析策略由 `crossProfileIntentResolutionStrategy` 控制：

- `NO_FILTERING`：所有匹配的 Intent 都可以跨资料
- 标准：仅显式过滤的 Intent 跨资料

### 31.8.6 用户生命周期广播的细节

当用户在启动后（或创建后）首次启动时：

```mermaid
graph TD
    START[User Start Requested] --> B1["ACTION_USER_STARTING<br/>Ordered broadcast<br/>System only"]
    B1 --> DE[DE Storage Unlocked]
    DE --> B2["ACTION_LOCKED_BOOT_COMPLETED<br/>Direct boot apps start"]
    B2 --> CRED[User Enters Credential]
    CRED --> CE[CE Storage Unlocked]
    CE --> B3["ACTION_USER_UNLOCKING<br/>System only"]
    B3 --> B4["ACTION_USER_UNLOCKED<br/>System only"]
    B4 --> B5["ACTION_BOOT_COMPLETED<br/>All apps in user"]
```

对于用户切换：

```mermaid
graph TD
    SWITCH[Switch Requested] --> B1["ACTION_USER_BACKGROUND<br/>Old user: extras.EXTRA_USER_HANDLE"]
    B1 --> STOP[Old user's activities stopped]
    STOP --> B2["ACTION_USER_FOREGROUND<br/>New user: extras.EXTRA_USER_HANDLE"]
    B2 --> B3["ACTION_USER_SWITCHED<br/>System only<br/>extras.EXTRA_USER_HANDLE"]
```

这些广播中的 `EXTRA_USER_HANDLE` 包含事件所属的用户 ID。系统服务注册这些广播的接收器，以初始化/反初始化每个用户的状态。

### 31.8.7 无头系统用户模式（HSUM）

在 HSUM 中，用户 0 存在但不是一个“人类”用户。它运行系统服务和后台任务，而实际的人类用户作为次要完整用户启动：

```mermaid
graph TB
    subgraph "Traditional Mode"
        U0T["User 0<br/>System + Human User<br/>Visible, Interactive"]
        U10T["User 10<br/>Secondary Human"]
    end

    subgraph "Headless System User Mode"
        U0H["User 0<br/>System Only<br/>Background, Not Interactive"]
        U10H["User 10<br/>Main Human User<br/>FLAG_MAIN"]
        U11H["User 11<br/>Secondary Human"]
    end
```

HSUM 配置：

```java
// From UserTypeFactory.java
private static UserTypeDetails.Builder getDefaultTypeSystemHeadless() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_SYSTEM_HEADLESS)
            .setBaseType(FLAG_SYSTEM)
            .setDefaultUserInfoPropertyFlags(FLAG_PRIMARY
                    | (android.multiuser.Flags.hsuNotAdmin() ? 0 : FLAG_ADMIN))
            .setMaxAllowed(1)
            .setDefaultRestrictions(getDefaultHeadlessSystemUserRestrictions());
}
```

在 HSUM 中：

- 系统用户没有 `FLAG_FULL`，因此不能运行面向用户的 Activity
- 一个带有 `FLAG_MAIN` 的“主用户”作为设备所有者的人类身份
- 第一个可切换用户在启动后进入前台
- 系统用户保持运行但不可见

此模式主要用于汽车平台，其中“设备”是汽车的信息娱乐系统，系统用户管理车辆级服务，而各个人类用户（驾驶员、乘客）拥有自己的资料。

### 31.8.8 多显示设备多用户（MUMD）

在具有多个屏幕的汽车设备上，不同用户可以同时在不同的显示屏上可见：

```mermaid
graph TB
    subgraph "Car with Multiple Displays"
        MAIN["Main Display<br/>Driver: User 10"]
        REAR1["Rear Display 1<br/>Passenger: User 12"]
        REAR2["Rear Display 2<br/>Passenger: User 13"]
        CLUSTER["Cluster Display<br/>System Info"]
    end

    UVM[UserVisibilityMediator] --> MAIN
    UVM --> REAR1
    UVM --> REAR2

    style MAIN fill:#e3f2fd
    style REAR1 fill:#e8f5e9
    style REAR2 fill:#fff3e0
```

`UserVisibilityMediator` 跟踪用户到显示屏的分配：

```java
// From UserVisibilityMediator.java
// MUMD mode maintains:
// - mUsersAssignedToDisplays: SparseIntArray (userId -> displayId)
// - mExtraDisplaysAssignedToUsers: reverse mapping
// - Visibility queries check both foreground user and display assignments
```

MUMD 模式扩展了可见性概念：

- `isUserVisible(userId)`：如果用户在前台或分配到任何显示屏，则为 True
- `isUserVisible(userId, displayId)`：如果用户分配到该特定显示屏，则为 True
- `getVisibleUsers()`：返回当前在任何显示屏上可见的所有用户

### 31.8.9 用户数据持久化格式

每个用户的 XML 文件包含完整的用户状态：

```xml
<?xml version="1.0" encoding="utf-8"?>
<user
    id="11"
    serialNumber="14"
    flags="0x00001020"
    type="android.os.usertype.profile.MANAGED"
    created="1700000000000"
    lastLoggedIn="1700100000000"
    lastLoggedInFingerprint="google/pixel8/pixel8:14/..."
    lastEnteredForeground="0"
    profileGroupId="0"
    profileBadge="0">
    <name>Work</name>
    <restrictions>
        <entry key="no_wallpaper" type="b">true</entry>
        <entry key="no_bluetooth_sharing" type="b">true</entry>
    </restrictions>
    <device_policy_local_restrictions />
    <device_policy_global_restrictions />
    <userProperties>
        <!-- Properties serialized from UserProperties -->
    </userProperties>
    <ignorePrepareStorageErrors>false</ignorePrepareStorageErrors>
</user>
```

限制值类型：

- `"b"` = 布尔值
- `"s"` = 字符串
- `"i"` = 整数
- `"sa"` = 字符串数组
- `"B"` = Bundle
- `"BA"` = Bundle 数组

### 31.8.10 用户版本迁移

用户数据格式随着 Android 版本的演进而演变。当前版本为 11：

```java
// From UserManagerService.java
private static final int USER_VERSION = 11;
```

当设备更新时，`UserManagerService` 为每个版本步骤运行迁移逻辑（例如，添加新字段，将用户类型从旧的基于 `FLAG` 的系统转换为现代的 `userType` 字符串系统）。

### 31.8.11 资料关联与解析

当系统服务需要将用户解析为其“有效”用户时（例如，用于内容访问），它们使用资料组解析：

```java
// getProfileParentId resolves a profile to its parent
// For user 0 (not a profile): returns 0
// For work profile 11 (parent=0): returns 0
// For private profile 12 (parent=0): returns 0
```

这对于像 `ContentProvider` 这样的服务至关重要，其中资料可能需要通过跨资料内容 URI 访问父用户的内容（反之亦然）。

### 31.8.12 访客用户重置

访客用户具有特殊的重置行为。当访客用户退出（切换离开）时：

1. 如果访客是临时的（`FLAG_EPHEMERAL`），则标记为要移除
2. 预先创建一个新访客来替换它
3. 当旧访客的进程停止时，其数据被清除
4. 下次有人选择“访客”时，他们将获得预先创建好的新访客

```java
// From UserManagerService.java
private static final String ATTR_GUEST_TO_REMOVE = "guestToRemove";
```

`guestToRemove` 属性标记一个应在停止运行后被销毁的访客。这确保了每次访客会话都有一个干净的开始，同时避免了在切换期间创建新用户的延迟。

### 31.8.13 用户旅程日志记录

`UserJourneyLogger` 跟踪用户管理操作的结果以用于遥测：

```java
// From UserJourneyLogger.java — journey IDs map onto the
// USER_LIFECYCLE_JOURNEY_REPORTED statsd atom rather than being literal ints.
public static final int USER_JOURNEY_UNKNOWN =
        FrameworkStatsLog.USER_LIFECYCLE_JOURNEY_REPORTED__JOURNEY__UNKNOWN;
public static final int USER_JOURNEY_USER_SWITCH_FG = ...;
public static final int USER_JOURNEY_USER_SWITCH_UI = ...;
public static final int USER_JOURNEY_USER_START = ...;
public static final int USER_JOURNEY_USER_CREATE = ...;
public static final int USER_JOURNEY_USER_STOP = ...;
public static final int USER_JOURNEY_USER_REMOVE = ...;
public static final int USER_JOURNEY_GRANT_ADMIN = ...;
public static final int USER_JOURNEY_REVOKE_ADMIN = ...;
public static final int USER_JOURNEY_USER_LIFECYCLE = ...;
public static final int USER_JOURNEY_PROMOTE_MAIN_USER = ...;
public static final int USER_JOURNEY_DEMOTE_MAIN_USER = ...;
public static final int USER_JOURNEY_USER_LOGOUT = ...;

// Error codes
public static final int ERROR_CODE_UNSPECIFIED = 0;
public static final int ERROR_CODE_INCOMPLETE_OR_TIMEOUT = 2;
public static final int ERROR_CODE_ABORTED = 3;
public static final int ERROR_CODE_NULL_USER_INFO = 4;
public static final int ERROR_CODE_USER_ALREADY_AN_ADMIN = 5;
public static final int ERROR_CODE_USER_IS_NOT_AN_ADMIN = 6;
public static final int ERROR_CODE_INVALID_USER_TYPE = 7;
public static final int ERROR_CODE_USER_IS_LAST_ADMIN = 8;
```

每个旅程常量是 `FrameworkStatsLog` 原子枚举值的别名，因此整数由 statsd 原子定义拥有，而非硬编码在日志记录器中。集合涵盖了用户切换（前台和 UI 发起）、启动、创建、停止、移除、管理员授予/撤销、主用户提升/降级以及登出。这些旅程记录到 `FrameworkStatsLog` 中，用于设备健康监控和聚合分析。

### 31.8.14 公共资料（Communal Profile）

公共资料是一个相对较新的概念，专为共享设备场景设计，其中多个人类用户需要访问公共应用和数据：

```java
// From UserTypeFactory.java
private static UserTypeDetails.Builder getDefaultTypeProfileCommunal() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_PROFILE_COMMUNAL)
            .setBaseType(FLAG_PROFILE)
            .setMaxAllowed(1)
            .setProfileParentRequired(false)  // Does NOT require a parent
            .setEnabled(UserManager.isCommunalProfileEnabled() ? 1 : 0)
            .setDefaultUserProperties(new UserProperties.Builder()
                    .setStartWithParent(false)
                    .setShowInLauncher(UserProperties.SHOW_IN_LAUNCHER_SEPARATE)
                    .setCredentialShareableWithParent(false)
                    .setAlwaysVisible(true));  // Visible to all users
}
```

公共资料的关键特征：

- 不需要父用户（与工作/私密资料不同）
- `alwaysVisible=true`：无论哪个用户在前台都可见
- `credentialShareableWithParent=false`：具有自己的独立凭据
- `startWithParent=false`：生命周期独立管理
- 每台设备最多一个

### 31.8.15 监督资料（Supervising Profile）

监督资料支持家长监督场景：

```java
// From UserTypeFactory.java
private static UserTypeDetails.Builder getDefaultTypeProfileSupervising() {
    return new UserTypeDetails.Builder()
            .setName(USER_TYPE_PROFILE_SUPERVISING)
            .setBaseType(FLAG_PROFILE)
            .setMaxAllowed(1)
            .setProfileParentRequired(false)
            .setLabels(R.string.profile_label_supervising)
            .setDefaultRestrictions(getDefaultSupervisingProfileRestrictions())
            .setDefaultSecureSettings(getDefaultNonManagedProfileSecureSettings())
            .setDefaultUserProperties(new UserProperties.Builder()
                    .setStartWithParent(false)
                    .setShowInLauncher(UserProperties.SHOW_IN_LAUNCHER_NO)
                    .setShowInSettings(UserProperties.SHOW_IN_SETTINGS_NO)
                    .setShowInQuietMode(UserProperties.SHOW_IN_QUIET_MODE_HIDDEN)
                    .setCredentialShareableWithParent(false)
                    .setAlwaysVisible(true));
}
```

值得注意的属性：

- 不显示在启动器或设置中（对被监督用户不可见）
- 始终对系统可见（用于监督执行）
- 默认携带 `DISALLOW_INSTALL_APPS`（`getDefaultSupervisingProfileRestrictions()`）

在 Android 17 中，该类型无条件注册：之前限制它的 `android.multiuser.allow_supervising_profile` 标志已被清理，因此 `getDefaultTypeProfileSupervising()` 不再调用 `setEnabled(...)`。

### 31.8.16 多用户对系统服务的影响

每个系统服务必须具有用户感知能力。常见模式如下：

**每个用户的状态：**
大多数服务维护一个以用户 ID 为键的 `SparseArray<ServiceState>`。

**用户生命周期回调：**
服务扩展 `SystemService` 并重写：
```java
@Override
public void onUserStarting(@NonNull TargetUser user) { ... }

@Override
public void onUserStopping(@NonNull TargetUser user) { ... }

@Override
public void onUserStopped(@NonNull TargetUser user) { ... }

@Override
public void onUserSwitching(@Nullable TargetUser from, @NonNull TargetUser to) { ... }
```

**Binder 身份：**
服务经常检查调用用户：
```java
int callingUserId = UserHandle.getCallingUserId();
```

并可能需要以特定用户身份运行：
```java
Context userContext = context.createContextAsUser(UserHandle.of(userId), 0);
```

**跨用户权限：**
系统级代码在访问另一个用户的数据之前检查 `INTERACT_ACROSS_USERS` 或 `INTERACT_ACROSS_USERS_FULL`。

### 31.8.17 最大用户限制

最大用户计数是设备可配置的。可切换用户的设备范围上限来自 `UserManager.getMaxSwitchableUsers()`：

```java
// Source: frameworks/base/core/java/android/os/UserManager.java
public static int getMaxSwitchableUsers() {
    return Math.max(1, SystemProperties.getInt("fw.max_users",
            Resources.getSystem().getInteger(R.integer.config_multiuserMaximumUsers)));
}
```

`UserTypeFactory` 从此推导出每种类型的默认上限，上限为比可切换预算少一个：

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/UserTypeFactory.java
private static int getDefaultMaxAllowedForSwitchableTypes() {
    return getMaxSwitchableUsers() - 1;
}
```

OEM 通过以下方式设置预算：

- `config_multiuserMaximumUsers` 资源覆盖层（通常：4-8）
- `fw.max_users` 系统属性（用于测试）

每种类型的限制也会执行——例如，只有 1 个访客、每个父用户只有 1 个私密资料、每个父用户只有 1 个工作资料（生产构建，通过 `getMaxManagedProfiles()`，除非在可调试构建上，否则返回 1）。

### 31.8.18 SystemUI 中的用户切换控制器

SystemUI 通过 `UserSwitcherController` 实现用户切换：

```mermaid
graph TB
    subgraph "SystemUI User Switcher"
        USC[UserSwitcherController]
        USC --> USERS["User Records<br/>from UserManager"]
        USC --> QS[Quick Settings Tile]
        USC --> LS[Lock Screen Selector]
        USC --> DIALOG[Full-Screen Dialog]
    end

    UMS[UserManagerService] -->|"getUsers()"| USC
    AM[ActivityManager] -->|"switchUser()"| SWITCH[User Switch]
    USC --> AM
```

控制器监听：

- `ACTION_USER_ADDED` / `ACTION_USER_REMOVED`：更新用户列表
- `ACTION_USER_SWITCHED`：更新当前用户指示器
- `ACTION_USER_INFO_CHANGED`：更新用户名/头像

### 31.8.19 安全模型总结

```mermaid
graph TB
    subgraph "User A (UID range 0-99999)"
        APP_A1[App1: UID 10045]
        APP_A2[App2: UID 10128]
        DATA_A[/data/user/0/]
    end

    subgraph "User B (UID range 1000000-1099999)"
        APP_B1[App1: UID 1010045]
        APP_B2[App2: UID 1010128]
        DATA_B[/data/user/10/]
    end

    APP_A1 -.->|"Cannot access"| DATA_B
    APP_B1 -.->|"Cannot access"| DATA_A

    KERNEL["Linux Kernel<br/>UID-based access control"] --> APP_A1
    KERNEL --> APP_A2
    KERNEL --> APP_B1
    KERNEL --> APP_B2

    style KERNEL fill:#fff3e0
```

隔离保证：

1. **进程隔离：** 每个用户的应用使用不同的 UID 运行
2. **文件隔离：** 每个用户有单独的 `/data/user/<id>/` 目录
3. **加密隔离：** 每个用户有单独的 CE/DE 加密密钥
4. **网络隔离：** 网络策略可以按用户应用
5. **密钥库隔离：** 每个用户有独立的密钥库
6. **账户隔离：** AccountManager 维护每个用户的账户列表
7. **设置隔离：** 大多数 Settings.Secure 值是按用户的
8. **通知隔离：** 通知是按用户的
9. **剪贴板隔离：** 剪贴板内容是按用户的（有跨资料例外）

### 31.8.20 多用户对内容提供者的影响

内容提供者必须谨慎处理多用户访问：

```mermaid
graph TB
    subgraph "User 0 Process"
        APP0[App in User 0]
        CP0["ContentProvider<br/>authority: contacts<br/>User 0 instance"]
    end

    subgraph "User 10 Process"
        APP10[App in User 10]
        CP10["ContentProvider<br/>authority: contacts<br/>User 10 instance"]
    end

    APP0 --> CP0
    APP10 --> CP10
    APP0 -.->|"Cannot directly access"| CP10

    subgraph "Cross-Profile Access"
        CPCP["CrossProfileContentProvider<br/>Requires INTERACT_ACROSS_USERS"]
    end

    APP0 -->|"Special URI scheme"| CPCP --> CP10
```

每个内容提供者每个用户运行一个单独的实例。`content://` URI 方案本身不携带用户身份——系统根据调用进程的用户 ID 解析提供者实例。

对于跨资料访问（例如，个人拨号器中显示工作联系人）：

- 提供者必须配置为允许跨资料访问
- 调用应用需要 `INTERACT_ACROSS_USERS` 或类似的权限
- 使用特殊的 URI 方案（例如，`content://com.android.contacts/enterprise/...`）进行跨资料联系人解析

### 31.8.21 每个用户的设置

`Settings.Secure` 值按用户存储，而 `Settings.Global` 值是设备范围的：

```
/data/system/users/0/settings_secure.xml    # User 0 secure settings
/data/system/users/10/settings_secure.xml   # User 10 secure settings
/data/system/users/0/settings_system.xml    # User 0 system settings
/data/system/settings_global.xml            # Global settings (all users)
```

当代码调用 `Settings.Secure.getString()` 时，系统自动解析到调用用户的设置数据库。要访问另一个用户的设置：

```java
Settings.Secure.getStringForUser(contentResolver, key, userId);
```

### 31.8.22 多用户通知处理

通知是用户范围的。`NotificationManagerService` 为每个用户维护单独的通知列表：

- 每个用户的应用只能看到/解除自己的通知
- 切换用户时，通知阴影刷新以显示新用户的通知
- 资料通知（工作资料）出现在父用户的阴影中，并带有徽章指示器
- 当私人空间被锁定时，其通知被隐藏

### 31.8.23 多用户与设备管理

设备策略控制器（DPC）与多用户的交互：

```mermaid
graph TB
    subgraph "Device Owner"
        DO["Device Owner DPC<br/>Controls entire device<br/>Runs in user 0 or main user"]
    end

    subgraph "Profile Owner"
        PO["Profile Owner DPC<br/>Controls work profile only<br/>Runs in profile user 11"]
    end

    DO --> DEVICE_POLICY["Device-wide policies<br/>WiFi config, VPN, etc."]
    PO --> PROFILE_POLICY["Profile-specific policies<br/>App restrictions, password, etc."]

    DO -->|Can create| WP[Work Profile]
    PO -->|Manages| WP
```

设备策略可以是：

- **设备范围：** 由设备所有者应用，影响所有用户
- **资料特定：** 由资料所有者应用，仅影响该资料
- **继承：** 某些资料从父用户继承策略（由 `inheritDevicePolicy` 属性控制）

### 31.8.24 多用户与应用权限

每个用户有独立的运行时权限集：

```
User 0: Camera permission granted to com.example.app
User 10: Camera permission NOT granted to com.example.app
```

权限授予由 `PackageManagerService` 按用户存储。当应用在运行时请求权限时，对话框和授予/拒绝状态特定于当前用户。

`FLAG_PERMISSION_GRANTED_BY_DEFAULT` 和 `FLAG_PERMISSION_GRANTED_BY_ROLE` 标志也按用户操作，确保基于角色的权限反映每个用户的配置。

### 31.8.25 多用户与安装器

当用户创建新用户（或资料）时，`PackageManagerService` 必须决定安装哪些包。过程如下：

1. **枚举系统包：** `/system/app/` 和 `/system/priv-app/` 中的所有包都是候选
2. **应用用户类型允许列表：** 检查 `UserSystemPackageInstaller` 以获取类型特定的包含/排除
3. **安装选定包：** 创建每个用户的包数据目录
4. **跳过用户安装的包：** 仅自动安装系统包；不会复制其他用户的用户安装应用

对于资料，还会进行额外过滤：

- 工作资料获得与企业相关的系统应用
- 克隆资料继承父用户已安装应用的子集
- 私密资料获得完整的系统包集

### 31.8.26 多用户与进程管理

`ActivityManagerService` 以用户感知的方式管理进程生命周期：

```mermaid
graph TB
    subgraph "Foreground User (Priority: High)"
        FG_PROC[Foreground app processes]
        FG_SVC[Visible services]
        FG_BG[Background processes]
    end

    subgraph "Background User (Priority: Lower)"
        BG_PROC[Cached processes]
        BG_SVC[Background services]
    end

    subgraph "Profile (Same priority as parent)"
        PROF_PROC[Profile app processes]
        PROF_SVC[Profile services]
    end

    LMKD[Low Memory Killer] -->|"Kill background user first"| BG_PROC
    LMKD -->|"Then foreground user's cached"| FG_BG
```

进程优先级考虑：

- 前台用户的进程获得最高的 OOM 调整优先级
- 后台用户的进程优先级降低（更高的 OOM 分数）
- 资料进程与它们的父用户共享优先级
- 当内存不足时，首先杀死后台用户进程
- 用户切换时，前一个用户的进程可能会被强制停止（可通过 `config_freeformWindowStopsProcessOnSwitch` 或类似设置配置）

### 31.8.27 多用户启动序列

```mermaid
sequenceDiagram
    participant INIT as init / zygote
    participant SS as SystemServer
    participant UMS as UserManagerService
    participant AM as ActivityManagerService
    participant APPS as User 0 Apps

    INIT->>SS: Start system_server
    SS->>UMS: Initialize (read userlist.xml)
    SS->>AM: systemReady()

    Note over AM: Start user 0 (system user)
    AM->>UMS: User 0 starting

    Note over AM: Unlock DE storage
    AM->>APPS: ACTION_LOCKED_BOOT_COMPLETED (user 0)

    Note over AM: User enters credential
    Note over AM: Unlock CE storage
    AM->>APPS: ACTION_BOOT_COMPLETED (user 0)

    Note over AM: Start profiles of user 0
    loop For each profile with startWithParent=true
        AM->>UMS: Start profile
        AM->>APPS: Lifecycle broadcasts for profile
    end

    alt Headless System User Mode
        Note over AM: Start main human user (user 10)
        AM->>AM: switchUser(10)
    end
```

### 31.8.28 多用户与密钥库

Android 密钥库为每个用户维护独立的密钥命名空间：

- 每个用户有独立的密钥库守护进程命名空间
- 用户 0 的应用生成的密钥对用户 10 的应用不可访问
- CE 绑定的密钥仅在用户 CE 存储解锁时可用
- 工作资料密钥与个人密钥分开，即使它们共享同一设备

这种隔离对于以下方面至关重要：

- 每个用户独立的生物识别注册
- 独立的凭据存储（密码、证书）
- DPC 的工作资料证书管理
- 私人空间密钥隔离

### 31.8.29 多用户测试策略

测试多用户场景需要特定的方法：

**仪器化测试：**
```java
@Test
public void testCrossProfileAccess() {
    // Create a managed profile
    UserInfo profile = userManager.createProfileForUser(
            "Test Work", USER_TYPE_PROFILE_MANAGED, 0, 0);

    // Install test app in profile
    // Verify data isolation
    // Verify cross-profile intent filters

    // Clean up
    userManager.removeUser(profile.id);
}
```

**CTS 测试：**
`android.multiuser.cts` 包包含全面的测试：

- `UserVisibilityTest` —— 测试所有可见性模式
- `UserManagerTest` —— 核心用户管理操作
- `CrossProfileTest` —— 跨资料通信

**手动测试：**
```bash
# Create test users and profiles quickly
adb shell pm create-user "Test1" && \
adb shell pm create-user --profileOf 0 --managed "Work"

# Run a test scenario
adb shell am instrument -w -e class \
    com.android.cts.multiuser.UserManagerTest \
    com.android.cts.multiuser/androidx.test.runner.AndroidJUnitRunner

# Clean up
adb shell pm list users | grep -o "UserInfo{[0-9]*" | \
    grep -v "UserInfo{0" | grep -o "[0-9]*" | \
    xargs -I {} adb shell pm remove-user {}
```

### 31.8.30 已知限制与边缘情况

1. **最大用户数：** 受限于 `PER_USER_RANGE`（100,000）和 `MAX_USER_ID`。实际受限于存储和内存。
2. **用户切换延迟：** 切换用户需要 2-10 秒，取决于设备性能、应用数量以及目标用户是否需要启动。
3. **每个父用户的资料数量：** 大多数资料类型限制每个父用户 1 个。工作资料在生产环境中允许 1 个，在调试构建上可更多。
4. **跨资料数据泄露：** 尽管有隔离，某些系统数据（例如 Wi-Fi 网络、蓝牙配对）跨用户共享。这是为了可用性而设计的，但在企业部署中可能是一个问题。
5. **后台用户资源消耗：** 同时运行多个用户（例如 MUMD 模式）会消耗大量 RAM 和 CPU。后台用户可能会被节流或停止以节省资源。
6. **加密密钥管理：** 每个用户的 CE 密钥必须安全托管。如果用户忘记其凭据，CE 数据将永久不可访问（出于安全考虑的设计）。
7. **应用兼容性：** 并非所有应用都能正确处理多用户。单例内容提供者、全局共享首选项以及带有硬编码路径的原生代码可能会在多用户环境中引起问题。

---
## 31.9 Android 17 多用户变更

Android 17 并未重新设计多用户架构，但加固并清理了若干角落：「无头系统用户（Headless System User, HSU）」成为一等受管身份，「私密空间（Private Space）」和「监督配置文件（Supervising profile）」移除了开发特性标志，新增了两个用户限制，并重塑了用户类型查询API。本节汇总了涉及本章前面所述类的变更，每一项均对照 Android 17 源码核实。

### 31.9.1 无头系统用户应用管理

在无头系统用户模式下，系统用户（user 0）并非人类用户，但在汽车及其他 HSUM 设备上仍会运行应用。Android 17 使这些应用变得可管理且可见，而非匿名。`getDefaultTypeSystemHeadless()` 现在有条件地为无头系统用户类型附加徽章、活动白名单以及白名单模式：

```java
// Source: frameworks/base/services/core/java/com/android/server/pm/UserTypeFactory.java
private static UserTypeDetails.Builder getDefaultTypeSystemHeadless() {
    final UserTypeDetails.Builder builder = new UserTypeDetails.Builder()
            .setName(USER_TYPE_SYSTEM_HEADLESS)
            .setBaseType(FLAG_SYSTEM)
            .setDefaultUserInfoPropertyFlags(FLAG_PRIMARY
                    | (android.multiuser.Flags.hsuNotAdmin() ? 0 : FLAG_ADMIN))
            .setMaxAllowed(1)
            .setDefaultRestrictions(getDefaultHeadlessSystemUserRestrictions());

    if (android.multiuser.Flags.hsuAllowlistActivities()) {
        builder.setActivitiesAllowlist(
                com.android.internal.R.array.hsu_allowlist_activities);
        builder.setActivitiesAllowlistMode(Resources.getSystem().getInteger(
                com.android.internal.R.integer.config_hsuActivitiesAllowlistMode));
    }
    if (android.multiuser.Flags.hsuAppManagement()) {
        builder.setIconBadge(com.android.internal.R.drawable.ic_hsu_icon_badge)
                .setBadgePlain(com.android.internal.R.drawable.ic_hsu_badge)
                .setBadgeNoBackground(
                        com.android.internal.R.drawable.ic_hsu_badge_no_background)
                .setBadgeLabels(com.android.internal.R.string.hsu_label_badge)
                .setBadgeColors(com.android.internal.R.color.transparent)
                .setDarkThemeBadgeColors(com.android.internal.R.color.transparent);
    }
    return builder;
}
```

由此产生三种行为，每种行为各自位于对应的 `android.multiuser.Flags` 门控之后：

- **`hsuAppManagement()`** 为 HSU 应用赋予徽章，使其在“设置”中视觉上可区分（徽章资源为 `ic_hsu_*`）。它们配置的 `setActivitiesAllowlist`/`setActivitiesAllowlistMode` 字段可通过 `UserTypeDetails` 上的 `getActivitiesAllowlist()`/`getActivitiesAllowlistMode()` 读取。
- **`hsuAllowlistActivities()`** 通过 `hsu_allowlist_activities` 数组和 `config_hsuActivitiesAllowlistMode` 限制无头系统用户可启动的活动。
- **`hsuNotAdmin()`** 从无头系统用户中移除 `FLAG_ADMIN`，因此 HSU 不再隐含为管理员用户。

HSU 通知在 SystemUI 侧也获得了专用处理：新的 `HsuCoordinator`（位于 `frameworks/base/packages/SystemUI/src/com/android/systemui/statusbar/notification/collection/coordinator/HsuCoordinator.kt`）会过滤或白名单来自无头系统用户的通知。

`getDefaultHeadlessSystemUserRestrictions()` 基线还会添加 `DISALLOW_MODIFY_ACCOUNTS`，因此无头系统用户无法添加或修改账户。

Android 17 HSU 选项如何叠加到无头系统用户类型之上：

```mermaid
graph TB
    HSU["USER_TYPE_SYSTEM_HEADLESS<br/>user 0, FLAG_SYSTEM"]

    HSU --> NOTADMIN{"hsuNotAdmin()"}
    NOTADMIN -->|true| DROP["Drop FLAG_ADMIN<br/>HSU is not admin"]
    NOTADMIN -->|false| KEEP["Keep FLAG_ADMIN"]

    HSU --> APPMGMT{"hsuAppManagement()"}
    APPMGMT -->|true| BADGE["ic_hsu_* badge<br/>visible in Settings"]

    HSU --> ALLOWACT{"hsuAllowlistActivities()"}
    ALLOWACT -->|true| ALLOW["hsu_allowlist_activities<br/>+ allowlist mode"]

    style HSU fill:#e3f2fd
    style DROP fill:#fce4ec
    style BADGE fill:#e8f5e9
    style ALLOW fill:#fff3e0
```

### 31.9.2 新增用户限制

Android 17 新增了两个用户限制，两者均定义在 `frameworks/base/core/java/android/os/UserManager.java` 中：

| 限制（Restriction） | 字符串键（String key） | 效果（Effect） |
|---|---|---|
| `DISALLOW_ADD_GUEST` | `no_add_guest` | 该用户无法创建访客用户 |
| `DISALLOW_TASK_CONTINUITY_HANDOFF` | `no_task_continuity_handoff` | 阻止该用户的跨设备任务连续性（交接） |

`DISALLOW_ADD_GUEST` 补充了现有的 `DISALLOW_ADD_USER` 和 `DISALLOW_ADD_PRIVATE_PROFILE`（`no_add_private_profile`）控制，为设备策略提供专门禁止创建访客的方式。这两个新键均已注册到 `UserManager` 限制的 `@StringDef`/`@interface` 集合中，因此它们会像其他限制一样通过 `setUserRestriction()` 以及 `updateUserRestrictionsInternalLR()` 中的合并逻辑流转。

### 31.9.3 私密空间与监督配置文件标志清理

在 Android 17 周期中，两种配置文件类型移除了开发门控：

- **私密空间（Private Space）。** `UserManager` 上的 `isPrivateProfileEnabled()` 辅助方法已被移除（参见 §31.5.1）。私密配置文件类型的 `setEnabled(...)` 谓词现在直接通过 `getDefaultTypeProfilePrivate()` 使用 `android.multiuser.Flags.blockPrivateSpaceCreation()` 以及 `ActivityManager.isLowRamDeviceStatic()` 来表达，因此门控存在于用户类型工厂中而非独立 API 中。
- **监督配置文件（Supervising profile）。** 标志 `android.multiuser.allow_supervising_profile` 已被清理，`getDefaultTypeProfileSupervising()` 不再调用 `setEnabled(...)`（参见 §31.8.15）。因此监督配置文件在 Android 17 上无条件注册。

这些是标志清理变更：在早期版本中通过标志推出的功能现在成为基线，已废弃的标志及其辅助 API 被移除。

### 31.9.4 用户类型查询 API

`UserManager.isUserTypeEnabled(String)` 已被弃用，取而代之的是 `isUserTypeSupported(String)`：

```java
// Source: frameworks/base/core/java/android/os/UserManager.java
public boolean isUserTypeSupported(@NonNull String userType) { ... }

/** @deprecated use {@link #isUserTypeSupported(String)} instead. */
@Deprecated
@FlaggedApi(android.multiuser.Flags.FLAG_QUERY_USER_TYPE_SUPPORTED)
public boolean isUserTypeEnabled(@NonNull String userType) {
    return isUserTypeSupported(userType);
}
```

重命名（由 `android.multiuser.Flags.queryUserTypeSupported()` 门控）反映出调用者实际问的是设备是否*支持*某种用户类型，而非临时是否“启用”。已弃用的方法仅转发到新方法。

### 31.9.5 多用户多显示器（MUMD）改进

`UserVisibilityMediator` 仲裁的三种可见性模式在 Android 17 上名称和含义均未改变（已在仲裁器的类文档中核实）：

- **SUSD**（单用户单显示器，Single User on Single Display）用于手机和平板，
- **MUMD**（多用户多显示器，Multiple Users on Multiple Displays）用于汽车上的并发用户，
- **MUPAND**（多乘客无驾驶员，MUltiple PAssengers, No Driver），无驾驶员的汽车扩展。

Android 17 在本领域的工作主要集中在汽车侧而非仲裁器本身：一个构建标志（`RELEASE_CAR_SYS_EXP_MUMD_SCALABLE_UI_DRIVER`）推进了面向 MUMD 并发用户设备的可扩展 UI（ScalableUI）体验，并且多项 CTS 主机测试已更新，以便在 MUMD 硬件上作为乘客用户运行时跳过仅驾驶员行为。仲裁器继续通过 `mExtraDisplaysAssignedToUsers` 跟踪每个显示器的分配，并完全按照 §31.8.8 中所描述的方式回答 `isUserVisible(userId, displayId)` 查询。

---
## 31.10 动手试试

### 31.10.1 列出用户

```bash
# List all users with their details
adb shell pm list users

# More detailed output from UserManagerService
adb shell dumpsys user

# Just the user summary
adb shell cmd user list -v
```

输出示例：
```
Users:
  UserInfo{0:Owner:4c13} running
    Type: android.os.usertype.full.SYSTEM
    Flags: 0x00004c13 (ADMIN|PRIMARY|FULL|SYSTEM|MAIN)
    State: RUNNING_UNLOCKED
  UserInfo{10:Guest:4804} running
    Type: android.os.usertype.full.GUEST
    Flags: 0x00004804 (GUEST|FULL|EPHEMERAL)
    State: -
  UserInfo{11:Work profile:4030} running
    Type: android.os.usertype.profile.MANAGED
    Flags: 0x00004030 (MANAGED_PROFILE|PROFILE)
    profileGroupId: 0
    State: RUNNING_UNLOCKED
```

### 31.10.2 创建用户

```bash
# Create a secondary user
adb shell pm create-user "Test User"

# Create a guest
adb shell pm create-user --guest "Guest"

# Create a managed profile (work profile) for user 0
adb shell pm create-user --profileOf 0 --managed "Work"

# Create a private profile
adb shell cmd user create-profile-for --user-type android.os.usertype.profile.PRIVATE 0

# List available user types
adb shell cmd user list-user-types
```

### 31.10.3 切换用户

```bash
# Switch to user 10
adb shell am switch-user 10

# Check current foreground user
adb shell am get-current-user

# Check user switchability
adb shell cmd user report-user-switchability
```

### 31.10.4 管理个人资料（Profile）

```bash
# Enable quiet mode for a managed profile (user 11)
adb shell cmd user set-quiet-mode --enable 11

# Disable quiet mode (unlock)
adb shell cmd user set-quiet-mode --disable 11

# Check if a user is a profile
adb shell cmd user is-profile 11

# Get profile parent
adb shell cmd user get-profile-parent 11
```

### 31.10.5 用户限制

```bash
# Set a restriction on user 10
adb shell pm set-user-restriction --user 10 no_install_apps 1

# Clear a restriction
adb shell pm set-user-restriction --user 10 no_install_apps 0

# List restrictions for a user
adb shell dumpsys user | grep -A 20 "UserInfo{10"
```

常见限制：

| 限制项 | 效果 |
|---|---|
| `no_install_apps` | 无法安装应用 |
| `no_uninstall_apps` | 无法卸载应用 |
| `no_share_location` | 无法共享位置 |
| `no_outgoing_calls` | 无法拨打外呼电话 |
| `no_sms` | 无法发送短信 |
| `no_config_wifi` | 无法配置 WiFi |
| `no_remove_user` | 无法移除该用户 |
| `no_user_switch` | 无法从该用户切换出去 |

### 31.10.6 检查存储布局

```bash
# List per-user data directories
adb shell ls -la /data/user/

# CE storage for user 10
adb shell ls /data/user/10/

# DE storage for user 10
adb shell ls /data/user_de/10/

# User metadata files
adb shell ls /data/system/users/

# Read a user's XML metadata (requires root)
adb shell cat /data/system/users/10.xml
```

### 31.10.7 移除用户

```bash
# Remove user 10 (and all its profiles)
adb shell pm remove-user 10

# Force remove (even if currently running)
adb shell pm remove-user --set-ephemeral-if-in-use 10
```

### 31.10.8 监控用户事件

```bash
# Watch for user-related broadcasts
adb logcat -s ActivityManager | grep -i "user"

# Monitor UserManagerService logs
adb logcat -s UserManagerService

# Watch user state changes
adb logcat | grep -E "onUserStart|onUserStop|switchUser|UserState"
```

### 31.10.9 检查用户可见性

```bash
# List visible users
adb shell cmd user get-visible-users

# Check if a specific user is visible
adb shell cmd user is-visible 10

# Check what display a user is assigned to
adb shell cmd user get-main-display-for-user 10
```

### 31.10.10 私密空间操作

```bash
# Create Private Space profile
adb shell cmd user create-profile-for \
    --user-type android.os.usertype.profile.PRIVATE 0

# Lock private space (enable quiet mode)
adb shell cmd user set-quiet-mode --enable <private_user_id>

# Unlock private space
adb shell cmd user set-quiet-mode --disable <private_user_id>

# Check if Private Space is enabled on this device
adb shell getprop persist.sys.user.private_profile
```

### 31.10.11 无头系统用户模式测试

```bash
# Check if device is in headless system user mode
adb shell getprop ro.fw.mu.headless_system_user

# Emulate headless system user mode (requires reboot)
adb shell setprop persist.debug.fw.headless_system_user 1
adb reboot

# Check boot strategy
adb shell getprop persist.user.hsum_boot_strategy
```

### 31.10.12 用户类型检查

```bash
# List all registered user types
adb shell cmd user list-user-types

# Check a user's type
adb shell cmd user get-user-type 11

# Inspect user properties
adb shell dumpsys user | grep -A 30 "User properties"
```

### 31.10.13 性能监控

```bash
# Time user creation
adb shell cmd user create-user --timed "Performance Test"

# Monitor user start time
adb logcat -s SystemServerTiming | grep -i user

# Check user start/unlock timing
adb shell dumpsys user | grep -E "startRealtime|unlockRealtime"
```

### 31.10.14 多用户调试清单

调查多用户问题时，请按以下顺序检查：

1. **用户存在且类型正确：**
   ```bash
   adb shell pm list users
   adb shell cmd user get-user-type <userId>
   ```

2. **用户正在运行且已解锁：**
   ```bash
   adb shell am get-started-user-state <userId>
   ```

3. **个人资料组（Profile Group）正确：**
   ```bash
   adb shell dumpsys user | grep profileGroupId
   ```

4. **存储已准备好：**
   ```bash
   adb shell ls /data/user/<userId>/
   adb shell ls /data/user_de/<userId>/
   ```

5. **用户限制符合预期：**
   ```bash
   adb shell dumpsys user | grep -A 5 "Restrictions:"
   ```

6. **应用已安装：**
   ```bash
   adb shell pm list packages --user <userId>
   ```

7. **跨个人资料意图过滤器已配置：**
   ```bash
   adb shell dumpsys package intent-filter-verifiers
   ```

---
## 摘要

Android 的多用户系统是一个深度集成的框架，从 Linux 内核的 UID 隔离，经过系统服务，一直延伸到面向用户的 UI：

- **`UserManagerService`** 是核心授权组件，管理 `/data/system/users/` 中的用户元数据，执行限制策略，并协调用户生命周期事件

- **用户类型**在 `UserTypeFactory` 中定义，构建了一个类型安全、可扩展的系统。每个类别（完整用户、配置文件、系统用户）都具有自己的属性、限制、徽章和跨配置文件规则

- **配置文件**（工作、私人、克隆）在父用户的上下文中运行，共享同一个前台会话，但拥有独立的存储和进程身份

- **私密空间**新增了一个隐藏的、自管理的配置文件，具备自动锁定、入口点隐藏和强制认证功能——填补了工作配置文件与完全用户分离之间的空白

- **基于文件的加密**提供每用户 CE/DE 存储，确保数据在静止状态和解锁前均能隔离，`UserDataPreparer` 负责创建和销毁这些存储区域

- **用户切换**涉及 `ActivityManagerService`、`WindowManagerService` 以及所有感知用户的系统服务之间的协调操作，通过 `UserVisibilityMediator` 管理，该中介支持多种显示模式（SUSD、MUMD、MUPAND）

- **生命周期管理**遵循严格顺序：创建时准备存储，启动时经历锁定/解锁状态，停止时清理进程，移除时销毁存储——整个过程通过广播和生命周期监听器进行跟踪

多用户架构是 Android 最具渗透性的特性之一，几乎影响所有系统服务，并定义所有用户数据的安全边界。

---