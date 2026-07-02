# 第3章：特性标志（Feature Flags）与aconfig

大型软件项目面临一个内在矛盾：开发人员需要频繁将代码提交到主线分支以减少合并冲突，但半成品功能绝不能到达最终用户手中。十多年来，Android OEM厂商通过长期维护的发布分支、大量的拣选（cherry-pick）工作以及分散在数千个文件中类似 `#ifdef` 的编译期开关来解决这一紧张局面。结果可想而知——合并债务、陈旧的分支，以及开发人员测试内容与实际交付内容之间日益拉大的距离。

从 Android 14（API 级别34）开始，并在 Android 15（API 级别35）中显著成熟，**aconfig** 系统引入了一套统一的、构建时和运行时的特性标志（feature flag）基础设施。它位于构建策略、运行时配置、代码生成和测试的交汇点，几乎触及平台的每一层。截至 Android 17（API 级别37）代码树，已有近500个 `.aconfig` 声明文件，涵盖框架、系统服务、HAL、Mainline 模块和供应商分区。

Android 17 在几个方面推进了这一系统，本章将详细讨论：**版本4的存储格式**为**整数值标志**（`flag_type` 字段和 Proto 模式中的 `value_int` 管道）奠定了基础；**只读 Java 优化**路径允许 R8 将标志包折叠为单个类；移除了独立的 DeviceConfig 代码生成模板，并将运行时守护进程（`aconfigd-system`）迁移为一个纯 Rust 二进制文件，并带有更早的 init 入口点。这些变更分别在相应章节中展现，而非集中在一处，并在第3.9节中进行了统一回顾。

本章将追溯整个特性标志流水线：从主干稳定开发（Trunk-Stable Development）背后的策略动机，到 `.aconfig` 声明格式和 Soong 模块类型（将声明接入构建系统），再到基于 Rust 的 `aconfig` 工具（生成类型安全的 Java、C++ 和 Rust 访问器代码），进入由 `aconfigd` 和内存映射存储文件支持的运行时标志解析系统，最后通过测试基础设施，使工程师可以在单元测试和集成测试中演练每种标志组合。
## 3.1  功能标志架构

### 3.1.1  为何需要功能标志？

AOSP 中引入功能标志的动机可以归结为一句话：**主干稳定开发（trunk-stable development）**。所有代码不再被隔离在长期维护的分支上，而是统一存放在主线主干（mainline trunk）上，并通过可以在构建时或运行时切换的标志（flags）进行守护。这种方案带来了多项收益：

1. **减少合并冲突。** 每位工程师都在同一棵代码树上工作。正在进行的功能特性以禁用标志的状态提交，无需使用可能数月分歧的特性分支。

2. **渐进式发布。** 一项功能可以先在内部试用（dogfood）版本中启用，再面向 Beta 用户，最后分阶段推送到生产环境——这一切都无需更改代码。如果检测到问题，可以在服务端关闭标志，无需 OTA 更新。

3. **发布解耦。** 发布列车（release train）可以在主干上的任一点进行裁剪。某个发布版本尚未准备好的功能，其代码虽然存在但保持惰性，标志仍然处于禁用状态。

4. **一致的测试。** CI 可以运行全面的测试套件，并组合使用多种标志状态（启用、禁用、混合），从而捕捉到基于分支的开发完全会遗漏的交互问题。

5. **标志守护的 API。** 新的公开 API 可以使用 `@FlaggedApi` 注解，使得 API 表层（API surface）能够根据标志状态有条件地可见。这对于跨多个 Android 版本交付的 Mainline 模块至关重要。

### 3.1.2  主干稳定开发模型

主干稳定模型改变了平台工程师的思维模式：

```
Traditional Model:
  main ─── feature-branch-A ──┐
       ├── feature-branch-B ──┤── merge → release-branch
       └── feature-branch-C ──┘

Trunk-Stable Model:
  main ──── all features committed (behind flags) ──── cut release
            flag_a=disabled  flag_b=enabled  flag_c=disabled
```

在主干稳定模型中，主线分支始终处于可发布状态。各项功能通过与代码本身正交的标志配置来启用或禁用。**发布配置（release configuration）** 决定了针对特定构建目标（例如 `bp4a`、`ap3a`、`trunk_staging`）启用哪些标志。

### 3.1.3  标志类型与权限

aconfig 中的标志具有两个正交的维度：

**状态**（启用或禁用）：

| 状态       | 含义                                           |
|-------------|---------------------------------------------------|
| `ENABLED`   | 此标志背后的功能处于激活状态。            |
| `DISABLED`  | 此标志背后的功能处于非激活状态。          |

**权限**（谁可以更改标志）：

| 权限   | 含义                                                       |
|--------------|---------------------------------------------------------------|
| `READ_ONLY`  | 标志值在构建时固化。无法在运行时覆盖。 |
| `READ_WRITE` | 可以通过 DeviceConfig 或 aconfigd 在运行时覆盖标志值。 |

此外，标志在其声明中可以被标记为 **`is_fixed_read_only`**。这是一种更强的保证：该标志永远不能从其所声明的默认值更改，即使是发布配置也不可以。构建系统利用这一点来启用编译时优化——R8 优化器可以彻底消除固定只读标志背后死代码分支。

直到 Android 17，每个标志都隐式地为布尔类型。Android 17 向声明模式中添加了一个**标志类型（flag type）**维度（`FLAG_TYPE_BOOLEAN` 对比 `FLAG_TYPE_INTEGER`），使得标志能够承载一个整数值负载，而不仅仅是简单的开/关状态。这是基础性工作：Proto 模式、缓存、v4 存储格式和解析器都已经接入了整型逻辑，声明一个整型标志受到 `RELEASE_ACONFIG_ENABLE_INT_FLAG` 构建标志的把关，但是整型标志的访问器代码生成尚未最终连通。第 3.2.3 节和 3.9 节将详细说明类型字段。

### 3.1.4  高层架构

aconfig 系统贯穿构建时与运行时：

```mermaid
flowchart TB
    subgraph "Build Time"
        A[".aconfig declarations"] --> B["aconfig create-cache"]
        C[".values overrides"] --> B
        B --> D["Cache (.pb)"]
        D --> E["aconfig create-java-lib"]
        D --> F["aconfig create-cpp-lib"]
        D --> G["aconfig create-rust-lib"]
        E --> H["Flags.java / FeatureFlags.java<br/>FeatureFlagsImpl.java"]
        F --> I["package.h / package.cc"]
        G --> J["lib.rs"]
        D --> K["aconfig create-storage"]
        K --> L["package_map / flag_map<br/>flag_val / flag_info"]
    end

    subgraph "Runtime"
        L --> M["aconfigd"]
        M --> N["/metadata/aconfig/"]
        N --> O["Memory-mapped<br/>storage files"]
        O --> P["FeatureFlagsImpl<br/>(generated code)"]
        P --> Q["Application code"]
    end

    style A fill:#e1f5fe
    style C fill:#e1f5fe
    style H fill:#c8e6c9
    style I fill:#c8e6c9
    style J fill:#c8e6c9
    style Q fill:#fff3e0
```

### 3.1.5  容器（Containers）

**容器（container）** 是一个作为单个工件构建和安装的软件单元。容器概念在 aconfig 中至关重要，因为标志存储文件是按容器组织的。主要的容器包括：

- **`system`**——系统分区
- **`system_ext`**——系统扩展分区
- **`vendor`**——供应商分区
- **`product`**——产品分区
- **APEX 模块**——每个 APEX（例如 `com.android.configinfrastructure`、`com.android.wifi`）自身就是一个容器
- **APK**——独立发布的 APK 自身就是容器

容器决定了存储文件的放置位置，以及引导时标志值的解析方式。在一个容器中声明的标志，如果没有显式导出，不能由运行在另一容器中的代码读取。

---
## 3.2  aconfig 系统

### 3.2.1  aconfig 工具（aconfig Tool）

`aconfig` 二进制文件是一个 Rust 工具，位于：

```
build/make/tools/aconfig/aconfig/
```

它提供若干子命令，构成了构建时管线（build-time pipeline）的骨干：

| 子命令             | 用途                                                       |
|--------------------|------------------------------------------------------------|
| `create-cache`     | 将 `.aconfig` 声明和 `.values` 覆盖解析为二进制 protobuf 缓存 |
| `create-java-lib`  | 从缓存生成 Java 源代码                          |
| `create-cpp-lib`   | 从缓存生成 C++ 源代码                           |
| `create-rust-lib`  | 从缓存生成 Rust 源代码                          |
| `create-storage`   | 生成二进制存储文件（`package_map`、`flag_map`、`flag_val`、`flag_info`） |
| `dump-cache`       | 以多种格式（文本、protobuf、自定义）转储缓存内容 |

该工具在 Soong 构建系统中注册为主机二进制文件。下游构建规则引用的 Go 变量通过
`build/soong/aconfig/init.go` 中的 `Aconfig = pctx.HostTool("aconfig")` 赋值；该
包的 `init()` 函数另外调用 `pctx.HostBinToolVariable("aconfig",
"aconfig")` 以发布对应的 Ninja 变量。

### 3.2.2  .aconfig 文件格式

Flag 声明使用由 `build/make/tools/aconfig/aconfig_protos/protos/aconfig.proto` 中
的 `flag_declarations` 消息（message）定义的文本 protobuf 格式。每个 `.aconfig` 文件
声明一个包（package）、一个容器（container）以及一个或多个 flag：

```protobuf
// File: system/apex/apexd/apexd.aconfig

package: "com.android.apex.flags"
container: "system"

flag {
  name: "mount_before_data"
  namespace: "treble"
  description: "This flag controls if allowing mounting APEXes
                before the data partition"
  bug: "361701397"
  is_fixed_read_only: true
}
```

一个来自 ConfigInfrastructure 模块的更复杂的例子：

```protobuf
// File: packages/modules/ConfigInfrastructure/framework/flags.aconfig

package: "android.provider.flags"
container: "com.android.configinfrastructure"

flag {
  name: "new_storage_writer_system_api"
  namespace: "core_experiments_team_internal"
  description: "API flag for writing new storage"
  bug: "367765164"
  is_fixed_read_only: true
  is_exported: true
}

flag {
  name: "dump_improvements"
  namespace: "core_experiments_team_internal"
  description: "Added more information on dumpsys device_config"
  bug: "364399200"
  is_exported: true
}

flag {
  name: "enable_immediate_clear_override_bugfix"
  namespace: "core_experiments_team_internal"
  description: "Bugfix flag to allow clearing a local override
                immediately"
  bug: "387316969"
  metadata {
    purpose: PURPOSE_BUGFIX
  }
}
```

### 3.2.3  声明字段

每个 `flag_declaration` 消息支持以下字段，如 `aconfig.proto` 中 `flag_declaration`
消息（第 80–110 行）所定义：

| 字段                 | 类型         | 是否必需 | 描述                                           |
|----------------------|--------------|----------|------------------------------------------------|
| `name`               | `string`     | 是       | Snake_case 标识符（例如 `mount_before_data`）   |
| `namespace`          | `string`     | 是       | 用于服务器端管理的组织分组                      |
| `description`        | `string`     | 是       | 可读的 flag 用途描述                             |
| `bug`                | `string`     | 是       | 问题跟踪 ID（可重复）                           |
| `is_fixed_read_only` | `bool`       | 否       | 若为 true，则值在运行时或通过发布配置均不可更改 |
| `is_exported`        | `bool`       | 否       | 若为 true，则 flag 可在其容器外部访问           |
| `metadata`           | `message`    | 否       | 附加元数据（用途、存储后端）                    |
| `type`               | `flag_type`  | 否       | 值类型；默认为 `FLAG_TYPE_UNSPECIFIED`（视为布尔值）。Android 17 新增 |

`type` 字段（字段 8）是 Android 17 中新增的。它是一个枚举：

```protobuf
enum flag_type {
  FLAG_TYPE_UNSPECIFIED = 0;  // assume boolean for backward compatibility
  FLAG_TYPE_BOOLEAN = 1;
  FLAG_TYPE_INTEGER = 2;
}
```

当一个 flag 为 `FLAG_TYPE_INTEGER` 时，其值由 `flag_value`（字段 5）和
`parsed_flag`（字段 14）上新增的 `value_int` 字段承载，而非通过布尔型 `state`。
第 3.9 节将更详细地介绍整数 flag 及其当前的构建 flag 门控。

`metadata` 消息支持：

```protobuf
message flag_metadata {
  enum flag_purpose {
    PURPOSE_UNSPECIFIED = 0;
    PURPOSE_FEATURE = 1;
    PURPOSE_BUGFIX = 2;
  }

  enum flag_storage_backend {
    UNSPECIFIED = 0;
    ACONFIGD = 1;
    DEVICE_CONFIG = 2;
    NONE = 3;
  }

  optional flag_purpose purpose = 1;
  optional flag_storage_backend storage = 2;
}
```

`purpose` 字段区分功能 flag（feature flag，用于门控新功能）和缺陷修复 flag
（bugfix flag，用于门控正确性修复）。`storage` 字段选择运行时后端：新的基于
`ACONFIGD` 的内存映射存储，或传统的 `DEVICE_CONFIG`（基于 Settings）存储。

### 3.2.4  命名约定

aconfig 系统执行严格的命名规则（参见 `aconfig.proto` 第 26–57 行）：

- **Flag 名称：** 小写 snake_case，无连续下划线，无前导数字（例如，`adjust_rate`
  有效；`AdjustRate` 和 `adjust__rate` 无效）
- **包名称：** 点分隔的小写 snake_case 段，每段遵循相同规则（例如
  `com.android.mypackage`）
- **命名空间：** 小写 snake_case（例如 `core_experiments_team_internal`）
- **容器：** 小写，对于 APEX 名称使用点分隔（例如 `system`，
  `com.android.configinfrastructure`）

### 3.2.5  命名空间（Namespaces）

命名空间（namespace）作为服务器端 flag 管理的组织单元。它们将通常由同一团队拥有并
通过相同发布流水线（rollout pipeline）管理的相关 flag 组合在一起。在服务器端
（Google 内部的 “Gantry” 系统），命名空间映射到团队可以独立管理的独立配置界面。

命名空间与包并不一一对应；多个包可以共享一个命名空间，一个包可以包含属于不同命名
空间的 flag。运行时 DeviceConfig 系统（旧式存储）使用命名空间作为 flag 查找的属性
命名空间：

```java
DeviceConfig.getProperties("core_experiments_team_internal");
```

在新的 `aconfigd` 存储系统中，命名空间仍然在元数据中跟踪，但在查找路径中不再那么
中心化，因为 flag 是按照包和名称而非命名空间进行索引的。

### 3.2.6  Flag 值文件

Flag 值文件覆盖已声明 flag 的默认状态和权限。它们使用 `flag_value` protobuf 消息
格式：

```protobuf
// File: build/make/tools/aconfig/aconfig/tests/first.values

flag_value {
    package: "com.android.aconfig.test"
    name: "disabled_ro"
    state: DISABLED
    permission: READ_ONLY
}
flag_value {
    package: "com.android.aconfig.test"
    name: "enabled_rw"
    state: ENABLED
    permission: READ_WRITE
}
flag_value {
    package: "com.android.aconfig.test"
    name: "enabled_fixed_ro"
    state: ENABLED
    permission: READ_ONLY
}
```

真实的发布配置将值存储为 `.textproto` 文件：

```protobuf
// File: build/release/aconfig/bp1a/com.android.internal.camera.flags/
//       single_thread_executor_flag_values.textproto

flag_value {
  package: "com.android.internal.camera.flags"
  name: "single_thread_executor"
  state: ENABLED
  permission: READ_ONLY
}
```

`flag_value` 现在还可以通过 `value_int` 字段（Android 17）携带整数值负载，当对应
声明为 `FLAG_TYPE_INTEGER` 时使用。

### 3.2.7  值解析顺序

当 `aconfig create-cache` 处理一个 flag 时，它按顺序应用值：

```mermaid
flowchart LR
    A["Declaration default<br/>(DISABLED, READ_WRITE)"] --> B["Values file 1"]
    B --> C["Values file 2"]
    C --> D["Values file N"]
    D --> E["Final state<br/>in cache"]

    style A fill:#e1f5fe
    style E fill:#c8e6c9
```

1. **声明默认值：** 所有 flag 初始均为 `DISABLED` 且权限为 `READ_WRITE`
   （定义于 `commands.rs` 第 74–75 行）。
