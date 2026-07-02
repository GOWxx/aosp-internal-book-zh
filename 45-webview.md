# 第45章：网页视图（WebView）

网页视图（WebView）是 Android 的可嵌入浏览器组件，允许应用程序在其用户界面中直接显示网页内容。在表面之下，它是一个极其复杂的子系统：一层轻薄的 Android 框架外观，将所有操作委托给一个可更新的、基于 Chromium 的提供程序包，该包在其自身的一组进程中运行。本章将追踪整个技术栈——从应用开发者编写的 XML `<WebView>` 标签开始，经过工厂和提供程序的抽象层，进入多进程 Chromium 引擎、其安全沙箱，以及无需完整操作系统升级即可保持其最新的更新机制。

---
## 45.1 WebView 架构

### 45.1.1 历史背景

Android 的 WebView 经历了三个主要架构时代：

1. **WebKit 时代（Android 1.0 -- 4.3）**：WebView 是一个基于 WebKit 渲染引擎的单一进程内组件。它作为平台映像的一部分发布，只能通过完整的 OTA 系统更新来更新。

2. **Chromium 迁移（Android 4.4 -- 6.0）**：从 KitKat（API 19）开始，Android 用 Chromium 的内容层替换了 WebKit 后端。最初，Chromium 代码仍然编译到系统映像中，但该架构引入了提供程序抽象层，为未来的解耦奠定了基础。

3. **可更新 WebView（Android 7.0+）**：从 Nougat 开始，WebView 成为通过 Play 商店或系统更新程序单独交付的可更新 APK。框架只包含瘦代理类；实际实现在 WebView 提供程序包（通常是 `com.google.android.webview` 或 `com.android.webview`）中。

4. **APEX Shell 化提供程序选择（Android 17）**：Android 17 引入了一个已启动的 APEX Shell，`com.android.webview.bootstrap`，它将 WebView 提供程序选择逻辑打包，使其可以作为 Mainline 模块而非平台映像的一部分进行发布和更新。提供程序 APK 本身仍是一个单独的可更新包；变为模块化的是 `WebViewUpdateService` 机制及其客户端包装器。第 45.9 节将详细介绍此变更以及其他 Android 17 特有的 WebView 更新。

### 45.1.2 高层组件图

下图展示了应用程序使用 WebView 时涉及的主要组件：

```mermaid
graph TB
    subgraph "Application Process"
        APP["App Activity"]
        WV["android.webkit.WebView<br/>(framework proxy)"]
        WVP["WebViewProvider<br/>(chromium impl)"]
        WS["WebSettings"]
        WVC["WebViewClient"]
        WCC["WebChromeClient"]
        APP --> WV
        WV --> WVP
        WV --> WS
        WV --> WVC
        WV --> WCC
    end

    subgraph "WebView Provider APK"
        FACTORY["WebViewChromiumFactoryProviderForT"]
        CHROMIUM["Chromium Content Layer"]
        FACTORY --> CHROMIUM
    end

    subgraph "Renderer Process (sandboxed)"
        BLINK["Blink Engine"]
        V8["V8 JavaScript"]
        COMPOSITOR["Compositor"]
    end

    subgraph "GPU Process"
        GPU_THREAD["GPU Thread"]
        SKIA["Skia / ANGLE"]
    end

    subgraph "System Server"
        WVUS["WebViewUpdateService"]
    end

    WVP -.->|"IPC (Chromium Mojo)"| BLINK
    WVP -.->|"IPC"| GPU_THREAD
    WV -.->|"Binder"| WVUS

    style WV fill:#4a9eff,color:#fff
    style BLINK fill:#ff6b6b,color:#fff
    style WVUS fill:#51cf66,color:#fff
```

### 45.1.3 多进程模型

现代 Android WebView 使用源自 Chromium 的多进程架构：

- **浏览器进程（Browser process）**：这是应用程序自身的进程。Chromium 的“浏览器”逻辑运行在应用的主线程以及同一进程内的 IO/工作线程池中。它负责导航决策、Cookie 管理、权限提示以及与 Android 框架的通信。

- **渲染进程（Renderer process）**：一个独立的沙盒进程，运行 Blink 渲染引擎和 V8 JavaScript 引擎。同一应用程序中的多个 WebView 实例可能共享同一个渲染器，但渲染器崩溃与浏览器进程隔离。渲染器由 **WebView Zygote** 生成，这是一个专门的子 Zygote，它预加载 WebView 提供程序代码以实现快速进程创建。

- **GPU 进程（GPU process）**：处理 GPU 加速的合成和光栅化。当硬件加速时，WebView 通过一个“函子（functor）”机制与应用程序的 GPU 线程共享，该机制与 Android 的 `RenderThread` 集成。

多进程模型由框架控制。`WebViewDelegate.isMultiProcessEnabled()` 方法当前无条件返回 `true`：

```
Source: frameworks/base/core/java/android/webkit/WebViewDelegate.java

    public boolean isMultiProcessEnabled() {
        return true;
    }
```

### 45.1.4 进程隔离与 WebView Zygote

渲染进程通过专用的 **WebView Zygote** 创建，而非主应用 Zygote。此子 Zygote 专为 WebView 定制：

```mermaid
sequenceDiagram
    participant SysSrv as System Server
    participant WVZygote as WebView Zygote
    participant Renderer as Renderer Process

    SysSrv->>WVZygote: startChildZygote("WebViewZygoteInit",<br/>WEBVIEW_ZYGOTE_UID)
    WVZygote->>WVZygote: preloadApp(WebView provider APK)
    Note over WVZygote: Zygote is now warm<br/>with Chromium code

    WVZygote->>Renderer: fork()
    Note over Renderer: Sandboxed renderer<br/>with seccomp-bpf
```

`WebViewZygote` 类管理此子 Zygote 的生命周期：

```
Source: frameworks/base/core/java/android/webkit/WebViewZygote.java

    sZygote = Process.ZYGOTE_PROCESS.startChildZygote(
            "com.android.internal.os.WebViewZygoteInit",
            "webview_zygote",
            Process.WEBVIEW_ZYGOTE_UID,
            Process.WEBVIEW_ZYGOTE_UID,
            sharedAppGid,
            runtimeFlags,
            "webview_zygote",  // seInfo
            abi,
            TextUtils.join(",", Build.SUPPORTED_ABIS),
            null,
            Process.FIRST_ISOLATED_UID,
            Integer.MAX_VALUE);
```

关键要点：

- Zygote 在专用 UID（`WEBVIEW_ZYGOTE_UID`）下运行。
- 它预加载 WebView APK，以便派生的渲染进程能够快速启动。
- 当 WebView 提供程序发生更改（例如更新）时，旧的 Zygote 会被终止，并使用更新后的包启动新的 Zygote。

### 45.1.5 绘制集成

WebView 通过 **绘制函子（draw functor）** 机制与 Android 的硬件加速渲染管线集成。标准 `View.onDraw()` 路径会记录显示列表操作，而 WebView 则向 `RenderThread` 注册一个本机函子：

```
Source: frameworks/base/core/java/android/webkit/WebViewDelegate.java

    public void drawWebViewFunctor(@NonNull Canvas canvas, int functor) {
        if (!(canvas instanceof RecordingCanvas)) {
            throw new IllegalArgumentException(canvas.getClass().getName()
                    + " is not a RecordingCanvas canvas");
        }
        ((RecordingCanvas) canvas).drawWebViewFunctor(functor);
    }
```

该函子是一个本机函数指针（通过 Chromium 代码中的 `AwDrawFn_CreateFunctor` 创建），由 `RenderThread` 在 GPU 合成阶段调用。这使得 WebView 内容可以与原生 Android UI 元素一起合成，而无需在进程间进行昂贵的像素拷贝。

### 45.1.6 WebView 类层次结构与包结构

`android.webkit` 包包含所有公开的 WebView 类。以下是所有主要类及其作用：

| 类 | 作用 |
|---|---|
| `WebView` | 主视图控件；对 `WebViewProvider` 的瘦代理 |
| `WebSettings` | 实例级别的配置（抽象类，实现在提供程序中） |
| `WebViewClient` | 导航和错误事件回调 |
| `WebChromeClient` | 浏览器 Chrome UI 事件回调 |
| `WebViewFactory` | 单例工厂；加载并缓存提供程序 |
| `WebViewFactoryProvider` | 顶层提供程序工厂的接口 |
| `WebViewProvider` | 每个 WebView 后端的接口 |
| `WebViewDelegate` | 桥接器，为提供程序提供访问框架内部的权限 |
| `SelectionActionMenuClient` | OEM 挂钩，用于自定义 WebView 的文本选择菜单（Android 17 新增） |
| `WebViewLibraryLoader` | 本机库加载，支持 RELRO 优化 |
| `WebViewZygote` | 管理用于渲染进程的子 Zygote |
| `WebViewUpdateService` | 系统更新服务的旧版客户端 |
| `WebViewUpdateManager` | 系统更新服务的现代客户端 |
| `WebViewProviderInfo` | 描述候选 WebView 提供程序包 |
| `WebViewProviderResponse` | 更新服务的响应，包含状态 |
| `WebViewRenderProcess` | 渲染进程的句柄 |
| `WebViewRenderProcessClient` | 渲染进程响应性回调 |
| `CookieManager` | Cookie 管理单例 |
| `WebStorage` | Web 存储（localStorage、sessionStorage）管理 |
| `GeolocationPermissions` | 地理位置权限管理 |
| `TracingController` | 性能跟踪集成 |
| `TracingConfig` | 跟踪配置（类别、模式） |
| `ServiceWorkerController` | Service Worker 管理 |
| `JavascriptInterface` | 暴露 Java 方法的注解 |
| `SafeBrowsingResponse` | 安全浏览命中的响应操作 |
| `RenderProcessGoneDetail` | 渲染器崩溃信息 |
| `ConsoleMessage` | JavaScript 控制台消息表示 |
| `ValueCallback<T>` | 异步操作的通用回调 |
| `WebResourceRequest` | 传入资源请求详情 |
| `WebResourceResponse` | 自定义资源响应 |
| `WebResourceError` | 资源加载错误详情 |
| `WebMessage` | Web 消息传递 API 的消息 |
| `WebMessagePort` | Web 消息传递 API 的端口 |
| `WebBackForwardList` | 导航历史快照 |
| `WebHistoryItem` | 导航历史中的单个条目 |

AIDL 接口文件定义了客户端与系统服务之间的 Binder IPC 契约：

| AIDL 文件 | 用途 |
|---|---|
| `IWebViewUpdateService.aidl` | 更新服务 Binder 接口 |
| `WebViewProviderInfo.aidl` | 可序列化的提供程序信息 |
| `WebViewProviderResponse.aidl` | 可序列化的提供程序响应 |

### 45.1.7 配置与特性标志

WebView 的行为受多种标志机制影响：

1. **`flags.aconfig`**：`android.webkit` 包定义了 aconfig 标志，用于逐步推出特性。Android 17 的标志集（`frameworks/base/core/java/android/webkit/flags.aconfig`）包括：
   - `update_service_ipc_wrapper`（`FLAG_UPDATE_SERVICE_IPC_WRAPPER`）：控制 `WebViewUpdateManager` 包装器类
   - `mainline_apis`：`WebViewBootstrap` Mainline 模块所需的新 API（见 45.9.1）
   - `selection_action_menu_client`：用于 OEM 自定义 WebView 文本选择菜单的新 API（`SelectionActionMenuClient`，Android 17 新增）
   - `file_system_access`（`FLAG_FILE_SYSTEM_ACCESS`）：在 WebView 中启用文件系统访问 API（File System Access API）
   - `user_agent_reduction`（`FLAG_USER_AGENT_REDUCTION`）：启用用户代理字符串精简（User-Agent string reduction）
   - `deprecate_start_safe_browsing`（`FLAG_DEPRECATE_START_SAFE_BROWSING`）：弃用显式的 `startSafeBrowsing()` 调用，因为它现在是一个空操作

   服务端在 `frameworks/base/services/core/java/com/android/server/webkit/flags.aconfig` 中声明了一个标志 `update_service_v2`，用于选择 `WebViewUpdateServiceImpl2`；在 Android 17 中，该标志已完全推出，旧版实现已移除（见 45.4.1）。

2. **`@ChangeId` 注解**：由 `targetSdkVersion` 控制的兼容性变更：
   - `ENABLE_SIMPLIFIED_DARK_MODE`（API 33+）：算法黑暗模式
   - `ENABLE_USER_AGENT_REDUCTION`（后 Baklava 版本）：精简 UA 字符串
   - `ENABLE_FILE_SYSTEM_ACCESS`（后 Baklava 版本）：文件系统访问 API

3. **Chromium 命令行标志**：提供程序可以接受 Chromium 风格的标志用于测试和调试。这些通常通过开发者选项或 `adb` 设置：
   ```bash
   adb shell "echo 'chrome --enable-features=SomeFeature' > \
       /data/local/tmp/webview-command-line"
   ```

4. **Android 系统属性**：`WebViewDelegate` 通过 `SystemProperties.addChangeCallback()` 监控系统属性以启用跟踪。

---
## 45.2 WebViewFactory

`WebViewFactory` 类是创建和加载 WebView 实现的入口。它是一个隐藏的 `@SystemApi` 类，对普通应用开发者不可见，但它是连接 Android 框架和 Chromium 提供者（Provider）的核心协调器。

```
Source: frameworks/base/core/java/android/webkit/WebViewFactory.java
```

### 45.2.1 类概述

`WebViewFactory` 是一个 `final` 类，所有方法均为静态。其主要职责如下：

| 职责 | 方法 |
|---|---|
| 获取/缓存提供者单例 | `getProvider()` |
| 加载提供者类 | `getProviderClass()` |
| 加载原生库 | `loadWebViewNativeLibraryFromPackage()` |
| 预留 Zygote 地址空间 | `prepareWebViewInZygote()` |
| 处理提供者变更 | `onWebViewProviderChanged()` |
| 检查 WebView 支持 | `isWebViewSupported()` |
| 访问更新服务 | `getUpdateService()` |

### 45.2.2 Chromium 工厂类

工厂类硬编码了 Chromium 提供者实现类的名称：

