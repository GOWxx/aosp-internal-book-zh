# 第 19 章：原生桥接（Native Bridge）与二进制翻译

Android 的 **原生桥接（Native Bridge）** 是一种框架，允许包含为某一 CPU 架构编译的原生代码的应用，在拥有不同架构的设备上运行。例如，一款仅支持 ARM 的游戏可以在 x86 平板电脑上运行 —— 或者，在最新的场景中，一个 RISC-V 应用可以在 x86_64 主机上运行。

本章将剖析 ART 暴露的原生桥接接口，探索 Berberis（Google 的开源二进制翻译器），研究 `native_bridge_support` 代理库，简要提及 Intel 的闭源 Houdini 翻译器，并展望 RISC-V。

---
## 19.1  NativeBridge 接口

### 19.1.1  为什么存在 Native Bridge

Android 的应用生态建立在 Java/Kotlin 之上，但性能敏感的代码会通过 NDK 编译为原生共享库（`.so` 文件）。这些库面向特定的指令集——`armeabi-v7a`、`arm64-v8a`、`x86` 或 `x86_64`。当设备的 ISA 与应用的 native 库的 ISA 不匹配时，**native bridge（本地桥）**可以在运行时翻译外来指令，从而使应用仍然可以运行。

摘自 `art/libnativebridge/README.md` 中的 ART README：

> Native bridge 使带有 native 组件的应用能够在具有不同 ISA 或 ABI 的系统上运行。
>
> 例如，如果一个应用只有原生 ARM 二进制文件，只要安装了能够将 ARM 转换为 x86 的 native bridge，它就可以在 x86 系统上运行。这对于引导那些架构不受应用商店中大多数原生应用支持的设备来说非常有用。

关键设计点：

1. **AOSP 定义了接口，但并不提供转换器。**`libnativebridge` 库是*宿主侧胶水*；真正的转换引擎是在运行时加载的独立 `.so` 文件。
2. **桥是针对每个进程的。**每个由 Zygote fork 出来的应用进程都可以（或不可以）加载一个桥。
3. **桥对应用来说是透明的。**一旦加载，`System.loadLibrary()` 和 JNI 调用就会像库是原生的一样工作。

### 19.1.2  源码布局

```
art/libnativebridge/
    Android.bp                     # Build rules
    README.md                      # Overview
    include/
        nativebridge/
            native_bridge.h        # Public C header -- THE interface
    native_bridge.cc               # Implementation
    native_bridge_lazy.cc          # Lazy-loading shim
    libnativebridge.map.txt        # Symbol exports
    tests/                         # Unit tests
    nb-diagram.png                 # Integration diagram
```

### 19.1.3  NativeBridgeCallbacks 结构体

ART 与桥实现之间的核心契约是 `NativeBridgeCallbacks` 结构体。任何桥实现都必须导出一个名为 `NativeBridgeItf` 的此类型的全局符号。ART 通过 `dlsym` 发现它：

```c
// art/libnativebridge/native_bridge.cc, line 73
static constexpr const char* kNativeBridgeInterfaceSymbol = "NativeBridgeItf";
```

该结构体定义在 `art/libnativebridge/include/nativebridge/native_bridge.h`（第 188-431 行）中。下面是完整的回调表，以及每个字段引入的版本：

```c
// art/libnativebridge/include/nativebridge/native_bridge.h
struct NativeBridgeCallbacks {
  // ---- Version 1 (Android L) ----
  uint32_t version;

  bool (*initialize)(const struct NativeBridgeRuntimeCallbacks* runtime_cbs,
                     const char* private_dir, const char* instruction_set);
  void* (*loadLibrary)(const char* libpath, int flag);
  void* (*getTrampoline)(void* handle, const char* name,
                         const char* shorty, uint32_t len);       // deprecated v7
  bool (*isSupported)(const char* libpath);
  const struct NativeBridgeRuntimeValues* (*getAppEnv)(
      const char* instruction_set);

  // ---- Version 2 (signal handling) ----
  bool (*isCompatibleWith)(uint32_t bridge_version);
  NativeBridgeSignalHandlerFn (*getSignalHandler)(int signal);

  // ---- Version 3 (namespace support) ----
  int (*unloadLibrary)(void* handle);
  const char* (*getError)();
  bool (*isPathSupported)(const char* library_path);
  bool (*unused_initAnonymousNamespace)(const char*, const char*);
  struct native_bridge_namespace_t* (*createNamespace)(...);
  bool (*linkNamespaces)(...);
  void* (*loadLibraryExt)(const char* libpath, int flag,
                          struct native_bridge_namespace_t* ns);

  // ---- Version 4 (vendor namespace) ----
  struct native_bridge_namespace_t* (*getVendorNamespace)();

  // ---- Version 5 (runtime namespaces, Android Q) ----
  struct native_bridge_namespace_t* (*getExportedNamespace)(
      const char* name);

  // ---- Version 6 (pre-zygote-fork) ----
  void (*preZygoteFork)();

  // ---- Version 7 (critical native) ----
  void* (*getTrampolineWithJNICallType)(void* handle, const char* name,
      const char* shorty, uint32_t len, enum JNICallType jni_call_type);
  void* (*getTrampolineForFunctionPointer)(const void* method,
      const char* shorty, uint32_t len, enum JNICallType jni_call_type);

  // ---- Version 8 (function pointer identification) ----
  bool (*isNativeBridgeFunctionPointer)(const void* method);
};
```

每个后续版本都是累加扩展——新的函数指针被追加到结构体的末尾，`version` 字段告诉宿主库哪些回调可以安全调用。

### 19.1.4  版本历史

| 版本 | Android | 关键新增 |
|---------|---------|--------------|
| 1 | L (5.0) | 基本加载和跳板 |
| 2 | L MR1 | 信号处理委托 |
| 3 | N (7.0) | 链接器命名空间支持 |
| 4 | O (8.0) | 供应商命名空间 |
| 5 | Q (10) | 导出命名空间查找 |
| 6 | R (11) | 用于应用 zygote 清理的 `preZygoteFork` |
| 7 | S (12) | `@CriticalNative` JNI 调用类型 |
| 8 | T (13+) | `isNativeBridgeFunctionPointer` |

`native_bridge.cc` 中的版本枚举（第 115-132 行）：

```c
enum NativeBridgeImplementationVersion {
  DEFAULT_VERSION = 1,
  SIGNAL_VERSION = 2,
  NAMESPACE_VERSION = 3,
  VENDOR_NAMESPACE_VERSION = 4,
  RUNTIME_NAMESPACE_VERSION = 5,
  PRE_ZYGOTE_FORK_VERSION = 6,
  CRITICAL_NATIVE_SUPPORT_VERSION = 7,
  IDENTIFY_NATIVELY_BRIDGED_FUNCTION_POINTERS_VERSION = 8,
};
```

### 19.1.5  NativeBridgeRuntimeCallbacks——ART 的反向通信

桥并不是单向的。ART 会在初始化期间将一个 `NativeBridgeRuntimeCallbacks` 结构体传递给桥，从而使转换器能够从 ART 查询方法信息：

```c
// art/libnativebridge/include/nativebridge/native_bridge.h, lines 434-465
struct NativeBridgeRuntimeCallbacks {
  const char* (*getMethodShorty)(JNIEnv* env, jmethodID mid);
  uint32_t (*getNativeMethodCount)(JNIEnv* env, jclass clazz);
  uint32_t (*getNativeMethods)(JNIEnv* env, jclass clazz,
                               JNINativeMethod* methods,
                               uint32_t method_count);
};
```

**shorty** 是方法签名的一种紧凑表示形式：`V` 表示 void，`I` 表示 int，`L` 表示对象引用，`J` 表示 long，等等。桥需要这些信息来构建正确的、遵守调用约定的**跳板（trampoline）**——即那些负责在宿主和客户寄存器布局之间调度参数的包装函数。

### 19.1.6  状态机

桥会经历一个严格的状态机：

```mermaid
stateDiagram-v2
    [*] --> kNotSetup
    kNotSetup --> kOpened : LoadNativeBridge
    kNotSetup --> kClosed : empty filename or error
    kOpened --> kPreInitialized : PreInitializeNativeBridge
    kPreInitialized --> kInitialized : InitializeNativeBridge
    kPreInitialized --> kClosed : init failure
    kInitialized --> kClosed : UnloadNativeBridge
    kOpened --> kClosed : UnloadNativeBridge
```

摘自 `native_bridge.cc`（第 75-81 行）：

```c
enum class NativeBridgeState {
  kNotSetup,           // Initial state.
  kOpened,             // After successful dlopen.
  kPreInitialized,     // After successful pre-initialization.
  kInitialized,        // After successful initialization.
  kClosed              // Closed or errors.
};
```

### 19.1.7  加载序列——启动期间发生了什么

完整的加载序列如下：

```mermaid
sequenceDiagram
    participant ART as ART Runtime
    participant NB as libnativebridge
    participant Bridge as Bridge .so (e.g. libberberis_riscv64.so)

    ART->>NB: LoadNativeBridge("libberberis_riscv64.so", runtime_cbs)
    NB->>NB: NativeBridgeNameAcceptable() -- validate filename
    NB->>Bridge: OpenSystemLibrary() → dlopen()
    NB->>Bridge: dlsym("NativeBridgeItf")
    NB->>Bridge: isCompatibleWith(NAMESPACE_VERSION)
    NB->>NB: state = kOpened

    ART->>NB: PreInitializeNativeBridge(app_data_dir, isa)
    NB->>NB: Create code_cache dir
    NB->>NB: state = kPreInitialized

    Note over ART: Zygote forks app process

    ART->>NB: InitializeNativeBridge(env, isa)
    NB->>Bridge: callbacks->initialize(runtime_cbs, code_cache, isa)
    NB->>NB: SetupEnvironment() -- set os.arch
    NB->>NB: state = kInitialized
```

下面我们逐步分析最重要的函数 `LoadNativeBridge`，它来自 `native_bridge.cc`（第 227-291 行）：

```c
bool LoadNativeBridge(const char* nb_library_filename,
                      const NativeBridgeRuntimeCallbacks* runtime_cbs) {
  // ...
  if (!NativeBridgeNameAcceptable(nb_library_filename)) {
    CloseNativeBridge(true);
  } else {
    void* handle = OpenSystemLibrary(nb_library_filename, RTLD_LAZY);
    if (handle != nullptr) {
      g_callbacks = reinterpret_cast<NativeBridgeCallbacks*>(
          dlsym(handle, kNativeBridgeInterfaceSymbol));
      if (g_callbacks != nullptr) {
        if (isCompatibleWith(NAMESPACE_VERSION)) {
          g_native_bridge_handle = handle;
        } else {
          // reject incompatible version
        }
      }
    }
    // ...
    g_runtime_callbacks = runtime_cbs;
    g_state = NativeBridgeState::kOpened;
  }
  return g_state == NativeBridgeState::kOpened;
}
```

关键观察点：

1. 文件名会逐字符进行验证——只允许 `[a-zA-Z0-9._-]`，且第一个字符必须是字母（第 175 行）。
2. `OpenSystemLibrary` 在设备上使用 `android_dlopen_ext` 从系统命名空间打开，在主机上则使用普通的 `dlopen`（第 41-61 行）。
3. 兼容性会对照 `NAMESPACE_VERSION`（3）进行检查——在现代 AOSP 中，古老的 v1/v2 桥会被拒绝。

### 19.1.8  NeedsNativeBridge——ISA 检查

当 Zygote 准备加载某个库时，它首先会询问是否需要桥：

```c
// native_bridge.cc, line 293
bool NeedsNativeBridge(const char* instruction_set) {
  return strncmp(instruction_set, ABI_STRING,
                 strlen(ABI_STRING) + 1) != 0;
}
```

`ABI_STRING` 是宿主架构的编译时常量（例如 `"x86_64"`）。如果应用的 ISA 是 `"riscv64"` 而设备是 `x86_64`，该函数会返回 `true`，ART 就会通过桥来路由库的加载。

### 19.1.9  跳板分派

跳板机制是 JNI 调用跨越 ISA 边界的方式。当 ART 解析一个 native 方法时，它会调用：

```c
// native_bridge.cc, lines 477-494
void* NativeBridgeGetTrampoline2(
    void* handle, const char* name, const char* shorty,
    uint32_t len, JNICallType jni_call_type) {
  // ...
  if (isCompatibleWith(CRITICAL_NATIVE_SUPPORT_VERSION)) {
    return g_callbacks->getTrampolineWithJNICallType(
        handle, name, shorty, len, jni_call_type);
  }
  return g_callbacks->getTrampoline(handle, name, shorty, len);
}
```

`JNICallType` 枚举区分了以下两种情况：

- `kJNICallTypeRegular` (1)——标准 JNI，带有 `JNIEnv*` 以及 `jobject` / `jclass` 隐式参数。
- `kJNICallTypeCriticalNative` (2)——`@CriticalNative` 方法，没有 JNI 开销，也没有隐式参数。

版本 7 专门添加了 `getTrampolineWithJNICallType`，这是因为 `@CriticalNative` 方法的调用约定有着根本的不同——它们不传递 `JNIEnv*` 或 `jobject`，桥绝不能注入这些参数。

### 19.1.10  链接器命名空间集成

从版本 3 开始，native bridge 会镜像 Android 的链接器命名空间系统。`NativeBridgeCallbacks` 中的每个与命名空间相关的函数，都在动态链接器中有一个完全对应的部分：

