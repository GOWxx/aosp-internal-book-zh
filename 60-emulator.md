# 第60章：模拟器架构

Android模拟器是AOSP（Android开放源代码项目）生态系统中最重要的开发者工具之一。它不仅仅是一个简单的模拟器，而是一个完整的系统级虚拟机，在修改后的QEMU（Quick Emulator）管理程序内运行生产版Android系统镜像，通过Linux上的KVM（内核虚拟机）以及其他平台上的HAXM（硬件加速执行管理器）/管理程序框架实现硬件加速。本章将深入剖析模拟器——包括QEMU执行引擎、Goldfish和Ranchu虚拟硬件平台、将虚拟设备桥接到模拟器主机的客户侧HAL（硬件抽象层）实现、面向云的Cuttlefish替代方案，以及丰富的面向开发者功能（快照、多屏显示、折叠屏模拟）——正是这些功能使模拟器不可或缺。

支撑模拟器的设备树位于AOSP源代码中的 `device/generic/goldfish/` 目录下。另一个虚拟设备平台Cuttlefish位于 `device/google/cuttlefish/` 目录下。这两个目录合起来包含了数十万行C++代码、Shell脚本、SELinux（安全增强的Linux）策略以及Makefile配置，它们定义了在没有物理硬件的情况下“一台Android设备”的含义。
## 60.1 模拟器架构概述

### 60.1.1 软件栈

Android 模拟器基于 QEMU（一款开源机器模拟器和虚拟化器）的自定义分支构建。当开发者在命令行输入 `emulator` 时，以下分层架构开始运作：

```
Host machine (Linux/macOS/Windows)
  |
  +-- Android Emulator binary (emulator, qemu-system-*)
       |
       +-- QEMU core (TCG for software emulation, or KVM/HAXM for HW accel)
       |    |
       |    +-- Virtual CPU (vCPU) executing ARM/x86/RISC-V instructions
       |    +-- Virtual memory management (shadow page tables / EPT)
       |    +-- Interrupt controller (GICv2/v3 for ARM, IOAPIC for x86)
       |
       +-- Goldfish/Ranchu virtual hardware
       |    +-- goldfish-pipe: host<->guest communication channel
       |    +-- virtio-gpu: GPU passthrough / host rendering
       |    +-- virtio-net: virtual networking
       |    +-- virtio-input: touch, keyboard, sensors
       |    +-- virtio-blk: block device emulation
       |    +-- virtio-console: serial/console ports
       |
       +-- Emulator UI / gRPC control interface
            +-- Skin rendering, Extended Controls
            +-- Snapshot management
            +-- Location / Telephony / Battery simulation
```

### 60.1.2 执行模式

模拟器支持两种基本执行模式：

1. **KVM 加速模式（KVM-accelerated mode）**（Linux）：客户代码通过基于内核的虚拟机（Kernel-based Virtual Machine，KVM）模块在宿主机 CPU 上原生运行。这是最快的模式，当客户机与宿主机架构相同（x86 客户端运行在 x86 宿主机上，或 ARM 客户端运行在 ARM 宿主机上）时，始终优先采用。使用 KVM 时，大多数客户指令以接近原生速度执行，只有特权操作（I/O、页表操作）会陷入模拟器进行处理。

2. **软件翻译模式（Software translation mode）**（TCG）：QEMU 的微型代码生成器（Tiny Code Generator，TCG）将客户指令实时翻译为宿主机指令。当架构不匹配时（例如在 x86 宿主机上运行 ARM 客户镜像）使用此模式。虽然比 KVM 慢得多，但 TCG 支持跨架构开发。

在 macOS 上，Apple 的 Hypervisor Framework 替代了 KVM；在 Windows 上，Intel HAXM（硬件加速执行管理器，Hardware Accelerated Execution Manager）或 Windows Hypervisor Platform（WHPX）发挥相同作用。

### 60.1.3 高级数据流

```mermaid
graph TB
    subgraph "Host Machine"
        EMU["Android Emulator<br/>(QEMU fork)"]
        KVM["KVM / HAXM / HVF"]
        HOSTGPU["Host GPU Driver"]
        UI["Emulator UI / gRPC"]
    end

    subgraph "Guest (Android)"
        KERNEL["Linux Kernel<br/>(Ranchu)"]
        GOLDFISH["Goldfish Virtual Devices"]
        HAL["HAL Implementations<br/>(ranchu)"]
        FRAMEWORK["Android Framework"]
        APP["Applications"]
    end

    APP --> FRAMEWORK
    FRAMEWORK --> HAL
    HAL --> GOLDFISH
    GOLDFISH --> KERNEL
    KERNEL -->|"vCPU execution"| KVM
    KVM --> EMU
    KERNEL -->|"I/O traps"| EMU
    EMU -->|"GPU commands"| HOSTGPU
    EMU --> UI

    style KVM fill:#e1f5fe
    style EMU fill:#fff3e0
    style KERNEL fill:#e8f5e9
```

关键见解在于：模拟器并非"模拟"Android，而是_运行_ Android。其内核是真实的 Linux 内核，用户空间与物理设备上搭载的系统镜像相同（或非常接近）。模拟器的工作是提供这套真实软件所期望找到的虚拟硬件。

### 60.1.4 关键源目录

| 目录 | 用途 |
|-----------|---------|
| `device/generic/goldfish/` | Goldfish 虚拟设备定义、HAL、init 脚本 |
| `device/google/cuttlefish/` | Cuttlefish 虚拟设备定义 |
| `device/generic/goldfish/hals/` | 硬件抽象层实现 |
| `device/generic/goldfish/init/` | 模拟器启动的 Init RC 脚本 |
| `device/generic/goldfish/sepolicy/` | 模拟器特定域的 SELinux 策略 |
| `device/generic/goldfish/board/` | 板级配置（特定于架构） |
| `device/generic/goldfish/product/` | 产品配置 makefile |

### 60.1.5 产品配置

模拟器定义了若干产品目标，列于 `device/generic/goldfish/AndroidProducts.mk` 中：

```makefile
# Source: device/generic/goldfish/AndroidProducts.mk
PRODUCT_MAKEFILES := \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone16k_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_x86_64_minigbm.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_x86_64_riscv64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_tablet_arm64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_tablet_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_arm64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_arm64_minigbm.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone16k_arm64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_phone64_arm64_riscv64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_slim_x86_64.mk \
    $(LOCAL_DIR)/64bitonly/product/sdk_slim_arm64.mk
```

这些目标覆盖了 x86_64、ARM64 和 RISC-V 架构，以及专有形态（手机、平板、slim）和图形后端（标准版 vs. minigbm）。

---
## 60.2 金鱼（Goldfish）设备平台

「金鱼（Goldfish）」是 Android 模拟器的原始虚拟硬件平台。这个名称指的是 QEMU 向客户内核呈现的一组虚拟设备（定时器、中断控制器、I/O 总线等）。随着时间的推移，金鱼（Goldfish）发生了重大演变——在现代「兰楚（Ranchu）」平台中，大部分原始的自定义金鱼（Goldfish）设备已被标准的 virtio 设备取代，但该名称在 AOSP 源代码树中仍然沿用。

### 60.2.1 产品配置层次结构

金鱼（Goldfish）产品配置遵循分层继承模式：

```mermaid
graph TD
    PHONE["phone.mk"] --> HANDHELD["handheld.mk"]
    PHONE --> BASE_PHONE["base_phone.mk"]
    HANDHELD --> BASE_HANDHELD["base_handheld.mk"]
    HANDHELD --> GENERIC_SYSTEM["generic_system.mk"]
    HANDHELD --> HANDHELD_SYSTEM_EXT["handheld_system_ext.mk"]
    HANDHELD --> AOSP_PRODUCT["aosp_product.mk"]
    BASE_HANDHELD --> GENERIC["generic.mk"]
    GENERIC --> VERSIONS["versions.mk"]
    TABLET["tablet.mk"] --> HANDHELD
    SLIM["slim_handheld.mk"] --> GENERIC

    style PHONE fill:#ffecb3
    style GENERIC fill:#c8e6c9
```

根配置文件是 `device/generic/goldfish/product/generic.mk`，它建立了核心模拟器设备。其内容如下：

```makefile
# Source: device/generic/goldfish/product/generic.mk (selected lines)
PRODUCT_VENDOR_PROPERTIES += \
    ro.hardware.power=ranchu \
    ro.kernel.qemu=1 \
    ro.soc.manufacturer=AOSP \
    ro.soc.model=ranchu \
```

属性 `ro.kernel.qemu=1` 是一个众所周知的标记，框架用它来检测当前是否运行在模拟器内。SoC 模型报告为「ranchu」——即模拟器虚拟平台的现代代号。

### 60.2.2 板级配置

板级配置位于 `device/generic/goldfish/board/` 目录下。每种架构变体都有其自己的目录：

| 目录 | 架构 |
|-----------|-------------|
| `board/emu64x/` | x86_64 |
| `board/emu64a/` | ARM64 |
| `board/emu64xr/` | x86_64 + RISC-V（原生桥接） |
| `board/emu64ar/` | ARM64 + RISC-V（原生桥接） |
| `board/emu64x16k/` | x86_64，16KB 页 |
| `board/emu64a16k/` | ARM64，16KB 页 |

所有这些目录都继承自 `board/BoardConfigCommon.mk`，其中建立了共享的板级设置：

```makefile
# Source: device/generic/goldfish/board/BoardConfigCommon.mk (key excerpts)
TARGET_BOOTLOADER_BOARD_NAME := goldfish_$(TARGET_ARCH)

# Build OpenGLES emulation guest and host libraries
BUILD_EMULATOR_OPENGL := true
BUILD_QEMU_IMAGES := true
USE_OPENGL_RENDERER := true

# Emulator doesn't support sparse image format.
TARGET_USERIMAGES_SPARSE_EXT_DISABLED := true

# emulator is Non-A/B device
AB_OTA_UPDATER := none

# emulator needs super.img
BOARD_BUILD_SUPER_IMAGE_BY_DEFAULT := true

# 8G + 8M
BOARD_SUPER_PARTITION_SIZE ?= 8598323200
BOARD_SUPER_PARTITION_GROUPS := emulator_dynamic_partitions
```

关键要点：

- 模拟器使用带有动态分区的**超级分区（super partition）**，与现代物理设备保持一致。

- 它是一个**非 A/B 设备**（无无缝 OTA 双分区）。
- 同时为客体和主机构建 OpenGL ES 仿真库。
- WiFi 子系统使用 `NL80211` 及 `mac80211_hwsim` 内核模块来模拟无线网络接口。

### 60.2.3 HAL 实现

金鱼（Goldfish）设备平台的核心是其 HAL（硬件抽象层）实现集合。这些实现位于 `device/generic/goldfish/hals/` 目录下，提供了 Android 硬件接口与模拟器虚拟设备之间的桥梁。

```mermaid
graph LR
    subgraph "Android Framework"
        AF_AUDIO["AudioFlinger"]
        AF_CAMERA["CameraService"]
        AF_SENSORS["SensorService"]
        AF_GNSS["LocationManager"]
        AF_RADIO["RIL"]
        AF_FP["FingerprintManager"]
        AF_GFX["SurfaceFlinger"]
    end

    subgraph "Goldfish HALs"
        HAL_AUDIO["audio@7.1-impl.ranchu"]
        HAL_CAMERA["camera.provider.ranchu"]
        HAL_SENSORS["sensors@2.1-impl.ranchu"]
        HAL_GNSS["gnss-service.ranchu"]
        HAL_RADIO["radio-service.ranchu"]
        HAL_FP["fingerprint-service.ranchu"]
        HAL_GFX["graphics.composer3-service.ranchu"]
        HAL_GRALLOC["graphics.allocator-service.ranchu"]
    end

    subgraph "QEMU / Host"
        QEMU_AUDIO["Host Audio"]
        QEMU_CAMERA["Host Camera / Scene"]
        QEMU_SENSORS["Emulator Sensors"]
        QEMU_GPS["Emulator GPS"]
        QEMU_MODEM["Modem Simulator"]
        QEMU_FP["Fingerprint Sim"]
        QEMU_GPU["Host GPU / SwiftShader"]
    end

    AF_AUDIO --> HAL_AUDIO --> QEMU_AUDIO
    AF_CAMERA --> HAL_CAMERA --> QEMU_CAMERA
    AF_SENSORS --> HAL_SENSORS --> QEMU_SENSORS
    AF_GNSS --> HAL_GNSS --> QEMU_GPS
    AF_RADIO --> HAL_RADIO --> QEMU_MODEM
    AF_FP --> HAL_FP --> QEMU_FP
    AF_GFX --> HAL_GFX --> QEMU_GPU
    AF_GFX --> HAL_GRALLOC --> QEMU_GPU

    style HAL_AUDIO fill:#e8f5e9
    style HAL_CAMERA fill:#e8f5e9
    style HAL_SENSORS fill:#e8f5e9
    style HAL_GNSS fill:#e8f5e9
    style HAL_RADIO fill:#e8f5e9
    style HAL_FP fill:#e8f5e9
    style HAL_GFX fill:#e8f5e9
    style HAL_GRALLOC fill:#e8f5e9
```

#### 60.2.3.1 音频 HAL

**位置：**`device/generic/goldfish/hals/audio/`

音频 HAL 实现了 `android.hardware.audio@7.1`。它使用 TinyALSA 与 QEMU 提供的虚拟声卡进行交互。该实现包括：

- `primary_device.cpp`——主音频设备，负责音量控制、麦克风静音以及流创建。

- `stream_out.cpp` / `stream_in.cpp`——输出和输入流实现。

- `talsa.cpp`——TinyALSA 封装层。
- `device_port_sink.cpp` / `device_port_source.cpp`——用于音频路由的端口抽象。

来自 `device/generic/goldfish/hals/audio/primary_device.cpp`：

```cpp
// Source: device/generic/goldfish/hals/audio/primary_device.cpp
constexpr size_t kInBufferDurationMs = 15;
constexpr size_t kOutBufferDurationMs = 22;

Device::Device() {}

Return<Result> Device::initCheck() {
    return Result::OK;
}

Return<Result> Device::setMasterVolume(float volume) {
    if (isnan(volume) || volume < 0 || volume > 1.0) {
        return FAILURE(Result::INVALID_ARGUMENTS);
    }

    mMasterVolume = volume;
    updateOutputStreamVolume(mMasterMute ? 0.0f : volume);
    return Result::OK;
}
```

音频延迟配置在产品 makefile 中设置：

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_VENDOR_PROPERTIES += \
    ro.hardware.audio.tinyalsa.period_count=4 \
    ro.hardware.audio.tinyalsa.period_size_multiplier=2 \
    ro.hardware.audio.tinyalsa.host_latency_ms=80 \
```

80ms 的主机延迟高于物理设备（物理设备目标为 5-20ms），因为音频数据必须经过 QEMU 的虚拟声卡以及主机的音频子系统。

#### 60.2.3.2 相机 HAL

**位置：**`device/generic/goldfish/hals/camera/`

相机 HAL 实现了 AIDL 相机提供者接口。它支持多种相机源：

- **QEMU 相机**（`BaseQemuCamera`、`GasQemuCamera`、`MinigbmQemuCamera`）——由主机的摄像头或虚拟场景提供支持，通过 QEMU 的管道机制进行通信。

- **虚拟旋转相机（FakeRotatingCamera）**——合成测试相机，用于渲染旋转的 3D 图案。

与 QEMU 主机的通信通过 `qemu_channel` 抽象进行。来自 `device/generic/goldfish/hals/camera/qemu_channel.cpp`：

```cpp
// Source: device/generic/goldfish/hals/camera/qemu_channel.cpp
const char kServiceName[] = "camera";

base::unique_fd qemuOpenChannel() {
    return base::unique_fd(qemud_channel_open(kServiceName));
}

int qemuRunQuery(const int fd,
                 const char* const query,
                 const size_t querySize,
                 std::vector<uint8_t>* result) {
    int e = qemu_pipe_write_fully(fd, query, querySize);
    if (e < 0) {
        return FAILURE(e);
    }

    std::vector<uint8_t> reply;
    e = qemuReceiveMessage(fd, &reply);
    if (e < 0) {
        return e;
    }
    // ... parse ok/ko response ...
}
```

相机提供者使用带有前缀 `device@1.1/internal/` 的 ID 方案：

```cpp
// Source: device/generic/goldfish/hals/camera/CameraProvider.cpp
constexpr char kCameraIdPrefix[] = "device@1.1/internal/";

