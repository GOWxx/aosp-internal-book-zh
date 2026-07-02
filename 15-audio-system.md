# 第15章：音频系统（Audio System）

Android 音频栈是 AOSP 中性能最关键的子系统之一。它必须将音频样本从 Java 应用一路传递到硬件数模转换器（DAC），并保证确定性的延迟，同时还要支持效果处理、策略驱动的路由、带头部追踪的空间音频，以及用于专业级录音的低延迟内存映射（MMAP）路径。本章将从 Java 层的 `AudioTrack` API 开始，一直追踪到音频硬件抽象层（Audio HAL）的芯片接口，全程基于 AOSP 源代码树中的实际源文件来讲解。

核心音频服务位于 `frameworks/av/` 下，仅音频混合器（AudioFlinger）就有大约五万行 C++ 代码，另外还有跨越音频策略（Audio Policy）引擎、AAudio/Oboe 服务、音效库和头部追踪流水线的约三万行代码。我们将阅读关键数据结构，逐行跟踪混音线程循环，并解释每一项优化——从以 SCHED_FIFO 优先级 3 运行的快速混音器（FastMixer），到完全绕过 AudioFlinger 的 MMAP 零拷贝路径。
## 15.1 音频架构概览

### 15.1.1 概况

Android 音频系统是一个分层流水线。音频数据从应用代码流出，经过多个进程边界，最终到达硬件：

```
Application (Java / NDK)
       |
       v
AudioTrack / AAudio  (client library, in app process)
       |  Binder IPC
       v
AudioFlinger         (audioserver process -- mixing, effects)
       |  HAL interface
       v
Audio HAL            (vendor process or same process via HIDL/AIDL)
       |
       v
Hardware (codec / DSP / DAC)
```

音频策略服务（AudioPolicyService）与音频混音器（AudioFlinger）一同运行在 `audioserver` 进程中。它不接触音频数据；而是负责做出路由决策——使用哪个输出设备、应用哪些效果以及如何处理音量。

### 15.1.2 进程与服务

`audioserver` 进程承载着三个主要服务：

| 服务 | Binder 接口 | 源代码 |
|---------|-----------------|--------|
| AudioFlinger | `IAudioFlinger` | `frameworks/av/services/audioflinger/AudioFlinger.cpp` (5,288 lines) |
| AudioPolicyService | `IAudioPolicyService` | `frameworks/av/services/audiopolicy/service/AudioPolicyService.cpp` (2,759 lines) |
| AAudio 服务（AAudioService） | `IAAudioService` | `frameworks/av/services/oboeservice/AAudioService.cpp` (527 lines) |

AudioFlinger 最先注册：

```cpp
// AudioFlinger.cpp, line 303-308
void AudioFlinger::instantiate() {
    sp<IServiceManager> sm(defaultServiceManager());
    sm->addService(String16(IAudioFlinger::DEFAULT_SERVICE_NAME),
                   new AudioFlingerServerAdapter(new AudioFlinger()), false,
                   IServiceManager::DUMP_FLAG_PRIORITY_DEFAULT);
}
```

### 15.1.3 信号流图

```mermaid
graph TB
    subgraph "Application Process"
        AT[AudioTrack Java]
        AAudio[AAudio C API]
        AT --> JNI[JNI android_media_AudioTrack]
        JNI --> ATC["AudioTrack.cpp<br/>libaudioclient"]
        AAudio --> ASB["AudioStreamBuilder.cpp<br/>libaaudio"]
    end

    subgraph "audioserver Process"
        subgraph "AudioFlinger"
            AF["AudioFlinger.cpp"]
            MT["MixerThread<br/>Threads.cpp"]
            FM["FastMixer<br/>FastMixer.cpp"]
            DT[DirectThread]
            OT[OffloadThread]
            RT[RecordThread]
            MMAP[MmapThread]
            EFX["Effects.cpp"]
            PP["PatchPanel.cpp"]
        end

        subgraph "AudioPolicyService"
            APS["AudioPolicyService.cpp"]
            APM[AudioPolicyManager]
            ENG["Engine<br/>default / configurable"]
            SPAT["Spatializer.cpp"]
        end

        subgraph "AAudioService"
            AAS["AAudioService.cpp"]
            EPM[AAudioEndpointManager]
            EPMMAP[AAudioServiceEndpointMMAP]
            EPSHARED[AAudioServiceEndpointShared]
        end
    end

    subgraph "HAL Process"
        HAL["Audio HAL<br/>AIDL IModule"]
        HW[Hardware Codec/DSP]
    end

    ATC -->|Binder| AF
    ASB -->|Binder| AAS
    AF --> MT
    AF --> DT
    AF --> OT
    AF --> RT
    AF --> MMAP
    MT --> FM
    MT --> EFX
    AF --> PP
    APS --> APM
    APM --> ENG
    APS --> SPAT
    AAS --> EPM
    EPM --> EPMMAP
    EPM --> EPSHARED
    EPMMAP -->|MMAP| HAL
    MT -->|write| HAL
    DT -->|write| HAL
    HAL --> HW
```

### 15.1.4 数据通路与控制通路

音频系统中有两条截然不同的通路：

**数据通路** -- 实际的 PCM 采样。在正常的混频通路中，数据流如下：

1. 应用程序写入共享内存环形缓冲区（称为“cblk”）。
2. AudioFlinger 的混频线程（MixerThread）从所有活动轨道读取数据并进行混频。
3. 混频结果写入硬件抽象层（HAL）输出流。

**控制通路** -- 路由决策、音量变化、设备连接：

1. 应用程序调用 `AudioManager`（Java）。
2. `AudioPolicyService` 经由 Binder 收到请求。
3. 音频策略管理器（`AudioPolicyManager`）做出路由决策。
4. 通知 AudioFlinger 创建/修改线程和补丁（patch）。

### 15.1.5 共享内存架构

客户端与服务器之间的所有音频数据传输都使用共享内存，而非 Binder 事务。关键结构体是 `audio_track_cblk_t`，其定义见：

```
frameworks/av/include/private/media/AudioTrackShared.h
```

该控制块包含：

- 读指针（服务器端）和写指针（客户端）
- 用于欠载/过载检测的标志
- 音量和静音状态
- 基于 futex 的信号机制，用于低延迟唤醒

实际的音频缓冲区位于另一块独立的共享内存区域，同时映射到客户端和服务器的地址空间中。这就消除了进程间传输的所有数据拷贝。

### 15.1.6 audioserver 进程

`audioserver` 二进制文件是一个本地守护进程，承载着所有音频服务。它在引导过程的早期由 init 启动：

```
# From audioserver.rc (simplified)
service audioserver /system/bin/audioserver
    class core
    user audioserver
    group audio camera drmrpc media mediadrm net_bt net_bt_admin
    capabilities BLOCK_SUSPEND SYS_NICE
    ioprio rt 4
    task_profiles ProcessCapacityHigh HighPerformance
    onrestart restart vendor.audio-hal
```

audioserver 进程的关键特性：

- 以用户 `audioserver` 的身份运行，拥有 `audio` 组权限。
- 拥有 `BLOCK_SUSPEND` 能力（capability），可在播放期间保持设备唤醒。
- 拥有 `SYS_NICE` 能力，用于设置实时线程优先级。
- 使用 `ioprio rt 4` 获得实时 I/O 优先级。
- 使用 `ProcessCapacityHigh` 和 `HighPerformance` 任务配置文件，以优化 CPU 调度。
- 重启 audioserver 也会重新启动供应商音频 HAL。

进程结构：

```mermaid
graph TB
    subgraph "audioserver process"
        MAIN["main thread<br/>Binder threadpool"]
        AF_BT["AudioFlinger<br/>Binder threads"]
        APS_BT["AudioPolicyService<br/>Binder threads"]

        subgraph "AudioFlinger Threads"
            M1["MixerThread #1<br/>primary output"]
            M2["MixerThread #2<br/>deep buffer"]
            D1["DirectThread<br/>if active"]
            O1["OffloadThread<br/>if active"]
            R1["RecordThread #1<br/>primary input"]
            FM1["FastMixer #1<br/>SCHED_FIFO 3"]
            FC1["FastCapture #1<br/>SCHED_FIFO 3"]
            MMAP1["MmapThread<br/>if active"]
            SPAT["SpatializerThread<br/>if supported"]
        end

        subgraph "AudioPolicy Threads"
            ACT["AudioCommandThread<br/>'ApmAudio'"]
            OCT["AudioCommandThread<br/>'ApmOutput'"]
        end

        subgraph "AAudioService"
            AAT[AAudio worker threads]
        end

        PCT[PatchCommandThread]
    end

    MAIN --> AF_BT
    MAIN --> APS_BT
    AF_BT --> M1
    AF_BT --> M2
    M1 --> FM1
    R1 --> FC1
```

### 15.1.7 线程类型概述

AudioFlinger 根据输出创建不同类型的线程：

| 线程类型 | 类 | 用途 | 源代码位置 |
|------------|-------|---------|----------------|
| 混频（Mixer） | `MixerThread` | 混合多个 PCM 轨道 | `Threads.cpp` ~3700+ 行 |
| 直连（Direct） | `DirectOutputThread` | 单个 PCM 或压缩轨道 | `Threads.cpp` |
| 卸载（Offload） | `OffloadThread` | 硬件压缩播放 | `Threads.cpp` |
| 复制（Duplicating） | `DuplicatingThread` | 镜像到多个输出 | `Threads.cpp` |
| 录制（Record） | `RecordThread` | 从输入采集 | `Threads.cpp` |
| 内存映射（Mmap） | `MmapPlaybackThread` / `MmapCaptureThread` | MMAP 零拷贝 | `Threads.cpp` |
| 空间化（Spatializer） | `SpatializerThread` | 空间音频混合 | `Threads.cpp` |

每个线程关联一个 HAL 输出或输入流，并以高优先级的实时线程运行。

### 15.1.8 音频格式支持

Android 支持广泛的音频格式：

| 类别 | 格式 |
|----------|---------|
| PCM | 16 位、24 位压缩、32 位、8.24 定点、浮点 |
| 有损压缩 | MP3、AAC、AAC-LC、HE-AAC、Vorbis、Opus |
| 无损压缩 | FLAC、ALAC |
| 空间音频 | Dolby Atmos、DTS:X（直通） |
| 语音 | AMR-NB、AMR-WB、EVS |

PCM 格式流经混频器和效果链。压缩格式可以在到达音频轨道（AudioTrack）之前通过软件解码（经由媒体编解码器 MediaCodec），或者直接发送至 HAL 进行硬件解码（卸载通路）。
## 15.2 AudioFlinger

AudioFlinger 是 Android 音频的中央混音引擎。它是音频栈中最复杂的单一组件，其核心实现分布在六个源文件中，总计超过 27,000 行代码：

| 文件 | 行数 | 用途 |
|------|-------|---------|
| `AudioFlinger.cpp` | 5,288 | 服务入口点，Binder 方法 |
| `Threads.cpp` | 12,053 | 所有线程循环实现 |
| `Tracks.cpp` | 4,057 | 轨道对象（播放、录制、mmap） |
| `Effects.cpp` | 3,898 | 效果链管理 |
| `PatchPanel.cpp` | 1,085 | 音频路由补丁 |
| `fastpath/FastMixer.cpp` | 517 | 低延迟快速混音路径 |

前五个文件位于 `frameworks/av/services/audioflinger/` 目录下。快速路径代码已被拆分到 `fastpath/` 子目录（`FastMixer.cpp`、`FastCapture.cpp`、`FastThread.cpp`、`StateQueue.cpp` 及其转储/状态辅助文件），audioflinger 目录现在还包含了 `afutils/`、`datapath/`、`sounddose/` 和 `timing/` 子目录，分别用于实用工具、HAL 流、声剂量和帧计数器辅助类。线程类本身在 `Threads.h`（2,573 行）中声明，并在 `Threads.cpp` 中实现。

### 15.2.1 AudioFlinger 初始化

`AudioFlinger` 构造函数出奇地简单。繁重的工作在 `onFirstRef()` 中完成：

```cpp
// frameworks/av/services/audioflinger/AudioFlinger.cpp
AudioFlinger::AudioFlinger()
    : BnAudioFlinger(),
      mNextUniqueId(AUDIO_UNIQUE_ID_USE_SESSION),
      ...
{
    // Monotonic session ID generator
    mNextUniqueId = (getpid() & 0xFFFF) << 16;
    mNextUniqueId |= (systemTime() / 1000000LL) & 0xFFFF; // low 16 bits from uptime
}
```

会话（session）ID 生成器使用基于单调时间的偏移量，以避免 audioserver 重启后发生冲突。这一点至关重要，因为客户端在重连时会重用之前分配的会话 ID。

在 `onFirstRef()` 中，基于工厂模式的设备发现开始执行：

```cpp
void AudioFlinger::onFirstRef()
{
    Mutex::Autolock _l(mLock);
    ...
    // Discover devices via factory pattern
    mDevicesFactoryHal = DevicesFactoryHalInterface::create();
    mDevicesFactoryHal->openDevice("primary", &mPrimaryHardwareDev);
    ...
}
```

### 15.2.2 类层次结构

AudioFlinger 通过菱形继承模式实现了多个回调接口：

```cpp
class AudioFlinger :
    public BinderService<AudioFlinger>,
    public BnAudioManager,
    public IBinder::DeathRecipient,
    public AudioFlingerServerAdapter::Delegate
{
    // AudioFlinger.h line 78-81
};
```

```mermaid
classDiagram
    class BinderService~AudioFlinger~
    class BnAudioManager
    class IBinder~DeathRecipient~
    class Delegate
    class AudioFlinger

    BinderService~AudioFlinger~ <|-- AudioFlinger
    BnAudioManager <|-- AudioFlinger
    IBinder~DeathRecipient~ <|-- AudioFlinger
    Delegate <|-- AudioFlinger
    AudioFlinger *-- PatchPanel
    AudioFlinger *-- MelReporter
```

### 15.2.3 Binder 接口

AudioFlinger 公开了一个包含超过 50 个方法的丰富 Binder 接口。完整的方法列表作为一个宏定义在 `AudioFlinger.cpp` 中：

```cpp
// AudioFlinger.cpp line 65-108
#define AUDIOFLINGER_BINDER_METHODS \
    BINDER_METHOD(createTrack)      \
    BINDER_METHOD(openRecord)       \
    BINDER_METHOD(openOutput)       \
    BINDER_METHOD(openDuplicateOutput) \
    BINDER_METHOD(closeOutput)      \
    BINDER_METHOD(createEffect)     \
    BINDER_METHOD(openInput)        \
    BINDER_METHOD(closeInput)       \
    ...
```

每个 Binder 方法都通过 `MethodStatistics` 基础设施进行跟踪，以便进行统计和性能分析。

### 15.2.4 轨道（Track）创建

当应用程序调用 `new AudioTrack()` 时，会触发 Binder 的 `createTrack` 方法。关键参数（来自 `AudioFlinger.h` 第 82-83 行）：

```cpp
struct CreateTrackInput {
    audio_attributes_t attr;          // usage, content type
    audio_config_t config;            // format, sample rate, channel mask
    audio_session_t sessionId;
    audio_output_flags_t flags;
    size_t frameCount;
    ...
};
```

该请求指定了音频属性（用途、内容类型）、格式、采样率、声道掩码、帧数和标志位。AudioFlinger 会：

1. 验证归因源（`AudioFlinger.cpp` 第 126-157 行）。
2. 向 AudioPolicyService 查询正确的输出句柄。
3. 查找或创建合适的播放线程。
4. 为轨道的音频缓冲区分配共享内存。
5. 创建一个 `Track` 对象并将其附加到线程上。

### 15.2.5 硬件模块加载

AudioFlinger 通过工厂模式加载 HAL 模块。众所周知的模块 ID 如下：

```cpp
static const char* const kModuleNames[] = {
    "primary",
    "a2dp",
    "usb",
    "r_submix",
    "remote_submix",
};
```

`findSuitableHwDev_l()` 方法（第 690 行）遍历已加载的 HAL 模块，找到一个支持所请求设备类型的模块。

### 15.2.6 MixerThread 循环

`MixerThread` 是进行音频混音的地方。其在 `Threads.cpp` 中的 `threadLoop()` 方法是 Android 音频的跳动心脏。该循环遵循以下结构：

```mermaid
flowchart TD
    A[threadLoop entry] --> B[checkForNewParameters_l]
    B --> C[prepareTracks_l]
    C --> D[threadLoop_mix]
    D --> E[processEffects_l]
    E --> F[threadLoop_write]
    F --> G{sleepTime?}
    G -->|> 0| H[usleep]
    G -->|== 0| A
    H --> A
```

`Threads.cpp` 中的关键时间常量：

```cpp
static const nsecs_t kMinNormalSinkBufferSizeMs = 20;  // ms
static const nsecs_t kMaxNormalSinkBufferSizeMs = 24;  // ms
```

混音器循环以大约 20 毫秒为周期运行。每个周期：

1. **`prepareTracks_l()`** —— 评估所有轨道，确定哪些是活跃的，为每个活跃轨道设置 AudioMixer（采样率、音量、格式）。
2. **`threadLoop_mix()`** —— 调用 `AudioMixer::process()`，从所有活跃轨道缓冲区读取数据并混入 `mMixerBuffer`。
3. **`processEffects_l()`** —— 在混合后的音频上运行效果链。
4. **`threadLoop_write()`** —— 将最终缓冲区写入 HAL。

### 15.2.7 threadLoop_write() 方法

写入路径有两个分支（来自 `Threads.cpp` 第 3557-3616 行）：

```cpp
if (mType == MIXER) {
    // Write to NBAIO MonoPipe for FastMixer
    ssize_t framesWritten = mNormalSink->write(mMixerBuffer, mNormalFrameCount);
} else if (mType == DIRECT || mType == OFFLOAD) {
    // Write directly to HAL stream
    mOutput->stream->write(mOutput->stream, mMixerBuffer, mNormalFrameCount);
}
```

对于混音器线程，写入操作通过一个 NBAIO（非阻塞音频 I/O）`MonoPipe` 传递给 FastMixer。对于直接（Direct）和卸载（Offload）线程，它将直接写入 HAL 流。

屏幕状态优化值得注意：当屏幕亮起时，管道平均帧设定点会提升到最大值的 7/8，以减少 UI 活动期间发生欠载的可能性。当屏幕关闭时，它会下降到正常帧数的 2 倍以节省电量。

### 15.2.8 待机管理

线程在可配置的延迟（默认 3 秒）后进入待机状态：

```cpp
static const nsecs_t kDefaultStandbyTimeInNsecs = seconds(3);
```

在待机状态下，线程释放 HAL 流并停止其唤醒锁，从而显著节省电量。卸载输出的待机延迟更短：

```cpp
kOffloadThreadStandbyTimeMs = 300;  // ms
```

### 15.2.9 轨道（Tracks）

轨道对象代表线程内的单个音频流。基类 `TrackBase` 定义在 `Tracks.cpp` 中：

```cpp
class TrackBase : public ExtendedAudioBufferProvider {
    audio_track_cblk_t* mCblk;       // 控制块
    void*               mBuffer;     // 音频数据缓冲区
    size_t              mBufferSize; // 缓冲区大小
    ...
};
```

每个轨道都有一个原子生成的唯一 ID：

```cpp
static std::atomic<int32_t> nextTrackId{1};
```

Track 的层次结构如下：

```mermaid
classDiagram
    class TrackBase
    class Track
    class RecordTrack
    class MmapTrack
    class PassthruTrack

    TrackBase <|-- Track
    TrackBase <|-- RecordTrack
    TrackBase <|-- MmapTrack
    Track <|-- PassthruTrack
```

### 15.2.10 FastMixer —— 低延迟路径

FastMixer 是一个独立的高优先级线程，它绕过了常规混音器循环，专门处理对延迟敏感的轨道。它定义在：

```cpp
// fastpath/FastMixer.h
class FastMixer : public FastThread {
    ...
};
```

FastMixer 的设计规则十分严格（来自源文件头注释）：

```
 * Design rules:
 *  - FastMixer must never block on anything except HAL write
 *  - All memory used in the hot loop must be permenently locked into RAM
 *  - No system calls allowed in the hot loop
```

FastMixer 通过以下四种策略之一进行配置：

```cpp
enum FastMixerPolicy {
    FastMixer_Static,   // 热线程，SIGALRM，忙等待
    FastMixer_Dynamic,  // 热线程，信号量，可休眠
    FastMixer_HotIdle,  // 空闲时休眠，但保持缓存热状态
    FastMixer_None,     // 未使用
};
```

默认策略是 `FastMixer_Static`：一旦初始化，FastMixer 就会持续运行。其优先级如下：

```cpp
static const int kFastMixerNice = -16;   // 高优先级
static const int kFastMixerPolicy = SCHED_FIFO;
static const int kFastMixerPriority = 2;
```

快速轨道乘数控制着共享缓冲区的大小：

```cpp
static const int kFastTrackMultiplier = 2;
```

#### FastMixer 线程循环

FastMixer 的 `onWork()` 方法（第 328 行）是其紧凑的内部循环：

```cpp
void FastMixer::onWork() {
    ...
    switch (mCommand) {
    case MIX:
        // 仅混音
        ...
        break;
    case WRITE:
        // 仅写入
        ...
        break;
    case MIX_WRITE:
        // 混音并写入
        ...
        break;
    }
}
```

它处理三个命令：

- `MIX` —— 将轨道混音到混音器缓冲区
- `WRITE` —— 将缓冲区写入输出接收器
- `MIX_WRITE` —— 两者组合操作

当输出配置发生变化时，FastMixer 会进行重新配置：

```cpp
static const nsecs_t kUnderrunThresholdNs = kPeriodNs * 7 / 4; // 1.75x 周期
static const nsecs_t kOverrunThresholdNs  = kPeriodNs / 2;     // 0.5x 周期
```

这些时间阈值定义了 FastMixer 将一个周期视为欠载（1.75 倍周期）或过载（0.5 倍周期）的条件。

#### FastMixer 中的轨道更新

