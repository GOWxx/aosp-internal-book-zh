# 第26章：PackageManagerService

PackageManagerService（PMS）是Android中应用生命周期管理的最重要的单一系统服务。它负责发现、解析、验证、安装、更新和移除设备上的每一个APK。它维护已安装包的权威数据库，强制执行权限策略，将intent解析到正确的组件，协调覆盖（overlay）系统，并为整个应用生态系统提供主干。在其模块树中拥有超过6,000个源文件，PMS可以说是整个Android框架中最复杂的子系统。

本章从头开始剖析PMS：从APK本身的结构入手，然后深入服务架构、启动时扫描、安装管道、权限模型、intent解析、拆分APK（split APKs）以及运行时资源覆盖（runtime resource overlay）系统。

---
## 26.1 APK 结构

Android 软件包（Android Package，APK）是一个具有明确定义内部布局的 ZIP 归档文件。设备上的每一个应用、系统服务、覆盖层（overlay）和共享库都以 APK（或拆分 APK 集合）的形式交付。理解其结构是理解 PMS 所做一切的前提。

### 26.1.1 APK 的解剖

APK 文件本质上是一个带有 `.apk` 扩展名的 ZIP 文件。当你解压一个典型的 APK 时，会找到以下顶层条目：

```
my-app.apk
  +-- AndroidManifest.xml          (binary XML, required)
  +-- classes.dex                   (DEX bytecode, required)
  +-- classes2.dex                  (optional additional DEX files)
  +-- resources.arsc                (compiled resource table)
  +-- res/                          (compiled resources: layouts, drawables, etc.)
  +-- lib/                          (native shared libraries)
  |     +-- armeabi-v7a/
  |     +-- arm64-v8a/
  |     +-- x86/
  |     +-- x86_64/
  +-- assets/                       (raw asset files, accessed via AssetManager)
  +-- META-INF/                     (signing information for v1 scheme)
  |     +-- MANIFEST.MF
  |     +-- CERT.SF
  |     +-- CERT.RSA
  +-- kotlin/                       (Kotlin metadata, optional)
  +-- stamp-cert-sha256             (source stamp certificate, optional)
```

每个组件都扮演着关键角色。

### 26.1.2 AndroidManifest.xml

清单是 APK 中最重要的文件。它声明了应用的包名、版本、组件（Activity、Service、BroadcastReceiver、ContentProvider）、权限、最低/目标 SDK 级别、硬件和软件功能要求等。在解析期间，PMS 读取此文件以填充其内部数据结构。

清单以**二进制 XML** 格式存储，而不是开发者编写的文本 XML。Android 资源打包工具（aapt2）在构建过程中将文本 XML 编译为紧凑的二进制表示。该二进制格式对字符串引用使用整数池索引，并使用扁平化的树结构，无需构建完整的 DOM 即可解析。

与 PMS 相关的关键清单属性：

| 属性 | 用途 |
|------|------|
| `package` | 唯一软件包标识符；PMS 中的主键 |
| `android:versionCode` | 用于更新比较的整数版本 |
| `android:versionName` | 人类可读的版本字符串 |
| `android:minSdkVersion` | 安装所需的最低 API 级别 |
| `android:targetSdkVersion` | 应用测试所针对的 API 级别 |
| `android:sharedUserId` | （已弃用）包间的 UID 共享 |
| `<uses-permission>` | 请求的运行时或安装时权限 |
| `<permission>` | 自定义权限定义 |
| `<application>` | 应用级元数据和组件容器 |
| `<activity>`、`<service>`、`<receiver>`、`<provider>` | 组件声明 |
| `<intent-filter>` | 组件的 Intent 匹配规则 |
| `<uses-library>` | 共享库依赖 |
| `<uses-split>` | 拆分 APK 依赖声明 |

PMS 中的 `MIN_INSTALLABLE_TARGET_SDK` 常量控制包要安装时必须声明的最低目标 SDK。在 `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java` 中定义如下：

```java
public static final int MIN_INSTALLABLE_TARGET_SDK =
        Flags.minTargetSdk24() ? Build.VERSION_CODES.N : Build.VERSION_CODES.M;
```

此安全措施阻止针对旧版 SDK 以规避现代隐私和安全 API 强制措施的恶意软件。

### 26.1.3 classes.dex

Dalvik 可执行文件（Dalvik Executable，DEX）包含编译后的应用字节码。当应用超过单个 DEX 文件的 65,536 方法限制时，单个 APK 可以包含多个 DEX 文件（`classes.dex`、`classes2.dex`……`classesN.dex`）（multidex）。

DEX 格式在 Android 官方文档中有详细说明，包括以下部分：

- **头（Header）**——魔数、校验和、SHA-1 签名、文件大小
- **字符串 ID（String IDs）**——文件中使用的所有字符串的池
- **类型 ID（Type IDs）**——对所有类型（类、基本类型）的引用
- **原型 ID（Proto IDs）**——方法原型（返回类型 + 参数类型）
- **字段 ID（Field IDs）**——字段引用
- **方法 ID（Method IDs）**——方法引用
- **类定义（Class Defs）**——带有访问标志、超类、接口的类定义
- **数据（Data）**——实际字节码、调试信息、注解

在安装过程中，PMS 与 ART（Android 运行时）子系统协调编译 DEX 文件。这个过程称为 **dexopt**，它将 DEX 字节码转换为优化的原生代码。PMS 中的 `DexOptHelper` 类管理此交互。

来自 `frameworks/base/services/core/java/com/android/server/pm/DexOptHelper.java`：

```java
/** Helper class for dex optimization operations in PackageManagerService. */
public final class DexOptHelper {
    @NonNull
    private static final ThreadPoolExecutor sDexoptExecutor =
            new ThreadPoolExecutor(1 /* corePoolSize */, 1 /* maximumPoolSize */,
                    60 /* keepAliveTime */, TimeUnit.SECONDS,
                    new LinkedBlockingQueue<Runnable>());
```

### 26.1.4 resources.arsc

编译后的资源表将资源 ID 映射到它们的值。`res/` 中定义的每个资源都有一个整数 ID（例如，`R.layout.activity_main = 0x7f0b001a`）。`resources.arsc` 文件包含从这些 ID 到实际值（字符串、尺寸、颜色）或 APK 内文件路径（布局、可绘制对象）的映射。

资源表的结构如下：

1. **字符串池（String Pool）**——所有资源引用的字符串
2. **包块（Package chunks）**——每个包一个（通常一个）
3. **类型规范块（Type spec chunks）**——与配置无关的类型信息
4. **类型块（Type chunks）**——特定于配置的资源值

此文件是第 26.8 节讨论的运行时资源覆盖层（Runtime Resource Overlay，RRO）系统的核心，该系统通过覆盖此表中的条目来工作。

### 26.1.5 lib/ 目录

`lib/` 目录包含按 ABI（应用二进制接口，Application Binary Interface）组织的原生共享库（`.so` 文件）。PMS 在安装期间将原生库提取到应用的原生库目录。

标准 ABI 子目录：

| 目录 | 架构 | 说明 |
|------|------|------|
| `armeabi-v7a/` | 32 位 ARM | 最常见的 32 位 |
| `arm64-v8a/` | 64 位 ARM | 最常见的 64 位 |
| `x86/` | 32 位 x86 | 模拟器、部分平板电脑 |
| `x86_64/` | 64 位 x86 | 模拟器、部分 Chromebook |
| `riscv64/` | 64 位 RISC-V | 新兴架构 |

PMS 使用 `NativeLibraryHelper` 在安装期间将原生库从 APK 复制到文件系统。`ScanPackageUtils` 中的 ABI 选择逻辑根据设备支持的 ABI 以及 APK 提供的内容确定要使用的 ABI 目录。

### 26.1.6 META-INF/ 与 APK 签名

`META-INF/` 目录包含 JAR 签名信息（v1 签名方案）。现代 Android 使用多种签名方案，这些方案已显著演变。

#### APK 签名方案 v1（JAR 签名）

最初的签名方案，继承自 Java JAR 签名。其工作原理如下：

1. 计算 ZIP 中每个文件的摘要
2. 将这些摘要记录在 `META-INF/MANIFEST.MF` 中
3. 使用开发者的密钥对 `MANIFEST.MF` 进行签名，生成 `CERT.SF`
4. 将证书和签名嵌入 `CERT.RSA`（或 `.DSA` / `.EC`）

**弱点：** v1 签名不保护 ZIP 元数据（本地文件头、中央目录）。攻击者可以在不使签名失效的情况下修改 ZIP 结构，如“Janus”漏洞（CVE-2017-13156）所示。

#### APK 签名方案 v2（Android 7.0+）

为解决 v1 的弱点而引入。v2 将**整个 APK** 作为二进制 blob 进行签名：

1. APK 被视为四个部分：
   - ZIP 中央目录之前的内容
   - ZIP 中央目录
   - 中央目录结尾
   - 签名块（插入在第 1 部分和第 2 部分之间）
2. 计算除签名块之外的所有部分的摘要
3. 摘要被签名并放置在 APK 签名块中

这使得在不使签名失效的情况下修改 APK 的任何部分成为不可能。

#### APK 签名方案 v3（Android 9.0+）

在 v2 的基础上扩展了**密钥轮换**支持。v3 引入了一个“轮换证明”结构，将新旧签名证书链接在一起。这允许开发者轮换其签名密钥，而不会失去更新现有安装的能力。

轮换证明是一个证书链表，其中链中的每个证书签名下一个证书，从而建立从原始签名证书到当前证书的信任链。

#### APK 签名方案 v4（Android 11+）

专为**增量安装**（增量文件系统，Incremental File System）设计。v4 生成一个单独的 `.idsig` 文件，其中包含 APK 内容的 Merkle 树哈希。这允许系统在 APK 流式传输到设备时逐块验证，从而在完整 APK 下载完成之前即可开始安装。

来自 `VerifyingSession.java`：

```java
private static final boolean DEFAULT_VERIFY_ENABLE = true;
private static final long DEFAULT_INTEGRITY_VERIFICATION_TIMEOUT = 30 * 1000;
```

下图展示了 APK 签名方案之间的关系：

```mermaid
graph TD
    subgraph "APK Signing Schemes"
        V1["v1: JAR Signing<br/>(Android 1.0+)<br/>Signs individual files"]
        V2["v2: Full APK Signing<br/>(Android 7.0+)<br/>Signs entire APK blob"]
        V3["v3: Key Rotation<br/>(Android 9.0+)<br/>Proof-of-rotation chain"]
        V4["v4: Incremental<br/>(Android 11+)<br/>Merkle tree .idsig file"]
    end

    V1 -->|"Improved security"| V2
    V2 -->|"Added key rotation"| V3
    V3 -->|"Added streaming"| V4

    subgraph "Verification Order"
        Check["APK Verification"]
        Check -->|"Try v4 first"| V4
        Check -->|"Then v3"| V3
        Check -->|"Then v2"| V2
        Check -->|"Fallback"| V1
    end
```

PMS 使用 `ApkSignatureVerifier` 在安装期间验证签名。验证器首先尝试最新方案，并回退到较旧方案。APK 中存在的所有方案都必须成功验证——你不能剥离 v2 签名而仅依赖 v1。

### 26.1.7 APK 对齐

APK 文件中的未压缩条目应对齐到 4 字节边界。`zipalign` 工具确保此对齐，这使得系统可以直接从 APK 中 mmap 资源文件，而无需解压它们。从 Android 15 开始，对原生库强制要求 16KB 页面大小对齐：

来自 `ScanPackageUtils.java`：

```java
public static final int PAGE_SIZE_16KB = 16384;
```

对齐要求在构建时（由 `zipalign` 实施）和安装时（由 PMS 实施）都被强制执行。未对齐的 APK 要么安装失败，要么性能下降，因为系统必须将资源解压到单独的文件中，而不是直接从 APK 映射。

### 26.1.8 APK 构建流水线

理解 APK 是如何构建的，有助于解释其结构：

```mermaid
flowchart LR
    SRC["Java/Kotlin<br/>Source"] --> COMPILE["javac / kotlinc"]
    COMPILE --> CLASS[".class files"]
    CLASS --> D8["D8 / R8<br/>Compiler"]
    D8 --> DEX["classes.dex"]

    RES["res/ files"] --> AAPT2C["aapt2 compile"]
    AAPT2C --> FLAT[".flat files"]
    FLAT --> AAPT2L["aapt2 link"]
    AAPT2L --> ARSC["resources.arsc"]
    AAPT2L --> BXML["Binary XML"]

    MANIFEST["AndroidManifest.xml"] --> AAPT2L

    NDK["C/C++ Source"] --> NDK_BUILD["ndk-build / cmake"]
    NDK_BUILD --> SO[".so files"]

    DEX --> ZIP["ZIP / APK builder"]
    ARSC --> ZIP
    BXML --> ZIP
    SO --> ZIP
    ZIP --> UNSIGNED["unsigned.apk"]
    UNSIGNED --> ALIGN["zipalign"]
    ALIGN --> ALIGNED["aligned.apk"]
    ALIGNED --> SIGN["apksigner"]
    SIGN --> FINAL["signed.apk"]
```

每个工具贡献于 APK 的特定部分：

| 工具 | 输入 | 输出 | APK 组件 |
|------|------|------|----------|
| javac / kotlinc | .java / .kt | .class | （中间产物） |
| D8 / R8 | .class | classes.dex | DEX 字节码 |
| aapt2 compile | res/ | .flat | （中间产物） |
| aapt2 link | .flat + manifest | resources.arsc + 二进制 XML | 资源 |
| ndk-build / cmake | C/C++ 源码 | .so | 原生库 |
| zipalign | 未对齐的 APK | 对齐的 APK | 全部（对齐修正） |
| apksigner | 对齐的 APK | 签名的 APK | META-INF / 签名块 |

### 26.1.9 APK 压缩与存根包

系统分区的空间有限，因此一些系统 APK 被压缩。PMS 支持带有 `.gz` 扩展名的压缩包：

```java
public final static String COMPRESSED_EXTENSION = ".gz";
/** Suffix of stub packages on the system partition */
public final static String STUB_SUFFIX = "-Stub";
```

存根包是一个最小的 APK，作为系统分区上的占位符。当设备首次启动（或 OTA 之后）时，PMS 将完整包解压到 `/data`。这样，系统分区可以保持较小，同时仍然提供完整的应用。

`InitAppsHelper` 跟踪存根包：

```java
// Tracks of stub packages that must either be replaced with full
// versions in the /data partition or be disabled.
private final List<String> mStubSystemApps = new ArrayList<>();
```

在系统扫描期间：

```java
private void updateStubSystemAppsList(List<String> stubSystemApps) {
    final int numPackages = mPm.mPackages.size();
    for (int index = 0; index < numPackages; index++) {
        final AndroidPackage pkg = mPm.mPackages.valueAt(index);
        if (pkg.isStub()) {
            stubSystemApps.add(pkg.getPackageName());
        }
    }
}
```

### 26.1.10 APK 校验和

PMS 支持计算和验证 APK 文件的校验和，这被应用商店和企业管理系统使用：

```java
public void requestFileChecksums(@NonNull File file,
        @NonNull String installerPackageName,
        @Checksum.TypeMask int optional,
        @Checksum.TypeMask int required,
        @Nullable List trustedInstallers,
        @NonNull IOnChecksumsReadyListener onChecksumsReadyListener)
        throws FileNotFoundException {
```

支持的校验和类型包括 MD5、SHA-1、SHA-256、SHA-512 和 Merkle 根哈希。`ApkChecksums` 类处理实际计算。

---
## 26.2 PackageManagerService 架构

PMS（PackageManagerService）是 Android 中规模最大、架构最复杂的系统服务之一。多年来，它已从一个单体类重构为一系列辅助类，并采用了基于快照的并发模型。

### 26.2.1 服务注册与入口点

PMS 在启动过程中由 `SystemServer` 启动。它被注册为 `ServiceManager` 中的 `"package"` 服务，所有进程均可通过 `Context.getSystemService(Context.PACKAGE_SERVICE)` 或 `PackageManager.getPackageManager()` 访问。

类层次结构如下：

```mermaid
classDiagram
    class IPackageManager {
        <<AIDL Interface>>
        +getPackageInfo()
        +getApplicationInfo()
        +resolveIntent()
        +queryIntentActivities()
        +installPackage()
    }

    class PackageManagerService {
        -mLock: PackageManagerTracedLock
        -mInstallLock: PackageManagerTracedLock
        -mSnapshotLock: Object
        -mSettings: Settings
        -mPackages: WatchedArrayMap
        -mLiveComputer: ComputerLocked
        +snapshotComputer(): Computer
        +installPackage()
        +deletePackage()
    }

    class Computer {
        <<interface>>
        +getPackageInfo()
        +queryIntentActivitiesInternal()
        +getApplicationInfo()
        +shouldFilterApplication()
    }

    class ComputerEngine {
        -mSettings: Settings
        -mPackages: WatchedArrayMap
        +getPackageInfo()
        +queryIntentActivitiesInternal()
    }

    class ComputerLocked {
        +getPackageInfo()
    }

    IPackageManager <|.. PackageManagerService
    Computer <|.. ComputerEngine
    ComputerEngine <|-- ComputerLocked
    PackageManagerService --> Computer : uses
    PackageManagerService --> ComputerLocked : creates
```

### 26.2.2 锁层次结构

PMS 使用三个主要锁，它们的顺序对于避免死锁至关重要。`PackageManagerService.java` 中的类 Javadoc 对此做了说明：

```java
/**
 * Internally there are three important locks:
 * <ul>
 * <li>{@link #mLock} is used to guard all in-memory parsed package details
 * and other related state. It is a fine-grained lock that should only be held
 * momentarily, as it's one of the most contended locks in the system.
 * <li>{@link #mInstallLock} is used to guard all {@code installd} access, whose
 * operations typically involve heavy lifting of application data on disk. Since
 * {@code installd} is single-threaded, and it's operations can often be slow,
 * this lock should never be acquired while already holding {@link #mLock}.
 * Conversely, it's safe to acquire {@link #mLock} momentarily while already
 * holding {@link #mInstallLock}.
 * <li>{@link #mSnapshotLock} is used to guard access to two snapshot fields:
 * the snapshot itself and the snapshot invalidation flag.
 * </ul>
 */
```

方法命名约定强制了锁的规则：

| 后缀 | 所需锁 |
|--------|--------------|
| `LI` | 调用者必须持有 `mInstallLock` |
| `LIF` | 调用者必须持有 `mInstallLock` 且 package 必须已冻结 |
| `LPr` | 调用者必须持有 `mLock` 用于读取 |
| `LPw` | 调用者必须持有 `mLock` 用于写入 |

### 26.2.3 Computer 快照模式

现代 PMS 最重要的架构特性是 **Computer 快照模式**。引入该模式是为了解决严重的锁争用问题：PMS 的 `mLock` 是系统中争用最严重的锁之一，会导致卡顿和 ANR。

其关键洞察是：大多数 PMS 操作是 **只读** 的——它们查询包信息但不修改它。快照模式将读取与写入分离：

1. **`Computer` 接口** —— 定义所有只读查询方法（`frameworks/base/services/core/java/com/android/server/pm/Computer.java`）
2. **`ComputerEngine`** —— 实现 `Computer` 接口，在 PMS 状态的快照上操作
3. **`ComputerLocked`** —— 扩展 `ComputerEngine`，将调用包装在 `synchronized(mLock)` 块中以访问实时数据
4. **`Snapshot` 内部类** —— 所有 PMS 状态字段的集合，可能是实时引用或深拷贝

`Computer` 接口非常庞大，定义了数十个查询方法：

```java
public interface Computer extends PackageDataSnapshot {
    int getVersion();
    Computer use();
    @NonNull List<ResolveInfo> queryIntentActivitiesInternal(
            Intent intent, String resolvedType, long flags,
            long privateResolveFlags, int filterCallingUid,
            int callingPid, int userId,
            boolean resolveForStart, boolean allowDynamicSplits);
    ActivityInfo getActivityInfo(ComponentName component, long flags, int userId);
    AndroidPackage getPackage(String packageName);
    ApplicationInfo getApplicationInfo(String packageName, long flags, int userId);
    PackageInfo getPackageInfo(String packageName, long flags, int userId);
    // ... dozens more query methods
}
```

快照的创建由 `snapshotComputer()` 管理：

```java
public Computer snapshotComputer() {
    return snapshotComputer(true /*allowLiveComputer*/);
}

public Computer snapshotComputer(boolean allowLiveComputer) {
    var isHoldingPackageLock = Thread.holdsLock(mLock);
    if (allowLiveComputer) {
        if (isHoldingPackageLock) {
            // If the current thread holds mLock then it may have modified
            // state but not yet invalidated the snapshot.  Always give the
            // thread the live computer.
            return mLiveComputer;
        }
    }

    var oldSnapshot = sSnapshot.get();
    var pendingVersion = sSnapshotPendingVersion.get();

    if (oldSnapshot != null && oldSnapshot.getVersion() == pendingVersion) {
        return oldSnapshot.use();
    }
    // ... rebuild snapshot under mSnapshotLock
}
```

`Snapshot` 内部类捕获了所有可变状态：

```java
class Snapshot {
    public static final int LIVE = 1;
    public static final int SNAPPED = 2;

    public final Settings settings;
    public final WatchedSparseIntArray isolatedOwners;
    public final WatchedArrayMap<String, AndroidPackage> packages;
    public final WatchedArrayMap<ComponentName, ParsedInstrumentation> instrumentation;
    public final WatchedSparseBooleanArray webInstantAppsDisabled;
    public final ComponentName resolveComponentName;
    public final ActivityInfo resolveActivity;
    public final ActivityInfo instantAppInstallerActivity;
    public final ResolveInfo instantAppInstallerInfo;
    public final InstantAppRegistry instantAppRegistry;
    public final ApplicationInfo androidApplication;
    public final String appPredictionServicePackage;
    public final AppsFilterSnapshot appsFilter;
    public final ComponentResolverApi componentResolver;
    public final PackageManagerService service;
    public final WatchedArrayMap<String, Integer> frozenPackages;
    public final SharedLibrariesRead sharedLibraries;
    // ...
}
```

版本系统使用两个原子变量：`sSnapshot`（当前快照）和 `sSnapshotPendingVersion`（每次修改时递增）。当查询到达时：

