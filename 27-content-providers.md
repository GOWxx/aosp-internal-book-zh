# 第 27 章：内容提供者（Content Providers）

内容提供者是 Android 的四大应用基础组件之一，但与 Activity、Service 和 Broadcast Receiver 不同，它们纯粹是为跨进程边界中介结构化数据而存在的。每当拨号应用查找电话号码、图库应用枚举照片、或系统读取亮度设置时，背后都有一个内容提供者在协调事务。本章将逐步讲解使内容提供者运行的框架机制——从 Binder 传输层和 URI 路由，到每台 Android 设备上自带的实际实现——每一步都会引用实际的 AOSP 源代码。

---
## 27.1 内容提供器（ContentProvider）架构

### 27.1.1 总体概览

内容提供器（ContentProvider）是一个进程内对象，向其他进程提供关系型（或类关系型）数据接口。调用者从不直接实例化提供器；相反，它们通过「ContentResolver（内容解析器）」进行操作，ContentResolver 解析授权字符串，获取远程提供器的 Binder 句柄，并通过 IPC 整理参数。

```
frameworks/base/core/java/android/content/ContentProvider.java
frameworks/base/core/java/android/content/ContentResolver.java
frameworks/base/core/java/android/content/ContentProviderNative.java
frameworks/base/core/java/android/content/IContentProvider.java
```

```mermaid
graph LR
    subgraph "Client Process"
        A["Application Code"] --> B["ContentResolver"]
        B --> C["ContentProviderProxy<br/>(Binder proxy)"]
    end

    subgraph "Binder Driver"
        C -- "IPC" --> D["ContentProviderNative<br/>(Binder stub)"]
    end

    subgraph "Provider Process"
        D --> E["Transport<br/>(inner class)"]
        E --> F["ContentProvider<br/>(your subclass)"]
        F --> G["SQLiteDatabase /<br/>File / Network"]
    end

    style B fill:#4da6e8,stroke:#333,color:#000
    style F fill:#4de84d,stroke:#333,color:#000
```

该路径中的关键类如下：

| 类 | 角色 | 源码位置 |
|-------|------|--------|
| `ContentResolver` | 客户端外观；解析授权、获取提供器 | `frameworks/base/core/java/android/content/ContentResolver.java` |
| `ContentProviderProxy` | `ContentProviderNative` 内部自动生成的 Binder 代理 | `frameworks/base/core/java/android/content/ContentProviderNative.java` |
| `ContentProviderNative` | 分发传入 Parcel 事务的 Binder 存根 | 同一文件 |
| `ContentProvider.Transport` | 继承 `ContentProviderNative` 的内部类；在委托前强制执行权限检查 | `frameworks/base/core/java/android/content/ContentProvider.java` |
| `ContentProvider` | 提供器作者子类化的抽象基类 | 同一文件 |
| `IContentProvider` | IPC 接口定义（手写，非 AIDL） | `frameworks/base/core/java/android/content/IContentProvider.java` |

### 27.1.2 IContentProvider 接口

与大多数 Android IPC 接口不同，`IContentProvider` 并非由 `.aidl` 文件生成。它是一个手写的 Java 接口，扩展自 `IInterface`：

```java
// frameworks/base/core/java/android/content/IContentProvider.java
public interface IContentProvider extends IInterface {
    Cursor query(@NonNull AttributionSource attributionSource, Uri url,
            @Nullable String[] projection,
            @Nullable Bundle queryArgs,
            @Nullable ICancellationSignal cancellationSignal)
            throws RemoteException;

    Uri insert(@NonNull AttributionSource attributionSource,
            Uri url, ContentValues initialValues, Bundle extras)
            throws RemoteException;

    int delete(@NonNull AttributionSource attributionSource,
            Uri url, Bundle extras)
            throws RemoteException;

    int update(@NonNull AttributionSource attributionSource,
            Uri url, ContentValues values, Bundle extras)
            throws RemoteException;

    // ... plus getType, openFile, openAssetFile, call, etc.
}
```

每个方法都带有一个 `AttributionSource`，它串联了调用方的 UID、包名以及任何下游归属信息。这取代了旧的 `callingPkg` 字符串参数，以支持多跳归属链。

### 27.1.3 URI 方案

每个内容提供器通过 `content://` URI 进行寻址：

```
content://authority/path/to/resource
  ^         ^          ^
  |         |          +-- Provider-interpreted path segments
  |         +------------- Registered authority (unique per provider)
  +----------------------- Scheme (always "content")
```

例如：

```
content://media/external/images/media/42
content://com.android.contacts/contacts/lookup/0n3A.../5
content://settings/system/screen_brightness
content://com.android.externalstorage.documents/document/primary%3ADownload%2Ffile.pdf
```

`ContentResolver` 声明了方案常量：

```java
// frameworks/base/core/java/android/content/ContentResolver.java (line 280)
public static final String SCHEME_CONTENT = "content";
```

### 27.1.4 UriMatcher

提供器使用 `android.content.UriMatcher` 将传入的 URI 模式映射为整数代码。这在 MediaProvider 内部的 `LocalUriMatcher` 中尤为明显：

```java
// packages/providers/MediaProvider/src/com/android/providers/media/LocalUriMatcher.java
static final int IMAGES_MEDIA        = 1;
static final int IMAGES_MEDIA_ID     = 2;
static final int AUDIO_MEDIA         = 100;
static final int AUDIO_MEDIA_ID      = 101;
static final int VIDEO_MEDIA         = 200;
static final int VIDEO_MEDIA_ID      = 201;
static final int FILES               = 700;
static final int FILES_ID            = 701;
static final int DOWNLOADS           = 800;
static final int DOWNLOADS_ID        = 801;
static final int PICKER_ID           = 901;
```

匹配器通过包含通配符（`*` 表示单段，`#` 表示数字段）的 URI 模式进行填充：

```java
mPublic.addURI(authority, "*/images/media",   IMAGES_MEDIA);
mPublic.addURI(authority, "*/images/media/#",  IMAGES_MEDIA_ID);
mPublic.addURI(authority, "*/audio/media",     AUDIO_MEDIA);
```

在查询时，`matchUri()` 返回相应的整数常量，而 `MediaProvider.query()` 中的大型 `switch` 语句将分派到正确的查询逻辑。

### 27.1.5 CRUD 操作

四个主要操作直接对应 SQL 语义：

```mermaid
graph TD
    A["ContentResolver.query()"] --> B["Provider.query()"]
    C["ContentResolver.insert()"] --> D["Provider.insert()"]
    E["ContentResolver.update()"] --> F["Provider.update()"]
    G["ContentResolver.delete()"] --> H["Provider.delete()"]

    B --> I["SELECT ... FROM ..."]
    D --> J["INSERT INTO ..."]
    F --> K["UPDATE ... SET ..."]
    H --> L["DELETE FROM ..."]

    style A fill:#4da6e8,stroke:#333,color:#000
    style C fill:#4de84d,stroke:#333,color:#000
    style E fill:#e8d44d,stroke:#333,color:#000
    style G fill:#e87d4d,stroke:#333,color:#000
```

从 Android O 开始，框架鼓励使用结构化的查询参数（键值对 Bundle）而非原始 SQL 字符串。`ContentResolver` 中的相关常量：

```java
// frameworks/base/core/java/android/content/ContentResolver.java
public static final String QUERY_ARG_SQL_SELECTION = "android:query-arg-sql-selection";
public static final String QUERY_ARG_SQL_SELECTION_ARGS = "android:query-arg-sql-selection-args";
public static final String QUERY_ARG_SQL_SORT_ORDER = "android:query-arg-sql-sort-order";
public static final String QUERY_ARG_SQL_GROUP_BY = "android:query-arg-sql-group-by";
public static final String QUERY_ARG_SQL_LIMIT = "android:query-arg-sql-limit";
public static final String QUERY_ARG_SORT_COLUMNS = "android:query-arg-sort-columns";
public static final String QUERY_ARG_SORT_DIRECTION = "android:query-arg-sort-direction";
```

### 27.1.6 call() 方法

除了 CRUD 之外，`ContentProvider.call()` 提供了一个用于任意 RPC 风格交互的逃生口。提供器解释方法名称并返回一个 `Bundle`：

```java
// frameworks/base/core/java/android/content/ContentProvider.java (line 2754)
public @Nullable Bundle call(@NonNull String authority, @NonNull String method,
        @Nullable String arg, @Nullable Bundle extras) {
    return call(method, arg, extras);
}
```

这种模式被 `SettingsProvider` 大量使用（见第 50.4 节），出于性能原因，它通过 `call()` 路由几乎所有读写操作，而非标准的 CRUD 方法。

### 27.1.7 Binder 传输细节

`ContentProvider.Transport` 内部类扩展了 `ContentProviderNative`（Binder 存根），并对每个传入调用包装了权限强制执行：

```java
// frameworks/base/core/java/android/content/ContentProvider.java (line 241)
class Transport extends ContentProviderNative {
    @Override
    public Cursor query(@NonNull AttributionSource attributionSource, Uri uri,
            @Nullable String[] projection, @Nullable Bundle queryArgs,
            @Nullable ICancellationSignal cancellationSignal) {
        uri = validateIncomingUri(uri);
        uri = maybeGetUriWithoutUserId(uri);
        if (enforceReadPermission(attributionSource, uri)
                != PermissionChecker.PERMISSION_GRANTED) {
            // Return empty cursor with correct columns
            if (projection != null) {
                return new MatrixCursor(projection, 0);
            }
            // ...
        }
        // ... delegate to mInterface.query()
    }
}
```

关于传输的关键点：

1. **URI 验证**——`validateIncomingUri()` 会剥离跨用户 URI 中的用户 ID，除非调用方拥有 `INTERACT_ACROSS_USERS` 权限。
2. **权限强制执行**——`enforceReadPermission()` 和 `enforceWritePermission()` 检查提供器声明的读/写权限、路径级权限以及 AppOps。
3. **游标适配**——对于跨进程查询，生成的 `Cursor` 被包装在 `CursorToBulkCursorAdaptor` 中，该适配器与客户端共享一个 `CursorWindow`（由共享内存支持）。客户端接收一个包含窗口文件描述符的 `BulkCursorDescriptor`。

```mermaid
sequenceDiagram
    participant App as Client App
    participant CR as ContentResolver
    participant BP as Binder Proxy
    participant BS as Binder Stub (Transport)
    participant CP as ContentProvider

    App->>CR: query(uri, projection, ...)
    CR->>CR: acquireUnstableProvider(uri)
    CR->>BP: query(attributionSource, uri, ...)
    BP->>BS: onTransact(QUERY_TRANSACTION, Parcel)
    BS->>BS: validateIncomingUri(uri)
    BS->>BS: enforceReadPermission(...)
    BS->>CP: query(uri, projection, queryArgs, ...)
    CP-->>BS: Cursor
    BS->>BS: CursorToBulkCursorAdaptor(cursor)
    BS-->>BP: BulkCursorDescriptor (via Parcel)
    BP-->>CR: BulkCursorToCursorAdaptor
    CR-->>App: Cursor (backed by shared memory)
```

### 27.1.8 稳定与不稳定的提供器引用

`ContentResolver` 区分两种提供器引用：

- **不稳定引用**（`acquireUnstableProvider`）——如果提供器崩溃，引用变为无效，但客户端进程不会被杀死。
- **稳定引用**（`acquireProvider`）——更强的绑定；历史上，提供器崩溃也会杀死客户端。

解析器首先尝试不稳定引用。如果提供器死亡（`DeadObjectException`），则调用 `unstableProviderDied()`，然后使用稳定引用重试：

```java
// frameworks/base/core/java/android/content/ContentResolver.java (around line 2121)
try {
    fd = unstableProvider.openTypedAssetFile(...);
} catch (DeadObjectException e) {
    unstableProviderDied(unstableProvider);
    stableProvider = acquireProvider(uri);
    fd = stableProvider.openTypedAssetFile(...);
}
```

### 27.1.9 ContentProviderClient

对于对同一授权的重复调用，`ContentProviderClient` 避免了重复的提供器查找：

```java
ContentProviderClient client = resolver.acquireContentProviderClient("media");
try {
    Cursor c = client.query(uri, null, null, null);
    // ... use cursor
} finally {
    client.close();
}
```

客户端持有稳定或不稳定引用，并实现与 `ContentResolver` 相同的 `ContentInterface`，但跳过了授权解析步骤。

### 27.1.10 批量操作

`ContentProviderOperation` 允许将多个 CRUD 操作作为单个 IPC 调用发送，提供器可以在一个事务内执行这些操作：

```java
// frameworks/base/core/java/android/content/ContentProvider.java (line 2717)
public @NonNull ContentProviderResult[] applyBatch(@NonNull String authority,
        @NonNull ArrayList<ContentProviderOperation> operations)
        throws OperationApplicationException {
    final int numOperations = operations.size();
    final ContentProviderResult[] results = new ContentProviderResult[numOperations];
    for (int i = 0; i < numOperations; i++) {
        results[i] = operations.get(i).apply(this, results, i);
    }
    return results;
}
```

像 `ContactsProvider2` 这样的提供器会重写 `applyBatch()`，将整个集合包装在 SQLite 事务中，从而显著提升批量联系人同步的性能。

### 27.1.11 文件描述符传递

内容提供器可以使用 `openFile()` 和 `openAssetFile()` 跨进程边界传递原始文件描述符。这就是 MediaProvider 如何无需通过 Binder 复制字节即可传递实际媒体数据的方式：

```java
// ContentResolver.java (line 1555)
public final @Nullable InputStream openInputStream(@NonNull Uri uri)
        throws FileNotFoundException {
    Objects.requireNonNull(uri, "uri");
    String scheme = uri.getScheme();
    if (SCHEME_ANDROID_RESOURCE.equals(scheme)) {
        OpenResourceIdResult r = getResourceId(uri);
        return r.r.openRawResource(r.id);
    } else if (SCHEME_FILE.equals(scheme)) {
        return new FileInputStream(uri.getPath());
    } else {
        AssetFileDescriptor fd = openAssetFileDescriptor(uri, "r", null);
        return fd != null ? fd.createInputStream() : null;
    }
}
```

`openInputStream()` / `openOutputStream()` 便捷方法处理三种 URI 方案：

| 方案 | 解析 |
|--------|-----------|
| `content://` | 通过 Binder 调用 `ContentProvider.openAssetFile()` 打开 |
| `android.resource://` | 从指定包打开原始资源 |
| `file://` | 直接打开本地文件系统路径 |

对于 `content://` URI，提供器返回一个 `ParcelFileDescriptor`（它包装了一个可通过 Binder 跨进程传递的 Linux 文件描述符）。支持的文件描述符模式有：

| 模式 | 含义 |
|------|---------|
| `"r"` | 只读 |
| `"w"` | 只写（截断行为由提供器决定） |
| `"wt"` | 只写并截断 |
| `"wa"` | 只写并追加 |
| `"rw"` | 读写 |
| `"rwt"` | 读写并截断 |

在 Android 17 中，`ContentProvider.Transport` 在委托给提供器之前会清理模式字符串。如果调用方请求打开带有截断 (`t`) 或追加 (`a`) 标志但未设置写 (`w`) 标志的文件，传输层会静默丢弃这些位，而不是让名义上的只读打开操作修改文件。逻辑位于 `Transport.validateFileMode()` 中，传输层同时从 `openFile()` 和 `openAssetFile()` 调用该方法：

```java
// frameworks/base/core/java/android/content/ContentProvider.java (line 795)
private String validateFileMode(String mode) {
    // We currently only support the following modes: r, w, wt, wa, rw, rwt
    if (mode != null && mode.indexOf('w') == -1) {
        // Don't allow truncation without write
        if (mode.indexOf('t') != -1) {
            mode = mode.replace("t", "");
        }
        // Don't allow appending without write
        if (mode.indexOf('a') != -1) {
            mode = mode.replace("a", "");
        }
    }
    return mode;
}
```

丢弃操作是故意静默的（而非抛出异常），以避免破坏传递松散模式字符串的应用；最终到达 `enforceFilePermission()` 和提供器 `openFile()` 的是清理后的模式。

### 27.1.12 CursorWindow 与共享内存

当 `Cursor` 跨进程边界传输时，实际数据不会序列化到 Parcel 中。相反，框架使用 `CursorWindow`——一块共享内存（通过 `ashmem` / `memfd`），两个进程都可以读取：