单个轨道在 `updateMixerTrack()` 中进行更新：

```cpp
void FastMixer::updateMixerTrack(Track* track, int trackIndex) {
    // 读取控制块
    // 更新样本率转换器
    // 设置音量
    ...
}
```

音量来自轨道的 `VolumeProvider`：

```cpp
float FastMixer::trackVolume(const Track* track) {
    return track->mVolumeProvider ? track->mVolumeProvider->getVolume() : 1.0f;
}
```

### 15.2.11 PatchPanel —— 音频路由

PatchPanel 管理着音频源和接收器之间的音频路由补丁（Patch）：

```cpp
// PatchPanel.h
class PatchPanel : public RefBase {
    ...
};
```

一个补丁连接音频端口 —— 它可以是设备到设备（硬件补丁）、设备到混音或混音到设备。创建逻辑处理多种场景：

```cpp
status_t PatchPanel::createAudioPatch(const audio_patch* patch, ...) {
    if (sources.size() == 1 && sinks.size() == 1) {
        // 典型的一对一路由
        ...
    } else if (sources.size() == 2) {
        // 跨 HAL 模块路由的特殊情况
        ...
    }
}
```

2 个源的特殊情况处理跨硬件模块路由，即音频必须在两个不同的 HAL 模块之间路由（例如，主设备到 USB）。

```mermaid
flowchart LR
    A[音频源端口] -->|PatchPanel::createAudioPatch| B{源数量？}
    B -->|1 个源, 1 个接收器| C[标准路由]
    B -->|2 个源| D[跨模块路由]
    C --> E[应用增益并创建补丁]
    D --> F[补偿硬件延迟]
    F --> E
```

### 15.2.12 扩展声道和精度

MixerThread 支持立体声以外的扩展声道配置：

```cpp
static const audio_channel_mask_t kExtChannelMasks[] = {
    AUDIO_CHANNEL_OUT_5POINT1,
    AUDIO_CHANNEL_OUT_7POINT1,
    AUDIO_CHANNEL_OUT_22POINT2,
    ...
};
```

以及扩展精度格式：

```cpp
static const audio_format_t kExtendedFormats[] = {
    AUDIO_FORMAT_PCM_FLOAT,
    AUDIO_FORMAT_PCM_16_BIT,
    AUDIO_FORMAT_PCM_24_BIT_PACKED,
    AUDIO_FORMAT_PCM_8_24_BIT,
    AUDIO_FORMAT_PCM_32_BIT,
};
```

有效的 PCM 接收器格式（第 305-317 行）：

```cpp
static const audio_format_t kValidPcmSinkFormats[] = {
    AUDIO_FORMAT_PCM_16_BIT,
    AUDIO_FORMAT_PCM_FLOAT,
};
```

### 15.2.13 createTrack() 深入剖析

完整的 `createTrack()` 实现（`AudioFlinger.cpp` 第 1038 行）展示了完整的轨道创建流程：

```cpp
status_t AudioFlinger::createTrack(const CreateTrackInput& input,
                                   CreateTrackOutput& output,
                                   sp<IAudioTrack>& track) {
    // 1. 验证归因源
    // 2. 分配会话 ID（如果需要）
    // 3. 查询 AudioPolicyService 以获取正确的输出
    // 4. 查找或创建播放线程
    // 5. 注册客户端并处理效果链迁移
    // 6. 构建输出结构体
    ...
}
```

然后，该方法会验证归因源，在需要时分配会话 ID，并向 AudioPolicyService 查询正确的输出：

```cpp
// 验证归因源
AudioPolicyService::ValidateAttributionSource(input.attrSource, ...);

// 如果需要，分配会话 ID
if (input.sessionId == AUDIO_SESSION_ALLOCATE) {
    input.sessionId = AudioSystem::newAudioUniqueId(AUDIO_UNIQUE_ID_USE_SESSION);
}
```

找到输出后，它会验证格式和声道掩码，定位播放线程，注册客户端并处理效果链迁移：

```cpp
audio_io_handle_t output = AudioSystem::getOutputForAttr(&input.attr, ...);
PlaybackThread *thread = checkPlaybackThread_l(output);
...
// 处理效果链迁移
if (input.sessionId != AUDIO_SESSION_NONE) {
    moveEffectChain_l(input.sessionId, thread->id(), thread->id());
}
```

输出结构体捕获了关于线程实际配置的关键信息：

```cpp
struct CreateTrackOutput {
    audio_stream_type_t streamType;
    size_t              frameCount;
    size_t              notificationFrameCount;
    uint32_t            sampleRate;
    audio_format_t      format;
    audio_channel_mask_t channelMask;
    ...
};
```

### 15.2.14 dump() 系统

AudioFlinger 的转储（dump）系统十分全面，支持选择性调试：

```cpp
status_t AudioFlinger::dump(int fd, const Vector<String16>& args) {
    if (args.size() && args[0] == String16("--all")) {
        // 打印所有内容
    } else if (args.size() && args[0] == String16("--tracks")) {
        // 仅打印轨道信息
    }
    ...
}
```

dump 方法遍历所有线程类型：

```cpp
for (size_t i = 0; i < mPlaybackThreads.size(); i++) {
    mPlaybackThreads[i]->dump(fd, args);
}
for (size_t i = 0; i < mRecordThreads.size(); i++) {
    mRecordThreads[i]->dump(fd, args);
}
```

它还会转储电源管理、互斥锁统计信息和内存状态：

```cpp
// 电源管理状态
dumpPowerManagement(fd, args);

// 互斥锁统计信息
dprintf(fd, "Mutex statistics:\n");
mLock.dumpStats(fd);

// 内存使用情况
dprintf(fd, "AudioFlinger memory:\n");
malloc_info(0, fd);
```

### 15.2.15 线程循环中的效果处理

混音器线程循环中的效果处理阶段值得详细关注。混音之后，效果链会被处理：

```cpp
// Threads.cpp: processEffects_l()
if (mType == MIXER && !mEffectChains.empty()) {
    for (auto& chain : mEffectChains) {
        chain->process_l(mMixerBuffer, mNormalFrameCount);
    }
}
```

触觉数据会进行特殊处理：它直接从效果输入缓冲区复制到输出缓冲区（绕过效果处理），因为触觉声道是由 HapticGenerator 效果生成的，不应被链中的后续效果处理。

对于卸载轨道，即使没有音频数据，效果仍然会被处理：

```cpp
if (mType == OFFLOAD) {
    processEffects_l(mMixerBuffer, mMixerStatus == MIXER_DRAIN_ALL);
}
```

效果处理之后，效果缓冲区会经过 PCM 浮点钳位，以确保 HAL 安全：

```cpp
// 钳位到 +/- 2.0f
for (float* ptr = mEffectBuffer; ptr < end; ptr++) {
    *ptr = clamp(*ptr, -2.0f, 2.0f);
}
```

钳位到 ±2.0f 可以保护 HAL，防止其无法处理 NaN 或极大的浮点值。

### 15.2.16 写入时序和抖动跟踪

写入 HAL 之后，线程循环会跟踪时序抖动：

```cpp
nsecs_t now = systemTime();
nsecs_t expected = mLastWriteTime + mPeriodNs;
nsecs_t jitter = now - expected;
mJitterBuffer.add(jitter);
mLastWriteTime = now;
```

这种跟踪对于调试延迟问题至关重要。抖动统计信息和 MonoPipe 深度的信息可在 dumpsys 输出中获取。

### 15.2.17 SpatializerThread

`SpatializerThread` 是一个专门用于空间音频的 `MixerThread`：

```cpp
class SpatializerThread : public MixerThread {
    sp<EffectHandle> mSpatializerEffect; // 空间化器效果
    sp<EffectHandle> mDownmixerEffect;   // 降混器回退
    ...
};
```

它管理用于低延迟头部跟踪的 HAL 延迟模式：

```cpp
status_t SpatializerThread::setHalLatencyMode(uint32_t latencyModeMs) {
    return mOutput->stream->setLatencyMode(mOutput->stream, latencyModeMs);
}
```

它还管理空间化器效果和一个降混器回退方案：

```cpp
void SpatializerThread::checkEffects() {
    if (mSpatializerEffect != 0) {
        // 设置多声道到双耳渲染
        configureBinauralRendering();
    } else {
        // 创建降混器回退，防止多声道音频直接发送到立体声输出
        createDownmixerFallback();
    }
}
```

当空间化器效果处于活跃状态时，它会处理多声道到双耳的渲染。当它不活跃时（例如，效果被移除），会自动创建一个降混器作为回退，以防止多声道音频直接发送到立体声输出。

### 15.2.18 RecordThread

`RecordThread` 处理音频捕获，并使用输入标志创建：

```cpp
class RecordThread : public ThreadBase {
    static const int kRecordThreadSleepUs = 10000; // 10ms
    ...
};
```

`RecordThread` 构造函数设置了 NBAIO 源和只读堆：

```cpp
RecordThread::RecordThread(...)
    : mInputSource(new AudioStreamInSource(mInput->stream)),
      mReadOnlyHeap(new MemoryDealer(0xD000, "RecordThread"))
{
    ...
}
```

只读堆的大小为 0xD000（53,248 字节），用于快速的 AudioRecord 客户端缓冲区。

### 15.2.19 暂停输出

当线程暂停时（例如，在 BT SCO 通话期间），它会模拟向 HAL 写入数据：

```cpp
// 模拟写入，调整位置
mSuspendedFrames += mNormalFrameCount;
```

`mSuspendedFrames` 计数器会调整内核 HAL 位置，即使在暂停期间也能保持准确的时间戳。

### 15.2.20 MelReporter —— 声剂量监测

AudioFlinger 包含一个 MEL（测量暴露声级）报告器，用于听力保护合规。它与 PatchPanel 一起初始化：

```cpp
// AudioFlinger.h
sp<MelReporter> mMedReporter;
```

MelReporter 监测输出电平并计算累积声暴露量，以符合听觉安全法规（IEC 62368-1）。

### 15.2.21 析构函数与资源清理

AudioFlinger 的析构函数会有条不紊地关闭所有线程：

```cpp
AudioFlinger::~AudioFlinger() {
    while (!mPlaybackThreads.isEmpty()) {
        mPlaybackThreads[0]->exit();
        mPlaybackThreads.removeAt(0);
    }
    // 类似地处理录製线程
    ...
}
```

### 15.2.22 MMAP 流支持

AudioFlinger 为 AAudio 低延迟路径打开 MMAP 流：

```cpp
sp<MmapStreamCallback> AudioFlinger::openMmapStream(MmapStreamInterface* stream) {
    return new MmapThread(this, stream);
}
```

MMAP 路径会创建一个 `MmapThread` 而不是常规的 `MixerThread`。该线程直接管理硬件共享内存缓冲区，提供尽可能低的延迟。

---
## 15.3 音频策略服务（Audio Policy Service）

音频策略服务是 Android 音频路由（audio routing）的核心。它决定使用哪个输出设备、如何处理音量以及何时创建或关闭音频流（audio streams）。源代码位于：

```
frameworks/av/services/audiopolicy/service/AudioPolicyService.cpp (2,759 lines)
frameworks/av/services/audiopolicy/AudioPolicyInterface.h (740 lines)
```

### 15.3.1 架构（Architecture）

```mermaid
graph TB
    subgraph "AudioPolicyService"
        APS["AudioPolicyService<br/>BnAudioPolicyService"]
        ACT["AudioCommandThread<br/>'ApmAudio'"]
        OCT["AudioCommandThread<br/>'ApmOutput'"]
        APC[AudioPolicyClient]
        APE[AudioPolicyEffects]
        UID[UidPolicy]
        SPP[SensorPrivacyPolicy]
    end

    subgraph "AudioPolicyManager"
        APM[AudioPolicyManager]
        ENG[Engine]
        CFG[AudioPolicyConfig]
    end

    APS --> ACT
    APS --> OCT
    APS --> APC
    APS --> APE
    APS --> UID
    APS --> SPP
    APM --> ENG
    APM --> CFG
    APS --> APM
    APC -->|callbacks| APS
```

### 15.3.2 初始化（Initialization）

`onFirstRef()`（行 279-336）中的 AudioPolicyService 初始化过程创建命令线程（command threads）、加载策略管理器（policy manager）并初始化空间音频器（spatializer）：

```cpp
// AudioPolicyService.cpp, line 241-254
AudioPolicyService::AudioPolicyService()
    : BnAudioPolicyService(),
      mAudioPolicyManager(NULL),
      mAudioPolicyClient(NULL),
      mPhoneState(AUDIO_MODE_INVALID),
      mCaptureStateNotifier(false),
      mCreateAudioPolicyManager(createAudioPolicyManager),
      mDestroyAudioPolicyManager(destroyAudioPolicyManager),
      mUsecaseValidator(media::createUsecaseValidator()),
      mPermissionController(sp<NativePermissionController>::make())
{
      setMinSchedulerPolicy(SCHED_NORMAL, ANDROID_PRIORITY_AUDIO);
      setInheritRt(true);
}
```

### 15.3.3 策略管理器创建（Policy Manager Creation）

策略管理器动态加载，允许供应商提供自定义实现：

```cpp
// AudioPolicyService.cpp, line 210-238
static AudioPolicyInterface* createAudioPolicyManager(
        AudioPolicyClientInterface *clientInterface)
{
    AudioPolicyManager *apm = nullptr;
    media::AudioPolicyConfig apmConfig;
    if (status_t status = clientInterface->getAudioPolicyConfig(&apmConfig);
            status == OK) {
        auto config = AudioPolicyConfig::loadFromApmAidlConfigWithFallback(
                apmConfig);
        apm = new AudioPolicyManager(config,
                loadApmEngineLibraryAndCreateEngine(
                        config->getEngineLibraryNameSuffix(),
                        apmConfig.engineConfig),
                clientInterface);
    } else {
        auto config =
                AudioPolicyConfig::loadFromApmXmlConfigWithFallback();
        apm = new AudioPolicyManager(config,
                loadApmEngineLibraryAndCreateEngine(
                        config->getEngineLibraryNameSuffix()),
                clientInterface);
    }
    status_t status = apm->initialize();
    if (status != NO_ERROR) {
        delete apm;
        apm = nullptr;
    }
    return apm;
}
```

有两种配置路径：

1. **基于 AIDL 的配置**（来自 HAL，`getAudioPolicyConfig`）
2. **基于 XML 的回退配置**（`audio_policy_configuration.xml`）

自定义策略管理器也可以通过共享库（shared library）加载：

```cpp
// AudioPolicyService.cpp, line 256-277
void AudioPolicyService::loadAudioPolicyManager()
{
    mLibraryHandle = dlopen(kAudioPolicyManagerCustomPath, RTLD_NOW);
    if (mLibraryHandle != nullptr) {
        mCreateAudioPolicyManager =
            reinterpret_cast<CreateAudioPolicyManagerInstance>(
                dlsym(mLibraryHandle, "createAudioPolicyManager"));
        mDestroyAudioPolicyManager =
            reinterpret_cast<DestroyAudioPolicyManagerInstance>(
                dlsym(mLibraryHandle, "destroyAudioPolicyManager"));
```

自定义库路径为：

```cpp
// AudioPolicyService.cpp, line 57
static const char kAudioPolicyManagerCustomPath[] =
        "libaudiopolicymanagercustom.so";
```

### 15.3.4 AudioPolicyInterface

`AudioPolicyInterface`（740 行）定义了 AudioPolicyService 与 AudioPolicyManager 之间的契约（contract）。主要类别：

```cpp
// AudioPolicyInterface.h, line 80-105
class AudioPolicyInterface
{
public:
    typedef enum {
        API_INPUT_INVALID = -1,
        API_INPUT_LEGACY  = 0,
        API_INPUT_MIX_CAPTURE,
        API_INPUT_MIX_EXT_POLICY_REROUTE,
        API_INPUT_MIX_PUBLIC_CAPTURE_PLAYBACK,
        API_INPUT_TELEPHONY_RX,
    } input_type_t;

    typedef enum {
        API_OUTPUT_INVALID = -1,
        API_OUTPUT_LEGACY  = 0,
        API_OUT_MIX_PLAYBACK,
        API_OUTPUT_TELEPHONY_TX,
    } output_type_t;
```

接口方法按组组织：

**配置（Configuration）：**
```cpp
virtual void onNewAudioModulesAvailable() = 0;
virtual status_t setDeviceConnectionState(...) = 0;
virtual void setPhoneState(audio_mode_t state) = 0;
virtual void setForceUse(...) = 0;
```

**路由（Routing）：**
```cpp
virtual status_t getOutputForAttr(
        const audio_attributes_t *attr,
        audio_io_handle_t *output,
        audio_session_t session,
        audio_stream_type_t *stream,
        const AttributionSourceState& attributionSource,
        audio_config_t *config,
        audio_output_flags_t *flags,
        DeviceIdVector *selectedDeviceIds,
        audio_port_handle_t *portId,
        std::vector<audio_io_handle_t> *secondaryOutputs,
        output_type_t *outputType,
        bool *isSpatialized,
        bool *isBitPerfect) = 0;
```

**音量（Volume）：**
```cpp
virtual void initStreamVolume(audio_stream_type_t stream,
                              int indexMin, int indexMax) = 0;
virtual status_t setStreamVolumeIndex(audio_stream_type_t stream,
                                      int index, bool muted,
                                      audio_devices_t device) = 0;
virtual status_t setVolumeIndexForAttributes(
        const audio_attributes_t &attr, int index,
        bool muted, audio_devices_t device) = 0;
```

**补丁和端口（Patches and Ports）：**
```cpp
virtual status_t createAudioPatch(
        const struct audio_patch *patch,
        audio_patch_handle_t *handle, uid_t uid) = 0;
virtual status_t releaseAudioPatch(
        audio_patch_handle_t handle, uid_t uid) = 0;
```

### 15.3.5 音频效果集成（Audio Effects Integration）

AudioPolicyService 在初始化期间加载效果：

```cpp
// AudioPolicyService.cpp, line 302-312
    const sp<EffectsFactoryHalInterface> effectsFactoryHal =
            EffectsFactoryHalInterface::create();
    auto audioPolicyEffects =
            sp<AudioPolicyEffects>::make(effectsFactoryHal);
    auto uidPolicy = sp<UidPolicy>::make(this);
    auto sensorPrivacyPolicy =
            sp<SensorPrivacyPolicy>::make(this);
    {
        audio_utils::lock_guard _l(mMutex);
        mAudioPolicyEffects = audioPolicyEffects;
        mUidPolicy = uidPolicy;
        mSensorPrivacyPolicy = sensorPrivacyPolicy;
    }
    uidPolicy->registerSelf();
    sensorPrivacyPolicy->registerSelf();
```

`UidPolicy` 跟踪应用程序生命周期以实现音频焦点（audio focus）和录音权限。`SensorPrivacyPolicy` 在用户切换传感器隐私开关时强制麦克风隐私。

当音频系统就绪时，会初始化默认设备效果：

```cpp
// AudioPolicyService.cpp, line 342-349
void AudioPolicyService::onAudioSystemReady() {
    sp<AudioPolicyEffects> audioPolicyEffects;
    {
        audio_utils::lock_guard _l(mMutex);
        audioPolicyEffects = mAudioPolicyEffects;
    }
    audioPolicyEffects->initDefaultDeviceEffects();
}
```

### 15.3.6 默认引擎与可配置引擎（Default vs. Configurable Engine）

音频策略引擎有两种实现方式：

```
frameworks/av/services/audiopolicy/enginedefault/   -- hardcoded rules
frameworks/av/services/audiopolicy/engineconfigurable/ -- XML-driven rules
```

**默认引擎**（`enginedefault`）实现固定的路由策略（STRATEGY_MEDIA、STRATEGY_PHONE 等），具有硬编码的设备选择逻辑。

**可配置引擎**（`engineconfigurable`）使用参数框架（Parameter Framework）允许通过 XML 配置文件实现供应商可定制的路由规则。对于复杂的音频拓扑（如汽车、智能显示器等），这是首选方法。

### 15.3.7 Binder 方法（Binder Methods）

AudioPolicyService 公开了 80 多个 Binder 方法：

```cpp
// AudioPolicyService.cpp, line 74-188
#define IAUDIOPOLICYSERVICE_BINDER_METHOD_MACRO_LIST \
BINDER_METHOD_ENTRY(onNewAudioModulesAvailable) \
BINDER_METHOD_ENTRY(setDeviceConnectionState) \
// ...
BINDER_METHOD_ENTRY(getSpatializer) \
BINDER_METHOD_ENTRY(canBeSpatialized) \
BINDER_METHOD_ENTRY(getDirectPlaybackSupport) \
BINDER_METHOD_ENTRY(getDirectProfilesForAttributes) \
BINDER_METHOD_ENTRY(getSupportedMixerAttributes) \
BINDER_METHOD_ENTRY(setPreferredMixerAttributes) \
// ...
```

### 15.3.8 命令线程（Command Thread）

来自 Binder 调用的命令被排队并在专用线程上异步执行：

```cpp
// AudioPolicyService.cpp, line 292-294
mAudioCommandThread = new AudioCommandThread(
        String8("ApmAudio"), this);
mOutputCommandThread = new AudioCommandThread(
        String8("ApmOutput"), this);
```

为了安全配置了超时时间：

```cpp
// AudioPolicyService.cpp, line 61-65
static const nsecs_t kAudioCommandTimeoutNs = seconds(3);
static const nsecs_t kPatchAudioCommandTimeoutNs = seconds(4);
```

补丁（patch）创建的超时时间较长，以适应蓝牙设备协商。

### 15.3.9 音量管理架构（Volume Management Architecture）

音频策略管理器管理复杂的音量层次结构：

