# 第42章：DRM与内容保护

数字版权管理（Digital Rights Management, DRM）是Android中最具商业关键性的子系统之一。每当用户从Netflix流式播放电影、在Google Play租借影片，或通过高级应用观看体育赛事直播时，DRM框架都会静默地协商许可证、解密内容并执行输出保护策略——整个过程用户毫无察觉。本章将从Java API表面层开始，深入原生框架，跨越HAL边界，直至执行实际加密操作的供应商提供的插件实现，对Android的DRM架构进行剖析。

我们首先进行高层架构概述（第42.1节），然后追踪应用交互的框架代码（第42.2节）。接着检查供应商插件必须实现的稳定AIDL HAL合约（第42.3节），讨论几乎每台Android设备上都搭载的Widevine DRM系统（第42.4节），并逐行解析ClearKey参考插件（第42.5节）。随后涵盖保护解密帧不被以明文形式捕获的安全编解码器路径（第42.6节），支持在不泄露受保护材料的前提下进行诊断的指标和日志基础设施（第42.7节），以及冻结AIDL接口至版本2并增加密钥句柄解密-解码快速路径的Android 17 DRM HAL改动（第42.8节），最后以动手练习（第42.9节）收尾。
## 42.1 DRM 架构概述

### 42.1.1 DRM 解决的问题

内容所有者——电影制片厂、音乐厂牌、体育联盟——在严格条件下授权其素材给流媒体服务：内容必须在传输和静态时加密；解密密钥绝不能暴露给应用代码；解密后的帧必须防止屏幕截图或 HDMI 盗录；并且系统必须在播放完成后向许可证服务器报告（安全停播）。Android 的 DRM 框架旨在满足这些要求，同时向应用开发者提供一个清晰、与 DRM 方案无关的 API。

### 42.1.2 核心组件

DRM 子系统包含跨越三个进程边界的四个主要组件：

1. **MediaDrm** —— 应用用于协商许可证和管理会话的 Java API。位于应用进程中。
2. **MediaCrypto** —— 配套的 Java API，将 DRM 会话桥接到编解码器。同样位于应用进程中，但所有加密工作通过 Binder 委托出去。
3. **DRM 框架（libmediadrm）** —— `mediaserver` / `mediadrmserver` 中的原生 C++ 层，负责将调用路由到相应的 HAL 后端，通过 `DrmSessionManager` 管理会话，并收集指标。
4. **DRM HAL 插件** —— 供应商提供的 AIDL 服务（或旧版 HIDL 服务），实现实际的加密操作。运行在自己的进程中。

```
Source path: frameworks/av/drm/          (native framework)
             frameworks/base/media/java/android/media/MediaDrm.java   (Java API)
             hardware/interfaces/drm/    (HAL definitions)
             frameworks/av/drm/mediadrm/plugins/clearkey/   (reference plugin)
```

### 42.1.3 端到端架构图

下图展示了受 DRM 保护的播放会话如何从应用层向下流经框架到达硬件支持的插件：

```mermaid
graph TB
    subgraph "Application Process"
        APP[Application]
        MD["MediaDrm<br/>Java API"]
        MC["MediaCrypto<br/>Java API"]
        CODEC[MediaCodec]
        EXT[MediaExtractor]
    end

    subgraph "mediaserver / mediadrmserver"
        DH["DrmHal<br/>libmediadrm"]
        CH["CryptoHal<br/>libmediadrm"]
        DSM[DrmSessionManager]
        DML[DrmMetricsLogger]
    end

    subgraph "DRM HAL Process"
        DF[IDrmFactory]
        DP[IDrmPlugin]
        CP[ICryptoPlugin]
    end

    subgraph "Trusted Execution Environment"
        TEE[OEMCrypto / TrustZone]
    end

    APP --> MD
    APP --> MC
    APP --> CODEC
    APP --> EXT

    MD -->|Binder| DH
    MC -->|Binder| CH
    CODEC -->|secure buffer| CH

    DH --> DSM
    DH --> DML
    DH -->|AIDL / HIDL| DF
    DF --> DP
    DF --> CP

    CH -->|AIDL / HIDL| CP

    DP -->|TEE calls| TEE
    CP -->|secure decrypt| TEE
```

### 42.1.4 基于 UUID 的方案选择

每个 DRM 方案由一个 16 字节的 UUID 标识。当应用遇到受 DRM 保护的内容时，它会从内容元数据（通常来自 ISO BMFF 容器中的 PSSH 盒子或 DASH 清单中的 ContentProtection 元素）读取方案 UUID，并查询设备是否支持该方案：

```java
// Source: frameworks/base/media/java/android/media/MediaDrm.java
public static final boolean isCryptoSchemeSupported(@NonNull UUID uuid) {
    return isCryptoSchemeSupportedNative(getByteArrayFromUUID(uuid), null,
            SECURITY_LEVEL_UNKNOWN);
}
```

常见的 UUID 包括：

| DRM 方案 | UUID |
|-----------|------|
| Widevine | `edef8ba9-79d6-4ace-a3c8-27dcd51d21ed` |
| ClearKey（通用 PSSH） | `1077efec-c0b2-4d02-ace3-3c1e52e2fb4b` |
| ClearKey | `e2719d58-a985-b3c9-781a-b030af78d30e` |
| PlayReady | `9a04f079-9840-4286-ab92-e65be0885f95` |

在原生层，`DrmHal::isCryptoSchemeSupported()` 首先尝试 AIDL HAL，然后回退到旧版 HIDL HAL：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmHal.cpp
DrmStatus DrmHal::isCryptoSchemeSupported(const uint8_t uuid[16],
        const String8& mimeType,
        DrmPlugin::SecurityLevel securityLevel,
        bool* result) {
    DrmStatus statusResult =
            mDrmHalAidl->isCryptoSchemeSupported(uuid, mimeType,
                    securityLevel, result);
    if (*result) return statusResult;
    return mDrmHalHidl->isCryptoSchemeSupported(uuid, mimeType,
            securityLevel, result);
}
```

这种双后端模式贯穿 `DrmHal` 的每个方法。该类首先尝试 AIDL；如果 AIDL HAL 未初始化（`initCheck() != OK`），则回退到 HIDL。

### 42.1.5 播放生命周期

一个完整的 DRM 播放会话遵循以下步骤：

```mermaid
sequenceDiagram
    participant App
    participant MediaDrm
    participant LicenseServer
    participant MediaCrypto
    participant MediaCodec
    participant DrmPlugin as IDrmPlugin (HAL)
    participant CryptoPlugin as ICryptoPlugin (HAL)

    App->>MediaDrm: new MediaDrm(schemeUUID)
    App->>MediaDrm: openSession()
    MediaDrm->>DrmPlugin: openSession(securityLevel)
    DrmPlugin-->>MediaDrm: sessionId

    App->>MediaDrm: getKeyRequest(sessionId, initData, mimeType, keyType)
    MediaDrm->>DrmPlugin: getKeyRequest(scope, initData, mimeType, keyType, params)
    DrmPlugin-->>MediaDrm: KeyRequest{data, defaultUrl, requestType}

    App->>LicenseServer: POST keyRequest.data
    LicenseServer-->>App: keyResponse

    App->>MediaDrm: provideKeyResponse(sessionId, keyResponse)
    MediaDrm->>DrmPlugin: provideKeyResponse(scope, response)
    DrmPlugin-->>MediaDrm: keySetId

    App->>MediaCrypto: new MediaCrypto(schemeUUID, sessionId)
    MediaCrypto->>CryptoPlugin: setMediaDrmSession(sessionId)

    App->>MediaCodec: configure(format, surface, mediaCrypto, flags)

    loop For each encrypted sample
        App->>MediaCodec: queueSecureInputBuffer(cryptoInfo)
        MediaCodec->>CryptoPlugin: decrypt(DecryptArgs)
        CryptoPlugin-->>MediaCodec: bytesDecrypted
        MediaCodec-->>App: dequeueOutputBuffer()
    end

    App->>MediaDrm: closeSession(sessionId)
    MediaDrm->>DrmPlugin: closeSession(sessionId)
```

### 42.1.6 安全等级

DRM HAL 定义了一个安全等级层次结构，用于表示设备 DRM 实现的健壮性。这些在 AIDL 枚举中定义：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/SecurityLevel.aidl
enum SecurityLevel {
    UNKNOWN,            // Unable to determine the security level
    SW_SECURE_CRYPTO,   // Software-based whitebox crypto
    SW_SECURE_DECODE,   // Software-based whitebox crypto + obfuscated decoder
    HW_SECURE_CRYPTO,   // Key management and crypto in TEE
    HW_SECURE_DECODE,   // Key management, crypto, and decode in TEE
    HW_SECURE_ALL,      // All processing in TEE (compressed + uncompressed)
    DEFAULT,            // Highest supported level on the device
}
```

更高的安全等级可以解锁更高质量的内容。具有 `HW_SECURE_ALL` 的设备可以从高级服务流式传输 4K HDR 内容，而仅限于 `SW_SECURE_CRYPTO` 的设备可能被限制为标清分辨率。安全等级在打开会话时选择：

```java
// Source: frameworks/base/media/java/android/media/MediaDrm.java
public byte[] openSession(@SecurityLevel int level) throws
        NotProvisionedException, ResourceBusyException {
    byte[] sessionId = openSessionNative(level);
    mPlaybackComponentMap.put(ByteBuffer.wrap(sessionId),
            new PlaybackComponent(sessionId));
    return sessionId;
}
```

---
## 42.2 DRM（数字版权管理）框架

### 42.2.1 源码树布局

DRM 框架代码位于 `frameworks/av/drm/` 目录下，并拆分为多个库和目录：

```
frameworks/av/drm/
    drmserver/              Legacy DRM manager service (OMA DRM)
        DrmManager.cpp
        DrmManagerService.cpp
        main_drmserver.cpp
    libdrmframework/        Client library for legacy DRM APIs
    libmediadrm/            Core DRM framework library
        DrmHal.cpp          Unified AIDL+HIDL entry point
        DrmHalAidl.cpp      AIDL HAL wrapper (44 KB)
        DrmHalHidl.cpp      HIDL HAL wrapper (56 KB)
        CryptoHal.cpp       Crypto routing layer
        CryptoHalAidl.cpp   AIDL Crypto wrapper
        CryptoHalHidl.cpp   HIDL Crypto wrapper
        DrmHalListener.cpp  Event dispatch from HAL to framework
        DrmSessionManager.cpp  Session lifecycle & resource management
        DrmMetrics.cpp       Metrics collection (protobuf)
        DrmMetricsLogger.cpp Metrics reporting to MediaMetrics
        DrmMetricsConsumer.cpp  Metrics export to PersistableBundle
        DrmUtils.cpp         HAL discovery and factory creation
        DrmPluginPath.cpp    Plugin shared-library path resolution
        SharedLibrary.cpp    dlopen/dlsym wrapper
        DrmStatus.cpp        Status code translation
        PluginMetricsReporting.cpp
        include/mediadrm/    Public headers
    libmediadrmrkp/          Remote key provisioning support
    mediadrm/
        plugins/
            clearkey/        Reference ClearKey plugin
    mediacas/                Conditional Access System (CAS)
    common/                  Common utilities
```

### 42.2.2 MediaDrm Java API

`MediaDrm` 类（`frameworks/base/media/java/android/media/MediaDrm.java`）是面向应用的主要 API。它是一个实现了 `AutoCloseable` 的 `final class`，这意味着若开发者使用 try-with-resources，会话会被自动清理。

关键设计特性：

- **基于 UUID 的构造**：为特定的 DRM 方案 UUID 创建 `MediaDrm` 实例。构造函数调用 `native_setup()`，该方法连接到原生 `DrmMetricsLogger` 层，进而创建 `DrmHal` 对象。

- **面向会话**：所有关键操作（getKeyRequest、provideKeyResponse 等）都在一个由不透明字节数组会话 ID 标识的会话上执行。

- **监听器架构**：该类支持四种监听器类型，全部通过通用的 `ConcurrentHashMap<Integer, ListenerWithExecutor>` 模式管理：

```java
// Source: frameworks/base/media/java/android/media/MediaDrm.java
private static final int DRM_EVENT = 200;
private static final int EXPIRATION_UPDATE = 201;
private static final int KEY_STATUS_CHANGE = 202;
private static final int SESSION_LOST_STATE = 203;

private final Map<Integer, ListenerWithExecutor> mListenerMap =
        new ConcurrentHashMap<>();
```

事件通过 `IDrmPluginListener` AIDL 接口从 HAL 插件起源，经由 `DrmHalListener` 原生类传播，最后到达 `MediaDrm.postEventFromNative()`，该方法将事件分派到相应 executor 上已注册的监听器。

### 42.2.3 密钥请求/响应流程

许可证获取流程是 DRM 操作的核心。应用调用 `getKeyRequest()` 生成一个不透明的许可证请求，将其通过 HTTPS 发送到许可证服务器，并提供响应：