| NativeBridge 回调 | 动态链接器等价物 |
|---|---|
| `createNamespace` | `android_create_namespace` |
| `linkNamespaces` | `android_link_namespaces` |
| `loadLibraryExt` | `android_dlopen_ext` |
| `getExportedNamespace` | `android_get_exported_namespace` |

这种并行设计确保了客户库能看到与宿主库相同的隔离边界——供应商代码无法访问平台内部，平台库与应用库是分离的。

命名空间操作全部受到版本检查的控制：

```c
// native_bridge.cc, lines 571-591
native_bridge_namespace_t* NativeBridgeCreateNamespace(...) {
  if (NativeBridgeInitialized()) {
    if (isCompatibleWith(NAMESPACE_VERSION)) {
      return g_callbacks->createNamespace(...);
    }
  }
  return nullptr;
}
```

### 19.1.11  构建配置

库名称是在产品配置期间通过系统属性设置的。摘自 `frameworks/libs/binary_translation/enable_riscv64_to_x86_64.mk`（第 24-25 行）：

```makefile
PRODUCT_SYSTEM_PROPERTIES += \
    ro.dalvik.vm.native.bridge=libberberis_riscv64.so
```

其他相关属性：

```makefile
PRODUCT_SYSTEM_PROPERTIES += \
    ro.dalvik.vm.isa.riscv64=x86_64 \
    ro.enable.native.bridge.exec=1
```

`ro.dalvik.vm.isa.riscv64=x86_64` 会告诉包管理器哪个宿主 ISA 可以翻译 `riscv64` 客户代码。`ro.enable.native.bridge.exec=1` 则会为非 Android 可执行文件启用独立的程序运行器。

### 19.1.12  架构图

NativeBridge 层的完整架构：

```mermaid
graph TB
    subgraph "App Process"
        APP["Java / Kotlin App"]
        ART["ART Runtime"]
        NB["libnativebridge.so"]
        BRIDGE["Bridge .so<br/>(e.g. libberberis_riscv64.so)"]
        GUEST_LIB["Guest .so<br/>(e.g. libgame.so, riscv64)"]
    end

    APP -->|"System.loadLibrary()"| ART
    ART -->|"NeedsNativeBridge()?"| NB
    NB -->|"callbacks->loadLibraryExt()"| BRIDGE
    BRIDGE -->|"guest linker dlopen"| GUEST_LIB
    ART -->|"native method call"| NB
    NB -->|"callbacks->getTrampoline()"| BRIDGE
    BRIDGE -->|"trampoline → translate → execute"| GUEST_LIB

    style NB fill:#e1f5fe
    style BRIDGE fill:#fff3e0
    style GUEST_LIB fill:#fce4ec
```

---
## 19.2  Berberis：Google 的二进制翻译器

### 19.2.1  概述

**Berberis** 是 Google 对 NativeBridge 接口的开源参考实现。它是一个动态二进制翻译器（dynamic binary translator），能让包含 RISC-V 64 位原生代码的 Android 应用在 x86_64 设备或模拟器上运行。

摘自 `frameworks/libs/binary_translation/README.md`（第 1 行）：

> 动态二进制翻译器，用于在 x86_64 设备或模拟器上运行包含 riscv64 原生代码的 Android 应用。

“Berberis”这个名字来源于一个灌木属。该项目的公共邮件列表为 `berberis-discuss@googlegroups.com`。

源码树位于：

```
frameworks/libs/binary_translation/
```

### 19.2.2  目录映射

在 Android 17 中，二进制翻译树进行了重组：所有构成 CPU 模拟核心的模块都移到了一个新的顶层 `cpu_emulation/` 目录下（提交 “cpu_emulation: consolidate modules under new directory”，`Bug: 476465845`）。在迁移之前，解码器（decoder）、解释器（interpreter）、两个即时编译（JIT）层、中间表示（IR）后端、汇编器（assembler）以及内联函数（intrinsics）各自位于顶层；现在它们成为 `cpu_emulation/` 下的同级目录，这明确了*模拟客户 CPU 的引擎*与*承载它的运行时*之间的边界。翻译调度器本身也从 `runtime/` 中分离出来，放到自己的 `cpu_emulation/translator/` 模块中。第 19.8 节将介绍位于其中的三层引擎。

```
frameworks/libs/binary_translation/
    Android.bp              # Top-level build
    README.md               # Getting started (238 lines)
    OWNERS
    berberis_config.mk      # Product package lists
    enable_riscv64_to_x86_64.mk  # Product configuration

    # ---- CPU Emulation Core (Android 17 consolidation) ----
    cpu_emulation/
        decoder/            # Instruction decoder (RISC-V → IR)
            include/berberis/decoder/riscv64/
                decoder.h   # Template-based decoder (2374 lines)
        interpreter/        # Instruction-by-instruction interpreter
            riscv64/
                interpreter-main.cc
                interpreter.h
                interpreter-demultiplexers.cc
                interpreter-V*.cc   # Vector instruction handlers
        lite_translator/    # Lightweight JIT: riscv64 → x86_64
            riscv64_to_x86_64/
                lite_translator.cc
                lite_translate_region.cc
        heavy_optimizer/    # Optimizing JIT (region-based)
            riscv64/
        translator/         # Tier dispatcher (split out of runtime/ in 17)
            include/berberis/translator/translator.h
            riscv64/
                translator.cc            # Arch-independent init
                translator_x86_64.cc     # Three-tier dispatch (host=x86_64)
                translator_arm64.cc       # Interpreter-only (host=arm64)
        backend/            # x86_64 code generation (IR → machine code)
            x86_64/
            common/
            gen_lir.py      # LIR generation script
        assembler/          # x86_64 / RISC-V assembler
        code_gen_lib/       # Per direction code-gen helpers (riscv64_to_x86_64, arm64_to_x86_64, ...)
        intrinsics/         # Optimized instruction implementations
        insn_tests/         # Per-ISA instruction conformance tests
    exec_region/            # Executable memory management

    # ---- Guest Environment ----
    guest_state/            # CPU register state
        riscv64/
            include/berberis/guest_state/
                guest_state_arch.h   # RISC-V register definitions
        include/berberis/guest_state/
            guest_addr.h            # GuestAddr type
            guest_state_opaque.h    # ThreadState interface
    guest_abi/              # ABI conversion (calling conventions)
        riscv64/
    guest_loader/           # ELF loading for guest binaries
        guest_loader.cc     # Main loader logic
        app_process.cc      # Guest app_process handling
    guest_os_primitives/    # Thread management, signals, mmap

    # ---- JNI Bridge ----
    jni/                    # JNI trampoline generation
        jni_trampolines.cc
        guest_jni_trampolines.cc
        gen_jni_trampolines.py
        api.json

    # ---- Native Bridge Integration ----
    native_bridge/          # NativeBridgeCallbacks implementation
        native_bridge.cc    # The NativeBridgeItf export
        native_bridge.h     # Local copy of callback struct

    # ---- API Proxies ----
    android_api/            # Host-side proxy implementations
        libEGL/   libGLESv1_CM/   libGLESv2/   libGLESv3/
        libaaudio/  libamidi/  libandroid/  libandroid_runtime/
        libbinder_ndk/  libc/  libcamera2ndk/  libjnigraphics/
        libm/  libmediandk/  libnativehelper/  libnativewindow/
        libneuralnetworks/  libvulkan/  libOpenMAXAL/
        libOpenSLES/  libwebviewchromium_plat_support/

    # ---- Supporting Infrastructure ----
    proxy_loader/           # Proxy library discovery & loading
    runtime/                # Initialization, guest entry, per-direction subdirs
    runtime_primitives/     # Translation cache, trampolines
    calling_conventions/    # ABI parameter passing rules
    kernel_api/             # Syscall emulation
    native_activity/        # ANativeActivity wrapping
    tiny_loader/            # Lightweight ELF loader
    program_runner/         # Standalone binary runner
    base/                   # Utility library
    device_arch_info/       # Architecture information
    tools/                  # Development utilities
    tests/                  # Integration tests
    test_utils/             # Test infrastructure
    prebuilt/               # Prebuilt binaries
    docs/                   # Internal documentation
    instrument/             # Instrumentation support
```

### 19.2.3  翻译流水线

Berberis 采用多层翻译策略：

```mermaid
graph LR
    GUEST["Guest RISC-V<br/>instruction bytes"] --> DECODE["Decoder<br/>(template)"]
    DECODE --> INTERP["Interpreter<br/>(single-step)"]
    DECODE --> LITE["Lite Translator<br/>(basic JIT)"]
    DECODE --> HEAVY["Heavy Optimizer<br/>(optimizing JIT)"]

    INTERP --> EXEC["Execute on<br/>host x86_64"]
    LITE --> HOSTCODE["x86_64 machine code"]
    HEAVY --> HOSTCODE
    HOSTCODE --> EXEC

    style DECODE fill:#e8f5e9
    style INTERP fill:#fff3e0
    style LITE fill:#e3f2fd
    style HEAVY fill:#f3e5f5
```

**第 1 层 — 解释器（Interpreter）：** 每条客户指令逐条解码并执行。这是回退路径，也最容易维护。它处理所有指令，包括不常见的向量操作。

**第 2 层 — 轻量翻译器（Lite Translator）：** 一个轻量级 JIT 编译器，将短区域的 RISC-V 代码翻译为 x86_64 机器码。开销比解释器低，但生成的代码优化程度较低。

**第 3 层 — 重量优化器（Heavy Optimizer）：** 一个基于区域的优化 JIT，执行寄存器分配、死代码消除等经典编译器优化。用于热代码路径。

### 19.2.4  解码器

解码器是一个 C++ 模板类，接受一个 `InsnConsumer` 类型参数。相同的解码器模板同时为解释器（其中消费者立即执行语义）和翻译器（其中消费者生成宿主机指令）提供支持。

摘自 `frameworks/libs/binary_translation/cpu_emulation/decoder/include/berberis/decoder/riscv64/decoder.h`（第 35-37 行）：

```cpp
template <class InsnConsumer>
class Decoder {
 public:
  explicit Decoder(InsnConsumer* insn_consumer)
      : insn_consumer_(insn_consumer) {}
```

解码器为每个 RISC-V 操作码族定义了枚举。以下是 `OpOpcode` 枚举的示例（第 92-127 行）：

```cpp
enum class OpOpcode : uint16_t {
  kAdd = 0b0000'000'000,
  kSub = 0b0100'000'000,
  kSll = 0b0000'000'001,
  kSlt = 0b0000'000'010,
  kXor = 0b0000'000'100,
  kSrl = 0b0000'000'101,
  kSra = 0b0100'000'101,
  kOr  = 0b0000'000'110,
  kAnd = 0b0000'000'111,
  kMul = 0b0000'001'000,
  kDiv = 0b0000'001'100,
  // ... Zba/Zbb/Zbs bit-manipulation extensions
  kSh1add = 0b0010'000'010,
  kSh2add = 0b0010'000'100,
  kSh3add = 0b0010'000'110,
  kBclr   = 0b0100'100'001,
  kBext   = 0b0100'100'101,
  // ...
};
```

解码器支持：

- **RV64GCV**：基本整数、乘/除、原子、压缩、单/双精度浮点以及向量扩展。
- **Zba/Zbb/Zbs**：位操作扩展（地址生成、基本位操作、单比特操作）。
- **压缩指令**：16 位编码，解码器会透明地将其展开。

### 19.2.5  解释器

解释器是最简单的执行后端。在 `frameworks/libs/binary_translation/cpu_emulation/interpreter/riscv64/interpreter-main.cc` 中：

```cpp
void InterpretInsn(ThreadState* state) {
  GuestAddr pc = state->cpu.insn_addr;

  Interpreter interpreter(state);
  SemanticsPlayer sem_player(&interpreter);
  Decoder decoder(&sem_player);
  uint8_t insn_len = decoder.Decode(ToHostAddr<const uint16_t>(pc));
  interpreter.FinalizeInsn(insn_len);
}
```

执行模型：

1. 从客户 CPU 状态读取 `insn_addr`。
2. 将 `Interpreter` 包装在一个 `SemanticsPlayer` 中，该播放器将解码字段映射到语义操作。
3. 将 `SemanticsPlayer` 提供给 `Decoder` 模板。
4. 解码器调用相应的 `SemanticsPlayer` 方法，该方法再调用 `Interpreter` 方法，进而读/写 `ThreadState` 中的客户寄存器。
5. `FinalizeInsn` 将程序计数器推进 `insn_len` 字节。

这是一个经典的**解码-分发（decode-dispatch）**解释器。对于向量指令，实现被拆分到多个文件中：

```
interpreter-VLoadIndexedArgs.cc
interpreter-VLoadStrideArgs.cc
interpreter-VLoadUnitStrideArgs.cc
interpreter-VOpFVfArgs.cc
interpreter-VOpFVvArgs.cc
interpreter-VOpIViArgs.cc
interpreter-VOpIVvArgs.cc
interpreter-VOpIVxArgs.cc
interpreter-VOpMVvArgs.cc
interpreter-VOpMVxArgs.cc
interpreter-VStoreIndexedArgs.cc
interpreter-VStoreStrideArgs.cc
interpreter-VStoreUnitStrideArgs.cc
```

摘自 README：

> 支持的扩展包括 Zb*（位操作）以及 Zv（向量）的大部分。一些不太常用的向量指令尚未实现，但 Android CTS 和一些 Android 应用可以在当前已实现的指令集上运行。