```mermaid
graph LR
    subgraph "Provider Process"
        A["SQLiteCursor"] --> B["CursorWindow<br/>(shared memory)"]
    end

    subgraph "Client Process"
        C["BulkCursorToCursorAdaptor"] --> B
    end

    D["CursorToBulkCursorAdaptor"] --> B

    style B fill:#e8d44d,stroke:#333,color:#000
```

`CursorToBulkCursorAdaptor`（提供器端）包装了游标，并通过 `IBulkCursor` Binder 接口暴露它。`BulkCursorToCursorAdaptor`（客户端端）提供了一个由共享内存窗口支持的标准 `Cursor` 接口。

`CursorWindow` 大小不是硬编码常量；它从设备资源中读取并在首次使用时缓存：

```java
// frameworks/base/core/java/android/database/CursorWindow.java (line 795)
private static int getCursorWindowSize() {
    if (sCursorWindowSize < 0) {
        // The cursor window size. resource xml file specifies the value in kB.
        // convert it to bytes here by multiplying with 1024.
        sCursorWindowSize = Resources.getSystem().getInteger(
                com.android.internal.R.integer.config_cursorWindowSize) * 1024;
    }
    return sCursorWindowSize;
}
```

`config_cursorWindowSize` 的默认值为 2048（KB），即 2 MB 窗口，但设备叠加层可以更改它。如果查询结果超过窗口大小，游标会自动分页，在客户端迭代时按需填充窗口。

### 27.1.13 ContentValues

`ContentValues` 是传递给 `insert()` 和 `update()` 的列-值对的标准容器。它本质上是一个实现了 `Parcelable` 的 `HashMap<String, Object>`：

```java
ContentValues values = new ContentValues();
values.put(MediaStore.MediaColumns.DISPLAY_NAME, "photo.jpg");
values.put(MediaStore.MediaColumns.MIME_TYPE, "image/jpeg");
values.put(MediaStore.MediaColumns.RELATIVE_PATH, "DCIM/Camera");
Uri uri = resolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
```

值是类型安全的：`put()` 方法针对 `String`、`Byte`、`Short`、`Integer`、`Long`、`Float`、`Double`、`Boolean` 和 `byte[]` 进行了重载。

### 27.1.14 ContentUris 工具类

`ContentUris` 工具类提供了处理以数字 ID 结尾的内容 URI 的辅助方法：

```java
// Append an ID to a base URI
Uri itemUri = ContentUris.withAppendedId(
    MediaStore.Images.Media.EXTERNAL_CONTENT_URI, 42);
// Result: content://media/external/images/media/42

// Parse the ID from a URI
long id = ContentUris.parseId(itemUri);
// Result: 42
```

### 27.1.15 线程安全性

内容提供器的方法（`query`、`insert`、`update`、`delete`）可能同时从多个 Binder 线程调用。`ContentProvider` 的 Javadoc 明确说明了这一点：

```
Data access methods (such as insert and update) may be called from many
threads at once, and must be thread-safe.  Other methods (such as onCreate)
are only called from the application main thread.
```

由 SQLite 支持的提供器受益于 SQLite 的内置锁。具有内存数据结构的提供器必须使用自己的同步机制。

---
## 27.2 ContentProvider 生命周期

### 27.2.1 提供者声明

每个内容提供者都必须在 `AndroidManifest.xml` 中声明：

```xml
<provider
    android:name=".MyContentProvider"
    android:authorities="com.example.myprovider"
    android:exported="true"
    android:readPermission="com.example.READ_DATA"
    android:writePermission="com.example.WRITE_DATA"
    android:multiprocess="false" />
```

关键属性：

| 属性 | 用途 |
|-----------|---------|
| `authorities` | 分号分隔的授权字符串列表 |
| `exported` | 其他应用是否可以访问该提供者 |
| `readPermission` | 读操作所需的权限 |
| `writePermission` | 写操作所需的权限 |
| `grantUriPermissions` | 是否允许临时 URI 权限授予 |
| `multiprocess` | 若为 true，则在每个客户端进程中实例化（很少使用） |
| `initOrder` | 同一进程内各提供者之间的相对初始化顺序 |

### 27.2.2 授权注册

安装时，`PackageManagerService` 解析清单并记录授权到提供者的映射关系。当 `ContentResolver` 收到 URI 时，它会请求 `ActivityManagerService` 解析该授权：

```mermaid
sequenceDiagram
    participant CR as ContentResolver
    participant AMS as ActivityManagerService
    participant PMS as PackageManagerService
    participant Proc as Provider Process

    CR->>AMS: getContentProvider(authority)
    AMS->>PMS: resolveContentProvider(authority)
    PMS-->>AMS: ProviderInfo
    AMS->>AMS: Is provider process running?
    alt Process not running
        AMS->>Proc: Start process
        Proc->>Proc: Create Application
        Proc->>Proc: installProvider()
        Proc->>Proc: provider.onCreate()
        Proc-->>AMS: publishContentProviders(providers)
    end
    AMS-->>CR: IContentProvider (Binder handle)
```

### 27.2.3 进程启动与提供者初始化

当 `ActivityThread` 创建应用时，它会在调用 `Application.onCreate()` **之前**安装该进程声明的所有提供者：

```
ActivityThread.handleBindApplication()
  -> installContentProviders(app, providers)
       -> for each ProviderInfo:
            installProvider(context, holder, info, ...)
              -> provider = instantiate via reflection
              -> provider.attachInfo(context, info)
                   -> set authority, permissions, flags
                   -> provider.onCreate()
  -> mInstrumentation.callApplicationOnCreate(app)
```

此顺序至关重要：提供者在应用的 `onCreate()` 运行之前就已可用，这意味着 `Application.onCreate()` 中的任何初始化代码都可以直接使用内容提供者。

### 27.2.4 attachInfo() 方法

`ContentProvider.attachInfo()` 是框架的初始化钩子：

```java
// frameworks/base/core/java/android/content/ContentProvider.java (line 2667)
private void attachInfo(Context context, ProviderInfo info, boolean testing) {
    mNoPerms = testing;
    mCallingAttributionSource = new ThreadLocal<>();

    // Only allow it to be set once, so after the content service gives
    // this to us clients can't change it.
    if (mContext == null) {
        mContext = context;
        if (context != null && mTransport != null) {
            mTransport.mAppOpsManager = (AppOpsManager) context.getSystemService(
                    Context.APP_OPS_SERVICE);
        }
        mMyUid = Process.myUid();
        if (info != null) {
            setReadPermission(info.readPermission);
            setWritePermission(info.writePermission);
            setPathPermissions(info.pathPermissions);
            mExported = info.exported;
            mSingleUser = (info.flags & ProviderInfo.FLAG_SINGLE_USER) != 0;
            mSystemUserOnly = (info.flags & ProviderInfo.FLAG_SYSTEM_USER_ONLY) != 0;
            setAuthorities(info.authority);
        }
        if (Build.IS_DEBUGGABLE) {
            setTransportLoggingEnabled(Log.isLoggable(getClass().getSimpleName(),
                    Log.VERBOSE));
        }
        ContentProvider.this.onCreate();
    }
}
```

关键要点：

1. `attachInfo()` 只能被调用一次（受 `mContext == null` 保护）。
2. 权限字符串、路径权限以及导出状态均来自从清单解析出的 `ProviderInfo`。
3. `onCreate()` 在最后被调用——子类在此处执行数据库初始化。

### 27.2.5 提供者生命周期状态

与 Activity 不同，内容提供者具有简单的生命周期：

```mermaid
stateDiagram-v2
    [*] --> Created: instantiated via reflection
    Created --> Attached: attachInfo
    Attached --> Active: onCreate returns true
    Active --> Active: query / insert / update / delete / call
    Active --> Shutdown: shutdown - test only
    Active --> Dead: process killed
    Shutdown --> [*]
    Dead --> [*]
```

提供者没有暂停/恢复/停止状态。一旦创建，它们将在宿主进程的整个生命周期内保持活动。系统可能随时（基于 OOM-adj 分数）杀死进程，从而隐式销毁其中的所有提供者。

### 27.2.6 多授权提供者

单个 `ContentProvider` 子类可以声明多个由分号分隔的授权。在内部，`setAuthorities()` 会分割该字符串：

```java
// frameworks/base/core/java/android/content/ContentProvider.java
private String mAuthority;
private String[] mAuthorities;
```

由于大多数提供者只有一个授权，为了性能会同时维护 `String` 和 `String[]` 两个字段。

### 27.2.7 单用户与仅系统用户提供者

`ProviderInfo` 中的两个特殊标志控制多用户行为：

- `FLAG_SINGLE_USER` —— 提供者在用户 0 的进程中运行并为所有用户提供服务。MediaProvider 使用此模式：只有一个进程，但它处理嵌入了用户 ID 的 URI。
- `FLAG_SYSTEM_USER_ONLY` —— 提供者仅对系统用户（用户 0）可用。

### 27.2.8 initOrder 与提供者排序

当多个提供者共享同一个进程时，`android:initOrder` 控制它们的初始化顺序。数值越高的提供者越早初始化。当一个提供者在它的 `onCreate()` 中依赖另一个提供者已经可用时，这非常重要。

### 27.2.9 提供者消亡与重启

当提供者的进程死亡（OOM 杀死、崩溃等）时，系统会自动处理恢复：

1. 持有不稳定引用的客户端在下一次调用时会收到 `DeadObjectException`。`ContentResolver` 捕获此异常并透明地重新获取提供者（可能触发新进程启动）。

2. 持有稳定引用的客户端在历史上会随着提供者一起被杀死。现代 Android 更加宽容，但框架仍然区分这两种引用类型。

3. `ContentObserver` 注册由 `system_server` 中的 `ContentService` 维护，因此它们能够在提供者重启后继续存在。然而，共享内存中任何待处理的游标数据都会丢失。

```mermaid
sequenceDiagram
    participant App as Client App
    participant CR as ContentResolver
    participant AMS as ActivityManagerService
    participant Provider as Provider Process

    Provider->>Provider: Process crashes
    App->>CR: query(uri)
    CR->>Provider: IPC call
    Note over CR,Provider: DeadObjectException!
    CR->>CR: unstableProviderDied()
    CR->>AMS: getContentProvider(authority)
    AMS->>Provider: Restart process
    Provider->>Provider: onCreate()
    Provider-->>AMS: publishContentProviders()
    AMS-->>CR: New IContentProvider handle
    CR->>Provider: Retry query
    Provider-->>CR: Cursor
    CR-->>App: Cursor
```

### 27.2.10 多进程提供者

设置 `android:multiprocess="true"` 会导致提供者在每个客户端进程中实例化，而不是在提供者自身的进程中。这消除了 IPC 开销，但意味着：

- 每个实例操作自己的数据结构副本。
- 基于文件的数据库可能导致锁定争用。
- 提供者必须能够安全地用于多个独立实例。

在实践中，`multiprocess` 提供者很少见。它们主要用于只读提供者或基于内存数据的提供者。

---
## 27.3 MediaStore 与 MediaProvider

### 27.3.1 概述

MediaProvider 是 AOSP 中最复杂的内容提供者（Content Provider）。它管理设备上的每张图片、每个视频、音频文件和下载内容。该提供者以 Mainline 模块（`com.google.android.providers.media.module`）形式发布，意味着它可以独立于基础系统进行更新。

```
packages/providers/MediaProvider/src/com/android/providers/media/MediaProvider.java
```

`MediaProvider.java` 超过 13600 行，是 AOSP 中最大的单一源文件之一。它直接继承自 `ContentProvider`：

```java
// packages/providers/MediaProvider/.../MediaProvider.java (line 417)
public class MediaProvider extends ContentProvider {
```

### 27.3.2 授权与内容 URI（Content URIs）

MediaProvider 注册了授权 `media`。其 URI 遵循结构化的模式：

```
content://media/<volume>/<media-type>/<table>[/<id>]
```

| URI 模式 | 匹配码 | 描述 |
|-------------|-----------|-------------|
| `content://media/*/images/media` | `IMAGES_MEDIA` (1) | 卷上的所有图片 |
| `content://media/*/images/media/#` | `IMAGES_MEDIA_ID` (2) | 按 ID 的单张图片 |
| `content://media/*/audio/media` | `AUDIO_MEDIA` (100) | 所有音频文件 |
| `content://media/*/audio/media/#` | `AUDIO_MEDIA_ID` (101) | 按 ID 的单个音频 |
| `content://media/*/video/media` | `VIDEO_MEDIA` (200) | 所有视频文件 |
| `content://media/*/video/media/#` | `VIDEO_MEDIA_ID` (201) | 按 ID 的单个视频 |
| `content://media/*/file` | `FILES` (700) | 所有文件（任意类型） |
| `content://media/*/file/#` | `FILES_ID` (701) | 按 ID 的单个文件 |
| `content://media/*/downloads` | `DOWNLOADS` (800) | 已下载文件 |
| `content://media/*/downloads/#` | `DOWNLOADS_ID` (801) | 按 ID 的单个下载项 |

`*` 卷段通常是 `internal` 或 `external_primary`，但对于可移除存储也可以是 UUID。

### 27.3.3 卷系统（Volume System）

`MediaVolume` 代表 MediaProvider 中的存储卷：

```java
// packages/providers/MediaProvider/.../MediaVolume.java (line 49)
public final class MediaVolume implements Parcelable {
    private final @NonNull String mName;      // e.g., "external_primary"
    private final @Nullable UserHandle mUser; // null for public volumes
    private final @Nullable File mPath;       // mount point
    private final @Nullable String mId;       // e.g., "external;0"
    private final boolean mExternallyManaged; // managed outside Android
    private final boolean mPublicVolume;      // accessible to all users
}
```

MediaProvider 为每个卷维护独立的 SQLite 数据库：

```mermaid
graph TD
    subgraph "MediaProvider Databases"
        A["internal.db<br/>(system media)"]
        B["external.db<br/>(primary external storage)"]
        C["{volume_uuid}.db<br/>(removable volume)"]
    end

    subgraph "Storage Volumes"
        D["/system/media"] --> A
        E["/storage/emulated/0"] --> B
        F["/storage/1234-ABCD"] --> C
    end

    style A fill:#4da6e8,stroke:#333,color:#000
    style B fill:#4de84d,stroke:#333,color:#000
    style C fill:#e8d44d,stroke:#333,color:#000
```

`VolumeCache` 类跟踪已挂载的卷，并将卷名称映射到其路径和数据库。

### 27.3.4 数据库模式（Database Schema）

`DatabaseHelper` 类管理 SQLite 模式。主表是 `files`，存储所有媒体的元数据：

| 列名 | 类型 | 描述 |
|--------|------|-------------|
| `_id` | INTEGER | 主键 |
| `_data` | TEXT | 绝对文件路径 |
| `_display_name` | TEXT | 用户可见的文件名 |
| `_size` | INTEGER | 文件大小（字节） |
| `mime_type` | TEXT | MIME 类型 |
| `media_type` | INTEGER | 0=无，1=图片，2=音频，3=视频 |
| `title` | TEXT | 媒体标题 |
| `artist` | TEXT | 艺术家名称 |
| `album` | TEXT | 专辑名称 |
| `duration` | INTEGER | 时长（毫秒，音频/视频） |
| `width` | INTEGER | 图片/视频宽度 |
| `height` | INTEGER | 图片/视频高度 |
| `date_added` | INTEGER | 插入时间戳 |
| `date_modified` | INTEGER | 修改时间戳 |
| `date_taken` | INTEGER | 拍摄时间戳（EXIF） |
| `owner_package_name` | TEXT | 创建该文件的包名 |
| `volume_name` | TEXT | 卷名称 |
| `relative_path` | TEXT | 相对于卷根目录的路径 |
| `is_pending` | INTEGER | 1 表示文件仍在写入 |
| `is_trashed` | INTEGER | 1 表示文件在回收站中 |
| `is_favorite` | INTEGER | 1 表示用户标记为收藏 |

### 27.3.5 媒体扫描（Media Scanning）

媒体扫描器发现存储上的文件，提取元数据，并在 `files` 表中插入或更新行。

```
packages/providers/MediaProvider/src/com/android/providers/media/scan/ModernMediaScanner.java
```

```java
// ModernMediaScanner.java (line 185)
public class ModernMediaScanner implements MediaScanner {
```

`ModernMediaScanner` 用纯 Java 实现取代了传统的原生扫描器。扫描器分阶段运行：

