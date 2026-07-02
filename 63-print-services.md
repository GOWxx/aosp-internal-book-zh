# 第 63 章：打印服务（Print Services）

Android 的打印框架（printing framework）提供了一套完整的系统，用于发现打印机、渲染文档、对打印作业进行假脱机处理，以及将其交付给物理或虚拟打印机。该框架采用分层架构：一个系统服务（`PrintManagerService`）管理每个用户的状态并协调应用程序之间的交互，一个打印假脱机程序（print spooler）进程管理打印队列，而可插拔的打印服务（print services）负责处理与特定打印机或协议的通信。

本章从公共 API 入手，深入系统服务内部，考察打印框架，涵盖打印作业生命周期、文档渲染、打印机发现以及假脱机程序架构。

---
## 63.1 架构概述

打印框架分为四个主要层级：

```mermaid
graph TB
    subgraph "Application Layer"
        APP["Application"]
        PM["PrintManager<br/>(client API)"]
        PDA["PrintDocumentAdapter<br/>(content provider)"]
    end

    subgraph "System Service Layer"
        PMS["PrintManagerService<br/>(SystemService)"]
        PMI["PrintManagerImpl<br/>(IPrintManager.Stub)"]
        US["UserState<br/>(per-user state)"]
    end

    subgraph "Spooler Layer"
        RPS["RemotePrintSpooler<br/>(proxy)"]
        SPOOLER["PrintSpooler<br/>(com.android.printspooler)"]
    end

    subgraph "Print Service Layer"
        RPSS["RemotePrintService<br/>(proxy)"]
        PS["PrintService<br/>(plugin)"]
        PDS["PrinterDiscoverySession"]
    end

    subgraph "Hardware / Output"
        PRINTER["Physical Printer"]
        PDF["PDF Output"]
    end

    APP --> PM
    APP --> PDA
    PM -->|"Binder IPC"| PMI
    PMI --> US
    US --> RPS
    US --> RPSS
    RPS -->|"bind service"| SPOOLER
    RPSS -->|"bind service"| PS
    PS --> PDS
    PS --> PRINTER
    SPOOLER --> PDF
```

**关键源文件：**

| 文件 | 路径 | 用途 |
|------|------|------|
| `PrintManager.java` | `frameworks/base/core/java/android/print/` | 面向客户端的 API |
| `PrintDocumentAdapter.java` | 同上目录 | 应用文档渲染契约 |
| `PrintJobInfo.java` | 同上目录 | 打印任务状态表示 |
| `PrintJob.java` | 同上目录 | 应用使用的打印任务句柄 |
| `PrintAttributes.java` | 同上目录 | 页面尺寸、边距、色彩模式 |
| `PrinterInfo.java` | 同上目录 | 打印机描述（名称、状态、能力、设置意图） |
| `flags/flags.aconfig` | 同上目录 | `android.print.flags` aconfig 声明 |
| `PrintedPdfDocument.java` | `frameworks/base/core/java/android/print/pdf/` | PDF 渲染辅助类 |
| `PrintService.java` | `frameworks/base/core/java/android/printservice/` | 打印服务插件基类 |
| `PrinterDiscoverySession.java` | 同上目录 | 打印机发现生命周期 |
| `PrintManagerService.java` | `frameworks/base/services/print/java/com/android/server/print/` | 系统服务入口点 |
| `UserState.java` | 同上目录 | 按用户管理的打印状态 |
| `RemotePrintSpooler.java` | 同上目录 | 后台打印进程代理 |
| `RemotePrintService.java` | 同上目录 | 打印服务进程代理 |
| `PrintSpoolerService.java` | `frameworks/base/packages/PrintSpooler/src/com/android/printspooler/model/` | 后台打印进程任务存储 |
| `flags/flags.aconfig` | `frameworks/base/packages/PrintSpooler/` | `com.android.printspooler.flags` aconfig 声明 |
## 63.2 PrintManager——客户端 API

`PrintManager` 是用于打印功能的系统服务访问器。它被注解为 `@SystemService`，并且需要 `PackageManager.FEATURE_PRINTING` 特性：

```java
// frameworks/base/core/java/android/print/PrintManager.java
@SystemService(Context.PRINT_SERVICE)
@RequiresFeature(PackageManager.FEATURE_PRINTING)
public final class PrintManager {
    public static final String PRINT_SPOOLER_PACKAGE_NAME = "com.android.printspooler";
```

### 63.2.1 启动打印任务

应用通过在 Activity 中调用 `PrintManager.print()` 来发起打印：

```java
// Application code
PrintManager printManager = (PrintManager) getSystemService(Context.PRINT_SERVICE);
PrintJob job = printManager.print("My Document", new MyPrintDocumentAdapter(), null);
```

`print()` 方法：

1. 创建一个 `PrintDocumentAdapterDelegate` 代理，用于跨进程通信
2. 通过 Binder IPC 将打印请求发送至 `PrintManagerImpl`
3. 读取系统在 `EXTRA_PRINT_DIALOG_INTENT` 下返回的 `IntentSender`，并使用它启动打印用户界面（来自 `com.android.printspooler` 包）
4. 返回一个用于跟踪状态的 `PrintJob` 句柄，如果打印不可用则返回 `null`

Android 17 的实现加强了这个路径。`print()` 使用 `MODE_BACKGROUND_ACTIVITY_START_ALLOWED` 构建 `ActivityOptions`，以允许后台活动启动打印对话框；同时，它现在还会捕获 `ActivityNotFoundException`（当无法解析对话框 Activity 时），返回 `null`（文档中定义的失败模式）而不是向调用者抛出异常：

```java
// frameworks/base/core/java/android/print/PrintManager.java
try {
    ActivityOptions activityOptions = ActivityOptions.makeBasic()
            .setPendingIntentBackgroundActivityStartMode(
                    ActivityOptions.MODE_BACKGROUND_ACTIVITY_START_ALLOWED);
    mContext.startIntentSender(intent, null, 0, 0, 0, activityOptions.toBundle());
    return new PrintJob(printJob, this);
} catch (SendIntentException sie) {
    Log.e(LOG_TAG, "Couldn't start print job config activity.", sie);
} catch (ActivityNotFoundException anfe) {
    Log.e(LOG_TAG, "Print preview activity not found: ", anfe);
}
return null;
```

### 63.2.2 查询打印任务

应用可以查询自己的打印任务（但不能查询其他应用的）：

```java
// Get all print jobs for this app
List<PrintJob> jobs = printManager.getPrintJobs();

// Check specific job state
for (PrintJob job : jobs) {
    PrintJobInfo info = job.getInfo();
    if (info.getState() == PrintJobInfo.STATE_COMPLETED) {
        // Job finished successfully
    }
}
```

### 63.2.3 打印任务状态变更监听器

应用可以注册状态变更通知：

```java
// frameworks/base/core/java/android/print/PrintManager.java
private static final int MSG_NOTIFY_PRINT_JOB_STATE_CHANGED = 1;
```

监听器机制使用基于 Handler 的回调，在主线程上传递状态变更。

### 63.2.4 服务选择常量

```java
// frameworks/base/core/java/android/print/PrintManager.java
public static final int ENABLED_SERVICES = 1 << 0;
public static final int DISABLED_SERVICES = 1 << 1;
public static final int ALL_SERVICES = ENABLED_SERVICES | DISABLED_SERVICES;
```

这些常量由系统级调用者用于查询「设置」中当前启用或禁用的打印服务。

---
## 63.3 PrintDocumentAdapter —— 渲染契约

`PrintDocumentAdapter` 是应用实现以提供打印内容的抽象类。它定义了应用与打印框架之间的严格生命周期契约。

### 63.3.1 生命周期

```mermaid
stateDiagram-v2
    [*] --> onStart: Print initiated
    onStart --> onLayout: Print attributes provided
    onLayout --> onWrite: Layout done, content changed
    onLayout --> onLayout: Attributes changed
    onWrite --> onLayout: Attributes changed
    onWrite --> onFinish: All pages written
    onLayout --> onFinish: User cancels
    onFinish --> [*]: Resources released
```

生命周期回调：

```java
// frameworks/base/core/java/android/print/PrintDocumentAdapter.java
public abstract class PrintDocumentAdapter {
    public static final String EXTRA_PRINT_PREVIEW = "EXTRA_PRINT_PREVIEW";

    // 1. Called once when printing starts
    public void onStart() { /* stub */ }

    // 2. Called when print attributes change (page size, density, etc.)
    public abstract void onLayout(PrintAttributes oldAttributes,
            PrintAttributes newAttributes,
            CancellationSignal cancellationSignal,
            LayoutResultCallback callback,
            Bundle extras);

    // 3. Called to render specific pages as PDF
    public abstract void onWrite(PageRange[] pages,
            ParcelFileDescriptor destination,
            CancellationSignal cancellationSignal,
            WriteResultCallback callback);

    // 4. Called once when printing finishes
    public void onFinish() { /* stub */ }
}
```