### 19.2.6  客户状态

客户 CPU 状态是保存 RISC-V 内核寄存器文件的基础数据结构。它按架构定义。

摘自 `frameworks/libs/binary_translation/guest_state/include/berberis/guest_state/guest_addr.h`：

```cpp
using GuestAddr = uintptr_t;

constexpr GuestAddr kNullGuestAddr = {};

template <typename T>
inline GuestAddr ToGuestAddr(T* addr) {
  return reinterpret_cast<GuestAddr>(addr);
}

template <typename T>
inline T* ToHostAddr(GuestAddr addr) {
  return reinterpret_cast<T*>(addr);
}
```

由于 Berberis 目前针对 64 位客户运行在 64 位宿主机上，`GuestAddr` 就是 `uintptr_t` —— 客户与宿主机指针大小相同。这大大简化了地址空间映射。

RISC-V 的 `CPUState` 定义在一个共享头文件中（由 `native_bridge_support` 包含），并在 `guest_state/riscv64/include/berberis/guest_state/guest_state_arch.h` 中用方便的访问器进行包装。

寄存器文件：

```cpp
constexpr uint32_t kNumGuestRegs = std::size(CPUState{}.x);     // 32
constexpr uint32_t kNumGuestFpRegs = std::size(CPUState{}.f);   // 32
```

RISC-V 的 ABI 命名寄存器常量（第 213-244 行）：

```cpp
constexpr uint8_t RA  = 1;    // Return address
constexpr uint8_t SP  = 2;    // Stack pointer
constexpr uint8_t GP  = 3;    // Global pointer
constexpr uint8_t TP  = 4;    // Thread pointer
constexpr uint8_t T0  = 5;    // Temporary 0
constexpr uint8_t A0  = 10;   // Argument 0 / return value
constexpr uint8_t A1  = 11;   // Argument 1 / return value
constexpr uint8_t A7  = 17;   // Argument 7 (syscall number)
constexpr uint8_t S0  = 8;    // Saved 0 / frame pointer
```

模板化的寄存器访问：

```cpp
template <uint8_t kIndex>
inline uint64_t GetXReg(const CPUState& state) {
  static_assert(kIndex > 0);   // x0 is hardwired to zero
  static_assert(kIndex < std::size(CPUState{}.x));
  return state.x[kIndex];
}

template <uint8_t kIndex>
inline void SetXReg(CPUState& state, uint64_t val) {
  static_assert(kIndex > 0);
  static_assert(kIndex < std::size(CPUState{}.x));
  state.x[kIndex] = val;
}
```

`ThreadState` 结构体包装了 `CPUState` 并添加了进程级别的元数据：

```cpp
// guest_state/riscv64/include/berberis/guest_state/guest_state_arch.h
struct ThreadState {
  CPUState cpu;
  alignas(config::kScratchAreaAlign)
      uint8_t intrinsics_scratch_area[config::kScratchAreaSize];
  GuestThread* thread;
  std::atomic<uint_least8_t> pending_signals_status;
  GuestThreadResidence residence;
  void* instrument_data;
  void* thread_state_storage;
};
```

`residence` 字段跟踪线程当前是在已生成（已翻译）代码内部还是外部执行 —— 这对信号处理和垃圾回收安全点至关重要。

RISC-V 的 CSR（控制与状态寄存器，Control and Status Register）支持：

```cpp
enum class CsrName {
  kFFlags = 0b00'00'0000'0001,   // FP exception flags
  kFrm    = 0b00'00'0000'0010,   // FP rounding mode
  kFCsr   = 0b00'00'0000'0011,   // FP control/status
  kVstart = 0b00'00'0000'1000,   // Vector start index
  kVxsat  = 0b00'00'0000'1001,   // Vector fixed-point saturation
  kVxrm   = 0b00'00'0000'1010,   // Vector fixed-point rounding mode
  kVcsr   = 0b00'00'0000'1111,   // Vector control/status
  kCycle  = 0b11'00'0000'0000,   // Cycle counter (read-only)
  kVl     = 0b11'00'0010'0000,   // Vector length (read-only)
  kVtype  = 0b11'00'0010'0001,   // Vector type (read-only)
  kVlenb  = 0b11'00'0010'0010,   // Vector length in bytes (read-only)
};
```

### 19.2.7  客户加载器（Guest Loader）

`GuestLoader` 类负责加载客户 ELF 二进制文件。它处理三种文件：主可执行文件、VDSO（虚拟动态共享对象）和动态链接器。

摘自 `frameworks/libs/binary_translation/guest_loader/include/berberis/guest_loader/guest_loader.h`：

```cpp
class GuestLoader {
 public:
  static GuestLoader* StartAppProcessInNewThread(std::string* error_msg);
  static void StartExecutable(const char* main_executable_path,
                               const char* vdso_path,
                               const char* loader_path,
                               size_t argc, const char* argv[],
                               char* envp[], std::string* error_msg);
  static GuestLoader* GetInstance();

  void* DlOpen(const char* libpath, int flags);
  void* DlOpenExt(const char* libpath, int flags,
                   const android_dlextinfo* extinfo);
  GuestAddr DlSym(void* handle, const char* name);
  android_namespace_t* CreateNamespace(...);
  android_namespace_t* GetExportedNamespace(const char* name);
  bool LinkNamespaces(...);
  // ...
};
```

`guest_loader.cc` 中的初始化序列（第 265-341 行）：

```mermaid
sequenceDiagram
    participant NB as NativeBridge
    participant GL as GuestLoader
    participant TL as TinyLoader
    participant VDSO as VDSO ELF
    participant LINKER as Guest Linker

    NB->>GL: CreateInstance(app_process, vdso, linker)
    GL->>TL: LoadFromFile(main_executable)
    GL->>TL: LoadFromFile(vdso)
    GL->>GL: InitializeVdso() -- hook trace, intercept, post_init
    GL->>TL: LoadFromFile(guest_linker)
    GL->>GL: InitializeLinker() -- hook callbacks
    GL->>GL: Store as singleton
    NB->>GL: StartGuestMainThread()
    GL->>GL: std::thread → StartGuestExecutableImpl()
    GL->>GL: InitKernelArgs() -- set up stack
    GL->>GL: ExecuteGuestCall() -- enter translation
```

关键点：

1. **TinyLoader** 是一个极简的 ELF 加载器，使用 `mmap` 和 `kLibraryAlignment` 将客户二进制文件映射到进程地址空间。
2. **VDSO** 为客户到宿主机的回调提供跳板（trampoline），例如跟踪和符号拦截。`InitializeVdso()` 会修补多个 VDSO 符号以调用宿主机函数：
   - `native_bridge_trace` —— 转发到 `TraceCallback`
   - `native_bridge_intercept_symbol` —— 转发到 `InterceptGuestSymbolCallback`
   - `native_bridge_post_init` —— 转发到 `PostInitCallback`
3. **客户链接器**（`linker64`）作为客户代码运行，处理客户库的 `dlopen`、`dlsym` 以及命名空间操作。Berberis 通过 `LinkerCallbacks` 拦截其关键函数。

`LinkerCallbacks` 结构体镜像了 Android 的动态链接器 API：

```cpp
struct LinkerCallbacks {
  using android_create_namespace_fn_t = android_namespace_t* (*)(...);
  using android_dlopen_ext_fn_t = void* (*)(...);
  using android_get_exported_namespace_fn_t =
      android_namespace_t* (*)(const char* name);
  using dlsym_fn_t = void* (*)(void* handle, const char* symbol,
                                const void* caller_addr);
  // ... and more
};
```

### 19.2.8  Berberis 中的 NativeBridge 实现

Berberis 在 `frameworks/libs/binary_translation/native_bridge/native_bridge.cc` 中实现了 NativeBridge 接口。文件底部的关键导出（第 645-668 行）：

```cpp
extern "C" {
android::NativeBridgeCallbacks NativeBridgeItf = {
    kNativeBridgeCallbackVersion,     // 8
    &native_bridge_initialize,
    &native_bridge_loadLibrary,
    &native_bridge_getTrampoline,
    &native_bridge_isSupported,
    &native_bridge_getAppEnv,
    &native_bridge_isCompatibleWith,
    &native_bridge_getSignalHandler,
    &native_bridge_unloadLibrary,
    &native_bridge_getError,
    &native_bridge_isPathSupported,
    &native_bridge_initAnonymousNamespace,
    &native_bridge_createNamespace,
    &native_bridge_linkNamespaces,
    &native_bridge_loadLibraryExt,
    &native_bridge_getVendorNamespace,
    &native_bridge_getExportedNamespace,
    &native_bridge_preZygoteFork,
    &native_bridge_getTrampolineWithJNICallType,
    &native_bridge_getTrampolineForFunctionPointer,
    &native_bridge_isNativeBridgeFunctionPointer,
};
}
```

版本在编译时设定：

```cpp
const constexpr uint32_t kNativeBridgeCallbackMinVersion = 2;
const constexpr uint32_t kNativeBridgeCallbackVersion = 8;
const constexpr uint32_t kNativeBridgeCallbackMaxVersion =
    kNativeBridgeCallbackVersion;
```

### 19.2.9  双命名空间架构

Berberis 为每个逻辑命名空间维护**两个平行的链接器命名空间** —— 一个用于客户库，一个用于宿主机库：

```cpp
// native_bridge/native_bridge.cc, lines 77-81
struct native_bridge_namespace_t {
  android_namespace_t* guest_namespace;
  android_namespace_t* host_namespace;
};
```

这种双命名空间设计至关重要。当 ART 要求桥接器创建命名空间时，Berberis 会同时创建两者：

```cpp
native_bridge_namespace_t* BerberisNativeBridge::CreateNamespace(
    const char* name, ..., native_bridge_namespace_t* parent_ns) {
  auto* host_namespace = android_create_namespace(
      name, ..., parent_ns->host_namespace);
  auto* guest_namespace = guest_loader_->CreateNamespace(
      name, ..., parent_ns->guest_namespace);
  return CreateNativeBridgeNamespace(host_namespace, guest_namespace);
}
```

加载库时，系统首先尝试客户命名空间。如果客户加载器失败（对应客户指令集架构的库不存在），Berberis 会回退到宿主机命名空间：

```cpp
void* BerberisNativeBridge::LoadLibrary(const char* libpath, int flags,
    const native_bridge_namespace_t* ns) {
  void* handle = LoadGuestLibrary(libpath, flags, ns);
  if (handle != nullptr) return handle;

  // Try falling back to host loader.
  handle = android_dlopen_ext(libpath, flags, extinfo);
  if (handle != nullptr) {
    AddHostLibrary(handle);  // Track as host handle
  }
  return handle;
}
```

这种回退机制是必需的：许多应用只提供一种指令集架构的原生库，但某些系统库（如 Chromium 的 webview 支持）可能仅作为宿主机二进制文件提供。

```mermaid
graph TB
    subgraph "Namespace Pair"
        direction LR
        GNS["Guest Namespace<br/>(riscv64 libraries)"]
        HNS["Host Namespace<br/>(x86_64 libraries)"]
    end

    LOAD["LoadLibrary()"]
    LOAD -->|"1. Try guest"| GNS
    GNS -->|"found"| GUEST_LIB["Guest .so"]
    GNS -->|"not found"| HNS
    HNS -->|"found"| HOST_LIB["Host .so"]

    style GNS fill:#e8f5e9
    style HNS fill:#e3f2fd
```

### 19.2.10  JNI 跳板（JNI Trampolines）

JNI 跳板系统是桥接器中最复杂的部分。当 ART 调用客户库中的原生方法时，它会经过一个宿主机端的**跳板（trampoline）**，该跳板：

1. 将宿主机调用约定转换为客户调用约定。
2. 在宿主机和客户表示之间转换 `JNIEnv*` 和 `JavaVM*` 指针。
3. 通过翻译引擎调用客户函数。
4. 将返回值转换回宿主机约定。

摘自 `frameworks/libs/binary_translation/jni/jni_trampolines.cc`：

```cpp
HostCode WrapGuestJNIFunction(GuestAddr pc,
                               const char* shorty,
                               const char* name,
                               bool has_jnienv_and_jobject) {
  const size_t size = strlen(shorty);
  char signature[size + 3];  // env, clazz, trailing zero
  ConvertDalvikShortyToWrapperSignature(
      signature, sizeof(signature), shorty, has_jnienv_and_jobject);
  auto guest_runner = has_jnienv_and_jobject
      ? RunGuestJNIFunction : RunGuestCall;
  return WrapGuestFunctionImpl(pc, signature, guest_runner, name);
}
```

**短名到包装名转换（shorty-to-wrapper conversion）** 将 Dalvik 类型字符映射为包装类型字符：

```cpp
char ConvertDalvikTypeCharToWrapperTypeChar(char c) {
  switch (c) {
    case 'V': return 'v';  // void
    case 'Z': return 'z';  // boolean
    case 'B': return 'b';  // byte
    case 'I': return 'i';  // int
    case 'L': return 'p';  // object → pointer
    case 'J': return 'l';  // long
    case 'F': return 'f';  // float
    case 'D': return 'd';  // double
    // ...
  }
}
```

对于一个短名（shorty）为 `"IIF"` 的 JNI 方法 `jint foo(JNIEnv*, jobject, jint, jfloat)`，包装签名将变为 `"ippif"` —— 返回 int，两个指针（env + jobject），int，float。