```mermaid
graph LR
    subgraph Application
        A1[getKeyRequest] --> A2[HTTP POST to license server]
        A2 --> A3[provideKeyResponse]
    end

    subgraph FW["Framework - libmediadrm"]
        A1 -.->|JNI| F1[DrmHal::getKeyRequest]
        A3 -.->|JNI| F2[DrmHal::provideKeyResponse]
    end

    subgraph HP["HAL Plugin"]
        F1 -.->|AIDL| H1[IDrmPlugin::getKeyRequest]
        F2 -.->|AIDL| H2[IDrmPlugin::provideKeyResponse]
    end
```

密钥类型决定了行为：

| 密钥类型 | 常量 | 行为 |
|----------|------|------|
| 流式 | `KEY_TYPE_STREAMING` (1) | 密钥仅对当前会话有效 |
| 离线 | `KEY_TYPE_OFFLINE` (2) | 密钥持久化，无需网络即可使用 |
| 释放 | `KEY_TYPE_RELEASE` (3) | 释放之前保存的离线密钥 |

插件返回的密钥请求类型告知应用应执行的操作：

| 请求类型 | 常量 | 含义 |
|---------|------|------|
| 初始 | `REQUEST_TYPE_INITIAL` (0) | 首次许可证请求 |
| 续期 | `REQUEST_TYPE_RENEWAL` (1) | 到期前续期许可证 |
| 释放 | `REQUEST_TYPE_RELEASE` (2) | 密钥释放确认 |
| 无 | `REQUEST_TYPE_NONE` (3) | 密钥已可用，无需请求 |
| 更新 | `REQUEST_TYPE_UPDATE` (4) | 密钥已加载但需要更新值 |

### 42.2.4 MediaCrypto——编解码器桥梁

`MediaCrypto`（`frameworks/base/media/java/android/media/MediaCrypto.java`）是 DRM 会话与媒体编解码器之间的桥梁。它比 `MediaDrm` 更简单：

```java
// Source: frameworks/base/media/java/android/media/MediaCrypto.java
public final class MediaCrypto {
    public static final boolean isCryptoSchemeSupported(@NonNull UUID uuid);
    public MediaCrypto(@NonNull UUID uuid, @NonNull byte[] sessionId)
            throws MediaCryptoException;
    public final native boolean requiresSecureDecoderComponent(
            @NonNull String mime);
    public final native void setMediaDrmSession(@NonNull byte[] sessionId)
            throws MediaCryptoException;
    public native final void release();
}
```

`requiresSecureDecoderComponent()` 方法至关关键：它查询 HAL 插件以确定当前安全策略是否需要安全解码器。若返回 `true`，应用必须使用 `CONFIGURE_FLAG_SECURE` 标志配置 `MediaCodec`，且所有解码后的帧将保留在无法由 CPU 读取的安全（受保护）内存中。

### 42.2.5 DrmHal——统一的原生入口点

`DrmHal` 类（`frameworks/av/drm/libmediadrm/DrmHal.cpp`）是一个轻量路由层，同时持有 AIDL 后端（`DrmHalAidl`）和 HIDL 后端（`DrmHalHidl`）：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmHal.cpp
DrmHal::DrmHal() {
    mDrmHalHidl = sp<DrmHalHidl>::make();
    mDrmHalAidl = sp<DrmHalAidl>::make();
}
```

每个 API 方法都遵循相同模式：先尝试 AIDL，再回退到 HIDL。这种设计在优先使用新式设备上的 AIDL 接口的同时，保持了与搭载基于 HIDL 的 DRM HAL 设备的向后兼容性。

`createPlugin()` 方法展示了这种回退逻辑：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmHal.cpp
DrmStatus DrmHal::createPlugin(const uint8_t uuid[16],
        const String8& appPackageName) {
    return mDrmHalAidl->createPlugin(uuid, appPackageName) == OK
                   ? DrmStatus(OK)
                   : mDrmHalHidl->createPlugin(uuid, appPackageName);
}
```

### 42.2.6 DrmHalAidl——AIDL 后端

`DrmHalAidl`（`frameworks/av/drm/libmediadrm/DrmHalAidl.cpp`，约 1,260 行）包含了完整的 AIDL 集成逻辑。初始化时，它使用 `AServiceManager` 发现 AIDL DRM HAL 服务，查询其支持的加密方案，并通过工厂实例化合适的 `IDrmPlugin`：

该类在框架遗留类型（`Vector<uint8_t>`、`KeyedVector<String8, String8>`）与 AIDL 类型（`std::vector<uint8_t>`、`std::vector<KeyValue>`）之间执行大量类型转换。`toKeyValueVector()` 和 `toKeyedVector()` 辅助函数处理这种转换：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmHalAidl.cpp
static std::vector<KeyValue> toKeyValueVector(
        const KeyedVector<String8, String8>& keyedVector) {
    std::vector<KeyValue> stdKeyedVector;
    for (size_t i = 0; i < keyedVector.size(); i++) {
        KeyValue keyValue;
        keyValue.key = toStdString(keyedVector.keyAt(i));
        keyValue.value = toStdString(keyedVector.valueAt(i));
        stdKeyedVector.push_back(keyValue);
    }
    return stdKeyedVector;
}
```

### 42.2.7 DrmSessionManager——资源管理

`DrmSessionManager`（`frameworks/av/drm/libmediadrm/DrmSessionManager.cpp`）管理 DRM 会话的生命周期，并与 Android 的 `ResourceManagerService` 集成，以便在资源压力下回收会话。

```mermaid
graph TB
    subgraph DrmSessionManager
        SM["DrmSessionManager<br/>Singleton"]
    end

    subgraph ResourceManagerService
        RMS[IResourceManagerService]
    end

    subgraph DP_SG["DRM Plugin"]
        DP[IDrmPlugin sessions]
    end

    SM -->|addResource| RMS
    SM -->|removeResource| RMS
    RMS -->|reclaimResource| SM
    SM -->|closeSession| DP
```

当会话打开时，管理器将其注册到 `ResourceManagerService` 中，作为 `kDrmSession` 资源：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmSessionManager.cpp
static std::vector<MediaResourceParcel> toResourceVec(
        const Vector<uint8_t> &sessionId, int64_t value) {
    using Type = aidl::android::media::MediaResourceType;
    using SubType = aidl::android::media::MediaResourceSubType;
    std::vector<MediaResourceParcel> resources;
    MediaResourceParcel resource{
            Type::kDrmSession, SubType::kUnspecifiedSubType,
            toStdVec<>(sessionId), value};
    resources.push_back(resource);
    return resources;
}
```

若系统 DRM 会话资源不足（许多 DRM 实现限制了并发会话数），`ResourceManagerService` 可以通过回调 `DrmSessionManager` 来回收优先级较低的应用程序的会话，后者关闭会话并向应用发送 `EVENT_SESSION_RECLAIMED` 事件。

### 42.2.8 DRM 事件传播

事件从 HAL 插件经由框架流向应用，通过 `IDrmPluginListener` AIDL 回调接口和 `DrmHalListener` 类实现：

```mermaid
sequenceDiagram
    participant Plugin as IDrmPlugin (HAL)
    participant Listener as DrmHalListener
    participant Metrics as MediaDrmMetrics
    participant Client as IDrmClient
    participant MediaDrm as MediaDrm (Java)
    participant App as Application

    Plugin->>Listener: onKeysChange(sessionId, keyStatusList, hasNewUsableKey)
    Listener->>Metrics: mKeyStatusChangeCounter.Increment()
    Listener->>Client: sendKeysChange(sessionId, keyStatusList, hasNewUsableKey)
    Client->>MediaDrm: postEventFromNative(KEY_STATUS_CHANGE, ...)
    MediaDrm->>App: onKeyStatusChange(md, sessionId, keyInfo, hasNewUsableKey)
```

`DrmHalListener` 将 AIDL 事件类型转换为框架事件类型，并为每个事件递增度量计数器：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmHalListener.cpp
::ndk::ScopedAStatus DrmHalListener::onEvent(
        EventTypeAidl eventTypeAidl,
        const std::vector<uint8_t>& sessionId,
        const std::vector<uint8_t>& data) {
    mMetrics->mEventCounter.Increment((uint32_t)eventTypeAidl);
    // ... dispatch to IDrmClient ...
}
```

### 42.2.9 预置（Provisioning）

某些 DRM 方案需要设备预置——这是一种一次性过程，设备从预置服务器获取唯一凭据。流程与密钥请求/响应模式相似：

1. 应用捕获来自 `openSession()` 或 `getKeyRequest()` 的 `NotProvisionedException`。
2. 调用 `getProvisionRequest()` 获取不透明的预置请求。
3. 将请求发送到预置服务器 URL。
4. 通过 `provideProvisionResponse()` 提供响应。

HAL 方法签名如下：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/IDrmPlugin.aidl
ProvisionRequest getProvisionRequest(
        in String certificateType, in String certificateAuthority);
```

### 42.2.10 安全停止（Secure Stops）

安全停止是一种强制实施并发流限制的机制。每次创建 `MediaCrypto` 对象时，HAL 插件都会持久化一个签名的会话记录。播放完成后，应用检索这些记录并将其转发给许可证服务器，服务器验证会话是否确实终止。

`IDrmPlugin` 接口提供了完整的安全停止生命周期：

| 方法 | 用途 |
|------|------|
| `getSecureStops()` | 获取所有安全停止记录 |
| `getSecureStopIds()` | 获取所有安全停止 ID |
| `getSecureStop(SecureStopId)` | 按 ID 获取特定安全停止 |
| `releaseSecureStops(OpaqueData)` | 通过服务器确认释放 |
| `releaseSecureStop(SecureStopId)` | 按 ID 释放特定停止 |
| `releaseAllSecureStops()` | 释放所有停止 |
| `removeSecureStop(SecureStopId)` | 无需服务器确认即移除 |
| `removeAllSecureStops()` | 无需确认即移除所有 |

### 42.2.11 离线许可证管理

离线许可证允许在无网络连接的情况下播放内容。框架提供了管理离线许可证状态的方法：

```java
// Key flow for offline licenses
// 1. Request offline keys
KeyRequest request = mediaDrm.getKeyRequest(
    sessionId, initData, mimeType, MediaDrm.KEY_TYPE_OFFLINE, null);

// 2. After providing response, receive a keySetId
byte[] keySetId = mediaDrm.provideKeyResponse(sessionId, response);

// 3. Later, restore offline keys to a new session
mediaDrm.restoreKeys(newSessionId, keySetId);

// 4. Query offline license state
List<KeySetId> offlineKeys = mediaDrm.getOfflineLicenseKeySetIds();
OfflineLicenseState state = mediaDrm.getOfflineLicenseState(keySetId);
```

`IDrmPlugin` HAL 支持三种离线许可证状态：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/OfflineLicenseState.aidl
enum OfflineLicenseState {
    UNKNOWN,   // Unable to determine the state
    USABLE,    // Keys available for decryption
    INACTIVE,  // Marked for release but not yet confirmed
}
```

### 42.2.12 插件路径解析

基于共享库的遗留插件从运行时确定的供应商特定路径加载：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmPluginPath.cpp
const char* getDrmPluginPath() {
    char value[PROPERTY_VALUE_MAX];
    if (property_get("drm.64bit.enabled", value, NULL) == 0) {
        return "/vendor/lib/mediadrm";
    } else {
        return "/vendor/lib64/mediadrm";
    }
}
```

`SharedLibrary` 类封装了 `dlopen`/`dlsym`：

```cpp
// Source: frameworks/av/drm/libmediadrm/SharedLibrary.cpp
SharedLibrary::SharedLibrary(const String8 &path) {
    mLibHandle = dlopen(path.c_str(), RTLD_NOW);
}

void *SharedLibrary::lookup(const char *symbol) const {
    if (!mLibHandle) return NULL;
    (void)dlerror();
    return dlsym(mLibHandle, symbol);
}
```

### 42.2.13 HAL 发现

`DrmUtils` 模块（`frameworks/av/drm/libmediadrm/DrmUtils.cpp`）负责发现可用的 DRM HAL 服务。它枚举 AIDL 和 HIDL 服务注册：