### 63.3.2 布局-写入协议

系统与适配器之间的交互遵循回调协议：

```mermaid
sequenceDiagram
    participant System as Print System
    participant Adapter as PrintDocumentAdapter
    participant Callback as LayoutResultCallback

    System->>Adapter: onStart()
    System->>Adapter: onLayout(oldAttrs, newAttrs, cancel, callback, extras)

    alt Layout succeeds
        Adapter->>Callback: onLayoutFinished(info, contentChanged=true)
        System->>Adapter: onWrite(pages, fd, cancel, writeCallback)
        Note over Adapter: Render pages as PDF to fd
        Adapter->>System: writeCallback.onWriteFinished(writtenPages)
    else Layout fails
        Adapter->>Callback: onLayoutFailed("reason")
    else Layout cancelled
        Adapter->>Callback: onLayoutCancelled()
    end

    System->>Adapter: onFinish()
```

关键规则：

- 在调用一个回调方法之前，`onLayout()` 尚未完成
- 在调用一个回调方法之前，`onWrite()` 尚未完成
- 在当前方法完成之前，不会调用其他生命周期方法
- 适配器**必须**关闭传递给 `onWrite()` 的 `ParcelFileDescriptor`
- `extras` 包中包含 `EXTRA_PRINT_PREVIEW` 以指示预览模式

### 63.3.3 取消操作

`CancellationSignal` 参数允许系统请求取消：

```java
cancellationSignal.setOnCancelListener(new OnCancelListener() {
    @Override
    public void onCancel() {
        // Stop layout or write work
    }
});
```

当用户在正在进行的布局过程中更改打印选项时，这一点很重要——系统会取消当前布局并请求新的布局。

### 63.3.4 PrintDocumentInfo

布局完成后，适配器报告文档元数据：

```java
PrintDocumentInfo info = new PrintDocumentInfo.Builder("document.pdf")
        .setContentType(PrintDocumentInfo.CONTENT_TYPE_DOCUMENT)
        .setPageCount(pageCount)
        .build();
callback.onLayoutFinished(info, contentChanged);
```

`contentChanged` 标志至关重要：如果为 `false`，系统可以重用先前渲染的页面并跳过 `onWrite()` 调用。

---
## 63.4 打印任务生命周期

一个打印任务会经过七个状态，由 `PrintJobInfo` 追踪：

### 63.4.1 状态常量

```java
// frameworks/base/core/java/android/print/PrintJobInfo.java
public static final int STATE_CREATED = 1;   // Being created in print UI
public static final int STATE_QUEUED = 2;    // Ready for processing
public static final int STATE_STARTED = 3;   // Being printed
public static final int STATE_BLOCKED = 4;   // Temporarily blocked
public static final int STATE_COMPLETED = 5; // Successfully printed (terminal)
public static final int STATE_FAILED = 6;    // Printing failed
public static final int STATE_CANCELED = 7;  // Canceled (terminal)
```

### 63.4.2 状态机

```mermaid
stateDiagram-v2
    [*] --> CREATED: print called
    CREATED --> QUEUED: User confirms<br/>in print UI

    QUEUED --> STARTED: PrintService starts<br/>processing
    QUEUED --> FAILED: Processing fails
    QUEUED --> CANCELED: User cancels

    STARTED --> COMPLETED: Print succeeds
    STARTED --> FAILED: Print fails
    STARTED --> CANCELED: User cancels
    STARTED --> BLOCKED: Printer problem<br/>paper jam, etc.

    BLOCKED --> STARTED: Problem resolved
    BLOCKED --> FAILED: Unrecoverable
    BLOCKED --> CANCELED: User cancels

    FAILED --> STARTED: User restarts
    FAILED --> CANCELED: User cancels

    COMPLETED --> [*]
    CANCELED --> [*]
```

### 63.4.3 内部状态分组

系统使用聚合状态常量进行过滤：

| 常量 | 包含的状态 | 用途 |
|------|------------|------|
| `STATE_ANY` | 所有状态 | 不过滤 |
| `STATE_ANY_VISIBLE_TO_CLIENTS` | 除 `CREATED` 外的所有状态 | 对创建该任务的应用可见 |
| `STATE_ANY_ACTIVE` | `CREATED`, `QUEUED`, `STARTED`, `BLOCKED` | 非终止状态 |
| `STATE_ANY_SCHEDULED` | `QUEUED`, `STARTED`, `BLOCKED` | 已交付给打印服务 |

### 63.4.4 PrintJob 包装器

`PrintJob` 类为应用程序提供了便捷的包装器：

```java
// frameworks/base/core/java/android/print/PrintJob.java
public final class PrintJob {
    private final @NonNull PrintManager mPrintManager;
    private @NonNull PrintJobInfo mCachedInfo;

    public void cancel() {
        final int state = getInfo().getState();
        if (state == PrintJobInfo.STATE_QUEUED
                || state == PrintJobInfo.STATE_STARTED
                || state == PrintJobInfo.STATE_BLOCKED
                || state == PrintJobInfo.STATE_FAILED) {
            mPrintManager.cancelPrintJob(mCachedInfo.getId());
        }
    }
```

缓存的 `PrintJobInfo` 在每次调用 `getInfo()` 时会为活跃任务刷新，但对于终止状态（已完成/已取消）的任务则直接返回，因为这些状态不会再改变。

---
## 63.5 PrintAttributes——描述打印输出

`PrintAttributes` 封装了如何格式化内容以进行打印：

### 63.5.1 纸张尺寸（Media Size）

纸张尺寸使用标准 `MediaSize` 类定义页面尺寸：

```java
// frameworks/base/core/java/android/print/PrintAttributes.java
// Standard sizes include:
MediaSize.ISO_A4       // 210 x 297mm
MediaSize.NA_LETTER    // 8.5 x 11 inches
MediaSize.NA_LEGAL     // 8.5 x 14 inches
MediaSize.JIS_B5       // 182 x 257mm
```

尺寸内部以 mil（千分之一英寸）为单位存储。

### 63.5.2 颜色与双面打印模式（Color and Duplex Modes）

```java
// Color modes
public static final int COLOR_MODE_MONOCHROME = 1; // Black & white
public static final int COLOR_MODE_COLOR = 2;      // Full color

// Duplex modes
public static final int DUPLEX_MODE_NONE = 1;       // Single-sided
public static final int DUPLEX_MODE_LONG_EDGE = 2;  // Book-style
public static final int DUPLEX_MODE_SHORT_EDGE = 4;  // Notepad-style
```

### 63.5.3 分辨率与页边距（Resolution and Margins）

`Resolution` 定义水平轴和垂直轴的 DPI（每英寸点数）。
`Margins` 定义四边的最小页边距，单位为 mil。

---
## 63.6 使用 PrintedPdfDocument 进行 PDF 渲染

`PrintedPdfDocument` 是一个辅助类，用于简化从 Android 基于 Canvas 的图形 API 创建 PDF 输出：

```java
// frameworks/base/core/java/android/print/pdf/PrintedPdfDocument.java
public class PrintedPdfDocument extends PdfDocument {
    private static final int MILS_PER_INCH = 1000;
    private static final int POINTS_IN_INCH = 72;

    private final int mPageWidth;
    private final int mPageHeight;
    private final Rect mContentRect;
```

### 63.6.1 坐标系

该类在三种坐标系之间进行转换：

```mermaid
flowchart LR
    subgraph "Input"
        MILS["PrintAttributes<br/>(mils: 1/1000 inch)"]
    end

    subgraph "Conversion"
        CALC["mils / 1000 * 72<br/>= PDF points"]
    end

    subgraph "Output"
        POINTS["PdfDocument<br/>(points: 1/72 inch)"]
    end

    MILS --> CALC --> POINTS
```

对于 8.5 x 11 英寸的 Letter 页面：

- 宽度：8500 mils -> 612 points
- 高度：11000 mils -> 792 points

### 63.6.2 使用模式

```java
// Typical implementation in a PrintDocumentAdapter
@Override
public void onWrite(PageRange[] pages, ParcelFileDescriptor destination,
        CancellationSignal cancel, WriteResultCallback callback) {

    PrintedPdfDocument document = new PrintedPdfDocument(context, printAttributes);

    for (int pageNum : pagesToWrite) {
        PdfDocument.Page page = document.startPage(pageNum);

        // Get the Canvas and draw content
        Canvas canvas = page.getCanvas();
        drawPageContent(canvas, pageNum);

        document.finishPage(page);
    }

    // Write to the file descriptor
    document.writeTo(new FileOutputStream(destination.getFileDescriptor()));
    document.close();

    callback.onWriteFinished(new PageRange[] { PageRange.ALL_PAGES });
}
```