**JNIEnv 翻译**尤为复杂。客户 `JNIEnv*` 与宿主机的 `JNIEnv*` 不同，因为函数指针表需要包含跳板，这些跳板能将客户调用转换回宿主机的 JNI 调用。Berberis 维护线程级别的双向映射：

```cpp
GuestType<JNIEnv*> ToGuestJNIEnv(JNIEnv* host_jni_env) {
  // Wrap host JNI functions (once)
  if (g_jni_env_wrapped == 0) {
    WrapJNIEnv(host_jni_env);
    g_jni_env_wrapped = 1;
  }
  // Create per-thread mapping
  std::lock_guard<std::mutex> lock(g_jni_guard_mutex);
  pid_t thread_id = GettidSyscall();
  JNIEnvMapping& mapping = g_jni_env_mappings[thread_id];
  // ... lookup or create mapping
}
```

类似地，`JavaVM*` 也被包装：

```cpp
void WrapJavaVM(void* java_vm) {
  HostCode* vtable = *reinterpret_cast<HostCode**>(java_vm);
  WrapHostFunctionImpl(vtable[3], DoJavaVMTrampoline_DestroyJavaVM, ...);
  WrapHostFunctionImpl(vtable[4], DoJavaVMTrampoline_AttachCurrentThread, ...);
  WrapHostFunctionImpl(vtable[5], DoJavaVMTrampoline_DetachCurrentThread, ...);
  WrapHostFunctionImpl(vtable[6], DoJavaVMTrampoline_GetEnv, ...);
  WrapHostFunctionImpl(vtable[7],
      DoJavaVMTrampoline_AttachCurrentThreadAsDaemon, ...);
}
```

每个 `JavaVM` 虚表条目都被替换为一个在客户与宿主机表示之间进行转换的跳板。

### 19.2.11  JNI_OnLoad 处理

当加载客户库时，桥接器需要拦截 `JNI_OnLoad` 以转换 `JavaVM*` 参数：

```cpp
void RunGuestJNIOnLoad(GuestAddr pc, GuestArgumentBuffer* buf) {
  auto [host_java_vm, reserved] =
      HostArgumentsValues<decltype(JNI_OnLoad)>(buf);
  {
    auto&& [guest_java_vm, reserved] =
        GuestArgumentsReferences<decltype(JNI_OnLoad)>(buf);
    guest_java_vm = ToGuestJavaVM(host_java_vm);
  }
  RunGuestCall(pc, buf);
}

HostCode WrapGuestJNIOnLoad(GuestAddr pc) {
  return WrapGuestFunctionImpl(pc, "ipp", RunGuestJNIOnLoad, "JNI_OnLoad");
}
```

包装器在 JNI 初始化期间注册：

```cpp
void InitializeJNI() {
  RegisterKnownGuestFunctionWrapper("JNI_OnLoad", WrapGuestJNIOnLoad);
}
```

### 19.2.12  跳板请求流程

ART 解析原生方法时的完整流程：

```mermaid
sequenceDiagram
    participant ART as ART Runtime
    participant NB as libnativebridge
    participant BB as Berberis NativeBridge
    participant JNI as JNI Trampolines
    participant TRANS as Translation Engine
    participant GUEST as Guest Code

    ART->>NB: NativeBridgeGetTrampoline2(handle, "nativeAdd", "III", 3, Regular)
    NB->>BB: getTrampolineWithJNICallType(...)
    BB->>BB: DlSym(handle, "nativeAdd") → guest_addr
    BB->>JNI: WrapGuestJNIFunction(guest_addr, "III", "nativeAdd", true)
    JNI->>JNI: ConvertDalvikShortyToWrapperSignature("III" → "ippii")
    JNI->>JNI: WrapGuestFunctionImpl(guest_addr, "ippii", RunGuestJNIFunction)
    JNI-->>ART: Return host function pointer (trampoline)

    Note over ART: Later, when Java calls nativeAdd()...

    ART->>JNI: Call trampoline(JNIEnv*, jobject, int, int)
    JNI->>JNI: ToGuestJNIEnv(host_env)
    JNI->>TRANS: RunGuestCall(guest_addr, argument_buffer)
    TRANS->>GUEST: Decode & execute riscv64 instructions
    GUEST-->>TRANS: Return value in a0
    TRANS-->>JNI: Return value in argument_buffer
    JNI-->>ART: Return jint result
```

### 19.2.13  代理加载器（Proxy Loader）

当客户库调用系统库（如 `libEGL.so` 或 `libc.so`）中存在的函数时，必须将调用重定向到一个宿主机端的**代理（proxy）**来负责指令集架构的翻译。

摘自 `frameworks/libs/binary_translation/proxy_loader/proxy_loader.cc`：

```cpp
bool LoadProxyLibrary(ProxyLibraryBuilder* builder,
                      const char* library_name,
                      const char* proxy_prefix) {
  std::string proxy_name = proxy_prefix;
  proxy_name += library_name;
  void* proxy = dlopen(proxy_name.c_str(), RTLD_NOW | RTLD_LOCAL);
  // ...
  using InitProxyLibraryFunc = void (*)(ProxyLibraryBuilder*);
  InitProxyLibraryFunc init = reinterpret_cast<InitProxyLibraryFunc>(
      dlsym(proxy, "InitProxyLibrary"));
  init(builder);
}

void InterceptGuestSymbol(GuestAddr addr, const char* library_name,
                           const char* name, const char* proxy_prefix) {
  // ...
  if (res.second && !LoadProxyLibrary(&res.first->second, library_name,
                                       proxy_prefix)) {
    FATAL("Unable to load library \"%s\"", library_name);
  }
  res.first->second.InterceptSymbol(addr, name);
}
```

每个系统库都有对应的代理：`libberberis_proxy_libc.so`、`libberberis_proxy_libEGL.so` 等。这些代理从 `android_api/` 子目录构建。

### 19.2.14  运行时初始化

Berberis 运行时通过 `InitBerberis()` 初始化，位于 `frameworks/libs/binary_translation/runtime/berberis.cc`（第 37-55 行）：

```cpp
// runtime/berberis.cc
bool InitBerberisUnsafe() {
  InitLargeMmap();
  InitHostEntries();
  Tracing::Init();
  InitGuestThreadManager();
  InitGuestFunctionWrapper(&IsAddressGuestExecutable);
  InitTranslator();
  InitGuestSignalHandling();
  InitGuestArch();
  return true;
}

void InitBerberis() {
  // C++11 guarantees this is called only once and is thread-safe.
  static bool initialized = InitBerberisUnsafe();
  UNUSED(initialized);
}
```

`static bool` 技巧确保线程安全的一次性初始化（C++11 保证）。`InitTranslator()` 调用会启动三层引擎；在 Android 17 源码树中，它位于整合后的翻译器模块（第 19.8 节），而非 `runtime/` 内。同一文件还暴露了 `PreZygoteForkUnsafe()`，它在 Zygote 派生应用进程之前清除翻译缓存，确保没有过期的编译代码在派生后存活。

当客户代码被覆盖（例如客户内的自修改 JIT 或 `dlclose`）时，运行时会无效化受影响的编译区域。在 Android 17 中，该逻辑位于 `frameworks/libs/binary_translation/runtime/runtime_library/runtime_library.cc`（第 54-59 行）：

```cpp
// runtime/runtime_library/runtime_library.cc
void InvalidateGuestRange(GuestAddr start, GuestAddr end) {
  TranslationCache* cache = TranslationCache::GetInstance();
  cache->InvalidateGuestRange(start, end);
  // ...
  FlushGuestCodeCache();
}
```

`TranslationCache::InvalidateGuestRange` 的实现位于 `frameworks/libs/binary_translation/runtime_primitives/translation_cache.cc`（第 261 行）。

### 19.2.15  带客户状态的崩溃报告

Berberis 提供详细的崩溃报告，包含宿主机和客户两种线程状态。摘自 README 中的 tombstone 示例：

```
ABI: 'x86_64'
Guest architecture: 'riscv64'
```

tombstone 包含 x86_64 宿主机回溯信息：

```
backtrace:
  #00 pc .../libc.so (syscall+24)
  #01 pc .../libberberis_riscv64.so (berberis::RunGuestSyscall+82)
  #02 pc .../libberberis_riscv64.so (berberis::Decoder<...>::DecodeSystem()+133)
  #03 pc .../libberberis_riscv64.so (berberis::Decoder<...>::DecodeBaseInstruction()+831)
  #04 pc .../libberberis_riscv64.so (berberis::InterpretInsn+100)
```

随后是 RISC-V 客户线程信息：

```
Guest thread information for tid: 2896
    pc  00007442942e4e64  ra  00007442ecc88b08
    sp  00007442eced6fc0  gp  000074428dee8000
    a0  0000000000000b3b  a1  0000000000000b50
    a7  0000000000000083
```

以及客户回溯信息：

```
backtrace:
  #00 pc .../riscv64/libc.so (tgkill+4)
  #01 pc .../base.apk!libberberis_jni_tests.so (add42+18)
  #02 pc .../riscv64/libnative_bridge_vdso.so
```

这种双栈追踪对调试极有价值 —— 开发者可以同时看到客户代码中崩溃发生的位置，以及当时翻译器正在做什么。

### 19.2.16  构建 Berberis

摘自 README：

```bash
source build/envsetup.sh
lunch sdk_phone64_x86_64_riscv64-trunk_staging-eng
m berberis_all
```

`sdk_phone64_x86_64_riscv64` 目标是一个带有 RISC-V 二进制翻译支持的 x86_64 模拟器镜像。要构建所有目标：

```bash
mmm frameworks/libs/binary_translation
```

运行一个简单测试：

```bash
out/host/linux-x86/bin/berberis_program_runner_riscv64 \
  out/target/product/emu64xr/testcases/\
  berberis_hello_world_static.native_bridge/x86_64/\
  berberis_hello_world_static
```

### 19.2.17  程序运行器（Program Runner）

`berberis_program_runner_riscv64` 二进制文件是一个独立的宿主机程序，可以在没有完整 Android 环境的情况下运行客户 RISC-V ELF 可执行文件。存在两种变体：

- `berberis_program_runner_riscv64` —— 手动调用
- `berberis_program_runner_binfmt_misc_riscv64` —— 注册为 binfmt_misc 处理器，让内核自动为 RISC-V 二进制文件调用它

安装在设备上的构建产物：

```
system/bin/berberis_program_runner_riscv64
system/bin/berberis_program_runner_binfmt_misc_riscv64
system/etc/binfmt_misc/riscv64_dyn
system/etc/binfmt_misc/riscv64_exe
system/etc/init/berberis.rc
```

---
## 19.3  native_bridge_support 库

### 19.3.1 用途

`native_bridge_support` 库是**客机指令集（guest-ISA）库**，它们针对客机架构进行交叉编译，并随桥接器一起安装。它们提供应用链接所需的客机端对应组件。

当客机应用调用 `malloc()` 时，调用会进入客机指令集的 `libc.so`。该客机 `libc.so` 是一个经过**修改**的版本，会将某些操作通过桥接器路由到主机系统。

**源码路径**：`frameworks/libs/native_bridge_support/`

```
frameworks/libs/native_bridge_support/
    Android.bp
    native_bridge_support.mk    # Package lists (140 lines)
    android_api/                # Guest-side API stubs
        libc/
        app_process/
        linker/
        vdso/
        libEGL/  libGLESv1_CM/  libGLESv2/  libGLESv3/
        ... (26+ subdirectories)
    guest_state/                # Guest CPU state definitions
    guest_state_accessor/       # State accessor utilities
    tools/
```

### 19.3.2 包清单

`native_bridge_support.mk` 是定义哪些库会被纳入启用了原生桥接的构建中的中央清单文件。它导出了几个变量：

```makefile
# frameworks/libs/native_bridge_support/native_bridge_support.mk

# Core infrastructure
NATIVE_BRIDGE_PRODUCT_PACKAGES := \
    libnative_bridge_vdso.native_bridge \
    native_bridge_guest_app_process.native_bridge \
    native_bridge_guest_linker.native_bridge
```

这三个包是任何原生桥接都必需的最低要求：

1. **libnative_bridge_vdso** —— 提供主机回调的客机虚拟动态共享对象（VDSO）。
2. **native_bridge_guest_app_process** —— 客机的 `app_process64` 二进制文件（每个 Android 应用进程的入口点）。
3. **native_bridge_guest_linker** —— 客机的 `linker64`（负责加载客机 `.so` 文件的动态链接器）。

### 19.3.3 两类客机库

该 makefile 区分了两种类别：

**原始客机库** —— 从与主机版本相同的 AOSP 源代码交叉编译而来，未做修改：

```makefile
NATIVE_BRIDGE_ORIG_GUEST_LIBS := \
    libandroidicu.bootstrap \
    libcompiler_rt \
    libcrypto \
    libcutils \
    libdl.bootstrap \
    libdl_android.bootstrap \
    libicu.bootstrap \
    liblog \
    libsqlite \
    libssl \
    libstdc++ \
    libsync \
    libutils \
    libz
```

这些是纯粹的库，不会进行需要指令集特定处理的系统调用。它们可以直接为客机指令集编译，并在无翻译问题的情况下运行。

**修改过的客机库** —— 需要主机端代理支持：