```mermaid
graph TD
    A["Scan Triggered"] --> B["Walk Directory Tree"]
    B --> C["For Each File:<br/>Check modification time"]
    C --> D{File changed?}
    D -- Yes --> E["Extract File Attributes<br/>(size, path, name)"]
    D -- No --> K["Skip"]
    E --> F["MediaMetadataRetriever<br/>(audio/video metadata)"]
    F --> G["ExifInterface<br/>(image metadata, GPS)"]
    G --> H["XmpInterface<br/>(XMP sidecar data)"]
    H --> I["Batch Insert/Update<br/>via ContentProviderOperation"]
    I --> J["Notify ContentObservers"]

    style A fill:#4da6e8,stroke:#333,color:#000
    style I fill:#4de84d,stroke:#333,color:#000
```

扫描原因编码为整数常量：

```java
// MediaScanner.java
public static final int REASON_UNKNOWN = 0;
public static final int REASON_MOUNTED = 1;
public static final int REASON_DEMAND  = 2;   // explicit scan request
public static final int REASON_IDLE    = 3;   // idle maintenance
```

操作批量大小为 32 项：

```java
// ModernMediaScanner.java (line 209)
private static final int BATCH_SIZE = 32;
```

元数据提取遵循信任层级：文件属性信任度最低，其次是 `MediaMetadataRetriever`，然后是 `ExifInterface`，最后 `XmpInterface` 信任度最高。每一层都可以覆盖前一层的值。

### 27.3.6 FUSE 集成

自 Android 11 起，MediaProvider 与 FUSE 文件系统层集成。当应用通过文件系统（而非内容 URI）访问文件时，FUSE 守护进程会拦截访问并将其路由到 MediaProvider 进行权限检查：

```
packages/providers/MediaProvider/src/com/android/providers/media/fuse/FuseDaemon.java
packages/providers/MediaProvider/src/com/android/providers/media/fuse/ExternalStorageServiceImpl.java
```

```mermaid
graph LR
    A["App opens<br/>/storage/emulated/0/DCIM/photo.jpg"] --> B["FUSE Daemon"]
    B --> C["MediaProvider<br/>permission check"]
    C --> D{Allowed?}
    D -- Yes --> E["Return file descriptor"]
    D -- No --> F["Return EACCES"]

    style B fill:#e8d44d,stroke:#333,color:#000
    style C fill:#4de84d,stroke:#333,color:#000
```

### 27.3.7 作用域存储（Scoped Storage）与访问模式

MediaProvider 根据调用应用的目标 SDK 和权限强制执行不同的访问模式：

| 访问级别 | 获取方式 | 作用域 |
|-------------|-------------|-------|
| 自己的文件 | 无需权限 | `owner_package_name` 匹配调用者的文件 |
| `READ_MEDIA_IMAGES` | 运行时权限 | 所有图片 |
| `READ_MEDIA_VIDEO` | 运行时权限 | 所有视频 |
| `READ_MEDIA_AUDIO` | 运行时权限 | 所有音频 |
| `ACCESS_MEDIA_LOCATION` | 运行时权限 | EXIF 中的 GPS 数据 |
| `MANAGE_EXTERNAL_STORAGE` | 特殊权限 | 所有文件（广泛） |
| 照片选择器（Photo Picker） | 用户选择 | 仅选中的项目 |

`AccessChecker` 类和 `LocalCallingIdentity` 将这些权限状态编码为位标志：

```java
// packages/providers/MediaProvider/.../LocalCallingIdentity.java
public static final int PERMISSION_IS_SELF             = 1 << 0;
public static final int PERMISSION_IS_SHELL            = 1 << 1;
public static final int PERMISSION_IS_MANAGER          = 1 << 2;
public static final int PERMISSION_IS_REDACTION_NEEDED = 1 << 8;
public static final int PERMISSION_READ_VIDEO          = 1 << 17;
public static final int PERMISSION_READ_IMAGES         = 1 << 18;
public static final int PERMISSION_IS_SYSTEM_GALLERY   = 1 << 22;
```

### 27.3.8 照片选择器（Photo Picker）

从 Android 13 开始，MediaProvider 包含一个照片选择器，允许用户授予应用访问特定照片/视频的权限，而无需授予广泛的媒体权限：

```
packages/providers/MediaProvider/src/com/android/providers/media/photopicker/
```

选择器 URI 使用不同的路径段：

```java
// LocalUriMatcher.java
static final int PICKER_ID = 901;
static final int PICKER_GET_CONTENT_ID = 906;
static final int PICKER_TRANSCODED_ID = 907;
static final int PICKER_INTERNAL_V2 = 908;
```

选择器还可以通过 `CloudMediaProviderContract` 展示来自云媒体提供者（如 Google Photos）的项目。

### 27.3.9 转码（Transcoding）

MediaProvider 包含视频转码支持。当针对旧版 SDK 的应用打开 HEVC 视频文件时，提供者可以透明地将其转码为 AVC（H.264）以获得兼容性：

```
packages/providers/MediaProvider/src/com/android/providers/media/TranscodeHelper.java
packages/providers/MediaProvider/src/com/android/providers/media/TranscodeHelperImpl.java
```

转码在文件描述符级别透明处理。`FLAG_TRANSFORM_TRANSCODING` 位标志表示文件访问需要转码：

```java
// MediaProvider.java (line 426)
private static final int FLAG_TRANSFORM_TRANSCODING = 1 << 0;
```

### 27.3.10 修订 URI（Redacted URIs）

出于隐私考虑，MediaProvider 可以发出修订 URI，从图片中剥离位置元数据（GPS 坐标）。当没有 `ACCESS_MEDIA_LOCATION` 权限的应用打开照片时，它会收到一个已移除 EXIF 位置数据的修订文件描述符：

```java
// MediaProvider.java (line 429)
private static final int FLAG_TRANSFORM_REDACTION = 1 << 1;
```

修订 URI 使用特殊的合成路径前缀和基于哈希的唯一标识符：

```java
// packages/providers/MediaProvider/.../util/SyntheticPathUtils.java (line 45)
public static final String REDACTED_URI_ID_PREFIX = "RUID";
public static final int REDACTED_URI_ID_SIZE = 36;
```

### 27.3.11 空闲维护（Idle Maintenance）

MediaProvider 在设备空闲期间执行后台维护。`IdleService` 处理以下任务：

- 重新扫描可能已过时元数据的文件
- 清理孤立的数据库行（磁盘上不再存在的文件）
- 更新特殊格式检测结果
- 处理回收站过期（回收站文件在 30 天后自动删除）

```java
// MediaProvider.java (line 482)
private static final int IDLE_MAINTENANCE_ROWS_LIMIT = 1000;
```

维护以 1000 行为一批操作，以避免可能被中断的长时间运行操作。

### 27.3.12 DatabaseHelper

`DatabaseHelper` 继承自 `SQLiteOpenHelper`，管理模式创建、升级和按卷的数据库实例：

```java
// packages/providers/MediaProvider/.../DatabaseHelper.java (line 107)
public class DatabaseHelper extends SQLiteOpenHelper implements AutoCloseable {
```

关键常量：

```java
static final String INTERNAL_DATABASE_NAME = "internal.db";
static final String EXTERNAL_DATABASE_NAME = "external.db";
```

该辅助类实现了 `OnFilesChangeListener` 和 `OnLegacyMigrationListener` 接口，以便在模式变更和从旧版 Android 系统进行数据迁移时与提供者协调。

### 27.3.13 备份与恢复（Backup and Recovery）

MediaProvider 包含一个数据库备份和恢复机制，该机制使用文件系统上的扩展属性（xattrs）来存储行 ID 映射。这确保在出厂重置或设备迁移后重建数据库时，稳定的 URI 仍然有效：

```
packages/providers/MediaProvider/src/com/android/providers/media/DatabaseBackupAndRecovery.java
packages/providers/MediaProvider/src/com/android/providers/media/stableuris/dao/BackupIdRow.java
```

### 27.3.14 `_data` 列的弃用

历史上，应用可以读取 `_data` 列来获取媒体文件的绝对文件系统路径。从 Android 11（API 30）开始，该列返回一个系统通过 FUSE 拦截的虚假路径：

```java
// ContentResolver.java (line 132 and line 145)
public static final boolean DEPRECATE_DATA_COLUMNS = true;
public static final String DEPRECATE_DATA_PREFIX = "/mnt/content/";
```

应用应使用 `ContentResolver.openFileDescriptor()` 或 `ContentResolver.openInputStream()` 来替代读取 `_data` 列。

---
## 27.4 联系人内容提供者（ContactsProvider）

### 27.4.1 概述

联系人内容提供者管理设备上的所有联系人数据。它是最复杂的提供者之一，实现了三层数据模型（联系人、原始联系人以及数据行）、自动聚合、同步适配器集成以及企业联系人访问。

```
packages/providers/ContactsProvider/src/com/android/providers/contacts/ContactsProvider2.java
```

```java
// ContactsProvider2.java (line 251)
public class ContactsProvider2 extends AbstractContactsProvider
        implements OnAccountsUpdateListener {
```

### 27.4.2 三层数据模型

```mermaid
graph TD
    subgraph "Aggregated Contacts"
        C1["Contact #1<br/>display_name='John Doe'"]
        C2["Contact #2<br/>display_name='Jane Smith'"]
    end

    subgraph "Raw Contacts (per-account)"
        R1["RawContact #1<br/>account=Google<br/>john@gmail.com"]
        R2["RawContact #2<br/>account=Exchange<br/>john@work.com"]
        R3["RawContact #3<br/>account=Google<br/>jane@gmail.com"]
    end

    subgraph "Data Rows (per-raw-contact)"
        D1["StructuredName<br/>John Doe"]
        D2["Phone<br/>555-1234"]
        D3["Email<br/>john@gmail.com"]
        D4["StructuredName<br/>John Doe"]
        D5["Phone<br/>555-5678"]
        D6["Email<br/>john@work.com"]
        D7["StructuredName<br/>Jane Smith"]
        D8["Email<br/>jane@gmail.com"]
    end

    C1 --> R1
    C1 --> R2
    C2 --> R3
    R1 --> D1
    R1 --> D2
    R1 --> D3
    R2 --> D4
    R2 --> D5
    R2 --> D6
    R3 --> D7
    R3 --> D8

    style C1 fill:#4da6e8,stroke:#333,color:#000
    style C2 fill:#4da6e8,stroke:#333,color:#000
    style R1 fill:#4de84d,stroke:#333,color:#000
    style R2 fill:#4de84d,stroke:#333,color:#000
    style R3 fill:#4de84d,stroke:#333,color:#000
```

契约（contract）定义在 `android.provider.ContactsContract` 中：

| 表（Table） | URI | 描述（Description） |
|-------------|-----|-------------------|
| `Contacts` | `content://com.android.contacts/contacts` | 聚合的联系人 |
| `RawContacts` | `content://com.android.contacts/raw_contacts` | 每个账户的原始联系人 |
| `Data` | `content://com.android.contacts/data` | 单个数据项 |

### 27.4.3 数据行类型

每个数据行都有一个 `mimetype` 列，用于确定其类型。`DataRowHandler` 层次结构根据 MIME 类型分发 CRUD 操作：

```
packages/providers/ContactsProvider/src/com/android/providers/contacts/
  DataRowHandlerForStructuredName.java
  DataRowHandlerForPhoneNumber.java
  DataRowHandlerForEmail.java
  DataRowHandlerForPhoto.java
  DataRowHandlerForOrganization.java
  DataRowHandlerForNickname.java
  DataRowHandlerForNote.java
  DataRowHandlerForStructuredPostal.java
  DataRowHandlerForGroupMembership.java
  DataRowHandlerForIdentity.java
  DataRowHandlerForIm.java
  DataRowHandlerForCustomMimetype.java
```

每个处理程序知道如何验证、规范化并索引其特定的数据类型。例如，`DataRowHandlerForPhoneNumber` 会对电话号码进行规范化以实现一致的查找。

### 27.4.4 联系人聚合

聚合是将来自不同账户的原始联系人合并为统一联系人的过程。存在两种聚合器实现：

```
packages/providers/ContactsProvider/src/com/android/providers/contacts/aggregation/
  AbstractContactAggregator.java     -- Base class
  ContactAggregator.java              -- Original algorithm (v4)
  ContactAggregator2.java             -- Newer algorithm (v5)
```

聚合算法：

```mermaid
flowchart TD
    A["New/Updated RawContact"] --> B["Compute Name Lookup Keys"]
    B --> C["Search for Matching Candidates"]
    C --> D["Score Each Candidate"]
    D --> E{Score > Threshold?}
    E -- Yes --> F["Merge into Existing Contact"]
    E -- No --> G["Create New Contact"]

    subgraph "Scoring Factors"
        H["Name Match"]
        I["Phone Number Match"]
        J["Email Match"]
        K["Identity Match"]
        L["Nickname Match"]
    end

    D --> H
    D --> I
    D --> J
    D --> K
    D --> L

    style A fill:#4da6e8,stroke:#333,color:#000
    style F fill:#4de84d,stroke:#333,color:#000
    style G fill:#e8d44d,stroke:#333,color:#000
```

`ContactMatcher` 工具类计算原始联系人之间的匹配分数。用户还可以通过 `AggregationExceptions`（合并/分离）手动控制聚合。

### 27.4.5 URI匹配

ContactsProvider2 定义了一组广泛的 URI 代码：

```java
// ContactsProvider2.java (line 351)
public static final int CONTACTS                    = 1000;
public static final int CONTACTS_ID                 = 1001;
public static final int CONTACTS_LOOKUP             = 1002;
public static final int CONTACTS_LOOKUP_ID          = 1003;
public static final int CONTACTS_ID_DATA            = 1004;
public static final int CONTACTS_FILTER             = 1005;

public static final int RAW_CONTACTS                = 2002;
public static final int RAW_CONTACTS_ID             = 2003;
public static final int RAW_CONTACTS_ID_DATA        = 2004;

public static final int DATA                        = 3000;
public static final int DATA_ID                     = 3001;
public static final int PHONES                      = 3002;
public static final int EMAILS                      = 3005;
public static final int POSTALS                     = 3009;
```

### 27.4.6 联系人查找键

联系人通过查找键（lookup keys）而非行 ID 唯一标识，因为 ID 在聚合过程中可能发生变化。查找键对组成原始联系人进行编码：

```
content://com.android.contacts/contacts/lookup/0n3A412B507430/5
                                                ^^^^^^^^^^^^^  ^
                                                lookup_key     contact_id (hint)
```

`ContactLookupKey` 类解析此键以在重新聚合后仍能定位联系人。

### 27.4.7 企业联系人

`ContactsProvider2` 通过 `EnterpriseContactsCursorWrapper` 和 `EnterprisePolicyGuard` 支持跨配置文件（工作资料）的联系人查找。当查询 `Contacts.ENTERPRISE_CONTENT_URI` 时，提供者会透明地查询工作资料的联系人提供者并合并结果。

### 27.4.8 权限

```java
// ContactsProvider2.java (line 254-255)
private static final String READ_PERMISSION = "android.permission.READ_CONTACTS";
private static final String WRITE_PERMISSION = "android.permission.WRITE_CONTACTS";
```

此外，`MANAGE_SIM_ACCOUNTS` 和 `SET_DEFAULT_ACCOUNT` 权限控制 SIM 卡联系人管理和默认账户配置。

### 27.4.9 ContactsDatabaseHelper

联系人数据库模式是 AOSP 中最复杂的模式之一：

```
packages/providers/ContactsProvider/src/com/android/providers/contacts/ContactsDatabaseHelper.java
```

在 `ContactsDatabaseHelper.Tables` 中定义的关键表：

| 表（Table） | 用途（Purpose） |
|-------------|-----------------|
| `contacts` | 聚合的联系人 |
| `raw_contacts` | 每个账户的原始联系人 |
| `data` | 数据项（电话、电子邮件等） |
| `mimetypes` | MIME 类型注册表 |
| `accounts` | 账户名称/类型对 |
| `name_lookup` | 用于聚合的规范化名称索引 |
| `phone_lookup` | 规范化的电话号码索引 |
| `groups` | 联系人分组 |
| `agg_exceptions` | 手动聚合覆盖 |
| `settings` | 每个账户的设置 |
| `directories` | 联系人目录（GAL 等） |
| `search_index` | 全文搜索索引 |
| `deleted_contacts` | 用于同步的墓碑记录 |
| `presence` | 即时通讯在线状态 |
| `photo_files` | 照片文件元数据 |

在 `ContactsDatabaseHelper.Views` 中定义的视图：