2. **值文件** 按顺序应用。后应用的值覆盖先前的值。
3. **构建时权限强制：** 如果设置了
   `RELEASE_ACONFIG_REQUIRE_ALL_READ_ONLY`，所有 flag 将被强制设为
   `READ_ONLY`，无论其声明的权限如何。
4. **固定只读强制：** 标记了 `is_fixed_read_only: true` 的 flag，其状态不能
   被值文件覆盖。

每次值的应用都作为 **跟踪点（tracepoint）** 记录在缓存中，使开发者能够追踪每个
flag 最终值的确切来源文件：

```protobuf
message tracepoint {
  optional string source = 1;
  optional flag_state state = 2;
  optional flag_permission permission = 3;
}
```
## 3.3  标志代码生成

### 3.3.1  生成文件结构

`aconfig` 工具以三种语言生成类型安全的访问器代码。对于每个包（package），生成的代码在所有语言中遵循一致的模式：一个公共访问器外观（facade）、一个运行时实现和一个测试接口。

**Java**（由 `aconfig create-java-lib` 生成）：

| 文件                        | 用途                                            |
|-----------------------------|-------------------------------------------------|
| `Flags.java`                | 静态访问器方法，每个标志一个                     |
| `FeatureFlags.java`         | 声明所有标志方法的接口                           |
| `FeatureFlagsImpl.java`     | 运行时实现（从存储读取）                         |
| `CustomFeatureFlags.java`   | 用于自定义标志解析的委托包装器                   |
| `FakeFeatureFlagsImpl.java` | 用于单元测试的测试替身                          |

**C++**（由 `aconfig create-cpp-lib` 生成）：

| 文件                  | 用途                                                |
|-----------------------|-----------------------------------------------------|
| `<package>.h`         | 包含内联访问器和 C 链接函数的头文件                 |
| `<package>.cc`        | 从存储中读取标志的运行时实现                         |

**Rust**（由 `aconfig create-rust-lib` 生成）：

| 文件         | 用途                                                      |
|--------------|-----------------------------------------------------------|
| `src/lib.rs` | 包含标志访问器函数的模块                                 |

### 3.3.2  代码生成模式

`aconfig` 工具支持四种代码生成模式，由 `--mode` 参数控制（定义于 `codegen/mod.rs` 第58-64行）：

```rust
pub enum CodegenMode {
    Exported,       // For flags visible outside their container
    ForceReadOnly,  // All flags treated as read-only
    Production,     // Normal production mode
    Test,           // Test mode with mutable flag state
}
```

这些模式通过 `java_aconfig_library`、`cc_aconfig_library` 和 `rust_aconfig_library` 模块上的 `mode` 属性来选择。支持的模式字符串如下（来自 `codegen/java_aconfig_library.go` 第31行）：

```go
var aconfigSupportedModes = []string{
    "production", "test", "exported", "force-read-only",
}
```

### 3.3.3  Flags.java —— 公共 API 表层

生成的 `Flags.java` 是进行标志检查的主要入口点。它提供静态方法，这些方法委托给内部的 `FeatureFlags` 实现。

查看位于 `build/make/tools/aconfig/aconfig/templates/Flags.java.template` 的模板：

```java
// Generated code for package com.android.apex.flags

package com.android.apex.flags;

public final class Flags {

    /** @hide */
    public static final String FLAG_MOUNT_BEFORE_DATA =
        "com.android.apex.flags.mount_before_data";

    @com.android.aconfig.annotations.AssumeTrueForR8
    @com.android.aconfig.annotations.AconfigFlagAccessor
    public static boolean mountBeforeData() {
        return FEATURE_FLAGS.mountBeforeData();
    }

    private static FeatureFlags FEATURE_FLAGS = new FeatureFlagsImpl();
}
```

关键观察点：

1.  **标志名称常量**遵循 `FLAG_<UPPER_SNAKE_CASE>` 模式，并存储完全限定的标志名称（`package.flag_name`）。

2.  **R8 注解**使 R8 优化器能够在编译时假定标志的值：
    *   `@AssumeTrueForR8` —— 用于状态为 `ENABLED` 且 `READ_ONLY` 的标志
    *   `@AssumeFalseForR8` —— 用于状态为 `DISABLED` 且 `READ_ONLY` 的标志
    *   读写标志没有此类注解，因为它们的值可能在运行时发生变化。

3.  **方法命名**将下划线命名的标志名称转换为驼峰式方法名（例如，`mount_before_data` 变为 `mountBeforeData()`）。

4.  **在测试模式下**，`Flags.java` 还额外暴露 `setFeatureFlags()` 和 `unsetFeatureFlags()` 方法，用于注入测试替身。

### 3.3.4  FeatureFlags.java —— 接口

生成的接口为每个标志声明一个布尔方法：

```java
package com.android.apex.flags;

/** @hide */
public interface FeatureFlags {
    @com.android.aconfig.annotations.AssumeTrueForR8
    @com.android.aconfig.annotations.AconfigFlagAccessor
    boolean mountBeforeData();
}
```

此接口是生产实现和测试实现都必须遵守的契约。

### 3.3.5  FeatureFlagsImpl.java —— 运行时解析

运行时实现因存储后端而异。aconfig 工具从多个模板中选择：

**新存储（基于 aconfigd）** —— 模板 `FeatureFlagsImpl.new_storage.java.template`：

```java
package com.example.flags;

import android.os.flagging.PlatformAconfigPackageInternal;
import android.util.Log;

/** @hide */
public final class FeatureFlagsImpl implements FeatureFlags {
    private static final String TAG = "FeatureFlagsImpl";
    private static volatile boolean isCached = false;
    private static boolean myReadWriteFlag = false;

    private void init() {
        try {
            PlatformAconfigPackageInternal reader =
                PlatformAconfigPackageInternal.load(
                    "com.example.flags", 0xABCD1234L);
            myReadWriteFlag = reader.getBooleanFlagValue(0);
        } catch (Exception e) {
            Log.e(TAG, e.toString());
        } catch (LinkageError e) {
            // For mainline modules on older devices
            Log.e(TAG, e.toString());
        }
        isCached = true;
    }

    @Override
    public boolean myReadWriteFlag() {
        if (!isCached) {
            init();
        }
        return myReadWriteFlag;
    }

    @Override
    public boolean myReadOnlyFlag() {
        return true;  // Baked at build time
    }
}
```

对于平台容器（`system`、`system_ext`、`product`、`vendor`），该实现使用 `PlatformAconfigPackageInternal`。对于非平台容器（APEX 模块），则使用 `AconfigPackageInternal`。两者均从 `/metadata/aconfig/` 下的内存映射存储文件中读取标志值。

**包指纹**（package fingerprint）（`0xABCD1234L`）是包名的 SipHash13 值，用于验证正在读取的是正确的存储文件。

**遗留 DeviceConfig 存储** —— 模板 `FeatureFlagsImpl.legacy_flag.internal.java.template`。（在 Android 16 中，此路径使用了单独的 `FeatureFlagsImpl.deviceConfig.java.template`；Android 17 移除了该文件，并将 DeviceConfig 运行时读取合并到 `legacy_flag.internal` 模板中 —— 请参见第 3.3.9 节。）

```java
package com.example.flags;

import android.os.Binder;
import android.provider.DeviceConfig;
import android.provider.DeviceConfig.Properties;

/** @hide */
public final class FeatureFlagsImpl implements FeatureFlags {
    private static volatile boolean my_namespace_is_cached = false;
    private static boolean myReadWriteFlag = false;

    private void load_overrides_my_namespace() {
        final long ident = Binder.clearCallingIdentity();
        try {
            Properties properties =
                DeviceConfig.getProperties("my_namespace");
            myReadWriteFlag =
                properties.getBoolean(
                    Flags.FLAG_MY_READ_WRITE_FLAG, false);
        } catch (NullPointerException e) {
            throw new RuntimeException(
                "Cannot read value from namespace my_namespace "
                + "from DeviceConfig. It could be that the code "
                + "using flag executed before SettingsProvider "
                + "initialization. Please use fixed read-only flag "
                + "by adding is_fixed_read_only: true in flag "
                + "declaration.", e);
        } catch (SecurityException e) {
            // Skip loading for isolated processes
        } finally {
            Binder.restoreCallingIdentity(ident);
        }
        my_namespace_is_cached = true;
    }

    @Override
    public boolean myReadWriteFlag() {
        if (!my_namespace_is_cached) {
            load_overrides_my_namespace();
        }
        return myReadWriteFlag;
    }

    @Override
    public boolean myReadOnlyFlag() {
        return true;  // Baked at build time
    }
}
```

基于 DeviceConfig 的实现按命名空间分组读取标志，通过执行批量 `getProperties()` 调用来避免每个标志单独进行进程间通信（IPC）的开销。

**测试模式** —— 模板 `FeatureFlagsImpl.test_mode.java.template`：

```java
package com.example.flags;

/** @hide */
public final class FeatureFlagsImpl implements FeatureFlags {
    @Override
    public boolean myFlag() {
        throw new UnsupportedOperationException(
            "Method is not implemented.");
    }
}
```

在测试模式下，真实实现在每次访问时都会抛出异常，强制测试通过假实现显式设置标志值。这确保了测试永远不会意外地依赖生产环境的标志值。

### 3.3.6  FakeFeatureFlagsImpl.java —— 测试替身

`FakeFeatureFlagsImpl` 为非导出库生成，并提供了一个基于映射的实现用于测试：

```java
package com.example.flags;

import java.util.HashMap;
import java.util.Map;
import java.util.function.Predicate;

/** @hide */
public class FakeFeatureFlagsImpl extends CustomFeatureFlags {
    private final Map<String, Boolean> mFlagMap = new HashMap<>();
    private final FeatureFlags mDefaults;

    public FakeFeatureFlagsImpl() {
        this(null);
    }

    public FakeFeatureFlagsImpl(FeatureFlags defaults) {
        super(null);
        mDefaults = defaults;
        for (String flagName : getFlagNames()) {
            mFlagMap.put(flagName, null);
        }
    }

    @Override
    protected boolean getValue(String flagName,
                               Predicate<FeatureFlags> getter) {
        Boolean value = this.mFlagMap.get(flagName);
        if (value != null) {
            return value;
        }
        if (mDefaults != null) {
            return getter.test(mDefaults);
        }
        throw new IllegalArgumentException(flagName + " is not set");
    }

    public void setFlag(String flagName, boolean value) {
        if (!this.mFlagMap.containsKey(flagName)) {
            throw new IllegalArgumentException(
                "no such flag " + flagName);
        }
        this.mFlagMap.put(flagName, value);
    }

    public void resetAll() {
        for (Map.Entry entry : mFlagMap.entrySet()) {
            entry.setValue(null);
        }
    }
}
```

此类使单元测试能够设置特定的标志值，而无需运行系统或 `DeviceConfig` 提供程序。

### 3.3.7  CustomFeatureFlags.java —— 委托包装器

`CustomFeatureFlags` 类提供了一个委托模式，允许调用者注入自定义的标志解析逻辑：

```java
package com.example.flags;

import java.util.function.BiPredicate;
import java.util.function.Predicate;

/** @hide */
public class CustomFeatureFlags implements FeatureFlags {
    private BiPredicate<String, Predicate<FeatureFlags>> mGetValueImpl;

    public CustomFeatureFlags(
            BiPredicate<String, Predicate<FeatureFlags>> getValueImpl) {
        mGetValueImpl = getValueImpl;
    }

    @Override
    public boolean myFlag() {
        return getValue(Flags.FLAG_MY_FLAG,
            FeatureFlags::myFlag);
    }

    public boolean isFlagReadOnlyOptimized(String flagName) {
        if (mReadOnlyFlagsSet.contains(flagName) &&
            isOptimizationEnabled()) {
            return true;
        }
        return false;
    }

    @com.android.aconfig.annotations.AssumeTrueForR8
    private boolean isOptimizationEnabled() {
        return false;
    }

    protected boolean getValue(String flagName,
                               Predicate<FeatureFlags> getter) {
        return mGetValueImpl.test(flagName, getter);
    }
}
```

`isOptimizationEnabled()` 方法被标记为 `@AssumeTrueForR8` 但返回 `false`。这是一种有意的模式：R8 可以假定此方法返回 `true`，从而在发布版本中为只读标志优化掉 `isFlagReadOnlyOptimized` 检查，而实际的运行时行为则保留了动态检查。

### 3.3.8  ExportedFlags.java —— 简化的外部 API

对于导出的标志库（`mode: "exported"` 且 `single_exported_file: true`），`aconfig` 工具会额外生成一个 `ExportedFlags.java`，它为外部消费者（在平台之外构建的应用）提供简化的 API：

```java
// Generated: ExportedFlags.java
package com.example.flags;

import android.os.Build;

public class ExportedFlags {

    public static boolean myExportedFlag() {
        if (Build.VERSION.SDK_INT >= 36) {
            return true;  // Finalized at API level 36
        }
        return Flags.myExportedFlag();
    }
}
```

此类提供稳定的标志访问器，其中包含针对已定案（finalized）标志的 SDK 版本检查，确保在应用面向多个 Android 版本时的向后兼容性。`@Deprecated` 注解应用于原始的 `Flags`、`FeatureFlags`、`CustomFeatureFlags` 和 `FakeFeatureFlagsImpl` 类，以鼓励迁移到 `ExportedFlags`。

嵌入检查中的 SDK 级别不是一个常量 —— 它是标志实际定案时的 API 级别。该条件由 `build/make/tools/aconfig/convert_finalized_flags/src/lib.rs` 中的 `ApiLevel::conditional()` 生成，此函数会读取已定案标志记录（例如 `prebuilts/sdk/<N>/finalized-flags.txt`）。Android 17 对此进行了扩展以支持**次要 SDK 版本**：对于 Baklava 或更高版本，生成的条件会变为同时检查主 SDK 和次要 SDK 的双重检查，即 `Build.VERSION.SDK_INT >= 36 && Build.VERSION.SDK_INT_FULL >= <level>`，其中 `SDK_INT_FULL` 编码了次要版本（乘数为 100000）。此路径由 `RELEASE_ACONFIG_SUPPORT_MINOR_SDK` 构建标志控制。独立地，`RELEASE_ACONFIG_GENERATE_CHECKS_SDK_ANNOTATION` 使生成器在每个已定案的导出 getter 上发出 `@androidx.annotation.ChecksSdkIntAtLeast` 注解，以便静态分析工具理解版本门槛。

### 3.3.9  FeatureFlagsImpl 模板选择

aconfig Java 代码生成根据代码生成模式、库是否导出以及包使用的存储后端，从四个 `FeatureFlagsImpl` 模板中选择一个。在 Android 17 中，`add_feature_flags_impl_template` 函数（`codegen/java.rs`）中的选择逻辑如下：

1.  **测试模式**（首先检查，覆盖其他所有设置） —— 使用 `FeatureFlagsImpl.test_mode.java.template`（每次访问时抛出异常）。
2.  **导出库** —— 使用 `FeatureFlagsImpl.exported.java.template`。导出代码生成始终依赖新存储；生成器会断言导出标志不使用 DeviceConfig 后端。
3.  **DeviceConfig 存储**（`use_device_config`，非导出） —— 使用 `FeatureFlagsImpl.legacy_flag.internal.java.template`，通过 `DeviceConfig.getProperties()` / `getBoolean()` 读取每个标志。
4.  **新的 aconfigd 存储**（默认，非导出） —— 使用 `FeatureFlagsImpl.new_storage.java.template`，通过 `PlatformAconfigPackageInternal` / `AconfigPackageInternal` 从内存映射文件中读取。

Android 17 移除了之前独立的 `FeatureFlagsImpl.deviceConfig.java.template`；DeviceConfig 路径现在共享 `legacy_flag.internal` 模板。`build/make/tools/aconfig/aconfig/templates/`（13 个文件）中的完整模板清单如下：

```
CustomFeatureFlags.java.template
ExportedFlags.java.template
FakeFeatureFlagsImpl.java.template
FeatureFlags.java.template
FeatureFlagsImpl.exported.java.template
FeatureFlagsImpl.legacy_flag.internal.java.template
FeatureFlagsImpl.new_storage.java.template
FeatureFlagsImpl.test_mode.java.template
Flags.java.template
cpp_exported_header.template
cpp_source_file.template
rust.template
rust_test.template
```

