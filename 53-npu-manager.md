# 第 53 章：NPU 管理器（NPU Manager）

现代手机都配备了一颗神经处理单元（Neural Processing Unit, NPU）：一种固定功能加速器，能够运行设备端语音、视觉和生成模型背后的矩阵乘法，其效率远高于 CPU 或 GPU。在 Android 17 之前，平台并未规定谁可以使用它。应用直接加载自己的模型，映射权重，然后将工作交给供应商的 NPU 驱动。当两个应用同时希望驻留一个数 GB 的模型时，它们会在一个固定内存池中直接冲突，失败者要么遇到内存耗尽错误，要么被静默驱逐。没有优先级，没有准入控制，也没有共享的“此缓冲区保存模型权重，请保护它”的概念。

Android 17 引入了 **NPU 管理器（NPU Manager）**：一个新的主线 APEX 模块（`com.android.npumanager`）以及一个配套的供应商 HAL（`android.hardware.npu`），两者共同将 NPU 转变为一个受管理的多租户资源。应用不再可以随时加载模型；它们需要*询问* NPU 管理器是否可取，而服务会根据可插拔策略、请求应用的优先级以及内存预算来回答。新的 Rust NDK 为原生 AI 运行时提供了分配受保护 NPU 缓冲区的方法，而一个新的内核原语 `/dev/wrapfd` 则作为这些缓冲区的支撑，使得即使文件描述符在进程之间传递，其内存保护状态也能由内核强制执行。

本章将自上而下地讲解该模块：为何它在 17 中是新的；APEX 及其模块 SDK 的结构；模型加载准入控制状态机及其三种策略；与 HAL 共享的优先级模型；Rust NDK 缓冲区表面；`android.hardware.npu` v1 协定；以及 `libwrapfd` 如何强制执行缓冲区保护。

---
## 53.1 为什么需要管理器，为什么需要模块

### 53.1.1 问题：不受管理的共享加速器

NPU 拥有少量专用（或预留）内存和单一命令队列。仅一个大语言模型的权重就可能达到 1-2 GB。如果前台助手应用和后台照片分类器都试图将模型常驻内存，设备将耗尽 NPU 可访问内存，供应商驱动会根据它看到请求的顺序来随机拒绝其中之一。平台中没有机制表明前台助手应该优先，或者后台任务应被要求先礼貌地释放其模型。

NPU Manager 正是为了填补这一缺失的层级。它**不**自行执行推理，也不取代供应商 NPU 驱动。它是一个位于应用与硬件之间的仲裁与记账服务：它决定模型*何时*可以加载，在压力下*谁的*模型被逐出，以及保存这些模型的缓冲区*如何*分配和保护。

### 53.1.2 为什么作为主线模块发布

将管理器打包为可更新的 APEX，而不是固化在平台映像中，使得 Google 可以在年度 OS 发布之外独立迭代准入控制策略：加载策略、预算启发式算法以及 NDK 都可以通过模块更新来修改。该 APEX 在 `packages/modules/NpuManager/apex/Android.bp` 中定义为 `com.android.npumanager`，并带有 `min_sdk_version: "36"`，且经过双重开关控制：

- 构建时发布标志 `RELEASE_NPUMANAGER_MODULE` 决定是否构建 APEX、其 bootclasspath 片段、其 systemserver 片段及其模块 SDK。APEX 中的每个 Soong 模块将其 `enabled:` 字段包装在 `select(release_flag("RELEASE_NPUMANAGER_MODULE"), ...)` 中。
- 运行时 aconfig 标志 `npumanager_enabled`（命名空间 `machine_learning`，声明在 `packages/modules/NpuManager/flags/npumanager_flags.aconfig` 中）通过 `@FlaggedApi` 控制框架 API 表面，并决定服务是否连接到 HAL。

APEX 在两个类路径层级贡献代码，这两者都在 `apex/Android.bp` 中可见：一个携带框架库 `framework-npumanager` 的 `bootclasspath_fragment`（`com.android.npumanager-bootclasspath-fragment`），和一个携带服务 `service-npumanager` 的 `systemserverclasspath_fragment`。这是暴露框架端 `@SystemApi` 并在 `system_server` 内部运行逻辑的模块的标准拆分方式。

### 53.1.3 其自身的模块 SDK

因为供应商和其他模块代码需要针对管理器的接口进行编译，同一个 `apex/Android.bp` 定义了一个模块 SDK：

```
// Source: packages/modules/NpuManager/apex/Android.bp
sdk {
    enabled: select(release_flag("RELEASE_NPUMANAGER_MODULE"), {
        true: true,
        false: false,
    }),
    name: "npumanager-module-sdk",
    apexes: [
        "com.android.npumanager",
    ],
}
```