```mermaid
graph TB
    subgraph "Volume Sources"
        UV["User Volume<br/>hardware buttons"]
        SV["Stream Volume<br/>per stream type"]
        AV["Attribute Volume<br/>per audio attribute"]
        GV["Group Volume<br/>per volume group"]
    end

    subgraph "Volume Processing"
        VC["Volume Curves<br/>index to dB mapping"]
        AG["Absolute Gain<br/>BT devices"]
        DVG["Device Volume Gain<br/>per device type"]
    end

    subgraph "Application"
        AF_V["AudioFlinger<br/>Track Volume"]
        AF_MV["AudioFlinger<br/>Master Volume"]
    end

    UV --> SV
    SV --> VC
    AV --> VC
    GV --> VC
    VC --> DVG
    DVG --> AF_V
    AF_MV --> AF_V
    AG --> DVG
```

`AudioPolicyInterface` 在多个层级定义了音量控制：

```cpp
// AudioPolicyInterface.h, line 204-296
    virtual void initStreamVolume(audio_stream_type_t stream,
            int indexMin, int indexMax) = 0;
    virtual status_t setStreamVolumeIndex(
            audio_stream_type_t stream,
            int index, bool muted,
            audio_devices_t device) = 0;
    virtual status_t setVolumeIndexForAttributes(
            const audio_attributes_t &attr,
            int index, bool muted,
            audio_devices_t device) = 0;
    virtual status_t setVolumeIndexForGroup(
            volume_group_t groupId, int index,
            bool muted, audio_devices_t device) = 0;
```

音量组（Volume groups）允许应用程序定义超出传统流类型（stream types）的自定义音量旋钮。每个组都有自己的最小/最大范围和音量曲线。这对于需要多个独立音量控制（导航、娱乐、通话、警报）的汽车音频特别有用。

### 15.3.10 音频焦点与并发（Audio Focus and Concurrency）

音频策略服务与 Java `AudioService` 协作以实现音频焦点规则。当多个应用程序同时请求音频时：

| 场景 | 策略决策 |
|----------|----------------|
| 音乐 + 导航 | 降低音乐音量（duck） |
| 音乐 + 电话 | 暂停/降低音乐，路由通话 |
| 游戏 + 通知 | 短暂降低游戏音频 |
| 音乐 + 闹钟 | 两者播放，闹钟获得焦点 |
| 录音 + 通话 | 可能拒绝录音 |

`UidPolicy` 跟踪应用程序的前台/后台状态：

```cpp
// AudioPolicyService.cpp, line 305-306
    auto uidPolicy = sp<UidPolicy>::make(this);
    // ...
    uidPolicy->registerSelf();
```

根据配置的策略，后台应用程序的音频可能会被暂停或音量降低。

### 15.3.11 空间音频器集成（Spatializer Integration）

AudioPolicyService 在初始化期间创建 Spatializer：

```cpp
// AudioPolicyService.cpp, line 317-334
if (mAudioPolicyManager != nullptr) {
    audio_utils::lock_guard _l(mMutex);
    const audio_attributes_t attr =
            attributes_initializer(AUDIO_USAGE_MEDIA);
    AudioDeviceTypeAddrVector devices;
    bool hasSpatializer =
            mAudioPolicyManager->canBeSpatialized(&attr, nullptr, devices);
    if (hasSpatializer) {
        mMutex.unlock();
        mSpatializer = Spatializer::create(this, effectsFactoryHal);
        mMutex.lock();
    }
}
```

请注意谨慎的锁管理：`Spatializer::create()` 会获取自己的锁，因此必须释放 AudioPolicyService 互斥锁（mutex）以避免死锁。

### 15.3.12 后台音频强化（Background Audio Hardening）（Android 17 / API 37）

第 15.3.10 节中的前台/后台策略管理并发音频的混合方式；Android 17 在 Java `AudioService` 中添加了一个独立的门控，可以拒绝后台应用进行音频操作本身。面向 API 37 的应用（`Build.VERSION_CODES.CINNAMON_BUN = 37`）在从后台请求音频焦点和更改音量时会受到限制。其逻辑位于 `HardeningEnforcer`：

```
Source: frameworks/base/services/core/java/com/android/server/audio/HardeningEnforcer.java
        frameworks/base/services/core/java/com/android/server/audio/AudioService.java, line 12795
```

`AudioService.requestAudioFocus()` 会调用 `mHardeningEnforcer.blockFocusMethod()`，如果返回 true，则返回 `AudioManager.AUDIOFOCUS_REQUEST_FAILED`（值为 0），而不是授予焦点。音量入口如 `setStreamVolume()` 通过 `blockVolumeMethod()` 以相同方式路由。

该执行器不直接测试进程状态。它会询问 AppOps 调用者是否可以执行该操作，而后台限制表现为这些 AppOps 对于后台 UID 被拒绝：

- `OP_TAKE_AUDIO_FOCUS` 控制音频焦点请求
- `OP_CONTROL_AUDIO` 是严格（完整）的音频控制门控
- `OP_CONTROL_AUDIO_PARTIAL` 是部分的音量控制门控

如果 AppOps 拒绝了操作，执行器会计算一个执行级别（`DENIED_IF_PARTIAL` 或 `DENIED_IF_FULL`），然后决定是否实际阻止，分层处理若干豁免：

```java
// HardeningEnforcer.blockFocusMethod(), frameworks/.../audio/HardeningEnforcer.java, line 425
boolean isPreCinnamonBun = targetSdk < Build.VERSION_CODES.CINNAMON_BUN;
// ...
} else if (isPreCinnamonBun) {
    yield new int[]{DENIED_IF_PARTIAL,
        AUDIO_HARDENING_REPORTED__EXEMPTION_REASON__HARDENING_EXEMPTION_TARGET_SDK};
```

面向 API 37 以下的应用保持在 `DENIED_IF_PARTIAL`（豁免原因记录为 `HARDENING_EXEMPTION_TARGET_SDK`），因此仅在部分强化下被阻止；面向 API 37 或更高且没有其他豁免的应用则落入 `DENIED_IF_FULL` 并被阻止。其他豁免在 target-SDK 检查之前短路：特权调用者（持有权限如 `MODIFY_AUDIO_SETTINGS_PRIVILEGED`）、由 `SCHEDULE_EXACT_ALARM`/`USE_EXACT_ALARM` 支持的 `USAGE_ALARM` 焦点请求，以及持有 `BLUETOOTH_CONNECT` 的调用者均被允许或保持在部分级别。

两个执行层级由 `com.android.media.audio` 中的标志控制：用于部分层的 `hardeningPartial()` / `hardeningPartialVolume()` 和用于严格层的 `hardeningStrict()`。每次调用的覆盖（`HardeningOverride.ENABLE`/`DISABLE`，以及用于测试的 `AudioManager.HARDENING_THROW`，它将阻止转换为 `IllegalStateException`）可以强制做出不同决定。每个决定都会随其 API 类型、执行级别和豁免原因写入 `AUDIO_HARDENING_REPORTED` 指标原子（metrics atom），以便在启用严格层之前可以衡量推广情况。

### 15.3.13 专用助手音量流（Dedicated Assistant Volume Stream）（Android 17）

Android 17 允许独立于媒体音量控制助手（assistant）的语音音频。这由两部分实现。音频属性 `USAGE_ASSISTANT`（`frameworks/base/media/java/android/media/AudioAttributes.java:216`）已经将播放标记为助手输出；Android 17 新增了专用音频模式 `MODE_ASSISTANT_CONVERSATION`，从 native `AudioSystem` 到公共 `AudioManager` 进行了线程化：

```java
// frameworks/base/media/java/android/media/AudioSystem.java:236
public static final int MODE_ASSISTANT_CONVERSATION  = 7;

// frameworks/base/media/java/android/media/AudioManager.java:3869
public static final int MODE_ASSISTANT_CONVERSATION =
        AudioSystem.MODE_ASSISTANT_CONVERSATION;
```

当助手应用进入此模式时，策略引擎会为其输出提供自己的音量曲线，因此用户——或连接的蓝牙耳机的音量键——可以在保持媒体安静的同时提高助手音量，或者在不让助手静音的情况下使媒体静音。这是对第 15.3.12 节后台音频强化的音量侧补充：强化管理应用*是否*可以播放，而助手模式管理播放被允许后适用*哪个音量曲线*。

Android 17 在音频捕获方面新增了 `android.permission.BYPASS_CONCURRENT_RECORD_AUDIO_RESTRICTION` 权限（`frameworks/base/core/res/AndroidManifest.xml:7511`），允许特权助手或无障碍（accessibility）组件在电话通话或其他独占麦克风的敏感捕获会话期间并发捕获音频。

---
## 15.4 AAudio

AAudio 是 Android 的现代原生音频 API，于 Android 8.0（Oreo）引入。
它为高性能音频提供直接的 C API，具有两种数据路径（data path）模式：
MMAP（零拷贝）和 Legacy（通过 AudioTrack/AudioRecord 回退）。

源代码位于：
```
frameworks/av/media/libaaudio/ (215 files)
```

组织为子目录：

| 目录 | 用途 |
|-----------|---------|
| `src/core/` | `AudioStream.cpp`、`AudioStreamBuilder.cpp` |
| `src/client/` | 客户端流实现 |
| `src/fifo/` | 无锁 FIFO 缓冲区 |
| `src/flowgraph/` | 音频格式转换图 |
| `src/binding/` | Binder 消息类型 |
| `src/legacy/` | 旧版回退路径 |
| `src/utility/` | 工具类 |

### 15.4.1 AudioStream 基类

所有 AAudio 流均派生自 `AudioStream`（880 行）：

```cpp
// AudioStream.cpp, line 54-59
AudioStream::AudioStream()
        : mPlayerBase(new MyPlayerBase())
        , mStreamId(AAudio_getNextStreamId())
{
    setPeriodNanoseconds(0);
}
```

Stream ID 从 1 开始顺序递：

```cpp
// AudioStream.cpp, line 49-52
static aaudio_stream_id_t AAudio_getNextStreamId() {
    static std::atomic <aaudio_stream_id_t> nextStreamId{1};
    return nextStreamId++;
}
```

`open()` 方法从打开请求中复制参数。注意，客户端构建器（`AudioStreamBuilder`）和服务端都通过一个 `AAudioStreamOpenRequest` 汇聚，因此 `AudioStream::open()` 直接接收该请求类型，而不是构建器——AAudioService 会在不调用 `build()` 的情况下调用 `open()`：

```cpp
// AudioStream.cpp, line 81-130
aaudio_result_t AudioStream::open(const AAudioStreamOpenRequest& openRequest)
{
    aaudio_result_t result = openRequest.validate();
    if (result != AAUDIO_OK) {
        return result;
    }

    mSamplesPerFrame = openRequest.getSamplesPerFrame();
    mChannelMask = openRequest.getChannelMask();
    mSampleRate = openRequest.getSampleRate();
    mDeviceIds = openRequest.getDeviceIds();
    mFormat = openRequest.getFormat();
    mSharingMode = openRequest.getSharingMode();
    mSharingModeMatchRequired = openRequest.isSharingModeMatchRequired();
    mPerformanceMode = openRequest.getPerformanceMode();

    mUsage = openRequest.getUsage();
    if (mUsage == AAUDIO_UNSPECIFIED) {
        mUsage = AAUDIO_USAGE_MEDIA;
    }
    mContentType = openRequest.getContentType();
    if (mContentType == AAUDIO_UNSPECIFIED) {
        mContentType = AAUDIO_CONTENT_TYPE_MUSIC;
    }
    // ... tags, spatialization, input preset, capture policy ...

    // callbacks
    mFramesPerDataCallback = openRequest.getFramesPerDataCallback();
    mDataCallbackProc = openRequest.getDataCallbackProc();
    // ...
}
```

### 15.4.2 Stream 架构

```mermaid
graph TB
    subgraph "Application"
        APP[AAudio C API]
    end

    subgraph "libaaudio"
        ASB[AudioStreamBuilder]
        ASI["AudioStreamInternal<br/>MMAP client"]
        ASL["AudioStreamLegacy<br/>fallback"]
        FIFO["FifoBuffer<br/>lock-free ring"]
        FG["FlowGraph<br/>format conversion"]
    end

    subgraph "AAudioService (audioserver)"
        AAS[AAudioService]
        SSMMAP[AAudioServiceStreamMMAP]
        SSShared[AAudioServiceStreamShared]
        EPMMAP[AAudioServiceEndpointMMAP]
        EPShared[AAudioServiceEndpointShared]
    end

    subgraph "AudioFlinger"
        AF[AudioFlinger]
        MMAPT[MmapThread]
    end

    APP --> ASB
    ASB -->|MMAP mode| ASI
    ASB -->|Legacy mode| ASL
    ASI -->|Binder| AAS
    ASL -->|AudioTrack| AF
    AAS --> SSMMAP
    AAS --> SSShared
    SSMMAP --> EPMMAP
    SSShared --> EPShared
    EPShared --> AF
    EPMMAP -->|"MmapStreamInterface / IMmapStream"| MMAPT
    MMAPT -->|HAL| HAL[Audio HAL]
    ASI <-->|shared memory| FIFO
    FG --> FIFO
```

### 15.4.3 MMAP 模式

MMAP 模式是低延迟路径。它将 HAL 的硬件缓冲区直接映射到客户端进程地址空间，消除了所有中间拷贝。
数据路径完全绕过了 AudioFlinger 的混音器。

主要特征：

- 延迟可低至 1-2ms
- 需要 HAL 支持（`AUDIO_OUTPUT_FLAG_MMAP_NOIRQ`）
- 在客户端和 HAL 之间使用共享内存（shared memory）
- 无软件混音——独占硬件访问

MMAP 路径流经：

1. `AudioStreamInternal`（客户端）
2. `AAudioService.openStream()`（Binder）
3. `AAudioServiceStreamMMAP`（服务端）
4. `AAudioServiceEndpointMMAP`（HAL 接口）
5. `MmapStreamInterface`（AudioFlinger）——在 Android 17 中，这是一个在稳定 AIDL 的 `IMmapStream` Binder 接口之上的轻量 C++ 适配器（第 15.11 节）

### 15.4.4 Legacy 回退

当 MMAP 不可用时（较旧的硬件、不支持共享模式），AAudio 会回到旧版路径：

1. `AudioStreamLegacy` 包装一个 `AudioTrack` 或 `AudioRecord`。
2. 数据通过正常的 AudioFlinger 混音器路径流动。
3. 延迟更高（通常为 20-40ms）。

回退对应用透明——无论底层路径如何，都使用相同的 AAudio API。

### 15.4.5 FIFO 缓冲区

无锁 FIFO 对 AAudio 的低延迟运作至关重要：

```cpp
// FifoBuffer.cpp, line 42-54
FifoBuffer::FifoBuffer(int32_t bytesPerFrame)
        : mBytesPerFrame(bytesPerFrame) {}

FifoBufferAllocated::FifoBufferAllocated(
        int32_t bytesPerFrame,
        fifo_frames_t capacityInFrames)
        : FifoBuffer(bytesPerFrame)
{
    mFifo = std::make_unique<FifoController>(
            capacityInFrames, capacityInFrames);
    int32_t bytesPerBuffer = bytesPerFrame * capacityInFrames;
    mInternalStorage = std::make_unique<uint8_t[]>(bytesPerBuffer);
}
```

`FifoControllerIndirect` 变体使用外部提供的读/写索引指针，从而支持共享内存的 MMAP 路径：

```cpp
// FifoBuffer.cpp, line 56-69
FifoBufferIndirect::FifoBufferIndirect(
        int32_t bytesPerFrame,
        fifo_frames_t capacityInFrames,
        fifo_counter_t *readIndexAddress,
        fifo_counter_t *writeIndexAddress,
        void *dataStorageAddress)
        : FifoBuffer(bytesPerFrame)
        , mExternalStorage(static_cast<uint8_t *>(dataStorageAddress))
{
    mFifo = std::make_unique<FifoControllerIndirect>(
            capacityInFrames, capacityInFrames,
            readIndexAddress, writeIndexAddress);
}
```

包装缓冲区的逻辑处理了环形特性：

```cpp
// FifoBuffer.cpp, line 75-84
void FifoBuffer::fillWrappingBuffer(
        WrappingBuffer *wrappingBuffer,
        int32_t framesAvailable,
        int32_t startIndex) {
    wrappingBuffer->data[1] = nullptr;
    wrappingBuffer->numFrames[1] = 0;
    uint8_t *storage = getStorage();
    if (framesAvailable > 0) {
        fifo_frames_t capacity = mFifo->getCapacity();
        uint8_t *source = &storage[convertFramesToBytes(startIndex)];
```

### 15.4.6 FlowGraph —— 格式转换

flowgraph 模块执行采样格式转换和声道混音。它采用基于节点的图架构，并配有专用转换器：

| 节点类 | 用途 |
|-----------|---------|
| `SourceFloat` | 从输入读取浮点采样 |
| `SourceI16` / `SourceI24` / `SourceI32` | 读取整数采样 |
| `SinkFloat` | 将浮点采样写入输出 |
| `SinkI16` / `SinkI24` / `SinkI32` | 写入整数采样 |
| `MonoToMultiConverter` | 单声道上混为多声道 |
| `MultiToMonoConverter` | 下混为单声道 |
| `ChannelCountConverter` | 通用声道数转换 |
| `RampLinear` | 音量渐变 |
| `SampleRateConverter` | 重采样 |
| `ClipToRange` | 削波保护 |
| `Limiter` | 动态限制 |

```mermaid
graph LR
    Source[SourceI16] --> SRC[SampleRateConverter]
    SRC --> CC[ChannelCountConverter]
    CC --> Ramp[RampLinear]
    Ramp --> Limit[Limiter]
    Limit --> Sink[SinkFloat]
```

### 15.4.7 AAudio 流状态

AAudio 流遵循严格的状态机：

```mermaid
stateDiagram-v2
    [*] --> UNINITIALIZED
    UNINITIALIZED --> OPEN : open
    OPEN --> STARTED : requestStart
    STARTED --> PAUSED : requestPause
    PAUSED --> STARTED : requestStart
    PAUSED --> FLUSHING : requestFlush
    FLUSHING --> FLUSHED : flush complete
    FLUSHED --> STARTED : requestStart
    STARTED --> STOPPING : requestStop
    STOPPING --> STOPPED : stop complete
    STOPPED --> STARTED : requestStart
    STOPPED --> CLOSING : close
    PAUSED --> CLOSING : close
    FLUSHED --> CLOSING : close
    OPEN --> CLOSING : close
    CLOSING --> CLOSED : close complete
    CLOSED --> [*]
    STARTED --> DISCONNECTED : device removed
    PAUSED --> DISCONNECTED : device removed
    DISCONNECTED --> CLOSING : close
```

流销毁有一个安全断言：

```cpp
// AudioStream.cpp, line 75-78
LOG_ALWAYS_FATAL_IF(
    !(getState() == AAUDIO_STREAM_STATE_CLOSED
      || getState() == AAUDIO_STREAM_STATE_UNINITIALIZED),
    "~AudioStream() - still in use, state = %s disconnected = %d",
    AudioGlobal_convertStreamStateToText(getState()),
    isDisconnected());
```

### 15.4.8 AudioStreamBuilder 模式

AAudio 使用建造者（builder）模式来创建流。构建器在创建流之前收集所有参数。关键方法：

```c
// Public C API
AAudio_createStreamBuilder(&builder);
AAudioStreamBuilder_setDeviceId(builder, deviceId);
AAudioStreamBuilder_setSampleRate(builder, 48000);
AAudioStreamBuilder_setChannelCount(builder, 2);
AAudioStreamBuilder_setFormat(builder, AAUDIO_FORMAT_PCM_FLOAT);
AAudioStreamBuilder_setBufferCapacityInFrames(builder, 480);
AAudioStreamBuilder_setPerformanceMode(builder,
        AAUDIO_PERFORMANCE_MODE_LOW_LATENCY);
AAudioStreamBuilder_setSharingMode(builder,
        AAUDIO_SHARING_MODE_EXCLUSIVE);
AAudioStreamBuilder_setDataCallback(builder, callback, userData);
AAudioStreamBuilder_setErrorCallback(builder, errorCb, userData);
AAudioStreamBuilder_openStream(builder, &stream);
AAudioStreamBuilder_delete(builder);
```

构建器验证确保在尝试打开流之前所有参数都一致。`open()` 方法从 `AAudioStreamOpenRequest` 复制已验证的参数：

```cpp
// AudioStream.cpp, line 81-130
aaudio_result_t AudioStream::open(const AAudioStreamOpenRequest& openRequest)
{
    aaudio_result_t result = openRequest.validate();
    if (result != AAUDIO_OK) {
        return result;
    }
    // Copy parameters from the Builder because the Builder may
    // be deleted after this call.
    mSamplesPerFrame = openRequest.getSamplesPerFrame();
    mChannelMask = openRequest.getChannelMask();
    mSampleRate = openRequest.getSampleRate();
    mDeviceIds = openRequest.getDeviceIds();
    mFormat = openRequest.getFormat();
    mSharingMode = openRequest.getSharingMode();
    // ...
    mUsage = openRequest.getUsage();
    if (mUsage == AAUDIO_UNSPECIFIED) {
        mUsage = AAUDIO_USAGE_MEDIA;
    }
    mContentType = openRequest.getContentType();
    if (mContentType == AAUDIO_UNSPECIFIED) {
        mContentType = AAUDIO_CONTENT_TYPE_MUSIC;
    }
    // ...
    mSpatializationBehavior =
            openRequest.getSpatializationBehavior();
    if (mSpatializationBehavior == AAUDIO_UNSPECIFIED) {
        mSpatializationBehavior =
                AAUDIO_SPATIALIZATION_BEHAVIOR_AUTO;
    }
    mIsContentSpatialized = openRequest.isContentSpatialized();
    mInputPreset = openRequest.getInputPreset();
    if (mInputPreset == AAUDIO_UNSPECIFIED) {
        mInputPreset = AAUDIO_INPUT_PRESET_VOICE_RECOGNITION;
    }
    // ...
}
```

注意默认值：`AAUDIO_USAGE_MEDIA`、`AAUDIO_CONTENT_TYPE_MUSIC`、`AAUDIO_SPATIALIZATION_BEHAVIOR_AUTO`、`AAUDIO_INPUT_PRESET_VOICE_RECOGNITION`。这些默认值确保即使应用没有明确设置所有参数，也能有合理的行为。