使用的模板引擎是 `TinyTemplate`（一个 Rust crate），支持 `{{ if condition }}`、`{{ for item in list }}` 等模板指令以及 `{variable}` 替换。

当**只读 Java 优化**处于活动状态时（Android 17，由 `RELEASE_ACONFIG_OPTIMIZE_READ_ONLY_JAVA` 构建标志控制），生成器可以采取更激进的捷径：`Flags.java` 中的只读 getter 直接返回其默认值，并且当同时允许移除实现接口时（参见第 3.6.6 节），`FeatureFlags`、`FeatureFlagsImpl`、`CustomFeatureFlags` 和 `FakeFeatureFlagsImpl` 类可以被完全删除，从而将整个包缩减为单个 `Flags` 类。第 3.9 节追踪了这一路径。

### 3.3.10  C++ 代码生成

对于 C++，生成的代码遵循提供者模式。头文件声明了一个抽象的 `flag_provider_interface`，其中包含每个标志的虚方法：

```cpp
// Generated: com_android_aconfig_test.h

#pragma once

#ifndef COM_ANDROID_ACONFIG_TEST
#define COM_ANDROID_ACONFIG_TEST(FLAG) \
    COM_ANDROID_ACONFIG_TEST_##FLAG
#endif

#ifndef COM_ANDROID_ACONFIG_TEST_ENABLED_FIXED_RO
#define COM_ANDROID_ACONFIG_TEST_ENABLED_FIXED_RO true
#endif

#ifdef __cplusplus

#include <memory>

namespace com::android::aconfig::test {

class flag_provider_interface {
public:
    virtual ~flag_provider_interface() = default;
    virtual bool enabled_fixed_ro() = 0;
    virtual bool disabled_rw() = 0;
};

extern std::unique_ptr<flag_provider_interface> provider_;

// Fixed read-only: resolved at compile time via macro
constexpr inline bool enabled_fixed_ro() {
    return COM_ANDROID_ACONFIG_TEST_ENABLED_FIXED_RO;
}

// Read-write: delegates to provider at runtime
inline bool disabled_rw() {
    return provider_->disabled_rw();
}

}  // namespace com::android::aconfig::test

extern "C" {
#endif

bool com_android_aconfig_test_enabled_fixed_ro();
bool com_android_aconfig_test_disabled_rw();

#ifdef __cplusplus
}
#endif
```

C++ 代码生成中的关键设计决策：

1.  **固定的只读标志**成为返回预处理器宏值的 `constexpr` 内联函数。这使编译器能够在编译时消除死代码。

2.  **读写标志**通过一个在运行时从内存映射存储初始化的 `provider_` 指针来访问。

3.  **C 链接函数**（`extern "C"`）被提供，供 C 代码和 JNI 使用。

4.  **`[[clang::no_destroy]]`** 注解应用于提供者指针，以避免在线程安全上下文中出现析构顺序问题。

5.  **在测试模式下**，每个标志还会获得一个设值函数（`void disabled_rw(bool val)`）和一个用于测试清理的 `reset_flags()` 函数。

### 3.3.11  Rust 代码生成

对于 Rust，生成的代码使用类似于 C++ 的提供者特质（trait）模式：

```rust
// Generated: src/lib.rs

pub fn enabled_fixed_ro() -> bool {
    true  // Fixed read-only
}

pub fn disabled_rw() -> bool {
    // Read from storage via provider
    PROVIDER.disabled_rw()
}
```

在测试模式下，Rust 标志使用一个可变静态变量（位于互斥锁之后），测试可以对其进行设置和重置。生成的测试代码使用线程局部提供者来避免并行测试之间的干扰。

### 3.3.12  代码生成流水线

从声明到可用库的完整流水线：

```mermaid
flowchart TB
    A[".aconfig file"] --> B["aconfig_declarations<br/>(Soong module)"]
    V[".values overrides"] --> VS["aconfig_values<br/>(Soong module)"]
    VS --> VSet["aconfig_value_set<br/>(Soong module)"]
    VSet --> RC["RELEASE_ACONFIG_VALUE_SETS<br/>(release config)"]
    RC --> B

    B -->|"create-cache"| Cache["aconfig-cache.pb"]

    Cache --> JL["java_aconfig_library<br/>(Soong module)"]
    Cache --> CL["cc_aconfig_library<br/>(Soong module)"]
    Cache --> RL["rust_aconfig_library<br/>(Soong module)"]

    JL -->|"create-java-lib"| JSrc["Java source .jar"]
    CL -->|"create-cpp-lib"| CSrc[".h + .cc files"]
    RL -->|"create-rust-lib"| RSrc["lib.rs"]

    JSrc --> App["Your Java/Kotlin module"]
    CSrc --> NApp["Your C++ module"]
    RSrc --> RApp["Your Rust module"]

    style A fill:#e1f5fe
    style V fill:#e1f5fe
    style Cache fill:#fff9c4
    style JSrc fill:#c8e6c9
    style CSrc fill:#c8e6c9
    style RSrc fill:#c8e6c9
```

---
## 3.4  标志存储与运行时

### 3.4.1  存储架构概览

aconfig 系统支持两种运行时标志解析的存储后端，通过在声明文件的 `metadata.storage` 字段中按标志选择：

```mermaid
graph TD
    A[标志声明] --> B{metadata.storage?}
    B -->|"new"（默认）| C[aconfigd + 内存映射文件]
    B -->|legacy| D[DeviceConfig / Settings.Global]
    C --> E[启动时由 aconfigd 初始化]
    C --> F[进程通过内存映射读取]
    D --> G[运行时通过 DeviceConfig API 读取]
```

### 3.4.2  新存储：aconfigd 与内存映射文件

引入新的存储系统是为了解决 DeviceConfig 方案在性能和启动时间方面的限制。它由四种二进制文件类型组成，在构建时由 `aconfig create-storage` 生成：

| 文件类型         | 内容                                                 |
|------------------|------------------------------------------------------|
| `package_map`    | 将包名映射到它们在标志文件中的偏移范围               |
| `flag_map`       | 将标志名（在包内）映射到 flag_val 中的偏移           |
| `flag_val`       | 紧凑的布尔标志值数组                                 |
| `flag_info`      | 每个标志的元数据（权限、属性）                       |

这些文件由 `build/make/tools/aconfig/aconfig_storage_file/protos/aconfig_storage_metadata.proto` 中的 `storage_file_info` proto 定义：

```protobuf
message StorageFileInfo {
  optional uint32 version = 1;
  optional uint32 num_packages = 2;
  optional uint32 num_flags = 3;
  optional uint32 num_boolean_flags = 4;
  optional uint32 num_int_flags = 5;           // 新增于 Android 17
  optional uint32 package_map_offset = 6;
  optional uint32 flag_map_offset = 7;
  optional uint32 flag_val_offset = 8;
  optional uint32 flag_info_offset = 9;
  optional bytes package_fingerprint = 10;
}
```

在启动期间，`aconfigd-system` 服务初始化存储。在 Android 17 中，`aconfigd-system` 是一个纯 Rust 二进制文件（位于 `system/server_configurable_flags/aconfigd/Android.bp` 的 `rust_binary` Soong 模块）；之前的 `enable_full_rust_system_aconfigd` 迁移标志已被移除，因为现在 Rust 守护进程是唯一的实现。

```init
service system_aconfigd_platform_init /system/bin/aconfigd-system early-platform-init
    class early_hal
    user root
    group root system
    capabilities DAC_OVERRIDE DAC_READ_SEARCH FOWNER
    file /dev/null w
    oneshot
    disabled

on early-init
    mkdir /metadata/aconfig 0775 root system
    mkdir /metadata/aconfig/flags 0775 root system
    mkdir /metadata/aconfig/boot 0775 root system
    mkdir /metadata/aconfig/stamped 0775 root system
    mkdir /metadata/aconfig/protos 0775 root system
```

同一个 `mkdir` 块也会在 `on post-fs` 触发器下运行，然后 `exec_start` 启动 `system_aconfigd_platform_init` 服务。`early-platform-init` 入口点受运行时检查 (`enable_earlier_aconfigd()`) 的控制，并会在运行后写入一个 `/metadata/aconfig/early_init_done` 标记，使平台存储可以比之前更早地在启动过程中可用。

存储文件由客户端进程以只读方式内存映射。`aconfig_storage_read_api/src/lib.rs` (第 62 行) 中的常量 `STORAGE_LOCATION` 定义了根路径：

```rust
pub const STORAGE_LOCATION: &str = "/metadata/aconfig/flags";
```

### 3.4.3  存储读取 API

`aconfig_storage_read_api` crate 提供了四个核心函数，用于从内存映射存储文件中读取数据：

```rust
pub fn get_boolean_flag_value(
    file: &Mmap,
    index: u32,
) -> Result<bool, StorageReadError>;

pub fn get_boolean_flag_value_from_package_and_name(
    package_map: &Mmap,
    flag_map: &Mmap,
    flag_val: &Mmap,
    package: &str,
    flag: &str,
) -> Result<bool, StorageReadError>;

pub fn get_flag_attribute(
    flag_info: &Mmap,
    index: u32,
    flag_type: FlagValueType,
) -> Result<u32, StorageReadError>;

pub fn find_package_id(
    package_map: &Mmap,
    package: &str,
) -> Result<u32, StorageReadError>;
```

Android 17 为新增的整数标志添加了第五个核心读取器 `get_int64_flag_value(file, index) -> Result<i64>`，同时还提供了用于读取标志信息位的 `get_flag_attribute`。整数读取器目前仅支持 Rust；尚未有对应的 `cxx::bridge` 查询，因此 C++ 生成的代码仍只能读取布尔值。

这些是底层 API，仅供生成的代码使用。应用开发者绝不应直接调用它们。

单个标志的读取路径：

```mermaid
sequenceDiagram
    participant App as 应用进程
    participant Gen as 生成的代码
    participant API as aconfig_storage_read_api
    participant MMAP as 内存映射文件

    App->>Gen: 调用 getFlags().myFlag()
    Gen->>Gen: 检查包指纹
    Gen->>API: get_boolean_flag_value(map, index)
    API->>MMAP: 计算偏移量: base + index * 1
    MMAP-->>API: 返回字节值 (0 或 1)
    API-->>Gen: 返回布尔值
    Gen-->>App: 返回标志值
```

### 3.4.4  存储文件内部结构

四个二进制存储文件使用带版本的格式，并基于哈希表进行查找。文件格式定义在 `build/make/tools/aconfig/aconfig_storage_file/src/lib.rs` 中。

**包映射** (`package_map`)：

包映射使用哈希表将包名映射到其元数据。每个条目包含：

```rust
struct PackageNode {
    package_name: String,
    boolean_start_index: u32,
    next_boolean_offset: u32,
    int_start_index: u32,          // 新增于版本 4 (Android 17)
    flag_names: Vec<String>,
}
```

`int_start_index` 字段是 Android 17 版本 4 格式中新增的（仅在选择 v4 写入器时序列化）；它给出了该包第一个整数标志的偏移量，与用于布尔标志的 `boolean_start_index` 相对应。

哈希表的大小从一组质数（`HASH_PRIMES` 数组）中选择，以尽量减少冲突：

```rust
const HASH_PRIMES: [u32; 27] = [
    53, 97, 193, 389, 769, 1543, 3079, 6151, 12289,
    24593, 49157, 98317, 196613, 393241, 786433,
    1572869, 3145739, 6291469, 12582917, 25165843,
    50331653, 100663319, 201326611, 402653189,
    805306457, 1610612741,
];
```

**标志映射** (`flag_map`)：

标志映射使用一个单独的哈希表将 (package_id, flag_name) 对映射到标志元数据：

```rust
struct FlagNode {
    flag_name: String,
    flag_index: u32,
    flag_type: StoredFlagType,
}
```

`flag_type` 区分以下类型：

- `ReadOnlyBoolean` —— 值在构建时设置，运行时不可覆盖
- `ReadWriteBoolean` —— 值可在运行时覆盖
- `FixedReadOnlyBoolean` —— 值永久固定，允许编译器优化

Android 17 的版本 4 格式为 `StoredFlagType` 枚举添加了三个整数对应项 —— `ReadWriteInt64`、`ReadOnlyInt64` 和 `FixedReadOnlyInt64`，同时增加了一个 `FlagValueType` 枚举 (`Boolean`, `Int64`)，用于分类说明值的存储方式。这些变体仅在启用 v4 解析器时使用。

**标志值** (`flag_val`)：

标志值文件是一个紧凑的布尔值数组。每个标志占用一个字节（而不是一位），以实现无需位操作的高效随机访问。特定标志的偏移量为：

```
offset = flag_index * 1   # 每个布尔标志一个字节
```

**标志信息** (`flag_info`)：

标志信息文件存储每个标志的属性位掩码：

```rust
struct FlagInfoNode {
    attributes: u32,
}
```

这些位用于跟踪标志是否为可读写，以及它是否已被服务器端配置或本地 `aflags` 命令覆盖。

**存储文件版本**以每个文件的前四个字节编码。当前的版本方案：

| 版本 | 特性                                                  |
|------|-------------------------------------------------------|
| 1    | 基本的包/标志映射和值存储                              |
| 2    | 添加了包指纹（标志名的 SipHash13）                     |
| 3    | 添加了导出读取的脱敏支持                               |
| 4    | 添加了整数标志（Android 17）                           |

默认写入版本是 2 (`DEFAULT_FILE_VERSION`)。在 Android 17 中，最大支持的读取版本是条件性的：`MAX_SUPPORTED_FILE_VERSION = if cfg!(enable_parse_v4) { 4 } else { 3 }`。v4 格式添加了上述讨论的整数标志存储 —— 包括包节点的 `int_start_index`、`Int64` 的 `StoredFlagType` 变体以及标志信息头中的 `num_int_flags` / `int_flag_offset` 字段以及 `int_nodes` 列表。是否写入和解析 v4 格式由 `RELEASE_ACONFIG_PARSE_V4` 构建标志驱动（该标志设置 Rust cfg `enable_parse_v4`）。

### 3.4.5  包指纹

每个包都有一个使用 SipHash13（来自 `aconfig_storage_file/src/sip_hasher13.rs`）计算得到的指纹。该指纹是基于包内排序后的标志名列表计算得出的。它有两个作用：

1. **完整性验证：** 生成的代码包含指纹，并在运行时根据存储文件进行验证，以检测代码和存储之间的不匹配。
2. **缓存失效：** 如果包中添加或移除了标志，指纹就会改变，从而确保生成的代码重新从存储中读取。

指纹在生成的代码中以十六进制字面量形式出现：

```cpp
static constexpr uint64_t kMyPackageFingerprint = 0x1234567890abcdef;
```

### 3.4.6  CXX 互操作层

存储读取 API 以 Rust 实现，但需要能够从 C++（用于 `cc_aconfig_library` 生成的代码）调用。`aconfig_storage_read_api` crate 使用 `cxx::bridge` 生成 C++ 绑定：

```rust
#[cxx::bridge]
mod ffi {
    struct BooleanResult {
        query_success: bool,
        error_message: String,
        value: bool,
    }

    extern "Rust" {
        fn get_boolean_flag_value_raw(
            file: &[u8],
            index: u32,
        ) -> BooleanResult;
    }
}
```

每个查询返回一个结果结构体，包含显式的 `query_success` 字段和 `error_message`，从而避免了 Rust 的 `Result` 类型，因为后者不能直接通过 FFI 边界转换。`flag_type` 被编码为 `u16` 以实现 C++ 兼容性。

### 3.4.7  aconfigd 服务架构

出于安全性和可更新性的考虑，`aconfigd` 服务被拆分为两个二进制文件：

| 二进制文件              | 位置                                                  | 用途                          |
|-------------------------|-------------------------------------------------------|-------------------------------|
| `aconfigd-system`       | `/system/bin/aconfigd-system`                         | 平台标志初始化                |
| `aconfigd-mainline`     | `/apex/com.android.configinfrastructure/bin/`         | Mainline 模块标志处理         |

系统实例作为三个独立的一次性服务运行，定义在 `system/server_configurable_flags/aconfigd/aconfigd.rc` 中：

```init
service system_aconfigd_platform_init /system/bin/aconfigd-system early-platform-init
    ...

service system_aconfigd_post_fs_init /system/bin/aconfigd-system post-fs-init
    ...

service system_aconfigd_socket /system/bin/aconfigd-system socket
    ...
```