1. 如果调用者已经持有 `mLock`，直接返回实时 computer（直接访问）
2. 如果快照版本与待定版本匹配，返回缓存的快照
3. 否则，获取 `mSnapshotLock`，重建快照，并返回

这确保了绝大多数调用者无需加锁即可读取。

```mermaid
sequenceDiagram
    participant App as Application
    participant PMS as PackageManagerService
    participant Snap as Snapshot (Computer)
    participant Live as Live Computer

    App->>PMS: getPackageInfo("com.example")
    PMS->>PMS: snapshotComputer()

    alt Thread holds mLock
        PMS->>Live: Use live computer
        Live-->>PMS: PackageInfo
    else Snapshot version matches
        PMS->>Snap: Use cached snapshot
        Snap-->>PMS: PackageInfo
    else Snapshot is stale
        PMS->>PMS: synchronized(mSnapshotLock)
        PMS->>Snap: Rebuild snapshot (deep copy)
        Snap-->>PMS: PackageInfo
    end

    PMS-->>App: PackageInfo
```

### 26.2.4 关键数据结构

PMS 维护了几个核心数据结构，全部用 `@Watched` 注解标记，以便在修改时触发快照失效：

```java
// Keys are String (package name), values are Package.
@Watched
@GuardedBy("mLock")
final WatchedArrayMap<String, AndroidPackage> mPackages = new WatchedArrayMap<>();

// Package settings (persistent per-package state)
@Watched
@GuardedBy("mLock")
final Settings mSettings;

// Component resolver for intent matching
@Watched
final ComponentResolver mComponentResolver;

// App visibility filtering
@Watched
final AppsFilterImpl mAppsFilter;

// Shared libraries
@Watched
private final SharedLibrariesImpl mSharedLibraries;

// Frozen packages (undergoing surgery)
@GuardedBy("mLock")
final WatchedArrayMap<String, Integer> mFrozenPackages = new WatchedArrayMap<>();
```

`@Watched` 注解与来自 `com.android.server.utils` 的 `Watchable`/`Watcher` 模式结合使用，意味着对这些结构的任何修改都会自动递增 `sSnapshotPendingVersion`，从而使缓存的快照失效。

### 26.2.5 PackageSetting

`PackageSetting` 是每个 package 的持久化状态记录，实现了 `PackageStateInternal` 接口。它存储必须在重启后保留的数据：

来自 `frameworks/base/services/core/java/com/android/server/pm/PackageSetting.java`：

```java
@DataClass(genGetters = true, genConstructor = false,
           genSetters = false, genBuilder = false)
public class PackageSetting extends SettingBase
        implements PackageStateInternal {
```

`PackageSetting` 中存储的关键数据：

- 包名、代码路径、资源路径
- 版本号和签名详情
- 安装时间、更新时间、最后修改时间
- 安装器包名和安装源
- 主辅 CPU ABI
- 每个用户的状态（启用/禁用、停止、隐藏、挂起）
- 权限授予状态（委托给 PermissionManagerService）
- 域验证状态
- 首次和最后一次安装时间

`Settings` 类（`frameworks/base/services/core/java/com/android/server/pm/Settings.java`）是所有 `PackageSetting` 实例的容器。它负责序列化到 `/data/system/packages.xml` 及反序列化从该文件，该文件是所有包元数据的持久存储。

### 26.2.6 辅助类分解

现代 PMS 已被分解为许多辅助类，每个类负责不同的职责。主服务创建并持有对所有辅助类的引用：

```java
private final BroadcastHelper mBroadcastHelper;
private final RemovePackageHelper mRemovePackageHelper;
private final DeletePackageHelper mDeletePackageHelper;
private final InitAppsHelper mInitAppsHelper;
private final AppDataHelper mAppDataHelper;
@NonNull private final InstallPackageHelper mInstallPackageHelper;
private final PreferredActivityHelper mPreferredActivityHelper;
private final ResolveIntentHelper mResolveIntentHelper;
private final DexOptHelper mDexOptHelper;
private final SuspendPackageHelper mSuspendPackageHelper;
private final DistractingPackageHelper mDistractingPackageHelper;
private final StorageEventHelper mStorageEventHelper;
private final FreeStorageHelper mFreeStorageHelper;
```

这种分解有多个目的：

1. **可读性** —— 每个辅助文件 500-2000 行，而不是一个 15000 行的单体
2. **可测试性** —— 辅助类可以独立进行单元测试
3. **锁规范** —— 每个辅助类清晰记录它需要哪些锁
4. **归属权** —— OWNERS 文件可以将不同的辅助类分配给不同的团队

### 26.2.7 Handler 消息

PMS 在一个专用的 `ServiceThread` 上使用 `Handler` 处理异步操作。消息常量在主类中定义：

```java
static final int SEND_PENDING_BROADCAST = 1;
static final int POST_INSTALL = 9;
static final int WRITE_SETTINGS = 13;
static final int WRITE_DIRTY_PACKAGE_RESTRICTIONS = 14;
static final int PACKAGE_VERIFIED = 15;
static final int CHECK_PENDING_VERIFICATION = 16;
static final int WRITE_PACKAGE_LIST = 19;
static final int INSTANT_APP_RESOLUTION_PHASE_TWO = 20;
static final int ENABLE_ROLLBACK_STATUS = 21;
static final int ENABLE_ROLLBACK_TIMEOUT = 22;
static final int DEFERRED_NO_KILL_POST_DELETE = 23;
static final int DEFERRED_NO_KILL_INSTALL_OBSERVER = 24;
static final int DOMAIN_VERIFICATION = 27;
static final int PRUNE_UNUSED_STATIC_SHARED_LIBRARIES = 28;
static final int DEFERRED_PENDING_KILL_INSTALL_OBSERVER = 29;
static final int WRITE_USER_PACKAGE_RESTRICTIONS = 30;
```

Handler 线程的 watchdog 超时设置为 10 分钟，这反映了可能长时间运行的操作（如安装数 GB 的应用）：

```java
static final long WATCHDOG_TIMEOUT = 1000*60*10;     // ten minutes
```

### 26.2.8 Watcher / Watchable 模式

`@Watched` 注解是快照失效机制的核心。它是定义在 `com.android.server.utils` 中的自定义观察者模式的一部分：

```mermaid
classDiagram
    class Watchable {
        <<interface>>
        +registerObserver(Watcher)
        +unregisterObserver(Watcher)
        +dispatchChange(Watchable)
    }

    class Watcher {
        <<interface>>
        +onChange(Watchable)
    }

    class WatchableImpl {
        -mObservers: ArrayList~Watcher~
        +registerObserver(Watcher)
        +unregisterObserver(Watcher)
        +dispatchChange(Watchable)
    }

    class WatchedArrayMap {
        +put(K, V)
        +remove(K)
    }

    class WatchedArraySet {
        +add(E)
        +remove(E)
    }

    Watchable <|.. WatchableImpl
    Watchable <|.. WatchedArrayMap
    Watchable <|.. WatchedArraySet
    WatchableImpl --> Watcher : notifies
```

当 PMS 中任何 `@Watched` 字段发生变化（例如，一个包被添加到 `mPackages`）时，Watchable 模式会触发：

1. `WatchedArrayMap` 检测到修改
2. 它调用其观察者列表上的 `dispatchChange(this)`
3. PMS 的主 `Watcher` 接收到回调
4. 它调用 `PackageManagerService.onChange(what)`
5. 这会递增 `sSnapshotPendingVersion`
6. 下一个 `snapshotComputer()` 调用检测到过期版本并重建

```java
private final Watcher mWatcher = new Watcher() {
        @Override
        public void onChange(@Nullable Watchable what) {
            PackageManagerService.onChange(what);
        }
    };
```

该模式有几个优点：

- **自动失效** —— 无需手动记账；任何数据更改都会自动失效
- **粒度** —— 每个字段独立触发失效
- **可调试** —— `what` 参数标识哪个字段发生了变化
- **低开销** —— 递增一个 AtomicInteger 几乎无成本

### 26.2.9 快照重建性能

快照重建过程涉及深拷贝所有被观察字段：

```java
@GuardedBy("mLock")
private Computer rebuildSnapshot(@Nullable Computer oldSnapshot,
        int newVersion) {
    var now = SystemClock.currentTimeMicro();
    var hits = oldSnapshot == null ? -1 : oldSnapshot.getUsed();
    var args = new Snapshot(Snapshot.SNAPPED);
    var newSnapshot = new ComputerEngine(args, newVersion);
    var done = SystemClock.currentTimeMicro();

    if (mSnapshotStatistics != null) {
        mSnapshotStatistics.rebuild(now, done, hits,
                newSnapshot.getPackageStates().size());
    }
    return newSnapshot;
}
```

`SnapshotStatistics` 类跟踪重建频率和延迟，帮助识别性能回归。在典型的拥有 300 多个包的设备上，快照重建大约需要 1-5 毫秒。

`snapshotComputer()` 中的版本检查采用三层策略：

```java
public Computer snapshotComputer(boolean allowLiveComputer) {
    var isHoldingPackageLock = Thread.holdsLock(mLock);

    // Tier 1: Caller already holds mLock, use live computer
    if (allowLiveComputer && isHoldingPackageLock) {
        return mLiveComputer;
    }

    // Tier 2: Cached snapshot is still valid
    var oldSnapshot = sSnapshot.get();
    var pendingVersion = sSnapshotPendingVersion.get();
    if (oldSnapshot != null
            && oldSnapshot.getVersion() == pendingVersion) {
        return oldSnapshot.use();
    }

    // Tier 3: Need to rebuild under mSnapshotLock
    synchronized (mSnapshotLock) {
        // Double-check: another thread may have rebuilt while we waited
        var rebuildSnapshot = sSnapshot.get();
        var rebuildVersion = sSnapshotPendingVersion.get();
        if (rebuildSnapshot != null
                && rebuildSnapshot.getVersion() == rebuildVersion) {
            return rebuildSnapshot.use();
        }
        // Rebuild under mLock
        synchronized (mLock) {
            var newSnapshot = rebuildSnapshot(rebuildSnapshot, rebuildVersion);
            sSnapshot.set(newSnapshot);
            return newSnapshot.use();
        }
    }
}
```

### 26.2.10 PackageManagerServiceInjector

PMS 通过 `PackageManagerServiceInjector` 使用依赖注入，以支持测试和模块化初始化。注入器提供所有外部依赖：

- Context 和系统服务
- ABI 辅助工具
- 增量管理器
- APEX 管理器
- 后台执行器
- 组件解析器工厂
- 共享库实现

该模式允许测试代码为任何依赖项替换模拟实现，从而能够独立地对 PMS 组件进行单元测试。

### 26.2.11 系统分区

PMS 维护了一个有序的系统分区列表，包可以位于这些分区中：

```java
public static final List<ScanPartition> SYSTEM_PARTITIONS =
        Collections.unmodifiableList(
                PackagePartitions.getOrderedPartitions(ScanPartition::new));
```

分区按专用性排序：

```mermaid
graph LR
    subgraph "System Partitions (ascending specificity)"
        SYSTEM["/system"]
        VENDOR["/vendor"]
        ODM["/odm"]
        OEM["/oem"]
        PRODUCT["/product"]
        SYSTEM_EXT["/system_ext"]
    end

    SYSTEM --> VENDOR
    VENDOR --> ODM
    ODM --> OEM
    OEM --> PRODUCT
    PRODUCT --> SYSTEM_EXT
```

每个分区都有关联的扫描标志，用于决定如何处理其中的包：

| 分区 | 扫描标志 | 特权级别 |
|-----------|-----------|----------------|
| `/system/app` | `SCAN_AS_SYSTEM` | 系统 |
| `/system/priv-app` | `SCAN_AS_SYSTEM \| SCAN_AS_PRIVILEGED` | 特权 |
| `/vendor/app` | `SCAN_AS_SYSTEM \| SCAN_AS_VENDOR` | 厂商 |
| `/product/app` | `SCAN_AS_SYSTEM \| SCAN_AS_PRODUCT` | 产品 |
| `/system_ext/app` | `SCAN_AS_SYSTEM \| SCAN_AS_SYSTEM_EXT` | 系统扩展 |
| `/odm/app` | `SCAN_AS_SYSTEM \| SCAN_AS_ODM` | ODM |

---
## 26.3 包扫描（Package Scanning）

在启动时，PMS 必须发现并解析设备上的每个 APK。这是启动过程中最耗时的环节之一——扫描数千个包可能需要数十秒，直接影响从开机到设备可用所需的时间。

### 26.3.1 启动时扫描概述

扫描过程由 `InitAppsHelper`（`frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java`）协调：

```java
final class InitAppsHelper {
    private final PackageManagerService mPm;
    private final List<ScanPartition> mDirsToScanAsSystem;
    private final int mScanFlags;
    private final int mSystemParseFlags;
    private final int mSystemScanFlags;
    private final InstallPackageHelper mInstallPackageHelper;
    private final ApexManager mApexManager;
    private final ExecutorService mExecutorService;
    private long mSystemScanTime;
    private int mCachedSystemApps;
    private int mSystemPackagesCount;
    private final boolean mIsDeviceUpgrading;
    private final List<ScanPartition> mSystemPartitions;
```

扫描按特定顺序进行：

```mermaid
flowchart TD
    Start["Boot: PMS Constructor"] --> ScanAPEX["1. Scan APEX Packages"]
    ScanAPEX --> ScanSystem["2. Scan System Partitions"]
    ScanSystem --> OverlayConfig["3. Parse Overlay Configuration"]
    OverlayConfig --> ScanData["4. Scan /data/app"]
    ScanData --> Reconcile["5. Reconcile Packages"]
    Reconcile --> GrantPerms["6. Grant Default Permissions"]
    GrantPerms --> PrepareData["7. Prepare App Data"]
    PrepareData --> Ready["PMS Ready"]

    subgraph "System Partitions (Step 2)"
        S1["/system/framework"]
        S2["/system/priv-app"]
        S3["/system/app"]
        S4["/vendor/app"]
        S5["/product/app"]
        S6["/system_ext/app"]
        S7["/odm/app"]
    end

    ScanSystem --> S1
    ScanSystem --> S2
    ScanSystem --> S3
    ScanSystem --> S4
    ScanSystem --> S5
    ScanSystem --> S6
    ScanSystem --> S7
```

### 26.3.2 扫描标志（Scan Flags）

PMS 定义了一组全面的扫描标志，用于控制扫描行为。这些是在 `PackageManagerService.java` 中定义为常量的位标志：

```java
static final int SCAN_NO_DEX = 1 << 0;
static final int SCAN_UPDATE_SIGNATURE = 1 << 1;
static final int SCAN_NEW_INSTALL = 1 << 2;
static final int SCAN_UPDATE_TIME = 1 << 3;
static final int SCAN_BOOTING = 1 << 4;
static final int SCAN_REQUIRE_KNOWN = 1 << 7;
static final int SCAN_MOVE = 1 << 8;
static final int SCAN_INITIAL = 1 << 9;
static final int SCAN_DONT_KILL_APP = 1 << 10;
static final int SCAN_IGNORE_FROZEN = 1 << 11;
static final int SCAN_FIRST_BOOT_OR_UPGRADE = 1 << 12;
static final int SCAN_AS_INSTANT_APP = 1 << 13;
static final int SCAN_AS_FULL_APP = 1 << 14;
static final int SCAN_AS_VIRTUAL_PRELOAD = 1 << 15;
static final int SCAN_AS_SYSTEM = 1 << 16;
static final int SCAN_AS_PRIVILEGED = 1 << 17;
static final int SCAN_AS_OEM = 1 << 18;
static final int SCAN_AS_VENDOR = 1 << 19;
static final int SCAN_AS_PRODUCT = 1 << 20;
static final int SCAN_AS_SYSTEM_EXT = 1 << 21;
static final int SCAN_AS_ODM = 1 << 22;
static final int SCAN_AS_APK_IN_APEX = 1 << 23;
static final int SCAN_DROP_CACHE = 1 << 24;
static final int SCAN_AS_FACTORY = 1 << 25;
static final int SCAN_AS_APEX = 1 << 26;
static final int SCAN_AS_STOPPED_SYSTEM_APP = 1 << 27;
```

在启动时，初始标志由 `InitAppsHelper` 计算：

```java
int scanFlags = SCAN_BOOTING | SCAN_INITIAL;
if (mIsDeviceUpgrading || mPm.isFirstBoot()) {
    mScanFlags = scanFlags | SCAN_FIRST_BOOT_OR_UPGRADE;
} else {
    mScanFlags = scanFlags;
}
mSystemParseFlags = mPm.getDefParseFlags() | ParsingPackageUtils.PARSE_IS_SYSTEM_DIR;
mSystemScanFlags = mScanFlags | SCAN_AS_SYSTEM;
```

### 26.3.3 APEX 包扫描

现代 Android 使用 APEX（Android Pony EXpress）来实现可更新的系统组件。APEX 可以包含 APK 包，PMS 必须扫描这些包。扫描顺序为：先扫描 APEX 包，然后是系统分区，最后是数据分区：

```java
public OverlayConfig initSystemApps(PackageParser2 packageParser,
        WatchedArrayMap<String, PackageSetting> packageSettings,
        int[] userIds, long startTime) {
    // Prepare apex package info before scanning APKs
    final List<ApexManager.ScanResult> apexScanResults =
            scanApexPackagesTraced(packageParser);
    mApexManager.notifyScanResult(apexScanResults);
    scanSystemDirs(packageParser, mExecutorService);
    // ...
}
```

APEX 扫描分区源自活跃的 APEX 模块：

```java
private List<ScanPartition> getApexScanPartitions() {
    final List<ScanPartition> scanPartitions = new ArrayList<>();
    final List<ApexManager.ActiveApexInfo> activeApexInfos =
            mApexManager.getActiveApexInfos();
    for (int i = 0; i < activeApexInfos.size(); i++) {
        final ScanPartition scanPartition =
                resolveApexToScanPartition(activeApexInfos.get(i));
        if (scanPartition != null) {
            scanPartitions.add(scanPartition);
        }
    }
    return scanPartitions;
}
```

### 26.3.4 PackageParser2

实际的 APK 文件解析由 `PackageParser2`（`frameworks/base/core/java/com/android/internal/pm/parsing/PackageParser2.java`）完成。它读取二进制的 `AndroidManifest.xml`，提取以下信息：

- 包名与版本信息
- 所有组件声明（Activity、Service、Receiver、Provider）
- 权限声明与使用
- 库依赖
- 功能需求
- 拆分（Split）信息

解析过程通过 `ParallelPackageParser` 并行化，它将解析工作分布到线程池中：

```java
mExecutorService = ParallelPackageParser.makeExecutorService();
```

### 26.3.5 ScanPackageUtils

`ScanPackageUtils` 类（`frameworks/base/services/core/java/com/android/server/pm/ScanPackageUtils.java`）执行实际的扫描逻辑，且不产生副作用：

```java
/**
 * Just scans the package without any side effects.
 *
 * @param injector injector for acquiring dependencies
 * @param request Information about the package to be scanned
 * @param isUnderFactoryTest Whether or not the device is under factory test
 * @param currentTime The current time, in millis
 * @return The results of the scan
 */
@VisibleForTesting
@NonNull
public static ScanResult scanPackageOnly(@NonNull ScanRequest request,
        PackageManagerServiceInjector injector,
        boolean isUnderFactoryTest, long currentTime)
        throws PackageManagerException {
```

`ScanRequest` 包含所有输入参数：

- `mParsedPackage` —— 已解析的包数据
- `mPkgSetting` —— 现有包设置（如果是更新）
- `mDisabledPkgSetting` —— 禁用的系统包（如果有）
- `mOriginalPkgSetting` —— 原始包设置（用于重命名包）
- `mParseFlags` —— 解析标志
- `mScanFlags` —— 扫描标志
- `mRealPkgName` —— 真实包名（用于重命名包）
- `mSharedUserSetting` —— 共享用户设置（如果适用）
- `mUser` —— 用户句柄
- `mIsPlatformPackage` —— 是否为平台（"android"）包

`ScanResult` 包含所有输出数据：

- 要创建/更新的包设置
- 变更的包列表
- 库信息
- 动态代码日志设置

### 26.3.6 /data/app 目录

扫描完系统分区后，PMS 会扫描 `/data/app` 中的用户安装应用。这些应用存储在随机命名的目录中：

```
/data/app/
  +-- ~~random1/
  |     +-- com.example.app1-random2/
  |           +-- base.apk
  |           +-- split_config.arm64_v8a.apk
  |           +-- split_config.en.apk
  |           +-- lib/
  |           +-- oat/
  +-- ~~random3/
        +-- com.example.app2-random4/
              +-- base.apk
```

双波浪线前缀（`~~`）和随机后缀用于防止路径预测攻击：

```java
static final String RANDOM_DIR_PREFIX = "~~";
static final char RANDOM_CODEPATH_PREFIX = '-';
```

### 26.3.7 包缓存（Package Caching）

为了加速后续启动，PMS 使用 `PackageCacher` 缓存已解析的包数据。在首次启动或 OTA 后，整个缓存会被失效并重建。缓存存储在 `/data/system/package_cache/` 中。

缓存统计信息会被追踪：

```java
/* Track of the number of cached system apps */
private int mCachedSystemApps;
/* Track of the number of system apps */
private int mSystemPackagesCount;
```

### 26.3.8 系统目录扫描详解

`InitAppsHelper` 中的 `scanSystemDirs()` 方法揭示了确切的扫描顺序：

```java
private void scanSystemDirs(PackageParser2 packageParser,
        ExecutorService executorService) {
    File frameworkDir = new File(Environment.getRootDirectory(), "framework");
    List<ScanParams> scanParamsList = new ArrayList<>();

    // Step 1: Collect overlay directories (reverse order for priority)
    for (int i = mDirsToScanAsSystem.size() - 1; i >= 0; i--) {
        final ScanPartition partition = mDirsToScanAsSystem.get(i);
        if (partition.getOverlayFolder() == null) continue;
        collectScanParams(scanParamsList, partition.getOverlayFolder(),
                mSystemParseFlags,
                mSystemScanFlags | partition.scanFlag,
                packageParser, executorService, partition.apexInfo);
    }

    // Step 2: Scan /system/framework (no dex, privileged)
    collectScanParams(scanParamsList, frameworkDir, mSystemParseFlags,
            mSystemScanFlags | SCAN_NO_DEX | SCAN_AS_PRIVILEGED,
            packageParser, executorService, null);

    // Step 3: Scan priv-app and app for each partition
    for (int i = 0, size = mDirsToScanAsSystem.size(); i < size; i++) {
        final ScanPartition partition = mDirsToScanAsSystem.get(i);
        if (partition.getPrivAppFolder() != null) {
            collectScanParams(scanParamsList, partition.getPrivAppFolder(),
                    mSystemParseFlags,
                    mSystemScanFlags | SCAN_AS_PRIVILEGED | partition.scanFlag,
                    packageParser, executorService, partition.apexInfo);
        }
        collectScanParams(scanParamsList, partition.getAppFolder(),
                mSystemParseFlags,
                mSystemScanFlags | partition.scanFlag,
                packageParser, executorService, partition.apexInfo);
    }

    // Step 4: Execute all scans in parallel
    parallelScanDirTracedLI(scanParamsList, packageParser, executorService);

    // Step 5: Verify the platform package exists
    if (!mPm.mPackages.containsKey("android")) {
        throw new IllegalStateException(
                "Failed to load frameworks package; check log for warnings");
    }
}
```