std::string getLogicalCameraId(const int index) {
    char buf[sizeof(kCameraIdPrefix) + 8];
    snprintf(buf, sizeof(buf), "%s%d", kCameraIdPrefix, index);
    return buf;
}
```

#### 60.2.3.3 传感器（Sensors）HAL

**位置：**`device/generic/goldfish/hals/sensors/`

传感器（Sensors）HAL 是模拟器如何虚拟化硬件的最具启发性的示例之一。它使用 QEMU 的传感器协议实现了 `android.hardware.sensors@2.1`。

**传感器列表：**所有模拟传感器的完整列表定义在 `device/generic/goldfish/hals/sensors/sensor_list.cpp` 中：

```cpp
// Source: device/generic/goldfish/hals/sensors/sensor_list.cpp
const char* const kQemuSensorName[] = {
    "acceleration",
    "gyroscope",
    "magnetic-field",
    "orientation",
    "temperature",
    "proximity",
    "light",
    "pressure",
    "humidity",
    "magnetic-field-uncalibrated",
    "gyroscope-uncalibrated",
    "hinge-angle0",
    "hinge-angle1",
    "hinge-angle2",
    "heart-rate",
    "rgbc-light",
    "wrist-tilt",
    "acceleration-uncalibrated",
    "heading",
    "low-latency-off-body-detect",
};
```

这为我们提供了 20 个虚拟传感器，包括：

| 传感器 | 类型 | 报告模式 |
|--------|------|---------------|
| 加速度计（Accelerometer） | `ACCELEROMETER` | 连续（Continuous） |
| 陀螺仪（Gyroscope） | `GYROSCOPE` | 连续（Continuous） |
| 磁场（Magnetic field） | `MAGNETIC_FIELD` | 连续（Continuous） |
| 方向（Orientation） | `ORIENTATION` | 连续（Continuous） |
| 温度（Temperature） | `AMBIENT_TEMPERATURE` | 变化时（On-change） |
| 距离（Proximity） | `PROXIMITY` | 变化时 + 唤醒（On-change + wake-up） |
| 光线（Light） | `LIGHT` | 变化时（On-change） |
| 压力（Pressure） | `PRESSURE` | 连续（Continuous） |
| 湿度（Humidity） | `RELATIVE_HUMIDITY` | 变化时（On-change） |
| 铰链角度（Hinge angle，3 个） | `HINGE_ANGLE` | 变化时 + 唤醒（On-change + wake-up） |
| 心率（Heart rate） | `HEART_RATE` | 变化时（On-change） |
| 腕部倾斜（Wrist tilt） | `WRIST_TILT_GESTURE` | 特殊 + 唤醒（Special + wake-up） |
| 航向（Heading） | 自定义类型 42 | 连续（Continuous） |

**通信协议：**传感器（Sensors）HAL 使用基于文本的简单协议通过 QEMU 管道与 QEMU 通信。来自 `device/generic/goldfish/hals/sensors/multihal_sensors_qemu.cpp`：

```cpp
// Source: device/generic/goldfish/hals/sensors/multihal_sensors_qemu.cpp
bool MultihalSensors::setSensorsReportingImpl(SensorsTransport& st,
                                              const int sensorHandle,
                                              const bool enabled) {
    char buffer[64];
    int len = snprintf(buffer, sizeof(buffer),
                       "set:%s:%d",
                       getQemuSensorNameByHandle(sensorHandle),
                       (enabled ? 1 : 0));

    if (st.Send(buffer, len) < 0) {
        ALOGE("%s:%d: send for %s failed", __func__, __LINE__, st.Name());
        return false;
    } else {
        return true;
    }
}
```

协议命令包括：

- `list-sensors`——查询主机支持哪些传感器（返回位掩码）
- `set:<传感器名称>:<0|1>`——启用或禁用某个传感器
- `set-delay:<ms>`——设置报告间隔（毫秒）
- `time:<ns>`——同步客户时钟

**解析传感器事件：**当主机发送传感器数据时，客户解析类似 `acceleration:9.8:0.0:0.1` 的文本消息。解析在 `parseQemuSensorEventLocked` 中完成：

```cpp
// Source: device/generic/goldfish/hals/sensors/multihal_sensors_qemu.cpp
void MultihalSensors::parseQemuSensorEventLocked(QemuSensorsProtocolState* state) {
    char buf[256];
    const int len = m_sensorsTransport->Receive(buf, sizeof(buf) - 1);
    // ...
    if (const char* values = testPrefix(buf, end, "acceleration", ':')) {
        if (sscanf(values, "%f:%f:%f",
                   &vec3->x, &vec3->y, &vec3->z) == 3) {
            vec3->status = SensorStatus::ACCURACY_MEDIUM;
            event.timestamp = nowNs + state->timeBiasNs;
            event.sensorHandle = kSensorHandleAccelerometer;
            event.sensorType = SensorType::ACCELEROMETER;
            postSensorEventLocked(event);
            parsed = true;
        }
    }
    // ... similar blocks for gyroscope, magnetic, proximity, light, etc.
}
```

该架构使用专用的监听线程（`qemuSensorListenerThread`）和一个批处理线程（`batchThread`）来处理连续模式传感器：

```mermaid
sequenceDiagram
    participant EU as Emulator UI
    participant QEMU as QEMU Host
    participant PIPE as goldfish-pipe
    participant HAL as Sensors HAL
    participant SF as SensorService

    EU->>QEMU: User rotates virtual phone
    QEMU->>PIPE: "acceleration:0.0:9.8:0.0"
    PIPE->>HAL: Data arrives on transport fd
    HAL->>HAL: parseQemuSensorEventLocked()
    HAL->>HAL: postSensorEventLocked()
    HAL->>SF: IHalProxyCallback::postEvents()
    SF->>SF: Dispatch to registered listeners
```

#### 60.2.3.4 GNSS HAL

**位置：**`device/generic/goldfish/hals/gnss/`

GNSS（全球导航卫星系统，Global Navigation Satellite System）HAL 提供虚拟 GPS 数据。关键类是 `GnssHwConn`，它打开一个指向「gps」服务的 QEMU 管道：

```cpp
// Source: device/generic/goldfish/hals/gnss/GnssHwConn.cpp
GnssHwConn::GnssHwConn(IDataSink& sink) {
    mDevFd.reset(qemu_pipe_open_ns("qemud", "gps", O_RDWR));
    if (!mDevFd.ok()) {
        ALOGE("%s:%d: qemu_pipe_open_ns failed", __func__, __LINE__);
        return;
    }

    unique_fd threadsFd;
    if (!::android::base::Socketpair(AF_LOCAL, SOCK_STREAM, 0,
                                     &mCallersFd, &threadsFd)) {
        ALOGE("%s:%d: Socketpair failed", __func__, __LINE__);
        mDevFd.reset();
        return;
    }

    std::promise<void> isReadyPromise;
    const int devFd = mDevFd.get();
    mThread = std::thread([devFd, threadsFd = std::move(threadsFd), &sink,
                           &isReadyPromise]() {
        GnssHwListener listener(sink);
        isReadyPromise.set_value();
        workerThread(devFd, threadsFd.get(), listener);
    });

    isReadyPromise.get_future().wait();
}
```

工作线程使用 `epoll` 在 QEMU 设备文件描述符（用于从主机到达的 GPS 数据）与命令文件描述符（用于关闭信号）之间进行多路复用。当模拟器的扩展控制窗口发送 GPS 修复时，它会流经 QEMU 的 GPS 服务，通过管道进入 `GnssHwListener`，后者解析 NMEA 语句，最终进入 Android 的 `LocationManager`。

GNSS 设备节点通过 init 脚本中的符号链接创建：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
on property:vendor.qemu.vport.gnss=*
    symlink ${vendor.qemu.vport.gnss} /dev/gnss0
```

相应的 SELinux 策略授予 GNSS HAL 对 vsock 套接字的访问权限：

```
# Source: device/generic/goldfish/sepolicy/vendor/hal_gnss_default.te
vndbinder_use(hal_gnss_default);
allow hal_gnss_default self:vsock_socket create_socket_perms_no_ioctl;
```

#### 60.2.3.5 无线电（电话）HAL

**位置：**`device/generic/goldfish/hals/radio/`

无线电（Radio）HAL 实现了全套电话 AIDL 接口：

- `RadioModem`——调制解调器控制（电源开关、IMEI、无线电能力）
- `RadioSim`——SIM 卡管理
- `RadioNetwork`——网络注册、信号强度、小区信息
- `RadioData`——数据呼叫和设置
- `RadioVoice`——语音呼叫
- `RadioMessaging`——短信
- `RadioIms`——IMS（IP 多媒体子系统）

无线电（Radio）HAL 通过 AT 命令与模拟调制解调器在通道上进行通信。来自 `device/generic/goldfish/hals/radio/RadioModem.cpp`：

```cpp
// Source: device/generic/goldfish/hals/radio/RadioModem.cpp
constexpr char kBasebandversion[] = "1.0.0.0";
constexpr char kModemUuid[] = "com.android.modem.simulator";

ScopedAStatus RadioModem::getBasebandVersion(const int32_t serial) {
    NOT_NULL(mRadioModemResponse)->getBasebandVersionResponse(
            makeRadioResponseInfo(serial), kBasebandversion);
    return ScopedAStatus::ok();
}
```

AT 命令接口使用带有 `AtChannel` 抽象的请求-响应模式：

```cpp
// Source: device/generic/goldfish/hals/radio/RadioModem.cpp
ScopedAStatus RadioModem::getImei(const int32_t serial) {
    mAtChannel->queueRequester([this, serial](
            const AtChannel::RequestPipe requestPipe) -> bool {
        const AtResponsePtr response =
            mAtConversation(requestPipe, atCmds::getIMEI,
                            [](const AtResponse& response) -> bool {
                                return response.holds<std::string>();
                            });
        if (!response) {
            NOT_NULL(mRadioModemResponse)->getImeiResponse(
                    makeRadioResponseInfo(serial,
                        FAILURE(RadioError::INTERNAL_ERR)), {});
            return false;
        } else if (const std::string* imeiSvn =
                       response->get_if<std::string>()) {
            modem::ImeiInfo imeiInfo = {
                .type = modem::ImeiInfo::ImeiType::PRIMARY,
                .imei = imeiSvn->substr(0, 15),
                .svn = imeiSvn->substr(15, 2),
            };
            NOT_NULL(mRadioModemResponse)->getImeiResponse(
                makeRadioResponseInfo(serial), std::move(imeiInfo));
           return true;
        }
        // ...
    });
    return ScopedAStatus::ok();
}
```

无线电（Radio）HAL 还支持 5G NR、LTE、TD-SCDMA、CDMA、EVDO、GSM 和 WCDMA 网络类型，这些在产品 makefile 中配置：

```makefile
# Source: device/generic/goldfish/product/generic.mk
# NR 5G, LTE, TD-SCDMA, CDMA, EVDO, GSM and WCDMA
PRODUCT_VENDOR_PROPERTIES += ro.telephony.default_network=33
```

#### 60.2.3.6 指纹（Fingerprint）HAL

**位置：**`device/generic/goldfish/hals/fingerprint/`

指纹（Fingerprint）HAL 是一个相对简单的实现，提供 AIDL `IFingerprint` 服务。来自 `device/generic/goldfish/hals/fingerprint/hal.cpp`：

```cpp
// Source: device/generic/goldfish/hals/fingerprint/hal.cpp
constexpr char HW_COMPONENT_ID[] = "FingerprintSensor";
constexpr char XW_VERSION[] = "ranchu/fingerprint/aidl";
constexpr char FW_VERSION[] = "1";
constexpr char SERIAL_NUMBER[] = "00000001";
constexpr char SW_COMPONENT_ID[] = "matchingAlgorithm";

ndk::ScopedAStatus Hal::getSensorProps(std::vector<SensorProps>* out) {
    // ...
    SensorProps props;
    props.commonProps.sensorId = 0;
    props.commonProps.sensorStrength = common::SensorStrength::STRONG;
    props.commonProps.maxEnrollmentsPerUser =
        Storage::getMaxEnrollmentsPerUser();
    props.sensorType = FingerprintSensorType::REAR;
    props.supportsNavigationGestures = false;
    props.supportsDetectInteraction = true;
    // ...
}
```

模拟器的扩展控制窗口提供了一个虚拟指纹扫描仪，它通过此 HAL 触发身份验证事件。

#### 60.2.3.7 硬件合成器（HWC3）HAL

**位置：**`device/generic/goldfish/hals/hwc3/`

硬件合成器（Hardware Composer）HAL 是所有模拟器 HAL 中实现最为丰富的。它支持两种合成模式：

1. **主机帧合成器（HostFrameComposer）**——将合成工作委托给主机 GPU，实现硬件加速渲染。

2. **客户帧合成器（GuestFrameComposer）**——在客户内部使用 DRM（Direct Rendering Manager）和 libyuv 执行合成。

主机帧合成器使用 gfxstream 协议将合成命令发送到模拟器进程：

```cpp
// Source: device/generic/goldfish/hals/hwc3/HostFrameComposer.cpp
#include "gfxstream/guest/goldfish_sync.h"
#include "virtgpu_drm.h"

namespace aidl::android::hardware::graphics::composer3::impl {
// ...
static bool isMinigbmFromProperty() {
    static constexpr const auto kGrallocProp = "ro.hardware.gralloc";
    const auto grallocProp =
        ::android::base::GetProperty(kGrallocProp, "");
    if (grallocProp == "minigbm") {
        return true;
    } else {
        return false;
    }
}
```

当主机渲染不可用时，客户帧合成器作为后备方案使用：

```cpp
// Source: device/generic/goldfish/hals/hwc3/GuestFrameComposer.cpp
#include "Drm.h"
#include "Layer.h"
#include "DisplayFinder.h"

std::array<std::int8_t, 16> ToLibyuvColorMatrix(
        const std::array<float, 16>& in) {
    // Converts HAL color matrix to libyuv format
    std::array<std::int8_t, 16> out;
    for (int r = 0; r < 4; r++) {
        for (int c = 0; c < 4; c++) {
            int indexIn = (4 * r) + c;
            int indexOut = (4 * c) + r;
            float clampedValue = std::max(-128.0f,
                std::min(127.0f, in[indexIn] * 66.0f + 0.5f));
            out[indexOut] = static_cast<std::int8_t>(clampedValue);
        }
    }
    return out;
}
```

HWC3 实现支持基于 DRM 的显示管理，具有完善的图层（plane）、CRTC 和连接器（connector）抽象——体现在大量与 DRM 相关的源文件中：`Drm.cpp`、`DrmClient.cpp`、`DrmConnector.cpp`、`DrmCrtc.cpp`、`DrmDisplay.cpp`、`DrmPlane.cpp`、`DrmSwapchain.cpp`、`DrmAtomicRequest.cpp`、`DrmBuffer.cpp`、`DrmEventListener.cpp`、`DrmMode.cpp`。

#### 60.2.3.8 图形分配器（Gralloc）HAL

**位置：**`device/generic/goldfish/hals/gralloc/`

图形分配器（Graphics Allocator）处理 CPU 和 GPU 使用的缓冲区分配。来自 `device/generic/goldfish/hals/gralloc/allocator.cpp`：

```cpp
// Source: device/generic/goldfish/hals/gralloc/allocator.cpp
struct GoldfishAllocator : public BnAllocator {
    GoldfishAllocator()
        : mHostConn(HostConnection::createUnique(kCapsetNone))
        , mDebugLevel(getDebugLevel()) {}

    ndk::ScopedAStatus allocate2(const BufferDescriptorInfo& desc,
                                 const int32_t count,
                                 AllocationResult* const outResult) override {
        // ...
        const uint64_t usage = toUsage64(desc.usage);

        if (needCpuBuffer(usage)) {
            req.needImageAllocation = true;
            // ...
        } else {
            req.needImageAllocation = false;
            // ...
        }
        // ...
    }
};
```

关键设计决策是将**CPU 缓冲区**（通过 `GoldfishAddressSpaceBlock` 在客户内存中分配）与**GPU 缓冲区**（在主机上表示为颜色缓冲区）分开。当缓冲区需要 GPU 访问时，分配器通过渲染控制编码器创建主机侧颜色缓冲区：

```cpp
// Source: device/generic/goldfish/hals/gralloc/allocator.cpp
if (needGpuBuffer(req.usage)) {
    hostHandleRefCountFd.reset(qemu_pipe_open("refcount"));

    hostHandle = rcEnc.rcCreateColorBufferDMA(
        &rcEnc, req.width, req.height,
        req.glFormat, static_cast<int>(req.emuFwkFormat));

    if (qemu_pipe_write(hostHandleRefCountFd.get(),
                        &hostHandle,
                        sizeof(hostHandle)) != sizeof(hostHandle)) {
        rcEnc.rcCloseColorBuffer(&rcEnc, hostHandle);
        return FAILURE(nullptr);
    }
}
```

分配器支持多种像素格式，包括 RGBA_8888、RGB_565、RGBA_FP16、RGBA_1010102、YV12、YCBCR_420_888 和 YCBCR_P010。映射器库后缀为「ranchu」：

```cpp
ndk::ScopedAStatus getIMapperLibrarySuffix(std::string* outResult) override {
    *outResult = "ranchu";
    return ndk::ScopedAStatus::ok();
}
```

### 60.2.4 Init 脚本

模拟器的启动过程由 `device/generic/goldfish/init/` 目录下的 init 脚本控制。主要脚本是 `init.ranchu.rc`：

```
# Source: device/generic/goldfish/init/init.ranchu.rc (key sections)
on early-init
    mount proc proc /proc remount hidepid=2,gid=3009
    setprop ro.cpuvulkan.version ${ro.boot.qemu.cpuvulkan.version}
    setprop ro.hardware.egl ${ro.boot.hardwareegl:-emulation}
    setprop ro.hardware.vulkan ${ro.boot.hardware.vulkan}
    setprop ro.opengles.version ${ro.boot.opengles.version}
    setprop dalvik.vm.heapsize ${ro.boot.dalvik.vm.heapsize:-192m}
    setprop debug.hwui.renderer ${ro.boot.debug.hwui.renderer:-skiagl}
    setprop vendor.qemu.dev.bootcomplete 0
    start vendor.dlkm_loader

on init
    write /sys/block/zram0/comp_algorithm lz4
    write /proc/sys/vm/page-cluster 0
    start qemu-props

on post-fs-data
    mkdir /data/vendor/var 0755 root root
    mkdir /data/vendor/var/run 0755 root root
    start ranchu-device-state
    start ranchu-adb-setup
```

为模拟器特有的功能定义了多个服务：

- **`qemu-props`**——从模拟器主机读取启动属性并将其设置为系统属性。

- **`ranchu-adb-setup`**——为模拟器配置 ADB。
- **`ranchu-net`**——设置网络（VirtIO WiFi、模拟器间连接）。

- **`ranchu-setup`**——执行启动完成后的设置。
- **`goldfish-logcat`**——通过 virtio 控制台（`/dev/hvc1`）将 logcat 输出转发到主机。

- **`bt_vhci_forwarder`**——转发蓝牙 HCI 流量。

渲染子系统的默认设置在 `early-init` 阶段建立：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
setprop ro.hardware.egl ${ro.boot.hardwareegl:-emulation}
# default skiagl: skia uses gles to render
setprop debug.hwui.renderer ${ro.boot.debug.hwui.renderer:-skiagl}
# default skiaglthreaded
setprop debug.renderengine.backend \
    ${ro.boot.debug.renderengine.backend:-skiaglthreaded}
```

### 60.2.5 SELinux 策略

模拟器在 `device/generic/goldfish/sepolicy/` 下定义了自定义 SELinux 策略。厂商策略目录包含大约 60 个策略文件，涵盖所有模拟器特有的域和服务。

关键策略文件：

| 文件 | 用途 |
|------|---------|
| `qemu_props.te` | 针对 `qemu-props` 属性设置服务的策略 |
| `hal_sensors_default.te` | 传感器（Sensors）HAL 对 vsock 套接字的访问 |
| `hal_gnss_default.te` | GNSS HAL 对 vsock 和 vnode binder 的访问 |
| `hal_radio_default.te` | 无线电（Radio）HAL 调制解调器模拟器的访问 |
| `hal_camera_default.te` | 相机（Camera）HAL 对 QEMU 管道的访问 |
| `hal_graphics_composer_default.te` | HWC3 对 DRM 和 GPU 的访问 |
| `hal_graphics_allocator_default.te` | Gralloc 缓冲区分配策略 |
| `goldfish_setup.te` | 模拟器设置脚本 |
| `goldfish_ip.te` | 网络配置 |

来自 `device/generic/goldfish/sepolicy/vendor/qemu_props.te`：

```
# Source: device/generic/goldfish/sepolicy/vendor/qemu_props.te
type qemu_props, domain;
type qemu_props_exec, vendor_file_type, exec_type, file_type;

init_daemon_domain(qemu_props)

set_prop(qemu_props, qemu_hw_prop)
set_prop(qemu_props, qemu_sf_lcd_density_prop)
set_prop(qemu_props, vendor_qemu_prop)
set_prop(qemu_props, vendor_net_share_prop)

allow qemu_props self:vsock_socket create_socket_perms_no_ioctl;
allow qemu_props sysfs:dir read;
allow qemu_props sysfs:dir open;
allow qemu_props sysfs:file getattr;
allow qemu_props sysfs:file read;
allow qemu_props sysfs:file open;
```

`qemu_props` 域被授予设置特定属性类别以及通过 vsock（VirtIO 套接字）通信的权限——这是客户内核与 QEMU 主机之间的主要通信通道。

### 60.2.6 详细软件包清单

模拟器的产品配置引入了大量软件包。以下是来自 `device/generic/goldfish/product/generic.mk` 的分类明细：

**核心图形栈：**

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_PACKAGES += \
    vulkan.ranchu \
    libandroidemu \
    libOpenglCodecCommon \
    libOpenglSystemCommon \
    android.hardware.graphics.composer3-service.ranchu
```