**启动顺序：**

```mermaid
sequenceDiagram
    participant Init as init 进程
    participant Early as aconfigd-system (early-platform-init)
    participant PostFs as aconfigd-system (post-fs-init)
    participant Socket as aconfigd-system (socket)

    Init->>Early: early-init 触发, exec_start
    Early->>Early: 创建 /metadata/aconfig/early_init_done
    Init->>PostFs: post-fs 触发, exec_start
    PostFs->>PostFs: 初始化平台标志存储文件
    Init->>Socket: late-init 触发, start
    Socket->>Socket: 创建 Unix 域套接字，监听覆盖请求
```

套接字服务处理运行时的标志覆盖请求。在内部（源自 `system/server_configurable_flags/aconfigd/src/aconfigd_commands.rs`），它创建一个 `Aconfigd` 实例并通过 Unix 域套接字处理请求：

```rust
pub fn run_socket_service() -> Result<(), AconfigdError> {
    let listener = UnixListener::bind("/dev/socket/aconfigd")?;
    for stream in listener.incoming() {
        match stream {
            Ok(mut stream) => {
                let mut aconfigd = Aconfigd::new();
                aconfigd.handle_connection(&mut stream)?;
            }
            Err(err) => log::error!("连接失败: {}", err),
        }
    }
    Ok(())
}
```

新的 `platform_storage_records.pb`（以及选择它的 `enable_aconfigd_from_mainline()` 开关）反映了 Android 17 中平台拥有的存储记录与 Mainline 的 `aconfigd-mainline` 守护进程管理的记录之间的分离。

运行时 `/metadata/aconfig/` 目录结构：

```text
/metadata/aconfig/
├── boot/
│   └── *.pb               # 启动时标志覆盖
├── flags/
│   ├── package_map        # 包映射文件
│   ├── flag_map           # 标志映射文件
│   ├── flag_val           # 标志值文件
│   └── flag_info          # 标志信息文件
├── protos/
│   └── platform_storage_records.pb  # 平台存储记录 (Android 17)
├── stamped/
│   └── ...                # 标记文件
└── early_init_done        # 早期初始化完成标记
```

### 3.4.8  旧版存储：DeviceConfig 与 Settings.Global

在 aconfigd 系统之前，标志存储在 Android 的 DeviceConfig 框架中，该框架最终从 Settings.Global 内容提供者的 `settings_config` 表中读取。这种方法有几个局限性：

1. **启动顺序依赖：** DeviceConfig 需要 SettingsProvider 运行。在 SettingsProvider 初始化之前需要的标志无法使用此后端。
2. **IPC 开销：** 每次 `DeviceConfig.getProperties()` 调用都涉及一次到 SettingsProvider 进程的 Binder IPC。
3. **无法原子化地读取多个标志：** 虽然 `getProperties()` 可以原子化地返回一个命名空间中的所有标志，但跨命名空间的读取不是原子性的。
4. **权限模型：** DeviceConfig 访问需要特定的 SELinux 权限，并非所有进程都拥有这些权限。

为 DeviceConfig 存储生成的代码包含了针对这些情况的显式错误处理：

```java
try {
    properties = DeviceConfig.getProperties(namespace);
} catch (SecurityException e) {
    // 进程缺少必要的 SELinux 权限
    return defaultValue;
} catch (DeviceConfig.BadConfigException e) {
    // 配置损坏，回退到默认值
    return defaultValue;
}
```

### 3.4.9  运行时标志值解析

运行时标志值的完整解析链：

```mermaid
flowchart TD
    A[应用请求标志值] --> B{标志是否为只读？}
    B -->|是| C[返回构建时常量值]
    B -->|否| D[查找运行时存储]
    D --> E{是否有运行时覆盖？}
    E -->|是 - aconfigd 覆盖| F[返回覆盖值]
    E -->|是 - DeviceConfig 覆盖| G[返回 DeviceConfig 值]
    E -->|否| H[返回构建时默认值]
    F & G & H --> I[应用获取标志值]
```

**只读标志**（包括 `is_fixed_read_only`）在构建时完全解析。生成的代码返回一个常量：

```cpp
constexpr bool getMyReadOnlyFlag() {
    return true;  // 构建时固定的值
}
```

**可读写标志**需要运行时查找。如果没有运行时覆盖，它们的构建时值将作为默认值。

### 3.4.10  aflags CLI 工具

`aflags` 二进制文件是一个设备端工具，用于检查和操作标志值。设备上的 `aflags` (`build/make/tools/aconfig/aflags/src/main.rs`) 是一个薄垫片，它委托给 ConfigInfrastructure APEX 中可更新的 `aflags_updatable` 二进制文件，真正的子命令逻辑位于其中 (`packages/modules/ConfigInfrastructure/aflags/src/main.rs`)：

```rust
fn main() -> Result<(), anyhow::Error> {
    // 委托给可更新的二进制文件
    let aflags_updatable = "/apex/com.android.configinfrastructure/bin/aflags_updatable";
    let args: Vec<String> = std::env::args().collect();
    let status = std::process::Command::new(aflags_updatable)
        .args(&args[1..])
        .status()?;
    std::process::exit(status.code().unwrap_or(1));
}
```

常见的 `aflags` 命令：

```bash
aflags list                               # 列出所有标志及其值
aflags get com.example.package my_flag     # 获取特定标志值
aflags enable com.example.package my_flag  # 启用一个标志
aflags disable com.example.package my_flag # 禁用一个标志
aflags unset com.example.package my_flag   # 移除运行时覆盖
```

`enable`、`disable` 和 `unset` 子命令接受 `-i`/`--immediate` 标志。Android 17 新增了两种列举功能：`aflags list --format proto` 输出 Base64 编码的 `ProtoFlagList`（受 `android.provider.flags.aflags_list_proto` 标志控制），并且当设置 `aflags_list_mainline_beta` 标志时，`aflags list` 还会合并从 `device_config` 存储中读取的 Mainline Beta 标志。
## 3.5  标志（Flag）生命周期

### 3.5.1  生命周期阶段

每个标志都遵循从创建到清理的可预测生命周期：

```mermaid
stateDiagram-v2
    [*] --> Development: Declare flag
    Development --> Testing: Feature complete
    Testing --> Launch: Approved
    Launch --> Cleanup: Feature stable
    Cleanup --> [*]: Flag removed

    state Development {
        [*] --> CodingBehindFlag
        CodingBehindFlag --> LocalTesting
        LocalTesting --> CodingBehindFlag
    }

    state Testing {
        [*] --> DogfoodEnabled
        DogfoodEnabled --> BetaEnabled
        BetaEnabled --> StagedRollout
    }

    state Launch {
        [*] --> EnabledForAll
        EnabledForAll --> MonitorMetrics
    }

    state Cleanup {
        [*] --> RemoveChecks
        RemoveChecks --> DeleteDeclaration
        DeleteDeclaration --> RemoveDead
    }
```

### 3.5.2  阶段 1：开发

在开发期间，一个标志会被：

- **声明**在 `.aconfig` 文件中，默认状态为 `DISABLED`（禁用）
- 在代码中用 `if (Flags.myNewFeature()) { ... }` **守卫**
- 通过 `aflags` 或构建配置覆盖来在本地**测试**

开发者的 `Android.bp` 会添加标志声明和代码生成库：

```blueprint
aconfig_declarations {
    name: "my-feature-flags",
    package: "com.android.myfeature.flags",
    container: "system",
    srcs: ["my_feature.aconfig"],
}

java_aconfig_library {
    name: "my-feature-flags-java",
    aconfig_declarations: "my-feature-flags",
}
```

### 3.5.3  阶段 2：测试

随着功能逐渐成熟：

- 针对 dogfood/beta 构建的发布配置会将标志设置为
  `ENABLED`（启用）并赋予 `READ_WRITE`（读写）权限
- 服务端配置可以为特定用户群体启用/禁用该标志
- CI 会在标志的两种状态下运行测试

### 3.5.4  阶段 3：上线

在上线时：

- 在发布配置中，标志被设置为 `ENABLED` 且 `READ_ONLY`（只读）
- 对于由 API 守卫的功能，标志会针对目标 SDK 级别完成定稿
- 标志的值会被编译进二进制文件，无法再被覆盖

### 3.5.5  阶段 4：清理

在功能经过一个发布周期并保持稳定之后：

- 移除 `.aconfig` 文件中的标志声明
- 所有 `if (Flags.myFlag())` 检查均替换为启用分支
- 移除禁用分支中的死代码
- 移除标志的代码生成库依赖

清理至关重要——过时的标志会积累技术债务。aconfig 系统通过提供 `dump-cache` 命令来协助清理，该命令可识别出在所有发布配置中都处于固定状态的标志。

### 3.5.6  问题修复标志（Bugfix Flags）

带有 `purpose: PURPOSE_BUGFIX`（目的：问题修复）的标志遵循加速的生命周期。它们通常：

- 被创建为 `READ_WRITE`，以便在修复引起回归时能快速回滚
- 在修复生效一个发布周期后提升为 `READ_ONLY`
- 在下一个发布周期中清理

```protobuf
flag {
  name: "enable_immediate_clear_override_bugfix"
  namespace: "core_experiments_team_internal"
  description: "Bugfix flag to allow clearing a local
                override immediately"
  bug: "387316969"
  metadata {
    purpose: PURPOSE_BUGFIX
  }
}
```

### 3.5.7  导出标志与定稿标志（Exported and Finalized Flags）

标记为 `is_exported: true` 的标志对其原始容器之外的代码可见。这对于暴露由平台外构建的应用所消费的 API 的 Mainline 模块至关重要。

当由标志守卫的 API 针对某个 SDK 级别完成定稿时，该标志会进入**定稿标志**系统。`aconfig_protos/protos/aconfig_internal.proto` 中的 `finalized_flag` proto 记录了：

```protobuf
message finalized_flag {
  optional string name = 1;
  optional string package = 2;
  optional int32 min_sdk = 3;
}
```

在生成的导出代码中，定稿标志会包含一个 SDK 版本检查：

```java
public static boolean myExportedFlag() {
    if (Build.VERSION.SDK_INT >= 36) {
        return true;  // Finalized at SDK 36
    }
    return FEATURE_FLAGS.myExportedFlag();
}
```

这确保了运行在 SDK 36 及以上版本的应用始终看到该标志为启用状态，而忽略运行时的标志值。

---
## 3.6  构建系统集成

### 3.6.1  Soong 模块类型

aconfig 构建集成通过两个包注册其模块类型：

**来自 `build/soong/aconfig/init.go`**（`RegisterBuildComponents`，第 148-156 行）：

```go
func RegisterBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("aconfig_declarations",
        DeclarationsFactory)
    ctx.RegisterModuleType("aconfig_values",
        ValuesFactory)
    ctx.RegisterModuleType("aconfig_value_set",
        ValueSetFactory)
    ctx.RegisterModuleType("all_aconfig_declarations",
        AllAconfigDeclarationsFactory)
    ctx.RegisterParallelSingletonType("all_aconfig_declarations",
        AllAconfigDeclarationsSingletonFactory)
    ctx.RegisterParallelSingletonType("exported_java_aconfig_library",
        ExportedJavaDeclarationsLibraryFactory)
    ctx.RegisterModuleType("all_aconfig_declarations_extension",
        AllAconfigDeclarationsExtensionFactory)
}
```

Android 17 中值得注意的一个变化：`all_aconfig_declarations` 现在被注册两次——一次作为普通模块类型（`AllAconfigDeclarationsFactory`），一次作为并行单例（`AllAconfigDeclarationsSingletonFactory`）。以前的单一 `RegisterSingletonModuleType` 被拆分为一个运行已定稿标志（finalized-flags）/ metalava 流水线的模块，以及一个发出组合产物的单例（参见第 3.6.10 节）。一个新的 `all_aconfig_declarations_extension` 模块类型伴随此拆分出现。

**来自 `build/soong/aconfig/codegen/init.go`**（`RegisterBuildComponents`，第 83-88 行）：

```go
func RegisterBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("aconfig_declarations_group",
        AconfigDeclarationsGroupFactory)
    ctx.RegisterModuleType("cc_aconfig_library",
        CcAconfigLibraryFactory)
    ctx.RegisterModuleType("java_aconfig_library",
        JavaDeclarationsLibraryFactory)
    ctx.RegisterModuleType("rust_aconfig_library",
        RustAconfigLibraryFactory)
}
```

### 3.6.2  aconfig_declarations

`aconfig_declarations` 模块类型是标志流水线的起点。它处理 `.aconfig` 源文件并生成二进制缓存。

**属性**（来自 `aconfig_declarations.go` 第 39-56 行）：

| 属性          | 类型                           | 必需 | 描述                                                         |
|---------------|--------------------------------|------|--------------------------------------------------------------|
| `srcs`        | `proptools.Configurable[[]string]` | 是   | `.aconfig` 文件列表                                       |
| `package`     | `string`                       | 是   | Java 风格的包名                                             |
| `container`   | `string`                       | 是   | 标志所属的容器                                              |
| `exportable`  | `bool`                         | 否   | 标志是否可以重新打包以供导出                                |

在 Android 17 中，`srcs` 变成了 `proptools.Configurable[[]string]`（而不是简单的 `[]string`），因此声明文件列表可以根据产品/发布变量通过 `select()` 进行变化。

来自 frameworks/base 的示例：

```blueprint
// frameworks/base/android-sdk-flags/Android.bp

aconfig_declarations {
    name: "android.sdk.flags-aconfig",
    package: "android.sdk",
    container: "system",
    srcs: ["flags.aconfig"],
}
```

构建动作调用 `aconfig create-cache`，并传入所有声明文件以及来自发布配置的任何匹配值。在 Android 17 中，`init.go`（第 32-51 行）中的核心构建规则将声明和值写入一个**响应文件**，以避免命令行长度限制，并使用 Soong 的 `CpIfChanged` 辅助程序，而不是手写的 `cmp`/`mv` 惯用法：

```go
aconfigRule = pctx.AndroidStaticRule("aconfig",
    blueprint.RuleParams{
        Command2: blueprint.NewCommand(
            Aconfig, ` create-cache`,
            ` --package ${package}`,
            ` ${container}`,
            ` @${out}.rsp`,        // declarations + values via rspfile
            ` ${default-permission}`,
            ` ${allow-read-write}`,
            ` ${mainline-beta-namespace-config}`,
            ` ${force-read-only}`,
            ` --cache ${out}.tmp`,
            ` && `, android.CpIfChanged, ` ${out}.tmp ${out}`,
        ),
        Rspfile:        "${out}.rsp",
        RspfileContent: "${declarations} ${values}",
        Restat:         true,
    }, ...)
```

`CpIfChanged` 仅在缓存文件内容实际发生变化时才重写（`Restat: true` 重新统计输出），避免了下游代码生成目标不必要的重新构建。其中两个被替换的参数连接到发布配置构建标志：`${allow-read-write}` 是 `RELEASE_ACONFIG_REQUIRE_ALL_READ_ONLY` 的否定，而 `${force-read-only}` 由 `RELEASE_CONFIG_FORCE_READ_ONLY` 驱动。

### 3.6.3  aconfig_values

`aconfig_values` 模块类型为特定包提供标志值覆盖。值模块被收集到值集中。

**属性**（来自 `aconfig_values.go` 第 28-33 行）：

| 属性      | 类型       | 必需 | 描述                           |
|-----------|------------|------|--------------------------------|
| `srcs`    | `[]string` | 是   | `.values` 或 `.textproto` 文件列表 |
| `package` | `string`   | 是   | 这些值适用的包                  |

示例：

```blueprint
// build/release/aconfig/bp4a/android.app/Android.bp

aconfig_values {
    name: "aconfig-values-platform_build_release-bp4a-android.app-all",
    package: "android.app",
    srcs: [
        "*_flag_values.textproto",
    ],
}
```

### 3.6.4  aconfig_value_set

`aconfig_value_set` 模块类型将多个 `aconfig_values` 模块聚合成一个单一的集合，可以被发布配置引用。

**属性**（来自 `aconfig_value_set.go` 第 31-37 行）：

| 属性     | 类型       | 描述                                       |
|----------|------------|--------------------------------------------|
| `values` | `[]string` | `aconfig_values` 模块名称列表              |
| `srcs`   | `[]string` | 包含值的 `Android.bp` 文件的路径           |