对于 HIDL，它遍历 `IDrmFactory` 接口的所有版本（1.0 到 1.4）：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmUtils.cpp
template <typename Hal, typename V, typename M>
void MakeHidlFactories(const uint8_t uuid[16], V& factories,
                       M& instances) {
    sp<HServiceManager> serviceManager =
            HServiceManager::getService();
    serviceManager->listManifestByInterface(
            Hal::descriptor,
            [&](const hidl_vec<hidl_string>& registered) {
                for (const auto& instance : registered) {
                    auto factory = Hal::getService(instance);
                    if (factory != nullptr) {
                        instances[instance.c_str()] = Hal::descriptor;
                        // ... check UUID support ...
                    }
                }
            });
}
```

对于 AIDL，发现过程使用 `AServiceManager` 查找已注册的 `android.hardware.drm.IDrmFactory` 服务。
## 42.3 DRM HAL（数字版权管理硬件抽象层）

### 42.3.1 HAL 的演进

DRM HAL 经历了显著的演进过程：

| 版本 | 接口 | 传输方式 | 说明 |
|------|------|----------|------|
| 1.0 | HIDL | hwbinder | 初始 DRM HAL |
| 1.1 | HIDL | hwbinder | 新增指标（DrmMetricGroup） |
| 1.2 | HIDL | hwbinder | 新增离线许可证管理 |
| 1.3 | HIDL | hwbinder | 新增日志消息 |
| 1.4 | HIDL | hwbinder | 新增带等级要求的 `requiresSecureDecoder` |
| AIDL V1 | AIDL | binder | 统一接口，稳定的 AIDL（已冻结） |
| AIDL V2（当前在 17） | AIDL | binder | 已冻结；新增 `ICryptoPlugin::getKeyHandle()` 和 `KeyHandleResult` 可打包类型 |

在 `hardware/interfaces/drm/aidl/Android.bp` 中，`versions_with_info` 块同时声明了 V1 和 V2，并且接口被标记为 `frozen: true`，因此 Android 17 将 V2 作为最高冻结的 AIDL DRM HAL 版本。第 42.8 节详细介绍了 V2 相对于 V1 的新增内容，以及框架如何通过版本门控来使用新方法。

目录结构反映了这一演进：

```
hardware/interfaces/drm/
    1.0/        HIDL v1.0 interfaces
    1.1/        HIDL v1.1 interfaces (extends 1.0)
    1.2/        HIDL v1.2 interfaces (extends 1.1)
    1.3/        HIDL v1.3 interfaces (extends 1.2)
    1.4/        HIDL v1.4 interfaces (extends 1.3)
    aidl/       Stable AIDL interfaces (current)
        android/hardware/drm/   AIDL source files
        aidl_api/               Frozen API snapshots
        vts/                    Vendor Test Suite
    common/     Shared utilities
```

### 42.3.2 IDrmFactory——入口点

`IDrmFactory` 是 HAL 的入口点。供应商注册一个或多个工厂服务；框架发现这些服务并使用工厂创建插件实例：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/IDrmFactory.aidl
@VintfStability
interface IDrmFactory {
    @nullable IDrmPlugin createDrmPlugin(
            in Uuid uuid, in String appPackageName);

    @nullable ICryptoPlugin createCryptoPlugin(
            in Uuid uuid, in byte[] initData);

    CryptoSchemes getSupportedCryptoSchemes();
}
```

`CryptoSchemes` 返回值向框架告知工厂支持的 UUID 和内容类型，以及每种 MIME 类型的最低和最高安全级别：

```mermaid
classDiagram
    class IDrmFactory {
        +createDrmPlugin(uuid, packageName) IDrmPlugin
        +createCryptoPlugin(uuid, initData) ICryptoPlugin
        +getSupportedCryptoSchemes() CryptoSchemes
    }

    class CryptoSchemes {
        +uuids: List~Uuid~
        +mimeTypes: List~SupportedContentType~
    }

    class SupportedContentType {
        +mime: String
        +minLevel: SecurityLevel
        +maxLevel: SecurityLevel
    }

    IDrmFactory --> CryptoSchemes
    CryptoSchemes --> SupportedContentType
```

### 42.3.3 IDrmPlugin——会话和密钥管理

`IDrmPlugin` 接口（`hardware/interfaces/drm/aidl/android/hardware/drm/IDrmPlugin.aidl`，约 750 行）是 DRM HAL 中最大的接口。它涵盖会话管理、密钥获取、预配、安全停留、属性访问、加密操作和指标。

完整方法清单：

**会话管理：**

| 方法 | 签名 |
|------|------|
| `openSession` | `byte[] openSession(in SecurityLevel securityLevel)` |
| `closeSession` | `void closeSession(in byte[] sessionId)` |
| `getNumberOfSessions` | `NumberOfSessions getNumberOfSessions()` |
| `getSecurityLevel` | `SecurityLevel getSecurityLevel(in byte[] sessionId)` |

**密钥管理：**

| 方法 | 签名 |
|------|------|
| `getKeyRequest` | `KeyRequest getKeyRequest(in byte[] scope, in byte[] initData, in String mimeType, in KeyType keyType, in KeyValue[] optionalParameters)` |
| `provideKeyResponse` | `KeySetId provideKeyResponse(in byte[] scope, in byte[] response)` |
| `removeKeys` | `void removeKeys(in byte[] sessionId)` |
| `restoreKeys` | `void restoreKeys(in byte[] sessionId, in KeySetId keySetId)` |
| `queryKeyStatus` | `List<KeyValue> queryKeyStatus(in byte[] sessionId)` |

**预配（Provisioning）：**

| 方法 | 签名 |
|------|------|
| `getProvisionRequest` | `ProvisionRequest getProvisionRequest(in String certificateType, in String certificateAuthority)` |
| `provideProvisionResponse` | `ProvideProvisionResponseResult provideProvisionResponse(in byte[] response)` |

**安全停留（Secure Stops）：**

| 方法 | 签名 |
|------|------|
| `getSecureStops` | `List<SecureStop> getSecureStops()` |
| `getSecureStopIds` | `List<SecureStopId> getSecureStopIds()` |
| `getSecureStop` | `SecureStop getSecureStop(in SecureStopId secureStopId)` |
| `releaseSecureStops` | `void releaseSecureStops(in OpaqueData ssRelease)` |
| `releaseSecureStop` | `void releaseSecureStop(in SecureStopId secureStopId)` |
| `releaseAllSecureStops` | `void releaseAllSecureStops()` |
| `removeSecureStop` | `void removeSecureStop(in SecureStopId secureStopId)` |
| `removeAllSecureStops` | `void removeAllSecureStops()` |

**离线许可证管理：**

| 方法 | 签名 |
|------|------|
| `getOfflineLicenseKeySetIds` | `List<KeySetId> getOfflineLicenseKeySetIds()` |
| `getOfflineLicenseState` | `OfflineLicenseState getOfflineLicenseState(in KeySetId keySetId)` |
| `removeOfflineLicense` | `void removeOfflineLicense(in KeySetId keySetId)` |

**属性：**

| 方法 | 签名 |
|------|------|
| `getPropertyString` | `String getPropertyString(in String propertyName)` |
| `getPropertyByteArray` | `byte[] getPropertyByteArray(in String propertyName)` |
| `setPropertyString` | `void setPropertyString(in String propertyName, in String value)` |
| `setPropertyByteArray` | `void setPropertyByteArray(in String propertyName, in byte[] value)` |

标准属性名称包括：

| 属性 | 类型 | 描述 |
|------|------|------|
| `vendor` | String | DRM 方案供应商名称 |
| `version` | String | DRM 方案版本 |
| `description` | String | 人类可读的描述 |
| `deviceUniqueId` | byte[] | 设备唯一标识符 |

**加密操作：**

| 方法 | 签名 |
|------|------|
| `encrypt` | `byte[] encrypt(in byte[] sessionId, in byte[] keyId, in byte[] input, in byte[] iv)` |
| `decrypt` | `byte[] decrypt(in byte[] sessionId, in byte[] keyId, in byte[] input, in byte[] iv)` |
| `sign` | `byte[] sign(in byte[] sessionId, in byte[] keyId, in byte[] message)` |
| `verify` | `boolean verify(in byte[] sessionId, in byte[] keyId, in byte[] message, in byte[] signature)` |
| `signRSA` | `byte[] signRSA(...)` |

**配置：**

| 方法 | 签名 |
|------|------|
| `setCipherAlgorithm` | `void setCipherAlgorithm(in byte[] sessionId, in String algorithm)` |
| `setMacAlgorithm` | `void setMacAlgorithm(in byte[] sessionId, in String algorithm)` |
| `getHdcpLevels` | `HdcpLevels getHdcpLevels()` |
| `requiresSecureDecoder` | `boolean requiresSecureDecoder(in String mime, in SecurityLevel level)` |

**指标与日志：**

| 方法 | 签名 |
|------|------|
| `getMetrics` | `List<DrmMetricGroup> getMetrics()` |
| `getLogMessages` | `List<LogMessage> getLogMessages()` |

**监听器：**

| 方法 | 签名 |
|------|------|
| `setListener` | `void setListener(in IDrmPluginListener listener)` |

### 42.3.4 ICryptoPlugin——解密引擎

`ICryptoPlugin` 接口（`hardware/interfaces/drm/aidl/android/hardware/drm/ICryptoPlugin.aidl`）负责实际解密内容样本。这是一个更加聚焦的接口：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/ICryptoPlugin.aidl
@VintfStability
interface ICryptoPlugin {
    int decrypt(in DecryptArgs args);
    List<LogMessage> getLogMessages();
    void notifyResolution(in int width, in int height);
    boolean requiresSecureDecoderComponent(in String mime);
    void setMediaDrmSession(in byte[] sessionId);
    void setSharedBufferBase(in SharedBuffer base);
    KeyHandleResult getKeyHandle(in byte[] keyId, in Mode mode);
}
```

`decrypt()` 方法是性能关键路径——播放期间每个加密媒体样本都会调用它。`DecryptArgs` 可打包类型将所有参数打包到一次 IPC 调用中：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/DecryptArgs.aidl
parcelable DecryptArgs {
    boolean secure;          // Whether a secure decoder is being used
    byte[] keyId;            // Key ID for decryption
    byte[] iv;               // Initialization vector
    Mode mode;               // UNENCRYPTED, AES_CTR, AES_CBC, AES_CBC_CTS
    Pattern pattern;         // CENC pattern (encrypt/skip block counts)
    SubSample[] subSamples;  // Clear and encrypted byte ranges
    SharedBuffer source;     // Input buffer reference
    long offset;             // Offset into source buffer
    DestinationBuffer destination;  // Output buffer (secure or non-secure)
}
```

`DecryptArgs` 中的 `secure` 标志控制输出是进入普通的共享内存缓冲区（`nonsecureMemory`）还是只能由硬件合成器和安全视频解码器访问的安全缓冲区句柄（`secureMemory`）。

### 42.3.5 IDrmPluginListener——异步事件

`IDrmPluginListener` 接口允许 HAL 插件向框架通知异步事件：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/IDrmPluginListener.aidl
@VintfStability
interface IDrmPluginListener {
    oneway void onEvent(in EventType eventType,
            in byte[] sessionId, in byte[] data);
    oneway void onExpirationUpdate(in byte[] sessionId,
            in long expiryTimeInMS);
    oneway void onKeysChange(in byte[] sessionId,
            in KeyStatus[] keyStatusList,
            in boolean hasNewUsableKey);
    oneway void onSessionLostState(in byte[] sessionId);
}
```

所有方法都是 `oneway`（即发即忘），以防止 HAL 阻塞在框架上。事件类型如下：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/EventType.aidl
enum EventType {
    PROVISION_REQUIRED,  // Device needs provisioning
    KEY_NEEDED,          // App needs to request keys
    KEY_EXPIRED,         // Keys have expired
    VENDOR_DEFINED,      // Vendor-specific event
    SESSION_RECLAIMED,   // Session reclaimed by resource manager
}
```

### 42.3.6 状态码

DRM HAL 定义了一套全面的状态码，覆盖所有故障模式：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/Status.aidl
enum Status {
    OK,
    ERROR_DRM_NO_LICENSE,
    ERROR_DRM_LICENSE_EXPIRED,
    ERROR_DRM_SESSION_NOT_OPENED,
    ERROR_DRM_CANNOT_HANDLE,
    ERROR_DRM_INVALID_STATE,
    BAD_VALUE,
    ERROR_DRM_NOT_PROVISIONED,
    ERROR_DRM_RESOURCE_BUSY,
    ERROR_DRM_INSUFFICIENT_OUTPUT_PROTECTION,
    ERROR_DRM_DEVICE_REVOKED,
    ERROR_DRM_DECRYPT,
    ERROR_DRM_UNKNOWN,
    ERROR_DRM_INSUFFICIENT_SECURITY,
    ERROR_DRM_FRAME_TOO_LARGE,
    ERROR_DRM_SESSION_LOST_STATE,
    ERROR_DRM_RESOURCE_CONTENTION,
    CANNOT_DECRYPT_ZERO_SUBSAMPLES,
    CRYPTO_LIBRARY_ERROR,
    GENERAL_OEM_ERROR,
    GENERAL_PLUGIN_ERROR,
    INIT_DATA_INVALID,
    KEY_NOT_LOADED,
    LICENSE_PARSE_ERROR,
    LICENSE_POLICY_ERROR,
    LICENSE_RELEASE_ERROR,
    LICENSE_REQUEST_REJECTED,
    LICENSE_RESTORE_ERROR,
    LICENSE_STATE_ERROR,
    MALFORMED_CERTIFICATE,
    MEDIA_FRAMEWORK_ERROR,
    MISSING_CERTIFICATE,
    PROVISIONING_CERTIFICATE_ERROR,
    PROVISIONING_CONFIGURATION_ERROR,
    PROVISIONING_PARSE_ERROR,
    PROVISIONING_REQUEST_REJECTED,
    RETRYABLE_PROVISIONING_ERROR,
    SECURE_STOP_RELEASE_ERROR,
    STORAGE_READ_FAILURE,
    STORAGE_WRITE_FAILURE,
}
```

这些状态码映射到 `MediaDrm.ErrorCodes` 和 `MediaCodec.CryptoException` 错误码中的 Java 错误码，为应用程序提供细粒度的故障信息。

### 42.3.7 AIDL 数据类型

DRM HAL 定义了众多 AIDL 可打包类型。以下是完整的类型层次结构：

```mermaid
classDiagram
    class DecryptArgs {
        +boolean secure
        +byte[] keyId
        +byte[] iv
        +Mode mode
        +Pattern pattern
        +SubSample[] subSamples
        +SharedBuffer source
        +long offset
        +DestinationBuffer destination
    }

    class SubSample {
        +int numBytesOfClearData
        +int numBytesOfEncryptedData
    }

    class Pattern {
        +int encryptBlocks
        +int skipBlocks
    }

    class SharedBuffer {
        +int bufferId
        +long offset
        +long size
    }

    class KeyRequest {
        +byte[] request
        +KeyRequestType requestType
        +String defaultUrl
    }

    class KeyStatus {
        +byte[] keyId
        +KeyStatusType type
    }

    class ProvisionRequest {
        +byte[] request
        +String defaultUrl
    }

    class DrmMetricGroup {
        +List~DrmMetric~ metrics
    }

    class DrmMetric {
        +String name
        +List~DrmMetricNamedValue~ attributes
        +List~DrmMetricNamedValue~ values
    }

    class LogMessage {
        +long timeMs
        +LogPriority priority
        +String message
    }

    DecryptArgs --> SubSample
    DecryptArgs --> Pattern
    DecryptArgs --> SharedBuffer
    DrmMetricGroup --> DrmMetric
    DrmMetric --> DrmMetricNamedValue