```java
private static final String CHROMIUM_WEBVIEW_FACTORY =
        "com.android.webview.chromium.WebViewChromiumFactoryProviderForT";

private static final String CHROMIUM_WEBVIEW_FACTORY_METHOD = "create";
```

该类名在运行时从 WebView 提供者 APK 的类加载器（classloader）中解析得出。末尾的 "ForT" 表示提供者必须实现的 API 兼容层级（Tiramisu/API 33+），而非操作系统版本。Android 17 仍会加载 `WebViewChromiumFactoryProviderForT`：该后缀仅在框架新增强制提供者入口点时才会更新，而自从 Tiramisu 以来尚未发生过。运行在 Android 17 上的新版提供者 APK 实现了相同的 `create(WebViewDelegate)` 契约。

```
Source: frameworks/base/core/java/android/webkit/WebViewFactory.java (lines 57-60)
```

### 45.2.3 提供者初始化序列

当应用首次创建 `WebView` 时，完整的初始化序列涉及多个协调步骤：

```mermaid
sequenceDiagram
    participant App as Application
    participant WV as WebView
    participant WVF as WebViewFactory
    participant WVUS as WebViewUpdateService
    participant PM as PackageManager
    participant NL as WebViewLibraryLoader

    App->>WV: new WebView(context)
    WV->>WV: ensureProviderCreated()
    WV->>WVF: getProvider()

    Note over WVF: Security check:<br/>reject privileged processes

    WVF->>WVF: getProviderClass()
    WVF->>WVF: getWebViewContextAndSetProvider()

    WVF->>WVUS: waitForAndGetProvider()
    WVUS-->>WVF: WebViewProviderResponse(packageInfo, status)

    WVF->>PM: getPackageInfo(packageName)
    PM-->>WVF: PackageInfo
    WVF->>WVF: verifyPackageInfo(chosen, actual)

    WVF->>WVF: createApplicationContext(ai, CONTEXT_INCLUDE_CODE + CONTEXT_IGNORE_SECURITY)

    WVF->>NL: loadNativeLibrary(classLoader, libName)
    NL->>NL: nativeLoadWithRelroFile(lib, relro, cl)
    NL-->>WVF: LIBLOAD_SUCCESS

    WVF->>WVF: Class.forName(CHROMIUM_WEBVIEW_FACTORY)
    WVF->>WVF: staticFactory.invoke(null, WebViewDelegate)
    WVF-->>WV: WebViewFactoryProvider instance

    WV->>WV: mProvider.init(jsInterfaces, privateBrowsing)
```

### 45.2.4 安全防护：特权进程拒绝

WebView 明确拒绝在特权系统进程中加载。`getProvider()` 方法会检查调用者的 UID（Android 17 仍使用相同的五个 UID 拒绝列表）：

```
Source: frameworks/base/core/java/android/webkit/WebViewFactory.java (lines 342-346)
```

```java
final int appId = UserHandle.getAppId(android.os.Process.myUid());
if (appId == android.os.Process.ROOT_UID
        || appId == android.os.Process.SYSTEM_UID
        || appId == android.os.Process.PHONE_UID
        || appId == android.os.Process.NFC_UID
        || appId == android.os.Process.BLUETOOTH_UID) {
    throw new UnsupportedOperationException(
            "For security reasons, WebView is not allowed in privileged processes");
}
```

这是一项关键的安全措施。WebView 加载并执行任意 Web 内容（包括 JavaScript）。如果在特权进程（system_server、telephony、Bluetooth、NFC）中运行，将使源自 Web 的漏洞利用能够访问系统级功能。

### 45.2.5 包验证

在加载提供者之前，`WebViewFactory` 会对 WebView 包执行严格的验证：

1. **包名匹配**：更新服务返回的包名必须与从 `PackageManager` 获取的包名一致。

2. **版本号检查**：实际安装的版本必须至少与更新服务报告的版本相同（防止降级攻击）。

3. **签名验证**：已安装包的签名必须与所选包的签名匹配。这里使用基于 `ArraySet` 的比较，不依赖顺序。

4. **库标志检查**：包必须声明一个 `com.android.webview.WebViewLibrary` 元数据条目，指向原生 `.so` 文件。

```java
private static void verifyPackageInfo(PackageInfo chosen, PackageInfo toUse)
        throws MissingWebViewPackageException {
    if (!chosen.packageName.equals(toUse.packageName)) { ... }
    if (chosen.getLongVersionCode() > toUse.getLongVersionCode()) { ... }
    if (getWebViewLibrary(toUse.applicationInfo) == null) { ... }
    if (!signaturesEquals(chosen.signatures, toUse.signatures)) { ... }
}
```

### 45.2.6 启动时间戳

`WebViewFactory` 通过内部类 `StartupTimestamps` 记录 WebView 加载各个阶段的详细计时信息。这些时间戳通过 `WebViewDelegate.getStartupTimestamps()` 暴露给提供者，用于性能监控：

| 时间戳 | 阶段 |
|---|---|
| `mWebViewLoadStart` | 整体加载开始 |
| `mCreateContextStart/End` | 创建 WebView APK 上下文 |
| `mAddAssetsStart/End` | 注册资源路径 |
| `mGetClassLoaderStart/End` | 获取 APK 类加载器 |
| `mNativeLoadStart/End` | 加载原生 `.so` 并应用 RELRO |
| `mProviderClassForNameStart/End` | 解析工厂类 |

### 45.2.7 RELRO 共享

WebView 加载过程中的一个关键优化是 **RELRO（只读重定位，Relocation Read-Only）共享**。Chromium 原生库（`libwebviewchromium.so`）体积很大（通常 50-100 MB）。当该库被加载时，动态链接器必须处理重定位——即对共享库中绝对地址的修正。由于该库加载在预先预留的相同地址，每个进程中的重定位结果完全相同。

`WebViewLibraryLoader` 类负责协调此优化：

```
Source: frameworks/base/core/java/android/webkit/WebViewLibraryLoader.java
```

1. **地址空间预留** 在 Zygote 中、在任何应用被 fork 之前完成：
   ```java
   static void reserveAddressSpaceInZygote() {
       System.loadLibrary("webviewchromium_loader");
       long addressSpaceToReserve;
       if (VMRuntime.getRuntime().is64Bit()) {
           addressSpaceToReserve = 1 * 1024 * 1024 * 1024; // 1 GB on 64-bit
       } else if (VMRuntime.getRuntime().vmInstructionSet().equals("arm")) {
           addressSpaceToReserve = 130 * 1024 * 1024; // 130 MB on ARM32
       } else {
           addressSpaceToReserve = 190 * 1024 * 1024; // 190 MB on x86 emu
       }
       sAddressSpaceReserved = nativeReserveAddressSpace(addressSpaceToReserve);
   }
   ```

2. **RELRO 文件创建** 在隔离进程（`RelroFileCreator`）中完成，该进程加载库、处理重定位，并将结果写入共享文件：
   - 32 位：`/data/misc/shared_relro/libwebviewchromium32.relro`
   - 64 位：`/data/misc/shared_relro/libwebviewchromium64.relro`

3. **RELRO 文件使用**：当应用加载 WebView 时，它会映射预先计算好的 RELRO 文件，而不是重新处理重定位，从而节省时间和内存（这些 RELRO 页以只读方式在所有使用 WebView 的进程间共享）。

```mermaid
graph LR
    subgraph "Boot / Provider Change"
        IS["Isolated Process<br/>(RelroFileCreator)"]
        IS -->|write| RF["/data/misc/shared_relro/<br/>libwebviewchromium64.relro"]
    end

    subgraph "App Process A"
        A["WebViewLibraryLoader"]
        A -->|mmap read-only| RF
    end

    subgraph "App Process B"
        B["WebViewLibraryLoader"]
        B -->|mmap read-only| RF
    end

    style RF fill:#ffd43b,color:#000
```

---
## 45.3 WebView 提供者

### 45.3.1 提供者抽象

Android 的 WebView 架构采用「提供者模式（provider pattern）」将公开 API 与实现解耦。三个接口定义了这一契约：

```mermaid
classDiagram
    class WebViewFactoryProvider {
        <<interface>>
        +getStatics() Statics
        +createWebView(WebView, PrivateAccess) WebViewProvider
        +getCookieManager() CookieManager
        +getGeolocationPermissions() GeolocationPermissions
        +getWebStorage() WebStorage
        +getTracingController() TracingController
        +getServiceWorkerController() ServiceWorkerController
        +getWebViewClassLoader() ClassLoader
    }

    class WebViewProvider {
        <<interface>>
        +init(Map, boolean)
        +loadUrl(String)
        +evaluateJavaScript(String, ValueCallback)
        +addJavascriptInterface(Object, String)
        +setWebViewClient(WebViewClient)
        +setWebChromeClient(WebChromeClient)
        +getSettings() WebSettings
        +destroy()
        +getViewDelegate() ViewDelegate
        +getScrollDelegate() ScrollDelegate
    }

    class WebViewProvider_ViewDelegate {
        <<interface>>
        +onDraw(Canvas)
        +onTouchEvent(MotionEvent)
        +onKeyDown(int, KeyEvent)
        +onAttachedToWindow()
        +onDetachedFromWindow()
        +getAccessibilityNodeProvider()
    }

    WebViewFactoryProvider --> WebViewProvider : creates
    WebViewProvider --> WebViewProvider_ViewDelegate : contains
```

**`WebViewFactoryProvider`** 是顶层工厂。它是一个按进程单例的对象，通过反射从 `WebViewChromiumFactoryProviderForT.create()` 静态方法创建。它提供：

- 工厂方法，用于创建 `WebViewProvider` 实例（每个 `WebView` 组件对应一个）
- 针对 `CookieManager`、`WebStorage`、`GeolocationPermissions` 等的单例访问器
- 用于静态实用方法的 `Statics` 子接口

**`WebViewProvider`** 是每个实例的后端。`android.webkit.WebView` 上的每个公开方法都会委托给此接口上的相应方法。它还包含两个子接口：

- `ViewDelegate`：处理「视图（View）」级别的回调（绘制、触摸、按键事件、无障碍）
- `ScrollDelegate`：处理滚动计算

### 45.3.2 WebView 中的委托模式

`android.webkit.WebView` 类是一个薄代理。它的构造函数调用 `ensureProviderCreated()`，从而触发第 45.2 节所述的整个工厂加载序列：

```java
private void ensureProviderCreated() {
    checkThread();
    if (mProvider == null) {
        mProvider = getFactory().createWebView(this, new PrivateAccess());
    }
}
```

随后每个公开方法直接委托：

```java
public void loadUrl(@NonNull String url) {
    checkThread();
    mProvider.loadUrl(url);
}

public void evaluateJavascript(@NonNull String script,
        @Nullable ValueCallback<String> resultCallback) {
    checkThread();
    mProvider.evaluateJavaScript(script, resultCallback);
}
```

`checkThread()` 调用强制要求只能在创建 WebView 的线程（通常是主/UI 线程）上访问它。在 Android 17 中，这种强制是**无条件的**：无论应用的 `targetSdkVersion` 为何，在错误的线程上调用的方法总会抛出 `RuntimeException`。较早的版本将抛出逻辑隐藏于 `sEnforceThreadChecking` 字段之后（只有针对 API 18+ 的应用才会得到异常；较旧的应用仅记录警告）。Android 17 移除了该字段及其背后支持的 `always_enforce_thread_checking` 标志，因此不再有兼容性逃生出口：

```
Source: frameworks/base/core/java/android/webkit/WebView.java (checkThread(), lines 2643-2657)
```

### 45.3.3 WebViewChromium：具体实现

具体的提供者实现位于 WebView APK 中，而非框架内。类 `com.android.webview.chromium.WebViewChromiumFactoryProviderForT`（通过反射加载）封装了 Chromium 的内容层。该类：

1. 初始化 Chromium 浏览器进程（命令行标志、特性列表、现场实验）
2. 创建 Chromium 的 `BrowserContext`（包含 Cookie、存储、缓存的配置文件）
3. 实例化 `WebViewChromium`（按实例的 `WebViewProvider` 实现）
4. 建立 GPU 进程连接
5. 通过 WebView Zygote 管理渲染器进程池

### 45.3.4 预构建提供者与可更新提供者

WebView 提供者可以来自两个来源：

| 来源 | 包名（典型） | 更新渠道 |
|---|---|---|
| AOSP 预构建 | `com.android.webview` | 仅系统镜像 |
| Google（GMS） | `com.google.android.webview` | Play 商店 / Mainline |
| 独立 Chrome | `com.android.chrome` | Play 商店 |

在搭载 Google Play 服务的设备上，系统通常以 `com.google.android.webview` 作为默认提供者，以 `com.android.webview` 作为回退提供者。`WebViewProviderInfo` 类描述了每个候选提供者：

```
Source: frameworks/base/core/java/android/webkit/WebViewProviderInfo.java

    public final String packageName;
    public final String description;
    public final boolean availableByDefault;
    public final boolean isFallback;
    public final Signature[] signatures;
```

`availableByDefault` 标志标记了主要提供者。`isFallback` 标志标记了一个提供者，该提供者仅应在主要提供者不可用（已卸载、已禁用或无效）时使用。`signatures` 数组确保只有使用预期密钥签名的包才能充当 WebView 提供者。

### 45.3.5 WebViewDelegate：通往框架内部的桥梁

`WebViewDelegate` 类为 Chromium 实现提供了对 Android 框架内部（不属于公开 SDK）的受控访问：

```
Source: frameworks/base/core/java/android/webkit/WebViewDelegate.java
```

通过此委托暴露的关键能力：

- **绘制函数注册**：`drawWebViewFunctor()` 让 WebView 钩入硬件加速渲染管线
- **跟踪集成**：`isTraceTagEnabled()` 和 `setOnTraceEnabledChangeListener()` 将 WebView 跟踪连接到 Android 的 systrace 基础设施
- **资源管理**：`getPackageId()` 解析 WebView APK 的资源包 ID，从而可以正确寻址 WebView APK 中的资源
- **应用上下文**：`getApplication()` 提供对嵌入应用的访问
- **数据目录**：`getDataDirectorySuffix()` 支持多进程数据隔离
- **启动指标**：`getStartupTimestamps()` 提供用于性能分析的计时数据
## 45.4 WebView 更新机制