| 视图（View） | 用途（Purpose） |
|-------------|-----------------|
| `view_contacts` | 反范式化的联系人视图 |
| `view_data` | 与原始联系人和联系人连接后的数据 |
| `view_raw_contacts` | 包含账户信息的原始联系人 |
| `view_entities` | 用于同步的实体视图 |
| `view_stream_items` | 社交动态数据 |

### 27.4.10 搜索索引

`ContactsProvider2` 维护一个全文搜索索引，用于快速联系人查找。`SearchIndexManager` 将所有可搜索联系人数据的标记化版本填充到 `search_index` 表中：

```
packages/providers/ContactsProvider/src/com/android/providers/contacts/SearchIndexManager.java
```

搜索索引同时支持前缀匹配（用于实时即打即搜）和标记匹配。`FtsQueryBuilder` 根据用户输入构建 SQLite FTS 查询。

### 27.4.11 目录支持

联系人目录代表远程联系人源，例如企业全局地址列表（GAL）。当应用查询 `Contacts.CONTENT_FILTER_URI` 时，提供者可以将查询分发到所有已注册的目录并合并结果：

```java
// ContactsProvider2.java
private ContactDirectoryManager mContactDirectoryManager;
```

`ContactDirectoryManager` 通过查询所有已安装的软件包来发现那些声明支持目录的提供者，从而找到目录提供者。

### 27.4.12 同步适配器集成

联系人支持 Android 同步框架。同步适配器（例如 Google 联系人同步、Exchange ActiveSync）使用特殊权限写入 `RawContacts` 和 `Data` 表。`CALLER_IS_SYNCADAPTER` 查询参数会修改行为：

- 当设置时，提供者跳过聚合（同步适配器管理聚合）
- 当设置时，删除为硬删除而非软删除
- `dirty` 标志不会在变更时自动设置

这在 URI 中指示：

```
content://com.android.contacts/raw_contacts?caller_is_syncadapter=true
    &account_name=user@gmail.com&account_type=com.google
```

### 27.4.13 个人资料联系人

一个特殊的“个人资料”联系人代表设备所有者。它被单独存储，并拥有自己的 `ProfileProvider`（在内部是 `ContactsProvider2` 的一部分）。个人资料 URI 使用不同的路径：

```
content://com.android.contacts/profile
content://com.android.contacts/profile/raw_contacts
content://com.android.contacts/profile/data
```

`ProfileAggregator` 单独处理个人资料联系人的聚合，与常规联系人分开。

### 27.4.14 VCard 导出

`ContactsProvider2` 支持通过 `openAssetFile()` 方法将联系人导出为 vCard 格式。当应用打开一个具有 `text/x-vcard` MIME 类型的联系人 URI 时，提供者使用 `VCardComposer` 对联系人进行序列化：

```java
// ContactsProvider2.java imports
import com.android.vcard.VCardComposer;
import com.android.vcard.VCardConfig;
```

### 27.4.15 联系人选择器（Android 17）

读取联系人历来意味着需要持有 `READ_CONTACTS` 权限，即使应用只需要一个电话号码，也会授予其整个通讯录的访问权限。Android 17 新增了一个选择器，只返回用户选择的联系人数据，而调用方应用无需联系人权限。契约（contract）位于框架中的 `frameworks/base/core/java/android/provider/ContactsPickerSessionContract.java`，选择器本身是一个新的系统应用，位于 `packages/apps/ContactsPicker`。整个 API 受 `enable_system_contacts_picker` 标志（`@FlaggedApi`）控制。

应用通过 `startActivityForResult()` 使用 `ACTION_PICK_CONTACTS` 操作（`"android.provider.action.PICK_CONTACTS"`，契约的第 105 行）启动选择器。必需的 `EXTRA_PICK_CONTACTS_REQUESTED_DATA_FIELDS` 附件列出了应用需要的 MIME 类型（电话、电子邮件、邮政地址等，取自 `ContactsContract.CommonDataKinds`）；选择器既会将列表过滤到具有这些字段之一的联系人，也会将返回的列限制为这些字段。`EXTRA_PICK_CONTACTS_MATCH_ALL_DATA_FIELDS`、`EXTRA_PICK_CONTACTS_SELECTION_LIMIT`（默认 50，最大 100）以及标准的 `EXTRA_ALLOW_MULTIPLE` 用于调整选择。只有系统应用能够解析此操作；文档字符串指出第三方处理程序会被忽略。

结果并非联系人数据本身，而是一次性指向该数据的指针。在选择之后，持有 `READ_CONTACTS` 权限的选择器应用解析所选行，并将一个会话（session）插入到 `ContactsPickerSessionProvider`（`packages/apps/ContactsPicker` 通过 `packages/providers/ContactsProvider/src/com/android/providers/contacts/picker/ContactsPickerSessionProvider.java` 中的提供者进行写入）。该提供者存储所选的 `ContactsContract.Data` 行 ID 以及请求应用的 UID，然后返回一个形式为 `content://com.android.contacts.picker.sessions/sessions/<session_id>` 的会话 URI。该会话 URI 通过携带 `FLAG_GRANT_READ_URI_PERMISSION` 的结果 `Intent` 传回给调用方，因此调用方仅对该 URI 获得临时读取权限，别无其他。查询会话 URI 会从 `ContactsContract.Data` 表中投影出所选字段的行；如果传递选择条件或选择参数，则会抛出 `UnsupportedOperationException`，因为用户已经完成了选择。写入会话行本身受 `signature|privileged` 权限 `MANAGE_CONTACTS_PICKER_SESSION` 保护，因此只有选择器可以代表请求方创建会话。

下图显示了三个进程之间的会话交接。

```mermaid
sequenceDiagram
    participant App as "Calling app (no READ_CONTACTS)"
    participant Picker as "ContactsPicker (system app)"
    participant Provider as "ContactsPickerSessionProvider"
    App->>Picker: "startActivityForResult(ACTION_PICK_CONTACTS, requested fields)"
    Note over Picker: "User selects contacts"
    Picker->>Provider: "insert(selected Data row IDs, requester UID)"
    Provider-->>Picker: "session URI"
    Picker-->>App: "RESULT_OK + session URI<br/>(FLAG_GRANT_READ_URI_PERMISSION)"
    App->>Provider: "query(session URI, projection)"
    Provider-->>App: "Cursor over selected ContactsContract.Data rows"
```

会话是短暂的。`ContactsPickerSessionProvider` 安排每日 `ContactsPickerJobService` 清理，删除超过 24 小时的会话；当表达到 `MAX_SESSION_COUNT`（5000）时，插入操作会修剪最旧的行。向后兼容性通过同一个选择器应用实现：其 `AndroidManifest.xml` 同时为 `ACTION_PICK_CONTACTS` 和旧版 `Intent.ACTION_PICK` 注册了 intent 过滤器，而 `ContactsPickerAction`（`packages/apps/ContactsPicker/src/com/android/contactspicker/config/ContactsPickerAction.kt`）记录了启动它的操作。对于旧版 `ACTION_PICK`，选择器返回旧的结果格式（一个或多个联系人内容 URI）；对于 `ACTION_PICK_CONTACTS`，它返回上述单个会话 URI。已有的使用 `ACTION_PICK` 的应用保持不变，并继续通过相同的 UI 提供服务。

---
## 27.5 CalendarProvider

### 27.5.1 概述

`CalendarProvider2` 管理日历事件、参与者、提醒和重复事件实例。

```
packages/providers/CalendarProvider/src/com/android/providers/calendar/CalendarProvider2.java
```

```java
// CalendarProvider2.java (line 104)
public class CalendarProvider2 extends SQLiteContentProvider
        implements OnAccountsUpdateListener {
```

请注意，`CalendarProvider2` 扩展了 `SQLiteContentProvider`，这是一个便捷基类，可自动将操作包装在 SQLite 事务中。

### 27.5.2 日历数据模型

```mermaid
erDiagram
    Calendars ||--o{ Events : "has"
    Events ||--o{ Attendees : "has"
    Events ||--o{ Reminders : "has"
    Events ||--o{ Instances : "expanded to"
    Calendars ||--o{ Colors : "uses"
    Events ||--o{ CalendarAlerts : "triggers"

    Calendars {
        int _id PK
        string account_name
        string account_type
        string name
        int color
        int visible
    }

    Events {
        int _id PK
        int calendar_id FK
        string title
        long dtstart
        long dtend
        string rrule
        string rdate
        string duration
        int allDay
    }

    Instances {
        int event_id FK
        long begin
        long end
        int startDay
        int endDay
    }

    Attendees {
        int event_id FK
        string attendeeName
        string attendeeEmail
        int attendeeStatus
    }

    Reminders {
        int event_id FK
        int minutes
        int method
    }
```

### 27.5.3 内容 URI

合约定义在 `android.provider.CalendarContract` 中：

| URI | 描述 |
|-----|------|
| `content://com.android.calendar/calendars` | 日历账户 |
| `content://com.android.calendar/events` | 日历事件 |
| `content://com.android.calendar/instances/when/<start>/<end>` | 指定范围内的扩展实例 |
| `content://com.android.calendar/attendees` | 事件参与者 |
| `content://com.android.calendar/reminders` | 事件提醒 |
| `content://com.android.calendar/calendar_alerts` | 已触发的提醒 |
| `content://com.android.calendar/colors` | 日历/事件颜色 |
| `content://com.android.calendar/syncstate` | 同步适配器状态 |

### 27.5.4 重复事件展开

CalendarProvider 最复杂的职责之一是将重复事件（iCalendar RRULE/RDATE）展开为具体实例。`CalendarInstancesHelper` 类计算展开窗口，并在 `Instances` 表中生成行：

```java
// CalendarProvider2.java
private CalendarInstancesHelper mInstancesHelper;
```

展开依赖于 `calendarcommon2` 库：

```java
// Imports in CalendarProvider2.java
import com.android.calendarcommon2.EventRecurrence;
import com.android.calendarcommon2.RecurrenceProcessor;
import com.android.calendarcommon2.RecurrenceSet;
```

当查询命中 `Instances` URI 时，CalendarProvider 检查展开窗口是否覆盖请求的时间范围，必要时进一步展开。

### 27.5.5 闹钟管理

`CalendarAlarmManager` 为事件提醒安排 Android 闹钟。当事件的提醒时间到达时，闹钟触发，`CalendarProvider` 向 `CalendarAlerts` 表写入一条记录，进而触发通知。

### 27.5.6 跨配置文件日历

`CrossProfileCalendarHelper` 允许受管理的配置文件（工作配置文件）根据企业策略与个人配置文件共享日历数据：

```java
// CalendarProvider2.java (line 200)
protected CrossProfileCalendarHelper mCrossProfileCalendarHelper;
```

### 27.5.7 权限

日历数据受以下权限保护：

```
android.permission.READ_CALENDAR
android.permission.WRITE_CALENDAR
```

### 27.5.8 CalendarDatabaseHelper

日历数据库模式包含以下表：

```
packages/providers/CalendarProvider/src/com/android/providers/calendar/CalendarDatabaseHelper.java
```

| 表（来自 CalendarDatabaseHelper.Tables） | 用途 |
|-------------------------------------------|------|
| `Calendars` | 日历账户 |
| `Events` | 事件定义 |
| `Instances` | 扩展的事件实例 |
| `Attendees` | 事件参与者 |
| `Reminders` | 事件提醒 |
| `CalendarAlerts` | 已触发的日历提醒 |
| `Colors` | 日历和事件颜色 |
| `ExtendedProperties` | 同步适配器扩展 |
| `EventsRawTimes` | 事件的原始时间值 |
| `CalendarCache` | 缓存时区数据 |
| `SyncState` | 同步适配器状态 |

视图提供预先联接的数据：

| 视图（来自 CalendarDatabaseHelper.Views） | 内容 |
|--------------------------------------------|------|
| `view_events` | 事件与日历联接 |

### 27.5.9 实例展开细节

实例展开算法对于重复事件至关重要。假设每周一的会议从一月重复到十二月。日历不是存储 52 个单独事件，而是存储一个带有 RRULE 的事件：

```
RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20261231T235959Z
```

当客户端查询 `Instances` 表获取一个时间范围（例如 2026 年 3 月）时，`CalendarInstancesHelper` 使用 `RecurrenceProcessor` 计算该重复事件在范围内发生的实例：

```mermaid
sequenceDiagram
    participant App as Calendar App
    participant CP2 as CalendarProvider2
    participant CIH as CalendarInstancesHelper
    participant RP as RecurrenceProcessor

    App->>CP2: query(instances/when/<start>/<end>)
    CP2->>CIH: Is expansion range sufficient?
    alt Range needs expansion
        CIH->>CIH: Query all recurring events
        loop For each recurring event
            CIH->>RP: expand(rrule, dtstart, range)
            RP-->>CIH: List of instance times
            CIH->>CIH: Insert into Instances table
        end
    end
    CP2->>CP2: Query Instances table with JOIN to Events
    CP2-->>App: Cursor with expanded instances
```

展开维护一个缓存窗口。如果查询落在已展开的窗口内，则无需再次展开。最小展开跨度为两个月：

```java
// CalendarProvider2.java (line 275)
private static final long MINIMUM_EXPANSION_SPAN =
        2L * 31 * 24 * 60 * 60 * 1000;
```

### 27.5.10 CalendarContract URI 匹配

`CalendarProvider2` 使用广泛的 `UriMatcher`。部分 URI 模式及其匹配代码：

```java
private static final int CALENDARS                    = 1;
private static final int CALENDARS_ID                 = 2;
private static final int INSTANCES                    = 3;
private static final int INSTANCES_BY_DAY             = 4;
private static final int EVENTS                       = 7;
private static final int EVENTS_ID                    = 8;
private static final int ATTENDEES                    = 9;
private static final int ATTENDEES_ID                 = 10;
private static final int REMINDERS                    = 15;
private static final int REMINDERS_ID                 = 16;
private static final int CALENDAR_ALERTS              = 17;
private static final int CALENDAR_ALERTS_ID           = 18;
private static final int CALENDARS_ID_EVENTS          = 21;
private static final int EVENTS_ID_EXCEPTIONS         = 23;
private static final int COLORS                       = 25;
private static final int SYNCSTATE                    = 28;
```

### 27.5.11 事件变更追踪

CalendarProvider 出于同步目的追踪事件变更。当事件被修改时，提供者将其标记为脏数据，并记录最后修改它的同步适配器：

```java
// CalendarProvider2.java (line 213)
private static final String SQL_UPDATE_EVENT_SET_DIRTY_AND_MUTATORS = "UPDATE " +
        Tables.EVENTS + " SET " +
        Events.DIRTY + "=1," +
        Events.MUTATORS + "=? " +
        " WHERE " + Events._ID + "=?";
```

`MUTATORS` 列允许同步适配器过滤掉自身所做的更改，防止无限同步循环。

### 27.5.12 搜索

CalendarProvider 支持在事件标题、描述、地点以及参与者姓名/电子邮件中进行全文搜索。搜索查询被分词，每个词与这些字段匹配：

```java
// CalendarProvider2.java (line 366)
private static final String[] SEARCH_COLUMNS = new String[] {
    CalendarContract.Events.TITLE,
    CalendarContract.Events.DESCRIPTION,
    CalendarContract.Events.EVENT_LOCATION,
    ATTENDEES_EMAIL_CONCAT,
    ATTENDEES_NAME_CONCAT
};
```

搜索使用 SQL `LIKE` 并配合自定义转义字符（`#`）来处理查询中的特殊字符：

```java
// CalendarProvider2.java (line 342)
private static final String SEARCH_ESCAPE_CHAR = "#";
// (line 349)
private static final Pattern SEARCH_ESCAPE_PATTERN =
    Pattern.compile("([%_" + SEARCH_ESCAPE_CHAR + "])");
```

---
## 27.6 SettingsProvider

### 27.6.1 概述

`SettingsProvider` 与其他内容提供者不同。它在其主要数据路径上不使用 SQLite（尽管存在遗留迁移路径）。相反，它将设置作为 XML 文件存储在设备的系统目录中，由 `SettingsState` 类管理。

```
frameworks/base/packages/SettingsProvider/src/com/android/providers/settings/SettingsProvider.java
```

```java
// SettingsProvider.java (line 201)
public class SettingsProvider extends ContentProvider {
```

### 27.6.2 三大设置命名空间

设置根据不同的安全级别分为三个命名空间：