`vulkan.ranchu` 软件包提供了模拟器的 Vulkan ICD（可安装客户端驱动，Installable Client Driver）。`libandroidemu` 以及 OpenGL 编解码器/系统库实现了 GPU 仿真管线的客户侧部分。

**OpenGL ES 仿真库：**

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_PACKAGES += \
    libGLESv1_CM_emulation \
    lib_renderControl_enc \
    libEGL_emulation \
    libGLESv2_enc \
    libvulkan_enc \
    libGLESv2_emulation \
    libGLESv1_enc \
    libEGL_angle \
    libGLESv1_CM_angle \
    libGLESv2_angle
```

这些库成对工作：

- `lib*_emulation`——客户侧 EGL/GLES 实现，拦截 API 调用

- `lib*_enc`——编码器，将 GLES/Vulkan 命令序列化为二进制流以传输到主机

- `lib*_angle`——基于 ANGLE 的实现，用于 Vulkan 后端的 GLES

**媒体编解码器：**

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_PACKAGES += \
    android.hardware.media.c2@1.0-service-goldfish \
    libcodec2_goldfish_vp8dec \
    libcodec2_goldfish_vp9dec \
    libcodec2_goldfish_avcdec \
    libcodec2_goldfish_hevcdec
```

金鱼（Goldfish）媒体编解码器使用 Codec2 框架，并通过 QEMU 将视频解码委托给主机，从而即使在模拟器内部也能实现硬件加速的视频播放。

**合规性 HAL（「Hello, world!」实现）：**

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_PACKAGES += \
    com.android.hardware.authsecret \
    com.android.hardware.contexthub \
    com.android.hardware.dumpstate \
    android.hardware.health-service.example \
    android.hardware.health.storage-service.default \
    android.hardware.lights-service.example \
    com.android.hardware.neuralnetworks \
    com.android.hardware.power \
    com.android.hardware.thermal \
    com.android.hardware.vibrator
```

这些是最低限度的实现，满足 CTS 要求。它们不执行真实的硬件操作，但提供了框架期望的 AIDL 服务接口。

**条件性软件包选择：**

产品 makefile 使用多个构建标志来有条件地包含组件：

| 标志 | 默认值 | 为 `true` 时的效果 |
|------|---------|-------------------|
| `EMULATOR_DISABLE_RADIO` | false | 禁用电话 HAL |
| `EMULATOR_VENDOR_NO_BIOMETRICS` | false | 禁用指纹 HAL |
| `EMULATOR_VENDOR_NO_GNSS` | false | 禁用 GNSS HAL |
| `EMULATOR_VENDOR_NO_SENSORS` | false | 禁用传感器（Sensors）HAL |
| `EMULATOR_VENDOR_NO_CAMERA` | false | 禁用相机（Camera）HAL |
| `EMULATOR_VENDOR_NO_SOUND` | false | 禁用音频 HAL |
| `EMULATOR_VENDOR_NO_UWB` | false | 禁用 UWB HAL |
| `EMULATOR_VENDOR_NO_THREADNETWORK` | false | 禁用 Thread 组网 |
| `EMULATOR_VENDOR_NO_REBOOT_ESCROW` | false | 禁用重启托管 |

这允许构建精简的模拟器镜像，用于仅需要特定子系统的专门测试。

---
## 60.3 虚拟硬件

### 60.3.1 金鱼管道：宿主机与客户机通信

金鱼管道（Goldfish-pipe）是 Android 客户机与 QEMU 宿主机之间的核心通信机制。它是一种虚拟设备，提供双向字节流接口，类似于 Unix 管道，但跨越了 VM 边界。

```mermaid
graph LR
    subgraph "Guest (Android)"
        GHAL["HAL Implementation"]
        GLIB["libqemu_pipe"]
        KPIPE["goldfish-pipe<br/>kernel driver"]
    end

    subgraph "Host (QEMU)"
        HPIPE["goldfish-pipe<br/>device model"]
        HSVC["Host Service<br/>(camera, sensors, etc.)"]
    end

    GHAL -->|"qemu_pipe_open_ns()"| GLIB
    GLIB -->|"open /dev/goldfish_pipe"| KPIPE
    KPIPE -->|"MMIO / PIO"| HPIPE
    HPIPE -->|"service dispatch"| HSVC

    style KPIPE fill:#e1f5fe
    style HPIPE fill:#fff3e0
```

**客户机端 API：** 通过 `libqemu_pipe` 库访问管道，该库提供如下函数：

- `qemu_pipe_open_ns(namespace, name, flags)` —— 打开一个指向特定宿主机服务的命名管道
- `qemu_pipe_write_fully(fd, data, size)` —— 向管道写入数据
- `qemu_pipe_read_fully(fd, data, size)` —— 从管道读取数据

`qemud` 层在原始管道之上增加了多路复用功能。通过单个管道连接可以打开多个逻辑通道。来自 `device/generic/goldfish/hals/lib/qemud/qemud.cpp`：

```cpp
// Source: device/generic/goldfish/hals/lib/qemud/qemud.cpp
int qemud_channel_open(const char* name) {
    return qemu_pipe_open_ns("qemud", name, O_RDWR);
}

int qemud_channel_send(int pipe, const void* msg, int size) {
    char header[5];
    if (size < 0)
        size = strlen((const char*)msg);
    if (size == 0)
        return 0;

    if (size >= 64 * 1024) { // use binary encoding
        uint32_t length32be = htonl(size | (1U << 31));
        memcpy(header, &length32be, 4);
    } else { // use hex digit encoding
        snprintf(header, sizeof(header), "%04x", size);
    }

    if (qemu_pipe_write_fully(pipe, header, 4)) {
        return -1;
    }
    if (qemu_pipe_write_fully(pipe, msg, size)) {
        return -1;
    }
    return 0;
}

int qemud_channel_recv(int pipe, void* msg, int maxsize) {
    char header[5];
    int size;
    if (qemu_pipe_read_fully(pipe, header, 4)) {
        return -1;
    }
    header[4] = 0;
    if (sscanf(header, "%04x", &size) != 1) {
        return -1;
    }
    if (size > maxsize) {
        return -1;
    }
    if (qemu_pipe_read_fully(pipe, msg, size)) {
        return -1;
    }
    return size;
}
```

该协议使用简单的长度前缀帧结构：

- 小于 64KB 的消息使用 4 字符十六进制长度前缀（例如 `"001a"`）
- 64KB 或更大的消息使用 4 字节二进制网络字节序长度，并设置高位

### 60.3.2 传感器 HAL 线程模型

传感器 HAL 采用了复杂的多线程架构，值得详细研究。`MultihalSensors` 类头文件（`device/generic/goldfish/hals/sensors/include/multihal_sensors.h`）揭示了内部结构：

```cpp
// Source: device/generic/goldfish/hals/sensors/include/multihal_sensors.h
struct MultihalSensors : public ahs21::implementation::ISensorsSubHal {
    using SensorsTransportFactory =
        std::function<std::unique_ptr<SensorsTransport>()>;

    MultihalSensors(SensorsTransportFactory);
    ~MultihalSensors();

private:
    struct QemuSensorsProtocolState {
        int64_t timeBiasNs = -500000000;
        int32_t sensorsUpdateIntervalMs = 200;
        static constexpr float kSensorNoValue = -1e+30;

        // on change sensors (host does not support them)
        float lastAmbientTemperatureValue = kSensorNoValue;
        float lastProximityValue = kSensorNoValue;
        float lastLightValue = kSensorNoValue;
        float lastRelativeHumidityValue = kSensorNoValue;
        float lastHingeAngle0Value = kSensorNoValue;
        float lastHingeAngle1Value = kSensorNoValue;
        float lastHingeAngle2Value = kSensorNoValue;
        float lastHeartRateValue = kSensorNoValue;
        float lastWristTiltMeasurement = -1;
    };

    // batching
    struct BatchEventRef {
        int64_t  timestamp = -1;
        int      sensorHandle = -1;
        int      generation = 0;

        bool operator<(const BatchEventRef &rhs) const {
            // not a typo: we want top() to be smallest timestamp
            return timestamp > rhs.timestamp;
        }
    };

    struct BatchInfo {
        Event       event;
        int64_t     samplingPeriodNs = 0;
        int         generation = 0;
    };

    QemuSensorsProtocolState             m_protocolState;
    std::priority_queue<BatchEventRef>   m_batchQueue;
    std::vector<BatchInfo>               m_batchInfo;
    std::condition_variable              m_batchUpdated;
    std::thread                          m_batchThread;
    std::atomic<bool>                    m_batchRunning = true;
    mutable std::mutex                   m_mtx;
};
```

该线程模型包含三个线程：

1. **主线程** —— 处理来自 SensorService 的 HIDL/AIDL 调用（`activate`、`batch`、`flush`、`injectSensorData_2_1`）。

2. **传感器监听线程**（`qemuSensorListenerThread`） —— 从 QEMU 传输层读取传感器数据并分发事件。使用 `epoll` 在传输层文件描述符和命令文件描述符之间进行多路复用。

3. **批处理线程**（`batchThread`） —— 实现连续模式传感器批处理。使用按时间戳排序的优先级队列来确定何时交付下一个传感器事件。

基于 epoll 的监听线程实现来自 `device/generic/goldfish/hals/sensors/multihal_sensors_epoll.cpp`：

```cpp
// Source: device/generic/goldfish/hals/sensors/multihal_sensors_epoll.cpp
bool MultihalSensors::qemuSensorListenerThreadImpl(
        const int transportFd) {
    const unique_fd epollFd(epoll_create1(0));

    epollCtlAdd(epollFd.get(), transportFd);
    epollCtlAdd(epollFd.get(), m_sensorThreadFd.get());

    while (true) {
        struct epoll_event events[2];
        const int kTimeoutMs = 60000;
        const int n = TEMP_FAILURE_RETRY(epoll_wait(
            epollFd.get(), events, 2, kTimeoutMs));

        for (int i = 0; i < n; ++i) {
            const struct epoll_event* ev = &events[i];
            const int fd = ev->data.fd;

            if (fd == transportFd) {
                if (ev->events & EPOLLIN) {
                    std::unique_lock<std::mutex> lock(m_mtx);
                    parseQemuSensorEventLocked(&m_protocolState);
                }
            } else if (fd == m_sensorThreadFd.get()) {
                const int cmd = qemuSensortThreadRcvCommand(fd);
                switch (cmd) {
                case kCMD_QUIT: return false;
                case kCMD_RESTART: return true;
                }
            }
        }
    }
}
```

当批处理间隔发生变化且需要重新配置传输层时，会发送 `kCMD_RESTART` 命令。在关闭期间发送 `kCMD_QUIT` 命令。这种设计允许在无需拆除整个 HAL 的情况下重启传感器监听器。

```mermaid
graph TB
    subgraph "MultihalSensors Threads"
        MAIN["Main Thread<br/>(HIDL/AIDL calls)"]
        LISTENER["Listener Thread<br/>(qemuSensorListenerThread)"]
        BATCH["Batch Thread<br/>(batchThread)"]
    end

    subgraph "Synchronization"
        MTX["m_mtx<br/>(std::mutex)"]
        CMD["m_callersFd / m_sensorThreadFd<br/>(socketpair)"]
        COND["m_batchUpdated<br/>(condition_variable)"]
    end

    subgraph "Data Structures"
        MASK["m_activeSensorsMask"]
        QUEUE["m_batchQueue<br/>(priority_queue)"]
        INFO["m_batchInfo<br/>(vector<BatchInfo>)"]
    end

    MAIN -->|"lock m_mtx"| MTX
    LISTENER -->|"lock m_mtx"| MTX
    MAIN -->|"send command"| CMD
    LISTENER -->|"receive command"| CMD
    MAIN -->|"notify"| COND
    BATCH -->|"wait"| COND

    LISTENER -->|"write events"| INFO
    BATCH -->|"read events, post"| INFO
    MAIN -->|"push"| QUEUE
    BATCH -->|"pop"| QUEUE

    style LISTENER fill:#e1f5fe
    style BATCH fill:#e8f5e9
    style MAIN fill:#fff3e0
```

### 60.3.3 显示发现与垂直同步

HWC3 HAL 通过渲染控制编码器查询 QEMU 宿主机来发现显示设备。来自 `device/generic/goldfish/hals/hwc3/DisplayFinder.cpp`：

```cpp
// Source: device/generic/goldfish/hals/hwc3/DisplayFinder.cpp
static uint32_t getVsyncHzFromProperty() {
    static constexpr const auto kVsyncProp = "ro.boot.qemu.vsync";
    const auto vsyncProp =
        ::android::base::GetProperty(kVsyncProp, "");

    uint64_t vsyncPeriod;
    if (!::android::base::ParseUint(vsyncProp, &vsyncPeriod)) {
        return 60;  // default 60 Hz
    }
    return static_cast<uint32_t>(vsyncPeriod);
}

HWC3::Error findGoldfishPrimaryDisplay(
        std::vector<DisplayMultiConfigs>* outDisplays) {
    DEFINE_AND_VALIDATE_HOST_CONNECTION
    hostCon->lock();
    const int32_t vsyncPeriodNanos =
        HertzToPeriodNanos(getVsyncHzFromProperty());

    DisplayMultiConfigs display;
    display.displayId = 0;

    if (rcEnc->hasHWCMultiConfigs()) {
        int count = rcEnc->rcGetFBDisplayConfigsCount(rcEnc);
        display.activeConfigId =
            rcEnc->rcGetFBDisplayActiveConfig(rcEnc);

        for (int configId = 0; configId < count; configId++) {
            display.configs.push_back(DisplayConfig(
                configId,
                rcEnc->rcGetFBDisplayConfigsParam(
                    rcEnc, configId, FB_WIDTH),
                rcEnc->rcGetFBDisplayConfigsParam(
                    rcEnc, configId, FB_HEIGHT),
                rcEnc->rcGetFBDisplayConfigsParam(
                    rcEnc, configId, FB_XDPI),
                rcEnc->rcGetFBDisplayConfigsParam(
                    rcEnc, configId, FB_YDPI),
                vsyncPeriodNanos));
        }
    }
    // ...
}
```

显示查找器向宿主机查询：

- **分辨率**（宽度、高度）来自 `FB_WIDTH` 和 `FB_HEIGHT` 参数
- **DPI**（每英寸点数）来自 `FB_XDPI` 和 `FB_YDPI` 参数
- **刷新率**来自 `ro.boot.qemu.vsync` 启动属性

当宿主机支持多种显示配置（多配置模式）时，显示查找器会枚举所有可用配置，并通过 HWC3 接口将其呈现给 SurfaceFlinger。

### 60.3.4 音频写入线程

音频 HAL 的输出流使用专用的写入线程和 FMQ（快速消息队列）来实现与 AudioFlinger 的低延迟通信。来自 `device/generic/goldfish/hals/audio/stream_out.cpp`：

```cpp
// Source: device/generic/goldfish/hals/audio/stream_out.cpp
class WriteThread : public IOThread {
    typedef MessageQueue<IStreamOut::WriteCommand,
                         kSynchronizedReadWrite> CommandMQ;
    typedef MessageQueue<IStreamOut::WriteStatus,
                         kSynchronizedReadWrite> StatusMQ;
    typedef MessageQueue<uint8_t,
                         kSynchronizedReadWrite> DataMQ;

public:
    WriteThread(StreamOut *stream, const size_t mqBufferSize)
            : mStream(stream)
            , mCommandMQ(1)
            , mStatusMQ(1)
            , mDataMQ(mqBufferSize, true /* EventFlag */) {
        // ...
        EventFlag* rawEfGroup = nullptr;
        status_t status = EventFlag::createEventFlag(
            mDataMQ.getEventFlagWord(), &rawEfGroup);
        mEfGroup.reset(rawEfGroup);
        mThread = std::thread(&WriteThread::threadLoop, this);
    }
};
```

FMQ 机制允许 AudioFlinger 无需 Binder 往返即可写入音频数据。`EventFlag` 通过共享内存在 AudioFlinger 进程和 HAL 服务进程之间提供轻量级信号通知。

### 60.3.5 唤醒锁管理

模拟器设置脚本通过唤醒锁管理电源状态。来自 `device/generic/goldfish/init/init.setup.ranchu.sh`：

```bash
# Source: device/generic/goldfish/init/init.setup.ranchu.sh
allowsuspend=`getprop ro.boot.qemu.allowsuspend`
case "$allowsuspend" in
    "") echo "emulator_wake_lock" > /sys/power/wake_lock
    ;;
    1) echo "emulator_wake_lock" > /sys/power/wake_unlock
    ;;
    *) echo "emulator_wake_lock" > /sys/power/wake_lock
    ;;
esac
```

默认情况下，模拟器持有一个永久唤醒锁（`emulator_wake_lock`），以防止客户机进入深度睡眠。这对开发很重要，因为挂起的模拟器会无响应。可以设置 `ro.boot.qemu.allowsuspend=1` 标志来允许客户机挂起，这对于测试电源管理行为很有用。

### 60.3.6 QEMU 属性服务

`qemu-props` 服务（`device/generic/goldfish/qemu-props/qemu-props.cpp`）是模拟器启动期间最先启动的服务之一。它从模拟器宿主机读取属性，并将其设置为 Android 系统属性：

```cpp
// Source: device/generic/goldfish/qemu-props/qemu-props.cpp
constexpr char kBootPropertiesService[] = "boot-properties";
constexpr char kHeartbeatService[] = "QemuMiscPipe";