```makefile
NATIVE_BRIDGE_MODIFIED_GUEST_LIBS := \
    libaaudio \
    libamidi \
    libandroid \
    libandroid_runtime \
    libbinder_ndk \
    libc \
    libcamera2ndk \
    libEGL \
    libGLESv1_CM \
    libGLESv2 \
    libGLESv3 \
    libjnigraphics \
    libm \
    libmediandk \
    libnativehelper \
    libnativewindow \
    libneuralnetworks \
    libOpenMAXAL \
    libOpenSLES \
    libvulkan \
    libwebviewchromium_plat_support
```

这 21 个库会与硬件、内核接口或其他主机特定 API 交互。`libc` 和 `libm` 包含系统调用包装器。`libEGL`、`libGLESv2` 和 `libvulkan` 与 GPU 驱动交互。`libaaudio` 与音频 HAL 通信。每个都需要在主机端有相应的代理。

### 19.3.4 构建规则

修改过的客机库采用一种命名约定：

```makefile
NATIVE_BRIDGE_PRODUCT_PACKAGES += \
    $(addprefix libnative_bridge_guest_,\
        $(addsuffix .native_bridge,$(NATIVE_BRIDGE_MODIFIED_GUEST_LIBS)))
```

因此 `libc` 会变成 `libnative_bridge_guest_libc.native_bridge`，它针对客机指令集构建，并安装到 `/system/lib64/riscv64/libc.so`。

原始客机库使用更简单的模式：

```makefile
NATIVE_BRIDGE_PRODUCT_PACKAGES += \
    $(addsuffix .native_bridge,$(NATIVE_BRIDGE_ORIG_GUEST_LIBS))
```

### 19.3.5 APEX 兼容性

该 makefile 包含针对启用了 APEX 的库的变通方案：

```makefile
# If library is APEX-enabled:
#   "libraryname.native_bridge" is not installed anywhere.
#   "libraryname.bootstrap.native_bridge" gets installed into
#   /system/lib/$GUEST_ARCH/
```

这是因为 APEX 库通常安装在 APEX 模块内部（`/apex/com.android.runtime/lib64/`），但原生桥接支持库需要位于传统的 `/system/lib64/riscv64/` 路径下。`.bootstrap` 变体是实现这一点的机制。

### 19.3.6 设备上的布局

在支持 RISC-V 桥接的 x86_64 设备上，客机库安装在以客机指令集命名的子目录下：

```
/system/lib64/riscv64/
    libc.so
    libm.so
    libdl.so
    liblog.so
    libEGL.so
    libGLESv2.so
    libvulkan.so
    libnative_bridge_vdso.so
    ... (30+ libraries)

/system/bin/riscv64/
    app_process64
    linker64

/system/lib64/
    libberberis_riscv64.so              # The bridge itself
    libberberis_proxy_libc.so           # Host-side proxies
    libberberis_proxy_libEGL.so
    libberberis_proxy_libGLESv2.so
    ... (21 proxy libraries)
    libberberis_exec_region.so          # Executable memory manager
```

### 19.3.7 库流程

```mermaid
graph TB
    subgraph "Guest Address Space"
        GAPP["Guest App .so"]
        GLIBC["Guest libc.so<br/>(riscv64, modified)"]
        GVDSO["Guest VDSO"]
    end

    subgraph "Host Address Space"
        PROXY_C["libberberis_proxy_libc.so"]
        HOST_C["Host libc.so<br/>(x86_64)"]
        KERNEL["Linux Kernel"]
    end

    GAPP -->|"malloc()"| GLIBC
    GLIBC -->|"intercept"| GVDSO
    GVDSO -->|"trampoline"| PROXY_C
    PROXY_C -->|"native call"| HOST_C
    HOST_C -->|"syscall"| KERNEL

    style GAPP fill:#fce4ec
    style GLIBC fill:#fce4ec
    style PROXY_C fill:#e3f2fd
    style HOST_C fill:#e3f2fd
```

代理库是延迟加载的。当客机链接器解析修改过的客机库中的符号时，VDSO 会调用 `InterceptGuestSymbol`，这会触发 `LoadProxyLibrary` 加载相应的 `libberberis_proxy_<name>.so`，并注册拦截。

### 19.3.8 Berberis 配置

`berberis_config.mk` 通过定义完整的产品包列表将一切整合在一起：

```makefile
# frameworks/libs/binary_translation/berberis_config.mk
include frameworks/libs/native_bridge_support/native_bridge_support.mk

BERBERIS_PRODUCT_PACKAGES_RISCV64_TO_X86_64 := \
    libberberis_exec_region \
    libberberis_proxy_libEGL \
    libberberis_proxy_libGLESv1_CM \
    libberberis_proxy_libGLESv2 \
    ...
    libberberis_proxy_libwebviewchromium_plat_support \
    berberis_prebuilt_riscv64 \
    berberis_program_runner_binfmt_misc_riscv64 \
    berberis_program_runner_riscv64 \
    libberberis_riscv64
```

### 19.3.9 Berberis 与 NBS 的同步

构建文件中包含明确的同步注释：

```makefile
# Note: keep in sync with `berberis_all_riscv64_to_x86_64_defaults` in
#       frameworks/libs/binary_translation/Android.bp.
```

这条注释在 `native_bridge_support.mk` 中出现了三次（第 31、61、81 行），表明这两个项目紧密耦合，一方的变更必须反映到另一方。
## 19.4  Houdini：Intel 的闭源桥接器

### 19.4.1  背景

**Houdini** 是 Intel 专有的二进制翻译器（binary translator），可使 ARM 原生代码在 x86/x86_64 Android 设备上运行。它最初部署在基于 Intel Atom 的平板电脑和 Chromebook 上，目前仍是生产级 Android 设备中部署最广泛的原生桥接器（native bridge）实现。

与 Berberis 不同，Houdini **不是** AOSP 的一部分。它以 Intel 专有二进制形式分发，由 OEM 厂商集成。

### 19.4.2  相同接口，不同实现

Houdini 实现的 `NativeBridgeCallbacks` 接口与 Berberis 完全相同。它导出的 `NativeBridgeItf` 符号和结构布局也完全一致。激活它的系统属性遵循同样的模式：

```
ro.dalvik.vm.native.bridge=libhoudini.so
```

Berberis 使用 `libberberis_riscv64.so`，而 Houdini 使用 `libhoudini.so`。从 ART 的角度看，两者可以互换。

### 19.4.3  翻译方向

| 翻译器 | 客户机（源） | 宿主机（目标） |
|------------|---------------|---------------|
| Berberis | RISC-V 64 位 | x86_64 |
| Houdini | ARM / ARM64 | x86 / x86_64 |

Houdini 将 ARM（32 位）和 ARM64（64 位）原生代码翻译为在 x86 和 x86_64 宿主机上运行。这与典型的 ARM 服务器场景（x86 代码在 ARM 上运行）正好相反 —— Houdini 是为 Intel 移动平台设计的。

### 19.4.4  架构对比

由于使用相同的接口，两种翻译器共享以下架构模式：

1. **双重链接器命名空间设计（dual linker namespace design）**：两者都维护并行的客户机命名空间和宿主机命名空间，因为 `NativeBridgeCallbacks` 要求实现命名空间操作（`createNamespace`、`linkNamespaces` 等）。

2. **JNI 蹦床（trampoline）生成**：两者都必须基于 JNI 方法的短字符串（shorty strings）生成蹦床，因为 `getTrampoline` / `getTrampolineWithJNICallType` 需要建立客户机与宿主机调用约定之间的映射。

3. **修改过的客户机库**：两者都提供客户机指令集架构（ISA）版本的系统库。Houdini 在 x86 设备上提供 ARM/ARM64 库，而 Berberis 在 x86_64 设备上提供 RISC-V 库。

4. **信号处理器委托（signal handler delegation）**：两者都实现了 `getSignalHandler`，以处理来自翻译代码的信号（尤其是 SIGSEGV）。

5. **Zygote fork 前清理**：两者都实现了 `preZygoteFork`，在进程 fork 之前清理翻译状态。

### 19.4.5  已知差异

尽管接口相同，但实现差异显著：

| 方面 | Berberis | Houdini |
|--------|----------|---------|
| 许可证 | Apache 2.0（开源） | 专有 |
| 客户机 ISA | RISC-V 64 | ARM / ARM64 |
| 宿主机 ISA | x86_64 | x86 / x86_64 |
| 翻译引擎 | 解释器 + JIT（轻量 + 重量） | 专有 JIT |
| 向量支持 | RISC-V V 扩展 | ARM NEON |
| 在 AOSP 中可用 | 是 | 否 |
| 分发形式 | 源代码 | 二进制 Blob |

### 19.4.6  集成点

Houdini 通过相同的系统属性和 init 脚本集成。典型的集成如下所示：

```
# Device configuration
PRODUCT_SYSTEM_PROPERTIES += \
    ro.dalvik.vm.native.bridge=libhoudini.so

# ISA mapping
PRODUCT_SYSTEM_PROPERTIES += \
    ro.dalvik.vm.isa.arm=x86 \
    ro.dalvik.vm.isa.arm64=x86_64
```

包管理器使用 `ro.dalvik.vm.isa.arm` 来判断 ARM 代码可通过翻译在该 x86 设备上运行。当 APK 仅包含 ARM 原生库时，系统知道要提取它们并通过桥接器进行路由。

### 19.4.7  Berberis 作为参考实现

AOSP 代码库明确指出 Berberis 是 NativeBridge 接口的参考实现。AOSP 中的 `native_bridge_support` 库被设计为可与任何遵循 `NativeBridgeCallbacks` 契约的桥接器实现配合使用。`native_bridge_support.mk` 文件定义了库列表，其中不包含任何对 Berberis 的特定引用 —— Houdini 可以（也确实）复用相同的列表。

`native_bridge_support.mk` 中的三处明确的“保持同步”注释表明，无论使用哪种翻译器实现，支持库和翻译器都是作为协调的一对进行设计的。

### 19.4.8  Intel 桥接技术（IBT）

Intel 桥接技术（Intel Bridge Technology）是 Houdini 为现代 Intel 平台演进而来的产物。Houdini 专为 Intel Atom 移动 SoC 设计，而 IBT 则面向运行 Android 的 Intel Core 和 Xeon 处理器（包括支持 Android 应用的 Chrome OS 和 Windows Subsystem for Android）：

| 代数 | 产品 | 目标平台 |
|---|---|---|
| Houdini v1-v6 | Intel Atom 平板/手机 | ARM → x86（32 位） |
| Houdini v7+ | Chromebook、Android-x86 | ARM/ARM64 → x86_64 |
| Intel 桥接技术 | Alder Lake 及更新 | ARM64 → x86_64（桌面级） |

IBT 在 Houdini 基础上进行了改进：

- **混合核心感知（hybrid core awareness）** — 在 Intel 混合架构（Alder Lake、Raptor Lake）上将翻译后的 ARM 代码调度到性能核（P-core）和能效核（E-core）上
- **AVX/AVX2 利用** — 将 ARM NEON SIMD 操作映射到更宽的 Intel 向量指令，以提高吞吐量
- **改进的 JIT 编译** — 对长时间运行的翻译代码进行更积极的优化，将开销差距从约 30%（Houdini）降低至约 10-15%
- **内存模型翻译** — 在 Intel TSO（全序存储，Total Store Order）模型上处理 ARM 的弱序内存模型，并尽可能少地插入内存屏障

IBT 仍然实现相同的 `NativeBridgeCallbacks` 接口，并通过相同的 `ro.dalvik.vm.native.bridge` 系统属性进行配置。

### 19.4.9  Houdini 部署场景

Houdini 及其后续产品部署在多个产品类别中：

```mermaid
graph TB
    subgraph "Houdini / IBT Deployments"
        CHROME["Chrome OS<br/>Android App Support<br/>(ARC++ / ARCVM)"]
        TABLET["Intel Atom Tablets<br/>(Legacy, 2014-2018)"]
        X86_PHONE["Android-x86 Phones<br/>(Asus ZenFone, etc.)"]
        WSA["Windows Subsystem<br/>for Android (retired)"]
        CLOUD["Cloud Android<br/>(x86 servers running<br/>ARM Android apps)"]
    end

    NB["NativeBridgeCallbacks<br/>interface"] --> CHROME
    NB --> TABLET
    NB --> X86_PHONE
    NB --> WSA
    NB --> CLOUD
```

在每种部署中，都遵循相同的模式：Houdini/IBT 被安装为 `libhoudini.so`，客户机 ARM 库放置在 `system/lib/arm/` 和 `system/lib64/arm64/` 中，包管理器在设备的 ABI 列表中公布 ARM ABI 作为回退目标。

---
## 19.5  DigitalisX64: 基于 Berberis 的 ARM64 到 x86_64 转换器

DigitalisX64 是一个开源的 ARM64 到 x86_64 二进制转换器（binary translator），
它构建在 19.2 节所述的 Berberis 引擎之上。Berberis 是 AOSP 内的上游参考实现，
而 DigitalisX64 将其打包为面向 x86_64 模拟器（Goldfish）的可构建发行版，
从而使仅支持 ARM64 的 Android 应用能够在 x86_64 主机环境上运行。
其声明的描述为：

> 基于 Berberis 框架的 arm64 到 x86_64 二进制翻译。

### 19.5.1  源码布局

DigitalisX64 分散在少量仓库中，由顶层的 `repo` 清单（manifest）组装而成：