发布 `npumanager-module-sdk` 使得 `com.android.npumanager` 成为一个自包含、可独立构建的模块：消费者快照该 SDK 并针对导出的类路径片段进行编译，而不是针对实时源码树。

### 53.1.4 各部分及其连接方式

下图展示了 NPU Manager 的主要组件以及每个组件所处的边界。

```mermaid
flowchart TB
    subgraph App["App process"]
        API["NpuManager<br/>(@SystemApi framework class)"]
        NDK["Rust NDK<br/>(ANpuBuffer / ANpuManager_AllocRequest)"]
    end
    subgraph SS["system_server (service-npumanager)"]
        Svc["NpuManagerServiceImpl<br/>(INpuManagerService.Stub)"]
        Policy["NpuModelLoadingPolicy<br/>(StatusQuo | TurnTaking | Budget)"]
        Prio["PriorityManager"]
        Alloc["NpuAllocator<br/>(INpuAllocator.Stub)"]
    end
    subgraph Kern["Kernel"]
        Wrap["/dev/wrapfd driver"]
        Heap["/dev/dma_heap"]
    end
    subgraph Vendor["Vendor process"]
        HAL["android.hardware.npu<br/>(IScheduling HAL v1)"]
    end

    API -->|"canLoadModel() / setPolicy()"| Svc
    NDK -->|"getBuffers() / loadFileSegmentToBuffer()"| Alloc
    Svc --> Policy
    Policy --> Prio
    Svc --> Alloc
    Prio <-->|"SchedulingConfig / WorkInfo callbacks"| HAL
    Alloc -->|"dmabuf_heap_alloc2()"| Heap
    Alloc -->|"wrapfd_wrap() / wrapfd_load()"| Wrap
```
## 53.2 框架表面（The Framework Surface）

### 53.2.1 NpuManager 系统服务

应用通过 `NpuManager` 类（`packages/modules/NpuManager/framework/java/android/npumanager/NpuManager.java`）访问管理器，它是一个在 `Context.NPU_SERVICE`（字符串 `"npu"`）下注册的 `@SystemApi`。整个类受 `@FlaggedApi(Flags.FLAG_NPUMANAGER_ENABLED)` 保护。该类是 binder 接口 `INpuManagerService` 的轻量客户端；框架在 `NpuManagerFrameworkInitializer.registerServiceWrappers()` 中通过 `SystemServiceRegistry.registerContextAwareService(Context.NPU_SERVICE, ...)` 注册它。

binder 合同很小，且有意地 *不* 是“运行我的模型”接口。来自 `packages/modules/NpuManager/framework/java/android/npumanager/INpuManagerService.aidl`：

```java
// Source: framework/java/android/npumanager/INpuManagerService.aidl
interface INpuManagerService {
    void canLoadModel(in ModelLoadRequestParcelable request, in IModelLoadCallback callback);
    void cancelModelLoad(in ModelLoadRequestParcelable request);
    void notifyModelLoaded(in ModelLoadRequestParcelable request);
    void notifyModelUnloaded(in ModelLoadRequestParcelable request);
    void setPolicy(int policy, in PersistableBundle policyParams);

    /** For memory management. */
    INpuAllocator createAllocator(INpuAllocatorCallback callback);
}
```

其中三个是 *准入控制*（`canLoadModel`、`cancelModelLoad`、`setPolicy`），两个是应用必须发回的 *诚实性* 通知（`notifyModelLoaded`、`notifyModelUnloaded`），一个返回 *内存管理* 分配器（`createAllocator`）。模型管理调用需要 `android.Manifest.permission.ACCESS_NPU_MODEL_MANAGER_API` 权限，由 `NpuManagerServiceImpl` 手动强制检查。

### 53.2.2 请求、大小和优先级

应用使用 `ModelLoadRequest`（`framework/java/android/npumanager/ModelLoadRequest.java`）描述模型，该请求通过 ID、粗略大小桶和优先级构建。大小不是字节数，而是三个桶之一。`NpuModelSize` 枚举（`framework/java/android/npumanager/NpuModelSize.aidl`）使用裸的、无前缀的名称定义它们（`LESS_THAN_1GB`、`BETWEEN_1GB_AND_2GB`、`GREATER_THAN_2G`）；`NpuManager` 将它们重新导出为带前缀的常量：

- `NPU_MODEL_SIZE_LESS_THAN_1GB`（`NpuModelSize.LESS_THAN_1GB`）
- `NPU_MODEL_SIZE_BETWEEN_1GB_AND_2GB`（`NpuModelSize.BETWEEN_1GB_AND_2GB`）
- `NPU_MODEL_SIZE_GREATER_THAN_2G`（`NpuModelSize.GREATER_THAN_2G`）