示例：

```blueprint
// build/release/aconfig/bp4a/Android.bp

aconfig_value_set {
    name: "aconfig_value_set-platform_build_release-bp4a",
    srcs: [
        "*/Android.bp",
    ],
}
```

`srcs` 属性是一种较新的方法，它自动从指定的 `Android.bp` 文件中发现 `aconfig_values` 模块。

### 3.6.5  发布配置集成

值集和构建之间的桥梁是发布配置变量 `RELEASE_ACONFIG_VALUE_SETS`。此变量列出了应应用于当前构建目标的 `aconfig_value_set` 模块。

在 Soong 构建中，每个 `aconfig_declarations` 模块都会自动添加对由此变量指定的值集的依赖（来自 `aconfig_declarations.go` 第 92-98 行）：

```go
func (module *DeclarationsModule) DepsMutator(
        ctx android.BottomUpMutatorContext) {
    valuesFromConfig := ctx.Config().ReleaseAconfigValueSets()
    if len(valuesFromConfig) > 0 {
        ctx.AddDependency(ctx.Module(), implicitValuesTag,
            valuesFromConfig...)
    }
}
```

解析链：

```mermaid
flowchart LR
    RC["Release Config<br/>(e.g., bp4a.scl)"] -->|"RELEASE_ACONFIG_<br/>VALUE_SETS"| AVS["aconfig_value_set<br/>modules"]
    AVS -->|"values deps"| AV["aconfig_values<br/>modules"]
    AV -->|"package match"| AD["aconfig_declarations<br/>modules"]
    AD -->|"create-cache"| Cache["Binary cache<br/>(per package)"]

    style RC fill:#e1f5fe
    style Cache fill:#c8e6c9
```

### 3.6.6  java_aconfig_library

`java_aconfig_library` 模块类型从一个 `aconfig_declarations` 模块生成一个 Java 库：

**属性**（来自 `codegen/java_aconfig_library.go` 第 34-51 行）：

| 属性                              | 类型     | 必需 | 描述                                             |
|-----------------------------------|----------|------|--------------------------------------------------|
| `aconfig_declarations`            | `string` | 是   | aconfig_declarations 模块的名称                  |
| `mode`                            | `string` | 否   | 代码生成模式（默认值：`"production"`）            |
| `preserve_legacy_impl_interface`  | `bool`   | 否   | 强制保留 `FeatureFlags`/`FeatureFlagsImpl` 间接层（Android 17） |

示例：

```blueprint
java_aconfig_library {
    name: "android.sdk.flags-aconfig-java",
    aconfig_declarations: "android.sdk.flags-aconfig",
}
```

`preserve_legacy_impl_interface` 属性是 Android 17 中的新增属性。默认情况下，代码生成规则传递 `--allow-impl-interface-removal`，由 `RELEASE_ACONFIG_DEFAULT_ALLOW_JAVA_IMPL_INTERFACE_REMOVAL` 构建标志驱动；这使得当没有任何内容需要运行时间接层时，可以从生成的 `FeatureFlags` 接口和实现中删除只读标志。设置 `preserve_legacy_impl_interface: true` 会覆盖该行为，并为仍然依赖它的调用者保留完整的接口。

仅在 `sdk_version` 不为 `"none"` 时，该模块自动添加对以下内容的依赖：

- `aconfig-annotations-lib` —— 用于 R8 优化注解
- `unsupportedappusage` —— 用于向后兼容注解
- `aconfig_storage_stub` —— 用于运行时存储访问

并为生成的类注册 JarJar 重命名规则，以支持在导出情况下重新打包：

```go
module.AddJarJarRenameRule(declarations.Package+".Flags", "")
module.AddJarJarRenameRule(declarations.Package+".FeatureFlags", "")
module.AddJarJarRenameRule(
    declarations.Package+".FeatureFlagsImpl", "")
module.AddJarJarRenameRule(
    declarations.Package+".CustomFeatureFlags", "")
module.AddJarJarRenameRule(
    declarations.Package+".FakeFeatureFlagsImpl", "")
```

### 3.6.7  cc_aconfig_library

`cc_aconfig_library` 模块类型生成一个 C/C++ 库：

**属性**（来自 `codegen/cc_aconfig_library.go` 第 38-48 行）：

| 属性                     | 类型     | 必需 | 描述                                      |
|--------------------------|----------|------|-------------------------------------------|
| `aconfig_declarations`   | `string` | 是   | aconfig_declarations 模块的名称           |
| `mode`                   | `string` | 否   | 代码生成模式（默认值：`"production"`）     |

示例：

```blueprint
cc_aconfig_library {
    name: "my-feature-flags-cc",
    aconfig_declarations: "my-feature-flags",
}
```

对于生产模式和导出模式，该库自动依赖于：

- `libaconfig_storage_read_api_cc` —— C++ 存储读取 API
- `libbase` —— Android 基础库
- `liblog` —— Android 日志记录

对于 `force-read-only` 模式，这些依赖被省略，因为不需要运行时存储访问。

生成的文件名遵循以下模式：

- **源文件：** `<package_with_underscores>.cc`（例如 `com_android_apex_flags.cc`）
- **头文件：** `include/<package_with_underscores>.h`

### 3.6.8  rust_aconfig_library

`rust_aconfig_library` 模块类型生成一个 Rust 库 crate：

```blueprint
rust_aconfig_library {
    name: "my-feature-flags-rust",
    aconfig_declarations: "my-feature-flags",
}
```

这会创建一个库，可以添加到其他 Rust 模块的 `rlibs`、`dylibs` 或 `rustlibs` 依赖项中。

### 3.6.9  aconfig_declarations_group

`aconfig_declarations_group` 模块类型将多个代码生成库聚合成单个依赖项，简化了大型构建配置，例如 `frameworks/base/AconfigFlags.bp`：

```blueprint
aconfig_declarations_group {
    name: "framework-minus-apex-aconfig-declarations",
    aconfig_declarations_groups: [
        "aconfig_trade_in_mode_flags",
        "audio-framework-aconfig",
    ],
    java_aconfig_libraries: [
        "android.app.flags-aconfig-java",
        "android.content.flags-aconfig-java",
        "android.location.flags-aconfig-java",
        "android.os.flags-aconfig-java",
        // ... many more
    ],
}
```

### 3.6.10  all_aconfig_declarations 单例

`all_aconfig_declarations` 单例模块将整个源代码树中的每个 `aconfig_declarations` 模块收集到一个单一的合并文件中。此合并文件被导出到标志管理服务器（Google 的内部“Gantry”系统）：

来自 `all_aconfig_declarations.go`（第 37-43 行）：

```go
// A singleton module that collects all of the aconfig flags
// declared in the tree into a single combined file for export
// to the external flag setting server (inside Google it's Gantry).
//
// Note that this is ALL aconfig_declarations modules present
// in the tree, not just ones that are relevant to the product
// currently being built.
```

此单例产生：

- `all_aconfig_declarations.pb` —— 所有标志的二进制 protobuf
- `all_aconfig_declarations.textproto` —— 所有标志的文本 protobuf
- 存储文件：`.package.map`、`.flag.map`、`.flag.info`、`.val`

这些产物作为 `docs`、`droid`、`sdk`、`release_config_metadata` 和 `gms` 构建目标的一部分进行分发。

在 Android 17 中，旧的 `SingletonModule` 被拆分为一个普通的**模块**（`AllAconfigDeclarationsFactory`）和一个**单例**（`AllAconfigDeclarationsSingletonFactory`）。单例发出上述合并产物；模块持有 API 表面属性（`Api_signature_files`、`Finalized_flags_file`），并运行 metalava / record-finalized-flags 流水线来生成 `finalized-flags.txt`，并通过 `AllAconfigDeclarationsInfoProvider` 发布它。一个配套的 `all_aconfig_declarations_extension` 模块类型（`build/soong/aconfig/all_aconfig_declarations_extension.go`）扩展一个基础的 `all_aconfig_declarations`，以便在 dist 构建中为额外的 API 表面生成备选的 `finalized-flags.txt`。`RELEASE_ACONFIG_FINALIZE_NON_API_FLAGS` 构建标志为此流水线中的非 API 标志添加一个定稿步骤。

### 3.6.11  exported_java_aconfig_library

`exported_java_aconfig_library` 单例生成一个 JAR 文件，其中包含整个源代码树中所有已导出标志的 Java 标志访问器代码。此 JAR 作为 `android-flags.jar` 随 SDK 一起分发：

```go
ctx.DistForGoalWithFilename("sdk", this.intermediatePath,
    "android-flags.jar")
```

在平台外部构建的应用程序（在 Android Studio 中）可以使用此 JAR 访问已导出的标志，无需构建整个平台。

### 3.6.12  依赖关系图

一个典型标志集成的完整依赖关系图：

```mermaid
flowchart TB
    subgraph "Declaration Layer"
        AD["aconfig_declarations"]
    end

    subgraph "Values Layer"
        AV1["aconfig_values<br/>(package A)"]
        AV2["aconfig_values<br/>(package B)"]
        AVS["aconfig_value_set"]
        AV1 --> AVS
        AV2 --> AVS
    end

    subgraph "Release Config"
        RC["RELEASE_ACONFIG_<br/>VALUE_SETS"]
        RC -->|"implicit dep"| AD
    end

    subgraph "Codegen Layer"
        JL["java_aconfig_library"]
        CL["cc_aconfig_library"]
        RL["rust_aconfig_library"]
    end

    subgraph "Consumer Layer"
        JM["Java/Kotlin module<br/>(static_libs)"]
        CM["C++ module<br/>(shared_libs)"]
        RM["Rust module<br/>(rustlibs)"]
    end

    AD --> JL
    AD --> CL
    AD --> RL
    JL --> JM
    CL --> CM
    RL --> RM
    AVS --> RC

    style AD fill:#e1f5fe
    style JL fill:#c8e6c9
    style CL fill:#c8e6c9
    style RL fill:#c8e6c9
```

### 3.6.13  构建标志（build_flag_declarations）

除了 aconfig 功能标志外，构建系统还支持**构建标志**——一种单独的标志类型，用于控制构建时行为（与运行时功能开关相对）。构建标志由 `build/soong/aconfig/build_flags/` 中的 `build_flags` 包管理：

```go
// build/soong/aconfig/build_flags/declarations.go

type DeclarationsModule struct {
    android.ModuleBase
    android.DefaultableModuleBase

    properties struct {
        // Build flag declaration files
        Srcs []string `android:"path"`
    }
}
```

构建标志与 aconfig 标志的不同之处在于：

- 仅影响构建行为，从不影响运行时行为
- 不生成访问器代码（Java/C++/Rust）
- 直接被构建系统（Soong、Make）使用
- 不需要存储文件或 aconfigd

构建标志的示例：

- `RELEASE_ACONFIG_REQUIRE_ALL_READ_ONLY`（强制所有标志为只读）
- `RELEASE_EXPORTED_FLAG_CHECK`（启用已导出标志验证）
- `RELEASE_CONFIG_FORCE_READ_ONLY`（在配置级别强制只读）

### 3.6.14  每个包最多一个模块的规则

`all_aconfig_declarations` 单例强制执行一个关键约束：每个包在整个源代码树中最多只能有一个 `aconfig_declarations` 模块。这在该单例的 `GenerateBuildActions` 期间进行检查（来自 `all_aconfig_declarations.go`，大约第 241 行）：

```go
var numOffendingPkg = 0
offendingPkgsMessage := ""
for pkg, cnt := range packages {
    if cnt > 1 {
        offendingPkgsMessage += fmt.Sprintf(
            "%d aconfig_declarations found for package %s\n",
            cnt, pkg)
        numOffendingPkg++
    }
}

if numOffendingPkg > 0 {
    panic("Only one aconfig_declarations allowed " +
          "for each package.\n" + offendingPkgsMessage)
}
```

此限制确保：

- 每个标志恰好有一个权威声明
- 标志 ID 和存储偏移量是确定性的
- 服务器端标志管理系统（Gantry）具有从包到标志的明确映射

### 3.6.15  构建时标志与发布配置

aconfig 系统通过多个构建标志与更广泛的发布配置基础设施集成：

| 构建标志                                    | 作用                                                         |
|---------------------------------------------|--------------------------------------------------------------|
| `RELEASE_ACONFIG_VALUE_SETS`                | 产品变量（不是 `flag_declaration`），列出适用的 `aconfig_value_set` 模块 |
| `RELEASE_ACONFIG_FLAG_DEFAULT_PERMISSION`   | 所有标志的默认权限（默认为 `READ_WRITE`）                     |
| `RELEASE_ACONFIG_REQUIRE_ALL_READ_ONLY`     | 如果为 true，则将任何标志设置为 `READ_WRITE` 都会报错         |
| `RELEASE_CONFIG_FORCE_READ_ONLY`            | 如果为 true，aconfig 强制所有标志权限为 `READ_ONLY`           |
| `RELEASE_ACONFIG_EXTRA_RELEASE_CONFIGS`     | 要为其生成产物的其他发布配置                                 |
| `RELEASE_ACONFIG_STORAGE_VERSION`           | 存储文件格式的版本号（默认为 `"2"`）                           |

`RELEASE_ACONFIG_REQUIRE_ALL_READ_ONLY` 标志对于生产发布构建尤其重要。设置时，它禁止任何标志为 `READ_WRITE`，确保在发布的构建中，没有标志可以在运行时更改。（请注意，`RELEASE_ACONFIG_VALUE_SETS` 通过 `Config.ReleaseAconfigValueSets()` 作为产品变量读取；其他的是 `build/release/flag_declarations/` 下的 `flag_declaration` 条目。）

Android 17 在 `build/release/flag_declarations/` 下添加了更多 `RELEASE_ACONFIG_*` 标志声明：

| 构建标志（Android 17）                                 | 作用                                                                              |
|--------------------------------------------------------|-----------------------------------------------------------------------------------|
| `RELEASE_ACONFIG_OPTIMIZE_READ_ONLY_JAVA`              | 只读 Java getter 直接返回其默认值，绕过测试覆盖支持                              |
| `RELEASE_ACONFIG_ENABLE_INT_FLAG`                      | 允许声明整数类型的 aconfig 标志                                                 |
| `RELEASE_ACONFIG_GENERATE_CHECKS_SDK_ANNOTATION`       | 在已定稿的已导出 getter 上发出 `@ChecksSdkIntAtLeast`                           |
| `RELEASE_ACONFIG_DEFAULT_ALLOW_JAVA_IMPL_INTERFACE_REMOVAL` | 默认允许在可能的情况下删除不必要的内部 Java 代码生成                             |
| `RELEASE_ACONFIG_PARSE_V4`                             | 解析并写入 v4 存储格式（整数标志存储）                                           |
| `RELEASE_ACONFIG_SUPPORT_MINOR_SDK`                    | 为已定稿的标志生成 minor-SDK (`SDK_INT_FULL`) 检查                               |
| `RELEASE_ACONFIG_FINALIZE_NON_API_FLAGS`               | 在 finalized-flags 流水线中为非 API 标志运行定稿步骤                              |

---
## 3.7 使用 Feature Flag 进行测试

### 3.7.1 测试面临的挑战

Feature Flag 会带来组合爆炸式的测试问题。如果一个模块有 N 个 Flag，就存在 2^N 种可能的 Flag 组合。aconfig 的测试基础设施提供了多种机制来应对这一复杂性：

1. **SetFlagsRule** —— 一种 JUnit `TestRule`，用于在测试进程内控制 Flag 值
2. **@EnableFlags / @DisableFlags** —— 用于按测试方法或测试类进行声明式 Flag 配置的注解
3. **@RequiresFlagsEnabled / @RequiresFlagsDisabled** —— 当 Flag 的前提条件不满足时跳过测试的注解
4. **FlagsParameterization** —— 用于在多种 Flag 组合下运行测试的工具
5. **FakeFeatureFlagsImpl** —— 为每个 Flag 包生成的测试替身
6. **CheckFlagsRule** —— 用于设备端测试的 `TestRule`，检查 Flag 前提条件

### 3.7.2 SetFlagsRule

`platform_testing/libraries/flag-helpers/junit/src_base/android/platform/test/flag/junit/SetFlagsRule.java` 中的 `SetFlagsRule` 类是主要的测试机制。它通过将每个 `Flags` 类中的 `FEATURE_FLAGS` 字段替换为 `FakeFeatureFlagsImpl` 实例来工作：

