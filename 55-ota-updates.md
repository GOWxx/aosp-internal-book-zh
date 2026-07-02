# 第55章：OTA更新

空中下载（Over-the-Air, OTA）更新是 Android 设备接收新系统映像、安全补丁和功能更新的机制，无需物理连接或手动刷机。最初只是简单的“下载压缩包、进入恢复模式、应用更新”的模式，现已演变为 AOSP 最复杂的子系统之一——涵盖专用的原生守护进程（`update_engine`）、内核级别的写时复制（copy-on-write，CoW）快照、引导加载程序集成协议，以及无需将完整映像写入用户数据分区即可应用千兆字节级负载的流式处理管道。

本章追踪一次 OTA 更新的完整过程，从服务器宣布更新可用，到设备重启进入新软件并将槽位标记为成功。我们将检查每一层：负载二进制格式、`update_engine` 内部的动作管道、A/B 和虚拟 A/B 槽位切换机制、在用户空间实现压缩写时复制的 `snapuserd` 守护进程、生成负载的 Python 工具、作为传统后备方案的恢复模式，以及将所有内容整合在一起的框架 API。

---
## 55.1 OTA 架构概述

### 55.1.1 三种更新方案

Android 在其发展历程中使用了三种不同的 OTA 方案。理解这三种方案至关重要，因为生产设备涵盖了所有类型。

```
Source path: system/update_engine/         -- A/B and Virtual A/B engine
             bootable/recovery/            -- Non-A/B recovery updater
             system/fs/fs_mgr/libsnapshot/ -- Virtual A/B snapshots
```

在 Android 17 中，快照代码已移出 `system/core`：`libsnapshot`、`snapuserd` 以及 COW 格式实现现在位于 `system/fs/fs_mgr/libsnapshot/` 下（早期版本使用的 `system/core/fs_mgr/libsnapshot/` 路径已不复存在）。本章中所有快照引用均使用新路径。

**非 A/B（传统方案）**。最初的方案，从 Android 1.0 一直使用到大约 Android 9（尽管它仍然受支持）。设备拥有一组分区（system、boot、vendor 等），外加一个专用的 `recovery` 分区。要进行更新，设备会重启进入 recovery，挂载 OTA 包（一个包含更新程序二进制文件和镜像数据的带签名 zip 文件），并就地应用块级补丁。如果更新中途失败，设备可能会陷入无法启动的状态——即令人恐惧的「变砖」。

**A/B（无缝更新）**。在 Android 7.0 中引入。设备为每个可更新分区保留两份副本：槽位 A 和槽位 B。当用户从一个槽位运行时，`update_engine` 在后台将新镜像写入另一个槽位。完成后，引导加载程序被指示切换活动槽位。如果新槽位无法启动，引导加载程序会回滚。设备绝不会为了 OTA 而进入 recovery，用户在写入阶段体验零停机时间。代价是分区存储大约翻倍。

**虚拟 A/B**。在 Android 11 中引入，从 Android 13 开始成为强制要求。虚拟 A/B 保留了 A/B 的无缝更新用户体验，但无需物理复制每个分区。相反，它使用设备映射器快照（以及自 Android 12 起通过 `snapuserd` 实现的压缩写时复制）来仅存储更新过程中*发生变化的块*。重启并成功验证后，快照会被*合并*到基础分区中，回收临时存储。这提供了 A/B 的可靠性，同时存储效率接近非 A/B。

```mermaid
timeline
    title Evolution of Android OTA Schemes
    section Non-A/B (Legacy)
        Android 1.0 - 9 : Single partition set
                         : Recovery mode required
                         : Downtime during update
                         : Brick risk on failure
    section A/B (Seamless)
        Android 7.0+ : Dual partition sets (slot A / slot B)
                     : Background writes via update_engine
                     : Zero downtime
                     : Automatic rollback
    section Virtual A/B
        Android 11+  : Single physical partition set
                     : COW snapshots for changed blocks
                     : Seamless update + storage efficient
                     : snapuserd for compression (Android 12+)
        Android 17+  : UBLK userspace-block backend (opt-in)
                     : zstd compression for REPLACE ops
                     : squashfs OTA support removed
```

Android 17 并未引入新方案，而是对虚拟 A/B 进行了完善。主要的变更包括：用于提供快照服务的 **UBLK（用户空间块驱动）后端**（`dm-user` 路径的替代方案）、**`REPLACE` 操作的 zstd 压缩**，以及移除了 squashfs 构建/OTA 支持。这些将在 55.26 节中详细说明。

### 55.1.2 高层数据流

无论采用哪种方案，每次 OTA 更新都遵循相同的生命周期：

```mermaid
flowchart TD
    A[OTA Server announces update] --> B[Client downloads payload / metadata]
    B --> C{Which scheme?}
    C -->|Non-A/B| D[Reboot to recovery]
    D --> E[Recovery applies OTA zip in-place]
    E --> F[Reboot to updated system]
    C -->|A/B| G[update_engine writes to inactive slot]
    G --> H[Mark inactive slot as active]
    H --> I[Reboot]
    I --> J[update_verifier confirms integrity]
    J --> K[Mark slot successful]
    C -->|Virtual A/B| L[update_engine writes COW snapshots]
    L --> M[Mark inactive slot active]
    M --> N[Reboot with snapuserd serving merged view]
    N --> O[update_verifier confirms integrity]
    O --> P[Merge snapshots into base partition]
    P --> Q[Mark slot successful]
```

### 55.1.3 分区布局对比

下表总结了每种方案下的分区组织方式。

| 方面 | 非 A/B | A/B | 虚拟 A/B |
|--------|---------|-----|-------------|
| 物理分区 | system、boot、vendor、recovery | system_a/b、boot_a/b、vendor_a/b | system_a/b（逻辑分区）、boot_a/b（物理分区） |
| Recovery 分区 | 专用 | 无（recovery 在 boot 中） | 无（recovery 在 boot 或 init_boot 中） |
| 存储开销 | ~0% | ~100%（完全复制） | ~5-15%（变化块的 COW） |
| 更新目标 | 就地更新运行中的分区 | 非活动槽位 | 映射到非活动槽位上的 COW 设备 |
| 回滚 | 无法保证 | 通过引导加载程序自动回滚 | 通过引导加载程序自动回滚 |
| 停机时间 | 完整重启 + 应用时间 | 仅重启（约 30 秒） | 仅重启（约 30 秒） |
| 更新后合并 | 无 | 无 | 后台 COW 合并 |
| 最低 Android 版本 | 1.0 | 7.0 | 11 |

### 55.1.4 关键系统属性

更新方案由系统属性和 fstab 配置决定：

```
# A/B device detection
ro.boot.slot_suffix=_a          # Present on A/B and Virtual A/B
ro.build.ab_update=true         # A/B capable

# Virtual A/B detection
ro.virtual_ab.enabled=true      # Virtual A/B enabled
ro.virtual_ab.retrofit=true     # Retrofitted (vs. launch)

# Virtual A/B Compression
ro.virtual_ab.compression.enabled=true
ro.virtual_ab.userspace.snapshots.enabled=true
ro.virtual_ab.compression.xor.enabled=true

# Virtual A/B UBLK backend (Android 17)
ro.virtual_ab.ublk.enabled=true   # Device configured for UBLK snapshots
```

`ro.virtual_ab.ublk.enabled` 属性是 `IsUblkEnabled()` 在通过 UBLK 而非 `dm-user` 提供快照服务之前检查的三个条件之一；另外两个是 aconfig 标志和内核版本为 6.6 或更高（参见 55.26 节）。

```
Source: system/fs/fs_mgr/libsnapshot/capabilities.cpp
```

相关的功能标志检测代码位于：

```
Source: system/update_engine/aosp/dynamic_partition_control_android.h
```

```cpp
// DynamicPartitionControlAndroid exposes:
FeatureFlag GetDynamicPartitionsFeatureFlag() override;
FeatureFlag GetVirtualAbFeatureFlag() override;
FeatureFlag GetVirtualAbCompressionFeatureFlag() override;
FeatureFlag GetVirtualAbCompressionXorFeatureFlag() override;
```

每个 `FeatureFlag` 可以是 `NONE`、`RETROFIT` 或 `LAUNCH`，用于区分从旧版本升级到该功能的设备与出厂即带该功能的设备。

### 55.1.5 源码树映射

```
system/update_engine/
    main.cc                          -- Daemon entry point
    aosp/
        daemon_android.cc            -- Android-specific daemon setup
        update_attempter_android.cc  -- Orchestrates the update attempt
        boot_control_android.cc      -- A/B slot control via HAL
        binder_service_android.cc    -- Binder interface for framework
        dynamic_partition_control_android.cc -- Dynamic partition + VAB control
        cleanup_previous_update_action.cc   -- Post-reboot merge trigger
    payload_consumer/
        delta_performer.cc           -- Applies payload operations
        payload_metadata.cc          -- Parses payload header
        payload_constants.cc         -- Magic bytes, version constants
        vabc_partition_writer.cc     -- Virtual A/B Compression writer
        partition_writer.cc          -- Standard partition writer
        install_plan.h               -- Update plan data structure
    payload_generator/
        delta_diff_generator.cc      -- Generates delta payloads
        full_update_generator.cc     -- Generates full payloads
    common/
        boot_control_interface.h     -- Abstract slot management
        action_processor.cc          -- Action pipeline scheduler
    scripts/
        brillo_update_payload        -- Shell tool for payload operations

build/make/tools/releasetools/
    ota_from_target_files.py         -- Primary OTA package generator
    non_ab_ota.py                    -- Legacy non-A/B generator

bootable/recovery/
    recovery_main.cpp                -- Recovery entry point
    recovery.cpp                     -- Main recovery logic
    install/install.cpp              -- Package installation
    update_verifier/                 -- Post-boot verification

system/fs/fs_mgr/libsnapshot/        -- (moved from system/core in Android 17)
    snapshot.cpp                     -- Snapshot manager
    capabilities.cpp                 -- UBLK enablement decision
    libsnapshot_cow/
        writer_v3.cpp                -- COW v3 writer
    snapuserd/
        snapuserd_daemon.cpp         -- Daemon entry, UBLK/dm-user selection
        dm_user_block_server.cpp     -- dm-user backend
        ublk_block_server.cpp        -- UBLK backend (Android 17)
        user-space-merge/
            snapuserd_core.cpp       -- Core merge logic

frameworks/base/core/java/android/os/
    UpdateEngine.java                -- Framework API wrapper
```
## 55.2 update_engine（更新引擎）

`update_engine` 是一个原生守护进程（native daemon），负责驱动 A/B 和虚拟 A/B（Virtual A/B）更新。它最初作为 Chrome OS 的一部分开发，从 Android 7.0 开始适应 Android 的 A/B 方案。在 Android 上，它作为一个持久化的系统服务运行，通过 Binder 监听更新命令。

### 55.2.1 守护进程生命周期（Daemon Lifecycle）

守护进程从 `main.cc` 启动：

```
Source: system/update_engine/main.cc
```

```cpp
int main(int argc, char** argv) {
  chromeos_update_engine::Terminator::Init();
  gflags::SetUsageMessage("A/B Update Engine");
  gflags::ParseCommandLineFlags(&argc, &argv, true);
  // ... logging setup ...
  xz_crc32_init();
  umask(S_IRWXG | S_IRWXO);  // Restrictive permissions

  auto daemon = chromeos_update_engine::DaemonBase::CreateInstance();
  int exit_code = daemon->Run();
  // ...
}
```

在 Android 上，`DaemonBase::CreateInstance()` 返回一个 `DaemonAndroid` 对象：

```
Source: system/update_engine/aosp/daemon_android.cc
```

```cpp
int DaemonAndroid::OnInit() {
  subprocess_.Init(this);
  int exit_code = brillo::Daemon::OnInit();

  android::BinderWrapper::Create();
  binder_watcher_.Init();

  DaemonStateAndroid* daemon_state_android = new DaemonStateAndroid();
  daemon_state_.reset(daemon_state_android);
  daemon_state_android->Initialize();

  // Register Binder services
  binder_service_ = new BinderUpdateEngineAndroidService{
      daemon_state_android->service_delegate()};
  binder_wrapper->RegisterService(
      binder_service_->ServiceName(), binder_service_);

  // Also register the "stable" AIDL service
  stable_binder_service_ = new BinderUpdateEngineAndroidStableService{
      daemon_state_android->service_delegate()};
  binder_wrapper->RegisterService(
      stable_binder_service_->ServiceName(), stable_binder_service_);

  daemon_state_->StartUpdater();
  return EX_OK;
}
```

守护进程注册了两个 Binder 服务：

1. `android.os.UpdateEngineService` —— 主要接口
2. 一个“稳定”的 AIDL 变体，用于跨版本兼容

### 55.2.2 动作管道（The Action Pipeline）

`update_engine` 使用一种*动作管道（action pipeline）*模式。更新的每一步都是一个 `Action` 子类，它们通过 `ActionProcessor` 串联在一起。数据通过类型安全的 `ActionPipe` 连接在动作之间流动。

```mermaid
flowchart LR
    A[InstallPlanAction] --> B[DownloadAction]
    B --> C[FilesystemVerifierAction]
    C --> D[PostinstallRunnerAction]

    style A fill:#e1f5fe
    style B fill:#fff3e0
    style C fill:#e8f5e9
    style D fill:#fce4ec
```

```
Source: system/update_engine/common/action.h
        system/update_engine/common/action_processor.h
```

`ActionProcessor` 一次运行一个动作。当一个动作完成（成功或失败）时，处理器进入下一个动作或终止：

```cpp
// action_processor.cc
void ActionProcessor::ActionComplete(AbstractAction* actionptr,
                                     ErrorCode code) {
  // ... notify delegate ...
  if (code != ErrorCode::kSuccess) {
    // Pipeline failed
    actions_.clear();
    // ... error handling ...
  } else {
    // Advance to next action
    actions_.erase(actions_.begin());
    if (!actions_.empty()) {
      actions_.front()->PerformAction();
    }
  }
}
```

### 55.2.3 UpdateAttempterAndroid（UpdateAttempterAndroid）

`UpdateAttempterAndroid` 类是 Android 更新的顶层编排器（top-level orchestrator）。它实现了 `ServiceDelegateAndroidInterface`（由 Binder 服务调用）和 `ActionProcessorDelegate`（从管道接收回调）。

```
Source: system/update_engine/aosp/update_attempter_android.h
```

关键职责：

- **ApplyPayload（应用有效载荷）**：更新的入口点。解析 URL/文件描述符、头部，构建 `InstallPlan`，构造动作管道，并启动它。
- **SuspendUpdate / ResumeUpdate（暂停/恢复更新）**：暂停和恢复正在进行的下载。
- **CancelUpdate（取消更新）**：中止正在运行的更新并清理。
- **ResetStatus（重置状态）**：清除已完成或失败更新的持久状态。
- **CleanupSuccessfulUpdate（清理成功更新）**：触发虚拟 A/B 的快照合并（snapshot merge）。

```cpp
// The update status state machine
enum class UpdateStatus {
  IDLE,
  CHECKING_FOR_UPDATE,
  UPDATE_AVAILABLE,
  DOWNLOADING,
  VERIFYING,
  FINALIZING,
  UPDATED_NEED_REBOOT,
  REPORTING_ERROR_EVENT,
  ATTEMPTING_ROLLBACK,
  DISABLED,
  CLEANUP_PREVIOUS_UPDATE,
};
```

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> DOWNLOADING : ApplyPayload
    DOWNLOADING --> VERIFYING : Download complete
    VERIFYING --> FINALIZING : Verification passed
    FINALIZING --> UPDATED_NEED_REBOOT : Slot marked active
    UPDATED_NEED_REBOOT --> IDLE : Reboot + merge
    DOWNLOADING --> IDLE : Cancel / Error
    VERIFYING --> IDLE : Verification failed
    FINALIZING --> IDLE : Finalization failed
    IDLE --> CLEANUP_PREVIOUS_UPDATE : Post-reboot merge
    CLEANUP_PREVIOUS_UPDATE --> IDLE : Merge complete
```

### 55.2.4 OTA 结果追踪（The OTA Result Tracking）

重启后，`update_engine` 确定前一次更新尝试的结果：

```cpp
// update_attempter_android.h
enum class OTAResult {
  NOT_ATTEMPTED,
  ROLLED_BACK,
  UPDATED_NEED_REBOOT,
  OTA_SUCCESSFUL,
};
```

`GetOTAUpdateResult()` 方法检查持久偏好（persistent preferences）和启动槽状态（boot slot state），以确定更新是否成功、被回滚或从未尝试。这驱动着指标上报和合并调度。

### 55.2.5 构建更新动作（Building the Update Actions）

当调用 `ApplyPayload` 时，`BuildUpdateActions` 构建管道：

```mermaid
flowchart TD
    subgraph "Action Pipeline Construction"
        A["Create InstallPlanAction<br/>with payload metadata"] --> B["Create DownloadAction<br/>with HttpFetcher"]
        B --> C["Create FilesystemVerifierAction<br/>hash verification"]
        C --> D["Create PostinstallRunnerAction<br/>runs postinstall scripts"]
    end

    subgraph "During Execution"
        E["DownloadAction streams data<br/>to DeltaPerformer"] --> F["DeltaPerformer applies<br/>operations to target partitions"]
        F --> G["FilesystemVerifier reads back<br/>and verifies hashes"]
        G --> H["PostinstallRunner mounts target<br/>and runs scripts"]
        H --> I[SetActiveBootSlot on success]
    end