模型优先级是请求本身上的双值桶：`NPU_MODEL_PRIORITY_NORMAL` 与 `NPU_MODEL_PRIORITY_BACKGROUND`。这不同于服务从 `ActivityManager` 重要性（涵盖于 53.4）推导出的细粒度 0-1000 UID 优先级，也不同于 NDK 端的缓冲区优先级。该模块中存在三种不同的优先级概念；阅读代码时保持它们的区分很重要。

### 53.2.3 异步准入协议

`canLoadModel()` 不会返回是/否。应用传递一个回调，服务稍后通过 `IModelLoadCallback` 回答，可能多次回答，该回调在框架侧由 `NpuManager.ModelLoadCallbackWrapper` 包装。状态值在 `NpuManager` 上定义：

- `NPU_MODEL_LOAD_STATUS_CAN_LOAD_NOW` (0)：立即加载。
- `NPU_MODEL_LOAD_STATUS_WAIT_FOR_UNLOAD` (1)：服务正在为你释放内存；等待后续通知。
- `NPU_MODEL_LOAD_STATUS_NOT_PRIORITIZED` (2)：你的优先级较低；不要加载。

加载后，应用有义务调用 `notifyModelLoaded()`，并在完成时（或当通过回调的 `onRequestUnloadModel()` 被要求时）调用 `notifyModelUnloaded()`。终端回调 `onModelLoadRequestComplete()` 传递 `NPU_MODEL_LOAD_REQUEST_STATUS_CANCELLED` (3) 或 `NPU_MODEL_LOAD_REQUEST_STATUS_COMPLETE` (4)，此后该请求不再收到进一步更新。

由策略驱动的应用请求所经历的状态机：

```mermaid
stateDiagram-v2
    [*] --> PendingLoad : canLoadModel
    PendingLoad --> Loaded : CAN_LOAD_NOW then notifyModelLoaded
    PendingLoad --> NotPrioritized : NOT_PRIORITIZED
    PendingLoad --> WaitForUnload : WAIT_FOR_UNLOAD
    WaitForUnload --> Loaded : CAN_LOAD_NOW then notifyModelLoaded
    NotPrioritized --> PendingLoad : higher-priority slot frees up
    Loaded --> Unloading : onRequestUnloadModel
    Unloading --> [*] : notifyModelUnloaded then COMPLETE
    PendingLoad --> [*] : cancelModelLoad then CANCELLED
    NotPrioritized --> [*] : cancelModelLoad then CANCELLED
```
## 53.3 接纳控制与三种策略

服务实现（`packages/modules/NpuManager/service/java/com/android/server/npumanager/NpuManagerServiceImpl.java`）持有一个单独的`NpuModelLoadingPolicy`，并将每次`canLoadModel`、`notifyModelLoaded`、`notifyModelUnloaded`和`cancelModelLoad`直接转发给它。`setPolicy()`通过一个基于三个策略常量的 switch 语句在运行时切换策略对象。`NpuModelLoadingPolicy`是抽象基类；有三个具体实现。

### 53.3.1 StatusQuo：无仲裁

`StatusQuoModelLoadingPolicy`（`service/java/com/android/server/npumanager/StatusQuoModelLoadingPolicy.java`）是默认策略，它“模拟了引入 NpuManager 之前的行为”。它的`canLoadModel()`立即对所有调用者回答`CAN_LOAD_NOW`，仅跟踪回调以便在取消/卸载时可以触发`onModelLoadRequestComplete()`。当策略未被更改时，它是保留 pre-17 行为的旁路。

### 53.3.2 Budget：加权上限内的多模型

`BudgetModelLoadingPolicy`（`service/java/com/android/server/npumanager/BudgetModelLoadingPolicy.java`）是真正的仲裁器。它为每个模型大小分配一个**权重（weight）**，并允许并发加载，只要加载中和待处理的模型的权重总和保持在最大预算内。默认权重将小/中/大型模型映射到 1/2/4：

```java
// Source: service/java/com/android/server/npumanager/BudgetModelLoadingPolicy.java
private static final Map<Integer, Integer> DEFAULT_MODEL_WEIGHTS =
        Map.of(
                NPU_MODEL_SIZE_LESS_THAN_1GB, 1,
                NPU_MODEL_SIZE_BETWEEN_1GB_AND_2GB, 2,
                NPU_MODEL_SIZE_GREATER_THAN_2G, 4);
```

每个尺寸的权重和上限都可以通过传递给`setPolicy()`的`PersistableBundle`进行配置，键为`NpuManager.KEY_MODEL_SIZE_WEIGHTS`和`NpuManager.KEY_MAX_BUDGET`。当新请求会超出预算时，策略首先遍历“最不重要”的 UID（`getLeastImportantUids()`），对于任何不优于调用者的 UID，它要求这些模型卸载（如果已加载）或取消它们（如果仍待处理），直到释放足够的预算。如果调用者无法赢得该竞争，它将获得`NOT_PRIORITIZED`；如果正在为它卸载模型，它将获得`WAIT_FOR_UNLOAD`。当模型最终卸载时，`evaluateAndLoadHighestPriorityModels()`会重新运行整个排序并通知下一个获胜者。