```java
public final class SetFlagsRule implements TestRule {

    // Key constants for reflection
    private static final String FAKE_FEATURE_FLAGS_IMPL_CLASS_NAME =
        "FakeFeatureFlagsImpl";
    private static final String FEATURE_FLAGS_FIELD_NAME =
        "FEATURE_FLAGS";
    private static final String FLAGS_CLASS_NAME = "Flags";

    // Two initialization modes
    public enum DefaultInitValueType {
        NULL_DEFAULT,    // Flags must be explicitly set
        DEVICE_DEFAULT,  // Use device/build default values
    }
}
```

该 Rule 通过反射（Reflection）完成以下操作：

1. 找到 `Flags.java` 中的静态字段 `FEATURE_FLAGS`
2. 保存原始的 `FeatureFlagsImpl` 实例
3. 将其替换为 `FakeFeatureFlagsImpl`
4. 在测试结束后恢复原始实例

### 3.7.3 @EnableFlags 和 @DisableFlags 注解

这些注解提供了一种声明式的方式来为测试设置 Flag 值。它们定义在 `platform_testing/libraries/annotations/src/android/platform/test/annotations/` 中：

```java
// EnableFlags.java

@Retention(RetentionPolicy.RUNTIME)
@Target({ElementType.METHOD, ElementType.TYPE})
public @interface EnableFlags {
    /**
     * The list of the feature flags to be enabled.
     * Each item is the full flag name with the format
     * {package_name}.{flag_name}.
     */
    String[] value();
}
```

```java
// DisableFlags.java

@Retention(RetentionPolicy.RUNTIME)
@Target({ElementType.METHOD, ElementType.TYPE})
public @interface DisableFlags {
    String[] value();
}
```

在测试中的使用方式：

```java
@RunWith(AndroidJUnit4.class)
public class MyFeatureTest {
    @Rule
    public final SetFlagsRule mSetFlagsRule = new SetFlagsRule();

    @Test
    @EnableFlags(Flags.FLAG_MY_NEW_FEATURE)
    public void testWithFeatureEnabled() {
        assertTrue(Flags.myNewFeature());
        // Test the enabled code path
    }

    @Test
    @DisableFlags(Flags.FLAG_MY_NEW_FEATURE)
    public void testWithFeatureDisabled() {
        assertFalse(Flags.myNewFeature());
        // Test the disabled code path
    }

    @Test
    @EnableFlags(Flags.FLAG_MY_NEW_FEATURE)
    @DisableFlags(Flags.FLAG_OTHER_FEATURE)
    public void testMixedFlags() {
        assertTrue(Flags.myNewFeature());
        assertFalse(Flags.otherFeature());
    }
}
```

这些注解遵循特定的优先级规则：

- 对于同一个 Flag，方法级别的注解会覆盖类级别的注解
- 同一个层级不允许同时启用和禁用同一个 Flag（这属于错误）
- 如果一个 Flag 同时被类注解和方法注解设置，其值必须保持一致

### 3.7.4 @RequiresFlagsEnabled 和 @RequiresFlagsDisabled

尽管 `@EnableFlags` 和 `@DisableFlags` 会主动设置 Flag 值，但 `@RequiresFlagsEnabled` 和 `@RequiresFlagsDisabled` 表达的是前提条件。如果 Flag 未处于所需的状态，则测试会被跳过（通过 JUnit 的 `Assume` 机制）：

```java
@Test
@RequiresFlagsEnabled(Flags.FLAG_MY_NEW_FEATURE)
public void testOnlyWhenFeatureExists() {
    // This test only runs if the flag is already enabled
    // on the device under test
}
```

这些注解在必须运行在不同设备配置上的 CTS 测试中特别有用。

### 3.7.5 以编程方式控制 Flag

除了注解，还可以通过 `SetFlagsRule` 以编程方式设置 Flag：

```java
@Rule
public final SetFlagsRule mSetFlagsRule = new SetFlagsRule();

@Before
public void setUp() {
    mSetFlagsRule.enableFlags(Flags.FLAG_MY_FEATURE);
}

@Test
public void myTest() {
    // Flag is enabled
    mSetFlagsRule.disableFlags(Flags.FLAG_MY_FEATURE);
    // Flag is now disabled
}
```

注意：`SetFlagsRule` 上的 `enableFlags()` 和 `disableFlags()` 方法已废弃，推荐使用基于注解的方式。注解提供了更好的可读性，并支持 `FlagsParameterization`。

### 3.7.6 FlagsParameterization

`FlagsParameterization` 允许在多种 Flag 组合下运行同一个测试：

```java
@RunWith(Parameterized.class)
public class MyParameterizedTest {
    @Parameterized.Parameters(name = "{0}")
    public static List<FlagsParameterization> getParams() {
        return FlagsParameterization.allCombinationsOf(
            Flags.FLAG_FEATURE_A,
            Flags.FLAG_FEATURE_B
        );
    }

    @Rule
    public final SetFlagsRule mSetFlagsRule;

    public MyParameterizedTest(
            FlagsParameterization flags) {
        mSetFlagsRule = new SetFlagsRule(flags);
    }

    @Test
    public void testInteraction() {
        // This test runs 4 times:
        // A=true  B=true
        // A=true  B=false
        // A=false B=true
        // A=false B=false
    }
}
```

当 `@EnableFlags` 与 `FlagsParameterization` 结合使用时，与参数化配置冲突的测试将通过 JUnit 的假设失败（assumption failure）被跳过，而不会报错失败。

### 3.7.7 测试模式下的代码生成

当 `java_aconfig_library` 配置了 `mode: "test"` 时，生成的 `FeatureFlagsImpl.java` 在每次访问 Flag 时都会抛出异常：

```java
public final class FeatureFlagsImpl implements FeatureFlags {
    @Override
    public boolean myFlag() {
        throw new UnsupportedOperationException(
            "Method is not implemented.");
    }
}
```

而 `Flags.java` 会暴露出额外的用于测试设置的方法：

```java
public static void setFeatureFlags(FeatureFlags featureFlags) {
    Flags.FEATURE_FLAGS = featureFlags;
}

public static void unsetFeatureFlags() {
    Flags.FEATURE_FLAGS = null;
}
```

这种模式迫使测试显式地配置 Flag 状态，从而防止意外依赖生产环境的默认值。

### 3.7.8 C++ 测试模式

在 C++ 测试模式下，生成的头文件会提供 setter 函数和一个 reset 函数：

```cpp
namespace com::android::aconfig::test {

// Normal accessor
inline bool my_flag() {
    return provider_->my_flag();
}

// Test setter
inline void my_flag(bool val) {
    provider_->my_flag(val);
}

// Reset all flags
inline void reset_flags() {
    return provider_->reset_flags();
}

}  // namespace
```

C++ 测试代码：

```cpp
TEST(MyTest, FeatureEnabled) {
    com::android::aconfig::test::my_flag(true);
    // Test with flag enabled
    com::android::aconfig::test::reset_flags();
}
```

### 3.7.9 用于设备端测试的 CheckFlagsRule

`SetFlagsRule` 是在测试进程内主动设置 Flag 值，而 `CheckFlagsRule` 则设计用于无法以编程方式控制 Flag 的设备端插桩测试。它不设置 Flag 值，而是验证设备的 Flag 状态是否满足测试的需求：

```java
@RunWith(AndroidJUnit4.class)
public class MyDeviceTest {
    @Rule
    public final CheckFlagsRule mCheckFlagsRule =
        DeviceFlagsValueProvider.createCheckFlagsRule();

    @Test
    @RequiresFlagsEnabled(Flags.FLAG_MY_FEATURE)
    public void testOnlyWhenEnabled() {
        // This test only runs if the device has
        // the flag enabled
    }

    @Test
    @RequiresFlagsDisabled(Flags.FLAG_MY_FEATURE)
    public void testOnlyWhenDisabled() {
        // This test only runs if the device has
        // the flag disabled
    }
}
```

`CheckFlagsRule` 读取设备上实际的 Flag 状态（来自 DeviceConfig 或 aconfigd），并跳过前提条件未满足的测试。这对于必须在所有设备配置下都能通过的 CTS 测试至关重要。

`SetFlagsRule` 与 `CheckFlagsRule` 的区别：

| 方面           | SetFlagsRule            | CheckFlagsRule              |
|----------------|-------------------------|-----------------------------|
| Flag 控制方式  | 主动设置值              | 读取设备状态                |
| 测试行为       | 强制设定 Flag 状态      | 不匹配时跳过                |
| 适用场景       | 单元测试、Robolectric   | 设备插桩测试                |
| 使用的注解     | @EnableFlags/@DisableFlags | @RequiresFlagsEnabled/Disabled |
| 实现方式       | FakeFeatureFlagsImpl    | DeviceFlagsValueProvider     |

### 3.7.10 主机端的 Flag 测试

对于主机端测试（在开发机器上运行，而非设备上），`HostFlagsValueProvider` 从构建配置中读取 Flag 值：

```java
// platform_testing/libraries/flag-helpers/junit/
//   src_host/.../host/HostFlagsValueProvider.java

public class HostFlagsValueProvider implements IFlagsValueProvider {
    // Reads flag values from the aconfig cache files
    // generated during the build
}
```

这使得 CTS 及类似的测试套件能够在主机机器上对已连接设备运行测试时，做出感知 Flag 的决策。

### 3.7.11 Ravenwood Flag 支持

Ravenwood（Android 的主机端设备测试框架）在宿主机 JVM 上运行测试，无需真实的 Android 框架。由于 `SetFlagsRule` 纯粹通过反射操作生成的 `Flags` / `FakeFeatureFlagsImpl` 类，因此相同的 Rule 以及相同的 `@EnableFlags` / `@DisableFlags` 注解可以直接在 Ravenwood 下工作，而无需专门的 Ravenwood 特定 Flag 提供程序。Flag 值会基于进程内的 Fake 对象来解析，而非真实的设备。

### 3.7.12 测试架构图

```mermaid
flowchart TB
    subgraph "Test Setup"
        SF["SetFlagsRule"]
        EF["@EnableFlags"]
        DF["@DisableFlags"]
        EF --> SF
        DF --> SF
    end

    subgraph "Flag Injection"
        SF -->|"Reflection"| FlagsClass["Flags.FEATURE_FLAGS"]
        FlagsClass -->|"Replaced with"| Fake["FakeFeatureFlagsImpl"]
    end

    subgraph "Test Execution"
        TestCode["Test method"]
        TestCode -->|"Flags.myFlag()"| FlagsClass
        FlagsClass --> Fake
        Fake -->|"Map lookup"| Result["true/false"]
    end

    subgraph "Teardown"
        SF -->|"Restore"| Original["FeatureFlagsImpl<br/>(original)"]
    end

    style Fake fill:#c8e6c9
    style Original fill:#fff9c4
```

### 3.7.13 Flag 测试最佳实践

1. **对两种状态都进行测试。** 每个 Flag 都应为其启用和禁用的执行路径编写测试。某条路径缺少覆盖会导致 Flag 状态切换时出现回归。
2. **优先使用注解而非编程控制。** `@EnableFlags` 和 `@DisableFlags` 注解比编程式的 `enableFlags()` / `disableFlags()` 调用更具可读性和可组合性。
3. **测试交互场景。** 当两个 Flag 存在交互时，使用 `FlagsParameterization.allCombinationsOf()` 来覆盖所有四种状态。
4. **在集成测试中使用 DEVICE_DEFAULT。** `DefaultInitValueType.DEVICE_DEFAULT` 模式会从构建时的默认值开始，更贴近生产环境的行为。
5. **清理测试用到的 Flag。** `SetFlagsRule` 会在每个测试结束后自动恢复 Flag 状态，但要注意，被测代码中的静态状态可能会保留依赖 Flag 的值。

---
## 3.8  遗留功能标志（Legacy Feature Flags）

在 aconfig（功能标志）系统出现之前，Android 使用了多种临时机制来实现功能标志。理解这些机制非常重要，因为它们仍在代码库中被广泛使用，并且 aconfig 是构建在这些旧系统之上的（有时会委托给它们）。

### 3.8.1  SystemProperties（系统属性）

`SystemProperties` 类（`android.os.SystemProperties`）提供了键值字符串属性，其中许多充当着功能标志：

```java
// Check a system property flag
boolean enabled = SystemProperties.getBoolean(
    "ro.feature.my_feature", false);
```

与标志相关的属性类别：

| 前缀            | 可变性   | 描述                         |
|----------------|--------|----------------------------|
| `ro.*`         | 只读     | 启动时设置，运行时不可更改         |
| `persist.*`    | 持久化   | 重启后保留，运行时可写             |
| `sys.*`        | 易失性   | 可写，重启后丢失                 |
| `debug.*`      | 调试     | 通常用于开发标志                 |

**局限性：**

- 无类型安全 —— 一切皆为字符串
- 非集中式声明 —— 属性按约定定义
- 无构建系统集成 —— 值在 init 脚本、构建属性或运行时设置
- 属性值长度受限：`SystemProperties.PROP_VALUE_MAX` 为 91（键的实际长度目前没有有效上限，`PROP_NAME_MAX = Integer.MAX_VALUE`）
- 不支持按用户或按配置文件区分标志

### 3.8.2  Settings.Global 与 Settings.Secure

`Settings` 提供者（Provider）提供比 SystemProperties 更灵活的持久化键值存储：

```java
// Read a settings-based flag
int value = Settings.Global.getInt(
    context.getContentResolver(),
    "my_feature_flag", 0);
```

| 表                | 范围       | 用例                                |
|-------------------|----------|-----------------------------------|
| `Settings.Global` | 设备范围   | 系统级功能标志                        |
| `Settings.Secure` | 每用户     | 用户特定功能标志                      |
| `Settings.System` | 每用户     | 用户可见配置（非标志）                  |

**局限性：**

- 需要 `ContentResolver`（存在上下文依赖）
- 在 `SettingsProvider` 启动前不可用
- 除了基本的 int/float/string getter 外，没有类型安全
- 无集中式声明或生命周期管理

### 3.8.3  DeviceConfig

`DeviceConfig`（`android.provider.DeviceConfig`）在 Android 10 中作为专门构建的功能标志系统引入。其实现现在位于 ConfigInfrastructure 主线模块（Mainline module）中，路径为
`packages/modules/ConfigInfrastructure/framework/java/android/provider/DeviceConfig.java`
（它被从 `frameworks/base` 模块化出来）。它按命名空间组织存储标志，并支持服务端下发标志：

```java
// Read a DeviceConfig flag
boolean enabled = DeviceConfig.getBoolean(
    "my_namespace", "my_flag", false);

// Listen for changes
DeviceConfig.addOnPropertiesChangedListener(
    "my_namespace",
    executor,
    properties -> {
        boolean newValue = properties.getBoolean(
            "my_flag", false);
    });
```

DeviceConfig 是 aconfig 运行时存储的前身，当前仍被用作带有 `metadata { storage: DEVICE_CONFIG }` 声明的标志的后端。选择此后端时，aconfig 系统会生成从 DeviceConfig 读取的代码。

**局限性：**

- 构建在 Settings.Global 之上（同样的 IPC 开销）
- 依赖 SettingsProvider 完成初始化
- 无编译时死代码消除
- 无标准化声明格式（标志按约定定义）

### 3.8.4  config.xml 资源叠加层（Resource Overlays）

基于资源的功能标志使用 XML 配置文件，OEM 可通过叠加来覆盖：

```xml
<!-- frameworks/base/core/res/res/values/config.xml -->
<resources>
    <bool name="config_enableMultiWindow">true</bool>
    <integer name="config_maxRunningUsers">4</integer>
</resources>
```

OEM 通过运行时资源叠加（RRO）或构建时静态叠加来覆盖这些设置：

```xml
<!-- device/vendor/overlay/res/values/config.xml -->
<resources>
    <bool name="config_enableMultiWindow">false</bool>
</resources>
```

**局限性：**

- 仅限构建时（RRO 可在安装时更改，但不能动态更改）
- 无服务端控制
- 无生命周期管理
- 叠加是每设备级别的，而非每用户或每群体级别

### 3.8.5  对比矩阵