扫描顺序至关重要：

1. **先扫描叠加包（Overlays）** —— 使得后续包能使用叠加配置
2. **框架包（Framework）** —— `android` 平台包必须存在
3. **特权应用（Privileged apps）** —— 更高权限级别，先于普通应用扫描
4. **普通应用（Regular apps）** —— 没有特殊权限的系统应用
5. **并行执行** —— 所有收集到的扫描参数在线程池上运行

### 26.3.9 非系统应用扫描

扫描完系统应用后，`initNonSystemApps()` 处理用户安装的应用：

```java
public void initNonSystemApps(PackageParser2 packageParser,
        @NonNull int[] userIds, long startTime) {
    EventLog.writeEvent(EventLogTags.BOOT_PROGRESS_PMS_DATA_SCAN_START,
            SystemClock.uptimeMillis());

    if ((mScanFlags & SCAN_FIRST_BOOT_OR_UPGRADE)
            == SCAN_FIRST_BOOT_OR_UPGRADE) {
        fixInstalledAppDirMode();
    }

    scanDirTracedLI(mPm.getAppInstallDir(), 0,
            mScanFlags | SCAN_REQUIRE_KNOWN,
            packageParser, mExecutorService, null);

    List<Runnable> unfinishedTasks = mExecutorService.shutdownNow();
    if (!unfinishedTasks.isEmpty()) {
        throw new IllegalStateException(
                "Not all tasks finished before calling close: "
                + unfinishedTasks);
    }
    fixSystemPackages(userIds);
    logNonSystemAppScanningTime(startTime);
    mExpectingBetter.clear();
    mPm.mSettings.pruneRenamedPackagesLPw();
}
```

`SCAN_REQUIRE_KNOWN` 标志意味着只接受已在 `packages.xml` 中注册的包。`/data/app` 中未知的包会被视为可疑并被移除。

### 26.3.10 启动性能指标（Boot Performance Metrics）

PMS 记录详细的扫描指标以识别性能瓶颈：

```java
Slog.i(TAG, "Finished scanning system apps. Time: " + mSystemScanTime
        + " ms, packageCount: " + mSystemPackagesCount
        + " , timePerPackage: "
        + (mSystemPackagesCount == 0 ? 0
                : mSystemScanTime / mSystemPackagesCount)
        + " , cached: " + mCachedSystemApps);
```

对于数据分区中的应用：

```java
Slog.i(TAG, "Finished scanning non-system apps. Time: " + dataScanTime
        + " ms, packageCount: " + dataPackagesCount
        + " , timePerPackage: "
        + (dataPackagesCount == 0 ? 0
                : dataScanTime / dataPackagesCount)
        + " , cached: " + cachedNonSystemApps);
```

这些指标也通过 `FrameworkStatsLog` 上报，用于 OTA 分析：

```java
FrameworkStatsLog.write(
    FrameworkStatsLog.BOOT_TIME_EVENT_DURATION_REPORTED,
    BOOT_TIME_EVENT_DURATION__EVENT__OTA_PACKAGE_MANAGER_SYSTEM_APP_AVG_SCAN_TIME,
    mSystemScanTime / mSystemPackagesCount);
```

### 26.3.11 「Expecting Better」机制

当用户已更新系统应用（例如通过 Play Store）时，系统版本和更新版本都存在于磁盘上。PMS 必须协调它们：

```java
private final ArrayMap<String, File> mExpectingBetter = new ArrayMap<>();
private final List<String> mPossiblyDeletedUpdatedSystemApps
        = new ArrayList<>();
```

该逻辑的工作方式如下：

1. 在系统扫描期间，PMS 检测到系统包在 `/data/app` 中有更新的版本
2. 系统版本被记录在 `mExpectingBetter` 中
3. 系统版本被禁用，并使用数据分区版本
4. 如果数据分区版本缺失（例如用户卸载了更新），PMS 会重新启用系统版本

这由 `fixSystemPackages()` 处理：

```java
private void fixSystemPackages(@NonNull int[] userIds) {
    mInstallPackageHelper.cleanupDisabledPackageSettings(
            mPossiblyDeletedUpdatedSystemApps, userIds, mScanFlags);
    mInstallPackageHelper.checkExistingBetterPackages(
            mExpectingBetter, mStubSystemApps,
            mSystemScanFlags, mSystemParseFlags);
    mInstallPackageHelper.installSystemStubPackages(
            mStubSystemApps, mScanFlags);
}
```

### 26.3.12 目录模式安全修复（Directory Mode Security Fix）

在首次启动或系统升级时，PMS 会修复已安装应用目录的模式，以防止包名枚举：

```java
void fixInstalledAppDirMode() {
    try (var files = Files.newDirectoryStream(
            mPm.getAppInstallDir().toPath())) {
        files.forEach(dir -> {
            try {
                Os.chmod(dir.toString(), 0771);
            } catch (ErrnoException e) {
                Slog.w(TAG, "Failed to fix an installed app dir mode", e);
            }
        });
    } catch (Exception e) {
        Slog.w(TAG, "Failed to walk the app install directory", e);
    }
}
```

`0771` 模式确保非系统用户无法列出目录内容，从而阻止他们通过目录枚举发现已安装的包名。

### 26.3.13 扫描流程图

```mermaid
flowchart TD
    APK["APK File on Disk"] --> Parse["PackageParser2.parsePackage()"]
    Parse --> ParseResult["ParsedPackage"]
    ParseResult --> ScanReq["Build ScanRequest"]
    ScanReq --> ScanOnly["ScanPackageUtils.scanPackageOnly()"]
    ScanOnly --> ScanResult["ScanResult"]
    ScanResult --> Reconcile["ReconcilePackageUtils.reconcilePackages()"]
    Reconcile --> Commit["Commit to mPackages + mSettings"]
    Commit --> DexOpt["DexOptHelper (optional)"]
    DexOpt --> Done["Package Available"]

    subgraph "Parse Phase"
        Parse
        ParseResult
    end

    subgraph "Scan Phase"
        ScanReq
        ScanOnly
        ScanResult
    end

    subgraph "Commit Phase"
        Reconcile
        Commit
    end
```

---
## 26.4 安装管道（Installation Pipeline）

APK 的安装是一个多阶段管道，涉及安全验证、磁盘操作、DEX 优化和状态提交。本节将追溯从用户点击「安装」到应用出现在启动器中的完整流程。

### 26.4.1 安装入口点（Installation Entry Points）

包安装有多种入口：

1. **`adb install`** —— 通过 `PackageInstallerService` 创建会话的 Shell 命令
2. **Play 商店 / 应用商店** —— 使用 `PackageInstaller` API
3. **系统 OTA** —— 系统镜像中包含的包在启动时被扫描
4. **APEX** —— 可能包含 APK 的模块更新
5. **基于 Intent** —— `ACTION_INSTALL_PACKAGE` intent（已弃用）

所有现代安装流程都通过 `PackageInstallerService`（`frameworks/base/services/core/java/com/android/server/pm/PackageInstallerService.java`）进行，它是 `PackageInstaller` API 的 Binder 端点：

```java
public class PackageInstallerService extends IPackageInstaller.Stub implements
        PackageSessionProvider {
```

### 26.4.2 PackageInstallerSession

`PackageInstallerSession` 是活跃安装的核心对象。会话经历一个明确定义的生命周期：

```mermaid
stateDiagram-v2
    [*] --> Created: createSession
    Created --> Open: openSession
    Open --> Staged: write APK data
    Staged --> Sealed: commit
    Sealed --> Verifying: startVerification
    Verifying --> Verified: verification complete
    Verified --> Installing: installPackage
    Installing --> Committed: success
    Installing --> Failed: error
    Committed --> [*]
    Failed --> [*]

    note right of Staged
        APK data is written to
        a staging directory
    end note

    note right of Verifying
        Package verifiers check
        the APK before install
    end note
```

关键会话参数（来自 `PackageInstaller.SessionParams`）：

- `MODE_FULL_INSTALL` —— 完全替换包
- `MODE_INHERIT_EXISTING` —— 更新时保留现有拆分（splits）
- `installLocation` —— 内部或外部存储
- `abiOverride` —— 覆盖 ABI 选择
- `installFlags` —— 各种安装控制标志

### 26.4.3 完整安装管道（Complete Installation Pipeline）

```mermaid
sequenceDiagram
    participant App as Installer App
    participant PIS as PackageInstallerService
    participant Session as InstallerSession
    participant Verify as VerifyingSession
    participant IPH as InstallPackageHelper
    participant Dex as DexOptHelper
    participant PMS as PackageManagerService

    App->>PIS: createSession(params)
    PIS-->>App: sessionId

    App->>PIS: openSession(sessionId)
    PIS-->>App: session

    App->>Session: write("base.apk", data)
    App->>Session: commit(statusReceiver)

    Session->>Verify: startVerification()

    Note over Verify: Package Verification
    Verify->>Verify: Send PACKAGE_NEEDS_VERIFICATION
    Verify->>Verify: Wait for verifier response
    Verify->>Verify: Check integrity rules

    Verify->>IPH: processInstallRequests()

    Note over IPH: Installation
    IPH->>IPH: Validate package
    IPH->>IPH: Check signatures
    IPH->>IPH: Check version codes
    IPH->>IPH: Reconcile with existing
    IPH->>IPH: Copy APK to final location
    IPH->>IPH: Extract native libraries

    IPH->>Dex: performDexopt()

    Note over Dex: DEX Optimization
    Dex->>Dex: Compile with ART

    IPH->>PMS: commitPackages()
    PMS->>PMS: Update mPackages
    PMS->>PMS: Update mSettings
    PMS->>PMS: Write packages.xml

    PMS->>PMS: sendPackageBroadcast(ACTION_PACKAGE_ADDED)
    PMS-->>App: STATUS_SUCCESS
```

### 26.4.4 阶段 1：暂存（Staging）

当安装器创建会话并写入 APK 数据时，数据会被暂存到 `/data/app/` 下的临时目录：

```
/data/app/vmdl<sessionId>.tmp/
  +-- base.apk
  +-- split_config.arm64_v8a.apk
  +-- split_config.en.apk
```

对于需要重启的分阶段安装（staged installs），暂存目录由 `StagingManager` 管理：

```java
public class StagingManager {
    private static final String TAG = "StagingManager";
    private final ApexManager mApexManager;
    private final PowerManager mPowerManager;
    private final Context mContext;
    private final File mFailureReasonFile =
            new File("/metadata/staged-install/failure_reason.txt");
```

### 26.4.5 阶段 2：验证（Verification）

在安装继续之前，包需要经过验证。这由 `VerifyingSession`（`frameworks/base/services/core/java/com/android/server/pm/VerifyingSession.java`）处理：

```java
final class VerifyingSession {
    private static final boolean DEFAULT_VERIFY_ENABLE = true;
    private static final long DEFAULT_INTEGRITY_VERIFICATION_TIMEOUT = 30 * 1000;
    private static final String PROPERTY_ENABLE_ROLLBACK_TIMEOUT_MILLIS =
            "enable_rollback_timeout";
```

验证过程包括：

1. **必需验证器（Required Verifier）** —— Google Play Protect（或等效服务）检查 APK 是否存在恶意软件。系统最多可以有 `REQUIRED_VERIFIERS_MAX_COUNT = 2` 个必需验证器。

2. **充分验证器（Sufficient Verifiers）** —— 可独立批准的可选验证器。

3. **完整性验证（Integrity Verification）** —— 根据完整性规则（黑名单、白名单）进行检查。

4. **回滚启用（Rollback Enablement）** —— 如果配置了回滚，则准备回滚数据。

验证超时时的默认响应是可配置的：

```java
static final int DEFAULT_VERIFICATION_RESPONSE = PackageManager.VERIFICATION_ALLOW;
```

### 26.4.6 阶段 3：安装（Installation）

`InstallPackageHelper`（`frameworks/base/services/core/java/com/android/server/pm/InstallPackageHelper.java`）执行实际的安装工作：

1. **验证（Validation）** —— 检查 APK 是否有效、版本号是否兼容、签名是否匹配
2. **签名验证（Signature Verification）** —— 使用 `ApkSignatureVerifier` 验证 APK 签名
3. **对账（Reconciliation）** —— 与现有包状态进行比较
4. **文件操作（File Operations）** —— 将 APK 复制到最终位置，提取原生库
5. **权限处理（Permission Processing）** —— 处理权限声明和授权
6. **ABI 选择（ABI Selection）** —— 确定正确的原生 ABI

来自 `InstallPackageHelper` 的关键错误码：

```java
INSTALL_FAILED_ALREADY_EXISTS
INSTALL_FAILED_INVALID_APK
INSTALL_FAILED_DUPLICATE_PACKAGE
INSTALL_FAILED_UPDATE_INCOMPATIBLE
INSTALL_FAILED_UID_CHANGED
INSTALL_FAILED_DEPRECATED_SDK_VERSION
INSTALL_FAILED_TEST_ONLY
INSTALL_FAILED_BAD_PERMISSION_GROUP
INSTALL_FAILED_DUPLICATE_PERMISSION
```

### 26.4.7 阶段 4：DEX 优化（DEX Optimization）

APK 到达最终位置后，PMS 触发 dex 优化：

```java
public final class DexOptHelper {
    @NonNull
    private static final ThreadPoolExecutor sDexoptExecutor =
            new ThreadPoolExecutor(1, 1,
                    60, TimeUnit.SECONDS,
                    new LinkedBlockingQueue<Runnable>());
```

`DexOptHelper` 委托给 `ArtManagerLocal`（ART 服务）执行实际编译。编译策略包括：

- **verify** —— 仅验证 DEX 文件
- **quicken** —— 快速优化
- **speed-profile** —— 基于性能分析数据编译热点方法
- **speed** —— 编译所有内容（用于启动时的系统应用）

### 26.4.8 阶段 5：提交（Commit）

最终阶段将安装提交到 PMS 的数据结构中：

1. **更新 `mPackages`** —— 将 `AndroidPackage` 添加到主映射中
2. **更新 `mSettings`** —— 创建或更新 `PackageSetting`
3. **写入 `packages.xml`** —— 将设置持久化到磁盘
4. **发送广播** —— 通知系统新包：
   - `ACTION_PACKAGE_ADDED`（新安装）
   - `ACTION_PACKAGE_REPLACED`（更新）
   - `ACTION_MY_PACKAGE_REPLACED`（发送给被更新的包自身）

### 26.4.9 包冻结（Package Freezing）

安装期间，PMS 会「冻结」包以防止其被启动：

```java
@GuardedBy("mLock")
final WatchedArrayMap<String, Integer> mFrozenPackages = new WatchedArrayMap<>();
```

`PackageFreezer` 类管理冻结/解冻生命周期。冻结的包无法被 Activity Manager 启动，从而防止代码/数据操作期间的竞态条件：

```java
public static final int PACKAGE_STARTABILITY_FROZEN = 3;
```

### 26.4.10 InstallPackageHelper 的提交过程（Commit Process）

`InstallPackageHelper` 中的提交步骤是包成为系统状态的一部分的地方。`commitReconciledScanResultLocked()` 方法执行此操作：

```java
@GuardedBy("mPm.mLock")
private AndroidPackage commitReconciledScanResultLocked(
        @NonNull ReconciledPackage reconciledPkg, int[] allUsers) {
    final InstallRequest request = reconciledPkg.mInstallRequest;
    ParsedPackage parsedPackage = request.getParsedPackage();

    // Special handling for the platform package
    if (parsedPackage != null
            && "android".equals(parsedPackage.getPackageName())) {
        parsedPackage.setVersionCode(mPm.getSdkVersion())
                .setVersionCodeMajor(0);
    }

    // Handle shared user setting changes
    final PackageSetting pkgSetting;
    // ... complex shared user reconciliation ...

    // Set the install source
    InstallSource installSource = request.getInstallSource();
    if (installSource != null) {
        pkgSetting.setInstallSource(installSource);
    }

    // Set the UID from the package setting
    parsedPackage.setUid(pkgSetting.getAppId());
    final AndroidPackage pkg = parsedPackage.hideAsFinal();

    // Reconcile shared libraries
    if (reconciledPkg.mCollectedSharedLibraryInfos != null) {
        mSharedLibraries.executeSharedLibrariesUpdate(
                pkg, pkgSetting, null, null,
                reconciledPkg.mCollectedSharedLibraryInfos, allUsers);
    }

    // Update KeySet data
    final KeySetManagerService ksms =
            mPm.mSettings.getKeySetManagerService();
    if (reconciledPkg.mRemoveAppKeySetData) {
        ksms.removeAppKeySetDataLPw(pkg.getPackageName());
    }

    // Update signing details
    pkgSetting.setSigningDetails(reconciledPkg.mSigningDetails);

    // Final commit
    commitPackageSettings(pkg, pkgSetting, oldPkgSetting, reconciledPkg);
    return pkg;
}
```

该方法在持有 `mLock` 的情况下原子性地修改多个数据结构：

1. 更新或创建 `PackageSetting`
2. 更新共享用户（shared user）设置
3. 对账共享库（shared libraries）
4. 更新 KeySet 数据
5. 提交签名细节
6. 调用 `commitPackageSettings()` 进行最终状态更新

### 26.4.11 更新所有权（Update Ownership）

Android 14+ 引入了更新所有权（update ownership），允许应用商店声明对某个包的独家更新权。`UpdateOwnershipHelper` 管理此功能：

```java
private final UpdateOwnershipHelper mUpdateOwnershipHelper;
```

更新所有权的规则：

1. 如果安装器请求，所有权在初始安装时设置
2. 一旦设置，只有更新所有者可以更新该包
3. 如果用户同意更换安装器，所有权将被清除
4. 所有权也通过系统配置（sysconfig）控制
5. 拒绝列表（deny list）允许阻止某些包的声明所有权

```java
final boolean isRequestUpdateOwnership = (request.getInstallFlags()
        & PackageManager.INSTALL_REQUEST_UPDATE_OWNERSHIP) != 0;
final boolean isSameUpdateOwner =
        TextUtils.equals(oldUpdateOwner,
                installSource.mInstallerPackageName);
```

### 26.4.12 安装后的广播（Broadcast After Installation）

成功安装后，PMS 发送系统范围的广播以通知相关方。`BroadcastHelper` 类管理此操作：

```java
private final BroadcastHelper mBroadcastHelper;
```

广播序列取决于安装类型：

**新安装：**
```
ACTION_PACKAGE_ADDED
  extras: EXTRA_UID (int), EXTRA_REPLACING (false)
```

**更新：**
```
ACTION_PACKAGE_REMOVED (with EXTRA_REPLACING = true)
ACTION_PACKAGE_ADDED (with EXTRA_REPLACING = true)
ACTION_PACKAGE_REPLACED
ACTION_MY_PACKAGE_REPLACED (sent to the updated app itself)
```

广播在启动期间被延迟，以避免使系统过载：

```java
private static final long BROADCAST_DELAY_DURING_STARTUP =
        10 * 1000L; // 10 seconds (in millis)
private static final long BROADCAST_DELAY =
        1 * 1000L;  // 1 second (in millis)
```

### 26.4.13 安装观察者通知（Install Observer Notification）

安装器通过 `IPackageInstallObserver2` 接收完成通知：

```java
void notifyInstallObserver(InstallRequest request) {
    if (request.getObserver() != null) {
        try {
            Bundle extras = extrasForInstallResult(request);
            request.getObserver().onPackageInstalled(
                    request.getName(),
                    request.getReturnCode(),
                    request.getReturnMsg(),
                    extras);
        } catch (RemoteException e) {
            Slog.i(TAG, "Observer no longer exists.");
        }
    }
}
```

对于无需杀死进程（no-kill）的安装（不需要重启进程的更新），观察者通知被延迟：

```java
void scheduleDeferredNoKillInstallObserver(InstallRequest request) {
    String packageName = request.getPkg().getPackageName();
    mNoKillInstallObservers.put(packageName, request);
    Message message = mHandler.obtainMessage(
            DEFERRED_NO_KILL_INSTALL_OBSERVER, packageName);
    mHandler.sendMessageDelayed(message,
            DEFERRED_NO_KILL_INSTALL_OBSERVER_DELAY_MS);
}
```

### 26.4.14 包归档（Package Archival）

Android 14+ 引入了包归档（package archival），允许卸载 APK 同时保留用户数据和最小的启动器入口：

```java
ArchivedPackageParcel getArchivedPackageInternal(
        @NonNull String packageName, int userId) {
    // ... builds an ArchivedPackageParcel with:
    //   - packageName
    //   - signingDetails
    //   - versionCode
    //   - targetSdkVersion
    //   - archivedActivities (for launcher display)
}
```

已归档的包在启动器中显示云图标，可以按需重新安装，从原始安装器重新下载 APK。

### 26.4.15 延迟删除（Deferred Deletion）

当包被更新时，旧的 APK 文件不会立即删除。相反，它们被安排延迟删除：

```java
void scheduleDeferredNoKillPostDelete(CleanUpArgs args) {
    Message message = mHandler.obtainMessage(
            DEFERRED_NO_KILL_POST_DELETE, args);
    long deleteDelayMillis = DeviceConfig.getLong(
            NAMESPACE_PACKAGE_MANAGER_SERVICE,
            PROPERTY_DEFERRED_NO_KILL_POST_DELETE_DELAY_MS_EXTENDED,
            DEFERRED_NO_KILL_POST_DELETE_DELAY_MS_EXTENDED);
    Slog.w(TAG, "Delaying the deletion of <" + args.getCodePath()
            + "> by " + deleteDelayMillis + "ms or till the next reboot");
    mHandler.sendMessageDelayed(message, deleteDelayMillis);
}
```