### 15.4.9 AAudio 回调模式

AAudio 支持两种数据传递的回调模式：

**标准回调（Standard callback）** —— 精确以 `framesPerDataCallback` 帧数调用：

```cpp
// AudioStream.cpp, line 126-132
    mFramesPerDataCallback = openRequest.getFramesPerDataCallback();
    mDataCallbackProc = openRequest.getDataCallbackProc();
    mPartialDataCallbackProc = openRequest.getPartialDataCallbackProc();
    if (mPartialDataCallbackProc != nullptr) {
        mDataCallbackWrapper =
                &AudioStream::partialDataCallbackInternal;
    } else if (mDataCallbackProc != nullptr) {
        mDataCallbackWrapper =
                &AudioStream::dataCallbackInternal;
    }
```

**部分回调（Partial callback）** —— 可能以少于请求的帧数调用。此模式适用于音频系统需要以不同于应用预期的方式分割缓冲区边界的场景，从而改善与各种 HAL 实现的兼容性。

### 15.4.10 IsochronousClockModel

`src/client/IsochronousClockModel.cpp` 中的 `IsochronousClockModel` 通过对硬件时钟建模提供精确的时间戳估计：

```
frameworks/av/media/libaaudio/src/client/IsochronousClockModel.cpp
```

它跟踪帧位置与时间之间的关系，并补偿以下因素：

- 应用 CPU 和音频硬件之间的时钟漂移
- 回调交付中的抖动
- 流启动或重新配置时的相位不连续

### 15.4.11 度量和日志

AAudio 在流打开时记录详细的度量：

```cpp
// AudioStream.cpp, line 149-165
void AudioStream::logOpenActual() {
    if (mMetricsId.size() > 0) {
        android::mediametrics::LogItem item(mMetricsId);
        item.set(AMEDIAMETRICS_PROP_EVENT,
                 AMEDIAMETRICS_PROP_EVENT_VALUE_OPEN)
            .set(AMEDIAMETRICS_PROP_PERFORMANCEMODEACTUAL,
                 AudioGlobal_convertPerformanceModeToText(
                         getPerformanceMode()))
            .set(AMEDIAMETRICS_PROP_SHARINGMODEACTUAL,
                 AudioGlobal_convertSharingModeToText(
                         getSharingMode()))
            .set(AMEDIAMETRICS_PROP_BUFFERCAPACITYFRAMES,
                 getBufferCapacity())
            .set(AMEDIAMETRICS_PROP_BURSTFRAMES,
                 getFramesPerBurst())
            // ...
```

---
## 15.5 Oboe 服务（AAudioService）

AAudioService 运行在 `audioserver` 进程中，负责管理服务端 AAudio 流。其定义分布在约 40 个文件中，位于：

```
frameworks/av/services/oboeservice/ (41 files)
```

### 15.5.1 服务架构

```mermaid
graph TB
    subgraph "AAudioService Components"
        AAS["AAudioService<br/>BnAAudioService"]
        CT[AAudioClientTracker]
        ST[AAudioStreamTracker]
        EPM[AAudioEndpointManager]
    end

    subgraph "Stream Types"
        SSMMAP[AAudioServiceStreamMMAP]
        SSShared[AAudioServiceStreamShared]
    end

    subgraph "Endpoints"
        EPMMAP[AAudioServiceEndpointMMAP]
        EPPLAY[AAudioServiceEndpointPlay]
        EPCAP[AAudioServiceEndpointCapture]
    end

    AAS --> CT
    AAS --> ST
    AAS --> EPM
    EPM --> EPMMAP
    EPM --> EPPLAY
    EPM --> EPCAP
    SSMMAP --> EPMMAP
    SSShared --> EPPLAY
    SSShared --> EPCAP
```

### 15.5.2 流打开

`openStream()` 方法（`AAudioService.cpp` 第 101-170 行）同时处理 MMAP 和共享流的创建：

```cpp
// AAudioService.cpp, line 101-145
Status AAudioService::openStream(
        const StreamRequest &_request,
        StreamParameters* _paramsOut,
        int32_t *_aidl_return)
{
    // ...
    const aaudio_performance_mode_t performanceMode =
            configurationInput.getPerformanceMode();
    if (performanceMode != AAUDIO_PERFORMANCE_MODE_LOW_LATENCY &&
        performanceMode != AAUDIO_PERFORMANCE_MODE_POWER_SAVING_OFFLOADED) {
        ALOGE("%s denied performance mode as %d for mmap path",
              __func__, performanceMode);
        AIDL_RETURN(AAUDIO_ERROR_ILLEGAL_ARGUMENT);
    }
```

MMAP 卸载模式具有更严格的要求：

```cpp
// AAudioService.cpp, line 147-151
if (performanceMode ==
        AAUDIO_PERFORMANCE_MODE_POWER_SAVING_OFFLOADED &&
        (sharingMode != AAUDIO_SHARING_MODE_EXCLUSIVE ||
         !sharingModeMatchRequired)) {
    ALOGE("%s mmap offload must be exclusive", __func__);
    AIDL_RETURN(AAUDIO_ERROR_ILLEGAL_ARGUMENT);
}
```

存在每个进程的流限制：

```cpp
// AAudioService.cpp, line 46
#define MAX_STREAMS_PER_PROCESS   8
```

```cpp
// AAudioService.cpp, line 162-168
const int32_t count =
        AAudioClientTracker::getInstance().getStreamCount(pid);
if (count >= MAX_STREAMS_PER_PROCESS) {
    ALOGE("openStream(): exceeded max streams per process %d >= %d",
          count,  MAX_STREAMS_PER_PROCESS);
    AIDL_RETURN(AAUDIO_ERROR_UNAVAILABLE);
}
```

### 15.5.3 MMAP 端点

`AAudioServiceEndpointMMAP` 管理硬件 MMAP 缓冲区：

```cpp
// AAudioServiceEndpointMMAP.cpp, line 42-48
#define AAUDIO_BUFFER_CAPACITY_MIN    (4 * 512)
#define AAUDIO_SAMPLE_RATE_DEFAULT    48000

// Estimated hardware timing offsets
#define OUTPUT_ESTIMATED_HARDWARE_OFFSET_NANOS \
        (3 * AAUDIO_NANOS_PER_MILLISECOND)
#define INPUT_ESTIMATED_HARDWARE_OFFSET_NANOS \
        (-1 * AAUDIO_NANOS_PER_MILLISECOND)
```

该端点会尝试使用请求的格式打开，并按照优先级列表进行回退：

```cpp
// AAudioServiceEndpointMMAP.cpp, line 78-88
const static std::map<audio_format_t, audio_format_t>
        NEXT_FORMAT_TO_TRY = {
    {AUDIO_FORMAT_PCM_FLOAT,         AUDIO_FORMAT_PCM_32_BIT},
    {AUDIO_FORMAT_PCM_32_BIT,        AUDIO_FORMAT_PCM_24_BIT_PACKED},
    {AUDIO_FORMAT_PCM_24_BIT_PACKED, AUDIO_FORMAT_PCM_8_24_BIT},
    {AUDIO_FORMAT_PCM_8_24_BIT,      AUDIO_FORMAT_PCM_16_BIT}
};
```

打开过程最多尝试 10 次，每次使用不同的配置：

```cpp
// AAudioServiceEndpointMMAP.cpp, line 50
#define AAUDIO_MAX_OPEN_ATTEMPTS    10
```

```cpp
// AAudioServiceEndpointMMAP.cpp, line 137
while (numberOfAttempts < maxOpenAttempts) {
    if (configsTried.find(config) != configsTried.end()) {
        break;
    }
    configsTried.insert(config);
    audio_config_base_t previousConfig = config;
    result = openWithConfig(&config);
    if (result != AAUDIO_ERROR_UNAVAILABLE) {
        break;
    }
    // Try other formats
    if ((previousConfig.format == config.format) &&
            (previousConfig.sample_rate == config.sample_rate)) {
        config.format = getNextFormatToTry(config.format);
    }
    numberOfAttempts++;
}
```

### 15.5.4 端点抢占

当第二个独占 MMAP 流被请求时，第一个流的端点会被“抢占”——即从独占模式转换为共享模式。`openStream()` 方法使用 `mOpenLock` 来序列化此过程：

```cpp
// AAudioService.cpp, line 134
std::unique_lock ul(mOpenLock);
```

注释解释了排序要求：
```
// 1) Thread A opens exclusive MMAP endpoint
// 2) Thread B wants exclusive, steals from A under this lock
// 3) Thread B opens shared MMAP endpoint
// 4) Thread A gets lock and also opens shared stream
```

### 15.5.5 MMAP 端点 -- openWithConfig 方法详解

`openWithConfig()` 方法揭示了完整的 MMAP 流打开流程：

```cpp
// AAudioServiceEndpointMMAP.cpp, line 171-249
aaudio_result_t AAudioServiceEndpointMMAP::openWithConfig(
        audio_config_base_t* config) {
    aaudio_result_t result = AAUDIO_OK;
    audio_config_base_t currentConfig = *config;
    android::DeviceIdVector deviceIds;

    const audio_attributes_t attributes =
            getAudioAttributesFrom(this);

    if (mRequestedDeviceId != AAUDIO_UNSPECIFIED) {
        deviceIds.push_back(mRequestedDeviceId);
    }

    const aaudio_direction_t direction = getDirection();

    if (direction == AAUDIO_DIRECTION_OUTPUT) {
        mHardwareTimeOffsetNanos =
                OUTPUT_ESTIMATED_HARDWARE_OFFSET_NANOS;
    } else if (direction == AAUDIO_DIRECTION_INPUT) {
        mHardwareTimeOffsetNanos =
                INPUT_ESTIMATED_HARDWARE_OFFSET_NANOS;
    }
```

硬件时序偏移量( Hardware timing offsets )用于补偿 MMAP 时间戳与实际硬件 DAC/ADC 操作之间的延迟：

- 输出：+3ms（音频到达 DAC 的时间晚于时间戳）
- 输入：-1ms（音频在 ADC 处的时间早于时间戳）

对于卸载 MMAP，还会准备额外的卸载信息：

```cpp
// AAudioServiceEndpointMMAP.cpp, line 207-216
    audio_offload_info_t* info = nullptr;
    audio_offload_info_t offloadInfo = AUDIO_INFO_INITIALIZER;
    if (getPerformanceMode() ==
            AAUDIO_PERFORMANCE_MODE_POWER_SAVING_OFFLOADED) {
        offloadInfo.format = config->format;
        offloadInfo.sample_rate = config->sample_rate;
        offloadInfo.channel_mask = config->channel_mask;
        offloadInfo.stream_type = AUDIO_STREAM_MUSIC;
        offloadInfo.has_video = false;
        info = &offloadInfo;
    }
```

实际的 HAL 打开操作使用 `MmapStreamInterface::openMmapStream()`：

```cpp
// AAudioServiceEndpointMMAP.cpp, line 214-226
    const std::lock_guard<std::mutex> lock(mMmapStreamLock);
    const status_t status = MmapStreamInterface::openMmapStream(
            isOutput,
            attributes,
            config,
            mMmapClient,
            &deviceIds,
            &sessionId,
            this, // callback
            info,
            mMmapStream,
            &mPortHandle);
```

在 Android 17 中，`mMmapStream` 是一个 `sp<MmapStreamInterface>`，它包装了一个稳定的 AIDL `IMmapStream` Binder 代理，而不是指向 AudioFlinger 的原始 C++ 指针（参见 `frameworks/av/services/oboeservice/AAudioServiceEndpointMMAP.h` 第 144 行，该成员声明为 `GUARDED_BY(mMmapStreamLock)`）。后续的每个控制调用——`createTrack()`、`startTrack()`、`stopTrack()`、`releaseTrack()`、`standby()`——都会跨越该 Binder 边界进行转发。第 15.11 节将详细介绍此新接口。

### 15.5.6 共享端点

对于共享模式，由 `AAudioServiceEndpointShared` 的子类管理混音：

- `AAudioServiceEndpointPlay` -- 为播放混音多个客户端流
- `AAudioServiceEndpointCapture` -- 将采集数据分发给多个客户端

`AAudioMixer` 类以浮点精度在采样级别进行混音处理。

### 15.5.7 客户端跟踪

`AAudioClientTracker` 负责监控客户端进程及其流。当某个客户端进程终止时（通过 Binder 死亡通知），其所有流将被自动关闭，从而防止资源泄漏。

### 15.5.8 共享环形缓冲区

`SharedRingBuffer` 在服务与客户端之间提供共享内存传输通道：

```
frameworks/av/services/oboeservice/SharedRingBuffer.cpp
```

它通过共享内存分配来包装 `FifoBuffer`，为 AAudio 的数据传输提供零拷贝路径。

---
## 15.6 音频效果（Audio Effects）

Android 提供了一个全面的音频效果框架，既包含内置效果，也包含供应商提供（vendor-supplied）的效果。相关源码分布在：

```
frameworks/av/media/libeffects/ (314 files)
```

### 15.6.1 效果框架架构（Effects Framework Architecture）

```mermaid
graph TB
    subgraph "AudioFlinger"
        EC[EffectChain]
        EM[EffectModule]
        EH[EffectHandle]
    end

    subgraph "Effect Factory"
        EF[EffectsFactoryHal]
    end

    subgraph "Built-in Effects (libeffects)"
        LVM["LVM<br/>Bass/Treble/EQ/Reverb"]
        DP[DynamicsProcessing]
        HG[HapticGenerator]
        VIS[Visualizer]
        DM[Downmix]
        SP[Spatializer Effect]
        ER[Eraser]
    end

    subgraph "AIDL Effects HAL"
        IEF[IFactory.aidl]
        IE[IEffect.aidl]
    end

    EC --> EM
    EM --> EH
    EM --> EF
    EF --> LVM
    EF --> DP
    EF --> HG
    EF --> VIS
    EF --> DM
    EF --> SP
    EF --> ER
    EF --> IEF
    IEF --> IE
```

### 15.6.2 EffectBase —— 效果状态机（Effect State Machine）

每个效果模块都派生自 `EffectBase`，该类管理着一个状态机：

```cpp
// Effects.cpp, line 103-112
EffectBase::EffectBase(
        const sp<EffectCallbackInterface>& callback,
        effect_descriptor_t *desc,
        int id,
        audio_session_t sessionId,
        bool pinned)
    : mPinned(pinned),
      mCallback(callback), mId(id), mSessionId(sessionId),
      mDescriptor(*desc)
{
}
```

状态转换如下：

```cpp
// Effects.cpp, line 115-150
status_t EffectBase::setEnabled_l(bool enabled)
{
    if (enabled != isEnabled()) {
        switch (mState) {
        // going from disabled to enabled
        case IDLE:
            mState = STARTING;
            break;
        case STOPPED:
            mState = RESTART;
            break;
        case STOPPING:
            mState = ACTIVE;
            break;
        // going from enabled to disabled
        case RESTART:
            mState = STOPPED;
            break;
        case STARTING:
            mState = IDLE;
            break;
        case ACTIVE:
            mState = STOPPING;
            break;
        case DESTROYED:
            return NO_ERROR;
        }
```

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> STARTING : enable
    STARTING --> ACTIVE : process
    ACTIVE --> STOPPING : disable
    STOPPING --> STOPPED : process
    STOPPED --> RESTART : enable
    RESTART --> ACTIVE : process
    STARTING --> IDLE : disable
    STOPPING --> ACTIVE : enable
    RESTART --> STOPPED : disable
    ACTIVE --> DESTROYED : remove last handle
    STOPPED --> DESTROYED : remove last handle
    IDLE --> DESTROYED : remove last handle
```

### 15.6.3 效果句柄（Effect Handles）与优先级

效果支持多个句柄，并采用基于优先级的控制。第一个未被销毁的句柄即为“控制”句柄：

```cpp
// Effects.cpp, line 205-241
status_t EffectBase::addHandle(IAfEffectHandle *handle)
{
    audio_utils::lock_guard _l(mutex());
    int priority = handle->priority();
    size_t size = mHandles.size();
    IAfEffectHandle *controlHandle = nullptr;
    size_t i;
    for (i = 0; i < size; i++) {
        IAfEffectHandle *h = mHandles[i];
        if (h == NULL || h->disconnected()) {
            continue;
        }
        if (controlHandle == NULL) {
            controlHandle = h;
        }
        if (h->priority() <= priority) {
            break;
        }
    }
    if (i == 0) {
        // inserted in first place, take control
        if (controlHandle != NULL) {
            enabled = controlHandle->enabled();
            controlHandle->setControl(false, true, enabled);
        }
        handle->setControl(true, false, enabled);
        status = NO_ERROR;
    }
    mHandles.insert(mHandles.begin() + i, handle);
    return status;
}
```

### 15.6.4 策略注册（Policy Registration）

效果向音频策略管理器（Audio Policy Manager）进行注册：

```cpp
// Effects.cpp, line 244-310
status_t EffectBase::updatePolicyState()
{
    // ...
    if (doRegister) {
        if (registered) {
            status = AudioSystem::registerEffect(
                &mDescriptor, io, strategy, mSessionId, mId);
        } else {
            status = AudioSystem::unregisterEffect(mId);
        }
    }
    if (registered && doEnable) {
        status = AudioSystem::setEffectEnabled(mId, enabled);
    }
}
```

### 15.6.5 LVM（Listener Volume Manager，监听音量管理器）

LVM 捆绑包在一个库中提供了四种效果：

```
frameworks/av/media/libeffects/lvm/
```

| 效果 | 描述 |
|--------|-------------|
| BassBoost | 低频增强 |
| Equalizer | 五段参数均衡器（5-band parametric EQ） |
| Virtualizer | 立体声加宽（Stereo widening） |
| Reverb | 环境与预设混响（Environmental and preset reverb） |

对应的 AIDL 封装位于：
```
frameworks/av/media/libeffects/lvm/wrapper/Aidl/
  - BundleContext.cpp
  - EffectBundleAidl.cpp
```

### 15.6.6 DynamicsProcessing（动态处理效果）

动态处理效果提供每通道多频段压缩（per-channel multi-band compression）：

```
frameworks/av/media/libeffects/dynamicsproc/
  - dsp/DPBase.cpp (265 lines)
  - dsp/DPFrequency.cpp (677 lines)
```

它支持：

- 前置均衡器（Pre-EQ，每通道）
- 多频段压缩（Multi-band compression，每通道、每频段）
- 后置均衡器（Post-EQ，每通道）
- 限制器（Limiter，每通道）

### 15.6.7 触觉发生器（Haptic Generator）

触觉发生器将音频信号转换为触觉反馈：

```
frameworks/av/media/libeffects/hapticgenerator/
  - Processors.cpp
  - EffectHapticGenerator.cpp
  - aidl/HapticGeneratorContext.cpp
  - aidl/EffectHapticGenerator.cpp
```

AudioFlinger 在线程层面集成了触觉生成：

```cpp
// Threads.cpp, line 4211-4228
if (mHapticChannelCount > 0) {
    for (const auto& track : mActivePlaybackTracksView) {
        sp<IAfEffectChain> effectChain =
                getEffectChain_l(track->sessionId());
        if (effectChain != nullptr
                && effectChain->containsHapticGeneratingEffect_l()) {
            activeHapticSessionId = track->sessionId();
            isHapticSessionSpatialized =
                    mType == SPATIALIZER && track->isSpatialized();
            break;
        }
    }
}
```

FastMixer 同样会处理触觉参数：

```cpp
// FastMixer.cpp, line 180-185
mMixer->setParameter(index, AudioMixer::TRACK,
        AudioMixer::HAPTIC_ENABLED,
        (void *)(uintptr_t)fastTrack->mHapticPlaybackEnabled);
mMixer->setParameter(index, AudioMixer::TRACK,
        AudioMixer::HAPTIC_SCALE,
        (void *)(&(fastTrack->mHapticScale)));
mMixer->setParameter(index, AudioMixer::TRACK,
        AudioMixer::HAPTIC_MAX_AMPLITUDE,
        (void *)(&(fastTrack->mHapticMaxAmplitude)));
```

### 15.6.8 可视化器（Visualizer）

可视化器效果捕获音频波形和 FFT 数据，用于可视化展示：

```
frameworks/av/media/libeffects/visualizer/
  - EffectVisualizer.cpp
  - aidl/
```

在效果匹配过程中，AudioFlinger 会检查到该效果：

```cpp
// AudioFlinger.cpp, line 61
#include <system/audio_effects/effect_visualizer.h>
```

### 15.6.9 AIDL 效果接口（AIDL Effects Interface）

现代 Android 使用 AIDL 定义效果 HAL 接口：

```
hardware/interfaces/audio/aidl/ (326 AIDL files total)
```

关键的效果 AIDL 接口：

| 文件 | 用途 |
|------|---------|
| `IFactory.aidl` | 效果工厂，用于创建和枚举效果 |
| `IEffect.aidl` | 单个效果实例的控制 |
| `Parameter.aidl` | 效果参数的获取/设置 |
| `Descriptor.aidl` | 效果类型与能力描述 |
| `State.aidl` | 效果状态机 |
| `Capability.aidl` | 效果能力声明 |

在 AIDL 中定义的效果类型：

| AIDL 文件 | 效果类型 |
|-----------|------------|
| `AcousticEchoCanceler.aidl` | 回声消除（AEC，用于语音通话） |
| `NoiseSuppression.aidl` | 噪声抑制（NS，用于语音通话） |
| `AutomaticGainControlV1.aidl` | 自动增益控制 v1（AGC v1） |
| `AutomaticGainControlV2.aidl` | 自动增益控制 v2（AGC v2） |
| `BassBoost.aidl` | 低频增强 |
| `Equalizer.aidl` | 参数均衡器（Parametric EQ） |
| `Virtualizer.aidl` | 立体声加宽 |
| `LoudnessEnhancer.aidl` | 响度增强 |
| `PresetReverb.aidl` | 预设混响环境 |
| `EnvironmentalReverb.aidl` | 可配置混响 |
| `DynamicsProcessing.aidl` | 多频段压缩 |
| `HapticGenerator.aidl` | 音频转触觉转换 |
| `Visualizer.aidl` | 波形/FFT 捕获 |
| `Spatializer.aidl` | 空间音频渲染（Spatial audio rendering） |
| `Downmix.aidl` | 声道缩混（Channel downmixing） |
| `Volume.aidl` | 音量控制 |
| `Eraser.aidl` | 音频源擦除（Audio source erasing） |

### 15.6.10 擦除效果（Eraser Effect）

擦除效果是效果库中较新的一个成员：

```
frameworks/av/media/libeffects/eraser/
```

它可以将特定的音频源从混合流中移除——例如，从音乐中去除人声。其 AIDL 接口定义在：

```
hardware/interfaces/audio/aidl/aidl_api/android.hardware.audio.effect/current/
    android/hardware/audio/effect/Eraser.aidl
