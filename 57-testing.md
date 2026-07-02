# 第 57 章：测试框架与基础设施

在 Android 开源项目中，测试并非事后附加在平台上的附属品，而是贯穿于构建系统、持续集成流水线以及合规认证流程每个层级的一等公民。Android 运行在由数百家原始设备制造商（OEM）生产的数十亿台设备上，这使得大规模正确性验证成为生存必需品而非奢侈品。

本章全面介绍 AOSP 中的每个主要测试子系统：从指导测试存放位置与运行方式的理念，到编译它们的构建系统模块类型，再到在主机和设备上执行它们的测试框架。每一节都会引用源码树中的实际源文件，以便你在自己的检出环境中跟进学习。

---
## 57.1  测试哲学

### 57.1.1  Android 测试金字塔

Android 的测试策略借鉴了经典的测试金字塔概念，并针对平台跨越内核、原生库、托管运行时框架和用户空间应用程序的独特挑战进行了扩展。

```
                           /\
                          /  \
                         / E2E\         Fewest, slowest, most realistic
                        /------\
                       / Integr.\       Medium count, device or emulator
                      /----------\
                     /   Unit     \     Most numerous, fastest, host-preferred
                    /--------------\
```

金字塔每一层的宽度代表测试数量，高度代表执行成本。Android 工具链积极推动测试向下迁移：

| 层级 | 常用运行器 | 目标环境 | 速度 | 示例 |
|------|-----------|---------|------|------|
| 单元测试（主机侧） | 主机 JVM 上的 JUnit / GoogleTest | 无设备 | 毫秒级 | Ravenwood、Robolectric、cc_test_host |
| 单元测试（设备侧） | AndroidJUnitRunner | 设备/模拟器 | 秒级 | 小范围的 android_test |
| 集成测试 | TradeFederation 套件 | 设备/模拟器 | 分钟级 | CTS 模块、VTS HAL 测试 |
| 端到端测试 | UIAutomator / TAPL / Flicker | 设备/模拟器 | 分钟级 | 启动器转场测试 |

### 57.1.2  主要测试套件

Android 定义了几个合规性和验证套件。每个套件是一个 TradeFederation *计划*，选择一组测试模块，每个模块通过其构建规则中的 `test_suites` 属性声明其所属套件。

| 套件 | 全称 | 目的 | 运行器 |
|------|------|------|--------|
| **CTS** | 兼容性测试套件（Compatibility Test Suite） | 验证 API 契约以确保应用兼容性 | `cts-tradefed` |
| **VTS** | 供应商测试套件（Vendor Test Suite） | 验证 Treble 边界上的 HAL/内核契约 | `vts-tradefed` |
| **GTS** | Google 测试套件（Google Test Suite） | 验证 Google 移动服务要求 | `gts-tradefed` |
| **STS** | 安全测试套件（Security Test Suite） | 验证每月安全公告的补丁 | `sts-tradefed` |
| **MTS** | 主线测试套件（Mainline Test Suite） | 验证可更新的 Mainline 模块 | `mts-tradefed` |
| **CTS-root** | 具有 root 权限的 CTS | 需要 root 权限的 CTS 模块 | `cts-root-tradefed` |
| **Catbox** | 汽车合规性 | 针对汽车构建的 CTS 子集 | `catbox-tradefed` |

### 57.1.3  主机测试 vs 设备测试

Android 测试的一个基本维度是测试执行的*位置*：

- **主机测试**在构建机器的 JVM 上运行，或以原生二进制的形式运行。它们从不接触设备。示例：`java_test_host`、`cc_test_host`、`android_robolectric_test`、`android_ravenwood_test`。

- **设备测试**在物理设备或模拟器上运行。它们通过 `adb` 推送，并由 TradeFederation 管理其生命周期。示例：`android_test`、目标为设备的 `cc_test`。

- **主机驱动的设备测试**在主机上运行控制逻辑，但在设备上执行代码。CTS 主机侧测试（`cts/hostsidetests/`）是典型示例。

构建系统通过模块类型和 `test_suites` 属性来编码这一区别。`atest` 工具利用它来决定是否需要连接设备。

```mermaid
flowchart LR
    subgraph Host["Host Machine"]
        JVM["JVM / Native Binary"]
        TF["TradeFederation"]
    end
    subgraph Device["Device / Emulator"]
        ART["ART / Dalvik"]
        Native["Native Binary"]
    end
    TF -- "adb push + am instrument" --> ART
    TF -- "adb push + shell" --> Native
    JVM -- "direct execution" --> JVM
    TF -- "host test runner" --> JVM
```

### 57.1.4  预提交和后提交的角色

Android 的 CI 管道区分两个阶段：

- **预提交**：变更*合并前*运行的测试。这些测试必须快速且可靠。`TEST_MAPPING` 文件声明哪些测试在预提交中运行。

- **后提交**：变更*合并后*运行的测试，通常针对完整构建。速度较慢、不稳定或资源密集型的测试放在这里。

`TEST_MAPPING` 系统（第 57.4 节）是声明给定目录的预提交和后提交覆盖范围的主要机制。

### 57.1.5  测试执行环境

理解测试*可以*在哪里执行对于选择合适的模块类型至关重要。

```mermaid
flowchart TB
    subgraph Environments["Test Execution Environments"]
        subgraph HostOnly["Host-Only (no device)"]
            direction TB
            H1["JUnit on host JVM"]
            H2["GoogleTest host binary"]
            H3["Python host test"]
            H4["Rust host test"]
        end
        subgraph DeviceRequired["Device Required"]
            direction TB
            D1["Instrumentation test (APK)"]
            D2["Native test on device"]
            D3["Shell command test"]
        end
        subgraph HostDriven["Host-Driven + Device"]
            direction TB
            HD1["Host-side CTS"]
            HD2["Host-side VTS"]
            HD3["Mobly multi-device"]
        end
    end
    style HostOnly fill:#c8e6c9
    style DeviceRequired fill:#fff9c4
    style HostDriven fill:#bbdefb
```

**仅限主机**的测试最快且最可靠。它们除了构建机器外没有外部依赖，并且可以在无需设备分配的 CI 中运行。Ravenwood 和 Robolectric 使得 Java/Kotlin 框架测试能够仅限主机运行。

**需要设备**的测试在真实硬件或模拟器上测试真实系统行为。它们对于硬件特定功能（摄像头、传感器、电话）以及验证系统集成至关重要。

**主机驱动**的测试将主机侧逻辑与设备交互相结合。在主机上运行的 Java 测试使用 `adb` 命令或 TradeFed 设备 API 来操作设备并验证行为。这种模式在 CTS 主机侧测试中很常见，其中测试需要安装/卸载应用、更改设备状态或验证跨进程行为。

### 57.1.6  测试大小注解

Android 使用大小注解来分类测试执行时间：

```java
import androidx.test.filters.SmallTest;
import androidx.test.filters.MediumTest;
import androidx.test.filters.LargeTest;

@SmallTest     // < 200ms, no I/O or network
@MediumTest    // < 1000ms, may use filesystem
@LargeTest     // No time limit, may use network/database
```

这些注解有多个目的：

1. TradeFed 可以按测试大小过滤，以实现快速预提交运行
2. CI 管道可以分配适当的超时时间
3. 开发者可以快速识别测试预期

AOSP 中使用的其他注解：

| 注解 | 目的 |
|------|------|
| `@Presubmit` | 必须在预提交中通过 |
| `@FlakyTest` | 已知不稳定，从预提交中排除 |
| `@RequiresDevice` | 需要物理设备（非模拟器） |
| `@SecurityTest` | 安全相关测试 |
| `@AppModeFull` | 以完整（非即时）应用模式运行 |
| `@AppModeInstant` | 以即时应用模式运行 |
| `@CddTest` | 映射到 CDD 要求 |

### 57.1.7  测试隔离原则

Android 测试力求隔离，以防止干扰：

1. **进程隔离**：每个插桩测试在自身进程中运行
2. **用户隔离**：测试可以创建和销毁测试用户
3. **状态清理**：目标准备器在测试后恢复设备状态
4. **类加载器隔离**：Ravenwood 使用 `IsolatedHostTest`，每个模块有独立的类加载器
5. **分片隔离**：每个 TradeFed 分片获得克隆的配置对象

---
## 57.2 Trade Federation（TradeFed）

### 57.2.1 概述

Trade Federation——通常简称为 TradeFed 或 TF——是 Android 的主要测试执行框架。它管理整个生命周期：设备分配、构建产物准备、测试执行、结果收集和重试逻辑。

源代码位置：
```
tools/tradefederation/
  core/         -- Main harness
  contrib/      -- Community-contributed modules
  prebuilts/    -- Pre-built JARs for bootstrapping
```

核心 Java 源码树位于：
```
tools/tradefederation/core/src/com/android/tradefed/
  command/        -- CommandScheduler, CommandRunner
  config/         -- XML configuration parsing
  invoker/        -- TestInvocation, InvocationExecution
  invoker/shard/  -- ShardHelper, StrictShardHelper, DynamicShardHelper
  testtype/       -- Test runners (IRemoteTest implementations)
  targetprep/     -- Device preparers (flash, install APK, root, etc.)
  result/         -- Result reporters and listeners
  retry/          -- BaseRetryDecision, RetryStatistics
  device/         -- Device abstraction (ITestDevice)
  build/          -- Build info providers
  suite/          -- Suite-level execution
```

### 57.2.2 架构

TradeFed 的架构围绕一系列定义明确的阶段构建，每个阶段由可插拔的 Java 对象表示，并在 XML 中配置。

```mermaid
flowchart TB
    subgraph TF["TradeFederation Process"]
        CS["CommandScheduler"]
        CS --> |"schedule"| TI["TestInvocation"]
        TI --> IE["InvocationExecution"]
        IE --> BP["Build Provider"]
        IE --> TP["Target Preparers"]
        IE --> TR["Test Runners"]
        IE --> RR["Result Reporters"]
    end
    subgraph Device
        D1["Device 1"]
        D2["Device 2"]
    end
    TP --> |"prepare"| D1
    TR --> |"execute"| D1
    RR --> |"report"| Results["Results / Logs"]
```

关键类与接口：

**CommandScheduler**（`tools/tradefederation/core/src/com/android/tradefed/command/CommandScheduler.java`）：
中央调度器，接收命令行调用，将其与可用设备匹配，并分发 `TestInvocation` 实例。它通过 `DeviceManager` 处理设备分配，并支持交互式控制台模式和无头批处理模式。

**TestInvocation**（`tools/tradefederation/core/src/com/android/tradefed/invoker/TestInvocation.java`）：
代表单个测试运行。它编排完整的流水线：

1. 获取构建产物（`IBuildProvider`）
2. 准备目标设备（`ITargetPreparer`）
3. 运行测试（`IRemoteTest`）
4. 收集结果（`ITestInvocationListener`）
5. 清理（`ITargetCleaner`）

**InvocationExecution**（`tools/tradefederation/core/src/com/android/tradefed/invoker/InvocationExecution.java`）：
驱动上述各阶段的具体执行逻辑。对于沙盒调用，`SandboxedInvocationExecution` 和 `ParentSandboxInvocationExecution` 提供隔离。

### 57.2.3 配置系统

TradeFed 使用 XML 配置文件描述测试计划。配置指定：

```xml
<configuration description="Example test config">
    <build_provider class="com.android.tradefed.build.DeviceBuildProvider" />

    <target_preparer class="com.android.tradefed.targetprep.DeviceSetup" />
    <target_preparer class="com.android.tradefed.targetprep.TestAppInstallSetup">
        <option name="test-file-name" value="MyTest.apk" />
    </target_preparer>

    <test class="com.android.tradefed.testtype.AndroidJUnitTest">
        <option name="package" value="com.example.mytest" />
        <option name="runner" value="androidx.test.runner.AndroidJUnitRunner" />
    </test>

    <result_reporter class="com.android.tradefed.result.ConsoleResultReporter" />
</configuration>
```

配置文件由 `ConfigurationFactory`（`tools/tradefederation/core/src/com/android/tradefed/config/ConfigurationFactory.java`）和 `ConfigurationXmlParser` 解析。每个 `<option>` 标签通过 `OptionSetter` 注入到目标对象中，后者使用 Java 反射和 `@Option` 注解：

```java
public class AndroidJUnitTest implements IRemoteTest, IDeviceTest {
    @Option(name = "package", description = "The test package to run.")
    private String mPackageName = null;

    @Option(name = "runner", description = "The instrumentation runner.")
    private String mRunnerName = "androidx.test.runner.AndroidJUnitRunner";
    // ...
}
```

### 57.2.4 分片

分片将测试套件拆分到多个设备或调用中，以进行并行执行。TradeFed 提供多种分片策略：

**ShardHelper**（`tools/tradefederation/core/src/com/android/tradefed/invoker/shard/ShardHelper.java`）：
创建分片调用的主要辅助类。它克隆配置对象到每个分片，以避免共享状态。源代码片段：

```java
/** Helper class that handles creating the shards and scheduling them
 *  for an invocation. */
public class ShardHelper implements IShardHelper {
    public static final String LAST_SHARD_DETECTOR = "last_shard_detector";
    public static final String SHARED_TEST_INFORMATION = "shared_test_information";
    // ...
}
```

**StrictShardHelper**：确保每个分片获得确定且不重叠的测试用例分区。

**DynamicShardHelper**：使用基于 gRPC 的动态分片服务（`ConfigurableGrpcDynamicShardingClient`），按需将测试分配给工作节点，在测试持续时间差异较大时改善负载均衡。

```mermaid
sequenceDiagram
    participant CS as CommandScheduler
    participant SH as ShardHelper
    participant S1 as Shard 1
    participant S2 as Shard 2
    participant Pool as TestsPool

    CS->>SH: shardConfig(tests, numShards=2)
    SH->>Pool: create pool of test modules
    SH->>S1: schedule(shard config clone)
    SH->>S2: schedule(shard config clone)
    S1->>Pool: poll next test
    S2->>Pool: poll next test
    Pool-->>S1: TestModule A
    Pool-->>S2: TestModule B
    S1->>S1: execute A
    S2->>S2: execute B
```

关键分片相关类：

- `TestsPoolPoller`：从共享的 `ITestsPool` 轮询
- `LocalPool`：进程内池实现
- `RemoteDynamicPool`：gRPC 支持的分发池
- `ParentShardReplicate`：将父调用复制到每个分片

### 57.2.5 重试逻辑

TradeFed 内置重试支持，用于处理不稳定测试和临时故障。重试子系统位于：

```
tools/tradefederation/core/src/com/android/tradefed/retry/
  BaseRetryDecision.java    -- Core retry logic
  IRetryDecision.java       -- Interface
  ResultAggregator.java     -- Aggregates results across retries
  RetryStatistics.java      -- Tracks retry counts and outcomes
```

`BaseRetryDecision` 实现了重试策略：

- **失败时重试**：仅重新运行失败的测试用例
- **重试次数**：可配置的最大重试次数
- **结果聚合**：`ResultAggregator` 合并多次尝试的结果，对每个测试用例采用最佳结果

重试决策通过 `IRetryDecision` 连接到 `TestInvocation`，后者检查每个测试运行模块的结果并决定是否重试。

### 57.2.6 测试类型（运行器）

TradeFed 将源码分成两个根目录。核心运行器契约 `IRemoteTest` 是 `invocation_interfaces` 根目录下的接口（`tools/tradefederation/core/invocation_interfaces/com/android/tradefed/testtype/`），而 `IDeviceTest` 位于主 `src/` 根目录（`tools/tradefederation/core/src/com/android/tradefed/testtype/`，其中也存放 TradeFed 内部运行器如 `FakeTest` 和 `TfTestLauncher`）。大多数具体的测试运行器实现位于独立的 `test_framework` 源码根目录：`tools/tradefederation/core/test_framework/com/android/tradefed/testtype/`：

| 运行器类 | 用途 |
|------------|---------|
| `AndroidJUnitTest` | 设备上的自动化测试（JUnit4/5） |
| `GTest` | 设备上的原生 GoogleTest 二进制文件 |
| `HostTest` | 主机 JVM 上的 JUnit 测试 |
| `IsolatedHostTest` | 隔离类加载器中的主机测试（Ravenwood） |
| `PythonBinaryHostTest` | 主机上的 Python 测试（`testtype/python/`） |
| `RustBinaryHostTest` | 主机上的 Rust 测试二进制文件（`testtype/rust/`） |
| `FakeTest` | 生成虚假结果以测试 TF 自身 |
| `TfTestLauncher` | 启动另一个 TF 进程 |

`IRemoteTest` 接口是所有运行器实现的契约：

```java
public interface IRemoteTest {
    void run(TestInformation testInfo, ITestInvocationListener listener)
        throws DeviceNotAvailableException;
}
```

### 57.2.7 目标准备器

目标准备器在测试运行前设置设备。`tools/tradefederation/core/src/com/android/tradefed/targetprep/` 中的关键准备器：

| 准备器 | 用途 |
|---------|---------|
| `DeviceSetup` | 配置设备设置（屏幕、语言等） |
| `DeviceFlashPreparer` | 用构建镜像刷写设备 |
| `RootTargetPreparer` | 确保设备拥有 root 权限 |
| `TestAppInstallSetup` | 安装测试 APK |
| `StopServicesSetup` | 测试期间停止框架服务 |
| `PushFilePreparer` | 推送文件到设备 |

`ITargetPreparer` 接口及其对应接口 `ITargetCleaner` 提供了设置/拆卸语义：

```java
public interface ITargetPreparer {
    void setUp(TestInformation testInfo) throws TargetSetupError,
        BuildError, DeviceNotAvailableException;
}
public interface ITargetCleaner extends ITargetPreparer {
    void tearDown(TestInformation testInfo, Throwable e)
        throws DeviceNotAvailableException;
}
```

### 57.2.8 套件模式

TradeFed 的套件模式（`ITestSuite`、`BaseTestSuite`）是 CTS、VTS、MTS 及其他合规套件的基础。关键类：

```
tools/tradefederation/core/src/com/android/tradefed/testtype/suite/
  ITestSuite.java                -- Base suite runner
  BaseTestSuite.java             -- Configurable suite loading
  ModuleDefinition.java          -- Represents a single test module
  ModuleListener.java            -- Per-module result listener
  ModuleSplitter.java            -- Splits modules for sharding
  SuiteModuleLoader.java         -- Loads module configs from disk
  TestMappingSuiteRunner.java    -- Runs tests from TEST_MAPPING
  GranularRetriableTestWrapper.java -- Per-test-case retry
```

`ModuleDefinition` 封装运行单个模块所需的一切：准备器、测试和清理。`SuiteModuleLoader` 在测试用例目录中发现 `*.config` 文件并实例化 `ModuleDefinition` 对象。

### 57.2.9 调用生命周期详解

一个完整的 TradeFed 调用遵循以下详细生命周期：

```mermaid
sequenceDiagram
    participant User
    participant CS as CommandScheduler
    participant TI as TestInvocation
    participant IE as InvocationExecution
    participant BP as BuildProvider
    participant TP as TargetPreparer[]
    participant TR as IRemoteTest[]
    participant RR as ResultReporter[]
    participant Dev as Device

    User->>CS: addCommand("test-config.xml")
    CS->>CS: allocateDevice()
    CS->>TI: invoke(context, config, rescheduler)
    TI->>IE: doSetup()
    IE->>BP: getBuild(buildInfo)
    BP-->>IE: IBuildInfo
    IE->>TP: setUp(testInfo)
    TP->>Dev: adb push, install, configure
    TI->>IE: runTests()
    loop For each IRemoteTest
        IE->>TR: run(testInfo, listener)
        TR->>Dev: execute test
        Dev-->>TR: results
        TR->>RR: testRunStarted/testStarted/testEnded
    end
    TI->>IE: doTeardown()
    IE->>TP: tearDown(testInfo)
    TP->>Dev: cleanup
    TI->>RR: invocationEnded()
    TI->>CS: releaseDevice()
```

每个阶段的关键细节：

**构建准备**（`IBuildProvider`）：

- `DeviceBuildProvider`：从构建服务器获取构建产物
- `LocalDeviceBuildProvider`：使用本地构建的产物
- `CommandLineBuildInfoBuilder`：从命令行参数构建构建信息

**目标准备**（`ITargetPreparer`）：
准备器按顺序执行，其清理操作按相反顺序执行（栈式纪律）。常见准备序列：

1. 刷写设备（`DeviceFlashPreparer`）
2. 等待启动完成
3. 配置设备设置（`DeviceSetup`）
4. 安装测试 APK（`TestAppInstallSetup`）
5. 推送数据文件（`PushFilePreparer`）
6. 如果需要，获取设备 root 权限（`RootTargetPreparer`）

**测试执行**（`IRemoteTest`）：
单个调用中可配置多个测试。每个测试通过 `ITestInvocationListener` 回调接口报告结果：

```java
public interface ITestInvocationListener {
    void invocationStarted(IInvocationContext context);
    void testRunStarted(String runName, int testCount);
    void testStarted(TestDescription test);
    void testEnded(TestDescription test, HashMap<String, Metric> metrics);
    void testFailed(TestDescription test, FailureDescription failure);
    void testRunEnded(long elapsedTime, HashMap<String, Metric> metrics);
    void invocationEnded(long elapsedTime);
}
```

### 57.2.10 多设备测试

TradeFed 支持多设备测试配置，其中单个测试模块需要多个设备。配置使用 `<device>` 标签：

```xml
<configuration description="Multi-device test">
    <device name="device1">
        <target_preparer class="...TestAppInstallSetup">
            <option name="test-file-name" value="App1.apk" />
        </target_preparer>
    </device>
    <device name="device2">
        <target_preparer class="...TestAppInstallSetup">
            <option name="test-file-name" value="App2.apk" />
        </target_preparer>
    </device>
    <test class="com.example.MultiDeviceTest" />
</configuration>
```

测试通过 `TestInformation` 访问设备：

```java
ITestDevice device1 = testInfo.getContext().getDevice("device1");
ITestDevice device2 = testInfo.getContext().getDevice("device2");
```

### 57.2.11 沙盒模式

TradeFed 可以在沙盒中运行调用以实现隔离。沙盒使用单独的类加载器或进程，防止测试代码影响框架。这对于在 CI 中运行不受信任的测试代码至关重要：

- `SandboxedInvocationExecution`：在沙盒内部运行
- `ParentSandboxInvocationExecution`：从外部协调

### 57.2.12 结果报告

TradeFed 同时支持多个结果报告器：

| 报告器 | 输出 |
|---------|--------|
| `ConsoleResultReporter` | 终端输出 |
| `TextResultReporter` | 纯文本文件 |
| `XmlResultReporter` | JUnit XML 格式 |
| `InvocationProtoResultReporter` | Protocol Buffer 格式 |
| `FileInputStreamSource` | 日志文件附件 |
| `LogSaverResultForwarder` | 保存日志到存储 |

结果包括：

- 每个测试用例的通过/失败状态
- 失败的堆栈跟踪
- 测试指标（耗时、自定义指标）
- 设备日志（logcat、bugreport）
- 失败时的截图

---
## 57.3  atest

### 57.3.1  概述

`atest` 是面向开发者的 CLI 工具，用于自动化「构建-安装-测试」循环。它将易于理解的测试引用转换为 TradeFederation 调用。

源文件：`tools/asuite/atest/atest_main.py`（约 1795 行）

来自模块文档字符串：

```python
"""Command line utility for running Android tests through TradeFederation.

atest helps automate the flow of building test modules across the Android
code base and executing the tests via the TradeFederation test harness.

atest is designed to support any test types that can be ran by TradeFederation.
"""
```

### 57.3.2  架构

atest 的执行流程遵循三个步骤，由 `Steps` 数据类控制：

```python
@dataclasses.dataclass
class Steps:
  """A dataclass that stores enabled steps."""
  build: bool
  install: bool
  test: bool
```