```

### 55.2.6 Binder 服务接口（Binder Service Interface）

Binder 接口暴露了以下主要方法：

```
Source: system/update_engine/aosp/binder_service_android.h
```

| 方法 | 说明 |
|------|------|
| `applyPayload(url, offset, size, headers)` | 从 URL 开始更新 |
| `applyPayloadFd(fd, offset, size, headers)` | 从文件描述符开始更新 |
| `bind(callback)` | 注册状态回调 |
| `suspend()` | 暂停下载 |
| `resume()` | 恢复下载 |
| `cancel()` | 取消更新 |
| `resetStatus()` | 清除已完成/失败状态 |
| `verifyPayloadApplicable(metadata_file)` | 检查有效载荷是否可应用 |
| `allocateSpaceForPayload(metadata, headers)` | 为虚拟 A/B 预分配空间 |
| `cleanupSuccessfulUpdate(callback)` | 触发快照合并 |
| `setShouldSwitchSlotOnReboot(metadata)` | 设置槽位切换标志 |
| `resetShouldSwitchSlotOnReboot()` | 清除槽位切换标志 |
| `triggerPostinstall(partition)` | 为分区运行安装后脚本（postinstall） |

`applyPayload` 的头部是控制行为的键值对：

```
METADATA_HASH=<base64>     -- Expected hash of payload metadata
METADATA_SIZE=<bytes>      -- Size of payload metadata
PAYLOAD_HASH=<base64>      -- Expected hash of entire payload
PAYLOAD_SIZE=<bytes>       -- Size of entire payload
SWITCH_SLOT_ON_REBOOT=1    -- Whether to switch slots (default: 1)
RUN_POST_INSTALL=1         -- Whether to run postinstall (default: 1)
NETWORK_ID=<id>            -- Network to use for download
```

---
## 55.3 Payload 格式

OTA 负载是一个二进制文件，它编码了将源分区布局转换为目标布局所需的所有信息。完整更新和增量更新均使用相同的格式。

### 55.3.1 负载二进制结构

```
Source: system/update_engine/payload_consumer/payload_constants.cc
        system/update_engine/payload_consumer/payload_metadata.cc
```

负载以一个固定的 24 字节头部开始，随后是一个序列化的 protobuf 清单、一个可选的元数据签名、二进制数据块，最后是负载签名。

```mermaid
block-beta
    columns 1
    hdr_label["Payload Header (24 bytes)"]
    block:cells
        columns 4
        magic["Magic: 'CrAU'<br/>(4 bytes)"]
        version["Major Version<br/>(8 bytes, uint64)"]
        manifest_size["Manifest Size<br/>(8 bytes, uint64)"]
        sig_size["Metadata Sig Size<br/>(4 bytes, uint32)"]
    end
    manifest["DeltaArchiveManifest (protobuf)<br/>Partition list, operations, block size, timestamps"]
    metadata_sig["Metadata Signature<br/>(variable, size from header)"]
    blobs["Binary Data Blobs<br/>Compressed/raw data for operations"]
    payload_sig["Payload Signature<br/>(appended at end)"]
    classDef titleOnly fill:transparent,stroke:transparent
    class hdr_label titleOnly
```

头部字段在 `PayloadMetadata::ParsePayloadHeader` 中解析：

```cpp
// payload_metadata.cc
const uint64_t PayloadMetadata::kDeltaVersionOffset = sizeof(kDeltaMagic); // 4
const uint64_t PayloadMetadata::kDeltaVersionSize = 8;
const uint64_t PayloadMetadata::kDeltaManifestSizeOffset =
    kDeltaVersionOffset + kDeltaVersionSize;                               // 12
const uint64_t PayloadMetadata::kDeltaManifestSizeSize = 8;
const uint64_t PayloadMetadata::kDeltaMetadataSignatureSizeSize = 4;
// Total header: 4 + 8 + 8 + 4 = 24 bytes
```

魔数字节 `CrAU` 源自 Chrome OS 更新格式：

```cpp
// payload_constants.cc
const char kDeltaMagic[4] = {'C', 'r', 'A', 'U'};
```

### 55.3.2 主版本号和次版本号

负载格式有两个版本号：

**主版本号** 标识整体格式。目前仅支持版本 2 (Brillo)：

```cpp
const uint64_t kBrilloMajorPayloadVersion = 2;
const uint64_t kMinSupportedMajorPayloadVersion = kBrilloMajorPayloadVersion;
const uint64_t kMaxSupportedMajorPayloadVersion = kBrilloMajorPayloadVersion;
```

**次版本号** 标识所支持的操作和功能集：

| 次版本号 | 常量 | 功能 |
|---------|------|------|
| 0 | `kFullPayloadMinorVersion` | 完整负载（无需源） |
| 2 | `kSourceMinorPayloadVersion` | 基于源的增量更新（A 到 B） |
| 3 | `kOpSrcHashMinorPayloadVersion` | 每个操作的源哈希 |
| 4 | `kBrotliBsdiffMinorPayloadVersion` | BROTLI_BSDIFF、ZERO、DISCARD |
| 5 | `kPuffdiffMinorPayloadVersion` | PUFFDIFF 操作 |
| 6 | `kVerityMinorPayloadVersion` | Verity 哈希树 + FEC 生成 |
| 7 | `kPartialUpdateMinorPayloadVersion` | 部分更新（例如仅内核） |
| 8 | `kZucchiniMinorPayloadVersion` | ZUCCHINI 二进制差异 |
| 9 | `kLZ4DIFFMinorPayloadVersion` | 针对 EROFS 的 LZ4DIFF |
| 10 | `kZstdMinorPayloadVersion` | REPLACE_ZSTD（zstd 压缩的 REPLACE） |

```
Source: system/update_engine/payload_consumer/payload_constants.h
```

Android 17 增加了次版本号 10（`kZstdMinorPayloadVersion`），现在 `kMaxSupportedMinorPayloadVersion` 即为 `kZstdMinorPayloadVersion`。一个负载的次版本号是它所使用功能的最高版本；设备会拒绝任何次版本号超过其支持的最大值的负载（`kUnsupportedMinorPayloadVersion`，错误 45）。

### 55.3.3 DeltaArchiveManifest

清单是一个 protobuf 消息，描述了生成目标镜像所需的每个分区和每个操作。关键字段包括：

```protobuf
message DeltaArchiveManifest {
  repeated PartitionUpdate partitions = 13;
  uint32 block_size = 3;           // Typically 4096
  uint32 minor_version = 12;
  uint64 max_timestamp = 14;       // Anti-rollback timestamp
  DynamicPartitionMetadata dynamic_partition_metadata = 15;
}

message PartitionUpdate {
  string partition_name = 1;
  repeated InstallOperation operations = 7;
  PartitionInfo old_partition_info = 10;
  PartitionInfo new_partition_info = 11;
  // Verity/FEC fields ...
  repeated CowMergeOperation merge_operations = 18;
}

message InstallOperation {
  enum Type {
    REPLACE = 0;
    REPLACE_BZ = 1;
    SOURCE_COPY = 4;
    SOURCE_BSDIFF = 5;
    ZERO = 6;
    DISCARD = 7;
    REPLACE_XZ = 8;
    PUFFDIFF = 9;
    BROTLI_BSDIFF = 10;
    ZUCCHINI = 11;
    LZ4DIFF_BSDIFF = 12;
    LZ4DIFF_PUFFDIFF = 13;
    REPLACE_ZSTD = 14;  // Android 17: write zstd-decompressed data
  }
  Type type = 1;
  repeated Extent src_extents = 6;
  repeated Extent dst_extents = 8;
  uint64 data_offset = 4;
  uint64 data_length = 5;
  bytes src_sha256_hash = 9;
  bytes data_sha256_hash = 10;
}
```

### 55.3.4 安装操作类型

每个操作将源块转换为目标块：

```mermaid
flowchart LR
    subgraph "Full Operations (no source needed)"
        REPLACE["REPLACE<br/>Write raw data"]
        REPLACE_BZ["REPLACE_BZ<br/>Decompress bzip2, write"]
        REPLACE_XZ["REPLACE_XZ<br/>Decompress XZ, write"]
        REPLACE_ZSTD["REPLACE_ZSTD<br/>Decompress zstd, write"]
        ZERO["ZERO<br/>Write zeros"]
        DISCARD["DISCARD<br/>Issue TRIM/discard"]
    end

    subgraph "Delta Operations (require source)"
        SOURCE_COPY["SOURCE_COPY<br/>Copy blocks from source"]
        SOURCE_BSDIFF["SOURCE_BSDIFF<br/>Apply bsdiff patch"]
        BROTLI_BSDIFF["BROTLI_BSDIFF<br/>Brotli-compressed bsdiff"]
        PUFFDIFF["PUFFDIFF<br/>Deflate-aware diff"]
        ZUCCHINI["ZUCCHINI<br/>Binary executable diff"]
        LZ4DIFF["LZ4DIFF_*<br/>LZ4-aware diff for EROFS"]
    end
```

| 操作 | 是否需要源 | 描述 |
|------|-----------|------|
| `REPLACE` | 否 | 将原始未压缩数据写入目标区间 |
| `REPLACE_BZ` | 否 | 解压 bzip2 数据块，写入目标 |
| `REPLACE_XZ` | 否 | 解压 XZ 数据块，写入目标 |
| `REPLACE_ZSTD` | 否 | 解压 zstd 数据块，写入目标（Android 17） |
| `ZERO` | 否 | 用零填充目标区间 |
| `DISCARD` | 否 | 对目标区间发出 discard/trim 操作 |
| `SOURCE_COPY` | 是 | 从源复制区间到目标 |
| `SOURCE_BSDIFF` | 是 | 读取源，应用 bsdiff 补丁，写入目标 |
| `BROTLI_BSDIFF` | 是 | 类似 SOURCE_BSDIFF，但数据块采用 Brotli 压缩 |
| `PUFFDIFF` | 是 | 感知 deflate 的差异——处理 gzip/zlib 流 |
| `ZUCCHINI` | 是 | 感知可执行文件的二进制差异 |
| `LZ4DIFF_BSDIFF` | 是 | LZ4 压缩的块差异（EROFS 优化） |
| `LZ4DIFF_PUFFDIFF` | 是 | LZ4 + puffdiff 组合 |

### 55.3.5 完整负载与增量负载

**完整负载** 包含完整的目标镜像。每个操作都是 `REPLACE`、`ZERO` 或 `DISCARD` 的变体。不需要源分区。次版本号为 0（`kFullPayloadMinorVersion`）。完整负载较大，但可以更新任何设备，无论其当前状态如何。

**增量负载** 仅编码已知源镜像与目标镜像之间的差异。它们使用 `SOURCE_COPY`、`SOURCE_BSDIFF`、`PUFFDIFF`、`ZUCCHINI` 以及类似的需要引用源块的操作。增量负载要小得多（通常 50-200 MB，而完整负载为 2-4 GB），但要求设备运行的是确切的源构建版本。

```mermaid
flowchart TD
    subgraph "Full Payload"
        direction LR
        FP[Payload blob] --> FT[Target partition]
    end

    subgraph "Delta Payload"
        direction LR
        SP[Source partition] --> DIFF[Diff engine]
        DP["Payload blob<br/>patches + copies"] --> DIFF
        DIFF --> DT[Target partition]
    end
```

### 55.3.6 负载签名与验证

负载经过加密签名以防止篡改：

1. **元数据签名**：对头部 + 清单进行签名，在解析清单之前进行验证，以防止利用 protobuf 解析漏洞。

2. **负载签名**：对整个负载（不包括签名本身）进行签名，在所有操作应用完成后进行验证。

```
Source: system/update_engine/payload_consumer/payload_verifier.h
```

设备在 `/system/etc/security/otacerts.zip`（或 `kUpdateCertificatesPath` 指定的路径）中携带受信任的证书。在验证期间，`PayloadVerifier` 从这些证书中提取公钥，并验证 RSA/EC 签名。

```mermaid
sequenceDiagram
    participant S as OTA Server
    participant UE as update_engine
    participant V as PayloadVerifier

    S->>UE: Payload (header + manifest + data + signatures)
    UE->>V: Validate metadata signature
    V->>V: Load certificates from otacerts.zip
    V->>V: Verify RSA/EC signature over header+manifest
    V-->>UE: Metadata OK

    Note over UE: Apply operations...

    UE->>V: Verify payload signature
    V->>V: Hash entire payload (minus signature)
    V->>V: Verify hash against signed hash
    V-->>UE: Payload OK
```

---
## 55.4 DeltaPerformer（增量执行器）

`DeltaPerformer` 是实际将负载操作应用到目标分区的工作类。它实现了 `FileWriter`（文件写入器）接口，在下载负载字节时增量接收这些字节。

### 55.4.1 流式应用

```
Source: system/update_engine/payload_consumer/delta_performer.h
        system/update_engine/payload_consumer/delta_performer.cc
```

当负载块从网络到达时，会重复调用 `DeltaPerformer::Write()`。执行器维护内部状态以跟踪解析/应用过程中的当前位置：

```mermaid
flowchart TD
    A[Receive bytes via Write] --> B{Header parsed?}
    B -->|No| C[Accumulate bytes in buffer]
    C --> D{Enough for header?}
    D -->|No| E[Return, wait for more]
    D -->|Yes| F["Parse header: magic, version,<br/>manifest size, sig size"]
    F --> G{Manifest complete?}
    G -->|No| E
    G -->|Yes| H[Parse protobuf manifest]
    H --> I[Validate manifest]
    I --> J[PreparePartitionsForUpdate]
    B -->|Yes| K{All operations done?}
    K -->|No| L{"Enough data for<br/>current operation?"}
    L -->|No| E
    L -->|Yes| M[Execute operation]
    M --> N[Advance to next operation]
    N --> K
    K -->|Yes| O[Extract and verify signature]
```

执行器中的关键状态变量：

```cpp
class DeltaPerformer : public FileWriter {
  DeltaArchiveManifest manifest_;
  bool manifest_parsed_{false};
  bool manifest_valid_{false};

  std::vector<PartitionUpdate> partitions_;
  size_t current_partition_{0};
  size_t next_operation_num_{0};
  size_t num_total_operations_{0};

  brillo::Blob buffer_;             // Accumulates incoming data
  uint64_t buffer_offset_{0};       // Offset in blob section
  uint32_t block_size_{0};          // From manifest (usually 4096)

  HashCalculator payload_hash_calculator_;
  HashCalculator signed_hash_calculator_;
};
```

### 55.4.2 操作分发

解析清单并准备好分区后，每个操作会根据其类型进行分发：

```cpp
bool DeltaPerformer::PerformInstallOperation(
    const InstallOperation& operation) {
  switch (operation.type()) {
    case InstallOperation::REPLACE:
    case InstallOperation::REPLACE_BZ:
    case InstallOperation::REPLACE_XZ:
    case InstallOperation::REPLACE_ZSTD:   // Android 17
      return PerformReplaceOperation(operation);
    case InstallOperation::ZERO:
    case InstallOperation::DISCARD:
      return PerformZeroOrDiscardOperation(operation);
    case InstallOperation::SOURCE_COPY:
      return PerformSourceCopyOperation(operation, &error);
    case InstallOperation::SOURCE_BSDIFF:
    case InstallOperation::BROTLI_BSDIFF:
    case InstallOperation::PUFFDIFF:
    case InstallOperation::ZUCCHINI:
    case InstallOperation::LZ4DIFF_BSDIFF:
    case InstallOperation::LZ4DIFF_PUFFDIFF:
      return PerformDiffOperation(operation, &error);
  }
}
```

对于 `REPLACE_*` 操作，通过在分区写入器之上堆叠合适的 `ExtentWriter` 来应用解压缩。`InstallOperationExecutor::ExecuteReplaceOperation` 根据操作类型，将基础写入器包装在 `BzipExtentWriter`、`XzExtentWriter` 或 Android 17 中新增的 `ZstdExtentWriter` 中，然后将解压缩后的字节写入目标区域：

```
Source: system/update_engine/payload_consumer/install_operation_executor.cc
        system/update_engine/payload_consumer/zstd_extent_writer.cc
