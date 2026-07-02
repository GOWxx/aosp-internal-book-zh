# 第51章：人工智能、应用功能与计算机控制

Android 已从仅仅「运行」应用的平台进化为能够「理解」应用的平台。一系列设备端智能服务现在将用户意图与应用行为连接起来：**AppFunctions** 框架允许助手通过类型化远程过程调用（RPC）合约调用任意应用功能；**Computer Control** 赋予 AI 智能体一个虚拟显示屏，使其能够点击、滑动和截图；**OnDeviceIntelligence** 在隔离的沙箱中运行大型机器学习模型——包括大语言模型（LLM）以及其他生成式或大规模推理工作负载；**NNAPI** 则为任何原生工作负载开放硬件加速器。与 AppSearch、Content Capture、AdServices 和 Federated Learning 一起，这些子系统共同构成了 Android 的人工智能神经系统。

本章追踪每一层——从公开的 SDK 类向下通过 AIDL 接口，进入 system_server 服务实现，再到远端沙箱或硬件抽象层（HAL）进程。每条代码路径都有当前 AOSP 源代码树中的真实源文件作为支撑。

---
## 51.1 AOSP AI 全景

在详细审视任何单一框架之前，先对整个 AOSP 的 AI/ML 表面进行概览性了解会有所帮助。以下图表展示了主要子系统、它们跨越的进程边界以及连接它们的数据流。

```mermaid
graph TB
    subgraph "App Process"
        APP[Third-Party / System App]
        AFM[AppFunctionManager]
        ODIM[OnDeviceIntelligenceManager]
        NNAPI_C["NNAPI C API"]
        CCExt[ComputerControlExtensions]
        ASM[AppSearchManager]
        TCM[TextClassifierManager]
        CCM[ContentCaptureManager]
        APM[AppPredictionManager]
        TM[TopicsManager]
    end

    subgraph "system_server"
        AFMS[AppFunctionManagerServiceImpl]
        ODIMS[OnDeviceIntelligenceManagerService]
        VDM[VirtualDeviceManager]
        CCS_SVC[ComputerControlSession Service]
        CCAS[ContentCaptureManagerService]
        TCMS[TextClassificationManagerService]
        APMS[AppPredictionManagerService]
    end

    subgraph "Target App Process"
        AFS[AppFunctionService]
    end

    subgraph "Isolated / Sandboxed Process"
        ODSIS[OnDeviceSandboxedInferenceService]
        ITS[IsolatedTrainingService]
    end

    subgraph "HAL / Driver Process"
        NNHAL["NNAPI HAL (IDevice)"]
        ACCEL["GPU / DSP / NPU"]
    end

    subgraph "Mainline Modules"
        APS["AppSearch Module"]
        NNM["NeuralNetworks Module"]
        ODP["OnDevicePersonalization Module"]
        ADS["AdServices Module"]
    end

    APP --> AFM
    APP --> ODIM
    APP --> NNAPI_C
    APP --> CCExt
    APP --> ASM
    APP --> TCM
    APP --> CCM
    APP --> APM
    APP --> TM

    AFM -- "Binder IPC" --> AFMS
    AFMS -- "bindService" --> AFS
    ODIM -- "Binder IPC" --> ODIMS
    ODIMS -- "isolated bind" --> ODSIS
    CCExt -- "Binder IPC" --> VDM
    VDM --> CCS_SVC
    CCM -- "Binder IPC" --> CCAS
    TCM -- "Binder IPC" --> TCMS
    APM -- "Binder IPC" --> APMS
    ASM -- "Binder IPC" --> APS

    NNAPI_C --> NNM
    NNM --> NNHAL
    NNHAL --> ACCEL

    ODP --> ITS
    ADS --> TM
```

### 51.1.1 AOSP 智能子系统分类

| 子系统 | API 级别 | 模块？ | 用途 |
|-----------|-----------|---------|---------|
| **AppFunctions** | 16（引入），在 Android 17 中成熟 | 否（框架） | 类型化的跨应用函数调用、运行时注册、观察 |
| **Computer Control** | 16（Android 16） | 否（框架 + 扩展库） | 通过虚拟显示屏实现 AI 驱动的 UI 自动化 |
| **OnDeviceIntelligence** | 15+ | NeuralNetworks 模块 | 沙盒化 LLM/ML 推理 |
| **NNAPI** | 8.1+ | NeuralNetworks 模块 | 硬件加速的神经网络推理 |
| **AppSearch** | 12+ | AppSearch 模块 | 设备端全文搜索与索引 |
| **Content Capture** | 10+ | 否（框架） | 实时 UI 结构捕获，用于智能处理 |
| **TextClassifier** | 8.0+ | 否（框架） | 实体识别、语言检测 |
| **AppPrediction** | 10+ | 否（框架） | 基于用法的应用排名 |
| **OnDevicePersonalization** | 14+ | ODP 模块 | 联邦计算、隔离训练 |
| **AdServices** | 13+ | AdServices 模块 | 保护隐私的广告定向（Topics、FLEDGE） |

### 51.1.2 跨领域设计主题

每个 AI 子系统都重复出现以下几个架构主题：

1. **进程隔离。** 智能服务运行在隔离或沙盒化进程中。`OnDeviceSandboxedInferenceService` 声明了 `android:isolatedProcess="true"`。`IsolatedTrainingService` 在独立进程中加载 TFLite。就连 `ComputerControlSession` 也是通过与默认显示屏分离的虚拟显示屏来运作的。

2. **基于类型化契约而非开放式 Bundle。** AppFunctions 使用 `GenericDocument`（来自 AppSearch）作为其参数传输格式。ODI 使用 `PersistableBundle` 作为特征/请求元数据。两者都鼓励 SDK 级别的类型化包装。

3. **AppSearch 作为通用元数据存储。** 应用函数元数据、应用预测数据以及内容捕获智能都汇聚到 AppSearch 中进行索引和发现。

4. **基于权限的访问与许可名单。** AppFunctions 将执行权限门槛设为 `EXECUTE_APP_FUNCTIONS`（或 `EXECUTE_APP_FUNCTIONS_SYSTEM`），并且需要通过平台 `AllowlistManager`（`frameworks/base/core/java/android/os/allowlist/AllowlistManager.java`）提供的已签名代理许可名单。Computer Control 需要 `ACCESS_COMPUTER_CONTROL` 权限。ODI 需要 `USE_ON_DEVICE_INTELLIGENCE` 权限。AdServices 需要 `ACCESS_ADSERVICES_TOPICS` 权限。

5. **取消传播。** 几乎所有异步 API 都会通过 Binder 边界传递 `ICancellationSignal` 传输对象，允许调用方中止长时间运行的推理或函数执行。
## 51.2 AppFunctions 框架

AppFunctions 框架在 Android 16 中作为 Beta 功能引入，在 Android 17 中正式全面可用。它提供了一种标准化机制，让 AI 助手（agent）可以发现并调用任意应用（target）暴露的功能。助手可以说“将 XYZ 保存到我的笔记”，框架会将请求路由到适当的 `AppFunctionService` 实现，而助手无需对笔记应用有任何编译时依赖。

Android 17 大幅扩展了该框架，使其远远超越了最初仅基于静态清单的模型。主要新增功能（本章后续将详细说明）包括：

- **运行时（动态）函数注册**：应用可以在 `Activity` 或 `Service` 中于运行时注册 `AppFunction` 回调，而无需声明独立的 `AppFunctionService` 组件（`registerAppFunction`，由 `FLAG_ENABLE_DYNAMIC_APP_FUNCTIONS` 控制）。
- **一流的发现、状态和观察 API** 已移至 `AppFunctionManager`：`searchAppFunctions`、`getAppFunctionStates`、`getAppFunctionActivityStates` 和 `observeAppFunctions`。
- **访问管理框架**：每个（agent, target）的访问状态和标志、面向用户的管理界面，以及由平台 `AllowlistManager` 提供的已签名 agent 白名单（而非 `DeviceConfig` 字符串）。
- **新权限**：`DISCOVER_APP_FUNCTIONS`（仅发现，不执行）和 `EXECUTE_APP_FUNCTIONS_SYSTEM`（特权系统 agent，可绕过白名单），以及原有的 `EXECUTE_APP_FUNCTIONS`。

**源代码树概览（Android 17）：**

```
frameworks/base/core/java/android/app/appfunctions/
    AppFunctionManager.java              -- Client-side system service
    AppFunctionService.java              -- Abstract base for static target apps
    AppFunction.java                     -- Runtime function callback interface
    RegisterAppFunctionRequest.java      -- Runtime registration request
    ExecuteAppFunctionRequest.java       -- Request parcelable
    ExecuteAppFunctionResponse.java      -- Response parcelable
    AppFunctionException.java            -- Typed error hierarchy
    AppFunctionMetadata.java             -- Static + runtime function metadata
    AppFunctionName.java                 -- (package, identifier) function name
    AppFunctionState.java                -- Runtime enabled/visibility state
    AppFunctionActivityId.java           -- Activity-scoped function key
    AppFunctionSearchSpec.java           -- Discovery query spec
    AppFunctionObserver.java             -- Change-observation callback
    AppFunctionAccessServiceInterface.java -- LocalService for access checks
    IAppFunctionManager.aidl             -- System server AIDL
    IAppFunctionService.aidl             -- Static target app AIDL (oneway)
    IAppFunctionExecutor.aidl            -- Runtime executor AIDL
    IExecuteAppFunctionCallback.aidl     -- Async result callback
    ICancellationCallback.aidl           -- Cancellation transport
    ...
frameworks/base/services/appfunctions/
    java/com/android/server/appfunctions/
        AppFunctionManagerService.java                -- SystemService wrapper
        AppFunctionManagerServiceImpl.java            -- IAppFunctionManager.Stub
        RemoteServiceCallerImpl.java                  -- Service binding logic
        CallerValidatorImpl.java                      -- Permission + allowlist enforcement
        MetadataSyncAdapter.java                      -- AppSearch metadata sync
        AppFunctionsLoggerWrapper.java                -- Statsd interaction logging
        allowlist/SystemAppFunctionAllowlistReader.java  -- AllowlistManager-backed reader
        dynamic/MultiUserDynamicAppFunctionRegistry.java -- Runtime registrations
        reader/AppFunctionMetadataReader.java         -- Static + dynamic metadata reads
        observer/AppFunctionMetadataObserver.java     -- AppSearch change observers
        ...
frameworks/base/services/permission/java/com/android/server/permission/access/appfunction/
    AppFunctionAccessService.kt                       -- Persists (agent, target) access state
```

### 51.2.1 架构概览

```mermaid
sequenceDiagram
    participant Agent as Agent App
    participant AFM as AppFunctionManager
    participant SS as system_server (AppFunctionManagerServiceImpl)
    participant AFS as Target App (AppFunctionService)

    Agent->>AFM: executeAppFunction(request, callback)
    AFM->>SS: IAppFunctionManager.executeAppFunction(aidlRequest, callback)
    Note over SS: Validate permissions, Check agent allowlist, Check enabled state
    SS->>AFS: bindService(ACTION AppFunctionService)
    SS->>AFS: IAppFunctionService.executeAppFunction(request, callingPackage, signingInfo, cancellationCallback, resultCallback)
    AFS-->>AFS: onExecuteFunction(request, callingPackage, signingInfo, cancellationSignal, outcomeReceiver)
    AFS->>SS: IExecuteAppFunctionCallback.onSuccess(response)
    SS->>AFM: IExecuteAppFunctionCallback.onSuccess(response)
    AFM->>Agent: OutcomeReceiver.onResult(response)
```

### 51.2.2 客户端：AppFunctionManager

`AppFunctionManager` 作为系统服务注册，服务于 `Context.APP_FUNCTION_SERVICE`：

```
// frameworks/base/core/java/android/app/appfunctions/AppFunctionManager.java

@FlaggedApi(FLAG_ENABLE_APP_FUNCTION_MANAGER)
@SystemService(Context.APP_FUNCTION_SERVICE)
public final class AppFunctionManager {
```

主要 API 是 `executeAppFunction()`，它接受四个参数。在 Android 17 中，权限要求是 `anyOf` 两个执行权限（应用也可以无需权限执行自身函数）：

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunctionManager.java

@FlaggedApi(FLAG_ENABLE_APP_FUNCTION_PERMISSION_V2)
@RequiresPermission(
        anyOf = {
            Manifest.permission.EXECUTE_APP_FUNCTIONS,
            Manifest.permission.EXECUTE_APP_FUNCTIONS_SYSTEM
        },
        conditional = true)