延长延迟（最多 1 天）允许在新版本导致问题时进行回滚。

### 26.4.16 增量安装（Incremental Installation）

Android 12+ 通过增量文件系统（IncFS）支持增量安装。这使得流式安装成为可能，APK 在完全下载完成之前即可使用：

```java
private static final String PROPERTY_INCFS_DEFAULT_TIMEOUTS =
        "incfs_default_timeouts";
```

v4 签名方案支持对流式内容进行逐块验证。
## 26.5 权限模型（Permission Model）

Android 的权限模型是其最重要的安全特性之一。PMS 和 `PermissionManagerService` 协同工作，共同定义、授予、撤销和执行权限。

### 26.5.1 权限管理器服务（PermissionManagerService）

`PermissionManagerService`（`frameworks/base/services/core/java/com/android/server/pm/permission/PermissionManagerService.java`）是权限管理的核心：

```java
/**
 * Manages all permissions and handles permissions related tasks.
 */
public class PermissionManagerService extends IPermissionManager.Stub {
    private static final String LOG_TAG =
            PermissionManagerService.class.getSimpleName();

    private final Object mLock = new Object();
    private final PackageManagerInternal mPackageManagerInt;
    private final AppOpsManager mAppOpsManager;
    private final Context mContext;
    private final PermissionManagerServiceInterface mPermissionManagerServiceImpl;
    private final AttributionSourceRegistry mAttributionSourceRegistry;
```

它作为一个独立服务被创建：

```java
public static PermissionManagerServiceInternal create(@NonNull Context context,
        ArrayMap<String, FeatureInfo> availableFeatures) {
    // ...
    permissionService = new PermissionManagerService(context, availableFeatures);
    ServiceManager.addService("permissionmgr", permissionService);
    ServiceManager.addService("permission_checker",
            new PermissionCheckerService(context));
    // ...
}
```

### 26.5.2 权限类型（Permission Types）

`Permission` 类（`frameworks/base/services/core/java/com/android/server/pm/permission/Permission.java`）定义了权限的内部表示：

```java
public final class Permission {
    public static final int TYPE_MANIFEST = LegacyPermission.TYPE_MANIFEST;
    public static final int TYPE_CONFIG = LegacyPermission.TYPE_CONFIG;
    public static final int TYPE_DYNAMIC = LegacyPermission.TYPE_DYNAMIC;
```

权限按**保护级别（protection level）** 进行分类：

```java
@IntDef({
        PermissionInfo.PROTECTION_DANGEROUS,
        PermissionInfo.PROTECTION_NORMAL,
        PermissionInfo.PROTECTION_SIGNATURE,
        PermissionInfo.PROTECTION_SIGNATURE_OR_SYSTEM,
        PermissionInfo.PROTECTION_INTERNAL,
})
public @interface ProtectionLevel {}
```

每种保护级别具有不同的授予语义：

```mermaid
graph TD
    subgraph "Permission Protection Levels"
        NORMAL["normal<br/>Auto-granted at install"]
        DANGEROUS["dangerous<br/>Requires user consent"]
        SIGNATURE["signature<br/>Granted to same-signer apps"]
        INTERNAL["internal<br/>Platform-only permissions"]
    end

    subgraph "Protection Flags (combinable)"
        PRIV["privileged<br/>Only priv-app can hold"]
        DEV["development<br/>Can be granted via adb"]
        APPOP["appop<br/>Backed by AppOps"]
        PRE23["pre23<br/>Automatically granted for pre-M apps"]
        INSTALLER["installer<br/>Only for installer packages"]
        SETUP["setup<br/>Only for setup wizard"]
        INSTANT["instant<br/>Available to instant apps"]
        RUNTIME["runtime-only<br/>Only granted at runtime"]
        ROLE["role<br/>Granted via role manager"]
    end

    NORMAL --> |"No user prompt"| AUTO["Auto-granted"]
    DANGEROUS --> |"Shows dialog"| RUNTIME_GRANT["Runtime grant/revoke"]
    SIGNATURE --> |"System checks"| SIG_CHECK["Signature comparison"]
    INTERNAL --> |"Hardcoded"| PLATFORM["Platform only"]
```

### 26.5.3 安装时权限（普通，normal）

普通权限在安装时自动授予，无需用户交互。它们保护对隐私或设备运行风险极低的数据或资源的访问。

示例：`INTERNET`、`VIBRATE`、`SET_WALLPAPER`、`ACCESS_NETWORK_STATE`

当 PMS 扫描或安装包时，在 `<uses-permission>` 中声明的普通权限会在权限协调阶段自动授予。

### 26.5.4 运行时权限（危险，dangerous）

危险权限需要通过运行时对话框获得用户明确同意。这些权限保护敏感的用户数据，如联系人、位置、相机和麦克风。

运行时权限按**权限组（permission groups）** 组织：

| 组 | 权限 |
|-------|------------|
| `LOCATION` | `ACCESS_FINE_LOCATION`、`ACCESS_COARSE_LOCATION`、`ACCESS_BACKGROUND_LOCATION` |
| `CAMERA` | `CAMERA` |
| `MICROPHONE` | `RECORD_AUDIO` |
| `STORAGE` | `READ_EXTERNAL_STORAGE`、`WRITE_EXTERNAL_STORAGE`、`READ_MEDIA_IMAGES`、`READ_MEDIA_VIDEO`、`READ_MEDIA_AUDIO` |
| `CONTACTS` | `READ_CONTACTS`、`WRITE_CONTACTS`、`GET_ACCOUNTS` |
| `PHONE` | `READ_PHONE_STATE`、`CALL_PHONE`、`READ_CALL_LOG`、`WRITE_CALL_LOG` |
| `SMS` | `SEND_SMS`、`RECEIVE_SMS`、`READ_SMS`、`RECEIVE_MMS` |
| `CALENDAR` | `READ_CALENDAR`、`WRITE_CALENDAR` |
| `SENSORS` | `BODY_SENSORS`、`BODY_SENSORS_BACKGROUND` |
| `NEARBY_DEVICES` | `BLUETOOTH_CONNECT`、`BLUETOOTH_SCAN`、`BLUETOOTH_ADVERTISE`、`NEARBY_WIFI_DEVICES` |

权限检查流程：

```java
@Override
public int checkPermission(String packageName, String permissionName,
        String persistentDeviceId, @UserIdInt int userId) {
    if (packageName == null || permissionName == null) {
        return PackageManager.PERMISSION_DENIED;
    }
    final CheckPermissionDelegate checkPermissionDelegate;
    synchronized (mLock) {
        checkPermissionDelegate = mCheckPermissionDelegate;
    }
    if (checkPermissionDelegate == null) {
        return mPermissionManagerServiceImpl.checkPermission(
                packageName, permissionName, persistentDeviceId, userId);
    }
    return checkPermissionDelegate.checkPermission(packageName,
            permissionName, persistentDeviceId, userId,
            mPermissionManagerServiceImpl::checkPermission);
}
```

### 26.5.5 签名权限（Signature Permissions）

签名权限仅授予与定义该权限的应用使用相同证书签名的应用。这是同一开发者的应用之间进行应用间通信的主要机制。

系统平台包（`android`）定义了许多签名权限。任何使用平台证书签名的应用都会自动获得这些权限。

签名检查使用 `compareSignatures()`：

```java
import static com.android.server.pm.PackageManagerServiceUtils.compareSignatures;
```

### 26.5.6 特权权限（Privileged Permissions）

特权权限（`protectionLevel="signature|privileged"`）可以授予 `/system/priv-app` 中的应用，即使它们没有使用平台证书签名。此机制允许 OEM 为预装应用授予提升的权限。

白名单维护在 XML 文件中：

```
/system/etc/permissions/privapp-permissions-*.xml
/vendor/etc/permissions/privapp-permissions-*.xml
/product/etc/permissions/privapp-permissions-*.xml
```

`PermissionAllowlist` 类管理这些文件。

### 26.5.7 应用操作权限（AppOp Permissions）

某些权限由 AppOps 系统支持。`appop` 保护标志表示即使在权限授予后，AppOps 框架仍可进一步限制访问。这支持每次使用的权限对话框和后台访问控制。

```java
private final AppOpsManager mAppOpsManager;
```

### 26.5.8 一次性权限（One-Time Permissions）

Android 11 引入了一次性权限，允许仅针对当前会话授予访问权限。它们由 `OneTimePermissionUserManager` 管理：

```java
@GuardedBy("mLock")
@NonNull
private final SparseArray<OneTimePermissionUserManager>
        mOneTimePermissionUserManagers = new SparseArray<>();
```

当应用进入后台时，权限会在超时后自动撤销。

### 26.5.9 自动撤销（权限自动重置，Auto-Revoke）

长时间未使用的应用的权限会被自动撤销。`setAutoRevokeExempted()` 方法允许应用选择退出此机制：

```java
public boolean setAutoRevokeExempted(
        @NonNull String packageName, boolean exempted, int userId) {
    Objects.requireNonNull(packageName);
    final AndroidPackage pkg = mPackageManagerInt.getPackage(packageName);
    final int callingUid = Binder.getCallingUid();
    if (!checkAutoRevokeAccess(pkg, callingUid)) {
        return false;
    }
    return setAutoRevokeExemptedInternal(pkg, exempted, userId);
}
```

### 26.5.10 权限授予流程（Permission Grant Flow）

```mermaid
sequenceDiagram
    participant App as Application
    participant PM as PackageManager
    participant PMS as PermissionManagerService
    participant UI as Permission Dialog

    App->>PM: requestPermissions(["CAMERA"])
    PM->>PMS: shouldShowRequestPermissionRationale()

    alt Already Granted
        PMS-->>App: PERMISSION_GRANTED
    else Never Asked / Should Ask
        PMS->>UI: Show permission dialog
        UI->>UI: User makes choice

        alt User Grants
            UI->>PMS: grantRuntimePermission()
            PMS->>PMS: Update permission state
            PMS->>PMS: Notify AppOpsManager
            PMS-->>App: PERMISSION_GRANTED
        else User Denies
            UI-->>App: PERMISSION_DENIED
        else User Denies with "Don't ask again"
            UI->>PMS: setPermissionFlags(DONT_ASK_AGAIN)
            UI-->>App: PERMISSION_DENIED
        end
    end
```

### 26.5.11 拆分权限（Split Permissions）

随着 Android 的发展，一些权限被拆分为更细粒度的权限。例如，`READ_EXTERNAL_STORAGE` 在 Android 13 中被拆分为 `READ_MEDIA_IMAGES`、`READ_MEDIA_VIDEO` 和 `READ_MEDIA_AUDIO`。`SplitPermissionInfoParcelable` 类跟踪这些拆分：

```java
import android.content.pm.permission.SplitPermissionInfoParcelable;
```

当旧版应用（针对拆分前的 SDK 版本）请求原始权限时，系统会自动考虑拆分后的权限。这确保了向后兼容性，同时允许新版应用仅请求所需的特定访问权限。

### 26.5.12 权限组与用户界面（Permission Groups and UI）

权限按组组织，用于面向用户的权限对话框。`PermissionGroupInfo` 类描述一个组，权限控制器应用（com.android.permissioncontroller）负责处理用户界面。

权限对话框流程：

```mermaid
sequenceDiagram
    participant App as Application
    participant AMS as ActivityManagerService
    participant PC as PermissionController
    participant PMS2 as PermissionManagerService
    participant User as User

    App->>AMS: requestPermissions(["ACCESS_FINE_LOCATION"])
    AMS->>PC: Start GrantPermissionsActivity
    PC->>PMS2: getPermissionGroupInfo()
    PMS2-->>PC: Group: LOCATION
    PC->>PC: Build permission dialog

    PC->>User: Show "Allow MyApp to access location?"
    User-->>PC: "Allow" / "While using" / "Deny"

    alt Allow
        PC->>PMS2: grantRuntimePermission()
        PMS2->>PMS2: Update state
        PMS2->>PMS2: Kill UID for permission change
    else While Using the App
        PC->>PMS2: grantRuntimePermission() with foreground-only flag
    else Deny
        PC->>PMS2: Mark as USER_SET
    end

    PC-->>App: Callback with results
```

### 26.5.13 后台位置访问（Background Location Access）

从 Android 10 开始，后台位置访问需要单独批准。权限 `ACCESS_BACKGROUND_LOCATION` 与 `ACCESS_FINE_LOCATION` / `ACCESS_COARSE_LOCATION` 分开请求，用户会看到专门的对话框。

### 26.5.14 权限委托（Permission Delegation）

`CheckPermissionDelegate` 接口允许组件拦截权限检查：

```java
@GuardedBy("mLock")
private CheckPermissionDelegate mCheckPermissionDelegate;
```

该接口被 Companion Device Manager 和 Virtual Device Manager 使用，以修改配套设备和虚拟显示器的权限行为。委托可以覆盖标准的权限检查结果。

### 26.5.15 虚拟设备权限（Virtual Device Permissions）

Android 14+ 支持按设备的权限状态，即在默认设备和虚拟设备上权限可以有不同的授予状态：

```java
@Override
public int checkPermission(String packageName, String permissionName,
        String persistentDeviceId, @UserIdInt int userId) {
```

`persistentDeviceId` 参数标识权限检查针对的是哪个设备：

```java
private String getPersistentDeviceId(int deviceId) {
    if (deviceId == Context.DEVICE_ID_DEFAULT) {
        return VirtualDeviceManager.PERSISTENT_DEVICE_ID_DEFAULT;
    }
    if (mVirtualDeviceManagerInternal == null) {
        mVirtualDeviceManagerInternal =
                LocalServices.getService(VirtualDeviceManagerInternal.class);
    }
    return mVirtualDeviceManagerInternal == null
            ? VirtualDeviceManager.PERSISTENT_DEVICE_ID_DEFAULT
            : mVirtualDeviceManagerInternal.getPersistentIdForDevice(deviceId);
}
```

### 26.5.16 归因来源（Attribution Sources）

Android 12+ 引入了 `AttributionSource` 系统，用于跟踪参与 API 调用的应用链。这可以对代理 API 实现更精确的权限执行，例如应用 A 调用应用 B，应用 B 代表 A 调用系统 API：

```java
@NonNull
private final AttributionSourceRegistry mAttributionSourceRegistry;
```

`AttributionSource` 链确保调用链中的每个应用都拥有所需权限，防止通过中介应用进行权限提升。

### 26.5.17 权限持久化（Permission Persistence）

权限状态持久化在两个位置：

1. **安装时权限**——存储在 `/data/system/packages.xml`
2. **运行时权限**——按用户存储在 `/data/misc_de/<userId>/apexdata/com.android.permission/runtime-permissions.xml`

`RuntimePermissionsPersistence` 类负责序列化：

```java
import com.android.permission.persistence.RuntimePermissionsPersistence;
import com.android.permission.persistence.RuntimePermissionsState;
```

---
## 26.6 意图解析（Intent Resolution）

意图解析是 Android 将隐式意图（implicit intent）匹配到正确组件的机制。PMS 维护所有已注册意图过滤器（intent filter）的数据库，并执行匹配算法。

### 26.6.1 意图过滤器注册

APK 清单中通过 `<intent-filter>` 元素声明的每个组件，都会注册到 PMS 的 `ComponentResolver`
（`frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolver.java`）：

```java
/** Resolves all Android component types
    [activities, services, providers and receivers]. */
public class ComponentResolver extends ComponentResolverLocked
        implements Snappable<ComponentResolverApi> {
    private static final boolean DEBUG = false;
    private static final String TAG = "PackageManager";
```

`ComponentResolver` 维护四个 `IntentResolver` 实例，每种组件类型一个：

```mermaid
classDiagram
    class ComponentResolver {
        -mActivities: ActivityIntentResolver
        -mServices: ServiceIntentResolver
        -mReceivers: ReceiverIntentResolver
        -mProviders: ProviderIntentResolver
        +queryActivities(Intent, String, long, int)
        +queryServices(Intent, String, long, int)
        +queryReceivers(Intent, String, long, int)
        +queryProviders(Intent, String, long, int)
    }

    class ActivityIntentResolver {
        +queryIntent(Intent, String, boolean, int)
        +addActivity(ParsedActivity, String, List~ParsedIntentInfo~)
    }

    class ServiceIntentResolver {
        +queryIntent(Intent, String, boolean, int)
    }

    class ReceiverIntentResolver {
        +queryIntent(Intent, String, boolean, int)
    }

    class ProviderIntentResolver {
        +queryIntent(Intent, String, boolean, int)
    }

    ComponentResolver --> ActivityIntentResolver
    ComponentResolver --> ServiceIntentResolver
    ComponentResolver --> ReceiverIntentResolver
    ComponentResolver --> ProviderIntentResolver
```

`IntentResolver` 基类（`frameworks/base/services/core/java/com/android/server/IntentResolver.java`）实现了核心匹配算法。

### 26.6.2 意图匹配算法

Android 意图匹配算法按顺序考虑以下属性：

1. **Action（动作）** —— 字符串动作（例如 `android.intent.action.VIEW`）。如果意图指定了动作，则过滤器必须包含该动作。

2. **Data（数据）** —— URI 的 scheme（协议）、host（主机）、port（端口）、path（路径）和 MIME 类型。匹配规则如下：
   - 如果过滤器指定了 scheme，则意图的 URI scheme 必须匹配
   - 如果过滤器指定了 host，则意图的 URI host 必须匹配
   - 路径匹配支持字面匹配、前缀匹配和模式匹配

3. **Category（类别）** —— 意图所属的类别。过滤器必须包含意图中指定的**所有**类别。（对于通过 `startActivity()` 启动的 Activity，`DEFAULT` 类别会被隐式添加。）

4. **Package（包名）** —— 如果意图指定了包名，则只考虑该包中的组件（显式意图行为）。

```mermaid
flowchart TD
    Intent["Intent"] --> CheckExplicit{"Explicit?<br/>(has ComponentName)"}
    CheckExplicit -->|"Yes"| Direct["Deliver to named component"]
    CheckExplicit -->|"No"| MatchAction{"Match Action"}
    MatchAction -->|"No match"| Fail["Resolution failed"]
    MatchAction -->|"Match"| MatchData{"Match Data<br/>(URI + MIME type)"}
    MatchData -->|"No match"| Fail
    MatchData -->|"Match"| MatchCategory{"Match Categories"}
    MatchCategory -->|"No match"| Fail
    MatchCategory -->|"Match"| Candidates["Candidate list"]
    Candidates --> Priority{"Sort by priority"}
    Priority --> SingleResult{"Single winner?"}
    SingleResult -->|"Yes"| Deliver["Deliver to component"]
    SingleResult -->|"No"| Chooser["Show chooser / use preferred"]
```

### 26.6.3 ResolveIntentHelper

`ResolveIntentHelper` 类
（`frameworks/base/services/core/java/com/android/server/pm/ResolveIntentHelper.java`）
协调意图解析过程：

```java
final class ResolveIntentHelper {
    @NonNull private final Context mContext;
    @NonNull private final PlatformCompat mPlatformCompat;
    @NonNull private final UserManagerService mUserManager;
    @NonNull private final PreferredActivityHelper mPreferredActivityHelper;
    @NonNull private final DomainVerificationManagerInternal mDomainVerificationManager;
    @NonNull private final UserNeedsBadgingCache mUserNeedsBadging;
    @NonNull private final Supplier<ResolveInfo> mResolveInfoSupplier;
    @NonNull private final Supplier<ActivityInfo> mInstantAppInstallerActivitySupplier;
```

主要的解析方法：

```java
public ResolveInfo resolveIntentInternal(Computer computer, Intent intent,
        String resolvedType, long flags, long privateResolveFlags,
        int userId, boolean resolveForStart,
        int filterCallingUid, int callingPid) {
    try {
        Trace.traceBegin(TRACE_TAG_PACKAGE_MANAGER, "resolveIntent");

        if (!mUserManager.exists(userId)) return null;
        final int callingUid = Binder.getCallingUid();
        flags = computer.updateFlagsForResolve(flags, userId,
                filterCallingUid, resolveForStart,
                computer.isImplicitImageCaptureIntentAndNotSetByDpc(
                        intent, userId, resolvedType, flags));
        computer.enforceCrossUserPermission(callingUid, userId,
                false, false, "resolve intent");

        final List<ResolveInfo> query =
                computer.queryIntentActivitiesInternal(intent,
                        resolvedType, flags, privateResolveFlags,
                        filterCallingUid, callingPid, userId,
                        resolveForStart, true);
        // ...
        final ResolveInfo bestChoice = chooseBestActivity(computer,
                intent, resolvedType, flags, privateResolveFlags,
                query, userId, queryMayBeFiltered);
        return bestChoice;
    } finally {
        Trace.traceEnd(TRACE_TAG_PACKAGE_MANAGER);
    }
}
```

### 26.6.4 chooseBestActivity

当多个 Activity 匹配同一个意图时，`chooseBestActivity()` 确定使用哪一个：

```java
private ResolveInfo chooseBestActivity(Computer computer, Intent intent,
        String resolvedType, long flags, long privateResolveFlags,
        List<ResolveInfo> query, int userId, boolean queryMayBeFiltered) {
    if (query != null) {
        final int n = query.size();
        if (n == 1) {
            return query.get(0);
        } else if (n > 1) {
            ResolveInfo r0 = query.get(0);
            ResolveInfo r1 = query.get(1);
            // If the first activity has a higher priority, or a different
            // default, then it is always desirable to pick it.
            if (r0.priority != r1.priority
                    || r0.preferredOrder != r1.preferredOrder
                    || r0.isDefault != r1.isDefault) {
                return query.get(0);
            }
            // If we have saved a preference for a preferred activity
            // for this Intent, use that.
            ResolveInfo ri = mPreferredActivityHelper
                    .findPreferredActivityNotLocked(computer, intent,
                            resolvedType, flags, query, true, false,
                            debug, userId, queryMayBeFiltered);
            if (ri != null) {
                return ri;
            }
            // ...check for instant apps, browser intents
```

优先级排序如下：

1. **优先级（Priority）** —— 意图过滤器的数字优先级（系统应用可以拥有更高优先级）
2. **首选顺序（Preferred Order）** —— 用户设置的默认值（通过“始终使用此应用”）
3. **是否默认（Is Default）** —— 过滤器是否包含 `CATEGORY_DEFAULT`
4. **首选 Activity（Preferred Activity）** —— 保存的用户偏好
5. **域名验证（Domain Verification）** —— 应用链接（App Links）验证状态
6. **选择器对话框（Chooser Dialog）** —— 若无明确胜出者，向用户显示选择界面

