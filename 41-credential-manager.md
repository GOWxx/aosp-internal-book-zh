# 第 41 章：凭据管理器与通行密钥（Credential Manager and Passkeys）

Android 14 引入的凭据管理器（Credential Manager）框架提供了一套统一的 API，用于管理用户凭据——密码、通行密钥（passkeys，基于 FIDO2/WebAuthn）、联合登录令牌（federated sign-in tokens）以及数字身份文档。它用一个可插拔的系统服务（system service）取代了碎片化的自动填充服务（autofill services）和专有登录 SDK（sign-in SDKs），该服务在请求应用与凭据提供者应用（credential provider apps）之间进行协调。

本章将完整追溯其架构：从面向客户端的 `CredentialManager` API，到系统服务、提供者会话（provider sessions）、选择界面（selection UI），以及提供者端的 `CredentialProviderService`。所有描述均基于 AOSP 真实源码，路径为 `frameworks/base/services/credentials/` 和 `frameworks/base/core/java/android/credentials/`。
## 41.1 Credential Manager 架构

### 41.1.1 问题陈述

在 Credential Manager 出现之前，凭据检索涉及多种互不关联的机制：

| 机制 | 限制 |
|---|---|
| `AccountManager` | 仅管理账户令牌；不支持标准化的通行密钥 |
| 自动填充框架（`AutofillService`） | 专为填充视图设计，不支持现代凭据类型 |
| FIDO2 库（Play Services） | 专有方案，AOSP 构建中不可用 |
| 第三方密码管理器 | 每个都需要独立的集成路径 |

应用需要针对密码、通行密钥和联合凭据调用不同的 API。用户必须分别配置每种机制。

### 41.1.2 设计目标

Credential Manager 围绕以下原则设计：

1. **统一的 API 表面**——一次调用即可检索任何类型的凭据
2. **可插拔的提供方**——任何应用都可以注册为凭据提供方
3. **系统介导的选择**——系统控制凭据选择器的 UI
4. **两阶段协议**——初始「begin」查询后执行用户选择的最终化
5. **按用户隔离**——每个 Android 用户拥有独立的提供方配置

### 41.1.3 高层架构

```mermaid
graph TB
    subgraph "Client App Process"
        CA[Client App]
        CM[CredentialManager API]
    end

    subgraph "system_server"
        CMS[CredentialManagerService]
        CMSI["CredentialManagerServiceImpl<br/>per-user, per-provider"]
        RS["RequestSession<br/>GetRequestSession / CreateRequestSession"]
        PS["ProviderSession<br/>ProviderGetSession / ProviderCreateSession"]
        RCS["RemoteCredentialService<br/>ServiceConnector"]
        CMUI[CredentialManagerUi]
        CDR[CredentialDescriptionRegistry]
    end

    subgraph "Provider App Process"
        CPS[CredentialProviderService]
        STORE["(Credential Store)"]
    end

    subgraph "UI Process"
        SEL[Credential Selector Activity]
    end

    CA --> CM
    CM -->|Binder IPC| CMS
    CMS --> CMSI
    CMS --> RS
    RS --> PS
    PS --> RCS
    RCS -->|Bind & Call| CPS
    CPS --> STORE
    RS --> CMUI
    CMUI --> SEL
    SEL -->|User Selection| RS
    CMS --> CDR

    style CMS fill:#e1f5fe
    style RS fill:#fff3e0
    style PS fill:#fff3e0
    style CPS fill:#e8f5e9
```

**源文件位置：**

| 组件 | 路径 |
|---|---|
| `CredentialManagerService` | `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialManagerService.java` |
| `CredentialManagerServiceImpl` | `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialManagerServiceImpl.java` |
| `RequestSession` | `frameworks/base/services/credentials/java/com/android/server/credentials/RequestSession.java` |
| `ProviderSession` | `frameworks/base/services/credentials/java/com/android/server/credentials/ProviderSession.java` |
| `RemoteCredentialService` | `frameworks/base/services/credentials/java/com/android/server/credentials/RemoteCredentialService.java` |
| `CredentialManagerUi` | `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialManagerUi.java` |
| `CredentialProviderService` | `frameworks/base/core/java/android/service/credentials/CredentialProviderService.java` |
| `Credential` | `frameworks/base/core/java/android/credentials/Credential.java` |

### 41.1.4 关键抽象

框架引入了多个抽象层，使得系统能够通过统一协议处理不同类型的凭据：

**Credential**——一个承载凭据数据的类型化容器。`Credential` 类（`frameworks/base/core/java/android/credentials/Credential.java`）携带一个类型字符串和一个 `Bundle` 数据：

```java
// From Credential.java
public final class Credential implements Parcelable {
    public static final String TYPE_PASSWORD_CREDENTIAL =
            "android.credentials.TYPE_PASSWORD_CREDENTIAL";

    private final String mType;
    private final Bundle mData;
}
```

特定凭据类型通过字符串常量标识：

| 类型常量 | 凭据类型 |
|---|---|
| `TYPE_PASSWORD_CREDENTIAL` | 用户名/密码对 |
| `"androidx.credentials.TYPE_PUBLIC_KEY_CREDENTIAL"` | 通行密钥（FIDO2/WebAuthn） |
| `"com.credman.IdentityCredential"` | 数字身份文档 |
| 自定义类型字符串 | 提供方定义的凭据 |

**CredentialOption**——指定客户端应用请求的内容。每个选项携带一个类型、检索数据（`Bundle`）和候选查询数据。

**CredentialProviderInfo**——已安装凭据提供方的元数据，包括其 `ComponentName`、能力（支持的凭据类型）以及是否为系统提供方。

### 41.1.5 两阶段协议

一个根本性的设计选择是在 system_server 和凭据提供方之间进行两阶段通信：

```mermaid
sequenceDiagram
    participant App as Client App
    participant CMS as CredentialManagerService
    participant Prov as CredentialProviderService
    participant UI as Selector UI

    App->>CMS: getCredential(request)
    Note over CMS: Phase 1: Begin (Query)
    CMS->>Prov: onBeginGetCredential(beginRequest)
    Prov-->>CMS: BeginGetCredentialResponse<br/>(credential entries, auth actions)

    CMS->>UI: Show credential selector
    UI-->>CMS: User selects an entry

    Note over CMS: Phase 2: Finalize
    CMS->>Prov: PendingIntent fires provider Activity
    Note over Prov: Provider retrieves full credential
    Prov-->>CMS: GetCredentialResponse(credential)
    CMS-->>App: GetCredentialResponse
```

**阶段 1（Begin/Query）**：系统向每个启用的提供方发送 `BeginGetCredentialRequest`。提供方响应轻量级元数据——描述可用凭据的凭据条目、如果提供方被锁定则提供认证操作，以及可选的远程条目。此时不交换实际的凭据数据。

**阶段 2（Finalize）**：用户在系统 UI 中选择一个条目后，系统触发该条目附带的 `PendingIntent`。提供方的 Activity 检索完整的凭据（可能经过生物识别验证），并通过 `Activity.setResult()` 返回。

这种两阶段方法具有重要的安全特性：

- 在用户明确选择之前，凭据材料永远不会加载到内存中
- 系统从不持有原始凭据；它仅作为元数据的中介
- 提供方可以在暴露数据之前要求认证（解锁、生物识别）

### 41.1.6 服务注册和发现

Credential Manager 在 `SystemServer` 启动期间注册为系统服务：

```java
// From CredentialManagerService.java
@Override // from SystemService
public void onStart() {
    publishBinderService(CREDENTIAL_SERVICE, new CredentialManagerServiceStub());
}
```

服务名称为 `Context.CREDENTIAL_SERVICE`，因此可以通过以下方式访问：

```java
CredentialManager cm = context.getSystemService(CredentialManager.class);
```

---
## 41.2 CredentialManagerService

### 41.2.1 服务层次结构

`CredentialManagerService` 继承自 `AbstractMasterSystemService`，这是管理每用户（per-user）子服务的框架模式。类层次结构如下：

```mermaid
classDiagram
    class SystemService {
        +onStart()
        +onUserStopped()
    }
    class AbstractMasterSystemService {
        #newServiceListLocked()
        #getServiceListForUserLocked()
        #mLock : Object
    }
    class CredentialManagerService {
        -mSystemServicesCacheList : SparseArray
        -mRequestSessions : SparseArray
        -mSessionManager : SessionManager
        +onStart()
    }
    class CredentialManagerServiceImpl {
        -mInfo : CredentialProviderInfo
        +initiateProviderSessionForRequestLocked()
        +isServiceCapableLocked()
    }

    SystemService <|-- AbstractMasterSystemService
    AbstractMasterSystemService <|-- CredentialManagerService
    CredentialManagerService "1" --> "*" CredentialManagerServiceImpl : manages per-user
```

**源码位置：** `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialManagerService.java`

### 41.2.2 构造函数与设置解析器

构造函数连接了基于设置的提供者解析逻辑：

```java
// From CredentialManagerService.java (line ~130)
public CredentialManagerService(@NonNull Context context) {
    super(
            context,
            new SecureSettingsServiceNameResolver(
                    context, Settings.Secure.CREDENTIAL_SERVICE,
                    /* isMultipleMode= */ true),
            null,
            PACKAGE_UPDATE_POLICY_REFRESH_EAGER);
    mContext = context;
}
```

关键参数：

| 参数 | 作用 |
|---|---|
| `Settings.Secure.CREDENTIAL_SERVICE` | 存储已启用提供者组件名称的设置键 |
| `isMultipleMode=true` | 允许多个并发提供者（不同于自动填充的单提供者模型） |
| `PACKAGE_UPDATE_POLICY_REFRESH_EAGER` | 包变更时立即重建提供者列表 |

已启用的提供者以冒号分隔的扁平化 `ComponentName` 字符串形式存储在 `Settings.Secure.CREDENTIAL_SERVICE` 中。另一个设置 `Settings.Secure.CREDENTIAL_SERVICE_PRIMARY` 用于跟踪哪些提供者属于「主要提供者（primary）」（即凭证创建时优先使用的提供者）。

### 41.2.3 系统提供者与用户可配置提供者

该服务维护两类提供者：