int setBootProperties() {
    unique_fd qemud;
    for (int tries = 5; tries > 0; --tries) {
        qemud = unique_fd(qemud_channel_open(kBootPropertiesService));
        if (qemud.ok()) break;
        else if (tries > 1) sleep(1);
        else return FAILURE(1);
    }

    if (qemud_channel_send(qemud.get(), "list", -1) < 0) {
        return FAILURE(1);
    }

    while (true) {
        char temp[PROPERTY_KEY_MAX + PROPERTY_VALUE_MAX + 2];
        const int len = qemud_channel_recv(qemud.get(), temp, sizeof(temp) - 1);
        if (len < 0 || len > (sizeof(temp) - 1) || !temp[0]) break;

        temp[len] = '\0';
        char* prop_value = strchr(temp, '=');
        if (!prop_value) continue;
        *prop_value = 0;
        ++prop_value;

        // Properties are prefixed with "vendor." unless already prefixed
        // or in the system properties list
        if (need_prepend_prefix(temp, "vendor.")) {
            snprintf(renamed_property, sizeof(renamed_property),
                     "vendor.%s", temp);
            final_prop_name = renamed_property;
        }

        property_set(final_prop_name, prop_value);
    }
    return 0;
}
```

设置属性后，该服务进入心跳循环，定期向 `QemuMiscPipe` 服务发送“心跳”消息。这使得模拟器宿主机能够检测客户机是否存活且有响应：

```cpp
// Source: device/generic/goldfish/qemu-props/qemu-props.cpp
int main(const int argc, const char* argv[]) {
    if ((argc == 2) && !strcmp(argv[1], "bootcomplete")) {
        sendMessage("bootcomplete");
        return 0;
    }

    int r = setBootProperties();
    parse_virtio_serial();
    sendHeartBeat();

    while (s_QemuMiscPipe >= 0) {
        if (android::base::WaitForProperty(
                    "vendor.qemu.dev.bootcomplete", "1",
                    std::chrono::seconds(5))) {
            break;
        }
        sendHeartBeat();
    }

    while (s_QemuMiscPipe >= 0) {
        usleep(30 * 1000000);  // 30 seconds
        sendHeartBeat();
    }
    // ...
}
```

### 60.3.7 虚拟传感器

虚拟传感器（详见第 60.2.3.3 节）由模拟器的扩展控制 UI 驱动。当用户与传感器控件交互（倾斜虚拟设备、更改接近度、调节光照水平）时，模拟器宿主机通过 QEMU 管道发送基于文本的传感器事件。

传感器数据流：

```mermaid
sequenceDiagram
    participant USER as User / Extended Controls
    participant HOST as Emulator Host Process
    participant PIPE as goldfish-pipe
    participant HAL as Sensors HAL (Guest)
    participant SVC as SensorService
    participant APP as Application

    USER->>HOST: Tilt device to 45 degrees
    HOST->>HOST: Calculate acceleration vector
    HOST->>PIPE: "acceleration:6.93:6.93:0.0"
    PIPE->>HAL: Receive on transport fd
    HAL->>HAL: parseQemuSensorEventLocked()
    HAL->>HAL: postSensorEventLocked()
    HAL->>SVC: IHalProxyCallback::postEvents()
    SVC->>APP: onSensorChanged() callback
```

传感器 HAL 会向未校准的传感器值添加校准噪声，以通过 CTS（兼容性测试套件）：

```cpp
// Source: device/generic/goldfish/hals/sensors/multihal_sensors_qemu.cpp
} else if (const char* values = testPrefix(buf, end,
                                           "acceleration-uncalibrated", ':')) {
    if (sscanf(values, "%f:%f:%f",
               &uncal->x, &uncal->y, &uncal->z) == 3) {
        // A little bias noise to pass CTS
        uncal->x_bias = randomError(-0.003f, 0.003f);
        uncal->y_bias = randomError(-0.003f, 0.003f);
        uncal->z_bias = randomError(-0.003f, 0.003f);
        // ...
    }
}
```

### 60.3.8 虚拟 GPS

GPS 模拟通过 GNSS HAL（第 60.2.3.4 节）进行。模拟器支持：

- 固定 GPS 坐标（通过扩展控件设置）
- GPS 路线（GPX/KML 文件回放）
- NMEA 语句注入

GPS 服务在 QEMU 宿主机级别注册为“gps”qemud 服务。客户机端的 `GnssHwListener` 类解析传入的 NMEA 数据，并将其分发到 Android 定位框架。

### 60.3.9 虚拟摄像头

摄像头子系统支持多种虚拟摄像头后端：

1. **宿主机摄像头直通** —— 模拟器从宿主机摄像头捕获帧，并通过 QEMU“camera”服务发送给客户机。

2. **虚拟场景** —— 一个 3D 渲染环境，响应虚拟设备的朝向传感器。

3. **假旋转摄像头** —— 一种合成测试模式（`FakeRotatingCamera` 类位于 `device/generic/goldfish/hals/camera/` 中）。

摄像头数据传输使用相同的 qemud 协议，采用查询-响应模式：

```
Guest -> Host: "list"          (list available cameras)
Host -> Guest: "ok:<camera_list>"
Guest -> Host: "connect:<id>"  (connect to a specific camera)
Host -> Guest: "ok"
Guest -> Host: "start:<params>" (start capture)
Host -> Guest: "ok"
Host -> Guest: <frame_data>    (raw frame data)
```

### 60.3.10 虚拟电话

电话子系统使用一个完整的调制解调器模拟器，通过 AT 命令与无线 HAL 通信。模拟器支持：

- 语音通话（模拟的通话状态机）
- 短信发送和接收
- 数据连接
- SIM 卡模拟（ICC 配置文件从 `data/misc/modem_simulator/` 加载）
- 多种无线接入技术（5G NR、LTE、GSM 等）

SIM 配置文件预先配置：

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_COPY_FILES += \
    device/generic/goldfish/hals/radio/data/apns-conf.xml:$(TARGET_COPY_OUT_VENDOR)/etc/apns/apns-conf.xml \
    device/generic/goldfish/hals/radio/data/iccprofile_for_sim0.xml:data/misc/modem_simulator/iccprofile_for_sim0.xml \
    device/generic/goldfish/hals/radio/data/numeric_operator.xml:data/misc/modem_simulator/etc/modem_simulator/files/numeric_operator.xml \
```

### 60.3.11 GPU 仿真

GPU 仿真是模拟器架构最复杂的部分之一。系统支持三种渲染模式：

```mermaid
graph TB
    subgraph "Rendering Modes"
        HOST["Host GPU Rendering<br/>(default, fastest)"]
        SWIFT["SwiftShader<br/>(software, most compatible)"]
        ANGLE["ANGLE<br/>(OpenGL ES on Vulkan)"]
    end

    subgraph "Guest Side"
        GLES_EMU["libEGL_emulation<br/>libGLESv1_CM_emulation<br/>libGLESv2_emulation"]
        GLES_ENC["libGLESv1_enc<br/>libGLESv2_enc<br/>libvulkan_enc"]
        RENDER_CTRL["lib_renderControl_enc"]
    end

    subgraph "Host Side"
        DECODE["Command Decoder"]
        TRANSLATE["GL/VK Translation"]
        HOST_DRV["Host GPU Driver"]
    end

    GLES_EMU --> GLES_ENC
    GLES_ENC --> RENDER_CTRL
    RENDER_CTRL -->|"goldfish-pipe"| DECODE
    DECODE --> TRANSLATE
    TRANSLATE --> HOST_DRV

    style HOST fill:#c8e6c9
    style SWIFT fill:#fff9c4
    style ANGLE fill:#e1f5fe
```

**客户机端库**（安装到系统映像中）：

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_PACKAGES += \
    libGLESv1_CM_emulation \
    lib_renderControl_enc \
    libEGL_emulation \
    libGLESv2_enc \
    libvulkan_enc \
    libGLESv2_emulation \
    libGLESv1_enc \
    libEGL_angle \
    libGLESv1_CM_angle \
    libGLESv2_angle
```

客户机端的 EGL/GLES 库将 OpenGL ES 命令序列化为二进制流。该流通过金鱼管道发送到宿主机。在宿主机端，模拟器解码这些命令并针对宿主机的实际 GPU 驱动程序重放它们。

当宿主机 GPU 不可用时（例如在无头 CI 服务器或远程 SSH 会话中），SwiftShader 提供完全在 CPU 上运行的 Vulkan 软件实现。

ANGLE（几乎原生图形层引擎）在 Vulkan 之上提供 OpenGL ES 实现，这对于拥有 Vulkan 但没有原生 OpenGL 驱动程序的宿主机（常见于较新的 macOS 系统）很有用。

图形渲染模式通过启动属性选择：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
setprop ro.hardware.egl ${ro.boot.hardwareegl:-emulation}
setprop ro.hardware.vulkan ${ro.boot.hardware.vulkan}
setprop ro.opengles.version ${ro.boot.opengles.version}
```

gralloc HAL 通过渲染控制编码器创建宿主机端 GPU 资源（“颜色缓冲区”），如第 60.2.3.8 节所示。这允许高效的零拷贝渲染，客户机组合的帧直接由模拟器的窗口显示。

---
## 60.4 模拟器网络

### 60.4.1 网络架构

模拟器实现了虚拟网络，为客户端（guest）提供互联网连接，同时将其与主机（host）的物理网络隔离。该架构默认使用 QEMU 用户模式网络栈（SLIRP），并提供可选的基于 TAP 的网络模式用于高级使用场景。

```mermaid
graph TB
    subgraph "Guest Android"
        ETH0["eth0 / wlan0"]
        NET_STACK["Linux TCP/IP Stack"]
        APPS["Applications"]
    end

    subgraph "Emulator Virtual Router"
        ROUTER["Virtual Router<br/>10.0.2.1"]
        DNS["Virtual DNS<br/>10.0.2.3"]
        GW["Gateway to Host"]
    end

    subgraph "Host Machine"
        HOST_NET["Host Network Stack"]
        INTERNET["Internet"]
    end

    APPS --> NET_STACK
    NET_STACK --> ETH0
    ETH0 --> ROUTER
    ROUTER --> DNS
    ROUTER --> GW
    GW --> HOST_NET
    HOST_NET --> INTERNET

    style ROUTER fill:#e1f5fe
    style DNS fill:#e1f5fe
```

### 60.4.2 默认 IP 地址分配

每个模拟器实例被分配一个唯一的 IP 地址范围：

| 组件 | 地址 |
|-----------|-------|
| 虚拟路由器/网关 | 10.0.2.1 |
| 主机环回别名 | 10.0.2.2 |
| DNS 服务器 | 10.0.2.3 |
| 客户端 eth0 | 10.0.2.15（DHCP 分配） |

### 60.4.3 VirtIO WiFi

现代模拟器版本使用 VirtIO WiFi 代替传统的 `eth0` 接口。来自 `device/generic/goldfish/init/init.net.ranchu.sh` 的网络脚本处理此配置：

```bash
# Source: device/generic/goldfish/init/init.net.ranchu.sh
wifi_virtio=`getprop ro.boot.qemu.virtiowifi`
case "$wifi_virtio" in
    1) wifi_mac_prefix=`getprop vendor.net.wifi_mac_prefix`
      if [ -n "$wifi_mac_prefix" ]; then
          /vendor/bin/mac80211_create_radios 1 $wifi_mac_prefix || exit 1
      fi
      ;;
esac
```

当 VirtIO WiFi 启用时，`mac80211_hwsim` 内核模块会创建一个模拟的 WiFi 无线电。`wpa_supplicant` 服务管理此虚拟接口：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
service wpa_supplicant /vendor/bin/hw/wpa_supplicant \
    -Dnl80211 -iwlan0 \
    -c/vendor/etc/wifi/wpa_supplicant.conf \
    -g@android:wpa_wlan0
    interface aidl android.hardware.wifi.supplicant.ISupplicant/default
    socket wpa_wlan0 dgram 660 wifi wifi
    group system wifi inet
```

VirtIO WiFi 设置按条件触发：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
on post-fs-data && property:ro.boot.qemu.virtiowifi=1
    start ranchu-net
```

### 60.4.4 端口转发与 ADB 连接

模拟器支持主机与客户端之间的 TCP 和 UDP 端口转发。ADB 使用端口转发与客户端通信：

- **控制台端口**：5554（第一个实例）、5556（第二个），依此类推。
- **ADB 端口**：5555（第一个实例）、5557（第二个），依此类推。

端口转发通过模拟器控制台配置：

```
# Forward host port 8080 to guest port 80
redir add tcp:8080:80

# Forward host port 5000 to guest port 5000
redir add tcp:5000:5000
```

客户端内部的 ADB 守护进程监听一个众所周知的端口。模拟器自动设置转发，使得 `adb devices` 将模拟器实例显示为已连接设备。

### 60.4.5 模拟器间网络通信

网络脚本支持用于模拟器间通信的辅助接口（`eth1`）：

```bash
# Source: device/generic/goldfish/init/init.net.ranchu.sh
# set up the second interface (for inter-emulator connections)
my_ip=`getprop vendor.net.shared_net_ip`
case "$my_ip" in
    "")
    ;;
    *) ifconfig eth1 "$my_ip" netmask 255.255.255.0 up
    ;;
esac
```

当多个模拟器实例需要相互通信时（例如，用于测试多设备场景），可以配置共享网络，使每个实例在 `eth1` 接口上获得唯一 IP。

### 60.4.6 蓝牙网络连接

蓝牙通过 VirtIO 控制台设备进行模拟。初始化脚本为蓝牙设备创建符号链接：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
on property:vendor.qemu.vport.bluetooth=*
    symlink ${vendor.qemu.vport.bluetooth} /dev/bluetooth0

service bt_vhci_forwarder \
    /vendor/bin/bt_vhci_forwarder \
    -virtio_console_dev=/dev/bluetooth0
    class main
    user bluetooth
    group root bluetooth
```

`bt_vhci_forwarder` 服务在 VirtIO 控制台设备和蓝牙 VHCI（虚拟主机控制器接口）驱动程序之间建立桥接，使客户端能够使用模拟器的蓝牙协议栈。
## 60.5 Ranchu 与 Goldfish 内核

### 60.5.1 历史背景

模拟器经历了两个主要的内核世代：

1. **Goldfish 内核**（遗留版本）：一种定制修改的 Linux 内核，包含针对原始模拟器虚拟硬件的 Goldfish 专用设备驱动程序（goldfish_timer、goldfish_fb、goldfish_audio、goldfish_battery 等）。
2. **Ranchu 内核**（现代版本）：一种标准的 GKI（Generic Kernel Image，通用内核映像）内核，使用标准的 VirtIO 设备而非定制的 Goldfish 设备。名称 "ranchu" 是一种金鱼，反映了进化关系。

### 60.5.2 VirtIO 设备迁移

从定制 Goldfish 设备到标准 VirtIO 设备的迁移是一次重大的架构改进：

```mermaid
graph TB
    subgraph "Legacy Goldfish"
        GF_FB["goldfish_fb<br/>(framebuffer)"]
        GF_AUDIO["goldfish_audio"]
        GF_BATTERY["goldfish_battery"]
        GF_NET["goldfish_net"]
        GF_PIPE["goldfish_pipe"]
        GF_TIMER["goldfish_timer"]
    end

    subgraph "Modern Ranchu (VirtIO)"
        V_GPU["virtio-gpu"]
        V_SND["virtio-snd"]
        V_INPUT["virtio-input"]
        V_NET["virtio-net"]
        V_BLK["virtio-blk"]
        V_CONSOLE["virtio-console"]
        V_RNG["virtio-rng"]
        PIPE2["goldfish-pipe<br/>(retained)"]
    end

    GF_FB -.->|replaced by| V_GPU
    GF_AUDIO -.->|replaced by| V_SND
    GF_NET -.->|replaced by| V_NET
    GF_PIPE -.->|retained| PIPE2

    style GF_FB fill:#ffcdd2
    style GF_AUDIO fill:#ffcdd2
    style GF_BATTERY fill:#ffcdd2
    style GF_NET fill:#ffcdd2
    style V_GPU fill:#c8e6c9
    style V_SND fill:#c8e6c9
    style V_NET fill:#c8e6c9
    style V_BLK fill:#c8e6c9
```

goldfish-pipe 设备得以保留，因为它扮演了一个 VirtIO 无法直接实现的独特角色：在客户 HAL 与主机服务之间提供一个高带宽、低延迟的通道，用于传输序列化的 GPU 命令和其他批量数据。

### 60.5.3 内核模块配置

现代 Ranchu 内核使用可加载内核模块来支持 VirtIO 设备。Cuttlefish 开发板配置（使用相同内核）展示了所需的 ramdisk 模块：

```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
RAMDISK_KERNEL_MODULES ?= \
    failover.ko \
    nd_virtio.ko \
    net_failover.ko \
    virtio_dma_buf.ko \
    virtio-gpu.ko \
    virtio_input.ko \
    virtio_net.ko \
    virtio-rng.ko \
```

这些是必须在第一阶段 init 中加载以确保系统启动的模块。稍后加载的其他模块包括：

- `virtio_blk.ko` -- 块设备模拟
- `virtio_console.ko` -- 串行控制台和虚拟端口
- `virtio_pci.ko` -- VirtIO 的 PCI 传输层
- `vmw_vsock_virtio_transport.ko` -- 用于客户-主机通信的 vsock 传输层

- `mac80211_hwsim.ko` -- WiFi 模拟
- `cfg80211.ko`、`mac80211.ko` -- 无线网络栈

### 60.5.4 内核版本选择

在 Android 17 中，Cuttlefish 内核版本不再是一个单一的硬编码值。`device/google/cuttlefish/shared/BoardConfig.mk` 定义了一个默认值，然后按产品选择，多个目标从 release-config 变量中读取其版本：

```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
DEFAULT_TARGET_KERNEL_USE := 6.12

ifneq (,$(findstring cf_gwear_arm,$(PRODUCT_NAME)))
TARGET_KERNEL_USE ?= 6.6
else ifeq (true,$(CLOCKWORK_EMULATOR_PRODUCT))
TARGET_KERNEL_USE ?= 6.1
else ifneq (,$(findstring x86_tv,$(PRODUCT_NAME)))
TARGET_KERNEL_USE ?= 6.1
else ifneq (,$(filter cf_x86_64_desktop,$(PRODUCT_NAME)))
TARGET_KERNEL_USE ?= $(RELEASE_KERNEL_CUTTLEFISH_X86_64_VERSION)
TARGET_KERNEL_DIR ?= $(RELEASE_KERNEL_CUTTLEFISH_X86_64_DIR)
else ifneq (,$(filter cf_arm64_desktop,$(PRODUCT_NAME)))
TARGET_KERNEL_USE ?= $(RELEASE_KERNEL_CUTTLEFISH_ARM64_VERSION)
TARGET_KERNEL_DIR ?= $(RELEASE_KERNEL_CUTTLEFISH_ARM64_DIR)
else
TARGET_KERNEL_USE ?= $(DEFAULT_TARGET_KERNEL_USE)
endif
```

通用手机目标的默认版本是 6.12。较旧的外形因素被固定在长期支持内核上（Wear OS 使用 6.6，clockwork 模拟器和 x86 TV 使用 6.1）。最有趣的情况是 **桌面** 目标：它从 `RELEASE_KERNEL_CUTTLEFISH_*` release-config 变量中读取其版本和目录，然后从单独的桌面特定树中获取其内核和模块，而非共享的预编译文件：

```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
ifneq (,$(filter cf_x86_64_desktop cf_arm64_desktop,$(PRODUCT_NAME)))
SYSTEM_DLKM_SRC ?= device/google/desktop/cuttlefish-$(TARGET_KERNEL_ARCH)-kernels/$(TARGET_KERNEL_USE)/$(TARGET_KERNEL_DIR)/system_dlkm
KERNEL_MODULES_PATH ?= device/google/desktop/cuttlefish-$(TARGET_KERNEL_ARCH)-kernels/$(TARGET_KERNEL_USE)/$(TARGET_KERNEL_DIR)/vendor_dlkm
else
SYSTEM_DLKM_SRC ?= kernel/prebuilts/$(TARGET_KERNEL_USE)/$(TARGET_KERNEL_ARCH)
KERNEL_MODULES_PATH ?= \
    kernel/prebuilts/common-modules/virtual-device/$(TARGET_KERNEL_USE)/$(subst _,-,$(TARGET_KERNEL_ARCH))