```mermaid
graph LR
    subgraph "Modern (aconfig)"
        A["Declared in .aconfig<br/>Type-safe generated code<br/>Build + Runtime control<br/>Lifecycle managed"]
    end

    subgraph "Legacy"
        B["SystemProperties<br/>String-based<br/>Boot-time only"]
        C["Settings.Global<br/>ContentProvider-based<br/>Runtime writable"]
        D["DeviceConfig<br/>Namespace-organized<br/>Server-pushable"]
        E["config.xml<br/>Resource overlays<br/>OEM-configurable"]
    end

    A -.->|"replaces"| D
    A -.->|"replaces"| B
    A -.->|"replaces"| C
```

| 特性             | aconfig       | SystemProperties | Settings.Global | DeviceConfig | config.xml |
|------------------|---------------|------------------|-----------------|--------------|------------|
| 类型安全          | 是（代码生成）  | 否               | 否              | 否           | 有限        |
| 声明方式          | `.aconfig`    | 约定             | 约定            | 约定         | XML        |
| 构建时控制        | 是            | 是               | 否              | 否           | 是          |
| 运行时控制        | 是（读写）     | 有限             | 是              | 是           | 否          |
| 服务端下发        | 是            | 否               | 否              | 是           | 否          |
| 死代码消除        | 是（R8）       | 否               | 否              | 否           | 否          |
| 生命周期管理      | 是            | 否               | 否              | 否           | 否          |
| 测试基础设施      | 是            | 手动             | 手动            | 手动         | 手动        |
| 启动时可用        | 是（新）       | 是               | 否              | 否           | 是          |
| 每用户            | 否            | 否               | 仅 Secure       | 否           | 否          |

### 3.8.6  编译时功能宏

在 aconfig 之前，原生代码通常使用预处理器宏进行功能标志设置：

```cpp
// Traditional approach
#ifdef ENABLE_FANCY_RENDERING
    renderFancy(scene);
#else
    renderBasic(scene);
#endif
```

这些宏在编译时通过 `Android.bp` 或 `Android.mk` 中的 `cflags` 设置：

```blueprint
cc_library {
    name: "mylib",
    cflags: ["-DENABLE_FANCY_RENDERING"],
}
```

**局限性：**

- 标志与其检查脱节（无单一声明）
- 无运行时覆盖能力
- 没有用于覆盖两条代码路径的测试基础设施
- 宏名称拼写错误会静默创建新宏
- 无法集中查看哪些标志存在

aconfig C++ 代码生成保留了固定只读标志的编译时宏零开销特性（使用 `constexpr inline` 函数和预处理器定义），同时为读写标志增加了运行时灵活性。

### 3.8.7  @FlaggedApi 注解

`@FlaggedApi` 注解（`android.annotation.FlaggedApi`，其源代码位于
`frameworks/libs/modules-utils/java/android/annotation/FlaggedApi.java`）
将 aconfig 标志与 Android API 接口联系起来。当一个新的公共 API 受标志控制时：

```java
@FlaggedApi(Flags.FLAG_MY_NEW_API)
public void myNewApi() {
    // This API only exists when the flag is enabled
}
```

metalava 文档工具和 API 接口检查器使用此注解来完成：

- 根据标志状态，将 API 包含在公共 API 签名中或从中排除
- 跟踪哪些 API 受哪些标志控制
- 强制要求最终确定的 API 正确关联其标志
- 生成反映标志依赖的 API 接口的 SDK 存根

`all_aconfig_declarations` 单例生成 metalava 用于验证标志状态与 API 可见性一致性的元数据。

### 3.8.8  从遗留系统迁移至 aconfig

将遗留标志迁移到 aconfig 时：

1. **声明标志**：在 `.aconfig` 文件中以相同的语义含义声明
2. **生成库**：使用 `java_aconfig_library` 或 `cc_aconfig_library`
3. **替换遗留读取**：将 `SystemProperties.getBoolean(...)` 或 `DeviceConfig.getBoolean(...)` 替换为生成的访问器（`Flags.myFlag()`）
4. **添加值**：在适当的发布配置中添加值，以匹配遗留标志的默认行为
5. **添加测试**：使用 `@EnableFlags` / `@DisableFlags`
6. **移除遗留标志**：在所有消费者均迁移完毕后移除

对于之前通过 `DeviceConfig` 控制的标志，可以逐步迁移：在 aconfig 声明中设置 `metadata { storage: DEVICE_CONFIG }`，以继续使用 DeviceConfig 后端，同时享受类型安全的生成代码和集中式声明带来的好处。
## 3.9  Android 17 变更

本节汇总了 aconfig 系统在 Android 17 中的变更。其中一些在前面章节已附带提及；这里将它们及其出处集中在一起，以便清晰了解从 Android 16 的演进过程。

### 3.9.1  整型标志（Integer Flags）

在 Android 16 中，每个 aconfig 标志都是布尔型。Android 17 引入了**标志类型维度（flag type dimension）**，使标志可以携带整型值。`build/make/tools/aconfig/aconfig_protos/protos/aconfig.proto` 中的 proto 模式（schema）新增了：

```protobuf
enum flag_type {
  FLAG_TYPE_UNSPECIFIED = 0;  // assume boolean for backward compatibility
  FLAG_TYPE_BOOLEAN = 1;
  FLAG_TYPE_INTEGER = 2;
}
```

包括 `flag_declaration.type`（字段 8）、`flag_value.value_int`（字段 5），以及 `parsed_flag.type`/`value_int`（字段 13 和 14）。整个管线都配备了相应的管道：缓存、解析器和存储格式都能理解整型标志。

该功能是分阶段推进的。声明 `FLAG_TYPE_INTEGER` 标志会被解析器（`aconfig_protos/src/lib.rs`）拒绝，除非设置了 `enable_int_flag` Rust cfg，该 cfg 由 `RELEASE_ACONFIG_ENABLE_INT_FLAG` 构建标志（`build/release/flag_declarations/RELEASE_ACONFIG_ENABLE_INT_FLAG.textproto`）控制。并且，尽管存储格式和读取 API 可以承载整型值，但**整型标志的访问器（accessor）代码生成尚未接驳**——在 Android 17 中，每个生成的 Java/C++/Rust 访问器仍返回 `bool`。因此，此版本中的整型标志最好理解为模式与存储层面的基础工作。

### 3.9.2  版本 4 存储格式

整型标志需要新的磁盘布局。Android 17 新增了**存储版本 4**，其定义在 `build/make/tools/aconfig/aconfig_storage_file/src/lib.rs` 中：

```rust
pub const MAX_SUPPORTED_FILE_VERSION: u32 =
    if cfg!(enable_parse_v4) { 4 } else { 3 } as u32;
pub const DEFAULT_FILE_VERSION: u32 = 2;
```

是否读取和写入 v4 版本由 `enable_parse_v4` cfg 控制，该 cfg 由 `RELEASE_ACONFIG_PARSE_V4` 构建标志设置。相对于 v3，版本 4 新增了：

- 为 `StoredFlagType` 添加了三个整型变体（`ReadWriteInt64`、`ReadOnlyInt64`、`FixedReadOnlyInt64`）以及一个 `FlagValueType` 枚举（`Boolean`、`Int64`）。
- 在 `PackageTableNode` 上增加了 `int_start_index` 字段（整型标志在 `boolean_start_index` 之外的对应字段），在读取 API 的 `PackageReadContext` 中也镜像了 `int_start_index`。
- 在标志信息头部增加了 `num_int_flags` 和 `int_flag_offset` 字段，外加一个 `int_nodes` 列表。
- 在 `build/make/tools/aconfig/aconfig_storage_read_api/src/lib.rs` 中提供了 Rust 读取函数 `get_int64_flag_value(file, index) -> Result<i64>`。目前尚无 `cxx::bridge` 对应项，因此 C++ 生成的代码仅读取布尔值。

除此之外，读取流程和四种存储文件类型与 3.4 节相比没有变化。

### 3.9.3  只读 Java 优化与 impl-interface 移除

两个协同工作的构建标志让 Android 17 能够为只读标志缩减生成的 Java 代码：

- `RELEASE_ACONFIG_OPTIMIZE_READ_ONLY_JAVA` 使 `Flags.java` 中的只读 getter 直接返回其编译期默认值，绕过 `FEATURE_FLAGS` 间接层。`CustomFeatureFlags.isOptimizationEnabled()`（一个标记了 `@AssumeTrueForR8` 的方法）会反映这一点，使得 R8 可以在发布构建中折叠掉动态的只读检查。
- `RELEASE_ACONFIG_DEFAULT_ALLOW_JAVA_IMPL_INTERFACE_REMOVAL` 允许生成器完全从 `FeatureFlags` 接口和 `FeatureFlagsImpl` 中移除只读标志。它通过 `build/soong/aconfig/codegen/java_aconfig_library.go` 中的 `--allow-impl-interface-removal` 参数接驳到代码生成，新增的 `preserve_legacy_impl_interface` 模块属性可以使某个库退出该优化。

当这两个构建标志都作用于某个所有标志均为只读的软件包时，代码生成可以将该软件包压缩为单一的 `Flags` 类，而不产生 `FeatureFlags`、`FeatureFlagsImpl`、`CustomFeatureFlags` 或 `FakeFeatureFlagsImpl`。该选择逻辑在 `build/make/tools/aconfig/aconfig/src/codegen/java.rs`（`is_read_only_optimized` / `preserve_impl_interface` 逻辑）和 `build/make/tools/aconfig/aconfig/src/commands.rs`（`optimize_read_only_getter = cfg!(optimize_read_only_java) && mode != Test`）中实现。

### 3.9.4  终确标志（Finalized-Flag）与外发标志（Exported-Flag）管线

`all_aconfig_declarations` 模块已拆分为一个模块（运行终确标志 / metalava 管线）和一个单例（输出合并的标志工件），并新增了 `all_aconfig_declarations_extension` 模块类型以支持额外的 API 表层——参见 3.6.10 节。以下两个相关的代码生成行为是新的：

- **次要 SDK（Minor-SDK）终确检查**。对于在 Baklava 或更高版本中终确的外发标志，生成的 `ExportedFlags` getter 现在会同时检查主要和次要 SDK 版本：`Build.VERSION.SDK_INT >= 36 && Build.VERSION.SDK_INT_FULL >= <level>`。该条件由 `build/make/tools/aconfig/convert_finalized_flags/src/lib.rs` 中的 `ApiLevel::conditional()` 产生，并由 `RELEASE_ACONFIG_SUPPORT_MINOR_SDK` 控制启用。
- **`@ChecksSdkIntAtLeast` 注解生成**。启用 `RELEASE_ACONFIG_GENERATE_CHECKS_SDK_ANNOTATION` 后，终确的外发 getter 会携带 `@androidx.annotation.ChecksSdkIntAtLeast` 注解，使静态分析能够理解版本约束。

`build/make/tools/aconfig/aconfig_protos/protos/aconfig_internal.proto` 中的 `finalized_flag` 消息仍然记录 `name`、`package` 和 `min_sdk`；一处代码注释为将来的次要 SDK / SDK 扩展支持预留了空间。

### 3.9.5  运行时守护进程与 aflags

运行时方面获得了一些改进：

- `aconfigd-system` 现在是一个纯 Rust 的 `rust_binary`（`system/server_configurable_flags/aconfigd/Android.bp`）；`enable_full_rust_system_aconfigd` 迁移标志已被移除。
- 新增了 `early-platform-init` 入口点（由 `enable_earlier_aconfigd()` 控制），在启动过程中更早地初始化平台存储，并写入 `/metadata/aconfig/early_init_done` 标记文件（`system/server_configurable_flags/aconfigd/aconfigd.rc`）。
- 新增了 `platform_storage_records.pb` 索引以及一个 `enable_aconfigd_from_mainline()` 开关，用于将平台拥有的记录与 Mainline 管理的记录分离（`system/server_configurable_flags/aconfigd/src/aconfigd_commands.rs`）。
- `aflags list --format proto` 会输出 Base64 编码的 `ProtoFlagList`（由 `android.provider.flags.aflags_list_proto` 标志控制），而 `aflags list` 现在可以在设置了 `aflags_list_mainline_beta` 标志时，合并来自 `device_config` 的 Mainline Beta 标志。相对应的清除子命令是 `aflags unset`。

### 3.9.6  其他构建集成变更

- `aconfig create-cache` Soong 规则现在通过**响应文件（response file）**传递声明和值，并使用 `CpIfChanged` 替代内联的 `cmp`/`mv`（`build/soong/aconfig/init.go`）；同时还会传递新的 `mainline-beta-namespace-config` 和 `force-read-only` 参数。
- `aconfig_declarations.srcs` 现在是一个 `proptools.Configurable[[]string]`，因此可以通过 `select()` 来改变声明文件集合（`build/soong/aconfig/aconfig_declarations.go`）。
- 自动添加的 Java 代码生成依赖项（`aconfig-annotations-lib`、`unsupportedappusage`、`aconfig_storage_stub`）现在仅在模块的 `sdk_version` 不为 `"none"` 时才会添加（`build/soong/aconfig/codegen/java_aconfig_library.go`）。

---
## 3.10  动手实践

以下练习将带你走完完整的 aconfig 工作流程，从声明一个「特性开关（flag）」到测试其所有状态。

### 3.10.1  练习 1：检视现有开关

在 AOSP 代码树中探索已声明的开关：

```bash
# Count all .aconfig declaration files
find . -name "*.aconfig" -type f | wc -l
# Expected: ~490 files (Android 17)

# Examine a simple flag declaration
cat system/apex/apexd/apexd.aconfig

# Examine a complex declaration with metadata
cat packages/modules/ConfigInfrastructure/framework/flags.aconfig

# Look at the Android.bp that wires up declarations
cat frameworks/base/android-sdk-flags/Android.bp
```

### 3.10.2  练习 2：追踪构建流水线

在构建系统中追踪单个开关的全过程：

```bash
# Find all aconfig_declarations modules for a package
grep -r "aconfig_declarations {" \
    frameworks/base/android-sdk-flags/Android.bp

# Find the corresponding java_aconfig_library
grep -A5 "java_aconfig_library {" \
    frameworks/base/android-sdk-flags/Android.bp

# See which release configs set values for this package
find build/release/aconfig -name "*.textproto" \
    -exec grep -l "android.sdk" {} \;
```

### 3.10.3  练习 3：检查生成的代码

构建完成后，检视生成的开关代码：

```bash
# Build the flag library
m android.sdk.flags-aconfig-java

# Find the generated source jar
find out/soong/.intermediates -name "*.srcjar" \
    -path "*android.sdk.flags-aconfig-java*"

# Extract and examine
mkdir /tmp/flags-gen
cd /tmp/flags-gen
unzip <path-to-srcjar>
cat android/sdk/Flags.java
cat android/sdk/FeatureFlags.java
cat android/sdk/FeatureFlagsImpl.java
```

### 3.10.4  练习 4：直接使用 aconfig 工具

`aconfig` 二进制文件可以独立运行，用于探索：

```bash
# Build the aconfig tool
m aconfig

# Create a test .aconfig file
cat > /tmp/test.aconfig << 'EOF'
package: "com.example.test"
container: "system"

flag {
    name: "my_test_flag"
    namespace: "test_namespace"
    description: "A test flag for learning"
    bug: "12345"
}

flag {
    name: "my_readonly_flag"
    namespace: "test_namespace"
    description: "A read-only test flag"
    bug: "12345"
    is_fixed_read_only: true
}
EOF

# Create a values override file
cat > /tmp/test.values << 'EOF'
flag_value {
    package: "com.example.test"
    name: "my_test_flag"
    state: ENABLED
    permission: READ_WRITE
}
flag_value {
    package: "com.example.test"
    name: "my_readonly_flag"
    state: ENABLED
    permission: READ_ONLY
}
EOF

# Create the cache
aconfig create-cache \
    --package com.example.test \
    --container system \
    --declarations /tmp/test.aconfig \
    --values /tmp/test.values \
    --cache /tmp/test-cache.pb

# Dump the cache in human-readable format
aconfig dump-cache \
    --cache /tmp/test-cache.pb \
    --format '{fully_qualified_name} state={state} \
              permission={permission}'

# Generate Java code
mkdir -p /tmp/java-out
aconfig create-java-lib \
    --cache /tmp/test-cache.pb \
    --mode production \
    --out /tmp/java-out

# Examine the generated code
find /tmp/java-out -name "*.java" -exec echo "=== {} ===" \; \
    -exec cat {} \;
```

### 3.10.5  练习 5：使用 dump-cache 查询开关