```

### 42.3.8 VTS 测试

DRM HAL 包含一套全面的供应商测试套件（VTS），用于验证 HAL 实现是否符合接口契约：

```
hardware/interfaces/drm/aidl/vts/
    drm_hal_common.cpp      Common test infrastructure (22 KB)
    drm_hal_test.cpp         Test cases (19 KB)
    drm_hal_test_main.cpp    Test entry point
    include/
        drm_hal_common.h    Test helper class definitions
```

VTS 测试执行了 `IDrmPlugin` 和 `ICryptoPlugin` 上的每个方法，验证了成功路径和错误路径的正确行为。

---
## 42.4 Widevine DRM

### 42.4.1 概述

Widevine 是 Google 的 DRM 技术，也是 Android 上部署最广泛的内容保护系统。它是一个专有的闭源实现，但其架构通过其实现的公开 DRM HAL 接口得到了良好的文档化。Widevine 由 UUID `edef8ba9-79d6-4ace-a3c8-27dcd51d21ed` 标识。

### 42.4.2 安全级别：L1、L2、L3

Widevine 定义了三个安全级别，分别映射到 HAL 的 `SecurityLevel` 枚举：

| Widevine 级别 | HAL SecurityLevel | 要求 |
|---------------|------------------|------|
| **L1** | `HW_SECURE_ALL` | 所有加密操作和内容处理均在 TEE 中完成。密钥和解密后的内容绝不会离开安全硬件。高清/4K/HDR 内容必须使用此级别。 |
| **L2** | `HW_SECURE_CRYPTO` | 加密操作在 TEE 中完成，但解码在软件中完成。密钥在硬件中受保护，但解密后的内容 CPU 可访问。实际中很少使用。 |
| **L3** | `SW_SECURE_CRYPTO` | 所有操作在软件中完成，使用白盒加密混淆。无硬件安全保护。大多数许可策略限制为标清分辨率。 |

**Widevine L1 —— HW_SECURE_ALL 数据路径：**

```mermaid
graph TB
    L1_APP[Application] --> L1_FW[DRM Framework]
    L1_FW --> L1_WV[Widevine HAL]
    L1_WV --> L1_OEM[OEMCrypto in TEE]
    L1_OEM --> L1_DEC[Secure Video Decoder]
    L1_DEC --> L1_DISP[Secure Display Path]
    style L1_OEM fill:#4a9,stroke:#333,color:#fff
    style L1_DEC fill:#4a9,stroke:#333,color:#fff
    style L1_DISP fill:#4a9,stroke:#333,color:#fff
```

**Widevine L3 —— SW_SECURE_CRYPTO 数据路径：**

```mermaid
graph TB
    L3_APP[Application] --> L3_FW[DRM Framework]
    L3_FW --> L3_WV[Widevine HAL]
    L3_WV --> L3_SW["Software Crypto<br/>Whitebox AES"]
    L3_SW --> L3_DEC[Software Decoder]
    L3_DEC --> L3_DISP[Normal Display]
    style L3_SW fill:#d84,stroke:#333,color:#fff
    style L3_DEC fill:#d84,stroke:#333,color:#fff
```

### 42.4.3 TEE 集成

对于 L1 安全级别，Widevine 依赖于 OEMCrypto，这是一个标准化的接口，设备制造商在其可信执行环境（TEE）中实现该接口——通常是 ARM TrustZone 或类似的硬件隔离环境。

OEMCrypto 提供：

1. **设备密钥存储**：制造过程中，每个设备唯一的 RSA 密钥对存储在硬件保护的存储中。
2. **会话密钥派生**：内容密钥由许可证服务器使用设备的公钥加密（封装），并在 TEE 内部解封。
3. **内容解密**：媒体样本的 AES-CTR 或 AES-CBC 解密完全在安全世界中完成。
4. **输出保护执行**：TEE 在允许渲染解密内容之前，验证显示输出的 HDCP 级别。
5. **安全缓冲区管理**：解密的视频帧写入安全内存区域，普通世界 CPU 无法读取这些区域。

```mermaid
graph LR
    subgraph "Normal World (Android)"
        APP[App] --> FW[DRM Framework]
        FW --> WV[Widevine Plugin]
    end

    subgraph "Secure World (TEE)"
        OEM[OEMCrypto API]
        KS["Key Storage<br/>RSA device key"]
        DEC[AES Decryptor]
        SB[Secure Buffers]
    end

    WV -->|SMC / TEE Client API| OEM
    OEM --> KS
    OEM --> DEC
    DEC --> SB

    subgraph "Hardware"
        SVD[Secure Video Decoder]
        HDCP[HDCP TX]
        DISP[Display]
    end

    SB --> SVD
    SVD --> HDCP
    HDCP --> DISP
```

### 42.4.4 配置流程

Widevine 设备通过两种方式进行配置：

1. **工厂配置**：在设备制造过程中，将唯一的设备证书（包含设备的 RSA 公钥和来自 Widevine 的证明）写入 TEE 的安全存储中。这是 L1 设备的标准方法。

2. **在线配置**：如果设备证书不存在（或对于 L3 设备），设备可以在运行时请求配置。`getProvisionRequest()` / `provideProvisionResponse()` HAL 方法处理此流程。

### 42.4.5 许可证请求结构

Widevine 许可证请求包含：

- 设备证书（证明设备身份和安全级别）
- 内容标识（来自 PSSH 数据）
- 请求的密钥类型（流式或离线）
- HDCP 和输出保护能力
- 客户端信息（应用包名、设备型号）

许可证服务器根据内容所有者的策略评估这些信息，并返回针对该设备加密的、作用域适当的内容密钥。

### 42.4.6 HDCP 执行

Widevine 通过 `getHdcpLevels()` 方法强制执行 HDCP（高带宽数字内容保护）：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/IDrmPlugin.aidl
HdcpLevels getHdcpLevels();
```

该方法返回当前协商的 HDCP 级别（取决于连接的显示器）以及设备支持的最大 HDCP 级别。内容策略可能要求特定的 HDCP 级别（例如，4K 内容需要 HDCP 2.2），DRM 插件必须强制执行这些要求，如果未满足则返回 `ERROR_DRM_INSUFFICIENT_OUTPUT_PROTECTION`。

### 42.4.7 与 MediaCodec 集成

当 Widevine 报告需要安全解码器时（通过 `requiresSecureDecoderComponent()` 返回 `true`），必须使用以下代码配置 `MediaCodec`：

```java
codec.configure(format, surface, mediaCrypto,
        MediaCodec.CONFIGURE_FLAG_SECURE);
```

这会触发编解码器分配安全输入和输出缓冲区。加密输入通过 `ICryptoPlugin::decrypt()` 调用解密，其中 `DecryptArgs.secure = true`，解密后的输出直接进入安全缓冲区，只有硬件视频解码器和显示合成器可以访问。

---
## 42.5 ClearKey DRM 插件

### 42.5.1 目的与设计

ClearKey 是 AOSP 中包含的参考 DRM 实现。它使用通过 JSON Web 密钥（JWK）传递的未加密（"clear"）密钥来实现 ISO/IEC 23001-7 通用加密标准。它的作用有三：

1. **测试**：开发者可以在没有商业 DRM 服务器的情况下测试 DRM 播放流程。
2. **合规性**：验证 DRM 框架接口是否正常工作。
3. **参考**：展示如何实现一个 DRM HAL 插件。

ClearKey 支持两个 UUID：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/common/ClearKeyUUID.cpp
const std::array<uint8_t, 16> kCommonPsshBoxUUID{
    0x10,0x77,0xEF,0xEC,0xC0,0xB2,0x4D,0x02,
    0xAC,0xE3,0x3C,0x1E,0x52,0xE2,0xFB,0x4B
};

const std::array<uint8_t, 16> kClearKeyUUID{
    0xE2,0x71,0x9D,0x58,0xA9,0x85,0xB3,0xC9,
    0x78,0x1A,0xB0,0x30,0xAF,0x78,0xD3,0x0E
};
```

### 42.5.2 源代码结构

```
frameworks/av/drm/mediadrm/plugins/clearkey/
    aidl/                      AIDL HAL implementation (current)
        Service.cpp            Binder service entry point
        DrmFactory.cpp         IDrmFactory implementation
        DrmPlugin.cpp          IDrmPlugin implementation (41 KB)
        CryptoPlugin.cpp       ICryptoPlugin implementation (10 KB)
        CreatePluginFactories.cpp
        include/
            DrmFactory.h
            DrmPlugin.h
            CryptoPlugin.h
            AidlUtils.h
            AidlClearKeryProperties.h
    common/                    Shared code between AIDL and legacy impls
        AesCtrDecryptor.cpp    AES-CTR decryption using OpenSSL
        ClearKeyUUID.cpp       UUID definitions
        InitDataParser.cpp     PSSH/CENC init data parsing
        JsonWebKey.cpp         JWK parsing
        Session.cpp            Session key management
        SessionLibrary.cpp     Session storage
        DeviceFiles.cpp        Offline license persistence
        MemoryFileSystem.cpp   In-memory file system for testing
        Base64.cpp             Base64 encoding/decoding
        Buffer.cpp             Buffer utilities
        Utils.cpp              Miscellaneous helpers
        include/clearkeydrm/
            AesCtrDecryptor.h
            ClearKeyTypes.h
            ClearKeyDrmProperties.h
            Session.h
            SessionLibrary.h
            ...
    default/                   Legacy HIDL implementation
        ...
```

### 42.5.3 服务入口点

ClearKey HAL 作为一个独立的 binder 服务运行：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/Service.cpp
int main(int /*argc*/, char* argv[]) {
    InitLogging(argv, LogdLogger());
    ABinderProcess_setThreadPoolMaxThreadCount(8);

    std::shared_ptr<DrmFactory> drmFactory = createDrmFactory();
    const std::string drmInstance =
            std::string() + DrmFactory::descriptor + "/clearkey";
    binder_status_t status = AServiceManager_addService(
            drmFactory->asBinder().get(), drmInstance.c_str());
    CHECK(status == STATUS_OK);

    ABinderProcess_joinThreadPool();
    return EXIT_FAILURE;  // should not be reached
}
```

该服务在 binder 服务管理器中注册为 `android.hardware.drm.IDrmFactory/clearkey`。

### 42.5.4 DrmFactory——插件创建

ClearKey `DrmFactory` 验证 UUID 并创建插件实例：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmFactory.cpp
::ndk::ScopedAStatus DrmFactory::createDrmPlugin(
        const Uuid& in_uuid, const string& in_appPackageName,
        shared_ptr<IDrmPlugin>* _aidl_return) {
    if (!isClearKeyUUID(in_uuid.uuid.data())) {
        *_aidl_return = nullptr;
        return toNdkScopedAStatus(Status::BAD_VALUE);
    }
    shared_ptr<DrmPlugin> plugin =
            ::ndk::SharedRefBase::make<DrmPlugin>(
                    SessionLibrary::get());
    *_aidl_return = plugin;
    return toNdkScopedAStatus(Status::OK);
}
```

工厂还报告支持的 MIME 类型和安全级别：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmFactory.cpp
::ndk::ScopedAStatus DrmFactory::getSupportedCryptoSchemes(
        CryptoSchemes* _aidl_return) {
    CryptoSchemes schemes{};
    for (const auto& uuid : getSupportedCryptoSchemes()) {
        schemes.uuids.push_back({uuid});
    }
    for (auto mime : {kIsoBmffVideoMimeType, kIsoBmffAudioMimeType,
                      kCencInitDataFormat, kWebmVideoMimeType,
                      kWebmAudioMimeType, kWebmInitDataFormat}) {
        const auto minLevel = SecurityLevel::SW_SECURE_CRYPTO;
        const auto maxLevel = SecurityLevel::SW_SECURE_CRYPTO;
        schemes.mimeTypes.push_back({mime, minLevel, maxLevel});
    }
    *_aidl_return = schemes;
    return ndk::ScopedAStatus::ok();
}
```