主入口点创建 `AtestMain` 对象并调用 `_run_all_steps()`，该方法编排以下步骤：

1. **测试发现（Test Discovery）**——查找与用户引用匹配的测试模块
2. **构建（Build）**——调用构建系统以编译测试及其依赖项
3. **测试（Test）**——通过 TradeFederation 执行

```mermaid
flowchart TB
    User["atest FrameworksCoreTests"] --> Parse["Parse Arguments"]
    Parse --> Discover["Test Discovery<br>(cli_translator, module_finder)"]
    Discover --> Build["Build Step<br>(make/soong)"]
    Build --> Install["Install Step<br>(adb install)"]
    Install --> Execute["Test Execution<br>(TradeFederation)"]
    Execute --> Report["Result Reporter"]
```

### 57.3.3  测试发现

atest 支持多种测试引用格式：

```bash
# By module name
atest FrameworksCoreTests

# By module:class
atest FrameworksCoreTests:android.os.BundleTest

# By file path
atest frameworks/base/core/tests/coretests/src/android/os/BundleTest.java

# By package
atest com.android.server.pm

# By TEST_MAPPING (current directory)
atest --test-mapping

# By class name
atest android.os.BundleTest
```

测试发现由 `tools/asuite/atest/test_finders/` 中的查找器处理：

- `module_finder.py`——搜索 `module-info.json` 数据库
- `cache_finder.py`——使用之前运行的缓存结果
- `tf_integration_finder.py`——查找 TradeFed 集成配置
- `suite_plan_finder.py`——查找套件计划（CTS、VTS 等）
- `smart_test_finder/`——基于 AI/ML 的智能测试选择

`cli_translator.py` 模块协调各查找器，并将用户输入转换为运行器可执行的 `TestInfo` 对象。

### 57.3.4  测试执行与过滤

atest 通过额外参数将许多选项传递给 TradeFederation：

```python
arg_maps = {
    'all_abi': constants.ALL_ABI,
    'annotation_filter': constants.ANNOTATION_FILTER,
    'collect_tests_only': constants.COLLECT_TESTS_ONLY,
    'custom_args': constants.CUSTOM_ARGS,
    'device_only': constants.DEVICE_ONLY,
    'disable_teardown': constants.DISABLE_TEARDOWN,
    'dry_run': constants.DRY_RUN,
    'host': constants.HOST,
    'instant': constants.INSTANT,
    'iterations': constants.ITERATIONS,
    'serial': constants.SERIAL,
    'sharding': constants.SHARDING,
    'test_filter': constants.TEST_FILTER,
    'test_timeout': constants.TEST_TIMEOUT,
    # ...
}
```

关键过滤选项：

- `--test-filter` / `-tf`：按类名或方法名过滤
- `--annotation-filter`：按 Java 注解包含/排除
- `--include-filter` / `--exclude-filter`：TradeFed 级别的模块过滤
- `--host`：强制在主机端执行
- `--device-only`：强制在设备端执行

### 57.3.5  执行模式验证

atest 会验证仅主机测试和仅设备测试不会以冲突方式混合使用。来自 `_validate_exec_mode()`：

```python
def _validate_exec_mode(args, test_infos: list[TestInfo], host_tests=None):
  all_device_modes = {x.get_supported_exec_mode() for x in test_infos}
  # In the case of '$atest <device-only> --host', exit.
  if (host_tests or args.host) and device_only_test_detected:
    # ... error and exit
  # In the case of '$atest <host-only>', we add --host to run on host-side.
  if not args.host and host_tests is None and not device_only_test_detected:
    args.host = host_only_test_detected
```

### 57.3.6  常用 atest 命令

```bash
# Run a single module
atest CtsNetTestCases

# Run a specific test class
atest CtsNetTestCases:android.net.cts.ConnectivityManagerTest

# Run a specific method
atest CtsNetTestCases:android.net.cts.ConnectivityManagerTest#testGetActiveNetwork

# Run tests from TEST_MAPPING in current directory
atest

# Run only host tests
atest --host FrameworksMockingServicesTests

# Run with sharding across 4 devices
atest LargeTestSuite --sharding 4

# Dry run (show TF command without executing)
atest --dry-run CtsNetTestCases

# Run with iterations for flakiness detection
atest --iterations 10 MyFlakyTest

# Run with coverage
atest --experimental-coverage MyTest
```

### 57.3.7  测试运行器注册表

atest 在 `test_runner_handler.py` 中维护一个测试运行器注册表。每个运行器处理不同的测试执行后端：

```python
_TEST_RUNNERS = {
    atest_tf_test_runner.AtestTradefedTestRunner.NAME: (
        atest_tf_test_runner.AtestTradefedTestRunner
    ),
    mobly_test_runner.MoblyTestRunner.NAME: (
        mobly_test_runner.MoblyTestRunner
    ),
    robolectric_test_runner.RobolectricTestRunner.NAME: (
        robolectric_test_runner.RobolectricTestRunner
    ),
    suite_plan_test_runner.SuitePlanTestRunner.NAME: (
        suite_plan_test_runner.SuitePlanTestRunner
    ),
    vts_tf_test_runner.VtsTradefedTestRunner.NAME: (
        vts_tf_test_runner.VtsTradefedTestRunner
    ),
}
```

运行器包括：

- **AtestTradefedTestRunner**：默认运行器，为大多数测试调用 TradeFed
- **MoblyTestRunner**：用于基于 Python 的多设备测试，使用 Mobly 框架
- **RobolectricTestRunner**：专用于 Robolectric 测试的运行器
- **SuitePlanTestRunner**：运行完整套件计划（cts、vts 等）
- **VtsTradefedTestRunner**：VTS 专用的 TradeFed 运行器

### 57.3.8  CLITranslator

`CLITranslator` 类（`tools/asuite/atest/cli_translator.py`）是 atest 测试发现的核心。来自源码：

```python
class CLITranslator:
  """CLITranslator class contains public method translate() and some
  private helper methods. The atest tool can call the translate() method
  with a list of strings, each string referencing a test to run.
  Translate() will "translate" this list of test strings into a list of
  build targets and a list of TradeFederation run commands.

  Translation steps for a test string reference:
      1. Narrow down the type of reference the test string could be,
         i.e. whether it could be referencing a Module, Class,
         Package, etc.
      2. Try to find the test files assuming the test string is one
         of these types of reference.
      3. If test files found, generate Build Targets and the
         Run Command.
  """
```

翻译过程使用 `module-info.json`——由 Soong 生成的构建中所有模块的数据库。该数据库将模块名称映射到其构建路径、安装路径和测试配置文件。

### 57.3.9  _AtestMain 类

主入口点是 `atest_main.py` 中的 `_AtestMain` 类：

```python
class _AtestMain:
  """Entry point of atest script."""

  def __init__(self, argv: list[str]):
    self._argv: list[str] = argv
    self._banner_printer: banner.BannerPrinter = None
    self._steps: Steps = None
    self._results_dir: str = None
    self._mod_info: module_info.ModuleInfo = None
    self._test_infos: list[test_info.TestInfo] = None
    self._test_execution_plan: _TestExecutionPlan = None
    self._acloud_proc: subprocess.Popen = None
    self._acloud_report_file: str = None
    self._test_info_loading_duration: float = 0
    self._build_duration: float = 0
```

`run()` 方法编排完整流程：

1. 解析参数（支持配置文件覆盖）
2. 验证环境（`ANDROID_BUILD_TOP` 等）
3. 如果需要，启动 acloud/AVD
4. 发现测试模块（CLITranslator）
5. 验证执行模式（主机 vs 设备）
6. 构建所需模块
7. 通过 TradeFed 执行测试
8. 报告结果

### 57.3.10  atest 中的 TEST_MAPPING 集成

当在包含 `TEST_MAPPING` 的目录中无参数调用时，atest 会自动发现并运行 presubmit 测试：

```python
def is_from_test_mapping(test_infos):
  """Check that the test_infos came from TEST_MAPPING files."""
  return list(test_infos)[0].from_test_mapping
```

`TEST_MAPPING` 测试被分为设备组和主机组：

```python
def _split_test_mapping_tests(test_infos):
  """Split Test Mapping tests into 2 groups: device and host tests."""
  assert is_from_test_mapping(test_infos)
  host_test_infos = {info for info in test_infos if info.host}
  device_test_infos = {info for info in test_infos if not info.host}
  return device_test_infos, host_test_infos
```

### 57.3.11  智能测试选择

atest 支持智能测试选择（`--sts` 标志），它使用机器学习/启发式方法来确定哪些测试对给定的代码变更加相关：

```python
_SMART_TEST_SELECTION_FLAG = '--sts'
```

智能测试选择流程：

1. 分析当前变更的 `git diff`
2. 将变更的文件映射到历史上相关的测试模块
3. 仅运行影响最大的测试
4. 显著减少 presubmit 测试时间

### 57.3.12  设备可用性检查

atest 在运行设备测试之前会验证设备可用性：

```python
def _validate_adb_devices(args, test_infos):
  """Validate the availability of connected devices via adb command."""
  if not parse_steps(args).test:
    return
  if args.no_checking_device:
    return
  all_device_modes = {x.get_supported_exec_mode() for x in test_infos}
  if constants.DEVICE_TEST in all_device_modes:
    if (not any((args.host, args.start_avd, args.acloud_create))
        and not atest_utils.get_adb_devices()):
      err_msg = (
          f'Stop running test(s): {", ".join(device_tests)} '
          f'require a device.')
      # ... exit with DEVICE_NOT_FOUND
```

### 57.3.13  多设备支持

atest 能够检测测试是否需要多台设备：

```python
def get_device_count_config(test_infos, mod_info):
  """Get the amount of desired devices from the test config."""
  max_count = 0
  for tinfo in test_infos:
    test_config, _ = test_finder_utils.get_test_config_and_srcs(
        tinfo, mod_info)
    if test_config:
      devices = atest_utils.get_config_device(test_config)
      if devices:
        max_count = max(len(devices), max_count)
  return max_count
```

```mermaid
flowchart TB
    subgraph atest["atest Architecture"]
        CLI["Command Line Interface<br>arg_parser.py"]
        Config["Config File<br>atest_configs.py"]
        Translator["CLITranslator<br>cli_translator.py"]

        subgraph Finders["Test Finders"]
            MF["ModuleFinder"]
            CF["CacheFinder"]
            TFF["TFIntegrationFinder"]
            SPF["SuitePlanFinder"]
            STF["SmartTestFinder"]
        end

        subgraph Runners["Test Runners"]
            ATF["AtestTradefedTestRunner"]
            Mobly["MoblyTestRunner"]
            Robo_R["RobolectricTestRunner"]
            Suite_R["SuitePlanTestRunner"]
            VTS_R["VtsTradefedTestRunner"]
        end

        Results["ResultReporter<br>result_reporter.py"]
    end

    CLI --> Config
    Config --> Translator
    Translator --> Finders
    Finders --> |"TestInfo"| Runners
    Runners --> Results
```

### 57.3.14  执行计划与 ACME 模式

上述默认路径会产生一个内部的 `_TestExecutionPlan`（`tools/asuite/atest/atest_main.py`），它是“本次调用的测试将如何执行”的抽象。`_TestExecutionPlan.create()` 会选择两个具体计划之一：`_TestMappingExecutionPlan` 用于 `TEST_MAPPING` 运行，`_TestModuleExecutionPlan` 用于显式的模块/类引用。每个计划都暴露 `required_build_targets()`、`requires_device_update()` 和 `execute()` 方法，因此主循环可以决定构建什么、是否需要刷新设备以及如何运行——所有这些都无需运行器代码关心测试是如何选择的。

Android 17 在此基础上叠加了一个声明式选择模型，称为 **ACME**。开发人员（或 CI 触发器）不再命名模块，而是命名在 protobuf（`test_configs_proto`，导入为 `test_configs_pb2`）中定义的 *测试触发器* 和 *执行计划*，然后 atest 将这些解析为要运行的模块。入口点在 `tools/asuite/atest/arg_parser.py` 中注册，并由 `tools/asuite/atest/acme/` 下的模块处理：

| 标志 | 处理器 | 含义 |
|------|--------|------|
| `--run-affected-triggers` | `acme/run_affected_triggers_mode.py` | 运行受本地修改文件影响的每个测试触发器 |
| `--test-execution-plans` | `acme/run_direct_mode.py` | 直接运行命名的 `TestExecutionPlan` |
| `--test-triggers` | `acme/run_direct_mode.py` | 运行由命名触发器引用的执行计划 |
| `--test-workflows` | `acme/run_direct_mode.py` | 运行命名的工作流 |

`acme_utils.py` 遍历 `test_configs.triggers`，`get_execution_plans_for_test_triggers()` 将触发器名称映射到它们引用的工作流和执行计划。受影响的触发器模式重用 `TEST_MAPPING`/`test_mapping` 机制来计算 diff 影响了哪些触发器，使开发人员能够在不手动列出模块的情况下，在本地精确重现 presubmit 将为其变更运行的内容。

在测试框架侧，Android 17 添加了一个匹配的 TradeFed 套件运行器。`ExecutionPlanSuiteRunner`（`tools/tradefederation/core/src/com/android/tradefed/testtype/suite/ExecutionPlanSuiteRunner.java`）及其面向 atest 的子类 `AtestExecutionPlanSuiteRunner`（`tools/tradefederation/core/test_framework/com/android/tradefed/testtype/suite/AtestExecutionPlanSuiteRunner.java`，由 `res/config/atest-execution-plan.xml` 配置）运行预计算的执行计划作为一个套件，而不是在 TradeFed 内部重新推导模块。它的使用被一个滚动发布标志（下一节）控制，等待功能稳定。

### 57.3.15  滚动发布控制的功能

由于 atest 持续交付给数千名开发人员，有风险的行为更改是通过百分比滚动发布而不是硬开关引入的。`tools/asuite/atest/rollout_control.py` 定义了 `RolloutControlledFeature` 对象，每个对象包含一个 `rollout_percentage`、一个 `env_control_flag`（用于在本地强制启用或禁用该功能），以及一个可选的按运行 ID 随机化的键，以便单个开发人员在一次运行中看到一致的行为。Android 17 包含了以下受控功能（以及其他功能）：

| 功能 | 环境标志 | 备注 |
|------|---------|------|
| 滚动 TradeFed 子进程输出 | `ROLLING_TF_SUBPROCESS_OUTPUT` | 实时流式传输 TF 子进程输出（100%） |
| TradeFed 准备器增量设置 | `TF_PREPARER_INCREMENTAL_SETUP` | 跨运行重用先前的设备状态（100%） |
| atest 索引并行化 | `ATEST_INDEXING_PARALLEL` | 并行解析 module-info/index 文件 |
| `AtestExecutionPlanSuiteRunner` | `USE_ATEST_EXECUTION_PLAN_SUITE_RUNNER` | 通过新的 TF 执行计划运行器运行 |
| 自动重建模块信息 | `AUTO_REBUILD_MODULE_INFO` | 自动重建过期的 `module-info.json` |
| 早期设备检查 | `EARLY_DEVICE_CHECK` | 当设备测试没有设备时快速失败 |

要强制某个功能（无论滚动百分比如何），请设置其环境标志（例如 `ATEST_INDEXING_PARALLEL=true atest ...`）。这是可见的 Android 17 加速（并行索引和增量准备器设置）背后的机制，而无需立即让每个开发人员都启用它们。
## 57.4  TEST_MAPPING

### 57.4.1  目的与格式

`TEST_MAPPING` 文件是放置在源代码旁边的 JSON 文件，用于声明当该目录（或其子目录）中的文件发生更改时应运行哪些测试。它们是代码更改与预提交/提交后测试选择之间的桥梁。

### 57.4.2  JSON 结构

`TEST_MAPPING` 文件包含一个 JSON 对象，其键是「测试组（test groups）」（通常为 `presubmit`、`postsubmit` 或自定义名称），其值是测试对象数组。

**简单示例**来自 `system/libbase/TEST_MAPPING`：

```json
{
  "presubmit": [
    {
      "name": "libbase_test"
    }
  ],
  "hwasan-presubmit": [
    {
      "name": "libbase_test"
    }
  ]
}
```

**复杂示例**来自 `frameworks/base/TEST_MAPPING`：

```json
{
  "presubmit": [
    {
      "name": "ManagedProvisioningTests"
    },
    {
      "file_patterns": [
        "ApexManager\\.java",
        "SystemServer\\.java",
        "services/tests/apexsystemservices/.*"
      ],
      "name": "ApexSystemServicesTestCases"
    },
    {
      "name": "FrameworksUiServicesTests"
    },
    {
      "name": "FrameworksCoreTests_Presubmit"
    }
  ],
  "ravenwood-presubmit": [
    {
      "name": "CtsUtilTestCasesRavenwood",
      "host": true,
      "file_patterns": ["[Rr]avenwood"]
    }
  ],
  "postsubmit-managedprofile-stress": [
    {
      "name": "ManagedProfileLifecycleStressTest"
    }
  ],
  "auto-postsubmit": [
    {
      "name": "FrameworksUiServicesTests"
    },
    {
      "name": "TestablesTests"
    }
  ],
  "wear-cts-presubmit": [
    {
      "name": "CtsWidgetTestCases",
      "options": [
        {"include-filter": "android.widget.cts.RemoteViewsTest"},
        {"include-filter": "android.widget.cts.TextViewTest"}
      ]
    }
  ]
}
```

### 57.4.3  测试对象字段

| 字段 | 类型 | 描述 |
|-------|------|-------------|
| `name` | 字符串 | 模块名称（必须与构建中的测试模块匹配） |
| `host` | 布尔值 | 若为 true，则作为主机测试运行 |
| `file_patterns` | 字符串数组 | 正则表达式模式；仅当匹配的文件发生更改时运行测试 |
| `options` | 对象数组 | TradeFed 选项（include-filter、exclude-filter 等） |

### 57.4.4  测试组

| 组 | 运行时机 | 典型内容 |
|-------|-------------|----------------|
| `presubmit` | 合并前，每次 CL | 快速、可靠的测试 |
| `presubmit-large` | 合并前，更多资源 | 较大的集成测试 |
| `postsubmit` | 合并后 | 较慢的测试、压力测试 |
| `ravenwood-presubmit` | 合并前，仅主机 | Ravenwood 框架测试 |
| `hwasan-presubmit` | 合并前，HWASAN 构建 | 内存安全测试 |
| `auto-postsubmit` | 合并后，汽车目标 | 汽车专用 |
| `wear-cts-presubmit` | 合并前，可穿戴目标 | 可穿戴专用 CTS 子集 |
| 自定义组 | CI 定义 | 任意自定义分组 |

### 57.4.5  继承与目录遍历

TEST_MAPPING 系统从更改文件所在目录*向上*遍历目录树。在 `frameworks/base/TEST_MAPPING` 中声明的测试适用于 `frameworks/base/` 下的任何更改。这使得单个文件能提供广泛的测试覆盖，同时子目录可以添加自己的更具体测试。

```mermaid
flowchart BT
    File["frameworks/base/core/java/android/os/Bundle.java<br><i>(changed file)</i>"]
    TM1["frameworks/base/core/java/android/os/TEST_MAPPING"]
    TM2["frameworks/base/core/TEST_MAPPING"]
    TM3["frameworks/base/TEST_MAPPING"]
    File --> TM1
    TM1 --> TM2
    TM2 --> TM3
    style TM3 fill:#e8f5e9
    style TM1 fill:#e8f5e9
```

### 57.4.6  TestMappingSuiteRunner

TradeFed 的 `TestMappingSuiteRunner`
(`tools/tradefederation/core/src/com/android/tradefed/testtype/suite/TestMappingSuiteRunner.java`)
从 TEST_MAPPING 文件加载并执行测试。它：

1. 收集更改路径的所有 TEST_MAPPING 文件
2. 按请求的测试组（presubmit、postsubmit 等）进行过滤
3. 应用 file_patterns 过滤
4. 将模块名称解析为测试配置
5. 通过标准套件流水线执行

### 57.4.7  TEST_MAPPING 最佳实践

1. **保持 presubmit 快速**：只包含能在 5 分钟内完成的测试
2. **使用 file_patterns**：对于大目录，将测试范围限定到相关更改
3. **避免重复**：如果父目录已经测试了某个模块，不要在子目录中重新声明
4. **逻辑分组测试**：为专门目标（汽车、可穿戴等）使用自定义组
5. **尽可能指定 host**：为主机测试添加 `"host": true` 以避免不必要的设备分配
6. **使用选项进行过滤**：应用 `include-filter` 仅从大模块运行相关的测试类

### 57.4.8  查找 TEST_MAPPING 文件

CI 系统和 atest 都会遍历目录树以查找 TEST_MAPPING 文件。搜索从更改文件所在目录开始，向上遍历到仓库根目录。

```python
# From cli_translator.py
# Pattern used to identify comments in TEST_MAPPING.
_COMMENTS_RE = re.compile(r'(?m)[\s\t]*(#|//).*|(\".*?\")')
_COMMENTS = frozenset(['//', '#'])
```

TEST_MAPPING 支持注释（以 `//` 或 `#` 开头的行），这是非标准 JSON。解析器会在 JSON 解析之前去除这些注释。

### 57.4.9  验证

TEST_MAPPING 文件会在预提交时进行验证。验证检查：

- 有效的 JSON（去除注释后）
- 所有引用的测试模块在构建中存在
- 测试组名称与已知组匹配
- 选项是有效的 TradeFed 选项
- 无循环引用

---
## 57.5  构建系统测试模块（Build System Test Modules）

### 57.5.1  概述（Overview）

Soong 构建系统为每种支持的测试语言和框架提供了专用的模块类型。每种模块类型封装了：

- 编译规则
- TradeFed XML 配置的自动生成
- 测试套件（test suite）成员资格
- 安装到正确目录

### 57.5.2  android_test（Java/Kotlin 插桩测试）

最常见的 Java 测试模块类型。它构建包含测试代码的 APK，并通过 `am instrument` 将其安装到设备上。

```blueprint
android_test {
    name: "FrameworksCoreTests",
    srcs: ["src/**/*.java"],
    static_libs: [
        "androidx.test.runner",
        "androidx.test.rules",
        "mockito-target-minus-junit4",
        "truth",
    ],
    test_suites: ["device-tests"],
    platform_apis: true,
    certificate: "platform",
    instrumentation_for: "framework",
}
```

构建系统使用 `build/soong/tradefed/autogen.go` 中的 `AutoGenInstrumentationTestConfig()` 自动生成 `AndroidTest.xml`（TradeFed 配置文件）。

### 57.5.3  cc_test（原生 GoogleTest）

在 `build/soong/cc/test.go` 中定义。通过以下方式注册：

```go
func init() {
    android.RegisterModuleType("cc_test", TestFactory)
    android.RegisterModuleType("cc_test_library", TestLibraryFactory)
    android.RegisterModuleType("cc_benchmark", BenchmarkFactory)
    android.RegisterModuleType("cc_test_host", TestHostFactory)
    android.RegisterModuleType("cc_benchmark_host", BenchmarkHostFactory)
}
```

来自源码的关键属性：

```go
type TestLinkerProperties struct {
    // if set, build against the gtest library. Defaults to true.
    Gtest *bool

    // if set, use the isolated gtest runner. Defaults to false.
    Isolated *bool
}

type TestBinaryProperties struct {
    // list of files or filegroup modules that provide data
    Data []string `android:"path,arch_variant"`

    // the name of the test configuration
    Test_config *string `android:"path,arch_variant"`

    // Add RootTargetPreparer to auto generated test config
    Require_root *bool

    // Add RunCommandTargetPreparer to stop framework
    Disable_framework *bool

    // Flag to indicate whether to create test config automatically
    Auto_gen_config *bool

    // Add parameterized mainline modules
    Test_mainline_modules []string

    // Install the test into a folder named for the module
    Per_testcase_directory *bool
}
```