### 45.4.1 WebViewUpdateService

`WebViewUpdateService` 是一个系统服务，用于管理哪个 WebView 提供者（provider）处于活动状态，并在提供者更新时协调转换过程。它运行在 `system_server` 中，并通过 Binder IPC 访问。

```
Source: frameworks/base/services/core/java/com/android/server/webkit/WebViewUpdateServiceImpl2.java
```

该服务的实现（`WebViewUpdateServiceImpl2`）跟踪以下内容：

- 所有已配置 WebView 提供者的列表（来自设备配置）
- 当前处于活动状态的提供者
- RELRO 准备状态
- 影响提供者选择的包安装/移除事件

`WebViewUpdateServiceImpl2` 是 Android 17 中唯一的实现。过去它通过 `android.webkit.update_service_v2` aconfig 标志启用，该标志已被清理；现在 `WebViewUpdateService` 无条件地构造 `new WebViewUpdateServiceImpl2(new SystemImpl(context))`，因此不再有旧的 `WebViewUpdateServiceImpl` 回退方案。

```
Source: frameworks/base/services/core/java/com/android/server/webkit/WebViewUpdateService.java (lines 64, 73)
```

该服务通过 `SystemInterface`（由 `SystemImpl` 实现）将所有平台查询委托出去，这使得更新逻辑可测试，并且能够打包到第 45.9.1 节所述的 Mainline shell 中：

```
Source: frameworks/base/services/core/java/com/android/server/webkit/SystemInterface.java
Source: frameworks/base/services/core/java/com/android/server/webkit/SystemImpl.java
```

### 45.4.2 提供者选择算法

当系统需要选择 WebView 提供者时（在启动时或包变更后），`WebViewUpdateServiceImpl2.findPreferredWebViewPackage()` 方法会选择最佳可用包：

```mermaid
flowchart TD
    START([Provider Selection]) --> CHECK_USER["Check user's explicit<br/>provider choice"]
    CHECK_USER -->|valid| USE_CHOSEN["Use chosen provider"]
    CHECK_USER -->|invalid/none| SCAN["Scan configured providers"]

    SCAN --> VALIDATE["For each provider:<br/>- Check installed?<br/>- Check enabled?<br/>- Check signature?<br/>- Check version code?<br/>- Check WebViewLibrary metadata?"]

    VALIDATE -->|first valid availableByDefault| USE_DEFAULT["Use default provider"]
    VALIDATE -->|no default available| USE_FALLBACK["Use fallback provider"]
    VALIDATE -->|nothing valid| THROW["Throw WebViewPackageMissingException"]

    USE_CHOSEN --> RELRO["Trigger RELRO creation"]
    USE_DEFAULT --> RELRO
    USE_FALLBACK --> RELRO

    RELRO --> NOTIFY["Notify waiting apps"]
```

验证检查包括：

| 检查项 | 常量 | 描述 |
|---|---|---|
| SDK 版本 | `VALIDITY_INCORRECT_SDK_VERSION` | 提供者目标 SDK 正确 |
| 版本号 | `VALIDITY_INCORRECT_VERSION_CODE` | 满足最低版本要求 |
| 签名 | `VALIDITY_INCORRECT_SIGNATURE` | 匹配配置的签名 |
| 库标志 | `VALIDITY_NO_LIBRARY_FLAG` | 包含 `WebViewLibrary` 元数据 |

### 45.4.3 客户端 IPC 包装器

应用程序通过 `WebViewUpdateManager` 与更新服务交互，这是一个使用 `Context.getSystemService()` 的现代包装器：

```
Source: frameworks/base/core/java/android/webkit/WebViewUpdateManager.java
```

关键操作：

```java
// Block until the WebView provider is ready
WebViewProviderResponse waitForAndGetProvider();

// Get the current provider package
PackageInfo getCurrentWebViewPackage();

// List all configured providers
WebViewProviderInfo[] getAllWebViewPackages();

// List currently valid providers
WebViewProviderInfo[] getValidWebViewPackages();

// Switch provider (requires WRITE_SECURE_SETTINGS)
String changeProviderAndSetting(String newProvider);

// Get the default provider
WebViewProviderInfo getDefaultWebViewPackage();
```

服务注册发生在 `WebViewBootstrapFrameworkInitializer` 中：

```java
SystemServiceRegistry.registerForeverStaticService(
        Context.WEBVIEW_UPDATE_SERVICE,
        WebViewUpdateManager.class,
        (b) -> new WebViewUpdateManager(
                IWebViewUpdateService.Stub.asInterface(b)));
```

### 45.4.4 包变更处理

当 WebView 提供者包被安装、更新或移除时，更新服务会收到包广播并进行处理：

```mermaid
sequenceDiagram
    participant PM as PackageManager
    participant WVUS as WebViewUpdateServiceImpl2
    participant WVF as WebViewFactory
    participant WVZ as WebViewZygote
    participant Apps as App Processes

    PM->>WVUS: packageStateChanged(pkgName, state, userId)
    WVUS->>WVUS: findPreferredWebViewPackage()

    alt Provider changed
        WVUS->>WVF: onWebViewProviderChanged(newPackage)
        WVF->>WVF: WebViewLibraryLoader.prepareNativeLibraries()
        Note over WVF: Spawns RelroFileCreator<br/>isolated processes

        WVF->>WVZ: onWebViewProviderChanged(newPackage)
        WVZ->>WVZ: stopZygoteLocked() -- kill old zygote
        Note over WVZ: New zygote created on<br/>next getProcess() call

        WVUS->>Apps: Kill dependent processes
    end

    WVUS->>WVUS: Notify waiting threads
```

RELRO 准备的等待超时为 1000 毫秒（`WAIT_TIMEOUT_MS`），故意比 5000 毫秒的 `KEY_DISPATCHING_TIMEOUT` 短，以避免 ANR（应用无响应）对话框。

### 45.4.5 Mainline 模块集成

从 Android 10 开始，WebView 提供者可以作为 **Mainline 模块** 通过 Google Play 系统更新进行更新。历史上它使用相同的包更新机制，但采用 Mainline 特定的交付方式：

- WebView 提供者作为 APK 模块（而非 APEX）交付
- 如果更新导致问题，可以回滚
- 更新适用于设备上的所有用户
- 无需重启；应用在下次创建 WebView 时会使用新版本

Android 17 在此基础上叠加了第二层模块化。提供者 APK 仍然保持 APK 格式，但提供者选择机制（`WebViewUpdateService`、其 `WebViewUpdateServiceImpl2` 逻辑以及客户端包装器 `WebViewUpdateManager`）被打包到一个新的启动 APEX `com.android.webview.bootstrap` 中。第 45.9 节将介绍这个 shell 以及为何围绕 `SystemInterface` 边界重构框架代码以支持它。

### 45.4.6 回退与恢复

更新服务包含一个修复机制。如果当前提供者变得不可用（例如，被卸载或禁用），服务会尝试恢复：

1. 如果当前提供者是默认提供者且变得缺失，触发修复
2. 修复机制在需要时重新启用回退提供者
3. `mAttemptedToRepairBefore` 标志防止无限修复循环
4. 所有依赖旧提供者的进程会被杀死，以便它们使用新提供者重新启动

---
## 45.5 WebView APIs

### 45.5.1 WebView 类

`android.webkit.WebView` 继承自 `AbsoluteLayout`（出于历史向后兼容性原因），并实现了多个监听器接口：

```
Source: frameworks/base/core/java/android/webkit/WebView.java
```

```mermaid
classDiagram
    class AbsoluteLayout
    class WebView {
        -WebViewProvider mProvider
        -Looper mWebViewThread
        +loadUrl(String url)
        +loadUrl(String url, Map headers)
        +loadData(String data, String mimeType, String encoding)
        +loadDataWithBaseURL(...)
        +postUrl(String url, byte[] postData)
        +evaluateJavascript(String script, ValueCallback)
        +addJavascriptInterface(Object, String)
        +removeJavascriptInterface(String)
        +setWebViewClient(WebViewClient)
        +setWebChromeClient(WebChromeClient)
        +getSettings() WebSettings
        +goBack()
        +goForward()
        +canGoBack() boolean
        +reload()
        +stopLoading()
        +clearCache(boolean)
        +clearHistory()
        +destroy()
        +onPause()
        +onResume()
        +setWebContentsDebuggingEnabled(boolean)
        +startSafeBrowsing(Context, ValueCallback)
        +createWebMessageChannel() WebMessagePort[]
        +postMessageToMainFrame(WebMessage, Uri)
        +setRendererPriorityPolicy(int, boolean)
        +getWebViewRenderProcess() WebViewRenderProcess
    }

    AbsoluteLayout <|-- WebView
```

#### 内容加载方法

WebView 提供了多种加载内容的方式：

| 方法 | 使用场景 |
|---|---|
| `loadUrl(String)` | 加载 URL（http、https、file、data、javascript） |
| `loadUrl(String, Map)` | 使用自定义 HTTP 头加载 URL |
| `loadData(String, String, String)` | 通过 data: URL 加载内联 HTML |
| `loadDataWithBaseURL(...)` | 使用自定义基础 URL 加载内联 HTML |
| `postUrl(String, byte[])` | 对 URL 执行 HTTP POST |

`loadDataWithBaseURL` 方法对安全性尤为重要：它为加载的内容设置**来源（origin）**，该来源决定了页面中执行的 JavaScript 的同源策略。

#### JavaScript 执行

存在两种 JavaScript 交互机制：

1. **evaluateJavascript()**：在当前页面上下文中执行任意 JavaScript，并可选择性地接收结果：
   ```java
   webView.evaluateJavascript("document.title", value -> {
       // value is the JSON-encoded result
   });
   ```

2. **addJavascriptInterface()**：将 Java 对象暴露给 JavaScript，从而实现双向通信（参见第 45.5.5 节）。

#### 导航

WebView 维护一个前进/后退导航栈：

- `canGoBack()` / `goBack()` —— 向后导航
- `canGoForward()` / `goForward()` —— 向前导航
- `canGoBackOrForward(int)` / `goBackOrForward(int)` —— 按步数导航
- `copyBackForwardList()` —— 获取导航历史快照

#### 生命周期管理

WebView 遵循 Android 的 Activity 生命周期：

- `onPause()` —— 暂停动画、地理定位（但不暂停 JavaScript 定时器）
- `onResume()` —— 恢复暂停的 WebView
- `pauseTimers()` / `resumeTimers()` —— 全局暂停/恢复所有 JavaScript 定时器
- `destroy()` —— 释放所有内部资源；必须先将 WebView 从视图层次结构中移除

### 45.5.2 WebSettings

`WebSettings` 控制 WebView 实例的行为。它是一个抽象类，具体实现由 Chromium 后端提供。

```
Source: frameworks/base/core/java/android/webkit/WebSettings.java
```

关键设置分类：

#### JavaScript 与内容

| 设置项 | 默认值 | 说明 |
|---|---|---|
| `setJavaScriptEnabled(boolean)` | `false` | 启用/禁用 JavaScript 执行 |
| `setDomStorageEnabled(boolean)` | `false` | 启用 HTML5 DOM 存储 |
| `setDatabaseEnabled(boolean)` | `false` | 启用 HTML5 Web SQL 数据库 |
| `setMediaPlaybackRequiresUserGesture(boolean)` | `true` | 要求用户手势才能播放媒体 |
| `setAllowFileAccess(boolean)` | 因版本而异 | 允许 `file://` URL 访问 |
| `setAllowContentAccess(boolean)` | `true` | 允许 `content://` URL 访问 |

#### 显示与布局

| 设置项 | 默认值 | 说明 |
|---|---|---|
| `setTextZoom(int)` | `100` | 文本大小百分比 |
| `setUseWideViewPort(boolean)` | `false` | 启用视口 meta 标签支持 |
| `setLoadWithOverviewMode(boolean)` | `false` | 缩小以适配宽度 |
| `setSupportZoom(boolean)` | `true` | 启用缩放支持 |
| `setBuiltInZoomControls(boolean)` | `false` | 启用双指缩放 |
| `setDisplayZoomControls(boolean)` | `true` | 显示屏幕缩放按钮 |

#### 缓存

| 模式 | 常量 | 行为 |
|---|---|---|
| 默认 | `LOAD_DEFAULT` | 缓存有效时使用缓存，否则使用网络 |
| 优先缓存 | `LOAD_CACHE_ELSE_NETWORK` | 即使缓存已过期也使用缓存，否则使用网络 |
| 无缓存 | `LOAD_NO_CACHE` | 始终从网络加载 |
| 仅缓存 | `LOAD_CACHE_ONLY` | 从不使用网络 |

#### 混合内容

`setMixedContentMode()` 方法控制 HTTPS 页面如何处理 HTTP 子资源：

| 模式 | 常量 | 安全级别 |
|---|---|---|
| 始终允许 | `MIXED_CONTENT_ALWAYS_ALLOW` | 安全性最低 |
| 绝不允许 | `MIXED_CONTENT_NEVER_ALLOW` | 安全性最高 |
| 兼容模式 | `MIXED_CONTENT_COMPATIBILITY_MODE` | 遵循浏览器默认设置 |

#### 深色模式

```java
public static final long ENABLE_SIMPLIFIED_DARK_MODE = 214741472L;
```

从 Android 13（Tiramisu）开始，WebView 通过 `setAlgorithmicDarkeningAllowed()` 支持对网页内容进行算法调暗（algorithmic darkening）。这使得 WebView 能够自动对未原生支持 `prefers-color-scheme` 的网页应用深色主题。

#### User-Agent 简化

```java
@ChangeId
@EnabledAfter(targetSdkVersion = android.os.Build.VERSION_CODES.BAKLAVA)
public static final long ENABLE_USER_AGENT_REDUCTION = 371034303L;
```

对于目标平台为 post-Baklava 的应用，默认 User-Agent 被简化为 `Linux; Android 10; K`，版本号为 `0.0.0`，以减少指纹暴露范围。这遵循了 Chromium 中更广泛的 User-Agent 简化（User-Agent Reduction）倡议。

### 45.5.3 WebViewClient