```mermaid
graph LR
    subgraph "Per-User Provider Lists"
        UC["User-Configurable Providers<br/>from Settings.Secure.CREDENTIAL_SERVICE"]
        SP["System Providers<br/>discovered via SYSTEM_SERVICE_INTERFACE"]
    end
    UC --> CONCAT[Concatenated List]
    SP --> CONCAT
    CONCAT --> RS[Used for Request Sessions]
```

**用户可配置提供者** 是用户在设置中显式启用的提供者。它们声明了标准的 `CredentialProviderService.SERVICE_INTERFACE` Intent 过滤器。

**系统提供者** 是 OEM 安装的提供者，声明了 `CredentialProviderService.SYSTEM_SERVICE_INTERFACE` Intent 过滤器。无论用户设置如何，它们始终可用。系统通过以下方式发现它们：

```java
// From CredentialManagerService.java
private List<CredentialManagerServiceImpl> constructSystemServiceListLocked(
        int resolvedUserId) {
    List<CredentialProviderInfo> serviceInfos =
            CredentialProviderInfoFactory.getAvailableSystemServices(
                    mContext, resolvedUserId,
                    /* disableSystemAppVerificationForTests= */ false,
                    new HashSet<>());
    // ... wrap each in CredentialManagerServiceImpl
}
```

### 41.2.4 请求会话管理

所有正在进行的凭证操作都通过请求会话（request sessions）按用户跟踪：

```java
// From CredentialManagerService.java
@GuardedBy("mLock")
private final SparseArray<Map<IBinder, RequestSession>> mRequestSessions =
        new SparseArray<>();
```

`SparseArray` 以用户 ID 为键。每个用户可以拥有多个并发请求会话（通过 `IBinder` 令牌标识）。会话在请求开始时添加，在请求完成或取消时移除：

```java
private void addSessionLocked(int userId, RequestSession session) {
    synchronized (mLock) {
        Map<IBinder, RequestSession> sessions = mRequestSessions.get(userId);
        if (sessions == null) {
            sessions = new HashMap<>();
            mRequestSessions.put(userId, sessions);
        }
        sessions.put(session.mRequestId, session);
    }
}
```

### 41.2.5 CredentialManagerServiceStub（Binder 接口）

内部类 `CredentialManagerServiceStub` 实现了 `ICredentialManager.Stub`，提供实际的 Binder 入口点。主要操作如下：

| 方法 | 作用 |
|---|---|
| `executeGetCredential()` | 检索现有凭证（密码、通行密钥） |
| `executeCreateCredential()` | 创建/保存新凭证 |
| `executePrepareGetCredential()` | 两步获取：先准备，再检索 |
| `getCandidateCredentials()` | 供自动填充使用，获取候选凭证 |
| `clearCredentialState()` | 清除提供者侧的状态（例如注销时） |
| `setEnabledProviders()` | 配置哪些提供者处于活动状态 |
| `getCredentialProviderServices()` | 列出可用提供者 |
| `isEnabledCredentialProviderService()` | 检查特定提供者是否已启用 |
| `registerCredentialDescription()` | 注册用于匹配的凭证描述 |

### 41.2.6 获取凭证流程（详细）

`executeGetCredential()` 方法编排了完整的获取流程：

```mermaid
sequenceDiagram
    participant Client as Client App
    participant Stub as CredentialManagerServiceStub
    participant GRS as GetRequestSession
    participant CMSI as CredentialManagerServiceImpl
    participant PGS as ProviderGetSession
    participant RCS as RemoteCredentialService
    participant Prov as CredentialProviderService
    participant UI as Selector UI

    Client->>Stub: executeGetCredential(request, callback)

    Note over Stub: Validate request, create session
    Stub->>GRS: new GetRequestSession(...)
    Stub->>CMSI: initiateProviderSessionForRequestLocked()
    CMSI->>PGS: createNewSession()
    PGS->>RCS: new RemoteCredentialService()

    Note over Stub: Invoke all provider sessions
    loop For each provider
        PGS->>RCS: onBeginGetCredential(beginRequest)
        RCS->>Prov: service.onBeginGetCredential()
        Prov-->>RCS: BeginGetCredentialResponse
        RCS-->>PGS: onProviderResponseSuccess()
        PGS-->>GRS: onProviderStatusChanged(CREDENTIALS_RECEIVED)
    end

    GRS->>GRS: isUiInvocationNeeded()?
    GRS->>UI: launchUiWithProviderData()
    UI-->>GRS: onUiSelection(entry)
    GRS->>PGS: onUiEntrySelected()

    Note over PGS: Fire PendingIntent for selected entry
    PGS-->>GRS: onFinalResponseReceived()
    GRS-->>Client: callback.onResponse(GetCredentialResponse)
```

代码中的逐步过程：

1. **请求验证和会话创建：**
```java
// CredentialManagerServiceStub.executeGetCredential()
final GetRequestSession session = new GetRequestSession(
        getContext(), mSessionManager, mLock, userId, callingUid,
        callback, request,
        constructCallingAppInfo(callingPackage, userId, request.getOrigin()),
        getEnabledProvidersForUser(userId),
        CancellationSignal.fromTransport(cancelTransport),
        timestampBegan);
addSessionLocked(userId, session);
```

2. **提供者会话启动：** 服务遍历所有已启用的提供者，并为每个能够处理该请求的提供者创建 `ProviderGetSession`：
```java
List<ProviderSession> providerSessions =
        initiateProviderSessions(session, request.getCredentialOptions()
                .stream().map(CredentialOption::getType).collect(Collectors.toList()));
```

3. **提供者调用：** 每个 `ProviderSession.invokeSession()` 绑定到远程提供者，并调用 `onBeginGetCredential`。

4. **响应聚合：** 当每个提供者响应时，会调用 `onProviderStatusChanged()`。当所有提供者都已响应且至少有一个提供者返回凭证时：
```java
// GetRequestSession.onProviderStatusChanged()
if (!isAnyProviderPending()) {
    if (isUiInvocationNeeded()) {
        getProviderDataAndInitiateUi();
    } else {
        respondToClientWithErrorAndFinish(
                GetCredentialException.TYPE_NO_CREDENTIAL, "No credentials available");
    }
}
```

5. **UI 展示与用户选择：** 系统 UI 展示聚合后的凭证。用户选择后，`onUiSelection()` 将路由到相应的 `ProviderSession`。

6. **最终凭证交付：** 提供者的 `PendingIntent` 解析完整凭证，并通过 `onFinalResponseReceived()` 流回客户端。

### 41.2.7 创建凭证流程

创建流程遵循类似模式，但使用 `CreateRequestSession` 和 `ProviderCreateSession`：

```mermaid
sequenceDiagram
    participant App as Client App
    participant CMS as CredentialManagerService
    participant CRS as CreateRequestSession
    participant Prov as CredentialProviderService
    participant UI as Selector UI

    App->>CMS: createCredential(request)
    CMS->>CRS: new CreateRequestSession(...)

    loop For each enabled provider
        CMS->>Prov: onBeginCreateCredential(beginRequest)
        Prov-->>CMS: BeginCreateCredentialResponse<br/>(CreateEntry items)
    end

    CRS->>UI: Show create entries
    UI-->>CRS: User selects provider
    Note over CRS: Fire PendingIntent
    Prov-->>CRS: CreateCredentialResponse
    CRS-->>App: callback.onResponse()
```

创建流程的不同之处在于：

- 仅创建一个凭证（不是从多个中选择）
- 响应包含 `CreateEntry` 项，每个愿意保存的提供者一个
- UI 中高亮显示主要提供者，由 `Settings.Secure.CREDENTIAL_SERVICE_PRIMARY` 决定

### 41.2.8 权限模型

凭证管理器强制执行以下权限：

| 权限 | 要求场景 |
|---|---|
| `CREDENTIAL_MANAGER_SET_ORIGIN` | 设置自定义来源（用于发起跨源请求的浏览器） |
| `CREDENTIAL_MANAGER_SET_ALLOWED_PROVIDERS` | 限制哪些提供者可以响应 |
| `WRITE_SECURE_SETTINGS` | 通过 `setEnabledProviders()` 配置已启用的提供者 |
| `QUERY_ALL_PACKAGES` 或 `LIST_ENABLED_CREDENTIAL_PROVIDERS` | 列出可用提供者 |
| `PROVIDE_REMOTE_CREDENTIALS` | 提供远程/混合条目（仅限 OEM） |

来源（origin）对于 WebAuthn/通行密钥（passkey）操作至关重要，因为浏览器在此类操作中代表 Web 应用。只有特权调用方（通常是具有适当权限的浏览器）才能设置来源，提供者会使用该来源来验证依赖方（relying party）。

### 41.2.9 包生命周期处理

当提供者包被更新或删除时，服务会按用户做出响应：

```java
// CredentialManagerService.handlePackageRemovedMultiModeLocked()
protected void handlePackageRemovedMultiModeLocked(String packageName, int userId) {
    updateProvidersWhenPackageRemoved(new SettingsWrapper(mContext), packageName, userId);
    List<CredentialManagerServiceImpl> services = peekServiceListForUserLocked(userId);
    // ... collect services whose component belongs to packageName, then for each:
    //   removeServiceFromCache(serviceToBeRemoved, userId);
    //   removeServiceFromSystemServicesCache(serviceToBeRemoved, userId);
    //   CredentialDescriptionRegistry.forUser(userId)
    //       .evictProviderWithPackageName(serviceToBeRemoved.getServicePackageName());
}
```

`userId` 参数至关重要：在 Android 17 中，当启用了 `multi_user_fix_enabled` 标志时，`updateProvidersWhenPackageRemoved()` 会将 `CREDENTIAL_SERVICE` 和 `CREDENTIAL_SERVICE_PRIMARY` 设置写入**该用户**，而不是像遗留路径那样写入 `UserHandle.myUserId()`。这就是 41.8.2 节中讨论的多用户正确性修复。对于包更新，`CredentialManagerServiceImpl.handlePackageUpdateLocked()` 会重新验证提供者的清单和能力。

---
## 41.3 凭据提供程序（Credential Providers）

### 41.3.1 CredentialProviderService 约定（Contract）

凭据提供程序实现了抽象 `Service` 类 `CredentialProviderService`。提供程序必须处理三类回调：