当 `gtest` 为 `true`（默认）时，构建系统自动链接 `libgtest_main` 和 `libgtest`：

```go
func (test *testDecorator) linkerDeps(ctx BaseModuleContext, deps Deps) Deps {
    if test.gtest() {
        if ctx.useSdk() && ctx.Device() {
            deps.StaticLibs = append(deps.StaticLibs,
                "libgtest_main_ndk_c++", "libgtest_ndk_c++")
        } else if test.isolated(ctx) {
            deps.StaticLibs = append(deps.StaticLibs, "libgtest_isolated_main")
            deps.SharedLibs = append(deps.SharedLibs, "liblog")
        } else {
            deps.StaticLibs = append(deps.StaticLibs, "libgtest_main", "libgtest")
        }
    }
    return deps
}
```

根据目标平台设置 GTest 标志：

```go
func (test *testDecorator) linkerFlags(ctx ModuleContext, flags Flags) Flags {
    if !test.gtest() {
        return flags
    }
    flags.Local.CFlags = append(flags.Local.CFlags, "-DGTEST_HAS_STD_STRING")
    if ctx.Host() {
        switch ctx.Os() {
        case android.Windows:
            flags.Local.CFlags = append(flags.Local.CFlags, "-DGTEST_OS_WINDOWS")
        case android.Linux:
            flags.Local.CFlags = append(flags.Local.CFlags, "-DGTEST_OS_LINUX")
        case android.Darwin:
            flags.Local.CFlags = append(flags.Local.CFlags, "-DGTEST_OS_MAC")
        }
    } else {
        flags.Local.CFlags = append(flags.Local.CFlags, "-DGTEST_OS_LINUX_ANDROID")
    }
    return flags
}
```

`cc_test` 示例：

```blueprint
cc_test {
    name: "libbase_test",
    defaults: ["libbase_test_defaults"],
    srcs: [
        "chrono_utils_test.cpp",
        "endian_test.cpp",
        "errors_test.cpp",
        "expected_test.cpp",
        "file_test.cpp",
        "logging_test.cpp",
        "mapped_file_test.cpp",
        "parsebool_test.cpp",
        "parsedouble_test.cpp",
        "parseint_test.cpp",
        "result_test.cpp",
        "scopeguard_test.cpp",
        "stringprintf_test.cpp",
        "strings_test.cpp",
    ],
    test_suites: ["device-tests"],
}
```

### 57.5.4  进程隔离的 GoogleTest（gtest_extras）

在 57.5.3 中见到的 `isolated: true` 属性将默认的 `libgtest_main` 替换为 `libgtest_isolated_main`，后者是 `system/testing/gtest_extras/` 中进程隔离 gtest 运行器的静态库入口点（运行器代码约 2.3K 行，加上其自身测试约 4.8K 行）。隔离运行器（`gtest_isolated/`）不会在一个地址空间中运行所有测试方法，而是为每个测试 `fork()` 一个子进程（位于 `system/testing/gtest_extras/gtest_isolated/Isolate.cpp`）并等待它完成，根据可配置的任务数（`gtest_isolated/Options.h`）同时运行多个测试。

进程隔离带来了单进程运行器无法实现的两点好处。崩溃或损坏全局状态的测试不再会拖垮整个二进制文件：故障被限制在其自身的子进程中，父进程记录终止信号（`Isolate.cpp` 通过 `WIFSIGNALED` 报告 `terminated by signal:`），其余测试仍然可以运行。此外，每个子进程都有每个测试的挂钟截止时间（`Options.h` 中的 `deadline_threshold_ms`）；挂起的测试会被杀死并报告为超时，而不会阻塞整个运行过程。这就是为什么故意执行故障和信号处理路径的低级套件——如 bionic、ART 的原生桥测试以及 jemalloc/scudo 分配器测试——会选择 `isolated: true` 并链接 `libgtest_isolated`。除此之外，运行器是即插即用的：来自 57.5.3 的同一份 GoogleTest 编写的 `cc_test` 源码可以针对两个入口点进行构建。

### 56.5.5  cc_test_host

`cc_test` 的一个便捷变体，仅针对主机：

```go
func TestHostFactory() android.Module {
    module := NewTest(android.HostSupported)
    return module.Init()
}
```

### 57.5.6  rust_test

在 `build/soong/rust/test.go` 中定义。属性与 `cc_test` 类似：

```go
type TestProperties struct {
    No_named_install_directory *bool
    Test_config *string `android:"path,arch_variant"`
    Test_config_template *string `android:"path,arch_variant"`
    Test_suites []string `android:"arch_variant"`
    Data []string `android:"path,arch_variant"`
    Data_libs []string `android:"arch_variant"`
    Data_bins []string `android:"arch_variant"`
    Auto_gen_config *bool
    // if set, build with the standard Rust test harness. Defaults to true.
    Test_harness *bool
    Test_options android.CommonTestOptions
    Require_root *bool
}
```

当 `test_harness` 为 `true`（默认）时，Rust 编译器会使用 `--test` 调用，这会启用内置测试框架，发现带有 `#[test]` 注解的函数。

示例：

```blueprint
rust_test {
    name: "libkeystore2_test",
    crate_name: "keystore2_test",
    srcs: ["tests/*.rs"],
    test_suites: ["general-tests"],
    static_libs: ["libkeystore2"],
}
```

### 57.5.7  python_test_host

在 `build/soong/python/test.go` 中定义：

```go
func init() {
    registerPythonTestComponents(android.InitRegistrationContext)
}

func registerPythonTestComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("python_test_host", PythonTestHostFactory)
    ctx.RegisterModuleType("python_test", PythonTestFactory)
}
```

Python 测试选项包括运行器选择：

```go
type TestOptions struct {
    android.CommonTestOptions
    // Runner for the test. Supports "tradefed" and "mobly"
    // (for multi-device tests). Default is "tradefed".
    Runner *string
    // Metadata to describe the test configuration.
    Metadata []Metadata
}
```

### 57.5.8  java_test_host

在主机 JVM 上运行的 Java 测试。通常用于主机端 CTS 测试，这些测试使用 `adb` 以编程方式与设备交互。

```blueprint
java_test_host {
    name: "CtsAppSecurityHostTestCases",
    srcs: ["src/**/*.java"],
    libs: [
        "cts-tradefed",
        "tradefed",
        "compatibility-host-util",
    ],
    test_suites: ["cts", "general-tests"],
}
```

### 57.5.9  自动生成的测试配置（Auto-Generated Test Configuration）

构建系统的 `tradefed` 包（`build/soong/tradefed/autogen.go`）自动为测试模块生成 TradeFed XML 配置。关键函数是 `AutoGenTestConfig()`：

```go
type AutoGenTestConfigOptions struct {
    Name                    string
    OutputFileName          string
    TestConfigProp          *string
    TestConfigTemplateProp  *string
    TestSuites              []string
    Config                  []Config
    OptionsForAutogenerated []Option
    TestRunnerOptions       []Option
    AutoGenConfig           *bool
    UnitTest                *bool
    TestInstallBase         string
    DeviceTemplate          string
    HostTemplate            string
    HostUnitTestTemplate    string
    StandaloneTest          *bool
}

func AutoGenTestConfig(ctx android.ModuleContext,
    options AutoGenTestConfigOptions) android.Path {
    // ...
    if ctx.Device() {
        autogenTemplate(ctx, name, autogenPath,
            options.DeviceTemplate, configs, ...)
    } else {
        if Bool(options.UnitTest) {
            autogenTemplate(ctx, name, autogenPath,
                options.HostUnitTestTemplate, configs, ...)
        } else {
            autogenTemplate(ctx, name, autogenPath,
                options.HostTemplate, configs, ...)
        }
    }
    // ...
}
```

自动生成使用 `sed` 替换模板 XML 文件中的占位符：

```go
var autogenTestConfig = pctx.StaticRule("autogenTestConfig", blueprint.RuleParams{
    Command: "sed 's&{MODULE}&${name}&g;" +
        "s&{EXTRA_CONFIGS}&'${extraConfigs}'&g;" +
        "s&{EXTRA_TEST_RUNNER_CONFIGS}&'${extraTestRunnerConfigs}'&g;" +
        "s&{OUTPUT_FILENAME}&'${outputFileName}'&g;" +
        "s&{TEST_INSTALL_BASE}&'${testInstallBase}'&g' $template > $out",
    // ...
})
```

### 57.5.10  模块类型总结（Module Type Summary）

```mermaid
graph TB
    subgraph Java["Java / Kotlin"]
        AT["android_test"]
        JTH["java_test_host"]
        ART["android_ravenwood_test"]
        ROBO["android_robolectric_test"]
    end
    subgraph Native["C / C++"]
        CT["cc_test"]
        CTH["cc_test_host"]
        CB["cc_benchmark"]
        CF["cc_fuzz"]
    end
    subgraph Rust
        RT["rust_test"]
        RF["rust_fuzz"]
    end
    subgraph Python
        PTH["python_test_host"]
        PT["python_test"]
    end

    AT --> TF["TradeFederation"]
    JTH --> TF
    ART --> TF
    ROBO --> TF
    CT --> TF
    CTH --> TF
    CB --> TF
    CF --> Fuzzer["Fuzz Engine"]
    RT --> TF
    RF --> Fuzzer
    PTH --> TF
    PT --> TF
```

### 57.5.11  独立测试（Standalone Tests）

`cc_test` 的 `standalone_test` 属性支持自包含的测试包，该包可以捆绑其共享库依赖：

```go
// Install the test's dependencies into a folder named standalone-libs
// relative to the test's installation path.
Standalone_test *bool
```

启用后，构建系统将：

1. 收集所有传递的共享库依赖
2. 将它们安装到测试二进制文件旁边
3. 在自动生成的配置中设置 `ld-library-path`
4. 为独立目录创建打包规格

来自 `build/soong/cc/test.go`：

```go
if Bool(test.Properties.Standalone_test) {
    packagingSpecsBuilder := depset.NewBuilder[android.PackagingSpec](
        depset.TOPOLOGICAL)
    ctx.VisitDirectDepsProxy(func(dep android.ModuleProxy) {
        deps := android.OtherModuleProviderOrDefault(ctx, dep,
            android.InstallFilesProvider)
        packagingSpecsBuilder.Transitive(deps.TransitivePackagingSpecs)
    })
    for _, standaloneTestDep := range packagingSpecsBuilder.Build().ToList() {
        if standaloneTestDep.SrcPath() == nil { continue }
        if standaloneTestDep.SkipInstall() { continue }
        if standaloneTestDep.Partition() == "data" { continue }
        test.binaryDecorator.baseInstaller.installStandaloneTestDep(
            ctx, standaloneTestDep)
    }
}
```

并且 TradeFed 配置会获得库路径：

```go
if Bool(options.StandaloneTest) {
    options.TestRunnerOptions = append(options.TestRunnerOptions, Option{
        Name:  "ld-library-path",
        Value: "{TEST_INSTALL_BASE}/" + name + "/" +
            ctx.Arch().ArchType.String() + "/standalone-libs",
    })
}
```

### 57.5.12  基准测试模块（Benchmark Modules）

`cc_benchmark` 模块类型使用 Google Benchmark 构建性能基准测试二进制文件：

```go
func BenchmarkFactory() android.Module {
    module := NewBenchmark(android.HostAndDeviceSupported)
    module.testModule = true
    return module.Init()
}
```

基准测试会自动链接 `libgoogle-benchmark`：

```go
func (benchmark *benchmarkDecorator) linkerDeps(ctx DepsContext, deps Deps) Deps {
    deps = benchmark.binaryDecorator.linkerDeps(ctx, deps)
    deps.StaticLibs = append(deps.StaticLibs, "libgoogle-benchmark")
    return deps
}
```

基准测试会安装到单独的目录：

```go
benchmark.binaryDecorator.baseInstaller.dir = filepath.Join(
    "benchmarktest", ctx.ModuleName())
benchmark.binaryDecorator.baseInstaller.dir64 = filepath.Join(
    "benchmarktest64", ctx.ModuleName())
```

基准测试示例：

```blueprint
cc_benchmark {
    name: "libutils_benchmark",
    srcs: ["Looper_bench.cpp", "String8_bench.cpp"],
    shared_libs: ["libutils"],
    test_suites: ["device-tests"],
}
```

### 57.5.13  测试配置模板（Test Config Templates）

构建系统使用模板 XML 文件自动生成 TradeFed 配置。代码中引用的关键模板：

| 模板变量 | 用途 |
|----------|------|
| `${NativeTestConfigTemplate}` | 设备 cc_test |
| `${NativeHostTestConfigTemplate}` | 主机 cc_test |
| `${NativeBenchmarkTestConfigTemplate}` | cc_benchmark |
| `${InstrumentationTestConfigTemplate}` | android_test |
| `${RobolectricTestConfigTemplate}` | android_robolectric_test |
| `${RavenwoodTestConfigTemplate}` | android_ravenwood_test |

模板包含需要被替换的占位符：

- `{MODULE}` — 模块名称
- `{EXTRA_CONFIGS}` — 额外的 XML 配置元素
- `{EXTRA_TEST_RUNNER_CONFIGS}` — 运行器特定选项
- `{OUTPUT_FILENAME}` — 输出文件名
- `{TEST_INSTALL_BASE}` — 安装基目录

### 57.5.14  TestSuiteInfo 提供器（TestSuiteInfo Provider）

所有测试模块都设置了 `TestSuiteInfoProvider`，以便构建系统和 CI 可以发现测试属性：

```go
ctx.SetTestSuiteInfo(android.TestSuiteInfo{
    NameSuffix:           c.SubName(),
    TestSuites:           test.InstallerProperties.Test_suites,
    MainFile:             file,
    MainFileStem:         file.Base(),
    ConfigFile:           test.testConfig,
    ExtraConfigs:         test.extraTestConfigs,
    Data:                 test.data,
    NeedsArchFolder:      true,
    PerTestcaseDirectory: Bool(test.Properties.Per_testcase_directory),
    IsUnitTest:           Bool(test.Properties.Test_options.Unit_test),
})
```

`IsUnitTest` 标志将主机测试标记为单元测试（unit tests），这将会：

- 将它们添加到 `host-unit-tests` 套件
- 在 CI 中启用更快的执行路径
- 允许在 `atest` 中使用 `--host` 进行过滤
## 57.6  CTS——兼容性测试套件

### 57.6.1  概述

兼容性测试套件（Compatibility Test Suite，CTS）是 Android 生态系统兼容性保证的基石。每台搭载 Google Play 的设备都必须通过 CTS。CTS 验证公共 SDK  API 的行为是否符合其记录的约定。

源代码位置：`cts/`

```
cts/
  tests/          -- Device-side test modules (96 directories)
  hostsidetests/  -- Host-side test modules (102 directories)
  apps/           -- Test helper apps (CtsVerifier, etc.)
  common/         -- Shared utilities
  libs/           -- Shared libraries
  tools/          -- CTS-specific tooling
  suite/          -- Suite configuration
  build/          -- Build configuration
```

### 57.6.2  测试组织

CTS 按照 Android API 领域组织测试。大多数 CTS 设备端测试包位于 `cts/tests/tests/` 下，每个目录通常对应一个框架包或子系统：

| 目录 | API 领域 |
|-----------|----------|
| `cts/tests/tests/app/` | 活动（Activity）、服务（Service）、内容提供者（ContentProvider） |
| `cts/tests/tests/net/` | 网络 API |
| `cts/tests/tests/media/` | 媒体编解码器、播放器、录音机 |
| `cts/tests/tests/security/` | 安全/加密 API |
| `cts/tests/netlegacy22.permission/` | 旧版权限模型 |
| `cts/tests/tests/widget/` | UI 小部件 |
| `cts/tests/tests/graphics/` | 图形、画布（Canvas）、OpenGL |
| `cts/tests/camera/` | Camera2 API |
| `cts/tests/tests/telecom/` | 电话/电信 |
| `cts/tests/accessibility/` | 无障碍服务 |

位于 `cts/hostsidetests/` 下的主机端测试测试需要主机级协调的行为，例如：

| 目录 | 目的 |
|-----------|---------|
| `cts/hostsidetests/appsecurity/` | 应用签名、权限、隔离 |
| `cts/hostsidetests/devicepolicy/` | 设备管理、托管配置文件 |
| `cts/hostsidetests/apex/` | APEX 模块测试 |
| `cts/hostsidetests/backup/` | 备份与恢复 |
| `cts/hostsidetests/car/` | 汽车功能 |
| `cts/hostsidetests/blobstore/` | Blob 存储 API |

### 57.6.3  CTS 模块结构

一个典型的 CTS 设备测试模块：

```
cts/tests/net/
  Android.bp             -- Build rule (android_test)
  AndroidManifest.xml    -- Test APK manifest
  AndroidTest.xml        -- TradeFed configuration
  src/                   -- Test source code
  res/                   -- Test resources (if needed)
```

构建规则声明 CTS 套件成员资格：

```blueprint
android_test {
    name: "CtsNetTestCases",
    defaults: ["cts_defaults"],
    srcs: ["src/**/*.java"],
    test_suites: [
        "cts",
        "general-tests",
    ],
    static_libs: [
        "ctstestrunner-axt",
        "compatibility-device-util-axt",
    ],
}
```

### 57.6.4  CtsVerifier

CtsVerifier（位于 `cts/apps/CtsVerifier/`）是一个特殊的交互式测试应用，用于验证无法自动化的硬件相关行为：

```
cts/apps/CtsVerifier/
  AndroidManifest.xml
  src/               -- Test activities
  res/               -- UI resources
  jni/               -- Native test helpers
  assets/            -- Test data
```

CtsVerifier 涵盖：
- 传感器精度（加速度计、陀螺仪）
- 音频路由和延迟
- 相机图像质量
- 蓝牙、NFC、Wi-Fi 行为
- USB 连接
- 生物识别注册

操作员使用 CtsVerifier 应用手动执行每个测试，并确认通过/失败结果。

### 57.6.5  运行 CTS

```bash
# Full CTS run
cts-tradefed run cts

# Single module
cts-tradefed run cts --module CtsNetTestCases

# Single test
cts-tradefed run cts --module CtsNetTestCases \
    --test android.net.cts.ConnectivityManagerTest

# With retry
cts-tradefed run retry --retry <session_id>

# Using atest
atest CtsNetTestCases
```

### 57.6.6  CTS 架构

```mermaid
flowchart TB
    subgraph Host["Host: cts-tradefed"]
        Suite["CompatibilityTestSuite"]
        Loader["SuiteModuleLoader"]
        Sched["CommandScheduler"]
    end
    subgraph Device["Target Device"]
        Runner["AndroidJUnitRunner"]
        TestAPK["CTS Test APK"]
        Framework["Android Framework"]
    end

    Sched --> Suite
    Suite --> Loader
    Loader --> |"load .config files"| Modules["Module Definitions"]
    Modules --> |"for each module"| Prep["Target Preparers<br>(install APK)"]
    Prep --> Runner
    Runner --> TestAPK
    TestAPK --> |"test API"| Framework
    Runner --> |"results"| Results["Result XML"]
```

### 57.6.7  CTS 默认值

CTS 测试使用共享的 `cts_defaults` 来确保一致配置：

```blueprint
java_defaults {
    name: "cts_defaults",
    platform_apis: true,
    optimize: {
        enabled: false,
    },
    static_libs: [
        "ctstestrunner-axt",
        "compatibility-device-util-axt",
        "junit",
        "truth",
    ],
    test_suites: [
        "cts",
        "general-tests",
    ],
}
```

### 57.6.8  跨设备 CTS 分片

对于大型 CTS 运行（10,000+ 测试用例），分片至关重要。CTS 支持：
- **静态分片**：将模块拆分为 N 个相等的分片
- **动态分片**：使用基于池的方法进行负载均衡
- **模块级分片**：每个模块在一个设备上运行
- **测试级分片**：模块内的单个测试用例进行拆分

```bash
# Shard across 4 devices
cts-tradefed run cts --shard-count 4

# Dynamic sharding with pool
cts-tradefed run cts --enable-token-sharding
```

### 57.6.9  CTS 结果结构

CTS 生成结构化结果：

```
android-cts/results/
  YYYY.MM.DD_HH.MM.SS/
    test_result.xml           -- JUnit XML results
    test_result_failures.html -- Human-readable failures
    compatibility_result.xsl  -- XSL stylesheet
    result.pb                 -- Protocol buffer results
    invocation_summary.txt    -- Summary
    device_logcat*.txt        -- Device logs
    host_log*.txt             -- Host logs
```

`test_result.xml` 是用于合规认证提交的规范结果文件。

### 57.6.10  CTS 模块开发工作流

```mermaid
flowchart TB
    Write["Write test code"] --> Build["Build: make CtsMyApiTestCases"]
    Build --> Run["Run: atest CtsMyApiTestCases"]
    Run --> Debug["Debug failures"]
    Debug --> |"fix"| Write
    Run --> |"pass"| Verify["Verify with cts-tradefed"]
    Verify --> Submit["Submit to AOSP"]
    Submit --> CI["CI runs full CTS"]
```

---
## 57.7  VTS——供应商测试套件（Vendor Test Suite）

### 57.7.1  概览

供应商测试套件（VTS）验证 Android 框架与供应商实现之间跨越 Treble 架构边界的约定。CTS 测试的是公共 SDK，而 VTS 测试的是 HAL 实现、VNDK 以及内核接口。

源代码位置：
```
test/vts/          -- VTS infrastructure and tools
test/vts-testcase/ -- VTS test cases
```

### 57.7.2  测试类别

VTS 测试用例组织在 `test/vts-testcase/` 下：

**HAL 测试**（`test/vts-testcase/hal/`）：

- `automotive/`——汽车 HAL 测试
- `neuralnetworks/`——NNAPI HAL 测试
- `thermal/`——热 HAL 测试
- `treble/`——Treble 合规性测试
- `usb/`——USB HAL 测试

**内核测试**（`test/vts-testcase/kernel/`）：

- `abi/`——内核 ABI 稳定性
- `api/`——内核 API 合规性
- `bow/`——写入时阻塞（Block on write）测试
- `checkpoint/`——检查点支持
- `encryption/`——磁盘加密
- `f2fs/`——F2FS 文件系统测试
- `fuse_bpf/`——FUSE BPF 测试
- `gki/`——通用内核映像（Generic Kernel Image）测试
- `ltp/`——Linux 测试项目（Linux Test Project）集成
- `virtual_ab/`——虚拟 A/B 测试
- `zram/`——ZRAM 压缩测试

**VNDK 测试**（`test/vts-testcase/vndk/`）：

- `abi/`——VNDK ABI 稳定性
- `dependency/`——VNDK 依赖关系验证
- `files/`——VNDK 文件列表校验
- `golden/`——黄金映像对比

### 57.7.3  HAL 测试方法

VTS HAL 测试验证供应商 HAL 实现是否符合其 HIDL/AIDL 接口定义。测试框架：

1. 通过 `hwservicemanager` 或 `servicemanager` 发现设备上的 HAL 实例
2. 打开到每个 HAL 的客户端连接
3. 使用已知输入调用接口方法
4. 根据接口规范校验输出

```mermaid
sequenceDiagram
    participant VTS as VTS Test
    participant SM as ServiceManager
    participant HAL as Vendor HAL

    VTS->>SM: getService("android.hardware.thermal@2.0::IThermal")
    SM-->>VTS: IThermal binder proxy
    VTS->>HAL: getTemperatures(TemperatureType.SKIN)
    HAL-->>VTS: Temperature[]
    VTS->>VTS: assert temperatures within valid range
```

### 57.7.4  Treble 合规性

位于 `test/vts-testcase/hal/treble/` 下的 Treble 测试验证架构分离：