注意，ClearKey 仅支持 `SW_SECURE_CRYPTO`——它是一个纯软件插件，没有硬件安全支撑。

### 42.5.5 DrmPlugin——会话与密钥管理

ClearKey `DrmPlugin`（`frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmPlugin.cpp`，约1100行）实现了完整的 `IDrmPlugin` 接口。关键方面：

**初始化：**

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmPlugin.cpp
DrmPlugin::DrmPlugin(SessionLibrary* sessionLibrary)
    : mSessionLibrary(sessionLibrary),
      mOpenSessionOkCount(0),
      mCloseSessionOkCount(0),
      mCloseSessionNotOpenedCount(0),
      mNextSecureStopId(kSecureStopIdStart),
      mMockError(Status::OK) {
    mPlayPolicy.clear();
    initProperties();
    mSecureStops.clear();
    mReleaseKeysMap.clear();
    std::srand(std::time(nullptr));
}
```

**属性初始化：**

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmPlugin.cpp
void DrmPlugin::initProperties() {
    mStringProperties.clear();
    mStringProperties[kVendorKey] = kAidlVendorValue;
    mStringProperties[kVersionKey] = kVersionValue;
    mStringProperties[kPluginDescriptionKey] = kAidlPluginDescriptionValue;
    mStringProperties[kAlgorithmsKey] = kAidlAlgorithmsValue;
    // ...
}
```

**安全停止管理：**

ClearKey 将安全停止作为测试环境实现（并非安全实现）：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmPlugin.cpp
// The secure stop in ClearKey implementation is not installed securely.
// This function merely creates a test environment for testing secure
// stops APIs.
void DrmPlugin::installSecureStop(
        const std::vector<uint8_t>& sessionId) {
    Mutex::Autolock lock(mSecureStopLock);
    ClearkeySecureStop clearkeySecureStop;
    clearkeySecureStop.id = uint32ToVector(++mNextSecureStopId);
    clearkeySecureStop.data.assign(sessionId.begin(),
                                    sessionId.end());
    mSecureStops.insert(std::pair<std::vector<uint8_t>,
            ClearkeySecureStop>(clearkeySecureStop.id,
                                clearkeySecureStop));
}
```

### 42.5.6 CryptoPlugin——解密

ClearKey `CryptoPlugin`（`frameworks/av/drm/mediadrm/plugins/clearkey/aidl/CryptoPlugin.cpp`）实现实际解密。它支持两种模式：

1. **UNENCRYPTED**（`Mode::UNENCRYPTED`）：简单复制明文数据字节。
2. **AES_CTR**（`Mode::AES_CTR`）：使用 AES-128-CTR 模式解密。

`decrypt` 方法展示了完整流程：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/CryptoPlugin.cpp
::ndk::ScopedAStatus CryptoPlugin::decrypt(
        const DecryptArgs& in_args, int32_t* _aidl_return) {
    *_aidl_return = 0;

    // ClearKey does not support secure decryption
    if (in_args.secure) {
        return toNdkScopedAStatus(Status::ERROR_DRM_CANNOT_HANDLE,
                "secure decryption is not supported with ClearKey");
    }

    // Validate source and destination buffers...
    // (buffer bounds checking with overflow protection)

    if (in_args.mode == Mode::UNENCRYPTED) {
        // Copy clear data directly
        size_t offset = 0;
        for (size_t i = 0; i < in_args.subSamples.size(); ++i) {
            const SubSample& subSample = in_args.subSamples[i];
            if (subSample.numBytesOfClearData != 0) {
                memcpy(destPtr + offset, srcPtr + offset,
                       subSample.numBytesOfClearData);
                offset += subSample.numBytesOfClearData;
            }
        }
        *_aidl_return = static_cast<ssize_t>(offset);
        return toNdkScopedAStatus(Status::OK);

    } else if (in_args.mode == Mode::AES_CTR) {
        // Delegate to Session::decrypt which uses AesCtrDecryptor
        auto res = mSession->decrypt(
                in_args.keyId.data(), in_args.iv.data(),
                srcPtr, destPtr,
                clearDataLengths, encryptedDataLengths,
                &bytesDecrypted);
        // ...
    }
}
```

注意大量使用 `__builtin_add_overflow` 进行的溢出保护检查。每个检查都引用特定的安全公告（例如 `android_errorWriteLog(0x534e4554, "176496160")`），表明这些边界检查是为了应对真实漏洞而添加的。

### 42.5.7 AES-CTR 解密实现

实际 AES-CTR 解密使用 OpenSSL：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/common/AesCtrDecryptor.cpp
CdmResponseType AesCtrDecryptor::decrypt(
        const std::vector<uint8_t>& key, const Iv iv,
        const uint8_t* source, uint8_t* destination,
        const std::vector<int32_t>& clearDataLengths,
        const std::vector<int32_t>& encryptedDataLengths,
        size_t* bytesDecryptedOut) {

    if (key.size() != kBlockSize ||
        clearDataLengths.size() != encryptedDataLengths.size()) {
        return clearkeydrm::ERROR_DECRYPT;
    }

    uint32_t blockOffset = 0;
    uint8_t previousEncryptedCounter[kBlockSize];
    memset(previousEncryptedCounter, 0, kBlockSize);

    size_t offset = 0;
    AES_KEY opensslKey;
    AES_set_encrypt_key(key.data(), kBlockBitCount, &opensslKey);
    Iv opensslIv;
    memcpy(opensslIv, iv, sizeof(opensslIv));

    for (size_t i = 0; i < clearDataLengths.size(); ++i) {
        int32_t numBytesOfClearData = clearDataLengths[i];
        if (numBytesOfClearData > 0) {
            memcpy(destination + offset, source + offset,
                   numBytesOfClearData);
            offset += numBytesOfClearData;
        }
        int32_t numBytesOfEncryptedData = encryptedDataLengths[i];
        if (numBytesOfEncryptedData > 0) {
            AES_ctr128_encrypt(source + offset,
                               destination + offset,
                               numBytesOfEncryptedData,
                               &opensslKey, opensslIv,
                               previousEncryptedCounter,
                               &blockOffset);
            offset += numBytesOfEncryptedData;
        }
    }

    *bytesDecryptedOut = offset;
    return clearkeydrm::OK;
}
```

该实现按顺序处理子样本：明文数据通过 `memcpy` 复制，加密数据则使用 OpenSSL 的 `AES_ctr128_encrypt()` 进行解密。IV 计数器状态在子样本之间保持，以确保 CTR 模式的正确操作。

### 42.5.8 JSON Web 密钥（JWK）处理

ClearKey 使用 JSON Web 密钥进行密钥传递。密钥响应格式为：

```json
{
    "keys": [
        {
            "kty": "oct",
            "kid": "<base64url-encoded key ID>",
            "k": "<base64url-encoded key value>"
        }
    ],
    "type": "temporary"
}
```

`JsonWebKey` 解析器（`frameworks/av/drm/mediadrm/plugins/clearkey/common/JsonWebKey.cpp`）从该 JSON 结构中提取密钥 ID 和密钥值。

对于离线许可证，`type` 字段为 `"persistent-license"`：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmPlugin.cpp
const std::string kOfflineLicense("\"type\":\"persistent-license\"");
```

### 42.5.9 会话架构

```mermaid
classDiagram
    class SessionLibrary {
        -map sessions
        +get() SessionLibrary
        +createSession() Session
        +findSession(id) Session
        +destroySession(session)
        +numOpenSessions() uint32_t
    }

    class Session {
        -sessionId: vector~uint8_t~
        -keyMap: KeyMap
        -mockError: CdmResponseType
        +decrypt(keyId, iv, src, dst, clear, enc, out) CdmResponseType
        +getKeyRequest(initData, mimeType) Status
        +provideKeyResponse(response) Status
    }

    class AesCtrDecryptor {
        +decrypt(key, iv, src, dst, clear, enc, out) CdmResponseType
    }

    SessionLibrary "1" --> "*" Session
    Session --> AesCtrDecryptor
```

`SessionLibrary` 是一个单例，管理所有打开的会话。每个 `Session` 持有自己的密钥映射，并将解密委托给 `AesCtrDecryptor`。

### 42.5.10 构建 ClearKey

ClearKey 可以构建为持久服务或惰性（按需）服务：

```makefile
# Source: frameworks/av/drm/mediadrm/plugins/clearkey/service.mk
# Persistent service configuration
```

VINTF 清单声明：

```xml
<!-- Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/
     android.hardware.drm-service.clearkey.xml -->
<manifest version="1.0" type="device">
    <hal format="aidl">
        <name>android.hardware.drm</name>
        <fqname>IDrmFactory/clearkey</fqname>
    </hal>
</manifest>
```

### 42.5.11 ClearKey 与生产级 DRM 对比

下表突出显示了 ClearKey 实现的功能与生产级 DRM 系统（如 Widevine）必须提供的功能之间的差异：

| 特性 | ClearKey | Widevine (L1) |
|------|----------|---------------|
| 密钥传输 | 明文 JSON | 加密（设备密钥） |
| 密钥存储 | 内存中 | TEE 安全存储 |
| 解密 | 正常世界的 OpenSSL | TEE 中的 OEMCrypto |
| 安全缓冲区 | 不支持 | 需要 |
| 安全级别 | 仅 SW_SECURE_CRYPTO | 最高至 HW_SECURE_ALL |
| HDCP 执行 | 无（HDCP_NONE） | 完整（HDCP 2.2+） |
| 预配 | 不需要 | 工厂 + 在线 |
| 输出保护 | 无 | HDCP + 安全显示路径 |
| 离线许可证 | 模拟（内存文件系统） | 持久安全存储 |
| 安全停止 | 测试实现 | 加密签名 |

---
## 42.6 安全编解码路径（Secure Codec Path）

### 42.6.1 内容保护问题（The Content Protection Problem）

当受 DRM 保护的内容被解密用于播放时，解密后的帧不得被应用程序代码或设备上运行的其他软件访问。如果应用程序能够读取原始的已解码帧，则可能记录并重新分发内容，从而违背 DRM 的初衷。安全编解码路径确保解密后的内容在从解密到显示的整个过程中都流经硬件保护的内存。

### 42.6.2 加密缓冲区流程（Encrypted Buffer Flow）

从加密媒体到屏幕的路径涉及多个转换阶段：

```mermaid
graph LR
    subgraph "Non-Secure Memory"
        A["Encrypted Media<br/>from network/storage"]
        B["MediaExtractor<br/>encrypted samples"]
    end

    subgraph "Shared Memory (Ashmem)"
        C["Encrypted Input Buffer<br/>SharedBuffer"]
    end

    subgraph "ICryptoPlugin"
        D{decrypt}
    end

    subgraph "Secure Memory"
        E["Decrypted Frame<br/>secure handle"]
    end

    subgraph "Secure Hardware"
        F[Secure Video Decoder]
        G[Protected Compositor]
        H[HDCP-Protected Output]
    end

    A --> B --> C --> D
    D -->|secure=true| E
    D -->|secure=false| C2[Non-secure output]
    E --> F --> G --> H
```

### 42.6.3 CryptoInfo 与 queueSecureInputBuffer

当应用程序将一个加密缓冲区入队到 `MediaCodec` 时，需要提供一个描述加密信息的 `CryptoInfo` 对象：

```java
MediaCodec.CryptoInfo cryptoInfo = new MediaCodec.CryptoInfo();
cryptoInfo.set(
    numSubSamples,        // number of subsamples
    numBytesOfClearData,  // int[] clear bytes per subsample
    numBytesOfEncryptedData, // int[] encrypted bytes per subsample
    keyId,                // 16-byte key identifier
    iv,                   // 16-byte initialization vector
    MediaCodec.CRYPTO_MODE_AES_CTR  // encryption mode
);

// For pattern encryption (CENC pattern mode)
cryptoInfo.setPattern(new MediaCodec.CryptoInfo.Pattern(
    encryptBlocks,  // number of 16-byte blocks to encrypt
    skipBlocks      // number of 16-byte blocks to skip
));

codec.queueSecureInputBuffer(bufferIndex, 0, cryptoInfo,
        presentationTimeUs, 0);
```

### 42.6.4 子样本结构（Subsample Structure）

公共加密标准（Common Encryption, CENC）定义了一种子样本结构，其中每个媒体样本由交替的明文区域和加密区域组成：