`dump-cache` 命令支持丰富的格式化和过滤功能：

```bash
# Show all flags with their trace (which files set values)
aconfig dump-cache \
    --cache /tmp/test-cache.pb \
    --format '{fully_qualified_name} {trace}'

# Filter by permission
aconfig dump-cache \
    --cache /tmp/test-cache.pb \
    --filter 'permission:READ_WRITE' \
    --format '{name}: {state}'

# Filter by state
aconfig dump-cache \
    --cache /tmp/test-cache.pb \
    --filter 'state:ENABLED+permission:READ_ONLY' \
    --format '{fully_qualified_name}'

# Output as text protobuf
aconfig dump-cache \
    --cache /tmp/test-cache.pb \
    --format textproto
```

### 3.10.6  练习 6：编写由开关保护的代码

创建一个使用 aconfig 开关的简单模块。

**步骤 1：声明开关**（`my_module/flags.aconfig`）：

```protobuf
package: "com.example.mymodule"
container: "system"

flag {
    name: "enable_new_algorithm"
    namespace: "performance"
    description: "Use the new O(n log n) algorithm"
    bug: "999999"
}

flag {
    name: "enable_caching"
    namespace: "performance"
    description: "Enable result caching"
    bug: "999998"
    is_fixed_read_only: true
}
```

**步骤 2：添加构建规则**（`my_module/Android.bp`）：

```blueprint
aconfig_declarations {
    name: "my-module-flags",
    package: "com.example.mymodule",
    container: "system",
    srcs: ["flags.aconfig"],
}

java_aconfig_library {
    name: "my-module-flags-java",
    aconfig_declarations: "my-module-flags",
}

java_library {
    name: "my-module",
    srcs: ["src/**/*.java"],
    static_libs: ["my-module-flags-java"],
}
```

**步骤 3：在代码中使用开关**（`my_module/src/.../MyProcessor.java`）：

```java
import com.example.mymodule.Flags;

public class MyProcessor {
    public Result process(Input input) {
        if (Flags.enableNewAlgorithm()) {
            return newAlgorithm(input);
        } else {
            return legacyAlgorithm(input);
        }
    }

    private Result fetchResult(Key key) {
        if (Flags.enableCaching()) {
            Result cached = cache.get(key);
            if (cached != null) return cached;
        }
        Result result = computeResult(key);
        if (Flags.enableCaching()) {
            cache.put(key, result);
        }
        return result;
    }
}
```

### 3.10.7  练习 7：编写开关测试

编写覆盖两种开关状态的测试：

```java
import static org.junit.Assert.*;

import android.platform.test.annotations.DisableFlags;
import android.platform.test.annotations.EnableFlags;
import android.platform.test.flag.junit.SetFlagsRule;
import com.example.mymodule.Flags;

import org.junit.Rule;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.junit.runners.JUnit4;

@RunWith(JUnit4.class)
public class MyProcessorTest {

    @Rule
    public final SetFlagsRule mSetFlagsRule = new SetFlagsRule();

    private final MyProcessor mProcessor = new MyProcessor();

    @Test
    @EnableFlags(Flags.FLAG_ENABLE_NEW_ALGORITHM)
    public void testNewAlgorithm() {
        Result result = mProcessor.process(testInput);
        // Verify new algorithm behavior
        assertEquals(expectedNewResult, result);
    }

    @Test
    @DisableFlags(Flags.FLAG_ENABLE_NEW_ALGORITHM)
    public void testLegacyAlgorithm() {
        Result result = mProcessor.process(testInput);
        // Verify legacy algorithm behavior
        assertEquals(expectedLegacyResult, result);
    }

    @Test
    @EnableFlags({
        Flags.FLAG_ENABLE_NEW_ALGORITHM,
        Flags.FLAG_ENABLE_CACHING
    })
    public void testNewAlgorithmWithCaching() {
        Result first = mProcessor.process(testInput);
        Result second = mProcessor.process(testInput);
        // Verify caching behavior
        assertSame(first, second);
    }
}
```

### 3.10.8  练习 8：参数化开关测试

测试所有开关组合：

```java
import android.platform.test.flag.junit.SetFlagsRule;
import android.platform.test.flag.junit.FlagsParameterization;
import com.example.mymodule.Flags;

import org.junit.Rule;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.junit.runners.Parameterized;

import java.util.List;

@RunWith(Parameterized.class)
public class MyProcessorParameterizedTest {

    @Parameterized.Parameters(name = "{0}")
    public static List<FlagsParameterization> getParams() {
        return FlagsParameterization.allCombinationsOf(
            Flags.FLAG_ENABLE_NEW_ALGORITHM,
            Flags.FLAG_ENABLE_CACHING
        );
        // Generates 4 combinations:
        // [new=T, cache=T], [new=T, cache=F],
        // [new=F, cache=T], [new=F, cache=F]
    }

    @Rule
    public final SetFlagsRule mSetFlagsRule;

    public MyProcessorParameterizedTest(
            FlagsParameterization flags) {
        mSetFlagsRule = new SetFlagsRule(flags);
    }

    @Test
    public void testProcessNeverCrashes() {
        MyProcessor processor = new MyProcessor();
        // This test runs 4 times, once per combination
        Result result = processor.process(testInput);
        assertNotNull(result);
    }
}
```

### 3.10.9  练习 9：在设备上检视运行时开关状态

使用设备端工具在运行时检查和操控开关：

```bash
# List all aconfig flags on the device
adb shell aflags list

# Filter by package
adb shell aflags list | grep "com.android.apex"

# Check a specific flag value
adb shell device_config get \
    core_experiments_team_internal \
    com.android.provider.flags.dump_improvements

# Override a read-write flag
adb shell aflags enable \
    com.android.provider.flags.dump_improvements

# Verify the override
adb shell aflags list | grep dump_improvements

# Clear the override (the subcommand is "unset")
adb shell aflags unset \
    com.android.provider.flags.dump_improvements

# Inspect flag storage files
adb shell ls -la /metadata/aconfig/
adb shell ls -la /metadata/aconfig/maps/
adb shell ls -la /metadata/aconfig/flags/
```

### 3.10.10  练习 10：创建 C++ 开关库

将 aconfig 与原生（native）模块集成：

**步骤 1：声明开关**（`my_native/flags.aconfig`）：

```protobuf
package: "com.example.mynative"
container: "system"

flag {
    name: "use_new_codec"
    namespace: "media"
    description: "Use the new hardware codec path"
    bug: "111111"
}
```

**步骤 2：构建规则**（`my_native/Android.bp`）：

```blueprint
aconfig_declarations {
    name: "my-native-flags",
    package: "com.example.mynative",
    container: "system",
    srcs: ["flags.aconfig"],
}

cc_aconfig_library {
    name: "my-native-flags-cc",
    aconfig_declarations: "my-native-flags",
}

cc_library {
    name: "my-native-lib",
    srcs: ["my_codec.cpp"],
    shared_libs: [
        "my-native-flags-cc",
        "libaconfig_storage_read_api_cc",
        "libbase",
        "liblog",
    ],
}
```

**步骤 3：在 C++ 代码中使用**（`my_native/my_codec.cpp`）：

```cpp
#include "com_example_mynative.h"

void processFrame(Frame& frame) {
    if (com::example::mynative::use_new_codec()) {
        newCodecPath(frame);
    } else {
        legacyCodecPath(frame);
    }
}
```

### 3.10.11  练习 11：探索 Soong 构建集成

追踪 Soong 如何处理 aconfig 模块：

```bash
# Look at the Soong module registration
cat build/soong/aconfig/init.go

# Examine the declarations module implementation
cat build/soong/aconfig/aconfig_declarations.go

# See how values flow from release config to declarations
grep -n "ReleaseAconfigValueSets" \
    build/soong/aconfig/aconfig_declarations.go

# Examine the codegen module types
cat build/soong/aconfig/codegen/init.go

# Look at the Java codegen integration
cat build/soong/aconfig/codegen/java_aconfig_library.go

# See the all_aconfig_declarations singleton
cat build/soong/aconfig/all_aconfig_declarations.go
```

### 3.10.12  练习 12：检查 aconfig 的 Proto Schema（协议模式）

研究支撑该系统的 protobuf 定义：

```bash
# The main aconfig proto definition
cat build/make/tools/aconfig/aconfig_protos/protos/aconfig.proto

# The internal proto for finalized flags
cat build/make/tools/aconfig/aconfig_protos/protos/aconfig_internal.proto

# The storage metadata proto
cat build/make/tools/aconfig/aconfig_storage_file/protos/\
    aconfig_storage_metadata.proto
```

需要理解的关键消息（Message）：

| 消息                | 文件                  | 用途                                         |
|--------------------|-----------------------|----------------------------------------------|
| `flag_declaration` | `aconfig.proto`       | 输入：单个特性开关的声明                    |
| `flag_declarations`| `aconfig.proto`       | 输入：包裹（wrapper）包级声明的集合         |
| `flag_value`       | `aconfig.proto`       | 输入：某个开关的值覆盖（override）          |
| `flag_values`      | `aconfig.proto`       | 输入：值覆盖的集合                          |
| `parsed_flag`      | `aconfig.proto`       | 输出：完全解析的开关，附带追踪信息           |
| `parsed_flags`     | `aconfig.proto`       | 输出：已解析开关的集合                      |
| `tracepoint`       | `aconfig.proto`       | 输出：开关值的来源记录                      |
| `finalized_flag`   | `aconfig_internal.proto` | 内部：API 定稿记录                        |
| `storage_file_info`| `aconfig_storage_metadata.proto` | 存储文件位置                        |

---
## 概述

Aconfig 功能标志（Feature Flag）系统代表了 Android 在管理代码开发与功能可用性之间的差距方面的根本性转变。它对平台的主要贡献包括：

**构建时基础设施：**

- `.aconfig` 声明格式为标志元数据（包 package、命名空间 namespace、容器 container、权限 permission、用途 purpose、存储后端 storage backend）提供了标准化的、基于 protobuf 的 schema
- Soong 模块类型（`aconfig_declarations`、`aconfig_values`、`aconfig_value_set`、`java_aconfig_library`、`cc_aconfig_library`、`rust_aconfig_library`）创建了一个从声明到可用库的类型安全、依赖跟踪的流水线
- 发布配置（Release configurations）选择哪些值集（value set）生效，从而无需代码更改即可实现针对特定目标（target）的标志定制

**代码生成：**

- `aconfig` 工具生成 Java、C++ 和 Rust 的类型安全访问器（accessor）代码，消除了基于字符串的标志查找
- 生成的代码包含 R8 优化注解，可对只读标志进行死代码消除（dead code elimination）
- 四种代码生成模式（生产 production、测试 test、导出 exported、强制只读 force-read-only）服务于不同的构建上下文

**运行时解析：**

- `aconfigd` 服务和内存映射存储文件（memory-mapped storage files）提供了启动时的标志可用性和零进程间通信（IPC）的标志读取
- 传统的 DeviceConfig 后端仍然可用，以实现向后兼容
- 读写标志支持服务器端覆盖（override），无需进行 OTA 更新

**测试：**

- `SetFlagsRule`、`@EnableFlags` / `@DisableFlags` 注解以及 `FlagsParameterization` 提供了全面的单元测试支持
- 生成的 `FakeFeatureFlagsImpl` 类支持隔离测试
- 测试模式生成强制显式标志配置，防止意外依赖生产环境默认值

这些能力的组合——主干稳定开发（trunk-stable development）、类型安全代码生成、高效的运行时解析和全面的测试——解决了在持续开发节奏中交付数百个功能并同时保持平台稳定性的根本挑战。

### 关键源文件

| 路径 | 描述 |
|------|-------------|
| `build/make/tools/aconfig/aconfig_protos/protos/aconfig.proto` | 标志声明和值 protobuf schema |
| `build/make/tools/aconfig/aconfig/src/commands.rs` | 核心 aconfig 工具命令实现 |
| `build/make/tools/aconfig/aconfig/src/codegen/java.rs` | Java 代码生成逻辑 |
| `build/make/tools/aconfig/aconfig/src/codegen/cpp.rs` | C++ 代码生成逻辑 |
| `build/make/tools/aconfig/aconfig/src/codegen/rust.rs` | Rust 代码生成逻辑 |
| `build/make/tools/aconfig/aconfig/src/codegen/mod.rs` | CodegenMode 枚举和共享实用程序 |
| `build/make/tools/aconfig/aconfig/templates/Flags.java.template` | Java Flags 类模板 |
| `build/make/tools/aconfig/aconfig/templates/FeatureFlags.java.template` | Java FeatureFlags 接口模板 |
| `build/make/tools/aconfig/aconfig/templates/FeatureFlagsImpl.new_storage.java.template` | 新存储 FeatureFlagsImpl 模板 |
| `build/make/tools/aconfig/aconfig/templates/FeatureFlagsImpl.legacy_flag.internal.java.template` | DeviceConfig（传统 legacy）FeatureFlagsImpl 模板 |
| `build/make/tools/aconfig/aconfig/templates/ExportedFlags.java.template` | 导出的标志访问器模板 |
| `build/make/tools/aconfig/aconfig/templates/FeatureFlagsImpl.test_mode.java.template` | 测试模式 FeatureFlagsImpl 模板 |
| `build/make/tools/aconfig/aconfig/templates/FakeFeatureFlagsImpl.java.template` | 测试 fake 实现模板 |
| `build/make/tools/aconfig/aconfig/templates/CustomFeatureFlags.java.template` | 自定义委托 wrapper 模板 |
| `build/make/tools/aconfig/aconfig/templates/cpp_exported_header.template` | C++ 头文件模板 |
| `build/make/tools/aconfig/aconfig/templates/cpp_source_file.template` | C++ 源文件模板 |
| `build/soong/aconfig/init.go` | Soong 模块注册和构建规则 |
| `build/soong/aconfig/aconfig_declarations.go` | aconfig_declarations 模块类型 |
| `build/soong/aconfig/aconfig_values.go` | aconfig_values 模块类型 |
| `build/soong/aconfig/aconfig_value_set.go` | aconfig_value_set 模块类型 |
| `build/soong/aconfig/all_aconfig_declarations.go` | 收集所有声明的模块 + 单例 |
| `build/soong/aconfig/all_aconfig_declarations_extension.go` | 用于额外 API surface（Android 17）的扩展模块 |
| `build/soong/aconfig/exported_java_aconfig_library.go` | 导出的 JAR 单例 |
| `build/soong/aconfig/codegen/init.go` | 代码生成模块注册和构建规则 |
| `build/soong/aconfig/codegen/java_aconfig_library.go` | java_aconfig_library 模块类型 |
| `build/soong/aconfig/codegen/cc_aconfig_library.go` | cc_aconfig_library 模块类型 |
| `build/soong/aconfig/codegen/rust_aconfig_library.go` | rust_aconfig_library 模块类型 |
| `build/soong/aconfig/codegen/aconfig_declarations_group.go` | 组模块类型 |
| `build/make/tools/aconfig/aconfig_storage_read_api/src/lib.rs` | 存储读取 API（包括 `get_int64_flag_value`） |
| `build/make/tools/aconfig/aconfig_storage_file/src/lib.rs` | 存储文件格式、版本、`StoredFlagType` |
| `build/make/tools/aconfig/convert_finalized_flags/src/lib.rs` | 已最终确定（finalized）标志的 SDK 级别条件生成 |
| `build/make/tools/aconfig/aconfig_storage_file/protos/aconfig_storage_metadata.proto` | 存储元数据 proto |
| `system/server_configurable_flags/aconfigd/aconfigd.rc` | aconfigd init 服务定义 |
| `system/server_configurable_flags/aconfigd/src/aconfigd_commands.rs` | aconfigd 命令处理程序 |
| `build/make/tools/aconfig/aflags/src/main.rs` | aflags 设备 CLI 工具 |
| `platform_testing/libraries/flag-helpers/junit/src_base/android/platform/test/flag/junit/SetFlagsRule.java` | 标志控制测试规则 |
| `platform_testing/libraries/annotations/src/android/platform/test/annotations/EnableFlags.java` | @EnableFlags 注解 |
| `platform_testing/libraries/annotations/src/android/platform/test/annotations/DisableFlags.java` | @DisableFlags 注解 |
| `frameworks/base/AconfigFlags.bp` | 框架标志库聚合 |
| `build/release/aconfig/bp4a/Android.bp` | 发布配置值集示例 |