- **VINTF 清单校验**：验证供应商清单是否正确声明了所有 HAL
- **框架-供应商分离**：确保不存在未授权的跨边界依赖
- **VNDK 使用**：校验供应商代码仅使用 VNDK 库

### 57.7.5  内核测试

VTS 内核测试（`test/vts-testcase/kernel/`）验证内核行为：

- **GKI 测试**：验证通用内核映像（Generic Kernel Image）合规性
- **ABI 测试**：确保内核 ABI 稳定性以支持模块加载
- **LTP 集成**：在 Android 上运行 Linux 测试项目（Linux Test Project）测试
- **系统调用测试**：验证系统调用行为是否符合要求

### 57.7.6  运行 VTS

```bash
# Full VTS run
vts-tradefed run vts

# Single module
vts-tradefed run vts --module VtsHalThermalV2_0TargetTest

# Using atest
atest VtsHalThermalV2_0TargetTest

# Kernel test
atest vts_kernel_gki_test
```

### 57.7.7  VTS 与 CTS：Treble 边界

```mermaid
flowchart TB
    subgraph Framework["Framework (CTS Domain)"]
        SDK["Public SDK APIs"]
        SystemAPI["System APIs"]
        HiddenAPI["Hidden APIs"]
    end
    subgraph Boundary["Treble Boundary"]
        AIDL["AIDL HAL Interfaces"]
        HIDL["HIDL HAL Interfaces"]
        VNDK["VNDK Libraries"]
    end
    subgraph Vendor["Vendor (VTS Domain)"]
        HALImpl["HAL Implementations"]
        Kernel["Kernel Modules"]
        Firmware["Firmware"]
    end

    CTS_Label["CTS Tests"]:::suite --> SDK
    CTS_Label --> SystemAPI
    VTS_Label["VTS Tests"]:::suite --> AIDL
    VTS_Label --> HIDL
    VTS_Label --> VNDK
    VTS_Label --> HALImpl
    VTS_Label --> Kernel

    classDef suite fill:#e3f2fd,stroke:#1565c0
```

CTS 测试的是边界的 *框架* 侧——即应用使用的 API。VTS 测试的是 *供应商* 侧——即 HAL 实现、VNDK 合规性以及内核行为。两者共同强制执行 Treble 约定，使得框架和供应商组件能够独立更新。

### 57.7.8  运行 VTS HAL 测试

一个典型的 VTS HAL 测试调用：

```bash
# Discover available HAL tests
vts-tradefed list modules | grep -i thermal

# Run a specific HAL test
vts-tradefed run vts --module VtsHalThermalTargetTest

# Run all HAL tests for a specific HAL
vts-tradefed run vts --include-filter 'VtsHal*Thermal*'
```

VTS HAL 测试使用 `GTest` 运行器（用于 C++ 测试）和 `HostTest`（用于基于 Python 的测试）。测试二进制文件是针对 HAL 接口头文件编译的，并与 HAL 客户端库链接。

### 57.7.9  VINTF 清单测试

一项关键的 VTS 测试验证 VINTF（供应商接口）清单。该清单声明设备提供哪些 HAL：

```xml
<manifest version="2.0" type="device">
    <hal format="aidl">
        <name>android.hardware.thermal</name>
        <version>1</version>
        <fqname>IThermal/default</fqname>
    </hal>
</manifest>
```

VTS 测试验证：

- 每个声明的 HAL 在运行时实际可用
- 不存在未声明的 HAL（即没有隐藏的实现）
- 版本号与接口定义匹配
- 满足框架兼容性矩阵（Framework Compatibility Matrix）的要求

---
## 57.8 Ravenwood——主机端框架测试

### 57.8.1 概述

Ravenwood 是 Android 在主机 JVM 上运行框架测试的解决方案，无需设备或模拟器。它提供了一个轻量级环境，使 Android 框架类直接在 JDK 21+ 主机 JVM 上执行，将测试执行时间从数分钟大幅缩短至数秒。

来源：`build/soong/java/ravenwood.go`（约 602 行）

### 57.8.2 模块类型：android_ravenwood_test

`android_ravenwood_test` 模块类型在 `ravenwood.go` 中注册：

```go
func RegisterRavenwoodBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("android_ravenwood_test", ravenwoodTestFactory)
    ctx.RegisterModuleType("android_ravenwood_libgroup", ravenwoodLibgroupFactory)
}
```

工厂函数设置默认的测试套件成员：

```go
func ravenwoodTestFactory() android.Module {
    module := &ravenwoodTest{}
    module.addHostAndDeviceProperties()
    module.AddProperties(&module.aaptProperties,
        &module.testProperties, &module.ravenwoodTestProperties)
    module.Module.dexpreopter.isTest = true
    module.Module.linter.properties.Lint.Test_module_type = proptools.BoolPtr(true)

    module.testProperties.Test_suites = []string{
        "general-tests",
        "ravenwood-tests",
    }
    // ...
    InitJavaModule(module, android.DeviceSupported)
    return module
}
```

### 57.8.3 架构

Ravenwood 测试声明了 `android.DeviceSupported`，但在生成时被*强制*指定为主机 OS：

```go
func (r *ravenwoodTest) GenerateAndroidBuildActions(ctx android.ModuleContext) {
    r.forceOSType = ctx.Config().BuildOS
    r.forceArchType = ctx.Config().BuildArch
    // ...
}
```

这意味着测试被编译为设备 JAR（使用 Android SDK 类），但在主机 JVM 上执行。Ravenwood 运行时提供了主机上不可用的 Android 框架类的桩/影子（stub/shadow）实现。

```mermaid
flowchart LR
    subgraph Build["Build Time"]
        Source["Test Source<br>(uses android.* APIs)"]
        Source --> Compile["Compile as device JAR"]
    end
    subgraph Runtime["Host JVM Runtime"]
        JAR["Test JAR"]
        RW["ravenwood-runtime<br>(framework stubs)"]
        Utils["ravenwood-utils"]
        JNI["JNI libs<br>(host-built)"]
        JAR --> Runner["IsolatedHostTest"]
        RW --> Runner
        Utils --> Runner
        JNI --> Runner
    end
    Compile --> JAR
```

### 57.8.4 Ravenwood 属性

```go
type ravenwoodTestProperties struct {
    // Specify the name of the Instrumentation subclass to use.
    Instrumentation_class *string

    // Specify the package name of the test target apk.
    Target_package_name *string

    // Specify another android_app module here to copy it to the
    // test directory, so that the ravenwood test can access it.
    Target_resource_apk *string

    // Specify whether to build resources.
    Build_resources *bool
}
```

### 57.8.5 运行时组件

Ravenwood 依赖于两个库组：

- **ravenwood-utils**：编译时需要的工具库
- **ravenwood-runtime**：提供框架类实现的运行时环境

两者都是 `android_ravenwood_libgroup` 模块，它们将 JAR 和 JNI 库安装到测试旁边：

```go
func (r *ravenwoodLibgroup) GenerateAndroidBuildActions(ctx android.ModuleContext) {
    r.forceOSType = ctx.Config().BuildOS
    r.forceArchType = ctx.Config().BuildArch

    // Install JAR libraries
    for _, lib := range r.ravenwoodLibgroupProperties.Libs {
        libJar := android.OutputFileForModule(ctx, libModule, "")
        ctx.InstallFile(installPath, libJar.Base(), libJar)
    }

    // Install JNI libraries
    for _, jniLib := range jniLibs {
        install(soInstallPath, jniLib.path)
    }

    // Install data files (e.g., framework-res.apk)
    // Install font files
    // Install aconfig flag storage files
    // ...
}
```

运行时还安装 aconfig 标志存储文件，用于特性标志测试：

```go
if r.Name() == ravenwoodRuntimeName {
    // Binary proto file and the text proto.
    install(installPath.Join(ctx, "aconfig/metadata/aconfig/etc"),
        aadi.ParsedFlagsFile, aadi.TextProtoFlagsFile)
    // The "new" storage files.
    install(installPath.Join(ctx, "aconfig/metadata/aconfig/maps"),
        aadi.StoragePackageMap, aadi.StorageFlagMap)
    install(installPath.Join(ctx, "aconfig/metadata/aconfig/boot"),
        aadi.StorageFlagVal, aadi.StorageFlagInfo)
}
```

### 57.8.6 Ravenizer

Ravenwood 测试会经过一个“Ravenizer”字节码转换步骤：

```go
// Always enable Ravenizer for ravenwood tests.
r.Library.ravenizer.enabled = true
```

Ravenizer 重写字节码，将框架调用重定向到 Ravenwood 的主机兼容实现，类似于 Robolectric 的影子系统，但与平台构建集成得更紧密。

### 57.8.7 清单属性

Ravenwood 为每个测试模块生成一个属性文件：

```go
ctx.Build(pctx, android.BuildParams{
    Rule:        genManifestProperties,
    Description: "genManifestProperties",
    Output:      propertiesOutputPath,
    Args: map[string]string{
        "targetSdkVersionInt":  strconv.Itoa(targetSdkVersionInt),
        "targetSdkVersionRaw":  targetSdkVersion,
        "packageName":          packageName,
        "targetPackageName":    targetPackageName,
        "instrumentationClass": instClassName,
        "moduleName":           ctx.ModuleName(),
        "resourceApk":          resApkName,
        "targetResourceApk":    targetResApkName,
    },
})
```

### 57.8.8 Ravenwood 测试示例

```blueprint
android_ravenwood_test {
    name: "CtsUtilTestCasesRavenwood",
    srcs: ["src/**/*.java"],
    static_libs: [
        "androidx.test.rules",
        "ravenwood-junit",
    ],
    sdk_version: "test_current",
    target_sdk_version: "35",
    build_resources: true,
    package_name: "android.util.cts.ravenwood",
}
```

### 57.8.9 Ravenwood 在 TEST_MAPPING 中

Ravenwood 测试出现在 `ravenwood-presubmit` 组中：

```json
{
  "ravenwood-presubmit": [
    {
      "name": "CtsUtilTestCasesRavenwood",
      "host": true,
      "file_patterns": ["[Rr]avenwood"]
    }
  ]
}
```

### 57.8.10 Ravenwood 测试生命周期

Ravenwood 测试在 TradeFed 中的生命周期：

```mermaid
sequenceDiagram
    participant TF as TradeFederation
    participant IHT as IsolatedHostTest
    participant CL as Isolated ClassLoader
    participant Test as Test Class
    participant RW as Ravenwood Runtime

    TF->>IHT: run(testInfo, listener)
    IHT->>CL: create isolated classloader
    CL->>RW: load ravenwood-runtime JARs
    CL->>RW: load ravenwood-utils JARs
    CL->>RW: load JNI libraries
    CL->>Test: load test JAR
    IHT->>RW: initialize (load ravenwood.properties)
    RW->>RW: setup Android framework stubs
    RW->>RW: load aconfig flags
    loop For each test method
        IHT->>Test: invoke @Test method
        Test->>RW: Android API calls
        RW-->>Test: results (from host impl)
        Test-->>IHT: pass/fail
    end
    IHT->>RW: teardown
    IHT-->>TF: results
```

### 57.8.11 资源支持

Ravenwood 通过 `build_resources` 属性支持 Android 资源：

```go
if proptools.Bool(r.ravenwoodTestProperties.Build_resources) {
    r.aaptBuildActions(ctx)
    resourceApk = r.aapt.exportPackage
}
```

`aaptBuildActions` 方法将标准的 Android 应用资源处理流水线适配到 Ravenwood：

```go
func (r *ravenwoodTest) aaptBuildActions(ctx android.ModuleContext) {
    usePlatformAPI := proptools.Bool(r.Module.deviceProperties.Platform_apis)
    r.aapt.usesNonSdkApis = usePlatformAPI

    aconfigTextFilePaths := getAconfigFilePaths(ctx)
    r.aapt.buildActions(ctx, aaptBuildActionOptions{
        sdkContext:                     android.SdkContext(r),
        enforceDefaultTargetSdkVersion: true,
        forceNonFinalResourceIDs:       true,
        aconfigTextFiles:               aconfigTextFilePaths,
        usesLibrary:                    &r.usesLibrary,
    })
}
```

资源 APK 被安装到测试旁边：

```go
if resourceApk != nil {
    installResApk := ctx.InstallFile(resApkInstallPath,
        "ravenwood-res.apk", resourceApk)
    installDeps = append(installDeps, installResApk)
    resApkName = "ravenwood-res.apk"
}
```

### 57.8.12 主机图形桩（libhostgraphics）

Ravenwood（以及其他主机端框架测试）可以编译并链接到内部调用 `libhwui` 的类，但 `libhwui` 当初被设计为与真实的 `SurfaceFlinger`、真实的 `BufferQueue` 和真实的 `ANativeWindow` 通信。在运行于 Linux/Mac/Windows 工作站的主机 JVM 上，这些都不存在。`libhostgraphics` 是一个静态 C++ 垫片（shim），它通过提供其所依赖的图形栈部分的轻量级进程内替代品，让 `libhwui` 能够在主机上构建和链接。

来源：`frameworks/base/libs/hostgraphics/`（五个文件中约 435 行 C++ 代码，以及 `include/gui/` 和 `include/ui/` 中的 12 个头文件垫片）

该库作为 `libhwui` 的 `Android.bp` 中 `host:` 目标的静态依赖被引入：

```blueprint
// Source: frameworks/base/libs/hwui/Android.bp:171
host: {
    static_libs: [
        "libandroidfw",
        "libhostgraphics",
        "libutils",
    ],
},
```

这行 `static_libs` 使得“主机 hwui”成为可能。在设备上，`libhwui` 会引入 `libgui`、`libui`、`libnativewindow`、`libnativedisplay` 和 `libsurfaceflinger`；在主机上，这些 `shared_libs` 项不存在，而 `libhostgraphics` 提供了主机构建所需的符号。

#### 五个桩翻译单元

| 文件 | 行数 | 桩化的内容 |
|------|------|------------|
| `ANativeWindow.cpp` | 106 | `ANativeWindow_*` C-API。每个函数直接转发到底层窗口的虚函数表（`window->perform`、`window->query`、`window->dequeueBuffer`、`incStrong`/`decStrong`），而不是通过 `libnativewindow`。 |
| `HostBufferQueue.cpp` | 110 | 一个 `HostBufferQueue` 类，它在单个 `GraphicBuffer` 上同时实现了 `IGraphicBufferProducer` 和 `IGraphicBufferConsumer`。`BufferQueue::createBufferQueue` 返回同一个对象作为生产者和消费者。 |
| `ADisplay.cpp` | 163 | 通过 `apex/display.h` 的 `ADisplay_*` C-API 暴露一个硬编码的 1080x1920@60 显示配置。没有 HWC、没有 VSYNC 偏移、没有多显示器逻辑。 |
| `Fence.cpp` | 23 | 定义 `Fence::NO_FENCE` 单例，因为 `libui` 的 `Fence.cpp` 未被链接。 |
| `PublicFormat.cpp` | 33 | `PublicFormat`、HAL 格式和数据空间之间的无操作映射函数（总是返回输入值的强制类型转换）。 |

有趣的是 `HostBufferQueue`。在设备上，生产者（应用/hwui 端）和消费者（SurfaceFlinger 或 `BufferItemConsumer`）位于不同进程，通过 Binder 通信，并交换一个由信号量保护的槽索引缓冲区环。在主机上，没有生产者/消费者分离，也没有双缓冲——`createBufferQueue` 将同一个对象作为两个端点返回，每个“缓冲区”都是同一个 `GraphicBuffer`：

```cpp
// Source: frameworks/base/libs/hostgraphics/HostBufferQueue.cpp:101
void BufferQueue::createBufferQueue(sp<IGraphicBufferProducer>* outProducer,
                                    sp<IGraphicBufferConsumer>* outConsumer,
                                    bool consumerIsSurfaceFlinger) {
    sp<HostBufferQueue> obj(new HostBufferQueue());
    *outProducer = obj;
    *outConsumer = obj;
}
```

这种合并是有意为之：主机测试只需要验证 hwui 针对*某个*缓冲区*发出了正确的绘制调用*，而不需要验证该缓冲区是否通过 SurfaceFlinger 的往返。跳过生产者/消费者协议还可以避免引入 Binder、`libgui` 和 `libnativedisplay` 的 HWC 垫片，这些垫片都需要自己的主机桩。

#### 头文件垫片

`include/gui/` 和 `include/ui/` 下的 12 个头文件是技巧的另一半。它们*不是*设备上的头文件——它们是具有匹配签名的独立声明（`Surface.h`、`BufferQueue.h`、`BufferItem.h`、`IGraphicBufferProducer.h`、`IGraphicBufferConsumer.h`、`ConsumerBase.h`、`BufferItemConsumer.h`、`Fence.h`、`GraphicBuffer.h`）。`libhostgraphics_headers` `cc_library_headers` 导出它们，而 `libhwui` 的主机目标会使用它们*替代*真实的 `libgui_headers` / `libui_headers`。因此，像 `Surface surf(producer);` 这样的 hwui 代码可以原封不动地编译，但在链接时解析到桩化的 `Surface` 类。

#### 设备 vs 主机 hwui 组合

```mermaid
flowchart LR
    subgraph Device["Device build (libhwui)"]
        DeviceHwui["libhwui"]
        DeviceHwui --> Libgui["libgui<br/>(real BufferQueue,<br/>Binder, ashmem)"]
        DeviceHwui --> Libui["libui<br/>(GraphicBuffer, Fence)"]
        DeviceHwui --> Libnw["libnativewindow<br/>(ANativeWindow C-API)"]
        DeviceHwui --> Libnd["libnativedisplay<br/>(ADisplay, HWC)"]
        Libgui -.Binder.-> SF["surfaceflinger<br/>(separate process)"]
    end
    subgraph Host["Host build (libhwui on host JVM)"]
        HostHwui["libhwui<br/>(same sources, recompiled)"]
        HostHwui --> Stub["libhostgraphics<br/>(static, in-process)"]
        Stub --> Single["one GraphicBuffer<br/>used by both ends"]
        Stub --> Display["hardcoded<br/>1080x1920@60 display"]
    end
```

最下面一行是完整的主机图形栈——没有 IPC、没有独立进程、没有信号量同步，只有一个在测试生命周期内存在的缓冲区。

#### Windows 支持

`libhostgraphics` 是少数明确在 Windows 构建中启用的框架主机库之一：

```blueprint
target: {
    windows: {
        enabled: true,
    },
},
```

这对于需要在开发者 Windows 工作站上链接 `libhwui` 的 SDK 工具（`layoutlib` 风格的渲染器、主机 APK 构建辅助程序）至关重要。

#### 无法用 libhostgraphics 测试的内容

由于缓冲区是单槽的，显示器是固定的模拟对象，hwui 的主机构建无法测试：

- 真实的帧节奏或 VSYNC 驱动的失效
- 生产者/消费者反压（主机队列从不阻塞）
- HDR / 宽色域路径选择（`PublicFormat` 总是返回原始类型转换结果）
- HWC 合成或显示旋转
- 基于信号量的 GPU/CPU 同步（存在的唯一信号量是 `NO_FENCE`）

对于这些，仍然需要设备或模拟器。`libhostgraphics` 的任务仅仅是让链接器满意，并让 hwui 算法核心（绘制、画布、字体、层级遍历）的*单元*测试能够在开发者笔记本电脑上毫秒级运行。

### 57.8.13 进程内系统服务

早期的 Ravenwood 只能托管叶子工具类。到 Android 17，它建立了一个轻量级的进程内**系统服务（system server）**，使得通过 `Context.getSystemService()` 或 `ServiceManager` 查找框架服务的代码可以在主机上运行。`RavenwoodSystemServer`（`frameworks/base/ravenwood/junit-impl-src/android/platform/test/ravenwood/RavenwoodSystemServer.java`）在测试运行器启动时向 `ServiceManager` 和 `LocalServices` 注册假的或代理的实现，涵盖的服务包括：

- `PLATFORM_COMPAT_SERVICE` / `PLATFORM_COMPAT_NATIVE_SERVICE`（应用兼容性变更门控）
- `INPUT_SERVICE`、`INPUT_METHOD_SERVICE`、`AUTOFILL_SERVICE`
- `USER_SERVICE`、`ACTIVITY_SERVICE`、`ACTIVITY_TASK_SERVICE`
- `WINDOW_SERVICE`、`DISPLAY_SERVICE`
- 内容服务（`ContentResolver.CONTENT_SERVICE_NAME`）和梦境服务（dream service）

这些并非真实的服务——大多数是代理，要么委托给一个假实现，要么对不支持的调用抛出“未实现”。只有 `PLATFORM_COMPAT_*` 和 `INPUT_SERVICE` 无条件注册；其余在 `maybeRegisterExperimentalServices()` 中注册，受 `isExperimentalApiEnabled()` 门控。一个配套的 `RavenwoodAppDriver`（`frameworks/base/ravenwood/junit-impl-src/android/app/RavenwoodAppDriver.java`）带来了足够的 `ActivityThread`/`Application` 状态，使得测试可以在主机上获得真实的 `Context`、设置提供者和兼容性配置。实际效果是 Ravenwood 能够覆盖的代码类别从数据结构扩展到与系统服务交互的框架逻辑——仍然无需设备，但不再局限于无依赖的叶子类。

### 57.8.14 何时使用 Ravenwood

Ravenwood 适合以下场景：

- 测试 `android.os.*` 工具类（Bundle、Parcel、Handler 等）
- 测试 `android.util.*` 数据结构（SparseArray、LruCache 等）
- 测试 `android.content.*` 基础类
- 测试通过进程内系统服务（57.8.13）访问系统服务的框架逻辑，例如应用兼容性变更门控或用户服务查找
- 测试使用 Android 特性标志（aconfig）的代码

Ravenwood 不适合以下场景：

- 需要真实 UI 渲染或 GPU 合成的测试
- 需要真实硬件（摄像头、传感器）的测试
- 依赖于某个服务的测试，而该服务的 Ravenwood 代理未实现（进程内系统服务仅伪造一组精选服务，而非整个平台）
- 需要完整、真实 Activity 生命周期和窗口管理的测试

---
## 57.9 Robolectric

### 57.9.1 概述

Robolectric 是一个成熟的开源框架，用于在主机 JVM 上运行 Android 单元测试，而无需模拟器（emulator）。它提供 Android 框架类的「影子（shadow）」实现，在字节码层面拦截调用。

源文件位置：
```
external/robolectric/           -- Upstream Robolectric source
build/soong/java/robolectric.go -- Build system integration (444 lines)
```

### 57.9.2 模块类型：android_robolectric_test

注册在 `build/soong/java/robolectric.go` 中：

```go
func RegisterRobolectricBuildComponents(ctx android.RegistrationContext) {
    ctx.RegisterModuleType("android_robolectric_test", RobolectricTestFactory)
    ctx.RegisterModuleType("android_robolectric_runtimes", robolectricRuntimesFactory)
}
```

工厂函数：

```go
func RobolectricTestFactory() android.Module {
    module := &robolectricTest{}
    module.addHostProperties()
    module.AddProperties(
        &module.Module.deviceProperties,
        &module.robolectricProperties,
        &module.testProperties)
    module.Module.dexpreopter.isTest = true
    module.Module.linter.properties.Lint.Test_module_type = proptools.BoolPtr(true)
    module.Module.sourceProperties.Test_only = proptools.BoolPtr(true)
    module.Module.sourceProperties.Top_level_test_target = true
    module.testProperties.Test_suites = []string{"robolectric-tests"}
    InitJavaModule(module, android.DeviceSupported)
    return module
}
```

### 57.9.3 属性

```go
type robolectricProperties struct {
    // The name of the android_app module that the tests will run against.
    Instrumentation_for *string

    // Additional libraries for which coverage data should be generated
    Coverage_libs []string

    Test_options struct {
        // Timeout in seconds when running the tests.
        Timeout *int64
        // Number of shards to use when running the tests.
        Shards *int64
    }

    // Use /external/robolectric rather than /external/robolectric-shadows
    Upstream *bool

    // Use strict mode to limit access of Robolectric API directly.
    Strict_mode *bool

    Jni_libs proptools.Configurable[[]string]
}
```