| 仓库 | 用途 |
|---|---|
| `manifest` | 映射 AOSP 和 DigitalisX64 分支的 `repo` 清单 |
| `digitalis` | 入口点，包含构建/使用文档 |
| `platform_frameworks_libs_binary_translation` | `frameworks/libs/binary_translation/` 处的 Berberis 分支 |
| `device_generic_goldfish` | 配置为使用 DigitalisX64 作为原生桥（native bridge）的模拟器设备目标 |
| `sample_hello_digitalis` | 在 x86_64 主机上演练客户机（guest）ARM64 代码的最小示例 |
| `digitalisx64.github.io` | 项目网站 |

### 19.5.2  构建与运行

该项目固定到 `android-latest-release` AOSP 分支。典型的构建流程如下：

```bash
# Initialize workspace
repo init -u https://github.com/DigitalisX64/manifest -b main
repo sync

# Build for the Goldfish x86_64 target
source build/envsetup.sh
lunch sdk_phone64_x86_64-trunk_staging-userdebug
m
```

lunch 目标会生成包含预装 Berberis 运行时（runtime）的 Goldfish x86_64 系统镜像，
并且配置了 `ro.dalvik.vm.native.bridge`，使得安装在模拟器内的仅 ARM64 的 APK
通过 19.1 节所述的标准 NativeBridge 分派路径经由转换器运行。

### 19.5.3  与 Berberis 和 Houdini 的关系

DigitalisX64 在设计空间中占据与 Houdini（19.4 节）不同的位置：

| 方面 | Houdini / IBT | DigitalisX64 |
|---|---|---|
| 源码 | 闭源（Intel） | 开源（基于 Berberis） |
| 分发 | 预装在授权设备上 | 可通过公开清单复现 |
| 维护者 | Intel | 社区 |
| 主要目标 | 硬件设备和 ChromeOS | x86_64 模拟器 |
| 翻译引擎 | 专有 | Berberis（见 19.2 节） |

由于底层引擎是 Berberis，19.2 节中的架构回顾——解码器（decoder）、
解释器（interpreter）、客户机状态（guest state）、跳板（trampolines）
以及双命名空间加载器（dual-namespace loader）——均适用不变。
DigitalisX64 贡献的是清单、设备树和构建接线，而非一个新的转换器核心。

项目链接：

- 源码：<https://github.com/DigitalisX64>
- 网站：<https://digitalisx64.github.io>

---
## 19.6  Android 模拟器原生桥接（Native Bridge）

Android 模拟器（Goldfish/Ranchu）使用一种独特的原生桥接配置来支持 x86_64 模拟器镜像上的 ARM 应用。这独立于 Houdini（设备侧）和 Berberis（RISC-V）——它使开发者无需完整的 ARM 系统镜像即可在 x86_64 模拟器中测试仅支持 ARM 的应用。

### 19.6.1  板级配置

模拟器在其 BoardConfig 中将 ARM 定义为一种原生桥接架构：

```makefile
# Source: build/make/target/board/generic_x86_64_arm64/BoardConfig.mk:16-32
# Primary architecture: x86_64
TARGET_CPU_ABI := x86_64
TARGET_ARCH := x86_64

# Secondary architecture: x86 (32-bit compat)
TARGET_2ND_CPU_ABI := x86
TARGET_2ND_ARCH := x86

# Native bridge: ARM64 (translated)
TARGET_NATIVE_BRIDGE_ARCH := arm64
TARGET_NATIVE_BRIDGE_ARCH_VARIANT := armv8-a
TARGET_NATIVE_BRIDGE_ABI := arm64-v8a

# Native bridge secondary: ARM (32-bit translated)
TARGET_NATIVE_BRIDGE_2ND_ARCH := arm
TARGET_NATIVE_BRIDGE_2ND_ARCH_VARIANT := armv7-a-neon
TARGET_NATIVE_BRIDGE_2ND_ABI := armeabi-v7a armeabi
```

这会生成一个原生运行 x86/x86_64 代码并可通过原生桥接转换 ARM/ARM64 代码的设备。

### 19.6.2  应用二进制接口（ABI）列表构建

构建系统通过将原生 ABI 放在首位，然后将原生桥接 ABI 作为后备附加，来构建设备的 ABI 列表：

```makefile
# Source: build/make/core/board_config.mk:387-395
# Final ABI list = native ABIs + bridge ABIs
TARGET_CPU_ABI_LIST := x86_64,x86,arm64-v8a,armeabi-v7a,armeabi
#                      ^^^^^^^^^^^^^^ native  ^^^^^^^^^^^^^^^^^^^^^^^^ bridge
```

**顺序至关重要**：包管理器在可用时优先选择原生 x86_64 库，仅在 APK 不包含任何 x86 代码时才通过桥接回退到 ARM。这就是为什么大多数应用在模拟器上以全原生速度运行——只有那些仅包含 ARM 原生库的应用才会经过转换。

### 19.6.3  NDK 翻译包

`ndk_translation_package` Soong 模块为 x86 设备捆绑 ARM 库：

```go
// Source: build/soong/cc/ndk_translation_package.go:29-60
func init() {
    android.RegisterModuleType("ndk_translation_package",
        NdkTranslationPackageFactory)
}

type ndkTranslationPackageProperties struct {
    // ARM/ARM64 libraries that should be bundled for translation
    Native_bridge_deps  proptools.Configurable[[]string]
    // x86/x86_64 libraries that should be bundled alongside
    Device_both_deps    []string
    Device_64_deps      []string
    Device_32_deps      []string
}
```

在构建时，此模块收集 ARM 编译的库并将它们打包到系统镜像中，路径如下：

```
/system/lib/arm/           # 32-bit ARM libraries
/system/lib64/arm64/       # 64-bit ARM64 libraries
```

这些目录镜像了标准库布局，但包含 ARM 架构的二进制文件，由原生桥接在运行时进行翻译。

### 19.6.4  Soong 架构变体

当为带有 ARM 桥接支持的 x86 目标构建时，Soong 的构建系统会为每个模块创建特殊的“原生桥接”变体：

```go
// Illustrative pseudocode (simplified from build/soong/android/arch.go:396-405).
// The real ArchVariation() also has an `else if target.LFI` branch and builds
// the prefix into a local before appending the arch name.
func (target Target) ArchVariation() string {
    var variation string
    if target.NativeBridge {
        variation = "native_bridge_"
    }
    return variation + target.Arch.String()
}
```

对于带有 ARM64 原生桥接的 x86_64 设备，每个原生库会被编译两次：

| 变体 | 架构 | 输出路径 | 用途 |
|---|---|---|---|
| `x86_64` | 原生 x86_64 | `/system/lib64/` | 直接执行 |
| `x86` | 原生 x86 | `/system/lib/` | 32 位兼容 |
| `native_bridge_arm64` | ARM64 | `/system/lib64/arm64/` | 桥接翻译 |
| `native_bridge_arm` | ARM | `/system/lib/arm/` | 桥接翻译 |

### 19.6.5  图形和 Vulkan 桥接支持

原生桥接与图形栈集成，以支持使用 OpenGL ES 或 Vulkan 的 ARM 应用：

```
// Source: frameworks/native/opengl/libs/Android.bp:193
// EGL loader depends on libnativebridge_lazy for bridge-aware GL dispatch

// Source: frameworks/native/vulkan/libvulkan/Android.bp:147
// Vulkan loader integrates with native bridge for cross-architecture dispatch
```

当 ARM 应用调用 OpenGL ES 或 Vulkan 函数时，原生桥接必须翻译调用约定并重定向到宿主 GPU 驱动程序。这通过用于 JNI 调用的相同跳板机制处理（参见 19.2.10 节）。

### 19.6.6  模拟器与设备桥接比较

```mermaid
graph TB
    subgraph Emulator["Android Emulator (x86_64)"]
        E_NATIVE["x86_64 apps<br/>Direct execution"]
        E_BRIDGE["ARM/ARM64 apps<br/>NDK translation package"]
        E_ENGINE["Translation Engine<br/>(built into emulator image)"]
    end

    subgraph Device_Intel["Intel x86 Device"]
        D_NATIVE["x86_64 apps<br/>Direct execution"]
        D_BRIDGE["ARM/ARM64 apps<br/>Houdini / IBT"]
        D_ENGINE["libhoudini.so<br/>(proprietary binary)"]
    end

    subgraph Device_RISCV["RISC-V Device"]
        R_NATIVE["RISC-V apps<br/>Direct execution"]
        R_BRIDGE["x86_64 apps<br/>Berberis"]
        R_ENGINE["libberberis_riscv64.so<br/>(AOSP open source)"]
    end

    E_BRIDGE --> E_ENGINE
    D_BRIDGE --> D_ENGINE
    R_BRIDGE --> R_ENGINE
```

| 方面 | 模拟器桥接 | Houdini / IBT | Berberis | DigitalisX64 |
|---|---|---|---|---|
| **主机** | x86_64 (QEMU) | x86 / x86_64 (裸金属) | x86_64 (裸金属) | x86_64 (QEMU) |
| **客户机** | ARM / ARM64 | ARM / ARM64 | RISC-V 64 | ARM64 |
| **源码** | AOSP 构建系统 | Intel 专有 | AOSP 开源 | 基于 Berberis 的分支 (开源) |
| **配置文件** | `BoardConfig.mk` | 系统属性 | `berberis_config.mk` | `BoardConfig.mk` (分支) + 清单 |
| **库路径** | `system/lib/arm/` | `system/lib/arm/` | `system/lib/riscv64/` | `system/lib64/arm64/` |
| **主要用途** | 开发者测试 | 生产设备 | 未来的 RISC-V 设备 | 开放 ARM64 到 x86_64 的模拟器构建 |

### 19.6.7  翻译生态

所有四种桥接实现——Berberis、Houdini/IBT、模拟器的 NDK 翻译以及 DigitalisX64 社区构建——共享相同的 NativeBridge 接口和相同的运行时集成点。这种统一架构意味着：

1.  **应用开发者无需关心**正在使用哪种桥接——他们的 ARM APK 在所有桥接上运行完全一致
2.  **框架透明地处理回退**——PackageManager 从设备列表中选择最佳的 ABI，仅在必要时使用桥接
3.  **在模拟器上测试可验证真实设备行为**——无论是在 x86 模拟器、带有 Houdini 的 Intel Chromebook 还是 DigitalisX64 构建的模拟器镜像上运行，都行使相同的翻译路径
4.  **单一引擎驱动多个发行版**——Berberis 是 AOSP 内部的上游翻译器，DigitalisX64 将其重用于社区维护的 ARM64 → x86_64 模拟器发行版（参见 19.5 节）

---
## 19.7  RISC-V 与未来

### 19.7.1  AOSP 中的 RISC-V

RISC-V 是 AOSP 二进制翻译（binary translation）叙事的战略重点。虽然 ARM 到 x86 的翻译（Houdini）过去是主要应用场景，但 Google 当前正通过 Berberis 投入于 RISC-V 到 x86_64 的翻译。

RISC-V 的工具链配置位于 `build/soong/cc/config/riscv64_device.go`：

```go
// RISC-V64 device toolchain configuration for Android.
// Flags for RISC-V guest translation:
//   rv64gcv: base + vector + compressed
//   zba_zbb_zbs_zvbb: bit manipulation extensions
riscv64DeviceCflags = append(riscv64DeviceCflags,
    "-march=rv64gcv_zba_zbb_zbs_zvbb",
    // TODO(b/308878650): Remove -mno-implicit-float once Berberis
    // vector translation is mature enough to replace QEMU.
    "-mno-implicit-float",
)
```

`-march=rv64gcv_zba_zbb_zbs_zvbb` 标志指定了：

| 扩展 | 含义 |
|-----------|---------|
| rv64g | 基础 64 位整数 + M（乘法，Multiply） + A（原子操作，Atomic） + F（单精度浮点，Single float） + D（双精度浮点，Double float） |
| c | 压缩指令（Compressed instructions，16 位） |
| v | 向量扩展（Vector extension） |
| zba | 地址生成（位操作，Bit manipulation） |
| zbb | 基本位操作（Basic bit manipulation） |
| zbs | 单比特操作（Single-bit operations） |
| zvbb | 向量位操作（Vector bit manipulation） |

`-mno-implicit-float` 标志是一个变通方案：

```go
// TODO(b/308878650): Remove -mno-implicit-float once Berberis
// vector translation is mature enough to replace QEMU.
"-mno-implicit-float",
```

这段注释揭示了一个重要的战略细节：**Berberis 被定位为运行 RISC-V Android 的 QEMU 继任者**。一旦 Berberis 的向量翻译足够成熟，即可移除为规避 QEMU 限制而设的 `-mno-implicit-float` 变通方案。

### 19.7.2  工具链

RISC-V 工具链在 Soong 构建系统中注册的方式如下：

```go
// Register the riscv64-linux-android toolchain.
func init() {
    pctx.Import("build/soong/cc/config")

    toolchain := &toolchainConfig{
        Target:         android.Target{Riscv64, android.Android, android.Linux},
        Cflags:         riscv64DeviceCflags,
        Ldflags:        "-Wl,-z,max-page-size=4096",
        Triple:         "riscv64-linux-android",
    }
    registerToolchain(toolchain)
}
```

`riscv64-linux-android` 是用于 Android RISC-V 目标的 Clang triple。页面大小设置为 4096 字节（`-Wl,-z,max-page-size=4096`），这与移动设备的典型配置相符。

### 19.7.3  产品配置

RISC-V 桥接是通过产品配置激活的。摘自 `enable_riscv64_to_x86_64.mk`：

