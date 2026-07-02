# 第59章：架构支持

Android 运行的处理器架构种类比任何其他主流操作系统都更广泛。从入门级手机中的低功耗 ARM Cortex-A7 芯片，到旗舰设备中的高性能 Cortex-X4 核心，从 Chromebook 和模拟器中的 Intel x86，到新兴的 RISC-V 生态系统，AOSP 构建系统必须为每个目标生成正确且经过优化的代码。本章将详细追溯架构支持的工作原理——从选择编译器标志的 Soong 工具链定义，到针对单个 CPU 核心手工调优的 bionic libc 汇编例程，再到连接托管 Java 代码与原生硬件的 ART 运行时入口点。

理解这一机制对几类受众都很重要。设备启动工程师需要添加一个新的 `BoardConfig.mk`，在其中声明正确的 `TARGET_ARCH` 和 `TARGET_CPU_VARIANT`。性能工程师需要了解特定架构的热路径所在位置，以便对其进行调优或替换。从事构建系统工作的平台开发者需要理解 Soong 的 `Toolchain` 接口的分层设计、其架构变体，以及允许单个 `Android.bp` 模块同时生成 32 位和 64 位二进制文件的多库（multilib）机制。

---
## 59.1 支持的架构（Supported Architectures）

AOSP 官方支持五种 CPU 架构（CPU architectures），每种架构都映射到特定的 Soong `ArchType` 和 Clang 目标三元组（Clang target triple）。这五种架构通过 `build/soong/cc/config/` 下文件中的 `registerToolchainFactory()` 调用进行注册：

| 架构（Architecture） | Soong ArchType | Clang 三元组（Clang Triple） | 设备配置文件（Device Config File） | 位数（Bits） |
|---|---|---|---|---|
| ARM (32-bit) | `android.Arm` | `armv7a-linux-androideabi` | `arm_device.go` | 32 |
| ARM64 | `android.Arm64` | `aarch64-linux-android` | `arm64_device.go` | 64 |
| x86 (32-bit) | `android.X86` | `i686-linux-android` | `x86_device.go` | 32 |
| x86_64 | `android.X86_64` | `x86_64-linux-android` | `x86_64_device.go` | 64 |
| RISC-V 64 | `android.Riscv64` | `riscv64-linux-android` | `riscv64_device.go` | 64 |

每种架构在 `build/soong/cc/config/` 下都有一个对应的 `*_device.go` 文件，用于定义特定于架构的编译器标志、CPU 变体（CPU variant）调优和链接器标志。这五个文件加上共享的 `global.go`、`toolchain.go`、`clang.go` 和 `bionic.go`，构成了 AOSP 交叉编译基础设施的基础。

### 59.1.1 架构注册流程（Architecture Registration Flow）

每种架构都在 Go 包初始化期间向构建系统注册自身。所有五种架构的模式相同。以下是 `arm64_device.go` 中的注册代码：

```go
// build/soong/cc/config/arm64_device.go
func init() {
    registerToolchainFactory(android.Android, android.Arm64, arm64ToolchainFactory)
}
```

以及来自 `riscv64_device.go` 的相应注册：

```go
// build/soong/cc/config/riscv64_device.go
func init() {
    registerToolchainFactory(android.Android, android.Riscv64, riscv64ToolchainFactory)
}
```

`toolchain.go` 中的 `registerToolchainFactory` 函数将这些工厂函数存储在一个映射中，该映射由操作系统类型、架构类型以及一个布尔值（用于选择普通工具链还是轻量级故障隔离（LFI）工具链，参见第 59.9 节）索引。并行的 `registerLFIToolchainFactory` 填充 `true` 槽位：

```go
// build/soong/cc/config/toolchain.go
var toolchainFactories = make(map[android.OsType]map[android.ArchType]map[bool]toolchainFactory)

func registerToolchainFactory(os android.OsType, arch android.ArchType, factory toolchainFactory) {
    makeToolchainMap(os, arch)
    toolchainFactories[os][arch][false] = factory
}

func registerLFIToolchainFactory(os android.OsType, arch android.ArchType, factory toolchainFactory) {
    makeToolchainMap(os, arch)
    toolchainFactories[os][arch][true] = factory
}
```

当 Soong 需要为给定的操作系统和架构编译模块时，它会查找工厂函数（传递目标是否为 LFI 变体），并使用目标 `Arch` 结构体调用它。工厂返回一个 `Toolchain` 实现，提供所有需要的标志：

```go
// build/soong/cc/config/toolchain.go
func findToolchain(os android.OsType, arch android.Arch, lfi bool) (Toolchain, error) {
    factory := toolchainFactories[os][arch.ArchType][lfi]
    if factory == nil {
        return nil, fmt.Errorf("Toolchain not found for os: %q, arch %q, lfi: %t", os.String(), arch.String(), lfi)
    }
    return factory(arch), nil
}
```

```mermaid
graph TD
    A["Module: Android.bp"] --> B["Soong Architecture Mutator"]
    B --> C{"Target Architecture?"}
    C -->|arm| D["armToolchainFactory()"]
    C -->|arm64| E["arm64ToolchainFactory()"]
    C -->|x86| F["x86ToolchainFactory()"]
    C -->|x86_64| G["x86_64ToolchainFactory()"]
    C -->|riscv64| H["riscv64ToolchainFactory()"]
    D --> I["toolchainArm<br/>ClangTriple: armv7a-linux-androideabi<br/>Cflags + Ldflags"]
    E --> J["toolchainArm64<br/>ClangTriple: aarch64-linux-android<br/>Cflags + Ldflags"]
    F --> K["toolchainX86<br/>ClangTriple: i686-linux-android<br/>Cflags + Ldflags"]
    G --> L["toolchainX86_64<br/>ClangTriple: x86_64-linux-android<br/>Cflags + Ldflags"]
    H --> M["toolchainRiscv64<br/>ClangTriple: riscv64-linux-android<br/>Cflags + Ldflags"]
    I --> N["Clang Invocation"]
    J --> N
    K --> N
    L --> N
    M --> N
```

### 59.1.2 工具链接口（The Toolchain Interface）

所有特定于架构的工具链都实现了定义在 `build/soong/cc/config/toolchain.go` 中的 `Toolchain` 接口。这是让 Soong 编译 C/C++ 代码而无需硬编码任何架构细节的核心抽象：

```go
// build/soong/cc/config/toolchain.go
type Toolchain interface {
    Name() string
    IncludeFlags() string
    ClangTriple() string
    ToolchainCflags() string
    ToolchainLdflags() FlagsWithDeps
    Asflags() string
    Cflags() string
    Cppflags() string
    Ldflags(ctx ToolchainFlagsContext) FlagsWithDeps
    InstructionSetFlags(string) (string, error)
    ndkTriple() string
    YasmFlags() string
    Is64Bit() bool
    ShlibSuffix() string
    ExecutableSuffix() string
    LibclangRuntimeLibraryArch() string
    AvailableLibraries() []string
    CrtBeginStaticBinary() []string
    CrtBeginSharedBinary() []string
    CrtBeginSharedLibrary() []string
    CrtEndStaticBinary() []string
    CrtEndSharedBinary() []string
    CrtEndSharedLibrary() []string
    CrtPadSegmentSharedLibrary() []string
    DefaultSharedLibraries() []string
    Bionic() bool
    Glibc() bool
    Musl() bool
    Lfi() bool
}
```

该接口分为几个逻辑组：

**标识（Identity）**：`Name()` 和 `ClangTriple()` 标识目标。`Name()` 返回简短的标识符，如 `"arm64"` 或 `"x86"`。`ClangTriple()` 返回完整的 Clang 目标三元组，用于 `--target=` 标志。

**编译标志（Compilation flags）**：`Cflags()`、`Cppflags()`、`ToolchainCflags()` 和 `Asflags()` 提供在多个级别传递给编译器的标志。`ToolchainCflags()` 包含特定于架构变体和 CPU 变体的标志，这些标志叠加在基础 `Cflags()` 之上。

**链接（Linking）**：`Ldflags()`、`ToolchainLdflags()` 以及 CRT（C 运行时）方法控制二进制的链接方式。两者现在都返回 `FlagsWithDeps` 结构体，而不是裸字符串，并且 `Ldflags()` 接受 `ToolchainFlagsContext`，以便工具链在计算链接标志时可以注册 Ninja 伪规则（phony rules）或全局路径。每个基于 bionic 的工具链都使用 CRT 对象，如 `crtbegin_dynamic` 和 `crtend_android`。

**平台（Platform）**：`Bionic()`、`Glibc()` 和 `Musl()` 指示工具链链接的 C 库。`Lfi()` 报告这是否是一个轻量级故障隔离工具链（在第 59.9 节中介绍），对于普通的 bionic 工具链默认为 `false`。

基础类型 `toolchain64Bit` 和 `toolchain32Bit` 提供了 `Is64Bit()` 方法，而 `toolchainBionic` 提供了 Android 特定的 CRT 对象和默认共享库：

```go
// build/soong/cc/config/bionic.go
type toolchainBionic struct {
    toolchainBase
}

var (
    bionicDefaultSharedLibraries = []string{"libc", "libm", "libdl"}

    bionicCrtBeginStaticBinary, bionicCrtEndStaticBinary   = []string{"crtbegin_static"}, []string{"crtend_android"}
    bionicCrtBeginSharedBinary, bionicCrtEndSharedBinary   = []string{"crtbegin_dynamic"}, []string{"crtend_android"}
    bionicCrtBeginSharedLibrary, bionicCrtEndSharedLibrary = []string{"crtbegin_so"}, []string{"crtend_so"}
    bionicCrtPadSegmentSharedLibrary                       = []string{"crt_pad_segment"}
)
```

### 59.1.3 架构结构体（The Arch Struct）

Soong 使用来自 `build/soong/android/arch.go` 的 `Arch` 结构体表示目标架构。该结构体携带选择正确工具链、编译器标志和源文件所需的所有信息：

```go
// build/soong/android/arch.go
type Arch struct {
    ArchType    ArchType
    ArchVariant string
    CpuVariant  string
    Abi         []string
    ArchFeatures []string
}
```

每个字段都有特定作用：

- **`ArchType`**：`Arm`、`Arm64`、`X86`、`X86_64` 或 `Riscv64` 之一。决定使用哪个工具链工厂。

- **`ArchVariant`**：ISA 版本，例如 `"armv8-2a"` 或 `"haswell"`。映射为 `-march=` 标志。

- **`CpuVariant`**：特定的 CPU 微架构（micro-architecture），例如 `"cortex-a55"` 或 `"kryo385"`。映射为 `-mcpu=` 标志。

- **`Abi`**：支持的应用程序二进制接口（ABI）列表，例如 `["arm64-v8a"]` 或 `["armeabi-v7a", "armeabi"]`。

- **`ArchFeatures`**：可选的硬件特性，如 `"branchprot"` 或 `"sse4_2"`。

`ArchType` 本身定义为一个简单的结构体，包含名称和多库（multilib）分类：

```go
// build/soong/android/arch.go
type ArchType struct {
    Name     string   // "arm", "arm64", "x86", "x86_64", or "riscv64"
    Field    string   // Property field name, e.g., "Arm64"
    Multilib string   // "lib32" or "lib64"
}
```

这五种架构类型作为包级变量注册：

```go
// build/soong/android/arch.go
Arm     = newArch("arm", "lib32")
Arm64   = newArch("arm64", "lib64")
Riscv64 = newArch("riscv64", "lib64")
X86     = newArch("x86", "lib32")
X86_64  = newArch("x86_64", "lib64")
```

当 `BoardConfig.mk` 声明 `TARGET_ARCH := arm64` 和 `TARGET_ARCH_VARIANT := armv8-2a-dotprod` 时，Soong 会构造一个 `Arch` 结构体，其中 `ArchType=Arm64`、`ArchVariant="armv8-2a-dotprod"`，以及适当的 `CpuVariant` 和 `ArchFeatures`。然后这个结构体被传递给 `arm64ToolchainFactory()`，使用每个字段来选择正确的标志。

```mermaid
graph LR
    A["BoardConfig.mk<br/>TARGET_ARCH = arm64<br/>TARGET_ARCH_VARIANT = armv8-2a-dotprod<br/>TARGET_CPU_VARIANT = cortex-a76"] --> B["Arch struct"]
    B --> C["ArchType = Arm64"]
    B --> D["ArchVariant = armv8-2a-dotprod"]
    B --> E["CpuVariant = cortex-a76"]
    B --> F["ArchFeatures = []"]
    C --> G["arm64ToolchainFactory()"]
    D --> G
    E --> G
    F --> G
    G --> H["toolchainArm64<br/>Cflags: -march=armv8.2-a+dotprod -mcpu=cortex-a55"]
```

### 59.1.4 工具链中的架构层次结构（Architecture Hierarchy in the Toolchain）

每种架构工具链通过 Go 结构体嵌入（struct embedding）从三个层次组合而成：

```mermaid
classDiagram
    class toolchainBase {
        +InstructionSetFlags()
        +ToolchainCflags()
        +ToolchainLdflags()
        +Asflags()
        +YasmFlags()
    }
    class toolchainBionic {
        +Bionic() bool
        +DefaultSharedLibraries()
        +CrtBeginStaticBinary()
        +CrtEndStaticBinary()
        +ShlibSuffix() string
    }
    class toolchain64Bit {
        +Is64Bit() bool
    }
    class toolchain32Bit {
        +Is64Bit() bool
    }
    class toolchainArm64 {
        +Name() string
        +ClangTriple() string
        +Cflags() string
        +Ldflags() string
        +ToolchainCflags() string
    }
    class toolchainArm {
        +Name() string
        +ClangTriple() string
        +Cflags() string
        +Ldflags() string
        +InstructionSetFlags()
    }
    class toolchainX86_64 {
        +Name() string
        +ClangTriple() string
        +Cflags() string
        +Ldflags() string
        +YasmFlags() string
    }
    class toolchainRiscv64 {
        +Name() string
        +ClangTriple() string
        +Cflags() string
        +Ldflags() string
    }

    toolchainBase <|-- toolchainBionic
    toolchainBionic <|-- toolchainArm64
    toolchainBionic <|-- toolchainArm
    toolchainBionic <|-- toolchainX86_64
    toolchainBionic <|-- toolchainRiscv64
    toolchain64Bit <|-- toolchainArm64
    toolchain64Bit <|-- toolchainX86_64
    toolchain64Bit <|-- toolchainRiscv64
    toolchain32Bit <|-- toolchainArm
```

---
## 59.2 ARM64 (AArch64)

ARM64，正式名称为 AArch64，是 Android 设备的主要架构。如今几乎所有手机、平板和可穿戴设备都使用 ARM64 处理器。AOSP 构建系统支持广泛的 ARM64 微架构，从最初的 ARMv8-A 到最新的 ARMv9.4-A 扩展。

**源文件**：`build/soong/cc/config/arm64_device.go`

ARM64 基础标志现在包含堆栈冲突保护（stack-clash protection）以及所有 LP64 架构共享的严格隐式声明检查（strict implicit-declaration check）：

```go
// build/soong/cc/config/arm64_device.go
arm64Cflags = []string{
    // Help catch common 32/66-bit errors.
    // Common to all LP64 architectures.
    "-Werror=implicit-function-declaration",

    // For stack allocations larger than a page, touch each page immediately
    // to ensure we hit the guard page on stack overflow.
    // Common to all LP64 architectures.
    "-fstack-clash-protection",
}
```

`-fstack-clash-protection` 标志可防范一类堆栈溢出攻击：当大型堆栈分配直接跳过保护页面时，编译器会在栈帧增长时探测每个页面，从而确保溢出必然触发错误。同一组两个标志在 `riscv64_device.go` 中也原样出现。

### 59.2.1 架构变体

ARM64 支持十种架构变体，每种对应特定的 `-march=` 编译器标志：

```go
// build/soong/cc/config/arm64_device.go
arm64ArchVariantCflags = map[string][]string{
    "armv8-a":            {"-march=armv8-a"},
    "armv8-a-branchprot": {"-march=armv8-a"},
    "armv8-2a":           {"-march=armv8.2-a"},
    "armv8-2a-dotprod":   {"-march=armv8.2-a+dotprod"},
    "armv8-5a":           {"-march=armv8.5-a"},
    "armv8-7a":           {"-march=armv8.7-a"},
    "armv9-a":            {"-march=armv9-a"},
    "armv9-2a":           {"-march=armv9.2-a"},
    "armv9-3a":           {"-march=armv9.3-a"},
    "armv9-4a":           {"-march=armv9.4-a"},
}
```

每种变体代表一代 ARM 架构规范，并添加了相应特性：

| 变体 | ARM 规范 | 主要新增特性 |
|---|---|---|
| `armv8-a` | ARMv8.0-A | 基础 64 位、NEON、VFPv4、AES、SHA |
| `armv8-a-branchprot` | ARMv8.0-A + PAC/BTI | 分支保护（见下文） |
| `armv8-2a` | ARMv8.2-A | FP16、统计性能分析（statistical profiling） |
| `armv8-2a-dotprod` | ARMv8.2-A + DotProd | 用于机器学习的 INT8 点积 |
| `armv8-5a` | ARMv8.5-A | MTE、BTI、RNG、FRINTTS |
| `armv8-7a` | ARMv8.7-A | 增强版 PAC、带超时的 WFI/WFE |
| `armv9-a` | ARMv9.0-A | SVE2、RME，新一代基础 |
| `armv9-2a` | ARMv9.2-A | SME（可扩展矩阵）、ETE 跟踪 |
| `armv9-3a` | ARMv9.3-A | SME2、扩展 BFloat16 |
| `armv9-4a` | ARMv9.4-A | 最新：SVE2.1、GCS |