```mermaid
classDiagram
    class CredentialProviderService {
        <<abstract>>
        +onBeginGetCredential(request, cancellation, callback)*
        +onBeginCreateCredential(request, cancellation, callback)*
        +onClearCredentialState(request, cancellation, callback)*
    }
    class PasswordManager {
        +onBeginGetCredential()
        +onBeginCreateCredential()
        +onClearCredentialState()
    }
    class PasskeyProvider {
        +onBeginGetCredential()
        +onBeginCreateCredential()
        +onClearCredentialState()
    }

    CredentialProviderService <|-- PasswordManager
    CredentialProviderService <|-- PasskeyProvider
```

**来源：** `frameworks/base/core/java/android/service/credentials/CredentialProviderService.java`

### 41.3.2 清单声明（Manifest Declaration）

提供程序通过 `AndroidManifest.xml` 进行注册：

```xml
<service
    android:name=".MyCredentialProvider"
    android:permission="android.permission.BIND_CREDENTIAL_PROVIDER_SERVICE"
    android:exported="true">

    <!-- Standard provider interface (user-configurable) -->
    <intent-filter>
        <action android:name="android.service.credentials.CredentialProviderService" />
    </intent-filter>

    <!-- Declare supported credential types in metadata -->
    <meta-data
        android:name="android.credentials.provider"
        android:resource="@xml/provider_config" />
</service>
```

元数据 XML 声明支持的凭据类型：

```xml
<!-- res/xml/provider_config.xml -->
<credential-provider xmlns:android="http://schemas.android.com/apk/res/android">
    <capabilities>
        <capability name="android.credentials.TYPE_PASSWORD_CREDENTIAL" />
        <capability name="androidx.credentials.TYPE_PUBLIC_KEY_CREDENTIAL" />
    </capabilities>
</credential-provider>
```

系统提供程序使用不同的 intent filter action：
```xml
<action android:name="android.service.credentials.system.CredentialProviderService" />
```

### 41.3.3 服务能力检查（Service Capability Checking）

在启动提供程序会话时，系统会检查每个提供程序是否支持所请求的凭据类型：

```java
// From CredentialManagerServiceImpl.java
@GuardedBy("mLock")
boolean isServiceCapableLocked(List<String> requestedOptions) {
    if (mInfo == null) {
        return false;
    }
    for (String capability : requestedOptions) {
        if (mInfo.hasCapability(capability)) {
            return true;
        }
    }
    return false;
}
```

只有具有匹配能力的提供程序才会被纳入请求会话。这样可以防止将密码请求发送到仅支持密钥的提供程序，反之亦然。

### 41.3.4 BeginGetCredentialRequest 和响应（Response）

"begin（开始）"阶段请求包含：

```mermaid
classDiagram
    class BeginGetCredentialRequest {
        -callingAppInfo : CallingAppInfo
        -beginGetCredentialOptions : List~BeginGetCredentialOption~
    }
    class BeginGetCredentialOption {
        -id : String
        -type : String
        -candidateQueryData : Bundle
    }
    class CallingAppInfo {
        -packageName : String
        -signingInfo : SigningInfo
        -origin : String
    }

    BeginGetCredentialRequest --> CallingAppInfo
    BeginGetCredentialRequest --> "*" BeginGetCredentialOption
```

响应描述了提供程序能够提供的内容：

```mermaid
classDiagram
    class BeginGetCredentialResponse {
        -credentialEntries : List~CredentialEntry~
        -actions : List~Action~
        -authenticationActions : List~Action~
        -remoteEntry : RemoteEntry
    }
    class CredentialEntry {
        -key : String
        -subkey : String
        -pendingIntent : PendingIntent
        -slice : Slice
    }
    class Action {
        -title : CharSequence
        -pendingIntent : PendingIntent
    }
    class RemoteEntry {
        -pendingIntent : PendingIntent
    }

    BeginGetCredentialResponse --> "*" CredentialEntry
    BeginGetCredentialResponse --> "*" Action
    BeginGetCredentialResponse --> RemoteEntry
```

**CredentialEntry（凭据条目）** —— 代表单个可用凭据（例如 "user@example.com password" 或 "Passkey for example.com"）。包含一个在选中时触发的 `PendingIntent`。

**Action（操作）** —— 提供程序希望展示的通用操作（例如 "管理密码"）。

**Authentication Action（身份验证操作）** —— 当提供程序的保管库（vault）被锁定时显示。选择该操作将启动提供程序的解锁流程。解锁后，提供程序通过 `EXTRA_BEGIN_GET_CREDENTIAL_RESPONSE` 返回实际的 `BeginGetCredentialResponse`。

**RemoteEntry（远程条目）** —— 用于混合/跨设备流程。仅从 OEM 配置的混合服务（hybrid service）中接受，通过以下方式检查：

```java
// From ProviderSession.java
protected boolean enforceRemoteEntryRestrictions(
        @Nullable ComponentName expectedRemoteEntryProviderService) {
    if (!mComponentName.equals(expectedRemoteEntryProviderService)) {
        Slog.w(TAG, "Remote entry being dropped as it is not from the service "
                + "configured by the OEM.");
        return false;
    }
    // Also verify PROVIDE_REMOTE_CREDENTIALS permission
}
```

### 41.3.5 RemoteCredentialService 连接（Connection）

`RemoteCredentialService` 扩展了 `ServiceConnector.Impl`，用于管理与每个提供程序的绑定生命周期：

```java
// From RemoteCredentialService.java
public class RemoteCredentialService
        extends ServiceConnector.Impl<ICredentialProviderService> {

    private static final long TIMEOUT_REQUEST_MILLIS = 3 * DateUtils.SECOND_IN_MILLIS;
    private static final long TIMEOUT_IDLE_SERVICE_CONNECTION_MILLIS =
            5 * DateUtils.SECOND_IN_MILLIS;
}
```

**关键超时：**

- **请求超时：** 3 秒。如果提供程序在 3 秒内未响应，则请求被取消，该提供程序被标记为失败。
- **空闲断开：** 5 秒。完成请求后，服务在空闲 5 秒后解除绑定。

连接使用带有 `orTimeout()` 的 `CompletableFuture`：

```java
// From RemoteCredentialService.onBeginGetCredential()
CompletableFuture<BeginGetCredentialResponse> connectThenExecute =
        postAsync(service -> {
            CompletableFuture<BeginGetCredentialResponse> getCredentials =
                    new CompletableFuture<>();
            service.onBeginGetCredential(request, new IBeginGetCredentialCallback.Stub() {
                @Override
                public void onSuccess(BeginGetCredentialResponse response) {
                    getCredentials.complete(response);
                }
                @Override
                public void onFailure(String errorType, CharSequence message) {
                    getCredentials.completeExceptionally(
                            new GetCredentialException(errorType, errorMsg));
                }
                // ...
            });
            return getCredentials;
        }).orTimeout(TIMEOUT_REQUEST_MILLIS, TimeUnit.MILLISECONDS);
```

错误处理涵盖以下几种失败模式：

| 错误 | 常量 | 处理方式 |
|---|---|---|
| 提供程序超时 | `ERROR_TIMEOUT` | 发送取消信号，提供程序标记为失败 |
| 提供程序异常 | `ERROR_PROVIDER_FAILURE` | 异常传播到会话 |
| 任务已取消 | `ERROR_TASK_CANCELED` | 确认取消 |
| Binder 死亡 | `binderDied()` | 调用 `onProviderServiceDied()` 回调 |
| 未知错误 | `ERROR_UNKNOWN` | 报告一般故障 |

### 41.3.6 ProviderSession 状态机（State Machine）

每个 `ProviderSession` 通过状态机跟踪其生命周期：

```mermaid
stateDiagram-v2
    [*] --> NOT_STARTED
    NOT_STARTED --> PENDING : invokeSession
    PENDING --> CREDENTIALS_RECEIVED : onProviderResponseSuccess<br/>has credentials
    PENDING --> SAVE_ENTRIES_RECEIVED : onProviderResponseSuccess<br/>create flow
    PENDING --> EMPTY_RESPONSE : onProviderResponseSuccess<br/>no credentials
    PENDING --> CANCELED : cancelProviderRemoteSession
    PENDING --> SERVICE_DEAD : onProviderServiceDied

    CREDENTIALS_RECEIVED --> COMPLETE : onUiEntrySelected<br/>final response
    CREDENTIALS_RECEIVED --> NO_CREDENTIALS_FROM_AUTH_ENTRY : auth entry empty
    SAVE_ENTRIES_RECEIVED --> COMPLETE : onUiEntrySelected

    COMPLETE --> [*]
    CANCELED --> [*]
    SERVICE_DEAD --> [*]
    EMPTY_RESPONSE --> [*]
```

状态检查用于决定何时调用 UI：

```java
// From ProviderSession.java
public static boolean isUiInvokingStatus(Status status) {
    return status == Status.CREDENTIALS_RECEIVED
            || status == Status.SAVE_ENTRIES_RECEIVED
            || status == Status.NO_CREDENTIALS_FROM_AUTH_ENTRY;
}

public static boolean isStatusWaitingForRemoteResponse(Status status) {
    return status == Status.PENDING;
}
```

`RequestSession` 会等到没有提供程序处于 `PENDING` 状态时，才决定是显示 UI 还是报告错误。

### 41.3.7 指标收集（Metrics Collection）

凭据框架包含广泛的遥测数据。每个会话都会跟踪：

| 指标 | 收集器 |
|---|---|
| API 调用时间戳 | `RequestSessionMetric` |
| 各提供程序候选阶段 | `CandidatePhaseMetric` |
| UI 调用计时 | `RequestSessionMetric.collectUiCallStartTime()` |
| 选中的提供程序状态 | `ChosenProviderFinalPhaseMetric` |
| 身份验证条目使用情况 | `BrowsedAuthenticationMetric` |
| 选中的凭据类型 | `collectChosenClassType()` |

指标类位于：
`frameworks/base/services/credentials/java/com/android/server/credentials/metrics/`
## 41.4 通行密钥与 FIDO2

### 41.4.1 什么是通行密钥？

通行密钥（Passkeys）是基于公钥密码学的 FIDO2/WebAuthn 凭据。与密码不同：

| 特性 | 密码 | 通行密钥 |
|---|---|---|
| 秘密存储 | 服务器存储哈希值 | 服务器仅存储公钥 |
| 防钓鱼能力 | 无 | 与来源绑定 |
| 重放攻击 | 可能 | 挑战-响应机制防止 |
| 用户体验 | 必须记忆 | 生物识别/设备解锁 |
| 跨设备 | 手动输入 | 二维码或蓝牙混合 |