```mermaid
graph TD
    subgraph "Settings Namespaces"
        A["Settings.System<br/>(dangerous permission)<br/>Per-user, per-device"]
        B["Settings.Secure<br/>(signature permission)<br/>Per-user, per-device"]
        C["Settings.Global<br/>(signature permission)<br/>Shared across users"]
    end

    subgraph "Storage"
        D["settings_system.xml<br/>/data/system/users/{user_id}/"]
        E["settings_secure.xml<br/>/data/system/users/{user_id}/"]
        F["settings_global.xml<br/>/data/system/users/0/"]
    end

    A --> D
    B --> E
    C --> F

    style A fill:#4de84d,stroke:#333,color:#000
    style B fill:#4da6e8,stroke:#333,color:#000
    style C fill:#e87d4d,stroke:#333,color:#000
```

| 命名空间 | 权限级别 | 按用户？ | 典型设置 |
|-----------|-----------------|-----------|-----------------|
| `System` | 危险（`WRITE_SETTINGS`） | 是 | 屏幕亮度、字体大小、铃声 |
| `Secure` | 签名 | 是 | 默认输入法、无障碍设置 |
| `Global` | 签名 | 否（共享） | ADB 已启用、设备已配置、飞行模式 |

此外，还存在两个内部命名空间：

```java
// SettingsProvider.java (line 208-212)
public static final String TABLE_SYSTEM = "system";
public static final String TABLE_SECURE = "secure";
public static final String TABLE_GLOBAL = "global";
public static final String TABLE_SSAID  = "ssaid";   // Android ID per app
public static final String TABLE_CONFIG = "config";   // DeviceConfig flags
```

### 27.6.3 call() 方法优化

`SettingsProvider` 的所有读写操作都通过 `call()` 方法路由，而不是通过 `query()` / `insert()` / `update()`。这是一个显著的性能优化，因为 `call()` 避免了游标创建和结果集的 Binder 序列化开销：

```java
// SettingsProvider.java (line 463)
@Override
public Bundle call(String method, String name, Bundle args) {
    final int requestingUserId = getRequestingUserId(args);
    final int callingDeviceId = getDeviceId();
    switch (method) {
        case Settings.CALL_METHOD_GET_CONFIG -> {
            Setting setting = getConfigSetting(name);
            return packageValueForCallResult(...);
        }
        case Settings.CALL_METHOD_GET_GLOBAL -> {
            Setting setting = getGlobalSetting(name);
            return packageValueForCallResult(...);
        }
        case Settings.CALL_METHOD_GET_SECURE -> {
            Setting setting = getSecureSetting(name, requestingUserId, callingDeviceId);
            // ...
        }
        case Settings.CALL_METHOD_GET_SYSTEM -> {
            Setting setting = getSystemSetting(name, requestingUserId, callingDeviceId);
            // ...
        }
        case Settings.CALL_METHOD_PUT_GLOBAL -> { /* ... */ }
        case Settings.CALL_METHOD_PUT_SECURE -> { /* ... */ }
        case Settings.CALL_METHOD_PUT_SYSTEM -> { /* ... */ }
        // ... RESET, SET_ALL, etc.
    }
}
```

在客户端，`Settings.System.getString()`、`Settings.Secure.getInt()` 等方法都通过 `ContentResolver.call()` 并使用相应的方法名进行调用，完全绕过了查询/游标路径。

### 27.6.4 代际追踪

SettingsProvider 实现了一种基于代际（generation）的缓存协议。每个设置命名空间都有一个代际计数器，每次变更时递增。客户端（通过 `Settings` 类）在本地缓存值，仅在代际发生更改时才重新获取：

```
frameworks/base/packages/SettingsProvider/src/com/android/providers/settings/GenerationRegistry.java
```

这意味着，如果自上次读取后某个设置没有变化，则读取该设置不需要进行 IPC 调用。代际索引通过共享内存 `MemoryIntArray` 暴露给客户端，因此客户端可以轮询当前代际而无需任何 Binder 往返；只有代际不匹配时才强制调用 `call()`。

### 27.6.5 命名空间之间的设置迁移

在 Android 的发展历史中，设置曾经在命名空间之间移动。提供者维护了迁移表：

```java
// SettingsProvider.java (line 304-328)
static final Set<String> sSecureMovedToGlobalSettings = new ArraySet<>();
static final Set<String> sSystemMovedToGlobalSettings = new ArraySet<>();
static final Set<String> sSystemMovedToSecureSettings = new ArraySet<>();
static final Set<String> sGlobalMovedToSecureSettings = new ArraySet<>();
static final Set<String> sGlobalMovedToSystemSettings = new ArraySet<>();
```

当客户端在错误的命名空间中查询某个设置时，提供者会透明地重定向到正确的命名空间。

### 27.6.6 验证

目标 API 为 22 及以上的应用不能向 System 命名空间添加任意键。提供者会对照一组已注册的验证器对值进行验证：

```
frameworks/base/packages/SettingsProvider/src/android/provider/settings/validators/
  SystemSettingsValidators.java
  SecureSettingsValidators.java
  GlobalSettingsValidators.java
  Validator.java
  InclusiveIntegerRangeValidator.java
  InclusiveFloatRangeValidator.java
  DiscreteValueValidator.java
  ComponentNameListValidator.java
```

### 27.6.7 系统服务

SettingsProvider 还注册了两个系统服务：

```java
// SettingsProvider.java (line 457-458)
ServiceManager.addService("settings", new SettingsService(this));
ServiceManager.addService("device_config", new DeviceConfigService(this));
```

`device_config` 服务暴露了 `TABLE_CONFIG` 命名空间，用于功能标志和服务器推送的配置。

### 27.6.8 虚拟设备支持（设备感知设置）

SettingsProvider 支持针对每个虚拟设备的设置覆盖，该功能在 Android 17 时引入设备感知特性。每次进入 `call()` 时都会捕获请求的用户和调用设备：

```java
// SettingsProvider.java (line 464-465)
final int requestingUserId = getRequestingUserId(args);
final int callingDeviceId = getDeviceId();
```

当调用上下文与某个虚拟设备（例如辅助显示器或远程显示会话）关联时，提供者首先查找设备特定的值，如果该虚拟设备没有覆盖值，则回退到默认设备的设置：

```java
// SettingsProvider.java (line 485-488)
if (callingDeviceId != Context.DEVICE_ID_DEFAULT
        && (setting == null || setting.isNull())) {
    setting = getSecureSetting(name, requestingUserId, Context.DEVICE_ID_DEFAULT);
}
```

根据设备 ID 如何参与设置键（第 27.6.10 节），存在两个重要约束：

1. 设备感知覆盖仅适用于 `Secure` 和 `System` 命名空间。`Global`、`config` 和 `ssaid` 设置从不按设备作用域划分。
2. 虚拟设备覆盖故意 *不* 持久化到 XML。虚拟设备是临时的，因此 `system_server` 仅在内存中保存设备特定值，并在虚拟设备消失时使其消失。

### 27.6.9 SettingsState 类

每个设置命名空间由一个 `SettingsState` 实例支持，该实例处理内存存储和 XML 持久化：

```
frameworks/base/packages/SettingsProvider/src/com/android/providers/settings/SettingsState.java
```

```java
// SettingsState.java (line 99)
public class SettingsState {
```

`SettingsState` 将设置作为 `HashMap<String, Setting>` 存储在内存中。每个 `Setting` 封装了名称、值、默认值、包名、标签以及在恢复期间是否保留。

持久化模型是写后刷（write-behind）：变更立即记录在内存中，并异步刷新到 XML。但是，对于关键设置（如 `DEVICE_PROVISIONED`），写入是同步的：

```java
// SettingsProvider.java (line 292)
private static final Set<String> CRITICAL_GLOBAL_SETTINGS = new ArraySet<>();
static {
    CRITICAL_GLOBAL_SETTINGS.add(Settings.Global.DEVICE_PROVISIONED);
}

private static final Set<String> CRITICAL_SECURE_SETTINGS = new ArraySet<>();
static {
    CRITICAL_SECURE_SETTINGS.add(Settings.Secure.USER_SETUP_COMPLETE);
}
```

### 27.6.10 设置键派生

设置由复合键标识，该复合键包含设置类型、用户 ID 和设备 ID：

```java
// SettingsState.java
public static int makeKey(int type, int userId, int deviceId) { ... }
public static boolean isGlobalSettingsKey(int key) { ... }
public static boolean isSecureSettingsKey(int key) { ... }
public static boolean isSystemSettingsKey(int key) { ... }
public static boolean isConfigSettingsKey(int key) { ... }
```

这使得同一个 `SettingsRegistry` 可以通过统一的键空间管理所有用户和虚拟设备的设置。

### 27.6.11 SettingsRegistry

`SettingsRegistry`（`SettingsProvider` 的内部类）管理所有 `SettingsState` 实例。它负责：

- 为新用户和设备创建设置状态
- 将基于 SQLite 的旧设置迁移到 XML 格式
- 确保设置目录存在
- 管理设置的备份和恢复

```java
// SettingsProvider.java
@GuardedBy("mLock")
private SettingsRegistry mSettingsRegistry;
```

### 27.6.12 DeviceConfig（配置命名空间）

`TABLE_CONFIG` 命名空间为 `android.provider.DeviceConfig` 提供支持，后者提供服务器推送的功能标志和实验配置。该命名空间不直接对应用开放；只有系统组件和服务器推送机制可以读写它。

DeviceConfig 的同步模式：

```java
// SettingsProvider.java (line 537)
case Settings.CALL_METHOD_SET_SYNC_DISABLED_MODE_CONFIG -> {
    final int mode = getSyncDisabledMode(args);
    setSyncDisabledModeConfig(mode);
}
```

三种同步模式是：

- `SYNC_DISABLED_MODE_NONE` — 正常运行
- `SYNC_DISABLED_MODE_UNTIL_REBOOT` — 在下次重启前禁用
- `SYNC_DISABLED_MODE_PERSISTENT` — 持久禁用

### 27.6.13 设置回退文件

SettingsProvider 会为设置文件创建回退副本，用于崩溃恢复：

```java
// SettingsProvider.java (line 268)
public static final int WRITE_FALLBACK_SETTINGS_FILES_JOB_ID = 1;
public static final long ONE_DAY_INTERVAL_MILLIS = 24 * 60 * 60 * 1000L;
```

`WriteFallbackSettingsFilesJobService` 每天运行一次，将当前设置文件复制到回退位置。如果某个设置文件损坏，系统可以从回退中恢复。

### 27.6.14 即时应用设置

即时应用（无需安装即可运行的应用）对设置的访问受到限制。仅可读取已加入白名单的设置子集：

```java
// SettingsProvider.java (line 272-274)
private static final Set<String> OVERLAY_ALLOWED_GLOBAL_INSTANT_APP_SETTINGS = new ArraySet<>();
private static final Set<String> OVERLAY_ALLOWED_SYSTEM_INSTANT_APP_SETTINGS = new ArraySet<>();
private static final Set<String> OVERLAY_ALLOWED_SECURE_INSTANT_APP_SETTINGS = new ArraySet<>();
```

这些白名单由可覆盖配置的资源数组填充。
## 27.7 文档提供者（DocumentsProvider）与存储访问框架（Storage Access Framework）

### 27.7.1 概述

存储访问框架（Storage Access Framework，SAF）于 Android 4.4 引入，为从任意来源（本地存储、云盘、USB 设备或网络共享）访问文档提供了统一 API。其核心是 `DocumentsProvider`，它是 `ContentProvider` 的一个抽象子类：

```
frameworks/base/core/java/android/provider/DocumentsProvider.java
frameworks/base/core/java/android/provider/DocumentsContract.java
```

```java
// DocumentsProvider.java (line 149)
public abstract class DocumentsProvider extends ContentProvider {
```

### 27.7.2 URI 结构

文档提供者（DocumentsProvider）使用层级式 URI 方案：

```
content://<authority>/root                          -- All roots
content://<authority>/root/<rootId>                  -- Single root
content://<authority>/root/<rootId>/recent           -- Recent documents
content://<authority>/root/<rootId>/search           -- Search results
content://<authority>/document/<documentId>          -- Single document
content://<authority>/document/<documentId>/children -- Children of a directory
content://<authority>/tree/<treeId>/document/<docId> -- Document within a tree
```

这些模式通过 `registerAuthority()` 注册：

```java
// DocumentsProvider.java (line 196)
private void registerAuthority(String authority) {
    mAuthority = authority;
    mMatcher = new UriMatcher(UriMatcher.NO_MATCH);
    mMatcher.addURI(mAuthority, "root",                    MATCH_ROOTS);
    mMatcher.addURI(mAuthority, "root/*",                  MATCH_ROOT);
    mMatcher.addURI(mAuthority, "root/*/recent",           MATCH_RECENT);
    mMatcher.addURI(mAuthority, "root/*/search",           MATCH_SEARCH);
    mMatcher.addURI(mAuthority, "document/*",              MATCH_DOCUMENT);
    mMatcher.addURI(mAuthority, "document/*/children",     MATCH_CHILDREN);
    mMatcher.addURI(mAuthority, "tree/*/document/*",       MATCH_DOCUMENT_TREE);
    mMatcher.addURI(mAuthority, "tree/*/document/*/children", MATCH_CHILDREN_TREE);
    mMatcher.addURI(mAuthority, "trash",                   MATCH_TRASH);
}
```

### 27.7.3 根节点与文档

存储访问框架（SAF）模型包含两个主要概念：

**根节点（Roots）** 代表顶级入口点（如 SD 卡、Google Drive 账户、下载文件夹）：

```java
// DocumentsContract.Root columns
Root.COLUMN_ROOT_ID       // Unique ID for this root
Root.COLUMN_FLAGS         // Capabilities (create, search, etc.)
Root.COLUMN_ICON          // Root icon resource
Root.COLUMN_TITLE         // Display title
Root.COLUMN_SUMMARY       // One-line summary
Root.COLUMN_DOCUMENT_ID   // ID of the root directory document
Root.COLUMN_AVAILABLE_BYTES // Free space
```

**文档（Documents）** 可以是文件（具有特定 MIME 类型）或目录（MIME 类型为 `Document.MIME_TYPE_DIR`）：

```java
// DocumentsContract.Document columns
Document.COLUMN_DOCUMENT_ID  // Stable unique ID
Document.COLUMN_MIME_TYPE    // MIME type or vnd.android.document/directory
Document.COLUMN_DISPLAY_NAME // User-visible name
Document.COLUMN_FLAGS        // Capabilities per-document
Document.COLUMN_SIZE         // File size
Document.COLUMN_LAST_MODIFIED // Modification timestamp
```

### 27.7.4 安全模型

文档提供者（DocumentsProvider）实施严格的安全模型：

1. 提供者必须要求 `android.permission.MANAGE_DOCUMENTS` 权限：

```java
// DocumentsProvider.java (line 170, check at line 180)
@Override
public void attachInfo(Context context, ProviderInfo info) {
    // ...
    if (!android.Manifest.permission.MANAGE_DOCUMENTS.equals(info.readPermission)
            || !android.Manifest.permission.MANAGE_DOCUMENTS.equals(info.writePermission)) {
        throw new SecurityException("Provider must be protected by MANAGE_DOCUMENTS");
    }
    // ...
}
```

2. 应用不能直接查询提供者，必须使用 Intent：
   - `Intent.ACTION_OPEN_DOCUMENT` —— 选取现有文档
   - `Intent.ACTION_CREATE_DOCUMENT` —— 创建新文档
   - `Intent.ACTION_OPEN_DOCUMENT_TREE` —— 选取目录

3. 系统的文档选择器界面（DocumentsUI）持有 `MANAGE_DOCUMENTS` 权限并代理所有访问，它会向发起请求的应用授予窄范围的 URI 权限。

### 27.7.5 树 URI

`ACTION_OPEN_DOCUMENT_TREE` 授予对整个目录子树的访问权限。返回的树 URI 允许应用在该子树内对文档进行枚举、读取、写入和创建操作：

```java
// DocumentsProvider.java (line 222)
public boolean isChildDocument(String parentDocumentId, String documentId) {
    return false;  // Subclasses must implement for tree access
}
```

`enforceTree()` 方法验证通过树授权访问的文档 URI 确实是所授权树根的子孙节点。

### 27.7.6 抽象方法

`DocumentsProvider` 的子类必须实现以下方法：

| 方法 | 用途 |
|------|------|
| `queryRoots()` | 返回所有可用的根节点 |
| `queryDocument()` | 返回单个文档的元数据 |
| `queryChildDocuments()` | 列出目录的子项 |
| `openDocument()` | 返回用于读取/写入的 `ParcelFileDescriptor` |
| `createDocument()` | 在目录中创建新文档 |
| `deleteDocument()` | 删除文档 |
| `renameDocument()` | 重命名文档 |