endif

TARGET_KERNEL_PATH ?= $(SYSTEM_DLKM_SRC)/kernel-$(TARGET_KERNEL_USE)
```

对于桌面以外的所有目标，预编译内核存储在 `kernel/prebuilts/` 下，而 `common-modules/virtual-device/` 目录包含专门为虚拟设备使用构建的内核模块。

### 60.5.5 ZRAM 和内存配置

Ranchu 内核启用 zram 进行内存压缩：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
on early-init
    exec u:r:modprobe:s0 -- /system/bin/modprobe -a -d \
        /system/lib/modules zram.ko

on init
    write /sys/block/zram0/comp_algorithm lz4
    write /proc/sys/vm/page-cluster 0

on sys-boot-completed-set && property:persist.sys.zram_enabled=1
    swapon_all /vendor/etc/fstab.${ro.hardware}
```

zram 压缩使用 LZ4 实现快速压缩/解压缩。`page-cluster 0` 设置告诉内核每次从交换区读取一页，这对于 zram 是最优的，因为没有寻道惩罚。

---
## 60.6 Cuttlefish：适用于云环境的替代方案

### 60.6.1 什么是 Cuttlefish？

Cuttlefish 是一个可配置的虚拟 Android 设备，它在云环境中运行，无需物理显示屏、音频设备或任何特定于硬件的设施。Goldfish/Ranchu 主要面向 Android Studio 模拟器（带有图形用户界面的桌面应用程序），而 Cuttlefish 则专为服务器端用例设计：持续集成/持续交付（CI/CD）、自动化测试、云游戏以及远程机器上的开发。

**位置：** `device/google/cuttlefish/`

### 60.6.2 架构对比

```mermaid
graph TB
    subgraph "Goldfish / Ranchu"
        GF_EMU["Android Emulator<br/>(QEMU + UI)"]
        GF_GUEST["Android Guest"]
        GF_DISPLAY["Desktop Window"]
        GF_CTRL["Extended Controls UI"]
    end

    subgraph "Cuttlefish"
        CF_CVD["CVD (Cuttlefish Virtual Device)"]
        CF_GUEST["Android Guest"]
        CF_WEBRTC["WebRTC Display"]
        CF_ADB["ADB / CLI Control"]
        CF_HOST["Host Tooling<br/>(launch_cvd, stop_cvd)"]
    end

    GF_EMU --> GF_GUEST
    GF_EMU --> GF_DISPLAY
    GF_EMU --> GF_CTRL

    CF_CVD --> CF_GUEST
    CF_CVD --> CF_WEBRTC
    CF_CVD --> CF_ADB
    CF_HOST --> CF_CVD

    style GF_EMU fill:#fff3e0
    style CF_CVD fill:#e8f5e9
```

| 特性 | Goldfish/Ranchu | Cuttlefish |
|---------|----------------|------------|
| 主要用途 | 桌面开发 | 云/持续集成（CI） |
| 显示 | 桌面窗口 | WebRTC 或虚拟网络计算（VNC） |
| 音频 | 宿主机音频输出 | 虚拟音频 |
| 图形处理器（GPU） | 宿主机 GPU 透传 | virtio-gpu / SwiftShader |
| 网络 | 用户态（SLIRP） | 网络TAP / 桥接 |
| 多实例 | 多个进程 | `launch_cvd --num_instances=N` |
| 无线更新（OTA） | 不支持 | 支持 A/B 更新 |
| 快照 | QEMU 快照 | 非主要特性 |
| 设备形态 | 手机、平板、折叠屏、可穿戴设备、电视 | 手机、折叠屏、平板（pc）、电视、汽车、可穿戴设备、桌面 |
| 架构 | x86_64、ARM64、RISC-V | x86_64、ARM64、RISC-V |

### 60.6.3 Cuttlefish 设备构建目标

`device/google/cuttlefish/AndroidProducts.mk` 枚举了构建目标。每个产品名称遵循 `aosp_cf_<架构>_<形态>` 的约定，并指向 `vsoc_*` 设备目录下的一个精简 `aosp_cf.mk`。前缀“vsoc”代表“虚拟片上系统（Virtual System on Chip）”。Android 17 代码树中的设备目录如下：

| 目录 | 架构/变体 |
|-----------|------------------------|
| `vsoc_x86_64/` | x86_64（支持 32 位） |
| `vsoc_x86_64_only/` | x86_64，仅 64 位 |
| `vsoc_x86_64_pgagnostic/` | x86_64，与页面大小无关（4KB/16KB） |
| `vsoc_x86_64_minidroid/` | 最小化的 x86_64 |
| `vsoc_x86_64_host/` | x86_64 宿主机侧构建 |
| `vsoc_arm64/` | ARM64（支持 32 位） |
| `vsoc_arm64_only/` | ARM64，仅 64 位 |
| `vsoc_arm64_pgagnostic/` | ARM64，与页面大小无关 |
| `vsoc_arm64_minidroid/` | 最小化的 ARM64 |
| `vsoc_arm/` 和 `vsoc_arm_minidroid/` | 32 位 ARM |
| `vsoc_riscv64/` | RISC-V 64 位 |
| `vsoc_riscv64_minidroid/` | 最小化的 RISC-V |

形态从这些目录中展开。在 Android 17 中，产品目录已远超出了手机/平板这一对，`aosp_cf_*` 产品列表现在涵盖手机、折叠屏、平板（`pc`）、电视、可穿戴设备、汽车（多个 `auto_*` 布局）以及新的 **桌面** 目标：

| 产品 | 设备目录 | 说明 |
|---------|-----------|-------|
| `aosp_cf_x86_64_phone` | `vsoc_x86_64/phone/` | 规范的 CI 参考目标 |
| `aosp_cf_x86_64_foldable` | `vsoc_x86_64_only/phone/` | `aosp_cf_foldable.mk` 覆盖 |
| `aosp_cf_x86_64_pc` | `vsoc_x86_64_only/pc/` | 大屏幕/平板布局 |
| `aosp_cf_x86_64_tv` | `vsoc_x86_64_only/tv/` | Android TV |
| `aosp_cf_x86_64_wear` | `vsoc_x86_64_only/wear/` | Wear OS |
| `aosp_cf_x86_64_auto` (+ `auto_md`、`auto_mdnd`、`auto_dd`、`auto_portrait`，...) | `vsoc_x86_64_only/auto*/` | 汽车，多显示变体 |
| `aosp_cf_x86_64_desktop` | `vsoc_x86_64_only/desktop/` | Android 17 新增 |
| `aosp_cf_arm64_phone` / `aosp_cf_arm64_auto` | `vsoc_arm64*/` | ARM 等效目标 |
| `aosp_cf_riscv64_phone` / `_wear` / `_slim` | `vsoc_riscv64*/` | RISC-V |

#### 桌面目标（Android 17）

`aosp_cf_x86_64_desktop` 是 Android 17 中一个值得注意的新增目标。其产品 makefile `device/google/cuttlefish/vsoc_x86_64_only/desktop/aosp_cf.mk` 继承了桌面专用的供应商栈（`device/google/cuttlefish/shared/desktop/common_x86.mk` 和 `aosp_device_vendor.mk`），并设置 `PRODUCT_MODEL := Cuttlefish AOSP x86_64 Desktop`。两个特点使其与手持目标区分开来：

```makefile
# Source: device/google/cuttlefish/vsoc_x86_64_only/desktop/aosp_cf.mk
PRODUCT_NAME := aosp_cf_x86_64_desktop
PRODUCT_DEVICE := vsoc_x86_64_only

# Ika uses ndk-translation only.
AL_BINARY_TRANSLATION_MODE := ndk_translation_only

# ARC/Auto/Desktop - don't use compressed apks.
UNCOMPRESS_CHROME_WEBVIEW = true
```

桌面目标还从单独的位置获取其内核，而不是共享的 `kernel/prebuilts/` 树（参见第 60.5.4 节），这反映了桌面 Android 工程有自己的内核分支。

### 60.6.4 宿主机工具集

Cuttlefish 包含一套丰富的宿主机侧工具，位于 `device/google/cuttlefish/host/commands/`。这些工具会构建到 `cvd-host_package.tar.gz` 制品中，与客户机镜像一起运行：

| 工具 | 用途 |
|------|---------|
| `start/` | 启动虚拟设备（构建 `cvd_internal_start`，符号链接为 `launch_cvd`） |
| `stop/` | 停止虚拟设备 |
| `run_cvd/` | 核心虚拟设备运行时，拥有 crosvm 和辅助守护进程 |
| `assemble_cvd/` | 组装磁盘镜像并生成虚拟机监控器（VMM）配置 |
| `status/` 和 `restart_cvd/` | 查询和重启运行中的实例 |
| `cvd_env/` | gRPC 环境管理 |
| `process_sandboxer/` | 将宿主机守护进程封装在 seccomp 沙箱中（Android 17 新增） |
| `console_forwarder/` | 串行控制台转发 |
| `kernel_log_monitor/` | 内核日志监控 |
| `log_tee/` | 日志 tee 和转发 |
| `logcat_receiver/` | 从客户机接收 logcat |
| `modem_simulator/` | 用于电话功能的调制解调器模拟 |
| `gnss_grpc_proxy/` | 通过 gRPC 的全球导航卫星系统（GNSS）数据代理 |
| `display/` | 显示管理 |
| `screen_recording_server/` | 屏幕录制服务 |
| `record_cvd/` | 录制工具 |
| `secure_env/` | 安全环境（KeyMint、Gatekeeper、TPM） |
| `sensors_simulator/` | 传感器模拟 |
| `vhost_user_input/` | vhost-user 输入设备后端 |
| `casimir_control_server/` | 近场通信（NFC，Casimir）控制 |
| `jcardsim/` | 用于安全元件 / eSIM 的 Java 卡模拟器 |
| `health/` | 设备健康监控 |
| `host_bugreport/` | 错误报告收集 |
| `metrics/` | 指标收集 |
| `snapshot_util_cvd/` | 快照管理 |
| `powerbtn_cvd/` | 电源按钮模拟 |
| `powerwash_cvd/` | 恢复出厂设置模拟 |
| `cvd_send_sms/` | 短信注入 |
| `cvd_update_location/` / `cvd_import_locations/` | 位置更新注入 |

注意，宿主机工具的故事发生了显著变化。编排用的 `cvd` 前端和 Debian 打包不再位于 AOSP 的 `device/google/cuttlefish` 树中；它们被移到了独立的 `github.com/google/android-cuttlefish` 仓库。`device/google/cuttlefish/README.md` 的开头几行现在引导开发者前往那里：

```
# Source: device/google/cuttlefish/README.md
For all host tools development please refer to
https://github.com/google/android-cuttlefish/blob/main/docs/HostToolsMigration.md
```

更早的指南中引用的旧版 `acloud` 启动器在 Android 17 中根本不属于这个树——本地启动直接通过 `launch_cvd`（来自宿主机包）或通过外部仓库的 `cvd` 进行。

### 60.6.5 板级配置差异

Cuttlefish 板级配置（`device/google/cuttlefish/shared/BoardConfig.mk`）在几个重要方面与 Goldfish 不同：

**A/B OTA 支持：**
```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
AB_OTA_UPDATER := true
```

**更多动态分区：**
```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
BOARD_SUPER_PARTITION_SIZE := 8589934592  # 8GB
BOARD_SUPER_PARTITION_GROUPS := \
    google_system_dynamic_partitions \
    google_vendor_dynamic_partitions
BOARD_GOOGLE_SYSTEM_DYNAMIC_PARTITIONS_PARTITION_LIST := \
    product system system_ext system_dlkm
BOARD_GOOGLE_VENDOR_DYNAMIC_PARTITIONS_PARTITION_LIST := \
    odm vendor vendor_dlkm odm_dlkm
```

**独立的 ODM 和 vendor_dlkm 分区：**
```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
BOARD_USES_ODMIMAGE := true
BOARD_USES_VENDOR_DLKMIMAGE := true
BOARD_USES_ODM_DLKMIMAGE := true
BOARD_USES_SYSTEM_DLKMIMAGE := true
```

**内核命令行定制：**
```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
BOARD_KERNEL_CMDLINE += printk.devkmsg=on
BOARD_KERNEL_CMDLINE += audit=1
BOARD_KERNEL_CMDLINE += panic=-1
BOARD_KERNEL_CMDLINE += 8250.nr_uarts=1
BOARD_KERNEL_CMDLINE += binder.impl=rust
BOARD_KERNEL_CMDLINE += cma=0
BOARD_KERNEL_CMDLINE += firmware_class.path=/vendor/etc/
BOARD_KERNEL_CMDLINE += loop.max_part=7
BOARD_KERNEL_CMDLINE += init=/init
BOARD_BOOTCONFIG += androidboot.hardware=cutf_cvm
```

值得注意的 Cuttlefish 专用内核参数：

- `binder.impl=rust` — 使用 Rust 的 Binder 驱动实现。
- `cma=0` — 禁用连续内存分配器（Contiguous Memory Allocator，在虚拟机中不需要）。
- `panic=-1` — 内核恐慌时立即重启。

### 60.6.6 Cuttlefish 快速入门

来自官方 `device/google/cuttlefish/README.md`：

```bash
# 1. Ensure KVM is available
grep -c -w "vmx\|svm" /proc/cpuinfo

# 2. Install host packages
sudo apt install -y git devscripts config-package-dev \
    debhelper-compat golang curl
git clone https://github.com/google/android-cuttlefish
cd android-cuttlefish
./tools/buildutils/build_packages.sh
sudo dpkg -i ./cuttlefish-base_*_*64.deb || sudo apt-get install -f
sudo dpkg -i ./cuttlefish-user_*_*64.deb || sudo apt-get install -f
sudo usermod -aG kvm,cvdnetwork,render $USER
sudo reboot

# 3. Download images from ci.android.com
# 4. Launch
mkdir cf && cd cf
tar xvf /path/to/cvd-host_package.tar.gz
unzip /path/to/aosp_cf_x86_64_phone-img-xxxxxx.zip
HOME=$PWD ./bin/launch_cvd

# 5. Access via WebRTC at https://localhost:8443
# 6. Debug with ADB
./bin/adb -e shell

# 7. Stop
HOME=$PWD ./bin/stop_cvd
```

### 60.6.7 Cuttlefish VirtIO 模块依赖

Cuttlefish 板级配置展示了虚拟设备所需的完整 VirtIO 栈。模块分为 ramdisk（第一阶段初始化）和供应商分区（第二阶段初始化）：

**Ramdisk 模块（启动必需）：**

```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
RAMDISK_KERNEL_MODULES ?= \
    failover.ko \
    nd_virtio.ko \
    net_failover.ko \
    virtio_dma_buf.ko \
    virtio-gpu.ko \
    virtio_input.ko \
    virtio_net.ko \
    virtio-rng.ko \
```

这些模块必须在第一阶段初始化时可用，因为：

- `virtio-gpu.ko` — 显示输出所需
- `virtio_net.ko` — 供应期间网络访问所需
- `virtio_input.ko` — 输入事件所需
- `nd_virtio.ko` — VirtIO NUMA 距离支持
- `virtio-rng.ko` — 随机数生成（加密初始化所需）

**传输模块：**

```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
BOARD_VENDOR_RAMDISK_KERNEL_MODULES += \
    $(SYSTEM_VIRTIO_PREBUILTS_PATH)/virtio_blk.ko \
    $(SYSTEM_VIRTIO_PREBUILTS_PATH)/virtio_console.ko \
    $(SYSTEM_VIRTIO_PREBUILTS_PATH)/virtio_pci.ko \
    $(SYSTEM_VIRTIO_PREBUILTS_PATH)/vmw_vsock_virtio_transport.ko
```

当运行在 PCI 总线（对于 x86 上的 QEMU 就是这种情况）上时，VirtIO PCI 传输模块是所有 VirtIO 设备的基础。在 ARM 上，可能会使用 VirtIO MMIO 传输（`virtio_mmio.ko`）代替。

**WiFi 模块（mac80211 栈）：**

```makefile
# Source: device/google/cuttlefish/shared/BoardConfig.mk
BOARD_VENDOR_RAMDISK_KERNEL_MODULES += \
    $(wildcard $(SYSTEM_DLKM_SRC)/cfg80211.ko) \
    $(wildcard $(SYSTEM_DLKM_SRC)/libarc4.ko) \
    $(wildcard $(SYSTEM_DLKM_SRC)/mac80211.ko) \
    $(wildcard $(SYSTEM_DLKM_SRC)/rfkill.ko) \
    $(wildcard $(KERNEL_MODULES_PATH)/mac80211_hwsim.ko)
```

`mac80211_hwsim` 模块提供软件模拟的 WiFi 无线电。该模块在第一阶段初始化时加载，参数为 `mac80211_hwsim.radios=0`，以避免创建不需要的无线电；实际的无线电创建稍后由 `mac80211_create_radios` 工具完成。

### 60.6.8 Cuttlefish 与 Goldfish：架构差异

```mermaid
graph TB
    subgraph "Goldfish Architecture"
        GF_QEMU["QEMU Process<br/>(single binary)"]
        GF_UI["Emulator UI<br/>(Qt/SDL)"]
        GF_GUEST["Guest Android"]

        GF_QEMU --> GF_GUEST
        GF_QEMU --> GF_UI
    end

    subgraph "Cuttlefish Architecture"
        CF_LAUNCH["launch_cvd<br/>(orchestrator)"]
        CF_CVD["run_cvd<br/>(VM manager)"]
        CF_WEBRTC["WebRTC Server"]
        CF_MODEM["Modem Simulator"]
        CF_GNSS["GNSS Proxy"]
        CF_LOG["Log Monitors"]
        CF_GUEST2["Guest Android"]

        CF_LAUNCH --> CF_CVD
        CF_LAUNCH --> CF_WEBRTC
        CF_LAUNCH --> CF_MODEM
        CF_LAUNCH --> CF_GNSS
        CF_LAUNCH --> CF_LOG
        CF_CVD --> CF_GUEST2
    end

    style GF_QEMU fill:#fff3e0
    style CF_LAUNCH fill:#e8f5e9
```

关键的架构差异：Goldfish 是一个单体的 QEMU 进程，处理所有事情（虚拟机、显示、设备模拟），而 Cuttlefish 使用微服务架构，每个功能（虚拟机管理、显示、调制解调器、GNSS、日志记录）作为独立进程运行。这使得 Cuttlefish 更加模块化且易于调试，但设置也更复杂。

### 60.6.9 何时使用哪个