```mermaid
graph LR
    subgraph "Media Sample"
        S1["Clear: NAL header<br/>10 bytes"] --> S2["Encrypted: NAL body<br/>4086 bytes"]
        S2 --> S3["Clear: NAL header<br/>5 bytes"] --> S4["Encrypted: NAL body<br/>2043 bytes"]
    end
```

在硬件抽象层（HAL）中，这一结构由 `SubSample` 数组表示：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/SubSample.aidl
parcelable SubSample {
    int numBytesOfClearData;
    int numBytesOfEncryptedData;
}
```

明文部分（通常为 H.264/H.265 的 NAL 单元头部）保持未加密状态，以便编解码器无需解密即可解析流结构。

### 42.6.5 模式加密（Pattern Encryption，CENC 模式模式）

现代 CENC 定义了一种模式模式，加密过程在固定大小的块上交替进行：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/Pattern.aidl
parcelable Pattern {
    int encryptBlocks;  // number of 16-byte blocks to encrypt
    int skipBlocks;     // number of 16-byte blocks to leave clear
}
```

例如，模式 `{1, 9}` 表示加密一个 16 字节块，然后跳过九个块，在加密部分中重复进行。这降低了计算开销，同时仍能在视觉上保护内容（因为即使是视频帧的部分加密也足以使其不可观看）。

### 42.6.6 共享缓冲区架构（Shared Buffer Architecture）

`ICryptoPlugin` 使用共享内存将加密数据从框架传递到 HAL 插件进行解密：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/SharedBuffer.aidl
parcelable SharedBuffer {
    int bufferId;    // Identifies which shared memory region
    long offset;     // Offset within the region
    long size;       // Size of data
}
```

`setSharedBufferBase()` 方法用于建立内存映射：

```
// From ICryptoPlugin.aidl
void setSharedBufferBase(in SharedBuffer base);
```

每个加密插件可以有多个共享缓冲区，通过 `bufferId` 进行区分。`CryptoHalAidl` 层会对缓冲区边界进行校验，以防止越界访问：

```cpp
// Source: frameworks/av/drm/libmediadrm/CryptoHalAidl.cpp
status_t CryptoHalAidl::checkSharedBuffer(
        const SharedBufferHidl& buffer) {
    int32_t seqNum = static_cast<int32_t>(buffer.bufferId);
    if (mHeapSizes.indexOfKey(seqNum) < 0) {
        return UNKNOWN_ERROR;
    }
    size_t heapSize = mHeapSizes.valueFor(seqNum);
    if (heapSize < buffer.offset + buffer.size ||
        SIZE_MAX - buffer.offset < buffer.size) {
        android_errorWriteLog(0x534e4554, "76221123");
        return UNKNOWN_ERROR;
    }
    return OK;
}
```

### 42.6.7 目标缓冲区类型（Destination Buffer Types）

解密的输出可以发往两种类型的目标：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/DestinationBuffer.aidl
union DestinationBuffer {
    SharedBuffer nonsecureMemory;   // CPU-accessible shared memory
    NativeHandle secureMemory;      // Opaque handle to secure buffer
}
```

对于 L1（安全）播放，目标是一个 `secureMemory` 句柄。CPU 无法读取该内存，只有安全视频解码器硬件可以访问。对于 L3（非安全）播放，目标为 `nonsecureMemory`。

### 42.6.8 安全解码器选择（Secure Decoder Selection）

框架通过同时查询 DRM 插件和加密插件来确定是否使用安全解码器：

```mermaid
graph TB
    A[requiresSecureDecoder?] --> B{"IDrmPlugin::<br/>requiresSecureDecoder<br/>mime, level"}
    A --> C{"ICryptoPlugin::<br/>requiresSecureDecoderComponent<br/>mime"}

    B -->|true| D["Use secure codec<br/>CONFIGURE_FLAG_SECURE"]
    C -->|true| D
    B -->|false| E{Is secure preferred?}
    C -->|false| E
    E -->|yes| D
    E -->|no| F[Use normal codec]
```

### 42.6.9 分辨率通知（Resolution Notification）

`ICryptoPlugin::notifyResolution()` 方法用于通知插件当前的显示分辨率：

```
void notifyResolution(in int width, in int height);
```

这使插件能够执行基于分辨率的策略。例如，许可证可能允许在 L1 安全级别下播放 4K，但将 L3 限制为 480p。插件可以根据许可证策略检查分辨率，并在违反策略时返回 `ERROR_DRM_INSUFFICIENT_OUTPUT_PROTECTION` 或 `ERROR_DRM_INSUFFICIENT_SECURITY`。

### 42.6.10 密钥句柄优化（Key Handle Optimization）

V2 DRM HAL 为 `ICryptoPlugin` 增加了 `getKeyHandle()` 方法，用于支持解密与解码一体化的硬件路径：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/ICryptoPlugin.aidl
KeyHandleResult getKeyHandle(in byte[] keyId, in Mode mode);
```

该方法将一个密钥 ID 解析为不透明句柄（`KeyHandleResult.keyHandle`），该句柄可由融合了安全解密与解码的组件直接消费，而无需通过 `decrypt()` 路由每个样本。该句柄可以引用 TEE 内预加载的密钥，从而避免重复的密钥 ID 到密钥材料的解析。由于此方法仅存在于 AIDL HAL 的 V2 版本中，框架会进行版本门控；第 42.8 节将追踪该门控机制以及完整的 Android 17 管道实现。
## 42.7 DRM 指标与日志记录

### 42.7.1 指标架构

Android 的 DRM 框架包含一套全面的指标系统，用于追踪 DRM 操作的性能和可靠性，而不会暴露任何敏感内容或密钥材料。

```mermaid
graph TB
    subgraph "HAL Plugin"
        PM["Plugin Metrics<br/>IDrmPlugin::getMetrics"]
        PL["Plugin Logs<br/>IDrmPlugin::getLogMessages"]
    end

    subgraph "Framework - libmediadrm"
        DM["MediaDrmMetrics<br/>DrmMetrics.cpp"]
        DML2["DrmMetricsLogger<br/>DrmMetricsLogger.cpp"]
        DMC["DrmMetricsConsumer<br/>DrmMetricsConsumer.cpp"]
    end

    subgraph "System Services"
        MM[MediaMetrics Service]
        DS[dumpsys media.metrics]
    end

    subgraph "Application"
        APP[MediaDrm.getMetrics]
        PB[PersistableBundle]
    end

    PM -->|AIDL| DML2
    PL -->|AIDL| DML2
    DM --> DMC
    DML2 --> MM
    DM --> PB
    DMC --> PB
    PB --> APP
    MM --> DS
```

### 42.7.2 框架指标收集

`MediaDrmMetrics` 类（位于 `frameworks/av/drm/libmediadrm/DrmMetrics.cpp`）使用计数器和分布指标类型在框架层收集操作指标：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmMetrics.cpp
MediaDrmMetrics::MediaDrmMetrics()
    : mOpenSessionCounter("drm.mediadrm.open_session", "status"),
      mCloseSessionCounter("drm.mediadrm.close_session", "status"),
      mGetKeyRequestTimeUs("drm.mediadrm.get_key_request", "status"),
      mProvideKeyResponseTimeUs("drm.mediadrm.provide_key_response",
                                "status"),
      mGetProvisionRequestCounter(
              "drm.mediadrm.get_provision_request", "status"),
      mProvideProvisionResponseCounter(
              "drm.mediadrm.provide_provision_response", "status"),
      mKeyStatusChangeCounter("drm.mediadrm.key_status_change",
                              "key_status_type"),
      mEventCounter("drm.mediadrm.event", "event_type"),
      mGetDeviceUniqueIdCounter(
              "drm.mediadrm.get_device_unique_id", "status") {
}
```

跟踪的指标包括：

| 指标（Metric） | 类型（Type） | 描述（Description） |
|--------|------|-------------|
| `open_session` | 计数器（Counter） | 按状态统计的会话打开尝试次数 |
| `close_session` | 计数器（Counter） | 按状态统计的会话关闭尝试次数 |
| `get_key_request` | 分布（Distribution） | 密钥请求延迟（微秒） |
| `provide_key_response` | 分布（Distribution） | 密钥响应处理时间 |
| `get_provision_request` | 计数器（Counter） | 预置请求次数 |
| `provide_provision_response` | 计数器（Counter） | 预置响应次数 |
| `key_status_change` | 计数器（Counter） | 按类型统计的密钥状态事件 |
| `event` | 计数器（Counter） | 按类型统计的 DRM 事件 |
| `get_device_unique_id` | 计数器（Counter） | 设备 ID 请求次数 |

### 42.7.3 会话生命周期跟踪

框架会跟踪每个会话的开始和结束时间：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmMetrics.cpp
void MediaDrmMetrics::SetSessionStart(
        const Vector<uint8_t> &sessionId) {
    std::string sessionIdHex = ToHexString(sessionId);
    mSessionLifespans[sessionIdHex] =
        std::make_pair(GetCurrentTimeMs(), (int64_t)0);
}

void MediaDrmMetrics::SetSessionEnd(
        const Vector<uint8_t> &sessionId) {
    std::string sessionIdHex = ToHexString(sessionId);
    int64_t endTimeMs = GetCurrentTimeMs();
    if (mSessionLifespans.find(sessionIdHex) !=
            mSessionLifespans.end()) {
        mSessionLifespans[sessionIdHex] =
            std::make_pair(
                    mSessionLifespans[sessionIdHex].first,
                    endTimeMs);
    } else {
        mSessionLifespans[sessionIdHex] =
            std::make_pair((int64_t)0, endTimeMs);
    }
}
```

### 42.7.4 指标序列化

指标使用 Protocol Buffers 进行序列化，以实现高效的存储和传输：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmMetrics.cpp
status_t MediaDrmMetrics::GetSerializedMetrics(
        std::string *serializedMetrics) {
    DrmFrameworkMetrics metrics;

    mOpenSessionCounter.ExportValues(
        [&](const status_t status, const int64_t value) {
            auto *counter = metrics.add_open_session_counter();
            counter->set_count(value);
            counter->mutable_attributes()->set_error_code(status);
        });

    // ... export all metric types ...

    mGetKeyRequestTimeUs.ExportValues(
        [&](const status_t status, const EventStatistics &stats) {
            auto *metric = metrics.add_get_key_request_time_us();
            metric->set_min(stats.min);
            metric->set_max(stats.max);
            metric->set_mean(stats.mean);
            metric->set_operation_count(stats.count);
            metric->set_variance(
                    stats.sum_squared_deviation / stats.count);
            metric->mutable_attributes()->set_error_code(status);
        });

    for (const auto &sessionLifespan : mSessionLifespans) {
        auto *map = metrics.mutable_session_lifetimes();
        (*map)[sessionLifespan.first].set_start_time_ms(
            sessionLifespan.second.first);
        (*map)[sessionLifespan.first].set_end_time_ms(
            sessionLifespan.second.second);
    }

    return metrics.SerializeToString(serializedMetrics)
            ? OK : UNKNOWN_ERROR;
}
```

### 42.7.5 DrmMetricsLogger —— MediaMetrics 集成

`DrmMetricsLogger` 类（位于 `frameworks/av/drm/libmediadrm/DrmMetricsLogger.cpp`）是 `DrmHal` 的一个包装器，它会拦截每个 API 调用，捕获执行时间和结果码，并将它们上报给 `MediaMetrics` 服务：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmMetricsLogger.cpp
DrmMetricsLogger::DrmMetricsLogger(IDrmFrontend frontend)
    : mImpl(sp<DrmHal>::make()),
      mUuid(),
      mObjNonce(),
      mFrontend(frontend) {}
```

该记录器将 DRM 错误码转换为枚举值，以实现一致的报告：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmMetricsLogger.cpp
int MediaErrorToEnum(status_t err) {
    switch (err) {
        STATUS_CASE(DRM_UNKNOWN);
        STATUS_CASE(DRM_NO_LICENSE);
        STATUS_CASE(DRM_LICENSE_EXPIRED);
        STATUS_CASE(DRM_RESOURCE_BUSY);
        STATUS_CASE(DRM_INSUFFICIENT_OUTPUT_PROTECTION);
        STATUS_CASE(DRM_SESSION_NOT_OPENED);
        // ... 30+ error code mappings ...
    }
    return ENUM_DRM_UNKNOWN;
}
```

### 42.7.6 DrmMetricsConsumer —— PersistableBundle 导出

`DrmMetricsConsumer` 类（位于 `frameworks/av/drm/libmediadrm/DrmMetricsConsumer.cpp`）将指标转换为 `PersistableBundle` 对象，这些对象通过 `MediaDrm.getMetrics()` 返回给应用。

指标被组织成成功次数和错误次数：