`WebViewClient` 处理导航事件和错误。应用程序通过 `WebView.setWebViewClient()` 设置它。如果未设置客户端，则默认行为会将 URL 处理委托给系统（通过 `ActivityManager`）。

```
Source: frameworks/base/core/java/android/webkit/WebViewClient.java
```

按生命周期组织的关键回调：

```mermaid
stateDiagram-v2
    [*] --> shouldOverrideUrlLoading : Navigation initiated
    shouldOverrideUrlLoading --> onPageStarted : return false, allow
    shouldOverrideUrlLoading --> [*] : return true, cancel

    onPageStarted --> onLoadResource : For each sub-resource
    onPageStarted --> onPageCommitVisible : Body starts rendering
    onPageCommitVisible --> onPageFinished : Load complete

    onPageStarted --> onReceivedError : Network error
    onPageStarted --> onReceivedHttpError : HTTP 4xx/5xx
    onPageStarted --> onReceivedSslError : SSL error

    onPageFinished --> [*]
```

#### 导航控制

```java
// Modern version (API 24+)
public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
    return shouldOverrideUrlLoading(view, request.getUrl().toString());
}
```

返回 `true` 会取消导航，让应用程序自行处理（例如打开外部浏览器）。返回 `false` 则 WebView 正常继续。

源自源代码的重要注意事项：

- 对于 POST 请求不会调用
- 对于由 `loadUrl()` 发起的导航不会调用
- 可能对子框架和非 HTTP 协议调用

#### 资源拦截

```java
public WebResourceResponse shouldInterceptRequest(WebView view,
        WebResourceRequest request) {
    return null; // Return null to let WebView load normally
}
```

这个强大的回调允许应用程序拦截任何资源请求并返回自定义数据。使用场景包括：

- 提供本地资源以支持离线
- 注入自定义 CSS 或 JavaScript
- 实现自定义缓存策略
- URL 重写

**线程安全说明**：此方法在后台线程（而非 UI 线程）上调用。

#### 错误处理

| 回调 | 触发时机 |
|---|---|
| `onReceivedError(WebView, WebResourceRequest, WebResourceError)` | 网络/DNS/连接失败 |
| `onReceivedHttpError(WebView, WebResourceRequest, WebResourceResponse)` | HTTP 状态码 >= 400 |
| `onReceivedSslError(WebView, SslErrorHandler, SslError)` | SSL 证书错误 |

SSL 错误回调值得特别关注。默认行为是 `handler.cancel()`，这是安全的选择。源代码明确警告：

> 不要提示用户关于 SSL 错误。用户不太可能做出明智的安全决策，而且 WebView 没有提供以有意义方式显示错误详情的 UI。

#### 渲染进程管理

```java
public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
    return false;
}
```

当渲染器进程崩溃或被系统杀死时，此回调通知应用程序。多个 `WebView` 实例可能共享一个渲染器，因此每个受影响的 WebView 都会触发该回调。返回 `false`（默认值）会导致应用程序崩溃；返回 `true` 表示应用程序已处理该情况（例如，通过清理并重新创建 WebView）。

#### 安全浏览

```java
public void onSafeBrowsingHit(WebView view, WebResourceRequest request,
        @SafeBrowsingThreat int threatType, SafeBrowsingResponse callback) {
    callback.showInterstitial(/* allowReporting */ true);
}
```

当安全浏览（Safe Browsing）检测到恶意 URL 时，此回调允许应用程序决定如何响应。威胁类型包括：

| 常量 | 值 | 说明 |
|---|---|---|
| `SAFE_BROWSING_THREAT_UNKNOWN` | 0 | 未知威胁 |
| `SAFE_BROWSING_THREAT_MALWARE` | 1 | 恶意软件 |
| `SAFE_BROWSING_THREAT_PHISHING` | 2 | 钓鱼/欺骗性内容 |
| `SAFE_BROWSING_THREAT_UNWANTED_SOFTWARE` | 3 | 不受欢迎的软件 |
| `SAFE_BROWSING_THREAT_BILLING` | 4 | 计费欺诈（API 29+） |

### 45.5.4 WebChromeClient

`WebChromeClient` 处理浏览器 chrome（chrome）事件——即位于网页内容区域之外的 UI 元素和交互。

```
Source: frameworks/base/core/java/android/webkit/WebChromeClient.java
```

关键回调分类：

#### 页面元数据

| 回调 | 用途 |
|---|---|
| `onProgressChanged(WebView, int)` | 加载进度（0--100） |
| `onReceivedTitle(WebView, String)` | 文档标题改变 |
| `onReceivedIcon(WebView, Bitmap)` | 收到网站图标 |

#### JavaScript 对话框

WebChromeClient 处理 JavaScript 的 `alert()`、`confirm()` 和 `prompt()` 对话框：

```java
public boolean onJsAlert(WebView view, String url, String message, JsResult result) {
    return false; // false = show default dialog
}

public boolean onJsConfirm(WebView view, String url, String message, JsResult result) {
    return false;
}

public boolean onJsPrompt(WebView view, String url, String message,
        String defaultValue, JsPromptResult result) {
    return false;
}
```

返回 `false` 显示默认系统对话框。返回 `true` 则抑制默认对话框，应用程序必须调用 `result.confirm()` 或 `result.cancel()` 来恢复 JavaScript 执行。

如果根本没有设置 `WebChromeClient`，JavaScript 对话框会被静默忽略。

#### 全屏视频

```java
public void onShowCustomView(View view, CustomViewCallback callback) {}
public void onHideCustomView() {}
```

当视频元素进入全屏（例如用户点击全屏按钮）时，WebView 会创建一个包含视频的独立 `View`，并将其传递给 `onShowCustomView()`。应用程序应将该视图添加到一个全屏窗口中。退出全屏时，会调用 `onHideCustomView()`。

#### 窗口管理

```java
public boolean onCreateWindow(WebView view, boolean isDialog,
        boolean isUserGesture, Message resultMsg) {
    return false; // false = don't create window
}
```

当 JavaScript 调用 `window.open()` 时，此回调要求应用程序创建一个新的 WebView。应用程序应检查 `isUserGesture` 以阻止非用户操作发起的弹出窗口。

#### 权限

```java
public void onGeolocationPermissionsShowPrompt(String origin,
        GeolocationPermissions.Callback callback) {}

public void onPermissionRequest(PermissionRequest request) {
    request.deny(); // Default: deny all permissions
}
```

`onPermissionRequest` 回调处理摄像头、麦克风等敏感功能的请求。默认行为是拒绝所有此类请求。

#### 文件选择器

```java
public boolean onShowFileChooser(WebView webView,
        ValueCallback<Uri[]> filePathCallback,
        FileChooserParams fileChooserParams) {
    return false;
}
```

`FileChooserParams` 类定义了文件选择的模式：

| 模式 | 常量 | 说明 |
|---|---|---|
| 打开单个文件 | `MODE_OPEN` | 选择一个已有文件 |
| 打开多个文件 | `MODE_OPEN_MULTIPLE` | 选择多个文件 |
| 打开文件夹 | `MODE_OPEN_FOLDER` | 选择一个目录（文件系统访问 API） |
| 保存 | `MODE_SAVE` | 创建/覆盖一个文件 |

`MODE_OPEN_FOLDER` 和 `MODE_SAVE` 模式是新的文件系统访问 API（File System Access API）支持的一部分，通过 `ENABLE_FILE_SYSTEM_ACCESS` 变更 ID 控制，适用于目标平台为 post-Baklava 的应用。

#### 控制台消息

```java
public boolean onConsoleMessage(ConsoleMessage consoleMessage) {
    onConsoleMessage(consoleMessage.message(), consoleMessage.lineNumber(),
            consoleMessage.sourceId());
    return false;
}
```

JavaScript 的 `console.log()`、`console.warn()` 和 `console.error()` 调用会被转发到此回调，从而使宿主应用程序能够捕获并处理网页控制台输出。

### 45.5.5 JavascriptInterface

`@JavascriptInterface` 注解标记那些应暴露给 WebView 中运行的 JavaScript 的 Java 方法：

```
Source: frameworks/base/core/java/android/webkit/JavascriptInterface.java

@Retention(RetentionPolicy.RUNTIME)
@Target({ElementType.METHOD})
public @interface JavascriptInterface {
}
```

此注解在运行时保留，意味着 WebView 实现可以通过反射发现带有注解的方法。从 API 17 开始，只有带此注解的方法才能从 JavaScript 访问——这是一个关键的安全修复，防止 JavaScript 通过反射调用任意 Java 方法。

使用模式：

```java
class WebAppInterface {
    @JavascriptInterface
    public void showToast(String message) {
        Toast.makeText(context, message, Toast.LENGTH_SHORT).show();
    }
}

webView.addJavascriptInterface(new WebAppInterface(), "Android");
// JavaScript can now call: Android.showToast("Hello from JS!")
```

`WebView.addJavascriptInterface()` 源代码中记录的安全注意事项：

1. Java 对象暴露给 WebView 中的**所有框架**，包括第三方 iframe。无法将其限制在特定来源。

2. JavaScript 在**私有后台线程**（而非 UI 线程）上调用 Java 方法。线程安全由开发者负责。

3. 对于目标平台为 API 17+ 的应用，只有带 `@JavascriptInterface` 注解的方法可访问。对于较旧的应用，所有公共方法（包括从 `Object` 继承的）都会暴露，这允许通过 `getClass().forName(...)` 执行任意代码。

4. JavaScript 永远不能访问 Java 对象的字段（只能访问方法）。

### 45.5.6 Web 消息 API（Web Messaging API）

WebView 还支持 HTML5 MessageChannel API 进行结构化通信：

```java
// Create a message channel
WebMessagePort[] ports = webView.createWebMessageChannel();

// Send one port to the web page
webView.postMessageToMainFrame(
    new WebMessage("init", new WebMessagePort[]{ports[1]}),
    Uri.parse("https://example.com"));

// Receive messages from the web page
ports[0].setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
    public void onMessage(WebMessagePort port, WebMessage message) {
        // Handle message from JS
    }
});
```

与 `addJavascriptInterface` 相比，这是一种更结构化、更安全的替代方案，因为消息可以被验证，并且通道端点受到显式控制。

### 45.5.7 WebResourceRequest 和 WebResourceResponse

`WebResourceRequest` 类提供有关传入资源请求的详细信息，在 `WebViewClient.shouldInterceptRequest()` 和 `WebViewClient.shouldOverrideUrlLoading()` 中使用：

```java
public interface WebResourceRequest {
    Uri getUrl();                        // The request URL
    boolean isForMainFrame();            // true if this is the main frame
    boolean isRedirect();                // true if this is a redirect
    boolean hasGesture();                // true if initiated by user gesture
    String getMethod();                  // HTTP method (GET, POST, etc.)
    Map<String, String> getRequestHeaders(); // HTTP request headers
}
```

`WebResourceResponse` 允许应用程序为拦截的请求提供自定义响应：

```java
WebResourceResponse response = new WebResourceResponse(
    "text/html",           // MIME type
    "UTF-8",               // encoding
    new ByteArrayInputStream(htmlBytes)  // data stream
);
response.setStatusCodeAndReasonPhrase(200, "OK");
response.setResponseHeaders(Map.of(
    "Cache-Control", "max-age=3600",
    "Content-Type", "text/html; charset=UTF-8"
));
```

这实现了强大的模式：

1. **离线优先**：当网络不可用时提供缓存内容
2. **资源加载**：通过类似 HTTP 的 URL 提供本地资源以符合同源策略
3. **内容过滤**：阻止或替换特定资源（广告、跟踪器）
4. **URL 重写**：透明地将请求重定向到不同的服务器

#### 错误类型与错误码

`WebViewClient` 为资源加载失败定义了一套全面的错误码：

| 常量 | 值 | 说明 |
|---|---|---|
| `ERROR_UNKNOWN` | -1 | 通用错误 |
| `ERROR_HOST_LOOKUP` | -2 | DNS 解析失败 |
| `ERROR_UNSUPPORTED_AUTH_SCHEME` | -3 | 不支持的认证方案 |
| `ERROR_AUTHENTICATION` | -4 | 服务器认证失败 |
| `ERROR_PROXY_AUTHENTICATION` | -5 | 代理认证失败 |
| `ERROR_CONNECT` | -6 | 连接服务器失败 |
| `ERROR_IO` | -7 | 读/写错误 |
| `ERROR_TIMEOUT` | -8 | 连接超时 |
| `ERROR_REDIRECT_LOOP` | -9 | 重定向次数过多 |
| `ERROR_UNSUPPORTED_SCHEME` | -10 | 不支持的 URI 方案 |
| `ERROR_FAILED_SSL_HANDSHAKE` | -11 | SSL 握手失败 |
| `ERROR_BAD_URL` | -12 | 格式错误的 URL |
| `ERROR_FILE` | -13 | 通用文件错误 |
| `ERROR_FILE_NOT_FOUND` | -14 | 文件未找到 |
| `ERROR_TOO_MANY_REQUESTS` | -15 | 请求次数过多 |
| `ERROR_UNSAFE_RESOURCE` | -16 | 被安全浏览阻止 |

### 45.5.8 WebView 生命周期最佳实践

正确的生命周期管理对于 WebView 应用程序至关重要。框架文档和源代码揭示了几个模式：

```mermaid
stateDiagram-v2
    [*] --> Created : new WebView with context
    Created --> Configured : setWebViewClient, getSettings
    Configured --> Loading : loadUrl
    Loading --> Active : onPageFinished
    Active --> Paused : onPause
    Paused --> Active : onResume
    Active --> Destroyed : destroy
    Paused --> Destroyed : destroy
    Destroyed --> [*]

    Active --> Loading : loadUrl / reload
    Loading --> Loading : Sub-resource loads

    note right of Destroyed
        Must remove from view
        hierarchy BEFORE calling
        destroy()
    end note
```

关键生命周期规则：

1. **仅在 UI 线程上创建**：WebView 必须在带有 Looper 的线程（通常是主线程）上创建。构造函数存储 `Looper.myLooper()` 并对所有后续调用强制线程关联。

2. **后台时暂停**：当 Activity 进入后台时调用 `onPause()` 以减少功耗。这会暂停动画和地理定位，但不会暂停 JavaScript 定时器。