### 26.6.5 首选 Activity（Preferred Activities）

当用户在对话框中选择“始终”时，PMS 会保存一条 `PreferredActivity` 记录。`PreferredActivityHelper` 管理这些记录：

```java
private final PreferredActivityHelper mPreferredActivityHelper;
```

首选 Activity 按用户存储在 `preferred-activities.xml` 中。

### 26.6.6 应用链接与域名验证

对于 Web 意图（HTTP/HTTPS），Android 使用**应用链接（App Links）**——即应用与 Web 域名之间的已验证关联。`DomainVerificationManagerInternal` 负责处理：

1. **数字资产链接（Digital Asset Links）** —— 应用通过其网站上的 `/.well-known/assetlinks.json` 声明域名所有权
2. **自动验证（Automatic Verification）** —— 系统在安装时验证这些声明
3. **已验证状态（Verified Status）** —— 已验证的应用在匹配 Web URL 时会被自动选中

```java
@NonNull
final DomainVerificationManagerInternal mDomainVerificationManager;
```

### 26.6.7 跨 Profile 意图解析

PMS 支持管理式 profile（工作 profile）的跨 profile 意图解析。`CrossProfileIntentFilter` 和 `CrossProfileResolver` 类负责在个人 profile 和工作 profile 之间转发意图：

```java
List<CrossProfileIntentFilter> getMatchingCrossProfileIntentFilters(
        Intent intent, String resolvedType, int userId);
```

### 26.6.8 受保护的动作（Protected Actions）

某些意图动作是“受保护”的——只有系统应用才能为它们注册高优先级的意图过滤器。这可以防止第三方应用拦截关键的系统意图：

来自 `ComponentResolver.java`：

```java
/**
 * The set of all protected actions [i.e. those actions for which a high
 * priority intent filter is disallowed].
 */
private static final Set<String> PROTECTED_ACTIONS = new ArraySet<>();
static {
    PROTECTED_ACTIONS.add(Intent.ACTION_SEND);
    PROTECTED_ACTIONS.add(Intent.ACTION_SENDTO);
    PROTECTED_ACTIONS.add(Intent.ACTION_SEND_MULTIPLE);
    PROTECTED_ACTIONS.add(Intent.ACTION_VIEW);
}
```

当非系统应用为受保护动作声明优先级大于 0 的意图过滤器时，其优先级会被静默限制为 0。这确保了系统应用在这些关键动作上总能赢得优先级竞争。

### 26.6.9 即时应用解析（Instant App Resolution）

即时应用（无需完整安装即可运行的应用）具有特殊的解析规则。它们仅在特定情况下对调用方可见：

```java
/**
 * Normally instant apps can only be resolved when they're visible to
 * the caller. However, if resolveForStart is true, all instant apps
 * are visible since we need to allow the system to start any installed
 * application.
 */
```

两阶段即时应用解析的工作方式为：

1. **阶段 1（Phase 1）** —— 检查本地已安装的即时应用
2. **阶段 2（Phase 2）** —— 查询即时应用解析器（基于云端）以寻找匹配的应用

```java
static final int INSTANT_APP_RESOLUTION_PHASE_TWO = 20;
```

### 26.6.10 更安全的 Intent 工具类

Android 14+ 引入了 `SaferIntentUtils`，以防止通过隐式意图解析到未导出的组件：

```java
if (resolveForStart) {
    var args = new SaferIntentUtils.IntentArgs(intent, resolvedType,
            false /* isReceiver */, true, filterCallingUid, callingPid);
    args.platformCompat = mPlatformCompat;
    SaferIntentUtils.filterNonExportedComponents(args, query);
}
```

在解析用于启动 Activity 的意图时，这会过滤掉所有未导出的组件，从而防止内部组件意外暴露。

### 26.6.11 相机意图保护

从 Android 11 开始，相机意图必须匹配系统应用，除非设备策略控制器（Device Policy Controller, DPC）已明确设置了不同的默认值：

```java
boolean isImplicitImageCaptureIntentAndNotSetByDpc(
        Intent intent, int userId, String resolvedType, long flags);
```

这可以防止恶意软件拦截相机意图。

### 26.6.12 Query Intent Activities Internal

`Computer` 接口上的核心查询方法 `queryIntentActivitiesInternal` 支持多个重载，具有不同级别的控制：

```java
// Full control version
@NonNull List<ResolveInfo> queryIntentActivitiesInternal(
        Intent intent, String resolvedType,
        @PackageManager.ResolveInfoFlagsBits long flags,
        @PackageManagerInternal.PrivateResolveFlags long privateResolveFlags,
        int filterCallingUid, int callingPid, int userId,
        boolean resolveForStart, boolean allowDynamicSplits);

// Simplified version with filtering UID
@NonNull List<ResolveInfo> queryIntentActivitiesInternal(
        Intent intent, String resolvedType,
        long flags, int filterCallingUid, int userId);

// Minimal version
@NonNull List<ResolveInfo> queryIntentActivitiesInternal(
        Intent intent, String resolvedType, long flags, int userId);
```

`filterCallingUid` 参数至关重要——它决定了调用方可见哪些包。`allowDynamicSplits` 标志控制是否应考虑未安装的动态功能模块。

### 26.6.13 解析后过滤

在初步匹配之后，结果会经过解析后过滤：

```java
List<ResolveInfo> applyPostResolutionFilter(
        @NonNull List<ResolveInfo> resolveInfos,
        String ephemeralPkgName,
        boolean allowDynamicSplits,
        int filterCallingUid,
        boolean resolveForStart,
        int userId,
        Intent intent);
```

该过滤器：

1. 移除不应可见的瞬时（即时）应用
2. 应用包可见性规则
3. 处理动态拆分解析
4. 强制执行用户特定限制

### 26.6.14 包可见性过滤

从 Android 11 开始，应用默认无法看到其他已安装的包。`AppsFilter` 机制实现了这一点：

```java
@Watched
final AppsFilterImpl mAppsFilter;
```

应用必须在其清单中声明 `<queries>` 元素，或持有 `QUERY_ALL_PACKAGES` 权限，才能看到其他包。`Computer` 接口公开了此过滤功能：

```java
boolean shouldFilterApplication(@Nullable PackageStateInternal ps,
        int callingUid, @Nullable ComponentName component,
        @PackageManager.ComponentType int componentType, int userId);
```

---
## 26.7 拆分 APK 与应用 Bundle（Split APKs and App Bundles）

拆分 APK 允许应用以多个 APK 文件而非单个单一 APK 的形式交付。这是支持 Google Play 应用 Bundle 格式的核心特性，可大幅缩减下载大小。

### 26.7.1 拆分 APK 架构（Split APK Architecture）

拆分 APK 安装由以下部分组成：

1. **基础 APK（Base APK）**（`base.apk`）—— 包含清单、核心代码和基础资源
2. **配置拆分（Configuration Splits）**—— 设备特定资源：
   - `split_config.arm64_v8a.apk` —— arm64 的原生库
   - `split_config.en.apk` —— 英文字符串资源
   - `split_config.xxhdpi.apk` —— XXHDPI 密度资源
3. **功能拆分（Feature Splits）**—— 可选的功能模块：
   - `split_feature1.apk` —— 动态功能模块
   - `split_feature2.apk` —— 另一个功能模块

```mermaid
graph TD
    subgraph "Split APK Structure"
        BASE["base.apk<br/>(AndroidManifest.xml, core code,<br/>base resources)"]

        subgraph "Configuration Splits"
            ABI["split_config.arm64_v8a.apk<br/>(Native libraries)"]
            LANG["split_config.en.apk<br/>(Language resources)"]
            DPI["split_config.xxhdpi.apk<br/>(Density resources)"]
        end

        subgraph "Feature Splits"
            F1["split_feature_camera.apk<br/>(Camera feature module)"]
            F2["split_feature_ar.apk<br/>(AR feature module)"]
        end
    end

    BASE --> ABI
    BASE --> LANG
    BASE --> DPI
    BASE --> F1
    F1 --> F2

    style BASE fill:#f96,stroke:#333
    style ABI fill:#69f,stroke:#333
    style LANG fill:#69f,stroke:#333
    style DPI fill:#69f,stroke:#333
    style F1 fill:#6f9,stroke:#333
    style F2 fill:#6f9,stroke:#333
```

### 26.7.2 拆分依赖（Split Dependencies）

功能拆分可以使用 `<uses-split>` 清单元素声明对其他拆分的依赖。`SplitDependencyLoader`
（`frameworks/base/core/java/android/content/pm/split/SplitDependencyLoader.java`）
管理依赖树：

```java
/**
 * A helper class that implements the dependency tree traversal for splits.
 * Callbacks are implemented by subclasses to notify whether a split has already
 * been constructed and is cached, and to actually create the split requested.
 *
 * All inputs and outputs are assumed to be indices into an array of splits.
 */
public abstract class SplitDependencyLoader<E extends Exception> {
    private final @NonNull SparseArray<int[]> mDependencies;

    protected SplitDependencyLoader(
            @NonNull SparseArray<int[]> dependencies) {
        mDependencies = dependencies;
    }
```

依赖遍历算法采用自底向上的遍历方式：

```java
protected void loadDependenciesForSplit(int splitIdx) throws E {
    if (isSplitCached(splitIdx)) {
        return;
    }

    // Special case the base, since it has no dependencies.
    if (splitIdx == 0) {
        final int[] configSplitIndices = collectConfigSplitIndices(0);
        constructSplit(0, configSplitIndices, -1);
        return;
    }

    // Build up the dependency hierarchy.
    final IntArray linearDependencies = new IntArray();
    linearDependencies.add(splitIdx);

    // Collect all the dependencies that need to be constructed.
    // They will be listed from leaf to root.
    while (true) {
        final int[] deps = mDependencies.get(splitIdx);
        if (deps != null && deps.length > 0) {
            splitIdx = deps[0];
        } else {
            splitIdx = -1;
        }
        if (splitIdx < 0 || isSplitCached(splitIdx)) {
            break;
        }
        linearDependencies.add(splitIdx);
    }

    // Visit each index, from right to left (root to leaf).
    int parentIdx = splitIdx;
    for (int i = linearDependencies.size() - 1; i >= 0; i--) {
        final int idx = linearDependencies.get(i);
        final int[] configSplitIndices = collectConfigSplitIndices(idx);
        constructSplit(idx, configSplitIndices, parentIdx);
        parentIdx = idx;
    }
}
```

### 26.7.3 运行时拆分加载（Runtime Split Loading）

运行时，拆分由扩展了 `SplitDependencyLoader` 的 `LoadedApk` 加载：

来自 `frameworks/base/core/java/android/app/LoadedApk.java`：

```java
private class SplitDependencyLoaderImpl
        extends SplitDependencyLoader<NameNotFoundException> {
```

该实现：

1. 检查拆分的 ClassLoader 和 Resources 是否已缓存
2. 从请求的拆分到基础拆分的依赖树进行遍历
3. 按根到叶的顺序构造 ClassLoader 和 Resources 对象
4. 缓存结果供后续加载使用

### 26.7.4 拆分安装（Split Installation）

拆分 APK 使用 `MODE_INHERIT_EXISTING` 会话进行安装：

```java
static final int MODE_INHERIT_EXISTING = PackageInstaller.SessionParams.MODE_INHERIT_EXISTING;
```

继承时，新会话：

1. 从所有现有拆分开始
2. 可以添加新的拆分
3. 可以移除现有拆分
4. 必须始终包含基础 APK

### 26.7.5 磁盘布局（On-Disk Layout）

已安装的拆分 APK 与基础 APK 存放在一起：

```
/data/app/~~random/com.example.app-random/
  +-- base.apk
  +-- split_config.arm64_v8a.apk
  +-- split_config.en.apk
  +-- split_config.xxhdpi.apk
  +-- split_feature_camera.apk
  +-- lib/
  |     +-- arm64/
  |           +-- libnative.so
  +-- oat/
        +-- arm64/
              +-- base.odex
              +-- base.vdex
```

### 26.7.6 拆分 APK 清单声明（Split APK Manifest Declarations）

每个拆分 APK 都有自己的 `AndroidManifest.xml`，用于声明其角色：

**基础 APK 清单：**
```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.app"
    android:versionCode="100"
    android:isFeatureSplit="false"
    split="">
    <application android:label="My App">
        <activity android:name=".MainActivity">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
```

**功能拆分清单：**
```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.app"
    split="feature_camera"
    android:isFeatureSplit="true">
    <uses-split android:name="feature_base" />
    <application>
        <activity android:name=".camera.CameraActivity"
            android:splitName="feature_camera" />
    </application>
</manifest>
```

**配置拆分清单：**
```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.app"
    split="config.arm64_v8a"
    android:isFeatureSplit="false"
    configForSplit="">
</manifest>
```

拆分的关键清单属性：

| 属性 | 用途 |
|------|------|
| `split` | 该拆分的名称（基础拆分为空） |
| `android:isFeatureSplit` | 是功能拆分还是配置拆分 |
| `configForSplit` | 此配置应用于哪个拆分 |
| `<uses-split>` | 对另一个拆分的依赖 |
| `android:splitName` | 将组件链接到其所属拆分 |

### 26.7.7 拆分 ClassLoader 架构（Split ClassLoader Architecture）

每个拆分都有自己的 ClassLoader 条目，但它们共享一个父链：

```mermaid
graph TD
    Boot["Boot ClassLoader<br/>(java.lang, android.*)"]
    Base["PathClassLoader<br/>base.apk"]
    F1["DelegateLastClassLoader<br/>split_feature_camera.apk"]
    F2["DelegateLastClassLoader<br/>split_feature_ar.apk"]

    Boot --> Base
    Base --> F1
    F1 --> F2

    subgraph "Config splits loaded with their parent"
        C1["split_config.arm64_v8a.apk<br/>(loaded with base)"]
        C2["split_config.en.apk<br/>(loaded with base)"]
    end

    Base -.-> C1
    Base -.-> C2
```

功能拆分使用 `DelegateLastClassLoader`，允许功能类覆盖基础类，实现真正的模块化。

### 26.7.8 拆分资源合并（Resource Merging for Splits）

加载拆分时，它们的资源会合并到一个 `Resources` 对象中。合并顺序遵循拆分依赖树，后加载的拆分在资源冲突时会覆盖先前的资源。

`collectConfigSplitIndices()` 方法识别哪些配置拆分属于给定功能拆分：

```java
private @NonNull int[] collectConfigSplitIndices(int splitIdx) {
    // The config splits appear after the first element.
    final int[] deps = mDependencies.get(splitIdx);
    if (deps == null || deps.length <= 1) {
        return EmptyArray.INT;
    }
    return Arrays.copyOfRange(deps, 1, deps.length);
}
```

### 26.7.9 动态交付（Dynamic Delivery）

动态交付系统允许功能在初次安装后按需交付。当请求功能模块时：

1. 应用通过 Play Core 库请求模块
2. Play 商店下载拆分 APK
3. PMS 将其作为附加拆分安装
4. 应用收到通知并可以加载新代码

PMS 通过意图解析中的 `allowDynamicSplits` 参数支持此功能：

```java
@NonNull List<ResolveInfo> queryIntentActivitiesInternal(
        Intent intent, String resolvedType, long flags,
        long privateResolveFlags, int filterCallingUid,
        int callingPid, int userId,
        boolean resolveForStart, boolean allowDynamicSplits);
```

---
## 26.8 覆盖系统（Overlay System）

运行时资源覆盖（Runtime Resource Overlay, RRO）系统允许在无需修改应用本身的情况下，在运行时修改应用的资源。这是主题定制、运营商定制和 OEM 品牌化的基础。

### 26.8.1 OverlayManagerService 架构

覆盖系统由 `OverlayManagerService` (OMS) 管理
（`frameworks/base/services/core/java/com/android/server/om/OverlayManagerService.java`）：

```java
/**
 * Service to manage asset overlays.
 *
 * <p>Asset overlays are additional resources that come from apks loaded
 * alongside the system and app apks. This service, the OverlayManagerService
 * (OMS), tracks which installed overlays to use and provides methods to change
 * this. Changes propagate to running applications as part of the Activity
 * lifecycle. This allows Activities to reread their resources at a well
 * defined point.</p>
 */
```

OMS 架构遵循分层设计：

```mermaid
graph TB
    subgraph "Layer 1: Service Interface"
        OMS["OverlayManagerService"]
        AIDL["IOverlayManager<br/>(AIDL interface)"]
    end

    subgraph "Layer 2: Business Logic"
        IMPL["OverlayManagerServiceImpl"]
    end

    subgraph "Layer 3: Persistence & State"
        SETTINGS["OverlayManagerSettings<br/>(overlays.xml)"]
        IDMAP["IdmapManager<br/>(idmap daemon)"]
    end

    subgraph "External"
        FRAMEWORK["Android Framework"]
        PMS2["PackageManagerService"]
    end

    FRAMEWORK <-->|"AIDL calls"| AIDL
    PMS2 -->|"Package events"| OMS
    AIDL --> OMS
    OMS --> IMPL
    IMPL --> SETTINGS
    IMPL --> IDMAP
```

Javadoc 描述了 OMS 的三个输入来源：

1. **SystemService 回调** —— 启动和用户切换事件
2. **PMS 意图** —— 包安装/删除/更新广播
3. **AIDL 接口** —— 启用/禁用覆盖的外部请求

### 26.8.2 RRO 工作原理

覆盖 APK 声明一个目标包并提供替代资源：

```xml
<!-- Overlay AndroidManifest.xml -->
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.overlay"
    android:targetPackage="com.example.target"
    android:isResourceOverlay="true">
    <overlay
        android:category="theme"
        android:isStatic="false"
        android:priority="1" />
</manifest>
```

当覆盖启用时，资源查找链会被修改：

```mermaid
flowchart LR
    Lookup["Resource Lookup<br/>R.string.app_name"] --> Overlay["Check Overlay<br/>(overlay/res/)"]
    Overlay -->|"Found"| UseOverlay["Use Overlay Value"]
    Overlay -->|"Not found"| Base["Check Base App<br/>(base/res/)"]
    Base --> UseBase["Use Base Value"]
```

### 26.8.3 Idmap 文件

`IdmapManager` 创建 **idmap** 文件，这些文件将目标包的资源 ID 映射到覆盖包。Idmap 文件使资源系统能够快速查找覆盖资源，而无需在运行时扫描覆盖 APK。

来自 `frameworks/base/services/core/java/com/android/server/om/IdmapManager.java`：

idmap 守护进程（`idmap2d`）作为原生服务运行，负责：

1. 为覆盖/目标对创建 idmap 文件
2. 验证现有 idmap 文件是否仍然有效
3. 删除过时的 idmap 文件

Idmap 状态：

```java
static final int IDMAP_NOT_EXIST = 0;
static final int IDMAP_IS_VERIFIED = 1;
static final int IDMAP_IS_MODIFIED = 2;
```

### 26.8.4 覆盖状态

每个覆盖都会经过明确定义的状态转换：

```java
static final int STATE_DISABLED = OverlayInfo.STATE_DISABLED;
static final int STATE_ENABLED = OverlayInfo.STATE_ENABLED;
static final int STATE_MISSING_TARGET = OverlayInfo.STATE_MISSING_TARGET;
static final int STATE_NO_IDMAP = OverlayInfo.STATE_NO_IDMAP;
static final int STATE_OVERLAY_IS_BEING_REPLACED =
        OverlayInfo.STATE_OVERLAY_IS_BEING_REPLACED;
static final int STATE_SYSTEM_UPDATE_UNINSTALL =
        OverlayInfo.STATE_SYSTEM_UPDATE_UNINSTALL;
static final int STATE_TARGET_IS_BEING_REPLACED =
        OverlayInfo.STATE_TARGET_IS_BEING_REPLACED;
```

状态转换图：

```mermaid
stateDiagram-v2
    [*] --> DISABLED: Overlay installed
    DISABLED --> ENABLED: User/system enables
    ENABLED --> DISABLED: User/system disables

    [*] --> MISSING_TARGET: Target not installed
    MISSING_TARGET --> DISABLED: Target installed
    DISABLED --> MISSING_TARGET: Target uninstalled

    DISABLED --> NO_IDMAP: Idmap creation failed
    NO_IDMAP --> DISABLED: Idmap created

    ENABLED --> OVERLAY_BEING_REPLACED: Overlay update
    OVERLAY_BEING_REPLACED --> ENABLED: Update complete

    ENABLED --> TARGET_BEING_REPLACED: Target update
    TARGET_BEING_REPLACED --> ENABLED: Update complete
```

### 26.8.5 OverlayManagerServiceImpl

`OverlayManagerServiceImpl`
（`frameworks/base/services/core/java/com/android/server/om/OverlayManagerServiceImpl.java`）
实现了核心业务逻辑：

```java
/**
 * Internal implementation of OverlayManagerService.
 *
 * Methods in this class should only be called by the OverlayManagerService.
 * This class is not thread-safe; the caller is expected to ensure the
 * necessary thread synchronization.
 */
final class OverlayManagerServiceImpl {
    private final PackageManagerHelper mPackageManager;
    private final IdmapManager mIdmapManager;
    private final OverlayManagerSettings mSettings;
    private final OverlayConfig mOverlayConfig;
    private final String[] mDefaultOverlays;
```

它将覆盖管理器的状态（来自 `overlays.xml`）与包管理器的状态（来自 AndroidManifest.xml 解析）进行协调：

```java
/**
 * Helper method to merge the overlay manager's (as read from overlays.xml)
 * and package manager's (as parsed from AndroidManifest.xml files) views
 * on overlays.
 *
 * Both managers are usually in agreement, but especially after an OTA
 * things may differ. The package manager is always providing the truth;
 * the overlay manager has to adapt.
 */
```

### 26.8.6 覆盖持久化

覆盖状态持久化在 `/data/system/overlays.xml` 中。`OverlayManagerSettings` 类负责读写此文件。

### 26.8.7 覆盖配置

系统覆盖通过 `OverlayConfig` 进行配置，该配置从以下位置读取：

```
/product/overlay/config/config.xml
/vendor/overlay/config/config.xml
/system/overlay/config/config.xml
```

配置参数包括：