```cpp
// Source: frameworks/av/drm/libmediadrm/DrmMetricsConsumer.cpp
template <typename T>
void ExportCounterMetric(const CounterMetric<T> &counter,
                         PersistableBundle *metrics) {
    std::string success_count_name =
            counter.metric_name() + ".ok.count";
    std::string error_count_name =
            counter.metric_name() + ".error.count";
    counter.ExportValues(
        [&](const status_t status, const int64_t value) {
            if (status == OK) {
                metrics->putLong(
                        String16(success_count_name.c_str()),
                        value);
            } else {
                int64_t total_errors(0);
                metrics->getLong(
                        String16(error_count_name.c_str()),
                        &total_errors);
                metrics->putLong(
                        String16(error_count_name.c_str()),
                        total_errors + value);
            }
        });
}
```

### 42.7.7 插件级指标

HAL 通过 `getMetrics()` 方法提供特定于插件的指标：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/DrmMetricGroup.aidl
parcelable DrmMetricGroup {
    List<DrmMetric> metrics;
}
```

每个 `DrmMetric` 包含一个名称、一组属性（维度）和一组值（测量结果）：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/DrmMetric.aidl
parcelable DrmMetric {
    String name;
    List<DrmMetricNamedValue> attributes;
    List<DrmMetricNamedValue> values;
}
```

AIDL 文档提供了具体示例：

```
DrmMetricGroup {
    metrics[0] {
        name: "buf_copy"
        attributes[0] {
            name: "size"
            type: INT64_TYPE
            int64Value: 1024
        }
        values[0] {
            componentName: "operation_count"
            type: INT64_TYPE
            int64Value: 75
        }
        values[1] {
            component_name: "average_time_seconds"
            type: DOUBLE_TYPE
            doubleValue: 0.00000042
        }
    }
}
```

### 42.7.8 日志消息

`IDrmPlugin` 和 `ICryptoPlugin` 都支持 `getLogMessages()`：

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/LogMessage.aidl
parcelable LogMessage {
    long timeMs;             // Timestamp in milliseconds since epoch
    LogPriority priority;    // ERROR, WARNING, INFO, DEBUG, VERBOSE
    String message;          // Human-readable message
}
```

这些日志消息旨在用于调试 DRM 问题，同时不会暴露敏感信息。应用可通过 `MediaDrm.getLogMessages()` 访问它们，并且可以包含在错误报告中。

### 42.7.9 应用错误码

Java 的 `MediaDrm.ErrorCodes` 类为应用提供结构化的错误信息：

```java
// Source: frameworks/base/media/java/android/media/MediaDrm.java
public final static class ErrorCodes {
    public static final int ERROR_UNKNOWN = 0;
    public static final int ERROR_NO_KEY = 1;
    public static final int ERROR_KEY_EXPIRED = 2;
    public static final int ERROR_RESOURCE_BUSY = 3;
    public static final int ERROR_INSUFFICIENT_OUTPUT_PROTECTION = 4;
    public static final int ERROR_SESSION_NOT_OPENED = 5;
    public static final int ERROR_UNSUPPORTED_OPERATION = 6;
    public static final int ERROR_INSUFFICIENT_SECURITY = 7;
    public static final int ERROR_FRAME_TOO_LARGE = 8;
    public static final int ERROR_LOST_STATE = 9;
    public static final int ERROR_CERTIFICATE_MALFORMED = 10;
    public static final int ERROR_CERTIFICATE_MISSING = 11;
    public static final int ERROR_CRYPTO_LIBRARY = 12;
    public static final int ERROR_GENERIC_OEM = 13;
    public static final int ERROR_GENERIC_PLUGIN = 14;
    public static final int ERROR_INIT_DATA = 15;
    public static final int ERROR_KEY_NOT_LOADED = 16;
    public static final int ERROR_LICENSE_PARSE = 17;
    public static final int ERROR_LICENSE_POLICY = 18;
    // ... more error codes ...
}
```

每个错误码在其 Javadoc 中都包含恢复指导。`MediaDrmStateException` 还携带供应商特定的错误码，可通过 `MediaDrmThrowable` 接口访问：

```java
// Source: frameworks/base/media/java/android/media/MediaDrm.java
public int getVendorError();    // Vendor-specific error code
public int getOemError();       // OEM-specific error code
public int getErrorContext();   // Additional error context
```

---
## 42.8 Android 17 中的 DRM HAL 变更

Android 17 并未改变上述 DRM 堆栈的结构。Java API、`libmediadrm`、双重 AIDL+HIDL 路由、ClearKey 以及安全编解码器路径均保持原样。变化的是 AIDL DRM HAL 合约：`android.hardware.drm` 接口现已在版本 2 处冻结，并且 V2 相对于 V1 的变更已贯穿整个框架。本节将精准确定 V2 的具体内容、框架在运行时如何发现该版本，以及它对安全解码路径的重要性。

### 42.8.1 AIDL DRM HAL 在 V2 冻结

DRM HAL 接口包在其构建文件中声明了版本。在 Android 17 中，该接口已冻结，声明的最高版本为 2：

```
// Source: hardware/interfaces/drm/aidl/Android.bp
aidl_interface {
    name: "android.hardware.drm",
    stability: "vintf",
    frozen: true,
    versions_with_info: [
        { version: "1", /* ... */ },
        { version: "2", /* ... */ },
    ],
}
```

匹配的 `aidl_api/android.hardware.drm/2/` 快照目录保存了冻结后的 V2 ABI。`frozen: true` 意味着 AIDL 工具链会拒绝任何未版本化的接口变更；新方法或字段必须作为未来的 V3 引入。同一构建文件中的便利默认值将 NDK 链接目标固定为 V2：

```
// Source: hardware/interfaces/drm/aidl/Android.bp
cc_defaults {
    name: "android.hardware.drm-media_drm-ndk-shared",
    shared_libs: ["android.hardware.drm-V2-ndk"],
}
```

### 42.8.2 V2 相对于 V1 的新增内容

对比两个冻结快照可以看出，V2 的变更很小且精准，仅限于 `ICryptoPlugin`：一个单一的新方法，以及该方法返回的一个新的可打包类型。

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/ICryptoPlugin.aidl
KeyHandleResult getKeyHandle(in byte[] keyId, in Mode mode);
```

```
// Source: hardware/interfaces/drm/aidl/android/hardware/drm/KeyHandleResult.aidl
@VintfStability
parcelable KeyHandleResult {
    /**
     * An opaque handle to the selected key.
     */
    byte[] keyHandle;
}
```

V1 的 `aidl_api` 快照中 `ICryptoPlugin` 有六个原始方法（`decrypt`、`getLogMessages`、`notifyResolution`、`requiresSecureDecoderComponent`、`setMediaDrmSession`、`setSharedBufferBase`）。V2 新增了 `getKeyHandle()` 作为第七个方法，并且 `KeyHandleResult.aidl` 文件只存在于版本 2 及更高版本中（其头部带有 2025 年版权）。没有其他接口（`IDrmFactory`、`IDrmPlugin`、`IDrmPluginListener`）在 V1 和 V2 之间发生变化。

`getKeyHandle()` 的目的是用于组合的解密与解码硬件路径。其合约指出，返回的句柄“由在同一步骤中执行解密和解码的组件使用”。无需为每个样本调用 `decrypt()` 并将解密后的字节传递给独立解码器，融合的安全组件可以将密钥解析为一个不透明句柄，然后驱动一个同时进行解密和解码的单一硬件操作，从而在整个过程中将内容保留在受保护内存中。

### 42.8.3 框架中的运行时版本门控

由于 V2 是 V1 的严格超集，框架不能盲目地对旧版插件调用 `getKeyHandle()`。Android 17 将该方法添加到完整的 `libmediadrm` 加密堆栈中，并根据协商的接口版本进行门控。统一的 `CryptoHal` 路由器在 AIDL 后端激活时转发到该后端，否则转发到 HIDL：

```cpp
// Source: frameworks/av/drm/libmediadrm/CryptoHal.cpp
DrmStatus CryptoHal::getKeyHandle(const uint8_t key[16], CryptoPlugin::Mode mode,
                                  size_t sourceSize, size_t offset,
                                  const CryptoPlugin::SubSample* subSamples,
                                  size_t numSubSamples, Vector<uint8_t>& keyHandle) {
    if (mCryptoHalAidl->initCheck() == OK)
        return mCryptoHalAidl->getKeyHandle(key, mode, sourceSize, offset, subSamples,
                                            numSubSamples, keyHandle);
    return mCryptoHalHidl->getKeyHandle(key, mode, sourceSize, offset, subSamples,
                                        numSubSamples, keyHandle);
}
```

AIDL 后端查询插件报告的接口版本，如果插件仅实现 V1，则拒绝该调用，返回 `ERROR_UNSUPPORTED`，而不是跨越插件无法满足的 Binder 调用：

```cpp
// Source: frameworks/av/drm/libmediadrm/CryptoHalAidl.cpp
int32_t version = 0;
if (mPlugin->getInterfaceVersion(&version).isOk() && version < 2) {
    return DrmStatus(ERROR_UNSUPPORTED, "getKeyHandle is not supported by the HAL");
}
```

在到达插件之前，`CryptoHalAidl::getKeyHandle()` 会执行与 `decrypt()` 相同的子样本和缓冲区边界验证，使用 `__builtin_add_overflow` 来拒绝可能整数溢出的子样本大小，并确认样本适合源缓冲区。然后它将 16 字节的密钥 ID 和密码模式转发给插件，并复制出不透明句柄：

```cpp
// Source: frameworks/av/drm/libmediadrm/CryptoHalAidl.cpp
KeyHandleResult result;
::ndk::ScopedAStatus statusAidl = mPlugin->getKeyHandle(keyIdAidl, aMode, &result);
status_t err = statusAidlToDrmStatus(statusAidl);
if (err != OK) { /* log and return */ }
keyHandle = toVector(result.keyHandle);
```

### 42.8.4 调用方与 ClearKey 行为

句柄路径由编解码器缓冲区通道驱动。`CCodecBufferChannel` 在其加密缓冲区附加路径中调用 `mCrypto->getKeyHandle()`，当 HAL 未提供句柄时，回退到正常的 `decrypt()` 流程：

```
// Source: frameworks/av/media/codec2/sfplugin/CCodecBufferChannel.cpp
const DrmStatus drmStatus = mCrypto->getKeyHandle(key, mode, size, offset, subSamples, ...);
```

```mermaid
sequenceDiagram
    participant CC as CCodecBufferChannel
    participant CH as CryptoHal
    participant CHA as CryptoHalAidl
    participant CP as ICryptoPlugin V2 (HAL)

    CC->>CH: getKeyHandle(key, mode, size, ...)
    CH->>CHA: getKeyHandle (AIDL backend active)
    CHA->>CP: getInterfaceVersion()
    alt version is less than 2
        CHA-->>CC: ERROR_UNSUPPORTED (fall back to decrypt)
    else version is 2 or higher
        CHA->>CP: getKeyHandle(keyId, mode)
        CP-->>CHA: KeyHandleResult{keyHandle}
        CHA-->>CC: opaque key handle
    end
```

AOSP 参考 ClearKey 插件确实实现了 V2 方法，但由于它是一个纯软件插件，没有融合的安全解码-解密模块，因此它只是拒绝：

```cpp
// Source: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/CryptoPlugin.cpp
::ndk::ScopedAStatus CryptoPlugin::getKeyHandle(const std::vector<uint8_t>& in_keyId,
        Mode in_mode, KeyHandleResult* _aidl_return) {
    // Clearkey plugin does not have key handle
    return toNdkScopedAStatus(Status::ERROR_DRM_CANNOT_HANDLE);
}
```

因此，即使设备上的 HAL 宣传支持 V2，没有硬件密钥句柄路径的方案（ClearKey，或任何仅 L3 的插件）也会返回 `ERROR_DRM_CANNOT_HANDLE`，编解码器通道将透明地使用每个样本的 `decrypt()` 路径。密钥句柄快速路径是针对硬件支持方案（如 Widevine L1）的机会性优化，而非对所有插件的新要求。
## 42.9 动手实践：数字版权管理（DRM）实验练习

### 42.9.1 练习1：查询支持的DRM方案

编写一个简单的 Android 应用程序，查询设备上可用的 DRM 方案：

```java
import android.media.MediaDrm;
import java.util.List;
import java.util.UUID;

public class DrmSchemeQuery {
    // Well-known DRM UUIDs
    private static final UUID WIDEVINE_UUID =
            new UUID(0xEDEF8BA979D64ACEL, 0xA3C827DCD51D21EDL);
    private static final UUID CLEARKEY_UUID =
            new UUID(0xE2719D58A985B3C9L, 0x781AB030AF78D30EL);
    private static final UUID COMMON_PSSH_UUID =
            new UUID(0x1077EFECC0B24D02L, 0xACE33C1E52E2FB4BL);

    public void querySchemes() {
        // Method 1: Check specific UUIDs
        System.out.println("Widevine supported: " +
                MediaDrm.isCryptoSchemeSupported(WIDEVINE_UUID));
        System.out.println("ClearKey supported: " +
                MediaDrm.isCryptoSchemeSupported(CLEARKEY_UUID));

        // Check with MIME type and security level
        System.out.println("Widevine MP4 L1: " +
                MediaDrm.isCryptoSchemeSupported(WIDEVINE_UUID,
                        "video/mp4",
                        MediaDrm.SECURITY_LEVEL_HW_SECURE_ALL));
        System.out.println("Widevine MP4 L3: " +
                MediaDrm.isCryptoSchemeSupported(WIDEVINE_UUID,
                        "video/mp4",
                        MediaDrm.SECURITY_LEVEL_SW_SECURE_CRYPTO));

        // Method 2: Enumerate all supported schemes
        List<UUID> schemes = MediaDrm.getSupportedCryptoSchemes();
        for (UUID uuid : schemes) {
            System.out.println("Supported scheme: " + uuid);
        }
    }
}
```