通行密钥由以下部分组成：

- **私钥**：安全存储在设备上（在凭据提供方中）
- **公钥**：在依赖方（网站/应用）处注册
- **凭据 ID**：连接两者的标识符

### 41.4.2 通行密钥创建（注册）

```mermaid
sequenceDiagram
    participant RP as Relying Party (Server)
    participant App as Client App
    participant CM as CredentialManager
    participant Prov as Passkey Provider

    RP->>App: Registration challenge + options
    App->>CM: createCredential(CreatePublicKeyCredentialRequest)

    Note over CM: type = "androidx.credentials.TYPE_PUBLIC_KEY_CREDENTIAL"
    CM->>Prov: onBeginCreateCredential(beginRequest)
    Prov-->>CM: BeginCreateCredentialResponse(CreateEntry)
    Note over CM: User selects provider in UI
    CM->>Prov: PendingIntent → provider Activity

    Note over Prov: Generate key pair<br/>Sign challenge with private key<br/>Store private key securely
    Prov-->>CM: CreateCredentialResponse(attestation)
    CM-->>App: CreateCredentialResponse
    App->>RP: Send attestation for verification
```

`CreatePublicKeyCredentialRequest` 携带一个符合 WebAuthn `PublicKeyCredentialCreationOptions` 规范的 JSON 字符串：

```json
{
    "rp": { "id": "example.com", "name": "Example" },
    "user": { "id": "base64userId", "name": "user@example.com" },
    "challenge": "base64challenge",
    "pubKeyCredParams": [
        { "type": "public-key", "alg": -7 },
        { "type": "public-key", "alg": -257 }
    ],
    "authenticatorSelection": {
        "residentKey": "required",
        "userVerification": "required"
    }
}
```

算法标识符遵循 COSE 算法注册表：

- `-7`（ES256）：使用 P-256 和 SHA-256 的 ECDSA
- `-257`（RS256）：使用 SHA-256 的 RSASSA-PKCS1-v1_5

### 41.4.3 通行密钥认证（断言）

```mermaid
sequenceDiagram
    participant RP as Relying Party
    participant App as Client App
    participant CM as CredentialManager
    participant Prov as Passkey Provider

    RP->>App: Authentication challenge
    App->>CM: getCredential(GetPublicKeyCredentialOption)

    CM->>Prov: onBeginGetCredential(beginRequest)
    Note over Prov: Search for matching passkeys<br/>(by rpId)
    Prov-->>CM: CredentialEntry per matching passkey

    Note over CM: User selects passkey + biometric
    CM->>Prov: PendingIntent → provider Activity
    Note over Prov: Sign challenge with private key
    Prov-->>CM: GetCredentialResponse(assertion)
    CM-->>App: GetCredentialResponse
    App->>RP: Send assertion for verification
```

`GetPublicKeyCredentialOption` 包含一个符合 `PublicKeyCredentialRequestOptions` 的 JSON 字符串：

```json
{
    "rpId": "example.com",
    "challenge": "base64challenge",
    "allowCredentials": [],
    "userVerification": "required"
}
```

空的 `allowCredentials` 数组表示「可发现凭据」（通行密钥），提供方会在其存储中搜索与依赖方 ID 匹配的所有通行密钥。

### 41.4.4 来源验证

为使通行密钥具备防钓鱼能力，必须验证来源。当浏览器发起通行密钥操作时，会设置来源：

```java
// Browser sets origin for web-initiated requests
GetCredentialRequest request = new GetCredentialRequest.Builder()
        .addCredentialOption(publicKeyOption)
        .setOrigin("https://example.com")  // Requires CREDENTIAL_MANAGER_SET_ORIGIN
        .build();
```

传递给提供方的 `CallingAppInfo` 包含：

- 调用应用的**包名**
- 调用应用的**签名信息**（证书）
- **来源**字符串（若由特权调用者设置）

提供方会验证来源是否与依赖方的预期来源匹配，以及调用应用的签名证书是否与数字资产链接（Digital Asset Links）声明一致。

### 41.4.5 混合 / 跨设备认证

跨设备通行密钥认证（使用手机在笔记本电脑上登录）采用 FIDO2 混合传输（hybrid transport）。在凭据管理器模型中：

1. OEM 通过 `config_defaultCredentialManagerHybridService` 配置混合服务
2. 该服务可在其 `BeginGetCredentialResponse` 中包含一个 `RemoteEntry`
3. 当用户选择远程条目时，混合流程开始（通常通过 BLE + CTAP2）

混合服务通过以下方式验证：
```java
// From RequestSession.java constructor
mHybridService = context.getResources().getString(
        R.string.config_defaultCredentialManagerHybridService);
```

只有通过 `enforceRemoteEntryRestrictions()` 验证的 OEM 指定服务才能提供远程条目。这可以防止任意应用拦截跨设备认证流程。

### 41.4.6 证明

在通行密钥创建期间，提供方可能会生成证明声明（attestation statement），证明密钥是在特定硬件（例如 StrongBox、TEE）中创建的。证明数据包含在 `CreateCredentialResponse` 中，并转发给依赖方。

常见的证明格式：

- **无（None）：** 无证明；提供方自签名
- **打包（Packed）：** 紧凑的证明格式
- **Android 密钥证明（Android Key Attestation）：** 使用 Android 的硬件支持密钥证明链
- **TPM：** 可信平台模块证明（Android 上较少见）

---
## 41.5 密码与自动填充集成

### 41.5.1 密码凭据（Password Credentials）

密码凭据使用类型 `Credential.TYPE_PASSWORD_CREDENTIAL`。数据包（data bundle）中包含以下内容：

|         键（Key）          |    类型（Type）     |       描述（Description）       |
| -------------------------- | ------------------- | ------------------------------- |
| `android.credentials.BUNDLE_KEY_ID`       | String（字符串）    | 用户名/标识符                   |
| `android.credentials.BUNDLE_KEY_PASSWORD` | String（字符串）    | 密码值                          |

一个以密码为中心的 `BeginGetCredentialResponse` 会返回多个 `CredentialEntry` 条目，每个条目对应调用方应用已存储的一个密码。

### 41.5.2 自动填充桥接（Autofill Bridge）

凭据管理器通过一条专门的代码路径与现有的自动填充框架集成。`getCandidateCredentials()` 的 Binder 方法仅限于系统配置的凭据自动填充服务（credential-autofill service）调用。在 Android 17 中，此调用方检查是无条件的（此前用于控制该检查的 `safeguard_candidate_credentials_api_caller` 缺陷修复标志已毕业），并且它会拒绝无法明确识别的调用方：

```java
// From CredentialManagerServiceStub.getCandidateCredentials()
String credentialManagerAutofillCompName = mContext.getResources().getString(
        R.string.config_defaultCredentialManagerAutofillService);
ComponentName componentName = ComponentName.unflattenFromString(
        credentialManagerAutofillCompName);
if (componentName == null) {
    throw new SecurityException(
            "Credential Autofill service does not exist on this device.");
}
PackageManager pm = mContext.createContextAsUser(
        UserHandle.getUserHandleForUid(callingUid), 0).getPackageManager();
String callingProcessPackage = pm.getNameForUid(callingUid);
if (callingProcessPackage == null) {
    throw new SecurityException("Couldn't determine the identity of the caller.");
}
if (!Objects.equals(componentName.getPackageName(), callingProcessPackage)) {
    throw new SecurityException(callingProcessPackage
            + " is not the device's credential autofill package.");
}
```

这会创建一个 `GetCandidateRequestSession`，该会话将候选凭据返回给自动填充服务，以便在自动填充下拉菜单中显示，从而在表单字段中提供无缝体验。

### 41.5.3 自动填充占位符（Autofill Placeholder）

当仅提供凭据的提供商（即没有自动填充服务组件的提供商）被设置为首选时，系统会存储一个占位值：

```java
// From CredentialManagerService.java
public static final String AUTOFILL_PLACEHOLDER_VALUE = "credential-provider";
```

这告知自动填充框架，凭据管理由凭据管理器处理，而非传统的 `AutofillService`。

### 41.5.4 迁移路径（Migration Path）

凭据管理器提供了从传统自动填充提供商的迁移路径：

```mermaid
graph TB
    subgraph "Legacy (Android 13 and below)"
        AF[AutofillService]
        AM[AccountManager]
        FIDO[FIDO2 SDK]
    end

    subgraph "Modern (Android 14+)"
        CPS[CredentialProviderService]
        CM[CredentialManager API]
    end

    AF -.->|"Can also implement"| CPS
    AM -.->|"Replaced by"| CM
    FIDO -.->|"Replaced by"| CM
    CPS --> CM
```

单个提供商应用可以实现同时支持 `AutofillService`（用于向后兼容）和 `CredentialProviderService`（用于现代流程）。系统通过自动填充桥接在两者之间进行协调。

---
## 41.6 数字凭证（Digital Credentials）

### 41.6.1 身份文档（Identity Documents）

Android 的凭据管理器（Credential Manager）已扩展为支持数字身份文档（digital identity documents）——包括政府颁发的身份证件、驾驶执照、医疗保险卡以及其他可验证凭据（verifiable credentials）。这些凭据使用数字凭证（digital credential）类型系统。

框架提供了一个通用容器；实际凭据格式（符合 ISO 18013-5 标准的移动驾驶执照（mDL）、W3C 可验证凭据（Verifiable Credentials）等）由提供者（provider）处理。

### 41.6.2 凭据描述注册表（Credential Description Registry）

`CredentialDescriptionRegistry` 是一个每个用户独立的内存注册表（per-user, in-memory registry），提供者在此预注册其可用凭据的描述。这使得系统能够将请求路由到合适的提供者，而无需查询每个提供者：

```java
// From CredentialDescriptionRegistry.java
public class CredentialDescriptionRegistry {
    private static final int MAX_ALLOWED_CREDENTIAL_DESCRIPTIONS = 128;
    private static final int MAX_ALLOWED_ENTRIES_PER_PROVIDER = 16;

    private Map<String, Set<CredentialDescription>> mCredentialDescriptions;
    private int mTotalDescriptionCount;
}
```