```makefile
# Enable RISC-V to x86_64 binary translation through Berberis.
PRODUCT_SOONG_NAMESPACES += vendor/google/berberis
PRODUCT_PACKAGES += \
    berberis \
    berberis-core \
    berberis-guest-libs-riscv64 \
    berberis-host-libs-x86_64 \
    binfmt_misc_riscv64

# Soong config variables
$(call soong_config_set,berberis,translation_arch,riscv64_to_x86_64)
$(call soong_config_set,berberis,build_berberis,true)
```

Soong 配置变量 `berberis.translation_arch=riscv64_to_x86_64` 控制着要构建哪些翻译模块。`BUILD_BERBERIS` 和 `BUILD_BERBERIS_RISCV64_TO_X86_64` 标志则供旧版 Make 构建系统使用。

### 19.7.4  分发产物

为支持 RISC-V 桥接而在设备上安装的完整文件集（`berberis_config.mk`，第 57-130 行）：

**二进制文件：**
```makefile
# Main Berberis binary
PRODUCT_PACKAGES += berberis

# Loader and runtime support
PRODUCT_PACKAGES += berberis-loader
PRODUCT_PACKAGES += berberis-runtime
PRODUCT_PACKAGES += berberis-core
```

**配置文件：**
```makefile
# binfmt_misc registration
PRODUCT_COPY_FILES += \
    vendor/google/berberis/binfmt_misc/riscv64:$(TARGET_COPY_OUT_SYSTEM)/etc/binfmt_misc/riscv64
```

**主机端库（x86_64）：**
```makefile
PRODUCT_PACKAGES += \
    berberis-host-libs-x86_64 \
    berberis-host-runtime-x86_64
```

**客户机端库（RISC-V）：**
```makefile
PRODUCT_PACKAGES += \
    berberis-guest-libs-riscv64 \
    berberis-guest-runtime-riscv64
```

### 19.7.5  binfmt_misc 集成

binfmt_misc 注册文件使得 Linux 内核能够在执行 RISC-V ELF 二进制文件时自动调用 Berberis：

```ini
# binfmt_misc configuration for RISC-V ELF binaries
# Format: <name>:<type>:<offset>:<magic>:<mask>:<interpreter>:<flags>
:riscv64:M::\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\xf3\x00:\xff\xff\xff\xff\xff\xff\xff\x00\xff\xff\xff\xff\xff\xff\xff\xff\xfe\xff\xff\xff:/system/bin/berberis:OC
```

init 脚本 `berberis.rc` 在启动过程中会将这些配置注册到内核的 binfmt_misc 文件系统，从而支持在 shell 中透明地执行 RISC-V 二进制文件。

### 19.7.6  为什么 RISC-V 翻译如此重要

聚焦 RISC-V 代表着一项战略投资：

1. **生态系统引导（Ecosystem bootstrapping）**：RISC-V Android 硬件刚刚兴起，但尚缺应用支持。二进制翻译通过允许 x86_64 设备（如模拟器、开发板）在过渡期内运行 RISC-V 应用，填补了这一缺口。
2. **替代 QEMU**：`riscv64_device.go` 中的注释明确将 Berberis 定位为 RISC-V Android 开发中最终取代 QEMU 的方案。Berberis 运行在 Android 进程模型内，并深度集成 ART，而 QEMU 是开销更高的全系统模拟器。
3. **双向价值**：与 ARM 到 x86 的翻译（让 x86 设备能运行 ARM 应用从而使 x86 硬件获益）不同，RISC-V 翻译还能在 RISC-V 硬件广泛可用之前提供一个开发平台，从而惠及 RISC-V 生态系统。

### 19.7.7  多目标架构

Berberis 的架构支持多对客户机（guest）到主机（host）的翻译组合，在 Android 17 源码树中除了已投产的 RISC-V 到 x86_64 路径外，还包含了另外两个方向的脚手架代码。ARM（32 位）和 ARM64 客户机也分别拥有各自的按架构状态和 ABI 目录：

```text
vendor/google/berberis/
├── guest_state/
│   ├── arch/
│   │   ├── x86_64/      # x86_64 guest state (placeholder)
│   │   ├── arm/         # ARM 32-bit guest state (scaffolding)
│   │   └── arm64/       # ARM64 guest state (scaffolding)
│   └── abi/
│       ├── arm/         # ARM 32-bit syscall ABI
│       └── arm64/       # ARM64 syscall ABI
```

另外还存在一条 RISC-V 运行在 ARM64 *主机* 上的路径，即主机为 ARM64、客户机仍为 RISC-V 的情形。第 19.9 节将详细讲述这两个 ARM64 方向。简要来说：ARM64 相关的工作都只是脚手架，并非生产就绪的代码——ARM64 主机翻译器仅支持解释执行，而 ARM64 客户机系统调用桥接只是一个存根。

```mermaid
graph LR
    subgraph Guests
        RV64[RISC-V Guest]
        ARM32[ARM 32-bit Guest]
        ARM64[ARM64 Guest]
    end

    subgraph Hosts
        X86[X86_64 Host<br/>Production]
        A64[ARM64 Host<br/>Scaffolding]
    end

    RV64 -->|Berberis| X86
    RV64 -->|Interpreter Only| A64
    ARM32 -.->|Scaffolding| X86
    ARM64 -.->|Scaffolding| X86
```

### 19.7.8  扩展支持路线图

RISC-V ISA 采用模块化设计——无需修改基础指令集即可添加新的扩展。目前的 Berberis 解码器已能处理：

- **RV64I**：基础整数指令
- **M**：整数乘除法
- **A**：原子指令（LR/SC、AMO）
- **F/D**：单精度和双精度浮点
- **C**：压缩（16 位）指令
- **V**：向量扩展（大部分指令已支持）
- **Zba/Zbb/Zbs**：位操作

解码器基于枚举的操作码设计使得添加新扩展变得很直接。每个新扩展只需在解码器模板中增加新的枚举值和新的 `Decode*` 方法即可。

---
## 19.8  三层 CPU 模拟引擎

第 19.2.3 节介绍了 Berberis 的**解释器（interpreter）**、**轻量翻译器（lite translator）**和**重度优化器（heavy optimizer）**作为三个执行后端。Android 17 的重组明确了它们之间的关系：所有三个，加上**解码器（decoder）**、**IR 后端**，以及在它们之间做选择的**分发器（dispatcher）**，现在都位于
`frameworks/libs/binary_translation/cpu_emulation/` 之下。本节讲解将各层串联在一起的分发器。

### 19.8.1  翻译器模块

在 Android 17 之前，每区域翻译分发器位于 `runtime/` 库内部。17 的重组将其分离到自己的模块（提交记录 “translator_riscv64: split out from runtime”，`Bug: 476465845`），因此运行时不再依赖完整的代码生成器。公共入口点是
`frameworks/libs/binary_translation/cpu_emulation/translator/include/berberis/translator/translator.h` 中的一个函数：

```cpp
// Translates the given guest region and returns the guest_pc to execute next.
// Translates a single region, possibly installed into the translation cache,
// possibly linking with the previous region. Returns guest_pc to execute next.
GuestPC TranslateAndInstallOrLinkRegion(ThreadState* state, GuestPC guest_pc);
```

与架构无关的一半实现位于
`frameworks/libs/binary_translation/cpu_emulation/translator/riscv64/translator.cc`
（第 88-92 行）。它连接起各宿主的分发器、用于返回宿主的虚拟调用帧，以及解释器：

```cpp
void InitTranslator() {
  InitTranslatorArch();
  InitVirtualCallFrameSlots();
  InterpretInsn = GetInterpretInsn();
}
```

`InitTranslatorArch()` 有两个根据*宿主*架构在构建时选择的定义：一个完整版本在 `translator_x86_64.cc` 中，一个近乎空白的桩在 `translator_arm64.cc` 中。这一分离正是让同一个 RISC-V 前端既可面向 x86_64 也可面向 ARM64 宿主的接缝（第 19.9 节）。

### 19.8.2  翻译模式

x86_64 分发器位于
`frameworks/libs/binary_translation/cpu_emulation/translator/riscv64/translator_x86_64.cc`
（第 50-60 行），它枚举了决定哪一层运行的策略：

```cpp
enum class TranslationMode {
  kInterpretOnly,
  kLiteTranslateOnly,
  kHeavyOptimizeOnly,
  kLiteTranslateThenHeavyOptimize,  // default two-gear
};
```

默认是**双档**（`kLiteTranslateThenHeavyOptimize`）：一个区域首先被轻量翻译，只有热区域之后才被提升到重度优化器。`UpdateTranslationMode()`（第 62-86 行）允许开发者通过配置字符串按名称（`"interpret-only"`、`"two-gear"` 等）覆盖策略，这在将一次错误编译隔离到单个层级时非常宝贵。

### 19.8.3  双档提升

分发器区分两个*档位*（第 88-91 行）：

```cpp
enum class TranslationGear {
  kFirstGear,   // first translation of a region
  kSecondGear,  // promotion of an already-translated region
};
```

第一档在区域首次翻译时运行；第二档在已轻量翻译过的区域被提升时运行。决策逻辑在 `TranslateRegion` 中
（`translator_x86_64.cc`，第 156-229 行）。在双档模式下，第一档调用启用自剖析（self-profiling）的 `TryLiteTranslateAndInstallRegion`，将区域的调用计数器织入生成的代码：

```cpp
// In lite translator injection of per-region counter:
// The counter is incremented every execution; when it overflows
// the region is re-entered at the second gear.
```

注入的计数器在区域每次执行时递增。当它跨越阈值时，区域以第二档重新进入，后者通过 `LockForGearUpTranslation`（第 165 行）获取缓存槽位并运行 `HeavyOptimizeRegion`。每一层报告它产生的代码类型，结果通过 `SetTranslatedAndUnlock`（第 228 行）提交到翻译缓存：

```cpp
// After heavy optimization:
SetTranslatedAndUnlock(region, TranslateResult::kHeavyOptimized);
```

每一层都可以回退到其下一层：轻量翻译器对其无法翻译的指令回退到解释器，重度优化器回退到轻量翻译器或解释器。解释器是最终的兜底，因此任何 JIT 都无法处理的区域仍能正确运行，只是速度慢些。

### 19.8.4  层级提升状态机

在默认双档策略下，一个客户机区域的完整生命周期：

```mermaid
stateDiagram-v2
    [*] --> Interpreted : region entered
    Interpreted --> LiteTranslated : first gear
    LiteTranslated --> LiteTranslated : counter < threshold
    LiteTranslated --> HeavyOptimized : counter ≥ threshold (second gear)
    HeavyOptimized --> HeavyOptimized : stays
    LiteTranslated --> Interpreted : fallback
    HeavyOptimized --> LiteTranslated : fallback
    HeavyOptimized --> Interpreted : fallback
```

### 19.8.5  每一层现在的所在位置

合并后，这三个层级及其共享的基础设施映射到 `cpu_emulation/` 下的以下路径：

| 层级或组件 | Android 17 路径 |
|---|---|
| 解码器 | `frameworks/libs/binary_translation/cpu_emulation/decoder/` |
| 解释器 | `frameworks/libs/binary_translation/cpu_emulation/interpreter/riscv64/` |
| 轻量翻译器 | `frameworks/libs/binary_translation/cpu_emulation/lite_translator/riscv64_to_x86_64/` |
| 重度优化器 | `frameworks/libs/binary_translation/cpu_emulation/heavy_optimizer/riscv64/` |
| IR 后端 | `frameworks/libs/binary_translation/cpu_emulation/backend/` |
| 汇编器 | `frameworks/libs/binary_translation/cpu_emulation/assembler/` |
| 内联函数 | `frameworks/libs/binary_translation/cpu_emulation/intrinsics/` |
| 层级分发器 | `frameworks/libs/binary_translation/cpu_emulation/translator/` |

分发器写入的翻译缓存、跳板代码以及 `runtime/` 初始化仍留在 `cpu_emulation/` 之外——它们是*宿主*运行时的一部分，而不是客户机 CPU 模拟器的一部分。
## 19.9  ARM64 脚手架（Scaffolding）

Android 17 源码树中包含两项独立的 ARM64 工作，务必不要将它们混为一谈。两者均属于脚手架——即提供了足够的结构来构建和测试这条路径，但尚未形成可投产的翻译器。

### 19.9.1  两条 ARM64 方向

```mermaid
graph LR
    subgraph "ARM64 as host"
        RV_G["RISC-V guest"] --> ARM_H["ARM64 host"]
    end
    subgraph "ARM64 as guest"
        ARM_G["ARM64 guest"] --> X64_H["x86_64 host"]
    end

    style RV_G fill:#e8f5e9
    style ARM_H fill:#fff3e0
    style ARM_G fill:#fce4ec
    style X64_H fill:#e3f2fd
```

- **ARM64 作为主机（host）**：前端仍为 RISC-V，但所生成（或解释执行）的代码运行在 ARM64 机器上。此方向由 *host* 构建架构选择。
- **ARM64 作为客户机（guest）**：以 ARM64 原生代码为输入，翻译后运行在 x86_64 主机上。这镜像了 Houdini 的工作方式（见第 19.4 节），但使用的是 Berberis 引擎。

### 19.9.2  ARM64 作为主机：仅解释执行