**观察要点：**

- 大多数 Android 设备会报告支持 Widevine 和 ClearKey。
- 安全级别检查可揭示设备是否具有 L1（硬件 TEE）支持。
- `getSupportedCryptoSchemes()` 返回所有已注册的 HAL 工厂 UUID。

### 42.9.2 练习2：使用 ExoPlayer 播放 ClearKey 加密内容

使用 ExoPlayer（现为 AndroidX Media3 的一部分）播放 ClearKey 加密的 DASH 内容：

```java
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.exoplayer.drm.DefaultDrmSessionManager;
import androidx.media3.exoplayer.drm.LocalMediaDrmCallback;
import androidx.media3.common.MediaItem;
import androidx.media3.common.C;

public class ClearKeyPlayback {

    // ClearKey license in JWK format (base64url-encoded)
    private static final String CLEARKEY_LICENSE =
        "{\"keys\":[" +
            "{\"kty\":\"oct\"," +
            "\"kid\":\"" + /* base64url key ID */ + "\"," +
            "\"k\":\"" + /* base64url key value */ + "\"}" +
        "],\"type\":\"temporary\"}";

    public void setupPlayer(Context context, SurfaceView surfaceView) {
        // Create DRM session manager for ClearKey
        DefaultDrmSessionManager drmSessionManager =
                new DefaultDrmSessionManager.Builder()
                        .setUuidAndExoMediaDrmProvider(
                                C.CLEARKEY_UUID,
                                FrameworkMediaDrm.DEFAULT_PROVIDER)
                        .build(new LocalMediaDrmCallback(
                                CLEARKEY_LICENSE.getBytes()));

        // Create player with DRM
        ExoPlayer player = new ExoPlayer.Builder(context)
                .build();
        player.setVideoSurfaceView(surfaceView);

        // Set DRM-protected media
        MediaItem mediaItem = new MediaItem.Builder()
                .setUri("https://example.com/content.mpd")
                .setDrmConfiguration(
                        new MediaItem.DrmConfiguration.Builder(
                                C.CLEARKEY_UUID)
                        .build())
                .build();

        player.setMediaItem(mediaItem);
        player.prepare();
        player.play();
    }
}
```

### 42.9.3 练习3：检查 DRM 属性

打开一个 DRM 会话并查询插件属性：

```java
import android.media.MediaDrm;
import android.os.PersistableBundle;

public class DrmPropertyInspector {

    private static final UUID WIDEVINE_UUID =
            new UUID(0xEDEF8BA979D64ACEL, 0xA3C827DCD51D21EDL);

    public void inspectProperties() throws Exception {
        MediaDrm drm = new MediaDrm(WIDEVINE_UUID);

        // Query standard properties
        String vendor = drm.getPropertyString("vendor");
        String version = drm.getPropertyString("version");
        String description = drm.getPropertyString("description");
        byte[] deviceId = drm.getPropertyByteArray("deviceUniqueId");

        System.out.println("Vendor: " + vendor);
        System.out.println("Version: " + version);
        System.out.println("Description: " + description);
        System.out.println("Device ID length: " + deviceId.length);

        // Open session and check security level
        byte[] sessionId = drm.openSession();
        int securityLevel = drm.getSecurityLevel(sessionId);
        System.out.println("Security level: " + securityLevel);

        // Get metrics
        PersistableBundle metrics = drm.getMetrics();
        // Inspect metric keys
        for (String key : metrics.keySet()) {
            System.out.println("Metric: " + key + " = " +
                    metrics.get(key));
        }

        // Get log messages (for debugging)
        java.util.List<MediaDrm.LogMessage> logs =
                drm.getLogMessages();
        for (MediaDrm.LogMessage log : logs) {
            System.out.println("Log [" + log.getTimestampMillis() +
                    "] " + log.getMessage());
        }

        drm.closeSession(sessionId);
        drm.close();
    }
}
```

### 42.9.4 练习4：使用 dumpsys 查看 HAL 接口

使用 `adb shell` 检查正在运行的 DRM HAL：

```bash
# List registered DRM HAL services
adb shell service list | grep drm

# Check ClearKey service status
adb shell dumpsys android.hardware.drm.IDrmFactory/clearkey

# View media DRM metrics
adb shell dumpsys media.metrics | grep -i drm

# List VINTF HAL declarations
adb shell lshal | grep drm

# Check service manager for DRM services
adb shell cmd drm_manager list
```

### 42.9.5 练习5：跟踪 DRM 操作

使用 `atrace` 和 `systrace` 在播放期间观察 DRM 操作：

```bash
# Enable DRM-related trace tags
adb shell atrace --async_start -c drm video

# Play DRM content, then stop tracing
adb shell atrace --async_stop > /tmp/drm_trace.txt

# View DRM-specific logs
adb logcat -s DrmHal:V DrmHalAidl:V CryptoHalAidl:V \
    clearkey-DrmPlugin:V clearkey-CryptoPlugin:V \
    DrmSessionManager:V DrmMetricsLogger:V
```

### 42.9.6 练习6：从源代码构建 ClearKey

从 AOSP 源代码构建 ClearKey HAL 插件：

```bash
# Navigate to the AOSP source tree
cd $AOSP_ROOT

# Build just the ClearKey plugin
m android.hardware.drm-service.clearkey

# The output binary will be at:
# out/target/product/*/vendor/bin/hw/
#     android.hardware.drm-service.clearkey

# Build the ClearKey VTS tests
m VtsHalDrmTargetTest

# Run VTS tests against ClearKey
adb shell /data/nativetest64/VtsHalDrmTargetTest/VtsHalDrmTargetTest \
    --hal_service_instance=android.hardware.drm.IDrmFactory/clearkey
```

### 42.9.7 练习7：监控 DRM 会话生命周期

编写一个基于监听器的监控器，跟踪所有 DRM 事件：

```java
import android.media.MediaDrm;
import java.util.List;

public class DrmSessionMonitor {

    private static final UUID WIDEVINE_UUID =
            new UUID(0xEDEF8BA979D64ACEL, 0xA3C827DCD51D21EDL);

    public void monitorSession() throws Exception {
        MediaDrm drm = new MediaDrm(WIDEVINE_UUID);

        // Register all listeners
        drm.setOnExpirationUpdateListener((md, sessionId, expiryTime) -> {
            System.out.println("Expiration update: session=" +
                    bytesToHex(sessionId) +
                    " expiry=" + expiryTime);
        }, null);

        drm.setOnKeyStatusChangeListener(
                (md, sessionId, keyInfo, hasNewUsableKey) -> {
            System.out.println("Key status change: session=" +
                    bytesToHex(sessionId) +
                    " hasUsableKey=" + hasNewUsableKey);
            for (MediaDrm.KeyStatus ks : keyInfo) {
                System.out.println("  Key " +
                        bytesToHex(ks.getKeyId()) +
                        " status=" + ks.getStatusCode());
            }
        }, null);

        drm.setOnSessionLostStateListener(
                (md, sessionId) -> {
            System.out.println("Session lost state: " +
                    bytesToHex(sessionId));
        }, null);

        drm.setOnEventListener((md, sessionId, event, extra, data) -> {
            System.out.println("DRM event: type=" + event +
                    " extra=" + extra);
        });

        // Open session and perform key exchange...
        byte[] sessionId = drm.openSession();
        // ... use session for playback ...

        drm.closeSession(sessionId);
        drm.close();
    }

    private String bytesToHex(byte[] bytes) {
        StringBuilder sb = new StringBuilder();
        for (byte b : bytes) {
            sb.append(String.format("%02x", b));
        }
        return sb.toString();
    }
}
```

### 42.9.8 练习8：检查 ClearKey 源代码

跟踪 ClearKey 从密钥请求到响应的完整流程，贯穿源代码：

```bash
# Step 1: Start at the factory
# File: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmFactory.cpp
# DrmFactory::createDrmPlugin() validates UUID, creates DrmPlugin

# Step 2: Session creation
# File: frameworks/av/drm/mediadrm/plugins/clearkey/common/SessionLibrary.cpp
# SessionLibrary::createSession() generates session ID

# Step 3: Key request generation
# File: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmPlugin.cpp
# DrmPlugin::getKeyRequest() parses PSSH init data

# Step 4: Init data parsing
# File: frameworks/av/drm/mediadrm/plugins/clearkey/common/InitDataParser.cpp
# InitDataParser::parse() extracts key IDs from PSSH/CENC

# Step 5: Key response processing
# DrmPlugin::provideKeyResponse() parses JWK

# Step 6: JWK parsing
# File: frameworks/av/drm/mediadrm/plugins/clearkey/common/JsonWebKey.cpp
# JsonWebKey::extractKeysFromJsonWebKeySet() decodes keys

# Step 7: Decryption
# File: frameworks/av/drm/mediadrm/plugins/clearkey/aidl/CryptoPlugin.cpp
# CryptoPlugin::decrypt() delegates to Session::decrypt()

# Step 8: AES-CTR decryption
# File: frameworks/av/drm/mediadrm/plugins/clearkey/common/AesCtrDecryptor.cpp
# AesCtrDecryptor::decrypt() uses OpenSSL AES_ctr128_encrypt
```

---
## 总结

Android 的 DRM 架构是一个多层系统，旨在满足内容保护、设备多样性和应用简洁性之间的冲突需求。

**关键架构决策：**

1. **基于 UUID 的抽象**：应用程序通过与方案无关的 API 与 DRM 交互。UUID 机制允许多个 DRM 系统在同一设备上共存。

2. **HAL 隔离**：加密实现在独立进程（可能位于 TEE 中）中运行，与应用程序代码隔离。AIDL HAL 提供了框架与供应商插件之间稳定的、有版本约定的契约。

3. **双后端兼容性**：`DrmHal` / `CryptoHal` 路由层同时支持 AIDL 和 HIDL 后端，支持从 HIDL 到 AIDL 的逐步迁移，而不会破坏现有的供应商实现。

4. **安全缓冲区管道**：对于 L1 安全级别，解密后的内容永远不会触及 CPU 可访问的内存。从解密到解码再到显示的整个路径都在硬件保护的内存中运行。

5. **全面的指标**：三层指标系统（框架计数器、插件指标、日志消息）提供了诊断可见性，同时不会损害内容安全。

**供进一步探索的关键源文件：**

| 组件 | 路径 |
|-----------|------|
| MediaDrm Java API | `frameworks/base/media/java/android/media/MediaDrm.java` |
| MediaCrypto Java API | `frameworks/base/media/java/android/media/MediaCrypto.java` |
| DrmHal (统一) | `frameworks/av/drm/libmediadrm/DrmHal.cpp` |
| DrmHalAidl | `frameworks/av/drm/libmediadrm/DrmHalAidl.cpp` |
| CryptoHalAidl | `frameworks/av/drm/libmediadrm/CryptoHalAidl.cpp` |
| DrmSessionManager | `frameworks/av/drm/libmediadrm/DrmSessionManager.cpp` |
| DrmMetrics | `frameworks/av/drm/libmediadrm/DrmMetrics.cpp` |
| DrmMetricsLogger | `frameworks/av/drm/libmediadrm/DrmMetricsLogger.cpp` |
| IDrmFactory AIDL | `hardware/interfaces/drm/aidl/android/hardware/drm/IDrmFactory.aidl` |
| IDrmPlugin AIDL | `hardware/interfaces/drm/aidl/android/hardware/drm/IDrmPlugin.aidl` |
| ICryptoPlugin AIDL | `hardware/interfaces/drm/aidl/android/hardware/drm/ICryptoPlugin.aidl` |
| SecurityLevel AIDL | `hardware/interfaces/drm/aidl/android/hardware/drm/SecurityLevel.aidl` |
| Status AIDL | `hardware/interfaces/drm/aidl/android/hardware/drm/Status.aidl` |
| ClearKey Factory | `frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmFactory.cpp` |
| ClearKey DrmPlugin | `frameworks/av/drm/mediadrm/plugins/clearkey/aidl/DrmPlugin.cpp` |
| ClearKey CryptoPlugin | `frameworks/av/drm/mediadrm/plugins/clearkey/aidl/CryptoPlugin.cpp` |
| ClearKey AES-CTR | `frameworks/av/drm/mediadrm/plugins/clearkey/common/AesCtrDecryptor.cpp` |
| ClearKey UUID | `frameworks/av/drm/mediadrm/plugins/clearkey/common/ClearKeyUUID.cpp` |
| VTS 测试 | `hardware/interfaces/drm/aidl/vts/drm_hal_test.cpp` |