### 63.6.3 内容矩形

内容矩形考虑了边距，提供了可绘制区域：

```java
// frameworks/base/core/java/android/print/pdf/PrintedPdfDocument.java
Margins minMargins = attributes.getMinMargins();
final int marginLeft = (int) (((float) minMargins.getLeftMils() / MILS_PER_INCH)
        * POINTS_IN_INCH);
// ... similar for top, right, bottom
mContentRect = new Rect(marginLeft, marginTop,
        mPageWidth - marginRight, mPageHeight - marginBottom);
```

---
## 63.7 PrintManagerService -- 系统服务

`PrintManagerService` 封装了 `PrintManagerImpl` Binder 服务，并与 `SystemService` 生命周期集成：

```java
// frameworks/base/services/print/java/com/android/server/print/PrintManagerService.java
public final class PrintManagerService extends SystemService {
    private final PrintManagerImpl mPrintManagerImpl;

    @Override
    public void onStart() {
        publishBinderService(Context.PRINT_SERVICE, mPrintManagerImpl);
    }

    @Override
    public void onUserUnlocking(@NonNull TargetUser user) {
        mPrintManagerImpl.handleUserUnlocked(user.getUserIdentifier());
    }

    @Override
    public void onUserStopping(@NonNull TargetUser user) {
        mPrintManagerImpl.handleUserStopped(user.getUserIdentifier());
    }
}
```

### 63.7.1 多用户架构

每个用户拥有独立的 `UserState` 实例，用于管理打印服务、假脱机连接和打印机发现：

```mermaid
graph TB
    subgraph "PrintManagerImpl"
        LOCK["Object mLock"]
        STATES["SparseArray<UserState><br/>mUserStates"]
    end

    subgraph "User 0 State"
        US0["UserState"]
        SPOOLER0["RemotePrintSpooler"]
        SERVICES0["RemotePrintService[]<br/>(active services)"]
    end

    subgraph "User 10 State"
        US10["UserState"]
        SPOOLER10["RemotePrintSpooler"]
        SERVICES10["RemotePrintService[]<br/>(active services)"]
    end

    STATES -->|"userId=0"| US0
    STATES -->|"userId=10"| US10
    US0 --> SPOOLER0
    US0 --> SERVICES0
    US10 --> SPOOLER10
    US10 --> SERVICES10
```

`UserState` 在用户解锁时创建，在用户停止时销毁：

```java
// frameworks/base/services/print/java/com/android/server/print/PrintManagerService.java
class PrintManagerImpl extends IPrintManager.Stub {
    private static final int BACKGROUND_USER_ID = -10;
    private final SparseArray<UserState> mUserStates = new SparseArray<>();
```

### 63.7.2 权限执行

`PrintManagerImpl` 中的 `print()` 方法校验：

1. 适配器非空
2. 打印功能已启用（未被设备策略禁用）
3. 调用用户为当前前台用户（或其配置文件）

打印功能受 `UserManager.DISALLOW_PRINTING` 用户限制控制，当管理员禁用打印时，`DevicePolicyManager` 设置该限制：

```java
// frameworks/base/services/print/java/com/android/server/print/PrintManagerService.java
private boolean isPrintingEnabled() {
    return !mUserManager.hasUserRestriction(UserManager.DISALLOW_PRINTING,
            Binder.getCallingUserHandle());
}
```

当打印被禁用时，`print()` 通过 `DevicePolicyManagerInternal.getPrintingDisabledReasonForUser()` 获取人类可读的原因，以 toast 形式显示，通过 `start()`/`finish()` 驱动适配器以释放应用资源，并返回 `null` 而不创建任务。

### 63.7.3 内容观察者与广播接收器

`PrintManagerImpl` 注册了：

- **内容观察者**，监听 `Settings.Secure.DISABLED_PRINT_SERVICES`，以追踪用户在设置中*禁用*了哪些打印服务（关于 Android 为何追踪已禁用集合而非已启用集合，请参见第 63.8.2 节）

- **包监控器**，检测打印服务包的安装、移除或更新

---
## 63.8 UserState——按用户管理打印

