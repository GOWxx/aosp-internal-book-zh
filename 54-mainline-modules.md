# 第54章：Mainline 模块

历史上，Android 以单体 OTA 镜像的形式推送操作系统更新。每一个安全补丁、每一个错误修复、每一个 API 改进都必须经由设备制造商、等待运营商认证，最后才能到达用户手中——这一流程通常需要数月之久。Project Mainline 通过将平台拆分为*可独立更新的模块*，从根本上改变了这一模式，Google 可以直接通过 Google Play 基础设施将这些模块推送到设备上。本章深入剖析实现这一架构的细节：**APEX** 容器格式、在启动时激活模块的 **apexd** 守护进程、AOSP 中随附的 40 多个 Mainline 模块目录，以及让应用在运行时发现当前模块版本的 SDK Extensions 机制。Android 17（API 级别 37，代号 CINNAMON_BUN）延续了这一趋势：它新增了一个“C”SDK 扩展轴，带来了新的模块（`com.android.npumanager`、`com.android.webapp` 以及引导 APEX 包），并让 `apexd` 能够直接从 APEX 文件中挂载 EROFS 负载而无需回环设备（loop device）。新增了一个顶级仓库 `tools/mainline`，其中包含开源的“列车构建”（train build）工具，用于将这些模块组装成通过 Google Play 推送的捆绑包。

---
## 54.1 Project Mainline（主线项目）

### 54.1.1 问题：碎片化与过时的安全补丁

在 Android 10（Q）之前，每个平台组件的更新生命周期大致相同：

1. Google 工程师将补丁提交至 AOSP。
2. 各 OEM（原始设备制造商）将补丁挑选至自己的 BSP（板级支持包）分支。
3. OEM 构建完整的系统镜像。
4. 运营商认证镜像。
5. OTA 更新到达终端用户设备。

对于 DNS 解析器或媒体编解码栈中的关键 CVE（常见漏洞与暴露），该流程可能需要三个月，甚至**永远无法**推送，具体取决于 OEM 的承诺和设备的使用年限。结果是碎片化的生态系统，数十亿设备运行着过时且危险的平台代码。

### 54.1.2 解决方案：模块化、可更新的组件

Project Mainline（主线项目）在 Android 10 中引入，并在后续每个版本中扩展，它将平台分割为**模块**，这些模块可独立于基础系统镜像进行更新。每个模块以以下格式之一打包：

- **APEX**（Android Pony EXpress）——一种新的容器格式，用于原生代码、Java 库和配置文件。
- 标准 **APK**——用于纯 Java/Kotlin 的模块。

Google 通过 **Google Play 系统更新**机制（设备上标记为“Google Play 系统更新”）推送模块更新，使得关键安全补丁能够在数天内（而非数月）到达**所有**支持的设备。

### 54.1.3 设计目标

| 目标 | 机制 |
|------|------|
| 无需完整 OTA 即可更新原生代码 | 使用带 dm-verity 负载的 APEX 文件格式 |
| 跨版本保持 ABI 稳定性 | `@SystemApi`、隐藏 API 强制执行、稳定的 AIDL |
| 确保回滚安全 | 分段会话、apexd 中的检查点/恢复 |
| 最小化 OEM 影响 | 模块预装；更新为增量式 |
| 同时支持新旧设备 | 每个模块设置 `min_sdk_version`，通过 SDK Extensions 进行运行时检查 |

### 54.1.4 历史时间线

| 版本 | 代号 | Mainline 里程碑 |
|------|------|----------------|
| Android 10 | Q（2019） | 初始发布，约 12 个 APEX 模块 |
| Android 11 | R（2020） | 引入 `min_sdk_version` 强制检查；压缩 APEX（CAPEX） |
| Android 12 | S（2021） | SDK Extensions；ART 模块变为可更新 |
| Android 13 | T（2022） | AdServices、AppSearch、OnDevicePersonalization 模块 |
| Android 14 | U（2023） | ConfigInfrastructure、HealthFitness 模块 |
| Android 15 | V（2024） | NeuralNetworks、ThreadNetwork、Profiling 模块 |
| Android 16 | B / Baklava（2025） | UprobeStats；apexd 中全新的 APEX 支持 |
| Android 17 | C / CinnamonBun（2026） | NpuManager、WebApp；新的“C”SDK 扩展轴；基于 EROFS 文件支持的 APEX 挂载 |

### 54.1.5 更新流程（高级）

```mermaid
sequenceDiagram
    participant GPlay as Google Play
    participant PM as PackageManager
    participant Apexd as apexd
    participant Device as /apex/

    GPlay->>PM: Push new APEX version
    PM->>PM: Verify signature, create staged session
    PM->>Apexd: submitStagedSession(session_id)
    Apexd->>Apexd: VerifyPackagesStagedInstall()
    Apexd->>Apexd: BackupActiveApexes()
    Note over Device: Reboot required
    Apexd->>Apexd: ActivatePackageImpl() for each APEX
    Apexd->>Device: Mount updated APEX at /apex/<name>
    Apexd->>Apexd: SetProperty("apexd.status", "ready")
```

关键要点是 APEX 更新是**分段**的——它们在重启前下载并验证，然后在下次启动时原子化激活。如果激活失败，apexd 会回滚到预装版本。

---
## 54.2 APEX 格式

APEX 文件格式是 Project Mainline 的基石。它解决了 APK 无法解决的问题：将**原生共享库**、**可执行文件**、**配置文件**和 **Java 启动类路径片段**打包成一个单独的、经过签名和完整性验证的单元。

### 54.2.1 为什么不用 APK？

APK 是专为 Dalvik/ART 应用设计的 ZIP 归档文件。它们包含 DEX 字节码、资源和原生库（`lib/<abi>/`）。但 APK 缺乏：

- 对载荷镜像的 **dm-verity 保护**。
- **环回设备挂载**，使内核能够将载荷视为真正的文件系统。
- 在 zygote 启动之前的 **启动时激活**。
- 替换平台级原生库（如 `libc++` 或 `libcrypto`）的能力。

APEX 解决了所有这些问题。

### 54.2.2 文件结构

APEX 文件（`.apex`）是一个 ZIP 归档文件，包含：

```
my_module.apex (ZIP)
+-- AndroidManifest.xml        # Standard APK manifest (for Play Store)
+-- apex_manifest.pb           # Protobuf: name, version, provideNativeLibs, ...
+-- apex_payload.img           # ext4/f2fs/erofs filesystem image
+-- apex_pubkey                # AVB public key (embedded for verification)
+-- META-INF/                  # JAR signing (v2/v3 APK signature)
```

关键组件是 `apex_payload.img`。这是一个真实的文件系统镜像——ext4、f2fs 或 erofs——包含模块的文件，这些文件在挂载到 `/apex/<module_name>/` 时原样排列。

`system/apex/apexd/` 中的 `apex_file.cpp` 实现通过魔数识别所有三种文件系统类型：

```cpp
// Source: system/apex/apexd/apex_file.cpp

constexpr const char* kImageFilename = "apex_payload.img";
constexpr const char* kCompressedApexFilename = "original_apex";
constexpr const char* kBundledPublicKeyFilename = "apex_pubkey";

struct FsMagic {
  const char* type;
  int32_t offset;
  int16_t len;
  const char* magic;
};
constexpr const FsMagic kFsType[] = {
    {"f2fs", 1024, 4, "\x10\x20\xf5\xf2"},
    {"ext4", 1024 + 0x38, 2, "\123\357"},
    {"erofs", 1024, 4, "\xe2\xe1\xf5\xe0"}
};
```

### 54.2.3 APEX 清单（Protobuf）

每个 APEX 都携带一个在 `system/apex/proto/apex_manifest.proto` 中定义的 protobuf 清单：

```protobuf
// Source: system/apex/proto/apex_manifest.proto

message ApexManifest {
  // Name used to mount under /apex/<name>
  string name = 1;

  // Version Number
  int64 version = 2;

  // Pre Install Hook
  string preInstallHook = 3;

  // Version Name
  string versionName = 5;

  // If true, apexd mounts with MS_NOEXEC
  bool noCode = 6;

  // Native libs provided to other APEXes or the platform
  repeated string provideNativeLibs = 7;

  // Native libs required from other APEXes or the platform
  repeated string requireNativeLibs = 8;

  // JNI libraries (used by linkerconfig/libnativeloader)
  repeated string jniLibs = 9;

  // Compressed APEX metadata
  CompressedApexMetadata capexMetadata = 12;

  // Can be updated without reboot
  bool supportsRebootlessUpdate = 13;

  // Whether activated in bootstrap phase
  bool bootstrap = 16;
}
```

`provideNativeLibs` 和 `requireNativeLibs` 字段尤其重要：它们允许 apexd 和链接器配置系统在启动时构建正确的共享库命名空间。

### 54.2.4 压缩 APEX（CAPEX）

从 Android 11 开始，APEX 可以在系统分区上**压缩**以节省空间。压缩后的 APEX 后缀为 `.capex`，内部包含原始的（已压缩的）APEX。在启动时，apexd 将其解压缩到 `/data/apex/decompressed/`：

```
// Source: system/apex/apexd/apex_constants.h

static constexpr const char* kApexDecompressedDir = "/data/apex/decompressed";
static constexpr const char* kCompressedApexPackageSuffix = ".capex";
static constexpr const char* kDecompressedApexPackageSuffix =
    ".decompressed.apex";
```

`ApexFile::IsCompressed()` 方法检测 APEX 是否被压缩，`ApexFile::Decompress()` 处理解压缩。

### 54.2.5 ApexFile 类

C++ `ApexFile` 类（`system/apex/apexd/apex_file.h`）是在运行时处理 APEX 包的主要抽象：

```cpp
// Source: system/apex/apexd/apex_file.h

class ApexFile {
 public:
  static android::base::Result<ApexFile> Open(const std::string& path);

  const std::string& GetPath() const { return apex_path_; }
  const std::optional<uint32_t>& GetImageOffset() const {
    return image_offset_;
  }
  const std::optional<size_t>& GetImageSize() const { return image_size_; }
  const ::apex::proto::ApexManifest& GetManifest() const {
    return manifest_;
  }
  const std::string& GetBundledPublicKey() const { return apex_pubkey_; }
  const std::optional<std::string>& GetFsType() const { return fs_type_; }

  android::base::Result<ApexVerityData> VerifyApexVerity(
      const std::string& public_key) const;
  bool IsCompressed() const { return is_compressed_; }
  android::base::Result<void> Decompress(
      const std::string& output_path) const;

 private:
  std::string apex_path_;
  std::optional<uint32_t> image_offset_;
  std::optional<size_t> image_size_;
  ::apex::proto::ApexManifest manifest_;
  std::string apex_pubkey_;
  std::optional<std::string> fs_type_;
  bool is_compressed_;
};
```

`ApexVerityData` 结构体携带设置 dm-verity 所需的信息：

```cpp
// Source: system/apex/apexd/apex_file.h

struct ApexVerityData {
  std::unique_ptr<AvbHashtreeDescriptor> desc;
  std::string hash_algorithm;
  std::string salt;
  std::string root_digest;
};
```

`Open()` 工厂方法执行以下步骤：

1. 使用 `libziparchive` 将文件作为 ZIP 归档打开。
2. 读取 `apex_manifest.pb` 条目并解析 protobuf。
3. 读取 `apex_pubkey` 条目（AVB 公钥）。
4. 定位 `apex_payload.img` 条目并记录其在 ZIP 中的偏移量和大小。
5. 通过读取载荷镜像的魔数来检测文件系统类型。
6. 检查这是否是一个压缩的 APEX（包含 `original_apex` 而不是 `apex_payload.img`）。

```cpp
// Source: system/apex/apexd/apex_file.cpp (Open method, simplified)

Result<ApexFile> ApexFile::Open(const std::string& path) {
  // Open as ZIP archive
  ZipArchiveHandle handle;
  int ret = OpenArchiveFd(fd.get(), path.c_str(), &handle, false);

  // Try to find apex_payload.img
  ZipEntry entry;
  ret = FindEntry(handle, kImageFilename, &entry);
  if (ret == 0) {
    image_offset = entry.offset;
    image_size = entry.uncompressed_length;
    // Detect filesystem type (ext4, f2fs, erofs)
    fs_type = RetrieveFsType(fd, entry.offset);
  }

  // Read manifest
  FindEntry(handle, kManifestFilenamePb, &entry);
  // ... parse protobuf ...

  // Read public key
  FindEntry(handle, kBundledPublicKeyFilename, &entry);
  // ... read key ...

  return ApexFile(path, image_offset, image_size,
                  manifest, pubkey, fs_type, is_compressed);
}
```

### 54.2.6 签名

APEX 使用两层签名：