### 57.9.4 默认依赖

Robolectric 测试会自动获得以下库：

```go
var robolectricDefaultLibs = []string{
    "mockito-robolectric-prebuilt",
    "truth",
    "junitxml",
}

const robolectricCurrentLib = "Robolectric_all-target"
const clearcutJunitLib = "ClearcutJunitListenerAar"
```

### 57.9.5 严格模式

Robolectric 的严格模式（`strict_mode: true`，默认启用）限制对 Robolectric API 的直接访问，鼓励测试使用标准 Android API：

```go
func (r *robolectricTest) DepsMutator(ctx android.BottomUpMutatorContext) {
    // ...
    if proptools.BoolDefault(r.robolectricProperties.Strict_mode, true) {
        ctx.AddVariationDependencies(nil, roboRuntimeOnlyDepTag, robolectricCurrentLib)
    } else {
        ctx.AddVariationDependencies(nil, staticLibTag, robolectricCurrentLib)
    }
    // ...
}
```

在严格模式下，Robolectric 库仅作为运行时依赖（runtime-only dependency）添加（而非编译时依赖），从而阻止测试代码直接调用 Robolectric 的影子 API。

### 57.9.6 测试配置生成

Robolectric 测试使用一个特殊的配置模板：

```go
r.testConfig = tradefed.AutoGenTestConfig(ctx, tradefed.AutoGenTestConfigOptions{
    // ...
    DeviceTemplate: "${RobolectricTestConfigTemplate}",
    HostTemplate:   "${RobolectricTestConfigTemplate}",
})
```

额外的 JVM 标志会被注入：

```go
var extraTestRunnerOptions []tradefed.Option
extraTestRunnerOptions = append(extraTestRunnerOptions,
    tradefed.Option{Name: "java-flags", Value: "-Drobolectric=true"})
if proptools.BoolDefault(r.robolectricProperties.Strict_mode, true) {
    extraTestRunnerOptions = append(extraTestRunnerOptions,
        tradefed.Option{Name: "java-flags", Value: "-Drobolectric.strict.mode=true"})
}
```

### 57.9.7 运行时库

`android_robolectric_runtimes` 模块为 Robolectric 提供每个 SDK 级别的预构建 Android 框架 JAR，用于模拟不同的 API 版本：

```go
func (r *robolectricRuntimes) GenerateAndroidBuildActions(ctx android.ModuleContext) {
    files := android.PathsForModuleSrc(ctx, r.props.Jars)
    androidAllDir := android.PathForModuleInstall(ctx, "android-all")
    for _, from := range files {
        installedRuntime := ctx.InstallFile(androidAllDir, from.Base(), from)
        r.runtimes = append(r.runtimes, installedRuntime)
    }
    // Build from source for the "TREE" (current) version
    if !ctx.Config().AlwaysUsePrebuiltSdks() && r.props.Lib != nil {
        runtimeName := "android-all-current-robolectric-r0.jar"
        installedRuntime := ctx.InstallFile(androidAllDir, runtimeName,
            runtimeFromSourceJar)
        r.runtimes = append(r.runtimes, installedRuntime)
    }
}
```

### 57.9.8 影子系统

Robolectric 的影子类位于 `external/robolectric/shadows/` 目录下：

```
external/robolectric/shadows/
  framework/      -- Shadows for android.* framework classes
  httpclient/     -- Apache HttpClient shadows
  multidex/       -- Multidex shadows
  playservices/   -- Google Play Services shadows
  versioning/     -- SDK version handling
```

影子类通过字节码插桩（bytecode instrumentation）拦截方法调用。例如，`android.content.Context` 的影子类提供了 `getSharedPreferences()`、`getContentResolver()` 等方法的宿主兼容实现。

### 57.9.9 Robolectric 测试示例

```blueprint
android_robolectric_test {
    name: "SettingsRoboTests",
    srcs: ["tests/robotests/src/**/*.java"],
    instrumentation_for: "Settings",
    static_libs: [
        "Settings-testutils",
        "testng",
    ],
    java_resource_dirs: ["tests/robotests/config"],
}
```

```java
@RunWith(RobolectricTestRunner.class)
@Config(shadows = {ShadowUserManager.class})
public class SettingsActivityTest {
    @Test
    public void onCreate_shouldNotCrash() {
        ActivityController<SettingsActivity> controller =
            Robolectric.buildActivity(SettingsActivity.class);
        controller.create();
        assertThat(controller.get().isFinishing()).isFalse();
    }
}
```

### 57.9.10 Robolectric 与 Ravenwood 对比

| 方面 | Robolectric | Ravenwood |
|------|-------------|-----------|
| 来源 | 开源（GitHub） | Google 内部，AOSP |
| 机制 | 影子类（字节码重写） | 实际框架代码 + Ravenizer |
| 保真度 | 近似（影子可能漂移） | 更高（使用真实框架类） |
| 框架覆盖 | 广泛但浅层 | 较窄但深入 |
| 构建模块 | `android_robolectric_test` | `android_ravenwood_test` |
| 测试套件 | `robolectric-tests` | `ravenwood-tests` |
| JDK 要求 | JDK 11+ | JDK 21+ |

### 57.9.11 Robolectric 测试配置属性

`generateSameDirRoboTestConfigJar` 函数会创建一个配置 JAR，告诉 Robolectric 应用的清单文件和资源文件的位置：

```go
func generateSameDirRoboTestConfigJar(ctx android.ModuleContext,
    outputFile android.ModuleOutPath) {

    rule := android.NewRuleBuilder(pctx, ctx)
    outputDir := outputFile.InSameDir(ctx)
    configFile := outputDir.Join(ctx,
        "com/android/tools/test_config.properties")

    rule.Command().Text("(").
        Textf(`echo "android_merged_manifest=%s-AndroidManifest.xml" &&`,
            ctx.ModuleName()).
        Textf(`echo "android_resource_apk=%s.apk"`, ctx.ModuleName()).
        Text(") >>").Output(configFile)
    rule.Command().
        BuiltTool("soong_zip").
        FlagWithArg("-C ", outputDir.String()).
        FlagWithInput("-f ", configFile).
        FlagWithOutput("-o ", outputFile)

    rule.Build("generate_test_config_samedir",
        "generate test_config.properties")
}
```

该配置 JAR 会与测试 JAR 和插桩后的应用 JAR 合并，以便 Robolectric 在运行时能够找到资源。

### 57.9.12 覆盖率集成

Robolectric 测试可以为额外的库收集 JaCoCo 覆盖率：

```go
type robolectricProperties struct {
    // Additional libraries for which coverage data should be generated
    Coverage_libs []string
    // ...
}
```

覆盖率库会作为依赖添加：

```go
ctx.AddVariationDependencies(nil, roboCoverageLibsTag,
    r.robolectricProperties.Coverage_libs...)
```

### 57.9.13 Robolectric 架构图

```mermaid
flowchart TB
    subgraph HostJVM["Host JVM"]
        TestCode["Test Code<br>(@RunWith RobolectricTestRunner)"]
        Shadows["Shadow Classes<br>(intercept Android calls)"]
        AppCode["App Code Under Test"]
        AndroidAll["android-all-XX.jar<br>(SDK stubs)"]
        Manifest["AndroidManifest.xml"]
        Resources["Resources APK"]
    end

    TestCode --> |"calls"| AppCode
    AppCode --> |"calls android.*"| Shadows
    Shadows --> |"simulates"| AndroidAll
    TestCode --> |"reads"| Manifest
    TestCode --> |"loads"| Resources

    subgraph Output["Output"]
        JUnit["JUnit XML Results"]
        Coverage["JaCoCo Coverage"]
    end

    TestCode --> JUnit
    TestCode --> Coverage
```

---
## 57.10  原生测试（GoogleTest）

### 57.10.1  AOSP 中的 GoogleTest

AOSP 将 Google Test（gtest）和 Google Mock（gmock）作为标准的原生 C/C++ 测试框架引入。

来源：`external/googletest/`

```
external/googletest/
  googletest/       -- Google Test framework
    include/        -- Public headers (gtest/gtest.h)
    src/            -- Implementation
  googlemock/       -- Google Mock framework
    include/        -- Public headers (gmock/gmock.h)
    src/            -- Implementation
  Android.bp        -- Build rules
```

### 57.10.2  cc_test 如何使用 GoogleTest

当 `cc_test` 模块设置了 `gtest: true`（默认值）时，构建系统会自动：

1. 将 `libgtest_main` 和 `libgtest` 作为静态库链接进来
2. 添加编译器标志：`-DGTEST_HAS_STD_STRING`、特定平台的操作系统定义
3. 在自动生成的 XML 配置中使用 TradeFed 的 `GTest` 运行器

来自 `build/soong/cc/test.go`：

```go
func (test *testDecorator) gtest() bool {
    return BoolDefault(test.LinkerProperties.Gtest, true)
}
```

### 57.10.3  编写一个 GoogleTest

```cpp
// my_module_test.cpp
#include <gtest/gtest.h>
#include "my_module.h"

class MyModuleTest : public ::testing::Test {
protected:
    void SetUp() override {
        module_ = CreateModule();
    }
    void TearDown() override {
        DestroyModule(module_);
    }
    Module* module_;
};

TEST_F(MyModuleTest, InitializeSucceeds) {
    EXPECT_EQ(module_->Initialize(), 0);
}

TEST_F(MyModuleTest, ProcessValidInput) {
    int result = module_->Process("valid_input");
    ASSERT_GE(result, 0);
    EXPECT_EQ(result, 42);
}

TEST(MyModuleStandaloneTest, NullInput) {
    EXPECT_DEATH(Process(nullptr), "");
}
```

### 57.10.4  构建规则

```blueprint
cc_test {
    name: "my_module_test",
    srcs: ["my_module_test.cpp"],
    shared_libs: ["libmy_module"],
    test_suites: ["device-tests"],
    // gtest: true,  // implicit default
}
```

### 57.10.5  GoogleMock

Google Mock（gmock）随 gtest 一同提供，用于创建模拟对象：

```cpp
#include <gmock/gmock.h>
#include <gtest/gtest.h>

class MockDatabase : public IDatabase {
public:
    MOCK_METHOD(bool, Connect, (const std::string& host), (override));
    MOCK_METHOD(Result, Query, (const std::string& sql), (override));
};

TEST(ServiceTest, HandlesConnectionFailure) {
    MockDatabase db;
    EXPECT_CALL(db, Connect(testing::_))
        .WillOnce(testing::Return(false));

    Service service(&db);
    EXPECT_EQ(service.Start(), Status::CONNECTION_FAILED);
}
```

### 57.10.6  测试安装与执行

原生测试安装在设备上的 `/data/local/tmp/nativetest/`（32 位）或 `/data/local/tmp/nativetest64/`（64 位）目录下：

```go
func NewTestInstaller() *baseInstaller {
    return NewBaseInstaller("nativetest", "nativetest64", InstallInData)
}
```

对于厂商测试：

```go
func getTestInstallBase(useVendor bool) string {
    testInstallBase := "/data/local/tmp"
    if useVendor {
        testInstallBase = "/data/local/tests/vendor"
    }
    return testInstallBase
}
```

### 57.10.7  cc_test 中的 GTest 属性

`TestOptions` 结构体提供了 TradeFed 级别的配置：

```go
type TestOptions struct {
    android.CommonTestOptions
    Run_test_as *string
    Test_suite_tag []string
    Extra_test_configs []string `android:"path,arch_variant"`
    Min_shipping_api_level *int64
    Vsr_min_shipping_api_level *int64
    Min_vndk_version *int64
    Test_runner_options []tradefed.Option
}
```

这些配置会转换为 TradeFed 模块控制器，用于 API 级别门控：

```go
if properties.Test_options.Min_shipping_api_level != nil {
    var options []tradefed.Option
    options = append(options, tradefed.Option{
        Name: "min-api-level",
        Value: strconv.FormatInt(
            int64(*properties.Test_options.Min_shipping_api_level), 10)})
    configs = append(configs, tradefed.Object{
        "module_controller",
        "com.android.tradefed.testtype.suite.module.ShippingApiLevelModuleController",
        options})
}
```

### 57.10.8  隔离的 GTest 运行器

隔离的 gtest 运行器将每个测试在独立进程中执行，以获得更好的隔离性：

```go
func (test *testDecorator) isolated(ctx android.BaseModuleContext) bool {
    return BoolDefault(test.LinkerProperties.Isolated, false) && !ctx.Windows()
}
```

启用隔离时：
```go
if test.isolated(ctx) {
    deps.StaticLibs = append(deps.StaticLibs, "libgtest_isolated_main")
    deps.SharedLibs = append(deps.SharedLibs, "liblog")
}
```

并且 TradeFed 配置将其标记为不可分片：

```go
if isolated {
    configs = append(configs,
        tradefed.Option{Name: "not-shardable", Value: "true"})
}
```

### 57.10.9  GoogleTest 参数化测试

GoogleTest 支持参数化测试，常用于测试多种输入组合：

```cpp
class ParseIntTest : public ::testing::TestWithParam<
    std::pair<std::string, int>> {};

TEST_P(ParseIntTest, ParsesCorrectly) {
    auto [input, expected] = GetParam();
    EXPECT_EQ(ParseInt(input), expected);
}

INSTANTIATE_TEST_SUITE_P(
    IntegerParsing, ParseIntTest,
    ::testing::Values(
        std::make_pair("0", 0),
        std::make_pair("42", 42),
        std::make_pair("-1", -1),
        std::make_pair("2147483647", INT_MAX)
    ));
```

### 57.10.10  死亡测试

GoogleTest 的死亡测试宏用于验证代码在遇到无效输入时能正确终止：

```cpp
TEST(SecurityTest, NullPointerCausesAbort) {
    ASSERT_DEATH(ProcessUntrustedInput(nullptr, 0),
                 ".*CHECK.*input != nullptr.*");
}

TEST(SecurityTest, BufferOverflowDetected) {
    char buf[10];
    EXPECT_DEATH(memcpy(buf, large_input, 1000), "");
}
```

这些对于 Android 安全关键的原生代码尤其重要。

### 57.10.11  测试数据与测试夹具

`cc_test` 中的 `data` 属性用于在测试旁安装额外文件：

```blueprint
cc_test {
    name: "media_codec_test",
    srcs: ["media_codec_test.cpp"],
    data: [
        "testdata/video.mp4",
        "testdata/audio.aac",
    ],
    test_suites: ["device-tests"],
}
```

数据文件会被安装到与测试二进制文件相同的目录中，可以通过相对路径访问：

```cpp
TEST_F(MediaCodecTest, DecodeVideo) {
    std::string path = GetTestDataPath() + "/video.mp4";
    auto codec = CreateCodec(path);
    ASSERT_NE(codec, nullptr);
    EXPECT_EQ(codec->Decode(), OK);
}
```

### 57.10.12  在设备上执行原生测试

当 TradeFed 在设备上运行原生测试时，流程如下：

```mermaid
sequenceDiagram
    participant TF as TradeFederation
    participant ADB as adb
    participant Device
    participant GTest as GTest Binary

    TF->>ADB: push test binary to /data/local/tmp/nativetest64/
    TF->>ADB: push data files
    TF->>ADB: chmod +x test binary
    TF->>ADB: shell /data/local/tmp/nativetest64/test_name/test_name
    Device->>GTest: execute
    GTest->>GTest: discover test cases
    loop For each test
        GTest->>GTest: SetUp()
        GTest->>GTest: TEST_F body
        GTest->>GTest: TearDown()
    end
    GTest-->>TF: XML output
    TF->>TF: parse results
    TF->>ADB: cleanup
```

---
## 57.11  界面测试

### 57.11.1  概述

Android 提供了多个用于测试用户界面的框架，每个框架针对不同的抽象层次和用例。

### 57.11.2  Espresso

Espresso 是 Google 推荐的「应用内（within-app）」界面测试框架。它提供了流畅的 API，用于查找视图、执行操作以及断言状态。

```java
import static androidx.test.espresso.Espresso.onView;
import static androidx.test.espresso.action.ViewActions.click;
import static androidx.test.espresso.action.ViewActions.typeText;
import static androidx.test.espresso.assertion.ViewAssertions.matches;
import static androidx.test.espresso.matcher.ViewMatchers.withId;
import static androidx.test.espresso.matcher.ViewMatchers.withText;

@RunWith(AndroidJUnit4.class)
public class LoginActivityTest {

    @Rule
    public ActivityScenarioRule<LoginActivity> activityRule =
        new ActivityScenarioRule<>(LoginActivity.class);

    @Test
    public void loginWithValidCredentials() {
        onView(withId(R.id.username))
            .perform(typeText("user@example.com"));
        onView(withId(R.id.password))
            .perform(typeText("password123"));
        onView(withId(R.id.login_button))
            .perform(click());
        onView(withId(R.id.welcome_text))
            .check(matches(withText("Welcome!")));
    }
}
```

主要特点：

- 自动与 UI 线程同步
- 在执行操作前等待空闲状态
- 与被测应用运行在同一进程中
- 属于 AndroidX Test 库的一部分

### 57.11.3  UIAutomator

UIAutomator 支持「跨应用（cross-app）」界面测试。与 Espresso 不同，它可以与任何可见的界面元素交互，包括系统界面、通知以及其他应用。

```java
import androidx.test.uiautomator.UiDevice;
import androidx.test.uiautomator.UiObject2;
import androidx.test.uiautomator.By;
import androidx.test.uiautomator.Until;

@RunWith(AndroidJUnit4.class)
public class SystemUITest {
    private UiDevice device;

    @Before
    public void setUp() {
        device = UiDevice.getInstance(
            InstrumentationRegistry.getInstrumentation());
    }

    @Test
    public void openNotificationShade() {
        device.openNotification();
        device.wait(Until.hasObject(By.pkg("com.android.systemui")), 5000);
        UiObject2 clearAll = device.findObject(
            By.text("Clear all"));
        assertThat(clearAll).isNotNull();
    }
}
```

AOSP 在以下位置提供 UIAutomator 辅助工具：
```
platform_testing/libraries/uiautomator-helpers/
```

### 57.11.4  TAPL（测试自动化平台库）

TAPL 为测试系统界面组件（如 Launcher、SystemUI 和 Settings）提供了高级抽象。它位于：

```
platform_testing/libraries/systemui-tapl/  -- SystemUI TAPL
platform_testing/libraries/tapl-common/    -- Common TAPL utilities
```

TAPL 为系统组件创建页面对象：

```java
// Using Launcher TAPL
LauncherInstrumentation launcher = new LauncherInstrumentation();
Workspace workspace = launcher.getWorkspace();
AllApps allApps = workspace.switchToAllApps();
AppIcon calculator = allApps.getAppIcon("Calculator");
calculator.launch();
```

与原始 UIAutomator 相比，TAPL 的优势在于它封装了系统组件的界面结构，使得当界面发生变化时，测试更具可维护性。

### 57.11.5  Flicker 测试

Flicker 框架用于检测窗口切换过程中的视觉回归。它在切换过程中捕获窗口管理器和 SurfaceFlinger 的跟踪数据，并验证不变性。

源码位置：`platform_testing/libraries/flicker/`

```
platform_testing/libraries/flicker/
  Android.bp
  src/              -- Flicker framework source
  test/             -- Framework self-tests
  utils/            -- Trace processing utilities
  appHelpers/       -- App helper classes
  collector/        -- Data collection
```

Flicker 测试验证的属性包括：

- 切换过程中无闪烁（可见性快速变化）
- 图层顺序正确
- 无意外空白帧
- 窗口动画正常

```java
@RunWith(FlickerTestRunner.class)
public class OpenAppFromLauncherTest {
    @FlickerBuilderProvider
    public static FlickerBuilder buildFlicker(
            FlickerTestParameter testSpec) {
        return new FlickerBuilder(testSpec)
            .withTransition(() -> {
                testSpec.getDevice().launchApp("com.example.app");
            })
            .withAssertion(new WindowManagerTrace.Assertion(
                "appWindowIsVisible") {
                @Override
                public void invoke(WindowManagerTrace trace) {
                    trace.visibleWindowsShownMoreThanOneConsecutiveEntry(
                        "com.example.app");
                }
            });
    }
}
```

### 57.11.6  截图测试

截图测试用于捕获渲染后的界面，并与基准图像（golden images）进行比较，以检测视觉回归。

源码位置：`platform_testing/libraries/screenshot/`

```
platform_testing/libraries/screenshot/
  Android.bp
  src/                  -- Screenshot capture and comparison
  deviceless/           -- Host-side screenshot tests
  proto/                -- Protobuf definitions
  scripts/              -- Helper scripts
  update_goldens.py     -- Golden image update tool
  utils/                -- Utility functions
```

工作流程：

1. 测试渲染一个界面组件
2. 截图框架捕获渲染后的位图
3. 将位图与基准图像进行比较
4. 报告像素级差异

```java
@Test
public void testButtonAppearance() {
    View button = createTestButton();
    ScreenshotTestRule.assertScreenshot(
        "button_default_state",
        button,
        /* maxPixelDifference= */ 0.01f
    );
}
```

当有意的视觉变化发生时，可通过 `update_goldens.py` 更新基准图像。

### 57.11.7  界面测试框架对比

```mermaid
graph LR
    subgraph Scope["Test Scope"]
        InApp["Within App<br>Same process"]
        CrossApp["Cross App<br>System-level"]
        Transition["Transitions<br>Window changes"]
        Visual["Visual<br>Pixel comparison"]
    end

    subgraph Framework["Frameworks"]
        Espresso["Espresso"]
        UIA["UIAutomator"]
        TAPL_F["TAPL"]
        Flicker_F["Flicker"]
        SS["Screenshot Testing"]
    end

    InApp --- Espresso
    CrossApp --- UIA
    CrossApp --- TAPL_F
    Transition --- Flicker_F
    Visual --- SS
```

| 框架 | 范围 | 速度 | 可靠性 | 用例 |
|-----------|-------|-------|-------------|----------|
| Espresso | 应用内 | 快 | 高 | 单元级 UI 测试 |
| UIAutomator | 跨应用 | 中 | 中 | 系统集成 |
| TAPL | 系统 UI | 中 | 高 | Launcher、SystemUI |
| Flicker | 切换 | 慢 | 中 | 动画质量 |
| 截图 | 视觉 | 中 | 高 | 设计回归 |

### 57.11.8  Espresso 空闲资源

Espresso 的关键优势在于与 UI 线程同步。对于异步操作，Espresso 使用空闲资源：

```java
public class NetworkIdlingResource implements IdlingResource {
    private ResourceCallback callback;
    private boolean isIdle = true;

    @Override
    public String getName() { return "NetworkIdling"; }

    @Override
    public boolean isIdleNow() { return isIdle; }

    @Override
    public void registerIdleTransitionCallback(ResourceCallback callback) {
        this.callback = callback;
    }

    public void setIdle(boolean idle) {
        isIdle = idle;
        if (idle && callback != null) {
            callback.onTransitionToIdle();
        }
    }
}

// In test:
@Before
public void setUp() {
    IdlingRegistry.getInstance().register(networkIdlingResource);
}

@After
public void tearDown() {
    IdlingRegistry.getInstance().unregister(networkIdlingResource);
}
```

### 57.11.9  Flicker 测试断言

Flicker 测试对 WindowManager 和 SurfaceFlinger 的跟踪数据定义断言：