3. **全局暂停定时器**：调用 `pauseTimers()` 可停止所有 WebView 实例中的所有 JavaScript 定时器。这是一个全局操作，应在整个应用程序进入后台时使用。

4. **正确销毁**：在调用 `destroy()` 之前，将 WebView 从其父视图中移除。`destroy()` 之后，不得再调用 WebView 上的任何其他方法。

5. **处理进程死亡**：渲染器进程可能随时被系统杀死（尤其是在内存压力下）。应用程序必须处理 `onRenderProcessGone()` 以避免崩溃。

### 45.5.9 CookieManager

`CookieManager` 单例管理进程中所有 `WebView` 实例的 Cookie：

```
Source: frameworks/base/core/java/android/webkit/CookieManager.java
```

```java
// Get the singleton
CookieManager cookieManager = CookieManager.getInstance();

// Set a cookie
cookieManager.setCookie("https://example.com", "key=value; Max-Age=3600");

// Get cookies
String cookies = cookieManager.getCookie("https://example.com");

// Third-party cookie control (per WebView)
cookieManager.setAcceptThirdPartyCookies(webView, false);

// Flush to persistent storage
cookieManager.flush();
```

第三方 Cookie 策略默认值：

- 目标平台为 KitKat（API 19）或更低的应用：**允许**第三方 Cookie
- 目标平台为 Lollipop（API 21）或更高的应用：**阻止**第三方 Cookie

### 45.5.10 WebViewRenderProcess 与 WebViewRenderProcessClient

这些类提供对渲染器进程的程序化控制：

```
Source: frameworks/base/core/java/android/webkit/WebViewRenderProcess.java
Source: frameworks/base/core/java/android/webkit/WebViewRenderProcessClient.java
```

**WebViewRenderProcess** 提供终止渲染器的句柄：

```java
public abstract boolean terminate();
```

**WebViewRenderProcessClient** 接收无响应通知：

```java
public abstract void onRenderProcessUnresponsive(
        @NonNull WebView view, @Nullable WebViewRenderProcess renderer);

public abstract void onRenderProcessResponsive(
        @NonNull WebView view, @Nullable WebViewRenderProcess renderer);
```

如果渲染器未能在合理时间内处理输入事件或导航，则无响应检测器会触发。只要渲染器保持无响应，回调将以至少 5 秒的最小间隔重复。

---
## 45.6 Chromium 集成

### 45.6.1 内容层（Content Layer）

WebView 使用 Chromium 的 **内容层（content layer）**——这是一套位于平台特定壳层之上、Chrome 浏览器 UI 之下的公共嵌入 API。内容层提供：

- 页面导航与加载
- Blink 渲染引擎（HTML、CSS、布局）
- V8 JavaScript 引擎
- 网络栈（Chromium 自身的网络栈，而非 Android 的 `HttpURLConnection`）
- 用于 GPU 加速渲染的合成器（Compositor）
- 用于进程间通信的 Mojo IPC

```mermaid
graph TB
    subgraph "Chrome Browser"
        CHROME_UI["Chrome UI Layer"]
        CHROME_UI --> CONTENT
    end

    subgraph "WebView"
        AW["Android WebView<br/>(aw/ layer)"]
        AW --> CONTENT
    end

    subgraph "Content Layer (shared)"
        CONTENT["content/"]
        CONTENT --> BLINK["Blink<br/>(third_party/blink)"]
        CONTENT --> V8_ENG["V8<br/>(v8/)"]
        CONTENT --> NET["Network Stack<br/>(net/)"]
        CONTENT --> CC["Compositor<br/>(cc/)"]
        CONTENT --> MOJO["Mojo IPC<br/>(mojo/)"]
    end

    style CONTENT fill:#4a9eff,color:#fff
    style AW fill:#51cf66,color:#fff
```

Chromium 源代码树中的 `aw/`（Android WebView）层将内容 API 适配为 Android 的 WebView 契约。它实现了 `WebViewProvider`，处理绘制函子（draw functor）集成，管理 WebView 特定的合成器模式，并将 Android 的 `WebSettings` 桥接到 Chromium 的内部内容设置。

### 45.6.2 GPU 进程与硬件加速

WebView 的 GPU 集成在 Chromium 嵌入器中是独一无二的，因为它必须共享应用程序的 GPU 上下文。与拥有自己 GPU 进程的 Chrome 不同，WebView 挂接到 Android 的 `RenderThread`：

```mermaid
sequenceDiagram
    participant UI as UI Thread
    participant RT as RenderThread
    participant CF as Chromium Functor
    participant GPU as GPU Driver

    UI->>UI: WebView.onDraw(canvas)
    UI->>RT: Record drawWebViewFunctor(functor)

    RT->>CF: AwDrawFn_OnDraw(functor, draw_params)
    CF->>CF: Chromium compositor generates GL commands
    CF->>GPU: glDrawArrays(), glTexImage2D(), etc.
    GPU-->>RT: Frame complete
```

绘制函子（`AwDrawFn_CreateFunctor` / `AwDrawFn_OnDraw`）是一个通过 `WebViewDelegate.drawWebViewFunctor()` 注册的原生回调。这避免了单独 GPU 进程的开销，并允许 WebView 内容与原生 Android 视图在同一遍合成中完成合成。

### 45.6.3 渲染器进程沙箱化

渲染器进程运行在受限制的沙箱中，具有多层隔离：

1. **UID 隔离**：每个渲染器从 `FIRST_ISOLATED_UID` 范围获得一个隔离的 UID，防止访问其他应用的数据。

2. **SELinux 策略**：渲染器在 `webview_zygote` SELinux 上下文下运行，限制了文件系统访问、网络操作和系统调用。

3. **seccomp-bpf**：一个 BPF 过滤器限制渲染器可以发出的系统调用集合，阻止危险的调用如 `mount`、`reboot`、`ptrace` 等。

4. **进程能力（Process capabilities）**：渲染器在启动后丢弃所有 Linux 能力。

5. **命名空间隔离**：渲染器使用独立的 PID 和网络命名空间（在支持的内核上），进一步限制其对系统的视图。

```mermaid
graph TB
    subgraph "Sandbox Layers"
        direction TB
        L1["UID Isolation<br/>(isolated_app UID)"]
        L2["SELinux MAC<br/>(webview_zygote context)"]
        L3["seccomp-bpf<br/>(syscall filter)"]
        L4["Capability Dropping<br/>(no caps after init)"]
        L5["Namespace Isolation<br/>(PID, network)"]
        L1 --- L2 --- L3 --- L4 --- L5
    end

    RENDERER["Renderer Process<br/>(Blink + V8)"] --> L1

    style RENDERER fill:#ff6b6b,color:#fff
    style L1 fill:#ffd43b,color:#000
    style L2 fill:#ffd43b,color:#000
    style L3 fill:#ffd43b,color:#000
    style L4 fill:#ffd43b,color:#000
    style L5 fill:#ffd43b,color:#000
```

### 45.6.4 网络栈

WebView 使用 Chromium 自身的网络栈而非 Android 的。这提供了：

- HTTP/2 和 HTTP/3（QUIC）支持
- 连接池与多路复用
- TLS 1.3 以及 Chromium 自身的证书验证
- 与 Cronet 兼容的网络 API
- 存储在 Chromium cookie 数据库中的 Cookie

网络栈运行在浏览器（应用）进程中，而非渲染器。这意味着来自 Web 内容的网络请求会通过 Mojo IPC 边界从渲染器到达浏览器，在浏览器进程中执行，然后返回响应。

### 45.6.5 Mojo IPC

浏览器与渲染器进程之间的通信使用 Chromium 的 **Mojo** IPC 框架。Mojo 提供：

- 类型化消息接口（在 `.mojom` 文件中定义）
- 用于大数据传输的共享内存区域
- 用于流式传输的数据管道
- 基于能力的安全性（接口句柄不可伪造）

WebView 使用的关键 Mojo 接口包括：

| 接口 | 方向 | 用途 |
|---|---|---|
| `blink.mojom.LocalFrame` | 浏览器 -> 渲染器 | 帧管理 |
| `blink.mojom.FrameHost` | 渲染器 -> 浏览器 | 导航请求 |
| `content.mojom.Renderer` | 浏览器 -> 渲染器 | 进程控制 |
| `network.mojom.URLLoader` | 任一方向 | 资源加载 |

### 45.6.6 V8 JavaScript 引擎集成

WebView 使用随 Chromium 一起发布的 V8 JavaScript 引擎。V8 运行在渲染器进程中，并提供：

- **JIT 编译**：V8 在运行时使用其 TurboFan 优化编译器将 JavaScript 编译为优化后的机器码。在 WebView 中，JIT 默认启用，但渲染器沙箱限制了可执行页面的内存映射，以防止 JIT 喷射攻击。

- **垃圾回收**：V8 的 Orinoco 垃圾回收器使用并发与并行回收策略，以最小化网页交互期间的暂停时间。

- **WebAssembly 支持**：V8 包含一个 WebAssembly（Wasm）引擎，能够以接近原生的性能执行编译后的 Wasm 模块。

- **每帧隔离（Isolate-per-frame）**：当站点隔离（site isolation）激活时，每个帧（主帧和 iframe）拥有自己的 V8 隔离区，确保来自不同源的 JavaScript 无法共享内存。

JavaScript 到 Java 的桥接（通过 `addJavascriptInterface()`）跨越两次进程边界：首先通过 Mojo IPC 从渲染器中的 V8 到浏览器进程，然后通过 JNI 从 Chromium 浏览器端代码到 Java 桥接对象。

```mermaid
sequenceDiagram
    participant JS as JavaScript (V8)
    participant BLINK as Blink (Renderer)
    participant MOJO as Mojo IPC
    participant BROWSER as Browser Process
    participant JNI as JNI Bridge
    participant JAVA as Java Object

    JS->>BLINK: Call injectedObject.method()
    BLINK->>MOJO: Serialize call parameters
    MOJO->>BROWSER: Transfer message
    BROWSER->>JNI: Find annotated method
    JNI->>JAVA: Invoke method()
    JAVA-->>JNI: Return value
    JNI-->>BROWSER: Convert to Chromium type
    BROWSER-->>MOJO: Serialize response
    MOJO-->>BLINK: Transfer response
    BLINK-->>JS: Return value to JavaScript
```

### 45.6.7 WebView 模式下的合成器架构

WebView 的合成器运行方式与 Chrome 不同。在 Chrome 中，合成器运行在专用的 GPU 进程中，独立生成帧。在 WebView 中，合成器必须与 Android 的 `RenderThread` 集成：

```mermaid
graph TB
    subgraph "UI Thread"
        ONDRAW["WebView.onDraw()"]
        RECORD["Record GL functor<br/>into DisplayList"]
        ONDRAW --> RECORD
    end

    subgraph "RenderThread"
        PLAYBACK["Playback DisplayList"]
        INVOKE["Invoke AwDrawFn"]
        COMPOSE["Chromium Compositor<br/>(cc/ layer)"]
        RASTER["Rasterize tiles"]
        PLAYBACK --> INVOKE
        INVOKE --> COMPOSE
        COMPOSE --> RASTER
    end

    subgraph "Renderer Process"
        LAYOUT["Blink Layout"]
        PAINT["Blink Paint"]
        COMMIT["Compositor Commit"]
        LAYOUT --> PAINT --> COMMIT
    end

    RECORD -->|"Hardware-accelerated<br/>rendering pipeline"| PLAYBACK
    COMMIT -->|"Shared memory<br/>(compositor frames)"| COMPOSE

    style COMPOSE fill:#4a9eff,color:#fff
```

这种架构意味着：

1. Blink 渲染器计算布局和绘制操作，生成一个合成器帧（一个包含其内容的层树）。

2. 合成器帧通过共享内存传输到浏览器进程。

3. 在下一个 `RenderThread` 帧上，绘制函子被调用，Chromium 合成器将帧的图块（tiles）光栅化到应用 GPU 上下文中。

4. 结果与同一 GPU 遍中的其他 Android 视图一同合成。

这在 Chromium 术语中称为 **“同步合成器（synchronous compositor）”** 模式，因为合成器必须与 Android 的 `RenderThread` 节奏同步，而不是按照自己的时间线运行。

### 45.6.8 线程模型

WebView 在应用进程内使用多个线程：

| 线程 | 角色 |
|---|---|
| UI 线程（主线程） | Android 生命周期、WebView API 调用、Chromium 浏览器主线程 |
| IO 线程 | 网络 I/O、IPC 消息分发 |
| RenderThread | 硬件加速渲染、合成器 |
| ThreadPool 工作者 | 后台任务、DNS 预取、文件 I/O |
| Java 桥接线程 | `@JavascriptInterface` 方法执行 |

UI 线程同时担任 Android 主线程和 Chromium 浏览器主线程的双重角色。这是一个关键的约束：浏览器主线程上长时间运行的 Chromium 操作可能导致 Android 应用程序出现 ANR。Chromium 代码的设计避免了阻塞主线程，但包含大量帧的复杂页面加载仍可能引起卡顿。

### 45.6.9 Service Worker 支持

WebView 通过 `ServiceWorkerController` 和 `ServiceWorkerClient` 类支持 Service Worker：

```java
ServiceWorkerController swController = ServiceWorkerController.getInstance();
swController.setServiceWorkerClient(new ServiceWorkerClient() {
    @Override
    public WebResourceResponse shouldInterceptRequest(WebResourceRequest request) {
        // Intercept service worker requests
        return null; // null = let WebView handle normally
    }
});

ServiceWorkerWebSettings swSettings = swController.getServiceWorkerWebSettings();
swSettings.setAllowContentAccess(true);
swSettings.setCacheMode(WebSettings.LOAD_DEFAULT);
```

Service Worker 运行在渲染器进程中，可以拦截网络请求，从而为嵌入在 WebView 中的 Web 应用程序提供离线支持和推送通知。

### 45.6.10 WebView 与 Chrome 的关键区别

尽管 WebView 和 Chrome 共享相同的 Chromium 代码库，但在行为上存在显著差异：

