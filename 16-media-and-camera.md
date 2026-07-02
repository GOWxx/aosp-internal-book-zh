# 第16章：媒体与视频管道

Android的媒体框架是AOSP中架构最复杂的子系统之一。
它跨越了从高级Java API（`MediaPlayer`、`MediaCodec`、`MediaRecorder`），
通过一个原生C++堆栈，包括Stagefright、Codec2框架、NuPlayer、Camera
服务、媒体提取器，以及直接与供应商提供的编解码器和摄像头硬件通信的硬件抽象层。在构成核心管道的大约50,000行C++代码中，你观看的每一帧视频、你听到的每一个音频样本、你拍摄的每一张照片，都要经过本章描述的机制。
## 16.1 媒体架构概览

### 16.1.1 分层架构

Android 的媒体栈分为五个明确的层次。顶层是 Java 和 NDK API，为应用开发者提供编程接口。其下方是本地服务（native services）层，管理编解码器（codec）实例、播放会话和录制管线。核心编解码器抽象（codec abstraction）层包含传统的 Stagefright/OMX 路径和现代的 Codec2 路径，负责在服务层与实际编解码器实现之间进行转换。再往下是 HAL（硬件抽象层（Hardware Abstraction Layer）），提供了厂商约定。最底层是硬件本身：DSP、专用视频编码器/解码器、摄像头传感器和 ISP。

```mermaid
graph TD
    subgraph "Application Layer"
        A1["Java MediaPlayer API"]
        A2["Java MediaCodec API"]
        A3["Java MediaRecorder API"]
        A4["NDK AMediaCodec / AMediaPlayer"]
        A5["Java CameraX / Camera2 API"]
    end

    subgraph "Native Services Layer"
        B1["MediaPlayerService"]
        B2["MediaCodec"]
        B3["StagefrightRecorder"]
        B4["CameraService"]
    end

    subgraph "Codec Abstraction Layer"
        C1["ACodec / OMX"]
        C2["CCodec / Codec2"]
        C3["NuPlayer"]
    end

    subgraph "HAL Layer"
        D1["OMX HAL<br/>(legacy)"]
        D2["Codec2 AIDL HAL"]
        D3["Camera HAL3<br/>(AIDL/HIDL)"]
    end

    subgraph "Hardware"
        E1["Video DSP"]
        E2["Audio DSP"]
        E3["Camera ISP + Sensor"]
    end

    A1 --> B1
    A2 --> B2
    A3 --> B3
    A4 --> B2
    A5 --> B4

    B1 --> C3
    B2 --> C1
    B2 --> C2
    B3 --> B2

    C1 --> D1
    C2 --> D2
    C3 --> B2

    D1 --> E1
    D2 --> E1
    D2 --> E2
    D3 --> E3

    B4 --> D3

    style C2 fill:#e1f5fe
    style D2 fill:#e1f5fe
```

上图揭示了 Android 媒体架构的核心洞察：编解码器层中存在两条并行的路径。**传统的 OMX 路径**（ACodec）可追溯至 Android 1.0，封装了 OpenMAX IL 组件。**现代的 Codec2 路径**（CCodec）在 Android 10 中引入，现已成为所有 Google 提供的软件编解码器和大多数厂商硬件编解码器的主要路径。这两条路径都抽象在 `MediaCodec` API 之后，因此应用无需知晓实际使用的是哪一条。

### 16.1.2 关键进程与服务

媒体框架运行在多个系统进程中：

| 进程 | 服务 | 二进制文件 |
|---|---|---|
| `mediaserver` | MediaPlayerService, MediaRecorderService | `/system/bin/mediaserver` |
| `media.codec` | Codec2 组件服务 | `/vendor/bin/hw/android.hardware.media.c2-service` |
| `media.extractor` | MediaExtractorService | `/system/bin/mediaextractor` |
| `cameraserver` | CameraService | `/system/bin/cameraserver` |
| `media.resource_manager` | ResourceManagerService | mediaserver 的一部分 |

这种进程隔离是有意为之：媒体提取器（extractor）运行在沙盒进程中，以限制解析不受信任的媒体文件带来的安全影响。编解码器组件可能运行在厂商进程中，将厂商代码与框架隔离开来。

### 16.1.3 视频帧的流转

为夯实架构理解，我们以播放过程中单个视频帧的生命周期为例：

```mermaid
sequenceDiagram
    participant App as Application
    participant MC as MediaCodec
    participant CC as CCodec
    participant HAL as Codec2 HAL
    participant HW as Video DSP
    participant SF as SurfaceFlinger

    App->>MC: dequeueInputBuffer()
    MC-->>App: buffer index
    App->>MC: queueInputBuffer(index, data)
    MC->>CC: onInputBufferFilled()
    CC->>HAL: queue(C2Work)
    HAL->>HW: Submit compressed frame
    HW-->>HAL: Decoded YUV frame
    HAL-->>CC: onWorkDone(C2Work)
    CC-->>MC: onOutputBufferAvailable()
    MC-->>App: dequeueOutputBuffer()
    App->>MC: releaseOutputBuffer(render=true)
    MC->>SF: queueBuffer to Surface
    SF->>SF: Compose & display
```

这个端到端的流程至少涉及三个进程（应用、编解码器服务、SurfaceFlinger），仅编解码器部分通常就需要两次 Binder/AIDL 跨越。

### 16.1.4 源码树布局

`frameworks/av/` 中相关源码树的简要概览：

```
frameworks/av/
  media/
    libstagefright/          # Core Stagefright library
      MediaCodec.cpp         # 8234 lines - the MediaCodec state machine
      ACodec.cpp             # 9458 lines - OMX codec wrapper
      MPEG4Writer.cpp        # 6070 lines - MP4 muxer
      NuMediaExtractor.cpp   # 896 lines  - extractor wrapper
      MediaExtractorFactory.cpp  # 395 lines - extractor plugin loading
    codec2/
      components/            # 23+ software codec families
        aac/  amr_nb_wb/  aom/  apv/  avc/  base/  dav1d/  flac/
        g711/ gav1/ gsm/ hevc/ iamf/ mp3/ mpeg2/ mpeg4_h263/
        opus/ raw/ vorbis/ vpx/ xaac/
      sfplugin/              # Codec2-to-Stagefright bridge
        CCodec.cpp           # 3849 lines
        CCodecBufferChannel.cpp  # 3428 lines
        CCodecConfig.cpp
        Codec2Buffer.cpp
      hal/                   # Codec2 HAL implementation
        aidl/  hidl/  services/
      core/                  # Codec2 core interfaces
    libmediaplayerservice/
      MediaPlayerService.cpp # 3114 lines
      StagefrightRecorder.cpp # 2759 lines
      nuplayer/
        NuPlayer.cpp         # 3265 lines
        NuPlayerDecoder.cpp  # 1394 lines
        NuPlayerRenderer.cpp # 2239 lines
        NuPlayerDriver.cpp   # 1240 lines
    libmedia/
      VideoCapabilities.cpp  # 1966 lines
      MediaProfiles.cpp      # 1521 lines
  services/
    camera/
      libcameraservice/
        CameraService.cpp    # 7019 lines
        device3/             # Camera HAL3 device implementation
        api1/                # Legacy camera API
        api2/                # Camera2 API (CameraDeviceClient)
```
## 16.2 MediaCodec 与 Stagefright

### 16.2.1 MediaCodec：核心状态机

`MediaCodec` 是 Android 媒体框架中最重要的类。其实现位于 `frameworks/av/media/libstagefright/MediaCodec.cpp`，长达 8234 行，构成了一个复杂的异步状态机，负责管理系统中的每个编解码器实例——音频与视频、编码器与解码器、硬件与软件。

该类通过以下工厂方法定义：

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 1214
// static
sp<MediaCodec> MediaCodec::CreateByType(
        const sp<ALooper> &looper, const AString &mime, bool encoder,
        status_t *err, pid_t pid, uid_t uid) {
    sp<AMessage> format;
    return CreateByType(looper, mime, encoder, err, pid, uid, format);
}

sp<MediaCodec> MediaCodec::CreateByType(
        const sp<ALooper> &looper, const AString &mime, bool encoder,
        status_t *err, pid_t pid, uid_t uid, sp<AMessage> format) {
    Vector<AString> matchingCodecs;

    MediaCodecList::findMatchingCodecs(
            mime.c_str(),
            encoder,
            0,
            format,
            &matchingCodecs);

    if (err != NULL) {
        *err = NAME_NOT_FOUND;
    }
    for (size_t i = 0; i < matchingCodecs.size(); ++i) {
        sp<MediaCodec> codec = new MediaCodec(looper, pid, uid);
        AString componentName = matchingCodecs[i];
        status_t ret = codec->init(componentName);
        if (err != NULL) {
            *err = ret;
        }
        if (ret == OK) {
            return codec;
        }
        ALOGD("Allocating component '%s' failed (%d), try next one.",
                componentName.c_str(), ret);
    }
    return NULL;
}
```

这种工厂模式至关重要：`CreateByType` 会查询 `MediaCodecList`，获取所有支持给定 MIME 类型（MIME type）的编解码器，然后按优先级依次尝试实例化。如果硬件编解码器分配失败（可能是因为所有硬件实例都被占用），系统将回退到软件编解码器。

#### 状态机

MediaCodec 实现了一个定义良好的状态机，包含以下状态：

```mermaid
stateDiagram-v2
    [*] --> UNINITIALIZED
    UNINITIALIZED --> INITIALIZING : init
    INITIALIZING --> INITIALIZED : onComponentAllocated
    INITIALIZED --> CONFIGURING : configure
    CONFIGURING --> CONFIGURED : onComponentConfigured
    CONFIGURED --> STARTING : start
    STARTING --> STARTED : onStartCompleted
    STARTED --> FLUSHING : flush
    FLUSHING --> FLUSHED : onFlushCompleted
    FLUSHED --> STARTED : start
    STARTED --> STOPPING : stop
    STOPPING --> INITIALIZED : onStopCompleted
    STARTED --> RELEASING : release
    INITIALIZED --> RELEASING : release
    CONFIGURED --> RELEASING : release
    RELEASING --> UNINITIALIZED : onReleaseCompleted
    STARTED --> STARTED : queueInputBuffer / dequeueOutputBuffer

    note right of STARTED
        The steady-state: buffers flow
        between client and codec
    end note
```

状态转换由 `MediaCodec.cpp` 第 862 行定义的内部消息码驱动：

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 862
enum {
    kWhatFillThisBuffer      = 'fill',
    kWhatDrainThisBuffer     = 'drai',
    kWhatEOS                 = 'eos ',
    kWhatStartCompleted      = 'Scom',
    kWhatStopCompleted       = 'scom',
    kWhatReleaseCompleted    = 'rcom',
    kWhatFlushCompleted      = 'fcom',
    kWhatError               = 'erro',
    kWhatCryptoError         = 'ercp',
    kWhatComponentAllocated  = 'cAll',
    kWhatComponentConfigured = 'cCon',
    kWhatInputSurfaceCreated = 'isfc',
    kWhatInputSurfaceAccepted = 'isfa',
    kWhatSignaledInputEOS    = 'seos',
    kWhatOutputFramesRendered = 'outR',
    kWhatOutputBuffersChanged = 'outC',
    kWhatFirstTunnelFrameReady = 'ftfR',
    kWhatPollForRenderedBuffers = 'plrb',
    kWhatMetricsUpdated      = 'mtru',
    kWhatRequiredResourcesChanged = 'reqR',
};
```

使用四字符码（FourCC）作为消息标识符是 Stagefright 框架的标志性模式。这些编码让调试日志易于阅读：例如，看到日志中的 `'fill'`，你立刻就能明白这是一条“填充此缓冲区”的消息。

### 16.2.2 MediaCodec 初始化