1. **载荷签名（AVB）**：`apex_payload.img` 使用 [Android Verified Boot](https://source.android.com/security/verifiedboot) 和 `avbtool` 签名。公钥作为 `apex_pubkey` 打包在 ZIP 内部。
2. **容器签名（APK 签名方案 v2/v3）**：外部 ZIP 像常规 APK 一样签名，以便 Google Play 基础设施可以验证它。

构建系统使用 `apex_key` 模块类型定义密钥：

```
// Source: packages/modules/SdkExtensions/Android.bp

apex_key {
    name: "com.android.sdkext.key",
    public_key: "com.android.sdkext.avbpubkey",
    private_key: "com.android.sdkext.pem",
}

android_app_certificate {
    name: "com.android.sdkext.certificate",
    certificate: "com.android.sdkext",
}
```

`build/soong/apex/key.go` 中的 Soong 实现解析这些密钥：

```go
// Source: build/soong/apex/key.go

type apexKeyProperties struct {
    // Path or module to the public key file in avbpubkey format.
    Public_key *string `android:"path"`
    // Path or module to the private key file in pem format.
    Private_key *string `android:"path"`
}
```

密钥解析遵循回退链：首先全局 apex 密钥目录（可配置），然后是本地模块目录。

### 54.2.7 构建时构造：`apexer` 工具

`apexer` 工具（`system/apex/apexer/apexer.py`）是一个命令行实用程序，它从一个内容目录组装 APEX 文件：

```python
# Source: system/apex/apexer/apexer.py (line 16-20)

"""apexer is a command line tool for creating an APEX file, a package
format for system components.

Typical usage: apexer input_dir output.apex
"""
```

调用 `apexer` 的 Soong 构建规则定义在 `build/soong/apex/builder.go` 中：

```go
// Source: build/soong/apex/builder.go

apexRule = pctx.StaticRule("apexRule", blueprint.RuleParams{
    Command: `rm -rf ${image_dir} && mkdir -p ${image_dir} && ` +
        `(. ${out}.copy_commands) && ` +
        `APEXER_TOOL_PATH=${tool_path} ` +
        `${apexer} --force --manifest ${manifest} ` +
        `--file_contexts ${file_contexts} ` +
        `--canned_fs_config ${canned_fs_config} ` +
        `--include_build_info ` +
        `--payload_type image ` +
        `--key ${key} ${opt_flags} ${image_dir} ${out} `,
    ...
})
```

流程：

1. 收集所有原生库、二进制文件、Java 库和配置文件。
2. 将它们复制到暂存目录（`${image_dir}`）。
3. 使用 `mke2fs`、`make_f2fs` 或 `mkfs.erofs` 创建文件系统镜像（ext4/f2fs/erofs）。
4. 使用 `avbtool` 签名镜像。
5. 使用 `soong_zip` 将所有内容打包成 ZIP。
6. 使用 APK 签名方案对 ZIP 进行签名。

```mermaid
flowchart LR
    A[Source files] --> B[Staging directory]
    B --> C["mke2fs / mkfs.erofs"]
    C --> D[apex_payload.img]
    D --> E["avbtool (dm-verity sign)"]
    E --> F["soong_zip (ZIP package)"]
    F --> G["APK Signature v2/v3"]
    G --> H[module.apex]
```

### 54.2.8 Soong 中的 APEX 模块定义

`apex` 模块类型在 `build/soong/apex/apex.go` 中注册：

```go
// Source: build/soong/apex/apex.go

func registerApexBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("apex", BundleFactory)
    ctx.RegisterModuleType("apex_test", TestApexBundleFactory)
    ctx.RegisterModuleType("apex_vndk", vndkApexBundleFactory)
    ctx.RegisterModuleType("apex_defaults", DefaultsFactory)
    ctx.RegisterModuleType("prebuilt_apex", PrebuiltFactory)
    ctx.RegisterModuleType("override_apex", OverrideApexFactory)
    ctx.RegisterModuleType("apex_set", apexSetFactory)
}
```

`Android.bp` 文件中典型的 APEX 定义如下：

```
// Source: packages/modules/SdkExtensions/Android.bp

apex {
    name: "com.android.sdkext",
    defaults: ["com.android.sdkext-defaults"],
    bootclasspath_fragments: ["com.android.sdkext-bootclasspath-fragment"],
    binaries: [
        "derive_classpath",
        "derive_sdk",
    ],
    prebuilts: [
        "current_sdkinfo",
        "extensions_db",
    ],
    manifest: "manifest.json",
}
```

`apex.go` 中的 `apexBundleProperties` 结构体公开了完整的一组可配置属性：

```go
// Source: build/soong/apex/apex.go (selected properties)

type apexBundleProperties struct {
    Manifest *string `android:"path"`
    AndroidManifest proptools.Configurable[string] `android:"path,..."`
    File_contexts *string `android:"path"`

    // Whether this APEX is updatable (default: true)
    Updatable *bool

    // Filesystem type: 'ext4', 'f2fs', or 'erofs' (default: 'ext4')
    Payload_fs_type *string

    // Marks future updatability without enabling it yet
    Future_updatable *bool

    // Whether this APEX can use platform APIs (only when updatable: false)
    Platform_apis *bool

    // Variant version of the mainline module (0-9)
    Variant_version *string
}
```

依赖属性允许 APEX 包含不同类型的内容：

```go
// Source: build/soong/apex/apex.go

type ApexNativeDependencies struct {
    Native_shared_libs proptools.Configurable[[]string]
    Jni_libs proptools.Configurable[[]string]
    Rust_dyn_libs []string
    Binaries proptools.Configurable[[]string]
    Tests []string
    Filesystems []string
    Prebuilts proptools.Configurable[[]string]
}
```

### 54.2.9 启动时激活：apexd 守护进程

`apexd` 守护进程（`system/apex/apexd/`）是负责在启动时激活 APEX 模块的系统服务。它作为在 `apexd.rc` 中定义的三种不同服务配置运行：

```
# Source: system/apex/apexd/apexd.rc

service apexd /system/bin/apexd
    interface aidl apexservice
    class core
    user root
    group system
    oneshot
    disabled
    reboot_on_failure reboot,apexd-failed
    capabilities CHOWN DAC_OVERRIDE DAC_READ_SEARCH FOWNER SYS_ADMIN

service apexd-bootstrap /system/bin/apexd --bootstrap
    user root
    group system
    oneshot
    disabled
    reboot_on_failure reboot,bootloader,bootstrap-apexd-failed
    capabilities SYS_ADMIN

service apexd-snapshotde /system/bin/apexd --snapshotde
    user root
    group system
    oneshot
    disabled
    capabilities CHOWN DAC_OVERRIDE DAC_READ_SEARCH FOWNER
```

三种服务配置对应不同的阶段：

| 服务 | 阶段 | 目的 |
|---------|-------|--------|
| `apexd-bootstrap` | 早期启动 | 在挂载 `/data` 之前挂载关键 APEX（runtime、tzdata、i18n） |
| `apexd` | 挂载 `/data` 之后 | 挂载所有剩余的 APEX，处理暂存的会话 |
| `apexd-snapshotde` | 激活之后 | 为回滚安全性的快照/恢复 DE 数据 |

#### 启动时激活流程

`apexd.cpp` 中的 `MountPackageImpl` 函数实现了五步挂载过程：

```cpp
// Source: system/apex/apexd/apexd.cpp (MountPackageImpl)

// Steps to mount an APEX file:
//
// 1. create a mount point (directory)
// 2. create a block device for the payload part of the APEX
// 3. wrap it with a dm-verity device if the APEX is not on top of verity
//    device
// 4. mount the payload filesystem
// 5. verify the mount
```

步骤 2 创建支持载荷的块设备。从 Android 17 开始，`MountPackageImpl` 按照优先级顺序选择三种策略之一：用于**固定** APEX 的 `dm-linear` 设备、完全跳过块设备的 **文件支持 EROFS 挂载**，或者经典的环回设备：

```cpp
// Source: system/apex/apexd/apexd.cpp (MountPackageImpl)

if (UsesPinnedApex() && GetImageManager()->IsPinnedApex(apex)) {
    linear_dev = OR_RETURN(CreateDmLinearForPayload(apex));
    mount_device = linear_dev.GetDevPath();
} else if (IsFileBackedMountEnabled() && fs_type == "erofs" &&
           !mount_on_verity) {
    mount_options = std::format("fsoffset={}", *apex.GetImageOffset());
    mount_device = apex.GetPath();
#if COM_ANDROID_APEX_FLAGS_MICRODROID_NO_LOOP_DEVICE
} else if (instance.IsBlockApex(apex)) {
    linear_dev = OR_RETURN(CreateDmLinearForBlockApex(apex, device_name));
    mount_device = linear_dev.GetDevPath();
#endif
} else {
    loop = OR_RETURN(CreateLoopForApex(apex, loop_id));
    mount_device = loop.name;
}
```

这里的 EROFS 文件支持分支是重点变更（详见第 54.11 节）：当 `erofs_file_backed_mount` 标志开启且预安装的 EROFS APEX 不需要自己的 dm-verity 层时，apexd 直接从 `.apex` 文件挂载载荷，使用内核的 `fsoffset=` 挂载选项，不涉及环回设备。

步骤 3 用 dm-verity 包装块设备以实现完整性验证。位于受 dm-verity 保护的分区（如 `/system`）上的预安装 APEX 可以跳过这一附加层：

```cpp
// Source: system/apex/apexd/apexd.cpp

const bool mount_on_verity = !instance.IsPreInstalledApex(apex) ||
                             instance.IsDecompressedApex(apex) ||
                             instance.IsBlockApex(apex);
```

#### dm-verity 表构造

`CreateVerityTable` 函数从嵌入在 APEX 中的 AVB 哈希树描述符构建设备映射器验证表：

```cpp
// Source: system/apex/apexd/apexd.cpp

std::unique_ptr<DmTable> CreateVerityTable(
    const ApexVerityData& verity_data,
    const std::string& block_device,
    bool restart_on_corruption) {
  AvbHashtreeDescriptor* desc = verity_data.desc.get();
  auto table = std::make_unique<DmTable>();

  const uint64_t start = 0;
  const uint64_t length = desc->image_size / 512;  // in sectors

  const std::string& hash_device = block_device;
  const uint32_t num_data_blocks =
      desc->image_size / desc->data_block_size;
  const uint32_t hash_start_block =
      desc->tree_offset / desc->hash_block_size;

  auto target = std::make_unique<DmTargetVerity>(
      start, length, desc->dm_verity_version,
      block_device, hash_device,
      desc->data_block_size, desc->hash_block_size,
      num_data_blocks, hash_start_block,
      verity_data.hash_algorithm,
      verity_data.root_digest,
      verity_data.salt);

  target->IgnoreZeroBlocks();
  if (restart_on_corruption) {
    target->SetVerityMode(kDmVerityRestartOnCorruption);
  }
  table->AddTarget(std::move(target));
  table->set_readonly(true);

  return table;
}
```

关键的 dm-verity 参数：

- **数据块大小**和**哈希块大小**——通常每个都是 4096 字节。
- **哈希算法**——通常是 SHA-256。
- **根摘要**——链接到所有数据块的顶级哈希。
- **盐值**——混入哈希计算的随机数据。
- **restart_on_corruption**——如果设置，内核在检测到验证损坏时会重启（而不是返回 I/O 错误）。

对于 `/system` 上已受 dm-verity 保护的预安装 APEX，跳过额外的 dm-verity 层以避免双重验证开销。`/data` 上的更新 APEX 始终有自己的 dm-verity 设备。

#### 文件系统挂载

创建 dm-verity 设备后，载荷作为只读文件系统挂载：

```cpp
// Source: system/apex/apexd/apexd.cpp

// Step 4. Mount the payload filesystem at the mount point
uint32_t mount_flags = MS_NOATIME | MS_NODEV | MS_DIRSYNC | MS_RDONLY;
if (apex.GetManifest().nocode()) {
    mount_flags |= MS_NOEXEC;
}

mount(block_device.c_str(), mount_point.c_str(),
      apex.GetFsType().value().c_str(), mount_flags, nullptr);
```

挂载标志强制执行：

- `MS_RDONLY`——只读（APEX 一旦激活就不可变）。
- `MS_NOATIME`——不更新访问时间（性能）。
- `MS_NODEV`——不允许设备节点。
- `MS_DIRSYNC`——同步目录更新。
- `MS_NOEXEC`——禁止执行（对于 `noCode` APEX，如 tzdata）。

挂载后，步骤 5 验证挂载的镜像与清单匹配：

```cpp
// Source: system/apex/apexd/apexd.cpp

// Step 5. After mounting, verify the mounted image
auto status = VerifyMountedImage(apex, mount_point);
if (!status.ok()) {
    umount2(mount_point.c_str(), UMOUNT_NOFOLLOW);
    return Error() << "Failed to verify " << full_path;
}
```

然后 `ActivatePackageImpl` 函数将最新版本绑定挂载到 `/apex/<package_name>`：

```cpp
// Source: system/apex/apexd/apexd.cpp

Result<void> ActivatePackageImpl(const ApexFile& apex_file, ...) {
    // ...
    // Bind mount the latest version to /apex/<package_name>.
    auto st = gMountedApexes.DoIfLatest(
        manifest.name(), apex_file.GetPath(), [&]() -> Result<void> {
            return apexd_private::BindMount(
                apexd_private::GetActiveMountPoint(manifest), mount_point);
        });
    // ...
}
```

所有包激活后，apexd 设置系统属性以表示就绪：

```cpp
// Source: system/apex/apexd/apexd.cpp

void OnAllPackagesActivated() {
    LOG(INFO) << "Marking APEXd as activated";
    SetProperty(gConfig->apex_status_sysprop, kApexStatusActivated);
}

void OnAllPackagesReady() {
    LOG(INFO) << "Marking APEXd as ready";
    SetProperty(gConfig->apex_status_sysprop, kApexStatusReady);
    SetProperty(kApexAllReadyProp, "true");
}
```

其他服务可以等待这些属性：

```
// In an init .rc file:
on property:apexd.status=ready
    start my_service_that_needs_apex
```

下图显示了完整的启动时激活流程：

```mermaid
flowchart TD
    A["init starts apexd-bootstrap"] --> B["Scan /system/apex,
    /system_ext/apex,
    /product/apex,
    /vendor/apex,
    /odm/apex"]
    B --> C["Mount bootstrap APEXes
    (runtime, tzdata, i18n)"]
    C --> D["Set apexd.status = starting"]
    D --> E["/data becomes available"]
    E --> F["init starts apexd"]
    F --> G["Scan /data/apex/active
    for updated APEXes"]
    G --> H{"Staged session
    pending?"}
    H -->|Yes| I["Process staged session:
    verify, activate new versions"]
    H -->|No| J["Activate pre-installed
    or previously-updated APEXes"]
    I --> J
    J --> K["For each APEX:
    1. Create loop device
    2. Set up dm-verity
    3. Mount filesystem
    4. Bind-mount to /apex/name"]
    K --> L["OnAllPackagesActivated()
    apexd.status = activated"]
    L --> M["Linker config, classpath
    generation complete"]
    M --> N["OnAllPackagesReady()
    apexd.status = ready"]
```

### 54.2.10 OnBootstrap 和 OnStart 生命周期

`apexd` 守护进程有两个主要入口点，对应两个启动阶段。理解这种划分对于诊断启动失败至关重要。

**阶段 1：OnBootstrap（在 /data 之前）**

```cpp
// Source: system/apex/apexd/apexd.cpp

int OnBootstrap() {
  ATRACE_NAME("OnBootstrap");
  auto time_started = boot_clock::now();

  ApexFileRepository& instance = ApexFileRepository::GetInstance();
  // Scan /system/apex, /system_ext/apex, /product/apex, /vendor/apex, /odm/apex
  if (auto st = AddPreinstalledData(instance); !st.ok()) {
    LOG(ERROR) << st.error();
    return 1;
  }

  ActivationContext ctx;
  std::vector<ApexFileRef> activation_list;

  if (IsMountBeforeDataEnabled()) {
    // New flow: wait for coldboot, process sessions, scan data
    base::WaitForProperty("ro.cold_boot_done", "true",
                          std::chrono::seconds(10));
    ProcessSessions(ctx);
    auto data_apexes = ScanDataApexFiles(GetImageManager());
    instance.AddDataApexFiles(std::move(data_apexes));
    activation_list = instance.SelectApexForActivation();
  } else {
    // Legacy flow: only activate bootstrap APEXes
    const auto& pre_installed_apexes = instance.GetPreInstalledApexFiles();
    for (const auto& apex : pre_installed_apexes) {
      if (IsBootstrapApex(apex.get())) {
        LOG(INFO) << "Found bootstrap APEX " << apex.get().GetPath();
        activation_list.push_back(apex);
      }
    }
  }

  auto result = ActivateApexPackages(ctx, activation_list,
      ActivationMode::kBootstrapMode, ...);
  EmitApexInfoList(result.activated, /*is_bootstrap=*/true);
  LOG(INFO) << "OnBootstrap done, duration=" << time_elapsed;
  return 0;
}
```

引导 APEX（清单中 `bootstrap: true` 的 APEX）必须在挂载 `/data` 之前可用，因为其他早期服务依赖它们。例如：

- `com.android.art`——运行时本身必须在 zygote 之前激活。
- `com.android.i18n`——文本处理需要 ICU 数据。
- `com.android.tzdata`——时钟显示需要时区数据。

**阶段 2：OnStart（挂载 /data 之后）**

```cpp
// Source: system/apex/apexd/apexd.cpp

void OnStart() {
  ATRACE_NAME("OnStart");
  LOG(INFO) << "Marking APEXd as starting";
  SetProperty(gConfig->apex_status_sysprop, kApexStatusStarting);

  // Check if filesystem checkpointing needs a rollback
  if (gSupportsFsCheckpoints) {
    Result<bool> needs_revert = gVoldService->NeedsRollback();
    if (needs_revert.ok() && *needs_revert) {
      LOG(INFO) << "Exceeded number of session retries. "
                << "Starting a revert";
      RevertActiveSessions("", "");
    }
  }

  // Activate remaining APEXes (the ones not in bootstrap)
  if (!IsMountBeforeDataEnabled()) {
    ActivateApexesOnStart();
  }

  // Snapshot or restore DE_sys data for rollback support
  SnapshotOrRestoreDeSysData();
  LOG(INFO) << "OnStart done, duration=" << time_elapsed;
}
```

`ActivateApexesOnStart()` 函数首先处理任何待处理的暂存会话，然后扫描 `/data/apex/active/` 以查找更新的 APEX，并激活每个模块的最佳版本：

```cpp
// Source: system/apex/apexd/apexd.cpp

void ActivateApexesOnStart() {
  ActivationContext ctx;
  // Process staged sessions first: revert or activate
  ProcessSessions(ctx);

  auto& instance = ApexFileRepository::GetInstance();
  // Scan /data/apex/active/ for updated APEXes
  instance.AddDataApex(gConfig->active_apex_data_dir);

  auto activate_status = ActivateApexPackages(
      ctx, instance.SelectApexForActivation(),
      ActivationMode::kBootMode,
      /*revert_on_error=*/true, /*fallback_on_error=*/true);
  EmitApexInfoList(activate_status.activated, /*is_bootstrap=*/false);
}
```

`SelectApexForActivation()` 方法比较预安装和数据的 APEX，并为每个模块名称选择最高版本。

**会话处理**

`ProcessSessions()` 函数处理待处理的暂存会话：

```cpp
// Source: system/apex/apexd/apexd.cpp

void ProcessSessions(ActivationContext& ctx) {
  auto sessions = gSessionManager->GetSessions();

  if (sessions.empty()) {
    LOG(INFO) << "No sessions to revert/activate.";
    return;
  }

  // If there's any pending revert, revert active sessions.
  if (std::ranges::any_of(sessions, [](const auto& session) {
        return session.GetState() == SessionState::REVERT_IN_PROGRESS;
      })) {
    RevertActiveSessions("", "");
  } else {
    // Otherwise, activate STAGED sessions.
    ActivateStagedSessions(ctx, std::move(sessions));
  }
}
```

这是使 Mainline 更新在重启间生效的核心逻辑：会话在重启前“暂存”，然后在下次启动时，`ProcessSessions` 激活它。

```mermaid
flowchart TD
    PS["ProcessSessions()"] --> CHECK{"Any sessions?"}
    CHECK -->|No| DONE["Return: nothing to do"]
    CHECK -->|Yes| REVERT_CHECK{"Any in
    REVERT_IN_PROGRESS?"}
    REVERT_CHECK -->|Yes| REVERT["RevertActiveSessions()"]
    REVERT_CHECK -->|No| ACTIVATE["ActivateStagedSessions()"]
    ACTIVATE --> HARDLINK["Hardlink staged APEXes
    to /data/apex/active/"]
    HARDLINK --> REMOVE_OLD["RemovePreviouslyActiveApexFiles()"]
    REMOVE_OLD --> DONE2["Sessions processed"]
    REVERT --> RESTORE["Restore from
    /data/apex/backup/"]
    RESTORE --> DONE3["Reverted to previous version"]
```

### 54.2.11 无重启更新路径

从 Android 13 开始，在清单中声明 `supportsRebootlessUpdate: true` 的 APEX 可以在不重启设备的情况下进行更新。`installAndActivatePackage()` AIDL 方法实现了这一点：

1. 验证新的 APEX 包。
2. 从 init 卸载当前 APEX（停止服务，卸载 init 脚本）。
3. 卸载当前活动的 APEX。
4. 将新 APEX 硬链接到 `/data/apex/active/`。
5. 激活（挂载）新 APEX。
6. 将 APEX 重新加载到 init（重启服务，重新读取 init 脚本）。

```cpp
// Source: system/apex/apexd/apexd.cpp (rebootless update, simplified)

// 1. Unload from init
OR_RETURN(UnloadApexFromInit(module_name));

// Scope guard: reload from init whether we succeed or fail
auto reload_apex = android::base::make_scope_guard([&]() {
    LoadApexFromInit(module_name);
});

// 2. Unmount currently active APEX
OR_RETURN(UnmountPackage(*cur_apex, /*deferred=*/true, ...));

// 3. Hard-link new APEX to /data/apex/active/
link(package_path.c_str(), target_file.c_str());

// 4. Activate new APEX
ActivatePackageImpl(*new_apex, loop::kFreeLoopId, new_id, false);
```

这对于仅包含配置数据或可以优雅重启其服务的模块特别有用。

### 54.2.12 全新 APEX 支持

Android 16（Baklava）引入了**全新 APEX** 的概念——即使设备上未预安装，也可以安装的 APEX。这允许 Google 通过 Play 更新向现有设备添加全新模块，并且它仍然是 Android 17 中向未工厂安装的设备推送新模块（如 `com.android.npumanager` 和 `com.android.webapp`，两者都受标志控制）的后备方案。

关键的基础设施文件：

```cpp
// Source: system/apex/apexd/apex_constants.h

static constexpr const char* kBrandNewApexPublicKeySuffix = ".avbpubkey";
static constexpr const char* kBrandNewApexBlocklistFileName = "blocklist.json";
static constexpr const char* kBrandNewApexConfigSystemDir =
    "/system/etc/brand_new_apex";
```

每个分区可以提供一个配置目录，包含：

- **公钥**（`.avbpubkey` 文件）——用于验证新 APEX 的可信密钥。
- **阻止列表**（`blocklist.json`）——不应安装的 APEX。

`ApexFileRepository` 处理全新 APEX 的验证：

```cpp
// Source: system/apex/apexd/apexd.cpp (AddPreinstalledData)

if (ApexFileRepository::IsBrandNewApexEnabled()) {
    instance.AddBrandNewApexCredentialAndBlocklist(
        gConfig->brand_new_apex_config_dirs);
}
```

### 54.2.13 预构建 APEX 和 Deapexer

除了从源代码构建 APEX，构建系统还支持**预构建 APEX**。当模块在单独的构建管道中构建，结果作为二进制文件检入树时，这种情况很常见：

```go
// Source: build/soong/apex/prebuilt.go

var (
    extractMatchingApex = pctx.StaticRule(
        "extractMatchingApex",
        blueprint.RuleParams{
            Command: `${extract_apks} -o "${out}" ` +
                `-allow-prereleased=${allow-prereleased} ` +
                `-sdk-version=${sdk-version} ` +
                `-skip-sdk-check=${skip-sdk-check} ` +
                `-abis=${abis} ` +
                `-screen-densities=all -extract-single ` +
                `${in}`,
        },
        "abis", "allow-prereleased", "sdk-version", "skip-sdk-check")
    decompressApex = pctx.StaticRule("decompressApex",
        blueprint.RuleParams{
            Command: `${deapexer} decompress ` +
                `--copy-if-uncompressed ` +
                `--input ${in} --output ${out}`,
        })
)
```

预构建 APEX 声明如下：

```
prebuilt_apex {
    name: "com.android.art",
    src: "com.android.art-arm64.apex",
    prefer: true,
}
```

当构建系统需要访问预构建 APEX 的内容时（例如，针对启动类路径片段的 JAR 文件进行编译），它使用 `deapexer` 工具提取内容：

```bash
# Extract all contents
$ deapexer extract com.android.art.apex output_dir/

# List contents
$ deapexer list com.android.art.apex

# Get APEX info (name, version)
$ deapexer info com.android.art.apex
```

`deapexer` 工具在底层理解 APEX 格式：它打开 ZIP，找到载荷镜像，挂载或读取它（对于 ext4 使用 `debugfs`，对于 erofs 使用 `fsck.erofs`），并提取文件。

这种双向流程——用 `apexer` 构建 APEX，用 `deapexer` 分解它们——支持模块化开发工作流，其中不同团队可以在不同模块上工作，并通过预构建的工件集成。

```mermaid
flowchart LR
    subgraph "Module Team A"
        SRC_A["Source code"] --> BUILD_A["Build APEX"]
        BUILD_A --> APEX_A["com.android.art.apex"]
    end

    subgraph "Integration Build"
        APEX_A --> DEAPEX["deapexer extract"]
        DEAPEX --> JARS["bootclasspath JARs"]
        DEAPEX --> LIBS["native stubs"]
        JARS --> COMPILE["Compile other modules"]
        LIBS --> COMPILE
    end
```

### 54.2.14 APEX 变异和变体

Soong 构建系统为 APEX 中包含的所有模块创建特定于 APEX 的变体。这由 `apexTransitionMutator` 处理：

```go
// Source: build/soong/apex/apex.go

func RegisterPostDepsMutators(ctx android.RegisterMutatorsContext) {
    ctx.BottomUp("apex_unique", apexUniqueVariationsMutator)
    ctx.BottomUp("mark_platform_availability",
        markPlatformAvailability)
    ctx.InfoBasedTransition("apex",
        android.NewGenericTransitionMutatorAdapter(
            &apexTransitionMutator{}))
}
```

该变异器为每个库创建单独的构建变体：一个用于平台，一个用于包含它的每个 APEX。APEX 变体可能具有不同的编译标志，特别是：

- 不同的 `min_sdk_version` 限制。
- 不同的符号可见性（对于可更新模块中的 NDK 合规性）。
- 不同的链接行为（对于 DCLA 的静态 vs 动态）。

例如，`libc++` 可能有：

- 链接到系统 `libc` 的**平台变体**。
- 为 `min_sdk_version: 30` 编译的 **com.android.tethering 变体**。
- 为 `min_sdk_version: 31` 编译的 **com.android.art 变体**。

### 54.2.15 设备上的 APEX 目录布局

当 APEX 被激活时，其内容在 `/apex/` 下可见：

```
/apex/
+-- apex-info-list.xml           # Metadata about all activated APEXes
+-- com.android.sdkext/          # Active (latest) version
|   +-- bin/
|   |   +-- derive_classpath
|   |   +-- derive_sdk
|   +-- etc/
|   |   +-- sdkinfo.pb
|   |   +-- extensions_db
|   +-- javalib/
|       +-- framework-sdkextensions.jar
+-- com.android.sdkext@370090000/ # Versioned mount point
+-- com.android.tethering/
+-- com.android.permission/
+-- ...
```

带版本的挂载点（`@<version>`）保留了实际挂载的文件系统。不带版本的路径（`/apex/com.android.sdkext/`）是指向最高版本挂载点的绑定挂载。

### 54.2.16 APEX 分区位置

APEX 文件可以预安装在多个分区上：

```cpp
// Source: system/apex/apexd/apex_constants.h

static constexpr const char* kApexPackageSystemDir = "/system/apex";
static constexpr const char* kApexPackageSystemExtDir = "/system_ext/apex";
static constexpr const char* kApexPackageProductDir = "/product/apex";
static constexpr const char* kApexPackageVendorDir = "/vendor/apex";
static constexpr const char* kApexPackageOdmDir = "/odm/apex";
```

更新的 APEX（来自 Google Play 或 `adb install`）存储在：

```cpp
// Source: system/apex/apexd/apex_constants.h

static constexpr const char* kActiveApexPackagesDataDir = "/data/apex/active";
static constexpr const char* kApexBackupDir = "/data/apex/backup";
```

`ApexFileRepository` 类（`system/apex/apexd/apex_file_repository.h`）管理预安装和更新 APEX 之间的映射：

```cpp
// Source: system/apex/apexd/apex_file_repository.h

class ApexFileRepository final {
 public:
    static ApexFileRepository& GetInstance();

    // Populate from pre-installed directories
    android::base::Result<void> AddPreInstalledApex(
        const std::unordered_map<ApexPartition, std::string>&
            partition_to_prebuilt_dirs);

    // Query methods
    bool IsPreInstalledApex(const ApexFile& apex) const;
    bool IsDecompressedApex(const ApexFile& apex) const;
    bool IsBlockApex(const ApexFile& apex) const;
};
```

### 54.2.17 回滚与安全性

如果更新的 APEX 激活失败，apexd 支持回滚：

1. **备份**：在暂存之前，`BackupActiveApexes()` 将当前活动的 APEX 复制到 `/data/apex/backup/`。
2. **验证**：`VerifyPackagesStagedInstall()` 在任何激活之前验证签名和兼容性。
3. **检查点**：在支持文件系统检查点的设备上（通过 vold），可以回滚整个 `/data` 状态。
4. **失败时恢复**：如果触发了 `reboot_on_failure`，下一次启动将跳过失败的更新并使用预安装版本。

```cpp
// Source: system/apex/apexd/apexd.cpp (SubmitStagedSession)

OR_RETURN(BackupActiveApexes());
auto ret = OR_RETURN(
    OpenApexFilesInSessionDirs(session_id, child_session_ids));
auto result = OR_RETURN(VerifyPackagesStagedInstall(ret));
```

---
## 54.3  模块目录（Module Catalog）

AOSP 中的 `packages/modules/` 目录包含所有主线（Mainline）模块的源代码。每个模块通常生成一个或多个 APEX 包。

### 54.3.1  完整模块清单

下表列出了截至 Android 17 时 `packages/modules/` 中的每个模块目录及其 APEX 包名、该模块变为可更新的 Android 版本，以及其所提供功能的摘要。并非每个目录都能生成 APEX：有些是 APK，有些是纯代码位置，而 Android 17 新增的模块（`NpuManager`、`WebApp`、`WebViewBootstrap`）则受版本标志控制。

| # | 模块目录 | APEX 名称 | 起始版本 | 描述 |
|---|-----------------|-----------|--------|-------------|
| 1 | `AdServices` | `com.android.adservices` | T (13) | 隐私沙盒：Topics、Attribution、FLEDGE |
| 2 | `AppSearch` | `com.android.appsearch` | T (13) | 设备端结构化搜索索引引擎 |
| 3 | `ArtPrebuilt` | `com.android.art` | S (12) | Android 运行时（ART）、DEX 编译器、核心库 |
| 4 | `Bluetooth` | `com.android.bt` | B (16) | 蓝牙协议栈（Gabeldorsche / Fluoride） |
| 5 | `CaptivePortalLogin` | *（Connectivity 中的 APK）* | R (11) | 强制门户检测及登录 UI |
| 6 | `CellBroadcastService` | `com.android.cellbroadcast` | R (11) | 紧急警报消息处理（CMAS/ETWS） |
| 7 | `ConfigInfrastructure` | `com.android.configinfrastructure` | U (14) | 设备配置框架（`DeviceConfig`） |
| 8 | `Connectivity` | `com.android.tethering` | R (11) | 网络共享、连接性、Cronet HTTP 协议栈 |
| 9 | `CrashRecovery` | `com.android.crashrecovery` | V (15) | 系统崩溃检测与恢复 |
| 10 | `DeviceLock` | `com.android.devicelock` | U (14) | 设备金融/锁定框架 |
| 11 | `DnsResolver` | `com.android.resolv` | Q (10) | DNS 解析（DNS-over-TLS、私有 DNS） |
| 12 | `ExtServices` | `com.android.extservices` | R (11) | 扩展服务（通知排序、自动填充） |
| 13 | `GenericBootstrappingArchitecture` | *（APK：`GbaService`）* | C (17) | GBA（Generic Bootstrapping Architecture）运营商认证服务 |
| 14 | `GeoTZ` | `com.android.geotz` | S (12) | 基于地理位置的时区检测 |
| 15 | `Gki` | `com.android.gki.*` | S (12) | 通用内核映像（Generic Kernel Image）支持模块 |
| 16 | `HealthFitness` | `com.android.healthfitness` | U (14) | Health Connect：健康/健身数据平台 |
| 17 | `IPsec` | `com.android.ipsec` | R (11) | IKEv2/IPsec VPN 框架 |
| 18 | `ImsMedia` | *（Telephony 中）* | T (13) | 用于 VoLTE/VoNR 的 IMS 媒体处理 |
| 19 | `ImsStack` | *（代码位置，非 APEX）* | -- | IMS 协议栈库（Java + 原生），非 APEX |
| 20 | `IntentResolver` | *（APK）* | T (13) | 选择器/意图解析 UI |
| 21 | `Media` | `com.android.media` / `com.android.media.swcodec` | Q (10) | 媒体框架、软件编解码器 |
| 22 | `ModuleMetadata` | *（APK）* | Q (10) | 模块元数据提供者 |
| 23 | `NetworkStack` | *（可更新 APK）* | Q (10) | 网络连接评估、DHCP 客户端 |
| 24 | `NeuralNetworks` | `com.android.neuralnetworks` | R (11) | NNAPI 运行时与 HAL |
| 25 | `Nfc` | `com.android.nfcservices` | B (16) | NFC 协议栈与服务 |
| 26 | `NpuManager` | `com.android.npumanager` | C (17) | NPU 访问仲裁（标志控制，`min_sdk 36`） |
| 27 | `OnDevicePersonalization` | `com.android.ondevicepersonalization` | T (13) | 设备端机器学习个性化框架 |
| 28 | `Permission` | `com.android.permission` | R (11) | 权限控制器、角色管理器、SafetyCenter |
| 29 | `Profiling` | `com.android.profiling` | V (15) | 系统性能分析基础设施 |
| 30 | `RemoteKeyProvisioning` | `com.android.rkpd` | U (14) | 远程密钥配置（用于 KeyStore） |
| 31 | `RuntimeI18n` | `com.android.i18n` | Q (10) | ICU 国际化库 |
| 32 | `Scheduling` | `com.android.scheduling` | S (12) | 作业调度基础设施 |
| 33 | `SdkExtensions` | `com.android.sdkext` | R (11) | SDK 扩展版本管理 |
| 34 | `StatsD` | `com.android.os.statsd` | R (11) | 指标收集守护进程 |
| 35 | `Telecom` | `com.android.telecom` | V (15) | 电信呼叫管理框架 |
| 36 | `Telephony` | `com.android.telephonycore` | U (14) | 电话核心（呼叫/SMS 框架、RIL 相关） |
| 37 | `ThreadNetwork` | `com.android.threadnetwork` | V (15) | Thread / Matter 智能家居网络 |
| 38 | `UprobeStats` | `com.android.uprobestats` | B (16) | 基于 eBPF 的 uprobe 统计收集 |
| 39 | `Uwb` | `com.android.uwb` | T (13) | 超宽带测距框架 |
| 40 | `Virtualization` | `com.android.virt` | T (13) | Android 虚拟化框架（pKVM、Microdroid） |
| 41 | `WebApp` | `com.android.webapp` | C (17) | 渐进式 Web 应用（PWA）安装/管理（标志控制） |
| 42 | `WebViewBootstrap` | `com.android.webview.bootstrap` | V (15) | 空白引导 APEX，预留 WebView 挂载点 |
| 43 | `Wifi` | `com.android.wifi` | R (11) | Wi-Fi 框架与服务 |
| 44 | `adb` | `com.android.adbd` | R (11) | Android 调试桥守护进程 |
| 45 | `desktop` | *（代码位置）* | V (15) | 桌面窗口化服务能力代码 |

关于此表中 Android 17 特有内容的一些说明：

- **`com.android.telephonycore`** 是 Android 17 中唯一的电话 APEX。本章早期草稿中曾提及一个单独的 `com.android.telephonymodules`；现在 `packages/modules/Telephony/apex/Android.bp` 定义了一个单一的 `com.android.telephonycore` APEX，其中包含 `com.android.telephony-*` 类路径片段。
- **`NpuManager`** 和 **`WebApp`** 是真正新增的 Android 17 模块。两者都受版本标志控制（`RELEASE_NPUMANAGER_MODULE`、`RELEASE_WEBAPP_MODULE`），并继承 `b-launched-apex-module` 默认值（`min_sdk_version: "36"`）。`NpuManager` 在第 53 章（NPU 管理器）中单独介绍；`WebApp` 与包管理器交互（第 26 章）。
- **`ImsStack`** 是一个代码位置（Java、原生库、标志），但本身不生成 APEX；其输出由电话协议栈使用。
- **`GenericBootstrappingArchitecture`** 发布了一个名为 `GbaService` 的 `android_app`，而不是 APEX。

除了 `packages/modules/`，树中的其他位置也定义了几个 APEX 模块：

| APEX 名称 | 源代码位置 | 描述 |
|-----------|----------------|-------------|
| `com.android.media` | `frameworks/av/apex/` | 媒体框架（提取器、编解码器） |
| `com.android.media.swcodec` | `frameworks/av/apex/` | 软件编解码器进程 |
| `com.android.conscrypt` | `external/conscrypt/` | TLS/SSL 提供者（BoringSSL 包装器） |
| `com.android.mediaprovider` | `packages/providers/MediaProvider/` | MediaStore 内容提供者 |
| `com.android.tzdata` | `system/timezone/` | 时区数据 |

### 54.3.2  按内容类型分类的模块

主线（Mainline）模块可根据其主要包含的内容进行分类：

**以原生为主的模块**（主要是 C/C++ 共享库和二进制文件）：

| 模块 | APEX 名称 | 关键原生组件 |
|--------|-----------|----------------------|
| DnsResolver | `com.android.resolv` | `libnetd_resolv.so` |
| NeuralNetworks | `com.android.neuralnetworks` | NNAPI 运行时、HAL 客户端 |
| adb | `com.android.adbd` | `adbd` 二进制文件 |
| RuntimeI18n | `com.android.i18n` | ICU 库 |

**以 Java 为主的模块**（主要是 JAR 文件，包含启动类路径/系统服务器贡献）：

| 模块 | APEX 名称 | 关键 Java 组件 |
|--------|-----------|-------------------|
| Permission | `com.android.permission` | `framework-permission.jar`、PermissionController 应用 |
| AppSearch | `com.android.appsearch` | `framework-appsearch.jar`、`service-appsearch.jar` |
| SdkExtensions | `com.android.sdkext` | `framework-sdkextensions.jar` |
| AdServices | `com.android.adservices` | 隐私沙盒 Java 框架 |
| ConfigInfrastructure | `com.android.configinfrastructure` | `framework-configinfrastructure.jar` |

**混合模块**（同时包含原生和 Java 组件）：

| 模块 | APEX 名称 | 关键混合组件 |
|--------|-----------|---------------------|
| Connectivity | `com.android.tethering` | `framework-connectivity.jar` + `libnetd_updatable.so` |
| Media | `com.android.media` | `framework-media.jar` + 媒体提取器（原生） |
| Wifi | `com.android.wifi` | `framework-wifi.jar` + 原生 HAL 桥接 |
| Bluetooth | `com.android.bt` | `framework-bluetooth.jar` + 原生协议栈 |
| Telephony | `com.android.telephonycore` | `framework-telephony.jar` + RIL 组件 |
| Virtualization | `com.android.virt` | VirtualizationService + 原生虚拟机管理程序支持 |

**纯数据模块**（配置/数据，`noCode: true`）：

| 模块 | APEX 名称 | 内容 |
|--------|-----------|---------|
| GeoTZ | `com.android.geotz` | 地理位置时区数据库 |
| tzdata | `com.android.tzdata` | IANA 时区数据 |

### 54.3.3  模块架构图

```mermaid
graph TB
    subgraph "Google Play System Updates"
        GP[Google Play Infrastructure]
    end

    subgraph "Mainline Modules (APEX)"
        direction LR
        subgraph "Networking"
            CONN["com.android.tethering<br/>Connectivity"]
            DNS["com.android.resolv<br/>DNS Resolver"]
            NET[NetworkStack]
            WIFI["com.android.wifi<br/>Wi-Fi"]
            NFC["com.android.nfcservices<br/>NFC"]
            UWB["com.android.uwb<br/>UWB"]
            THR["com.android.threadnetwork<br/>Thread"]
        end
        subgraph "Security & Privacy"
            PERM["com.android.permission<br/>Permission"]
            CONSCRYPT["com.android.conscrypt<br/>TLS/SSL"]
            IPSEC["com.android.ipsec<br/>IPsec"]
            ADS["com.android.adservices<br/>Ad Services"]
            RKP["com.android.rkpd<br/>Remote Key"]
        end
        subgraph "Runtime & Core"
            ART["com.android.art<br/>ART Runtime"]
            I18N["com.android.i18n<br/>ICU"]
            SDKEXT["com.android.sdkext<br/>SDK Extensions"]
            STATSD["com.android.os.statsd<br/>StatsD"]
        end
        subgraph "Media & ML"
            MEDIA["com.android.media<br/>Media"]
            SWCODEC["com.android.media.swcodec<br/>SW Codecs"]
            NNAPI["com.android.neuralnetworks<br/>Neural Networks"]
        end
        subgraph "Telephony"
            TCORE["com.android.telephonycore<br/>Telephony"]
            TELECOM["com.android.telecom<br/>Telecom"]
        end
    end

    GP --> CONN
    GP --> ART
    GP --> PERM
    GP --> MEDIA
    GP --> TCORE

    subgraph "apexd"
        APEXD[APEX Daemon]
    end

    APEXD --> |"mount /apex/..."| CONN
    APEXD --> |"mount /apex/..."| ART
    APEXD --> |"mount /apex/..."| PERM
```

### 54.3.4  深入剖析：Connectivity 模块

Connectivity 模块（`com.android.tethering`）是最复杂的主线（Mainline）模块之一。尽管其 APEX 名称中有“tethering”，但它实际上包含了整个连接性协议栈：

```
// Source: packages/modules/Connectivity/Tethering/apex/Android.bp

apex {
    name: "com.android.tethering",
    defaults: [
        "ConnectivityApexDefaults",
        "CronetInTetheringApexDefaults",
        "r-launched-apex-module",
    ],
    compile_multilib: "both",
    bootclasspath_fragments: [
        "com.android.tethering-bootclasspath-fragment",
    ],
    systemserverclasspath_fragments: [
        "com.android.tethering-systemserverclasspath-fragment",
    ],
    multilib: {
        first: {
            jni_libs: [
                "libservice-connectivity",
                "libservice-thread-jni",
                ...
            ],
            native_shared_libs: [
                "libcom.android.tethering.dns_helper",
                "libcom.android.tethering.connectivity_native",
                "libnetd_updatable",
            ],
        },
    },
}
```

该模块中的关键组件：

- **网络共享服务**：USB、Wi-Fi、蓝牙和以太网网络共享
- **连接性服务片段**：`framework-connectivity` 和 `service-connectivity`
- **Cronet**：Google 的 HTTP 协议栈（可选择捆绑）
- **clatd**：CLAT NAT64 转换器（原生二进制文件）
- **Thread Network**：IEEE 802.15.4 Thread 支持（JNI 库）

### 54.3.5  深入剖析：Permission 模块

Permission 模块管理运行时权限子系统：

```
// Source: packages/modules/Permission/Android.bp

apex {
    name: "com.android.permission",
    defaults: ["com.android.permission-defaults"],
    manifest: "apex_manifest.json",
}

apex_defaults {
    name: "com.android.permission-defaults",
    defaults: ["r-launched-apex-module"],
    // Indicates that pre-installed version can be compressed.
    // Actual compression is per-device.
    ...
}
```

此模块包含：

- **PermissionController**：管理系统权限授予的系统应用
- **角色管理器**：声明和分配默认应用的系统
- **SafetyCenter**：统一的安全与隐私仪表盘（Android 13+）

### 54.3.6  深入剖析：Virtualization 模块

Virtualization 模块（`com.android.virt`）因其条件构建配置而值得注意：

```
// Source: packages/modules/Virtualization/apex/Android.bp

virt_apex {
    name: "com.android.virt",
    soong_config_variables: {
        avf_enabled: {
            defaults: ["com.android.virt_avf_enabled"],
            conditions_default: {
                defaults: ["com.android.virt_avf_disabled"],
            },
        },
    },
}

apex_defaults {
    name: "com.android.virt_common",
    updatable: false,
    future_updatable: false,
    platform_apis: true,  // Can use non-public APIs
    ...
}
```

与大多数主线（Mainline）模块不同，Virtualization APEX 目前明确**不可更新**（`updatable: false`），并且使用 `platform_apis: true` 来访问内部平台 API。它包含 pKVM（受保护 KVM）虚拟机管理程序支持、Microdroid 文件系统映像以及 VirtualizationService。

### 54.3.7  深入剖析：StatsD 模块

StatsD 模块（`com.android.os.statsd`）是指标收集守护进程：

```
// Source: packages/modules/StatsD/apex/Android.bp

apex {
    name: "com.android.os.statsd",
    defaults: ["com.android.os.statsd-defaults"],
    manifest: "apex_manifest.json",
}

apex_defaults {
    name: "com.android.os.statsd-defaults",
    defaults: ["r-launched-apex-module"],
    ...
}
```

StatsD 负责：

- 收集系统指标（CPU、内存、电池、网络统计）。
- 处理来自应用和系统服务的指标订阅。
- 提供 `android.app.StatsManager` API。
- 将指标转发到服务器端分析管道。

它在 R（Android 11）中启动意义重大，因为它将核心平台服务移入主线（Mainline）模块，使 Google 能够修复指标收集错误并添加新的原子定义，而无需完整的平台 OTA。

### 54.3.8  深入剖析：DnsResolver 模块

DNS 解析器是 Android 10 中最早的主线（Mainline）模块之一：

```
// Source: packages/modules/DnsResolver/apex/Android.bp

apex {
    name: "com.android.resolv",
    manifest: "manifest.json",
    multilib: { ... },
}
```

此模块包含 `libnetd_resolv.so`，这是处理设备上所有 DNS 解析的原生库。可通过主线（Mainline）更新的关键功能：

- DNS-over-TLS（DoT）支持。
- DNS-over-HTTPS（DoH）支持。
- 私有 DNS 配置。
- DNS 缓存中毒漏洞的修复。

作为一个纯原生模块（无 Java 代码），`com.android.resolv` 是结构较简单的 APEX 之一——它仅包含共享库，没有启动类路径片段。

### 54.3.9  深入剖析：Profiling 模块

Profiling 模块在 Baklava 中推出，展示了具有条件启用功能的现代模块定义：

```
// Source: packages/modules/Profiling/apex/Android.bp

apex {
    enabled: select(
        release_flag("RELEASE_PACKAGE_PROFILING_MODULE"), {
            true: true,
            false: false,
        }),

    name: "com.android.profiling",
    manifest: "manifest.json",
    key: "com.android.profiling.key",
    certificate: ":com.android.profiling.certificate",
    defaults: ["b-launched-apex-module"],

    binaries: ["trace_redactor"],

    bootclasspath_fragments: [
        "com.android.profiling-bootclasspath-fragment"
    ],
    systemserverclasspath_fragments: [
        "com.android.profiling-systemserverclasspath-fragment"
    ],
}
```

值得注意的方面：

- **条件构建**：使用 `select(release_flag(...))` 根据版本标志启用/禁用，从而使该模块可以从某些构建配置中排除。
- **原生二进制文件**：包含 `trace_redactor`，一个用于从系统跟踪中删除个人身份信息（PII）的工具。
- **两个类路径片段**：同时贡献给启动类路径和系统服务器类路径。
- **B 版启动**：使用 `b-launched-apex-module` 默认值，即 `min_sdk_version: "36"`。

### 54.3.10  深入剖析：adb 模块

ADB 守护进程模块因其使用了 DCLA（动态公共库 APEX，Dynamic Common Lib APEX）而值得注意：

```
// Source: packages/modules/adb/apex/Android.bp

apex {
    name: "com.android.adbd",
    defaults: [
        "com.android.adbd-defaults",
        "r-launched-dcla-enabled-apex-module",
    ],
    ...
}
```

通过使用 DCLA，adb APEX 可以与其他 APEX 共享公共库（如 `libc++`），而无需捆绑自己的副本，从而减少设备上的总存储占用。

### 54.3.11  跨版本的模块生命周期

下图显示了主线（Mainline）模块数量随 Android 版本增长的情况：

```mermaid
gantt
    title Mainline Module Introduction Timeline
    dateFormat YYYY
    axisFormat %Y

    section Q (Android 10)
    DnsResolver, Media, I18n, NetworkStack : 2019, 1y

    section R (Android 11)
    Permission, Wifi, StatsD, IPsec, ExtServices : 2020, 1y
    Connectivity, adb, NeuralNetworks, CellBroadcast : 2020, 1y

    section S (Android 12)
    ART Runtime, GeoTZ, Scheduling, SdkExtensions : 2021, 1y

    section T (Android 13)
    AdServices, AppSearch, Uwb, OnDevicePersonalization : 2022, 1y
    Virtualization, IntentResolver : 2022, 1y

    section U (Android 14)
    ConfigInfrastructure, HealthFitness : 2023, 1y
    DeviceLock, RemoteKeyProvisioning, Telephony : 2023, 1y

    section V (Android 15)
    Telecom, ThreadNetwork, Profiling, CrashRecovery : 2024, 1y

    section B (Android 16)
    Bluetooth, Nfc, UprobeStats : 2025, 1y

    section C (Android 17)
    NpuManager, WebApp : 2026, 1y
```

### 54.3.12  深入剖析：Media 模块

Media 模块分布在 `frameworks/av/apex/` 中定义的两个 APEX 上：

```
// Source: frameworks/av/apex/Android.bp

apex {
    name: "com.android.media",
    manifest: "manifest.json",
    defaults: ["com.android.media-defaults"],
    ...
}

apex {
    name: "com.android.media.swcodec",
    manifest: "manifest_codec.json",
    defaults: ["com.android.media.swcodec-defaults"],
    ...
}
```

- `com.android.media` —— 主媒体 APEX，包含提取器、媒体框架服务和 `framework-media.jar`。
- `com.android.media.swcodec` —— 用于软件编解码器的单独进程（通过 `mediaswcodec` 服务进行安全隔离）。

这种分离是一种安全措施：软件编解码器错误（通常由不可信媒体文件触发）被限制在单独的沙盒进程中。
## 54.4  SDK 扩展（SDK Extensions）

### 54.4.1  问题：运行时的 API 可用性

主线模块（Mainline modules）独立于平台进行更新。这意味着运行 Android 12（S）的设备可能包含 R 时代的模块，也可能包含更新的模块。应用如何知道哪些 API 实际可用？

传统的 `Build.VERSION.SDK_INT` 检查会告诉你*平台*版本，但对*模块*版本却只字未提。**SDK 扩展（SDK Extensions）** 机制填补了这一空白。

### 54.4.2  工作原理

每个 Android 版本都定义了一个**扩展版本（extension version）**——一个整数，当该"列车"中的模块一起更新时，该整数随之递增。该版本在启动时由 `derive_sdk` 二进制文件推导得出，它会检查已安装模块的实际版本。

`derive_sdk` 的处理过程：

1. 从每个挂载的 APEX（位于 `/apex/<name>/etc/sdkinfo.pb`）读取 `sdkinfo.pb`。
2. 读取 `extensions_db`（一个版本要求的 protobuf 数据库）。
3. 对于每个扩展（R、S、T、U、V、B、C、ad_services），计算满足所有模块要求的最高版本。

4. 设置系统属性：`build.version.extensions.r`、`.s`、`.t`、...、`.c`。

```cpp
// Source: packages/modules/SdkExtensions/derive_sdk/derive_sdk.cpp

static const std::unordered_map<std::string, SdkModule> kApexNameToModule = {
    {"com.android.adservices", SdkModule::AD_SERVICES},
    {"com.android.appsearch", SdkModule::APPSEARCH},
    {"com.android.art", SdkModule::ART},
    {"com.android.configinfrastructure", SdkModule::CONFIG_INFRASTRUCTURE},
    {"com.android.conscrypt", SdkModule::CONSCRYPT},
    {"com.android.extservices", SdkModule::EXT_SERVICES},
    {"com.android.healthfitness", SdkModule::HEALTH_FITNESS},
    {"com.android.ipsec", SdkModule::IPSEC},
    {"com.android.media", SdkModule::MEDIA},
    {"com.android.mediaprovider", SdkModule::MEDIA_PROVIDER},
    {"com.android.neuralnetworks", SdkModule::NEURAL_NETWORKS},
    {"com.android.ondevicepersonalization", SdkModule::ON_DEVICE_PERSONALIZATION},
    {"com.android.permission", SdkModule::PERMISSIONS},
    {"com.android.scheduling", SdkModule::SCHEDULING},
    {"com.android.sdkext", SdkModule::SDK_EXTENSIONS},
    {"com.android.os.statsd", SdkModule::STATSD},
    {"com.android.tethering", SdkModule::TETHERING},
};
```

每个扩展列车都与一组模块关联：

```cpp
// Source: packages/modules/SdkExtensions/derive_sdk/derive_sdk.cpp

static const std::unordered_set<SdkModule> kRModules = {
    SdkModule::CONSCRYPT,      SdkModule::EXT_SERVICES,
    SdkModule::IPSEC,          SdkModule::MEDIA,
    SdkModule::MEDIA_PROVIDER, SdkModule::PERMISSIONS,
    SdkModule::SDK_EXTENSIONS, SdkModule::STATSD,
    SdkModule::TETHERING,
};

static const std::unordered_set<SdkModule> kSModules = {
    SdkModule::ART, SdkModule::SCHEDULING
};

static const std::unordered_set<SdkModule> kTModules = {
    SdkModule::AD_SERVICES, SdkModule::APPSEARCH,
    SdkModule::ON_DEVICE_PERSONALIZATION
};

static const std::unordered_set<SdkModule> kUModules = {
    SdkModule::CONFIG_INFRASTRUCTURE, SdkModule::HEALTH_FITNESS
};

static const std::unordered_set<SdkModule> kVModules = {};

static const std::unordered_set<SdkModule> kBModules = {SdkModule::NEURAL_NETWORKS};

static const std::unordered_set<SdkModule> kCModules = {};
```

Android 17 为新的「C」扩展列车添加了 `kCModules` 集合。目前它是空的：C 轴的存在是为了让*未来*的模块更新可以声明针对「Android 17 及以上版本」的 API，但目前还没有模块自行推动 C 扩展。同样的模式也适用于 V（`kVModules` 过去是、现在仍然是空的）。

### 54.4.3  版本推导算法

`GetSdkLevel` 函数确定满足所有要求的最高扩展版本：

```cpp
// Source: packages/modules/SdkExtensions/derive_sdk/derive_sdk.cpp

int GetSdkLevel(const ExtensionDatabase& db,
                const std::unordered_set<SdkModule>& relevant_modules,
                const std::unordered_map<SdkModule, int>& module_versions) {
  int max = 0;
  for (const auto& ext_version : db.versions()) {
    if (ext_version.version() > max &&
        VersionRequirementsMet(ext_version, relevant_modules,
                               module_versions)) {
      max = ext_version.version();
    }
  }
  return max;
}
```

而 `VersionRequirementsMet` 则逐个检查每个模块：

```cpp
// Source: packages/modules/SdkExtensions/derive_sdk/derive_sdk.cpp

bool VersionRequirementsMet(
    const ExtensionVersion& ext_version,
    const std::unordered_set<SdkModule>& relevant_modules,
    const std::unordered_map<SdkModule, int>& module_versions) {
  for (const auto& requirement : ext_version.requirements()) {
    if (relevant_modules.find(requirement.module()) ==
        relevant_modules.end())
      continue;

    auto version = module_versions.find(requirement.module());
    if (version == module_versions.end()) return false;
    if (version->second < requirement.version().version())
      return false;
  }
  return true;
}
```

算法：对于每个扩展级别（R、S、T、…），遍历数据库中所有定义的版本。对于每个版本号，检查每个必需模块是否满足最低版本阈值。通过的最高版本号即为扩展级别。

```mermaid
flowchart TD
    A["derive_sdk starts at boot"] --> B["Read sdkinfo.pb from
    each /apex/*/etc/sdkinfo.pb"]
    B --> C["Build module_versions map:
    {CONSCRYPT: 12, MEDIA: 8, ...}"]
    C --> D["Read extensions_db
    (version requirements database)"]
    D --> E["For each extension (R, S, T, ...)"]
    E --> F["For each version in db.versions()"]
    F --> G{"All required modules
    meet minimum version?"}
    G -->|Yes| H["Track as candidate max"]
    G -->|No| I["Skip this version"]
    H --> F
    I --> F
    F --> J["Set property:
    build.version.extensions.r = max"]
    J --> E
```

### 54.4.4  Java API：SdkExtensions 类

应用通过 `android.os.ext.SdkExtensions` 查询扩展版本：

```java
// Source: packages/modules/SdkExtensions/java/android/os/ext/SdkExtensions.java

public class SdkExtensions {
    public static final int AD_SERVICES = 1_000_000;

    private static final int R_EXTENSION_INT;
    private static final int S_EXTENSION_INT;
    private static final int T_EXTENSION_INT;
    private static final int U_EXTENSION_INT;
    private static final int V_EXTENSION_INT;
    private static final int B_EXTENSION_INT;
    private static final int C_EXTENSION_INT;          // Android 17
    private static final int AD_SERVICES_EXTENSION_INT;

    static {
        R_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.r", 0);
        S_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.s", 0);
        T_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.t", 0);
        U_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.u", 0);
        V_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.v", 0);
        B_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.b", 0);
        C_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.c", 0);
        AD_SERVICES_EXTENSION_INT = SystemProperties.getInt(
            "build.version.extensions.ad_services", 0);
    }

    /**
     * Return the version of the specified extensions.
     *
     * Example:
     *   if (getExtensionVersion(VERSION_CODES.R) >= 3) {
     *       // Safely use API available since R extensions version 3
     *   }
     */
    public static int getExtensionVersion(@Extension int extension) {
        if (extension < VERSION_CODES.R) {
            throw new IllegalArgumentException(
                "not a valid extension: " + extension);
        }
        if (extension == VERSION_CODES.R) return R_EXTENSION_INT;
        if (extension == VERSION_CODES.S) return S_EXTENSION_INT;
        if (extension == VERSION_CODES.TIRAMISU) return T_EXTENSION_INT;
        if (extension == VERSION_CODES.UPSIDE_DOWN_CAKE) return U_EXTENSION_INT;
        if (extension == VERSION_CODES.VANILLA_ICE_CREAM) return V_EXTENSION_INT;
        if (extension == VERSION_CODES.BAKLAVA) return B_EXTENSION_INT;
        if (extension == VERSION_CODES.CINNAMON_BUN) return C_EXTENSION_INT;
        if (extension == AD_SERVICES) return AD_SERVICES_EXTENSION_INT;
        return 0;
    }

    public static Map<Integer, Integer> getAllExtensionVersions() {
        return ALL_EXTENSION_INTS;
    }
}
```

### 54.4.5  在应用代码中使用扩展版本

应用开发者的典型模式：

```java
import android.os.Build;
import android.os.ext.SdkExtensions;

// Check if a T-extensions API (added in extension version 5) is available
if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
    SdkExtensions.getExtensionVersion(Build.VERSION_CODES.TIRAMISU) >= 5) {
    // Safe to use the API
    useNewTiramisuApi();
}
```

`@RequiresExtension` 注解（来自 AndroidX）使这一过程更加符合人体工程学：

```java
@RequiresExtension(extension = Build.VERSION_CODES.TIRAMISU, version = 5)
public void useNewTiramisuApi() {
    // ...
}
```

### 54.4.6  实例：如何计算扩展版本

让我们通过一个具体示例来了解 `derive_sdk` 如何计算 R 扩展版本。

**输入**：`extensions_db` 包含以下（简化后的）条目：

```
version: 5
requirements:
  - module: CONSCRYPT,       min_version: 10
  - module: MEDIA,           min_version: 8
  - module: PERMISSIONS,     min_version: 12
  - module: TETHERING,       min_version: 6

version: 6
requirements:
  - module: CONSCRYPT,       min_version: 11
  - module: MEDIA,           min_version: 9
  - module: PERMISSIONS,     min_version: 14
  - module: TETHERING,       min_version: 7
```

**已安装的模块版本**（来自每个 APEX 的 `sdkinfo.pb`）：

```
CONSCRYPT: 12
MEDIA: 9
PERMISSIONS: 14
TETHERING: 6
```

**评估**：

对于版本 5：

- CONSCRYPT 12 >= 10 —— 通过
- MEDIA 9 >= 8 —— 通过
- PERMISSIONS 14 >= 12 —— 通过
- TETHERING 6 >= 6 —— 通过
- **全部满足：版本 5 是一个候选。**

对于版本 6：

- CONSCRYPT 12 >= 11 —— 通过
- MEDIA 9 >= 9 —— 通过
- PERMISSIONS 14 >= 14 —— 通过
- TETHERING 6 >= 7 —— **失败**（6 < 7）
- **并非全部满足：版本 6 被拒绝。**

**结果**：R 扩展版本 = 5。

TETHERING 模块版本 6 不满足扩展版本 6 的最低要求 7。如果 Google 推送一个连接性模块更新，将 TETHERING 提升到版本 7 或更高，那么在下一次重启时，R 扩展版本将自动前进到 6。

这种机制确保应用可以信任扩展版本检查：如果 `SdkExtensions.getExtensionVersion(R) >= 6`，那么 R 列车中的*所有*模块都达到或超过所需版本，并且 R 扩展 6 中引入的所有 API 都可用。

### 54.4.7  Ad Services 扩展

Ad Services 扩展是一个特例：它有自己独立的扩展轨道（`AD_SERVICES = 1_000_000`），因为 Privacy Sandbox API 的演进节奏与平台扩展不同：

```java
// Source: packages/modules/SdkExtensions/java/android/os/ext/SdkExtensions.java

public static final int AD_SERVICES = 1_000_000;

// In the static initializer:
AD_SERVICES_EXTENSION_INT = SystemProperties.getInt(
    "build.version.extensions.ad_services", 0);

if (SdkLevel.isAtLeastT()) {
    extensions.put(AD_SERVICES, AD_SERVICES_EXTENSION_INT);
}
```

使用 Privacy Sandbox API 的应用会检查：

```java
if (SdkExtensions.getExtensionVersion(SdkExtensions.AD_SERVICES) >= 4) {
    // Safe to use Ad Services API from extension version 4
}
```

### 54.4.8  SdkExtensions APEX

SdkExtensions 模块本身被打包为一个 APEX：

```
// Source: packages/modules/SdkExtensions/Android.bp

apex {
    name: "com.android.sdkext",
    defaults: ["com.android.sdkext-defaults"],
    bootclasspath_fragments: [
        "com.android.sdkext-bootclasspath-fragment"
    ],
    binaries: [
        "derive_classpath",
        "derive_sdk",
    ],
    prebuilts: [
        "current_sdkinfo",
        "extensions_db",
    ],
    manifest: "manifest.json",
}
```

它捆绑了：

- `derive_sdk` —— 在启动时计算扩展版本的二进制文件。
- `derive_classpath` —— 根据已安装模块生成 DEX2OAT 启动类路径配置的二进制文件。

- `extensions_db` —— 版本要求的 protobuf 数据库。
- `framework-sdkextensions.jar` —— Java API（`SdkExtensions` 类）。

`extensions_db` 的源代码位于 `packages/modules/SdkExtensions/gen_sdk/extensions_db.textpb`。在 Android 17 中，最高定义的扩展是**版本 22**，此时大多数模块（ART、Conscrypt、Media、MediaProvider、Permissions、StatsD、Tethering、AppSearch、OnDevicePersonalization、ConfigInfrastructure、HealthFitness、NeuralNetworks 等）都被固定。有两个模块低于当前基线：`gen_sdk/gen_sdk.py` 在其 `skipped_modules` 集合中列出了 `AD_SERVICES` 和 `EXT_SERVICES`，将两者都保持在版本 20（AdServices 在 20 之后停止发行；ExtServices 在 20 之后不再需要）。

### 54.4.9  扩展版本生命周期

```mermaid
sequenceDiagram
    participant Boot as Boot Sequence
    participant DS as derive_sdk
    participant Props as System Properties
    participant App as Application

    Boot->>DS: Execute at boot (via .rc service)
    DS->>DS: Read /apex/*/etc/sdkinfo.pb
    DS->>DS: Read extensions_db
    DS->>DS: Compute version for each extension
    DS->>Props: Set build.version.extensions.r = 22
    DS->>Props: Set build.version.extensions.s = 22
    DS->>Props: Set build.version.extensions.t = 22
    DS->>Props: Set build.version.extensions.u = 22
    DS->>Props: Set build.version.extensions.v = 22
    DS->>Props: Set build.version.extensions.b = 22
    DS->>Props: Set build.version.extensions.c = 22
    Note over Props: Properties available system-wide
    App->>Props: SdkExtensions.getExtensionVersion(R)
    Props->>App: 22
```

---
## 54.5 模块边界（Module Boundaries）

Mainline 模块必须与平台及其他模块共存，同时维持严格的接口边界。本节解释有关模块内可以包含什么、不可以包含什么的规则。

### 54.5.1 `apex_available` 属性

每个想要包含在 APEX 中的库、二进制文件或应用都必须声明它对哪些 APEX 可用：

```go
// Source: build/soong/android/apex.go

type ApexProperties struct {
    // Availability of this module in APEXes. Only the listed APEXes
    // can contain this module.
    //
    // "//apex_available:anyapex" matches any APEX.
    // "//apex_available:platform" refers to non-APEX partitions.
    // Prefix pattern (com.foo.*) can match any APEX with that prefix.
    // Default is ["//apex_available:platform"].
    Apex_available []string
}
```

例如，一个应对平台和 Connectivity APEX 都可用的库会声明：

```
cc_library {
    name: "libnetutils",
    apex_available: [
        "//apex_available:platform",
        "com.android.tethering",
    ],
}
```

构建系统强制要求，除非模块的 `apex_available` 列表允许，否则不能将其包含在 APEX 中。这可以防止意外的依赖膨胀，并确保明确的所有权。

### 54.5.2 API 表面层级（API Surface Levels）

Mainline 模块通过精心定义的 API 表面与平台及其他模块交互。Soong 中的 `java_sdk_library` 模块类型会生成多个 API 作用域：

```go
// Source: build/soong/java/sdk_library.go

apiScopePublic = initApiScope(&apiScope{
    name: "public",
    sdkVersion: "current",
    kind: android.SdkPublic,
})

apiScopeSystem = initApiScope(&apiScope{
    name: "system",
    annotation: "android.annotation.SystemApi(
        client=android.annotation.SystemApi.Client.PRIVILEGED_APPS)",
    kind: android.SdkSystem,
})

apiScopeModuleLib = initApiScope(&apiScope{
    name: "module-lib",
    annotation: "android.annotation.SystemApi(
        client=android.annotation.SystemApi.Client.MODULE_LIBRARIES)",
    kind: android.SdkModule,
})

apiScopeSystemServer = initApiScope(&apiScope{
    name: "system-server",
    annotation: "android.annotation.SystemApi(
        client=android.annotation.SystemApi.Client.SYSTEM_SERVER)",
    kind: android.SdkSystemServer,
})
```

这些映射到五个不同的 API 表面：

| 表面 | 注解 (Annotation) | 谁可以使用 |
|---------|-----------|---------------|
| **公共 (Public)** | (无) | 任何应用（稳定、CTS 测试） |
| **系统 (System)** | `@SystemApi(PRIVILEGED_APPS)` | 特权应用和系统服务 |
| **模块库 (Module-lib)** | `@SystemApi(MODULE_LIBRARIES)` | 仅其他 Mainline 模块 |
| **系统服务器 (System-server)** | `@SystemApi(SYSTEM_SERVER)` | 仅系统服务器进程 |
| **测试 (Test)** | `@TestApi` | CTS 及其他测试套件 |

```mermaid
graph TB
    subgraph "API Surface Hierarchy"
        PUB["Public API<br/>(any app)"]
        SYS["System API<br/>(privileged apps)"]
        MOD["Module-lib API<br/>(other modules)"]
        SS["System-server API<br/>(system_server)"]
        TEST["Test API<br/>(CTS tests)"]

        PUB --> SYS
        SYS --> MOD
        SYS --> TEST
        SYS --> SS
        SS -.->|"can access"| MOD
    end
```

### 54.5.3 隐藏 API 执行（Hidden API Enforcement）

没有任何上述标记注解的 API 被视为 **隐藏 API（hidden APIs）**。Mainline 模块与普通应用一样受隐藏 API 执行规则的约束：

- 构建系统通过引导类路径（bootclasspath）片段定义中的 `hidden_api` 节来跟踪隐藏 API。
- 在运行时，`libnativeloader` 和 ART 根据调用模块的 API 级别强制执行访问限制。

引导类路径片段会声明它拥有哪些包以及它们的隐藏 API 标志：

```
bootclasspath_fragment {
    name: "com.android.permission-bootclasspath-fragment",
    contents: ["framework-permission"],
    apex_available: ["com.android.permission"],
    hidden_api: {
        split_packages: ["*"],
        // annotation flags, metadata, index files
    },
}
```

### 54.5.4 模块中可以包含什么

一个 Mainline 模块（APEX）可以包含：

| 内容类型 | 构建模块类型 | 属性 |
|-------------|------------------|----------|
| 原生共享库 | `cc_library` | `native_shared_libs` |
| 原生可执行文件 | `cc_binary` | `binaries` |
| JNI 库 | `cc_library` (带有 `is_jni: true`) | `jni_libs` |
| Java 库 | `java_library` | `java_libs` |
| 引导类路径片段 | `bootclasspath_fragment` | `bootclasspath_fragments` |
| 系统服务器类路径片段 | `systemserverclasspath_fragment` | `systemserverclasspath_fragments` |
| Android 应用 (APK) | `android_app` | `apps` |
| Shell 脚本 | `sh_binary` | `sh_binaries` |
| 配置文件 | `prebuilt_etc` | `prebuilts` |
| Rust 动态库 | `rust_library` | `rust_dyn_libs` |
| 文件系统镜像 | `android_filesystem` | `filesystems` |
| 运行时资源叠加 | `runtime_resource_overlay` | `rros` |
| 兼容性配置文件 | `platform_compat_config` | `compat_configs` |

### 54.5.5 模块中不能包含什么

并非所有内容都能模块化。适用以下约束：

1. **内核模块** —— 内核代码通过 GKI 更新，而非 APEX。
2. **HAL 实现** —— HAL 是供应商特定的；它们使用 VINTF 清单，不属于 Mainline（尽管存在供应商 APEX）。
3. **启动关键 init 脚本** —— 最早期 init 阶段必须在没有任何 APEX 挂载的情况下工作。
4. **SELinux 策略** —— 基础策略随平台提供；模块仅为其自身的挂载点贡献 `file_contexts`。
5. **来自 framework-res 的资源** —— 核心框架资源不在 APEX 中（但叠加层是可能的）。

### 54.5.6 模块依赖与 `min_sdk_version`

每个 APEX 声明一个 `min_sdk_version`，它决定了：

- 可以安装该 APEX 的最低平台版本。
- 模块的原生代码可以使用哪些 NDK/SDK API。

文件 `packages/modules/common/sdk/Android.bp` 为每个发布窗口定义了标准默认值。支持的最低 `min_sdk_version` 本身是 Android 17 中的一个发布标志决策：`APEX_LOWEST_MIN_SDK_VERSION` 默认为 `"30"` (R)，但当设置了 `RELEASE_DEPRECATE_MAINLINE_R_SUPPORT` 时，它会翻转为 `"31"` (S)，反映了 R 时代模块支持的逐步淘汰：

```
// Source: packages/modules/common/sdk/Android.bp

APEX_LOWEST_MIN_SDK_VERSION = select(
    release_flag("RELEASE_DEPRECATE_MAINLINE_R_SUPPORT"), {
        true: "31",
        default: "30",
    })

apex_defaults {
    name: "r-launched-apex-module",
    defaults: ["any-launched-apex-modules"],
    min_sdk_version: APEX_LOWEST_MIN_SDK_VERSION,
}

apex_defaults {
    name: "s-launched-apex-module",
    defaults: ["any-launched-apex-modules"],
    min_sdk_version: "31",
    compressible: true,
}

apex_defaults {
    name: "t-launched-apex-module",
    defaults: ["any-launched-apex-modules"],
    min_sdk_version: "Tiramisu",
    compressible: true,
}

apex_defaults {
    name: "u-launched-apex-module",
    defaults: ["any-launched-apex-modules"],
    min_sdk_version: "UpsideDownCake",
    compressible: true,
}

apex_defaults {
    name: "v-launched-apex-module",
    defaults: ["any-launched-apex-modules"],
    min_sdk_version: "VanillaIceCream",
    compressible: true,
}

apex_defaults {
    name: "b-launched-apex-module",
    defaults: ["any-launched-apex-modules"],
    min_sdk_version: "36",
    compressible: true,
}
```

截至 Android 17，最高的发布窗口默认值仍是 `b-launched-apex-module`（`min_sdk_version: "36"`）；目前还没有 `c-launched-apex-module`，因此 Android 17 的新成员 `NpuManager` 和 `WebApp` 都继承 `b-launched` 默认值。

所有可更新的 APEX 都继承自 `any-launched-apex-modules`：

```
// Source: packages/modules/common/sdk/Android.bp

apex_defaults {
    name: "any-launched-apex-modules",
    updatable: true,
}
```

这会设置 `updatable: true`，从而触发额外的构建时检查：

- 所有原生依赖必须使用稳定的 NDK API。
- 所有 Java 依赖必须使用 `sdk_version: "module_current"` 或更低版本。
- 共享库强制执行符号版本控制。

### 54.5.7 动态公共库 APEX（DCLA）

一些模块使用 **DCLA**（Dynamic Common Lib APEX，动态公共库 APEX）策略来跨多个 APEX 共享原生库而无需重复：

```
// Source: packages/modules/common/sdk/Android.bp

DCLA_MIN_SDK_VERSION = "31"

library_linking_strategy_apex_defaults {
    name: "r-launched-dcla-enabled-apex-module",
    defaults: ["r-launched-apex-module"],
    soong_config_variables: {
        library_linking_strategy: {
            prefer_static: {},
            conditions_default: {
                min_sdk_version: DCLA_MIN_SDK_VERSION,
            },
        },
    },
}
```

启用 DCLA 后，像 `libc++` 和 `libcrypto` 这样的共享库会从共享位置加载，而不是在每个 APEX 中重复。这减少了设备上的存储空间，但需要 API 级别 31+ 来支持共享库加载基础设施。

### 54.5.8 跨模块依赖

模块可以通过以下方式相互依赖：

1. **provideNativeLibs / requireNativeLibs** —— 在 APEX 清单中声明，允许一个 APEX 导出原生库供另一个 APEX 导入。
2. **java_sdk_library** —— 提供稳定的 Java API 存根，其他模块可以针对其进行编译。
3. **稳定 AIDL（Stable AIDL）** —— 用于不同模块中服务之间的 IPC。

```mermaid
graph LR
    subgraph "com.android.tethering"
        FW_CONN["framework-connectivity.jar"]
        SVC_CONN["service-connectivity.jar"]
    end

    subgraph "com.android.permission"
        FW_PERM["framework-permission.jar"]
        SVC_PERM["service-permission.jar"]
    end

    subgraph "com.android.sdkext"
        FW_SDK["framework-sdkextensions.jar"]
        DS["derive_sdk"]
    end

    FW_CONN -->|"@SystemApi(MODULE_LIBRARIES)"| FW_PERM
    SVC_CONN -->|"stable AIDL"| SVC_PERM
    DS -->|"reads sdkinfo.pb from"| FW_CONN
```

### 54.5.9 `apex_available` 强制机制

构建系统在 Soong 模块图级别强制 `apex_available`。`build/soong/android/apex.go` 中的 `ApexModule` 接口定义了契约：

```go
// Source: build/soong/android/apex.go

type ApexModule interface {
    // Returns true if this module is available in any APEX
    InAnyApex() bool

    // Returns true if the module is NOT available to the platform
    NotInPlatform() bool

    // Tests if this module can have APEX variants
    CanHaveApexVariants() bool

    // Tests if installable as a file in an APEX
    IsInstallableToApex() bool

    // Tests availability for a specific APEX or ":platform"
    AvailableFor(what string) bool

    // Returns the list of APEXes this module is available for
    ApexAvailableFor() []string

    // Returns the min SDK version the module supports
    MinSdkVersionSupported(ctx BaseModuleContext) ApiLevel
}
```

当 APEX 定义引用一个库（例如 `native_shared_libs: ["libfoo"]`）时，构建系统：

1. 通过 `apexTransitionMutator` 创建 `libfoo` 的 APEX 变体。
2. 检查 `libfoo` 的 `apex_available` 列表是否包含 APEX 名称。
3. 验证 `libfoo` 的 `min_sdk_version` 与 APEX 兼容。
4. 传递性地检查 `libfoo` 的所有依赖。

如果任何检查失败，构建将中止，并显示清晰的错误消息，指示哪个模块违反了边界。

### 54.5.10 链接器命名空间配置（Linker Namespace Configuration）

当 APEX 被激活时，其原生库需要自己的链接器命名空间，以避免与平台库及其他 APEX 冲突。`linkerconfig` 工具会根据激活的 APEX 动态生成命名空间配置。

每个 APEX 的 `apex_manifest.pb` 声明：

- `provideNativeLibs` —— 此 APEX 导出给其他 APEX 的库。
- `requireNativeLibs` —— 此 APEX 需要从其他 APEX 获取的库。

链接器配置确保：

- APEX 内的库可以相互可见。
- 平台上的库只能通过平台命名空间访问。
- 跨 APEX 库共享遵循显式的 `provideNativeLibs` / `requireNativeLibs` 声明。

```mermaid
graph TB
    subgraph "Linker Namespaces"
        PLAT["platform namespace<br/>/system/lib64/"]
        APEX_A["com.android.tethering<br/>/apex/com.android.tethering/lib64/"]
        APEX_B["com.android.permission<br/>/apex/com.android.permission/lib64/"]
        APEX_C["com.android.art<br/>/apex/com.android.art/lib64/"]
    end

    APEX_A -->|"requireNativeLibs"| PLAT
    APEX_B -->|"requireNativeLibs"| PLAT
    APEX_A -->|"requireNativeLibs"| APEX_C
    APEX_B -->|"requireNativeLibs"| APEX_C

    subgraph "Not Allowed"
        style X fill:#f99,stroke:#f00
        X["APEX_A directly accessing<br/>APEX_B internal libs"]
    end
```

### 54.5.11 引导类路径和系统服务器类路径

包含 Java 的 Mainline 模块通过 **引导类路径片段（bootclasspath fragments）** 和 **系统服务器类路径片段（systemserverclasspath fragments）** 参与引导类路径。这些片段定义了模块中哪些 JAR 文件应被添加到类路径。

一个引导类路径片段的声明：

```
bootclasspath_fragment {
    name: "com.android.tethering-bootclasspath-fragment",
    contents: [
        "framework-connectivity",
        "framework-connectivity-t",
    ],
    apex_available: ["com.android.tethering"],
    hidden_api: {
        split_packages: ["*"],
        // ...
    },
}
```

在启动时，`derive_classpath` 二进制文件（来自 SdkExtensions 模块）读取活动的 APEX 并生成：

- `BOOTCLASSPATH` —— 引导类加载器的 JAR 列表。
- `DEX2OATBOOTCLASSPATH` —— 由 dex2oat 预先编译的子集。
- `SYSTEMSERVERCLASSPATH` —— 加载到系统服务器进程中的 JAR。

这种动态生成至关重要，因为活动模块集可能随更新而变化，类路径必须始终反映实际安装的内容。

---
## 54.6 模块开发（Module Development）

### 54.6.1 构建主模块（Building a Mainline Module）

构建特定模块：

```bash
# Build a single APEX
$ m com.android.tethering

# Build all Mainline modules
$ m mainline_modules

# Build a module and install it on a connected device
$ m com.android.sdkext && adb install out/target/product/generic_arm64/system/apex/com.android.sdkext.apex
```

### 54.6.2 模块构建的结构（Anatomy of a Module Build）

一个完整的模块定义通常包含：

1. **APEX 定义**（`Android.bp` 位于模块的 `apex/` 目录）
2. **APEX 密钥**（`apex_key` 模块）
3. **证书**（`android_app_certificate` 模块）
4. **启动类路径片段（Bootclasspath fragment）**（针对包含 Java 的模块）
5. **系统服务类路径片段（System server classpath fragment）**（针对包含系统服务代码的模块）
6. **框架库（Framework library）**（通常为 `java_sdk_library`）
7. **服务实现（Service implementation）**（通常为 `java_library`）

以下是以 `SdkExtensions` 模块为例的最小结构：

```
packages/modules/SdkExtensions/
+-- Android.bp                    # APEX definition + key + certificate
+-- manifest.json                 # APEX manifest (JSON, converted to protobuf)
+-- com.android.sdkext.avbpubkey  # AVB public key
+-- com.android.sdkext.pem        # AVB private key
+-- com.android.sdkext.pk8        # Container signing private key
+-- com.android.sdkext.x509.pem   # Container signing certificate
+-- derive_sdk/
|   +-- derive_sdk.cpp            # Boot-time binary
|   +-- derive_sdk.rc             # init service definition
+-- java/
|   +-- android/os/ext/
|       +-- SdkExtensions.java    # Public API
+-- gen_sdk/                      # SDK version database generation
+-- javatests/                    # Tests
```

### 54.6.3 从头创建新模块（Creating a New Module from Scratch）

若要新建一个主模块（Mainline module），步骤如下：

**步骤 1：生成签名密钥。**

```bash
# Generate AVB key pair
$ openssl genrsa -out com.android.mymodule.pem 4096
$ avbtool extract_public_key --key com.android.mymodule.pem \
    --output com.android.mymodule.avbpubkey

# Generate container signing key
$ development/tools/make_key com.android.mymodule \
    '/CN=com.android.mymodule'
```

**步骤 2：编写 `Android.bp`。**

```
apex {
    name: "com.android.mymodule",
    defaults: ["v-launched-apex-module"],  // launched in V
    manifest: "apex_manifest.json",
    key: "com.android.mymodule.key",
    certificate: ":com.android.mymodule.certificate",
    bootclasspath_fragments: [
        "com.android.mymodule-bootclasspath-fragment",
    ],
    native_shared_libs: ["libmymodule"],
    java_libs: ["mymodule-java-lib"],
}

apex_key {
    name: "com.android.mymodule.key",
    public_key: "com.android.mymodule.avbpubkey",
    private_key: "com.android.mymodule.pem",
}

android_app_certificate {
    name: "com.android.mymodule.certificate",
    certificate: "com.android.mymodule",
}
```

**步骤 3：编写 APEX 清单（manifest）。**

```json
{
    "name": "com.android.mymodule",
    "version": 1
}
```

**步骤 4：创建 SELinux 文件上下文（file contexts）。**

```
# system/sepolicy/apex/com.android.mymodule-file_contexts
(/.*)?       u:object_r:system_file:s0
/bin(/.*)?   u:object_r:mymodule_exec:s0
/lib(64)?(/.*)?  u:object_r:system_lib_file:s0
```

**步骤 5：在所有依赖项中声明 `apex_available`。**

```
cc_library {
    name: "libmymodule",
    srcs: ["mymodule.cpp"],
    apex_available: [
        "com.android.mymodule",
    ],
    min_sdk_version: "VanillaIceCream",
}
```

### 54.6.4 测试主模块（Testing Mainline Modules）

#### CTS（兼容性测试套件，Compatibility Test Suite）

CTS 测试用于验证设备在安装的模块版本下行为是否正确。许多模块特定的 CTS 测试与模块源码位于同一位置：

```
packages/modules/SdkExtensions/javatests/
+-- com/android/os/ext/SdkExtensionsTest.java
+-- com/android/sdkext/extensions/SdkExtensionsHostTest.java
```

#### MTS（主模块测试套件，Mainline Test Suite）

MTS 是 CTS 的子集，专门用于测试主模块更新。它可以独立运行：

```bash
# Run MTS for a specific module
$ atest --mts com.android.sdkext.tests

# Or use the MTS test plan
$ cts-tradefed run mts --module SdkExtensionsTests
```

#### 单元测试（Unit Tests）

各个模块组件有自己的单元测试：

```bash
# Run apexd unit tests
$ atest apex_file_test
$ atest apex_manifest_test
$ atest apex_database_test
$ atest apex_file_repository_test

# Run derive_sdk tests
$ atest derive_sdk_test
```

#### TEST_MAPPING

模块使用 `TEST_MAPPING` 文件来声明在提交前（pre-submit）和提交后（post-submit）应运行的测试：

```json
{
    "presubmit": [
        {"name": "SdkExtensionsTests"},
        {"name": "derive_sdk_test"}
    ],
    "postsubmit": [
        {"name": "SdkExtensionsHostTest"}
    ]
}
```

### 54.6.5 在设备上安装和更新（Installing and Updating on Device）

**安装本地构建的 APEX：**

```bash
$ adb install --staged out/target/product/generic_arm64/system/apex/com.android.sdkext.apex
$ adb reboot
```

对于 APEX 文件，必须使用 `--staged` 标志，因为它们需要重启才能激活（除非该 APEX 通过清单中的 `supportsRebootlessUpdate` 支持免重启更新）。

**恢复到预安装版本：**

```bash
$ adb shell cmd -w apexservice revertActiveSession
$ adb reboot
```

**检查已安装的 APEX 版本：**

```bash
$ adb shell pm list packages --apex-only --show-versioncode
package:com.android.adbd versionCode:370090000
package:com.android.art versionCode:370090000
package:com.android.conscrypt versionCode:370090000
package:com.android.i18n versionCode:370090000
package:com.android.media versionCode:370090000
package:com.android.media.swcodec versionCode:370090000
package:com.android.os.statsd versionCode:370090000
package:com.android.permission versionCode:370090000
package:com.android.resolv versionCode:370090000
package:com.android.sdkext versionCode:370090000
package:com.android.tethering versionCode:370090000
package:com.android.wifi versionCode:370090000
...
```

（在 Android 17 主干暂存（trunk-staging）构建中，版本号以 `370…` 开头；在较旧的构建中，前导的 SDK 段较低，例如在 Tiramisu 时代的镜像上为 `340…`。）

**检查已挂载的 APEX：**

```bash
$ adb shell ls /apex/com.android.sdkext/
bin/
etc/
javalib/

$ adb shell cat /apex/apex-info-list.xml
```

**查询扩展版本：**

```bash
$ adb shell getprop build.version.extensions.r
22
$ adb shell getprop build.version.extensions.s
22
$ adb shell getprop build.version.extensions.t
22
$ adb shell getprop build.version.extensions.c
22
```

### 54.6.6 调试 APEX 问题（Debugging APEX Issues）

**检查 `apexd` 日志：**

```bash
$ adb logcat -s apexd
$ adb logcat -s apexd-bootstrap
```

**检查 APEX 数据库：**

```bash
# List all activated APEXes
$ adb shell cmd -w apexservice getActivePackages

# Get info about a specific APEX
$ adb shell cmd -w apexservice getApexInfo com.android.sdkext
```

**从宿主机检查 APEX 文件内容：**

```bash
$ deapexer list com.android.sdkext.apex
$ deapexer extract com.android.sdkext.apex output_dir/
```

**检查 SELinux 上下文：**

```bash
$ adb shell ls -Z /apex/com.android.sdkext/
$ adb shell ls -Z /apex/com.android.sdkext/bin/
```

### 54.6.7 暂存会话（Staged Sessions）与更新工作流（Update Workflow）

主模块更新的完整生命周期：

```mermaid
stateDiagram-v2
    [*] --> Downloaded: Play downloads new APEX
    Downloaded --> Verified: PackageManager verifies APK signature
    Verified --> Staged: apexd submitStagedSession
    Staged --> ReadyForReboot: apexd markStagedSessionReady
    ReadyForReboot --> Rebooting: Device reboots
    Rebooting --> Activating: apexd processes staged session
    Activating --> Active: ActivatePackageImpl succeeds

    Activating --> RollbackPending: Activation fails
    RollbackPending --> RolledBack: Restore from /data/apex/backup/
    RolledBack --> Active: Pre-installed version activated

    Active --> [*]
```

### 54.6.8 APEX 构建管道（完整）（The APEX Build Pipeline）

```mermaid
flowchart TB
    subgraph "Soong Build System"
        direction TB
        BP["Android.bp<br/>(apex module definition)"]
        BP --> DEPS["Resolve dependencies:<br/>native_shared_libs, java_libs,<br/>bootclasspath_fragments, ..."]
        DEPS --> STAGE["Stage files into<br/>\$OUT/image_dir/"]
        STAGE --> MANIFEST["Generate apex_manifest.pb<br/>(from .json source)"]
        MANIFEST --> IMG["Create filesystem image<br/>(mke2fs / mkfs.erofs / make_f2fs)"]
        IMG --> SIGN_AVB["Sign with avbtool<br/>(dm-verity hash tree)"]
        SIGN_AVB --> ZIP["Package into ZIP<br/>(soong_zip)"]
        ZIP --> SIGN_APK["Sign with APK Signature v2/v3"]
        SIGN_APK --> OUTPUT["com.android.module.apex"]
    end

    subgraph "Optional: Compression"
        OUTPUT --> COMPRESS["apex_compression_tool"]
        COMPRESS --> CAPEX["com.android.module.capex"]
    end

    subgraph "Prebuilt Flow"
        PREBUILT["prebuilt_apex module"]
        PREBUILT --> DEAPEX["deapexer: extract for build deps"]
    end
```

### 54.6.9 APEX 服务接口（AIDL）（The APEX Service Interface）

守护进程 `apexd` 暴露了一个 AIDL 服务接口，`PackageManager` 和其他系统组件通过该接口管理 APEX 包。关键方法包括：

```
// Source: system/apex/apexd/aidl (simplified interface)

interface IApexService {
    ApexSessionInfo[] getStagedSessionInfo();
    void submitStagedSession(in ApexSessionParams params,
                             out ApexInfoList packages);
    void markStagedSessionReady(int session_id);
    void markStagedSessionSuccessful();
    void markBootCompleted();
    ApexInfo[] getActivePackages();
    ApexInfo[] getAllPackages();
    void installAndActivatePackage(String packagePath,
                                   out ApexInfo info);
    void revertActiveSession();
}
```

`installAndActivatePackage` 方法是免重启更新的入口。它会验证调用者（必须是系统或 root 用户）、验证包，并执行第 54.2.11 节中描述的激活步骤。

### 54.6.10 持续集成与模块测试（Continuous Integration and Module Testing）

主模块遵循严格的测试管道：

**提交前（代码合入前）：**

1. 单元测试（在 `TEST_MAPPING` 中指定）。
2. 构建验证（模块必须能够干净构建）。
3. API 兼容性检查（不对稳定 API 进行破坏性更改）。

**提交后（代码合入后）：**

1. 在多种设备类型上运行 MTS（主模块测试套件）。
2. 对行为验证运行 CTS（兼容性测试套件）。
3. 性能基准测试，以捕获回归问题。

**模块发布前：**

1. 在目标设备上通过完整的 MTS。
2. 在内部设备上执行 Dogfood 部署。
3. 分阶段推出（1%、5%、25%、50%、100%）。
4. 监控崩溃率、ANR 率和指标异常。

### 54.6.11 处理模块中的 API 演进（Handling API Evolution in Modules）

当主模块添加新 API 时，流程如下：

1. 使用适当的注解（`@SystemApi`、`@TestApi` 等）添加 API。
2. 更新 API 表面文件（`current.txt` / `system-current.txt`）。
3. 运行 `m update-api` 重新生成 API 跟踪文件。
4. 为新 API 添加 CTS 测试。
5. 如果该 API 应受扩展版本控制，则在 `derive_sdk.cpp` 中将该模块添加到相应的扩展列车（extension train）中。

例如，如果为 T 扩展列车（版本 5）的 Permission 模块添加了一个新 API，则需要更新 `extensions_db`，要求最小 Permission 模块版本包含该新 API。

### 54.6.12 调试构建失败（Debugging Build Failures）

主模块的常见构建问题：

**`apex_available` 违规：**

```
error: "libfoo" is not available for "com.android.mymodule"
    Add "com.android.mymodule" to apex_available of "libfoo"
```

修复：将 APEX 名称添加到库的 `apex_available` 属性中。

**`min_sdk_version` 违规：**

```
error: "libfoo" with min_sdk_version "current" cannot be used
    in "com.android.mymodule" with min_sdk_version "30"
```

修复：在依赖库上设置具体的 `min_sdk_version`。

**可更新模块限制（Updatable module restrictions）：**

```
error: "com.android.mymodule" is updatable but references "libbar"
    which uses unstable platform APIs
```

修复：确保所有依赖项使用稳定的 API 级别（NDK、SDK 桩（stubs））。

### 54.6.13 模块版本化策略（Module Versioning Strategy）

在源码层面，APEX 仅在其 `apex_manifest.pb` 中携带一个 `int64 version`（参见第 54.2.3 节），而 `SelectApexForActivation()` 始终优先选择较高的数字。AOSP 构建会将平台构建号打上该版本，因此对于 Android 17（`bp1a` 风格）的主干暂存构建，本地构建的 APEX 报告的版本号类似 `370090000`。

Google 发布的已发布列车版本号遵循结构化的 `XYYZZZNNN` 约定，以便更新列车的版本始终更大：首位数字表示列车类型，平台 SDK 段，递增的构建段，以及末尾的变体段（发布版与开发版）。该编码由列车构建工具（train-build tooling）应用，而非 AOSP 的 `apexer`；在 Android 17 中，该工具已迁移到新的 `tools/mainline/train_build/` 仓库（`versioning_action.py` 更新版本号，`pack_action.py` 打包结果——参见第 54.10 节）。由于前导的 SDK 段会随每个平台版本更新而增加，因此 Android 17 列车中的同一模块始终优于 Android 16 列车，这正是 Play 商店更新机制所需要的。

---
## 54.7 深度剖析：HealthFitness（Health Connect）

HealthFitness 模块（`com.android.healthfitness`）提供了 **Health Connect** 平台——一个集中式、设备本地的健康和健身数据存储库。它允许来自不同发布者（健身追踪器、睡眠监测仪、医疗应用）的应用通过统一 API 共享健康记录，并支持细粒度的、按数据类型划分的权限。

### 54.7.1 模块结构

```
packages/modules/HealthFitness/
    apex/               APEX packaging & bootclasspath fragment
    apk/                HealthConnectController (Settings UI)
    backuprestore/      HealthConnectBackupRestore (cloud B&R agent)
    framework/          Public API (android.health.connect.*)
    service/            System server implementation
    flags/              Feature flags (aconfig)
    lint/               Custom lint checks
    testapps/           Development toolbox app
    tests/              CTS, unit, and integration tests
```

APEX 捆绑了两个 APK 以及框架和系统服务的 JAR 文件：

```
// Source: packages/modules/HealthFitness/apex/Android.bp

apex {
    name: "com.android.healthfitness",
    apps: [
        "HealthConnectBackupRestore",
        "HealthConnectController",
    ],
    bootclasspath_fragments: [
        "com.android.healthfitness-bootclasspath-fragment"
    ],
    systemserverclasspath_fragments: [
        "com.android.healthfitness-systemserverclasspath-fragment"
    ],
    min_sdk_version: "34",
    updatable: true,
}
```

### 54.7.2 架构概览

```mermaid
graph TB
    subgraph "Client Apps"
        APP1["Fitness Tracker"]
        APP2["Sleep Monitor"]
        APP3["Medical App"]
    end

    subgraph "framework-healthfitness (bootclasspath)"
        HCM["HealthConnectManager<br/>(android.health.connect)"]
        PERMS["HealthPermissions<br/>(per-data-type grants)"]
        DT["Data Types<br/>(50+ Record classes)"]
    end

    subgraph "service-healthfitness (system_server)"
        HCSI["HealthConnectServiceImpl<br/>(IHealthConnectService.Stub)"]
        TXM["TransactionManager<br/>(SQLite operations)"]
        FHIR["MedicalResourceHelper<br/>(FHIR / PHR)"]
        AGG["FitnessRecordAggregateHelper"]
        BKP["BackupRestore"]
        EXP["ExportManager"]
        PERM_H["PermissionHelper"]
    end

    subgraph "On-Device Storage"
        DB[("HealthConnectDatabase<br/>(SQLite, per-user)")]
        PREFS["PreferencesManager"]
    end

    APP1 --> HCM
    APP2 --> HCM
    APP3 --> HCM
    HCM -->|Binder IPC| HCSI
    HCSI --> TXM
    HCSI --> FHIR
    HCSI --> AGG
    HCSI --> BKP
    HCSI --> EXP
    HCSI --> PERM_H
    TXM --> DB
    BKP --> DB
    EXP --> DB
    PERM_H --> PERMS
```

### 54.7.3 数据类型

Health Connect 在 `android.health.connect.datatypes` 包中定义了 **50 多种记录类型**。每条记录类都继承自以下两个基类之一：

| 基类 | 语义 | 示例 |
|------------|-----------|---------|
| `InstantRecord` | 单一点测量 | `HeartRateRecord`、`BloodPressureRecord`、`BloodGlucoseRecord`、`OxygenSaturationRecord`、`BodyTemperatureRecord` |
| `IntervalRecord` | 时间范围内的测量 | `StepsRecord`、`ExerciseSessionRecord`、`SleepSessionRecord`、`NutritionRecord`、`HydrationRecord`、`DistanceRecord` |

数据类型涵盖 `HealthDataCategory` 定义的六大类别：

1. **Activity（活动）**——步数、距离、卡路里、运动时段、骑行踏频、爬楼层数、海拔上升、运动路线。

2. **Body measurements（身体测量）**——体重、身高、体脂、骨量、去脂体重、基础代谢率、体内水重。

3. **Cycle tracking（周期跟踪）**——月经量、宫颈黏液、排卵测试、经间期出血、性活动。

4. **Nutrition（营养）**——营养记录（每种营养素的详细信息）、水分摄入、餐食类型。

5. **Sleep（睡眠）**——睡眠时段，包含各阶段细分（清醒、浅睡、深睡、快速眼动）。

6. **Vitals（生命体征）**——心率、心率变异性（RMSSD）、血压、血糖、血氧饱和度、呼吸频率、体温。

每条记录携带 `Metadata`（数据来源、设备信息、客户端记录 ID、最后修改时间），支持去重和优先级排序。

### 54.7.4 个人健康记录（FHIR）支持

最近版本的一个重大扩展是 **Personal Health Record（PHR）** API，允许使用 **FHIR R4** 标准存储临床医疗数据：

```java
// Source: framework/java/android/health/connect/datatypes/MedicalResource.java
// Source: framework/java/android/health/connect/datatypes/MedicalDataSource.java
// Source: framework/java/android/health/connect/datatypes/FhirResource.java

// Apps create a MedicalDataSource, then upsert FHIR resources:
CreateMedicalDataSourceRequest request =
    new CreateMedicalDataSourceRequest.Builder(
        "Hospital Portal", Uri.parse("https://fhir.hospital.example"))
        .build();

UpsertMedicalResourceRequest upsert =
    new UpsertMedicalResourceRequest.Builder(
        dataSourceId,
        FhirVersion.parseFhirVersion("4.0.1"),
        fhirJsonString)
        .build();
```

PHR 数据需要 `WRITE_MEDICAL_DATA` 权限，并且使用服务 JAR 中捆绑的二进制 protobuf 规范针对 FHIR R4 规范进行结构验证。

### 54.7.5 权限模型

Health Connect 使用两级权限系统：

**按数据类型权限**——每条记录类型在 `HealthPermissions` 中定义了读写权限：

```
android.permission.health.READ_HEART_RATE
android.permission.health.WRITE_HEART_RATE
android.permission.health.READ_STEPS
android.permission.health.WRITE_STEPS
android.permission.health.READ_SLEEP
...
```

**系统级权限**（签名/特权）：

| 权限 | 级别 | 用途 |
|-----------|-------|---------|
| `MANAGE_HEALTH_PERMISSIONS` | signature | 授予/撤销健康权限 |
| `MANAGE_HEALTH_DATA` | privileged | 删除记录、管理优先级 |
| `START_ONBOARDING` | signature | 启动客户端引导流程 |
| `READ_HEALTH_DATA_IN_BACKGROUND` | privileged | 后台读取 |
| `READ_HEALTH_DATA_HISTORY` | privileged | 访问历史记录 |
| `WRITE_MEDICAL_DATA` | dangerous | 写入 FHIR 医疗资源 |

应用还必须声明一个处理 `ACTION_VIEW_PERMISSION_USAGE` 且类别为 `CATEGORY_HEALTH_PERMISSIONS` 的 activity，才能有资格获得健康权限授予。

### 54.7.6 设备本地存储

所有健康数据都存储在由 `HealthConnectDatabase`（继承 `SQLiteOpenHelper`）管理的每个用户独立的 SQLite 数据库中。该数据库位于凭据加密存储中，确保设备锁定时无法访问。

关键的存储组件：

| 类 | 职责 |
|-------|---------------|
| `TransactionManager` | 在事务内执行所有 SQLite 读/写操作 |
| `DatabaseHelper` | 模式创建和升级 |
| `DatabaseUpgradeHelper` | 版本迁移逻辑 |
| `FitnessRecordUpsertHelper` | 插入或更新健身记录并去重 |
| `FitnessRecordReadHelper` | 使用时间过滤器、分页、数据源过滤器查询记录 |
| `FitnessRecordAggregateHelper` | 计算时间窗口上的聚合（总和、平均值、最小值、最大值） |
| `FitnessRecordDeleteHelper` | 按 ID、时间范围或数据源删除 |

该服务通过 `RateLimiter` 强制实施每个应用**速率限制**——每个 UID 对读取、写入和聚合操作都有滑动窗口配额。

### 54.7.7 数据优先级与聚合

当多个应用写入相同数据类型（例如手表和手机都记录步数）时，Health Connect 使用**数据源优先级顺序**在聚合期间解决冲突。用户可以在设置中重新排序优先级。

```java
// Source: framework/java/android/health/connect/HealthConnectManager.java

void updateDataOriginPriorityOrder(
    UpdateDataOriginPriorityOrderRequest request,
    Executor executor,
    OutcomeReceiver<Void, HealthConnectException> callback);

void fetchDataOriginsPriorityOrder(
    int dataCategory,
    Executor executor,
    OutcomeReceiver<FetchDataOriginsPriorityOrderResponse,
                    HealthConnectException> callback);
```

### 54.7.8 备份、恢复与导出

Health Connect 支持三种数据可移植性机制：

1. **云备份/恢复**——`HealthConnectBackupRestore` APK 与 Android 的备份基础设施集成。更改通过 `BackupChangeTokenHelper` 跟踪，并使用 Protocol Buffers 序列化。

2. **设备到设备恢复**——从旧设备迁移时使用 `MigrationEntity` 记录，在单独进程中暂存。

3. **导出/导入**——用户可以通过 `ExportManager` 将数据导出到外部存储，该管理器将数据库压缩为 ZIP 归档。`ImportManager` 和 `DatabaseMerger` 负责重新导入和去重。

### 54.7.9 关键源码路径

| 组件 | 路径 |
|-----------|------|
| 公共 API | `packages/modules/HealthFitness/framework/java/android/health/connect/` |
| 数据类型 | `packages/modules/HealthFitness/framework/java/android/health/connect/datatypes/` |
| AIDL 接口 | `packages/modules/HealthFitness/framework/java/android/health/connect/aidl/` |
| 系统服务 | `packages/modules/HealthFitness/service/java/com/android/server/healthconnect/` |
| 存储层 | `packages/modules/HealthFitness/service/java/com/android/server/healthconnect/storage/` |
| 备份/恢复 | `packages/modules/HealthFitness/service/java/com/android/server/healthconnect/backuprestore/` |
| 导出/导入 | `packages/modules/HealthFitness/service/java/com/android/server/healthconnect/exportimport/` |
| 设置 UI (APK) | `packages/modules/HealthFitness/apk/` |
| APEX 配置 | `packages/modules/HealthFitness/apex/Android.bp` |

---
## 54.8 深入解析：分析（Profiling）模块

分析模块（`com.android.profiling`）是一个 Mainline 模块，通过 `ProfilingManager` API 提供**应用可访问的系统分析**功能。它在安全、限速且保护隐私的接口背后封装了 Perfetto、heapprofd 和 simpleperf，任何应用无需 root 权限或特殊权限即可调用。

### 54.8.1 模块结构

```
packages/modules/Profiling/
    aidl/               IProfilingService.aidl
    apex/               APEX packaging (includes trace_redactor binary)
    framework/          Public API (android.os.ProfilingManager)
    service/            ProfilingService (system_server)
    anomaly-detector/   AnomalyDetectorService (optional, flag-gated)
    flags/              Feature flags (aconfig)
    tests/              CTS tests
```

APEX 受到功能标志（feature flag）控制：

```
// Source: packages/modules/Profiling/apex/Android.bp

apex {
    name: "com.android.profiling",
    enabled: select(
        release_flag("RELEASE_PACKAGE_PROFILING_MODULE"),
        { true: true, false: false }),
    binaries: ["trace_redactor"],
    bootclasspath_fragments: [
        "com.android.profiling-bootclasspath-fragment"
    ],
    systemserverclasspath_fragments: [
        "com.android.profiling-systemserverclasspath-fragment"
    ],
}
```

### 54.8.2 架构

```mermaid
graph TB
    subgraph "Application Process"
        APP["App Code"]
        PM["ProfilingManager"]
        CB["IProfilingResultCallback<br/>(Binder stub)"]
    end

    subgraph "system_server (com.android.profiling)"
        PS["ProfilingService<br/>(IProfilingService.Stub)"]
        RL["RateLimiter<br/>(per-uid + system-wide)"]
        TS["TracingSession"]
        CFG["Configs<br/>(Perfetto config generation)"]
    end

    subgraph "Native Tools"
        PERFETTO["perfetto CLI<br/>(trace collection)"]
        REDACTOR["trace_redactor<br/>(privacy filtering)"]
    end

    subgraph "Output"
        TEMP["/data/misc/perfetto-traces/profiling/"]
        APPDIR["/data/data/pkg/files/profiling/"]
    end

    APP --> PM
    PM -->|"requestProfiling()"| PS
    PS --> RL
    RL -->|allowed| CFG
    CFG -->|config bytes| PERFETTO
    PERFETTO --> TEMP
    TEMP --> REDACTOR
    REDACTOR --> APPDIR
    PS -->|"sendResult()"| CB
    CB --> PM
    PM --> APP
```

### 54.8.3 分析类型

`ProfilingManager` 支持四种分析类型，每种类型底层对应不同的 Perfetto 数据源：

| 类型 | 常量 | 后端 | 输出后缀 |
|------|--------|---------|---------------|
| Java 堆转储 | `PROFILING_TYPE_JAVA_HEAP_DUMP` | `JavaHprofConfig` | `.perfetto-java-heap-dump` |
| 堆分析 | `PROFILING_TYPE_HEAP_PROFILE` | `HeapprofdConfig` | `.perfetto-heap-profile` |
| 栈采样 | `PROFILING_TYPE_STACK_SAMPLING` | `PerfEventConfig` | `.perfetto-stack-sample` |
| 系统跟踪 | `PROFILING_TYPE_SYSTEM_TRACE` | `FtraceConfig` + `ProcessStatsConfig` | `.perfetto-trace` |

`Configs` 类（`service/java/.../Configs.java`）将 `ProfilingManager` 的请求参数转换为 Perfetto 的 `TraceConfig` protobuf。每种分析类型通过 DeviceConfig 控制持续时间、缓冲区大小和采样率的上限：

```java
// Source: packages/modules/Profiling/service/java/.../Configs.java
// Example: heap profile defaults

sHeapProfileDurationMsDefault  // e.g. 60 seconds
sHeapProfileDurationMsMin      // minimum allowed
sHeapProfileDurationMsMax      // maximum allowed
sHeapProfileSizeKbDefault      // buffer size
sHeapProfileSamplingIntervalBytesDefault  // Poisson interval
```

### 54.8.4 速率限制

`RateLimiter` 采用**基于成本的滑动窗口**模型来防止滥用：

| 窗口 | 系统范围默认值 | 单进程默认值 |
|--------|-------------------|-------------------|
| 1 小时 | 20 成本单位 | 10 成本单位 |
| 1 天 | 50 成本单位 | 20 成本单位 |
| 1 周 | 150 成本单位 | 30 成本单位 |

每次分析会话消耗 10 单位（应用发起）或 5 单位（系统触发）。可在本地测试中禁用速率限制：

```bash
adb shell device_config put profiling_testing rate_limiter.disabled true
```

### 54.8.5 系统触发的分析

除了按需请求外，应用还可以注册**触发器**（trigger）——即能够自动产生分析数据的系统事件：

| 触发器 | 常量 | 触发条件 |
|---------|----------|--------------|
| 应用完全绘制 | `TRIGGER_TYPE_APP_FULLY_DRAWN` | 冷启动后 `Activity.reportFullyDrawn()` 执行完毕 |
| 应用无响应（ANR） | `TRIGGER_TYPE_ANR` | 检测到应用发生 ANR |
| 应用请求运行中跟踪 | `TRIGGER_TYPE_APP_REQUEST_RUNNING_TRACE` | 按需获取后台跟踪的快照 |
| 强制停止杀死 | `TRIGGER_TYPE_KILL_FORCE_STOP` | 用户通过设置强制停止应用 |
| 最近任务杀死 | `TRIGGER_TYPE_KILL_RECENTS` | 用户在最近任务界面中滑动移除应用 |

系统维护一个后台跟踪（可通过 DeviceConfig 配置），当触发器被触发时，系统会克隆一份快照。结果通过 `registerForAllProfilingResults()` 回调传递给应用。

### 54.8.6 跟踪数据编辑与隐私

所有分析输出在交付给应用之前，都会由 `trace_redactor` 二进制程序进行**编辑**（redact）。编辑会剥离属于其他进程的数据，只保留请求应用自身 UID 的信息。这使得非特权应用能够安全地接收系统跟踪数据。

编辑流程如下：

1. Perfetto 将原始跟踪数据写入 `/data/misc/perfetto-traces/profiling/`。
2. `ProfilingService` 调用 `trace_redactor` 过滤跟踪数据。
3. 编辑后的输出通过 Binder 发送的 `ParcelFileDescriptor` 写入应用的文件目录。
4. 临时未编辑的跟踪数据被删除。

### 54.8.7 异常检测器

Profiling APEX 可选包含 `AnomalyDetectorService`，由 `RELEASE_ANOMALY_DETECTOR` 标志控制。它通过可插拔的 `SignalCollector` 组件为系统级异常检测提供框架：

```java
// Source: packages/modules/Profiling/anomaly-detector/service/java/.../
//         AnomalyDetectorService.java

public final class AnomalyDetectorService extends SystemService {
    final Map<Class<? extends SignalCollectorConfig>,
              CollectorEntry> mRegisteredCollectors;
}
```

信号收集器（例如 `BinderSpamConfig` / `BinderSpamData`）检测异常模式，并可以自动触发分析。

### 54.8.8 关键源代码路径

| 组件 | 路径 |
|-----------|------|
| AIDL 接口 | `packages/modules/Profiling/aidl/android/os/IProfilingService.aidl` |
| 公开 API | `packages/modules/Profiling/framework/java/android/os/ProfilingManager.java` |
| 结果类 | `packages/modules/Profiling/framework/java/android/os/ProfilingResult.java` |
| 触发器类 | `packages/modules/Profiling/framework/java/android/os/ProfilingTrigger.java` |
| 服务实现 | `packages/modules/Profiling/service/java/com/android/os/profiling/ProfilingService.java` |
| 配置生成 | `packages/modules/Profiling/service/java/com/android/os/profiling/Configs.java` |
| 速率限制器 | `packages/modules/Profiling/service/java/com/android/os/profiling/RateLimiter.java` |
| 会话状态 | `packages/modules/Profiling/service/java/com/android/os/profiling/TracingSession.java` |
| 异常检测器 | `packages/modules/Profiling/anomaly-detector/service/java/.../AnomalyDetectorService.java` |
| APEX 配置 | `packages/modules/Profiling/apex/Android.bp` |

---
## 54.9  深入解析：UWB（超宽带，Ultra-Wideband）

UWB 模块（`com.android.uwb`）提供了 Android 的超宽带无线电协议栈——一种用于精确测距（距离测量）、到达角定位以及安全设备间通信的短距离、高带宽无线技术。

### 54.9.1  模块结构

```
packages/modules/Uwb/
    apex/               APEX packaging
    framework/          Public API (android.uwb.*)
    service/            UwbServiceCore, UwbSessionManager
      fusion_lib/       Sensor fusion for positioning
      multichip-parser/ Multi-chip UWB configuration
      proto/            UWB stats logging protos
      support_lib/      FiRA, CCC, ALIRO param builders
      uci/              UCI command layer
    libuwb-uci/         Rust UCI HAL implementation
      src/rust/
        uci_hal_android/  Android HAL binding
        uwb_core/         Core UWB state machine
    ranging/            Generic Ranging API (multi-technology)
      framework/        android.ranging.*
      uwb_backend/      UWB backend for generic ranging
      rtt_backend/      Wi-Fi RTT backend for generic ranging
    androidx_backend/   AndroidX UWB library backend
    indev_uwb_adaptation/  In-development UWB adaptation
    flags/              Feature flags
```

### 54.9.2  协议栈架构

```mermaid
graph TB
    subgraph "Application Layer"
        APP["Application"]
        UWB_MGR["UwbManager<br/>(@SystemApi)"]
        RANGING_API["Generic Ranging API<br/>(android.ranging)"]
    end

    subgraph "Framework (com.android.uwb bootclasspath)"
        RS["RangingSession"]
        RM["RangingManager"]
        RR["RangingReport<br/>(DistanceMeasurement,<br/>AngleOfArrivalMeasurement)"]
    end

    subgraph "Service (system_server)"
        UWBSC["UwbServiceCore"]
        UWBSM["UwbSessionManager"]
        UWBCM["UwbConfigurationManager"]
        UWBCC["UwbCountryCode"]
        UWBADV["UwbAdvertiseManager"]
        UWBMET["UwbMetrics"]
    end

    subgraph "UCI Layer (Rust)"
        UCI_CORE["uwb_core<br/>(state machine)"]
        UCI_HAL["uci_hal_android<br/>(JNI bridge)"]
    end

    subgraph "Hardware"
        HAL["UWB HAL<br/>(IUwbChip AIDL)"]
        RADIO["UWB Radio<br/>(IEEE 802.15.4z)"]
    end

    APP --> UWB_MGR
    APP --> RANGING_API
    UWB_MGR --> RS
    RANGING_API --> RS
    RS --> RM
    RM -->|Binder IPC| UWBSC
    UWBSC --> UWBSM
    UWBSC --> UWBCM
    UWBSC --> UWBCC
    UWBSM --> UWBADV
    UWBSM --> UWBMET
    UWBSM -->|JNI| UCI_HAL
    UCI_HAL --> UCI_CORE
    UCI_CORE --> HAL
    HAL --> RADIO
```

### 54.9.3  UWB 协议

该模块支持三种协议族，每种在支持库中都有自己的参数构建器：

| 协议 | 类 | 用例 |
|----------|-------|------|
| **FiRA** | `FiraOpenSessionParams`、`FiraParams` | 标准化的 IEEE 802.15.4z 测距（手机、标签、物联网设备） |
| **CCC**（Car Connectivity Consortium，汽车连接联盟） | `CccOpenRangingParams`、`CccParams` | 数字车钥匙 |
| **ALIRO** | `AliroOpenRangingParams`、`AliroParams` | 门禁控制（门锁、大门） |

此外，`RadarParams` 和 `RfTestParams` 支持 UWB 雷达感知和射频测试模式。

### 54.9.4  UCI（UWB 命令接口，UWB Command Interface）

UCI 层采用 **Rust** 实现（`libuwb-uci/src/rust/`），并为 UWB 硬件提供底层命令接口：

```
libuwb-uci/src/rust/
    uwb_core/src/
        lib.rs          Core library entry
        service.rs      UWB service state machine
        params.rs       Parameter definitions
        params/
            fira_app_config_params.rs
            ccc_app_config_params.rs
            aliro_app_config_params.rs
            uci_packets.rs     UCI packet parsing
    uci_hal_android/
        uci_hal_android.rs     JNI bridge to Java service
```

UCI 会话状态遵循标准状态机：

| 状态 | 值 | 描述 |
|-------|-------|-------------|
| `INIT` | 0x00 | 会话已初始化 |
| `DEINIT` | 0x01 | 会话已反初始化 |
| `ACTIVE` | 0x02 | 正在主动测距 |
| `IDLE` | 0x03 | 已配置但未测距 |

UCI 层之下是 `android.hardware.uwb` AIDL HAL（`IUwb` / `IUwbChip`），Android 17 附带了一个针对 NXP SR1XX 芯片的参考供应商实现，位于 `hardware/nxp/uwb`。精简的 AIDL 服务二进制文件（`android.hardware.uwb-service.nxp`，注册为 init 服务 `vendor.uwb_hal`）桥接到 NXP 在 `halimpl/` 下的旧版 HAL 核心，该核心处理 HBCI 固件下载、SPI TML 传输、OTP 校准以及会话/时间同步。这就是在 NXP 设备上让硬件 UWB 测距工作起来、并驱动上述协议栈的原理。

### 54.9.5  测距测量值

`RangingReport` 包含一个或多个 `RangingMeasurement` 对象，每个对象提供：

| 测量值 | 类 | 数据 |
|-------------|-------|------|
| **距离** | `DistanceMeasurement` | 以米为单位的距离及置信度 |
| **到达角** | `AngleOfArrivalMeasurement` | 方位角和仰角 |
| **双向测量值** | `UwbTwoWayMeasurement` | 原始飞行时间数据 |
| **OWR 到达角** | `UwbOwrAoaMeasurement` | 单向测距角度 |
| **DL TDoA** | `UwbDlTDoAMeasurement` | 下行到达时间差 |

### 54.9.6  通用测距 API

`ranging/` 子目录引入了**技术无关的测距 API**（`android.ranging.*`），它抽象了多种测距技术：

```
ranging/
    framework/      android.ranging.* API surface
    uwb_backend/    UWB implementation of generic ranging
    rtt_backend/    Wi-Fi RTT implementation of generic ranging
    service/        RangingService
```

这使得应用无需绑定特定技术即可请求测距。启动类路径片段有条件地包含 `framework-ranging`：

```
// Source: packages/modules/Uwb/apex/Android.bp

soong_config_variables: {
    release_ranging_stack: {
        contents: [
            "framework-uwb",
            "framework-ranging",
        ],
    },
},
```

### 54.9.7  带外测距规范（v2/v3）

当两个设备相互测距时，它们必须在使用任何测距帧之前就采用哪种技术以及如何配置达成一致。通用测距协议栈通过带外（OOB）通道（通常是 BLE GATT）进行协商，使用 `packages/modules/Uwb/ranging/service/oob/oob_packets.pdl` 中定义的小型消息协议。`.pdl` 文件是一个数据包描述，`pdlc` 工具将其编译为 OOB 发起方和响应方所使用的 Java 解析器（位于 `packages/modules/Uwb/ranging/service/java/com/android/server/ranging/oob/`）。每条消息都以相同的两字节 `OobMessage` 报头开头：一个 `version` 字节和一个 `MessageId`。

该协议是版本化的。`Version` 枚举声明了 `V1 = 1`、`V2 = 2` 和 `CURRENT = 3`，因此设备会通告它支持哪个修订版本，双方将回退到最低的公共版本。两个后来的修订版本在 v1 基础之上增加了能力：

- **v2——支持技术迁移（supported-technology transitioning）。** 能力交换现在可以表明设备是否能在会话中间切换测距技术，而无需拆除会话并重新开始。`CapabilitiesResponseV2` 添加了一个 `supported_transitioning` 字段，类型为 `TechnologyTransitioning`，其值为 `NOT_SUPPORTED` 和 `MAKE_BEFORE_BREAK`。发起方读取此字段以选择一个“先建后断”（make before break）引擎，该引擎在当前技术断开之前启用下一项技术。（OOB 协议通过 `Technology` / `TechnologySet` 类型协商多种技术：UWB、BLE 信道探测、Wi-Fi NAN RTT 和 BLE RSSI。）

- **v3——运动通知（motion notification）。** 一条新的 `MOTION_NOTIFICATION` 消息（`MessageId = 0x8`）携带一个 `Motion` 负载，报告检测到的移动状态为 `NOT_DETECTED`、`SLIGHT`、`MODERATE` 或 `LARGE`。对它的支持通过添加到 `ConfigurationRequestV3` 中的 `supported_motion` 字段（类型为 `MotionIndicator`，值为 `NOT_SUPPORTED` / `SUPPORTED`）来宣告。发起方会话在 `session/OobInitiatorRangingSession.java` 中处理传入的 `MotionNotification` 消息（`oob/` 包仅包含协议构建器和解析器），因此应用程序可以对报告移动的对等设备做出响应。

完整的消息集由 `MessageId` 枚举给出：能力请求/响应、配置请求/响应、停止请求/响应以及 v3 运动通知。由于 PDL 中每个消息类型都是独立版本化的（例如 `CapabilitiesResponseV1` 与 `CapabilitiesResponseV2`，以及 `ConfigurationRequestV1` 与 `ConfigurationRequestV3`），生成的解析器会根据报头版本选择正确的布局，这就是 v3 设备如何与 v1 或 v2 对等设备保持互操作性的原理。

### 54.9.8  会话管理

`UwbSessionManager` 是 UWB 会话生命周期的核心类：

```mermaid
stateDiagram-v2
    [*] --> INIT: openRangingSession
    INIT --> IDLE: onOpened
    IDLE --> ACTIVE: start
    ACTIVE --> IDLE: stop
    ACTIVE --> ACTIVE: onRangingResult
    IDLE --> INIT: reconfigure
    IDLE --> CLOSED: close
    ACTIVE --> CLOSED: close
    CLOSED --> [*]

    note right of ACTIVE
        Ranging reports delivered
        via IUwbRangingCallbacks
    end note
```

会话管理器跟踪每个会话的状态、处理多播列表更新（添加/移除受控设备）、管理挂起/恢复，并将测距通知路由到正确的回调。

### 54.9.9  国家代码与法规

`UwbCountryCode` 确定设备的工作国家，并相应配置信道限制。它监听电话和 Wi-Fi 的国家代码变化，默认使用基于 SIM 卡的国家。通过信道使用限制（`ChannelUsage`）来强制法规合规性。

### 54.9.10  关键源码路径

| 组件 | 路径 |
|-----------|------|
| 公开 API | `packages/modules/Uwb/framework/java/android/uwb/` |
| UwbManager | `packages/modules/Uwb/framework/java/android/uwb/UwbManager.java` |
| RangingSession | `packages/modules/Uwb/framework/java/android/uwb/RangingSession.java` |
| 服务核心 | `packages/modules/Uwb/service/java/com/android/server/uwb/UwbServiceCore.java` |
| 会话管理器 | `packages/modules/Uwb/service/java/com/android/server/uwb/UwbSessionManager.java` |
| UCI 常量 | `packages/modules/Uwb/service/java/com/android/server/uwb/data/UwbUciConstants.java` |
| Rust UCI 核心 | `packages/modules/Uwb/libuwb-uci/src/rust/uwb_core/src/` |
| JNI 桥接 | `packages/modules/Uwb/libuwb-uci/src/rust/uci_hal_android/` |
| 支持库 | `packages/modules/Uwb/service/support_lib/` |
| 通用测距 API | `packages/modules/Uwb/ranging/framework/` |
| APEX 配置 | `packages/modules/Uwb/apex/Android.bp` |
## 54.10  `tools/mainline` 列车构建仓库

至此，本章一直将每个模块视为独立的 APEX。实际上，Google 并不会逐个发布模块：相关的模块会被打包成一个**列车（train）**——即一组同时发布、统一版本标记、并通过 Google Play 一起推送的 APEX 和 APK 文件。Android 17 新增了一个顶层仓库 `tools/mainline`，其中包含用于组装这些列车的工具的开源部分。

### 54.10.1  为何需要独立的仓库

每个模块的 `Android.bp` 文件描述了如何*构建一个 APEX*。将一组刚刚构建好的模块工件转化为已签名、版本正确的列车，是一个独立的跨模块步骤：它必须将每个模块修剪到给定目标所需的架构，构建共享的公共库 APEX，重新标记版本代码以使列车排序高于上一个版本，并将所有内容打包到最终的捆绑包中。历史上，这一逻辑存在于 Google 内部的脚本中。Android 17 将可重用、可在 AOSP 中共享的机制分离到 `tools/mainline/train_build/`，而将私有模拟数据和胶水代码保留在 `vendor/google/train_build`。

### 54.10.2  `train_build` 管道

`tools/mainline/train_build/Android.bp` 定义了一组 `python_binary_host` “工作器”二进制文件和 `python_library_host` “操作”库，每个都实现管道的一个阶段，并为每个阶段提供了 `python_test_host` 单元测试：

| 阶段 | 操作模块 | 职责 |
|-------|--------------|---------------|
| 修剪（Trim） | `trim_action.py` | 将捆绑的 APEX 裁剪为目标所需的 ABI，将模块 ABI 映射到 DCLA 架构集合 |
| DCLA 构建 | `dcla_build_action.py` | 构建共享的公共库 APEX，用于去重各模块间的原生库 |
| 版本控制（Versioning） | `versioning_action.py` | 增加每个模块的版本代码，使列车排序高于上一个版本 |
| 打包（Pack） | `pack_action.py` | 将裁剪并版本化的模块打包到最终的列车工件中 |

两个编排器将各阶段连接起来。`primary_train_build_action.py` 构建**主**列车（及其 Go 变体），以共享的 DCLA 库 APEX 为核心；`generic_train_build_action.py` 构建其他列车类型。每个列车都被建模为一个 `TrainBuildSpec`，并通过 `TrainType` 枚举进行分派：

```python
# Source: tools/mainline/train_build/generic_train_build_action.py

class TrainType(Enum):
  TELEMETRY = 1
  GO_TELEMETRY = 2
  ADSERVICES = 3
  NPU = 9
  GO_NONUPDATABLE = 4
  NONUPDATABLE = 5
  PRELOAD = 6
  TIMEZONE = 7
  UNKNOWN = 8
```

专用 `NPU` 列车类型的存在本身就是 Android 17 的一个信号：新的 `com.android.npumanager` 模块（第 54.11 节）足够重要，以至于要以自己的列车节奏发布。

### 54.10.3  共享 DCLA 库 APEX

第 54.5.7 节在构建规则层面介绍了 DCLA（动态公共库 APEX）。`primary_train_build_action.py` 是实际为列车组装共享库 APEX 的地方。它指定了两个知名的共享库 APEX——完整版 Android 和 Android Go 变体：

```python
# Source: tools/mainline/train_build/primary_train_build_action.py

BIG_ANDROID_DCLA = 'com.google.mainline.primary.libs'
GO_DCLA = 'com.google.mainline.go.primary.libs'
```

`dcla_apex_info.py` 按模块记录了每个模块期望由外部提供的 DCLA 库，以便修剪和打包阶段可以将共享 APEX 接入列车，而不是让每个模块捆绑自己的 `libc++`、`libcrypto` 等副本。

### 54.10.4  列车构建流程

下图展示了每个模块的工件如何通过 `train_build` 各阶段流入最终的列车。

```mermaid
flowchart TD
    MODS["Per-module artifacts<br/>(bundled APEX/APK)"] --> TRIM["trim_action<br/>(strip to needed ABIs)"]
    DCLA["dcla_build_action<br/>(shared lib APEX)"] --> PACK
    TRIM --> VER["versioning_action<br/>(bump version codes)"]
    VER --> PACK["pack_action<br/>(assemble train)"]
    SPEC["TrainBuildSpec<br/>(TrainType: PRIMARY / NPU / ...)"] --> ORCH["primary_/generic_<br/>train_build_action"]
    ORCH --> TRIM
    ORCH --> DCLA
    ORCH --> VER
    ORCH --> PACK
    PACK --> TRAIN["Signed, versioned train<br/>(shipped via Google Play)"]
```

---
## 54.11 Android 17 apexd 和模块变更

Android 17 对 Mainline 的运行时侧做出了两项显著变更：`apexd` 获得了一种无需循环设备即可激活 EROFS APEX payload 的方式，同时模块集本身也新增了 `com.android.npumanager` 和 `com.android.webapp` 两个模块。

### 54.11.1 EROFS 文件后备挂载

每个 APEX 消耗的循环设备都是有限的内核资源，随着模块数量不断攀升（第 54.3 节现在列出了超过 40 个目录），启动时的循环设备压力也随之增大。Android 17 针对 EROFS payload 通过**文件后备挂载（file-backed mounting）**解决了这一问题：当 payload 为 EROFS 且无需自己的 dm-verity 层时，`apexd` 会直接使用内核的 `fsoffset=` 挂载选项从 `.apex` 文件中挂载 payload，中间无需经过循环设备。这就是先前第 54.2.9 节中展示的 `MountPackageImpl` 的 EROFS 分支：

```cpp
// Source: system/apex/apexd/apexd.cpp (MountPackageImpl, EROFS branch)

} else if (IsFileBackedMountEnabled() && fs_type == "erofs" &&
           !mount_on_verity) {
    mount_options = std::format("fsoffset={}", *apex.GetImageOffset());
    mount_device = apex.GetPath();
```

该特性由 `system/apex/apexd/apexd.aconfig`（包 `com.android.apex.flags`）中的 aconfig 标志保护：

```
// Source: system/apex/apexd/apexd.aconfig

flag {
  name: "erofs_file_backed_mount"
  namespace: "treble"
  description: "This flag controls if file-backed mounting for EROFS APEXes"
}

flag {
  name: "microdroid_no_loop_device"
  namespace: "treble"
  description: "This flag controls if apexd activates apexes without loop devices"
}
```

由于并非所有内核都支持文件后备的 EROFS 挂载，`apexd` 不会盲目信任该标志。在运行时，它会执行一次性的**测试挂载（test mount）**，挂载一个随附的空 EROFS 镜像，并将结果缓存在一个属性中，以便后续启动跳过探测：

```cpp
// Source: system/apex/apexd/apexd_mount.cpp

static constexpr const char* kApexTestMountFolder = "/apex/.test@0.tmp";
static constexpr const char* kTestMountImage =
    "/system/etc/apexd/empty_erofs.img";

// ...
if (mount(kTestMountImage, kApexTestMountFolder, "erofs", mount_flags,
          "fsoffset=0")) {
    LOG(ERROR)
        << "File-backed mount is disabled due to test mount failure (mount)";
    return false;
}
```

配套的 `microdroid_no_loop_device` 标志允许 Microdroid 通过 `dm-linear` 设备（`MountPackageImpl` 的 `CreateDmLinearForBlockApex` 分支，仅在该标志构建时编译）激活*块* APEX，而不是使用循环设备。这两条路径共同降低了每个 APEX 的循环设备成本，以适应不断增长的模块集。

```mermaid
flowchart TD
    START["MountPackageImpl: pick block device"] --> PINNED{"UsesPinnedApex()<br/>and pinned?"}
    PINNED -->|Yes| DMLIN["dm-linear device"]
    PINNED -->|No| EROFS{"file-backed flag on,<br/>EROFS, no extra verity?"}
    EROFS -->|Yes| FB["File-backed mount<br/>(fsoffset=, no loop)"]
    EROFS -->|No| BLK{"microdroid_no_loop_device<br/>and block APEX?"}
    BLK -->|Yes| DMLIN2["dm-linear for block APEX"]
    BLK -->|No| LOOP["Loop device<br/>(classic path)"]
```

### 54.11.2 NpuManager 模块

`com.android.npumanager`（`packages/modules/NpuManager/apex/Android.bp`）是 Android 17 中两个真正的新模块之一。它在相互竞争的应用程序之间仲裁对设备上**神经网络处理单元（Neural Processing Units, NPU）**的访问——应用程序无法直接访问底层的加速器；它们会向模块的服务询问加载模型是否可取，服务则根据内存预算和优先级进行回答。该 APEX 受 `RELEASE_NPUMANAGER_MODULE` 发布标志的控制，并继承了 `b-launched-apex-module` 的默认值（`min_sdk_version: "36"`）：

```
// Source: packages/modules/NpuManager/apex/Android.bp

apex {
    enabled: select(release_flag("RELEASE_NPUMANAGER_MODULE"), {
        true: true,
        false: false,
    }),
    name: "com.android.npumanager",
    min_sdk_version: "36",
    defaults: ["b-launched-apex-module"],
    bootclasspath_fragments: ["com.android.npumanager-bootclasspath-fragment"],
    systemserverclasspath_fragments:
        ["com.android.npumanager-systemserverclasspath-fragment"],
    native_shared_libs: ["libcom.android.npumanager"],
    jni_libs: ["libnpumanager_service_jni"],
}
```

其 bootclasspath 片段贡献了 `framework-npumanager`（公共的 `NpuManager` API 面），systemserver 片段贡献了 `service-npumanager`（`NpuManagerService`），并且该模块自带 `npumanager-module-sdk`，以便其他组件能够针对其导出的 API 进行编译。详细的准入控制架构——模型加载策略、基于 Rust 的原生缓冲区管理以及配套的 `android.hardware.npu` 厂商 HAL——在第 53 章中进行了介绍。

### 54.11.3 WebApp 模块

`com.android.webapp`（`packages/modules/WebApp/apex/Android.bp`）是 Android 17 的第二个新模块。它将**渐进式 Web 应用程序（Progressive Web Apps, PWA）**作为一等安装实体进行安装和管理，公开了一个 `WebAppManager`（`packages/modules/WebApp/framework/java/android/content/pm/webapp/WebAppManager.java`），由 APEX 内部的 `WebAppService` APK 支持。与 NpuManager 类似，它也受到标志控制（`RELEASE_WEBAPP_MODULE`）并继承了 `b-launched-apex-module` 的默认值：

```
// Source: packages/modules/WebApp/apex/Android.bp

apex {
    enabled: select(release_flag("RELEASE_WEBAPP_MODULE"), {
        true: true,
        false: false,
    }),
    name: "com.android.webapp",
    defaults: ["b-launched-apex-module"],
    binaries: ["aapt2"],
    prebuilts: ["webapp-template-res"],
    apps: ["WebAppService"],
    bootclasspath_fragments: ["com.android.webapp-bootclasspath-fragment"],
}
```

随附的 `aapt2` 二进制文件和 `webapp-template-res` 预构建资源允许模块在安装时编译资源，从而将 PWA 具体化为一个可安装的包——与包管理器的集成在第 26 章中讨论。

### 54.11.4 引导（Bootstrap）和代码位置目录

并非 `packages/modules/` 下每个 Android 17 新增内容都是可更新的 APEX：

- `WebViewBootstrap`（`packages/modules/WebViewBootstrap/apex/Android.bp`）定义了 `com.android.webview.bootstrap`，这是一个本质上**空的**引导 APEX（采用 `v-launched-apex-module` 默认值），用于保留挂载点；它不捆绑任何应用、库或 classpath 片段。
- `ImsStack`（`packages/modules/ImsStack/`）是一个**代码位置（code location）**——包含 Java 代码、原生库和电话栈使用的特性标志——但本身不生成 APEX。
- `GenericBootstrappingArchitecture`（`packages/modules/GenericBootstrappingArchitecture/`）提供了一个名为 `GbaService`（通用引导架构运营商认证，Generic Bootstrapping Architecture carrier authentication）的 `android_app`，而非 APEX。

在判断 `apexd` 在启动时实际挂载什么内容时，必须将上述目录与真正的 APEX 模块区分开来：只有 `Android.bp` 中声明了 `apex {`（或 `custom_apex {` / `virt_apex {`）语句块的目录才会贡献一个 `/apex/<name>` 挂载点。
## 54.12 动手试试

以下练习将引导你检查运行设备上的 Mainline 模块，并理解它们的源码结构。

### 练习 54.1：检查已激活的 APEX

在设备或模拟器上列出所有已激活的 APEX：

```bash
$ adb shell ls /apex/ | grep -v '@'
```

对于每个 APEX，检查其内容：

```bash
$ adb shell ls -la /apex/com.android.sdkext/
$ adb shell ls -la /apex/com.android.tethering/
$ adb shell ls -la /apex/com.android.permission/
```

**问题**：哪些模块包含原生二进制文件（`bin/` 目录）？哪些只包含 Java 库（`javalib/`）？

### 练习 54.2：读取 APEX 信息列表

文件 `/apex/apex-info-list.xml` 包含每个已激活 APEX 的元数据：

```bash
$ adb shell cat /apex/apex-info-list.xml
```

解析该 XML 以回答：

- 哪些 APEX 位于 `/system` 分区，哪些位于 `/system_ext`？
- 哪些 APEX 已从其预装版本更新？
- 每个 APEX 的版本号是多少？

### 练习 54.3：查询扩展版本

检查所有 SDK 扩展版本：

```bash
$ adb shell getprop | grep build.version.extensions
```

比较 R、S、T、U、V、B 和 C 扩展版本。使用 `derive_sdk.cpp` 中的 `kRModules`、`kSModules`、`kTModules`（以及空的 `kVModules` / `kCModules`）集合，确定哪些模块贡献到每个扩展级别。

### 练习 54.4：检查 APEX 构建规则

读取 Permission 模块的 APEX 模块定义：

```bash
$ cat packages/modules/Permission/Android.bp
```

追踪依赖链：

1. 它继承了哪些默认项？
2. 它的 `min_sdk_version` 是什么？
3. 它包含哪些 bootclasspath 片段？
4. 它使用哪个密钥和证书？

### 练习 54.5：构建并安装一个 APEX

构建 SdkExtensions 模块并安装：

```bash
$ source build/envsetup.sh
$ lunch aosp_cf_x86_64_phone-trunk_staging-userdebug
$ m com.android.sdkext

# Install on a running emulator
$ adb install --staged out/target/product/vsoc_x86_64/system/apex/com.android.sdkext.apex
$ adb reboot
```

重启后，验证版本已更改：

```bash
$ adb shell pm list packages --apex-only --show-versioncode | grep sdkext
```

### 练习 54.6：在 Logcat 中追踪 APEX 激活

捕获启动日志以查看 apexd 的运行：

```bash
# Reboot and capture logs
$ adb reboot
$ adb wait-for-device
$ adb logcat -d -s apexd | head -100
```

查找：

- `"Scanning <path>"` 消息，显示 APEX 的查找位置。
- 每个 APEX 的 `"Successfully activated"` 消息。
- `"Marking APEXd as activated"` 和 `"Marking APEXd as ready"` 里程碑。
- 启动性能的时间信息（`"OnStart done, duration=..."`）。

### 练习 54.7：检查 dm-verity 设置

对于已更新的 APEX（位于 `/data/apex/active/`），dm-verity 层提供了完整性保护。使用 `dmsetup` 检查：

```bash
$ adb root
$ adb shell dmsetup table | grep apex
```

这将显示 dm-verity 参数：哈希算法、数据块大小、哈希块大小、块数量以及根哈希。

### 练习 54.8：比较预装 APEX 与更新后的 APEX

找到一个同时存在预装版本和更新版本的模块：

```bash
# Pre-installed (factory) version
$ adb shell ls /system/apex/ | grep sdkext

# Updated (if any) version
$ adb shell ls /data/apex/active/ | grep sdkext
```

拉取两者并比较其清单：

```bash
# On host (requires deapexer)
$ deapexer info /path/to/system_version.apex
$ deapexer info /path/to/data_version.apex
```

### 练习 54.9：检查模块边界

选择两个具有依赖关系的模块（例如，`com.android.tethering` 依赖于 `com.android.permission` 的 API）。

在源码中：

1. 在两个模块中找到 `java_sdk_library` 定义。
2. 确定用于跨模块依赖的 API 作用域（`public`、`system`、`module-lib`）。
3. 检查共享依赖上的 `apex_available` 声明。

### 练习 54.10：编写扩展版本检查

编写一个小的 Android 应用（或使用带有测试 APK 的 `adb shell am`），实现以下功能：

1. 调用 `SdkExtensions.getExtensionVersion(Build.VERSION_CODES.R)`。
2. 调用 `SdkExtensions.getAllExtensionVersions()`。
3. 将所有扩展版本打印到 logcat。
4. 根据扩展版本有条件地使用 API。

这展示了所有应用在针对通过 Mainline 模块引入的 API 时应使用的运行时 API 可用性检查模式。

### 练习 54.11：探索 APEX 构建系统

检查用于 APEX 构建的 Soong 构建规则：

```bash
# Look at the APEX module type registration
$ cat build/soong/apex/apex.go | grep -A5 "RegisterModuleType"

# Look at the builder rules
$ cat build/soong/apex/builder.go | grep -A10 "apexRule ="

# Examine the key management
$ cat build/soong/apex/key.go | grep -A10 "apexKeyProperties"
```

**问题**：APEX 构建器依赖于哪些主机工具？至少列出十个参与构建 APEX 文件的工具。

### 练习 54.12：绘制模块依赖图

对于 Connectivity 模块（`com.android.tethering`），追踪依赖链：

```bash
# Find all libraries declared in the APEX
$ grep -A30 "multilib" \
    packages/modules/Connectivity/Tethering/apex/Android.bp

# For each JNI library, find its apex_available declaration
$ grep -r "apex_available" \
    packages/modules/Connectivity/service/ \
    --include="*.bp" | grep tethering
```

绘制一个依赖图，展示：

1. APEX 包。
2. 它的 bootclasspath 片段。
3. 它的系统服务 classpath 片段。
4. 原生共享库。
5. JNI 库。
6. APEX 内的应用（APK）。

### 练习 54.13：模拟 APEX 更新回滚

在 userdebug 设备上：

```bash
# 1. Check current APEX versions
$ adb shell pm list packages --apex-only --show-versioncode | grep sdkext

# 2. Build a modified APEX with a higher version
# (edit the manifest.json to bump version)

# 3. Install it as a staged session
$ adb install --staged com.android.sdkext.apex

# 4. Reboot
$ adb reboot
$ adb wait-for-device

# 5. Verify the new version is active
$ adb shell pm list packages --apex-only --show-versioncode | grep sdkext

# 6. Trigger a rollback
$ adb shell cmd -w apexservice revertActiveSession
$ adb reboot
$ adb wait-for-device

# 7. Verify we're back to the original version
$ adb shell pm list packages --apex-only --show-versioncode | grep sdkext
```

### 练习 54.14：分析 dm-verity 保护

dm-verity 层使得 APEX 防篡改。检查其工作原理：

```bash
# 1. List all device-mapper devices
$ adb root
$ adb shell dmsetup ls

# 2. Show the dm-verity table for an APEX
$ adb shell dmsetup table | grep com.android

# 3. The table format is:
# <start_sector> <num_sectors> verity <version> <data_dev> <hash_dev>
# <data_block_size> <hash_block_size> <num_data_blocks> <hash_start_block>
# <algorithm> <digest> <salt> [optional_params]
```

**问题**：使用了什么哈希算法？如果某个块损坏会发生什么（在表中查找 `restart_on_corruption`）？

### 练习 54.15：构建完整的模块测试套件

为特定 Mainline 模块运行测试套件：

```bash
# Run SdkExtensions tests
$ atest SdkExtensionsTests

# Run apexd unit tests
$ atest apex_file_test apex_manifest_test apex_database_test

# Run derive_sdk tests
$ atest derive_sdk_test

# Run CTS tests for a module
$ atest CtsApexTestCases
```

### 练习 54.16：检查 apex-info-list.xml 模式

`apex-info-list.xml` 文件是设备上所有 APEX 的权威记录。检查其模式：

```bash
$ adb shell cat /apex/apex-info-list.xml
```

XML 包含如下条目：

```xml
<apex-info
    moduleName="com.android.sdkext"
    modulePath="/system/apex/com.android.sdkext.apex"
    preinstalledModulePath="/system/apex/com.android.sdkext.apex"
    versionCode="370090000"
    versionName=""
    isFactory="true"
    isActive="true"
    lastUpdateMillis="0" />
```

对于每个条目，识别：

- `isFactory` —— 这是预装版本吗？
- `isActive` —— 这是当前激活的版本吗？
- `modulePath` vs. `preinstalledModulePath` —— 是否已被更新？

### 练习 54.17：创建一个最小的测试 APEX

创建一个包含单个 shell 脚本的最小 APEX：

1. 创建目录 `packages/modules/MyTest/`：

```
MyTest/
+-- Android.bp
+-- apex_manifest.json
+-- my_script.sh
```

2. 编写 `Android.bp`：

```
apex {
    name: "com.android.mytest",
    updatable: false,
    platform_apis: true,
    manifest: "apex_manifest.json",
    sh_binaries: ["my_test_script"],
    key: "com.android.mytest.key",
    certificate: ":com.android.mytest.certificate",
    file_contexts: ":apex.test-file_contexts",
}

sh_binary {
    name: "my_test_script",
    src: "my_script.sh",
    apex_available: ["com.android.mytest"],
}
```

3. 构建并检查：

```bash
$ m com.android.mytest
$ deapexer list out/.../com.android.mytest.apex
```

**问题**：除了你的脚本之外，APEX 内部还有哪些文件？它们是由什么生成的？

### 练习 54.18：追踪 derive_sdk 的启动行为

监控 `derive_sdk` 在启动时的行为：

```bash
# Enable verbose logging
$ adb shell setprop log.tag.derive_sdk VERBOSE
$ adb reboot
$ adb wait-for-device
$ adb logcat -d -s derive_sdk | head -50
```

将日志输出与 `packages/modules/SdkExtensions/derive_sdk/derive_sdk.cpp` 中的代码进行匹配：

- 找到了哪些 APEX？
- 读取了哪些 `sdkinfo.pb` 版本？
- 为每个 train（R、S、T、U、V、B）计算出的扩展版本是多少？

---
## 总结

### 架构回顾

下图展示了从构建时到运行时的完整 Mainline 架构：

```mermaid
graph TB
    subgraph "Build Time"
        SRC["Module Source Code<br/>(packages/modules/*)"]
        SOONG["Soong Build System<br/>(build/soong/apex/)"]
        APEXER["apexer tool<br/>(system/apex/apexer/)"]
        KEYS["Signing Keys<br/>(AVB + APK Signature)"]

        SRC --> SOONG
        SOONG --> APEXER
        KEYS --> APEXER
        APEXER --> APEX_FILE[".apex file"]
    end

    subgraph "Distribution"
        APEX_FILE --> PREINSTALL["Pre-installed<br/>(/system/apex/)"]
        APEX_FILE --> GPLAY["Google Play<br/>System Updates"]
    end

    subgraph "Boot Time"
        PREINSTALL --> APEXD["apexd daemon"]
        GPLAY -->|"staged"| DATA_DIR["/data/apex/active/"]
        DATA_DIR --> APEXD

        APEXD --> REPO["ApexFileRepository<br/>(select best version)"]
        REPO --> MOUNT["MountPackageImpl<br/>(loop + dm-verity + mount)"]
        MOUNT --> ACTIVATE["ActivatePackageImpl<br/>(bind mount to /apex/name)"]
        ACTIVATE --> READY["apexd.status = ready"]
    end

    subgraph "Runtime"
        READY --> APEX_MOUNT["/apex/MODULE/"]
        APEX_MOUNT --> DERIVE["derive_sdk<br/>(set extension versions)"]
        APEX_MOUNT --> LINKER["linkerconfig<br/>(namespace config)"]
        APEX_MOUNT --> CLASSPATH["derive_classpath<br/>(BOOTCLASSPATH)"]
        DERIVE --> PROPS["System Properties<br/>(build.version.extensions.*)"]
        PROPS --> APPS["Applications<br/>(SdkExtensions.getExtensionVersion())"]
    end
```

### 关键数据路径

| 路径 | 用途 |
|------|------|
| `/system/apex/` | 预安装的 APEX（出厂镜像） |
| `/system_ext/apex/` | system-ext 分区中的 APEX |
| `/product/apex/` | product 分区中的 APEX |
| `/vendor/apex/` | vendor 分区中的 APEX |
| `/odm/apex/` | ODM 分区中的 APEX |
| `/data/apex/active/` | 更新后的 APEX（来自 Play 或 adb） |
| `/data/apex/backup/` | 用于回滚的备份 |
| `/data/apex/decompressed/` | 解压后的 CAPEX |
| `/data/app-staging/` | 暂存会话（等待重启） |
| `/apex/<name>/` | 活跃挂载点（绑定挂载到最新版本） |
| `/apex/<name>@<version>/` | 带版本的挂载点 |
| `/apex/apex-info-list.xml` | 所有已激活 APEX 的元数据 |

### 关键源文件

Project Mainline 代表了 Android 历史上最重大的架构变化之一。通过将平台组件打包为独立可更新的 APEX 模块，Google 可以在不等待传统 OEM 更新流程的情况下，向数十亿台设备提供安全修复和功能改进。

本章的关键要点：

- **APEX** 是一个包含 dm-verity 签名文件系统镜像的 ZIP 包，使得原生代码、Java 库和配置可以作为单个原子单元进行更新。
- **apexd** 管理整个生命周期：在启动时扫描分区，创建 loop 设备（或在 Android 17 中为 dm-linear / 文件支持的 EROFS 设备）和 dm-verity 表，绑定挂载活跃版本，处理暂存更新，并支持回滚。
- **`packages/modules/` 中的 40 多个模块**涵盖网络、安全、媒体、电话、机器学习等——每个模块都有各自的 APEX 名称、签名密钥和版本生命周期。Android 17 新增了 `com.android.npumanager` 和 `com.android.webapp`（均为标记控制）以及新的 `tools/mainline` train-build 仓库。
- **SDK Extensions（SDK 扩展）** 通过在实际启动时根据已安装的模块版本计算扩展版本号，解决了运行时 API 可用性问题；Android 17（API 37，CinnamonBun）将扩展数据库基线提升至版本 22，并新增了一个“C”扩展轴。
- **模块边界** 通过 `apex_available`、API 表面注释（`@SystemApi`）、`min_sdk_version` 以及隐藏 API 策略来强制执行。

理解该系统所涉及的核心源文件：

| 组件 | 路径 |
|-----------|------|
| APEX 构建规则 | `build/soong/apex/apex.go`, `builder.go`, `key.go` |
| APEX 工具 | `system/apex/apexer/apexer.py` |
| APEX 清单 proto | `system/apex/proto/apex_manifest.proto` |
| apexd 守护进程 | `system/apex/apexd/apexd.cpp`, `apex_file.cpp`, `apex_constants.h` |
| apexd EROFS 文件支持挂载 | `system/apex/apexd/apexd_mount.cpp`, `apexd.aconfig` |
| apexd init 配置 | `system/apex/apexd/apexd.rc` |
| 模块默认配置 | `packages/modules/common/sdk/Android.bp` |
| SDK Extensions API | `packages/modules/SdkExtensions/java/android/os/ext/SdkExtensions.java` |
| derive_sdk | `packages/modules/SdkExtensions/derive_sdk/derive_sdk.cpp` |
| 扩展数据库 | `packages/modules/SdkExtensions/gen_sdk/extensions_db.textpb` |
| APEX 文件仓库 | `system/apex/apexd/apex_file_repository.h` |
| Train-build 工具 | `tools/mainline/train_build/` |
| NpuManager APEX | `packages/modules/NpuManager/apex/Android.bp` |
| WebApp APEX | `packages/modules/WebApp/apex/Android.bp` |

---