`armv8-a-branchprot` 变体值得注意：它使用与普通 `armv8-a` 相同的 `-march=armv8-a` 标志，但构建系统会额外应用 `branchprot` 架构特性，从而添加用于硬件强制控制流完整性（hardware-enforced control flow integrity）的编译器标志。

### 59.2.2 分支保护：PAC 和 BTI

指针身份验证码（Pointer Authentication Codes, PAC）和分支目标识别（Branch Target Identification, BTI）是硬件安全特性，用于防范 ROP（返回导向编程，Return-Oriented Programming）和 JOP（跳转导向编程，Jump-Oriented Programming）等控制流劫持攻击。

当启用 `branchprot` 特性时，AOSP 会应用以下编译器标志：

```go
// build/soong/cc/config/arm64_device.go
arm64ArchFeatureCflags = map[string][]string{
    // When Pointer Authentication Codes (PAC) are available, -fstack-protector is unnecessary.
    "branchprot": {
        "-mbranch-protection=standard",
        "-fno-stack-protector",
    },
}
```

`-mbranch-protection=standard` 标志指示 Clang 执行以下操作：
1. 使用 PAC 指令（`PACIASP` / `AUTIASP`）对返回地址进行签名
2. 在函数入口和分支目标处添加 BTI 着陆垫（landing pad）

故意将 `-fno-stack-protector` 标志与 PAC 搭配使用，因为经过 PAC 签名的返回地址已经能够防范篡改返回地址的堆栈缓冲区溢出——这正是堆栈保护器（stack protector）也同样防御的主要威胁。禁用堆栈保护器可以避免冗余的 canary 检查，从而节省函数入口/出口处的几条指令。

`branchprot` 特性还会驱动相应的链接器标志。一个独立的 `arm64ArchFeatureLdflags` 映射要求链接器在任何输入目标文件缺少 BTI 标记时终止链接，从而防止单个非 BTI 编译单元静默地降低整个二进制的保护级别：

```go
// build/soong/cc/config/arm64_device.go
arm64ArchFeatureLdflags = map[string][]string{
    "branchprot": {
        "-Wl,-z,bti-report=error",
    },
}
```

这使 BTI 成为二进制的全有或全无属性：如果每个目标文件都是 BTI 干净的，则生成的库会被标记为 `GNU_PROPERTY_AARCH64_FEATURE_1_BTI`，内核会以 `PROT_BTI` 映射其可执行页面；但如果任何目标文件未标记，构建将失败，而不会产生静默丢弃保护功能的二进制。

```mermaid
graph LR
    subgraph "Without Branch Protection"
        A1["Function Entry"] --> B1["Push LR to stack"]
        B1 --> C1["Function Body"]
        C1 --> D1["Pop LR from stack"]
        D1 --> E1["RET"]
    end
    subgraph "With PAC + BTI"
        A2["BTI C landing pad"] --> B2["PACIASP sign LR"]
        B2 --> C2["Push signed LR to stack"]
        C2 --> D2["Function Body"]
        D2 --> E2["Pop signed LR from stack"]
        E2 --> F2["AUTIASP verify + unsign LR"]
        F2 --> G2["RET"]
    end
```

在 PAC+BTI 流程中，如果攻击者覆盖了栈上保存的 LR，`AUTIASP` 指令将无法验证损坏的指针，导致异常。BTI 着陆垫确保间接分支只能落在预期目标上。

### 59.2.3 内存标签扩展（MTE）

ARMv8.5-A 引入了内存标签扩展（Memory Tagging Extension, MTE），这是一种硬件特性，用于检测释放后使用（use-after-free）和缓冲区溢出（buffer overflow）等内存安全缺陷。AOSP 在 bionic 层与 MTE 深度集成。

文件 `bionic/libc/arch-arm64/bionic/note_memtag_heap_async.S` 包含一个 ELF note，请求内核为堆分配启用 MTE：

```asm
// bionic/libc/arch-arm64/bionic/note_memtag_heap_async.S
  .section ".note.android.memtag", "a", %note
  .p2align 2
  .long 1f - 0f                 // int32_t namesz
  .long 3f - 2f                 // int32_t descsz
  .long NT_ANDROID_TYPE_MEMTAG  // int32_t type
0:
  .asciz "Android"              // char name[]
1:
  .p2align 2
2:
  .long (NT_MEMTAG_LEVEL_ASYNC | NT_MEMTAG_HEAP) // value
3:
  .p2align 2
```

Bionic 的 ifunc 调度器也使用 MTE 作为选择标准：当硬件支持时，会选择 MTE 感知的实现。来自 `bionic/libc/arch-arm64/ifuncs.cpp`：

```cpp
// bionic/libc/arch-arm64/ifuncs.cpp
DEFINE_IFUNC_FOR(memchr) {
  if (arg->_hwcap2 & HWCAP2_MTE) {
    RETURN_FUNC(memchr_func_t, __memchr_aarch64_mte);
  } else {
    RETURN_FUNC(memchr_func_t, __memchr_aarch64);
  }
}
```

MTE 感知的字符串例程需要特殊处理，因为标签位占用指针的高位。除非代码编写为具有标签感知能力，否则常规的指针运算或基于 SIMD 的比较可能会意外地触及标签位。

### 59.2.4 CPU 变体调优与 big.LITTLE

ARM 的 big.LITTLE（以及后来的 DynamIQ）异构计算架构将高性能「大」核（例如 Cortex-A76）与高效「小」核（例如 Cortex-A55）配对。这带来了调度优化挑战：针对大核流水线编译的代码在小核上可能会停顿。

AOSP 采取务实的方法——针对小核进行代码调优，因为调优后的代码在两种核上都能正确运行（且速度可接受），而针对大核调优的代码在小核上可能会异常缓慢：

```go
// build/soong/cc/config/arm64_device.go
"cortex-a75": []string{
    // Use the cortex-a55 since it is similar to the little
    // core (cortex-a55) and is sensitive to ordering.
    "-mcpu=cortex-a55",
},
"cortex-a76": []string{
    // Use the cortex-a55 since it is similar to the little
    // core (cortex-a55) and is sensitive to ordering.
    "-mcpu=cortex-a55",
},
```

这不是源代码中的错误。注释解释了原因：Cortex-A75（大核）和 Cortex-A76（大核）变体特意使用 `-mcpu=cortex-a55`（小核），因为小核的指令调度「对顺序敏感」——也就是说，小核上调度不当会导致显著的性能下降，而大核的乱序流水线可以补偿非最优的调度。

支持的 ARM64 CPU 变体完整列表：

```go
// build/soong/cc/config/arm64_device.go (condensed)
arm64CpuVariantCflags = map[string][]string{
    "cortex-a53": {"-mcpu=cortex-a53"},
    "cortex-a55": {"-mcpu=cortex-a55"},
    "cortex-a75": {"-mcpu=cortex-a55"},  // Uses little core tuning
    "cortex-a76": {"-mcpu=cortex-a55"},  // Uses little core tuning
    "kryo":       {"-mcpu=kryo"},
    "kryo385":    {"-mcpu=cortex-a53"},  // kryo385 not in clang
    "exynos-m1":  {"-mcpu=exynos-m1"},
    "exynos-m2":  {"-mcpu=exynos-m2"},
}
```

CPU 变体到编译标志的映射通过两级查找完成。首先，变体到变量的映射：

```go
// build/soong/cc/config/arm64_device.go
arm64CpuVariantCflagsVar = map[string]string{
    "cortex-a53": "${config.Arm64CortexA53Cflags}",
    "cortex-a55": "${config.Arm64CortexA55Cflags}",
    "cortex-a72": "${config.Arm64CortexA53Cflags}",
    "cortex-a73": "${config.Arm64CortexA53Cflags}",
    "cortex-a75": "${config.Arm64CortexA55Cflags}",
    "cortex-a76": "${config.Arm64CortexA55Cflags}",
    "kryo":       "${config.Arm64KryoCflags}",
    "kryo385":    "${config.Arm64CortexA53Cflags}",
    "exynos-m1":  "${config.Arm64ExynosM1Cflags}",
    "exynos-m2":  "${config.Arm64ExynosM2Cflags}",
}
```

注意大核（A72、A73、A75、A76）如何全部映射到对应小核的标志（A53 或 A55）。

### 59.2.5 Cortex-A53 勘误规避

Cortex-A53 是历史上部署最广泛的 ARM 内核之一，存在两个值得注意的硬件勘误，AOSP 在链接时进行规避：

```go
// build/soong/cc/config/arm64_device.go
pctx.StaticVariable("Arm64FixCortexA53Ldflags", "-Wl,--fix-cortex-a53-843419")
```

```go
// build/soong/cc/config/arm64_device.go
arm64CpuVariantLdflags = map[string]string{
    "cortex-a53": "${config.Arm64FixCortexA53Ldflags}",
    "cortex-a72": "${config.Arm64FixCortexA53Ldflags}",
    "cortex-a73": "${config.Arm64FixCortexA53Ldflags}",
    "kryo":       "${config.Arm64FixCortexA53Ldflags}",
    "exynos-m1":  "${config.Arm64FixCortexA53Ldflags}",
    "exynos-m2":  "${config.Arm64FixCortexA53Ldflags}",
}
```

**勘误 843419**：当特定序列的 ADRP 指令出现在页面边界附近时，会导致错误执行。链接器标志 `--fix-cortex-a53-843419` 指示 LLD 检测这些有问题的模式并插入 veneer 代码来避免。注意，此修复也应用于 A72、A73、Kryo 和 Exynos 内核，因为它们可能以 big.LITTLE 配置与 A53 小核配对。

### 59.2.6 ARM64 工具链工厂

该工厂将标志组装委托给辅助函数 `arm64ToolchainFlags`，该函数返回工具链 Cflags 和工具链 Ldflags 作为一对。将辅助函数拆分出来，使得 LFI 工具链（第 59.9 节）可以复用完全相同的标志逻辑：

```go
// build/soong/cc/config/arm64_device.go
func arm64ToolchainFactory(arch android.Arch) Toolchain {
    toolchainCflags, toolchainLdflags := arm64ToolchainFlags(arch)
    return &toolchainArm64{
        toolchainCflags:  toolchainCflags,
        toolchainLdflags: toolchainLdflags,
    }
}

func arm64ToolchainFlags(arch android.Arch) (string, string) {
    // Error now rather than having a confusing Ninja error
    if _, ok := arm64ArchVariantCflags[arch.ArchVariant]; !ok {
        panic(fmt.Sprintf("Unknown ARM64 architecture version: %q", arch.ArchVariant))
    }

    toolchainCflags := []string{"${config.Arm64" + arch.ArchVariant + "VariantCflags}"}
    toolchainCflags = append(toolchainCflags,
        variantOrDefault(arm64CpuVariantCflagsVar, arch.CpuVariant))
    for _, feature := range arch.ArchFeatures {
        toolchainCflags = append(toolchainCflags, arm64ArchFeatureCflags[feature]...)
    }

    extraLdflags := []string{"${config.Arm64Ldflags}"}
    extraLdflags = append(extraLdflags,
        variantOrDefault(arm64CpuVariantLdflags, arch.CpuVariant))
    for _, feature := range arch.ArchFeatures {
        extraLdflags = append(extraLdflags, arm64ArchFeatureLdflags[feature]...)
    }
    return strings.Join(toolchainCflags, " "), strings.Join(extraLdflags, " ")
}
```

注意，工具链 Ldflags 现在同时包含每个 CPU 变体的链接器标志（Cortex-A53 勘误修复）和每个特性的链接器标志（`branchprot` 的 BTI 报告标志）；它们携带在工具链的 `toolchainLdflags` 字段中，并通过 `ToolchainLdflags()` 返回（该函数返回 `FlagsWithDeps`）。

标志按以下顺序分层：

```mermaid
graph TB
    A["Global Cflags<br/>(global.go: commonGlobalCflags)"] --> B["Device Cflags<br/>(global.go: deviceGlobalCflags)"]
    B --> C["Architecture Cflags<br/>(arm64_device.go: arm64Cflags)"]
    C --> D["Arch Variant Cflags<br/>e.g., -march=armv8.2-a+dotprod"]
    D --> E["CPU Variant Cflags<br/>e.g., -mcpu=cortex-a55"]
    E --> F["Feature Cflags<br/>e.g., -mbranch-protection=standard"]
    F --> G["Final clang invocation"]
```

### 59.2.7 页面大小配置

ARM64 支持多种页面大小（4KB、16KB、64KB）。链接器标志强制指定最大页面大小，以确保正确的段对齐：

```go
// build/soong/cc/config/arm64_device.go
pctx.VariableFunc("Arm64Ldflags", func(ctx android.PackageVarContext) string {
    maxPageSizeFlag := "-Wl,-z,max-page-size=" + ctx.Config().MaxPageSizeSupported()
    flags := append(arm64Ldflags, maxPageSizeFlag)
    return strings.Join(flags, " ")
})
```

`MaxPageSizeSupported()` 是链接器用于 ELF 段边界的对齐值，在 ARM64 上不再硬编码为 4096。自 Android 17 起，构建系统默认将其设置为 16384（适用于 arm64 和 x86_64 设备），从而使平台二进制文件对齐正确，能够在 16KB 页面内核上加载。第 59.10 节将追溯该默认值以及伴随的 bionic 层宏更改。

基础链接器标志还包括用于安全性的段分离：

```go
// build/soong/cc/config/arm64_device.go
arm64Ldflags = []string{
    // Separate-code is required for XOM
    "-Wl,-z,separate-code",
    "-Wl,-z,separate-loadable-segments",
}
```

这些标志确保代码段、数据段和只读段放置在不同的内存页面中，从而防止意外（或恶意）执行数据或修改代码。其中 `separate-code` 标志是实现仅执行内存（XOM）的关键：将代码与任何包含可读数据的页面分离，意味着能够读取进程内存的攻击者无法读取指令流以构建代码复用载荷。
## 59.3 x86 与 x86_64

x86 架构族在 AOSP 中扮演两个主要角色：作为 Chromebook 和嵌入式设备的「目标（target）」，以及作为 Android 模拟器的原生架构。模拟器历史上通过翻译运行 ARM 映像，但原生 x86/x86_64 映像在开发过程中能提供显著更好的性能。

**源文件**：

- `build/soong/cc/config/x86_device.go`（193 行）
- `build/soong/cc/config/x86_64_device.go`（200 行）

### 59.3.1 x86 架构变体

x86（32位）工具链支持广泛的英特尔微架构：

```go
// build/soong/cc/config/x86_device.go
x86ArchVariantCflags = map[string][]string{
    "": []string{
        "-march=prescott",
    },
    "x86_64": []string{
        "-march=prescott",
    },
    "alderlake": []string{"-march=alderlake"},
    "atom":      []string{"-march=atom"},
    "broadwell": []string{"-march=broadwell"},
    "goldmont":  []string{"-march=goldmont"},
    "goldmont-plus": []string{"-march=goldmont-plus"},
    "goldmont-without-sha-xsaves": []string{
        "-march=goldmont",
        "-mno-sha",
        "-mno-xsaves",
    },
    "haswell":     []string{"-march=core-avx2"},
    "ivybridge":   []string{"-march=core-avx-i"},
    "pantherlake": []string{"-march=pantherlake"},
    "sandybridge": []string{"-march=corei7"},
    "silvermont":  []string{"-march=slm"},
    "skylake":     []string{"-march=skylake"},
    "stoneyridge": []string{"-march=bdver4"},
    "tremont":     []string{"-march=tremont"},
}
```

x86_64 工具链拥有相同的微架构变体集合：

```go
// build/soong/cc/config/x86_64_device.go
x86_64ArchVariantCflags = map[string][]string{
    "": []string{"-march=x86-64"},
    "alderlake":   []string{"-march=alderlake"},
    "broadwell":   []string{"-march=broadwell"},
    "goldmont":    []string{"-march=goldmont"},
    // ... same variants as x86
    "haswell":     []string{"-march=core-avx2"},
    "pantherlake": []string{"-march=pantherlake"},
    "skylake":     []string{"-march=skylake"},
    "tremont":     []string{"-march=tremont"},
}
```

x86 的默认值是 `prescott`（带有 SSE3 的 Pentium 4），而 x86_64 默认使用基线 `x86-64` 指令集。

`pantherlake` 变体是 Android 17 中新增的。Panther Lake 是英特尔继 Lunar Lake 和 Arrow Lake 之后的移动级混合设计，在此处添加它可以让 Soong 为声明 `TARGET_ARCH_VARIANT` 为该值的板卡发出 `-march=pantherlake` 参数。ART 在其 x86 和 x86_64 指令集特性表（`art/runtime/arch/x86/instruction_set_features_x86.cc` 中的 `x86_known_variants`）中识别相同的变体字符串，因此 JIT 和 AOT 编译器可以像静态工具链一样利用 `pantherlake`；关于 ART 如何使用这些特性集，请参见第 18 章。

### 59.3.2 SIMD 指令集：SSE 和 AVX

x86 的 SIMD 格局比 ARM 的 NEON 更加碎片化——x86 没有单一的强制 SIMD 扩展，而是一系列可选的扩展。x86 和 x86_64 工具链都为这些扩展定义了特性标志：

```go
// build/soong/cc/config/x86_64_device.go
x86_64ArchFeatureCflags = map[string][]string{
    "ssse3":  []string{"-mssse3"},
    "sse4":   []string{"-msse4"},
    "sse4_1": []string{"-msse4.1"},
    "sse4_2": []string{"-msse4.2"},

    // Not all cases there is performance gain by enabling -mavx -mavx2
    // flags so these flags are not enabled by default.
    // if there is performance gain in individual library components,
    // the compiler flags can be set in corresponding bp files.
    // "avx":    []string{"-mavx"},
    // "avx2":   []string{"-mavx2"},
    // "avx512": []string{"-mavx512"}

    "popcnt": []string{"-mpopcnt"},
    "aes_ni": []string{"-maes"},
}
```