```

```cpp
if (operation.type() == InstallOperation::REPLACE_BZ) {
  writer = std::make_unique<BzipExtentWriter>(std::move(writer));
} else if (operation.type() == InstallOperation::REPLACE_XZ) {
  writer = std::make_unique<XzExtentWriter>(std::move(writer));
} else if (operation.type() == InstallOperation::REPLACE_ZSTD) {
  writer = std::make_unique<ZstdExtentWriter>(std::move(writer));
}
```

`ZstdExtentWriter` 将传入的字节送入流式 `ZSTD_DStream`，并将解压缩后的输出转发到堆栈中的下一个写入器。

### 55.4.3 分区写入器

实际的 I/O 委托给 `PartitionWriterInterface`（分区写入器接口）的实现。对于标准的 A/B 更新，`PartitionWriter` 直接写入块设备。对于带压缩的虚拟 A/B（Virtual A/B），`VABCPartitionWriter` 通过 COW 写入器进行写入。

```
Source: system/update_engine/payload_consumer/vabc_partition_writer.h
```

```mermaid
classDiagram
    class PartitionWriterInterface {
        <<interface>>
        +Init()
        +PerformZeroOrDiscardOperation()
        +PerformSourceCopyOperation()
        +PerformReplaceOperation()
        +PerformDiffOperation()
        +CheckpointUpdateProgress()
        +FinishedInstallOps()
        +Close()
    }

    class PartitionWriter {
        -FileDescriptorPtr target_fd_
        +writes directly to block device
    }

    class VABCPartitionWriter {
        -ICowWriter cow_writer_
        -ExtentMap xor_map_
        +writes through COW layer
    }

    PartitionWriterInterface <|-- PartitionWriter
    PartitionWriterInterface <|-- VABCPartitionWriter
```

VABC 分区写入器将 OTA 操作转换为 COW 操作：

| OTA 操作 | COW 操作 |
|--------------|---------------|
| `ZERO` | `COW_ZERO` |
| `SOURCE_COPY` | `COW_COPY` |
| `REPLACE` / `*_BSDIFF` 等 | `COW_REPLACE` |

### 55.4.4 检查点与恢复

`DeltaPerformer` 支持恢复被中断的更新。它会定期（每隔 `kCheckpointFrequencySeconds`）将进度保存到持久化首选项中：

```cpp
bool DeltaPerformer::CheckpointUpdateProgress(bool force) {
  // Save: current operation number, manifest metadata hash,
  // partition states, etc.
  Checkpoint();
  // On resume, CanResumeUpdate() checks the stored hash against
  // the new payload's hash to determine if resume is possible.
}
```

当设备在更新过程中重启（断电、崩溃）时，下一次 `ApplyPayload` 调用会检测已存储的检查点，并从上次中断的位置继续执行，跳过已应用的操作。

---
## 55.5 A/B 更新：插槽切换与回滚

### 55.5.1 引导控制硬件抽象层（Boot Control HAL）

插槽管理层被抽象在 `BootControlInterface` 背后：

```
Source: system/update_engine/common/boot_control_interface.h
```

```cpp
class BootControlInterface {
 public:
  using Slot = unsigned int;
  static const Slot kInvalidSlot = UINT_MAX;

  virtual unsigned int GetNumSlots() const = 0;
  virtual Slot GetCurrentSlot() const = 0;
  virtual bool GetPartitionDevice(const std::string& partition_name,
                                  Slot slot, std::string* device) const = 0;
  virtual bool IsSlotBootable(Slot slot) const = 0;
  virtual bool MarkSlotUnbootable(Slot slot) = 0;
  virtual bool SetActiveBootSlot(Slot slot) = 0;
  virtual Slot GetActiveBootSlot() = 0;
  virtual bool MarkBootSuccessfulAsync(
      base::Callback<void(bool)> callback) = 0;
  virtual bool IsSlotMarkedSuccessful(Slot slot) const = 0;
};
```

在 Android 上，`BootControlAndroid` 通过引导控制硬件抽象层（Boot Control HAL）（`IBootControl`）实现此功能：

```
Source: system/update_engine/aosp/boot_control_android.h
```

```cpp
class BootControlAndroid final : public BootControlInterface {
  std::unique_ptr<android::hal::BootControlClient> module_;
  std::unique_ptr<DynamicPartitionControlAndroid> dynamic_control_;
};
```

### 55.5.2 插槽命名约定

AOSP 支持最多 26 个插槽（A 到 Z），尽管实际中仅使用 2 个：

```cpp
static std::string SlotName(Slot slot) {
  if (slot == kInvalidSlot) return "INVALID";
  if (slot < 26) return std::string(1, 'A' + slot);
  return "TOO_BIG";
}
```

分区名称带有后缀：`system_a`、`system_b`、`boot_a`、`boot_b` 等。

### 55.5.3 A/B 更新生命周期

```mermaid
sequenceDiagram
    participant App as OTA Client App
    participant UE as update_engine
    participant BC as BootControl HAL
    participant BL as Bootloader
    participant UV as update_verifier

    App->>UE: applyPayload(url, headers)
    UE->>BC: GetCurrentSlot() -> A
    Note over UE: Target slot = B

    UE->>UE: Download + apply payload to slot B
    UE->>BC: SetActiveBootSlot(B)
    UE->>App: Status: UPDATED_NEED_REBOOT

    App->>App: Schedule reboot

    Note over BL: Device reboots
    BL->>BL: Boot from slot B (newly active)
    BL->>BL: Increment retry counter

    Note over UV: First boot into new slot
    UV->>UV: Read care_map, verify dm-verity blocks
    UV->>BC: MarkBootSuccessful()

    Note over UE: On next update_engine start
    UE->>UE: GetOTAUpdateResult() -> OTA_SUCCESSFUL
    UE->>UE: CleanupPreviousUpdate (VAB merge)
```

### 55.5.4 引导加载程序集成

引导加载程序维护每个插槽的元数据：

| 字段 | 描述 |
|-------|-------------|
| `bootable` | 插槽是否可以引导 |
| `successful` | 插槽是否已验证成功 |
| `active` | 下次应引导哪个插槽 |
| `retry_count` | 在标记为不可引导前剩余的引导尝试次数 |

引导流程：

```mermaid
flowchart TD
    A[Bootloader starts] --> B{Active slot bootable?}
    B -->|Yes| C[Boot active slot]
    C --> D{retry_count > 0?}
    D -->|Yes| E[Decrement retry_count]
    E --> F[Continue boot]
    D -->|No| G{Slot marked successful?}
    G -->|Yes| F
    G -->|No| H[Mark slot unbootable]
    H --> I[Switch to other slot]
    I --> B

    B -->|No| I

    F --> J[Android boots]
    J --> K[update_verifier runs]
    K --> L{Verification OK?}
    L -->|Yes| M[MarkBootSuccessful]
    L -->|No| N[Reboot - retry_count decremented]
    N --> A
```

### 55.5.5 回滚机制

回滚是自动的，无需用户干预：

1. **引导失败**：如果设备完全无法引导新插槽，引导加载程序的重试计数器归零，然后切换回旧插槽。

2. **验证失败**：`update_verifier` 读取 `care_map` 中列出的所有块，并依赖设备映射器验证（dm-verity）来检测损坏。如果任何读取失败，设备会重新启动。失败次数足够多后，引导加载程序将该插槽标记为不可引导。

3. **显式回滚**：可以请求 `update_engine` 进行回滚，方法是将前一插槽重新标记为活跃，但这通常不向用户公开。

```
Source: bootable/recovery/update_verifier/update_verifier.cpp
```

```cpp
// update_verifier relies on device-mapper-verity (dm-verity) to capture
// any corruption on the partitions being verified. The verification will
// be skipped if dm-verity is not enabled on the device.
//
// Upon detecting verification failures, the device will be rebooted.
```

### 55.5.6 受关注映射表（care_map）

`care_map` 是一个协议缓冲区（protobuf）文件，列出每个分区中包含有意义数据的块（相对于空闲/未使用空间）。`update_verifier` 仅读取这些“受关注”的块来触发设备映射器验证（dm-verity）检查，而无需读取整个分区：

```protobuf
// bootable/recovery/update_verifier/care_map.proto
message CareMap {
  message PartitionInfo {
    string name = 1;
    string ranges = 2;        // Block ranges, e.g., "0-1000,2000-3000"
    string id = 3;            // Hash/id
    string fingerprint = 4;   // Build fingerprint
  }
  repeated PartitionInfo partitions = 1;
}
```

---
## 55.6 虚拟 A/B 更新

虚拟 A/B 是最复杂的更新方案。它通过使用写时复制（COW）快照，在提供与 A/B 方案相同的无缝更新体验的同时，所需的存储空间与非 A/B 方案大致相同。

### 55.6.1 架构概览

```
Source: system/fs/fs_mgr/libsnapshot/
        system/update_engine/aosp/dynamic_partition_control_android.h
```

关键思路：虚拟 A/B 并不维护每个分区的完整副本，而只存储正在运行（源）版本与更新后（目标）版本之间的*差异*。这些差异以 COW 格式存储，守护进程 `snapuserd` 向系统其余部分呈现基础分区和 COW 数据合并后的视图。

```mermaid
flowchart TD
    subgraph "Before Update"
        SA["system_a<br/>Running"] --> |dm-verity| USER[Userspace]
        SB["system_b<br/>Base image<br/>(may be old)"]
    end

    subgraph "During Update"
        SA2["system_a<br/>Running"] --> |dm-verity| USER2[Userspace]
        UE[update_engine] --> |Write changed blocks| COW["COW device<br/>on /data or super"]
    end

    subgraph "After Reboot (pre-merge)"
        SB3["system_b<br/>Base"] --> |input| SU[snapuserd]
        COW3[COW data] --> |input| SU
        SU --> |merged view| DM[dm-user device]
        DM --> |dm-verity| USER3[Userspace]
    end

    subgraph "After Merge"
        SB4["system_b<br/>Fully updated"] --> |dm-verity| USER4[Userspace]
        Note4[COW data deleted]
    end
```

### 55.6.2 动态分区与 Super

虚拟 A/B 构建在*动态分区*特性（Android 10 引入）之上，后者使用一个包含逻辑卷元数据的“super”分区。super 分区是一个物理分区，其中包含一个类似 GPT 的元数据表（LpMetadata），描述其内部的逻辑分区（system、vendor、product 等）。

对于虚拟 A/B，逻辑分区在元数据中有 A 和 B 条目，但实际数据可以重叠，因为非活动槽位在创建 COW 之前可能并不实际存在。

### 55.6.3 快照管理器

`ISnapshotManager` 接口（由 `SnapshotManager` 实现）协调快照的创建、合并和清理：

```
Source: system/fs/fs_mgr/libsnapshot/include/libsnapshot/snapshot.h
```

```cpp
class ISnapshotManager {
 public:
  virtual bool BeginUpdate() = 0;
  virtual bool CancelUpdate() = 0;
  virtual bool FinishedSnapshotWrites(bool wipe) = 0;
  // Map a snapshotted partition for the first stage of init.
  virtual bool MapAllSnapshots(const std::chrono::milliseconds& timeout) = 0;
  virtual bool UnmapAllSnapshots() = 0;
  // Initiate merge of all snapshots.
  virtual bool InitiateMerge() = 0;
  // Process the merge (called repeatedly until complete).
  virtual UpdateState ProcessUpdateState(
      const std::function<bool()>& callback,
      const std::function<bool()>& before_cancel) = 0;
  // Get overall update state.
  virtual UpdateState GetUpdateState(double* progress = nullptr) = 0;
};
```

### 55.6.4 COW 格式

写时复制格式高效地存储已修改的块。AOSP 对此格式进行了迭代；v2 和 v3 版本仍然可读，Android 17 的写入器（`CowWriterV3`）输出 v3 布局（`header_.prefix.major_version = 3`）：

```
Source: system/fs/fs_mgr/libsnapshot/libsnapshot_cow/writer_v3.cpp
        system/fs/fs_mgr/libsnapshot/libsnapshot_cow/cow_format.cpp
```

v3 格式携带每操作的压缩元数据，因此一个 COW 镜像可以混合未压缩、lz4 和 zstd 块，并支持通过 `--compression_factor` 选择的更大压缩因子（4k 至 256k）。

COW 操作：

| 操作 | 描述 |
|-----------|-------------|
| `COW_COPY` | 块未改变；从源读取 |
| `COW_REPLACE` | 块被替换；完整的新的数据在 COW 中 |
| `COW_ZERO` | 块全为零 |
| `COW_XOR` | 块轻微改变；存储 XOR 增量 |
| `COW_LABEL` | 用于崩溃恢复的检查点标记 |

```mermaid
flowchart LR
    subgraph "COW File Structure"
        H["Header<br/>version, block size,<br/>op count"] --> OPS["Operation Table<br/>sequence of<br/>CowOperation entries"]
        OPS --> DATA["Data Section<br/>compressed blocks<br/>for REPLACE ops"]
    end

    subgraph "CowOperation"
        direction TB
        T[type: COPY/REPLACE/ZERO/XOR]
        S[source_block: source offset]
        N[new_block: target block]
        D[data_offset: offset in data section]
        CMP[compression: lz4/zstd/none]
    end
```

### 55.6.5 snapuserd

`snapuserd` 是为快照块设备提供服务的用户空间守护进程。它在启动过程非常早的阶段（第一阶段 init）运行，并通过用户空间块设备向内核呈现基础分区和 COW 数据的合并视图。该块设备抽象在 `IBlockServer` 接口之后：历史上唯一的后端是 `dm-user`，但 Android 17 添加了一个 `ublk` 后端，守护进程可以在启动时选择该后端（在第 55.26 节中介绍）。该接口位于 `snapuserd/include/snapuserd/block_server.h`；两个实现分别是 `dm_user_block_server.cpp` 和 `ublk_block_server.cpp`。

```
Source: system/fs/fs_mgr/libsnapshot/snapuserd/
        system/fs/fs_mgr/libsnapshot/snapuserd/user-space-merge/
        system/fs/fs_mgr/libsnapshot/snapuserd/include/snapuserd/block_server.h
```

```mermaid
flowchart TD
    subgraph "Kernel Space"
        DM_USER["dm-user device<br/>/dev/dm-N"]
        DM_VERITY[dm-verity]
    end

    subgraph "User Space"
        SNAPUSERD[snapuserd daemon]
        subgraph "Workers"
            RW1[ReadWorker 1]
            RW2[ReadWorker 2]
            MW[MergeWorker]
            RA[ReadAhead Thread]
        end
    end

    subgraph "Storage"
        BASE["Base partition<br/>system_b on super"]
        COW_DEV["COW device<br/>on /data"]
    end

    DM_USER <--> SNAPUSERD
    SNAPUSERD --> RW1
    SNAPUSERD --> RW2
    SNAPUSERD --> MW
    SNAPUSERD --> RA
    RW1 --> BASE
    RW1 --> COW_DEV
    MW --> BASE
    RA --> COW_DEV
    DM_USER --> DM_VERITY
    DM_VERITY --> MOUNT[Mounted filesystem]
```

`SnapshotHandler` 类管理单个分区快照：

```cpp
// snapuserd_core.h
class SnapshotHandler : public std::enable_shared_from_this<SnapshotHandler> {
 public:
  SnapshotHandler(std::string misc_name,
                  std::string cow_device,
                  std::string backing_device,
                  std::string base_path_merge,
                  std::shared_ptr<IBlockServerOpener> opener,
                  HandlerOptions options);

  bool InitCowDevice();
  bool Start();
  bool InitializeWorkers();
  // ...
};
```

### 55.6.6 合并过程

设备启动到新槽位且 `update_verifier` 确认完整性后，必须将 COW 数据*合并*到基础分区。这将永久应用更新并释放 COW 存储。

```mermaid
sequenceDiagram
    participant UE as update_engine
    participant CPA as CleanupPreviousUpdateAction
    participant SM as SnapshotManager
    participant SU as snapuserd

    UE->>CPA: PerformAction()
    CPA->>CPA: WaitBootCompleted
    CPA->>CPA: CheckSlotMarkedSuccessful
    CPA->>SM: InitiateMerge()
    SM->>SU: Start merge workers

    loop For each snapshot partition
        SU->>SU: ReadAhead reads COW blocks
        SU->>SU: MergeWorker writes to base partition
        SU->>SU: Update merge state
        SU->>SM: CommitMerge(num_ops)
    end

    SM->>CPA: Merge complete
    CPA->>SM: Cleanup snapshots
    CPA->>UE: ActionComplete(kSuccess)
```

合并过程在后台进行，由 `CleanupPreviousUpdateAction` 协调：

```
Source: system/update_engine/aosp/cleanup_previous_update_action.h
```

```cpp
class CleanupPreviousUpdateAction : public Action<...> {
  void PerformAction() override;
  // Internal flow:
  // 1. ScheduleWaitBootCompleted
  // 2. CheckSlotMarkedSuccessfulOrSchedule
  // 3. StartMerge -> InitiateMergeAndWait
  // 4. WaitForMergeOrSchedule (polls merge progress)
  // 5. ReportMergeStats
};
```

### 55.6.7 合并状态机

```mermaid
stateDiagram-v2
    [*] --> MERGE_READY : COW created, rebooted
    MERGE_READY --> MERGE_BEGIN : InitiateMerge
    MERGE_BEGIN --> MERGE_IN_PROGRESS : Workers started
    MERGE_IN_PROGRESS --> MERGE_IN_PROGRESS : Processing blocks
    MERGE_IN_PROGRESS --> MERGE_COMPLETE : All blocks merged
    MERGE_IN_PROGRESS --> MERGE_FAILED : I/O error
    MERGE_FAILED --> MERGE_BEGIN : Retry
    MERGE_COMPLETE --> [*] : Cleanup