```

### 15.6.11 缩混效果（Downmix Effect）

缩混效果将多声道音频转换为立体声：

```
frameworks/av/media/libeffects/downmix/
```

当没有可用的空间音频效果时，SpatializerThread 会自动使用它；同时，当多声道内容需要在立体声输出上播放时，框架也会用到它。缩混算法遵循 ITU-R BS.775 标准的声道折叠建议。

### 15.6.12 效果工厂与发现（Effect Factory and Discovery）

效果工厂 HAL 提供效果发现与实例化：

```cpp
// Effects.cpp, line 22-48 (includes)
#include <media/audiohal/EffectHalInterface.h>
#include <media/audiohal/EffectsFactoryHalInterface.h>
```

AudioFlinger 在启动时查询工厂，以构建可用效果的目录。每个效果通过以下方式标识：

- **类型 UUID（Type UUID）** —— 效果的类别（例如均衡器、混响）
- **实现 UUID（Implementation UUID）** —— 具体的实现标识
- **API 版本（API version）** —— 兼容级别

调用 `createEffect()` 时，会对效果描述符进行匹配：

```cpp
// AudioFlinger.h, line 167-171
    status_t getEffectDescriptor(
            const effect_uuid_t* pUuid,
            const effect_uuid_t* pTypeUuid,
            uint32_t preferredTypeFlag,
            effect_descriptor_t* descriptor) const final;
```

### 15.6.13 设备效果（Device Effects）

设备效果应用于音频端口设备，而非基于会话（session）的效果链。`DeviceEffectManager` 负责管理这些效果：

```cpp
// AudioFlinger.cpp, line 338-339
    mDeviceEffectManager = sp<DeviceEffectManager>::make(
            sp<IAfDeviceEffectManagerCallback>::fromExisting(this)),
```

设备效果通过 HAL 进行添加/移除：

```cpp
// AudioFlinger.cpp, line 660-682
status_t AudioFlinger::addEffectToHal(
        const struct audio_port_config *device,
        const sp<EffectHalInterface>& effect) {
    audio_utils::lock_guard lock(hardwareMutex());
    if (auto it = mAudioHwDevs.find(
            device->ext.device.hw_module);
            it != mAudioHwDevs.end()) {
        const AudioHwDevice* const audioHwDevice = it->second;
        return audioHwDevice->hwDevice()->addDeviceEffect(
                device, effect);
    }
    return NO_INIT;
}

status_t AudioFlinger::removeEffectFromHal(
        const struct audio_port_config *device,
        const sp<EffectHalInterface>& effect) {
    audio_utils::lock_guard lock(hardwareMutex());
    if (auto it = mAudioHwDevs.find(
            device->ext.device.hw_module);
            it != mAudioHwDevs.end()) {
        return it->second->hwDevice()->removeDeviceEffect(
                device, effect);
    }
    return NO_INIT;
}
```

### 15.6.14 效果链处理（Effect Chain Processing）

在混音器线程循环中，效果在混音之后、写入 HAL 之前进行处理：

```cpp
// Threads.cpp, line 4271-4298
uint32_t mixerChannelCount = mEffectBufferValid ?
    audio_channel_count_from_out_mask(mMixerChannelMask)
    : mChannelCount;
if (mMixerBufferValid &&
        (mEffectBufferValid || !mHasDataCopiedToSinkBuffer)) {
    void *buffer = mEffectBufferValid ?
            mEffectBuffer : mSinkBuffer;
    audio_format_t format = mEffectBufferValid ?
            mEffectBufferFormat : mFormat;

    if (!mEffectBufferValid) {
        if (requireMonoBlend()) {
            mono_blend(mMixerBuffer, mMixerBufferFormat,
                    mChannelCount, mNormalFrameCount, true);
        }
        if (!hasFastMixer()) {
            mBalance.setBalance(mMasterBalance.load());
            mBalance.process(
                    (float *)mMixerBuffer, mNormalFrameCount);
        }
    }
    memcpy_by_audio_format(buffer, format,
            mMixerBuffer, mMixerBufferFormat,
            mNormalFrameCount *
            (mixerChannelCount + mHapticChannelCount));
}
```

数据流向为：`mMixerBuffer` -> （单声道混合、平衡调节） -> `mEffectBuffer` -> （效果处理） -> `mSinkBuffer` -> HAL。

---
## 15.7 空间音频与头部追踪

Android 的空间音频系统通过结合头部追踪（head tracking）渲染多声道内容，打造沉浸式 3D 音频体验。其实现横跨多个组件：

| 组件 | 文件 | 代码行数 |
|-----------|------|-------|
| 头部追踪处理器（Head Tracking Processor） | `frameworks/av/media/libheadtracking/HeadTrackingProcessor.cpp` | 262 |
| 传感器姿态提供器（Sensor Pose Provider） | `frameworks/av/media/libheadtracking/SensorPoseProvider.cpp` | 446 |
| 空间化器（C++） | `frameworks/av/services/audiopolicy/service/Spatializer.cpp` | 1,339 |
| 空间化器（Java） | `frameworks/base/media/java/android/media/Spatializer.java` | 1,121 |
| SpatializerHelper（Java） | `frameworks/base/services/core/java/com/android/server/audio/SpatializerHelper.java` | 1,807 |

### 15.7.1 系统架构

```mermaid
graph TB
    subgraph "Java Framework"
        SJ["Spatializer.java"]
        SH["SpatializerHelper.java"]
        AS[AudioService]
    end

    subgraph "Native - AudioPolicyService"
        SP["Spatializer.cpp"]
    end

    subgraph "Native - libheadtracking"
        HTP["HeadTrackingProcessor"]
        SPP["SensorPoseProvider"]
        PB[PoseBias]
        SD[StillnessDetector]
        SHF[ScreenHeadFusion]
        MS[ModeSelector]
        RL[PoseRateLimiter]
        PP[PosePredictor]
    end

    subgraph "Effects"
        SE["Spatializer Effect<br/>AIDL IEffect"]
    end

    subgraph "Sensors"
        IMU[IMU/Gyroscope]
    end

    SJ --> SH
    SH --> AS
    AS -->|Binder| SP
    SP --> HTP
    SP --> SPP
    SPP --> IMU
    HTP --> PB
    HTP --> SD
    HTP --> SHF
    HTP --> MS
    HTP --> RL
    HTP --> PP
    SP --> SE