值得注意两个打破平局的规则，因为它们影响了公平性。当两个 UID 具有相同的重要性时，优先选择那些最近未完成工作的 UID（记录在`mTimeUidLastCompleted`中，由`handleWorkEnded()`打时间戳），并且该策略为每个调用 UID 注册一个 binder 死亡接收器，以便崩溃客户端的模型被回收并重新评估预算。

### 53.3.3 TurnTaking：一次只有一个模型

`TurnTakingModelLoadingPolicy`（`service/java/com/android/server/npumanager/TurnTakingModelLoadingPolicy.java`）是预算策略的一个薄子类，它最清楚地展示了预算机制的通用性：它将每个尺寸的权重设置为 1，最大预算设置为 1。

```java
// Source: service/java/com/android/server/npumanager/TurnTakingModelLoadingPolicy.java
super(
        priorityManager,
        Map.of(
                NPU_MODEL_SIZE_LESS_THAN_1GB, 1,
                NPU_MODEL_SIZE_BETWEEN_1GB_AND_2GB, 1,
                NPU_MODEL_SIZE_GREATER_THAN_2G, 1),
        1);
```

预算为 1 且每个模型成本为 1，因此一次只能驻留一个模型；最高优先级的 UID 占据该槽位，而更高重要性的 UID 会抢占它。预算策略的驱逐和重新评估逻辑完成了所有工作。

预算/轮流情况下的接纳决策，端到端：

```mermaid
flowchart TB
    Req["canLoadModel(request)"] --> Fit{"weight fits in<br/>available budget?"}
    Fit -->|"yes"| Now["CAN_LOAD_NOW"]
    Fit -->|"no"| Scan["walk least-important UIDs"]
    Scan --> Win{"can free enough<br/>budget from lower<br/>or equal UIDs?"}
    Win -->|"no"| NotPrio["NOT_PRIORITIZED"]
    Win -->|"yes, models loaded"| Unload["ask those models to unload"]
    Unload --> Wait["WAIT_FOR_UNLOAD"]
    Wait --> Eval["on unload: evaluateAndLoadHighestPriorityModels()"]
    Eval --> Now
```
## 53.4 优先级与 HAL 桥接（Priorities and the HAL Bridge）

### 53.4.1 优先级管理器（PriorityManager）与 0-1000 标度

策略对 UID 进行排序，但原始优先级数字来源于`PriorityManager`（`service/java/com/android/server/npumanager/PriorityManager.java`）。它监听`ActivityManager.OnUidImportanceListener`，并将进程重要性映射到每个 UID 的优先级上，该优先级的标度由 HAL 的 Parcelable 类型 `SchedulingConfig` 定义：`MIN_PRIORITY = 0` 表示**最高**优先级，`MAX_PRIORITY = 1000` 表示最低优先级。系统 UID 和 root UID 被固定为静态优先级 100。未知 UID 被视为 `MAX_PRIORITY`。

NDK 缓冲区优先级（0-1000，默认 500）和 HAL 的 `WorkInfo.jobPriority` 使用相同的标度，因此整个模块使用同一种优先级语言，其中 0 表示“最重要”。

### 53.4.2 应用功能门控（Feature-gating apps）

`PriorityManager` 还强制实施一项新的平台要求：应用必须声明 `PackageManager.FEATURE_NEURAL_PROCESSING_UNIT` 特性才能获得 NPU 访问权限。对于目标为 Android 17（`Build.VERSION_CODES.CINNAMON_BUN`）但未声明该特性的应用，当 `npumanager_block_missing_feature` 标志开启时，管理器会设置 `SchedulingConfig.hasDirectAccess = false`（当该标志关闭时，会记录一条警告，提示访问“即将被阻止”）。此操作通过一个 `NpuPackageMonitor` 针对每个软件包进行跟踪，该监控器会对安装、移除和修改事件做出响应。

### 53.4.3 安卓硬件 NPU HAL v1 契约（The android.hardware.npu HAL v1 contract）

厂商侧是一个新的 AIDL HAL，位于 `hardware/interfaces/npu/aidl/android/hardware/npu/`，版本号为 v1（冻结的快照存放在 `aidl_api/android.hardware.npu/1/` 下）。它特意不是一个“执行推理”接口；HAL 的 `README.md` 指出，运行工作仍通过厂商 SDK 完成；HAL 纯粹关乎*优先级与观察*。

`NpuManagerServiceImpl` 通过 `ServiceManager.waitForDeclaredService(IScheduling.DESCRIPTOR + "/default")` 连接到 `IScheduling`（`IScheduling.aidl`）。它包含三个方法：