注意被注释掉的 AVX/AVX2/AVX512 条目。注释解释了原因：AVX 并不总能带来性能提升。事实上，在某些英特尔处理器上，AVX 指令会导致 CPU 降低其时钟频率（"AVX 频率节流"），这对于混合使用 AVX 和非 AVX 指令的代码反而可能损害性能。个别库在确认 AVX 有帮助时，可以通过其 `Android.bp` 文件选择启用 AVX。

### 59.3.3 x86 专用的编译器标志

32 位 x86 工具链有几个独特的需求：

```go
// build/soong/cc/config/x86_device.go
x86Cflags = []string{
    "-msse3",
    // -mstackrealign is needed to realign stack in native code
    // that could be called from JNI, so that movaps instruction
    // will work on assumed stack aligned local variables.
    "-mstackrealign",
}
```

`-mstackrealign` 标志解决了一个微妙的 ABI 问题。i386 System V ABI 只要求 4 字节的栈对齐，但像 `movaps` 这样的 SSE 指令需要 16 字节对齐。当原生代码通过 JNI（经由 Dalvik/ART 运行时）被调用时，栈可能没有 16 字节对齐，从而导致崩溃。`-mstackrealign` 在函数入口处插入代码以重新对齐栈。

x86 工具链还使用 Yasm 进行汇编：

```go
// build/soong/cc/config/x86_device.go
pctx.StaticVariable("X86YasmFlags", "-f elf32 -m x86")
```

```go
// build/soong/cc/config/x86_64_device.go
pctx.StaticVariable("X86_64YasmFlags", "-f elf64 -m amd64")
```

### 59.3.4 x86 工具链结构

x86 和 x86_64 工具链都共享与 ARM64 相同的模式：

```go
// build/soong/cc/config/x86_device.go
type toolchainX86 struct {
    toolchainBionic
    toolchain32Bit
    toolchainCflags string
}
```

```go
// build/soong/cc/config/x86_64_device.go
type toolchainX86_64 struct {
    toolchainBionic
    toolchain64Bit
    toolchainCflags string
}
```

与 ARM64 的关键区别在于显式的 `-m32`/`-m64` 工具链标志，它们控制代码生成模型：

```go
// build/soong/cc/config/x86_device.go
pctx.StaticVariable("X86ToolchainCflags", "-m32")
pctx.StaticVariable("X86ToolchainLdflags", "-m32")
```

```go
// build/soong/cc/config/x86_64_device.go
pctx.StaticVariable("X86_64ToolchainCflags", "-m64")
pctx.StaticVariable("X86_64ToolchainLdflags", "-m64")
```

### 59.3.5 用于 ARM 兼容性的原生桥接

x86/x86_64 Android 设备面临一个兼容性挑战：绝大多数 Android NDK 应用是为 ARM 编译的。为了运行这些应用，AOSP 包含了原生桥接基础设施，它提供透明的二进制翻译。

原生桥接机制定义在 `frameworks/libs/binary_translation/native_bridge/native_bridge.h` 中，该文件声明了 `NativeBridgeCallbacks` 接口：

```cpp
// frameworks/libs/binary_translation/native_bridge/native_bridge.h
struct NativeBridgeCallbacks {
  uint32_t version;

  bool (*initialize)(const NativeBridgeRuntimeCallbacks* runtime_cbs,
                     const char* private_dir,
                     const char* instruction_set);

  void* (*loadLibrary)(const char* libpath, int flag);

  // Get a native bridge trampoline for specified native method.
  // The trampoline has same signature as the native method.
  ...
};
```

原生桥接通过拦截库加载来工作：当 ART 的类加载器遇到为异种架构编译的原生库时，它会委托给原生桥接实现，由后者翻译异种代码。

存在三种实现：

- **Berberis**（开源的，位于 `frameworks/libs/binary_translation/`）—— Google 用于将 RISC-V 翻译为 x86_64 的参考实现
- **Houdini**（专有的，来自英特尔）—— 将 ARM/ARM64 翻译为 x86/x86_64
- **DigitalisX64**（开源的，<https://github.com/DigitalisX64>）—— 基于 Berberis 构建的社区实现，用于支持 ARM64 到 x86_64

模拟器使用不同的策略：它在基于 QEMU 的全系统模拟下运行 ARM 系统映像，并配合硬件加速虚拟化，因此在典型的模拟器工作流中不涉及原生桥接。

```mermaid
graph TD
    A["App with ARM native library"] --> B["ART loads .so"]
    B --> C{"Architecture match?"}
    C -->|Yes| D["Direct dlopen()"]
    C -->|No| E["Native Bridge intercepts"]
    E --> F["NativeBridgeCallbacks.loadLibrary()"]
    F --> G["Translation Engine<br/>(Berberis or Houdini)"]
    G --> H["Translated trampoline functions"]
    H --> I["Execute on host x86/x86_64 CPU"]
```

### 59.3.6 模拟器目标

默认的 x86_64 通用设备配置以模拟器为目标：

```makefile
# device/generic/x86_64/BoardConfig.mk
TARGET_CPU_ABI := x86_64
TARGET_ARCH := x86_64
TARGET_ARCH_VARIANT := x86_64

TARGET_2ND_CPU_ABI := x86
TARGET_2ND_ARCH := x86
TARGET_2ND_ARCH_VARIANT := x86_64
```

`goldmont-without-sha-xsaves` 变体值得特别提及：它以英特尔 Goldmont（Apollo Lake）处理器为目标，但禁用了 SHA 和 XSAVES 指令。这是因为某些 Chromebook 和嵌入式设备使用了基于 Goldmont 的处理器，而这些处理器并未实现这些可选扩展：

```go
"goldmont-without-sha-xsaves": []string{
    "-march=goldmont",
    "-mno-sha",
    "-mno-xsaves",
},
```

### 59.3.7 ARM 32位：遗留的第二架构

AOSP 中的 ARM 32位支持主要作为 ARM64 设备的第二架构存在，允许遗留的 32位应用运行。ARM 工具链是所有五个架构中最复杂的，因为它支持最广泛的 CPU 变体（从古老的 Cortex-A7 到现代 Cortex-A76 的 32位模式）和两种指令编码（ARM 和 Thumb）。

ARM 工具链结构反映了其 32位性质：

```go
// build/soong/cc/config/arm_device.go
type toolchainArm struct {
    toolchainBionic
    toolchain32Bit
    ldflags         string
    toolchainCflags string
}
```

ARM 工厂函数组装了三层标志：

```go
// build/soong/cc/config/arm_device.go
func armToolchainFactory(arch android.Arch) Toolchain {
    toolchainCflags := make([]string, 2, 3)

    toolchainCflags[0] = "${config.ArmToolchainCflags}"
    toolchainCflags[1] = armArchVariantCflagsVar[arch.ArchVariant]

    toolchainCflags = append(toolchainCflags,
        variantOrDefault(armCpuVariantCflagsVar, arch.CpuVariant))

    return &toolchainArm{
        ldflags:         "${config.ArmLdflags}",
        toolchainCflags: strings.Join(toolchainCflags, " "),
    }
}
```

**层 1** —— `ArmToolchainCflags`：`-msoft-float` 标志，这对所有 ARM 32位 Android 目标都是通用的。

**层 2** —— 架构变体：`armv7-a`、`armv7-a-neon`、`armv8-a` 或 `armv8-2a` 之一，决定了基线 ISA 和 FPU 配置。

**层 3** —— CPU 变体：具体的核心调优，从一个包含 18 种不同变体的映射中选择：

```go
// build/soong/cc/config/arm_device.go
armCpuVariantCflagsVar = map[string]string{
    "":               "${config.ArmGenericCflags}",
    "cortex-a7":      "${config.ArmCortexA7Cflags}",
    "cortex-a8":      "${config.ArmCortexA8Cflags}",
    "cortex-a9":      "${config.ArmGenericCflags}",
    "cortex-a15":     "${config.ArmCortexA15Cflags}",
    "cortex-a32":     "${config.ArmCortexA32Cflags}",
    "cortex-a53":     "${config.ArmCortexA53Cflags}",
    "cortex-a53.a57": "${config.ArmCortexA53Cflags}",
    "cortex-a55":     "${config.ArmCortexA55Cflags}",
    "cortex-a72":     "${config.ArmCortexA53Cflags}",
    "cortex-a73":     "${config.ArmCortexA53Cflags}",
    "cortex-a75":     "${config.ArmCortexA55Cflags}",
    "cortex-a76":     "${config.ArmCortexA55Cflags}",
    "krait":          "${config.ArmKraitCflags}",
    "kryo":           "${config.ArmKryoCflags}",
    "kryo385":        "${config.ArmCortexA53Cflags}",
    "exynos-m1":      "${config.ArmCortexA53Cflags}",
    "exynos-m2":      "${config.ArmCortexA53Cflags}",
}
```

Cortex-A8 勘误工作区也是 ARM 32位特有的：

```go
// build/soong/cc/config/arm_device.go
armFixCortexA8LdFlags   = []string{"-Wl,--fix-cortex-a8"}
armNoFixCortexA8LdFlags = []string{"-Wl,--no-fix-cortex-a8"}
```

Cortex-A8 存在一个硬件缺陷，可能导致在某些分支到分支的顺序中执行不正确。这与 ARM64 工具链中处理的 Cortex-A53 勘误是分开的。

```mermaid
graph TD
    subgraph "ARM 32-bit Toolchain Assembly"
        A["ArmToolchainCflags<br/>-msoft-float"] --> D["Combined Flags"]
        B["Arch Variant<br/>e.g., armv7-a-neon:<br/>-march=armv7-a -mfloat-abi=softfp -mfpu=neon"] --> D
        C["CPU Variant<br/>e.g., cortex-a55:<br/>-mcpu=cortex-a55 -mfpu=neon-fp-armv8 -D__ARM_FEATURE_LPAE=1"] --> D
        D --> E["armToolchainFactory() returns toolchainArm"]
    end
```

### 59.3.8 ARM 32位链接器配置

ARM 32位链接器有其自己的特定标志：

```go
// build/soong/cc/config/arm_device.go
armLdflags = []string{
    "-Wl,-m,armelf",
    "-Wl,-mllvm", "-Wl,-enable-shrink-wrap=false",
}
```

`-Wl,-m,armelf` 标志告诉链接器使用 ARM ELF 格式。`-enable-shrink-wrap=false` 标志禁用了一个导致代码生成错误的 LLVM 优化（追踪为 bug b/322359235）。相同的解决方法出现在编译器和链接器标志中，显示了硬件勘误和编译器错误如何在工具链中产生复杂的解决方法网。
## 59.4 RISC-V 64

RISC-V 是 AOSP 支持的最新架构，于 2022 年首次加入。它是一种开放、免版税的指令集架构（Instruction Set Architecture, ISA），引起了行业的广泛关注。AOSP 的 RISC-V 移植仍在完善中，这从较小的配置文件和针对不完整工具链支持的显式解决方法中可见一斑。

**源文件**：`build/soong/cc/config/riscv64_device.go`

### 59.4.1 基础 ISA 与扩展

RISC-V 配置指定了丰富的扩展集。从 Android 17 开始，基线使用了与 ARM64 相同的 LP64 加固标志（`-Werror=implicit-function-declaration` 和 `-fstack-clash-protection`），并且 ISA 字符串增加了向量位操作扩展：

```go
// build/soong/cc/config/riscv64_device.go
riscv64Cflags = []string{
    // Help catch common 32/66-bit errors.
    // Common to all LP64 architectures.
    "-Werror=implicit-function-declaration",

    // For stack allocations larger than a page, touch each page immediately
    // to ensure we hit the guard page on stack overflow.
    // Common to all LP64 architectures.
    "-fstack-clash-protection",

    // This is already the driver's Android default, but duplicated here (and
    // below) for ease of experimentation with additional extensions.
    "-march=rv64gcv_zba_zbb_zbs_zvbb",
    // TODO: remove when qemu V works (https://gitlab.com/qemu-project/qemu/-/issues/1976)
    // (Note that we'll probably want to wait for berberis to be good enough
    // that most people don't care about qemu's V performance either!)
    "-mno-implicit-float",
}
```

ISA 字符串 `-march=rv64gcv_zba_zbb_zbs_zvbb` 解码如下：

| 组件    | 含义                                                    |
| ------- | ------------------------------------------------------- |
| `rv64`  | 64位基础整数 ISA（RV64I）                               |
| `g`     | "通用" = `IMAFD`（整数、乘法、原子、浮点、双精度浮点） |
| `c`     | 压缩指令（常用操作的16位编码）                          |
| `v`     | 向量扩展（RISC-V V 1.0）                               |
| `zba`   | 地址生成指令（sh1add, sh2add, sh3add）                  |
| `zbb`   | 基本位操作（clz, ctz, cpop, rev8 等）                  |
| `zbs`   | 单比特指令（bset, bclr, binv, bext）                   |
| `zvbb`  | 向量基本位操作（向量 clz/ctz/popcount/rotate）          |

这是一个相当现代的基线——尤其是向量扩展，它支持类似于 ARM 的 NEON 或 Intel 的 SSE 的 SIMD 类操作，但采用可扩展设计，不硬编码向量宽度。Android 17 新增的 `zvbb` 扩展将相同的位操作原语（前导零计数、种群计数、旋转）引入向量寄存器，这对加密和哈希内核很有用。

### 59.4.2 QEMU 与 Berberis 临时解决方法

RISC-V 配置中包含一个揭示生态系统现状的 TODO 注释：

```go
// TODO: remove when qemu V works (https://gitlab.com/qemu-project/qemu/-/issues/1976)
// (Note that we'll probably want to wait for berberis to be good enough
// that most people don't care about qemu's V performance either!)
"-mno-implicit-float",
```

此注释揭示了 RISC-V 开发的实际挑战：QEMU 的向量扩展支持不完整，而 Berberis 二进制翻译器（可用于将 RISC-V 翻译为 x86_64 以进行开发）仍在完善中。`-mno-implicit-float` 标志阻止编译器在非浮点运算（如结构体复制）中自动使用浮点或向量指令，从而绕过了 QEMU V 的错误。

### 59.4.3 最小变体配置

与 ARM64 和 x86 不同，RISC-V 没有 CPU 变体调优：

```go
// build/soong/cc/config/riscv64_device.go
riscv64ArchVariantCflags = map[string][]string{}
riscv64CpuVariantCflags  = map[string][]string{}
```

变体映射为空，工厂函数仅接受默认（空字符串）变体：

```go
// build/soong/cc/config/riscv64_device.go
func riscv64ToolchainFactory(arch android.Arch) Toolchain {
    switch arch.ArchVariant {
    case "":
    default:
        panic(fmt.Sprintf("Unknown Riscv64 architecture version: %q", arch.ArchVariant))
    }
    // ...
}
```

这种简洁性反映了 RISC-V Android 生态系统的当前状态：只有一个目标配置，硬件格局尚未多样化到需要微架构特定调优的程度。

### 59.4.4 RISC-V 链接器配置

RISC-V 链接器标志很直接：

```go
// build/soong/cc/config/riscv64_device.go
riscv64Ldflags = []string{
    // This is already the driver's Android default, but duplicated here (and
    // above) for ease of experimentation with additional extensions.
    "-march=rv64gcv_zba_zbb_zbs_zvbb",
    "-Wl,-z,max-page-size=4096",
}
```

请注意，与 ARM64 和 x86_64 不同，这里硬编码了 4KB 页面大小，而后两者会从可配置的 `MaxPageSizeSupported()`（Android 17 中默认 16KB；参见 59.10 节）获取其最大页面大小。RISC-V Android 目前仅支持 4KB 页面。

### 59.4.5 Berberis 二进制翻译

`frameworks/libs/binary_translation/` 目录包含 Berberis，这是 Google 的开源二进制翻译框架。虽然主要设计用于将客户架构翻译为 x86_64 主机系统，但 Berberis 对 RISC-V 开发具有战略意义：

```
frameworks/libs/binary_translation/
    assembler/        - Code generation backend
    backend/          - Translation engine
    decoder/          - Guest instruction decoder
    guest_abi/        - ABI conversion layer
    guest_loader/     - Library loading and linking
    guest_state/      - CPU state abstraction
    interpreter/      - Interpreted execution fallback
    jni/              - JNI trampoline generation
    native_bridge/    - NativeBridge interface implementation
    android_api/      - Framework API proxies
    lite_translator/  - Lightweight translation path
    heavy_optimizer/  - Full optimization path
```

顶层目录中的 Berberis `enable_riscv64_to_x86_64.mk` 文件揭示了主要的翻译方向：在 x86_64 主机上运行 RISC-V 64 客户代码。这使得开发者可以在 x86_64 工作站上处理 RISC-V Android 镜像。

### 59.4.6 ART RISC-V 特性检测

ART 运行时（Android Runtime）具有完整的 RISC-V 支持，并拥有自己的 ISA 特性跟踪。`Riscv64InstructionSetFeatures` 类以位图形式跟踪扩展：

```cpp
// art/runtime/arch/riscv64/instruction_set_features_riscv64.h
class Riscv64InstructionSetFeatures final : public InstructionSetFeatures {
 public:
  enum {
    kExtGeneric    = (1 << 0),  // G extension covers the basic set IMAFD
    kExtCompressed = (1 << 1),  // C extension adds compressed instructions
    kExtVector     = (1 << 2),  // V extension adds vector instructions
    kExtZba        = (1 << 3),  // Zba adds address generation bit-manipulation instructions
    kExtZbb        = (1 << 4),  // Zbb adds basic bit-manipulation instructions
    kExtZbs        = (1 << 5),  // Zbs adds single-bit bit-manipulation instructions
  };
```