| 场景 | 推荐方案 |
|----------|------------|
| Android Studio 开发 | Goldfish/Ranchu（模拟器） |
| 带用户界面的本地调试 | Goldfish/Ranchu（模拟器） |
| CI/CD 自动化测试 | Cuttlefish |
| 基于云的开发 | Cuttlefish |
| 性能测试 | Cuttlefish（更具确定性） |
| CTS/VTS 测试 | Cuttlefish（主要参考） |
| 多实例测试 | Cuttlefish |
| 基于快照的工作流 | Goldfish/Ranchu（模拟器） |
| 折叠屏设备测试 | 两者（Goldfish 拥有更丰富的用户界面） |
| 汽车 / 电视 / 可穿戴设备 | Cuttlefish（更多设备形态） |

Cuttlefish 逐渐成为 AOSP 中主要的虚拟参考设备。Google 内部将其用于连续测试，并且对于不需要 Android Studio 模拟器交互式图形用户界面（GUI）功能的平台开发者来说，它是推荐的目标。

### 60.6.10 Crosvm 设备架构

Cuttlefish 的默认虚拟机监控器（VMM）是 **crosvm**（Chrome OS 虚拟机监控器），一个基于 Rust 的 VMM，最初为 Chrome OS 开发。虚拟机管理器代码位于 `device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp`（1076 行），它使用所有 virtio 设备参数构建 crosvm 命令行。

#### Virtio 设备映射

暴露给客户机的每个输入/输出（I/O）设备都是一个通过 PCI 传输的 virtio 设备：

```mermaid
graph TB
    subgraph Guest["Cuttlefish Guest VM"]
        K["Linux Kernel"]
        K --> VG["virtio-gpu.ko<br/>PCI 00:02.0"]
        K --> VN["virtio-net.ko<br/>PCI 00:01.1-3"]
        K --> VI["virtio-input.ko"]
        K --> VB["virtio-blk.ko"]
        K --> VS["vsock.ko"]
        K --> VR["virtio-rng.ko"]
        K --> VC["virtio-console.ko<br/>18 HVC ports"]
    end

    subgraph Host["Cuttlefish Host"]
        CROSVM["crosvm"]
        CROSVM --> WGPU["vhost-user-gpu<br/>Wayland + gfxstream"]
        CROSVM --> VTAP["TAP device<br/>vhost-net"]
        CROSVM --> VINP["vhost-user-input<br/>keyboard/mouse/touch"]
        CROSVM --> VBLK["Composite Disk<br/>system + data"]
        CROSVM --> VVSOCK["vhost-device-vsock"]
        CROSVM --> VRNG["Built-in RNG"]
        CROSVM --> VCON["Serial sockets<br/>to host daemons"]
    end

    VG <-.->|"PCI"| CROSVM
    VN <-.->|"PCI"| CROSVM
    VI <-.->|"PCI"| CROSVM
    VB <-.->|"PCI"| CROSVM
    VS <-.->|"PCI"| CROSVM
    VR <-.->|"PCI"| CROSVM
    VC <-.->|"PCI"| CROSVM
```

#### PCI 插槽分配

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/vm_manager.h:79-91
static constexpr int kMaxDisks = 3;
static const int kDefaultNumBootDevices = 2;
static constexpr const int kNetPciDeviceNum = 1;   // Network on PCI slot 1
static constexpr const int kGpuPciSlotNum = 2;     // GPU on PCI slot 2
```

网络接口被分配了 PCI 插槽 1 上的子地址：

| 接口 | PCI 地址 | TAP 设备 | 用途 |
|---|---|---|---|
| 移动网络 | 00:01.1 | `cvd-mtap-NN` | 蜂窝数据模拟 |
| 以太网 | 00:01.2 | `cvd-etap-NN` | 有线网络 |
| WiFi | 00:01.3 | `cvd-wtap-NN` | 无线（可选） |

### 60.6.11 Vhost-User 设备模型

Cuttlefish 使用 **vhost-user** 协议将设备后端作为独立的宿主机进程运行，而不是在 crosvm 进程内部。这提供了更好的隔离性、独立的可重启性，并允许设备后端用不同语言编写（输入设备用 Rust，音频服务器用 C++）。

```mermaid
graph LR
    subgraph crosvm["crosvm process"]
        VQ["Virtqueue<br/>ring buffer"]
    end

    subgraph vhost["vhost-user process"]
        DEV["Device Backend<br/>(GPU / Input / Block)"]
    end

    VQ <-->|"Unix socket<br/>vhost-user protocol"| DEV
```

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_builder.h:71-72
void AddVhostUser(const std::string& type, const std::string& socket_path,
                  int max_queue_size = 256);
```

支持的 vhost-user 设备类型：

| 类型 | 后端进程 | 套接字路径 | 用途 |
|---|---|---|---|
| `gpu` | vhost-user-gpu | `gpu_socket_path()` | 图形渲染 |
| `input` | vhost_user_input（Rust） | `keyboard_socket_path()` 等 | 输入事件 |
| `vsock` | vhost-device-vsock | `vhost_user_vsock_path()` | 宿主机-客户机通信 |
| `block` | vhost-user-block | 磁盘套接字 | 存储（仅磁盘 2） |
| `mac80211-hwsim` | WiFi 模拟器 | hwsim 套接字 | WiFi 无线电模拟 |

默认的 virtqueue 大小为 256 个条目（必须是 2 的幂）。

### 60.6.12 HVC 端口映射

Cuttlefish 使用 **Hypervisor 虚拟控制台（Hypervisor Virtual Console，HVC）** 端口来隧道传输客户机硬件抽象层（HAL）与宿主机侧守护进程之间的通信。每个 HVC 端口在客户机中显示为 `/dev/hvcN`。在 Android 17 中，映射扩展到 20 个端口（`/dev/hvc0` 到 `/dev/hvc19`）。端口在 `crosvm_manager.cpp` 中以固定顺序分配；即使某个特性的端口被禁用，也会分配一个 sink 端口，以保持 PCI 设备标识符稳定：

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp:769-945
```

| 端口 | 客户机设备 | 宿主机端点 | 用途 |
|---|---|---|---|
| `/dev/hvc0` | 内核控制台 | `kernel_log_pipe` | 内核输出 |
| `/dev/hvc1` | 串行控制台 | `console_pipe` | Android 串行控制台 |
| `/dev/hvc2` | Logcat | `logcat_pipe` | 系统日志转发 |
| `/dev/hvc3` | Keymaster | `secure_env` 守护进程 | C++ 版 KeyMaster HAL |
| `/dev/hvc4` | Gatekeeper | `secure_env` 守护进程 | 锁屏验证 |
| `/dev/hvc5` | 蓝牙 | `root_canal` 模拟器 | 蓝牙 HCI 通道 |
| `/dev/hvc6` | GNSS | `gnss_grpc_proxy` | GPS/GNSS 位置数据 |
| `/dev/hvc7` | 位置 | 位置守护进程 | 注入的位置修复 |
| `/dev/hvc8` | ConfirmationUI | Trusty 集成 | 安全确认对话框 |
| `/dev/hvc9` | UWB | UWB 守护进程 | 超宽带测距 |
| `/dev/hvc10` | OEMLock | OEMLock 守护进程 | OEM 引导加载程序解锁 |
| `/dev/hvc11` | KeyMint | `secure_env` 守护进程 | Rust 版 KeyMint HAL |
| `/dev/hvc12` | NFC | NFC 守护进程 | NFC 模拟 |
| `/dev/hvc13` | （未用） | sink | 保留给将来使用 |
| `/dev/hvc14` | MCU 控制 | MCU 守护进程 | 微控制器控制 |
| `/dev/hvc15` | MCU UART | MCU 守护进程 | 微控制器串行 |
| `/dev/hvc16` | Ti50 TPM | TPM 守护进程 | TPM FIFO 命令 |
| `/dev/hvc17` | JCardSim | Java 卡模拟器 | eSIM/安全元件 |
| `/dev/hvc18` | 传感器控制 | `sensors_simulator` | 传感器启用/配置命令 |
| `/dev/hvc19` | 传感器数据 | `sensors_simulator` | 传感器采样流 |

与早期版本相比，有两个变化很突出：曾经位于 `/dev/hvc13` 的单一传感器端口已被拆分为 **控制** 通道（`/dev/hvc18`）和 **数据** 通道（`/dev/hvc19`），并且 `/dev/hvc13` 现在明确留空（源代码中的注释标记为“随意使用”）。

每个 HVC 端口在宿主机侧由一个管道或 Unix 套接字支持。构建器暴露了四个辅助函数，都接受字符串形式的有名管道（FIFO）/套接字路径：

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_builder.h:42-45
void AddHvcSink();                                            // null device (unused port)
void AddHvcReadOnly(const std::string& output, bool console = false); // one-way (kernel logs)
void AddHvcReadWrite(const std::string& output, const std::string& input); // bidirectional
void AddHvcSocket(const std::string& socket);                 // Unix socket
```

### 60.6.13 GPU 管线与显示模式

Cuttlefish 支持多种 GPU 渲染模式，通过 `--gpu_mode` 标志配置。Android 17 中 `assemble_cvd` 接受的全部模式集合为 `{auto, custom, drm_virgl, gfxstream, gfxstream_guest_angle, gfxstream_guest_angle_host_swiftshader, gfxstream_guest_angle_host_lavapipe, guest_swiftshader}`（来自 `device/google/cuttlefish/host/commands/assemble_cvd/flags.cc`）：

| 模式 | 描述 |
|---|---|
| `auto` | 为检测到的宿主机 GPU 选择最佳可用模式 |
| `gfxstream` | 通过 gfxstream 协议进行的宿主机 GPU 透传 |
| `gfxstream_guest_angle` | 客户机中的 ANGLE，通过 gfxstream 传输到宿主机 GPU |
| `gfxstream_guest_angle_host_swiftshader` | 客户机中的 ANGLE，宿主机上的 SwiftShader |
| `gfxstream_guest_angle_host_lavapipe` | 客户机中的 ANGLE，宿主机上的 Mesa lavapipe |
| `drm_virgl` | Virgl3D — 通过 virtio-gpu DRM 转发的 OpenGL 命令 |
| `guest_swiftshader` | 客户机中的纯软件渲染（SwiftShader Vulkan） |
| `custom` | 调用者提供明确的 GPU 设备配置 |

Virtio GPU worker 是在进程内运行还是作为独立的 `vhost-user-gpu` 后端运行，是第二个正交的选择，由 `--gpu_vhost_user_mode={auto, on, off}` 控制。

#### 显示架构

```mermaid
graph LR
    subgraph Guest["Guest VM"]
        APP["Android App"] --> SF["SurfaceFlinger"]
        SF --> HWC["HWComposer HAL"]
        HWC --> VGPU["virtio-gpu driver"]
    end

    subgraph Host["Host"]
        VHGPU["vhost-user-gpu"] --> WAYLAND["Wayland Compositor"]
        WAYLAND --> WEB["WebRTC Server"]
        WAYLAND --> DISP["Local Display"]
    end

    VGPU <-->|"virtio-gpu<br/>PCI 00:02.0"| VHGPU
    WEB -->|"Browser"| USER["Developer Browser"]
```

gfxstream 模式通过将 OpenGL ES / Vulkan 命令直接转发到宿主机 GPU 驱动程序，实现了接近原生的 GPU 性能。virtio-gpu 设备充当传输通道，而不是 GPU 模拟器。

Wayland 合成器接收渲染帧，并可将它们转发到：

- **WebRTC** — 流式传输到浏览器（云用例）
- **本地显示** — 在宿主机屏幕上直接渲染

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp:474-495
// Display configuration with width, height, DPI, and refresh rate
// Frames sent via Wayland socket to compositor
```

### 60.6.14 网络架构

#### TAP 设备和桥接配置

Cuttlefish 在宿主机上为每个网络接口创建 TAP（网络 tap）设备，将客户机 virtio-net 桥接到宿主机网络：

```mermaid
graph LR
    subgraph Guest["Guest VM"]
        RMIL["RIL<br/>Mobile Data"] --> VN1["virtio-net<br/>00:01.1"]
        ETH["EthernetManager"] --> VN2["virtio-net<br/>00:01.2"]
        WIFI["WiFi<br/>mac80211_hwsim"] --> VN3["virtio-net<br/>00:01.3"]
    end

    subgraph Host["Host"]
        TAP1["cvd-mtap-NN"] --> BR["Network Bridge"]
        TAP2["cvd-etap-NN"] --> BR
        TAP3["cvd-wtap-NN"] --> BR
        BR --> HOST_NET["Host Network"]
    end

    VN1 <--> TAP1
    VN2 <--> TAP2
    VN3 <--> TAP3
```

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp:707-727
// Mobile TAP:   PCI 00:01:01
// Ethernet TAP: PCI 00:01:02
// WiFi TAP:     auto-assigned PCI (optional)
```

#### WiFi 模拟

Cuttlefish 支持两种 WiFi 模拟模式：

1. **TAP 桥接** — 简单的网络桥接（无 WiFi 特定行为）
2. **mac80211_hwsim** — 模拟 802.11 无线电的内核模块，支持在虚拟机内进行真实的 WiFi 扫描、关联和 WPA 认证

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp
// WiFi via mac80211_hwsim when config.virtio_mac80211_hwsim() is true
```

#### vhost-net 加速

启用时，`vhost-net` 将网络数据包处理从 crosvm 用户空间移至宿主机内核，显著提高网络吞吐量：

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp:596-598
if (instance.vhost_net()) {
    crosvm_cmd.Cmd().AddParameter("--vhost-net");
}
```

### 60.6.15 客户机硬件抽象层（HAL）

在客户机侧，桥接 Android HAL 接口与宿主机侧守护进程（通过 virtio 设备、vsock 或 HVC 串行端口）的 HAL 位于 `device/google/cuttlefish/guest/hals/`。在 Android 17 中，集合发生了变化。17 代码树中存在的目录是：

```
device/google/cuttlefish/guest/hals/
├── audio/           # virtio-snd / audio server
├── bluetooth/       # HVC -> root_canal simulator
├── camera/          # vsock -> host camera streaming
├── confirmationui/  # HVC -> Trusty integration
├── gatekeeper/      # HVC -> secure_env daemon
├── gralloc/         # Graphics buffer allocation
├── health/          # Battery/charge monitoring
├── hostapd/         # WiFi access-point daemon
├── identity/        # Identity credential HAL
├── ir/              # Consumer IR
├── keymint/         # HVC -> secure_env (KeyMint)
├── light/           # vsock -> light control (Rust)
├── nfc/             # HVC -> NFC daemon
├── npu/             # NPU scheduling HAL (Rust, new in 17)
├── oemlock/         # HVC -> OEM unlock
├── secure_element/  # eSIM / secure chip access
├── vehicle/         # vsock -> automotive VHAL
├── virtio_media/    # virtio-media V4L2 camera/codec provider
└── vulkan/          # Graphics support
```

两个早期条目已消失：不再有专用的 `ril/` HAL 目录（电话功能通过宿主机 `modem_simulator` 经过 HVC 端口进行），也没有 `sensors/` 目录（传感器桥接由宿主机 `sensors_simulator` 通过上述的 `/dev/hvc18` 和 `/dev/hvc19` 端口驱动）。Android 17 中值得注意的新增是 **`npu/`** 调度 HAL 和 **`virtio_media/`** 提供者。

每个客户机 HAL 通常会读/写一个 virtio-console 设备（`/dev/hvcN`）或与其宿主机侧对应组件建立 vsock 连接。暴露给 Android 框架的 HAL 接口与真实硬件 HAL 提供的接口完全相同——虚拟化对上层层透明。

#### 示例：NPU 调度 HAL（Android 17，Rust）

NPU HAL 是真正新增的客户机 HAL 之一。它用 Rust 编写，实现了 `android.hardware.npu` 调度接口，注册了一个 `IScheduling/default` 服务，以便 Cuttlefish 暴露一个具备 NPU 能力的表面来测试 NPU 框架路径：

```rust
// Source: device/google/cuttlefish/guest/hals/npu/main.rs
//! This implements the NPU Scheduling Service for Cuttlefish.
use android_hardware_npu::aidl::android::hardware::npu::IScheduling::{
    BnScheduling, IScheduling};
const LOG_TAG: &str = "android.hardware.npu";
```

```xml
<!-- Source: device/google/cuttlefish/guest/hals/npu/android.hardware.npu-service.xml -->
<fqname>IScheduling/default</fqname>
```

#### 示例：通过 vsock 的相机 HAL

相机 HAL 通过 vsock 从宿主机流式传输帧，允许宿主机摄像头用作客户机的相机：

```cpp
// Source: device/google/cuttlefish/guest/hals/camera/vsock_camera_server.cpp
// Receives MJPEG/H264 frames from host over vsock
// Exposes standard Camera2 HAL interface to CameraService
```

#### 示例：灯光 HAL（Rust）

灯光 HAL 用 Rust 实现。其入口点注册了一个 `ILights` 绑定器服务，`lights` 模块实现了控制通知指示灯、背光等类似指示器的接口：

```rust
// Source: device/google/cuttlefish/guest/hals/light/main.rs
//! This implements the Lights Service for Cuttlefish.
use android_hardware_light::aidl::android::hardware::light::ILights::{
    BnLights, ILights};
mod lights;
use lights::LightsService;
```

### 60.6.16 宿主机微服务编排

Cuttlefish 作为一组宿主机进程运行，由 `launch_cvd` 和 `run_cvd` 编排。`device/google/cuttlefish/host/commands/` 包含大约 45 个宿主机工具目录；一个给定的实例会根据其配置启动所需子集（VMM 加上显示、调制解调器、GNSS、传感器、安全、日志记录和输入守护进程）：

```mermaid
graph TB
    LAUNCH["launch_cvd<br/>Orchestrator"]
    LAUNCH --> ASSEMBLE["assemble_cvd<br/>Disk assembly & config"]
    LAUNCH --> RUN["run_cvd<br/>VM runtime manager"]

    RUN --> CROSVM["crosvm<br/>VMM"]
    RUN --> WEBRTC["webrtc_server<br/>Display streaming"]
    RUN --> MODEM["modem_simulator<br/>RIL backend"]
    RUN --> GNSS["gnss_grpc_proxy<br/>Location"]
    RUN --> SENSORS["sensors_simulator<br/>Accelerometer/gyro"]
    RUN --> SECURE["secure_env<br/>KeyMint/Gatekeeper"]
    RUN --> VHINPUT["vhost_user_input<br/>Keyboard/mouse"]
    RUN --> VHVSOCK["vhost_device_vsock<br/>Host-guest comms"]
    RUN --> CONSOLE["console_forwarder<br/>Serial I/O"]
    RUN --> LOGTEE["log_tee<br/>Log routing"]
    RUN --> TOMB["tombstone_receiver<br/>Crash data"]
    RUN --> ADB_CONN["adb_connector<br/>ADB over network"]

    style CROSVM fill:#e8f5e9,stroke:#2e7d32
    style LAUNCH fill:#fff3e0,stroke:#e65100
```

`assemble_cvd` 步骤从单独的分区镜像（system、vendor、userdata、boot）构建复合磁盘镜像，并生成 crosvm 配置。然后 `run_cvd` 启动 crosvm 和所有支持的守护进程，监控它们的健康状况，并在它们崩溃时重新启动。

### 60.6.17 Vsock：宿主机与客户机之间的粘合剂