- **默认启用状态** —— 覆盖默认是开启还是关闭
- **可变性（Mutability）** —— 覆盖是否可以在运行时启用/禁用
- **优先级（Priority）** —— 当多个覆盖针对同一资源时的排序

覆盖配置在系统扫描期间初始化：

```java
final OverlayConfig overlayConfig = OverlayConfig.initializeSystemInstance(
        consumer -> mPm.forEachPackageState(mPm.snapshotComputer(),
                packageState -> {
                    var pkg = packageState.getPkg();
                    if (pkg != null) {
                        consumer.accept(pkg, packageState.isSystem(),
                                apkInApexPreInstalledPaths.get(
                                        pkg.getPackageName()));
                    }
                }));
```

### 26.8.8 虚构覆盖（Fabricated Overlays）

Android 12+ 支持 **虚构覆盖** —— 在运行时创建的覆盖，无需实际的 APK。这些用于动态主题（Material You）：

```java
TYPE_REGISTER_FABRICATED
TYPE_UNREGISTER_FABRICATED
```

虚构覆盖通过 `FabricatedOverlayInternal` 以编程方式创建，并通过 OMS AIDL 接口注册。

### 26.8.9 覆盖类别和策略

覆盖按类别组织，以定义其用途：

| 类别 | 用途 |
|----------|---------|
| `android.theme.customization.accent_color` | Material You 强调色 |
| `android.theme.customization.system_palette` | 系统调色板 |
| `android.theme.customization.theme_style` | 整体主题风格 |
| `android.theme.customization.font` | 系统字体 |
| `android.theme.customization.icon_shape` | 应用图标遮罩形状 |
| `android.theme.customization.signal_icon` | 信号强度图标 |
| `android.theme.customization.wifi_icon` | WiFi 图标 |
| `android.theme.customization.navbar` | 导航栏样式 |

类别帮助系统组织覆盖并防止冲突。在同一类别中，覆盖按优先级排序，每个目标包在每个类别中只能有一个覆盖处于活动状态。

### 26.8.10 覆盖安全模型

覆盖安全性在多个层面实施：

1. **签名检查** —— 针对系统包的可变覆盖可能需要与目标或特权签名匹配。

2. **可覆盖性声明（Overlayable declarations）** —— 目标包可以使用 `<overlayable>` 标签声明其哪些资源是可覆盖的：

```xml
<!-- In the target package's res/values/overlayable.xml -->
<resources>
    <overlayable name="ThemeColors" actor="overlay://theme">
        <policy type="public">
            <item type="color" name="accent_device_default_light" />
            <item type="color" name="accent_device_default_dark" />
        </policy>
    </overlayable>
</resources>
```

3. **策略类型** —— 控制谁可以覆盖什么：
   - `public` —— 任何覆盖都可以修改
   - `system` —— 仅系统覆盖
   - `vendor` —— 仅供应商覆盖
   - `product` —— 仅产品覆盖
   - `signature` —— 仅使用相同密钥签名的覆盖
   - `actor` —— 仅指定的参与者覆盖

4. **OverlayActorEnforcer** 验证调用者是否有权修改给定可覆盖项的覆盖。

### 26.8.11 覆盖与 PMS 交互

OMS 严重依赖 PMS 获取包信息。当 PMS 广播包事件时，OMS 会更新其状态：

```mermaid
sequenceDiagram
    participant PMS as PackageManagerService
    participant OMS as OverlayManagerService
    participant IMPL as OverlayManagerServiceImpl
    participant IDMAP as IdmapManager
    participant APP as Running Application

    PMS->>OMS: ACTION_PACKAGE_ADDED (overlay)
    OMS->>IMPL: onPackageAdded()
    IMPL->>IMPL: updateState()
    IMPL->>IDMAP: createIdmap(overlay, target)
    IDMAP->>IDMAP: idmap2d: create idmap file
    IMPL->>IMPL: State = DISABLED (default)

    Note over OMS: User or system enables overlay

    OMS->>IMPL: setEnabled(overlay, true)
    IMPL->>IMPL: State = ENABLED
    IMPL->>IMPL: updateOverlayPaths()
    IMPL->>PMS: setOverlayPaths(target, paths)
    PMS->>APP: Configuration change
    APP->>APP: Reload resources with overlay
```

### 26.8.12 覆盖路径

当覆盖启用时，PMS 会更新包的覆盖路径，资源系统在资源查找期间会使用这些路径：

```java
// Recorded overlay paths configuration for the Android app info.
private String[] mPlatformPackageOverlayPaths = null;
private String[] mPlatformPackageOverlayResourceDirs = null;
```

`OverlayPaths` 类封装了路径信息：

```java
import android.content.pm.overlay.OverlayPaths;
```

### 26.8.13 Idmap 内部机制：idmap2d 守护进程

实际的 idmap 文件创建委托给 `idmap2d`，这是一个由 `IdmapDaemon` 类管理的原生守护进程。该守护进程使用惰性生命周期 —— 它按需启动，并在空闲 10 秒后关闭：

```java
// frameworks/base/services/core/java/com/android/server/om/IdmapDaemon.java
/**
 * To prevent idmap2d from continuously running, the idmap daemon will
 * terminate after 10 seconds without a transaction.
 **/
class IdmapDaemon {
    private static final int SERVICE_TIMEOUT_MS = 10000;
    private static final String IDMAP_DAEMON = "idmap2d";
```

该守护进程通过 `IIdmap2` AIDL 接口进行通信。每次连接都通过引用计数跟踪 —— 守护进程仅在所有连接关闭时才会关闭：

```mermaid
sequenceDiagram
    participant IM as IdmapManager
    participant ID as IdmapDaemon
    participant D as idmap2d (native)

    IM->>ID: createIdmap(target, overlay)
    ID->>ID: getIdmapService() [starts daemon if needed]
    ID->>D: IIdmap2.verifyIdmap()

    alt Already verified
        D-->>ID: true (verified)
        ID-->>IM: IDMAP_IS_VERIFIED
    else Needs creation
        D-->>ID: false
        ID->>D: IIdmap2.createIdmap()
        D-->>ID: idmap path
        ID-->>IM: IDMAP_IS_MODIFIED | IDMAP_IS_VERIFIED
    end

    Note over ID: Timer starts (10s)
    Note over ID: No more requests
    ID->>D: SystemService.stop("idmap2d")
```

对于启动期间的批量操作（当许多覆盖同时需要 idmap 创建时），`IdmapManager` 通过 `createIdmaps()` 批量处理请求，并根据 IPC 大小限制进行拆分，以避免超出 Binder 事务缓冲区：

```java
// frameworks/base/services/core/java/com/android/server/om/IdmapManager.java
private static final int MAX_IPC_SIZE = IBinder.getSuggestedMaxIpcSizeBytes();

// Split the input list of IdmapParams so we don't exceed the max IPC size.
private static List<List<IdmapParams>> splitIdmapParams(
        final List<IdmapParams> idmapParams) {
```

在批量 idmap 创建期间，当前线程的 Watchdog 会被暂停，因为该操作可能较慢：

```java
Watchdog.getInstance().pauseWatchingCurrentThread("idmap creation may be slow");
```

### 26.8.14 覆盖策略执行

`IdmapManager.calculateFulfilledPolicies()` 方法计算一个位掩码，表示给定覆盖包满足哪些覆盖策略。这些策略直接对应于 `overlayable.xml` 中的 `<policy>` 元素：

```java
// frameworks/base/services/core/java/com/android/server/om/IdmapManager.java
int calculateFulfilledPolicies(@NonNull final AndroidPackage targetPackage,
        @NonNull PackageState overlayPackageState,
        @NonNull final AndroidPackage overlayPackage,
        @UserIdInt int userId) {
    int fulfilledPolicies = OverlayablePolicy.PUBLIC;

    // Overlay matches target signature
    if (mPackageManager.signaturesMatching(targetPackage.getPackageName(),
            overlayPackage.getPackageName(), userId)) {
        fulfilledPolicies |= OverlayablePolicy.SIGNATURE;
    }

    // Overlay matches actor signature
    if (matchesActorSignature(targetPackage, overlayPackage, userId)) {
        fulfilledPolicies |= OverlayablePolicy.ACTOR_SIGNATURE;
    }
```

完整的策略位掩码包括基于分区的策略：

| 策略 | 条件 |
|--------|-----------|
| `PUBLIC` | 始终授予 |
| `SIGNATURE` | 覆盖与目标使用相同密钥签名 |
| `ACTOR_SIGNATURE` | 覆盖与指定参与者使用相同密钥签名 |
| `CONFIG_SIGNATURE` | 覆盖与 `overlay-config-signature` 包匹配 |
| `SYSTEM_PARTITION` | 覆盖位于 `/system` 或 `/system_ext` |
| `VENDOR_PARTITION` | 覆盖位于 `/vendor` |
| `PRODUCT_PARTITION` | 覆盖位于 `/product` |
| `ODM_PARTITION` | 覆盖位于 `/odm` |
| `OEM_PARTITION` | 覆盖位于 `/oem` |

Android Q 之前的覆盖会获得特殊的向后兼容处理：

```java
// frameworks/base/services/core/java/com/android/server/om/IdmapManager.java
boolean enforceOverlayable(@NonNull PackageState overlayPackageState,
        @NonNull final AndroidPackage overlayPackage) {
    if (overlayPackage.getTargetSdkVersion() >= VERSION_CODES.Q) {
        return true; // Always enforce for Q+
    }
    // Pre-Q vendor overlays: enforce only if vendor partition is Q+
    if (overlayPackageState.isVendor()) {
        return VENDOR_IS_Q_OR_LATER;
    }
    // Pre-Q system/platform-signed overlays: don't enforce
    return !(overlayPackageState.isSystem()
            || overlayPackage.isSignedWithPlatformKey());
}
```

### 26.8.15 OverlayActorEnforcer

`OverlayActorEnforcer` 验证调用 UID 是否有权修改给定可覆盖项的覆盖。参与者通过 URI 标识，格式为 `overlay://<namespace>/<name>`：

```java
// frameworks/base/services/core/java/com/android/server/om/OverlayActorEnforcer.java
/**
 * Performs verification that a calling UID can act on a target package's
 * overlayable.
 */
public class OverlayActorEnforcer {
    static Pair<String, ActorState> getPackageNameForActor(
            @NonNull String actorUriString,
            @NonNull Map<String, Map<String, String>> namedActors) {
        Uri actorUri = Uri.parse(actorUriString);
        String actorScheme = actorUri.getScheme();
        // Must be "overlay" scheme with exactly one path segment
        if (!"overlay".equals(actorScheme)
                || CollectionUtils.size(actorPathSegments) != 1) {
            return Pair.create(null, ActorState.INVALID_OVERLAYABLE_ACTOR_NAME);
        }
```

命名参与者在 `SystemConfig` 中定义，并将参与者 URI 映射到包名。执行器检查调用 UID 是否与目标可覆盖项的指定参与者包匹配。

### 26.8.16 虚构覆盖内部机制

虚构覆盖（在运行时创建，无需实际 APK 文件）是 Material You 动态主题背后的机制。注册流程：

```mermaid
sequenceDiagram
    participant Client as SystemUI / ThemeManager
    participant OMS as OverlayManagerService
    participant IMPL as OverlayManagerServiceImpl
    participant IM as IdmapManager
    participant D as idmap2d

    Client->>OMS: commit(OverlayManagerTransaction)
    Note over OMS: Transaction contains<br/>TYPE_REGISTER_FABRICATED

    OMS->>IMPL: registerFabricatedOverlay(internal)
    IMPL->>IMPL: Validate overlay name<br/>(alphanumeric, _, .)
    IMPL->>IM: createFabricatedOverlay(internal)
    IM->>D: IIdmap2.createFabricatedOverlay()
    D-->>IM: FabricatedOverlayInfo
    IM-->>IMPL: info (path, target, etc.)

    IMPL->>IMPL: Init overlay in settings<br/>(isFabricated=true)
    IMPL->>IMPL: updateState()
    IMPL-->>OMS: updated targets
    OMS->>OMS: updateTargetPackagesLocked()
    OMS->>OMS: Broadcast ACTION_OVERLAY_CHANGED
```

`FabricatedOverlayInternal` 包含覆盖定义 —— 资源类型、名称和值条目 —— idmap2d 将其序列化到磁盘。shell 包创建的虚构覆盖会在每次启动时被清除，作为安全措施：

```java
// frameworks/base/services/core/java/com/android/server/om/OverlayManagerService.java
// Wipe all shell overlays on boot, to recover from a potentially broken device
String shellPkgName = TextUtils.emptyIfNull(
        getContext().getString(android.R.string.config_systemShell));
mSettings.removeIf(overlayInfo -> overlayInfo.isFabricated
        && shellPkgName.equals(overlayInfo.packageName));
```

### 26.8.17 RRO 约束

Android 引入了 RRO 约束（由 `Flags.rroConstraints()` 特性标志控制），允许根据运行时条件有条件地启用覆盖。约束通过 `OverlayConstraint` 类传递，并在 idmap 创建期间由 idmap2d 评估：

```java
// frameworks/base/services/core/java/com/android/server/om/OverlayManagerServiceImpl.java
if (!Flags.rroConstraints() && hasConstraints) {
    throw new OperationFailedException("RRO constraints are not supported");
}
if (!enable && hasConstraints) {
    throw new OperationFailedException(
            "Constraints can only be set when enabling an overlay");
}
```

约束仅在启用覆盖时有效 —— 禁用总是移除所有约束。

### 26.8.18 覆盖设置持久化

`OverlayManagerSettings` 将覆盖状态存储为 `SettingsItem` 对象的有序列表。顺序很重要 —— 索引较低的项目具有较低的优先级：

```java
// frameworks/base/services/core/java/com/android/server/om/OverlayManagerSettings.java
/**
 * All overlay data for all users and target packages is stored in this list.
 * This keeps memory down, while increasing the cost of running queries or
 * mutating the data. This is ok, since changing of overlays is very rare
 * and has larger costs associated with it.
 *
 * The order of the items in the list is important, those with a lower
 * index having a lower priority.
 */
private final ArrayList<SettingsItem> mItems = new ArrayList<>();
```

这些设置使用 Android 的 `TypedXmlSerializer` 序列化到 `/data/system/overlays.xml`。`AtomicFile` 包装器确保了崩溃安全的写入。

### 26.8.19 批量 Idmap 事务

当 `Flags.mergeIdmapBinderTransactions()` 标志启用时，`OverlayManagerServiceImpl` 会收集所有需要 idmap 操作的包，并通过单个批量调用处理它们，而不是单独的 IPC 事务：

```java
// frameworks/base/services/core/java/com/android/server/om/OverlayManagerServiceImpl.java
if (Flags.mergeIdmapBinderTransactions()) {
    pkgs.add(pkg); // Collect packages
} else {
    // Individual processing (legacy path)
    updatePackageOverlays(pkg, newUserId, 0);
}

// After collection, batch process
if (Flags.mergeIdmapBinderTransactions()) {
    updateAllPackageOverlays(pkgs, newUserId, 0);
}
```

这种优化通过最小化到 idmap2d 的 Binder 事务数量，显著减少了拥有许多覆盖的设备上的启动时间。

### 26.8.20 OMS Shell 命令

`OverlayManagerShellCommand` 类提供了 `cmd overlay` 命令，用于从命令行调试和测试覆盖：

```bash
# List all overlays
$ adb shell cmd overlay list

# Enable an overlay
$ adb shell cmd overlay enable --user current com.example.overlay

# Disable an overlay
$ adb shell cmd overlay disable --user current com.example.overlay

# Set an overlay as the exclusive enabled overlay in its category
$ adb shell cmd overlay enable-exclusive --category com.example.overlay

# Dump overlay state
$ adb shell dumpsys overlay
```

---
## 26.9 应用休眠（App Hibernation）

应用休眠是 Android 处理未使用应用的机制。当用户安装应用后不再使用，这些应用会持续占用存储空间（缓存数据、OAT/dex 产物），并可能保留带来隐私风险的运行时权限。`AppHibernationService` 与 `PermissionController`、`PackageManagerService` 和 `ActivityManagerService` 协同工作，将闲置应用置于低资源状态，并回收其所持有的资源。

> **源代码根目录：**
> `frameworks/base/services/core/java/com/android/server/apphibernation/`

### 26.9.1 架构概览

```mermaid
graph TD
    PC["PermissionController<br/>(policy engine)"] -->|"setHibernatingForUser()"| AHS["AppHibernationService"]
    AHS -->|"forceStopPackage()"| AMS["ActivityManagerService"]
    AHS -->|"deleteApplicationCacheFiles()"| PMS["PackageManagerService"]
    AHS -->|"StorageStats queries"| SSM["StorageStatsManager"]
    AHS -->|"persist state"| Disk["HibernationStateDiskStore"]
    AHS -->|"StatsLog"| Stats["FrameworkStatsLog"]
    AHS -->|"internal API"| AHMI["AppHibernationManagerInternal"]
    AHMI --> PMS

    style AHS fill:#f9f,stroke:#333
    style PC fill:#bbf,stroke:#333
```

关键的架构决策是：`AppHibernationService` 管理休眠的**状态**，而**策略**（哪些应用应休眠）则位于 `PermissionController` 中，它在独立进程中运行。这种分离允许 Google 通过 Play 服务更新休眠策略，而无需修改框架。

### 26.9.2 两级休眠状态

休眠在两个级别上运行，由不同的数据类跟踪：

| 级别 | 类 | 作用域 | 优化措施 |
|-------|-------|-------|---------------|
| **用户级** | `UserLevelState` | 每（包名，用户） | 强制停止、删除缓存 |
| **全局级** | `GlobalLevelState` | 每包名（所有用户） | 删除 OAT 产物、APK 级优化 |

```java
// AppHibernationService.java, line 119-125
@GuardedBy("mLock")
private final SparseArray<Map<String, UserLevelState>> mUserStates = new SparseArray<>();
@GuardedBy("mLock")
private final Map<String, GlobalLevelState> mGlobalHibernationStates = new ArrayMap<>();
```

仅当某个包对**所有**用户都处于休眠状态时，它才会被全局休眠。全局休眠允许更激进的优化，例如删除预编译产物。

每个状态对象跟踪以下信息：

```java
// UserLevelState.java / GlobalLevelState.java
public String packageName;
public boolean hibernated;
public long savedByte;         // bytes reclaimed
public long lastUnhibernatedMs; // timestamp of last wake-up
```

### 26.9.3 休眠过程

当 `PermissionController` 确定某个应用应休眠时，它会调用 `setHibernatingForUser()`。随后该服务执行以下操作：

1. 通过 `ActivityManagerService.forceStopPackage()` **强制停止该包**，杀死所有进程并取消闹钟/作业。
2. 通过 `PackageManagerService.deleteApplicationCacheFilesAsUser()` **删除缓存文件**。
3. 从 `StorageStatsManager.queryStatsForPackage()` **记录节省的字节数**。
4. 通过 `HibernationStateDiskStore` **将状态持久化到磁盘**。
5. 通过 `FrameworkStatsLog.USER_LEVEL_HIBERNATION_STATE_CHANGED` **记录指标**。

```java
// AppHibernationService.java, line 455-484
private void hibernatePackageForUser(String packageName, int userId, UserLevelState state) {
    Trace.traceBegin(Trace.TRACE_TAG_SYSTEM_SERVER, "hibernatePackage");
    try {
        ApplicationInfo info = mIPackageManager.getApplicationInfo(
                packageName, PACKAGE_MATCH_FLAGS, userId);
        StorageStats stats = mStorageStatsManager.queryStatsForPackage(
                info.storageUuid, packageName, new UserHandle(userId));
        mIActivityManager.forceStopPackage(packageName, userId);
        mIPackageManager.deleteApplicationCacheFilesAsUser(packageName, userId,
                null /* observer */);
        synchronized (mLock) {
            state.savedByte = stats.getCacheBytes();
        }
    } catch (RemoteException e) { /* ... */ }
}
```

### 26.9.4 取消休眠与唤醒

当休眠的应用再次被使用（通过 `UsageEventsListener` 检测）时，服务将其恢复：

```java
// AppHibernationService.java, line 490-546
private void unhibernatePackageForUser(String packageName, int userId) {
    // Deliver LOCKED_BOOT_COMPLETED and BOOT_COMPLETE broadcasts
    // so the app can re-register alarms, jobs, etc.
    Intent lockedBcIntent = new Intent(Intent.ACTION_LOCKED_BOOT_COMPLETED)
            .setPackage(packageName);
    mIActivityManager.broadcastIntentWithFeature(/* ... */);

    Intent bcIntent = new Intent(Intent.ACTION_BOOT_COMPLETED)
            .setPackage(packageName);
    mIActivityManager.broadcastIntentWithFeature(/* ... */);
}
```

启动完成广播至关重要：它们允许应用重新注册在强制停止时丢失的 `AlarmManager` 闹钟、`JobScheduler` 作业、`WorkManager` 任务以及 Firebase Cloud Messaging 令牌。

```mermaid
sequenceDiagram
    participant User
    participant USS as UsageStatsService
    participant AHS as AppHibernationService
    participant AMS as ActivityManagerService
    participant PMS as PackageManagerService

    Note over User: User opens hibernated app
    USS->>AHS: UsageEventListener.onUsageEvent()
    AHS->>AHS: setHibernatingForUser(pkg, false)
    AHS->>AMS: broadcastIntent(LOCKED_BOOT_COMPLETED)
    AHS->>AMS: broadcastIntent(BOOT_COMPLETED)
    Note over AHS: App re-registers alarms/jobs
    AHS->>AHS: Persist updated state to disk
```

### 26.9.5 与权限自动撤销的集成

休眠与权限撤销之间的联系微妙但重要。`PermissionController` 处理两者：

1. **权限自动撤销（Permission auto-revoke）**：撤销未使用应用的运行时权限（Android 11 引入）。
2. **应用休眠（App Hibernation）**：将未使用应用置于休眠状态，回收存储空间（Android 12 引入）。

这些是独立的特性，但共享相同的策略信号：“此应用近期未被使用”。`PermissionController` 使用 `UsageStatsManager` 确定应用使用情况，然后同时调用权限撤销和休眠 API。

### 26.9.6 设备配置与功能开关

该服务由一个 `DeviceConfig` 标志控制：

```java
// AppHibernationConstants.java
static final String KEY_APP_HIBERNATION_ENABLED = "app_hibernation_enabled";

// AppHibernationService.java, line 188
sIsServiceEnabled = isDeviceConfigAppHibernationEnabled();
```