```

在 `snapuserd` 内部，每个块组的合并状态跟踪细粒度的进度：

```cpp
enum class MERGE_GROUP_STATE {
    GROUP_MERGE_PENDING,
    GROUP_MERGE_RA_READY,
    GROUP_MERGE_IN_PROGRESS,
    GROUP_MERGE_COMPLETED,
    GROUP_MERGE_FAILED,
    GROUP_INVALID,
};
```

### 55.6.8 压缩与 XOR

虚拟 A/B 压缩（VABC）压缩 COW 数据以节省空间。支持的压缩算法：

| 算法 | 属性值 | 特性 |
|-----------|---------------|-----------------|
| LZ4 | `lz4` | 解压速度快，压缩比适中 |
| Zstandard | `zstd` | 压缩比更好，速度良好 |
| 无 | `none` | 不压缩 |

XOR 压缩（`ro.virtual_ab.compression.xor.enabled=true`）通过存储 XOR 增量而非完整替换块来进一步减小 COW 体积。当一个块仅发生微小变化（例如头部中的时间戳）时，新旧块的 XOR 压缩效果远好于完整的新块。

```mermaid
flowchart LR
    subgraph "Without XOR"
        OLD1["Old block<br/>4096 bytes"] --> STORE1["Store full new block<br/>4096 bytes raw"]
    end

    subgraph "With XOR"
        OLD2[Old block] --> XOR[XOR]
        NEW2[New block] --> XOR
        XOR --> DELTA["XOR delta<br/>mostly zeros"]
        DELTA --> COMPRESS["Compress<br/>lz4/zstd"]
        COMPRESS --> STORED[Stored: ~100 bytes]
    end
```

### 55.6.9 空间分配

在更新开始之前，`update_engine` 必须确保有足够空间用于 COW 数据。这由 `AllocateSpaceForPayload` 处理：

```cpp
// update_attempter_android.h
uint64_t AllocateSpaceForPayload(
    const std::string& metadata_filename,
    const std::vector<std::string>& key_value_pair_headers,
    Error* error) override;
```

COW 数据可以存储在：

- **Super 分区空闲空间**：如果 super 分区有未使用的容量。
- **Uerdata 分区**：`/data` 分区提供溢出存储。

系统检查 `ro.virtual_ab.compression.enabled` 并根据负载清单估算 COW 大小。如果可用空间不足，API 返回所需大小，框架可以提示用户释放空间。

---
## 55.7 有效载荷生成

OTA 有效载荷（OTA payloads）在构建服务器上使用 Python 脚本和原生工具生成。

### 55.7.1 ota_from_target_files

OTA 生成的主要入口点：

```
Source: build/make/tools/releasetools/ota_from_target_files.py
```

用法：
```bash
# Full OTA
ota_from_target_files target-files.zip ota_package.zip

# Incremental OTA
ota_from_target_files -i source-target-files.zip \
    target-target-files.zip ota_package.zip
```

该脚本支持大量选项：

```python
# Key options (from source)
OPTIONS.wipe_user_data = False
OPTIONS.worker_threads = multiprocessing.cpu_count() // 2
OPTIONS.two_step = False
OPTIONS.include_secondary = False
OPTIONS.block_based = True
OPTIONS.disable_vabc = False
OPTIONS.enable_vabc_xor = True
OPTIONS.enable_zucchini = False
OPTIONS.enable_puffdiff = None
OPTIONS.enable_lz4diff = False
OPTIONS.vabc_compression_param = None    # lz4, zstd, none
OPTIONS.max_threads = None
OPTIONS.vabc_cow_version = None
OPTIONS.compression_factor = None        # 4k-256k
OPTIONS.enable_replace_zstd = False      # Android 17: zstd for REPLACE ops
```

`--enable_replace_zstd` 标志（在 Android 17 中添加）使 `delta_generator` 发出 `REPLACE_ZSTD` 操作而非普通的 `REPLACE`，从而缩小完整有效载荷以及增量有效载荷的完整部分。该标志通过 `--enable_replace_zstd=true` 传递给原生生成器，并与 `--disable_replace_compression` 互斥禁用。

生成过程中引用的关键常量：

```python
POSTINSTALL_CONFIG = 'META/postinstall_config.txt'
DYNAMIC_PARTITION_INFO = 'META/dynamic_partitions_info.txt'
MISC_INFO = 'META/misc_info.txt'
AB_PARTITIONS = 'META/ab_partitions.txt'
```

### 55.7.2 生成流程

```mermaid
flowchart TD
    subgraph "Input"
        TF["target-files.zip<br/>Contains all images,<br/>metadata, keys"]
        SF["source-files.zip<br/>Only for incremental"]
    end

    subgraph "ota_from_target_files.py"
        A[Parse META/misc_info.txt] --> B{A/B device?}
        B -->|Yes| C[Generate A/B payload]
        B -->|No| D[Generate non-A/B package]

        C --> E[Extract images from target-files]
        E --> F["Call PayloadGenerator<br/>which invokes delta_generator"]
        F --> G[Generate payload.bin]
        G --> H[Sign payload]
        H --> I[Generate properties file]
        I --> J[Package into OTA zip]
        J --> K[Sign OTA zip]
    end

    subgraph "Output"
        OTA["ota_package.zip<br/>Contains payload.bin,<br/>properties, metadata"]
    end

    TF --> A
    SF --> A
    K --> OTA
```

### 55.7.3 brillo_update_payload

用于直接操作有效载荷的低级 Shell 脚本：

```
Source: system/update_engine/scripts/brillo_update_payload
```

命令：
```bash
# Generate unsigned payload
brillo_update_payload generate \
    --payload output.bin \
    --target_image target.img \
    [--source_image source.img]   # Omit for full payload

# Generate hash for signing
brillo_update_payload hash \
    --unsigned_payload payload.bin \
    --signature_size 256 \
    --payload_hash_file payload_hash \
    --metadata_hash_file metadata_hash

# Insert signatures
brillo_update_payload sign \
    --unsigned_payload unsigned.bin \
    --payload signed.bin \
    --signature_size 256 \
    --payload_signature_file payload.sig \
    --metadata_signature_file metadata.sig

# Extract properties
brillo_update_payload properties \
    --payload signed.bin \
    --properties_file props.txt

# Verify payload
brillo_update_payload verify \
    --payload signed.bin \
    --target_image target.img \
    [--source_image source.img]
```

### 55.7.4 delta_generator

执行实际差异计算的原生二进制文件：

```
Source: system/update_engine/payload_generator/generate_delta_main.cc
        system/update_engine/payload_generator/delta_diff_generator.h
```

```cpp
// delta_diff_generator.h
bool GenerateUpdatePayloadFile(const PayloadGenerationConfig& config,
                               const std::string& output_path,
                               const std::string& private_key_path,
                               uint64_t* metadata_size);
```

对于每个分区，`delta_generator`：

1. 读取源镜像和目标镜像。
2. 识别文件系统类型（ext4、EROFS 等）。
3. 按文件对块进行分组以便更好地进行差异比较。
4. 为每个块范围选择最佳差异算法：
   - 对于相同块使用 `SOURCE_COPY`。
   - 对于零填充块使用 `ZERO`。
   - 根据内容类型和启用的功能选择 `BSDIFF`、`PUFFDIFF`、`ZUCCHINI` 或 `LZ4DIFF`。
   - 使用 `REPLACE`（带压缩）作为回退。
5. 将操作和数据块序列化为有效载荷格式。

### 55.7.5 差异算法选择

```mermaid
flowchart TD
    A[Block range to encode] --> B{Identical to source?}
    B -->|Yes| C[SOURCE_COPY]
    B -->|No| D{All zeros?}
    D -->|Yes| E[ZERO]
    D -->|No| F{"LZ4-compressed<br/>EROFS block?"}
    F -->|Yes| G{LZ4DIFF enabled?}
    G -->|Yes| H["LZ4DIFF_BSDIFF or<br/>LZ4DIFF_PUFFDIFF"]
    G -->|No| I[Fall through]
    F -->|No| I
    I --> J{Deflate stream?}
    J -->|Yes| K{PUFFDIFF enabled?}
    K -->|Yes| L[PUFFDIFF]
    K -->|No| M[Fall through]
    J -->|No| M
    M --> N{Executable code?}
    N -->|Yes| O{ZUCCHINI enabled?}
    O -->|Yes| P[ZUCCHINI]
    O -->|No| Q[BROTLI_BSDIFF]
    N -->|No| Q
    Q --> R{"Diff smaller than<br/>REPLACE?"}
    R -->|Yes| S[Use diff]
    R -->|No| T[REPLACE with compression]
```

### 55.7.6 OTA 包结构

对于 A/B 设备，输出的 OTA zip 包含：

```
ota_package.zip
    payload.bin                    -- The binary payload
    payload_properties.txt         -- Key-value metadata
    META-INF/
        com/android/metadata       -- Package metadata
        com/android/metadata.pb    -- Protobuf metadata
    care_map.pb                    -- Block care map for verification
```

`payload_properties.txt` 包含客户端所需的值：

```
FILE_HASH=<sha256>
FILE_SIZE=<bytes>
METADATA_HASH=<sha256>
METADATA_SIZE=<bytes>
```

对于非 A/B 设备，zip 包包含传统的 updater-script 和 update-binary，而不是 payload.bin。
## 55.8 流式更新（Streaming Updates）

A/B 机制的关键优势之一是支持**流式**更新——负载可以在下载过程中同时应用，无需先保存整个文件。

### 55.8.1 下载架构（Download Architecture）

```mermaid
flowchart LR
    subgraph "Network"
        SERVER["OTA Server<br/>HTTPS"]
    end

    subgraph "update_engine"
        FETCHER["HttpFetcher<br/>libcurl-based"]
        DA[DownloadAction]
        DP[DeltaPerformer]
    end

    subgraph "Storage"
        TARGET["Target partition<br/>or COW device"]
    end

    SERVER -->|HTTP GET with Range| FETCHER
    FETCHER -->|byte chunks| DA
    DA -->|"Write()"| DP
    DP -->|block writes| TARGET
```

`LibcurlHttpFetcher` 负责处理：

- 基于 TLS 的 HTTP/HTTPS 下载。
- 用于恢复中断下载的区间请求（Range requests）。
- 通过 `NetworkSelectorInterface` 进行网络选择（蜂窝网络 vs Wi-Fi）。

### 55.8.2 流式流程（Streaming Flow）

由于 `DeltaPerformer` 是增量处理负载：

1. 从第一个数据块解析头部（24 字节）。
2. 持续累积字节，直到获得完整的清单（manifest）。
3. 解析清单并准备分区。
4. 对于后续的每个操作，等待足够的数据块字节到达后，立即应用该操作。
5. 写入操作采用流水线方式：当一个操作的数据正在写入目标时，下一个操作的数据正在下载。

这意味着设备永远不需要预留等于完整负载大小的空闲空间。`DeltaPerformer::buffer_` 缓冲区仅保存当前操作的数据。

### 55.8.3 基于文件描述符的更新（File Descriptor-Based Updates）

除了基于 URL 的流式更新外，还可以从本地文件描述符应用更新：

```java
// UpdateEngine.java
updateEngine.applyPayloadFd(fd, offset, size, headerKeyValuePairs);
```

此方式用于：

- ADB sideload：`adb sideload ota_package.zip`
- SD 卡安装
- OTA 客户端应用下载到本地存储的更新

### 55.8.4 网络考量（Network Considerations）

更新引擎支持：

- **暂停/恢复**：如果设备失去连接，则暂停下载。恢复时使用 HTTP Range 头从断点处继续。
- **多网络**：`NETWORK_ID` 头部允许指定要使用的网络接口。
- **计费网络感知**：OTA 客户端（而非 update_engine 本身）通常决定是否在计费网络上下载。

---
## 55.9 恢复模式（Recovery Mode）

虽然 A/B 和虚拟 A/B 更新避免了恢复模式，但恢复模式仍然是非 A/B 更新的机制，并提供了重要的回退功能。

### 55.9.1 恢复架构（Recovery Architecture）

```
Source: bootable/recovery/recovery_main.cpp
        bootable/recovery/recovery.cpp
```

恢复是一个精简的 Linux 环境，拥有自己的 init、UI 和一组精简后的工具。在非 A/B 设备上，它位于专用的 `recovery` 分区中。在 A/B 设备上，它嵌入在 `boot` 或 `init_boot` 分区中，并在启动时被提取出来。

```mermaid
flowchart TD
    subgraph "Bootloader"
        BL[Bootloader checks BCB]
    end

    subgraph "Recovery Environment"
        INIT[Recovery init]
        MAIN["recovery_main.cpp<br/>main()"]
        REC["recovery.cpp<br/>start_recovery()"]
        UI["RecoveryUI<br/>screen/text UI"]
        INSTALL["install.cpp<br/>InstallPackage()"]
        FASTBOOT["fastboot.cpp<br/>StartFastboot()"]
    end

    BL -->|boot-recovery| INIT
    INIT --> MAIN
    MAIN --> |--fastboot| FASTBOOT
    MAIN --> |default| REC
    REC --> UI
    REC --> INSTALL
```

### 55.9.2 引导加载程序控制块（Bootloader Control Block, BCB）

恢复系统通过引导加载程序控制块（Bootloader Control Block，BCB）与主系统通信，BCB 是 `misc` 分区中的一个已知结构：

```
Source: bootable/recovery/bootloader_message/
```

```cpp
struct bootloader_message {
    char command[32];     // "boot-recovery", "boot-fastboot", etc.
    char status[32];      // Status string (deprecated)
    char recovery[768];   // Recovery command args, newline-separated
    char stage[32];       // Multi-stage update progress
    char reserved[1184];  // Reserved for future use
};
```

BCB 协议如下：

1. 主系统将 `boot-recovery` 写入 `command`，将恢复参数写入 `recovery`。
2. 引导加载程序读取 `command` 并引导进入恢复模式。
3. 恢复系统从 BCB 读取其参数。
4. 完成后，恢复系统清除 BCB，以便设备正常启动。

### 55.9.3 恢复命令（Recovery Commands）

```
Source: bootable/recovery/recovery.cpp (start_recovery function)
```

恢复系统通过 BCB 或 `/cache/recovery/command` 接受以下命令：

| 命令 | 描述 |
|---------|-------------|
| `--update_package=<path>` | 安装 OTA 包 |
| `--install_with_fuse` | 对大包使用 FUSE |
| `--wipe_data` | 恢复出厂设置 |
| `--wipe_cache` | 清除缓存分区 |
| `--prompt_and_wipe_data` | 显示损坏提示，提供重置选项 |
| `--sideload` | 进入 ADB 侧载模式 |
| `--sideload_auto_reboot` | 侧载后自动重启 |
| `--rescue` | 进入救援模式 |
| `--just_exit` | 不做任何操作，重启 |
| `--shutdown_after` | 关机而非重启 |
| `--show_text` | 显示文本模式 UI |

### 55.9.4 恢复模式下的 OTA 包安装（OTA Package Installation in Recovery）

对于非 A/B 设备，恢复模式安装 OTA 包：

```mermaid
sequenceDiagram
    participant REC as recovery
    participant PKG as OTA Package
    participant UPD as update-binary/script

    REC->>PKG: Verify ZIP signature
    REC->>PKG: Extract update-binary
    REC->>UPD: Fork and exec update-binary
    UPD->>UPD: Parse updater-script (edify)
    UPD->>UPD: Apply block-level patches
    UPD->>REC: Report progress via pipe
    UPD->>REC: Exit with status
    REC->>REC: Clear BCB
    REC->>REC: Reboot
```

`install.cpp` 中的 `InstallPackage` 函数负责处理：

1. 使用 `/system/etc/security/otacerts.zip` 进行签名验证。
2. 提取并执行 `META-INF/com/google/android/update-binary`。
3. 通过管道监控进度（命令协议：`progress`、`set_progress`、`ui_print`）。
4. 重试逻辑（I/O 错误最多重试 4 次）。

```cpp
// install.cpp
static constexpr int kRecoveryApiVersion = 3;
static constexpr int VERIFICATION_PROGRESS_TIME = 60;
static constexpr float VERIFICATION_PROGRESS_FRACTION = 0.25;

// recovery.cpp -- RETRY_LIMIT for automatic retry on transient errors
static constexpr int RETRY_LIMIT = 4;
```

### 55.9.5 ADB 侧载（ADB Sideload）

恢复模式支持通过 ADB 接收 OTA 包：

```bash
# On host
adb sideload ota_package.zip
```

当处于侧载模式时，恢复系统启动一个迷你 ADB 守护进程（`minadbd`），该进程通过 USB 接收包并将其传递给安装程序。

### 55.9.6 恢复 UI（Recovery UI）

恢复模式提供文本/图形界面用于用户交互：

```
Source: bootable/recovery/recovery_ui/
```

UI 支持：

- 通过音量键和电源键进行菜单导航。
- 用于安装和验证的进度条。
- 多种分辨率资源（`res-hdpi`、`res-xhdpi` 等）。
- 特定语言环境的文本叠加。

菜单项（来自 `Device::GetMenuItems()`）：

| 项目 | 操作 |
|------|--------|
| 立即重启系统 | `REBOOT` |
| 重启到引导加载程序 | `REBOOT_BOOTLOADER` |
| 进入 fastboot | `ENTER_FASTBOOT` |
| 通过 ADB 应用更新 | `APPLY_ADB_SIDELOAD` |
| 从 SD 卡应用更新 | `APPLY_SDCARD` |
| 清除数据/恢复出厂设置 | `WIPE_DATA` |
| 清除缓存分区 | `WIPE_CACHE` |
| 挂载 /system | `MOUNT_SYSTEM` |
| 查看恢复日志 | `VIEW_RECOVERY_LOGS` |
| 运行图形测试 | `RUN_GRAPHICS_TEST` |
| 关机 | `SHUTDOWN` |

### 55.9.7 恢复模式中的虚拟 A/B 感知（Virtual A/B Awareness in Recovery）

恢复模式能够感知虚拟 A/B 快照。在挂载系统分区时，它首先设置快照设备：

```cpp
// recovery.cpp
case Device::MOUNT_SYSTEM:
  // For Virtual A/B, set up the snapshot devices (if exist).
  if (!CreateSnapshotPartitions()) {
    ui->Print("Virtual A/B: snapshot partitions creation failed.\n");
    break;
  }
  if (ensure_path_mounted_at(
      android::fs_mgr::GetSystemRoot(), "/mnt/system") != -1) {
    ui->Print("Mounted /system.\n");
  }
  break;