- `setSchedulingConfigs(SchedulingConfig[])` 替换整个优先级表。
- `updateSchedulingConfigs(SchedulingConfig[])` 增量式地插入或更新条目。
- `setCallback(ISchedulingCallback)` 注册管理器的观察者。

`SchedulingConfig`（`SchedulingConfig.aidl`）包含 `uid`、其 `priority`、`hasDirectAccess` 以及 `canAttributeOtherUid`（中间服务是否可代表另一个应用提交工作）。NPU 应*尽力*先运行编号较小的优先级。

反向方向是 `ISchedulingCallback`（`ISchedulingCallback.aidl`），这是一个 `oneway` 接口，HAL 通过它报告 NPU 活动：

- `onWorkRequested(WorkInfo)`
- `onWorkStarted(WorkInfo, StartReason)`，其中 `StartReason` 为 `INITIAL` 或 `RESUMED`
- `onWorkEnded(WorkInfo, EndReason)`，其中 `EndReason` 为以下之一：`CANCELLED_USER`、`CANCELLED_SYSTEM`、`PAUSED`、`FAILED`、`COMPLETED`

这些事件会通过 `DEBOUNCE_DURATION_MS = 50` 进行去抖。`WorkInfo`（`WorkInfo.aidl`）描述了一个 NPU 工作单元：一个单调递增的 `id`、一个可选的 `groupId`（一个 `Uuid`，用于关联属于同一更大推理任务的不同推理）、请求方的 `uid`、用于归属工作的 `originalUid`、一个 `jobPriority`，以及一个组合的 `effectivePriority`（UID 优先级加上作业优先级，最高可达 `MAX_PRIORITY * 2`）。

在 `NpuManagerServiceImpl` 中，`onWorkRequested` 流入 `PriorityManager.handleWorkRequested()`（因此新出现的 UID 会被赋予优先级），而 `onWorkEnded` 流入当前活动策略的 `handleWorkEnded()`（以便预算策略能更新公平时间戳并重新评估）。该连接具有自愈能力：服务通过 `linkToDeath` 关联 HAL 的 Binder，若厂商进程死亡，会在 `ensureHalService()` 中重新连接。

服务与 HAL 之间的控制与观察循环：

```mermaid
sequenceDiagram
    participant AM as ActivityManager
    participant PM as PriorityManager
    participant HAL as IScheduling (vendor)
    participant CB as ISchedulingCallback
    participant Pol as NpuModelLoadingPolicy

    AM->>PM: onUidImportance(uid, importance)
    PM->>HAL: updateSchedulingConfigs([SchedulingConfig])
    HAL-->>CB: onWorkRequested(WorkInfo)
    CB->>PM: handleWorkRequested(WorkInfo)
    HAL-->>CB: onWorkStarted(WorkInfo, INITIAL)
    HAL-->>CB: onWorkEnded(WorkInfo, COMPLETED)
    CB->>Pol: handleWorkEnded(WorkInfo, COMPLETED)
    Pol->>Pol: evaluateAndLoadHighestPriorityModels()
```
## 53.5 Rust NDK 与 ANpuBuffer

### 53.5.1 原生分配接口（native allocation surface）

原生 AI 运行时（实际映射模型权重的类型）使用 C NDK，该 NDK 声明在 `packages/modules/NpuManager/ndk/include/android/npumanager/buffer.h` 中。不透明句柄（opaque handle）是 `ANpuBuffer`；分配请求在 `ANpuManager_AllocRequest` 上构建。此头文件背后的实现是 **Rust**：`ndk/Android.bp` 构建 `libnpumanager_rust`（crate 根为 `buffer_impl.rs`），并将其包装在共享库 `libcom.android.npumanager.so` 中，该共享库随 APEX 一起发布。由于 `libandroid.so` 可能在 APEX 就绪之前被加载，因此公共入口点通过惰性 `dlopen()` 垫片（`ndk/npumanager_dlopen.h` / `.cpp`）到达。

请求由以下参数指定：

- `ANpuManager_AllocRequest_setDeviceNumber()` — 指定哪个 NPU（供应商不透明，必须非负）。
- `ANpuManager_AllocRequest_setBufferType()` — 取值为 `ANPUBUFFER_TYPE_*` 之一：`MODEL_EXECUTABLE`、`MODEL_WEIGHTS`、`CACHE`、`AUXILIARY`（输入/输出缓冲区使用 `AHardwareBuffer` 替代）。
- `ANpuManager_AllocRequest_setSize()`、`setBufferPriority()`（0-1000 范围，默认 `ANPUBUFFER_PRIORITY_DEFAULT = 500`）以及 `setProtectionFlags()`（默认 `PROT_READ`）。
- `ANpuManager_AllocRequest_setFileSegmentToLoad()` — 可选地包含文件 fd 及偏移量，以便管理器直接将权重加载到缓冲区中。
- `setCookie()`、`setOnAlloc()`、`setOnPreempt()` — 回调连线（callback wiring）。