**来源：** `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialDescriptionRegistry.java`

该注册表具有以下特性：

- **每个用户独立（Per-user）：** 每个用户通过 `SparseArray` 拥有独立实例。
- **内存驻留（In-memory）：** 重启后不持久化；提供者在启动时重新注册。
- **大小受限（Size-limited）：** 最多 128 个描述，每个提供者最多 16 个。

### 41.6.3 注册与匹配（Registration and Matching）

提供者在启动时或凭据清单发生变化时注册凭据描述：

```java
// Provider registers a digital ID credential
CredentialDescription description = new CredentialDescription(
        "com.credman.IdentityCredential",
        Set.of("org.iso.18013.5.1.family_name",
               "org.iso.18013.5.1.given_name",
               "org.iso.18013.5.1.portrait"),
        credentialEntries);

RegisterCredentialDescriptionRequest request =
        new RegisterCredentialDescriptionRequest(Set.of(description));
credentialManager.registerCredentialDescription(request);
```

当带有 `SUPPORTED_ELEMENT_KEYS` 的 get 请求到达时，系统利用注册表查找匹配的提供者：

```java
// From CredentialDescriptionRegistry.java
public Set<FilterResult> getMatchingProviders(Set<Set<String>> supportedElementKeys) {
    Set<FilterResult> result = new HashSet<>();
    for (String packageName : mCredentialDescriptions.keySet()) {
        Set<CredentialDescription> currentSet = mCredentialDescriptions.get(packageName);
        for (CredentialDescription containedDescription : currentSet) {
            if (canProviderSatisfyAny(
                    containedDescription.getSupportedElementKeys(),
                    supportedElementKeys)) {
                result.add(new FilterResult(packageName,
                        containedDescription.getSupportedElementKeys(),
                        containedDescription.getCredentialEntries()));
            }
        }
    }
    return result;
}
```

匹配采用集合包含（set containment）方式。请求携带一组元素键集合（`Set<Set<String>>`）；如果提供者的注册键是*任意一个*请求集合的超集，则 `canProviderSatisfyAny()` 返回 true，而单集合辅助方法 `checkForMatch()` 执行实际的 `containsAll` 测试：

```java
// From CredentialDescriptionRegistry.java
private static boolean canProviderSatisfyAny(Set<String> registeredElementKeys,
        Set<Set<String>> requestedElementKeys) {
    for (Set<String> requestedUnflattenedString : requestedElementKeys) {
        if (registeredElementKeys.containsAll(requestedUnflattenedString)) {
            return true;
        }
    }
    return false;
}

static boolean checkForMatch(Set<String> registeredElementKeys,
        Set<String> requestedElementKeys) {
    return registeredElementKeys.containsAll(requestedElementKeys);
}
```

### 41.6.4 基于注册表的获取流程（Registry-Based Get Flow）

当 get 请求包含凭据描述选项时，系统通过 `prepareProviderSessions()` 走一条不同的路径：

```mermaid
graph TB
    REQ[GetCredentialRequest]
    REQ --> SPLIT{Has SUPPORTED_ELEMENT_KEYS?}

    SPLIT -->|Yes| REG["Registry Path<br/>ProviderRegistryGetSession"]
    SPLIT -->|No| REMOTE["Remote Service Path<br/>ProviderGetSession"]

    REG --> FILTER["CredentialDescriptionRegistry<br/>getMatchingProviders"]
    FILTER --> SESSIONS["Create sessions for<br/>matching providers only"]

    REMOTE --> ALL["Create sessions for<br/>all enabled providers"]

    SESSIONS --> MERGE[Merge all sessions]
    ALL --> MERGE
    MERGE --> UI[UI with combined results]
```

这一优化避免了绑定到不可能拥有匹配凭据的提供者，从而减少了数字凭证请求的延迟。

### 41.6.5 可验证呈现（Verifiable Presentations）

对于数字凭证用例，流程通常包括：

1. **验证方（Verifier）** 请求特定的声明（例如，“证明你已超过21岁”）。
2. **应用（App）** 创建一个带有元素键的 `GetCredentialRequest`，描述所需的声明。
3. **系统（System）** 通过注册表将请求路由到提供者。
4. **提供者（Provider）** 呈现用户同意界面，显示将要共享的内容。
5. **用户（User）** 批准选择性披露。
6. **提供者（Provider）** 生成一个经过加密签名的呈现（presentation）。
7. **响应（Response）** 通过系统返回给验证方。

系统永远不会看到实际的凭据数据；它仅促成验证方与提供者之间的连接。
## 41.7 内部类深入解析

### 41.7.1 CredentialManagerUi 内部机制

`CredentialManagerUi` 类负责管理系统服务（system_server）与凭据选择器 UI（通常在 SystemUI 或专门的 Selector 应用中实现）之间的桥接。

**来源：** `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialManagerUi.java`

UI 通过「结果接收器（ResultReceiver）」模式运作：

```java
// From CredentialManagerUi.java
@NonNull
private final ResultReceiver mResultReceiver = new ResultReceiver(
        new Handler(Looper.getMainLooper())) {
    @Override
    protected void onReceiveResult(int resultCode, Bundle resultData) {
        handleUiResult(resultCode, resultData);
    }
};
```

来自 UI 的结果码：

| 结果码 | 常量 | 处理方式 |
|---|---|---|
| `RESULT_CODE_DIALOG_COMPLETE_WITH_SELECTION` | 用户选择了某个凭据 | 路由到 `ProviderSession.onUiEntrySelected()` |
| `RESULT_CODE_DIALOG_USER_CANCELED` | 用户取消了对话框 | 调用 `onUiCancellation(true)` |
| `RESULT_CODE_CANCELED_AND_LAUNCHED_SETTINGS` | 用户前往设置 | 调用 `onUiCancellation(false)` |
| `RESULT_CODE_DATA_PARSING_FAILURE` | UI 解析数据失败 | 调用 `onUiSelectorInvocationFailure()` |

UI 状态追踪可防止重复操作：

```java
// From CredentialManagerUi.java
enum UiStatus {
    IN_PROGRESS,       // Waiting for provider responses
    USER_INTERACTION,  // UI is displayed, user interacting
    NOT_STARTED,       // Initial state
    TERMINATED         // UI dismissed or failed
}
```

`createPendingIntent()` 方法构建用于 Selector Activity 的 Intent。它打包了以下内容：

- 描述所请求内容的 `RequestInfo`
- 来自所有响应提供者的 `ProviderData`
- 用于接收选择结果的 `ResultReceiver`
- 用于指标统计的会话追踪 ID

### 41.7.2 ProviderGetSession 详情

`ProviderGetSession` 是处理获取凭据提供者通信的具体实现。它根据客户端的 `GetCredentialRequest` 创建 `BeginGetCredentialRequest`：

```mermaid
graph LR
    subgraph "Client Request"
        GCR[GetCredentialRequest]
        CO1["CredentialOption 1<br/>type: PASSWORD"]
        CO2["CredentialOption 2<br/>type: PUBLIC_KEY"]
        GCR --> CO1
        GCR --> CO2
    end

    subgraph "Provider Begin Request"
        BGR[BeginGetCredentialRequest]
        BGO1["BeginGetCredentialOption 1<br/>type: PASSWORD<br/>candidateQueryData"]
        BGO2["BeginGetCredentialOption 2<br/>type: PUBLIC_KEY<br/>candidateQueryData"]
        BGR --> BGO1
        BGR --> BGO2
    end

    CO1 -->|Transformed| BGO1
    CO2 -->|Transformed| BGO2
```

客户端请求中的每个 `CredentialOption` 都会被转换为一个供提供者使用的 `BeginGetCredentialOption`。该转换会剥离敏感的检索数据，只发送候选查询数据——即提供者搜索其存储所需的信息。

### 41.7.3 ProviderCreateSession 详情

对于凭据创建，`ProviderCreateSession` 将 `CreateCredentialRequest` 转换为 `BeginCreateCredentialRequest`：

```mermaid
graph LR
    subgraph "Client Create Request"
        CCR[CreateCredentialRequest]
        TYPE[type: PUBLIC_KEY_CREDENTIAL]
        DATA["credentialData: Bundle<br/>contains JSON options"]
    end

    subgraph "Provider Begin Create"
        BCR[BeginCreateCredentialRequest]
        BCTYPE[type: PUBLIC_KEY_CREDENTIAL]
        BCDATA[candidateQueryData: Bundle]
    end

    CCR --> BCR
    TYPE --> BCTYPE
    DATA -->|Filtered| BCDATA
```

来自提供者的 `BeginCreateCredentialResponse` 包含多个 `CreateEntry` 项。每个 `CreateEntry` 具有：

- 展示标题（例如“保存到 Google 密码管理器”）
- 用于实际保存流程的 `PendingIntent`
- 关于提供者的可选元数据

### 41.7.4 ClearRequestSession

清除凭据状态的流程较为简单——它会请求所有提供者清除调用应用的任何缓存状态：

```java
// From ClearRequestSession.java
// Sends ClearCredentialStateRequest to all providers
// Useful when user signs out of an app
// Providers clear cached tokens, session state, etc.
```

此操作对于安全卫生至关重要——当用户退出应用时，应用应调用 `clearCredentialState()` 以确保凭据提供者没有陈旧的认证状态。

### 41.7.5 设置集成

启用的提供者列表存储在安全设置（Secure Settings）中，每个用户一份：

```
Settings.Secure.CREDENTIAL_SERVICE = "credential_service"
Settings.Secure.CREDENTIAL_SERVICE_PRIMARY = "credential_service_primary"
```

格式是冒号分隔的扁平化组件名（ComponentNames）：

```
com.google.android.gms/.auth.credentials.CredentialProviderService:com.example/.MyProvider
```

主要提供者在创建 UI 中获得优先位置。系统通过以下方式读取这些设置：

```java
// From CredentialManagerService.java
static Set<ComponentName> getPrimaryProvidersForUserId(Context context, int userId) {
    SecureSettingsServiceNameResolver resolver = new SecureSettingsServiceNameResolver(
            context, Settings.Secure.CREDENTIAL_SERVICE_PRIMARY,
            /* isMultipleMode= */ true);
    String[] serviceNames = resolver.readServiceNameList(resolvedUserId);
    // Parse into ComponentName set
}
```