Vsock（虚拟套接字）是 Cuttlefish 宿主机与客户机之间主要的通用通信通道。与 HVC 端口（点对点串行通道）不同，vsock 支持具有多路复用端口的、类似 TCP 的任意连接：

```cpp
// Source: device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp:756-766
if (instance.vsock_guest_cid() >= 2) {
    if (instance.vhost_user_vsock()) {
        // vhost-user vsock (separate process)
        crosvm_cmd.AddVhostUser("vsock", socket_path);
    } else {
        // Built-in crosvm vsock
        crosvm_cmd.Cmd().AddParameter("--vsock=cid=",
                                       instance.vsock_guest_cid());
    }
}
```

使用 vsock 的客户机组件包括：

- **相机 HAL** — 从宿主机摄像头流式传输帧
- **灯光 HAL** — 接收灯光状态变化
- **车辆 HAL** — 汽车传感器数据
- **V4L2 streamer** — 视频帧传输
- **套接字代理** — 通用套接字到 vsock 的隧道（`common/frontend/socket_vsock_proxy/`）

### 60.6.18 多实例支持

Cuttlefish 可以在单个宿主机上同时运行多个虚拟设备，每个设备都拥有自己的一组 TAP 设备、vsock CID、HVC 端口和显示：

```bash
# Launch 3 concurrent Cuttlefish instances
launch_cvd --num_instances=3

# Each gets:
#   Instance 1: CID=3, TAP cvd-mtap-01, port 6520
#   Instance 2: CID=4, TAP cvd-mtap-02, port 6521
#   Instance 3: CID=5, TAP cvd-mtap-03, port 6522
```

实例特定的路径由 `CuttlefishConfig::InstanceSpecific` 管理，它为每个实例生成唯一的套接字路径、FIFO 路径和日志目录。这使得在 CI/CD 环境中进行大规模的并行测试成为可能。

---
## 60.7 模拟器特性

### 60.7.1 快照（Snapshots）

快照是 Android 模拟器最强大的功能之一。它们捕获虚拟机的完整状态——CPU 寄存器、内存内容、设备状态和磁盘状态——并将其保存到文件中，以便日后恢复。

```mermaid
graph LR
    subgraph "Snapshot Save"
        VM_STATE["VM State<br/>(CPU, Memory)"]
        DISK_STATE["Disk State<br/>(system, data)"]
        DEV_STATE["Device State<br/>(GPU, audio)"]
        SNAP_FILE["snapshot.pb<br/>+ ram.bin<br/>+ textures/"]
    end

    VM_STATE --> SNAP_FILE
    DISK_STATE --> SNAP_FILE
    DEV_STATE --> SNAP_FILE

    subgraph "Snapshot Load"
        SNAP_FILE2["snapshot.pb<br/>+ ram.bin<br/>+ textures/"]
        RESTORED["Restored VM"]
    end

    SNAP_FILE2 --> RESTORED

    style SNAP_FILE fill:#e8f5e9
    style SNAP_FILE2 fill:#e8f5e9
```

**快照类型：**

1. **快速启动（QuickBoot）快照** —— 在关闭模拟器时自动保存，并在下次打开时恢复。这提供了近乎即时的启动时间（通常为 2-5 秒，而冷启动需要 60 秒以上）。

2. **命名（Named）快照** —— 用户通过扩展控制界面或命令行手动创建。用于保存特定的设备状态（例如“已登录”、“已安装应用”、“特定屏幕”）。

快照存储在模拟器的 AVD（Android Virtual Device，安卓虚拟设备）目录中，通常位于 `~/.android/avd/<name>.avd/snapshots/`。

**快照内容：**

- `snapshot.pb` —— Protocol Buffers 元数据（机器配置、时间戳）
- `ram.bin` —— 完整的客户机 RAM 内容
- `textures/` —— GPU 纹理和缓冲数据
- `<disk>-snapshot.img` —— 写时复制（Copy-on-Write）磁盘覆盖层

### 60.7.2 屏幕录制（Screen Recording）

模拟器支持多种格式的屏幕录制：

- **WebM**（VP8/VP9 视频，Vorbis/Opus 音频）
- **GIF**（动画，用于快速分享）

通过扩展控制界面或 gRPC 控制接口启动录制。在 Cuttlefish 端，`screen_recording_server` 主机命令提供了类似的功能。

### 60.7.3 位置模拟（Location Simulation）

模拟器提供丰富的定位模拟能力：

- **单点** —— 设置特定的纬度/经度
- **路线回放** —— 沿路线回放 GPX 或 KML 文件
- **速度控制** —— 调整回放速度
- **海拔高度** —— 设置自定义海拔值

这些控制通过 QEMU GPS 服务输入到 GNSS HAL（全球导航卫星系统硬件抽象层）中。

### 60.7.4 电池模拟（Battery Simulation）

模拟器模拟虚拟电池，具有可配置的：

- 电量（0-100%）
- 充电状态（正在充电、放电、已充满、未充电）
- 交流/ USB 电源连接状态
- 电池健康状况
- 电池温度

### 60.7.5 多屏显示（Multi-Display）支持

模拟器支持多个虚拟显示屏，使开发者能够测试多屏场景。`MultiDisplayProvider` 包（`device/generic/goldfish/MultiDisplayProvider/`）在客户机端管理显示配置：

```makefile
# Source: device/generic/goldfish/product/multidisplay.mk
PRODUCT_PACKAGES += MultiDisplayProvider

PRODUCT_ARTIFACT_PATH_REQUIREMENT_ALLOWED_LIST += \
    system/lib/libemulator_multidisplay_jni.so \
    system/lib64/libemulator_multidisplay_jni.so \
    system/priv-app/MultiDisplayProvider/MultiDisplayProvider.apk \
```

输入设备配置支持最多 11 个多点触控输入设备（用于 11 个虚拟显示屏）：

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_COPY_FILES += \
    device/generic/goldfish/input/virtio_input_multi_touch_1.idc:... \
    device/generic/goldfish/input/virtio_input_multi_touch_2.idc:... \
    ...
    device/generic/goldfish/input/virtio_input_multi_touch_11.idc:...
```

### 60.7.6 折叠设备模拟（Foldable Device Simulation）

模拟器可以模拟折叠设备，使用传感器 HAL 中定义的铰链角度传感器。goldfish 源码树中包含针对折叠形态的特定配置：

**Pixel Fold 配置：**
`device/generic/goldfish/pixel_fold/` 包含：

- `device_state_configuration.xml` —— 定义物理状态（折叠、展开）
- `display_layout_configuration.xml` —— 每个状态的显示布局
- `display_settings.xml` —— 显示参数
- `sensor_hinge_angle.xml` —— 铰链角度传感器映射

传感器 HAL 支持三个铰链角度传感器（hinge-angle0、hinge-angle1、hinge-angle2），实现多铰链设备的模拟：

```cpp
// Source: device/generic/goldfish/hals/sensors/sensor_list.cpp
{
    .sensorHandle = kSensorHandleHingeAngle0,
    .name = "Goldfish hinge sensor0 (in degrees)",
    .type = SensorType::HINGE_ANGLE,
    .maxRange = 360,
    .resolution = 1.0,
    .flags = SensorFlagBits::DATA_INJECTION |
             SensorFlagBits::ON_CHANGE_MODE |
             SensorFlagBits::WAKE_UP
},
```

折叠模拟使用现有的设备状态框架。当用户在模拟器 UI 中调整铰链角度时，变化通过以下流程传递：

```mermaid
sequenceDiagram
    participant UI as Emulator UI
    participant QEMU as QEMU Host
    participant SENSOR as Sensors HAL
    participant DSS as DeviceStateService
    participant WM as WindowManager

    UI->>QEMU: Hinge angle changed to 90 deg
    QEMU->>SENSOR: "hinge-angle0:90.0"
    SENSOR->>DSS: SensorType::HINGE_ANGLE event
    DSS->>DSS: Evaluate device state rules
    DSS->>WM: Device state: HALF_OPENED
    WM->>WM: Reconfigure displays and windows
```

### 60.7.7 Wear OS 与旋转输入（Rotary Input）

模拟器支持 Wear OS 形态，带有旋转输入模拟。旋转输入的输入设备配置文件：

```
# Referenced from product/generic.mk
device/generic/goldfish/input/virtio_input_rotary.idc
```

这使得开发者能够测试响应旋转表圈或表冠的 Wear OS 应用。

### 60.7.8 虚拟设备属性配置（Virtual Device Property Configuration）

模拟器使用分层属性系统来配置虚拟硬件参数。属性可以在多个层级设置：

**启动属性（kernel command line / androidboot）：**
这些由模拟器二进制文件设置并传递给内核。在早期初始化期间可作为 `ro.boot.*` 属性使用。

**QEMU 属性（qemu-props 服务）：**
这些在启动后通过 goldfish-pipe 从模拟器主机获取。它们配置显示密度、硬件特性和模拟器特定行为。

**产品属性：**
这些在构建时被嵌入系统镜像中。来自 `device/generic/goldfish/product/generic.mk`：

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_VENDOR_PROPERTIES += \
    ro.control_privapp_permissions=enforce \
    ro.crypto.dm_default_key.options_format.version=2 \
    ro.crypto.volume.filenames_mode=aes-256-cts \
    ro.hardware.power=ranchu \
    ro.incremental.enable=yes \
    ro.logd.size=1M \
    ro.kernel.qemu=1 \
    ro.soc.manufacturer=AOSP \
    ro.soc.model=ranchu \
    ro.surface_flinger.has_HDR_display=false \
    ro.surface_flinger.has_wide_color_display=false \
    ro.surface_flinger.protected_contents=false \
    ro.surface_flinger.supports_background_blur=1 \
    ro.surface_flinger.use_color_management=false \
    ro.zygote.disable_gl_preload=1 \
    debug.sf.vsync_reactor_ignore_present_fences=true \
    debug.stagefright.c2inputsurface=-1 \
    debug.stagefright.ccodec=4 \
    graphics.gpu.profiler.support=false \
    persist.sys.zram_enabled=1 \
    wifi.direct.interface=p2p-dev-wlan0 \
    wifi.interface=wlan0 \
```

重要属性说明：

| 属性 | 值 | 用途 |
|----------|-------|---------|
| `ro.kernel.qemu` | `1` | 框架标志：正在模拟器中运行 |
| `ro.soc.model` | `ranchu` | 标识虚拟 SoC |
| `ro.hardware.power` | `ranchu` | 电源 HAL（Power HAL）选择 |
| `ro.surface_flinger.has_HDR_display` | `false` | 虚拟显示屏不支持 HDR |
| `ro.surface_flinger.protected_contents` | `false` | 不支持 DRM 保护内容 |
| `ro.zygote.disable_gl_preload` | `1` | 跳过 GL 预加载（Zygote 启动时 GPU 可能尚未就绪） |
| `debug.sf.vsync_reactor_ignore_present_fences` | `true` | 简化虚拟显示屏的 VSync 处理 |
| `debug.stagefright.ccodec` | `4` | 使用 Codec2 进行媒体解码 |
| `persist.sys.zram_enabled` | `1` | 启用 zram 交换 |

### 60.7.9 模拟器配置文件（Emulator Configuration Files）

模拟器使用 INI 格式的配置文件，存储在 AVD 目录和设备源码树中。来自 `device/generic/goldfish/data/etc/`：

| 文件 | 用途 |
|------|---------|
| `advancedFeatures.ini` | 启用/禁用模拟器特性 |
| `config.ini` | 默认硬件配置 |
| `config.ini.nexus5` | Nexus 5 模拟配置 |
| `config.ini.foldable` | 折叠设备配置 |
| `config.ini.freeform` | 自由窗口模式配置 |
| `config.ini.desktop` | 桌面模式配置 |
| `config.ini.nexus7tab` | 平板配置 |
| `config.ini.pixeltablet` | Pixel 平板配置 |
| `config.ini.tv` | Android TV 配置 |

电话产品配置将这些文件复制到输出中：

```makefile
# Source: device/generic/goldfish/product/phone.mk
PRODUCT_COPY_FILES += \
    device/generic/goldfish/data/etc/advancedFeatures.ini:advancedFeatures.ini \
    device/generic/goldfish/data/etc/config.ini.nexus5:config.ini
```

### 60.7.10 显示配置文件（Display Configuration Files）

模拟器支持针对不同设备形态的多种显示布局配置：

```makefile
# Source: device/generic/goldfish/product/generic.mk
PRODUCT_COPY_FILES += \
    device/generic/goldfish/display_settings_app_compat.xml:\
        $(TARGET_COPY_OUT_VENDOR)/etc/display_settings_app_compat.xml \
    device/generic/goldfish/display_settings_freeform.xml:\
        $(TARGET_COPY_OUT_VENDOR)/etc/display_settings_freeform.xml \
```

这些 XML 文件配置显示属性，例如：

- 显示分辨率和密度
- 窗口管理模式（标准、自由窗口）
- 应用兼容性覆盖（适用于不能正确处理多窗口/折叠的应用）

### 60.7.11 UWB（超宽带，Ultra-Wideband）模拟

模拟器通过 VirtIO 控制台包含 UWB HAL 支持：

```
# Source: device/generic/goldfish/init/init.ranchu.rc
on property:vendor.qemu.vport.uwb=*
    symlink ${vendor.qemu.vport.uwb} /dev/hvc2
    start vendor.uwb_hal

service vendor.uwb_hal \
    /vendor/bin/hw/android.hardware.uwb-service /dev/hvc2
    class hal
    user uwb
    disabled
```

### 60.7.12 线程网络（Thread Networking）

通过模拟的 RCP（Radio Co-Processor，无线电协处理器）提供线程网络支持：

```makefile
# Source: device/generic/goldfish/product/generic.mk
ifneq ($(EMULATOR_VENDOR_NO_THREADNETWORK), true)
PRODUCT_PACKAGES += \
    com.android.hardware.threadnetwork-simulation-rcp
endif
```

---
## 60.8 Android 17 中 Cuttlefish 的变更

Cuttlefish 是大多数虚拟设备变更在每个版本中的主要落脚点，Android 17 也不例外。本章节汇总了与平台开发者相关的变更：新的桌面产品、客户端的 VKMS 显示控制器、沙箱化的主机进程模型、新的 NPU HAL，以及将主机启动器工具从 AOSP 树中迁移出去。

### 60.8.1 桌面产品目标

Android 17 在 Cuttlefish 产品目录中新增了 `aosp_cf_x86_64_desktop`（以及对应的 ARM64 版本）。与手持设备目标不同，桌面产品继承了桌面专用的供应商栈，并从单独的代码树中获取内核（详见第 60.5.4 和 60.6.3 节）。它是桌面 Android 形态因子的虚拟参考，涉及大屏窗口管理、`ndk_translation_only` 模式下的二进制翻译，以及未压缩的 Chrome WebView。该产品在 `device/google/cuttlefish/AndroidProducts.mk` 中注册，旁边是长期存在的手机、折叠屏、电视、穿戴设备，以及扩展的汽车（`auto`、`auto_md`、`auto_mdnd`、`auto_dd`、`auto_portrait`）目标。

### 60.8.2 vkms_controller：客户端虚拟显示管理

早期的 Cuttlefish 版本将虚拟显示配置逻辑分散在主机命令和临时客户端脚本中。Android 17 将其整合为一个单一的客户端二进制文件 `vkms_controller`，它直接驱动内核的 VKMS（虚拟内核模式设置）ConfigFS 接口。主机 CLI 变成一个轻量级、无状态的代理，只需执行 `adb shell vkms_controller ...`。

```cpp
// Source: device/google/cuttlefish/guest/commands/vkms_controller/main.cpp
namespace cuttlefish {
namespace vkms_controller {

constexpr std::string_view kUsage = R"(
Usage: vkms_controller <command> [options]

A guest-side utility for Virtual Kernel Mode Setting (VKMS).
It manages virtual displays by interacting directly with the kernel's VKMS
ConfigFS interface.

Commands:
  setup
  hotplug
  reset
  list-presets
  list-displays
)";
```

该二进制文件负责将虚拟硬件（VKMS ConfigFS 连接器索引）与 Android 的 SurfaceFlinger 显示 ID 关联起来，并在 `/data/vendor/vkms` 下持久化其状态。它支持定义具有特定 EDID 和平面（`plane`）的显示器（`setup`）、热插拔连接器（`hotplug`）、枚举客户端内置的监视器预设（`list-presets`），以及解析当前的显示拓扑（`list-displays`）。它通过 `device/google/cuttlefish/shared/device.mk` 安装：

```makefile
# Source: device/google/cuttlefish/shared/device.mk
PRODUCT_PACKAGES += \
    checkpoint_gc \
    vkms_controller \
```

当测试或主机 CLI 重新配置显示器时的数据流：

#### 通过 vkms_controller 进行显示重新配置

```mermaid
sequenceDiagram
    participant CLI as Host CLI / Tradefed
    participant ADB as adb shell
    participant VKMS as vkms_controller (guest)
    participant CFS as VKMS ConfigFS
    participant SF as SurfaceFlinger

    CLI->>ADB: "vkms_controller setup --screen=..."
    ADB->>VKMS: exec guest binary
    VKMS->>CFS: Write connector/plane config
    CFS-->>VKMS: ConfigFS connector indices
    VKMS->>VKMS: Persist state to /data/vendor/vkms
    VKMS->>SF: Resolve SurfaceFlinger display IDs
    VKMS-->>CLI: list-displays JSON
```

### 60.8.3 process_sandboxer：对主机守护进程进行沙箱化

Cuttlefish 的一个反复出现的问题是，主机运行着一组具有广泛主机权限的辅助守护进程（VMM、调制解调器模拟器、GNSS 代理、secure_env 等）。Android 17 引入了 `device/google/cuttlefish/host/commands/process_sandboxer/`，它基于 Google 的 sandboxed-api / sandbox2 库，将这些主机进程包裹在基于 seccomp 的沙箱中。

```cpp
// Source: device/google/cuttlefish/host/commands/process_sandboxer/main.cpp
#include <sandboxed_api/util/fileops.h>
#include "host/commands/process_sandboxer/policies.h"
#include "host/commands/process_sandboxer/sandbox_manager.h"

namespace cuttlefish::process_sandboxer {
absl::Status ProcessSandboxerMain(int argc, char** argv) {
```

该沙箱器为每个可执行文件携带策略：`policies/` 目录下为每个在沙箱中运行的主机工具（`run_cvd.cpp`、`assemble_cvd.cpp`、`gnss_grpc_proxy.cpp`、`secure_env.cpp`、`logcat_receiver.cpp`、`modem_simulator.cpp`、`socket_vsock_proxy.cpp` 等）都保存了一个专用的源文件，另外还有一个共享策略 `baseline.cpp` 和一个逃生舱 `no_policy.cpp`。每个策略声明了给定守护进程可以使用的系统调用和文件路径，因此被攻破的辅助程序无法超出其声明的范围。一个配套的 `sandboxer_proxy` 允许沙箱化进程向管理器请求特权操作。