```

### 15.7.2 头部追踪处理器

`HeadTrackingProcessor`（262 行）是核心的姿态计算引擎：

```cpp
// HeadTrackingProcessor.cpp, line 37-57
class HeadTrackingProcessorImpl : public HeadTrackingProcessor {
  public:
    HeadTrackingProcessorImpl(
            const Options& options,
            HeadTrackingMode initialMode)
        : mOptions(options),
          mHeadStillnessDetector(StillnessDetector::Options{
                  .defaultValue = false,
                  .windowDuration = options.autoRecenterWindowDuration,
                  .translationalThreshold =
                          options.autoRecenterTranslationalThreshold,
                  .rotationalThreshold =
                          options.autoRecenterRotationalThreshold,
          }),
          mScreenStillnessDetector(StillnessDetector::Options{
                  .defaultValue = true,
                  .windowDuration = options.screenStillnessWindowDuration,
                  .translationalThreshold =
                          options.screenStillnessTranslationalThreshold,
                  .rotationalThreshold =
                          options.screenStillnessRotationalThreshold,
          }),
          mModeSelector(ModeSelector::Options{
                  .freshnessTimeout = options.freshnessTimeout},
                  initialMode),
          mRateLimiter(PoseRateLimiter::Options{
                  .maxTranslationalVelocity =
                          options.maxTranslationalVelocity,
                  .maxRotationalVelocity =
                          options.maxRotationalVelocity})
    {}
```

该处理器整合了多个子组件：

- **StillnessDetector**（2 个实例）—— 判断头部或屏幕何时足够稳定，以触发自动重新居中（auto-recentering）。
- **PoseBias**（2 个实例）—— 维护重新居中时的参考姿态。
- **ScreenHeadFusion** —— 融合屏幕与头部追踪数据。
- **ModeSelector** —— 选择追踪模式。
- **PoseRateLimiter** —— 平滑模式切换后的不连续性。
- **PosePredictor** —— 预测未来头部位置以降低延迟。

### 15.7.3 头部追踪模式

支持三种模式：

```cpp
// HeadTrackingProcessor.cpp, line 228-237
std::string toString(HeadTrackingMode mode) {
    switch (mode) {
        case HeadTrackingMode::STATIC:
            return "STATIC";
        case HeadTrackingMode::WORLD_RELATIVE:
            return "WORLD_RELATIVE";
        case HeadTrackingMode::SCREEN_RELATIVE:
            return "SCREEN_RELATIVE";
    }
}
```

| 模式 | 描述 |
|------|-------------|
| STATIC | 无头部追踪，虚拟扬声器位置固定 |
| WORLD_RELATIVE | 声源固定在真实世界中 |
| SCREEN_RELATIVE | 声源随屏幕移动 |

### 15.7.4 姿态预测

提供四种预测类型：

```cpp
// HeadTrackingProcessor.cpp, line 240-248
std::string toString(PosePredictorType posePredictorType) {
    switch (posePredictorType) {
        case PosePredictorType::AUTO: return "AUTO";
        case PosePredictorType::LAST: return "LAST";
        case PosePredictorType::TWIST: return "TWIST";
        case PosePredictorType::LEAST_SQUARES: return "LEAST_SQUARES";
    }
}
```

预测器补偿传感器读取与音频渲染之间的延迟：

```cpp
// HeadTrackingProcessor.cpp, line 63-64
const Pose3f predictedWorldToHead = mPosePredictor.predict(
        timestamp, worldToHead, headTwist,
        mOptions.predictionDuration);
```

### 15.7.5 自动重新居中

当头部或屏幕静止时，处理器会自动重新居中：

```cpp
// HeadTrackingProcessor.cpp, line 91-118
void calculate(int64_t timestamp) override {
    bool screenStable = true;

    if (mWorldToScreenTimestamp.has_value()) {
        const Pose3f worldToLogicalScreen =
                mScreenPoseBias.getOutput();
        screenStable =
                mScreenStillnessDetector.calculate(timestamp);
        mModeSelector.setScreenStable(
                mWorldToScreenTimestamp.value(), screenStable);
        if (!screenStable) {
            recenter(true, false, "calculate: screen movement");
        }
    }

    if (mWorldToHeadTimestamp.has_value()) {
        Pose3f worldToHead = mHeadPoseBias.getOutput();
        bool headStable =
                mHeadStillnessDetector.calculate(timestamp);
        if (headStable || !screenStable) {
            recenter(true, false, "calculate: head movement");
            worldToHead = mHeadPoseBias.getOutput();
        }
    }
```

屏幕移动会触发头部重新居中，因为参考系已改变。头部静止触发重新居中，将虚拟扬声器位置带回听者前方。

### 15.7.6 传感器姿态提供器

`SensorPoseProvider`（446 行）与 Android 传感器框架交互，获取头部朝向数据：

```cpp
// SensorPoseProvider.cpp, line 59-66
class EventQueueGuard {
  public:
    EventQueueGuard(const sp<SensorEventQueue>& queue,
                    Looper* looper) : mQueue(queue) {
        mQueue->looper = Looper_to_ALooper(looper);
        mQueue->requestAdditionalInfo = false;
        looper->addFd(mQueue->getFd(), kIdent,
                ALOOPER_EVENT_INPUT, nullptr, nullptr);
    }
```

它使用 `SensorEnableGuard` 实现 RAII 式传感器管理：

```cpp
// SensorPoseProvider.cpp, line 86-98
class SensorEnableGuard {
  public:
    SensorEnableGuard(const sp<SensorEventQueue>& queue,
                      int32_t sensor)
        : mQueue(queue), mSensor(sensor) {}

    ~SensorEnableGuard() {
        if (mSensor != SensorPoseProvider::INVALID_HANDLE) {
            int ret = mQueue->disableSensor(mSensor);
            if (ret) {
                ALOGE("Failed to disable sensor: %s",
                      strerror(ret));
            }
        }
    }
```

### 15.7.7 空间化器（原生）

Spatializer 类（1,314 行）将所有部分串联起来：

```cpp
// Spatializer.cpp, line 46-58
namespace android {
using aidl_utils::binderStatusFromStatusT;
using aidl_utils::statusTFromBinderStatus;
using android::content::AttributionSourceState;
using binder::Status;
using media::HeadTrackingMode;
using media::Pose3f;
using media::SensorPoseProvider;
using media::audio::common::HeadTracking;
using media::audio::common::Spatialization;
```

声道掩码选择会找到支持的最大掩码：

```cpp
// Spatializer.cpp, line 61-74
static audio_channel_mask_t getMaxChannelMask(
        const std::vector<audio_channel_mask_t>& masks,
        size_t channelLimit = SIZE_MAX) {
    uint32_t maxCount = 0;
    audio_channel_mask_t maxMask = AUDIO_CHANNEL_NONE;
    for (auto mask : masks) {
        const size_t count =
                audio_channel_count_from_out_mask(mask);
        if (count > channelLimit) continue;
        if (count > maxCount) {
            maxMask = mask;
            maxCount = count;
        }
    }
    return maxMask;
}
```

### 15.7.8 显示朝向与速率限制

速率限制器在姿态变化较大时（例如重新居中或模式切换后）防止骤变带来的不适：

```cpp
// HeadTrackingProcessor.cpp, line 131-136
        HeadTrackingMode prevMode = mModeSelector.getActualMode();
        mModeSelector.calculate(timestamp);
        if (mModeSelector.getActualMode() != prevMode) {
            mRateLimiter.enable();
        }
        mRateLimiter.setTarget(
                mModeSelector.getHeadToStagePose());
        mHeadToStagePose =
                mRateLimiter.calculatePose(timestamp);
```

速率限制器约束平移和旋转速度：

```cpp
// HeadTrackingProcessor.cpp, line 55-57
          mRateLimiter(PoseRateLimiter::Options{
                  .maxTranslationalVelocity =
                          options.maxTranslationalVelocity,
                  .maxRotationalVelocity =
                          options.maxRotationalVelocity})
```

这确保了即使底层姿态发生突变，过渡也依然平滑，避免产生干扰性的音频伪影。

### 15.7.9 处理器的内部状态

处理器维护丰富的内部状态供调试使用：

```cpp
// HeadTrackingProcessor.cpp, line 200-218
  private:
    const Options mOptions;
    float mPhysicalToLogicalAngle = 0;
    float mPendingPhysicalToLogicalAngle = 0;
    std::optional<int64_t> mWorldToHeadTimestamp;
    std::optional<int64_t> mWorldToScreenTimestamp;
    Pose3f mHeadToStagePose;
    PoseBias mHeadPoseBias;
    PoseBias mScreenPoseBias;
    StillnessDetector mHeadStillnessDetector;
    StillnessDetector mScreenStillnessDetector;
    ScreenHeadFusion mScreenHeadFusion;
    ModeSelector mModeSelector;
    PoseRateLimiter mRateLimiter;
    PosePredictor mPosePredictor;
    static constexpr std::size_t mMaxLocalLogLine = 10;
    SimpleLog mLocalLog{mMaxLocalLogLine};
```

`SimpleLog` 提供了一个滚动记录，用于调试重新居中事件：

```cpp
// HeadTrackingProcessor.cpp, line 143-153
    void recenter(bool recenterHead, bool recenterScreen,
                  std::string source) override {
        if (recenterHead) {
            mHeadPoseBias.recenter();
            mHeadStillnessDetector.reset();
            mLocalLog.log("recenter Head from %s",
                          source.c_str());
        }
        if (recenterScreen) {
            mScreenPoseBias.recenter();
            mScreenStillnessDetector.reset();
            mLocalLog.log("recenter Screen from %s",
                          source.c_str());
        }
```

### 15.7.10 空间音频处理流水线

```mermaid
flowchart LR
    subgraph "Input"
        MC["Multichannel Audio<br/>5.1/7.1/Atmos"]
    end

    subgraph "Head Tracking"
        IMU[IMU Sensor] --> SPP[SensorPoseProvider]
        SPP --> HTP[HeadTrackingProcessor]
        HTP --> Pose[Head-to-Stage Pose]
    end

    subgraph "Spatializer Effect"
        SE[AIDL Spatializer Effect]
    end

    subgraph "Output"
        BIN["Binaural Stereo<br/>for headphones"]
    end

    MC --> SE
    Pose --> SE
    SE --> BIN
```

空间化器效果接收：

1. 多声道音频输入（最多 24 声道）
2. 来自头部追踪处理器的头部到舞台姿态
3. 配置参数（级别、模式）

它输出双耳立体声音频，营造出扬声器环绕听者的错觉，虚拟扬声器位置跟随听者头部运动。

### 15.7.11 显示朝向处理

当设备显示旋转时，虚拟扬声器位置必须相应旋转：

```cpp
// HeadTrackingProcessor.cpp, line 70-81
void setWorldToScreenPose(int64_t timestamp,
        const Pose3f& worldToScreen) override {
    if (mPhysicalToLogicalAngle !=
            mPendingPhysicalToLogicalAngle) {
        mRateLimiter.enable();
        mPhysicalToLogicalAngle =
                mPendingPhysicalToLogicalAngle;
    }
    Pose3f worldToLogicalScreen = worldToScreen *
            Pose3f(rotateY(-mPhysicalToLogicalAngle));
```

`physicalToLogicalAngle` 被应用为绕 Y 轴的旋转，将物理屏幕朝向转换为逻辑（内容）朝向。
## 15.8 音频 HAL（Audio HAL）

音频 HAL（硬件抽象层，Hardware Abstraction Layer）定义了 Android 音频框架与供应商特定音频硬件驱动之间的接口。

### 15.8.1 HAL 的演进

Android 经历了多个 HAL 接口世代：

| 版本 | 技术 | 目录 |
|---------|-----------|-----------|
| 2.0 - 7.1 | HIDL（HAL 接口定义语言） | `hardware/interfaces/audio/2.0/` 至 `7.1/` |
| 当前 | AIDL（Android 接口定义语言） | `hardware/interfaces/audio/aidl/` |

AIDL HAL 是当前的标准，包含 326 个 AIDL 文件，涵盖了核心（core）、效果（effect）和通用定义。

### 15.8.2 AIDL 核心接口：IModule

中央 HAL 接口是 `IModule`：

```
hardware/interfaces/audio/aidl/android/hardware/audio/core/IModule.aidl
```

```java
// IModule.aidl, line 45-59
/**
 * Each instance of IModule corresponds to a separate audio module.
 * The system may have multiple modules due to the physical
 * architecture, for example, it can have multiple DSPs or other
 * audio I/O units which are not interconnected in hardware directly.
 * Usually there is at least one audio module which is responsible
 * for the "main" (or "built-in") audio functionality of the system.
 * Even if the system lacks any physical audio I/O capabilities,
 * there will be a "null" audio module.
 */
@VintfStability
interface IModule {
```

关键 `IModule` 方法：

| 方法 | 用途 |
|--------|---------|
| `setModuleDebug()` | 配置调试/测试行为 |
| `getTelephony()` | 获取电话语音控制接口 |
| `getBluetooth()` | 获取蓝牙 SCO/HFP 接口 |
| `getBluetoothA2dp()` | 获取蓝牙 A2DP 接口 |
| `getBluetoothLe()` | 获取蓝牙 LE Audio 接口 |
| `connectExternalDevice()` | 通知设备连接 |
| `getAudioPorts()` | 列出可用的音频端口（Audio Ports） |
| `getAudioRoutes()` | 列出可用的音频路由（Audio Routes） |
| `openOutputStream()` | 打开输出流 |
| `openInputStream()` | 打开输入流 |
| `setAudioPatch()` | 创建/修改音频补丁（Audio Patch） |
| `getMmapPolicyInfos()` | 查询 MMAP（内存映射）支持 |
| `getSoundDose()` | 获取声音剂量监测接口 |

### 15.8.3 核心 AIDL 类型

位于 `hardware/interfaces/audio/aidl/android/hardware/audio/core/` 目录下的关键 AIDL 文件：

| 文件 | 用途 |
|------|---------|
| `IModule.aidl` | 主 HAL 模块接口 |
| `IStreamIn.aidl` | 输入流接口 |
| `IStreamOut.aidl` | 输出流接口 |
| `IStreamCommon.aidl` | 通用流操作 |
| `IStreamCallback.aidl` | 异步流完成回调 |
| `IStreamOutEventCallback.aidl` | 输出流事件 |
| `StreamDescriptor.aidl` | 流共享内存布局 |
| `AudioPatch.aidl` | 音频补丁定义 |
| `AudioRoute.aidl` | 音频路由定义 |
| `MmapBufferDescriptor.aidl` | MMAP 缓冲区描述 |
| `IConfig.aidl` | 全局音频配置 |
| `IBluetooth.aidl` | 蓝牙 SCO/HFP 控制 |
| `IBluetoothA2dp.aidl` | 蓝牙 A2DP 控制 |
| `IBluetoothLe.aidl` | 蓝牙 LE Audio 控制 |
| `ITelephony.aidl` | 电话语音音频控制 |
| `ISoundDose.aidl` | 声音剂量监测 |

### 15.8.4 流描述符与共享内存

`StreamDescriptor` 定义了框架与 HAL 之间用于零拷贝数据传输的共享内存布局。它包含：

- 音频数据 FMQ（快速消息队列，Fast Message Queue）描述符
- 用于 HAL 命令的命令 FMQ 描述符
- 用于 HAL 响应的回复 FMQ 描述符
- 以帧为单位的缓冲区大小
- 以字节为单位的帧大小

FMQ 机制使用共享内存与无锁环形缓冲区，类似于 AAudio 的 FIFO，但运行在 HAL 层面。

### 15.8.5 音频补丁模型

HAL 使用基于补丁的路由模型。一个音频补丁将源（sources）连接到槽（sinks）：

```mermaid
graph LR
    subgraph "Source Ports"
        MIC[Microphone Port]
        MIX_OUT[Mix Output Port]
        BT_IN[BT SCO Input Port]
    end

    subgraph "Sink Ports"
        SPK[Speaker Port]
        HP[Headphone Port]
        MIX_IN[Mix Input Port]
        BT_OUT[BT SCO Output Port]
    end

    MIC -->|Patch 1| MIX_IN
    MIX_OUT -->|Patch 2| SPK
    MIX_OUT -->|Patch 3| HP
    BT_IN -->|Patch 4| MIX_IN
    MIX_OUT -->|Patch 5| BT_OUT
```

### 15.8.6 从 HIDL 到 AIDL 的迁移

框架同时支持 HIDL 和 AIDL HAL。HAL 版本在启动时检查：

```cpp
// AudioFlinger.cpp, line 106-107
static const AudioHalVersionInfo kMaxAAudioPropertyDeviceHalVersion =
        AudioHalVersionInfo(AudioHalVersionInfo::Type::HIDL, 7, 1);
```

对于高于 HIDL 7.1 的 HAL 版本，AAudio 配置直接从 HAL 获取。对于较旧的版本，则回退到系统属性：

```cpp
// AudioFlinger.cpp, line 343-346
if (mDevicesFactoryHal->getHalVersion() <=
        kMaxAAudioPropertyDeviceHalVersion) {
    mAAudioBurstsPerBuffer =
            getAAudioMixerBurstCountFromSystemProperty();
    mAAudioHwBurstMinMicros =
            getAAudioHardwareBurstMinUsecFromSystemProperty();
}
```

### 15.8.7 HAL 中的 MMAP 支持

MMAP 支持通过 `getMmapPolicyInfos()` 查询：

```cpp
// AudioFlinger.cpp, line 398-423
status_t AudioFlinger::getMmapPolicyInfos(
        AudioMMapPolicyType policyType,
        std::vector<AudioMMapPolicyInfo> *policyInfos) {
    audio_utils::lock_guard _l(mutex());
    if (const auto it = mPolicyInfos.find(policyType);
            it != mPolicyInfos.end()) {
        *policyInfos = it->second;          // cached result
        return NO_ERROR;
    }
    if (mDevicesFactoryHal->getHalVersion() >
            kMaxAAudioPropertyDeviceHalVersion) {
        audio_utils::lock_guard lock(hardwareMutex());
        for (const auto& [module, audioHwDevice] : mAudioHwDevs) {
            std::vector<AudioMMapPolicyInfo> infos;
            const status_t status =
                    audioHwDevice->getMmapPolicyInfos(
                            policyType, &infos);
            policyInfos->insert(policyInfos->end(),
                    infos.begin(), infos.end());
        }
        mPolicyInfos[policyType] = *policyInfos;
    } else {
        getMmapPolicyInfosFromSystemProperty(
                policyType, policyInfos);
        mPolicyInfos[policyType] = *policyInfos;
    }
    return NO_ERROR;
}
```

Android 17 添加了 `mPolicyInfos` 缓存作为首项检查，这样在首次调用之后，重复的 MMAP 策略查询将完全跳过 HAL 往返过程。

### 15.8.8 蓝牙音频集成

AIDL HAL 提供了三个独立的蓝牙接口，反映了不同的蓝牙音频配置文件：

```mermaid
graph TB
    subgraph "IModule"
        MOD[Audio HAL Module]
    end

    subgraph "Bluetooth Interfaces"
        BT["IBluetooth<br/>SCO + HFP"]
        A2DP["IBluetoothA2dp<br/>Advanced Audio Distribution"]
        LE["IBluetoothLe<br/>LE Audio / LC3"]
    end

    subgraph "Telephony"
        TEL["ITelephony<br/>Voice Call Audio"]
    end

    MOD --> BT
    MOD --> A2DP
    MOD --> LE
    MOD --> TEL
```

来自 IModule AIDL 的注释：

```java
// IModule.aidl, line 93-100
    /**
     * Retrieve the interface to control Bluetooth SCO and HFP.
     *
     * If the HAL module supports either the SCO Link or
     * Hands-Free Profile functionality (or both) for Bluetooth,
     * it must return an instance of the IBluetooth interface.
     */
    @nullable IBluetooth getBluetooth();
```

这种分离允许不同的音频路径用于：

- **SCO/HFP** —— 窄带（8kHz）或宽带（16kHz）语音
- **A2DP** —— 高质量音乐流（SBC、AAC、LDAC、aptX）
- **LE Audio** —— 采用 LC3 编解码器的下一代低功耗音频

### 15.8.9 声音剂量接口

HAL 包含用于听力保护的声音剂量监测：

```
hardware/interfaces/audio/aidl/android/hardware/audio/core/sounddose/ISoundDose.aidl
```

该接口允许 HAL 直接从硬件 DSP 报告 MEL（测量暴露水平，Measured Exposure Level）数据，这比 AudioFlinger 的 MelReporter 中的软件 MEL 计算更准确。

### 15.8.10 VINTF 稳定性

所有 AIDL 接口都标记了 `@VintfStability`：

```java
// IModule.aidl, line 60
@VintfStability
interface IModule {
```

这意味着它们是供应商接口（VINTF）清单的一部分，并受到严格的兼容性要求的约束。框架和 HAL 版本可以独立更新，AIDL 版本控制系统确保向后兼容性。

### 15.8.11 默认 HAL 实现

参考实现提供在：

```
hardware/interfaces/audio/aidl/default/
```

此实现既作为供应商的模板，也作为一个功能性的空音频 HAL，用于模拟器和 CTS 测试。它使用合理的默认值实现了所有必需的 IModule 方法。

### 15.8.12 设备连接管理

AudioFlinger 管理设备连接状态转换：

```cpp
// AudioFlinger.cpp, line 425-445
status_t AudioFlinger::setDeviceConnectedState(
        const struct audio_port_v7 *port,
        media::DeviceConnectedState state) {
    status_t result = NO_INIT;
    audio_utils::lock_guard _l(mutex());
    audio_utils::lock_guard lock(hardwareMutex());

    if (auto it = mAudioHwDevs.find(port->ext.device.hw_module);
            it != mAudioHwDevs.end()) {
        const AudioHwDevice* const audioHwDevice = it->second;
        mHardwareStatus = AUDIO_HW_SET_CONNECTED_STATE;
        const sp<DeviceHalInterface>& dev =
                audioHwDevice->hwDevice();
        result = state ==
                media::DeviceConnectedState::PREPARE_TO_DISCONNECT
            ? dev->prepareToDisconnectExternalDevice(port)
            : dev->setConnectedState(port,
                state == media::DeviceConnectedState::CONNECTED);
        mHardwareStatus = AUDIO_HW_IDLE;
    }
    return result;
}
```

`PREPARE_TO_DISCONNECT` 状态允许 HAL 优雅地处理设备移除（例如，在设备消失前重新路由音频）。
## 15.9 原生音频 API（Native Audio APIs）

### 15.9.1 AudioTrack（原生 C++）

原生 `AudioTrack` 类是音频播放的主要客户端API。其定义位于：

```
frameworks/av/media/libaudioclient/AudioTrack.cpp (3,960 lines)
```

#### 最小帧数（Minimum Frame Count）

最小缓冲区大小根据HAL计算得出：

```cpp
// AudioTrack.cpp, line 118-122
status_t AudioTrack::getMinFrameCount(
        size_t* frameCount,
        audio_stream_type_t streamType,
        uint32_t sampleRate)
{
```

#### 音高与速度（Pitch and Speed）

AudioTrack 通过以下工具支持播放速度和音高控制：

```cpp
// AudioTrack.cpp, line 97-113
static const bool kFixPitch = true;

static inline uint32_t adjustSampleRate(
        uint32_t sampleRate, float pitch) {
    return kFixPitch ? (sampleRate * pitch + 0.5) : sampleRate;
}

static inline float adjustSpeed(float speed, float pitch) {
    return kFixPitch ?
        speed / max(pitch, AUDIO_TIMESTRETCH_PITCH_MIN_DELTA) :
        speed;
}

static inline float adjustPitch(float pitch) {
    return kFixPitch ? AUDIO_TIMESTRETCH_PITCH_NORMAL : pitch;
}
```

`kFixPitch` 解决方案是通过采样率转换器（sample rate converter）来模拟音高，因为时间伸缩器（time stretcher）的音高设置无法正常工作。

#### 关键操作

| 方法（Method） | 描述（Description） |
|--------|-------------|
| `set()` / `create()` | 使用格式、采样率、通道掩码配置音轨 |
| `start()` | 开始播放 |
| `stop()` | 停止播放 |
| `pause()` | 暂停播放 |
| `flush()` | 丢弃待处理的数据 |
| `write()` | 写入音频数据（阻塞或非阻塞） |
| `obtainBuffer()` / `releaseBuffer()` | 直接缓冲访问 |
| `setVolume()` | 设置左右声道音量 |
| `setRate()` | 设置播放速度 |
| `getTimestamp()` | 获取呈现时间戳 |

### 15.9.2 AudioRecord（原生 C++）

原生 `AudioRecord` 类处理音频采集：

```
frameworks/av/media/libaudioclient/AudioRecord.cpp (1,891 lines)
```

最小帧数计算：

```cpp
// AudioRecord.cpp, line 51-79
status_t AudioRecord::getMinFrameCount(
        size_t* frameCount,
        uint32_t sampleRate,
        audio_format_t format,
        audio_channel_mask_t channelMask)
{
    size_t size;
    status_t status = AudioSystem::getInputBufferSize(
            sampleRate, format, channelMask, &size);
    // We double the size of input buffer for ping pong use
    const auto frameSize = audio_bytes_per_frame(
            audio_channel_count_from_in_mask(channelMask), format);
    if (frameSize == 0 ||
            ((*frameCount = (size * 2) / frameSize) == 0)) {
        return BAD_VALUE;
    }
    return NO_ERROR;
}
```

“乒乓”（ping pong）加倍确保当一个缓冲区正在被应用读取时，另一个缓冲区正由HAL填充。

### 15.9.3 AudioSystem

`AudioSystem` 提供了静态工具方法，作为 AudioFlinger 和 AudioPolicyService 的客户端入口：

```
frameworks/av/media/libaudioclient/AudioSystem.cpp (3,269 lines)
```

它维护着服务连接状态：

```cpp
// AudioSystem.cpp, line 71-79
std::mutex AudioSystem::gMutex;
dynamic_policy_callback AudioSystem::gDynPolicyCallback = NULL;
record_config_callback AudioSystem::gRecordConfigCallback = NULL;
routing_callback AudioSystem::gRoutingCallback = NULL;
vol_range_init_req_callback
        AudioSystem::gVolRangeInitReqCallback = NULL;

std::mutex AudioSystem::gApsCallbackMutex;
std::mutex AudioSystem::gErrorCallbacksMutex;
std::set<audio_error_callback>
        AudioSystem::gAudioErrorCallbacks;
```

关键静态方法：

| 方法（Method） | 用途（Purpose） |
|--------|---------|
| `getOutputForAttr()` | 根据音频属性获取输出句柄（handle） |
| `getInputForAttr()` | 根据音频属性获取输入句柄 |
| `startOutput()` / `stopOutput()` | 通知策略流活动 |
| `getOutputSamplingRate()` | 查询输出采样率 |
| `getOutputFrameCount()` | 查询输出缓冲区大小 |
| `getOutputLatency()` | 查询输出延迟 |
| `setParameters()` | 设置HAL参数 |
| `getParameters()` | 获取HAL参数 |
| `registerEffect()` | 向策略注册效果 |
| `setEffectEnabled()` | 启用/禁用效果 |
| `onNewAudioModulesAvailable()` | 处理新的HAL模块 |

### 15.9.4 AudioTrack.java（Java API）

Java `AudioTrack` 类是最常使用的音频播放API：

```
frameworks/base/media/java/android/media/AudioTrack.java (4,971 lines)
```

它通过JNI包装了原生 `AudioTrack`，并增加了：

- 用于构造的建造者模式（Builder pattern）
- 自动格式协商（Automatic format negotiation）
- 音频焦点集成（Audio focus integration）
- 音量渐变器（VolumeShaper）支持
- 路由回调支持
- 空间音频属性

Java API暴露了所有播放模式：

- `MODE_STREAM` —— 流模式，使用阻塞写入
- `MODE_STATIC` —— 静态缓冲区模式（加载一次，多次播放）

它同样支持：

- `WRITE_BLOCKING` / `WRITE_NON_BLOCKING` 写入语义
- `ENCAPSULATION_MODE_*` 用于压缩音频直通
- 性能模式：`PERFORMANCE_MODE_LOW_LATENCY`、`PERFORMANCE_MODE_NONE`、`PERFORMANCE_MODE_POWER_SAVING`

### 15.9.5 AudioTrack 构造流程（AudioTrack Construction Flow）

AudioTrack 从 Java 到原生的完整生命周期：

```mermaid
sequenceDiagram
    participant App as Application
    participant Java as AudioTrack.java
    participant JNI as android_media_AudioTrack.cpp
    participant Native as AudioTrack.cpp
    participant AS as AudioSystem.cpp
    participant APS as AudioPolicyService
    participant AF as AudioFlinger

    App->>Java: new AudioTrack.Builder()...build()
    Java->>JNI: native_setup()
    JNI->>Native: new AudioTrack()
    Native->>Native: set()
    Native->>AS: getOutputForAttr()
    AS->>APS: getOutputForAttr() [Binder]
    APS->>APS: Select output device and stream
    APS-->>AS: output handle + stream type
    AS-->>Native: output handle
    Native->>AF: createTrack() [Binder]
    AF->>AF: Find/create playback thread
    AF->>AF: Allocate shared memory
    AF->>AF: Create Track object
    AF-->>Native: Track handle + shared memory FD
    Native->>Native: Map shared memory
    Native->>Native: Initialize cblk
    Native-->>JNI: AudioTrack object
    JNI-->>Java: native handle
    Java-->>App: AudioTrack instance
```

### 15.9.6 AudioRecord 构造流程（AudioRecord Construction Flow）

AudioRecord 遵循类似的模式，但针对于输入：

```mermaid
sequenceDiagram
    participant App as Application
    participant Native as AudioRecord.cpp
    participant AS as AudioSystem
    participant APS as AudioPolicyService
    participant AF as AudioFlinger

    App->>Native: new AudioRecord()
    Native->>Native: set()
    Native->>AS: getInputForAttr()
    AS->>APS: getInputForAttr() [Binder]
    APS->>APS: Select input device
    APS-->>AS: input handle + device
    AS-->>Native: input handle
    Native->>AF: createRecord() [Binder]
    AF->>AF: Find RecordThread
    AF->>AF: Allocate shared memory
    AF->>AF: Create RecordTrack
    AF-->>Native: RecordTrack handle + shared memory FD
    Native->>Native: Map shared memory
```

录制的最小帧数使用“乒乓”加倍计算：

```cpp
// AudioRecord.cpp, line 51-79
status_t AudioRecord::getMinFrameCount(
        size_t* frameCount,
        uint32_t sampleRate,
        audio_format_t format,
        audio_channel_mask_t channelMask)
{
    size_t size;
    status_t status = AudioSystem::getInputBufferSize(
            sampleRate, format, channelMask, &size);
    // We double the size of input buffer for ping pong use
    // of record buffer.
    const auto frameSize = audio_bytes_per_frame(
            audio_channel_count_from_in_mask(channelMask),
            format);
    *frameCount = (size * 2) / frameSize;
    return NO_ERROR;
}
```

### 15.9.7 AudioSystem 作为服务代理（AudioSystem as Service Proxy）

AudioSystem 维持了与 AudioFlinger 和 AudioPolicyService 的单例连接。它提供了隐藏 Binder IPC 的静态方法：

```cpp
// AudioSystem.cpp, line 71-79
std::mutex AudioSystem::gMutex;
dynamic_policy_callback AudioSystem::gDynPolicyCallback = NULL;
record_config_callback AudioSystem::gRecordConfigCallback = NULL;
routing_callback AudioSystem::gRoutingCallback = NULL;
vol_range_init_req_callback
        AudioSystem::gVolRangeInitReqCallback = NULL;

std::mutex AudioSystem::gApsCallbackMutex;
std::mutex AudioSystem::gErrorCallbacksMutex;
std::set<audio_error_callback>
        AudioSystem::gAudioErrorCallbacks;
```

它还处理服务死亡通知，允许客户端在 audioserver 崩溃后通过重新建立连接并重新创建音轨来恢复。

### 15.9.8 VolumeShaper

原生和 Java AudioTrack 都支持 `VolumeShaper`，它提供了随时间平滑的音量过渡：

```mermaid
graph LR
    subgraph "VolumeShaper Configuration"
        Times["Times: [0.0, 0.5, 1.0]"]
        Volumes["Volumes: [0.0, 1.0, 0.0]"]
        Interpolation[LINEAR or CUBIC]
        Duration["Duration: 1000ms"]
    end

    subgraph "Application"
        VS[VolumeShaper]
    end

    subgraph "AudioFlinger"
        VH["VolumeHandler<br/>per-track"]
    end

    Times --> VS
    Volumes --> VS
    Interpolation --> VS
    Duration --> VS
    VS -->|apply| VH
    VH -->|modulates| Audio[Audio Data]
```

VolumeShaper 配置被发送到 AudioFlinger，并在混音循环中应用。这使应用无需修改音频数据即可实现平滑的淡入/淡出效果。

### 15.9.9 卸载播放（Offload Playback）

对于压缩音频（如MP3、AAC等），可以使用 `AUDIO_OUTPUT_FLAG_COMPRESS_OFFLOAD` 创建 AudioTrack。这将压缩数据直接发送到HAL进行硬件解码：

```mermaid
graph LR
    AT["AudioTrack<br/>compressed data"] -->|write| AF[OffloadThread]
    AF -->|compressed write| HAL["Audio HAL<br/>HW decoder"]
    HAL --> DAC[DAC]
```

优点：

- 播放期间CPU空闲（显著省电）
- 无软件解码开销
- 硬件精确的无缝播放

局限性：

- 通常一次只支持一个卸载流
- 格式支持有限（取决于硬件）
- 可能无法应用效果
- 初始启动延迟较高

### 15.9.10 直接播放（Direct Playback）

直接播放（`AUDIO_OUTPUT_FLAG_DIRECT`）将PCM数据绕过混音直接发送到HAL。这用于：

- 高解析度音频（24位/32位，高采样率）
- 多声道音频（5.1，7.1）
- 直通格式（Dolby，DTS）

DirectOutputThread 的逻辑比 MixerThread 更简单，因为它只处理单个音轨。

### 15.9.11 共享内存传输（Shared Memory Transfer）

客户端-服务器数据传输使用通过 Binder 映射的共享内存：

```mermaid
sequenceDiagram
    participant App as Application
    participant AT as AudioTrack
    participant Cblk as audio_track_cblk_t (shared memory)
    participant AF as AudioFlinger MixerThread

    App->>AT: write(buffer, size)
    AT->>Cblk: Copy data to shared buffer
    AT->>Cblk: Update write position
    AT->>Cblk: futex wake (if needed)

    Note over AF: Thread loop running
    AF->>Cblk: Read write position
    AF->>Cblk: Copy data from shared buffer
    AF->>Cblk: Update read position
    AF->>AF: Mix with other tracks
    AF->>AF: Write to HAL
```

只有在必要时（服务器正在等待数据时）才使用 futex 唤醒，这使得常规情况下的数据传输完全无锁。

### 15.9.12 音量与增益管理（Volume and Gain Management）

Android 音频系统中的音量流经多个阶段：

```mermaid
graph LR
    AV["App Volume<br/>AudioTrack.setVolume"] --> TV["Track Volume<br/>in AudioFlinger"]
    TV --> MV[Master Volume]
    SV["Stream Volume<br/>AudioPolicy"] --> MV
    MV --> HV[HAL Volume]
    HV --> HW[Hardware Gain]
```

每个阶段都可以独立应用增益。音轨音量通过共享内存控制块设置，并在混音期间应用。主音量和流音量由 AudioPolicyService 管理，并作为软件增益在 AudioFlinger 中应用。

---
## 15.10 调试与性能分析

### 15.10.1 音频系统属性

控制音频行为的关键系统属性：

| 属性 | 默认值 | 描述 |
|----------|---------|-------------|
| `ro.audio.flinger_standbytime_ms` | 3000 | 待机延迟 |
| `af.fast_track_multiplier` | 2 | 快速轨道缓冲区乘数 |
| `aaudio.mmap_policy` | 2 | MMAP（内存映射）使用策略 |
| `aaudio.mmap_exclusive_policy` | 2 | 独占 MMAP 策略 |
| `aaudio.hw_burst_min_usec` | varies | 最小 HAL（硬件抽象层）突发大小 |
| `audio.timestamp.corrected_input_device` | NONE | 时间戳校正 |

### 15.10.2 媒体指标

每个音频操作都会通过 MediaMetrics（媒体指标）系统记录指标：

```cpp
// AudioFlinger.cpp, line 337-340
    mediametrics::LogItem(mMetricsId)
        .set(AMEDIAMETRICS_PROP_EVENT,
             AMEDIAMETRICS_PROP_EVENT_VALUE_CTOR)
        .record();
```

查询指标：
```bash
adb shell dumpsys media.metrics --since 60
```

这将显示最近 60 秒内的所有音频事件，包括：

- 轨道创建/销毁
- 流打开/关闭
- 设备路由更改
- 效果启用/禁用
- 欠载/过载事件

### 15.10.3 Systrace 集成

AudioFlinger（音频投递器）使用 `ATRACE_TAG_AUDIO` 进行 systrace 集成：

```cpp
// AudioFlinger.cpp, line 20
#define ATRACE_TAG ATRACE_TAG_AUDIO
```

关键跟踪点：

- `AudioFlinger::createTrack` -- 轨道创建延迟
- `write` -- HAL 写入时长
- `underrun` -- 欠载检测
- `AudioTrack::write` -- 客户端写入计时

### 15.10.4 互斥量统计

AudioFlinger 使用 `audio_utils::mutex`，该互斥量会跟踪锁争用情况：

```cpp
// AudioFlinger.cpp, line 830-831
    writeStr(fd, audio_utils::mutex::all_stats_to_string());
    writeStr(fd, audio_utils::mutex::all_threads_to_string());
```

互斥量统计信息显示：

- 锁获取总次数
- 争用次数（线程必须等待的次数）
- 最大等待时间
- 当前持有者

### 15.10.5 常见音频问题

| 问题 | 症状 | 诊断 |
|-------|---------|-----------|
| 欠载 | 音频毛刺/咔嗒声 | 检查 `dumpsys` 中的欠载计数，增大缓冲区大小 |
| 高延迟 | 可察觉的延迟 | 检查 MMAP 是否可用，验证快速轨道使用情况 |
| 无音频 | 静音 | 检查 `dumpsys` 中的补丁，验证设备路由 |
| 失真 | 削波音频 | 检查音量级别，查找浮点溢出 |
| 回声 | 自我听觉 | 检查 AEC (回声消除) 效果是否附加到输入流 |
| 路由错误 | 扬声器错误 | 检查 AudioPolicy 路由规则 |

### 15.10.6 定时器队列

AudioFlinger 使用 TimerQueue 进行延迟操作：

```cpp
// AudioFlinger.cpp, line 362
    ALOGD("%s: TimerQueue %s", __func__,
            mTimerQueue->ready() ? "ready" : "uninitialized");
```

TimerQueue 的转储信息可在统计输出中获得：

```cpp
// AudioFlinger.cpp, line 1015-1016
        dprintf(fd, "\n ## BEGIN TimerQueue dump\n");
        dprintf(fd, "%s\n", mTimerQueue->toString().c_str());
```

### 15.10.7 电源管理器集成

AudioFlinger 通过 `AudioPowerManager` 与 Android 电源管理系统集成：

```cpp
// AudioFlinger.cpp, line 984-989
        dprintf(fd, "\n ## BEGIN power dump\n");
        char value[PROPERTY_VALUE_MAX];
        property_get("ro.build.display.id", value,
                     "Unknown build");
        std::string build(value);
        writeStr(fd, build + "\n");
        writeStr(fd, media::psh_utils::AudioPowerManager::
                getAudioPowerManager().toString());
```

电源管理器跟踪：

- 每个线程的唤醒锁获取和释放
- 用于电池归因的音频活动时长
- 实时线程的 CPU 频率请求
- 设备电源状态转变

### 15.10.8 TimeCheck 看门狗

AudioFlinger 使用 TimeCheck 作为 HAL 调用的看门狗：

```cpp
// AudioFlinger.cpp, line 826-827
    dprintf(fd, "\nTimeCheck:\n");
    writeStr(fd, mediautils::TimeCheck::toString());
```

TimeCheck 监控对 HAL 的 binder 调用。如果某个 HAL 调用耗时超过配置的超时时间，它会记录警告，并可能触发 HAL 重启，以防止整个音频系统挂起。

### 15.10.9 死锁检测

AudioFlinger 的转储系统可检测潜在的死锁：

```cpp
// AudioFlinger.cpp, line 110-112
constexpr auto kDeadlockedString =
        "AudioFlinger may be deadlocked\n"sv;
constexpr auto kHardwareLockedString =
        "Hardware lock is taken\n"sv;
constexpr auto kClientLockedString =
        "Client lock is taken\n"sv;
```

在转储期间，它使用 `FallibleLockGuard`，该守卫会尝试在不阻塞的情况下获取锁：

```cpp
// AudioFlinger.cpp, line 925-935
    {
        FallibleLockGuard l{hardwareMutex()};
        if (!l) writeStr(fd, kHardwareLockedString);
    }
    {
        FallibleLockGuard l{mutex()};
        if (!l) writeStr(fd, kDeadlockedString);
        {
            FallibleLockGuard ll{clientMutex()};
            if (!ll) writeStr(fd, kClientLockedString);
            dumpClients_ll(fd, parsedArgs.shouldDumpMem);
        }
```

如果在转储期间无法获取任何锁，它会报告此情况，但继续转储在没有该锁的情况下可用的任何状态。这确保了即使音频系统出现故障，`dumpsys` 也永远不会挂起。

### 15.10.10 内存泄漏检测

AudioFlinger 可以转储无法访问的内存，以进行泄漏检测：

```cpp
// AudioFlinger.cpp, line 1019-1024
    if (parsedArgs.shouldDumpMem) {
        dprintf(fd, "\n ## BEGIN memory dump \n");
        writeStr(fd, dumpMemoryAddresses(100 /* limit */));
        dprintf(fd, "\nDumping unreachable memory:\n");
        writeStr(fd, GetUnreachableMemoryString(
                true /* contents */, 100 /* limit */));
    }
```

这使用 `memunreachable` 库来查找仍分配但不再被引用的内存——这是内存泄漏的迹象。使用以下命令运行：

```bash
adb shell dumpsys media.audio_flinger --memory
```

### 15.10.11 电池归因

AudioFlinger 跟踪每个客户端 UID 的电池使用情况：

```cpp
// AudioFlinger.cpp, line 333
    BatteryNotifier::getInstance().noteResetAudio();
```

当音频轨道启动或停止时，电池归因即更新：

```cpp
// Threads.cpp, line 3546-3553
#ifdef ADD_BATTERY_DATA
    for (const auto& track : tracksToRemove) {
        if (track->isExternalTrack()) {
            addBatteryData(
                IMediaPlayerService::kBatteryDataAudioFlingerStop);
        }
    }
#endif
```

这使得系统能够准确地报告每个应用程序通过音频播放消耗了多少电量。

---
## 15.11 稳定的内存映射（MMAP）AIDL 接口（Android 17）

在 AAudio 的大部分历史中，MMAP 控制路径通过一个原始的 C++ 对象跨越 AudioFlinger 边界。AudioFlinger 向 AAudioService 提供一个 `sp<MmapStreamInterface>`，其虚方法（`createMmapBuffer()`、`createTrack()`、`start()`、`stop()`、`standby()`）在进程内被调用。这种方式之所以可行，是因为双方在 `audioserver` 内部链接了相同的 C++ ABI，但这将 MMAP 表面留在了稳定的、带版本控制的 Binder 世界之外，而其余音频栈已经迁移到了这个世界里。

Android 17 填补了这一空缺。MMAP 流现在通过一个稳定的 AIDL（Android 接口定义语言）Binder 接口 `IMmapStream` 来控制，该接口在 `frameworks/av/media/libaudioclient/aidl/android/media/IMmapStream.aidl` 中声明。旧的 C++ `MmapStreamInterface` 作为一个围绕新 Binder 代理的薄便利包装器得以保留，因此已经使用它的调用者可以继续编译，而实际的控制流量现在通过带版本控制的接口传递。

### 15.11.1 IMmapStream 接口

`IMmapStream` 是一个隐藏（`@hide`）的 Binder 接口，其方法反映了 MMAP 客户端驱动硬件流所需执行的操作：

```aidl
// IMmapStream.aidl
interface IMmapStream {
    MmapBufferInfo createMmapBuffer(in int minSizeFrames);
    MmapStreamPosition getMmapPosition();
    MmapObservablePosition getObservablePosition();
    MmapCreateTrackResponse createTrack(in AudioClient client,
                                        in AudioAttributes attr);
    void startTrack(in int portId);
    void stopTrack(in int portHandle);
    void releaseTrack(in int portId);
    void standby();
    void reportData(in byte[] buffer);
    void drain(long wakeUpNanos, boolean allowSoftWakeUp,
               out TimerQueueHandle handle);
    void activate(in TimerQueueHandle handle);
    void setPlaybackParameters(in AudioPlaybackRate rate);
    void getPlaybackParameters(out AudioPlaybackRate rate);
}
```

缓冲区的交接使用的是 parcelable 而非原始结构体。`createMmapBuffer()` 返回一个 `MmapBufferInfo`，其中将共享内存文件描述符作为 `ParcelFileDescriptor` 携带，因此内核缓冲区通过常规的 Binder FD 机制来传输和回收：

```aidl
// MmapBufferInfo.aidl
parcelable MmapBufferInfo {
    ParcelFileDescriptor sharedFd;
    int bufferSizeFrames;
    int burstSizeFrames;
    int flags;  // audio_mmap_buffer_flag
}
```

位置和轨道创建的结果同样是接口上的嵌套 parcelables（`MmapStreamPosition`、`MmapObservablePosition` 和 `MmapCreateTrackResponse`，后者返回分配的 `portId` 和线程的 `ioHandle`）。

### 15.11.2 获取流：openMmapStream

客户端不再接收裸 C++ 指针。它调用 `IAudioFlingerService.openMmapStream()`，该方法接受一个 `OpenMmapRequest` 并返回一个 `OpenMmapResponse`，其 `stream` 字段就是 `IMmapStream` Binder：

```aidl
// IAudioFlingerService.aidl, line 145
OpenMmapResponse openMmapStream(in OpenMmapRequest request);
```

```aidl
// OpenMmapResponse.aidl
parcelable OpenMmapResponse {
    AudioConfigBase config;
    int[] deviceIds;
    int sessionId;
    IMmapStream stream;   // the AIDL control interface
    int portId;
}
```

在 AudioFlinger 端，`openMmapStream()` 解析请求，打开或复用一个 `MmapThread`，并在返回之前将该线程包装在一个适配器中：

```cpp
// AudioFlinger.cpp, line 512-550 (abridged)
status_t AudioFlinger::openMmapStream(const media::OpenMmapRequest& request,
                                media::OpenMmapResponse* response) {
    // ... parse request into native types ...
    sp<media::IMmapStream> interface;
    audio_port_handle_t portId;
    status = openMmapStreamImpl(isOutput, attr, &config, client, &deviceIds,
                                &sessionId, callback, offloadInfoOrNull,
                                interface, &portId);
    // build the AIDL response (even on error, to permit retry)
    MmapStreamInterface::buildResponse(
        isOutput, config, deviceIds, sessionId, interface, portId, response);
    return status;
}
```

`openMmapStreamImpl()` 从选定的线程创建 Binder 对象：

```cpp
// AudioFlinger.cpp, line 649
interface = IAfMmapThread::createMmapStreamInterfaceAdapter(thread);
```

### 15.11.3 服务端适配器

将内部 `MmapThread` 转换为 Binder 对象的适配器是 `MmapThreadHandle`，它是 `BnMmapStream` 的子类。它通过强指针持有线程，并将每个 AIDL 调用转发到线程的 C++ 接口（`IAfMmapThread`），在途中进行 AIDL parcelables 与旧有原生类型之间的转换：

```cpp
// Threads.cpp, line 10378
class MmapThreadHandle : public media::BnMmapStream {
public:
    explicit MmapThreadHandle(const sp<IAfMmapThread>& thread);
    binder::Status createMmapBuffer(int32_t minSizeFrames,
            media::MmapBufferInfo* _aidl_return) final;
    binder::Status startTrack(int32_t portId) final;
    binder::Status stopTrack(int32_t portId) final;
    // ... remaining IMmapStream methods ...
private:
    const sp<IAfMmapThread> mThread;
};

// Threads.cpp, line 10409
sp<media::IMmapStream> IAfMmapThread::createMmapStreamInterfaceAdapter(
        const sp<IAfMmapThread>& mmapThread) {
    return sp<MmapThreadHandle>::make(mmapThread);
}
```

`createMmapBuffer()` 是这种转换工作最清晰的说明。原生 `MmapThread` 填充一个 `audio_mmap_buffer_info` 结构体；句柄将其字段复制到 `MmapBufferInfo` parcelable 中，并将共享内存 FD 通过 `dup()` 复制到 `ParcelFileDescriptor` 中，以便 Binder 可以拥有传输过程：

```cpp
// Threads.cpp, line 10427
binder::Status MmapThreadHandle::createMmapBuffer(
        int32_t minSizeFrames, media::MmapBufferInfo* _aidl_return) {
    struct audio_mmap_buffer_info info;
    const status_t status = mThread->createMmapBuffer(minSizeFrames, &info);
    if (status == NO_ERROR) {
        const int bufferFd = info.shared_memory_fd;
        _aidl_return->sharedFd.reset(binder::unique_fd(dup(bufferFd)));
        _aidl_return->bufferSizeFrames = info.buffer_size_frames;
        _aidl_return->burstSizeFrames = info.burst_size_frames;
        _aidl_return->flags = static_cast<int32_t>(info.flags);
    }
    return aidl_utils::binderStatusFromStatusT(status);
}
```

轨道方法在相反方向上执行同样的转换：`startTrack(int32_t portId)` 和 `stopTrack(int32_t portId)` 在调用线程之前将 AIDL 的 `int32_t` 转换回原生的 `audio_port_handle_t`。

### 15.11.4 客户端保持 MmapStreamInterface

AAudioService 端点无需重写。它仍然持有一个 `sp<MmapStreamInterface>`：

```cpp
// AAudioServiceEndpointMMAP.h, line 144
android::sp<android::MmapStreamInterface> mMmapStream GUARDED_BY(mMmapStreamLock);
```

在 Android 17 中，该 `MmapStreamInterface` 是围绕 `openMmapStream()` 返回的 `IMmapStream` Binder 代理构建的，并将其存储在一个 `const sp<media::IMmapStream> mStream` 成员中（`frameworks/av/media/libaudioclient/include/media/MmapStreamInterface.h`，第 248 行）。每个 C++ 调用——`createMmapBuffer()`、`createTrack()`、`startTrack()`、`stopTrack()`、`releaseTrack()`、`standby()`——现在都委托到 `mStream` 上的对应 Binder 方法。端点代码读起来与之前完全一样：

```cpp
// AAudioServiceEndpointMMAP.cpp, line 800
const status_t status = mMmapStream->createMmapBuffer(minSizeFrames,
                                                      &mMmapBufferinfo);
// AAudioServiceEndpointMMAP.cpp, line 402 / 421
mMmapStream->startTrack(clientHandle);
mMmapStream->stopTrack(clientHandle);
```

### 15.11.5 为什么这很重要

```mermaid
graph TB
    subgraph "Client side (AAudioService endpoint)"
        EP["AAudioServiceEndpointMMAP"]
        MSI["MmapStreamInterface<br/>C++ wrapper"]
        PROXY["BpMmapStream<br/>binder proxy"]
    end

    subgraph "Server side (AudioFlinger)"
        AF["AudioFlinger.openMmapStream()"]
        HANDLE["MmapThreadHandle<br/>BnMmapStream"]
        MT["MmapThread (IAfMmapThread)"]
    end

    EP --> MSI
    MSI --> PROXY
    PROXY -.->|"IMmapStream binder"| HANDLE
    AF -->|"createMmapStreamInterfaceAdapter()"| HANDLE
    HANDLE --> MT
    MT -->|HAL| HALOUT["Audio HAL"]
```

将 MMAP 控制移至与 `@VintfStability` 相邻的稳定 AIDL 表面，为音频团队带来了栈中其余部分已经享受的相同好处：一个带版本控制的、可自省的接口；能正确携带其 FD 生命周期的 parcelable 缓冲区描述符；以及未来将 MMAP 控制端点置于与调用者不同的进程中的选项。接口上的两个新控制方法——`drain()` 和 `activate()`，它们交换一个 `TimerQueueHandle`——还允许服务根据 AudioFlinger 的 `TimerQueue`（第 15.10.6 节）来调度客户端唤醒，而不是忙等，这是新的省电卸载 MMAP 模式协调其排空过程的方式。
## 15.12 音频管理的蓝牙 SCO（Android 17）

通过蓝牙传输的免提语音音频运行在 SCO（同步面向连接，synchronous connection-oriented）链路上，而非 A2DP 或 LE Audio 数据路径。在 Android 发展的大部分历史中，蓝牙协议栈决定何时建立和断开该 SCO 链路：应用调用 `AudioManager.startBluetoothSco()`，请求到达耳机配置文件（HFP，headset profile）服务，然后蓝牙协议栈打开链路，之后再通知音频框架。Android 17 颠倒了这种归属关系。现在，音频框架驱动 SCO 路由，就像它路由到扬声器或有线耳机一样，而 HFP 配置文件遵循音频框架的引导，而不是反过来。

### 15.12.1 通信设备模型

旧有 SCO 调用的替代方案是 `AudioManager` 上的通信设备 API：
`frameworks/base/media/java/android/media/AudioManager.java` 公开了
`setCommunicationDevice(AudioDeviceInfo)`、`clearCommunicationDevice()`、
`getCommunicationDevice()` 和 `getAvailableCommunicationDevices()`。一个希望在蓝牙耳机上进行通话音频的应用，会从可用列表中选择匹配的 `AudioDeviceInfo` 并调用 `setCommunicationDevice()`；框架会识别出这是一个 SCO 设备并建立链路。旧有的入口点已被弃用，推荐使用此接口：

| 已弃用的方法 | 替代方法 |
|-------------------|-------------|
| `startBluetoothSco()` | `setCommunicationDevice(AudioDeviceInfo)` |
| `startBluetoothScoVirtualCall()` | `setCommunicationDevice(AudioDeviceInfo)` |
| `stopBluetoothSco()` | `clearCommunicationDevice()` |
| `setBluetoothScoOn(boolean)` | `setCommunicationDevice(AudioDeviceInfo)` |
| `isBluetoothScoOn()` | `getCommunicationDevice()` |

这些方法上带有 `@deprecated` 的 javadoc 直接指明了其替代方法。已弃用的调用仍可继续工作：`AudioService` 将它们转发给 `AudioDeviceBroker.startBluetoothScoForClient()` / `stopBluetoothScoForClient()`，这些方法会将其转换为与 `setCommunicationDevice()` 所执行的相同的通信设备选择。

### 15.12.2 现在谁拥有 SCO

这一交接由 `AudioDeviceBroker` (`frameworks/base/services/core/java/com/android/server/audio/AudioDeviceBroker.java`) 中的一个单一标志控制：

```java
// This flag reflects both the overall feature flag and the Bluetooth
// stack property. Only when both are true does audio-managed SCO take
// effect.
private boolean mScoManagedByAudioEnabled;
```

只有当 `scoManagedByAudio()` 功能开关和 `bluetooth.sco.managed_by_audio` 系统属性都为真时，此标志才为真。当它被设置时，一个解析到 SCO 设备的通信设备选择会让 `AudioDeviceBroker` 调用 `BtHelper` 来自行启动或停止 SCO，而不是等待蓝牙协议栈报告链路状态。当此标志清零时，代理（broker）保留旧有路径，因此设备可以回退到旧的行为。HFP 配置文件读取相同的设置：
`packages/modules/Bluetooth/android/app/src/com/android/bluetooth/hfp/HeadsetService.java`
在启动时调用 `mNativeInterface.setIsScoManagedByAudio(...)` 并在其连接逻辑中检查 `isScoManagedByAudioEnabled()`，当新模式开启时，将 SCO 音频启动的决策权让给音频框架。`HeadsetService` 中一个字段的注释直接标记了这种新的依赖关系：设备可能会处于“等待音频框架启动 SCO”的状态。

### 15.12.3 下至 HAL

当音频框架决定 SCO 应该开启或关闭时，它通过音频 HAL 而不是通过蓝牙控制来配置链路。
`IBluetooth` 接口
(`hardware/interfaces/audio/aidl/android/hardware/audio/core/IBluetooth.aidl`)
携带了一个 `ScoConfig` 可打包对象和一个 `setScoConfig(ScoConfig)` 方法：

```java
@JavaDerive(toString=true) @VintfStability
parcelable ScoConfig {
    boolean isEnabled;
    int codec;  // one of the SCO_* constants from IBluetooth
    int btHeadsetNrec;
}

@JavaDerive(toString=true) @VintfStability
interface IBluetooth {
    // ...
    void setScoConfig(in ScoConfig config);
}
```

从框架参数到此调用的桥梁位于
`frameworks/av/media/libaudiohal/impl/DeviceHalAidl.cpp`，其
`filterAndUpdateBtScoParameters()` 方法读取旧有的 `BT_SCO`、`bt_headset_nrec` 和 `bt_wbs` 参数键，并将其转换为对 HAL 的 `setScoConfig()` 调用。`ScoConfig` 中未设置的字段将保持其当前值，因此框架可以仅翻转启用位或编解码器模式，而不影响其他部分。
结果是，SCO 路由现在流经与其他任何设备相同的链路：

```mermaid
sequenceDiagram
    participant App as 通话应用
    participant AM as AudioManager
    participant ADB as AudioDeviceBroker
    participant BtH as BtHelper
    participant HAL as 音频 HAL

    App->>AM: setCommunicationDevice(btScoDevice)
    AM->>ADB: 请求 SCO 设备
    ADB->>BtH: 检查 mScoManagedByAudioEnabled
    BtH-->>ADB: true
    ADB->>HAL: setScoConfig(enable=true)
    HAL-->>ADB: SCO 已启动
    ADB->>AM: onCommunicationDeviceChanged(btScoDevice)
    AM-->>App: 设备已连接
```

对于应用来说，实际变化很小：从 `startBluetoothSco()` / `setBluetoothScoOn()` 迁移到 `setCommunicationDevice()`，自通信设备 API 推出以来，后者一直是推荐的调用方式。架构层面的变化更大。SCO 不再是蓝牙配置文件拥有的一个特例；它是一个可路由的设备，由音频策略（audio policy）和音频 HAL 与扬声器、有线耳机以及 LE Audio 一同管理。

---
## 15.13 动手试试

### 练习 1：转储音频系统状态

使用 `dumpsys` 检查正在运行的音频系统：

```bash
# Dump AudioFlinger state
adb shell dumpsys media.audio_flinger

# Dump AudioPolicy state
adb shell dumpsys media.audio_policy

# Dump AAudio service state
adb shell dumpsys media.aaudio
```

在 AudioFlinger（音频 flinger）转储中需要关注的关键内容：

- **线程列表** -- 显示所有活跃的混音器（mixer）、直通（direct）和内存映射（mmap）线程。
- **音轨列表** -- 显示每个线程的所有活跃和非活跃音轨。
- **效果链** -- 显示附加到每个会话的效果。
- **补丁列表** -- 显示所有活跃的音频补丁。
- **FastMixer 状态** -- 显示快速音轨活动和时序统计信息。

### 练习 2：跟踪 AudioTrack 从 Java 到 HAL 的路径

1. 启用音频跟踪：
```bash
adb shell atrace --async_start -c -b 65536 audio
```

2. 在设备上播放一些音频。

3. 抓取跟踪信息：
```bash
adb shell atrace --async_stop -c -b 65536 audio > /tmp/audio_trace.txt
```

4. 在 Perfetto 或 systrace 中打开。查找：
   - `AudioTrack::write` -- 客户端写入
   - `MixerThread::threadLoop` -- 混音器循环
   - `FastMixer::onWork` -- 快速混音器循环
   - `threadLoop_write` 中的 ATRACE `write` -- HAL 写入

### 练习 3：观察 FastMixer

```bash
# Check if FastMixer is active
adb shell dumpsys media.audio_flinger | grep -A 20 "FastMixer"
```

转储显示：

- 快速音轨的数量
- 周期时间（最小值、最大值、平均值、标准差）
- 欠载（underrun）和过载（overrun）计数
- CPU 负载统计信息

### 练习 4：列出音频设备和补丁

```bash
# List audio ports
adb shell dumpsys media.audio_policy | grep -A 5 "Audio Ports"

# List audio patches
adb shell dumpsys media.audio_flinger | grep -A 20 "Patches"
```

每个补丁显示源端口和接收端口句柄、关联的线程，以及它是硬件补丁还是软件补丁。

### 练习 5：AAudio MMAP 检测

检查设备是否支持 MMAP：

```bash
# Check MMAP policy
adb shell dumpsys media.audio_flinger | grep -i mmap

# Check AAudio configuration
adb shell getprop aaudio.mmap_policy
adb shell getprop aaudio.mmap_exclusive_policy
```

值含义：

- `1` = 从不使用 MMAP
- `2` = 如果可用则使用 MMAP
- `3` = 始终使用 MMAP

### 练习 6：音频效果检查

```bash
# List available effects
adb shell dumpsys media.audio_flinger | grep -A 3 "Effect"

# List effects on a specific session
adb shell dumpsys media.audio_flinger | grep -B 2 -A 10 "EffectChain"
```

### 练习 7：构建和运行 AAudio CTS 测试

```bash
# Build AAudio tests
cd $ANDROID_BUILD_TOP
m cts -j$(nproc)

# Run AAudio tests
adb shell am instrument -w \
    android.media.aaudio.cts/android.support.test.runner.AndroidJUnitRunner
```

### 练习 8：监控声音剂量

```bash
# Check MEL (Measured Exposure Level) reporting
adb shell dumpsys media.audio_flinger | grep -A 10 "MelReporter"
```

MelReporter 跟踪所有输出流的累积声音暴露量。

### 练习 9：空间音频测试

```bash
# Check spatializer status
adb shell dumpsys media.audio_policy | grep -A 20 "Spatializer"

# Check head tracking status
adb shell dumpsys media.audio_policy | grep -i "head.tracking"
```

空间化器（spatializer）转储显示：

- 空间化是否已启用
- 当前头部追踪模式（STATIC、WORLD_RELATIVE、SCREEN_RELATIVE）
- 支持的通道掩码
- 连接的传感器信息

### 练习 10：编写一个最小的 AAudio 应用程序

创建一个简单的 AAudio 音调发生器：

```c
#include <aaudio/AAudio.h>
#include <math.h>

#define SAMPLE_RATE 48000
#define FREQUENCY 440.0

static double phase = 0.0;

aaudio_data_callback_result_t dataCallback(
        AAudioStream *stream,
        void *userData,
        void *audioData,
        int32_t numFrames) {
    float *output = (float *)audioData;
    double phaseIncrement = 2.0 * M_PI * FREQUENCY / SAMPLE_RATE;

    for (int i = 0; i < numFrames; i++) {
        output[i] = (float)sin(phase) * 0.3f;
        phase += phaseIncrement;
        if (phase >= 2.0 * M_PI) phase -= 2.0 * M_PI;
    }
    return AAUDIO_CALLBACK_RESULT_CONTINUE;
}

int main() {
    AAudioStreamBuilder *builder;
    AAudioStream *stream;

    AAudio_createStreamBuilder(&builder);
    AAudioStreamBuilder_setFormat(builder, AAUDIO_FORMAT_PCM_FLOAT);
    AAudioStreamBuilder_setChannelCount(builder, 1);
    AAudioStreamBuilder_setSampleRate(builder, SAMPLE_RATE);
    AAudioStreamBuilder_setPerformanceMode(builder,
            AAUDIO_PERFORMANCE_MODE_LOW_LATENCY);
    AAudioStreamBuilder_setDataCallback(builder,
            dataCallback, NULL);

    AAudioStreamBuilder_openStream(builder, &stream);
    AAudioStreamBuilder_delete(builder);

    AAudioStream_requestStart(stream);

    // Play for 5 seconds
    sleep(5);

    AAudioStream_requestStop(stream);
    AAudioStream_close(stream);
    return 0;
}
```

使用以下命令构建：
```makefile
# Android.bp
cc_binary {
    name: "aaudio_tone",
    srcs: ["aaudio_tone.c"],
    shared_libs: ["libaaudio"],
}
```

### 练习 11：检查音频策略配置

```bash
# Find the audio policy configuration file
adb shell find /vendor/etc -name "audio_policy_configuration*.xml" 2>/dev/null

# Read it
adb shell cat /vendor/etc/audio_policy_configuration.xml
```

该 XML 文件定义了：

- 音频模块（primary、a2dp、usb 等）
- 设备端口（扬声器、麦克风、耳机等）
- 混音端口（具有支持格式的输出和输入流）
- 音频路由（端口之间的连接）
- 默认音量曲线

### 练习 12：探索 AAudio FIFO

编写一个测量实际 AAudio FIFO 特性的程序：

```c
#include <aaudio/AAudio.h>
#include <stdio.h>

int main() {
    AAudioStreamBuilder *builder;
    AAudioStream *stream;

    AAudio_createStreamBuilder(&builder);
    AAudioStreamBuilder_setPerformanceMode(builder,
            AAUDIO_PERFORMANCE_MODE_LOW_LATENCY);
    AAudioStreamBuilder_setSharingMode(builder,
            AAUDIO_SHARING_MODE_EXCLUSIVE);
    AAudioStreamBuilder_setFormat(builder,
            AAUDIO_FORMAT_PCM_FLOAT);
    AAudioStreamBuilder_setChannelCount(builder, 2);
    AAudioStreamBuilder_openStream(builder, &stream);

    printf("Sample rate: %d\n",
            AAudioStream_getSampleRate(stream));
    printf("Frames per burst: %d\n",
            AAudioStream_getFramesPerBurst(stream));
    printf("Buffer capacity: %d frames\n",
            AAudioStream_getBufferCapacityInFrames(stream));
    printf("Buffer size: %d frames\n",
            AAudioStream_getBufferSizeInFrames(stream));
    printf("Sharing mode: %s\n",
            AAudioStream_getSharingMode(stream) ==
                AAUDIO_SHARING_MODE_EXCLUSIVE ?
                "EXCLUSIVE" : "SHARED");
    printf("Performance mode: %d\n",
            AAudioStream_getPerformanceMode(stream));
    printf("Direction: %s\n",
            AAudioStream_getDirection(stream) ==
                AAUDIO_DIRECTION_OUTPUT ?
                "OUTPUT" : "INPUT");

    AAudioStream_close(stream);
    AAudioStreamBuilder_delete(builder);
    return 0;
}
```

### 练习 13：监控效果链活动

```bash
# Watch effect chains in real-time
watch -n 1 'adb shell dumpsys media.audio_flinger \
    | grep -A 5 "EffectChain"'
```

播放音乐并观察：

- 哪些效果附加到了音乐会话
- 哪些效果在 OUTPUT_STAGE 会话上
- 空间化器效果是否活跃

### 练习 14：捕获音频策略决策

```bash
# Enable verbose audio policy logging
adb shell setprop log.tag.AudioPolicyService V
adb shell setprop log.tag.AudioPolicyManager V

# Watch the log for routing decisions
adb logcat -s AudioPolicyService:V AudioPolicyManager:V
```

现在插入耳机并观察：

- 设备连接事件
- 从扬声器切换到耳机的路由决策
- 音频补丁的创建
- 新设备的音量曲线调整

### 练习 15：测量音频往返延迟

使用内置的 OboeTester 应用或自行构建：

```bash
# Install OboeTester (from the Oboe repository)
adb install OboeTester.apk
```

在 OboeTester 中：

1. 选择“往返延迟（Round Trip Latency）”测试
2. 持握手机，使扬声器朝向麦克风
3. 点击“测试”
4. 应用测量音频从扬声器传到麦克风所需的时间

比较以下路径的结果：

- AAudio MMAP 独占模式
- AAudio 共享模式
- 传统 AudioTrack 路径
- 不同的缓冲区大小

### 练习 16：观察线程调度

```bash
# Check audio thread priorities
adb shell ps -eT | grep audio

# Check real-time priorities
adb shell cat /proc/$(adb shell pidof audioserver)/task/*/sched | head -60
```

音频线程通常运行在：

- MixerThread：SCHED_FIFO 优先级 2
- FastMixer：SCHED_FIFO 优先级 3
- FastCapture：SCHED_FIFO 优先级 3
- AAudioService 线程：SCHED_FIFO 优先级 2

### 练习 17：检查 AIDL Audio HAL

在具有 AIDL Audio HAL 的设备上：

```bash
# Check if AIDL HAL is running
adb shell service list | grep audio

# Dump HAL state
adb shell dumpsys media.audio_flinger --hal

# List available audio ports from HAL
adb shell dumpsys media.audio_flinger | grep -A 2 "Audio port"
```

### 练习 18：头部追踪调试

```bash
# Check head tracking sensor status
adb shell dumpsys media.audio_policy | grep -i sensor

# Check pose data
adb shell dumpsys media.audio_policy | \
    grep -A 30 "HeadTrackingProcessor"
```

转储显示：

- 当前的头部到舞台位姿（旋转四元数 + 平移）
- 活跃的追踪模式
- 静止检测器状态
- 速率限制器状态
- 最近的重新居中历史记录

### 练习 19：监控 MMAP 流健康状况

```bash
# Check active MMAP streams
adb shell dumpsys media.aaudio | grep -A 10 "MMAP"

# Check endpoint state
adb shell dumpsys media.aaudio | \
    grep -A 20 "AAudioServiceEndpoint"
```

查找：

- 活跃 MMAP 端点的数量
- 硬件时间戳偏移量
- 帧传输计数
- 共享内存文件描述符

### 练习 20：Audio HAL 延迟模式

```bash
# Check supported latency modes
adb shell dumpsys media.audio_flinger | \
    grep -i "latency.mode"

# Check current latency mode
adb shell dumpsys media.audio_flinger | \
    grep -A 5 "SpatializerThread"
```

支持空间音频的设备可能显示：

- `AUDIO_LATENCY_MODE_FREE` -- 无延迟约束
- `AUDIO_LATENCY_MODE_LOW` -- 用于头部追踪的低延迟
## 摘要

Android 音频系统是系统工程的一项杰作，它成功平衡了相互冲突的需求：游戏和专业音频所需的低延迟、音乐播放所需的能效、多样化硬件配置所需的灵活性，以及实时头部追踪带来的空间音频复杂性。

使其得以运转的关键架构决策：

1. **共享内存（Shared Memory）数据路径** —— 音频数据从不需要跨 Binder 传递。基于 futex 信号机制的 `audio_track_cblk_t` 控制块在应用与 AudioFlinger 之间提供了零拷贝（zero-copy）、近乎零延迟的传输。

2. **双混音器（Dual Mixer）架构** —— 普通的 MixerThread 处理带有效果处理和重采样的常见场景，而 FastMixer 则为延迟关键型音轨提供了一条专有的、SCHED_FIFO 优先级为 3 的路径。

3. **MMAP 零拷贝路径** —— AAudio 的 MMAP 模式将 HAL 缓冲区直接映射到应用程序，完全绕过 AudioFlinger，从而实现低于 2ms 的延迟。

4. **策略/机制分离（Policy/Mechanism Separation）** —— AudioFlinger 处理音频数据（"机制"），而 AudioPolicyService 处理路由决策（"策略"）。这使得热路径保持简单，并将复杂性转移至控制路径。

5. **分层的 HAL 接口** —— AIDL Audio HAL 在硬件之上提供了清晰的抽象，其 IModule/IStream 模型支持从简单编解码器到具有 MMAP 支持的复杂 DSP 链的各种场景。

我们检视的源文件总计超过 50,000 行 C++ 代码，体现了整个 Android 平台中部分对性能最关键的代码。无论从事音频硬件集成、音频应用性能优化，还是音频框架开发，理解这一架构都至关重要。

### 源文件参考

下表列出了本章检视的主要源文件及其位置和大小：

| 文件 | 路径（相对于 AOSP 根目录） | 行数 |
|------|---------------------------|--------|
| AudioFlinger.cpp | `frameworks/av/services/audioflinger/AudioFlinger.cpp` | 5,288 |
| AudioFlinger.h | `frameworks/av/services/audioflinger/AudioFlinger.h` | 838 |
| Threads.cpp | `frameworks/av/services/audioflinger/Threads.cpp` | 12,053 |
| Threads.h | `frameworks/av/services/audioflinger/Threads.h` | 2,573 |
| Tracks.cpp | `frameworks/av/services/audioflinger/Tracks.cpp` | 4,057 |
| Effects.cpp | `frameworks/av/services/audioflinger/Effects.cpp` | 3,898 |
| PatchPanel.cpp | `frameworks/av/services/audioflinger/PatchPanel.cpp` | 1,085 |
| FastMixer.cpp | `frameworks/av/services/audioflinger/fastpath/FastMixer.cpp` | 517 |
| IAfThread.h | `frameworks/av/services/audioflinger/IAfThread.h` | 738 |
| AudioPolicyService.cpp | `frameworks/av/services/audiopolicy/service/AudioPolicyService.cpp` | 2,759 |
| AudioPolicyInterface.h | `frameworks/av/services/audiopolicy/AudioPolicyInterface.h` | 782 |
| Spatializer.cpp | `frameworks/av/services/audiopolicy/service/Spatializer.cpp` | 1,339 |
| AudioStream.cpp | `frameworks/av/media/libaaudio/src/core/AudioStream.cpp` | 880 |
| FifoBuffer.cpp | `frameworks/av/media/libaaudio/src/fifo/FifoBuffer.cpp` | 224 |
| AAudioService.cpp | `frameworks/av/services/oboeservice/AAudioService.cpp` | 527 |
| AAudioServiceEndpointMMAP.cpp | `frameworks/av/services/oboeservice/AAudioServiceEndpointMMAP.cpp` | 879 |
| IMmapStream.aidl | `frameworks/av/media/libaudioclient/aidl/android/media/IMmapStream.aidl` | 17 中新增 |
| HeadTrackingProcessor.cpp | `frameworks/av/media/libheadtracking/HeadTrackingProcessor.cpp` | 262 |
| SensorPoseProvider.cpp | `frameworks/av/media/libheadtracking/SensorPoseProvider.cpp` | 446 |
| AudioTrack.cpp | `frameworks/av/media/libaudioclient/AudioTrack.cpp` | 3,960 |
| AudioRecord.cpp | `frameworks/av/media/libaudioclient/AudioRecord.cpp` | 1,891 |
| AudioSystem.cpp | `frameworks/av/media/libaudioclient/AudioSystem.cpp` | 3,269 |
| AudioTrack.java | `frameworks/base/media/java/android/media/AudioTrack.java` | 4,971 |
| Spatializer.java | `frameworks/base/media/java/android/media/Spatializer.java` | 1,121 |
| SpatializerHelper.java | `frameworks/base/services/core/java/com/android/server/audio/SpatializerHelper.java` | 1,807 |
| IModule.aidl | `hardware/interfaces/audio/aidl/android/hardware/audio/core/IModule.aidl` | ~600 |

### 关键概念词汇表

| 术语 | 定义 |
|------|-----------|
| **cblk** | `audio_track_cblk_t` —— AudioTrack 客户端与 AudioFlinger 服务端之间的共享内存控制块 |
| **快速音轨（Fast track）** | 绕过普通混音器，直接送至 FastMixer 以获得更低延迟的音轨 |
| **MMAP** | 内存映射音频（Memory-Mapped Audio）—— 将 HAL 缓冲区映射到客户端地址空间的零拷贝路径 |
| **NBAIO** | 非阻塞音频 I/O（Non-Blocking Audio I/O）—— 混音器线程与 FastMixer 之间使用的内部 I/O 抽象 |
| **MonoPipe** | 单一读、单一写的 FIFO，用于将 MixerThread 连接到 FastMixer |
| **Patch（音频路由补丁）** | HAL 中 source 端口和 sink 端口之间的音频路由连接 |
| **Session（会话）** | 一个唯一标识符，用于归类相关的音频流和效果 |
| **Effect chain（效果链）** | 应用于特定会话的一组有序音频效果 |
| **Offload（卸载）** | 对压缩音频进行硬件加速解码 |
| **Direct（直通）** | 未经软件混音直接通往 HAL 的单条流路径 |
| **Burst（突发周期）** | 在每个 HAL 读/写周期中处理的帧数 |
| **Standby（待机）** | 释放 HAL 流以节约功耗的状态 |
| **MEL** | 测量暴露等级（Measured Exposure Level）—— 用于听力保护的累积声剂量 |
| **Spatializer（空间化器）** | 将多声道转换为带头部追踪的双耳信号的 3D 音频渲染器 |
| **Head-to-Stage Pose（头部到声场位姿）** | 从听者头部到虚拟扬声器舞台的 3D 旋转/平移 |
| **FMQ** | 快速消息队列（Fast Message Queue）—— 用于 AIDL HAL 中零拷贝数据传输的共享内存队列 |

### 架构决策记录

| 决策 | 理由 | 权衡 |
|----------|-----------|-----------|
| 数据使用共享内存 | 零拷贝，最低延迟 | cblk 同步的复杂性 |
| FastMixer 运行于 SCHED_FIFO 3 | 确保低延迟混音 | 比大多数应用优先级更高 |
| MMAP 绕过 AudioFlinger | 可实现低于 2ms 延迟 | 无软件混音或效果 |
| 双引擎（默认/可配置） | 简单的默认选项，为 OEM 提供灵活性 | 需维护两条代码路径 |
| AIDL HAL 迁移 | 类型安全，支持版本管理 | 需与 HIDL 支持共存的转换期 |
| 头部追踪置于独立库 | 可复用，可测试 | 位姿数据需额外 IPC |
| 效果优先级系统 | 多个客户端可共享效果 | 句柄管理复杂 |
| 基于 VolumeShaper 的逐流音量调节 | 平滑过渡，逐应用控制 | 需调试多个音量处理阶段 |

### 扩展阅读

要更深入地探索本章涵盖的主题，以下 AOSP 目录中包含了额外的源代码和文档：

**AudioFlinger 内部实现：**
```
frameworks/av/services/audioflinger/afutils/     -- Utility classes
frameworks/av/services/audioflinger/datapath/    -- Data path helpers
frameworks/av/services/audioflinger/fastpath/    -- Fast mixer/capture
frameworks/av/services/audioflinger/sounddose/   -- Sound dose monitoring
frameworks/av/services/audioflinger/timing/      -- Timing utilities
```

**音频策略（Audio Policy）实现：**
```
frameworks/av/services/audiopolicy/managerdefault/  -- Default APM
frameworks/av/services/audiopolicy/common/          -- Common utilities
frameworks/av/services/audiopolicy/config/          -- Configuration parser
frameworks/av/services/audiopolicy/engine/          -- Engine interface
```

**音频实用工具：**
```
system/media/audio_utils/      -- Audio math, format conversion
system/media/audio/            -- Audio type definitions
frameworks/av/media/libnbaio/  -- Non-blocking audio I/O
frameworks/av/media/libmedia/  -- Media framework utilities
```

**音频 HAL 实现：**
```
hardware/interfaces/audio/aidl/default/  -- Reference AIDL HAL
hardware/interfaces/audio/common/        -- Common HAL types
hardware/interfaces/audio/effect/        -- Effect HAL types
```

**测试：**
```
frameworks/av/services/audioflinger/TEST_MAPPING
frameworks/av/media/libaaudio/tests/
frameworks/av/services/oboeservice/TEST_MAPPING
cts/tests/tests/media/audio/
```

音频系统随着每个 Android 版本不断演进。近期新增的功能包括 AIDL Audio HAL 迁移、MMAP PCM 卸载支持、在 Android 17 中将 MMAP 流控制迁移至稳定的 AIDL `IMmapStream` 接口（第 15.11 节）、支持多头部追踪器的改进空间音频、用于合规听力保护的声剂量监测，以及用于音频源分离的 Eraser 效果。然而，其核心架构依然非常稳定——AudioFlinger 混音循环、共享内存数据路径以及策略/机制分离，已经过超过 15 年 Android 版本的验证。