```

恢复模式还可以取消正在进行的虚拟 A/B 更新（例如，当用户想要侧载不同的 OTA 时）：

```cpp
// In ask_to_cancel_ota()
std::vector<std::string> headers{
  "Overwrite in-progress update?",
  "An update may already be in progress. If you proceed, "
  "the existing OS may not longer boot, and completing "
  "an update via ADB will be required."
};
```
## 55.10 框架集成：UpdateEngine API

### 55.10.1 UpdateEngine Java API

```
Source: frameworks/base/core/java/android/os/UpdateEngine.java
```

`UpdateEngine` 是一个 `@SystemApi` 类，封装了与 `update_engine` 通信的 Binder 接口。在 Google 设备上，GmsCore（Google Play Services）是主要客户端。

```java
@SystemApi
public class UpdateEngine {
    private static final String UPDATE_ENGINE_SERVICE =
        "android.os.UpdateEngineService";

    // Usage flow:
    // 1. Create instance
    UpdateEngine engine = new UpdateEngine();

    // 2. Bind with callbacks
    engine.bind(new UpdateEngineCallback() {
        @Override
        public void onStatusUpdate(int status, float percent) {
            // Update UI
        }
        @Override
        public void onPayloadApplicationComplete(int errorCode) {
            // Handle completion
        }
    });

    // 3. Apply payload
    engine.applyPayload(url, offset, size, headerKeyValuePairs);
}
```

### 55.10.2 错误码

```
Source: frameworks/base/core/java/android/os/UpdateEngine.java
```

`ErrorCodeConstants` 类公开了来自 `update_engine` 的错误码：

| 常量 | 值 | 含义 |
|------|---|------|
| `SUCCESS` | 0 | 更新成功应用 |
| `ERROR` | 1 | 一般错误 |
| `FILESYSTEM_COPIER_ERROR` | 4 | 文件系统复制失败 |
| `POST_INSTALL_RUNNER_ERROR` | 5 | 安装后脚本失败 |
| `PAYLOAD_MISMATCHED_TYPE_ERROR` | 6 | 载荷类型不兼容 |
| `INSTALL_DEVICE_OPEN_ERROR` | 7 | 无法打开目标设备 |
| `KERNEL_DEVICE_OPEN_ERROR` | 8 | 无法打开内核设备 |
| `DOWNLOAD_TRANSFER_ERROR` | 9 | 网络下载失败 |
| `PAYLOAD_HASH_MISMATCH_ERROR` | 10 | 载荷哈希不匹配 |
| `PAYLOAD_SIZE_MISMATCH_ERROR` | 11 | 载荷大小不匹配 |
| `DOWNLOAD_PAYLOAD_VERIFICATION_ERROR` | 12 | 签名验证失败 |
| `PAYLOAD_TIMESTAMP_ERROR` | 51 | 防回滚时间戳违规 |
| `UPDATED_BUT_NOT_ACTIVE` | 52 | 已应用但未切换槽位 |

### 55.10.3 更新状态码

```java
public static final class UpdateStatusConstants {
    public static final int IDLE = 0;
    public static final int CHECKING_FOR_UPDATE = 1;
    public static final int UPDATE_AVAILABLE = 2;
    public static final int DOWNLOADING = 3;
    public static final int VERIFYING = 4;
    public static final int FINALIZING = 5;
    public static final int UPDATED_NEED_REBOOT = 6;
    public static final int REPORTING_ERROR_EVENT = 7;
    public static final int ATTEMPTING_ROLLBACK = 8;
    public static final int DISABLED = 9;
}
```

Java 的 `UpdateStatusConstants` 类只定义到 `DISABLED = 9`。原生（native）的 `UpdateStatus` 枚举（`system/update_engine/client_library/include/update_engine/update_status.h`）包含两个额外状态，而这些状态未在 Java 常量中体现：`NEED_PERMISSION_TO_UPDATE = 10` 和 `CLEANUP_PREVIOUS_UPDATE = 11`（即 Virtual A/B 更新中重启后的快照合并阶段）。

### 55.10.4 UpdateEngineStable

对于需要在多个 Android 版本间工作的 OEM 更新程序，AOSP 提供了 `UpdateEngineStable`：

```
Source: frameworks/base/core/java/android/os/UpdateEngineStable.java
```

它绑定到一个“稳定”的 AIDL 接口，而非有版本号的接口，从而为核心操作 `applyPayload` / `bind` / `cancel` 提供向前和向后兼容性。

### 55.10.5 更新程序示例应用

AOSP 包含一个示例 OTA 客户端应用：

```
Source: bootable/recovery/updater_sample/
```

这演示了使用 `UpdateEngine` API 的完整流程：

- 解析 OTA 服务器响应。
- 使用正确的标头调用 `applyPayload`。
- 显示下载和验证进度。
- 处理完成并请求重启。

### 55.10.6 端到端更新流程

```mermaid
sequenceDiagram
    participant Server as OTA Server
    participant App as OTA Client App (GmsCore)
    participant FW as UpdateEngine (Java API)
    participant UE as update_engine (Native daemon)
    participant BC as Boot Control HAL
    participant SM as SnapshotManager
    participant BL as Bootloader
    participant UV as update_verifier
    participant SU as snapuserd

    Note over Server,App: Phase 1: Check for update
    App->>Server: Check for available OTA
    Server-->>App: OTA metadata (URL, size, hash, etc.)

    Note over App,UE: Phase 2: Apply update
    App->>FW: new UpdateEngine().bind(callback)
    App->>FW: applyPayload(url, offset, size, headers)
    FW->>UE: Binder: applyPayload()

    UE->>BC: GetCurrentSlot() -> slot A
    UE->>SM: BeginUpdate() [Virtual A/B]
    UE->>SM: CreateUpdateSnapshots() [Virtual A/B]

    UE->>UE: Build action pipeline
    UE->>UE: DownloadAction: stream payload
    UE->>UE: DeltaPerformer: apply operations

    UE-->>FW: onStatusUpdate(DOWNLOADING, 0.5)
    FW-->>App: callback.onStatusUpdate()

    UE->>UE: FilesystemVerifierAction: verify hashes
    UE->>UE: PostinstallRunnerAction: run scripts

    UE->>BC: SetActiveBootSlot(B)
    UE->>SM: FinishedSnapshotWrites() [Virtual A/B]

    UE-->>FW: onPayloadApplicationComplete(SUCCESS)
    FW-->>App: callback.onPayloadApplicationComplete(0)
    App->>App: Notify user, schedule reboot

    Note over BL,UV: Phase 3: Reboot and verify
    BL->>BL: Boot slot B
    SU->>SU: Map snapshots [Virtual A/B]
    UV->>UV: Verify care_map blocks
    UV->>BC: MarkBootSuccessful()

    Note over UE,SU: Phase 4: Post-update merge
    UE->>UE: CleanupPreviousUpdateAction
    UE->>SM: InitiateMerge() [Virtual A/B]
    SU->>SU: Merge COW into base [Virtual A/B]
    SM-->>UE: Merge complete
```

---
## 55.11 安装后处理（Postinstall）

### 55.11.1 何为安装后处理？

当所有分区数据写入并验证完毕后，`update_engine` 会从新写入的目标分区运行 *postinstall* 脚本。其主要用途包括：

- 对新构建的系统应用进行 DEX 优化（dex2oat）。
- 文件系统重新标记（relabeling）。
- 自定义 OEM 设置步骤。

### 55.11.2 安装后处理配置

安装后处理的配置嵌入在 OTA 包清单中：

```protobuf
message PartitionUpdate {
  bool run_postinstall = 13;
  string postinstall_path = 14;      // e.g., "bin/postinstall"
  string filesystem_type = 15;       // e.g., "ext4"
  bool postinstall_optional = 16;    // OK to skip if it fails
}
```

### 55.11.3 PostinstallRunnerAction

```mermaid
flowchart TD
    A[PostinstallRunnerAction starts] --> B[For each partition with run_postinstall]
    B --> C[Mount target partition read-only]
    C --> D[Fork and exec postinstall_path]
    D --> E{Exit code 0?}
    E -->|Yes| F[Unmount, next partition]
    E -->|No| G{postinstall_optional?}
    G -->|Yes| H[Log warning, continue]
    G -->|No| I[Fail the update]
    F --> B
    B --> J[All done]
```

安装后处理脚本在受限环境中运行：

- 目标分区挂载在临时路径上。
- 脚本继承 `update_engine` 的 UID/GID。
- SELinux 上下文为 `update_engine`。
- 进度通过进度管道（progress pipe）进行回传。

### 55.11.4 单独触发安装后处理

Binder 接口允许在无需完整 OTA 的情况下，针对特定分区触发安装后处理：

```cpp
// binder_service_android.h
android::binder::Status triggerPostinstall(
    const android::String16& partition) override;
```

这对于需要安装后处理流程的单个 APEX 更新等场景非常有用。

---
## 55.12 防回滚保护（Anti-Rollback Protection）

### 55.12.1 基于时间戳的保护（Timestamp-Based Protection）

OTA 负载清单中包含一个 `max_timestamp` 字段。`DeltaPerformer` 会将其与设备当前的构建时间戳进行比对：

```cpp
ErrorCode DeltaPerformer::CheckTimestampError() const {
  // If the new build's timestamp is older than current,
  // return kPayloadTimestampError unless explicitly allowed.
}
```

这样可以防止降级到更旧的、可能存在漏洞的构建版本。

### 55.12.2 安全补丁级别（SPL）检查

在 OTA 安装过程中会验证 SPL：

```
Source: bootable/recovery/install/include/install/spl_check.h
```

如果目标构建版本的 SPL 比源版本更旧，OTA 将被拒绝，除非在生成时使用了 `--spl_downgrade` 标志。

### 55.12.3 验证启动集成（Verified Boot Integration）

对于 A/B 和虚拟 A/B（Virtual A/B）设备：

- 每个槽位（slot）都有自己的 `vbmeta` 分区，其中包含 Android 验证启动（Android Verified Boot）元数据。
- 引导加载程序在启动某个槽位之前会验证信任链（chain of trust）。
- `dm-verity` 在运行时保护分区完整性。
- `update_verifier` 在首次启动时会触发对关注块（cared blocks）的完整 `dm-verity` 扫描。

```mermaid
flowchart TD
    A[Bootloader] --> B[Verify vbmeta_b signature]
    B --> C[Verify boot_b hash in vbmeta]
    C --> D[Boot kernel from boot_b]
    D --> E["init sets up dm-verity<br/>for system_b, vendor_b, etc."]
    E --> F["update_verifier reads<br/>care_map blocks"]
    F --> G{"All reads succeed<br/>via dm-verity?"}
    G -->|Yes| H[MarkBootSuccessful]
    G -->|No| I[Reboot, eventually rollback]
```

---
## 55.13 指标与日志

### 55.13.1 更新指标

`update_engine` 会收集关于每次更新尝试的详细指标：

```
Source: system/update_engine/aosp/update_attempter_android.h
```

跟踪的指标包括：

- `kPrefsPayloadAttemptNumber` —— 当前负载（payload）的尝试次数。
- `kPrefsNumReboots` —— 更新期间的重新启动次数。
- `kPrefsCurrentBytesDownloaded` —— 当前下载进度。
- `kPrefsTotalBytesDownloaded` —— 所有尝试的总下载量。
- `kPrefsUpdateTimestampStart` —— 更新开始的时间。
- `kPrefsUpdateBootTimestampStart` —— 上方指标的开机时间版本。

这些指标在成功完成或失败后通过 `MetricsReporterInterface` 进行报告。

### 55.13.2 合并统计信息

对于虚拟 A/B（Virtual A/B），合并性能记录在 `SnapshotMergeReport` protobuf 中。合并完成后，`CleanupPreviousUpdateAction::ReportMergeStats` 调用 `SnapshotManager::ReadMergeReport()`，并通过 `SNAPSHOT_MERGE_REPORTED` 将值转发给 statsd：

```
Source: system/update_engine/aosp/cleanup_previous_update_action.cc (ReportMergeStats)
        system/fs/fs_mgr/libsnapshot/android/snapshot/snapshot.proto (SnapshotMergeReport)
```

报告字段包括：

- `merge_total_time_ms` —— 合并总持续时间。
- `resume_count` —— 合并被中断并恢复的次数。
- `cow_file_size`、`total_cow_size_bytes`、`estimated_cow_size_bytes` —— COW 存储使用量（实际值 vs. 估算值）。
- `merge_failure_code` —— 如果合并未完成，则记录失败类别。
- `compression_enabled`、`xor_compression_used`、`iouring_used` —— 哪些 COW 功能处于活动状态。
- `ublk_used` —— 新增于 Android 17，表示快照是否通过 UBLK 后端而非 `dm-user` 提供。

在 Android 17 中，之前 update_engine 用于实例化的较旧 `ISnapshotMergeStats` / `snapshot_stats.h` 累加器已被移除；现在改为从持久化合并报告中回读统计信息。

### 55.13.3 日志位置

| 日志 | 位置 | 时机 |
|-----|------|------|
| update_engine 守护进程 | `logcat -b all | grep update_engine` | 更新期间 |
| update_engine 日志文件 | `/data/misc/update_engine_log/` | 持久化 |
| Recovery 日志 | `/cache/recovery/last_log` | 恢复模式之后 |
| Recovery 中的内核消息 | `/cache/recovery/last_kmsg` | 恢复模式之后 |
| 更新验证器 | `logcat -b all | grep update_verifier` | OTA 后首次启动 |
| snapuserd | `logcat -b all | grep snapuserd` | 合并期间 |

---
## 55.14 排查 OTA 更新失败问题

### 55.14.1 常见失败模式

| 症状 | 可能原因 | 诊断方法 |
|------|---------|----------|
| `DOWNLOAD_TRANSFER_ERROR` | 网络问题 | 检查连接，重试 |
| `PAYLOAD_HASH_MISMATCH_ERROR` | 下载内容损坏 | 重新下载负载（payload） |
| `PAYLOAD_TIMESTAMP_ERROR` | 违反防回滚机制 | 目标版本早于当前版本 |
| `FILESYSTEM_COPIER_ERROR` | 目标设备 I/O 错误 | 检查存储健康状况 |
| `POST_INSTALL_RUNNER_ERROR` | 安装后脚本执行失败 | 检查安装后日志 |
| 合并卡住 | I/O 竞争 | 检查 `snapuserd` 日志及存储负载 |
| OTA 后启动循环 | 新版本存在致命错误 | 启动加载器将在重试次数用尽后自动回滚 |
| 空间不足（VABC） | 没有足够的空间用于 COW | 释放 /data 空间，检查超级分区（super）剩余空间 |

### 55.14.2 调试 update_engine

```bash
# Enable verbose logging
adb shell setprop persist.update_engine.log_level DEBUG

# Force a log dump
adb shell kill -SIGUSR1 $(adb shell pidof update_engine)

# Examine persistent preferences
adb shell ls /data/misc/update_engine/prefs/
```

### 55.14.3 调试 snapuserd

```bash
# Check if snapuserd is running
adb shell ps -A | grep snapuserd

# Check dm-user devices
adb shell ls -la /dev/dm-*
adb shell cat /sys/block/dm-*/dm/name

# Check snapshot status in metadata
adb shell snapshotctl dump
```

### 55.14.4 从失败的虚拟 A/B 更新中恢复

如果更新在重启前失败：
```bash
# Cancel the update
adb shell update_engine_client --cancel