当 Berberis 为 ARM64 主机构建时，翻译器的架构钩子会解析到
`frameworks/libs/binary_translation/cpu_emulation/translator/riscv64/translator_arm64.cc`
中的桩（stub）。与第 19.8 节的 x86_64 调度器对比：这里完全没有分层（tier）。`InitTranslatorArch()` 为空，而 `TranslateRegion` 将所有可执行区域都记录为 `kInterpreted`：

```cpp
void InitTranslatorArch() {}

void TranslateRegion(GuestAddr pc) {
  using Kind = GuestCodeEntry::Kind;
  TranslationCache* cache = TranslationCache::GetInstance();
  GuestCodeEntry* entry = cache->AddAndLockForTranslation(pc, 0);
  if (!entry) {
    return;
  }
  // ... executability check ...
  cache->SetTranslatedAndUnlock(pc, entry, insn_size, Kind::kInterpreted, {kEntryInterpret, 0});
}
```

换句话说，ARM64 上的 RISC-V 目前*仅能解释执行*；该主机上还没有轻量级（lite）或重量级（heavy）JIT。支持性的主机运行时入口点位于
`frameworks/libs/binary_translation/runtime/runtime_library/runtime_library_arm64.cc`
以及汇编桩 `frameworks/libs/binary_translation/base/raw_syscall_arm64.S` 中。

### 19.9.3  ARM64 作为客户机：状态、ABI 和系统调用

ARM64 客户机方向在数据结构方面比翻译方面进展更多。源码树中包含了按架构划分的客户机状态与 ABI 模块：

```
frameworks/libs/binary_translation/guest_state/arm64/
frameworks/libs/binary_translation/guest_abi/arm64/
frameworks/libs/binary_translation/cpu_emulation/code_gen_lib/arm64_to_x86_64/
frameworks/libs/binary_translation/cpu_emulation/insn_tests/arm64/
```

存在一个运行时方向目录
`frameworks/libs/binary_translation/runtime/arm64_to_x86_64/`，以及位于 `frameworks/libs/binary_translation/runtime/arm64/` 中的客户机入口管道代码
（`init_guest_arch.cc`、`init_kernel_args.cc`、`run_guest_call.cc`）。

然而，系统调用层则明确尚未完成。ARM64 客户机系统调用桥接位于
`frameworks/libs/binary_translation/kernel_api/runtime_bridge_riscv64_to_arm64.cc`，
是一个桩，仅返回 `-ENOSYS` 并跟踪调用：

```cpp
long RunGuestSyscall___NR_rt_sigaction(long sig_num_arg,
                                       long act_arg,
                                       long old_act_arg,
                                       long sigset_size_arg) {
  UNUSED(sig_num_arg, act_arg, old_act_arg, sigset_size_arg);
  TRACE("unimplemented syscall __NR_rt_sigaction");
  errno = ENOSYS;
  return -1;
}
```

该方向已生成系统调用号映射表
（`frameworks/libs/binary_translation/kernel_api/arm64/gen_syscall_emulation_arm64_to_x86_64-inl.h`），
因此虽然实现尚缺，但连接线路已经就位。

### 19.9.4  这对路线图的意义

要点：在 Android 17 中，Berberis 是一个可投产的 RISC-V 到 x86_64 翻译器，而 ARM64 的构建工作正在两个前沿推进。ARM64 主机路径可以解释执行 RISC-V，但尚无 JIT；ARM64 客户机路径已具备其状态、ABI、代码生成目录及指令测试，但其系统调用模拟（syscall emulation）仍为桩实现。这两个 ARM64 方向尚不能替代 Houdini 或 IBT（见第 19.4 节）。社区 DigitalisX64 发行版（见第 19.5 节）采用了 ARM64 客户机引擎并将其打包用于 x86_64 模拟器，这是目前从公开源码中发布的最完整的 ARM64 路径。
## 19.10 试一试

### 练习 19.1：查看 NativeBridge 状态

检查你的设备或模拟器上是否配置了原生桥（NativeBridge）：

```bash
adb shell getprop ro.dalvik.vm.native.bridge
```

如果配置了桥接，你会看到一个库名称（例如 `libberberis_riscv64.so` 或 `libhoudini.so`）。如果输出为 `0`，则表示未加载任何桥接。

```bash
# Check ISA mappings
adb shell getprop ro.dalvik.vm.isa.riscv64
adb shell getprop ro.dalvik.vm.isa.arm
adb shell getprop ro.dalvik.vm.isa.arm64
```

### 练习 19.2：检查桥接库

在一个启用了 Berberis 的模拟器上：

```bash
# Verify the bridge library exists
adb shell ls -la /system/lib64/libberberis_riscv64.so

# Check the NativeBridgeItf symbol
adb shell readelf -s /system/lib64/libberberis_riscv64.so | \
    grep NativeBridgeItf
```

输出应显示一个名为 `NativeBridgeItf`、类型为 OBJECT 的 GLOBAL 符号。

### 练习 19.3：列出客户机库

```bash
# List guest RISC-V libraries
adb shell ls /system/lib64/riscv64/

# List proxy libraries
adb shell ls /system/lib64/libberberis_proxy_*
```

将这个代理列表与 `native_bridge_support.mk` 中的 `NATIVE_BRIDGE_MODIFIED_GUEST_LIBS` 相比较 —— 每一个经过修改的客户机库都应该有一个对应的代理。

### 练习 19.4：运行客户机二进制文件

如果已安装 `berberis_program_runner_riscv64`：

```bash
# Run on device
adb shell /system/bin/berberis_program_runner_riscv64 \
    /data/nativetest64/berberis_hello_world_static.native_bridge/x86_64/\
    berberis_hello_world_static
```

或者从宿主编译输出中：

```bash
# Run on host
out/host/linux-x86/bin/berberis_program_runner_riscv64 \
    out/target/product/emu64xr/testcases/\
    berberis_hello_world_static.native_bridge/x86_64/\
    berberis_hello_world_static
```

### 练习 19.5：跟踪桥接加载过程

启用原生桥跟踪并观察库加载：

```bash
# Enable verbose NB logging
adb shell setprop log.tag.nativebridge VERBOSE

# Install and launch a RISC-V app, then check logs
adb logcat -s nativebridge:* berberis:*
```

你应该会看到类似以下消息：

```
native_bridge_initialize(runtime_callbacks=0x..., private_dir='...', app_isa='riscv64')
Initialized Berberis (riscv64)
native_bridge_loadLibraryExt(path=libgame.so)
native_bridge_getTrampolineWithJNICallType(handle=0x..., name='nativeInit', shorty='VL', ...)
```

### 练习 19.6：阅读 NativeBridgeCallbacks 头文件

打开 `art/libnativebridge/include/nativebridge/native_bridge.h`，然后完成以下操作：

1. 数一数 `NativeBridgeCallbacks` 中函数指针字段的总数。
   答案：20（1个 `uint32_t version` 字段加上19个函数指针，再加上 `isNativeBridgeFunctionPointer`，总计20个函数指针）。

2. 找出哪个版本引入了命名空间支持。
   答案：版本3 —— 具体是 `createNamespace`、`linkNamespaces` 和 `loadLibraryExt` 回调。

3. 找到 `NativeBridgeRuntimeCallbacks` 结构体，并解释 `getMethodShorty` 的作用。
   答案：它获取一个 Java 方法的紧凑类型描述符（“shorty”），桥接利用这个描述符生成正确的跳板（trampoline）调用约定。

### 练习 19.7：从源码构建 Berberis

```bash
source build/envsetup.sh
lunch sdk_phone64_x86_64_riscv64-trunk_staging-eng
m berberis_all
```

构建完成后，运行宿主编译的测试：

```bash
m berberis_all berberis_run_host_tests
```

或者直接运行：

```bash
out/host/linux-x86/nativetest64/berberis_host_tests/berberis_host_tests
```

### 练习 19.8：遍历一个跳板调用

跟踪一个通过桥接的 JNI 原生方法调用代码路径：

1. 从 `art/libnativebridge/native_bridge.cc`（第477行）的 `NativeBridgeGetTrampoline2()` 开始。
2. 跟随分发到 `g_callbacks->getTrampolineWithJNICallType()`。
3. 这会调用 `frameworks/libs/binary_translation/native_bridge/native_bridge.cc`（第432行）中的 `native_bridge_getTrampolineWithJNICallType()`。
4. 该函数调用 `DlSym` 来查找客户机地址，然后调用 `WrapGuestJNIFunction` 来创建跳板。
5. 在 `jni_trampolines.cc` 内部，shorty 会被转换为一个包装器签名，并由 `WrapGuestFunctionImpl` 创建主机可调用的函数。

### 练习 19.9：比较两个头文件

并排打开以下两个文件：

- `art/libnativebridge/include/nativebridge/native_bridge.h`（ART 的规范定义）
- `frameworks/libs/binary_translation/native_bridge/native_bridge.h`（Berberis 的本地副本）

Berberis 的头文件在第17行标注：

```cpp
// ATTENTION: this is a local copy of system/core/include/nativebridge/
// native_bridge.h for v3, modded to remove interfaces used by the
// runtime to control native bridge.
// The copy makes berberis compile-time independent from native bridge
// version in system/core/libnativebridge.
```

比较一下结构体。它们在布局上应该完全相同（相同的函数指针偏移），但 Berberis 的副本可能会省略一些工具函数。这种解耦使得 Berberis 无需依赖构建树中确切版本的 `libnativebridge` 即可进行编译。

### 练习 19.10：检查解码器操作码

打开 `frameworks/libs/binary_translation/cpu_emulation/decoder/include/berberis/decoder/riscv64/decoder.h`，然后完成以下操作：

1. 找到 `BranchOpcode` 枚举，列出所有分支类型。
2. 找到 `AmoOpcode` 枚举，识别出支持哪些原子操作。
3. 留意压缩指令的处理方式 —— 该解码器能透明地处理16位压缩指令以及32位基础指令。
## 摘要

NativeBridge 系统是 Android 中架构最优雅的子系统之一。通过在 `libnativebridge` 中定义一套清晰的回调接口（`NativeBridgeCallbacks` v1–v8），AOSP 允许任意二进制翻译器在不修改 ART 的前提下接入。

Berberis（Google 的开源参考实现）展示了 Android 上二进制翻译的完整复杂性：多层级翻译（解释器、轻量级 JIT、重量级优化器）、双链接器命名空间、根据方法短字节串生成 JNI 跳板、宾客 CPU 状态管理、代理库拦截，以及附带双栈回溯的崩溃报告。在 Android 17 中，该引擎被重新组织：解码器、三个层级、中间表示后端、汇编器、内建函数和层级分派器被整合到一个新的 `cpu_emulation/` 目录下，分派器的双档策略（先轻量转译，再对热点区域进行重量级优化）也从 `runtime/` 中分离出来成为独立模块。

`native_bridge_support` 库提供宾客端运行时环境——超过 26 个代理库、一个宾客链接器、一个宾客 VDSO 和宾客 app_process。它们与桥接实现一起，为异 ISA 应用构建了一个完整的执行环境。

对 RISC-V 的关注使 Berberis 成为 Android 未来的一项战略投资。`riscv64_device.go` 中的注释明确将其定位为 QEMU 的继任者，而全面的向量扩展支持与 CTS 兼容性则彰显了生产级别的雄心。除了生产环境的 RISC-V→x86_64 路径外，17 源码树中还包含了两个方向的 ARM64 脚手架——一个仅限解释器的 RISC-V-on-ARM64 主机路径，以及一个 ARM64 宾客路径，其状态、ABI 和代码生成目录已存在，但系统调用模拟仍为桩。

### 关键源文件

| 文件 | 角色 |
|------|------|
| `art/libnativebridge/include/nativebridge/native_bridge.h` | 权威的 NativeBridgeCallbacks 定义 |
| `art/libnativebridge/native_bridge.cc` | ART 侧的桥接管理 |
| `frameworks/libs/binary_translation/native_bridge/native_bridge.cc` | Berberis NativeBridgeItf 导出 |
| `frameworks/libs/binary_translation/README.md` | Berberis 入门指南 |
| `frameworks/libs/binary_translation/cpu_emulation/decoder/include/berberis/decoder/riscv64/decoder.h` | RISC-V 解码器 |
| `frameworks/libs/binary_translation/cpu_emulation/interpreter/riscv64/interpreter-main.cc` | 解释器入口 |
| `frameworks/libs/binary_translation/cpu_emulation/translator/riscv64/translator_x86_64.cc` | 三层级分派（主机=x86_64） |
| `frameworks/libs/binary_translation/cpu_emulation/translator/riscv64/translator_arm64.cc` | 仅解释器分派（主机=arm64） |
| `frameworks/libs/binary_translation/guest_state/riscv64/include/berberis/guest_state/guest_state_arch.h` | RISC-V 寄存器定义 |
| `frameworks/libs/binary_translation/guest_loader/guest_loader.cc` | 宾客 ELF 加载 |
| `frameworks/libs/binary_translation/jni/jni_trampolines.cc` | JNI 跳板生成 |
| `frameworks/libs/binary_translation/proxy_loader/proxy_loader.cc` | 代理库加载 |
| `frameworks/libs/binary_translation/runtime/berberis.cc` | 运行时初始化 |
| `frameworks/libs/native_bridge_support/native_bridge_support.mk` | 宾客库清单 |
| `frameworks/libs/binary_translation/enable_riscv64_to_x86_64.mk` | 产品配置 |
| `build/soong/cc/config/riscv64_device.go` | RISC-V 工具链 |