ART 的特性位图跟踪了六种扩展（G、C、V、Zba、Zbb、Zbs）。请注意，尽管 Soong 工具链现在在编译时要求了 `zvbb`（59.4.1 节），但 ART 尚未设置 `zvbb` 位，因此即时编译器（JIT）不依赖它；这是构建工具链领先于 ART 运行时特性模型的一个小例子。

特性方法允许 ART 的 JIT 编译器查询能力：

```cpp
// art/runtime/arch/riscv64/instruction_set_features_riscv64.h
bool HasCompressed() const { return (bits_ & kExtCompressed) != 0; }
bool HasVector() const { return (bits_ & kExtVector) != 0; }
bool HasZba() const { return (bits_ & kExtZba) != 0; }
bool HasZbb() const { return (bits_ & kExtZbb) != 0; }
bool HasZbs() const { return (bits_ & kExtZbs) != 0; }
```

`FromVariant()` 的实现目前仅识别 `"generic"` 变体，并使用完整的基本特性集：

```cpp
// art/runtime/arch/riscv64/instruction_set_features_riscv64.cc
constexpr uint32_t BasicFeatures() {
  return Riscv64InstructionSetFeatures::kExtGeneric |
         Riscv64InstructionSetFeatures::kExtCompressed |
         Riscv64InstructionSetFeatures::kExtVector |
         Riscv64InstructionSetFeatures::kExtZba |
         Riscv64InstructionSetFeatures::kExtZbb |
         Riscv64InstructionSetFeatures::kExtZbs;
}

Riscv64FeaturesUniquePtr Riscv64InstructionSetFeatures::FromVariant(
    const std::string& variant, [[maybe_unused]] std::string* error_msg) {
  if (variant != "generic") {
    LOG(WARNING) << "Unexpected CPU variant for Riscv64 using defaults: " << variant;
  }
  return Riscv64FeaturesUniquePtr(new Riscv64InstructionSetFeatures(BasicFeatures()));
}
```

还实现了从 C 预处理宏进行的特性检测，允许构建系统在编译时检测扩展：

```cpp
// art/runtime/arch/riscv64/instruction_set_features_riscv64.cc
Riscv64FeaturesUniquePtr Riscv64InstructionSetFeatures::FromCppDefines() {
  // Assume kExtGeneric is always present.
  uint32_t bits = kExtGeneric;
#ifdef __riscv_c
  bits |= kExtCompressed;
#endif
#ifdef __riscv_v
  bits |= kExtVector;
#endif
#ifdef __riscv_zba
  bits |= kExtZba;
#endif
#ifdef __riscv_zbb
  bits |= kExtZbb;
#endif
#ifdef __riscv_zbs
  bits |= kExtZbs;
#endif
  return FromBitmap(bits);
}
```

需要注意的是，RISC-V 的 `FromCpuInfo()` 和 `FromHwcap()` 方法尚未实现：

```cpp
// art/runtime/arch/riscv64/instruction_set_features_riscv64.cc
Riscv64FeaturesUniquePtr Riscv64InstructionSetFeatures::FromCpuInfo() {
  UNIMPLEMENTED(WARNING);
  return FromCppDefines();
}

Riscv64FeaturesUniquePtr Riscv64InstructionSetFeatures::FromHwcap() {
  UNIMPLEMENTED(WARNING);
  return FromCppDefines();
}
```

`UNIMPLEMENTED(WARNING)` 调用表明 RISC-V 的运行时硬件检测尚未完成，这是该架构在 AOSP 中处于早期采用状态的另一个标志。

### 59.4.7 比较 RISC-V 和 ARM64 的特性跟踪

ART 中 RISC-V 与 ARM64 特性跟踪的对比揭示了成熟度差距：

| 方面               | ARM64                                     | RISC-V 64                        |
| ------------------ | ----------------------------------------- | -------------------------------- |
| CPU 变体           | 15+ 种已识别                             | 仅 "generic"                     |
| 特性标志           | 7（CRC, LSE, FP16, DotProd, SVE, errata） | 6（G, C, V, Zba, Zbb, Zbs）     |
| FromHwcap()        | 已完全实现                                | UNIMPLEMENTED                    |
| FromCpuInfo()      | 已完全实现                                | UNIMPLEMENTED                    |
| Errata 跟踪        | A53 835769, A53 843419                    | 无                               |
| 运行时验证         | 是（Pixel 3a 解决方法）                  | 否                               |
| SVE 支持           | 已定义但禁用（`kArm64AllowSVE = false`） | 不适用                           |

ARM64 特性头文件显式禁用了 SVE：

```cpp
// art/runtime/arch/arm64/instruction_set_features_arm64.h
// SVE is currently not enabled.
static constexpr bool kArm64AllowSVE = false;
```

这意味着即使 Soong 工具链支持 ARMv9 变体（包括 SVE2），ART 的 JIT 编译器也尚未生成 SVE 指令。这是一个务实的选择——支持 SVE 需要对寄存器分配器和指令选择器进行重大更改。

### 59.4.8 ART ARM64 特性位图

ART 将 ARM64 特性存储为紧凑的位图以便序列化：

```cpp
// art/runtime/arch/arm64/instruction_set_features_arm64.h
enum {
    kA53Bitfield     = 1 << 0,
    kCRCBitField     = 1 << 1,
    kLSEBitField     = 1 << 2,
    kFP16BitField    = 1 << 3,
    kDotProdBitField = 1 << 4,
    kSVEBitField     = 1 << 5,
};
```

私有成员变量跟踪每个特性：

```cpp
// art/runtime/arch/arm64/instruction_set_features_arm64.h
const bool fix_cortex_a53_835769_;
const bool fix_cortex_a53_843419_;
const bool has_crc_;      // optional in ARMv8.0, mandatory in ARMv8.1
const bool has_lse_;      // ARMv8.1 Large System Extensions
const bool has_fp16_;     // ARMv8.2 FP16 extensions
const bool has_dotprod_;  // optional in ARMv8.2, mandatory in ARMv8.4
const bool has_sve_;      // optional in ARMv8.2.
```

JIT 编译器使用这些特性标志来选择指令模式。例如，当 `has_lse_` 为真时，原子操作使用单指令 `LDADD`、`SWPAL` 等，而不是多指令的 LL/SC 循环（`LDAXR` / `STLXR`）。在高竞争场景下，速度可提升 2-3 倍。

### 59.4.9 RISC-V 设备配置

ART 用于 RISC-V 的测试设备揭示了该移植的早期采用性质：

```makefile
# device/generic/art/riscv64/BoardConfig.mk
include device/generic/art/BoardConfigCommon.mk

TARGET_ARCH := riscv64
TARGET_CPU_ABI := riscv64
TARGET_CPU_VARIANT := generic
TARGET_ARCH_VARIANT :=

TARGET_SUPPORTS_64_BIT_APPS := true

# Temporary hack while prebuilt modules are missing riscv64.
ALLOW_MISSING_DEPENDENCIES := true
```

`ALLOW_MISSING_DEPENDENCIES := true` 这一行意义重大——它允许构建继续进行，即使某些预构建模块尚没有 RISC-V 二进制文件。这是 RISC-V 生态系统追赶过程中的临时措施。
## 59.5 多架构构建（Multi-Architecture Builds）

现代 Android 设备通常同时支持多种架构（architecture）。一台 64 位 ARM 设备也能运行 32 位 ARM 代码，x86_64 设备也能运行 x86 代码。AOSP 的构建系统通过「多库（multilib）」机制处理这一需求，即为多种架构构建同一个模块。

### 59.5.1 主架构与次要架构（Primary and Secondary Architectures）

设备配置通过 `TARGET_ARCH` 和 `TARGET_2ND_ARCH` 声明一个主架构（primary architecture）和一个可选的次要架构（secondary architecture）：

```makefile
# device/generic/arm64/BoardConfig.mk
TARGET_ARCH := arm64
TARGET_ARCH_VARIANT := armv8-a
TARGET_CPU_VARIANT := generic
TARGET_CPU_ABI := arm64-v8a

TARGET_2ND_ARCH := arm
TARGET_2ND_ARCH_VARIANT := armv7-a-neon
TARGET_2ND_CPU_VARIANT := cortex-a15
TARGET_2ND_CPU_ABI := armeabi-v7a
TARGET_2ND_CPU_ABI2 := armeabi
```

同样地，对于 x86_64：

```makefile
# device/generic/x86_64/BoardConfig.mk
TARGET_CPU_ABI := x86_64
TARGET_ARCH := x86_64
TARGET_ARCH_VARIANT := x86_64

TARGET_2ND_CPU_ABI := x86
TARGET_2ND_ARCH := x86
TARGET_2ND_ARCH_VARIANT := x86_64
```

```mermaid
graph LR
    subgraph "arm64 Device"
        A1["TARGET_ARCH: arm64<br/>64-bit primary"] --- A2["TARGET_2ND_ARCH: arm<br/>32-bit secondary"]
    end
    subgraph "x86_64 Device"
        B1["TARGET_ARCH: x86_64<br/>64-bit primary"] --- B2["TARGET_2ND_ARCH: x86<br/>32-bit secondary"]
    end
    subgraph "riscv64 Device"
        C1["TARGET_ARCH: riscv64<br/>64-bit only"]
    end
```

RISC-V 目前没有次要架构——它仅支持 64 位。不存在 32 位的 RISC-V Android 移植版本。

### 59.5.2 Zygote 配置

多库选择直接影响 Zygote 进程的启动方式。AOSP 包含多个 Zygote 初始化脚本：

```makefile
# build/make/target/product/core_64_bit.mk
PRODUCT_PACKAGES += init.zygote64.rc init.zygote64_32.rc

# Set the zygote property to select the 64-bit primary, 32-bit secondary script
ifeq ($(ZYGOTE_FORCE_64),true)
PRODUCT_VENDOR_PROPERTIES += ro.zygote=zygote64
else
PRODUCT_VENDOR_PROPERTIES += ro.zygote=zygote64_32
endif

TARGET_SUPPORTS_32_BIT_APPS := true
TARGET_SUPPORTS_64_BIT_APPS := true
```

对于仅 64 位的设备：

```makefile
# build/make/target/product/core_64_bit_only.mk
PRODUCT_PACKAGES += init.zygote64.rc

PRODUCT_VENDOR_PROPERTIES += ro.zygote=zygote64
# A 64-bit-only platform does not have dex2oat32, so make sure dex2oat64 is enabled.
PRODUCT_VENDOR_PROPERTIES += dalvik.vm.dex2oat64.enabled=true

TARGET_SUPPORTS_32_BIT_APPS := false
TARGET_SUPPORTS_64_BIT_APPS := true
TARGET_SUPPORTS_OMX_SERVICE := false
```

### 59.5.3 compile_multilib 属性

在 `Android.bp` 文件中，模块使用 `compile_multilib` 属性来控制为哪些架构进行构建：

```
cc_library {
    name: "libexample",
    compile_multilib: "both",  // Build for both 32 and 64 bit
    srcs: ["example.cpp"],
}
```

有效值由 `build/soong/android/arch.go` 中的 `decodeMultilibTargets()` 函数解析：

```go
// build/soong/android/arch.go
func decodeMultilibTargets(multilib string, targets []Target, prefer32 bool) ([]Target, error) {
    var buildTargets []Target
    switch multilib {
    case "common":
        buildTargets = getCommonTargets(targets)
    case "both":
        if prefer32 {
            buildTargets = append(buildTargets, filterMultilibTargets(targets, "lib32")...)
            buildTargets = append(buildTargets, filterMultilibTargets(targets, "lib64")...)
        } else {
            buildTargets = append(buildTargets, filterMultilibTargets(targets, "lib64")...)
            buildTargets = append(buildTargets, filterMultilibTargets(targets, "lib32")...)
        }
    case "32":
        buildTargets = filterMultilibTargets(targets, "lib32")
    case "64":
        buildTargets = filterMultilibTargets(targets, "lib64")
    case "first":
        if prefer32 {
            buildTargets = FirstTarget(targets, "lib32", "lib64")
        } else {
            buildTargets = FirstTarget(targets, "lib64", "lib32")
        }
    case "first_prefer32":
        buildTargets = FirstTarget(targets, "lib32", "lib64")
    case "prefer32":
        buildTargets = filterMultilibTargets(targets, "lib32")
        if len(buildTargets) == 0 {
            buildTargets = filterMultilibTargets(targets, "lib64")
        }
    // ...
    }
    return buildTargets, nil
}
```

| 值 | 含义 |
|---|---|
| `"both"` | 同时为 32 位和 64 位构建 |
| `"first"` | 仅为主架构构建 |
| `"32"` | 仅为 32 位构建 |
| `"64"` | 仅为 64 位构建 |
| `"prefer32"` | 若可用则构建 32 位，否则构建 64 位 |
| `"first_prefer32"` | 类似于 `first`，但优先选择 32 位 |
| `"common"` | 与架构无关（例如 Java） |

### 59.5.4 Android.bp 中与架构相关的源文件

`Android.bp` 文件中的 `arch:` 块允许模块包含与架构相关的源文件、编译器标志或依赖项：

```
cc_library {
    name: "libexample",
    srcs: ["common.cpp"],
    arch: {
        arm: {
            srcs: ["arm_optimized.S"],
            cflags: ["-DHAS_NEON"],
        },
        arm64: {
            srcs: ["arm64_optimized.S"],
        },
        x86: {
            srcs: ["x86_optimized.S"],
            cflags: ["-DHAS_SSE"],
        },
        x86_64: {
            srcs: ["x86_64_optimized.S"],
        },
        riscv64: {
            srcs: ["riscv64_optimized.S"],
        },
    },
}
```

来自 bionic 的一个实际示例展示了这种模式的规模化应用：

```
// bionic/libc/Android.bp
arch: {
    arm: {
        srcs: [
            "arch-arm/bionic/__aeabi_read_tp.S",
            "arch-arm/bionic/__bionic_clone.S",
            "arch-arm/bionic/__restore.S",
            "arch-arm/bionic/_exit_with_stack_teardown.S",
            "arch-arm/bionic/atomics_arm.c",
            "arch-arm/bionic/setjmp.S",
            "arch-arm/bionic/syscall.S",
            "arch-arm/bionic/vfork.S",

            "arch-arm/cortex-a7/string/memcpy.S",
            "arch-arm/cortex-a7/string/memset.S",
            "arch-arm/cortex-a9/string/memcpy.S",
            "arch-arm/cortex-a15/string/memcpy.S",
            // ... many more CPU-specific string routines
        ],
    },
    arm64: {
        srcs: [
            "arch-arm64/bionic/__bionic_clone.S",
            "arch-arm64/bionic/_exit_with_stack_teardown.S",
            "arch-arm64/bionic/setjmp.S",
            "arch-arm64/bionic/syscall.S",
            "arch-arm64/bionic/vfork.S",
            "arch-arm64/oryon/memcpy-nt.S",
            "arch-arm64/oryon/memset-nt.S",
        ],
    },
    riscv64: {
        srcs: [
            "arch-riscv64/bionic/__bionic_clone.S",
            "arch-riscv64/bionic/_exit_with_stack_teardown.S",
            "arch-riscv64/bionic/setjmp.S",
            "arch-riscv64/bionic/syscall.S",
            "arch-riscv64/bionic/vfork.S",
            "arch-riscv64/string/memchr.S",
            "arch-riscv64/string/memcmp.S",
            "arch-riscv64/string/memcpy.S",
            // ... more RISC-V string routines
        ],
    },
},
```

### 59.5.5 输出目录结构

多库机制将输出放在不同的目录中。32 位次要架构的输出位于 `obj_<arch>`：

```
out/target/product/generic_arm64/
    obj/              # 64-bit (primary) object files
    obj_arm/          # 32-bit (secondary) object files
    system/
        lib64/        # 64-bit shared libraries
        lib/          # 32-bit shared libraries
```

该配置位于 `build/make/core/envsetup.mk` 中：

```makefile
# build/make/core/envsetup.mk
$(TARGET_2ND_ARCH_VAR_PREFIX)TARGET_OUT_INTERMEDIATES := \
    $(PRODUCT_OUT)/obj_$(TARGET_2ND_ARCH)
$(TARGET_2ND_ARCH_VAR_PREFIX)TARGET_OUT_SHARED_LIBRARIES := \
    $(target_out_shared_libraries_base)/lib
```

---
## 59.6 编译器配置（Compiler Configuration）

AOSP 中的编译器配置集中在 `build/soong/cc/config/global.go`（633 行）中，适用于所有架构。该文件定义了通用的编译标志、警告策略、调试设置和 Clang 工具链路径，这些构成了每个原生构建的基线。

### 59.6.1 通用全局 CFLAGS（Common Global CFLAGS）

`commonGlobalCflags` 数组定义了应用于 AOSP 中每个 C/C++ 编译的标签：

```go
// build/soong/cc/config/global.go
commonGlobalCflags = []string{
    "-O2",
    "-Wall",
    "-Wextra",
    "-Wpointer-arith",
    "-Wunguarded-availability",

    // Warnings treated as errors
    "-Werror=bool-operation",
    "-Werror=date-time",          // Nondeterministic builds
    "-Werror=int-conversion",
    "-Werror=multichar",
    "-Werror=pragma-pack",
    "-Werror=sizeof-array-div",
    "-Werror=sizeof-pointer-memaccess",
    "-Werror=string-plus-int",
    "-Werror=unreachable-code-loop-increment",
    // ...

    // Preprocessor defines
    "-DANDROID",
    "-DNDEBUG",
    "-UDEBUG",
    "-D__compiler_offsetof=__builtin_offsetof",
    "-D__ANDROID_UNAVAILABLE_SYMBOLS_ARE_WEAK__",

    // Code generation options
    "-faddrsig",
    "-fdebug-default-version=5",
    "-fcolor-diagnostics",
    "-ffp-contract=off",
    "-fno-exceptions",
    "-fno-strict-aliasing",
    "-fmessage-length=0",
    "-gsimple-template-names",
    "-gz=zstd",
    "-no-canonical-prefixes",
}
```