### 41.7.6 错误分类

凭据管理器定义了一套结构化的错误分类：

**获取凭据错误（`GetCredentialException`）：**

| 类型 | 含义 |
|---|---|
| `TYPE_NO_CREDENTIAL` | 未找到任何匹配的凭据 |
| `TYPE_USER_CANCELED` | 用户取消了选择器 |
| `TYPE_INTERRUPTED` | UI 被中断（例如被另一个 Activity 中断） |
| `TYPE_UNKNOWN` | 未分类的错误 |

**创建凭据错误（`CreateCredentialException`）：**

| 类型 | 含义 |
|---|---|
| `TYPE_NO_CREATE_OPTIONS` | 没有提供者可以创建请求的类型 |
| `TYPE_USER_CANCELED` | 用户取消了创建 UI |
| `TYPE_INTERRUPTED` | UI 被中断 |
| `TYPE_UNKNOWN` | 未分类的错误 |

**清除凭据状态错误（`ClearCredentialStateException`）：**

| 类型 | 含义 |
|---|---|
| `TYPE_UNKNOWN` | 清除操作失败 |

错误通过 `RequestSession` 中的 `respondToClientWithErrorAndFinish()` 方法流动：

```java
// From RequestSession.java
protected void respondToClientWithErrorAndFinish(String errorType, String errorMsg) {
    // ... status checks
    try {
        invokeClientCallbackError(errorType, errorMsg);
    } catch (RemoteException e) {
        Slog.e(TAG, "Issue while responding to client with error : " + e);
    }
    boolean isUserCanceled = errorType.contains(MetricUtilities.USER_CANCELED_SUBSTRING);
    if (isUserCanceled) {
        finishSession(false, ApiStatus.USER_CANCELED.getMetricCode());
    } else {
        finishSession(false, ApiStatus.FAILURE.getMetricCode());
    }
}
```

### 41.7.7 取消架构

取消在栈中双向流动：

```mermaid
graph TB
    subgraph "Client-Initiated Cancellation"
        CLIENT["Client calls cancel()"]
        CS[CancellationSignal fires]
        RS_CANCEL[RequestSession.cancelListener]
        UI_CANCEL[Maybe cancel UI]
        PROV_CANCEL[Cancel all ProviderSessions]
    end

    CLIENT --> CS --> RS_CANCEL
    RS_CANCEL --> UI_CANCEL
    RS_CANCEL --> PROV_CANCEL

    subgraph "Provider-Side Cancellation"
        PROV_CS[ICancellationSignal from provider]
        RCS_DISPATCH[RemoteCredentialService.dispatchCancellationSignal]
        PROV_ABORT[Provider aborts operation]
    end

    PROV_CANCEL --> RCS_DISPATCH --> PROV_ABORT
```

客户端在调用 get 或 create 时接收一个 `ICancellationSignal` 传输对象：

```java
// Return type from executeGetCredential()
ICancellationSignal cancelTransport = CancellationSignal.createTransport();
// Client can call cancelTransport.cancel() at any time
```

取消时：

1. `RequestSession` 的取消监听器触发
2. 如果 UI 处于活动状态，发送取消 Intent 以关闭它
3. 所有待处理的 `ProviderSession` 实例接收取消信号
4. 会话以 `ApiStatus.CLIENT_CANCELED` 终止

### 41.7.8 线程模型

凭据管理器在多个线程上运行：

| 组件 | 线程 | 原因 |
|---|---|---|
| Binder 调用 | Binder 线程池 | 来自客户端应用的传入 IPC |
| 请求会话 | 主 Handler | UI 回调和状态管理 |
| 提供者通信 | `ServiceConnector` 线程 | 异步服务绑定 |
| 结果传递 | 主 Handler | 来自 UI 的 `ResultReceiver` |
| 指标记录 | 调用线程 | 同步指标收集 |

`RequestSession` 使用主线程 Handler：

```java
// From RequestSession.java
mHandler = new Handler(Looper.getMainLooper(), null, true);
```

通过以下方式将提供者响应分派到主线程：

```java
// From RemoteCredentialService.java
connectThenExecute.whenComplete((result, error) ->
        Handler.getMain().post(() -> handleExecutionResponse(result, error, cancellationSink)));
```

### 41.7.9 功能标志

凭据管理器使用 `android.credentials.flags.Flags` 进行功能门控。标志集在 `frameworks/base/core/java/android/credentials/flags.aconfig` 中声明，并在仍然分支的标志调用点进行查询：

```java
// Referenced throughout the codebase:
import android.credentials.flags.Flags;

// RequestSession.finalizeAndEmitFinalPhaseMetric():
if (Flags.metricBugfixesContinued()) {
    mRequestSessionMetric.captureMissingLogMetadata();
}

// CredentialManagerService.removeProvidersFromSettings(): per-user settings writes
if (Flags.multiUserFixEnabled()) {
    // write CREDENTIAL_SERVICE / CREDENTIAL_SERVICE_PRIMARY for the affected userId
    // (legacy path used UserHandle.myUserId())
}
```

这些标志允许在不使用代码分支的情况下逐步推出行为变更，遵循 AOSP 主干稳定开发模型。当标志毕业为“已启动（launched）”时，其分支会被折叠：到 Android 17 时，早期代码路径中引用的 `clear_session_enabled` 和 `hybrid_filter_opt_fix_enabled` 标志已被移除（其行为现已无条件存在），而第 41.8 节中描述的若干错误修复标志仍然有效。

### 41.7.10 安全考量

凭据管理器强制执行多项安全边界：

1. **包身份验证：** 每个请求都会根据 Binder 调用 UID 验证调用者的包名，以防止欺骗：
   ```java
   enforceCallingPackage(callingPackage, callingUid);
   ```

2. **用于源绑定的签名信息：** `CallingAppInfo` 包含用于资产链接验证的 `SigningInfo`：
   ```java
   callingAppInfo = new CallingAppInfo(realPackageName, packageInfo.signingInfo, origin);
   ```

3. **提供者绑定权限：** 提供者需要 `BIND_CREDENTIAL_PROVIDER_SERVICE` 权限，可防止未经授权的服务绑定。

4. **源限制：** 只有拥有 `CREDENTIAL_MANAGER_SET_ORIGIN` 的调用者才能设置自定义源，防止应用冒充浏览器。

5. **Binder 死亡检测：** 检测客户端死亡并清理会话：
   ```java
   private class RequestSessionDeathRecipient implements IBinder.DeathRecipient {
       @Override
       public void binderDied() {
           finishSession(isUiWaitingForData(), ApiStatus.BINDER_DIED.getMetricCode());
       }
   }
   ```

6. **远程条目限制：** 只有拥有 `PROVIDE_REMOTE_CREDENTIALS` 权限的 OEM 指定服务才能提供跨设备条目。

7. **每用户隔离：** 提供者列表和请求会话严格按用户隔离，防止跨用户凭据泄露。

### 41.7.11 测试支持

框架包含若干测试支持：

- `getCredentialProviderServicesForTesting()` 绕过系统应用验证
- `CredentialDescriptionRegistry.clearAllSessions()` 重置测试状态
- `CredentialDescriptionRegistry.setSession()` 允许注入测试数据
- `isCredentialDescriptionApiEnabled()` 可通过 DeviceConfig 切换

提供者端测试：
```kotlin
// Use Jetpack Credential Manager test library
testImplementation("androidx.credentials:credentials-testing:1.x.y")
```

测试库提供了凭据管理器 API 的伪实现，可配置返回特定响应，无需真实提供者。

### 41.7.12 Jetpack 凭据管理器 vs 框架 API

`androidx.credentials` Jetpack 库在框架 API 基础上进行了若干扩展：

| 特性 | 框架 API | Jetpack 库 |
|---|---|---|
| 可用性 | Android 14+ | Android 4.4+（通过 Play 服务） |
| 通行密钥类型 | 原始 Bundle | `PublicKeyCredential` 类 |
| 密码类型 | 原始 Bundle | `PasswordCredential` 类 |
| Google 登录 | 未包含 | `GoogleIdTokenCredential` |
| 自定义类型 | 受支持 | 类型安全的封装 |
| 提供者 API | `CredentialProviderService` | 相同 |

在 Android 14+ 上，Jetpack 库直接委托给框架。在较旧版本上，它使用 Google Play 服务作为后端。这种双路径方法为开发者提供了跨所有 Android 版本工作的单一 API。

### 41.7.13 会话管理与清理

`SessionManager` 追踪所有活动请求会话并确保清理：

```java
// SessionManager implements RequestSession.SessionLifetime
private final SessionManager mSessionManager = new SessionManager();
```

当会话完成（成功、出错或取消）时，它会回调：

```java
// From RequestSession.java
public interface SessionLifetime {
    void onFinishRequestSession(@UserIdInt int userId, IBinder token);
}
```

这会触发从 `mRequestSessions` 映射中移除。如果没有正确的清理，被遗弃的会话会泄漏内存，并可能持有对提供者绑定的引用。

死亡接收者机制提供了额外的安全网：

```java
// From RequestSession.java
private class RequestSessionDeathRecipient implements IBinder.DeathRecipient {
    @Override
    public void binderDied() {
        Slog.d(TAG, "Client binder died - clearing session");
        finishSession(isUiWaitingForData(), ApiStatus.BINDER_DIED.getMetricCode());
    }
}
```

如果客户端应用崩溃或被杀死，Binder 死亡会触发会话清理，防止资源泄漏和悬空的 UI 状态。

### 41.7.14 提供者响应聚合策略

当多个提供者对获取请求作出响应时，系统必须将它们的汇总并一致地呈现出来。聚合遵循以下规则：

1. **所有提供者并行查询：** 所有启用的、具有匹配能力的提供者同时收到 `BeginGetCredentialRequest`
2. **等待全部或超时：** 系统会等待直到所有提供者响应或 3 秒超时到期。任何超时的提供者都被标记为失败
3. **凭据条目合并：** 来自所有提供者的所有凭据条目被合并为一个列表供 UI 使用
4. **认证条目保留：** 每个提供者的认证操作（用于锁定安全库）作为单独条目显示
5. **远程条目去重：** 只显示一个远程/混合条目（来自 OEM 配置的服务）
6. **主要提供者高亮：** 如果是创建请求，主要提供者获得优先位置