# Or reset state
adb shell update_engine_client --reset_status
```

如果设备在更新后进入启动循环：

1. 启动加载器将在重试次数用尽后自动回滚。
2. 如果卡住，进入恢复模式并使用「清除数据」或侧载一个已知良好的 OTA 更新包。
## 55.15 内部机制深入探索：完整的数据路径

为了加深理解，我们追踪一个单独的 REPLACE（替换）操作在完整堆栈中的流程，从网络字节到磁盘块。

### 55.15.1 单个 REPLACE（替换）操作

考虑一个差分（delta）OTA，其中 `system` 分区的一个 4 KB 数据块被完全替换为新内容。

```mermaid
flowchart TD
    subgraph "1. Generation - build server"
        GEN["delta_generator compares<br/>source and target images"]
        GEN --> OP["Creates InstallOperation:<br/>type=REPLACE<br/>dst_extents=block 42<br/>data_offset=X, data_length=4096"]
        OP --> BLOB["Writes 4096 bytes to<br/>payload data blob section"]
    end

    subgraph "2. Download - device"
        HTTP[HTTP response bytes] --> FETCH[LibcurlHttpFetcher]
        FETCH --> DA["DownloadAction::ReceivedBytes"]
        DA --> WRITE["DeltaPerformer::Write"]
    end

    subgraph "3. Parse - device"
        WRITE --> BUF["Accumulate in buffer_"]
        BUF --> CHECK{"Enough data for<br/>current operation?"}
        CHECK -->|Yes| EXEC[PerformReplaceOperation]
    end

    subgraph "4. Execute - device"
        EXEC --> PW{"Virtual A/B?"}
        PW -->|No| DIRECT["PartitionWriter:<br/>pwrite to /dev/block/...system_b"]
        PW -->|Yes| VABC["VABCPartitionWriter:<br/>COW_REPLACE via ICowWriter"]
        VABC --> COW_FILE["COW operation written to<br/>COW device on /data"]
    end

    subgraph "5. After Reboot - Virtual A/B"
        COW_FILE --> SNAPUSERD2[snapuserd ReadWorker]
        SNAPUSERD2 --> DM_USER2["dm-user presents<br/>merged block 42"]
        DM_USER2 --> VERITY["dm-verity verifies"]
        VERITY --> FS["Filesystem reads<br/>updated block"]
    end

    subgraph "6. After Merge - Virtual A/B"
        MERGE["MergeWorker reads COW<br/>writes to base system_b"] --> DONE["Block 42 permanently<br/>in system_b"]
    end
```

### 55.15.2 SOURCE_COPY（源复制）操作的数据流

一个 `SOURCE_COPY`（源复制）操作则更加简单——不需要数据块（data blob）：

```mermaid
flowchart LR
    subgraph "A/B"
        SRC[Read blocks from source slot] --> DST[Write to target slot]
    end

    subgraph "Virtual A/B"
        OP[SOURCE_COPY operation] --> COW_COPY["Write COW_COPY operation<br/>referencing source blocks"]
        COW_COPY --> SNAP["snapuserd serves reads<br/>from source partition directly"]
    end
```

对于虚拟 A/B（Virtual A/B），`SOURCE_COPY` 变为 `COW_COPY`——这是最高效的操作，因为它完全不存储数据。在读取期间，`snapuserd` 从源分区获取数据块。

### 55.15.3 XOR（异或）操作的数据流

当启用 XOR（异或）时，小改动会生成更小的 COW（写时复制）条目：

```mermaid
flowchart LR
    OLD["Old block<br/>from source"] --> XOR_OP[XOR with new block]
    NEW["New block<br/>from payload diff"] --> XOR_OP
    XOR_OP --> DELTA["XOR delta<br/>mostly zeros"]
    DELTA --> COMPRESS["Compress with<br/>lz4/zstd"]
    COMPRESS --> STORE["Store as COW_XOR<br/>in COW device"]
    STORE --> READ["On read: decompress XOR delta,<br/>read source block,<br/>XOR to produce result"]
```

---
## 55.16 高级主题（Advanced Topics）

### 55.16.1 部分更新（Partial Updates）

自次要版本 7 起，payload 格式支持部分更新——仅更新部分分区。通过 `--partial` 标志控制：

```bash
ota_from_target_files.py --partial "boot vendor" \
    -i source.zip target.zip partial_ota.zip
```

部分更新适用于以下场景：

- 不涉及系统的安全关键内核更新。
- 独立于系统的供应商分区更新。
- 针对特定组件的更快 OTA 周期。

`InstallPlan` 中的 `untouched_dynamic_partitions` 字段跟踪哪些分区保持不变。

### 55.16.2 多负载更新（Multi-Payload Updates）

`update_engine` 支持通过 `InstallPlan` 中的 `payloads` 向量依次应用多个负载：

```cpp
struct InstallPlan {
  std::vector<Payload> payloads;
  // First payload might update system/vendor
  // Second payload might update a secondary slot image
};
```

与 `--include_secondary` 结合使用，可在分阶段过程中同时更新主副槽位镜像。

### 55.16.3 通过 OTA 进行 APEX 更新（APEX Updates via OTA）

现代 Android 将部分系统组件以 APEX 包的形式分发。OTA 系统集成了对 APEX 的处理：

```
Source: system/update_engine/aosp/apex_handler_android.h
```

在后安装（postinstall）期间，新版本中的 APEX 包可能需要激活或解压缩。`ApexHandlerInterface` 管理此集成。

### 55.16.4 动态分区大小调整（Dynamic Partition Resizing）

虚拟 A/B（Virtual A/B）支持在更新期间调整动态分区大小。如果目标版本具有更大的 `system` 分区，则 OTA 过程：

1. 从清单的 `dynamic_partition_metadata` 中读取目标分区布局。
2. 更新超级分区中的逻辑分区元数据。
3. 创建适应新分区布局大小的 COW 快照。

```cpp
// dynamic_partition_control_android.h
bool PreparePartitionsForUpdate(uint32_t source_slot,
                                uint32_t target_slot,
                                const DeltaArchiveManifest& manifest,
                                bool update,
                                uint64_t* required_size,
                                ErrorCode* error);
```

### 55.16.5 非 A/B OTA 内部机制（Non-A/B OTA Internals）

为完整起见，非 A/B 路径使用完全不同的代码路径：

```
Source: build/make/tools/releasetools/non_ab_ota.py
```

非 A/B OTA 在 `updater-script` 中使用 `edify` 脚本语言：

```edify
# Example updater-script fragment
assert(getprop("ro.product.device") == "walleye");
show_progress(0.750000, 0);
block_image_update("/dev/block/.../system",
    package_extract_file("system.transfer.list"),
    "system.new.dat.br",
    "system.patch.dat");
```

`update-binary`（在新版本上通常为 `update_engine_sideload`）解释这些脚本以应用块级补丁。

### 55.16.6 两步更新（Two-Step Updates）

`--two_step` 标志生成的 OTA 先更新恢复（recovery）分区，然后使用新的恢复分区更新系统的其余部分。这确保了更新脚本所需的任何新功能可用：

```mermaid
flowchart TD
    A[Phase 1: Update recovery partition] --> B[Reboot into new recovery]
    B --> C[Phase 2: Update system, vendor, etc.]
    C --> D[Reboot into updated system]
```

### 55.16.7 砖块 OTA（Brick OTAs）

一种专用的 OTA 类型，用于故意使设备无法启动（例如，用于运营商退货或车队管理）：

```
Source: build/make/tools/releasetools/create_brick_ota.py
```

这些受到严格控制，需要特定的签名密钥。

---
## 55.17 安全注意事项（Security Considerations）

### 55.17.1 负载签名（Payload Signing）

所有生产环境下的 OTA 负载（payload）都必须使用设备的 OTA 密钥（OTA key）进行签名。签名链如下：

1. 构建系统使用发布密钥（release key）对负载签名。
2. 设备在 `otacerts.zip` 中携带匹配的证书。
3. `update_engine`（或恢复模式）在应用前验证签名。

对于开发环境，使用 `build/make/target/product/security/` 中的测试密钥。

### 55.17.2 元数据签名（Metadata Signature）

元数据（头部 + 清单）与完整负载分开签名。这使得 `update_engine` 可以在处理任何操作之前验证清单，从而防止利用清单处理程序解析漏洞的攻击。

### 55.17.3 传输安全（Transport Security）

`update_engine` 使用 HTTPS（通过 libcurl）下载负载，提供传输层加密和服务器身份验证。负载签名提供了独立于传输安全的端到端完整性。

### 55.17.4 SELinux 上下文（SELinux Context）

`update_engine` 在 `update_engine` SELinux 域中运行，该域具有：

- 对源分区的读取权限。
- 对目标分区（非活跃槽位）的写入权限。
- 对启动控制 HAL（Boot Control HAL）的访问权限。
- 对 `/data/misc/update_engine/` 中持久化数据的访问权限。
- 无权访问用户数据、应用数据或大多数系统服务。

### 55.17.5 校验与 COW 的交互（Verity and COW Interaction）

对于虚拟 A/B（Virtual A/B），dm-verity 必须与快照层（snapshot layer）协同工作：

```
dm-user (snapuserd) --> dm-verity --> mounted filesystem
```

校验哈希树（verity hash tree）和 FEC（前向纠错，Forward Error Correction）数据是目标分区镜像的一部分，并包含在 COW 中。`snapuserd` 在提供内容块的同时也提供这些元数据块，从而使 dm-verity 能够透明地验证合并后的视图。

---
## 55.18 update_engine 服务配置

### 55.18.1 Init 服务定义

在 Android 上，`update_engine` 由 init 作为持久服务启动。Upstart 风格的配置文件中可见 Chrome OS 的印记：

```
Source: system/update_engine/init/update-engine.conf
```

```conf
description     "System software update service"
start on starting system-services
stop on stopping system-services
respawn
respawn limit 10 20  # Max 10 restarts in 20 seconds

# Runs at low/idle IO priority to avoid impacting system responsiveness
exec ionice -c3 update_engine
```

在 Android 上，这被转换为 init `.rc` 服务定义，位于 `system/update_engine/update_engine.rc`：

```
service update_engine /system/bin/update_engine --logtostderr --logtofile --foreground
    class late_start
    user root
    group root system wakelock inet cache media_rw
    task_profiles OtaProfiles
    disabled

on property:ro.boot.slot_suffix=*
    enable update_engine
```

关键服务特性：

- 以 **root** 身份运行（需要直接访问块设备）。
- 属于 `system`、`wakelock`、`inet`、`cache`、`media_rw` 组。
- 启动时为 **disabled**，仅当 `ro.boot.slot_suffix` 设置后才启用，因此在非 A/B 设备上从不运行。
- 日志同时输出到 stderr 和文件（`--logtostderr --logtofile`）。
- 应用 `OtaProfiles` 任务配置文件，确保其 CPU 和 I/O 占用在更新期间不影响前台界面。

### 55.18.2 持久化偏好设置

`update_engine` 将其状态存储在持久化偏好设置目录中：

```
/data/misc/update_engine/prefs/
```

关键偏好设置文件：

| 偏好设置 | 目的 |
|-----------|---------|
| `update-state-initialized` | 状态是否已初始化 |
| `update-state-next-operation` | 恢复点（操作索引） |
| `update-state-next-data-offset` | 恢复点（数据偏移） |
| `update-state-next-data-length` | 预期数据长度 |
| `update-state-payload-index` | 多负载中的当前负载 |
| `update-state-manifest-metadata-size` | 缓存的清单大小 |
| `update-state-manifest-signature-size` | 缓存的签名大小 |
| `update-completed-on-boot-id` | 更新完成时的启动 ID |
| `previous-version` | 更新前的构建指纹 |
| `boot-id` | 当前启动 ID，用于跟踪重启 |
| `payload-attempt-number` | 当前负载的尝试次数 |
| `total-bytes-downloaded` | 累计下载进度 |
| `dynamic-partition-metadata-updated` | 元数据是否已更新 |

### 55.18.3 CPU 节流

为了防止更新导致设备过热或过快耗尽电池，`update_engine` 采用了 CPU 节流：

```
Source: system/update_engine/common/cpu_limiter.h
        system/update_engine/common/cpu_limiter.cc
```

`CPULimiter` 类监控系统负载，并在 CPU 使用较高时对更新进程进行节流。这在应用差异操作（bsdiff、puffdiff、zucchini）的计算密集型阶段尤为重要。

---
## 55.19 错误码参考

### 55.19.1 完整的原生错误码

完整的错误码枚举位于：

```
Source: system/update_engine/common/error_code.h
```

```cpp
enum class ErrorCode : int {
  kSuccess = 0,
  kError = 1,
  kOmahaRequestError = 2,
  kOmahaResponseHandlerError = 3,
  kFilesystemCopierError = 4,
  kPostinstallRunnerError = 5,
  kPayloadMismatchedType = 6,
  kInstallDeviceOpenError = 7,
  kKernelDeviceOpenError = 8,
  kDownloadTransferError = 9,
  kPayloadHashMismatchError = 10,
  kPayloadSizeMismatchError = 11,
  kDownloadPayloadVerificationError = 12,
  kDownloadNewPartitionInfoError = 13,
  kDownloadWriteError = 14,
  kNewRootfsVerificationError = 15,
  kNewKernelVerificationError = 16,
  kSignedDeltaPayloadExpectedError = 17,
  kDownloadPayloadPubKeyVerificationError = 18,
  kDownloadStateInitializationError = 20,
  kDownloadInvalidMetadataMagicString = 21,
  kDownloadSignatureMissingInManifest = 22,
  kDownloadManifestParseError = 23,
  kDownloadMetadataSignatureError = 24,
  kDownloadMetadataSignatureVerificationError = 25,
  kDownloadMetadataSignatureMismatch = 26,
  kDownloadOperationHashVerificationError = 27,
  kDownloadOperationExecutionError = 28,
  kDownloadOperationHashMismatch = 29,
  kDownloadInvalidMetadataSize = 32,
  kDownloadInvalidMetadataSignature = 33,
  kUnsupportedMajorPayloadVersion = 44,
  kUnsupportedMinorPayloadVersion = 45,
  kFilesystemVerifierError = 47,
  kUserCanceled = 48,
  kPayloadTimestampError = 51,
  kUpdatedButNotActive = 52,
  kNoUpdate = 53,
  kRollbackNotPossible = 54,
  kVerityCalculationError = 56,
  kNotEnoughSpace = 60,
  kDeviceCorrupted = 61,
  kPostInstallMountError = 63,
  kUpdateProcessing = 65,
  kUpdateAlreadyInstalled = 66,
};
```

### 55.19.2 错误码分类

这些错误码可按失败阶段分组：

| 阶段 | 错误码 | 描述 |
|------|--------|------|
| 下载 | 9, 14, 57, 58 | 网络、写入、curl 错误 |
| 元数据 | 21-26, 32-33, 44-45 | 头/清单验证 |
| 操作 | 27-29 | 每次操作的哈希不匹配 |
| 校验 | 10-12, 15-16, 47 | 负载/分区哈希失败 |
| 设备 | 7, 8, 60, 61 | 存储/设备访问错误 |
| 策略 | 48, 51, 52, 65, 66 | 用户取消、时间戳、状态 |
| 安装后 | 5, 63 | 脚本失败、挂载错误 |

---
## 55.20 DownloadAction 详解

### 55.20.1 DownloadAction 初始化

`DownloadAction` 是流水线中最复杂的动作。它协调了 `HttpFetcher`、`DeltaPerformer` 以及恢复（resume）逻辑。

```
Source: system/update_engine/download_action.cc
```

```cpp
void DownloadAction::PerformAction() {
  http_fetcher_->set_delegate(this);

  install_plan_ = GetInputObject();  // From InstallPlanAction
  install_plan_.Dump();              // Log the plan

  // Calculate total bytes across all payloads
  bytes_total_ = 0;
  for (const auto& payload : install_plan_.payloads)
    bytes_total_ += payload.size;

  // Handle resume: skip already-applied payloads
  if (install_plan_.is_resume) {
    int64_t payload_index = 0;
    if (prefs_->GetInt64(kPrefsUpdateStatePayloadIndex, &payload_index)) {
      resume_payload_index_ = payload_index;
      for (int i = 0; i < payload_index; i++)
        install_plan_.payloads[i].already_applied = true;
    }
  }

  // Mark target slot as unbootable during write
  LOG(INFO) << "Marking new slot as unbootable";
  boot_control_->MarkSlotUnbootable(install_plan_.target_slot);

  StartDownloading();
}
```

关键设计决策：

- 目标槽位在写入开始之前被标记为 **不可启动**，确保引导加载程序不会尝试启动部分写入的镜像。
- `MultiRangeHttpFetcher` 封装了原始的 `HttpFetcher`，以支持用于恢复的 Range 请求。

### 55.20.2 进度报告

进度更新会被节流，以避免淹没 Binder 回调：

```cpp
// update_attempter_android.cc
const double kBroadcastThresholdProgress = 0.01;  // 1%
const int kBroadcastThresholdSeconds = 10;
```

`UpdateAttempterAndroid::BytesReceived` 回调通过下载进度和操作进度的加权组合来计算整体进度：

```cpp
// DeltaPerformer weights (from delta_performer.h)
static const unsigned kProgressDownloadWeight;     // Download contribution
static const unsigned kProgressOperationsWeight;   // Apply contribution
// These add up to 100
```

### 55.20.3 MultiRangeHttpFetcher

对于多负载更新，`MultiRangeHttpFetcher` 处理：

- 多个负载的顺序下载。
- 每个负载的字节范围请求（允许在负载边界处恢复）。
- 将接收到的字节委托给相应的 `DeltaPerformer`。

---
## 55.21 文件系统验证

### 55.21.1 FilesystemVerifierAction

在所有操作完成后，`FilesystemVerifierAction` 会回读目标分区并计算其哈希值：

```mermaid
flowchart TD
    A[FilesystemVerifierAction starts] --> B[For each partition in InstallPlan]
    B --> C[Open target partition device]
    C --> D[Read all blocks sequentially]
    D --> E[Compute SHA-256 hash]
    E --> F{Hash matches InstallPlan?}
    F -->|Yes| G[Next partition]
    F -->|No| H[Fail with kFilesystemVerifierError]
    G --> B
    B --> I[All partitions verified]