所有入口点均为 `__INTRODUCED_IN(37)`。分配是异步的：`ANpuManager_allocAsync()` 接受一批请求，结果通过每个请求的 `ANpuManager_AllocCallback` 返回。分配完成后，缓冲区通过 `ANpuBuffer_map()` / `ANpuBuffer_unmap()`（类似 mmap，但 prot 必须是分配时固定的保护标志的子集）、`ANpuBuffer_setPriority()` 及 `ANpuBuffer_loadAsync()`（用于事后流式传输文件段）使用。每个缓冲区，即便是被抢占的，都必须通过 `ANpuBuffer_free()` 释放。

### 53.5.2 缓冲区状态机（buffer state machine）

Rust 客户端（`ndk/npu_buffer_state.rs`）通过一个反映异步服务响应的小型状态机跟踪每个缓冲区。缓冲区起始状态为 **Allocating**，当服务返回其 fd 时变为 **Allocated**（若分配失败则变为 **Gone**），在 `ANpuBuffer_loadAsync()` 期间进入 **Loading** 状态，完成后回到 **Allocated**，并可在任意时刻因抢占而强制变为 **Gone**。状态转换直接编码在 `NpuBufferState` 中：

```mermaid
stateDiagram-v2
    [*] --> Allocating : allocAsync
    Allocating --> Allocated : onGetBuffer with fd
    Allocating --> Gone : onGetBuffer error or preempt
    Allocated --> Loading : loadAsync
    Loading --> Allocated : onLoad
    Allocated --> Gone : onNotifyPreempted
    Loading --> Gone : onNotifyPreempted
    Gone --> [*] : ANpuBuffer_free
```

抢占是 NDK 的驱逐信号（eviction signal）：服务调用 `INpuAllocatorCallback.onNotifyPreempted()`，客户端将缓冲区推进到 `Gone`，然后触发可选的 `ANpuManager_PreemptCallback`。之后，任何 `ANpuBuffer_map()` 都会因 `errno == ENOENT` 而失败，因为内核已清除底层缓冲区（参见 53.6）。

### 53.5.3 分配器的 Binder 路径（allocator binder path）

在 C API 之下，Rust 客户端通过 `INpuAllocator`（`framework/java/android/npumanager/INpuAllocator.aidl`）与服务通信，该接口从 `INpuManagerService.createAllocator()` 获得。客户端侧（`ndk/npu_allocator_client.rs`）将请求批处理为 `getBuffers()`，检查 `isSupported()`，通过 `putBuffers()` 返回缓冲区，通过 `setPriority()` 调整缓冲区优先级，并通过 `loadFileSegmentToBuffer()` 流式传输数据。回复通过 `INpuAllocatorCallback`（`onGetBuffer`、`onLoad`、`onNotifyPreempted`）异步返回。分配器的服务端实现是 `NpuAllocator`（`service/java/com/android/server/npumanager/NpuAllocator.java`），它是一个 `INpuAllocator.Stub`，在后台线程池中执行实际的堆分配和包装。
## 53.6 libwrapfd 与缓冲区保护

### 53.6.1 /dev/wrapfd 原语

NPU 管理器分发的缓冲区并非普通的 `dma_heap` 分配；它们经过了*包装*，以便内核可以强制执行它们的映射方式和所有权。这是 `libwrapfd`（`system/memory/libwrapfd`）的职责，它是一个新的 Rust 库和 LLNDK 共享库，基于新的 `/dev/wrapfd` 内核驱动程序。它被构建为 `rust_library`（`libwrapfd_rust`）和 `cc_library_shared`（`libwrapfd`），并且对 `com.android.npumanager` 是 `apex_available` 的（`system/memory/libwrapfd/rust/Android.bp`）。

`libwrapfd` 接受一个现有的 fd（此处为 dma-buf）并返回一个新的 *wrapfd*，该 wrapfd 委托给原来的 fd，但增加了保护状态。核心操作是 `WrapfdDriver::wrap(fd, prot)`（`system/memory/libwrapfd/rust/lib.rs`），它将包装后的 fd 固定到 `PROT_NONE` 或 `PROT_READ`/`PROT_WRITE` 组合的保护掩码上。此后，内核会约束缓冲区的映射方式。其他操作包括：