其中几个值得解释：

**`-O2`**：所有 Android 代码的默认优化级别。不是 `-O3`，因为 `-O3` 启用了激进的优化（如循环展开和函数内联），这些优化会增加代码体积，而移动设备上指令缓存压力会影响电池续航。

**`-DANDROID`**：定义 `ANDROID` 预处理宏，AOSP 和第三方代码中成千上万的 `#ifdef ANDROID` 块会检查此宏。

**`-DNDEBUG`**：在发布版构建中禁用 `assert()`。全局定义是因为即使平台的调试版本通常也不希望在产品代码中出现断言失败。

**`-fno-exceptions`**：全局禁用 C++ 异常。Google C++ 风格指南禁止异常，并且 bionic 的 C++ 支持库（libc++）是在 Android 上不支持异常的情况下构建的。

**`-fno-strict-aliasing`**：禁用基于类型的别名分析优化。虽然这可能改善性能，但注释解释了权衡：「启用它们带来的性能提升目前无法抵消难以复现错误的风险。」

**`-gz=zstd`**：使用 Zstandard 压缩调试信息，显著减少构建输出大小而不损失调试能力。

### 59.6.2 设备特定 CFLAGS（Device-Specific CFLAGS）

仅适用于设备（而非主机）代码的标志：

```go
// build/soong/cc/config/global.go
deviceGlobalCflags = []string{
    "-ffunction-sections",
    "-fdata-sections",
    "-fno-short-enums",
    "-funwind-tables",
    "-Wa,--noexecstack",
    "-D_FORTIFY_SOURCE=3",

    // Add stack canaries on every frame, checked on return.
    // -fstack-clash-protection isn't supported in clang for ILP32,
    // so that's in each of the LP64 architectures' configurations instead.
    "-fstack-protector-strong",

    "-Werror=non-virtual-dtor",
    "-Werror=address",
    "-Werror=sequence-point",
}
```

**`-ffunction-sections` / `-fdata-sections`**：每个函数和数据对象都有自己的 ELF 节（section），使链接器能够通过 `--gc-sections` 丢弃未使用的函数和数据。这对减少移动设备上的二进制体积至关重要。

**`-fstack-protector-strong`**：在具有局部数组或取局部变量地址的函数中插入栈保护金丝雀（stack canaries）。“strong”变体保护的函数比 `-fstack-protector` 多，但比 `-fstack-protector-all` 少，在安全性和性能之间取得平衡。配套标志 `-fstack-clash-protection` 不在此全局列表中，因为 Clang 不支持 32 位（ILP32）ARM；相反，LP64 架构（ARM64、RISC-V 64）在其特定架构的基本 cflags 中添加了该标志，如第 59.2 和 59.4.1 节所示。

**`-D_FORTIFY_SOURCE=3`**：最高级别的编译时和运行时缓冲区溢出检测。级别 3 在第 2 级基本的 `memcpy` / `strcpy` 检查基础上扩展到覆盖更多函数和使用模式。

### 59.6.3 设备链接器标志（Device Linker Flags）

```go
// build/soong/cc/config/global.go
deviceGlobalLdflags = slices.Concat([]string{
    "-Wl,-z,noexecstack",
    "-Wl,-z,relro",
    "-Wl,-z,now",
    "-Wl,--build-id=md5",
    "-Wl,--fatal-warnings",
    "-Wl,--no-undefined-version",
    "-Wl,--exclude-libs,libgcc.a",
    "-Wl,--exclude-libs,libgcc_stripped.a",
    "-Wl,--exclude-libs,libunwind_llvm.a",
    "-Wl,--exclude-libs,libunwind.a",
    "-Wl,--compress-debug-sections=zstd",
}, commonGlobalLdflags)
```

与安全相关的标志：

- **`-Wl,-z,noexecstack`**：将栈标记为不可执行（NX 位）。
- **`-Wl,-z,relro`**：只读重定位（Read-only relocations）——重定位后将全局偏移表（GOT）表项设为只读。
- **`-Wl,-z,now`**：立即绑定（Immediate binding）——在加载时而非延迟地解析所有符号，消除了 GOT 表项可写的窗口期。

这些标志共同构成了针对攻击的纵深防御策略。

设备和主机共享的通用链接器标志：

```go
// build/soong/cc/config/global.go
commonGlobalLdflags = []string{
    "-fuse-ld=lld",
    "-Wl,--icf=safe",
    "-Wl,--no-demangle",
}
```

**`-fuse-ld=lld`**：使用 LLVM 的 LLD 链接器替代 GNU ld。LLD 显著更快，并且是 AOSP 唯一支持的链接器。

**`-Wl,--icf=safe`**：相同代码折叠（Identical Code Folding）——合并具有相同机器码的函数以节省空间。“safe”模式仅折叠其地址从未被取用的函数，避免微妙的错误。

### 59.6.4 不可覆盖标志（Non-Overridable Flags）

某些警告非常重要，即使模块在其 `Android.bp` 中使用 `-Wno-error` 或类似标志也无法禁用：

```go
// build/soong/cc/config/global.go
noOverrideGlobalCflags = []string{
    "-Werror=address-of-temporary",
    "-Werror=dangling",
    "-Werror=format-insufficient-args",
    "-Werror=fortify-source",
    "-Werror=incompatible-function-pointer-types",
    "-Werror=int-in-bool-context",
    "-Werror=int-to-pointer-cast",
    "-Werror=null-dereference",
    "-Werror=return-type",
    "-Werror=xor-used-as-pow",
    // ... plus many temporary compiler upgrade workarounds
}
```

这些标志在*模块自身的 cflags 之后*追加，因此无法被覆盖。这些标志针对关键安全问题：空指针解引用、悬空指针、格式化字符串错误和缓冲区溢出。

### 59.6.5 标志分层模型（The Flag Layering Model）

应用于编译命令的完整标志集是按层组装的：

```mermaid
graph TB
    subgraph "Appended After Module Flags (Cannot Override)"
        G["noOverrideGlobalCflags<br/>-Werror=null-dereference<br/>-Werror=return-type<br/>..."]
    end
    subgraph "Module-Level Flags"
        F["Module cflags from Android.bp"]
    end
    subgraph "Architecture-Specific"
        E["Toolchain Cflags<br/>(arch variant + CPU variant + features)"]
    end
    subgraph "Architecture Base"
        D["Architecture Cflags<br/>(e.g., Arm64Cflags)"]
    end
    subgraph "Device/Host Split"
        C["Device Global Cflags<br/>-ffunction-sections, -fstack-protector-strong, etc."]
    end
    subgraph "Common Global"
        B["Common Global Cflags<br/>-O2, -Wall, -DANDROID, etc."]
    end

    B --> C --> D --> E --> F --> G
```

### 59.6.6 Clang 工具链版本（Clang Toolchain Version）

Global.go 还管理着 Clang 编译器版本：

```go
// build/soong/cc/config/global.go
CStdVersion               = "gnu23"
CppDefaultStdVersion      = "gnu++20"
ExperimentalCStdVersion   = "gnu2y"
ExperimentalCppStdVersion = "gnu++2b"

// prebuilts/clang default settings.
ClangDefaultBase = "prebuilts/clang/host"
// The Clang version used in the trunk branch.
ClangDefaultVersion = "clang-r584948"
```

AOSP 对 C 代码使用 C23（`gnu23`），对 C++ 代码使用 C++20（`gnu++20`）。`gnu` 前缀表示启用 GNU 扩展。主干分支锁定的 Clang 版本已升级到 Android 17 的 `clang-r584948`（之前的 `ClangDefaultShortVersion` 常量已消失；版本通过允许按发布版本覆盖的 getter 函数读取）。默认值仍通过 `prebuilts/clang/host` 解析，并可通过 `LLVM_PREBUILTS_BASE` 及相关环境变量覆盖。C++ 标准版本本身现在可以通过发布版本配置：`CppDefaultStdVersion` 是回退值，而 `ReleaseBuildCppStdVersion()` 允许发布版本配置在不编辑此文件的情况下提升标准。

### 59.6.7 自动变量初始化（Auto Variable Initialization）

一个值得注意的安全特性是自动变量初始化：

```go
// build/soong/cc/config/global.go
if ctx.Config().IsEnvTrue("AUTO_ZERO_INITIALIZE") {
    flags = append(flags, "-ftrivial-auto-var-init=zero")
} else if ctx.Config().IsEnvTrue("AUTO_PATTERN_INITIALIZE") {
    flags = append(flags, "-ftrivial-auto-var-init=pattern")
} else if ctx.Config().IsEnvTrue("AUTO_UNINITIALIZE") {
    flags = append(flags, "-ftrivial-auto-var-init=uninitialized")
} else {
    // Default to zero initialization.
    flags = append(flags, "-ftrivial-auto-var-init=zero")
}
```

默认情况下，所有栈变量都初始化为零。这消除了一整类未初始化变量错误，代价是较小的运行时开销。注释引用了 bug b/131390872，该 bug 追踪了此功能的推广。

### 59.6.8 消毒器运行时库（Sanitizer Runtime Libraries）

`toolchain.go` 文件为所有消毒器运行时库定义了辅助函数：

```go
// build/soong/cc/config/toolchain.go
func AddressSanitizerRuntimeLibrary() string {
    return LibclangRuntimeLibrary("asan")
}
func HWAddressSanitizerRuntimeLibrary() string {
    return LibclangRuntimeLibrary("hwasan")
}
func UndefinedBehaviorSanitizerRuntimeLibrary() string {
    return LibclangRuntimeLibrary("ubsan_standalone")
}
func ThreadSanitizerRuntimeLibrary() string {
    return LibclangRuntimeLibrary("tsan")
}
func ScudoRuntimeLibrary() string {
    return LibclangRuntimeLibrary("scudo")
}
func LibFuzzerRuntimeLibrary() string {
    return LibclangRuntimeLibrary("fuzzer")
}
```

这些函数返回如 `libclang_rt.asan` 这样的库名称，然后使用每个工具链的 `LibclangRuntimeLibraryArch()` 方法（例如，ARM64 为 `"aarch64"`，x86 为 `"i686"`）解析为架构特定的二进制文件。

### 59.6.9 外部代码标志（External Code Flags）

第三方代码（`external/` 下的所有内容、`vendor/` 的大部分以及 `hardware/` 的大部分）会得到宽松的警告处理：

```go
// build/soong/cc/config/global.go
extraExternalCflags = []string{
    "-Wno-enum-compare",
    "-Wno-enum-compare-switch",
    "-Wno-null-pointer-arithmetic",
    "-Wno-psabi",
    "-Wno-null-pointer-subtraction",
    "-Wno-string-concatenation",
    "-Wno-deprecated-non-prototype",
    "-Wno-unused",
    "-Wno-unused-but-set-variable",
    "-Wno-deprecated",
    "-Wno-tautological-constant-compare",
    "-Wno-error=range-loop-construct",
}
```

而外部代码的不可覆盖标志甚至更加宽松：

```go
// build/soong/cc/config/global.go
noOverrideExternalGlobalCflags = []string{
    "-fcommon",
    "-Wno-format-insufficient-args",
    "-Wno-misleading-indentation",
    "-Wno-unused",
    "-Wno-unused-parameter",
    "-Wno-unused-but-set-parameter",
    "-Wno-unused-variable",
    "-Wno-unqualified-std-cast-call",
    "-Wno-array-parameter",
    "-Wno-gnu-offsetof-extensions",
    "-Wno-pessimizing-move",
    "-Wno-pointer-to-int-cast",
}
```

`-fcommon` 标志（标记有 bug b/151457797）尤其值得注意。现代 C 编译器默认使用 `-fno-common`，这会使全局变量的试探性定义变成强符号。许多遗留 C 库依赖旧行为，其中试探性定义是可以跨编译单元合并的“公共”符号。如果没有 `-fcommon`，这些库将无法链接。

### 59.6.10 非法标志（Illegal Flags）

AOSP 完全禁止某些编译器标志：

```go
// build/soong/cc/config/global.go
IllegalFlags = []string{
    "-w",
    "-pedantic",
    "-pedantic-errors",
    "-Werror=pedantic",
    "-Wno-all",
    "-Wno-everything",
}
```

`-w` 标志会抑制所有警告，这将破坏整个警告基础设施。`-Wno-all` 和 `-Wno-everything` 具有相同效果。`-pedantic` 标志被禁止，因为它们会触发 AOSP 中大量合法 GNU 扩展使用产生的数千条警告。

### 59.6.11 语言标准版本（Language Standard Versions）

AOSP 指定了现代语言标准：

```go
// build/soong/cc/config/global.go
CStdVersion               = "gnu23"
CppDefaultStdVersion      = "gnu++20"
ExperimentalCStdVersion   = "gnu2y"
ExperimentalCppStdVersion = "gnu++2b"
```

- **C23**（`gnu23`）：最新的 C 标准（ISO/IEC 9899:2024），带有 GNU 扩展。这启用了 `typeof`、`auto`、`constexpr` 和改进的 `_Static_assert` 等功能。
- **C++20**（`gnu++20`）：启用了概念（concepts）、范围（ranges）、协程（coroutines）、模块（modules）、三路比较（three-way comparison）和许多其他主要的 C++ 特性。
- “实验性”版本（`gnu2y`、`gnu++2b`）针对下一个标准修订版，用于选择使用前沿功能的模块。

### 59.6.12 Clang 未知标志过滤器（Clang Unknown Flags Filter）

`clang.go` 文件维护了一个 Clang 无法理解的 GCC 标志列表，在处理遗留构建文件时必须过滤掉这些标志：

```go
// build/soong/cc/config/clang.go
var ClangUnknownCflags = sorted([]string{
    "-finline-functions",
    "-finline-limit=64",
    "-fno-canonical-system-headers",
    // ...
    // arm + arm64
    "-fgcse-after-reload",
    "-frerun-cse-after-loop",
    "-frename-registers",
    // arm
    "-mthumb-interwork",
    "-fno-caller-saves",
    // x86 + x86_64
    "-finline-limit=300",
    "-mfpmath=sse",
    "-mbionic",
    // windows
    "--enable-stdcall-fixup",
})
```

这个列表是一个历史遗留产物——AOSP 曾经支持 GCC 编译，许多第三方项目仍然引用 GCC 特定的标志。过滤器会静默移除这些标志，而不是导致构建失败。
## 59.7 通用设备配置

AOSP 在 `device/generic/` 下提供了通用设备配置，供参考、测试和模拟器使用。这些配置为每种支持的架构定义了最小可行设置。

### 59.7.1 目录结构

```
device/generic/
    arm64/            - 64-bit ARM reference device
    armv7-a-neon/     - 32-bit ARM with NEON
    x86/              - 32-bit x86
    x86_64/           - 64-bit x86
    art/              - ART runtime test devices
        armv8/        - ARM64 for ART testing
        riscv64/      - RISC-V for ART testing
        silvermont/   - x86 Silvermont for ART testing
        arm_krait/    - ARM Krait for ART testing
        arm_v7_v8/    - ARM v7/v8 for ART testing
        armv8_cortex_a55/  - ARM64 Cortex-A55 tuned
        armv8_kryo385/     - ARM64 Kryo 385 tuned
    car/              - Android Automotive targets
    trusty/           - Trusted Execution Environment
    common/           - Shared resources
    goldfish/         - Legacy emulator
```

### 59.7.2 ARM64 通用设备

ARM64 通用设备是最常用的参考目标：

```makefile
# device/generic/arm64/BoardConfig.mk
TARGET_ARCH := arm64
TARGET_ARCH_VARIANT := armv8-a
TARGET_CPU_VARIANT := generic
TARGET_CPU_ABI := arm64-v8a

TARGET_2ND_ARCH := arm
TARGET_2ND_ARCH_VARIANT := armv7-a-neon
TARGET_2ND_CPU_VARIANT := cortex-a15
TARGET_2ND_CPU_ABI := armeabi-v7a
TARGET_2ND_CPU_ABI2 := armeabi
```

此配置建立了一个双架构设备：

- **主要**：ARM64，基于 baseline ARMv8-A ISA
- **次要**：32位 ARM，带 NEON，针对 Cortex-A15 优化

产品配置继承了 64 位核心和通用迷你配置：

```makefile
# device/generic/arm64/mini_arm64.mk
$(call inherit-product, $(SRC_TARGET_DIR)/product/core_64_bit.mk)
$(call inherit-product, device/generic/armv7-a-neon/mini_common.mk)

PRODUCT_NAME := mini_arm64
PRODUCT_DEVICE := arm64
```

### 59.7.3 ARM 32 位通用设备

32 位 ARM 设备针对带 NEON 的 ARMv7-A 架构：

```makefile
# device/generic/armv7-a-neon/BoardConfig.mk
TARGET_ARCH := arm
TARGET_ARCH_VARIANT := armv7-a-neon
TARGET_CPU_VARIANT := generic
TARGET_CPU_ABI := armeabi-v7a
TARGET_CPU_ABI2 := armeabi
```

该设备没有次要架构——它是纯 32 位的。`armeabi` 次要 ABI 提供与古老的非 NEON ARM 代码（ARMv5TE）的兼容性。

### 59.7.4 x86_64 通用设备

```makefile
# device/generic/x86_64/BoardConfig.mk
TARGET_CPU_ABI := x86_64
TARGET_ARCH := x86_64
TARGET_ARCH_VARIANT := x86_64

TARGET_2ND_CPU_ABI := x86
TARGET_2ND_ARCH := x86
TARGET_2ND_ARCH_VARIANT := x86_64
```

### 59.7.5 ART 测试设备

`device/generic/art/` 目录包含用于在不同 CPU 变体上测试 ART 运行时的专用配置。这些不是真实设备，而是用于测试特定 ISA 特性的构建目标：