较新的可选方法包括 `trashDocument()`、`restoreDocumentFromTrash()` 和 `findDocumentPath()`。

### 27.7.7 内置的 DocumentsProvider

AOSP 内置了多个 DocumentsProvider 实现：

- **ExternalStorageProvider** —— 暴露 `/storage/*` 卷
- **MediaDocumentsProvider** —— 按类型（图片、视频、音频）分类暴露媒体文件
- **DownloadStorageProvider** —— 暴露下载的文件

```
packages/providers/MediaProvider/src/com/android/providers/media/MediaDocumentsProvider.java
```

```mermaid
graph TD
    subgraph "Storage Access Framework"
        A["DocumentsUI<br/>(system picker)"]
    end

    subgraph "Document Providers"
        B["ExternalStorageProvider<br/>Local files"]
        C["MediaDocumentsProvider<br/>Media collections"]
        D["DownloadStorageProvider<br/>Downloads"]
        E["Cloud Provider<br/>(3rd party)"]
    end

    A --> B
    A --> C
    A --> D
    A --> E

    style A fill:#4da6e8,stroke:#333,color:#000
    style B fill:#4de84d,stroke:#333,color:#000
    style C fill:#4de84d,stroke:#333,color:#000
    style D fill:#4de84d,stroke:#333,color:#000
    style E fill:#e8d44d,stroke:#333,color:#000
```

### 27.7.8 文档能力（标志位）

每个文档通过标志位声明其能力：

```java
// DocumentsContract.Document
public static final int FLAG_SUPPORTS_THUMBNAIL    = 1;
public static final int FLAG_SUPPORTS_WRITE        = 1 << 1;
public static final int FLAG_SUPPORTS_DELETE        = 1 << 2;
public static final int FLAG_DIR_SUPPORTS_CREATE    = 1 << 3;
public static final int FLAG_DIR_PREFERS_GRID       = 1 << 4;
public static final int FLAG_DIR_PREFERS_LAST_MODIFIED = 1 << 5;
public static final int FLAG_VIRTUAL_DOCUMENT       = 1 << 9;
public static final int FLAG_SUPPORTS_COPY          = 1 << 10;
public static final int FLAG_SUPPORTS_MOVE          = 1 << 11;
public static final int FLAG_SUPPORTS_REMOVE        = 1 << 12;
public static final int FLAG_SUPPORTS_RENAME        = 1 << 13;
public static final int FLAG_SUPPORTS_SETTINGS      = 1 << 17;
```

根节点能力使用其自身的标志位集：

```java
// DocumentsContract.Root
public static final int FLAG_LOCAL_ONLY     = 1 << 1;
public static final int FLAG_SUPPORTS_CREATE = 1 << 2;
public static final int FLAG_SUPPORTS_RECENTS = 1 << 3;
public static final int FLAG_SUPPORTS_SEARCH  = 1 << 4;
public static final int FLAG_SUPPORTS_IS_CHILD = 1 << 5;
public static final int FLAG_SUPPORTS_EJECT   = 1 << 6;
```

### 27.7.9 虚拟文档

“虚拟文档”（带有 `FLAG_VIRTUAL_DOCUMENT` 标志）是指没有原生文件表示，但可按需转换的文档。例如，存储在云端的 Google Docs 文档可能是虚拟的——通过 `openTypedDocument()` 可作为 PDF 或 DOCX 打开，但不存在可供下载的原始文件。

### 27.7.10 DocumentsContract 辅助类

`DocumentsContract` 提供了处理文档 URI 的静态辅助方法。这些是应用和系统选择器使用的主要 API：

```java
// Key methods in DocumentsContract
public static Uri buildDocumentUri(String authority, String documentId) { ... }
public static Uri buildTreeDocumentUri(String authority, String treeDocumentId) { ... }
public static Uri buildChildDocumentsUri(String authority, String parentDocumentId) { ... }
public static String getDocumentId(Uri documentUri) { ... }
public static String getTreeDocumentId(Uri treeUri) { ... }
public static boolean isTreeUri(Uri uri) { ... }
```

### 27.7.11 最近文档

支持 `Root.FLAG_SUPPORTS_RECENTS` 的提供者必须实现 `queryRecentDocuments()`，该方法返回最近修改或访问过的文档。DocumentsUI 中的系统“最近”视图会汇总所有提供者的最近文档。

### 27.7.12 DocumentsUI 系统应用

`DocumentsUI` 系统应用（位于 `packages/apps/DocumentsUI`）是用户交互的标准文件选择器。它：

1. 查询所有已注册的 `DocumentsProvider` 实现，获取其根节点
2. 在所有根节点间展示统一的导航界面
3. 处理搜索委托给提供者
4. 向发起请求的应用授予 URI 权限

```mermaid
graph TD
    subgraph "App starts ACTION_OPEN_DOCUMENT"
        A["App calls<br/>startActivityForResult()"]
    end

    subgraph "DocumentsUI"
        B["Shows all Provider roots"]
        C["User navigates & selects"]
        D["Grants URI permission"]
    end

    subgraph "App receives result"
        E["onActivityResult()<br/>receives content:// URI"]
        F["App calls openInputStream(uri)"]
    end

    A --> B
    B --> C
    C --> D
    D --> E
    E --> F

    style B fill:#4da6e8,stroke:#333,color:#000
    style D fill:#4de84d,stroke:#333,color:#000
```

---
## 27.8 ContentObserver 与变更通知

### 27.8.1 观察者模式（Observer Pattern）

Android 的内容提供者框架包含内置的观察者模式，允许组件在数据变化时接收通知。该模式通过三个协作类实现：

```
frameworks/base/core/java/android/database/ContentObserver.java
frameworks/base/core/java/android/content/ContentResolver.java  (registerContentObserver / notifyChange)
```

### 27.8.2 ContentObserver

`ContentObserver` 是一个抽象类，用于接收变更回调：

```java
// frameworks/base/core/java/android/database/ContentObserver.java (line 41)
public abstract class ContentObserver {
    public ContentObserver(Handler handler) {
        mHandler = handler;
        mExecutor = null;
    }

    // Override progression (oldest to newest):
    public void onChange(boolean selfChange) { }

    public void onChange(boolean selfChange, @Nullable Uri uri) {
        onChange(selfChange);
    }

    public void onChange(boolean selfChange, @Nullable Uri uri, @NotifyFlags int flags) {
        onChange(selfChange, uri);
    }

    public void onChange(boolean selfChange, @NonNull Collection<Uri> uris,
            @NotifyFlags int flags) {
        for (Uri uri : uris) {
            onChange(selfChange, uri, flags);
        }
    }
}
```

多个 `onChange()` 重载构成了委托链。较新的重载提供更多信息（URI、标志、用户句柄）并委托给较旧的重载以实现向后兼容。

### 27.8.3 注册（Registration）

观察者通过 `ContentResolver` 进行注册：

```java
// ContentResolver.java (line 2762)
public final void registerContentObserver(@NonNull Uri uri,
        boolean notifyForDescendants, @NonNull ContentObserver observer) {
    // ...
}
```

`notifyForDescendants` 参数控制当注册 URI 的后代 URI 发生变更时，是否通知该观察者。例如，用 `notifyForDescendants=true` 注册 `content://media/external` 后，当 `content://media/external/images/media/42` 变更时，也会触发通知。

### 27.8.4 通知（Notification）

提供者（或任何能访问 `ContentResolver` 的代码）触发通知：

```java
// ContentResolver.java (line 2862)
public void notifyChange(@NonNull Uri uri, @Nullable ContentObserver observer) {
    notifyChange(uri, observer, true /* sync to network */);
}

public void notifyChange(@NonNull Uri uri, @Nullable ContentObserver observer,
        @NotifyFlags int flags) {
    // ...
}

public void notifyChange(@NonNull Collection<Uri> uris,
        @Nullable ContentObserver observer, @NotifyFlags int flags) {
    // ...
}
```

通知标志：

```java
// ContentResolver.java (lines 693-746)
public static final int NOTIFY_SYNC_TO_NETWORK = 1 << 0;  // Trigger sync
public static final int NOTIFY_SKIP_NOTIFY_FOR_DESCENDANTS = 1 << 1;
public static final int NOTIFY_INSERT = 1 << 2;
public static final int NOTIFY_UPDATE = 1 << 3;
public static final int NOTIFY_DELETE = 1 << 4;
public static final int NOTIFY_NO_DELAY = 1 << 15;
```

### 27.8.5 通知流程（The Notification Flow）

```mermaid
sequenceDiagram
    participant CP as ContentProvider
    participant CR as ContentResolver
    participant CS as ContentService (system_server)
    participant CO as ContentObserver

    CP->>CR: notifyChange(uri, null, flags)
    CR->>CS: notifyChange(uri, observer, flags, userId)
    CS->>CS: Find registered observers<br/>matching this URI
    CS->>CO: onChange(selfChange, uri, flags)

    Note over CS: Delivery happens via<br/>the observer's Handler/Executor
```

`ContentService`（运行在 `system_server` 中）维护了一个按 URI 组织的已注册观察者树形结构。当调用 `notifyChange()` 时，它会遍历该树以查找所有匹配的观察者，同时考虑 `notifyForDescendants` 标志。

### 27.8.6 批量通知（Batch Notifications）

自 Android 11 起，提供者可以将多个 URI 变更合并为单个通知：

```java
getContext().getContentResolver().notifyChange(
    List.of(uri1, uri2, uri3),
    null,  // observer
    ContentResolver.NOTIFY_INSERT
);
```

这降低了在批量操作期间观察者被多次调用的开销。

### 27.8.7 传输层（The Transport Layer）

`ContentObserver` 包含一个内部类 `Transport`，它实现了 `IContentObserver`——这是 `ContentService` 用于跨进程边界传递通知的 Binder 接口：

```java
// ContentObserver.java
public IContentObserver getContentObserver() {
    synchronized (mLock) {
        if (mTransport == null) {
            mTransport = new Transport(this);
        }
        return mTransport;
    }
}
```

传输层确保 `onChange()` 在正确的线程上分发（即构造时指定的 `Handler` 或 `Executor`）。

### 27.8.8 常见用法模式（Common Usage Patterns）

**模式 1：观察联系人变更**

```java
ContentObserver observer = new ContentObserver(new Handler(Looper.getMainLooper())) {
    @Override
    public void onChange(boolean selfChange, @Nullable Uri uri) {
        // Refresh contacts list
    }
};
getContentResolver().registerContentObserver(
    ContactsContract.Contacts.CONTENT_URI,
    true,  // notify for descendants
    observer
);
```

**模式 2：CursorLoader 自动刷新**

`CursorLoader` 会自动在其查询的 URI 上注册一个 `ContentObserver`。当提供者调用 `notifyChange()` 时，加载器会重新查询并将新的游标传递到 `onLoadFinished()`。这就是为什么提供者在数据变更后必须调用 `notifyChange()`——它驱动 UI 刷新周期。

**模式 3：提供者端通知**

```java
// Inside a ContentProvider subclass:
@Override
public Uri insert(Uri uri, ContentValues values) {
    long id = db.insert(TABLE, null, values);
    Uri insertedUri = ContentUris.withAppendedId(uri, id);
    getContext().getContentResolver().notifyChange(insertedUri, null);
    return insertedUri;
}
```

### 27.8.9 同步到网络标志（Sync-to-Network Flag）

`NOTIFY_SYNC_TO_NETWORK` 标志告诉同步框架，该变更应传播到网络（即触发上传同步）：

```java
// ContentResolver.java
public static final int NOTIFY_SYNC_TO_NETWORK = 1 << 0;
```

当同步适配器进行本地修改时，通常会省略此标志以避免触发另一个同步周期。当用户进行本地修改时，则会设置此标志以确保变更到达服务器。

### 27.8.10 ContentService 架构（ContentService Architecture）

`ContentService` 运行在 `system_server` 中，管理内容观察者的全局注册表：

```
frameworks/base/services/core/java/com/android/server/content/ContentService.java
```

其职责包括：

1. **观察者注册** —— 维护 URI 到观察者的树形映射
2. **变更通知分发** —— 在 `notifyChange()` 时遍历观察者树，并对每个匹配的观察者调用 `onChange()`
3. **同步调度** —— 当设置了 `NOTIFY_SYNC_TO_NETWORK` 时触发同步适配器运行
4. **跨用户通知** —— 确保为特定用户注册的观察者仅接收该用户的通知

观察者树按 URI 段层次化组织，从而为 `notifyForDescendants` 功能提供高效的前缀匹配。

### 27.8.11 通知合并（Notification Coalescing）

提供者在单个批次中经常执行多次变更（例如，同步期间插入 100 个联系人）。如果不合并，这将触发 100 次独立的观察者通知，导致 UI 刷新 100 次。

两种策略解决此问题：

1. **批量通知** —— 提供者延迟调用 `notifyChange()` 直到批次完成，然后在父 URI 上触发单个通知。
2. **基于集合的通知** —— 使用 `notifyChange(Collection<Uri>, ...)` 重载在单个回调中传递所有变更的 URI。

CalendarProvider 使用带有广播超时的去抖（debounce）策略：

```java
// CalendarProvider2.java (line 385)
private static final long UPDATE_BROADCAST_TIMEOUT_MILLIS =
    DateUtils.SECOND_IN_MILLIS;
```

在 1 秒窗口内的任何变更通知都会被折叠为一次广播。另一个 `SYNC_UPDATE_BROADCAST_TIMEOUT_MILLIS`（30 秒）则将同步适配器产生的更嘈杂的变更流合并。

### 27.8.12 通过 setNotificationUri 实现游标自动刷新

当提供者从 `query()` 返回一个 `Cursor` 时，它应该在游标上调用 `setNotificationUri()`：

```java
Cursor c = db.query(...);
c.setNotificationUri(getContext().getContentResolver(), uri);
return c;
```

这会使游标在指定 URI 上注册一个 `ContentObserver`。当该 URI 上调用 `notifyChange()` 时，游标的 `onChange()` 会触发，进而通知任何正在监视它的 `CursorLoader` 重新查询。

这种机制正是实现"加载数据、观察变更、自动刷新"模式而无需任何显式轮询的基础：

```mermaid
graph TD
    A["CursorLoader.loadInBackground()"] --> B["ContentResolver.query()"]
    B --> C["Cursor with<br/>notification URI"]
    C --> D["ContentObserver<br/>registered on URI"]

    E["Some mutation happens"] --> F["provider.notifyChange(uri)"]
    F --> G["ContentService dispatches<br/>to Cursor's observer"]
    G --> H["Cursor.onChange()"]
    H --> I["CursorLoader detects change"]
    I --> J["CursorLoader.forceLoad()"]
    J --> A

    style C fill:#4da6e8,stroke:#333,color:#000
    style F fill:#4de84d,stroke:#333,color:#000
```

---
## 27.9 跨进程数据共享（Cross-Process Data Sharing）

### 27.9.1 权限模型（Permission Model）

内容提供者（Content providers）使用分层权限模型：

```mermaid
graph TD
    A["Incoming Request"] --> B{Provider exported?}
    B -- No --> C["Deny (unless same UID)"]
    B -- Yes --> D{"Check read/write<br/>permission"}
    D -- Denied --> E{"Check path<br/>permissions"}
    E -- Denied --> F{"Check URI<br/>permissions"}
    F -- Denied --> G["Return empty cursor<br/>or throw SecurityException"]
    D -- Granted --> H["Allow"]
    E -- Granted --> H
    F -- Granted --> H

    style A fill:#4da6e8,stroke:#333,color:#000
    style H fill:#4de84d,stroke:#333,color:#000
    style G fill:#e87d4d,stroke:#333,color:#000
```

### 27.9.2 提供者级权限（Provider-Level Permissions）

最简单的权限模型使用提供者声明的读取和写入权限：

```xml
<provider
    android:readPermission="com.example.READ"
    android:writePermission="com.example.WRITE"
    ... />
```

任何拥有相应权限的调用方都可以完全访问该提供者。

### 27.9.3 路径权限（Path Permissions）

`PathPermission` 允许对特定的 URI 路径进行更细粒度的控制：

```xml
<provider ...>
    <path-permission
        android:pathPrefix="/private/"
        android:readPermission="com.example.READ_PRIVATE"
        android:writePermission="com.example.WRITE_PRIVATE" />
</provider>
```