| 方面 | Chrome | WebView |
|---|---|---|
| 进程模型 | 独立的 GPU 进程 | 共享的应用 GPU 线程 |
| 合成器 | 异步 | 同步（与 RenderThread 绑定） |
| 浏览器 UI | 完整的 Chrome UI | 无浏览器 UI（应用提供 UI） |
| 导航 | 完整的地址栏、标签页 | 由应用代码控制 |
| 扩展 | 支持 | 不支持 |
| DevTools | 内置 | 需要显式启用 |
| 安全浏览（Safe Browsing） | 始终开启 | 默认开启，可禁用 |
| Cookie 存储 | Chrome 配置文件 | 每个应用的 WebView 数据目录 |
| 自动填充 | Chrome 的自动填充 | Android 平台自动填充 |
| 下载处理 | Chrome 的下载管理器 | `DownloadListener` 回调给应用 |
| 多用户配置 | 支持 | 每个数据目录单个配置 |
## 45.7 WebView 与安全

### 45.7.1 同源策略（Same-Origin Policy）

WebView 强制执行标准的 Web 同源策略：来自一个源的脚本无法访问不同源的资源或 DOM。源由元组 (scheme, host, port) 定义。

针对 Android WebView 的特殊注意事项：

- 通过 `loadData()` 加载的内容的源为 `"null"`——它无法访问任何其他源的资源。源代码文档明确警告：

  > 应用程序或 WebView 内运行的任何 JavaScript 代码都不得将此视为受信任的来源，因为恶意内容也可以创建具有 null 源的帧。

- 通过 `loadDataWithBaseURL()` 加载的内容（使用 HTTP/HTTPS 基础 URL）会获得该 URL 的源，从而实现有意义的同源检测。

- `file://` URL 共享同一个源，这就是为什么对于以 API 30+ 为目标的应用程序，`setAllowFileAccess(false)` 是安全的默认设置。

### 45.7.2 混合内容处理（Mixed Content Handling）

WebView 提供三种模式来处理混合内容（从 HTTPS 页面加载的 HTTP 资源）：

```java
// Most secure: block all mixed content
webSettings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);

// Least secure: allow all mixed content
webSettings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);

// Browser-compatible: block some, allow others
webSettings.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
```

对于安全敏感的应用程序，建议使用 `MIXED_CONTENT_NEVER_ALLOW`。`MIXED_CONTENT_COMPATIBILITY_MODE` 遵循 Chromium 不断演变的策略，该策略越来越多地默认阻止混合内容。

### 45.7.3 安全浏览（Safe Browsing）

WebView 集成了 Google 安全浏览功能，以保护用户免受恶意网站的侵害。安全浏览系统会对照定期更新的已知威胁数据库检查 URL。

```mermaid
sequenceDiagram
    participant WV as WebView
    participant SB as Safe Browsing Database
    participant APP as WebViewClient

    WV->>SB: Check URL hash prefix
    alt URL is safe
        SB-->>WV: No match
        WV->>WV: Proceed with load
    else URL matches threat
        SB-->>WV: Threat detected
        WV->>APP: onSafeBrowsingHit(request, threatType, callback)
        alt App handles
            APP->>WV: callback.proceed(report)
            Note over WV: Load proceeds (user risk)
        else Default behavior
            APP->>WV: callback.showInterstitial(true)
            Note over WV: Show warning page
        end
    end
```

安全浏览默认启用。应用程序可以：

- 通过 `WebSettings.setSafeBrowsingEnabled(false)` 禁用它
- 通过 `WebView.setSafeBrowsingWhitelist()` 将特定主机加入白名单
- 通过 `WebViewClient.onSafeBrowsingHit()` 自定义处理威胁
- 通过 `WebView.getSafeBrowsingPrivacyPolicyUrl()` 链接到隐私政策

从 WebView 版本 122.0.6174.0 开始，安全浏览初始化是自动的。先前必需的 `WebView.startSafeBrowsing()` 调用现已弃用且无操作。

### 45.7.4 SSL/TLS 安全

WebView 使用 Chromium 的 TLS 实现，提供：

- TLS 1.2 和 1.3 支持
- 证书透明度（Certificate Transparency）强制执行
- HSTS（HTTP 严格传输安全）预加载列表
- OCSP 装订（OCSP stapling）
- 强密码套件选择

当发生 SSL 错误时，将调用 `WebViewClient.onReceivedSslError()` 回调。默认行为是取消加载：

```java
public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
    handler.cancel(); // Secure default: reject
}
```

客户端证书认证通过 `onReceivedClientCertRequest()` 处理，默认会取消（不发送客户端证书）：

```java
public void onReceivedClientCertRequest(WebView view, ClientCertRequest request) {
    request.cancel(); // Default: no client cert
}
```

### 45.7.5 JavaScript 桥接安全（JavaScript Bridge Security）

`addJavascriptInterface()` 机制历史上一直是安全漏洞的来源。关键缓解措施：

1. **`@JavascriptInterface` 注解要求（API 17+）**：只有带注解的方法才会暴露，防止基于反射的攻击。

2. **特权进程排除**：WebView 拒绝在 system_server、phone、NFC、Bluetooth 或 root 进程中加载。

3. **源盲目性警告**：注入的对象可从所有帧访问，包括跨源 iframe。应用程序不得假设调用帧是受信任的。

4. **线程隔离**：JavaScript 对 Java 对象的调用在私有后台线程上执行，而不是 UI 线程。这防止了 UI 线程阻塞，但需要线程安全的实现。

### 45.7.6 文件访问控制（File Access Controls）

WebView 提供对本地文件访问的精细控制：

| 设置 | 默认值 (API < 30) | 默认值 (API >= 30) |
|---|---|---|
| `setAllowFileAccess()` | `true` | `false` |
| `setAllowContentAccess()` | `true` | `true` |
| `setAllowFileAccessFromFileURLs()` | `false` (API 16+) | `false` |
| `setAllowUniversalAccessFromFileURLs()` | `false` (API 16+) | `false` |

源代码中的建议很明确：

> 应用程序不应在 WebView 中打开来自任何外部源的 file:// URL。建议始终使用 `androidx.webkit.WebViewAssetLoader` 通过 http(s):// 方案访问包括 assets 和 resources 在内的文件，而不是使用 file:// URL。

文件方案 cookie 也默认禁用且已弃用：

```java
@Deprecated
public static void setAcceptFileSchemeCookies(boolean accept) {
    getInstance().setAcceptFileSchemeCookiesImpl(accept);
}
```

### 45.7.7 内容安全策略集成（Content Security Policy Integration）

WebView 遵守网页设置的内容安全策略（Content Security Policy，CSP）头部和 meta 标签。CSP 通过指定允许哪些内容来源提供了额外防御层。例如：

```
Content-Security-Policy: default-src 'self'; script-src 'self' https://cdn.example.com
```

这指示 WebView 仅执行来自页面自身源或指定 CDN 的脚本。CSP 违规通过 `WebChromeClient` 中的 `onConsoleMessage()` 回调报告。

在嵌入不受信任的 Web 内容时，应用程序应验证加载的页面具有适当的 CSP 头部。但是，CSP 由渲染器强制执行，并由 Web 内容控制——嵌入应用程序不能为通过 `loadUrl()` 加载的第三方内容注入 CSP 头部。

### 45.7.8 网络安全配置（Network Security Configuration）

Android 的网络安全配置（Network Security Configuration，NSC）适用于 WebView 的网络栈。应用程序可以通过其 `network_security_config.xml` 自定义信任锚点、证书固定和明文流量策略：

```xml
<?xml version="1.0" encoding="utf-8"?>
<network-security-config>
    <domain-config>
        <domain includeSubdomains="true">example.com</domain>
        <pin-set expiration="2025-12-31">
            <pin digest="SHA-256">base64_encoded_hash=</pin>
        </pin-set>
    </domain-config>
    <base-config cleartextTrafficPermitted="false" />
</network-security-config>
```

当 `cleartextTrafficPermitted` 为 `false` 时，WebView 会阻止所有 HTTP（非 HTTPS）请求。除了 Chromium 内置的证书验证外，WebView 连接也会强制执行 NSC 中声明的证书固定。

### 45.7.9 数据目录隔离（Data Directory Isolation）

WebView 支持多进程应用程序的数据目录隔离。必须在创建任何 WebView 之前调用 `WebViewFactory.setDataDirectorySuffix()` 方法：

```java
// In Application.onCreate(), before any WebView creation
WebView.setDataDirectorySuffix("process_name");
```

这对于在多个进程中使用 WebView 的应用程序至关重要。如果没有唯一的后缀，多个进程将争夺相同的 data 目录（cookie、缓存、本地存储），可能导致数据损坏。实现会验证后缀以防止路径遍历：

```java
static void setDataDirectorySuffix(String suffix) {
    synchronized (sProviderLock) {
        if (sProviderInstance != null) {
            throw new IllegalStateException(
                    "Can't set data directory suffix: WebView already initialized");
        }
        if (suffix.indexOf(File.separatorChar) >= 0) {
            throw new IllegalArgumentException("Suffix " + suffix
                                               + " contains a path separator");
        }
        sDataDirectorySuffix = suffix;
    }
}
```

### 45.7.10 渲染器优先级策略（Renderer Priority Policy）

应用程序可以影响系统回收渲染器进程内存的积极程度：

```java
// Keep the renderer alive even when WebView is not visible
webView.setRendererPriorityPolicy(
    WebView.RENDERER_PRIORITY_IMPORTANT,
    false /* waivedWhenNotVisible */);

// Allow the system to kill the renderer when WebView is not visible
webView.setRendererPriorityPolicy(
    WebView.RENDERER_PRIORITY_BOUND,
    true /* waivedWhenNotVisible */);
```

优先级级别：

| 优先级 | 常量 | 行为 |
|---|---|---|
| 重要 | `RENDERER_PRIORITY_IMPORTANT` | 渲染器被视为前台服务 |
| 绑定 | `RENDERER_PRIORITY_BOUND` | 渲染器被视为绑定服务 |
| 放弃 | `RENDERER_PRIORITY_WAIVED` | 渲染器优先级低，容易被杀死 |

当 `waivedWhenNotVisible` 为 `true` 时，每当 WebView 未附加到窗口或不可见时，优先级会降至 `WAIVED`，从而允许系统更积极地回收后台 WebView 的内存。

### 45.7.11 WebView 禁用（WebView Disabling）

框架提供了一种在进程中完全禁用 WebView 的机制：

```java
static void disableWebView() {
    synchronized (sProviderLock) {
        if (sProviderInstance != null) {
            throw new IllegalStateException(
                    "Can't disable WebView: WebView already initialized");
        }
        sWebViewDisabled = true;
    }
}
```

禁用后，任何后续创建 WebView 的尝试都会抛出 `IllegalStateException`。这被那些不应该加载 Web 内容的系统组件（出于安全隔离目的）使用，以确保 WebView 不会被意外触发。

### 45.7.12 特性检测（Feature Detection）

在尝试使用 WebView 之前，应用程序应验证设备是否支持它：

```java
static boolean isWebViewSupported() {
    if (sWebViewSupported == null) {
        sWebViewSupported = AppGlobals.getInitialApplication().getPackageManager()
                .hasSystemFeature(PackageManager.FEATURE_WEBVIEW);
    }
    return sWebViewSupported;
}
```

某些 Android 设备（尤其是嵌入式/IoT 设备、不支持浏览器的 Android Automotive 或 Android Things）可能不包含 WebView 实现。在此类设备上尝试创建 WebView 会抛出 `UnsupportedOperationException`。

---
## 45.8 WebView 调试（WebView Debugging）

### 45.8.1 启用远程调试（Enabling Remote Debugging）

WebView 支持 Chrome DevTools 远程调试。通过编程方式启用：

```java
WebView.setWebContentsDebuggingEnabled(true);
```

此静态方法委托给提供者：

```java
public static void setWebContentsDebuggingEnabled(boolean enabled) {
    getFactory().getStatics().setWebContentsDebuggingEnabled(enabled);
}
```

启用后，WebView 会打开一个 Unix 域套接字（Unix domain socket），Chrome DevTools 协议（CDP）客户端可以连接。

### 45.8.2 chrome://inspect

主要的调试工作流程：

1. 在应用中启用调试（通过上述 API 调用，或应用的清单文件声明了 `android:debuggable="true"`）。

2. 通过 USB 连接设备并启用 USB 调试。

3. 在开发机器的 Chrome 浏览器中打开 `chrome://inspect`。

4. WebView 实例会显示在设备列表下。

5. 点击“检查（inspect）”即可为 WebView 打开完整的 DevTools 窗口。

```mermaid
graph LR
    subgraph "Android Device"
        APP["App with WebView"]
        ADB["ADB Daemon"]
        APP -->|Unix socket| ADB
    end

    subgraph "Development Machine"
        CHROME["Chrome Browser"]
        DEVTOOLS["DevTools<br/>(chrome://inspect)"]
        CHROME --> DEVTOOLS
    end

    ADB <-->|"USB / WiFi ADB"| CHROME

    style DEVTOOLS fill:#4a9eff,color:#fff
```

### 45.8.3 DevTools 功能（DevTools Capabilities）

连接后，可使用完整的 Chrome DevTools 套件：

| 面板（Panel） | 功能（Capabilities） |
|---|---|
| Elements | 检查并修改 DOM 和 CSS |
| Console | 执行 JavaScript，查看控制台输出 |
| Sources | 设置断点，单步执行 JavaScript |
| Network | 监控所有网络请求和响应 |
| Performance | 录制并分析渲染性能 |
| Memory | 堆快照，分配分析 |
| Application | 检查 Cookie、Local Storage、IndexedDB |
| Security | 查看证书详情、混合内容 |

### 45.8.4 控制台消息转发（Console Message Forwarding）

即使未连接 DevTools，也可以通过 `WebChromeClient.onConsoleMessage()` 捕获 JavaScript 控制台消息：

```java
webView.setWebChromeClient(new WebChromeClient() {
    @Override
    public boolean onConsoleMessage(ConsoleMessage consoleMessage) {
        Log.d("WebView", consoleMessage.message()
                + " -- From line " + consoleMessage.lineNumber()
                + " of " + consoleMessage.sourceId());
        return true; // Message handled
    }
});
```

`ConsoleMessage` 包含：