这是平台其他地方正在进行的内进程隔离工作的主机端类比：不再信任每个 Cuttlefish 辅助程序拥有启动器的完全权限，而是让每个程序运行在最小权限策略之后。

### 60.8.4 NPU 调度 HAL

Android 17 的 Cuttlefish 在 `device/google/cuttlefish/guest/hals/npu/` 下新增了一个用 Rust 编写的客户端 NPU（神经网络处理单元）HAL。它注册了一个 `android.hardware.npu` 调度服务，以便框架的 NPU 路径有一个虚拟的表面来操作（源码摘录见第 60.6.15 节）。该 HAL 以独立的 APEX 打包服务形式发布，并附带一个声明 `IScheduling/default` 的 VINTF 片段。它与 `virtio_media/` 一起成为本版本两个值得注意的新客户端 HAL 目录。

### 60.8.5 主机启动器工具迁移

在 Android 17 中，开发者获取和运行 Cuttlefish 主机工具的方式发生了变化。编排工具 `cvd` 前端和 Debian 打包不再属于 AOSP 中的 `device/google/cuttlefish` 树；它们已迁移到独立的 `github.com/google/android-cuttlefish` 仓库。README 现在一开始就引导开发者前往该处：

```
# Source: device/google/cuttlefish/README.md
For all host tools development please refer to
https://github.com/google/android-cuttlefish/blob/main/docs/HostToolsMigration.md
```

实际上，这意味着本地启动遵循两条路径。从本树构建的主机包仍然提供 `launch_cvd` 和 `stop_cvd`（`launch_cvd` 符号链接解析到 `cvd_internal_start`，从 `device/google/cuttlefish/host/commands/start/` 构建），这正是 README 的入门流程所用的：

```bash
# Source: device/google/cuttlefish/README.md (paraphrased flow)
mkdir cf && cd cf
tar xvf /path/to/cvd-host_package.tar.gz
unzip /path/to/aosp_cf_x86_64_phone-img-xxxxxx.zip
HOME=$PWD ./bin/launch_cvd
# ...
HOME=$PWD ./bin/stop_cvd
```

功能更丰富的 `cvd` 生命周期管理器和可安装的 Debian 包（`cuttlefish-base`、`cuttlefish-user`）来自外部仓库。Android 17 之前的指南中提及的旧版 `acloud` 启动器在本树中已完全不存在。

---
## 60.9 动手实践：构建并启动自定义模拟器镜像

本节将引导您从源代码构建自定义模拟器镜像并启动它。

### 60.9.1 构建模拟器系统镜像

```bash
# Step 1: Set up the build environment
cd /path/to/aosp
source build/envsetup.sh

# Step 2: Choose a target
# For x86_64 emulator (fastest on x86 host):
lunch sdk_phone64_x86_64-userdebug

# For ARM64 emulator:
# lunch sdk_phone64_arm64-userdebug

# Step 3: Build the system image
m -j$(nproc)
```

构建产物位于 `$ANDROID_PRODUCT_OUT/` 目录中：

| 镜像 | 说明 |
|-------|--------|
| `system.img` | 系统分区 |
| `vendor.img` | 厂商分区 |
| `super.img` | 超级分区（包含动态分区） |
| `userdata.img` | 用户数据分区 |
| `kernel-ranchu` | 内核二进制文件 |
| `ramdisk.img` | 初始 RAM 磁盘 |
| `vendor_boot.img` | 厂商启动镜像 |

### 60.9.2 使用模拟器启动

```bash
# Launch the emulator with the built images
emulator

# Or with specific options:
emulator \
    -no-snapshot \          # cold boot (skip QuickBoot)
    -gpu host \             # use host GPU acceleration
    -memory 4096 \          # 4GB RAM
    -cores 4 \              # 4 CPU cores
    -no-audio \             # disable audio (faster boot)
    -verbose                # verbose logging
```

### 60.9.3 构建并启动 Cuttlefish

```bash
# Step 1: Choose Cuttlefish target
lunch aosp_cf_x86_64_phone-userdebug

# Step 2: Build
m -j$(nproc)

# Step 3: Launch (requires cuttlefish-base/user packages installed)
launch_cvd

# Step 4: Access
adb shell

# Step 5: For WebRTC access
# Open https://localhost:8443 in a browser
```

### 60.9.4 自定义模拟器镜像

#### 添加自定义 HAL

如需为模拟器添加自定义 HAL 实现，请修改产品 makefile：

```makefile
# In your custom product .mk file
$(call inherit-product, device/generic/goldfish/product/phone.mk)

# Add your custom packages
PRODUCT_PACKAGES += \
    my.custom.hal-service

# Override properties
PRODUCT_VENDOR_PROPERTIES += \
    ro.my.custom.property=value
```

#### 修改 init 启动行为

创建自定义 init RC 文件并将其添加到产品中：

```makefile
PRODUCT_COPY_FILES += \
    my/custom/init.custom.rc:$(TARGET_COPY_OUT_VENDOR)/etc/init/init.custom.rc
```

#### 修改 SELinux 策略

添加自定义 SELinux 策略：

```makefile
BOARD_VENDOR_SEPOLICY_DIRS += my/custom/sepolicy
```

### 60.9.5 调试模拟器

#### 内核日志

```bash
# View kernel logs from the emulator
adb shell dmesg

# Or through the emulator's logcat forwarding
adb logcat -b kernel
```

#### HAL 调试

```bash
# Enable verbose logging for sensors HAL
adb shell setprop log.tag.SensorsHAL VERBOSE

# View HAL service logs
adb logcat -s SensorsHAL:V

# Check if HAL services are running
adb shell dumpsys hwservicemanager
```

#### GPU 调试

```bash
# Check which rendering mode is active
adb shell getprop ro.hardware.egl
# Expected: "emulation" for host GPU, "swiftshader" for software

# Check OpenGL ES version
adb shell getprop ro.opengles.version
# 196610 = OpenGL ES 3.2

# Enable ANGLE debug
adb shell setprop debug.angle.feature_overrides_enabled ...
```

#### 网络调试

```bash
# Check network configuration inside the guest
adb shell ip addr show
adb shell ip route show

# Test connectivity
adb shell ping -c 3 google.com

# Check WiFi state
adb shell dumpsys wifi

# Port forwarding from host
adb forward tcp:8080 tcp:8080
```

### 60.9.6 性能调优

#### CPU 和内存

```bash
# Launch with more resources
emulator -memory 8192 -cores 8

# Or set in the AVD configuration (config.ini):
hw.ramSize=8192
hw.cpu.ncore=8
```

#### GPU 加速

```bash
# Host GPU (fastest, requires compatible host GPU)
emulator -gpu host

# ANGLE on Vulkan (good compatibility)
emulator -gpu angle_indirect

# SwiftShader (software, most compatible, slowest)
emulator -gpu swiftshader_indirect

# Guest rendering (DRM-based, no host GPU needed)
emulator -gpu guest
```

#### 磁盘性能

```bash
# Use SSD-backed storage for the AVD directory
# The emulator heavily uses random I/O for disk images

# Increase ZRAM to reduce I/O
# (configured automatically via init.ranchu.rc)
```

### 60.9.7 高级：运行多个实例

#### 模拟器

```bash
# First instance (default ports)
emulator -avd Phone1 &

# Second instance (automatic port assignment)
emulator -avd Phone2 &

# Verify both are running
adb devices
# List of devices attached
# emulator-5554   device
# emulator-5556   device
```

#### Cuttlefish

```bash
# Launch 3 instances at once
launch_cvd --num_instances=3

# Each instance gets its own:
# - ADB port
# - WebRTC port
# - Console port
```

### 60.9.8 高级：自定义内核

```bash
# Step 1: Check out the kernel source
repo init -u https://android.googlesource.com/kernel/manifest \
    -b common-android-mainline
repo sync

# Step 2: Build the kernel
BUILD_CONFIG=common/build.config.gki.x86_64 build/build.sh

# Step 3: Launch emulator with custom kernel
emulator -kernel /path/to/bzImage \
    -system $ANDROID_PRODUCT_OUT/system.img \
    -vendor $ANDROID_PRODUCT_OUT/vendor.img
```

### 60.9.9 理解构建产品的配置链

在构建模拟器镜像时，产品配置遵循特定的继承链。让我们追踪 x86_64 手机目标：

```
sdk_phone64_x86_64.mk
  -> phone.mk
       -> handheld.mk
            -> base_handheld.mk
                 -> generic.mk
                      -> versions.mk
            -> generic_system.mk
            -> handheld_system_ext.mk
            -> aosp_product.mk
       -> base_phone.mk
            -> phone_overlays.mk
```

每个层级添加特定的功能：

1. **`versions.mk`** -- 设置版本代码和 API 级别
2. **`generic.mk`** -- 核心模拟器设备：HAL、包、属性
3. **`base_handheld.mk`** -- 手持设备特定设置（dalvik 堆等）
4. **`handheld.mk`** -- 完整的手持设备产品，包含 system、system_ext、product
5. **`base_phone.mk`** -- 手机特定叠加层
6. **`phone.mk`** -- 整合所有内容，添加 config.ini

这种分层设计意味着添加新的模拟器产品（例如新的形态因素）只需创建一个从适当基础继承的薄层顶级 makefile。

### 60.9.10 测试 HAL 实现

对平台开发者来说，模拟器最有用的方面之一是能够测试 HAL 实现。以下是测试修改后的传感器 HAL 的工作流程：

```bash
# Step 1: Make changes to the sensors HAL
# Edit device/generic/goldfish/hals/sensors/multihal_sensors.cpp

# Step 2: Rebuild just the sensors module
m android.hardware.sensors@2.1-impl.ranchu

# Step 3: Push the updated library
adb root
adb remount
adb push $ANDROID_PRODUCT_OUT/vendor/lib64/hw/\
    android.hardware.sensors@2.1-impl.ranchu.so \
    /vendor/lib64/hw/

# Step 4: Restart the sensors HAL
adb shell stop
adb shell start

# Step 5: Verify
adb shell dumpsys sensorservice
```

对于相机 HAL：

```bash
# Rebuild camera provider
m android.hardware.camera.provider.ranchu

# Push and restart
adb root && adb remount
adb push $ANDROID_PRODUCT_OUT/vendor/bin/hw/\
    android.hardware.camera.provider.ranchu \
    /vendor/bin/hw/
adb shell stop
adb shell start

# Verify cameras are available
adb shell dumpsys media.camera
```

### 60.9.11 追踪模拟器通信

为了调试 Guest HAL 与 QEMU 主机之间的通信，有几种可用技术：

**1. Logcat 过滤：**

```bash
# Sensor HAL messages
adb logcat -s goldfish:V MultihalSensors:V

# Camera HAL messages
adb logcat -s CameraProvider:V QemuCamera:V

# GNSS HAL messages
adb logcat -s GnssHwConn:V GnssHwListener:V

# Radio HAL messages
adb logcat -s RadioModem:V AtChannel:V
```

**2. 对 HAL 服务使用 Strace：**

```bash
# Find the HAL process
adb shell ps -A | grep sensors

# Attach strace
adb shell strace -p <pid> -e trace=read,write,ioctl -s 256
```

**3. QEMU 监视器命令：**

从模拟器控制台（通过 telnet 连接到控制台端口）可以检查虚拟设备的状态：

```
# Show device tree
info qtree

# Show memory regions
info mtree

# Show I/O ports
info ioports
```

### 60.9.12 构建精简模拟器镜像

对于启动时间和镜像大小至关重要的 CI/CD 场景，精简版模拟器变体去除了不必要的组件：

```bash
# Build a slim image
lunch sdk_slim_x86_64-userdebug
m -j$(nproc)
```

精简版变体（`device/generic/goldfish/product/slim_handheld.mk`）直接继承自 `generic.mk`，无需完整的手持设备产品堆栈，从而生成更小、启动更快的系统镜像。

### 60.9.13 在模拟器上运行 CTS

模拟器是受支持的 CTS（Compatibility Test Suite，兼容性测试套件）目标：

```bash
# Step 1: Launch emulator with CTS-compatible settings
emulator -gpu host -memory 4096 -cores 4

# Step 2: Wait for boot to complete
adb wait-for-device
adb shell getprop sys.boot_completed  # should return "1"

# Step 3: Run CTS
cd /path/to/cts
./android-cts/tools/cts-tradefed
> run cts --plan CTS

# Or run specific modules
> run cts -m CtsMediaTestCases
> run cts -m CtsSensorTestCases
```

某些 CTS 测试需要模拟器通过其虚拟 HAL 提供的特定传感器值或硬件能力。传感器 HAL 中的数据注入支持（所有传感器上的 `SensorFlagBits::DATA_INJECTION` 标志）专门为 CTS 合规性而设计。

### 60.9.14 模拟器控制台命令

模拟器提供一个基于 telnet 的控制台，用于直接控制：

```bash
# Connect to the console
telnet localhost 5554

# Useful commands:
# Power simulation
power capacity 50          # set battery to 50%
power status charging      # set charging state

# Network simulation
network speed gsm          # simulate GSM speeds
network delay gprs         # simulate GPRS latency

# SMS simulation
sms send 5551234567 Hello from the console!

# GPS simulation
geo fix -122.084 37.422   # set GPS to Google HQ

# Sensor simulation
sensor set acceleration 0:9.8:0  # set accelerometer

# Fingerprint simulation
finger touch 1             # simulate fingerprint touch

# Snapshot management
avd snapshot save mysnap
avd snapshot load mysnap
avd snapshot list
```

---
## 总结

Android 模拟器是一个复杂的虚拟化平台，能够在虚拟硬件上运行真实的 Android 系统映像。本章涵盖了其分层架构：

1. **QEMU（Quick EMUlator）核心** —— 通过 KVM（硬件）或 TCG（软件翻译）提供 CPU 虚拟化、内存管理和设备模拟。

2. **Goldfish/Ranchu 虚拟平台** —— 一组虚拟设备集合，包括 VirtIO（gpu、net、blk、input、console、rng）以及用于高带宽宿主机-客户机通信的 goldfish-pipe。

3. **HAL（硬件抽象层）实现** —— 九个 HAL 模块（音频、相机、传感器、GNSS、无线电、指纹、HWC3、gralloc 以及支持库），将 Android 的硬件接口桥接到模拟器的虚拟设备。

4. **GPU 模拟** —— 一种命令流架构，其中客户机的 GLES（OpenGL ES）/Vulkan 调用被序列化，通过 goldfish-pipe 发送到宿主机，并在宿主机的实际 GPU 上重放。

5. **网络** —— 虚拟路由器、VirtIO WiFi、端口转发以及模拟器间网络通信。

6. **Cuttlefish** —— 一种面向云端的替代方案，使用相同的内核和 VirtIO 设备，但无需桌面 GUI 运行，非常适合 CI/CD 和服务器端测试。

7. **开发者功能** —— 用于即时恢复的快照、多显示屏支持、折叠屏模拟、位置/电池/电话模拟以及丰富的控制台命令。

8. **Android 17 Cuttlefish 变更** —— 新增 `aosp_cf_x86_64_desktop` 产品；客户机端的 `vkms_controller` 显示工具；宿主机守护进程通过 `process_sandboxer` 封装在每进程 seccomp 沙箱中；新的 Rust 编写的 NPU 调度 HAL；一个 20 端口的 HVC 映射（传感器拆分为控制/数据）；以及将 `cvd` 启动器和 Debian 打包迁移到外部仓库 `github.com/google/android-cuttlefish`。

贯穿始终的关键架构原则是：模拟器运行的是*真实*的 Android——相同的内核、相同的框架、相同的系统映像格式。虚拟硬件层被设计为对上层软件透明，因此应用程序和平台代码在物理设备上运行与在模拟器中运行时的行为完全一致。

### 关键源文件参考

| 文件 | 作用 |
|------|------|
| `device/generic/goldfish/AndroidProducts.mk` | 产品目标定义 |
| `device/generic/goldfish/board/BoardConfigCommon.mk` | 板级配置 |
| `device/generic/goldfish/product/generic.mk` | 核心产品配置 |
| `device/generic/goldfish/product/handheld.mk` | 手持产品配置 |
| `device/generic/goldfish/init/init.ranchu.rc` | 初始化脚本（启动顺序） |
| `device/generic/goldfish/hals/sensors/multihal_sensors.cpp` | 传感器 HAL 核心 |
| `device/generic/goldfish/hals/sensors/multihal_sensors_qemu.cpp` | QEMU 传感器协议 |
| `device/generic/goldfish/hals/sensors/sensor_list.cpp` | 传感器定义 |
| `device/generic/goldfish/hals/camera/CameraProvider.cpp` | 相机提供者 |
| `device/generic/goldfish/hals/camera/qemu_channel.cpp` | 相机 QEMU 管道通信 |
| `device/generic/goldfish/hals/gnss/GnssHwConn.cpp` | 全球导航卫星系统（GNSS）硬件连接 |
| `device/generic/goldfish/hals/radio/RadioModem.cpp` | 无线电调制解调器 HAL |
| `device/generic/goldfish/hals/fingerprint/hal.cpp` | 指纹 HAL |
| `device/generic/goldfish/hals/hwc3/HostFrameComposer.cpp` | 宿主机 GPU 合成 |
| `device/generic/goldfish/hals/hwc3/GuestFrameComposer.cpp` | 客户机 DRM 合成 |
| `device/generic/goldfish/hals/gralloc/allocator.cpp` | 图形缓冲区分配器 |
| `device/generic/goldfish/hals/lib/qemud/qemud.cpp` | QEMU 多路复用管道库 |
| `device/generic/goldfish/qemu-props/qemu-props.cpp` | 启动属性服务 |
| `device/generic/goldfish/init/init.net.ranchu.sh` | 网络初始化 |
| `device/generic/goldfish/sepolicy/vendor/qemu_props.te` | qemu-props 的 SELinux 策略 |
| `device/generic/goldfish/sepolicy/vendor/hal_gnss_default.te` | GNSS HAL 的 SELinux 策略 |
| `device/google/cuttlefish/shared/BoardConfig.mk` | Cuttlefish 板级配置 / 内核选择 |
| `device/google/cuttlefish/AndroidProducts.mk` | Cuttlefish 产品目录（含桌面版） |
| `device/google/cuttlefish/vsoc_x86_64_only/desktop/aosp_cf.mk` | 桌面产品（17 新增） |
| `device/google/cuttlefish/host/libs/vm_manager/crosvm_manager.cpp` | crosvm 命令行构造、HVC 映射 |
| `device/google/cuttlefish/host/commands/process_sandboxer/main.cpp` | 宿主机进程沙箱器（17 新增） |
| `device/google/cuttlefish/guest/commands/vkms_controller/main.cpp` | 客户机 VKMS 显示控制器（17 新增） |
| `device/google/cuttlefish/guest/hals/npu/main.rs` | 客户机 NPU 调度 HAL（17 新增） |
| `device/google/cuttlefish/shared/device.mk` | 共享设备配置（安装 vkms_controller） |
| `device/google/cuttlefish/README.md` | Cuttlefish 入门指南（宿主机工具迁移） |