```makefile
# device/generic/art/BoardConfigCommon.mk
TARGET_NO_BOOTLOADER := true
TARGET_NO_KERNEL := true
TARGET_CPU_SMP := true
$(call soong_config_set,art_module,source_build,true)
```

```makefile
# device/generic/art/armv8/BoardConfig.mk
TARGET_ARCH := arm64
TARGET_CPU_ABI := arm64-v8a
TARGET_CPU_VARIANT := generic
TARGET_ARCH_VARIANT := armv8-a
TARGET_SUPPORTS_64_BIT_APPS := true
```

ART 测试配置还包括特定于供应商的变体：

| 目录 | 配置 | 用途 |
|---|---|---|
| `armv8/` | 通用 ARMv8-A | 基线 ARM64 测试 |
| `armv8_cortex_a55/` | Cortex-A55 | LITTLE 核心测试 |
| `armv8_kryo385/` | Kryo 385 | 高通核心测试 |
| `arm_krait/` | Krait | 高通 32 位测试 |
| `arm_v7_v8/` | ARMv7/v8 | 跨版本测试 |
| `riscv64/` | RISC-V 64 | RISC-V ART 测试 |
| `silvermont/` | Silvermont | 英特尔 Atom 测试 |

### 59.7.6 Android 汽车（Car）

`device/generic/car/` 目录演示了多架构汽车目标：

```
device/generic/car/
    emulator_car64_arm64/     - ARM64 automotive emulator
    emulator_car64_x86_64/    - x86_64 automotive emulator
    car_x86_64/               - x86_64 automotive device
    sdk_car_arm64.mk          - ARM64 SDK
    sdk_car_x86_64.mk         - x86_64 SDK
    sdk_car_md_arm64.mk       - Multi-display ARM64
    sdk_car_md_x86_64.mk      - Multi-display x86_64
    gsi_car_arm64.mk          - ARM64 GSI (Generic System Image)
    gsi_car_x86_64.mk         - x86_64 GSI
```

### 59.7.7 Trusty TEE

Trusty 可信执行环境提供了一个与 Android 并行的安全世界：

```makefile
# device/generic/trusty/qemu_trusty_arm64.mk
# (Trusty configuration for ARM64 QEMU)
```

Trusty 作为一个独立的操作系统运行在 ARM TrustZone（或等效的安全监控模式）中，其构建系统必须生成与普通世界架构兼容的安全世界代码。

### 59.7.8 AOSP 产品构建

完整的 AOSP 产品将一个通用设备与系统、供应商和产品镜像配置相结合：

```makefile
# build/make/target/product/aosp_arm64.mk
$(call inherit-product, $(SRC_TARGET_DIR)/product/core_64_bit.mk)
$(call inherit-product, $(SRC_TARGET_DIR)/product/generic_system.mk)

PRODUCT_NAME := aosp_arm64
PRODUCT_DEVICE := generic_arm64
PRODUCT_BRAND := Android
PRODUCT_MODEL := AOSP on ARM64

PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true
```

`PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true` 标志阻止 bionic 暴露固定的 `PAGE_SIZE` 宏，因此代码必须在运行时读取页面大小，而不是在编译时假设为 4096。这一点很重要，因为 Android 17 将 ARM64 和 x86_64 ELF 段对齐默认设置为 16KB（第 59.10 节），而硬编码 `PAGE_SIZE == 4096` 的二进制文件在 16KB 页面的内核上会出问题。更大的页面会减少 TLB 压力和缺页开销，但代价是增加一些内存碎片。

---
## 59.8 架构特定代码模式

在整个 AOSP 中，多个主要组件包含针对每个支持架构手工优化的汇编代码。本节研究在 bionic、ART 和其他性能关键子系统中使用的模式。

### 59.8.1 Bionic：架构目录

Bionic 在 `arch-<arch>/` 子目录中组织架构特定代码：

```
bionic/libc/
    arch-arm/
        bionic/       - Low-level ARM32 routines (clone, setjmp, syscall)
        cortex-a7/    - Cortex-A7 tuned string functions
        cortex-a9/    - Cortex-A9 tuned string functions
        cortex-a15/   - Cortex-A15 tuned string functions
        cortex-a53/   - Cortex-A53 tuned string functions
        cortex-a55/   - Cortex-A55 tuned string functions
        generic/      - Generic ARM string functions
        krait/        - Qualcomm Krait tuned string functions
        kryo/         - Qualcomm Kryo tuned string functions
    arch-arm64/
        bionic/       - Low-level ARM64 routines
        string/       - ARM64 string function stubs
        oryon/        - Qualcomm Oryon tuned routines
    arch-x86/
        bionic/       - Low-level x86 routines
        string/       - x86 string functions
    arch-x86_64/
        bionic/       - Low-level x86_64 routines
        string/       - x86_64 string functions
    arch-riscv64/
        bionic/       - Low-level RISC-V routines
        string/       - RISC-V string functions (SiFive contributed)
```

### 59.8.2 Bionic：ifunc 调度模式（ARM64）

ARM64 bionic 使用 GNU 间接函数（ifunc）机制在运行时选择通用函数的最佳实现。ifunc 解析器在动态链接期间运行，并根据硬件能力选择实现：

```cpp
// bionic/libc/arch-arm64/ifuncs.cpp
static inline bool __bionic_is_oryon(unsigned long hwcap) {
  if (!(hwcap & HWCAP_CPUID)) return false;

  unsigned long midr;
  __asm__ __volatile__("mrs %0, MIDR_EL1" : "=r"(midr));

  // Check for implementor Qualcomm's parts 0..15 (Oryon).
  return implementer(midr) == 'Q' && part(midr) <= 15;
}
```

`memcpy` ifunc 解析器展示了多级调度：

```cpp
// bionic/libc/arch-arm64/ifuncs.cpp
DEFINE_IFUNC_FOR(memcpy) {
  if (arg->_hwcap2 & HWCAP2_MOPS) {
    RETURN_FUNC(memcpy_func_t, __memmove_aarch64_mops);
  } else if (__bionic_is_oryon(arg->_hwcap)) {
    RETURN_FUNC(memcpy_func_t, __memcpy_aarch64_nt);
  } else if (arg->_hwcap & HWCAP_ASIMD) {
    RETURN_FUNC(memcpy_func_t, __memcpy_aarch64_simd);
  } else {
    RETURN_FUNC(memcpy_func_t, __memcpy_aarch64);
  }
}
```

优先级顺序为：

1. **MOPS**（内存复制和内存设置指令，ARMv8.8-A）—— 硬件 `memcpy` 指令
2. **Oryon** —— 高通定制核心，具有非临时存储优化
3. **ASIMD**（高级 SIMD，即 NEON）—— 向量化复制
4. **回退** —— 标量实现

```mermaid
graph TD
    A["memcpy() called"] --> B{"HWCAP2_MOPS?"}
    B -->|Yes| C["__memmove_aarch64_mops<br/>(Hardware MOPS instructions)"]
    B -->|No| D{"Is Oryon CPU?"}
    D -->|Yes| E["__memcpy_aarch64_nt<br/>(Non-temporal stores)"]
    D -->|No| F{"HWCAP_ASIMD?"}
    F -->|Yes| G["__memcpy_aarch64_simd<br/>(NEON/AdvSIMD vectorized)"]
    F -->|No| H["__memcpy_aarch64<br/>(Scalar fallback)"]
```

同样的模式适用于 `memmove`、`memset`、`strlen`、`strchr` 和其他热路径字符串函数。当存在 `HWCAP2_MTE` 时，会选择 MTE 感知变体：

```cpp
// bionic/libc/arch-arm64/ifuncs.cpp
DEFINE_IFUNC_FOR(memset) {
  if (arg->_hwcap2 & HWCAP2_MOPS) {
    RETURN_FUNC(memset_func_t, __memset_aarch64_mops);
  } else if (__bionic_is_oryon(arg->_hwcap)) {
    RETURN_FUNC(memset_func_t, __memset_aarch64_nt);
  } else {
    RETURN_FUNC(memset_func_t, __memset_aarch64);
  }
}
```

```cpp
// bionic/libc/arch-arm64/ifuncs.cpp
DEFINE_IFUNC_FOR(strchr) {
  if (arg->_hwcap2 & HWCAP2_MTE) {
    RETURN_FUNC(strchr_func_t, __strchr_aarch64_mte);
  } else {
    RETURN_FUNC(strchr_func_t, __strchr_aarch64);
  }
}
```

### 59.8.3 Bionic：ARM 32 位 CPU 变体字符串函数

ARM 32 位 bionic 采用不同的方法：不是运行时 ifunc 调度，而是编译多个特定 CPU 变体的实现，并在构建时根据设备的 `TARGET_CPU_VARIANT` 进行选择。源码树包含每个 CPU 变体的独立目录：

```
arch-arm/cortex-a7/string/memcpy.S    - Tuned for A7's in-order pipeline
arch-arm/cortex-a9/string/memcpy.S    - Tuned for A9's partial out-of-order
arch-arm/cortex-a15/string/memcpy.S   - Tuned for A15's full out-of-order
arch-arm/cortex-a53/string/memcpy.S   - Tuned for A53's 64-bit in-order
arch-arm/cortex-a55/string/memcpy.S   - Tuned for A55's enhanced in-order
arch-arm/krait/string/memcpy.S        - Tuned for Qualcomm Krait
arch-arm/kryo/string/memcpy.S         - Tuned for Qualcomm Kryo
```

每个 `memcpy.S` 包含不同的手写汇编代码，利用目标核心的流水线特性——预取距离、存储缓冲区深度、缓存行大小和 NEON 指令调度。

### 59.8.4 Bionic：带向量扩展的 RISC-V 字符串函数

bionic 中的 RISC-V 字符串实现由 SiFive 贡献，并使用 RISC-V 向量扩展：

```
bionic/libc/arch-riscv64/string/
    memchr.S    memcmp.S    memcpy.S    memmove.S    memset.S
    stpcpy.S    strcat.S    strchr.S    strcmp.S     strcpy.S
    strlen.S    strncat.S   strncmp.S   strncpy.S    strnlen.S
```

这些文件的版权头将它们归属于「The Android Open Source Project」和「SiFive, Inc.」。SiFive 是一家领先的 RISC-V 芯片设计公司，贡献了这些优化实现。

### 59.8.5 Bionic：底层架构函数

每个架构都必须用汇编实现一组核心底层函数。这些函数无法用 C 编写，因为它们以 C 无法表达的方式操作堆栈、寄存器或执行上下文：

| 函数 | 用途 | 为什么用汇编？ |
|---|---|---|
| `__bionic_clone.S` | `clone()` 系统调用包装器 | 必须设置子堆栈并调用入口点 |
| `_exit_with_stack_teardown.S` | 线程退出 | 必须在运行时释放自己的堆栈 |
| `setjmp.S` / `longjmp.S` | 非局部跳转 | 必须保存/恢复所有被调用者保存的寄存器 |
| `syscall.S` | 原始系统调用接口 | 必须将参数移动到系统调用寄存器 |
| `vfork.S` | `vfork()` 实现 | 不能破坏父堆栈帧 |

ARM64 的 `setjmp.S` 展示了所需的寄存器级细节：

```asm
// bionic/libc/arch-arm64/bionic/setjmp.S
// According to AARCH64 PCS document we need to save the following
// registers:
//
// Core     x19 - x30, sp (see section 5.1.1)
// VFP      d8 - d15 (see section 5.1.2)
//
// The internal structure of a jmp_buf is totally private.
// Current layout (changes from release to release):
//
// word   name            description
// 0      sigflag/cookie  setjmp cookie in top 63 bits, signal mask flag in low bit
// 1      sigmask         signal mask (not used with _setjmp / _longjmp)
// 2      core_base       base of core registers (x18-x30, sp)
// 16     float_base      base of float registers (d8-d15)
// 24     checksum
// 25     reserved        reserved entries (room to grow)
```

### 59.8.6 Bionic：MTE 集成

ARM64 bionic 包含控制 MTE 行为的 ELF 注释。存在两个变体：

- `note_memtag_heap_async.S` —— 请求异步 MTE 检查（较低开销，延迟错误报告）
- `note_memtag_heap_sync.S` —— 请求同步 MTE 检查（较高开销，立即错误报告）

```asm
// bionic/libc/arch-arm64/bionic/note_memtag_heap_async.S
  .section ".note.android.memtag", "a", %note
  .p2align 2
  .long 1f - 0f                 // int32_t namesz
  .long 3f - 2f                 // int32_t descsz
  .long NT_ANDROID_TYPE_MEMTAG  // int32_t type
0:
  .asciz "Android"              // char name[]
1:
  .p2align 2
2:
  .long (NT_MEMTAG_LEVEL_ASYNC | NT_MEMTAG_HEAP) // value
3:
```

这些注释被链接到选择 MTE 的二进制文件中。动态链接器读取它们并在主程序运行前配置进程的内存标记模式。

### 59.8.7 ART 运行时：架构特定入口点

Android 运行时（ART）包含大量架构特定代码，用于 JIT 编译、垃圾回收和 JNI 转换。每个架构都有一套完整的入口点文件：

```
art/runtime/arch/arm64/
    asm_support_arm64.S              - Assembly constants and macros
    asm_support_arm64.h              - Shared constants
    callee_save_frame_arm64.h        - Callee-save frame layout
    context_arm64.cc                 - CPU context save/restore
    entrypoints_init_arm64.cc        - Entrypoint table initialization
    fault_handler_arm64.cc           - Signal handler for null checks
    instruction_set_features_arm64.cc - ISA feature detection
    jni_entrypoints_arm64.S          - JNI call trampolines
    quick_entrypoints_arm64.S        - Quick compiler entrypoints
    registers_arm64.cc               - Register definitions
    thread_arm64.cc                  - Thread-local storage access
```

每个架构都复制了相同的结构：

```
art/runtime/arch/
    arm/     - ARM32 entrypoints
    arm64/   - ARM64 entrypoints
    x86/     - x86 entrypoints
    x86_64/  - x86_64 entrypoints
    riscv64/ - RISC-V 64 entrypoints
```

### 59.8.8 ART：指令集特性检测

ART 的 `instruction_set_features.cc` 将特性检测分派给架构特定实现：

```cpp
// art/runtime/arch/instruction_set_features.cc
std::unique_ptr<const InstructionSetFeatures> InstructionSetFeatures::FromVariant(
    InstructionSet isa, const std::string& variant, std::string* error_msg) {
  switch (isa) {
    case InstructionSet::kArm:
    case InstructionSet::kThumb2:
      return ArmInstructionSetFeatures::FromVariant(variant, error_msg);
    case InstructionSet::kArm64:
      return Arm64InstructionSetFeatures::FromVariant(variant, error_msg);
    case InstructionSet::kRiscv64:
      return Riscv64InstructionSetFeatures::FromVariant(variant, error_msg);
    case InstructionSet::kX86:
      return X86InstructionSetFeatures::FromVariant(variant, error_msg);
    case InstructionSet::kX86_64:
      return X86_64InstructionSetFeatures::FromVariant(variant, error_msg);
    // ...
  }
}
```

ARM64 特性检测 (`instruction_set_features_arm64.cc`) 特别详细，跟踪特定的 CPU 勘误和可选的 ISA 扩展：

```cpp
// art/runtime/arch/arm64/instruction_set_features_arm64.cc
static const char* arm64_variants_with_a53_835769_bug[] = {
    "default", "generic",
    "cortex-a53", "cortex-a53.a57", "cortex-a53.a72",
    "cortex-a57", "cortex-a72", "cortex-a73",
};

static const char* arm64_variants_with_crc[] = {
    "default", "generic", "cortex-a35", "cortex-a53", ...
};

static const char* arm64_variants_with_lse[] = {
    "cortex-a55", "cortex-a75", "cortex-a76", "kryo385", "kryo785",
};

static const char* arm64_variants_with_fp16[] = {
    "cortex-a55", "cortex-a75", "cortex-a76", "kryo385", "kryo785",
};

static const char* arm64_variants_with_dotprod[] = {
    "cortex-a55", "cortex-a75", "cortex-a76",
};
```

这些特性列表被 ART JIT 编译器用于决定发出哪些指令。例如，如果 `has_lse` 为 true，JIT 可以发出 LSE（大型系统扩展）原子指令，而不是更慢的 LL/SC（加载链接/条件存储）循环序列。

ART 还使用 `FromVariantAndHwcap()` 根据运行时硬件能力验证编译时特性假设：

```cpp
// art/runtime/arch/instruction_set_features.cc (line 55-80)
std::unique_ptr<const InstructionSetFeatures> InstructionSetFeatures::FromVariantAndHwcap(
    InstructionSet isa, const std::string& variant, std::string* error_msg) {
  auto variant_features = FromVariant(isa, variant, error_msg);
  if (variant_features == nullptr) return nullptr;

  // Pixel3a is wrongly reporting itself as cortex-a75, so validate the
  // features with hwcaps.
  if (isa == InstructionSet::kArm64) {
    auto new_features = down_cast<const Arm64InstructionSetFeatures*>(
        variant_features.get())->IntersectWithHwcap();
    if (!variant_features->Equals(new_features.get())) {
      LOG(WARNING) << "Mismatch between instruction set variant of device ("
            << *variant_features << ") and features returned by the hardware ("
            << *new_features << ")";
    }
    return new_features;
  }
  return variant_features;
}
```

关于 Pixel 3a 的注释很有启发性——它表明即使是 Google 自己的设备也可能有错误的 `TARGET_CPU_VARIANT` 设置，因此运行时验证至关重要。

### 59.8.9 ART：快速入口点

`quick_entrypoints_arm64.S` 文件包含桥接托管代码（Java/Kotlin）与 ART 运行时的汇编例程。这些是 Android 中一些性能最关键的代码。文件以被调用者保存帧设置宏开始：