```java
// Common Flicker assertions:
// 1. No flickering (visibility does not change rapidly)
flicker.assertWm { wmTrace ->
    wmTrace.visibleWindowsShownMoreThanOneConsecutiveEntry(componentName)
}

// 2. App window becomes visible
flicker.assertWmEnd { wmState ->
    wmState.containsAppWindow(componentName)
}

// 3. No blank layers
flicker.assertLayers { layerTrace ->
    layerTrace.visibleLayersShownMoreThanOneConsecutiveEntry()
}

// 4. Correct layer ordering
flicker.assertLayersEnd { layerState ->
    layerState.isAbove(appLayer, wallpaperLayer)
}
```

### 57.11.10  根据形态因子和环境门控 UI 测试

随着 Android 扩展了桌面窗口化、大屏幕和汽车领域，UI 测试越来越多地需要在某些形态因子上运行，而在其他因子上跳过，并在无设备（Ravenwood/Robolectric）运行时干净地跳过（而不是失败）。`LimitDevicesRule`（`platform_testing/libraries/health/rules/src/android/platform/test/rule/LimitDevicesRule.kt`）是一个 JUnit `TestRule`，它通过注解与 `Build.PRODUCT` 匹配来强制执行这些约束。

| 注解 | 效果 |
|-----------|--------|
| `@AllowedDevices(...)` | 仅在列出的 `DeviceProduct` 值上运行 |
| `@DeniedDevices(...)` | 在列出的设备上跳过 |
| `@ScreenshotTestDevices(...)` | 限制为默认截图设备（`CF_PHONE`、`CF_TABLET`）或覆盖列表 |
| `@FlakyDevices(...)` | 仅当设置了 `running-flaky-tests` 插桩参数时，在列出的设备上运行 |
| `@SkipOnDesktop` | 在桌面环境中跳过（`Build.PRODUCT` 属于桌面产品集合） |
| `@SkipOnDeviceless` | 在无设备运行时跳过（Ravenwood/Robolectric） |
| `@IgnoreLimit(true)` | 完全绕过该规则（适用于在任意设备上进行本地运行） |

目标设备由 `DeviceProduct` 枚举命名（Cuttlefish 产品如 `CF_PHONE`、`CF_TABLET`、`CF_FOLDABLE`、`CF_DESKTOP`、`CF_AUTO`，以及真实产品），并且一个自由的 `isDesktop()` 辅助方法可将相同的桌面检测暴露给测试体。测试通过如下方式自限：

```kotlin
class MyLargeScreenTest {
    @get:Rule val limitDevices = LimitDevicesRule.readParamsFromInstrumentation()

    @Test
    @AllowedDevices(CF_TABLET, CF_FOLDABLE)
    @SkipOnDesktop
    fun splitScreenLayout_isCorrect() { /* ... */ }
}
```

当当前设备与注解不匹配时，该规则抛出 `AssumptionViolatedException`，因此测试被报告为已跳过而非失败。这样一来，同一个模块无需为每种配置创建测试分支，即可参与手机、平板、折叠屏、桌面和无设备运行。配套的 `@SkipOnDesktop`/`@SkipOnDeviceless` 注解是平台侧的机制，支持 17 个桌面窗口化和 Ravenwood 测试扫描：一个尚未能在桌面窗口或无设备上通过的测试会被加上注解，而不是全局禁用，从而保持其手机覆盖率不变。

---
## 57.12 模拟框架（Mocking Frameworks）

### 57.12.1 Mockito

Mockito 是 AOSP 中用于 Java 测试的主要模拟框架。

源码：`external/mockito/`

```
external/mockito/
  Android.bp
  src/                -- Mockito source
  subprojects/        -- Sub-modules
```

Mockito 提供了熟悉的 `mock()`、`when()`、`verify()` API：

```java
import static org.mockito.Mockito.*;

@RunWith(MockitoJUnitRunner.class)
public class PackageManagerTest {
    @Mock
    private PackageManager mockPm;

    @Test
    public void getInstalledPackages_returnsExpected() {
        List<PackageInfo> packages = List.of(new PackageInfo());
        when(mockPm.getInstalledPackages(anyInt())).thenReturn(packages);

        assertEquals(1, mockPm.getInstalledPackages(0).size());
        verify(mockPm).getInstalledPackages(0);
    }
}
```

Android 构建中常见的 Mockito 依赖项：

- `mockito-target-minus-junit4` —— 用于设备测试
- `mockito-robolectric-prebuilt` —— 用于 Robolectric 测试
- `mockito-target-extended-minus-junit4` —— 扩展模拟（支持内联）

### 57.12.2 Mockito-Kotlin

对于 Kotlin 测试代码，Mockito-Kotlin 提供了符合习惯的扩展：

```kotlin
import org.mockito.kotlin.*

@Test
fun `test service binding`() {
    val mockContext: Context = mock()
    val mockConnection: ServiceConnection = mock()

    whenever(mockContext.bindService(any(), any(), anyInt()))
        .thenReturn(true)

    val result = ServiceBinder(mockContext).bind(mockConnection)
    assertTrue(result)
    verify(mockContext).bindService(any(), eq(mockConnection), eq(BIND_AUTO_CREATE))
}
```

### 57.12.3 Dexmaker

Dexmaker 能够在 Android 的 ART 运行时上生成运行时模拟对象，而标准的 Java 字节码操作库无法在此环境中工作。

源码：`external/dexmaker/`

```
external/dexmaker/
  dexmaker/                              -- Core DEX generation
  dexmaker-mockito/                      -- Mockito adapter
  dexmaker-mockito-inline/               -- Inline mocking (final classes)
  dexmaker-mockito-inline-extended/      -- Extended inline mocking
  dexmaker-mockito-inline-tests/         -- Tests
  dexmaker-mockito-inline-extended-tests/ -- Extended tests
  dexmaker-mockito-inline-dispatcher/    -- Dispatch mechanism
```

Dexmaker 解决了 Android 的一个根本性难题：Dalvik/ART 运行时无法使用 cglib 或 ByteBuddy（标准的 JVM 模拟生成库），因为它们生成的是 JVM 字节码而非 DEX 字节码。Dexmaker 在运行时为模拟类生成 DEX 文件。

内联变体（`dexmaker-mockito-inline`）允许模拟 final 类和 final 方法，这对于经常被声明为 final 的 Android 框架类至关重要。

### 57.12.4 JUnit 集成

AOSP 同时包含了 JUnit 4 和 JUnit 5（jupiter）。大多数平台测试使用 JUnit 4 与 AndroidJUnit4 运行器（runner）：

```java
@RunWith(AndroidJUnit4.class)
@SmallTest
public class BundleTest {
    @Rule
    public final ExpectedException thrown = ExpectedException.none();

    @Before
    public void setUp() {
        // ...
    }

    @Test
    public void testBasicTypes() {
        Bundle bundle = new Bundle();
        bundle.putInt("key", 42);
        assertEquals(42, bundle.getInt("key"));
    }

    @After
    public void tearDown() {
        // ...
    }
}
```

AOSP 中使用的测试注解：

- `@SmallTest` —— 单元测试（< 200ms）
- `@MediumTest` —— 集成测试（< 1000ms）
- `@LargeTest` —— 端到端测试（无限制）
- `@FlakyTest` —— 已知的不稳定测试
- `@Presubmit` —— 预提交必需
- `@RequiresDevice` —— 需要物理设备

### 57.12.5 模拟 Android 系统服务（Mocking Android System Services）

Android 测试中的一个常见模式是模拟系统服务：

```java
@RunWith(AndroidJUnit4.class)
public class ConnectivityTest {
    @Mock private ConnectivityManager mockCm;
    @Mock private Context mockContext;

    @Before
    public void setUp() {
        MockitoAnnotations.initMocks(this);
        when(mockContext.getSystemService(ConnectivityManager.class))
            .thenReturn(mockCm);
    }

    @Test
    public void testNetworkAvailable() {
        NetworkInfo networkInfo = mock(NetworkInfo.class);
        when(networkInfo.isConnected()).thenReturn(true);
        when(mockCm.getActiveNetworkInfo()).thenReturn(networkInfo);

        NetworkChecker checker = new NetworkChecker(mockContext);
        assertTrue(checker.isNetworkAvailable());
    }

    @Test
    public void testNoNetwork() {
        when(mockCm.getActiveNetworkInfo()).thenReturn(null);

        NetworkChecker checker = new NetworkChecker(mockContext);
        assertFalse(checker.isNetworkAvailable());
    }
}
```

### 57.12.6 用于 final 类的扩展 Mockito

Android 框架类通常是 `final` 的，标准 Mockito 无法模拟它们。扩展变体使用了 Dexmaker 的内联模拟：

```java
// Use extended mockito for final class mocking
import static com.android.dx.mockito.inline.extended.ExtendedMockito.*;

@RunWith(AndroidJUnit4.class)
public class SettingsProviderTest {
    @Test
    public void testReadSetting() {
        // Settings.Secure is a final class
        mockitoSession()
            .mockStatic(Settings.Secure.class)
            .startMocking();

        when(Settings.Secure.getString(any(), eq("my_setting")))
            .thenReturn("mock_value");

        assertEquals("mock_value",
            Settings.Secure.getString(resolver, "my_setting"));

        finishMocking();
    }
}
```

### 57.12.7 AOSP 中的测试规则（Test Rules）

AOSP 提供了许多自定义 JUnit 规则：

```java
// DeviceState rule for managing device configuration
@Rule
public final DeviceState deviceState = new DeviceState();

// Screen recording rule
@Rule
public final ScreenRecordRule screenRecord = new ScreenRecordRule();

// Activity scenario rule
@Rule
public ActivityScenarioRule<MyActivity> activityRule =
    new ActivityScenarioRule<>(MyActivity.class);

// Feature flag rule
@Rule
public final SetFlagsRule flagRule = new SetFlagsRule();
```

### 57.12.8 模拟架构（Mocking Architecture）

```mermaid
flowchart TB
    subgraph Host["Host JVM"]
        Mockito_H["Mockito<br>(ByteBuddy backend)"]
        Mockito_H --> |"generates"| Proxy_H["Dynamic Proxy Classes"]
    end
    subgraph Device["ART Runtime"]
        Mockito_D["Mockito<br>(Dexmaker backend)"]
        Mockito_D --> |"generates"| DEX["DEX Bytecode"]
        DEX --> |"loads"| ART["ART Runtime"]
        DexInline["Dexmaker-Inline"]
        DexInline --> |"instruments"| Final["Final Class Mocking"]
    end

    style Mockito_H fill:#c8e6c9
    style Mockito_D fill:#fff9c4
```

---
## 57.13 模糊测试（Fuzzing）

### 57.13.1 概述

模糊测试（Fuzz testing）自动生成随机或半随机输入，以发现崩溃、内存损坏和未定义行为。Android 的模糊测试基础设施覆盖 C/C++、Rust 和 Java。

### 57.13.2 cc_fuzz

定义在 `build/soong/cc/fuzz.go` 中：

```go
func init() {
    android.RegisterModuleType("cc_fuzz", LibFuzzFactory)
    android.RegisterParallelSingletonType("cc_fuzz_packaging", fuzzPackagingFactory)
    android.RegisterParallelSingletonType("cc_fuzz_presubmit_packaging",
        fuzzPackagingFactoryPresubmit)
}
```

工厂类会自动启用消毒器（Sanitizers）：

```go
func NewFuzzer(hod android.HostOrDeviceSupported) *Module {
    // ...
    module.fuzzer.Properties.FuzzFramework = fuzz.LibFuzzer

    android.AddLoadHook(module, func(ctx android.LoadHookContext) {
        extraProps := struct {
            Sanitize struct {
                Fuzzer *bool
            }
            // ...
        }{}
        extraProps.Sanitize.Fuzzer = BoolPtr(true)
        // Disable on Darwin and Linux Bionic
        extraProps.Target.Darwin.Enabled = BoolPtr(false)
        extraProps.Target.Linux_bionic.Enabled = BoolPtr(false)
        ctx.AppendProperties(&extraProps)
        // ...
    })
    return module
}
```

### 57.13.3 模糊测试框架

来自 `build/soong/fuzz/fuzz_common.go`：

```go
type Framework string

const (
    AFL              Framework = "afl"
    LibFuzzer        Framework = "libfuzzer"
    Jazzer           Framework = "jazzer"
    UnknownFramework Framework = "unknownframework"
)
```

**LibFuzzer**（默认）：LLVM 的覆盖引导模糊器。链接 `libFuzzerRuntimeLibrary`。

**AFL**（American Fuzzy Lop）：使用编译时插桩的替代模糊器：

```go
func (fuzzer *fuzzer) flags(ctx ModuleContext, flags Flags) Flags {
    if fuzzer.Properties.FuzzFramework == fuzz.AFL {
        flags.Local.CFlags = append(flags.Local.CFlags, []string{
            "-fsanitize-coverage=trace-pc-guard",
            "-Wno-unused-result",
            "-Wno-unused-parameter",
            "-Wno-unused-function",
        }...)
    }
    return flags
}
```

**Jazzer**：Java 模糊器（用于 `java_fuzz` 模块）。

### 57.13.4 模糊测试配置

每个模糊器可以包含一个配置，指定其风险概况：

```go
type Vector string

const (
    unknown_access_vector            Vector = "unknown_access_vector"
    remote                           = "remote"
    local_no_privileges_required     = "local_no_privileges_required"
    // ...
)
```

Android.bp 中的 `fuzz_config` 代码块：

```blueprint
cc_fuzz {
    name: "media_codec_fuzzer",
    srcs: ["media_codec_fuzzer.cpp"],
    shared_libs: ["libmedia", "libstagefright"],
    corpus: ["corpus/*"],
    dictionary: "media.dict",
    fuzz_config: {
        cc: ["security-team@google.com"],
        componentid: 155276,
        hotlists: ["4593311"],
        description: "Fuzzer for media codec parsing",
        vector: "remote",
        service_privilege: "constrained",
        users: "multi_user",
        fuzzed_code_usage: "shipped",
        use_for_presubmit: true,
    },
}
```

### 57.13.5 模糊测试打包

`ccRustFuzzPackager` 单例收集所有模糊目标并创建可分发的 ZIP 归档：

```go
func (s *ccRustFuzzPackager) GenerateBuildActions(ctx android.SingletonContext) {
    archDirs := make(map[fuzz.ArchOs][]fuzz.FileToZip)
    s.FuzzTargets = make(map[string]bool)

    ctx.VisitAllModuleProxies(func(module android.ModuleProxy) {
        // Collect fuzz modules, their shared libraries, corpus, config
        // ...
        files = s.PackageArtifacts(ctx, module, &fuzzInfo, archDir, builder)
        files = append(files,
            GetSharedLibsToZip(ccModule.FuzzSharedLibraries, ...))
        files = append(files,
            fuzz.FileToZip{SourceFilePath: android.OutputFileForModule(
                ctx, module, "unstripped")})
        // ...
    })
    s.CreateFuzzPackage(ctx, archDirs, fuzz.Cc, pctx)
    ctx.Phony(s.phonyName, s.Packages...)
}
```

`make haiku` 目标构建并打包所有模糊器。

### 57.13.6 rust_fuzz

Rust 模糊目标使用 `libfuzzer-sys` 或 LLVM 的 libFuzzer 后端：

```blueprint
rust_fuzz {
    name: "binder_parcel_fuzzer",
    srcs: ["fuzz/parcel_fuzzer.rs"],
    rustlibs: ["libbinder_rs"],
    fuzz_config: {
        vector: "local_no_privileges_required",
    },
}
```

### 57.13.7 java_fuzz

Java 模糊测试使用 Jazzer 框架：

```blueprint
java_fuzz {
    name: "xml_parser_fuzzer",
    srcs: ["XmlParserFuzzer.java"],
    libs: ["framework"],
    fuzz_config: {
        description: "Fuzzer for XML parsing",
    },
}
```

### 57.13.8 消毒器（Sanitizers）

模糊器在启用消毒器时效果最佳。构建系统支持以下消毒器：

| 消毒器 | 标志 | 检测内容 |
|--------|------|----------|
| ASan | `-fsanitize=address` | 缓冲区溢出、释放后使用 |
| HWASan | `-fsanitize=hwaddress` | 与 ASan 相同，开销较低（ARM64） |
| UBSan | `-fsanitize=undefined` | 未定义行为 |
| MSan | `-fsanitize=memory` | 未初始化内存读取 |
| TSan | `-fsanitize=thread` | 数据竞争 |
| CFI | `-fsanitize=cfi` | 控制流完整性违规 |

当启用了 `Fuzzer` 消毒器时，构建系统会添加适当的覆盖插桩：

```go
func (fuzzBin *fuzzBinary) linkerDeps(ctx DepsContext, deps Deps) Deps {
    if ctx.Config().Getenv("FUZZ_FRAMEWORK") == "AFL" {
        deps.HeaderLibs = append(deps.HeaderLibs, "libafl_headers")
    } else {
        deps.StaticLibs = append(deps.StaticLibs,
            config.LibFuzzerRuntimeLibrary())
        if module, ok := ctx.Module().(*Module); ok {
            if module.IsSanitizerEnabled(Hwasan) {
                deps.StaticLibs = append(deps.StaticLibs,
                    config.LibFuzzerRuntimeInterceptors())
            }
        }
    }
    // ...
}
```

### 57.13.9 模糊目标架构

```mermaid
flowchart TB
    subgraph Build["Build Phase"]
        FuzzSrc["Fuzz Target Source"]
        Corpus["Corpus Files"]
        Dict["Dictionary"]
        Config["Fuzz Config"]
    end
    subgraph Engine["Fuzz Engine"]
        LibFuzzer["libFuzzer / AFL"]
        Sanitizer["ASan / HWASan / UBSan"]
        Coverage["Coverage Feedback"]
    end
    subgraph Execution["Execution"]
        Mutator["Input Mutator"]
        Target["Fuzz Target Function"]
        Crash["Crash Reporter"]
    end

    FuzzSrc --> |"compile"| Target
    Corpus --> Mutator
    Dict --> Mutator
    LibFuzzer --> Mutator
    Mutator --> |"mutated input"| Target
    Target --> |"coverage info"| Coverage
    Coverage --> |"feedback"| Mutator
    Target --> |"crash"| Crash
    Sanitizer --> |"detect"| Crash
```

### 57.13.10 模糊语料库管理

语料库（corpus）是模糊器用作变异起点的种子输入集合。良好的语料库管理对模糊器有效性至关重要。

```blueprint
cc_fuzz {
    name: "xml_parser_fuzzer",
    srcs: ["xml_parser_fuzzer.cpp"],
    corpus: ["corpus/*"],     // Initial seed corpus
    dictionary: "xml.dict",    // Token dictionary
}
```

字典文件包含模糊器应尝试的标记：

```
# xml.dict
"<xml"
"</xml>"
"encoding="
"UTF-8"
"version="
"<![CDATA["
"]]>"
"&amp;"
"&lt;"
```

### 57.13.11 模糊配置详情

模糊配置指定了模糊基础设施的元数据：

```go
type FuzzConfig struct {
    // Contacts
    Cc []string
    // Component ID in bug tracker
    Componentid int64
    // Hotlist IDs
    Hotlists []string
    // Human-readable description
    Description string
    // Attack vector
    Vector Vector
    // Service privilege level
    ServicePrivilege string
    // User modes affected
    Users string
    // Usage: shipped, internal, experimental
    FuzzedCodeUsage string
    // Include in presubmit fuzzing
    UseForPresubmit bool
}
```

`Vector` 字段对攻击面进行分类：

| 向量 | 含义 |
|------|------|
| `remote` | 可从网络访问（例如媒体编解码器） |
| `local_no_privileges_required` | 任何应用均可访问 |
| `local_privileged` | 需要特殊权限 |
| `physical` | 需要物理接触 |

### 57.13.12 持续模糊测试基础设施

Android 在后台持续运行模糊器。CI 基础设施：

1. 构建所有 `cc_fuzz` 和 `rust_fuzz` 目标并启用消毒器
2. 将模糊器分发到模糊集群
3. 对每个模糊器运行较长时间（数小时到数周）
4. 将新的崩溃报告给安全团队
5. 最小化崩溃输入
6. 在代码变更时检查回归

`make haiku` 目标将所有模糊器打包到集群中：

```go
func (s *ccRustFuzzPackager) GenerateBuildActions(
    ctx android.SingletonContext) {
    // ...
    s.CreateFuzzPackage(ctx, archDirs, fuzz.Cc, pctx)
    ctx.Phony(s.phonyName, s.Packages...)
    ctx.DistForGoals([]string{s.phonyName}, s.Packages...)
}
```

`haiku-presubmit` 变体仅打包标记了 `use_for_presubmit: true` 的模糊器，以加快预提交运行速度：

```go
func fuzzPackagingFactoryPresubmit() android.Singleton {
    fuzzPackager := &ccRustFuzzPackager{
        onlyIncludePresubmits: true,
        phonyName:             "haiku-presubmit",
    }
    return fuzzPackager
}
```

### 57.13.13 编写有效的模糊目标

编写有效模糊目标的指南：

```cpp
// GOOD: Focused on a single parser
extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) {
    // Create a FuzzedDataProvider for structured fuzzing
    FuzzedDataProvider fdp(data, size);

    // Consume structured data from fuzz input
    std::string format = fdp.ConsumeRandomLengthString(256);
    int width = fdp.ConsumeIntegralInRange<int>(1, 8192);
    int height = fdp.ConsumeIntegralInRange<int>(1, 8192);
    std::vector<uint8_t> image_data =
        fdp.ConsumeRemainingBytes<uint8_t>();

    // Exercise the code under test
    ImageDecoder decoder;
    decoder.SetFormat(format);
    decoder.Decode(image_data.data(), image_data.size(), width, height);

    return 0;
}
```

关键原则：

1. **单一入口点**：每个模糊器只有一个 `LLVMFuzzerTestOneInput`
2. **结构化模糊测试**：对复杂输入使用 `FuzzedDataProvider`
3. **无全局状态**：每次调用应相互独立
4. **快速执行**：每次迭代控制在 1 毫秒以内
5. **覆盖所有错误路径**：在传递给被测系统（SUT）之前不要验证输入
6. **无内存泄漏**：模糊器会运行数百万次迭代

---
## 57.14 代码覆盖率（JaCoCo）

### 57.14.1 概述

JaCoCo（Java 代码覆盖率）用于测量在测试执行过程中哪些 Java/Kotlin 代码路径被覆盖。AOSP 通过 `build/soong/java/jacoco.go` 在构建系统层面集成了 JaCoCo。

外部 JaCoCo 库位于 `external/jacoco/`。

### 57.14.2 构建系统集成

JaCoCo 构建规则定义在 `build/soong/java/jacoco.go`：

```go
var (
    jacoco = pctx.AndroidStaticRule("jacoco", blueprint.RuleParams{
        Command: `rm -rf $tmpDir && mkdir -p $tmpDir && ` +
            `${config.Zip2ZipCmd} -i $in -o $strippedJar $stripSpec && ` +
            `${config.JavaCmd} ${config.JavaVmFlags} ` +
            `  -jar ${config.JacocoCLIJar} ` +
            `  instrument --quiet --dest $tmpDir $strippedJar && ` +
            `${config.MergeZipsCmd} --ignore-duplicates -j $out $tmpJar $in`,
        CommandDeps: []string{
            "${config.Zip2ZipCmd}",
            "${config.JavaCmd}",
            "${config.JacocoCLIJar}",
            "${config.MergeZipsCmd}",
        },
    }, "strippedJar", "stripSpec", "tmpDir", "tmpJar")
)
```

### 57.14.3 插装管道

JaCoCo 插装管道包含三个步骤：

1. **剥离（Strip）**：使用 `zip2zip` 并配合包含/排除过滤器，从输入 JAR 中提取相关类。
2. **插装（Instrument）**：在剥离后的 JAR 上运行 `jacoco instrument`，以插入覆盖率探针。
3. **合并（Merge）**：将插装后的类与原 JAR 合并，优先使用插装版本。