`UserState` 是按用户的核心协调器。它实现了三个回调接口：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
final class UserState implements
        PrintSpoolerCallbacks,       // Spooler lifecycle events
        PrintServiceCallbacks,       // Print service events
        RemotePrintServiceRecommendationServiceCallbacks {  // Recommendations
```

### 63.8.1 内部状态

```java
// Active (bound) print services
private final ArrayMap<ComponentName, RemotePrintService> mActiveServices;

// All installed print service packages
private final List<PrintServiceInfo> mInstalledServices;

// Disabled print services
private final Set<ComponentName> mDisabledServices;

// Cache of print jobs visible to apps
private final PrintJobForAppCache mPrintJobForAppCache;

// Printer discovery session mediator
private PrinterDiscoverySessionMediator mPrinterDiscoverySession;

// Spooler connection
private final RemotePrintSpooler mSpooler;
```

### 63.8.2 服务发现

当用户解锁时，`UserState` 通过向 `PackageManager` 查询带有 action `android.printservice.PrintService` 的服务来发现打印服务：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
private final Intent mQueryIntent =
        new Intent(android.printservice.PrintService.SERVICE_INTERFACE);
```

从 Android N 开始，系统持久化的是*已禁用*集合，而非已启用集合：每个已安装的打印服务都被视为已启用，除非其 `ComponentName` 出现在 `Settings.Secure.DISABLED_PRINT_SERVICES`（一个以冒号分隔的列表）中。`readDisabledPrintServicesLocked()` 将该设置解析为 `mDisabledServices`，而 `writeDisabledPrintServicesLocked()` 则将其持久化。`Settings.Secure.ENABLED_PRINT_SERVICES` 仅作为一次性迁移输入存在：`upgradePersistentStateIfNeeded()` 读取任何遗留的已启用列表，将其转换为等效的已禁用集合，然后将 `ENABLED_PRINT_SERVICES` 清除为 `null`，从而使升级永不重复执行：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
// Pre N we store the enabled services, in N and later we store the disabled services.
// Hence if enabledSettingValue is still set, we need to upgrade.
if (enabledSettingValue != null) {
    // ... compute disabledServices = installed - enabled ...
    writeDisabledPrintServicesLocked(disabledServices);
    Settings.Secure.putStringForUser(mContext.getContentResolver(),
            Settings.Secure.ENABLED_PRINT_SERVICES, null, mUserId);
}
```

### 63.8.3 服务生命周期管理

活动服务通过 `RemotePrintService` 代理进行管理：

```mermaid
flowchart TB
    UNLOCK["User Unlocked"]
    QUERY["Query PackageManager<br/>for PrintService implementations"]
    ENABLED["Filter out Settings.Secure<br/>DISABLED_PRINT_SERVICES"]
    BIND["Bind to enabled services<br/>(RemotePrintService)"]
    ACTIVE["Service active:<br/>can discover printers<br/>and process jobs"]

    STOP["User Stopped"]
    UNBIND["Unbind all services"]
    DESTROY["Destroy UserState"]

    UNLOCK --> QUERY --> ENABLED --> BIND --> ACTIVE
    STOP --> UNBIND --> DESTROY
```

当服务崩溃时，`RemotePrintService` 会收到死亡通知，并在 500ms 后安排重新启动：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
private static final int SERVICE_RESTART_DELAY_MILLIS = 500;
```

---
## 63.9 打印服务（PrintService）——插件 API（Plugin API）

`PrintService` 是打印服务插件（print service plugin）的基类。第三方应用（例如 HP 打印服务、Mopria 打印服务）通过扩展此类来支持特定打印机。

### 63.9.1 服务声明（Service Declaration）

打印服务必须在清单文件中声明自身，并指定所需的权限和 Intent 过滤器：

```xml
<service android:name=".MyPrintService"
         android:permission="android.permission.BIND_PRINT_SERVICE">
    <intent-filter>
        <action android:name="android.printservice.PrintService" />
    </intent-filter>
    <meta-data android:name="android.printservice"
               android:resource="@xml/printservice" />
</service>
```

`BIND_PRINT_SERVICE` 权限确保只有系统能够绑定到该服务。

### 63.9.2 关键回调（Key Callbacks）

```java
// frameworks/base/core/java/android/printservice/PrintService.java
public abstract class PrintService extends Service {

    // Called when the system needs to discover printers
    protected abstract PrinterDiscoverySession onCreatePrinterDiscoverySession();

    // Called when a print job is queued and ready for processing
    protected abstract void onPrintJobQueued(PrintJob printJob);

    // Called when the user requests cancellation of a print job
    protected abstract void onRequestCancelPrintJob(PrintJob printJob);

    // Called after the system binds
    protected void onConnected() { }

    // Called before the system unbinds
    protected void onDisconnected() { }
}
```

### 63.9.3 打印任务处理流程（Print Job Processing Flow）

```mermaid
sequenceDiagram
    participant User as User
    participant SpUI as Print UI
    participant Spooler as PrintSpooler
    participant PMS as PrintManagerService
    participant PS as PrintService

    User->>SpUI: Select printer & confirm
    SpUI->>Spooler: Spool document (PDF)
    Spooler->>PMS: Job state = QUEUED
    PMS->>PS: onPrintJobQueued(job)

    PS->>PS: job.start()
    Note over PS: State = STARTED

    PS->>PS: Read job.getDocument().getData()
    PS->>PS: Send data to printer

    alt Success
        PS->>PS: job.complete()
        Note over PS: State = COMPLETED
    else Failure
        PS->>PS: job.fail("reason")
        Note over PS: State = FAILED
    else Blocked
        PS->>PS: job.block("paper jam")
        Note over PS: State = BLOCKED
    end
```

### 63.9.4 访问打印数据（Accessing Print Data）

打印服务通过 `PrintDocument` 访问已存储的文档：

```java
// In the PrintService
@Override
protected void onPrintJobQueued(PrintJob printJob) {
    printJob.start();

    PrintDocument document = printJob.getDocument();
    InputStream data = new FileInputStream(
            document.getData().getFileDescriptor());

    // data is a PDF file -- send to printer
    sendToPrinter(data, printJob.getInfo());

    printJob.complete();
}
```

无论原始内容格式如何，数据始终是一个 PDF 文件。

---
## 63.10 打印机发现（Printer Discovery）

打印机发现通过 `PrinterDiscoverySession` 进行管理，后者拥有独立于打印服务（Print Service）自身的生命周期。

### 63.10.1 发现生命周期（Discovery Lifecycle）

```mermaid
stateDiagram-v2
    [*] --> Created: onCreatePrinterDiscoverySession
    Created --> Discovering: onStartPrinterDiscovery
    Discovering --> Discovering: addPrinters / removePrinters
    Discovering --> Idle: onStopPrinterDiscovery
    Idle --> Discovering: onStartPrinterDiscovery
    Idle --> Destroyed: onDestroy
    Discovering --> Destroyed: onDestroy
    Destroyed --> [*]
```

### 63.10.2 关键方法（Key Methods）

```java
// frameworks/base/core/java/android/printservice/PrinterDiscoverySession.java
public abstract class PrinterDiscoverySession {

    // System requests to start discovering printers
    public abstract void onStartPrinterDiscovery(List<PrinterId> priorityList);

    // System requests to stop discovering
    public abstract void onStopPrinterDiscovery();

    // System requests validation of specific printers
    public abstract void onValidatePrinters(List<PrinterId> printerIds);

    // System is interested in real-time updates for a printer
    public abstract void onStartPrinterStateTracking(PrinterId printerId);

    // System no longer needs real-time updates
    public abstract void onStopPrinterStateTracking(PrinterId printerId);

    // Session is being destroyed
    public abstract void onDestroy();

    // Services call these to report printers
    public final void addPrinters(List<PrinterInfo> printers);
    public final void removePrinters(List<PrinterId> printerIds);
}
```

### 63.10.3 PrinterInfo 与能力（Capabilities）

打印机使用 `PrinterInfo` 进行描述：

```java
PrinterInfo printer = new PrinterInfo.Builder(printerId, "My Printer",
        PrinterInfo.STATUS_IDLE)
    .setDescription("Color Laser Printer")
    .setCapabilities(capabilities)
    .build();
```

`PrinterCapabilitiesInfo` 描述打印机的功能：

```mermaid
graph LR
    subgraph "PrinterCapabilitiesInfo"
        MS["Media Sizes<br/>(A4, Letter, etc.)"]
        RES["Resolutions<br/>(300dpi, 600dpi)"]
        CM["Color Modes<br/>(Mono, Color)"]
        DM["Duplex Modes<br/>(None, Long, Short)"]
        MG["Min Margins"]
    end
```

### 63.10.4 优先级列表（Priority List）

`onStartPrinterDiscovery()` 中的 `priorityList` 参数包含应优先发现的打印机——通常是用户最近使用过的打印机。这允许打印服务针对已知打印机优先进行网络发现。

### 63.10.5 打印机状态追踪（Printer State Tracking）

当用户在打印界面中选择一台打印机时，系统会为该打印机调用 `onStartPrinterStateTracking()`。此后服务应提供实时状态更新（空闲、忙碌、不可用），若尚未提供能力信息，则也应一并提供。这种惰性能力加载（lazy capability loading）避免了预先查询所有发现的打印机。
## 63.11 打印后台处理程序（Print Spooler）

打印后台处理程序（`com.android.printspooler`）是一个独立的系统进程，负责管理打印队列并托管打印预览界面（UI）。

### 63.11.1 RemotePrintSpooler

`RemotePrintSpooler` 是系统服务代理到打印后台处理程序进程的接口：

```java
// frameworks/base/services/print/java/com/android/server/print/RemotePrintSpooler.java
final class RemotePrintSpooler {
    private static final long BIND_SPOOLER_SERVICE_TIMEOUT =
            (Build.IS_ENG) ? 120000 : 10000;

    private final ServiceConnection mServiceConnection = new MyServiceConnection();
    private IPrintSpooler mRemoteInstance;
```

### 63.11.2 定时远程调用（Timed Remote Calls）

所有对打印后台处理程序的调用均使用 `TimedRemoteCaller` 来强制执行超时：

```java
// Individual timed callers for each operation
private final GetPrintJobInfosCaller mGetPrintJobInfosCaller;
private final GetPrintJobInfoCaller mGetPrintJobInfoCaller;
private final SetPrintJobStateCaller mSetPrintJobStatusCaller;
private final SetPrintJobTagCaller mSetPrintJobTagCaller;
```

生产版本（production builds）的绑定超时为 10 秒，工程版本（engineering builds）为 120 秒（以允许调试器附加）。

### 63.11.3 打印后台处理程序绑定生命周期（Spooler Binding Lifecycle）

```mermaid
sequenceDiagram
    participant US as UserState
    participant RPS as RemotePrintSpooler
    participant SP as PrintSpooler (separate process)

    US->>RPS: getPrintJobInfos()
    RPS->>RPS: ensureBound()

    alt Not bound
        RPS->>SP: bindService(Intent)
        Note over RPS: Wait up to 10s
        SP-->>RPS: onServiceConnected()
    end

    RPS->>SP: IPrintSpooler.getPrintJobInfos()
    SP-->>RPS: results
    RPS-->>US: results

    Note over RPS: After idle period
    RPS->>SP: unbindService()
```

### 63.11.4 打印后台处理程序回调（Spooler Callbacks）

打印后台处理程序通过 `PrintSpoolerCallbacks` 将状态变更通知系统服务：

```java
// frameworks/base/services/print/java/com/android/server/print/RemotePrintSpooler.java
public static interface PrintSpoolerCallbacks {
    public void onPrintJobQueued(PrintJobInfo printJob);
    public void onAllPrintJobsForServiceHandled(ComponentName printService);
    public void onPrintJobStateChanged(PrintJobInfo printJob);
}
```

---
## 63.12 RemotePrintService —— 服务进程代理

`RemotePrintService` 管理绑定打印服务的生命周期：

```java
// frameworks/base/services/print/java/com/android/server/print/RemotePrintService.java
final class RemotePrintService implements DeathRecipient {
    private final List<Runnable> mPendingCommands = new ArrayList<>();
    private IPrintService mPrintService;
    private boolean mBinding;
    private boolean mHasActivePrintJobs;
    private boolean mHasPrinterDiscoverySession;
```

### 63.12.1 延迟命令

如果在命令到达时服务尚未绑定，则命令会被添加到 `mPendingCommands` 中，并在绑定完成后执行：

```mermaid
flowchart TB
    CMD["Command arrives"]
    BOUND{"Service<br/>bound?"}
    EXEC["Execute immediately"]
    QUEUE["Add to mPendingCommands"]
    BIND["Initiate binding"]
    CONNECTED["onServiceConnected()"]
    FLUSH["Execute all pending commands"]

    CMD --> BOUND
    BOUND -->|"Yes"| EXEC
    BOUND -->|"No"| QUEUE
    QUEUE --> BIND
    BIND --> CONNECTED
    CONNECTED --> FLUSH
```

### 63.12.2 死亡处理

当打印服务进程终止时：

```java
// frameworks/base/services/print/java/com/android/server/print/RemotePrintService.java
// implements DeathRecipient
```

`RemotePrintService` 检测到进程死亡，通过 `PrintServiceCallbacks.onServiceDied()` 通知 `UserState`，随后 `UserState` 在 500 毫秒后调度重新启动。

### 63.12.3 被追踪的打印机

该代理追踪当前正在被主动监控的打印机：

```java
@GuardedBy("mLock")
private List<PrinterId> mTrackedPrinterList;
```

这使得代理能够在服务重启后重新请求打印机状态追踪，从而在服务崩溃后提供无缝恢复。
## 63.13 完整打印流程（Complete Print Flow）

以下是用户从应用中按下「打印」（Print）按钮到文档送达打印机的端到端流程：

```mermaid
sequenceDiagram
    participant User
    participant App as Application
    participant PM as PrintManager
    participant PMS as PrintManagerService
    participant US as UserState
    participant SP as PrintSpooler
    participant PUI as Print UI
    participant PDA as PrintDocumentAdapter
    participant RPS as RemotePrintService
    participant PS as PrintService
    participant Printer

    User->>App: Press "Print"
    App->>PM: print("doc", adapter, attrs)
    PM->>PMS: Binder: print()
    PMS->>US: print()
    US->>SP: createPrintJob()
    SP->>PUI: Launch print UI

    PUI->>PUI: Show printer selection

    Note over PUI,PS: Printer Discovery
    US->>RPS: createPrinterDiscoverySession()
    RPS->>PS: onCreatePrinterDiscoverySession()
    PS->>PS: Discover printers (mDNS, etc.)
    PS-->>RPS: addPrinters([...])
    RPS-->>PUI: Show discovered printers

    User->>PUI: Select printer & options

    Note over PUI,PDA: Document Rendering
    PUI->>PDA: onLayout(attributes)
    PDA-->>PUI: onLayoutFinished(info)
    PUI->>PDA: onWrite(pages, fd)
    PDA->>PDA: Render pages as PDF
    PDA-->>PUI: onWriteFinished(pages)

    User->>PUI: Press "Print" button

    Note over SP,Printer: Print Execution
    SP->>SP: Spool PDF document
    SP->>PMS: Job state = QUEUED
    PMS->>US: onPrintJobQueued()
    US->>RPS: onPrintJobQueued(job)
    RPS->>PS: onPrintJobQueued(job)

    PS->>PS: job.start()
    PS->>PS: Read PDF from job.getDocument()
    PS->>Printer: Send print data
    Printer-->>PS: Print complete
    PS->>PS: job.complete()
```

---
## 63.14 print() 方法的内部机制

`UserState.print()` 方法揭示了作业创建的内部机制：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
public Bundle print(@NonNull String printJobName, @NonNull IPrintDocumentAdapter adapter,
        @Nullable PrintAttributes attributes, @NonNull String packageName, int appId) {
    // Create print job place holder.
    final PrintJobInfo printJob = new PrintJobInfo();
    printJob.setId(new PrintJobId());
    printJob.setAppId(appId);
    printJob.setLabel(printJobName);
    printJob.setAttributes(attributes);
    printJob.setState(PrintJobInfo.STATE_CREATED);
    printJob.setCopies(1);
    printJob.setCreationTime(System.currentTimeMillis());

    // Track this job so we can forget it when the creator dies.
    if (!mPrintJobForAppCache.onPrintJobCreated(adapter.asBinder(), appId, printJob)) {
        return null; // Client is dead
    }

    Intent intent = new Intent(PrintManager.ACTION_PRINT_DIALOG);
    intent.setData(Uri.fromParts("printjob", printJob.getId().flattenToString(), null));
    intent.putExtra(PrintManager.EXTRA_PRINT_DOCUMENT_ADAPTER, adapter.asBinder());
    intent.putExtra(PrintManager.EXTRA_PRINT_JOB, printJob);
    intent.putExtra(Intent.EXTRA_PACKAGE_NAME, packageName);

    ActivityOptions activityOptions = ActivityOptions.makeBasic()
            .setPendingIntentCreatorBackgroundActivityStartMode(
                    ActivityOptions.MODE_BACKGROUND_ACTIVITY_START_DENIED);
    IntentSender intentSender = PendingIntent.getActivityAsUser(
            mContext, 0, intent, PendingIntent.FLAG_ONE_SHOT
                    | PendingIntent.FLAG_CANCEL_CURRENT | PendingIntent.FLAG_IMMUTABLE,
            activityOptions.toBundle(), new UserHandle(mUserId)).getIntentSender();

    Bundle result = new Bundle();
    result.putParcelable(PrintManager.EXTRA_PRINT_JOB, printJob);
    result.putParcelable(PrintManager.EXTRA_PRINT_DIALOG_INTENT, intentSender);
    return result;
}
```

关键实现细节：

1. **死亡跟踪**：适配器 Binder 通过 `PrintJobForAppCache` 进行监控——如果创建的应用死亡，其打印作业将被清理

2. **PendingIntent**：打印对话框通过一个 `PendingIntent` 启动，该 `PendingIntent` 封装在 `EXTRA_PRINT_DIALOG_INTENT` 下的 Bundle 中。客户端（第 63.2.1 节的 `PrintManager.print()`）读取该 `IntentSender` 并启动它，因此对话框能够在跨进程边界上以正确的安全上下文运行

3. **后台活动限制**：`PendingIntent` 使用 `setPendingIntentCreatorBackgroundActivityStartMode(MODE_BACKGROUND_ACTIVITY_START_DENIED)` 构建，因此创建应用无法利用此 Intent 启动后台活动

4. **初始状态**：每个打印作业以 `STATE_CREATED` 状态开始，份数为 1

### 63.14.1 PrintJobForAppCache

当应用程序创建打印作业时，它们会被缓存到以应用 ID 为键的缓存中。这有两个目的：

- **作业融合**：缓存与 `getPrintJobInfos()` 中的后台存储器数据合并，以提供完整视图。后台存储器不存储终端状态作业，而缓存会保留这些作业直到应用死亡

- **标签剥离**：返回给应用的作业中会剥离标签和高级选项——这些仅对打印服务可见

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
public List<PrintJobInfo> getPrintJobInfos(int appId) {
    List<PrintJobInfo> cachedPrintJobs = mPrintJobForAppCache.getPrintJobs(appId);
    // Note that the print spooler is not storing print jobs that
    // are in a terminal state as it is non-trivial to properly update
    // the spooler state for when to forget print jobs in terminal state.
    // Therefore, we fuse the cached print jobs for running apps (some
    // jobs are in a terminal state) with the ones that the print
    // spooler knows about (some jobs are being processed).
```

### 63.14.2 取消与重启流程

取消打印作业涉及后台存储器和打印服务：

```mermaid
sequenceDiagram
    participant App
    participant US as UserState
    participant SP as RemotePrintSpooler
    participant PS as RemotePrintService

    App->>US: cancelPrintJob(jobId)
    US->>SP: setPrintJobCancelling(jobId, true)

    alt Job is not FAILED
        US->>PS: onRequestCancelPrintJob(jobInfo)
        Note over PS: Best-effort cancel
        PS->>SP: setPrintJobState(CANCELED)
    else Job is FAILED
        US->>SP: setPrintJobState(CANCELED)
        Note over US: No service cooperation needed
    end
```

重启失败的作业只需将其状态转换回 `QUEUED`：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
public void restartPrintJob(@NonNull PrintJobId printJobId, int appId) {
    PrintJobInfo printJobInfo = getPrintJobInfo(printJobId, appId);
    if (printJobInfo == null || printJobInfo.getState() != PrintJobInfo.STATE_FAILED) {
        return;
    }
    mSpooler.setPrintJobState(printJobId, PrintJobInfo.STATE_QUEUED, null);
}
```

### 63.14.3 作业路由到服务

当后台存储器通知作业已入队时，`UserState` 会根据打印机的 `ComponentName` 将作业路由到正确的打印服务：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
@Override
public void onPrintJobQueued(PrintJobInfo printJob) {
    ComponentName printServiceName = printJob.getPrinterId().getServiceName();
    RemotePrintService service = mActiveServices.get(printServiceName);

    if (service != null) {
        service.onPrintJobQueued(printJob);
    } else {
        // The service is no longer enabled
        mSpooler.setPrintJobState(printJob.getId(), PrintJobInfo.STATE_FAILED,
                mContext.getString(R.string.reason_service_unavailable));
    }
}
```

如果在用户选择打印机与作业入队之间目标打印服务已被禁用，则作业会立即失败并提示"服务不可用"。

---
## 63.15 PrintManagerImpl Binder服务（Binder Service）

`PrintManagerImpl` 内部类通过严格的安全执行处理所有 Binder 调用：

### 63.15.1 用户解析（User Resolution）

每个 API 调用都会解析调用用户并验证权限：

```java
// frameworks/base/services/print/java/com/android/server/print/PrintManagerService.java
final int resolvedUserId = resolveCallingUserEnforcingPermissions(userId);
final int resolvedAppId;
final UserState userState;
synchronized (mLock) {
    // Only the current group members can start new print jobs.
    if (resolveCallingProfileParentLocked(resolvedUserId) != getCurrentUserId()) {
        return null;
    }
    resolvedAppId = resolveCallingAppEnforcingPermissions(appId);
    resolvedPackageName = resolveCallingPackageNameEnforcingSecurity(packageName);
    userState = getOrCreateUserStateLocked(resolvedUserId, false);
}
```

### 63.15.2 自定义打印机图标安全性（Custom Printer Icon Security）

来自打印服务的自定义打印机图标会经过用户边界验证，以防止跨用户信息泄露：

```java
// frameworks/base/services/print/java/com/android/server/print/PrintManagerService.java
private Icon validateIconUserBoundary(Icon icon, int resolvedCallingId) {
    if (icon != null && (icon.getType() == Icon.TYPE_URI
            || icon.getType() == Icon.TYPE_URI_ADAPTIVE_BITMAP)) {
        final int iconUserId = ContentProvider.getUserIdFromAuthority(
                icon.getUri().getAuthority(), resolvedCallingId);
        synchronized (mLock) {
            if (resolveCallingProfileParentLocked(iconUserId) != getCurrentUserId()) {
                return null; // Block cross-user icon access
            }
        }
    }
    return icon;
}
```

### 63.15.3 打印服务查询（Print Services Query）

枚举打印服务需要 `READ_PRINT_SERVICES` 权限：

```java
// frameworks/base/services/print/java/com/android/server/print/PrintManagerService.java
public List<PrintServiceInfo> getPrintServices(int selectionFlags, int userId) {
    Preconditions.checkFlagsArgument(selectionFlags,
            PrintManager.DISABLED_SERVICES | PrintManager.ENABLED_SERVICES);
    mContext.enforceCallingOrSelfPermission(
            android.Manifest.permission.READ_PRINT_SERVICES, null);
```

---
## 63.16 打印服务推荐

Android 提供了一个推荐系统，用于向用户建议可能想要安装的打印服务。`RemotePrintServiceRecommendationService` 处理与推荐服务的连接：

```java
// frameworks/base/services/print/java/com/android/server/print/
// RemotePrintServiceRecommendationService.java
```

当已安装的打印服务无法与发现的打印机通信时，推荐内容会显示在打印用户界面中。

---
## 63.17 AIDL 接口（AIDL Interfaces）

打印框架定义了多个用于跨进程通信的 AIDL 接口（AIDL interfaces）：

| 接口（Interface） | 方向（Direction） | 用途（Purpose） |
|-----------|-----------|---------|
| `IPrintManager` | 应用 -> 系统 | 打印任务创建、查询、取消 |
| `IPrintDocumentAdapter` | 系统 -> 应用 | 布局与写入回调 |
| `IPrintDocumentAdapterObserver` | 系统 -> 应用 | 适配器生命周期通知 |
| `IPrintSpooler` | 系统 -> 后台调度器 | 后台调度器中的任务管理 |
| `IPrintSpoolerCallbacks` | 后台调度器 -> 系统 | 任务状态变更回调 |
| `IPrintSpoolerClient` | 系统 -> 后台调度器 | 客户端注册 |
| `IPrintService` | 系统 -> 服务 | 打印服务控制 |
| `IPrintServiceClient` | 服务 -> 系统 | 打印机与任务更新 |
| `IPrintJobStateChangeListener` | 系统 -> 应用 | 任务状态通知 |
| `IPrintServicesChangeListener` | 系统 -> 应用 | 服务列表通知 |
| `IPrinterDiscoveryObserver` | 系统 -> 应用 | 打印机发现事件 |
| `ILayoutResultCallback` | 应用 -> 系统 | 布局结果传递 |
| `IWriteResultCallback` | 应用 -> 系统 | 写入结果传递 |

### 63.17.1 监听器接口（Listener Interfaces）

`PrintManager` 客户端 API 提供了三个监听器接口（listener interfaces）：

```java
// frameworks/base/core/java/android/print/PrintManager.java

// Notified when any print job state changes
public interface PrintJobStateChangeListener {
    void onPrintJobStateChanged(PrintJobId printJobId);
}

// Notified when the set of print services changes
@SystemApi
public interface PrintServicesChangeListener {
    void onPrintServicesChanged();
}

// Notified when print service recommendations change
@SystemApi
public interface PrintServiceRecommendationsChangeListener {
    void onPrintServiceRecommendationsChanged();
}
```

状态变更监听器被封装在兼容 Binder 的包装器中，并通过主循环处理器（main looper handler）传递：

```java
// frameworks/base/core/java/android/print/PrintManager.java
mHandler = new Handler(context.getMainLooper(), null, false) {
    @Override
    public void handleMessage(Message message) {
        switch (message.what) {
            case MSG_NOTIFY_PRINT_JOB_STATE_CHANGED: {
                SomeArgs args = (SomeArgs) message.obj;
                PrintJobStateChangeListenerWrapper wrapper =
                        (PrintJobStateChangeListenerWrapper) args.arg1;
                PrintJobStateChangeListener listener = wrapper.getListener();
                if (listener != null) {
                    PrintJobId printJobId = (PrintJobId) args.arg2;
                    listener.onPrintJobStateChanged(printJobId);
                }
                args.recycle();
            } break;
        }
    }
};
```

### 63.17.2 PrintManager 内部附加信息（PrintManager Internal Extras）

`PrintManager` 使用多个隐藏的附加信息（hidden extras）与打印对话框 Activity 通信：

```java
// frameworks/base/core/java/android/print/PrintManager.java
public static final String ACTION_PRINT_DIALOG = "android.print.PRINT_DIALOG";
public static final String EXTRA_PRINT_DIALOG_INTENT =
        "android.print.intent.extra.EXTRA_PRINT_DIALOG_INTENT";
public static final String EXTRA_PRINT_JOB =
        "android.print.intent.extra.EXTRA_PRINT_JOB";
public static final String EXTRA_PRINT_DOCUMENT_ADAPTER =
        "android.print.intent.extra.EXTRA_PRINT_DOCUMENT_ADAPTER";
public static final int APP_ID_ANY = -2;
```

常量 `APP_ID_ANY` 被 `getGlobalPrintManagerForUser()` 用于创建一个能够访问所有打印任务（不受应用 ID 限制）的 `PrintManager` 实例。
## 63.18 PrintFileDocumentAdapter

对于打印现有文件的常见场景，Android 提供了 `PrintFileDocumentAdapter`：

```java
// frameworks/base/core/java/android/print/PrintFileDocumentAdapter.java
```

该适配器处理从 `File` 读取数据并写入打印后台处理程序，而无需应用实现完整的 `PrintDocumentAdapter` 协议。

---
## 63.19 线程模型（Threading Model）

打印框架采用精细的线程管理以避免阻塞 UI：

| 组件 | 线程 | 用途 |
|-----------|--------|---------|
| `PrintManager` 回调 | 主线程（Main thread） | 向应用传递状态变更 |
| `PrintDocumentAdapter.onLayout()` | 主线程 | 应用驱动的布局 |
| `PrintDocumentAdapter.onWrite()` | 主线程 | 应用驱动的渲染 |
| `PrintManagerImpl` 操作 | Binder 线程 | 服务请求处理 |
| `RemotePrintSpooler` 调用 | 后台线程（Background thread） | Spooler IPC（可能阻塞） |
| `RemotePrintService` 绑定 | 后台线程 | 服务绑定 |
| `UserState` 状态管理 | 在 `mLock` 上同步 | 线程安全的状态访问 |

文档明确警告：

> 对 RemotePrintSpooler 的调用可能会阻塞，并且需要主线程保持未阻塞状态才能完成。因此，切勿在持有任何可能需要在主线程上获取的监视器（monitor）时进行此调用。
## 63.20 安全模型 (Security Model)

打印框架 (print framework) 强制执行多个安全边界 (security boundaries)：

### 63.20.1 权限要求 (Permission Requirements)

| 权限 (Permission) | 目的 (Purpose) |
|-----------|---------|
| `BIND_PRINT_SERVICE` | 仅系统可以绑定到打印服务 (print services) |
| `INTERACT_ACROSS_USERS_FULL` | 跨用户打印管理 (cross-user print management) |
| 功能：`FEATURE_PRINTING` | 设备必须支持打印 |

### 63.20.2 应用隔离 (App Isolation)

应用只能查看自己的打印作业 (print jobs)。`UserState` 中的 `PrintJobForAppCache` 维护每个应用的缓存：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
private final PrintJobForAppCache mPrintJobForAppCache = new PrintJobForAppCache();
```

### 63.20.3 设备策略集成 (Device Policy Integration)

企业级管理通过设置 `UserManager.DISALLOW_PRINTING` 用户限制 (user restriction) 来禁用打印。`isPrintingEnabled()` 检查调用用户的该限制；当该限制被设置时，`print()` 和 `createPrintJob()` 拒绝创建作业，并且 `print()` 通过 `DevicePolicyManagerInternal` 暴露管理员的原因字符串 (reason string)：

```java
// frameworks/base/services/print/java/com/android/server/print/PrintManagerService.java
if (!isPrintingEnabled()) {
    DevicePolicyManagerInternal dpmi =
            LocalServices.getService(DevicePolicyManagerInternal.class);
    CharSequence disabledMessage = dpmi.getPrintingDisabledReasonForUser(callingUserId);
    if (disabledMessage != null) {
        Toast.makeText(mContext, Looper.getMainLooper(), disabledMessage,
                Toast.LENGTH_LONG).show();
    }
    // Drive the adapter through start()/finish() and return null.
}
```

---
## 63.21 调试打印服务（Debugging Print Services）

### 63.21.1 Shell 命令

`PrintShellCommand` 类实现了两个 `cmd print` 子命令，这两个命令都控制系统是否可以绑定到即时应用（instant apps）发布的打印服务：

```bash
# Read the instant-app binding policy for a user (default: USER_SYSTEM)
$ adb shell cmd print get-bind-instant-service-allowed [--user <USER_ID>]

# Set the instant-app binding policy
$ adb shell cmd print set-bind-instant-service-allowed [--user <USER_ID>] true|false
```

实时打印状态的最丰富视图来自 `dumpsys`，它会打印每个 `UserState` 的已安装服务、活动服务、spooler 绑定以及缓存的打印作业：

```bash
# Dump print manager state (text)
$ adb shell dumpsys print

# Dump as protobuf for structured analysis
$ adb shell dumpsys print --proto
```

`PrintManagerService`（章节 63.7）中的 `dumpsys print` 处理程序会在 `mLock` 下对所有用户的 `UserState` 列表进行快照，然后通过针对 `IndentingPrintWriter`（文本）或 `ProtoOutputStream`（`--proto`）的 `DualDumpOutputStream` 将其渲染输出。

### 63.21.2 日志记录（Logging）

启用打印组件的详细日志记录：

```bash
$ adb shell setprop log.tag.PrintManager VERBOSE
$ adb shell setprop log.tag.PrintManagerService VERBOSE
$ adb shell setprop log.tag.RemotePrintSpooler VERBOSE
$ adb shell setprop log.tag.RemotePrintService VERBOSE
$ adb shell setprop log.tag.UserState VERBOSE
```

### 63.21.3 Proto 转储（Proto Dump）

打印框架支持基于 protobuf 的转储以进行结构化分析：

```java
// frameworks/base/services/print/java/com/android/server/print/UserState.java
// Uses PrintUserStateProto, CachedPrintJobProto, InstalledPrintServiceProto,
// PrinterDiscoverySessionProto for structured dumps
```

---
## 63.22 关键常量参考

| 常量 | 值 | 位置 |
|------|-----|------|
| `PRINT_SPOOLER_PACKAGE_NAME` | `com.android.printspooler` | `PrintManager.java` |
| `BIND_SPOOLER_SERVICE_TIMEOUT` | 10,000ms（eng: 120,000ms） | `RemotePrintSpooler.java` |
| `SERVICE_RESTART_DELAY_MILLIS` | 500ms | `UserState.java` |
| `MILS_PER_INCH` | 1000 | `PrintedPdfDocument.java` |
| `POINTS_IN_INCH` | 72 | `PrintedPdfDocument.java` |
| `COMPONENT_NAME_SEPARATOR` | `:` | `UserState.java` |
| `BACKGROUND_USER_ID` | -10 | `PrintManagerImpl` |
| 服务操作 | `android.printservice.PrintService` | `PrintService.java` |
| 元数据键 | `android.printservice` | `PrintService.java` |

---
## 63.23 打印机设置活动（Android 17）

Android 17 允许打印服务发布打印机的 *设置（setup）* 活动，这是对长期存在的 *信息（info）* 活动的补充。典型的场景是：服务能够发现打印机，但在用户完成一次性设置步骤（例如认领打印机、输入凭据或安装供应商配置文件）之前无法进行打印。该功能由 `android.print.flags.enable_setup_activity` 配置标志（aconfig flag）保护：

```text
# frameworks/base/core/java/android/print/flags/flags.aconfig
flag {
    name: "enable_setup_activity"
    namespace: "printing"
    description: "Enable PrintService implementations to provide a printer setup activity"
    is_exported: true
}
```

### 63.23.1 PrinterInfo 上的设置意图（setup intent）

`PrinterInfo` 在现有的 `mInfoIntent` 旁边增加了一个可空的 `mSetupIntent`（`PendingIntent`）。打印服务通过 `PrinterInfo.Builder.setSetupIntent()` 附加该意图：

```java
// frameworks/base/core/java/android/print/PrinterInfo.java
@FlaggedApi(Flags.FLAG_ENABLE_SETUP_ACTIVITY)
public @NonNull Builder setSetupIntent(@NonNull PendingIntent setupIntent) {
    mSetupIntent = Objects.requireNonNull(setupIntent);
    return this;
}
```

每个与字段相关的接触点（构造函数、打包（parceling）、`hashCode()`、`equals()` 和 `toString()`）都包裹在 `if (Flags.enableSetupActivity())` 中，因此仅在标志启用时才从包裹（parcel）中读取和写入额外的 `PendingIntent`。这使得线缆格式（wire format）与针对标志关闭版本编译的服务保持兼容。访问器 `getSetupIntent()` 被故意标记为 `@hide`：只有框架自身的打印 UI 才能启动设置屏幕，因此通过其他 API 获取 `PrinterInfo` 的第三方应用无法启动它。

### 63.23.2 假脱机程序（spooler）如何在设置完成前阻止打印

打印对话框（假脱机程序中的 `PrintActivity`）将带有设置意图的打印机视为尚未可打印。仅当标志启用且所选打印机带有设置意图时，`needsSetup()` 才返回 true：

```java
// frameworks/base/packages/PrintSpooler/src/com/android/printspooler/ui/PrintActivity.java
private static boolean needsSetup(PrinterInfo printer) {
    return android.print.flags.Flags.enableSetupActivity()
            && printer != null
            && printer.getSetupIntent() != null;
}
```

当用户尝试打印时，`setupAndPrint()` 首先检查 `needsSetup()`。如果需要设置，则启动服务的设置 `PendingIntent` 以获取结果（而不是确认打印作业），从而允许活动通过 `MODE_BACKGROUND_ACTIVITY_START_ALLOWED` 从假脱机程序启动。仅当不需要设置（或已完成设置）时，假脱机程序才会继续执行 `confirmPrint()`：

```mermaid
flowchart TB
    PRESS["User presses Print"]
    NEEDS{"needsSetup printer<br/>(flag on AND<br/>setupIntent != null)?"}
    LAUNCH["startIntentSenderForResult<br/>(printer setup activity)"]
    DONE{"Setup result OK?"}
    CONFIRM["confirmPrint<br/>(spool job, STATE_QUEUED)"]
    STAY["Stay on print dialog"]

    PRESS --> NEEDS
    NEEDS -->|"No"| CONFIRM
    NEEDS -->|"Yes"| LAUNCH
    LAUNCH --> DONE
    DONE -->|"Yes"| CONFIRM
    DONE -->|"No"| STAY
```

如果用户在设置过程中选择了不同的打印机，设置活动也可能返回一个备选打印机。

---
## 63.24 打印遥测（Android 17）

Android 17 在打印后台服务（print spooler）中新增了结构化的 statsd 指标，使平台能够衡量打印结果、发现流程和用户界面（UI）的参与度。所有日志记录均受 `com.android.printspooler.flags.printing_telemetry` 标志控制：

```text
# frameworks/base/packages/PrintSpooler/flags/flags.aconfig
flag {
  name: "printing_telemetry"
  namespace: "printing"
  description: "Metrics tracking final print job status, printer discovery, printer capabilities, and major UI actions."
}
```

### 63.24.1 statsd 原子事件（atoms）

这些原子事件位于一个专用的扩展文件中，由 `printspooler` 模块发出：

```text
# frameworks/proto_logging/stats/atoms/printing/printing_extension_atoms.proto
FrameworkPrintJob              (1071) - final job state + attributes
FrameworkPrinterDiscovery      (1072) - discovered printer + capabilities
FrameworkMainPrintUiLaunched   (1073) - print dialog opened
FrameworkAdvancedOptionsUiLaunched (1074) - advanced options opened
```

`FrameworkPrintJob` 携带最终状态（已完成/失败/已取消）、色彩模式、纸张尺寸、水平/垂直 DPI、方向、双面模式、文档类型、输出是否保存为 PDF、页数以及打印服务 UID。`FrameworkPrinterDiscovery` 记录发现的服务 UID 以及打印机支持的色彩模式、纸张尺寸和双面模式。另外两个 `Bips*` 原子事件（1075-1078）来自内置打印服务（`builtinprintservice`），而非后台服务。

### 63.24.2 事件记录的位置

当作业达到后台服务的最终状态时，`PrintSpoolerService.logPrintJobFinalState()` 会发出一个 `FrameworkPrintJob`。它解析打印服务的 UID，读取可选属性（`PrintAttributes`）和文档信息（`PrintDocumentInfo`），并将它们传递给异步记录器：

```java
// frameworks/base/packages/PrintSpooler/src/com/android/printspooler/model/PrintSpoolerService.java
private void logPrintJobFinalState(PrinterId printerId, PrintJobInfo printJob) {
    if (!Flags.printingTelemetry()) {
        return;
    }
    // ... resolve serviceUId, read PrintAttributes + PrintDocumentInfo ...
    StatsAsyncLogger.INSTANCE.PrintJob(serviceUId, state, colorMode, size,
            resolution, duplexMode, docType, savedPdf, pageCount);
}
```

protobuf 注释中明确指出了每个原子事件的源文件：`FrameworkPrintJob` 记录于 `PrintSpoolerService.java`，`FrameworkPrinterDiscovery` 记录于 `PrinterDiscoverySession.java`，两个 UI 启动原子事件记录于 `PrintActivity.java`。为支持这些原子事件，Android 17 新增了记录器使用的一些小访问器，包括从 `PrintAttributes` 和 `PrintDocumentInfo` 读取的纸张尺寸和文档类型查找方法。

---
## 63.25 Spooler 不再处处预装（Android 17）

早期版本假定每个用户都存在 `com.android.printspooler`。Android 17 将预装转变为明确的 `install-in-user-type` 许可名单：spooler 仅针对列出的用户类型（完整用户以及克隆、托管和私人配置文件）提供，而不是无条件地为每个用户提供。

```xml
<!-- build/make/target/product/sysconfig/preinstalled-packages-platform-handheld-system.xml -->
<install-in-user-type package="com.android.printspooler">
    <install-in user-type="FULL" />
    <install-in user-type="android.os.usertype.profile.CLONE" />
    <install-in user-type="android.os.usertype.profile.MANAGED" />
    <install-in user-type="android.os.usertype.profile.PRIVATE" />
</install-in-user-type>
```

由于 spooler 现在可能在某些用户上不存在，与它通信的代码必须容忍这一点。`dumpsys print` 路径是一个明显的例子：一个过时的实现针对每个用户状态调用了 `RemotePrintSpooler.dump()`，当 spooler 包未安装时会失败。Android 17 添加了一个安装检查，用于短路转储：

```java
// frameworks/base/services/print/java/com/android/server/print/RemotePrintSpooler.java
public void dump(@NonNull DualDumpOutputStream dumpStream) {
    synchronized (mLock) {
        if (!isInstalled()) {
            return;
        }
        // ... write is_destroyed / is_bound ...
    }
}

private boolean isInstalled() {
    try {
        mContext.createPackageContextAsUser(PRINT_SPOOLER_PACKAGE_NAME, 0, mUserHandle);
        return true;
    } catch (PackageManager.NameNotFoundException e) {
        return false;
    } catch (Exception e) {
        Slog.e(LOG_TAG, "Failed to check if print spooler is installed", e);
        return false;
    }
}
```

`isInstalled()` 通过 `createPackageContextAsUser()` 在代理自身的 `mUserHandle` 上探测 spooler 包。当它返回 false 时，转储对该用户跳过，因此 `adb shell dumpsys print` 在有些用户没有 spooler 的设备上成功执行。

---
## 试试看

使用运行 Android 17 的设备或模拟器来观察打印框架的实际运作。

1. **检查实时打印状态。** 打开任意支持打印的应用（Chrome、文件、照片），启动打印，然后转储框架状态：

   ```bash
   adb shell dumpsys print
   adb shell dumpsys print --proto > print_state.pb
   ```

   注意每个用户的 `UserState` 节、已安装和活动的打印服务，以及任何缓存的打印作业。在具有次要用户的设备上，确认即使某些用户上可能缺少后台打印程序（spooler），该命令也不再失败（第 63.25 节）。

2. **观察禁用服务模型（disabled-services model）。** 列出打印服务，然后在设置中切换其中一个，并重新读取实际持久化该选择的安全设置：

   ```bash
   adb shell settings get secure disabled_print_services
   ```

   在设置中禁用一个服务，观察 `ComponentName` 出现在以冒号分隔的列表中；*已启用* 的设置保持为空（第 63.8.2 节）。

3. **追踪打印作业的生命周期。** 启用详细日志，从 `STATE_CREATED` 到 `STATE_QUEUED` 再到终止状态追踪一个作业：

   ```bash
   adb shell setprop log.tag.PrintManager VERBOSE
   adb shell setprop log.tag.RemotePrintSpooler VERBOSE
   adb logcat | grep -i print
   ```

4. **切换新标志。** 检查 Android 17 打印标志及其状态：

   ```bash
   adb shell device_config get printing enable_setup_activity
   adb shell device_config get printing printing_telemetry
   ```

   启用 `printing_telemetry` 后，完成一次打印，确认记录了 `FrameworkPrintJob` 原子（atom）（第 63.24 节）。

5. **实现一个最小化的打印服务。** 构建一个 `PrintService` 子类，在 `onCreatePrinterDiscoverySession()` 中报告单个虚假打印机，并在 `onPrintJobQueued()` 中完成作业。使用 `PrinterInfo.Builder.setSetupIntent()` 附加一个设置意图，观察打印对话框在允许作业之前阻塞在设置上（第 63.23 节）。

---
## 总结

Android 的打印框架是一个结构清晰的系统，构建在四层之上：客户端 API（`PrintManager`）、系统服务（带按用户划分的 `UserState` 的 `PrintManagerService`）、打印后台处理程序进程（`com.android.printspooler`）以及可插拔的打印服务（`PrintService`）。

应用程序与打印框架之间的 `PrintDocumentAdapter` 契约确保内容可以根据不同的打印属性重新布局，而框架始终要求输出 PDF。七状态的打印作业生命周期（`CREATED` -> `QUEUED` -> `STARTED` -> `COMPLETED`/`FAILED`/`CANCELED`，其中 `BLOCKED` 作为中间状态）提供了对打印进度的细粒度跟踪。

打印机发现通过 `PrinterDiscoverySession` 处理，该会话支持懒加载功能和实时打印机状态跟踪。基于会话的设计确保打印服务仅在系统需要时才执行昂贵的网络发现。

后台处理程序和打印服务代理（`RemotePrintSpooler` 和 `RemotePrintService`）处理跨进程通信的复杂性，包括绑定生命周期、超时、崩溃恢复以及延迟命令队列。多用户架构确保用户在共享底层框架基础设施的同时实现完全隔离。

Android 17 对其中几个层进行了优化。打印服务现在可以为每台打印机发布设置活动（`enable_setup_activity`），后台处理程序会启动该活动以阻止打印，直到用户完成设置。新的遥测层（`printing_telemetry`）会发出结构化的 statsd 原子数据，用于作业结果、打印机发现和打印对话框交互。持久化的服务状态继续跟踪 `Settings.Secure.DISABLED_PRINT_SERVICES` 中的禁用集合，传统的已启用列表设置仅作为一次性迁移输入保留。由于后台处理程序不再预装在每个用户上，`dumpsys print` 等框架代码现在通过安装检查来保护后台处理程序的访问，并且当无法解析对话框活动时，`PrintManager.print()` 返回 `null` 而不是抛出 `ActivityNotFoundException`。