- `acquire_ownership()` / `release_ownership()` — 当拥有者修改缓冲区时独占所有权；RAII 类型 `WrapfdOwnershipGuard` 在析构时释放。
- `load(wrapfd, file, file_offset, buf_offset, len)` — 将文件段通过 DMA 传输到缓冲区；需要所有权和页对齐的偏移量。
- `rewrap(prot)` — 将底层缓冲区移至具有不同保护掩码的新包装中。
- `allow_guests()` / `prohibit_guests()` — 控制非拥有者进程是否可以映射该缓冲区。
- `empty()` — 释放包装后的缓冲区；这会导致被抢占的缓冲区后续映射失败。

头文件 `system/memory/libwrapfd/rust/include/wrapfd.h` 记录了 C 层面接口以及 `wrapfd_get_state()` 报告的 `WrapfdState` 枚举（`EMPTY`、`RDONLY`、`RDWR`）。

### 53.6.2 分配、包装、加载

`NpuAllocator` 在其 JNI 层（`service/jni/com_android_server_npumanager_NpuAllocator.rs`，crate `libnpumanager_service_jni`）中将 dma-buf 堆、`libwrapfd` 和缓冲区类型绑定在一起。在 Java 端称为 `allocWrapLoad` 的一个缓冲区的序列如下：

1. 根据设备 DMA-buf 堆配置（`nativeGetHeapName`）通过 `(deviceNumber, bufferType)` 选择一个 DMA-buf 堆，以便不同的 NPU 和缓冲区类型可以映射到不同的堆。
2. 使用 `BufferAllocator::alloc()` 在该堆上分配，并以调试目的命名（`npubuf-<pid>-<appReqId>`）。
3. 使用请求的保护标志对 dma-buf 执行 `WrapfdDriver::wrap()`。
4. 如果请求了文件段，则使用 `WrapfdOwnershipGuard` 获取所有权，调用 `wrapfd::load()` 通过 DMA 加载权重，然后释放所有权。
5. 将 *wrapfd*（而非原始 dma-buf）返回给客户端，客户端通过 `onGetBuffer` 接收它。

由于 wrapfd 在内核中带有保护状态，应用可以将权重视为只读映射，而管理器保留通过在被抢占时清空包装来撤销它们的能力，所有这些都不需要应用和服务彼此信任用户空间。分配器在构造时探测驱动程序（`nativeInitWrapfdDriver()`）；没有 `/dev/wrapfd` 的设备会抛出 `UnsupportedOperationException`，这就是管理器在不支持包装缓冲区的硬件上优雅降级的方式。

```mermaid
flowchart TB
    Get["getBuffers(request)"] --> Heap["nativeGetHeapName(deviceNumber, bufferType)"]
    Heap --> AllocBuf["BufferAllocator.alloc() on /dev/dma_heap"]
    AllocBuf --> WrapBuf["WrapfdDriver.wrap(dmabuf, protectionFlags)"]
    WrapBuf --> LoadQ{"fileSegmentToLoad set?"}
    LoadQ -->|"yes"| Own["WrapfdOwnershipGuard then wrapfd::load()"]
    LoadQ -->|"no"| Reply
    Own --> Reply["onGetBuffer(appReqId, wrapfd)"]
```
## 53.7 尝试运行

以下命令在设备或模拟器上对模块进行测试，要求启用了 `RELEASE_NPUMANAGER_MODULE` 构建标志和 `npumanager_enabled` aconfig 标志。该服务可通过 `npu` 服务访问。

- 确认服务已注册且 APEX 存在：

  ```bash
  adb shell service list | grep npu
  adb shell ls /apex/com.android.npumanager
  ```

- 检查实时策略、请求和优先级表（这是 `NpuManagerServiceImpl.handleShellCommand` 中连接的 `info` 子命令）：

  ```bash
  adb shell cmd npu info
  ```

- 在运行时切换准入控制策略，并重新检查 `info`：

  ```bash
  adb shell cmd npu set-turn-taking-policy
  adb shell cmd npu set-budget-policy
  adb shell cmd npu set-status-quo-policy
  ```

- 临时停止服务向 HAL 推送优先级，然后重新启用（仅限 root 用户）：

  ```bash
  adb root
  adb shell cmd npu disable
  adb shell cmd npu enable
  ```

- 检查设备是否宣告了 NPU HAL 和功能特性：

  ```bash
  adb shell dumpsys package | grep android.hardware.neuralnetworks
  adb shell pm list features | grep -i neural
  ```

- 读取冻结的 v1 HAL 接口，以确切了解供应商必须实现的内容：

  ```bash
  ls hardware/interfaces/npu/aidl/aidl_api/android.hardware.npu/1/
  ```
## 摘要