- 消息文本
- 源文件 ID
- 行号
- 消息级别（DEBUG、ERROR、LOG、TIP、WARNING）

### 45.8.5 TracingController

为了进行性能分析，WebView 提供了 `TracingController` API，它与 Chromium 的跟踪基础设施集成：

```
Source: frameworks/base/core/java/android/webkit/TracingController.java
```

```java
TracingController tracingController = TracingController.getInstance();

// Start tracing
tracingController.start(new TracingConfig.Builder()
        .addCategories(TracingConfig.CATEGORIES_WEB_DEVELOPER)
        .build());

// ... perform operations ...

// Stop and collect trace data
tracingController.stop(new FileOutputStream("trace.json"),
        Executors.newSingleThreadExecutor());
```

跟踪输出采用 Chromium 的 JSON 跟踪格式，可加载到以下工具中：

- Chrome 浏览器中的 `chrome://tracing`
- Perfetto UI（https://ui.perfetto.dev）
- Android Studio Profiler

`TracingConfig` 支持多种类别预设：

- `CATEGORIES_NONE` — 无类别
- `CATEGORIES_ALL` — 所有类别
- `CATEGORIES_ANDROID_WEBVIEW` — WebView 专用类别
- `CATEGORIES_WEB_DEVELOPER` — 对 Web 开发者有用的类别
- `CATEGORIES_INPUT_LATENCY` — 输入事件处理类别
- `CATEGORIES_RENDERING` — 渲染管线类别
- `CATEGORIES_JAVASCRIPT_AND_RENDERING` — JavaScript 与渲染结合类别

跟踪系统还通过 `WebViewDelegate` 与 Android 的 systrace 集成：

```java
public boolean isTraceTagEnabled() {
    return Trace.isTagEnabled(Trace.TRACE_TAG_WEBVIEW);
}
```

### 45.8.6 崩溃诊断（Crash Diagnostics）

当渲染器进程崩溃时，应用程序通过 `RenderProcessGoneDetail` 接收相关信息：

```
Source: frameworks/base/core/java/android/webkit/RenderProcessGoneDetail.java
```

```java
public abstract boolean didCrash();          // true = crash, false = killed by system
public abstract int rendererPriorityAtExit(); // Priority at time of exit
```

为了测试崩溃处理，特殊 URL `chrome://crash` 会触发一次故意的渲染器崩溃。
## 45.9 Android 17 中的 WebView

Android 17 并未重写前几节所述的 WebView 架构，但进行了四项值得关注的针对性更改：为更新服务启动了一个 APEX 壳、第二代更新服务实现全面上线、移除了线程检查兼容性逃生舱，以及为文本选择菜单添加了一个新的 OEM 挂钩。本节将逐一介绍这些更改，并基于 17 源码进行说明。

### 45.9.1 WebViewBootstrap APEX 壳

最引人注目的结构变化是 `com.android.webview.bootstrap`，一个在 `packages/modules/WebViewBootstrap/` 下定义的新启动 APEX。它是一个 Mainline 风格的壳，其目的是让 WebView 的**提供者选择（provider-selection）**逻辑能够独立于平台映像进行发布和更新，就像 Tethering、ART 和其他 Mainline 模块一样。

```
Source: packages/modules/WebViewBootstrap/apex/Android.bp
Source: packages/modules/WebViewBootstrap/apex/manifest.json
```

需要区分两个概念：

- **WebView 提供者（WebView provider）**（基于 Chromium 的实现 APK，例如 `com.google.android.webview`）本身已经是可独立更新的。这一点未变。
- **提供者选择机制（provider-selection machinery）**——`WebViewUpdateService`、其 `WebViewUpdateServiceImpl2` 选择逻辑、`WebViewUpdateManager` 客户端包装器，以及 `IWebViewUpdateService` Binder 接口——才是引导 APEX 准备承载的内容。将此代码移至模块中，使得选择策略及其客户端 API 无需完整 OS 更新即可演进。

该 APEX 使用共享的 `v-launched-apex-module` default 构建，标记为在 V（Android 15 / VanillaIceCream）周期启动（即可加载）且向前延续的模块。

```
Source: packages/modules/WebViewBootstrap/apex/Android.bp (apex "com.android.webview.bootstrap", defaults: ["v-launched-apex-module"])
Source: packages/modules/common/sdk/Android.bp (v-launched-apex-module default)
```

该模块由发布标志（release flag）控制，在 AOSP 中**默认关闭**。`base_system.mk` 构建逻辑仅在 `RELEASE_USE_WEBVIEW_BOOTSTRAP_MODULE` 为 `true` 时将 APEX 添加到映像中，而该标志的声明值为 `false`。

```
Source: build/make/target/product/base_system.mk (RELEASE_USE_WEBVIEW_BOOTSTRAP_MODULE guard)
Source: build/release/flag_declarations/RELEASE_USE_WEBVIEW_BOOTSTRAP_MODULE.textproto
```

因此，在默认的 Android 17 构建中，更新服务仍从平台运行，但 APEX、签名密钥和构建管道均已就绪，随时可以启用。

下图显示了引导 APEX 中包含的内容与作为独立可更新提供者 APK 保留的内容。

```mermaid
graph TB
    subgraph PLATFORM["System Image / Platform"]
        WVF["WebViewFactory<br/>(framework proxy loader)"]
    end

    subgraph APEX["WebViewBootstrap APEX (com.android.webview.bootstrap)"]
        WVUS["WebViewUpdateService<br/>+ WebViewUpdateServiceImpl2"]
        WVUM["WebViewUpdateManager<br/>(client wrapper)"]
        SI["SystemInterface / SystemImpl"]
        WVUS --> SI
    end

    subgraph PROVIDER["Provider APK (separately updatable)"]
        PROV["com.google.android.webview<br/>(Chromium impl)"]
    end

    WVF -->|"select + load"| PROV
    WVF -.->|"Binder: IWebViewUpdateService"| WVUS
    WVUM -.->|"Binder"| WVUS

    style WVUS fill:#51cf66,color:#fff
    style PROV fill:#4a9eff,color:#fff
```

框架代码经过故意重构以支持这种打包方式。更新服务仅通过由 `SystemImpl` 实现的 `SystemInterface` 抽象与其他平台部分通信，因此选择逻辑具有清晰、可模拟的边界，能够存在于模块内部。

```
Source: frameworks/base/services/core/java/com/android/server/webkit/SystemInterface.java
Source: frameworks/base/services/core/java/com/android/server/webkit/SystemImpl.java
```

模块所需的客户端 API 在 `android.webkit` 中通过 `mainline_apis` aconfig 标志（aconfig flag）声明，`WebViewBootstrapFrameworkInitializer` 注册 `WebViewUpdateManager` 系统服务，使应用能够通过 `Context.getSystemService()` 访问它。

```
Source: frameworks/base/core/java/android/webkit/WebViewBootstrapFrameworkInitializer.java
Source: frameworks/base/core/java/android/webkit/flags.aconfig (flag "mainline_apis")
```

### 45.9.2 更新服务 v2 全面上线

第二代更新服务 `WebViewUpdateServiceImpl2` 之前是通过 `android.webkit.update_service_v2` aconfig 标志选择的。在 Android 17 中，该标志已全面上线，旧实现已被移除，因此 `WebViewUpdateService` 无条件地构造新实现。

```
Source: frameworks/base/services/core/java/com/android/server/webkit/WebViewUpdateService.java (lines 64, 73)
Source: frameworks/base/services/core/java/com/android/server/webkit/flags.aconfig (flag "update_service_v2")
```

第 45.4 节中描述的提供者选择算法和有效性检查（`VALIDITY_INCORRECT_SDK_VERSION`、`VALIDITY_INCORRECT_VERSION_CODE`、`VALIDITY_INCORRECT_SIGNATURE`、`VALIDITY_NO_LIBRARY_FLAG`）均位于此实现中。

```
Source: frameworks/base/services/core/java/com/android/server/webkit/WebViewUpdateServiceImpl2.java (validityResult(), lines 589-606; findPreferredWebViewPackage(), lines 476-512)
```

注意签名检查中的一个细节：在可调试构建上会跳过签名检查（用于开发），并且在执行配置签名比较之前，系统应用无论签名如何都会被接受为提供者。

```
Source: frameworks/base/services/core/java/com/android/server/webkit/WebViewUpdateServiceImpl2.java (providerHasValidSignature(), lines 669-681)
```

### 45.9.3 线程检查现在已成为强制

如第 45.3.2 节所述，Android 17 移除了 `sEnforceThreadChecking` 字段和 `always_enforce_thread_checking` 标志。`WebView.checkThread()` 现在在 WebView 方法被错误线程调用时总会抛出 `RuntimeException`，无论应用的 `targetSdkVersion` 如何。之前，针对 API 18 以下版本的应用仅会记录一个警告。这消除了一个长期存在的兼容性缺口，即旧版应用可能悄悄地从未知线程调用 WebView，从而引发难以诊断的损坏。

```
Source: frameworks/base/core/java/android/webkit/WebView.java (checkThread(), lines 2643-2657)
```

### 45.9.4 SelectionActionMenuClient：OEM 选择菜单定制

Android 17 新增了 `SelectionActionMenuClient`，这是一个 `@SystemApi` 类，OEM 可以实现它以定制文本选择菜单（用户在 WebView 中选择文本时显示的浮动/下拉菜单）。它由 `selection_action_menu_client` aconfig 标志控制。

```
Source: frameworks/base/core/java/android/webkit/SelectionActionMenuClient.java
Source: frameworks/base/core/java/android/webkit/flags.aconfig (flag "selection_action_menu_client")
```

该客户端是一个进程全局对象：WebView 通过 `WebViewDelegate.getSelectionActionMenuClient()` 桥接方法请求一次，该方法实例化由 `config_webViewSelectionActionMenuClientPackage` 框架资源命名的类，并且同一实例在进程中所有 WebView 实例间复用。

__CODE_8c1e9ae9__

其接口允许 OEM 执行以下操作：

| 方法 | 目的 |
|---|---|
| `getDefaultMenuItemOrder(int menuType)` | 针对浮动菜单与下拉菜单，对内置项目（剪切、复制、粘贴、分享、全选、网页搜索）进行排序 |
| `getAdditionalMenuItems(...)` | 向菜单添加自定义 `MenuItem` 条目（使用唯一 ID） |
| `filterTextProcessingActivities(List<ResolveInfo>)` | 过滤哪些 `PROCESS_TEXT` 活动显示 |
| `handleMenuItemClick(Context, MenuItem)` | 处理其添加的自定义项目的点击事件 |

两种菜单类型为 `MENU_TYPE_FLOATING`（浮动工具栏）和 `MENU_TYPE_DROPDOWN`，默认项目由 `DEFAULT_ITEM_*` 常量枚举（`DEFAULT_ITEM_CUT`、`DEFAULT_ITEM_COPY`、`DEFAULT_ITEM_PASTE`、`DEFAULT_ITEM_PASTE_AS_PLAIN_TEXT`、`DEFAULT_ITEM_SHARE`、`DEFAULT_ITEM_SELECT_ALL`、`DEFAULT_ITEM_WEB_SEARCH`）。由于这是一个基于框架配置资源的 `@SystemApi`，它是 OEM/设备集成商的挂钩，而非普通应用可设置的内容。
## 45.10 动手实践

本节提供在真实设备或模拟器上探索 WebView（WebView）内部机制的手动练习。

### 练习 45.1：检查当前激活的 WebView 提供程序

查询系统以查看当前激活的 WebView 提供程序：

```bash
# List all configured WebView providers
adb shell cmd webviewupdate list-providers

# Show the currently active provider
adb shell cmd webviewupdate get-current-provider

# Show detailed dump of WebView update service state
adb shell dumpsys webviewupdate
```

期望输出包括提供程序包名、版本代码以及它是默认选择还是用户偏好选择。

### 练习 45.2：切换 WebView 提供程序

在具有多个提供程序的设备上（例如独立的 WebView 和 Chrome）：

```bash
# List available providers
adb shell cmd webviewupdate list-providers

# Switch to Chrome as WebView provider (if available)
adb shell cmd webviewupdate set-webview-implementation com.android.chrome

# Switch back to standalone WebView
adb shell cmd webviewupdate set-webview-implementation com.google.android.webview
```

你也可以从「设置 > 开发者选项 > WebView 实现」中切换提供程序。

### 练习 45.3：观察 WebView Zygote（Zygote）

```bash
# Find the WebView Zygote process
adb shell ps -A | grep webview_zygote

# Look at the zygote's child processes (renderers)
adb shell ps -A | grep isolated

# Check the zygote's SELinux context
adb shell ps -AZ | grep webview_zygote
```

### 练习 45.4：监控 RELRO 文件的创建

```bash
# Watch for RELRO file changes
adb shell ls -la /data/misc/shared_relro/

# Trigger RELRO recreation by force-updating WebView
adb shell cmd webviewupdate set-webview-implementation com.google.android.webview

# Check RELRO files again
adb shell ls -la /data/misc/shared_relro/
```

### 练习 45.5：构建一个最小的 WebView 应用

创建一个使用关键 WebView API 的最小应用程序：

```java
public class WebViewExplorerActivity extends Activity {
    private WebView webView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        webView = new WebView(this);
        setContentView(webView);

        // Enable debugging
        WebView.setWebContentsDebuggingEnabled(true);

        // Configure settings
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);

        // Set up clients
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                Log.d("WebViewExplorer", "Page loaded: " + url);
            }

            @Override
            public boolean onRenderProcessGone(WebView view,
                    RenderProcessGoneDetail detail) {
                Log.e("WebViewExplorer", "Renderer gone! Crashed: "
                        + detail.didCrash());
                // Clean up and recreate
                webView.destroy();
                webView = new WebView(WebViewExplorerActivity.this);
                setContentView(webView);
                return true;
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onProgressChanged(WebView view, int newProgress) {
                Log.d("WebViewExplorer", "Progress: " + newProgress + "%");
            }

            @Override
            public boolean onConsoleMessage(ConsoleMessage consoleMessage) {
                Log.d("WebViewJS", consoleMessage.message());
                return true;
            }
        });

        // Set up render process monitoring
        webView.setWebViewRenderProcessClient(new WebViewRenderProcessClient() {
            @Override
            public void onRenderProcessUnresponsive(
                    WebView view, WebViewRenderProcess renderer) {
                Log.w("WebViewExplorer", "Renderer unresponsive!");
            }

            @Override
            public void onRenderProcessResponsive(
                    WebView view, WebViewRenderProcess renderer) {
                Log.i("WebViewExplorer", "Renderer responsive again.");
            }
        });

        // Add a JavaScript interface
        webView.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public String getDeviceInfo() {
                return Build.MODEL + " / Android " + Build.VERSION.RELEASE;
            }
        }, "AndroidBridge");

        // Load a page
        webView.loadUrl("https://example.com");
    }

    @Override
    protected void onPause() {
        super.onPause();
        webView.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        webView.onResume();
    }

    @Override
    protected void onDestroy() {
        webView.destroy();
        super.onDestroy();
    }
}
```