`init()` 方法（第 2531 行）执行关键步骤：选择并实例化底层的编解码器实现。它连接了抽象的 `MediaCodec` API 与具体的编解码器后端：

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 2531
status_t MediaCodec::init(const AString &name) {
    ScopedTrace trace(ATRACE_TAG, "MediaCodec::Init#native");
    status_t err = mResourceManagerProxy->init();
    if (err != OK) {
        mErrorLog.log(LOG_TAG, base::StringPrintf(
                "Fatal error: failed to initialize ResourceManager (err=%d)", err));
        mCodec = NULL; // remove the codec
        return err;
    }

    // save init parameters for reset
    mInitName = name;

    mCodecInfo.clear();

    bool secureCodec = false;
    const char *owner = "";
    if (!name.startsWith("android.filter.")) {
        err = mGetCodecInfo(name, &mCodecInfo);
        // ... error handling ...
        secureCodec = name.endsWith(".secure");
        Vector<AString> mediaTypes;
        mCodecInfo->getSupportedMediaTypes(&mediaTypes);
        for (size_t i = 0; i < mediaTypes.size(); ++i) {
            if (mediaTypes[i].startsWith("video/")) {
                mDomain = DOMAIN_VIDEO;
                break;
            } else if (mediaTypes[i].startsWith("audio/")) {
                mDomain = DOMAIN_AUDIO;
                break;
            } else if (mediaTypes[i].startsWith("image/")) {
                mDomain = DOMAIN_IMAGE;
                break;
            }
        }
        owner = mCodecInfo->getOwnerName();
    }

    mCodec = mGetCodecBase(name, owner);
```

这里有几个重要细节：

1.  **资源管理器集成**：在任何编解码器分配之前，ResourceManager（资源管理器）会先被初始化。该服务跟踪整个系统中的所有编解码器实例，能在资源紧张时回收低优先级应用的编解码器。

2.  **领域检测**：编解码器通过检查自身支持的 MIME 类型来确定它处理的是视频、音频还是图像数据。视频编解码器会获得一个专用的 `ALooper` 线程（`CodecLooper`），因为视频解码不能与主事件队列共享，否则会导致卡顿。

3.  **编解码器基类选择**：`mGetCodecBase` 回调会根据 `MediaCodecInfo` 中的 `owner` 字段，创建 `ACodec`（针对 OMX 组件）或 `CCodec`（针对 Codec2 组件）的实例。

4.  **安全编解码器处理**：名称以 `.secure` 结尾的编解码器指示受 DRM 保护的内容路径。这些编解码器需要特殊的硬件支持和额外的安全检查。

### 16.2.3 配置与资源管理

`configure()` 方法（第 2856 行）使用格式参数和一个输出 Surface 来设置编解码器：

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 2856
status_t MediaCodec::configure(
        const sp<AMessage> &format,
        const sp<Surface> &surface,
        const sp<ICrypto> &crypto,
        const sp<IDescrambler> &descrambler,
        uint32_t flags) {
    ScopedTrace trace(ATRACE_TAG, "MediaCodec::configure#native");
    // Update the codec importance.
    updateCodecImportance(format);
    // ...
    sp<AMessage> msg = new AMessage(kWhatConfigure, this);
    msg->setMessage("format", format);
    msg->setInt32("flags", flags);
    msg->setObject("surface", surface);

    if (crypto != NULL || descrambler != NULL) {
        if (crypto != NULL) {
            msg->setPointer("crypto", crypto.get());
        } else {
            msg->setPointer("descrambler", descrambler.get());
        }
    }
```

配置步骤包含一个带资源回收的重试机制。若因资源不足（例如，所有硬件编解码器实例都被占用）导致初始配置失败，MediaCodec 会请求 ResourceManagerService（资源管理器服务）从优先级更低的进程中回收一个编解码器，然后重试：

```cpp
    for (int i = 0; i <= kMaxRetry; ++i) {
        sp<AMessage> response;
        err = PostAndAwaitResponse(msg, &response);
        if (err != OK && err != INVALID_OPERATION) {
            if (isResourceError(err) && !mResourceManagerProxy->reclaimResource(resources)) {
                break;
            }
            // ...reset and retry...
        }
        if (!isResourceError(err)) {
            break;
        }
    }
```

`kMaxRetry` 常量被设置为 2（第 337 行），意味着配置最多会尝试三次。

### 16.2.4 资源管理器

`ResourceManagerServiceProxy`（自第 415 行开始定义）是围绕系统媒体资源管理器的一个复杂封装。它负责处理：

-   **资源注册**：每个编解码器实例会向 ResourceManager 注册其资源消耗情况（类型、硬件/软件、安全/非安全）。
-   **资源回收**：当资源耗尽时，ResourceManager 会识别出优先级最低的客户端，并向其发送 `reclaimResource()` 调用。
-   **Binder 死亡处理**：若 ResourceManager 进程死亡，代理会自动重新连接并重新注册所有资源。

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 349
struct ResourceManagerClient : public BnResourceManagerClient {
    explicit ResourceManagerClient(MediaCodec* codec, int32_t pid, int32_t uid) :
            mMediaCodec(codec), mPid(pid), mUid(uid) {}

    Status reclaimResource(bool* _aidl_return) override {
        sp<MediaCodec> codec = mMediaCodec.promote();
        if (codec == NULL) {
            // Codec is already gone, so remove the resources as well
            // ...
            *_aidl_return = true;
            return Status::ok();
        }
        status_t err = codec->reclaim();
        if (err == WOULD_BLOCK) {
            ALOGD("Wait for the client to release codec.");
            usleep(kMaxReclaimWaitTimeInUs);
            ALOGD("Try to reclaim again.");
            err = codec->reclaim(true /* force */);
        }
        // ...
    }
```

回收机制对于编解码器硬件有限的移动设备尤为重要。一款典型的 SoC 可能仅支持 2-4 个并发的硬件解码会话。当请求第 5 个会话时，ResourceManager 必须决定驱逐哪个现有会话。优先级基于进程的 OOM 调整分数（OOM adjustment scores），该分数反映了应用对用户的可见性和重要性。

### 16.2.5 MediaCodec 指标与遥测

MediaCodec 实现了详尽的遥测功能，文件顶部附近（第 111-287 行）大约 100 个指标键常量就是明证。这些指标涵盖：

-   **编解码器身份**：名称、MIME 类型、模式（音频/视频/图像）、编码器/解码器、硬件/软件、安全、隧道模式
-   **性能**：延迟（最小值/最大值/平均值/直方图）、帧率、比特率
-   **质量**：冻结事件（次数、持续时间、分数）、抖动事件（次数、分数）
-   **渲染质量**：释放、渲染、丢弃、跳过、停滞的帧数
-   **HDR 元数据**：色彩标准、范围、传输函数、HDR10+ 信息
-   **错误追踪**：错误码、错误状态

渲染质量追踪尤其复杂，它同时实现了冻结检测（帧未按时渲染时）和抖动检测（帧间距不均匀时）。这些指标会被上报至平台的 MediaMetrics 系统，用于大规模监控视频播放质量。

### 16.2.6 Started 状态下的缓冲区流转

编解码器启动后，缓冲区会以乒乓模式在客户端和编解码器之间流转：

```mermaid
graph LR
    subgraph "Client Side"
        DI["dequeueInputBuffer()"]
        QI["queueInputBuffer()"]
        DO["dequeueOutputBuffer()"]
        RO["releaseOutputBuffer()"]
    end

    subgraph "Codec Side"
        FTB["FillThisBuffer<br/>(input available)"]
        DTB["DrainThisBuffer<br/>(output available)"]
    end

    FTB -->|"buffer index"| DI
    DI -->|"fill with data"| QI
    QI -->|"compressed data"| FTB
    DTB -->|"decoded data"| DO
    DO -->|"consume/render"| RO
    RO -->|"return to pool"| DTB
```

`BufferCallback` 类（第 968 行）在编解码器内部缓冲区通知与驱动 MediaCodec 状态机的 `AMessage` 事件之间进行转换：

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 984
void BufferCallback::onInputBufferAvailable(
        size_t index, const sp<MediaCodecBuffer> &buffer) {
    sp<AMessage> notify(mNotify->dup());
    notify->setInt32("what", kWhatFillThisBuffer);
    notify->setSize("index", index);
    notify->setObject("buffer", buffer);
    notify->post();
}

void BufferCallback::onOutputBufferAvailable(
        size_t index, const sp<MediaCodecBuffer> &buffer) {
    sp<AMessage> notify(mNotify->dup());
    notify->setInt32("what", kWhatDrainThisBuffer);
    notify->setSize("index", index);
    notify->setObject("buffer", buffer);
    notify->post();
}
```

### 16.2.7 ACodec：OMX 桥接

位于 `frameworks/av/media/libstagefright/ACodec.cpp` 的 `ACodec` 是连接 MediaCodec 与 OpenMAX IL（OMX）组件的传统桥接层。它长达 9458 行，是媒体框架中最大的单个源文件之一。虽然正在被 Codec2 逐步取代，但对于与较旧的供应商 OMX 实现保持向后兼容，ACodec 依然重要。

ACodec 使用 `AHierarchicalStateMachine` 模式实现了自己嵌套的状态机。每个状态都是一个嵌套类：

```cpp
// frameworks/av/media/libstagefright/ACodec.cpp, line 276
struct ACodec::BaseState : public AState {
    explicit BaseState(ACodec *codec, const sp<AState> &parentState = NULL);

protected:
    enum PortMode {
        KEEP_BUFFERS,
        RESUBMIT_BUFFERS,
        FREE_BUFFERS,
    };

    ACodec *mCodec;
    virtual PortMode getPortMode(OMX_U32 portIndex);
    virtual void stateExited();
    virtual bool onMessageReceived(const sp<AMessage> &msg);
    virtual bool onOMXEvent(OMX_EVENTTYPE event, OMX_U32 data1, OMX_U32 data2);
    virtual void onOutputBufferDrained(const sp<AMessage> &msg);
    virtual void onInputBufferFilled(const sp<AMessage> &msg);
};
```

ACodec 的状态层级如下：

```mermaid
stateDiagram-v2
    [*] --> UninitializedState
    UninitializedState --> LoadedState : onAllocateComponent
    LoadedState --> LoadedToIdleState : onStart
    LoadedToIdleState --> IdleToExecutingState : OMX_StateIdle reached
    IdleToExecutingState --> ExecutingState : OMX_StateExecuting reached
    ExecutingState --> OutputPortSettingsChangedState : port reconfiguration
    OutputPortSettingsChangedState --> ExecutingState : reconfiguration complete
    ExecutingState --> ExecutingToIdleState : onShutdown
    ExecutingToIdleState --> IdleToLoadedState : OMX_StateIdle reached
    IdleToLoadedState --> LoadedState : OMX_StateLoaded reached
    ExecutingState --> FlushingState : onFlush
    FlushingState --> ExecutingState : flush complete
```

`CodecObserver` 类（第 192 行）接收 OMX 回调消息并将其转换为 AMessage 事件：

```cpp
// frameworks/av/media/libstagefright/ACodec.cpp, line 192
struct CodecObserver : public BnOMXObserver {
    explicit CodecObserver(const sp<AMessage> &msg) : mNotify(msg) {}

    virtual void onMessages(const std::list<omx_message> &messages) {
        if (messages.empty()) {
            return;
        }

        sp<AMessage> notify = mNotify->dup();
        sp<MessageList> msgList = new MessageList();
        for (std::list<omx_message>::const_iterator it = messages.cbegin();
              it != messages.cend(); ++it) {
            const omx_message &omx_msg = *it;
            sp<AMessage> msg = new AMessage;
            msg->setInt32("type", omx_msg.type);
            switch (omx_msg.type) {
                case omx_message::EVENT:
                    msg->setInt32("event", omx_msg.u.event_data.event);
                    msg->setInt32("data1", omx_msg.u.event_data.data1);
                    msg->setInt32("data2", omx_msg.u.event_data.data2);
                    break;
                case omx_message::EMPTY_BUFFER_DONE:
                    msg->setInt32("buffer", omx_msg.u.buffer_data.buffer);
                    msg->setInt32("fence_fd", omx_msg.fenceFd);
                    break;
                case omx_message::FILL_BUFFER_DONE:
                    // ... range_offset, range_length, flags, timestamp, fence_fd
                    break;
                case omx_message::FRAME_RENDERED:
                    // ... media_time_us, system_nano
                    break;
            }
            msgList->getList().push_back(msg);
        }
        notify->setObject("messages", msgList);
        notify->post();
    }
};
```

OMX 消息类型直接映射到 OpenMAX IL 规范：

-   `EMPTY_BUFFER_DONE`：编解码器已消耗一个输入缓冲区并将其返回
-   `FILL_BUFFER_DONE`：编解码器在一个缓冲区中产生了输出
-   `EVENT`：状态变更通知、错误事件、端口设置变更
-   `FRAME_RENDERED`：一帧已渲染到输出 Surface

ACodec 还负责在 Android 的 API 常量和 OMX 的 `OMX_VIDEO_CONTROLRATETYPE` 之间进行比特率控制模式的转换：

```cpp
// frameworks/av/media/libstagefright/ACodec.cpp, line 147
static OMX_VIDEO_CONTROLRATETYPE getVideoBitrateMode(const sp<AMessage> &msg) {
    int32_t tmp;
    if (msg->findInt32("bitrate-mode", &tmp)) {
        switch (tmp) {
            //BITRATE_MODE_CQ
            case 0: return OMX_Video_ControlRateConstantQuality;
            //BITRATE_MODE_VBR
            case 1: return OMX_Video_ControlRateVariable;
            //BITRATE_MODE_CBR
            case 2: return OMX_Video_ControlRateConstant;
            default: break;
        }
    }
    return OMX_Video_ControlRateVariable;
}
```

### 16.2.8 MPEG4Writer：容器复用器

位于 `frameworks/av/media/libstagefright/MPEG4Writer.cpp` 的 `MPEG4Writer` 实现了 ISO 14496（MP4/3GP）容器格式的写入器。它处理音频与视频轨道的交错、元数据 box 的写入，并管理构成 MP4 文件的原子树（atom tree）等复杂任务。

内部的 Track 类（第 117 行）管理每个轨道（track）的状态：

```cpp
// frameworks/av/media/libstagefright/MPEG4Writer.cpp, line 117
class MPEG4Writer::Track {
public:
    Track(MPEG4Writer *owner, const sp<MediaSource> &source, uint32_t aTrackId);
    ~Track();

    status_t start(MetaData *params);
    status_t stop(bool stopSource = true);
    status_t pause();
    bool reachedEOS();

    int64_t getDurationUs() const;
    int64_t getEstimatedTrackSizeBytes() const;
    void writeTrackHeader();
    // ...
    bool isAvc() const { return mIsAvc; }
    bool isHevc() const { return mIsHevc; }
    bool isAv1() const { return mIsAv1; }
    bool isApv() const { return mIsApv; }
    bool isHeic() const { return mIsHeic; }
    bool isAvif() const { return mIsAvif; }
    bool isHeif() const { return mIsHeif; }
    bool isAudio() const { return mIsAudio; }
    bool isMPEG4() const { return mIsMPEG4; }
    bool usePrefix() const { return mIsAvc || mIsHevc || mIsHeic || mIsDovi; }
```

Track 类支持多种编解码器：AVC（H.264）、HEVC（H.265）、AV1、APV、HEIC、AVIF、HEIF、Dolby Vision，以及传统的 MPEG-4 Part 2。一些关键常量定义了操作限制：

```cpp
// frameworks/av/media/libstagefright/MPEG4Writer.cpp, line 74
static const int64_t kMinStreamableFileSizeInBytes = 5 * 1024 * 1024;
static const uint8_t kNalUnitTypeSeqParamSet = 0x07;
static const uint8_t kNalUnitTypePicParamSet = 0x08;
static const int64_t kInitialDelayTimeUs     = 700000LL;
static const int64_t kMaxMetadataSize = 0x4000000LL;   // 64MB max per-frame metadata size
static const int64_t kMaxCttsOffsetTimeUs = 30 * 60 * 1000000LL;  // 30 minutes
```

MPEG4Writer 也处理 HEIF/AVIF 图像写入以及增益图（gainmap）（HDR）元数据，这对于较新的 Ultra HDR 照片格式至关重要。轨道标识系统使用了 `TrackId` 结构体（第 118 行），它强制遵循 ISO 14496-12 的约束：轨道 ID 不能为零，且与 `MediaRecorder` 配合使用时，被限制为 4 位（取值范围 1-15）。

### 16.2.9 AMessage 模式

在整个媒体框架中，组件之间的通信都使用 `AMessage`/`AHandler`/`ALooper` 模式。这是 Stagefright 自有的轻量级 actor 模型：

-   **ALooper**：一个处理来自消息队列的消息的线程
-   **AHandler**：接收由 looper 分派给它的消息
-   **AMessage**：一个类型化的键值容器，可被投递（post）给一个 handler

此模式几乎出现在 MediaCodec 的每个方法中。例如，`start()`：

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 3552
status_t MediaCodec::start() {
    ScopedTrace trace(ATRACE_TAG, "MediaCodec::start#native");
    sp<AMessage> msg = new AMessage(kWhatStart, this);

    // ...resource checking and retry logic...

    sp<AMessage> response;
    err = PostAndAwaitResponse(msg, &response);
    // ...
}
```

`PostAndAwaitResponse` 是一个同步封装器：它将消息投递到 looper 线程，并阻塞调用线程，直到收到回复。这意味着，虽然 `MediaCodec::start()` 对调用者来说显得是同步的，但其内部执行实际发生在 looper 线程上，从而确保了对 MediaCodec 状态的线程安全访问。

---
## 16.3 Codec2 框架

### 16.3.1 架构与设计理念

Codec2（Codec2，通常缩写为 C2）是 Android 的现代编解码器框架，旨在取代
老旧的 OMX IL 接口。它位于 `frameworks/av/media/codec2/` 中，由 11 个
子目录组成，涵盖了核心 API、23 个以上的软件编解码器家族、HAL 层以及连接
Stagefright 框架的 `sfplugin` 桥接器。

```mermaid
graph TD
    subgraph "Stagefright Integration (sfplugin/)"
        A["CCodec<br/>(CodecBase implementation)"]
        B["CCodecBufferChannel<br/>(buffer management)"]
        C["CCodecConfig<br/>(parameter translation)"]
        D["Codec2Buffer<br/>(buffer wrappers)"]
    end

    subgraph "Codec2 Core (core/)"
        E["C2Component<br/>(component interface)"]
        F["C2Buffer<br/>(buffer abstraction)"]
        G["C2Param<br/>(parameter system)"]
    end

    subgraph "HAL Layer (hal/)"
        H["Codec2 AIDL HAL"]
        I["Codec2 HIDL HAL<br/>(legacy)"]
        J["ComponentStore"]
    end

    subgraph "Software Components (components/)"
        K["23+ codec families"]
    end

    A --> B
    A --> C
    B --> D

    A --> E
    B --> F
    C --> G

    E --> H
    E --> I
    H --> J
    J --> K
```

相比 OMX，其关键设计改进包括：

1. **类型化参数系统**：Codec2 使用强类型、可反射的参数系统 (`C2Param`)，而
   OMX 采用的是基于扁平索引的参数方案，前者能在编译时捕获配置错误。

2. **基于工作单元的（Work）处理模型**：Codec2 采用统一的 `C2Work` 结构来捆绑
   输入和输出，而非 OMX 分离的输入/输出缓冲区队列，从而简化了缓冲区生命
   周期的跟踪。

3. **灵活的缓冲区管理**：Codec2 通过统一的 `C2Buffer` 抽象，支持多种
   分配器后端（Gralloc、ION/DMA-buf、blob）。

4. **组件存储（Component Store）**：编解码器通过 `C2ComponentStore` 接口
   进行发现，而非全局的 OMX 节点注册表，从而实现了更好的隔离性和供应商
   可扩展性。

### 16.3.2 CCodec：连接 Codec2 与 Stagefright 的桥梁

`CCodec` 位于 `frameworks/av/media/codec2/sfplugin/CCodec.cpp` 中，它实现了
`CodecBase` 接口，使得 `MediaCodec` 能够使用 Codec2 组件。它是 Codec2 世界
中 `ACodec` 的对应物。

```cpp
// frameworks/av/media/codec2/sfplugin/CCodec.cpp, line 18-19
#define LOG_TAG "CCodec"
#define ATRACE_TAG  ATRACE_TAG_VIDEO
```

CCodec 包含一个**看门狗（Watchdog）机制**，用于检测挂起的编解码器：

```cpp
// frameworks/av/media/codec2/sfplugin/CCodec.cpp, line 90
class CCodecWatchdog : public AHandler {
private:
    enum {
        kWhatWatch,
    };
    constexpr static int64_t kWatchIntervalUs = 3300000;  // 3.3 secs

public:
    static sp<CCodecWatchdog> getInstance() {
        static sp<CCodecWatchdog> sInstance = [] {
            sp<CCodecWatchdog> instance = new CCodecWatchdog;
            instance->incStrong((void *)CCodecWatchdog::getInstance);
            instance->init();
            return instance;
        }();
        return sInstance;
    }

    void watch(sp<CCodec> codec) {
        bool shouldPost = false;
        {
            Mutexed<std::set<wp<CCodec>>>::Locked codecs(mCodecsToWatch);
            shouldPost = codecs->empty();
            codecs->emplace(codec);
        }
        if (shouldPost) {
            ALOGV("posting watch message");
            (new AMessage(kWhatWatch, this))->post(kWatchIntervalUs);
        }
    }
```

该看门狗运行在一个单例 looper 线程上。每隔 3.3 秒，它会检查所有已注册的
CCodec 实例，并对任何似乎已挂起的实例调用 `initiateReleaseIfStuck()`。这对
于健壮性至关重要：如果供应商的编解码器 HAL 冻结，看门狗能确保系统最终恢
复，而不是让 MediaCodec 永久处于卡死状态。

### 16.3.3 CCodecBufferChannel

`CCodecBufferChannel` 位于 `frameworks/av/media/codec2/sfplugin/CCodecBufferChannel.cpp`
中，它管理 MediaCodec 与 Codec2 组件之间的缓冲区管道。它负责：

- 缓冲区分配与池化
- MediaCodec 的 `MediaCodecBuffer` 与 Codec2 的 `C2Buffer` 之间的转换
- 视频输出的 Surface 缓冲区管理
- DRM/加密缓冲区处理
- 大帧音频缓冲区管理

MediaCodec 与 Codec2 缓冲区标志之间的转换展示了这一适配层：

```cpp
// frameworks/av/media/codec2/sfplugin/CCodecBufferChannel.cpp, line 101
constexpr static std::initializer_list<std::pair<uint32_t, uint32_t>> flagList = {
        {BUFFER_FLAG_CODEC_CONFIG, C2FrameData::FLAG_CODEC_CONFIG},
        {BUFFER_FLAG_END_OF_STREAM, C2FrameData::FLAG_END_OF_STREAM},
        {BUFFER_FLAG_DECODE_ONLY, C2FrameData::FLAG_DROP_FRAME}
};

static uint32_t convertFlags(uint32_t flags, bool toC2) {
    return std::transform_reduce(
            flagList.begin(), flagList.end(),
            0u,
            std::bit_or{},
            [flags, toC2](const std::pair<uint32_t, uint32_t> &entry) {
                if (toC2) {
                    return (flags & entry.first) ? entry.second : 0;
                } else {
                    return (flags & entry.second) ? entry.first : 0;
                }
            });
}
```

`SurfaceCallbackHandler`（第 121 行）管理异步 Surface 缓冲区事件：

```cpp
// frameworks/av/media/codec2/sfplugin/CCodecBufferChannel.cpp, line 121
class SurfaceCallbackHandler {
public:
    enum callback_type_t {
        ON_BUFFER_RELEASED = 0,
        ON_BUFFER_ATTACHED
    };

    void post(callback_type_t callback,
            std::shared_ptr<Codec2Client::Component> component,
            uint32_t generation) {
        // ...post callback to handler thread...
    }
};
```

关键的操作常量包括：

```cpp
// frameworks/av/media/codec2/sfplugin/CCodecBufferChannel.cpp, line 88
constexpr size_t kSmoothnessFactor = 4;
const static size_t kDequeueTimeoutNs = 0;
```

`kSmoothnessFactor` 为 4，意味着缓冲区通道分配了所需最少缓冲区数量的 4 倍，
为在不断变化的解码延迟下平稳运行提供了余量。

### 16.3.4 C2InputSurface 包装器

对于输入来自 `Surface` 的编码场景（例如屏幕录制、相机录制），CCodec 使用
`C2InputSurfaceWrapper`：

```cpp
// frameworks/av/media/codec2/sfplugin/CCodec.cpp, line 164
class C2InputSurfaceWrapper : public InputSurfaceWrapper {
public:
    explicit C2InputSurfaceWrapper(
            const std::shared_ptr<Codec2Client::InputSurface> &surface,
            uint32_t width, uint32_t height, uint64_t usage)
        : mSurface(surface), mWidth(width), mHeight(height) {
        mDataSpace = HAL_DATASPACE_BT709;
        mConfig.mUsage = usage;
    }

    status_t connect(const std::shared_ptr<Codec2Client::Component> &comp) override {
        // Configure block size, count, usage, dataspace
        C2StreamBlockSizeInfo::output blockSize{0u, mWidth, mHeight};
        C2StreamBlockCountInfo::output blockCount{0u, getInputBufferCount(comp)};
        C2StreamUsageTuning::output usage{0u, mConfig.mUsage};
        C2StreamDataSpaceInfo::output dataspace{0u, mDataSpace};
        c2_status_t err = mSurface->config(
                {&blockSize, &blockCount, &usage, &dataspace},
                C2_MAY_BLOCK, &failures);
        // ...
        return mSurface->connect(comp, &mConnection);
    }
```

该包装器配置输入 Surface 的缓冲区尺寸、数量和用法标志，然后将其直接连接
到 Codec2 组件。这实现了零拷贝编码路径，即相机或 GPU 的输出无需 CPU 侧
缓冲区拷贝，直接馈送给编码器。

### 16.3.5 软件编解码器组件（23 个以上的家族）

`frameworks/av/media/codec2/components/` 目录包含了 Google 的软件编解码器
实现，按编解码器家族组织。每个组件遵循命名约定
`c2.android.<codec>.<encoder|decoder>`。

完整的 23 个以上组件家族集合：

| 目录 | 编解码器 | 类型 | 源文件 |
|---|---|---|---|
| `aac/` | AAC | 音频解码+编码 | `C2SoftAacDec.cpp`、`C2SoftAacEnc.cpp` |
| `amr_nb_wb/` | AMR-NB、AMR-WB | 音频解码+编码 | `C2SoftAmrDec.cpp`、`C2SoftAmrNbEnc.cpp`、`C2SoftAmrWbEnc.cpp` |
| `aom/` | AV1 (libaom) | 视频解码+编码 | `C2SoftAomDec.cpp`、`C2SoftAomEnc.cpp` |
| `apv/` | APV | 视频解码+编码 | `C2SoftApvDec.cpp`、`C2SoftApvEnc.cpp` |
| `avc/` | H.264/AVC | 视频解码+编码 | `C2SoftAvcDec.cpp`、`C2SoftAvcEnc.cpp` |
| `dav1d/` | AV1 (dav1d) | 视频解码 | `C2SoftDav1dDec.cpp` |
| `flac/` | FLAC | 音频解码+编码 | `C2SoftFlacDec.cpp`、`C2SoftFlacEnc.cpp` |
| `g711/` | G.711 (alaw/ulaw) | 音频解码 | `C2SoftG711Dec.cpp` |
| `gav1/` | AV1 (libgav1) | 视频解码 | `C2SoftGav1Dec.cpp` |
| `gsm/` | GSM | 音频解码 | `C2SoftGsmDec.cpp` |
| `hevc/` | H.265/HEVC | 视频解码+编码 | `C2SoftHevcDec.cpp`、`C2SoftHevcEnc.cpp` |
| `iamf/` | IAMF | 音频解码 | `C2SoftIamfDec.cpp` |
| `mp3/` | MP3 | 音频解码 | `C2SoftMp3Dec.cpp` |
| `mpeg2/` | MPEG-2 | 视频解码 | `C2SoftMpeg2Dec.cpp` |
| `mpeg4_h263/` | MPEG-4/H.263 | 视频解码+编码 | `C2SoftMpeg4Dec.cpp`、`C2SoftMpeg4Enc.cpp` |
| `opus/` | Opus | 音频解码+编码 | `C2SoftOpusDec.cpp`、`C2SoftOpusEnc.cpp` |
| `raw/` | PCM | 音频解码 | `C2SoftRawDec.cpp` |
| `vorbis/` | Vorbis | 音频解码 | `C2SoftVorbisDec.cpp` |
| `vpx/` | VP8、VP9 | 视频解码+编码 | `C2SoftVpxDec.cpp`、`C2SoftVp8Enc.cpp`、`C2SoftVp9Enc.cpp` |
| `xaac/` | xHE-AAC | 音频解码 | `C2SoftXaacDec.cpp` |
| `base/` | (基类) | 工具类 | `SimpleC2Component.cpp`、`SimpleC2Interface.cpp` |

值得注意的观察结果：

- **三个 AV1 解码器**：该框架包含三个独立的 AV1 实现：
  参考实现 libaom、针对速度优化的 dav1d，以及 Google 的实现 libgav1。
  在实际应用中，dav1d 因其卓越的性能成为首选的软件解码器。

- **IAMF（沉浸式音频模型与格式）**：`iamf/` 家族是基于
  `external/iamf_tools` 库构建的、用于 AOM 沉浸式音频模型与格式标准
  (`audio/iamf`) 的软件解码器。它受 `frameworks/av/media/aconfig/swcodec_flags.aconfig`
  中的 `iamf_software_decoder` 标志控制，并为 `minsdk="36"` 注册。
  第 16.3.13 节将详细介绍。

- **APV（高级专业视频）**：`apv/` 家族基于 `external/libopenapv` 解码和编码
  三星的 APV 纯帧内专业编解码器 (`video/apv`)。它受 `apv_software_codec`
  标志控制，并且默认情况下不启用（编解码器列表中的 `enabled="false"`），
  因此设备需明确选择加入。第 16.3.12 节将介绍。

每个软件编解码器都扩展 `SimpleC2Component` 基类，并为参数声明实现
`IntfImpl` 模式：

```cpp
// frameworks/av/media/codec2/components/avc/C2SoftAvcDec.cpp, line 37
constexpr char COMPONENT_NAME[] = "c2.android.avc.decoder";
constexpr uint32_t kDefaultOutputDelay = 8;
constexpr uint32_t kMaxOutputDelay = 34;

class C2SoftAvcDec::IntfImpl : public SimpleInterface<void>::BaseParams {
public:
    explicit IntfImpl(const std::shared_ptr<C2ReflectorHelper> &helper)
        : SimpleInterface<void>::BaseParams(
                helper,
                COMPONENT_NAME,
                C2Component::KIND_DECODER,
                C2Component::DOMAIN_VIDEO,
                MEDIA_MIMETYPE_VIDEO_AVC) {
        noPrivateBuffers();
        noInputReferences();
        noOutputReferences();
        noInputLatency();
        noTimeStretch();

        addParameter(
                DefineParam(mActualOutputDelay, C2_PARAMKEY_OUTPUT_DELAY)
                .withDefault(new C2PortActualDelayTuning::output(kDefaultOutputDelay))
                .withFields({C2F(mActualOutputDelay, value).inRange(0, kMaxOutputDelay)})
                .withSetter(Setter<decltype(*mActualOutputDelay)>::StrictValueWithNoDeps)
                .build());

        addParameter(
                DefineParam(mSize, C2_PARAMKEY_PICTURE_SIZE)
                .withDefault(new C2StreamPictureSizeInfo::output(0u, 320, 240))
                .withFields({
                    C2F(mSize, width).inRange(2, 4096, 2),
                    C2F(mSize, height).inRange(2, 4096, 2),
                })
                .withSetter(SizeSetter)
                .build());
```

AVC 的 `kMaxOutputDelay` 为 34，这是根据规范得出的：AVC 最多允许 16 帧的
重排序延迟，交错内容会将其加倍至 32 场，而软件解码器增加了 2 帧内部延迟，
总计 34。

### 16.3.6 Codec2 HAL

位于 `frameworks/av/media/codec2/hal/` 的 Codec2 HAL 层提供了 Android 框架
与供应商编解码器实现之间的接口。HAL 经历了两个版本的演进：

```
hal/
  aidl/          # Modern AIDL HAL (current)
    Component.cpp
    ComponentInterface.cpp
    ComponentStore.cpp
    Configurable.cpp
    InputBufferManager.cpp
    ParamTypes.cpp
  hidl/          # Legacy HIDL HAL
  services/      # HAL service entry point
    vendor.cpp
    android.hardware.media.c2-default-service.rc
    manifest_media_c2_default.xml
```

AIDL HAL 定义了关键接口：

- **IComponentStore**：发现并实例化编解码器组件
- **IComponent**：表示具有 queue/flush/start/stop/reset 的单个编解码器实例
- **IComponentInterface**：提供参数查询和配置
- **IConfigurable**：通用配置接口

HAL 服务作为独立进程 (`android.hardware.media.c2-default-service`) 运行，
提供了供应商编解码器代码与框架之间的进程隔离：

```mermaid
graph LR
    subgraph "Framework Process"
        MC["MediaCodec"]
        CC["CCodec"]
        Client["Codec2Client"]
    end

    subgraph "HAL Process (vendor)"
        Store["ComponentStore"]
        Comp["Component<br/>(vendor codec)"]
        HW["Hardware<br/>Accelerator"]
    end

    MC --> CC
    CC --> Client
    Client -->|"AIDL/HIDL"| Store
    Client -->|"AIDL/HIDL"| Comp
    Comp --> HW
```

### 16.3.7 Codec2 参数系统

Codec2 最重要的创新之一是其类型化参数系统。与 OMX 扁平的
`OMX_INDEXTYPE` + void 指针方式不同，Codec2 参数是 C++ 结构体，具有
编译期类型检查：

```mermaid
graph TD
    C2P["C2Param<br/>(base class)"]
    C2SP["C2StreamParam<br/>(per-stream)"]
    C2PP["C2PortParam<br/>(per-port)"]
    C2GP["C2GlobalParam<br/>(codec-wide)"]

    C2P --> C2SP
    C2P --> C2PP
    C2P --> C2GP

    C2SP --> Ex1["C2StreamPictureSizeInfo"]
    C2SP --> Ex2["C2StreamFrameRateInfo"]
    C2SP --> Ex3["C2StreamProfileLevelInfo"]
    C2PP --> Ex4["C2PortActualDelayTuning"]
    C2PP --> Ex5["C2PortBlockSizeTuning"]
    C2GP --> Ex6["C2ComponentNameSetting"]
```

`DefineParam` / `withDefault` / `withFields` / `withSetter` / `build()`
构建器模式提供了一种声明式的方式来指定参数约束。例如，AVC 解码器的
画面尺寸参数将宽度和高度约束在 [2, 4096] 范围内，步长为 2（确保 YUV 格式
的偶数值尺寸）。

### 16.3.8 CCodecConfig：参数转换

`CCodecConfig` 位于 `frameworks/av/media/codec2/sfplugin/CCodecConfig.cpp` 中，
它执行了一项关键任务：在 Stagefright 基于 `AMessage` 的格式参数（例如
`"width"`、`"height"`、`"bitrate"`）与 Codec2 强类型的 `C2Param` 结构之间
进行转换。这个转换层是必要的，因为 Java `MediaFormat` API 早于 Codec2，且
使用字符串键。

该转换涵盖了数百个参数映射，包括：

- 视频尺寸：`"width"` / `"height"` 映射到 `C2StreamPictureSizeInfo`
- 帧率：`"frame-rate"` 映射到 `C2StreamFrameRateInfo`
- 比特率：`"bitrate"` 映射到 `C2StreamBitrateInfo`
- 配置文件/等级：`"profile"` / `"level"` 映射到 `C2StreamProfileLevelInfo`
- 颜色格式：`"color-format"` 映射到 `C2StreamPixelFormatInfo`
- HDR 元数据：各种 HDR 键映射到 `C2StreamHdrStaticInfo` 等。

### 16.3.9 Codec2 工作项

Codec2 中的基本处理单元是 `C2Work` 结构体：

```mermaid
graph TD
    W["C2Work"]
    W --> WI["C2WorkInput<br/>- ordinal (timestamp, frameIndex)<br/>- buffers (input data)<br/>- flags"]
    W --> WL["C2WorkletList"]
    WL --> WK["C2Worklet<br/>- output (C2FrameData)<br/>- failures"]
    WK --> FD["C2FrameData<br/>- ordinal<br/>- buffers (output data)<br/>- configUpdate"]
```

与 OMX 分离的 `EmptyThisBuffer` / `FillThisBuffer` 调用不同，一个
`C2Work` 将输入和输出捆绑在一起。客户端提交一个填充了输入数据的
`C2Work`；组件处理它并在同一个 `C2Work` 结构体中填充输出数据，然后通过
`onWorkDone` 回调返回。这种设计消除了 OMX 所需的复杂缓冲区匹配逻辑。

### 16.3.12 APV：高级专业视频编解码器

Android 17 为 APV（Advanced Professional Video）添加了一个软件编解码器，这是三星
贡献且开放媒体联盟（Alliance for Open Media）已采纳的纯帧内中间片编解码器。
APV 面向专业的采集和编辑工作流程，其中每一帧都是关键帧：没有帧间预测，因此
每张图片都可独立解码，使得搜索、修剪和帧精确编辑成本低廉，但代价是码率要高得多。
Codec2 组件位于 `frameworks/av/media/codec2/components/apv/`，并封装了
`external/libopenapv` (`libopenapv`, `oapv` API) 参考库。

它提供了两个组件：一个解码器和一个编码器，均注册为 `video/apv` 媒体类型。

```cpp
// frameworks/av/media/codec2/components/apv/C2SoftApvDec.cpp, line 37 and 55
const char* MEDIA_MIMETYPE_VIDEO_APV = "video/apv";
constexpr char COMPONENT_NAME[] = "c2.android.apv.decoder";
constexpr uint32_t kDefaultOutputDelay = 8;
```

```cpp
// frameworks/av/media/codec2/components/apv/C2SoftApvEnc.cpp, line 45
constexpr char COMPONENT_NAME[] = "c2.android.apv.encoder";
```

解码器声明了唯一支持的配置文件，即 4:2:2 10-bit 配置文件
（`C2Config::PROFILE_APV_422_10`），反映了 APV 作为高保真采集格式而非
分发格式的定位：

```cpp
// frameworks/av/media/codec2/components/apv/C2SoftApvEnc.cpp, line 119
.withDefault(new C2StreamProfileLevelInfo::output(
        0u, C2Config::PROFILE_APV_422_10, LEVEL_APV_1_BAND_0))
.withFields({
    C2F(mProfileLevel, profile).oneOf({C2Config::PROFILE_APV_422_10}),
    C2F(mProfileLevel, level).oneOf({
            C2Config::LEVEL_APV_1_BAND_0,
            C2Config::LEVEL_APV_1_1_BAND_0,
            C2Config::LEVEL_APV_2_BAND_0,
            // ... up to LEVEL_APV_7_1_BAND_3
    }),
})
```

APV 的等级被组织为频段（Band 0 到 Band 3），这些频段按比例调节每个等级
允许的码率，这就是为什么等级枚举是等级号与频段的交叉乘积。由于 APV 在
码流本身中携带 HDR 元数据（母版显示色彩体积、内容亮度等级以及用于 HDR10+
的 ITU-T T.35 用户数据），解码器会从每个访问单元中解析出这些数据，并将
它们重新发布为 `C2StreamHdrStaticMetadataInfo` 和
`C2StreamHdr10PlusInfo`，以便流水线的其余部分看到标准的 Codec2 HDR 参数。
解码器在 `C2SoftApvDec.cpp` 中的 `getHdrInfo`、`getHDRStaticParams` 和
`getHDR10PlusInfoData` 辅助函数执行了这些提取工作。

该特性受两层标志的保护，以便供应商可以逐步采用。位于
`frameworks/av/media/aconfig/codec_fwk.aconfig` 中面向框架的 `apv_support`
标志控制着平台是否宣传 APV（它管理着 `MediaFormat.MIMETYPE_VIDEO_APV` 的
管道和 `frameworks/base/media/java/android/media/MediaCodecInfo.java` 中的
`CodecProfileLevel.APVProfile*`/`APVLevel*` 常量），而位于
`frameworks/av/media/aconfig/swcodec_flags.aconfig` 中的 `apv_software_codec`
标志则控制着软件组件本身。在编解码器列表中，这些条目被声明为
`enabled="false" minsdk="36" variant="!slow-cpu"`：

```xml
<!-- frameworks/av/media/libstagefright/data/media_codecs_sw.xml, line 288 -->
<MediaCodec name="c2.android.apv.decoder" type="video/apv"
            enabled="false" minsdk="36" variant="!slow-cpu">
    <Limit name="size" min="16x16" max="1920x1920"/>
    <Limit name="alignment" value="2x2"/>
    <Limit name="bitrate" range="1-240000000"/>
    ...
</MediaCodec>
```

该声明中有两点值得注意。`enabled="false"` 默认值意味着只有设备的编解码器
列表覆盖将其打开时，设备才会提供 APV 支持；APV 是选择加入而非普遍存在的。
而 `variant="!slow-cpu"` 属性排除了低端 CPU，因为以 APV 使用的码率（在上
述限制中高达 240 Mbit/s）软件解码 10-bit 4:2:2 纯帧内流代价高昂。
`apv_software_codec_cq` 标志为编码器添加了恒定质量码率控制模式。

### 16.3.13 IAMF：沉浸式音频解码

Android 17 中第二个新的 Codec2 家族是 IAMF 解码器，IAMF 是开放媒体联盟的
沉浸式音频模型与格式标准。IAMF 将基于场景和基于声道的沉浸式音频（类似
Dolby Atmos 风格的对象/床层混合，但免版税）描述为以 OBU（开放码流单元，
与 AV1 使用的容器概念相同）承载的“音频元素”和“混合呈现”树。该组件位于
`frameworks/av/media/codec2/components/iamf/`，且仅为解码器：树中没有
软件 IAMF 编码器。

```cpp
// frameworks/av/media/codec2/components/iamf/C2SoftIamfDec.cpp, line 38, 50
constexpr char COMPONENT_NAME[] = "c2.android.iamf.decoder";
// ... DOMAIN_AUDIO, MEDIA_MIMETYPE_AUDIO_IAMF ("audio/iamf")
```

该组件并未在 `frameworks/av` 中实现码流解析器，而是链接
`external/iamf_tools` 库，并通过一个小型 C++ API 表面
（`iamf_tools::api::IamfDecoderFactory` / `IamfDecoderInterface`，从
`<iamf_tools/iamf_decoder_factory.h>` 引入）驱动它。`external/iamf_tools`
是 16 到 17 变更集中最活跃的媒体仓库之一。因此，Codec2 封装器主要是
胶水代码：它将 OBU 馈送给解码器，拉回解码出的“时间单元”，并在 Android
的声道掩码词汇和 IAMF 的扬声器布局词汇之间进行转换。

这种转换是有趣的部分，它位于 `LayoutTranslation.cpp` 中。IAMF 将输出配置
表示为标准化布局（ITU-R BS.2051 声音系统和 IAMF 扩展布局），而不是
Android 的 `CHANNEL_OUT_*` 掩码。`GetIamfLayout` 将请求的 Android 声道掩码映射到
最接近的 IAMF 布局，而 `GetAndroidChannelMask` 则映射回来：

```cpp
// frameworks/av/media/codec2/components/iamf/C2SoftIamfDec.cpp, line 187
std::optional<iamf_tools::api::OutputLayout> C2SoftIamfDec::getTargetOutputLayout() {
    // ...
    //   stereo  -> kItu2051_SoundSystemA_0_2_0
    //   5.1     -> kItu2051_SoundSystemB_0_5_0
    //   7.1     -> kItu2051_SoundSystemI_0_7_0
    //   mono    -> kIAMF_SoundSystemExtension_0_1_0
}
```

`LayoutTranslation.h` 中的头文件注释明确说明，没有精确 IAMF 布局的掩码会
被拒绝，但 `CHANNEL_OUT_5POINT1POINT2` 和 `CHANNEL_OUT_7POINT1POINT2`
会被对齐到它们最接近的等效布局。这就是沉浸式混音如何向下渲染到设备实际
拥有的任何扬声器配置：应用程序请求声道数或掩码，解码器选择一个 IAMF
`OutputLayout`，`iamf_tools` 引擎内部执行下混/渲染，返回一个
`SelectedMix`，组件读取它来发布实际的输出声道掩码。

编解码器列表将该解码器声明为 `minsdk="36"`，并以内联方式记录了当前的
编解码器支持和 IAMF 配置文件限制：

```xml
<!-- frameworks/av/media/libstagefright/data/media_codecs_sw.xml, line 119 -->
<MediaCodec name="c2.android.iamf.decoder" type="audio/iamf" minsdk="36">
    <!-- IAMF v1.0 (Simple and Base profiles) support up to 18 input channels. -->
    <Limit name="channel-count" max="18" />
    <!-- The decoder currently supports Opus and PCM ... -->
    <Limit name="sample-rate" ranges="16000,32000,44100,48000,96000" />
    <Limit name="bitrate" range="1-21000000" />
</MediaCodec>
```

XML 注释追踪了实际的实现限制：在此阶段，解码器处理 Opus 和 PCM 子流
编解码器，而 `swcodec_flags.aconfig` 中的 `iamf_aac_flac` 标志是将其扩展到
AAC 和 FLAC 子流的大门。整个组件本身受 `iamf_software_decoder` 标志控制。
在框架侧，`codec_fwk.aconfig` 中的 `audio_mix_presentation_support` 标志
添加了 `MediaFormat.KEY_AUDIO_PRESENTATION_ID` 键，应用程序可使用该键在
IAMF 流提供的混合呈现之间进行选择。

### 16.3.14 进程内软件编解码器：ApexCodecs 和 LFI

从历史上看，Android 上的所有软件编解码器都在专用的 `media.swcodec` HAL 进程
中运行，即使编解码器是 Google 自己的软件实现，也要通过 Binder/Codec2-HAL 访问。
这种隔离对安全有益，但每次缓冲区传递都要支付一次 IPC 跳跃和进程边界的成本。
Android 17 通过一个新的模块 API `libapexcodecs` 为选定的软件音频编解码器引入了
一条**进程内**路径，使得编解码器在保持 Codec2 编程模型的同时，直接在客户端
进程内运行。

该模块位于 `frameworks/av/media/module/libapexcodecs/`，其公共 API 是
`ApexCodecs.h`：

```cpp
// frameworks/av/media/module/libapexcodecs/include/apex/ApexCodecs.h
/**
 * An API to access and operate codecs implemented within an APEX module,
 * used only by the OS when using the codecs within a client process
 * (instead of via a HAL).
 * NOTE: Many of the constants and types mirror the ones in the Codec 2.0 API.
 */
```

正如注释所述，`ApexCodec_*` 类型故意镜像了 Codec2 的词汇
（`ApexCodec_Status`、`ApexCodec_Configurable`、线性/图形缓冲区、支持值查询），
因此相同的参数和缓冲区模型无需 HAL 跳跃即可传递。在同一目录下的编解码器
实现是薄 C2 到 ApexCodec 的适配器：`C2ApexAacDec` 和 `C2ApexOpusDec`
封装了现有的 AAC 和 Opus 软件解码器。

在运行时，`ApexCodecsStoreImpl.cpp` 中根据标志和平台约束决定哪些编解码器有资格：

```cpp
// frameworks/av/media/module/libapexcodecs/ApexCodecsStoreImpl.cpp, line 108
static std::map<std::string, ComponentDesc> BuildCodecs() {
    std::map<std::string, ComponentDesc> codecs;
#ifdef __aarch64__
    if (android::media::swcodec::flags::opus_inproc_software_decoder()) {
        // 64-bit-only devices, API level >= 37
        if (GetApiLevel() >= 37 && sIs64bitOnly) {
            AddCodec<C2ApexOpusDec>(&codecs);
        }
    }
#endif
    if (android::media::swcodec::flags::rust_aac_software_decoder()) {
        if (GetApiLevel() >= 37) {
            AddCodec<C2ApexAacDec>(&codecs);
        }
    }
    // ...
}
```

门控条件较为保守：进程内 Opus 解码器仅允许在 API 级别 37 或更高版本的
纯 64 位 `aarch64` 设备上使用，而进程内 AAC 解码器则依赖于
`rust_aac_software_decoder` 标志。相应的框架标志（位于
`frameworks/av/media/aconfig/codec_fwk.aconfig` 中的
`in_process_sw_audio_codec` 和 `in_process_sw_audio_codec_support`）控制
`MediaCodecList` 和 Codec2 客户端
（`frameworks/av/media/codec2/hal/client/client.cpp`）是否宣传并路由到
进程内变体。`frameworks/av/media/libstagefright/MediaCodecList.cpp` 和
`frameworks/av/media/libmedia/MediaCodecInfo.cpp` 包含了
`in_process_sw_audio_codec_support()` 检查，用于决定给定的组件落入哪个列表。

在客户端进程内运行编解码器重新引发了 HAL 进程原本旨在解决的安全问题，
因此 Android 17 将进程内路径与一种新的沙箱技术配对。`in_process_sw_codec_lfi`
标志为其命名：LFI，即轻量级故障隔离（Lightweight Fault Isolation）。
LFI 存在于 `frameworks/av` 之外，位于新的 `system/lfi` 项目中（随 16 到 17
变更集提供的 `external/lfi/*` 仓库提供了支持），它通过软件故障隔离编解码器的
内存访问和控制流，在进程内对原生代码进行沙箱化，而不是依赖单独的地址空间。
其目的是在保持进程内运行编解码器的低延迟和低功耗优势的同时，将畸形码流攻击
的破坏范围限制在沙箱内，而非整个客户端。LFI 是进程内安全方案；
`libapexcodecs` 是编解码器交付和 API 方案；`in_process_sw_*` 标志是开启此
组合的开关。

### 16.3.15 VVC (H.266)：供应商编解码器的框架管道

Android 17 在 MIME 类型 `video/vvc` 下添加了对 VVC（多功能视频编码，
H.266）的框架支持。与 APV 和 IAMF 不同，树中没有随附的 VVC 软件编解码器：
没有 `frameworks/av/media/codec2/components/vvc/` 目录，没有
`c2.android.vvc` 组件，也没有 `media_codecs_sw.xml` 条目。Android 17
添加的是供应商解码器插入的管道，这样配备了硬件或供应商 VVC 编解码器的设备
就可以通过标准的 `MediaCodec` 和 `MediaExtractor` API 将其暴露出来。

原生层和 Java 层的 MIME 常量均已存在：

```cpp
// frameworks/av/media/module/foundation/MediaDefs.cpp, line 41
const char *MEDIA_MIMETYPE_VIDEO_VVC = "video/vvc";
```

```java
// frameworks/base/media/java/android/media/MediaFormat.java, line 188
@FlaggedApi(FLAG_VVC_SUPPORT)
public static final String MIMETYPE_VIDEO_VVC = "video/vvc";
```

`MediaCodecInfo` 获得了 VVC 配置文件常量（`VVCProfileMain10`、
`VVCProfileMain10Still`、`VVCProfileMain10HDR10` 等）以及匹配的
层级/等级常量（`VVCMainTierLevel10` 到 `VVCHighTierLevel63`），所有这些
都在 `@FlaggedApi(FLAG_VVC_SUPPORT)` 的保护下。在 Codec2 侧，`C2Config.h`
从 `_C2_PL_VVC_BASE` 定义了 `PROFILE_VVC_*` 枚举，`C2Config.cpp` 携带了
字符串到枚举的映射表，允许供应商编解码器声明诸如 `vvc-main-10` 和
`vvc-main-10-still` 等配置文件：

```cpp
// frameworks/av/media/codec2/vndk/C2Config.cpp, line 138
{ "vvc-main-10" , C2Config::PROFILE_VVC_MAIN_10 },
{ "vvc-main-10-still" , C2Config::PROFILE_VVC_MAIN_10_STILL },
// ... 15 vvc- profile mappings here (plus 23 vvc- level mappings in a separate table) ...
```

`VideoCapabilities` 根据 `codec_fwk.aconfig` 中的 `vvc_support()` 标志，
对照此集合验证已声明的 VVC 编解码器的配置文件/等级：

```cpp
// frameworks/av/media/libmedia/VideoCapabilities.cpp, line 1871
} else if (android::media::codec::vvc_support()
        && base::EqualsIgnoreCase(mMediaType, MIMETYPE_VIDEO_VVC)) {
```

容器支持随后出现在 MP4 提取器中，其中 VVC 轨道仅在 Android 17 及更高
版本上，并且仅在设置了第二个标志时才被识别：

```cpp
// frameworks/av/media/module/extractors/mp4/MPEG4Extractor.cpp, line 5714
mIsVVC = false;
if (isAtLeastRelease(37, "CinnamonBun")) {
    mIsVVC = com::android::media::extractor::flags::extractor_mp4_enable_vvc() &&
             !strcasecmp(mime, MEDIA_MIMETYPE_VIDEO_VVC);
}
```

因此，AOSP 17 中的 VVC 是由两个标志控制的解码侧管道：`vvc_support`
（`frameworks/av/media/aconfig/codec_fwk.aconfig`）用于框架的配置文件/
等级以及 `MediaCodec` 集成，而 `extractor_mp4_enable_vvc`
（`frameworks/av/media/module/extractors/extractor.aconfig`）用于 MP4 解复用。
设备能否实际解码 `video/vvc` 取决于供应商是否提供编解码器组件。
## 16.4 媒体播放器（MediaPlayer）与媒体录制器（MediaRecorder）

### 16.4.1 MediaPlayerService

`frameworks/av/media/libmediaplayerservice/MediaPlayerService.cpp` 中的 `MediaPlayerService`
是管理所有媒体播放会话的系统服务。它运行在
`mediaserver` 进程中，并以 `"media.player"` 服务名注册。

```cpp
// frameworks/av/media/libmediaplayerservice/MediaPlayerService.cpp, line 21-22
#define LOG_TAG "MediaPlayerService"
// Proxy for media player implementations
```

该服务通过其 `create()` 方法创建客户端会话：

```cpp
// frameworks/av/media/libmediaplayerservice/MediaPlayerService.cpp, line 503
sp<IMediaPlayer> MediaPlayerService::create(
        const sp<IMediaPlayerClient>& client,
        audio_session_t audioSessionId,
        const AttributionSourceState& attributionSource)
{
    int32_t connId = android_atomic_inc(&mNextConnId);
    AttributionSourceState verifiedAttributionSource = attributionSource;
    verifiedAttributionSource.pid = VALUE_OR_FATAL(
        legacy2aidl_pid_t_int32_t(IPCThreadState::self()->getCallingPid()));
    verifiedAttributionSource.uid = VALUE_OR_FATAL(
        legacy2aidl_uid_t_int32_t(IPCThreadState::self()->getCallingUid()));

    sp<Client> c = new Client(
            this, verifiedAttributionSource, connId, client, audioSessionId);
    // ...
    return c;
}
```

每次客户端连接都会获得一个唯一的连接 ID（`connId`），并且
`AttributionSourceState` 会依据实际调用进程的 PID 和 UID 进行验证，
以防伪冒。

该服务还提供了对编解码器列表（codec list）的访问：

```cpp
// frameworks/av/media/libmediaplayerservice/MediaPlayerService.cpp, line 528
sp<IMediaCodecList> MediaPlayerService::getCodecList() const {
    return MediaCodecList::getLocalInstance();
}
```

该服务内置了全面的 dumpsys 支持（起始于第 609 行），这对调试非常宝贵。
执行 `adb shell dumpsys media.player` 会输出所有活跃播放会话的详细信息，包括：

- 客户端归因（UID、PID、包名）
- 播放器状态（播放中、暂停、停止）
- 音频输出配置（流类型、音量、延迟）
- 打开的文件描述符和内存映射
- 每个活跃解码器/编码器的编解码器信息

MediaPlayerService 还管理着一个重要的 MediaRecorderClient 列表：

```cpp
// frameworks/av/media/libmediaplayerservice/MediaPlayerService.cpp, line 614
SortedVector< sp<Client> > clients;
SortedVector< sp<MediaRecorderClient> > mediaRecorderClients;
// ...
for (const sp<Client> &c : clients) {
    c->dump(fd, args);
}
```

### 16.4.2 NuPlayer：默认的媒体播放器

NuPlayer 是默认的 `MediaPlayerBase` 实现，用于所有本地和流媒体播放。
它位于 `frameworks/av/media/libmediaplayerservice/nuplayer/` 目录，由多个源文件组成，总计超过 8000 行代码：

| 文件 | 行数 | 用途 |
|---|---|---|
| `NuPlayer.cpp` | 3,265 | 核心播放器逻辑、操作队列 |
| `NuPlayerRenderer.cpp` | 2,239 | 音频/视频同步 |
| `NuPlayerDecoder.cpp` | 1,394 | 解码器管理（封装 MediaCodec） |
| `NuPlayerDriver.cpp` | 1,240 | MediaPlayerBase 接口适配器 |
| `GenericSource.cpp` | -- | 本地文件播放 |
| `HTTPLiveSource.cpp` | -- | HLS 流媒体 |
| `RTSPSource.cpp` | -- | RTSP 流媒体 |
| `RTPSource.cpp` | -- | RTP 流媒体 |
| `StreamingSource.cpp` | -- | MPEG-TS 流媒体 |

```mermaid
graph TD
    subgraph "NuPlayer Architecture"
        Driver["NuPlayerDriver<br/>(MediaPlayerBase)"]
        NP["NuPlayer"]

        subgraph "Sources"
            GS["GenericSource<br/>(local files)"]
            HLS["HTTPLiveSource<br/>(HLS)"]
            RTSP["RTSPSource"]
            RTP["RTPSource"]
            SS["StreamingSource<br/>(MPEG-TS)"]
        end

        subgraph "Decoders"
            AD["NuPlayerDecoder<br/>(audio)"]
            VD["NuPlayerDecoder<br/>(video)"]
            PT["DecoderPassThrough<br/>(compressed audio)"]
        end

        Renderer["NuPlayerRenderer<br/>(A/V sync)"]
        CC["NuPlayerCCDecoder<br/>(captions)"]
    end

    Driver --> NP
    NP --> GS
    NP --> HLS
    NP --> RTSP
    NP --> RTP
    NP --> SS

    NP --> AD
    NP --> VD
    NP --> PT
    NP --> Renderer
    NP --> CC

    AD --> Renderer
    VD --> Renderer
```

NuPlayer 采用 **操作模式（Action pattern）** 处理延迟操作。这是一个操作队列，
其中的操作应在特定条件满足时执行（例如，在刷新完成后）：

```cpp
// frameworks/av/media/libmediaplayerservice/nuplayer/NuPlayer.cpp, line 68
struct NuPlayer::Action : public RefBase {
    Action() {}
    virtual void execute(NuPlayer *player) = 0;
};

struct NuPlayer::SeekAction : public Action {
    explicit SeekAction(int64_t seekTimeUs, MediaPlayerSeekMode mode)
        : mSeekTimeUs(seekTimeUs), mMode(mode) {
    }
    virtual void execute(NuPlayer *player) {
        player->performSeek(mSeekTimeUs, mMode);
    }
};

struct NuPlayer::ResumeDecoderAction : public Action {
    explicit ResumeDecoderAction(bool needNotify)
        : mNeedNotify(needNotify) {
    }
    virtual void execute(NuPlayer *player) {
        player->performResumeDecoders(mNeedNotify);
    }
};

struct NuPlayer::SetSurfaceAction : public Action {
    explicit SetSurfaceAction(const sp<Surface> &surface)
        : mSurface(surface) {
    }
    virtual void execute(NuPlayer *player) {
        player->performSetSurface(mSurface);
    }
};

struct NuPlayer::FlushDecoderAction : public Action {
    FlushDecoderAction(FlushCommand audio, FlushCommand video)
        : mAudio(audio), mVideo(video) {
    }
    virtual void execute(NuPlayer *player) {
        player->performDecoderFlush(mAudio, mVideo);
    }
};
```

延迟操作模式解决了媒体播放器中的一个常见问题：像 seek 这样的操作需要同时刷新音频和视频解码器，等待刷新完成，然后从新位置恢复播放。NuPlayer 并非去实现复杂的多步状态机，而是将操作排入队列，让它们按顺序执行。

### 16.4.3 NuPlayerDecoder：MediaCodec 封装

`NuPlayerDecoder` 封装了 `MediaCodec`，供 NuPlayer 内部使用。它处理以下任务：

- 基于源轨道格式的编解码器选择与初始化
- 从 NuPlayer 源向输入缓冲区馈送数据
- 消费输出缓冲区并转发给渲染器
- 编解码器错误处理与恢复
- 格式变化检测与处理

该解码器使用 MediaCodec 的回调 API 以 **异步模式** 运行，这意味着它会接收
`onInputBufferAvailable` 和 `onOutputBufferAvailable` 回调，而不是用 `dequeueInputBuffer` / `dequeueOutputBuffer` 轮询。

### 16.4.4 NuPlayerRenderer：音视频同步

`NuPlayerRenderer`（共 2,239 行）负责关键的音频与视频播放同步任务。它实现了：

- **音视频同步**：视频帧被安排在相对于音频时间线的正确时间渲染。音频轨道的播放位置作为主时钟。
- **音频轨道管理**：创建并管理用于 PCM 音频输出的 `AudioTrack`。
- **帧调度**：利用显示设备的 vsync 时序安排视频帧渲染，以最大程度减少抖动。
- **播放速度**：通过对音频重采样并调整视频帧时序来支持变速播放。
- **暂停 / 恢复**：通过正确的时间戳处理处理暂停和恢复。

### 16.4.5 StagefrightRecorder

`frameworks/av/media/libmediaplayerservice/StagefrightRecorder.cpp` 中的 `StagefrightRecorder`
实现了用于录制音频和视频的 `MediaRecorderBase` 接口。它通过连接源（相机、麦克风）到编码器再到复用器（muxer），来编排录制管线。

```cpp
// frameworks/av/media/libmediaplayerservice/StagefrightRecorder.cpp, line 128
StagefrightRecorder::StagefrightRecorder(const AttributionSourceState& client)
    : MediaRecorderBase(client),
      mWriter(NULL),
      mOutputFd(-1),
      mAudioSource((audio_source_t)AUDIO_SOURCE_CNT),
      mPrivacySensitive(PRIVACY_SENSITIVE_DEFAULT),
      mVideoSource(VIDEO_SOURCE_LIST_END),
      // ... RTP/RTSP parameters ...
      mStarted(false),
      mSelectedDeviceId(AUDIO_PORT_HANDLE_NONE),
      mDeviceCallbackEnabled(false),
      mSelectedMicDirection(MIC_DIRECTION_UNSPECIFIED),
      mSelectedMicFieldDimension(MIC_FIELD_DIMENSION_NORMAL) {
    ALOGV("Constructor");
    mMetricsItem = NULL;
    mAnalyticsDirty = false;
    reset();
}
```

StagefrightRecorder 支持多种输出格式，并为每种格式采用相应的写入器（writer）：

```mermaid
graph TD
    subgraph "Audio Sources"
        MIC["AudioSource<br/>(microphone)"]
    end

    subgraph "Video Sources"
        CAM["CameraSource"]
        TL["CameraSourceTimeLapse"]
        SURF["Surface input"]
    end

    subgraph "Encoders (via MediaCodecSource)"
        AE["Audio Encoder<br/>(AAC, AMR, Opus)"]
        VE["Video Encoder<br/>(H.264, HEVC, VP8, etc.)"]
    end

    subgraph "Writers (Muxers)"
        MP4["MPEG4Writer<br/>(MP4/3GP)"]
        TS["MPEG2TSWriter<br/>(MPEG-TS)"]
        AMR["AMRWriter"]
        AAC["AACWriter"]
        OGG["OggWriter"]
        WebM["WebmWriter"]
        RTP["ARTPWriter"]
    end

    MIC --> AE
    CAM --> VE
    TL --> VE
    SURF --> VE

    AE --> MP4
    VE --> MP4
    AE --> TS
    VE --> TS
    AE --> AMR
    AE --> AAC
    AE --> OGG
    AE --> WebM
    VE --> WebM
    AE --> RTP
    VE --> RTP
```

写入器对多种容器格式的支持可以从导入语句中看出：

```cpp
// frameworks/av/media/libmediaplayerservice/StagefrightRecorder.cpp, line 27+
#include <webm/WebmWriter.h>
// ...
#include <media/stagefright/AMRWriter.h>
#include <media/stagefright/AACWriter.h>
#include <media/stagefright/CameraSource.h>
#include <media/stagefright/CameraSourceTimeLapse.h>
#include <media/stagefright/MPEG2TSWriter.h>
#include <media/stagefright/MPEG4Writer.h>
#include <media/stagefright/OggWriter.h>
#include <media/stagefright/rtsp/ARTPWriter.h>
```

StagefrightRecorder 收集大量用于遥测的指标：

```cpp
// frameworks/av/media/libmediaplayerservice/StagefrightRecorder.cpp, line 82
static const char *kKeyRecorder = "recorder";
static const char *kRecorderLogSessionId = "android.media.mediarecorder.log-session-id";
static const char *kRecorderAudioBitrate = "android.media.mediarecorder.audio-bitrate";
static const char *kRecorderAudioChannels = "android.media.mediarecorder.audio-channels";
static const char *kRecorderAudioSampleRate = "android.media.mediarecorder.audio-samplerate";
static const char *kRecorderFrameRate = "android.media.mediarecorder.frame-rate";
static const char *kRecorderHeight = "android.media.mediarecorder.height";
static const char *kRecorderWidth = "android.media.mediarecorder.width";
static const char *kRecorderVideoBitrate = "android.media.mediarecorder.video-bitrate";
```

电量追踪被集成到录制管线中：

```cpp
// frameworks/av/media/libmediaplayerservice/StagefrightRecorder.cpp, line 115
static void addBatteryData(uint32_t params) {
    sp<IBinder> binder =
        defaultServiceManager()->waitForService(String16("media.player"));
    sp<IMediaPlayerService> service = interface_cast<IMediaPlayerService>(binder);
    if (service.get() == nullptr) {
        ALOGE("%s: Failed to get media.player service", __func__);
        return;
    }
    service->addBatteryData(params);
}
```

这确保系统的电池统计信息能够正确统计视频编码这一耗电密集型操作。

Android 17 为 `MediaRecorder` 添加了恒定质量录制路径。旧的
`setVideoEncodingBitRate()` 以比特率为目标；新的
`setVideoEncodingQuality()` 则要求编码器保持一个质量级别，并让比特率上下浮动，从而避免复杂场景被限制码流：

```java
// frameworks/base/media/java/android/media/MediaRecorder.java, line 1177
@FlaggedApi(FLAG_QUALITY_SETTING_SUPPORT)
public void setVideoEncodingQuality(@IntRange(from = 0) int quality) {
    Preconditions.checkArgument(quality >= 0, "Video encoding quality is negative");
    setParameter("video-param-encoding-quality=" + quality);
}
```

质量值因编码器而异；应用可以通过 `MediaCodecInfo.EncoderCapabilities.getQualityRange()` 查询有效的范围。同时设置质量和比特率的行为是未定义的。该参数经
`StagefrightRecorder::setParamVideoEncodingQuality()` 传入 `mVideoEncodingQuality`，
当录制器构建编码器格式时，它会将该值写在 `"quality"` 键下：

```cpp
// frameworks/av/media/libmediaplayerservice/StagefrightRecorder.cpp, line 2108
if (mVideoEncodingQuality != -1) {
    format->setInt32("quality", mVideoEncodingQuality);
}
```

`MediaCodecSource::adjustMediaFormatForConstantQuality()` 是请求被执行或放弃的地方。它检查所选编码器是否声明支持
`BITRATE_MODE_CQ`；如果支持，它将 `KEY_BITRATE_MODE` 设为 `BITRATE_MODE_CQ`，
如果不支持，则记录一条警告并移除 `quality` 键，使录制回退到比特率控制：

```cpp
// frameworks/av/media/libstagefright/MediaCodecSource.cpp, line 520
int32_t videoEncodingQuality = -1;
if (format->findInt32(KEY_QUALITY, &videoEncodingQuality) && videoEncodingQuality != -1) {
    if (!isCQSupported) {
        ALOGW("Selected encoder does not support CQ mode, falling back to bitrate control.");
        format->removeEntryByName(KEY_QUALITY);
    } else {
        format->setInt32(KEY_BITRATE_MODE, BITRATE_MODE_CQ);
    }
}
```

`BITRATE_MODE_CQ` 与 `ACodec` 映射到
`OMX_Video_ControlRateConstantQuality` 的恒定质量码率控制模式是同一个（第 16.2.7 节）；Android 17 的添加是录制器层的 API
以及编码器能力检查，将录制会话路由到该模式。整个路径由
`FLAG_QUALITY_SETTING_SUPPORT` 标志控制。

### 16.4.6 媒体播放器回放管线

从应用到硬件的完整回放管线：

```mermaid
sequenceDiagram
    participant App as Application
    participant MPS as MediaPlayerService
    participant NP as NuPlayer
    participant Src as GenericSource
    participant Ext as MediaExtractor
    participant Dec as NuPlayerDecoder
    participant MC as MediaCodec
    participant Rend as NuPlayerRenderer
    participant AT as AudioTrack
    participant SF as SurfaceFlinger

    App->>MPS: create() + setDataSource()
    MPS->>NP: setDataSource()
    NP->>Src: setDataSource()
    Src->>Ext: Create extractor

    App->>MPS: prepare()
    NP->>Src: prepareAsync()
    Src->>Ext: getTrackFormat()

    App->>MPS: start()
    NP->>Dec: configure + start (audio)
    NP->>Dec: configure + start (video)
    Dec->>MC: configure + start

    loop Playback
        Src->>Dec: onInputBufferAvailable
        Dec->>MC: queueInputBuffer
        MC-->>Dec: onOutputBufferAvailable
        Dec->>Rend: queueBuffer (audio/video)
        Rend->>AT: write (audio PCM)
        Rend->>SF: releaseOutputBuffer (video)
    end
```

---
## 16.5 相机服务（Camera Service）

### 16.5.1 CameraService 架构

`frameworks/av/services/camera/libcameraservice/CameraService.cpp` 中的 `CameraService` 
是 Android 中所有相机操作的中心权威。该文件共计 7019 行，负责管理相机设备发现、客户端连接、安全性、资源分配，以及 Java API 与厂商相机 HAL（硬件抽象层）之间的接口。

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp, line 17-18
#define LOG_TAG "CameraService"
#define ATRACE_TAG ATRACE_TAG_CAMERA
```

该服务在系统启动期间进行初始化：

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp, line 189
CameraService::CameraService(
        std::shared_ptr<CameraServiceProxyWrapper> cameraServiceProxyWrapper,
        std::shared_ptr<AttributionAndPermissionUtils> attributionAndPermissionUtils) :
        // ...
        mEventLog(DEFAULT_EVENT_LOG_LENGTH),
        mNumberOfCameras(0),
        mNumberOfCamerasWithoutSystemCamera(0),
        mSoundRef(0), mInitialized(false),
        mAudioRestriction(
            hardware::camera2::ICameraDeviceUser::AUDIO_RESTRICTION_NONE) {
    ALOGI("CameraService started (pid=%d)", getpid());
}
```

### 16.5.2 提供者（Provider）枚举与设备发现

在首次引用时（`onFirstRef`，第 225 行），CameraService 初始化相机子系统：

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp, line 225
void CameraService::onFirstRef()
{
    ALOGI("CameraService process starting");
    BnCameraService::onFirstRef();

    // Update battery life tracking if service is restarting
    BatteryNotifier& notifier(BatteryNotifier::getInstance());
    notifier.noteResetCamera();
    notifier.noteResetFlashlight();

    status_t res = INVALID_OPERATION;
    res = enumerateProviders();
    if (res == OK) {
        mInitialized = true;
    }

    mUidPolicy = new UidPolicy(this);
    mUidPolicy->registerSelf();
    mSensorPrivacyPolicy = new SensorPrivacyPolicy(this, mAttributionAndPermissionUtils);
    mSensorPrivacyPolicy->registerSelf();
    mInjectionStatusListener = new InjectionStatusListener(this);
```

`enumerateProviders()` 方法（第 278 行）创建 `CameraProviderManager` 并发现所有可用相机：

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp, line 278
status_t CameraService::enumerateProviders() {
    status_t res;
    std::vector<std::string> deviceIds;
    std::unordered_map<std::string, std::set<std::string>> unavailPhysicalIds;
    {
        Mutex::Autolock l(mServiceLock);
        if (nullptr == mCameraProviderManager.get()) {
            mCameraProviderManager = new CameraProviderManager();
            res = mCameraProviderManager->initialize(this);
            // ...
        }
        mCameraProviderManager->setUpVendorTags();

        if (nullptr == mFlashlight.get()) {
            mFlashlight = new CameraFlashlight(mCameraProviderManager, this);
        }
        res = mFlashlight->findFlashUnits();
        deviceIds = mCameraProviderManager->getCameraDeviceIds(&unavailPhysicalIds);
    }

    for (auto& cameraId : deviceIds) {
        if (getCameraState(cameraId) == nullptr) {
            onDeviceStatusChanged(cameraId, CameraDeviceStatus::PRESENT);
        }
    }
```

提供者枚举过程包括：

1. 创建 `CameraProviderManager`，用以发现相机 HAL 提供者
2. 设置厂商定义的相机元数据（Metadata）标签
3. 枚举闪光灯单元
4. 查询所有相机设备 ID，包括逻辑多摄（Logical multi-camera）配置中的物理相机
5. 将发现的每一个相机注册到服务中

该服务还会同时注册 HIDL 和 AIDL VNDK 接口，供厂商访问：

```cpp
    sp<HidlCameraService> hcs = HidlCameraService::getInstance(this);
    if (hcs->registerAsService() != android::OK) {
        ALOGW("%s: Did not register default android.frameworks.cameraservice.service@2.2",
              __FUNCTION__);
    }

    if (!AidlCameraService::registerService(this)) {
        ALOGE("%s: Failed to register default AIDL VNDK CameraService", __FUNCTION__);
    }
```

### 16.5.3 Camera API1 与 API2

Android 支持两套相机 API：

```mermaid
graph TD
    subgraph "Application APIs"
        A1["Camera API1<br/>(deprecated since API 21)"]
        A2["Camera2 API<br/>(current)"]
        AX["CameraX<br/>(Jetpack wrapper)"]
    end

    subgraph "CameraService Clients"
        C1["Camera2Client<br/>(api1/ directory)"]
        C2["CameraDeviceClient<br/>(api2/ directory)"]
    end

    subgraph "Camera HAL3"
        D["Camera3Device<br/>(device3/ directory)"]
    end

    A1 --> C1
    A2 --> C2
    AX --> C2

    C1 --> D
    C2 --> D
```

两套 API 最终都与 Camera HAL3 设备通信，但通过不同的客户端实现：

- **`Camera2Client`** （`api1/Camera2Client.h`）：将传统的 API1 接口转换为 Camera HAL3 操作。为尚未迁移到 Camera2 的应用提供向后兼容性。

- **`CameraDeviceClient`** （`api2/CameraDeviceClient.h`）：Camera2 API 的原生客户端，可直接访问 Camera HAL3 功能，包括手动控制、RAW 捕获、重新处理（Reprocessing）和多摄支持。

### 16.5.4 Camera3Device：HAL3 接口

`device3/` 目录包含 Camera HAL3 设备实现，它是 CameraService 与厂商相机硬件之间的桥梁：

```
device3/
  Camera3Device.cpp          # Main HAL3 device wrapper
  Camera3Device.h
  Camera3OutputStream.cpp    # Output stream management
  Camera3InputStream.cpp     # Input stream (reprocessing)
  Camera3IOStreamBase.cpp    # Base I/O stream
  Camera3SharedOutputStream.cpp  # Shared output streams
  Camera3StreamSplitter.cpp  # Stream splitting
  Camera3BufferManager.cpp   # Buffer allocation
  StatusTracker.cpp          # Device state tracking
  DistortionMapper.cpp       # Lens distortion correction
  ZoomRatioMapper.cpp        # Zoom coordinate mapping
  RotateAndCropMapper.cpp    # Rotation/crop transforms
  PreviewFrameSpacer.cpp     # Preview frame timing
```

`Camera3Device` 实现了核心的捕获请求（Capture Request）管线：

```mermaid
sequenceDiagram
    participant App as CameraDeviceClient
    participant D as Camera3Device
    participant HAL as Camera HAL
    participant ISP as Image Signal Processor

    App->>D: submitRequest(CaptureRequest)
    D->>D: Validate request + configure streams
    D->>HAL: processCaptureRequest()
    HAL->>ISP: Program sensor + ISP
    ISP-->>HAL: Frame captured
    HAL-->>D: processCaptureResult()
    D-->>App: onCaptureCompleted(CaptureResult)
    D-->>App: onImageAvailable (via Surface)
```

### 16.5.5 安全与权限模型

CameraService 实现了在文件顶部定义的复杂权限模型：

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp, line 93-96
const char* kActivityServiceName = "activity";
const char* kSensorPrivacyServiceName = "sensor_privacy";
const char* kAppopsServiceName = "appops";
const char* kProcessInfoServiceName = "processinfo";
```

权限检查与 Android 的 `AppOpsManager` 集成：

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp, line 102
android::PermissionChecker::PermissionResult appOpModeToPermissionResult(int32_t res) {
    switch (res) {
        case android::AppOpsManager::MODE_ERRORED:
            return android::PermissionChecker::PERMISSION_HARD_DENIED;
        case android::AppOpsManager::MODE_IGNORED:
            return android::PermissionChecker::PERMISSION_SOFT_DENIED;
        case android::AppOpsManager::MODE_ALLOWED:
            return android::PermissionChecker::PERMISSION_GRANTED;
    }
    return android::PermissionChecker::PERMISSION_HARD_DENIED;
}
```

相机访问涉及多个安全层次：

1. **Android 权限**（`android.permission.CAMERA`）
2. **AppOps 追踪**（实现针对每个应用的相机访问控制）
3. **传感器隐私**（硬件/软件隐私开关）
4. **UID 策略**（后台应用限制）
5. **系统相机限制**（部分相机仅对系统应用可见）
6. **虚拟设备隔离**（虚拟设备上下文中的相机）

虚拟设备相机 ID 映射器（第 344 行）支持 Android 的多设备特性，不同虚拟设备可拥有不同的相机映射：

```cpp
auto [deviceId, mappedCameraId] =
    mVirtualDeviceCameraIdMapper.getDeviceIdAndMappedCameraIdPair(cameraId);
```

### 16.5.6 Camera NDK

相机 NDK（Native Development Kit，原生开发套件）提供 C API，允许从原生代码访问相机，常用于游戏引擎和跨平台框架。它通过 JNI 对 Camera2 API 进行封装：

```mermaid
graph LR
    NDK["NDK Camera API<br/>(ACameraManager, ACaptureRequest)"]
    JNI["JNI Bridge"]
    Java["Camera2 Java API"]
    CS["CameraService"]

    NDK --> JNI
    JNI --> Java
    Java --> CS
```

NDK 相机 API 包括：

- `ACameraManager`：相机发现与访问
- `ACameraDevice`：相机设备控制
- `ACameraCaptureSession`：捕获会话管理
- `ACaptureRequest`：请求构建器
- `ACameraMetadata`：元数据访问
- `AImageReader`：图像输出

---
## 16.6 媒体提取器（Media Extractors）

### 16.6.1 NuMediaExtractor

`frameworks/av/media/libstagefright/NuMediaExtractor.cpp` 中的 `NuMediaExtractor` 为媒体容器的解封装（demuxing）提供原生接口。它封装了 `MediaExtractor` 接口，并增加了数据源（data source）管理、轨道选择和样本读取功能。

```cpp
// frameworks/av/media/libstagefright/NuMediaExtractor.cpp, line 53
NuMediaExtractor::NuMediaExtractor(EntryPoint entryPoint)
    : mEntryPoint(entryPoint),
      mTotalBitrate(-1LL),
      mDurationUs(-1LL) {
}
```

`EntryPoint` 参数追踪提取器（extractor）的创建来源，从而支持按 API 进行遥测。

数据源可以通过 URI、文件描述符或原始的 `DataSource` 对象来设置：

```cpp
// frameworks/av/media/libstagefright/NuMediaExtractor.cpp, line 106
status_t NuMediaExtractor::setDataSource(
        const sp<MediaHTTPService> &httpService,
        const char *path,
        const KeyedVector<String8, String8> *headers) {
    Mutex::Autolock autoLock(mLock);
    if (mImpl != NULL || path == NULL) {
        return -EINVAL;
    }
    sp<DataSource> dataSource =
        DataSourceFactory::getInstance()->CreateFromURI(httpService, path, headers);
    if (dataSource == NULL) {
        return -ENOENT;
    }
    return initMediaExtractor(dataSource);
}

status_t NuMediaExtractor::setDataSource(int fd, off64_t offset, off64_t size) {
    // ...
    sp<FileSource> fileSource = new FileSource(dup(fd), offset, size);
    status_t err = fileSource->initCheck();
    if (err != OK) {
        return err;
    }
    return initMediaExtractor(fileSource);
}
```

实际的提取器创建被委托给 `MediaExtractorFactory`：

```cpp
// frameworks/av/media/libstagefright/NuMediaExtractor.cpp, line 75
status_t NuMediaExtractor::initMediaExtractor(const sp<DataSource>& dataSource) {
    status_t err = OK;
    mImpl = MediaExtractorFactory::Create(dataSource);
    if (mImpl == NULL) {
        ALOGE("%s: failed to create MediaExtractor", __FUNCTION__);
        return ERROR_UNSUPPORTED;
    }
    setEntryPointToRemoteMediaExtractor();
    // ...
    mName = mImpl->name();
    err = updateDurationAndBitrate();
    if (err == OK) {
        mDataSource = dataSource;
    }
    return OK;
}
```

提取器还支持用于受 DRM 保护的广播内容的条件接收系统（CAS，Conditional Access System）：

```cpp
// frameworks/av/media/libstagefright/NuMediaExtractor.cpp, line 181
status_t NuMediaExtractor::setMediaCas(const HInterfaceToken &casToken) {
    ALOGV("setMediaCas: casToken={%s}", arrayToString(casToken).c_str());
    Mutex::Autolock autoLock(mLock);
    if (casToken.empty()) {
        return BAD_VALUE;
    }
    mCasToken = casToken;
    if (mImpl != NULL) {
        status_t err = mImpl->setMediaCas(casToken);
        // ...
    }
```

### 16.6.2 MediaExtractorFactory

`frameworks/av/media/libstagefright/MediaExtractorFactory.cpp` 中的 `MediaExtractorFactory` 实现了提取器插件系统。提取器作为共享库从特定目录加载，从而支持供应商提供的格式。

```cpp
// frameworks/av/media/libstagefright/MediaExtractorFactory.cpp, line 43
// static
sp<IMediaExtractor> MediaExtractorFactory::Create(
        const sp<DataSource> &source, const char *mime) {
    ALOGV("MediaExtractorFactory::Create %s", mime);

    if (!property_get_bool("media.stagefright.extractremote", true)) {
        // local extractor
        ALOGW("creating media extractor in calling process");
        return CreateFromService(source, mime);
    } else {
        // remote extractor
        sp<IBinder> binder = defaultServiceManager()->getService(
            String16("media.extractor"));
        if (binder != 0) {
            sp<IMediaExtractorService> mediaExService(
                    interface_cast<IMediaExtractorService>(binder));
            sp<IMediaExtractor> ex;
            mediaExService->makeExtractor(
                    CreateIDataSourceFromDataSource(source),
                    mime ? std::optional<std::string>(mime) : std::nullopt,
                    &ex);
            return ex;
        }
    }
    return NULL;
}
```

这里的关键设计决策是**默认远程提取（remote extraction）**。`media.stagefright.extractremote` 属性（默认值为 true）使得提取器插件在隔离的 `media.extractor` 进程中运行。这是一项安全措施：媒体容器解析是最常见的攻击面之一，在沙盒进程中运行它可以限制解析漏洞带来的影响。

嗅探机制（第 132 行）遍历所有已加载的插件，为给定的数据源找到最佳匹配：

```cpp
// frameworks/av/media/libstagefright/MediaExtractorFactory.cpp, line 132
void *MediaExtractorFactory::sniff(
        const sp<DataSource> &source, float *confidence, void **meta,
        FreeMetaFunc *freeMeta, sp<ExtractorPlugin> &plugin,
        uint32_t *creatorVersion) {
    *confidence = 0.0f;
    *meta = nullptr;
    // ...
    void *bestCreator = NULL;
    for (auto it = plugins->begin(); it != plugins->end(); ++it) {
        ALOGV("sniffing %s", (*it)->def.extractor_name);
        float newConfidence;
        // Each plugin returns a confidence score [0.0, 1.0]
        // The plugin with the highest confidence wins
```

每个提取器插件针对给定的数据源报告一个置信度评分（0.0 到 1.0）。工厂会选择置信度最高的插件。这种机制允许多个插件支持相同的容器格式，最专用的插件将获得优先权。

插件系统使用 `ExtractorDef` 结构体：

```cpp
// frameworks/av/media/libstagefright/MediaExtractorFactory.cpp, line 106
struct ExtractorPlugin : public RefBase {
    ExtractorDef def;
    void *libHandle;
    String8 libPath;
    String8 uuidString;

    ExtractorPlugin(ExtractorDef definition, void *handle, String8 &path)
        : def(definition), libHandle(handle), libPath(path) {
        for (size_t i = 0; i < sizeof ExtractorDef::extractor_uuid; i++) {
            uuidString.appendFormat("%02x", def.extractor_uuid.b[i]);
        }
    }
    ~ExtractorPlugin() {
        if (libHandle != nullptr) {
            ALOGV("closing handle for %s %d", libPath.c_str(), def.extractor_version);
            dlclose(libHandle);
        }
    }
};
```

### 16.6.3 容器格式支持（Container Format Support）

Android 通过其提取器插件支持多种容器格式：

| 容器 | 提取器 | 描述 |
|---|---|---|
| MP4/M4A/3GP | MPEG4Extractor | ISO BMFF 族系 |
| Matroska/WebM | MatroskaExtractor | Matroska 容器 |
| MPEG-TS | MPEG2TSExtractor | 传输流 |
| MPEG-PS | MPEG2PSExtractor | 节目流 |
| Ogg | OggExtractor | Ogg 容器 |
| WAV | WAVExtractor | 波形音频 |
| FLAC | FLACExtractor | 自由无损音频编解码器 |
| AMR | AMRExtractor | 自适应多速率 |
| AAC (ADTS) | AACExtractor | 原始 AAC 流 |
| MIDI | MidiExtractor | 乐器数字接口 |
| MP3 | MP3Extractor | MPEG-1/2 音频层 III |

一个典型 MP4 文件的提取流水线：

```mermaid
graph LR
    DS["DataSource<br/>(file/network)"]
    MEF["MediaExtractorFactory<br/>(sniff & create)"]
    MP4["MPEG4Extractor<br/>(parse moov/mdat)"]

    subgraph "Track Outputs"
        VT["Video Track<br/>(H.264/H.265/AV1)"]
        AT["Audio Track<br/>(AAC/Opus)"]
        ST["Subtitle Track<br/>(text)"]
    end

    DS --> MEF
    MEF --> MP4
    MP4 --> VT
    MP4 --> AT
    MP4 --> ST
```

---
## 16.7 视频能力（Video Capabilities）

### 16.7.1 VideoCapabilities

`frameworks/av/media/libmedia/VideoCapabilities.cpp` 中的 `VideoCapabilities` 提供了查询编解码器（codec）能做什么的基础设施：支持的分辨率、帧率、比特率等。这是 Java 层 `MediaCodecInfo.VideoCapabilities` 类的原生对应实现。

```cpp
// frameworks/av/media/libmedia/VideoCapabilities.cpp, line 18-19
#define LOG_TAG "VideoCapabilities"
```

该类定义了基本范围：

```cpp
// frameworks/av/media/libmedia/VideoCapabilities.cpp, line 33
static const Range<int64_t> POSITIVE_INT64 = Range((int64_t)1, INT64_MAX);
static const Range<int32_t> BITRATE_RANGE = Range<int32_t>(0, 500000000);
static const Range<int32_t> FRAME_RATE_RANGE = Range<int32_t>(0, 960);
static const Range<Rational> POSITIVE_RATIONALS =
    Range<Rational>(Rational((int32_t)1, INT32_MAX),
                    Rational(INT32_MAX, (int32_t)1));
```

最大比特率 500 Mbps 和最大帧率 960 fps 代表了能力系统的理论上限。各个编解码器将在这些范围内报告其实际限制。

能力查询系统支持多维约束。例如，`getSupportedWidthsFor(height)` 根据给定的高度计算有效的宽度范围：

```cpp
// frameworks/av/media/libmedia/VideoCapabilities.cpp, line 67
std::optional<Range<int32_t>> VideoCapabilities::getSupportedWidthsFor(
        int32_t height) const {
    Range<int32_t> range = mWidthRange;
    if (!mHeightRange.contains(height)
            || (height % mHeightAlignment) != 0) {
        ALOGE("unsupported height");
        return std::nullopt;
    }

    const int32_t heightInBlocks = divUp(height, mBlockHeight);
    // constrain by block count and by block aspect ratio
    const int32_t minWidthInBlocks = std::max(
            divUp(mBlockCountRange.lower(), heightInBlocks),
            (int32_t)std::ceil(mBlockAspectRatioRange.lower().asDouble()
                    * heightInBlocks));
    const int32_t maxWidthInBlocks = std::min(
            mBlockCountRange.upper() / heightInBlocks,
            (int32_t)(mBlockAspectRatioRange.upper().asDouble()
                    * heightInBlocks));
    range = range.intersect(
            (minWidthInBlocks - 1) * mBlockWidth + mWidthAlignment,
            maxWidthInBlocks * mBlockWidth);

    // constrain by smaller dimension limit
    if (height > mSmallerDimensionUpperLimit) {
        range = range.intersect(1, mSmallerDimensionUpperLimit);
    }

    // constrain by aspect ratio
    range = range.intersect(
            (int32_t)std::ceil(mAspectRatioRange.lower().asDouble() * height),
            (int32_t)(mAspectRatioRange.upper().asDouble() * height));
    if (range.empty()) {
        return std::nullopt;
    }
    return range;
}
```

能力计算使用 **宏块模型（macroblock model）**：编解码器的能力以块（block）表示（AVC 通常为 16x16，HEVC 为 64x64），支持的分辨率范围根据最大块数、块宽高比约束、对齐要求以及小尺寸限制计算得出。

给定分辨率下的帧率能力使用相同的块模型：

```cpp
// frameworks/av/media/libmedia/VideoCapabilities.cpp, line 145
std::optional<Range<double>> VideoCapabilities::getSupportedFrameRatesFor(
        int32_t width, int32_t height) const {
    if (!supports(std::make_optional<int32_t>(width),
                  std::make_optional<int32_t>(height),
                  std::nullopt /* rate */)) {
        ALOGE("Unsupported size. width: %d, height: %d", width, height);
        return std::nullopt;
    }
```

### 16.7.2 MediaProfiles

`frameworks/av/media/libmedia/MediaProfiles.cpp` 中的 `MediaProfiles` 从 XML 配置文件解析设备特定的媒体能力配置文件（profiles）。这些配置文件定义了：

- 支持的相机录制质量等级（QCIF、CIF、480p、720p、1080p、2160p、4K DCI、8K UHD）
- 编码器配置（编解码器、比特率、帧率）
- 文件格式支持

配置文件按优先级顺序搜索：

```cpp
// frameworks/av/media/libmedia/MediaProfiles.cpp, line 45
std::array<char const*, 5> const& getXmlPaths() {
    static std::array<std::string const, 5> const paths =
        []() -> decltype(paths) {
            constexpr std::array<char const*, 4> searchDirs = {
                "product/etc/",
                "odm/etc/",
                "vendor/etc/",
                "system/etc/",
            };
            char variant[PROPERTY_VALUE_MAX];
            property_get("ro.media.xml_variant.profiles", variant, "_V1_0");
            std::string fileName =
                std::string("media_profiles") + variant + ".xml";
            return { searchDirs[0] + fileName,
                     searchDirs[1] + fileName,
                     searchDirs[2] + fileName,
                     searchDirs[3] + fileName,
                     "system/etc/media_profiles.xml" };
        }();
```

搜索顺序（`product` > `odm` > `vendor` > `system`）允许每个定制层进行设备特定的覆盖。变体属性 `ro.media.xml_variant.profiles` 可针对不同的设备 SKU 启用不同的配置文件。

支持的编码器/解码器名称映射非常全面：

```cpp
// frameworks/av/media/libmedia/MediaProfiles.cpp, line 89
const MediaProfiles::NameToTagMap MediaProfiles::sVideoEncoderNameMap[] = {
    {"h263", VIDEO_ENCODER_H263},
    {"h264", VIDEO_ENCODER_H264},
    {"m4v",  VIDEO_ENCODER_MPEG_4_SP},
    {"vp8",  VIDEO_ENCODER_VP8},
    {"hevc", VIDEO_ENCODER_HEVC},
    {"vp9",  VIDEO_ENCODER_VP9},
    {"dolbyvision", VIDEO_ENCODER_DOLBY_VISION},
    {"apv", VIDEO_ENCODER_APV},
};

const MediaProfiles::NameToTagMap MediaProfiles::sAudioEncoderNameMap[] = {
    {"amrnb",  AUDIO_ENCODER_AMR_NB},
    {"amrwb",  AUDIO_ENCODER_AMR_WB},
    {"aac",    AUDIO_ENCODER_AAC},
    {"heaac",  AUDIO_ENCODER_HE_AAC},
    {"aaceld", AUDIO_ENCODER_AAC_ELD},
    {"opus",   AUDIO_ENCODER_OPUS}
};
```

HDR 格式支持也被声明：

```cpp
// frameworks/av/media/libmedia/MediaProfiles.cpp, line 106
const MediaProfiles::NameToTagMap MediaProfiles::sHdrFormatNameMap[] = {
    {"sdr", HDR_FORMAT_NONE},
    {"hlg", HDR_FORMAT_HLG},
    {"hdr10", HDR_FORMAT_HDR10},
    {"hdr10+", HDR_FORMAT_HDR10PLUS},
    {"dolbyvision", HDR_FORMAT_DOLBY_VISION},
};

const MediaProfiles::NameToTagMap MediaProfiles::sChromaSubsamplingNameMap[] = {
    {"yuv 4:2:0", CHROMA_SUBSAMPLING_YUV_420},
    {"yuv 4:2:2", CHROMA_SUBSAMPLING_YUV_422},
    {"yuv 4:4:4", CHROMA_SUBSAMPLING_YUV_444},
};
```

以及从 QCIF 到 8K UHD 的摄像机质量等级：

```cpp
// frameworks/av/media/libmedia/MediaProfiles.cpp, line 136
const MediaProfiles::NameToTagMap MediaProfiles::sCamcorderQualityNameMap[] = {
    {"low", CAMCORDER_QUALITY_LOW},
    {"high", CAMCORDER_QUALITY_HIGH},
    {"qcif", CAMCORDER_QUALITY_QCIF},
    {"cif", CAMCORDER_QUALITY_CIF},
    {"480p", CAMCORDER_QUALITY_480P},
    {"720p", CAMCORDER_QUALITY_720P},
    {"1080p", CAMCORDER_QUALITY_1080P},
    {"2160p", CAMCORDER_QUALITY_2160P},
    {"qvga", CAMCORDER_QUALITY_QVGA},
    {"vga", CAMCORDER_QUALITY_VGA},
    {"4kdci", CAMCORDER_QUALITY_4KDCI},
    {"qhd", CAMCORDER_QUALITY_QHD},
    {"2k", CAMCORDER_QUALITY_2K},
    {"8kuhd", CAMCORDER_QUALITY_8KUHD},
```

### 16.7.3 编解码器发现与选择（Codec Discovery and Selection）

编解码器选择过程涉及多个组件协同工作：

```mermaid
graph TD
    subgraph "Discovery"
        MCL["MediaCodecList<br/>(system-wide codec registry)"]
        MCI["MediaCodecInfo<br/>(per-codec capabilities)"]
        VC["VideoCapabilities<br/>(resolution/fps/bitrate)"]
        AC["AudioCapabilities<br/>(sample rate/channels)"]
    end

    subgraph "Configuration"
        MP["MediaProfiles<br/>(device profiles XML)"]
        MC2["media_codecs.xml<br/>(codec list XML)"]
        MC2P["media_codecs_performance.xml<br/>(performance data)"]
    end

    subgraph "Selection"
        FMC["findMatchingCodecs()"]
        Rank["Codec ranking<br/>(HW > SW, vendor > generic)"]
    end

    MC2 --> MCL
    MC2P --> MCL
    MCL --> MCI
    MCI --> VC
    MCI --> AC
    MP --> MCL
    MCL --> FMC
    FMC --> Rank
```

`media_codecs.xml` 文件位于 vendor 或 system 分区，声明设备上所有可用的编解码器。`media_codecs_performance.xml` 文件提供性能数据（实际可达分辨率 x 帧率的组合测量值），使框架能够区分可稳定支持 4K@30fps 的编解码器与仅能稳定支持 1080p@30fps 的编解码器。

### 16.7.4 编解码器功能标志（Codec Feature Flags）

编解码器能力系统支持用于指示可选功能的功能标志：

| 功能标志 | 描述 |
|---|---|
| `adaptive-playback` | 支持在不重新启动的情况下进行分辨率更改 |
| `secure-playback` | 支持 DRM 保护的内容 |
| `tunneled-playback` | 支持硬件隧道渲染 |
| `low-latency` | 支持用于游戏/会议的低延迟模式 |
| `multiple-frames` | 支持每个缓冲区批处理多个帧 |
| `partial-frame` | 支持部分帧输入 |
| `frame-parsing` | 支持帧边界检测 |
| `dynamic-timestamp` | 支持在编码过程中更改时间戳 |

这些功能在 `media_codecs.xml` 中声明，并通过 `MediaCodecInfo.CodecCapabilities.isFeatureSupported()` 进行查询。

---
## 16.8 附录：深入探讨主题

### 16.8.1 ALooper/AHandler/AMessage 框架

Stagefright 消息传递框架是媒体栈中所有异步操作的基础。理解它对于阅读任何媒体源代码都至关重要。

#### ALooper：事件循环

`ALooper` 是一个运行事件循环（event loop）的线程，它从队列中取出消息并分发给已注册的处理器（handler）。关键特性：

- **线程安全**：可以从任何线程发布消息；消息被原子地入队，并在 looper 线程上顺序处理。
- **定时投递**：消息可以延迟发布（`msg->post(delayUs)`），从而实现基于定时器的操作。
- **优先级**：Looper 能以不同的线程优先级运行。视频编解码器（codec）的 looper 以 `ANDROID_PRIORITY_AUDIO` 优先级运行，以确保低延迟。

```mermaid
sequenceDiagram
    participant Client as 客户端线程
    participant Looper as ALooper 线程
    participant Handler as AHandler
    
    Client->>Looper: 投递消息（msg->post()）
    Looper->>Looper: 事件循环：轮询并取出消息
    Looper->>Handler: onMessageReceived(msg)
    Handler-->>Looper: 处理完成
    Note over Looper: 当新一轮循环开始时，处理下一个消息
```

#### AMessage：带类型的消息

`AMessage` 是一个键值对容器，用于在组件之间传输数据：

```cpp
sp<AMessage> msg = new AMessage(kWhatCodecCompleted, this);
msg->setInt32("width", 1920);
msg->setInt32("height", 1080);
msg->setBuffer("csd-0", codecSpecificData);
msg->post();
```

#### PostAndAwaitResponse：同步 RPC

`PostAndAwaitResponse` 模式将异步消息传递转换为同步函数调用：

```mermaid
sequenceDiagram
    participant Caller as 调用线程
    participant Target as 目标 Looper
    
    Caller->>Target: msg->postAndAwaitResponse(&response)
    Target->>Target: 处理消息
    Target->>Caller: response->postReply()
    Caller->>Caller: 等待回复，然后返回
    Note over Caller: 调用线程在此期间阻塞
```

此模式在整个 MediaCodec 中被用于 `configure()`、`start()`、`stop()`、`queueInputBuffer()` 和 `dequeueOutputBuffer()` 等方法。

### 16.8.2 MediaCodec 域分类

MediaCodec 将编解码器分为三个域（domain），每个域的行为不同：

| 域 | Looper | CPU Boost | 电源 | 资源类型 |
|---|---|---|---|---|
| `DOMAIN_VIDEO` | 专用 `CodecLooper` | 1080p+ 时 HDR | 跟踪 | 硬件/软件视频编解码器 |
| `DOMAIN_AUDIO` | 共享主 looper | 从不 | 跟踪 | 硬件/软件音频编解码器 |
| `DOMAIN_IMAGE` | 共享主 looper | 从不 | 不跟踪 | 硬件/软件图像编解码器 |

视频编解码器获得一个专用的 looper 线程，因为视频处理对延迟敏感：编解码器消息处理中的停顿会直接导致丢帧。音频和图像编解码器共享主 looper，因为它们对时序的要求不那么严格。

### 16.8.3 安全编解码路径（DRM）

受 DRM 保护的内容的安全编解码路径涉及额外的组件：

```mermaid
flowchart TD
    App[应用] --> MC[MediaCodec]
    MC --> Crypto[MediaDrm / CryptoPlugin]
    MC --> Codec[安全硬件编解码器]
    App --> MediaDrm[MediaDrm 会话管理]
    MediaDrm --> Crypto
    Crypto --> Codec
    Codec --> Sur[Surface 安全覆盖层]
    Sur --> Display[带 HDCP 的显示器]
    
    Crypto -.- TEE[在 TEE 中运行]
```

关键安全属性：

1. 解密后的内容永远不会存在于 CPU 可访问的内存中
2. 解码后的帧直接通过安全缓冲区路径传输
3. HDCP（高带宽数字内容保护）保护显示链路
4. 加密插件运行在 TEE（可信执行环境）中

`queueSecureInputBuffer` 方法将加密元数据（密钥、IV、子样本映射、模式）传递给加密子系统，该子系统直接解密到仅硬件解码器可访问的安全内存中。

### 16.8.4 隧道播放模式

隧道播放绕过标准缓冲区交换，直接通过硬件渲染视频：

```mermaid
sequenceDiagram
    participant App as 应用
    participant MC as MediaCodec
    participant Dec as 硬件解码器
    participant HW as 显示硬件
    
    App->>MC: configure(tunneled=true)
    App->>MC: start()
    App->>MC: queueInputBuffer()
    MC->>Dec: 安全的隧道式缓冲区
    Note over Dec, HW: 音视频同步由硬件处理
    Dec->>HW: 直接渲染（无 Surface 缓冲区）
    HW-->>App: 仅通知；看不到帧
```

在隧道模式下：

- 应用程序永远不会看到解码后的帧
- 音频和视频同步完全由硬件处理
- 帧时序由硬件音视频同步单元控制
- 这通常能实现更低的延迟和更高的能效
- 仅在支持此功能的硬件编解码器上可用

### 16.8.5 低延迟模式

对于游戏和视频会议，低延迟模式可减少编解码器的内部缓冲：

```cpp
AMediaFormat_setInt32(format, "low-latency", 1);
// 或者
format->setInt32(KEY_LOW_LATENCY, 1);
```

当低延迟模式激活时：

- 输出延迟最小化（通常为 0-1 帧）
- 重排序被禁用或最小化
- 编解码器可能跳过 B 帧解码
- 宁愿丢帧也不进行缓冲

### 16.8.6 多访问单元（大帧）音频

像 IAMF 和 xHE-AAC 这样的现代音频编解码器可以从在单个缓冲区中处理多个音频帧中获益：

```mermaid
flowchart LR
    App[应用] --> Pack[打包多个访问单元]
    Pack --> QB[queueInputBuffers]
    QB --> AC[音频编解码器]
    AC --> Process[在单个 work 项中处理所有 AU]
```

`queueInputBuffers`（复数）API 通过接受一个 `BufferInfosWrapper` 来支持此功能，该包装器描述了更大缓冲区内每个访问单元（access unit）的边界和时间戳。这减少了逐帧开销，并实现了更高效的处理流水线。

### 16.8.7 Codec2 与 OMX 功能比较

| 特性 | OMX (ACodec) | Codec2 (CCodec) |
|---|---|---|
| 参数系统 | 扁平索引 + void* | 类型化的 C2Param 结构体 |
| 缓冲区模型 | 独立的输入/输出队列 | 统一的 C2Work |
| 错误处理 | OMX_EVENTTYPE | c2_status_t + 详细的失败信息 |
| 厂商参数 | 有限的 OMX 扩展 | 第一类厂商参数 |
| 组件发现 | 全局 OMX 注册表 | 每个存储的组件列表 |
| 进程模型 | 进程内或 HIDL | AIDL HAL（独立进程） |
| 缓冲区分配 | OMX_AllocateBuffer | C2BlockPool + 分配器 |
| 卡住检测 | 应用必须自行实现 | 内置 CCodecWatchdog |
| 多帧输入 | 不支持 | AccessUnitInfo |
| 逐帧调优 | 不支持 | C2Work 调优 |
| HAL 规范 | OMX IL 1.1.2 | android.hardware.media.c2 |
| 状态 | 维护模式 | 积极开发 |

### 16.8.8 媒体框架进程边界

```mermaid
graph TD
    subgraph App进程
        App[应用]
        Ex[MediaExtractor]
    end
    
    subgraph mediaserver
        MS[MediaPlayerService]
        MC[MediaCodecService]
    end
    
    subgraph codec进程
        CC[CCodec + 厂商组件]
    end
    
    subgraph extractor进程
        ME[ExtractorService]
    end
    
    App -->|Binder| MS
    MS -->|AIDL| MC
    MC -->|AIDL HAL| CC
    App -->|Binder| Ex
    Ex -->|Binder| ME
```

每个进程边界都代表一个安全隔离边界：

- **应用到 mediaserver**：Binder IPC，带 UID/PID 验证
- **mediaserver 到 media.codec**：AIDL HAL，带 SELinux 策略
- **mediaserver 到 media.extractor**：Binder IPC，沙箱化进程
- **应用到 cameraserver**：Binder IPC，带相机权限检查
- **cameraserver 到 Camera HAL**：AIDL/HIDL，带厂商隔离

### 16.8.9 MediaCodec 生命周期概要表

| 状态 | 进入动作 | 有效操作 | 退出条件 |
|---|---|---|---|
| 未初始化 | 构造函数 / release() | init() | 调用了 init() |
| 正在初始化 | 发布了 init() | （等待） | 组件已分配 |
| 已初始化 | 组件已分配 | configure(), release() | 调用了 configure() |
| 正在配置 | 发布了 configure() | （等待） | 组件已配置 |
| 已配置 | 组件已配置 | start(), release() | 调用了 start() |
| 正在启动 | 发布了 start() | （等待） | 启动完成 |
| 已启动 | 启动完成 | queue/dequeue/flush/stop/release | 其中任何一个 |
| 正在刷新 | 发布了 flush() | （等待） | 刷新完成 |
| 已刷新 | 刷新完成 | start(), stop(), release() | 调用了 start()/stop() |
| 正在停止 | 发布了 stop() | （等待） | 停止完成 |
| 正在释放 | 发布了 release() | （等待） | 释放完成 |

### 16.8.10 编解码器指标键参考

所有指标键均以 `android.media.mediacodec.` 为前缀：

| 类别 | 键后缀 | 类型 | 描述 |
|---|---|---|---|
| 身份 | `codec` | string | 组件名称 |
| 身份 | `mime` | string | MIME 类型 |
| 身份 | `mode` | string | audio/video/image |
| 身份 | `encoder` | int32 | 0=解码器, 1=编码器 |
| 身份 | `hardware` | int32 | 0=软件, 1=硬件 |
| 身份 | `secure` | int32 | 0=普通, 1=安全 |
| 身份 | `tunneled` | int32 | 0=普通, 1=隧道 |
| 分辨率 | `width` | int32 | 视频宽度 |
| 分辨率 | `height` | int32 | 视频高度 |
| 分辨率 | `rotation` | int32 | 0/90/180/270 |
| 性能 | `frame-rate` | int32 | 帧率 |
| 性能 | `operating-rate` | int32 | 运行速率 |
| 性能 | `bitrate` | int32 | 比特率 |
| 性能 | `bitrate_mode` | string | CQ/VBR/CBR |
| 延迟 | `latency.max` | int64 | 最大延迟（微秒） |
| 延迟 | `latency.min` | int64 | 最小延迟（微秒） |
| 延迟 | `latency.avg` | int64 | 平均延迟（微秒） |
| 延迟 | `latency.n` | int32 | 样本计数 |
| 质量 | `freeze-count` | int32 | 冻结事件计数 |
| 质量 | `freeze-score` | double | 冻结严重程度 |
| 质量 | `judder-count` | int32 | 抖动事件计数 |
| 质量 | `judder-score` | double | 抖动严重程度 |
| 渲染 | `frames-released` | int64 | 已释放的总帧数 |
| 渲染 | `frames-rendered` | int64 | 实际显示的帧数 |
| 渲染 | `frames-dropped` | int64 | 已丢弃（超时） |
| 渲染 | `frames-skipped` | int64 | 已跳过 |
| 错误 | `errcode` | int32 | 错误代码 |
| 错误 | `errstate` | string | 错误状态 |
| 生命周期 | `lifetimeMs` | int64 | 总生命时长（毫秒） |

### 16.8.11 详细缓冲区生命周期详解

要完全理解 MediaCodec，我们必须跟踪缓冲区经历的每个阶段。`queueInputBuffer` 和 `dequeueOutputBuffer` 方法揭示了完整的协议。

#### 输入缓冲区入队

```cpp
status_t queueInputBuffer(
    size_t index,
    off_t offset, size_t size,
    int64_t presentationTimeUs,
    uint32_t flags,
    AString *errorDetailMsg);
```

参数含义：

- **index**：从 `dequeueInputBuffer` 获取的缓冲区槽位
- **offset**：缓冲区中有效数据起始位置的字节偏移量
- **size**：有效数据字节数
- **presentationTimeUs**：以微秒为单位的显示时间戳
- **flags**：位字段，包括 `BUFFER_FLAG_CODEC_CONFIG`、`BUFFER_FLAG_END_OF_STREAM`、`BUFFER_FLAG_KEY_FRAME`、`BUFFER_FLAG_DECODE_ONLY`

#### 大帧音频（多访问单元缓冲区）

更新的 API 支持在单个缓冲区中入队多个访问单元，这对于大帧音频编解码器尤为重要：

```cpp
status_t queueInputBuffers(
    size_t numBuffers,
    const BufferInfo *bufferInfos,
    const AMediaFormat *format);
```

标志聚合逻辑很微妙：仅当所有访问单元都设置了 `BUFFER_FLAG_DECODE_ONLY` 时（通过 AND 操作），该标志才在聚合中被设置。其他标志则在任一访问单元设置它们时被设置（通过 OR 操作）。表达式 `bufferFlags & (andFlags | (~flagsinAllAU))` 通过屏蔽掉“所有必须一致”的标志（除非它们出现在每个访问单元中）来实现这一点。

#### 安全输入缓冲区（DRM）

对于受 DRM 保护的内容，安全入队路径包括加密元数据：

```cpp
status_t queueSecureInputBuffer(
    size_t index,
    off_t offset,
    size_t size,
    int64_t presentationTimeUs,
    uint32_t flags,
    const CryptoPlugin::Pattern &pattern,
    const CryptoPlugin::SubSample *subSamples,
    size_t numSubSamples,
    const uint8_t *key,
    const uint8_t *iv,
    CryptoPlugin::Mode mode,
    AString *errorDetailMsg);
```

`CryptoPlugin::SubSample` 结构描述了缓冲区哪些部分是加密的，哪些是明文（未加密）。`pattern` 参数支持 CENC 模式加密，其中加密以重复的加密和明文块模式进行。

#### Codec2 本地缓冲区入队

对于 Codec2 组件，有一个直接路径可避免传统的缓冲区转换：

```cpp
status_t queueBuffer(
    const sp<MediaCodecBuffer> &buffer,
    const sp<AMessage> &tunings,
    const sp<AMessage> &notify);
```

此路径直接接受一个 `C2Buffer`，以及每个缓冲区的 `tunings`（调优参数）—— 这些运行时参数更改仅对此特定缓冲区生效。这允许应用程序在逐帧基础上更改编码器参数（如比特率）。

#### 输出缓冲区出队

`dequeueOutputBuffer` 方法返回解码后的数据：

```cpp
status_t dequeueOutputBuffer(
    size_t *index,
    size_t *offset,
    size_t *size,
    int64_t *presentationTimeUs,
    uint32_t *flags,
    int64_t timeoutUs);
```

输出返回五项信息：

1. **index**：用于 `getOutputBuffer` 或 `releaseOutputBuffer` 的缓冲区槽位
2. **offset**：缓冲区中有效数据的起始位置
3. **size**：有效解码数据量
4. **presentationTimeUs**：此帧应显示的时间
5. **flags**：输出标志（EOS、编解码器配置等）

#### 输出渲染和释放

解码后的缓冲区可以渲染到 Surface 或直接释放：

```cpp
status_t renderOutputBufferAndRelease(
    size_t index, int64_t timestampNs);
status_t renderOutputBufferAndRelease(
    size_t index);
status_t releaseOutputBuffer(
    size_t index, bool render = true);
```

带时间戳的变体 `renderOutputBufferAndRelease(index, timestampNs)` 允许应用程序指定帧的确切显示时间，从而实现精确的帧步调，保证视频播放流畅。

---

### 16.8.12 onMessageReceived 处理器

中央消息分发器（第 4469 行）是 MediaCodec 异步架构的核心。它处理所有状态转换和缓冲区流：

```cpp
void MediaCodec::onMessageReceived(const sp<AMessage> &msg) {
    switch (msg->what()) {
        case kWhatCodecNotify:
            handleCodecNotify(msg); break;
        case kWhatFlush:
            handleFlush(); break;
        case kWhatStart:
            handleStart(); break;
        case kWhatStop:
            handleStop(); break;
        case kWhatRelease:
            handleRelease(); break;
        case kWhatConfigure:
            handleConfigure(msg); break;
        case kWhatQueueInputBuffer:
            handleQueueInputBuffer(msg); break;
        case kWhatDequeueInputBuffer:
            handleDequeueInputBuffer(msg); break;
        case kWhatDequeueOutputBuffer:
            handleDequeueOutputBuffer(msg); break;
        case kWhatReleaseOutputBuffer:
            handleReleaseOutputBuffer(msg); break;
        // ... 更多情况
    }
}
```

错误处理会区分 `DEAD_OBJECT`（编解码器进程已死亡）和其他错误。当检测到 `DEAD_OBJECT` 时，会设置 `kFlagSawMediaServerDie` 标志，触发特殊的恢复逻辑，尝试与编解码器服务重新连接。

---

### 16.8.13 电池和电源管理

MediaCodec 通过 `BatteryChecker` 与 Android 的电池跟踪系统集成：

```cpp
class BatteryChecker : public RefBase {
public:
    void onCodecActivity();
    void onCodecIdle();
    bool isActive() const;
private:
    static const nsecs_t kCheckIntervalNs = 5 * 1000 * 1000 * 1000LL; // 5 秒
    bool mActive;
    sp<IBatteryStats> mBatteryStats;
};
```

`BatteryChecker` 实现了一种基于超时的方法：当发生缓冲区活动时，它记录编解码器处于活动状态；如果在超时期间内没有活动，则记录编解码器为空闲。这防止了电池统计信息被已配置但未主动处理数据的编解码器所夸大。

此外，高分辨率 HDR 内容会触发 CPU 加速请求：

```cpp
if (hdrInfo && width >= 1920 && height >= 1080 && !isHardwareCodec()) {
    requestCpuBoost();
}
```

软件解码的 1080p 或更高分辨率的 HDR 内容会触发 CPU 加速，因为 HDR 到 SDR 转换所需的色调映射操作计算开销很大。

---

### 16.8.14 厂商参数支持

MediaCodec 通过发现和订阅 API 公开厂商特定参数：

```cpp
status_t subscribeToVendorParameters(
    const std::vector<std::string> &names);
status_t unsubscribeFromVendorParameters(
    const std::vector<std::string> &names);
status_t describeParameter(
    const std::string &name, CodecParameterDescriptor *desc);
```

这使得硬件厂商能够公开编解码器特定的调优参数（如厂商专有的质量设置或硬件特定模式），而无需修改核心 MediaCodec API。

---

### 16.8.15 出队处理器：同步模式细节

内部的 `handleDequeueOutputBuffer` 方法揭示了同步缓冲区管理的复杂性：

```cpp
bool MediaCodec::handleDequeueOutputBuffer(
        const sp<AMessage> &msg) {
    size_t index;
    size_t offset;
    size_t size;
    int64_t presentationTimeUs;
    uint32_t flags;
    int64_t timeoutUs;
    CHECK(msg->findSize("index", &index));
    CHECK(msg->findSize("offset", &offset));
    // ...
    // 处理 INFO_FORMAT_CHANGED, INFO_OUTPUT_BUFFERS_CHANGED
    // 丢弃 decode-only 帧，传播粘性错误
}
```

出队处理器实现了几个重要行为：

1. **输出格式更改** (`INFO_FORMAT_CHANGED`)：当编解码器的输出格式发生变化时（例如，自适应播放期间的分辨率改变），该更改作为 `dequeueOutputBuffer` 的特殊返回值传递，而不是作为单独的回调。

2. **输出缓冲区更改** (`INFO_OUTPUT_BUFFERS_CHANGED`)：当缓冲区集本身发生变化时，此信号告诉客户端重新获取缓冲区引用。

3. **仅解码缓冲区**：标记为仅解码的帧（用于 seek，此时帧必须解码但不显示）会被静默丢弃。

4. **粘性错误**：一旦发生致命错误，所有后续出队调用都会返回相同的错误，直到编解码器被重置。

---

### 16.8.16 ReleaseSurface：不显示地排空

当编解码器需要刷新或释放，但同时又持有着缓冲帧时，MediaCodec 会创建一个临时的 `ReleaseSurface` 来排空这些缓冲区：

```cpp
class ReleaseSurface : public Surface {
public:
    ReleaseSurface() {
        ANativeWindow *anw = nullptr;
        // 创建一个虚拟 Surface，它不会显示帧
        mGraphicBufferProducer = new BufferQueue();
        mGraphicBufferProducer->setMaxDequeuedBufferCount(1);
        // ...
    }
};
```

`ReleaseSurface` 创建一个虚拟缓冲区消费者，它会立即获取并释放任何入队的帧。这允许编解码器完成其挂起的输出操作，而无需真正的显示 Surface。

---

### 16.8.17 格式整形

MediaCodec 包含一项**格式整形（format shaping）**功能，可以修改编码器参数以提升视觉质量。`FormatShaper` 插件根据设备能力调整 QP（量化参数）值和其他设置：

```cpp
class FormatShaper {
public:
    void applyShaping(AMediaFormat *format,
                      const AMediaFormat *codecFormat);
    int32_t getModifiedFieldCount() const;
private:
    static constexpr const char* kCodecShapingEnhanced =
        "android.media.mediacodec.shaping-enhanced";
    int32_t mModifiedFields;
};
```

`kCodecShapingEnhanced` 指标跟踪修改了多少字段：-1 表示整形被禁用，0 或更多表示调整的字段数量。

---

### 16.8.18 Codec2 错误处理和恢复

Codec2 框架实现了分层错误处理：

```mermaid
flowchart TD
    subgraph Codec2进程
        Watchdog[CCodecWatchdog] --> |卡住检测| Release[释放序列]
    end
    
    subgraph MediaCodec
        Handler[onMessageReceived] --> |DEAD_OBJECT| Recover[恢复逻辑]
    end
    
    Release --> Handler
    Recover --> |重新初始化| Init[从已初始化状态开始]
```

当 `CCodecWatchdog` 检测到编解码器卡住（3.3 秒无活动）时，它会启动释放序列。如果编解码器进程死亡（`DEAD_OBJECT`），MediaCodec 的 `onMessageReceived` 处理器会触发完全恢复，包括从 `UNINITIALIZED` 状态重新初始化。

---

### 16.8.19 SimpleC2Component：基类模式

所有软件 Codec2 组件都扩展了 `SimpleC2Component`，该类定义在 `frameworks/av/media/codec2/components/base/SimpleC2Component.cpp` 中。此基类提供：

1. **线程管理**：一个工作处理线程，负责从队列中取出 `C2Work` 项
2. **缓冲池管理**：与 Codec2 缓冲区分配器系统集成
3. **标准生命周期**：`start()`、`stop()`、`flush()`、`reset()`、`release()`
4. **错误传播**：将编解码器特定错误映射到 `c2_status_t`

配套的 `SimpleInterface` 类提供了 `IntfImpl` 模式用于参数声明：

```mermaid
classDiagram
    class SimpleInterface {
        +IntfImpl impl
        +getParams() C2Param[]
        +setParams(C2Param[] params)
    }
    class SimpleC2Component {
        +process(C2Work work)
        +start()
        +stop()
        +flush()
        +reset()
        +release()
    }
    SimpleC2Component --> SimpleInterface : 使用
```

每个软件编解码器重写 `process()` 方法以实现其特定的解码或编码逻辑。基类处理队列管理、缓冲区分配和错误处理的所有样板代码。

---

### 16.8.20 StagefrightRecorder 输出格式选择

StagefrightRecorder 根据输出格式选择合适的写入器（writer）：

```mermaid
flowchart TD
    Recorder[StagefrightRecorder] --> |mp4 / 3gpp| MPEG4[MPEG4Writer]
    Recorder --> |webm| Webm[WebmWriter]
    Recorder --> |amr| AMR[AMRWriter]
    Recorder --> |aac| AAC[AACWriter]
    Recorder --> |mpeg2ts| TS[MPEG2TSWriter]
    Recorder --> |rtp| RTP[ARTPWriter]
```

每个写入器处理特定容器格式要求：

- **MPEG4Writer** 处理 MP4 和 3GP，包括 moov atom 管理、块交错以及 HEIF/AVIF 图像写入
- **WebmWriter** 为 VP8/VP9/Opus 内容生成基于 Matroska 的容器
- **AMRWriter** 和 **AACWriter** 处理简单的纯音频容器
- **MPEG2TSWriter** 生成适合流媒体传输的传输流（transport stream）
- **ARTPWriter** 为实时流媒体生成 RTP 数据包

---

### 16.8.21 MediaPlayerFactory：播放器选择

MediaPlayerService 使用工厂模式选择适当的播放器实现。`frameworks/av/media/libmediaplayerservice/MediaPlayerFactory.cpp` 中的 `MediaPlayerFactory` 可以实例化不同的播放器类型：

| 播放器类型 | 实现 | 使用场景 |
|---|---|---|
| `NU_PLAYER` | NuPlayerDriver | 所有本地/流媒体播放的默认选项 |
| `TEST_PLAYER` | TestPlayerStub | 测试和开发 |

历史上，Android 曾支持 `PV_PLAYER` (PacketVideo) 和 `SONIVOX_PLAYER` (MIDI)，但 NuPlayer 已将除测试之外的所有播放整合到单一实现中。

工厂选择基于内容类型和数据源：

```mermaid
flowchart LR
    MF[MediaPlayerFactory] --> |本地文件| Nu[NuPlayerDriver]
    MF --> |http/rtsp| Nu
    MF --> |测试| Test[TestPlayerStub]
```

---

### 16.8.22 NuPlayerRenderer：帧调度细节

NuPlayerRenderer 实现了一种复杂的帧调度算法，以实现流畅的视频播放：

```mermaid
sequenceDiagram
    participant Decoder as 解码器
    participant Renderer as NuPlayerRenderer
    participant AudioClock as 音频时钟
    participant Display as 显示
    
    Decoder->>Renderer: 视频帧 (pts)
    Renderer->>AudioClock: 获取当前媒体时间
    AudioClock-->>Renderer: 当前音频播放位置
    Renderer->>Renderer: 计算显示时间偏移
    alt 帧时间已到
        Renderer->>Display: 渲染帧
    else 帧过早
        Renderer->>Renderer: 等待（或丢弃如果太晚）
    end
```

渲染器使用音频时钟作为主定时参考。由于音频播放必须是连续的（断音是可闻的），视频渲染器会调整其时序以匹配音频位置。这就是为什么音频停顿通常会导致视频停顿，反之则不然。

---

### 16.8.23 Camera HAL3 请求流水线细节

Camera3Device 实现了一个复杂的请求流水线：

```mermaid
flowchart LR
    App[应用] --> |捕获请求| CamDevice[Camera3Device]
    CamDevice --> |转换| HAL[Camer HAL]
    HAL --> |结果/部分结果| CamDevice
    CamDevice --> |完成| App
    
    subgraph Camera3Device跟踪
        InFlight[进行中的请求]
        Status[StatusTracker]
    end
```

Camera3Device 跟踪进行中的请求以确保：

- 结果按顺序传递
- 部分结果正确累积
- 缓冲区引用得到适当管理
- 过时的请求被检测并清理

`StatusTracker` 监控设备状态，确保在空闲、活动和错误状态之间正确转换。

---

### 16.8.24 流管理和缓冲区分配

device3 目录包含几种专门的流类型：

```mermaid
classDiagram
    class Camera3OutputStream {
        +getBufferQueue()
        +returnBuffer()
    }
    class Camera3InputStream {
        +queueBuffer()
    }
    class Camera3SharedOutputStream {
        +addConsumer()
        +removeConsumer()
    }
    class Camera3StreamSplitter {
        +split(stream, consumers[])
    }
    Camera3OutputStream --|> Camera3Stream
    Camera3InputStream --|> Camera3Stream
    Camera3SharedOutputStream --|> Camera3Stream
    Camera3StreamSplitter ..> Camera3OutputStream : 管理多个消费者
```

- **Camera3OutputStream**：标准输出流，将帧排入 Surface（BufferQueue 消费者）。用于预览、录制和静态捕获。
- **Camera3InputStream**：用于再处理的输入流。允许将捕获的帧反馈回相机流水线，以进行降噪或 HDR+ 合并等操作。
- **Camera3SharedOutputStream**：允许多个消费者共享单个相机输出流，用于同时预览和分析。
- **Camera3StreamSplitter**：将单个流拆分为多个副本，供不同消费者使用。

`Camera3BufferManager` 处理缓冲区分配策略：

- 为低延迟操作预分配缓冲区
- 动态缓冲区分配以最小化内存使用
- 在重新配置期间在流之间传递缓冲区

---

### 16.8.25 相机手电筒（闪光灯）管理

CameraService 还管理设备手电筒：

```cpp
status_t CameraService::setTorchMode(
        const String16& cameraId, bool enabled,
        const sp<IBinder>& clientBinder) {
    // 通过虚拟设备映射器实现
    sp<CameraDeviceBase> device = getDevice(cameraId);
    if (device == nullptr) return -ENODEV;
    return device->setTorchMode(enabled);
}
```

手电筒管理与虚拟设备映射器集成，确保手电筒状态更新以正确的相机 ID 映射发送给虚拟设备。

---

### 16.8.26 提取器安全架构

媒体提取器（extractor）的安全模型值得特别关注，因为媒体解析是最容易受攻击的攻击面之一：

```mermaid
flowchart TD
    App[应用] --> |Binder| MediaServer[MediaServer]
    MediaServer --> |Binder/沙箱| ExtractorService[ExtractorService 独立进程]
    ExtractorService --> |dlopen| ExtractorPlugin[提取器插件 .so]
    
    subgraph ExtractorService 保护
        Seccomp[seccomp 过滤器: 白名单系统调用]
        Caps[无网络/传感器权限]
    end
```

提取器进程具有：

- **最小权限**：无权访问网络、传感器或其他服务
- **Seccomp 过滤器**：系统调用白名单限制了攻击面
- **独立的地址空间**：利用提取器漏洞不会危及主媒体服务
- **插件隔离**：每个提取器都是使用 `dlopen` 加载的共享库，支持模块化更新

可以将 `media.stagefright.extractremote` 属性设置为 `false` 以进行调试，从而在进程内运行提取器，但在生产环境中绝不应这样做。

---

### 16.8.27 提取器插件加载

提取器插件加载机制使用 Linux 动态链接：

```mermaid
flowchart LR
    ExtractorService[ExtractorService] --> |dlopen| Lib[libextractor.so]
    Lib --> |dlsym: GETEXTRACTORDEF| Def[ExtractorDef结构体]
    Def --> Sniff[sniff函数]
    Def --> Create[create函数]
```

每个提取器共享库导出一个符号 `GETEXTRACTORDEF`，该符号返回一个 `ExtractorDef` 结构体，其中包含：

- 提取器名称和版本
- 用于标识的 UUID
- 用于格式检测的嗅探（sniff）函数
- 用于实例化的创建（create）函数

---

### 16.8.28 编解码器能力查询流水线

应用程序通过多层过程查询编解码器能力：

```mermaid
flowchart TD
    App[应用] --> MC[MediaCodecList]
    MC --> XML[media_codecs.xml 和 media_codecs_performance.xml]
    XML --> VC[VideoCapabilities]
    VC --> PP[PerformancePoint: 基于宏块的模型]
    PP --> |插值| Result[支持的分辨率/帧率]
```

能力计算基于性能：`media_codecs_performance.xml` 文件指定了每个编解码器在各种分辨率/帧率组合下的实测吞吐量。`VideoCapabilities` 类在这些数据点之间进行插值，以回答关于任意分辨率/帧率组合的查询。

---

### 16.8.29 HDR 格式支持

媒体管线支持多种 HDR 格式，每种格式都有不同的元数据和传输函数要求：

| HDR 格式 | 传输函数 | 元数据 | 容器支持 |
|---|---|---|---|
| HLG | ARIB STD-B67 | 无需 | MP4, MPEG-TS |
| HDR10 | SMPTE ST 2084 (PQ) | 静态 (SMPTE ST 2086) | MP4, WebM |
| HDR10+ | SMPTE ST 2084 (PQ) | 动态（逐帧） | MP4 |
| Dolby Vision | PQ 或 HLG | 动态 (RPU) | MP4 |

MediaCodec 通过多个指标键跟踪 HDR 信息：

```cpp
"android.media.mediacodec.hdr-config"  // 配置的 HDR 类型
"android.media.mediacodec.hdr-parsed"  // 从码流中解析出的 HDR 类型
```

“config”和“parsed”元数据之间的区别很重要：config 值是应用程序在 `configure()` 期间请求的值，而 parsed 值是编解码器在码流中实际发现的值。不匹配可能表明内容标签不正确。

---

### 16.8.30 PerformancePoint：基于宏块的能力模型

`VideoCapabilities::PerformancePoint` 类实现了基于宏块（macroblock）的性能模型：

```cpp
struct PerformancePoint {
    int width, height, frameRate;
    bool covers(const PerformancePoint &other) const;
    int64_t macroblockRate() const;
};
```

模型工作方式如下：

1. 分辨率用宏块表示（AVC 为 16x16 像素，其他编解码器可配置）
2. 总宏块数 = `ceil(width/16) * ceil(height/16)`
3. 最大宏块率 = `macroblock_count * max_frame_rate`
4. 如果一个 PerformancePoint 的宏块率足够高，则认为它“覆盖”另一个点

这使得系统能够通过检查 `ceil(3840/16) * ceil(2160/16) * 60 = 240 * 135 * 60 = 1,944,000` 宏块/秒是否在编解码器能力范围内，来回答诸如“此编解码器能否解码 4K@60fps？”的问题。

`estimateFrameRatesFor` 方法使用实测数据点来估计未经测试的分辨率的性能：

```cpp
double VideoCapabilities::estimateFrameRatesFor(
        int width, int height) {
    // 基于最近性能点的线性插值
    // 假设编解码器性能与宏块数成线性比例
}
```

这种线性缩放假设编解码器性能与宏块数成线性比例，这对于大多数编解码器实现来说是一个合理的近似。

---

### 16.8.31 MPEG4Writer 内部机制：盒/原子结构

MPEG4Writer 创建了 ISO 14496-12 所需的复杂盒层次结构：

```mermaid
classDiagram
    class MPEG4Writer {
        +addSource(MediaSource*)
        +start(MetaData*)
        +stop()
        +pause()
        // 内部盒
        -writeFtypBox()
        -writeMoovBox()
        -writeMdatBox()
    }
    class Track {
        +writeStblBox()
        // 样本表
        -stsd: 样本描述
        -stts: 时间到样本
        -stsc: 样本到块
        -stsz: 样本大小
        -stco: 块偏移
        -stss: 同步样本
    }
    MPEG4Writer --> Track : 包含
```

`ListTableEntries` 模板类（第 197 行）为样本表提供了高效的存储：

```cpp
template <int N> // N = 1, 2, or 3 (每个条目的值数量)
class ListTableEntries {
    struct element { ... };
    List<element> mElements;    // 块链表
    size_t mElementCapacity;    // 每个元素的条目数
};
```

模板参数（1、2 或 3）表示每个条目的值数量。例如，`mStscTableEntries` 每个条目有 3 个值（first_chunk、samples_per_chunk、sample_description_index），这与 MP4 规范中 `stsc` 盒的定义相匹配。

`ListTableEntries` 的实现使用分块链表来高效处理可能数百万的条目：

```cpp
template <int N>
void ListTableEntries<N>::add(uint32_t *vals) {
    // 如果当前块已满，则分配一个新块
    if (mCurrentElement->numEntries >= mElementCapacity) {
        mElements.push_back(new element());
        mCurrentElement = --mElements.end();
    }
    // 将值复制到当前块
    memcpy(mCurrentElement->entries + 
           mCurrentElement->numEntries * N, vals, N * sizeof(uint32_t));
    mCurrentElement->numEntries++;
}
```

这种设计以块（每个 `mElementCapacity` 个条目）为单位分配内存，避免了为可能包含数百万帧的视频逐样本分配内存所带来的开销。

---
## 16.9 动手试试

### 16.9.1 检查可用编解码器（Codec）

使用 `dumpsys` 列出设备上所有已注册的编解码器：

```bash
# List all codecs with their capabilities
adb shell dumpsys media.player

# This outputs detailed information including:
# - Decoder infos by media types
# - Encoder infos by media types
# - For each codec: aliases, attributes (encoder/vendor/software-only/hw-accelerated),
#   owner, HAL name, rank, supported profiles/levels, color formats
```

dump 输出会按媒体类型（media type）对编解码器进行分类。例如，在
`Media type 'video/avc'` 下，你会看到类似这样的条目：

```
  Decoder "c2.android.avc.decoder" supports
    aliases: []
    attributes: 0x0
      encoder: 0, vendor: 0, software-only: 1, hw-accelerated: 0
    owner: "codec2::software"
    rank: 512
```

rank 值决定了编解码器的优先级：rank 值越低优先级越高。硬件编解码器
的 rank 通常为 0-256，而软件编解码器的 rank 为 512 以上。

### 16.9.2 跟踪视频解码会话

使用 systrace/perfetto 捕获视频解码的 trace：

```bash
# Capture a trace with video tag enabled
adb shell perfetto \
  -c - --txt \
  -o /data/misc/perfetto-traces/media-trace.pb \
<<EOF
buffers: {
    size_kb: 63488
    fill_policy: DISCARD
}
buffers: {
    size_kb: 2048
    fill_policy: DISCARD
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            atrace_categories: "video"
            atrace_categories: "view"
        }
    }
}
duration_ms: 10000
EOF
```

在 trace 中，寻找以下内容：

- `MediaCodec::Init#native` —— 编解码器分配
- `MediaCodec::configure#native` —— 编解码器配置
- `MediaCodec::start#native` —— 编解码器启动
- `CCodec` / `ACodec` 跨度（spans），显示 HAL 交互
- 缓冲区队列（Buffer queue）事件，显示帧流向 SurfaceFlinger

### 16.9.3 监控编解码器资源使用情况

可以查询 ResourceManagerService 以获取当前资源使用情况：

```bash
# Show current codec resource allocation
adb shell dumpsys media.resource_manager
```

这会显示：

- 按进程分组的所有活跃编解码器实例
- 资源类型（secure/non-secure、HW/SW、video/audio）
- 进程优先级（OOM 调整分数）
- 是否有任何客户端被标记为待移除

### 16.9.4 检查相机服务状态

```bash
# Full camera service dump
adb shell dumpsys media.camera

# This provides:
# - Number of cameras
# - Camera characteristics for each camera
# - Active client connections
# - Recent error events
# - Flash unit status
# - Sensor privacy state
```

### 16.9.5 检查媒体提取器插件

```bash
# List loaded extractor plugins
adb shell dumpsys media.extractor

# This shows all loaded extractor shared libraries,
# their supported formats, and version information.
```

### 16.9.6 从代码查询 VideoCapabilities

以下代码片段演示了如何查询视频功能：

```java
// Java API to query codec capabilities
MediaCodecList codecList = new MediaCodecList(MediaCodecList.ALL_CODECS);
for (MediaCodecInfo info : codecList.getCodecInfos()) {
    if (!info.isEncoder()) {
        for (String type : info.getSupportedTypes()) {
            if (type.startsWith("video/")) {
                MediaCodecInfo.CodecCapabilities caps =
                    info.getCapabilitiesForType(type);
                MediaCodecInfo.VideoCapabilities vcaps =
                    caps.getVideoCapabilities();

                // Query supported resolution range
                Range<Integer> widths = vcaps.getSupportedWidths();
                Range<Integer> heights = vcaps.getSupportedHeights();

                // Query max supported frame rate for 1080p
                Range<Double> fps1080p =
                    vcaps.getSupportedFrameRatesFor(1920, 1080);

                // Check if 4K@60fps is supported
                boolean supports4K60 =
                    vcaps.areSizeAndRateSupported(3840, 2160, 62.0);

                Log.d("Codec", info.getName() + ": " + type
                    + " widths=" + widths + " heights=" + heights
                    + " 1080p_fps=" + fps1080p
                    + " 4K60=" + supports4K60);
            }
        }
    }
}
```

### 16.9.7 构建并运行 Codec2 测试

Codec2 框架包含一个命令行编解码器工具：

```bash
# Build the codec2 command-line tool
cd frameworks/av/media/codec2/components/cmds
mm

# The tool is in frameworks/av/media/codec2/components/cmds/codec2.cpp
# It can be used to test codec functionality directly from the command line
```

### 16.9.8 检查编解码器 HAL 服务

```bash
# List running Codec2 HAL services
adb shell lshal | grep c2

# Typical output:
# android.hardware.media.c2@1.0::IComponentStore/software
# android.hardware.media.c2@1.0::IComponentStore/default
```

“software”存储提供 Google 的软件编解码器，而“default”通常是
供应商的硬件编解码器存储。

### 16.9.9 触发编解码器回收

要观察资源回收机制，请从不同的应用启动多个视频解码会话，
并观察日志：

```bash
# Filter for resource manager logs
adb logcat -s ResourceManagerService MediaCodec

# When codec resources are exhausted, you'll see:
# ResourceManagerService: reclaimResource(...)
# MediaCodec: reclaim(...) <component_name>
```

### 16.9.10 读取 MediaCodec 指标报告

播放视频后，提取编解码器指标：

```bash
# Dump MediaMetrics
adb shell dumpsys media.metrics

# Look for entries with key "codec", which contain:
# - android.media.mediacodec.codec: <codec name>
# - android.media.mediacodec.mime: <mime type>
# - android.media.mediacodec.width/height: <dimensions>
# - android.media.mediacodec.latency.avg: <avg latency in us>
# - android.media.mediacodec.frames-rendered: <count>
# - android.media.mediacodec.freeze-count: <freeze events>
# - android.media.mediacodec.judder-count: <judder events>
```

### 16.9.11 调试技巧：常见问题与解决方案

### 问题：编解码器分配失败

**现象**：`MediaCodec.configure()` 返回 `-12` (`NO_MEMORY`)。

**诊断**：
```bash
adb shell dumpsys media.resource_manager
# Check how many codecs are in use
# Look for processes with lower priority that could be reclaimed
```

**根本原因**：所有硬件编解码器实例都在使用中。ResourceManager 找不到
可以回收的低优先级会话。

**解决方案**：释放未使用的编解码器实例，或回退使用软件编解码器。

### 问题：视频播放显示绿帧

**现象**：视频的前几帧显示为纯绿色或损坏。

**诊断**：解码器尚未接收到 SPS/PPS（对于 H.264）或 VPS/SPS/PPS
（对于 HEVC）。检查编解码器特定数据是否在视频数据之前通过 `BUFFER_FLAG_CODEC_CONFIG` 入队。

### 问题：音视频同步漂移

**现象**：播放过程中音频和视频逐渐不同步。

**诊断**：
```bash
adb logcat -s NuPlayerRenderer
# Look for "too late" or "dropped" frame messages
# Check audio clock vs video presentation timestamps
```

**根本原因**：视频解码器无法实时跟上，导致帧被丢弃。在用软件解码高分辨率内容时可能发生。

### 问题：相机预览冻结

**现象**：相机预览停止更新，但应用未报告错误。

**诊断**：
```bash
adb shell dumpsys media.camera
# Check active client connections
# Look for error events
# Check "in-flight request" count
```

**根本原因**：相机 HAL 可能由于内部错误停止生成帧。使用 `adb logcat -s CameraHal` 检查 HAL 崩溃日志。

### 问题：Media Extractor 返回 ERROR_UNSUPPORTED

**现象**：无法播放特定的媒体文件。

**诊断**：
```bash
adb shell dumpsys media.extractor
# Check which extractors are loaded
# Try: adb shell am start -a android.intent.action.VIEW -d file:///path/to/file.mp4
```

**根本原因**：没有提取器插件能够识别该文件格式。该文件可能已损坏，
使用了不支持的容器格式，或者在支持的容器中包含了不支持的编解码器。

### 16.9.12 使用 Perfetto 进行性能分析

要进行详细的媒体性能分析，使用以下配置的 Perfetto：

```protobuf
# media_trace_config.pbtx
buffers: {
    size_kb: 131072
    fill_policy: RING_BUFFER
}
data_sources: {
    config {
        name: "linux.ftrace"
        ftrace_config {
            ftrace_events: "sched/sched_switch"
            ftrace_events: "power/cpu_frequency"
            ftrace_events: "power/gpu_frequency"
            atrace_categories: "video"
            atrace_categories: "audio"
            atrace_categories: "camera"
            atrace_categories: "hal"
            atrace_categories: "view"
            atrace_categories: "gfx"
            atrace_apps: "*"
        }
    }
}
data_sources: {
    config {
        name: "android.surfaceflinger.frametimeline"
    }
}
duration_ms: 30000
```

在生成的 trace 中，要寻找的关键跨度如下：

| 跨度（Span） | 组件（Component） | 指示 |
|---|---|---|
| `MediaCodec::configure#native` | MediaCodec | 配置时间 |
| `MediaCodec::start#native` | MediaCodec | 启动延迟 |
| `MediaCodec::queueInputBuffer#native` | MediaCodec | 输入队列时间 |
| `MediaCodec::dequeueOutputBuffer#native` | MediaCodec | 输出出队时间 |
| `CCodec::onWorkDone` | CCodec | HAL 处理完成 |
| `queueBuffer` | SurfaceFlinger | 帧提交到合成器 |
| `onMessageReceived` | NuPlayer | 播放器消息处理 |

### 16.9.13 理解冻结与抖动指标

MediaCodec 跟踪两种播放质量问题：

**冻结（Freeze）**：一段时间内没有新帧被渲染。冻结表现为播放中的明显暂停。

```
freeze-count        - Total number of freeze events
freeze-score        - Severity score (duration-weighted)
freeze-rate         - Fraction of playback time spent frozen
freeze-duration-ms-avg  - Average freeze duration
freeze-duration-ms-max  - Longest freeze
```

**抖动（Judder）**：即使没有丢帧，帧间隔不均匀也会导致可见的卡顿。

```
judder-count        - Total number of judder events
judder-score        - Severity score
judder-rate         - Fraction of playback with judder
judder-score-avg    - Average judder severity
judder-score-max    - Worst judder event
```

冻结通常由解码器停滞（硬件速度慢、资源竞争）引起，而抖动通常由帧率不匹配引起
（例如，在 60Hz 显示器上显示 24fps 内容会产生 3:2 pulldown 模式，导致帧间隔不均匀）。

### 16.9.14 编解码器 ID 生成与跟踪

每个 MediaCodec 实例都会获得一个全局唯一的 64 位 ID：

```cpp
// frameworks/av/media/libstagefright/MediaCodec.cpp, line 1521
static uint64_t GenerateCodecId() {
    static std::atomic_uint64_t sId = [] {
        std::random_device rd;
        std::mt19937 gen(rd());
        std::uniform_int_distribution<uint32_t> distrib(0, UINT32_MAX);
        uint32_t randomID = distrib(gen);
        uint64_t id = randomID;
        return id << 32;
    }();
    return sId++;
}
```

该 ID 由一个随机的 32 位前缀（每个进程唯一）和一个原子的
32 位序列号（进程内每个编解码器实例唯一）组成。这使得
日志、指标和资源管理器条目的跨系统关联成为可能。

---

### 关键源文件参考

| 文件 | 路径 | 行数 |
|---|---|---|
| MediaCodec.cpp | `frameworks/av/media/libstagefright/MediaCodec.cpp` | 8,234 |
| ACodec.cpp | `frameworks/av/media/libstagefright/ACodec.cpp` | 9,459 |
| MPEG4Writer.cpp | `frameworks/av/media/libstagefright/MPEG4Writer.cpp` | 6,070 |
| CCodec.cpp | `frameworks/av/media/codec2/sfplugin/CCodec.cpp` | 3,849 |
| CCodecBufferChannel.cpp | `frameworks/av/media/codec2/sfplugin/CCodecBufferChannel.cpp` | 3,428 |
| MediaPlayerService.cpp | `frameworks/av/media/libmediaplayerservice/MediaPlayerService.cpp` | 3,111 |
| StagefrightRecorder.cpp | `frameworks/av/media/libmediaplayerservice/StagefrightRecorder.cpp` | 2,759 |
| NuPlayer.cpp | `frameworks/av/media/libmediaplayerservice/nuplayer/NuPlayer.cpp` | 3,265 |
| NuPlayerRenderer.cpp | `frameworks/av/media/libmediaplayerservice/nuplayer/NuPlayerRenderer.cpp` | 2,239 |
| CameraService.cpp | `frameworks/av/services/camera/libcameraservice/CameraService.cpp` | 7,019 |
| NuMediaExtractor.cpp | `frameworks/av/media/libstagefright/NuMediaExtractor.cpp` | 896 |
| MediaExtractorFactory.cpp | `frameworks/av/media/libstagefright/MediaExtractorFactory.cpp` | 395 |
| VideoCapabilities.cpp | `frameworks/av/media/libmedia/VideoCapabilities.cpp` | 1,966 |
| MediaProfiles.cpp | `frameworks/av/media/libmedia/MediaProfiles.cpp` | 1,512 |

---
## 概要

Android 的媒体与视频管道（media and video pipeline）采用分层架构，横跨五个主要子系统，核心 C++ 代码总计约 50,000 行：

1. **MediaCodec**（8,234 行）提供了核心状态机和 API 接口层，具备复杂的资源管理、指标采集和重试逻辑。

2. **ACodec**（9,459 行）桥接至传统 OMX 编解码器，而 **CCodec**（3,849 行）桥接至现代化的 Codec2 框架，该框架拥有类型化参数系统、基于工作的处理模型，并支持超过 23 个软件编解码器族。

3. **MediaPlayerService**（3,111 行）与 **NuPlayer**（3,265+ 行）协同编排从提取（extraction）到解码，再到音画同步渲染的完整播放管线。

4. **CameraService**（7,019 行）管理摄像头硬件访问，具备完善的安全模型、多摄像头支持，并同时提供 API1（传统）与 API2（现代化）两种客户端通路。

5. **Media Extractors** 提供容器解析能力并实现安全隔离（运行在独立进程中），而 **VideoCapabilities**（1,966 行）与 **MediaProfiles**（1,512 行）则负责描述硬件的具体能力。

从 OMX 到 Codec2 的演进是过去十年间 Android 媒体领域最重大的架构变迁，带来了类型安全、更优的缓冲区管理以及更强的厂商扩展性。与此同时，媒体管线持续增长，不断加入新的编解码支持（AV1、IAMF、APV）、HDR 格式（HDR10+、Dolby Vision）以及专业影像特性。