- Android 17 新增了 **NPU Manager**，这是一个主线条 APEX 模块（`com.android.npumanager`），用于仲裁对设备端神经加速器的访问。该模块由 `RELEASE_NPUMANAGER_MODULE` 构建标志和 `npumanager_enabled` aconfig 标志控制，并附带自己的模块 SDK（`npumanager-module-sdk`）以及启动类路径（bootclasspath）和系统服务（systemserver）片段。
- 应用使用 `@SystemApi` 级别的 `NpuManager`（`Context.NPU_SERVICE`）来*询问*模型是否可以加载，而非直接加载。异步协议返回 `CAN_LOAD_NOW`、`WAIT_FOR_UNLOAD` 或 `NOT_PRIORITIZED`，应用必须诚实报告 `notifyModelLoaded` / `notifyModelUnloaded`。
- 准入控制是可插拔的：`StatusQuo`（无仲裁，默认策略）、`Budget`（在容量上限下的加权并发加载，支持基于优先级的逐出）和 `TurnTaking`（权重为 1、预算为 1 的预算策略，即同一时间只允许一个模型）。
- `PriorityManager` 将 `ActivityManager` 的优先级映射到共享的 0-1000 优先级刻度（0 为最高），并将其传送给供应商 HAL；同时它还会阻止那些未声明 `FEATURE_NEURAL_PROCESSING_UNIT` 的 Android 17 应用。
- 配套的 `android.hardware.npu` HAL v1（`IScheduling` / `ISchedulingCallback`）向下传递每个 UID 的 `SchedulingConfig` 优先级，并向上返回 `WorkInfo` 启动/结束回调（`StartReason`、`EndReason`）；它本身不执行推理。
- 一个 Rust NDK（`ANpuBuffer`、`ANpuManager_AllocRequest`，位于 `libcom.android.npumanager.so` 之后）允许原生运行环境分配、映射、加载和释放受保护的 NPU 缓冲区，并支持用于逐出的抢占回调。
- 基于新 `/dev/wrapfd` 内核驱动程序的 `libwrapfd` 为这些缓冲区提供支持：服务在 DMA-buf 堆上分配内存，使用保护掩码对 fd 进行 `wrap()`，可选地 `load()` 权重，并可在抢占时 `empty()` 该包装，从而使被撤销的缓冲区映射失败并返回 `ENOENT`。

### 关键源文件参考

| 文件 | 用途 |
|------|------|
| `packages/modules/NpuManager/apex/Android.bp` | APEX `com.android.npumanager`、类路径片段和 `npumanager-module-sdk` |
| `packages/modules/NpuManager/flags/npumanager_flags.aconfig` | `npumanager_enabled` / `npumanager_block_missing_feature` 标志 |
| `packages/modules/NpuManager/framework/java/android/npumanager/NpuManager.java` | `@SystemApi` 客户端，及状态/大小/优先级/策略常量 |
| `packages/modules/NpuManager/framework/java/android/npumanager/INpuManagerService.aidl` | Binder 准入控制接口及 `createAllocator` 契约 |
| `packages/modules/NpuManager/framework/java/android/npumanager/INpuAllocator.aidl` | 缓冲区分配器 Binder 接口 |
| `packages/modules/NpuManager/service/java/com/android/server/npumanager/NpuManagerServiceImpl.java` | 服务实现、HAL 连接、Shell 命令 |
| `packages/modules/NpuManager/service/java/com/android/server/npumanager/BudgetModelLoadingPolicy.java` | 基于加权预算的准入和逐出策略 |
| `packages/modules/NpuManager/service/java/com/android/server/npumanager/TurnTakingModelLoadingPolicy.java` | 一次只加载一个模型的策略（预算为1） |
| `packages/modules/NpuManager/service/java/com/android/server/npumanager/PriorityManager.java` | UID 优先级映射及特性开关控制 |
| `packages/modules/NpuManager/service/java/com/android/server/npumanager/NpuAllocator.java` | 服务端的堆分配 + wrap + load 实现 |
| `packages/modules/NpuManager/service/jni/com_android_server_npumanager_NpuAllocator.rs` | Rust JNI：dma-buf 分配、`wrapfd::wrap`、`wrapfd::load` |
| `packages/modules/NpuManager/ndk/include/android/npumanager/buffer.h` | C NDK：`ANpuBuffer`、`ANpuManager_AllocRequest` |
| `packages/modules/NpuManager/ndk/npu_buffer_state.rs` | NDK 缓冲区状态机 |
| `hardware/interfaces/npu/aidl/android/hardware/npu/IScheduling.aidl` | NPU HAL v1：优先级推送和回调注册 |
| `hardware/interfaces/npu/aidl/android/hardware/npu/WorkInfo.aidl` | HAL 工作描述（优先级、归属信息） |
| `system/memory/libwrapfd/rust/lib.rs` | `/dev/wrapfd` 包装器：`wrap`、所有权、`load`、`empty` |
| `system/memory/libwrapfd/rust/include/wrapfd.h` | `libwrapfd` 的 C/LLNDK 接口及 `WrapfdState` |