### 练习 45.6：使用 DevTools 进行远程调试

1. 构建并安装练习 45.5 中的应用。
2. 在开发机器上打开 Chrome，导航到 `chrome://inspect`。
3. 该应用的 WebView 应出现在「远程目标」下。
4. 点击「检查」打开 DevTools。
5. 在 DevTools 控制台中尝试：
   ```javascript
   // Call the Java bridge
   AndroidBridge.getDeviceInfo()

   // Inspect the page
   document.title

   // Monitor network
   // (Switch to Network tab and reload the page)
   ```

### 练习 45.7：测试渲染器崩溃处理

运行练习 45.5 中的应用：

```bash
# Trigger a renderer crash
adb shell "echo 'javascript:void(0)' | am start -a android.intent.action.VIEW -d 'chrome://crash'"
```

或者，在 DevTools 控制台中：
```javascript
// This navigates to a special URL that crashes the renderer
location.href = "chrome://crash";
```

在 logcat 中观察 `onRenderProcessGone` 回调的触发：
```bash
adb logcat -s WebViewExplorer
```

### 练习 45.8：追踪 WebView 性能

```java
// In your app, add tracing:
TracingController tc = TracingController.getInstance();

// Start tracing
tc.start(new TracingConfig.Builder()
    .addCategories(TracingConfig.CATEGORIES_WEB_DEVELOPER)
    .setTracingMode(TracingConfig.RECORD_UNTIL_FULL)
    .build());

// Perform some WebView operations
webView.loadUrl("https://example.com");

// After a few seconds, stop and save
tc.stop(new FileOutputStream(
    getExternalFilesDir(null) + "/webview_trace.json"),
    Executors.newSingleThreadExecutor());
```

然后拉取追踪文件并在 `chrome://tracing` 中加载：
```bash
adb pull /sdcard/Android/data/<your.package>/files/webview_trace.json
```

### 练习 45.9：检查 WebView 内存使用情况

```bash
# Find the WebView-using app's PID
adb shell pidof <your.package.name>

# Examine its memory map for the WebView library
adb shell cat /proc/<PID>/maps | grep webviewchromium

# Check for RELRO sharing
adb shell cat /proc/<PID>/maps | grep shared_relro

# Get a full memory report
adb shell dumpsys meminfo <your.package.name>
```

查找 `libwebviewchromium.so` 映射，并验证 RELRO 段是否从共享文件映射（它应显示为文件映射到 `/data/misc/shared_relro/libwebviewchromium64.relro`）。

### 练习 45.10：检查 WebView 提供程序包

```bash
# Get the current provider package name
PROVIDER=$(adb shell cmd webviewupdate get-current-provider | \
    grep "Current" | awk '{print $NF}')

# Examine its APK details
adb shell dumpsys package $PROVIDER | head -50

# Check the WebViewLibrary metadata
adb shell dumpsys package $PROVIDER | grep -A5 "meta-data"

# List its native libraries
adb shell pm path $PROVIDER
# Then examine the APK
adb shell "unzip -l $(pm path $PROVIDER | sed 's/package://') | grep .so"
```

### 练习 45.11：监控 WebView IPC（IPC）

使用 `strace` 观察 WebView 初始化期间的系统调用：

```bash
# Attach strace to the app process during WebView creation
# (requires root or debuggable app)
adb shell strace -f -e trace=openat,mmap,connect -p <PID> 2>&1 | \
    grep -E "(shared_relro|webviewchromium|zygote)"
```

这将揭示 RELRO 文件映射、原生库加载和 Zygote（Zygote）通信。

### 练习 45.12：拦截并修改 Web 请求

基于练习 45.5 构建，以拦截和修改资源请求：

```java
webView.setWebViewClient(new WebViewClient() {
    @Override
    public WebResourceResponse shouldInterceptRequest(WebView view,
            WebResourceRequest request) {
        String url = request.getUrl().toString();

        // Log all requests
        Log.d("Intercept", request.getMethod() + " " + url
                + " mainFrame=" + request.isForMainFrame()
                + " redirect=" + request.isRedirect());

        // Block requests to tracking domains
        if (url.contains("analytics.example.com")) {
            return new WebResourceResponse(
                "text/plain", "UTF-8",
                new ByteArrayInputStream(new byte[0]));
        }

        // Serve local assets for a specific path
        if (url.startsWith("https://myapp.local/assets/")) {
            String assetPath = url.replace("https://myapp.local/assets/", "");
            try {
                InputStream is = getAssets().open(assetPath);
                return new WebResourceResponse(
                    "text/html", "UTF-8", is);
            } catch (IOException e) {
                Log.e("Intercept", "Asset not found: " + assetPath);
            }
        }

        return null; // Let WebView handle normally
    }
});
```

然后加载一个页面并在 logcat 中观察被拦截的请求。

### 练习 45.13：Web 消息通道

演示 HTML5 MessageChannel（MessageChannel）API：

```java
// In the Activity
WebMessagePort[] channel = webView.createWebMessageChannel();
WebMessagePort appPort = channel[0];
WebMessagePort pagePort = channel[1];

// Listen for messages from the web page
appPort.setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
    @Override
    public void onMessage(WebMessagePort port, WebMessage message) {
        Log.d("WebMessage", "Received from page: " + message.getData());

        // Send a response back
        port.postMessage(new WebMessage("Response from Android!"));
    }
});

// Load a page and send the port to it
webView.loadDataWithBaseURL("https://example.com", """
    <html><body>
    <script>
    window.addEventListener('message', function(event) {
        // Receive the port
        var port = event.ports[0];
        port.onmessage = function(e) {
            document.body.innerHTML += '<p>From Android: ' + e.data + '</p>';
        };
        // Send a message to Android
        port.postMessage('Hello from JavaScript!');
    });
    </script>
    <p>Waiting for messages...</p>
    </body></html>
    """, "text/html", "UTF-8", null);

// Transfer the port to the page
webView.postMessageToMainFrame(
    new WebMessage("init", new WebMessagePort[]{pagePort}),
    Uri.parse("https://example.com"));
```

### 练习 45.14：探究 WebView 提供程序内部结构

探索 WebView 提供程序 APK 的内部结构：

```bash
# Find the provider APK path
PROVIDER_PKG=$(adb shell cmd webviewupdate get-current-provider 2>/dev/null | \
    grep "Current" | awk '{print $NF}')
APK_PATH=$(adb shell pm path $PROVIDER_PKG | head -1 | sed 's/package://')

echo "Provider: $PROVIDER_PKG"
echo "APK: $APK_PATH"

# Check the native library size
adb shell "unzip -l $APK_PATH 2>/dev/null | grep libwebviewchromium"

# Check the WebView library metadata
adb shell dumpsys package $PROVIDER_PKG | grep -A2 "com.android.webview.WebViewLibrary"

# Check the provider's declared permissions
adb shell dumpsys package $PROVIDER_PKG | grep "permission"

# Check the provider's version info
adb shell dumpsys package $PROVIDER_PKG | grep -E "(versionCode|versionName)"
```

### 练习 45.15：监控多进程 WebView

在页面加载期间观察 WebView 的多进程特性：

```bash
# Start monitoring processes
adb shell "while true; do
    echo '--- $(date) ---'
    ps -A | grep -E '(webview|isolated|your.package)'
    sleep 2
done"
```

在第二个终端中，启动你的 WebView 应用并加载一个页面。你应该观察到：

1. 主应用进程立即出现
2. 当渲染器启动时，会生成一个 `isolated` 进程
3. `webview_zygote` 进程可能是孤立进程的父进程

要查看进程关系：
```bash
# Show process tree including WebView processes
adb shell ps -A --format pid,ppid,name | grep -E "(webview|isolated|zygote)"
```

### 练习 45.16：Cookie 检查

检查 Cookie 如何在 WebView 实例之间管理：

```java
CookieManager cm = CookieManager.getInstance();

// Set a test cookie
cm.setCookie("https://httpbin.org", "test_key=test_value; Max-Age=3600");

// Load the page
webView.loadUrl("https://httpbin.org/cookies");

// After page loads, read cookies back
String cookies = cm.getCookie("https://httpbin.org");
Log.d("Cookies", "Stored cookies: " + cookies);

// Check if third-party cookies are accepted
boolean thirdParty = cm.acceptThirdPartyCookies(webView);
Log.d("Cookies", "Third-party cookies accepted: " + thirdParty);
```

httpbin.org 的 `/cookies` 端点将显示浏览器发送了哪些 Cookie，从而允许你验证通过 `CookieManager` 设置的 Cookie 是否被正确随请求发送。

### 练习 45.17：安全浏览测试

使用已知的测试 URL 测试安全浏览集成：

```java
webView.setWebViewClient(new WebViewClient() {
    @Override
    public void onSafeBrowsingHit(WebView view, WebResourceRequest request,
            int threatType, SafeBrowsingResponse callback) {
        String threatName;
        switch (threatType) {
            case SAFE_BROWSING_THREAT_MALWARE:
                threatName = "MALWARE";
                break;
            case SAFE_BROWSING_THREAT_PHISHING:
                threatName = "PHISHING";
                break;
            case SAFE_BROWSING_THREAT_UNWANTED_SOFTWARE:
                threatName = "UNWANTED_SOFTWARE";
                break;
            default:
                threatName = "UNKNOWN (" + threatType + ")";
        }

        Log.w("SafeBrowsing", "Threat detected: " + threatName
                + " at " + request.getUrl());

        // Show the default interstitial
        callback.showInterstitial(true);
    }
});

// Google provides test URLs for Safe Browsing:
// https://testsafebrowsing.appspot.com/
webView.loadUrl("https://testsafebrowsing.appspot.com/");
```

### 练习 45.18：检查 WebViewBootstrap APEX 和提供程序选择

在 Android 17 构建上，检查引导 APEX 是否存在并观察它被准备携带的更新服务：

```bash
# Is the WebViewBootstrap APEX installed? (only on builds with the release flag on)
adb shell pm list packages --apex-only | grep webview.bootstrap

# Inspect the APEX module info if present
adb shell cmd apexservice getActivePackages | grep webview

# The update service still answers regardless of where it is hosted
adb shell dumpsys webviewupdate

# Confirm the default provider selection (drives findPreferredWebViewPackage)
adb shell cmd webviewupdate get-current-provider
```

在默认的 AOSP 17 镜像上，APEX 不存在，因为 `RELEASE_USE_WEBVIEW_BOOTSTRAP_MODULE` 默认为 `false`；无论选择逻辑是从平台运行还是从模块运行，`dumpsys webviewupdate` 和 `get-current-provider` 的输出都是相同的，这正是 `SystemInterface` 边界的关键所在。
## 总结

Android 的 WebView（网页视图）体现了架构分层的设计：一个轻量框架代理将任务委托给可更新的基于 Chromium 的提供者，后者在沙箱渲染进程中运行网页内容。关键组件包括：

- **WebViewFactory**：负责加载提供者、验证签名、管理 RELRO 共享以及强制安全约束的协调者（`frameworks/base/core/java/android/webkit/WebViewFactory.java`）。

- **提供者抽象**：`WebViewFactoryProvider`、`WebViewProvider` 和 `WebViewDelegate` 定义了框架与实现之间的契约（`frameworks/base/core/java/android/webkit/WebViewFactoryProvider.java`、`frameworks/base/core/java/android/webkit/WebViewProvider.java`、`frameworks/base/core/java/android/webkit/WebViewDelegate.java`）。

- **更新机制**：system_server 中的 `WebViewUpdateServiceImpl2` 负责管理提供者选择、RELRO 准备和故障切换（`frameworks/base/services/core/java/com/android/server/webkit/WebViewUpdateServiceImpl2.java`）。

- **WebView Zygote**：一个专用子 Zygote，用于预加载提供者 APK，以实现快速渲染进程创建（`frameworks/base/core/java/android/webkit/WebViewZygote.java`）。

- **API 接口**：`WebView`、`WebSettings`、`WebViewClient`、`WebChromeClient`、`CookieManager` 和 `@JavascriptInterface` 提供了面向开发者的 API（均位于 `frameworks/base/core/java/android/webkit/`）。

- **安全性**：多层防御机制包括进程沙箱、特权进程排除、签名验证、同源策略、安全浏览和 SSL/TLS 强制执行，同时保护设备和用户。

- **Android 17（安卓 17）变化**：启动了一个 APEX 外壳 `com.android.webview.bootstrap`，将提供者选择机制打包，使其可以作为主线模块（Mainline module）发布（默认关闭，由 `RELEASE_USE_WEBVIEW_BOOTSTRAP_MODULE` 控制）；第二代 `WebViewUpdateServiceImpl2` 已全面推出，移除了旧实现；`WebView.checkThread()` 现在无论目标 SDK 如何都无条件抛出异常；`SelectionActionMenuClient` 为 OEM（原始设备制造商）提供了自定义文本选择菜单的挂钩（`packages/modules/WebViewBootstrap/apex/`、`frameworks/base/core/java/android/webkit/SelectionActionMenuClient.java`）。

WebView 的可更新性——独立于平台操作系统版本——是 Android 在安全性和网页兼容性方面最重要的架构决策之一，确保即使在不接收完整操作系统更新的设备上，网页渲染也能保持最新。Android 17 进一步扩展了这一理念，将提供者选择逻辑本身也向主线模块迁移。