每个公共 API 方法在继续之前都会检查 `sIsServiceEnabled`，若禁用则返回空值或 false 值。这使得无需系统更新即可远程切换该功能。

### 26.9.7 持久化与启动顺序

休眠状态通过 `HibernationStateDiskStore` 持久化到磁盘，它使用协议缓冲区序列化（`GlobalLevelHibernationProto`、`UserLevelHibernationProto`）。状态在 `PHASE_BOOT_COMPLETED` 阶段于后台执行器上加载：

```java
// AppHibernationService.java, line 177-186
@Override
public void onBootPhase(int phase) {
    if (phase == PHASE_BOOT_COMPLETED) {
        mBackgroundExecutor.execute(() -> {
            List<GlobalLevelState> states =
                    mGlobalLevelHibernationDiskStore.readHibernationStates();
            synchronized (mLock) {
                initializeGlobalHibernationStates(states);
            }
        });
    }
}
```

用户级状态在用户解锁时按需加载，使用存储在 `mUserDiskStores`（`SparseArray`）中的每个用户的 `HibernationStateDiskStore` 实例。

### 26.9.8 包生命周期事件

该服务注册了一个广播接收器，用于监听 `ACTION_PACKAGE_ADDED` 和 `ACTION_PACKAGE_REMOVED`，以保持其状态映射同步：

- **包添加**：创建新的 `UserLevelState` 和 `GlobalLevelState` 条目，`hibernated = false`。
- **包删除**：从用户级和全局级映射中清理状态。
- **包替换**：`EXTRA_REPLACING` 标志用于区分更新与新安装；更新保持现有休眠状态。

### 26.9.9 调试应用休眠

```bash
# Check if a package is hibernated
adb shell cmd app_hibernation is-hibernating <package> --user 0

# Manually hibernate a package
adb shell cmd app_hibernation set-hibernating <package> --user 0 true

# Get hibernation stats (saved bytes)
adb shell cmd app_hibernation get-hibernation-stats --user 0

# Check DeviceConfig flag
adb shell device_config get app_hibernation app_hibernation_enabled
```

---
## 26.10 Web 应用安装器（Android 17）

Android 17 新增了一条第一方路径，用于将渐进式 Web 应用（Progressive Web App，PWA）转化为真正安装的 Android 包。此前，想要「添加到主屏幕」的浏览器要么通过 Play 服务创建一个轻量级的 WebAPK，要么放置一个仅重新启动浏览器的快捷方式。Android 17 将该能力迁移到了平台中：一个新的可更新 APEX `com.android.webapp` 获取网站的 Web 清单（web manifest），在设备上生成一个签名的 APK，并通过与第 26.4 节描述的相同的 `PackageInstaller` 管道进行安装。整个模块位于 `frameworks/base` 之外，在 `packages/modules/WebApp` 目录下，但其公开接口是 `android.content.pm.webapp` API，因此它本质上是一个 PackageManager 的客户端，也是安装路径的新兄弟模块。

该功能由 `enable_web_app_service_v2` aconfig 标志（`packages/modules/WebApp/flags/flags.aconfig`）控制，该标志位于 `lse_desktop_experience` 名称空间中——与大屏幕桌面窗口功能使用的名称空间相同——因为主要使用者是安装独立 Web 应用的桌面级浏览器。APEX 本身仅在设置了 `RELEASE_WEBAPP_MODULE` 构建标志（`packages/modules/WebApp/apex/Android.bp`）时才被编译进去，即使在包含该 APEX 的构建中，直到 `Settings.Global` 值 `enable_webapp_minter` 设置为 `1` 之前，运行时路径都是空操作。

### 26.10.1 模块布局与 APEX 边界

Web 应用模块是一个自包含的主线模块，包含四个部分：一个暴露 SDK API 的框架库、一个 AIDL 契约、一个执行实际工作的特权系统应用，以及一个将所有内容打包在一起的 APEX。

```mermaid
graph TB
    subgraph "Caller (e.g. a browser app)"
        WAM["WebAppManager<br/>(android.content.pm.webapp)"]
    end

    subgraph "com.android.webapp APEX"
        SVC["WebAppService<br/>(LifecycleService)"]
        INST["WebAppInstaller"]
        MINT["ApkMinter + ApkKeyStore"]
        TMPL["webapp-template.zip<br/>+ bundled aapt2"]
    end

    subgraph "Platform"
        PI["PackageInstaller<br/>(Section 26.4)"]
        PMS["PackageManagerService"]
    end

    WAM -->|"bindService + AIDL"| SVC
    SVC --> INST
    INST --> MINT
    MINT --> TMPL
    INST -->|"createSession / commit"| PI
    PI --> PMS
```

各个部分对应到具体的源代码如下：

- **框架 API**（`packages/modules/WebApp/framework/java/android/content/pm/webapp/`）：`WebAppManager`、`WebAppInstallRequest` 和 `WebAppQueryRequest`。这些是应用链接的类。它们作为 `@SystemApi` 导出，对模块库可用，并通过 `@FlaggedApi(Flags.FLAG_ENABLE_WEB_APP_SERVICE_V2)` 控制。
- **AIDL 契约**（`packages/modules/WebApp/framework/aidl/com/android/webapp/`）：`IWebAppService` 以及结果回调 `IWebAppInstallCallback` 和 `IWebAppQueryCallback`。每个方法都带有 `@PermissionManuallyEnforced` 注解——服务自行检查调用资格，而不是依赖于清单权限。
- **系统服务**（`packages/modules/WebApp/service/java/com/android/webapp/service/`）：`WebAppService`（绑定的入口点）和 `WebAppInstaller`（安装状态机），使用 Kotlin 编写。
- **APEX**（`packages/modules/WebApp/apex/`）：打包了 `WebAppService` 特权应用、一份 `aapt2` 二进制文件、APK 模板以及用于 `framework-webapp` 库的引导类路径片段。

### 26.10.2 注册系统服务

`WebAppManager` 本身不是一个 Binder 服务。它是一个薄上下文包装器，注册在平台的 `SystemServiceRegistry` 中。注册过程由 `WebAppFrameworkInitializer.registerServiceWrappers()`（`packages/modules/WebApp/framework/java/android/content/pm/webapp/WebAppFrameworkInitializer.java`）执行，`frameworks/base` 从其静态初始化器（`frameworks/base/core/java/android/app/SystemServiceRegistry.java`）中调用它：

```java
// In SystemServiceRegistry's static block:
WebAppFrameworkInitializer.registerServiceWrappers();
```

服务名称是新的常量 `Context.WEB_APP_SERVICE`（`frameworks/base/core/java/android/content/Context.java`），其值为字符串 `"web_app"`：

```java
@FlaggedApi(com.android.webapp.flags.Flags.FLAG_ENABLE_WEB_APP_SERVICE_V2)
public static final String WEB_APP_SERVICE = "web_app";
```

因此调用者可以像获取任何其他系统服务一样获取该管理器：

```java
WebAppManager webAppManager = context.getSystemService(WebAppManager.class);
```

由于实现是打包在 APEX 中而不是系统服务器中，因此 `WebAppManager` 并不持有一个长期存活服务的 Binder。相反，它按需发现并绑定到特权的 `WebAppService` 应用，这样安装器进程仅在安装实际进行时才占用内存。

### 26.10.3 发现并绑定 WebAppService

有趣的设计选择在于 `WebAppManager` 如何找到该服务。它不使用硬编码的组件，而是解析一个 `Intent`，其动作为 AIDL 接口名称，并只保留唯一匹配的**系统**应用（`packages/modules/WebApp/framework/java/android/content/pm/webapp/WebAppManager.java`）：

```java
Intent intent = new Intent(IWebAppService.class.getName());
List<ResolveInfo> services =
        mContext.getPackageManager()
                .queryIntentServices(intent, PackageManager.MATCH_SYSTEM_ONLY);
// ... pick the one ResolveInfo whose applicationInfo has FLAG_SYSTEM
```

如果不止一个系统应用声明了该动作，管理器会记录 `Log.wtf`，因为契约假定只有一个提供者。在绑定进行中时，请求会被排队：`WebAppManager` 维护一个待处理 `Runnable` 列表，在 `onServiceConnected` 时执行它们，并在单个线程的执行器上运行阻塞的 AIDL 调用，从而不会阻塞调用者的线程。它跟踪活动请求计数，并在计数归零后解除绑定服务，因此安装器 APEX 进程会在最后一次安装或查询完成后立即被终止。

下图展示了跨进程边界的完整异步安装往返过程。

```mermaid
sequenceDiagram
    participant App as Browser App
    participant WAM as WebAppManager
    participant SVC as WebAppService
    participant INST as WebAppInstaller
    participant PI as PackageInstaller

    App->>WAM: install(request, executor, callback)
    WAM->>WAM: queryIntentServices(MATCH_SYSTEM_ONLY)
    WAM->>SVC: bindService(BIND_AUTO_CREATE)
    SVC-->>WAM: onServiceConnected (IWebAppService)
    WAM->>SVC: install(title, manifestUrl, callback)
    SVC->>SVC: verify caller is browser-eligible
    SVC->>INST: enqueueRequest(InstallRequest)
    INST->>INST: fetch + parse web manifest
    INST->>INST: download icons, mint + sign APK
    INST->>PI: createSession / write / commit
    PI-->>INST: STATUS_SUCCESS
    INST-->>App: onInstallResult(RESULT_SUCCESS, pkg)
    WAM->>SVC: unbindService (active requests == 0)
```

### 26.10.4 安装请求与结果契约

`WebAppManager` 暴露了两个异步操作，每个操作都接受一个 `Executor` 和一个函数式回调，以便在 Binder 线程之外交付结果：

- `install(WebAppInstallRequest, Executor, ObjIntConsumer<String>)`——`ObjIntConsumer` 接收已安装的包名（或 `null`）和一个结果码。
- `query(WebAppQueryRequest, Executor, IntConsumer)`——`IntConsumer` 接收一个查询结果码。

`WebAppInstallRequest`（`packages/modules/WebApp/framework/java/android/content/pm/webapp/WebAppInstallRequest.java`）通过一个 `Builder` 构建，该构建器仅接受显示标题和 PWA 清单 URL——安装器从获取的清单中推导出其他所有内容（名称、图标、颜色、启动 URL）。其结果码精确说明了安装失败的原因：

| 结果码 | 含义 |
|--------|------|
| `RESULT_SUCCESS` | 安装完成；返回包名 |
| `RESULT_NETWORK_ERROR` | 清单或图标下载失败或超时 |
| `RESULT_INTERNAL_ERROR` | 铸造、包管理器或意外失败 |
| `RESULT_PERMISSION_DENIED` | 调用者不具备浏览器角色资格 |
| `RESULT_DUPLICATED_REQUEST` | 队列中已存在相同的请求 |
| `RESULT_INVALID_ARGUMENTS` | 清单 URL 无效或没有可用图标 |
| `RESULT_CANCELLED_BY_USER` | 用户拒绝确认对话框 |
| `RESULT_SECURITY_ERROR` | `PackageInstaller` 阻止了安装 |
| `RESULT_UNAVAILABLE` | 铸造器已禁用（`enable_webapp_minter` 为 0） |

`WebAppQueryRequest`（`packages/modules/WebApp/framework/java/android/content/pm/webapp/WebAppQueryRequest.java`）让调用者询问某个包是否由 Web 应用服务安装。答案有意保护隐私：不持有 `QUERY_ALL_PACKAGES` 的应用只能了解它自己安装的包，否则将收到 `RESULT_PERMISSION_DENIED`，而不是会泄露无关包存在性的 true/false。

### 26.10.5 调用者资格：浏览器角色

Web 应用安装并不是面向任意应用的公开能力。`WebAppService.install()` 的实现（`packages/modules/WebApp/service/java/com/android/webapp/service/WebAppService.kt`）在开始任何工作之前会强制检查调用者是否为合法的浏览器。它清除调用身份，将调用 UID 映射到单个包，然后检查该包是否能处理一个可浏览的 `http:` 视图 Intent：

```kotlin
val intent = Intent(Intent.ACTION_VIEW).apply {
    addCategory(Intent.CATEGORY_BROWSABLE)
    setData("http:".toUri())
}
val resolveInfo = pm.queryIntentActivities(intent, /* MATCH_ALL */ ...)
if (resolveInfo.none { it.activityInfo.packageName == callingPackage }) {
    callback.onInstallResult(WebAppInstallRequest.RESULT_PERMISSION_DENIED, null)
    return
}
```

换句话说，资格与 `RoleManager.ROLE_BROWSER` 概念相关联：只有注册为浏览器的应用才能铸造 Web 应用。该服务在其自身（特权）身份下运行这些 `PackageManager` 和角色查询，通过将它们包装在 `clearCallingIdentity()` / `restoreCallingIdentity()` 中，因此恶意调用者无法借助系统应用的可见性进行欺骗。

### 26.10.6 在设备上铸造并签名 APK

一旦请求被接受，它被交给 `WebAppInstaller`（`packages/modules/WebApp/service/java/com/android/webapp/service/WebAppInstaller.kt`），该组件一次处理一个有限队列中的请求，并在队列清空时关闭服务。对于每个请求，它执行以下操作：

1. **通过 HTTP 获取并解析 Web 清单**，将其转换为 `PwaManifest` 模型，提取出名称、启动 URL、显示模式、主题/背景颜色、方向和图标列表。
2. **将图标下载**到服务缓存下按包划分的工作目录中，将其分类到密度桶（`mdpi` 到 `xxxhdpi`）中，并处理 `maskable` 和 `monochrome` 图标用途以用于自适应和通知图标。
3. **显示一个确认对话框**（`InstallConfirmActivity`），并在 Kotlin 协程 continuation 上挂起，直到用户批准或取消。
4. **通过 `ApkMinter`**（`packages/modules/WebApp/service/java/com/android/webapp/service/minter/ApkMinter.kt`）**铸造一个签名的 APK**。
5. **通过 `PackageInstaller` 安装它**。

铸造步骤使此模块与众不同：它在运行时构建一个真正的 APK。`ApkMinter` 解压 APEX 内部提供的模板 ZIP，使用清单中的值渲染 `AndroidManifest.xml.mustache` 和 `colors.xml.mustache` 模板，然后调用 APEX 打包的 `aapt2` 二进制文件来编译和链接资源。两条路径都固定在 APEX 镜像内部：

```kotlin
private const val TEMPLATE_FILE = "/apex/com.android.webapp/res/webapp-template.zip"
private const val AAPT2_EXEC = "/apex/com.android.webapp/bin/aapt2"
```

包名是确定性的但难以预测：`generatePackageName()` 获取调用包名与清单 URL 拼接后的 SHA-256 哈希，并加上前缀 `com.android.webapp`，因此同一个浏览器安装的同一个网站始终映射到同一个包。签名由 `ApkKeyStore`（`packages/modules/WebApp/service/java/com/android/webapp/service/minter/ApkKeyStore.kt`）完成，它在首次使用时于 `AndroidKeyStore` 中生成一个硬件支持的 RSA 密钥，并使用 v2 和 v3 签名方案对 APK 进行签名（v1 和 v4 被禁用）。由于设备上的每个 Web 应用都由同一个服务所拥有的密钥签名，因此服务之后可以通过比较签名证书来识别「自己安装的应用」——这正是 `WebAppQueryRequest` 的答复方式。

### 26.10.7 所需的特权权限

`WebAppService` 作为特权应用 `com.android.webapp.service` 运行，并通过其 APEX 允许列表（`packages/modules/WebApp/apex/permissions/com.android.webapp.service.xml`）被授予恰好三个特权权限：

| 权限 | 为何需要 |
|------|----------|
| `INSTALL_PACKAGES` | 静默安装铸造的 APK，无需系统安装对话框 |
| `START_ACTIVITIES_FROM_BACKGROUND` | 从后台服务启动确认对话框 |
| `SUBSTITUTE_NOTIFICATION_APP_NAME` | 以调用浏览器的名称（而非安装器的名称）显示安装进度通知 |

实际安装使用一个普通的 `PackageInstaller` 会话，通过 `SessionParams(MODE_FULL_INSTALL)` 构建，并将发起 UID 归因给调用浏览器，以便正确记录安装来源。持有 `INSTALL_PACKAGES` 使得提交能够在不再次提示用户的情况下进行，因为用户已经通过模块自己的确认对话框批准了。这与第 26.4.8 节所介绍的提交机制相同——Web 应用服务只是它的一个特权客户端，而不是 PMS 内部的新安装路径。

### 26.10.8 在包管理器中的定位

理解 Web 应用安装器的价值恰恰在于它**没有**修改 PMS。它展示了主线模块如何在现有、稳定的 `PackageInstaller` API 之上完全叠加一个新的安装体验：

- 它是一个 APEX，因此可以独立于平台进行更新。
- 它重用了 PMS 中已构建的安装管道、签名方案和来源归属，而不是向系统服务器添加特权安装代码。
- 其公开 API 位于 `android.content.pm.webapp` 下，表明平台现在将「已安装的 Web 应用」视为一种一等公民的包类型。

从 PMS 的角度来看，结果是一个普通的第三方 APK，它恰好是在设备上生成并由系统组件签名的。PMS 对其做的所有操作——扫描、权限授予、Intent 解析、可见性过滤——与任何其他已安装的应用完全相同。
## 26.11 动手实践（Try It）——实操练习

本节提供使用常见的 Android 开发工具探索 PMS 功能的实操练习。

### 26.11.1 查看 APK

**练习 1：检查 APK 结构**

使用 `aapt2` 从已安装的系统 APK 导出信息：

```bash
# List files in an APK
$ unzip -l /system/app/Calculator/Calculator.apk

# Dump the AndroidManifest.xml
$ aapt2 dump xmltree /system/app/Calculator/Calculator.apk --file AndroidManifest.xml

# Dump all badging information (package name, version, permissions)
$ aapt2 dump badging /system/app/Calculator/Calculator.apk

# Dump the resource table
$ aapt2 dump resources /system/app/Calculator/Calculator.apk | head -50
```

**练习 2：检查 APK 签名**

```bash
# Check which signature schemes are present
$ apksigner verify --verbose --print-certs /data/app/~~*/com.example.app*/base.apk

# Check v1 (JAR) signature
$ apksigner verify -v1-scheme-only /path/to/app.apk

# Check v2 signature
$ apksigner verify -v2-scheme-only /path/to/app.apk

# Check v3 signature
$ apksigner verify -v3-scheme-only /path/to/app.apk
```

### 26.11.2 查询包信息

**练习 3：使用 pm shell 命令**

```bash
# List all installed packages
$ adb shell pm list packages

# List only system packages
$ adb shell pm list packages -s

# List third-party packages
$ adb shell pm list packages -3

# Get detailed package info
$ adb shell pm dump com.android.settings | head -100

# Get the path of an installed APK
$ adb shell pm path com.android.settings

# List all permissions
$ adb shell pm list permissions -g -d
```

**练习 4：检查包设置**

```bash
# View the packages.xml database (requires root)
$ adb shell cat /data/system/packages.xml | head -200

# View per-user package restrictions
$ adb shell cat /data/system/users/0/package-restrictions.xml

# View runtime permissions (requires root)
$ adb shell cat /data/misc_de/0/apexdata/com.android.permission/runtime-permissions.xml
```

### 26.11.3 安装和管理包

**练习 5：安装工作流**

```bash
# Standard install
$ adb install app.apk

# Install with replacement (update)
$ adb install -r app.apk

# Install as test-only
$ adb install -t test-app.apk

# Install on specific user
$ adb install --user 0 app.apk

# Install a split APK
$ adb install-multiple base.apk split_config.arm64_v8a.apk split_config.en.apk

# Install using streaming (incremental)
$ adb install --streaming app.apk

# Stage a session manually
$ adb shell pm install-create
# Returns: Success: created install session [1234]
$ adb shell pm install-write 1234 base.apk /path/to/base.apk
$ adb shell pm install-commit 1234
```

**练习 6：卸载工作流**

```bash
# Uninstall for current user (keeps data for other users)
$ adb shell pm uninstall com.example.app

# Uninstall keeping data
$ adb shell pm uninstall -k com.example.app

# Uninstall for all users
$ adb shell pm uninstall --user all com.example.app

# Clear app data without uninstalling
$ adb shell pm clear com.example.app
```

### 26.11.4 权限操作

**练习 7：权限操作**

```bash
# List permissions requested by an app
$ adb shell pm dump com.example.app | grep "permission"

# Grant a runtime permission
$ adb shell pm grant com.example.app android.permission.CAMERA

# Revoke a runtime permission
$ adb shell pm revoke com.example.app android.permission.CAMERA

# Check if a permission is granted
$ adb shell dumpsys package com.example.app | grep "CAMERA"

# List all dangerous permissions
$ adb shell pm list permissions -d -g

# Reset all runtime permissions for an app
$ adb shell pm reset-permissions com.example.app
```

### 26.11.5 操作 Intent 解析检查

**练习 8：查询 Intent 解析**

```bash
# Resolve an implicit intent
$ adb shell pm resolve-activity --brief "android.intent.action.VIEW" \
    -d "https://www.example.com"

# Query all activities matching an intent
$ adb shell pm query-activities --brief "android.intent.action.SEND" \
    -t "text/plain"

# List preferred activities (defaults)
$ adb shell dumpsys package preferred-activities

# Set a default app for a MIME type
$ adb shell pm set-home-activity com.example.launcher/.LauncherActivity

# Clear defaults for a package
$ adb shell pm clear-default-browser-status
```

### 26.11.6 操作叠加层

**练习 9：叠加层管理**

```bash
# List all registered overlays
$ adb shell cmd overlay list

# Enable an overlay
$ adb shell cmd overlay enable com.example.overlay

# Disable an overlay
$ adb shell cmd overlay disable com.example.overlay

# Set overlay priority
$ adb shell cmd overlay set-priority com.example.overlay \
    --highest com.android.systemui

# Show overlay info
$ adb shell cmd overlay dump
```

**练习 10：创建简单的叠加层**

创建一个最小的叠加层 APK，用于更改系统 UI 强调色：

```xml
<!-- AndroidManifest.xml -->
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.theme.overlay">
    <overlay
        android:targetPackage="android"
        android:category="android.theme.customization.accent_color"
        android:isStatic="false" />
</manifest>
```