当提供者级权限检查失败时，会在 `ContentProvider.Transport` 中检查路径权限：

```java
// ContentProvider.java -- inside Transport
private int enforceReadPermission(...) {
    // 1. Check provider-level readPermission
    // 2. Check each PathPermission that matches the URI
    // 3. Check URI permission grants
}
```

### 27.9.4 URI 权限授权（URI Permission Grants）

URI 授权是最灵活的权限机制。它们允许临时访问特定的 URI，而无需调用方持有任何永久权限。

**通过 Intent 授权：**

```java
Intent intent = new Intent(Intent.ACTION_VIEW);
intent.setData(contentUri);
intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
startActivity(intent);
```

**通过代码授权：**

```java
grantUriPermission("com.example.other",
    contentUri,
    Intent.FLAG_GRANT_READ_URI_PERMISSION);
```

**提供者必须声明支持：**

```xml
<provider
    android:grantUriPermissions="true"
    ... />
```

或者针对特定路径：

```xml
<provider ...>
    <grant-uri-permission android:pathPrefix="/shared/" />
</provider>
```

### 27.9.5 URI 授权管理（URI Grant Management）

系统服务 `UriGrantsManager` 跟踪活动的 URI 权限授权：

```java
// frameworks/base/core/java/android/app/UriGrantsManager.java
```

`UriGrantsManagerService` 会持久化存储授权，并且对于带有 `FLAG_GRANT_PERSISTABLE_URI_PERMISSION` 的授权，可以在重启后继续存在。

```mermaid
sequenceDiagram
    participant App1 as App A (sender)
    participant AMS as ActivityManagerService
    participant UGM as UriGrantsManager
    participant App2 as App B (receiver)
    participant CP as ContentProvider

    App1->>AMS: startActivity(intent + FLAG_GRANT_READ_URI_PERMISSION)
    AMS->>UGM: grantUriPermission(appB, uri, READ)
    UGM->>UGM: Record grant: {uid, uri, mode, time}
    AMS->>App2: Launch activity with data=uri

    App2->>CP: query(uri)
    CP->>CP: Transport.enforceReadPermission()
    CP->>UGM: checkUriPermission(uri, callingUid, READ)
    UGM-->>CP: GRANTED
    CP-->>App2: Cursor
```

### 27.9.6 可持久化的 URI 权限（Persistable URI Permissions）

对于长期访问（例如，用户通过 SAF 选择文件），应用可以获取可持久化的权限：

```java
getContentResolver().takePersistableUriPermission(uri,
    Intent.FLAG_GRANT_READ_URI_PERMISSION);
```

这些权限在重启后仍然存在，并由系统跟踪。应用可以查询其已持久化的权限：

```java
List<UriPermission> perms = getContentResolver().getPersistedUriPermissions();
```

### 27.9.7 跨用户访问（Cross-User Access）

内容提供者支持系统组件的跨用户 URI 访问。一个 URI 可以嵌入用户 ID：

```
content://10@com.android.contacts/contacts
```

`ContentProvider.Transport` 会去除这个用户 ID 前缀，并验证调用方是否拥有 `INTERACT_ACROSS_USERS` 或 `INTERACT_ACROSS_USERS_FULL` 权限。

对于克隆用户（clone profiles），某些授权（authorities）会被重定向。`MediaProvider` 被显式处理：

```java
// ContentProvider.java (line 162)
public static boolean isAuthorityRedirectedForCloneProfile(String authority) {
    return MediaStore.AUTHORITY.equals(authority);
}
```

### 27.9.8 AttributionSource 链（The AttributionSource Chain）

现代内容提供者的 IPC 携带了一个 `AttributionSource`，它不仅描述了直接的调用方，还描述了整个调用方链：

```java
// IContentProvider interface
Cursor query(@NonNull AttributionSource attributionSource, Uri url, ...)
```

这对于 App A 将访问权委托给 App B，然后 App B 再调用提供者的场景至关重要。提供者可以在归因链中看到两个应用，并验证原始调用方是否已获授权。

### 27.9.9 AppOps 集成（AppOps Integration）

除了静态权限之外，内容提供者还集成了 `AppOpsManager` 以进行运行时权限强制执行。`Transport` 类在将操作委托给提供者之前会检查 AppOps：

```java
// ContentProvider.java (Transport inner class)
volatile AppOpsManager mAppOpsManager = null;
volatile int mReadOp = AppOpsManager.OP_NONE;
volatile int mWriteOp = AppOpsManager.OP_NONE;
```

这使得系统能够在运行时撤销访问权限（例如，当用户通过设置禁用某个权限时），而无需重启进程。

### 27.9.10 权限执行流程详解（Permission Enforcement Flow in Detail）

`ContentProvider.Transport` 内的完整权限执行流程遵循以下决策树：

```mermaid
flowchart TD
    A["Incoming Request"] --> B{Is testing mode?}
    B -- Yes --> Z["Allow (no checks)"]
    B -- No --> C{"Same UID<br/>as provider?"}
    C -- Yes --> Z
    C -- No --> D{Provider exported?}
    D -- No --> E["SecurityException"]
    D -- Yes --> F{"Check provider-level<br/>permission"}
    F -- Granted --> Z
    F -- Not Granted --> G{"Check path-level<br/>permissions"}
    G -- Granted --> Z
    G -- Not Granted --> H{"Check URI<br/>permission grants"}
    H -- Granted --> Z
    H -- Not Granted --> I{Check AppOps}
    I -- Allowed --> Z
    I -- Denied --> J["For query: return empty cursor<br/>For others: SecurityException"]

    style Z fill:#4de84d,stroke:#333,color:#000
    style E fill:#e87d4d,stroke:#333,color:#000
    style J fill:#e87d4d,stroke:#333,color:#000
```

对于 `query()` 操作，权限拒绝不会抛出异常。相反，会返回一个包含正确列名的空游标（cursor）。这保持了 API 兼容性，并防止应用在运行时权限被撤销时崩溃。

对于 `insert()`、`update()` 和 `delete()`，权限拒绝会抛出 `SecurityException`。

### 27.9.11 URI 授权持久化（URI Grant Persistence）

URI 权限授权可以是临时的或持久的：

**临时授权** 持续到接收组件（Activity）完成，或者由于内存压力被系统撤销。它们通过以下方式创建：

```java
intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION
              | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
```

**持久授权** 在重启后仍然存在，并且必须由接收方显式获取：

```java
intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION
              | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION);
// ...
// In the receiving Activity:
getContentResolver().takePersistableUriPermission(uri,
    Intent.FLAG_GRANT_READ_URI_PERMISSION);
```

系统限制每个应用持久化的 URI 权限数量（通常为 512），以防止无限制增长。

### 27.9.12 grantUriPermission 栈（The grantUriPermission Stack）

当调用 `grantUriPermission()` 时，会进行以下验证：

1. 调用方的 UID 必须拥有该 URI 或具有 `GRANT_URI_PERMISSION` 权限
2. 提供者必须设置 `grantUriPermissions="true"` 或有匹配的 `<grant-uri-permission>` 元素
3. 目标包必须存在
4. 授权被记录在 `UriGrantsManagerService` 中

```mermaid
sequenceDiagram
    participant App as Source App
    participant AMS as ActivityManagerService
    participant UGM as UriGrantsManagerService
    participant CP as ContentProvider

    App->>AMS: grantUriPermission(targetPkg, uri, flags)
    AMS->>CP: checkGrantUriPermission()
    CP->>CP: Does provider allow URI grants?
    CP->>CP: Does URI match grant patterns?
    CP-->>AMS: Permission check result
    AMS->>UGM: grantUriPermissionUnchecked()
    UGM->>UGM: Record: {sourceUid, targetUid, uri, flags}
    UGM->>UGM: If persistent: write to XML
```

### 27.9.13 ContentProviderOperation 安全性（ContentProviderOperation Security）

通过 `applyBatch()` 进行的批量操作继承与单个调用相同的权限模型。批处理中的每个操作都会独立检查。然而，由于整个批处理通过一次 IPC 调用完成，权限检查仅对外层的 `applyBatch()` 调用执行一次，批处理内的各个操作被认为是可信的。

这意味着，如果一个应用拥有对提供者的写入权限，它可以在单个批处理中执行插入、更新和删除的任何混合操作。

### 27.9.14 DEPRECATE_DATA_COLUMNS 机制（The DEPRECATE_DATA_COLUMNS Mechanism）

`ContentResolver` 中的 `DEPRECATE_DATA_COLUMNS` 机制透明地将文件路径转换为内容 URI：

```java
// ContentResolver.java (line 132 and line 145)
public static final boolean DEPRECATE_DATA_COLUMNS = true;
public static final String DEPRECATE_DATA_PREFIX = "/mnt/content/";
```

当应用从 MediaStore 读取 `_data` 列并得到类似 `/mnt/content/0@media/external/images/media/42` 的路径时，FUSE 层会拦截任何打开此路径的尝试，并将其重定向到 `ContentResolver.openFileDescriptor()`，后者会执行适当的权限检查。

这种迁移路径允许依赖文件路径的旧应用继续工作，同时仍能强制执行限定存储（scoped storage）权限。
## 27.10 Android 17 对内容提供者的更改

Android 17（SDK 37，代号 Cinnamon Bun）未对内容提供者模型进行大规模重新设计；`IContentProvider` 结构、`Transport` 权限流程以及 `CursorWindow` 传输均保持不变。更改具有针对性：文件打开模式的强化、`ContentProviderClient` 更精确的 ANR 契约，以及设备感知设置的形式化。本节汇集了这些更改。

### 27.10.1 文件打开模式净化

如第 27.1.11 节所述，`ContentProvider.Transport` 现在在权限检查和委派之前，会将每个 `openFile()` / `openAssetFile()` 的模式字符串通过 `validateFileMode()` 进行处理。其动机是一项安全修复：之前，请求读取打开（`r`）但意外（或恶意）设置了截断（`t`）或追加（`a`）位的调用者，可能通过看似读取路径的方式引发写入操作。现在，当写入位 `w` 不存在时，Transport 会静默地剥离 `t` 和 `a` 位。

```mermaid
flowchart TD
    A["Caller: openFile(uri, mode)"] --> B["Transport.validateFileMode(mode)"]
    B --> C{"mode contains w?"}
    C -- "Yes" --> D["mode unchanged"]
    C -- "No" --> E["strip t and a bits"]
    D --> F["enforceFilePermission(updatedMode)"]
    E --> F
    F --> G["provider.openFile(uri, updatedMode)"]

    style A fill:#4da6e8,stroke:#333,color:#000
    style E fill:#e87d4d,stroke:#333,color:#000
    style G fill:#4de84d,stroke:#333,color:#000
```

此修复有意采取宽容策略（丢弃位，不抛出异常），以避免破坏传入松散模式字符串的应用，但最终效果是只读授权不再能被强制用于截断文件。

### 27.10.2 ContentProviderClient 取消时的 ANR

`ContentProviderClient.setDetectNotResponding(long)` 长期以来允许调用者设置一个看门狗：如果远程提供者调用阻塞时间超过配置的超时时间，提供者进程会被以 ANR 方式杀死。最初的超时是固定的，并且从发起调用的那一刻开始计时，这对于需要长时间运行且可取消的调用（例如合法的长时间运行但尊重 `CancellationSignal` 的 `query()` 或 `call()`）来说很不方便。

Android 17 新增了系统 API `setDetectNotRespondingOnCancel(long, long)`，由标志 `android.content.flags.enable_content_provider_client_anr_on_cancel` 控制：

```java
// frameworks/base/core/java/android/content/ContentProviderClient.java (line 222)
@SystemApi
@FlaggedApi(FLAG_ENABLE_CONTENT_PROVIDER_CLIENT_ANR_ON_CANCEL)
@RequiresPermission(android.Manifest.permission.REMOVE_TASKS)
public void setDetectNotRespondingOnCancel(
        @DurationMillisLong long timeoutFixedMillis,
        @DurationMillisLong long timeoutOnCancelMillis) {
    // ...
}
```

该方法配置了两个独立的超时时间：

| 参数 | 适用场景 | 计时起点 |
|-----------|-----------|--------------|
| `timeoutFixedMillis` | 所有调用（包括没有 `CancellationSignal` 的调用） | 发起调用时 |
| `timeoutOnCancelMillis` | 仅接受 `CancellationSignal` 的调用 | 取消信号触发时 |

因此，对于可取消的调用，看门狗衡量的是提供者响应取消所花费的时间，而不是调用已运行的时间。旧版 `setDetectNotResponding(long)` 现在是一个轻量包装器，其委派时使用零取消超时，因此现有调用者的行为与之前完全相同。

在内部，客户端在 `beforeRemote()` 中调度其看门狗可运行任务（`NotRespondingRunnable`、`CallNotCancelledRunnable`），并在 `afterRemote()` 中清除它们。Android 17 还新增了一个接受 `CancellationSignal` 的 `afterRemote()` 重载，以便客户端在调用返回后分离其取消监听器，从而防止在调用*完成之后*触发的取消导致 ANR 检测器触发（这是过去误报 ANR 的来源）。

### 27.10.3 ContentProviderClient 重构

独立于 ANR 相关工作的，`ContentProviderClient` 中每个操作的样板代码在 Android 17 中被整合。围绕每个远程调用的重复模式（启动看门狗、进行 Binder 调用、转换 `RemoteException` / `DeadObjectException`、解除看门狗）被提取为一小组辅助执行器和函数式接口。这是一次内部清理，没有 API 层面变化，但其效果是此文件中每个方法体现在比之前的版本短得多：每个公共方法都将其远程调用通过一个共享的执行器进行输送，该执行器负责 ANR 和异常处理。

### 27.10.4 设备感知设置

第 27.6.8 节描述的每虚拟设备设置机制在 Android 17 时期被提升为一等公民并有文档记录的行为。`call()` 快速路径和旧版变更路径都会通过 `getDeviceId()` 捕获调用设备 ID，并将其贯穿于设置键中（第 27.6.10 节），因此 `Secure` 和 `System` 设置可以携带一个虚拟设备覆盖值，当该值不存在时回退到默认设备值。如前所述，这些覆盖是有意短暂的（从不持久化），因为虚拟设备本身是短暂的，并且该机制仅限于 `Secure` 和 `System` 命名空间；`Global`、`config` 和 `ssaid` 仍然与设备无关。

---
## 27.11 CallLogProvider：一个具体的 Provider 示例

系统通话记录数据库位于 `packages/providers/CallLogProvider/` 中的内容提供者之后。这是一个有用的具体示例，因为它将一个真实的 `ContentProvider`（通话记录存储，通过 `android.provider.CallLog` URI 暴露）与一个位于同一包中的 `BackupAgent` 配对使用。备份部分由 `packages/providers/CallLogProvider/src/com/android/calllogbackup/CallLogBackupAgent.java` 实现，该类继承自 `android.app.backup.BackupAgent`，在备份和恢复期间通过同一个提供者读写通话行。

三个细节值得指出：

- **恢复时去重。** `CallLogBackupAgent` 不会盲目地重新插入每个备份的行。`removeDuplicateCalls()` 将传入的行与现有日志（以日期和号码为键）进行匹配，这样恢复到已有重叠历史的设备上就不会产生重复项。较新的批处理路径由 `packages/providers/CallLogProvider/calllogbackup_flags.aconfig` 中声明的 `batch_deduplication_enabled` 标志控制。
- **电话账户处理。** 通话行携带原始 `PhoneAccountHandle`（`PHONE_ACCOUNT_COMPONENT_NAME`、`PHONE_ACCOUNT_ID`、`PHONE_ACCOUNT_ADDRESS`）。在备份时，代理可以将电话账户的 ID 标记为等待迁移（`IS_PHONE_ACCOUNT_MIGRATION_PENDING`），这样恢复到具有不同 SIM 卡的设备时，可以根据 ICCID 而不是过时的组件名称来重新映射账户。
- **变更驱动的备份。** `CallLogChangeReceiver` 监听内部的 `CALL_LOG_CHANGE` 广播并调用 `BackupManager.dataChanged()`，因此对日志的编辑会安排一次新的备份过程，而不是仅仅依赖定期备份。

本章涵盖提供者机制；关于谁首先写入通话记录条目（通话服务和电话栈），请参见第 36 章「电话和 RIL」。
## 27.12 ContactsKeysProvider: 端到端加密联系人密钥