```

此步骤至关重要，因为它能捕获以下问题：

- 存储介质上的数据腐化（Bit-rot）。
- DeltaPerformer 中的缺陷。
- 因断电（在检查点之前）导致的未完整写入。

### 55.21.2 哈希树（Verity Hash Tree）生成

对于启用 dm-verity 的分区，执行程序还会在更新过程中生成验证哈希树和 FEC（前向纠错）数据：

```protobuf
message PartitionUpdate {
  uint64 hash_tree_data_offset = 19;
  uint64 hash_tree_data_size = 20;
  uint64 hash_tree_offset = 21;
  uint64 hash_tree_size = 22;
  string hash_tree_algorithm = 23;   // "sha256"
  bytes hash_tree_salt = 24;

  uint64 fec_data_offset = 25;
  uint64 fec_data_size = 26;
  uint64 fec_offset = 27;
  uint64 fec_size = 28;
  uint32 fec_roots = 29;             // Typically 2
}
```

当 `InstallPlan` 中的 `write_verity` 为 true 时，执行程序会在设备端写入分区数据后计算哈希树和 FEC 码，而不是将其包含在负载中。这可以显著减小负载大小。
## 55.22 安装计划数据结构

`InstallPlan` 是贯穿操作管道（action pipeline）的核心数据结构，包含应用更新所需的所有信息。

```
Source: system/update_engine/payload_consumer/install_plan.h
```

### 55.22.1 顶级字段

```cpp
struct InstallPlan {
  bool is_resume{false};              // Resuming a previous attempt
  bool vabc_none{false};              // Disable VABC
  bool disable_vabc{false};           // Another VABC disable path
  std::string download_url;           // URL for download

  std::vector<Payload> payloads;      // One or more payloads
  Slot source_slot{kInvalidSlot};     // Running slot
  Slot target_slot{kInvalidSlot};     // Destination slot
  std::vector<Partition> partitions;  // Per-partition info

  bool hash_checks_mandatory{false};  // Require hash verification
  bool powerwash_required{false};     // Wipe data after reboot
  bool spl_downgrade{false};          // SPL downgrade OTA
  bool switch_slot_on_reboot{true};   // Switch active slot
  bool run_post_install{true};        // Run postinstall scripts
  bool write_verity{true};            // Generate verity data

  std::vector<std::string> untouched_dynamic_partitions;
  bool batched_writes = false;        // Batch COW writes
  std::optional<bool> enable_threading; // Multi-threaded compression
};
```

### 55.22.2 每个分区的信息

每个分区条目包含源和目标元数据：

```cpp
struct Partition {
  std::string name;              // e.g., "system"

  std::string source_path;       // e.g., "/dev/block/by-name/system_a"
  uint64_t source_size{0};
  brillo::Blob source_hash;      // SHA-256 of source

  std::string target_path;       // e.g., "/dev/block/by-name/system_b"
  std::string readonly_target_path; // For mounting post-install
  uint64_t target_size{0};
  brillo::Blob target_hash;      // Expected SHA-256 of target

  uint32_t block_size{0};        // Usually 4096

  bool run_postinstall{false};
  std::string postinstall_path;  // Script path within partition
  std::string filesystem_type;   // "ext4", "erofs"
  bool postinstall_optional{false};

  // Verity configuration
  uint64_t hash_tree_data_offset{0};
  uint64_t hash_tree_data_size{0};
  uint64_t hash_tree_offset{0};
  uint64_t hash_tree_size{0};
  std::string hash_tree_algorithm;
  brillo::Blob hash_tree_salt;

  uint64_t fec_data_offset{0};
  uint64_t fec_data_size{0};
  uint64_t fec_offset{0};
  uint64_t fec_size{0};
  uint32_t fec_roots{0};
};
```

### 55.22.3 有效负载元数据

计划中的每个有效负载（payload）包含 URL、大小和哈希信息：

```cpp
struct Payload {
  std::vector<std::string> payload_urls;
  uint64_t size = 0;
  uint64_t metadata_size = 0;
  std::string metadata_signature;  // Base64
  brillo::Blob hash;               // SHA-256
  InstallPayloadType type{kUnknown}; // kFull or kDelta
  std::string fp;                  // Fingerprint
  std::string app_id;              // Application ID
  bool already_applied = false;    // For resume
};
```

---
## 55.23 分区写入器工厂

工厂函数根据设备能力选择适当的写入器实现：

```
Source: system/update_engine/payload_consumer/partition_writer.h
```

```cpp
namespace partition_writer {
std::unique_ptr<PartitionWriterInterface> CreatePartitionWriter(
    const PartitionUpdate& partition_update,
    const InstallPlan::Partition& install_part,
    DynamicPartitionControlInterface* dynamic_control,
    size_t block_size,
    bool is_interactive,
    bool is_dynamic_partition);
}
```

选择逻辑：

```mermaid
flowchart TD
    A[CreatePartitionWriter] --> B{"Virtual A/B<br/>Compression enabled?"}
    B -->|Yes| C{Is dynamic partition?}
    C -->|Yes| D["VABCPartitionWriter<br/>Writes through COW"]
    C -->|No| E["PartitionWriter<br/>Direct block writes"]
    B -->|No| E
```

`VABCPartitionWriter` 使用 `ICowWriter`（来自 libsnapshot）来写入 COW 操作。常规的 `PartitionWriter` 通过 `pwrite()` 直接打开目标块设备。

### 55.23.1 PartitionWriter I/O 路径

对于标准 A/B（非 VABC）：

```
DeltaPerformer -> PartitionWriter -> ExtentWriter -> FileDescriptor -> pwrite()
                                                                    -> /dev/block/by-name/system_b
```

### 55.23.2 VABCPartitionWriter I/O 路径

对于带压缩的虚拟 A/B：

```
DeltaPerformer -> VABCPartitionWriter -> ICowWriter -> CowWriterV3
                                                    -> COW file on /data
```

`ICowWriter` 将操作序列化到 COW 二进制格式。COW 文件稍后在启动期间由 `snapuserd` 读取。

### 55.23.3 XOR 映射处理

当启用 XOR 压缩时，`VABCPartitionWriter` 维护一个 `ExtentMap`，用于跟踪哪些目标块具有 XOR 合并操作：

```cpp
ExtentMap<const CowMergeOperation*, ExtentLess> xor_map_;
```

对于 XOR 映射中的块，源复制操作生成 `COW_XOR` 条目而不是 `COW_COPY`，存储新旧数据之间的 XOR 增量以实现更好的压缩。

---
## 55.24 更新验证器（Update Verifier）

### 55.24.1 用途与时机

`update_verifier` 在 OTA 更新后的首次启动中作为一次性服务（one-shot service）运行。它由 init 在系统完全启动前触发：

```
Source: bootable/recovery/update_verifier/update_verifier.cpp
```

```cpp
// update_verifier verifies the integrity of the partitions after an
// A/B OTA update. It gets invoked by init, and will only perform the
// verification if it's the first boot post an A/B OTA update.
```

### 55.24.2 验证过程

```mermaid
flowchart TD
    A[update_verifier starts] --> B["Read care_map.pb from<br/>/data/ota_package/"]
    B --> C["Find dm-verity mapped<br/>block devices in /sys/block/dm-*"]
    C --> D["Match partition names<br/>to dm devices"]
    D --> E[For each partition in care_map]
    E --> F[Parse block ranges]
    F --> G["Read each block range<br/>through dm-verity device"]
    G --> H{All reads succeed?}
    H -->|Yes| I["Call MarkBootSuccessful<br/>via Boot Control HAL"]
    H -->|No| J["Reboot device<br/>bootloader decrements retry count"]
```

care_map 仅包含实际存在文件系统数据（不含空闲空间）的块，因此验证速度比读取整个分区更快。

### 55.24.3 dm-verity 集成

`update_verifier` 自身并不计算哈希值，而是依赖内核中的 dm-verity 在读取每个块时进行验证：

- **强制模式（Enforcing mode）**：dm-verity 在检测到损坏时重启设备。
- **EIO 模式（EIO mode）**：dm-verity 返回 I/O 错误，`update_verifier` 触发重启。
- **其他模式**：不支持；`update_verifier` 直接重启。

这种设计意味着验证强度等同于设备的已验证启动链（verified boot chain），无需对验证器二进制文件本身额外增加信任。

---
## 55.25 Sideload 模式：update_engine_sideload

### 55.25.1 基于恢复的 OTA 应用

对于恢复模式下的 OTA 应用（在 A/B 设备上通过 ADB sideload），使用了一个特殊构建的 `update_engine`，称为 `update_engine_sideload`：

```
Source: system/update_engine/aosp/sideload_main.cc
```

这个精简版本：

- 不需要运行中的 Android 系统。
- 不使用 Binder（无框架服务可用）。
- 直接从 ADB 连接或文件读取负载（payload）。
- 直接应用操作，无需网络获取。

### 55.25.2 Sideload 流程

```mermaid
sequenceDiagram
    participant User as User (host)
    participant ADB as adb (host)
    participant MINI as minadbd (recovery)
    participant REC as recovery
    participant UES as update_engine_sideload

    User->>ADB: adb sideload ota.zip
    ADB->>MINI: Send OTA package over USB
    MINI->>REC: Provide file to installer
    REC->>UES: Extract and apply payload.bin
    UES->>UES: Apply operations to target slot
    UES->>REC: Report success/failure
    REC->>User: Display result
```

---
## 55.26 Android 17 OTA 变更

Android 17 并未引入第四个更新方案，而是沿三个方向改进了 Virtual A/B：新的用户态块设备后端（UBLK）用于服务快照、对 `REPLACE` 操作采用 zstd 压缩，以及在生成和应用两端的移除和内存优化。本节汇总这些变更，并将其与本章前面描述的机制联系起来。

### 55.26.1 UBLK 快照后端

在 Android 16 中，`snapuserd` 仅通过内核 `dm-user` 设备提供快照块设备：内核通过 `dm-user` 字符设备将每个 I/O 请求转发到用户态，`snapuserd` 返回合并后的基础加 COW 数据。Android 17 引入了基于 **UBLK**（用户态块设备驱动）的第二个后端，`snapuserd` 通过 `libublksrv` 主机库（位于 `external/ublksrv`）在内核 `ublk` 驱动上注册一个 `/dev/ublkb*` 块设备并提供请求服务。

两个后端都位于相同的 `IBlockServer` 抽象之后，因此合并逻辑、COW 读取器和工作线程保持不变；仅内核与守护进程之间的传输方式不同。

```
Source: system/fs/fs_mgr/libsnapshot/snapuserd/include/snapuserd/block_server.h
        system/fs/fs_mgr/libsnapshot/snapuserd/dm_user_block_server.cpp
        system/fs/fs_mgr/libsnapshot/snapuserd/ublk_block_server.cpp
```

块服务器后端选择：

```mermaid
flowchart TD
    A["snapuserd starts<br/>(first-stage init)"] --> B{"-ublk / -noublk<br/>passed explicitly?"}
    B -->|Yes| C[Honor the flag]
    B -->|No| D{"Hint file<br/>/metadata/ota/snapuserd_mode?"}
    D -->|ublk| E[Use UBLK]
    D -->|dm-user| F[Use dm-user]
    D -->|absent / invalid| G["Auto-detect:<br/>IsUblkEnabled()"]
    G --> H{"property AND<br/>aconfig flag AND<br/>kernel >= 6.6?"}
    H -->|Yes| E
    H -->|No| F
    C --> I["Initialize block_server_opener_"]
    E --> I
    F --> I
```

`IsUblkEnabled()` 要求同时满足三个条件才会使用 UBLK：

```
Source: system/fs/fs_mgr/libsnapshot/capabilities.cpp
```

```cpp
bool IsUblkEnabled() {
  // ... test-only override elided ...
  bool property_enabled =
      android::base::GetBoolProperty("ro.virtual_ab.ublk.enabled", false);
  bool flag_enabled = IsVabcWithUblkSupportEnabledByFlag();   // aconfig
  bool kernel_support = KernelSupportsUblk();                 // uname >= 6.6
  return (property_enabled && flag_enabled && kernel_support);
}
```

`KernelSupportsUblk()` 解析 `uname()`，仅在内核版本 6.6 或更新时返回 true。aconfig 标记（`com::android::libsnapshot::vabc_with_ublk_support`）是发布控制阀；构建标记 `RELEASE_VABC_UBLK_ENABLE_FLAG` 驱动它，并在 17 开发周期的主干暂存中已设置为 true。

选定的模式作为提示文件持久化存储在 `/metadata/ota/snapuserd_mode`（`kSnapuserdModeHintFile`），以便守护进程在启动阶段保持一致选择，并且第一阶段 init 以正确模式启动守护进程：

```
Source: system/core/init/snapuserd_transition.cpp (LaunchFirstStageSnapuserd)
        system/core/init/first_stage_mount_android.cpp
        system/fs/fs_mgr/libsnapshot/snapshot.cpp (UpdateUsesUblk)
```

```cpp
// first_stage_mount_android.cpp
bool use_ublk = sm->UpdateUsesUblk();
LOG(INFO) << "using snapuserd in " << (use_ublk ? "UBLK" : "dm-user") << " mode";
LaunchFirstStageSnapuserd(use_ublk);
```

`LaunchFirstStageSnapuserd` 使用 `-ublk` 或显式的 `-noublk` 标记派生 `snapuserd`，因此早期启动的守护进程从不依赖自动检测。当 UBLK 激活时，第一阶段 init 也会在等待分区出现时识别 `/dev/block/ublkb*` 和 `/dev/ublk*` 杂项设备。

### 55.26.2 每次更新强制使用 dm-user：disable_ublk

即使在配置了 UBLK 的设备上，特定的 OTA 也可以强制使用传统的 `dm-user` 后端。载荷清单在 `DynamicPartitionMetadata` 中包含一个 `disable_ublk` 旋钮：

```
Source: system/update_engine/update_metadata.proto (DynamicPartitionMetadata.disable_ublk)
```

```protobuf
message DynamicPartitionMetadata {
  // ...
  optional uint64 compression_factor = 7;

  // Whether to disable UBLK for OTA. This will force dm-user as OTA backend
  // choice even if device was configured for UBLK based snapshots.
  optional bool disable_ublk = 8;
}
```

`ota_from_target_files` 公开了相应的选项，用于从清单中设置此值；当目标构建未声明 UBLK 支持时，它也会自动禁用 UBLK。这为 OEM 提供了一个逃生口，如果特定内核或设备出现 UBLK 回归问题，无需重建设备配置即可规避。

### 55.26.3 REPLACE 操作的 zstd 压缩

早期版本使用 bzip2（`REPLACE_BZ`）或 XZ（`REPLACE_XZ`）压缩 `REPLACE` 数据。Android 17 增加了 `REPLACE_ZSTD`（操作类型 14，次要载荷版本 10），它将 zstd 块解压缩到目标 extent 中。zstd 的压缩率接近 XZ，但解压速度更快，这一点很重要，因为 `REPLACE` 数据在完整载荷和增量载荷的完整部分中占主导地位。

```
Source: system/update_engine/payload_consumer/zstd_extent_writer.cc
        system/update_engine/payload_consumer/install_operation_executor.cc
        system/update_engine/payload_generator/zstd_android.cc
```

在应用端，`REPLACE_ZSTD` 通过与其他 `REPLACE` 变体相同的 `PerformReplaceOperation` 路径分发（第 55.4.2 节）；`InstallOperationExecutor` 只是在目标写入器之上叠加一个 `ZstdExtentWriter`。在生成端，`--enable_replace_zstd`（第 55.7.1 节）告诉 `delta_generator` 生成 `REPLACE_ZSTD` 而非 `REPLACE`。注意，这与 VABC 的 `--vabc_compression_param=zstd,<level>` 不同：前者压缩载荷中的 `REPLACE` 块，后者压缩设备上写入的 COW 映像。

### 55.26.4 移除和内存优化

Android 17 精简了 OTA 栈并降低了峰值内存占用：

- **移除了 squashfs OTA 支持。** 从 Soong、init 和 releasetools 路径中移除了对 squashfs 映像的构建和 OTA 支持（同时移除了 `libsquashfs_utils` 依赖）。OTA 生成器不再支持使用 squashfs 系统映像的设备。

- **移除了动态分区适配逻辑。** 删除了通过更新获得动态分区的设备的传统适配路径，简化了 `DynamicPartitionMetadata` 处理。

- **降低应用期间的峰值 RAM。** `update_engine` 不再在解析后保留原始清单字节，并在分区完成后释放每分区的清单内存。大型差异补丁现在写入临时文件，并通过文件描述符应用，而不是完全缓冲在内存中，这对现代设备上的数 GB 分区很重要。

- **简化了合并统计接口。** 独立的 `ISnapshotMergeStats` / `snapshot_stats.h` 累加器被移除；合并指标从持久化的 `SnapshotMergeReport`（第 55.13.2 节）中读回，该报告新增了 `ublk_used` 字段以记录哪个后端服务于合并。

```
Source: build/make/tools/releasetools/ota_from_target_files.py
        system/update_engine/aosp/cleanup_previous_update_action.cc
        system/fs/fs_mgr/libsnapshot/android/snapshot/snapshot.proto