```go
func jacocoInstrumentJar(ctx android.ModuleContext,
    instrumentedJar, strippedJar android.WritablePath,
    inputJar android.Path, stripSpec string) {

    tmpJar := android.PathForModuleOut(ctx, "jacoco", "tmp", strippedJar.Base())
    ctx.Build(pctx, android.BuildParams{
        Rule:           jacoco,
        Description:    "jacoco",
        Output:         instrumentedJar,
        ImplicitOutput: strippedJar,
        Input:          inputJar,
        Args: map[string]string{
            "strippedJar": strippedJar.String(),
            "stripSpec":   stripSpec,
            "tmpDir":      filepath.Dir(tmpJar.String()),
            "tmpJar":      tmpJar.String(),
        },
    })
}
```

### 57.14.4 过滤器规范

JaCoCo 过滤器控制哪些类会被插装。过滤器语法使用带通配符的 Java 包名表示法：

```go
func jacocoFilterToSpec(filter string) (string, error) {
    recursiveWildcard := strings.HasSuffix(filter, "**")
    nonRecursiveWildcard := false
    if !recursiveWildcard {
        nonRecursiveWildcard = strings.HasSuffix(filter, "*")
        filter = strings.TrimSuffix(filter, "*")
    } else {
        filter = strings.TrimSuffix(filter, "**")
    }
    spec := strings.Replace(filter, ".", "/", -1)
    if recursiveWildcard {
        spec += "**/*.class"
    } else if nonRecursiveWildcard {
        spec += "*.class"
    } else {
        spec += ".class"
    }
    return spec, nil
}
```

在 `Android.bp` 中，模块指定覆盖率过滤器：

```blueprint
java_library {
    name: "my_library",
    srcs: ["src/**/*.java"],
    jacoco: {
        include_filter: ["com.android.mypackage.**"],
        exclude_filter: ["com.android.mypackage.test.**"],
    },
}
```

### 57.14.5 依赖关系变更器

`jacocoDepsMutator` 自动为可插装模块添加 `jacocoagent` 依赖：

```go
func jacocoDepsMutator(ctx android.BottomUpMutatorContext) {
    type instrumentable interface {
        shouldInstrument(ctx android.BaseModuleContext) bool
        shouldInstrumentInApex(ctx android.BaseModuleContext) bool
        setInstrument(value bool)
    }
    j, ok := ctx.Module().(instrumentable)
    if !ctx.Module().Enabled(ctx) || !ok {
        return
    }
    if j.shouldInstrument(ctx) && ctx.ModuleName() != "jacocoagent" {
        ctx.AddFarVariationDependencies(
            ctx.Module().Target().Variations(), libTag, "jacocoagent")
    }
}
```

### 57.14.6 报告 ZIP 生成

`BuildJacocoZip()` 函数从所有模块中收集插装后的类，并将其合并为一个 ZIP 文件，用于生成报告：

```go
func BuildJacocoZip(ctx BuildJacocoZipContext,
    modules []android.ModuleProxy,
    outputFile android.WritablePath) {

    jacocoZipBuilder := android.NewRuleBuilder(pctx, ctx)
    jacocoZipCmd := jacocoZipBuilder.Command().
        BuiltTool("soong_zip").
        FlagWithOutput("-o ", outputFile).
        Flag("-L 0")

    for _, m := range modules {
        if javaInfo, ok := android.OtherModuleProvider(ctx, m,
            JavaInfoProvider); ok && javaInfo.JacocoInfo.ReportClassesFile != nil {
            jacoco := javaInfo.JacocoInfo
            jacocoZipCmd.FlagWithArg("-e ",
                fmt.Sprintf("out/target/common/obj/%s/%s_intermediates/"+
                    "jacoco-report-classes.jar",
                    jacoco.Class, jacoco.ModuleName)).
                FlagWithInput("-f ", jacoco.ReportClassesFile)
        }
    }
    // ...
}
```

### 57.14.7 设备测试覆盖率

可通过环境变量包含设备测试覆盖率：

```go
func BuildJacocoZipWithPotentialDeviceTests(ctx android.ModuleContext,
    modules []android.ModuleProxy,
    outputFile android.WritablePath) {

    if !ctx.Config().IsEnvTrue("JACOCO_PACKAGING_INCLUDE_DEVICE_TESTS") {
        BuildJacocoZip(ctx, modules, outputFile)
        return
    }
    // Merge device test coverage with regular coverage
    // ...
}
```

`device_tests_jacoco_zip` 单例从 `device-tests` 套件中的所有模块收集 JaCoCo 数据：

```go
func (d *deviceTestsJacocoZipSingleton) GenerateBuildActions(
    ctx android.SingletonContext) {

    var deviceTestModules []android.ModuleProxy
    ctx.VisitAllModuleProxies(func(m android.ModuleProxy) {
        if tsm, ok := android.OtherModuleProvider(ctx, m,
            android.TestSuiteInfoProvider); ok {
            if slices.Contains(tsm.TestSuites, "device-tests") {
                deviceTestModules = append(deviceTestModules, m)
            }
        }
    })
    jacocoZip := DeviceTestsJacocoReportZip(ctx)
    BuildJacocoZip(ctx, deviceTestModules, jacocoZip)
}
```

### 57.14.8 使用覆盖率运行

```bash
# Build with coverage enabled
EMMA_INSTRUMENT=true make MyModule

# Run tests with atest coverage flag
atest --experimental-coverage MyTestModule

# Generate coverage report
java -jar jacoco-cli.jar report \
    coverage.exec \
    --classfiles out/target/common/obj/ \
    --html coverage-report/
```

### 57.14.9 覆盖率架构

```mermaid
flowchart LR
    subgraph Build["Build Phase"]
        Source["Java Source"]
        Compile["javac"]
        Instrument["JaCoCo Instrument"]
    end
    subgraph Test["Test Phase"]
        InstrJAR["Instrumented JAR"]
        Runtime["JaCoCo Agent"]
        ExecFile["coverage.exec"]
    end
    subgraph Report["Report Phase"]
        CLI["JaCoCo CLI"]
        HTML["HTML Report"]
        XML["XML Report"]
    end

    Source --> Compile --> Instrument
    Instrument --> InstrJAR
    InstrJAR --> Runtime
    Runtime --> |"probe data"| ExecFile
    ExecFile --> CLI
    CLI --> HTML
    CLI --> XML
```

### 57.14.10 本机代码覆盖率

对于 C/C++ 代码，AOSP 支持使用 LLVM 的基于源代码的覆盖率（`-fprofile-instr-generate -fcoverage-mapping`）以及与 GCC 兼容的 gcov 格式的本机覆盖率。

通过构建标志启用本机覆盖率：

```bash
# Enable native coverage
NATIVE_COVERAGE=true make my_module
```

覆盖率数据可通过以下方式收集：

```bash
# Pull coverage data from device
adb pull /data/misc/trace/ coverage_data/

# Generate report
llvm-cov show binary -instr-profile=coverage.profdata
```

### 57.14.11 CI 中的覆盖率

CI 流水线集成了覆盖率收集：

1. **构建阶段**：使用 JaCoCo / LLVM 覆盖率对模块进行插装。
2. **测试阶段**：运行测试，收集 `.exec` 文件（Java）或 `.profdata`（本机代码）。
3. **报告阶段**：生成 HTML/XML 报告。
4. **门禁阶段**：如果覆盖率低于阈值，则阻止合并。

```mermaid
flowchart LR
    Build["Instrumented Build"] --> Test["Test Execution"]
    Test --> Collect["Collect Coverage Data"]
    Collect --> Report["Generate Report"]
    Report --> Gate["Coverage Gate"]
    Gate --> |"pass"| Merge["Allow Merge"]
    Gate --> |"fail"| Block["Block Merge"]
```

---
## 57.15  平台测试库（Platform Testing Libraries）

### 57.15.1  概述

AOSP 在 `platform_testing/libraries/` 下提供了丰富的共享测试库集合（Android 17 中有 38 个子目录）。这些库封装了通用模式、减少了样板代码，并提供了设备交互辅助工具。

### 57.15.2  目录清单

```
platform_testing/libraries/
  androidbuildinternal/        -- Build-server result proto helpers
  annotations/                 -- Custom test annotations
  app-helpers/                 -- App interaction helpers
  audio-test-harness/          -- Audio testing framework
  aupt-lib/                    -- Automated User Performance Testing
  automotive/                  -- Automotive test utilities
  automotive-helpers/          -- Automotive helper functions
  car-helpers/                 -- Car-specific test helpers
  collectors-helper/           -- Metric collector helpers
  compatibility-common-util/   -- CTS/VTS shared utilities
  desktop-test-lib/            -- Desktop mode testing
  device-collectors/           -- Device-side metric collectors
  flag-helpers/                -- Feature flag test helpers
  flicker/                     -- Window transition testing (57.11.5)
  health/                      -- Device health checks (incl. LimitDevicesRule)
  junit-rules/                 -- Custom JUnit rules
  junitxml/                    -- JUnit XML result format
  launcher-helper/             -- Launcher interaction helpers
  media/                       -- Media test scenario libraries
  media-helper/                -- Media test utilities
  metrics-helper/              -- Metrics collection and reporting
  motion/                      -- Motion/gesture testing
  notes-role-test-helper/      -- Notes role testing
  power-helper/                -- Power measurement helpers
  rdroidtest/                  -- Custom Rust test harness (runtime ignore)
  runner/                      -- Custom test runners
  screenshot/                  -- Screenshot testing (57.11.6)
  sdv/                         -- Software Defined Vehicle test helpers
  sts-common-util/             -- STS shared utilities
  system-helpers/              -- System interaction helpers
  systemui-helper/             -- SystemUI test helpers
  systemui-tapl/               -- SystemUI TAPL (57.11.4)
  tapl-common/                 -- Common TAPL utilities
  timeresult-helper/           -- Time-based result helpers
  tradefed-error-prone/        -- Error-prone rules for TF
  uiautomator-accessibility/   -- Accessibility-driven UIAutomator helpers
  uiautomator-helpers/         -- UIAutomator extensions
  uinput-device-test-helper/   -- Synthetic input device helpers
```

Android 17 树新增了 `androidbuildinternal/`、`media/`、`sdv/`（软件定义车辆，Software Defined Vehicle，涵盖于第 62 章（设备形态）§62.7）以及 `uiautomator-accessibility/`，这反映了汽车/SDV 测试面的增长和基于无障碍性的 UI 辅助层。

### 57.15.3  关键库

**device-collectors/**：提供随测试一起运行以收集性能数据的指标收集器（metric collectors）：

- CPU 使用率
- 内存分配
- 电池消耗
- JankStats（帧时序，frame timing）
- 方法跟踪（Method tracing）

**collectors-helper/**：设备收集器的辅助工具，简化指标收集的设置与拆除（setup and teardown）。

**junit-rules/**：用于常见 Android 测试模式的自定义 JUnit 规则（JUnit rules）：

- `DeviceStateRule` — 管理测试间的设备状态
- `RavenRule` — Ravenwood 专属测试规则
- `ScreenRecordRule` — 在测试期间录制屏幕

**flag-helpers/**：用于测试 Android 特性标志（feature flags）的实用工具：
```java
@EnableFlags(Flags.FLAG_NEW_FEATURE)
@Test
public void testNewFeature_enabled() {
    // Test code that exercises the new feature
}

@DisableFlags(Flags.FLAG_NEW_FEATURE)
@Test
public void testNewFeature_disabled() {
    // Test code that exercises the old behavior
}
```

**health/**：设备健康检查工具，在测试前后验证设备状态（电池电量、磁盘空间、网络连接）。

**runner/**：自定义测试运行器实现，扩展了 AndroidJUnitRunner，增加了测试编排与结果格式化等能力。

**sts-common-util/**：安全测试套件（Security Test Suite）的共享工具，包含漏洞利用辅助工具和漏洞验证工具。

### 57.15.4  使用平台测试库

这些库可作为构建依赖项使用：

```blueprint
android_test {
    name: "MyIntegrationTest",
    srcs: ["src/**/*.java"],
    static_libs: [
        "platform-test-annotations",
        "platform-test-rules",
        "collector-device-lib",
        "launcher-helper-lib",
        "uiautomator-helpers",
    ],
    test_suites: ["device-tests"],
}
```

### 57.15.5  设备收集器（Device Collectors）

设备收集器（`platform_testing/libraries/device-collectors/`）在测试执行期间收集指标。它们实现了 `IMetricCollector` 接口，并在 TradeFed XML 中配置：

```xml
<metrics_collector
    class="com.android.helpers.CpuUsageHelper" />
<metrics_collector
    class="com.android.helpers.MemoryUsageHelper" />
<metrics_collector
    class="com.android.helpers.PerfettoHelper">
    <option name="pull-pattern-metric-key" value="perfetto_trace" />
</metrics_collector>
```

常见收集器：

- **CpuUsageHelper**：测量测试期间的 CPU 利用率
- **MemoryUsageHelper**：跟踪内存分配模式
- **BatteryStatsHelper**：记录电池消耗
- **JankHelper**：测量帧时序和卡顿（jank）
- **PerfettoHelper**：捕获系统范围的 Perfetto 跟踪（traces）
- **AppStartupHelper**：测量应用冷/温/热启动时间

### 57.15.6  AUPT（自动化用户性能测试，Automated User Performance Testing）

AUPT（`platform_testing/libraries/aupt-lib/`）提供了一个用于长时间运行的用户旅程性能测试框架：

```java
public class SettingsJourney extends AbstractAuptTestCase {
    @Override
    protected void setUp() throws Exception {
        super.setUp();
        mDevice = UiDevice.getInstance(getInstrumentation());
    }

    public void testBrowseSettings() throws Exception {
        // Simulate user navigating through Settings
        mDevice.pressHome();
        openSettings();
        navigateToDisplay();
        navigateToSound();
        navigateToSecurity();
        // Metrics collected automatically throughout
    }
}
```

AUPT 会在整个用户旅程中自动收集内存、CPU 和电池指标。

### 57.15.7  注解库（Annotations Library）

`platform_testing/libraries/annotations/` 库为 Android 测试提供了自定义注解（annotations）：

```java
@Retention(RetentionPolicy.RUNTIME)
@Target({ElementType.METHOD, ElementType.TYPE})
public @interface PlatformScenario {
    String value() default "";
}

@Retention(RetentionPolicy.RUNTIME)
@Target({ElementType.METHOD, ElementType.TYPE})
public @interface HermeticTest {
    // Test does not require network or external services
}

@Retention(RetentionPolicy.RUNTIME)
@Target({ElementType.METHOD, ElementType.TYPE})
public @interface NonHermeticTest {
    String reason() default "";
}
```

### 57.15.8  兼容性通用工具（Compatibility Common Util）

`compatibility-common-util` 库提供了 CTS/VTS 的共享工具：

```java
// Device info collection
DeviceInfo deviceInfo = DeviceInfo.getInstance(device);
String buildId = deviceInfo.getBuildId();
String model = deviceInfo.getModel();
int sdkVersion = deviceInfo.getSdkVersion();

// Test filtering
ModuleFilterHelper filter = new ModuleFilterHelper(
    includeFilters, excludeFilters);
boolean shouldRun = filter.shouldRunModule(moduleName);

// Result aggregation
ResultAggregator aggregator = new ResultAggregator();
aggregator.addResult(moduleResult);
TestResultSummary summary = aggregator.getSummary();
```

### 57.15.9  库依赖图

```mermaid
graph TB
    Test["Your Test Module"]
    Test --> |"static_libs"| Runner["platform-test-runner"]
    Test --> |"static_libs"| Annotations["platform-test-annotations"]
    Test --> |"static_libs"| Rules["platform-test-rules"]
    Test --> |"static_libs"| Collectors["collector-device-lib"]
    Test --> |"static_libs"| UIA["uiautomator-helpers"]
    Test --> |"static_libs"| SysUI["systemui-helper-lib"]
    Test --> |"static_libs"| Flags["flag-junit-helper"]
    Collectors --> |"depends"| Metrics["metrics-helper"]
    UIA --> |"depends"| TaplCommon["tapl-common"]
    SysUI --> |"depends"| TaplCommon
```

---
## 57.16  其他测试套件

### 57.16.1  MTS（Mainline 测试套件）

MTS 验证可更新的 Mainline 模块。每个 Mainline 模块（网络、媒体、权限等）均可通过 Google Play 独立更新，MTS 确保更新不会破坏兼容性。

MTS 测试模块使用 `mts` 前缀变体声明其套件成员身份：

```blueprint
android_test {
    name: "CtsNetTestCases",
    test_suites: [
        "cts",
        "mts-networking",
        "general-tests",
    ],
}
```

当存在任何 `mts-*` 前缀时，构建系统会自动添加 `mts` 作为兼容性套件：

```go
func (test *testDecorator) moduleInfoJSON(ctx android.ModuleContext,
    moduleInfoJSON *android.ModuleInfoJSON) {
    if android.PrefixInList(moduleInfoJSON.CompatibilitySuites, "mts-") &&
        !android.InList("mts", moduleInfoJSON.CompatibilitySuites) {
        moduleInfoJSON.CompatibilitySuites = append(
            moduleInfoJSON.CompatibilitySuites, "mts")
    }
}
```

MTS 测试通过 `Test_mainline_modules` 参数化，以测试特定的模块组合：

```blueprint
cc_test {
    name: "resolv_integration_test",
    test_mainline_modules: [
        "CaptivePortalLoginGoogle.apk+NetworkStackGoogle.apk+" +
        "com.google.android.resolv.apex",
    ],
}
```

### 57.16.2  CTS-root

CTS-root 包含需要在设备上获得 root 权限的 CTS 测试模块。这些测试验证仅通过提升权限才能访问的行为，但它们仍是兼容性契约的一部分。

```bash
cts-root-tradefed run cts-root
```

### 57.16.3  Catbox

Catbox 是汽车兼容性测试套件。它运行与 Android Automotive OS 相关的一部分 CTS 测试，以及汽车专用的测试：

```bash
catbox-tradefed run catbox
```

Catbox 验证汽车专用 API，包括：

- 汽车服务 API
- 车辆 HAL 交互
- 汽车 UI 要求
- 多显示支持

### 57.16.4  DittoSuite

DittoSuite 是一个用于存储 I/O 性能的基准测试和压力测试框架。它生成可配置的工作负载来测量：

- 顺序和随机读写吞吐量
- IOPS（每秒输入/输出操作数）
- 延迟分布
- 存储在高负载下的行为

### 57.16.5  套件层次结构

```mermaid
graph TB
    subgraph Compliance["Compliance Suites"]
        CTS["CTS<br>(App compatibility)"]
        VTS["VTS<br>(Vendor/HAL)"]
        GTS["GTS<br>(Google services)"]
    end
    subgraph Security["Security Suites"]
        STS["STS<br>(Security patches)"]
    end
    subgraph Mainline["Mainline Suites"]
        MTS["MTS<br>(Module updates)"]
    end
    subgraph Specialized["Specialized Suites"]
        CTS_ROOT["CTS-root<br>(Root-required)"]
        CATBOX["Catbox<br>(Automotive)"]
        DITTO["DittoSuite<br>(Storage perf)"]
    end
    subgraph Development["Development Suites"]
        GENERAL["general-tests<br>(Presubmit)"]
        DEVICE["device-tests<br>(Device-side)"]
        ROBO["robolectric-tests<br>(Host Robolectric)"]
        RAVEN["ravenwood-tests<br>(Host Ravenwood)"]
    end

    CTS --> CTS_ROOT
    CTS --> CATBOX
```

---
## 57.17 动手实践：在每个层级编写测试

本实践部分将指导您使用一个假设的 `StringUtils` 模块作为被测系统，在 Android 测试金字塔的每个层级编写测试。

### 57.17.1 练习 1：主机端单元测试（cc_test_host）

为 C++ 工具库创建一个原生主机端单元测试（unit test）。

**步骤 1：创建测试源代码**

```cpp
// frameworks/libs/stringutils/tests/string_utils_test.cpp
#include <gtest/gtest.h>
#include "string_utils.h"

TEST(StringUtilsTest, TrimRemovesLeadingSpaces) {
    EXPECT_EQ(trim("  hello"), "hello");
}

TEST(StringUtilsTest, TrimRemovesTrailingSpaces) {
    EXPECT_EQ(trim("hello  "), "hello");
}

TEST(StringUtilsTest, TrimPreservesMiddleSpaces) {
    EXPECT_EQ(trim("  hello world  "), "hello world");
}

TEST(StringUtilsTest, TrimHandlesEmptyString) {
    EXPECT_EQ(trim(""), "");
}

TEST(StringUtilsTest, TrimHandlesAllSpaces) {
    EXPECT_EQ(trim("   "), "");
}
```

**步骤 2：创建构建规则**

```blueprint
// frameworks/libs/stringutils/tests/Android.bp
cc_test_host {
    name: "string_utils_test",
    srcs: ["string_utils_test.cpp"],
    static_libs: ["libstringutils"],
    test_suites: ["general-tests"],
    test_options: {
        unit_test: true,
    },
}
```

**步骤 3：运行测试**

```bash
atest string_utils_test
```

### 57.17.2 练习 2：Ravenwood 框架测试

在主机 JVM 上测试 Android 框架工具类。

**步骤 1：创建测试源代码**

```java
// frameworks/base/core/tests/ravenwood/src/android/util/SparseArrayRavenwoodTest.java
package android.util;

import static org.junit.Assert.*;

import android.util.SparseArray;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.junit.runners.JUnit4;

@RunWith(JUnit4.class)
public class SparseArrayRavenwoodTest {

    @Test
    public void testPutAndGet() {
        SparseArray<String> array = new SparseArray<>();
        array.put(1, "one");
        array.put(2, "two");
        assertEquals("one", array.get(1));
        assertEquals("two", array.get(2));
    }

    @Test
    public void testSize() {
        SparseArray<String> array = new SparseArray<>();
        assertEquals(0, array.size());
        array.put(1, "one");
        assertEquals(1, array.size());
    }

    @Test
    public void testRemove() {
        SparseArray<String> array = new SparseArray<>();
        array.put(1, "one");
        array.remove(1);
        assertNull(array.get(1));
    }
}
```

**步骤 2：创建构建规则**

```blueprint
android_ravenwood_test {
    name: "SparseArrayRavenwoodTest",
    srcs: ["src/**/*.java"],
    static_libs: [
        "ravenwood-junit",
    ],
    sdk_version: "test_current",
    auto_gen_config: true,
}
```

**步骤 3：运行测试**

```bash
atest --host SparseArrayRavenwoodTest
```

### 57.17.3 练习 3：设备插桩测试

编写一个测试，验证真实的设备行为。

**步骤 1：创建测试源代码**

```java
// packages/apps/MyApp/tests/src/com/example/myapp/MainActivityTest.java
package com.example.myapp;

import static org.junit.Assert.*;
import android.content.Intent;
import androidx.test.core.app.ActivityScenario;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.filters.SmallTest;
import org.junit.Test;
import org.junit.runner.RunWith;

@RunWith(AndroidJUnit4.class)
@SmallTest
public class MainActivityTest {

    @Test
    public void testActivityLaunches() {
        try (ActivityScenario<MainActivity> scenario =
                ActivityScenario.launch(MainActivity.class)) {
            scenario.onActivity(activity -> {
                assertNotNull(activity);
                assertFalse(activity.isFinishing());
            });
        }
    }
}
```

**步骤 2：创建构建规则**

```blueprint
android_test {
    name: "MyAppTests",
    srcs: ["tests/src/**/*.java"],
    instrumentation_for: "MyApp",
    static_libs: [
        "androidx.test.runner",
        "androidx.test.rules",
        "androidx.test.ext.junit",
        "truth",
    ],
    test_suites: ["device-tests", "general-tests"],
}
```

**步骤 3：创建 TEST_MAPPING**

```json
{
  "presubmit": [
    {
      "name": "MyAppTests"
    }
  ]
}
```

**步骤 4：运行测试**

```bash
atest MyAppTests
```

### 57.17.4 练习 4：CTS 风格合规性测试

编写一个测试，以 CTS 模块的形式验证 API 行为。

**步骤 1：创建测试源代码**

```java
// cts/tests/myapi/src/android/myapi/cts/MyApiTest.java
package android.myapi.cts;