```xml
<!-- res/values/colors.xml -->
<resources>
    <color name="accent_device_default_light">#FF6200EE</color>
    <color name="accent_device_default_dark">#FFBB86FC</color>
</resources>
```

构建并安装：

```bash
# Build the overlay APK
$ aapt2 compile -o compiled/ res/values/colors.xml
$ aapt2 link -o overlay.apk --manifest AndroidManifest.xml \
    -I /path/to/android.jar compiled/values_colors.arsc.flat

# Sign the APK
$ apksigner sign --ks debug.keystore overlay.apk

# Install and enable
$ adb install overlay.apk
$ adb shell cmd overlay enable com.example.theme.overlay
```

### 26.11.7 Dumpsys 探索

**练习 11：全面的 PMS 转储**

```bash
# Full PMS dump (very large)
$ adb shell dumpsys package > pms-dump.txt

# Dump a specific package
$ adb shell dumpsys package com.android.settings

# Dump only features
$ adb shell dumpsys package features

# Dump shared libraries
$ adb shell dumpsys package libraries

# Dump package verifiers
$ adb shell dumpsys package verifiers

# Dump preferred activities
$ adb shell dumpsys package preferred

# Dump overlay information
$ adb shell dumpsys overlay
```

### 26.11.8 拆分 APK 练习

**练习 13：创建并安装拆分 APK**

```bash
# Step 1: Create a base APK and a feature split using bundletool
$ bundletool build-apks --bundle=my-app.aab --output=my-app.apks \
    --connected-device

# Step 2: Install all splits
$ bundletool install-apks --apks=my-app.apks

# Step 3: Or install manually with adb
$ adb install-multiple base.apk \
    split_config.arm64_v8a.apk \
    split_config.en.apk \
    split_config.xxhdpi.apk

# Step 4: Inspect the installed splits
$ adb shell pm path com.example.app
# Output shows all installed split paths:
#   package:/data/app/~~.../com.example.app-.../base.apk
#   package:/data/app/~~.../com.example.app-.../split_config.arm64_v8a.apk
#   package:/data/app/~~.../com.example.app-.../split_config.en.apk

# Step 5: List split names
$ adb shell dumpsys package com.example.app | grep -A 20 "splits="
```

**练习 14：动态安装功能拆分**

```bash
# Create a session in inherit mode
$ adb shell pm install-create --inherit -p com.example.app
# Returns: Success: created install session [1234]

# Write the new feature split
$ adb push split_feature_camera.apk /data/local/tmp/
$ adb shell pm install-write 1234 split_feature_camera \
    /data/local/tmp/split_feature_camera.apk

# Commit the session
$ adb shell pm install-commit 1234

# Verify the new split is installed
$ adb shell pm path com.example.app
```

### 26.11.9 包数据库探索

**练习 15：深入分析 packages.xml**

```bash
# Pull the packages database (requires root)
$ adb root
$ adb pull /data/system/packages.xml

# Examine a specific package entry
# The XML structure looks like:
# <package name="com.example.app"
#          codePath="/data/app/~~.../com.example.app-.../"
#          nativeLibraryPath="/data/app/.../lib/arm64"
#          publicFlags="805306372"
#          privateFlags="0"
#          ft="..."  (first install time)
#          it="..."  (install time)
#          ut="..."  (update time)
#          version="100"
#          userId="10123">
#     <sigs count="1" schemeVersion="3">
#         <cert index="0" key="..." />
#     </sigs>
#     <perms>
#         <item name="android.permission.INTERNET" granted="true" flags="0" />
#     </perms>
# </package>
```

**练习 16：实时监控包操作**

```bash
# Watch for package events using logcat
$ adb logcat -s PackageManager:I PackageInstaller:I

# In another terminal, install an app and watch the log output:
# You'll see messages like:
#   PackageManager: Scanning package com.example.app
#   PackageManager: Package com.example.app codePath changed
#   PackageInstaller: Session 1234 sealed

# Watch for permission changes
$ adb logcat -s PermissionManagerService:D

# Watch for intent resolution
$ adb logcat -s PackageManager:V -e "resolve|intent"
```

### 26.11.10 性能分析

**练习 17：测量启动扫描时间**

```bash
# After a reboot, check the boot log for scanning times
$ adb logcat -d | grep -E "Finished scanning|BOOT_PROGRESS"

# Look for entries like:
#   Finished scanning system apps. Time: 3456 ms, packageCount: 247
#   Finished scanning non-system apps. Time: 1234 ms, packageCount: 87

# Use dumpsys to get snapshot statistics
$ adb shell dumpsys package snapshot

# Check how long specific operations take
$ adb shell dumpsys package checkin
```

**练习 18：分析 Intent 解析**

```bash
# Enable verbose intent matching logging
$ adb shell setprop log.tag.PackageManager VERBOSE

# Now resolve an intent and watch the detailed matching log
$ adb shell am start -a android.intent.action.VIEW \
    -d "https://www.example.com"

# Check logcat for resolution details
$ adb logcat -s PackageManager:V | grep -i "intent\|resolve\|match"

# Reset logging
$ adb shell setprop log.tag.PackageManager INFO
```

### 26.11.11 进阶：追踪 PMS 行为

**练习 12：系统跟踪分析**

```bash
# Capture a system trace during installation
$ adb shell atrace --async_start -c -b 16384 pm
$ adb install large-app.apk
$ adb shell atrace --async_stop -z -c -b 16384 pm > trace.ctrace

# View the trace in Perfetto UI
# Upload trace.ctrace to https://ui.perfetto.dev/
```

PMS 跟踪使用 `TRACE_TAG_PACKAGE_MANAGER` 标签：

```java
import static android.os.Trace.TRACE_TAG_PACKAGE_MANAGER;
```

需要关注的关键跟踪段：

- `scanApexPackages` —— APEX 包扫描时间
- `scanSystemDirs` —— 系统分区扫描时间
- `resolveIntent` —— Intent 解析时间
- `queryIntentActivities` —— Activity 查询时间
- `installPackage` —— 完整安装时间

### 26.11.12 进阶：构建和测试 PMS 变更

**练习 19：构建 PMS 模块**

```bash
# Navigate to the AOSP source tree
$ cd $AOSP_ROOT

# Build only the services.core module (contains PMS)
$ m services.core

# Or build the specific PMS-related test targets
$ m FrameworksServicesTests

# Run the PMS unit tests
$ atest FrameworksServicesTests:com.android.server.pm

# Run a specific test class
$ atest FrameworksServicesTests:com.android.server.pm.PackageManagerServiceTest

# Run CTS package manager tests
$ atest CtsPackageInstallTestCases
$ atest CtsAppSecurityHostTestCases
```

**练习 20：使用断点调试 PMS**

```bash
# Attach a debugger to system_server
$ adb forward tcp:8700 jdwp:$(adb shell pidof system_server)

# In Android Studio, create a "Remote JVM Debug" configuration
# pointing to localhost:8700

# Set breakpoints in:
# - PackageManagerService.snapshotComputer()
# - InstallPackageHelper.processInstallRequests()
# - ResolveIntentHelper.resolveIntentInternal()
# - PermissionManagerService.checkPermission()

# Trigger the breakpoint by installing an app or launching an activity
```

### 26.11.13 进阶：叠加层开发工作流

**练习 21：完整的叠加层开发周期**

```bash
# Step 1: Identify target resources
$ adb shell cmd overlay dump com.android.systemui
# Lists all overlayable resources in SystemUI

# Step 2: Create overlay project structure
$ mkdir -p my-overlay/res/values
$ mkdir -p my-overlay/res/drawable

# Step 3: Create the overlay manifest
# (See Exercise 10 for manifest content)

# Step 4: Override specific resources
# In my-overlay/res/values/strings.xml:
# <resources>
#     <string name="quick_settings_wifi_label">WiFi Override</string>
# </resources>

# Step 5: Build with aapt2
$ aapt2 compile -o compiled/ my-overlay/res/values/strings.xml
$ aapt2 link -o my-overlay.apk \
    --manifest my-overlay/AndroidManifest.xml \
    -I $ANDROID_HOME/platforms/android-34/android.jar \
    compiled/*.flat

# Step 6: Sign and install
$ apksigner sign --ks debug.keystore my-overlay.apk
$ adb install my-overlay.apk

# Step 7: Enable and verify
$ adb shell cmd overlay enable --user current com.example.my.overlay
$ adb shell cmd overlay list | grep com.example.my.overlay
# Should show [x] com.example.my.overlay (enabled)

# Step 8: Disable and remove
$ adb shell cmd overlay disable --user current com.example.my.overlay
$ adb uninstall com.example.my.overlay
```

### 26.11.14 常见 PMS 问题排查

**练习 22：诊断安装失败**

```bash
# Get detailed error information
$ adb install -r problematic.apk 2>&1
# Common errors and their meanings:

# INSTALL_FAILED_ALREADY_EXISTS
#   Another package with the same name exists
#   Fix: Use -r flag or uninstall first

# INSTALL_FAILED_UPDATE_INCOMPATIBLE
#   Signatures don't match the existing install
#   Fix: Uninstall existing, then install new

# INSTALL_FAILED_DEPRECATED_SDK_VERSION
#   targetSdkVersion is too low
#   Fix: Update targetSdkVersion to >= MIN_INSTALLABLE_TARGET_SDK

# INSTALL_FAILED_DUPLICATE_PERMISSION
#   A permission is already defined by another package
#   Fix: Use unique permission names

# INSTALL_PARSE_FAILED_NO_CERTIFICATES
#   APK is not signed
#   Fix: Sign with apksigner

# Check the system log for detailed failure reason
$ adb logcat -s PackageManager:E InstallPackageHelper:E
```

**练习 23：调试权限问题**

```bash
# Check why a permission is denied
$ adb shell dumpsys package com.example.app | grep -A 5 "requested permissions"
$ adb shell dumpsys package com.example.app | grep -A 5 "install permissions"
$ adb shell dumpsys package com.example.app | grep -A 5 "runtime permissions"

# Check if the permission is a runtime permission that needs granting
$ adb shell pm list permissions -g | grep PERMISSION_NAME

# Check AppOps override state
$ adb shell appops get com.example.app

# Reset all permissions for debugging
$ adb shell pm reset-permissions -p com.example.app

# Check the permission controller UI
$ adb shell am start -a android.intent.action.MANAGE_APP_PERMISSIONS \
    -d "package:com.example.app"
```

---
## 摘要

`PackageManagerService` 是 Android 应用生态系统的核心。以下主架构图展示了所有子系统如何相互关联：

```mermaid
graph TB
    subgraph "External Clients"
        APPS["Applications<br/>(PackageManager API)"]
        ADB["adb / Shell"]
        STORE["App Stores<br/>(PackageInstaller API)"]
    end

    subgraph "PackageManagerService Core"
        PMS["PackageManagerService"]
        COMPUTER["Computer<br/>(Snapshot)"]
        SETTINGS["Settings<br/>(packages.xml)"]
    end

    subgraph "Helper Classes"
        INSTALL["InstallPackageHelper"]
        INIT["InitAppsHelper"]
        RESOLVE["ResolveIntentHelper"]
        DELETE["DeletePackageHelper"]
        DEX["DexOptHelper"]
        BROADCAST["BroadcastHelper"]
        SCAN["ScanPackageUtils"]
    end

    subgraph "Related Services"
        PERM["PermissionManagerService"]
        OMS["OverlayManagerService"]
        INSTALLER["PackageInstallerService"]
        ART["ART Service"]
        STAGING["StagingManager"]
    end

    subgraph "Storage"
        SYSTEM_PART["/system/app<br/>/system/priv-app"]
        DATA_PART["/data/app"]
        PKG_XML["/data/system/<br/>packages.xml"]
        PERM_XML["runtime-<br/>permissions.xml"]
        OVERLAY_XML["/data/system/<br/>overlays.xml"]
    end

    APPS --> PMS
    ADB --> PMS
    STORE --> INSTALLER

    PMS --> COMPUTER
    PMS --> SETTINGS
    PMS --> INSTALL
    PMS --> INIT
    PMS --> RESOLVE
    PMS --> DELETE
    PMS --> DEX
    PMS --> BROADCAST

    INSTALL --> SCAN
    INSTALLER --> PMS
    PMS --> PERM
    PMS --> OMS
    DEX --> ART
    INSTALLER --> STAGING

    SETTINGS --> PKG_XML
    PERM --> PERM_XML
    OMS --> OVERLAY_XML
    INIT --> SYSTEM_PART
    INSTALL --> DATA_PART
```

本章涵盖了其关键子系统：

- **APK 结构（APK Structure）**（第 26.1 节）：Android 包的内部布局，包括清单、DEX 文件、资源、原生库，以及 APK 签名从 v1 JAR 签名到 v4 增量签名的演进。

- **PMS 架构（PMS Architecture）**（第 26.2 节）：支持无锁读取的 `Computer` 快照模式、三锁层级、辅助类分解，以及包括 `PackageSetting` 和 `Settings` 在内的核心数据结构。

- **包扫描（Package Scanning）**（第 26.3 节）：启动时的扫描过程，通过并行解析和缓存来发现系统分区、APEX 模块和用户安装的应用中的包。

- **安装流水线（Installation Pipeline）**（第 26.4 节）：从暂存、验证、安装、dex 优化到最终提交的五阶段安装流程，包含增量安装支持。

- **权限模型（Permission Model）**（第 26.5 节）：分层权限系统，涵盖普通、危险、签名、特权和应用操作权限，以及运行时授予/撤销、一次性权限和自动撤销。

- **Intent 解析（Intent Resolution）**（第 26.6 节）：将隐式 Intent 匹配到组件的算法，包括优先级、首选 Activity、App Links、跨配置文件解析和包可见性过滤的作用。

- **拆分 APK（Split APKs）**（第 26.7 节）：包含基准、配置和功能拆分的拆分 APK 架构，以及 `SplitDependencyLoader` 树遍历算法和动态交付。

- **叠加系统（Overlay System）**（第 26.8 节）：由 `OverlayManagerService` 管理的运行时资源叠加系统，包括 idmap 文件、叠加状态、虚构叠加和叠加配置。

- **Web 应用安装器（Web App Installer）**（第 26.10 节）：Android 17 的 `com.android.webapp` APEX，它在设备上从 PWA 清单生成并安装一个签名的 APK，通过新增的 `android.content.pm.webapp.WebAppManager` 系统服务暴露，并构建在现有的 `PackageInstaller` 流水线之上。

### 设计理念与演进

PMS 在 Android 各版本中经历了显著演进。理解这种演进有助于解释代码库为何呈现当前的面貌：

**Android 1.0-4.x（Pre-Lollipop）：** PMS 是一个单一的巨型 Java 文件，超过 10,000 行。所有的扫描、安装、权限和解析逻辑都集中在一个类中。

**Android 5.0（Lollipop）：** ART 的引入取代了 Dalvik，改变了 dexopt 流水线。PMS 开始了漫长的分解过程。

**Android 6.0（Marshmallow）：** 运行时权限从根本上改变了权限模型。`PermissionManagerService` 被提取出来。

**Android 8.0（Oreo）：** 包解析器被重写。即时应用增加了新的解析路径。

**Android 10（Q）：** 包可见性（作用域存储的配套）开始限制应用能看到的内容。

**Android 11（R）：** 包可见性强制实施（`<queries>` 元素）。增量安装支持。

**Android 12（S）：** 引入了 `Computer`/`Snapshot` 模式，消除了大部分锁竞争。虚构叠加实现了 Material You 主题化。

**Android 13（T）：** 进一步的辅助类分解。权限模型改进。

**Android 14（U）：** 更新所有权、包归档、更安全的 Intent 工具。

**Android 15（V）：** 16KB 页面大小对齐。继续分解和清理。

**Android 16：** 进一步重构安装路径——包更新日志记录移入 `InstallPackageHelper`——并持续收紧 `PackageManagerShellCommand` 中的特权权限允许列表处理。

**Android 17：** Web 应用安装器（`com.android.webapp`）作为一个可更新的 APEX 落地，带有新的 `android.content.pm.webapp` API，在现有的 `PackageInstaller` 流水线之上叠加了 PWA 到 APK 的安装体验，而无需更改 PMS 本身。

这种演进解释了当前代码库的若干方面：

- `@Watched` 注解和 `Snapshot` 模式相对较新，因此部分旧代码路径可能并未完全使用它们
- `InstallPackageHelper` 等辅助类仍包含关于进一步分解的 TODO 注释
- `Computer` 接口很大，因为它涵盖了曾经散布在 PMS 中的所有只读操作

### 与其他系统服务的关系

PMS 与几乎所有主要系统服务交互：

| 服务 | 交互方式 |
|------|---------|
| `ActivityManagerService` | 管理包对应的进程，更新时终止进程 |
| `WindowManagerService` | 资源配置的显示配置 |
| `UserManagerService` | 多用户包状态管理 |
| `StorageManagerService` | 卷挂载、应用数据目录 |
| `RoleManager` | 默认应用角色管理 |
| `DevicePolicyManager` | 企业应用限制 |
| `AppOpsManager` | 细粒度权限执行 |
| `BackupManagerService` | 应用数据备份/恢复 |
| `RollbackManager` | 更新回滚支持 |
| `ArtManagerLocal` | DEX 优化（dexopt） |
| `Installd` | 文件操作的原生守护进程 |

### 常见调试技巧

调查 PMS 问题时，以下技巧最为有用：

1. **`dumpsys package <package-name>`** —— 包的完整状态转储
2. **`dumpsys package snapshot`** —— 快照重建统计信息
3. **`logcat -s PackageManager:V`** —— PMS 详细日志
4. **`atrace -c pm`** —— PMS 操作的系统跟踪
5. **`packages.xml`** —— 直接检查持久化状态
6. **`pm dump <package>`** —— shell 级别的包检查

### 关键源文件参考

| 文件 | 路径 | 用途 |
|------|------|------|
| `PackageManagerService.java` | `frameworks/base/services/core/java/com/android/server/pm/` | 主 PMS 类，包含锁、状态、处理器 |
| `Computer.java` | 相同目录 | 只读查询接口 |
| `ComputerEngine.java` | 相同目录 | 基于快照的实现 |
| `ComputerLocked.java` | 相同目录 | 锁包装的实时实现 |
| `Settings.java` | 相同目录 | 包设置持久化 |
| `PackageSetting.java` | 相同目录 | 每个包的状态记录 |
| `InstallPackageHelper.java` | 相同目录 | 安装逻辑 |
| `InitAppsHelper.java` | 相同目录 | 启动时扫描 |
| `ScanPackageUtils.java` | 相同目录 | 包扫描逻辑 |
| `ResolveIntentHelper.java` | 相同目录 | Intent 解析 |
| `DexOptHelper.java` | 相同目录 | DEX 优化 |
| `VerifyingSession.java` | 相同目录 | 包验证 |
| `PackageInstallerService.java` | 相同目录 | 安装会话管理 |
| `StagingManager.java` | 相同目录 | 暂存安装 |
| `PermissionManagerService.java` | `frameworks/base/services/core/java/com/android/server/pm/permission/` | 权限管理 |
| `Permission.java` | 相同目录 | 权限定义 |
| `ComponentResolver.java` | `frameworks/base/services/core/java/com/android/server/pm/resolution/` | Intent 过滤器匹配 |
| `OverlayManagerService.java` | `frameworks/base/services/core/java/com/android/server/om/` | 叠加管理 |
| `OverlayManagerServiceImpl.java` | 相同目录 | 叠加业务逻辑 |
| `IdmapManager.java` | 相同目录 | idmap 文件管理 |
| `SplitDependencyLoader.java` | `frameworks/base/core/java/android/content/pm/split/` | 拆分依赖树 |
| `AppsFilterImpl.java` | `frameworks/base/services/core/java/com/android/server/pm/` | 包可见性过滤 |
| `PackageInstallerSession.java` | 相同目录 | 单个安装会话 |
| `BroadcastHelper.java` | 相同目录 | 包广播管理 |
| `DeletePackageHelper.java` | 相同目录 | 包卸载逻辑 |
| `ReconcilePackageUtils.java` | 相同目录 | 包协调 |
| `SELinuxMMAC.java` | 相同目录 | 包的 SELinux MAC 策略 |
| `PackageAbiHelper.java` | 相同目录 | ABI 选择逻辑 |
| `OverlayManagerSettings.java` | `frameworks/base/services/core/java/com/android/server/om/` | 叠加状态持久化 |
| `OverlayConfig.java` | `frameworks/base/core/java/com/android/internal/content/om/` | 系统叠加配置 |
| `LoadedApk.java` | `frameworks/base/core/java/android/app/` | 运行时拆分加载 |
| `ParallelPackageParser.java` | `frameworks/base/services/core/java/com/android/server/pm/` | 并行 APK 解析 |
| `PackageCacher.java` | `frameworks/base/services/core/java/com/android/server/pm/parsing/` | 解析结果缓存 |
| `ApkSignatureVerifier.java` | `frameworks/base/core/java/android/util/apk/` | 签名验证 |
| `WebAppManager.java` | `packages/modules/WebApp/framework/java/android/content/pm/webapp/` | Web 应用安装器系统服务 API（Android 17） |
| `WebAppService.kt` | `packages/modules/WebApp/service/java/com/android/webapp/service/` | 生成并安装 Web 应用的绑定服务 |
| `ApkMinter.kt` | `packages/modules/WebApp/service/java/com/android/webapp/service/minter/` | 从 PWA 清单在设备上生成 APK |

### 进一步阅读

如需更深入地探索 PMS 内部机制，以下领域值得进一步研究：

1. **域验证（Domain Verification）** —— `frameworks/base/services/core/java/com/android/server/pm/verify/domain/` 中的 `DomainVerificationService` 实现了 App Links 验证协议。

2. **共享库（Shared Libraries）** —— `SharedLibrariesImpl` 管理应用可声明为依赖的共享 Java 库的复杂依赖图。

3. **密钥集管理（KeySet Management）** —— `KeySetManagerService` 跟踪哪些签名密钥与哪些包关联，支持密钥轮换和升级策略。

4. **应用休眠（App Hibernation）** —— `AppHibernationManagerInternal` 与 PMS 交互，管理长时间空闲的应用。

5. **SDK 沙盒（SDK Sandbox）** —— `SdkSandboxManagerLocal` 管理广告 SDK 的隔离沙盒环境。

6. **APEX 管理（APEX Management）** —— `ApexManager` 处理以 APEX 包形式交付的可更新平台模块的生命周期。

---