```

这些变更对 OTA 客户端不可见：`UpdateEngine` Java API、载荷格式头部和操作流水线均保持不变。接收 17 OTA 的设备只需注意其快照通过 UBLK 提供服务、`REPLACE` 数据以 zstd 形式承载，而更新请求或监控方式无需任何更改。

---
## 55.27 动态系统更新（DSU）与 gsid

到目前为止描述的所有机制都会重写已安装的系统：A/B OTA 切换槽位，虚拟 A/B OTA 在真实分区上写入 COW 快照。**动态系统更新（Dynamic System Updates，DSU）**则采取相反的策略。它会启动一个下载的通用系统映像（Generic System Image，GSI），*完全不触碰已安装的系统*。真实的 `system`/`product` 分区保持原样；GSI 和一个新的空 `userdata` 存放在 `/data` 上的映像文件中，通过设备映射器（device-mapper）块设备暴露出来，设备会启动进入这些分区一次或多次。禁用或清除 DSU 后，下次重启就会回到原始未修改的操作系统。这使得 DSU 成为尝试新平台构建、针对 GSI 运行 CTS、或者让应用开发者通过干净映像进行验证的首选工具，所有这些都不需要刷机，且完全可逆。

DSU 复用了本章在虚拟 A/B 中已经介绍过的相同动态分区和映像映射机制（`libfiemap` 的 `ImageManager`、`liblp` 元数据、设备映射器）。DSU 独有的组件是一个小型系统守护进程 **`gsid`**（约 3.8K 行 C++ 代码，位于 `system/gsid/`），它负责将映像放置到这些动态映像文件中，并设置一次性启动。

### 55.27.1 gsid 守护进程与 IGsiService

`gsid` 以 `gsiservice` AIDL 服务的方式运行。其 `.rc` 文件声明为 `oneshot` 和 `disabled`，因此它会按需启动（通过 binder），而不是在每次启动时启动，以 root 身份运行并拥有 `system`/`media_rw` 组：

```
Source: system/gsid/gsid.rc
        system/gsid/daemon.cpp (main: Register / run-startup-tasks / verify-image-maps)
```

该守护进程暴露了 `IGsiService`，这是所有 DSU 客户端与之通信的 binder 接口。其方法直接映射到安装生命周期：

| `IGsiService` 方法 | 用途 |
|----------------------|---------|
| `openInstall(installDir)` | 在 `/data/gsi`（或 SD 卡下的 `/mnt/media_rw`）下开始 DSU 安装 |
| `createPartition(name, size, readOnly)` | 分配一个动态映像（例如 `system`、`userdata`） |
| `commitGsiChunkFromStream` / `commitGsiChunkFromAshmem` | 将映像字节流式传输到分区中 |
| `closePartition` / `closeInstall` | 结束单个分区/整个安装 |
| `enableGsi(oneShot, dsuSlot)` | 将已放置的 DSU 标记为可启动（可选一次性） |
| `getInstallProgress` | 轮询 `GsiProgress`（`STATUS_WORKING` 直到 `STATUS_COMPLETE`） |
| `isGsiInstalled` / `isGsiRunning` / `isGsiEnabled` | 查询状态 |
| `disableGsi` / `removeGsi` | 禁用（保留映像）或清除（回收空间） |
| `getActiveDsuSlot` / `getInstalledDsuSlots` | 槽位发现（例如 `dsu`，或 `.lock` 锁定的 DSU） |

```
Source: system/gsid/aidl/android/gsi/IGsiService.aidl
        system/gsid/gsi_service.h (GsiService : public BnGsiService)
        system/gsid/gsi_service.cpp (EnableGsi, SetBootMode, RunStartupTasks)
```

面向框架的入口点是 `android.os.image.DynamicSystemManager`，命令行入口点是 `gsi_tool`（`system/gsid/gsi_tool.cpp`），其子命令（`install`、`enable`、`disable`、`wipe`、`wipe-data`、`status`、`cancel`）是对相同 binder 调用的简单封装。

### 55.27.2 放置到动态分区中

`gsi_tool install`（或实际下载中的 `DynamicSystemInstallationService`）驱动一系列固定的 `IGsiService` 调用。对于默认的 `system` 分区，它首先创建一个可写的 `userdata` 映像，然后创建一个只读的 `system` 映像，最后将 GSI 字节流式传输到其中：

```
Source: system/gsid/gsi_tool.cpp (Install: openInstall -> createPartition("userdata")
        -> createPartition("system") -> commitGsiChunkFromStream -> closeInstall -> enableGsi)
```

在 `createPartition` 背后，`gsid` 使用了一个由 `libfiemap` 的 `ImageManager` 支持的 `PartitionInstaller`（`system/gsid/partition_installer.h`）。映像数据存放在 `/data/gsi/dsu/`（默认文件夹 `kDefaultDsuImageFolder = "/data/gsi/dsu/"`）下，而 `liblp` 分区元数据和 DSU 记账信息存放在 `/metadata/gsi/dsu/`（`DSU_METADATA_PREFIX`）下。当 DSU 稍后启动时，这些映像被映射为设备映射器块设备，这正是虚拟 A/B 所使用的动态分区路径，因此内核能将这些映像视为 `system` 和 `userdata` 的普通块设备。

```
Source: system/gsid/file_paths.h (kDefaultDsuImageFolder, kDsuInstallStatusFile, kDsuOneShotBootFile)
        system/gsid/partition_installer.h (PartitionInstaller, libfiemap ImageManager)
        system/gsid/include/libgsi/libgsi.h (DSU_METADATA_PREFIX "/metadata/gsi/dsu/")
```

### 55.27.3 设置一次性启动

`enableGsi(oneShot, dsuSlot)` 才是真正使已放置的映像变得可启动的方法。`GsiService::EnableGsi` 在 `/metadata/gsi/dsu/` 下写入三条状态信息：

- 活动槽位名称写入 `kDsuActiveFile`（`active`），
- 通过 `ResetBootAttemptCounter` 将启动尝试计数器写入安装状态文件（`kDsuInstallStatusFile`，保存整数计数器，或 `ok`/`disabled`/`wipe`），
- 并且，当 `oneShot` 为 true 时，通过 `SetBootMode` 写入一个标记文件 `kDsuOneShotBootFile`（`one_shot_boot`）。

```
Source: system/gsid/gsi_service.cpp (EnableGsi line 1017, SetBootMode line 558,
        ResetBootAttemptCounter line 549)
        system/gsid/libgsi.cpp (CanBootIntoGsi, MarkSystemAsGsi, DisableGsi, UninstallGsi)
```

一次性语义存在于 `libgsi.cpp::CanBootIntoGsi` 中，在启动早期被调用。它最多允许 `kMaxBootAttempts`（1）次尝试；如果存在一次性标记，它会将 `disabled` 预写入状态文件，这样*这次*启动会进入 GSI，但*下一次*重启会自动回退到已安装的系统。`gsid run-startup-tasks`（`gsid.rc` 中的 `exec_background` 行，运行 `RunStartupTasks`）随后将成功的 GSI 启动标记为 `ok`，或通过回收映像来执行挂起的 `wipe` 请求。这种回退机制设计为绝对安全：一次启动失败的 GSI 将被废弃，因此糟糕的映像永远不会使设备变砖。

这个“安装→设置→启动”流程将 gsid 的各部分整合在一起：

```mermaid
flowchart TD
    subgraph Stage["Stage (gsid + IGsiService)"]
        OPEN["openInstall(/data/gsi)"]
        CREATE["createPartition(system, userdata)<br/>via PartitionInstaller + ImageManager"]
        COMMIT["commitGsiChunk*: stream GSI bytes<br/>into /data/gsi/dsu image files"]
        CLOSE["closeInstall: finalize liblp metadata<br/>in /metadata/gsi/dsu"]
        ENABLE["enableGsi(oneShot, dsuSlot)<br/>EnableGsi: write active + status + one_shot_boot"]
    end
    REBOOT["Reboot"]
    subgraph Boot["First-stage boot"]
        CHECK["libgsi CanBootIntoGsi():<br/>one_shot present and attempts under max?"]
        MAP["Map DSU images as dm block devices<br/>(FirstStageMountAndroid, ch4)"]
        GSIRUN["Booted into GSI<br/>(installed system untouched)"]
        ORIG["Boot installed system"]
    end
    OPEN --> CREATE --> COMMIT --> CLOSE --> ENABLE --> REBOOT --> CHECK
    CHECK -->|yes| MAP --> GSIRUN
    CHECK -->|no| ORIG
    GSIRUN -.->|"one-shot: next reboot"| ORIG
```

### 55.27.4 DSU 在本书其他章节中的体现

DSU 连接到了其他章节介绍的两个子系统：

- **开发者选项（第 50 章）。** 设置的开发者选项界面暴露了一个 `SelectDSUPreferenceController`（`50-settings-app.md`，开发者选项偏好控制器部分），允许开发者选择并加载 DSU 映像。这是 `gsi_tool` 所调用的相同 `IGsiService` 调用的 GUI 前端。
- **第一阶段挂载（第 4 章）。** 在早期启动期间，`FirstStageMountAndroid`（`system/core/init/first_stage_mount_android.cpp`）会检查 `libgsi`（`CanBootIntoGsi`、`GetActiveDsu`、`MarkSystemAsGsi`）并将 DSU 映像文件映射为 `system`/`userdata` 设备映射器设备，然后导出 `ro.gsid.image_running` / DSU 槽位属性（`04-boot-and-init.md`）。DSU 复用了普通动态分区和虚拟 A/B 依赖的相同第一阶段逻辑分区挂载路径。

简而言之，`gsid` 是一个专注于放置和设置的守护进程：它借用了 OTA 的动态分区和映像映射基础设施，将下载的系统映像放置到 `/data` 中，在 `/metadata/gsi/dsu` 下写入几个小的标记文件，并让第一阶段初始化进程启动它，以进行受控、可逆的整个新系统映像试用。
## 55.28 动手实践：OTA 实验

### 55.28.1 检查负载

```bash
# Build the OTA tools
source build/envsetup.sh
lunch aosp_cf_x86_64_phone-userdebug
m otatools

# Inspect a payload
python3 system/update_engine/scripts/payload_info.py payload.bin

# Output shows:
#   Payload version: 2
#   Manifest length: ...
#   Number of partitions: N
#   For each partition:
#     - Name, old/new size
#     - Number of operations by type
#     - Data blob size
```

### 55.28.2 生成完整 OTA

```bash
# After building an image
m dist

# Generate full OTA from target-files
python3 build/make/tools/releasetools/ota_from_target_files.py \
    out/dist/aosp_cf_x86_64_phone-target_files-*.zip \
    full_ota.zip

# Examine the output
unzip -l full_ota.zip
# payload.bin
# payload_properties.txt
# META-INF/com/android/metadata
# META-INF/com/android/metadata.pb
# care_map.pb
```

### 55.28.3 生成增量 OTA

```bash
# Build source version
m dist
cp out/dist/aosp_cf_x86_64_phone-target_files-*.zip source_tf.zip

# Make changes, rebuild
m dist

# Generate incremental OTA
python3 build/make/tools/releasetools/ota_from_target_files.py \
    -i source_tf.zip \
    out/dist/aosp_cf_x86_64_phone-target_files-*.zip \
    incremental_ota.zip
```

### 55.28.4 通过 ADB 应用 OTA

```bash
# On the host, push the OTA package
adb push full_ota.zip /data/ota_package/

# Using update_engine_client (on device)
adb shell update_engine_client \
    --payload=file:///data/ota_package/payload.bin \
    --offset=<offset_from_properties> \
    --size=<size_from_properties> \
    --headers="<key=value pairs from properties file>"

# Or via ADB sideload (requires recovery mode for non-A/B)
adb reboot sideload
adb sideload full_ota.zip
```

### 55.28.5 监控更新进度

```bash
# Watch update_engine logs
adb logcat -s update_engine

# Check update status
adb shell update_engine_client --follow

# Check boot slots
adb shell bootctl get-current-slot
adb shell bootctl get-suffix 0  # _a
adb shell bootctl get-suffix 1  # _b
adb shell bootctl is-slot-bootable 0
adb shell bootctl is-slot-bootable 1
adb shell bootctl is-slot-marked-successful 0
adb shell bootctl is-slot-marked-successful 1
```

### 55.28.6 观察虚拟 A/B 合并

```bash
# After rebooting into new slot, watch the merge
adb logcat -s snapuserd

# Check snapshot status
adb shell snapshotctl dump

# Monitor merge progress
adb shell snapshotctl map-snapshots
```

### 55.28.7 在 Cuttlefish 上模拟更新

```bash
# Launch Cuttlefish
launch_cvd

# Generate two builds (source and target)
# Apply incremental OTA via the updater sample app
# or use update_engine_client

# Cuttlefish fully supports A/B and Virtual A/B,
# making it ideal for OTA testing.
```

### 55.28.8 检查恢复模式

```bash
# Boot into recovery
adb reboot recovery

# In recovery, navigate with volume keys:
# - View recovery logs
# - Apply update from ADB
# - Wipe data/factory reset

# Read recovery logs after returning to Android
adb pull /cache/recovery/last_log
adb pull /cache/recovery/last_kmsg
```

### 55.28.9 使用 VABC 选项构建自定义 OTA

```bash
# Generate OTA with specific VABC options
python3 build/make/tools/releasetools/ota_from_target_files.py \
    --vabc_compression_param=zstd,9 \
    --enable_vabc_xor \
    --enable_zucchini \
    --enable_lz4diff \
    --compression_factor=64k \
    --max_threads=8 \
    -i source_tf.zip \
    target_tf.zip \
    optimized_ota.zip
```

### 55.28.10 负载验证

```bash
# Verify a payload's integrity
brillo_update_payload check \
    --payload payload.bin \
    --target_image target.img \
    --source_image source.img

# Extract payload properties
brillo_update_payload properties \
    --payload payload.bin \
    --properties_file -
```

### 55.28.11 检查快照后端（Android 17）

__CODE_b4cec600__
## 55.29 总结

```mermaid
mindmap
  root((OTA Updates))
    Schemes
      Non-A/B Legacy
        Recovery mode
        In-place patching
        Brick risk
      A/B Seamless
        Dual physical slots
        Background writes
        Automatic rollback
      Virtual A/B
        COW snapshots
        snapuserd
        Post-reboot merge
        Compression XOR
        UBLK backend (Android 17)
        REPLACE_ZSTD (Android 17)
    update_engine
      Action Pipeline
        DownloadAction
        DeltaPerformer
        FilesystemVerifier
        PostinstallRunner
      Binder Service
        applyPayload
        suspend/resume/cancel
      Boot Control
        Slot management
        HAL integration
    Payload Format
      CrAU header
      Protobuf manifest
      Operations
        REPLACE variants
        SOURCE_COPY
        Diff algorithms
      Signing
    Generation
      ota_from_target_files
      brillo_update_payload
      delta_generator
    Recovery
      BCB protocol
      ADB sideload
      Non-A/B installer
    Framework
      UpdateEngine API
      Error codes
      Status callbacks
```

OTA 子系统是 Android 最关键但最不显眼的基础设施之一。运作良好的 OTA 管道确保设备无需用户干预即可保持安全且处于最新状态。从非 A/B 到 A/B 再到虚拟 A/B（Virtual A/B）的演进，反映了工程团队对可靠性（不造成变砖）、用户体验（无停机）和存储效率（无空间浪费）的持续追求。

进一步探索的关键源码路径如下：

| 组件 | 路径 |
|-----------|------|
| update_engine 守护进程 | `system/update_engine/` |
| Android 特定集成 | `system/update_engine/aosp/` |
| 有效载荷消费者（应用） | `system/update_engine/payload_consumer/` |
| 有效载荷生成器（创建） | `system/update_engine/payload_generator/` |
| OTA 生成脚本 | `build/make/tools/releasetools/` |
| 恢复模式 | `bootable/recovery/` |
| 更新验证器 | `bootable/recovery/update_verifier/` |
| 快照管理器 | `system/fs/fs_mgr/libsnapshot/` |
| UBLK 启用决策 | `system/fs/fs_mgr/libsnapshot/capabilities.cpp` |
| snapuserd 守护进程 | `system/fs/fs_mgr/libsnapshot/snapuserd/` |
| UBLK 块服务器 | `system/fs/fs_mgr/libsnapshot/snapuserd/ublk_block_server.cpp` |
| COW 格式实现 | `system/fs/fs_mgr/libsnapshot/libsnapshot_cow/` |
| zstd REPLACE 写入器 | `system/update_engine/payload_consumer/zstd_extent_writer.cc` |
| 框架 API | `frameworks/base/core/java/android/os/UpdateEngine.java` |