一个较新的提供程序 `packages/providers/ContactsKeysProvider/` 支持 `android.provider.E2eeContactKeysManager` API，并存储每个联系人的端到端加密（end-to-end-encryption）密钥。消息应用使用这些密钥来验证其通信联系人的身份。该提供程序类位于 `packages/providers/ContactsKeysProvider/src/com/android/providers/contactkeys/E2eeContactKeysProvider.java`；它声明了 authority `com.android.contactkeys.contactkeysprovider`，并带有 `@FlaggedApi` 注解，因此属于受标记控制的 API 表面的一部分（`E2eeContactKeysManager` 位于 `frameworks/base/core/java/android/provider/E2eeContactKeysManager.java`）。

它与本章前面介绍的 CRUD 风格提供程序形成了鲜明对比，因为它刻意**不**使用表模型。`query()`、`insert()`、`update()`、`delete()` 和 `getType()` 的重写都是空操作（no-ops）；所有操作都通过 `call()` 进行，该方法根据方法名称分发到各类操作，例如更新或插入联系人密钥、获取联系人的密钥以及管理设备自身的自密钥。访问权限受清单中 `<provider>` 上声明的标准 `READ_CONTACTS` 和 `WRITE_CONTACTS` 权限控制，此外在 `packages/providers/ContactsKeysProvider/src/com/android/providers/contactkeys/util/E2eeContactKeysPermissions.java` 中还有更细粒度的检查。有关端到端加密密钥验证背后的威胁模型，请参见第 40 章「安全」。
## 27.13 PartnerBookmarksProvider：只读的OEM书签

`packages/providers/PartnerBookmarksProvider/` 是一个紧凑的捆绑提供程序，用于暴露设备出厂时由原始设备制造商（OEM）或运营商（Carrier）附带的一组默认浏览器书签。该提供程序类（`packages/providers/PartnerBookmarksProvider/src/com/android/providers/partnerbookmarks/PartnerBookmarksProvider.java`）位于包 `com.android.providers.partnerbookmarks` 中，并注册了权限（authority）`com.android.partnerbookmarks`。浏览器在首次运行时，通过 `packages/providers/PartnerBookmarksProvider/src/com/android/providers/partnerbookmarks/PartnerBookmarksContract.java` 中的契约（contract）读取一次合作伙伴书签，并将其导入到自己的书签存储中。

此处介绍该提供程序有两个原因。首先，它是只读的：实现了 `query()`，但 `insert()`、`update()` 和 `delete()` 均抛出 `UnsupportedOperationException`。提供程序不必支持所有 CRUD 动词，仅暴露数据的提供程序通过拒绝修改调用（mutating calls）来声明这一点。其次，数据完全不来自 SQLite 数据库。提供程序从其自身资源（即字符串数组 `bookmarks`（交替存放标题和 URL 条目）以及 `res/values/` 中的 `bookmark_preloads` 图标数组）读取行数据，并通过 `MatrixCursor` 返回。OEM 通过叠加这些资源（而非通过写入提供程序）来定制预装的书签。

该契约暴露了一个表 `bookmarks`，地址为 `content://com.android.partnerbookmarks/bookmarks`，其行要么是书签（`BOOKMARK_TYPE_BOOKMARK`），要么是文件夹（`BOOKMARK_TYPE_FOLDER`）。导入过程期望有一个顶级文件夹，其 `PARENT` 为 `BOOKMARK_PARENT_ROOT_ID`；存在多个根级条目会导致导入失败，从而确保合作伙伴的书签树结构良好。网站图标（Favicon）和触摸图标（Touch-icon）分别作为 `FAVICON` 和 `TOUCHICON` 的二进制大对象（blob）列一并提供，以便浏览器无需网络请求即可显示它们。
## 27.14 动手实践

本节提供在 AOSP 构建或模拟器上探索内容提供者（Content Provider）的实操练习。

### 27.14.1 从 Shell 查询 MediaStore

使用 `content` shell 命令查询 MediaProvider：

```bash
# List all images on external storage
adb shell content query --uri content://media/external/images/media \
    --projection _id:_display_name:mime_type:_size

# Query a specific image by ID
adb shell content query --uri content://media/external/images/media/42

# List all audio files
adb shell content query --uri content://media/external/audio/media \
    --projection _id:title:artist:album:duration

# List mounted volumes
adb shell content query --uri content://media/external/fs_id
```

### 27.14.2 读写设置

```bash
# Read a system setting
adb shell settings get system screen_brightness

# Write a system setting
adb shell settings put system screen_brightness 128

# Read a secure setting
adb shell settings get secure default_input_method

# Read a global setting
adb shell settings get global airplane_mode_on

# List all settings in a namespace
adb shell settings list system
adb shell settings list secure
adb shell settings list global
```

### 27.14.3 查询联系人

```bash
# List all contacts
adb shell content query --uri content://com.android.contacts/contacts \
    --projection display_name

# List raw contacts
adb shell content query --uri content://com.android.contacts/raw_contacts \
    --projection _id:display_name_primary:account_name:account_type

# List all phone numbers
adb shell content query --uri content://com.android.contacts/data \
    --where "mimetype='vnd.android.cursor.item/phone_v2'"
```

### 27.14.4 查询日历事件

```bash
# List all calendars
adb shell content query --uri content://com.android.calendar/calendars \
    --projection _id:name:account_name:account_type

# List events
adb shell content query --uri content://com.android.calendar/events \
    --projection _id:title:dtstart:dtend:calendar_id
```

### 27.14.5 插入与删除内容

```bash
# Insert a new contact (raw contact + data)
adb shell content insert --uri content://com.android.contacts/raw_contacts \
    --bind account_type:s: --bind account_name:s:

# The above returns a URI like content://com.android.contacts/raw_contacts/1
# Then insert a name data row:
adb shell content insert --uri content://com.android.contacts/data \
    --bind raw_contact_id:i:1 \
    --bind mimetype:s:vnd.android.cursor.item/name \
    --bind data1:s:"Test User"

# Delete a contact
adb shell content delete --uri content://com.android.contacts/raw_contacts/1
```

### 27.14.6 观察内容变化

```bash
# Watch for changes to the media database
# (This starts a persistent process that logs changes)
adb shell content observe --uri content://media/external

# In another terminal, take a screenshot to trigger a media scan:
adb shell screencap /sdcard/Pictures/test_observe.png
adb shell am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE \
    -d file:///sdcard/Pictures/test_observe.png

# The first terminal should show a notification
```

### 27.14.7 转储 Provider 状态

```bash
# Dump MediaProvider state
adb shell dumpsys activity provider com.android.providers.media.MediaProvider

# Dump SettingsProvider state
adb shell dumpsys activity provider com.android.providers.settings/.SettingsProvider

# Dump ContactsProvider state
adb shell dumpsys activity provider com.android.providers.contacts/.ContactsProvider2
```

### 27.14.8 检查 SAF

```bash
# List DocumentsProvider roots
adb shell content query \
    --uri content://com.android.externalstorage.documents/root

# List children of a root
adb shell content query \
    --uri content://com.android.externalstorage.documents/document/primary%3A/children
```

### 27.14.9 编写一个最小化的 ContentProvider

创建一个简单的 provider 以理解其生命周期：

```java
public class NoteProvider extends ContentProvider {
    private static final String AUTHORITY = "com.example.notes";
    private static final Uri CONTENT_URI = Uri.parse("content://" + AUTHORITY + "/notes");
    private static final int NOTES = 1;
    private static final int NOTES_ID = 2;

    private static final UriMatcher sMatcher = new UriMatcher(UriMatcher.NO_MATCH);
    static {
        sMatcher.addURI(AUTHORITY, "notes", NOTES);
        sMatcher.addURI(AUTHORITY, "notes/#", NOTES_ID);
    }

    private SQLiteDatabase mDb;

    @Override
    public boolean onCreate() {
        SQLiteOpenHelper helper = new SQLiteOpenHelper(getContext(), "notes.db", null, 1) {
            @Override
            public void onCreate(SQLiteDatabase db) {
                db.execSQL("CREATE TABLE notes (_id INTEGER PRIMARY KEY, title TEXT, body TEXT)");
            }
            @Override
            public void onUpgrade(SQLiteDatabase db, int old, int neo) { }
        };
        mDb = helper.getWritableDatabase();
        return mDb != null;
    }

    @Override
    public Cursor query(Uri uri, String[] proj, String sel, String[] args, String order) {
        SQLiteQueryBuilder qb = new SQLiteQueryBuilder();
        qb.setTables("notes");
        switch (sMatcher.match(uri)) {
            case NOTES_ID:
                qb.appendWhere("_id=" + uri.getLastPathSegment());
                break;
        }
        Cursor c = qb.query(mDb, proj, sel, args, null, null, order);
        c.setNotificationUri(getContext().getContentResolver(), uri);
        return c;
    }

    @Override
    public Uri insert(Uri uri, ContentValues values) {
        long id = mDb.insert("notes", null, values);
        Uri result = ContentUris.withAppendedId(CONTENT_URI, id);
        getContext().getContentResolver().notifyChange(result, null);
        return result;
    }

    @Override
    public int update(Uri uri, ContentValues values, String sel, String[] args) {
        int count;
        switch (sMatcher.match(uri)) {
            case NOTES_ID:
                count = mDb.update("notes", values,
                    "_id=" + uri.getLastPathSegment(), null);
                break;
            default:
                count = mDb.update("notes", values, sel, args);
        }
        getContext().getContentResolver().notifyChange(uri, null);
        return count;
    }

    @Override
    public int delete(Uri uri, String sel, String[] args) {
        int count;
        switch (sMatcher.match(uri)) {
            case NOTES_ID:
                count = mDb.delete("notes",
                    "_id=" + uri.getLastPathSegment(), null);
                break;
            default:
                count = mDb.delete("notes", sel, args);
        }
        getContext().getContentResolver().notifyChange(uri, null);
        return count;
    }

    @Override
    public String getType(Uri uri) {
        switch (sMatcher.match(uri)) {
            case NOTES:    return "vnd.android.cursor.dir/vnd.example.note";
            case NOTES_ID: return "vnd.android.cursor.item/vnd.example.note";
            default:       return null;
        }
    }
}
```

在 AndroidManifest.xml 中注册：

```xml
<provider
    android:name=".NoteProvider"
    android:authorities="com.example.notes"
    android:exported="true"
    android:readPermission="com.example.READ_NOTES"
    android:writePermission="com.example.WRITE_NOTES"
    android:grantUriPermissions="true" />
```

### 27.14.10 追踪 Provider 的 IPC

使用系统追踪来观察内容提供者的 Binder 调用：

```bash
# Start a trace capturing activity manager and binder tags
adb shell atrace -t 10 -b 4096 am binder_driver -o /data/local/tmp/cp_trace.ctrace

# While tracing, perform some queries:
adb shell content query --uri content://settings/system/screen_brightness

# Pull and open the trace
adb pull /data/local/tmp/cp_trace.ctrace
# Open in https://ui.perfetto.dev/
```

在追踪结果中，你将看到：

1. 调用者线程上的 `query` 事务
2. Provider 的 Binder 线程上对应的 `onTransact(QUERY_TRANSACTION)`
3. 实际的 SQLite 查询（如果 provider 使用 SQLite）
4. 通过 Binder 返回的游标序列化结果

### 27.14.11 检查 Provider 的数据库

在 userdebug/eng 构建中，你可以直接检查 provider 的数据库：

```bash
# MediaProvider database
adb shell sqlite3 /data/data/com.android.providers.media.module/databases/external.db \
    ".schema files"

# ContactsProvider database
adb shell sqlite3 /data/data/com.android.providers.contacts/databases/contacts2.db \
    ".tables"

# CalendarProvider database
adb shell sqlite3 /data/data/com.android.providers.calendar/databases/calendar.db \
    "SELECT name FROM sqlite_master WHERE type='table'"
```

### 27.14.12 性能测试

测量内容提供者的查询延迟：

```bash
# Time a MediaStore query
adb shell "time content query --uri content://media/external/images/media \
    --projection _id --sort '_id ASC LIMIT 100'"

# Benchmark SettingsProvider (call-based fast path)
adb shell "time settings get system screen_brightness"

# Compare with a direct ContentResolver query (much slower for Settings)
adb shell "time content query --uri content://settings/system \
    --where 'name=\"screen_brightness\"'"
```

你将观察到 `settings get`（使用 `call()` 路径）显著快于查询路径，这验证了 SettingsProvider 的架构选择。

---
## 总结

本章从架构基础到具体实现，全面追踪了内容提供者机制。关键要点如下：

1. **「内容提供者（ContentProvider）」是一种 Binder 服务** —— `Transport` 内部类继承自 `ContentProviderNative`，使每个提供者都成为透明处理 IPC 的 Binder 桩。

2. **「内容解析器（ContentResolver）」是唯一入口** —— 所有数据访问都经过 `ContentResolver`，它负责解析授权、管理提供者生命周期，并处理稳定/不稳定引用。

3. **「URI 方案（URI scheme）」是寻址模型** —— 采用带有授权和路径分段的 `content://` URI 方案，为从 SQLite 数据库到云存储的任何数据源提供了统一的寻址方式。

4. **变更通知内置其中** —— `ContentObserver` 机制提供了高效且作用域为 URI 的变更通知，通过 `CursorLoader` 及类似构造驱动响应式 UI 模式。

5. **系统提供者高度专业化** —— `MediaProvider`（13,000+ 行）、`ContactsProvider`（三层聚合模型）、`CalendarProvider`（重复事件展开）和 `SettingsProvider`（基于调用的快速路径与生成跟踪）各自解决不同的领域问题，同时共享通用的 ContentProvider 框架。

6. **权限模型是分层的** —— 提供者级别权限、路径权限、URI 授权、AppOps 和归属来源协同工作，提供了既宽泛又细粒度的访问控制。

7. **Android 17 强化了边缘而非核心** —— 框架在 `Transport` 中增加了文件打开模式清理（截断/追加位在没有写入时丢弃）、针对 `ContentProviderClient` 的可取消感知 ANR 契约（`setDetectNotRespondingOnCancel`）、对该客户端远程调用样板代码的内部重构，以及面向 `Secure`/`System` 设置的有文档记录的设备感知路径。

### 引用的主要源文件

| 文件 | 描述 |
|------|------|
| `frameworks/base/core/java/android/content/ContentProvider.java` | 抽象基类（3,019 行） |
| `frameworks/base/core/java/android/content/ContentResolver.java` | 客户端门面（4,369 行） |
| `frameworks/base/core/java/android/content/ContentProviderNative.java` | Binder 桩（976 行） |
| `frameworks/base/core/java/android/content/ContentProviderClient.java` | 按授权划分的客户端，具备 ANR 检测（908 行） |
| `frameworks/base/core/java/android/content/IContentProvider.java` | IPC 接口 |
| `frameworks/base/core/java/android/database/ContentObserver.java` | 变更观察者 |
| `frameworks/base/core/java/android/database/CursorWindow.java` | 共享内存游标窗口 |
| `frameworks/base/core/java/android/provider/DocumentsProvider.java` | SAF 基类 |
| `frameworks/base/core/java/android/provider/DocumentsContract.java` | SAF 合约常量 |
| `packages/providers/MediaProvider/src/.../MediaProvider.java` | MediaStore 实现（13,610 行） |
| `packages/providers/MediaProvider/src/.../LocalUriMatcher.java` | 媒体 URI 路由 |
| `packages/providers/MediaProvider/src/.../MediaVolume.java` | 卷表示 |
| `packages/providers/MediaProvider/src/.../scan/ModernMediaScanner.java` | 媒体文件扫描器 |
| `packages/providers/ContactsProvider/src/.../ContactsProvider2.java` | 联系人实现 |
| `packages/providers/ContactsProvider/src/.../aggregation/AbstractContactAggregator.java` | 联系人聚合基类 |
| `packages/providers/ContactsProvider/src/.../aggregation/ContactAggregator2.java` | 现代聚合算法 |
| `packages/providers/CalendarProvider/src/.../CalendarProvider2.java` | 日历实现 |
| `frameworks/base/packages/SettingsProvider/src/.../SettingsProvider.java` | 设置实现 |
| `frameworks/base/packages/SettingsProvider/src/.../SettingsState.java` | 设置持久化 |
| `frameworks/base/packages/SettingsProvider/src/.../GenerationRegistry.java` | 缓存失效 |
| `packages/providers/PartnerBookmarksProvider/src/.../PartnerBookmarksProvider.java` | 只读 OEM 书签提供者 |