```mermaid
graph TB
    subgraph "Provider Responses"
        P1["Provider 1<br/>3 password entries"]
        P2["Provider 2<br/>1 passkey entry<br/>+ auth action"]
        P3["Provider 3<br/>TIMEOUT - no response"]
    end

    P1 --> AGG[Aggregation]
    P2 --> AGG
    P3 -.->|Excluded| AGG

    AGG --> UI["Credential Selector UI<br/>4 credential entries<br/>1 auth action"]
```

### 41.7.15 PrepareGetRequestSession

`PrepareGetRequestSession` 支持自动填充集成使用的两步检索模式：

1. **准备阶段：** 查询提供者并缓存结果
2. **获取阶段：** 当用户与表单字段交互时使用缓存结果

这避免了在用户点击字段的那一刻查询提供者的延迟。准备阶段返回一个 `PrepareGetCredentialResponseInternal`，其中指示：

- 是否有任何凭据结果可用
- 是否有认证结果可用
- 是否有远程结果可用
- 在需要结果时调用的 `PendingIntent`

### 41.7.16 提供者信息工厂

`CredentialProviderInfoFactory` 负责发现和构造提供者元数据：

```java
// From CredentialProviderInfoFactory.java (in service.credentials package)
// Discovers providers by querying PackageManager for:
// 1. Services declaring SERVICE_INTERFACE (user-configurable providers)
// 2. Services declaring SYSTEM_SERVICE_INTERFACE (system providers)
// 3. Parses metadata XML for capability declarations
// 4. Checks signing certificates for system provider validation
```

工厂方法：

- `getAvailableSystemServices()` —— 查找设备上的所有系统提供者
- `getCredentialProviderServices()` —— 获取按用户偏好过滤的提供者
- `create()` —— 为特定组件创建 `CredentialProviderInfo`

### 41.7.17 请求类型与 RequestInfo

`RequestInfo` 类封装了凭据请求的类型和参数。它是选择器 UI 的关键输入：

```java
// From RequestInfo.java
public static final String TYPE_GET = "android.credentials.selection.TYPE_GET";
public static final String TYPE_CREATE = "android.credentials.selection.TYPE_CREATE";
public static final String TYPE_GET_VIA_REGISTRY =
        "android.credentials.selection.TYPE_GET_VIA_REGISTRY";
```

| 请求类型 | 描述 | 使用方 |
|---|---|---|
| `TYPE_GET` | 标准凭据检索 | `executeGetCredential()` |
| `TYPE_CREATE` | 凭据创建/保存 | `executeCreateCredential()` |
| `TYPE_GET_VIA_REGISTRY` | 基于注册表的检索（数字凭据） | `executeGetCredential()` 配合元素键 |

请求类型决定了：

- 选择器使用哪种 UI 布局（凭据列表 vs 保存提示）
- 是否应用主要提供者高亮
- 条目如何排序和呈现

### 41.7.18 已禁用提供者数据

当选择器 UI 显示时，它可能包含关于已禁用提供者的信息：

```java
// From CredentialManagerUi.java
// Disabled providers are shown in the UI to inform users that
// additional credential sources exist but need to be enabled
// The UI may include a "More options" or "Enable provider" action
```

`DisabledProviderData` 类携带：

- 提供者包名和显示名称
- 用于导航到提供者设置的操作 Intent
- 提供者支持的凭据类型

这有助于用户发现并启用他们已安装但尚未激活的凭据提供者。

### 41.7.19 与 WebView 和浏览器的集成

对于基于 Web 的身份验证，通行密钥流程具有特殊考量：

```mermaid
sequenceDiagram
    participant Web as Web Page
    participant WV as WebView/Browser
    participant CM as CredentialManager
    participant Prov as Provider

    Web->>WV: navigator.credentials.create(options)
    Note over WV: Parse WebAuthn options
    WV->>CM: createCredential(request)<br/>with origin="https://example.com"
    Note over CM: Requires CREDENTIAL_MANAGER_SET_ORIGIN
    CM->>Prov: onBeginCreateCredential()
    Note over Prov: Verify origin matches RP ID
    Prov-->>CM: Response
    CM-->>WV: CreateCredentialResponse
    WV-->>Web: PublicKeyCredential
```

浏览器（或 WebView）负责：

1. 解析 JavaScript WebAuthn API 调用
2. 设置正确的源（需要特权权限）
3. 在 W3C WebAuthn 类型和 Android 凭据管理器类型之间进行映射
4. 以符合 W3C 的格式将结果返回给 JavaScript

`CallingAppInfo.getOrigin()` 方法提供了 Web 源，提供者用来进行依赖方验证。

### 41.7.20 凭据管理器与锁屏

凭据管理器以多种方式与锁屏交互：

1. **条件性 UI：** 在锁屏上，系统可以在自动填充 IME 栏中显示凭据建议，无需完整的应用上下文
2. **生物识别门控：** 通行密钥认证通常需要生物识别验证，提供者通过其 PendingIntent Activity 实现
3. **直接启动：** 在直接启动模式（CE 存储解锁前）下，只有 DE 存储的凭据可访问。大多数凭据提供者将数据存储在 CE 存储中，因此在用户解锁之前不可用
4. **凭据管理器作为锁屏输入：** 一些 OEM 将通行密钥认证直接集成到锁屏流程中，允许基于通行密钥的设备解锁（但这不属于 AOSP 的一部分）

### 41.7.21 性能特征

典型凭据操作的时序（在中端设备上测量）：

| 阶段 | 持续时间 | 瓶颈 |
|---|---|---|
| 会话创建 | 1-5 毫秒 | 对象分配、锁获取 |
| 提供者绑定 | 50-200 毫秒 | 服务连接建立 |
| 提供者查询（开始） | 100-500 毫秒 | 提供者的凭据搜索 |
| UI 显示 | 50-100 毫秒 | Activity 启动、布局膨胀 |
| 用户选择 | 可变 | 用户交互时间 |
| 提供者最终化 | 100-300 毫秒 | 凭据检索、生物识别 |
| 总计（最佳情况） | ~500 毫秒 | 主要受提供者响应影响 |
| 超时（最坏情况） | 3000 毫秒 | 强制提供者超时 |

优化策略：

- 预热提供者绑定（由自动填充桥完成）
- 使用 `PrepareGetRequestSession` 进行预取
- 使用 `CredentialDescriptionRegistry` 跳过不匹配的提供者
- 并行提供者查询（所有提供者同时查询）

---
## 41.8 Android 17 的变化

到 Android 17 时，凭据管理器（Credential Manager）框架已趋于成熟，因此该版本没有引入新的顶层架构。16 到 17 之间的工作是一系列正确性和加固修复，通过 `frameworks/base/core/java/android/credentials/flags.aconfig` 中的新条目体现，同时移除了那些行为已升级为无条件启用的标志。本节将每个变更映射到其控制的代码。

### 41.8.1 Android 17 的标志集

与本次发布相关的标志（均位于 `credential_manager` 命名空间）：

| 标志 | 类型 | 变更内容 |
|---|---|---|
| `multi_user_fix_enabled` | bugfix | 在移除包/服务时，设置写入针对受影响的 `userId` |
| `parceled_credential_fix_enabled` | bugfix | `GetCredentialProviderData` 将条目列表编组为 `ParceledListSlice` |
| `ttl_fix_enabled` | bugfix | 缓解“事务过大”的编组失败问题 |
| `package_update_fix_enabled` | bugfix | 当提供程序的应用更新或其组件更改时，将其从设置中移除 |
| `cpif_exc_fix_enabled` | bugfix | 捕获 `CredentialProviderInfoFactory` 内部抛出的异常 |
| `safeguard_candidate_credentials_api_caller` | bugfix | 将 `getCandidateCredentials()` 限制为凭据自动填充服务 |
| `metric_bugfixes_continued` | bugfix | 持续的指标日志记录修正（25Q3 工作） |

**来源：** `frameworks/base/core/java/android/credentials/flags.aconfig`

两个早期代码分支依赖的标志已在 17 中**移除**，其分支随之折叠：`clear_session_enabled` 和 `hybrid_filter_opt_fix_enabled`。旧源码中对 `Flags.clearSessionEnabled()` 的引用在 17 代码树中无法编译，因为该符号已不存在；其控制的会话清理行为现在始终开启。

### 41.8.2 多用户设置的正确性

最重要的修复是 `multi_user_fix_enabled`。在此之前，提供程序设置是相对于 `UserHandle.myUserId()`（即 `system_server` 调用解析到的用户）写入的，而不是包实际发生变化的用户。在具有多个用户或工作资料的设备上，为一个用户移除提供程序可能会读取或写入另一个用户的 `CREDENTIAL_SERVICE` 值。

```java
// From CredentialManagerService.removeProvidersFromSettings(), Android 17
if (Flags.multiUserFixEnabled()) {
    settingsWrapper.putStringForUser(
            Settings.Secure.CREDENTIAL_SERVICE_PRIMARY,
            String.join(SETTINGS_DELIMITER, filteredPrimaryProviders),
            userId,                       // affected user
            /* overrideableByRestore= */ true);
} else {
    settingsWrapper.putStringForUser(
            Settings.Secure.CREDENTIAL_SERVICE_PRIMARY,
            String.join(SETTINGS_DELIMITER, filteredPrimaryProviders),
            UserHandle.myUserId(),        // legacy: wrong user on multi-user devices
            /* overrideableByRestore= */ true);
}
```

同样的 `userId` 与 `myUserId()` 分支也出现在 `CREDENTIAL_SERVICE`（次要）键上。该修复通过 `handlePackageRemovedMultiModeLocked()`（第 41.2.9 节）实现，该函数现在将 `userId` 一直传递到底层。

**来源：** `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialManagerService.java`

### 41.8.3 编组大型提供程序响应

一个存储了大量凭据的提供程序可能会产生 `GetCredentialProviderData`，其条目列表在构建 UI 意图时会超过 Binder 事务限制。在 Android 17 中，`parceled_credential_fix_enabled` 将三个条目列表（凭据条目、操作芯片、认证条目）从原始的 `writeTypedList()` 切换为 `ParceledListSlice`，后者可以在 Binder 上流式传输大型列表而不会触发 `TransactionTooLargeException`：