```asm
// art/runtime/arch/arm64/quick_entrypoints_arm64.S (line 45-60)
.macro SETUP_SAVE_REFS_AND_ARGS_FRAME
    LOAD_RUNTIME_INSTANCE xIP0
    ldr xIP0, [xIP0, RUNTIME_SAVE_REFS_AND_ARGS_METHOD_OFFSET]
    INCREASE_FRAME FRAME_SIZE_SAVE_REFS_AND_ARGS
    SETUP_SAVE_REFS_AND_ARGS_FRAME_INTERNAL sp
    str xIP0, [sp]
    mov xIP0, sp
    str xIP0, [xSELF, # THREAD_TOP_QUICK_FRAME_OFFSET]
.endm
```

这些宏管理托管代码（使用 ART 调用约定）与原生代码（使用平台 ABI）之间的转换。`THREAD_TOP_QUICK_FRAME_OFFSET` 引用了 ART 跟踪当前托管栈帧的线程局部存储——这对于垃圾回收、栈遍历和异常处理至关重要。

### 59.8.10 ART：多种特性检测策略

ART 实现了六种不同的 CPU 特性检测策略，反映了没有单一检测方法在所有设备上都可靠的现实：

```cpp
// art/runtime/arch/arm64/instruction_set_features_arm64.h (line 35-55)
// 1. FromVariant() - Parse a CPU variant string like "cortex-a75"
static Arm64FeaturesUniquePtr FromVariant(const std::string& variant, std::string* error_msg);

// 2. FromBitmap() - Parse a bitmap (used for serialization/deserialization)
static Arm64FeaturesUniquePtr FromBitmap(uint32_t bitmap);

// 3. FromCppDefines() - Use C preprocessor defines set by the compiler
static Arm64FeaturesUniquePtr FromCppDefines();

// 4. FromCpuInfo() - Parse /proc/cpuinfo
static Arm64FeaturesUniquePtr FromCpuInfo();

// 5. FromHwcap() - Use the kernel's AT_HWCAP auxiliary vector
static Arm64FeaturesUniquePtr FromHwcap();

// 6. FromAssembly() - Run assembly tests to probe feature availability
static Arm64FeaturesUniquePtr FromAssembly();

// 7. FromCpuFeatures() - Use external cpu_features library
static Arm64FeaturesUniquePtr FromCpuFeatures();

// 8. IntersectWithHwcap() - Validate variant features against hardware
Arm64FeaturesUniquePtr IntersectWithHwcap() const;
```

在 ARM64 上首选的方法是 `FromVariantAndHwcap()`，它首先从构建时变体字符串创建特性，然后根据运行时硬件能力进行验证。这个两步过程捕捉到像 Pixel 3a 这样设备错误报告其 CPU 变体的案例。

对于 RISC-V，目前只有 `FromVariant()` 和 `FromCppDefines()` 可用——硬件检测路径仍为桩代码。

### 59.8.11 架构特定构建模式总结

```mermaid
graph TB
    subgraph "Common C/C++ Code"
        A["common.cpp"]
    end
    subgraph "Build-time Selection (Android.bp arch:)"
        B1["arch-arm/bionic/setjmp.S"]
        B2["arch-arm64/bionic/setjmp.S"]
        B3["arch-x86_64/bionic/setjmp.S"]
        B4["arch-riscv64/bionic/setjmp.S"]
    end
    subgraph "Build-time Selection (CPU variant)"
        C1["cortex-a7/string/memcpy.S"]
        C2["cortex-a15/string/memcpy.S"]
        C3["krait/string/memcpy.S"]
    end
    subgraph "Runtime Selection (ifunc)"
        D1["__memcpy_aarch64_mops"]
        D2["__memcpy_aarch64_nt"]
        D3["__memcpy_aarch64_simd"]
        D4["__memcpy_aarch64"]
    end

    A --> E["Compiled for target arch"]
    B1 --> E
    B2 --> E
    B3 --> E
    B4 --> E
    C1 --> E
    C2 --> E
    C3 --> E
    E --> F["Linked binary"]
    D1 --> G["ifunc resolver<br/>(runs at load time)"]
    D2 --> G
    D3 --> G
    D4 --> G
    G --> H["Selected function pointer<br/>in .got"]
```

三级优化策略：

1. **架构选择**（构建时）：`Android.bp` 中的 `arch:` 块为每个架构选择完全不同的源文件。这适用于架构之间根本不同的代码（系统调用包装器、setjmp、线程创建）。

2. **CPU 变体选择**（构建时）：对于 ARM 32 位，每个主要 CPU 变体都有独立的手工调整实现。构建系统将它们全部编译到同一个二进制文件中，通过 ifunc 机制或根据设备配置由链接器选择适当的实现。

3. **运行时硬件检测**（加载时）：ARM64 的 ifunc 解析器在库加载时检查 `hwcap` 位，为实际硬件选择最佳实现。这处理了构建时未知确切 CPU 模型的情况，或者单个二进制文件必须在多个硬件代际上运行的情况。

### 59.8.12 ARM 32 位指令集：ARM 与 Thumb

ARM 32 位在 AOSP 架构中有一个独特特性：两种指令编码。ARM 工具链支持在它们之间切换：

```go
// build/soong/cc/config/arm_device.go
armArmCflags = []string{}

armThumbCflags = []string{
    "-mthumb",
    "-Os",
}
```

工具链的 `InstructionSetFlags()` 方法在两者之间选择：

```go
// build/soong/cc/config/arm_device.go
func (t *toolchainArm) InstructionSetFlags(isa string) (string, error) {
    switch isa {
    case "arm":
        return "${config.ArmArmCflags}", nil
    case "thumb", "":
        return "${config.ArmThumbCflags}", nil
    default:
        return t.toolchainBase.InstructionSetFlags(isa)
    }
}
```

**Thumb 模式**（默认）使用 16 位指令编码和 `-Os`（优化大小）。这显著减少了代码大小——对于主要作为兼容性存在的 32 位辅助架构至关重要。

**ARM 模式**使用 32 位指令编码。当模块需要完整的 32 位指令集（例如，使用 Thumb 中不可用的指令的手工调整汇编）时，可以通过在 `Android.bp` 中设置 `instruction_set: "arm"` 属性选择 ARM 模式。

### 59.8.13 ARM 32 位软浮点和 NEON

ARM 32 位 Android 使用软浮点 ABI（`-mfloat-abi=softfp`），这意味着浮点值在函数调用边界通过整数寄存器传递，尽管硬件 FPU 用于计算：

```go
// build/soong/cc/config/arm_device.go
armArchVariantCflags = map[string][]string{
    "armv7-a": []string{
        "-march=armv7-a",
        "-mfloat-abi=softfp",
        "-mfpu=vfpv3-d16",
    },
    "armv7-a-neon": []string{
        "-march=armv7-a",
        "-mfloat-abi=softfp",
        "-mfpu=neon",
    },
    "armv8-a": []string{
        "-march=armv8-a",
        "-mfloat-abi=softfp",
        "-mfpu=neon-fp-armv8",
    },
    "armv8-2a": []string{
        "-march=armv8.2-a",
        "-mfloat-abi=softfp",
        "-mfpu=neon-fp-armv8",
    },
}
```

`-mfpu=` 标志指定 FPU 类型：

- `vfpv3-d16`：基本 VFP，带 16 个双精度寄存器（无 NEON）
- `neon`：完整 NEON SIMD 单元
- `neon-fp-armv8`：带 ARMv8 浮点扩展的 NEON

`armv7-a-neon` 变体是现代 32 位设备最常用的，因为它启用了 NEON SIMD 优化。

### 59.8.14 每个架构的 Bionic Strip 配置

即使是二进制文件的剥离方式也因架构而异。Bionic 的 `Android.bp` 为每个架构配置了不同的剥离行为：

```
// bionic/libc/Android.bp
arch: {
    arm: {
        // arm32 does not produce complete exidx unwind information,
        // so keep the .debug_frame which is relatively small and does
        // include needed unwind information.
        // See b/132992102 for details.
        strip: {
            keep_symbols_and_debug_frame: true,
        },
    },
    arm64: {
        strip: {
            keep_symbols: true,
        },
    },
    riscv64: {
        strip: {
            keep_symbols: true,
        },
    },
    x86: {
        strip: {
            keep_symbols: true,
        },
    },
    x86_64: {
        strip: {
            keep_symbols: true,
        },
    },
},
```

ARM 32 位是唯一需要 `keep_symbols_and_debug_frame` 的架构。这是因为 ARM 32 位使用不同的展开机制（`.ARM.exidx` 节中的 EXIDX 表），该机制在某些情况下不完整，因此必须保留 `.debug_frame` 节作为回退。所有其他架构都使用基于 DWARF 的展开，只需保留符号表。

### 59.8.15 页面大小宏处理

bionic 的页面大小宏处理是架构感知的：

```go
// build/soong/cc/config/arm64_device.go
pctx.VariableFunc("Arm64Cflags", func(ctx android.PackageVarContext) string {
    flags := arm64Cflags
    if ctx.Config().NoBionicPageSizeMacro() {
        flags = append(flags, "-D__BIONIC_NO_PAGE_SIZE_MACRO")
    } else {
        flags = append(flags, "-D__BIONIC_DEPRECATED_PAGE_SIZE_MACRO")
    }
    return strings.Join(flags, " ")
})
```

x86_64 存在相同的模式：

```go
// build/soong/cc/config/x86_64_device.go
pctx.VariableFunc("X86_64Cflags", func(ctx android.PackageVarContext) string {
    flags := x86_64Cflags
    if ctx.Config().NoBionicPageSizeMacro() {
        flags = append(flags, "-D__BIONIC_NO_PAGE_SIZE_MACRO")
    } else {
        flags = append(flags, "-D__BIONIC_DEPRECATED_PAGE_SIZE_MACRO")
    }
    return strings.Join(flags, " ")
})
```

这与支持 ARM64 上 16KB 页面的持续努力有关。`<unistd.h>` 中的 `PAGE_SIZE` 宏传统上返回 4096，但在运行 16KB 内核的设备上这是错误的。`__BIONIC_NO_PAGE_SIZE_MACRO` 标志导致 bionic 完全不定义 `PAGE_SIZE`，强制代码在运行时调用 `getpagesize()` 或 `sysconf(_SC_PAGE_SIZE)`。`__BIONIC_DEPRECATED_PAGE_SIZE_MACRO` 标志保留宏但将其标记为已弃用，当代码使用它时产生警告。

产品配置选择此行为：

```makefile
# build/make/target/product/aosp_arm64.mk
PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true
```

### 59.8.16 ARM 32 位 LPAE 变通方案

几个 ARM 32 位 CPU 变体需要一个手动定义来公布大型物理地址扩展（LPAE）支持：

```go
// build/soong/cc/config/arm_device.go
"cortex-a7": []string{
    "-mcpu=cortex-a7",
    "-mfpu=neon-vfpv4",
    // Fake an ARM compiler flag as these processors support LPAE which clang
    // don't advertise.
    // TODO This is a hack and we need to add it for each processor that
    // supports LPAE until some better solution comes around. See Bug 27340895
    "-D__ARM_FEATURE_LPAE=1",
},
```

这是一个长期存在的变通方案（Bug 27340895），Clang 不会为支持它的处理器自动定义 `__ARM_FEATURE_LPAE`。使用 LPAE 特定 `ldrd`/`strd` 指令（64 位原子加载/存储）的代码依赖此宏来检测硬件支持。

---
## 59.9 LFI 工具链：ARM64 上的轻量级故障隔离（Lightweight Fault Isolation）

Android 17 新增了第六个工具链，但它并非对应新的 CPU 架构。它是一个为轻量级故障隔离（Lightweight Fault Isolation, LFI）构建的 ARM64 变体，LFI 是一种进程内沙箱，将不受信任的原生代码限制在地址空间的受限区域内，而无需单独的进程或硬件域切换。该工具链与按架构的设备配置位于同一文件中：

**源文件**: `build/soong/cc/config/arm64_lfi_device.go`

### 59.9.1 为什么需要单独的工具链

第 59.1.1 节展示了 `toolchainFactories` 不仅按操作系统和架构进行键控，还按一个布尔型的 LFI 标志进行键控，并且 `registerLFIToolchainFactory` 填充了 `true` 槽位。原因在于 LFI 是一种代码生成属性：沙箱代码必须使用不同的目标（target）和受限的指令选择进行编译，以便 LFI 重写器/验证器（rewriter/verifier）能够证明其停留在沙箱内。该决策必须在解析工具链时做出，这发生在早期且完全由目标的架构驱动，因此 LFI 被建模为并行的工具链，而不是附加到普通工具链上的标志。

在 `android.Target` 端，这体现为一个专门的 `LFI bool` 字段、一个 `AndroidLFITarget`（当模块选择加入时，它会前置到模块的目标列表中）以及一个由架构修改器（arch mutator）生成的独特的 `lfi_` 变体名称：

```go
// build/soong/android/arch.go
// If this is an LFI (Lightweight Fault Isolation) arch variant. There is also an LFI
// transition mutator, but we have separate LFI arch variants as well because toolchain
// resolution happens early, based on arch.
LFI bool
```

```go
// build/soong/android/arch.go
func (target Target) ArchVariation() string {
    var variation string
    if target.NativeBridge {
        variation = "native_bridge_"
    } else if target.LFI {
        variation = "lfi_"
    }
    variation += target.Arch.String()
    return variation
}
```

### 59.9.2 LFI ARM64 工具链

LFI 工具链重用了 ARM64 的标志汇编辅助函数，但将架构固定为一种配置。工厂忽略板卡声明中的任何变体，强制使用带有 Cortex-A53 调优和 `branchprot` 特性的 `armv8-a`，因为这是 LFI 编译器目前支持的唯一配置：

```go
// build/soong/cc/config/arm64_lfi_device.go
func arm64LFIToolchainFactory(arch android.Arch) Toolchain {
    // Force armv8-a when compiling for lfi, as that's all the lfi compiler supports for now.
    arch = android.Arch{
        ArchType:     android.Arm64,
        ArchVariant:  "armv8-a",
        CpuVariant:   "cortex-a53",
        Abi:          []string{"arm64-v8a"},
        ArchFeatures: []string{"branchprot"},
    }
    toolchainCflags, toolchainLdflags := arm64ToolchainFlags(arch)
    return &toolchainLFIArm64{
        toolchainCflags:  toolchainCflags,
        toolchainLdflags: toolchainLdflags,
    }
}

func init() {
    registerLFIToolchainFactory(android.Android, android.Arm64, arm64LFIToolchainFactory)
}
```

调用 `arm64ToolchainFlags`（即第 59.2.6 节中从普通 ARM64 工厂提取的辅助函数）意味着 LFI 工具链继承了与普通构建完全相同的 PAC/BTI 标志和 Cortex-A53 勘误修复，这也是该辅助函数被拆分出来的原因。

该工具链类型本身与普通 ARM64 工具链在两个显著方面有所不同。首先，它的 Clang 三元组（triple）是 LFI 后端识别的自定义三元组；其次，它嵌入了 `toolchainLFI`（来自 `build/soong/cc/config/lfi.go`）而不是 `toolchainBionic`，因此它链接时没有 CRT 对象，并且报告 `Lfi()` 为 true：

```go
// build/soong/cc/config/arm64_lfi_device.go
func (t *toolchainLFIArm64) ClangTriple() string {
    return "aarch64_lfi-unknown-linux-android30"
}

func (t *toolchainLFIArm64) Cflags() string {
    return "${config.Arm64Cflags} -mno-outline-atomics"
}
```

```go
// build/soong/cc/config/lfi.go
type toolchainLFI struct {
    toolchainBase
    toolchainNoCrt
}

func (toolchainLFI) Lfi() bool { return true }
```

`aarch64_lfi-` 三元组引导编译器进入沙箱友好的代码模型，而 `-mno-outline-atomics` 保持原子操作内联（因为外联的原子辅助函数会调用沙箱外的运行时支持）。这是第 59.1.2 节中添加到 `Toolchain` 接口的 `Lfi()` 方法的具体实现：普通 bionic 工具链返回 `false`，只有此工具链返回 `true`，因此构建系统的其余部分可以根据是否生成沙箱代码进行分支。

```mermaid
graph TD
    A["Module targets LFI arch variant"] --> B["arch mutator: lfi_arm64 variation"]
    B --> C["findToolchain(os, arch, lfi=true)"]
    C --> D["arm64LFIToolchainFactory()"]
    D --> E["Force armv8-a + cortex-a53 + branchprot"]
    E --> F["arm64ToolchainFlags() (shared with normal ARM64)"]
    F --> G["toolchainLFIArm64<br/>triple: aarch64_lfi-unknown-linux-android30<br/>no CRT, Lfi() == true"]
```
## 59.10 默认启用 16KB 页面大小

对架构支持最具影响力的 17 项变更，在单个 `-march=` 标志中无迹可寻：平台现在默认将 64 位二进制文件对齐到 16KB 页面大小。ARM64 长期以来一直支持 4KB、16KB 和 64KB 页面，但直到最近，AOSP 发布的二进制文件仍以 4KB 页面为对齐基准，而 16KB 页面的内核无法加载它们。Android 17 反其道而行之，改变了这一默认行为。

### 59.10.1 构建端的默认配置

`TARGET_MAX_PAGE_SIZE_SUPPORTED` 控制 ELF 段的对齐方式，其默认值在 `build/make/core/config.mk` 中计算得出：