@UserHandleAware
public void executeAppFunction(
        @NonNull ExecuteAppFunctionRequest request,
        @NonNull @CallbackExecutor Executor executor,
        @NonNull CancellationSignal cancellationSignal,
        @NonNull OutcomeReceiver<ExecuteAppFunctionResponse, AppFunctionException> callback) {
```

在内部，管理器将公共请求包装成一个 `ExecuteAppFunctionAidlRequest`，该请求添加了调用者身份和时间信息：

```java
ExecuteAppFunctionAidlRequest aidlRequest =
        new ExecuteAppFunctionAidlRequest(
                request,
                mContext.getUser(),
                mContext.getPackageName(),
                /* requestTime= */ SystemClock.elapsedRealtime(),
                /* requestWallTime= */ System.currentTimeMillis());
```

Binder 调用返回一个 `ICancellationSignal` 传输对象，该对象与调用者的 `CancellationSignal` 相连：

```java
ICancellationSignal cancellationTransport =
        mService.executeAppFunction(
                aidlRequest,
                new IExecuteAppFunctionCallback.Stub() {
                    @Override
                    public void onSuccess(ExecuteAppFunctionResponse result) {
                        executor.execute(() -> callback.onResult(result));
                    }
                    @Override
                    public void onError(AppFunctionException exception) {
                        executor.execute(() -> callback.onError(exception));
                    }
                });
if (cancellationTransport != null) {
    cancellationSignal.setRemote(cancellationTransport);
}
```

### 51.2.3 启用状态管理

每个应用函数都有一个三态生命周期：

| 常量 | 值 | 含义 |
|----------|-------|--------|
| `APP_FUNCTION_STATE_DEFAULT` | 0 | 重置为默认状态（通常为启用） |
| `APP_FUNCTION_STATE_ENABLED` | 1 | 显式启用 |
| `APP_FUNCTION_STATE_DISABLED` | 2 | 显式禁用 |

应用通过 `setAppFunctionEnabled()` 控制自身函数：

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunctionManager.java

@UserHandleAware
public void setAppFunctionEnabled(
        @NonNull String functionIdentifier,
        @EnabledState int newEnabledState,
        @NonNull Executor executor,
        @NonNull OutcomeReceiver<Void, Exception> callback) {
```

启用状态以 `AppFunctionRuntimeMetadata` 文档形式持久化存储在 AppSearch 中，该文档与描述函数结构的 `AppFunctionStaticMetadata` 是分开的。

`setAppFunctionEnabled` **仅**适用于由静态 `AppFunctionService` 组件支持的函数。通过 `registerAppFunction`（51.2.x）注册的运行时函数在其注册有效期间一直处于启用状态，因此其启用状态由 `registerAppFunction` / `AppFunctionRegistration.unregister` 管理，而非此方法；对运行时注册的函数调用此方法将抛出 `IllegalArgumentException`。

Android 17 还公开了完整的运行时状态，而不仅仅是启用位。`AppFunctionState` 可包裹类（`frameworks/base/core/java/android/app/appfunctions/AppFunctionState.java`）携带函数的 `AppFunctionName`、`isEnabled` 和可见性，并通过 `AppFunctionManager.getAppFunctionStates(...)`（参见 51.2.x）批量读取。

### 51.2.4 访问控制模型

AppFunctions 访问模型在三个层级上运作：

```mermaid
graph TD
    A[Permission Check] --> B{Has EXECUTE_APP_FUNCTIONS?}
    B -->|No| C[ERROR_DENIED]
    B -->|Yes| D{Agent in allowlist?}
    D -->|No| E[ACCESS_REQUEST_STATE_UNREQUESTABLE]
    D -->|Yes| F{Access flags check}
    F --> G{User granted?}
    G -->|Yes| H[Execute function]
    G -->|No| I{Pregranted?}
    I -->|Yes| H
    I -->|No| J[ACCESS_REQUEST_STATE_DENIED]
```

访问标志是一个位掩码，按（agent, target）对存储。常量定义在 `AppFunctionManager`（`ACCESS_FLAG_*`）中：

| 标志 | 值 | 含义 |
|------|-------|--------|
| `ACCESS_FLAG_PREGRANTED` | `1` | 系统预先授予访问权限 |
| `ACCESS_FLAG_UPGRADE_GRANTED` | `1 << 1` | 作为系统升级的一部分授予 |
| `ACCESS_FLAG_USER_GRANTED` | `1 << 2` | 用户通过 UI 显式授予 |
| `ACCESS_FLAG_USER_DENIED` | `1 << 3` | 用户通过 UI 显式拒绝（覆盖 `PREGRANTED`） |
| `ACCESS_FLAG_OTHER_GRANTED` | `1 << 4` | 通过 ADB 或其他机制授予 |
| `ACCESS_FLAG_OTHER_DENIED` | `1 << 5` | 通过 ADB 或自行撤销拒绝 |

在 Android 17 中，agent 白名单不再是 `DeviceConfig` 字符串。它由平台 `AllowlistManager`（`frameworks/base/core/java/android/os/allowlist/AllowlistManager.java`）提供服务，该管理器将已签名的 agent 包映射到它可以访问的目标包集合（一个以包名加证书摘要为键的 `SignedPackage`，并带有针对“所有目标”的通配符目标）。AppFunctions 服务通过 `SystemAppFunctionAllowlistReader`（`frameworks/base/services/appfunctions/.../allowlist/SystemAppFunctionAllowlistReader.java`）读取它，该读取器在 `LruCache` 中缓存每个 agent 的结果：

```java
// frameworks/base/services/appfunctions/.../allowlist/SystemAppFunctionAllowlistReader.java

public class SystemAppFunctionAllowlistReader implements AppFunctionAllowlistReader {
    private final LruCache<SignedPackage, ArraySet<String>> mCache;
    private final AllowlistManager mAllowlistManager;

    @Override
    public CompletableFuture<Boolean> isAllowlisted(
            String agentPackage, String targetPackageName, int userId) { ... }
}
```

`CallerValidatorImpl` 在任何执行之前检查运行时权限和此白名单。持有 `EXECUTE_APP_FUNCTIONS_SYSTEM` 的 agent 被视为特权系统 agent，完全跳过白名单；仅持有 `EXECUTE_APP_FUNCTIONS` 的 agent 必须针对目标进行白名单授权。

### 51.2.5 AIDL 接口

该框架定义了两个 AIDL 接口——一个面向客户端，一个面向目标应用。

**IAppFunctionManager**（客户端到系统服务）。该接口在 Android 17 中大幅增长，以承载发现、观察、运行时注册和访问管理功能：

```
// frameworks/base/core/java/android/app/appfunctions/IAppFunctionManager.aidl

interface IAppFunctionManager {
    ICancellationSignal executeAppFunction(
        in ExecuteAppFunctionAidlRequest request,
        in IExecuteAppFunctionCallback callback);

    // Discovery and observation
    void observeAppFunctions(
        in AppFunctionAidlSearchSpec aidlSearchSpec,
        in IObserveAppFunctionChangesCallback callback);
    void unregisterAppFunctionObserver(
        in String callingPackage, in UserHandle userHandle,
        in IObserveAppFunctionChangesCallback callback);
    void getAppFunctionStates(
        in List<AppFunctionName> appFunctionNames,
        in String callingPackageName, int targetUserId,
        in IGetAppFunctionStatesCallback callback);
    void getAppFunctionActivityStates(
        in List<AppFunctionActivityId> activityIds,
        in String callingPackageName, int targetUserId,
        in IGetAppFunctionActivityStatesCallback callback);

    // Enabled-state lifecycle
    void isAppFunctionEnabled(
        in String callingPackage, in String targetPackage,
        in String functionIdentifier, in UserHandle userHandle,
        in IIsAppFunctionEnabledCallback callback);
    void setAppFunctionEnabled(
        in String callingPackage, in String functionIdentifier,
        in UserHandle userHandle, int enabledState,
        in ISetAppFunctionEnabledCallback callback);

    // Runtime (dynamic) registration
    void registerAppFunctions(in String packageName, in List<String> functionIds,
        in IAppFunctionExecutor executor, in IBinder activityToken);
    void unregisterAppFunctions(in String packageName, in List<String> functionIds,
        in IAppFunctionExecutor executor);

    // Access management
    int getAccessRequestState(in String agentPackageName, int agentUserId,
        in String targetPackageName, int targetUserId);
    int getAccessFlags(in String agentPackageName, int agentUserId,
        in String targetPackageName, int targetUserId);
    boolean updateAccessFlags(in String agentPackageName, int agentUserId,
        in String targetPackageName, int targetUserId, int flagMask, int flags);
    void revokeSelfAccess(in String targetPackageName);
    List<String> getValidAgents(int userId);
    List<String> getValidTargets(int targetUserId);
    Intent createRequestAccessIntent(in String targetPackageName);
    void addOnAccessChangedListener(IOnAppFunctionAccessChangeListener listener, int userId);
    void removeOnAccessChangedListener(IOnAppFunctionAccessChangeListener listener, int userId);
}
```

注意不同的启用状态回调：用于查询路径的 `IIsAppFunctionEnabledCallback` 和用于变更路径的 `ISetAppFunctionEnabledCallback`。运行时注册路径传递一个 `IAppFunctionExecutor`（系统为动态注册函数调用的进程内回调），而不是绑定一个独立的组件。

**IAppFunctionService**（系统服务到目标应用，`oneway`）：

```
// frameworks/base/core/java/android/app/appfunctions/IAppFunctionService.aidl

oneway interface IAppFunctionService {
    void executeAppFunction(
        in ExecuteAppFunctionRequest request,
        in String callingPackage,
        in android.content.pm.SigningInfo callingPackageSigningInfo,
        in ICancellationCallback cancellationCallback,
        in IExecuteAppFunctionCallback callback);
}
```

`oneway` 修饰符至关重要：系统服务不会阻塞等待目标应用完成。结果通过 `IExecuteAppFunctionCallback` 流回。

### 51.2.6 目标端：AppFunctionService

目标应用继承 `AppFunctionService` 并实现一个抽象方法：

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunctionService.java

@MainThread
public abstract void onExecuteFunction(
        @NonNull ExecuteAppFunctionRequest request,
        @NonNull String callingPackage,
        @NonNull SigningInfo callingPackageSigningInfo,
        @NonNull CancellationSignal cancellationSignal,
        @NonNull OutcomeReceiver<ExecuteAppFunctionResponse, AppFunctionException> callback);
```

该服务强制只有系统服务（持有 `BIND_APP_FUNCTION_SERVICE`）才能调用它：

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunctionService.java

if (context.checkCallingPermission(BIND_APP_FUNCTION_SERVICE)
        == PERMISSION_DENIED) {
    throw new SecurityException("Can only be called by the system server.");
}
```

清单声明需要绑定权限：

```xml
<service android:name=".YourService"
       android:permission="android.permission.BIND_APP_FUNCTION_SERVICE">
    <intent-filter>
      <action android:name="android.app.appfunctions.AppFunctionService" />
    </intent-filter>
</service>
```

### 51.2.7 请求与响应的有线格式

`ExecuteAppFunctionRequest` 和 `ExecuteAppFunctionResponse` 都使用 AppSearch 的 `GenericDocument` 作为其参数有线格式。这样做并非随意——它确保函数参数可以由 AppSearch 已知的架构进行索引和查询。

**请求：**

```java
// frameworks/base/core/java/android/app/appfunctions/ExecuteAppFunctionRequest.java

public final class ExecuteAppFunctionRequest implements Parcelable {
    @NonNull private final String mTargetPackageName;
    @NonNull private final String mFunctionIdentifier;
    @NonNull private final Bundle mExtras;
    @NonNull private final GenericDocumentWrapper mParameters;
    @Nullable private final AppInteractionAttribution mAttribution;
```

**响应：**

```java
// frameworks/base/core/java/android/app/appfunctions/ExecuteAppFunctionResponse.java

public final class ExecuteAppFunctionResponse implements Parcelable {
    public static final String PROPERTY_RETURN_VALUE = "androidAppfunctionsReturnValue";
    @NonNull private final GenericDocumentWrapper mResultDocumentWrapper;
    @NonNull private final Bundle mExtras;
    @NonNull private final List<AppFunctionUriGrant> mUriGrants;
```

返回值位于结果 `GenericDocument` 中的键 `PROPERTY_RETURN_VALUE` 下。`AppFunction SDK`（一个独立的 Jetpack 库）提供了类型化的包装器，用于打包/解包这些文档。

### 51.2.8 归因与交互日志记录

每次执行都可以携带一个 `AppInteractionAttribution`，描述触发该执行的交互。在 Android 17 中，此归因类型已从 appfunctions 包提升到 `android.app`，以便与更广泛的 App Interaction API 共享，并且受 `FLAG_ENABLE_APP_INTERACTION_API` 控制：

```java
// frameworks/base/core/java/android/app/AppInteractionAttribution.java

public static final int INTERACTION_TYPE_OTHER = 0;        // custom string required
public static final int INTERACTION_TYPE_USER_QUERY = 1;
public static final int INTERACTION_TYPE_USER_SCHEDULED = 2;
```

归因包含交互类型、一个可选的自定义类型字符串（当类型为 `INTERACTION_TYPE_OTHER` 时）以及一个可选的交互 `Uri`，该 URI 链接回原始上下文。隐私 UI 使用它向用户解释*为什么*一个函数运行了。

Android 17 并非持久化每次调用的历史数据库，而是将每次执行记录到平台指标管道（statsd）。系统服务的 `AppFunctionsLoggerWrapper`（`frameworks/base/services/appfunctions/.../AppFunctionsLoggerWrapper.java`）在共享后台执行器上运行，并为每次成功或错误发出结构化事件，标准化公共归因常量并标记函数类型：

```java
// frameworks/base/services/appfunctions/.../AppFunctionsLoggerWrapper.java

static final int FUNCTION_TYPE_UNSPECIFIED = 0;
static final int FUNCTION_TYPE_STATIC = 1;          // AppFunctionService-backed
static final int FUNCTION_TYPE_DYNAMIC_GLOBAL = 2;  // registerAppFunction (Service/global)
static final int FUNCTION_TYPE_DYNAMIC_ACTIVITY = 3;// registerAppFunction (Activity-scoped)

void logAppFunctionSuccess(
        ExecuteAppFunctionAidlRequest request,
        ExecuteAppFunctionResponse response,
        int callingUid,
        long executionStartTimeMillis,
        @AppFunctionMetadata.AppFunctionType int appFunctionType) { ... }
```

记录的事件捕获调用 UID、目标、从请求的 `AppInteractionAttribution` 派生的交互类型、函数类型（静态与动态、全局与活动作用域）、响应代码以及从服务绑定完成后测量的执行延迟。

### 51.2.9 错误处理

`AppFunctionException` 定义了一个分类错误代码方案：

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunctionException.java

// Request errors (1000-1999)
public static final int ERROR_DENIED = 1000;
public static final int ERROR_INVALID_ARGUMENT = 1001;
public static final int ERROR_DISABLED = 1002;
public static final int ERROR_FUNCTION_NOT_FOUND = 1003;

// System errors (2000-2999)
public static final int ERROR_SYSTEM_ERROR = 2000;
public static final int ERROR_CANCELLED = 2001;
public static final int ERROR_ENTERPRISE_POLICY_DISALLOWED = 2002;

// App errors (3000-3999)
public static final int ERROR_APP_UNKNOWN_ERROR = 3000;
```

`getErrorCategory()` 方法将范围映射到类别：

```java
public int getErrorCategory() {
    if (mErrorCode >= 1000 && mErrorCode < 2000) return ERROR_CATEGORY_REQUEST_ERROR;
    if (mErrorCode >= 2000 && mErrorCode < 3000) return ERROR_CATEGORY_SYSTEM;
    if (mErrorCode >= 3000 && mErrorCode < 4000) return ERROR_CATEGORY_APP;
    return ERROR_CATEGORY_UNKNOWN;
}
```

### 51.2.10 系统服务实现

一个精简的 `SystemService`，`frameworks/base/services/appfunctions/java/com/android/server/appfunctions/AppFunctionManagerService.java`，构造并发布 Binder，位于 `Context.APP_FUNCTION_SERVICE` 下，并转发用户生命周期。真正的逻辑位于 `AppFunctionManagerServiceImpl` 中，它继承 `IAppFunctionManager.Stub` 并协调由 `SystemService` 连接的协作者：

```java
// frameworks/base/services/appfunctions/.../AppFunctionManagerServiceImpl.java

public class AppFunctionManagerServiceImpl extends IAppFunctionManager.Stub {
    private final RemoteServiceCaller<IAppFunctionService> mRemoteServiceCaller;
    private final CallerValidator mCallerValidator;
    private final AppFunctionsLoggerWrapper mLoggerWrapper;
    private final IUriGrantsManager mUriGrantsManager;
    private final UriGrantsManagerInternal mUriGrantsManagerInternal;
    private final MultiUserDynamicAppFunctionRegistry mDynamicAppFunctionRegistry;
    private final AppFunctionMetadataReader mAppFunctionMetadataReader;
    private final AppFunctionMetadataObserver mAppFunctionMetadataObserver;
    private final VisibilityHelper mVisibilityHelper;
    private final ActivityTaskManagerInternal mActivityTaskManagerInternal;
    // Access checks delegate to the permission subsystem, when enabled:
    private final AppFunctionAccessServiceInterface mAppFunctionAccessService;
    ...
```

关键支持类：

| 类 | 职责 |
|-------|---------------|
| `RemoteServiceCallerImpl` | 绑定到目标 `AppFunctionService`，管理连接生命周期 |
| `CallerValidatorImpl` | 强制执行 `EXECUTE_APP_FUNCTIONS` / `EXECUTE_APP_FUNCTIONS_SYSTEM`，检查白名单 |
| `MetadataSyncAdapter` | 在包变更时将静态函数元数据同步到 AppSearch |
| `AppFunctionPackageMonitor` | 监控包的安装/更新/删除 |
| `MultiUserDynamicAppFunctionRegistry` | 按用户持有运行时（`registerAppFunction`）注册 |
| `AppFunctionMetadataReader` | 读取静态（AppSearch）和动态元数据，用于发现/状态 |
| `AppFunctionMetadataObserver` | 通过 AppSearch 变更观察者驱动 `observeAppFunctions` |
| `SystemAppFunctionAllowlistReader` | 通过 `AllowlistManager` 解析已签名 agent 白名单 |
| `AppFunctionsLoggerWrapper` | 为每次执行发出 statsd 交互事件 |
| `AppFunctionAccessService`（权限子系统） | 持久化每个（agent, target）访问状态和标志 |

### 51.2.11 通过 AppSearch 进行函数发现

当安装、更新包或设备启动时，`MetadataSyncAdapter` 从目标应用的 `AppFunctionService` 中提取应用函数元数据，并将其作为 `AppFunctionStaticMetadata` 文档索引到 AppSearch 中。Agent 通过查询 AppSearch 来发现函数：

```mermaid
sequenceDiagram
    participant PM as PackageManager
    participant MSync as MetadataSyncAdapter
    participant AS as AppSearch

    PM->>MSync: onPackageChanged(pkg)
    MSync->>MSync: Extract static metadata from AppFunctionService
    MSync->>AS: PutDocumentsRequest(AppFunctionStaticMetadata)
    AS-->>MSync: success

    Note over AS: AppFunctionStaticMetadata now queryable by agents with package visibility
```

### 51.2.12 SafeOneTimeExecuteAppFunctionCallback

一个关键的防御性包装器确保一次性交付：

```java
// frameworks/base/core/java/android/app/appfunctions/SafeOneTimeExecuteAppFunctionCallback.java

public class SafeOneTimeExecuteAppFunctionCallback {
    private final AtomicBoolean mOnResultCalled = new AtomicBoolean(false);
    @NonNull private final IExecuteAppFunctionCallback mCallback;
    @Nullable private final CompletionCallback mCompletionCallback;
    @Nullable private final BeforeCompletionCallback mBeforeCompletionCallback;
    private final AtomicLong mExecutionStartTimeAfterBindMillis = new AtomicLong();

    public void onResult(@NonNull ExecuteAppFunctionResponse result) {
        if (!mOnResultCalled.compareAndSet(false, true)) {
            Log.w(TAG, "Ignore subsequent calls to onResult/onError()");
            return;
        }
        try {
            if (mBeforeCompletionCallback != null) {
                mBeforeCompletionCallback.beforeOnSuccess(result);
            }
            mCallback.onSuccess(result);
            if (mCompletionCallback != null) {
                mCompletionCallback.finalizeOnSuccess(
                        result, mExecutionStartTimeAfterBindMillis.get());
            }
        } catch (RemoteException ex) {
            Log.w(TAG, "Failed to invoke the callback", ex);
        }
    }

    public void onError(@NonNull AppFunctionException error) {
        if (!mOnResultCalled.compareAndSet(false, true)) {
            Log.w(TAG, "Ignore subsequent calls to onResult/onError()");
            return;
        }
        try {
            mCallback.onError(error);
            if (mCompletionCallback != null) {
                mCompletionCallback.finalizeOnError(
                        error, mExecutionStartTimeAfterBindMillis.get());
            }
        } catch (RemoteException ex) {
            Log.w(TAG, "Failed to invoke the callback", ex);
        }
    }
```

这种设计模式至关重要，因为：

1. **目标应用可能多次回调**——`AppFunctionService` 是第三方代码，可能错误地两次调用回调。`AtomicBoolean.compareAndSet()` 确保只有第一次调用成功。

2. **RemoteException 吞没**——如果结果到达时调用进程已死亡，`RemoteException` 将被记录并吞没，而不是导致系统服务崩溃。

3. **完成钩子**——`BeforeCompletionCallback` 和 `CompletionCallback` 允许系统服务在回调交付前后执行操作（如记录日志、URI 授权和访问历史记录）：

```java
    public interface CompletionCallback {
        void finalizeOnSuccess(
                ExecuteAppFunctionResponse result, long executionStartTimeMillis);
        void finalizeOnError(
                AppFunctionException error, long executionStartTimeMillis);
    }

    public interface BeforeCompletionCallback {
        void beforeOnSuccess(ExecuteAppFunctionResponse result);
    }
```

4. **延迟跟踪**——`mExecutionStartTimeAfterBindMillis` 字段记录服务绑定完成后执行开始的时间，使系统能够区分绑定开销和执行时间。

5. **禁用机制**——`disable()` 方法可以阻止任何进一步的回调交付，在请求被取消或超时时使用。

### 51.2.13 executeAppFunction 实现深度剖析

系统服务的 `executeAppFunction` 方法是整个框架中最关键的路径。让我们逐行跟踪它，从 AIDL 入口点到目标服务绑定。

**第 1 步：入口和初始验证。**

```java
// frameworks/base/services/appfunctions/.../AppFunctionManagerServiceImpl.java

@Override
public ICancellationSignal executeAppFunction(
        @NonNull ExecuteAppFunctionAidlRequest requestInternal,
        @NonNull IExecuteAppFunctionCallback executeAppFunctionCallback) {

    int callingUid = Binder.getCallingUid();
    int callingPid = Binder.getCallingPid();

    final SafeOneTimeExecuteAppFunctionCallback safeExecuteAppFunctionCallback =
            initializeSafeExecuteAppFunctionCallback(
                    requestInternal, executeAppFunctionCallback, callingUid);

    String validatedCallingPackage;
    try {
        validatedCallingPackage =
                mCallerValidator.validateCallingPackage(requestInternal.getCallingPackage());
        mCallerValidator.verifyTargetUserHandle(
                requestInternal.getUserHandle(), validatedCallingPackage);
    } catch (SecurityException exception) {
        safeExecuteAppFunctionCallback.onError(
                new AppFunctionException(
                        AppFunctionException.ERROR_DENIED, exception.getMessage()));
        return null;
    }
```

`SafeOneTimeExecuteAppFunctionCallback` 包装器确保只交付一个响应（成功或错误），即使目标应用发送多个回复或在响应前崩溃。

**第 2 步：在线程池上异步执行。**

```java
    ICancellationSignal localCancelTransport = CancellationSignal.createTransport();

    THREAD_POOL_EXECUTOR.execute(
            () -> {
                try {
                    executeAppFunctionInternal(
                            requestInternal,
                            callingUid, callingPid,
                            localCancelTransport,
                            safeExecuteAppFunctionCallback,
                            executeAppFunctionCallback.asBinder());
                } catch (Exception e) {
                    safeExecuteAppFunctionCallback.onError(
                            mapExceptionToExecuteAppFunctionResponse(e));
                }
            });
    return localCancelTransport;
}
```

工作被分派到 `THREAD_POOL_EXECUTOR`（定义在 `AppFunctionExecutors` 中），以避免阻塞 Binder 线程池。

**第 3 步：权限和状态验证。**

```java
@WorkerThread
private void executeAppFunctionInternal(...) {
    // Enterprise policy check
    if (!mCallerValidator.verifyEnterprisePolicyIsAllowed(callingUser, targetUser)) {
        safeExecuteAppFunctionCallback.onError(
                new AppFunctionException(
                        AppFunctionException.ERROR_ENTERPRISE_POLICY_DISALLOWED, ...));
        return;
    }

    // Empty target package check
    if (TextUtils.isEmpty(targetPackageName)) {
        safeExecuteAppFunctionCallback.onError(
                new AppFunctionException(
                        AppFunctionException.ERROR_INVALID_ARGUMENT, ...));
        return;
    }
```

**第 4 步：基于 Future 链的权限和启用状态检查。**

实现使用 `AndroidFuture.thenCompose()` 进行非阻塞权限验证，随后进行基于 AppSearch 的启用状态查找：

```java
    mCallerValidator
            .verifyCallerCanExecuteAppFunction(
                    callingUid, callingPid, targetUser,
                    requestInternal.getCallingPackage(),
                    targetPackageName,
                    requestInternal.getClientRequest().getFunctionIdentifier())
            .thenCompose(canExecuteResult -> {
                if (canExecuteResult == CAN_EXECUTE_APP_FUNCTIONS_DENIED) {
                    return AndroidFuture.failedFuture(
                            new SecurityException("Caller does not have permission"));
                }
                return isAppFunctionEnabled(
                        functionIdentifier, targetPackageName,
                        getAppSearchManagerAsUser(userHandle), THREAD_POOL_EXECUTOR)
                    .thenApply(isEnabled -> {
                        if (!isEnabled) {
                            throw new DisabledAppFunctionException("Disabled");
                        }
                        return canExecuteResult;
                    });
            })
```

**第 5 步：服务解析和绑定。**

```java
            .thenAccept(canExecuteResult -> {
                int bindFlags = Context.BIND_AUTO_CREATE;
                if (canExecuteResult
                        == CAN_EXECUTE_APP_FUNCTIONS_ALLOWED_HAS_PERMISSION) {
                    bindFlags |= Context.BIND_FOREGROUND_SERVICE;
                }
                Intent serviceIntent =
                        mInternalServiceHelper.resolveAppFunctionService(
                                targetPackageName, targetUser);
                // Grant implicit visibility to allow target to see caller
                mPackageManagerInternal.grantImplicitAccess(
                        grantRecipientUserId, serviceIntent,
                        grantRecipientAppId, callingUid, /* direct= */ true);
                bindAppFunctionServiceUnchecked(
                        requestInternal, serviceIntent, targetUser,
                        localCancelTransport, safeExecuteAppFunctionCallback,
                        bindFlags, callerBinder, callingUid);
            })
```

这揭示了一个重要细节：当调用者具有 `EXECUTE_APP_FUNCTIONS` 时，系统使用 `BIND_FOREGROUND_SERVICE` 来提升目标服务的进程优先级。自身调用（相同包）不会获得此提升。

### 51.2.14 RemoteServiceCaller 模式

`RemoteServiceCallerImpl` 实现了一次性的服务绑定模式：

```java
// frameworks/base/services/appfunctions/.../RemoteServiceCallerImpl.java

public class RemoteServiceCallerImpl<T> implements RemoteServiceCaller<T> {
    public boolean runServiceCall(
            Intent intent, int bindFlags, UserHandle userHandle,
            long cancellationTimeoutMillis, CancellationSignal cancellationSignal,
            RunServiceCallCallback<T> callback, IBinder callerBinder) {

        OneOffServiceConnection serviceConnection =
                new OneOffServiceConnection(intent, bindFlags, userHandle,
                        cancellationTimeoutMillis, cancellationSignal,
                        callback, callerBinder);
        return serviceConnection.bindAndRun();
    }
```

`OneOffServiceConnection` 是一个 `ServiceConnection`，它：

1. 调用 `Context.bindServiceAsUser()` 连接到目标
2. 设置一个取消监听器，在超时后触发解除绑定
3. 链接到调用者的 Binder 死亡回收，以便在调用者死亡时取消
4. 在回调完成后自动解除绑定

```java
private class OneOffServiceConnection
        implements ServiceConnection, ServiceUsageCompleteListener {

    public boolean bindAndRun() {
        boolean bindServiceResult =
                mContext.bindServiceAsUser(mIntent, this, mFlags, mUserHandle);

        if (bindServiceResult) {
            mCancellationSignal.setOnCancelListener(() -> {
                mCallback.onCancelled();
                mHandler.postDelayed(mCancellationTimeoutRunnable,
                        mCancellationTimeoutMillis);
            });
            mDirectServiceVulture = () -> {
                Slog.w(TAG, "Caller process onDeath signal received");
                mCancellationSignal.cancel();
            };
            mCallerBinder.linkToDeath(mDirectServiceVulture, 0);
        }
        return bindServiceResult;
    }
```

这种模式确保服务连接始终被清理，即使调用者崩溃、目标崩溃或用户取消。

### 51.2.15 多用户支持

服务实现支持多用户。每个用户拥有：

- 自己的用于静态函数元数据的 AppSearch 数据库
- 自己的用于跟踪包变更的 `PackageMonitor`
- 自己的 `MultiUserDynamicAppFunctionRegistry` 切片，用于运行时注册
- 按（agent, target）对分开的访问状态和标志，由权限子系统持久化

```java
// AppFunctionManagerServiceImpl.java

public void onUserUnlocked(TargetUser user) {
    if (enableDynamicAppFunctions()) {
        mAppFunctionMetadataObserver.registerAppSearchObserverForUser(user);
    } else {
        registerAppSearchObserver(user);
    }
    trySyncRuntimeMetadata(user.getUserHandle(), ...);
    PackageMonitor pkgMonitorForUser =
            AppFunctionPackageMonitor.registerPackageMonitorForUser(
                    mContext, user, mAppFunctionMetadataObserver);
    mPackageMonitors.append(user.getUserIdentifier(), pkgMonitorForUser);
    mDynamicAppFunctionRegistry.onUserUnlocked(user, ...);
}

public void onUserStopping(@NonNull TargetUser user) {
    if (enableDynamicAppFunctions()) {
        mAppFunctionMetadataObserver.unregisterAppSearchObserverForUser(user);
    } else {
        MetadataSyncPerUser.removeUserSyncAdapter(user.getUserHandle());
    }
    mPackageMonitors.get(user.getUserIdentifier()).unregister();
    mPackageMonitors.delete(user.getUserIdentifier());
}

public void onUserStopped(@NonNull TargetUser user) {
    mDynamicAppFunctionRegistry.onUserStopped(user);
}
```

当动态函数标志打开时，每个用户的 AppSearch 观察者由 `AppFunctionMetadataObserver` 拥有（它将变更分发到内部元数据缓存和客户端 `observeAppFunctions` 回调）。运行时注册按用户键控，以便一个用户进程的注册在该用户停止时被拆除。

### 51.2.16 Agent 白名单架构

在 Android 17 中，agent 白名单不再是 `DeviceConfig` 和 `Settings.Secure` 字符串的合并。它由平台 `AllowlistManager`（白名单 id `ALLOWLIST_ID_APP_FUNCTION`）提供服务，对于*已签名的* agent 包，它返回该 agent 可以访问的目标包集合。AppFunctions 服务通过 `SystemAppFunctionAllowlistReader` 消费它：

```mermaid
graph TD
    A["AllowlistManager<br/>(ALLOWLIST_ID_APP_FUNCTION)"] --> B["SystemAppFunctionAllowlistReader<br/>(LruCache + change listener)"]
    B --> C["CallerValidatorImpl.isAllowlisted(agent, target, user)"]
    C --> E{"Agent allowed<br/>for target?"}
    E -->|"Self-call or wildcard or listed target"| F[Allowed]
    E -->|Not listed| G[ACCESS_REQUEST_STATE_UNREQUESTABLE]
```

读取器将 agent 的最新签名证书哈希为 `SignedPackage`，并询问 `AllowlistManager` 该 agent 的有效目标，将结果缓存在 `LruCache` 中，以便同一 agent 重复执行时跳过 IPC：

```java
// frameworks/base/services/appfunctions/.../allowlist/SystemAppFunctionAllowlistReader.java

@Override
public CompletableFuture<Boolean> isAllowlisted(
        String agentPackageName, String targetPackageName, int userId) {
    if (agentPackageName.equals(targetPackageName)) {
        return AndroidFuture.completedFuture(true);   // own functions always allowed
    }
    SignedPackage agentSignedPackage =
            new SignedPackage(agentPackageName, /* certificate digest */ ...);
    maybeStartAllowlistListener();
    return getValidTargetPackages(agentSignedPackage)
            .thenApply(allowlistTargets ->
                    allowlistTargets.contains(WILDCARD_PACKAGE_NAME)
                            || allowlistTargets.contains(targetPackageName));
}
```

三种行为值得注意：

- **自身访问**（`agent == target`）被隐式允许，因此应用始终可以调用自身的函数。
- **通配符目标**：被白名单授权带有通配符包的 agent 可以访问任何目标。
- **变更监听**：首次使用时，读取器注册一个 `OnAllowlistChangedListener`（请求 id `ALLOWLIST_ID_APP_FUNCTION`），以便当平台白名单更新时缓存条目失效，而不是在启动时从配置字符串重新加载。

### 51.2.17 AppFunction 响应的 URI 授权

当目标应用在其响应中返回内容 URI 时，框架可以向调用 agent 授予临时 URI 权限：

```java
// AppFunctionManagerServiceImpl.java

private final IUriGrantsManager mUriGrantsManager;
private final UriGrantsManagerInternal mUriGrantsManagerInternal;
private final IBinder mPermissionOwner;

// In constructor:
mPermissionOwner = mUriGrantsManagerInternal.newUriPermissionOwner("appfunctions");
```

响应中的 `AppFunctionUriGrant` 对象指定哪些 URI 应被授予 agent。授权通过 `mUriGrantsManager.grantUriPermissionFromOwner(mPermissionOwner, ...)` 发出，将其绑定到 AppFunctions 权限所有者，以便系统以后可以撤销；这些授权一直有效，直到所有者释放它们或设备重启。

### 51.2.18 Shell 命令支持

服务实现 `onShellCommand()` 以支持开发者调试：

```java
// AppFunctionManagerServiceImpl.java

@Override
public void onShellCommand(
        FileDescriptor in, FileDescriptor out, FileDescriptor err,
        @NonNull String[] args, ShellCallback callback,
        @NonNull ResultReceiver resultReceiver) {
    new AppFunctionManagerServiceShellCommand(mContext, this)
            .exec(this, in, out, err, args, callback, resultReceiver);
}
```

可通过 `adb shell cmd app_function` 使用。

### 51.2.19 服务启动与生命周期

该框架是一个 `SystemService`。`AppFunctionManagerService.onStart()` 在 `Context.APP_FUNCTION_SERVICE` 下发布 Binder（仅当 `AppFunctionManagerConfiguration.isSupported(context)` 为 true 时），并在 App Interaction API 标志打开时可选地发布 `AppInteractionService` 本地服务：

```java
// frameworks/base/services/appfunctions/.../AppFunctionManagerService.java

@Override
public void onStart() {
    if (AppFunctionManagerConfiguration.isSupported(getContext())) {
        publishBinderService(Context.APP_FUNCTION_SERVICE, mServiceImpl);
    }
    if (Flags.enableAppInteractionApi()) {
        publishLocalService(AppInteractionService.class, mAppInteractionService);
    }
}
```

每个用户的状态通过 `onUserStarting`、`onUserUnlocked`、`onUserStopping` 和 `onUserStopped`（51.2.15）进行设置和拆除。agent 白名单不再在启动阶段预加载；它在首次使用时从 `AllowlistManager` 惰性获取，并通过变更监听器保持新鲜（51.2.16）。
## 51.3 计算机控制（Computer Control）

计算机控制（Computer Control）在 Android 16 中首次推出（通过标志控制），并在 Android 17 中进行了大幅扩展和重构。它是一个框架，允许 AI 代理通过虚拟显示屏以编程方式与应用程序交互。代理无需应用程序实现特定 API，即可在无头虚拟显示屏上启动任意应用、通过截图观察屏幕、注入点击/滑动事件以及读取无障碍树——这与「计算机使用（computer use）」AI 代理使用的范式相同。由于它构建在 `VirtualDeviceManager` 之上，计算机控制的虚拟显示屏、输入和生命周期机制将在第 52 章（CompanionDeviceManager 与虚拟设备）中深入探讨；本节重点介绍面向代理的会话 API 及其如何补充 AppFunctions。

**源代码树（Android 17）：**

```
frameworks/base/core/java/android/companion/virtual/computercontrol/
    ComputerControlSession.java                  -- Core session API
    ComputerControlSessionParams.java            -- Session configuration
    InteractiveMirror.java                       -- Mirror display for user view
    ComputerControlConsentManager.java           -- Per-session consent flow
    ComputerControlAccessibilityProxy.java       -- Accessibility tree access
    LifecycleState.java / LifecycleStateTracker.java -- Session lifecycle states
    AutomatedPackageListener.java                -- Package change notifications
    IComputerControlSession.aidl                 -- Session Binder interface
    IComputerControlSessionCallback.aidl         -- Creation lifecycle callback
    IComputerControlLifecycleCallback.aidl       -- Lifecycle-state callback
    IComputerControlConsentManager.aidl          -- Consent Binder interface
    IInteractiveMirror.aidl                      -- Mirror display interface
    IAutomatedPackageListener.aidl               -- Package listener interface

frameworks/base/libs/computercontrol/              -- Extension library (sidecar APIs)
    src/com/android/extensions/computercontrol/
        ComputerControlExtensions.java           -- Entry point
        ComputerControlSession.java              -- Extension session wrapper
        AutomatedPackageListener.java            -- Extension listener
        view/MirrorView.java                     -- Mirror display view
```

### 51.3.1 架构

```mermaid
graph TB
    subgraph "Agent App Process"
        CCE[ComputerControlExtensions]
        CCS_EXT["ComputerControlSession<br/>Extension"]
        AP[AccessibilityDisplayProxy]
    end

    subgraph "system_server"
        VDM[VirtualDeviceManager]
        CCS_SVC["ComputerControlSession<br/>Service-side"]
        VD[Virtual Display]
        VDP[Virtual D-pad]
        VTS[Virtual Touchscreen]
    end

    subgraph "Target App"
        ACTIVITY["Activity on<br/>Virtual Display"]
    end

    CCE -- "requestSession()" --> VDM
    VDM -- "creates" --> VD
    VDM -- "creates" --> VDP
    VDM -- "creates" --> VTS
    VDM -- "callback" --> CCS_EXT
    CCS_EXT -- "tap/swipe/text" --> CCS_SVC
    CCS_SVC -- "inject touch" --> VTS
    CCS_SVC -- "inject keys" --> VDP
    VD -- "render" --> ACTIVITY
    CCS_EXT -- "getScreenshot()" --> VD
    AP -- "accessibility tree" --> ACTIVITY
```

### 51.3.2 会话生命周期

入口点是 `ComputerControlExtensions.getInstance()`，它会检查 `FEATURE_ACTIVITIES_ON_SECONDARY_DISPLAYS` 和 `VirtualDeviceManager` 是否可用：

```java
// frameworks/base/libs/computercontrol/.../ComputerControlExtensions.java

private static boolean isAvailable(Context context) {
    if (!context.getPackageManager().hasSystemFeature(
                PackageManager.FEATURE_ACTIVITIES_ON_SECONDARY_DISPLAYS)) {
        return false;
    }
    return context.getSystemService(VirtualDeviceManager.class) != null;
}
```

会话创建通过 `requestSession()` 进行，该函数要求 `ACCESS_COMPUTER_CONTROL` 权限：

```java
// frameworks/base/libs/computercontrol/.../ComputerControlExtensions.java

@RequiresPermission(Manifest.permission.ACCESS_COMPUTER_CONTROL)
public void requestSession(@NonNull ComputerControlSession.Params params,
        @NonNull Executor executor, @NonNull ComputerControlSession.Callback callback) {
    // Build platform params
    ComputerControlSessionParams sessionParams =
            new ComputerControlSessionParams.Builder()
                    .setName(params.getName())
                    .setTargetPackageNames(params.getTargetPackageNames())
                    .setDisplayWidthPx(params.getDisplayWidthPx())
                    .setDisplayHeightPx(params.getDisplayHeightPx())
                    .setDisplayDpi(params.getDisplayDpi())
                    .setDisplaySurface(params.getDisplaySurface())
                    .setDisplayAlwaysUnlocked(params.isDisplayAlwaysUnlocked())
                    .build();

    VirtualDeviceManager vdm = params.getContext().getSystemService(VirtualDeviceManager.class);
    vdm.requestComputerControlSession(sessionParams, executor, sessionCallback);
}
```

回调生命周期与 VirtualDeviceManager 会话创建相镜像：

```mermaid
stateDiagram-v2
    [*] --> Pending: requestSession
    Pending --> UserApproval: onSessionPending intentSender
    UserApproval --> Created: User approves
    UserApproval --> Failed: User denies
    Created --> Active: onSessionCreated session
    Active --> Closed: close or framework event
    Failed --> [*]: onSessionCreationFailed errorCode
    Closed --> [*]: onSessionClosed
```

会话创建的错误码：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSession.java

public static final int ERROR_SESSION_LIMIT_REACHED = 1;
public static final int ERROR_DEVICE_LOCKED = 2;
public static final int ERROR_PERMISSION_DENIED = 3;
```

### 51.3.3 核心会话 API

一旦创建完成，`ComputerControlSession` 会暴露一个高级输入 API：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSession.java

// Launch an app
public void launchApplication(@NonNull String packageName);
public void launchApplication(@NonNull ComponentName component);

// Hand over to user
public void handOverApplications();

// Screenshot
@Nullable public Image getScreenshot();

// Gesture-level input (no public low-level send*Event in Android 17)
public void tap(int x, int y);
public void swipe(int fromX, int fromY, int toX, int toY, ...);
public void longPress(int x, int y);
public void insertText(@NonNull String text, boolean replaceExisting, boolean commit);
public void performAction(@Action int actionCode);

// Mirror display
@Nullable public InteractiveMirror createInteractiveMirror(
        IResultReceiver a11yEmbeddedConnectionReceiver);

// UI stability
public void setStabilityListener(
        @NonNull Duration duration, @NonNull Executor executor,
        @NonNull StabilityListener listener);
public void clearStabilityListener();
```

请注意，在 Android 17 中，平台会话不再暴露公共的低级 `sendKeyEvent` / `sendTouchEvent` 方法：代理通过手势 API（`tap`、`swipe`、`longPress`、`performAction`）和 `insertText` 驱动 UI，而会话会将这些操作转换为底层的 `VirtualTouchscreen` / `VirtualDpad`。

截图通过附加到虚拟显示屏表面的 `ImageReader` 捕获：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSession.java

mImageReader = ImageReader.newInstance(displayInfo.logicalWidth,
        displayInfo.logicalHeight, PixelFormat.RGBA_8888, /* maxImages= */ 2);
displayManagerGlobal.setVirtualDisplaySurface(displayToken, mImageReader.getSurface());

public Image getScreenshot() {
    synchronized (mLock) {
        return mImageReader == null ? null : mImageReader.acquireLatestImage();
    }
}
```

### 51.3.4 会话参数

`ComputerControlSessionParams` 配置虚拟显示屏：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSessionParams.java

public final class ComputerControlSessionParams implements Parcelable {
    private final String mName;
    private final List<String> mTargetPackageNames;
    private final int mDisplayWidthPx;
    private final int mDisplayHeightPx;
    private final int mDisplayDpi;
    private final Surface mDisplaySurface;
    private final boolean mIsDisplayAlwaysUnlocked;
```

`targetPackageNames` 字段限制哪些应用可以在会话中启动。每个包必须具有有效的启动器 Intent，并且不能是设备权限控制器。

### 51.3.5 交互式镜像

`InteractiveMirror`（通过 `ComputerControlSession.createInteractiveMirror` 创建）将会话的虚拟显示屏镜像到调用者提供的 `Surface` 上，并允许人类用户同时观察和交互：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/InteractiveMirror.java

public final class InteractiveMirror implements AutoCloseable {
    public void setInteractive(boolean interactive);
    public void resize(int width, int height);
    public void updateInsets(@Nullable Insets insets);
    public void close();
}
```

这实现了「副驾驶」模式：AI 代理驱动自动化，人类旁观，并且在 `setInteractive(true)` 时可以干预。

### 51.3.6 UI 稳定性检测

了解应用的 UI 何时「稳定」对于需要在行动前截图和分析的 AI 代理至关重要。`StabilityListener` 接口提供了这一信号：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSession.java

public interface StabilityListener {
    void onSessionStable();
    default void onSessionUnstable(@UnstableReason int reason) {}
}
```

平台端的 `ComputerControlAccessibilityProxy`（51.3.27）会监听无障碍事件和首帧信号，以判断显示内容何时稳定，然后调用已注册的 `StabilityListener`。

### 51.3.7 无障碍集成

平台端的 `ComputerControlSession` 拥有一个 `ComputerControlAccessibilityProxy`，它扩展了 `AccessibilityDisplayProxy` 并注册到会话的虚拟显示屏上，允许代理查询无障碍树：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlAccessibilityProxy.java

final class ComputerControlAccessibilityProxy extends AccessibilityDisplayProxy {
    // registered for the session's virtual display
}
```

这为代理提供了关于 UI 的结构化信息（视图层次结构、内容描述、边界框），而不仅仅依赖像素级截图分析，同时也充当稳定性信号源（51.3.27）。

### 51.3.8 自动化包监听器

启动器应用可以注册以接收应用正在被自动化的通知：

```java
// frameworks/base/libs/computercontrol/.../ComputerControlExtensions.java

public void registerAutomatedPackageListener(
        @NonNull Context context,
        @NonNull @CallbackExecutor Executor executor,
        @NonNull AutomatedPackageListener listener) {
    VirtualDeviceManager vdm = context.getSystemService(VirtualDeviceManager.class);
    vdm.registerAutomatedPackageListener(executor, platformListener);
}
```

这允许启动器显示一个指示器，表明某个应用当前正受 AI 控制。

### 51.3.9 与 VirtualDeviceManager 的集成

计算机控制构建在 VirtualDeviceManager 框架（第 52 章）之上。两者关系如下：

```mermaid
graph LR
    CCE[ComputerControlExtensions] --> VDM[VirtualDeviceManager]
    VDM --> VDD[VirtualDeviceParams]
    VDM --> VDisplay[Virtual Display]
    VDM --> VInput[Virtual Input Devices]
    CCS[ComputerControlSession] --> VDisplay
    CCS --> VInput
```

与通用虚拟设备使用的关键区别在于，计算机控制会话会创建一个**受信任**的虚拟显示屏，并具备注入输入事件的能力。系统服务器会强制只有会话拥有者才能注入输入事件。

### 51.3.10 扩展层动作 API

在 Android 17 中，扩展库暴露的是一个高级、面向手势的 API，而不是低级事件包装器。之前的 `TouchEvent` / `KeyEvent` 包装类以及 `sendTouchEvent` 路径已不复存在；代理在屏幕坐标系中工作，由扩展库负责转换为平台输入：

```java
// frameworks/base/libs/computercontrol/.../ComputerControlSession.java

public void tap(int x, int y);
public void swipe(int fromX, int fromY, int toX, int toY, ...);
public void longPress(int x, int y);
public void performAction(@Action int actionCode);  // e.g. BACK, HOME, RECENTS
```

每次调用都会转发到平台 `ComputerControlSession`，该会话将手势路由到会话的 `VirtualTouchscreen` 或 `VirtualDpad`，并重置稳定性状态，以便代理的 `StabilityListener` 能够检测到 UI 何时重新稳定（51.3.27）。

### 51.3.11 文本插入 API

对于文本字段，扩展会话提供了高级 `insertText()` 方法，避免了单个按键事件的复杂性：

```java
// frameworks/base/libs/computercontrol/.../ComputerControlSession.java

public void insertText(@NonNull String text, boolean replaceExisting, boolean commit);
```

在服务端，该方法优先使用 `InputConnection` 路径（51.3.29）直接操作聚焦的文本字段。`commit` 参数会触发 IME 操作（如按下「完成」或「发送」）；`replaceExisting` 会在插入前清除字段的当前内容。

### 51.3.12 截图与感知-行动循环

除了输入之外，扩展会话还暴露了 `getScreenshot()`，返回从受信任虚拟显示屏捕获的 `Image`：

```java
// frameworks/base/libs/computercontrol/.../ComputerControlSession.java

public Image getScreenshot();
```

与无障碍树（51.3.7）和稳定性信号（51.3.27）结合，共同完成了感知-行动循环：代理截图，分析像素（和/或无障节点），通过 `tap`/`swipe`/`insertText` 执行动作，等待 `onSessionStable()`，然后再次截图。

### 51.3.13 交互式镜像与副驾驶模式

在 Android 17 中，扩展层的 `ComputerControlSession` 直接返回平台 `InteractiveMirror`，而不是将其包装为单独类型；扩展库附带了一个 `MirrorView`（一个 `FrameLayout`），用于在代理自己的 UI 中托管镜像：

```java
// frameworks/base/libs/computercontrol/.../ComputerControlSession.java

public InteractiveMirror createInteractiveMirror(
        AccessibilityEmbeddedConnectionReceiver a11yEmbeddedConnectionReceiver) {
    return mSession.createInteractiveMirror(a11yEmbeddedConnectionReceiver);
}
```

`MirrorView`（`frameworks/base/libs/computercontrol/.../view/MirrorView.java`）只能附加到安全、受信任的显示屏上。

这支持了几个重要用例：
1. **调试**：开发者可以实时观察 AI 自动化过程。
2. **人在回路**：用户可以观察 AI 的操作并进行干预。
3. **流式传输**：镜像可用于广播自动化会话。
4. **多代理**：一个代理控制，另一个通过镜像观察。

### 51.3.14 会话关闭与资源清理

```java
// frameworks/base/libs/computercontrol/.../ComputerControlSession.java

@Override
public void close() {
    synchronized (mIsValid) {
        if (!mIsValid.get()) {
            return;
        }
        mAccessibilityManager.unregisterDisplayProxy(mAccessibilityProxy);
        mSession.close();
        mIsValid.set(false);
    }
}
```

关闭是幂等的（受 `AtomicBoolean mIsValid` 保护），并且在关闭平台会话之前会正确注销无障碍代理。

### 51.3.15 稳定性检测架构

在 Android 17 中，稳定性检测位于平台 `ComputerControlAccessibilityProxy` 中，由 `StabilitySignalTracker` 驱动。流程如下：

```mermaid
graph TB
    A[Tap injected] --> B["resetStabilityState(reason)"]
    C[Key event injected] --> B
    D[App launch] --> B
    E[Caller interaction] --> B
    B --> T["StabilitySignalTracker (timeout = caller Duration)"]

    F[Accessibility events] --> T
    G[First-frame signal] --> T

    T --> J{Quiet for the timeout?}
    J -->|Yes| K["onSessionStable"]
    J -->|No| L["onSessionUnstable(reason)"]
```

代理使用选择的超时 `Duration` 注册一个 `StabilityListener`；一旦无障碍事件和首帧信号在超时时间内保持静默，跟踪器就会触发 `onSessionStable()`，并在屏幕仍在变化时报告 `onSessionUnstable(reason)`（51.3.27）。

### 51.3.16 扩展库文件清单（Android 17）

扩展库在 Android 17 中进行了瘦身；移除了低级输入包装器和单独的闲置/稳定性跟踪器，转而使用平台稳定性代理和手势级 API：

| 文件 | 用途 |
|------|---------|
| `ComputerControlExtensions.java` | 入口点、会话工厂、自动化包监听器注册 |
| `ComputerControlSession.java` | 扩展会话包装器（手势 API、截图、无障碍、稳定性） |
| `AutomatedPackageListener.java` | 包自动化通知 |
| `view/MirrorView.java` | 镜像显示视图小部件（仅限安全/受信任显示屏） |

### 51.3.17 权限模型

计算机控制使用分层权限模型：

```mermaid
graph TD
    A["ACCESS_COMPUTER_CONTROL<br/>(required to create session)"] --> B[Session Creation]
    B --> C["User Approval<br/>(via IntentSender)"]
    C --> D["Session Active"]
    D --> E["Target Package Restriction<br/>(only named packages)"]
    E --> F["Trusted Display<br/>(input injection allowed)"]
```

1. 应用必须持有 `ACCESS_COMPUTER_CONTROL` 权限。
2. 系统通过 `IntentSender` 展示用户批准对话框。
3. 只有 `targetPackageNames` 中列出的包才能被启动。
4. 虚拟显示屏是受信任的，从而允许输入注入。
5. 权限控制器包始终被排除在自动化之外。

### 51.3.18 系统服务端实现概览

第 51.3.1–51.3.16 小节描述的扩展库是**代理端** API：代理应用链接并调用的客户端。计算机控制的**系统服务端**位于 VirtualDeviceManager（VDM）服务树内的一个同级包中，包含实际的会话状态、策略门控、扩展存根通信的 Binder 对象以及与输入、显示和无障碍栈的集成。

**源代码树：**

```
frameworks/base/services/companion/java/com/android/server/companion/virtual/computercontrol/
    ComputerControlSessionProcessor.java          -- Session creation and policy gate
    ComputerControlSessionImpl.java               -- Core session binder
    ComputerControlAllowlistController.java        -- Per-session package allowlist policy
    InteractiveMirrorImpl.java                    -- Mirror display + virtual touchscreen
    AutomatedPackagesRepository.java              -- Tracks automated packages for launchers
    ComputerControlDataStore.java                 -- Persisted session/consent state
    SessionLifecycle.java                         -- Session lifecycle state machine
    ComputerControlStatsController.java           -- Metrics
```

在 Android 17 中，UI 稳定性检测已从专用的服务端计算器移出，进入了代理端的 `ComputerControlAccessibilityProxy`，该代理跟踪无障碍事件并触发会话的 `StabilityListener`（51.3.6）。下图展示了扩展端会话与系统服务端对应组件的关系。

```mermaid
graph LR
    subgraph Agent["Agent app process"]
        EXT["ComputerControlSession (extension)"]
    end
    subgraph SS["system_server: VirtualDeviceManagerService"]
        SP["ComputerControlSessionProcessor"]
        IMPL["ComputerControlSessionImpl"]
        ALLOW["ComputerControlAllowlistController"]
        MIRROR["InteractiveMirrorImpl"]
        APR["AutomatedPackagesRepository"]
    end
    subgraph VDM["VirtualDeviceManager primitives"]
        VD["VirtualDevice + trusted display<br/>+ virtual inputs"]
    end
    EXT -- "requestSession" --> SP
    SP -- "creates" --> IMPL
    IMPL -- "owns" --> VD
    IMPL -- "enforces" --> ALLOW
    IMPL -- "owns" --> MIRROR
    IMPL -- "registers" --> APR
```

该包位于 `services/companion/` 下，而非 `services/core/`，因为计算机控制是 VDM 子系统的一部分。第 52 章介绍了通用 VDM 机制——虚拟设备创建、虚拟显示表面、虚拟输入分发——计算机控制正是在此基础上构建的。

### 51.3.19 ComputerControlSessionProcessor：会话创建与限制

`ComputerControlSessionProcessor` 拥有创建会话的入口点逻辑。策略流程按以下顺序执行——注意当 `AppOps` 返回 `MODE_ALLOWED` 时，会短路后续检查：

1. **AppOps 同意检查**。处理器调用 `noteOpNoThrow(OP_COMPUTER_CONTROL, request.attributionSource(), ...)`（`frameworks/base/services/companion/java/com/android/server/companion/virtual/computercontrol/ComputerControlSessionProcessor.java`）。如果结果为 `MODE_ALLOWED`——意味着用户此前为这个代理包选择了「始终允许」——处理器直接进入会话创建，跳过前提条件检查和同意对话框。任何其他模式意味着需要同意，流程继续。
2. **设备锁定门控**。处理器首先检查锁屏。如果设备已锁定，则拒绝并返回 `ERROR_DEVICE_LOCKED`，流程结束。
3. **并发会话上限**。常量 `MAXIMUM_CONCURRENT_SESSIONS`（`ComputerControlSessionProcessor.java`，Android 17 中当前为 `1`）限制了系统中同时可存在的计算机控制会话数量。超出则返回 `ERROR_SESSION_LIMIT_REACHED`。
4. **同意对话框**。如果前提条件通过且需要同意，处理器通过返回给代理的 `IntentSender` 启动 `RequestComputerControlAccessActivity`。

类头文档明确说明了其角色：*"该类强制执行会话创建策略，例如限制并发数量..."*（`ComputerControlSessionProcessor.java`）。

一旦策略流程成功完成，处理器会分配底层的 `VirtualDevice`、受信任的 `VirtualDisplay` 以及会话的虚拟输入设备，然后构造一个 `ComputerControlSessionImpl`，通过原始的 `ComputerControlSession.Callback` 将其 Binder 交回给调用者。

会话限制是全局的，而非每个代理单独的。在 Android 17 中为 `1`，因此框架一次只允许一个计算机控制会话。该限制是一个防御性边界，而非可调旋钮——达到该限制要么表明代理端存在泄漏（未能关闭会话），要么表明第二个代理正在争夺控制权，系统在没有明确策略变更的情况下拒绝接受。

### 51.3.20 ComputerControlSessionImpl：会话 Binder

`ComputerControlSessionImpl` 是支持 `IComputerControlSession.aidl` 的实际 Binder 对象（`frameworks/base/services/companion/java/com/android/server/companion/virtual/computercontrol/ComputerControlSessionImpl.java`）。它是计算机控制系统服务端包中最大的单个文件，但其大小主要来源于输入路由、参数验证和生命周期清理，而非业务逻辑。

按生命周期顺序列出其职责：

- **构造**。接收来自处理器的受信任 `VirtualDevice`、`VirtualDisplay`、会话的虚拟输入设备、调用代理的 `AttributionSource` 以及请求的 `targetPackageNames` 允许列表。
- **输入分发**。实现 `tap`、`swipe`、`longPress`、`insertText` 和 `performAction`，将其路由到适当的虚拟输入设备或 IME 集成路径（51.3.29）。
- **截图**。通过受信任显示屏的表面捕获路径实现 `getScreenshot()`；信任标志使得捕获无需持有 `READ_FRAME_BUFFER` 即可进行。
- **应用启动**。实现 `launchApplication(packageName)`，在检查包是否在会话允许列表之后；自动化启动会显示 `AutomatedAppLaunchWarningActivity`（51.3.24）。
- **稳定性**。每次输入分发和应用启动都会重置会话的稳定性状态；稳定性信号本身由代理端的 `ComputerControlAccessibilityProxy`（51.3.27）计算。
- **镜像显示**。当会话请求了实时视图时，可选拥有一个 `InteractiveMirrorImpl`（51.3.5）。
- **生命周期清理**。在代理的回调上调用 `Binder.linkToDeath()`，以便代理进程崩溃时自动关闭会话、释放 VirtualDevice 并清除会话在 `AutomatedPackagesRepository` 中的记录。

Binder 上嵌套 Binder 的结构——代理持有 `IComputerControlSession` 存根，系统服务器持有 `IComputerControlSessionCallback` 存根——是标准的 AOSP 模式；死亡链接双向运行，因此任一方都不能在进程退出后持有对方的资源。

### 51.3.21 虚拟输入设备：产品 ID 与受信任显示

在 Android 17 中，一个计算机控制会话拥有两个虚拟输入设备，每个设备都使用计算机控制保留的产品 ID 范围内的固定产品 ID 构造，以便输入系统能够将它们与物理输入和其他虚拟显示会话区分开：

| 设备 | 产品 ID | 常量 | 用途 |
|--------|-----------|----------|---------|
| 虚拟 D-pad | `0xCC01` | `PRODUCT_ID_DPAD` | 按键事件（方向键和字符键） |
| 虚拟触摸屏 | `0xCC03` | `PRODUCT_ID_TOUCHSCREEN` | 点击、滑动、长按手势 |

常量在 `ComputerControlSessionImpl` 中声明（固定 `VENDOR_ID` 为 `0x0000`）。请注意没有单独的虚拟键盘设备：按键事件通过 `VirtualDpad`（`sendKeyEvent`）流动，富文本输入则通过 IME 集成路径（51.3.29）路由。`0xCC` 前缀在更广泛的 VDM 虚拟输入产品 ID 空间中划出了一个计算机控制保留块；有关承载计算机控制输入的通用 `VirtualInputDevice` 方案，请参阅第 52 章。

会话的显示屏是一个**受信任**的 `VirtualDisplay`。信任标志有三个可观察到的结果，使其有别于普通虚拟显示屏：

1. **禁用动画**。在此显示屏上，系统和应用动画被抑制，因此代理的每次动作稳定性检测无需等待动画完成即可读取下一个状态。
2. **隐藏 IME**。软键盘不会在显示屏上自动显示；文本输入要么使用 `VirtualDpad` 按键事件，要么通过 51.3.29 中的 IME 集成路径。
3. **禁用焦点窃取**。显示屏上的子窗口无法从代理的目标活动上窃取焦点，因此弹出窗口无法将代理后续的输入重定向到无关表面。

这些共同将显示屏转变为确定性表面，代理可以在没有用户 UX 舒适层添加噪声的情况下驱动它。

### 51.3.22 会话创建流程端到端

以下是代理调用 `requestSession()` 到获得一个可驱动会话的完整过程。

```mermaid
sequenceDiagram
    participant Agent as Agent app
    participant Ext as ComputerControlExtensions
    participant VDMS as VirtualDeviceManagerService
    participant SP as ComputerControlSessionProcessor
    participant Consent as RequestComputerControlAccessActivity
    participant Impl as ComputerControlSessionImpl
    participant VD as VirtualDevice + display + inputs

    Agent->>Ext: requestSession(params, callback)
    Ext->>VDMS: requestComputerControlSession
    VDMS->>SP: process(params, attributionSource)
    SP->>SP: noteOpNoThrow OP_COMPUTER_CONTROL
    alt mode != MODE_ALLOWED
        SP->>SP: checkPreconditions: keyguard
        SP->>SP: checkPreconditions: MAXIMUM_CONCURRENT_SESSIONS
        SP->>Consent: launch via IntentSender
        Consent-->>SP: Allow / Don't Allow / Always
    end
    SP->>VD: create trusted display + virtual inputs
    SP->>Impl: new ComputerControlSessionImpl
    Impl-->>Ext: onSessionCreated(binder)
    Ext-->>Agent: callback.onSessionCreated(session)
```

同意步骤是有条件的：已在前一个会话中获得**始终允许**授权的代理会跳过对话框，因为 AppOps 记录会携带该决定。AppOps 记录是按包和用户划分的，因此通过设置撤销授权会使下一个请求重新走对话框路径，而代理在请求本身上不会察觉——代理只会观察到对话框是否出现。

一旦触发了 `onSessionCreated`，代理就拥有了一个可以重复调用的 Binder，无需再经过处理器。每次输入调用直接由代理 → `ComputerControlSessionImpl`；处理器仅在会话创建时被咨询。

### 51.3.23 错误码与会话约束

会话创建失败时返回三个错误码之一。这些常量位于公共扩展 API 的 `frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSession.java` 中：

| 错误码 | 值 | 条件 |
|------|-------|-----------|
| `ERROR_SESSION_LIMIT_REACHED` | 1 | 系统中活跃的计算机控制会话过多 |
| `ERROR_DEVICE_LOCKED` | 2 | 创建会话时锁屏已开启 |
| `ERROR_PERMISSION_DENIED` | 3 | 用户拒绝了每次会话的同意请求 |

这些与 `ComputerControlSession.java` 中的 `ERROR_UNKNOWN`（0）一同定义。

这三个错误码清晰地映射到 `ComputerControlSessionProcessor`（51.3.19）中的三项策略检查：每项策略对应一个错误。实现健壮重试逻辑的代理应按行为区分它们：

- `ERROR_SESSION_LIMIT_REACHED` 是暂时的——稍后重试。
- `ERROR_DEVICE_LOCKED` 是用户阻止的——提示用户解锁；在屏幕亮起时重试。
- `ERROR_PERMISSION_DENIED` 对于该请求是持久的——在再次请求之前，通过代理自身的 UX 向用户升级处理，并考虑过于激进的重新请求会使用户感到骚扰。

设备锁定检查仅在创建时进行，不会在整个会话生命周期中维持。在屏幕锁定前拥有会话的代理会保持会话；代理只是无法在锁定屏幕上执行操作，直到解锁。在锁定时终止会话会与前台应用行为竞争，并破坏那些合法跨越短暂屏幕关闭的代理。

### 51.3.24 同意活动流程

每次会话的同意对话框是 `RequestComputerControlAccessActivity`（`frameworks/base/packages/VirtualDeviceManager/src/com/android/virtualdevicemanager/RequestComputerControlAccessActivity.java`）。它是 VDM 平台包内的一个平台签名活动，代理无法直接启动；它只能通过处理器在缺少同意时返回的 `IntentSender` 启动。

对话框提供三个选项：

- **允许**——仅在此会话期间授予同意。AppOps 将授予范围限定于会话。
- **不允许**——拒绝。处理器向调用者返回 `ERROR_PERMISSION_DENIED`。
- **始终允许**——为代理包记录持久的 AppOps 授权。同一包的未来 `requestSession()` 调用将完全跳过对话框。

该活动带有 `android:filterTouchesWhenObscured="true"`——与 `RequestPermissionActivity` 使用的防点击劫持标志相同——以便覆盖窗口无法将触摸事件传递给同意按钮。这一点很重要，因为计算机控制同意授权对点击劫持攻击者特别有吸引力：成功的授权允许攻击者的代理在合法会话内驱动用户的其他应用。

当代理在会话中自动化应用启动时——例如，一个 `launchApplication()` 调用将用户带入不同的应用——系统会显示 `AutomatedAppLaunchWarningActivity`（`frameworks/base/packages/VirtualDeviceManager/src/com/android/virtualdevicemanager/AutomatedAppLaunchWarningActivity.java`），使自动化启动对用户可见，而不是静默进行。静默启动会让用户困惑为何应用自行出现；警告会在启动进行前告知用户代理正在打开哪个包以及代表谁。

### 51.3.25 AppOps 与每会话跟踪

计算机控制使用 AppOps 系统来跟踪每个包的同意状态。相关操作是 `OP_COMPUTER_CONTROL`，定义在 `frameworks/base/core/java/android/app/AppOpsManager.java` 中，与其操作字符串 `OPSTR_COMPUTER_CONTROL` 一起，并与 `ACCESS_COMPUTER_CONTROL` 权限绑定：

```java
public static final int OP_COMPUTER_CONTROL = AppOpEnums.APP_OP_COMPUTER_CONTROL;
```

AppOps 以模式（`MODE_ALLOWED`、`MODE_IGNORED`、`MODE_ERRORED`、`MODE_DEFAULT`）记录授权，作用域为包+归因。每次会话创建都会在 `ComputerControlSessionProcessor` 中调用 `noteOpNoThrow(OP_COMPUTER_CONTROL, request.attributionSource(), ...)`。结果决定下一步：`MODE_ALLOWED` 会短路直接到会话创建（跳过前提条件和同意对话框）；任何其他模式意味着处理器会继续进行锁屏和并发上限前提检查，并在成功时启动同意活动。`no-throw` 变体将模式作为 int 返回，而不是抛出 `SecurityException`，这适合需要根据结果分支的路由器，而非直接退出。

这与用于敏感操作（如 `OP_CAMERA`、`OP_RECORD_AUDIO`、`OP_FINE_LOCATION`）的机制相同。将计算机控制视为 AppOp 而非一次性权限有两个值得注意的隐含意义：

- **可撤销性**。用户可以在设置中撤销特定代理的计算机控制，而无需卸载该代理。该代理后续的 `requestSession()` 调用会重新走对话框路径。
- **可审计性**。AppOps 记录每次 `noteOp` 调用，因此隐私仪表板可以显示哪些代理请求过计算机控制以及何时请求，即使会话结束后也能显示。

匹配的权限 `android.permission.ACCESS_COMPUTER_CONTROL`（`frameworks/base/core/res/AndroidManifest.xml`）的保护级别为 `internal|privileged`，并且本身由 `android.companion.virtualdevice.flags.computer_control_access` 特性标志控制，这意味着只有特权（预装）代理才能首先*请求*计算机控制会话。AppOps 层在此基础上增加了按授权的面向用户控制；两者共同实现了纵深防御：非特权的第三方应用甚至无法请求，而特权代理也无法自行授权。

### 51.3.26 防篡改机制

围绕计算机控制的威胁模型假设恶意应用可能尝试 (a) 诱骗用户授予计算机控制同意，(b) 劫持已授权的会话，或 (c) 利用已授权会话进入用户不打算暴露的应用。框架通过不同的机制防御每种情况：

1. **同意活动上的触摸过滤**。`RequestComputerControlAccessActivity` 和 `AutomatedAppLaunchWarningActivity` 都声明了触摸过滤主题（`Theme.RequestComputerControlAccessActivity.FilterTouches` / `Theme.AutomatedAppLaunchWarningActivity.FilterTouches`，位于 VDM `res/values/themes.xml`，每个都设置了 `android:filterTouchesWhenObscured`），因此覆盖窗口无法将触摸传递给同意按钮。这阻止了针对权限对话框的经典点击劫持攻击——与早期 Android 版本中通过 `SYSTEM_ALERT_WINDOW` 滥用而出现的模式相同。
2. **每会话包允许列表**。`ComputerControlAllowlistController` 会拒绝代理的 `launchApplication(packageName)`，除非 `packageName` 在会话创建时已在 `targetPackageNames` 中声明。一个打开了消息应用的计算机控制会话随后无法在同一会话中启动银行应用。
3. **可见的自动化启动通知**。当代理自动化应用启动时，系统会显示 `AutomatedAppLaunchWarningActivity`（51.3.24），而不是静默打开应用，使代理的启动在原本对用户不可见时变得可见。
4. **Binder 死亡监控**。`ComputerControlSessionImpl` 在代理的回调 Binder 上调用 `Binder.linkToDeath()`。如果代理进程被杀死——被 oom-killer 杀死、被用户从最近任务中滑掉、或崩溃——系统会自动关闭会话并释放 `VirtualDevice`。这防止了长久的孤立会话在其操作者消失后继续驱动设备。

这些机制共同作用。一个以某种方式绕过了同意活动上的点击劫持保护（机制 1）并获得会话的攻击者，仍然会被活动允许列表（机制 2）阻止扩大会话范围；一个同时绕过了这两者（机制 3）的攻击者仍然会向用户显示启动警告；一个其植入进程死亡的攻击者会立即释放会话（机制 4）。

### 51.3.27 通过无障碍代理进行稳定性检测

在 Android 17 中，稳定性检测在代理端计算，而非由专用的服务端计算器负责。`ComputerControlAccessibilityProxy`（`frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlAccessibilityProxy.java`）拥有一个 `StabilitySignalTracker`，用于判断注入事件后 UI 何时*稳定*，并调用会话的 `StabilityListener`。

判断是基于超时的。代理使用调用者选择的 `Duration` 注册一个监听器：

```java
// frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSession.java

public interface StabilityListener {
    void onSessionStable();
    default void onSessionUnstable(@UnstableReason int reason) {}
}

public void setStabilityListener(
        @NonNull Duration duration, @NonNull Executor executor,
        @NonNull StabilityListener listener);
public void clearStabilityListener();
```

跟踪器监视两个证据流：来自受控应用的无障碍事件（`onAccessibilityEvent`）以及首帧信号（`onFirstFrameReceived`）。每次输入分发、应用启动或调用者交互都会以 `@UnstableReason` 调用 `resetStabilityState(reason)`，重新开始静默期；当在配置的 `duration` 内没有更多事件到达时，跟踪器触发 `onSessionStable()`。当 UI 仍在变化时，它会报告 `onSessionUnstable(reason)`，以便代理知道屏幕尚未稳定的*原因*（例如，调用者交互或正在进行的启动）。

由于超时是由调用者提供的，而不是固定的按事件类常量，代理可以对其进行调整：短超时用于响应迅速的单击流程，更长超时用于冷启动应用启动。框架仅发出信号；代理选择是等待 `onSessionStable()`（例如，在捕获动作后截图之前）还是立即继续。

### 51.3.28 AutomatedPackagesRepository 与启动器指示器

`AutomatedPackagesRepository`（`frameworks/base/services/companion/java/com/android/server/companion/virtual/computercontrol/AutomatedPackagesRepository.java`）维护系统中当前正在被计算机控制会话驱动的包集合。它为两个消费者服务：

1. **启动器**注册一个 `IAutomatedPackageListener`，以了解哪些应用图标应显示「代理正在驱动此应用」的指示器。该指示器是一个 UI 辅助手段，而非安全边界；它让用户一目了然地知道代理当前正在控制*哪个*应用。
2. **系统 UI** 使用相同的数据来渲染全局「代理活跃」状态图标，并路由关于自动化活动的通知。

每当集合发生变化时，存储库会触发 `onAutomatedPackagesChanged(Set<String>)`。每个 `ComputerControlSessionImpl` 在会话启动时注册其允许列表中的包，在会话关闭时注销。存储库对每个包进行引用计数，因此只有当最后一个引用会话关闭时，包才会退出「自动化」状态——这对于未来 `MAXIMUM_CONCURRENT_SESSIONS` 可能增加到当前值 `1` 以上是稳健的。

这是框架承诺的用户透明度契约。自动化应用始终在视觉上可区别于用户驱动的应用，即使代理和用户通过交互式镜像（51.3.13）交错控制时也是如此。用户永远不会猜测屏幕上发生的事情是他们的点击还是代理的。

### 51.3.29 IME 集成：IRemoteComputerControlInputConnection

当输入路径启用时，`insertText()` 必须通过标准 IME 管道将文本路由到焦点输入字段，以便输入验证、自动更正、密码屏蔽和无障碍事件都像软键盘输入一样触发。该机制是 `IRemoteComputerControlInputConnection.aidl`（`frameworks/base/core/java/com/android/internal/inputmethod/IRemoteComputerControlInputConnection.aidl`）。

流程如下：
- 代理调用 `ComputerControlSession.insertText(text, replaceExisting, commit)`。
- 调用到达系统服务端的 `ComputerControlSessionImpl`。
- 实现在 `InputMethodManagerService.UserData.mComputerControlInputConnectionMap`（`frameworks/base/services/core/java/com/android/server/inputmethod/InputMethodManagerService.java`）中查找会话显示屏的 `IRemoteComputerControlInputConnection`，键为客户自行报告的显示 ID。
- 远程连接包装了焦点窗口的 `InputConnection`，并通过 `commitText()`、`setComposingText()` 和 `deleteSurroundingText()` 转发文本——这些方法与软键盘使用的相同。
- 目标应用通过其正常的 `InputConnection` 回调看到文本到达，在形式上与软键盘调用无法区分。

按键为显示 ID 很重要，因为每个计算机控制会话拥有自己的受信任显示屏。在 Android 17 中 `MAXIMUM_CONCURRENT_SESSIONS` 为 `1`，因此一次只有一个会话活跃；显示 ID 仍然可以消除哪个会话的文本路由到哪里的歧义，并保持设计为更大的上限做好准备。

当 `InputConnection` 路径不可用时，`insertText()` 会回退到通过 `VirtualDpad` 设备注入按键事件。回退是功能性的，但会丢失 IME 的文本整形行为——自动更正不运行，密码字段在输入时不会屏蔽，并且过滤 `onTextChanged` 中输入的目标应用会看到逐个字符的事件，而不是批量的提交。

### 51.3.30 特性标志集

计算机控制在 `virtual_devices` 命名空间（`frameworks/base/core/java/android/companion/virtual/flags/flags.aconfig`）中受一组 aconfig 标志控制。它们清晰地将独立功能的推出分开。在 Android 17 中，标志如下：

| 标志 | 控制内容 |
|------|-------|
| `computer_control_access` | 核心功能：`ACCESS_COMPUTER_CONTROL` 权限和会话 API |
| `computer_control_per_app_consent` | 会话的每应用同意模型（51.3.24） |
| `computer_control_role_assistant_requirement` | 需要 `ASSISTANT` 角色才能创建会话 |
| `computer_control_managed_profiles` | 托管（工作）配置文件中的计算机控制支持 |
| `computer_control_cross_device` | 跨设备计算机控制会话 |
| `computer_control_support_v5` | 计算机控制「v5」API 表面 |

设备可以随核心表面（`computer_control_access` 开启）一起发布计算机控制，而无需承诺每个策略层——这对于分阶段推出很有用，其中每个应用同意模型和助手角色要求逐步落地。相反，设备也可以从一开始就开启所有标志，以实现完整姿态。

标志集也可作为路线图阅读：在计算机控制处于不熟悉的演进阶段时，读者可以检查哪些标志已开启（`adb shell device_config get virtual_devices <flag_name>`），以确定运行中的设备实际支持哪些功能，而不管 API 表面宣传了什么。

### 51.3.31 配套设备子系统锚定

计算机控制是作为 VirtualDeviceManager 的一个**子系统**实现的，而非与它并列。这带来了三个架构性后果：

1. **代码位置**。服务端类位于 `frameworks/base/services/companion/`（VDM 服务树），而非 `frameworks/base/services/core/`。包路径嵌入了 `virtual/computercontrol/`，以在文件系统级别明确从属关系。
2. **生命周期所有者**。`VirtualDeviceManagerService` 拥有 `ComputerControlSessionProcessor` 实例和 `AutomatedPackagesRepository`。当 VDM 拆除时——例如，当最后一个虚拟设备被释放且 VDM 进入空闲路径时——计算机控制状态也随之拆除。计算机控制不能比其父级存活更久。
3. **复用 VDM 原语**。计算机控制没有发明自己的显示、输入或表面捕获栈。它组合了现有的 VDM 原语（`VirtualDevice`、`VirtualDisplay`、`VirtualDpad`、`VirtualTouchscreen`），并应用了计算机控制特定的会话策略。计算机控制的添加内容很窄：显示屏上的信任标志组合、输入上的固定产品 ID（51.3.21）、会话范围的同意和 AppOps 跟踪（51.3.24–51.3.25）以及无障碍代理稳定性检测器（51.3.27）。

第 52 章介绍了通用 VDM 机制：如何构造和注册 `VirtualDevice`、虚拟显示如何表面化到 WindowManager、虚拟输入事件如何通过 `InputDispatcher` 分发，以及更广泛的配套设备生态系统（BLE 关联、远程设备认证）如何与 VDM 并列。对受信任 `VirtualDisplay` 如何接入 WindowManager 以及 WindowManager 在其上做了哪些不同处理感兴趣的读者应遵循该交叉引用。对计算机控制为何如此组合这些原语以及该组合强制执行哪些用户透明度契约感兴趣的读者应停留在本章。

### 51.3.32 已知消费者

计算机控制的第一个广泛发布消费者是 **Gemini in Android** 助手。代理循环的内部代号是 **Bonobo**（日志前缀 `#bnb#` 出现在应用跟踪中）；该代理在 AGSA 进程（`com.google.android.googlequicksearchbox`）中运行，并消耗本章记录的 AOSP 公共计算机控制 API。AOSP 本身不附带计算机控制代理——`frameworks/base/libs/computercontrol/` 和上面描述的系统服务包是框架代码，而非应用代码。该代理是 GMS 端的，不在本检出范围内，但它作为第一个生产环境计算机控制消费者的存在，塑造了 API 的当前表面。

Gemini 消费者中可观察到的两种模式值得任何新的计算机控制代理注意：

- **与 AppFunctions 的双路径回退**。代理在其清单中声明两个 `<uses-library>` 条目：`com.android.extensions.appfunctions` 和 `com.android.extensions.computercontrol`。它偏好使用 AppFunctions（第 51.2 节的结构化 API 路径）来处理发布 `AppFunctionService` 支持的功能的应用，并回退到计算机控制来处理不发布的应用。同一个代理可以驱动两者，因为两个框架在 SDK 扩展层面组合：代理链接两者，首先查询 `AppFunctionManager`，并对功能发现返回空的应用使用计算机控制。
- **实时镜像作为用户信任表面**。代理在其聊天 UI 中渲染 `InteractiveMirror`（51.3.5），以便用户实时观看操作，并可以通过触摸转发路径随时交还控制。这与框架的意图一致：计算机控制并未使实时查看*可选*，而是使缺少实时查看成为不寻常的情况。一个在无可见镜像的情况下运行计算机控制的代理，用户理应怀疑它。

Bonobo 代理循环如何与本章记录的计算机控制 API 组合。代理本身是 GMS 端的；右侧的框架是 AOSP。

```mermaid
sequenceDiagram
    participant Bonobo as Bonobo agent in AGSA
    participant Server as Gemini server
    participant Session as ComputerControlSession (51.3.3)
    participant Mirror as MirrorView in chat UI (51.3.5)

    loop until task complete or HAND_OVER
        Bonobo->>Session: getScreenshot
        Session-->>Bonobo: PNG bytes
        Bonobo->>Server: upload screenshot over ProcessQuery stream
        Server-->>Bonobo: action TAP / SCROLL / GO_BACK / INSERT_TEXT / WAIT / HAND_OVER
        alt action is HAND_OVER
            Bonobo->>Session: handOverApplications
        else other action
            Bonobo->>Session: tap / swipe / insertText / performAction
        end
        Session->>Mirror: render updated frame
        Mirror-->>Bonobo: optional user touch forwarded back
    end
```

循环在服务器响应 `HAND_OVER` 或用户通过镜像手动控制时终止。动作词汇表（`TAP`、`SCROLL`、`GO_BACK`、`INSERT_TEXT`、`WAIT`、`HAND_OVER`）一对一映射到 51.3.3 中记录的 `ComputerControlSession` 方法和导航 `performAction` 代码——代理不会合成框架未暴露的输入，并且框架接受的每个动作都可以由代理发出。双向 `ProcessQuery` 流是代理用于上传截图和接收动作的 gRPC 通道；该流是 GMS 端的，不在本检出范围内，但其形状很重要，因为它解释了循环的**服务器驱动**性质：代理是一个瘦执行者，在每次观察后询问服务器下一步该做什么。

除了 Gemini 之外，计算机控制首先在最高端的 Pixel 和 Galaxy 设备上推出，并随着上述特性标志的推进而扩大范围。采用计算机控制的新消费者应期望 API 表面保持稳定（如本章所述），而策略层（哪些标志默认开启）则会继续收紧。

### 51.3.33 Android 17 的安全性与能力变更

计算机控制（通过标志控制）在 Android 16 中推出，但 Android 17 对其几个部分进行了重做——这是章节开头的「大幅扩展和重构」：

- **权限加固**。门控权限 `ACCESS_COMPUTER_CONTROL` 从 16 的 `internal|knownSigner`（通过 `config_accessComputerControlKnownSigners` 进行证书固定）移到了 17 的 `internal|privileged`（`core/res/AndroidManifest.xml:9531`），由 `privapp-permissions-platform.xml` 条目支持——即从签名者固定变为特权应用允许列表模型。一个新的签名权限 `MANAGE_COMPUTER_CONTROL_CONSENT`（`AndroidManifest.xml:9537`）守卫同意管理层。
- **每应用同意**。同意模型从 16 的会话/全局 `computer_control_consent` 标志移到了 17 的每目标应用 `computer_control_per_app_consent`（在 51.3.30 的标志集中）：用户现在*按目标应用*授予或拒绝代理的访问，而不是为整个会话一次授权；授权记录在现有的 `OPSTR_COMPUTER_CONTROL` AppOp 上（`"android:computer_control"`，该操作本身早于 17——每应用门控是 17 的变更）。
- **音频捕获与注入**。新的服务器组件 `ComputerControlAudioCapture` 和 `ComputerControlAudioInjector`（由 `ComputerControlSessionImpl` 中创建的 `VirtualAudioDevice` 支持）让会话捕获和注入其虚拟设备上的音频——这是 16 中缺失的能力，将代理的观察/行动循环扩展到了屏幕和输入之外。
- **明确「观察」部分**。`ComputerControlSession.getAccessibilityWindows()`（`core/java/android/companion/virtual/computercontrol/ComputerControlSession.java:798`）是代理用于*查看*结构化 UI 的无障碍窗口读取——与截图路径对应——委托给内部的 `ComputerControlAccessibilityProxy`（一个包私有的 `AccessibilityDisplayProxy` 子类，51.3.27）。

虚拟键盘的移除（文本现在通过 51.3.29 的 IME 路径路由）以及完整的六个标志集已在 51.3.29–51.3.30 中介绍；上面列出的是 17 中添加的安全模型和能力增量。
## 51.4 设备端智能（OnDeviceIntelligence）

设备端智能（OnDeviceIntelligence，ODI）框架提供了一个系统级 API，用于在沙盒化进程中运行大型 ML 模型（包括 LLM）。其设计原则是：模型权重和推理逻辑永远不应被调用应用直接访问。

**源代码树：**

```
frameworks/base/packages/NeuralNetworks/
    framework/platform/java/android/app/ondeviceintelligence/
        OnDeviceIntelligenceManager.java        -- Client API
        Feature.java                            -- Model feature descriptor
        FeatureDetails.java                     -- Feature metadata
        InferenceInfo.java                      -- Inference statistics
        ProcessingCallback.java                 -- Non-streaming result callback
        StreamingProcessingCallback.java        -- Streaming result callback
        OnDeviceIntelligenceException.java      -- Typed errors
        TokenInfo.java                          -- Token-level information
        ...
    framework/platform/java/android/service/ondeviceintelligence/
        OnDeviceSandboxedInferenceService.java  -- Isolated inference service
        OnDeviceIntelligenceService.java        -- Non-isolated counterpart
        ...
    service/platform/java/com/android/server/ondeviceintelligence/
        OnDeviceIntelligenceManagerService.java -- SystemService
        RemoteOnDeviceSandboxedInferenceService.java
        RemoteOnDeviceIntelligenceService.java
        ServiceConnector.java
        InferenceInfoStore.java
        ...
```

### 51.4.1 架构

```mermaid
graph TB
    subgraph "Calling App"
        APP["App with<br/>USE_ON_DEVICE_INTELLIGENCE"]
        ODIM[OnDeviceIntelligenceManager]
    end

    subgraph "system_server"
        ODIMS[OnDeviceIntelligenceManagerService]
        RODI[RemoteOnDeviceIntelligenceService]
        RODSI[RemoteOnDeviceSandboxedInferenceService]
    end

    subgraph "OEM Intelligence Process"
        ODIS[OnDeviceIntelligenceService]
        STORAGE[Storage / Model Files]
    end

    subgraph "Isolated Process (android:isolatedProcess=true)"
        ODSIS[OnDeviceSandboxedInferenceService]
        MODEL[ML Model Runtime]
    end

    APP --> ODIM
    ODIM -- "Binder" --> ODIMS
    ODIMS --> RODI
    ODIMS --> RODSI
    RODI -- "bind" --> ODIS
    RODSI -- "bind (isolated)" --> ODSIS
    ODIS -- "file descriptors" --> ODSIS
    ODSIS --> MODEL
```

### 51.4.2 客户端：OnDeviceIntelligenceManager

管理器是一个`@SystemApi`服务，需要`USE_ON_DEVICE_INTELLIGENCE`权限：

```java
// frameworks/base/packages/NeuralNetworks/framework/platform/java/
//   android/app/ondeviceintelligence/OnDeviceIntelligenceManager.java

@SystemApi
@SystemService(Context.ON_DEVICE_INTELLIGENCE_SERVICE)
public final class OnDeviceIntelligenceManager {
```

关键操作：

| 方法 | 用途 |
|--------|---------|
| `getVersion()` | 查询远程实现版本 |
| `getRemoteServicePackageName()` | 获取提供推理的 OEM 包名 |
| `listFeatures()` | 列出可用的 ML 特性/模型 |
| `getFeature()` | 获取特定特性的详情 |
| `requestFeatureDownload()` | 触发模型下载 |
| `processRequest()` | 非流式推理请求 |
| `processRequestStreaming()` | 流式（逐 token）推理 |
| `getTokenInfo()` | Token 计数/分析 |
| `registerLifecycleListener()` | 模型加载/卸载通知 |

### 51.4.3 沙盒化推理服务

实际推理在独立进程中运行：

```java
// frameworks/base/packages/NeuralNetworks/framework/platform/java/
//   android/service/ondeviceintelligence/OnDeviceSandboxedInferenceService.java

@SystemApi
public abstract class OnDeviceSandboxedInferenceService extends Service {
    public static final String SERVICE_INTERFACE =
            "android.service.ondeviceintelligence.OnDeviceSandboxedInferenceService";
```

清单文件声明：
```xml
<service android:name=".SampleSandboxedInferenceService"
         android:permission="android.permission.BIND_ONDEVICE_SANDBOXED_INFERENCE_SERVICE"
         android:isolatedProcess="true">
</service>
```

`isolatedProcess="true"`标志意味着该服务：

- 无网络访问
- 无法访问应用的数据目录
- 无法访问内容提供者
- 只能接收系统显式传递的文件描述符

模型权重通过`OnDeviceIntelligenceService`（非隔离的伴生服务）传递的`ParcelFileDescriptor`对象到达独立进程。

### 51.4.4 双服务架构

ODI 采用双服务架构：

```mermaid
graph LR
    subgraph "Normal Process"
        ODIS["OnDeviceIntelligenceService<br/>(has storage access)"]
    end
    subgraph "Isolated Process"
        ODSIS["OnDeviceSandboxedInferenceService<br/>(no storage, no network)"]
    end
    ODIS -- "ParcelFileDescriptor<br/>(model weights)" --> ODSIS
    ODIS -- "RemoteStorageService<br/>(read-only file access)" --> ODSIS
```

1. **OnDeviceIntelligenceService** -- 在 OEM 的正常进程中运行，具有完整的存储访问权限。负责模型管理、下载，并向独立进程提供模型文件。

2. **OnDeviceSandboxedInferenceService** -- 在独立进程中运行。执行实际推理。仅通过文件描述符接收模型权重。这种设计确保即使推理引擎被攻破，也无法泄露模型权重或用户数据。

### 51.4.5 模型生命周期事件

框架支持模型加载/卸载广播通知：

```java
// OnDeviceSandboxedInferenceService.java

public static final String MODEL_LOADED_BROADCAST_INTENT =
    "android.service.ondeviceintelligence.MODEL_LOADED";
public static final String MODEL_UNLOADED_BROADCAST_INTENT =
    "android.service.ondeviceintelligence.MODEL_UNLOADED";
```

### 51.4.6 系统服务

`OnDeviceIntelligenceManagerService`继承自`SystemService`，并在 SYSTEM 用户下运行（而非每个用户），因为 ML 模型可能占用较高内存：

```java
// frameworks/base/packages/NeuralNetworks/service/platform/java/
//   com/android/server/ondeviceintelligence/OnDeviceIntelligenceManagerService.java

public class OnDeviceIntelligenceManagerService extends SystemService {
    private static final String NAMESPACE_ON_DEVICE_INTELLIGENCE = "ondeviceintelligence";
    private static final long MAX_AGE_MS = TimeUnit.HOURS.toMillis(3);
    ...
```

该服务维护与两个远程服务的连接状态，并处理：

- 权限强制执行（仅拥有`USE_ON_DEVICE_INTELLIGENCE`的应用）
- 通过`DeviceConfig`命名空间`ondeviceintelligence`进行配置
- 用于追踪推理统计信息的`InferenceInfoStore`
- 用于测试的临时服务覆盖

### 51.4.7 InferenceInfo

框架引入了`InferenceInfo`用于提供性能元数据：

```java
// OnDeviceIntelligenceManager.java

public static final String KEY_REQUEST_INFERENCE_INFO = "request_inference_info";
```

当请求时，回调会收到包含推理运行时时序和吞吐量指标的`InferenceInfo`。

### 51.4.8 特性发现与下载

特性生命周期遵循“发现-下载-使用”模式：

```mermaid
sequenceDiagram
    participant App
    participant Manager as OnDeviceIntelligenceManager
    participant Service as ManagerService
    participant OEM as OnDeviceIntelligenceService
    participant Sandbox as SandboxedInferenceService

    App->>Manager: listFeatures(executor, callback)
    Manager->>Service: IPC
    Service->>OEM: listFeatures()
    OEM-->>App: List<Feature>

    App->>Manager: getFeatureDetails(feature, executor, callback)
    Manager->>Service: IPC
    Service->>OEM: getFeatureDetails()
    OEM-->>App: FeatureDetails (status, size, etc.)

    App->>Manager: requestFeatureDownload(feature, cancel, executor, callback)
    Manager->>Service: IPC
    Service->>OEM: requestFeatureDownload()
    OEM-->>App: onDownloadStarted(bytesToDownload)
    OEM-->>App: onDownloadProgress(bytesDownloaded)
    OEM-->>App: onDownloadCompleted(downloadParams)

    App->>Manager: processRequest(feature, request, cancel, executor, callback)
    Manager->>Service: IPC
    Service->>Sandbox: processRequest()
    Sandbox-->>App: onResult(response)
```

`DownloadCallback`接口提供细粒度进度：

```java
// OnDeviceIntelligenceManager.java

public void requestFeatureDownload(@NonNull Feature feature,
        @Nullable CancellationSignal cancellationSignal,
        @NonNull @CallbackExecutor Executor callbackExecutor,
        @NonNull DownloadCallback callback) {
```

下载失败原因包括：

- `DOWNLOAD_FAILURE_STATUS_DOWNLOADING` -- 正在下载中
- `DOWNLOAD_FAILURE_STATUS_NOT_ENOUGH_DISK_SPACE` -- 磁盘空间不足
- `DOWNLOAD_FAILURE_STATUS_NETWORK_FAILURE` -- 网络故障

### 51.4.9 处理模式

ODI 支持两种处理模式：

**非流式（请求/响应）：**

```java
@RequiresPermission(Manifest.permission.USE_ON_DEVICE_INTELLIGENCE)
public void processRequest(@NonNull Feature feature,
        @NonNull @InferenceParams Bundle request,
        @Nullable CancellationSignal cancellationSignal,
        @NonNull @CallbackExecutor Executor callbackExecutor,
        @NonNull ProcessingCallback callback);
```

**流式（逐 token）：**

```java
@RequiresPermission(Manifest.permission.USE_ON_DEVICE_INTELLIGENCE)
public void processRequestStreaming(@NonNull Feature feature,
        @NonNull @InferenceParams Bundle request,
        @Nullable CancellationSignal cancellationSignal,
        @NonNull @CallbackExecutor Executor callbackExecutor,
        @NonNull StreamingProcessingCallback callback);
```

流式模式对于 LLM 推理至关重要，因为生成完整响应可能需要数秒，但单个 token 的到达速度要快得多。

### 51.4.10 Token 信息

`requestTokenInfo()` API 在不执行完整推理的情况下计算 token 级元数据：

```java
@RequiresPermission(Manifest.permission.USE_ON_DEVICE_INTELLIGENCE)
public void requestTokenInfo(@NonNull Feature feature,
        @NonNull @InferenceParams Bundle request,
        @Nullable CancellationSignal cancellationSignal,
        @NonNull @CallbackExecutor Executor callbackExecutor,
        @NonNull OutcomeReceiver<TokenInfo, OnDeviceIntelligenceException> outcomeReceiver);
```

该功能用于：

- 推理前统计 token 数量（以检查上下文限制）
- 估算推理成本/时间
- 在不进行完整生成的情况下进行 token 级分析

### 51.4.11 生命周期监听器

应用可以注册以在模型加载或卸载时收到通知：

```java
// OnDeviceIntelligenceManager.java

private final Map<OnDeviceSandboxedInferenceService.LifecycleListener,
        ILifecycleListener.Stub> mLifecycleListeners = new ConcurrentHashMap<>();
```

这使得应用可以：

- 在模型加载时显示加载指示器
- 根据模型可用性调整 UI
- 在用户需要之前触发模型加载以预预热

### 51.4.12 处理状态更新

沙盒化服务可以更新其处理状态：

```java
// OnDeviceSandboxedInferenceService.java

public static final String PROCESSING_STATE_BUNDLE_KEY = "processing_state";
```

状态更新使系统能够跟踪：

- 服务是否正在积极处理
- 模型使用了多少内存
- 服务是否处于降级状态

### 51.4.13 配置与 DeviceConfig

系统服务通过`ondeviceintelligence` DeviceConfig 命名空间控制：

```java
// OnDeviceIntelligenceManagerService.java

private static final String NAMESPACE_ON_DEVICE_INTELLIGENCE = "ondeviceintelligence";
private static final String KEY_SERVICE_ENABLED = "service_enabled";
private static final boolean DEFAULT_SERVICE_ENABLED = true;
```

OEM 通过系统资源配置实现包。可以通过 shell 命令临时覆盖服务以进行测试。

### 51.4.14 流式推理协议细节

流式 API 增量地传递部分推理结果，非常适合 LLM 逐 token 输出，但并不局限于 LLM：

```mermaid
sequenceDiagram
    participant App
    participant Manager as OnDeviceIntelligenceManager
    participant Service as ManagerService
    participant Sandbox as SandboxedInferenceService

    App->>Manager: processRequestStreaming(feature, request, callback)
    Manager->>Service: IPC (IStreamingResponseCallback)
    Service->>Sandbox: processRequestStreaming()

    loop For each generated token
        Sandbox->>Service: onNewContent(partialResult)
        Service->>Manager: IStreamingResponseCallback.onNewContent()
        Manager->>App: StreamingProcessingCallback.onPartialResult(bundle)
    end

    Sandbox->>Service: onSuccess(finalResult)
    Service->>Manager: IStreamingResponseCallback.onSuccess()
    Manager->>App: StreamingProcessingCallback.onResult(bundle)
```

`IStreamingResponseCallback`定义了通信协议：

```java
// OnDeviceIntelligenceManager.java (processRequestStreaming)

IStreamingResponseCallback callback = new IStreamingResponseCallback.Stub() {
    @Override
    public void onNewContent(@InferenceParams Bundle result) {
        Binder.withCleanCallingIdentity(() -> {
            callbackExecutor.execute(
                    () -> streamingProcessingCallback.onPartialResult(result));
        });
    }

    @Override
    public void onSuccess(@InferenceParams Bundle result) {
        Binder.withCleanCallingIdentity(() -> {
            callbackExecutor.execute(
                    () -> streamingProcessingCallback.onResult(result));
        });
    }

    @Override
    public void onFailure(int errorCode, String errorMessage,
            PersistableBundle errorParams) {
        Binder.withCleanCallingIdentity(() -> {
            callbackExecutor.execute(
                    () -> streamingProcessingCallback.onError(
                            new OnDeviceIntelligenceException(
                                    errorCode, errorMessage, errorParams)));
        });
    }
```

### 51.4.15 数据增强协议

ODI 的一个独特功能是数据增强回调，它允许沙盒化推理服务在推理过程中向调用应用请求额外数据：

```java
// OnDeviceIntelligenceManager.java

@Override
public void onDataAugmentRequest(@NonNull @InferenceParams Bundle request,
        @NonNull RemoteCallback contentCallback) {
    Binder.withCleanCallingIdentity(() -> callbackExecutor.execute(
            () -> processingCallback.onDataAugmentRequest(request, result -> {
                Bundle bundle = new Bundle();
                bundle.putParcelable(AUGMENT_REQUEST_CONTENT_BUNDLE_KEY, result);
                callbackExecutor.execute(() -> contentCallback.sendResult(bundle));
            })));
}
```

```mermaid
sequenceDiagram
    participant App
    participant Sandbox as SandboxedInferenceService

    App->>Sandbox: processRequest(initialData)
    Sandbox->>Sandbox: Begin inference
    Note over Sandbox: Needs additional context
    Sandbox->>App: onDataAugmentRequest(request)
    App->>App: Fetch additional data
    App->>Sandbox: contentCallback.sendResult(augmentedData)
    Sandbox->>Sandbox: Continue inference with augmented data
    Sandbox->>App: onResult(finalResponse)
```

这种模式支持检索增强生成（RAG），即模型可以在生成过程中请求相关文档。

### 51.4.16 ProcessingSignal

除了`CancellationSignal`，ODI 还提供了`ProcessingSignal`，用于在处理过程中向推理服务发送自定义控制信号：

```java
// OnDeviceIntelligenceManager.java

public void processRequest(@NonNull Feature feature,
        @NonNull @InferenceParams Bundle request,
        @RequestType int requestType,
        @Nullable CancellationSignal cancellationSignal,
        @Nullable ProcessingSignal processingSignal,
        @NonNull @CallbackExecutor Executor callbackExecutor,
        @NonNull ProcessingCallback processingCallback) {
```

这使得应用可以：

- 在流中调整生成参数（例如改变 temperature）
- 发送上下文更新信号
- 向模型提供实时反馈

### 51.4.17 功耗归属

ODI 跟踪推理功耗以进行归属：

```java
// OnDeviceIntelligenceManager.java

@RequiresPermission(Manifest.permission.DUMP)
@FlaggedApi(FLAG_ON_DEVICE_INTELLIGENCE_25Q4)
public @NonNull List<InferenceInfo> getLatestInferenceInfo(
        @CurrentTimeMillisLong long startTimeEpochMillis) {
    return mService.getLatestInferenceInfo(startTimeEpochMillis);
}
```

这使得系统能够正确地将电池使用归因于触发推理的应用，而不是归罪于推理服务本身。

### 51.4.18 安全边界

ODI 框架强制执行多个安全边界：

```mermaid
graph TB
    subgraph "App Process"
        A["App<br/>(USE_ON_DEVICE_INTELLIGENCE)"]
    end

    subgraph "system_server"
        B["ManagerService<br/>(permission enforcement)"]
    end

    subgraph "OEM Process"
        C["IntelligenceService<br/>(model management,<br/>storage access)"]
    end

    subgraph "Isolated Process"
        D["SandboxedInferenceService<br/>(NO network, NO storage,<br/>NO content providers)"]
    end

    A -->|"permission gate"| B
    B -->|"bind normal"| C
    B -->|"bind isolated"| D
    C -->|"ParcelFileDescriptor only"| D

    style D fill:#ffe0e0
```

**对独立进程的关键限制：**

- 无网络访问（android:isolatedProcess=true）
- 无法访问应用数据目录
- 无法访问内容提供者
- 只能接收显式传递的文件描述符
- 系统强制执行内存限制
- 系统可随时终止该进程

这种设计意味着即使攻击者攻破了推理引擎（例如通过模型权重投毒攻击），也无法从设备中泄露数据。

### 51.4.19 类型化内容与嵌入/图像描述模型（Android 17）

以上描述的 ODI 表面是通用的、基于`Bundle`的`processRequest`路径。Android 17 在此基础上添加了一个*类型化*层，由`on_device_intelligence_26q2`标志控制（`packages/modules/NeuralNetworks/flags/ondevice_intelligence.aconfig:26`），位于`frameworks/base/packages/NeuralNetworks/framework/platform/java/android/app/ondeviceintelligence/`：

- **结构化多模态内容。** `Content.java`及其`Part`携带类型化的片段——文本、图像和音频——其中大块数据通过`ParcelFileDescriptor`流式传输，而非通过`Bundle`复制。公共的`OnDeviceModel`基类（具有`MODEL_STATUS_*`状态）和`ModelDownloadCallback`为模型提供了统一的可用性/下载生命周期。
- **两个具体的类型化模型系列。** `embedding/EmbeddingModel.java`生成向量嵌入（将`EmbeddingRequest`（包含`Content`）转换为`EmbeddingResponse`（包含`EmbeddingVector`），并提供`getDimension()` / `getSupportedModalities()`），而`imagedescription/ImageDescriptionModel.java`将图像转换为文本描述。`OnDeviceIntelligenceManager`为两者增加了匹配的`list…Models()` / `generate…()`入口点，均标记为`@FlaggedApi(FLAG_ON_DEVICE_INTELLIGENCE_26Q2)`。

这些扩展将 ODI 从“在 Bundle 上运行不透明生成模型”提升为“在结构化多模态内容上调用类型化嵌入或图像描述模型”，这正是智能体功能在检索（嵌入）和视觉基础（图像描述）方面所需的形态——仍然位于 51.4.18 所述的同一沙盒化推理隔离环境中。
## 51.5 NeuralNetworks（NNAPI）

神经网路 API（NNAPI）是 AOSP 中用于加速机器学习推理的硬件抽象层。自 Android 8.1 起已成为 AOSP 的一部分，现作为 Mainline 模块交付。

Android 17 还在 `frameworks/base/core/java/android/npumanager/` 下引入了一个新的、更高层次的 NPU 访问接口。该子系统（NpuManager）在另一章节（第 53 章）中介绍；本节专注于 NNAPI——这一长期存在的 C 级加速器路径，当前原生机器学习工作负载仍以它为目标。

**源码树：**

```
packages/modules/NeuralNetworks/          (104 MB)
    runtime/                              -- C++ runtime library
        NeuralNetworks.cpp                -- C API entry points
        Manager.cpp                       (1376 lines) -- Device management
        CompilationBuilder.cpp            -- Model compilation
        ExecutionBuilder.cpp              -- Inference execution
        ExecutionPlan.cpp                 -- Multi-device partitioning
        ...
    common/types/include/nnapi/
        IDevice.h                         -- HAL device interface
        Types.h                           -- Shared type definitions
    driver/                               -- Reference CPU driver
    framework/                            -- Java/AIDL framework
    service/                              -- NNAPI service
    extensions/                           -- Vendor extensions
    shim_and_sl/                          -- Support library / shim
```

### 51.5.1 架构

```mermaid
graph TB
    subgraph "App Process"
        APP["ML Framework<br/>(TFLite, ONNX, etc.)"]
        CAPI["C API<br/>(NeuralNetworks.h)"]
    end

    subgraph "NNAPI Runtime"
        MGR["Manager<br/>(device discovery)"]
        COMP["CompilationBuilder<br/>(model optimization)"]
        EXEC["ExecutionBuilder<br/>(inference dispatch)"]
        PLAN["ExecutionPlan<br/>(multi-device partitioning)"]
        BURST["BurstBuilder<br/>(reusable execution)"]
    end

    subgraph "HAL Layer"
        IDEV["IDevice<br/>(driver interface)"]
        IPM["IPreparedModel<br/>(compiled model)"]
        IBUF["IBuffer<br/>(shared memory)"]
    end

    subgraph "Hardware"
        CPU["CPU<br/>(reference)"]
        GPU["GPU"]
        DSP["DSP"]
        NPU["NPU / TPU"]
    end

    APP --> CAPI
    CAPI --> MGR
    MGR --> COMP
    COMP --> EXEC
    EXEC --> PLAN
    PLAN --> BURST
    BURST --> IDEV
    IDEV --> IPM
    IPM --> IBUF
    IDEV --> CPU
    IDEV --> GPU
    IDEV --> DSP
    IDEV --> NPU
```

### 51.5.2 C API

公共 API 是在 `NeuralNetworks.h` 中定义的 C 接口。`NeuralNetworks.cpp` 中的实现会验证参数并委托给 C++ 构建器类：

```cpp
// packages/modules/NeuralNetworks/runtime/NeuralNetworks.cpp

// Contains all the entry points to the C Neural Networks API.
// We do basic validation of the operands and then call the class
// that implements the functionality.
```

编译时验证的关键数据类型：

```cpp
static_assert(ANEURALNETWORKS_FLOAT32 == 0, "...");
static_assert(ANEURALNETWORKS_INT32 == 1, "...");
static_assert(ANEURALNETWORKS_UINT32 == 2, "...");
static_assert(ANEURALNETWORKS_TENSOR_FLOAT32 == 3, "...");
static_assert(ANEURALNETWORKS_TENSOR_INT32 == 4, "...");
static_assert(ANEURALNETWORKS_TENSOR_QUANT8_ASYMM == 5, "...");
```

### 51.5.3 运行时管线

NNAPI 执行管线包含四个阶段：

```mermaid
graph LR
    A["1. Model<br/>Definition"] --> B["2. Compilation"]
    B --> C["3. Execution"]
    C --> D["4. Result<br/>Retrieval"]

    A2["ANeuralNetworksModel_create()"] --> A
    B2["ANeuralNetworksCompilation_create()"] --> B
    C2["ANeuralNetworksExecution_create()"] --> C
    D2["ANeuralNetworksExecution_getOutput*()"] --> D
```

1. **模型定义** —— 构建包含操作数和操作的计算图。每个操作都映射到标准化的神经网络算子（卷积、池化、激活等）。

2. **编译** —— `CompilationBuilder` 选择设备，若有需要则跨多个加速器对模型进行分区，并生成设备特定的代码。

3. **执行** —— `ExecutionBuilder` 将工作分派给设备。可同步、异步或带围栏执行。

4. **结果提取** —— 从共享内存缓冲区读取输出张量。

### 51.5.4 HAL：IDevice

`IDevice` 接口表示硬件加速器驱动程序：

```cpp
// packages/modules/NeuralNetworks/common/types/include/nnapi/IDevice.h

class IDevice {
   public:
    virtual const std::string& getName() const = 0;
    virtual const std::string& getVersionString() const = 0;
    virtual Version getFeatureLevel() const = 0;
    virtual DeviceType getType() const = 0;
    // Model compilation
    virtual GeneralResult<SharedPreparedModel> prepareModel(...) const = 0;
    // Memory allocation
    virtual GeneralResult<SharedBuffer> allocate(...) const = 0;
    ...
```

设备类型包括：

| 类型 | 说明 |
|------|------|
| `DeviceType::CPU` | 参考 CPU 实现 |
| `DeviceType::GPU` | 图形处理单元 |
| `DeviceType::ACCELERATOR` | 专用机器学习加速器（NPU/TPU） |
| `DeviceType::OTHER` | 其他硬件 |

### 51.5.5 多设备分区

`ExecutionPlan` 处理跨多个设备的模型分区。如果模型包含不同加速器最适合处理的操作，NNAPI 可以拆分模型：

```mermaid
graph TB
    subgraph "Model Graph"
        OP1[Conv2D] --> OP2[ReLU]
        OP2 --> OP3[MaxPool]
        OP3 --> OP4[FullyConnected]
        OP4 --> OP5[Softmax]
    end

    subgraph "Partitioned"
        P1["Partition 1: GPU<br/>Conv2D + ReLU + MaxPool"]
        P2["Partition 2: NPU<br/>FullyConnected + Softmax"]
    end

    OP3 --> P1
    OP5 --> P2
    P1 -- "shared memory" --> P2
```

### 51.5.6 突发执行

`BurstBuilder` 创建一个可重用的执行上下文，用于使用相同模型但不同输入数据进行重复推理。这分摊了编译和设置的代价：

```cpp
// packages/modules/NeuralNetworks/runtime/Manager.h

class RuntimeExecution {
   public:
    virtual std::tuple<int, std::vector<OutputShape>, Timing> compute(
            const SharedBurst& burstController,
            const OptionalTimePoint& deadline) const = 0;

    virtual std::tuple<int, int, ExecuteFencedInfoCallback, Timing> computeFenced(
            const std::vector<int>& waitFor,
            const OptionalTimePoint& deadline,
            const OptionalDuration& timeoutDurationAfterFence) const = 0;
};
```

### 51.5.7 厂商扩展

`extensions/` 目录允许厂商定义超出标准 NNAPI 规范的自定义操作和数据类型。扩展使用带命名空间的标识符以避免冲突：

```
vendor.google.custom_op = 0x0001
```

### 51.5.8 支持库与 Shim

`shim_and_sl/` 目录提供：

- **支持库（SL）：** 一个独立库，应用可将其捆绑以在 Android 版本之间获得一致的 NNAPI 行为。

- **Shim：** 在 AIDL 和 HIDL HAL 版本之间桥接，以实现向后兼容。

### 51.5.9 RuntimePreparedModel 抽象

`RuntimePreparedModel` 为硬件加速和基于 CPU 的执行提供了一个统一接口：

```cpp
// packages/modules/NeuralNetworks/runtime/Manager.h

class RuntimePreparedModel {
   public:
    virtual const Device* getDevice() const = 0;
    virtual SharedPreparedModel getInterface() const = 0;

    virtual std::tuple<int, std::vector<OutputShape>, Timing> execute(
            const std::vector<ModelArgumentInfo>& inputs,
            const std::vector<ModelArgumentInfo>& outputs,
            const std::vector<const RuntimeMemory*>& memories,
            const SharedBurst& burstController,
            MeasureTiming measure,
            const OptionalTimePoint& deadline,
            const OptionalDuration& loopTimeoutDuration,
            const std::vector<TokenValuePair>& metaData) const = 0;

    virtual std::tuple<int, int, ExecuteFencedInfoCallback, Timing> executeFenced(
            const std::vector<ModelArgumentInfo>& inputs,
            const std::vector<ModelArgumentInfo>& outputs,
            const std::vector<const RuntimeMemory*>& memories,
            const std::vector<int>& waitFor,
            MeasureTiming measure,
            const OptionalTimePoint& deadline,
            const OptionalDuration& loopTimeoutDuration,
            const OptionalDuration& timeoutDurationAfterFence,
            const std::vector<TokenValuePair>& metaData) const = 0;
```

`executeFenced` 变体支持：

- **等待围栏**：与其他 GPU/DSP 工作同步
- **围栏后超时**：相对于围栏信号设置截止时间
- **耗时测量**：可选地收集执行时间

### 51.5.10 NNAPI 数据类型

C API 定义了一组丰富的张量和标量类型：

```cpp
// packages/modules/NeuralNetworks/runtime/NeuralNetworks.cpp

static_assert(ANEURALNETWORKS_FLOAT32 == 0);
static_assert(ANEURALNETWORKS_INT32 == 1);
static_assert(ANEURALNETWORKS_UINT32 == 2);
static_assert(ANEURALNETWORKS_TENSOR_FLOAT32 == 3);
static_assert(ANEURALNETWORKS_TENSOR_INT32 == 4);
static_assert(ANEURALNETWORKS_TENSOR_QUANT8_ASYMM == 5);
static_assert(ANEURALNETWORKS_BOOL == 6);
static_assert(ANEURALNETWORKS_TENSOR_QUANT16_SYMM == 7);
static_assert(ANEURALNETWORKS_TENSOR_FLOAT16 == 8);
static_assert(ANEURALNETWORKS_TENSOR_BOOL8 == 9);
static_assert(ANEURALNETWORKS_FLOAT16 == 10);
static_assert(ANEURALNETWORKS_TENSOR_QUANT8_SYMM_PER_CHANNEL == 11);
static_assert(ANEURALNETWORKS_TENSOR_QUANT16_ASYMM == 12);
static_assert(ANEURALNETWORKS_TENSOR_QUANT8_SYMM == 13);
```

`static_assert` 检查保证了 ABI 稳定性——如果任何常量发生变化，编译将失败。

### 51.5.11 设备发现

`Manager` 类在运行时发现可用的加速器：

```mermaid
graph TB
    MGR["Manager::getDevices()"]
    MGR --> REG["Device Registry"]
    REG --> HAL_DEV1["HAL Device 1<br/>(GPU via AIDL)"]
    REG --> HAL_DEV2["HAL Device 2<br/>(NPU via AIDL)"]
    REG --> HAL_DEV3["HAL Device 3<br/>(DSP via HIDL shim)"]
    REG --> CPU_DEV["CPU Reference<br/>(built-in)"]
```

Manager 会：

1. 查询 `IDevice` 服务管理器以获取已注册的加速器
2. 读取其能力（支持的操作、性能信息）
3. 维护一个设备列表，用于模型编译和执行
4. 如果没有加速器匹配，则回退到 CPU 参考实现

### 51.5.12 内存管理

NNAPI 使用共享内存在应用和加速器之间实现零拷贝数据传输：

```mermaid
graph LR
    APP["App Memory<br/>(AHardwareBuffer)"] --> SHARED["Shared Memory<br/>(ashmem / ion)"]
    SHARED --> ACCEL["Accelerator<br/>DMA"]
```

`RuntimeMemory` 类管理内存池：

- **AHardwareBuffer**：用于 GPU 可访问的内存
- **Ashmem**：用于 CPU 到加速器的共享
- **Ion/DMA-buf**：用于直接硬件 DMA 访问

### 51.5.13 NNAPI 功能级别

NNAPI 经历了多个功能级别的演进，每个级别都增加了新的操作和能力：

| 功能级别 | Android 版本 | 主要新增内容 |
|---------|-------------|------------|
| 1 | 8.1（API 27） | 基础操作：Conv2D、MaxPool、ReLU |
| 2 | 9（API 28） | BatchNorm、LSTM、更多量化操作 |
| 3 | 10（API 29） | 控制流（IF、WHILE）、围栏执行 |
| 4 | 11（API 30） | 服务质量、模型优先级 |
| 5 | 12（API 31） | 有符号 8 位量化 |
| 6 | 13（API 33） | AIDL HAL 接口 |
| 7 | 14（API 34） | 厂商扩展 |
| 8 | 15（API 35） | FlatBuffer 模型格式 |

### 51.5.14 遥测

运行时包含一个 `Telemetry` 模块，用于收集匿名化性能指标：

```cpp
// packages/modules/NeuralNetworks/runtime/NeuralNetworks.cpp

#include "Telemetry.h"
```

指标包括：

- 每个设备的编译时间
- 执行延迟
- 错误率
- 设备选择结果
- 内存分配模式

### 51.5.15 NNAPI C API 生命周期

一个完整的 NNAPI 工作流程包括按顺序执行以下 API 调用：

```mermaid
graph TD
    A["ANeuralNetworksModel_create()"] --> B["ANeuralNetworksModel_addOperand()<br/>(repeat for each tensor)"]
    B --> C["ANeuralNetworksModel_setOperandValue()<br/>(for constants)"]
    C --> D["ANeuralNetworksModel_addOperation()<br/>(repeat for each op)"]
    D --> E["ANeuralNetworksModel_identifyInputsAndOutputs()"]
    E --> F["ANeuralNetworksModel_finish()"]
    F --> G["ANeuralNetworksCompilation_create()"]
    G --> H["ANeuralNetworksCompilation_setPreference()"]
    H --> I["ANeuralNetworksCompilation_finish()"]
    I --> J["ANeuralNetworksExecution_create()"]
    J --> K["ANeuralNetworksExecution_setInput()<br/>(bind input buffers)"]
    K --> L["ANeuralNetworksExecution_setOutput()<br/>(bind output buffers)"]
    L --> M["ANeuralNetworksExecution_compute()<br/>or startCompute()"]
    M --> N["Read output buffers"]
    N --> O["ANeuralNetworksExecution_free()"]
    O --> P["ANeuralNetworksCompilation_free()"]
    P --> Q["ANeuralNetworksModel_free()"]
```

### 51.5.16 编译偏好

```c
// ANeuralNetworksCompilation_setPreference() options:
ANEURALNETWORKS_PREFER_LOW_POWER       // Battery efficient
ANEURALNETWORKS_PREFER_FAST_SINGLE_ANSWER  // Minimum latency
ANEURALNETWORKS_PREFER_SUSTAINED_SPEED    // Sustained throughput
```

这些偏好会指导设备选择：

- `LOW_POWER` 可能优先使用 DSP 而非 GPU
- `FAST_SINGLE_ANSWER` 可能优先使用峰值性能最高的 GPU
- `SUSTAINED_SPEED` 可能优先使用热余量充足的设备

### 51.5.17 错误处理

NNAPI 对所有操作使用整数错误码：

| 错误码 | 名称 | 含义 |
|------|------|------|
| 0 | `ANEURALNETWORKS_NO_ERROR` | 成功 |
| 1 | `ANEURALNETWORKS_OUT_OF_MEMORY` | 内存分配失败 |
| 2 | `ANEURALNETWORKS_INCOMPLETE` | 操作尚未完成 |
| 3 | `ANEURALNETWORKS_UNEXPECTED_NULL` | 期望非空却遇到空指针 |
| 4 | `ANEURALNETWORKS_BAD_DATA` | 无效的模型或数据 |
| 5 | `ANEURALNETWORKS_OP_FAILED` | 硬件执行失败 |
| 6 | `ANEURALNETWORKS_BAD_STATE` | 该操作的状态无效 |
| 7 | `ANEURALNETWORKS_UNMAPPABLE` | 无法映射到该设备 |
| 8 | `ANEURALNETWORKS_OUTPUT_INSUFFICIENT_SIZE` | 输出缓冲区过小 |
| 9 | `ANEURALNETWORKS_UNAVAILABLE_DEVICE` | 设备不可用 |
| 10 | `ANEURALNETWORKS_MISSED_DEADLINE_TRANSIENT` | 临时性截止时间错过 |
| 11 | `ANEURALNETWORKS_MISSED_DEADLINE_PERSISTENT` | 持续性截止时间错过 |
| 12 | `ANEURALNETWORKS_RESOURCE_EXHAUSTED_TRANSIENT` | 临时性资源耗尽 |
| 13 | `ANEURALNETWORKS_RESOURCE_EXHAUSTED_PERSISTENT` | 持续性资源耗尽 |
| 14 | `ANEURALNETWORKS_DEAD_OBJECT` | 驱动程序进程死亡 |

### 51.5.18 支持的操作

NNAPI 支持超过 100 种神经网络操作，包括：

**激活函数：**

- RELU、RELU1、RELU6
- LOGISTIC（sigmoid）
- TANH
- ELU、HARD_SWISH

**卷积：**

- CONV_2D、DEPTHWISE_CONV_2D
- TRANSPOSE_CONV_2D
- GROUPED_CONV_2D

**池化：**

- AVERAGE_POOL_2D、MAX_POOL_2D
- L2_POOL_2D

**归一化：**

- BATCH_NORMALIZATION
- L2_NORMALIZATION
- LOCAL_RESPONSE_NORMALIZATION
- INSTANCE_NORMALIZATION

**循环：**

- LSTM、UNIDIRECTIONAL_SEQUENCE_LSTM
- BIDIRECTIONAL_SEQUENCE_LSTM
- UNIDIRECTIONAL_SEQUENCE_RNN
- BIDIRECTIONAL_SEQUENCE_RNN

**逐元素：**

- ADD、SUB、MUL、DIV
- FLOOR、CEIL、ABS、NEG
- POW、SQRT、RSQRT、EXP、LOG
- SIN、MINIMUM、MAXIMUM
- LESS、LESS_EQUAL、EQUAL、NOT_EQUAL

**形状操作：**

- RESHAPE、SQUEEZE、EXPAND_DIMS
- CONCATENATION、SPLIT
- TRANSPOSE、GATHER、SELECT
- SLICE、STRIDED_SLICE、PAD
- TILE、REVERSE、BATCH_TO_SPACE_ND

**控制流：**

- IF、WHILE（在功能级别 3 中新增）

### 51.5.19 模块交付与更新

NNAPI 作为 NeuralNetworks Mainline 模块（`com.android.neuralnetworks`）的一部分交付，这允许：

- 无需完整系统更新即可进行安全补丁
- 为现有设备提供新的操作支持
- 独立于 OEM 更新周期的错误修复
- 跨设备的一致行为

该模块构建自：
```
packages/modules/NeuralNetworks/apex/
```

---
## 51.6 设备端个性化（OnDevicePersonalization）与联合学习（Federated Learning）

设备端个性化（OnDevicePersonalization，ODP）Mainline 模块提供了隐私保护机器学习的基础设施，能够将原始数据保留在设备上，同时生成有用的聚合模型。

> **Android 17 状态：弃用。** ODP 公开 API 接口现在已通过新的 `odp_depreciation_enabled` 标志（`packages/modules/OnDevicePersonalization/flags/ondevicepersonalization_flags.aconfig:78`）标记为 `@Deprecated`。以下模块和架构仍然随系统发布，但新代码不应再针对 ODP 接口；平台目前投入的代理/设备端推理方向是设备端智能（OnDeviceIntelligence）与内容安全（ContentSafety）系列（51.4、51.15）。以下内容记录的是当前机制的现状，并已考虑到该弃用状态。

**源码树：**

```
packages/modules/OnDevicePersonalization/     (642 files)
    framework/                                -- Public API
    federatedcompute/                         -- Federated learning engine
        src/com/android/federatedcompute/services/
            training/
                IsolatedTrainingService.java  -- Isolated TFLite runtime
                IsolatedTrainingServiceImpl.java
            examplestore/                     -- Training data management
            scheduling/                       -- Job scheduling
            common/                           -- Shared utilities
    systemservice/                            -- System service
    pluginlib/                                -- Plugin interface for OEMs
    samples/                                  -- Sample implementations
```

### 51.6.1 架构

```mermaid
graph TB
    subgraph "App Process"
        APP_DATA[App Data]
        ODP_CLIENT[ODP Client API]
    end

    subgraph "ODP Module Process"
        ODP_SVC["OnDevicePersonalization<br/>Service"]
        FC_SCHED["Federated Compute<br/>Scheduler"]
        EXAMPLE_STORE[Example Store]
    end

    subgraph "Isolated Process"
        ITS[IsolatedTrainingService]
        TFLITE[TFLite Runtime]
    end

    subgraph "Remote Server"
        FC_SERVER["Federated Compute<br/>Server"]
    end

    APP_DATA --> ODP_CLIENT
    ODP_CLIENT --> ODP_SVC
    ODP_SVC --> FC_SCHED
    FC_SCHED --> EXAMPLE_STORE
    EXAMPLE_STORE --> ITS
    ITS --> TFLITE
    FC_SCHED -- "aggregated updates<br/>(differential privacy)" --> FC_SERVER
    FC_SERVER -- "global model<br/>updates" --> FC_SCHED
```

### 51.6.2 联合学习概念

联合学习在多个设备上训练共享模型，而无需集中训练数据：

```mermaid
sequenceDiagram
    participant Server as Federated Compute Server
    participant Device1 as Device A
    participant Device2 as Device B
    participant Device3 as Device C

    Server->>Device1: Send global model v1
    Server->>Device2: Send global model v1
    Server->>Device3: Send global model v1

    Device1->>Device1: Train on local data
    Device2->>Device2: Train on local data
    Device3->>Device3: Train on local data

    Device1->>Server: Send gradient update (+ noise)
    Device2->>Server: Send gradient update (+ noise)
    Device3->>Server: Send gradient update (+ noise)

    Server->>Server: Aggregate updates, Apply differential privacy
    Server->>Device1: Send global model v2
```

### 51.6.3 隔离训练服务（IsolatedTrainingService）

实际的 TFLite 训练在隔离进程中运行：

```java
// packages/modules/OnDevicePersonalization/federatedcompute/
//   src/.../training/IsolatedTrainingService.java

public class IsolatedTrainingService extends Service {
    private IIsolatedTrainingService.Stub mBinder;

    @Override
    public void onCreate() {
        mBinder = new IsolatedTrainingServiceImpl(this);
    }

    @Override
    public IBinder onBind(Intent intent) {
        return mBinder;
    }
}
```

`IsolatedTrainingServiceImpl` 加载 TFLite 运行时并执行训练轮次。训练数据通过 `ExampleStore` 抽象提供，该抽象遍历设备本地的示例，而不会将原始数据暴露给网络连接的调度进程。

### 51.6.4 示例存储（Example Store）

示例存储向隔离进程提供训练数据：

```
federatedcompute/src/.../examplestore/
    ExampleIterator.java              -- Iterator interface
    FederatedExampleIterator.java     -- Federated compute iterator
    ExampleConsumptionRecorder.java   -- Tracks data usage
    ExampleStoreServiceProvider.java  -- Service binding
```

### 51.6.5 调度与条件

联合计算任务通过 Android 的 `JobScheduler` 调度，并附加保护用户体验的条件：

```
federatedcompute/src/.../scheduling/
    FederatedComputeJobManager.java
```

仅当设备满足以下条件时才运行训练：

- 正在充电（或电量高于阈值）
- 连接非计费网络（Wi-Fi）
- 处于空闲状态

这些条件由 `common/` 包中的 `BatteryInfo` 和 `NetworkStats` 跟踪。

### 51.6.6 隐私保护

联合计算协议应用了多个隐私层：

1. **隔离进程**：训练数据永远不会离开隔离进程
2. **安全聚合**：单个更新在发送前会被加密
3. **差分隐私**：在梯度更新中添加噪声
4. **最小群体规模**：仅接受来自超过阈值的群体的更新，防止单设备指纹识别

### 51.6.7 联合计算模块结构

```
packages/modules/OnDevicePersonalization/federatedcompute/
    src/com/android/federatedcompute/services/
        training/
            IsolatedTrainingService.java          -- Isolated service entry
            IsolatedTrainingServiceImpl.java      -- Training logic
        examplestore/
            ExampleIterator.java                  -- Training data iterator
            FederatedExampleIterator.java         -- Federated-specific iterator
            ExampleConsumptionRecorder.java       -- Usage tracking
            ExampleStoreServiceProvider.java      -- Service binding
        scheduling/
            FederatedComputeJobManager.java       -- Job scheduling
        common/
            Flags.java                            -- Feature flags
            PhFlags.java                          -- Phone-home flags
            Constants.java                        -- Shared constants
            FederatedComputeExecutors.java        -- Thread pools
            BatteryInfo.java                      -- Battery state
            NetworkStats.java                     -- Network conditions
            TrainingEventLogger.java              -- Metrics
            TrainingResult.java                   -- Training outcome
```

### 51.6.8 训练协议

联合训练协议在每个设备上遵循以下步骤：

```mermaid
graph TB
    A["Scheduler triggers<br/>training job"] --> B{Check conditions}
    B -->|Charging + WiFi + Idle| C["Download global model<br/>from server"]
    B -->|Conditions not met| Z[Skip this round]
    C --> D["Load model in<br/>IsolatedTrainingService"]
    D --> E["Iterate over<br/>local examples"]
    E --> F["Compute local<br/>gradient update"]
    F --> G["Clip gradient<br/>to bounded norm"]
    G --> H["Add calibrated<br/>noise"]
    H --> I["Encrypt with<br/>secure aggregation key"]
    I --> J["Upload encrypted<br/>update to server"]
    J --> K["Server aggregates<br/>once cohort is complete"]
    K --> L["New global model<br/>available"]
```

### 51.6.9 示例存储架构

示例存储为训练数据提供了清晰的抽象：

```mermaid
graph TB
    subgraph "App Process"
        APP_DATA[App-Specific Data]
    end

    subgraph "ODP Module"
        ESP[ExampleStoreServiceProvider]
        EI[ExampleIterator]
    end

    subgraph "Isolated Training Process"
        FEI[FederatedExampleIterator]
        TF[TFLite Training]
    end

    APP_DATA --> ESP
    ESP --> EI
    EI --> FEI
    FEI --> TF
```

`ExampleConsumptionRecorder` 跟踪哪些训练示例已被使用，防止频繁可用的数据被过度表示。

### 51.6.10 插件架构

OEM 厂商可以通过插件库扩展 ODP：

```
packages/modules/OnDevicePersonalization/pluginlib/
```

插件允许 OEM 厂商：

- 提供自定义的示例存储
- 实现设备特定的训练优化
- 添加自定义指标收集
- 定义自定义调度策略

---
## 51.7 内容捕获与智能（Content Capture and Intelligence）

三个框架服务协同工作，以捕获用户界面状态、对文本实体进行分类并预测应用使用情况。这些服务构成了"被动智能（passive intelligence）"层，为 Smart Linkify、Smart Copy 和应用使用预测等功能提供支持。

### 51.7.1 ContentCaptureManager

内容捕获子系统在用户与应用交互时，静默捕获活动的结构与内容：

```java
// frameworks/base/core/java/android/view/contentcapture/ContentCaptureManager.java

@SystemService(Context.CONTENT_CAPTURE_MANAGER_SERVICE)
public final class ContentCaptureManager {
```

**源码：**
`frameworks/base/core/java/android/view/contentcapture/ContentCaptureManager.java`
（1221 行）

来自 Javadoc：

> 内容捕获（Content capture）提供对应用活动、显示和事件的实时连续捕获，并将其提供给由 Android 系统提供的智能服务（intelligence service）。该智能服务随后利用这些信息来协调并加速用户在不同应用间的旅程。

**设计原则：**

| 关注点 | 机制 |
|---------|-----------|
| **隐私** | 智能服务是受信任的系统组件；用户无法更改；数据仅用于设备端机器学习；通过进程隔离和CDD（Compatibility Definition Document，兼容性定义文档）强制执行 |
| **性能** | 仅对列入白名单的应用/活动启用；事件被缓冲并批量发送 |

### 51.7.2 ContentCaptureService

服务端接收捕获的内容：

```
frameworks/base/core/java/android/service/contentcapture/
    ContentCaptureService.java           -- Abstract service base
    ContentCaptureServiceInfo.java       -- Service metadata
    IContentCaptureService.aidl          -- Binder interface
    ActivityEvent.java                   -- Activity lifecycle events
    FlushMetrics.java                    -- Batching metrics
    DataShareCallback.java               -- Data export
```

```mermaid
sequenceDiagram
    participant Activity
    participant CCSession as ContentCaptureSession
    participant CCM as ContentCaptureManager
    participant CCMS as ContentCaptureManagerService
    participant CCS as ContentCaptureService (OEM implementation)

    Activity->>CCSession: onStart/onResume
    CCSession->>CCSession: Capture view structure
    CCSession->>CCM: Buffer events
    CCM->>CCMS: Flush batch
    CCMS->>CCS: onContentCaptureEvents(sessionId, events)
    CCS->>CCS: ML analysis (entity detection, context building)
```

### 51.7.3 TextClassifierService

`TextClassifierService` 提供文本的实体分类：

```
frameworks/base/core/java/android/service/textclassifier/
    TextClassifierService.java          (513 lines)
```

能力：

| API | 功能 |
|-----|----------|
| `onSuggestSelection()` | 扩展文本选择以覆盖完整实体 |
| `onClassifyText()` | 对选中的文本进行分类（电话、邮箱、地址等） |
| `onGenerateLinks()` | 为文本中的实体生成可点击链接 |
| `onDetectLanguage()` | 检测一段文本的语言 |
| `onSuggestConversationActions()` | 为对话消息建议操作 |

```mermaid
graph LR
    A[User selects text] --> B[TextClassifierManager]
    B --> C[TextClassifierService]
    C --> D{Entity Type}
    D -->|Phone| E[Dial action]
    D -->|Address| F[Map action]
    D -->|Email| G[Compose action]
    D -->|URL| H[Browse action]
    D -->|DateTime| I[Calendar action]
```

### 51.7.4 AppPredictionManager

应用预测服务预测用户接下来会使用哪些应用：

```java
// frameworks/base/core/java/android/app/prediction/AppPredictionManager.java

@SystemApi
public final class AppPredictionManager {
    public AppPredictor createAppPredictionSession(
            @NonNull AppPredictionContext predictionContext) {
        return new AppPredictor(mContext, predictionContext);
    }
}
```

`AppPredictor` 基于上下文（时间、位置、近期使用模式）提供排名列表。启动器（Launcher）利用这些信息来排序应用抽屉并填充建议。

### 51.7.5 TextClassifierService 清单与接口

```java
// frameworks/base/core/java/android/service/textclassifier/TextClassifierService.java

@SystemApi
public abstract class TextClassifierService extends Service {
    public static final String SERVICE_INTERFACE =
            "android.service.textclassifier.TextClassifierService";
```

清单注册：

```xml
<service android:name=".YourTextClassifierService"
         android:permission="android.permission.BIND_TEXTCLASSIFIER_SERVICE">
    <intent-filter>
        <action android:name="android.service.textclassifier.TextClassifierService" />
    </intent-filter>
</service>
```

系统的默认实现通过 `config_defaultTextClassifierPackage` 配置。如果未设置，则会在调用应用的进程中运行本地的 `TextClassifierImpl`。

### 51.7.6 文本分类流程

```mermaid
sequenceDiagram
    participant App
    participant TCManager as TextClassificationManager
    participant TCMS as TextClassificationManagerService
    participant TCSvc as TextClassifierService

    App->>TCManager: classifyText(text, options)
    TCManager->>TCMS: Binder IPC
    TCMS->>TCSvc: onClassifyText(sessionId, request, callback)
    TCSvc->>TCSvc: Run ML model (entity recognition)
    TCSvc-->>TCMS: TextClassification result
    TCMS-->>TCManager: TextClassification result
    TCManager-->>App: TextClassification (entities, actions, confidence)
```

`TextClassification` 结果包含：

- 实体类型（电话、邮箱、地址、URL、日期时间、航班号）
- 置信度分数
- 为每个实体建议的 `RemoteAction` 对象
- 语言检测结果

### 51.7.7 内容捕获事件批处理

内容捕获系统通过事件批处理优化性能：

```mermaid
graph LR
    A["View Change<br/>Event"] --> B["Buffer<br/>(per session)"]
    C["View Change<br/>Event"] --> B
    D["View Change<br/>Event"] --> B
    B -->|"Buffer full<br/>or timeout"| E["Flush"]
    E --> F["ContentCaptureManagerService"]
    F --> G["ContentCaptureService"]
```

事件在每个 `ContentCaptureSession` 中缓冲，并在以下情况下刷新：

- 缓冲区达到容量
- 超时时间到期
- 会话结束
- 活动暂停或停止

`FlushMetrics` 提供有关批处理的统计信息：

```
frameworks/base/core/java/android/service/contentcapture/FlushMetrics.java
```

### 51.7.8 内容捕获与数据共享

`DataShareCallback` 和 `DataShareReadAdapter` 支持在保护隐私的同时，与外部分析工具共享捕获的内容：

```
frameworks/base/core/java/android/service/contentcapture/
    DataShareCallback.java
    DataShareReadAdapter.java
    IDataShareCallback.aidl
    IDataShareReadAdapter.aidl
```

数据共享使用文件描述符和基于管道的传输，以避免通过共享内存复制敏感内容。

### 51.7.9 内容保护

一个独立的 `IContentProtectionService` 接口支持内容保护用例（检测并脱敏敏感内容）：

```
frameworks/base/core/java/android/service/contentcapture/
    IContentProtectionService.aidl
    IContentProtectionAllowlistCallback.aidl
```

### 51.7.10 智能管道

这三个服务形成了一个连贯的管道：

```mermaid
graph TB
    subgraph "Capture Layer"
        CC[ContentCaptureService]
    end

    subgraph "Understanding Layer"
        TC[TextClassifierService]
        NER[Named Entity Recognition]
    end

    subgraph "Prediction Layer"
        AP[AppPredictionService]
        RANKING[Usage Ranking Model]
    end

    subgraph "Consumer Layer"
        LAUNCHER[Launcher]
        AUTOFILL[Autofill]
        SHARE[Share Sheet]
        SMARTLINK[Smart Linkify]
    end

    CC --> TC
    CC --> AP
    TC --> NER
    AP --> RANKING
    NER --> SMARTLINK
    NER --> AUTOFILL
    RANKING --> LAUNCHER
    RANKING --> SHARE
```

### 51.7.11 AppPredictionContext

`AppPredictionContext` 配置需要哪种类型的预测：

```java
// frameworks/base/core/java/android/app/prediction/AppPredictionManager.java

@SystemApi
public final class AppPredictionManager {
    @NonNull
    public AppPredictor createAppPredictionSession(
            @NonNull AppPredictionContext predictionContext) {
        return new AppPredictor(mContext, predictionContext);
    }
}
```

预测上下文指定：

- **UI 表面**：预测结果显示的位置（启动器、分享面板）
- **预测数量**：返回的预测数量
- **包名**：请求预测的应用
- **附加参数**：额外的上下文特定参数

### 51.7.12 智能服务的隐私架构

所有三个服务共享一个通用的隐私模型：

```mermaid
graph TB
    subgraph "Privacy Guarantees"
        A["Trusted System Component<br/>(cannot be changed by user)"]
        B["Process Isolation<br/>(separate process)"]
        C["CDD Requirements<br/>(OEM attestation)"]
        D["On-Device Only<br/>(no cloud upload)"]
        E["User Control<br/>(global disable via Settings)"]
    end

    A --> F["Intelligence Service"]
    B --> F
    C --> F
    D --> F
    E --> F
```

CDD（Compatibility Definition Document，兼容性定义文档）要求：

- 智能服务不能将捕获的数据传输到设备之外
- 服务必须尊重用户的隐私设置
- 服务必须由设备制造商声明
- 第三方应用不能替换智能服务

---
## 51.8 AppSearch

AppSearch 是 AOSP 的设备端全文检索引擎，以 Mainline 模块形式交付。它支撑 AppFunctions 发现机制，并为任何应用提供结构化数据索引。

**源码目录：**

```
packages/modules/AppSearch/
    framework/java/android/app/appsearch/
        AppSearchManager.java                -- System service entry point
        AppSearchSession.java                -- Per-database session
        GenericDocument.java                 -- Base document type
        SearchSpec.java                      -- Query specification
        SetSchemaRequest.java                -- Schema definition
        ...
    service/java/com/android/server/appsearch/
        AppSearchManagerService.java         -- System server
        external/localstorage/
            AppSearchImpl.java               -- Local storage engine
```

### 51.8.1 架构

```mermaid
graph TB
    subgraph "App Process"
        APP[Application]
        ASM[AppSearchManager]
        SESS[AppSearchSession]
    end

    subgraph "AppSearch Module"
        ASMS[AppSearchManagerService]
        IMPL["AppSearchImpl<br/>IcingSearchEngine"]
        INDEX[Full-Text Index]
        SCHEMA[Schema Store]
    end

    APP --> ASM
    ASM -- "Binder IPC" --> ASMS
    ASM --> SESS
    SESS -- "CRUD operations" --> ASMS
    ASMS --> IMPL
    IMPL --> INDEX
    IMPL --> SCHEMA
```

### 51.8.2 核心概念

摘自 `AppSearchManager` Javadoc：

```java
// packages/modules/AppSearch/framework/java/android/app/appsearch/AppSearchManager.java

// AppSearch is an offline, on-device search library for managing structured
// data featuring:
// - APIs to index and retrieve data via full-text search
// - An API for applications to explicitly grant read-access permission of
//   their data to other applications
// - An API for applications to opt into or out of having their data displayed
//   on System UI surfaces
```

**关键抽象概念：**

| 概念 | 描述 |
|---------|-------------|
| **数据库（Database）** | 按应用隔离的搜索命名空间，通过 `SearchContext` 创建 |
| **模式（Schema）** | 定义文档类型及其属性（类似 SQL DDL） |
| **通用文档（GenericDocument）** | 包含命名空间、ID、属性和评分的文档实例 |
| **搜索规范（SearchSpec）** | 查询参数：文本查询、过滤器、排序策略 |
| **可见性（Visibility）** | 用于跨应用搜索的按模式访问控制 |

### 51.8.3 模式定义

```java
AppSearchSchema emailSchemaType = new AppSearchSchema.Builder("Email")
    .addProperty(new StringPropertyConfig.Builder("subject")
       .setCardinality(PropertyConfig.CARDINALITY_OPTIONAL)
       .setIndexingType(PropertyConfig.INDEXING_TYPE_PREFIXES)
       .setTokenizerType(PropertyConfig.TOKENIZER_TYPE_PLAIN)
   .build()
).build();
```

### 51.8.4 文档索引

```java
GenericDocument email = new GenericDocument.Builder<>(NAMESPACE, ID, "Email")
    .setPropertyString("subject", EMAIL_SUBJECT)
    .setScore(EMAIL_SCORE)
    .build();

PutDocumentsRequest request = new PutDocumentsRequest.Builder()
    .addGenericDocuments(email)
    .build();
session.put(request, executor, callback);
```

### 51.8.5 搜索

```java
SearchSpec spec = new SearchSpec.Builder()
    .addFilterSchemas("Email")
    .setRankingStrategy(SearchSpec.RANKING_STRATEGY_RELEVANCE_SCORE)
    .build();

SearchResults results = session.search("important meeting", spec);
```

### 51.8.6 IcingSearchEngine

底层上，AppSearch 由 IcingSearchEngine 提供支持，这是一个 C++ 库，提供：

- 带有 BM25F 评分的全文索引
- 前缀匹配
- 基于命名空间的隔离
- 整数级和文档级索引
- 支持布尔运算符的查询语法

### 51.8.7 可见性与访问控制

AppSearch 在模式层面强制可见性：

```java
SetSchemaRequest.Builder builder = new SetSchemaRequest.Builder();
builder.addSchemas(emailSchemaType);
builder.setSchemaTypeVisibilityForPackage(
        "Email",
        /* visible= */ true,
        new PackageIdentifier("com.example.reader", sigDigest));
builder.setSchemaTypeDisplayedBySystem("Email", /* displayed= */ true);
```

三种可见性级别：

- **包可见性（Package visibility）**：特定包可以读取某类型的文档
- **系统可见性（System visibility）**：系统指定的查询者可以访问以用于系统 UI
- **仅自身（Self-only）**：默认情况，只有索引应用可以查询

### 51.8.8 全局搜索

持有 `READ_GLOBAL_APP_SEARCH_DATA` 权限的应用（通常是系统应用）可以搜索所有包可见的数据：

```mermaid
graph TB
    subgraph "App A Database"
        A_EMAILS[Email documents]
        A_CONTACTS[Contact documents]
    end

    subgraph "App B Database"
        B_NOTES[Note documents]
        B_TASKS[Task documents]
    end

    subgraph "AppSearch Service"
        INDEX["Unified Index<br/>(IcingSearchEngine)"]
        VIS[Visibility Filter]
    end

    subgraph "System App"
        QUERIER["Global Search<br/>Querier"]
    end

    A_EMAILS --> INDEX
    A_CONTACTS --> INDEX
    B_NOTES --> INDEX
    B_TASKS --> INDEX
    QUERIER --> VIS
    VIS --> INDEX
```

### 51.8.9 AppSearch 与 AppFunctions 集成

当 AppFunctions 索引函数元数据时，会在 AppSearch 中创建类型为 `AppFunctionStaticMetadata` 的文档。代理通过以下步骤发现函数：

1. 打开全局搜索会话
2. 查询 `AppFunctionStaticMetadata` 文档
3. 提取 `functionIdentifier` 和模式信息
4. 使用这些信息构造 `ExecuteAppFunctionRequest`

```mermaid
sequenceDiagram
    participant Agent as AI Agent
    participant AS as AppSearch
    participant AFM as AppFunctionManager

    Agent->>AS: search("CreateNote", AppFunctionStaticMetadata)
    AS-->>Agent: doc with functionId and schema
    Agent->>AFM: executeAppFunction(targetPkg, functionId)
    AFM-->>Agent: ExecuteAppFunctionResponse
```

### 51.8.10 AppSearch 查询语法

AppSearch 支持丰富的查询语言：

| 特性 | 示例 | 描述 |
|---------|---------|-------------|
| 全文 | `"important meeting"` | 匹配包含这些术语的文档 |
| 布尔 AND | `term1 AND term2` | 两个术语必须匹配 |
| 布尔 OR | `term1 OR term2` | 任一术语匹配 |
| 否定 | `NOT term` | 排除包含该术语的文档 |
| 前缀 | `meet*` | 前缀匹配 |
| 属性限定 | `subject:meeting` | 在特定属性中匹配 |
| 语义搜索 | `semanticSearch(...)` | 向量相似度搜索 |

查询的抽象语法树（AST）由节点类表示：

```
packages/modules/AppSearch/framework/java/external/android/app/appsearch/ast/
    FunctionNode.java
    NegationNode.java
    query/SearchNode.java
    query/SemanticSearchNode.java
    query/HasPropertyNode.java
    operators/ComparatorNode.java
    operators/PropertyRestrictNode.java
```

### 51.8.11 GenericDocument 深入解析

`GenericDocument` 是 AppSearch 与 AppFunctions 之间共享的基础数据类型：

```java
// packages/modules/AppSearch/framework/java/external/android/app/appsearch/GenericDocument.java

GenericDocument doc = new GenericDocument.Builder<>(namespace, id, schemaType)
    .setPropertyString("name", "John")
    .setPropertyLong("age", 30)
    .setPropertyDouble("score", 0.95)
    .setPropertyBoolean("active", true)
    .setPropertyBytes("avatar", imageBytes)
    .setPropertyDocument("address", addressDoc)
    .setScore(100)
    .setTtlMillis(TimeUnit.DAYS.toMillis(30))
    .setCreationTimestampMillis(System.currentTimeMillis())
    .build();
```

属性支持多种基数：

- `CARDINALITY_REQUIRED` —— 恰好一个值
- `CARDINALITY_OPTIONAL` —— 零或一个值
- `CARDINALITY_REPEATED` —— 零或多个值

### 51.8.12 AppSearchImpl 与 IcingSearchEngine

`AppSearchImpl` 类包装了原生 IcingSearchEngine：

```
packages/modules/AppSearch/service/java/com/android/server/appsearch/
    external/localstorage/AppSearchImpl.java
```

IcingSearchEngine 提供：

- 用于相关性排名的 BM25F 评分
- 用于快速全文搜索的倒排索引
- 用于属性检索的正向索引
- 基于命名空间的隔离
- 基于 TTL 的自动文档过期
- 模式迁移支持

### 51.8.13 观察者 API

应用可以注册观察者以接收变更通知：

```java
// AppSearchManager observer
appSearchManager.registerObserverCallback(
        "com.example.app",
        new ObserverSpec.Builder().addFilterSchemas("Email").build(),
        executor,
        new ObserverCallback() {
            @Override
            public void onSchemaChanged(SchemaChangeInfo info) { ... }
            @Override
            public void onDocumentChanged(DocumentChangeInfo info) { ... }
        });
```

这就是 AppFunctions 系统监控元数据变化的方式——服务在 AppSearch 中注册一个观察者，并对 `AppFunctionStaticMetadata` 文档的变更作出响应。

### 51.8.14 IcingSearchEngine 内部机制

`AppSearchImpl` 通过 JNI 边界包装原生 IcingSearchEngine。该引擎提供了一个完整的搜索栈，用 C++ 实现：

```java
// packages/modules/AppSearch/service/java/com/android/server/appsearch/
//   external/localstorage/AppSearchImpl.java
@WorkerThread
public final class AppSearchImpl implements Closeable {
    @GuardedBy("mReadWriteLock")
    IcingSearchEngineInterface mIcingSearchEngineLocked;

    // Thread safety: ReadWriteLock separating query (READ) from mutation (WRITE)
    private final ReadWriteLock mReadWriteLock = new ReentrantReadWriteLock();

    // Caches for performance
    private final SchemaCache mSchemaCacheLocked = new SchemaCache();
    private final NamespaceCache mNamespaceCacheLocked = new NamespaceCache();
    private volatile DocumentLimiter mDocumentLimiterLocked;
}
```

**基于前缀的隔离：**

`AppSearchImpl` 通过在单个 IcingSearchEngine 实例内为所有模式类型、命名空间和文档 ID 添加前缀，实现了按包、按数据库的隔离：

```mermaid
graph TB
    subgraph "App A, Database 'mail'"
        A_TYPE["Schema: Email"]
        A_NS["Namespace: inbox"]
        A_DOC["Doc ID: msg123"]
    end

    subgraph "IcingSearchEngine (physical storage)"
        I_TYPE["Schema: com.app.a$mail/Email"]
        I_NS["Namespace: com.app.a$mail/inbox"]
        I_DOC["Doc ID: com.app.a$mail/inbox#msg123"]
    end

    subgraph "App B, Database 'notes'"
        B_TYPE["Schema: Note"]
        B_NS["Namespace: personal"]
        B_DOC["Doc ID: note456"]
    end

    subgraph "IcingSearchEngine (same instance)"
        J_TYPE["Schema: com.app.b$notes/Note"]
        J_NS["Namespace: com.app.b$notes/personal"]
        J_DOC["Doc ID: com.app.b$notes/personal#note456"]
    end

    A_TYPE -->|"addPrefix()"| I_TYPE
    A_NS -->|"addPrefix()"| I_NS
    A_DOC -->|"addPrefix()"| I_DOC
    B_TYPE -->|"addPrefix()"| J_TYPE
    B_NS -->|"addPrefix()"| J_NS
    B_DOC -->|"addPrefix()"| J_DOC
```

在检索结果时，`removePrefix()` 和 `removePrefixesFromDocument()` 会去除前缀，因此调用者永远不会看到内部命名。

**转换器层：**

一组转换器类在 Java AppSearch API 类型和 Icing protobuf 类型之间进行转换：

| 转换器 | 方向 |
|---|---|
| `GenericDocumentToProtoConverter` | `GenericDocument` <-> `DocumentProto` |
| `SchemaToProtoConverter` | `AppSearchSchema` <-> `SchemaTypeConfigProto` |
| `SearchSpecToProtoConverter` | `SearchSpec` <-> `SearchSpecProto` + `ScoringSpecProto` + `ResultSpecProto` |
| `SearchResultToProtoConverter` | `SearchResultProto` -> `SearchResult` |
| `SetSchemaResponseToProtoConverter` | `SetSchemaResultProto` -> `SetSchemaResponse` |
| `BlobHandleToProtoConverter` | `AppSearchBlobHandle` <-> `BlobProto` |

**评分与排序：**

IcingSearchEngine 支持多种排序策略：

| 策略 | 描述 |
|---|---|
| `RANKING_STRATEGY_RELEVANCE_SCORE` | BM25F 文本相关性 |
| `RANKING_STRATEGY_CREATION_TIMESTAMP` | 最新优先 |
| `RANKING_STRATEGY_DOCUMENT_SCORE` | 应用提供的评分 |
| `RANKING_STRATEGY_USAGE_COUNT` | 使用报告次数 |
| `RANKING_STRATEGY_USAGE_LAST_USED_TIMESTAMP` | 最近使用 |
| `RANKING_STRATEGY_JOIN_AGGREGATE_SCORE` | 来自连接文档的评分 |

BM25F（带字段权重的最佳匹配 25）是默认的相关性算法。它考虑词频、逆文档频率和文档长度归一化，并在索引属性上应用可配置的字段权重。

**优化：**

`AppSearchImpl` 会定期优化 Icing 索引：

```java
@VisibleForTesting static final int CHECK_OPTIMIZE_INTERVAL = 100;
// After every 100 mutations, check GetOptimizeInfoResult
// If significant space can be reclaimed, run optimize()
```

优化会压缩索引，删除已标记为删除的文档并重建内部数据结构。

### 51.8.15 模式管理深入解析

模式管理是一个关键问题，因为模式变更可能破坏现有文档。`AppSearchImpl.setSchema()` 处理迁移：

```mermaid
sequenceDiagram
    participant App
    participant ASMS as AppSearchManagerService
    participant Impl as AppSearchImpl
    participant Icing as IcingSearchEngine

    App->>ASMS: setSchema(SetSchemaRequest)
    ASMS->>Impl: setSchema(prefix, schemas, visibilityConfigs)
    Impl->>Impl: Add prefix to all schema types
    Impl->>Icing: setSchema(SchemaProto, forceOverride?)

    alt Compatible change (add optional property)
        Icing-->>Impl: SUCCESS
        Impl->>Impl: Update SchemaCache
    else Incompatible change (remove required property)
        Icing-->>Impl: SetSchemaResult with incompatibleTypes
        Impl-->>App: SetSchemaResponse with migrationTypes
        Note over App: App provides Migrator to transform docs
    end
```

不兼容的模式变更包括：

- 删除属性
- 将基数从 OPTIONAL 更改为 REQUIRED
- 更改属性数据类型
- 更改现有属性的索引类型

对于每种不兼容类型，应用可以提供 `Migrator`，将文档从旧模式转换为新模式。

### 51.8.16 可见性存储架构

`VisibilityStore` 管理 `AppSearchImpl` 内的按模式访问控制：

```
packages/modules/AppSearch/service/java/com/android/server/appsearch/
  external/localstorage/visibilitystore/
    VisibilityStore.java                  -- Stores visibility configs
    VisibilityChecker.java                -- Interface for permission checks
    VisibilityUtil.java                   -- Resolution logic
    CallerAccess.java                     -- Encapsulates caller identity
    VisibilityToDocumentConverter.java    -- Persists configs as documents
    VisibilityStoreMigrationHelperFromV0.java  -- V0 -> V1 migration
    VisibilityStoreMigrationHelperFromV1.java  -- V1 -> V2 migration
```

可见性本身以 AppSearch 文档的形式存储，使用特殊的内部数据库。当执行全局搜索查询时，`VisibilityUtil` 通过检查以下内容来过滤结果：

1. **包可见性** —— 查询包是否在模式允许的包列表中，并通过签名摘要验证？
2. **系统可见性** —— 查询者是否持有系统 UI 访问所需角色/权限？
3. **自身访问** —— 查询者是否与索引该模式的包相同？

```mermaid
graph TB
    Q["Global Search Query"]
    Q --> VU["VisibilityUtil.isSchemaSearchableByCaller()"]

    VU --> C1{"Same package?"}
    C1 -->|"Yes"| ALLOW["Allow"]
    C1 -->|"No"| C2{"Package in<br/>visibility list?"}
    C2 -->|"Yes, signature matches"| ALLOW
    C2 -->|"No"| C3{"System querier<br/>with permission?"}
    C3 -->|"Yes"| C4{"Schema displayed<br/>by system?"}
    C4 -->|"Yes"| ALLOW
    C4 -->|"No"| DENY["Deny"]
    C3 -->|"No"| DENY
```

### 51.8.17 二进制大对象存储

AppSearch 支持通过 `AppSearchBlobHandle` 存储二进制大对象（BLOB）：

```java
// AppSearchImpl wraps IcingSearchEngine's blob support:
// - BlobProto for storage
// - BlobHandleToProtoConverter for conversion
// - NamespaceBlobStorageInfoProto for storage statistics
```

BLOB 存储在与索引分离的专用目录（`mBlobFilesDir`）中，使用 `ParcelFileDescriptor` 实现跨进程边界的有效传输。

### 51.8.18 线程安全与锁模型

`AppSearchImpl` 使用 `ReentrantReadWriteLock` 在维持数据一致性的同时实现高查询吞吐量：

```mermaid
graph TB
    subgraph "READ Lock (concurrent)"
        Q1["search()"]
        Q2["getDocument()"]
        Q3["getSchema()"]
        Q4["getStorageInfo()"]
        Q5["getNamespaces()"]
    end

    subgraph "WRITE Lock (exclusive)"
        W1["setSchema()"]
        W2["putDocument()"]
        W3["remove()"]
        W4["removeByQuery()"]
        W5["optimize()"]
        W6["reset()"]
        W7["close()"]
    end

    RWL["ReentrantReadWriteLock"]
    Q1 --> RWL
    Q2 --> RWL
    Q3 --> RWL
    W1 --> RWL
    W2 --> RWL
    W5 --> RWL
```

所有读操作（查询、文档检索、模式检查）在读锁下并发执行。所有写操作（模式变更、文档增删、优化）需要独占写锁。`@WorkerThread` 注解强制 AppSearch 操作不在主线程上运行。

### 51.8.19 文档生命周期与 TTL

AppSearch 中的文档具有可配置的生存时间：

```java
GenericDocument doc = new GenericDocument.Builder<>(namespace, id, schemaType)
    .setTtlMillis(TimeUnit.DAYS.toMillis(30))  // Expire after 30 days
    .setCreationTimestampMillis(System.currentTimeMillis())
    .build();
```

IcingSearchEngine 通过以下方式强制 TTL：

1. 记录 `creationTimestampMillis` + `ttlMillis` 作为过期时间
2. 在 `optimize()` 期间删除已过期的文档
3. 即使在优化之前，也会从搜索结果中排除已过期的文档

TTL 为 0 表示文档永不过期（默认值）。

### 51.8.20 连接查询

AppSearch 支持连接查询，可以结合两种模式类型的结果：

```java
JoinSpec joinSpec = new JoinSpec.Builder("referencedPropertyName")
    .setNestedSearch("childQuery", new SearchSpec.Builder().build())
    .setAggregationScoringStrategy(
        JoinSpec.AGGREGATION_SCORING_RESULT_COUNT)
    .build();

SearchSpec spec = new SearchSpec.Builder()
    .setJoinSpec(joinSpec)
    .build();
```

连接查询可实现诸如“查找附件最多的邮件”或“查找有最近消息的联系人”等模式：

```mermaid
graph LR
    subgraph "Parent Documents"
        P1["Email {id: e1}"]
        P2["Email {id: e2}"]
    end

    subgraph "Child Documents"
        C1["Attachment {emailRef: e1}"]
        C2["Attachment {emailRef: e1}"]
        C3["Attachment {emailRef: e2}"]
    end

    C1 -->|"referencedPropertyName"| P1
    C2 -->|"referencedPropertyName"| P1
    C3 -->|"referencedPropertyName"| P2

    subgraph "Join Result"
        R1["Email e1 (score: 2 attachments)"]
        R2["Email e2 (score: 1 attachment)"]
    end
```

### 51.8.21 AppSearchManagerService —— 系统服务层

`AppSearchManagerService` 是 system_server 组件，负责调解所有 AppSearch 访问：

```java
// packages/modules/AppSearch/service/java/com/android/server/appsearch/
//   AppSearchManagerService.java
```

它处理：

- **每个用户实例（Per-user instances）**：为每个用户配置文件维护单独的 `AppSearchImpl` 实例
- **权限强制（Permission enforcement）**：在委派给 `AppSearchImpl` 之前验证调用者身份和权限
- **速率限制（Rate limiting）**：对每个包实施 API 调用配额
- **统计收集（Statistics collection）**：收集 `InitializeStats`、`PutDocumentStats`、`QueryStats`、`SetSchemaStats`、`RemoveStats`、`OptimizeStats` 以进行性能监控

统计管道跟踪：

| 统计类 | 测量内容 |
|---|---|
| `InitializeStats` | 引擎初始化时间、文档数量 |
| `PutDocumentStats` | 索引延迟、文档大小 |
| `QueryStats` | 查询延迟、结果数量、排序时间 |
| `SetSchemaStats` | 模式迁移时间、不兼容变更 |
| `RemoveStats` | 删除延迟 |
| `OptimizeStats` | 优化持续时间、回收空间 |
| `PersistToDiskStats` | 刷新延迟 |

---
## 51.9 AdServices

AdServices 主核心模块作为隐私沙盒计划的一部分，提供了隐私保护广告 API。虽然主要面向广告，但其底层技术展示了关键设备端机器学习模式。

**源代码目录：**

```
packages/modules/AdServices/
    adservices/
        framework/java/android/adservices/
            topics/TopicsManager.java           -- Topics API
            customaudience/CustomAudienceManager.java -- FLEDGE/Protected Audiences
        service-core/java/com/android/adservices/service/
            topics/TopicsWorker.java            -- On-device topic classification
        service/                                -- Main service
    sdksandbox/                                 -- SDK Runtime sandbox
```

### 51.9.1 架构

```mermaid
graph TB
    subgraph "App / SDK"
        APP[App or Ad SDK]
        TM[TopicsManager]
        CAM[CustomAudienceManager]
    end

    subgraph "AdServices Module"
        TS[Topics Service]
        TW[TopicsWorker]
        CLASSIFIER[On-Device Classifier]
        PA["Protected Audiences<br/>FLEDGE"]
        MODEL["ML Model<br/>App-to-Topic mapping"]
    end

    subgraph "SDK Sandbox"
        SDK[Sandboxed SDK Runtime]
    end

    APP --> TM
    APP --> CAM
    TM -- "Binder" --> TS
    CAM -- "Binder" --> PA
    TS --> TW
    TW --> CLASSIFIER
    CLASSIFIER --> MODEL
    APP --> SDK
```

### 51.9.2 Topics API

Topics API 使用设备端机器学习分类器将应用归入兴趣类别：

```java
// packages/modules/AdServices/adservices/framework/java/
//   android/adservices/topics/TopicsManager.java

@RequiresApi(Build.VERSION_CODES.S)
public final class TopicsManager {
    @RequiresPermission(ACCESS_ADSERVICES_TOPICS)
    public void getTopics(
            @NonNull GetTopicsRequest getTopicsRequest,
            @NonNull @CallbackExecutor Executor executor,
            @NonNull OutcomeReceiver<GetTopicsResponse, Exception> callback) {
```

分类器完全在设备端运行：

1. 系统下载一个包含约 470 个主题的分类体系
2. 一个机器学习模型将应用包名映射到主题类别
3. 每个周期（约 1 周），系统记录用户的应用映射到哪些主题
4. 当 SDK 调用 `getTopics()` 时，它会收到一个添加了噪声的隐私安全主题选择

### 51.9.3 受保护受众（FLEDGE）

受保护受众在设备端运行广告竞价：

```mermaid
sequenceDiagram
    participant Buyer as Ad Buyer SDK
    participant CAM as CustomAudienceManager
    participant Service as AdServices
    participant Seller as Ad Seller

    Buyer->>CAM: joinCustomAudience(audience)
    Note over Service: Audience stored on-device

    Seller->>Service: selectAds(adSelectionConfig)
    Service->>Service: Run bidding logic (JavaScript in sandbox)
    Service->>Service: Run scoring logic
    Service-->>Seller: AdSelectionOutcome
```

### 51.9.4 SDK 沙箱

AdServices 引入了 SDK 运行时沙箱：

```
packages/modules/AdServices/sdksandbox/
    framework/    -- SDK sandbox framework
    SdkSandbox/   -- Sandbox process
    service/      -- Sandbox service
```

第三方 SDK 在权限受限的独立进程中运行，防止未经授权的数据收集。

### 51.9.5 主题分类流水线

设备端主题分类器遵循以下流水线：

```mermaid
graph TB
    A[App Usage Data] --> B["Epoch Computation<br/>Weekly"]
    B --> C{"For each app used<br/>this epoch"}
    C --> D["ML Classifier<br/>App -> Topics mapping"]
    D --> E["User Interest Topics<br/>for this epoch"]
    E --> F["Store Top Topics<br/>Last 3 epochs"]

    G["getTopics() API call"] --> H{Random selection}
    H --> I["Return 1 topic<br/>from past epoch"]
    H --> J["Return random topic<br/>(5% noise)"]
```

分类器使用一个预训练机器学习模型，将应用包名映射到一个包含约 470 个主题的固定分类体系。该模型通过 AdServices 模块下载并更新。

隐私保护机制：

- **基于周期**：主题每周计算一次，而非每次访问都计算
- **Top-K 选择**：每个周期只存储排名靠前的主题
- **随机噪声**：5% 的返回主题是随机的
- **调用方隔离**：不同 SDK 看到不同的主题选择
- **用户控制**：用户可以在设置中查看和移除主题

### 51.9.6 受保护受众（FLEDGE）深度解析

受保护受众 API 在设备端运行完整的广告竞价：

```mermaid
graph TB
    subgraph "Buyer Phase"
        B1["Custom Audience 1<br/>from Buyer A"]
        B2["Custom Audience 2<br/>from Buyer B"]
        BID1["generateBid.js<br/>Buyer A"]
        BID2["generateBid.js<br/>Buyer B"]
    end

    subgraph "Seller Phase"
        SCORE["scoreAd.js<br/>Seller"]
        REPORT["reportResult.js<br/>Reporting"]
    end

    subgraph "On-Device Auction"
        AUCTION[Ad Selection Engine]
    end

    B1 --> BID1
    B2 --> BID2
    BID1 --> AUCTION
    BID2 --> AUCTION
    AUCTION --> SCORE
    SCORE --> REPORT
    REPORT --> WINNER[Winning Ad]
```

关键组件：

- **自定义受众**：用户兴趣组，存储在设备端
- **竞价逻辑**：在沙箱环境中运行的 JavaScript 函数
- **评分逻辑**：卖家提供的 JavaScript，用于对竞价进行排名
- **报告**：隐私保护型曝光报告

所有 JavaScript 执行均发生在沙箱环境中，竞价期间无法访问网络。这防止了竞价阶段和评分阶段之间的信息泄露。

### 51.9.7 归因报告

AdServices 包含归因报告功能，可在保护隐私的同时将广告曝光与转化关联起来：

```mermaid
sequenceDiagram
    participant Publisher as Publisher App
    participant AdServices as AdServices Module
    participant Advertiser as Advertiser App

    Publisher->>AdServices: registerSource(impression)
    Note over AdServices: Store impression locally

    Advertiser->>AdServices: registerTrigger(conversion)
    Note over AdServices: Match with stored impression

    AdServices->>AdServices: Apply privacy noise
    AdServices->>AdServices: Schedule delayed report
    AdServices-->>Publisher: Aggregated report (after delay)
```

### 51.9.8 AdServices 模块结构

```
packages/modules/AdServices/
    adservices/
        framework/         -- Public APIs (Topics, FLEDGE, Attribution)
        service-core/      -- Core service logic
        service/           -- System service
        libraries/         -- Shared libraries
        clients/           -- Client libraries for callers
        flags/             -- Feature flags
    sdksandbox/
        framework/         -- SDK Runtime APIs
        SdkSandbox/        -- Sandbox implementation
        service/           -- Sandbox system service
    apex/                  -- APEX module packaging
```

---

### 51.9.9 AI 隐私保护机制对比

AOSP AI 子系统中的隐私方法对比：

```mermaid
graph TB
    subgraph "Process Isolation"
        ODI["OnDeviceIntelligence<br/>isolatedProcess=true"]
        FC["Federated Compute<br/>IsolatedTrainingService"]
        SDK["SDK Sandbox<br/>SdkSandbox"]
    end

    subgraph "Data Minimization"
        TOPICS["Topics API<br/>K-anonymity + noise"]
        FLEDGE["FLEDGE<br/>On-device auction"]
        ATTR["Attribution<br/>Aggregation + delay"]
    end

    subgraph "Access Control"
        AF["AppFunctions<br/>Allowlist + permissions"]
        CC["Computer Control<br/>User approval + target restriction"]
        CAP["Content Capture<br/>System-only + allowlist"]
    end
```

| 子系统 | 隔离 | 加密 | 噪声 | 用户同意 |
|-----------|-----------|------------|-------|-------------|
| OnDeviceIntelligence | 进程 | 不适用 | 不适用 | 权限 |
| Federated Compute | 进程 | 安全聚合 | 差分隐私 | 不适用 |
| Topics API | 不适用 | 不适用 | 5% 随机 | 设置 |
| FLEDGE | JavaScript 沙箱 | 不适用 | 不适用 | 退出机制 |
| AppFunctions | 不适用 | 不适用 | 不适用 | 权限 + 允许列表 |
| Computer Control | 虚拟显示屏 | 不适用 | 不适用 | 每会话用户批准 |
| Content Capture | 进程 | 不适用 | 不适用 | 全局开关 |

### 51.9.10 Topics API 分类流水线深度解析

Topics 分类流水线由 `EpochManager` 编排，它将周期计算作为计划任务运行。从应用使用到主题投递的完整数据流涉及多个关键类：

```
packages/modules/AdServices/adservices/service-core/java/com/android/adservices/service/topics/
  TopicsWorker.java          -- API implementation, thread-safe singleton
  EpochManager.java          -- Epoch computation orchestrator
  CacheManager.java          -- In-memory topic cache
  BlockedTopicsManager.java  -- User-blocked topics
  AppUpdateManager.java      -- App install/uninstall handling
  EncryptionManager.java     -- Topic encryption for transport
  classifier/
    Classifier.java          -- Classification interface
    ClassifierManager.java   -- Classifier selection
    OnDeviceClassifier.java  -- TFLite BERT-based classifier
    PrecomputedClassifier.java -- Lookup-table classifier
    ModelManager.java        -- ML model lifecycle
    ClassifierInputManager.java -- Input preprocessing
    Preprocessor.java        -- Text preprocessing
```

**EpochManager —— 计算引擎：**

`EpochManager` 维护一个包含每个周期计算的数据库：

```java
// packages/modules/AdServices/adservices/service-core/java/com/android/adservices/service/topics/
//   EpochManager.java
public class EpochManager {
    // Tables tracked for garbage collection:
    // - AppClassificationTopicsContract  -- app -> topics mapping per epoch
    // - TopTopicsContract                -- top topics per epoch
    // - ReturnedTopicContract            -- topics returned to callers
    // - UsageHistoryContract             -- SDK usage per epoch
    // - AppUsageHistoryContract          -- app usage per epoch
    // - TopicContributorsContract        -- which apps contributed to each topic
}
```

**周期计算流程：**

```mermaid
sequenceDiagram
    participant JM as EpochJobService
    participant EM as EpochManager
    participant CM as ClassifierManager
    participant OD as OnDeviceClassifier
    participant DB as TopicsDao

    JM->>EM: processEpoch()
    EM->>DB: getAppsUsedInEpoch(currentEpoch)
    DB-->>EM: Set<AppInfo>

    EM->>CM: classify(appPackageNames)
    CM->>OD: classify(apps)
    Note over OD: BertNLClassifier.classify()<br/>Maps package name -> topic IDs
    OD-->>CM: Map<App, List<Topic>>
    CM-->>EM: appClassificationTopics

    EM->>EM: computeTopTopics(appTopics, numTopTopics=5, numRandom=1)
    Note over EM: Count topic frequency across apps<br/>Select top-5 by frequency<br/>Add 1 random topic as noise

    EM->>DB: persistTopTopics(epoch, topTopics)
    EM->>DB: persistAppClassificationTopics(epoch, appTopics)
    EM->>DB: persistTopicContributors(epoch, contributorMap)

    EM->>EM: garbageCollectOldEpochs()
    Note over EM: Remove data older than<br/>lookBackEpochs (default: 3)
```

**双分类器策略：**

`ClassifierManager` 支持两个分类器，并根据配置选择：

```mermaid
graph TB
    CM["ClassifierManager"]

    CM -->|"Flag: ON_DEVICE"| OD["OnDeviceClassifier<br/>TFLite BERT model"]
    CM -->|"Flag: PRECOMPUTED"| PC["PrecomputedClassifier<br/>Server-side lookup table"]
    CM -->|"Flag: BOTH"| BOTH["Run both,<br/>merge results"]

    OD --> BERT["BertNLClassifier<br/>(TFLite Task Library)"]
    BERT --> MODEL["Downloaded TFLite Model"]

    PC --> TABLE["Precomputed<br/>App -> Topic Map"]
    TABLE --> ASSET["Downloaded from server"]
```

设备端分类器使用 TensorFlow Lite 的 `BertNLClassifier`：

```java
// packages/modules/AdServices/adservices/service-core/java/com/android/adservices/service/topics/
//   classifier/OnDeviceClassifier.java
public class OnDeviceClassifier implements Classifier {
    private BertNLClassifier mBertNLClassifier;  // TFLite BERT model
    private ImmutableList<Integer> mLabels;       // Topic ID label set

    // classify() preprocesses app info, runs inference,
    // maps output categories to Topic IDs
}
```

模型和标签由 `ModelManager` 管理，它从服务器下载资源并跟踪版本信息。`ClassifierInputManager` 和 `Preprocessor` 将应用元数据（包名、应用标题、描述）准备为 BERT 模型的输入文本。

**带隐私保护的主题投递：**

当 `TopicsManager.getTopics()` 被调用时：

```mermaid
sequenceDiagram
    participant SDK as Ad SDK
    participant TW as TopicsWorker
    participant CM as CacheManager
    participant BM as BlockedTopicsManager
    participant EM as EncryptionManager

    SDK->>TW: getTopics(request)
    TW->>TW: Acquire READ lock
    TW->>CM: getTopicsForCaller(sdkName, epoch-1..epoch-3)

    CM->>CM: For each past epoch:<br/>1. Get top topics<br/>2. Select topic assigned to this SDK<br/>3. Apply 5% random substitution

    CM-->>TW: List<CombinedTopic>

    TW->>BM: filterBlockedTopics(topics)
    BM-->>TW: filteredTopics

    TW->>EM: encryptTopics(filteredTopics)
    Note over EM: HpkeEncrypter encrypts<br/>each topic for transport
    EM-->>TW: List<EncryptedTopic>

    TW-->>SDK: GetTopicsResult(topics, encryptedTopics)
```

**TopicsWorker 线程安全性：**

`TopicsWorker` 使用 `ReentrantReadWriteLock` 在串行化写入的同时允许并发读取：

| 操作 | 锁 |
|---|---|
| `getTopics()` | 读取锁 |
| `processEpoch()` | 写入锁 |
| `handleAppUninstallation()` | 写入锁 |
| `loadCache()` | 写入锁 |

### 51.9.11 受保护受众竞价架构

受保护受众（FLEDGE）竞价通过一个多阶段流水线实现，该流水线在沙箱环境中执行 JavaScript：

```mermaid
graph TB
    subgraph "Phase 1: Custom Audience Management"
        JOIN["joinCustomAudience()"]
        STORE["On-Device Storage"]
        FETCH["BackgroundFetchRunner<br/>Daily update"]
    end

    subgraph "Phase 2: Auction Preparation"
        SEL["selectAds(AdSelectionConfig)"]
        BUYERS["Fetch buyer bidding signals"]
        SELLER_S["Fetch seller scoring signals"]
    end

    subgraph "Phase 3: Bidding (per buyer)"
        GEN_BID["generateBid.js<br/>JavaScript in sandbox"]
        CA_DATA["Custom Audience data"]
        BID_SIG["Buyer signals"]
    end

    subgraph "Phase 4: Scoring"
        SCORE_AD["scoreAd.js<br/>JavaScript in sandbox"]
        SELLER_SIG["Seller signals"]
    end

    subgraph "Phase 5: Reporting"
        REPORT_WIN["reportWin.js<br/>Winner notification"]
        REPORT_RES["reportResult.js<br/>Seller notification"]
    end

    JOIN --> STORE
    STORE --> FETCH
    FETCH -->|"Update bidding logic,<br/>ads, signals"| STORE

    SEL --> BUYERS
    SEL --> SELLER_S
    BUYERS --> GEN_BID
    STORE --> CA_DATA
    CA_DATA --> GEN_BID
    BID_SIG --> GEN_BID
    GEN_BID -->|"Bid + ad"| SCORE_AD
    SELLER_S --> SELLER_SIG
    SELLER_SIG --> SCORE_AD
    SCORE_AD -->|"Winning ad"| REPORT_WIN
    SCORE_AD --> REPORT_RES
```

关键服务类：

```
packages/modules/AdServices/adservices/service-core/java/com/android/adservices/service/
  customaudience/
    CustomAudienceServiceImpl.java       -- joinCustomAudience / leaveCustomAudience
    CustomAudienceImpl.java              -- Core logic
    BackgroundFetchRunner.java           -- Daily update fetch
    BackgroundFetchWorker.java           -- Work scheduling
    CustomAudienceValidator.java         -- Input validation
    CustomAudienceQuantityChecker.java   -- Per-app audience limits
    FetchCustomAudienceImpl.java         -- Server-initiated audiences
```

**自定义受众验证：**

在存储自定义受众之前，它会通过一系列验证器：

| 验证器 | 检查项 |
|---|---|
| `CustomAudienceNameValidator` | 名称长度和格式 |
| `CustomAudienceActivationTimeValidator` | 激活时间不指向遥远的未来 |
| `CustomAudienceExpirationTimeValidator` | 过期时间在允许范围内 |
| `CustomAudienceBiddingLogicUriValidator` | HTTPS URI，正确的证书颁发机构 |
| `CustomAudienceDailyUpdateUriValidator` | 用于每日刷新的 HTTPS URI |
| `CustomAudienceAdsValidator` | 广告渲染 URI 和元数据 |
| `CustomAudienceFieldSizeValidator` | 总大小在限制范围内 |
| `CustomAudienceUserBiddingSignalsValidator` | 信号数据格式 |
| `CustomAudienceQuantityChecker` | 每个应用的自定义受众数量限制 |

**后台抓取流水线：**

`BackgroundFetchRunner` 定期更新自定义受众数据：

```mermaid
sequenceDiagram
    participant BFS as BackgroundFetchJobService
    participant BFW as BackgroundFetchWorker
    participant BFR as BackgroundFetchRunner
    participant NET as Network

    BFS->>BFW: Schedule daily job
    BFW->>BFR: runBackgroundFetch()

    loop For each Custom Audience
        BFR->>NET: GET dailyUpdateUri
        NET-->>BFR: Updated bidding logic, ads, signals
        BFR->>BFR: Validate updated data
        BFR->>BFR: Store updated Custom Audience
    end

    Note over BFR: Remove expired audiences
```

### 51.9.12 SDK 沙箱架构

SDK 运行时沙箱将第三方广告 SDK 隔离在独立进程中：

```
packages/modules/AdServices/sdksandbox/
  framework/java/android/app/sdksandbox/
    SdkSandboxManager.java              -- Public API for loading SDKs
    SandboxedSdkProvider.java           -- Base class for sandboxed SDKs
    SandboxedSdkContext.java            -- Restricted Context for SDK process
    SandboxedSdk.java                   -- Handle to loaded SDK
    LoadSdkException.java               -- Error reporting
    SharedPreferencesSyncManager.java   -- App->SDK shared prefs sync
  SdkSandbox/                           -- Sandbox process implementation
  service/                              -- System service
```

**SDK 加载流程：**

```mermaid
sequenceDiagram
    participant App
    participant SSM as SdkSandboxManager
    participant SSS as SdkSandboxService
    participant SBP as SandboxProcess

    App->>SSM: loadSdk(sdkName, params)
    SSM->>SSS: loadSdk(callingPackage, sdkName, params)
    SSS->>SSS: Verify SDK is declared<br/>in app manifest
    SSS->>SBP: Start/bind sandbox process
    SBP->>SBP: Load SDK in isolated ClassLoader
    SBP->>SBP: Create SandboxedSdkContext<br/>(restricted permissions)
    SBP->>SBP: Call SandboxedSdkProvider.onLoadSdk()
    SBP-->>SSS: SandboxedSdk handle
    SSS-->>App: SandboxedSdk (via callback)

    App->>SSM: requestSurfacePackage(sdk)
    SSM->>SBP: Render UI in sandbox
    SBP-->>App: SurfacePackage for embedding
```

**SDK 沙箱限制：**

`SandboxedSdkContext` 施加了严格限制：

| 能力 | 是否允许 |
|---|---|
| 网络访问 | 受限（仅通过 AdServices API） |
| 存储访问 | 每个 SDK 独立目录 |
| 内容提供器 | 禁止 |
| 广播接收器 | 禁止 |
| 启动 Activity | 禁止（无直接 UI） |
| 共享首选项 | 从宿主应用只读同步 |
| UI 渲染 | 仅通过 SurfacePackage |

这确保了广告 SDK 无法：

- 通过侧信道泄露用户数据
- 访问宿主应用的存储或数据库
- 独立启动 Activity 或服务
- 通过系统 API 对用户进行指纹识别

### 51.9.13 AdServices 模块结构深度解析

```mermaid
graph TB
    subgraph "APEX Module (com.android.adservices)"
        subgraph "Framework Layer"
            TM_F["TopicsManager"]
            CAM_F["CustomAudienceManager"]
            ATR_F["MeasurementManager<br/>(Attribution)"]
            SSM_F["SdkSandboxManager"]
        end

        subgraph "Service Layer"
            TS_S["TopicsServiceImpl"]
            CAS_S["CustomAudienceServiceImpl"]
            ADS_S["AdSelectionServiceImpl"]
            MS_S["MeasurementServiceImpl"]
        end

        subgraph "Data Layer"
            TD["TopicsDao<br/>(SQLite)"]
            CAD["CustomAudienceDao"]
            ASD["AdSelectionDatabase"]
            MD["MeasurementDatabase"]
        end

        subgraph "ML / Classification"
            CM_C["ClassifierManager"]
            OD_C["OnDeviceClassifier<br/>(TFLite BERT)"]
            PC_C["PrecomputedClassifier"]
            MM_C["ModelManager"]
        end

        subgraph "SDK Sandbox"
            SSS["SdkSandboxServiceImpl"]
            SBP_S["SandboxProcess"]
            SSP["SandboxedSdkProvider"]
        end
    end

    TM_F --> TS_S
    CAM_F --> CAS_S
    ATR_F --> MS_S
    SSM_F --> SSS
    TS_S --> CM_C
    CM_C --> OD_C
    CM_C --> PC_C
    OD_C --> MM_C
    TS_S --> TD
    CAS_S --> CAD
    ADS_S --> ASD
    MS_S --> MD
    SSS --> SBP_S
    SBP_S --> SSP
```

**功能标志：**

AdServices 使用大量功能标志来控制发布：

```
packages/modules/AdServices/adservices/flags/  -- Feature flag definitions
```

关键标志控制：

- 分类器类型（设备端 vs 预计算 vs 两者）
- 主题传输的加密模式
- 自定义受众的后台抓取间隔
- SDK 沙箱执行模式
- 归因报告窗口参数

---
## 51.10 跨子系统架构模式

### 51.10.1 管理器-辅助接口-服务（Manager-AIDL-Service）模式

AOSP 中的每个 AI 子系统均遵循相同的三层模式：

```mermaid
graph LR
    subgraph "App Process"
        MGR["*Manager<br/>(@SystemService)"]
    end
    subgraph "system_server"
        STUB["I*Manager.Stub<br/>(AIDL impl)"]
    end
    subgraph "Remote Process"
        SVC["*Service<br/>(abstract base)"]
    end

    MGR -- "Binder IPC" --> STUB
    STUB -- "bindService" --> SVC
```

| 组件 | AppFunctions | Computer Control | ODI | NNAPI | Content Capture |
|-----------|-------------|-----------------|-----|-------|-----------------|
| 管理器（Manager） | `AppFunctionManager` | `ComputerControlExtensions` | `OnDeviceIntelligenceManager` | C API（无 Java 管理器） | `ContentCaptureManager` |
| 辅助接口（AIDL） | `IAppFunctionManager` | `IComputerControlSession` | `IOnDeviceIntelligenceManager` | 不适用（原生） | `IContentCaptureManager` |
| system_server | `AppFunctionManagerServiceImpl` | 在 VDM 服务中 | `OnDeviceIntelligenceManagerService` | `NeuralNetworksService` | `ContentCaptureManagerService` |
| 远程服务（Remote Service） | `AppFunctionService` | VDisplay 上的 Activity | `OnDeviceSandboxedInferenceService` | `IDevice`（硬件抽象层） | `ContentCaptureService` |

### 51.10.2 权限模型对比

```mermaid
graph TB
    subgraph "Runtime Permissions"
        P1["EXECUTE_APP_FUNCTIONS<br/>(AppFunctions)"]
        P2["ACCESS_COMPUTER_CONTROL<br/>(Computer Control)"]
        P3["USE_ON_DEVICE_INTELLIGENCE<br/>(ODI)"]
        P4["ACCESS_ADSERVICES_TOPICS<br/>(Topics)"]
    end

    subgraph "Binding Permissions"
        B1["BIND_APP_FUNCTION_SERVICE"]
        B2["BIND_TEXTCLASSIFIER_SERVICE"]
        B3["BIND_ONDEVICE_SANDBOXED_INFERENCE_SERVICE"]
        B4["BIND_CONTENT_CAPTURE_SERVICE"]
    end

    subgraph "Management Permissions"
        M1["MANAGE_APP_FUNCTION_ACCESS"]
    end
```

### 51.10.3 数据线格式

| 子系统 | 线格式 | 序列化 |
|-----------|------------|---------------|
| AppFunctions | `GenericDocument` (AppSearch) | Parcelable |
| Computer Control | `Image` / `VirtualTouchEvent` | 原始像素 / Parcelable |
| ODI | `Bundle` / `PersistableBundle` | Parcelable |
| NNAPI | 共享内存缓冲区 | 原生 (ashmem/ion) |
| Content Capture | `ContentCaptureEvent` | Parcelable（批量） |
| AppSearch | `GenericDocument` | Parcelable / Icing protobuf |
| Topics | `Topic` | Parcelable |

### 51.10.4 线程与执行器模式

大多数 AI 子系统将工作派发到 Binder 线程池之外：

```mermaid
graph TD
    A[Binder Thread Pool] --> B{Dispatch}
    B --> C["THREAD_POOL_EXECUTOR<br/>AppFunctions"]
    B --> D["Executors.newCachedThreadPool<br/>ODI"]
    B --> E["Background Thread<br/>Content Capture"]
    B --> F["Main Executor<br/>AppFunctionService callback"]
```

AppFunctions 使用自己的 `THREAD_POOL_EXECUTOR`：
```java
// frameworks/base/services/appfunctions/.../AppFunctionExecutors.java
static final Executor THREAD_POOL_EXECUTOR = ...;
```

ODI 针对不同目的使用多个缓存线程池：
```java
// OnDeviceIntelligenceManagerService.java
private final Executor resourceClosingExecutor = Executors.newCachedThreadPool();
private final Executor callbackExecutor = Executors.newCachedThreadPool();
private final Executor broadcastExecutor = Executors.newCachedThreadPool();
private final Executor mLifecycleExecutor = Executors.newSingleThreadExecutor(
        r -> new Thread(r, "odi-lifecycle-broadcast"));
```

### 51.10.5 取消模式

所有异步 AI API 均通过同一种机制支持取消：

```mermaid
sequenceDiagram
    participant App
    participant SystemServer
    participant RemoteService

    App->>SystemServer: request(... cancelSignal)
    SystemServer->>RemoteService: execute(... cancelTransport)
    Note over SystemServer: cancelSignal.setRemote(cancelTransport)

    App->>App: cancellationSignal.cancel()
    App->>SystemServer: ICancellationSignal.cancel()
    SystemServer->>RemoteService: CancellationSignal fires
    RemoteService->>RemoteService: Stop processing
```

`ICancellationSignal` 传输跨越 Binder 边界，从而使应用进程中的取消操作能够传播到远程服务。
## 51.11 演进与未来方向

### 51.11.1 历史时间线

```mermaid
gantt
    title AOSP AI Feature Timeline
    dateFormat  YYYY
    section Core ML
    NNAPI (8.1)                    :2017, 2026
    NpuManager (17, Chapter 53)    :2025, 2026
    section Intelligence
    TextClassifier (8.0)           :2017, 2026
    Content Capture (10)           :2019, 2026
    AppPrediction (10)             :2019, 2026
    section Privacy
    AdServices (13)                :2022, 2026
    OnDevicePersonalization (14)   :2023, 2026
    section Agents
    OnDeviceIntelligence (15)      :2024, 2026
    AppFunctions (16, matured 17)  :2024, 2026
    Computer Control (16)          :2025, 2026
```

趋势很明显：Android 正在从「被动智能（passive intelligence）」（捕获和分类）向「主动代理能力（active agent capabilities）」（执行功能、控制应用）演进。Android 17 特别深化了代理层：AppFunctions 获得了运行时注册、观察和访问管理框架，同时在 NNAPI 之外，一个专用的 NPU 访问接口（NpuManager，第 53 章）开始成形。

### 51.11.2 代理架构栈

综合来看，现代 Android 上的 AI 代理使用了多层结构：

```mermaid
graph TB
    subgraph "Agent Intelligence"
        LLM["LLM / Generative Model<br/>(running on OnDeviceIntelligence)"]
    end

    subgraph "Agent Actions"
        AF["Structured Actions<br/>(AppFunctions)"]
        CC["UI Actions<br/>(Computer Control)"]
    end

    subgraph "Agent Perception"
        AS["Function Discovery<br/>(AppSearch)"]
        CCap["Context Understanding<br/>(Content Capture)"]
        TC["Text Understanding<br/>(TextClassifier)"]
        Screenshot["Visual Understanding<br/>(Computer Control screenshots)"]
    end

    subgraph "Agent Memory"
        AH["Interaction Logging<br/>(statsd attribution)"]
        AP["Usage Patterns<br/>(AppPrediction)"]
    end

    LLM --> AF
    LLM --> CC
    AS --> LLM
    CCap --> LLM
    TC --> LLM
    Screenshot --> LLM
    AH --> LLM
    AP --> LLM
```

**AppFunctions** 是「干净路径」——当应用暴露结构化函数时，代理可以直接使用类型化参数（typed parameters）调用它们，并接收类型化响应（typed responses）。

**Computer Control** 是「通用回退方案」——当应用未暴露 AppFunctions 时，代理可以回退到 UI 自动化（UI automation），在虚拟显示屏上启动应用，并通过截图分析（screenshot analysis）引导的点击、滑动和文本注入来控制应用。

### 51.11.3 AppFunctions 与 Computer Control：何时使用

| 评判标准 | AppFunctions | Computer Control |
|-----------|-------------|-----------------|
| **需要应用配合** | 是（必须实现服务） | 否 |
| **可靠性** | 高（类型化契约） | 中（UI 可能变化） |
| **速度** | 快（直接 RPC） | 慢（截图 + 分析循环） |
| **覆盖范围** | 仅参与的应用 | 任何有启动器活动的应用 |
| **隐私** | 参数对目标应用可见 | 截图对代理可见 |
| **用户可见性** | 对用户不可见 | 可显示镜像界面 |
| **复杂度** | 低（实现一个方法） | 高（需要视觉模型） |
| **错误处理** | 类型化错误码 | 启发式（检查 UI 是否变化） |

---
## 51.12 Android 17 在应用函数（AppFunctions）中的变化

前述章节已基本将 Android 17 的变化融入主线叙述。本节集中展示框架在 17 代的成熟形态，以便明确其与最初 Android 16 Beta 的差异。以下每一条陈述均基于以下框架源码：
`frameworks/base/core/java/android/app/appfunctions/` 和
`frameworks/base/services/appfunctions/`。

### 51.12.1 运行时（动态）函数注册

在 Android 16 中，目标应用只能静态暴露函数：声明一个「AppFunctionService 组件」并附带元数据 XML。Android 17 在 `FLAG_ENABLE_DYNAMIC_APP_FUNCTIONS` 之后增加了运行时注册。应用实现 `AppFunction` 接口，并从 `Activity` 或 `Service` 中注册：

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunction.java

public interface AppFunction {
    void onExecuteAppFunction(
            @NonNull ExecuteAppFunctionRequest request,
            @NonNull CancellationSignal cancellationSignal,
            @NonNull OutcomeReceiver<ExecuteAppFunctionResponse, AppFunctionException> callback);
}
```

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunctionManager.java

AppFunctionRegistration registration =
        appFunctionManager.registerAppFunction(functionId, executor, appFunction);
// ... later, when the function should no longer be available:
registration.unregister();
```

注册的生命周期受限于注册时使用的 `Context`。仅当注册进程未被冻结且 `Context` 存活时，该函数才可执行；系统会持有 `AppFunction` 的强引用，若应用忘记调用 `unregister()`，则会记录泄漏警告。`functionIdentifier` 仍必须与应用级 `android.app.appfunctions` XML 属性中的条目匹配，并且元数据的 *作用域* 决定了函数是全局的（`SCOPE_GLOBAL`）还是绑定到特定 Activity（`SCOPE_ACTIVITY`）。Activity 作用域的函数只能从 `Activity` 上下文中注册。在服务端，运行时注册存储在 `MultiUserDynamicAppFunctionRegistry` 中，按用户键值存储；系统服务通过应用在注册时传递的 `IAppFunctionExecutor` 调用它们，而不是绑定单独的组件。

### 51.12.2 AppFunctionManager 上的发现、状态和观测

Android 17 将发现和状态查询直接迁移到 `AppFunctionManager` 上，用类型化 API 取代临时性的 AppSearch 查询（所有方法均由 `FLAG_ENABLE_DYNAMIC_APP_FUNCTIONS` 以及发现/执行权限保护）：

| 方法 | 返回类型 | 目的 |
|--------|---------|---------|
| `searchAppFunctions(spec, ...)` | `List<AppFunctionMetadata>` | 查找匹配 `AppFunctionSearchSpec` 的函数 |
| `getAppFunctionStates(names, ...)` | `List<AppFunctionState>` | 通过 `AppFunctionName` 获取运行时状态（启用、可见性） |
| `getAppFunctionActivityStates(ids, ...)` | `List<AppFunctionActivityState>` | 为给定 `AppFunctionActivityId` 注册的函数 |
| `observeAppFunctions(executor, observer)` | `AppFunctionObservation` | 监听元数据/状态变化 |

`AppFunctionName` 是唯一标识一个函数的（包名，标识符）对。`observeAppFunctions` 返回一个 `AppFunctionObservation`，调用者完成后可取消；`AppFunctionObserver` 接收两个回调：

```java
// frameworks/base/core/java/android/app/appfunctions/AppFunctionObserver.java

public interface AppFunctionObserver {
    void onAppFunctionMetadataChanged(@NonNull Set<String> changedPackageNames);
    void onAppFunctionStatesChanged(@NonNull Set<AppFunctionName> changedFunctionNames);
}
```

预期的流程是：先注册一个观察者，然后调用 `searchAppFunctions` / `getAppFunctionStates` 获取初始快照；之后仅对观察者报告变更的包或函数名重新查询。在服务端，这由 `AppFunctionMetadataObserver` 驱动，它将 AppSearch 变更通知分发给内部缓存和客户端回调。

### 51.12.3 访问管理框架

Android 17 将临时的允许列表机制转变为初级的访问管理界面，并新增三个权限：

| 权限 | 授予对象 | 效果 |
|-----------|-----------|--------|
| `EXECUTE_APP_FUNCTIONS` | 白名单代理 | 在白名单目标中执行函数 |
| `EXECUTE_APP_FUNCTIONS_SYSTEM` | 特权系统代理 | 在任何目标中执行；绕过白名单 |
| `DISCOVER_APP_FUNCTIONS` | 代理 | 发现/观察函数，但不执行 |

在权限之上，框架追踪每对（代理，目标）的**访问状态**（`ACCESS_REQUEST_STATE_GRANTED` / `DENIED` / `UNREQUESTABLE`）以及一组**访问标志**（51.2.4）。这些并非由 AppFunctions 自身持久化，而是由权限子系统的 `AppFunctionAccessService`（位于 `frameworks/base/services/permission/java/com/android/server/permission/access/appfunction/AppFunctionAccessService.kt`）持久化，AppFunctions 服务通过 `LocalService` 获取该服务。应用和系统 UI 通过 `AppFunctionManager` 与之交互：

- `getAccessRequestState(target)` / `getAccessFlags(...)` / `updateAccessFlags(...)`
- `revokeSelfAccess(target)` 用于代理放弃自身的访问权限
- `getValidAgents()` / `getValidTargets()` 用于管理 UI
- `createRequestAccessIntent(target)` 用于驱动请求流程

管理 UI 可通过 `AppFunctionManager` 上的新 Activity 操作进入（`ACTION_MANAGE_APP_FUNCTION_ACCESS`、`ACTION_MANAGE_AGENT_APP_FUNCTION_ACCESS`、`ACTION_MANAGE_TARGET_APP_FUNCTION_ACCESS`，以及 `@SystemApi` 的 `ACTION_REQUEST_APP_FUNCTION_ACCESS`），所有这些操作都由 `FLAG_APP_FUNCTION_ACCESS_UI_ENABLED` 控制。已签名的代理白名单本身由平台 `AllowlistManager` 提供，并通过 `SystemAppFunctionAllowlistReader`（51.2.16）读取，取代了 Android 16 时代的 `DeviceConfig` + `Settings.Secure` 模型。

### 51.12.4 应用交互 API

Android 17 还将交互来源从 AppFunctions 中抽离，放入一个共享的「应用交互 API」（`FLAG_ENABLE_APP_INTERACTION_API`）。归属类型从 appfunctions 包移至 `android.app.AppInteractionAttribution`（51.2.8），并且当标志开启时，`AppFunctionManagerService` 可选择性地发布一个 `AppInteractionService` 本地服务。这样一来，归属机制可以在 AppFunctions 之外的交互场景中重用，同时保持相同的交互类型词汇（`USER_QUERY`、`USER_SCHEDULED`、`OTHER`）。

### 51.12.5 多服务函数与请求/响应日志

另外两个 17 代变化放宽并装备了 51.2 中描述的执行路径：

- **每个包可以有多个服务。** 51.2 中每个包单个 `AppFunctionService` 的模型被放宽：一个包现在可以从多个 `AppFunctionService` 组件暴露函数，这些组件被一起索引和执行。`AppFunctionManagerServiceImpl` 通过 `executeMultiServiceAppFunctionInternal(...)`（第 652 行，从第 532 行的执行路径分发）来路由这些函数，由 `enable_multi_service` 及其兄弟标志 `enable_multi_service_bugfix`（位于 `core/java/android/app/appfunctions/flags/flags.aconfig:45`/`62`）控制。
- **持久化请求/响应日志。** 由 `enable_request_response_logging`（flags.aconfig:38）控制，两个新组件——`AppFunctionRequestResponseLogger` 和 `AppFunctionPersistentLogger`——按用户记录执行请求和响应（写入 `app_functions_request_response.log`），保存在 `AppFunctionManagerServiceImpl.mRequestResponseLoggerPerUser` 中。这为代理执行提供了审计/调试追踪，而 16 实现中没有这一功能。

### 51.12.6 白名单服务和应用交互历史

51.12.3 的访问管理框架新增了两个支持组件，两者均为 17 新增：

- **独立的 `AllowlistService`。** 与 16 将代理白名单存储在 `DeviceConfig` / `Settings.Secure` 中不同，17 新增了一个专用系统服务（`frameworks/base/services/allowlist/.../AllowlistService.java`），以 `Context.ALLOWLIST_SERVICE` 发布，并且仅当设置了 `enableAppFunctionPermissionV2()` 时由 `SystemServer` 启动（`SystemServer.java:1692`）。AppFunctions 通过一个 LRU 缓存的 `SystemAppFunctionAllowlistReader` 使用它，并且 Shell 工具可以添加/删除/清除白名单条目。
- **作为可查询提供者的交互历史。** 应用交互 API（51.12.4）将其历史数据存储在每个用户的 SQLite 数据库中，并通过一个只读的 ContentProvider（`AppInteractionHistoryProvider`，权威 `com.android.appinteraction.history`）暴露，由 `READ_APP_INTERACTION` 权限保护，默认保留期为 7 天。这概括并取代了 16 中 appfunctions 本地的 `AppFunctionAccessHistory*` 类。其用户界面是权限主线性模块的 PermissionController 中新增的代理活动时间线（位于 `.../appinteraction/` 下的 `AgentActivityItem`，以及 `.../appfunctions/ui/handheld/` 下的 `AgentUsageDetailsFragment`），它显示了哪些代理在 24 小时和 7 天窗口内访问了数据。

发现本身在 17 中也增加了一个类型化的元数据层次结构——`AbstractAppFunctionMetadata` 及其子类 `AppFunctionMetadata` / `AppFunctionPackageMetadata` / `AppFunctionSchemaMetadata`，以及限定名称类型 `AppFunctionName`——由 `reader/AppFunctionMetadataReader` 从静态（清单声明）和运行时（动态注册，51.12.1）来源合并而来。总之，17 的 AppFunctions 标志集在 16 的单个 `enable_app_function_manager` 基础上，新增了 `enable_dynamic_app_functions`、`enable_app_interaction_api`、`enable_app_function_permission_v2`、`enable_request_response_logging` 和 `enable_multi_service`（+ `_bugfix`）。
## 51.13 AiSeal：密封的端侧 AI 计算

前面涉及的智能子系统都运行在主机操作系统上：系统服务（system server）作为中介，但模型权重、推理代码以及它们所触及的个人数据，都存在于普通的 Android 进程中，一个拥有足够权限的主机组件是可以观察到的。Android 17 引入了 **AiSeal**，这是一个系统服务，通过在*受保护*的虚拟机（protected virtual machine）中托管端侧 AI 载荷来弥补这一差距，该虚拟机的内存主机内核无法读取。AiSeal 是平台管道，让应用能够访问到设备其余部分被密封在外的 AI Agent、推理引擎或个人 AppSearch 数据库。

受保护虚拟机本身的机制——Android 虚拟化框架（AVF，Android Virtualization Framework）、microdroid、`VirtualizationService`、实例镜像以及受保护虚拟机固件验证——是第 56 章（虚拟化）的主题；本节仅涵盖位于其之上的 AiSeal 主机服务以及应用用于与 VM 通信的连接流程。

**源码目录（Android 17）：**

```
frameworks/base/core/java/android/aiseal/
    AiSealManager.java           -- @SystemApi host-side client
    AiSealException.java         -- Checked failure type
    IAiSealHostService.aidl      -- Host service: connectService(name)
    aiseal.aconfig               -- Flag android.aiseal.aiseal_host_apis
frameworks/base/services/aiseal/java/com/android/server/aiseal/
    AiSealSystemService.java     -- SystemService, bridges per-user lifecycle into the VM
frameworks/native/services/aisealhostservice/
    src/main.rs                  -- Native Rust host service (runs inside the AVF VM)
    src/config.rs                -- AiSeal config + protected_vm flag parsing
    src/payload.rs               -- Payload (tenant APK) loading
    src/package_manager.rs       -- Calling-package resolution for ownership checks
    src/instance_data.rs         -- VM storage directory and image files
    src/vsock_selinux.rs         -- vsock connect with per-tenant SELinux MLS level
    aidl/com/android/internal/aiseal/IAiSealInternalService.aidl
                                 -- Per-user lifecycle (onUserUnlocking/Stopped/Removed)
    aisealhostservice.rc         -- init service definition
```

### 51.13.1 AiSeal 是什么

AiSeal 托管一个单一的受保护虚拟机，该虚拟机在密封边界后运行多个与 AI 相关的载荷。`AiSealManager` 自身的文档将 VM 中的租户描述为：用于存储*不应*从主机操作系统访问的个人数据的 AppSearch 数据库、用于使用大模型处理这些数据的端侧 AI 推理服务，以及使用它来响应用户请求的 AI Agent（`frameworks/base/core/java/android/aiseal/AiSealManager.java`）。换句话说，AiSeal 是机密的端侧计算：它是 Android 17 可以在用户私密数据上运行助手的推理，并带有硬件强制的保证，即主机平台无法检查该计算。

有两个术语反复出现。**租户（tenant）** 是一个包，其代码和配置作为载荷加载到 VM 中。**导出服务（exported service）** 是租户在 VM 内部（通过 `AVmPayload_runVsockRpcServer`）发布并在 AiSeal 配置文件中命名的 vsock 端点；匹配的*主机*应用——即拥有该租户的包——通过 `AiSealManager.connectService(name)` 从 VM 外部访问该服务。

AiSeal 有三层防护。它是一个受 `android.aiseal.aiseal_host_apis` 标志（`aiseal.aconfig`）保护的 `@SystemApi`；它需要系统特性 `PackageManager.FEATURE_AISEAL`（`"android.software.aiseal"`）；并且设备属性 `service.aiseal.enable` 必须被设置。`AiSealManager.isEnabled()` 在尝试任何连接之前会同时检查该特性和属性。由于 VM 不对应 Android 的用户配置文件分离（profile separation），`AiSealManager` 被文档记录为仅主用户（primary user）可访问；次要用户的请求必须通过主用户路由。

### 51.13.2 连接流程

主机应用通过一个方法 `AiSealManager.connectService(String name)` 连接到密封服务，该方法被注解为 `@WorkerThread`（可能阻塞），并且需要 `android.permission.MANAGE_AISEAL_VIRTUAL_MACHINE` 权限。该请求跨越三个边界：从应用到系统发布的 `aiseal_host` Binder，然后通过 vsock 连接进入*在 VM 内部*运行的原生主机服务，最后到达租户自身的 vsock 服务。

下图显示了连接路径以及在 VM 内部的原生主机服务注册的两个服务。

```mermaid
graph TB
    subgraph host["Host OS"]
        APP["Host App<br/>(tenant owner)"]
        ASM["AiSealManager<br/>(@SystemApi, connectService name)"]
        SS["AiSealSystemService<br/>(system_server)"]
        SM["ServiceManager<br/>(aiseal_host / aiseal_internal)"]
    end

    subgraph avf["AVF (see Chapter 56)"]
        VS["VirtualizationService"]
    end

    subgraph vm["Protected VM (microdroid)"]
        HOST["aisealhostservice<br/>(Rust, IAiSealHostService)"]
        INT["aiseal_internal<br/>(IAiSealInternalService)"]
        GA["Guest agent<br/>(unlocks CE storage)"]
        TEN["Tenant vsock service<br/>(exported by name)"]
    end

    APP --> ASM
    ASM -->|"connectService(name) via aiseal_host binder"| HOST
    HOST -->|"vsock connect to tenant port"| TEN
    HOST -. "ParcelFileDescriptor (vsock fd)" .-> ASM
    SS -->|"per-user lifecycle over aiseal_internal"| INT
    INT --> GA
    VS -->|"hosts / verifies"| vm
    HOST -. "add_service" .-> SM
    INT -. "add_service" .-> SM
```

在 `connectService` 内部，`AiSealManager` 解析 `aiseal_host` Binder（`Context.AISEAL_HOST_SERVICE == "aiseal_host"`，通过 `ServiceManager.waitForService`），并调用其单个 AIDL 方法 `IAiSealHostService.connectService(name)`，该方法返回一个包装了 vsock 连接的 `ParcelFileDescriptor`。管理器将该调用包装在 `VirtualMachine.binderFromPreconnectedClient(...)` 中，以便返回的描述符被采用为指向 VM 内服务的 RPC-Binder 客户端。在 VM 侧，原生主机服务（`frameworks/native/services/aisealhostservice/src/main.rs`）通过以下方式实现 `connectService`：强制执行 `MANAGE_AISEAL_VIRTUAL_MACHINE`；在从 AiSeal 配置构建的服务到所有者映射中查找请求的名称；检查调用包*拥有*该租户（system_server 和 root 可以调用任何服务）；最后使用派生的 SELinux 上下文打开到租户声明的端口的 vsock 连接。所有权检查是关键隔离属性：主机应用只能连接到其拥有的租户导出的服务，绝不能连接到其他租户的服务。

原生主机服务仅当密封开启时才由 init 启动——`aisealhostservice.rc` 文件将服务声明为 `disabled`，并在 `property:sys.boot_completed=1 && property:service.aiseal.enable=1` 时启用它，如果 `service.aiseal.enable` 变为 `0` 则再次停止。在启动时，`main.rs` 读取 `service.aiseal.enable`，等待启动完成，连接到 `VirtualizationService`，加载租户载荷，启动 VM，然后才使用 `add_service` 注册 `aiseal_host` 和 `aiseal_internal` Binder。

### 51.13.3 每用户 CE-Key（kekFile）处理

AiSeal 将每用户个人数据存储在 VM 内部的加密数据库中，并且该存储必须与主机上 Android 的凭据加密（CE，credential-encrypted）存储保持锁定和解锁同步。桥梁是 `AiSealSystemService`（`frameworks/base/services/aiseal/java/com/android/server/aiseal/AiSealSystemService.java`），一个在 `SystemServer.java` 中注册的 `SystemService`（受系统特性 `PackageManager.FEATURE_AISEAL` 和标志 `android.aiseal.Flags.aisealHostApis()` 双重保护）。它连接到 `aiseal_internal` Binder，并通过 `IAiSealInternalService` 转发三个用户生命周期事件：

| 主机回调 | 转发调用 | VM 内部效果 |
|--------|--------|-----------|
| `onUserUnlocking(user)` | `onUserUnlocking(userId, kekFile)` | 访客代理（guest agent）在 VM 中解锁该用户的 CE 存储 |
| `onUserStopped(user)` | `onUserStopped(userId)` | 访客代理锁定该用户的 CE 存储 |
| `onUserRemoved (广播)` | `onUserRemoved(userId)` | 访客代理销毁该用户的 CE 存储 |

解锁路径是密钥加密密钥（KEK，key-encryption key）跨越边界的地方。在 `onUserUnlocking` 时，`AiSealSystemService` 在主机 CE 系统目录下计算每用户文件路径——`Environment.buildPath(getDataSystemCeDirectory(userId), "AiSeal", "kek")`——创建目录，在其上运行 `SELinux.restorecon`，并通过 `IAiSealInternalService.onUserUnlocking(userId, kekFilePath)` 将*路径*（而不是密钥字节）传递给 VM。在 VM 内部，内部服务将该路径包装在 `ICEStoreKEK` Binder 中，并将其交给访客代理的 `userUnlocked(userId, kek)`。访客代理通过 `ICEStoreKEK.getKEK()` 回调以从（主机侧、CE 保护的）文件中读取密钥，或通过 `onKEKCreated(key)` 写回新生成的密钥。由于 KEK 文件位于用户的 CE 目录下，因此仅当该用户在主机上解锁时才可读取——因此 VM 中每用户加密存储的加密状态与用户其余数据的锁定状态紧密相连。如果在用户解锁时与 `aiseal_internal` 的连接尚未建立，服务会将用户记录在 `mUnlockedUsers` 集合中，并在 VM 服务连接后重放该解锁操作。

### 51.13.4 受保护 VM 与非保护回退

AiSeal VM 是否为*受保护* VM 由设备属性 `service.aiseal.protected_vm` 控制，该属性在 `config.rs`（`AISEAL_PROTECTED_VM_FLAG`）中读取。默认值为 `true`：一个受保护的 VM，其客户内存对主机内核和虚拟机监视器（hypervisor）不可访问，这正是“密封”的全部意义所在。将该属性设置为 `false` 会请求一个*非保护* VM——相同的载荷和相同的连接流程，但没有内存保密性保证。当 `main.rs` 启动 VM 时，该标志直接通过 `VirtualMachineAppConfig` 的 `protectedVm` 字段传递到 AVF。非保护模式主要存在于开发和硬件缺乏受保护 VM 支持的设备上；生产环境密封依赖于受保护的默认值。有关受保护 VM 如何实际保持其内存对主机私有——pKVM、第二阶段页保护以及受保护 VM 固件认证——的更深层问题，将在第 56 章中介绍。
## 51.14 PersonalContext：PCC 中的设备端个人上下文

如果说 AiSeal 将 AI 计算封装在虚拟机中，那么 **PersonalContext** 则封装了另一种资产——用户个人上下文的、结构化的设备端存储——并将其置于 Android 的「私有计算核心（Private Compute Core，PCC）」沙箱之内。PersonalContext（`packages/apps/PersonalContext/`，包名 `com.android.personalcontext`）是一个在 Android 17 中引入的特权平台签名应用，它构建了一个设备端个人上下文表面：它观察用户已经看到的信号（对话、通知、联系人），将其提炼为可搜索的「记忆」，并将上下文返回给助手和智能功能——同时将原始数据保留在 PCC 边界内。

### 51.14.1 PersonalContext 是什么

PersonalContext 是个人上下文框架的参考实现，其 SystemApi 接口位于 `frameworks/base/core/java/android/service/personalcontext/` 下。它注册了三个 `ContextUnderstanderService` 子类（位于 `packages/apps/PersonalContext/src/com/android/personalcontext/understander/`）：

| 服务 | 消费的提示类型 |
|------|----------------|
| `ChatUnderstanderService` | 对话提示（从消息界面捕获的聊天内容） |
| `NotificationUnderstanderService` | 已发布通知提示 |
| `ContextMenuUnderstanderService` | 上下文菜单/选中内容提示 |

每个服务都继承自平台基类 `android.service.personalcontext.understander.ContextUnderstanderService`，声明了动作 `android.service.personalcontext.UnderstanderService`，并通过 `BIND_CONTEXT_COMPONENT_SERVICE` 进行保护，因此只有平台可以绑定它。理解器通过重写 `onInitializeFilter()` 来声明它需要哪些提示类型（例如，`ChatUnderstanderService` 需要 `ContentCaptureConversationHint`），并通过 `onUnderstand(hints)` 将这些提示转换为 `ContextInsight` 对象——可显示的回忆或可操作的建议。

整个功能由产品容器标志 `enable_osi`（"on-device system intelligence"，设备端系统智能）和主标志（位于 `packages/apps/PersonalContext/aconfig/personal_context.aconfig`）控制，同时受平台功能标志 `enable_personal_context_service` 保护，该标志用于保护框架权限。

### 51.14.2 在 PCC / 设备端智能模型中的位置

PersonalContext 是一个私有计算核心应用。它的每一个组件——理解器服务、WorkManager 管道、初始化接收器——都在其清单中携带了 `android:privateComputeCore="@bool/enable_personal_context_pcc"`，平台默认产品叠加层将该布尔值设置为 `true`。`privateComputeCore` 清单属性（位于 `frameworks/base/core/res/res/values/attrs_manifest.xml`）将组件标记为在 PCC 沙箱内运行，在该沙箱中，组件被禁止一般网络出口；数据仅通过狭窄且经过审计的 PCC 出口 API 离开。

PersonalContext 持有的权限均为签名级（`signature|privileged`，其中 `PERSONAL_CONTEXT_READ_SETTINGS` 额外包含 `recents`），并且携带 `allowedInPrivateComputeCore` 权限标志（位于 `frameworks/base/core/res/AndroidManifest.xml`）：

| 权限 | 作用 |
|------|------|
| `PERSONAL_CONTEXT_RECEIVE_HINTS` | 接收传递给理解器/精炼器服务的提示 |
| `PERSONAL_CONTEXT_PUBLISH_INSIGHTS` | 发布理解器生成的洞察 |
| `PERSONAL_CONTEXT_READ_SETTINGS` | 读取个人上下文设置 |
| `USE_ON_DEVICE_INTELLIGENCE` | 驱动设备端推理路径（参见 51.4） |

最后一个权限是连接本章其余部分的纽带：PersonalContext 是 OnDeviceIntelligence（51.4）的「消费者」。它使用沙箱化推理路径来运行语言模型，用于总结对话或对回忆进行排序，并将结果（而非原始源数据）建立索引以供检索。提示输入本身来源于 51.7 中描述的同一被动智能层：例如，`ContentCaptureConversationHint` 是通过对消息界面进行内容捕获（Content Capture）构建的。因此，PersonalContext 将本章已涵盖的三个子系统——作为源的内容捕获、作为推理引擎的 OnDeviceIntelligence 以及作为存储的 AppSearch——拼接成一个个人上下文管道。

存储由 AppSearch 支持。PersonalContext 将理解到的数据转换为 AppSearch 的 `GenericDocument`，并通过其 `MemoryIndexManager`（位于 `packages/apps/PersonalContext/src/com/android/personalcontext/storage/appsearch/MemoryIndexManager.kt`）建立索引，然后在查询时通过 `MemorySearchAgent`（位于 `.../search/MemorySearchAgentImpl.kt`）检索，该代理结合了基于关键词和词嵌入的语义搜索。下图展示了数据流入和流出上下文存储的过程。

```mermaid
graph LR
    subgraph sources["Passive sources (51.7)"]
        CC["Content Capture<br/>(conversations)"]
        NOTIF["Notifications"]
    end

    subgraph pcc["PersonalContext (PCC sandbox)"]
        US["ContextUnderstanderService<br/>(Chat / Notification / ContextMenu)"]
        ODI["OnDeviceIntelligence<br/>(USE_ON_DEVICE_INTELLIGENCE, 51.4)"]
        MIM["MemoryIndexManager"]
        MSA["MemorySearchAgent<br/>(keyword + semantic)"]
        STORE["AppSearch memory store"]
    end

    CONS["Assistant / intelligence<br/>feature (ContextInsight)"]

    CC -->|"hints"| US
    NOTIF -->|"hints"| US
    US -->|"summarize / rank"| ODI
    ODI --> MIM
    MIM -->|"GenericDocument"| STORE
    STORE --> MSA
    MSA -->|"recalls / actions"| US
    US -->|"publish insights"| CONS
```

### 51.14.3 隐私立场

PersonalContext 的隐私模型是 PCC 模型，应用于一个有意选择的高度敏感数据集。三个属性保证了这一点。首先，**沙箱隔离**：由于其组件是 `privateComputeCore`，应用无法通过网络访问收集到的原始上下文；唯一允许的出口是 PCC 出口路径，并且它发布的仅是派生的 `ContextInsight`，而非源内容。其次，**设备端推理**：所有总结和排序都通过 OnDeviceIntelligence 的沙箱化推理（51.4）进行，因此个人数据在本地处理，而非发送到服务器。第三，**访问控制**：每个提示、洞察和设置权限都是 `signature|privileged`，并额外标记了 `allowedInPrivateComputeCore`，因此只有平台签名的组件才能参与，并且可以通过清除 `enable_osi` 来禁用整个表面。数据存储是用户自己的 AppSearch 数据库，受 51.8 中描述的相同用户级可见性和访问控制约束。最终效果从另一个方向呼应了 AiSeal 的目标：AiSeal 将「计算」封装在虚拟机中，而 PersonalContext 将「数据及其处理」封装在 PCC 沙箱中，两者代表了 Android 17 对在私有数据上运行智能功能而不泄露数据的两个互补答案。
## 51.15 内容安全（ContentSafety）：设备端内容安全推理

Android 17 新增了「内容安全（ContentSafety）」，一项新的平台服务，允许特权调用者向 OEM 提供的设备端模型询问一段内容是否敏感或不安全，而内容始终不会离开设备。它是「设备端智能（OnDeviceIntelligence）」（51.4）的安全层对偶：采用相同的「代理（broker）+ 沙箱推理（sandboxed inference）」结构，但专为内容分类而非通用生成推理而构建。整个功能由 `enable_contentsafety` 标志（`frameworks/base/core/java/android/app/contentsafety/flags/contentsafety.aconfig`，命名空间 `ondevicesafety`）控制，仅当 OEM 交付了实现时才会启动。

### 51.15.1 客户端 API（Client API）

`ContentSafetyManager`
（`frameworks/base/core/java/android/app/contentsafety/ContentSafetyManager.java`）是
`@SystemService(Context.CONTENT_SAFETY_SERVICE)` 入口点，标注了
`@FlaggedApi(FLAG_ENABLE_CONTENTSAFETY)`。持有 `CHECK_CONTENT_SAFETY`
权限的调用者提交 `requestCheckContent(...)`（每个公开方法上都带有 `@RequiresPermission` 注解，例如第 83/100/116/258 行），然后获得两个成功码之一——
`CONTENT_SAFETY_SUCCESS_NONE`（无敏感内容）或 `CONTENT_SAFETY_SUCCESS_SENSITIVE`（第 149/153 行）——或者一个错误。配套的 `requestIsFeatureEnabled(...)` 允许调用者在使用前探查给定的安全功能/模型是否可用。

### 51.15.2 代理（Broker）与沙箱（Sandbox）

工作由两个 OEM 实现的服务分割，完全镜像了 51.4.4 中的双服务隔离：

- **内容安全服务（ContentSafetyService）**（`frameworks/base/core/java/android/service/contentsafety/ContentSafetyService.java`）
  是*特权*代理，由系统以 `BIND_CONTENT_SAFETY_SERVICE` 绑定。它本身不进行推理；它管理沙箱服务和设置服务的生命周期（`onNotifySandboxedServiceConnected/Disconnected`，`onNotifySettingsServiceConnected/Disconnected`，第 230-244 行），并按需提供功能/模型数据（`onGetFeatureRequest`，第 218 行）。
- **内容安全沙箱服务（ContentSafetySandboxedService）**（`.../service/contentsafety/ContentSafetySandboxedService.java`）
  是*隔离的*推理进程，以 `BIND_SANDBOXED_CONTENT_SAFETY_SERVICE` 绑定。它的两个抽象钩子就是模型实际运行的地方：`onLoadFeatureRequest(...)`（第 241 行）加载模型/功能，`onCheckContentRequest(...)`（第 224 行）对内容进行分类。将其运行在隔离的沙箱中，使（处理不可信输入的）模型远离特权代理的进程，这与 ODI 沙箱推理服务采用的隔离原则相同。

第三个「内容安全设置服务（ContentSafetySettingsService）」承载配置。在框架侧，`ContentSafetyManagerService`
（`frameworks/base/services/core/java/com/android/server/contentsafety/ContentSafetyManagerService.java`）
是发布管理器并*编排*每次检查的 `SystemService`：在 `checkContentInternal` 中，它从代理获取功能/模型数据（`requestGetFeature`），然后自行调用沙箱服务（`requestCheckContent`），因此特权代理从不直接调用沙箱。`SystemServer` 仅当 OEM 定义了实现且标志开启时才启动它（`startContentSafetyManagerService`，`SystemServer.java:2126`/`3672`，否则会记录 "ContentSafetyManagerService not defined by OEM or disabled by flag"）。调用者权限 `CHECK_CONTENT_SAFETY` 以及两个绑定权限 `BIND_CONTENT_SAFETY_SERVICE` / `BIND_SANDBOXED_CONTENT_SAFETY_SERVICE` 在 `core/res/AndroidManifest.xml`（第 9784、9795、9805 行）中声明。

```mermaid
graph TD
    APP["Caller: ContentSafetyManager.requestCheckContent()<br/>(holds CHECK_CONTENT_SAFETY)"] --> MS["ContentSafetyManagerService<br/>(system_server, orchestrates)"]
    MS -->|"requestGetFeature"| SVC["ContentSafetyService<br/>(privileged broker, BIND_CONTENT_SAFETY_SERVICE)"]
    SVC -->|"feature/model files"| MS
    MS -->|"requestCheckContent"| SAND["ContentSafetySandboxedService<br/>(isolated, BIND_SANDBOXED_CONTENT_SAFETY_SERVICE)"]
    SAND -->|"result"| RES["Result: SUCCESS_NONE or SUCCESS_SENSITIVE"]
    RES --> APP
    style SAND fill:#9C27B0,color:#fff
    style RES fill:#4CAF50,color:#fff
```

在智能体（agentic）领域，这是助手或 AppFunctions 智能体在展示或对生成/处理的内容采取行动之前可查询的设备端护栏，其分类模型被沙箱化，且内容始终不会离开设备。
## 51.16 动手实践

### 练习 51-1：在 AppSearch 中检查应用函数元数据

使用 AppSearch Shell 命令转储已索引的应用函数元数据：

```bash
# List all AppSearch databases for a package
adb shell cmd appsearch list-databases --package com.example.app

# Search for AppFunctionStaticMetadata documents
adb shell cmd appsearch query \
    --database "appfunctions-static-metadata" \
    --query "" \
    --schema "AppFunctionStaticMetadata"
```

### 练习 51-2：AppFunctionManagerService Shell 命令

`AppFunctionManagerServiceImpl` 支持用于测试的 Shell 命令：

```bash
# Check AppFunctions service status
adb shell dumpsys app_function

# List valid agents
adb shell cmd app_function list-agents

# List valid targets for a user
adb shell cmd app_function list-targets --user 0

# Check access state
adb shell cmd app_function get-access-state \
    --agent com.example.agent \
    --target com.example.target
```

### 练习 51-3：实现一个最小化的 AppFunctionService

创建一个暴露 "createNote" 函数的服务：

```java
public class NoteAppFunctionService extends AppFunctionService {

    @Override
    public void onExecuteFunction(
            ExecuteAppFunctionRequest request,
            String callingPackage,
            SigningInfo callingPackageSigningInfo,
            CancellationSignal cancellationSignal,
            OutcomeReceiver<ExecuteAppFunctionResponse, AppFunctionException> callback) {

        String functionId = request.getFunctionIdentifier();

        if ("createNote".equals(functionId)) {
            GenericDocument params = request.getParameters();
            String title = params.getPropertyString("title");
            String body = params.getPropertyString("body");

            // Create the note in your app's database
            long noteId = createNoteInDb(title, body);

            // Build response
            GenericDocument result = new GenericDocument.Builder<>("", "", "NoteResult")
                    .setPropertyLong(
                            ExecuteAppFunctionResponse.PROPERTY_RETURN_VALUE, noteId)
                    .build();

            callback.onResult(new ExecuteAppFunctionResponse(result));
        } else {
            callback.onError(new AppFunctionException(
                    AppFunctionException.ERROR_FUNCTION_NOT_FOUND,
                    "Unknown function: " + functionId));
        }
    }
}
```

在 `AndroidManifest.xml` 中注册：

```xml
<service android:name=".NoteAppFunctionService"
         android:permission="android.permission.BIND_APP_FUNCTION_SERVICE"
         android:exported="true">
    <intent-filter>
        <action android:name="android.app.appfunctions.AppFunctionService" />
    </intent-filter>
</service>
```

### 练习 51-4：调用一个应用函数（AppFunction）

```java
AppFunctionManager afm = context.getSystemService(AppFunctionManager.class);

GenericDocument params = new GenericDocument.Builder<>("", "", "CreateNoteParams")
        .setPropertyString("title", "Meeting Notes")
        .setPropertyString("body", "Discuss Q3 roadmap")
        .build();

ExecuteAppFunctionRequest request = new ExecuteAppFunctionRequest.Builder(
        "com.example.noteapp", "createNote")
        .setParameters(params)
        .build();

CancellationSignal cancellation = new CancellationSignal();

afm.executeAppFunction(request, executor, cancellation,
        new OutcomeReceiver<>() {
            @Override
            public void onResult(ExecuteAppFunctionResponse response) {
                GenericDocument result = response.getResultDocument();
                long noteId = result.getPropertyLong(
                        ExecuteAppFunctionResponse.PROPERTY_RETURN_VALUE);
                Log.d(TAG, "Created note with ID: " + noteId);
            }

            @Override
            public void onError(AppFunctionException error) {
                Log.e(TAG, "Error: " + error.getErrorCode()
                        + " (" + error.getErrorCategory() + ")");
            }
        });
```

### 练习 51-5：计算机控制会话（Computer Control Session）

请求一个计算机控制会话并截图：

```java
ComputerControlExtensions extensions =
        ComputerControlExtensions.getInstance(context);
if (extensions == null) {
    Log.w(TAG, "Computer Control not available on this device");
    return;
}

ComputerControlSession.Params params = new ComputerControlSession.Params.Builder()
        .setName("my-automation-session")
        .setTargetPackageNames(List.of("com.example.target"))
        .setDisplayWidthPx(1080)
        .setDisplayHeightPx(2400)
        .setDisplayDpi(420)
        .setDisplaySurface(mySurface)
        .build();

extensions.requestSession(params, executor,
        new ComputerControlSession.Callback() {
            @Override
            public void onSessionPending(IntentSender intentSender) {
                // Show user approval UI
                startIntentSenderForResult(intentSender, REQUEST_CODE, ...);
            }

            @Override
            public void onSessionCreated(ComputerControlSession session) {
                // Launch an app
                session.launchApplication("com.example.target");

                // Set up stability listener
                session.setStabilityListener(executor, () -> {
                    // UI is stable, take a screenshot
                    Image screenshot = session.getScreenshot();
                    if (screenshot != null) {
                        // Process the screenshot with your AI model
                        processScreenshot(screenshot);
                        screenshot.close();
                    }
                });
            }

            @Override
            public void onSessionCreationFailed(int errorCode) {
                Log.e(TAG, "Session creation failed: " + errorCode);
            }

            @Override
            public void onSessionClosed() {
                Log.d(TAG, "Session closed");
            }
        });
```

### 练习 51-6：检查 NNAPI 设备

```bash
# List available NNAPI accelerators
adb shell dumpsys neuralnetworks

# Run the NNAPI sample test
adb shell /data/local/tmp/NeuralNetworksTest_static \
    --gtest_filter=*TrivialModel*
```

### 练习 51-7：OnDeviceIntelligence Shell 命令

```bash
# Check OnDeviceIntelligence service status
adb shell dumpsys on_device_intelligence

# Query the configured remote service package
adb shell cmd on_device_intelligence get-service-package

# Override the service temporarily (for testing)
adb shell cmd on_device_intelligence set-temporary-service \
    --component com.example.test/.TestInferenceService \
    --duration 60000
```

### 练习 51-8：探索内容捕获（Content Capture）

```bash
# Check Content Capture status
adb shell dumpsys content_capture

# Enable content capture debugging
adb shell settings put secure content_capture_enabled 1

# View captured content for a specific package
adb shell dumpsys content_capture --verbose --package com.example.app
```

### 练习 51-9：Topics API 调试

```bash
# Check AdServices status
adb shell dumpsys adservices

# Force epoch computation (normally weekly)
adb shell device_config put adservices topics_epoch_job_period_ms 60000

# View classified topics
adb shell cmd adservices topics list
```

### 练习 51-10：构建和测试应用函数（AppFunctions）

```bash
# Build the AppFunctions framework module
cd $AOSP_ROOT
m AppFunctionManagerService

# Run unit tests
atest AppFunctionManagerServiceImplTest

# Run CTS tests for AppFunctions
atest CtsAppFunctionTestCases
```

### 练习 51-11：实现 ComputerControlSession 回调

```java
public class AutomationCallback implements ComputerControlSession.Callback {

    private ComputerControlSession mSession;

    @Override
    public void onSessionPending(IntentSender intentSender) {
        // In a real app, present this to the user for approval
        Log.d(TAG, "Session pending user approval");
        try {
            startIntentSenderForResult(intentSender, REQUEST_CODE,
                    null, 0, 0, 0);
        } catch (IntentSender.SendIntentException e) {
            Log.e(TAG, "Failed to start approval UI", e);
        }
    }

    @Override
    public void onSessionCreated(ComputerControlSession session) {
        mSession = session;
        Log.d(TAG, "Session created with display ID: "
                + session.getParams().getDisplayWidthPx() + "x"
                + session.getParams().getDisplayHeightPx());

        // Launch the target app
        session.launchApplication("com.example.target");

        // Wait for stability before taking action
        session.setStabilityListener(Runnable::run, () -> {
            Image screenshot = session.getScreenshot();
            if (screenshot != null) {
                // Analyze with AI model
                analyzeAndAct(session, screenshot);
                screenshot.close();
            }
        });
    }

    private void analyzeAndAct(ComputerControlSession session, Image image) {
        // Example: tap the center of the screen
        int centerX = image.getWidth() / 2;
        int centerY = image.getHeight() / 2;
        session.tap(centerX, centerY);

        // Example: type text into a field
        session.insertText("Hello from AI", /* replaceExisting= */ true,
                /* commit= */ false);

        // Example: swipe down
        session.swipe(centerX, 200, centerX, 800);
    }

    @Override
    public void onSessionCreationFailed(int errorCode) {
        switch (errorCode) {
            case ComputerControlSession.ERROR_SESSION_LIMIT_REACHED:
                Log.w(TAG, "Too many sessions");
                break;
            case ComputerControlSession.ERROR_DEVICE_LOCKED:
                Log.w(TAG, "Device is locked");
                break;
            case ComputerControlSession.ERROR_PERMISSION_DENIED:
                Log.w(TAG, "User denied permission");
                break;
        }
    }

    @Override
    public void onSessionClosed() {
        Log.d(TAG, "Session closed");
        mSession = null;
    }
}
```

### 练习 51-12：查询 OnDeviceIntelligence 功能

```java
OnDeviceIntelligenceManager odim =
        context.getSystemService(OnDeviceIntelligenceManager.class);
if (odim == null) {
    Log.w(TAG, "OnDeviceIntelligence not available");
    return;
}

// Check implementation version
odim.getVersion(executor, version -> {
    Log.d(TAG, "ODI version: " + version);
});

// List available features
odim.listFeatures(executor, new OutcomeReceiver<>() {
    @Override
    public void onResult(List<Feature> features) {
        for (Feature feature : features) {
            Log.d(TAG, "Feature: " + feature.getId()
                    + " params: " + feature.getFeatureParams());

            // Get feature details
            odim.getFeatureDetails(feature, executor, new OutcomeReceiver<>() {
                @Override
                public void onResult(FeatureDetails details) {
                    Log.d(TAG, "Feature details: " + details);
                }
                @Override
                public void onError(OnDeviceIntelligenceException e) {
                    Log.e(TAG, "Failed: " + e.getErrorCode());
                }
            });
        }
    }

    @Override
    public void onError(OnDeviceIntelligenceException e) {
        Log.e(TAG, "Failed to list features: " + e.getErrorCode());
    }
});
```

### 练习 51-13：使用 AppSearch 进行函数发现

```java
AppSearchManager appSearchManager =
        context.getSystemService(AppSearchManager.class);

// Create a global search session to find app functions
AppSearchManager.SearchContext searchContext =
        new AppSearchManager.SearchContext.Builder()
                .setDatabaseName("appfunctions-static-metadata")
                .build();

appSearchManager.createSearchSession(searchContext, executor, result -> {
    AppSearchSession session = result.getResultValue();

    // Search for functions that handle "CreateNote"
    SearchSpec searchSpec = new SearchSpec.Builder()
            .addFilterSchemas("AppFunctionStaticMetadata")
            .setRankingStrategy(SearchSpec.RANKING_STRATEGY_RELEVANCE_SCORE)
            .build();

    SearchResults results = session.search("CreateNote", searchSpec);
    results.getNextPage(executor, page -> {
        for (SearchResult searchResult : page.getResultValue()) {
            GenericDocument doc = searchResult.getGenericDocument();
            String functionId = doc.getPropertyString("functionIdentifier");
            String packageName = doc.getNamespace();
            Log.d(TAG, "Found function: " + functionId
                    + " in package: " + packageName);
        }
    });
});
```

### 练习 51-14：应用函数访问管理（AppFunction Access Management）

```java
AppFunctionManager afm = context.getSystemService(AppFunctionManager.class);

// Check access state before execution
String targetPackage = "com.example.noteapp";
int accessState = afm.getAccessRequestState(targetPackage);

switch (accessState) {
    case AppFunctionManager.ACCESS_REQUEST_STATE_GRANTED:
        Log.d(TAG, "Access granted, can execute functions");
        break;
    case AppFunctionManager.ACCESS_REQUEST_STATE_DENIED:
        Log.d(TAG, "Access denied, request via UI");
        // Create and launch access request intent
        Intent requestIntent = afm.createRequestAccessIntent(targetPackage);
        startActivityForResult(requestIntent, ACCESS_REQUEST_CODE);
        break;
    case AppFunctionManager.ACCESS_REQUEST_STATE_UNREQUESTABLE:
        Log.w(TAG, "Cannot request access (not in allowlist, "
                + "or target has no AppFunctionService)");
        break;
}

// Check function enabled state
afm.isAppFunctionEnabled("createNote", targetPackage, executor,
        new OutcomeReceiver<>() {
            @Override
            public void onResult(Boolean isEnabled) {
                Log.d(TAG, "Function enabled: " + isEnabled);
            }
            @Override
            public void onError(Exception e) {
                Log.e(TAG, "Function not found", e);
            }
        });
```

### 练习 51-15：NNAPI 模型构建（C API）

```c
#include <NeuralNetworks.h>

// Create a model
ANeuralNetworksModel* model;
ANeuralNetworksModel_create(&model);

// Add input operand (1x3x3x1 float tensor)
uint32_t inputDims[] = {1, 3, 3, 1};
ANeuralNetworksOperandType inputType = {
    .type = ANEURALNETWORKS_TENSOR_FLOAT32,
    .dimensionCount = 4,
    .dimensions = inputDims,
    .scale = 0.0f,
    .zeroPoint = 0
};
ANeuralNetworksModel_addOperand(model, &inputType);

// Add filter operand (1x2x2x1 float tensor)
uint32_t filterDims[] = {1, 2, 2, 1};
ANeuralNetworksOperandType filterType = {
    .type = ANEURALNETWORKS_TENSOR_FLOAT32,
    .dimensionCount = 4,
    .dimensions = filterDims
};
ANeuralNetworksModel_addOperand(model, &filterType);

// Add bias operand
uint32_t biasDims[] = {1};
ANeuralNetworksOperandType biasType = {
    .type = ANEURALNETWORKS_TENSOR_FLOAT32,
    .dimensionCount = 1,
    .dimensions = biasDims
};
ANeuralNetworksModel_addOperand(model, &biasType);

// Add scalar operands for padding, stride, activation
ANeuralNetworksOperandType scalarType = {
    .type = ANEURALNETWORKS_INT32
};
for (int i = 0; i < 4; i++) {
    ANeuralNetworksModel_addOperand(model, &scalarType);
}

// Add output operand (1x2x2x1 float tensor)
uint32_t outputDims[] = {1, 2, 2, 1};
ANeuralNetworksOperandType outputType = {
    .type = ANEURALNETWORKS_TENSOR_FLOAT32,
    .dimensionCount = 4,
    .dimensions = outputDims
};
ANeuralNetworksModel_addOperand(model, &outputType);

// Add CONV_2D operation
uint32_t inputIndexes[] = {0, 1, 2, 3, 4, 5, 6};
uint32_t outputIndexes[] = {7};
ANeuralNetworksModel_addOperation(model,
    ANEURALNETWORKS_CONV_2D,
    7, inputIndexes,
    1, outputIndexes);

// Mark inputs/outputs and finish
uint32_t modelInputs[] = {0};
uint32_t modelOutputs[] = {7};
ANeuralNetworksModel_identifyInputsAndOutputs(model,
    1, modelInputs, 1, modelOutputs);
ANeuralNetworksModel_finish(model);

// Compile
ANeuralNetworksCompilation* compilation;
ANeuralNetworksCompilation_create(model, &compilation);
ANeuralNetworksCompilation_setPreference(compilation,
    ANEURALNETWORKS_PREFER_FAST_SINGLE_ANSWER);
ANeuralNetworksCompilation_finish(compilation);

// Execute
ANeuralNetworksExecution* execution;
ANeuralNetworksExecution_create(compilation, &execution);
// ... set inputs, run, get outputs

// Cleanup
ANeuralNetworksExecution_free(execution);
ANeuralNetworksCompilation_free(compilation);
ANeuralNetworksModel_free(model);
```

### 练习 51-16：通过 ADB 进行应用函数访问管理

在 Android 17 中，`AppFunctions` Shell 命令直接暴露了访问管理界面（子命令定义在 `AppFunctionManagerServiceShellCommand` 中）：

```bash
# Add agents to the additional (test) allowlist, on top of the device allowlist
adb shell cmd app_function set-additional-allowlisted-agents \
    com.example.agent

# List the agents and targets the framework currently considers valid
adb shell cmd app_function list-valid-agents
adb shell cmd app_function list-valid-targets

# Grant an agent access to a target's functions
adb shell cmd app_function grant-app-function-access \
    --agent-package com.example.agent \
    --target-package com.example.noteapp

# Revoke that access
adb shell cmd app_function revoke-app-function-access \
    --agent-package com.example.agent \
    --target-package com.example.noteapp

# Enable or disable a specific function on the target
adb shell cmd app_function set-enabled \
    --package com.example.noteapp --function createNote --state enable

# Drop cached allowlist decisions, and clear the additional agents
adb shell cmd app_function purge-allowlist-cache
adb shell cmd app_function clear-additional-allowlisted-agents
```

不再有 `Settings.Secure` 允许列表字符串或访问历史内容提供程序；代理资格由平台 `AllowlistManager`（51.2.16）决定，交互记录到 statsd（51.2.8）。

### 练习 51-17：实现带属性（Attribution）的应用函数

```java
// Caller side: include attribution in request
AppInteractionAttribution attribution =
        new AppInteractionAttribution.Builder(
                AppInteractionAttribution.INTERACTION_TYPE_USER_QUERY)
        .setInteractionUri(Uri.parse("myapp://conversation/123"))
        .build();

ExecuteAppFunctionRequest request = new ExecuteAppFunctionRequest.Builder(
        "com.example.noteapp", "createNote")
        .setParameters(params)
        .setAttribution(attribution)
        .build();
```

```java
// Target side: read attribution
@Override
public void onExecuteFunction(
        ExecuteAppFunctionRequest request,
        String callingPackage,
        SigningInfo callingPackageSigningInfo,
        CancellationSignal cancellationSignal,
        OutcomeReceiver<ExecuteAppFunctionResponse, AppFunctionException> callback) {

    // Check who is calling
    Log.d(TAG, "Called by: " + callingPackage);

    // Read attribution if present
    AppInteractionAttribution attribution = request.getAttribution();
    if (attribution != null) {
        Log.d(TAG, "Interaction type: " + attribution.getInteractionType());
        Log.d(TAG, "Interaction URI: " + attribution.getInteractionUri());
    }

    // Handle cancellation
    cancellationSignal.setOnCancelListener(() -> {
        Log.d(TAG, "Request cancelled");
        callback.onError(new AppFunctionException(
                AppFunctionException.ERROR_CANCELLED,
                "User cancelled the request"));
    });

    // Execute function on background thread
    executor.execute(() -> {
        try {
            GenericDocument result = executeFunction(request);
            callback.onResult(new ExecuteAppFunctionResponse(result));
        } catch (Exception e) {
            callback.onError(new AppFunctionException(
                    AppFunctionException.ERROR_APP_UNKNOWN_ERROR,
                    e.getMessage()));
        }
    });
}
```

### 练习 51-18：带 URI 授权的应用函数

```java
// Target side: return a URI grant in the response
@Override
public void onExecuteFunction(
        ExecuteAppFunctionRequest request,
        String callingPackage,
        SigningInfo callingPackageSigningInfo,
        CancellationSignal cancellationSignal,
        OutcomeReceiver<ExecuteAppFunctionResponse, AppFunctionException> callback) {

    // Create the document
    Uri documentUri = createDocument(request.getParameters());

    // Build response with URI grant
    GenericDocument result = new GenericDocument.Builder<>("", "", "DocumentResult")
            .setPropertyString(
                    ExecuteAppFunctionResponse.PROPERTY_RETURN_VALUE,
                    documentUri.toString())
            .build();

    // Create URI grant for the caller
    AppFunctionUriGrant uriGrant = new AppFunctionUriGrant.Builder(documentUri)
            .setModeFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            .build();

    callback.onResult(new ExecuteAppFunctionResponse(
            result, Bundle.EMPTY, List.of(uriGrant)));
}
```

### 练习 51-19：带镜像显示（Mirror Display）的计算机控制

```java
// Create a session with a mirror for human observation
ComputerControlSession session = ...; // from callback

// The extension library's MirrorView hosts the mirror inside the agent's own UI
// (it may only be attached to a secure, trusted display).
MirrorView mirrorView = findViewById(R.id.agent_mirror);

// Obtain a platform InteractiveMirror for the session and attach it to the view.
InteractiveMirror mirror = session.createInteractiveMirror(
        a11yEmbeddedConnectionReceiver);

// Let the human take over interactively while the agent watches:
mirror.setInteractive(true);
mirror.resize(720, 1280);

// When done, clean up
mirror.close();
session.close();
```

Android 17 的 `InteractiveMirror` 暴露了 `setInteractive`、`resize`、`updateInsets` 和 `close`；镜像上没有 `sendTouchEvent`。当镜像处于交互状态时，用户的触摸通过镜像表面传递；代理操作仍然通过会话上的 `tap`/`swipe`/`insertText` 执行。

### 练习 51-20：调试常见的应用函数问题

**问题：未找到函数**
```bash
# Check if the target has an AppFunctionService
adb shell dumpsys package com.example.noteapp | grep -A5 "AppFunctionService"

# Check if metadata is indexed
adb shell cmd appsearch query \
    --database "appfunctions-static-metadata" \
    --query "" \
    --namespace "com.example.noteapp"
```

**问题：权限被拒绝**
```bash
# Check if agent has EXECUTE_APP_FUNCTIONS
adb shell dumpsys package com.example.agent | grep EXECUTE_APP_FUNCTIONS

# Check if agent is in allowlist
adb shell cmd app_function list-agents

# Check access state
adb shell cmd app_function get-access-state \
    --agent com.example.agent \
    --target com.example.noteapp
```

**问题：函数已禁用**
```bash
# Check function enabled state in AppSearch
adb shell cmd appsearch query \
    --database "appfunctions-runtime-metadata" \
    --query "" \
    --schema "AppFunctionRuntimeMetadata"

# Re-enable a function
adb shell cmd app_function set-enabled \
    --package com.example.noteapp \
    --function "createNote" \
    --state enabled
```

**问题：服务绑定超时**
```bash
# Check if the service is running
adb shell dumpsys activity services | grep AppFunctionService

# Check for ANR issues
adb shell dumpsys activity anr | grep appfunction

# Enable verbose logging
adb shell setprop log.tag.AppFunctionsServiceCall VERBOSE
adb logcat -s AppFunctionsServiceCall
```

### 练习 51-21：端到端追踪应用函数执行

使用 systrace/perfetto 观察完整流程：

```bash
# Start a perfetto trace capturing binder transactions
adb shell perfetto \
    -c - --txt \
    -o /data/misc/perfetto-traces/appfunctions.perfetto-trace \
    <<EOF
buffers: {
    size_kb: 63488
    fill_policy: RING_BUFFER
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "binder/binder_transaction"
            ftrace_events: "binder/binder_transaction_received"
            atrace_categories: "am"
            atrace_categories: "wm"
        }
    }
}
duration_ms: 10000
EOF

# Trigger an app function execution during the trace
# Then pull and analyze the trace
adb pull /data/misc/perfetto-traces/appfunctions.perfetto-trace .
```
## 总结

本章从高层 SDK API 出发，贯穿系统服务、硬件加速器和隔离进程，追踪了 Android 的 AI 基础设施。

**AppFunctions（应用函数）** 为 AI 智能体调用应用功能引入了标准化机制，并在 Android 17 中通过运行时函数注册、发现/状态/观测 API 以及访问管理框架得到了大幅成熟。该框架使用 `GenericDocument`（来自 AppSearch）作为其线格式，通过分层权限/白名单模型（现在由平台 `AllowlistManager` 提供服务）强制执行访问，并将每一次智能体到应用的交互记录到 statsd。其架构遵循经典的 Android 模式：客户端管理器、AIDL 接口、system_server 实现和远程服务绑定。

**Computer Control（计算机控制）** 使 AI 智能体能够通过虚拟显示器与任意应用交互——启动 Activity、注入触摸/按键事件、捕获屏幕截图以及读取无障碍树。它建立在 VirtualDeviceManager 基础设施之上，并增加了稳定性检测，使智能体知道何时可以执行操作。

**OnDeviceIntelligence（设备端智能）** 提供了双服务架构：OEM 智能服务管理模型权重，而沙箱化的隔离进程执行实际推理。这种隔离保证即使推理代码被攻破，也无法访问网络或文件系统。

**NNAPI** 仍然是硬件加速推理的基础，它提供了一个 C API，通过 `IDevice` HAL 接口将模型分割到 GPU、DSP 和 NPU 加速器上。

**OnDevicePersonalization（设备端个性化）** 在隔离进程中实现使用 TFLite 的联邦学习，将训练数据保留在设备上，同时通过差分隐私和安全聚合生成保护隐私的聚合模型。

**Content Capture（内容捕获）、TextClassifier（文本分类器）和 AppPrediction（应用预测）** 构成了被动智能层——捕获 UI 状态、分类文本实体以及预测应用使用情况，为系统中的智能功能提供支持。

**AppSearch** 提供设备端索引引擎，支撑函数发现、内容搜索和元数据管理。

**AdServices（广告服务）** 展示了隐私沙盒模式：设备端 ML 分类器、沙箱化 SDK 运行时和竞价逻辑，将用户数据保留在本地，同时仍然实现广告功能。

**AiSeal**（Android 17 新增）在受保护虚拟机中托管设备端 AI 负载——推理服务、AI 智能体和个人 AppSearch 数据库——主机无法检查该虚拟机，通过 vsock 暴露主机端的 `AiSealManager.connectService()`，并将虚拟机的每用户加密存储绑定到主机 CE 密钥锁定状态（受保护虚拟机机制详见第 56 章）。

**PersonalContext（个人上下文）**（Android 17 新增）是一个私有计算核心应用，通过 `ContextUnderstanderService` 将捕获的对话、通知和选择转化为可搜索的设备端“记忆”，利用 OnDeviceIntelligence 进行推理，并将结果存储在 AppSearch 中，同时 PCC 沙箱确保原始数据不会离开设备。

所有这些子系统的共同主线是 Android 对**具有进程隔离的设备端智能**的承诺。每个接触用户数据的子系统都在精心限制的进程内运行，具有显式的权限门控，并由 system_server 调解所有跨边界通信。

### 关键源文件

| 文件 | 路径 |
|------|------|
| AppFunctionManager | `frameworks/base/core/java/android/app/appfunctions/AppFunctionManager.java` |
| AppFunctionService | `frameworks/base/core/java/android/app/appfunctions/AppFunctionService.java` |
| AppFunctionManagerServiceImpl | `frameworks/base/services/appfunctions/java/com/android/server/appfunctions/AppFunctionManagerServiceImpl.java` |
| IAppFunctionManager.aidl | `frameworks/base/core/java/android/app/appfunctions/IAppFunctionManager.aidl` |
| IAppFunctionService.aidl | `frameworks/base/core/java/android/app/appfunctions/IAppFunctionService.aidl` |
| ComputerControlSession | `frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSession.java` |
| ComputerControlExtensions | `frameworks/base/libs/computercontrol/src/com/android/extensions/computercontrol/ComputerControlExtensions.java` |
| OnDeviceIntelligenceManager | `frameworks/base/packages/NeuralNetworks/framework/platform/java/android/app/ondeviceintelligence/OnDeviceIntelligenceManager.java` |
| OnDeviceSandboxedInferenceService | `frameworks/base/packages/NeuralNetworks/framework/platform/java/android/service/ondeviceintelligence/OnDeviceSandboxedInferenceService.java` |
| OnDeviceIntelligenceManagerService | `frameworks/base/packages/NeuralNetworks/service/platform/java/com/android/server/ondeviceintelligence/OnDeviceIntelligenceManagerService.java` |
| NNAPI IDevice | `packages/modules/NeuralNetworks/common/types/include/nnapi/IDevice.h` |
| NeuralNetworks.cpp | `packages/modules/NeuralNetworks/runtime/NeuralNetworks.cpp` |
| Manager.cpp (NNAPI) | `packages/modules/NeuralNetworks/runtime/Manager.cpp` |
| IsolatedTrainingService | `packages/modules/OnDevicePersonalization/federatedcompute/src/com/android/federatedcompute/services/training/IsolatedTrainingService.java` |
| ContentCaptureManager | `frameworks/base/core/java/android/view/contentcapture/ContentCaptureManager.java` |
| TextClassifierService | `frameworks/base/core/java/android/service/textclassifier/TextClassifierService.java` |
| AppPredictionManager | `frameworks/base/core/java/android/app/prediction/AppPredictionManager.java` |
| AppSearchManager | `packages/modules/AppSearch/framework/java/android/app/appsearch/AppSearchManager.java` |
| TopicsManager | `packages/modules/AdServices/adservices/framework/java/android/adservices/topics/TopicsManager.java` |
| ComputerControlSessionParams | `frameworks/base/core/java/android/companion/virtual/computercontrol/ComputerControlSessionParams.java` |
| InteractiveMirror | `frameworks/base/core/java/android/companion/virtual/computercontrol/InteractiveMirror.java` |
| ComputerControlSessionImpl | `frameworks/base/services/companion/java/com/android/server/companion/virtual/computercontrol/ComputerControlSessionImpl.java` |
| AppFunctionException | `frameworks/base/core/java/android/app/appfunctions/AppFunctionException.java` |
| AppInteractionAttribution | `frameworks/base/core/java/android/app/AppInteractionAttribution.java` |
| AppFunction (runtime) | `frameworks/base/core/java/android/app/appfunctions/AppFunction.java` |
| AppFunctionManagerService | `frameworks/base/services/appfunctions/java/com/android/server/appfunctions/AppFunctionManagerService.java` |
| SystemAppFunctionAllowlistReader | `frameworks/base/services/appfunctions/java/com/android/server/appfunctions/allowlist/SystemAppFunctionAllowlistReader.java` |
| MultiUserDynamicAppFunctionRegistry | `frameworks/base/services/appfunctions/java/com/android/server/appfunctions/dynamic/MultiUserDynamicAppFunctionRegistry.java` |
| AppFunctionAccessService | `frameworks/base/services/permission/java/com/android/server/permission/access/appfunction/AppFunctionAccessService.kt` |
| AllowlistManager | `frameworks/base/core/java/android/os/allowlist/AllowlistManager.java` |
| ExecuteAppFunctionRequest | `frameworks/base/core/java/android/app/appfunctions/ExecuteAppFunctionRequest.java` |
| ExecuteAppFunctionResponse | `frameworks/base/core/java/android/app/appfunctions/ExecuteAppFunctionResponse.java` |
| SafeOneTimeCallback | `frameworks/base/core/java/android/app/appfunctions/SafeOneTimeExecuteAppFunctionCallback.java` |
| RemoteServiceCallerImpl | `frameworks/base/services/appfunctions/java/com/android/server/appfunctions/RemoteServiceCallerImpl.java` |
| CallerValidatorImpl | `frameworks/base/services/appfunctions/java/com/android/server/appfunctions/CallerValidatorImpl.java` |
| MetadataSyncAdapter | `frameworks/base/services/appfunctions/java/com/android/server/appfunctions/MetadataSyncAdapter.java` |
| Extension ComputerControlSession | `frameworks/base/libs/computercontrol/src/com/android/extensions/computercontrol/ComputerControlSession.java` |
| Extension AutomatedPackageListener | `frameworks/base/libs/computercontrol/src/com/android/extensions/computercontrol/AutomatedPackageListener.java` |
| GenericDocument | `packages/modules/AppSearch/framework/java/external/android/app/appsearch/GenericDocument.java` |
| AppSearchImpl | `packages/modules/AppSearch/service/java/com/android/server/appsearch/external/localstorage/AppSearchImpl.java` |
| ContentCaptureService | `frameworks/base/core/java/android/service/contentcapture/ContentCaptureService.java` |
| CustomAudienceManager | `packages/modules/AdServices/adservices/framework/java/android/adservices/customaudience/CustomAudienceManager.java` |
| TopicsWorker | `packages/modules/AdServices/adservices/service-core/java/com/android/adservices/service/topics/TopicsWorker.java` |
| Manager.h (NNAPI) | `packages/modules/NeuralNetworks/runtime/Manager.h` |
| IDevice.h (NNAPI HAL) | `packages/modules/NeuralNetworks/common/types/include/nnapi/IDevice.h` |
| FederatedComputeJobManager | `packages/modules/OnDevicePersonalization/federatedcompute/src/com/android/federatedcompute/services/scheduling/` |
| AiSealManager | `frameworks/base/core/java/android/aiseal/AiSealManager.java` |
| IAiSealHostService.aidl | `frameworks/base/core/java/android/aiseal/IAiSealHostService.aidl` |
| AiSealException | `frameworks/base/core/java/android/aiseal/AiSealException.java` |
| aiseal.aconfig | `frameworks/base/core/java/android/aiseal/aiseal.aconfig` |
| AiSealSystemService | `frameworks/base/services/aiseal/java/com/android/server/aiseal/AiSealSystemService.java` |
| AiSeal host service (Rust) | `frameworks/native/services/aisealhostservice/src/main.rs` |
| AiSeal config (protected_vm) | `frameworks/native/services/aisealhostservice/src/config.rs` |
| IAiSealInternalService.aidl | `frameworks/native/services/aisealhostservice/aidl/com/android/internal/aiseal/IAiSealInternalService.aidl` |
| aisealhostservice.rc | `frameworks/native/services/aisealhostservice/aisealhostservice.rc` |
| PersonalContext AndroidManifest | `packages/apps/PersonalContext/AndroidManifest.xml` |
| ChatUnderstanderService | `packages/apps/PersonalContext/src/com/android/personalcontext/understander/ChatUnderstanderService.kt` |
| ContextUnderstanderService (framework) | `frameworks/base/core/java/android/service/personalcontext/understander/ContextUnderstanderService.java` |
| MemoryIndexManager | `packages/apps/PersonalContext/src/com/android/personalcontext/storage/appsearch/MemoryIndexManager.kt` |
| MemorySearchAgentImpl | `packages/apps/PersonalContext/src/com/android/personalcontext/search/MemorySearchAgentImpl.kt` |
| personal_context.aconfig | `packages/apps/PersonalContext/aconfig/personal_context.aconfig` |

### 关键术语表

| 术语 | 定义 |
|------|------|
| **智能体（Agent）** | 驱动其他应用的 AI 应用（例如，助手） |
| **目标（Target）** | 通过 AppFunctionService 暴露功能的应用 |
| **函数标识符（Function Identifier）** | 唯一标识包内应用函数的字符串 |
| **GenericDocument** | AppSearch 的通用文档类型，用作 AppFunctions 的线格式 |
| **特征（Feature）** | OnDeviceIntelligence 中的 ML 模型能力（例如，文本生成） |
| **时段（Epoch）** | Topics API 中收集主题数据的时间段（约 1 周） |
| **自定义受众（Custom Audience）** | FLEDGE/受保护受众中的用户兴趣组 |
| **可信显示器（Trusted Display）** | 允许输入注入的虚拟显示器（Computer Control） |
| **隔离进程（Isolated Process）** | 没有网络、存储或内容提供器访问权限的 Android 进程 |
| **功能级别（Feature Level）** | NNAPI 版本标识符，指示支持的操作 |
| **突发执行（Burst Execution）** | 重复使用同一编译模型进行推理的 NNAPI 机制 |
| **稳定性信号（Stability Signal）** | Computer Control 通知 UI 已稳定的信号 |
| **访问标志（Access Flags）** | 跟踪 AppFunction 访问如何被授予/拒绝的位掩码 |
| **白名单（Allowlist）** | 允许作为 AppFunction 智能体的已签名包集合，由平台 `AllowlistManager` 提供服务 |
| **安全聚合（Secure Aggregation）** | 聚合更新而不泄露个体的加密协议 |
| **差分隐私（Differential Privacy）** | 通过噪声掩盖个体贡献的数学保证 |