```java
// From GetCredentialProviderData.writeToParcel(), Android 17
if (Flags.parceledCredentialFixEnabled()) {
    dest.writeTypedObject(new ParceledListSlice<>(mCredentialEntries), flags);
    dest.writeTypedObject(new ParceledListSlice<>(mActionChips), flags);
    dest.writeTypedObject(new ParceledListSlice<>(mAuthenticationEntries), flags);
} else {
    dest.writeTypedList(mCredentialEntries);
    dest.writeTypedList(mActionChips);
    dest.writeTypedList(mAuthenticationEntries);
}
```

`Parcel` 构造函数中的读取路径通过 `in.readTypedObject(ParceledListSlice.CREATOR)` 镜像了此操作。伴随的 `ttl_fix_enabled` 标志解决了请求端同样的事务大小类故障。它们共同使选择器对于保存了数百个条目的密码管理器更加健壮。

**来源：** `frameworks/base/core/java/android/credentials/selection/GetCredentialProviderData.java`

### 41.8.4 加固提供程序发现与自动填充调用方

两个修复加固了服务所依赖的边界：

- **`cpif_exc_fix_enabled`** 包装了提供程序发现路径，使得 `CredentialProviderInfoFactory` 解析格式错误的提供程序清单时抛出的异常不再导致枚举失败。单个损坏的提供程序包无法再阻止设备上其他提供程序被列出。

- **`safeguard_candidate_credentials_api_caller`**（现已升级为无条件启用）强制只有 OEM 配置的凭据自动填充组件（由 `config_defaultCredentialManagerAutofillService` 命名）才能调用 `getCandidateCredentials()`。该检查会拒绝组件名称无法解析、调用包无法确定或包与配置的自动填充服务不匹配的调用方（第 41.5.2 节）。这关闭了任意应用可能捕获本应仅用于自动填充界面的凭据候选者的路径。

**来源：** `frameworks/base/services/credentials/java/com/android/server/credentials/CredentialManagerService.java`

### 41.8.5 身份凭据 API 弃用

与凭据管理器分开，Android 17 继续淘汰较旧的 `android.security.identity`（身份凭据）API，转而支持第 41.6 节中描述的数字凭据流程，其中身份文档通过相同的 `CredentialManager` 路径移动，使用提供程序定义的类型字符串 (`"com.credman.IdentityCredential"`) 和 `CredentialDescriptionRegistry`。针对数字身份的应用代码应使用凭据管理器注册表路径，而不是已弃用的独立 API。

---
## 41.9 尝试使用

### 41.9.1 检查凭证管理器状态

**列出已启用的凭证提供者：**

```bash
# Check the Settings.Secure value for the current user
adb shell settings get --user 0 secure credential_service

# Check primary providers
adb shell settings get --user 0 secure credential_service_primary
```

**转储 CredentialManagerService 状态：**

```bash
adb shell dumpsys credential
```

这会显示：

- 活跃的提供者服务（用户可配置和系统级）
- 正在进行的请求会话
- 提供者能力信息
- 服务绑定状态

### 41.9.2 启用一个提供者

```bash
# Set a provider as enabled (requires WRITE_SECURE_SETTINGS)
adb shell settings put --user 0 secure credential_service \
    "com.example.myprovider/.MyCredentialProviderService"

# Set a provider as primary
adb shell settings put --user 0 secure credential_service_primary \
    "com.example.myprovider/.MyCredentialProviderService"
```

### 41.9.3 实现一个最小提供者

一个基本的密码提供者演示了两阶段协议。

**1. 服务声明（AndroidManifest.xml）：**

```xml
<service
    android:name=".DemoCredentialProvider"
    android:permission="android.permission.BIND_CREDENTIAL_PROVIDER_SERVICE"
    android:exported="true">
    <intent-filter>
        <action android:name="android.service.credentials.CredentialProviderService" />
    </intent-filter>
    <meta-data
        android:name="android.credentials.provider"
        android:resource="@xml/provider_config" />
</service>
```

**2. 提供者配置（res/xml/provider_config.xml）：**

```xml
<credential-provider xmlns:android="http://schemas.android.com/apk/res/android">
    <capabilities>
        <capability name="android.credentials.TYPE_PASSWORD_CREDENTIAL" />
    </capabilities>
</credential-provider>
```

**3. 服务实现：**

```kotlin
class DemoCredentialProvider : CredentialProviderService() {

    override fun onBeginGetCredential(
        request: BeginGetCredentialRequest,
        cancellationSignal: CancellationSignal,
        callback: OutcomeReceiver<BeginGetCredentialResponse,
                GetCredentialException>
    ) {
        val entries = mutableListOf<CredentialEntry>()

        for (option in request.beginGetCredentialOptions) {
            if (option.type == Credential.TYPE_PASSWORD_CREDENTIAL) {
                // Look up stored credentials for the calling app
                val stored = lookupPasswords(request.callingAppInfo.packageName)
                for (cred in stored) {
                    entries.add(
                        CredentialEntry.Builder(
                            option.id,
                            createPendingIntent(cred.id)
                        )
                        .build()
                    )
                }
            }
        }

        callback.onResult(
            BeginGetCredentialResponse.Builder()
                .setCredentialEntries(entries)
                .build()
        )
    }

    override fun onBeginCreateCredential(
        request: BeginCreateCredentialRequest,
        cancellationSignal: CancellationSignal,
        callback: OutcomeReceiver<BeginCreateCredentialResponse,
                CreateCredentialException>
    ) {
        callback.onResult(
            BeginCreateCredentialResponse.Builder()
                .addCreateEntry(
                    CreateEntry.Builder("Save to Demo Provider",
                        createSavePendingIntent()
                    ).build()
                ).build()
        )
    }

    override fun onClearCredentialState(
        request: ClearCredentialStateRequest,
        cancellationSignal: CancellationSignal,
        callback: OutcomeReceiver<Void, ClearCredentialStateException>
    ) {
        // Clear any cached credential state
        callback.onResult(null)
    }
}
```

**4. 客户端使用：**

```kotlin
val credentialManager = getSystemService(CredentialManager::class.java)

// Get a credential
val getRequest = GetCredentialRequest.Builder()
    .addCredentialOption(
        GetPasswordOption()
    )
    .build()

credentialManager.getCredential(
    context = this,
    request = getRequest,
    cancellationSignal = null,
    executor = mainExecutor,
    callback = object : OutcomeReceiver<GetCredentialResponse,
            GetCredentialException> {
        override fun onResult(result: GetCredentialResponse) {
            // Handle credential: result.credential.data
        }
        override fun onError(error: GetCredentialException) {
            // Handle error
        }
    }
)
```

### 41.9.4 调试提供者通信

**启用详细日志：**

```bash
adb shell setprop log.tag.CredentialManager VERBOSE
adb logcat -s CredentialManager
```

**监控提供者绑定：**

```bash
adb logcat | grep -E "CredentialManagerServiceImpl|RemoteCredentialService"
```

**检查超时问题：**

```bash
# The 3-second timeout is logged when providers are slow
adb logcat | grep "Remote provider response timed"
```

### 41.9.5 凭证描述 API

**检查描述 API 是否已启用：**

```bash
adb shell device_config get credential enable_credential_description_api
```

**为测试启用它：**

```bash
adb shell device_config put credential enable_credential_description_api true
```

### 41.9.6 测试 Passkey 流程

要测试 passkey 创建和认证：

1. 设置一个 WebAuthn 依赖方（或使用 webauthn.io 进行测试）
2. 启用一个支持 passkey 的提供者（例如 Google 密码管理器）
3. 在测试应用或浏览器中：

```kotlin
// Create a passkey
val createRequest = CreateCredentialRequest(
    "androidx.credentials.TYPE_PUBLIC_KEY_CREDENTIAL",
    Bundle().apply {
        putString(
            "androidx.credentials.BUNDLE_KEY_REQUEST_JSON",
            """{"rp":{"id":"example.com","name":"Example"},
               "user":{"id":"dXNlcg","name":"user@example.com"},
               "challenge":"Y2hhbGxlbmdl",
               "pubKeyCredParams":[{"type":"public-key","alg":-7}],
               "authenticatorSelection":{"residentKey":"required"}}"""
        )
    }
)
credentialManager.createCredential(context, createRequest, ...)
```

### 41.9.7 DeviceConfig 标志

凭证管理器遵循几个 `DeviceConfig` 标志：

| 标志 | 命名空间 | 用途 |
|---|---|---|
| `enable_credential_manager` | `credential` | 主启用/禁用开关 |
| `enable_credential_description_api` | `credential` | 启用基于注册表的匹配 |

```bash
# Check if Credential Manager is enabled
adb shell device_config get credential enable_credential_manager

# Disable for testing
adb shell device_config put credential enable_credential_manager false
```

### 41.9.8 关键日志消息序列

在追踪完整的获取凭证流程时，请按顺序查找以下日志消息：

```
CredentialManager: starting executeGetCredential with callingPackage: com.example.app
CredentialManager: CredentialManagerServiceImpl constructed for: com.provider/.Service
CredentialManager: Provider session created and being added for: com.provider/.Service
CredentialManager: Status changed for: com.provider/.Service, with status: CREDENTIALS_RECEIVED
CredentialManager: Provider status changed - ui invocation is needed
CredentialManager: For ui, provider data size: 1
CredentialManager: onFinalResponseReceived from: com.provider/.Service
CredentialManager: finishing session with propagateCancellation false
```

---
## 总结

Credential Manager 框架将 Android 凭据处理从零散的 API 集合转变为统一、安全且可扩展的系统。其架构基于以下几个关键支柱：

- **`CredentialManagerService`** 协调整个流程，管理每个用户的提供者实例和请求会话
- **两阶段协议（begin/finalize）** 确保凭据材料不会不必要地加载或暴露给系统
- **`ProviderSession` 状态机** 通过定义良好的生命周期跟踪每个提供者的进度
- **`RemoteCredentialService`** 处理与提供者进程的异步绑定和通信，并设有严格的超时机制
- **`CredentialDescriptionRegistry`** 实现数字凭据用例的高效路由
- **系统中介的 UI** 通过 `CredentialManagerUi` 确保用户始终看到可信的凭据选择器

该框架通过同一统一路径支持密码、通行密钥（FIDO2/WebAuthn）和数字身份凭据，并通过提供者能力系统为未来的凭据类型提供可扩展性。