import static org.junit.Assert.*;
import android.myapi.MyApiManager;
import android.content.Context;
import androidx.test.InstrumentationRegistry;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;

@RunWith(AndroidJUnit4.class)
public class MyApiTest {
    private MyApiManager mManager;

    @Before
    public void setUp() {
        Context context = InstrumentationRegistry.getTargetContext();
        mManager = context.getSystemService(MyApiManager.class);
        assertNotNull("MyApiManager must be available", mManager);
    }

    @Test
    public void testGetVersion_returnsNonNegative() {
        int version = mManager.getVersion();
        assertTrue("Version must be non-negative, got: " + version,
            version >= 0);
    }
}
```

**步骤 2：创建带 CTS 套件的构建规则**

```blueprint
android_test {
    name: "CtsMyApiTestCases",
    defaults: ["cts_defaults"],
    srcs: ["src/**/*.java"],
    test_suites: [
        "cts",
        "general-tests",
    ],
    static_libs: [
        "ctstestrunner-axt",
        "compatibility-device-util-axt",
    ],
    sdk_version: "test_current",
}
```

### 57.17.5 练习 5：原生模糊测试目标

为解析函数编写一个模糊测试器（fuzzer）。

**步骤 1：创建模糊测试目标（fuzz target）**

```cpp
// frameworks/libs/stringutils/fuzz/string_parser_fuzzer.cpp
#include <stdint.h>
#include <stddef.h>
#include "string_parser.h"

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) {
    // Create a null-terminated string from the fuzz input
    std::string input(reinterpret_cast<const char*>(data), size);

    // Exercise the parser with fuzz input
    ParseResult result;
    parse_string(input.c_str(), &result);

    return 0;
}
```

**步骤 2：创建构建规则**

```blueprint
cc_fuzz {
    name: "string_parser_fuzzer",
    srcs: ["string_parser_fuzzer.cpp"],
    static_libs: ["libstringutils"],
    corpus: ["corpus/*"],
    fuzz_config: {
        description: "Fuzzer for string parser",
        vector: "local_no_privileges_required",
        service_privilege: "constrained",
    },
}
```

**步骤 3：运行测试**

```bash
# Build all fuzzers
make haiku

# Run the specific fuzzer
$ANDROID_HOST_OUT/fuzz/x86_64/string_parser_fuzzer/string_parser_fuzzer \
    corpus/
```

### 57.17.6 练习 6：Robolectric 测试

无需设备即可测试 Activity 的行为。

**步骤 1：创建测试源代码**

```java
// packages/apps/Settings/tests/robotests/src/com/android/settings/
// SettingsActivityRoboTest.java
package com.android.settings;

import static org.junit.Assert.*;
import android.content.Intent;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.Robolectric;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.android.controller.ActivityController;

@RunWith(RobolectricTestRunner.class)
public class SettingsActivityRoboTest {

    @Test
    public void testOnCreate_doesNotCrash() {
        ActivityController<SettingsActivity> controller =
            Robolectric.buildActivity(SettingsActivity.class);
        controller.create();
        assertFalse(controller.get().isFinishing());
    }

    @Test
    public void testStartedWithIntent_handlesNull() {
        ActivityController<SettingsActivity> controller =
            Robolectric.buildActivity(SettingsActivity.class, null);
        controller.create().start().resume();
        assertNotNull(controller.get());
    }
}
```

**步骤 2：构建规则**

```blueprint
android_robolectric_test {
    name: "SettingsRoboTests",
    srcs: ["tests/robotests/src/**/*.java"],
    instrumentation_for: "Settings",
    java_resource_dirs: ["tests/robotests/config"],
}
```

**步骤 3：运行测试**

```bash
atest SettingsRoboTests
```

### 57.17.7 练习 7：截图测试

编写一个截图测试（screenshot test）以捕获视觉回归。

**步骤 1：创建测试源代码**

```java
// packages/apps/MyApp/tests/screenshot/src/com/example/myapp/
// ButtonScreenshotTest.java
package com.example.myapp;

import android.view.View;
import android.widget.Button;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import platform.test.screenshot.DeviceEmulationSpec;
import platform.test.screenshot.ScreenshotTestRule;
import org.junit.Rule;
import org.junit.Test;
import org.junit.runner.RunWith;

@RunWith(AndroidJUnit4.class)
public class ButtonScreenshotTest {

    @Rule
    public final ScreenshotTestRule screenshotRule =
        new ScreenshotTestRule(DeviceEmulationSpec.PHONE);

    @Test
    public void testPrimaryButton_defaultState() {
        Button button = new Button(screenshotRule.getContext());
        button.setText("Save");
        button.setEnabled(true);

        screenshotRule.assertBitmapAgainstGolden(
            screenshotRule.render(button),
            "primary_button_default"
        );
    }

    @Test
    public void testPrimaryButton_disabledState() {
        Button button = new Button(screenshotRule.getContext());
        button.setText("Save");
        button.setEnabled(false);

        screenshotRule.assertBitmapAgainstGolden(
            screenshotRule.render(button),
            "primary_button_disabled"
        );
    }
}
```

**步骤 2：构建规则**

```blueprint
android_test {
    name: "MyAppScreenshotTests",
    srcs: ["tests/screenshot/src/**/*.java"],
    static_libs: [
        "platform-screenshot-diff-core",
        "androidx.test.runner",
    ],
    asset_dirs: ["tests/screenshot/goldens"],
    test_suites: ["device-tests"],
}
```

**步骤 3：设计变更时更新黄金图片**

```bash
# Run tests to generate new golden images
atest MyAppScreenshotTests -- \
    --update-goldens

# Or use the update script
python3 platform_testing/libraries/screenshot/update_goldens.py \
    --module MyAppScreenshotTests
```

### 57.17.8 练习 8：Robolectric 结合 Mockito

将 Robolectric 环境与 Mockito 结合使用，进行隔离测试（isolated testing）。

**步骤 1：创建测试**

```java
package com.android.settings.wifi;

import static org.junit.Assert.*;
import static org.mockito.Mockito.*;

import android.content.Context;
import android.net.wifi.WifiManager;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.mockito.Mock;
import org.mockito.MockitoAnnotations;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.RuntimeEnvironment;

@RunWith(RobolectricTestRunner.class)
public class WifiControllerRoboTest {
    @Mock private WifiManager mockWifiManager;
    private Context context;
    private WifiController controller;

    @Before
    public void setUp() {
        MockitoAnnotations.initMocks(this);
        context = RuntimeEnvironment.getApplication();
        controller = new WifiController(context, mockWifiManager);
    }

    @Test
    public void testToggleWifi_enablesWhenDisabled() {
        when(mockWifiManager.isWifiEnabled()).thenReturn(false);
        controller.toggleWifi();
        verify(mockWifiManager).setWifiEnabled(true);
    }

    @Test
    public void testToggleWifi_disablesWhenEnabled() {
        when(mockWifiManager.isWifiEnabled()).thenReturn(true);
        controller.toggleWifi();
        verify(mockWifiManager).setWifiEnabled(false);
    }

    @Test
    public void testGetWifiState_returnsCorrectString() {
        when(mockWifiManager.getWifiState())
            .thenReturn(WifiManager.WIFI_STATE_ENABLED);
        assertEquals("Enabled", controller.getWifiStateString());
    }
}
```

### 57.17.9 练习 9：多层级测试策略

针对一个新的系统服务，在每个层级创建测试。

**层级 1：Ravenwood 单元测试（主机端，无需设备）**
```blueprint
android_ravenwood_test {
    name: "MyServiceUnitTestsRavenwood",
    srcs: ["tests/ravenwood/src/**/*.java"],
    // Tests pure logic, data structures, state machines
}
```

**层级 2：Robolectric 测试（主机端，带影子对象）**
```blueprint
android_robolectric_test {
    name: "MyServiceRoboTests",
    srcs: ["tests/robo/src/**/*.java"],
    instrumentation_for: "MyServiceApp",
    // Tests service behavior with simulated framework
}
```

**层级 3：设备集成测试**
```blueprint
android_test {
    name: "MyServiceIntegrationTests",
    srcs: ["tests/integration/src/**/*.java"],
    test_suites: ["device-tests", "general-tests"],
    // Tests real Binder calls, permissions, multi-process
}
```

**层级 4：CTS 合规性测试**
```blueprint
android_test {
    name: "CtsMyServiceTestCases",
    defaults: ["cts_defaults"],
    srcs: ["tests/cts/src/**/*.java"],
    test_suites: ["cts", "general-tests"],
    // Tests public API contract
}
```

**层级 5：模糊测试目标**
```blueprint
cc_fuzz {
    name: "my_service_input_fuzzer",
    srcs: ["fuzz/input_fuzzer.cpp"],
    // Fuzzes native code in the service
}
```

```mermaid
flowchart TB
    subgraph Pyramid["Multi-Level Test Strategy"]
        L5["Level 5: Fuzz Targets<br>cc_fuzz, rust_fuzz<br><i>Find crashes</i>"]
        L4["Level 4: CTS Compliance<br>android_test (cts suite)<br><i>API contracts</i>"]
        L3["Level 3: Device Integration<br>android_test<br><i>Real system behavior</i>"]
        L2["Level 2: Robolectric<br>android_robolectric_test<br><i>Shadow-based testing</i>"]
        L1["Level 1: Ravenwood / Host Unit<br>android_ravenwood_test / cc_test_host<br><i>Pure logic, fastest</i>"]
    end
    L5 --- L4
    L4 --- L3
    L3 --- L2
    L2 --- L1
    style L1 fill:#c8e6c9
    style L2 fill:#dcedc8
    style L3 fill:#fff9c4
    style L4 fill:#ffe0b2
    style L5 fill:#ffccbc
```

### 57.17.10 测试检查清单

在向 AOSP 模块添加测试时，请使用此清单：

- [ ] **单元测试已存在** 覆盖所有公开函数/方法
- [ ] **优先使用主机端**：测试能否在无设备的情况下运行？使用 `cc_test_host`、`android_ravenwood_test` 或 `android_robolectric_test`
- [ ] **TEST_MAPPING 已更新**：将测试添加到 `presubmit` 组
- [ ] **test_suites 已声明**：模块至少指定了 `general-tests`
- [ ] **auto_gen_config**：让构建系统生成 TradeFed XML
- [ ] **安全关键代码已进行模糊测试**：创建了 `cc_fuzz` 或 `rust_fuzz` 目标
- [ ] **已测量覆盖率**：设置了 JaCoCo 过滤器以报告覆盖率
- [ ] **无波动性**：测试能稳定通过 100 次以上的连续运行
- [ ] **执行速度快**：单元测试完成时间 < 1 秒
- [ ] **最小化设备依赖**：仅在真正必要时使用设备

### 57.17.11 常见陷阱与解决方案

| 陷阱 | 现象 | 解决方案 |
|------|------|----------|
| 缺少 test_suites | CI 未选中测试 | 在 test_suites 中添加 `"general-tests"` |
| 无 TEST_MAPPING | 无 presubmit 覆盖 | 在目录中创建 TEST_MAPPING |
| 本可主机端却只用设备 | presubmit 速度慢 | 转换为 Ravenwood 或 Robolectric |
| 不稳定的时序断言 | 间歇性失败 | 使用轮询/等待代替 sleep |
| 硬编码的设备路径 | 在不同设备上失败 | 使用 Context/Environment API |
| 缺少 auto_gen_config | 测试不能被 TradeFed 运行 | 提供 AndroidTest.xml 或设置 auto_gen_config: true |
| 错误的运行器 | 测试执行但失败 | 确保运行器与测试框架匹配 |
| 缺少 data 属性 | 测试找不到测试文件 | 将数据文件添加到 data 属性 |
| 共享的可变状态 | 测试互相干扰 | 在 @Before 中使用新状态，在 @After 中清理 |
| 缺少权限 | SecurityException | 使用 require_root 或正确的测试清单 |

### 57.17.12 测试决策流程图

```mermaid
flowchart TB
    Start["Need to test code"] --> Q1{"Does it need<br>a real device?"}
    Q1 --> |"No"| Q2{"Java/Kotlin or<br>C/C++?"}
    Q1 --> |"Yes"| Q3{"UI testing<br>needed?"}

    Q2 --> |"Java"| Q4{"Framework APIs<br>needed?"}
    Q2 --> |"C/C++"| CCHost["cc_test_host"]

    Q4 --> |"Yes, high fidelity"| Raven["android_ravenwood_test"]
    Q4 --> |"Yes, broad coverage"| Robo["android_robolectric_test"]
    Q4 --> |"No"| JTH["java_test_host"]

    Q3 --> |"Within app"| Espresso["Espresso<br>(android_test)"]
    Q3 --> |"Cross app"| UIAuto["UIAutomator<br>(android_test)"]
    Q3 --> |"Transitions"| Flicker["Flicker<br>(platform_testing)"]
    Q3 --> |"No"| Q5{"Compliance<br>test?"}

    Q5 --> |"API contract"| CTS_T["CTS module<br>(android_test)"]
    Q5 --> |"HAL/vendor"| VTS_T["VTS module<br>(cc_test)"]
    Q5 --> |"No"| DeviceTest["android_test /<br>cc_test"]

    style Raven fill:#c8e6c9
    style Robo fill:#c8e6c9
    style CCHost fill:#c8e6c9
    style JTH fill:#c8e6c9
```

### 57.17.13 端到端工作流：从代码变更到测试执行

本节追踪从开发者进行代码变更到 CI 中执行测试的完整路径。

```mermaid
sequenceDiagram
    participant Dev as Developer
    participant Repo as Code Repository
    participant CI as CI System
    participant TM as TEST_MAPPING Parser
    participant Soong as Soong Build System
    participant TF as TradeFederation
    participant Device as Test Device

    Dev->>Repo: Upload CL (code change)
    CI->>Repo: Detect changed files
    CI->>TM: Walk directory tree for TEST_MAPPING
    TM-->>CI: List of presubmit tests
    CI->>Soong: Build test modules + dependencies
    Soong->>Soong: Compile, link, generate TF configs
    Soong-->>CI: Test APKs, binaries, configs
    CI->>TF: Create invocation with test plan
    TF->>TF: CommandScheduler.addCommand()
    TF->>TF: Allocate device(s)
    TF->>Device: Prepare (flash, install, configure)
    loop For each test module
        TF->>Device: Execute tests
        Device-->>TF: Results
    end
    TF->>TF: Aggregate results, apply retry
    TF-->>CI: Pass/Fail report
    CI-->>Dev: Presubmit result
    alt All tests pass
        CI->>Repo: Allow merge
    else Tests fail
        CI->>Dev: Block merge, show failures
    end
```

**步骤 1：变更检测**
CI 系统识别出 CL 中哪些文件发生了变化，并通过目录向上查找将其映射到 TEST_MAPPING 文件。

**步骤 2：测试选择**
解析 TEST_MAPPING 文件，收集 `presubmit` 组的测试。将 `file_patterns` 与变更的文件进行匹配，以限定测试范围。

**步骤 3：构建**
Soong 编译所需的测试模块及其所有依赖项。它会为每个测试模块自动生成 TradeFed XML 配置。

**步骤 4：执行**
TradeFederation 接收测试计划并执行：

- 从设备池中分配设备
- 运行目标准备器（安装 APK、推送文件等）
- 执行每个测试模块
- 通过 ITestInvocationListener 收集结果
- 对失败的测试应用重试逻辑

**步骤 5：报告**
汇总结果并报告给 CI 系统，由 CI 系统更新 CL 状态。

### 57.17.14 性能优化技巧

1. **最小化构建目标**：使用 `--build-output brief` 配合 atest 减少构建输出噪音
2. **使用 --host**：对于仅主机端的测试，始终添加 `--host` 以跳过设备设置
3. **利用缓存**：atest 会缓存测试发现结果；除非必要，否则避免使用 `--clear-cache`
4. **并行分片**：对于跨多个设备的大型测试套件，使用 `--sharding N`
5. **增量测试**：使用 `atest --test-mapping` 只运行与你的变更相关的测试
6. **跳过安装**：在迭代测试代码变更时（初次构建后），使用 `--steps test` 跳过构建和安装步骤
## 摘要

Android 的测试基础设施是一个全面的生态系统，覆盖从内核到 UI 的整个技术栈，支持数百家制造商生产的数十亿台设备。本章的关键要点如下：

1. **TradeFederation** 是统一所有测试执行的核心测试框架。其可插拔的 preparers（准备器）、runners（运行器）和 reporters（报告器）架构支持平台中的每种测试类型。

2. **构建系统** 提供专用的模块类型（`cc_test`、`android_test`、`rust_test` 等），这些模块类型会自动生成 TradeFed 配置、管理依赖关系并正确安装测试。

3. **TEST_MAPPING** 将代码变更与测试执行连接起来，无需手动配置即可实现有针对性的提交流前测试。

4. **主机端测试**（Ravenwood、Robolectric、主机端 GTest）通过消除设备依赖提供快速反馈循环。新代码应尽可能优先使用主机端测试。

5. **合规性测试套件**（CTS、VTS、MTS）强制执行契约，使 Android 生态系统能够在不同硬件上正常运行。

6. **模糊测试** 是一等公民，构建系统支持 `cc_fuzz`、`rust_fuzz` 和 `java_fuzz` 目标，这些目标与 LLVM sanitizers（消毒剂）集成，以实现全面的漏洞发现。

7. **atest** 弥合了开发者与测试基础设施之间的差距，提供一个简单的 CLI，可处理树中任何测试的构建、安装和运行。

对于任何 AOSP 模块，最佳测试策略遵循金字塔原则：最大化快速的主机端单元测试，为需要真实硬件的行为添加有针对性的设备集成测试，并确保您的组件符合相关测试套件。

### 测试基础设施组件图

```mermaid
graph TB
    subgraph BuildSystem["Build System (Soong)"]
        CCTest["cc_test / cc_test_host"]
        AndroidTest["android_test"]
        RustTest["rust_test"]
        PythonTest["python_test_host"]
        RavenTest["android_ravenwood_test"]
        RoboTest["android_robolectric_test"]
        CCFuzz["cc_fuzz"]
        Autogen["tradefed/autogen.go<br>Auto-gen XML config"]
    end

    subgraph Harness["Test Harness (TradeFed)"]
        Scheduler["CommandScheduler"]
        Invocation["TestInvocation"]
        Sharding["ShardHelper"]
        Retry["BaseRetryDecision"]
        Runners["Test Runners<br>(GTest, JUnit, Python, ...)"]
        Preparers["Target Preparers"]
        Reporters["Result Reporters"]
    end

    subgraph Discovery["Test Discovery"]
        TestMapping["TEST_MAPPING"]
        Atest["atest"]
        Finders["Test Finders<br>(Module, Cache, TF, Suite)"]
    end

    subgraph Suites["Compliance Suites"]
        CTS_S["CTS"]
        VTS_S["VTS"]
        MTS_S["MTS"]
        STS_S["STS"]
    end

    subgraph Frameworks["Test Frameworks"]
        GTest_F["GoogleTest (C++)"]
        JUnit_F["JUnit 4/5 (Java)"]
        Mockito_F["Mockito + Dexmaker"]
        Espresso_F["Espresso (UI)"]
        UIA_F["UIAutomator"]
        Flicker_F["Flicker"]
        Screenshot_F["Screenshot Testing"]
        Robolectric_F["Robolectric (Shadows)"]
        Ravenwood_F["Ravenwood (Host JVM)"]
        Fuzzing_F["libFuzzer / AFL / Jazzer"]
    end

    subgraph Coverage["Coverage"]
        JaCoCo_C["JaCoCo (Java)"]
        LLVM_C["LLVM Coverage (C++)"]
    end

    BuildSystem --> Autogen
    Autogen --> Harness
    Discovery --> Harness
    Harness --> Frameworks
    Harness --> Suites
    Frameworks --> Coverage
```

### 快速参考：模块类型选择

| 我想测试…… | 语言 | 模块类型 | 需要设备？ |
|-------------------|----------|-------------|---------------|
| 纯逻辑/数据结构 | Java/Kotlin | `android_ravenwood_test` | 否 |
| Activity/Fragment 行为 | Java/Kotlin | `android_robolectric_test` | 否 |
| 公共 SDK API 契约 | Java/Kotlin | `android_test` (CTS) | 是 |
| 应用 UI 行为 | Java/Kotlin | `android_test` + Espresso | 是 |
| 跨应用/系统 UI | Java/Kotlin | `android_test` + UIAutomator | 是 |
| 原生库逻辑 | C/C++ | `cc_test_host` | 否 |
| 原生系统行为 | C/C++ | `cc_test` | 是 |
| HAL 实现 | C/C++ | `cc_test` (VTS) | 是 |
| Rust 库 | Rust | `rust_test` | 取决于情况 |
| Python 自动化 | Python | `python_test_host` | 否 |
| 安全模糊测试 | C/C++ | `cc_fuzz` | 否（主机端） |
| 安全模糊测试 | Rust | `rust_fuzz` | 否（主机端） |
| 安全模糊测试 | Java | `java_fuzz` | 否（主机端） |
| 主机驱动的设备测试 | Java | `java_test_host` | 是（远程） |
| 性能基准测试 | C/C++ | `cc_benchmark` | 是 |
| 窗口转换 | Java | Flicker 库 | 是 |
| 视觉回归 | Java | Screenshot 库 | 是 |

---

### 引用的关键源文件

| 文件 | 章节 |
|------|---------|
| `tools/tradefederation/core/src/com/android/tradefed/` | 57.2 |
| `tools/tradefederation/core/src/com/android/tradefed/invoker/TestInvocation.java` | 57.2.2 |
| `tools/tradefederation/core/src/com/android/tradefed/invoker/shard/ShardHelper.java` | 57.2.4 |
| `tools/tradefederation/core/src/com/android/tradefed/command/CommandScheduler.java` | 57.2.2 |
| `tools/tradefederation/core/src/com/android/tradefed/retry/BaseRetryDecision.java` | 57.2.5 |
| `tools/asuite/atest/atest_main.py` | 57.3 |
| `tools/asuite/atest/test_finders/` | 57.3.3 |
| `system/libbase/TEST_MAPPING` | 57.4.2 |
| `frameworks/base/TEST_MAPPING` | 57.4.2 |
| `build/soong/cc/test.go` | 57.5.3, 57.10 |
| `build/soong/rust/test.go` | 57.5.5 |
| `build/soong/python/test.go` | 57.5.6 |
| `build/soong/tradefed/autogen.go` | 57.5.8 |
| `cts/` | 57.6 |
| `cts/apps/CtsVerifier/` | 57.6.4 |
| `test/vts/` | 57.7 |
| `test/vts-testcase/` | 57.7.2 |
| `build/soong/java/ravenwood.go` | 57.8 |
| `build/soong/java/robolectric.go` | 57.9 |
| `external/robolectric/` | 57.9 |
| `external/googletest/` | 57.10 |
| `build/soong/cc/fuzz.go` | 57.13.2 |
| `build/soong/fuzz/fuzz_common.go` | 57.13.3 |
| `build/soong/java/jacoco.go` | 57.14 |
| `external/jacoco/` | 57.14 |
| `external/mockito/` | 57.12.1 |
| `external/dexmaker/` | 57.12.3 |
| `platform_testing/libraries/` | 57.15 |
| `platform_testing/libraries/flicker/` | 57.11.5 |
| `platform_testing/libraries/screenshot/` | 57.11.6 |
| `platform_testing/libraries/systemui-tapl/` | 57.11.4 |