```makefile
# build/make/core/config.mk
ifdef PRODUCT_MAX_PAGE_SIZE_SUPPORTED
  TARGET_MAX_PAGE_SIZE_SUPPORTED := $(PRODUCT_MAX_PAGE_SIZE_SUPPORTED)
else ifeq ($(strip $(call is-low-mem-device)),true)
  # Low memory device will have 4096 binary alignment.
  TARGET_MAX_PAGE_SIZE_SUPPORTED := 4096
else ifeq ($(call math_lt,$(VSR_VENDOR_API_LEVEL),34),true)
  TARGET_MAX_PAGE_SIZE_SUPPORTED := 4096
else ifeq (,$(filter arm64 x86_64,$(TARGET_ARCH)))
  # TARGET_MAX_PAGE_SIZE_SUPPORTED > 4096 is only supported in arm64 and
  # x86_64 targets.
  TARGET_MAX_PAGE_SIZE_SUPPORTED := 4096
else
  # The default binary alignment for userspace is 16384.
  TARGET_MAX_PAGE_SIZE_SUPPORTED := 16384
endif
```

除非有特殊情况选择退出，否则默认值为 16384（16KB）：例如低内存设备、仍使用较旧 VSR API 级别（VSR API level）的供应商，或是 32 位 / RISC-V 目标（这里只有 arm64 和 x86_64 支持大于 4KB 的页面）。该值会以 `MaxPageSizeSupported()` 的形式直接传入每个架构的链接器标志中，正如第 59.2.7 节所述，它驱动了 ARM64 的 `-Wl,-z,max-page-size=` 标志；x86_64 工具链也以相同方式使用该值。RISC-V 则保持硬编码的 4096（参见第 59.4.4 节）。

### 59.10.2 Bionic 端的宏

将段对齐到 16KB 页面只是故事的一半。那些将 `PAGE_SIZE` 硬编码为编译时常量 4096 的代码，在 16KB 页面的内核上会计算出错误的缓冲区（buffer）大小和 `mmap` 对齐方式。Bionic 通过第 59.8.15 节描述的页面大小宏控制来解决这个问题：`-D__BIONIC_NO_PAGE_SIZE_MACRO` 会完全移除 `PAGE_SIZE` 常量，因此代码必须在运行时调用 `getpagesize()` 或 `sysconf(_SC_PAGE_SIZE)`；而 `-D__BIONIC_DEPRECATED_PAGE_SIZE_MACRO` 则保留该宏，但会标记其使用。通用的 AOSP arm64 产品启用了严格形式：

```makefile
# build/make/target/product/aosp_arm64.mk
PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true
```

`PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO` 由 Soong 读取为 `NoBionicPageSizeMacro()`，并选择每个 LP64 架构的基本 cflags 函数（base-cflags function）追加的是两个宏中的哪一个（参见第 59.2 节和第 59.8.15 节中的 `Arm64Cflags` 和 `X86_64Cflags` `VariableFunc`）。对于 Android 17 的净效果是：平台二进制文件以 16KB 对齐，且 C 库拒绝让新的平台代码假定固定的页面大小，因此同一个镜像可以在 4KB 和 16KB 的内核上正确运行。

```mermaid
graph TD
    A["config.mk default<br/>TARGET_MAX_PAGE_SIZE_SUPPORTED = 16384<br/>(arm64 / x86_64, non-low-mem)"] --> B["MaxPageSizeSupported()"]
    B --> C["arm64 / x86_64 Ldflags<br/>-Wl,-z,max-page-size=16384"]
    C --> D["16KB-aligned ELF segments"]
    E["PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO = true"] --> F["NoBionicPageSizeMacro()"]
    F --> G["-D__BIONIC_NO_PAGE_SIZE_MACRO<br/>(no compile-time PAGE_SIZE)"]
    G --> H["code reads page size at runtime"]
    D --> I["Binary loads on 4KB and 16KB kernels"]
    H --> I
```

---
## 59.11 动手实践

### 练习 1：检查设备的架构标志

查找你设备的 `BoardConfig.mk`（或参考设备），并追踪编译器标志：

```bash
# 1. Find the architecture configuration
cat device/generic/arm64/BoardConfig.mk

# 2. Look up the arch variant flags
grep -A 3 '"armv8-a"' build/soong/cc/config/arm64_device.go

# 3. Look up the CPU variant flags
grep -A 3 '"cortex-a55"' build/soong/cc/config/arm64_device.go

# 4. Check what global flags are applied
head -60 build/soong/cc/config/global.go
```

**待回答问题**：

- 你的设备使用了哪个 `-march=` 标志？
- 是否应用了 Cortex-A53 勘误 843419 补丁？
- 你的设备启用了哪些安全特性（PAC/BTI、MTE）？

### 练习 2：添加新的架构变种

要添加一个假设的新的 ARM64 变种（例如 ARMv9.5-A）：

1. 在 `arm64_device.go` 的 `arm64ArchVariantCflags` 中添加该变种：

```go
"armv9-5a": {"-march=armv9.5-a"},
```

2. 创建一个使用该变种的 `BoardConfig.mk`：

```makefile
TARGET_ARCH := arm64
TARGET_ARCH_VARIANT := armv9-5a
TARGET_CPU_VARIANT := generic
TARGET_CPU_ABI := arm64-v8a
```

3. 构建并验证：

```bash
# The build system will validate the variant exists
m libc
```

### 练习 3：检查 ifunc 调度

研究 bionic 如何在运行时选择优化实现：

```bash
# 1. Read the ifunc resolver for memcpy
# File: bionic/libc/arch-arm64/ifuncs.cpp

# 2. Run on a device and check which implementation was selected
adb shell 'cat /proc/self/maps | grep memcpy'

# 3. Disassemble the selected implementation
adb shell 'objdump -d /apex/com.android.runtime/lib64/bionic/libc.so' | \
    grep -A 20 '__memcpy_aarch64_simd'
```

### 练习 4：跨架构比较字符串函数

比较 `memcpy` 在不同架构上的实现方式：

```bash
# ARM 32-bit (multiple CPU-variant implementations)
ls bionic/libc/arch-arm/*/string/memcpy.S

# ARM64 (runtime-selected via ifunc)
cat bionic/libc/arch-arm64/ifuncs.cpp | grep -A 10 'DEFINE_IFUNC_FOR(memcpy)'

# RISC-V (vector extension based, from SiFive)
head -50 bionic/libc/arch-riscv64/string/memcpy.S

# x86_64 (SSE-based)
ls bionic/libc/arch-x86_64/string/
```

**待回答问题**：

- ARM 32 位存在多少个不同的 `memcpy` 实现？
- ARM64 `memcpy` 首先检查哪个硬件特性？
- RISC-V `memcpy` 使用了哪个 RISC-V 扩展？

### 练习 5：为多个架构构建

为不同架构构建同一模块，观察标志差异：

```bash
# Build for ARM64
lunch aosp_arm64-userdebug
m libcutils

# Build for x86_64
lunch aosp_x86_64-userdebug
m libcutils

# Compare the ninja commands to see different flags
cat out/build-aosp_arm64-userdebug.ninja | grep 'libcutils.*\.o' | head -1
cat out/build-aosp_x86_64-userdebug.ninja | grep 'libcutils.*\.o' | head -1
```

### 练习 6：追踪完整的标志链

针对特定模块，通过追踪 Soong 源码重建完整的编译器标志列表：

1. 从 `global.go` 的 `commonGlobalCflags` 开始
2. 添加 `global.go` 中的 `deviceGlobalCflags`
3. 添加架构特定的 `Cflags()`（例如 `Arm64Cflags`）
4. 添加 `ToolchainCflags()`（架构变种 + CPU 变种）
5. 从模块的 `Android.bp` 添加其自身的 `cflags`
6. 追加 `global.go` 中的 `noOverrideGlobalCflags`

写出完整的标志列表，并验证其与 Ninja 生成的一致。

### 练习 7：探索 ART 架构支持

检查 ART 如何处理特定于架构的代码生成：

```bash
# 1. List all architecture-specific ART files
ls art/runtime/arch/arm64/
ls art/runtime/arch/riscv64/

# 2. Read the instruction set features for ARM64
cat art/runtime/arch/arm64/instruction_set_features_arm64.cc | head -100

# 3. Compare the entrypoint counts across architectures
wc -l art/runtime/arch/*/quick_entrypoints_*.S
```

**待回答问题**：

- ART 为 ARM64 识别哪些 CPU 变种？
- ART 为 Cortex-A53 规避了哪些勘误？
- ART 是否为任何 ARM64 变种启用了 SVE 支持？

### 练习 8：调查 RISC-V 就绪程度

评估 AOSP 中 RISC-V 支持的当前状态：

```bash
# 1. Check which prebuilt modules are missing for RISC-V
grep -r "ALLOW_MISSING_DEPENDENCIES" device/generic/art/riscv64/

# 2. Count RISC-V-specific source files in bionic
find bionic/libc/arch-riscv64 -name '*.S' | wc -l

# 3. Check the ISA string
grep 'march=' build/soong/cc/config/riscv64_device.go

# 4. Look at the Berberis translation framework
ls frameworks/libs/binary_translation/
```

**待回答问题**：

- AOSP 要求哪些 RISC-V 扩展？
- 为什么使用 `-mno-implicit-float`？
- RISC-V Android 的页面大小是多少？
- Berberis 支持哪种转译方向？

---

### 练习 9：创建最小的设备配置

为一个假设的 RISC-V 设备编写完整的 `BoardConfig.mk`：

```makefile
# device/mycompany/myriscv/BoardConfig.mk
TARGET_NO_BOOTLOADER := true
TARGET_NO_KERNEL := true

TARGET_ARCH := riscv64
TARGET_CPU_ABI := riscv64
TARGET_CPU_VARIANT := generic
TARGET_ARCH_VARIANT :=

TARGET_SUPPORTS_64_BIT_APPS := true

# No secondary architecture for RISC-V
# (There is no 32-bit RISC-V Android port)

BOARD_SYSTEMIMAGE_PARTITION_SIZE := 2147483648
BOARD_USERDATAIMAGE_PARTITION_SIZE := 576716800
BOARD_FLASH_BLOCK_SIZE := 512
```

然后创建产品配置：

```makefile
# device/mycompany/myriscv/myriscv.mk
$(call inherit-product, $(SRC_TARGET_DIR)/product/core_64_bit_only.mk)
$(call inherit-product, $(SRC_TARGET_DIR)/product/generic_system.mk)

PRODUCT_NAME := myriscv
PRODUCT_DEVICE := myriscv
PRODUCT_BRAND := MyCompany
PRODUCT_MODEL := RISC-V Development Board
```

**待回答问题**：

- 为什么 RISC-V 使用 `core_64_bit_only.mk` 而不是 `core_64_bit.mk`？
- 如果将 `TARGET_ARCH_VARIANT` 设置为非空值会发生什么？
- 将包含哪个 Zygote 脚本？

### 练习 10：分析完整的标志链

使用本章中的工具，重建某个特定文件的精确编译器调用。选择一个简单的模块，如 `liblog`：

```bash
# 1. Find the ninja rule for a liblog source file
grep 'liblog.*logging.cpp.*\.o' out/combined-*.ninja | head -1

# 2. Extract and format the flags
# Look for the complete clang command line

# 3. Categorize each flag into its source:
#    - global.go commonGlobalCflags
#    - global.go deviceGlobalCflags
#    - arm64_device.go Arm64Cflags
#    - arm64_device.go toolchainCflags (arch variant + CPU variant)
#    - Module's own cflags from Android.bp
#    - global.go noOverrideGlobalCflags
```

此练习展示了第 59.6.5 节中描述的分层标志系统的实际结果。

---
## 概述

Android 的架构支持是一个构建在少量设计原则之上的分层系统：

1. **工具链抽象（Toolchain abstraction）**：`toolchain.go` 中的 `Toolchain` 接口将架构细节隐藏在统一 API 背后。五种支持的架构（ARM、ARM64、x86、x86_64、RISC-V 64）各自提供一个工厂，生成配置了正确编译器标志的 `Toolchain` 实现。

2. **三层标志分层（Three-tier flag layering）**：全局标志（安全、优化、警告）适用于所有代码。架构标志（`-march=`、`-mcpu=`）针对目标 ISA 进行调优。不可覆盖的标志强制实施关键安全警告。

3. **双架构的多库支持（Multilib for dual-architecture）**：`compile_multilib` 属性和 `TARGET_2ND_ARCH` 机制让单个设备能够同时支持 32 位和 64 位代码，这对于 ARM64 过渡至关重要。

4. **架构特定的热路径（Architecture-specific hot paths）**：bionic 和 ART 中性能关键的代码针对每种架构使用汇编手写实现，并具有多达三级的优化选择（架构、CPU 变体、通过 ifunc 的运行时硬件检测）。

5. **务实的大小核调优（Pragmatic big.LITTLE tuning）**：AOSP 并非针对最快核心进行优化，而是针对效率核心进行调优，以避免在异构配置中出现病态减速。

6. **跨架构兼容性的原生桥（Native Bridge for cross-architecture compatibility）**：`NativeBridgeCallbacks` 接口支持二进制翻译（Berberis、Houdini），用于运行非本架构的原生代码。

7. **并行的 LFI 工具链（A parallel LFI toolchain）**：Android 17 将轻量级故障隔离（Lightweight Fault Isolation）建模为一个独立的 ARM64 工具链（`Lfi()` 返回 true），通过工具链工厂映射中的 `lfi bool` 键解析，复用普通 ARM64 标志逻辑，同时固定一个沙箱友好的目标三元组（target triple）。

Android 17 还默认将 64 位二进制文件在 arm64 和 x86_64 上对齐到 16KB 页面大小，添加了 Intel `pantherlake` x86/x86_64 变体（在 ART 的特性表中同步），通过 `zvbb` 向量位操作扩展增强了 RISC-V 基线 ISA，并将固定的 Clang 推进到 `clang-r584948`。

下表总结了每种支持架构的特征：

| 特征 | ARM（32 位） | ARM64 | x86 | x86_64 | RISC-V 64 |
|---|---|---|---|---|---|
| 位数 | 32 | 64 | 32 | 64 | 64 |
| Clang 三元组 | `armv7a-linux-androideabi` | `aarch64-linux-android` | `i686-linux-android` | `x86_64-linux-android` | `riscv64-linux-android` |
| 架构变体 | 4 | 10 | 15 | 14 | 0 |
| CPU 变体 | 18 | 10 | 0 | 0 | 0 |
| SIMD | NEON | NEON/SVE | SSE/AVX | SSE/AVX | RVV |
| 默认 `-march=` | `armv7-a` | `armv8-a` | `prescott` | `x86-64` | `rv64gcv_zba_zbb_zbs_zvbb` |
| 指令集 | ARM + Thumb | AArch64 | x86 | x86-64 | RV64 + C |
| 勘误规避 | Cortex-A8 | Cortex-A53 | 无 | 无 | QEMU V |
| 默认最大页面大小 | 4KB | 16KB | 4KB | 16KB | 4KB |
| 浮点 ABI | 软浮点（`softfp`） | 硬浮点 | 不适用 | 不适用 | 硬浮点 |
| Yasm 支持 | 否 | 否 | 是 | 是 | 否 |
| 次要架构用于 | ARM64 | 不适用 | x86_64 | 不适用 | 不适用 |
| 工具链基础 | `toolchain32Bit` | `toolchain64Bit` | `toolchain32Bit` | `toolchain64Bit` | `toolchain64Bit` |

```mermaid
graph TB
    subgraph "End-to-End Architecture Flow"
        A["BoardConfig.mk<br/>TARGET_ARCH, TARGET_ARCH_VARIANT<br/>TARGET_CPU_VARIANT, TARGET_CPU_ABI"]
        A --> B["Soong reads config<br/>Constructs Arch struct"]
        B --> C["archTransitionMutator<br/>Creates per-arch module variants"]
        C --> D["findToolchain()<br/>Selects toolchain factory"]
        D --> E["Factory assembles flags<br/>Global + Device + Arch + Variant + CPU + Feature"]
        E --> F["Clang invocation<br/>--target=TRIPLE + all flags"]
        F --> G["Architecture-specific sources<br/>Selected via arch: block in Android.bp"]
        G --> H["Linker invocation<br/>CRT objects + arch-specific ldflags"]
        H --> I["Output binary<br/>In lib/ or lib64/ per multilib"]
    end
```

架构支持的关键源文件如下：

| 文件 | 用途 |
|---|---|
| `build/soong/cc/config/arm64_device.go` | ARM64 工具链配置 |
| `build/soong/cc/config/arm_device.go` | ARM 32 位工具链配置 |
| `build/soong/cc/config/x86_64_device.go` | x86_64 工具链配置 |
| `build/soong/cc/config/x86_device.go` | x86 工具链配置 |
| `build/soong/cc/config/riscv64_device.go` | RISC-V 64 工具链配置 |
| `build/soong/cc/config/arm64_lfi_device.go` | ARM64 轻量级故障隔离工具链 |
| `build/soong/cc/config/lfi.go` | LFI 工具链基础类型 |
| `build/soong/cc/config/global.go` | 全局编译器标志、Clang 版本 |
| `build/soong/cc/config/toolchain.go` | 工具链接口及其工厂映射 |
| `build/soong/cc/config/clang.go` | Clang 特定标志过滤 |
| `build/soong/cc/config/bionic.go` | Bionic CRT 对象和默认值 |
| `build/soong/cc/linker.go` | RELR / 压缩重定位链接器标志 |
| `build/soong/android/arch.go` | 多库（Multilib）、架构变更器、LFI 目标 |
| `build/make/core/config.mk` | `TARGET_MAX_PAGE_SIZE_SUPPORTED` 默认值（16KB） |
| `bionic/libc/arch-arm64/ifuncs.cpp` | ARM64 运行时函数分发 |
| `art/runtime/arch/instruction_set_features.cc` | ART ISA 特性检测 |
| `device/generic/arm64/BoardConfig.mk` | ARM64 参考设备配置 |
| `build/make/target/product/core_64_bit.mk` | 64 位产品配置 |
| `frameworks/libs/binary_translation/` | Berberis 二进制翻译 |